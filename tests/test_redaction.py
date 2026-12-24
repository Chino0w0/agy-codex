"""Synthetic process-boundary and display-projection regressions."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server"))

import codex_briefs
import codex_process
import codex_run
import run_execution
import run_state
import runtime_broker


HOST_ONLY = {
    "ANTIGRAVITY_CSRF_TOKEN": "synthetic-csrf",
    "ANTIGRAVITY_LS_ADDRESS": "synthetic-address",
    "ANTIGRAVITY_SIDECAR_UI_TOKEN": "synthetic-ui",
    "antigravity_sidecar_other": "synthetic-other",
}


class TestChildEnvironments(unittest.TestCase):
    def test_git_worker_and_broker_remove_host_only_values_without_mutating_source(self):
        source = {**HOST_ONLY, "KEEP_ME": "kept"}
        self.assertEqual(codex_process.child_process_env(source), {"KEEP_ME": "kept"})
        self.assertEqual(codex_process.child_process_env({}), {})
        self.assertEqual(source, {**HOST_ONLY, "KEEP_ME": "kept"})
        broker_env = source.copy()
        run_execution.RunExecutionMixin._strip_sidecar_env(broker_env)
        self.assertEqual(broker_env, {"KEEP_ME": "kept"})
        with mock.patch.dict(os.environ, source, clear=True):
            for env in (codex_run.build_exec_env(), codex_run.build_worker_env(Path("home"), Path("data"))):
                self.assertEqual(env["KEEP_ME"], "kept")
                self.assertTrue(set(map(str.upper, HOST_ONLY)).isdisjoint(map(str.upper, env)))
            self.assertIn("ANTIGRAVITY_CSRF_TOKEN", os.environ)

    def test_real_cli_child_cannot_receive_reintroduced_host_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = ("import os; print('leak' if any(k.upper().startswith('ANTIGRAVITY_') "
                      "for k in os.environ) else 'clean'); print(os.environ['SYNTHETIC_SECRET'])")
            base = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH") if k in os.environ}
            with mock.patch.dict(os.environ, base, clear=True):
                codex_run.run_codex(
                    [sys.executable, "-I", "-B", "-c", script], root / "log", root / "out", 10,
                    quiet=True, cwd=root, data_dir=root, codex_home=root, raw=True,
                    extra_env={**HOST_ONLY, "SYNTHETIC_SECRET": "opaque-sample-1234"},
                )
            log = (root / "log").read_text(encoding="utf-8")
            self.assertIn("clean", log)
            self.assertIn("[redacted]", log)
            self.assertNotIn("opaque-sample-1234", log)
            self.assertNotIn("leak", log)


class TestCredentialProjections(unittest.TestCase):
    def test_json_quoted_secrets_and_tab_separators(self):
        for raw in ('{"api_key": "opaque sample"}', "'password'='opaque sample'", "Bearer\topaque",
                    'Authorization: Bearer\topaque', '{"token": "opaque, tail"}', 'reply_token = opaque'):
            for redact in (run_state._redact_credentials_text, run_state._control_text, run_state._safe_task_prompt):
                with self.subTest(raw=raw, redact=redact.__name__):
                    text = redact(raw)
                    self.assertNotIn("opaque", text)
                    self.assertNotIn("sample", text)
                    self.assertNotIn("tail", text)
                    self.assertIn("[redacted]", text)

    def test_preview_redacts_before_cutting(self):
        prompt = "a" * 173 + " sk-SYNTHETIC_KEY_MATERIAL"
        state = run_state.RunState("run", ".", "read-only", "isolated", None, None, None, None, prompt)
        preview = state.to_summary_dict()["prompt_preview"]
        self.assertEqual(preview, ("a" * 173 + " [redacted]")[:180])

    def test_command_event_redacts_before_cutting(self):
        class Recorder(run_execution.RunExecutionMixin):
            def _persist_state(self, *args, **kwargs):
                pass

            def _events_path(self, run_id):
                return root / "events.jsonl"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = run_state.RunState("run", str(root), "read-only", "isolated", None, None, None, None, "ok")
            state.status = "running"
            Recorder()._handle_json_event(state, {"type": "item.completed", "item": {
                "id": "id1", "type": "command_execution", "command": "echo api_key=opaque",
                "aggregated_output": "a" * 11993 + " sk-SYNTHETIC_KEY_MATERIAL", "exit_code": 0,
            }})
            event = json.loads((root / "events.jsonl").read_text(encoding="utf-8"))
            self.assertNotIn("opaque", event["command"])
            self.assertEqual(event["output"], ("a" * 11993 + " [redacted]")[:12000])

    def test_question_projection_is_single_line_and_redacted(self):
        question = run_state._pending_question({"question_id": "q1\r\nBearer\topaque"})
        self.assertEqual(question["question_id"], "q1 [redacted]")

    def test_briefs_redact_every_dynamic_section_without_forged_lines(self):
        value = 'visible\nINJECTED\t"api_key": "opaque sample"'
        run = {"run_id": "r", "title": value, "status": "running", "error": value,
               "active_turn_id": value, "can_steer_live": True, "control_seq": 2,
               "pending_question": {"question_id": value, "question": value, "header": value,
                                    "options": [{"label": value, "description": value}]},
               "worktree": {"branch": value, "path": value}, "warnings": [value], "note": value,
               "result": {"kind": "review", "summary": value, "verdict": value, "changed_files": [value],
                          "findings": [{"message": value, "path": value}], "risks": [value],
                          "verification": [{"command": value, "passed": False}]},
               "latest_event": {"kind": value, "command": "do-not-display-raw-command"}}
        payload = {"runs": [run], "wake_reason": value, "control_events": {"r": [{"actor": value}]}}
        for text in (codex_briefs.format_wait_or_status_brief(payload, is_wait=True),
                     codex_briefs.format_start_brief(run),
                     codex_briefs.format_models_brief({"models": [{"slug": value}], "warnings": [value]}),
                     codex_briefs.format_stop_or_close_brief({"closed_ids": [value]}, action="close")):
            self.assertIn("visible INJECTED", text)
            self.assertIn("[redacted]", text)
            self.assertNotIn("\nINJECTED", text)
            self.assertNotIn("opaque", text)
            self.assertNotIn("do-not-display-raw-command", text)

    def test_risks_are_bounded_even_for_blocked_or_partial_runs(self):
        for status in ("blocked", "partial"):
            risks = [f"risk-{idx}:" + "a" * 400 for idx in range(31)]
            text = codex_briefs.format_wait_or_status_brief({"run_id": "r", "status": status,
                                                             "result": {"risks": risks}})
            self.assertIn("risk-29:", text)
            self.assertNotIn("risk-30:", text)
            self.assertNotIn("a" * 300, text)
            self.assertIn("(+1 more)", text)

    def test_broker_redacts_failed_handoff_and_forgets_secret_after_persistence(self):
        secret = "opaque-synthetic-credential"
        with tempfile.TemporaryDirectory() as tmp, runtime_broker.RuntimeBroker(tmp, max_clients=1) as broker:
            root = Path(tmp)
            run_dir = root / "runs" / "sample"
            run_dir.mkdir(parents=True)
            (run_dir / "state.json").write_text('{"backend":"broker","status":"running"}',
                                                encoding="utf-8", newline="\n")
            run = runtime_broker._Run({"run_id": "sample", "group_id": "group", "thread_id": "thread",
                                       "turn_id": "turn", "status": "running"},
                                      structured=True, env_secrets=(secret,), run_dir=run_dir,
                                      client=SimpleNamespace(stderr_tail=lambda n: [f"worker stderr: {secret}"]))
            broker._runs["sample"] = run
            group = broker._group("group")
            broker._complete(group, run, {"status": "completed", "items": [
                {"type": "agentMessage", "text": f"not structured: {secret}"}]})
            self.assertEqual(run.record["status"], "error")
            self.assertEqual(run.env_secrets, ())
            self.assertNotIn(secret, json.dumps(run.record))
            self.assertNotIn(secret, group.path.read_text(encoding="utf-8"))
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertIn("not structured", state["diagnostic_output"])
            self.assertNotIn(secret, json.dumps(state))
            logs = [p.read_text(encoding="utf-8") for p in run_dir.iterdir() if p.is_file() and p.suffix == ".log"]
            self.assertIn("worker stderr", "".join(logs))
            self.assertNotIn(secret, "".join(logs))
