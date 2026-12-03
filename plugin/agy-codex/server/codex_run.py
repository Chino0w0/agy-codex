#!/usr/bin/env python3
"""Wrapper CLI & shared Codex execution helpers for Agy Codex."""

from __future__ import annotations

import argparse
import hashlib
import ctypes
import json
import logging
import ntpath
import os
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any, NamedTuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import codex_catalog  # noqa: E402
import codex_telemetry  # noqa: E402

DEFAULT_SCHEMA = (
    SCRIPT_DIR / "handoff_schema.json"
    if (SCRIPT_DIR / "handoff_schema.json").is_file()
    else SCRIPT_DIR.parent / "resources" / "handoff_schema.json"
)
DEFAULT_LOG_ROOT = Path(tempfile.gettempdir()) / "agy-codex-runs"
DEFAULT_WORKTREE_ROOT = Path(tempfile.gettempdir()) / "agy-codex-worktrees"

_LOG = logging.getLogger(__name__)

SHELL_WRAPPER_RE = re.compile(
    r'^(?:'
    r'"?[^"\r\n]*?(?:bash|zsh)(?:\.exe)?"?\s+-(?:l?c)'
    r'|/usr/bin/env\s+\w+\s+-(?:l?c)'
    r'|"?[^"\r\n]*?(?:pwsh|powershell)(?:\.exe)?"?(?:\s+-\w+)*\s+-(?:c|Command)'
    r'|"?[^"\r\n]*?cmd(?:\.exe)?"?\s+/c'
    r')\s+(.*)$',
    re.IGNORECASE | re.DOTALL,
)


def get_codex_home(explicit: Path | str | None = None) -> Path:
    if not explicit and not os.environ.get("CODEX_HOME"):
        explicit = codex_catalog.read_install_receipt().get("codexHome")
    return codex_catalog.get_codex_home(explicit)


def get_plugin_data_dir(explicit: Path | str | None = None) -> Path:
    if not explicit and not os.environ.get("AGY_CODEX_DATA_DIR"):
        explicit = codex_catalog.read_install_receipt().get("dataDir")
    return codex_catalog.get_plugin_data_dir(explicit)


def get_shared_runs_dir(data_dir: Path | str | None = None) -> Path:
    return get_plugin_data_dir(data_dir) / "runs"


def _cli_install_dirs(env: Mapping[str, str]) -> list[Path]:
    if os.name == "nt":
        dirs = []
        if appdata := env.get("APPDATA"):
            dirs.append(Path(appdata) / "npm")
        if local := env.get("LOCALAPPDATA"):
            dirs.extend((Path(local) / "Programs" / "codex", Path(local) / "pnpm"))
        if profile := env.get("USERPROFILE"):
            dirs.append(Path(profile) / "scoop" / "shims")
        return dirs
    home = Path.home()
    return [Path("/opt/homebrew/bin"), Path("/usr/local/bin"), home / ".local" / "bin",
            home / ".cargo" / "bin", home / ".volta" / "bin", home / ".local" / "share" / "pnpm"]


def find_codex_bin() -> str:
    """Locate the Codex CLI without picking PowerShell shims on Windows."""
    names = ("codex.exe", "codex.cmd", "codex.bat", "codex") if os.name == "nt" else ("codex",)
    candidates = [os.environ.get("CODEX_BIN"), *(shutil.which(name) for name in names)]
    candidates.extend(str(directory / name) for directory in _cli_install_dirs(os.environ) for name in names)
    for candidate in candidates:
        if (candidate and not candidate.lower().endswith(".ps1") and Path(candidate).is_file()
                and (os.name == "nt" or os.access(candidate, os.X_OK))):
            path = Path(candidate).absolute()
            return str(_npm_codex_exe(path) or path)
    raise FileNotFoundError(
        "codex CLI executable not found. Checked CODEX_BIN, PATH, and standard OS install locations."
    )


def find_npm_bin(env: Mapping[str, str] | None = None) -> str | None:
    """Locate npm on PATH or in standard Node.js version-manager installations."""
    env = os.environ if env is None else env
    names = ("npm.cmd", "npm.exe", "npm") if os.name == "nt" else ("npm",)
    # Search explicit PATH directories, not Windows' implicit current-directory search.
    # Doctor may execute --version even when no install has been confirmed.
    path_dirs = [Path(part.strip('"')) for part in env.get("PATH", "").split(os.pathsep) if part.strip('"')]
    dirs = _cli_install_dirs(env)
    if os.name == "nt":
        dirs[:0] = [Path(env[key]) for key in ("FNM_MULTISHELL_PATH", "NVM_SYMLINK") if env.get(key)]
        dirs.extend(Path(env[key]) / "nodejs" for key in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")
                    if env.get(key))
        fnm_roots = [Path(env["FNM_DIR"])] if env.get("FNM_DIR") else []
        nvm_roots = [Path(env["NVM_HOME"])] if env.get("NVM_HOME") else []
        for key in ("LOCALAPPDATA", "APPDATA"):
            if root := env.get(key):
                dirs.append(Path(root) / "Programs" / "nodejs")
                fnm_roots.append(Path(root) / "fnm")
                nvm_roots.append(Path(root) / "nvm")

        def version_dirs(root: Path) -> list[Path]:
            versions = [(tuple(map(int, match.groups())), path) for path in root.glob("v*")
                        if (match := re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", path.name))]
            return [path for _, path in sorted(versions, key=lambda item: item[0], reverse=True)]

        for root in fnm_roots:
            dirs.extend(path / "installation" for path in version_dirs(root / "node-versions"))
        for root in nvm_roots:
            dirs.extend(version_dirs(root))

    for directory in (*path_dirs, *dirs):
        if not directory.is_absolute():
            continue
        for name in names:
            candidate = directory / name
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def _npm_codex_package(shim: Path) -> Path | None:
    if os.name == "nt" and shim.name.lower() == "codex.cmd":
        return shim.parent / "node_modules" / "@openai" / "codex"
    return None


def _npm_codex_exe(shim: Path) -> Path | None:
    package = _npm_codex_package(shim)
    if package is None or not package.is_dir():
        return None
    machine = platform.machine().lower()
    arch = {"amd64": ("x64", "x86_64"), "x86_64": ("x64", "x86_64"),
            "arm64": ("arm64", "aarch64"), "aarch64": ("arm64", "aarch64")}.get(machine)
    candidates = [package / "codex.exe", package / "bin" / "codex.exe"]
    if arch:
        suffix, cpu = arch
        platform_package = f"codex-win32-{suffix}"
        for root in (package, package / "node_modules" / "@openai" / platform_package,
                     package.with_name(platform_package)):
            vendor = root / "vendor" / f"{cpu}-pc-windows-msvc"
            candidates.extend(vendor / subdir / "codex.exe" for subdir in ("codex", "bin"))
    return next((exe for exe in candidates if exe.is_file()), None)


def _codex_launcher(codex_bin: str) -> list[str]:
    shim = Path(codex_bin)
    native = _npm_codex_exe(shim)
    if native is not None:
        return [str(native)]
    package = _npm_codex_package(shim)
    if package is not None:
        entry = package / "bin" / "codex.js"
        if entry.is_file():
            local_node = shim.with_name("node.exe")
            node = str(local_node) if local_node.is_file() else shutil.which("node.exe")
            if node:
                return [node, str(entry)]
    return [codex_bin]


def worktree_safe_git_dirs(worktree: Mapping[str, str] | None = None, cwd: Path | None = None) -> list[str]:
    """Return deduplicated canonical POSIX paths that Git should trust for a workspace/worktree."""
    candidates: list[Path | str] = []
    if isinstance(worktree, Mapping):
        if cwd is not None:
            candidates.append(cwd)
        for key in ("path", "base_repo", "git_common_dir"):
            val = worktree.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val)
    elif cwd is not None:
        candidates.extend(_normal_repo_safe_git_dirs(cwd))
    result: list[str] = []
    for item in candidates:
        try:
            posix = Path(item).resolve().as_posix()
        except (OSError, RuntimeError, ValueError):
            continue
        if posix and not posix.endswith("/*") and posix not in result:
            result.append(posix)
    return result


def _read_git_config_entries(mapping: Mapping[str, str]) -> list[tuple[str, str]]:
    """Read valid sequential GIT_CONFIG_KEY_i / GIT_CONFIG_VALUE_i pairs within [0, GIT_CONFIG_COUNT)."""
    raw_count = mapping.get("GIT_CONFIG_COUNT")
    if raw_count is None:
        return []
    try:
        count = max(0, int(str(raw_count).strip()))
    except ValueError:
        return []
    entries: list[tuple[str, str]] = []
    for i in range(count):
        key = mapping.get(f"GIT_CONFIG_KEY_{i}")
        val = mapping.get(f"GIT_CONFIG_VALUE_{i}")
        if key is None or val is None:
            break
        entries.append((str(key), str(val)))
    return entries


def _merge_git_config_safe_dirs(
    base_entries: Sequence[tuple[str, str]],
    safe_dirs: Sequence[str],
) -> list[tuple[str, str]]:
    """Append missing safe.directory entries while respecting Git's case-insensitive empty-value reset semantics."""
    merged = list(base_entries)
    active_safe: set[str] = set()
    for key, val in merged:
        if key.strip().lower() == "safe.directory":
            if val == "":
                active_safe.clear()
            else:
                active_safe.add(val)
    for posix in safe_dirs:
        if posix not in active_safe:
            merged.append(("safe.directory", posix))
            active_safe.add(posix)
    return merged


def _write_git_config_entries(env: dict[str, str], entries: Sequence[tuple[str, str]]) -> None:
    for i, (key, val) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = val
    env["GIT_CONFIG_COUNT"] = str(len(entries))


def build_exec_env(
    repo_root: Path | None = None,
    *,
    extra_safe_dirs: Sequence[Path | str] | None = None,
) -> dict[str, str]:
    """Prepare the worker environment; only trust the exact validated workspace/worktree directories."""
    env = os.environ.copy()
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for directory in reversed(_cli_install_dirs(env)):
        prefix = str(directory)
        if prefix not in path_parts:
            path_parts.insert(0, prefix)
    env["PATH"] = os.pathsep.join(path_parts)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    raw_dirs: list[Path | str] = []
    if repo_root is not None:
        raw_dirs.append(repo_root)
    if extra_safe_dirs:
        raw_dirs.extend(extra_safe_dirs)
    safe_dirs: list[str] = []
    for raw in raw_dirs:
        try:
            posix = Path(raw).resolve().as_posix()
        except OSError:
            continue
        if posix and posix not in safe_dirs:
            safe_dirs.append(posix)
    if safe_dirs:
        base_entries = _read_git_config_entries(env)
        merged = _merge_git_config_safe_dirs(base_entries, safe_dirs)
        _write_git_config_entries(env, merged)
    return env


def find_git_bin(env: Mapping[str, str]) -> str | None:
    names = ("git.exe", "git") if os.name == "nt" else ("git",)
    for name in names:
        if found := shutil.which(name, path=env.get("PATH", "")):
            return found
    if os.name == "nt":
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "USERPROFILE"):
            if root := env.get(key):
                for relative in ("Git/cmd/git.exe", "Programs/Git/cmd/git.exe", "scoop/shims/git.exe"):
                    path = Path(root) / relative
                    if path.is_file():
                        return str(path)
    return None


def build_worker_env(
    codex_home: Path,
    data_dir: Path,
    cwd: Path | None = None,
    *,
    runtime_codex_home: Path | None = None,
    worktree: Mapping[str, str] | None = None,
) -> dict[str, str]:
    safe_dirs = worktree_safe_git_dirs(worktree, cwd)
    env = build_exec_env(extra_safe_dirs=safe_dirs)
    env.update(CODEX_HOME=str(runtime_codex_home or codex_home), AGY_CODEX_DATA_DIR=str(data_dir))
    return env


def _silent_subprocess_kwargs() -> dict[str, Any]:
    """Detach child stdin so worker threads never deadlock on Windows stdio pipes."""
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kwargs


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def _open_windows_process(pid: int) -> tuple[Any, Any]:
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel, kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)


def _windows_process_exit_status(kernel: Any, handle: Any) -> str:
    """Query a verified Windows process handle: returns 'alive', 'exited', or 'error'."""
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    exit_code = wintypes.DWORD()
    if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
        return "error"
    return "alive" if exit_code.value == _STILL_ACTIVE else "exited"


def _windows_process_is_alive(kernel: Any, handle: Any) -> bool:
    return _windows_process_exit_status(kernel, handle) == "alive"


def _windows_process_create_time(kernel: Any, handle: Any) -> int | None:
    filetime_ptr = ctypes.POINTER(wintypes.FILETIME)
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, filetime_ptr, filetime_ptr, filetime_ptr, filetime_ptr)
    kernel.GetProcessTimes.restype = wintypes.BOOL
    created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
    if kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in (created, exited, system, user))):
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    return None


def is_pid_alive(pid: int | None) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        if pid > 0xFFFFFFFF:
            return False
        kernel, handle = _open_windows_process(pid)
        if not handle:
            return False
        try:
            return _windows_process_is_alive(kernel, handle)
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False


