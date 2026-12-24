"""Regression tests for broker offline self-heal, offline cancel_run, Sidecar restart, and exec steer copy."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import broker_ipc  # noqa: E402
import broker_storage  # noqa: E402
import codex_broker_telemetry  # noqa: E402
import mcp_server  # noqa: E402
import runtime_broker  # noqa: E402
import sidecar_server  # noqa: E402


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


class _StubAppClient:
    def __init__(self, *, on_notification=None, on_question_pending=None, on_disconnect=None) -> None:
        self.on_notification = on_notification
        self.on_question_pending = on_question_pending
        self.on_disconnect = on_disconnect
        self.notification_snapshots: dict = {}
        self.turn_diff_snapshots: dict = {}
        self.process = mock.Mock(poll=mock.Mock(return_value=None))

    def initialize(self) -> dict:
        return {"ok": True}

    def thread_start(self, **kwargs) -> dict:
        return {"thread": {"id": "019a1111-2222-7333-8444-555555555555", "turns": []}}

    def turn_start(self, thread_id: str, inputs: list, **kwargs) -> dict:
        return {"turn": {"id": "turn-selfheal-1", "status": "inProgress"}}

    def turn_interrupt(self, thread_id: str, turn_id: str) -> dict:
        return {"ok": True}

    def close(self) -> None:
        pass


class BrokerSelfHealAndReloadTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        _write_json(self.data / ".agy-codex-data.json", {
            "product": "agy-codex", "schema_version": 1, "created_at": "2026-01-01T00:00:00Z",
        })
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir(parents=True)

    def _new_manager(self) -> mcp_server.RunManager:
        mgr = mcp_server.RunManager(self.data, self.codex_home, enable_broker=False)
        self.addCleanup(mgr.shutdown)
        return mgr

    def _seed_broker_run(self, rid: str) -> tuple[Path, Path, str]:
        state = self.data / "runs" / rid / "state.json"
        journal = self.data / "broker-control" / f"{rid}.json"
        _write_json(state, {"run_id": rid, "thread_group_id": rid, "backend": "broker", "status": "running",
                            "started_at": time.time() - 120, "cwd": str(self.root), "turn_index": 1})
        _write_json(journal, {"group_id": rid, "head_run_id": rid, "control_seq": 0, "events": [], "receipts": {},
                              "runs": {rid: {"run_id": rid, "group_id": rid, "status": "running", "turn_id": "turn-1"}}})
        token = secrets.token_urlsafe(24)
        _write_json(self.data / "thread-groups.json", {rid: {
            "thread_group_id": rid, "head_run_id": rid, "turns": [rid], "status": "running", "origin": "agent",
            "trusted_owner_session_id": os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
            "reply_token_hash": hashlib.sha256(token.encode()).hexdigest(),
        }})
        return state, journal, token

    def test_ipc_timeout_rechecks_once_without_replaying_stop_or_mutating_run(self) -> None:
        mgr = self._new_manager()
        server = mcp_server.McpServer(mgr)
        rid = "ambiguous-stop"
        with runtime_broker.RuntimeBrokerServer(self.data) as host:
            state, journal, token = self._seed_broker_run(rid)
            files = (state, journal, self.data / "thread-groups.json")
            before = [path.read_bytes() for path in files]
            calls = []
            send = broker_ipc.RuntimeBrokerClient._call

            def traced(client, method, params, timeout):
                calls.append((method, timeout))
                return send(client, method, params, timeout)

            with (mock.patch.object(broker_ipc.RuntimeBrokerClient, "_call", traced),
                  mock.patch.object(host.broker, "interrupt_turn", side_effect=TimeoutError) as interrupt,
                  mock.patch.object(host.broker, "get_run", side_effect=TimeoutError) as read):
                response = server.handle_request({"id": 1, "method": "tools/call", "params": {
                    "name": "stop_codex_task", "arguments": {"run_id": rid, "reply_token": token, "reason": "暂停核对"},
                }})["result"]
            interrupt.assert_called_once_with(run_id=rid, actor="agent", reason="暂停核对")
            read.assert_called_once_with(run_id=rid)
            self.assertEqual([m for m, _ in calls if m != "ping"], ["interrupt_turn", "get_run"])
            self.assertLessEqual(calls[-1][1], 1.0)
            result = response["structuredContent"]
            self.assertEqual((result["ok"], result["status"], result["reason_code"]), (False, "running", "delivery_unknown"))
            self.assertTrue(result["cancel_unconfirmed"] and result["can_force_stop_broker"])
            self.assertIn("停止未确认", response["content"][0]["text"])
            self.assertFalse(state.with_name("cancel.flag").exists())
            self.assertEqual([path.read_bytes() for path in files], before)

    def test_broker_stop_accepts_explicit_status_and_distinguishes_recheck_outcomes(self) -> None:
        mgr = self._new_manager()
        rid = "stop-recheck"
        state, journal, _ = self._seed_broker_run(rid)
        broker = mgr.broker = mock.Mock()
        for reply, recheck, status, unconfirmed in (
            ({"status": "cancelled", "reason_code": "transport_lost"}, None, "cancelled", False),
            ({"status": "interrupting", "reason_code": "timeout", "cancel_actor": "timeout"}, None, "interrupting", False),
            ({"status": "interrupting", "reason_code": "timeout", "cancel_actor": "agent"}, None, "interrupting", True),
            ({"reason_code": "transport_lost"}, {"status": "running"}, "running", True),
            ({"reason_code": "transport_lost"}, {"status": "done"}, "done", False),
            ({"reason_code": "transport_lost"}, {"status": "cancelled"}, "cancelled", False),
        ):
            with self.subTest(reply=reply, recheck=recheck):
                broker.reset_mock()
                broker.interrupt_turn.return_value = reply
                broker.get_run.return_value = recheck
                result = mgr.cancel_run(rid)
                self.assertEqual(result["status"], status)
                self.assertEqual(bool(result.get("cancel_unconfirmed")), unconfirmed)
                broker.interrupt_turn.assert_called_once_with(rid, actor="user", reason=None)
                self.assertEqual(broker.get_run.call_count, int(recheck is not None))
                self.assertFalse(state.with_name("cancel.flag").exists())
                self.assertEqual(json.loads(journal.read_text(encoding="utf-8"))["events"], [])
        broker.interrupt_turn.return_value = {"reason_code": "run_not_found"}
        result = mgr.cancel_run(rid, actor="system")
        self.assertEqual((result["status"], result["reason_code"]), ("cancelled", "remote_interrupted"))
        self.assertTrue(state.with_name("cancel.flag").is_file())

    def test_live_ipc_preserves_agent_and_user_attribution_without_offline_flag(self) -> None:
        mgr = self._new_manager()
        server = mcp_server.McpServer(mgr)
        with runtime_broker.RuntimeBrokerServer(self.data) as host:
            for actor, tool, expected_status, expected_code in (
                ("agent", "stop_codex_task", "interrupting", "agent_stopped"),
                ("user", "cancel_run", "cancelled", "transport_lost"),
            ):
                with self.subTest(actor=actor):
                    rid = f"ipc-stop-{actor}"
                    state, journal, token = self._seed_broker_run(rid)
                    group = host.broker._group(rid)
                    record, = group.runs()
                    run = runtime_broker._Run(record, run_dir=state.parent)
                    if actor == "agent":
                        run.transport, run.client = "attached", _StubAppClient()
                    host.broker._runs[rid] = run
                    args = {"run_id": rid, "reason": "结束检查"}
                    if actor == "agent":
                        args.update(reply_token=token, reason=f"结束检查 {token}")
                    result = server._call_tool(tool, args)["structuredContent"]
                    self.assertEqual((result["status"], result["cancel_actor"], result["reason_code"]),
                                     (expected_status, actor, expected_code))
                    self.assertFalse(state.with_name("cancel.flag").exists())
                    ledger = json.loads(journal.read_text(encoding="utf-8"))
                    event, = ledger["events"]
                    self.assertEqual((event["actor"], event["reason_code"]), (actor, expected_code))
                    self.assertIn("结束检查", ledger["runs"][rid]["cancel_reason"])
                    self.assertFalse(any(token in path.read_text(encoding="utf-8") for path in (state, journal)))

    def test_offline_cancellation_commits_actor_reason_and_message_to_all_surfaces(self) -> None:
        mgr = self._new_manager()
        for actor, code, message in (("agent", "agent_stopped", "Stopped by parent agent."),
                                     ("user", "user_cancelled", "Cancelled by user."),
                                     ("timeout", "timeout", "Timed out."),
                                     ("system", "remote_interrupted", "Interrupted remotely.")):
            with self.subTest(actor=actor):
                rid = f"offline-{actor}"
                state, journal, _ = self._seed_broker_run(rid)
                result = mgr.cancel_run(rid, actor=actor, reason="结束检查")
                disk = json.loads(state.read_text(encoding="utf-8"))
                ledger = json.loads(journal.read_text(encoding="utf-8"))
                flag = json.loads(state.with_name("cancel.flag").read_text(encoding="utf-8"))
                for item in (disk, ledger["runs"][rid], result):
                    self.assertEqual((item["cancel_actor"], item["reason_code"], item["cancel_reason"]), (actor, code, "结束检查"))
                self.assertEqual((flag["actor"], flag["reason_code"], flag["cancel_reason"]), (actor, code, "结束检查"))
                self.assertEqual((ledger["events"][0]["actor"], ledger["events"][0]["reason_code"]), (actor, code))
                self.assertEqual(result["error"], f"{message} 结束检查")
                self.assertEqual(disk["error"], flag["reason"])

    def test_invalid_flags_never_cancel_snapshot_or_live_exec_and_shutdown_is_system(self) -> None:
        mgr = self._new_manager()
        rid = "exec-shutdown"
        state = mcp_server.RunState(run_id=rid, cwd=str(self.root), mode="read-only", config_mode="isolated",
                                    model=None, provider=None, effort=None, preset=None, prompt="check")
        mgr._runs[rid] = state
        mgr._persist_state(state, force=True)
        path = mgr._state_path(rid)
        flag = path.with_name("cancel.flag")
        for raw in (b"", b"{", b"{}", b"[]", b'{"actor":"user"}', b'{"reason":"  ","cancelled_at":true}',
                    b'{"reason":42,"cancelled_at":-1}', b'{"cancelled_at":1e999}'):
            with self.subTest(raw=raw):
                flag.write_bytes(raw)
                self.assertIsNone(mcp_server.codex_run.read_run_cancellation(path))
                self.assertFalse(mgr._apply_cancellation({}, rid))
                mgr._persist_state(state, force=True)
                self.assertEqual(state.status, "running")
                self.assertFalse(state.done_event.is_set())
        mgr.shutdown()
        saved = json.loads(path.read_text(encoding="utf-8"))
        committed = json.loads(flag.read_text(encoding="utf-8"))
        self.assertEqual((state.status, saved["status"], saved["cancel_actor"]), ("cancelled", "cancelled", "system"))
        self.assertEqual((state.error, state.finished_at), (committed["reason"], committed["cancelled_at"]))
        self.assertEqual((saved["error"], saved["finished_at"]), (state.error, state.finished_at))
        self.assertIn("shutting down", state.error)
        self.assertNotIn("by user", state.error)

    def test_owned_exec_cancel_preserves_first_flag_and_never_writes_or_stops_under_state_lock(self) -> None:
        mgr = self._new_manager()
        rid = "owned-stop"
        state = mcp_server.RunState(run_id=rid, cwd=str(self.root), mode="read-only", config_mode="isolated",
                                    model=None, provider=None, effort=None, preset=None, prompt="check")
        mgr._persist_state(state, force=True)
        state.process = mock.Mock(poll=mock.Mock(return_value=None))
        mgr._runs[rid] = state
        self.addCleanup(mgr._runs.pop, rid, None)
        mgr._write_cancel_flag(rid, "Stopped by parent agent. First.", state.started_at + 1,
                               actor="agent", reason_code="agent_stopped", cancel_reason="First.")
        file_depth = 0
        real_lock = mcp_server.codex_run.run_state_lock
        write = mcp_server.codex_catalog.atomic_write_text

        @contextmanager
        def checked_lock(*args, **kwargs):
            nonlocal file_depth
            self.assertFalse(state.lock._is_owned())
            with real_lock(*args, **kwargs):
                file_depth += 1
                try:
                    yield
                finally:
                    file_depth -= 1

        def checked_write(*args, **kwargs):
            self.assertFalse(state.lock._is_owned())
            return write(*args, **kwargs)

        def checked_stop(proc):
            self.assertIs(proc, state.process)
            self.assertFalse(state.lock._is_owned())
            self.assertEqual(file_depth, 0)

        with (mock.patch.object(mcp_server.codex_run, "run_state_lock", checked_lock),
              mock.patch.object(mcp_server.codex_catalog, "atomic_write_text", checked_write),
              mock.patch.object(mcp_server.codex_run, "terminate_process_tree", side_effect=checked_stop) as stop):
            result = mgr.cancel_run(rid, actor="user")
            stop.assert_called_once_with(state.process)
        self.assertEqual((result["cancel_actor"], result["reason_code"], result["cancel_reason"]),
                         ("agent", "agent_stopped", "First."))
        self.assertEqual(result["finished_at"], state.started_at + 1)
        self.assertEqual(result["error"], "Stopped by parent agent. First.")
        self.assertTrue(state.done_event.is_set())

    def test_force_stop_requires_authenticated_sidecar_fresh_confirmation_and_verified_owner(self) -> None:
        token = secrets.token_urlsafe(24)
        server = sidecar_server.SidecarHTTPServer(0, token, self.data)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        tool = "force_stop_broker"
        self.assertNotIn(tool, {item["name"] for item in mcp_server.TOOLS_DEF})
        self.assertIn("error", server.mcp_server.handle_request({"id": 1, "method": "tools/call", "params": {"name": tool}}))

        def post(args, *, auth=True):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                headers = {"Content-Type": "application/json"}
                if auth:
                    headers["x-sidecar-token"] = token
                conn.request("POST", "/api/tool", json.dumps({"name": tool, "arguments": args}), headers)
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200 if auth else 401)
                return json.loads(resp.read())["structuredContent"] if auth else None
            finally:
                conn.close()

        path = self.data / broker_storage.BROKER_INFO_FILE
        target = broker_storage.BrokerStopTarget(self.data, 999991, 123456, 17)
        metadata = {"pid": target.pid, "process_create_time": target.created, "owner_epoch": target.epoch,
                    "broker_script": str(SERVER_DIR / "runtime_broker.py"), "ipc_transport": broker_storage._IPC_TRANSPORT,
                    "ipc_endpoint": broker_storage._broker_endpoint(self.data, target.epoch)}
        (self.data / broker_storage.EPOCH_FILE).write_text(str(target.epoch), encoding="utf-8", newline="\n")
        confirm = {"confirm": True, "expected_owner_epoch": target.epoch}
        with (mock.patch.object(broker_storage.codex_process, "has_process_identity", return_value=True) as verify,
              mock.patch.object(broker_ipc, "stop_broker_process", side_effect=[False, True]) as stop):
            post(confirm, auth=False)
            verify.assert_not_called()
            for invalid in ({"pid": os.getpid()}, {"broker_script": "other.py"}, {"owner_epoch": 18},
                            {"ipc_endpoint": "foreign"}, {"process_create_time": None}):
                _write_json(path, {**metadata, **invalid})
                self.assertEqual(post({})["reason_code"], "broker_identity_unverified")
            _write_json(path, metadata)
            verify.return_value = False
            self.assertEqual(post({})["reason_code"], "broker_identity_unverified")
            verify.return_value = True
            self.assertIn("error", post({**confirm, "pid": target.pid}))
            self.assertIn("error", post({**confirm, "confirm": 1}))
            self.assertEqual(post(confirm)["reason_code"], "broker_confirmation_stale")
            self.assertEqual(post({})["expected_owner_epoch"], target.epoch)
            _write_json(path, {**metadata, "process_create_time": target.created + 1})
            self.assertEqual(post(confirm)["reason_code"], "broker_confirmation_stale")
            stop.assert_not_called()
            _write_json(path, metadata)
            self.assertEqual(post({})["reason_code"], "confirmation_required")
            self.assertEqual(post(confirm)["reason_code"], "broker_stop_unconfirmed")
            self.assertEqual(post(confirm)["reason_code"], "broker_confirmation_stale")
            self.assertFalse(post({})["broker_stopped"])
            result = post(confirm)
            self.assertTrue(result["ok"] and result["broker_stopped"])
            self.assertFalse(result["descendants_confirmed_stopped"])
            self.assertEqual(stop.call_args_list, [mock.call(target), mock.call(target)])

    def test_windows_force_stop_binds_pipe_owner_and_waits_for_same_process_handle(self) -> None:
        import ctypes as c
        from ctypes import wintypes as w

        target = broker_storage.BrokerStopTarget(self.data, 999991, 123456, 17)
        kernel = mock.Mock()
        kernel.CreateFileW.return_value = 111
        kernel.OpenProcess.return_value = 222
        kernel.WaitForSingleObject.side_effect = [258, 0]

        def pipe_owner(pipe, pid):
            self.assertEqual(pipe, 111)
            c.cast(pid, c.POINTER(w.DWORD))[0] = target.pid
            return True

        with (mock.patch.object(broker_ipc, "_win_ipc_api", return_value=(c, w, None, kernel, None)),
              mock.patch.object(broker_ipc.codex_process, "_windows_process_create_time", return_value=target.created) as created,
              mock.patch.object(broker_ipc, "broker_stop_target", return_value=target)):
            self.assertFalse(broker_ipc._stop_windows_broker(target))  # 未匹配管道所有者。
            kernel.OpenProcess.assert_not_called()
            kernel.GetNamedPipeServerProcessId.side_effect = pipe_owner
            created.return_value = target.created + 1
            self.assertFalse(broker_ipc._stop_windows_broker(target))
            kernel.TerminateProcess.assert_not_called()
            created.return_value = target.created
            self.assertFalse(broker_ipc._stop_windows_broker(target))  # 等待超时不可报告成功。
            self.assertTrue(broker_ipc._stop_windows_broker(target))
            self.assertEqual(kernel.TerminateProcess.call_args_list, [mock.call(222, 1)] * 2)
            self.assertEqual(kernel.WaitForSingleObject.call_args_list, [mock.call(222, 3000)] * 2)

    def test_dead_broker_metadata_is_cleaned_without_touching_epoch_or_live_broker(self) -> None:
        meta_path = self.data / "runtime-broker.json"
        token_path = self.data / "runtime-broker.token"
        epoch_path = self.data / "runtime-broker.epoch"
        _write_json(meta_path, {"pid": 999999, "transport": "named_pipe", "address": r"\\.\pipe\dead-test"})
        token_path.write_text("dead-token\n", encoding="utf-8")
        epoch_path.write_text("7\n", encoding="utf-8")

        # Dead PID: cleaned up safely while keeping epoch intact.
        with mock.patch.object(broker_storage, "is_broker_pid_alive", return_value=False):
            status, meta = broker_storage.broker_metadata_status(self.data)
        self.assertEqual(status, "dead")
        self.assertIsInstance(meta, dict)
        self.assertFalse(meta_path.exists())
        self.assertFalse(token_path.exists())
        self.assertEqual(epoch_path.read_text(encoding="utf-8").strip(), "7")

        # PID 可能复用；没有单例锁时不能单凭 PID 认定服务存活。
        _write_json(meta_path, {"pid": os.getpid()})
        self.assertEqual(broker_storage.broker_metadata_status(self.data)[0], "dead")
        self.assertFalse(meta_path.exists())
        lock = broker_storage.BrokerSingletonLock(self.data)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        _write_json(meta_path, {"pid": os.getpid(), "transport": "named_pipe", "address": r"\\.\pipe\live-test"})
        token_path.write_text("live-token\n", encoding="utf-8")
        with mock.patch.object(broker_storage, "is_broker_pid_alive", return_value=True):
            status_live, meta_live = broker_storage.broker_metadata_status(self.data)
        self.assertEqual(status_live, "alive")
        self.assertEqual(meta_live["pid"], os.getpid())
        self.assertTrue(meta_path.exists())
        self.assertTrue(token_path.exists())

        # Held BrokerSingletonLock prevents cleanup even if PID check returns False.
        with mock.patch.object(broker_storage, "is_broker_pid_alive", return_value=False):
            self.assertFalse(broker_storage.cleanup_stale_broker_metadata(self.data))
        self.assertTrue(meta_path.exists())

    def test_broker_client_does_not_open_dead_named_pipe(self) -> None:
        _write_json(self.data / "runtime-broker.json", {"pid": 999999, "transport": "named_pipe", "address": r"\\.\pipe\dead"})
        mgr = self._new_manager()
        with (
            mock.patch.object(broker_storage, "is_broker_pid_alive", return_value=False),
            mock.patch.object(runtime_broker, "RuntimeBrokerClient", side_effect=AssertionError("should not connect to dead broker")),
        ):
            self.assertIsNone(mgr._broker_client(start=False))
        self.assertFalse((self.data / "runtime-broker.json").exists())

    def test_broker_write_side_syncs_terminal_state_to_state_json(self) -> None:
        rid = "20261209-140001-writesync"
        run_dir = self.data / "runs" / rid
        started_at = time.time() - 35.0
        _write_json(run_dir / "state.json", {
            "run_id": rid, "thread_group_id": rid, "turn_index": 1,
            "status": "running", "backend": "broker", "started_at": started_at,
            "cwd": str(self.root), "mode": "read-only", "live_phase": "running",
            "in_flight_command": "pytest -q",
        })
        exec_rid = "20261209-140002-execsafe"
        _write_json(self.data / "runs" / exec_rid / "state.json", {
            "run_id": exec_rid, "thread_group_id": exec_rid, "turn_index": 1,
            "status": "running", "backend": "exec", "started_at": started_at,
        })

        broker = runtime_broker.RuntimeBroker(self.data, client_factory=lambda *a, **kw: _StubAppClient(**kw))
        self.addCleanup(broker.close)
        group = broker._group(rid)
        rec = {
            "run_id": rid, "group_id": rid, "status": "running", "thread_id": "019a1111-2222-7333-8444-555555555555",
            "turn_id": "turn-1", "started_at": started_at,
        }
        run = runtime_broker._Run(record=rec, run_dir=run_dir)
        group.save_run(rec)
        broker._runs[rid.casefold()] = run

        finished_at = started_at + 32.5
        broker._save_run(
            group, run,
            status="done",
            finished_at=finished_at,
            result={"status": "done", "summary": "Write-side sync succeeded", "changed_files": [], "verification": [], "risks": [], "next_steps": []},
            completed_commands=4,
        )
        disk_state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(disk_state["status"], "done")
        self.assertTrue(disk_state["ok"])
        self.assertAlmostEqual(disk_state["finished_at"], finished_at, places=2)
        self.assertAlmostEqual(disk_state["duration_sec"], 32.5, places=1)
        self.assertIsNone(disk_state["in_flight_command"])
        self.assertEqual(disk_state["live_phase"], "completed")
        self.assertEqual(disk_state["completed_commands"], 4)
        self.assertEqual(disk_state["session_id"], "019a1111-2222-7333-8444-555555555555")
        self.assertEqual(disk_state["work_digest"], "Write-side sync succeeded")

        # Non-broker state.json must never be mutated by broker writeback.
        exec_group = broker._group(exec_rid)
        exec_rec = {"run_id": exec_rid, "group_id": exec_rid, "status": "running", "started_at": started_at}
        exec_run = runtime_broker._Run(record=exec_rec)
        exec_group.save_run(exec_rec)
        broker._save_run(exec_group, exec_run, status="cancelled", finished_at=finished_at)
        exec_state = json.loads((self.data / "runs" / exec_rid / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(exec_state["status"], "running")

    def test_offline_read_syncs_already_terminal_broker_control_immediately(self) -> None:
        now = time.time()
        rid_cancel = "20261209-140101-cancel1"
        rid_done = "20261209-140102-done001"
        # Even when age is 1s, terminal broker-control must heal immediately (zero grace period).
        for rid, term_status, extra_ctrl in (
            (rid_cancel, "cancelled", {"reason_code": "interrupted", "finished_at": now - 0.5}),
            (rid_done, "done", {
                "finished_at": now - 0.5,
                "result": {"status": "done", "summary": "交接文档已整理完成", "changed_files": ["a.md"], "verification": [], "risks": [], "next_steps": []},
                "reverse_handoff": {"observed_files": ["a.md"]},
                "completed_commands": 6,
            }),
        ):
            _write_json(self.data / "runs" / rid / "state.json", {
                "run_id": rid, "thread_group_id": rid, "turn_index": 1,
                "status": "running", "backend": "broker", "cwd": str(self.root),
                "started_at": now - 10.0, "updated_at": now - 1.0,
            })
            _write_json(self.data / "broker-control" / f"{rid}.json", {
                "group_id": rid, "control_seq": 3, "head_run_id": rid,
                "runs": {rid: {
                    "run_id": rid, "group_id": rid, "status": term_status,
                    "thread_id": "019a1111-2222-7333-8444-555555555555",
                    "started_at": now - 10.0, **extra_ctrl,
                }},
                "events": [],
            })
        _write_json(self.data / "thread-groups.json", {
            rid_cancel: {"thread_group_id": rid_cancel, "head_run_id": rid_cancel, "turns": [rid_cancel], "status": "running", "persist": True},
            rid_done: {"thread_group_id": rid_done, "head_run_id": rid_done, "turns": [rid_done], "status": "running", "persist": True},
        })
        # Also drop a dead runtime-broker.json to mirror real crash residue.
        _write_json(self.data / "runtime-broker.json", {"pid": 999998, "transport": "named_pipe", "address": r"\\.\pipe\dead"})

        mgr = self._new_manager()
        with mock.patch.object(broker_storage, "is_broker_pid_alive", return_value=False):
            runs = {r["run_id"]: r for r in mgr.list_runs(_prune=False)}

        self.assertEqual(runs[rid_cancel]["status"], "cancelled")
        self.assertIsNotNone(runs[rid_cancel]["finished_at"])
        self.assertEqual(runs[rid_done]["status"], "done")
        self.assertEqual(runs[rid_done]["result"]["summary"], "交接文档已整理完成")
        self.assertEqual(runs[rid_done]["completed_commands"], 6)

        # Verify both state.json and thread-groups.json were healed on disk.
        self.assertEqual(json.loads((self.data / "runs" / rid_cancel / "state.json").read_text(encoding="utf-8"))["status"], "cancelled")
        self.assertEqual(json.loads((self.data / "runs" / rid_done / "state.json").read_text(encoding="utf-8"))["status"], "done")
        groups_disk = json.loads((self.data / "thread-groups.json").read_text(encoding="utf-8"))
        self.assertEqual(groups_disk[rid_cancel]["status"], "cancelled")
        self.assertEqual(groups_disk[rid_done]["status"], "done")
        self.assertFalse((self.data / "runtime-broker.json").exists())

    def test_offline_read_settles_stale_running_zombie_but_respects_startup_grace(self) -> None:
        now = time.time()
        rid_zombie = "20261209-140201-zombie1"
        rid_fresh = "20261209-140202-fresh01"
        sid = "019a1111-2222-7333-8444-555555555555"
        last_act = now - 300.0
        _write_json(self.data / "runs" / rid_zombie / "state.json", {
            "run_id": rid_zombie, "thread_group_id": rid_zombie, "turn_index": 1,
            "status": "running", "backend": "broker", "ephemeral_broker": False,
            "persist": True, "resumable": True, "session_id": sid,
            "cwd": str(self.root), "mode": "read-only",
            "started_at": now - 600.0, "updated_at": last_act,
        })
        _write_json(self.data / "broker-control" / f"{rid_zombie}.json", {
            "group_id": rid_zombie, "control_seq": 1, "head_run_id": rid_zombie,
            "runs": {rid_zombie: {
                "run_id": rid_zombie, "group_id": rid_zombie, "status": "running",
                "thread_id": sid, "started_at": now - 600.0, "last_activity_at": last_act,
            }},
            "events": [],
        })
        _write_json(self.data / "runs" / rid_fresh / "state.json", {
            "run_id": rid_fresh, "thread_group_id": rid_fresh, "turn_index": 1,
            "status": "running", "backend": "broker", "ephemeral_broker": False,
            "cwd": str(self.root), "mode": "read-only",
            "started_at": now - 2.0, "updated_at": now - 1.0,
        })
        _write_json(self.data / "runs" / rid_zombie / "launch-spec.json", {
            "version": 1, "run_id": rid_zombie, "thread_group_id": rid_zombie,
            "origin": "agent", "mode": "read-only", "config_mode": "isolated",
            "cwd": str(self.root), "persist": True, "persist_requested": True,
            "persist_effective": True, "codex_home_mode": "private", "home_id": "default",
            "contract": {"prompt": "inspect", "cwd": str(self.root), "mode": "read-only"},
            "effective": {"model": "gpt-5.4", "effort": "medium"},
        })
        _write_json(self.data / "thread-groups.json", {
            rid_zombie: {"thread_group_id": rid_zombie, "head_run_id": rid_zombie, "turns": [rid_zombie], "status": "running", "persist": True, "persist_effective": True, "codex_home_mode": "private", "home_id": "default", "session_id": sid},
            rid_fresh: {"thread_group_id": rid_fresh, "head_run_id": rid_fresh, "turns": [rid_fresh], "status": "running", "persist": True},
        })

        mgr = self._new_manager()
        with mock.patch.object(mgr, "_current_policy_matches", return_value=True):
            # 即便旧快照很久未变，也要先观察到连续 15 秒离线。
            self.assertIsNone(mgr._reconcile_offline_broker_run(mgr._load_persisted_state(rid_zombie)))
            mgr._first_offline_monotonic[rid_zombie] -= 16
            runs = {r["run_id"]: r for r in mgr.list_runs(_prune=False)}

        # Stale zombie (>15s) settles to resumable error at last_activity_at.
        z = runs[rid_zombie]
        self.assertEqual(z["status"], "error")
        self.assertEqual(z["transport_state"], "lost")
        self.assertAlmostEqual(z["finished_at"], last_act, places=1)
        self.assertIn("托管 Broker 进程已离线", z["error"])
        self.assertTrue(z["can_resume_next_turn"])

        z_state = json.loads((self.data / "runs" / rid_zombie / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(z_state["status"], "error")
        self.assertEqual(z_state["reason_code"], "broker_offline")
        self.assertEqual(mgr._get_summary(rid_zombie)["reason_code"], "broker_offline")
        self.assertAlmostEqual(z_state["finished_at"], last_act, places=1)
        z_ctrl = json.loads((self.data / "broker-control" / f"{rid_zombie}.json").read_text(encoding="utf-8"))
        self.assertEqual(z_ctrl["runs"][rid_zombie]["status"], "error")
        z_groups = json.loads((self.data / "thread-groups.json").read_text(encoding="utf-8"))
        self.assertEqual(z_groups[rid_zombie]["status"], "error")

        # Fresh run (<=15s grace period) is NOT prematurely settled.
        f = runs[rid_fresh]
        self.assertEqual(f["status"], "running")
        self.assertEqual(f["steer_unavailable_reason"], "实时通道已断开，暂不可实时插话")

        # Verify calling _reconcile_dead_persisted_run while holding _locked_groups() does not deadlock.
        rid_lock = "20261209-140203-lock001"
        _write_json(self.data / "runs" / rid_lock / "state.json", {
            "run_id": rid_lock, "thread_group_id": rid_lock, "turn_index": 1,
            "status": "running", "backend": "broker", "cwd": str(self.root),
            "started_at": now - 90.0, "updated_at": now - 60.0,
        })
        with mgr._locked_groups() as groups:
            groups[rid_lock] = {"thread_group_id": rid_lock, "head_run_id": rid_lock, "turns": [rid_lock], "status": "running", "persist": True}
            mgr._first_offline_monotonic[rid_lock] = time.monotonic() - 16
            reconciled = mgr._reconcile_dead_persisted_run(rid_lock, groups=groups)
            self.assertIsNotNone(reconciled)
            self.assertEqual(reconciled["status"], "error")
            self.assertEqual(groups[rid_lock]["status"], "error")

    def test_cancel_run_force_cancels_when_broker_offline_and_preserves_terminal_ledger(self) -> None:
        now = time.time()
        rid = "20261209-140301-stop001"
        _write_json(self.data / "runs" / rid / "state.json", {
            "run_id": rid, "thread_group_id": rid, "turn_index": 1,
            "status": "running", "backend": "broker", "cwd": str(self.root),
            "started_at": now - 3.0, "updated_at": now - 1.0,
        })
        _write_json(self.data / "broker-control" / f"{rid}.json", {
            "group_id": rid, "control_seq": 2, "head_run_id": rid,
            "runs": {rid: {"run_id": rid, "group_id": rid, "status": "running", "turn_id": "turn-9"}},
            "events": [],
        })
        _write_json(self.data / "thread-groups.json", {
            rid: {"thread_group_id": rid, "head_run_id": rid, "turns": [rid], "status": "running", "persist": True},
        })

        mgr = self._new_manager()
        res = mgr.cancel_run(rid)
        self.assertEqual(res["status"], "cancelled")
        self.assertTrue((self.data / "runs" / rid / "cancel.flag").is_file())
        self.assertEqual(json.loads((self.data / "runs" / rid / "state.json").read_text(encoding="utf-8"))["status"], "cancelled")
        ctrl = json.loads((self.data / "broker-control" / f"{rid}.json").read_text(encoding="utf-8"))
        self.assertEqual(ctrl["runs"][rid]["status"], "cancelled")
        self.assertEqual(ctrl["events"][-1]["kind"], "interrupt")
        self.assertEqual(ctrl["events"][-1]["disposition"], "accepted")
        self.assertEqual(json.loads((self.data / "thread-groups.json").read_text(encoding="utf-8"))[rid]["status"], "cancelled")

        # If broker-control already recorded done, offline cancel_run must sync done rather than clobbering it.
        rid_done = "20261209-140302-done002"
        _write_json(self.data / "runs" / rid_done / "state.json", {
            "run_id": rid_done, "thread_group_id": rid_done, "turn_index": 1,
            "status": "running", "backend": "broker", "cwd": str(self.root),
            "started_at": now - 5.0,
        })
        _write_json(self.data / "broker-control" / f"{rid_done}.json", {
            "group_id": rid_done, "control_seq": 1, "head_run_id": rid_done,
            "runs": {rid_done: {"run_id": rid_done, "group_id": rid_done, "status": "done", "finished_at": now - 1.0}},
            "events": [],
        })
        res_done = mgr.cancel_run(rid_done)
        self.assertEqual(res_done["status"], "done")
        self.assertFalse((self.data / "runs" / rid_done / "cancel.flag").exists())

    def test_sidecar_restart_tool_and_deterministic_port_bound_session(self) -> None:
        token = "sidecar-test-token-123"
        server_a = sidecar_server.SidecarHTTPServer(0, token, self.data)
        self.addCleanup(server_a.server_close)
        port_a = server_a.server_address[1]
        session_a1 = server_a.session

        server_b = sidecar_server.SidecarHTTPServer(0, token, self.data)
        self.addCleanup(server_b.server_close)
        self.assertNotEqual(server_b.server_address[1], port_a)
        self.assertNotEqual(server_b.session, session_a1)

        thread = threading.Thread(target=server_a.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server_a.shutdown)

        def post_tool(payload: dict, *, auth: str | None = token, origin: str | None = None) -> tuple[int, bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", port_a, timeout=3)
            try:
                headers = {"Content-Type": "application/json", "Origin": origin or f"http://127.0.0.1:{port_a}"}
                if auth is not None:
                    headers["Authorization"] = f"Bearer {auth}"
                conn.request("POST", "/api/tool", body=json.dumps(payload).encode("utf-8"), headers=headers)
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        # Unauthenticated rejected with 401; untrusted origin rejected with 403.
        self.assertEqual(post_tool({"name": "restart_sidecar", "arguments": {}}, auth=None)[0], 401)
        self.assertEqual(post_tool({"name": "restart_sidecar", "arguments": {}}, origin="https://evil.example")[0], 403)
        # Non-empty arguments rejected as tool error.
        code_bad, body_bad = post_tool({"name": "restart_sidecar", "arguments": {"force": True}})
        self.assertEqual(code_bad, 200)
        self.assertTrue(json.loads(body_bad)["isError"])

        with mock.patch.object(server_a.manager, "detach_ui", wraps=server_a.manager.detach_ui) as detach_spy:
            code, body = post_tool({"name": "restart_sidecar", "arguments": {}})
            self.assertEqual(code, 200, body)
            parsed = json.loads(body)
            self.assertFalse(parsed["isError"])
            self.assertEqual(parsed["structuredContent"], {"ok": True, "restarting": True, "exit_code": 75})
            self.assertTrue(server_a.stopped.wait(timeout=2.0))
            self.assertEqual(server_a.requested_exit_code, 75)
            detach_spy.assert_not_called()
            server_a.shutdown()
            server_a.server_close()
            detach_spy.assert_called_once_with()

        # Re-binding the exact same port with the same token produces the exact same session ID.
        server_a2 = sidecar_server.SidecarHTTPServer(port_a, token, self.data)
        self.addCleanup(server_a2.server_close)
        self.assertEqual(server_a2.session, session_a1)

    def test_non_broker_running_tasks_report_clear_channel_reason(self) -> None:
        self.assertIn("add_dir", codex_broker_telemetry.format_steer_unavailable_reason({"status": "running", "backend": "exec", "add_dir": ["x"]}))
        self.assertIn("原生 Git 速审", codex_broker_telemetry.format_steer_unavailable_reason({"status": "running", "backend": "exec", "review_target": "uncommitted"}))
        self.assertIn("联网检索", codex_broker_telemetry.format_steer_unavailable_reason({"status": "running", "backend": "exec", "search": True}))
        self.assertIn("标准执行通道", codex_broker_telemetry.format_steer_unavailable_reason({"status": "running", "backend": "exec"}))

        state = mcp_server.RunState(
            run_id="20261209-140401-exec1", cwd=str(self.root), mode="read-only", config_mode="isolated",
            model=None, provider=None, effort=None, preset=None, prompt="inspect", status="running",
            backend="exec", add_dir=(str(self.root),),
        )
        summary = state.to_summary_dict()
        self.assertIn("add_dir", summary["steer_unavailable_reason"])
        self.assertNotIn("连接已断开", summary["steer_unavailable_reason"])

        mgr = self._new_manager()
        persisted = mgr._normalize_persisted_state({
            "run_id": "20261209-140402-exec2", "status": "running", "backend": "exec",
            "started_at": time.time(), "cwd": str(self.root),
        }, "20261209-140402-exec2")
        self.assertIn("标准执行通道", persisted["steer_unavailable_reason"])
        self.assertNotIn("通道已断开", persisted["steer_unavailable_reason"])

        # 退出码为零不等于结构化交接成功；后端错误不可被自然语言正文抹平。
        attention = mcp_server.RunManager.summarize_attention_runs([
            {
                "run_id": "r-schema-ok", "status": "error", "exit_code": 0, "result": None,
                "handoff_failure_reason": "missing_structured_handoff",
                "last_agent_message": "完整自然语言回复", "error": "missing_structured_handoff",
            },
            {
                "run_id": "r-real-err", "status": "error", "exit_code": 1, "result": None,
                "error": "real crash",
            },
        ])
        self.assertCountEqual([item["run_id"] for item in attention], ["r-real-err", "r-schema-ok"])
        self.assertEqual([item["kind"] for item in attention], ["error", "error"])


if __name__ == "__main__":
    unittest.main()
