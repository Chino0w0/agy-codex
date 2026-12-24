"""Verify worker output modes, host encodings and dispatch instructions."""
from __future__ import annotations

import json
import sys
import tomllib
import unittest
from pathlib import Path
from unittest import mock

try:
    from ._mcp_test_base import McpServerTestBase, mcp_server
except ImportError:
    from _mcp_test_base import McpServerTestBase, mcp_server

import codex_catalog
import run_execution


class TestWorkerOutputMode(McpServerTestBase):
    def test_raw_omits_stock_handoff_instructions_and_preserves_custom_policy(self):
        worker = self.codex_home / "worker.config.toml"
        worker.write_text('developer_instructions = "Preserve this constraint."' + chr(10), encoding="utf-8", newline=chr(10))
        for raw in (True, False):
            with self.subTest(raw=raw):
                started = self._runtime_tool("start_codex_task", cwd=str(self.workdir), prompt="Read only", raw=raw)
                rid = started["run_id"]
                self.assertEqual(self.manager.wait_runs([rid], timeout=10)["status"], "done")
                evidence = self.manager.runs_dir / rid / "worker-argv.json"
                args = json.loads(evidence.read_text(encoding="utf-8"))["args"]
                instructions = next(a for a in args if a.startswith("developer_instructions="))
                self.assertIn("SINGLE-PASS PRECHECK", instructions)
                self.assertIn("Preserve this constraint.", instructions)
                self.assertEqual("--output-schema" in args, not raw)
                self.assertEqual("final JSON handoff" in instructions, not raw)
                self.assertEqual("When returning structured JSON" in instructions, not raw)
                self.assertNotIn("```json", self.manager._runs[rid].prompt)

    def test_raw_managed_turn_has_neither_schema_nor_stock_json_requirement(self):
        try:
            from .test_runtime_broker import FAKE, wire
        except ImportError:
            from test_runtime_broker import FAKE, wire
        from runtime_broker import RuntimeBroker, RuntimeBrokerClient, RuntimeBrokerServer

        broker = RuntimeBroker(self.data_dir)
        with RuntimeBrokerServer(self.data_dir, broker=broker):
            self.manager.broker = RuntimeBrokerClient(self.data_dir)
            start_turn = broker.start_managed_turn

            def local_peer(group_id, **kwargs):
                kwargs["cmd"] = [sys.executable, "-u", "-c", FAKE, str(self.root)]
                return start_turn(group_id, **kwargs)

            with mock.patch.object(broker, "start_managed_turn", side_effect=local_peer):
                started = self._runtime_tool("start_codex_task", prompt="Read only", cwd=str(self.workdir),
                                             mode="read-only", raw=True)
            rid = started["run_id"]
            self.assertEqual(started["backend"], "broker")
            peer = broker._runs[rid].client
            peer.request("test/complete", {"final": "plain text"}, timeout=3)
            self.assertEqual(self.manager.wait_runs([rid], timeout=10)["result"], "plain text")
            params = wire(self.root, "turn/start")[0]["params"]
            self.assertIsNone(params.get("outputSchema"))
            self.assertNotIn("```json", json.dumps(params["input"]))
            home = Path(self.manager._read_launch_spec(rid)["codex_home_path"])
            cfg = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
            self.assertIn("SINGLE-PASS PRECHECK", cfg["developer_instructions"])
            self.assertNotIn("JSON handoff", cfg["developer_instructions"])
            self.assertNotIn("When returning structured JSON", cfg["developer_instructions"])


class TestReleaseContracts(unittest.TestCase):
    def test_raw_keeps_nested_policy_and_user_authored_format(self):
        for nested in (True, False):
            custom = "Please include a JSON example."
            full = codex_catalog.build_worker_developer_instructions({"developer_instructions": custom}, allow_nested=nested)
            raw = codex_catalog.raw_output_instructions(full)
            self.assertIn(custom, raw)
            self.assertEqual("Nested subagents are explicitly enabled" in raw, nested)
            self.assertNotIn("final JSON handoff", raw)
            self.assertNotIn("When returning structured JSON", raw)

    def test_stderr_uses_local_encoding_then_non_chinese_windows_codepage(self):
        class WindowsBytes(bytes):
            def decode(self, encoding="utf-8", errors="strict"):
                return super().decode("cp1252" if encoding == "mbcs" else encoding, errors)

        text = "résumé €"
        data = WindowsBytes(text.encode("cp1252"))
        with mock.patch.object(run_execution.locale, "getpreferredencoding", return_value="utf-8"):
            self.assertEqual(run_execution._decode_worker_line(data, is_stderr=True), text)
            self.assertEqual(run_execution._decode_worker_line(data, is_stderr=False), data.decode("utf-8", "replace"))
        with mock.patch.object(run_execution.locale, "getpreferredencoding", return_value="cp932"):
            self.assertEqual(run_execution._decode_worker_line("日本語".encode("cp932"), is_stderr=True), "日本語")

    def test_review_skill_distinguishes_broker_and_native_exec(self):
        skills = Path(mcp_server.__file__).resolve().parents[1] / "skills"
        text = (skills / "codex-second-opinion" / "SKILL.md").read_text(encoding="utf-8")
        choices = text.split("## 按审查目标选择方式", 1)[1].split("## 分级", 1)[0]
        self.assertLess(choices.index('preset="review"'), choices.index("review_target"))
        for phrase in ("cwd=", "非 JSON", "exec", "add_dir", "fork_from_run_id", "images", "context_files",
                       "acceptance_criteria", "non_goals", "search=true"):
            self.assertIn(phrase, choices)
