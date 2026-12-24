"""Exercise the exec consumer, live condition, persisted snapshots and actual Broker mirror."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

if __package__:
    from ._mcp_test_base import McpServerTestBase
    from .test_runtime_broker import FAKE, eventually
else:
    from _mcp_test_base import McpServerTestBase
    from test_runtime_broker import FAKE, eventually

import codex_catalog
from codex_pulse import Pulse, STALL_SECONDS
from runtime_broker import RuntimeBroker


class TestExecPulse(McpServerTestBase):
    def emit(self, state, item, phase="completed"):
        line = json.dumps({"type": "item." + phase, "item": item})
        self.manager._handle_worker_line(state, line, False, deque())

    @staticmethod
    def command(n, code=1, label=None):
        return {"id": f"c{n}", "type": "command_execution", "command": label or f"check {n}",
                "exit_code": code, "aggregated_output": f"missing input {n}"}

    def test_compact_jsonl_pulse_plan_tools_and_detached_snapshot(self):
        state = self._test_state()
        marker = "private-fixture-value"
        self.emit(state, {"type": "agent_message", "text": f"review\ncaller\tapi_key={marker}"})
        self.assertIn("review caller", state.to_summary_dict()["latest_commentary"])
        self.emit(state, {"type": "todo_list", "items": [
            {"text": "old", "completed": True}, {"text": f"verify\nresults Bearer {marker} " + "x" * 240},
        ]}, "updated")
        self.emit(state, {"type": "plan", "text": "\n "})
        self.emit(state, {"type": "reasoning", "text": "private-thought"})
        self.emit(state, {"type": "agent_message", "text": '{"status":"done","summary":"private-result"}'})
        for n in range(7):
            cmd = self.command(n, label=f"lint {n} password={marker} " + "x" * 160)
            cmd["aggregated_output"] = f"missing input {n}\r\nreply_token={marker}"
            self.emit(state, cmd, "started")
            self.assertIn("cmd started", state.pulse.recent_steps[-1])
            self.emit(state, cmd)
        self.emit(state, {"type": "mcp_tool_call", "tool": "inspect", "server": "local", "id": "tool",
                          "arguments": {"query": "private-argument"}, "result": {"content": [{"text": "private-output"}]}})
        summary = state.to_summary_dict()
        self.assertEqual(summary["latest_event"], {"kind": "tool", "text": "[tool] mcp:local.inspect"})
        self.assertIn("verify results", summary["latest_commentary"])
        self.assertLessEqual(len(summary["latest_commentary"]), 160)
        self.assertEqual(len(summary["recent_steps"]), 5)
        self.assertEqual(len(summary["recent_errors"]), 5)
        self.assertIn("[cmd exit=1] lint 6", summary["recent_steps"][-2])
        self.assertTrue(all(len(s) <= 120 and s.isprintable() for s in summary["recent_steps"]))
        self.assertTrue(all(len(s) <= 300 and s.isprintable() for s in summary["recent_errors"]))
        view = state.pulse.snapshot()
        for hidden in (marker, "private-thought", "private-result", "private-argument", "private-output"):
            self.assertNotIn(hidden, json.dumps(view))
        summary["latest_event"].clear()
        summary["recent_steps"].clear()
        summary["recent_errors"].clear()
        self.assertEqual(state.pulse.snapshot(), view)

    def test_space_separated_flags_and_final_answer_never_enter_persisted_pulse(self):
        state = self._test_state()
        marker = "opaque-fixture-value"
        self.emit(state, {"type": "agent_message", "phase": "commentary",
                          "text": f"verify flags --password '{marker} with spaces'"})
        self.emit(state, {"type": "agent_message", "phase": "final_answer", "text": "final-only"})
        self.assertEqual(state.last_agent_message, "final-only")
        for n in range(4):
            command = self.command(n, label=f"check --api-key {marker} " + "x" * 300 + f" {n}")
            command["aggregated_output"] = f"invalid --reply-token {marker}"
            self.emit(state, command)
        self.emit(state, self.command(4, label=f"review --token {marker}"), "started")
        self.manager._persist_state(state, force=True)
        persisted = self.manager._load_persisted_state(state.run_id)
        self.assertIn("verify flags", persisted["latest_commentary"])
        self.assertEqual((persisted["health"], persisted["guidance_seq"]), ("healthy", 1))
        self.assertIn("review", persisted["in_flight_command"])
        for forbidden in ("final-only", marker, "with spaces"):
            self.assertNotIn(forbidden, json.dumps(persisted))

    def test_only_new_nonzero_completions_count_and_wake_outside_run_lock(self):
        state = self._test_state()
        cond = self.manager._any_done_cond
        original = cond.notify_all
        notifications = []

        def observe():
            notifications.append((state.lock._is_owned(), cond._is_owned(), self.manager._guidance_generation))
            original()

        with mock.patch.object(cond, "notify_all", observe):
            self.emit(state, self.command(0))
            self.emit(state, self.command(1))
            self.emit(state, self.command(2), "started")
            for phase in ("started", "completed"):
                self.emit(state, self.command(1), phase)
            self.assertEqual(state.in_flight_command, "check 2")
            self.assertEqual((state.completed_commands, state.consecutive_command_failures), (2, 2))
            self.assertEqual(notifications, [])
            self.emit(state, self.command(2, -1))
            saved = self.manager._load_persisted_state(state.run_id)
            self.assertEqual((saved["guidance_seq"], saved["consecutive_command_failures"]), (1, 3))
            for n in range(3, 8):
                self.emit(state, self.command(n))
            self.assertEqual(notifications, [(False, True, 1)])
            for n, code in enumerate((0, None, False, True, "1"), 10):
                self.emit(state, self.command(n, code))
                self.assertEqual(state.consecutive_command_failures, 0)
                self.emit(state, self.command(n + 10))
            for n in range(30, 35):
                self.emit(state, self.command(n, label="repeat"))
            row = state.to_summary_dict()
            self.assertEqual((row["guidance_seq"], row["health"]), (3, "loop_warning"))
            self.assertIn("连续 5 次", row["health_reason"])
            self.assertEqual(notifications, [(False, True, n) for n in range(1, 4)])
            self.assertFalse(state.done_event.is_set())

    def test_unobserved_stall_has_its_own_sequence_before_next_failure(self):
        state = self._test_state()
        for n in range(2):
            self.emit(state, self.command(n))
        with state.lock:
            state.last_activity_at = time.time() - STALL_SECONDS - 1
        self.emit(state, self.command(2))
        row = self.manager._load_persisted_state(state.run_id)
        self.assertEqual((row["health"], row["guidance_seq"], row["consecutive_command_failures"]), ("healthy", 2, 3))
        with state.lock:
            state.last_activity_at = time.time() - STALL_SECONDS - 1
        for _ in range(3):
            self.assertEqual(state.to_summary_dict()["guidance_seq"], 3)
        self.manager._handle_worker_line(state, "ordinary output", True, deque())
        self.assertEqual(state.to_summary_dict()["health"], "healthy")
        self.assertEqual(state.guidance_seq, 3)

    def test_idle_flushes_only_the_last_throttled_progress_snapshot(self):
        state = self._test_state("burst")
        self.manager._persist_state(state, force=True)
        baseline = state._written_seq
        for n in range(3):
            self.emit(state, {"type": "agent_message", "text": f"progress {n}"})
        self.manager._publish_exec_progress(state, idle=True)
        self.assertEqual(state._written_seq, baseline)
        self.assertEqual(self.manager._load_persisted_state(state.run_id)["latest_commentary"], "")
        # 只推进已有写盘节流窗口，不改活动时间。空闲轮询应当只补写一次，不能每个窗口都写。
        for _ in range(5):
            state._last_state_write -= 1
            self.manager._publish_exec_progress(state, idle=True)
        saved = self.manager._load_persisted_state(state.run_id)
        self.assertEqual((saved["latest_commentary"], saved["seq"]), ("progress 2", 3))
        self.assertEqual(state._written_seq, baseline + 1)
        self.assertEqual(self.manager._guidance_generation, 0)

    def test_worker_detects_idle_without_a_waiter_and_flushes_recovery(self):
        state = self._test_state("idle-worker", raw=True)
        folder = self.manager._state_path(state.run_id).parent
        folder.mkdir()
        gate, finish = self.root / "resume", self.root / "finish"
        script = """
