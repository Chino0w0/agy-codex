"""Live pulse through the real Broker, app-server callbacks and OS-local IPC."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

if __package__:
    from .test_runtime_broker import FAKE
else:
    from test_runtime_broker import FAKE

import codex_catalog
from codex_app_server_client import AppServerError
from codex_pulse import STALL_SECONDS
from runtime_broker import RuntimeBroker, RuntimeBrokerClient, RuntimeBrokerServer


class BrokerPulseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="agy-pulse-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        home, _ = codex_catalog.ensure_private_codex_home_with_receipt(self.data, self.root / "unused-home")
        self.env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH") if k in os.environ}
        self.marker = "redaction-fixture-value"
        self.env.update(CODEX_HOME=str(home), TEMP=str(self.root), TMP=str(self.root), DEMO_SECRET=self.marker)
        self.server = RuntimeBrokerServer(self.data).start()
        self.addCleanup(self.server.close)
        self.broker = self.server.broker
        self.client = RuntimeBrokerClient(self.data)
        self.addCleanup(self.client.close)
        self.run = self._start("first")
        self.peer = self.broker._run("first").client
        self.identity = {"threadId": self.run["thread_id"], "turnId": self.run["turn_id"]}

    def _start(self, rid):
        run = self.client.start_managed_turn(
            f"group-{rid}", run_id=rid, cwd=self.root, prompt="local pulse check", env=self.env,
            cmd=[sys.executable, "-I", "-B", "-u", "-c", FAKE, str(self.root)],
        )
        self.assertEqual(run.get("status"), "running")
        return run

    def _emit(self, method, **params):
        self.peer.on_notification(method, {**self.identity, **params})

    def _command(self, index, code=1, command=None):
        self._emit("item/completed", item={
            "id": f"cmd-{index}", "type": "commandExecution", "command": command or f"check {index}",
            "exitCode": code, "aggregatedOutput": f"line {index}\n{self.marker}",
        })

    def _wait(self, seq, timeout=0):
        return self.client.wait_for_events(["first"], after_guidance_seq={"first": seq}, timeout=timeout)

    def test_final_answer_is_reserved_for_completion_not_live_commentary(self):
        self._emit("item/completed", item={"id": "note", "type": "agentMessage", "text": "review in progress"})
        for phase in ("final_answer", "finalAnswer"):
            self._emit("item/completed", item={"id": phase, "type": "agentMessage", "phase": phase,
                                              "text": f"only for completion: {phase}"})
            view = self.client.get_run("first")
            self.assertEqual(view["latest_commentary"], "review in progress")
            self.assertEqual(len(view["recent_steps"]), 1)
            self.assertNotIn("only for completion", json.dumps(view))
        # 完成帧没有 items，验证私有消息缓冲仍能交付最终答案。
        self.peer.request("test/complete", {})
        terminal = self.client.wait_for_events(["first"], timeout=3)["runs"][0]
        self.assertEqual(terminal["result"], "only for completion: finalAnswer")

    def test_anonymous_replay_requires_another_start_for_the_same_command(self):
        command = {"type": "commandExecution", "command": "check", "exitCode": 1}
        for count in range(1, 4):
            self._emit("item/started", item=command)
            self._emit("item/completed", item=command)
            self._emit("item/completed", item=command)
            view = self.client.get_run("first")
            self.assertEqual((view["completed_commands"], view["consecutive_command_failures"]), (count, count))
            self.assertEqual(view["guidance_seq"], int(count == 3))

    def test_compact_redacted_events_are_turn_scoped_and_bounded(self):
        self._emit("item/completed", item={"id": "msg", "type": "agentMessage",
                                          "text": f"reading\n\x1b[31mlogs {self.marker} " + "x" * 300})
        msg = self.client.get_run("first")
        self.assertEqual(msg["latest_event"]["kind"], "commentary")
        self.assertIn("reading logs", msg["latest_commentary"])
        self.assertLessEqual(len(msg["latest_commentary"]), 160)
        self._emit("item/completed", item={"id": "plan", "type": "plan", "text": "plan text"})
        self.assertEqual(self.client.get_run("first")["latest_commentary"], "plan text")
        self._emit("turn/plan/updated", plan=[
            {"step": "done", "status": "completed"},
            {"step": f"verify\nresults {self.marker} reply_token demo-placeholder", "status": "inProgress",
             "private": "discard-me"},
        ])
        self._emit("item/completed", turnId="previous", item={"type": "agentMessage", "text": "wrong turn"})
        self._emit("item/completed", threadId="other", item={"type": "agentMessage", "text": "wrong thread"})
        self._emit("item/reasoning/textDelta", delta="not commentary")
        self._emit("item/started", item={"id": "cmd-0", "type": "commandExecution",
                                        "command": "check 0 --api-key demo-cli-placeholder"})
        active = self.client.get_run("first")
        self.assertEqual(active["latest_event"]["kind"], "command")
        self.assertIn("check 0", active["recent_steps"][-1])
        self.assertIn("check 0", active["in_flight_command"])
        self.assertNotIn("demo-cli-placeholder", json.dumps(active))
        for n in range(8):
            self._command(n, command=f"check {n} {self.marker} " + "a" * 300)
        view = self.client.get_run("first")
        self.assertIn("verify results", view["latest_commentary"])
        self.assertEqual(len(view["recent_steps"]), 5)
        self.assertTrue(0 < len(view["recent_errors"]) <= 5)
        self.assertIn("check 7", view["recent_steps"][-1])
        self.assertIn("exit=1", view["recent_steps"][-1])
        self.assertTrue(all(len(s) <= 120 and "\n" not in s for s in view["recent_steps"]))
        self.assertLessEqual(set(view["latest_event"]), {"kind", "text"})
        self.assertLessEqual(len(view["latest_event"]["text"]), 120)
        self.assertNotIn("telemetry", self._wait(0)["runs"][0])
        ledger = (self.data / "broker-control" / "group-first.json").read_text(encoding="utf-8")
        for sentinel in (self.marker, "demo-placeholder", "discard-me", "wrong turn", "wrong thread", "not commentary"):
            self.assertNotIn(sentinel, json.dumps(view) + ledger)
        self.assertNotIn("aggregatedOutput", ledger)
        self.assertNotIn("activity_events", ledger)

    def test_third_failure_wakes_sleeping_ipc_waiters_once_and_can_rearm(self):
        self._command(1)
        self._command(1)  # 重放同一完成通知，不应提前触发第三次失败。
        self._command(2)
        before = self._wait(0)
        self.assertEqual(before["wake_reason"], "timeout")
        self.assertEqual(before["runs"][0]["consecutive_command_failures"], 2)
        sleeping = threading.Event()
        wait = self.broker._changed.wait
        waiters = set()

        def observe_sleep(timeout):
            # 仅观察入睡时机，仍由原 Condition 阻塞和通知，不伪造返回值。
            waiters.add(threading.get_ident())
            if len(waiters) == 2:
                sleeping.set()
            return wait(timeout)

        with mock.patch.object(self.broker._changed, "wait", observe_sleep), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self._wait, 0, 5) for _ in range(2)]
            self.assertTrue(sleeping.wait(2))
            self.peer._dispatch_notification("item/completed", {**self.identity, "item": {
                "type": "command_execution", "id": "cmd-3", "command": "check 3", "exit_code": 2,
                "aggregated_output": "missing input",
            }})
            for pending in futures:
                page = pending.result(timeout=2)
                self.assertEqual(page["wake_reason"], "needs_guidance")
                view = page["runs"][0]
                self.assertEqual((view["guidance_seq"], view["consecutive_command_failures"]), (1, 3))
                self.assertIn("missing input", view["recent_errors"][-1])
        self._command(4)
        start = time.monotonic()
        self.assertEqual(self._wait(1, 0.08)["wake_reason"], "timeout")
        self.assertGreaterEqual(time.monotonic() - start, 0.06)
        self._command(5, 0)
        self.assertEqual(self.client.get_run("first")["consecutive_command_failures"], 0)
        for i in (6, 7, 8):
            self._command(i)
        self.assertEqual(self._wait(1)["runs"][0]["guidance_seq"], 2)

    def test_full_command_identity_loop_and_invalid_exit_reset(self):
        common = "check " + "a" * 310
        for i in range(4):
            self._command(i, command=f"{common} {i}")
        # 不同命令只因展示截断而看起来一样，不应额外报循环。
        view = self.client.get_run("first")
        self.assertEqual((view["health"], view["guidance_seq"]), ("healthy", 1))
        for i in range(4, 8):
            self._command(i, command="same command")
        page = self._wait(1)
        self.assertEqual(page["wake_reason"], "needs_guidance")
        loop = page["runs"][0]
        self.assertEqual((loop["health"], loop["guidance_seq"]), ("loop_warning", 2))
        self.assertIn("same command", loop["health_reason"])
        self._command(8, command="same command")
        self.assertEqual(self._wait(2)["wake_reason"], "timeout")
        for i, invalid in enumerate((None, True, "1")):
            self._command(f"invalid-{i}", invalid)
            view = self.client.get_run("first")
            self.assertEqual((view["health"], view["consecutive_command_failures"]), ("healthy", 0))
            self._command(f"failed-{i}")

    def test_tool_start_complete_counts_once_and_arguments_stay_private(self):
        for i in range(6):
            args = {"query": "unpublished-argument", "n": 2}
            item = {"id": f"tool-{i}", "type": "mcpToolCall", "server": "demo", "tool": "search",
                    "arguments": args if i % 2 else json.dumps(args, sort_keys=True)}
            self._emit("item/started", item=item)
            self._emit("item/completed", item={**item, "status": "failed", "error": {"message": "no access"}})
            if i < 5:
                self.assertEqual(self._wait(0)["wake_reason"], "timeout")
        view = self.client.get_run("first")
        self.assertEqual(view["latest_event"]["kind"], "tool")
        self.assertIn("[tool] mcp:demo.search", view["recent_steps"][-1])
        self.assertIn("no access", view["recent_errors"][-1])
        self.assertEqual((view["completed_commands"], view["consecutive_command_failures"]), (6, 0))
        self.assertEqual((view["health"], view["guidance_seq"]), ("loop_warning", 1))
        self.assertEqual(self._wait(0)["wake_reason"], "needs_guidance")
        self.assertEqual(self._wait(1)["wake_reason"], "timeout")
        ledger = (self.data / "broker-control" / "group-first.json").read_text(encoding="utf-8")
        self.assertNotIn("unpublished-argument", json.dumps(view) + ledger)

    def test_stall_uses_real_condition_deadline_then_rearms_on_activity(self):
        run = self.broker._run("first")
        with self.broker._group("group-first").lock:
            run.last_activity_at = time.time() - STALL_SECONDS + 0.2
        started = time.monotonic()
        page = self._wait(0, 3)
        elapsed = time.monotonic() - started
        self.assertEqual(page["wake_reason"], "needs_guidance")
        self.assertLess(elapsed, 2)
        self.assertGreater(elapsed, 0.1)
        self.assertEqual(page["runs"][0]["health"], "stalled")
        self.assertEqual(self._wait(1, 0.05)["wake_reason"], "timeout")
        self._emit("item/plan/delta", delta="unpublished fragment")
        self.assertEqual(self.client.get_run("first")["health"], "healthy")
        with self.broker._group("group-first").lock:
            run.last_activity_at = time.time() - STALL_SECONDS - 1
        self.assertEqual(self._wait(1)["runs"][0]["guidance_seq"], 2)

    def test_scoped_cursor_no_lost_wakeup_between_scan_and_sleep(self):
        self._start("second")
        self._command(1)
        self._command(2)
        first_read = threading.Event()
        original_view = self.broker._view

        def observe_read(group, run):
            view = original_view(group, run)
            if view["run_id"] == "first":
                first_read.set()
            return view

        # 锁住第二组，让通知准确落在扫描第一组之后、Condition.wait 之前。
        ids = ["first", "second"]
        with mock.patch.object(self.broker, "_view", observe_read), ThreadPoolExecutor(1) as pool:
            with self.broker._group("group-second").lock:
                pending = pool.submit(self.client.wait_for_events, ids, timeout=5, after_guidance_seq={"first": 0})
                self.assertTrue(first_read.wait(2))
                self._command(3)
            self.assertEqual(pending.result(timeout=2)["wake_reason"], "needs_guidance")
        for params in ({}, {"after_guidance_seq": {}}, {"after_guidance_seq": {"second": 0}},
                       {"after_guidance_seq": {"first": 1, "second": 0}}):
            self.assertEqual(self.client.wait_for_events(ids, timeout=0, **params)["wake_reason"], "timeout")

    def test_invalid_cursors_and_control_terminal_priority(self):
        for bad in (0, [], {"first": -1}, {"first": False}, {"first": 0.5}, {"first": "0"}):
            with self.subTest(bad=bad), self.assertRaises(AppServerError) as error:
                self.client.wait_for_events(["first"], after_guidance_seq=bad, timeout=0)
            self.assertEqual(error.exception.reason_code, "invalid_request")
        for i in range(3):
            self._command(i)
        control = self.client.steer_turn(
            "group-first", run_id="first", expected_turn_id=self.run["turn_id"], expected_control_seq=0,
            actor="agent", request_id="steer-pulse", prompt="check upstream",
        )
        self.assertEqual(control["control_seq"], 1)
        page = self.client.wait_for_events(["first"], after_control_seq=0, after_guidance_seq={"first": 0}, timeout=0)
        self.assertEqual(page["wake_reason"], "control_changed")
        self.assertEqual(page["control_events"]["first"][0]["kind"], "steer")
        self.assertEqual(self._wait(0)["wake_reason"], "needs_guidance")
        self.peer.request("test/complete", {})
        self.assertEqual(self.client.wait_for_events(["first"], timeout=3)["wake_reason"], "terminal")
        self.assertEqual(self._wait(0)["wake_reason"], "terminal")
        record = json.loads((self.data / "broker-control" / "group-first.json").read_bytes())["runs"]["first"]
        self.assertEqual(record["guidance_seq"], 1)
        self.assertNotIn("pulse", record)

    def test_restart_does_not_replay_guidance_and_restores_recovery(self):
        for i in range(4):
            self._command(i, command="repeat")
        self.assertEqual(self._wait(1)["runs"][0]["health"], "loop_warning")
        self._command(4, 0)
        for i in (5, 6, 7):
            self._command(i)
        self.server.close()
        with RuntimeBroker(self.data) as restored:
            view = restored.get_run("first")
            self.assertEqual((view["guidance_seq"], view["consecutive_command_failures"]), (3, 3))
            self.assertEqual(view["health"], "healthy")
            self.assertIn("check 7", view["recent_steps"][-1])
            self.assertNotIn("pulse", view)
            self.assertEqual(restored.wait_for_events(["first"], after_guidance_seq={"first": 3},
                                                      timeout=0)["wake_reason"], "timeout")

    def test_failed_alert_checkpoint_does_not_disable_in_memory_guidance(self):
        self._command(1)
        self._command(2)
        ledger = self.broker._group("group-first")
        with mock.patch.object(ledger, "save_run", side_effect=OSError("read only")) as save:
            self._command(3)
            page = self._wait(0)
            self.assertEqual(page["wake_reason"], "needs_guidance")
            self.assertEqual(page["runs"][0]["guidance_seq"], 1)
            self.assertEqual(self._wait(1, 0.05)["wake_reason"], "timeout")
            self._command(4, 0)
            self.assertEqual(self._wait(1, 0.05)["wake_reason"], "timeout")
            self.assertEqual(save.call_count, 2)
