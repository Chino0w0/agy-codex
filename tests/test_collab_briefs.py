"""Active collaboration hints and the model-visible, per-run progress boundary."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PLUGIN = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex"
sys.path.insert(0, str(PLUGIN / "server"))

import codex_briefs  # noqa: E402
import codex_run  # noqa: E402
import mcp_server  # noqa: E402


class TestCollabBriefs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        session = mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "current"})
        session.start()
        self.addCleanup(session.stop)
        self.manager = mcp_server.RunManager(root / "data", root / "home", enable_broker=False)
        self.addCleanup(self.manager.shutdown)

    def _run(self, rid="live", *, owner="current", **fields):
        group = {"head_run_id": rid, "turns": [rid], "trusted_owner_session_id": owner,
                 "origin": "agent", "status": "running", "closed": False}
        summary = {"run_id": rid, "thread_group_id": rid, "origin": "agent", "status": "running", **fields}
        return self.manager.redact_model_recovery([summary], groups={rid: group})[0]

    def test_launch_and_timeout_put_independent_checks_before_waiting(self):
        note = codex_briefs._start_progress_note("live", sidecar_ready=True)
        start = codex_briefs.format_start_brief({"run_id": "live", "note": note})
        for text in (start, codex_briefs.format_models_brief({})):
            markers = ("show_codex_progress", "independent", "get_codex_task_status", "steer_codex_task", "wait_codex_task")
            positions = [text.index(marker) for marker in markers]
            self.assertEqual(positions, sorted(positions))
        self.assertEqual(start.count('show_codex_progress(run_ids=["live"])'), 1)
        self.assertIn("MCP will not wake you automatically", start)
        self.assertIn("verify every result", start)
        self.assertTrue(start.endswith(codex_briefs._SIDECAR_CAPSULE_HINT))
        timed = codex_briefs.format_wait_or_status_brief(
            {**self._run(latest_commentary="inspect calls"), "wait_timed_out": True}, is_wait=True,
        )
        self.assertIn("NOT A TASK FAILURE", timed)
        self.assertIn("inspect calls", timed)
        self.assertIn("healthy", timed)
        self.assertIn("independent", timed)
        self.assertLess(timed.index("steer_codex_task"), timed.index("wait_codex_task"))
        self.assertNotIn("Call wait_codex_task again", timed)

    def test_pulse_is_bounded_single_line_per_field_and_redacted_before_clipping(self):
        run = self._run(
            mode="write", worktree={"branch": "codex/test", "path": "work"},
            latest_commentary="check\r\ncallers\u2028\x1b[31mAPI_KEY\x1b[0m=hidden-plan " + "x" * 175,
            recent_steps=["old-1", "old-2", "[cmd] test\tBearer\thidden-step", "[tool] inspect\nsource",
                          "[cmd exit=1] " + "y" * 121],
            live_touched_files=["src/one\nfile", "src/token=hidden-file"] + [f"src/{i}.py" for i in range(2, 10)],
            live_touched_files_more=4, recent_errors=['failed\n"password": "hidden-error extra"'],
            latest_event={"kind": "log", "text": "raw-log", "output": "raw-output"},
            result={"summary": "raw-result"}, log_file="private-log", error="private-error",
            health="loop_warning", health_reason="same failure", guidance_seq=2,
            can_steer_live=True, control_seq=1, active_turn_id="turn-a",
            pending_question={"question_id": "q1", "question": "Which option?", "options": [{"label": "A"}]},
        )
        self.assertIs(run["authorized"], True)
        lines = codex_briefs._format_single_run_digest(run)
        text = "\n".join(lines)
        self.assertGreaterEqual(len(lines), 4)
        self.assertLessEqual(len(text.splitlines()), 6)
        self.assertTrue(all(line.isprintable() for line in lines))
        for label in ("latest_commentary: check callers [redacted]", "recent_steps:", "[cmd] test [redacted]",
                      "[tool] inspect source", "[cmd exit=1]", "live_touched_files: src/one file", "src/9.py",
                      "(+4 more)", "recent_errors: failed [redacted]", "health: loop_warning", "guidance_seq=2",
                      "can_steer_live=true", "question_id=q1", "Which option?"):
            self.assertIn(label, text)
        for marker in ("hidden-", "old-", "raw-", "private-", "\x1b", "[31m", "[0m"):
            self.assertNotIn(marker, text)
        plan = next(row.partition(": ")[2] for row in lines if "latest_commentary:" in row)
        self.assertLessEqual(len(plan), 160)
        self.assertNotIn("y" * 108, text)
        # 如果先截断，短残片就达不到凭据模式的最小匹配长度。
        self.assertNotIn("sk-", codex_briefs._brief("x" * 150 + " sk-SYNTHETIC_KEY_MATERIAL", 160))

    def test_invalid_payloads_cannot_stringify_nested_events_or_forge_cursors(self):
        run = self._run(
            latest_commentary={"text": "private-plan"}, recent_errors="private-error",
            recent_steps=[{"output": "private-log"}, '[cmd] test --api-key "hidden value"\x00\u202e'],
            guidance_seq=True, wake_reason="needs_guidance", guidance_run_ids=["live"],
        )
        text = codex_briefs.format_wait_or_status_brief(run, is_wait=True)
        self.assertIn("[redacted]", text)
        for marker in ("private-", "hidden", "\x00", "\u202e", "guidance_seq=", "needs_guidance"):
            self.assertNotIn(marker, text)

    def test_files_are_relative_and_limited_to_write_worktrees(self):
        paths = [f"src/{i}.py" for i in range(13)]
        run = self._run(mode="write", worktree={"branch": "codex/w", "path": "work"}, live_touched_files=paths)
        text = codex_briefs.format_wait_or_status_brief(run)
        self.assertIn("src/9.py (+3 more)", text)
        self.assertNotIn("src/10.py", text)
        for override in ({"mode": "read-only"}, {"worktree": None}):
            self.assertNotIn("live_touched_files", codex_briefs.format_wait_or_status_brief({**run, **override}))
        run["live_touched_files"] = ["../outside", "/outside", r"C:\outside", r"\\host\outside",
                                     ".env.outside", "outside.key", "ok.py"]
        text = codex_briefs.format_wait_or_status_brief(run)
        self.assertNotIn("outside", text)
        self.assertIn("ok.py", text)

    def test_missing_or_false_authorization_and_non_running_status_hide_the_entire_pulse(self):
        private = {"latest_commentary": "private-plan", "recent_steps": ["private-step"],
                   "latest_event": {"kind": "message", "text": "private-event"}, "recent_errors": ["private-error"],
                   "live_touched_files": ["private-file"], "live_touched_files_more": 8, "guidance_seq": 7}
        for flags in ({}, {"authorized": False}, {"authorized": 1}, {"authorized": "true"},
                      {"authorized": True, "status": "done"}, {"authorized": True, "status": "running\n"}):
            with self.subTest(flags=flags):
                run = {"run_id": "live", "status": "running", "mode": "write", "worktree": {"path": "work"},
                       **private, **flags, "wake_reason": "needs_guidance", "guidance_run_ids": ["live"]}
                text = codex_briefs.format_wait_or_status_brief(run, is_wait=True)
                for marker in (*private, "private-", "latest_step", "needs_guidance", "guidance_run_ids"):
                    self.assertNotIn(marker, text)

    def test_guidance_cursors_are_per_authorized_unfinished_run_and_distinct_from_control(self):
        first = self._run("a", guidance_seq=2, control_seq=45, recent_errors=["build failed"], recent_steps=["compile"])
        second = self._run("b", guidance_seq=5)
        other = self._run("foreign", owner="different", guidance_seq=77, latest_commentary="private-plan")
        done = self._run("done", status="done", guidance_seq=81)
        wake = {"wake_reason": "needs_guidance", "wait_timed_out": False}
        single = codex_briefs.format_wait_or_status_brief({**first, **wake, "guidance_run_ids": ["a"]}, is_wait=True)
        self.assertIn('after_guidance_seq={"a": 2}', single)
        batch = codex_briefs.format_wait_or_status_brief({
            **wake, "wait_mode": "any", "runs": [first, other, done, second],
            "guidance_run_ids": ["a", "foreign", "done", "b"], "guidance_seq": 99,
        }, is_wait=True)
        self.assertIn('guidance_run_ids=["a", "b"]', batch)
        self.assertIn('after_guidance_seq={"a": 2, "b": 5}', batch)
        self.assertNotIn("private-plan", batch)
        self.assertNotIn("guidance_seq=81", batch)
        for text in (single, batch):
            self.assertIn("wake_reason=needs_guidance", text)
            self.assertIn("build failed", text)
            self.assertIn("compile", text)
            self.assertIn("after_control_seq=", text)
            self.assertLess(text.index("steer_codex_task"), text.index("wait_codex_task("))

    def test_wait_example_does_not_acknowledge_an_undelivered_warning(self):
        first = self._run("a", guidance_seq=2)
        second = self._run("b", guidance_seq=8)
        payload = {"runs": [first, second], "guidance_run_ids": ["a"], "wake_reason": "needs_guidance"}
        text = codex_briefs.format_wait_or_status_brief(payload, is_wait=True)
        self.assertIn('after_guidance_seq={"a": 2}', text)
        self.assertNotIn('"b": 8', text)
        for reason in ("question_pending", "control_changed", "terminal"):
            text = codex_briefs.format_wait_or_status_brief({**payload, "wake_reason": reason}, is_wait=True)
            self.assertNotIn("after_guidance_seq={", text)

    def test_mcp_status_and_wait_filter_cross_session_summaries_before_rendering(self):
        groups = {}
        for rid, owner, status in (("ours", "current", "running"), ("other", "different", "running"),
                                   ("complete", "current", "done")):
            groups[rid] = {"head_run_id": rid, "turns": [rid], "trusted_owner_session_id": owner,
                           "origin": "agent", "status": status, "closed": False}
            codex_run.write_run_snapshot(self.manager._state_path(rid), {
                "run_id": rid, "thread_group_id": rid, "origin": "agent", "status": status,
                "owner_pid": os.getpid(), "owner_instance_id": self.manager.owner_instance_id,
                "owner_process_create_time": self.manager.owner_process_create_time,
                "latest_commentary": f"plan-{rid}", "recent_steps": [f"step-{rid}"],
                "recent_errors": [f"failure-{rid}"], "guidance_seq": 0,
            })
        self.manager._write_groups(groups)
        server = mcp_server.McpServer(self.manager)
        for name in ("get_codex_task_status", "wait_codex_task"):
            args = {"run_ids": list(groups)}
            if name == "wait_codex_task":
                args.update(wait_mode="any", timeout=1)
            result = server.handle_request({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": name, "arguments": args},
            })["result"]
            self.assertFalse(result.get("isError"))
            own, foreign, _ = result["structuredContent"]["runs"]
            self.assertIs(own["authorized"], True)
            self.assertIs(foreign["authorized"], False)
            text = result["content"][0]["text"]
            for key in ("latest_commentary", "recent_steps", "recent_errors", "guidance_seq"):
                self.assertNotIn(key, foreign)
            for prefix in ("plan-", "step-", "failure-"):
                self.assertIn(prefix + "ours", text)
                self.assertNotIn(prefix + "other", text + json.dumps(foreign))
                self.assertNotIn(prefix + "complete", text)


class TestCollabSkills(unittest.TestCase):
    def test_skills_check_authorized_progress_before_waiting_and_resume_by_run(self):
        for name in ("codex-dispatch", "codex-parallel-worktree", "codex-second-opinion"):
            with self.subTest(skill=name):
                text = (PLUGIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
                self.assertLess(text.index("show_codex_progress("), text.index("get_codex_task_status("))
                self.assertLess(text.index("get_codex_task_status("), text.index("wait_codex_task("))
                for marker in ("只读", "上下游调用链", "共享契约", "边界条件", "回归", "已授权", "latest_commentary",
                               "recent_steps", "live_touched_files", "can_steer_live=true", 'wake_reason="needs_guidance"',
                               "recent_errors", "steer_codex_task", "after_guidance_seq=", "after_control_seq"):
                    self.assertIn(marker, text)
