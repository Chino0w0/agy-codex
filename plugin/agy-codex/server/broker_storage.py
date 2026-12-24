"""Secure on-disk storage primitives for the local runtime broker.

This module owns broker-directory validation, owner-only atomic files, the
stable singleton lock, and the durable group control ledger.  It deliberately
contains no broker state-machine or IPC-server logic.
"""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import codex_catalog
import codex_handoff
import codex_process
from codex_app_server_client import redact_diagnostic_text

_TOKEN = "runtime-broker.token"
_METADATA = "runtime-broker.json"
_IPC_SOCKET = "runtime-broker.sock"
_IPC_TRANSPORT = "named_pipe" if os.name == "nt" else "unix_socket"
_FILE_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_BROKER_SCRIPT = PLUGIN_ROOT / "server" / "runtime_broker.py"
_INSTALL_RECEIPT = codex_catalog.read_install_receipt(PLUGIN_ROOT)
_raw_startup_commit = _INSTALL_RECEIPT.get("commitSha")
STARTUP_COMMIT = _raw_startup_commit.strip().lower() if isinstance(_raw_startup_commit, str) and _raw_startup_commit.strip() else None

# Stable names are exported for callers that need to inspect the broker layout.
CONTROL_DIR = "broker-control"
LOCK_FILE = "runtime-broker.lock"
EPOCH_FILE = "runtime-broker.epoch"
BROKER_INFO_FILE = _METADATA
TOKEN_FILE = _TOKEN
IPC_SOCKET_FILE = _IPC_SOCKET

def _broker_endpoint(root: Path, epoch: int) -> str:
    if os.name == "nt":
        digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:24]
        return rf"\\.\pipe\agy-codex-broker-{digest}-{epoch}"
    return str(root / _IPC_SOCKET)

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

def is_broker_pid_alive(pid: int | None) -> bool:
    try:
        return codex_process.is_pid_alive(pid)
    except (ImportError, OSError, ValueError, TypeError):
        return False


def _try_owner_lock(root: Path) -> int | None:
    """与选主共用同一把锁；探测不递增 epoch，也不生成新 token。"""
    path = root / LOCK_FILE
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
                return None
            raise
        _verified_fd(fd, path)
        locked, fd = fd, -1
        return locked
    finally:
        if fd != -1:
            os.close(fd)


def _remove_endpoints_locked(root: Path) -> bool:
    removed = False
    for name in (_METADATA, _TOKEN):
        path = root / name
        with suppress(OSError, ValueError):
            _regular(path)
            path.unlink()
            removed = True
    if os.name == "posix":
        path = root / _IPC_SOCKET
        with suppress(OSError, ValueError):
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
                removed = True
    return removed


def cleanup_stale_broker_metadata(data_dir: Path | str) -> bool:
    try:
        root = _directory(Path(data_dir), private=True)
        fd = _try_owner_lock(root)
        if fd is None:
            return False
        try:
            return _remove_endpoints_locked(root)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return False


def broker_metadata_status(data_dir: Path | str) -> tuple[str, dict[str, Any] | None]:
    try:
        root = _directory(Path(data_dir), private=True)
        fd = _try_owner_lock(root)
    except FileNotFoundError:
        return "missing", None
    except (OSError, ValueError):
        return "invalid", None
    try:
        try:
            raw = json.loads(_read(root / _METADATA), parse_constant=codex_catalog._reject_json_constant)
        except FileNotFoundError:
            # 新所有者可能已经拿锁但尚未发布，不能据此触发离线写回。
            return ("missing" if fd is not None else "invalid"), None
        except (OSError, ValueError, TypeError, RecursionError):
            return "invalid", None
        if not isinstance(raw, dict) or type(raw.get("pid")) is not int or raw["pid"] <= 0:
            return "invalid", None
        if fd is not None:
            return "dead", raw
        # 锁被占用但身份不符只能判为未知，不能清理正在交接的端点。
        identity = codex_process.process_identity_status(raw["pid"], raw.get("process_create_time"))
        return ("invalid" if identity in ("exited", "reused") else "alive"), raw
    finally:
        if fd is not None:
            try:
                _remove_endpoints_locked(root)
            finally:
                os.close(fd)