import json, sys, time
from pathlib import Path
for gate in sys.argv[1:]:
    while not Path(gate).exists():
        time.sleep(0.01)
    print(json.dumps({'type':'item.completed', 'item':{'type':'agent_message', 'text':'working'}}), flush=True)
"""
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(self.manager._execute_worker, state,
                                 [sys.executable, "-I", "-B", "-c", script, str(gate), str(finish)],
                                 folder / "codex.log", folder / "output.txt", 12)
            try:
                self.assertTrue(state.launch_event.wait(4))
                with state.lock:
                    state.last_activity_at = time.time() - STALL_SECONDS - 1
                # 只读持久快照，不调用会自行计算 health 的状态接口。
                def on_disk():
                    return self.manager._load_persisted_state(state.run_id) or {}

                eventually(lambda: on_disk().get("health") == "stalled")
                self.assertEqual(on_disk()["guidance_seq"], 1)
                self.assertEqual(self.manager._guidance_generation, 1)
                gate.touch()
                eventually(lambda: on_disk().get("latest_commentary") == "working")
                self.assertEqual((on_disk()["guidance_seq"], on_disk()["health"]), (1, "healthy"))
            finally:
                gate.touch()
                finish.touch()
                worker.result(timeout=6)
        self.assertTrue(state.done_event.is_set())
        self.assertEqual(state.status, "done")

    def test_broker_mirror_adopts_view_without_recounting_telemetry(self):
        state = self._test_state("mirror", backend="broker", thread_group_id="group", raw=True)
        home, _ = codex_catalog.ensure_private_codex_home_with_receipt(self.data_dir, self.codex_home)
        env = {key: os.environ[key] for key in ("SYSTEMROOT", "PATH") if key in os.environ}
        env.update(CODEX_HOME=str(home), TEMP=str(self.root), TMP=str(self.root))
        launch = {"cmd": [sys.executable, "-I", "-B", "-u", "-c", FAKE, str(self.root)], "env": env}
        with RuntimeBroker(self.data_dir) as broker:
            initial = broker.start_managed_turn("group", run_id=state.run_id, cwd=self.workdir,
                                                prompt="local check", **launch)
            self.assertEqual(initial["status"], "running")
            peer = broker._run(state.run_id).client
            for n in range(4):
                item = {"type": "commandExecution", "id": str(n), "command": "repeat", "exitCode": 1,
                        "aggregatedOutput": "expected diagnostic"}
                peer.on_notification("item/completed", {"threadId": initial["thread_id"],
                                                       "turnId": initial["turn_id"], "item": item})
            live = broker.get_run(state.run_id)
            self.assertEqual((live["health"], live["guidance_seq"]), ("loop_warning", 2))
            # 幂等重取 start 先拿到计数和脉搏，之后 get_run 才拿到带历史事件的同一视图。
            with (mock.patch.object(self.manager, "broker", broker),
                  mock.patch.object(self.manager, "_managed_launch_context", return_value=("read-only", launch)),
                  ThreadPoolExecutor(1) as pool):
                worker = pool.submit(self.manager._execute_broker, state, "codex", {}, home, None, None, None, {})
                try:
                    eventually(lambda: len(self.manager._read_persisted_events(state.run_id)) >= 4)
                    mirrored = state.to_summary_dict()
                    for key in ("latest_event", "recent_steps", "recent_errors", "guidance_seq", "health",
                                "health_reason", "last_activity_at", "consecutive_command_failures", "completed_commands"):
                        self.assertEqual(mirrored[key], live[key], key)
                    self.assertEqual(self.manager._guidance_generation, 1)
                    peer.request("test/complete", {"final": "done"})
                    worker.result(timeout=5)
                finally:
                    self.manager._broker_stop.set()
        self.assertEqual((state.status, state.completed_commands, state.guidance_seq), ("done", 4, 2))
        self.assertEqual(len(self.manager._read_persisted_events(state.run_id)), 4)
        self.assertEqual(self.manager._load_persisted_state(state.run_id)["guidance_seq"], 2)

    def test_broker_old_or_invalid_sequences_never_advertise_guidance(self):
        state = self._test_state("old", backend="broker")
        for seq in (None, -1, False, "2"):
            view = {"status": "running", "last_activity_at": state.started_at}
            if seq is not None:
                view["guidance_seq"] = seq
            merged = self.manager._broker_merge({**state.to_summary_dict(), "guidance_seq": 3}, view=view)
            self.assertNotIn("guidance_seq", merged)
        view.update(guidance_seq=3, health="healthy", latest_event={"kind": "tool", "output": "omit"},
                    recent_steps=["check"] * 20, recent_errors=["line\nnumber"] * 10)
        merged = self.manager._broker_merge(state.to_summary_dict(), view=view)
        self.assertEqual(merged["latest_event"], {"kind": "tool"})
        self.assertEqual((len(merged["recent_steps"]), merged["recent_errors"]), (5, ["line number"] * 5))
        stale = self.manager._broker_merge(merged, view={**view, "guidance_seq": 2, "recent_steps": []})
        self.assertEqual((stale["guidance_seq"], len(stale["recent_steps"])), (3, 5))

    def test_tool_start_and_completion_share_one_bounded_identity(self):
        pulse = Pulse()
        for n in range(150):
            call = {"id": f"tool-{n}", "arguments": {"private": "argument"}}
            for _ in range(2):
                pulse.record_tool_call(call, "inspect")
                pulse.refresh("running", 1, 1)
        self.assertEqual(pulse.guidance_seq, 1)
        self.assertIn("连续 150 次", pulse.health_reason)
        self.assertNotIn("argument", json.dumps(pulse.snapshot()))
        self.assertLessEqual(len(pulse._tool_ids), 128)
        pulse.refresh("done", 1, 1)
        self.assertFalse(pulse._tool_ids)