def get_process_create_time(pid: int) -> int | str | None:
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == "nt":
        if pid > 0xFFFFFFFF:
            return None
        kernel, handle = _open_windows_process(pid)
        if not handle:
            return None
        try:
            return _windows_process_create_time(kernel, handle)
        finally:
            kernel.CloseHandle(handle)
    if sys.platform.startswith("linux"):
        try:
            # comm 字段可能包含空格或括号；尾部第 20 项是原始第 22 字段。
            stat_text = Path(f"/proc/{pid}/stat").read_bytes()
            return int(stat_text.rsplit(b")", 1)[1].split()[19])
        except (OSError, IndexError, ValueError):
            return None
    if os.name == "posix":
        try:
            proc = subprocess.run(
                ["/bin/ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
                encoding="ascii", errors="replace", env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, timeout=2,
            )
            if proc.returncode == 0:
                started = " ".join(proc.stdout.split())
                if re.fullmatch(r"[A-Z][a-z]{2} [A-Z][a-z]{2} [0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}", started):
                    return started
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def process_identity_status(pid: int | None, create_time: int | str | None) -> str:
    """Distinguish an unverified live process from a known exit or PID reuse."""
    if pid is None or not is_pid_alive(pid):
        return "exited"
    if not (type(create_time) is int and create_time >= 0 or isinstance(create_time, str) and create_time.strip()):
        return "unverified"
    current = get_process_create_time(pid)
    if current is None:
        return "unverified"
    return "verified" if current == create_time else "reused"


def has_process_identity(pid: int | None, create_time: int | str | None) -> bool:
    return process_identity_status(pid, create_time) == "verified"


def terminate_verified_process(pid: int | None, create_time: int | str | None) -> bool:
    if pid is None or not has_process_identity(pid, create_time):
        return False
    if os.name == "nt":
        # 持有原进程的内核对象，避免清理进程树期间 PID 被复用。
        kernel, handle = _open_windows_process(pid)
        if not handle:
            return False
        try:
            if _windows_process_exit_status(kernel, handle) != "alive" or _windows_process_create_time(kernel, handle) != create_time:
                return False
            terminate_process_tree(pid)
            deadline = time.monotonic() + 0.5
            while True:
                status = _windows_process_exit_status(kernel, handle)
                if status == "exited":
                    return True
                if status != "alive" or time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)
        finally:
            kernel.CloseHandle(handle)
    if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
        return False  # 无安全信号句柄的平台保守地只标记取消。
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return False
    try:
        if not has_process_identity(pid, create_time):
            return False
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def terminate_process_tree(proc_or_pid: subprocess.Popen[Any] | int | None, *, force: bool = False) -> None:
    """Terminate a process and all its descendants cleanly across Windows and POSIX."""
    if proc_or_pid is None:
        return
    pid = proc_or_pid.pid if isinstance(proc_or_pid, subprocess.Popen) else int(proc_or_pid)
    if pid <= 0:
        return

    if os.name == "nt":
        if isinstance(proc_or_pid, subprocess.Popen) and proc_or_pid.poll() is not None:
            return
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                **_silent_subprocess_kwargs(),
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        if isinstance(proc_or_pid, subprocess.Popen):
            try:
                proc_or_pid.terminate()
            except OSError:
                pass
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        return

    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        pgid = pid if isinstance(proc_or_pid, subprocess.Popen) else os.getpgid(pid)
        os.killpg(pgid, sig)
        return
    except OSError:
        pass
    if isinstance(proc_or_pid, subprocess.Popen):
        try:
            (proc_or_pid.kill if force else proc_or_pid.terminate)()
        except OSError:
            pass
    else:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def _git_invocation(cwd: Path, args: list[str]) -> tuple[list[str], dict[str, str]]:
    env = build_exec_env(cwd)
    git_bin = find_git_bin(env)
    if not git_bin:
        raise FileNotFoundError("Git executable not found; install Git or add it to PATH.")
    return [git_bin, "-C", str(cwd), *args], env


def run_git(cwd: Path, args: list[str], timeout: int = 10) -> subprocess.CompletedProcess[str]:
    argv, env = _git_invocation(cwd, args)
    return subprocess.run(
        argv,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **_silent_subprocess_kwargs(),
    )


