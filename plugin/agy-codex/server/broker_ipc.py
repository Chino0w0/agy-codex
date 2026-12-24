"""Local broker IPC transport primitives and protocol endpoints.

This module owns the length-prefixed wire framing, Windows Named Pipe and Unix
Domain Socket implementations, and the server/client adapters.  RuntimeBroker
is resolved lazily by RuntimeBrokerServer to keep the state machine independent
from transport details and to preserve the historical runtime_broker facade.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import socket
import stat
import struct
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import codex_catalog
import codex_process
import codex_recovery
from codex_app_server_client import AppServerClient, AppServerError
from broker_storage import (
    BrokerStopTarget, _BROKER_SCRIPT, _IPC_TRANSPORT, _METADATA, _TOKEN, _broker_endpoint,
    _directory, _json, _read, broker_stop_target,
)
from cancel_reason import normalize_cancel_actor, sanitize_cancel_reason
from run_errors import CapacityExhaustedError

_MAX_IPC_BODY = 2 * 1024 * 1024
_MAX_IPC_RESPONSE_BODY = 32 * 1024 * 1024
MAX_IPC_REQUEST_BYTES = _MAX_IPC_BODY
MAX_IPC_RESPONSE_BYTES = _MAX_IPC_RESPONSE_BODY
_MAX_WAIT = 300.0
_TERMINAL = codex_recovery.TERMINAL_RUN_STATUSES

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
    lock = threading.Lock()
    closed = timed_out = False

    def cancel_io() -> None:
        nonlocal timed_out
        while True:
            with lock:
                if closed:
                    return
                timed_out = True
                k32.CancelIoEx(handle, None)
            # 超时也可能发生在两次同步 I/O 之间，补发至主线程确认关闭。
            time.sleep(0.015)

    timer = threading.Timer(max(0.05, deadline - time.monotonic()), cancel_io)
    timer.daemon = True
    try:
        timer.start()
        _win_pipe_write_all(c, w, k32, handle, _encode_frame(payload, max_bytes=_MAX_IPC_BODY))
        header = _win_pipe_read_exact(c, w, k32, handle, 4)
        (size,) = struct.unpack("!I", header)
        if not 0 < size <= _MAX_IPC_RESPONSE_BODY:
            raise ValueError("invalid IPC response length")
        result = _win_pipe_read_exact(c, w, k32, handle, size)
    except (OSError, EOFError) as exc:
        with lock:
            if timed_out:
                raise TimeoutError("broker pipe timed out") from exc
        raise
    finally:
        with lock:
            closed = True
        timer.cancel()
        k32.CloseHandle(handle)
    if timed_out:
        raise TimeoutError("broker pipe timed out")
    return result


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


def _stop_windows_broker(target: BrokerStopTarget) -> bool:
    """绑定进程对象并向系统核对本目录、当前代次管道的服务端 PID，不走 taskkill /T。"""
    c, w, _, kernel, _ = _win_ipc_api()
    kernel.GetNamedPipeServerProcessId.argtypes = (w.HANDLE, c.POINTER(w.DWORD))
    kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    kernel.OpenProcess.restype = w.HANDLE
    kernel.TerminateProcess.argtypes = (w.HANDLE, w.UINT)
    kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
    endpoint = _broker_endpoint(target.root, target.epoch)
    pipe = kernel.CreateFileW(endpoint, 0xC0000000, 0, None, 3, 0, None)
    if pipe == c.c_void_p(-1).value:
        return False
    try:
        pid = w.DWORD()
        if not kernel.GetNamedPipeServerProcessId(pipe, c.byref(pid)) or pid.value != target.pid:
            return False
        # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE
        process = kernel.OpenProcess(0x00101001, False, target.pid)
        if not process:
            return False
        try:
            if (codex_process._windows_process_create_time(kernel, process) != target.created
                    or broker_stop_target(target.root) != target):
                return False
            return bool(kernel.TerminateProcess(process, 1)) and kernel.WaitForSingleObject(process, 3000) == 0
        finally:
            kernel.CloseHandle(process)
    finally:
        kernel.CloseHandle(pipe)


def stop_broker_process(target: BrokerStopTarget) -> bool:
    """仅供 Sidecar 二次确认后调用。只等待指定 Broker，绝不声称后代也已退出。"""
    try:
        if os.name == "nt":
            return _stop_windows_broker(target)
        import select
        import signal

        if not (sys.platform.startswith("linux") and hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
            return False  # 没有可绑定进程身份的句柄时禁止按裸 PID 发送信号。
        fd = os.pidfd_open(target.pid)
        try:
            proc = Path(f"/proc/{target.pid}")
            argv = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
            if (argv[1:] != [b"-B", os.fsencode(_BROKER_SCRIPT), b"--serve", os.fsencode(target.root)]
                    or (proc / "exe").resolve(strict=True) != Path(sys.executable).resolve()
                    or broker_stop_target(target.root) != target):
                return False
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            return any(mask & select.POLLIN for _, mask in poller.poll(3000))
        finally:
            os.close(fd)
    except (OSError, ValueError, OverflowError, AttributeError):
        return False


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
        # Import lazily: runtime_broker owns the state machine and imports this
        # module as its compatibility facade.
        from runtime_broker import RuntimeBroker, SERVER_VERSION, STARTUP_COMMIT
        if broker is not None and broker.data_dir != _directory(Path(data_dir), private=True):
            raise ValueError("broker data directories do not match")
        self.broker = broker if broker is not None else RuntimeBroker(data_dir, client_factory=client_factory)
        self.server_version = server_version if server_version is not None else SERVER_VERSION
        self.server_commit = server_commit if server_commit is not None else STARTUP_COMMIT
        self._thread: threading.Thread | None = None
        self._close_lock = threading.Lock()
        self._closed = False
        if self.broker._publish_ui is not None:
            raise RuntimeError("broker IPC already hosted")
        try:
            assert self.broker.owner._token is not None
            self._token_bytes = self.broker.owner._token.encode("ascii")
            self.ipc_endpoint = _broker_endpoint(self.broker.data_dir, self.broker.owner.owner_epoch)
            if os.name == "nt":
                self._server: Any = _WinNamedPipeServer(self.ipc_endpoint, self._dispatch_ipc_payload)
            else:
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
                               "commit": self.server_commit, **self.broker.slot_counts()}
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
                                         name="agy-codex-broker-handoff", daemon=False).start()
            elif method == "start_managed_turn":
                try:
                    result = self.broker.start_managed_turn(**params)
                except CapacityExhaustedError as exc:
                    # 准入拒绝发生在投递前；保留业务错误，不能让客户端误判为回包丢失。
                    result = exc.payload()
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
        # 监听线程退出后主线程也会调用 close，必须等交接线程释放所有权再返回。
        with self._close_lock:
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

    def get_run(self, run_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        if timeout is not None:
            return self._call("get_run", {"run_id": run_id}, timeout)
        return self.call("get_run", run_id=run_id)

    def steer_turn(self, group_id: str, **params: Any) -> dict[str, Any]:
        return self.call("steer_turn", group_id=group_id, **params)

    def answer_pending_question(self, group_id: str, **params: Any) -> dict[str, Any]:
        return self.call("answer_pending_question", group_id=group_id, **params)

    def interrupt_turn(self, run_id: str, *, actor: str = "user", reason: str | None = None) -> dict[str, Any]:
        return self.call("interrupt_turn", run_id=run_id, actor=normalize_cancel_actor(actor),
                         reason=sanitize_cancel_reason(reason))

    def reconcile_run(self, run_id: str, **params: Any) -> dict[str, Any]:
        return self.call("reconcile_run", run_id=run_id, **params)

    def wait_for_events(self, run_ids: Sequence[str], *, after_guidance_seq: dict[str, int] | None = None,
                        **params: Any) -> dict[str, Any]:
        # 旧调用不发送新参数；服务端按游标字典中的运行选择是否早唤醒。
        if after_guidance_seq is not None:
            params["after_guidance_seq"] = after_guidance_seq
        return self.call("wait_for_events", run_ids=run_ids, **params)

    def attach_ui(self) -> dict[str, Any]:
        return self._call("attach_ui", {}, 2.0)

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

