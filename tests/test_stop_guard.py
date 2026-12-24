"""Isolated Stop hook, on-disk run ownership and rolling-wait contract tests."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_briefs  # noqa: E402
import codex_catalog  # noqa: E402
import codex_run  # noqa: E402
import mcp_server  # noqa: E402
import routing_hook  # noqa: E402


class StopGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home, self.data = self.root / "home", self.root / "data"
        self.home.mkdir()
        self.transcript = self.root / "transcript.jsonl"
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP", "TMPDIR", "SYSTEMDRIVE",
        }}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), CODEX_HOME=str(self.home / ".codex"),
                   PLUGIN_DATA=str(self.data), AGY_CODEX_DATA_DIR=str(self.data), PYTHONDONTWRITEBYTECODE="1",
                   PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        isolated = mock.patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.manager = mcp_server.RunManager(self.data, self.home / ".codex", enable_broker=False)
        self.assertIsNone(self.manager.storage_error)
        self.groups = {}
        self.payload = {
            "hookEventName": "Stop", "conversationId": "current", "rootConversationId": "unrelated-root",
            "lastUserInput": "请核对测试结果", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True,
            "continuationActive": False, "executionNum": 0,
        }

    def _run_state(self, rid="run-local", *, owner="current", status="running", origin="agent", **extra):
        group = {
            "head_run_id": rid, "turns": [rid], "trusted_owner_session_id": owner, "status": status,
            "parent_session_id": "current", "origin": origin, "closed": False,
        }
        self.groups[rid] = group
        self.manager._write_groups(self.groups)
        path = self.manager._state_path(rid)
        codex_run.write_run_snapshot(path, {
            "run_id": rid, "thread_group_id": rid, "origin": origin, "status": status,
            "owner_pid": os.getpid(), "owner_instance_id": self.manager.owner_instance_id,
            "owner_process_create_time": self.manager.owner_process_create_time, **extra,
        })
        return path

    def _write_transcript(self, *steps):
        text = "".join(json.dumps(step, ensure_ascii=False) + "\n" for step in steps)
        self.transcript.write_text(text, encoding="utf-8", newline="\n")
        self.payload["transcriptPath"] = str(self.transcript)

    def _stop(self, **overrides):
        return routing_hook.handle_stop({**self.payload, **overrides}, self.data)

    def _cli(self, *, raw=None, command=None, **overrides):
        proc = subprocess.run(
            command or [sys.executable, str(SERVER_DIR / "routing_hook.py"), "Stop"],
            cwd=self.root, capture_output=True, encoding="utf-8", timeout=5,
            input=raw if raw is not None else json.dumps({**self.payload, **overrides}),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        output = json.loads(proc.stdout)
        if output != {}:
            self.assertEqual(set(output), {"decision", "reason"})
            self.assertEqual(output["decision"], "continue")
            self.assertIn("wait_codex_task", output["reason"])
        return output

    def test_strict_host_gates_and_user_stop_intent(self):
        self._run_state()
        for key, values in {
            "terminationReason": ("MAX_INVOCATIONS", "ERROR", "USER_CANCELED", "TERMINAL_STEP_TYPE", ""),
            "fullyIdle": (False, 1, "true"), "continuationActive": (True, 0, "false"),
            "conversationId": ("", "another"), "lastUserInput": (None, "", "停", "暂停一下", "先别继续", "取消",
                                                               "please STOP", "pause", "cancel", "/compact now"),
        }.items():
            with self.subTest(missing=key):
                self.assertEqual(routing_hook.handle_stop({k: v for k, v in self.payload.items() if k != key}, self.data), {})
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assertEqual(self._stop(**{key: value}), {})
        self.assertEqual(self._cli(raw=json.dumps({**self.payload, "executionNum": float("nan")})), {})
        self.assertFalse((self.data / "stop-guard.json").exists())
        self.assertIn("run-local", self._cli()["reason"])

    def test_switch_and_damaged_config_fail_open(self):
        self._run_state()
        self.assertIs(codex_catalog.load_workbench_config(self.data)["stop_guard"], True)
        codex_catalog.save_workbench_config({"stop_guard": False}, self.data)
        self.assertIs(codex_catalog.save_workbench_config({"enabled": True}, self.data)["stop_guard"], False)
        self.assertEqual(self._stop(), {})
        with self.assertRaises(ValueError):
            codex_catalog.save_workbench_config({"stop_guard": "false"}, self.data)
        for text in ("{broken", '{"stop_guard": 1}', '{"enabled": false}'):
            (self.data / "workbench-config.json").write_text(text, encoding="utf-8", newline="\n")
            self.assertEqual(self._stop(), {})
        self.assertEqual(self._cli(raw="{broken"), {})

    def test_owned_head_only_and_untrusted_scope_never_falls_back(self):
        self._run_state("foreign", owner="unrelated-root")
        self._run_state("unowned", owner=None)
        self._run_state("direct", origin="user")
        self._run_state("done", status="done", pending_question={"question_id": "stale"})
        (self.data / "active-scope.json").write_text('{"conversationId":"current"}', encoding="utf-8", newline="\n")
        self.assertEqual(self._stop(), {})
        self._run_state("starting", status="starting")
        self._run_state("interrupting", status="interrupting")
        self._run_state("question", status="question_pending", pending_question={"question_id": "qa"})
        self._run_state("closed")
        self.groups["closed"]["closed"] = True
        self._run_state("local")
        result = self._cli(transcriptPath=str(self.transcript))
        self.assertIn('run_ids=["interrupting", "local", "question", "starting"]', result["reason"])
        for rid in ("foreign", "unowned", "direct", "done", "closed"):
            self.assertNotIn(rid, result["reason"])

    def test_transcript_tail_only_accepts_local_tool_results(self):
        self._run_state("outside-tail", owner=None)
        self._run_state("foreign", owner="unrelated-root")
        self._run_state("current-run", owner=None)
        self._run_state("quoted", owner=None)
        self._run_state("other", owner=None)
        self._run_state("finished", owner=None, status="done")

        def receipt(rid):
            return {"type": "TOOL_RESULT", "tool_name": "mcp_agy-codex_codex_start_codex_task",
                    "content": codex_briefs.format_start_brief({"run_id": rid})}

        steps = [
            receipt("outside-tail"), {"type": "USER_INPUT", "content": "例" * 100000},
            receipt("foreign"), receipt("finished"), {**receipt("quoted"), "type": "USER_INPUT"},
            {**receipt("quoted"), "role": "assistant"}, {**receipt("quoted"), "type": "PLANNER_RESPONSE"},
            {**receipt("quoted"), "type": "TOOL_CALL"}, {**receipt("quoted"), "tool_name": "read_file"},
            {"content": "Started Codex task: quoted"}, {**receipt("other"), "conversationId": "other"},
        ]
        self._write_transcript(*steps)
        self.assertEqual(self._stop(), {})
        self._write_transcript(*steps, receipt("current-run"))
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "current"}):
            self.assertEqual(self._stop(), {})
        self.assertIn('run_ids=["current-run"]', self._cli()["reason"])
        self._write_transcript({"role": "tool", "name": "reply_codex_task", "content": [
            {"type": "text", "text": "Started Codex task: current-run (test)"},
        ]})
        self.assertIn('run_ids=["current-run"]', self._stop(lastUserInput="再核对一次")["reason"])
        with self.transcript.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write("{broken\n")
        self.assertEqual(self._stop(lastUserInput="别的输入"), {})

    def test_corrupt_state_group_or_ledger_fails_open(self):
        state = self._run_state()
        for path in (state, self.data / "thread-groups.json", self.data / "stop-guard.json"):
            before = path.read_bytes() if path.exists() else None
            for text in ("{broken", "[]", '{"seen":1}'):
                with self.subTest(path=path, text=text):
                    path.write_text(text, encoding="utf-8", newline="\n")
                    self.assertEqual(self._stop(), {})
                    self.assertEqual(path.read_text(encoding="utf-8"), text)
            if before is not None:
                path.write_bytes(before)

    def test_missing_or_mismatched_run_cannot_claim_a_reminder(self):
        path = self._run_state()
        for patch in ({"run_id": "another"}, {"thread_group_id": "different"}, {"status": "cancelled"},
                      {"launch_rolled_back": True}, {"origin": "user"}, {"turn_origin": "user"}):
            data = {"run_id": "run-local", "status": "running", **patch}
            codex_run.write_run_snapshot(path, data)
            self.assertEqual(self._stop(), {})
        self.groups["run-local"].update(head_run_id="missing", turns=["missing"])
        self.manager._write_groups(self.groups)
        self.assertEqual(self._stop(), {})
        outside_id = "../../escape"
        codex_run.write_run_snapshot(self.root / "escape" / "state.json", {"run_id": outside_id, "status": "running"})
        self.groups["run-local"].update(head_run_id=outside_id, turns=[outside_id])
        self.manager._write_groups(self.groups)
        self.assertEqual(self._stop(), {})

    def test_cross_process_claim_once_per_conversation_turn_and_run_set(self):
        self._run_state()
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda n: self._cli(executionNum=n), range(4)))
        self.assertEqual(sum(bool(answer) for answer in replies), 1)
        self._run_state(status="interrupting", seq=500)
        self.assertEqual(self._stop(executionNum=9), {})
        self.assertEqual(self._stop(lastUserInput="核对下一项")["decision"], "continue")
        self._run_state("second")
        self.assertEqual(self._stop()["decision"], "continue")
        self._run_state("second", status="done")
        self.assertEqual(self._stop(), {})
        self._run_state(owner="another")
        self.assertEqual(self._stop(conversationId="another")["decision"], "continue")
        ledger = (self.data / "stop-guard.json").read_text(encoding="utf-8")
        self.assertNotIn(self.payload["lastUserInput"], ledger)
        self.assertNotIn("run-local", ledger)
        self.assertTrue((self.data / ".stop-guard.lock").is_file())

    def test_contended_guard_lock_returns_empty_before_host_timeout(self):
        self._run_state()
        with codex_run.run_state_lock(self.data / "stop-guard.json", lock_name=".stop-guard.lock"):
            self.assertEqual(self._cli(), {})
        self.assertEqual(self._cli()["decision"], "continue")

    def test_installed_stop_command_is_absolute_and_honors_protojson(self):
        plugins = self.root / "插件 path"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "install.py"), "--plugins-dir", str(plugins), "--data-dir", str(self.data),
             "--codex-home", str(self.home / ".codex"), "--skip-doctor"],
            cwd=self.root, capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        installed = plugins / "agy-codex"
        hooks = json.loads((installed / "hooks.json").read_bytes())["agy-codex-router"]
        script = installed / "server" / "routing_hook.py"
        args = [sys.executable, str(script), "Stop"]
        expected = f'"{sys.executable}" "{script}" Stop' if os.name == "nt" else shlex.join(args)
        self.assertEqual(hooks["Stop"], [{
            "type": "command", "command": expected, "timeout": 5,
            "env": {"CODEX_HOME": str((self.home / ".codex").resolve()), "AGY_CODEX_DATA_DIR": str(self.data.resolve())},
        }])
        self._run_state()
        command = expected if os.name == "nt" else shlex.split(expected)
        self.assertEqual(self._cli(command=command)["decision"], "continue")
        self.assertEqual(self._cli(command=command), {})

    def test_real_mcp_wait_any_guides_only_unfinished_tasks(self):
        self._run_state("ready", status="done")
        self._run_state("live", status="starting")
        server = mcp_server.McpServer(self.manager)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "current"}):
            response = server.handle_request({
                "jsonrpc": "2.0", "id": 42, "method": "tools/call",
                "params": {"name": "wait_codex_task", "arguments": {
                    "run_ids": ["ready", "live"], "wait_mode": "any", "timeout": 1,
                }},
            })
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertFalse(result.get("isError"), result)
        self.assertIs(result["structuredContent"]["wait_timed_out"], False)
        text = result["content"][0]["text"]
        self.assertIn('finished_ids=["ready"]', text)
        self.assertIn('still_running_ids=["live"]', text)
        next_step = next(line for line in text.splitlines() if line.startswith("Next:"))
        self.assertIn('wait_codex_task(run_ids=["live"]', next_step)
        self.assertIn("after_control_seq", next_step)
        self.assertNotIn('"ready"', next_step)

    def test_questions_and_malformed_control_events(self):
        for malformed in ([1, 2], "not a map", {"live": [None, 42]}, {"live": 1}):
            payload = {
                "wait_mode": "any", "wait_timed_out": False, "control_events": malformed,
                "runs": [{"run_id": "ready", "status": "done"}, {"run_id": "live", "status": "running"}],
                "still_running_ids": ["ready", "live", "live"],
            }
            normal = codex_briefs.format_wait_or_status_brief(payload, is_wait=True)
            self.assertIn('Next: call wait_codex_task(run_ids=["live"]', normal)
            payload["wake_reason"] = "question_pending"
            payload["runs"][1].update(active_turn_id="turn-1", control_seq=5,
                                      pending_question={"question_id": "q-1"})
            brief = codex_briefs.format_wait_or_status_brief(payload, is_wait=True)
            for field in ('steer_codex_task(run_id="live"', 'expected_turn_id="turn-1"', 'expected_control_seq=5',
                          'request_id=', 'answer={"question_id": "q-1"', "question_id=q-1", "after_control_seq="):
                self.assertIn(field, brief)
        terminal = codex_briefs.format_wait_or_status_brief(
            {"wait_mode": "any", "runs": [{"run_id": "ready", "status": "done"}]}, is_wait=True,
        )
        self.assertNotIn("Next:", terminal)


if __name__ == "__main__":
    unittest.main()
