"""Broker contract tests: loopback IPC and a deterministic local stdio peer only."""
from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "plugin" / "agy-codex" / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import runtime_broker as rb
import broker_ipc
import broker_storage
from codex_app_server_client import AppServerError, AppServerPool
from codex_catalog import ensure_private_codex_home_with_receipt
from codex_handoff import stage_handoff_batch
from runtime_broker import (BrokerSingletonLock, GroupControlLedger, RuntimeBroker, RuntimeBrokerClient,
                             RuntimeBrokerServer, _sanitize_control_preview)


class _WriterTrackingClient:
    active_writers: dict[str, "_WriterTrackingClient"] = {}
    next_thread = 1
    next_turn = 1

    def __init__(self, *, fail_resume_count: int = 0, **kwargs):
        self._closed = False
        self._disconnected = False
        self._broker_initialized = False
        self._last_used = time.monotonic()
        self.fail_resume_count = fail_resume_count
        self.resume_calls = 0
        self.thread_id: str | None = None

    @property
    def last_used(self):
        return self._last_used

    def initialize(self):
        return {}

    def close(self):
        self._closed = True
        self._disconnected = True
        for thread_id, owner in list(self.active_writers.items()):
            if owner is self:
                self.active_writers.pop(thread_id, None)

    def thread_start(self, *, cwd, **kwargs):
        self.thread_id = f"writer-thread-{self.next_thread}"
        type(self).next_thread += 1
        self.active_writers[self.thread_id] = self
        return {"thread": {"id": self.thread_id, "turns": []}}

    def thread_resume(self, thread_id, *, cwd, **kwargs):
        self.resume_calls += 1
        if self.fail_resume_count:
            self.fail_resume_count -= 1
            raise AppServerError(
                f"rpc_error (code=-32600): thread {thread_id} already has an active writer",
                code=-32600, reason_code="rpc_error",
            )
        owner = self.active_writers.get(thread_id)
        if owner is not None and owner is not self:
            raise AppServerError(
                f"rpc_error (code=-32600): thread {thread_id} already has an active writer",
                code=-32600, reason_code="rpc_error",
            )
        self.thread_id = thread_id
        self.active_writers[thread_id] = self
        return {"thread": {"id": thread_id, "turns": []}}

    def turn_start(self, thread_id, inputs, **kwargs):
        turn_id = f"turn-{thread_id}-{self.next_turn}"
        type(self).next_turn += 1
        return {"turn": {"id": turn_id, "status": "inProgress"}}

    def stderr_tail(self, limit=16):
        return []


FAKE = r'''
import json, os, sys, uuid
from pathlib import Path
journal = Path(sys.argv[1]) / ("wire-%s.jsonl" % os.getpid())
thread_id = str(uuid.uuid4())
turn_id = None
status = None
count = 0
held = {}
hold = sys.argv[2] if len(sys.argv) > 2 else None

def emit(**message):
    sys.stdout.write(json.dumps({"jsonrpc":"2.0", **message}) + "\n")
    sys.stdout.flush()

def note(method, **params):
    emit(method=method, params={"threadId": thread_id, **params})

for line in sys.stdin:
    message = json.loads(line)
    with journal.open("a", encoding="utf-8") as f:
        f.write(json.dumps(message) + "\n")
    method, rpc = message.get("method"), message.get("id")
    params = message.get("params", {})
    result = {}
    if method in ("thread/start", "thread/resume", "thread/fork"):
        if hold in ("stale", "empty"):
            thread_id = params["threadId"]
        result = {"thread": {"id":thread_id}}
        if hold in ("stale", "empty"):
            result["thread"]["turns"] = [{"id":"historical", "status":"completed"}]
        if hold == "observe":
            result.update(model="reported", reasoningEffort="high")
    elif method == "thread/read":
        req_tid = params.get("threadId") or thread_id
        entries = [{"id":turn_id, "status":status}] if params.get("includeTurns") is True and turn_id and req_tid == thread_id else []
        if hold in ("stale", "empty"):
            entries = [{"id":"historical", "status":"completed"}, {"id":"", "status":"inProgress"}]
        result = {"thread": {"id":req_tid, "turns":entries}}
    elif method == "turn/start":
        count += 1
        turn_id, status = "turn-%s" % count, "inProgress"
        if hold in ("stale", "empty"):
            turn_id = "historical" if hold == "stale" else ""
            note("turn/completed", turn={"id":turn_id, "status":"completed"})
        result = {"turn": {"id":turn_id, "status":status}}
    elif method == "turn/steer":
        if params.get("expectedTurnId") != turn_id or params.get("threadId") != thread_id or status != "inProgress":
            emit(id=rpc, error={"code":-32001, "message":"stale turn"})
            continue
        result = {"turnId":turn_id}
    elif method == "turn/interrupt":
        if (params.get("threadId"), params.get("turnId")) != (thread_id, turn_id):
            emit(id=rpc, error={"code":-32001, "message":"not this turn"})
            continue
    elif method == "test/hold":
        hold = params["method"]
    elif method == "test/release":
        pending_rpc, pending_result = held.pop(params["method"])
        emit(id=pending_rpc, result=pending_result)
    elif method == "test/complete":
        status = params.get("status", "completed")
        items = [{"type": "agentMessage", "text": params["final"]}] if "final" in params else []
        note("turn/completed", turn={"id": turn_id, "status": status, "items": items, "error": params.get("error")})
    elif method == "test/complete_and_exit":
        note("item/agentMessage/delta", turnId=turn_id, delta="preview")
        note("turn/completed", turn={"id":turn_id, "status":"completed", "items":[{"type":"agentMessage", "text":"final"}]})
        sys.exit(0)
    elif method == "test/question":
        emit(id=params.get("rpc", "server-rpc-1"), method="item/tool/requestUserInput", params={
            "threadId":thread_id, "turnId":turn_id, "itemId":"item-1",
            "questions":params.get("questions", [{"id":"q1", "header":"Decision", "question":"Which option?"}]),
        })
    elif method == "test/context":
        note("codex/event/turn_context", turnId=turn_id, msg={"model":"measured", "effort":"medium"})
    elif method == "test/diffs":
        note("turn/diff/updated", turnId=turn_id, diff="first")
        note("turn/diff/updated", turnId=turn_id, diff="replacement")
    elif method == "test/command":
        note("item/started", turnId=turn_id, item={"id":"cmd-1", "type":"commandExecution", "command":["sh", "-c", "echo AWS_SECRET_ACCESS_KEY=secret-value"], "status":"in_progress"})
        note("item/completed", turnId=turn_id, item={"id":"cmd-1", "type":"commandExecution", "command":"echo AWS_SECRET_ACCESS_KEY=secret-value", "status":"completed", "exitCode":0, "aggregatedOutput":"AWS_SECRET_ACCESS_KEY=secret-value"})
    elif method is None:
        continue
    if hold == method:
        held[method] = (rpc, result)
        hold = None
        continue
    emit(id=rpc, result=result)
'''


