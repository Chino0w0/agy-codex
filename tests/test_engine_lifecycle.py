"""Integration boundaries for launch, review, shutdown and safe local cleanup."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import stat
import threading
import time
from unittest import mock

try:
    from ._mcp_test_base import McpServerTestBase, codex_run, mcp_server
except ImportError:
    from _mcp_test_base import McpServerTestBase, codex_run, mcp_server

import codex_handoff
import codex_retention
import sidecar_server


class TestEngineLifecycle(McpServerTestBase):
    def test_real_review_process_with_only_stderr_response_and_source_json(self):
        self._init_review_repo()
        fake = self.root / "fake_codex.py"
        fixture = fake.read_text(encoding="utf-8")
        fake.write_text(fixture.replace('if "review" in args:', '''if "review" in args:
    print("session id: 01234567-89ab-cdef-0123-456789abcdef", file=sys.stderr)
    print("exec", file=sys.stderr)
    print('{"type":"turn.failed","message":"from code"}', file=sys.stderr)
    for i in range(650):
        print(str(i) + ": invalidate selectionError: invalidOpMessage", file=sys.stderr)
    print("codex", file=sys.stderr)
    print("The change preserves semantics.", file=sys.stderr)
    print("tokens used", file=sys.stderr)
    print("1,234", file=sys.stderr)
    sys.exit(0)
if "review" in args:'''), encoding="utf-8", newline="\n")
        state = self.manager.start_run({"cwd": str(self.workdir), "review_target": {"kind": "uncommitted"}})
        self.assertTrue(state.done_event.wait(10))
        self.assertEqual(state.status, "done")
        self.assertEqual(state.last_agent_message, "The change preserves semantics.")
        self.assertEqual(state.session_id, "01234567-89ab-cdef-0123-456789abcdef")
        self.assertIn("--uncommitted @", state.task_prompt)
        self.assertFalse(state.saw_turn_failed or state.recent_errors)
        self.assertFalse([e for e in state.events if e["kind"] in ("log", "error")])

    def test_streaming_header_and_review_error_allowlist(self):
        state = self._test_state(review_target={"kind": "uncommitted"})
        sid = "01234567-89ab-cdef-0123-456789abcdef"
        self.manager._handle_worker_line(state, "session id: " + sid, True, deque())
        self.assertEqual(state.session_id, sid)
        for line in ("401: }", " +403: return null;", "429- invalid", "-Error: foo", "  fatal: bar", "selectionError:"):
            self.manager._handle_worker_line(state, line, True, deque())
        self.assertFalse(state.recent_errors)
        self.manager._handle_worker_line(state, "ERROR upstream unavailable", True, deque())
        self.assertEqual(len(state.recent_errors), 1)
        self.assertIsNone(mcp_server._ERROR_LINE_RE.search("401: }"))
        self.assertIsNotNone(mcp_server._ERROR_LINE_RE.search("HTTP 401 Unauthorized"))

    def test_read_only_staged_attachments_destroy_and_prune(self):
        source = self.workdir / "context.txt"
        source.write_bytes(b"m" * 20000)
        for rid in ("destroy", "prune"):
            folder = self._write_lifecycle_state(rid, finished_at=time.time() - 100000).parent
            batch = codex_handoff.stage_handoff_batch(folder, 1, cwd=self.workdir, context_files=[source.name])
            attachment = Path(batch["context_items"][0]["staged_path"])
            self.assertFalse(attachment.stat().st_mode & stat.S_IWRITE)
            if rid == "destroy":
                self.assertEqual(self.manager.destroy_run(rid)["destroyed_ids"], [rid])
            else:
                result = codex_retention.prune_expired_runs(self.data_dir)
                self.assertEqual(result["pruned_run_ids"], [rid])
            self.assertFalse(folder.exists())
        self.assertTrue(source.is_file())
        self.assertTrue(source.stat().st_mode & stat.S_IWRITE)

    def test_capacity_preflight_and_broker_rejection_leave_no_new_worktree(self):
        self._init_review_repo()
        manager = self.manager
        broker = manager.broker = mock.Mock()
        params = {"cwd": str(self.workdir), "prompt": "test", "mode": "write", "worktree": "capacity-fixture"}
        broker.active_run_count.return_value = 100
        with mock.patch.object(codex_run, "create_isolated_worktree", wraps=codex_run.create_isolated_worktree) as create:
            with self.assertRaises(mcp_server.CapacityExhaustedError):
                manager.start_run(params)
            create.assert_not_called()
        broker.active_run_count.return_value = 0
        broker.start_managed_turn.return_value = {"status": "error", "reason_code": "pool_capacity"}
        with self.assertRaises(mcp_server.CapacityExhaustedError):
            manager.start_run(params)
        broker.start_managed_turn.assert_called_once()
        args = broker.start_managed_turn.call_args.kwargs
        self.assertNotEqual(args["cwd"], self.workdir)
        self.assertFalse(Path(args["cwd"]).exists())
        self.assertFalse(Path(args["run_dir"]).exists())
        self.assertFalse(manager._read_groups() or manager._runs)
        self.assertTrue((self.workdir / "working.txt").exists())

    def test_group_recovery_and_bad_members_do_not_break_snapshot(self):
        manager = self.manager
        self._write_lifecycle_state("r1", control_seq="bad")
        record = {"head_run_id": "r1", "turns": ["r1"], "session_id": "kept"}
        manager._write_groups({"g": record, "broken": {"turns": None}, "bad": "not an object"})
        self.assertEqual(manager._read_groups(), {"g": record})
        state = self._test_state("r1", thread_group_id="g", session_id=None)
        manager._record_group_session(state)
        self.assertEqual(manager._read_groups()["g"]["session_id"], "kept")
        for raw in (b"not JSON", b"\xff"):
            manager._groups_path.write_bytes(raw)
            self.assertEqual(manager._read_groups(), {})
            self.assertTrue(list(sidecar_server._iter_runs(self.data_dir, manager)))
            self.assertEqual([x["run_id"] for x in manager.list_runs(_prune=False)], ["r1"])
            self.assertEqual(manager._groups_path.read_bytes(), raw)

    def test_cannot_close_active_or_raced_group(self):
        manager = self.manager
        for status in ("starting", "interrupting"):
            self._write_lifecycle_state("r1", status=status, backend="broker")
            manager._write_groups({"g": {"head_run_id": "r1", "turns": ["r1"], "closed": False}})
            with self.assertRaisesRegex(ValueError, "running"):
                manager.close_runs(["r1"], closed_by="user")
            self.assertFalse(manager._read_groups()["g"]["closed"])
        self._write_lifecycle_state("r1", status="done")
        with mock.patch.object(manager, "_close_run_states", return_value={"closed_ids": [], "skipped_running_ids": ["r1"]}):
            self.assertEqual(manager.close_runs(["r1"], closed_by="user")["closed_group_ids"], [])
        self.assertFalse(manager._read_groups()["g"]["closed"])

    def test_live_transport_loss_keeps_journal(self):
        manager = self.manager
        journal = self.data_dir / "broker-control/g.json"
        journal.parent.mkdir(exist_ok=True)
        journal.write_bytes(b"{}")
        manager.broker = mock.Mock()
        manager.broker.forget_group.side_effect = ConnectionError()
        with self.assertRaises(RuntimeError):
            manager._delete_broker_group_journal("g", strict=True)
        self.assertFalse(manager._delete_broker_group_journal("g"))
        self.assertTrue(journal.exists())

    def test_shutdown_releases_broker_wait_without_replay(self):
        manager = self.manager
        entered, release = threading.Event(), threading.Event()
        self._write_lifecycle_state("r1", backend="broker", status="running")
        broker = manager.broker = mock.Mock()
        broker.get_run.return_value = {"status": "running"}

        def wait(*args, **kwargs):
            entered.set()
            release.wait(5)
            return {"wake_reason": "timeout"}

        broker.wait_for_events.side_effect = wait
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(manager.wait_runs, ["r1"], timeout=120)
            try:
                self.assertTrue(entered.wait(2))
                manager.shutdown()
                with self.assertRaisesRegex(ValueError, "shutting down"):
                    waiting.result(1)
            finally:
                release.set()
        broker.wait_for_events.assert_called_once()

    def test_completed_stop_never_claims_cancellation(self):
        run = self._runtime_tool("start_codex_task", cwd=str(self.workdir), prompt="check", mode="read-only")
        self.assertEqual(self.manager.wait_runs([run["run_id"]], timeout=10)["status"], "done")
        reply = self._call_tool_raw(252, "stop_codex_task", {
            "run_id": run["run_id"], "reply_token": run["reply_token"],
        })["result"]
        self.assertEqual(reply["structuredContent"]["status"], "done")
        self.assertIn("already finished (status=done); no stop issued", reply["content"][0]["text"])

    def test_wait_publishes_handoff_and_terminal_status_together_without_holding_state_lock(self):
        entered, release = threading.Event(), threading.Event()
        collect = codex_handoff.collect_reverse_handoff

        def slow_git(*args, **kwargs):
            entered.set()
            release.wait(6)
            return collect(*args, **kwargs)

        with mock.patch.object(codex_handoff, "collect_reverse_handoff", side_effect=slow_git):
            state = self.manager.start_run({"cwd": str(self.workdir), "prompt": "check", "mode": "read-only"})
            try:
                self.assertTrue(entered.wait(4))
                self.assertTrue(state.lock.acquire(timeout=0.5))
                try:
                    self.assertEqual(state.status, "running")
                finally:
                    state.lock.release()
            finally:
                release.set()
            result = self.manager.wait_runs([state.run_id], timeout=5)
            self.assertEqual(result["status"], "done")
            self.assertEqual(result["reverse_handoff"]["source"], "model_reported")
