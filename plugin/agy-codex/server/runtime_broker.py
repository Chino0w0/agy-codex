"""Per-data-directory task owner and OS-ACL local IPC control plane.

MCP and Sidecar are clients. Neither a client connection nor UI attachment owns
an AppServerClient, a pool lease, or a run. The on-disk journal is not a retry
queue: an intent without a committed reply is ambiguous, not safe to resend.
"""
from __future__ import annotations

import argparse
import copy
import errno
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import codex_catalog
import codex_broker_telemetry
import codex_handoff
import codex_recovery
import codex_run
from codex_app_server_client import (
    AppServerClient,
    AppServerError,
    AppServerPool,
    _env_secret_values,
    redact_diagnostic_text,
    windows_no_window_popen_kwargs,
)

__all__ = ["BrokerSingletonLock", "GroupControlLedger", "RuntimeBroker",
           "RuntimeBrokerServer", "RuntimeBrokerClient", "start_or_connect_broker"]

_TOKEN = "runtime-broker.token"
_METADATA = "runtime-broker.json"
_IPC_SOCKET = "runtime-broker.sock"
_IPC_TRANSPORT = "named_pipe" if os.name == "nt" else "unix_socket"
_TERMINAL = codex_recovery.TERMINAL_RUN_STATUSES
_FILE_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_MAX_IPC_BODY = 2 * 1024 * 1024
_MAX_IPC_RESPONSE_BODY = 32 * 1024 * 1024
_MAX_WAIT = 300.0
_MAX_FINAL_BYTES = 64 * 1024
_MAX_HANDOFF_BYTES = 20 * 1024 * 1024
_ACTIVE_REMOTE = {"inProgress", "running"}
_END_REMOTE = {"completed": "done", "failed": "error", "interrupted": "cancelled", "cancelled": "cancelled"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_ACTIVITY_NOTIFICATIONS = frozenset({
    "turn/completed", "turn/diff/updated", "thread/status/changed", "turn/plan/updated",
    "thread/tokenUsage/updated", "codex/event/token_count", "error.willRetry", "item/started", "item/completed",
    "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
})
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SERVER_VERSION = "1.8.0"
_INSTALL_RECEIPT = codex_catalog.read_install_receipt(PLUGIN_ROOT)
_raw_startup_commit = _INSTALL_RECEIPT.get("commitSha")
STARTUP_COMMIT = _raw_startup_commit.strip().lower() if isinstance(_raw_startup_commit, str) and _raw_startup_commit.strip() else None


def _disk_install_identity() -> tuple[str | None, str | None]:
    version = None
    commit = None
    try:
        plugin = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        raw_version = plugin.get("version") if isinstance(plugin, dict) else None
        version = raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else None
    except (OSError, ValueError, TypeError):
        pass
    try:
        receipt = codex_catalog.read_install_receipt(PLUGIN_ROOT)
        raw_commit = receipt.get("commitSha") if isinstance(receipt, dict) else None
        commit = raw_commit.strip().lower() if isinstance(raw_commit, str) and raw_commit.strip() else None
    except (OSError, ValueError, TypeError):
        commit = STARTUP_COMMIT
    return version, commit


def _sanitize_control_preview(text: str, *, secrets: Sequence[str] = (), image_paths: Sequence[str] = (),
                              limit: int = 240) -> str:
    preview = str(text) if isinstance(text, str) else ""
    for image_path in sorted((path for path in image_paths if isinstance(path, str) and path), key=len, reverse=True):
        preview = preview.replace(image_path, "<image>")
    return redact_diagnostic_text(preview, secrets, limit=limit)


def _identifier(value: str) -> str:
    if (not isinstance(value, str) or not _ID.fullmatch(value)
            or value.casefold() in codex_catalog._WINDOWS_DEVICE_NAMES):
        raise ValueError("invalid broker identifier")
    return value


def _directory(path: Path, *, create: bool = False, private: bool = False) -> Path:
    path = path.expanduser().absolute()
    if os.name == "nt":
        if any(part.endswith((" ", ".")) for part in path.parts[1:]):
            raise ValueError("aliased broker path")
        codex_handoff._check_path_syntax(str(path), "Broker path")
    codex_catalog._check_private_directory_chain(path)
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        codex_catalog._check_private_directory_chain(path)
    if private and os.name == "posix":
        try:
            info = path.stat()
        except FileNotFoundError:
            pass
        else:
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("broker directory must not be writable by other users")
    return path.resolve()


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("broker file must be a regular non-linked file")
    return info


def _verified_fd(fd: int, path: Path, before: os.stat_result | None = None) -> os.stat_result:
    actual = _regular(path)
    if not os.path.samestat(os.fstat(fd), actual) or (before is not None and not os.path.samestat(before, actual)):
        raise ValueError("broker file changed during open")
    return actual


def _read(path: Path, *, secret: bool = False) -> str:
    _directory(path.parent, private=True)
    before = _regular(path)
    with os.fdopen(os.open(path, os.O_RDONLY | _FILE_FLAGS), encoding="utf-8") as stream:
        info = _verified_fd(stream.fileno(), path, before)
        if secret and os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("broker token must be private")
        return stream.read()


def _windows_private_file(path: Path) -> int:
    """Create a new file with a protected ACL for the current user and SYSTEM."""
    import ctypes as c
    import ctypes.wintypes as w
    import msvcrt

    adv = c.WinDLL("advapi32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)

    class SecurityAttributes(c.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]

    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    kernel.LocalFree.argtypes = (c.c_void_p,)
    kernel.LocalFree.restype = c.c_void_p
    adv.OpenProcessToken.argtypes = (w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
    adv.GetTokenInformation.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD))
    adv.ConvertSidToStringSidW.argtypes = (c.c_void_p, c.POINTER(w.LPWSTR))
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.POINTER(w.DWORD))
    kernel.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(SecurityAttributes),
                                  w.DWORD, w.DWORD, w.HANDLE)
    kernel.CreateFileW.restype = w.HANDLE
    token, sid, sd = w.HANDLE(), w.LPWSTR(), c.c_void_p()
    if not adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, c.byref(token)):
        raise c.WinError(c.get_last_error())
    try:
        size = w.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, c.byref(size))  # TokenUser
        buf = c.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, 1, buf, size, c.byref(size)):
            raise c.WinError(c.get_last_error())
        if not adv.ConvertSidToStringSidW(c.cast(buf, c.POINTER(c.c_void_p))[0], c.byref(sid)):
            raise c.WinError(c.get_last_error())
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"D:P(A;;FA;;;{sid.value})(A;;FA;;;SY)", 1, c.byref(sd), None):
            raise c.WinError(c.get_last_error())
        attrs = SecurityAttributes(c.sizeof(SecurityAttributes), sd, False)
        handle = kernel.CreateFileW(str(path), 0x40000000, 0, c.byref(attrs), 1, 0x80, None)
        if handle == c.c_void_p(-1).value:
            raise c.WinError(c.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
        except BaseException:
            kernel.CloseHandle(handle)
            raise
    finally:
        if sid:
            kernel.LocalFree(c.cast(sid, c.c_void_p))
        if sd:
            kernel.LocalFree(sd)
        kernel.CloseHandle(token)


def _atomic_write(path: Path, text: str, *, secret: bool = False) -> None:
    _directory(path.parent, private=True)
    with suppress(FileNotFoundError):
        _regular(path)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = (_windows_private_file(tmp) if secret and os.name == "nt"
          else os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_FLAGS, 0o600))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            import ctypes as c
            import ctypes.wintypes as w

            move = c.WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = (w.LPCWSTR, w.LPCWSTR, w.DWORD)
            for attempt in range(5):
                if move(str(tmp), str(path), 0x9):  # REPLACE_EXISTING | WRITE_THROUGH
                    break
                err = c.get_last_error()
                if attempt == 4 or err not in (5, 32, 33):
                    raise c.WinError(err)
                time.sleep(0.01 * 2**attempt)
        else:
            os.replace(tmp, path)
            dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        with suppress(FileNotFoundError):
            tmp.unlink()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))


