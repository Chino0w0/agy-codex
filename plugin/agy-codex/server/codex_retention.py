#!/usr/bin/env python3
"""Safety-critical retention and archive operations for Codex run artifacts.

The functions here validate private-home ownership and directory identities,
perform handle-verified rollout deletion, and prune/archive expired plugin
runs.  They intentionally keep filesystem mutation separate from local
session discovery and from the statistics ledger.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import codex_catalog
from codex_catalog import atomic_write_text, get_codex_home, get_plugin_data_dir

_RELIABILITY_STATUSES = ("done", "blocked", "partial", "error")

_BUCKET_STATUSES = (*_RELIABILITY_STATUSES, "cancelled")

_TERMINAL_STATUSES = frozenset(_BUCKET_STATUSES)

_ISSUE_MESSAGES = {
    "blocked": "Worker reported blocked",
    "partial": "Worker reported status=partial",
    "error": "Unknown error",
}

_SESSION_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

def _path_identity(info: os.stat_result, kind: Any) -> tuple[int, int] | None:
    if kind(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return (info.st_dev, info.st_ino)
    return None

def _regular_path(path: Path, kind: Any) -> bool:
    try:
        return _path_identity(path.lstat(), kind) is not None
    except OSError:
        return False

def _unlink_windows_verified_rollout(
    child: Path, identity: tuple[int, int], directories: dict[Path, tuple[int, int]],
) -> bool:
    """Pin the approved Windows session subtree and delete the verified file via its open handle."""
    import ctypes
    import ctypes.wintypes as wt

    class _FILE_BASIC_INFO(ctypes.Structure):
        _fields_ = [
            ("CreationTime", ctypes.c_int64),
            ("LastAccessTime", ctypes.c_int64),
            ("LastWriteTime", ctypes.c_int64),
            ("ChangeTime", ctypes.c_int64),
            ("FileAttributes", wt.DWORD),
        ]

    class _FILE_ID_INFO(ctypes.Structure):
        _fields_ = [
            ("VolumeSerialNumber", ctypes.c_uint64),
            ("FileId", ctypes.c_ubyte * 16),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wt.DWORD),
            ("ftCreationTime", _FILETIME),
            ("ftLastAccessTime", _FILETIME),
            ("ftLastWriteTime", _FILETIME),
            ("dwVolumeSerialNumber", wt.DWORD),
            ("nFileSizeHigh", wt.DWORD),
            ("nFileSizeLow", wt.DWORD),
            ("nNumberOfLinks", wt.DWORD),
            ("nFileIndexHigh", wt.DWORD),
            ("nFileIndexLow", wt.DWORD),
        ]

    class _FILE_DISPOSITION_INFO(ctypes.Structure):
        _fields_ = [("DeleteFile", ctypes.c_ubyte)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE,
    ]
    kernel32.CreateFileW.restype = wt.HANDLE
    kernel32.GetFileInformationByHandleEx.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD]
    kernel32.GetFileInformationByHandleEx.restype = wt.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [wt.HANDLE, wt.LPVOID]
    kernel32.GetFileInformationByHandle.restype = wt.BOOL
    kernel32.GetFinalPathNameByHandleW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = wt.DWORD
    kernel32.SetFileInformationByHandle.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD]
    kernel32.SetFileInformationByHandle.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    dir_flag = 0x00000010

    def _handle_attrs(handle: Any) -> int | None:
        basic = _FILE_BASIC_INFO()
        if not kernel32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
            return None
        return int(basic.FileAttributes)

    def _handle_matches_identity(handle: Any, expected: tuple[int, int]) -> bool:
        # Python 3.12+ populates st_dev from 64-bit FileIdInfo.VolumeSerialNumber;
        # Python 3.11 populates st_dev from 32-bit BY_HANDLE_FILE_INFORMATION.dwVolumeSerialNumber.
        file_id = _FILE_ID_INFO()
        if kernel32.GetFileInformationByHandleEx(handle, 18, ctypes.byref(file_id), ctypes.sizeof(file_id)):
            vol64 = int(file_id.VolumeSerialNumber)
            ino128 = int.from_bytes(bytes(file_id.FileId), "little")
            if (vol64, ino128) == expected:
                return True
        legacy = _BY_HANDLE_FILE_INFORMATION()
        if kernel32.GetFileInformationByHandle(handle, ctypes.byref(legacy)):
            legacy_ino = (int(legacy.nFileIndexHigh) << 32) | int(legacy.nFileIndexLow)
            if (int(legacy.dwVolumeSerialNumber), legacy_ino) == expected:
                return True
        return False

    def _final_path(handle: Any) -> str:
        buf = ctypes.create_unicode_buffer(1024)
        length = int(kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0))
        if length >= len(buf):
            buf = ctypes.create_unicode_buffer(length + 1)
            length = int(kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0))
        return buf.value if length > 0 else ""

    dir_items = list(directories.items())
    if not dir_items or dir_items[-1][0] != child.parent:
        return False
    # Pin directories from the private sessions root down to child.parent without FILE_SHARE_DELETE (0x3)
    # so no directory in the approved subtree or the file itself can be renamed/moved during verification.
    pin_start = next((idx for idx, (path, _) in enumerate(dir_items) if path.name == "sessions"), len(dir_items) - 1)
    pinned_handles: list[tuple[Path, Any, str]] = []
    file_handle = None
    try:
        for path, expected in dir_items[pin_start:]:
            # FILE_LIST_DIRECTORY (0x1) | FILE_READ_ATTRIBUTES (0x80) participates in NTFS share-mode
            # enforcement so omitting FILE_SHARE_DELETE (0x3) blocks concurrent DELETE/rename (error 32).
            dh = kernel32.CreateFileW(os.fsdecode(path), 0x00000081, 0x3, None, 3, 0x02200000, None)
            if dh in (None, 0, invalid_handle):
                return False
            attrs = _handle_attrs(dh)
            if attrs is None or not (attrs & dir_flag) or (attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                kernel32.CloseHandle(dh)
                return False
            if not _handle_matches_identity(dh, expected):
                kernel32.CloseHandle(dh)
                return False
            fp = _final_path(dh)
            if not fp:
                kernel32.CloseHandle(dh)
                return False
            if pinned_handles:
                prev_fp = pinned_handles[-1][2]
                if os.path.normcase(fp) != os.path.normcase(prev_fp.rstrip("\\") + "\\" + path.name):
                    kernel32.CloseHandle(dh)
                    return False
            pinned_handles.append((path, dh, fp))

        # DELETE (0x10000) | FILE_READ_ATTRIBUTES (0x80), share read|write only (0x3),
        # OPEN_EXISTING (3), FILE_FLAG_OPEN_REPARSE_POINT (0x00200000).
        file_handle = kernel32.CreateFileW(os.fsdecode(child), 0x00010000 | 0x00000080, 0x3, None, 3, 0x00200000, None)
        if file_handle in (None, 0, invalid_handle):
            file_handle = None
            return False
        attrs = _handle_attrs(file_handle)
        if attrs is None or (attrs & (dir_flag | stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            return False
        if not _handle_matches_identity(file_handle, identity):
            return False
        file_fp = _final_path(file_handle)
        parent_fp = pinned_handles[-1][2]
        if not file_fp or os.path.normcase(file_fp) != os.path.normcase(parent_fp.rstrip("\\") + "\\" + child.name):
            return False
        if any(_path_identity(path.lstat(), stat.S_ISDIR) != expected for path, expected in dir_items):
            return False
        disp = _FILE_DISPOSITION_INFO(1)
        return bool(kernel32.SetFileInformationByHandle(file_handle, 4, ctypes.byref(disp), ctypes.sizeof(disp)))
    finally:
        # Close file handle first so the disposition delete executes while parent directories remain pinned.
        if file_handle is not None:
            kernel32.CloseHandle(file_handle)
        for _, dh, _ in reversed(pinned_handles):
            kernel32.CloseHandle(dh)

def _unlink_verified_rollout(
    child: Path, identity: tuple[int, int], directories: dict[Path, tuple[int, int]], dir_fd: int | None,
) -> bool:
    """Recheck the file and its full directory chain immediately before deletion."""
    if not identity[1]:
        return False
    if dir_fd is None and os.name == "nt":
        return _unlink_windows_verified_rollout(child, identity, directories)
    if dir_fd is not None:
        info = os.lstat(child.name, dir_fd=dir_fd)
    else:
        info = child.lstat()
    if _path_identity(info, stat.S_ISREG) != identity:
        return False
    if any(_path_identity(path.lstat(), stat.S_ISDIR) != expected for path, expected in directories.items()):
        return False
    if dir_fd is not None:
        # POSIX lacks funlink(fd); unlinkat on the pinned dir_fd is the strongest kernel-supported primitive.
        os.unlink(child.name, dir_fd=dir_fd)
    else:
        child.unlink()
    return True

def _unlink_via_facade(child: Path, identity: tuple[int, int], directories: dict[Path, tuple[int, int]], dir_fd: int | None) -> bool:
    """Honor legacy monkey patches installed on ``codex_telemetry``."""
    facade = sys.modules.get("codex_telemetry")
    hook = getattr(facade, "_unlink_verified_rollout", None) if facade is not None else None
    if hook is not None and hook is not _unlink_verified_rollout:
        return bool(hook(child, identity, directories, dir_fd))
    return _unlink_verified_rollout(child, identity, directories, dir_fd)


def _walk_private_rollouts(
    directory: Path, names: re.Pattern[str], directories: dict[Path, tuple[int, int]], *,
    use_dir_fd: bool, parent_fd: int | None = None,
) -> int:
    deleted = 0
    fd = None
    try:
        if use_dir_fd:
            fd = os.open(directory.name if parent_fd is not None else directory,
                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            if _path_identity(os.fstat(fd), stat.S_ISDIR) != directories[directory]:
                return 0
        for name in os.listdir(fd if fd is not None else directory):
            child = directory / name
            try:
                info = os.lstat(name, dir_fd=fd) if fd is not None else child.lstat()
                if (identity := _path_identity(info, stat.S_ISDIR)) is not None:
                    if identity[1] and identity not in directories.values():
                        deleted += _walk_private_rollouts(child, names, {**directories, child: identity},
                                                          use_dir_fd=use_dir_fd, parent_fd=fd)
                elif (child.suffix.lower() == ".jsonl" and names.search(name)
                      and (identity := _path_identity(info, stat.S_ISREG)) is not None):
                    deleted += _unlink_via_facade(child, identity, directories, fd)
            except OSError:
                continue
    except OSError:
        pass
    finally:
        if fd is not None:
            os.close(fd)
    return deleted

def delete_private_codex_sessions(
    data_dir: Path, session_ids: Iterable[str], *, home_id: str = "default",
) -> int:
    """Remove matching rollouts only from a verified, non-linked, plugin-owned session tree."""
    ids = {sid.lower() for sid in session_ids if isinstance(sid, str) and _SESSION_UUID_RE.fullmatch(sid)}
    if not ids:
        return 0
    names = re.compile(r"(?<![0-9a-f])(?:" + "|".join(sorted(ids)) + r")(?![0-9a-f])", re.IGNORECASE)
    root = codex_catalog.get_plugin_data_dir(data_dir).absolute()
    home = codex_catalog.get_private_codex_home_by_id(root, home_id)
    sessions = home / "sessions"
    try:
        directories = {}
        for path in (*reversed(sessions.parents), sessions):
            identity = _path_identity(path.lstat(), stat.S_ISDIR)
            if not identity or not identity[1]:
                return 0
            directories[path] = identity
        if not codex_catalog.is_managed_private_codex_home(home):
            return 0
        codex_catalog._read_private_home_receipt(home, home_id)
        if any(codex_catalog._private_home_overlaps(home, personal) for personal in (
            Path.home() / ".codex", get_codex_home(),
            codex_catalog.get_codex_home(codex_catalog.read_install_receipt().get("codexHome")),
        )):
            return 0
        if codex_catalog._private_home_is_protected(root, home_id):
            return 0
    except (OSError, RuntimeError, ValueError):
        return 0

    return _walk_private_rollouts(sessions, names, directories, use_dir_fd=os.name == "posix")

def retention_reference(data: dict[str, Any], fallback: float | None = None) -> float | None:
    for key in ("closed_at", "finished_at", "started_at"):
        value = data.get(key)
        if type(value) in (int, float) and value > 0 and math.isfinite(value):
            return float(value)
    return fallback

def verified_run_directory(runs_dir: Path, run_id: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id) or ".." in run_id:
        return None
    child = runs_dir / run_id
    try:
        codex_catalog._check_private_directory_chain(child.absolute())
        if child.resolve(strict=True) == runs_dir.resolve(strict=True) / run_id:
            return child
    except (OSError, RuntimeError, ValueError):
        pass
    return None

def _safe_rmtree(root: Path) -> None:
    """先验证完整树，再按反序逐项核验并删除；不让旧版 rmtree 进入 Junction。"""
    root = root.absolute()
    codex_catalog._check_private_directory_chain(root)
    if not _regular_path(root, stat.S_ISDIR):
        raise ValueError("Refusing to delete linked run directory.")

    def checked(path: Path, expected: os.stat_result | None = None) -> os.stat_result:
        info = path.lstat()
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or not info.st_ino or (expected is not None and not os.path.samestat(info, expected))):
            raise ValueError("Unsafe or changed entry in run directory.")
        return info

    entries = {}
    pending = [root]
    while pending:
        path = pending.pop()
        info = entries[path] = checked(path)
        if stat.S_ISDIR(info.st_mode):
            codex_catalog._check_private_directory_chain(path)
            pending.extend(path.iterdir())

    for path, expected in reversed(entries.items()):
        codex_catalog._check_private_directory_chain(path.parent)
        if path != root:
            checked(path.parent, entries[path.parent])
        info = checked(path, expected)
        remove = os.rmdir if stat.S_ISDIR(info.st_mode) else os.unlink
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if (not os.path.samestat(os.fstat(fd), checked(path.parent, entries.get(path.parent)))
                        or not os.path.samestat(os.lstat(path.name, dir_fd=fd), info)):
                    raise ValueError("Run entry changed before deletion.")
                remove(path.name, dir_fd=fd)
            finally:
                os.close(fd)
        else:
            try:
                remove(path)
            except PermissionError:
                # 只读快照允许重试，但不得沿硬链接修改用户源文件的只读位。
                codex_catalog._check_private_directory_chain(path.parent)
                info = checked(path, expected)
                if info.st_mode & stat.S_IWRITE or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
                    raise
                path.chmod(info.st_mode | stat.S_IREAD | stat.S_IWRITE)
                checked(path, expected)
                remove(path)


def prune_expired_runs(
    runs_dir: Path,
    data_dir: Path | None = None,
    retention_hours: int = 24,
    active_run_ids: set[str] | None = None,
    pinned_run_ids: set[str] | None = None,
    protected_run_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Account for expired runs before deleting their directories; report private session IDs for cleanup."""
    if data_dir is None:
        ddir = Path(runs_dir)
        rdir = ddir / "runs"
    else:
        rdir = Path(runs_dir)
        ddir = Path(data_dir)
    pruned_ids: list[str] = []
    session_ids: set[str] = set()
    excluded = (active_run_ids or set()) | (pinned_run_ids or set()) | (protected_run_ids or set())
    cutoff = time.time() - max(1, int(retention_hours)) * 3600
    try:
        codex_catalog._check_private_directory_chain(ddir.absolute())
        codex_catalog._check_private_directory_chain(rdir.absolute())
        children = sorted(rdir.iterdir()) if _regular_path(ddir, stat.S_ISDIR) else []
    except (OSError, ValueError):
        children = []
    for child in children:
        if child.name in excluded or verified_run_directory(rdir, child.name) is None:
            continue
        state_path = child / "state.json"
        if not _regular_path(state_path, stat.S_ISREG):
            continue
        try:
            run_info = child.lstat()
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("status") not in _TERMINAL_STATUSES or data.get("pinned") is True:
                continue
            if retention_reference(data, state_path.stat().st_mtime) >= cutoff:
                continue
            data["run_id"] = child.name
            if not data.get("launch_rolled_back"):
                append_ledger_record(ddir, data)
            if verified_run_directory(rdir, child.name) != child or not os.path.samestat(run_info, child.lstat()):
                continue
            _safe_rmtree(child)
        except (OSError, ValueError):
            continue
        pruned_ids.append(child.name)
        if (not data.get("launch_rolled_back") and data.get("codex_home_mode") == "private"
                and isinstance(data.get("session_id"), str)):
            session_ids.add(data["session_id"])
    return {"pruned": len(pruned_ids), "pruned_run_ids": pruned_ids, "private_session_ids": sorted(session_ids)}

def compute_archive_metrics(runs_dir: Path, runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Count closed non-expired runs and compute total byte size inside `runs_dir`."""
    closed_count = sum(
        1 for r in runs if (r.get("closed") or r.get("closed_at")) and not r.get("expired")
    )
    total_bytes = 0
    rdir = Path(runs_dir)
    if rdir.is_dir():
        for root, _, files in os.walk(rdir):
            for fname in files:
                try:
                    total_bytes += (Path(root) / fname).stat().st_size
                except OSError:
                    pass
    return {
        "archive_24h_count": closed_count,
        "archive_storage_bytes": total_bytes,
    }


def append_ledger_record(*args: Any, **kwargs: Any) -> Any:
    """Resolve the facade ledger writer lazily for archive compatibility."""
    from codex_telemetry import append_ledger_record as _append
    return _append(*args, **kwargs)
