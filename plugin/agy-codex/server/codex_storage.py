#!/usr/bin/env python3
"""Agy Codex plugin storage primitives.

负责插件数据目录、私有 CODEX_HOME、回执、原子写入、跨进程锁以及安全路径校验。
This module deliberately contains no model-discovery or workbench policy logic.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

DATA_RECEIPT_FILENAME = ".agy-codex-data.json"

PRIVATE_CODEX_HOME_DIRNAME = "codex_home"

PRIVATE_CODEX_HOME_MARKER = PRIVATE_HOME_RECEIPT = ".agy-codex-private-home.json"

PRIVATE_CODEX_HOME_MARKER = PRIVATE_HOME_RECEIPT = ".agy-codex-private-home.json"

_PRIVATE_HOME_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

_PRIVATE_HOME_CONTAINER = "private_homes"

_WINDOWS_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(1, 10))})

SIDECAR_READY_FILENAME = "sidecar-ready.json"
HOST_MCP_SERVER_NAME = "agy-codex_codex"
HOST_MCP_STATUS_TTL_SEC = 30
_HOST_MCP_READINESS = {
    "MCP_SERVER_STATUS_READY": True,
    "MCP_SERVER_STATUS_CONNECTED": True,
    "MCP_SERVER_STATUS_RUNNING": True,
    "MCP_SERVER_STATUS_DISABLED_BY_ADMIN": False,
    "MCP_SERVER_STATUS_DISABLED": False,
    "MCP_SERVER_STATUS_ERROR": False,
    "MCP_SERVER_STATUS_FAILED": False,
    "MCP_SERVER_STATUS_BLOCKED": False,
    "MCP_SERVER_STATUS_DISCONNECTED": False,
    "MCP_SERVER_STATUS_NOT_REGISTERED": False,
    "MCP_SERVER_STATUS_UNKNOWN": None,
}

_WORKBENCH_CONFIG_FILENAME = "workbench-config.json"

_WORKBENCH_LOCK_FILENAME = ".workbench-config.lock"
_RECEIPT_GUARD = threading.Lock()

_LEGACY_DATA_ENTRIES = frozenset({
    _WORKBENCH_CONFIG_FILENAME, _WORKBENCH_LOCK_FILENAME, "stats-ledger.jsonl", "telemetry-cache.json",
    "runs", "worktrees", "update.lock", "update-lock.guard", "update-jobs", ".stats-ledger.lock",
    "model-probes.json", ".model-probes.lock", "cli-install-state.json", ".cli-install.lock",
    "active-scope.json", "scope-title-cache.json", ".scope.lock",
})

def get_codex_home(explicit: Path | str | None = None) -> Path:
    """Resolve CODEX_HOME dynamically from argument, environment, or `~/.codex`."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser()
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()

def get_plugin_data_dir(explicit: Path | str | None = None) -> Path:
    """Resolve plugin persistent data directory."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser()
    env_dir = os.environ.get("AGY_CODEX_DATA_DIR") or os.environ.get("CODEX_WORKER_DATA_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser()
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"

def bound_data_dir(explicit=None, *, receipt=None) -> Path:
    """宿主入口共用：命令行、安装绑定、进程环境、个人默认路径。"""
    if explicit is not None and str(explicit).strip():
        return get_plugin_data_dir(explicit)
    installed = (read_install_receipt() if receipt is None else receipt).get("dataDir")
    if isinstance(installed, str) and installed.strip() and Path(installed).is_absolute():
        return Path(installed)
    for name in ("PLUGIN_DATA", "AGY_CODEX_DATA_DIR", "CODEX_WORKER_DATA_DIR"):
        value = os.environ.get(name, "").strip()
        if value:
            return get_plugin_data_dir(value)
    return get_plugin_data_dir()


def get_private_codex_home(data_dir: Path | str | None = None) -> Path:
    """Return the worker-only CODEX_HOME path without creating it or populating credentials."""
    return get_plugin_data_dir(data_dir) / PRIVATE_CODEX_HOME_DIRNAME

def get_private_codex_home_by_id(data_dir: Path | str, home_id: str = "default") -> Path:
    """Map a portable, unambiguous home ID to its plugin-owned location."""
    if (not isinstance(home_id, str) or not _PRIVATE_HOME_ID_RE.fullmatch(home_id)
            or home_id in _WINDOWS_DEVICE_NAMES):
        raise ValueError("Invalid private CODEX_HOME ID.")
    if home_id == "default":
        return get_private_codex_home(data_dir)
    return get_plugin_data_dir(data_dir) / _PRIVATE_HOME_CONTAINER / home_id

def data_dir_fingerprint(data_dir: Path) -> str:
    """Fingerprint the canonical data root used to scope a Sidecar heartbeat."""
    return hashlib.sha256(str(Path(data_dir).expanduser().resolve()).encode("utf-8")).hexdigest()[:16]

def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Atomically write raw bytes with Windows transient-lock retries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # 私有配置也走这里，原子替换前先独占创建仅当前用户可读写的临时文件。
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        last_exc: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                last_exc = None
                break
            except (PermissionError, OSError) as exc:
                last_exc = exc
                if attempt < 4:
                    time.sleep(0.015 * (2 ** attempt))
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 LF text file with Windows transient-lock retries."""
    atomic_write_bytes(path, text.replace("\r\n", "\n").encode("utf-8"))