def run_git_limited(
    cwd: Path,
    args: list[str],
    *,
    max_bytes: int,
    timeout: int = 10,
    stdin_bytes: bytes | None = None,
) -> tuple[int, bytes, bool]:
    """Stream Git stdout up to max_bytes without buffering unbounded output in memory."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    argv, env = _git_invocation(cwd, args)
    popen_kwargs = _silent_subprocess_kwargs()
    popen_kwargs["stdin"] = subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL
    proc = subprocess.Popen(
        argv,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        **popen_kwargs,
    )
    timed_out = False
    timer: threading.Timer | None = None
    if timeout > 0:
        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            terminate_process_tree(proc, force=True)
        timer = threading.Timer(timeout, _kill_on_timeout)
        timer.daemon = True
        timer.start()
    writer: threading.Thread | None = None
    if stdin_bytes is not None and proc.stdin is not None:
        def _feed_stdin() -> None:
            try:
                proc.stdin.write(stdin_bytes)
                proc.stdin.flush()
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        writer = threading.Thread(target=_feed_stdin, daemon=True)
        writer.start()
    buf = bytearray()
    truncated = False
    limit = max_bytes + 1
    try:
        assert proc.stdout is not None
        while True:
            remaining = limit - len(buf)
            if remaining <= 0:
                truncated = True
                break
            chunk = proc.stdout.read(min(8192, remaining))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) >= limit:
                truncated = True
                break
        if truncated and proc.poll() is None:
            terminate_process_tree(proc, force=True)
        try:
            proc.stdout.close()
        except OSError:
            pass
        if writer is not None:
            writer.join(timeout=2)
        try:
            rc = proc.wait(timeout=max(1, min(timeout, 5)))
        except subprocess.TimeoutExpired:
            terminate_process_tree(proc, force=True)
            rc = proc.wait(timeout=2)
            timed_out = True
    finally:
        if timer is not None:
            timer.cancel()
        if proc.poll() is None:
            terminate_process_tree(proc, force=True)
    if timed_out:
        raise subprocess.TimeoutExpired(argv, timeout)
    return (0 if truncated else rc), bytes(buf[:max_bytes]), truncated


def is_git_repo(path: Path) -> bool:
    try:
        res = run_git(path, ["rev-parse", "--is-inside-work-tree"], timeout=5)
        return res.returncode == 0 and res.stdout.strip() == "true"
    except Exception:
        return False


def get_git_root(path: Path) -> Path:
    res = run_git(path, ["rev-parse", "--show-toplevel"], timeout=5)
    if res.returncode != 0 or not res.stdout.strip():
        raise ValueError(f"--worktree requires a Git repository, but {path} is not inside one.")
    return Path(res.stdout.strip()).resolve()


def _normal_repo_safe_git_dirs(cwd: Path) -> list[Path]:
    try:
        cwd = Path(cwd).resolve()
        lookup_dir = cwd
        try:
            root = get_git_root(cwd)
        except ValueError:
            # With a foreign-owned repo, trusting only a nested cwd does not satisfy Git's
            # ownership check. Retry with the nearest exact directory that has a .git marker.
            lookup_dir = next((p for p in cwd.parents if (p / ".git").exists()), cwd)
            if lookup_dir == cwd:
                return []
            root = get_git_root(lookup_dir)
        if not cwd.is_relative_to(root) or not root.is_dir():
            return []
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        return []

    try:
        result = run_git(lookup_dir, ["rev-parse", "--git-common-dir"], timeout=5)
        if result.returncode == 0 and result.stdout.strip():
            common_dir = (lookup_dir / result.stdout.strip()).resolve()
            if common_dir.is_dir():
                return [root, common_dir]
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        pass
    return [root]


def get_worktree_root(data_dir: Path | str | None = None) -> Path:
    """Resolve isolated Git worktree directory outside TEMP to avoid Windows split writable root conflicts."""
    return (get_plugin_data_dir(data_dir) / "worktrees").resolve()


def create_isolated_worktree(
    cwd: Path,
    name: str | None,
    run_id: str,
    *,
    data_dir: Path | str | None = None,
) -> dict[str, str]:
    """Create a fresh Git worktree under plugin_data/worktrees from HEAD using a canonical long path."""
    base_repo = get_git_root(cwd)
    head_check = run_git(base_repo, ["rev-parse", "--verify", "HEAD"], timeout=5)
    if head_check.returncode != 0:
        raise ValueError(
            f"Cannot create worktree for {base_repo}: repository has no commits (HEAD missing)."
        )

    common = run_git(base_repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"], timeout=5)
    if common.returncode != 0 or not common.stdout.strip():
        raise ValueError(f"Cannot identify the Git repository at {base_repo}.")
    git_common_dir = str(Path(common.stdout.strip()).resolve())

    slug = name.strip() if name else run_id
    if not slug or not re.fullmatch(r"[A-Za-z0-9._-]+", slug):
        raise ValueError(
            f"Invalid worktree name {slug!r}. Use only letters, digits, '.', '_', or '-'."
        )

    wt_root = get_plugin_data_dir(data_dir) / "worktrees"
    wt_candidate = wt_root / slug
    for path in (wt_root, wt_candidate):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Worktree path must not be a symbolic link or junction: {path}")
    wt_root = wt_root.resolve()
    wt_path = wt_candidate.resolve()
    if wt_path == wt_root or not wt_path.is_relative_to(wt_root):
        raise ValueError(f"Worktree path must be inside the worktree root: {wt_path}")
    wt_root.mkdir(parents=True, exist_ok=True)
    branch = f"codex/{slug}"

    if wt_path.exists():
        raise FileExistsError(
            f"Worktree path already exists: {wt_path}. Choose another name or remove it first."
        )

    base_oid = head_check.stdout.strip()
    res = run_git(base_repo, ["worktree", "add", "-b", branch, str(wt_path), base_oid], timeout=20)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"Failed to create git worktree at {wt_path}: {detail}")

    cleanup_cmd = (
        f"git -C {shlex.quote(str(base_repo))} worktree remove {shlex.quote(str(wt_path))}"
        if os.name != "nt"
        else f'git -C "{base_repo}" worktree remove "{wt_path}"'
    )
    return {
        "path": str(wt_path),
        "branch": branch,
        "base_repo": str(base_repo),
        "git_common_dir": git_common_dir,
        "base_oid": base_oid,
        "cleanup_command": cleanup_cmd,
    }


def rollback_new_worktree(worktree: Mapping[str, str]) -> bool:
    """Remove only a freshly-created clean worktree; Git refuses to remove user changes."""
    try:
        repo = Path(worktree["base_repo"])
        removed = run_git(repo, ["worktree", "remove", worktree["path"]])
        if removed.returncode != 0:
            return False
        deleted = run_git(repo, ["branch", "-d", worktree["branch"]])
        return deleted.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def relocate_command_cwd(cmd: list[str], original: Path, actual: Path) -> None:
    """Retarget a validated command after its isolated worktree is created."""
    for index in range(len(cmd) - 2, -1, -1):
        if cmd[index:index + 2] == ["-C", str(original)]:
            cmd[index + 1] = str(actual)
            return
    raise RuntimeError("Validated Codex command has no working directory argument.")


def extract_shell_env_policy(
    resolved: Mapping[str, Any] | None,
    *,
    config_mode: str = "isolated",
) -> tuple[str | None, dict[str, Any]]:
    """Extract effective shell_environment_policy (inherit, set) from the active config layers only."""
    inherit: str | None = None
    env_set: dict[str, Any] = {}
    if not isinstance(resolved, Mapping):
        return inherit, env_set
    # In `inherit` mode, worker.config.toml is not loaded by Codex; never let an unused worker profile alter policy.
    cfg_keys = ("base_cfg",) if config_mode == "inherit" else ("base_cfg", "worker_cfg")
    for cfg_key in cfg_keys:
        cfg = resolved.get(cfg_key)
        if not isinstance(cfg, Mapping):
            continue
        policy = cfg.get("shell_environment_policy")
        if not isinstance(policy, Mapping):
            continue
        if isinstance(policy.get("inherit"), str):
            inherit = policy["inherit"]
        raw_set = policy.get("set")
        if isinstance(raw_set, Mapping):
            for k, v in raw_set.items():
                if isinstance(k, str) and isinstance(v, (str, bool, int, float)):
                    env_set[k] = v
    return inherit, env_set


def apply_worktree_git_safe_dirs(
    cmd: list[str],
    worktree: Mapping[str, str] | None,
    cwd: Path | None = None,
    *,
    inherit_policy: str | None = None,
    profile_env_set: Mapping[str, Any] | None = None,
) -> None:
    """Forward exact repository/worktree Git trust through shell_environment_policy.set when needed."""
    def parse_literal(raw: str) -> str:
        raw = raw.strip()
        if raw.startswith('"') and raw.endswith('"'):
            try:
                return str(json.loads(raw))
            except json.JSONDecodeError:
                pass
        return raw

    prefix = "shell_environment_policy.set."
    cmd_inherit: str | None = None
    cmd_git_env: dict[str, str] = {}
    git_override_positions: list[int] = []

    i = 0
    while i < len(cmd) - 1:
        if cmd[i] == "-c":
            arg = cmd[i + 1]
            key_part, sep, raw_val = arg.partition("=")
            if sep:
                if key_part == "shell_environment_policy.inherit":
                    cmd_inherit = parse_literal(raw_val).strip().lower()
                elif key_part.startswith(prefix):
                    env_name = key_part[len(prefix):]
                    if env_name == "GIT_CONFIG_COUNT" or re.fullmatch(r"GIT_CONFIG_(?:KEY|VALUE)_[0-9]+", env_name):
                        cmd_git_env[env_name] = parse_literal(raw_val)
                        git_override_positions.append(i)
            i += 2
            continue
        i += 1

    profile_git_env: dict[str, str] = {}
    if isinstance(profile_env_set, Mapping):
        for k, v in profile_env_set.items():
            if isinstance(k, str) and (k == "GIT_CONFIG_COUNT" or re.fullmatch(r"GIT_CONFIG_(?:KEY|VALUE)_[0-9]+", k)):
                profile_git_env[k] = str(v)

    effective_inherit = cmd_inherit or (inherit_policy or "").strip().lower()
    # When Codex inherits the worker process environment (`inherit` not `core`/`none`) and no explicit
    # `shell_environment_policy.set.GIT_CONFIG_*` overrides it, rely on build_worker_env's subprocess env
    # directly so parent Git env vars (including potential credentials) are never copied into CLI argv.
    if effective_inherit not in {"core", "none"} and not profile_git_env and not cmd_git_env:
        return

    safe_dirs = worktree_safe_git_dirs(worktree, cwd)
    if not safe_dirs:
        return

    effective_git_map: dict[str, str] = {}
    effective_git_map.update(profile_git_env)
    effective_git_map.update(cmd_git_env)

    base_entries = _read_git_config_entries(effective_git_map)
    merged_entries = _merge_git_config_safe_dirs(base_entries, safe_dirs)

    # Remove stale GIT_CONFIG_* shell_environment_policy.set pairs before writing the clean contiguous sequence.
    for pos in reversed(git_override_positions):
        del cmd[pos:pos + 2]

    insert_at = len(cmd)
    for flag in ("-s", "-C"):
        try:
            insert_at = cmd.index(flag)
            break
        except ValueError:
            continue

    injected: list[str] = []
    for idx, (cfg_key, cfg_val) in enumerate(merged_entries):
        injected.extend(["-c", f"{prefix}GIT_CONFIG_KEY_{idx}={codex_catalog.to_toml_literal(cfg_key)}"])
        injected.extend(["-c", f"{prefix}GIT_CONFIG_VALUE_{idx}={codex_catalog.to_toml_literal(cfg_val)}"])
    injected.extend(["-c", f"{prefix}GIT_CONFIG_COUNT={codex_catalog.to_toml_literal(str(len(merged_entries)))}"])
    cmd[insert_at:insert_at] = injected


def read_prompt(prompt: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        return Path(prompt_file).read_text(encoding="utf-8")
    if prompt is not None:
        return prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("A prompt is required via --prompt, --prompt-file, or stdin.")


def resolve_config_mode(requested_mode: str, no_worker_profile: bool, quiet: bool) -> str:
    if no_worker_profile:
        return "inherit"
    if requested_mode == "isolated" and codex_catalog.tomllib is None:
        if not quiet:
            print(
                "[codex] warning: Python < 3.11 lacks tomllib; falling back to profile mode.",
                file=sys.stderr,
                flush=True,
            )
        return "profile"
    return requested_mode


def parse_telemetry(log_text: str) -> dict[str, Any]:
    """Extract observed session_id, tokens_used, model, and effort from Codex logs."""
    session_match = re.search(r"session id:\s*([0-9a-fA-F-]+)", log_text)
    tokens_match = re.search(r"tokens used\s*\n\s*([0-9,]+)", log_text)
    model_match = re.search(r"^model:\s*(.+)$", log_text, re.MULTILINE)
    effort_match = re.search(r"^reasoning effort:\s*(.+)$", log_text, re.MULTILINE)
    return {
        "session_id": session_match.group(1) if session_match else None,
        "tokens_used": int(tokens_match.group(1).replace(",", "")) if tokens_match else None,
        "model": model_match.group(1).strip() if model_match else None,
        "effort": effort_match.group(1).strip() if effort_match else None,
    }


def truncate_text(text: str, limit: int = 100) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."


SHORT_TITLE_PREFIX_RE = re.compile(
    r"^(?:\[[^\]\r\n]*\]|(?:任务|目标|task|goal)\s*[:：])\s*",
    re.IGNORECASE,
)


def derive_short_title(prompt: str, limit: int = 16) -> str:
    """Derive a concise title by stripping stacked boilerplate prefixes and collapsing whitespace."""
    raw = str(prompt or "").strip()
    if not raw:
        return ""
    cleaned = raw
    while cleaned:
        match = SHORT_TITLE_PREFIX_RE.match(cleaned)
        if not match:
            break
        cleaned = cleaned[match.end() :].lstrip()
    if not cleaned:
        cleaned = raw
    collapsed = " ".join(cleaned.split())
    if limit <= 0:
        return ""
    if len(collapsed) <= limit:
        return collapsed
    if limit > 3:
        return collapsed[: limit - 3] + "..."
    return collapsed[:limit]


def strip_shell_wrapper(command: str) -> str:
    """Strip bash/zsh/powershell/pwsh/cmd shell wrapper for cleaner step titles."""
    text = command.strip()
    match = SHELL_WRAPPER_RE.match(text)
    if not match:
        return text
    inner = match.group(1).strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"'):
        inner = inner[1:-1]
    return inner


_HANDOFF_STATUSES = {
    **dict.fromkeys(("done", "ok", "success", "succeeded", "passed", "completed", "complete", "finished"), "done"),
    "partial": "partial", "incomplete": "partial", "blocked": "blocked", "needs_decision": "blocked",
}
_HANDOFF_ERROR_STATUSES = frozenset(("error", "errored", "fail", "failed", "failure", "aborted", "crashed"))
_HANDOFF_SUMMARIES = ("summary", "message", "result", "output", "conclusion")
_UNSTRUCTURED_WARNING = "Model returned unstructured text instead of strict handoff JSON; accepted gracefully."


def safe_parse_handoff(raw_text: str) -> Any:
    """Extract a JSON object from bare, fenced, or prose-wrapped model output."""
    text = raw_text.strip()
    if not text:
        return ""
    candidates = [text]
    if fence := re.search(r"```(?:json)?[ \t]*\r?\n?(.*?)```", text, re.IGNORECASE | re.DOTALL):
        candidates.insert(0, fence[1].strip())
    decoder = json.JSONDecoder()
    for candidate in candidates:
        try:
            value = decoder.decode(candidate)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            return value
        if candidate == text:
            return text  # A top-level JSON scalar or array is not a handoff object.
    for index, match in enumerate(re.finditer(r"\{", text)):
        if index >= 64:
            break  # Bound retries on pathological non-JSON output.
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            return value
    return text


def is_structured_handoff_text(text: str) -> bool:
    obj = safe_parse_handoff(text)
    return isinstance(obj, dict) and ("status" in obj or any(key in obj for key in _HANDOFF_SUMMARIES))


_MAX_HANDOFF_FORMAT_DEPTH = 12


def format_handoff_list_item(
    item: Any,
    *,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> str:
    """Format a handoff list entry (string, scalar, list, or structured dict) with bounded recursion."""
    if item is None:
        return ""
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, (list, tuple, dict)):
        if _depth >= _MAX_HANDOFF_FORMAT_DEPTH:
            return "[...]"
        seen = set() if _seen is None else _seen
        obj_id = id(item)
        if obj_id in seen:
            return "[...]"
        seen.add(obj_id)
        try:
            if isinstance(item, (list, tuple)):
                parts = [p for sub in item if (p := format_handoff_list_item(sub, _depth=_depth + 1, _seen=seen))]
                return ", ".join(parts)
            if not item:
                return ""

            def _val_text(val: Any) -> str:
                return format_handoff_list_item(val, _depth=_depth + 1, _seen=seen)

            used: set[Any] = set()

            def _take(*keys: str) -> str:
                for key in keys:
                    if key in item and key not in used:
                        used.add(key)
                        txt = _val_text(item[key])
                        if txt:
                            return txt
                return ""

            segments: list[str] = []
            prefix_parts: list[str] = []
            ident = _take("id", "index", "number", "no")
            if ident:
                prefix_parts.append(f"#{ident}" if not ident.startswith("#") else ident)
            loc = _take("file", "path", "location", "where")
            if loc:
                prefix_parts.append(f"[{loc}]")
            main_txt = _take("summary", "title", "issue", "risk", "problem", "description", "message", "text", "detail")
            lead = " ".join((*prefix_parts, main_txt)).strip()
            if lead:
                segments.append(lead)
            for label, keys in (
                ("conflict", ("conflict", "mismatch", "sides")),
                ("options", ("options", "choices")),
                ("decision", ("decision", "decision_needed", "question", "action", "needed", "recommendation")),
            ):
                val = _take(*keys)
                if val:
                    segments.append(f"{label}: {val}")
            for key, val in item.items():
                if key in used:
                    continue
                txt = _val_text(val)
                if txt:
                    segments.append(f"{key}: {txt}")
            return " | ".join(segments)
        finally:
            seen.discard(obj_id)
    return str(item).strip()


def normalize_handoff_payload(raw_text: str | None, parsed: Any) -> tuple[Any, list[str]]:
    """Normalize successful structured-mode output into the six handoff fields."""
    def clean(value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""

    def text_list(value: Any) -> list[str]:
        if isinstance(value, (str, dict)):
            value = [value]
        return [s for item in value if (s := format_handoff_list_item(item))] if isinstance(value, list) else []

    text = clean(raw_text) or clean(parsed)
    if not isinstance(parsed, dict) and text:
        parsed = safe_parse_handoff(text)
    if not isinstance(parsed, dict):
        if not text:
            return None, []
        stripped_text = text.lstrip()
        if stripped_text.startswith("{") or (re.search(r"```(?:json)?\b", text, re.IGNORECASE) and "{" in text):
            return None, ["Structured handoff JSON appears truncated or malformed."]
        return {"status": "done", "summary": text, "changed_files": [], "verification": [],
                "risks": [], "next_steps": []}, [_UNSTRUCTURED_WARNING]

    input_status = clean(parsed.get("status")).lower()
    if input_status in _HANDOFF_ERROR_STATUSES:
        return None, [f"Model reported failure status: {input_status}"]
    warnings: list[str] = []
    if not input_status:
        status = "done"
        warnings.append("Handoff status missing; defaulted to done.")
    else:
        status = _HANDOFF_STATUSES.get(input_status)
        if status is None:
            return None, [f"Unrecognized handoff status: {input_status}"]
    summary = next((s for key in _HANDOFF_SUMMARIES if (s := clean(parsed.get(key)))), None)
    verification = parsed.get("verification")
    if isinstance(verification, (dict, str)):
        verification = [verification]
    checks = []
    for check in verification if isinstance(verification, list) else []:
        if command := clean(check):
            warnings.append(f"Omitted unverified command string from verification: {truncate_text(command, 80)}")
        elif isinstance(check, dict):
            command = next((s for key in ("command", "cmd", "name") if (s := clean(check.get(key)))), "")
            if not command:
                continue
            raw_passed = check.get("passed")
            raw_exit = check.get("exit_code")
            raw_vstatus = clean(check.get("status")).lower()
            passed_val: bool | None = None
            if isinstance(raw_passed, bool):
                passed_val = raw_passed
            elif clean(raw_passed).lower() in ("true", "false"):
                passed_val = clean(raw_passed).lower() == "true"
            elif type(raw_exit) is int:
                passed_val = raw_exit == 0
            elif raw_vstatus in ("pass", "passed", "ok", "success", "succeeded"):
                passed_val = True
            elif raw_vstatus in ("fail", "failed", "error"):
                passed_val = False
            if passed_val is None:
                warnings.append(f"Omitted verification entry without explicit pass/fail outcome: {truncate_text(command, 80)}")
                continue
            notes = clean(check.get("notes"))
            if not notes and type(raw_exit) is int and raw_exit != 0:
                notes = f"exit_code={raw_exit}"
            checks.append({"command": command, "passed": passed_val, "notes": notes})
    normalized = {
        "status": status, "summary": summary or text or json.dumps(parsed, ensure_ascii=False),
        "changed_files": text_list(parsed.get("changed_files")), "verification": checks,
        "risks": text_list(parsed.get("risks")), "next_steps": text_list(parsed.get("next_steps")),
    }
    if normalized != parsed and not warnings:
        warnings.append("Normalized model handoff fields.")
    return normalized, warnings


def resolve_handoff_output_detailed(
    raw_output: str, last_agent_message: str, *, raw: bool, exit_code: int, timed_out: bool, cancelled: bool,
) -> tuple[Any, list[str], str | None]:
    """Resolve strict structured output while preserving the legacy two-value wrapper."""
    text = raw_output.strip() or last_agent_message.strip()
    if raw:
        return ((raw_output.strip() if timed_out else text) or None), [], None
    import codex_handoff
    return codex_handoff.decode_structured_handoff(
        raw_output, last_agent_message, exit_code=exit_code, timed_out=timed_out, cancelled=cancelled,
    )


def resolve_handoff_output(
    raw_output: str, last_agent_message: str, *, raw: bool, exit_code: int, timed_out: bool, cancelled: bool,
) -> tuple[Any, list[str]]:
    payload, warnings, _ = resolve_handoff_output_detailed(
        raw_output, last_agent_message, raw=raw, exit_code=exit_code, timed_out=timed_out, cancelled=cancelled,
    )
    return payload, warnings


def extract_mcp_tool_call_event(
    item: dict[str, Any],
) -> tuple[dict[str, Any], str | None, str | None]:
    """Build normalized timeline command event and optional observed identity from `mcp_tool_call`."""
    item_id = str(item.get("id") or "")
    server_name = str(item.get("server") or "mcp")
    tool_name = str(item.get("tool") or "")
    label = f"mcp:{server_name}.{tool_name}" if tool_name else f"mcp:{server_name}"
    status = str(item.get("status") or "")
    err_obj = item.get("error")
    res_obj = item.get("result")

    out_parts: list[str] = []
    obs_model: str | None = None
    obs_effort: str | None = None

    if isinstance(err_obj, dict):
        msg = err_obj.get("message") or json.dumps(err_obj, ensure_ascii=False)
        out_parts.append(str(msg))
    elif err_obj:
        out_parts.append(str(err_obj))

    if isinstance(res_obj, dict):
        content_list = res_obj.get("content")
        if isinstance(content_list, list):
            for block in content_list:
                if not isinstance(block, dict):
                    continue
                txt = block.get("text")
                if not isinstance(txt, str) or not txt.strip():
                    continue
                out_parts.append(txt.strip())
                if tool_name == "get_runtime_identity":
                    try:
                        parsed = json.loads(txt)
                    except json.JSONDecodeError:
                        parsed = None
                    if isinstance(parsed, dict):
                        m_val = parsed.get("model")
                        e_val = parsed.get("reasoning_effort") or parsed.get("effort")
                        if isinstance(m_val, str) and m_val.strip():
                            obs_model = m_val.strip()
                        if isinstance(e_val, str) and e_val.strip():
                            obs_effort = e_val.strip()
        if not out_parts and res_obj.get("structured_content") is not None:
            out_parts.append(json.dumps(res_obj["structured_content"], ensure_ascii=False))
    elif res_obj is not None:
        out_parts.append(str(res_obj))

    is_done = status in ("completed", "failed", "error") or res_obj is not None or err_obj is not None
    exit_code: int | None = None if not is_done else (1 if (err_obj or status == "failed") else 0)
    ev = {
        "kind": "command",
        "item_id": item_id,
        "command": label,
        "display_command": label,
        "status": status,
        "exit_code": exit_code,
        "output": "\n".join(out_parts)[:4000],
    }
    return ev, obs_model, obs_effort


def write_prompt_to_stdin(proc: subprocess.Popen[str], stdin_prompt: str | None) -> None:
    """Write UTF-8 prompt to child stdin and close the pipe immediately."""
    if stdin_prompt is None or proc.stdin is None:
        return
    try:
        proc.stdin.write(stdin_prompt)
        proc.stdin.flush()
    except OSError:
        pass
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass


def sanitize_command_for_meta(cmd: list[str], has_prompt: bool) -> list[str]:
    """Redact potential secret `-c` values and prompt text before storing/displaying."""
    redacted: list[str] = []
    i = 0
    last_idx = len(cmd) - 1 if has_prompt else len(cmd)
    while i < last_idx:
        tok = cmd[i]
        if tok == "-c" and i + 1 < last_idx:
            arg = cmd[i + 1]
            key_part, sep, raw_value = arg.partition("=")
            if codex_catalog.is_sensitive_key(key_part):
                arg = f'{key_part}="<redacted>"'
            elif sep and raw_value.startswith('"'):
                try:
                    value = json.loads(raw_value)
                    safe_value = codex_catalog.redact_value_for_key(key_part, value)
                    if safe_value != value:
                        arg = f"{key_part}={codex_catalog.to_toml_literal(safe_value)}"
                except json.JSONDecodeError:
                    pass
            redacted.extend(["-c", arg])
            i += 2
            continue
        redacted.append(tok)
        i += 1
    if has_prompt:
        redacted.append("<prompt via stdin>" if cmd and cmd[-1] == "-" else "<prompt>")
    return redacted


_CLI_CAPABILITIES = frozenset({
    "ignore_user_config", "sandbox", "output_schema", "json", "ephemeral", "thread_source", "search", "image",
})
_DEFAULT_RUN_CAPABILITIES = frozenset({"ignore_user_config", "sandbox", "json", "output_schema", "ephemeral"})
_CLI_PROBE_CACHE: dict[tuple[Path, int, int], dict[str, Any]] = {}
_CLI_PROBE_LOCK = threading.Lock()
_CLI_OPTION_RE = re.compile(r"^\s*(?:-[A-Za-z](?:,\s*|\s+))?--([a-z][a-z-]*)(?:[\s=,]|$)", re.M)


def clear_cli_probe_cache() -> None:
    """Invalidate cached CLI capabilities after installation or upgrade."""
    with _CLI_PROBE_LOCK:
        _CLI_PROBE_CACHE.clear()


def probe_cli_capabilities(codex_bin: str, *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Probe the installed executable once per file version, not once per run."""
    launcher = _codex_launcher(codex_bin)
    binary = Path(launcher[-1]).resolve()
    try:
        info = binary.stat()
    except OSError:
        return {"probed": False, "version_ok": False, "version": "", "flags": [], "resume_flags": []}
    key = (binary, info.st_mtime_ns, info.st_size)

    def probe(*args: str) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                [*launcher, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, timeout=5, **_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return False, ""
        return proc.returncode == 0, "\n".join((proc.stdout, proc.stderr)).strip()

    def flags(output: str) -> list[str]:
        return sorted({name.replace("-", "_") for name in _CLI_OPTION_RE.findall(output)} & _CLI_CAPABILITIES)

    with _CLI_PROBE_LOCK:
        cached = _CLI_PROBE_CACHE.get(key)
        if cached is None:
            version_ok, version = probe("--version")
            exec_ok, exec_help = probe("exec", "--help")
            resume_ok, resume_help = probe("exec", "resume", "--help")
            cached = {
                "probed": exec_ok and bool(re.search(r"^\s*Usage:", exec_help, re.M | re.I)
                                           or _CLI_OPTION_RE.search(exec_help)),
                "version_ok": version_ok,
                "version": version,
                "flags": flags(exec_help) if exec_ok else [],
                "resume_flags": flags(resume_help) if resume_ok else [],
            }
            if len(_CLI_PROBE_CACHE) >= 32:
                _CLI_PROBE_CACHE.pop(next(iter(_CLI_PROBE_CACHE)))
            _CLI_PROBE_CACHE[key] = cached
        return {**cached, "flags": list(cached["flags"]), "resume_flags": list(cached["resume_flags"])}


_APP_SERVER_PROBE_CACHE: dict[tuple[Path, int, int], bool] = {}


def supports_app_server(codex_bin: str, *, env: Mapping[str, str] | None = None) -> bool:
    """Cached probe for whether the installed Codex CLI supports `app-server --stdio`."""
    launcher = _codex_launcher(codex_bin)
    binary = Path(launcher[-1]).resolve()
    try:
        info = binary.stat()
    except OSError:
        return False
    key = (binary, info.st_mtime_ns, info.st_size)
    with _CLI_PROBE_LOCK:
        cached = _APP_SERVER_PROBE_CACHE.get(key)
        if cached is not None:
            return cached
    try:
        proc = subprocess.run(
            [*launcher, "app-server", "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=5, **_silent_subprocess_kwargs(),
        )
        out = "\n".join((proc.stdout, proc.stderr)).strip()
        supported = proc.returncode == 0 and bool(re.search(r"(?:^|\s)--stdio(?:\s|,|$)", out, re.M))
    except (OSError, subprocess.TimeoutExpired):
        supported = False
    with _CLI_PROBE_LOCK:
        if len(_APP_SERVER_PROBE_CACHE) >= 32:
            _APP_SERVER_PROBE_CACHE.pop(next(iter(_APP_SERVER_PROBE_CACHE)))
        _APP_SERVER_PROBE_CACHE[key] = supported
    return supported


def _check_image_path_syntax(path: str, label: str) -> None:
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        raise ValueError(f"{label} must be a local file path.")
    windows_path = path.replace(chr(92), "/")
    if windows_path.startswith(("//", "/??/")):
        raise ValueError(f"{label} must not be a UNC/network or Windows device path.")
    if (":" in re.sub(r"^[A-Za-z]:/", "", windows_path) or re.search(
        r"(?:^|/)(?:con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])(?:[. :/]|$)", windows_path, re.I,
    )):
        raise ValueError(f"{label} must be a local file path, not a Windows device or ADS path.")


def _windows_drive_is_remote(drive: str) -> bool:
    if os.name != "nt" or not drive:
        return False
    drive_type = ctypes.windll.kernel32.GetDriveTypeW
    drive_type.argtypes = (wintypes.LPCWSTR,)
    drive_type.restype = wintypes.UINT
    return drive_type(drive + "/") == 4  # DRIVE_REMOTE


def check_image_inputs(images: list[str] | None, cwd: Path | str, add_dir: list[str] | None = None) -> None:
    if images is None:
        return
    if not isinstance(images, list) or len(images) > 4:
        raise ValueError("images must be a list of at most 4 local image paths.")
    if images:
        labeled = [(image, f"Image {index}") for index, image in enumerate(images, 1)]
        labeled.extend((root, "Image authorization root") for root in (str(cwd), *(add_dir or ())))
        for path, label in labeled:
            _check_image_path_syntax(path, label)
        # 盘符映射不是 UNC 字符串，不通过 resolve/open 探测它是否为远程盘。
        drives = {drive.upper() for path, _ in labeled if (drive := ntpath.splitdrive(path)[0])}
        if any(_windows_drive_is_remote(drive) for drive in drives):
            raise ValueError("Image attachments must not use a mapped network drive.")


def _open_local_image(path: Path, flags: int) -> int:
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        return os.open(path, flags)
    # 相对目录 FD 逐级打开，拒绝校验后被替换的上级符号链接。
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directory_flags)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags, dir_fd=parent)
    finally:
        os.close(parent)