@dataclass(frozen=True)
class BrokerStopTarget:
    root: Path
    pid: int
    created: int
    epoch: int


def broker_stop_target(data_dir: Path | str) -> BrokerStopTarget | None:
    """只接受本安装、本数据目录、当前代次的独立 Broker，旧元数据不足以授权强停。"""
    try:
        root = _directory(Path(data_dir), private=True)
        meta = json.loads(_read(root / _METADATA))
        if not isinstance(meta, dict):
            return None
        pid, created, epoch = meta.get("pid"), meta.get("process_create_time"), meta.get("owner_epoch")
        if (type(pid) is not int or not 1 < pid <= (0xFFFFFFFF if os.name == "nt" else 0x7FFFFFFF)
                or pid == os.getpid() or type(created) is not int or created <= 0
                or type(epoch) is not int or epoch < 1 or str(epoch) != _read(root / EPOCH_FILE).strip()
                or meta.get("broker_script") != str(_BROKER_SCRIPT)
                or meta.get("ipc_transport") != _IPC_TRANSPORT
                or meta.get("ipc_endpoint") != _broker_endpoint(root, epoch)
                or not codex_process.has_process_identity(pid, created)):
            return None
        return BrokerStopTarget(root, pid, created, epoch)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return None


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
        fd = _try_owner_lock(self.data_dir)
        if fd is None:
            return False
        try:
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
        metadata["process_create_time"] = codex_process.get_process_create_time(metadata["pid"])
        # 仅独立启动的本插件 Broker 可被强停，嵌入式服务绝不授权终止其宿主。
        if (sys.argv[1:] == ["--serve", str(self.data_dir)] and Path(sys.argv[0]).resolve() == _BROKER_SCRIPT):
            metadata["broker_script"] = str(_BROKER_SCRIPT)
        _atomic_write(self.data_dir / _METADATA, _json(metadata))
        return metadata

    def release(self) -> None:
        if self._fd is not None:
            try:
                _remove_endpoints_locked(self.data_dir)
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
            state = json.loads(_read(self.path), parse_constant=codex_catalog._reject_json_constant)
        except FileNotFoundError:
            state = {"group_id": group_id, "control_seq": 0, "events": [], "receipts": {},
                     "head_run_id": None, "runs": {}}
        if (not isinstance(state, dict) or state.get("group_id") != group_id
                or type(state.get("control_seq")) is not int or state["control_seq"] < 0
                or not isinstance(state.get("runs"), dict) or not isinstance(state.get("receipts"), dict)
                or not isinstance(state.get("events"), list) or "head_run_id" not in state
                or (state["head_run_id"] is not None and state["head_run_id"] not in state["runs"])
                or any(not isinstance(event, dict) or type(event.get("seq")) is not int for event in state["events"])
                or any(not isinstance(entry, dict) or not isinstance(entry.get("receipt"), dict)
                       or not isinstance(entry.get("payload_hash"), str) for entry in state["receipts"].values())):
            raise ValueError("invalid broker control ledger")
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

__all__ = [
    "CONTROL_DIR", "LOCK_FILE", "EPOCH_FILE", "BROKER_INFO_FILE", "TOKEN_FILE", "IPC_SOCKET_FILE",
    "_TOKEN", "_METADATA", "_IPC_SOCKET", "_IPC_TRANSPORT", "_FILE_FLAGS", "PLUGIN_ROOT", "STARTUP_COMMIT",
    "_disk_install_identity", "_sanitize_control_preview", "_identifier", "_directory", "_regular",
    "_verified_fd", "_read", "_windows_private_file", "_atomic_write", "_json", "_append_broker_log",
    "_format_exc_diagnostic", "BrokerSingletonLock", "GroupControlLedger",
    "is_broker_pid_alive", "cleanup_stale_broker_metadata", "broker_metadata_status",
    "BrokerStopTarget", "broker_stop_target",
]