def verify_non_link_regular_file(path: Path) -> os.stat_result:
    """Reject symlinks, reparse points, parent traversal, UNC/ADS, and non-regular files."""
    _check_private_local_path(path)
    _check_private_directory_chain(path.parent)
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"目标文件不存在: {path}") from exc
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    ):
        raise ValueError(f"拒绝写入符号链接或重解析点: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"目标路径不是普通文件: {path}")
    return info


def read_regular_file_bytes(path: Path, *, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    """TOCTOU-hardened read of a non-linked regular file."""
    expected = verify_non_link_regular_file(path)
    if expected.st_size > max_bytes:
        raise ValueError(f"文件超过大小上限 ({max_bytes} bytes): {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        actual = os.fstat(fd)
        if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(expected, actual):
            raise ValueError(f"目标文件在打开过程中发生变化: {path}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"文件超过大小上限 ({max_bytes} bytes): {path}")
        return data
    finally:
        if fd >= 0:
            os.close(fd)


def _lock_windows_file(fd: int, path: Path, *, timeout: float = 10.0) -> None:
    """用非阻塞字节锁替代 CRT 固定一秒的重试步长；只重试锁冲突。"""
    import msvcrt

    deadline = time.monotonic() + timeout
    delay = 0.005
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) and getattr(exc, "winerror", None) != 33:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"等待文件锁超时: {path}") from exc
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.05)


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Cross-process exclusive lock on a non-linked local lock file."""
    _check_private_local_path(lock_path)
    _check_private_directory_chain(lock_path.parent)
    if _is_link_or_reparse_point(lock_path):
        raise ValueError(f"锁文件不能为符号链接或重解析点: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        finfo = os.fstat(fd)
        pinfo = lock_path.lstat()
        if (not stat.S_ISREG(finfo.st_mode) or not stat.S_ISREG(pinfo.st_mode)
                or getattr(pinfo, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not os.path.samestat(finfo, pinfo)):
            raise ValueError(f"锁文件校验失败: {lock_path}")
        if os.name == "nt":
            _lock_windows_file(fd, lock_path)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def create_rolling_backup(
    path: Path, *, suffix: str = ".agy-sync.bak", max_backups: int = 3,
) -> Path:
    """Create a rolling backup (<name>.agy-sync.bak, .1, .2) keeping at most max_backups."""
    if max_backups < 1:
        raise ValueError("max_backups must be >= 1.")
    raw_bytes = read_regular_file_bytes(path)
    slots = [
        path.with_name(f"{path.name}{suffix}" if idx == 0 else f"{path.name}{suffix}.{idx}")
        for idx in range(max_backups)
    ]
    for slot in slots:
        if _is_link_or_reparse_point(slot):
            raise ValueError(f"备份路径不能为符号链接或重解析点: {slot}")
    for idx in range(max_backups - 1, 0, -1):
        src, dst = slots[idx - 1], slots[idx]
        if src.exists():
            if not src.is_file():
                raise ValueError(f"备份路径不是普通文件: {src}")
            os.replace(src, dst)
    atomic_write_bytes(slots[0], raw_bytes)
    return slots[0]

@contextmanager
def _workbench_config_lock(data_dir: Path) -> Iterator[None]:
    """在稳定的锁文件上做跨进程互斥，避免原子替换配置文件时丢失锁。"""
    with file_lock(data_dir / _WORKBENCH_LOCK_FILENAME):
        yield

def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}.")

def _is_link_or_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )

def _read_json_object(path: Path, *, reject_symlink: bool = False) -> dict[str, Any]:
    try:
        if (reject_symlink and _is_link_or_reparse_point(path)) or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}

def _private_home_overlaps(private_home: Path, source_home: Path) -> bool:
    private_resolved, source_resolved = private_home.resolve(), source_home.resolve()
    return private_resolved.is_relative_to(source_resolved) or source_resolved.is_relative_to(private_resolved)

def is_managed_private_codex_home(path: Path) -> bool:
    try:
        if _is_link_or_reparse_point(path) or not path.is_dir():
            return False
        marker = _read_json_object(path / PRIVATE_CODEX_HOME_MARKER, reject_symlink=True)
        return _valid_data_receipt({"product": marker.get("plugin"), "schema_version": marker.get("schema"),
                                    "created_at": marker.get("created_at")}) and marker.get("kind") == "private-codex-home"
    except OSError:
        return False

def _check_private_local_path(path: Path) -> None:
    if (".." in path.parts or (os.name == "nt" and (
            path.drive.startswith(chr(92) * 2) or any(":" in part for part in path.parts[1:])
    ))):
        raise ValueError("Private CODEX_HOME requires a local path without parent traversal, UNC, or ADS.")

def _check_private_directory_chain(path: Path) -> None:
    """Reject non-local paths, links, and non-directories in the existing prefix."""
    _check_private_local_path(path)
    for directory in (*reversed(path.parents), path):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Private CODEX_HOME requires a non-linked directory: {directory}")

def _read_private_receipt_json(path: Path) -> dict[str, Any]:
    def identity(info: os.stat_result) -> tuple[int, int] | None:
        if stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return info.st_dev, info.st_ino
        return None

    expected = identity(path.lstat())
    if expected is None:
        raise ValueError(f"Private CODEX_HOME receipt must be a non-linked regular file: {path}")

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(path, encoding="utf-8-sig", opener=opener) as fh:
        if identity(os.fstat(fh.fileno())) != expected or identity(path.lstat()) != expected:
            raise ValueError(f"Private CODEX_HOME receipt changed while opening: {path}")
        value = json.load(fh, parse_constant=_reject_json_constant)
        if identity(path.lstat()) != expected:
            raise ValueError(f"Private CODEX_HOME receipt changed while reading: {path}")
    if not isinstance(value, dict):
        raise ValueError(f"Invalid private CODEX_HOME receipt: {path}")
    return value

def _private_home_is_protected(data_dir: Path, home_id: str) -> bool:
    try:
        data_receipt = _read_private_receipt_json(data_dir / DATA_RECEIPT_FILENAME)
    except FileNotFoundError:
        return False
    # 与卸载器保持一致：默认目录保留原布尔标记，命名目录按完整 ID 匹配。
    named = data_receipt.get("protected_private_home_ids", [])
    if not isinstance(named, list) or not all(isinstance(name, str) for name in named):
        raise ValueError("Invalid private home protection record in Agy Codex data receipt.")
    return home_id in named or (home_id == "default" and data_receipt.get("protected_private_codex_home") is True)

def _read_private_home_receipt(home: Path, home_id: str) -> dict[str, Any]:
    """Read a receipt in a verified directory; keep failure details for cleanup callers."""
    _check_private_directory_chain(home)
    marker = _read_private_receipt_json(home / PRIVATE_HOME_RECEIPT)
    legacy = home_id == "default" and "home_id" not in marker and marker.get("product", "agy-codex") == "agy-codex"
    if (not _valid_data_receipt({"product": marker.get("plugin"), "schema_version": marker.get("schema"),
                                 "created_at": marker.get("created_at")})
            or marker.get("kind") != "private-codex-home"
            or (not legacy and (marker.get("product") != "agy-codex" or marker.get("home_id") != home_id))):
        raise ValueError(f"Private CODEX_HOME lacks a valid ownership receipt: {home}")
    return {"plugin": "agy-codex", "schema": 1, "kind": "private-codex-home",
            "created_at": marker["created_at"], "product": "agy-codex", "home_id": home_id}

def ensure_private_codex_home_with_receipt(
    data_dir: Path | str, source_codex_home: Path | str, *, home_id: str = "default",
) -> tuple[Path, str]:
    """Ensure a safe plugin-owned home without importing any personal credentials."""
    root = get_plugin_data_dir(data_dir).absolute()
    home = get_private_codex_home_by_id(root, home_id)
    source = Path(source_codex_home).expanduser()

    def check_destination() -> None:
        _check_private_directory_chain(home)
        if _private_home_overlaps(home, source):
            raise ValueError("Private CODEX_HOME overlaps personal CODEX_HOME.")
        if _private_home_is_protected(root, home_id):
            raise ValueError("Private CODEX_HOME was previously identified as personal and is preserved.")

    def existing_receipt() -> dict[str, Any] | None:
        try:
            return _read_private_home_receipt(home, home_id)
        except FileNotFoundError:
            try:
                empty = not any(home.iterdir())
            except FileNotFoundError:
                empty = True
            if not empty:
                raise ValueError("Private CODEX_HOME is non-empty and lacks a valid ownership receipt.")
            return None

    check_destination()
    try:
        _read_private_home_receipt(home, home_id)
    except FileNotFoundError:
        # 另一条并发启动可能正在原子替换收据。只在锁内判断目录是否被外来文件占用，
        # 否则会把它的临时文件误判为未认领目录，进而绕过 Broker 降级到 exec。
        ensure_data_receipt(root)
        with _workbench_config_lock(root):
            check_destination()
            if existing_receipt() is None:
                home.mkdir(mode=0o700, parents=True, exist_ok=True)
                check_destination()
                if existing_receipt() is None:
                    marker = {"plugin": "agy-codex", "schema": 1, "kind": "private-codex-home",
                              "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                              "product": "agy-codex", "home_id": home_id}
                    atomic_write_text(home / PRIVATE_HOME_RECEIPT, json.dumps(marker) + "\n")
    if not os.access(home, os.W_OK):
        raise ValueError("Private CODEX_HOME is not writable.")
    return home.resolve(), home_id

def list_private_home_receipts(data_dir: Path | str) -> list[dict[str, Any]]:
    """List valid private homes with normalized receipt fields and their absolute Path."""
    root = get_plugin_data_dir(data_dir).absolute()
    container = root / _PRIVATE_HOME_CONTAINER
    home_ids = ["default"]
    try:
        _check_private_directory_chain(container)
        home_ids.extend(path.name for path in sorted(container.iterdir()) if path.name != "default")
    except (OSError, ValueError):
        pass  # An invalid named-home container must not hide the independent default home.
    receipts = []
    for home_id in home_ids:
        try:
            home = get_private_codex_home_by_id(root, home_id)
            receipt = _read_private_home_receipt(home, home_id)
            if not _private_home_is_protected(root, home_id):
                receipts.append({**receipt, "path": home})
        except (OSError, ValueError, RecursionError):
            continue
    return receipts

def ensure_private_codex_home(data_dir: Path, source_home: Path) -> Path:
    home, _ = ensure_private_codex_home_with_receipt(data_dir, source_home)
    return home

def host_mcp_sample(status: Any = None, *, has_error: bool = False) -> dict[str, Any]:
    """只发布约定的枚举；不让宿主返回的自由文本进入心跳、工具或 Hook 消息。"""
    if not isinstance(status, str) or status not in _HOST_MCP_READINESS:
        status = "MCP_SERVER_STATUS_UNKNOWN"
    if has_error and _HOST_MCP_READINESS[status] is not False:
        status = "MCP_SERVER_STATUS_ERROR"
    return {"server_name": HOST_MCP_SERVER_NAME, "status": status,
            "ready": _HOST_MCP_READINESS[status], "checked_at": time.time()}


def validated_host_mcp_status(value: Any, *, now: float | None = None) -> dict[str, Any] | None:
    """独立校验诊断采样的来源、时效与三态；刷新外层心跳不能延长采样寿命。"""
    if not isinstance(value, dict) or value.get("server_name") != HOST_MCP_SERVER_NAME:
        return None
    status, checked_at = value.get("status"), value.get("checked_at")
    if not isinstance(status, str) or status not in _HOST_MCP_READINESS:
        return None
    ready = _HOST_MCP_READINESS[status]
    if "ready" not in value or value["ready"] is not ready or (ready is not False and value.get("error")):
        return None
    current = time.time() if now is None else now
    if (type(checked_at) not in (int, float) or checked_at <= 0
            or not current - HOST_MCP_STATUS_TTL_SEC < checked_at <= current):
        return None
    return {"server_name": HOST_MCP_SERVER_NAME, "status": status, "ready": ready, "checked_at": checked_at}


def check_sidecar_ready(
    data_dir: Path, *, now: float | None = None, pid_alive_fn: Callable[[int], bool] | None = None
) -> dict[str, Any]:
    """Validate public heartbeat metadata and expose only the fixed Sidecar capsule link."""
    from codex_workbench_config import _clean_optional_str

    result: dict[str, Any] = {
        "ready": False, "reason": None, "instance_id": None, "age_sec": None, "link": None,
        "host_mcp_status": None,
    }

    def not_ready(reason: str) -> dict[str, Any]:
        return {**result, "reason": reason}

    try:
        root = Path(data_dir).expanduser()
    except (OSError, RuntimeError, ValueError):
        return not_ready("invalid_data_dir")
    heartbeat = _read_json_object(root / SIDECAR_READY_FILENAME, reject_symlink=True)
    if not heartbeat:
        return not_ready("missing_or_invalid_heartbeat")
    if heartbeat.get("product") != "agy-codex" or heartbeat.get("layout") != "sidecar-capsule":
        return not_ready("invalid_product_or_layout")
    try:
        if heartbeat.get("data_dir_hash") != data_dir_fingerprint(root):
            return not_ready("data_dir_mismatch")
    except (OSError, RuntimeError, ValueError):
        return not_ready("invalid_data_dir")

    updated_at = heartbeat.get("updated_at")
    ttl_sec = heartbeat.get("ttl_sec")
    if type(updated_at) not in (int, float) or type(ttl_sec) not in (int, float) or not 0 <= ttl_sec <= 120:
        return not_ready("invalid_timestamp_or_ttl")
    try:
        current = float(time.time() if now is None else now)
        age = current - float(updated_at)
    except (TypeError, ValueError, OverflowError):
        return not_ready("invalid_timestamp_or_ttl")
    if not math.isfinite(age):
        return not_ready("invalid_timestamp_or_ttl")
    result["age_sec"] = age
    if age < 0:
        return not_ready("heartbeat_from_future")
    if age > ttl_sec:
        return not_ready("heartbeat_expired")

    pid = heartbeat.get("pid")
    if type(pid) is not int or pid <= 0:
        return not_ready("invalid_pid")
    if pid_alive_fn is not None:
        try:
            if not pid_alive_fn(pid):
                return not_ready("pid_not_alive")
        except (OSError, ValueError, OverflowError):
            return not_ready("pid_not_alive")
    # 只消费约定的公开字段，不转发原始心跳、端口或凭据。
    return {
        **result,
        "ready": True,
        "instance_id": _clean_optional_str(heartbeat.get("instance_id")),
        "link": "[Open Agy Codex](sidecar://agy-codex/workbench/)",
        "host_mcp_status": validated_host_mcp_status(heartbeat.get("host_mcp_status"), now=current),
    }

def _valid_data_receipt(data: dict[str, Any]) -> bool:
    created_at = data.get("created_at")
    if (data.get("product") != "agy-codex" or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1 or not isinstance(created_at, str) or not created_at.endswith("Z")):
        return False
    try:
        timestamp = datetime.fromisoformat(created_at[:-1] + "+00:00")
    except ValueError:
        return False
    return timestamp.tzinfo is not None

def is_valid_data_receipt(data_dir: Path) -> bool:
    """Whether this data directory has a valid, non-linked ownership receipt."""
    try:
        return not _is_link_or_reparse_point(data_dir) and _valid_data_receipt(
            _read_json_object(data_dir / DATA_RECEIPT_FILENAME, reject_symlink=True)
        )
    except OSError:
        return False

def _is_legacy_minimal_data_receipt(data_dir: Path) -> bool:
    """Recognize the pre-fix install.py receipt `{"product": "agy-codex"}` for safe migration."""
    try:
        if _is_link_or_reparse_point(data_dir):
            return False
        data = _read_json_object(data_dir / DATA_RECEIPT_FILENAME, reject_symlink=True)
    except OSError:
        return False
    return (
        data.get("product") == "agy-codex"
        and "schema_version" not in data
        and set(data.keys()) <= {"product", "created_at"}
    )

def _assert_claimable_data_dir(
    data_dir: Path, *, ignore_entries: frozenset[str] = frozenset()
) -> None:
    """Ensure a data directory may safely be claimed before writing lockfiles or receipts."""
    if is_valid_data_receipt(data_dir):
        return
    if not data_dir.exists():
        return
    if not data_dir.is_dir():
        raise ValueError(f"Data path is not a directory: {data_dir}")
    def lock_only(entry: Path) -> bool:
        return (entry.name == _WORKBENCH_LOCK_FILENAME or bool(re.fullmatch(r"\.catalog-sync-[A-Za-z0-9_-]+\.lock", entry.name))) and (
            not _is_link_or_reparse_point(entry) and entry.is_file()
        )

    entries = {item.name for item in data_dir.iterdir() if not lock_only(item)} - set(ignore_entries)
    private = data_dir / PRIVATE_CODEX_HOME_DIRNAME
    if (private.name in entries and not _is_link_or_reparse_point(private) and private.is_dir()
            and (not any(private.iterdir()) or is_managed_private_codex_home(private))):
        entries.discard(private.name)
    if not entries:
        return
    default_dir = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
    is_default = data_dir.resolve() == default_dir.resolve()
    allowed_names = _LEGACY_DATA_ENTRIES | {DATA_RECEIPT_FILENAME}
    all_legacy = all(name in allowed_names or fnmatchcase(name, "update-*.json") for name in entries)
    if is_default and all_legacy:
        return
    if _is_legacy_minimal_data_receipt(data_dir) and all_legacy:
        return
    if not is_valid_data_receipt(data_dir):
        raise ValueError(f"Refusing to claim non-empty directory without valid Agy Codex data receipt: {data_dir}")

def ensure_data_receipt(data_dir: Path) -> Path:
    """Atomically mark an empty directory or migrate a known installation."""
    path = data_dir / DATA_RECEIPT_FILENAME
    if _is_link_or_reparse_point(data_dir) or _is_link_or_reparse_point(path):
        raise ValueError("Data directory and receipt must not be a symbolic link or reparse point.")
    _check_private_directory_chain(data_dir.absolute())
    if is_valid_data_receipt(data_dir):
        return path
    with _RECEIPT_GUARD:
        _assert_claimable_data_dir(data_dir)
        with _workbench_config_lock(data_dir):
            if _is_link_or_reparse_point(path):
                raise ValueError("Data receipt must not be a symbolic link or reparse point.")
            if not is_valid_data_receipt(data_dir):
                # 锁内二次复核目录条目，消除检查与加锁之间的 TOCTOU 窗口。
                _assert_claimable_data_dir(data_dir)
                receipt = {
                    "product": "agy-codex",
                    "schema_version": 1,
                    "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                }
                atomic_write_text(path, json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    return path

def read_install_receipt(plugin_root: Path | None = None) -> dict[str, Any]:
    """Return the installed plugin's receipt, or an empty mapping for unusable data."""
    from codex_workbench_config import VALID_UI_LAYOUTS

    root = plugin_root if plugin_root is not None else Path(__file__).resolve().parent.parent
    try:
        if _is_link_or_reparse_point(root):
            return {}
    except OSError:
        return {}
    data = _read_json_object(root / ".agy-codex-install.json", reject_symlink=True)
    product = data.get("product")
    if product is not None:
        if product != "agy-codex":
            return {}
    elif data.get("name") != "agy-codex":
        return {}
    if "uiLayout" in data and data["uiLayout"] not in VALID_UI_LAYOUTS:
        return {}
    for key in ("codexHome", "dataDir"):
        if key in data:
            path = data[key]
            try:
                if (
                    not isinstance(path, str)
                    or not path.strip()
                    or "\0" in path
                    or path.strip().startswith("~")
                    or not Path(path).is_absolute()
                ):
                    return {}
            except (RuntimeError, ValueError):
                return {}
    return data