def _image_fd_matches_path(fd: int, path: Path, info: os.stat_result, opened_at: os.stat_result) -> bool:
    if os.name != "nt":
        return os.path.samestat(info, opened_at)
    import msvcrt

    # Windows 无 O_NOFOLLOW/dir_fd；以现有句柄的最终路径核对真实打开的文件。
    get_final_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    get_final_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_final_path(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
    if not 0 < length < len(buffer):
        return False
    return Path(buffer.value.removeprefix(chr(92) * 2 + "?" + chr(92))) == path


def _check_no_remote_reparse_ancestors(candidate: Path, label: str, *, _depth: int = 0) -> None:
    if _depth > 16:
        raise ValueError(f"{label} traverses too many symbolic links.")
    absolute = candidate.absolute()
    parts = absolute.parts
    if not parts:
        return
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            break
        is_reparse = stat.S_ISLNK(st.st_mode) or bool(
            getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
        if not is_reparse:
            continue
        try:
            target = os.readlink(cur)
        except OSError as exc:
            raise ValueError(f"{label} traverses an unreadable reparse point.") from exc
        cleaned = target
        if cleaned.startswith("\\\\?\\UNC\\") or cleaned.startswith("//?/UNC/"):
            raise ValueError(f"{label} must not point to a network path.")
        if cleaned.startswith("\\\\?\\") and len(cleaned) >= 6 and cleaned[5] == ":":
            cleaned = cleaned[4:]
        _check_image_path_syntax(cleaned, label)
        drive = ntpath.splitdrive(cleaned)[0].upper()
        if drive and _windows_drive_is_remote(drive):
            raise ValueError(f"{label} must not point to a mapped network drive.")
        next_target = Path(cleaned) if Path(cleaned).is_absolute() else (cur.parent / cleaned)
        _check_no_remote_reparse_ancestors(next_target, label, _depth=_depth + 1)


def validate_image_attachments(
    images: list[str] | None, cwd: Path, add_dir: list[str] | None = None, staging_dir: Path | None = None,
) -> list[dict[str, Any]]:
    check_image_inputs(images, cwd, add_dir)
    if not images:
        return []
    if staging_dir is not None:
        _check_image_path_syntax(str(staging_dir), "Image staging directory")
        staging_dir = staging_dir.absolute()
        if _windows_drive_is_remote(staging_dir.drive):
            raise ValueError("Image staging directory must not use a mapped network drive.")
        if "," in str(staging_dir):
            raise ValueError("Image staging directory must not contain commas.")
    _check_no_remote_reparse_ancestors(cwd, "Image authorization root")
    for extra in add_dir or ():
        _check_no_remote_reparse_ancestors(cwd / extra, "Image authorization root")
    for index, image in enumerate(images, 1):
        _check_no_remote_reparse_ancestors(cwd / image, f"Image {index}")
    roots = [cwd.resolve(), *((cwd / path).resolve() for path in add_dir or [])]
    limit = 10 * 1024 * 1024
    total = 0
    metadata = []
    for index, image in enumerate(images, 1):
        label = f"Image {index}"
        try:
            path = (cwd / image).resolve(strict=True)
            if not any(path.is_relative_to(root) for root in roots):
                raise ValueError(f"{label} is outside the authorized working directories.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(_open_local_image(path, flags), "rb", buffering=0) as stream:
                info = os.fstat(stream.fileno())
                opened_at = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or not stat.S_ISREG(opened_at.st_mode)
                        or getattr(opened_at, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or not _image_fd_matches_path(stream.fileno(), path, info, opened_at)
                        or path.resolve(strict=True) != path):
                    raise ValueError(f"{label} must be a readable regular file in an authorized directory.")
                quota = min(limit, 2 * limit - total)
                limit_error = (f"{label} exceeds 10 MiB." if quota == limit
                               else "Image attachments exceed 20 MiB in total.")
                if info.st_size > quota:
                    raise ValueError(limit_error)
                header = stream.read(min(8, quota + 1))
                if len(header) > quota:
                    raise ValueError(limit_error)
                if header == b"\x89PNG\r\n\x1a\n":
                    mime, ext = "image/png", ".png"
                elif header.startswith(b"\xff\xd8\xff"):
                    mime, ext = "image/jpeg", ".jpg"
                else:
                    raise ValueError(f"{label} is not a PNG or JPEG file.")
                staged = staging_dir / f"img_{index:02d}{ext}" if staging_dir is not None else None
                tmp = None
                size = len(header)
                try:
                    with ExitStack() as output:
                        sink = None
                        if staged is not None:
                            staging_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                            if codex_catalog._is_link_or_reparse_point(staging_dir):
                                raise ValueError("Image staging directory must not be linked.")
                            sink = output.enter_context(tempfile.NamedTemporaryFile(dir=staging_dir, delete=False))
                            tmp = Path(sink.name)
                            sink.write(header)
                        # 只转存已验证打开的 FD；多读一字节仅用于拒绝 fstat 后增长的文件。
                        while chunk := stream.read(min(64 * 1024, quota - size + 1)):
                            size += len(chunk)
                            if size > quota:
                                raise ValueError(limit_error)
                            if sink is not None:
                                sink.write(chunk)
                    if tmp is not None:
                        os.replace(tmp, staged)
                finally:
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{label} could not be read or staged as a regular file.") from exc
        total += size
        attachment = {"path": str(path), "name": path.name, "size": size, "mime": mime}
        if staged is not None:
            attachment["staged_path"] = str(staged)
        metadata.append(attachment)
    return metadata


_GIT_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE)


def _review_git(cwd: Path, args: list[str], error: str) -> bytes:
    try:
        argv, env = _git_invocation(cwd, ["-c", "core.fsmonitor=false", *args])
        result = subprocess.run(argv, env=env, capture_output=True, timeout=10, **_silent_subprocess_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(error) from exc
    if result.returncode != 0:
        raise ValueError(error)
    return result.stdout


def compute_uncommitted_fingerprint(cwd: Path) -> str:
    """Hash the baseline, staged and unstaged patches, and untracked contents."""
    error = "Cannot fingerprint the Git worktree."
    root = Path(os.fsdecode(_review_git(cwd, ["rev-parse", "--show-toplevel"], error).removesuffix(b"\n"))).resolve()
    digest = hashlib.sha256()
    diff = ["diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-color", "--ignore-submodules=none"]
    for args in (["rev-parse", "--verify", "HEAD"], [*diff, "--cached", "HEAD", "--"], [*diff, "--"]):
        digest.update(_review_git(root, args, error))
        digest.update(b"\0")
    names = _review_git(root, ["ls-files", "--others", "--exclude-standard", "-z", "--"], error)
    for name in sorted(filter(None, names.split(b"\0"))):
        path = root / os.fsdecode(name)
        digest.update(name + b"\0")
        try:
            if not path.is_relative_to(root) or path.parent.resolve() != path.parent:
                raise ValueError(error)
            before = path.lstat()
            if stat.S_ISLNK(before.st_mode):
                digest.update(b"link\0" + os.fsencode(os.readlink(path)))
            elif stat.S_ISREG(before.st_mode) and not codex_catalog._is_link_or_reparse_point(path):
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(_open_local_image(path, flags), "rb") as stream:
                    opened, info = path.lstat(), os.fstat(stream.fileno())
                    if (not stat.S_ISREG(info.st_mode) or not os.path.samestat(before, opened)
                            or codex_catalog._is_link_or_reparse_point(path)
                            or not _image_fd_matches_path(stream.fileno(), path, info, opened)):
                        raise ValueError(error)
                    digest.update(str(stat.S_IMODE(info.st_mode)).encode("ascii") + b"\0")
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
            else:
                digest.update(str((before.st_mode, before.st_size, before.st_mtime_ns)).encode("ascii"))
        except (OSError, RuntimeError) as exc:
            raise ValueError(error) from exc
        digest.update(b"\0")
    return digest.hexdigest()


def validate_review_target(cwd: Path, review_target: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a native review target before it reaches Git or Codex argv."""
    if not isinstance(review_target, Mapping):
        raise ValueError("review_target must be an object.")
    kind = review_target.get("kind")
    if kind not in ("uncommitted", "base", "commit"):
        raise ValueError("review_target.kind must be 'uncommitted', 'base', or 'commit'.")
    field = {"base": "ref", "commit": "sha"}.get(kind)
    if set(review_target) != ({"kind", field} if field else {"kind"}):
        raise ValueError("review_target contains unsupported or missing fields.")
    value = review_target.get(field) if field else "HEAD"
    if (not isinstance(value, str) or not value or value.startswith("-")
            or any(unicodedata.category(ch) in ("Cc", "Cs") for ch in value)):
        raise ValueError(f"review_target {field} must be a non-empty non-option string without control characters.")
    root_bytes = _review_git(cwd, ["rev-parse", "--show-toplevel"], "review_target requires a Git worktree.")
    root = Path(os.fsdecode(root_bytes.removesuffix(b"\n"))).resolve()
    error = f"review_target {field or 'HEAD'} does not resolve to a Git commit."
    oid = _review_git(root, ["rev-parse", "--verify", "--end-of-options", f"{value}^{{commit}}"], error).decode(
        "ascii", errors="replace").strip()
    if not _GIT_OID_RE.fullmatch(oid):
        raise ValueError(error)
    return {**review_target, "repo_root": str(root), "base_oid": oid.lower(),
            "initial_fingerprint": compute_uncommitted_fingerprint(root) if not field else None}


def normalize_session_uuid(session_id: str) -> str:
    if not isinstance(session_id, str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", session_id,
    ):
        raise ValueError("A valid Codex session UUID is required.")
    return str(uuid.UUID(session_id))


def archive_codex_thread(
    codex_bin: str, session_id: str, *, env: Mapping[str, str] | None = None,
) -> tuple[bool, str | None]:
    try:
        result = subprocess.run(
            [*_codex_launcher(codex_bin), "archive", normalize_session_uuid(session_id)],
            env=env, capture_output=True, timeout=5, **_silent_subprocess_kwargs(),
        )
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return (True, None) if result.returncode == 0 else (False, f"Codex archive exited with code {result.returncode}.")


class LaunchPlan(NamedTuple):
    argv: list[str]
    metadata: dict[str, Any]


def build_codex_command(
    codex_bin: str,
    cwd: Path,
    output_file: Path,
    *,
    subcommand: str = "exec",
    codex_home: Path | None = None,
    data_dir: Path | None = None,
    cli_model: str | None = None,
    cli_provider: str | None = None,
    cli_effort: str | None = None,
    preset: str | None = None,
    cli_mode: str | None = None,
    cli_config_mode: str | None = None,
    no_worker_profile: bool = False,
    persist: bool = False,
    raw: bool = False,
    search: bool = False,
    add_dir: list[str] | None = None,
    allow_ephemeral: bool = True,
    allow_thread_source: bool = True,
    allow_schema: bool = True,
    allow_extra_dirs: bool = True,
    allow_search: bool = True,
    allow_json: bool = True,
    check_git: bool = True,
    quiet: bool = True,
    resolved_config: dict[str, Any] | None = None,
    images: list[str] | None = None,
    staging_dir: Path | None = None,
    resume_last: bool = False,
    resume_session_id: str | None = None,
    fork_session_id: str | None = None,
    probe_minimal: bool = False,
    review_target: Mapping[str, Any] | None = None,
    handoff_images: Sequence[Mapping[str, Any]] = (),
    out_secret_env: dict[str, str] | None = None,
) -> LaunchPlan:
    """Build full Codex CLI command and resolution metadata consistently for CLI, MCP, and preview."""
    if fork_session_id is not None:
        if (subcommand != "exec" or resume_session_id is not None or resume_last or review_target is not None
                or probe_minimal or cli_mode != "read-only" or not persist):
            raise ValueError("A fork requires a fresh persistent read-only exec session.")
        fork_session_id = normalize_session_uuid(fork_session_id)
        subcommand = "fork"
        allow_ephemeral = allow_thread_source = False
    if review_target is not None:
        if probe_minimal or resume_session_id is not None or resume_last or images or handoff_images:
            raise ValueError("review_target cannot be combined with probe, resume, or images.")
        review_target = validate_review_target(cwd, review_target)
        subcommand, cli_mode, raw = "review", "read-only", False
        allow_schema = allow_json = allow_thread_source = allow_extra_dirs = allow_search = False
        add_dir = []
    if probe_minimal:
        if subcommand != "exec" or resume_session_id is not None or resume_last or images or handoff_images:
            raise ValueError("A connectivity probe must use fresh exec without attachments.")
        cli_mode, cli_config_mode = "read-only", "isolated"
        no_worker_profile, persist = False, False
        allow_ephemeral, allow_json = True, True
        allow_schema = allow_search = allow_thread_source = allow_extra_dirs = False
    check_image_inputs(images, cwd, add_dir if allow_extra_dirs else None)
    chome = get_codex_home(codex_home)
    ddir = get_plugin_data_dir(data_dir)

    if resume_session_id is not None:
        resume_session_id = normalize_session_uuid(resume_session_id)
    if resume_session_id or resume_last:
        subcommand = "resume"
        allow_ephemeral = allow_thread_source = False
    # 附件根目录与 CLI 授权目录使用相同的相对路径口径。
    extra_dirs = [str((cwd / path).resolve()) for path in add_dir or []] if allow_extra_dirs else []
    if images and handoff_images:
        raise ValueError("Provide either image paths or staged handoff images, not both.")
    attachments = ([dict(image) for image in handoff_images] if handoff_images
                   else validate_image_attachments(images, cwd, extra_dirs, staging_dir))
    image_args = [item.get("staged_path", item["path"]) for item in attachments]
    if any("," in path for path in image_args):
        raise ValueError("Image paths with commas must be staged before invoking Codex.")
    resolved_cfg = resolved_config if resolved_config is not None else codex_catalog.resolve_effective_run_config(
        chome,
        ddir,
        cli_model=cli_model,
        cli_provider=cli_provider,
        cli_effort=cli_effort,
        preset=preset,
        cli_mode=cli_mode,
        cli_config_mode=cli_config_mode,
    )
    if config_error := resolved_cfg["wb_cfg"].get("_config_error"):
        raise RuntimeError(f"Cannot use the workbench configuration: {config_error}")
    eff = resolved_cfg["effective"]
    req_cfg_mode = cli_config_mode or eff.get("config_mode") or "isolated"
    effective_config_mode = resolve_config_mode(req_cfg_mode, no_worker_profile, quiet)
    if probe_minimal and effective_config_mode != "isolated":
        raise RuntimeError("Isolated configuration is required for a connectivity probe.")
    eff_mode = "read-only" if probe_minimal or review_target is not None else eff.get("mode") or "write"
    sandbox = "read-only" if (subcommand == "review" or eff_mode == "read-only") else "workspace-write"

    structured = allow_schema and not raw
    if structured and not DEFAULT_SCHEMA.is_file():
        raise RuntimeError(f"Structured handoff schema is missing: {DEFAULT_SCHEMA}")
    capabilities = probe_cli_capabilities(codex_bin, env=build_worker_env(chome, ddir))
    capability_warning = None
    if not capabilities["probed"]:
        raise RuntimeError(
            "Unable to verify Codex CLI capabilities (`codex exec --help` failed or returned unrecognized output); refusing to launch."
        )
    supported = set(capabilities["flags"])
    if attachments and "image" not in capabilities["resume_flags" if subcommand == "resume" else "flags"]:
        raise ValueError(f"unsupported_image_flag: this Codex CLI does not support images for {subcommand}.")
    required = {"sandbox"}
    if effective_config_mode == "isolated":
        required.add("ignore_user_config")
    if allow_json:
        required.add("json")
    if structured:
        required.add("output_schema")
    if allow_ephemeral and not persist:
        required.add("ephemeral")
    missing = sorted("--" + name.replace("_", "-") for name in required - supported)
    if missing:
        raise RuntimeError("Incompatible Codex CLI; required flags are missing: " + ", ".join(missing))
    if allow_thread_source and subcommand == "exec" and "thread_source" not in supported:
        allow_thread_source = False
        capability_warning = "Codex CLI does not support --thread-source; omitting the optional display marker."
        _LOG.warning(capability_warning)

    cmd = _codex_launcher(codex_bin)
    if os.name == "nt" and Path(cmd[0]).suffix.lower() in (".cmd", ".bat"):
        if any(re.search(r'["%!&|<>^\r\n]', path) for path in image_args):
            raise ValueError("Image paths with shell metacharacters require the native Codex launcher on Windows.")
        if review_target is not None and re.search(r'["%!&|<>^]', review_target.get("ref") or review_target.get("sha") or ""):
            raise ValueError("Review refs with shell metacharacters require the native Codex launcher on Windows.")
    if allow_search and search:
        cmd.append("--search")
    cmd.append("exec")
    meta: dict[str, Any] = {
        "requested": resolved_cfg["requested"],
        "effective": {**eff, "config_mode": effective_config_mode, "mode": eff_mode},
        "catalog_path": resolved_cfg["catalog_path"],
        "warnings": list(resolved_cfg["warnings"]),
        "whitelisted_keys": [],
        "redacted_overrides": {},
        "images": attachments,
        "review_target": dict(review_target) if review_target is not None else None,
    }
    extra_instructions = resolved_cfg.get("preset_instructions")

    worker_profile_path = chome / "worker.config.toml"

    if effective_config_mode == "isolated":
        cmd.append("--ignore-user-config")
        overrides, iso_meta = codex_catalog.collect_isolated_overrides(
            chome,
            ddir,
            cli_model=cli_model,
            cli_provider=cli_provider,
            cli_effort=cli_effort,
            preset=preset,
            cli_mode=eff_mode,
            cli_config_mode=effective_config_mode,
            extra_instructions=extra_instructions,
            probe_minimal=probe_minimal,
            resolved_config=resolved_cfg if probe_minimal else None,
            out_secret_env=out_secret_env,
        )
        for key, val in overrides:
            cmd.extend(["-c", f"{key}={codex_catalog.to_toml_literal(val)}"])
        meta["whitelisted_keys"] = iso_meta["whitelisted_keys"]
        meta["redacted_overrides"] = iso_meta["redacted_overrides"]
        meta["provider_keys"] = iso_meta["provider_keys"]
        meta["warnings"] = iso_meta["warnings"]
    elif effective_config_mode == "profile":
        if worker_profile_path.is_file():
            cmd.extend(["-p", "worker"])
        if eff.get("model"):
            cmd.extend(["-m", str(eff["model"])])
        if eff.get("provider"):
            cmd.extend(["-c", f"model_provider={codex_catalog.to_toml_literal(eff['provider'])}"])
        if eff.get("effort"):
            cmd.extend(["-c", f"model_reasoning_effort={codex_catalog.to_toml_literal(eff['effort'])}"])
    else:  # inherit
        if eff.get("model"):
            cmd.extend(["-m", str(eff["model"])])
        if eff.get("provider"):
            cmd.extend(["-c", f"model_provider={codex_catalog.to_toml_literal(eff['provider'])}"])
        if eff.get("effort"):
            cmd.extend(["-c", f"model_reasoning_effort={codex_catalog.to_toml_literal(eff['effort'])}"])

    if effective_config_mode in ("profile", "inherit"):
        wb_cfg = resolved_cfg["wb_cfg"]
        worker_cfg = resolved_cfg["worker_cfg"]
        active_provider = eff.get("provider")
        if isinstance(active_provider, str) and active_provider:
            merged_provider = codex_catalog._merged_provider_config(
                resolved_cfg.get("base_cfg") or {}, worker_cfg or {}, active_provider,
            )
            raw_base_url = merged_provider.get("base_url")
            if isinstance(raw_base_url, str) and raw_base_url.strip():
                codex_catalog.validate_secret_free_url(
                    raw_base_url, label=f"model_providers.{active_provider}.base_url",
                )
            raw_qparams = merged_provider.get("query_params")
            if isinstance(raw_qparams, Mapping):
                for q_key in raw_qparams:
                    if isinstance(q_key, str) and codex_catalog._is_sensitive_query_key(q_key):
                        raise ValueError(f"model_providers.{active_provider}.query_params.{q_key} must not contain credentials.")
        cmd.extend(["-c", "features.browser_use=false", "-c", "features.computer_use=false"])
        allow_nested = bool((wb_cfg.get("mapping") or {}).get("allow_nested_subagents", False))
        if not allow_nested:
            cmd.extend(["-c", "agents.enabled=false"])
            cmd.extend(["-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false"])
        dev_inst = codex_catalog.build_worker_developer_instructions(
            worker_cfg, allow_nested=allow_nested, extra_instructions=extra_instructions,
        )
        cmd.extend(["-c", f"developer_instructions={codex_catalog.to_toml_literal(dev_inst)}"])

    raw_overrides = [cmd[index + 1] for index, arg in enumerate(cmd[:-1]) if arg == "-c"]
    meta["raw_overrides_digest"] = hashlib.sha256(
        json.dumps(raw_overrides, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    if capability_warning:
        meta["warnings"].append(capability_warning)
    cmd.extend(["-s", sandbox])
    cmd.extend(["-C", str(cwd)])
    for extra_dir in extra_dirs:
        cmd.extend(["--add-dir", extra_dir])
    if probe_minimal or (check_git and not is_git_repo(cwd)):
        cmd.append("--skip-git-repo-check")
    if allow_thread_source and subcommand == "exec":
        cmd.extend(["--thread-source", "subagent"])
    if allow_ephemeral and not persist:
        cmd.append("--ephemeral")
    if structured:
        cmd.extend(["--output-schema", str(DEFAULT_SCHEMA)])
    image_flags = [f"--image={path}" for path in image_args]
    if not (resume_session_id or resume_last or fork_session_id):
        cmd.extend(image_flags)
    if allow_json:
        cmd.append("--json")
    cmd.extend(["-o", str(output_file)])
    if review_target is not None:
        cmd.append("review")
        kind = review_target["kind"]
        if kind == "uncommitted":
            cmd.append("--uncommitted")
        elif kind == "base":
            cmd.extend(["--base", review_target["ref"]])
        else:
            cmd.extend(["--commit", review_target["sha"]])
    if resume_session_id or resume_last:
        cmd.extend(["resume", *image_flags])
    if resume_last:
        cmd.append("--last")
    if resume_last:
        cmd.append("-")
    elif resume_session_id:
        cmd.extend([resume_session_id, "-"])
    elif fork_session_id:
        cmd.extend(["fork", *image_flags, fork_session_id, "-"])
    elif subcommand == "exec":
        cmd.append("-")

    return LaunchPlan(cmd, meta)


def classify_terminal_result(
    *, raw: bool, exit_code: int, timed_out: bool, cancelled: bool, parsed_result: Any, error: str | None,
) -> tuple[str, str | None]:
    if cancelled:
        return "cancelled", "Cancelled by user."
    if timed_out:
        return "error", error or "Timed out."
    if exit_code != 0:
        return "error", error or f"codex exited with code {exit_code}"
    if raw:
        return "done", None
    if isinstance(parsed_result, dict):
        required = {"status", "summary", "changed_files", "verification", "risks", "next_steps"}
        if (set(parsed_result) == required and parsed_result.get("status") in ("done", "partial", "blocked")
                and isinstance(parsed_result.get("summary"), str) and parsed_result["summary"].strip()
                and all(isinstance(parsed_result.get(key), list) for key in required - {"status", "summary"})):
            status = parsed_result["status"]
            return status, truncate_text(parsed_result["summary"], 300) if status != "done" else None
    return "error", "Structured handoff output missing required fields or invalid schema"


@contextmanager
def run_state_lock(state_path: Path, *, lock_name: str = ".state.lock") -> Iterator[None]:
    # 所有状态写入与取消登记共用同一把锁，避免检查哨兵后、原子替换前的竞态。
    lock_path = state_path.with_name(lock_name)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        info = lock_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Lock path must be a regular file, not a link or reparse point.")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_run_cancellation(state_path: Path) -> dict[str, Any] | None:
    flag_path = state_path.with_name("cancel.flag")
    if flag_path.is_symlink() or not flag_path.is_file():
        return None
    return codex_catalog._read_json_object(flag_path, reject_symlink=True)


def apply_run_cancellation(payload: dict[str, Any], flag: dict[str, Any]) -> None:
    finished_at = flag.get("cancelled_at")
    if type(finished_at) not in (int, float):
        finished_at = time.time()
    reason = flag.get("reason")
    payload.update(status="cancelled", ok=False, pid=None, remaining_timeout_sec=None, in_flight_command=None,
                   health="healthy", health_reason=None, idle_sec=None, finished_at=finished_at, updated_at=finished_at,
                   error=reason if isinstance(reason, str) and reason else "Cancelled by user.")
    if not payload.get("raw"):
        review = payload.get("review_result")
        if isinstance(review, dict) and review.get("verdict") == "inconclusive":
            payload["result"] = review
        else:
            payload["result"] = None
            if "review_result" in payload:
                payload["review_result"] = None
        if "diagnostic_output" in payload:
            payload["diagnostic_output"] = None
    if isinstance(started_at := payload.get("started_at"), (int, float)):
        payload["duration_sec"] = payload["elapsed_sec"] = round(max(0.0, finished_at - started_at), 2)


def write_run_snapshot(
    state_path: Path, payload: dict[str, Any], *, preserve_cancelled: bool = True,
) -> dict[str, Any] | None:
    """Persist a snapshot without replacing a cancellation committed by another process."""
    with run_state_lock(state_path):
        flag = read_run_cancellation(state_path)
        if flag is not None:
            apply_run_cancellation(payload, flag)
            if preserve_cancelled and codex_catalog._read_json_object(state_path).get("status") == "cancelled":
                return flag
        codex_catalog.atomic_write_text(state_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return flag


class PanelStateSyncer:
    """Best-effort atomic sync of live CLI run progress into the Agy Codex MCP panel runs dir."""

    def __init__(self, runs_dir: Path, meta: dict[str, Any]) -> None:
        self.run_id = str(meta["run_id"])
        self.owner_instance_id = uuid.uuid4().hex
        self.state_path = runs_dir / self.run_id / "state.json"
        self.events_path = runs_dir / self.run_id / "events.jsonl"
        self.started_at = float(meta.get("started_at") or time.time())
        self._last_state_write = 0.0
        self.events: list[dict[str, Any]] = []
        self.seq = 0
        prompt_str = str(meta.get("prompt") or "")
        cwd_str = str(meta.get("cwd") or ".")
        self.state: dict[str, Any] = {
            "run_id": self.run_id,
            "source": "cli",
            "pid": None,
            "process_create_time": None,
            "owner_instance_id": None,
            "owner_pid": os.getpid(),
            "owner_process_create_time": get_process_create_time(os.getpid()),
            "ok": False,
            "status": "running",
            "title": meta.get("title") or derive_short_title(prompt_str, 16),
            "role": meta.get("role")
            or ("只读探索" if meta.get("mode") == "read-only" else "代码实现"),
            "work_digest": truncate_text(prompt_str, 120),
            "parent_session_id": meta.get("parent_session_id") or "default",
            "parent_session_title": meta.get("parent_session_title") or Path(cwd_str).name,
            "closed": False,
            "closed_at": None,
            "closed_by": None,
            "cwd": meta.get("cwd"),
            "mode": meta.get("mode"),
            "config_mode": meta.get("config_mode"),
            "model": meta.get("model"),
            "provider": meta.get("provider"),
            "effort": meta.get("effort"),
            "preset": meta.get("preset"),
            "persist": bool(meta.get("persist", False)),
            "requested": meta.get("requested"),
            "effective": meta.get("effective"),
            "observed": {"model": None, "effort": None},
            "warnings": meta.get("warnings") or [],
            "prompt_preview": prompt_str[:180],
            "started_at": self.started_at,
            "finished_at": None,
            "elapsed_sec": 0.0,
            "duration_sec": None,
            "exit_code": None,
            "session_id": None,
            "tokens_used": None,
            "usage": None,
            "usage_source": "none",
            "worktree": meta.get("worktree"),
            "result": None,
            "error": None,
            "log_file": meta.get("log_file"),
            "output_file": meta.get("output_file"),
        }

    def write(self, *, force: bool = False) -> None:
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_state_write) < 0.25:
            return
        try:
            if self.state["duration_sec"] is None:
                self.state["elapsed_sec"] = round(max(0.0, time.time() - self.started_at), 2)
            payload = {**self.state, "seq": self.seq}
            if write_run_snapshot(self.state_path, payload) is not None:
                payload.pop("seq")
                self.state.update(payload)
            self._last_state_write = time.monotonic()
        except (OSError, ValueError):
            pass

    def append_event(self, payload: dict[str, Any]) -> None:
        self.seq += 1
        payload["seq"] = self.seq
        payload.setdefault("ts", round(max(0.0, time.time() - self.started_at), 2))
        self.events.append(payload)
        try:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def was_cancelled_externally(self) -> bool:
        return read_run_cancellation(self.state_path) is not None


def emit_progress(quiet: bool, message: str) -> None:
    if not quiet:
        print(f"[codex] {message}", file=sys.stderr, flush=True)


def run_codex(
    cmd: list[str],
    log_file: Path,
    output_file: Path,
    timeout: int | None,
    *,
    quiet: bool,
    fallback_model: str | None = None,
    panel_meta: dict[str, Any] | None = None,
    data_dir: Path | str | None = None,
    stdin_prompt: str | None = None,
    raw: bool = False,
    cwd: Path | None = None,
    codex_home: Path | None = None,
    worktree: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Execute Codex CLI via Popen, stream milestones to stderr, and capture telemetry."""
    env = build_worker_env(get_codex_home(codex_home), get_plugin_data_dir(data_dir), cwd, worktree=worktree)
    if extra_env:
        env.update(extra_env)
    start = time.monotonic()
    timed_out = False
    log_lines: list[str] = []

    syncer = (
        PanelStateSyncer(get_shared_runs_dir(data_dir), panel_meta)
        if panel_meta is not None
        else None
    )

    session_id: str | None = None
    last_agent_message = ""
    worker_error: str | None = None
    observed_model: str | None = None
    observed_effort: str | None = None
    usage_totals = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    saw_usage = False

    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.PIPE if stdin_prompt is not None else subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "env": env,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except (OSError, ValueError):
        if worktree is not None and not rollback_new_worktree(worktree):
            _LOG.warning("Could not roll back the new worktree: %s", worktree["path"])
        raise
    if syncer is not None:
        syncer.state.update(
            pid=proc.pid,
            process_create_time=get_process_create_time(proc.pid),
            owner_instance_id=syncer.owner_instance_id,
            owner_pid=os.getpid(),
            owner_process_create_time=get_process_create_time(os.getpid()),
        )
        syncer.write(force=True)
    write_prompt_to_stdin(proc, stdin_prompt)

    def on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        emit_progress(quiet, f"timeout after {timeout}s; terminating process tree")
        terminate_process_tree(proc)

    timer: threading.Timer | None = None
    if timeout and timeout > 0:
        timer = threading.Timer(timeout, on_timeout)
        timer.daemon = True
        timer.start()

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            log_lines.append(raw_line)
            stripped = raw_line.strip()
            if not stripped:
                continue

            if stripped.startswith("{"):
                try:
                    event = json.loads(stripped)
                except json.JSONDecodeError:
                    event = None
                if isinstance(event, dict):
                    etype = event.get("type")
                    if isinstance(event.get("model"), str) and event["model"].strip():
                        observed_model = event["model"].strip()
                    if isinstance(event.get("reasoning_effort"), str) and event["reasoning_effort"].strip():
                        observed_effort = event["reasoning_effort"].strip()
                    if etype == "thread.started":
                        tid = event.get("thread_id")
                        if isinstance(tid, str) and tid:
                            session_id = tid
                            emit_progress(quiet, f"session={tid}")
                            if syncer is not None:
                                syncer.state["session_id"] = tid
                                syncer.append_event({"kind": "session", "session_id": tid})
                                syncer.write(force=True)
                    elif etype in ("item.started", "item.completed"):
                        item = event.get("item") or {}
                        item_id = str(item.get("id") or "")
                        itype = str(item.get("type") or "")
                        if itype == "command_execution":
                            raw_cmd = str(item.get("command") or "")
                            cmd_txt = truncate_text(raw_cmd, 100)
                            if etype == "item.started":
                                emit_progress(quiet, f"run: {cmd_txt}")
                            else:
                                emit_progress(
                                    quiet, f"done (exit={item.get('exit_code')}): {cmd_txt}"
                                )
                            if syncer is not None:
                                syncer.append_event(
                                    {
                                        "kind": "command",
                                        "item_id": item_id,
                                        "command": raw_cmd,
                                        "display_command": strip_shell_wrapper(raw_cmd),
                                        "status": str(item.get("status") or ""),
                                        "exit_code": item.get("exit_code"),
                                        "output": str(item.get("aggregated_output") or "")[:12000],
                                    }
                                )
                                syncer.write()
                        elif itype == "file_change":
                            if etype == "item.completed":
                                emit_progress(quiet, itype)
                            if syncer is not None:
                                changes = item.get("changes") or []
                                norm_changes = [
                                    {
                                        "path": str(c.get("path") or ""),
                                        "kind": str(c.get("kind") or "modify"),
                                    }
                                    for c in changes
                                    if isinstance(c, dict)
                                ]
                                syncer.append_event(
                                    {
                                        "kind": "file_change",
                                        "item_id": item_id,
                                        "status": str(item.get("status") or ""),
                                        "changes": norm_changes,
                                    }
                                )
                                syncer.write()
                        elif itype == "agent_message" and etype == "item.completed":
                            txt = item.get("text")
                            if isinstance(txt, str):
                                last_agent_message = txt
                                if syncer is not None and txt.strip() and not is_structured_handoff_text(txt):
                                    syncer.append_event(
                                        {
                                            "kind": "commentary",
                                            "item_id": item_id,
                                            "text": txt.strip(),
                                        }
                                    )
                                    syncer.write()
                        elif itype == "mcp_tool_call":
                            mcp_ev, obs_m, obs_e = extract_mcp_tool_call_event(item)
                            if obs_m:
                                observed_model = obs_m
                            if obs_e:
                                observed_effort = obs_e
                            if etype == "item.started":
                                emit_progress(quiet, f"mcp: {mcp_ev['display_command']}")
                            else:
                                emit_progress(
                                    quiet,
                                    f"mcp done (exit={mcp_ev['exit_code']}): {mcp_ev['display_command']}",
                                )
                            if syncer is not None:
                                syncer.append_event(mcp_ev)
                                syncer.write()
                        elif etype == "item.completed" and itype:
                            emit_progress(quiet, itype)
                    elif etype == "turn.completed":
                        u = event.get("usage")
                        if isinstance(u, dict):
                            saw_usage = True
                            in_t = int(u.get("input_tokens") or 0)
                            c_t = int(u.get("cached_input_tokens") or 0)
                            out_t = int(u.get("output_tokens") or 0)
                            r_t = int(u.get("reasoning_output_tokens") or 0)
                            usage_totals["input_tokens"] += in_t
                            usage_totals["cached_input_tokens"] += c_t
                            usage_totals["output_tokens"] += out_t
                            usage_totals["reasoning_output_tokens"] += r_t
                            emit_progress(
                                quiet, f"turn done (in={in_t}, cached={c_t}, out={out_t})"
                            )
                            if syncer is not None:
                                syncer.state["usage"] = dict(usage_totals)
                                syncer.state["usage_source"] = "turn.completed"
                                syncer.state["tokens_used"] = (
                                    usage_totals["input_tokens"] + usage_totals["output_tokens"]
                                )
                                syncer.append_event(
                                    {
                                        "kind": "turn_done",
                                        "usage": {
                                            "input_tokens": in_t,
                                            "cached_input_tokens": c_t,
                                            "output_tokens": out_t,
                                            "reasoning_output_tokens": r_t,
                                        },
                                    }
                                )
                                syncer.write()
                    elif etype in ("error", "turn.failed"):
                        err_obj = event.get("error")
                        msg = (
                            event.get("message")
                            or (err_obj.get("message") if isinstance(err_obj, dict) else None)
                            or stripped
                        )
                        worker_error = str(msg)
                        emit_progress(quiet, f"error: {truncate_text(worker_error, 160)}")
                        if syncer is not None:
                            syncer.state["error"] = str(msg)
                            syncer.append_event({"kind": "error", "message": str(msg)})
                            syncer.write(force=True)
                    continue

            if "ERROR" in stripped or "fatal" in stripped.lower():
                emit_progress(quiet, truncate_text(stripped, 160))
                if syncer is not None:
                    syncer.append_event({"kind": "log", "text": stripped})
                    syncer.write(force=True)

        if timed_out and proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                terminate_process_tree(proc)
                proc.wait(timeout=5)
        else:
            proc.wait()
    finally:
        if timer is not None:
            timer.cancel()
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

    if timed_out:
        log_lines.append(f"\n[codex_run] Timed out after {timeout}s\n")

    exit_code = 124 if timed_out else (proc.returncode if proc.returncode is not None else 1)
    duration_sec = round(time.monotonic() - start, 2)
    combined_log = "".join(log_lines)
    log_file.write_text(combined_log, encoding="utf-8", newline="\n")

    raw_output = output_file.read_text(encoding="utf-8").strip() if output_file.is_file() else ""
    cancelled = syncer is not None and syncer.was_cancelled_externally()
    parsed_result, handoff_warnings = resolve_handoff_output(
        raw_output, last_agent_message, raw=raw, exit_code=exit_code, timed_out=timed_out, cancelled=cancelled,
    )

    fallback = parse_telemetry(combined_log)
    resolved_session = session_id or fallback["session_id"]
    resolved_tokens = (
        usage_totals["input_tokens"] + usage_totals["output_tokens"]
        if saw_usage
        else fallback["tokens_used"]
    )
    obs_model = observed_model or fallback["model"]
    obs_effort = observed_effort or fallback["effort"]
    resolved_model = obs_model or fallback_model

    handoff_summary = parsed_result.get("summary") if isinstance(parsed_result, dict) else None
    if not isinstance(handoff_summary, str) or not handoff_summary.strip():
        handoff_summary = None
    final_status, err_msg = classify_terminal_result(
        raw=raw, exit_code=exit_code, timed_out=timed_out,
        cancelled=cancelled, parsed_result=parsed_result,
        error=f"Timed out after {timeout}s" if timed_out else worker_error,
    )
    if syncer is not None:
        digest_src = handoff_summary or err_msg or str(syncer.state.get("work_digest") or "")
        syncer.state.update(
            {
                "pid": None,
                "ok": final_status == "done",
                "status": final_status,
                "model": resolved_model,
                "observed": {"model": obs_model, "effort": obs_effort},
                "work_digest": truncate_text(digest_src, 120),
                "finished_at": time.time(),
                "duration_sec": duration_sec,
                "elapsed_sec": duration_sec,
                "exit_code": exit_code,
                "session_id": resolved_session,
                "tokens_used": resolved_tokens,
                "usage": dict(usage_totals) if saw_usage else None,
                "result": parsed_result,
                "warnings": [*syncer.state["warnings"], *handoff_warnings],
                "error": err_msg,
            }
        )
        syncer.write(force=True)
        final_status, err_msg = syncer.state["status"], syncer.state["error"]

    summary: dict[str, Any] = {
        "ok": final_status == "done",
        "status": final_status,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": duration_sec,
        "model": resolved_model,
        "observed": {"model": obs_model, "effort": obs_effort},
        "session_id": resolved_session,
        "tokens_used": resolved_tokens,
        "usage_source": "turn.completed" if saw_usage else "none",
        "result": parsed_result,
        "warnings": handoff_warnings,
        "error": err_msg,
        "output_file": str(output_file),
        "log_file": str(log_file),
    }
    if saw_usage:
        summary["usage"] = usage_totals
    return summary


def preview_command_report(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    model: str | None = None,
    provider: str | None = None,
    effort: str | None = None,
    preset: str | None = None,
    config_mode: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Build a dry-run preview of the redacted Codex command and resolved config."""
    try:
        codex_bin = find_codex_bin()
    except FileNotFoundError:
        codex_bin = "codex"

    cmd, meta = build_codex_command(
        codex_bin,
        Path("."),
        Path("output.json"),
        codex_home=codex_home,
        data_dir=data_dir,
        cli_model=model,
        cli_provider=provider,
        cli_effort=effort,
        preset=preset,
        cli_mode=mode,
        cli_config_mode=config_mode,
        check_git=False,
        quiet=True,
    )
    redacted_cmd = sanitize_command_for_meta(cmd, has_prompt=False)
    return {
        "command": redacted_cmd,
        "command_line": " ".join(
            shlex.quote(tok) if os.name != "nt" else (f'"{tok}"' if " " in tok else tok)
            for tok in redacted_cmd
        ),
        **meta,
    }


def doctor_report(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate local prerequisites and return structured health check report (secrets redacted)."""
    chome = get_codex_home(codex_home)
    ddir = get_plugin_data_dir(data_dir)
    env = build_exec_env()
    checks: dict[str, dict[str, Any]] = {}
    all_required_ok = True

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks["python"] = {
        "ok": sys.version_info >= (3, 11),
        "required": True,
        "version": py_ver,
        "tomllib_available": codex_catalog.tomllib is not None,
    }
    if not checks["python"]["ok"]:
        all_required_ok = False

    npm_bin = find_npm_bin(env)
    npm_ver: str | None = None
    if npm_bin:
        try:
            npm = subprocess.run(
                [npm_bin, "--version"], env=env, shell=False, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=5, **_silent_subprocess_kwargs(),
            )
            version = npm.stdout.strip()
            if npm.returncode == 0 and re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.+-]+)?", version):
                npm_ver = version
        except (OSError, subprocess.SubprocessError):
            pass
    checks["npm"] = {"ok": bool(npm_bin), "required": False, "path": npm_bin, "version": npm_ver}

    codex_bin: str | None = None
    try:
        codex_bin = find_codex_bin()
        capabilities = probe_cli_capabilities(codex_bin, env=build_worker_env(chome, ddir))
        missing_required = sorted(_DEFAULT_RUN_CAPABILITIES - set(capabilities["flags"]))
        capabilities = {
            **capabilities,
            "default_run_supported": capabilities["probed"] and not missing_required,
            "missing_required": missing_required,
        }
        checks["codex_bin"] = {
            "ok": capabilities["version_ok"] and capabilities["default_run_supported"],
            "required": True,
            "path": codex_bin,
            "version": capabilities["version"],
            "capabilities": capabilities,
        }
    except Exception as exc:
        checks["codex_bin"] = {"ok": False, "required": True, "path": codex_bin, "error": str(exc)}
    if not checks["codex_bin"]["ok"]:
        all_required_ok = False

    # Config + catalog + models discovery
    base_cfg_path = chome / "config.toml"
    worker_cfg_path = chome / "worker.config.toml"
    _, base_err = codex_catalog.load_toml_file(base_cfg_path)
    _, worker_err = codex_catalog.load_toml_file(worker_cfg_path)

    disc: dict[str, Any] = {}
    iso_meta: dict[str, Any] = {}
    cfg_err: str | None = None
    if codex_catalog.tomllib is not None and not base_err and not worker_err:
        try:
            disc = codex_catalog.discover_models_and_config(chome, ddir)
            cfg_err = disc.get("workbench_config", {}).get("_config_error")
            if not cfg_err:
                _, iso_meta = codex_catalog.collect_isolated_overrides(chome, ddir)
        except Exception as exc:
            cfg_err = str(exc)

    config_ok = codex_catalog.tomllib is not None and not (base_err or worker_err or cfg_err)
    checks["config"] = {
        "ok": config_ok,
        "required": True,
        "codex_home": str(chome),
        "data_dir": str(ddir),
        "config_toml_exists": base_cfg_path.is_file(),
        "worker_config_exists": worker_cfg_path.is_file(),
        "catalog_mode": disc.get("catalog_mode"),
        "catalog_path": disc.get("catalog_path"),
        "catalog_loaded": bool(disc.get("catalog_loaded")),
        "models_cache_loaded": bool(disc.get("models_cache_loaded")),
        "all_models_count": disc.get("all_models_count", 0),
        "visible_models_count": disc.get("visible_models_count", 0),
        "hidden_models_count": disc.get("hidden_models_count", 0),
        "providers": disc.get("providers", []),
        "effective_defaults": disc.get("effective_defaults", {}),
        "redacted_overrides": iso_meta.get("redacted_overrides", {}),
        "warnings": (disc.get("warnings") or []) + (iso_meta.get("warnings") or []),
        "error": base_err or worker_err or cfg_err,
    }
    if not config_ok:
        all_required_ok = False

    auth_file = chome / "auth.json"
    try:
        auth_exists = auth_file.is_file() and auth_file.stat().st_size > 0
    except OSError:
        auth_exists = False
    auth = codex_catalog.check_active_provider_auth(chome, ddir, env=env)
    has_provider_auth = auth["ok"] and auth["source"] not in (
        "auth.json",
        "auth_not_required",
        "anonymous_endpoint",
    )
    checks["auth"] = {
        **auth,
        "required": not has_provider_auth
        and auth["source"] not in ("auth_not_required", "anonymous_endpoint"),
        "auth_json_exists": auth_exists,
        "provider_auth_configured": has_provider_auth,
        "path": str(auth_file),
        "hint": None if auth["ok"] else "Run 'codex login' or configure provider env_key/token in config.toml.",
    }
    if not auth["ok"]:
        all_required_ok = False

    # Schema
    schema_ok = False
    schema_err: str | None = None
    if DEFAULT_SCHEMA.is_file():
        try:
            json.loads(DEFAULT_SCHEMA.read_text(encoding="utf-8"))
            schema_ok = True
        except Exception as exc:
            schema_err = str(exc)
    else:
        schema_err = "Schema file missing"
    checks["schema"] = {
        "ok": schema_ok,
        "required": True,
        "path": str(DEFAULT_SCHEMA),
        "error": schema_err,
    }
    if not schema_ok:
        all_required_ok = False

    # Git (optional, required for --worktree)
    git_bin = find_git_bin(env)
    git_ok = False
    git_ver: str | None = None
    if git_bin:
        try:
            gp = subprocess.run(
                [git_bin, "--version"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                **_silent_subprocess_kwargs(),
            )
            git_ok = gp.returncode == 0
            git_ver = gp.stdout.strip()
        except Exception:
            git_ok = False
    checks["git"] = {"ok": git_ok, "required": False, "path": git_bin, "version": git_ver}

    # Local SQLite telemetry status (optional)
    db_path = codex_telemetry.find_latest_state_db(chome)
    checks["telemetry_db"] = {
        "ok": db_path is not None,
        "required": False,
        "path": str(db_path) if db_path else None,
        "hint": None if db_path else "No local state_*.sqlite found yet (optional).",
    }

    if not codex_bin:
        status, title, detail = "missing_cli", "尚未安装 Codex CLI", "安装 Codex CLI 后重新检查。"
    elif not checks["codex_bin"]["ok"]:
        status, title, detail = "outdated_cli", "需要升级 Codex CLI", "当前版本无法运行隔离的 Codex 任务，请升级后重试。"
    elif not (checks["python"]["ok"] and config_ok and schema_ok) or auth["source"] == "config":
        status, title, detail = "config_error", "配置需要修复", "检查下方诊断，修复配置或本地运行环境后重试。"
    elif not auth["ok"]:
        status, title, detail = "missing_auth", "未检测到 Codex 登录凭据", "运行 codex login 或设置当前模型提供方的凭据。"
    else:
        status, title, detail = "ready", "Codex CLI 已就绪", "已检测到兼容的 CLI 和可用的身份验证配置。"

    return {
        "ok": all_required_ok,
        "recommended_config_mode": "isolated" if codex_catalog.tomllib is not None else "profile",
        "checks": checks,
        "onboarding": {
            "status": status,
            "title": title,
            "detail": detail,
            "npm_available": bool(npm_bin),
            "npm_path": npm_bin,
            "install_command": "npm install -g @openai/codex",
            "upgrade_command": "npm install -g @openai/codex@latest",
            "docs_url": "https://developers.openai.com/codex/cli/",
        },
    }


def run_doctor() -> int:
    report = doctor_report()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def add_shared_options(parser: argparse.ArgumentParser, default_mode: str | None = None) -> None:
    parser.add_argument("-C", "--cwd", default=".", help="Working directory for Codex.")
    parser.add_argument(
        "--mode",
        choices=["write", "read-only"],
        default=default_mode,
        help="Sandbox mode (`write` or `read-only`).",
    )
    parser.add_argument(
        "--config-mode",
        choices=["isolated", "profile", "inherit"],
        default=None,
        help="Config isolation mode: isolated, profile, or inherit.",
    )
    parser.add_argument("-m", "--model", default=None, help="Override Codex model.")
    parser.add_argument("--provider", default=None, help="Override Codex model_provider.")
    parser.add_argument("--effort", default=None, help="Override model_reasoning_effort.")
    parser.add_argument("--preset", default=None, help="Role preset (explore/coding/frontend/review/debug/fast).")
    parser.add_argument("--persist", action="store_true", help="Keep session on disk (disable --ephemeral).")
    parser.add_argument("--add-dir", action="append", default=[], help="Extra writable directory.")
    parser.add_argument("--raw", action="store_true", help="Disable JSON output schema.")
    parser.add_argument("--search", action="store_true", help="Enable live web search.")
    parser.add_argument("--no-worker-profile", action="store_true", help="Alias for `--config-mode inherit`.")
    parser.add_argument("--quiet", action="store_true", help="Suppress live stderr progress milestones.")
    parser.add_argument("--no-panel-sync", action="store_true", help="Disable live sync to panel.")
    parser.add_argument("--timeout", type=int, default=600, help="Timeout in seconds (default: 600).")
    parser.add_argument("--log-dir", default=str(DEFAULT_LOG_ROOT), help="Directory for run logs.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Orchestrate OpenAI Codex CLI cleanly (Agy Codex).")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_exec = subparsers.add_parser("exec", help="Run a new non-interactive Codex task.")
    add_shared_options(p_exec, default_mode=None)
    p_exec.add_argument(
        "--worktree",
        nargs="?",
        const="",
        default=None,
        metavar="NAME",
        help="Run inside an isolated Git worktree.",
    )
    p_exec.add_argument("-i", "--image", action="append", help="Attach a local PNG or JPEG.")
    p_exec.add_argument("--prompt", default=None, help="Task prompt.")
    p_exec.add_argument("--prompt-file", default=None, help="File containing the task prompt.")

    p_resume = subparsers.add_parser("resume", help="Resume an existing Codex session.")
    add_shared_options(p_resume, default_mode=None)
    p_resume.add_argument("session_id", nargs="?", default=None, help="Session ID to resume.")
    p_resume.add_argument("--last", action="store_true", help="Resume the most recent session.")
    p_resume.add_argument("-i", "--image", action="append", help="Attach a local PNG or JPEG.")
    p_resume.add_argument("--prompt", default=None, help="Follow-up instructions.")
    p_resume.add_argument("--prompt-file", default=None, help="File containing follow-up instructions.")

    p_review = subparsers.add_parser("review", help="Run a read-only code review.")
    add_shared_options(p_review, default_mode="read-only")
    p_review.add_argument("--base", default=None, help="Review changes against a base branch.")
    p_review.add_argument("--commit", default=None, help="Review a specific commit SHA.")
    p_review.add_argument("--uncommitted", action="store_true", help="Review uncommitted changes.")
    p_review.add_argument("--prompt", default=None, help="Custom review instructions.")
    p_review.add_argument("--prompt-file", default=None, help="File containing custom review instructions.")

    subparsers.add_parser("doctor", help="Check local Codex CLI, auth, catalog, config, and SQLite health.")

    p_models = subparsers.add_parser("models", help="List visible Codex models, providers, and presets.")
    p_models.add_argument("--query", default="", help="Filter models by slug/display name.")
    p_models.add_argument("--provider", default="", help="Filter models by provider.")
    p_models.add_argument("--exclude-filtered", action="store_true", help="Hide excluded_models entries.")

    p_preview = subparsers.add_parser("preview", help="Dry-run preview of resolved Codex flags (redacted).")
    p_preview.add_argument("-m", "--model", default=None)
    p_preview.add_argument("--provider", default=None)
    p_preview.add_argument("--effort", default=None)
    p_preview.add_argument("--preset", default=None)
    p_preview.add_argument("--config-mode", choices=["isolated", "profile", "inherit"], default=None)
    p_preview.add_argument("--mode", choices=["write", "read-only"], default=None)

    args = parser.parse_args()
    if args.subcommand == "doctor":
        return run_doctor()
    if args.subcommand == "models":
        res = dict(
            codex_catalog.discover_models_and_config(
                get_codex_home(), get_plugin_data_dir(),
                query=args.query,
                provider=args.provider,
                include_hidden=False,
                include_excluded=not args.exclude_filtered,
            )
        )
        res.pop("hidden_models_count", None)
        res["all_models_count"] = res["visible_models_count"]
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.subcommand == "preview":
        res = preview_command_report(
            model=args.model,
            provider=args.provider,
            effort=args.effort,
            preset=args.preset,
            config_mode=args.config_mode,
            mode=args.mode,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    images = getattr(args, "image", None)
    check_image_inputs(images, args.cwd, args.add_dir)
    with ExitStack() as cleanup:
        staging_dir = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="agy-codex-images-"))) if images else None
        return _run_cli_task(args, images, staging_dir)


def _run_cli_task(args: argparse.Namespace, images: list[str] | None, staging_dir: Path | None) -> int:
    codex_bin = find_codex_bin()
    codex_home = get_codex_home()
    data_dir = get_plugin_data_dir()
    resolved = codex_catalog.resolve_effective_run_config(
        codex_home, data_dir, cli_model=args.model, cli_provider=args.provider, cli_effort=args.effort,
        preset=args.preset, cli_mode="read-only" if args.subcommand == "review" else args.mode,
        cli_config_mode=args.config_mode,
    )
    initial_cwd = Path(args.cwd).expanduser().resolve()
    if not initial_cwd.is_dir():
        raise ValueError(f"Working directory does not exist: {initial_cwd}")
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    run_dir = Path(args.log_dir) / run_id
    log_file = run_dir / "codex.log"
    output_file = run_dir / (
        "output.txt" if args.raw or args.subcommand == "review" else "output.json"
    )

    worktree_info: dict[str, str] | None = None
    cwd = initial_cwd
    wants_worktree = args.subcommand == "exec" and args.worktree is not None

    has_prompt = False
    prompt_text = ""
    secret_env: dict[str, str] = {}

    if args.subcommand == "exec":
        prompt_text = read_prompt(args.prompt, args.prompt_file)
        cmd, meta = build_codex_command(
            codex_bin,
            cwd,
            output_file,
            subcommand="exec",
            codex_home=codex_home,
            data_dir=data_dir,
            cli_model=args.model,
            cli_provider=args.provider,
            cli_effort=args.effort,
            preset=args.preset,
            cli_mode=args.mode,
            cli_config_mode=args.config_mode,
            no_worker_profile=args.no_worker_profile,
            persist=args.persist,
            raw=args.raw,
            search=args.search,
            add_dir=args.add_dir,
            allow_ephemeral=True,
            allow_schema=True,
            allow_extra_dirs=True,
            allow_search=True,
            allow_json=True,
            check_git=not wants_worktree,
            quiet=args.quiet,
            resolved_config=resolved, images=images, staging_dir=staging_dir,
            out_secret_env=secret_env,
        )
        has_prompt = True
    elif args.subcommand == "resume":
        if not args.last and not args.session_id:
            raise ValueError("Provide a session_id or pass --last.")
        prompt_text = read_prompt(args.prompt, args.prompt_file)
        cmd, meta = build_codex_command(
            codex_bin,
            cwd,
            output_file,
            subcommand="resume",
            codex_home=codex_home,
            data_dir=data_dir,
            cli_model=args.model,
            cli_provider=args.provider,
            cli_effort=args.effort,
            preset=args.preset,
            cli_mode=args.mode,
            cli_config_mode=args.config_mode,
            no_worker_profile=args.no_worker_profile,
            persist=args.persist,
            raw=args.raw,
            allow_ephemeral=False,
            allow_schema=True,
            allow_extra_dirs=False,
            allow_search=False,
            allow_json=True,
            check_git=True,
            quiet=args.quiet,
            resolved_config=resolved, images=images, staging_dir=staging_dir, resume_last=args.last,
            resume_session_id=None if args.last else args.session_id,
            out_secret_env=secret_env,
        )
        has_prompt = True
    elif args.subcommand == "review":
        cmd, meta = build_codex_command(
            codex_bin,
            cwd,
            output_file,
            subcommand="review",
            codex_home=codex_home,
            data_dir=data_dir,
            cli_model=args.model,
            cli_provider=args.provider,
            cli_effort=args.effort,
            preset=args.preset,
            cli_mode="read-only",
            cli_config_mode=args.config_mode,
            no_worker_profile=args.no_worker_profile,
            persist=args.persist,
            raw=args.raw,
            allow_ephemeral=True,
            allow_schema=False,
            allow_extra_dirs=False,
            allow_search=False,
            allow_json=False,
            check_git=False,
            quiet=args.quiet, resolved_config=resolved,
            out_secret_env=secret_env,
        )
        cmd.append("review")
        if args.uncommitted:
            cmd.append("--uncommitted")
        if args.base:
            cmd.extend(["--base", args.base])
        if args.commit:
            cmd.extend(["--commit", args.commit])
        if args.prompt or args.prompt_file:
            prompt_text = read_prompt(args.prompt, args.prompt_file)
            cmd.append("-")
            has_prompt = True
    else:
        raise ValueError(f"Unsupported subcommand: {args.subcommand}")

    runtime_codex_home = codex_home
    wants_persistent_home = bool(args.persist or args.subcommand == "resume")
    if wants_persistent_home and (resolved["wb_cfg"].get("mapping") or {}).get("subagent_storage_mode") != "shared":
        flag_label = "--persist" if args.persist else "resume"
        if meta["effective"]["config_mode"] != "isolated":
            raise ValueError(f"Cannot use {flag_label}: private CODEX_HOME requires config_mode='isolated'.")
        usable, reason = codex_catalog.can_use_private_codex_home(codex_home, data_dir, cfg=resolved, env=os.environ)
        if not usable:
            raise ValueError(f"Cannot use {flag_label}: {reason}")
        runtime_codex_home = codex_catalog.ensure_private_codex_home(data_dir, codex_home)

    run_dir.mkdir(parents=True, exist_ok=False)
    if wants_worktree:
        worktree_info = create_isolated_worktree(
            initial_cwd, args.worktree if args.worktree else None, run_id, data_dir=data_dir
        )
        cwd = Path(worktree_info["path"])
        relocate_command_cwd(cmd, initial_cwd, cwd)
        inherit_policy, profile_env_set = extract_shell_env_policy(
            resolved, config_mode=str(meta["effective"].get("config_mode") or "isolated"),
        )
        apply_worktree_git_safe_dirs(
            cmd, worktree_info, cwd, inherit_policy=inherit_policy, profile_env_set=profile_env_set,
        )
        emit_progress(
            args.quiet,
            f"worktree={worktree_info['path']} (branch={worktree_info['branch']})",
        )

    eff = meta["effective"]
    fallback_model = eff.get("model")
    panel_meta: dict[str, Any] | None = None
    if args.subcommand in ("exec", "resume") and not args.no_panel_sync:
        panel_meta = {
            "run_id": run_id,
            "cwd": str(cwd),
            "mode": eff.get("mode"),
            "config_mode": eff.get("config_mode"),
            "model": fallback_model,
            "provider": eff.get("provider"),
            "effort": eff.get("effort"),
            "preset": eff.get("preset"),
            "persist": bool(args.persist),
            "requested": meta.get("requested"),
            "effective": eff,
            "warnings": meta.get("warnings") or [],
            "prompt": prompt_text,
            "worktree": worktree_info,
            "started_at": time.time(),
            "log_file": str(log_file),
            "output_file": str(output_file),
        }

    summary = run_codex(
        cmd,
        log_file,
        output_file,
        args.timeout,
        quiet=args.quiet,
        fallback_model=fallback_model,
        panel_meta=panel_meta,
        data_dir=data_dir,
        stdin_prompt=prompt_text if has_prompt else None,
        raw=args.raw or args.subcommand == "review",
        cwd=cwd, codex_home=runtime_codex_home, worktree=worktree_info, extra_env=secret_env,
    )
    summary["config_mode"] = eff.get("config_mode")
    summary["provider"] = eff.get("provider")
    summary["effort"] = eff.get("effort")
    summary["preset"] = eff.get("preset")
    summary["requested"] = meta.get("requested")
    summary["effective"] = eff
    summary["warnings"] = [*(meta.get("warnings") or []), *(summary.get("warnings") or [])]
    if worktree_info is not None:
        summary["worktree"] = worktree_info
    summary["command"] = sanitize_command_for_meta(cmd, has_prompt)

    codex_catalog.atomic_write_text(
        run_dir / "meta.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
