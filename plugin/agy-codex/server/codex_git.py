#!/usr/bin/env python3
"""Git safety, isolated worktree, and worker-environment helpers for Codex runs."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import signal
import shlex
import threading
import stat
import unicodedata
import subprocess as _stdlib_subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import codex_catalog
from codex_process import (
    _SubprocessProxy,
    _cli_install_dirs,
    _facade,
    _facade_compatible,
    _silent_subprocess_kwargs,
    find_git_bin as _process_find_git_bin,
    terminate_process_tree,
)
import codex_run as _run

subprocess = _SubprocessProxy()


def _core_proxy(name):
    fallback = getattr(_run, name)
    def proxy(*args, **kwargs):
        facade = _facade()
        target = getattr(facade, name, fallback) if facade is not None else fallback
        return target(*args, **kwargs)
    return proxy

get_codex_home = _core_proxy("get_codex_home")
get_plugin_data_dir = _core_proxy("get_plugin_data_dir")
DEFAULT_WORKTREE_ROOT = _run.DEFAULT_WORKTREE_ROOT


def _doctor_proxy(name):
    def proxy(*args, **kwargs):
        facade = _facade()
        if facade is not None and hasattr(facade, name):
            return getattr(facade, name)(*args, **kwargs)
        import codex_doctor
        return getattr(codex_doctor, name)(*args, **kwargs)
    return proxy

_open_local_image = _doctor_proxy("_open_local_image")
_image_fd_matches_path = _doctor_proxy("_image_fd_matches_path")


@_facade_compatible("worktree_safe_git_dirs")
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

@_facade_compatible("_read_git_config_entries")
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

@_facade_compatible("_merge_git_config_safe_dirs")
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

@_facade_compatible("_write_git_config_entries")
def _write_git_config_entries(env: dict[str, str], entries: Sequence[tuple[str, str]]) -> None:
    for i, (key, val) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = val
    env["GIT_CONFIG_COUNT"] = str(len(entries))

@_facade_compatible("build_exec_env")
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

find_git_bin = _process_find_git_bin

@_facade_compatible("build_worker_env")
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

@_facade_compatible("_git_invocation")
def _git_invocation(cwd: Path, args: list[str]) -> tuple[list[str], dict[str, str]]:
    env = build_exec_env(cwd)
    git_bin = find_git_bin(env)
    if not git_bin:
        raise FileNotFoundError("Git executable not found; install Git or add it to PATH.")
    return [git_bin, "-C", str(cwd), *args], env

@_facade_compatible("run_git")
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

@_facade_compatible("run_git_limited")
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

@_facade_compatible("is_git_repo")
def is_git_repo(path: Path) -> bool:
    try:
        res = run_git(path, ["rev-parse", "--is-inside-work-tree"], timeout=5)
        return res.returncode == 0 and res.stdout.strip() == "true"
    except Exception:
        return False

@_facade_compatible("get_git_root")
def get_git_root(path: Path) -> Path:
    res = run_git(path, ["rev-parse", "--show-toplevel"], timeout=5)
    if res.returncode != 0 or not res.stdout.strip():
        raise ValueError(f"--worktree requires a Git repository, but {path} is not inside one.")
    return Path(res.stdout.strip()).resolve()

@_facade_compatible("_normal_repo_safe_git_dirs")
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

@_facade_compatible("get_worktree_root")
def get_worktree_root(data_dir: Path | str | None = None) -> Path:
    """Resolve isolated Git worktree directory outside TEMP to avoid Windows split writable root conflicts."""
    return (get_plugin_data_dir(data_dir) / "worktrees").resolve()

@_facade_compatible("create_isolated_worktree")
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

@_facade_compatible("rollback_new_worktree")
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

@_facade_compatible("relocate_command_cwd")
def relocate_command_cwd(cmd: list[str], original: Path, actual: Path) -> None:
    """Retarget a validated command after its isolated worktree is created."""
    for index in range(len(cmd) - 2, -1, -1):
        if cmd[index:index + 2] == ["-C", str(original)]:
            cmd[index + 1] = str(actual)
            return
    raise RuntimeError("Validated Codex command has no working directory argument.")

@_facade_compatible("extract_shell_env_policy")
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

@_facade_compatible("apply_worktree_git_safe_dirs")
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

_GIT_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE)

@_facade_compatible("_review_git")
def _review_git(cwd: Path, args: list[str], error: str) -> bytes:
    try:
        argv, env = _git_invocation(cwd, ["-c", "core.fsmonitor=false", *args])
        result = subprocess.run(argv, env=env, capture_output=True, timeout=10, **_silent_subprocess_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(error) from exc
    if result.returncode != 0:
        raise ValueError(error)
    return result.stdout

@_facade_compatible("compute_uncommitted_fingerprint")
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

@_facade_compatible("validate_review_target")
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
