"""Per-model workbench limits: storage, app contract and dispatch brief."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_briefs  # noqa: E402
import codex_workbench_config as config  # noqa: E402
import mcp_server  # noqa: E402


class TestModelLimitConfig(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "plugin-data"
        self.path = self.data / "workbench-config.json"
        config.ensure_data_receipt(self.data)

    def test_missing_and_null_read_as_empty_without_rewriting(self) -> None:
        self.assertEqual(config.model_concurrency_limits({}), {})
        self.assertEqual(config.load_workbench_config(self.data)["limits"]["model_concurrency_limits"], {})
        self.assertFalse(self.path.exists())
        for raw in ({}, {"limits": None}, {"limits": {}}, {"limits": {"model_concurrency_limits": None}}):
            with self.subTest(raw=raw):
                original = json.dumps(raw).encode("utf-8")
                self.path.write_bytes(original)
                loaded = config.load_workbench_config(self.data)
                self.assertNotIn("_config_error", loaded)
                self.assertEqual(loaded["limits"]["model_concurrency_limits"], {})
                self.assertEqual(config.model_concurrency_limits(loaded), {})
                self.assertEqual(self.path.read_bytes(), original)

    def test_real_save_preserves_case_replaces_map_and_allows_clear(self) -> None:
        payload = {"limits": {"model_concurrency_limits": {"  Axon/A ": 1, "Other/B": 3}}}
        saved = config.save_workbench_config(payload, self.data)
        self.assertEqual(saved["limits"]["model_concurrency_limits"], {"Axon/A": 1, "Other/B": 3})
        self.assertEqual(json.loads(self.path.read_bytes()), saved)
        self.assertEqual(config.load_workbench_config(self.data), saved)
        for patch in ({"enabled": False}, {"mapping": {"retention_hours": 48}}, {"limits": {}}):
            kept = config.save_workbench_config(patch, self.data)
            self.assertEqual(kept["limits"], saved["limits"])
        for limits in ({"AXON/a": 2}, {}):
            current = config.save_workbench_config({"limits": {"model_concurrency_limits": limits}}, self.data)
            self.assertEqual(current["limits"]["model_concurrency_limits"], limits)
            self.assertEqual(config.model_concurrency_limits(config.load_workbench_config(self.data)), limits)
            self.assertFalse(current["enabled"])
            self.assertEqual(current["mapping"]["retention_hours"], 48)

    def test_invalid_save_does_not_replace_workbench(self) -> None:
        config.save_workbench_config({"mapping": {"max_concurrent_runs": 3}}, self.data)
        original = self.path.read_bytes()
        invalid = [None, True, 1, [], "one", {42: 1}, {" \t ": 1}, {"a\nb": 1},
                   {"A": 1, " a ": 2}, {"a": 1, " a": 1}, {"x" * 257: 1},
                   {f"m/{i}": 1 for i in range(129)}]
        invalid.extend({"a": value} for value in (
            None, False, True, 0, -1, 1.0, 1.5, float("nan"), float("inf"), "1", [], {}, 4,
        ))
        for value in invalid:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "model_concurrency_limits"):
                config.save_workbench_config({"limits": {"model_concurrency_limits": value}}, self.data)
            self.assertEqual(self.path.read_bytes(), original)
        for section in (None, [], "invalid", {"max_concurrent_runs": 3}):
            with self.subTest(section=section), self.assertRaisesRegex(ValueError, "limits"):
                config.save_workbench_config({"limits": section}, self.data)
            self.assertEqual(self.path.read_bytes(), original)
        full = {f"m/{i}": 1 for i in range(128)}
        saved = config.save_workbench_config({"limits": {"model_concurrency_limits": full}}, self.data)
        self.assertEqual(config.model_concurrency_limits(saved), full)

    def test_limits_follow_merged_global_and_runtime_clamps_older_files(self) -> None:
        limits = {"model_concurrency_limits": {"A": 1, "B": 7}}
        saved = config.save_workbench_config({"mapping": {"max_concurrent_runs": 7}, "limits": limits}, self.data)
        self.assertEqual(saved["limits"], limits)
        with self.assertRaisesRegex(ValueError, "max_concurrent_runs"):
            config.save_workbench_config({"mapping": {"max_concurrent_runs": 2}, "limits": limits}, self.data)
        self.assertEqual(config.load_workbench_config(self.data), saved)
        lowered = config.save_workbench_config({"mapping": {"max_concurrent_runs": 2}}, self.data)
        self.assertEqual(config.model_concurrency_limits(lowered), {"A": 1, "B": 2})
        self.assertEqual(config.load_workbench_config(self.data), lowered)
        older = {"mapping": {"max_concurrent_runs": 3}, "limits": limits}
        self.path.write_text(json.dumps(older), encoding="utf-8", newline="\n")
        loaded = config.load_workbench_config(self.data)
        self.assertEqual(config.model_concurrency_limits(loaded), {"A": 1, "B": 3})
        self.assertEqual(loaded["limits"], limits)
        self.assertEqual(json.loads(self.path.read_bytes()), older)

    def test_invalid_on_disk_limit_is_not_silently_dropped(self) -> None:
        for caps in ({"model": False}, {"model": 1, "Model": 2}, ["model"]):
            with self.subTest(caps=caps):
                encoded = json.dumps({"limits": {"model_concurrency_limits": caps}}).encode("utf-8")
                self.path.write_bytes(encoded)
                loaded = config.load_workbench_config(self.data)
                self.assertFalse(loaded["enabled"])
                self.assertIn("model_concurrency_limits", loaded["_config_error"])
                with self.assertRaisesRegex(ValueError, "repair it before saving"):
                    config.save_workbench_config({"enabled": True}, self.data)
                self.assertEqual(self.path.read_bytes(), encoded)

    def test_mcp_get_save_contract_round_trips_limits(self) -> None:
        home = self.data.parent / "codex-home"
        home.mkdir()
        manager = mcp_server.RunManager(self.data, home, enable_broker=False)
        self.addCleanup(manager.shutdown)
        server = mcp_server.McpServer(manager)
        tools = {tool["name"]: tool for tool in mcp_server.TOOLS_DEF}
        save = tools["save_workbench_config"]
        limits_schema = save["inputSchema"]["properties"]["limits"]
        caps_schema = limits_schema["properties"]["model_concurrency_limits"]
        self.assertEqual(caps_schema["maxProperties"], 128)
        self.assertEqual(caps_schema["additionalProperties"]["type"], "integer")
        self.assertEqual(caps_schema["additionalProperties"]["minimum"], 1)
        caps = {"model_concurrency_limits": {"x/A": 1}}
        for name, args in (("save_workbench_config", {"limits": caps}), ("get_workbench_config", {})):
            with self.subTest(tool=name), mock.patch.object(mcp_server.codex_run, "doctor_report", return_value={}):
                result = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                "params": {"name": name, "arguments": args}})
                self.assertIn("result", result)
                payload = result["result"]["structuredContent"]
                fields = tools[name]["outputSchema"]["properties"]
                for field in (["workbench_config", "saved"] if args else ["workbench_config"]):
                    self.assertEqual(fields[field]["properties"]["limits"], limits_schema)
                    self.assertEqual(payload[field]["limits"], caps)


class TestModelLimitBrief(unittest.TestCase):
    def test_header_and_model_tags_distinguish_global_and_independent_caps(self) -> None:
        payload = {"max_concurrent_runs": 5, "model_concurrency_limits": {"Axon/A": 1, "C": 2},
                   "models": [{"slug": "axon/a", "max_concurrency": 1, "active_for_model": 1},
                              {"slug": "B", "max_concurrency": 5, "active_for_model": 0},
                              {"slug": "C", "max_concurrency": 2, "active_for_model": 0, "excluded": True}]}
        text = codex_briefs.format_models_brief(payload, active_runs=1)
        self.assertIn("slots=1/5", text)
        self.assertIn("model_limits: Axon/A=1", text.partition("Presets:")[0])
        for label, expected in (("- axon/a ", "[concurrency: 1/1]"), ("Excluded / Guarded", "[concurrency: 0/2]")):
            self.assertIn(expected, next(line for line in text.splitlines() if line.startswith(label)))
        self.assertNotIn("concurrency", next(line for line in text.splitlines() if line.startswith("- B ")))
        self.assertNotIn("model_limits", codex_briefs.format_models_brief({"model_concurrency_limits": {}}))

    def test_dynamic_limit_summary_is_bounded_and_redacted(self) -> None:
        slug = 'x\nFORGED\t"api_key": "opaque fixture"'
        limits = {slug: 1, **{f"model-{i}": 2 for i in range(127)}}
        text = codex_briefs.format_models_brief({"model_concurrency_limits": limits})
        self.assertIn("[redacted]", text)
        self.assertNotIn("opaque", text)
        self.assertNotIn("\nFORGED", text)
        self.assertNotIn("model-126", text)
        self.assertIn("more", text)