def wire(log_dir: Path, method: str | None = None) -> list[dict]:
    out = []
    for path in log_dir.glob("wire-*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("method") == method:
                out.append(message)
    return out


def eventually(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if value := condition():
            return value
        time.sleep(0.01)
    raise AssertionError("condition not observed before deadline")


class BrokerRegressionTests(unittest.TestCase):
    def test_metadata_uses_lock_not_reused_pid_and_cleans_damaged_endpoints(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            meta = root / rb.BROKER_INFO_FILE
            token = root / rb.TOKEN_FILE
            with BrokerSingletonLock(root) as owner:
                published = owner.publish("local", ui_attached=False)
                self.assertEqual(rb.broker_metadata_status(root), ("alive", published))
                published["process_create_time"] = 1
                meta.write_text(json.dumps(published), encoding="utf-8")
                with mock.patch.object(broker_storage.codex_process, "process_identity_status", return_value="reused"):
                    self.assertEqual(rb.broker_metadata_status(root)[0], "invalid")
                self.assertFalse(rb.cleanup_stale_broker_metadata(root))
                self.assertTrue(meta.exists() and token.exists())
            meta.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
            self.assertEqual(rb.broker_metadata_status(root)[0], "dead")
            self.assertFalse(meta.exists())
            meta.write_bytes(bytes([255]))
            token.write_bytes(b"orphan")
            self.assertTrue(rb.cleanup_stale_broker_metadata(root))
            self.assertFalse(meta.exists() or token.exists())
            self.assertTrue((root / rb.EPOCH_FILE).exists())

    def test_windows_timeout_retries_between_io_calls_but_never_cancels_closed_handle(self):
        import ctypes
        kernel = mock.Mock()
        kernel.CreateFileW.return_value = 123
        repeated = threading.Event()
        calls = []

        def cancel(handle, _):
            calls.append((handle, kernel.CloseHandle.called))
            if len(calls) == 2:
                repeated.set()

        def wait_for_cancel(*_):
            self.assertTrue(repeated.wait(2))
            raise OSError("cancelled read")

        kernel.CancelIoEx.side_effect = cancel
        with (mock.patch.object(broker_ipc, "_win_ipc_api", return_value=(ctypes, None, None, kernel, None)),
              mock.patch.object(broker_ipc, "_win_pipe_write_all"),
              mock.patch.object(broker_ipc, "_win_pipe_read_exact", side_effect=wait_for_cancel)):
            with self.assertRaises(TimeoutError):
                broker_ipc._win_pipe_call("fixture", b"hello", 0.05)
        kernel.CloseHandle.assert_called_once_with(123)
        time.sleep(0.05)
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(set(calls), {(123, False)})

    def test_matching_broker_is_reused_and_attaches_ui_once(self):
        client = mock.Mock(server_version="1.8.0", server_commit="a" * 40)
        with (
            mock.patch.object(rb, "_directory", return_value=Path("data")),
            mock.patch.object(rb, "_disk_install_identity", return_value=("1.8.0", "A" * 40)),
            mock.patch.object(rb, "RuntimeBrokerClient", return_value=client),
            mock.patch.object(rb.subprocess, "Popen") as spawn,
        ):
            self.assertIs(rb.start_or_connect_broker("data", enable_ui=True), client)
        spawn.assert_not_called()
        client.shutdown_if_idle.assert_not_called()
        client.attach_ui.assert_called_once_with()

    def test_activity_redaction_scrubs_paths_opaque_tokens_and_attachment_labels(self):
        text = r'''Review "C:\private\has spaces\notes.txt" source:/home/secret/notes file:///private/notes \host\share\notes'''
        token = "abCD12_-" * 4
        secret = "configured-secret"
        scrubbed = rb._redact_control_activity_text(
            f"{text} {token} {secret} reply_token=short-secret " + "a " * 1100, secrets=(secret,),
        )
        self.assertEqual(len(scrubbed), 2048)
        self.assertTrue(scrubbed.startswith("Review <path> source:<path> <path> <path>"))
        for forbidden in (token, secret, "short-secret", "has spaces", "/home/secret", "\\host\\share"):
            self.assertNotIn(forbidden, scrubbed)
        readable = rb._redact_control_activity_text(
            "Check test_accepted_controls_publish_sanitized_activity_once for 56ab975e-19ae-4cf3-8d8f-bc09aba57199"
        )
        self.assertIn("test_accepted_controls_publish_sanitized_activity_once", readable)
        self.assertIn("56ab975e-19ae-4cf3-8d8f-bc09aba57199", readable)
        self.assertEqual(rb._control_attachment_labels([r"C:\path\notes.md", "artifact:report", f"dir/{secret}.md"],
                                                       secrets=(secret,)), ["notes.md", "artifact:report", "<redacted>"])
        self.assertEqual(len(rb._control_attachment_labels(["f.txt"] * 9)), 8)

    def test_reconcile_uses_temporary_reader_after_disconnect_or_dead_client(self):
        for callback_delivered in (True, False):
            with self.subTest(callback_delivered=callback_delivered):
                group = mock.Mock(lock=threading.RLock(), head_run_id="run1")
                dead = mock.Mock(_closed=True)
                dead.thread_read.side_effect = AssertionError("dead client reused")
                temp = mock.Mock()
                temp.thread_read.return_value = {"thread": {"id": "thread1", "turns": [
                    {"id": "turn1", "status": "completed"},
                ]}}
                run = rb._Run({"run_id": "run1", "group_id": "group1", "status": "running",
                               "thread_id": "thread1", "turn_id": "turn1"},
                              client=dead, cwd=Path("work"), transport="attached", leased=True)
                broker = RuntimeBroker.__new__(RuntimeBroker)
                broker._closing = broker._require_private_home = False
                broker.pool = mock.Mock(client_factory=mock.Mock(return_value=temp), _client_alive=AppServerPool._client_alive)
                broker._run = mock.Mock(return_value=run)
                broker._group = mock.Mock(return_value=group)
                broker._notify = mock.Mock()
                broker._prepare_complete = mock.Mock(return_value={})
                broker._collect_reverse = mock.Mock(return_value=None)
                broker._finish_complete = mock.Mock()
                broker._view = mock.Mock(return_value={})
                if callback_delivered:
                    broker._on_disconnect(group, {"client": dead})
                    self.assertIsNone(run.client)
                broker.reconcile_run("run1", cmd=["fake"], env={})
                self.assertIsNone(run.client)
                self.assertEqual(run.transport, "lost")
                broker.pool.release_lease.assert_called_once()
                temp.thread_read.assert_called_once_with("thread1", include_turns=True)
                temp.close.assert_called_once_with()
                broker._finish_complete.assert_called_once()

class BrokerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix=".test-runtime-broker-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        self.cmd = [sys.executable, "-u", "-c", FAKE, str(self.root)]
        home, _ = ensure_private_codex_home_with_receipt(self.data, self.root / "personal-home")
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", CODEX_HOME=str(home))
        self.launch = {"cwd": self.cwd, "cmd": self.cmd, "env": self.env}

    def broker(self, **opts):
        broker = RuntimeBroker(self.data, **opts)
        self.addCleanup(broker.close)
        return broker

    def server(self, **opts):
        server = RuntimeBrokerServer(self.data, **opts)
        self.addCleanup(server.close)
        return server.start()

    def start(self, broker, group="group1", run="run1"):
        result = broker.start_managed_turn(group, run_id=run, prompt="initial", **self.launch)
        self.assertEqual(result.get("status"), "running", result)
        return result

    def steer(self, broker, run, **options):
        fields = {"run_id": run["run_id"], "expected_turn_id": run["turn_id"], "prompt": "more context",
                  "actor": "agent", "request_id": "request1", "expected_control_seq": run["control_seq"]}
        return broker.steer_turn(run["group_id"], **{**fields, **options})

    def peer(self, broker, run):
        return broker._run(run["run_id"]).client

    def process(self, code, *args):
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(SERVER), *map(str, args)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT)
        self.addCleanup(self.stop_process, proc)
        return proc

    @staticmethod
    def stop_process(proc):
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)

    def test_restore_isolates_bad_ledgers_and_settles_ownerless_starters_before_handoff(self):
        ledger = GroupControlLedger(self.data, "healthy")
        ledger.save_run({"group_id": "healthy", "run_id": "orphan", "status": "starting",
                         "thread_id": None, "turn_id": None}, head=True)
        cancelled = GroupControlLedger(self.data, "stopping")
        cancelled.save_run({"group_id": "stopping", "run_id": "cancelled", "status": "starting",
                            "thread_id": "orphan-thread", "turn_id": None,
                            "cancel_actor": "agent", "reason_code": "agent_stopped"}, head=True)
        other = GroupControlLedger(self.data, "other")
        other.save_run({"group_id": "other", "run_id": "pending", "status": "starting",
                        "thread_id": "orphan-thread", "turn_id": None, "started_at": time.time() - 45}, head=True)
        for idx, bad in enumerate((b"{", b"[]", b"{}", bytes([255]), b'{"x":NaN}')):
            (ledger.path.parent / f"bad{idx}.json").write_bytes(bad)
        partial = GroupControlLedger(self.data, "damaged")
        partial.save_run({"group_id": "damaged", "run_id": "valid", "status": "running",
                          "thread_id": "thread", "turn_id": "turn"}, head=True)
        partial.save_run({"group_id": "damaged", "run_id": "wrong"})
        server = self.server()
        with RuntimeBrokerClient(self.data) as client:
            self.assertEqual(client.get_run("valid")["reason_code"], "run_not_found")
            self.assertEqual(client.get_run("orphan")["reason_code"], "delivery_unknown")
            self.assertEqual(client.get_run("orphan")["status"], "error")
            self.assertEqual(client.get_run("cancelled")["reason_code"], "agent_stopped")
            ping = client.ping()
            self.assertEqual((ping["active_runs"], ping["starting"], ping["lost"], ping["interrupting"],
                              ping["lease_count"]), (1, 1, 1, 0, 0))
            self.assertGreaterEqual(ping["oldest_active_age_sec"], 45)
            self.assertEqual(client.interrupt_turn("pending")["status"], "cancelled")
            self.assertTrue(client.shutdown_if_idle()["shutdown"])
        server.join()
        self.assertEqual(GroupControlLedger(self.data, "healthy").runs()[0]["status"], "error")

    def test_stale_or_empty_start_notification_ack_and_readback_are_rejected_even_after_restart(self):
        for mode in ("stale", "empty"):
            with self.subTest(mode=mode):
                directory = self.root / ("data-" + mode)
                launch = {**self.launch, "cmd": [*self.cmd, mode]}
                home, _ = ensure_private_codex_home_with_receipt(directory, self.root / "personal-home")
                launch["env"] = dict(self.env, CODEX_HOME=str(home))
                with RuntimeBroker(directory) as broker:
                    run = broker.start_managed_turn("group", run_id="run", thread_id="thread", prompt="next", **launch)
                    self.assertEqual((run["status"], run["reason_code"]), ("starting", "delivery_unknown"))
                    self.assertIsNone(run["turn_id"])
                    self.assertFalse(broker._run("run").starter_active)
                with RuntimeBroker(directory) as successor:
                    self.assertEqual(successor._run("run").prior_turn_ids, {"historical"})
                    view = successor.reconcile_run("run", cmd=launch["cmd"], env=launch["env"])
                    self.assertEqual(view["status"], "error")
                    self.assertIsNone(view["turn_id"])

    def test_legacy_starting_ledger_never_adopts_previous_completed_turn(self):
        ledger = GroupControlLedger(self.data, "group")
        ledger.save_run({"group_id": "group", "run_id": "old", "status": "done",
                         "thread_id": "thread", "turn_id": "historical"})
        ledger.save_run({"group_id": "group", "run_id": "new", "status": "starting",
                         "thread_id": "thread", "turn_id": None, "cwd": str(self.cwd)}, head=True)
        broker = self.broker()
        run = broker.reconcile_run("new", cmd=[*self.cmd, "stale"], env=self.env)
        self.assertEqual((run["status"], run["turn_id"]), ("error", None))
        self.assertEqual(broker.get_run("old")["status"], "done")

    def test_disconnect_during_start_never_attaches_a_missing_client_or_issues_late_turn(self):
        broker = self.broker()
        for method in ("thread/start", "turn/start"):
            run_id = method.split("/")[0]
            with self.subTest(method=method), concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
                start = workers.submit(broker.start_managed_turn, run_id, run_id=run_id, prompt="hello",
                                       cmd=[*self.cmd, method], cwd=self.cwd, env=self.env)
                eventually(lambda: wire(self.root, method))
                peer = broker._run(run_id).client
                try:
                    broker._on_disconnect(broker._group(run_id), {"client": peer})
                    self.assertEqual(broker.forget_group(run_id)["reason_code"], "group_active")
                finally:
                    peer.request("test/release", {"method": method})
                view = start.result(timeout=3)
                self.assertEqual(view["transport"], "lost")
                self.assertIsNone(broker._run(run_id).client)
                if method == "thread/start":
                    self.assertFalse(wire(self.root, "turn/start"))
                    self.assertEqual(view["status"], "error")
                else:
                    self.assertEqual(view["reason_code"], "delivery_unknown")
                    self.assertEqual(broker.interrupt_turn(run_id)["status"], "cancelled")

    def test_timeout_readback_preserves_cancel_and_interrupt_retry_is_exclusive(self):
        broker = self.broker()
        real_start = rb.AppServerClient.turn_start
        real_interrupt = rb.AppServerClient.turn_interrupt
        entered, release = threading.Event(), threading.Event()

        def lose_start(peer, *args, **kwargs):
            real_start(peer, *args, **kwargs)
            broker.interrupt_turn("run", actor="agent")
            raise AppServerError("lost start response", reason_code="timeout")

        def lose_interrupt(peer, *args):
            real_interrupt(peer, *args)
            entered.set()
            release.wait(5)
            raise AppServerError("lost interrupt response", reason_code="timeout")

        with (mock.patch.object(rb.AppServerClient, "turn_start", lose_start),
              mock.patch.object(rb.AppServerClient, "turn_interrupt", lose_interrupt),
              concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers):
            future = workers.submit(broker.start_managed_turn, "group", run_id="run", prompt="hi", **self.launch)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(broker.interrupt_turn("run")["status"], "interrupting")
                self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)
            finally:
                release.set()
            self.assertEqual(future.result(timeout=3)["reason_code"], "timeout")
        retried = broker.interrupt_turn("run")
        self.assertEqual(retried["reason_code"], "agent_stopped")
        self.assertEqual(len(wire(self.root, "turn/interrupt")), 2)
        self.peer(broker, retried).request("test/complete", {"status": "interrupted"})
        self.assertEqual(broker.wait_for_events(["run"], timeout=3)["runs"][0]["cancel_actor"], "agent")

    def test_completing_blocks_interrupt_questions_and_forget_then_evicts_writer(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        entered, release = threading.Event(), threading.Event()
        original = broker._resolve_completion

        def blocked(prepared):
            entered.set()
            release.wait(5)
            return original(prepared)

        with mock.patch.object(broker, "_resolve_completion", side_effect=blocked):
            peer.request("test/complete", {"final": "finished"})
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(broker.register_pending_question(
                    "group1", run_id="run1", turn_id=run["turn_id"], rpc_id=5, questions=[{"id": "late"}]))
                broker.interrupt_turn("run1")
                self.assertFalse(wire(self.root, "turn/interrupt"))
                self.assertEqual(broker.forget_group("group1")["reason_code"], "group_active")
            finally:
                release.set()
            self.assertEqual(broker.wait_for_events(["run1"], timeout=3)["runs"][0]["status"], "done")
        self.assertTrue(broker.forget_group("group1")["deleted"])
        self.assertEqual(len(broker.pool), 0)
        self.assertFalse(broker._key_owners)
        self.assertIsNotNone(peer.process.poll())

    def test_idle_timer_uses_wire_activity_and_observed_comes_only_from_responses(self):
        server = self.server()
        with RuntimeBrokerClient(self.data) as client:
            run = client.start_managed_turn("group", run_id="run", prompt="hi", idle_timeout_sec=1,
                                            timeout_sec=10, turn_options={"model": "requested", "effort": "low"},
                                            **self.launch)
            self.assertEqual(run["observed"], {"model": None, "effort": None})
            peer = self.peer(server.broker, run)
            first_timer = server.broker._run("run").timeout_timer
            time.sleep(0.45)
            peer.request("test/context", {})
            measured = {"model": "measured", "effort": "medium"}
            eventually(lambda: client.get_run("run")["observed"] == measured)
            eventually(lambda: server.broker._run("run").timeout_timer is not first_timer)
            self.assertFalse(wire(self.root, "turn/interrupt"))
            eventually(lambda: wire(self.root, "turn/interrupt"))
            peer.request("test/complete", {"status": "interrupted"})
            done = client.wait_for_events(["run"], timeout=3)["runs"][0]
            self.assertEqual((done["status"], done["cancel_actor"], done["reason_code"]),
                             ("cancelled", "timeout", "idle_timeout"))
            self.assertEqual(done["observed"], measured)
            ledger = GroupControlLedger(self.data, "group")
            self.assertEqual(ledger.runs()[0]["observed"], measured)
            self.assertEqual(ledger.events_after(0)["control_events"][0]["reason_code"], "idle_timeout")
            reported = client.start_managed_turn("second", run_id="next", prompt="hi", cmd=[*self.cmd, "observe"],
                                                  cwd=self.cwd, env=self.env)
            self.assertEqual(reported["observed"], {"model": "reported", "effort": "high"})

    def test_ipc_fork_pins_source_turn_and_uses_new_thread(self):
        server = self.server()
        with RuntimeBrokerClient(self.data) as client:
            source = self.start(client)
            self.peer(server.broker, source).request("test/complete", {})
            self.assertEqual(client.wait_for_events(["run1"], timeout=3)["wake_reason"], "terminal")
            result = client.start_managed_turn("fork-group", run_id="fork-run", **self.launch,
                                               fork_from_thread_id=source["thread_id"], fork_last_turn_id=source["turn_id"],
                                               thread_options={"sandbox": "read-only"})
            self.assertNotEqual(result["thread_id"], source["thread_id"])
            self.assertEqual(wire(self.root, "thread/fork")[0]["params"],
                             {"threadId": source["thread_id"], "lastTurnId": source["turn_id"],
                              "cwd": str(self.cwd), "sandbox": "read-only"})

    def test_initial_handoff_counters_and_terminal_projections(self):
        broker = self.broker()
        image = self.cwd / "ref.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\ninitial")
        target = self.data / "runs" / "init-batch"
        initial = stage_handoff_batch(target, 1, cwd=self.cwd, images=["ref.png"])
        run = broker.start_managed_turn("batch-group", run_id="init-batch", **self.launch,
                                       initial_handoff_batch_seq=1, initial_handoff_bytes=initial["total_run_bytes"],
                                       turn_options={"output_schema": {}})
        updated = self.steer(broker, run, images=["ref.png"])
        self.assertEqual(updated["disposition"], "accepted")
        self.assertTrue((target / "handoff" / "002" / "img_01.png").exists())
        self.assertEqual(broker.get_run(run["run_id"])["staged_bytes"], initial["total_run_bytes"] * 2)
        final = {"status": "partial", "summary": "First observation", "changed_files": ["src/example.py"],
                 "verification": [], "risks": [], "next_steps": []}
        self.peer(broker, run).request("test/complete", {"final": json.dumps(final)})
        view = broker.wait_for_events([run["run_id"]], timeout=3)["runs"][0]
        self.assertEqual(view["status"], "partial")
        self.assertEqual(view["result"], final)
        self.assertEqual(view["reverse_handoff"]["source"], "model_reported")
        self.assertEqual(json.loads(view["last_agent_message"]), final)
        run = broker.start_managed_turn("quota-group", run_id="quota-run", **self.launch,
                                       initial_handoff_batch_seq=1, initial_handoff_bytes=20 * 1024 * 1024)
        self.assertEqual(self.steer(broker, run, images=["ref.png"])["reason_code"], "invalid_handoff")
        self.assertEqual(broker.get_run("quota-run")["staged_bytes"], 20 * 1024 * 1024)

    def test_concurrent_os_election_and_owner_epoch(self):
        code = '''
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from runtime_broker import BrokerSingletonLock
root, markers, name = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
lock = BrokerSingletonLock(root)
(markers / (name + ".ready")).touch()
while not (markers / "go").exists():
    time.sleep(0.005)
won = lock.acquire()
if won:
    lock.publish("\\\\.\\pipe\\agy-codex-broker-000000000000000000000000-1", ui_attached=False)
(markers / (name + ".json")).write_text(json.dumps([won, lock.owner_epoch]))
while not (markers / "release").exists():
    time.sleep(0.005)
lock.release()
'''
        procs = [self.process(code, self.data, self.root, i) for i in range(4)]
        eventually(lambda: len(list(self.root.glob("*.ready"))) == len(procs))
        (self.root / "go").touch()
        def decisions():
            try:
                return [json.loads((self.root / f"{i}.json").read_text()) for i in range(len(procs))]
            except (FileNotFoundError, json.JSONDecodeError):
                return None
        outcomes = eventually(decisions)
        self.assertEqual([result for result in outcomes if result[0]], [[True, 1]])
        self.assertEqual(len((self.data / "runtime-broker.token").read_text()), 64)
        losing = BrokerSingletonLock(self.data)
        self.assertFalse(losing.acquire())
        (self.root / "release").touch()
        for proc in procs:
            self.assertEqual(proc.wait(5), 0, proc.stderr.read())
        with BrokerSingletonLock(self.data) as successor:
            self.assertEqual(successor.owner_epoch, 2)

    def test_headless_ipc_auth_and_no_ui_listener_or_token(self):
        import runtime_broker as rb
        server = self.server()
        meta = json.loads((self.data / "runtime-broker.json").read_text())
        self.assertEqual(set(meta), {"pid", "process_create_time", "owner_epoch", "ipc_transport", "ipc_endpoint",
                                     "started_at", "ui_attached"})
        self.assertEqual(meta["process_create_time"], broker_storage.codex_process.get_process_create_time(os.getpid()))
        self.assertFalse(meta["ui_attached"])
        self.assertNotIn("ipc_port", meta)
        self.assertNotIn("ipc_host", meta)
        self.assertEqual(meta["ipc_transport"], "named_pipe" if os.name == "nt" else "unix_socket")
        token = (self.data / "runtime-broker.token").read_text()
        self.assertNotIn(token, json.dumps(meta))
        self.assertEqual([p.name for p in self.data.iterdir() if "token" in p.name], ["runtime-broker.token"])
        if os.name == "posix":
            self.assertEqual((self.data / "runtime-broker.token").stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(meta["ipc_endpoint"]).stat().st_mode & 0o777, 0o600)
        raw_call = rb._win_pipe_call if os.name == "nt" else rb._unix_socket_call
        for payload, expected_reason in (
            ({"token": "", "method": "ping", "params": {}}, "broker_unauthorized"),
            ({"token": "b" * 64, "method": "ping", "params": {}}, "broker_unauthorized"),
            ({"token": token, "method": "unknown_op", "params": {}}, "unknown_method"),
            ({"method": "ping", "params": {}}, "invalid_request"),
        ):
            reply = json.loads(raw_call(server.ipc_endpoint, json.dumps(payload).encode("ascii"), 2.0).decode("utf-8"))
            self.assertFalse(reply["ok"])
            self.assertEqual(reply["reason_code"], expected_reason)
        with RuntimeBrokerClient(self.data) as client:
            self.assertEqual(client.call("ping")["owner_epoch"], meta["owner_epoch"])

    def test_mcp_process_disconnect_and_ui_close_preserve_turn(self):
        server = self.server(enable_ui=True)
        with RuntimeBrokerClient(self.data) as first:
            original = self.start(first)
            self.assertEqual(first.detach_ui(), {"ui_attached": False})
        marker = self.root / "mcp-ready"
        code = '''
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from runtime_broker import start_or_connect_broker
broker = start_or_connect_broker(sys.argv[2])
assert broker.get_run("run1")["status"] == "running"
Path(sys.argv[3]).touch()
time.sleep(60)
'''
        mcp = self.process(code, self.data, marker)
        eventually(marker.exists)
        mcp.kill()
        mcp.wait(5)
        self.assertTrue(server._thread.is_alive())
        with RuntimeBrokerClient(self.data) as second:
            verified = second.reconcile_run(original["run_id"])
            self.assertEqual(verified["transport"], "attached")
            self.assertEqual(verified["status"], "running")
            for key in ("run_id", "thread_id", "turn_id"):
                self.assertEqual(verified[key], original[key])
            self.assertEqual(self.start(second)["turn_id"], original["turn_id"])
        self.assertEqual(len(wire(self.root, "turn/start")), 1)
        self.assertEqual(wire(self.root, "thread/read")[-1]["params"],
                         {"threadId": original["thread_id"], "includeTurns": True})

    def stop_daemon(self, pid):
        os.kill(pid, signal.SIGTERM)
        lock = BrokerSingletonLock(self.data)
        eventually(lock.acquire)
        lock.release()
        self.wait_for_peer_exit()

    def wait_for_peer_exit(self):
        if os.name == "nt":
            # Broker 退出与测试 peer 处理管道 EOF 不是同一事件；Windows 在后者退出前仍锁着 workspace。
            pids = [int(path.stem.split("-")[1]) for path in self.root.glob("wire-*.jsonl")]
            self.assertTrue(pids)
            eventually(lambda: not any(rb.is_broker_pid_alive(pid) for pid in pids))

    def test_detached_owner_survives_the_process_that_spawned_it(self):
        code = """
import sys
sys.path.insert(0, sys.argv[1])
from runtime_broker import start_or_connect_broker
with start_or_connect_broker(sys.argv[2]) as broker:
    print(broker.pid, flush=True)
"""
        launcher = self.process(code, self.data)
        stdout, stderr = launcher.communicate(timeout=15)
        self.assertEqual(launcher.returncode, 0, stderr)
        with RuntimeBrokerClient(self.data) as client:
            self.assertEqual(client.pid, int(stdout.strip()))
            self.addCleanup(self.stop_daemon, client.pid)
            self.assertNotEqual(client.pid, launcher.pid)
            turn = self.start(client)
            self.assertEqual(client.reconcile_run("run1")["turn_id"], turn["turn_id"])
            self.assertEqual(len(wire(self.root, "turn/start")), 1)

    def test_steer_200ms_after_natural_completion_is_rejected(self):
        broker = self.broker()
        run = self.start(broker)
        self.peer(broker, run).request("test/complete", {})
        self.assertEqual(broker.wait_for_events(["run1"], timeout=2)["wake_reason"], "terminal")
        time.sleep(0.2)
        late = self.steer(broker, run)
        self.assertEqual((late["disposition"], late["reason_code"]), ("rejected", "turn_already_completed"))
        self.assertEqual(wire(self.root, "turn/steer"), [])
        self.assertEqual(len(wire(self.root, "turn/start")), 1)
        self.start(broker, run="run2")
        self.assertEqual(self.steer(broker, run, request_id="new-late")["reason_code"], "stale_head")

    def test_steer_inflight_keeps_reads_and_interrupt_live_without_replay(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/hold", {"method": "turn/steer"})
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            pending = workers.submit(self.steer, broker, run)
            try:
                eventually(lambda: wire(self.root, "turn/steer"))
                view = workers.submit(broker.get_run, "run1").result(timeout=1)
                self.assertEqual((view["status"], view["control_seq"]), ("running", 1))
                replay = self.steer(broker, run)
                self.assertEqual((replay["disposition"], replay["reason_code"]), ("unknown", "delivery_unknown"))
                conflict = self.steer(broker, run, request_id="other", expected_control_seq=1)
                self.assertEqual(conflict["reason_code"], "control_conflict")
                stopped = workers.submit(broker.interrupt_turn, "run1", actor="agent").result(timeout=1)
                self.assertEqual((stopped["status"], stopped["reason_code"]), ("interrupting", "agent_stopped"))
                self.assertFalse(pending.done())
            finally:
                peer.request("test/release", {"method": "turn/steer"})
            receipt = pending.result(timeout=2)
        self.assertEqual(receipt, replay)
        self.assertEqual(self.steer(broker, run), receipt)
        self.assertEqual(len(wire(self.root, "turn/steer")), 1)
        self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)
        self.assertFalse(broker.has_pending_control_intent())
        self.assertNotIn("activity_events", broker.get_run("run1")["telemetry"])
        events = broker.wait_for_events(["run1"], timeout=0, after_control_seq=0)["control_events"]["run1"]
        self.assertEqual([(e["kind"], e["disposition"]) for e in events],
                         [("steer", "unknown"), ("interrupt", "accepted")])

    def test_changed_control_sequence_invalidates_steer_ack_on_same_turn(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/hold", {"method": "turn/steer"})
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.steer, broker, run)
            try:
                eventually(lambda: wire(self.root, "turn/steer"))
                peer.request("test/question", {})
                eventually(lambda: broker.get_run("run1")["pending_questions"])
            finally:
                peer.request("test/release", {"method": "turn/steer"})
            receipt = pending.result(timeout=2)
        self.assertEqual((receipt["disposition"], receipt["control_seq"]), ("unknown", 1))
        self.assertEqual(broker.get_run("run1")["control_seq"], 2)
        self.assertEqual(self.steer(broker, run, request_id="next", expected_control_seq=2)["disposition"], "accepted")

    def test_rejected_steer_readback_is_unlocked_and_cannot_overwrite_new_head(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/hold", {"method": "thread/read"})
        with mock.patch.object(peer, "turn_steer", side_effect=AppServerError("refused", reason_code="rpc_error")),                 concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            pending = workers.submit(self.steer, broker, run)
            try:
                eventually(lambda: wire(self.root, "thread/read"))
                self.assertEqual(workers.submit(broker.get_run, "run1").result(timeout=1)["status"], "running")
                peer.request("test/complete", {"final": "original"})
                self.assertEqual(broker.wait_for_events(["run1"], timeout=2)["wake_reason"], "terminal")
                second = self.start(broker, run="run2")
            finally:
                peer.request("test/release", {"method": "thread/read"})
            receipt = pending.result(timeout=2)
        self.assertEqual(receipt["disposition"], "unknown")
        self.assertEqual(broker.get_run("run1")["result"], "original")
        self.assertEqual(broker.get_run("run2")["turn_id"], second["turn_id"])
        self.assertEqual(broker.get_run("run2")["status"], "running")
        self.assertFalse(broker.has_pending_control_intent())

    def test_concurrent_compare_and_set_and_idempotency(self):
        broker = self.broker()
        run = self.start(broker)
        gate = threading.Barrier(2)
        def submit(actor):
            gate.wait(3)
            return self.steer(broker, run, actor=actor, prompt=f"prompt from {actor} sk-live-secret-12345678")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            all_receipts = list(workers.map(submit, ("agent", "user")))
        good, bad = sorted(all_receipts, key=lambda receipt: receipt["disposition"])
        self.assertEqual((good["control_seq"], good["disposition"]), (1, "accepted"))
        self.assertEqual((bad["control_seq"], bad["reason_code"]), (1, "control_conflict"))
        self.assertEqual(bad["control_events"][0]["seq"], 1)
        actor = good["actor"]
        self.assertEqual(self.steer(broker, run, actor=actor, prompt=f"prompt from {actor} sk-live-secret-12345678"), good)
        self.assertEqual(self.steer(broker, run, actor=actor, prompt="different")["reason_code"], "idempotency_conflict")
        self.assertEqual(len(wire(self.root, "turn/steer")), 1)
        wake = broker.wait_for_events(["run1"], after_control_seq={"run1": 0}, timeout=0)
        self.assertEqual(wake["wake_reason"], "control_changed")
        events = wake["control_events"]["run1"]
        self.assertEqual(events[0]["run_id"], "run1")
        self.assertIn(f"prompt from {actor}", events[0].get("prompt_preview", ""))
        self.assertNotIn("sk-live-secret-12345678", json.dumps(events))
        self.assertNotIn("sk-live-secret-12345678", (self.data / "broker-control" / "group1.json").read_text())

    def test_crash_after_send_before_commit_never_resends(self):
        code = '''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from runtime_broker import RuntimeBroker
broker = RuntimeBroker(sys.argv[2])
run = broker.start_managed_turn("group1", run_id="run1", prompt="initial", **json.loads(sys.argv[3]))
assert run["status"] == "running", run
broker._groups["group1"].finish = lambda *args: os._exit(73)
broker.steer_turn("group1", run_id="run1", expected_turn_id=run["turn_id"], prompt="more context",
                  request_id="request1", expected_control_seq=0, actor="agent")
'''
        launch = {**self.launch, "cwd": str(self.cwd)}
        process = self.process(code, self.data, json.dumps(launch))
        _, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 73, stderr)
        self.wait_for_peer_exit()
        path = self.data / "broker-control" / "group1.json"
        state = json.loads(path.read_text())
        self.assertTrue(next(iter(state["receipts"].values()))["pending_intent"])
        successor = self.broker()
        original = successor.get_run("run1")
        receipt = self.steer(successor, original, expected_control_seq=0)
        self.assertEqual((receipt["disposition"], receipt["reason_code"]), ("unknown", "delivery_unknown"))
        self.assertEqual(successor.reconcile_run("run1")["transport"], "lost")
        self.assertEqual(successor.start_managed_turn("group1", run_id="run2", **self.launch)["reason_code"], "group_active")
        self.assertEqual(len(wire(self.root, "turn/steer")), 1)
        self.assertEqual(len(wire(self.root, "turn/start")), 1)
        state = json.loads(path.read_text())
        self.assertFalse(next(iter(state["receipts"].values())).get("pending_intent", False))

    def test_pending_question_wakes_and_only_one_answer_reaches_rpc(self):
        broker = self.broker()
        run = self.start(broker)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            wait = workers.submit(broker.wait_for_events, ["run1"], timeout=4, after_control_seq={"run1": 0})
            self.peer(broker, run).request("test/question", {})
            result = wait.result(timeout=2)
            self.assertEqual(result["wake_reason"], "question_pending")
            question = result["runs"][0]["pending_questions"][0]
            self.assertEqual(question["question_id"], "q1")
            self.assertGreater(question["deadline_at"], time.time())
            self.assertEqual(broker.get_run("run1")["pending_questions"][0]["deadline_at"], question["deadline_at"])
            self.assertEqual(result["control_events"]["run1"][0]["seq"], 1)
            steer = self.steer(broker, run, expected_control_seq=1, prompt="not an answer")
            self.assertEqual(steer["disposition"], "accepted")
            self.assertEqual(broker.wait_for_events(["run1"], timeout=0, after_control_seq=1)["wake_reason"], "question_pending")
            self.assertEqual(wire(self.root), [])
            def answer(actor):
                return broker.answer_pending_question("group1", run_id="run1", turn_id=run["turn_id"], request_id="answer",
                                                      question_id="q1", answer_text="choice", actor=actor, expected_control_seq=2)
            answers = list(workers.map(answer, ("agent", "user")))
        self.assertEqual(sorted(result["disposition"] for result in answers), ["accepted", "rejected"])
        # 竞态失败方可能在回包中看到序号冲突，也可能在提交后看到已回答。
        rejected = next(row for row in answers if row["disposition"] == "rejected")
        self.assertIn(rejected["reason_code"], ("control_conflict", "question_already_answered"))
        self.assertEqual(eventually(lambda: wire(self.root)),
                         [{"id": "server-rpc-1", "jsonrpc": "2.0", "result": {"answers": {"q1": {"answers": ["choice"]}}}}])
        self.assertEqual(broker.get_run("run1")["pending_questions"], [])
        self.assertEqual(broker.wait_for_events(["run1"], timeout=0)["wake_reason"], "timeout")

    def test_accepted_controls_publish_sanitized_activity_once(self):
        env_secret = "explicit-environment-secret"
        self.env["TEST_API_KEY"] = env_secret
        broker = self.broker()
        run = self.start(broker)
        image = self.cwd / "image.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.cwd / "docs").mkdir()
        (self.cwd / "docs" / "notes.txt").write_text("reference", encoding="utf-8")
        artifact = self.root / "artifact.txt"
        artifact.write_text("registered reference", encoding="utf-8")
        bare_token = "abCD12_-" * 4
        named_token = "short-reply-credential"
        win_path = r"C:\private\Folder With Spaces\answer.txt"
        posix_path = "/opt/private/answer.txt"
        unc_path = r"\\host\share\secret.txt"
        text = f'See {env_secret} {bare_token} reply_token={named_token} "{win_path}" {posix_path} {unc_path} '
        options = dict(prompt=text + "x " * 1100, images=[str(image)], context_files=["docs/notes.txt", "artifact:report"],
                       artifact_registry={"report": artifact})
        rejected = self.steer(broker, run, **{**options, "expected_control_seq": 99, "request_id": "rejected"})
        self.assertEqual(rejected["disposition"], "rejected")
        first = self.steer(broker, run, **options)
        self.assertEqual(first["disposition"], "accepted")
        self.assertEqual(self.steer(broker, run, **options), first)
        self.peer(broker, run).request("test/question", {})
        pending = broker.wait_for_events(["run1"], timeout=2, after_control_seq=first["control_seq"])
        self.assertEqual(pending["wake_reason"], "question_pending")
        args = dict(run_id="run1", turn_id=run["turn_id"], request_id="answer", question_id="q1",
                    answer_text=text, actor="user", expected_control_seq=pending["runs"][0]["control_seq"])
        second = broker.answer_pending_question("group1", **args)
        self.assertEqual(second["disposition"], "accepted")
        self.assertEqual(broker.answer_pending_question("group1", **args), second)
        view = broker.get_run("run1")
        events = view["telemetry"]["activity_events"]
        self.assertEqual([(row["kind"], row["item_id"], row["actor"]) for row in events], [
            ("steer", f"control-{first['control_seq']}", "agent"),
            ("question_answer", f"control-{second['control_seq']}", "user"),
        ])
        self.assertEqual(events[0]["attachments"], {"images": 1, "context_files": ["notes.txt", "artifact:report"]})
        self.assertNotIn("attachments", events[1])
        for row in events:
            self.assertEqual(row["disposition"], "accepted")
            self.assertTrue(row["text"].startswith("See "))
            self.assertLessEqual(len(row["text"]), 2048)
            self.assertGreaterEqual(row["ts"], view["started_at"])
            self.assertNotIn("reply_token", row)
            for forbidden in (env_secret, bare_token, named_token, "Folder With Spaces", "opt/private", "host\\share", str(image)):
                self.assertNotIn(forbidden, str(row))

    def test_answer_inflight_is_exclusive_across_expiry_interrupt_and_late_reply(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/question", {"questions": [{"id": "q1"}, {"id": "q2"}]})
        eventually(lambda: broker.get_run("run1")["pending_questions"])
        args = dict(run_id="run1", turn_id=run["turn_id"], actor="agent", question_id="q1",
                    answer_text="first", request_id="first", expected_control_seq=1)
        self.assertTrue(broker.answer_pending_question("group1", **args)["ok"])
        self.assertEqual(wire(self.root), [])
        args.update(question_id="q2", answer_text="second", request_id="second", expected_control_seq=2)
        sent, release = threading.Event(), threading.Event()
        respond = peer.respond_server_request

        def hold_reply(*a, **kwargs):
            respond(*a, **kwargs)
            sent.set()
            release.wait(5)

        with mock.patch.object(peer, "respond_server_request", side_effect=hold_reply) as send,                 concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            pending = workers.submit(broker.answer_pending_question, "group1", **args)
            try:
                self.assertTrue(sent.wait(2))
                view = workers.submit(broker.get_run, "run1").result(timeout=1)
                self.assertEqual((view["control_seq"], view["pending_questions"]), (3, []))
                self.assertEqual(broker.answer_pending_question("group1", **args)["disposition"], "unknown")
                other = dict(args, actor="user", expected_control_seq=3)
                self.assertEqual(broker.answer_pending_question("group1", **other)["reason_code"], "control_conflict")
                current = broker._run("run1")
                broker._expire_question(broker._group("group1"), current, current.questions["q2"])
                stopped = workers.submit(broker.interrupt_turn, "run1").result(timeout=1)
                self.assertEqual(stopped["status"], "interrupting")
            finally:
                release.set()
            receipt = pending.result(timeout=2)
            send.assert_called_once()
        self.assertEqual((receipt["disposition"], receipt["reason_code"]), ("unknown", "question_disconnected"))
        self.assertEqual(broker.answer_pending_question("group1", **args), receipt)
        self.assertFalse(broker.has_pending_control_intent())
        self.assertEqual(eventually(lambda: wire(self.root))[0]["result"]["answers"],
                         {"q1": {"answers": ["first"]}, "q2": {"answers": ["second"]}})
        self.assertEqual(len(wire(self.root)), 1)
        self.assertEqual([row["text"] for row in broker.get_run("run1")["telemetry"]["activity_events"]], ["first"])

    def test_steer_terminal_readback_denies_unanswered_rpc_outside_lock(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/question", {})
        eventually(lambda: broker.get_run("run1")["pending_questions"])
        sent, release = threading.Event(), threading.Event()
        respond = peer.respond_server_request

        def hold_denial(*a, **kwargs):
            respond(*a, **kwargs)
            sent.set()
            release.wait(5)

        turn = {"id": run["turn_id"], "status": "completed"}
        with (mock.patch.object(peer, "turn_steer", return_value={"accepted": False}),
              mock.patch.object(broker, "_read_turn", return_value=turn),
              mock.patch.object(peer, "respond_server_request", side_effect=hold_denial),
              concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers):
            pending = workers.submit(self.steer, broker, run, expected_control_seq=1)
            try:
                self.assertTrue(sent.wait(2))
                view = workers.submit(broker.get_run, "run1").result(timeout=1)
                self.assertEqual(view["pending_questions"], [])
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=2)["reason_code"], "turn_already_completed")
        self.assertEqual(broker.get_run("run1")["status"], "done")
        self.assertEqual(eventually(lambda: wire(self.root))[0]["error"]["message"], "question_expired")

    def test_question_timeout_does_not_allow_late_answer(self):
        broker = self.broker(question_timeout=0.2)
        run = self.start(broker)
        self.peer(broker, run).request("test/question", {})
        event = eventually(lambda: wire(self.root))
        self.assertEqual(event[0]["error"]["message"], "question_expired")
        answer = broker.answer_pending_question("group1", run_id="run1", turn_id=run["turn_id"], request_id="late-answer",
                                               question_id="q1", answer_text="choice", actor="agent", expected_control_seq=2)
        self.assertEqual(answer["reason_code"], "question_expired")
        self.assertEqual(len(wire(self.root)), 1)

    def test_question_pipe_failure_is_explicit_and_idempotent(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/question", {})
        self.assertEqual(broker.wait_for_events(["run1"], after_control_seq=0, timeout=2)["wake_reason"], "question_pending")
        sends = []

        def failed_write(rpc_id, **message):
            sends.append(rpc_id)
            raise AppServerError("broken pipe", reason_code="transport_lost")

        peer.respond_server_request = failed_write
        args = dict(run_id="run1", turn_id=run["turn_id"], request_id="answer", question_id="q1",
                    answer_text="choice", actor="agent", expected_control_seq=1)
        receipt = broker.answer_pending_question("group1", **args)
        self.assertEqual((receipt["disposition"], receipt["reason_code"]), ("unknown", "question_disconnected"))
        self.assertEqual(broker.answer_pending_question("group1", **args), receipt)
        self.assertEqual(sends, ["server-rpc-1"])
        self.assertEqual(broker.get_run("run1")["pending_questions"], [])

    def test_interrupt_targets_only_one_turn_and_wait_modes(self):
        broker = self.broker()
        first = self.start(broker)
        second = self.start(broker, group="group2", run="run2")
        reply = broker.interrupt_turn("run1")
        self.assertEqual(reply["status"], "interrupting")
        self.assertEqual(broker.wait_for_events(["run1"], timeout=0)["wake_reason"], "timeout")
        self.assertEqual(wire(self.root, "turn/interrupt")[0]["params"],
                         {"threadId": first["thread_id"], "turnId": first["turn_id"]})
        self.peer(broker, first).request("test/complete", {"status": "interrupted"})
        self.assertEqual(broker.wait_for_events(["run1", "run2"], wait_mode="any", timeout=2)["wake_reason"], "terminal")
        self.assertEqual(broker.get_run("run1")["status"], "cancelled")
        self.assertEqual(broker.wait_for_events(["run1", "run2"], wait_mode="all", timeout=0)["wake_reason"], "timeout")
        self.assertEqual(self.steer(broker, second)["disposition"], "accepted")
        self.assertEqual(broker.reconcile_run("run2")["status"], "running")
        self.assertIsNone(self.peer(broker, second).process.poll())
        self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)

    def test_reconcile_inflight_keeps_live_steer_and_interrupt_on_the_wire(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/hold", {"method": "thread/read"})
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(broker.reconcile_run, "run1")
            try:
                eventually(lambda: wire(self.root, "thread/read"))
                self.assertFalse(pending.done())
                self.assertEqual(broker.get_run("run1")["transport"], "attached")
                self.assertTrue(broker._run("run1").reconciling)
                self.assertEqual(broker.reconcile_run("run1")["transport"], "attached")
                self.assertEqual(len(wire(self.root, "thread/read")), 1)
                self.assertEqual(self.steer(broker, run)["disposition"], "accepted")
                stopped = broker.interrupt_turn("run1", actor="agent", reason="superseded")
                self.assertEqual((stopped["status"], stopped["transport"]), ("interrupting", "attached"))
                self.assertEqual([msg["params"] for msg in wire(self.root, "turn/interrupt")], [
                    {"threadId": run["thread_id"], "turnId": run["turn_id"]},
                ])
            finally:
                peer.request("test/release", {"method": "thread/read"})
            reconciled = pending.result(timeout=3)
        self.assertFalse(broker._run("run1").reconciling)
        self.assertEqual((reconciled["status"], reconciled["transport"]), ("interrupting", "attached"))
        self.assertEqual(reconciled["reason_code"], "agent_stopped")
        peer.request("test/complete", {"status": "interrupted"})
        done = broker.wait_for_events(["run1"], timeout=3)["runs"][0]
        self.assertEqual((done["status"], done["reason_code"]), ("cancelled", "agent_stopped"))

    def test_completion_before_interrupt_ack_keeps_actor_and_audit(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/hold", {"method": "turn/interrupt"})
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(broker.interrupt_turn, "run1", actor="agent", reason="enough evidence")
            try:
                eventually(lambda: wire(self.root, "turn/interrupt"))
                peer.request("test/complete", {"status": "interrupted"})
                done = broker.wait_for_events(["run1"], timeout=3)["runs"][0]
                self.assertEqual((done["status"], done["reason_code"]), ("cancelled", "agent_stopped"))
            finally:
                peer.request("test/release", {"method": "turn/interrupt"})
            self.assertEqual(pending.result(timeout=3)["status"], "cancelled")
        events = broker.wait_for_events(["run1"], timeout=0, after_control_seq=0)["control_events"]["run1"]
        self.assertEqual([(e["actor"], e["disposition"], e["reason_code"]) for e in events],
                         [("agent", "accepted", "agent_stopped")])
        self.assertIsNone(broker._run("run1").client)

    def test_interrupt_attribution_in_ipc_ledger_state_and_timeout_timer(self):
        server = self.server()
        with RuntimeBrokerClient(self.data) as client:
            cases = (
                ("user", "user_cancelled", "Cancelled by user."),
                ("agent", "agent_stopped", "Stopped by parent agent. superseded"),
                ("timeout", "timeout", "Timed out."),
                ("system", "remote_interrupted", "Interrupted remotely."),
            )
            for actor, code, message in cases:
                with self.subTest(actor=actor):
                    run_id, group_id = "run-" + actor, "group-" + actor
                    path = self.data / "runs" / run_id / "state.json"
                    path.parent.mkdir(parents=True)
                    path.write_text(json.dumps({"backend": "broker", "status": "running", "run_id": run_id}),
                                    encoding="utf-8", newline="\n")
                    run = client.start_managed_turn(group_id, run_id=run_id, prompt="initial", **self.launch,
                                                    timeout_sec=1 if actor == "timeout" else 0)
                    self.assertEqual(run["status"], "running")
                    if actor == "timeout":
                        eventually(lambda: any(e["params"]["threadId"] == run["thread_id"]
                                               for e in wire(self.root, "turn/interrupt")))
                        stopped = client.get_run(run_id)
                    else:
                        stopped = client.interrupt_turn(run_id, actor=actor,
                                                        reason="superseded" if actor == "agent" else None)
                    self.assertEqual((stopped["status"], stopped["reason_code"]), ("interrupting", code))
                    self.peer(server.broker, run).request("test/complete", {"status": "interrupted"})
                    terminal = client.wait_for_events([run_id], timeout=3)["runs"][0]
                    journal = json.loads((self.data / "broker-control" / f"{group_id}.json").read_text(encoding="utf-8"))
                    events = [e for e in journal["events"] if e["kind"] == "interrupt"]
                    self.assertEqual([(e["actor"], e["reason_code"], e["disposition"]) for e in events],
                                     [(actor, code, "accepted")])
                    if actor == "agent":
                        self.assertIn("superseded", events[0]["prompt_preview"])
                    for view in (terminal, client.get_run(run_id), journal["runs"][run_id],
                                 json.loads(path.read_text(encoding="utf-8"))):
                        self.assertEqual((view["status"], view["reason_code"], view["cancel_actor"], view["error"]),
                                         ("cancelled", code, actor, message))
                        self.assertIsNone(view.get("handoff_failure_reason"))

    def test_remote_and_local_interrupt_preserve_redacted_upstream_errors(self):
        secret = "fixture-only-configured-value"
        self.env["TEST_API_KEY"] = secret
        broker = self.broker()
        for status in ("interrupted", "cancelled"):
            with self.subTest(status=status):
                run = self.start(broker, group="group-" + status, run="run-" + status)
                run_id = run["run_id"]
                raw_error = f"quota ended: {secret} reply_token=fixture-only-upstream"
                if status == "interrupted":
                    broker.interrupt_turn(run_id, actor="agent", reason=f"replace {secret} Bearer fixture-only-reason")
                    error, actor, code = {"message": raw_error}, "agent", "agent_stopped"
                else:
                    error, actor, code = raw_error, "system", "remote_interrupted"
                self.peer(broker, run).request("test/complete", {"status": status, "error": error})
                done = broker.wait_for_events([run_id], timeout=3)["runs"][0]
                self.assertEqual((done["status"], done["cancel_actor"], done["reason_code"]), ("cancelled", actor, code))
                self.assertIn("quota ended", done["diagnostic_output"])
                self.assertNotIn("Cancelled by user.", done["error"])
                journal = (self.data / "broker-control" / (run["group_id"] + ".json")).read_text(encoding="utf-8")
                log = (self.data / "runs" / run_id / "codex.log").read_text(encoding="utf-8")
                for output in (json.dumps(done), journal, log):
                    self.assertIn("quota ended", output)
                    for marker in (secret, "fixture-only-upstream", "fixture-only-reason"):
                        self.assertNotIn(marker, output)

    def test_first_interrupt_during_startup_keeps_its_actor_with_or_without_a_turn(self):
        broker = self.broker()
        for method in ("thread/start", "turn/start"):
            with self.subTest(method=method), concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
                group_id, run_id = method.split("/")[0] + "-group", method.split("/")[0] + "-run"
                pending = workers.submit(broker.start_managed_turn, group_id, run_id=run_id, prompt="initial",
                                         cmd=[*self.cmd, method], cwd=self.cwd, env=self.env)
                eventually(lambda: wire(self.root, method))
                peer = broker._run(run_id).client
                try:
                    requested = broker.interrupt_turn(run_id, actor="agent", reason="found another solution")
                    self.assertEqual((requested["status"], requested["reason_code"]), ("starting", "agent_stopped"))
                    self.assertEqual(broker.interrupt_turn(run_id, actor="user")["cancel_actor"], "agent")
                finally:
                    peer.request("test/release", {"method": method})
                stopped = pending.result(timeout=3)
                if method == "thread/start":
                    self.assertFalse(wire(self.root, "turn/start"))
                    self.assertFalse(wire(self.root, "turn/interrupt"))
                else:
                    self.assertEqual(stopped["status"], "interrupting")
                    self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)
                    peer.request("test/complete", {"status": "cancelled"})
                    stopped = broker.wait_for_events([run_id], timeout=3)["runs"][0]
                self.assertEqual((stopped["status"], stopped["reason_code"], stopped["cancel_actor"]),
                                 ("cancelled", "agent_stopped", "agent"))
                self.assertIn("found another solution", stopped["error"])
                events = broker.wait_for_events([run_id], timeout=0, after_control_seq=0)["control_events"][run_id]
                self.assertEqual([(e["actor"], e["reason_code"]) for e in events], [("agent", "agent_stopped")])

    def test_ambiguous_start_releases_lock_and_delivers_original_interrupt_once(self):
        broker = self.broker()
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as workers:
            startup = workers.submit(broker.start_managed_turn, "group1", run_id="run1", prompt="initial",
                                     cmd=[*self.cmd, "turn/start"], cwd=self.cwd, env=self.env)
            eventually(lambda: wire(self.root, "turn/start"))
            peer = broker._run("run1").client
            peer.request("test/hold", {"method": "thread/read"})
            probe = workers.submit(broker._reconcile_ambiguous_start, "run1")
            try:
                eventually(lambda: wire(self.root, "thread/read"))
                self.assertEqual(workers.submit(broker.get_run, "run1").result(timeout=1)["status"], "starting")
                broker._reconcile_ambiguous_start("run1")
                broker.reconcile_run("run1")
                self.assertEqual(len(wire(self.root, "thread/read")), 1)
                requested = workers.submit(broker.interrupt_turn, "run1", actor="agent").result(timeout=1)
                self.assertEqual(requested["reason_code"], "agent_stopped")
            finally:
                peer.request("test/release", {"method": "thread/read"})
                try:
                    probe.result(timeout=2)
                finally:
                    peer.request("test/release", {"method": "turn/start"})
            self.assertEqual(startup.result(timeout=2)["status"], "interrupting")
        self.assertFalse(broker._run("run1").reconciling)
        self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)
        peer.request("test/complete", {"status": "cancelled"})
        self.assertEqual(broker.wait_for_events(["run1"], timeout=2)["runs"][0]["reason_code"], "agent_stopped")

    def test_ambiguous_start_close_does_not_hold_lock_or_override_queued_completion(self):
        broker = self.broker()
        with mock.patch.object(rb.AppServerClient, "turn_start", side_effect=AppServerError("busy", reason_code="timeout")):
            run = broker.start_managed_turn("group1", run_id="run1", prompt="initial", **self.launch)
        self.assertEqual((run["status"], run["reason_code"]), ("starting", "delivery_unknown"))
        broker._run("run1").timeout_timer.cancel()
        peer = self.peer(broker, run)
        entered, release = threading.Event(), threading.Event()
        close = peer.close

        def hold_close():
            entered.set()
            release.wait(5)
            close()

        with mock.patch.object(peer, "close", side_effect=hold_close),                 concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            probe = workers.submit(broker._reconcile_ambiguous_start, "run1")
            try:
                self.assertTrue(entered.wait(2))
                view = workers.submit(broker.get_run, "run1").result(timeout=1)
                self.assertEqual(view["status"], "starting")
                peer._dispatch_notification("turn/completed", {
                    "threadId": run["thread_id"], "turn": {"id": "recovered", "status": "completed"},
                })
                self.assertEqual(broker.wait_for_events(["run1"], timeout=2)["wake_reason"], "terminal")
            finally:
                release.set()
            probe.result(timeout=2)
        self.assertEqual(broker.get_run("run1")["status"], "done")
        self.assertFalse(broker._run("run1").reconciling)

    def test_late_start_ack_does_not_undo_interrupt_delivered_by_reconcile(self):
        broker = self.broker()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(broker.start_managed_turn, "group1", run_id="run1", prompt="initial",
                                     cmd=[*self.cmd, "turn/start"], cwd=self.cwd, env=self.env)
            eventually(lambda: wire(self.root, "turn/start"))
            peer = broker._run("run1").client
            try:
                broker.interrupt_turn("run1", actor="agent", reason="not needed")
                stopped = broker.reconcile_run("run1")
                self.assertEqual((stopped["status"], stopped["reason_code"]), ("interrupting", "agent_stopped"))
            finally:
                peer.request("test/release", {"method": "turn/start"})
            self.assertEqual(pending.result(timeout=3)["status"], "interrupting")
        self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)
        peer.request("test/complete", {"status": "cancelled"})
        self.assertEqual(broker.wait_for_events(["run1"], timeout=3)["runs"][0]["reason_code"], "agent_stopped")

    def test_interrupt_ack_from_detached_client_is_not_accepted(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.request("test/hold", {"method": "turn/interrupt"})
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(broker.interrupt_turn, "run1", actor="user")
            try:
                eventually(lambda: wire(self.root, "turn/interrupt"))
                broker._on_disconnect(broker._group("group1"), {"client": peer})
            finally:
                peer.request("test/release", {"method": "turn/interrupt"})
            view = pending.result(timeout=3)
        self.assertEqual((view["status"], view["transport"], view["reason_code"]),
                         ("interrupting", "lost", "delivery_unknown"))
        events = broker.wait_for_events(["run1"], timeout=0, after_control_seq=0)["control_events"]["run1"]
        self.assertEqual([(e["turn_id"], e["disposition"], e["reason_code"]) for e in events],
                         [(run["turn_id"], "unknown", "delivery_unknown")])

    def test_reconcile_cannot_detach_before_queued_completion_on_eof(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        started, release = threading.Event(), threading.Event()
        notify = peer.on_notification

        def hold_notification(method, params):
            if method == "item/agentMessage/delta":
                started.set()
                release.wait(5)
            notify(method, params)

        peer.on_notification = hold_notification
        peer.request("test/hold", {"method": "thread/read"})
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(broker.reconcile_run, "run1")
            try:
                eventually(lambda: wire(self.root, "thread/read"))
                with self.assertRaises(AppServerError) as raised:
                    peer.request("test/complete_and_exit", {}, timeout=2)
                self.assertEqual(raised.exception.reason_code, "transport_lost")
                self.assertTrue(started.wait(1))
                self.assertEqual(pending.result(timeout=2)["status"], "running")
                view = broker.reconcile_run("run1", cmd=self.cmd, env=self.env)
                self.assertEqual(view["status"], "running")
                self.assertIs(broker._run("run1").client, peer)
                self.assertTrue(broker._run("run1").leased)
                self.assertEqual(len(wire(self.root, "thread/read")), 1)
            finally:
                release.set()
        done = broker.wait_for_events(["run1"], timeout=3)["runs"][0]
        self.assertEqual((done["status"], done["result"]), ("done", "final"))
        self.assertFalse(broker._run("run1").leased)
        self.assertTrue(eventually(lambda: peer.notifications_drained))

    def test_streaming_deltas_only_refresh_matching_turn_activity(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        current = broker._run("run1")
        params = {"threadId": run["thread_id"], "turnId": run["turn_id"], "delta": "fragment"}
        with mock.patch.object(broker._group("group1"), "save_run") as save:
            for method in ("item/agentMessage/delta", "item/plan/delta", "item/reasoning/textDelta",
                           "item/reasoning/summaryTextDelta", "item/commandExecution/outputDelta",
                           "item/fileChange/outputDelta"):
                with self.subTest(method=method):
                    current.last_activity_at = 0
                    peer.on_notification(method, dict(params, turnId="stale"))
                    peer.on_notification(method, dict(params, threadId="other"))
                    self.assertEqual(current.last_activity_at, 0)
                    peer.on_notification(method, params)
                    self.assertGreater(current.last_activity_at, 0)
            save.assert_not_called()
        self.assertEqual(broker.get_run("run1")["telemetry"], {})

    def test_read_timeout_does_not_detach_live_client_or_block_later_reconcile(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        with mock.patch.object(peer, "thread_read", side_effect=AppServerError("busy", reason_code="timeout")):
            self.assertEqual(broker.reconcile_run("run1")["transport"], "attached")
        current = broker._run("run1")
        self.assertFalse(current.reconciling)
        self.assertIs(current.client, peer)
        self.assertTrue(current.leased)
        self.assertEqual(broker.pool._leases[current.pool_key], 1)
        self.assertEqual(broker.reconcile_run("run1")["transport"], "attached")
        self.assertEqual(len(wire(self.root, "thread/read")), 1)
        self.assertEqual(broker.interrupt_turn("run1")["status"], "interrupting")
        self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)

    def test_disconnected_stop_records_transport_loss_with_real_actor(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        peer.close()
        stopped = broker.interrupt_turn("run1", actor="agent", reason="retry separately")
        self.assertEqual((stopped["status"], stopped["transport"], stopped["reason_code"], stopped["cancel_actor"]),
                         ("cancelled", "lost", "transport_lost", "agent"))
        self.assertNotIn("Cancelled by user.", stopped["error"])
        self.assertFalse(wire(self.root, "turn/interrupt"))
        events = broker.wait_for_events(["run1"], timeout=0, after_control_seq=0)["control_events"]["run1"]
        self.assertEqual([(e["actor"], e["reason_code"], e["prompt_preview"]) for e in events],
                         [("agent", "transport_lost", "retry separately")])

    def test_rejected_interrupt_does_not_claim_subsequent_remote_cancellation(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        with mock.patch.object(peer, "turn_interrupt", side_effect=AppServerError("refused", reason_code="rpc_error")):
            rejected = broker.interrupt_turn("run1", actor="agent", reason="not delivered")
        self.assertEqual((rejected["status"], rejected["reason_code"]), ("running", "rpc_error"))
        self.assertIsNone(broker.get_run("run1")["cancel_actor"])
        peer.request("test/complete", {"status": "interrupted"})
        done = broker.wait_for_events(["run1"], timeout=3)["runs"][0]
        self.assertEqual((done["error"], done["reason_code"]), ("Interrupted remotely.", "remote_interrupted"))
        events = broker.wait_for_events(["run1"], timeout=0, after_control_seq=0)["control_events"]["run1"]
        self.assertEqual([(e["actor"], e["disposition"], e["reason_code"]) for e in events],
                         [("agent", "rejected", "rpc_error"), ("system", "accepted", "remote_interrupted")])

    def test_multimodal_uses_immutable_batches_and_diff_replacement(self):
        broker = self.broker()
        run = self.start(broker)
        (self.cwd / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.cwd / "notes.txt").write_text("evidence", encoding="utf-8")
        options = {"prompt": "", "images": ["image.png"], "context_files": ["notes.txt"]}
        receipt = self.steer(broker, run, **options)
        self.assertEqual(receipt["disposition"], "accepted")
        self.assertEqual(self.steer(broker, run, **options, request_id="request2", expected_control_seq=1)["disposition"], "accepted")
        received = wire(self.root, "turn/steer")
        inputs = [message["params"]["input"] for message in received]
        self.assertTrue(all("evidence" in items[1]["text"] for items in inputs))
        paths = [Path(items[2]["path"]) for items in inputs]
        self.assertEqual([p.parent.name for p in paths], ["001", "002"])
        self.assertTrue(all(path.read_bytes().startswith(b"\x89PNG") for path in paths))
        self.peer(broker, run).request("test/diffs", {})
        eventually(lambda: broker.get_run("run1")["telemetry"].get("turn/diff/updated") == {"diff": "replacement"})

    def test_diff_cache_bounds_and_terminal_cleanup_preserve_pool_for_next_turn(self):
        broker = self.broker()
        run = self.start(broker)
        peer = self.peer(broker, run)
        method = "turn/diff/updated"
        for i in range(32):
            peer._dispatch_notification(method, {"threadId": run["thread_id"], "turnId": f"old{i}", "diff": "old"})
        secret = "sk-proj-SYNTHETIC1234567890ABCDE"
        raw = "+" + "x" * 8183 + " " + secret + "\n" + "y" * 100_000
        key = (run["thread_id"], run["turn_id"])
        peer._dispatch_notification(method, {"threadId": key[0], "turnId": key[1], "diff": raw})
        eventually(lambda: method in broker.get_run("run1")["telemetry"])
        preview = broker.get_run("run1")["telemetry"][method]["diff"]
        self.assertTrue(preview.startswith("+xxx"))
        self.assertLessEqual(len(preview.encode("utf-8")), 8192)
        self.assertNotIn("sk-pro", preview)
        self.assertEqual(list(peer.turn_diff_snapshots), [key])
        self.assertLessEqual(len(peer.notification_snapshots[method]["diff"]), 8192 + 2048)
        peer.request("test/complete", {"final": "finished"})
        self.assertEqual(broker.wait_for_events(["run1"], timeout=3)["runs"][0]["status"], "done")
        self.assertIsNone(broker._run("run1").client)
        self.assertNotIn(key, peer.turn_diff_snapshots)
        self.assertNotIn(method, peer.notification_snapshots)
        self.assertEqual(broker.get_run("run1")["telemetry"][method]["diff"], preview)
        next_run = self.start(broker, run="run2")
        self.assertIs(self.peer(broker, next_run), peer)
        self.assertNotIn(method, broker.get_run("run2")["telemetry"])

    def test_ping_counts_live_leases_and_excludes_finished_runs_without_waiting_on_group_or_pool(self):
        server = self.server()
        broker = server.broker
        run = self.start(broker)
        peer = self.peer(broker, run)
        with RuntimeBrokerClient(self.data) as client:
            with broker._group("group1").lock, broker.pool._lock:
                ping = client.ping()
            self.assertEqual((ping["active_runs"], ping["starting"], ping["lost"], ping["interrupting"],
                              ping["lease_count"]), (1, 0, 0, 0, 1))
            self.assertGreaterEqual(ping["oldest_active_age_sec"], 0)
            client.interrupt_turn("run1")
            self.assertEqual(client.ping()["interrupting"], 1)
            peer.request("test/complete", {"status": "interrupted"})
            self.assertEqual(broker.wait_for_events(["run1"], timeout=3)["runs"][0]["status"], "cancelled")
            idle = client.ping()
            for key in ("active_runs", "starting", "lost", "interrupting", "lease_count", "oldest_active_age_sec"):
                self.assertEqual(idle[key], 0, key)

    def test_cursor_expiry_and_path_traversal(self):
        ledger = GroupControlLedger(self.data, "bounds", event_limit=3)
        for _ in range(6):
            ledger.append_event("broker", "question_pending", "accepted")
        events = ledger.events_after(0, limit=2)
        self.assertEqual([entry["seq"] for entry in events["control_events"]], [4, 5])
        self.assertTrue(events["cursor_expired"])
        self.assertTrue(events["has_more"])
        for name in ("../outside", "NUL", "trailing.", "file:ads"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                GroupControlLedger(self.data, name)

    def test_command_telemetry_activity_and_sanitized_control_event(self):
        self.env["AWS_SECRET_ACCESS_KEY"] = "secret-value"
        broker = self.broker()
        run = self.start(broker)
        self.peer(broker, run).request("test/command", {})
        view = eventually(lambda: broker.get_run("run1") if broker.get_run("run1")["completed_commands"] else None)
        self.assertGreaterEqual(view["completed_commands"], 1)
        self.assertIsNone(view["in_flight_command"])
        events = view["telemetry"]["command_events"]
        self.assertLessEqual(len(events), 64)
        self.assertNotIn("secret-value", json.dumps(events))
        self.assertTrue(view["last_activity_at"] >= view["started_at"])
        preview = _sanitize_control_preview(
            "prompt C:\\secret\\image.png reply_token=reply-secret",
            secrets=("reply-secret",), image_paths=("C:\\secret\\image.png",),
        )
        self.assertNotIn("reply-secret", preview)
        self.assertNotIn("C:\\secret\\image.png", preview)
        ledger = GroupControlLedger(self.data, "event-fields")
        ledger.append_event("broker", "steer", "accepted", run_id="run1", turn_id=run["turn_id"], prompt_preview=preview)
        event = ledger.events_after(0)["control_events"][0]
        self.assertEqual(event["run_id"], "run1")
        self.assertEqual(event["turn_id"], run["turn_id"])
        self.assertEqual(event["prompt_preview"], preview)

    def test_wait_without_cursor_wakes_on_pending_question_and_steer_receipt_ok(self):
        broker = self.broker()
        run = self.start(broker)
        accepted = self.steer(broker, run)
        self.assertTrue(accepted["ok"])
        self.assertEqual(accepted["disposition"], "accepted")
        conflict = self.steer(broker, run, request_id="request2", expected_control_seq=0)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason_code"], "control_conflict")
        self.assertTrue(conflict["control_events"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            wait = workers.submit(broker.wait_for_events, ["run1"], timeout=4)
            self.peer(broker, run).request("test/question", {})
            woken = wait.result(timeout=2)
            self.assertEqual(woken["wake_reason"], "question_pending")
            self.assertEqual(woken["runs"][0]["pending_questions"][0]["question_id"], "q1")

    def test_broker_restart_reconcile_interrupt_and_forget_group(self):
        code = '''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from runtime_broker import RuntimeBroker
broker = RuntimeBroker(sys.argv[2])
run = broker.start_managed_turn("group-recover", run_id="run-old", prompt="initial", **json.loads(sys.argv[3]))
assert run["status"] == "running", run
os._exit(74)
'''
        launch = {**self.launch, "cwd": str(self.cwd)}
        proc = self.process(code, self.data, json.dumps(launch))
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 74)
        successor = self.broker()
        # Verified reconcile with fresh launch cmd/env finalizes the orphaned run and unblocks next turn.
        reconciled = successor.reconcile_run("run-old", cmd=self.cmd, env=self.env)
        self.assertEqual(reconciled["status"], "error")
        self.assertEqual(reconciled["reason_code"], "transport_lost")
        next_run = successor.start_managed_turn("group-recover", run_id="run-new", prompt="resume", **self.launch)
        self.assertEqual(next_run["status"], "running")
        self.peer(successor, next_run).request("test/complete", {})
        self.assertEqual(successor.wait_for_events(["run-new"], timeout=3)["wake_reason"], "terminal")
        journal = self.data / "broker-control" / "group-recover.json"
        self.assertTrue(journal.exists())
        forgot = successor.forget_group("group-recover")
        self.assertTrue(forgot["ok"])
        self.assertTrue(forgot["deleted"])
        self.assertFalse(journal.exists())
        self.assertEqual(successor.get_run("run-new")["reason_code"], "run_not_found")

    def test_reconcile_fail_closed_prior_turn_guard_and_large_ipc_frame(self):
        import runtime_broker as rb
        # 1. Failing reconcile client must NOT falsely finalize a lost run.
        code = '''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from runtime_broker import RuntimeBroker
broker = RuntimeBroker(sys.argv[2])
run = broker.start_managed_turn("group-failclose", run_id="run-fc", prompt="initial", **json.loads(sys.argv[3]))
assert run["status"] == "running", run
os._exit(75)
'''
        proc = self.process(code, self.data, json.dumps({**self.launch, "cwd": str(self.cwd)}))
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 75)
        successor = self.broker()
        bad_reconcile = successor.reconcile_run("run-fc", cmd=[sys.executable, "-c", "import sys; sys.exit(2)"], env=self.env)
        self.assertEqual(bad_reconcile["status"], "running")
        self.assertEqual(bad_reconcile["transport"], "lost")

        # 2. _read_latest_turn must ignore prior_turn_ids on a resumed thread.
        run_obj = successor._run("run-fc")
        assert run_obj is not None
        fake_client = type("FakeClient", (), {
            "thread_read": lambda _self, tid, include_turns=True: {
                "thread": {"id": tid, "turns": [{"id": "turn-old", "status": "completed"}]}
            }
        })()
        run_obj.record["turn_id"] = None
        run_obj.prior_turn_ids = frozenset({"turn-old"})
        turn, verified = successor._read_latest_turn_with_status(run_obj, client=fake_client)
        self.assertTrue(verified)
        self.assertIsNone(turn)

        # 3. Large IPC response (> 2 MiB) transfers cleanly over OS-ACL IPC without dropping the connection.
        big_data = self.root / "big-ipc-data"
        server = RuntimeBrokerServer(big_data)
        self.addCleanup(server.close)
        server.start()
        big_payload = "X" * (2_400_000)
        server.broker.get_run = lambda run_id: {"run_id": run_id, "status": "done", "last_agent_message": big_payload}  # type: ignore[method-assign]
        with RuntimeBrokerClient(big_data) as client:
            got = client.get_run("big-run")
            self.assertEqual(len(got["last_agent_message"]), len(big_payload))
            self.assertLess(rb._MAX_IPC_BODY, len(big_payload))

    def _finish_starting_run_for_followup(self, broker, result):
        run = broker._run(result["run_id"])
        self.assertIsNotNone(run)
        group = broker._group(result["group_id"])
        with group.lock:
            broker._save_run(group, run, status="done", finished_at=time.time())
        broker._release(run)

    def test_group_followup_evicts_idle_client_from_different_pool_key(self):
        _WriterTrackingClient.active_writers.clear()
        _WriterTrackingClient.next_thread = 1
        clients = []

        def factory(*args, **kwargs):
            client = _WriterTrackingClient()
            clients.append(client)
            return client

        pool = AppServerPool(client_factory=factory)
        broker = self.broker(pool=pool)
        first_key = ("home", "mcp", "policy", "cli", "group-cross-key")
        second_key = ("home", "sidecar", "policy", "cli", "group-cross-key")
        first = broker.start_managed_turn(
            "group-cross-key", run_id="cross-1", prompt="initial", pool_key=first_key, **self.launch,
        )
        self.assertEqual(first["status"], "running")
        self._finish_starting_run_for_followup(broker, first)

        second = broker.start_managed_turn(
            "group-cross-key", run_id="cross-2", prompt="follow up", pool_key=second_key,
            thread_id=first["thread_id"], **self.launch,
        )
        self.assertEqual(second["status"], "running", second)
        self.assertEqual(len(clients), 2)
        self.assertTrue(clients[0]._closed)
        self.assertFalse(clients[1]._closed)
        self.assertNotIn(first_key, broker._key_owners)
        self.assertEqual(broker._key_owners.get(second_key), "group-cross-key")

    def test_same_pool_key_active_writer_retries_once_after_rebuild(self):
        _WriterTrackingClient.active_writers.clear()
        _WriterTrackingClient.next_thread = 1
        clients = []
        failures = iter((1, 0))

        def factory(*args, **kwargs):
            client = _WriterTrackingClient(fail_resume_count=next(failures))
            clients.append(client)
            return client

        pool = AppServerPool(client_factory=factory)
        broker = self.broker(pool=pool)
        key = ("home", "same", "policy", "cli", "group-same-key")
        first = broker.start_managed_turn(
            "group-same-key", run_id="same-1", prompt="initial", pool_key=key, **self.launch,
        )
        self._finish_starting_run_for_followup(broker, first)
        second = broker.start_managed_turn(
            "group-same-key", run_id="same-2", prompt="follow up", pool_key=key,
            thread_id=first["thread_id"], **self.launch,
        )
        self.assertEqual(second["status"], "running", second)
        self.assertEqual(len(clients), 2)
        self.assertTrue(clients[0]._closed)
        self.assertEqual(clients[1].resume_calls, 1)

        _WriterTrackingClient.active_writers.clear()
        always_conflict_clients = []

        def always_conflict_factory(*args, **kwargs):
            client = _WriterTrackingClient(fail_resume_count=1)
            always_conflict_clients.append(client)
            return client

        retry_pool = AppServerPool(client_factory=always_conflict_factory)
        retry_broker = RuntimeBroker(self.root / "retry-limit", pool=retry_pool)
        self.addCleanup(retry_broker.close)
        retry_key = ("home", "retry", "policy", "cli", "group-retry-limit")
        retry_first = retry_broker.start_managed_turn(
            "group-retry-limit", run_id="retry-1", prompt="initial", pool_key=retry_key, **self.launch,
        )
        self._finish_starting_run_for_followup(retry_broker, retry_first)
        retry_result = retry_broker.start_managed_turn(
            "group-retry-limit", run_id="retry-2", prompt="follow up", pool_key=retry_key,
            thread_id=retry_first["thread_id"], **self.launch,
        )
        self.assertEqual(retry_result["status"], "error")
        self.assertEqual(len(always_conflict_clients), 2)
        self.assertEqual(sum(client.resume_calls for client in always_conflict_clients), 2)

    def test_broker_default_pool_supports_five_concurrent_runs_and_respects_workbench_config(self):
        broker = self.broker()
        self.assertGreaterEqual(broker.pool.max_clients, 5)
        for idx in range(1, 6):
            res = self.start(broker, group=f"conc-group-{idx}", run=f"conc-run-{idx}")
            self.assertEqual(res["status"], "running")

        custom_data = self.root / "custom-cap-data"
        custom_data.mkdir()
        (custom_data / "workbench-config.json").write_text(
            json.dumps({"mapping": {"max_concurrent_runs": 7}}), encoding="utf-8",
        )
        broker2 = RuntimeBroker(custom_data)
        self.addCleanup(broker2.close)
        self.assertGreaterEqual(broker2.pool.max_clients, 7)

    def test_broker_rpc_error_writes_redacted_codex_log_and_diagnostic_output(self):
        failing_server = r'''
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}) + "\n")
        sys.stdout.flush()
    elif method == "thread/start":
        sys.stderr.write("stderr config failure sk-proj-LEAKTEST1234567890 detail=missing_name\n")
        sys.stderr.flush()
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "error": {
                "code": -32600,
                "message": "failed to load configuration: model_providers.custom: provider name must not be empty (Bearer SECRET_TOKEN_ABC)",
            },
        }) + "\n")
        sys.stdout.flush()
'''
        broker = self.broker()
        run_dir = self.data / "runs" / "run-rpc-err"
        run_dir.mkdir(parents=True, exist_ok=True)
        env = dict(self.env, CUSTOM_API_KEY="ENV_SECRET_DIAG_999")
        res = broker.start_managed_turn(
            "group-rpc-err",
            run_id="run-rpc-err",
            prompt="hello",
            cwd=self.cwd,
            run_dir=run_dir,
            cmd=[sys.executable, "-u", "-c", failing_server],
            env=env,
        )
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["reason_code"], "rpc_error")
        diag = res.get("diagnostic_output") or ""
        self.assertIn("-32600", diag)
        self.assertIn("provider name must not be empty", diag)
        self.assertNotIn("SECRET_TOKEN_ABC", diag)
        self.assertNotIn("sk-proj-LEAKTEST1234567890", diag)
        log_path = run_dir / "codex.log"
        self.assertTrue(log_path.is_file())
        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("-32600", log_text)
        self.assertIn("provider name must not be empty", log_text)
        self.assertIn("detail=missing_name", log_text)
        self.assertNotIn("SECRET_TOKEN_ABC", log_text)
        self.assertNotIn("sk-proj-LEAKTEST1234567890", log_text)
        self.assertNotIn("ENV_SECRET_DIAG_999", log_text)

    @unittest.skipUnless(os.name == "nt", "Windows console suppression flags")
    def test_windows_broker_spawn_uses_create_no_window_not_detached_process(self):
        from unittest import mock
        import runtime_broker as rb
        captured: dict[str, object] = {}

        class _AbortSpawn(RuntimeError):
            pass

        def fake_popen(*args, **kwargs):
            captured.update(kwargs)
            raise _AbortSpawn("captured")

        spawn_dir = self.root / "spawn-flags-data"
        with mock.patch.object(rb.subprocess, "Popen", side_effect=fake_popen):
            with self.assertRaises(_AbortSpawn):
                rb.start_or_connect_broker(spawn_dir)

        flags = int(captured.get("creationflags") or 0)
        self.assertTrue(flags & subprocess.CREATE_NO_WINDOW, f"missing CREATE_NO_WINDOW in {flags:#x}")
        self.assertTrue(flags & subprocess.CREATE_NEW_PROCESS_GROUP, f"missing CREATE_NEW_PROCESS_GROUP in {flags:#x}")
        self.assertFalse(flags & subprocess.DETACHED_PROCESS, f"DETACHED_PROCESS causes black console popups: {flags:#x}")
        si = captured.get("startupinfo")
        self.assertIsNotNone(si)
        self.assertTrue(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
        self.assertEqual(si.wShowWindow, subprocess.SW_HIDE)


    def test_ping_version_and_shutdown_if_idle_hot_handoff(self):
        from unittest import mock
        import runtime_broker as rb

        handoff_dir = self.data
        broker = self.broker()
        server = RuntimeBrokerServer(handoff_dir, broker=broker, server_version="1.7.4", server_commit="1" * 40)
        server.start()
        self.addCleanup(server.close)

        client = RuntimeBrokerClient(handoff_dir, connect_timeout=3.0)
        self.addCleanup(client.close)
        pong = client.ping()
        self.assertEqual(pong["version"], "1.7.4")
        self.assertEqual(pong["commit"], "1" * 40)
        self.assertEqual(pong["active_runs"], 0)

        # While a run is active, shutdown_if_idle refuses and start_or_connect_broker reuses with version_mismatch=True.
        run = self.start(broker, group="grp-busy", run="run-busy")
        self.assertEqual(client.ping()["active_runs"], 1)
        busy_resp = client.shutdown_if_idle()
        self.assertFalse(busy_resp["ok"])
        self.assertFalse(busy_resp["shutdown"])
        self.assertEqual(busy_resp["reason_code"], "broker_busy")

        reused = rb.start_or_connect_broker(handoff_dir, expected_version="1.7.6", expected_commit="2" * 40)
        self.addCleanup(reused.close)
        self.assertTrue(reused.version_mismatch)
        self.assertEqual(reused.version_mismatch_detail["running_version"], "1.7.4")
        self.assertEqual(reused.version_mismatch_detail["active_runs"], 1)

        # Complete the active run so broker becomes idle, then verify automatic idle shutdown + spawn attempt.
        self.peer(broker, run).request("test/complete", {"final": '{"ok":true}'})
        eventually(lambda: broker.active_run_count() == 0)

        spawned: list[list[str]] = []

        class _SpawnObserved(RuntimeError):
            pass

        def fake_popen(cmd, **kwargs):
            spawned.append(list(cmd))
            raise _SpawnObserved("spawned replacement broker")

        with mock.patch.object(rb.subprocess, "Popen", side_effect=fake_popen):
            with self.assertRaises(_SpawnObserved):
                rb.start_or_connect_broker(handoff_dir, expected_version="1.7.6", expected_commit="2" * 40)

        self.assertEqual(len(spawned), 1)
        eventually(lambda: server._closed)

    def test_fifo_notifications_preserve_completed_commands_on_immediate_turn_complete(self):
        broker = self.broker()
        run = self.start(broker, group="grp-fifo", run="run-fifo")
        peer = self.peer(broker, run)
        # Emit command start + complete immediately followed by turn/completed on stdout; FIFO queue must keep command count.
        peer.request("test/command", {})
        peer.request("test/complete", {"final": '{"ok":true}'})
        done = eventually(lambda: broker.get_run("run-fifo") if broker.get_run("run-fifo")["status"] == "done" else None)
        self.assertGreaterEqual(done["completed_commands"], 1)
        self.assertIsNone(done["in_flight_command"])
        journal = json.loads((self.data / "broker-control" / "grp-fifo.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(journal["runs"]["run-fifo"].get("completed_commands", 0), 1)

    def test_lenient_handoff_accepts_plain_text_and_valid_json_without_false_failure(self):
        broker = self.broker()
        run_plain = broker.start_managed_turn(
            "grp-lenient-plain", run_id="run-lenient-plain", prompt="human followup",
            turn_options={"output_schema": None}, lenient_handoff=True, **self.launch,
        )
        self.peer(broker, run_plain).request("test/complete", {"final": "这里直接改第 12 行即可 {ok: true}"})
        done_plain = eventually(
            lambda: broker.get_run("run-lenient-plain")
            if broker.get_run("run-lenient-plain")["status"] in ("done", "error") else None
        )
        self.assertEqual(done_plain["status"], "done")
        self.assertIsNone(done_plain.get("reason_code"))
        self.assertIsNone(done_plain.get("handoff_failure_reason"))
        self.assertEqual(done_plain["result"], "这里直接改第 12 行即可 {ok: true}")

        valid_handoff = json.dumps({
            "status": "partial", "summary": "Checked files and left one note",
            "changed_files": ["a.py"], "verification": [], "risks": [], "next_steps": ["verify"],
        })
        run_json = broker.start_managed_turn(
            "grp-lenient-json", run_id="run-lenient-json", prompt="human followup json",
            turn_options={"output_schema": None}, lenient_handoff=True, **self.launch,
        )
        self.peer(broker, run_json).request("test/complete", {"final": valid_handoff})
        done_json = eventually(
            lambda: broker.get_run("run-lenient-json")
            if broker.get_run("run-lenient-json")["status"] in ("done", "partial", "error") else None
        )
        self.assertEqual(done_json["status"], "partial")
        self.assertIsNone(done_json.get("handoff_failure_reason"))
        self.assertIsInstance(done_json["result"], dict)
        self.assertEqual(done_json["result"]["summary"], "Checked files and left one note")

    def test_group_lock_not_held_across_blocking_start_reconcile_and_interrupt_rpcs(self):
        from unittest import mock

        turn_start_entered = threading.Event()
        turn_start_release = threading.Event()
        thread_read_entered = threading.Event()
        thread_read_release = threading.Event()
        interrupt_entered = threading.Event()
        interrupt_release = threading.Event()

        class _BlockingRpcClient:
            def __init__(self, *_args, **_kwargs):
                self._closed = False
                self._disconnected = False
                self._broker_initialized = False
                self.last_used = time.monotonic()
                self.process = mock.Mock(poll=mock.Mock(return_value=None))

            def initialize(self):
                return {"capabilities": {}}

            def thread_start(self, **_kwargs):
                return {"thread": {"id": "019c0000-0000-7000-8000-000000000555", "turns": []}}

            def turn_start(self, _thread_id, _inputs, **_kwargs):
                turn_start_entered.set()
                turn_start_release.wait(timeout=5.0)
                return {"turn": {"id": "turn-lock-test", "status": "inProgress"}}

            def thread_read(self, _thread_id, include_turns=False):
                thread_read_entered.set()
                thread_read_release.wait(timeout=5.0)
                return {"thread": {"id": "019c0000-0000-7000-8000-000000000555", "turns": [
                    {"id": "turn-lock-test", "status": "inProgress"},
                ]}}

            def turn_interrupt(self, _thread_id, _turn_id):
                interrupt_entered.set()
                interrupt_release.wait(timeout=5.0)
                return {"ok": True}

            def stderr_tail(self, _limit=16):
                return []

            def close(self):
                self._closed = True

        pool = AppServerPool(max_clients=3, client_factory=_BlockingRpcClient)
        broker = self.broker(pool=pool)

        start_result: dict[str, object] = {}

        def run_start():
            start_result["view"] = broker.start_managed_turn(
                "grp-nonblock", run_id="run-nonblock", prompt="hello",
                run_dir=self.root / "run-nonblock", **self.launch,
            )

        t_start = threading.Thread(target=run_start, daemon=True)
        t_start.start()
        self.assertTrue(turn_start_entered.wait(timeout=3.0))

        # 1) While turn_start is blocked, get_run and group.lock acquisition must NOT block.
        group = broker._group("grp-nonblock")
        self.assertTrue(group.lock.acquire(timeout=0.5), "group.lock was held during blocking turn_start RPC")
        group.lock.release()
        mid_view = broker.get_run("run-nonblock")
        self.assertEqual(mid_view["status"], "starting")

        turn_start_release.set()
        t_start.join(timeout=3.0)
        self.assertEqual(start_result["view"]["status"], "running")

        # 2) While reconcile_run's thread_read is blocked, group.lock must NOT be held.
        t_reconcile = threading.Thread(target=lambda: broker.reconcile_run("run-nonblock"), daemon=True)
        t_reconcile.start()
        self.assertTrue(thread_read_entered.wait(timeout=3.0))
        self.assertTrue(group.lock.acquire(timeout=0.5), "group.lock was held during blocking thread_read RPC")
        group.lock.release()
        thread_read_release.set()
        t_reconcile.join(timeout=3.0)

        # 3) While interrupt_turn's turn_interrupt is blocked, group.lock must NOT be held.
        t_interrupt = threading.Thread(target=lambda: broker.interrupt_turn("run-nonblock"), daemon=True)
        t_interrupt.start()
        self.assertTrue(interrupt_entered.wait(timeout=3.0))
        self.assertTrue(group.lock.acquire(timeout=0.5), "group.lock was held during blocking turn_interrupt RPC")
        group.lock.release()
        self.assertEqual(broker.get_run("run-nonblock")["status"], "interrupting")
        interrupt_release.set()
        t_interrupt.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
