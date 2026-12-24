#!/usr/bin/env python3
"""Codex CLI discovery, capability probing, and verified process lifecycle helpers."""

from __future__ import annotations

import ctypes
import functools
import os
import platform
import re
import shutil
import signal
import subprocess as _stdlib_subprocess
import sys
import threading
import time
from collections.abc import Mapping
from ctypes import wintypes
from pathlib import Path
from typing import Any



_ACTIVE_DISPATCH = threading.local()
_FIND_CODEX_CACHE: tuple[tuple[str | None, str | None], float, str] | None = None
_FIND_CODEX_CACHE_LOCK = threading.RLock()


def child_process_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """仅宿主进程可用的 Sidecar 和语言服务凭据不得传给子进程。"""
    source = os.environ if env is None else env
    return {key: value for key, value in source.items()
            if not key.upper().startswith("ANTIGRAVITY_SIDECAR_")
            and key.upper() not in ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS")}


def _facade():
    """Return the legacy codex_run module when it is loaded."""
    return sys.modules.get("codex_run")


def _facade_compatible(name):
    """Make moved functions honor monkeypatches applied to codex_run without self-recursion."""
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            active = getattr(_ACTIVE_DISPATCH, "names", None)
            if active is None:
                active = _ACTIVE_DISPATCH.names = set()
            if name not in active:
                facade = _facade()
                target = getattr(facade, name, None) if facade is not None else None
                if target is not None and target is not wrapper and getattr(target, "_mock_wraps", None) is not wrapper:
                    active.add(name)
                    try:
                        return target(*args, **kwargs)
                    finally:
                        active.discard(name)
            return fn(*args, **kwargs)
        return wrapper
    return decorate


class _SubprocessProxy:
    def __getattr__(self, name):
        facade = _facade()
        target = getattr(facade, "subprocess", None) if facade is not None else None
        return getattr(target or _stdlib_subprocess, name)


subprocess = _SubprocessProxy()


@_facade_compatible("_cli_install_dirs")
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

def _absolute_path_dirs(env: Mapping[str, str]) -> list[Path]:
    # Windows 的 which 可能隐式搜索当前工作区；也不要接受空项、相对路径或盘符相对路径。
    return [path for part in env.get("PATH", "").split(os.pathsep)
            if (path := Path(part.strip('"'))).is_absolute()]


def _windows_path_executable(env: Mapping[str, str], names: tuple[str, ...]) -> str | None:
    for directory in _absolute_path_dirs(env):
        for name in names:
            if (candidate := directory / name).is_file():
                return str(candidate)
    return None


@_facade_compatible("find_codex_bin")
def find_codex_bin() -> str:
    """Locate the Codex CLI without picking PowerShell shims on Windows."""
    global _FIND_CODEX_CACHE
    key = (os.environ.get("CODEX_BIN"), os.environ.get("PATH"))
    now = time.monotonic()
    with _FIND_CODEX_CACHE_LOCK:
        cached = _FIND_CODEX_CACHE
        if cached is not None and cached[0] == key and now - cached[1] < 30.0:
            cached_path = Path(cached[2])
            if cached_path.is_file() and (
                os.name != "nt" or cached_path.suffix.lower() not in (".cmd", ".bat") or _npm_codex_exe(cached_path) is None
            ):
                return cached[2]
    names = ("codex.exe", "codex.cmd", "codex.bat", "codex") if os.name == "nt" else ("codex",)
    on_path = _windows_path_executable(os.environ, names) if os.name == "nt" else shutil.which("codex")
    candidates = [os.environ.get("CODEX_BIN"), on_path]
    candidates.extend(str(directory / name) for directory in _cli_install_dirs(os.environ)
                      if directory.is_absolute() for name in names)
    for candidate in candidates:
        if (candidate and not candidate.lower().endswith(".ps1") and Path(candidate).is_file()
                and (os.name == "nt" or os.access(candidate, os.X_OK))):
            path = Path(candidate).absolute()
            resolved = str(_npm_codex_exe(path) or path)
            with _FIND_CODEX_CACHE_LOCK:
                _FIND_CODEX_CACHE = (key, time.monotonic(), resolved)
            return resolved
    raise FileNotFoundError(
        "codex CLI executable not found. Checked CODEX_BIN, PATH, and standard OS install locations."
    )

@_facade_compatible("find_npm_bin")
def find_npm_bin(env: Mapping[str, str] | None = None) -> str | None:
    """Locate npm on PATH or in standard Node.js version-manager installations."""
    env = os.environ if env is None else env
    names = ("npm.cmd", "npm.exe", "npm") if os.name == "nt" else ("npm",)
    # Search explicit PATH directories, not Windows' implicit current-directory search.
    # Doctor may execute --version even when no install has been confirmed.
    path_dirs = _absolute_path_dirs(env)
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

@_facade_compatible("_npm_codex_package")
def _npm_codex_package(shim: Path) -> Path | None:
    if os.name == "nt" and shim.name.lower() == "codex.cmd":
        return shim.parent / "node_modules" / "@openai" / "codex"
    return None

@_facade_compatible("_npm_codex_exe")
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

@_facade_compatible("_codex_launcher")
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
            node = str(local_node) if local_node.is_file() else _windows_path_executable(os.environ, ("node.exe",))
            if node:
                return [node, str(entry)]
    return [codex_bin]

@_facade_compatible("find_git_bin")
def find_git_bin(env: Mapping[str, str]) -> str | None:
    """Locate Git from the supplied environment without implicit current-directory search."""
    if os.name != "nt":
        return shutil.which("git", path=env.get("PATH", ""))
    if found := _windows_path_executable(env, ("git.exe", "git")):
        return found
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "USERPROFILE"):
        if root := env.get(key):
            for relative in ("Git/cmd/git.exe", "Programs/Git/cmd/git.exe", "scoop/shims/git.exe"):
                path = Path(root) / relative
                if path.is_absolute() and path.is_file():
                    return str(path)
    return None