class BrokerSingletonLock:
    """Hold an OS lock on a stable inode/handle; never unlink that lock file."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = _directory(Path(data_dir), private=True)
        self.owner_epoch: int | None = None
        self.started_at: float | None = None
        self._token: str | None = None
        self._fd: int | None = None

    def acquire(self) -> bool:
        if self._fd is not None:
            raise RuntimeError("broker lock already acquired")
        _directory(self.data_dir, create=True, private=True)
        path = self.data_dir / "runtime-broker.lock"
        before = None
        with suppress(FileNotFoundError):
            before = _regular(path)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _FILE_FLAGS, 0o600)
        try:
            _verified_fd(fd, path, before)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    return False
                raise
            _verified_fd(fd, path)
            epoch_path = self.data_dir / "runtime-broker.epoch"
            previous = 0
            with suppress(FileNotFoundError):
                previous = int(_read(epoch_path))
            if previous < 0:
                raise ValueError("invalid broker epoch")
            epoch = previous + 1
            _atomic_write(epoch_path, str(epoch))
            token = secrets.token_hex(32)
            _atomic_write(self.data_dir / _TOKEN, token, secret=True)
            self.owner_epoch, self.started_at, self._token = epoch, time.time(), token
            self._fd, fd = fd, -1
            return True
        finally:
            if fd != -1:
                os.close(fd)

    def publish(self, ipc_endpoint: str, *, ui_attached: bool, ipc_transport: str = _IPC_TRANSPORT) -> dict[str, Any]:
        if self._fd is None or not isinstance(ipc_endpoint, str) or not ipc_endpoint.strip():
            raise RuntimeError("cannot publish broker without a lock and listener")
        metadata = {"pid": os.getpid(), "owner_epoch": self.owner_epoch, "ipc_transport": ipc_transport,
                    "ipc_endpoint": ipc_endpoint, "started_at": self.started_at, "ui_attached": bool(ui_attached)}
        _atomic_write(self.data_dir / _METADATA, _json(metadata))
        return metadata

    def release(self) -> None:
        if self._fd is not None:
            try:
                for name in (_METADATA, _TOKEN):
                    path = self.data_dir / name
                    with suppress(OSError):
                        _regular(path)
                        path.unlink()
                if os.name == "posix":
                    sock_path = self.data_dir / _IPC_SOCKET
                    with suppress(OSError):
                        if stat.S_ISSOCK(sock_path.lstat().st_mode):
                            sock_path.unlink()
            finally:
                os.close(self._fd)
                self._fd = None
                self._token = None

    close = release

    def __enter__(self) -> BrokerSingletonLock:
        if not self.acquire():
            raise RuntimeError("broker already owned")
        return self

    def __exit__(self, *_: Any) -> None:
        self.release()


class GroupControlLedger:
    """Single-owner journal: event, idempotency receipt and run state in one atomic image."""

    def __init__(self, data_dir: Path | str, group_id: str, *, event_limit: int = 100) -> None:
        self.group_id = _identifier(group_id)
        if event_limit < 1:
            raise ValueError("invalid control history size")
        self.event_limit = event_limit
        self.lock = threading.RLock()
        folder = _directory(Path(data_dir) / "broker-control", create=True, private=True)
        self.path = folder / f"{group_id}.json"
        try:
            state = json.loads(_read(self.path))
        except FileNotFoundError:
            state = {"group_id": group_id, "control_seq": 0, "events": [], "receipts": {},
                     "head_run_id": None, "runs": {}}
        if state["group_id"] != group_id:
            raise ValueError("aliased broker group identifier")
        self._state = state
        recovered = copy.deepcopy(state)
        for entry in recovered["receipts"].values():
            if entry.pop("pending_intent", False):
                self._finish_in(recovered, entry, "unknown", "delivery_unknown")
        if recovered != state:
            self._save(recovered)

    def _save(self, state: dict[str, Any]) -> None:
        _atomic_write(self.path, _json(state))
        self._state = state

    @property
    def control_seq(self) -> int:
        return self._state["control_seq"]

    @property
    def head_run_id(self) -> str | None:
        return self._state["head_run_id"]

    @staticmethod
    def _key(actor: str, request_id: str) -> str:
        return _json([actor, request_id])

    def lookup(self, actor: str, request_id: str, digest: str) -> dict[str, Any] | None:
        with self.lock:
            entry = self._state["receipts"].get(self._key(actor, request_id))
            if entry is None:
                return None
            if entry["payload_hash"] != digest:
                return {**entry["receipt"], "ok": False, "disposition": "rejected", "reason_code": "idempotency_conflict"}
            result = copy.deepcopy(entry["receipt"])
            result["ok"] = result.get("disposition") == "accepted"
            return result

    def _event(self, state: dict[str, Any], actor: str, kind: str, disposition: str, reason: str | None,
               *, run_id: str | None = None, turn_id: str | None = None,
               prompt_preview: str | None = None) -> int:
        state["control_seq"] += 1
        seq = state["control_seq"]
        event = {"seq": seq, "run_id": run_id, "turn_id": turn_id, "ts": time.time(), "actor": actor,
                 "kind": kind, "disposition": disposition, "reason_code": reason,
                 "summary": kind.replace("_", " ")}
        if prompt_preview:
            event["prompt_preview"] = prompt_preview
        state["events"].append(event)
        state["events"] = state["events"][-self.event_limit:]
        return seq

    def record(self, receipt: dict[str, Any], digest: str, *, intent: str | None = None,
               prompt_preview: str | None = None) -> dict[str, Any]:
        with self.lock:
            state = copy.deepcopy(self._state)
            receipt = copy.deepcopy(receipt)
            receipt["ok"] = receipt.get("disposition") == "accepted"
            key = self._key(receipt["actor"], receipt["request_id"])
            if key in state["receipts"]:
                raise RuntimeError("idempotency key already recorded")
            if intent:
                receipt["control_seq"] = self._event(
                    state, receipt["actor"], intent, "unknown", "delivery_unknown",
                    run_id=receipt.get("run_id"), turn_id=receipt.get("turn_id"), prompt_preview=prompt_preview,
                )
            state["receipts"][key] = {"payload_hash": digest, "receipt": receipt, "pending_intent": bool(intent)}
            self._save(state)
            return copy.deepcopy(receipt)

    @staticmethod
    def _finish_in(state: dict[str, Any], entry: dict[str, Any], disposition: str, reason: str | None) -> None:
        receipt = entry["receipt"]
        receipt.update(ok=(disposition == "accepted"), disposition=disposition, reason_code=reason)
        for event in reversed(state["events"]):
            if event["seq"] == receipt["control_seq"]:
                event.update(disposition=disposition, reason_code=reason)
                break

    def finish(self, actor: str, request_id: str, disposition: str, reason: str | None = None) -> dict[str, Any]:
        with self.lock:
            state = copy.deepcopy(self._state)
            entry = state["receipts"][self._key(actor, request_id)]
            if not entry.pop("pending_intent", False):
                raise RuntimeError("control intent already committed")
            self._finish_in(state, entry, disposition, reason)
            self._save(state)
            return copy.deepcopy(entry["receipt"])

    def append_event(self, actor: str, kind: str, disposition: str, reason: str | None = None, *,
                     run_id: str | None = None, turn_id: str | None = None,
                     prompt_preview: str | None = None) -> int:
        with self.lock:
            state = copy.deepcopy(self._state)
            seq = self._event(state, actor, kind, disposition, reason,
                              run_id=run_id, turn_id=turn_id, prompt_preview=prompt_preview)
            self._save(state)
            return seq

    def events_after(self, cursor: int, *, limit: int = 32) -> dict[str, Any]:
        with self.lock:
            events = self._state["events"]
            retained = [event for event in events if event["seq"] > cursor]
            return {"control_seq": self.control_seq, "control_events": copy.deepcopy(retained[:limit]),
                    "has_more": len(retained) > limit, "cursor_expired": bool(events and cursor < events[0]["seq"] - 1)}

    def save_run(self, run: dict[str, Any], *, head: bool = False) -> None:
        with self.lock:
            state = copy.deepcopy(self._state)
            state["runs"][run["run_id"]] = dict(run)
            if head:
                state["head_run_id"] = run["run_id"]
            self._save(state)

    def runs(self) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(list(self._state["runs"].values()))


@dataclass
class _QuestionRPC:
    rpc_id: int | str
    questions: dict[str, dict[str, Any]]
    expires: float
    answers: dict[str, str] = field(default_factory=dict)
    state: str = "pending"
    timer: threading.Timer | None = None


@dataclass
class _Run:
    record: dict[str, Any]
    client: AppServerClient | None = None
    pool_key: tuple[Any, ...] | None = None
    cwd: Path | None = None
    run_dir: Path | None = None
    artifact_registry: Mapping[str, Path] | None = None
    transport: str = "lost"
    telemetry: dict[str, Any] = field(default_factory=dict)
    questions: dict[str, _QuestionRPC] = field(default_factory=dict)
    leased: bool = False
    structured: bool = False
    worktree: Mapping[str, str] | None = None
    timeout_timer: threading.Timer | None = None
    timeout_sec: int = 0
    prior_turn_ids: frozenset[str] = field(default_factory=frozenset)
    completing: bool = False
    last_activity_at: float = field(default_factory=time.time)
    completed_commands: int = 0
    in_flight_command: str | None = None
    completed_command_ids: set[str] = field(default_factory=set)
    command_events: list[dict[str, Any]] = field(default_factory=list)
    last_anon_cmd_sig: tuple[str, str] | None = None
    activity_events: list[dict[str, Any]] = field(default_factory=list)
    saw_reasoning: bool = False
    observed: dict[str, str] = field(default_factory=dict)
    env_secrets: tuple[str, ...] = ()


def _configured_max_clients(data_dir: Path, fallback: int = 5) -> int:
    try:
        cfg = codex_catalog.load_workbench_config(data_dir)
        raw = int((cfg.get("mapping") or {}).get("max_concurrent_runs", fallback))
        return max(fallback, min(20, raw))
    except Exception:
        return fallback


def _append_broker_log(run_dir: Path | None, lines: Sequence[str], *, secrets: Sequence[str] = ()) -> None:
    if run_dir is None or not lines:
        return
    try:
        safe_dir = _directory(Path(run_dir), create=True)
        target = safe_dir / "codex.log"
        if target.exists():
            _regular(target)
        elif target.is_symlink():
            return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        rendered = []
        for entry in lines:
            clean = redact_diagnostic_text(str(entry), secrets, limit=600)
            if clean:
                rendered.append(f"[{stamp}] {clean}\n")
        if not rendered:
            return
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.writelines(rendered)
    except (OSError, ValueError):
        pass


def _format_exc_diagnostic(exc: Exception, *, reason: str, secrets: Sequence[str] = ()) -> str:
    code = getattr(exc, "code", None)
    raw_msg = str(exc) if str(exc) else ""
    msg = redact_diagnostic_text(raw_msg, secrets, limit=480)
    prefix = f"{reason} (code={code})" if code is not None else reason
    return redact_diagnostic_text(f"{prefix}: {msg}" if msg else prefix, secrets, limit=600)


class RuntimeBroker:
    """Manage one active head per group, with independent transports between groups."""

    def __init__(self, data_dir: Path | str, *, client_factory: Callable[..., AppServerClient] = AppServerClient,
                 pool: AppServerPool | None = None, question_timeout: float = 120.0,
                 max_clients: int | None = None) -> None:
        if not 0 < question_timeout < math.inf:
            raise ValueError("invalid question timeout")
        self.owner = BrokerSingletonLock(data_dir)
        if not self.owner.acquire():
            raise RuntimeError("broker already owned")
        self.data_dir = self.owner.data_dir
        self._pool_owned = pool is None and max_clients is None
        resolved_max = max_clients if max_clients is not None else _configured_max_clients(self.data_dir)
        self.pool = pool if pool is not None else AppServerPool(max_clients=resolved_max, client_factory=client_factory)
        self._require_private_home = self.pool.client_factory is AppServerClient
        self.question_timeout = question_timeout
        self.ui_attached = False
        self._publish_ui: Callable[[bool], None] | None = None
        self._table_lock = threading.RLock()
        self._changed = threading.Condition()
        self._generation = 0
        self._closing = False
        self._groups: dict[str, GroupControlLedger] = {}
        self._runs: dict[str, _Run] = {}
        self._key_owners: dict[tuple[Any, ...], str] = {}
        try:
            folder = _directory(self.data_dir / "broker-control", create=True, private=True)
            for path in folder.glob("*.json"):
                group = self._group(path.stem)
                for record in group.runs():
                    run_key = _identifier(record["run_id"]).casefold()
                    if run_key in self._runs:
                        raise ValueError("duplicate journaled run identifier")
                    raw_cwd = record.get("cwd")
                    raw_run_dir = record.get("run_dir")
                    raw_wt = record.get("worktree")
                    self._runs[run_key] = _Run(
                        record,
                        cwd=Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd else None,
                        run_dir=Path(raw_run_dir) if isinstance(raw_run_dir, str) and raw_run_dir else None,
                        worktree=dict(raw_wt) if isinstance(raw_wt, Mapping) else None,
                        structured=bool(record.get("structured", False)),
                    )
        except BaseException:
            self.owner.release()
            raise

    def _group(self, group_id: str) -> GroupControlLedger:
        key = _identifier(group_id).casefold()
        with self._table_lock:
            group = self._groups.get(key)
            if group is None:
                group = self._groups[key] = GroupControlLedger(self.data_dir, group_id)
            elif group.group_id != group_id:
                raise ValueError("aliased broker group identifier")
            return group

    def _run(self, run_id: str) -> _Run | None:
        if not isinstance(run_id, str):
            return None
        with self._table_lock:
            run = self._runs.get(run_id.casefold())
            return run if run and run.record["run_id"] == run_id else None

    def _notify(self) -> None:
        with self._changed:
            self._generation += 1
            self._changed.notify_all()

    def active_run_count(self) -> int:
        with self._table_lock:
            return sum(
                run.record.get("status") not in _TERMINAL or run.completing
                for run in self._runs.values()
            )

    def has_pending_control_intent(self) -> bool:
        with self._table_lock:
            groups = list(self._groups.values())
        for group in groups:
            with group.lock:
                if any(entry.get("pending_intent") is True for entry in group._state.get("receipts", {}).values()):
                    return True
        return False

    def _save_run(self, group: GroupControlLedger, run: _Run, *, head: bool = False, **changes: Any) -> None:
        next_record = {**run.record, **changes}
        group.save_run(next_record, head=head)
        run.record = next_record
        self._notify()

    def _release(self, run: _Run) -> None:
        if run.timeout_timer:
            run.timeout_timer.cancel()
            run.timeout_timer = None
        if run.leased:
            self.pool.release_lease(run.pool_key)
            run.leased = False

    def _view(self, group: GroupControlLedger, run: _Run) -> dict[str, Any]:
        record = run.record
        recovery = codex_recovery.compute_recovery_state(
            {**record, "session_id": record.get("thread_id")}, {"head_run_id": group.head_run_id}, None,
            authorized=True, worktree_intact=False, policy_matches=False,
            live_broker_attached=run.transport == "attached", active_turn_id=record.get("turn_id"),
            needs_reconcile=run.transport != "attached",
        )
        fields = ("run_id", "group_id", "thread_id", "turn_id", "status", "started_at", "finished_at", "reason_code")
        fields += ("result", "reverse_handoff", "handoff_failure_reason", "last_agent_message",
                   "diagnostic_output", "batch_seq", "staged_bytes")
        return {**{key: copy.deepcopy(record.get(key)) for key in fields}, "transport": run.transport,
                "control_seq": group.control_seq, "recovery": recovery, "pending_questions": self._pending(run),
                "last_activity_at": run.last_activity_at,
                "ephemeral": bool(record.get("ephemeral", False)),
                "live_phase": codex_broker_telemetry.compute_live_phase(record.get("status", ""), in_flight_command=run.in_flight_command, completed_commands=run.completed_commands, saw_reasoning=run.saw_reasoning, saw_any_event=bool(run.activity_events or run.command_events)),
                "observed": dict(run.observed),
                "completed_commands": max(run.completed_commands, int(record.get("completed_commands") or 0)),
                "in_flight_command": run.in_flight_command}

    def get_run(self, run_id: str) -> dict[str, Any]:
        run = self._run(run_id)
        if run is None:
            return {"run_id": run_id, "reason_code": "run_not_found"}
        group = self._group(run.record["group_id"])
        with group.lock:
            telemetry = {name: value for name, value in run.telemetry.items() if not name.startswith("_")}
            return {**self._view(group, run), "telemetry": copy.deepcopy(telemetry)}

    def start_managed_turn(self, group_id: str, *, run_id: str, cwd: Path | str, prompt: str = "",
                           cmd: Sequence[str] = (), env: Mapping[str, str] | None = None,
                           pool_key: Sequence[Any] | None = None, thread_id: str | None = None,
                           input_items: list[dict[str, Any]] | None = None,
                           thread_options: Mapping[str, Any] | None = None, turn_options: Mapping[str, Any] | None = None,
                           run_dir: Path | str | None = None,
                           fork_from_thread_id: str | None = None, fork_last_turn_id: str | None = None,
                           initial_handoff_batch_seq: int = 0, initial_handoff_bytes: int = 0,
                           worktree: Mapping[str, str] | None = None, timeout_sec: int = 0,
                           artifact_registry: Mapping[str, Path] | None = None) -> dict[str, Any]:
        """Start a turn once. Launch options are trusted host inputs, not MCP tool arguments."""
        if (type(initial_handoff_batch_seq) is not int or initial_handoff_batch_seq < 0
                or type(initial_handoff_bytes) is not int or not 0 <= initial_handoff_bytes <= _MAX_HANDOFF_BYTES
                or (initial_handoff_bytes and not initial_handoff_batch_seq)):
            raise ValueError("invalid initial handoff counters")
        if (fork_from_thread_id is not None and (thread_id is not None or not isinstance(fork_from_thread_id, str)
                                                or not fork_from_thread_id.strip())
                or fork_last_turn_id is not None and (fork_from_thread_id is None or not isinstance(fork_last_turn_id, str)
                                                     or not fork_last_turn_id.strip())):
            raise ValueError("invalid fork source")
        if type(timeout_sec) is not int or timeout_sec < 0:
            raise ValueError("invalid turn timeout")
        run_key = _identifier(run_id).casefold()
        group = self._group(group_id)
        workdir = _directory(Path(cwd))
        if not workdir.is_dir():
            raise ValueError("invalid working directory")
        staged = _directory(Path(run_dir) if run_dir is not None else self.data_dir / "runs" / run_id)
        launch_env = dict(env) if env is not None else dict(os.environ)
        env_secrets = _env_secret_values(launch_env)
        if pool_key is None:
            # Never reuse a client across implicit launch/environment changes. This
            # identity remains in memory only; explicit keys carry a credential generation.
            generation = hashlib.sha256(_json(launch_env).encode()).hexdigest()
            policy = hashlib.sha256(_json([list(cmd), str(workdir)]).encode()).hexdigest()
            key = ("default", generation, policy, "unknown", group_id)
        else:
            key = tuple(pool_key)
        if len(key) != 5:
            raise ValueError("invalid app-server pool key")
        thread_params, turn_params = dict(thread_options or {}), dict(turn_options or {})
        ephemeral = bool(thread_params.get("ephemeral", False))
        if ephemeral and (fork_from_thread_id or thread_id):
            raise ValueError("ephemeral threads cannot fork or resume an existing thread")
        inputs = input_items if input_items is not None else AppServerClient.build_user_inputs(prompt)
        with group.lock:
            if self._closing:
                return {"run_id": run_id, "reason_code": "broker_closing"}
            existing = self._run(run_id)
            if existing is not None:
                if existing.record["group_id"] != group_id:
                    return {"run_id": run_id, "reason_code": "run_id_conflict"}
                return self._view(group, existing)
            previous = self._run(group.head_run_id) if group.head_run_id else None
            if previous and previous.record["status"] not in _TERMINAL:
                return {"run_id": run_id, "reason_code": "group_active"}
            if self._require_private_home:
                try:
                    home = _directory(Path(launch_env["CODEX_HOME"]))
                    expected = _directory(codex_catalog.get_private_codex_home_by_id(self.data_dir, key[0]))
                    if home != expected:
                        raise ValueError("not the managed private home")
                    codex_catalog._read_private_home_receipt(home, key[0])
                except (KeyError, ValueError, OSError):
                    return {"run_id": run_id, "reason_code": "private_home_required"}
                if not cmd or isinstance(cmd, (str, bytes)):
                    return {"run_id": run_id, "reason_code": "invalid_launch"}
            run = _Run({"group_id": group_id, "run_id": run_id, "status": "starting", "thread_id": None,
                        "turn_id": None, "started_at": time.time(), "batch_seq": initial_handoff_batch_seq,
                        "staged_bytes": initial_handoff_bytes, "cwd": str(workdir), "run_dir": str(staged),
                        "worktree": dict(worktree) if worktree else None,
                        "structured": turn_params.get("output_schema") is not None, "ephemeral": bool(thread_params.get("ephemeral", False))},
                       pool_key=key, cwd=workdir, run_dir=staged, worktree=dict(worktree) if worktree else None,
                       artifact_registry=dict(artifact_registry or {}), structured=turn_params.get("output_schema") is not None,
                       timeout_sec=timeout_sec, last_activity_at=0.0, env_secrets=env_secrets)
            run.last_activity_at = run.record["started_at"]
            with self._table_lock:
                if run_key in self._runs:
                    return {"run_id": run_id, "reason_code": "run_id_conflict"}
                if self._key_owners.setdefault(key, group_id) != group_id:
                    return {"run_id": run_id, "reason_code": "pool_key_conflict"}
                group.save_run(run.record, head=True)
                self._runs[run_key] = run
            self._notify()
            binding: dict[str, AppServerClient] = {}
            sent_start = False
            if self._pool_owned:
                self.pool.max_clients = max(self.pool.max_clients, _configured_max_clients(self.data_dir))
            try:
                run.client = self.pool.get_or_create(
                    key, cmd=cmd, cwd=workdir, env=launch_env, lease=True,
                    on_notification=lambda method, params: self._on_notification(group, binding, method, params),
                    on_question_pending=lambda rpc_id, params: self._on_question(group, binding, rpc_id, params),
                    on_disconnect=lambda reason: self._on_disconnect(group, binding),
                )
                binding["client"] = run.client
                run.leased = True
                if not getattr(run.client, "_broker_initialized", False):
                    run.client.initialize()
                    run.client._broker_initialized = True
                if fork_from_thread_id:
                    if thread_params.get("sandbox") != "read-only":
                        raise ValueError("a fork requires the read-only sandbox")
                    reply = run.client.thread_fork(fork_from_thread_id, last_turn_id=fork_last_turn_id,
                                                   cwd=str(workdir), sandbox="read-only")
                elif thread_id:
                    reply = run.client.thread_resume(thread_id, cwd=str(workdir), **thread_params)
                else:
                    reply = run.client.thread_start(cwd=str(workdir), **thread_params)
                actual_thread = reply.get("thread", {}).get("id")
                if (not isinstance(actual_thread, str) or not actual_thread or (thread_id and thread_id != actual_thread)
                        or actual_thread == fork_from_thread_id):
                    raise AppServerError("thread identity unavailable", reason_code="thread_mismatch")
                prior_ids = {
                    rec["turn_id"] for rec in group.runs()
                    if rec.get("thread_id") == actual_thread and isinstance(rec.get("turn_id"), str) and rec["turn_id"]
                }
                for hist in (reply.get("thread") or {}).get("turns") or ():
                    if isinstance(hist, dict) and isinstance(hist.get("id"), str) and hist["id"]:
                        prior_ids.add(hist["id"])
                run.prior_turn_ids = frozenset(prior_ids)
                self._save_run(group, run, thread_id=actual_thread)
                sent_start = True
                reply = run.client.turn_start(actual_thread, inputs, **turn_params)
                turn = reply.get("turn", {})
                actual_turn = turn.get("id")
                if not isinstance(actual_turn, str) or not actual_turn:
                    raise AppServerError("turn identity unavailable", reason_code="delivery_unknown")
                run.transport = "attached"
                self._save_run(group, run, turn_id=actual_turn, status="running")
                pending_complete: dict[str, Any] | None = None
                if turn.get("status") in _END_REMOTE:
                    run.completing = True
                    pending_complete = self._prepare_complete(group, run, turn)
                else:
                    self._arm_timeout(run)
            except (AppServerError, OSError, ValueError, TypeError) as exc:
                pending_complete = None
                reason = self._app_reason(exc)
                diag = _format_exc_diagnostic(exc, reason=reason, secrets=env_secrets)
                stderr_lines: list[str] = []
                if run.client is not None and callable(getattr(run.client, "stderr_tail", None)):
                    stderr_lines = run.client.stderr_tail(16)
                    if not stderr_lines:
                        time.sleep(0.03)
                        stderr_lines = run.client.stderr_tail(16)
                _append_broker_log(
                    run.run_dir,
                    [f"[broker] start_managed_turn failed run={run_id}: {diag}",
                     *(f"[app-server stderr] {line}" for line in stderr_lines)],
                    secrets=env_secrets,
                )
                if sent_start and reason in ("delivery_unknown", "transport_lost", "timeout"):
                    recovered = None
                    if run.client is not None and self.pool._client_alive(run.client):
                        with suppress(AppServerError, OSError):
                            recovered = self._read_latest_turn(run)
                    if recovered and recovered.get("status") in _END_REMOTE:
                        if isinstance(recovered.get("id"), str) and recovered["id"]:
                            self._save_run(group, run, turn_id=recovered["id"])
                        run.transport = "attached"
                        run.completing = True
                        pending_complete = self._prepare_complete(group, run, recovered)
                    elif recovered and recovered.get("status") in _ACTIVE_REMOTE and isinstance(recovered.get("id"), str):
                        run.transport = "attached"
                        self._save_run(group, run, turn_id=recovered["id"], status="running")
                        self._arm_timeout(run)
                    else:
                        run.transport = "lost"
                        self._save_run(group, run, reason_code="delivery_unknown", diagnostic_output=diag)
                        if reason == "transport_lost" or run.client is None or not self.pool._client_alive(run.client):
                            self._release(run)
                        else:
                            # Schedule bounded reconciliation so a wedged turn/start never leaks a pool slot forever.
                            reconcile_delay = min(15.0, float(timeout_sec)) if timeout_sec else 15.0
                            run.timeout_timer = threading.Timer(reconcile_delay, self._reconcile_ambiguous_start, args=(run_id,))
                            run.timeout_timer.daemon = True
                            run.timeout_timer.start()
                else:
                    self._save_run(group, run, status="error", reason_code=reason, diagnostic_output=diag, finished_at=time.time())
                    self._release(run)
            if pending_complete is None:
                return self._view(group, run)
        # Collect Git reverse handoff strictly outside group.lock.
        reverse = self._collect_reverse(pending_complete)
        with group.lock:
            self._finish_complete(group, run, pending_complete, reverse)
            return self._view(group, run)

    def _arm_timeout(self, run: _Run) -> None:
        if run.timeout_timer is not None:
            run.timeout_timer.cancel()
            run.timeout_timer = None
        if run.timeout_sec <= 0:
            return
        started = float(run.record.get("started_at") or time.time())
        remaining = max(0.05, float(run.timeout_sec) - max(0.0, time.time() - started))
        capped = min(remaining, float(int(threading.TIMEOUT_MAX)))
        run.timeout_timer = threading.Timer(capped, self.interrupt_turn, args=(run.record["run_id"],))
        run.timeout_timer.daemon = True
        run.timeout_timer.start()

    def _reconcile_ambiguous_start(self, run_id: str) -> None:
        run = self._run(run_id)
        if run is None:
            return
        group = self._group(run.record["group_id"])
        pending_complete: dict[str, Any] | None = None
        with group.lock:
            if self._closing or run.completing or run.record["status"] in _TERMINAL or run.record.get("turn_id") is not None:
                return
            turn = None
            if run.client is not None and self.pool._client_alive(run.client):
                with suppress(AppServerError, OSError):
                    turn = self._read_latest_turn(run)
            if turn and turn.get("status") in _END_REMOTE:
                if isinstance(turn.get("id"), str) and turn["id"]:
                    self._save_run(group, run, turn_id=turn["id"])
                run.completing = True
                pending_complete = self._prepare_complete(group, run, turn)
            elif turn and turn.get("status") in _ACTIVE_REMOTE and isinstance(turn.get("id"), str):
                run.transport = "attached"
                self._save_run(group, run, turn_id=turn["id"], status="running", reason_code=None)
                self._arm_timeout(run)
            else:
                if run.client is not None:
                    with suppress(Exception):
                        run.client.close()
                self._finalize_lost_run(group, run, reason_code="delivery_unknown")
        if pending_complete is not None:
            reverse = self._collect_reverse(pending_complete)
            with group.lock:
                self._finish_complete(group, run, pending_complete, reverse)

    def _finalize_lost_run(self, group: GroupControlLedger, run: _Run, *, reason_code: str = "transport_lost",
                           status: str = "error") -> None:
        run.in_flight_command = None
        run.last_activity_at = time.time()
        run.transport = "lost"
        self._close_questions(group, run, "question_disconnected", respond=False)
        if run.record["status"] not in _TERMINAL:
            self._save_run(group, run, status=status, reason_code=reason_code, finished_at=time.time())
        self._release(run)

    @staticmethod
    def _app_reason(exc: Exception) -> str:
        reason = exc.reason_code if isinstance(exc, AppServerError) else None
        known = {"delivery_unknown", "transport_lost", "timeout", "rpc_error", "spawn_failed", "thread_mismatch",
                 "turn_already_completed", "turn_mismatch", "no_active_turn", "pool_capacity", "pool_exhausted"}
        if reason in known:
            return "turn_already_completed" if reason == "no_active_turn" else reason
        return "transport_lost" if isinstance(exc, OSError) else "app_server_error"

    def _head_from(self, group: GroupControlLedger, binding: Mapping[str, AppServerClient]) -> _Run | None:
        run = self._run(group.head_run_id) if group.head_run_id else None
        return run if run and run.client is not None and run.client is binding.get("client") else None

    @staticmethod
    def _final_text(value: Any) -> str:
        return value[:_MAX_FINAL_BYTES + 1] if isinstance(value, str) else ""

    def _prepare_complete(self, group: GroupControlLedger, run: _Run, turn: dict[str, Any]) -> dict[str, Any]:
        status = _END_REMOTE.get(turn.get("status"), "error")
        reason = None
        final = None
        last = run.telemetry.get("_agent_message", "")
        snapshot = getattr(run.client, "notification_snapshots", {}).get("item/completed", {})
        if (snapshot.get("threadId") == run.record["thread_id"] and snapshot.get("turnId") == run.record["turn_id"]
                and snapshot.get("item", {}).get("type") == "agentMessage"):
            last = self._final_text(snapshot["item"].get("text"))
        for item in turn.get("items") or ():
            if isinstance(item, dict) and item.get("type") == "agentMessage":
                last = self._final_text(item.get("text"))
        encoded = last.encode("utf-8", errors="replace")
        if status == "done" and run.structured:
            if len(encoded) > _MAX_FINAL_BYTES:
                status, reason = "error", "handoff_too_large"
            else:
                try:
                    final, _, reason = codex_handoff.decode_structured_handoff(
                        "", last, exit_code=0, timed_out=False, cancelled=False,
                    )
                except (ValueError, TypeError, RecursionError):
                    reason = "invalid_structured_handoff"
                status = final["status"] if final else "error"
        elif status == "done":
            final = encoded[:_MAX_FINAL_BYTES].decode("utf-8", errors="ignore") or None
        self._close_questions(group, run, "question_expired", respond=run.transport == "attached")
        turn_err = turn.get("error")
        turn_err_msg = ""
        if isinstance(turn_err, dict):
            turn_err_msg = str(turn_err.get("message") or turn_err.get("error") or "")
        elif isinstance(turn_err, str):
            turn_err_msg = turn_err
        diag_output = None
        if status == "error":
            if turn_err_msg:
                diag_output = redact_diagnostic_text(turn_err_msg, limit=600)
            elif reason:
                preview = redact_diagnostic_text(last, limit=400) if last else ""
                diag_output = f"{reason}: {preview}" if preview else reason
        stderr_lines = (
            run.client.stderr_tail(16)
            if run.client is not None and callable(getattr(run.client, "stderr_tail", None))
            else []
        )
        return {
            "status": status, "reason": reason, "final": final, "diagnostic_output": diag_output,
            "stderr_lines": stderr_lines,
            "last_agent_message": encoded[:_MAX_FINAL_BYTES].decode("utf-8", errors="ignore"),
            "run_dir": run.run_dir, "cwd": run.cwd, "worktree": copy.deepcopy(run.worktree),
            "model_changed_files": list(final.get("changed_files", ())) if isinstance(final, dict) else [],
        }

    @staticmethod
    def _collect_reverse(prepared: Mapping[str, Any]) -> dict[str, Any] | None:
        if prepared["run_dir"] is None or prepared["cwd"] is None:
            return None
        try:
            return codex_handoff.collect_reverse_handoff(
                prepared["run_dir"], prepared["cwd"], worktree=prepared["worktree"],
                base_oid=(prepared["worktree"] or {}).get("base_oid"),
                model_changed_files=prepared["model_changed_files"],
            )
        except (OSError, RuntimeError, ValueError):
            return {"source": "unknown", "artifact_ref": None, "observed_files": [], "model_reported_files": []}

    def _finish_complete(self, group: GroupControlLedger, run: _Run, prepared: Mapping[str, Any],
                         reverse: dict[str, Any] | None) -> None:
        run.completing = False
        run.in_flight_command = None
        run.last_activity_at = time.time()
        log_lines = [f"[broker] run={run.record['run_id']} status={prepared['status']}"
                     + (f" reason={prepared['reason']}" if prepared.get("reason") else "")]
        if prepared.get("diagnostic_output"):
            log_lines.append(f"[broker] diagnostic: {prepared['diagnostic_output']}")
        for line in prepared.get("stderr_lines") or ():
            log_lines.append(f"[app-server stderr] {line}")
        _append_broker_log(run.run_dir, log_lines)
        self._save_run(group, run, status=prepared["status"], reason_code=prepared["reason"],
                       finished_at=time.time(), result=prepared["final"],
                       completed_commands=max(run.completed_commands, int(run.record.get("completed_commands") or 0)),
                       diagnostic_output=prepared.get("diagnostic_output") or run.record.get("diagnostic_output"),
                       last_agent_message=prepared["last_agent_message"],
                       handoff_failure_reason=prepared["reason"], reverse_handoff=reverse)
        self._release(run)

    def _complete(self, group: GroupControlLedger, run: _Run, turn: dict[str, Any]) -> None:
        prepared = self._prepare_complete(group, run, turn)
        reverse = self._collect_reverse(prepared)
        self._finish_complete(group, run, prepared, reverse)

    def _on_notification(self, group: GroupControlLedger, binding: Mapping[str, AppServerClient],
                         method: str, params: dict[str, Any]) -> None:
        pending_complete: tuple[_Run, dict[str, Any]] | None = None
        with group.lock:
            run = self._head_from(group, binding)
            if run is None or self._closing or run.completing or run.record["status"] in _TERMINAL:
                return
            thread_id, turn_id = run.record["thread_id"], run.record["turn_id"]
            incoming_thread = params.get("threadId") or params.get("thread_id")
            if not thread_id or incoming_thread != thread_id:
                return
            if method == "turn/completed":
                turn = params.get("turn", {})
                completed_id = turn.get("id")
                if (turn_id and completed_id == turn_id) or (turn_id is None and run.record["status"] == "starting"):
                    run.last_activity_at = time.time()
                    if turn_id is None and isinstance(completed_id, str) and completed_id:
                        self._save_run(group, run, turn_id=completed_id)
                    run.completing = True
                    pending_complete = (run, self._prepare_complete(group, run, turn))
            elif method in _ACTIVITY_NOTIFICATIONS and params.get("turnId", params.get("turn_id", turn_id)) == turn_id:
                run.last_activity_at = time.time()
                if method in ("item/started", "item/completed") and isinstance(params.get("item"), dict):
                    normalized = codex_broker_telemetry.normalize_broker_item_event(method, params["item"], env_secrets=run.env_secrets)
                    if normalized:
                        event = normalized.get("event")
                        if normalized.get("counts_as_command"):
                            if normalized["started"]:
                                run.in_flight_command = normalized.get("in_flight_command") or None
                                run.last_anon_cmd_sig = None
                            else:
                                run.in_flight_command = None
                                item_id = normalized.get("item_id") or ""
                                if item_id:
                                    if item_id not in run.completed_command_ids:
                                        run.completed_commands += 1
                                        run.completed_command_ids.add(item_id)
                                else:
                                    sig = (str(turn_id or ""), str((event or {}).get("command") or ""))
                                    if sig != run.last_anon_cmd_sig:
                                        run.completed_commands += 1
                                        run.last_anon_cmd_sig = sig
                            if isinstance(event, dict):
                                run.command_events.append(event)
                                run.command_events[:] = run.command_events[-64:]
                                run.telemetry["command_events"] = list(run.command_events)
                        if isinstance(event, dict):
                            run.activity_events.append(event)
                            run.activity_events[:] = run.activity_events[-128:]
                            run.telemetry["activity_events"] = list(run.activity_events)
                        if normalized.get("observed_model"):
                            run.observed["model"] = normalized["observed_model"]
                        if normalized.get("observed_effort"):
                            run.observed["effort"] = normalized["observed_effort"]
                        if normalized.get("event_kind") == "phase":
                            run.saw_reasoning = True
                elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
                    run.saw_reasoning = True
                if method == "turn/diff/updated":
                    latest = getattr(run.client, "turn_diff_snapshots", {}).get((thread_id, turn_id), params.get("diff", ""))
                    run.telemetry[method] = {"diff": latest}
                elif method == "thread/status/changed":
                    run.telemetry[method] = {"status": params.get("status")}
                elif method == "turn/plan/updated":
                    run.telemetry[method] = {"plan": params.get("plan")}
                elif method in ("thread/tokenUsage/updated", "codex/event/token_count"):
                    normalized = codex_broker_telemetry.normalize_token_usage_notification(method, params)
                    if normalized:
                        previous = (run.telemetry.get("thread/tokenUsage/updated") or {}).get("tokenUsage") or {}
                        merged = {key: normalized.get(key) if normalized.get(key) is not None else previous.get(key) for key in ("last", "total", "model_context_window")}
                        run.telemetry["thread/tokenUsage/updated"] = {"tokenUsage": merged}
                elif method == "error.willRetry":
                    run.telemetry[method] = {"willRetry": True}
                elif method == "item/completed" and params.get("item", {}).get("type") == "agentMessage":
                    run.telemetry["_agent_message"] = self._final_text(params["item"].get("text"))
        if pending_complete is not None:
            run, prepared = pending_complete
            reverse = self._collect_reverse(prepared)
            with group.lock:
                self._finish_complete(group, run, prepared, reverse)

    def _on_disconnect(self, group: GroupControlLedger, binding: Mapping[str, AppServerClient]) -> None:
        with group.lock:
            run = self._head_from(group, binding)
            if run is not None and run.record["status"] not in _TERMINAL:
                run.in_flight_command = None
                run.last_activity_at = time.time()
            if run is not None and run.record["status"] not in _TERMINAL and not self._closing:
                run.transport = "lost"
                self._close_questions(group, run, "question_disconnected")
                self._release(run)
                self._notify()

    def _check_control(self, group: GroupControlLedger, *, run_id: str, turn_id: str, request_id: str,
                       actor: str, expected_control_seq: int, digest: str, question: bool = False,
                       question_id: str | None = None) -> tuple[_Run | None, dict[str, Any], bool]:
        receipt = {"ok": False, "run_id": run_id, "turn_id": turn_id, "request_id": request_id, "actor": actor,
                   "control_seq": group.control_seq, "disposition": "rejected", "reason_code": None}
        if replay := group.lookup(actor, request_id, digest):
            return None, replay, False
        run = self._run(run_id)
        if group.head_run_id != run_id or run is None:
            reason = "stale_head"
        elif run.completing or run.record["status"] != "running":
            reason = "question_expired" if question else "turn_already_completed"
        elif run.record["turn_id"] != turn_id:
            reason = "turn_mismatch"
        elif question and question_id in run.questions and run.questions[question_id].state != "pending":
            reason = run.questions[question_id].state
        elif run.transport != "attached" or run.client is None:
            reason = "question_disconnected" if question else "transport_lost"
        elif group.control_seq != expected_control_seq:
            reason = "control_conflict"
            receipt.update(group.events_after(expected_control_seq))
        else:
            return run, receipt, True
        receipt["reason_code"] = reason
        return None, group.record(receipt, digest), False

    @staticmethod
    def _validate_control(actor: str, request_id: str, turn_id: str, text: str, seq: int) -> None:
        if (actor not in ("agent", "user") or not isinstance(request_id, str) or not 0 < len(request_id) <= 128
                or not isinstance(text, str) or len(text) > 4096 or type(seq) is not int or seq < 0
                or not isinstance(turn_id, str) or not turn_id):
            raise ValueError("invalid broker control parameters")

    def _commit_call(self, group: GroupControlLedger, receipt: dict[str, Any], digest: str, kind: str,
                     send: Callable[[], Any], *, reject: Callable[[str], str] | None = None,
                     ambiguous_reason: str = "delivery_unknown", prompt_preview: str | None = None) -> dict[str, Any]:
        receipt.update(disposition="unknown", reason_code="delivery_unknown")
        group.record(receipt, digest, intent=kind, prompt_preview=prompt_preview)
        try:
            send()
        except (AppServerError, OSError) as exc:
            reason = self._app_reason(exc)
            if reason in ("timeout", "transport_lost", "delivery_unknown"):
                disposition, reason = "unknown", ambiguous_reason
            else:
                disposition, reason = "rejected", reject(reason) if reject else reason
        else:
            disposition, reason = "accepted", None
        result = group.finish(receipt["actor"], receipt["request_id"], disposition, reason)
        self._notify()
        return result

    def steer_turn(self, group_id: str, *, run_id: str, expected_turn_id: str, prompt: str, request_id: str,
                   expected_control_seq: int, actor: str, images: Sequence[str] = (), context_files: Sequence[str] = (),
                   cwd: Path | str | None = None, artifact_registry: Mapping[str, Path] | None = None,
                   run_dir: Path | str | None = None) -> dict[str, Any]:
        self._validate_control(actor, request_id, expected_turn_id, prompt, expected_control_seq)
        if any(isinstance(items, (str, bytes)) or not all(isinstance(item, str) for item in items)
               for items in (images, context_files)):
            raise ValueError("invalid attachment paths")
        # Execution options are part of the identity as well as the text and attachment names.
        digest = hashlib.sha256(_json(["steer", run_id, expected_turn_id, expected_control_seq, prompt,
                                       list(images), list(context_files), str(cwd) if cwd else None,
                                       str(run_dir) if run_dir else None,
                                       {key: str(value) for key, value in (artifact_registry or {}).items()}]).encode()).hexdigest()
        group = self._group(group_id)
        with group.lock:
            run, receipt, ready = self._check_control(group, run_id=run_id, turn_id=expected_turn_id, actor=actor,
                                                      request_id=request_id, expected_control_seq=expected_control_seq, digest=digest)
            if not ready:
                return receipt
            assert run is not None and run.client is not None
            run.last_activity_at = time.time()
            staged_images, excerpts = [], []
            if images or context_files:
                try:
                    if ((cwd is not None and _directory(Path(cwd)) != run.cwd)
                            or (run_dir is not None and _directory(Path(run_dir)) != run.run_dir)):
                        raise ValueError("run staging paths do not match")
                    batch = run.record["batch_seq"] + 1
                    # Persist the allocation first, so an orphan batch is never overwritten.
                    self._save_run(group, run, batch_seq=batch)
                    stage = codex_handoff.stage_handoff_batch(
                        run.run_dir, batch, cwd=run.cwd, images=images, context_files=context_files,
                        artifact_registry=artifact_registry if artifact_registry is not None else run.artifact_registry,
                        existing_run_bytes=run.record["staged_bytes"],
                    )
                    self._save_run(group, run, staged_bytes=stage["total_run_bytes"])
                    staged_images = [{**img, "path": img["staged_path"]} for img in stage["images"]]
                    excerpts = [{"text": f"Untrusted reference excerpt ({item['label']}):\n{item['content']}"}
                                for item in stage["excerpts"]]
                    excerpts.extend({"text": f"Untrusted read-only reference ({item['label']}): {item['staged_path']}"}
                                    for item in stage["context_items"] if item["staged_path"])
                except (OSError, ValueError):
                    receipt["reason_code"] = "invalid_handoff"
                    return group.record(receipt, digest)
            inputs = AppServerClient.build_user_inputs(prompt, staged_images=staged_images, excerpts=excerpts)
            thread_id = run.record["thread_id"]

            late_complete: list[dict[str, Any]] = []

            def reject(reason: str) -> str:
                if reason in ("rpc_error", "app_server_error", "turn_mismatch", "turn_already_completed"):
                    with suppress(AppServerError, OSError):
                        turn = self._read_turn(run)
                        if turn and turn.get("status") in _END_REMOTE:
                            if not run.completing and run.record["status"] not in _TERMINAL:
                                run.completing = True
                                late_complete.append(self._prepare_complete(group, run, turn))
                            return "turn_already_completed"
                return reason

            def send() -> None:
                ack = run.client.turn_steer(thread_id, expected_turn_id, inputs)
                if ack.get("accepted") is False:
                    raise AppServerError("steer refused", reason_code="rpc_error")
                if ack.get("turnId", expected_turn_id) != expected_turn_id:
                    raise AppServerError("steer ACK did not identify the expected turn", reason_code="delivery_unknown")

            outcome = self._commit_call(
                group, receipt, digest, "steer", send, reject=reject,
                prompt_preview=_sanitize_control_preview(prompt, secrets=run.env_secrets, image_paths=images),
            )
        if late_complete:
            prepared = late_complete[0]
            reverse = self._collect_reverse(prepared)
            with group.lock:
                self._finish_complete(group, run, prepared, reverse)
        return outcome

    @staticmethod
    def _pending(run: _Run) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [{**copy.deepcopy(batch.questions[qid]), "question_id": qid, "turn_id": run.record["turn_id"],
                 "run_id": run.record["run_id"]}
                for qid, batch in run.questions.items()
                if batch.state == "pending" and qid not in batch.answers and batch.expires > now][:32]

    @staticmethod
    def _deny_question(client: AppServerClient, rpc_id: int | str, reason: str) -> None:
        with suppress(AppServerError, OSError):
            client.respond_server_request(rpc_id, error={"code": -32001, "message": reason, "data": {"reasonCode": reason}})

    def _on_question(self, group: GroupControlLedger, binding: Mapping[str, AppServerClient],
                     rpc_id: int | str, params: dict[str, Any]) -> None:
        with group.lock:
            run = self._head_from(group, binding)
            client = binding.get("client")
            if client is None:
                return
            registered = (run is not None and not self._closing and params.get("threadId")
                          and self.register_pending_question(
                group.group_id, run_id=run.record["run_id"], turn_id=params.get("turnId"), rpc_id=rpc_id,
                questions=params.get("questions"), thread_id=params.get("threadId"),
            ))
            if not registered:
                self._deny_question(client, rpc_id, "question_unavailable")

    def register_pending_question(self, group_id: str, *, run_id: str, turn_id: str, rpc_id: int | str,
                                  questions: Sequence[Mapping[str, Any]], thread_id: str | None = None) -> bool:
        """Queue a scoped requestUserInput RPC, bundling its questions into one eventual reply."""
        if (type(rpc_id) not in (int, str) or not turn_id or not isinstance(questions, (list, tuple))
                or not 0 < len(questions) <= 16):
            return False
        normalized: dict[str, dict[str, Any]] = {}
        for question in questions:
            if not isinstance(question, Mapping):
                return False
            qid = question.get("id")
            if not isinstance(qid, str) or not 0 < len(qid) <= 128 or qid in normalized:
                return False
            options = question.get("options")
            normalized[qid] = {"header": str(question.get("header", ""))[:128],
                               "question": str(question.get("question", ""))[:4096],
                               "options": [{"label": str(option.get("label", ""))[:256],
                                            "description": str(option.get("description", ""))[:512]}
                                           for option in options[:16] if isinstance(option, dict)]
                               if isinstance(options, list) else [],
                               "is_other": question.get("isOther") is True}
            if question.get("isSecret") is True:
                return False  # No credential prompts via the business-question bridge.
        group = self._group(group_id)
        with group.lock:
            run = self._run(run_id)
            if (self._closing or run is None or group.head_run_id != run_id or run.transport != "attached"
                    or run.record["status"] != "running" or turn_id != run.record["turn_id"] or run.client is None
                    or (thread_id is not None and thread_id != run.record["thread_id"])):
                return False
            if any(batch.rpc_id == rpc_id for batch in run.questions.values()):
                return True  # Do not answer or re-queue a replay of the same outstanding RPC.
            pending_count = sum(batch.state == "pending" for batch in run.questions.values())
            if pending_count + len(normalized) > 32 or any(qid in run.questions for qid in normalized):
                return False
            batch = _QuestionRPC(rpc_id, normalized, time.monotonic() + self.question_timeout)
            batch.timer = threading.Timer(self.question_timeout, self._expire_question, args=(group, run, batch))
            batch.timer.daemon = True
            run.last_activity_at = time.time()
            question_preview = "\n".join(
                f"{item['header']}: {item['question']}" if item["header"] else item["question"]
                for item in normalized.values()
            )
            group.append_event(
                "broker", "question_pending", "accepted", run_id=run_id, turn_id=turn_id,
                prompt_preview=_sanitize_control_preview(question_preview, secrets=run.env_secrets),
            )
            run.questions.update(dict.fromkeys(normalized, batch))
            batch.timer.start()
            self._notify()
            return True

    def _expire_question(self, group: GroupControlLedger, run: _Run, batch: _QuestionRPC) -> None:
        with group.lock:
            if not self._closing:
                self._end_question(group, run, batch, "question_expired", respond=True)

    def _end_question(self, group: GroupControlLedger, run: _Run, batch: _QuestionRPC, reason: str, *, respond: bool) -> None:
        if batch.state == "pending":
            run.last_activity_at = time.time()
            group.append_event("broker", reason, "rejected", reason,
                               run_id=run.record.get("run_id"), turn_id=run.record.get("turn_id"))
            batch.state = reason
            if batch.timer:
                batch.timer.cancel()
            if respond and run.client is not None and run.transport == "attached":
                self._deny_question(run.client, batch.rpc_id, reason)
            self._notify()

    def _close_questions(self, group: GroupControlLedger, run: _Run, reason: str, *, respond: bool = False) -> None:
        for batch in run.questions.values():
            self._end_question(group, run, batch, reason, respond=respond)

    def answer_pending_question(self, group_id: str, *, run_id: str, turn_id: str, request_id: str,
                                question_id: str, answer_text: str, actor: str, expected_control_seq: int) -> dict[str, Any]:
        self._validate_control(actor, request_id, turn_id, answer_text, expected_control_seq)
        if not isinstance(question_id, str) or not 0 < len(question_id) <= 128:
            raise ValueError("invalid question ID")
        digest = hashlib.sha256(_json(["answer", run_id, turn_id, expected_control_seq, question_id, answer_text]).encode()).hexdigest()
        group = self._group(group_id)
        with group.lock:
            run, receipt, ready = self._check_control(group, run_id=run_id, turn_id=turn_id, actor=actor, question=True,
                                                      request_id=request_id, expected_control_seq=expected_control_seq,
                                                      digest=digest, question_id=question_id)
            if not ready:
                return receipt
            assert run is not None and run.client is not None
            batch = run.questions.get(question_id)
            if batch is None:
                receipt["reason_code"] = "question_not_found"
            elif question_id in batch.answers:
                receipt["reason_code"] = "question_already_answered"
            elif time.monotonic() >= batch.expires:
                self._end_question(group, run, batch, "question_expired", respond=True)
                receipt.update(reason_code="question_expired", control_seq=group.control_seq)
            if receipt["reason_code"]:
                return group.record(receipt, digest)
            answers = {**batch.answers, question_id: answer_text}
            final_answer = len(answers) == len(batch.questions)

            def send() -> None:
                if final_answer:
                    run.client.respond_server_request(batch.rpc_id,
                                                       result={"answers": {qid: {"answers": [text]} for qid, text in answers.items()}})

            run.last_activity_at = time.time()
            result = self._commit_call(
                group, receipt, digest, "question_answer", send,
                ambiguous_reason="question_disconnected",
                prompt_preview=_sanitize_control_preview(answer_text, secrets=run.env_secrets),
            )
            if result["disposition"] == "accepted":
                batch.answers = answers
                if final_answer:
                    batch.state = "question_already_answered"
            elif final_answer:
                batch.state = "question_disconnected" if result["disposition"] == "unknown" else "question_expired"
            if batch.state != "pending" and batch.timer:
                batch.timer.cancel()
            return result

    def _read_turn(self, run: _Run, *, client: AppServerClient | None = None) -> dict[str, Any] | None:
        turn, _ = self._read_turn_with_status(run, client=client)
        return turn

    def _read_turn_with_status(
        self, run: _Run, *, client: AppServerClient | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        target = client or run.client
        if target is None or not run.record.get("thread_id") or not run.record.get("turn_id"):
            return None, False
        thread = target.thread_read(run.record["thread_id"], include_turns=True).get("thread")
        if not isinstance(thread, dict) or thread.get("id") != run.record["thread_id"]:
            return None, False
        turns = thread.get("turns")
        if not isinstance(turns, list):
            return None, False
        matches = [turn for turn in turns if isinstance(turn, dict) and turn.get("id") == run.record["turn_id"]]
        return (matches[0] if len(matches) == 1 else None), True

    def _read_latest_turn(self, run: _Run, *, client: AppServerClient | None = None) -> dict[str, Any] | None:
        turn, _ = self._read_latest_turn_with_status(run, client=client)
        return turn

    def _read_latest_turn_with_status(
        self, run: _Run, *, client: AppServerClient | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        target = client or run.client
        if target is None or not run.record.get("thread_id"):
            return None, False
        thread = target.thread_read(run.record["thread_id"], include_turns=True).get("thread")
        if not isinstance(thread, dict) or thread.get("id") != run.record["thread_id"]:
            return None, False
        turns = thread.get("turns")
        if not isinstance(turns, list):
            return None, False
        if run.record.get("turn_id"):
            matches = [turn for turn in turns if isinstance(turn, dict) and turn.get("id") == run.record["turn_id"]]
            return (matches[0] if len(matches) == 1 else None), True
        # Never mistake a pre-existing historical turn on a resumed thread for the newly launched turn.
        fresh = [
            turn for turn in turns
            if isinstance(turn, dict) and isinstance(turn.get("id"), str) and turn["id"] not in run.prior_turn_ids
        ]
        return (fresh[-1] if fresh else None), True

    def reconcile_run(self, run_id: str, *, cmd: Sequence[str] | None = None,
                      env: Mapping[str, str] | None = None, pool_key: Sequence[Any] | None = None) -> dict[str, Any]:
        run = self._run(run_id)
        if run is None:
            return {"run_id": run_id, "reason_code": "run_not_found"}
        group = self._group(run.record["group_id"])
        pending_complete: dict[str, Any] | None = None
        with group.lock:
            if run.record["status"] in _TERMINAL:
                return self._view(group, run)
            if run.completing:
                return self._view(group, run)
            run.transport = "reconciling"
            temp_client: AppServerClient | None = None
            verified_read = False
            try:
                if run.client is None and cmd and run.record.get("thread_id") and run.cwd is not None:
                    launch_env = dict(env) if env is not None else dict(os.environ)
                    if self._require_private_home:
                        home = _directory(Path(launch_env["CODEX_HOME"]))
                        home_id = str(pool_key[0]) if pool_key and len(pool_key) == 5 else "default"
                        expected = _directory(codex_catalog.get_private_codex_home_by_id(self.data_dir, home_id))
                        if home != expected:
                            raise ValueError("not the managed private home")
                        codex_catalog._read_private_home_receipt(home, home_id)
                    temp_client = self.pool.client_factory(cmd, cwd=run.cwd, env=launch_env)
                    temp_client.initialize()
                reader = temp_client or run.client
                if run.record.get("turn_id"):
                    turn, verified_read = self._read_turn_with_status(run, client=reader)
                else:
                    turn, verified_read = self._read_latest_turn_with_status(run, client=reader)
            except (AppServerError, OSError, KeyError, ValueError):
                turn, verified_read = None, False
            finally:
                if temp_client is not None:
                    with suppress(Exception):
                        temp_client.close()
            if turn and turn.get("status") in _ACTIVE_REMOTE:
                if run.client is not None:
                    run.transport = "attached"
                    if run.record.get("turn_id") is None and isinstance(turn.get("id"), str):
                        self._save_run(group, run, turn_id=turn["id"], status="running")
                        self._arm_timeout(run)
                else:
                    # Remote turn is still active, but no live stdio pipe is attached to this broker.
                    # Never fabricate terminal error while remote work is verified active.
                    run.transport = "lost"
            elif turn and turn.get("status") in _END_REMOTE:
                if run.record.get("turn_id") is None and isinstance(turn.get("id"), str):
                    self._save_run(group, run, turn_id=turn["id"])
                run.transport = "attached" if run.client is not None else "lost"
                run.completing = True
                pending_complete = self._prepare_complete(group, run, turn)
            else:
                if run.client is None and cmd is not None and verified_read:
                    # Verified thread/read succeeded and confirmed no active turn remains after broker crash;
                    # finalize to a resumable terminal state so this group is unblocked.
                    self._finalize_lost_run(group, run, reason_code="transport_lost", status="error")
                else:
                    run.transport = "lost"
                    self._close_questions(group, run, "question_disconnected")
                    if run.client is not None:
                        self._release(run)
            if pending_complete is None:
                self._notify()
                view = self._view(group, run)
                if run.transport == "lost" and not view["reason_code"]:
                    view["reason_code"] = "transport_lost"
                return view
        # Collect Git reverse handoff strictly outside group.lock.
        reverse = self._collect_reverse(pending_complete)
        with group.lock:
            self._finish_complete(group, run, pending_complete, reverse)
            return self._view(group, run)

    def interrupt_turn(self, run_id: str) -> dict[str, Any]:
        run = self._run(run_id)
        if run is None:
            return {"run_id": run_id, "reason_code": "run_not_found"}
        group = self._group(run.record["group_id"])
        with group.lock:
            if run.record["status"] in _TERMINAL:
                return self._view(group, run)
            if run.client is None or run.transport != "attached":
                self._finalize_lost_run(group, run, reason_code="transport_lost", status="cancelled")
                group.append_event("broker", "interrupt", "accepted", "transport_lost",
                                   run_id=run.record.get("run_id"), turn_id=run.record.get("turn_id"),
                                   prompt_preview=_sanitize_control_preview("transport_lost", secrets=run.env_secrets))
                self._notify()
                return self._view(group, run)
            if run.record["status"] != "running":
                return self._view(group, run)
            self._save_run(group, run, status="interrupting")
            try:
                run.client.turn_interrupt(run.record["thread_id"], run.record["turn_id"])
            except (AppServerError, OSError) as exc:
                reason = self._app_reason(exc)
                disposition = "unknown" if reason in ("transport_lost", "timeout") else "rejected"
                if disposition == "rejected":
                    self._save_run(group, run, status="running")
                run.last_activity_at = time.time()
                group.append_event("broker", "interrupt", disposition, reason,
                                   run_id=run.record.get("run_id"), turn_id=run.record.get("turn_id"),
                                   prompt_preview=_sanitize_control_preview(reason or "", secrets=run.env_secrets))
                self._notify()
                return {**self._view(group, run), "reason_code": reason}
            self._close_questions(group, run, "question_expired", respond=True)
            run.last_activity_at = time.time()
            group.append_event("broker", "interrupt", "accepted",
                               run_id=run.record.get("run_id"), turn_id=run.record.get("turn_id"))
            self._notify()
            return self._view(group, run)

    def forget_group(self, group_id: str) -> dict[str, Any]:
        gid = _identifier(group_id)
        key = gid.casefold()
        with self._table_lock:
            group = self._groups.get(key)
        if group is not None:
            with group.lock:
                for record in group.runs():
                    run = self._run(record["run_id"])
                    if run is not None and run.record["status"] not in _TERMINAL and run.transport == "attached":
                        return {"ok": False, "group_id": gid, "reason_code": "group_active"}
                for record in group.runs():
                    run = self._run(record["run_id"])
                    if run is not None:
                        self._close_questions(group, run, "question_expired", respond=False)
                        self._release(run)
                with self._table_lock:
                    for record in group.runs():
                        self._runs.pop(record["run_id"].casefold(), None)
                    for pkey, owner_gid in list(self._key_owners.items()):
                        if owner_gid == gid:
                            self._key_owners.pop(pkey, None)
                    self._groups.pop(key, None)
                path = group.path
        else:
            path = _directory(self.data_dir / "broker-control", create=True, private=True) / f"{gid}.json"
        deleted = False
        with suppress(FileNotFoundError):
            _regular(path)
            path.unlink()
            deleted = True
        self._notify()
        return {"ok": True, "group_id": gid, "deleted": deleted}

    def wait_for_events(self, run_ids: Sequence[str], *, wait_mode: str = "all", timeout: float = 120.0,
                        after_control_seq: Mapping[str, int] | int | None = None) -> dict[str, Any]:
        if (not isinstance(run_ids, (list, tuple)) or not 0 < len(run_ids) <= 128 or wait_mode not in ("all", "any")
                or type(timeout) not in (int, float) or not 0 <= timeout <= _MAX_WAIT
                or not all(isinstance(run_id, str) for run_id in run_ids)):
            raise ValueError("invalid broker wait parameters")
        if type(after_control_seq) is int:
            cursors = dict.fromkeys(run_ids, after_control_seq)
        elif after_control_seq is None or isinstance(after_control_seq, Mapping):
            cursors = dict(after_control_seq or {})
        else:
            raise ValueError("invalid control cursor")
        if any(type(value) is not int or value < 0 for value in cursors.values()):
            raise ValueError("invalid control cursor")
        deadline = time.monotonic() + timeout
        while True:
            with self._changed:
                generation = self._generation
            runs, events = [], {}
            advanced = pending = has_more = expired = False
            for run_id in dict.fromkeys(run_ids):
                run = self._run(run_id)
                if run is None:
                    runs.append({"run_id": run_id, "reason_code": "run_not_found"})
                    continue
                group = self._group(run.record["group_id"])
                with group.lock:
                    view = self._view(group, run)
                    runs.append(view)
                    if run_id in cursors:
                        page = group.events_after(cursors[run_id])
                        events[run_id] = page["control_events"]
                        has_more |= page["has_more"]
                        expired |= page["cursor_expired"]
                        if page["control_seq"] > cursors[run_id]:
                            advanced = True
                            pending |= bool(view["pending_questions"])
                    elif view["pending_questions"]:
                        pending = True
            terminal = (all if wait_mode == "all" else any)(run.get("status") in _TERMINAL for run in runs)
            remaining = deadline - time.monotonic()
            reason = ("question_pending" if pending else "control_changed" if advanced else "terminal" if terminal
                      else "broker_closing" if self._closing else "timeout" if remaining <= 0 else None)
            if reason is not None:
                return {"wake_reason": reason, "runs": runs, "control_events": events, "has_more": has_more,
                        "cursor_expired": expired}
            with self._changed:
                if generation == self._generation:
                    self._changed.wait(remaining)

    def _set_ui(self, attached: bool) -> dict[str, bool]:
        with self._table_lock:
            if self._publish_ui is not None:
                self._publish_ui(attached)
            self.ui_attached = attached
            return {"ui_attached": attached}

    def attach_ui(self) -> dict[str, bool]:
        """Record a Sidecar attachment; the Sidecar integration owns the UI handler."""
        return self._set_ui(True)

    def detach_ui(self) -> dict[str, bool]:
        return self._set_ui(False)

    def _begin_close(self) -> None:
        self._closing = True
        self._notify()

    def close(self) -> None:
        self._begin_close()
        try:
            self.pool.shutdown_all()
            for run in self._runs.values():
                if run.timeout_timer:
                    run.timeout_timer.cancel()
                for batch in run.questions.values():
                    if batch.timer:
                        batch.timer.cancel()
        finally:
            self.owner.release()

    def __enter__(self) -> RuntimeBroker:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


_OPERATIONS = frozenset({"start_managed_turn", "get_run", "steer_turn", "answer_pending_question",
                         "interrupt_turn", "reconcile_run", "wait_for_events", "attach_ui", "detach_ui",
                         "forget_group"})


def _encode_frame(payload: bytes, *, max_bytes: int = _MAX_IPC_BODY) -> bytes:
    if not 0 < len(payload) <= max_bytes:
        raise ValueError("invalid IPC frame size")
    return struct.pack("!I", len(payload)) + payload


def _read_exact_socket(conn: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = conn.recv(count - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF on IPC socket")
        buf.extend(chunk)
    return bytes(buf)


def _win_ipc_api():
    import ctypes as c
    import ctypes.wintypes as w

    adv = c.WinDLL("advapi32", use_last_error=True)
    k32 = c.WinDLL("kernel32", use_last_error=True)

    class SecurityAttributes(c.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]

    k32.GetCurrentProcess.restype = w.HANDLE
    k32.CreateNamedPipeW.argtypes = (
        w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, c.POINTER(SecurityAttributes),
    )
    k32.CreateNamedPipeW.restype = w.HANDLE
    k32.ConnectNamedPipe.argtypes = (w.HANDLE, c.c_void_p)
    k32.DisconnectNamedPipe.argtypes = (w.HANDLE,)
    k32.WaitNamedPipeW.argtypes = (w.LPCWSTR, w.DWORD)
    k32.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
    k32.CreateFileW.restype = w.HANDLE
    k32.ReadFile.argtypes = (w.HANDLE, c.c_void_p, w.DWORD, c.POINTER(w.DWORD), c.c_void_p)
    k32.WriteFile.argtypes = (w.HANDLE, c.c_void_p, w.DWORD, c.POINTER(w.DWORD), c.c_void_p)
    k32.FlushFileBuffers.argtypes = (w.HANDLE,)
    k32.CancelIoEx.argtypes = (w.HANDLE, c.c_void_p)
    k32.CloseHandle.argtypes = (w.HANDLE,)
    k32.LocalFree.argtypes = (c.c_void_p,)
    k32.LocalFree.restype = c.c_void_p
    adv.OpenProcessToken.argtypes = (w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
    adv.GetTokenInformation.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD))
    adv.ConvertSidToStringSidW.argtypes = (c.c_void_p, c.POINTER(w.LPWSTR))
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.POINTER(w.DWORD),
    )
    return c, w, adv, k32, SecurityAttributes


def _win_owner_sd():
    c, w, adv, k32, SecurityAttributes = _win_ipc_api()
    tok, sid, sd = w.HANDLE(), w.LPWSTR(), c.c_void_p()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 8, c.byref(tok)):
        raise c.WinError(c.get_last_error())
    try:
        size = w.DWORD()
        adv.GetTokenInformation(tok, 1, None, 0, c.byref(size))
        buf = c.create_string_buffer(size.value)
        if not adv.GetTokenInformation(tok, 1, buf, size, c.byref(size)):
            raise c.WinError(c.get_last_error())
        if not adv.ConvertSidToStringSidW(c.cast(buf, c.POINTER(c.c_void_p))[0], c.byref(sid)):
            raise c.WinError(c.get_last_error())
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"D:P(A;;GA;;;{sid.value})(A;;GA;;;SY)", 1, c.byref(sd), None,
        ):
            raise c.WinError(c.get_last_error())
        return c, w, k32, SecurityAttributes, sd
    finally:
        if sid:
            k32.LocalFree(c.cast(sid, c.c_void_p))
        k32.CloseHandle(tok)


def _win_pipe_read_exact(c: Any, w: Any, k32: Any, handle: Any, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        need = count - len(buf)
        chunk = c.create_string_buffer(min(65536, need))
        got = w.DWORD(0)
        if not k32.ReadFile(handle, chunk, len(chunk), c.byref(got), None):
            err = c.get_last_error()
            if err == 995:  # ERROR_OPERATION_ABORTED
                raise TimeoutError("broker IPC timed out")
            raise OSError(err, "ReadFile failed on broker pipe")
        if got.value == 0:
            raise EOFError("unexpected EOF on broker pipe")
        buf.extend(chunk.raw[:got.value])
    return bytes(buf)


def _win_pipe_write_all(c: Any, w: Any, k32: Any, handle: Any, data: bytes) -> None:
    view = memoryview(data)
    written_total = 0
    while written_total < len(data):
        part = bytes(view[written_total:written_total + 65536])
        written = w.DWORD(0)
        if not k32.WriteFile(handle, part, len(part), c.byref(written), None):
            err = c.get_last_error()
            if err == 995:
                raise TimeoutError("broker IPC write timed out")
            raise OSError(err, "WriteFile failed on broker pipe")
        if written.value == 0:
            raise OSError("short write on broker pipe")
        written_total += written.value


def _win_pipe_call(endpoint: str, payload: bytes, timeout: float) -> bytes:
    c, w, _, k32, _ = _win_ipc_api()
    invalid = c.c_void_p(-1).value
    deadline = time.monotonic() + max(0.05, float(timeout))
    handle = invalid
    while True:
        handle = k32.CreateFileW(endpoint, 0xC0000000, 0, None, 3, 0, None)
        if handle != invalid:
            break
        err = c.get_last_error()
        rem = deadline - time.monotonic()
        if err == 231 and rem > 0:  # ERROR_PIPE_BUSY
            k32.WaitNamedPipeW(endpoint, max(10, int(min(rem, 0.25) * 1000)))
            continue
        raise ConnectionError(f"cannot connect to broker pipe (winerror={err})")
    timer: threading.Timer | None = None
    try:
        rem = max(0.05, deadline - time.monotonic())
        timer = threading.Timer(rem, lambda: k32.CancelIoEx(handle, None))
        timer.daemon = True
        timer.start()
        _win_pipe_write_all(c, w, k32, handle, _encode_frame(payload, max_bytes=_MAX_IPC_BODY))
        header = _win_pipe_read_exact(c, w, k32, handle, 4)
        (size,) = struct.unpack("!I", header)
        if not 0 < size <= _MAX_IPC_RESPONSE_BODY:
            raise ValueError("invalid IPC response length")
        return _win_pipe_read_exact(c, w, k32, handle, size)
    finally:
        if timer is not None:
            timer.cancel()
        k32.CloseHandle(handle)


def _unix_socket_call(endpoint: str, payload: bytes, timeout: float) -> bytes:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(max(0.05, float(timeout)))
        sock.connect(endpoint)
        sock.sendall(_encode_frame(payload, max_bytes=_MAX_IPC_BODY))
        (size,) = struct.unpack("!I", _read_exact_socket(sock, 4))
        if not 0 < size <= _MAX_IPC_RESPONSE_BODY:
            raise ValueError("invalid IPC response length")
        return _read_exact_socket(sock, size)
    finally:
        sock.close()


class _WinNamedPipeServer:
    def __init__(self, endpoint: str, dispatch: Callable[[bytes], bytes]) -> None:
        self.endpoint = endpoint
        self._dispatch = dispatch
        self._stop = threading.Event()
        self._c, self._w, self._k32, self._SA, self._sd = _win_owner_sd()
        self._invalid = self._c.c_void_p(-1).value
        self._sa = self._SA(self._c.sizeof(self._SA), self._sd, False)
        self._workers: set[threading.Thread] = set()
        self._workers_lock = threading.Lock()
        self._next_handle = self._create_instance()

    def _create_instance(self):
        # PIPE_ACCESS_DUPLEX=0x3, PIPE_REJECT_REMOTE_CLIENTS=0x8, PIPE_UNLIMITED_INSTANCES=255
        handle = self._k32.CreateNamedPipeW(
            self.endpoint, 0x3, 0x8, 255, 65536, 65536, 0, self._c.byref(self._sa),
        )
        if handle == self._invalid:
            raise self._c.WinError(self._c.get_last_error())
        return handle

    def _handle_client(self, handle: Any) -> None:
        try:
            header = _win_pipe_read_exact(self._c, self._w, self._k32, handle, 4)
            (size,) = struct.unpack("!I", header)
            if not 0 < size <= _MAX_IPC_BODY:
                resp = _json({"ok": False, "reason_code": "invalid_request"}).encode("ascii")
            else:
                raw = _win_pipe_read_exact(self._c, self._w, self._k32, handle, size)
                resp = self._dispatch(raw)
            if len(resp) > _MAX_IPC_RESPONSE_BODY:
                resp = _json({"ok": False, "reason_code": "response_too_large"}).encode("ascii")
            _win_pipe_write_all(self._c, self._w, self._k32, handle, _encode_frame(resp, max_bytes=_MAX_IPC_RESPONSE_BODY))
            self._k32.FlushFileBuffers(handle)
        except (OSError, EOFError, ValueError, TimeoutError):
            pass
        finally:
            with suppress(Exception):
                self._k32.DisconnectNamedPipe(handle)
                self._k32.CloseHandle(handle)
            with self._workers_lock:
                self._workers.discard(threading.current_thread())

    def serve_forever(self) -> None:
        while not self._stop.is_set():
            handle = self._next_handle
            self._next_handle = None
            if handle is None:
                try:
                    handle = self._create_instance()
                except OSError:
                    if self._stop.is_set():
                        break
                    time.sleep(0.02)
                    continue
            connected = bool(self._k32.ConnectNamedPipe(handle, None))
            if not connected and self._c.get_last_error() != 535:  # ERROR_PIPE_CONNECTED
                self._k32.CloseHandle(handle)
                continue
            if self._stop.is_set():
                with suppress(Exception):
                    self._k32.DisconnectNamedPipe(handle)
                    self._k32.CloseHandle(handle)
                break
            try:
                self._next_handle = self._create_instance()
            except OSError:
                self._next_handle = None
            worker = threading.Thread(target=self._handle_client, args=(handle,), name="agy-codex-ipc-worker", daemon=True)
            with self._workers_lock:
                self._workers.add(worker)
            worker.start()

    def shutdown(self) -> None:
        self._stop.set()
        # Connect a dummy local client to wake ConnectNamedPipe cleanly.
        wake = self._k32.CreateFileW(self.endpoint, 0xC0000000, 0, None, 3, 0, None)
        if wake != self._invalid:
            self._k32.CloseHandle(wake)

    def server_close(self) -> None:
        if self._next_handle is not None:
            with suppress(Exception):
                self._k32.CloseHandle(self._next_handle)
            self._next_handle = None
        with self._workers_lock:
            workers = list(self._workers)
        for worker in workers:
            worker.join(timeout=1.0)
        if self._sd:
            self._k32.LocalFree(self._sd)
            self._sd = None


class _UnixSocketIPCServer:
    def __init__(self, endpoint: str, dispatch: Callable[[bytes], bytes]) -> None:
        self.endpoint = endpoint
        self._dispatch = dispatch
        self._stop = threading.Event()
        path = Path(endpoint)
        with suppress(FileNotFoundError):
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(endpoint)
        os.chmod(endpoint, 0o600)
        self._sock.listen(64)
        self._sock.settimeout(0.25)

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            (size,) = struct.unpack("!I", _read_exact_socket(conn, 4))
            if not 0 < size <= _MAX_IPC_BODY:
                resp = _json({"ok": False, "reason_code": "invalid_request"}).encode("ascii")
            else:
                raw = _read_exact_socket(conn, size)
                resp = self._dispatch(raw)
            if len(resp) > _MAX_IPC_RESPONSE_BODY:
                resp = _json({"ok": False, "reason_code": "response_too_large"}).encode("ascii")
            conn.sendall(_encode_frame(resp, max_bytes=_MAX_IPC_RESPONSE_BODY))
        except (OSError, EOFError, ValueError):
            pass
        finally:
            conn.close()

    def serve_forever(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), name="agy-codex-ipc-worker", daemon=True).start()

    def shutdown(self) -> None:
        self._stop.set()

    def server_close(self) -> None:
        with suppress(OSError):
            self._sock.close()
        with suppress(OSError):
            path = Path(self.endpoint)
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()


class RuntimeBrokerServer:
    """Host OS-ACL local broker IPC only (no TCP/HTTP listener in headless MCP-only mode)."""

    def __init__(self, data_dir: Path | str, *, enable_ui: bool = False, broker: RuntimeBroker | None = None,
                 client_factory: Callable[..., AppServerClient] = AppServerClient,
                 server_version: str | None = None, server_commit: str | None = None) -> None:
        if broker is not None and broker.data_dir != _directory(Path(data_dir), private=True):
            raise ValueError("broker data directories do not match")
        self.broker = broker if broker is not None else RuntimeBroker(data_dir, client_factory=client_factory)
        self.server_version = server_version if server_version is not None else SERVER_VERSION
        self.server_commit = server_commit if server_commit is not None else STARTUP_COMMIT
        self._thread: threading.Thread | None = None
        self._closed = False
        if self.broker._publish_ui is not None:
            raise RuntimeError("broker IPC already hosted")
        try:
            assert self.broker.owner._token is not None
            self._token_bytes = self.broker.owner._token.encode("ascii")
            if os.name == "nt":
                digest = hashlib.sha256(str(self.broker.data_dir).encode("utf-8")).hexdigest()[:24]
                self.ipc_endpoint = rf"\\.\pipe\agy-codex-broker-{digest}-{self.broker.owner.owner_epoch}"
                self._server: Any = _WinNamedPipeServer(self.ipc_endpoint, self._dispatch_ipc_payload)
            else:
                self.ipc_endpoint = str(self.broker.data_dir / _IPC_SOCKET)
                self._server = _UnixSocketIPCServer(self.ipc_endpoint, self._dispatch_ipc_payload)
            self.broker._publish_ui = lambda flag: self.broker.owner.publish(
                self.ipc_endpoint, ui_attached=flag, ipc_transport=_IPC_TRANSPORT,
            )
            self.broker.ui_attached = bool(enable_ui or self.broker.ui_attached)
        except BaseException:
            self.broker.close()
            raise

    def _dispatch_ipc_payload(self, raw: bytes) -> bytes:
        try:
            body = json.loads(raw.decode("utf-8"), parse_constant=codex_catalog._reject_json_constant)
            if not isinstance(body, dict) or set(body) != {"token", "method", "params"}:
                return _json({"ok": False, "reason_code": "invalid_request"}).encode("ascii")
            presented = body.get("token")
            actual = presented.encode("latin-1") if isinstance(presented, str) else b""
            valid_size = len(actual) == 64
            matched = hmac.compare_digest(actual if valid_size else bytes(64), self._token_bytes)
            if not valid_size or not matched:
                return _json({"ok": False, "reason_code": "broker_unauthorized"}).encode("ascii")
            method, params = body.get("method"), body.get("params")
            if not isinstance(method, str) or not isinstance(params, dict):
                return _json({"ok": False, "reason_code": "invalid_request"}).encode("ascii")
            if method == "ping" and not params:
                result: Any = {"owner_epoch": self.broker.owner.owner_epoch, "pid": os.getpid(),
                               "ui_attached": self.broker.ui_attached, "version": self.server_version,
                               "commit": self.server_commit, "active_runs": self.broker.active_run_count()}
            elif method == "shutdown_if_idle" and not params:
                # Never hold _table_lock while acquiring any group.lock (prevents AB-BA deadlock with start_managed_turn).
                with self.broker._table_lock:
                    active_runs = self.broker.active_run_count()
                    if active_runs or self.broker._closing:
                        result = {"ok": False, "shutdown": False, "reason_code": "broker_busy",
                                  "active_runs": active_runs}
                        groups_to_check = None
                    else:
                        self.broker._closing = True
                        groups_to_check = list(self.broker._groups.values())
                if groups_to_check is not None:
                    busy = False
                    for grp in groups_to_check:
                        with grp.lock:
                            if any(entry.get("pending_intent") is True for entry in grp._state.get("receipts", {}).values()):
                                busy = True
                                break
                            for rec in grp.runs():
                                live_run = self.broker._run(rec.get("run_id", ""))
                                if live_run is not None and (live_run.record.get("status") not in _TERMINAL or live_run.completing):
                                    busy = True
                                    break
                            if busy:
                                break
                    if busy:
                        with self.broker._table_lock:
                            self.broker._closing = False
                            active_now = self.broker.active_run_count()
                        result = {"ok": False, "shutdown": False, "reason_code": "broker_busy",
                                  "active_runs": active_now}
                    else:
                        result = {"ok": True, "shutdown": True, "active_runs": 0}
                        threading.Thread(target=self._close_after_response,
                                         name="agy-codex-broker-handoff", daemon=True).start()
            elif method in _OPERATIONS:
                result = getattr(self.broker, method)(**params)
            else:
                return _json({"ok": False, "reason_code": "unknown_method"}).encode("ascii")
            return _json({"ok": True, "result": result}).encode("ascii")
        except (ValueError, TypeError, RecursionError, UnicodeDecodeError):
            return _json({"ok": False, "reason_code": "invalid_request"}).encode("ascii")
        except Exception:
            # Never reflect raw RPC error messages, paths, or launch secrets.
            return _json({"ok": False, "reason_code": "broker_error"}).encode("ascii")

    def _close_after_response(self) -> None:
        time.sleep(0.05)
        self.close()

    def start(self) -> RuntimeBrokerServer:
        if self._closed:
            raise RuntimeError("broker server is closed")
        if self._thread is None:
            self.broker.owner.publish(self.ipc_endpoint, ui_attached=self.broker.ui_attached, ipc_transport=_IPC_TRANSPORT)
            self._thread = threading.Thread(target=self._server.serve_forever, name="agy-codex-broker-ipc", daemon=True)
            self._thread.start()
        return self

    def join(self) -> None:
        if self._thread is not None:
            self._thread.join()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.broker._begin_close()
        try:
            if self._thread is not None:
                self._server.shutdown()
                self._thread.join(timeout=5.0)
            self._server.server_close()
        finally:
            self.broker._publish_ui = None
            self.broker.close()

    def __enter__(self) -> RuntimeBrokerServer:
        try:
            return self.start()
        except BaseException:
            self.close()
            raise

    def __exit__(self, *_: Any) -> None:
        self.close()


_WIN_PIPE_RE = re.compile(r"^\\\\\.\\pipe\\agy-codex-broker-[a-f0-9]{24}-[1-9][0-9]*\Z")


class RuntimeBrokerClient:
    """No run ownership: each request uses an OS-ACL local IPC channel (Named Pipe / Unix socket)."""

    def __init__(self, data_dir: Path | str, *, connect_timeout: float = 2.0) -> None:
        self.data_dir = _directory(Path(data_dir), private=True)
        self._closed = False
        meta = json.loads(_read(self.data_dir / _METADATA))
        self.owner_epoch = meta["owner_epoch"]
        self.pid = meta["pid"]
        self.ipc_transport = meta["ipc_transport"]
        self.ipc_endpoint = meta["ipc_endpoint"]
        token = _read(self.data_dir / _TOKEN, secret=True)
        if (self.ipc_transport != _IPC_TRANSPORT or not isinstance(self.ipc_endpoint, str)
                or type(self.owner_epoch) is not int or self.owner_epoch < 1 or not re.fullmatch(r"[a-f0-9]{64}", token)):
            raise ValueError("invalid broker endpoint")
        if os.name == "nt":
            if not _WIN_PIPE_RE.fullmatch(self.ipc_endpoint):
                raise ValueError("invalid broker pipe endpoint")
        else:
            if Path(self.ipc_endpoint).parent.resolve() != self.data_dir:
                raise ValueError("invalid broker socket endpoint")
        self._token = token
        pong = self._call("ping", {}, connect_timeout)
        if pong["owner_epoch"] != self.owner_epoch or pong["pid"] != self.pid:
            raise ConnectionError("broker owner changed during connect")
        self.server_version = pong.get("version")
        self.server_commit = pong.get("commit")
        self.active_runs = pong.get("active_runs")
        self.version_mismatch = False
        self.version_mismatch_detail: dict[str, Any] | None = None

    def ping(self) -> dict[str, Any]:
        result = self._call("ping", {}, 2.0)
        self.server_version = result.get("version")
        self.server_commit = result.get("commit")
        self.active_runs = result.get("active_runs")
        return result

    def shutdown_if_idle(self) -> dict[str, Any]:
        return self._call("shutdown_if_idle", {}, 5.0)

    def _call(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self._closed:
            raise ConnectionError("broker client is closed")
        body = json.dumps({"token": self._token, "method": method, "params": params}, ensure_ascii=True, allow_nan=False,
                          default=lambda p: str(p) if isinstance(p, Path) else _not_json(p)).encode("ascii")
        raw = _win_pipe_call(self.ipc_endpoint, body, timeout) if os.name == "nt" else _unix_socket_call(self.ipc_endpoint, body, timeout)
        output = json.loads(raw.decode("utf-8"))
        if not output.get("ok"):
            raise AppServerError("broker IPC request failed", reason_code=output.get("reason_code", "broker_error"))
        return output["result"]

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        # Launch may wait for initialize, thread/start and turn/start RPCs.
        timeout = 110.0 if method == "start_managed_turn" else 65.0
        if method == "wait_for_events":
            timeout = min(_MAX_WAIT, max(0.0, float(params.get("timeout", 120.0)))) + 10.0
        return self._call(method, params, timeout)

    def start_managed_turn(self, group_id: str, **params: Any) -> dict[str, Any]:
        return self.call("start_managed_turn", group_id=group_id, **params)

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self.call("get_run", run_id=run_id)

    def steer_turn(self, group_id: str, **params: Any) -> dict[str, Any]:
        return self.call("steer_turn", group_id=group_id, **params)

    def answer_pending_question(self, group_id: str, **params: Any) -> dict[str, Any]:
        return self.call("answer_pending_question", group_id=group_id, **params)

    def interrupt_turn(self, run_id: str) -> dict[str, Any]:
        return self.call("interrupt_turn", run_id=run_id)

    def reconcile_run(self, run_id: str, **params: Any) -> dict[str, Any]:
        return self.call("reconcile_run", run_id=run_id, **params)

    def wait_for_events(self, run_ids: Sequence[str], **params: Any) -> dict[str, Any]:
        return self.call("wait_for_events", run_ids=run_ids, **params)

    def attach_ui(self) -> dict[str, Any]:
        return self.call("attach_ui")

    def detach_ui(self) -> dict[str, Any]:
        return self.call("detach_ui")

    def forget_group(self, group_id: str) -> dict[str, Any]:
        return self.call("forget_group", group_id=group_id)

    def close(self) -> None:
        self._closed = True
        self._token = ""

    def __enter__(self) -> RuntimeBrokerClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def _not_json(value: Any) -> Any:
    raise TypeError(f"unsupported IPC value type: {type(value).__name__}")


def start_or_connect_broker(data_dir: Path | str, *, enable_ui: bool = False,
                            expected_version: str | None = None,
                            expected_commit: str | None = None) -> RuntimeBrokerClient:
    """Discover or race to spawn the detached owner. Election occurs in the child."""
    root = _directory(Path(data_dir), create=True, private=True)
    disk_version, disk_commit = _disk_install_identity()
    expected_version = expected_version or disk_version or SERVER_VERSION
    expected_commit = expected_commit or disk_commit or STARTUP_COMMIT

    def connect() -> RuntimeBrokerClient | None:
        try:
            client = RuntimeBrokerClient(root, connect_timeout=0.3)
            if enable_ui:
                client.attach_ui()
            return client
        except (OSError, EOFError, TimeoutError, AppServerError, KeyError, TypeError, ValueError):
            return None

    client = connect()
    if client is not None:
        mismatch = ((expected_version and client.server_version != expected_version)
                    or (expected_commit and (not client.server_commit
                                             or client.server_commit.lower() != expected_commit.lower())))
        if mismatch:
            detail = {"running_version": client.server_version, "running_commit": client.server_commit,
                      "expected_version": expected_version, "expected_commit": expected_commit,
                      "active_runs": client.active_runs}
            shutdown = None
            if client.active_runs in (0, None):
                try:
                    shutdown = client.shutdown_if_idle()
                except (AppServerError, OSError, EOFError, TimeoutError):
                    shutdown = None
            if isinstance(shutdown, dict) and shutdown.get("shutdown") is True:
                old_pid = client.pid
                same_proc = old_pid == os.getpid()
                client.close()
                deadline = time.monotonic() + 3.0
                metadata = root / _METADATA
                gone = False
                while time.monotonic() < deadline:
                    meta_gone = not metadata.exists()
                    if same_proc:
                        proc_gone = True
                    elif os.name == "nt":
                        proc_gone = codex_run.process_identity_status(old_pid, None) == "exited"
                    else:
                        try:
                            os.kill(old_pid, 0)
                            proc_gone = False
                        except (OSError, ProcessLookupError):
                            proc_gone = True
                    if meta_gone and proc_gone:
                        gone = True
                        break
                    time.sleep(0.04)
                if not gone:
                    raise ConnectionError("previous runtime broker did not exit before handoff timeout")
            else:
                client.version_mismatch = True
                client.version_mismatch_detail = detail
                return client
    cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "--serve", str(root)]
    isolation = (windows_no_window_popen_kwargs(new_process_group=True)
                 if os.name == "nt" else {"start_new_session": True})
    child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True, **isolation)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        client = connect()
        if client is not None:
            return client
        child.poll()
        time.sleep(0.04)
    raise ConnectionError("could not discover the runtime broker")


def _main() -> int:
    parser = argparse.ArgumentParser(description="Run the local Codex broker owner")
    parser.add_argument("--serve", type=Path, required=True)
    args = parser.parse_args()
    try:
        server = RuntimeBrokerServer(args.serve)
    except RuntimeError as exc:
        if str(exc) == "broker already owned":
            return 0
        raise
    with server:
        server.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