@_facade_compatible("_silent_subprocess_kwargs")
def _silent_subprocess_kwargs() -> dict[str, Any]:
    """Detach child stdin so worker threads never deadlock on Windows stdio pipes."""
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kwargs

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_STILL_ACTIVE = 259

@_facade_compatible("_open_windows_process")
def _open_windows_process(pid: int) -> tuple[Any, Any]:
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel, kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)

@_facade_compatible("_windows_process_exit_status")
def _windows_process_exit_status(kernel: Any, handle: Any) -> str:
    """Query a verified Windows process handle: returns 'alive', 'exited', or 'error'."""
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    exit_code = wintypes.DWORD()
    if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
        return "error"
    return "alive" if exit_code.value == _STILL_ACTIVE else "exited"

@_facade_compatible("_windows_process_is_alive")
def _windows_process_is_alive(kernel: Any, handle: Any) -> bool:
    return _windows_process_exit_status(kernel, handle) == "alive"

@_facade_compatible("_windows_process_create_time")
def _windows_process_create_time(kernel: Any, handle: Any) -> int | None:
    filetime_ptr = ctypes.POINTER(wintypes.FILETIME)
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, filetime_ptr, filetime_ptr, filetime_ptr, filetime_ptr)
    kernel.GetProcessTimes.restype = wintypes.BOOL
    created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
    if kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in (created, exited, system, user))):
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    return None

@_facade_compatible("is_pid_alive")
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

@_facade_compatible("get_process_create_time")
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
                encoding="ascii", errors="replace", env={**child_process_env(), "LC_ALL": "C", "TZ": "UTC"}, timeout=2,
                **_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                started = " ".join(proc.stdout.split())
                if re.fullmatch(r"[A-Z][a-z]{2} [A-Z][a-z]{2} [0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}", started):
                    return started
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None

@_facade_compatible("process_identity_status")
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

@_facade_compatible("has_process_identity")
def has_process_identity(pid: int | None, create_time: int | str | None) -> bool:
    return process_identity_status(pid, create_time) == "verified"

@_facade_compatible("terminate_verified_process")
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

@_facade_compatible("terminate_process_tree")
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
                ["taskkill", "/PID", str(pid), "/T", "/F"], env=child_process_env(),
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

_CLI_CAPABILITIES = frozenset({
    "ignore_user_config", "sandbox", "output_schema", "json", "ephemeral", "thread_source", "search", "image",
})

_DEFAULT_RUN_CAPABILITIES = frozenset({"ignore_user_config", "sandbox", "json", "output_schema", "ephemeral"})

_CLI_PROBE_CACHE: dict[tuple[Path, int, int], dict[str, Any]] = {}

_CLI_PROBE_LOCK = threading.Lock()
_APP_SERVER_PROBE_CACHE: dict[tuple[Path, int, int], bool] = {}
_PROBE_GENERATION = 0

_CLI_OPTION_RE = re.compile(r"^\s*(?:-[A-Za-z](?:,\s*|\s+))?--([a-z][a-z-]*)(?:[\s=,]|$)", re.M)

@_facade_compatible("clear_cli_probe_cache")
def clear_cli_probe_cache() -> None:
    """Invalidate cached CLI capabilities after installation or upgrade."""
    global _PROBE_GENERATION
    with _CLI_PROBE_LOCK:
        _PROBE_GENERATION += 1
        _CLI_PROBE_CACHE.clear()
        _APP_SERVER_PROBE_CACHE.clear()

@_facade_compatible("probe_cli_capabilities")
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
                env=child_process_env(env), timeout=5, **_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return False, ""
        return proc.returncode == 0, "\n".join((proc.stdout, proc.stderr)).strip()

    def flags(output: str) -> list[str]:
        return sorted({name.replace("-", "_") for name in _CLI_OPTION_RE.findall(output)} & _CLI_CAPABILITIES)

    with _CLI_PROBE_LOCK:
        cached = _CLI_PROBE_CACHE.get(key)
        generation = _PROBE_GENERATION
    if cached is None:
        # 子进程可能各阻塞数秒，不能在探测期间占住其他版本和 app-server 的缓存锁。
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
        if cached["probed"] and version_ok and resume_ok:
            with _CLI_PROBE_LOCK:
                if generation == _PROBE_GENERATION:
                    if len(_CLI_PROBE_CACHE) >= 32:
                        _CLI_PROBE_CACHE.pop(next(iter(_CLI_PROBE_CACHE)))
                    _CLI_PROBE_CACHE[key] = cached
    return {**cached, "flags": list(cached["flags"]), "resume_flags": list(cached["resume_flags"])}


@_facade_compatible("supports_app_server")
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
        generation = _PROBE_GENERATION
        cached = _APP_SERVER_PROBE_CACHE.get(key)
        if cached is not None:
            return cached
    try:
        proc = subprocess.run(
            [*launcher, "app-server", "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=child_process_env(env), timeout=5, **_silent_subprocess_kwargs(),
        )
        out = "\n".join((proc.stdout, proc.stderr)).strip()
        supported = proc.returncode == 0 and bool(re.search(r"(?:^|\s)--stdio(?:\s|,|$)", out, re.M))
    except (OSError, subprocess.TimeoutExpired):
        supported = False
    with _CLI_PROBE_LOCK:
        if supported and generation == _PROBE_GENERATION:
            if len(_APP_SERVER_PROBE_CACHE) >= 32:
                _APP_SERVER_PROBE_CACHE.pop(next(iter(_APP_SERVER_PROBE_CACHE)))
            _APP_SERVER_PROBE_CACHE[key] = True
    return supported
