#!/usr/bin/env python3
"""End-to-end unit tests for `codex_run.py` and `mcp_server.py`."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque, namedtuple
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_run  # noqa: E402
import mcp_server  # noqa: E402


FAKE_CODEX_SCRIPT = r"""
import json, os, sys, time, uuid
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.172.0", flush=True)
    sys.exit(0)
if "--help" in args and "exec" in args:
    print(
        "Usage: codex exec [OPTIONS]\n"
        "  --ignore-user-config\n"
        "  --sandbox <MODE>\n"
        "  --output-schema <FILE>\n"
        "  --json\n"
        "  --ephemeral\n"
        "  --thread-source <SRC>\n"
        "  --image <FILE>\n",
        flush=True,
    )
    sys.exit(0)
out_file = None
sleep_sec = 0.05
for i, a in enumerate(args):
    if a == "-o" and i + 1 < len(args):
        out_file = Path(args[i + 1])
workspace = Path(args[args.index("-C") + 1]) if "-C" in args else Path.cwd()
prompt = args[-1] if args else ""
if prompt == "-":
    prompt = sys.stdin.read()
if "SLEEP_LONG" in prompt:
    sleep_sec = 3.0

if "review" in args:
    assert args.index("-C") < args.index("review")
    assert args[args.index("-s") + 1] == "read-only"
    assert "--json" not in args and "--output-schema" not in args
    if "--uncommitted" in args:
        (workspace / "working.txt").write_text("edited during review", encoding="utf-8")
        text = '{"findings":[{"message":"Example finding","path":"working.txt","line":1}]}'
    elif "--base" in args:
        text = "No issues found."
    else:
        text = "Still reviewing."
    out_file.with_name("worker-argv.json").write_text(json.dumps({"args": args}), encoding="utf-8")
    out_file.write_text(text, encoding="utf-8")
    sys.exit(0)

sid = args[-2] if "resume" in args else str(uuid.uuid4())
print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
if out_file:
    out_file.with_name("worker-argv.json").write_text(json.dumps({
        "args": args, "home": os.environ.get("CODEX_HOME"),
    }), encoding="utf-8")
print(json.dumps({
    "type": "item.completed",
    "item": {"id": "cmd_1", "type": "command_execution", "command": "pwsh -c 'pytest -q'", "status": "completed", "exit_code": 0, "aggregated_output": "1 passed"}
}), flush=True)
time.sleep(sleep_sec)
if "WRITE_WORKTREE_OUTPUT" in prompt:
    (workspace / "working.txt").write_text("tracked edit", encoding="utf-8")
    (workspace / "untracked.txt").write_text("new output", encoding="utf-8")
if "STILL_INVESTIGATING" in prompt:
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Still investigating."}}), flush=True)
    sys.exit(0)
handoff = {
    "status": "done",
    "summary": f"Handled: {prompt[:40]}",
    "changed_files": ["src/demo.py"],
    "verification": [{"command": "pytest -q", "passed": True, "notes": "1 passed"}],
    "risks": [],
    "next_steps": []
}
if out_file:
    out_file.write_text(json.dumps(handoff), encoding="utf-8")
print(json.dumps({
    "type": "item.completed",
    "item": {"id": "msg_1", "type": "agent_message", "text": json.dumps(handoff)}
}), flush=True)
print(json.dumps({
    "type": "turn.completed",
    "usage": {"input_tokens": 1200, "cached_input_tokens": 600, "output_tokens": 150, "reasoning_output_tokens": 20}
}), flush=True)
"""


class TestMcpServerAndRunner(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.codex_home = self.root / ".codex"
        self.data_dir = self.root / "plugin_data"
        self.workdir = self.root / "repo"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workdir.mkdir(parents=True, exist_ok=True)

        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "demo/model-a"',
                    'model_provider = "gw"',
                    'model_reasoning_effort = "high"',
                    "",
                    "[model_providers.gw]",
                    'name = "Gateway"',
                    'base_url = "https://gw.example.com/v1"',
                    'experimental_bearer_token = "secret-gw-token-999"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

        # Create a fake executable wrapper script invoking python with FAKE_CODEX_SCRIPT
        fake_py = self.root / "fake_codex.py"
        fake_py.write_text(FAKE_CODEX_SCRIPT, encoding="utf-8", newline="\n")
        if os.name == "nt":
            fake_bin = self.root / "fake_codex.cmd"
            fake_bin.write_text(f'@echo off\r\n"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
        else:
            fake_bin = self.root / "fake_codex.sh"
            fake_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            fake_bin.chmod(0o755)
        self.fake_bin = fake_bin

        self._old_env = {
            "CODEX_HOME": os.environ.get("CODEX_HOME"),
            "AGY_CODEX_DATA_DIR": os.environ.get("AGY_CODEX_DATA_DIR"),
            "CODEX_BIN": os.environ.get("CODEX_BIN"),
            "ANTIGRAVITY_CONVERSATION_ID": os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
            "GIT_CEILING_DIRECTORIES": os.environ.get("GIT_CEILING_DIRECTORIES"),
        }
        os.environ["CODEX_HOME"] = str(self.codex_home)
        os.environ["AGY_CODEX_DATA_DIR"] = str(self.data_dir)
        os.environ["CODEX_BIN"] = str(self.fake_bin)
        os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root.resolve())

        self.manager = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
        self.server = mcp_server.McpServer(manager=self.manager)

    def tearDown(self) -> None:
        self.manager.shutdown()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        # Windows may observe a directory entry that disappeared after the rmtree scan.
        for attempt in range(5):
            try:
                self._tmp.cleanup()
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (32, 145) or attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def test_protocol_and_visibility_separation(self) -> None:
        init = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "agy-codex")
        self.assertEqual(init["result"]["serverInfo"]["version"], "1.8.0")

        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
        for model_tool in (
            "list_codex_models",
            "start_codex_task",
            "wait_codex_task",
            "get_codex_task_status",
            "stop_codex_task",
            "close_codex_task",
            "open_codex_panel",
            "steer_codex_task",
        ):
            self.assertIn(model_tool, tools)
            self.assertNotEqual(
                ((tools[model_tool].get("_meta") or {}).get("ui") or {}).get("visibility"),
                ["app"],
            )

        for app_tool in (
            "start_user_task",
            "check_for_updates",
            "start_plugin_update",
            "get_update_status",
            "get_run_events",
            "list_runs",
            "close_run",
            "reopen_run",
            "pin_run",
            "destroy_run",
            "get_history",
            "send_followup",
            "toggle_codex_enabled",
            "toggle_exclude_orchestrator",
            "get_stats",
            "get_workbench_config",
            "save_workbench_config",
            "preview_resolved_command",
            "run_doctor",
            "cancel_run",
            "steer_run",
            "start_private_oauth_login",
            "get_private_oauth_status",
            "cancel_private_oauth_login",
            "logout_private_oauth",
        ):
            self.assertIn(app_tool, tools)
            self.assertEqual(tools[app_tool]["_meta"]["ui"]["visibility"], ["app"])

        visible = [tool for tool in tools.values() if ((tool.get("_meta") or {}).get("ui") or {}).get("visibility") != ["app"]]
        self.assertEqual(len(visible), 10)
        self.assertLessEqual(len(json.dumps(visible, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
                             8908)
        start_schema = tools["start_codex_task"]["inputSchema"]
        self.assertEqual(start_schema["oneOf"], [{"required": ["prompt"]}, {"required": ["review_target"]}])
        start_props = start_schema["properties"]
        self.assertEqual(start_props["persist"]["default"], "auto")
        for field_name in ("context_files", "acceptance_criteria", "non_goals", "review_target"):
            self.assertIn(field_name, start_props)

        defined_names = {t["name"] for t in mcp_server.TOOLS_DEF}
        for removed_tool in ("list_local_sessions", "get_local_session_detail"):
            self.assertNotIn(removed_tool, tools)
            self.assertNotIn(removed_tool, defined_names)

        tab_prop = tools["open_codex_panel"]["inputSchema"]["properties"]["tab"]
        self.assertIn("history", tab_prop.get("enum", []))

        self.assertIsNone(((tools["start_codex_task"].get("_meta") or {}).get("ui") or {}).get("resourceUri"))
        self.assertEqual(tools["open_codex_panel"]["_meta"]["ui"]["resourceUri"], mcp_server.APP_URI)
        panel_meta = tools["open_codex_panel"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]
        self.assertEqual({e["type"] for e in panel_meta}, {"aux_pane", "global"})

        res_read = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": mcp_server.APP_URI}}
        )
        self.assertEqual(res_read["result"]["contents"][0]["mimeType"], "text/html;profile=mcp-app")

    def test_user_direct_can_start_and_resume_while_disabled(self) -> None:
        self._call_tool_raw(4, "toggle_codex_enabled", {"enabled": False})
        args = {"prompt": "Hello Codex", "cwd": str(self.workdir), "mode": "write"}
        self.assertIn("error", self._call_tool_raw(5, "start_codex_task", {**args, "origin": "user"}))
        result = self._call_tool_raw(6, "start_user_task", args)["result"]["structuredContent"]
        self.assertEqual(result["origin"], "user")
        self.assertTrue(result["persist"])
        self.assertTrue(result["raw"])
        self.assertEqual(result["role"], "用户直连")
        self.assertEqual(result["parent_session_id"], "user-direct")
        self.assertEqual(result["parent_session_title"], "用户直连 Codex")
        self.assertFalse(any("Write task prompt is short" in message for message in result["warnings"]))
        self.assertEqual(result["runs"][0]["run_id"], result["run_id"])
        run_id = result["run_id"]
        done = self.manager.wait_runs([run_id], timeout=10)
        self.assertEqual(done["status"], "done")
        self.assertIsInstance(done["result"], str)
        self.assertEqual(codex_run.normalize_session_uuid(done["session_id"]), done["session_id"])

        # 从新 RunManager 的磁盘记录恢复，确保重启后仍保留直连属性。
        second = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
        self.addCleanup(second.shutdown)
        summary = second.send_followup(run_id, "Follow-up question")
        self.assertTrue(summary["ok"], summary)
        for key in ("origin", "raw", "role", "parent_session_id", "parent_session_title", "cwd", "mode", "model",
                    "provider", "effort", "preset", "config_mode", "persist"):
            self.assertEqual(summary[key], done[key], key)
        followup = second.wait_runs([summary["run_id"]], timeout=10)
        self.assertEqual(followup["session_id"], done["session_id"])
        self.assertEqual(followup["status"], "done")

        for name in ("open_codex_panel", "list_runs", "get_workbench_config"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "user-direct"}):
                args = {"parent_session_id": "user-direct"} if name == "get_workbench_config" else {}
                payload = self._call_tool_raw(7, name, args)["result"]["structuredContent"]
                self.assertEqual(Path(payload["default_cwd"]).resolve(), self.workdir.resolve())
                if name == "get_workbench_config":
                    self.assertEqual(payload["plugin_version"], payload["disk_version"])

    def test_default_cwd_uses_only_host_workspace_or_same_session(self) -> None:
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_WORKSPACE_ROOT": "", "WORKSPACE_FOLDER": "",
                                         "ANTIGRAVITY_CONVERSATION_ID": ""}):
            run = self.manager.start_run({"prompt": "scoped", "cwd": str(self.workdir), "conversation_id": "one"})
            self.assertTrue(run.done_event.wait(10))
            self.assertEqual(self.manager.infer_default_cwd("one"), str(self.workdir.resolve()))
            self.assertEqual(self.manager.infer_default_cwd("two"), "")
            self.assertEqual(self.manager.infer_default_cwd(), "")
            with mock.patch.dict(os.environ, {"WORKSPACE_FOLDER": str(self.root)}):
                self.assertEqual(self.manager.infer_default_cwd("one"), str(self.root.resolve()))
                with mock.patch.dict(os.environ, {"ANTIGRAVITY_WORKSPACE_ROOT": str(self.workdir)}):
                    self.assertEqual(self.manager.infer_default_cwd("two"), str(self.workdir.resolve()))

    def test_workbench_config_default_cwd_requires_explicit_session(self) -> None:
        env = {"ANTIGRAVITY_WORKSPACE_ROOT": "", "WORKSPACE_FOLDER": "", "ANTIGRAVITY_CONVERSATION_ID": "one"}
        with mock.patch.dict(os.environ, env):
            run = self.manager.start_run({"prompt": "scoped", "cwd": str(self.workdir), "conversation_id": "one"})
            self.assertTrue(run.done_event.wait(10))
            tools = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
            tool = next(t for t in tools if t["name"] == "get_workbench_config")
            self.assertEqual(tool["inputSchema"]["properties"]["parent_session_id"], {"type": "string"})
            for args, expected in (({}, ""), ({"parent_session_id": " "}, ""),
                                   ({"parent_session_id": "two"}, ""),
                                   ({"parent_session_id": "one"}, str(self.workdir.resolve()))):
                with self.subTest(args=args):
                    reply = self._call_tool_raw(2, "get_workbench_config", args)
                    self.assertEqual(reply["result"]["structuredContent"]["default_cwd"], expected)

    def test_run_cwd_validation_happens_before_creating_resources(self) -> None:
        base = {"prompt": "invalid cwd", "worktree": "not-created"}
        for cwd in ({}, {"cwd": ""}, {"cwd": "."}, {"cwd": "relative/path"}):
            with self.subTest(cwd=cwd), self.assertRaisesRegex(ValueError, "explicit absolute 'cwd'"):
                self.manager.start_run({**base, **cwd})
        for cwd in ("", str(self.root / "absent")):
            with self.subTest(cwd=cwd), self.assertRaisesRegex(ValueError, "directory"):
                self.manager.start_run({**base, "mode": "read-only", "cwd": cwd})
        self.assertEqual(list(self.manager.runs_dir.iterdir()), [])
        self.assertFalse((self.data_dir / "worktrees").exists())

    def test_update_tool_routes(self) -> None:
        updater = mcp_server.codex_updater
        root = mcp_server.PLUGIN_ROOT
        with mock.patch.object(updater, "check_for_updates", return_value={"latest_id": "1.6.0"}) as check:
            result = self._call_tool_raw(8, "check_for_updates", {"force": True, "channel": "release", "dismiss_version": "1.6.0", "respect_auto_check": True})
            self.assertEqual(result["result"]["structuredContent"], {"latest_id": "1.6.0"})
            check.assert_called_once_with(root, self.data_dir, force=True, channel="release", dismiss_version="1.6.0",
                                          respect_auto_check=True)
        with mock.patch.object(updater, "start_plugin_update", return_value={"status": "checking"}) as start:
            result = self._call_tool_raw(9, "start_plugin_update", {"channel": "main", "expected_version": "1.6.0"})
            self.assertEqual(result["result"]["structuredContent"], {"status": "checking"})
            start.assert_called_once_with(root, self.data_dir, channel="main", expected_version="1.6.0", codex_home=self.codex_home)
        result = self._call_tool_raw(10, "get_update_status", {})["result"]["structuredContent"]
        self.assertEqual(result["status"], "idle")
        self.assertEqual(result["current_version"], updater.read_local_install_info(root)["current_version"])

    def test_cli_capability_probe_cache_validation_and_search_position(self) -> None:
        exec_help_lines = [
            "Usage: codex exec [OPTIONS]", "  --ignore-user-config", "  -s, --sandbox <MODE>",
            "  --output-schema <FILE>", "  --json", "  --ephemeral", "  --search", "  -i, --image <FILE>",
        ]
        replies = {("--version",): "codex-cli 1.0", ("exec", "--help"): chr(10).join(exec_help_lines),
                   ("exec", "resume", "--help"): chr(10).join(("Usage: codex exec resume", "  --json"))}

        def cli_probe(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, replies[tuple(args[1:])], "")

        with mock.patch.object(codex_run.subprocess, "run", side_effect=cli_probe) as probe:
            caps = codex_run.probe_cli_capabilities(str(self.fake_bin))
            self.assertTrue(caps["probed"])
            self.assertIn("image", caps["flags"])
            self.assertEqual(caps["resume_flags"], ["json"])
            options = {"codex_home": self.codex_home, "data_dir": self.data_dir, "check_git": False}
            with self.assertLogs(codex_run.__name__, level="WARNING"):
                cmd, meta = codex_run.build_codex_command(str(self.fake_bin), self.workdir, self.root / "out",
                                                         search=True, **options)
            self.assertEqual(cmd[1:3], ["--search", "exec"])
            self.assertNotIn("--thread-source", cmd)
            self.assertTrue(any("--thread-source" in msg for msg in meta["warnings"]))
            resume, _ = codex_run.build_codex_command(str(self.fake_bin), self.workdir, self.root / "out",
                                                      subcommand="resume", **options)
            resume.extend(["resume", "test-session", "-"])
            self.assertLess(resume.index("-s"), resume.index("resume"))
            self.assertLess(resume.index("-C"), resume.index("resume"))
            self.assertEqual(probe.call_count, 3)
            with self.fake_bin.open("ab") as fh:
                fh.write(b" ")
            replies[("exec", "--help")] = chr(10).join(
                line for line in exec_help_lines if line.strip() not in {"--ignore-user-config", "--json"}
            )
            with self.assertRaisesRegex(RuntimeError, r"Incompatible Codex CLI.+--ignore-user-config.+--json"):
                codex_run.build_codex_command(str(self.fake_bin), self.workdir, self.root / "out", **options)
            self.assertEqual(probe.call_count, 6)

    def test_install_receipt_defaults_and_doctor_auth_source(self) -> None:
        self.assertTrue((self.data_dir / mcp_server.codex_catalog.DATA_RECEIPT_FILENAME).is_file())
        receipt = {"codexHome": str(self.codex_home), "dataDir": str(self.data_dir)}
        with (mock.patch.dict(os.environ, {"CODEX_HOME": "", "AGY_CODEX_DATA_DIR": "", "CODEX_WORKER_DATA_DIR": ""}),
              mock.patch.object(mcp_server.codex_catalog, "read_install_receipt", return_value=receipt)):
            self.assertEqual(codex_run.get_codex_home(), self.codex_home)
            self.assertEqual(codex_run.get_plugin_data_dir(), self.data_dir)
            report = codex_run.doctor_report()
            self.assertIn("capabilities", report["checks"]["codex_bin"])
            self.assertTrue(report["checks"]["codex_bin"]["capabilities"]["probed"])
            self.assertTrue(report["checks"]["codex_bin"]["ok"])
            auth = report["checks"]["auth"]
            self.assertEqual((auth["status"], auth["provider"], auth["source"]),
                             ("ready", "gw", "experimental_bearer_token"))
            self.assertTrue(auth["provider_auth_configured"])
            self.assertNotIn("secret-gw-token-999", json.dumps(report))

    def test_read_only_storage_allows_handshake_and_queries_but_rejects_writes(self) -> None:
        with mock.patch.object(mcp_server.codex_catalog, "ensure_data_receipt", side_effect=PermissionError("denied")):
            self.server = mcp_server.McpServer(mcp_server.RunManager(data_dir=self.data_dir))
        result = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIn("result", result)
        for tool in ("list_codex_models", "get_workbench_config", "get_stats"):
            self.assertIn("result", self._call_tool_raw(2, tool, {}), tool)
        for tool, args in (("start_codex_task", {"cwd": str(self.workdir), "prompt": "task"}),
                           ("save_workbench_config", {"enabled": False})):
            result = self._call_tool_raw(2, tool, args)
            self.assertIn("not writable", result["error"]["message"])
            self.assertIn("AGY_CODEX_DATA_DIR", result["error"]["message"])

    def test_unknown_data_directory_is_not_claimed(self) -> None:
        catalog = mcp_server.codex_catalog
        receipt_name = catalog.DATA_RECEIPT_FILENAME
        valid = json.loads((self.data_dir / receipt_name).read_text(encoding="utf-8"))
        invalid_receipts = (None, {"product": "agy-codex"}, {**valid, "schema_version": True},
                            {**valid, "product": "another-product"}, {**valid, "created_at": "invalidZ"},
                            {**valid, "created_at": "2026-05-01T01:23:45+00:00"})
        for i, receipt in enumerate(invalid_receipts):
            with self.subTest(receipt=receipt):
                directory = self.root / f"unknown-{i}"
                directory.mkdir()
                (directory / "unrelated.txt").write_text("preserve", encoding="utf-8")
                if receipt is not None:
                    (directory / receipt_name).write_text(json.dumps(receipt), encoding="utf-8")
                before = {f.name: f.read_bytes() for f in directory.iterdir()}
                with mock.patch.object(catalog, "ensure_data_receipt") as ensure:
                    manager = mcp_server.RunManager(directory, self.codex_home)
                    ensure.assert_not_called()
                self.assertEqual(manager.storage_error,
                                 f"Refusing to claim non-empty directory without valid Agy Codex data receipt: {directory}")
                with self.assertRaisesRegex(ValueError, "Refusing to claim"):
                    manager.start_run({"prompt": "task", "cwd": str(self.workdir)})
                self.server = mcp_server.McpServer(manager)
                self.assertIn("result", self._call_tool_raw(2, "list_codex_models", {}))
                self.assertEqual({f.name: f.read_bytes() for f in directory.iterdir()}, before)

        owned = self.root / "owned"
        owned.mkdir()
        (owned / receipt_name).write_text(json.dumps(valid), encoding="utf-8")
        (owned / "unrelated.txt").write_text("preserve", encoding="utf-8")
        self.assertIsNone(mcp_server.RunManager(owned, self.codex_home).storage_error)
        self.assertTrue((owned / "runs").is_dir())

    def test_default_data_directory_only_migrates_known_files(self) -> None:
        home = self.root / "legacy-home"
        directory = home / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
        directory.mkdir(parents=True)
        (directory / "workbench-config.json").write_text("{}", encoding="utf-8")
        receipt = directory / mcp_server.codex_catalog.DATA_RECEIPT_FILENAME
        with mock.patch.object(Path, "home", return_value=home):
            unrelated = directory / "unrelated.txt"
            unrelated.write_text("preserve", encoding="utf-8")
            rejected = mcp_server.RunManager(directory, self.codex_home)
            self.assertIn("Refusing to claim", rejected.storage_error)
            self.assertFalse(receipt.exists())
            self.assertFalse(rejected.runs_dir.exists())
            unrelated.unlink()
            self.assertIsNone(mcp_server.RunManager(directory, self.codex_home).storage_error)
            self.assertTrue(receipt.is_file())

    def test_doctor_rejects_python_310_and_incompatible_default_cli(self) -> None:
        version = namedtuple("Version", "major minor micro")(3, 10, 0)
        caps = dict(probed=True, version_ok=True, version="old CLI",
                    flags=["ignore_user_config", "sandbox", "json", "output_schema"], resume_flags=[])
        with (mock.patch.object(sys, "version_info", version),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps),
              mock.patch("builtins.print")):
            self.assertEqual(codex_run.run_doctor(), 1)
            report = codex_run.doctor_report(self.codex_home, self.data_dir)
        self.assertFalse(report["checks"]["python"]["ok"])
        self.assertFalse(report["checks"]["codex_bin"]["ok"])
        capabilities = report["checks"]["codex_bin"]["capabilities"]
        self.assertTrue(capabilities["version_ok"])
        self.assertFalse(capabilities["default_run_supported"])
        self.assertEqual(capabilities["missing_required"], ["ephemeral"])
        supported = {**caps, "flags": [*caps["flags"], "ephemeral"]}
        with mock.patch.object(codex_run, "probe_cli_capabilities", return_value=supported):
            report = codex_run.doctor_report(self.codex_home, self.data_dir)
        self.assertTrue(report["checks"]["python"]["ok"])
        self.assertTrue(report["checks"]["codex_bin"]["ok"])
        capabilities = report["checks"]["codex_bin"]["capabilities"]
        self.assertTrue(capabilities["default_run_supported"])
        self.assertEqual(capabilities["missing_required"], [])

    def test_preflight_failure_leaves_no_run_or_worktree(self) -> None:
        base = {"prompt": "preflight", "cwd": str(self.workdir), "worktree": "not-created", "persist": False}
        with mock.patch.object(codex_run, "find_codex_bin", side_effect=FileNotFoundError("missing CLI")):
            with self.assertRaisesRegex(FileNotFoundError, "missing CLI"):
                self.manager.start_run(base)
        with self.assertRaisesRegex(ValueError, "Unknown preset"):
            self.manager.start_run({**base, "preset": "unknown"})
        caps = {"probed": True, "flags": ["ignore_user_config", "sandbox", "output_schema"]}
        with mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps):
            with self.assertRaisesRegex(RuntimeError, "required flags.+--json"):
                self.manager.start_run(base)
        caps["flags"].extend(["json", "thread_source"])
        with mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps):
            with self.assertRaisesRegex(RuntimeError, r"required flags.+--ephemeral"):
                self.manager.start_run(base)
            for kwargs in ({"persist": True}, {"allow_ephemeral": False}):
                cmd, _ = codex_run.build_codex_command(str(self.fake_bin), self.workdir, self.root / "out", **kwargs)
                self.assertNotIn("--ephemeral", cmd)
        self.assertEqual(list(self.manager.runs_dir.iterdir()), [])
        self.assertFalse((self.data_dir / "worktrees").exists())
        cli_logs = self.root / "cli-logs"
        argv = ["codex_run.py", "exec", "-C", str(self.workdir), "--prompt", "test",
                "--log-dir", str(cli_logs), "--worktree", "not-created", "--preset", "unknown"]
        with mock.patch.object(sys, "argv", argv), self.assertRaisesRegex(ValueError, "Unknown preset"):
            codex_run.main()
        with (mock.patch.object(sys, "argv", argv[:-2]),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps),
              self.assertRaisesRegex(RuntimeError, r"required flags.+--ephemeral")):
            codex_run.main()
        self.assertFalse(cli_logs.exists())
        self.assertFalse((self.data_dir / "worktrees").exists())

    def test_launch_failure_rolls_back_new_git_worktree_and_branch(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com",
                                 "commit", "--allow-empty", "-m", "base"]):
            result = codex_run.run_git(self.workdir, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        codex_run.probe_cli_capabilities(str(self.fake_bin))
        original_popen = subprocess.Popen

        def fail_worker(args, *rest, **kwargs):
            if "-o" in args:
                raise OSError("simulated launch failure")
            return original_popen(args, *rest, **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=fail_worker):
            state = self.manager.start_run({"cwd": str(self.workdir), "prompt": "test", "worktree": "rollback-mcp"})
            self.assertTrue(state.done_event.wait(10))
            self.assertEqual(state.status, "error")
            self.assertIn("simulated launch failure", state.error)
            argv = ["codex_run.py", "exec", "-C", str(self.workdir), "--prompt", "test",
                    "--log-dir", str(self.root / "cli-logs"), "--worktree", "rollback-cli"]
            with mock.patch.object(sys, "argv", argv), self.assertRaisesRegex(OSError, "simulated launch failure"):
                codex_run.main()
        self.assertEqual(list((self.data_dir / "worktrees").iterdir()), [])
        branches = codex_run.run_git(self.workdir, ["branch", "--list", "codex/rollback-*"])
        self.assertEqual(branches.returncode, 0, branches.stderr)
        self.assertFalse(branches.stdout.strip())

    def test_persisted_pid_missing_or_reused_does_not_signal(self) -> None:
        examples = ((None, 456, True, "running"), (123, None, True, "running"),
                    (True, 456, True, "running"), (123, 456, True, "error"), (123, 123, False, "error"))
        for index, (created, current, alive, status) in enumerate(examples):
            with self.subTest(created=created, current=current, alive=alive):
                run_id = f"external-{index}"
                path = self.manager._state_path(run_id)
                mcp_server.codex_catalog.atomic_write_text(path, json.dumps({
                    "run_id": run_id, "status": "running", "pid": 4242, "process_create_time": created,
                    "owner_instance_id": "previous-manager", "started_at": time.time(),
                }))
                exit_check = (mock.patch.object(codex_run, "_open_windows_process",
                                                return_value=(mock.Mock(GetLastError=mock.Mock(return_value=87)), None))
                              if os.name == "nt" and not alive else nullcontext())
                with (exit_check, mock.patch.object(codex_run, "is_pid_alive", return_value=alive),
                      mock.patch.object(codex_run, "get_process_create_time", return_value=current),
                      mock.patch.object(codex_run, "terminate_verified_process") as terminate,
                      mock.patch.object(os, "kill", side_effect=ProcessLookupError) as kill):
                    summary = self.manager._get_summary(run_id)
                    self.assertEqual(summary["status"], status)
                    self.assertIs(summary["process_verified"], False)
                    cancelled = self.manager.cancel_run(run_id)
                    self.assertEqual(cancelled["status"], "cancelled")
                    self.assertIn("无法核实原进程所有权", cancelled["error"])
                    flag = json.loads(path.with_name("cancel.flag").read_text(encoding="utf-8"))
                    self.assertEqual(flag["reason"], cancelled["error"])
                    self.assertEqual(flag["cancelled_at"], cancelled["finished_at"])
                    terminate.assert_not_called()
                    if not alive and os.name != "nt":
                        kill.assert_called_once_with(4242, 0)
                    else:
                        kill.assert_not_called()

    def test_macos_process_start_time_uses_controlled_ps_and_matches_snapshot(self) -> None:
        started = "Fri May 1 12:34:56 2026"
        ps = subprocess.CompletedProcess([], 0, "  Fri  May  1 12:34:56 2026  " + chr(10), "")
        with (mock.patch.object(codex_run.os, "name", "posix"), mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(codex_run, "is_pid_alive", return_value=True),
              mock.patch.object(subprocess, "run", return_value=ps) as run):
            self.assertEqual(codex_run.get_process_create_time(4242), started)
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["/bin/ps", "-p", "4242", "-o", "lstart="])
            self.assertEqual((kwargs["env"]["LC_ALL"], kwargs["env"]["TZ"], kwargs["timeout"]), ("C", "UTC", 2))
            snapshot = {"status": "running", "pid": 4242, "process_create_time": started}
            self.assertTrue(self.manager._normalize_persisted_state(snapshot)["process_verified"])
            run.side_effect = subprocess.TimeoutExpired(args[0], 2)
            self.assertIsNone(codex_run.get_process_create_time(4242))

    def test_cancel_flag_wins_interleaved_worker_snapshots_in_mcp_and_cli(self) -> None:
        external = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
        self.addCleanup(external.shutdown)
        writer = codex_run.write_run_snapshot
        for source in ("mcp", "cli"):
            for phase in ("running", "done"):
                with self.subTest(source=source, phase=phase):
                    run_id = f"race-{source}-{phase}"
                    path = self.manager._state_path(run_id)
                    if source == "mcp":
                        state = mcp_server.RunState(run_id=run_id, cwd=str(self.workdir), mode="write",
                                                    config_mode="isolated", model=None, provider=None,
                                                    effort=None, preset=None, prompt="stale snapshot", raw=True)

                        def progress():
                            self.manager._persist_state(state, force=True)

                        def finish():
                            self.manager._finish_worker(state, mock.Mock(returncode=0), 0, False, None, None, {}, deque())
                    else:
                        syncer = codex_run.PanelStateSyncer(self.manager.runs_dir, {"run_id": run_id})
                        state = syncer.state

                        def progress():
                            syncer.write(force=True)

                        def finish():
                            state.update(status="done", ok=True)
                            syncer.write(force=True)

                    progress()
                    cancelled = []

                    def interleave(target, payload, **kwargs):
                        # 另一管理器在旧快照生成后、替换 state.json 前完成取消。
                        self.assertEqual((target, payload["status"]), (path, phase))
                        cancelled.append(external.cancel_run(run_id))
                        self.assertTrue(path.with_name("cancel.flag").is_file())
                        return writer(target, payload, **kwargs)

                    with mock.patch.object(codex_run, "write_run_snapshot", side_effect=interleave):
                        (progress if phase == "running" else finish)()
                    self.assertEqual(len(cancelled), 1)
                    if phase == "running":
                        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "cancelled")
                        progress()
                        finish()
                    final = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(final["status"], "cancelled")
                    self.assertEqual(final["error"], cancelled[0]["error"])
                    self.assertEqual(external._get_summary(run_id)["status"], "cancelled")
                    self.assertEqual(state.status if source == "mcp" else state["status"], "cancelled")

    @unittest.skipUnless(os.name == "nt" or hasattr(os, "pidfd_open"), "requires race-safe cross-process termination")
    def test_persisted_verified_cancel_is_kept_by_original_worker(self) -> None:
        state = self.manager.start_run({"prompt": "SLEEP_LONG external cancel", "cwd": str(self.workdir)})
        external = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
        self.addCleanup(external.shutdown)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if external._get_summary(state.run_id)["status"] == "running":
                break
            time.sleep(0.02)
        self.assertEqual(external._get_summary(state.run_id)["status"], "running")
        with mock.patch.object(codex_run, "terminate_verified_process", wraps=codex_run.terminate_verified_process) as fallback:
            stopped = external.cancel_run(state.run_id)
            fallback.assert_not_called()
        self.assertEqual((stopped["status"], stopped["error"]), ("cancelled", "Cancelled by user."))
        self.assertTrue(state.done_event.wait(5))
        self.assertEqual(self.manager._get_summary(state.run_id)["status"], "cancelled")
        self.assertEqual(external._get_summary(state.run_id)["status"], "cancelled")

    @unittest.skipUnless(os.name == "nt", "Windows handle probe")
    def test_windows_pid_probe_uses_read_only_handle(self) -> None:
        current_pid = os.getpid()
        kernel = codex_run.ctypes.windll.kernel32
        original = kernel.OpenProcess
        with (mock.patch.object(kernel, "OpenProcess", wraps=original) as open_process,
              mock.patch.object(os, "kill") as kill, mock.patch.object(subprocess, "run") as run):
            self.assertTrue(codex_run.is_pid_alive(current_pid))
            self.assertIsInstance(codex_run.get_process_create_time(current_pid), int)
            self.assertEqual(open_process.call_args_list, [mock.call(0x1000, False, current_pid)] * 2)
            open_process.return_value = None
            self.assertFalse(codex_run.is_pid_alive(current_pid))
            self.assertIsNone(codex_run.get_process_create_time(current_pid))
            kill.assert_not_called()
            run.assert_not_called()

    def test_structured_classifier_and_both_execution_paths_normalize_handoff(self) -> None:
        defaults = dict(raw=False, exit_code=0, timed_out=False, cancelled=False, parsed_result=None, error=None)
        valid = {"status": "done", "summary": "ok", "changed_files": [], "risks": [], "next_steps": [],
                 "verification": [{"command": "pytest -q", "passed": True, "notes": "ok"}]}
        self.assertEqual(codex_run.classify_terminal_result(**defaults)[0], "error")
        self.assertEqual(codex_run.classify_terminal_result(**{**defaults, "parsed_result": "plain text"})[0], "error")
        aliases = {"done": ("OK", "success", "succeeded", "passed", "completed", "complete", "finished"),
                   "partial": ("incomplete",), "blocked": ("needs_decision",)}
        for status, inputs in aliases.items():
            for alias in inputs:
                with self.subTest(alias=alias):
                    normalized, warnings = codex_run.normalize_handoff_payload(None, {**valid, "status": alias})
                    self.assertEqual(normalized, {**valid, "status": status})
                    self.assertTrue(warnings)
        wrapped = 'Intro\n```json\n{"status":"incomplete","message":"Braces } in a string","changed_files":"a.py",' \
                  '"risks":[null,4],"verification":["python -B -m unittest",{"cmd":"pytest","passed":false}]}\n```\nEnd'
        self.assertTrue(codex_run.is_structured_handoff_text(wrapped))
        expected = {"status": "partial", "summary": "Braces } in a string", "changed_files": ["a.py"], "risks": ["4"],
                    "next_steps": [], "verification": [{"command": "pytest", "passed": False, "notes": ""}]}
        normalized_wrapped, wrapped_warnings = codex_run.normalize_handoff_payload(wrapped, None)
        self.assertEqual(normalized_wrapped, expected)
        self.assertTrue(any("Omitted unverified command string" in w for w in wrapped_warnings))
        self.assertEqual(codex_run.normalize_handoff_payload('Prefix {"output":"finished"} suffix', None)[0]["summary"], "finished")
        check = codex_run.normalize_handoff_payload(None, {"conclusion": "finished", "verification": {"name": "check", "exit_code": 0}})
        self.assertEqual(check[0]["verification"], [{"command": "check", "passed": True, "notes": ""}])
        self.assertTrue(any("defaulted to done" in w for w in check[1]))
        for status in ("done", "partial", "blocked"):
            result = codex_run.classify_terminal_result(**{**defaults, "parsed_result": {**valid, "status": status}})
            self.assertEqual(result, (status, None if status == "done" else "ok"))
        cases = (({"raw": True}, "done"), ({"raw": True, "timed_out": True}, "error"),
                 ({"raw": True, "exit_code": 1}, "error"), ({"timed_out": True, "cancelled": True}, "cancelled"))
        for overrides, terminal in cases:
            self.assertEqual(codex_run.classify_terminal_result(**{**defaults, **overrides})[0], terminal)

        output = self.root / "missing-output"
        direct = codex_run.run_codex([sys.executable, "-c", "pass"], self.root / "direct.log", output, 0, quiet=True,
                                     codex_home=self.codex_home, data_dir=self.data_dir)
        self.assertEqual((direct["status"], direct["error"]),
                         ("error", "Structured handoff output missing required fields or invalid schema"))
        build = codex_run.build_codex_command

        def no_output(*args, **kwargs):
            _, meta = build(*args, **kwargs)
            return [sys.executable, "-c", "pass"], meta

        with mock.patch.object(codex_run, "build_codex_command", side_effect=no_output):
            state = self.manager.start_run({"prompt": "no output", "cwd": str(self.workdir)})
        self.assertTrue(state.done_event.wait(10))
        self.assertEqual((state.status, state.error), (direct["status"], direct["error"]))
        self.assertIn("error", [event["kind"] for event in state.events])

        strict = json.dumps({**expected, "verification": ["not actually run", *expected["verification"]]})
        for text, status, wait_for_file in ((strict, "partial", True), ("  Still investigating.  ", "error", False)):
            with self.subTest(status=status):
                event = {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
                base = "import json,sys; sys.stdin.read(); print(" + repr(json.dumps(event)) + "); "
                if wait_for_file:
                    base += "from pathlib import Path; Path(sys.argv[1]).write_text(" + repr(text) + ",encoding='utf-8'); "
                direct = codex_run.run_codex([sys.executable, "-c", base, str(output)], self.root / "direct.log", output, 0,
                                             quiet=True, codex_home=self.codex_home, data_dir=self.data_dir)

                def gateway_output(*args, **kwargs):
                    _, metadata = build(*args, **kwargs)
                    return [sys.executable, "-c", base, str(args[2])], metadata

                with mock.patch.object(codex_run, "build_codex_command", side_effect=gateway_output):
                    state = self.manager.start_run({"prompt": "gateway output", "cwd": str(self.workdir)})
                self.assertTrue(state.done_event.wait(10))
                self.assertEqual((state.status, direct["status"]), (status, status))
                self.assertEqual(state.result, direct["result"])
                self.assertTrue(direct["warnings"])
                self.assertIn(direct["warnings"][0], state.warnings)
                if status == "partial":
                    self.assertEqual(state.result, expected)
                    self.assertNotIn("commentary", [event["kind"] for event in state.events])
                else:
                    self.assertIsNone(state.result)
                    self.assertEqual(state.diagnostic_output, "Still investigating.")
                output.unlink(missing_ok=True)

    def test_briefs_keep_all_adjudication_risks_and_offer_account_default(self) -> None:
        risks = [f"risk-{n:02}" for n in range(15)]
        for status in ("done", "blocked", "partial"):
            report = mcp_server.format_wait_or_status_brief({"run_id": "digest", "status": status, "result": {"risks": risks}})
            self.assertIn(risks[9], report)
            if status == "done":
                self.assertNotIn(risks[-1], report)
                self.assertIn("+5 more", report)
            else:
                self.assertIn(risks[-1], report)
        models = {"models": [], "all_models_count": 0, "effective_defaults": {"model": None}}
        report = mcp_server.format_models_brief(models)
        self.assertIn("直接调用 `start_codex_task`（省略 `model` 参数）", report)
        self.assertIn("实际模型身份以运行期观测为准", report)
        self.assertNotIn("省略 `model` 参数", mcp_server.format_models_brief({**models, "default_model_blocked": True}))

    def test_model_brief_uses_unfiltered_count_and_start_blocks_excluded_default(self) -> None:
        catalog = mcp_server.codex_catalog
        payload = {"models": [], "all_models_count": 1, "visible_models_count": 0,
                   "effective_defaults": {"model": None}, "default_model_blocked": False}
        with (mock.patch.object(catalog, "discover_models_and_config", return_value=payload),
              mock.patch.object(catalog, "resolve_effective_run_config") as resolve):
            reply = self._call_tool_raw(2, "list_codex_models", {"query": "no match"})["result"]
            self.assertNotIn("省略 `model` 参数", reply["content"][0]["text"])
            resolve.assert_not_called()

        self.manager.save_workbench_config({"excluded_models": ["demo/model-a"]})
        reply = self._call_tool_raw(3, "list_codex_models", {})["result"]
        self.assertTrue(reply["structuredContent"]["default_model_blocked"])
        self.assertIn("Choose another model or remove its exclusion", reply["content"][0]["text"])
        self.assertNotIn("省略 `model` 参数", reply["content"][0]["text"])
        base = {"prompt": "blocked default", "cwd": str(self.workdir)}
        with mock.patch.object(codex_run, "find_codex_bin") as find:
            with self.assertRaisesRegex(ValueError, "default Codex model is excluded"):
                self.manager.start_run(base)
            find.assert_not_called()
        self.assertEqual(list(self.manager.runs_dir.iterdir()), [])
        explicit = self.manager.start_run({**base, "model": "demo/model-b"})
        self.assertTrue(explicit.done_event.wait(10))
        self.assertEqual(explicit.status, "done")

    def test_token_snapshots_prefer_last_usage_and_never_reuse_resume_total(self) -> None:
        def state(resume=None):
            return mcp_server.RunState(run_id="snapshot" if not resume else "resumed", cwd=str(self.workdir),
                                       mode="read-only", config_mode="isolated", model=None, provider=None,
                                       effort=None, preset=None, prompt="test", resume_session_id=resume)

        def snapshot(st, **info):
            self.manager._handle_json_event(st, {"type": "event_msg", "payload": {"type": "token_count", "info": info}})

        first, resumed = state(), state("previous-session")
        total = {"input_tokens": 1200, "output_tokens": 150}
        last = {"input_tokens": 200, "output_tokens": 25}
        snapshot(first, total_token_usage=total)
        snapshot(resumed, total_token_usage=total)
        self.assertEqual((first.tokens_used, first.usage_source), (1350, "total_token_usage"))
        self.assertIsNone(first.context_tokens)
        self.assertEqual((resumed.tokens_used, resumed.usage_source), (None, "none"))
        for st in (first, resumed):
            snapshot(st, total_token_usage=total, last_token_usage=last)
            snapshot(st, total_token_usage=total)
            self.assertEqual((st.tokens_used, st.usage_source), (225, "last_token_usage"))
            self.manager._handle_json_event(st, {"type": "turn.completed", "usage": {"output_tokens": 2}})
            snapshot(st, total_token_usage=total, last_token_usage=last)
            self.assertEqual((st.tokens_used, st.to_summary_dict()["usage_source"]), (2, "turn.completed"))

    def test_preview_doctor_models_and_empty_panel(self) -> None:
        models_res = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "list_codex_models", "arguments": {}}}
        )["result"]["structuredContent"]
        self.assertNotIn("secret-gw-token-999", json.dumps(models_res))
        self.assertTrue(any(p["id"] == "gw" for p in models_res["providers"]))

        preview_res = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "preview_resolved_command", "arguments": {"preset": "debug"}},
            }
        )["result"]["structuredContent"]
        self.assertNotIn("secret-gw-token-999", json.dumps(preview_res))
        self.assertIn("xhigh", json.dumps(preview_res))

        panel_res = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "open_codex_panel", "arguments": {}}}
        )["result"]["structuredContent"]
        self.assertEqual(panel_res["view"], "panel")
        self.assertEqual(panel_res["tab"], "subagents")

        doc_res = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "run_doctor", "arguments": {}}}
        )["result"]["structuredContent"]
        self.assertTrue(doc_res["checks"]["auth"]["ok"])
        self.assertNotIn("secret-gw-token-999", json.dumps(doc_res))

    def test_end_to_end_start_status_rolling_wait_and_stop(self) -> None:
        # Start two runs: one fast, one slow
        r_fast = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "start_codex_task",
                    "arguments": {"prompt": "Quick task", "cwd": str(self.workdir), "preset": "fast"},
                },
            }
        )["result"]["structuredContent"]
        r_slow = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "start_codex_task",
                    "arguments": {"prompt": "SLEEP_LONG task", "cwd": str(self.workdir), "mode": "read-only"},
                },
            }
        )["result"]["structuredContent"]

        # Non-blocking status check
        st = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {"name": "get_codex_task_status", "arguments": {"run_ids": [r_fast["run_id"], r_slow["run_id"]]}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(len(st["runs"]), 2)

        # Rolling wait with wait_mode="any" returns fast run while slow is still running
        w_any = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 23,
                "method": "tools/call",
                "params": {
                    "name": "wait_codex_task",
                    "arguments": {"run_ids": [r_fast["run_id"], r_slow["run_id"]], "wait_mode": "any", "timeout": 10},
                },
            }
        )["result"]["structuredContent"]
        self.assertFalse(w_any["wait_timed_out"])
        self.assertIn(r_fast["run_id"], w_any["finished_ids"])

        # Waiting briefly on slow run returns wait_timed_out=True without failing it
        w_to = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 24,
                "method": "tools/call",
                "params": {"name": "wait_codex_task", "arguments": {"run_id": r_slow["run_id"], "timeout": 1}},
            }
        )["result"]["structuredContent"]
        self.assertTrue(w_to.get("wait_timed_out"))
        self.assertEqual(w_to.get("status"), "running")

        # Stop slow run cleanly
        stopped = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 25,
                "method": "tools/call",
                "params": {"name": "stop_codex_task", "arguments": {"run_id": r_slow["run_id"]}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(stopped["status"], "cancelled")

        # Verify fast run completed with structured result and stripped pwsh wrapper
        ev_fast = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 26,
                "method": "tools/call",
                "params": {"name": "get_run_events", "arguments": {"run_id": r_fast["run_id"]}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(ev_fast["status"], "done")
        self.assertEqual(ev_fast["tokens_used"], 1350)
        self.assertEqual(ev_fast["result"]["changed_files"], ["src/demo.py"])
        cmd_ev = next(e for e in ev_fast["events"] if e["kind"] == "command")
        self.assertEqual(cmd_ev["display_command"], "pytest -q")

        # Verify events.jsonl is stored separately and state.json does not embed events
        run_dir = self.data_dir / "runs" / r_fast["run_id"]
        state_disk = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("events", state_disk)
        events_file = run_dir / "events.jsonl"
        self.assertTrue(events_file.is_file())
        disk_events = [
            json.loads(line)
            for line in events_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertTrue(len(disk_events) >= 1)
        self.assertEqual(len(ev_fast["events"]), len(disk_events))

    def test_list_codex_models_never_lists_hidden_models(self) -> None:
        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "demo/visible-m"',
                    'model_provider = "gw"',
                    'model_catalog_json = "models-catelog.local.json"',
                    "",
                    "[model_providers.gw]",
                    'name = "Gateway"',
                    'base_url = "https://gw.example.com/v1"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        (self.codex_home / "models-catelog.local.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "demo/visible-m",
                            "display_name": "Visible Model",
                            "visibility": "list",
                            "supported_reasoning_levels": ["low", "medium", "high"],
                        },
                        {
                            "slug": "demo/hidden-m",
                            "display_name": "Hidden Model",
                            "visibility": "hide",
                            "supported_reasoning_levels": ["low", "medium"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
            newline="\n",
        )

        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 30, "method": "tools/list"})
        list_tool = next(t for t in tools_resp["result"]["tools"] if t["name"] == "list_codex_models")
        self.assertNotIn("include_hidden", list_tool["inputSchema"]["properties"])

        for call_id, args in ((31, {}), (32, {"include_hidden": True})):
            res = self.server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": call_id,
                    "method": "tools/call",
                    "params": {"name": "list_codex_models", "arguments": args},
                }
            )["result"]["structuredContent"]
            slugs = [m["slug"] for m in res["models"]]
            self.assertIn("demo/visible-m", slugs)
            self.assertNotIn("demo/hidden-m", slugs)
            self.assertNotIn("hidden_models_count", res)
            self.assertEqual(res["all_models_count"], res["visible_models_count"])

        wb_default = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 33, "method": "tools/call", "params": {"name": "get_workbench_config", "arguments": {}}}
        )["result"]["structuredContent"]
        self.assertNotIn("demo/hidden-m", [m["slug"] for m in wb_default["models"]])

        wb_inc = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 34,
                "method": "tools/call",
                "params": {"name": "get_workbench_config", "arguments": {"include_hidden": True}},
            }
        )["result"]["structuredContent"]
        self.assertIn("demo/hidden-m", [m["slug"] for m in wb_inc["models"]])

    def test_subagent_declaration_in_inherit_and_profile_modes(self) -> None:
        for cfg_mode in ("inherit", "profile"):
            cmd, _ = codex_run.build_codex_command(
                str(self.fake_bin),
                self.workdir,
                self.root / f"out-{cfg_mode}.json",
                codex_home=self.codex_home,
                data_dir=self.data_dir,
                cli_config_mode=cfg_mode,
                check_git=False,
            )
            joined = " ".join(cmd)
            self.assertIn("agents.enabled=false", joined)
            self.assertIn("features.multi_agent=false", joined)
            self.assertIn("SUBAGENT ROLE DECLARATION", joined)

        ephemeral_cmd, _ = codex_run.build_codex_command(
            str(self.fake_bin),
            self.workdir,
            self.root / "out-ephemeral.json",
            codex_home=self.codex_home,
            data_dir=self.data_dir,
            persist=False,
            check_git=False,
        )
        self.assertIn("--ephemeral", ephemeral_cmd)
        self.assertIn("--thread-source", ephemeral_cmd)
        ts_idx = ephemeral_cmd.index("--thread-source")
        self.assertEqual(ephemeral_cmd[ts_idx + 1], "subagent")

    def test_strip_shell_wrapper_windows_paths_and_blocked_handoff(self) -> None:
        self.assertEqual(
            codex_run.strip_shell_wrapper(
                '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -Command "python --version"'
            ),
            "python --version",
        )
        self.assertEqual(
            codex_run.strip_shell_wrapper('"C:\\windows\\system32\\bash.exe" -lc \'ls -la\''),
            "ls -la",
        )

        wt_root = codex_run.get_worktree_root(self.data_dir)
        self.assertEqual(wt_root, (self.data_dir / "worktrees").resolve())

        blocked_py = self.root / "fake_blocked.py"
        blocked_py.write_text(
            '\n'.join(
                [
                    "import json, sys",
                    "from pathlib import Path",
                    "args = sys.argv[1:]",
                    "if args == ['--version']: print('codex-cli 0.172.0'); sys.exit(0)",
                    "if '--help' in args and 'exec' in args: print('Usage: codex exec\\n  --ignore-user-config\\n  --sandbox\\n  --output-schema\\n  --json\\n  --ephemeral\\n  --thread-source\\n'); sys.exit(0)",
                    "out_file = next((Path(args[i+1]) for i, a in enumerate(args) if a == '-o' and i + 1 < len(args)), None)",
                    'payload = {"status": "blocked", "summary": "sandbox policy rejected shell", "changed_files": [], "verification": [], "risks": [], "next_steps": []}',
                    "if out_file: out_file.write_text(json.dumps(payload), encoding='utf-8')",
                    'print(json.dumps({"type": "thread.started", "thread_id": "0199-blocked-1"}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": json.dumps(payload)}}), flush=True)',
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )
        if os.name == "nt":
            blocked_bin = self.root / "fake_blocked.cmd"
            blocked_bin.write_text(f'@echo off\r\n"{sys.executable}" "{blocked_py}" %*\r\n', encoding="utf-8")
        else:
            blocked_bin = self.root / "fake_blocked.sh"
            blocked_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{blocked_py}" "$@"\n', encoding="utf-8")
            blocked_bin.chmod(0o755)
        os.environ["CODEX_BIN"] = str(blocked_bin)

        started = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 40,
                "method": "tools/call",
                "params": {"name": "start_codex_task", "arguments": {"prompt": "check", "cwd": str(self.workdir)}},
            }
        )["result"]["structuredContent"]
        waited = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 41,
                "method": "tools/call",
                "params": {"name": "wait_codex_task", "arguments": {"run_id": started["run_id"], "timeout": 10}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "blocked")
        self.assertFalse(waited["ok"])
        self.assertIn("sandbox policy rejected shell", waited["error"])

    def test_multiline_prompt_delivered_via_stdin(self) -> None:
        multiline_prompt = "Line 1 header\nLine 2 BODY_OK\nLine 3 TAIL_MARKER"
        started = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 50,
                "method": "tools/call",
                "params": {
                    "name": "start_codex_task",
                    "arguments": {"prompt": multiline_prompt, "cwd": str(self.workdir)},
                },
            }
        )["result"]["structuredContent"]
        waited = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 51,
                "method": "tools/call",
                "params": {"name": "wait_codex_task", "arguments": {"run_id": started["run_id"], "timeout": 10}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "done")
        self.assertIn("Line 2 BODY_OK", waited["result"]["summary"])

    def _call_tool_raw(self, req_id: int, name: str, arguments: dict[str, object]) -> dict[str, object]:
        return self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )

    def _assert_rejected(self, resp: dict[str, object]) -> str:
        if "error" in resp:
            err_obj = resp["error"]
            msg = str(err_obj.get("message") or "")
            self.assertTrue(len(msg) > 0)
            return msg
        result = resp.get("result") or {}
        sc = result.get("structuredContent") or {}
        is_err = bool(result.get("isError")) or sc.get("ok") is False
        self.assertTrue(is_err, f"Expected tool call to be rejected, got: {resp!r}")
        msg = str(sc.get("error") or sc.get("message") or "")
        if not msg and isinstance(result.get("content"), list) and result["content"]:
            msg = str(result["content"][0].get("text") or "")
        self.assertTrue(len(msg) > 0)
        return msg

    def test_toggle_codex_enabled_blocks_and_reenables_start_codex_task(self) -> None:
        disabled = self._call_tool_raw(60, "toggle_codex_enabled", {"enabled": False})["result"]["structuredContent"]
        self.assertIs(disabled["enabled"], False)

        blocked_resp = self._call_tool_raw(
            61,
            "start_codex_task",
            {"prompt": "Should fail while disabled", "cwd": str(self.workdir)},
        )
        err_msg = self._assert_rejected(blocked_resp)
        self.assertTrue(
            any(tok in err_msg.lower() for tok in ("disabled", "paused", "enabled", "暂停", "关闭")),
            f"Unexpected toggle block message: {err_msg!r}",
        )

        reenabled = self._call_tool_raw(62, "toggle_codex_enabled", {"enabled": True})["result"]["structuredContent"]
        self.assertIs(reenabled["enabled"], True)

        started = self._call_tool_raw(
            63,
            "start_codex_task",
            {"prompt": "Allowed after re-enable", "cwd": str(self.workdir)},
        )["result"]["structuredContent"]
        waited = self._call_tool_raw(
            64,
            "wait_codex_task",
            {"run_id": started["run_id"], "timeout": 10},
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "done")

    def test_close_codex_task_history_grouping_running_guard_and_reopen(self) -> None:
        finished_start = self._call_tool_raw(
            70,
            "start_codex_task",
            {
                "prompt": "Implement auth helper",
                "cwd": str(self.workdir),
                "title": "Auth refactor",
                "role": "coding",
                "conversation_id": "conv-123",
                "conversation_title": "Main Feature Thread",
            },
        )["result"]["structuredContent"]
        fast_id = finished_start["run_id"]
        waited = self._call_tool_raw(71, "wait_codex_task", {"run_id": fast_id, "timeout": 10})["result"]["structuredContent"]
        self.assertEqual(waited["status"], "done")

        slow_start = self._call_tool_raw(
            72,
            "start_codex_task",
            {"prompt": "SLEEP_LONG running guard", "cwd": str(self.workdir)},
        )["result"]["structuredContent"]
        slow_id = slow_start["run_id"]

        # Must refuse closing a still-running run
        refused_resp = self._call_tool_raw(73, "close_codex_task", {"run_id": slow_id})
        refused_msg = self._assert_rejected(refused_resp)
        self.assertTrue(
            any(tok in refused_msg.lower() for tok in ("running", "stop", "运行")),
            f"Unexpected running close refusal message: {refused_msg!r}",
        )
        self._call_tool_raw(74, "stop_codex_task", {"run_id": slow_id})

        # Closing finished run sets closed_by="agent" and removes it from default list_runs
        close_response = self._call_tool_raw(75, "close_codex_task", {"run_id": fast_id})
        self.assertIn("result", close_response, close_response)
        closed = close_response["result"]["structuredContent"]
        self.assertEqual(closed["closed_by"], "agent")
        self.assertIsNotNone(closed.get("closed_at"))

        active_runs = self._call_tool_raw(76, "list_runs", {})["result"]["structuredContent"]["runs"]
        self.assertNotIn(fast_id, [r["run_id"] for r in active_runs])

        all_runs = self._call_tool_raw(77, "list_runs", {"include_closed": True})["result"]["structuredContent"]["runs"]
        self.assertIn(fast_id, [r["run_id"] for r in all_runs])

        # Inspectable in get_history grouped by parent_session_id / parent_session_title
        hist = self._call_tool_raw(78, "get_history", {})["result"]["structuredContent"]
        groups = hist.get("groups") or []
        group = next((g for g in groups if g.get("parent_session_id") == "conv-123"), None)
        self.assertIsNotNone(group, f"Missing conv-123 group in history: {hist!r}")
        self.assertEqual(group["parent_session_title"], "Main Feature Thread")
        hist_run = next((r for r in group["runs"] if r["run_id"] == fast_id), None)
        self.assertIsNotNone(hist_run)
        self.assertEqual(hist_run["role"], "coding")
        self.assertEqual(hist_run["closed_by"], "agent")
        self.assertTrue(bool(hist_run.get("work_digest")))

        # reopen_run restores the run to active monitor
        reopened = self._call_tool_raw(79, "reopen_run", {"run_id": fast_id})["result"]["structuredContent"]
        self.assertIsNone(reopened.get("closed_at"))
        active_after = self._call_tool_raw(80, "list_runs", {})["result"]["structuredContent"]["runs"]
        self.assertIn(fast_id, [r["run_id"] for r in active_after])

    def test_concurrent_wait_does_not_block_ui_and_close_requests(self) -> None:
        fast_start = self._call_tool_raw(
            90,
            "start_codex_task",
            {"prompt": "Fast concurrent task", "cwd": str(self.workdir), "preset": "fast"},
        )["result"]["structuredContent"]
        fast_id = fast_start["run_id"]
        fast_done = self._call_tool_raw(
            91, "wait_codex_task", {"run_id": fast_id, "timeout": 10}
        )["result"]["structuredContent"]
        self.assertEqual(fast_done["status"], "done")

        slow_start = self._call_tool_raw(
            92,
            "start_codex_task",
            {"prompt": "SLEEP_LONG concurrent wait", "cwd": str(self.workdir), "mode": "read-only"},
        )["result"]["structuredContent"]
        slow_id = slow_start["run_id"]

        req_r_fd, req_w_fd = os.pipe()
        resp_r_fd, resp_w_fd = os.pipe()
        r_stream = os.fdopen(req_r_fd, "r", encoding="utf-8", buffering=1)
        req_writer = os.fdopen(req_w_fd, "w", encoding="utf-8", buffering=1)
        w_stream = os.fdopen(resp_w_fd, "w", encoding="utf-8", buffering=1)
        resp_reader = os.fdopen(resp_r_fd, "r", encoding="utf-8", buffering=1)

        resp_q: queue.Queue[tuple[float, dict[str, object]]] = queue.Queue()

        def read_responses() -> None:
            for raw in resp_reader:
                line = raw.strip()
                if not line:
                    continue
                resp_q.put((time.monotonic(), json.loads(line)))

        srv_thread = threading.Thread(
            target=mcp_server.serve_stdio,
            args=(self.server, r_stream, w_stream),
            daemon=True,
        )
        reader_thread = threading.Thread(target=read_responses, daemon=True)
        srv_thread.start()
        reader_thread.start()

        try:
            t0 = time.monotonic()
            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 100,
                    "method": "tools/call",
                    "params": {"name": "wait_codex_task", "arguments": {"run_id": slow_id, "timeout": 10}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 101,
                    "method": "tools/call",
                    "params": {"name": "list_runs", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 102,
                    "method": "tools/call",
                    "params": {"name": "get_run_events", "arguments": {"run_id": fast_id}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 103,
                    "method": "tools/call",
                    "params": {"name": "close_run", "arguments": {"run_id": fast_id}},
                },
            ]
            req_writer.write(json.dumps(requests[0]) + "\n")
            req_writer.flush()
            time.sleep(0.05)
            for req in requests[1:]:
                req_writer.write(json.dumps(req) + "\n")
            req_writer.flush()

            arrival_order: list[int] = []
            arrivals: dict[int, float] = {}
            responses: dict[int, dict[str, object]] = {}
            for _ in range(4):
                ts, msg = resp_q.get(timeout=10.0)
                rid = int(msg["id"])  # type: ignore[arg-type]
                arrival_order.append(rid)
                arrivals[rid] = ts - t0
                responses[rid] = msg

            for rid in (100, 101, 102, 103):
                self.assertIn("result", responses[rid], f"Unexpected response for {rid}: {responses[rid]!r}")

            self.assertEqual(responses[100]["result"]["structuredContent"]["status"], "done")
            self.assertIn(fast_id, responses[103]["result"]["structuredContent"]["closed_ids"])
            for interactive_id in (101, 102, 103):
                self.assertLess(arrivals[interactive_id], 1.5)
                self.assertLess(
                    arrival_order.index(interactive_id),
                    arrival_order.index(100),
                    f"Interactive request {interactive_id} waited for wait_codex_task: order={arrival_order}",
                )
        finally:
            try:
                self._call_tool_raw(104, "stop_codex_task", {"run_id": slow_id})
            except Exception:
                pass
            for stream in (req_writer, r_stream, w_stream, resp_reader):
                try:
                    stream.close()
                except Exception:
                    pass
            srv_thread.join(timeout=5.0)
            reader_thread.join(timeout=5.0)

    def test_running_state_persists_pid_and_survives_fresh_manager_read(self) -> None:
        started = self._call_tool_raw(
            110,
            "start_codex_task",
            {"prompt": "SLEEP_LONG pid persistence", "cwd": str(self.workdir), "mode": "read-only"},
        )["result"]["structuredContent"]
        run_id = started["run_id"]
        state_path = self.data_dir / "runs" / run_id / "state.json"

        try:
            state_disk: dict[str, object] = {}
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if state_path.is_file():
                    try:
                        loaded = json.loads(state_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and isinstance(loaded.get("pid"), int):
                            state_disk = loaded
                            break
                    except Exception:
                        pass
                time.sleep(0.05)

            self.assertIsInstance(state_disk.get("pid"), int)
            self.assertGreater(int(state_disk["pid"]), 0)  # type: ignore[arg-type]
            self.assertEqual(state_disk.get("owner_instance_id"), self.manager.owner_instance_id)
            if os.name == "nt" or sys.platform.startswith("linux"):
                self.assertIsInstance(state_disk.get("process_create_time"), int)
            for key in ("updated_at", "timeout_sec", "remaining_timeout_sec"):
                self.assertIn(key, state_disk, f"Missing {key!r} in state.json: {state_disk!r}")

            fresh_manager = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
            fresh_runs = fresh_manager.list_runs(limit=20)
            live_run = next((r for r in fresh_runs if r["run_id"] == run_id), None)
            self.assertIsNotNone(live_run)
            self.assertEqual(live_run["status"], "running" if state_disk.get("process_create_time") is not None else "error")
        finally:
            self._call_tool_raw(111, "stop_codex_task", {"run_id": run_id})

    def test_prompt_txt_full_retrieval_context_files_and_short_write_warning(self) -> None:
        spec_file = self.workdir / "spec.md"
        spec_file.write_text("# Contract Spec\nEndpoint: /api/v1/items\n", encoding="utf-8", newline="\n")

        long_prompt = "Implement full workflow context. " + ("DETAIL_" * 90) + " TAIL_END_MARKER"
        self.assertGreater(len(long_prompt), 500)

        started = self._call_tool_raw(
            120,
            "start_codex_task",
            {
                "prompt": long_prompt,
                "cwd": str(self.workdir),
                "mode": "write",
                "context_files": ["spec.md"],
                "acceptance_criteria": ["python -m unittest passes"],
                "non_goals": ["Do not touch frontend"],
            },
        )["result"]["structuredContent"]
        run_id = started["run_id"]
        waited = self._call_tool_raw(
            121, "wait_codex_task", {"run_id": run_id, "timeout": 10}
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "done")

        prompt_txt = self.data_dir / "runs" / run_id / "prompt.txt"
        self.assertTrue(prompt_txt.is_file())
        prompt_text = prompt_txt.read_text(encoding="utf-8")
        self.assertIn("TAIL_END_MARKER", prompt_text)
        self.assertIn("spec.md", prompt_text)
        self.assertIn("python -m unittest passes", prompt_text)
        self.assertIn("Do not touch frontend", prompt_text)

        listed = self._call_tool_raw(122, "list_runs", {})["result"]["structuredContent"]["runs"]
        run_item = next(r for r in listed if r["run_id"] == run_id)
        self.assertNotIn("prompt", run_item)
        self.assertLessEqual(len(run_item["prompt_preview"]), 180)
        self.assertNotIn("TAIL_END_MARKER", run_item["prompt_preview"])

        events_res = self._call_tool_raw(
            123, "get_run_events", {"run_id": run_id}
        )["result"]["structuredContent"]
        self.assertIn("[READ-FIRST CONTEXT FILES]", events_res["prompt"])
        self.assertIn("TAIL_END_MARKER", events_res["prompt"])

        short_start = self._call_tool_raw(
            124,
            "start_codex_task",
            {"prompt": "fix bug", "cwd": str(self.workdir), "mode": "write"},
        )["result"]["structuredContent"]
        self.assertTrue(
            len(short_start.get("warnings") or []) >= 1,
            f"Expected warning for short write prompt without context_files, got: {short_start!r}",
        )
        self._call_tool_raw(125, "wait_codex_task", {"run_id": short_start["run_id"], "timeout": 10})

    def test_partial_handoff_status_and_toggle_exclude_orchestrator(self) -> None:
        partial_py = self.root / "fake_partial.py"
        partial_py.write_text(
            "\n".join(
                [
                    "import json, sys",
                    "from pathlib import Path",
                    "args = sys.argv[1:]",
                    "if args == ['--version']: print('codex-cli 0.172.0'); sys.exit(0)",
                    "if '--help' in args and 'exec' in args: print('Usage: codex exec\\n  --ignore-user-config\\n  --sandbox\\n  --output-schema\\n  --json\\n  --ephemeral\\n  --thread-source\\n'); sys.exit(0)",
                    "out_file = next((Path(args[i+1]) for i, a in enumerate(args) if a == '-o' and i + 1 < len(args)), None)",
                    'payload = {"status": "partial", "summary": "only edited 1 of 2 files", "changed_files": ["a.py"], "verification": [], "risks": ["b.py pending"], "next_steps": ["finish b.py"]}',
                    "if out_file: out_file.write_text(json.dumps(payload), encoding='utf-8')",
                    'print(json.dumps({"type": "thread.started", "thread_id": "0199-partial-1"}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": json.dumps(payload)}}), flush=True)',
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )
        if os.name == "nt":
            partial_bin = self.root / "fake_partial.cmd"
            partial_bin.write_text(f'@echo off\r\n"{sys.executable}" "{partial_py}" %*\r\n', encoding="utf-8")
        else:
            partial_bin = self.root / "fake_partial.sh"
            partial_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{partial_py}" "$@"\n', encoding="utf-8")
            partial_bin.chmod(0o755)
        os.environ["CODEX_BIN"] = str(partial_bin)

        started = self._call_tool_raw(
            130,
            "start_codex_task",
            {"prompt": "partial check", "cwd": str(self.workdir)},
        )["result"]["structuredContent"]
        waited = self._call_tool_raw(
            131, "wait_codex_task", {"run_id": started["run_id"], "timeout": 10}
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "partial")
        self.assertFalse(waited["ok"])
        self.assertEqual(waited["recent_errors"], [])
        self.assertNotIn("error", [e["kind"] for e in self.manager.get_run_events(started["run_id"])["events"]])
        history = self.manager.get_history(filter_mode="issue")
        self.assertIn(started["run_id"], [r["run_id"] for g in history["groups"] for r in g["runs"]])
        self.assertEqual(history["groups"][0]["issue_count"], 1)
        for index, panel_meta in enumerate(
            (None, {"run_id": "cli-partial-1", "cwd": str(self.workdir), "prompt": "partial"})
        ):
            with self.subTest(panel_meta=panel_meta):
                output = self.root / f"cli-output-{index}.json"
                result = codex_run.run_codex(
                    [sys.executable, str(partial_py), "-o", str(output)], self.root / f"cli-{index}.log", output,
                    0, quiet=True, panel_meta=panel_meta, data_dir=self.data_dir,
                )
                self.assertEqual(result["status"], "partial")
                self.assertFalse(result["ok"])

        self._call_tool_raw(
            132,
            "save_workbench_config",
            {
                "exclude_orchestrator_models": True,
                "defaults": {"model": "demo/custom-keep", "effort": "high"},
                "mapping": {"retention_hours": 48, "max_concurrent_runs": 3},
            },
        )
        toggled = self._call_tool_raw(
            133, "toggle_exclude_orchestrator", {"enabled": False}
        )["result"]["structuredContent"]
        self.assertIs(toggled["exclude_orchestrator_models"], False)

        wb_after = self._call_tool_raw(134, "get_workbench_config", {})["result"]["structuredContent"]
        cfg = wb_after["workbench_config"]
        self.assertIs(cfg["exclude_orchestrator_models"], False)
        self.assertEqual(cfg["defaults"]["model"], "demo/custom-keep")
        self.assertEqual(cfg["defaults"]["effort"], "high")
        self.assertEqual(cfg["mapping"]["retention_hours"], 48)
        self.assertEqual(cfg["mapping"]["max_concurrent_runs"], 3)

        toggled_int = self._call_tool_raw(
            135, "toggle_intercept_native_subagents", {"enabled": False}
        )["result"]["structuredContent"]
        self.assertIs(toggled_int["intercept_native_subagents"], False)

        saved_pass = self._call_tool_raw(
            136,
            "save_workbench_config",
            {"mapping": {"native_passthrough_subagents": ["browser", "custom-native"]}},
        )["result"]["structuredContent"]
        self.assertEqual(
            saved_pass["workbench_config"]["mapping"]["native_passthrough_subagents"],
            ["browser", "custom-native"],
        )
        self.assertIs(saved_pass["workbench_config"]["intercept_native_subagents"], False)

    def test_stdio_get_workbench_config_and_doctor_no_deadlock(self) -> None:
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.codex_home)
        env["CODEX_BIN"] = str(self.fake_bin)
        proc = subprocess.Popen(
            [
                sys.executable,
                str(SERVER_DIR / "mcp_server.py"),
                "--data-dir",
                str(self.data_dir),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def rpc(payload: dict[str, object], timeout_sec: float = 5.0) -> dict[str, object]:
            proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            proc.stdin.flush()
            box: list[bytes] = []
            reader = threading.Thread(
                target=lambda: box.append(proc.stdout.readline()),
                daemon=True,
            )
            reader.start()
            reader.join(timeout_sec)
            self.assertFalse(reader.is_alive(), f"Timed out waiting for stdio reply to {payload.get('method')}")
            self.assertTrue(box and box[0], "Empty stdio response line")
            return json.loads(box[0].decode("utf-8"))

        try:
            init_res = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            )
            self.assertIn("result", init_res)

            wb_res = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_workbench_config", "arguments": {"include_hidden": False}},
                }
            )
            wb_sc = wb_res["result"]["structuredContent"]
            self.assertIn("models", wb_sc)
            self.assertIn("workbench_config", wb_sc)
            self.assertIn("checks", wb_sc["doctor"])

            doc_res = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "run_doctor", "arguments": {}},
                }
            )
            doc_sc = doc_res["result"]["structuredContent"]
            self.assertIn("checks", doc_sc)
            self.assertTrue(doc_sc["checks"]["python"]["ok"])
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.terminate()
            proc.wait(timeout=5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def test_list_codex_models_concise_brief_and_start_status_briefs(self) -> None:
        resp = self._call_tool_raw(140, "list_codex_models", {})["result"]
        brief_text = resp["content"][0]["text"]
        sc = resp["structuredContent"]
        self.assertTrue(brief_text.startswith("# Agy Codex Dispatch Brief"))
        self.assertIn("demo/model-a", brief_text)
        self.assertIn("Presets", brief_text)
        self.assertIn("Available Models", brief_text)
        self.assertNotIn("\u00b7", brief_text)
        self.assertLess(len(brief_text), 3500)
        self.assertIn("active_runs", sc)
        self.assertEqual(sc.get("recommended_wait_timeout_sec"), 120)

        start_resp = self._call_tool_raw(
            141,
            "start_codex_task",
            {"prompt": "Brief check task", "cwd": str(self.workdir), "preset": "fast"},
        )["result"]
        start_text = start_resp["content"][0]["text"]
        self.assertTrue(start_text.startswith("Started Codex task:"))
        self.assertFalse(start_text.lstrip().startswith("{"))
        rid = start_resp["structuredContent"]["run_id"]

        status_resp = self._call_tool_raw(
            142, "get_codex_task_status", {"run_id": rid}
        )["result"]
        self.assertTrue(status_resp["content"][0]["text"].startswith("Codex Status"))

        wait_resp = self._call_tool_raw(
            143, "wait_codex_task", {"run_id": rid, "timeout": 10}
        )["result"]
        self.assertTrue(wait_resp["content"][0]["text"].startswith("Codex Wait Result"))

        close_resp = self._call_tool_raw(144, "close_codex_task", {"run_id": rid})["result"]
        self.assertTrue(close_resp["content"][0]["text"].startswith("Closed Codex task(s):"))

    def test_wait_codex_task_clamps_timeout_to_120(self) -> None:
        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 150, "method": "tools/list"})
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
        self.assertEqual(tools["start_codex_task"]["inputSchema"]["properties"]["timeout"]["default"], 0)
        wait_timeout_schema = tools["wait_codex_task"]["inputSchema"]["properties"]["timeout"]
        self.assertEqual(wait_timeout_schema["default"], 120)
        self.assertEqual(wait_timeout_schema["maximum"], 120)

        recorded_timeouts: list[int] = []
        orig_wait = self.manager.wait_runs

        def fake_wait_runs(run_ids, *, wait_mode="all", timeout=120):
            recorded_timeouts.append(timeout)
            return {
                "run_id": run_ids[0],
                "status": "running",
                "title": "probe",
                "wait_timed_out": True,
                "still_running_ids": list(run_ids),
            }

        self.manager.wait_runs = fake_wait_runs  # type: ignore[method-assign]
        try:
            clamped_res = self._call_tool_raw(
                151, "wait_codex_task", {"run_id": "fake-run", "timeout": 300}
            )["result"]["structuredContent"]
            default_res = self._call_tool_raw(
                152, "wait_codex_task", {"run_id": "fake-run"}
            )["result"]["structuredContent"]
        finally:
            self.manager.wait_runs = orig_wait  # type: ignore[method-assign]

        self.assertEqual(recorded_timeouts, [120, 120])
        self.assertEqual(clamped_res.get("wait_timeout_clamped_sec"), 120)
        self.assertIsNone(default_res.get("wait_timeout_clamped_sec"))

    def test_invalid_run_ids_rejected_by_every_entry_point(self) -> None:
        for rid in ("../evil", str(self.root.resolve()), "bad/id", "bad\\id", "a..b"):
            for operation in (
                lambda: self.manager.get_run_events(rid),
                lambda: self.manager.get_status([rid]),
                lambda: self.manager.wait_runs([rid]),
                lambda: self.manager.cancel_run(rid),
                lambda: self.manager.close_runs([rid], closed_by="test"),
                lambda: self.manager.reopen_run(rid),
                lambda: self.manager.send_followup(rid, "test"),
            ):
                with self.subTest(rid=rid), self.assertRaisesRegex(ValueError, "Invalid run_id"):
                    operation()

    def test_worker_timeout_defaults_to_unlimited_and_explicit_zero_overrides(self) -> None:
        params = {"prompt": "run without an explicit limit", "cwd": str(self.workdir)}
        with mock.patch.object(mcp_server.threading, "Timer") as timer:
            state = self.manager.start_run(params)
            self.assertEqual(state.timeout_sec, 0)
            self.assertEqual(self.manager.wait_runs([state.run_id], timeout=5)["status"], "done")
            mcp_server.codex_catalog.save_workbench_config({"mapping": {"worker_timeout_sec": 1}}, self.data_dir)
            unlimited = self.manager.start_run({**params, "timeout": 0})
            self.assertEqual(unlimited.timeout_sec, 0)
            self.assertEqual(self.manager.wait_runs([unlimited.run_id], timeout=5)["status"], "done")
            timer.assert_not_called()
        with self.assertRaisesRegex(ValueError, "non-negative"):
            self.manager.start_run({**params, "timeout": -1})
        state = self.manager.start_run({**params, "prompt": "SLEEP_LONG"})
        self.assertEqual(state.timeout_sec, 1)
        self.assertEqual(self.manager.wait_runs([state.run_id], timeout=5)["exit_code"], 124)

    def _test_state(self, run_id: str = "test-run", **kwargs) -> mcp_server.RunState:
        return mcp_server.RunState(run_id, str(self.workdir), "read-only", "isolated",
                                   None, None, None, None, "test", **kwargs)

    def test_broker_merge_preserves_explicit_context_window_and_refreshes_health(self) -> None:
        now = time.time()
        data = {
            "run_id": "broker-window",
            "backend": "broker",
            "status": "running",
            "last_activity_at": now - 400.0,
            "context_window": 1_000_000,
            "last_turn_usage": {"input_tokens": 500_000, "total_tokens": 500_000},
            "completed_commands": 1,
        }
        recent = now - 5.0
        merged = self.manager._broker_merge(data, view={
            "status": "running", "last_activity_at": recent, "completed_commands": 4,
            "in_flight_command": "pytest", "telemetry": {
                "thread/tokenUsage/updated": {"tokenUsage": {
                    "modelContextWindow": 258400,
                    "last": {"inputTokens": 500000, "totalTokens": 500000},
                }}
            },
            "recovery": {}, "pending_questions": [], "control_seq": 2,
        })
        self.assertEqual(merged["context_window"], 1_000_000)
        self.assertEqual(merged["context_usage_pct"], 50.0)
        self.assertEqual(merged["last_activity_at"], recent)
        self.assertEqual(merged["completed_commands"], 4)
        self.assertEqual(merged["in_flight_command"], "pytest")
        self.assertEqual(merged["health"], "healthy")

    def test_control_events_are_sanitized_and_filtered_per_turn(self) -> None:
        group_id = "control-group"
        control_dir = self.data_dir / "broker-control"
        control_dir.mkdir(parents=True, exist_ok=True)
        (control_dir / f"{group_id}.json").write_text(json.dumps({
            "control_seq": 4,
            "events": [
                {"seq": 1, "kind": "steer", "actor": "agent", "disposition": "accepted",
                 "reason_code": None, "run_id": "turn-one", "turn_id": "t1", "ts": 2.0,
                 "prompt_preview": "hello\nreply_token=secret"},
                {"seq": 2, "kind": "steer", "actor": "agent", "disposition": "accepted",
                 "reason_code": None, "run_id": "turn-two"},
                {"seq": 3, "kind": "interrupt", "actor": "user", "disposition": "rejected",
                 "reason_code": "timeout"},
            ],
        }), encoding="utf-8")
        events, steer_count, seq = self.manager._control_events_for_run("turn-one", group_id, turn_index=1)
        self.assertEqual((steer_count, seq), (1, 4))
        self.assertEqual(events[0]["run_id"], "turn-one")
        self.assertNotIn("reply_token", json.dumps(events))
        turn_two, count_two, _ = self.manager._control_events_for_run("turn-two", group_id, turn_index=2)
        self.assertEqual(count_two, 1)
        self.assertEqual([event.get("run_id") for event in turn_two], ["turn-two"])

    def test_task_prompt_and_context_labels_are_safe(self) -> None:
        raw = "[READ-FIRST CONTEXT FILES]\nsecret excerpt\n\n[TASK]\nImplement the change"
        self.assertEqual(mcp_server._split_task_prompt(raw), "Implement the change")
        labels = mcp_server._normalize_context_file_labels([
            {"label": "README.md", "source": "C:\\private\\README.md"},
            "artifact:review/diff.patch",
            "artifact:C:\\Users\\Alice\\secret.txt",
            "artifact:/etc/passwd",
            "artifact:../escape",
            "C:\\private\\credentials.txt",
        ])
        self.assertEqual(labels, ["README.md", "artifact:review/diff.patch", "credentials.txt"])
        self.assertNotIn("private", json.dumps(labels))
        self.assertNotIn("Alice", json.dumps(labels))
        self.assertNotIn("passwd", json.dumps(labels))
        secret_state = self._test_state(
            "secret-title-run",
            prompt_preview="check api_key=sk-secret-title-99999999 reply_token=tok-secret-8888",
        )
        secret_state.prompt = "check api_key=sk-secret-title-99999999 reply_token=tok-secret-8888"
        summary = secret_state.to_summary_dict()
        dumped = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("sk-secret-title-99999999", dumped)
        self.assertNotIn("tok-secret-8888", dumped)

    def test_live_health_detects_loop_deduplicates_commands_and_reports_stall(self) -> None:
        state = self._test_state()
        for n in range(4):
            item = {"id": str(n), "type": "command_execution", "command": "pytest",
                    "exit_code": 1, "aggregated_output": "test failed", "status": "failed"}
            self.manager._handle_json_event(state, {"type": "item.started", "item": item})
            self.assertEqual(state.to_summary_dict()["in_flight_command"], "pytest")
            for _ in range(2):
                self.manager._handle_json_event(state, {"type": "item.completed", "item": item})
        summary = state.to_summary_dict()
        self.assertEqual(summary["health"], "loop_warning")
        self.assertIn("连续 4 次", summary["health_reason"])
        self.assertEqual(summary["completed_commands"], 4)
        self.assertIsNone(summary["in_flight_command"])
        self.assertEqual(len(summary["recent_errors"]), 1)
        brief = mcp_server.format_wait_or_status_brief(summary, is_wait=True)
        self.assertIn("health: loop_warning", brief)
        self.assertIn("recent_error:", brief)
        with mock.patch.object(mcp_server.time, "time", return_value=state.last_activity_at + 190):
            summary = state.to_summary_dict()
        self.assertEqual(summary["health"], "stalled")
        self.assertEqual(summary["idle_sec"], 190.0)
        self.assertIn("3m 10s", summary["health_reason"])

    def test_repeated_tool_calls_and_distinct_arguments(self) -> None:
        state = self._test_state()
        for n in range(6):
            args = dict((('b', 2), ('a', 1)) if n % 2 else (('a', 1), ('b', 2)))
            item = {"id": str(n), "type": "mcp_tool_call", "tool": "sample_tool", "arguments": args}
            for event_type in ("item.started", "item.completed"):
                self.manager._handle_json_event(state, {"type": event_type, "item": item})
        self.assertIn("连续 6 次", state.to_summary_dict()["health_reason"])
        item = {**item, "id": "different", "arguments": {"a": 2}}
        self.manager._handle_json_event(state, {"type": "item.started", "item": item})
        self.assertEqual(state.to_summary_dict()["health"], "healthy")

    def test_worker_stderr_root_cause_and_idle_watchdog(self) -> None:
        for code, idle, reason in (
            ("import sys; print('429 rate limit', file=sys.stderr); sys.exit(1)", 0, "429 rate limit"),
            ("import time; time.sleep(10)", 1, "连续无输出卡死超时 (1s)"),
        ):
            with self.subTest(idle=idle):
                state = self._test_state(f"worker-{idle}", idle_timeout_sec=idle)
                folder = self.manager._state_path(state.run_id).parent
                folder.mkdir()
                self.manager._execute_worker(state, [sys.executable, "-c", code], folder / "codex.log",
                                             folder / "output.json", 0)
                out = state.to_summary_dict()
                self.assertEqual(out["health"], "error")
                self.assertEqual(out["error"], reason)
                self.assertIsNone(out["idle_sec"])
                if not idle:
                    self.assertIn(reason, out["recent_errors"])

    def test_wait_snapshot_is_consistent_and_persisted_event_seq_is_monotonic(self) -> None:
        running = {"run_id": "sample", "status": "running"}
        done = {**running, "status": "done"}
        with mock.patch.object(self.manager, "_get_summary", side_effect=[running, done]) as getter:
            with mock.patch.object(mcp_server.time, "monotonic", side_effect=[0.0, 1.0]):
                result = self.manager.wait_runs(["sample"], timeout=1)
            self.assertEqual(getter.call_count, 1)
        self.assertEqual(result["status"], "running")
        self.assertTrue(result["wait_timed_out"])
        state_path = self.manager._state_path("sample")
        state_path.parent.mkdir()
        state_path.write_text(json.dumps({**done, "seq": 2}), encoding="utf-8")
        self.manager._events_path("sample").write_text('{"seq":9}\n{"seq":7}\n', encoding="utf-8")
        self.assertEqual(self.manager.get_run_events("sample")["latest_seq"], 9)

    def test_worker_timeout_reports_completed_commands_without_preamble_result(self) -> None:
        timeout_py = self.root / "fake_timeout_cmds.py"
        timeout_py.write_text(
            "\n".join(
                [
                    "import json, sys, time",
                    "if sys.argv[1:] == ['--version']: print('codex-cli 0.172.0'); sys.exit(0)",
                    "if '--help' in sys.argv[1:] and 'exec' in sys.argv[1:]: print('Usage: codex exec\\n  --ignore-user-config\\n  --sandbox\\n  --output-schema\\n  --json\\n  --ephemeral\\n  --thread-source\\n'); sys.exit(0)",
                    'print(json.dumps({"type": "thread.started", "thread_id": "0199-timeout-1"}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "m0", "type": "agent_message", "text": "Opening preamble before scanning..."}}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "echo scan1", "status": "completed", "exit_code": 0, "aggregated_output": "ok1"}}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "c2", "type": "command_execution", "command": "echo scan2", "status": "completed", "exit_code": 0, "aggregated_output": "ok2"}}), flush=True)',
                    "time.sleep(5)",
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )
        if os.name == "nt":
            timeout_bin = self.root / "fake_timeout.cmd"
            timeout_bin.write_text(f'@echo off\r\n"{sys.executable}" "{timeout_py}" %*\r\n', encoding="utf-8")
        else:
            timeout_bin = self.root / "fake_timeout.sh"
            timeout_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{timeout_py}" "$@"\n', encoding="utf-8")
            timeout_bin.chmod(0o755)
        os.environ["CODEX_BIN"] = str(timeout_bin)

        started = self._call_tool_raw(
            160,
            "start_codex_task",
            {"prompt": "scan workspace", "cwd": str(self.workdir), "mode": "read-only", "timeout": 1},
        )["result"]["structuredContent"]
        waited = self._call_tool_raw(
            161,
            "wait_codex_task",
            {"run_id": started["run_id"], "timeout": 10},
        )["result"]["structuredContent"]

        self.assertEqual(waited["status"], "error")
        self.assertFalse(waited["ok"])
        self.assertIsNone(waited["result"])
        self.assertEqual(waited.get("completed_commands"), 2)
        self.assertIn("2 条命令", waited.get("error") or "")
        self.assertIn("codex.log", waited.get("error") or "")
        self.assertIn("2 条命令", waited.get("work_digest") or "")

    def test_conversation_isolation_in_panel_list_close_and_user_task(self) -> None:
        conv_a = "conv-isolation-a"
        conv_b = "conv-isolation-b"
        run_a = self._call_tool_raw(
            170,
            "start_codex_task",
            {
                "prompt": "Task in conversation A",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_a,
                "conversation_title": "Conversation A",
            },
        )["result"]["structuredContent"]
        run_b = self._call_tool_raw(
            171,
            "start_codex_task",
            {
                "prompt": "Task in conversation B",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_b,
                "conversation_title": "Conversation B",
            },
        )["result"]["structuredContent"]
        self._call_tool_raw(
            172, "wait_codex_task", {"run_ids": [run_a["run_id"], run_b["run_id"]], "timeout": 10}
        )

        # Opening panel with run_id from conv A automatically isolates Active Monitor to conv A
        panel_a = self._call_tool_raw(
            173, "open_codex_panel", {"tab": "subagents", "run_id": run_a["run_id"]}
        )["result"]["structuredContent"]
        self.assertEqual(panel_a["scope_session_id"], conv_a)
        self.assertEqual(panel_a["scope_mode"], "session")
        self.assertEqual([r["run_id"] for r in panel_a["runs"]], [run_a["run_id"]])
        self.assertGreaterEqual(panel_a["other_sessions_runs"], 1)
        self.assertGreaterEqual(panel_a["total_unclosed_runs"], 2)

        # Opening panel with no run_id/conversation_id and no env var (global left sidebar) shows both
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            panel_all = self._call_tool_raw(
                174, "open_codex_panel", {"tab": "subagents"}
            )["result"]["structuredContent"]
        self.assertIsNone(panel_all["scope_session_id"])
        self.assertEqual(panel_all["scope_mode"], "all")
        all_ids = {r["run_id"] for r in panel_all["runs"]}
        self.assertTrue({run_a["run_id"], run_b["run_id"]}.issubset(all_ids))

        # Opening panel when ANTIGRAVITY_CONVERSATION_ID env var is set auto-scopes to that conversation
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": conv_b}):
            panel_env = self._call_tool_raw(
                180, "open_codex_panel", {"tab": "subagents"}
            )["result"]["structuredContent"]
        self.assertEqual(panel_env["scope_session_id"], conv_b)
        self.assertEqual(panel_env["scope_mode"], "session")
        self.assertEqual([r["run_id"] for r in panel_env["runs"]], [run_b["run_id"]])

        # Direct user chat launched from scoped conv A stays in conv A and never leaks to conv B
        user_a = self._call_tool_raw(
            175,
            "start_user_task",
            {
                "prompt": "Direct follow-up in conv A",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_a,
                "conversation_title": "Conversation A",
            },
        )["result"]["structuredContent"]
        self._call_tool_raw(176, "wait_codex_task", {"run_id": user_a["run_id"], "timeout": 10})
        self.assertEqual(user_a["parent_session_id"], conv_a)
        self.assertEqual(user_a["origin"], "user")
        list_b = self._call_tool_raw(
            177, "list_runs", {"parent_session_id": conv_b}
        )["result"]["structuredContent"]
        self.assertEqual([r["run_id"] for r in list_b["runs"]], [run_b["run_id"]])
        self.assertGreaterEqual(list_b["other_sessions_runs"], 2)

        # Batch archive scoped to conv A must NOT archive conv B's finished run
        closed_a = self._call_tool_raw(
            178, "close_run", {"close_all_finished": True, "parent_session_id": conv_a}
        )["result"]["structuredContent"]
        self.assertIn(run_a["run_id"], closed_a["closed_ids"])
        self.assertIn(user_a["run_id"], closed_a["closed_ids"])
        self.assertNotIn(run_b["run_id"], closed_a["closed_ids"])
        self.assertEqual(closed_a["runs"], [])
        self.assertGreaterEqual(closed_a["other_sessions_runs"], 1)

        # Verify conv B's run is still open and unarchived
        list_b_after = self._call_tool_raw(
            179, "list_runs", {"parent_session_id": conv_b}
        )["result"]["structuredContent"]
        self.assertEqual([r["run_id"] for r in list_b_after["runs"]], [run_b["run_id"]])

        # Verify infer_default_cwd prefers worktree.base_repo over plugin_data/worktrees/*
        fake_wt_dir = self.data_dir / "worktrees" / "ephemeral-wt"
        fake_wt_dir.mkdir(parents=True, exist_ok=True)
        wt_run_dir = self.data_dir / "runs" / "20990101-000000-wt0001"
        wt_run_dir.mkdir(parents=True, exist_ok=True)
        (wt_run_dir / "state.json").write_text(
            json.dumps({
                "run_id": "20990101-000000-wt0001",
                "status": "done",
                "started_at": time.time() + 1000,
                "cwd": str(fake_wt_dir),
                "parent_session_id": "conv-wt",
                "worktree": {"path": str(fake_wt_dir), "base_repo": str(self.workdir)},
            }),
            encoding="utf-8",
        )
        inferred = self.manager.infer_default_cwd(parent_session_id="conv-wt")
        self.assertEqual(Path(inferred).resolve(), self.workdir.resolve())

    def _runtime_tool(self, name, **arguments):
        response = self._call_tool_raw(251, name, arguments)
        self.assertIn("result", response, response)
        return response["result"]["structuredContent"]

    def _completed_runtime_run(self, **kwargs):
        params = {"prompt": "Full original contract for the runtime tests", "cwd": str(self.workdir), **kwargs}
        run = self._runtime_tool("start_codex_task", **params)
        self.assertEqual(self.manager.wait_runs([run["run_id"]], timeout=10)["status"], "done")
        return self.manager._get_summary(run["run_id"])

    def test_pin_preserves_group_until_unpinned_and_history_excludes_destroyed_runs(self) -> None:
        first = self._completed_runtime_run(persist=True)
        rid = first["run_id"]
        self.assertEqual(first["codex_home_mode"], "private")
        pinned = self._runtime_tool("pin_run", run_id=rid)
        self.assertTrue(pinned["pinned"])
        self.assertFalse(pinned["group"]["closed"])
        reply = self._runtime_tool("send_followup", run_id=rid, prompt="Continue the work")
        reply_id = reply["run_id"]
        self.manager.wait_runs([reply_id], timeout=10)
        self.assertTrue(reply["pinned"])
        self.assertEqual(reply["pinned_at"], pinned["pinned_at"])
        self._runtime_tool("close_run", run_id=reply_id)
        temporary = self._completed_runtime_run(persist=False)
        tmp_id = temporary["run_id"]
        stats_before = self._runtime_tool("get_stats", time_range="all")["overview"]
        self.assertEqual(stats_before["plugin_run_count"], 3)
        self.assertEqual(stats_before["total_tokens"], 4050)
        catalog = mcp_server.codex_catalog
        private_rollout = catalog.get_private_codex_home(self.data_dir) / "sessions" / f'rollout-{first["session_id"]}.jsonl'
        personal_rollout = self.codex_home / "sessions" / private_rollout.name
        for path in (private_rollout, personal_rollout):
            path.parent.mkdir(exist_ok=True)
            path.touch()
        fresh = mcp_server.RunManager(self.data_dir, self.codex_home)
        self.addCleanup(fresh.shutdown)
        future = time.time() + 25 * 3600
        with mock.patch.object(time, "time", return_value=future):
            fresh._maybe_prune_expired(force=True)
            self.assertEqual(set(fresh._read_groups()), {rid})
            history = fresh.get_history()
            self.assertEqual((history["pinned_count"], history["temporary_count"]), (2, 0))
            self.assertEqual(history["sessions"][0]["pinned_count"], 2)
            self.assertEqual({run["run_id"] for run in history["runs"]}, {rid, reply_id})
            self.assertEqual(fresh.get_history(filter_mode="pinned")["total_runs"], 2)
            self.assertEqual(fresh.get_history(filter_mode="closed")["total_runs"], 2)
            for mode in ("temporary", "active", "issue"):
                self.assertEqual(fresh.get_history(filter_mode=mode)["total_runs"], 0)
            self.assertTrue(private_rollout.is_file())
            self.assertFalse((fresh.runs_dir / tmp_id).exists())
            self.assertIsNone(history["groups"][0]["expires_at"])
            unpinned = fresh.pin_run(reply_id, False)
            self.assertIsNone(unpinned["pinned_at"])
            self.assertEqual(unpinned["group"]["ttl_remaining_sec"], 0)
            fresh._maybe_prune_expired(force=True)
            self.assertEqual(fresh._read_groups(), {})
            self.assertEqual(fresh.get_history()["runs"], [])
            self.assertEqual(self.manager.get_history()["runs"], [])  # Stale in-memory states are not history.
            self.assertFalse(private_rollout.exists())
            self.assertTrue(personal_rollout.is_file())
        stats_after = self._runtime_tool("get_stats", time_range="all")["overview"]
        for key in ("plugin_run_count", "total_tokens"):
            self.assertEqual(stats_after[key], stats_before[key])
        self.assertEqual(set(fresh.runs_dir.iterdir()), set())

    def test_running_or_recent_turn_protects_group_and_destroy_refreshes(self) -> None:
        first = self._completed_runtime_run(persist=True)
        rid = first["run_id"]
        fresh = mcp_server.RunManager(self.data_dir, self.codex_home)
        self.addCleanup(fresh.shutdown)
        snap = fresh._state_path(rid)
        old = json.loads(snap.read_text(encoding="utf-8"))
        old.update(started_at=time.time() - 90000, finished_at=time.time() - 90000)
        codex_run.write_run_snapshot(snap, old)
        reply = self._runtime_tool("send_followup", run_id=rid, prompt="SLEEP_LONG live turn")
        reply_id = reply["run_id"]
        fresh._maybe_prune_expired(force=True)
        self.assertTrue(snap.is_file())
        with self.assertRaisesRegex(ValueError, "Cannot destroy a running task; stop it first"):
            fresh.destroy_run(rid)
        self.assertTrue(fresh.pin_run(reply_id)["group"]["pinned"])
        self.manager.wait_runs([reply_id], timeout=10)
        self.assertTrue(json.loads(fresh._state_path(reply_id).read_text(encoding="utf-8"))["pinned"])
        fresh.pin_run(rid, False)
        fresh._maybe_prune_expired(force=True)
        self.assertTrue(snap.is_file())  # The latest turn, not the first, controls expiry.
        active = self._runtime_tool("destroy_run", run_id=rid)
        self.assertEqual(active["destroyed_ids"], [rid, reply_id])
        self.assertEqual(active["runs"], [])
        self.assertEqual(active["total_unclosed_runs"], 0)
        self.assertEqual(fresh._read_groups(), {})
        self.assertTrue((self.data_dir / "stats-ledger.jsonl").is_file())

    def test_destroy_never_cleans_session_for_shared_or_temporary_run(self) -> None:
        catalog = mcp_server.codex_catalog
        private = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        private.mkdir()
        sid = "12345678-abcd-1234-beef-123456789012"
        rollout = private / f"rollout-{sid}.jsonl"
        rollout.touch()
        for mode in ("shared", "temporary", "private"):
            path = self.manager._state_path(mode)
            path.parent.mkdir()
            data = {"status": "done", "codex_home_mode": mode, "session_id": sid, "started_at": time.time()}
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(self.manager.destroy_run(mode)["deleted_private_sessions"], int(mode == "private"))
            self.assertEqual(rollout.exists(), mode != "private")
            self.assertFalse(path.parent.exists())
        for bad_id in (None, "../run", 123):
            with self.assertRaises(ValueError):
                self.manager.destroy_run(bad_id)
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.manager.pin_run("not-a-run", "false")

    def _write_lifecycle_state(self, rid, **fields):
        path = self.manager._state_path(rid)
        mcp_server.codex_catalog.atomic_write_text(path, json.dumps({
            "run_id": rid, "status": "done", "started_at": time.time(), **fields,
        }))
        return path

    def test_prune_rolled_back_followup_preserves_original_session_without_ledger_entry(self) -> None:
        catalog = mcp_server.codex_catalog
        sessions = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        sessions.mkdir()
        sid = "12345678-abcd-1234-beef-123456789012"
        rollout = sessions / f"rollout-{sid}.jsonl"
        rollout.write_text("original", encoding="utf-8")
        now = time.time()
        original = self._write_lifecycle_state("pinned-root", pinned=True, codex_home_mode="private", session_id=sid)
        rolled_back = self._write_lifecycle_state("rolled-back", status="error", started_at=now - 100000,
                                                  session_id=sid, codex_home_mode="private", launch_rolled_back=True)
        self.manager._write_groups({"pinned-root": {"turns": ["pinned-root"], "head_run_id": "pinned-root",
                                                    "session_id": sid, "codex_home_mode": "private", "pinned": True}})
        with mock.patch.object(mcp_server.codex_telemetry, "delete_private_codex_sessions",
                               wraps=mcp_server.codex_telemetry.delete_private_codex_sessions) as delete:
            self.manager._maybe_prune_expired(force=True)
            delete.assert_not_called()
        self.assertFalse(rolled_back.parent.exists())
        self.assertFalse((self.data_dir / mcp_server.codex_telemetry.LEDGER_FILENAME).exists())
        self.assertTrue(original.is_file())
        self.assertEqual(rollout.read_text(encoding="utf-8"), "original")

    def test_private_cleanup_subtracts_surviving_disk_and_group_references(self) -> None:
        catalog = mcp_server.codex_catalog
        sessions = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        sessions.mkdir()
        now = time.time()
        for source, method in (("group", "prune"), ("disk", "destroy")):
            with self.subTest(source=source, method=method):
                sid = "12345678-abcd-1234-beef-123456789012"
                rollout = sessions / f"rollout-{sid}.jsonl"
                rollout.touch()
                survivor = self._write_lifecycle_state("survivor", session_id=sid.upper() if source == "disk" else None)
                if source == "group":
                    self.manager._write_groups({"surviving-group": {"turns": ["survivor"], "head_run_id": "survivor",
                                                                      "session_id": sid.upper()}})
                candidate = self._write_lifecycle_state(f"candidate-{method}", started_at=now - 100000,
                                                        codex_home_mode="private", session_id=sid)
                if method == "prune":
                    self.manager._maybe_prune_expired(force=True)
                else:
                    self.assertEqual(self.manager.destroy_run(candidate.parent.name)["deleted_private_sessions"], 0)
                self.assertFalse(candidate.parent.exists())
                self.assertTrue(rollout.is_file())
                self.manager._write_groups({})
                # A rollback's inherited session ID does not count as a surviving reference.
                survivor.write_text(json.dumps({"status": "error", "launch_rolled_back": True, "session_id": sid}),
                                    encoding="utf-8")
                self._write_lifecycle_state("last-owner", codex_home_mode="private", session_id=sid)
                self.assertEqual(self.manager.destroy_run("last-owner")["deleted_private_sessions"], 1)
                self.assertFalse(rollout.exists())

    def test_reconcile_exited_and_reused_pid_before_destroy_and_prune(self) -> None:
        worker = subprocess.Popen([sys.executable, "-c", "pass"])
        worker.wait(timeout=5)
        stale = self._write_lifecycle_state("exited-worker", status="running", pid=worker.pid,
                                            owner_instance_id="old-manager")
        self.assertEqual(self.manager.destroy_run("exited-worker")["destroyed_ids"], ["exited-worker"])
        self.assertFalse(stale.parent.exists())
        now = time.time()
        stale = self._write_lifecycle_state("reused-worker", status="running", pid=os.getpid(),
                                            process_create_time=1, started_at=now - 100000)
        self.manager._write_groups({"orphan-group": {"turns": ["reused-worker"], "head_run_id": "reused-worker"}})
        original_prune = mcp_server.codex_telemetry.prune_expired_runs

        def prune_after_check(*args, **kwargs):
            persisted = json.loads(stale.read_bytes())
            self.assertEqual(persisted["status"], "error")
            self.assertEqual(persisted["error"], "Process exited unexpectedly.")
            self.assertIsInstance(persisted["finished_at"], float)
            return original_prune(*args, **kwargs)

        with (mock.patch.object(codex_run, "get_process_create_time", return_value=2),
              mock.patch.object(mcp_server.codex_telemetry, "prune_expired_runs", side_effect=prune_after_check) as prune):
            self.manager._maybe_prune_expired(force=True)
            prune.assert_called_once()
        self.assertFalse(stale.parent.exists())
        ledger = mcp_server.codex_telemetry.read_ledger_records(self.data_dir)
        self.assertEqual({r["run_id"]: r["status"] for r in ledger}, {"exited-worker": "error", "reused-worker": "error"})

    def test_lifecycle_protects_live_and_unverifiable_running_states(self) -> None:
        for label, fields in (("live", {"pid": os.getpid(), "process_create_time": 2}),
                              ("unverified", {"pid": os.getpid()}), ("no-pid", {}),
                              ("probe-denied", {"pid": 4242, "process_create_time": 2})):
            with self.subTest(label=label):
                path = self._write_lifecycle_state(label, status="running", started_at=time.time() - 100000, **fields)
                with (mock.patch.object(codex_run, "get_process_create_time", return_value=2),
                      mock.patch.object(codex_run, "is_pid_alive", side_effect=lambda pid: pid == os.getpid()),
                      mock.patch.object(codex_run, "_open_windows_process", return_value=(mock.Mock(GetLastError=lambda: 5), None)),
                      mock.patch.object(os, "kill", side_effect=PermissionError)):
                    self.assertEqual(self.manager._get_summary(label)["status"], "running")
                    with self.assertRaisesRegex(ValueError, "Cannot destroy a running task"):
                        self.manager.destroy_run(label)
                    self.manager._maybe_prune_expired(force=True)
                self.assertEqual(json.loads(path.read_bytes())["status"], "running")

    def test_history_filters_all_disk_runs_before_pagination(self) -> None:
        now = time.time()
        for i in range(505):
            self._write_lifecycle_state(f"history-{i:03}", started_at=now - i, pinned=i == 504,
                                        title="Matched keyword" if i < 90 else "Other title")
        pinned = self.manager.get_history(filter_mode="pinned")
        self.assertEqual([r["run_id"] for r in pinned["runs"]], ["history-504"])
        self.assertEqual((pinned["total_runs"], pinned["matched_runs"], pinned["returned_runs"]), (1, 1, 1))
        self.assertEqual((pinned["pinned_count"], pinned["temporary_count"]), (1, 504))
        matching = self.manager.get_history(query="keyword", limit=80)
        self.assertEqual((matching["total_runs"], matching["matched_runs"], matching["returned_runs"]), (90, 90, 80))
        self.assertEqual((matching["pinned_count"], matching["temporary_count"]), (1, 504))

    def test_workbench_config_returns_diagnostics_for_broken_toml(self) -> None:
        for filename in ("config.toml", "worker.config.toml"):
            with self.subTest(filename=filename):
                path = self.codex_home / filename
                original = path.read_bytes() if path.exists() else None
                path.write_text("[broken", encoding="utf-8")
                try:
                    payload = self._runtime_tool("get_workbench_config")
                    self.assertEqual(payload["doctor"]["onboarding"]["status"], "config_error")
                    self.assertEqual(payload["models"], [])
                    self.assertEqual(payload["effective_defaults"], {})
                    self.assertFalse(payload["catalog_loaded"])
                    self.assertIn(filename, payload["warnings"][0])
                finally:
                    if original is None:
                        path.unlink()
                    else:
                        path.write_bytes(original)

    def test_save_workbench_config_keeps_excluded_models_and_get_metadata(self) -> None:
        saved = self._runtime_tool("save_workbench_config", excluded_models=["demo/model-a"])
        current = self._runtime_tool("get_workbench_config")
        for payload in (saved, current):
            model = next(m for m in payload["models"] if m["slug"] == "demo/model-a")
            self.assertTrue(model["excluded"])
            self.assertIn("probe", model)
            for field in ("doctor", "cli_install", "private_persist_eligible", "server_version", "plugin_version"):
                self.assertIn(field, payload)
        self.assertEqual(saved["saved"]["excluded_models"], ["demo/model-a"])

    def test_normal_git_run_invokes_exact_safe_directory_forwarding(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        init = codex_run.run_git(self.workdir, ["init"])
        self.assertEqual(init.returncode, 0, init.stderr)
        with (mock.patch.object(codex_run, "is_git_repo", return_value=False),
              mock.patch.object(codex_run, "apply_worktree_git_safe_dirs",
                                wraps=codex_run.apply_worktree_git_safe_dirs) as forward):
            self._completed_runtime_run()
        forward.assert_called_once()
        self.assertEqual(forward.call_args.args[1:], (None, self.workdir.resolve()))

    def test_context_metrics_use_reported_latest_turn_and_persist(self) -> None:
        self.manager.save_workbench_config({"custom_models": [{"slug": "demo/model-a", "context_window": 2400}]})
        configured = self._completed_runtime_run()
        self.assertEqual((configured["context_window"], configured["context_tokens"], configured["context_usage_pct"]),
                         (2400, None, None))
        state = self._test_state("latest-turn", turn_index=2)
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "context_window": 200, "last_token_usage": {"input_tokens": 100},
            "total_token_usage": {"input_tokens": 5000},
        }}})
        self.manager._handle_json_event(state, {"type": "turn.completed", "usage": {"input_tokens": 400}})
        self.assertEqual((state.context_tokens, state.context_usage_pct, state.tokens_used), (100, 50.0, 400))
        state.status = "done"
        self.manager._persist_state(state, force=True)
        disk = mcp_server.RunManager(self.data_dir, self.codex_home)._get_summary(state.run_id)
        self.assertEqual((disk["context_tokens"], disk["context_usage_pct"], disk["tokens_used"]), (100, 50.0, 400))
        self.assertEqual(disk["last_turn_usage"]["input_tokens"], 100)
        # These snapshots may have been copied from cumulative turn usage by older versions.
        legacy = self.manager._normalize_persisted_state({
            "status": "done", "context_window": 100, "usage": {"input_tokens": 25},
            "last_turn_usage": {"input_tokens": 25}, "usage_source": "turn.completed",
        })
        self.assertIsNone(legacy["context_tokens"])
        self.assertIsNone(legacy["context_usage_pct"])
        invalid = self.manager._normalize_persisted_state({"status": "done", "context_window": True})
        self.assertIsNone(invalid["context_window"])
        self.assertIsNone(invalid["context_usage_pct"])

    def test_round2_explicit_zero_last_token_usage_clears_stale_context(self) -> None:
        state = self._test_state("zero-turn")
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "context_window": 200, "last_token_usage": {"input_tokens": 100, "total_tokens": 120},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (100, 50.0))
        # Output-only events do not report input/total context occupancy and must preserve the last known value.
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "last_token_usage": {"output_tokens": 7},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (100, 50.0))
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "last_token_usage": {"input_tokens": 0, "total_tokens": 0},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (None, None))
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "last_token_usage": {"input_tokens": 0, "total_tokens": 80},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (80, 40.0))
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "last_token_usage": {},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (80, 40.0))

    def test_exec_run_backfills_context_usage_from_private_rollout(self) -> None:
        session_uuid = "01a23b8d-8f28-7050-8f69-fa93c98b121e"
        private_home, _ = mcp_server.codex_catalog.ensure_private_codex_home_with_receipt(self.data_dir, self.codex_home)
        rollout_dir = private_home / "sessions" / "2026" / "12" / "04"
        rollout_dir.mkdir(parents=True, exist_ok=True)
        rollout = rollout_dir / f"rollout-2026-12-04T09-00-00-{session_uuid}.jsonl"
        rollout.write_text(
            "\n".join([
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": None}}),
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                    "model_context_window": 1000000,
                    "last_token_usage": {"input_tokens": 50000, "cached_input_tokens": 10000, "output_tokens": 500, "total_tokens": 50500},
                    "total_token_usage": {"input_tokens": 50000, "output_tokens": 500, "total_tokens": 50500},
                }}}),
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                    "model_context_window": 1000000,
                    "last_token_usage": {"input_tokens": 125000, "cached_input_tokens": 110000, "output_tokens": 1200, "reasoning_output_tokens": 300, "total_tokens": 126200},
                    "total_token_usage": {"input_tokens": 294868, "cached_input_tokens": 269500, "output_tokens": 3000, "total_tokens": 297868},
                }}}),
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": None}}),
            ]) + "\n",
            encoding="utf-8",
        )
        run_id = "rollout-backfill-exec"
        folder = self.manager.runs_dir / run_id
        folder.mkdir(parents=True, exist_ok=True)
        state = self._test_state(run_id)
        state.codex_home_mode = "private"
        state.runtime_codex_home = private_home
        state.output_file = str(folder / "output.json")
        state.log_file = str(folder / "codex.log")
        self.manager._persist_state(state, force=True)
        handoff = json.dumps({
            "status": "done", "summary": "Completed.", "changed_files": [], "verification": [],
            "risks": [], "next_steps": [],
        })
        code = (
            "import json, sys; from pathlib import Path; "
            f"print(json.dumps({{'type': 'thread.started', 'thread_id': {session_uuid!r}}}), flush=True); "
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 294868, 'cached_input_tokens': 269500, 'output_tokens': 3000}}), flush=True); "
            f"Path({str(folder / 'output.json')!r}).write_text({handoff!r}, encoding='utf-8')"
        )
        self.manager._execute_worker(state, [sys.executable, "-c", code], folder / "codex.log", folder / "output.json", 30)
        self.assertEqual(state.status, "done")
        self.assertEqual(state.context_window, 1000000)
        self.assertEqual(state.context_tokens, 125000)
        self.assertEqual(state.context_usage_pct, 12.5)
        self.assertIsNotNone(state.last_turn_usage)
        disk = mcp_server.RunManager(self.data_dir, self.codex_home)._get_summary(run_id)
        self.assertEqual(disk["last_turn_usage_source"], "last_token_usage")
        self.assertEqual((disk["context_tokens"], disk["context_usage_pct"]), (125000, 12.5))

        # Non-private modes must never read rollout files.
        shared_state = self._test_state("rollout-no-shared")
        shared_state.codex_home_mode = "shared"
        shared_state.runtime_codex_home = private_home
        shared_state.session_id = session_uuid
        self.assertFalse(self.manager._backfill_usage_from_private_rollout(shared_state, force=True))
        self.assertIsNone(shared_state.last_turn_usage)

        # Broker telemetry tokenUsage should also populate context_usage_pct.
        broker_summary = {
            "run_id": "broker-usage-1", "backend": "broker", "status": "running", "context_window": None,
            "last_turn_usage": None, "usage": None, "tokens_used": None,
        }
        merged = self.manager._broker_merge(broker_summary, view={
            "run_id": "broker-usage-1", "status": "running", "thread_id": session_uuid, "turn_id": "t1",
            "transport": "attached", "control_seq": 0, "recovery": {"can_steer_live": True, "next_action": "wait"},
            "pending_questions": [],
            "telemetry": {"thread/tokenUsage/updated": {"tokenUsage": {
                "modelContextWindow": 500000,
                "last": {"inputTokens": 50000, "cachedInputTokens": 20000, "outputTokens": 1000, "totalTokens": 51000},
                "total": {"inputTokens": 150000, "cachedInputTokens": 80000, "outputTokens": 4000, "totalTokens": 154000},
            }}},
        })
        self.assertEqual(merged["context_window"], 500000)
        self.assertEqual(merged["context_tokens"], 50000)
        self.assertEqual(merged["context_usage_pct"], 10.0)
        self.assertEqual(merged["last_turn_usage_source"], "last_token_usage")
        self.assertEqual(merged["tokens_used"], 154000)

    def test_review_target_brief_expands_verdict_and_findings(self) -> None:
        findings = [
            {"path": "src/app.py", "line": 42, "message": "Null dereference on empty payload"},
            {"path": "src/util.py", "message": "Missing error handling"},
            {"message": "General style issue"},
        ] + [{"path": f"src/f{i}.py", "line": i + 1, "message": f"Finding #{i}"} for i in range(4, 13)]
        payload = {
            "run_id": "rev-brief-1",
            "status": "done",
            "duration_sec": 3.2,
            "result": {
                "kind": "review",
                "target": {"kind": "uncommitted"},
                "verdict": "findings",
                "target_changed": True,
                "summary": "Review reported findings.",
                "findings": findings,
            },
        }
        brief = mcp_server.format_wait_or_status_brief(payload, is_wait=True)
        self.assertIn("verdict=findings", brief)
        self.assertIn("target_changed=true", brief)
        self.assertIn("findings (12):", brief)
        self.assertIn("src/app.py:42: Null dereference on empty payload", brief)
        self.assertIn("src/util.py: Missing error handling", brief)
        self.assertIn("General style issue", brief)
        self.assertIn("(+2 more findings)", brief)
        self.assertNotIn("Finding #12", brief)

    def test_recent_errors_cleans_wsl_utf16le_nul_bytes(self) -> None:
        from collections import deque
        raw_msg = "Bash/Service/CreateInstance/E_ACCESSDENIED"
        garbled = "\ufffd\ufffd" + "".join(ch + "\x00" for ch in (raw_msg + "\r\n"))
        state = self._test_state("wsl-utf16le")
        state.record_error(garbled)
        self.assertEqual(len(state.recent_errors), 1)
        self.assertNotIn("\x00", state.recent_errors[0])
        self.assertIn(raw_msg, state.recent_errors[0])
        self.assertNotIn("\ufffd", state.recent_errors[0])

        state2 = self._test_state("wsl-utf16le-cmd")
        state2.record_command_outcome("bash -lc ls", 1, garbled)
        self.assertTrue(state2.recent_errors)
        self.assertNotIn("\x00", state2.recent_errors[-1])
        self.assertIn(raw_msg, state2.recent_errors[-1])

        state3 = self._test_state("wsl-utf16le-stderr")
        stderr_tail: deque[str] = deque(maxlen=12)
        self.manager._handle_worker_line(state3, garbled, True, stderr_tail)
        self.assertTrue(stderr_tail)
        self.assertNotIn("\x00", stderr_tail[-1])
        self.assertIn(raw_msg, stderr_tail[-1])
        self.assertTrue(state3.recent_errors)
        self.assertIn(raw_msg, state3.recent_errors[-1])

    def test_live_control_metadata_rendered_in_start_wait_and_status_briefs(self) -> None:
        start_brief = mcp_server.format_start_brief({
            "run_id": "run-live-1",
            "title": "Live Broker Task",
            "model": "axon/deepseek-flash",
            "provider": "custom",
            "effort": "low",
            "mode": "write",
            "can_steer_live": True,
            "active_turn_id": "turn-live-1",
            "control_seq": 0,
        })
        self.assertIn("can_steer_live=true", start_brief)
        self.assertIn("turn_id=turn-live-1", start_brief)
        self.assertIn("control_seq=0", start_brief)

        no_steer_brief = mcp_server.format_start_brief({
            "run_id": "run-exec-1",
            "title": "Exec Task",
            "can_steer_live": False,
        })
        self.assertNotIn("can_steer_live=true", no_steer_brief)

        status_brief = mcp_server.format_wait_or_status_brief({
            "active_runs": 1,
            "max_concurrent_runs": 5,
            "runs": [{
                "run_id": "run-live-2",
                "status": "running",
                "title": "Question Run",
                "model": "axon/deepseek-flash",
                "effort": "low",
                "can_steer_live": True,
                "active_turn_id": "turn-live-2",
                "control_seq": 3,
                "pending_question": {
                    "question_id": "q-arch-1",
                    "turn_id": "turn-live-2",
                    "header": "Storage choice",
                    "question": "Use SQLite or JSONL?",
                    "options": [
                        {"label": "SQLite", "description": "ACID local DB"},
                        {"label": "JSONL", "description": "Append-only log"},
                    ],
                    "is_other": True,
                },
            }],
        }, is_wait=False)
        self.assertIn("live_control: can_steer_live=true | turn_id=turn-live-2 | control_seq=3", status_brief)
        self.assertIn("question_id=q-arch-1", status_brief)
        self.assertIn("Storage choice", status_brief)
        self.assertIn("Use SQLite or JSONL?", status_brief)
        self.assertIn("SQLite (ACID local DB)", status_brief)
        self.assertIn("JSONL (Append-only log)", status_brief)
        self.assertIn("other allowed", status_brief)

        wait_brief = mcp_server.format_wait_or_status_brief({
            "run_id": "run-live-2",
            "status": "running",
            "title": "Steered Run",
            "wait_mode": "single",
            "wait_timed_out": False,
            "wake_reason": "control_changed",
            "can_steer_live": True,
            "active_turn_id": "turn-live-2",
            "control_seq": 4,
            "has_more": True,
            "control_events": {
                "run-live-2": [
                    {"seq": 4, "kind": "steer", "actor": "user", "disposition": "accepted", "reason_code": None, "summary": "steer"},
                ],
            },
        }, is_wait=True)
        self.assertIn("wake_reason=control_changed", wait_brief)
        self.assertIn("live_control: can_steer_live=true | turn_id=turn-live-2 | control_seq=4", wait_brief)
        self.assertIn("control_events (run-live-2):", wait_brief)
        self.assertIn("#4 user/steer:accepted", wait_brief)
        self.assertIn("has_more=true", wait_brief)
        self.assertIn("A human supplemented the active turn.", wait_brief)

        # Compound secret env vars inside pending_question text must be redacted before brief display.
        pq = mcp_server._pending_question({
            "question_id": "q-sec",
            "turn_id": "turn-live-2",
            "header": "Check AWS_SECRET_ACCESS_KEY=supersecret123",
            "question": "Verify AZURE_API_KEY_PRIMARY=azkey999 and MY_TOKEN_VALUE=tok777",
            "options": [{"label": "OK", "description": "Use DB_PASSWORD_PROD=pw888"}],
        })
        self.assertIsNotNone(pq)
        pq_brief = mcp_server.format_wait_or_status_brief({
            "run_id": "run-live-sec",
            "status": "running",
            "pending_question": pq,
        }, is_wait=False)
        for leaked in ("supersecret123", "azkey999", "tok777", "pw888"):
            self.assertNotIn(leaked, pq_brief)

        # reply_codex_task must also emit plain-text start/live-control brief (or concise rejection brief).
        with mock.patch.object(
            self.manager, "reply_run",
            return_value={
                "ok": True, "run_id": "run-reply-2", "title": "Follow-up",
                "model": "axon/deepseek-flash", "provider": "custom", "effort": "low", "mode": "write",
                "can_steer_live": True, "active_turn_id": "turn-reply-2", "control_seq": 1,
            },
        ):
            raw_resp = self._call_tool_raw(299, "reply_codex_task", {"run_id": "run-1", "prompt": "next", "request_id": "req-1"})
            reply_text = raw_resp["result"]["content"][0]["text"]
            self.assertIn("Started Codex task: run-reply-2", reply_text)
            self.assertIn("can_steer_live=true | turn_id=turn-reply-2 | control_seq=1", reply_text)

    def test_round2_reconcile_preserves_legacy_events_and_respects_live_owner_pid(self) -> None:
        dead_cli = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_cli.wait(timeout=5)
        legacy_events = [{"seq": 1, "kind": "commentary", "text": "legacy embedded event"}]
        legacy_path = self._write_lifecycle_state(
            "legacy-embedded", status="running", pid=dead_cli.pid,
            owner_instance_id="old-manager", events=legacy_events, seq=1,
        )
        with self.manager._locked_run_storage():
            reconciled = self.manager._reconcile_dead_persisted_run("legacy-embedded")
        self.assertIsNotNone(reconciled)
        self.assertEqual(reconciled["status"], "error")
        self.assertNotIn("events", reconciled)
        on_disk = json.loads(legacy_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["status"], "error")
        self.assertEqual(on_disk["events"], legacy_events)
        self.assertEqual(on_disk["seq"], 1)

        live_owner_ct = codex_run.get_process_create_time(os.getpid())
        finishing_path = self._write_lifecycle_state(
            "finishing-other-manager", status="running", pid=dead_cli.pid,
            owner_instance_id="other-live-manager",
            owner_pid=os.getpid(), owner_process_create_time=live_owner_ct,
        )
        self.assertEqual(self.manager._get_summary("finishing-other-manager")["status"], "running")
        with self.assertRaisesRegex(ValueError, "Cannot destroy a running task"):
            self.manager.destroy_run("finishing-other-manager")
        self.assertEqual(json.loads(finishing_path.read_text(encoding="utf-8"))["status"], "running")

        dead_owner = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_owner.wait(timeout=5)
        self._write_lifecycle_state(
            "crashed-other-manager", status="running", pid=dead_cli.pid,
            owner_instance_id="dead-manager", owner_pid=dead_owner.pid,
        )
        self.assertEqual(self.manager.destroy_run("crashed-other-manager")["destroyed_ids"], ["crashed-other-manager"])

    def test_round2_evict_destroyed_when_state_missing_but_parent_dir_exists(self) -> None:
        state = self._test_state("orphan-dir", status="done")
        self.manager._persist_state(state, force=True)
        self.manager._runs[state.run_id] = state
        self.manager._get_summary(state.run_id)
        state_path = self.manager._state_path(state.run_id)
        state_path.unlink()
        # Keep the run directory present (e.g., recreated by a concurrent lock file).
        (state_path.parent / ".state.lock").write_text("", encoding="utf-8")
        self.assertTrue(state_path.parent.is_dir())
        with self.assertRaisesRegex(ValueError, "Unknown run_id: orphan-dir"):
            self.manager._get_summary(state.run_id)
        self.assertNotIn(state.run_id, self.manager._runs)
        self.assertNotIn(state.run_id, self.manager._summary_cache)

    def test_round2_unclaimed_storage_blocks_cli_install_and_keeps_status_read_only(self) -> None:
        foreign = self.root / "foreign-unclaimed"
        foreign.mkdir()
        install_state = foreign / "cli-install-state.json"
        original_payload = json.dumps({
            "status": "running", "owner_pid": 999991, "started_at": time.time(), "logs": ["kept"],
        })
        install_state.write_text(original_payload, encoding="utf-8")
        unclaimed_mgr = mcp_server.RunManager(foreign, self.codex_home, claim_storage=False)
        self.assertIsNotNone(unclaimed_mgr.storage_error)
        srv = mcp_server.McpServer(unclaimed_mgr)
        res = srv.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "start_cli_install", "arguments": {"confirm": True}},
        })
        self.assertIn("error", res)
        self.assertIn("not writable", res["error"]["message"])
        status_res = srv.handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "get_cli_install_status", "arguments": {}},
        })
        self.assertEqual(status_res["result"]["structuredContent"]["status"], "idle")
        cfg_res = srv.handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "get_workbench_config", "arguments": {}},
        })
        self.assertEqual(cfg_res["result"]["structuredContent"]["cli_install"]["status"], "idle")
        self.assertEqual(install_state.read_text(encoding="utf-8"), original_payload)
        self.assertFalse((foreign / ".cli-install.lock").exists())
        unclaimed_mgr.record_active_scope("conv-blocked", "Blocked")
        self.assertFalse((foreign / "active-scope.json").exists())
        self.assertEqual(unclaimed_mgr.read_active_scope(), (None, None))

    def test_active_sessions_and_active_scope_marker_for_sidecar_isolation(self) -> None:
        conv_a, conv_b = "conv-sidecar-a", "conv-sidecar-b"
        run_a = self._call_tool_raw(
            901,
            "start_codex_task",
            {
                "prompt": "Sidecar scope task A",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_a,
                "conversation_title": "Conversation Alpha",
            },
        )["result"]["structuredContent"]
        run_b = self._call_tool_raw(
            902,
            "start_codex_task",
            {
                "prompt": "Sidecar scope task B",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_b,
                "conversation_title": "Conversation Beta",
            },
        )["result"]["structuredContent"]
        self._call_tool_raw(903, "wait_codex_task", {"run_ids": [run_a["run_id"], run_b["run_id"]], "timeout": 10})

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            panel = self._call_tool_raw(904, "open_codex_panel", {"tab": "subagents"})["result"]["structuredContent"]
        # Global open_codex_panel stays backward-compatible while exposing latest_session_id & active_sessions for Sidecar isolation.
        self.assertIsNone(panel["scope_session_id"])
        self.assertEqual(panel["scope_mode"], "all")
        self.assertEqual(panel["latest_session_id"], conv_b)
        self.assertEqual(panel["latest_session_title"], "Conversation Beta")
        by_sid = {item["session_id"]: item for item in panel["active_sessions"]}
        self.assertIn(conv_a, by_sid)
        self.assertIn(conv_b, by_sid)
        self.assertEqual(by_sid[conv_a]["title"], "Conversation Alpha")
        self.assertEqual(by_sid[conv_b]["group_count"], 1)

        # Calling show_codex_progress from conv_a switches latest_session_id to conv_a while keeping its title.
        self._call_tool_raw(905, "show_codex_progress", {"run_ids": [run_a["run_id"]], "conversation_id": conv_a})
        listed = self._call_tool_raw(906, "list_runs", {"parent_session_id": conv_a})["result"]["structuredContent"]
        self.assertEqual(listed["latest_session_id"], conv_a)
        self.assertEqual(listed["latest_session_title"], "Conversation Alpha")
        self.assertEqual([r["run_id"] for r in listed["runs"]], [run_a["run_id"]])
        self.assertGreaterEqual(listed["other_sessions_runs"], 1)
        self.assertGreaterEqual(len(listed["active_sessions"]), 2)

        # Symlink active-scope.json or data_dir must be ignored safely on both read and write,
        # and transient PermissionError during link checks must never escape record_active_scope.
        scope_file = self.data_dir / "active-scope.json"
        with mock.patch.object(mcp_server, "_data_path_is_link", side_effect=lambda p: p == scope_file):
            self.manager.record_active_scope("conv-evil", "Evil")
        self.assertEqual(self.manager.read_active_scope()[0], conv_a)
        with mock.patch.object(mcp_server, "_data_path_is_link", side_effect=lambda p: p == self.data_dir):
            self.assertEqual(self.manager.read_active_scope(), (None, None))
        with mock.patch.object(mcp_server, "_data_path_is_link", side_effect=PermissionError("denied")):
            self.manager.record_active_scope("conv-perm", "Perm")

        # show_codex_progress records authoritative host scope only after validation succeeds.
        bad_prog = self._call_tool_raw(907, "show_codex_progress", {"run_ids": [], "conversation_id": "conv-bad"})
        self.assertIn("error", bad_prog)
        self.assertEqual(self.manager.read_active_scope()[0], conv_a)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": conv_b}):
            self._call_tool_raw(908, "show_codex_progress", {"run_ids": [run_b["run_id"]], "conversation_id": conv_a})
        self.assertEqual(self.manager.read_active_scope()[0], conv_b)

        # Long conversation IDs sharing a 128-char prefix stay distinct and round-trip into list_runs.
        prefix = "x" * 130
        long_1, long_2 = prefix + "-one", prefix + "-two"
        self._write_lifecycle_state("long-1", parent_session_id=long_1, parent_session_title="Long One")
        self._write_lifecycle_state("long-2", parent_session_id=long_2, parent_session_title="Long Two")
        long_list = self._call_tool_raw(909, "list_runs", {})["result"]["structuredContent"]
        long_sids = {item["session_id"]: item for item in long_list["active_sessions"]}
        self.assertIn(long_1, long_sids)
        self.assertIn(long_2, long_sids)
        self.assertEqual(long_sids[long_1]["total_count"], 1)
        filtered_long = self._call_tool_raw(910, "list_runs", {"parent_session_id": long_1})["result"]["structuredContent"]
        self.assertEqual([r["run_id"] for r in filtered_long["runs"]], ["long-1"])

        # Persisted runs with padded parent_session_id normalize identically across active_sessions, filtering, and ungrouped close.
        self._write_lifecycle_state("padded-1", parent_session_id="  conv-padded  ", parent_session_title="Padded")
        self._write_lifecycle_state("padded-other", parent_session_id="  conv-other  ", parent_session_title="Other")
        padded_list = self._call_tool_raw(911, "list_runs", {})["result"]["structuredContent"]
        padded_sid = next(item["session_id"] for item in padded_list["active_sessions"] if item["title"] == "Padded")
        self.assertEqual(padded_sid, "conv-padded")
        filtered_padded = self._call_tool_raw(912, "list_runs", {"parent_session_id": padded_sid})["result"]["structuredContent"]
        self.assertEqual([r["run_id"] for r in filtered_padded["runs"]], ["padded-1"])
        cross_close = self.manager.close_runs(["padded-other"], closed_by="agent", parent_session_id="  conv-padded  ")
        self.assertEqual(cross_close["closed_ids"], [])
        self.assertEqual(
            [r["run_id"] for r in self.manager.list_runs(include_closed=False, parent_session_id="conv-other")],
            ["padded-other"],
        )
        same_close = self.manager.close_runs(["padded-1"], closed_by="agent", parent_session_id=padded_sid)
        self.assertEqual(same_close["closed_ids"], ["padded-1"])

        # An empty scoped conversation never inherits another conversation's latest_session_title.
        empty_meta = self.server._active_session_meta([], scope_sid="empty-conv", scope_title=None)
        empty_by_sid = {item["session_id"]: item for item in empty_meta["active_sessions"]}
        self.assertEqual(empty_by_sid["empty-conv"]["title"], "empty-conv")
        self.assertIn(conv_b, empty_by_sid)

    def test_image_validation_command_placement_and_archive(self) -> None:
        png = self.workdir / "attachment.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        jpg = self.root / "attachment.jpg"
        jpg.write_bytes(b"\xff\xd8\xff" + b"test")
        attachments = codex_run.validate_image_attachments([png.name, str(jpg.resolve())], self.workdir, [".."])
        self.assertEqual(attachments, [
            {"path": str(png.resolve()), "name": png.name, "size": 8, "mime": "image/png"},
            {"path": str(jpg.resolve()), "name": jpg.name, "size": 7, "mime": "image/jpeg"},
        ])
        bad = self.workdir / "not-image.png"
        bad.write_bytes(b"not an image")
        for files in ([str(jpg.resolve())], [bad.name], ["http://example.org/a.png"], ["https://example.org/a.png"],
                      ["data:image/png;base64,abcd"], ["file:a.png"], [r"\\.\NUL"], ["NUL.png"], [png.name] * 5):
            with self.subTest(files=files), self.assertRaises(ValueError):
                codex_run.validate_image_attachments(files, self.workdir)
        link = self.workdir / "escape.jpg"
        try:
            link.symlink_to(jpg)
        except OSError:
            pass  # Some Windows test hosts do not permit symlink creation.
        else:
            with self.assertRaisesRegex(ValueError, "outside"):
                codex_run.validate_image_attachments([link.name], self.workdir)
        with png.open("r+b") as stream:
            stream.truncate(10 * 1024 * 1024)
        self.assertEqual(len(codex_run.validate_image_attachments([png.name] * 2, self.workdir)), 2)
        with self.assertRaisesRegex(ValueError, "20 MiB"):
            codex_run.validate_image_attachments([png.name] * 3, self.workdir)
        with png.open("r+b") as stream:
            stream.truncate(10 * 1024 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, "10 MiB"):
            codex_run.validate_image_attachments([png.name], self.workdir)
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        sid = "018f11a0-1234-7654-8000-000000000001"
        kwargs = {"images": [png.name], "check_git": False, "search": True}
        args = (str(self.fake_bin), self.workdir, self.root / "output.json")
        fresh, _ = codex_run.build_codex_command(*args, **kwargs)
        flag = f"--image={png.resolve()}"
        self.assertEqual(fresh[-5:], [flag, "--json", "-o", str(args[2]), "-"])
        self.assertNotIn("-i", fresh)
        self.assertLess(fresh.index("--search"), fresh.index("exec"))
        resume, _ = codex_run.build_codex_command(*args, resume_session_id=sid, **kwargs)
        self.assertEqual(resume[-4:], ["resume", flag, sid, "-"])
        self.assertNotIn("-i", resume)
        last, _ = codex_run.build_codex_command(*args, resume_last=True, **kwargs)
        self.assertEqual(last[-4:], ["resume", flag, "--last", "-"])
        self.assertFalse({"--ephemeral", "--thread-source"} & set(last))
        self.assertLess(resume.index("-s"), resume.index("resume"))
        self.assertLess(resume.index("-C"), resume.index("resume"))
        self.assertFalse({"--ephemeral", "--thread-source"} & set(resume))
        caps = codex_run.probe_cli_capabilities(str(self.fake_bin))
        for field, opts in (("flags", {}), ("resume_flags", {"resume_session_id": sid})):
            with mock.patch.object(codex_run, "probe_cli_capabilities",
                                   return_value={**caps, field: [f for f in caps[field] if f != "image"]}), \
                    self.assertRaisesRegex(ValueError, "unsupported_image_flag"):
                codex_run.build_codex_command(*args, **opts, **kwargs)
        for config_mode in ("isolated", "profile", "inherit"):
            review, _ = codex_run.build_codex_command(*args, preset="adversarial-review", cli_config_mode=config_mode)
            instruction = mcp_server.codex_catalog.ADVERSARIAL_REVIEW_INSTRUCTIONS.splitlines()[0]
            self.assertTrue(any(instruction in part for part in review))
        with mock.patch.object(codex_run.subprocess, "run", return_value=mock.Mock(returncode=0)) as proc:
            self.assertEqual(codex_run.archive_codex_thread(str(self.fake_bin), sid, env={"CODEX_HOME": "private"}), (True, None))
            self.assertEqual(proc.call_args.args[0][-2:], ["archive", sid])
            self.assertEqual(proc.call_args.kwargs["env"], {"CODEX_HOME": "private"})
            self.assertFalse(codex_run.archive_codex_thread(str(self.fake_bin), "--last")[0])
            self.assertEqual(proc.call_count, 1)

    def test_mcp_stages_comma_image_from_open_file_and_redacts_relative_path(self) -> None:
        image = self.workdir / "sub" / "diagram,final.png"
        image.parent.mkdir()
        checked = b"\x89PNG\r\n\x1a\nverified content"
        image.write_bytes(checked)
        before_worker = subprocess.Popen

        def change_original(argv, *args, **kwargs):
            if any(arg.startswith("--image=") for arg in argv) and "-o" in argv:
                image.write_bytes(b"not an image anymore")
                staged = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--image=")))
                self.assertEqual(staged.name, "img_01.png")
                self.assertNotIn(",", str(staged))
                self.assertEqual(staged.read_bytes(), checked)
            return before_worker(argv, *args, **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=change_original) as launch:
            run = self._completed_runtime_run(mode="read-only", prompt="Inspect sub/diagram,final.png", images=["sub/diagram,final.png"])
        argv = next(call.args[0] for call in launch.call_args_list if any(arg.startswith("--image=") for arg in call.args[0]) and "-o" in call.args[0])
        self.assertEqual(Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--image="))).resolve(), (Path(run["output_file"]).parent / "handoff" / "001" / "img_01.png").resolve())
        self.assertEqual(image.read_bytes(), b"not an image anymore")
        self.assertEqual(self.manager.get_clone_draft(run["run_id"])["draft"]["images"], ["sub/diagram,final.png"])
        self.assertNotIn("staged_path", json.dumps(self.manager._read_launch_spec(run["run_id"])))
        ledger = (self.data_dir / "stats-ledger.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("sub/diagram,final.png", ledger)
        self.assertIn("<image>", ledger)
        variants = self.manager._redact_attachment_paths({"work_digest": r"Look at sub\diagram,final.png"}, ["sub/diagram,final.png"])
        self.assertEqual(variants["work_digest"], "Look at <image>")

    def test_unc_and_ads_image_paths_rejected_without_resolving_or_opening(self) -> None:
        backslash = chr(92)
        bad_paths = (backslash * 2 + backslash.join(("server", "share", "x.png")), "//server/share/x.png",
                     backslash * 2 + backslash.join(("?", "UNC", "server", "share", "x.png")), "x.png:ads")
        for bad_path in bad_paths:
            with (self.subTest(path=bad_path), mock.patch.object(Path, "resolve") as resolve,
                  mock.patch.object(os, "open") as open_fd):
                with self.assertRaises(ValueError):
                    codex_run.validate_image_attachments(["valid-first.png", bad_path], self.workdir)
                resolve.assert_not_called()
                open_fd.assert_not_called()

    def test_mapped_drive_image_is_rejected_before_resolve(self) -> None:
        with (mock.patch.object(codex_run, "_windows_drive_is_remote", side_effect=lambda drive: drive == "Z:"),
              mock.patch.object(Path, "resolve") as resolve, mock.patch.object(os, "open") as open_fd):
            with self.assertRaisesRegex(ValueError, "mapped network drive"):
                codex_run.validate_image_attachments(["Z:/x.png"], self.workdir)
            resolve.assert_not_called()
            open_fd.assert_not_called()

    def test_image_stream_enforces_quota_when_stat_understates_size(self) -> None:
        image = self.workdir / "growing.png"
        with image.open("wb") as file:
            file.write(b"\x89PNG\r\n\x1a\n")
            file.truncate(10 * 1024 * 1024 + 1)
        metrics = list(image.stat())
        metrics[6] = 8
        stage = self.root / "staging"
        with (mock.patch.object(codex_run.os, "fstat", return_value=os.stat_result(metrics)),
              self.assertRaisesRegex(ValueError, "exceeds 10 MiB")):
            codex_run.validate_image_attachments([image.name], self.workdir, staging_dir=stage)
        self.assertFalse(list(stage.iterdir()))

    def test_cli_persist_uses_private_or_shared_home_and_cleans_staged_images(self) -> None:
        image = self.workdir / "a,b.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        log_dir = self.root / "cli-logs"
        argv = ["codex_run.py", "exec", "-C", str(self.workdir), "--prompt", "attachment", "--persist",
                "--log-dir", str(log_dir), "--quiet", "--no-panel-sync", "--image", image.name]
        with (mock.patch.object(sys, "argv", argv + ["--config-mode", "inherit"]),
              self.assertRaisesRegex(ValueError, "private CODEX_HOME requires config_mode='isolated'")):
            codex_run.main()
        for storage in ("private", "shared"):
            self.manager.save_workbench_config({"mapping": {"subagent_storage_mode": storage}})
            with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
                self.assertEqual(codex_run.main(), 0)
            home = self.data_dir / "codex_home" if storage == "private" else self.codex_home
            records = [json.loads(p.read_text(encoding="utf-8")) for p in log_dir.glob("*/worker-argv.json")]
            record = next(r for r in records if Path(r["home"]).resolve() == home.resolve())
            staged = Path(next(arg.split("=", 1)[1] for arg in record["args"] if arg.startswith("--image=")))
            self.assertEqual(staged.name, "img_01.png")
            self.assertFalse(staged.exists())
            if storage == "private":
                self.assertTrue(mcp_server.codex_catalog.is_managed_private_codex_home(home))
                self.assertFalse((self.codex_home / "sessions").exists())

    def test_automatic_private_persistence_uses_resolved_provider_and_falls_back(self) -> None:
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            read = self._completed_runtime_run(mode="read-only")
            self.assertEqual((read["persist"], read["resumable"], read["parent_session_id"],
                              read["parent_session_title"], read["scope_unknown"]),
                             (True, True, "unscoped", "未绑定会话", True))
            self.assertEqual((read["persist_requested"], read["home_id"]), ("auto", "default"))
            for record in (self.manager._read_launch_spec(read["run_id"]), self.manager._load_persisted_state(read["run_id"]),
                           self.manager._read_groups()[read["run_id"]]):
                self.assertEqual({k: record[k] for k in ("persist_requested", "persist_effective", "home_id",
                                                        "codex_home_mode", "persist_fallback_reason")},
                                 {"persist_requested": "auto", "persist_effective": True, "home_id": "default",
                                  "codex_home_mode": "private", "persist_fallback_reason": None})
            temporary = self._completed_runtime_run(mode="read-only", persist=False)
            self.assertFalse(temporary["persist_effective"])
            self.assertIs(temporary["persist_requested"], False)
        with mock.patch.object(mcp_server.codex_catalog, "can_use_private_codex_home", wraps=
                               mcp_server.codex_catalog.can_use_private_codex_home) as auth:
            write = self._completed_runtime_run(mode="write", provider="gw")
        self.assertEqual(auth.call_args.kwargs["cfg"]["effective"]["provider"], "gw")
        self.assertIs(auth.call_args.kwargs["env"], os.environ)
        self.assertTrue(write["resumable"])
        self.assertEqual(write["codex_home_mode"], "private")
        runtime_home = mcp_server.codex_catalog.get_private_codex_home(self.data_dir).resolve()
        argv = Path(write["output_file"]).with_name("worker-argv.json")
        self.assertEqual(Path(json.loads(argv.read_text(encoding="utf-8"))["home"]), runtime_home)
        self.assertFalse((runtime_home / "config.toml").exists())
        self.assertFalse((runtime_home / "auth.json").exists())
        for config_mode in ("profile", "inherit"):
            fallback = self._completed_runtime_run(mode="write", config_mode=config_mode)
            self.assertFalse(fallback["resumable"])
            self.assertEqual(fallback["persist_fallback_reason"], "Private CODEX_HOME persistence requires config_mode='isolated'.")
            with self.assertRaisesRegex(ValueError, "requires config_mode='isolated'"):
                self.manager.start_run({"prompt": "explicit", "cwd": str(self.workdir), "persist": True,
                                        "config_mode": config_mode})
        with mock.patch.object(mcp_server.codex_catalog, "can_use_private_codex_home", return_value=(False, "missing auth")):
            fallback = self._completed_runtime_run(mode="write")
            self.assertEqual((fallback["resumable"], fallback["persist_fallback_reason"]), (False, "missing auth"))
            with self.assertRaisesRegex(ValueError, "Cannot use persist=True: missing auth"):
                self.manager.start_run({"prompt": "explicit", "cwd": str(self.workdir), "persist": True})
        self.manager.save_workbench_config({"mapping": {"subagent_storage_mode": "shared"}})
        shared = self._completed_runtime_run(config_mode="inherit", persist=True)
        self.assertEqual(shared["codex_home_mode"], "shared")
        self.assertEqual(codex_run.build_worker_env(self.codex_home, self.data_dir, runtime_codex_home=runtime_home)["CODEX_HOME"],
                         str(runtime_home))

    def test_reply_scoping_idempotency_frozen_policy_and_progress_head(self) -> None:
        png = self.workdir / "private-image.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-a"}):
            root = self._completed_runtime_run(mode="write", search=True, add_dir=[str(self.workdir)], timeout=9)
        run_id = root["run_id"]
        args = {"run_id": run_id, "prompt": "continue without widening permissions", "request_id": "reply-1", "images": [png.name]}
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-b"}):
            self.assertEqual(self._runtime_tool("reply_codex_task", **args)["reason_code"], "session_scope_mismatch")
        self.manager.save_workbench_config({"enabled": False})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-a"}):
            self.assertEqual(self._runtime_tool("reply_codex_task", **args)["reason_code"], "disabled")
        self.manager.save_workbench_config({"enabled": True, "mapping": {"allow_nested_subagents": True}})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-a"}):
            self.assertEqual(self._runtime_tool("reply_codex_task", **args)["reason_code"], "policy_changed")
            self.manager.save_workbench_config({"mapping": {"allow_nested_subagents": False}})
            reply = self._runtime_tool("reply_codex_task", **args)
            self.assertTrue(reply["ok"], reply)
            reply_id = reply["run_id"]
            self.assertEqual((reply["thread_group_id"], reply["parent_run_id"], reply["turn_index"]), (run_id, run_id, 2))
            second = mcp_server.RunManager(self.data_dir, self.codex_home)
            self.addCleanup(second.shutdown)
            self.assertEqual(second.reply_run(**args)["run_id"], reply_id)
            self.assertEqual(second.reply_run(**{**args, "prompt": "different"})["reason_code"], "idempotency_conflict")
            self.assertEqual(second.reply_run(**{**args, "request_id": "reply-2"})["reason_code"], "stale_head")
            self.manager.wait_runs([reply_id], timeout=10)
            snapshot = self._runtime_tool("show_codex_progress", run_ids=[run_id, reply_id], conversation_id="conv-a")
            self.assertEqual(set(snapshot), {"conversation_id", "requested_run_ids", "items", "running_count",
                                             "done_count", "attention_count", "sidecar_ready", "updated_at"})
            self.assertEqual([(item["run_id"], item["turn_count"]) for item in snapshot["items"]], [(reply_id, 2)])
            self.assertEqual(self._runtime_tool("get_progress_snapshot", run_ids=[run_id])["items"][0]["head_run_id"], reply_id)
            argv = json.loads(Path(reply["output_file"]).with_name("worker-argv.json").read_text(encoding="utf-8"))
            staged = (Path(reply["output_file"]).parent / "handoff" / "001" / "img_01.png").resolve()
            self.assertEqual(argv["args"][-4:], ["resume", f"--image={staged}", root["session_id"], "-"])
            self.assertIn("--search", argv["args"])
            self.assertIn("--add-dir", argv["args"])
            self.assertEqual(reply["timeout_sec"], 9)
            close = self._runtime_tool("close_codex_task", run_id=run_id)
            self.assertEqual(set(close["closed_ids"]), {run_id, reply_id})
            closed = self._runtime_tool("reply_codex_task", run_id=reply_id, prompt="closed", request_id="closed")
            self.assertEqual(closed["reason_code"], "closed")
        self.assertNotIn(str(png.resolve()), (self.data_dir / "stats-ledger.jsonl").read_text(encoding="utf-8"))
        self.assertNotIn('"images"', (self.data_dir / "stats-ledger.jsonl").read_text(encoding="utf-8"))
        history = self._runtime_tool("get_history")
        self.assertEqual(history["groups"][0]["head_run_id"], reply_id)
        self.assertIsNone(history["groups"][0]["context_tokens"])
        self.assertEqual(history["groups"][0]["total_tokens"], 2700)
        limited_group = self.manager.get_history(limit=1)["groups"][0]
        self.assertEqual(limited_group["total_tokens"], 2700)
        self.assertGreater(limited_group["total_duration_sec"], 0)
        self.assertEqual(len(history["runs"]), 2)

    def test_reply_rejects_user_thread_and_unowned_uuid_even_while_paused(self) -> None:
        user = self._runtime_tool("start_user_task", prompt="User thread", cwd=str(self.workdir))
        sid = self.manager.wait_runs([user["run_id"]], timeout=10)["session_id"]
        self.manager.save_workbench_config({"enabled": False})
        args = {"run_id": user["run_id"], "prompt": "Not yours", "request_id": "model"}
        rejection = self._runtime_tool("reply_codex_task", **args)
        self.assertEqual(rejection["reason_code"], "user_thread_forbidden")
        self.assertIn("error", self._call_tool_raw(252, "reply_codex_task", {**args, "conversation_id": "forged"}))
        self.assertEqual(self._runtime_tool("start_codex_task", prompt="Not yours", session_id=sid)["reason_code"], "user_thread_forbidden")
        self.assertIn("error", self._call_tool_raw(252, "start_codex_task", {"prompt": "unowned", "session_id": "--last"}))
        unowned = self._runtime_tool("start_codex_task", prompt="unowned", session_id="018f11a0-1234-7654-8000-000000000001")
        self.assertEqual(unowned["reason_code"], "session_scope_mismatch")
        follow = self._runtime_tool("send_followup", run_id=user["run_id"], prompt="User follow-up", request_id="user-req")
        self.assertTrue(follow["ok"], follow)
        self.assertEqual(follow["origin"], "user")

    def test_trusted_thread_owner_is_not_model_supplied_and_missing_scope_fails_closed(self) -> None:
        scope = {"ANTIGRAVITY_CONVERSATION_ID": "conv-b"}
        with mock.patch.dict(os.environ, scope):
            root = self._completed_runtime_run(conversation_id="conv-a")
            old = self._completed_runtime_run(conversation_id="legacy-display")
        path = self.data_dir / "thread-groups.json"
        groups = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(groups[root["run_id"]]["trusted_owner_session_id"], "conv-b")
        self.assertEqual(root["parent_session_id"], "conv-a")
        groups[old["run_id"]].pop("trusted_owner_session_id")
        path.write_text(json.dumps(groups), encoding="utf-8")

        def model_replies(run, host):
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": host}):
                return (
                    self._runtime_tool("reply_codex_task", run_id=run["run_id"], prompt="continue", request_id="reply"),
                    self._runtime_tool("start_codex_task", session_id=run["session_id"], prompt="continue"),
                )

        for run, host in ((root, ""), (root, "conv-a"), (old, "conv-b")):
            with self.subTest(run=run["run_id"], host=host):
                self.assertEqual([res["reason_code"] for res in model_replies(run, host)], ["session_scope_mismatch"] * 2)
        with mock.patch.dict(os.environ, scope):
            reply = self._runtime_tool("start_codex_task", session_id=root["session_id"], prompt="same owner")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["parent_session_id"], "conv-a")
        self.manager.wait_runs([reply["run_id"]], timeout=10)

    def test_reply_token_without_host_scope_is_thread_bound_and_never_persisted(self) -> None:
        import hashlib
        import sidecar_server

        def launch(scope=None):
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": scope or ""}):
                result = self._call_tool_raw(1, "start_codex_task", {"cwd": str(self.workdir), "prompt": "Root"})["result"]
            payload = result["structuredContent"]
            self.assertRegex(payload["reply_token"], r"^[A-Za-z0-9_-]{32}$")
            self.assertIn(f"Reply token: {payload['reply_token']}", result["content"][0]["text"])
            return {**self.manager.wait_runs([payload["run_id"]], timeout=10), "reply_token": payload["reply_token"]}

        root, other = launch(), launch("trusted")
        token, other_token = root["reply_token"], other["reply_token"]
        self.assertNotEqual(token, other_token)
        args = dict(run_id=root["run_id"], prompt="Next turn", request_id="reply")
        for invalid in ({}, {"reply_token": other_token}, {"reply_token": "test"}):
            self.assertEqual(self._runtime_tool("reply_codex_task", **args, **invalid)["reason_code"], "session_scope_mismatch")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "different"}):
            wrong = {**args, "run_id": other["run_id"], "reply_token": other_token}
            self.assertEqual(self._runtime_tool("reply_codex_task", **wrong)["reason_code"], "session_scope_mismatch")
            self.assertEqual(self._runtime_tool("start_codex_task", session_id=other["session_id"],
                                               prompt="No", reply_token=other_token)["reason_code"], "session_scope_mismatch")
        first = self._runtime_tool("reply_codex_task", **args, reply_token=token)
        self.assertEqual(first["turn_index"], 2)
        self.assertNotIn("reply_token", first)
        self.manager.wait_runs([first["run_id"]], timeout=10)
        next_turn = self._runtime_tool("start_codex_task", session_id=root["session_id"], prompt="Continue", reply_token=token)
        self.assertEqual(next_turn["turn_index"], 3)
        self.assertNotIn("reply_token", next_turn)
        self.manager.wait_runs([next_turn["run_id"]], timeout=10)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        groups_path = self.data_dir / "thread-groups.json"
        groups = json.loads(groups_path.read_text(encoding="utf-8"))
        self.assertEqual(groups[root["run_id"]]["reply_token_hash"], digest)
        self.assertEqual(groups[root["run_id"]]["turn_count"], 3)
        for value in (self._runtime_tool("list_runs"), self._runtime_tool("get_history"),
                      sidecar_server.snapshot(self.data_dir, None, False)):
            self.assertNotIn("reply_token", json.dumps(value))
        for file in self.data_dir.rglob("*"):
            if file.is_file():
                contents = file.read_bytes()
                self.assertNotIn(token.encode(), contents, file)
                self.assertNotIn(other_token.encode(), contents, file)
                if file != groups_path:
                    self.assertNotIn(digest.encode(), contents, file)

    def test_user_oauth_persistence_fallback_and_workbench_metadata(self) -> None:
        (self.codex_home / "config.toml").write_text('model = "demo"\n', encoding="utf-8")
        (self.codex_home / "auth.json").write_text('{"auth_mode":"chatgpt","tokens":{"access_token":"fake-oauth"}}', encoding="utf-8")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "", "CODEX_API_KEY": ""}):
            run = self._runtime_tool("start_user_task", cwd=str(self.workdir), prompt="Direct OAuth")
            self.assertEqual(run["persist_requested"], "auto")
            self.assertFalse(run["persist"])
            self.assertEqual(run["codex_home_mode"], "temporary")
            self.assertIn("auth.json", run["persist_fallback_reason"])
            self.assertTrue(any("running as temporary session" in message for message in run["warnings"]))
            self.manager.wait_runs([run["run_id"]], timeout=10)
            error = self._call_tool_raw(12, "start_codex_task", {"cwd": str(self.workdir), "prompt": "Strict", "persist": True})
            self.assertIn("Cannot use persist=True", error["error"]["message"])
            for tool in ("open_codex_panel", "list_runs", "get_workbench_config"):
                payload = self._runtime_tool(tool)
                self.assertEqual(payload["subagent_storage_mode"], "private")
                self.assertIs(payload["private_persist_eligible"], False)
                self.assertIn("auth.json", payload["private_persist_reason"])
        self.manager.save_workbench_config({"defaults": {"config_mode": "inherit"}, "mapping": {"subagent_storage_mode": "shared"}})
        payload = self._runtime_tool("get_workbench_config")
        self.assertEqual(payload["subagent_storage_mode"], "shared")
        self.assertIs(payload["private_persist_eligible"], False)
        self.assertIn("requires config_mode", payload["private_persist_reason"])

    def test_workbench_reports_loaded_server_separately_from_disk(self) -> None:
        installed = self.root / "agy-codex"
        installed.mkdir()
        (installed / "plugin.json").write_text('{"version":"2.0.0"}', encoding="utf-8")
        (installed / ".agy-codex-install.json").write_text(json.dumps({"product": "agy-codex", "commitSha": "b" * 40}), encoding="utf-8")
        with (mock.patch.object(mcp_server, "PLUGIN_ROOT", installed), mock.patch.object(mcp_server, "STARTUP_COMMIT", "a" * 40)):
            for name in ("open_codex_panel", "list_runs", "get_workbench_config", "get_update_status"):
                with self.subTest(name=name):
                    payload = self._runtime_tool(name)
                    self.assertEqual((payload["server_version"], payload["server_commit"]), ("1.8.0", "a" * 40))
                    self.assertEqual((payload["disk_version"], payload["disk_commit"]), ("2.0.0", "b" * 40))

    def test_actual_mcp_access_override_changes_frozen_policy_without_plaintext(self) -> None:
        cfg = self.codex_home / "config.toml"
        original = cfg.read_text(encoding="utf-8")
        mcp = ('\n[mcp_servers.safety]\ncommand = "external-mcp"\n[mcp_servers.safety.env]\n'
               'ACCESS_MODE = "readonly"\nSYNTHETIC_TOKEN = "do-not-persist-mcp-key"\n')
        self.manager.save_workbench_config({"mapping": {"forwarded_mcp_servers": ["safety"]}})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "owner"}):
            for mode in ("isolated", "inherit"):
                with self.subTest(config_mode=mode):
                    if mode == "inherit":
                        self.manager.save_workbench_config({"mapping": {"subagent_storage_mode": "shared"}})
                    cfg.write_text(original + mcp, encoding="utf-8", newline="\n")
                    run = self._completed_runtime_run(config_mode=mode, persist=True)
                    base = self.manager.runs_dir / run["run_id"]
                    for file in (base / "state.json", base / "launch-spec.json"):
                        text = file.read_text(encoding="utf-8")
                        for value in ("raw_overrides", "do-not-persist-mcp-key", "readonly"):
                            self.assertNotIn(value, text)
                    cfg.write_text(original + mcp.replace('"readonly"', '"write"'), encoding="utf-8", newline="\n")
                    reply = self._runtime_tool("reply_codex_task", run_id=run["run_id"], prompt="follow up", request_id="policy")
                    retry = self._runtime_tool("retry_run", run_id=run["run_id"], request_id="retry-policy", allow_in_place=True)
                    self.assertEqual((reply["reason_code"], retry["reason_code"]), ("policy_changed", "policy_changed"))

    def test_interrupted_registration_keeps_original_head_and_replay_never_fakes_success(self) -> None:
        root = self._completed_runtime_run()
        rid = root["run_id"]
        groups_path = self.manager._groups_path

        def crash_after_registration(_thread):
            groups = json.loads(groups_path.read_text(encoding="utf-8"))
            next_run = self.manager.runs_dir / groups[rid]["head_run_id"]
            self.assertNotEqual(next_run.name, rid)
            for name in ("state.json", "launch-spec.json", "prompt.txt"):
                self.assertTrue((next_run / name).is_file())
            raise KeyboardInterrupt("simulated process interruption")

        with (mock.patch.object(threading.Thread, "start", autospec=True, side_effect=crash_after_registration),
              self.assertRaises(KeyboardInterrupt)):
            self.manager.send_followup(rid, "reply text", request_id="crash")
        fresh = mcp_server.RunManager(self.data_dir, self.codex_home)
        self.addCleanup(fresh.shutdown)
        with fresh._locked_groups() as groups:
            self.assertEqual(groups[rid]["head_run_id"], rid)
            self.assertNotIn("crash", groups[rid]["request_ids"])
            for offset, reason in ((0, "launch_failed"), (90000, "expired")):
                groups[rid]["request_ids"][reason] = {
                    "run_id": "20260101-000000-missing", "created_at": time.time() - offset,
                    "payload_hash": fresh._hash_payload(["reply", rid, "reply text", []]),
                }
            fresh._write_groups(groups)
        for reason in ("launch_failed", "expired"):
            result = fresh.send_followup(rid, "reply text", request_id=reason)
            self.assertEqual((result["ok"], result["reason_code"]), (False, reason))
        reply = fresh.send_followup(rid, "reply text", request_id="crash")
        self.assertTrue(reply["ok"], reply)
        fresh.wait_runs([reply["run_id"]], timeout=10)

    def test_reply_optimistic_lock_is_cross_process(self) -> None:
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "race-owner"}):
            root = self._completed_runtime_run(mode="write")
        gate = self.root / "go"
        program = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from mcp_server import RunManager
run_id, data, home, gate = sys.argv[2:]
manager = RunManager(Path(data), Path(home))
try:
    deadline = time.monotonic() + 10
    while not Path(gate).is_file():
        if time.monotonic() > deadline:
            raise RuntimeError("test gate not opened")
        time.sleep(.01)
    reply = manager.reply_run(run_id, "same request in separate servers", "race-request")
    if reply["ok"]:
        manager.wait_runs([reply["run_id"]], timeout=10)
    print(json.dumps({k: reply.get(k) for k in ("ok", "run_id", "replayed", "turn_index")}))
finally:
    manager.shutdown()
"""
        argv = [sys.executable, "-B", "-c", program, str(SERVER_DIR), root["run_id"], str(self.data_dir),
                str(self.codex_home), str(gate)]
        results = []
        env = {**os.environ, "ANTIGRAVITY_CONVERSATION_ID": "race-owner"}
        with (subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as first,
              subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as second):
            gate.touch()
            for child in (first, second):
                stdout, stderr = child.communicate(timeout=15)
                self.assertEqual(child.returncode, 0, stderr)
                results.append(json.loads(stdout))
        self.assertTrue(all(result["ok"] and result["turn_index"] == 2 for result in results), results)
        self.assertEqual(len({result["run_id"] for result in results}), 1)
        self.assertEqual(sum(bool(result["replayed"]) for result in results), 1)
        registry = json.loads((self.data_dir / "thread-groups.json").read_text(encoding="utf-8"))
        self.assertEqual(registry[root["run_id"]]["turns"], [root["run_id"], results[0]["run_id"]])

    def test_reply_launch_failure_rolls_back_request_and_keeps_original_worktree(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base"]):
            result = codex_run.run_git(self.workdir, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        root = self._completed_runtime_run(worktree="resume-tree")
        run_id, tree = root["run_id"], Path(root["cwd"])
        previous_popen = subprocess.Popen

        def cannot_launch(args, *rest, **kwargs):
            if "resume" in args and "-o" in args:
                raise OSError("simulated CLI spawn failure")
            return previous_popen(args, *rest, **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=cannot_launch):
            failure = self.manager.send_followup(run_id, "try again", request_id="same-request")
        self.assertEqual(failure["reason_code"], "launch_failed")
        self.assertTrue(tree.is_dir())
        groups = json.loads((self.data_dir / "thread-groups.json").read_text(encoding="utf-8"))
        self.assertEqual(groups[run_id]["head_run_id"], run_id)
        self.assertNotIn("same-request", groups[run_id]["request_ids"])
        with mock.patch.object(self.manager, "_read_launch_spec", return_value=None):
            self.assertEqual(self.manager.send_followup(run_id, "try again", request_id="same-request")["reason_code"], "expired")
        reply = self.manager.send_followup(run_id, "try again", request_id="same-request")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["cwd"], root["cwd"])
        self.assertEqual(reply["turn_index"], 2)
        self.manager.wait_runs([reply["run_id"]], timeout=10)
        result = codex_run.run_git(tree, ["switch", "--detach", "HEAD"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.manager.send_followup(reply["run_id"], "branch changed", request_id="third")["reason_code"], "worktree_missing")

    def test_retry_worktree_and_clone_contract(self) -> None:
        prompt = "Original editable prompt: " + "long input " * 30
        (self.workdir / "docs").mkdir()
        (self.workdir / "docs" / "design.md").write_text("Design fixture", encoding="utf-8")
        first = self._completed_runtime_run(prompt=prompt, context_files=["docs/design.md"],
                                            acceptance_criteria=["keep full contract"], non_goals=["no unrelated edits"])
        rid = first["run_id"]
        blocked = self._runtime_tool("retry_run", run_id=rid, request_id="non-git")
        self.assertEqual(blocked["reason_code"], "non_git_write_retry_requires_clone")
        self.assertIn("dispatch a new task from the main conversation or enable allow_in_place", blocked["error"])
        clone = self._runtime_tool("get_clone_draft", run_id=rid)["draft"]
        self.assertEqual((clone["prompt"], clone["context_files"], clone["acceptance_criteria"], clone["non_goals"]),
                         (prompt, ["docs/design.md"], ["keep full contract"], ["no unrelated edits"]))
        self.assertEqual(clone["cloned_from_run_id"], rid)
        new = self._runtime_tool("start_user_task", **clone)
        self.assertEqual(new["cloned_from_run_id"], rid)
        in_place = self._runtime_tool("retry_run", run_id=rid, request_id="yes-gitless", allow_in_place=True)
        self.assertEqual((in_place["cwd"], in_place["retry_of_run_id"], in_place["turn_index"]), (str(self.workdir.resolve()), rid, 2))
        self.assertEqual(self._runtime_tool("retry_run", run_id=rid, request_id="yes-gitless", allow_in_place=True)["run_id"],
                         in_place["run_id"])
        self.manager.wait_runs([in_place["run_id"], new["run_id"]], timeout=10)
        records = {entry["run_id"]: entry for entry in mcp_server.codex_telemetry.read_ledger_records(self.data_dir)}
        self.assertEqual(records[in_place["run_id"]]["retry_of_run_id"], rid)
        self.assertEqual(records[new["run_id"]]["cloned_from_run_id"], rid)
        read_only = self._completed_runtime_run(mode="read-only")
        retry_read = self._runtime_tool("retry_run", run_id=read_only["run_id"], request_id="readonly", worktree="ignored")
        self.assertEqual((retry_read["cwd"], retry_read["worktree"]), (str(self.workdir.resolve()), None))
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            return
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base"]):
            result = codex_run.run_git(self.workdir, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        original = self._completed_runtime_run(worktree="original-tree")
        retry = self._runtime_tool("retry_run", run_id=original["run_id"], request_id="git", worktree="new-tree")
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(retry["worktree"]["branch"], "codex/new-tree")
        self.assertNotEqual(retry["cwd"], original["cwd"])
        done = self.manager.wait_runs([retry["run_id"]], timeout=10)
        self.assertNotEqual(done["session_id"], original["session_id"])
        self.assertEqual(self._runtime_tool("list_runs")["groups"][0]["head_run_id"], done["run_id"])

    def test_retry_does_not_reuse_or_fork_a_worktree_on_another_branch(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com",
                                 "commit", "--allow-empty", "-m", "base"]):
            result = codex_run.run_git(self.workdir, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        for mode in ("read-only", "write"):
            with self.subTest(mode=mode):
                root = self._completed_runtime_run(mode=mode, worktree=f"old-{mode}")
                tree = Path(root["cwd"])
                result = codex_run.run_git(tree, ["checkout", "-b", f"other-{mode}"])
                self.assertEqual(result.returncode, 0, result.stderr)
                with mock.patch.object(codex_run, "create_isolated_worktree") as create:
                    reply = self.manager.retry_run(root["run_id"], "retry-tree")
                self.assertEqual(reply["reason_code"], "worktree_missing")
                create.assert_not_called()

    def test_disk_turn_index_must_be_positive_int(self) -> None:
        for index, raw in enumerate((False, 0, -1, "<div>", 2.0, None, 3)):
            run_id = f"20260101-000000-turn{index}"
            path = self.manager._state_path(run_id)
            path.parent.mkdir()
            path.write_text(json.dumps({"status": "done", "turn_index": raw}), encoding="utf-8")
            self.assertEqual(self.manager._get_summary(run_id)["turn_index"], 3 if raw == 3 else 1)

    def _init_review_repo(self) -> str:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git not installed")

        def git(*args):
            result = codex_run.run_git(self.workdir, list(args))
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        git("init", "-q")
        (self.workdir / "working.txt").write_text("tracked baseline", encoding="utf-8")
        git("add", "working.txt")
        tree = git("write-tree")
        oid = git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit-tree", tree, "-m", "fixture")
        git("update-ref", "HEAD", oid)
        git("update-ref", "refs/heads/review-base", oid)
        return oid

    def test_exec_fork_uses_owned_read_only_recorded_clean_head(self):
        oid = self._init_review_repo()
        request = {"cwd": str(self.workdir), "mode": "read-only", "prompt": "Inspect the fixed Git baseline."}
        source = self.server._call_tool("start_codex_task", request)["structuredContent"]
        run_id = source["run_id"]
        completed = self.manager.wait_runs([run_id], timeout=5)
        self.assertEqual(completed["status"], "done")
        self.assertEqual(self.manager._read_launch_spec(run_id)["git_head_oid"], oid)
        fork = {**request, "fork_from_run_id": run_id, "reply_token": source["reply_token"]}
        with self.assertRaisesRegex(ValueError, "fork_scope_mismatch"):
            self.server._call_tool("start_codex_task", {**fork, "reply_token": "wrong"})
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.server._call_tool("start_codex_task", {**fork, "mode": "write"})
        with self.assertRaisesRegex(ValueError, "cannot be combined with session_id"):
            self.server._call_tool("start_codex_task", {**fork, "session_id": completed["session_id"]})
        dirt = self.workdir / "untracked.txt"
        dirt.write_text("dirty", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "fork_dirty_baseline"):
            self.server._call_tool("start_codex_task", fork)
        dirt.unlink()
        result = self.server._call_tool("start_codex_task", fork)["structuredContent"]
        self.assertEqual(result["forked_from_run_id"], run_id)
        finished = self.manager.wait_runs([result["run_id"]], timeout=5)
        self.assertEqual(finished["status"], "done")
        self.assertNotEqual(finished["session_id"], completed["session_id"])
        argv = json.loads(self.manager._run_file(result["run_id"], "worker-argv.json").read_text(encoding="utf-8"))["args"]
        self.assertEqual(argv[-3:], ["fork", completed["session_id"], "-"])
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        unavailable = self.server._call_tool("steer_codex_task", {"run_id": run_id, "expected_turn_id": "t",
            "expected_control_seq": 0, "request_id": "exec-is-not-live", "prompt": "more", "reply_token": source["reply_token"]})
        self.assertEqual(unavailable["structuredContent"]["reason_code"], "steer_unavailable")

    def test_managed_start_steer_wait_answer_fork_and_interrupt(self):
        from tests.test_runtime_broker import FAKE, eventually, wire
        from runtime_broker import RuntimeBroker, RuntimeBrokerClient, RuntimeBrokerServer
        from sidecar_server import SidecarHTTPServer

        self._init_review_repo()
        broker = RuntimeBroker(self.data_dir)
        with RuntimeBrokerServer(self.data_dir, broker=broker):
            self.manager.broker = RuntimeBrokerClient(self.data_dir)
            actual_launch = broker.start_managed_turn

            def fake_launch(group_id, **kwargs):
                return actual_launch(group_id, **{**kwargs, "cmd": [sys.executable, "-u", "-c", FAKE, str(self.root)]})

            fake_patch = mock.patch.object(broker, "start_managed_turn", side_effect=fake_launch)
            fake_patch.start()
            self.addCleanup(fake_patch.stop)
            def call(name, **args):
                return self.server._call_tool(name, args)["structuredContent"]

            new = {"cwd": str(self.workdir), "mode": "read-only", "prompt": "Inspect this baseline.", "context_files": ["working.txt"]}
            started = call("start_codex_task", **new)
            self.assertTrue(started["can_steer_live"])
            self.assertEqual(started["transport_state"], "attached")
            with SidecarHTTPServer(0, "test-token", self.data_dir, broker=self.manager.broker):
                self.assertTrue(broker.ui_attached)
            self.assertFalse(broker.ui_attached)
            self.assertEqual(broker.get_run(started["run_id"])["status"], "running")
            run, turn, token = started["run_id"], started["active_turn_id"], started["reply_token"]
            base = {"run_id": run, "expected_turn_id": turn, "expected_control_seq": 0, "request_id": "steer-1"}
            denied = call("steer_codex_task", **base, prompt="wrong conversation")
            self.assertEqual(denied["reason_code"], "session_scope_mismatch")
            with self.assertRaisesRegex(ValueError, "either prompt"):
                call("steer_codex_task", **base, answer={"question_id": "q", "answer_text": "x"}, context_files=[])
            response = self.server.handle_request({"jsonrpc": "2.0", "id": 88, "method": "tools/call",
                                                   "params": {"name": "steer_run", "arguments": {**base, "prompt": "spoof"}}})
            self.assertIn("error", response)
            accepted = call("steer_run", **base, prompt="from the human sk-secret-steer-99999999", context_files=["working.txt"])
            self.assertEqual((accepted["actor"], accepted["disposition"]), ("user", "accepted"))
            control = call("get_codex_task_status", run_id=run, after_control_seq={run: 0}, reply_token=token)
            self.assertEqual(control["wake_reason"], "control_changed")
            self.assertEqual(control["control_events"][run][0]["actor"], "user")
            self.assertEqual(control["control_events"][run][0]["run_id"], run)
            self.assertIn("from the human", control["control_events"][run][0].get("prompt_preview", ""))
            self.assertNotIn("sk-secret-steer-99999999", repr(control["control_events"]))
            hidden = call("get_codex_task_status", run_id=run, after_control_seq={run: 0})
            self.assertEqual(hidden["control_events"], {})
            self.assertNotIn("active_turn_id", hidden["runs"][0])

            peer = broker._run(run).client
            peer.request("test/question", {})
            wait = call("wait_codex_task", run_id=run, after_control_seq={run: accepted["control_seq"]}, timeout=2, reply_token=token)
            self.assertEqual(wait["wake_reason"], "question_pending")
            self.assertEqual(wait["pending_question"]["question_id"], "q1")
            answer = {"question_id": "q1", "answer_text": "Use the first option."}
            delivered = call("steer_codex_task", **{**base, "expected_control_seq": wait["control_seq"], "request_id": "answer-1"},
                             answer=answer, reply_token=token)
            self.assertEqual(delivered["disposition"], "accepted")
            final = {"status": "done", "summary": "Managed summary", "changed_files": [], "verification": [], "risks": [], "next_steps": []}
            peer.request("test/complete", {"final": json.dumps(final)})
            terminal = call("wait_codex_task", run_id=run, timeout=2, reply_token=token)
            self.assertEqual(terminal["result"], final)
            self.assertNotIn("wake_reason", terminal)
            self.assertEqual(terminal["reverse_handoff"]["source"], "unknown")
            fork = call("start_codex_task", **new, fork_from_run_id=run, reply_token=token)
            self.assertEqual(fork["forked_from_run_id"], run)
            self.assertEqual(wire(self.root, "thread/fork")[0]["params"]["lastTurnId"], turn)
            stopped = call("stop_codex_task", run_id=fork["run_id"], reply_token=fork["reply_token"])
            self.assertEqual(stopped["status"], "interrupting")
            self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)
            broker._run(fork["run_id"]).client.request("test/complete", {"status": "interrupted"})
            eventually(lambda: broker.get_run(fork["run_id"])["status"] == "cancelled")

    def test_native_review_target_validation_and_mutual_exclusion(self) -> None:
        cwd = str(self.workdir)
        rejected = self._call_tool_raw(501, "start_codex_task", {"cwd": cwd, "review_target": {"kind": "uncommitted"}})
        self.assertIn("Git worktree", rejected["error"]["message"])
        oid = self._init_review_repo()
        for invalid in ({"kind": "uncommitted", "sha": oid}, {"kind": "base"}, {"kind": []},
                        {"kind": "base", "ref": "-evil"}, {"kind": "base", "ref": "HEAD\n"},
                        {"kind": "commit", "sha": "missing"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                codex_run.validate_review_target(self.workdir, invalid)
        for key, value in ({"prompt": "custom", "preset": "review", "mode": "write", "add_dir": [],
                            "session_id": "01234567-89ab-cdef-0123-456789abcdef"}).items():
            with self.subTest(key=key):
                rejected = self._call_tool_raw(502, "start_codex_task", {"cwd": cwd, key: value,
                                                                       "review_target": {"kind": "uncommitted"}})
                self.assertIn("mutually exclusive", rejected["error"]["message"])
        self.assertIn("error", self._call_tool_raw(503, "start_codex_task", {"cwd": cwd}))
        # The same porcelain status must not mask a content-only mutation.
        (self.workdir / "working.txt").write_text("edited before review", encoding="utf-8")
        for target, flags, verdict, changed in (
            ({"kind": "uncommitted"}, ["--uncommitted"], "findings", True),
            ({"kind": "base", "ref": "review-base"}, ["--base", "review-base"], "no_findings", False),
            ({"kind": "commit", "sha": oid}, ["--commit", oid], "inconclusive", False),
        ):
            with self.subTest(target=target):
                start = self._runtime_tool("start_codex_task", cwd=cwd, review_target=target, persist=False)
                argv_path = Path(start["output_file"]).with_name("worker-argv.json")
                result = self.manager.wait_runs([start["run_id"]], timeout=10)
                review = result["review_result"]
                self.assertEqual(result["result"], review)
                self.assertEqual((review["kind"], review["verdict"], review["target_changed"]), ("review", verdict, changed))
                self.assertEqual(review["target"]["base_oid"], oid)
                self.assertEqual(Path(review["target"]["repo_root"]), self.workdir.resolve())
                self.assertFalse(result["can_resume_next_turn"])
                argv = json.loads(argv_path.read_text(encoding="utf-8"))["args"]
                self.assertEqual(argv[argv.index("review") + 1:], flags)
                self.assertIn("--ignore-user-config", argv)
                self.assertIn("features.browser_use=false", argv)

    def test_strict_terminal_recovery_and_authorization_on_status_wait_and_panel(self) -> None:
        start = self._runtime_tool("start_codex_task", prompt="STILL_INVESTIGATING", cwd=str(self.workdir), mode="read-only")
        rid, token = start["run_id"], start["reply_token"]
        response = self._call_tool_raw(504, "wait_codex_task", {"run_id": rid, "timeout": 10, "reply_token": token})["result"]
        result = response["structuredContent"]
        self.assertEqual((result["status"], result["exit_code"], result["result"]), ("error", 0, None))
        self.assertEqual(result["diagnostic_output"], "Still investigating.")
        self.assertEqual(result["handoff_failure_reason"], "missing_structured_handoff")
        self.assertTrue(result["session_id_seen"])
        self.assertTrue(result["can_resume_next_turn"])
        self.assertFalse(result["can_steer_live"])
        self.assertEqual(result["next_action"], "reply")
        self.assertIn("reply_codex_task", response["content"][0]["text"])
        fresh = mcp_server.RunManager(self.data_dir, self.codex_home)
        self.addCleanup(fresh.shutdown)
        self.assertTrue(fresh._get_summary(rid)["can_resume_next_turn"])
        self.assertTrue(next(r for r in fresh.list_runs() if r["run_id"] == rid)["can_resume_next_turn"])
        panel = self._runtime_tool("open_codex_panel", run_id=rid, reply_token=token)
        self.assertTrue(panel["runs"][0]["can_resume_next_turn"])
        unauthorized = self._runtime_tool("get_codex_task_status", run_id=rid)["runs"][0]
        self.assertEqual((unauthorized["session_id"], unauthorized["next_action"], unauthorized["persist_requested"],
                          unauthorized["can_resume_next_turn"], unauthorized["expires_at"]), (None, "none", None, False, None))
        denied = self._runtime_tool("reply_codex_task", run_id=rid, prompt="Continue", request_id="denied")
        self.assertEqual((denied["next_action"], denied["session_id_seen"], denied["thread_group_id"]), ("none", False, None))
        reply = self._runtime_tool("reply_codex_task", run_id=rid, prompt="Continue", request_id="resume", reply_token=token)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["session_id"], result["session_id"])
        self.assertEqual(reply["next_action"], "wait")
        self.assertFalse(reply["can_resume_next_turn"])
        self.assertEqual(self.manager.wait_runs([reply["run_id"]], timeout=10)["status"], "done")
        self.assertFalse(fresh._get_summary(rid)["can_resume_next_turn"])

    def test_forward_batches_and_observed_worktree_artifact(self) -> None:
        oid = self._init_review_repo()
        image = self.workdir / "diagram.png"
        first_bytes = b"\x89PNG\r\n\x1a\noriginal"
        image.write_bytes(first_bytes)
        reference = self.root / "reference.md"
        reference.write_text("trusted registration, untrusted reference contents", encoding="utf-8")
        self.manager.artifact_registry["reference"] = reference
        start = self._runtime_tool("start_codex_task", prompt="WRITE_WORKTREE_OUTPUT", cwd=str(self.workdir),
                                   worktree="observed-tree", images=[image.name], context_files=["artifact:reference"])
        rid = start["run_id"]
        result = self.manager.wait_runs([rid], timeout=10)
        self.assertEqual(result["worktree"]["base_oid"], oid)
        reverse = result["reverse_handoff"]
        self.assertEqual((reverse["source"], reverse["artifact_ref"], reverse["truncated"]),
                         ("observed_git", "artifacts/diff.patch", False))
        self.assertEqual(set(reverse["observed_files"]), {"working.txt", "untracked.txt"})
        root_dir = self.manager.runs_dir / rid
        patch = (root_dir / reverse["artifact_ref"]).read_text(encoding="utf-8")
        self.assertIn("tracked edit", patch)
        self.assertIn("untracked.txt", patch)
        self.assertIn("artifact_ref=artifacts/diff.patch", mcp_server.format_wait_or_status_brief(result))
        self.assertIn("untrusted reference contents", (root_dir / "prompt.txt").read_text(encoding="utf-8"))
        followup_image = Path(start["cwd"]) / image.name
        next_bytes = b"\x89PNG\r\n\x1a\nnew contents"
        followup_image.write_bytes(next_bytes)
        followup = self._runtime_tool("reply_codex_task", run_id=rid, request_id="batch2", reply_token=start["reply_token"],
                                      prompt="Inspect second batch", images=[image.name])
        self.assertTrue(followup["ok"], followup)
        self.assertEqual((followup["handoff_batch_seq"], followup["handoff_run_bytes"]), (2, len(first_bytes) + len(next_bytes)))
        self.assertEqual((root_dir / "handoff" / "001" / "img_01.png").read_bytes(), first_bytes)
        next_dir = self.manager.runs_dir / followup["run_id"]
        self.assertEqual((next_dir / "handoff" / "002" / "img_01.png").read_bytes(), next_bytes)
        self.assertEqual(self.manager.wait_runs([followup["run_id"]], timeout=10)["status"], "done")

    def test_private_home_prune_keeps_failed_cleanup_references_for_retry(self) -> None:
        now = time.time()
        older = now - 25 * 3600
        home_id = "relay-fixture"
        home, _ = mcp_server.codex_catalog.ensure_private_codex_home_with_receipt(
            self.data_dir, self.codex_home, home_id=home_id,
        )
        sessions = home / "sessions"
        sessions.mkdir()
        ids = ("01234567-89ab-cdef-0123-456789abcdef", "11111111-aaaa-bbbb-cccc-0123456789ab")
        rollouts = []
        for run_id, sid in zip(("first-turn", "second-turn"), ids):
            self._write_lifecycle_state(run_id, status="done", finished_at=older, started_at=older - 1,
                                        persist=True, codex_home_mode="private", home_id=home_id, session_id=sid)
            path = sessions / f"rollout-{sid}.jsonl"
            path.write_text("fixture", encoding="utf-8")
            rollouts.append(path)
        self.manager._write_groups({"expired-group": {"turns": ["first-turn", "second-turn"],
            "head_run_id": "second-turn", "status": "done", "session_id": ids[-1], "home_id": home_id,
            "codex_home_mode": "private", "finished_at": older}})
        with mock.patch.object(mcp_server.codex_telemetry, "_unlink_verified_rollout",
                               side_effect=PermissionError("locked rollout")):
            with self.assertLogs(mcp_server.__name__, level="WARNING"):
                self.manager._maybe_prune_expired(force=True)
        self.assertEqual(len(self.manager.last_private_home_prune["errors"]), 2)
        self.assertIn("expired-group", self.manager._read_groups())
        self.assertTrue(all(path.is_file() for path in rollouts))
        self.manager._maybe_prune_expired(force=True)
        pruned = self.manager.last_private_home_prune["pruned_sessions"]
        self.assertEqual({(item["home_id"], item["session_id"]) for item in pruned}, {(home_id, sid) for sid in ids})
        self.assertFalse(any(path.exists() for path in rollouts))
        self.assertEqual(self.manager._read_groups(), {})

    def test_wait_only_completes_for_known_terminal_statuses(self) -> None:
        starts = {"run_id": "a", "status": "starting"}
        done = {"run_id": "b", "status": "done"}
        with mock.patch.object(self.manager, "_get_summary", side_effect=[starts, done]):
            result = self.manager.wait_runs(["a", "b"], wait_mode="any", timeout=1)
        self.assertEqual(result["finished_ids"], ["b"])
        self.assertEqual(result["still_running_ids"], ["a"])

    def test_progress_tool_resource_and_layout_sidecar_gate(self) -> None:
        run = self._completed_runtime_run(mode="read-only")
        with mock.patch.object(mcp_server.codex_catalog, "read_install_receipt", return_value={"uiLayout": "sidecar-capsule"}):
            response = self.server.handle_request({"jsonrpc": "2.0", "id": 254, "method": "tools/list"})
        tools = {tool["name"]: tool for tool in response["result"]["tools"]}
        self.assertEqual(tools["show_codex_progress"]["_meta"], {"ui": {"resourceUri": mcp_server.PROGRESS_URI}})
        self.assertEqual(tools["get_progress_snapshot"]["_meta"], {"ui": {"visibility": ["app"]}})
        self.assertEqual([e["type"] for e in tools["open_codex_panel"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]], ["global"])
        self.assertEqual(set(tools["reply_codex_task"]["inputSchema"]["properties"]), {"run_id", "prompt", "request_id", "images", "reply_token", "context_files"})
        self.assertFalse(tools["reply_codex_task"]["inputSchema"]["additionalProperties"])
        self.assertEqual(tools["start_codex_task"]["inputSchema"]["properties"]["reply_token"]["type"], "string")
        for layout in ("mcp-only", "mcp-default"):
            with mock.patch.object(mcp_server.codex_catalog, "read_install_receipt", return_value={"uiLayout": layout}):
                response = self.server.handle_request({"jsonrpc": "2.0", "id": 254, "method": "tools/list"})
            panel = next(t for t in response["result"]["tools"] if t["name"] == "open_codex_panel")
            self.assertEqual([e["type"] for e in panel["_meta"]["com.google.antigravity/ui"]["entrypoints"]], ["aux_pane", "global"])
        with mock.patch.object(mcp_server, "load_progress_html", return_value="<!doctype html><title>Progress</title>"):
            response = self.server.handle_request({"jsonrpc": "2.0", "id": 255, "method": "resources/read",
                                                  "params": {"uri": mcp_server.PROGRESS_URI}})
        self.assertIn("Progress", response["result"]["contents"][0]["text"])
        for ready in (False, True):
            with mock.patch.object(mcp_server.codex_catalog, "check_sidecar_ready", return_value={"ready": ready}) as check:
                result = self._call_tool_raw(256, "show_codex_progress", {"run_ids": [run["run_id"]]})["result"]
            self.assertEqual("sidecar://agy-codex/workbench/" in result["content"][0]["text"], ready)
            check.assert_called_once_with(self.data_dir, pid_alive_fn=codex_run.is_pid_alive)

    def test_start_summary_has_sidecar_readiness_and_progress_first_note(self) -> None:
        for ready in (False, True):
            with mock.patch.object(mcp_server.codex_catalog, "check_sidecar_ready", return_value={"ready": ready}):
                result = self._call_tool_raw(257, "start_codex_task", {
                    "cwd": str(self.workdir), "mode": "read-only", "prompt": "dispatch",
                })["result"]
            summary, brief = result["structuredContent"], result["content"][0]["text"]
            self.assertIs(summary["sidecar_ready"], ready)
            self.assertLess(summary["note"].index("show_codex_progress"), summary["note"].index("open_codex_panel"))
            self.assertIn(summary["note"], brief)
            self.assertEqual("sidecar://agy-codex/workbench/" in brief, ready)
            self.assertEqual("[Open Agy Codex](sidecar://agy-codex/workbench/)" in brief, ready)
            self.assertEqual("dispatch progress update and your final user reply" in brief, ready)
            if "reply_token" in summary:
                self.assertIn("never put in prompts, files, or user replies", brief)
            self.manager.wait_runs([summary["run_id"]], timeout=10)

    def test_astra_rereview_unprobed_cli_cancel_flag_reap_and_unclaimed_updater_guard(self) -> None:
        # 1. When exec --help probe fails (probed=False), doctor must report codex_bin.ok=False
        #    and build_codex_command must refuse to launch.
        unprobed = {"probed": False, "version_ok": True, "version": "codex-cli 0.1", "flags": [], "resume_flags": []}
        with (
            mock.patch.object(codex_run, "find_codex_bin", return_value=str(self.fake_bin)),
            mock.patch.object(codex_run, "probe_cli_capabilities", return_value=unprobed),
        ):
            rep = codex_run.doctor_report(self.codex_home, self.data_dir)
            self.assertFalse(rep["checks"]["codex_bin"]["ok"])
            self.assertFalse(rep["checks"]["codex_bin"]["capabilities"]["default_run_supported"])
            with self.assertRaisesRegex(RuntimeError, "Unable to verify Codex CLI capabilities"):
                codex_run.build_codex_command(
                    str(self.fake_bin),
                    self.workdir,
                    self.root / "out.json",
                    codex_home=self.codex_home,
                    data_dir=self.data_dir,
                    check_git=False,
                )

        # 2. If another manager already wrote cancel.flag while our owner holds a live Popen,
        #    _cancel_live_run MUST still terminate the live Popen and mark in-memory status cancelled.
        run = self.manager.start_run(
            {"prompt": "SLEEP_LONG external cancel test", "cwd": str(self.workdir), "mode": "read-only"}
        )
        deadline = time.time() + 5
        while run.process is None and time.time() < deadline:
            time.sleep(0.02)
        self.assertIsNotNone(run.process)
        proc = run.process
        self.manager._write_cancel_flag(run.run_id, "Cancelled externally.", time.time())
        cancelled = self.manager._cancel_live_run(run)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(run.status, "cancelled")
        self.assertIsNotNone(proc.poll())
        run.worker.join(10)
        self.assertFalse(run.worker.is_alive())

        # 3. Unclaimed non-empty custom data dir must not be written by check_for_updates or get_update_status
        unknown_dir = self.root / "foreign_dir"
        (unknown_dir / "runs").mkdir(parents=True)
        (unknown_dir / "runs" / "foreign.txt").write_text("do not touch", encoding="utf-8")
        foreign_mgr = mcp_server.RunManager(unknown_dir, self.codex_home)
        foreign_server = mcp_server.McpServer(foreign_mgr)
        self.assertIsNotNone(foreign_server.manager.storage_error)
        chk = foreign_server.handle_request({
            "jsonrpc": "2.0", "id": 901, "method": "tools/call",
            "params": {"name": "check_for_updates", "arguments": {"force": False}},
        })["result"]["structuredContent"]
        self.assertFalse(chk["ok"])
        self.assertFalse((unknown_dir / "update-check.json").exists())
        self.assertFalse((unknown_dir / "update-lock.guard").exists())
        st = foreign_server.handle_request({
            "jsonrpc": "2.0", "id": 902, "method": "tools/call",
            "params": {"name": "get_update_status", "arguments": {}},
        })["result"]["structuredContent"]
        self.assertTrue(st["error"])
        self.assertFalse((unknown_dir / "update-lock.guard").exists())

    def test_astra_rereview_regressions_and_edge_hardening(self) -> None:
        # 1. Root Popen failure must remain visible and retryable (not hidden as launch_rolled_back)
        codex_run.probe_cli_capabilities(str(self.fake_bin))
        with mock.patch.object(mcp_server.subprocess, "Popen", side_effect=OSError("spawn failed")):
            root = self.manager.start_run({"prompt": "initial popen fail", "cwd": str(self.workdir), "mode": "read-only"})
        self.assertTrue(root.done_event.wait(10))
        self.assertFalse(root.launch_rolled_back)
        self.assertEqual(root.status, "error")
        visible_ids = [r["run_id"] for r in self.manager.list_runs(limit=20, include_closed=True)]
        self.assertIn(root.run_id, visible_ids)
        retried = self.manager.retry_run(root.run_id, request_id="retry-after-root-popen-fail")
        self.assertTrue(retried["ok"], retried)
        self.manager.wait_runs([retried["run_id"]], timeout=10)

        # 2. Absolute image path redacts relative-to-cwd forms in work_digest before ledger write
        abs_img = str(self.workdir / "sub" / "chart.png")
        redacted = mcp_server.RunManager._redact_attachment_paths(
            {"cwd": str(self.workdir), "images": [{"path": abs_img}], "work_digest": "See sub/chart.png and sub\\chart.png"},
            [abs_img],
        )
        self.assertNotIn("sub/chart.png", redacted["work_digest"])
        self.assertNotIn("sub\\chart.png", redacted["work_digest"])

        # 3. Local reparse point targeting UNC path is rejected before Path.resolve()
        fake_link = self.workdir / "link_to_net.png"
        fake_lstat = mock.Mock(st_mode=0o120777, st_file_attributes=0x400)
        orig_lstat = Path.lstat
        def fake_lstat_fn(path_self):
            if path_self == fake_link:
                return fake_lstat
            return orig_lstat(path_self)
        with mock.patch.object(Path, "lstat", fake_lstat_fn), \
             mock.patch.object(codex_run.os, "readlink", return_value=r"\\evil-server\share\leak.png"), \
             mock.patch.object(Path, "resolve", side_effect=AssertionError("resolve must not run before reparse check")):
            with self.assertRaisesRegex(ValueError, "network|UNC"):
                codex_run.validate_image_attachments([fake_link.name], self.workdir)

        # 4. Standalone CLI `resume` selects private CODEX_HOME consistently with `exec --persist`
        captured_homes: list[Path] = []
        def fake_run_codex(*args, **kwargs):
            captured_homes.append(Path(kwargs["codex_home"]).resolve())
            return {"ok": True, "status": "done", "session_id": "018f11a0-1234-7654-8000-000000000009"}
        import contextlib, io
        with mock.patch.object(codex_run, "run_codex", side_effect=fake_run_codex), \
             mock.patch.object(codex_run.tempfile, "gettempdir", return_value=str(self.root / "cli_tmp")), \
             mock.patch.object(sys, "argv", ["codex_run.py", "resume", "018f11a0-1234-7654-8000-000000000009",
                                             "--cwd", str(self.workdir), "--prompt", "follow up", "--quiet",
                                             "--log-dir", str(self.root / "cli-logs")]), \
             contextlib.redirect_stdout(io.StringIO()):
            rc = codex_run.main()
        self.assertEqual(rc, 0)
        self.assertEqual(captured_homes, [mcp_server.codex_catalog.get_private_codex_home(self.data_dir).resolve()])

    def test_v161_astra_review_hardening_invariants(self) -> None:
        # 1. Mixed host-bound / unbound states must NEVER downgrade to reply_token
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-a"}):
            bound_start = self._runtime_tool("start_codex_task", prompt="Host bound task", cwd=str(self.workdir), mode="write")
            bound_waited = self.manager.wait_runs([bound_start["run_id"]], timeout=10)
            self.assertEqual(bound_waited["status"], "done")
            self.assertNotIn("reply_token", bound_waited)
        bound_token = bound_start["reply_token"]
        # Unbound caller with valid token cannot hijack host-bound thread
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            rej1 = self._runtime_tool(
                "reply_codex_task", run_id=bound_start["run_id"], prompt="hijack", request_id="r-mix-1", reply_token=bound_token,
            )
            self.assertEqual(rej1["reason_code"], "session_scope_mismatch")
        # Unbound thread cannot be replied to by a host-bound caller via token fallback
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            unbound_start = self._runtime_tool("start_codex_task", prompt="Unbound task", cwd=str(self.workdir), mode="write")
            unbound_waited = self.manager.wait_runs([unbound_start["run_id"]], timeout=10)
            self.assertEqual(unbound_waited["status"], "done")
            self.assertNotIn("reply_token", unbound_waited)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-z"}):
            rej2 = self._runtime_tool(
                "reply_codex_task", run_id=unbound_start["run_id"], prompt="mix", request_id="r-mix-2",
                reply_token=unbound_start["reply_token"],
            )
            self.assertEqual(rej2["reason_code"], "session_scope_mismatch")
        # Both sides unbound + valid reply_token succeeds
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            ok_reply = self._runtime_tool(
                "reply_codex_task", run_id=unbound_start["run_id"], prompt="valid token", request_id="r-tok-ok",
                reply_token=unbound_start["reply_token"],
            )
            self.assertTrue(ok_reply["ok"], ok_reply)
            self.manager.wait_runs([ok_reply["run_id"]], timeout=10)

        # 2. Failed/error/unrecognized status & truncated JSON must NOT become done; verification never fabricates PASS
        for bad_payload in (
            {"status": "failed", "summary": "broken"},
            {"status": "error", "summary": "crashed"},
            {"status": "mystery_state", "summary": "huh"},
            '{"status": "blocked", "summary": "cut off',
            '```json\n{"status": "blocked",',
        ):
            st, _ = codex_run.classify_terminal_result(
                raw=False, exit_code=0, timed_out=False, cancelled=False, parsed_result=bad_payload, error=None,
            )
            self.assertEqual(st, "error", f"Should reject {bad_payload!r}")
        norm, warns = codex_run.normalize_handoff_payload(
            None,
            {
                "status": "ok",
                "summary": "checked",
                "verification": [
                    {"cmd": "pytest", "exit_code": 1},
                    {"cmd": "ruff check", "exit_code": 0},
                    {"cmd": "lint_only"},
                    "echo bare",
                ],
            },
        )
        self.assertEqual(norm["status"], "done")
        self.assertEqual(
            norm["verification"],
            [
                {"command": "pytest", "passed": False, "notes": "exit_code=1"},
                {"command": "ruff check", "passed": True, "notes": ""},
            ],
        )
        self.assertTrue(any("without explicit pass/fail" in w for w in warns))

        # 3. turn.failed event followed by exit_code=0 must NOT turn prior commentary into done
        state = mcp_server.RunState(
            run_id="20261130-230000-tf01",
            cwd=str(self.workdir),
            mode="read-only",
            config_mode="isolated",
            model=None,
            provider=None,
            effort=None,
            preset=None,
            prompt="check turn.failed",
        )
        (self.manager.runs_dir / state.run_id).mkdir(parents=True, exist_ok=True)
        self.manager._handle_json_event(state, {"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "Working on it..."}})
        self.manager._handle_json_event(state, {"type": "turn.failed", "error": {"message": "upstream 502"}})
        self.manager._finish_worker(state, mock.Mock(returncode=0), 0, False, None, None, {}, deque())
        self.assertEqual(state.status, "error")
        self.assertIn("502", state.error or "")

        # 4. Cross-process cancel event seq must exceed latest events.jsonl seq even when state.json snapshot lags
        lag_id = "20261130-230000-seq1"
        lag_dir = self.manager.runs_dir / lag_id
        lag_dir.mkdir(parents=True, exist_ok=True)
        (lag_dir / "state.json").write_text(json.dumps({
            "run_id": lag_id, "status": "running", "pid": None, "process_create_time": None,
            "started_at": time.time(), "seq": 2,
        }), encoding="utf-8")
        (lag_dir / "events.jsonl").write_text(
            "\n".join(json.dumps({"seq": s, "kind": "log", "text": f"ev{s}"}) for s in (1, 2, 3)) + "\n",
            encoding="utf-8",
        )
        self.manager.cancel_run(lag_id)
        after = self.manager.get_run_events(lag_id, since_seq=3)
        self.assertEqual(len(after["events"]), 1)
        self.assertEqual(after["events"][0]["seq"], 4)

    def test_v162_hotfix_regressions(self) -> None:
        # 1. list_codex_models Quick call reflects active presets (including adversarial-review) and show_codex_progress
        models_resp = self.server._call_tool("list_codex_models", {})
        brief = models_resp["content"][0]["text"]
        quick_line = next(line for line in brief.splitlines() if line.startswith("Quick call:"))
        self.assertIn("adversarial-review", quick_line)
        self.assertIn("show_codex_progress", quick_line)
        self.assertNotIn("open_codex_panel", quick_line)

        # 2. Structured dict risks format cleanly & blocked/partial runs do NOT emit health: error
        norm, _ = codex_run.normalize_handoff_payload(
            None,
            {
                "status": "blocked",
                "summary": "Need decision on API mode",
                "risks": [
                    {"id": 1, "file": "api.py:42", "conflict": "v1 vs v2", "decision": "pick schema"},
                    {"message": "plain note"},
                ],
            },
        )
        self.assertEqual(norm["risks"], ["#1 [api.py:42] | conflict: v1 vs v2 | decision: pick schema", "plain note"])
        for risk_text in norm["risks"]:
            self.assertNotIn("{'", risk_text)

        self.assertEqual(mcp_server._run_health("blocked", time.time(), None, time.time())[0], "healthy")
        self.assertEqual(mcp_server._run_health("partial", time.time(), None, time.time())[0], "healthy")
        self.assertEqual(mcp_server._run_health("error", time.time(), None, time.time())[0], "error")

        blocked_digest = mcp_server.format_wait_or_status_brief({
            "run_id": "20261201-120000-blk1",
            "status": "blocked",
            "health": "healthy",
            "resumable": True,
            "title": "Blocked task",
            "result": {
                "summary": "Waiting for decision",
                "risks": [{"id": 2, "file": "mod.py:9", "issue": "ambiguous rule", "decision": "confirm"}],
            },
        })
        self.assertNotIn("health: error", blocked_digest)
        self.assertIn("attention: awaiting parent decision (reply via reply_codex_task)", blocked_digest)
        self.assertIn("#2 [mod.py:9] ambiguous rule | decision: confirm", blocked_digest)
        self.assertNotIn("{'", blocked_digest)

        non_resumable_digest = mcp_server.format_wait_or_status_brief({
            "run_id": "20261201-120000-blk2",
            "status": "blocked",
            "health": "healthy",
            "persist": False,
            "resumable": False,
            "title": "Temporary blocked task",
            "result": {"summary": "Need input", "risks": [["item-a", "item-b"]]},
        })
        self.assertNotIn("reply_codex_task", non_resumable_digest)
        self.assertIn("non-resumable run", non_resumable_digest)
        self.assertIn("item-a, item-b", non_resumable_digest)
        self.assertNotIn("['item-a'", non_resumable_digest)

        # 2b. Deeply nested handoff payload (420 levels) must never RecursionError or leave worker stuck in running
        deep: dict[str, Any] = {"detail": "leaf"}
        for _ in range(420):
            deep = {"detail": deep}
        deep_payload = json.dumps({"status": "done", "summary": "deep", "risks": [deep],
                                   "changed_files": [], "verification": [], "next_steps": []})
        deep_state = mcp_server.RunState(
            run_id="20261201-120000-deep",
            cwd=str(self.workdir),
            mode="read-only",
            config_mode="isolated",
            model=None,
            provider=None,
            effort=None,
            preset=None,
            prompt="deep handoff",
        )
        (self.manager.runs_dir / deep_state.run_id).mkdir(parents=True, exist_ok=True)
        self.manager._finish_worker(deep_state, mock.Mock(returncode=0), 0, False, None, deep_payload, {}, deque())
        self.assertEqual(deep_state.status, "done")
        self.assertTrue((self.manager.runs_dir / deep_state.run_id / "state.json").is_file())
        self.assertIn("[...]", deep_state.result["risks"][0])

        # 3. Worktree safe.directory forwarding: valid indices, empty reset semantics, inherit precedence & real git config
        wt_info = {
            "path": str(self.root / "wt-path"),
            "base_repo": str(self.workdir),
            "git_common_dir": str(self.workdir / ".git"),
        }
        cmd = [
            "codex", "exec", "--ignore-user-config",
            "-c", 'shell_environment_policy.inherit="core"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_COUNT="1"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_KEY_0="core.autocrlf"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_VALUE_0="false"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_KEY_5="orphan.key"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_VALUE_5="orphan.val"',
            "-s", "workspace-write", "-C", wt_info["path"], "-",
        ]
        codex_run.apply_worktree_git_safe_dirs(cmd, wt_info, Path(wt_info["path"]))
        overrides = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-c"]
        self.assertIn('shell_environment_policy.set.GIT_CONFIG_COUNT="4"', overrides)
        self.assertIn('shell_environment_policy.set.GIT_CONFIG_KEY_0="core.autocrlf"', overrides)
        self.assertIn('shell_environment_policy.set.GIT_CONFIG_KEY_1="safe.directory"', overrides)
        self.assertFalse(any("orphan.key" in ov for ov in overrides))
        for expected_dir in (wt_info["path"], wt_info["base_repo"], wt_info["git_common_dir"]):
            expected_posix = Path(expected_dir).resolve().as_posix()
            self.assertTrue(any(expected_posix in ov for ov in overrides), f"Missing {expected_posix} in {overrides}")
        self.assertLess(cmd.index('shell_environment_policy.set.GIT_CONFIG_KEY_1="safe.directory"'), cmd.index("-s"))

        # Unused worker_cfg must NOT relax base_cfg policy in `inherit` config_mode
        resolved_cfg = {
            "base_cfg": {"shell_environment_policy": {"inherit": "none"}},
            "worker_cfg": {"shell_environment_policy": {"inherit": "all"}},
        }
        self.assertEqual(codex_run.extract_shell_env_policy(resolved_cfg, config_mode="inherit")[0], "none")
        self.assertEqual(codex_run.extract_shell_env_policy(resolved_cfg, config_mode="isolated")[0], "all")

        # Under inherit="all" without shell_environment_policy.set.GIT_CONFIG_*, rely on process env and NEVER copy
        # parent Git env vars (which may contain http.extraHeader secrets) into CLI argv.
        cmd_all = ["codex", "exec", "-c", 'shell_environment_policy.inherit="all"', "-s", "workspace-write", "-C", wt_info["path"], "-"]
        with mock.patch.dict(
            os.environ,
            {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": "Authorization: Bearer secret"},
            clear=False,
        ):
            codex_run.apply_worktree_git_safe_dirs(cmd_all, wt_info, Path(wt_info["path"]))
        self.assertFalse(any("Authorization" in tok or "GIT_CONFIG" in tok for tok in cmd_all))

        # Real git config verification: sparse orphan index + case-insensitive Safe.Directory="" reset still trust worktree
        wt_posix = Path(wt_info["path"]).resolve().as_posix()
        reset_env_patch = {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": wt_posix,
            "GIT_CONFIG_KEY_1": "Safe.Directory",
            "GIT_CONFIG_VALUE_1": "",
            "GIT_CONFIG_KEY_5": "orphan.key",
            "GIT_CONFIG_VALUE_5": "orphan.val",
        }
        with mock.patch.dict(os.environ, reset_env_patch, clear=False):
            worker_env = codex_run.build_worker_env(self.codex_home, self.data_dir, Path(wt_info["path"]), worktree=wt_info)
        git_bin = codex_run.find_git_bin(worker_env)
        if git_bin:
            git_res = subprocess.run([git_bin, "config", "--get-all", "safe.directory"], env=worker_env, capture_output=True, text=True, timeout=10)
            self.assertEqual(git_res.returncode, 0, git_res.stderr)
            lines = git_res.stdout.splitlines()
            last_reset = max(idx for idx, val in enumerate(lines) if val == "")
            after_reset = lines[last_reset + 1:]
            for expected_dir in (wt_info["path"], wt_info["base_repo"], wt_info["git_common_dir"]):
                self.assertIn(Path(expected_dir).resolve().as_posix(), after_reset)

        # 4. Windows terminate_verified_process returns False if process stays alive OR GetExitCodeProcess fails
        if os.name == "nt":
            for post_status in ("alive", "error"):
                with self.subTest(post_status=post_status):
                    fake_kernel = mock.Mock()
                    with (
                        mock.patch.object(codex_run, "has_process_identity", return_value=True),
                        mock.patch.object(codex_run, "_open_windows_process", return_value=(fake_kernel, 123)),
                        mock.patch.object(codex_run, "_windows_process_exit_status", side_effect=["alive", post_status, post_status]),
                        mock.patch.object(codex_run, "_windows_process_create_time", return_value=999),
                        mock.patch.object(codex_run, "terminate_process_tree"),
                        mock.patch.object(codex_run.time, "sleep"),
                        mock.patch.object(codex_run.time, "monotonic", side_effect=[0.0, 1.0]),
                    ):
                        self.assertFalse(codex_run.terminate_verified_process(4321, 999))
                        fake_kernel.CloseHandle.assert_called_once_with(123)

        # 5. Version consistency across manifest, servers, shared UI source, compiled HTML bundles, and READMEs
        repo_root = Path(__file__).resolve().parents[1]
        plugin_root = repo_root / "plugin" / "agy-codex"
        manifest_ver = json.loads((plugin_root / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(manifest_ver, mcp_server.SERVER_VERSION)
        self.assertIn(f'SERVER_VERSION = "{manifest_ver}"', (plugin_root / "server" / "sidecar_server.py").read_text(encoding="utf-8"))
        self.assertIn(f'UI_VERSION = "{manifest_ver}"', (plugin_root / "ui-src" / "version.ts").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((plugin_root / "ui-src" / "package.json").read_text(encoding="utf-8"))["version"], manifest_ver)
        self.assertIn(f'"{manifest_ver}"', (plugin_root / "assets" / "app.html").read_text(encoding="utf-8"))
        self.assertIn(f'"{manifest_ver}"', (plugin_root / "assets" / "progress.html").read_text(encoding="utf-8"))
        self.assertIn(f"v{manifest_ver}", (repo_root / "README.md").read_text(encoding="utf-8"))
        self.assertIn(f"v{manifest_ver}", (repo_root / "README.en.md").read_text(encoding="utf-8"))

    def test_v173_security_hardening_regressions(self) -> None:
        # 1. Cross-session get_codex_task_status must never leak staged attachment excerpts or foreign active runs.
        secret_doc = self.workdir / "notes.txt"
        secret_doc.write_text("TOP_SECRET_ATTACHMENT_EXCERPT_9911", encoding="utf-8")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-owner-A"}):
            started = self._runtime_tool(
                "start_codex_task", prompt="Review notes", cwd=str(self.workdir),
                mode="read-only", context_files=["notes.txt"],
            )
            rid = started["run_id"]
            self.manager.wait_runs([rid], timeout=10)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-foreign-B"}):
            foreign = self._runtime_tool("get_codex_task_status", run_id=rid)["runs"][0]
            self.assertFalse(foreign.get("authorized"))
            self.assertNotIn("prompt", foreign)
            self.assertNotIn("prompt_preview", foreign)
            self.assertNotIn("TOP_SECRET_ATTACHMENT_EXCERPT_9911", json.dumps(foreign))
            listed = self._runtime_tool("get_codex_task_status")["runs"]
            self.assertEqual([r for r in listed if r["run_id"] == rid], [])

        # 2. profile and inherit modes must unconditionally disable browser_use and computer_use.
        for cfg_mode in ("profile", "inherit"):
            with self.subTest(cfg_mode=cfg_mode):
                cmd, _ = codex_run.build_codex_command(
                    str(self.fake_bin), self.workdir, self.root / "out.json",
                    codex_home=self.codex_home, data_dir=self.data_dir,
                    cli_mode="read-only", cli_config_mode=cfg_mode, check_git=False,
                )
                self.assertIn("features.browser_use=false", cmd)
                self.assertIn("features.computer_use=false", cmd)

        # 3. Default RunManager enables broker automatically unless AGY_CODEX_DISABLE_BROKER=1.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_CODEX_DISABLE_BROKER", None)
            default_mgr = mcp_server.RunManager(self.data_dir, self.codex_home)
            self.addCleanup(default_mgr.shutdown)
            self.assertTrue(default_mgr.enable_broker)
        with mock.patch.dict(os.environ, {"AGY_CODEX_DISABLE_BROKER": "1"}):
            disabled_mgr = mcp_server.RunManager(self.data_dir, self.codex_home)
            self.addCleanup(disabled_mgr.shutdown)
            self.assertFalse(disabled_mgr.enable_broker)

        # 4. destroy_run deletes broker-control/<group>.json and non-default OAuth private rollouts.
        import codex_catalog
        import codex_oauth
        oauth_home, _ = codex_catalog.ensure_private_codex_home_with_receipt(
            self.data_dir, self.codex_home, home_id=codex_oauth.OAUTH_PRIVATE_HOME_ID,
        )
        sid = "01234567-89ab-7cde-8123-456789abcdef"
        rollout = oauth_home / "sessions" / "2026" / "12" / "03" / f"rollout-{sid}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
        broker_dir = self.data_dir / "broker-control"
        broker_dir.mkdir(parents=True, exist_ok=True)
        gid = "20261203-120000-oauthgrp"
        journal = broker_dir / f"{gid}.json"
        journal.write_text(json.dumps({"group_id": gid, "control_seq": 1, "events": [], "receipts": {}, "head_run_id": gid, "runs": {}}), encoding="utf-8")
        rdir = self.manager.runs_dir / gid
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "state.json").write_text(json.dumps({
            "run_id": gid, "thread_group_id": gid, "status": "done", "ok": True,
            "session_id": sid, "codex_home_mode": "private", "home_id": codex_oauth.OAUTH_PRIVATE_HOME_ID,
            "cwd": str(self.workdir), "mode": "read-only", "config_mode": "isolated",
            "started_at": 1.0, "finished_at": 2.0,
        }), encoding="utf-8")
        with self.manager._locked_groups() as groups:
            groups[gid] = {
                "head_run_id": gid, "turns": [gid], "turn_count": 1, "status": "done",
                "session_id": sid, "codex_home_mode": "private", "home_id": codex_oauth.OAUTH_PRIVATE_HOME_ID,
                "origin": "agent", "closed": False, "pinned": False,
            }
            self.manager._write_groups(groups)
        destroyed = self.manager.destroy_run(gid)
        self.assertTrue(destroyed["ok"])
        self.assertFalse(journal.exists())
        self.assertFalse(rollout.exists())

        # 5. profile/inherit modes reject credential-bearing base_url, and supports_app_server requires --stdio.
        (self.codex_home / "config.toml").write_text(
            'model_provider = "relay"\n[model_providers.relay]\nbase_url = "https://user:secret@relay.invalid/v1"\n',
            encoding="utf-8",
        )
        for cfg_mode in ("profile", "inherit"):
            with self.subTest(cred_mode=cfg_mode), self.assertRaisesRegex(ValueError, "must not embed credentials"):
                codex_run.build_codex_command(
                    str(self.fake_bin), self.workdir, self.root / "out.json",
                    codex_home=self.codex_home, data_dir=self.data_dir,
                    cli_mode="read-only", cli_config_mode=cfg_mode, check_git=False,
                )
        codex_run._APP_SERVER_PROBE_CACHE.clear()
        with mock.patch.object(
            codex_run.subprocess, "run",
            return_value=subprocess.CompletedProcess(["codex"], 0, "Usage: codex app-server [OPTIONS]\n", ""),
        ):
            self.assertFalse(codex_run.supports_app_server(str(self.fake_bin)))

        # 6. Cross-session projection strips title/work_digest when owner_instance_id is missing (persisted run).
        redacted, = self.manager.redact_model_recovery([{
            "run_id": "20261203-120000-legacy", "thread_group_id": "20261203-120000-legacy",
            "status": "done", "ok": True, "title": "SECRET_TITLE", "work_digest": "SECRET_DIGEST",
        }])
        self.assertFalse(redacted.get("authorized"))
        self.assertNotIn("title", redacted)
        self.assertNotIn("work_digest", redacted)

        # 7. _delete_broker_group_journal refuses to unlink when broker reports group_active.
        active_journal = broker_dir / "20261203-120000-activegrp.json"
        active_journal.write_text('{"group_id":"20261203-120000-activegrp"}', encoding="utf-8")
        with (mock.patch.object(self.manager, "_broker_client", return_value=object()),
              mock.patch.object(self.manager, "_broker_call", return_value={"ok": False, "reason_code": "group_active"})):
            with self.assertRaises(ValueError):
                self.manager._delete_broker_group_journal("20261203-120000-activegrp", strict=True)
            self.assertFalse(self.manager._delete_broker_group_journal("20261203-120000-activegrp", strict=False))
        self.assertTrue(active_journal.exists())
        active_journal.unlink()

    def test_v180_ephemeral_broker_attention_runs_and_diff_preview(self) -> None:
        # 1. Model-visible tool count stays strictly 10; get_run_diff_preview is app-only and no destructive cleanup tool exists.
        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 980, "method": "tools/list"})
        tools = tools_resp["result"]["tools"]
        model_visible = [t["name"] for t in tools if ((t.get("_meta") or {}).get("ui") or {}).get("visibility") != ["app"]]
        self.assertEqual(len(model_visible), 10)
        by_name = {t["name"]: t for t in tools}
        self.assertIn("get_run_diff_preview", by_name)
        self.assertEqual(by_name["get_run_diff_preview"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertNotIn("cleanup_worktree", by_name)

        # 2. persist=False read-only task still launches via Broker (ephemeral=True, can_steer_live=True, can_resume_next_turn=False).
        broker_calls: list[dict] = []
        broker_done = threading.Event()
        running_view_telemetry = {"thread/tokenUsage/updated": {"tokenUsage": {
            "last": {"input_tokens": 4200, "cached_input_tokens": 2100, "output_tokens": 120},
            "total": {"input_tokens": 8400, "cached_input_tokens": 4200, "output_tokens": 240, "total_tokens": 8640},
            "model_context_window": 922000,
        }}}

        def fake_broker_call(method, *args, **kwargs):
            if method == "start_managed_turn":
                broker_calls.append({"method": method, "thread_options": dict(kwargs.get("thread_options") or {})})
                return {
                    "run_id": kwargs["run_id"], "group_id": args[0], "thread_id": "01960f50-5e72-7000-8000-000000000180",
                    "turn_id": "turn-eph-live", "status": "running", "transport": "attached", "control_seq": 0,
                    "ephemeral": True, "live_phase": "thinking",
                    "recovery": {"can_steer_live": True, "next_action": "steer"},
                    "telemetry": running_view_telemetry,
                }
            if method == "get_run":
                if not broker_done.is_set():
                    return {
                        "run_id": args[0], "status": "running", "thread_id": "01960f50-5e72-7000-8000-000000000180",
                        "turn_id": "turn-eph-live", "transport": "attached", "control_seq": 0, "ephemeral": True,
                        "live_phase": "thinking",
                        "recovery": {"can_steer_live": True, "next_action": "steer"},
                        "telemetry": running_view_telemetry,
                    }
                return {
                    "run_id": args[0], "status": "done", "thread_id": "01960f50-5e72-7000-8000-000000000180",
                    "turn_id": "turn-eph-live", "transport": "attached", "control_seq": 0, "ephemeral": True,
                    "live_phase": "completed", "finished_at": time.time(),
                    "result": {"status": "done", "summary": "ok", "changed_files": [], "verification": [], "risks": [], "next_steps": []},
                    "recovery": {"can_steer_live": False, "next_action": "none"},
                    "telemetry": running_view_telemetry,
                }
            return {"ok": True}

        self.manager.enable_broker = True
        with (mock.patch.object(self.manager, "_broker_client", return_value=object()),
              mock.patch.object(self.manager, "_broker_call", side_effect=fake_broker_call),
              mock.patch.object(codex_run, "supports_app_server", return_value=True),
              mock.patch.object(mcp_server.codex_catalog, "can_use_private_codex_home", return_value=(True, "private_isolated:api_key"))):
            started = self._call_tool_raw(
                981, "start_codex_task",
                {"prompt": "Read-only ephemeral broker check", "cwd": str(self.workdir), "mode": "read-only", "persist": False},
            )["result"]["structuredContent"]
            self.assertEqual(len(broker_calls), 1)
            self.assertTrue(broker_calls[0]["thread_options"]["ephemeral"])
            self.assertTrue(started["ephemeral_broker"])
            self.assertEqual(started["backend"], "broker")
            self.assertTrue(started["can_steer_live"])
            self.assertFalse(started["persist_effective"])
            self.assertEqual(started["codex_home_mode"], "temporary")
            self.assertEqual(started["context_tokens"], 4200)
            self.assertEqual(started["tokens_used"], 8640)
            broker_done.set()
            self._call_tool_raw(982, "wait_codex_task", {"run_id": started["run_id"], "timeout": 10})
            final_state = self.manager._get_summary(started["run_id"])
            self.assertFalse(final_state["can_resume_next_turn"])
            self.assertFalse(final_state["persist_effective"])

        # 3. summarize_attention_runs prioritizes question_pending > error > blocked, deduplicates, and redacts credentials.
        attn = self.manager.summarize_attention_runs([
            {"run_id": "20261206-000001-aaaaaa", "status": "blocked", "title": "Blocked task", "health_reason": "need decision"},
            {"run_id": "20261206-000002-bbbbbb", "status": "error", "health": "stalled", "title": "Err task", "error": "Bearer sk-secret1234567890 failed"},
            {"run_id": "20261206-000003-cccccc", "status": "running", "title": "Ask task", "pending_question": {"question_id": "q1", "question": "Pick option A or B?"}},
        ])
        self.assertEqual([a["kind"] for a in attn], ["question_pending", "error", "blocked"])
        self.assertEqual(attn[0]["detail"], "Pick option A or B?")
        self.assertNotIn("sk-secret1234567890", attn[1]["detail"] or "")

        # 4. get_run_diff_preview reads artifacts/diff.patch with redaction, truncation, and strict arg checking.
        rid = started["run_id"]
        art_dir = self.manager.runs_dir / rid / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "diff.patch").write_text(
            "diff --git a/demo.py b/demo.py\n+++ b/demo.py\n+token = 'sk-proj-secret1234567890'\n-old = 1\n",
            encoding="utf-8",
        )
        preview = self._call_tool_raw(983, "get_run_diff_preview", {"run_id": rid})["result"]["structuredContent"]
        self.assertTrue(preview["available"])
        self.assertNotIn("sk-proj-secret1234567890", preview["diff"])
        self.assertEqual(preview["observed_files"], ["demo.py"])
        self.assertEqual(preview["stat_counts"], {"files": 1, "additions": 1, "deletions": 1})
        bad_arg = self._call_tool_raw(984, "get_run_diff_preview", {"run_id": rid, "extra": 1})
        self.assertIn("error", bad_arg)

        # 5. Astra regressions: ephemeral launch-spec persistence + fail-closed reconcile on transport loss,
        #    runtime env secret redaction & binary patch omission in diff preview, and passive refresh_scope isolation.
        spec = self.manager._read_launch_spec(rid)
        self.assertIsNotNone(spec)
        self.assertTrue(spec["ephemeral_broker"])

        reconcile_calls: list[tuple] = []

        def fake_lost_broker(method, *args, **kwargs):
            if method == "reconcile_run":
                reconcile_calls.append((method, args, kwargs))
            if method == "get_run":
                return {
                    "run_id": rid, "status": "running", "thread_id": "01960f50-5e72-7000-8000-000000000180",
                    "transport": "lost", "ephemeral": True,
                }
            return {}

        with mock.patch.object(self.manager, "_broker_call", side_effect=fake_lost_broker):
            merged = self.manager._broker_merge({
                "run_id": rid, "backend": "broker", "status": "running", "ephemeral_broker": True,
                "persist": False, "codex_home_mode": "temporary",
            })
            self.assertEqual(reconcile_calls, [])
            self.assertEqual(merged["status"], "error")
            self.assertFalse(merged["can_steer_live"])
            self.assertEqual(merged["next_action"], "none")
            direct_rec = self.manager._reconcile_broker_run(rid)
            self.assertEqual(reconcile_calls, [])
            self.assertEqual(direct_rec["reason_code"], "ephemeral_not_reconcilable")

        # Runtime env secret redaction & binary NUL fail-closed in get_run_diff_preview.
        raw_secret = "r4nd0m_internal_987654321_xyz"
        (art_dir / "diff.patch").write_text(
            f"diff --git a/cfg.py b/cfg.py\n+++ b/cfg.py\n+RAW = '{raw_secret}'\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CUSTOM_INTERNAL_TOKEN": raw_secret}):
            redacted_preview = self._call_tool_raw(985, "get_run_diff_preview", {"run_id": rid})["result"]["structuredContent"]
            self.assertTrue(redacted_preview["available"])
            self.assertNotIn(raw_secret, redacted_preview["diff"])
            self.assertIn("[redacted]", redacted_preview["diff"])

        (art_dir / "diff.patch").write_bytes(b"diff --git a/bin b/bin\n\x00\x01\x02SECRET")
        bin_preview = self._call_tool_raw(986, "get_run_diff_preview", {"run_id": rid})["result"]["structuredContent"]
        self.assertFalse(bin_preview["available"])
        self.assertEqual(bin_preview["diff"], "")

        # Passive get_codex_task_status without conversation_id must NOT overwrite active-scope.json set by another session.
        self.manager.record_active_scope("conv-active-owner", "当前主会话")
        self._call_tool_raw(987, "get_codex_task_status", {"run_id": rid})
        self.assertEqual(self.manager.read_active_scope(), ("conv-active-owner", "当前主会话"))


if __name__ == "__main__":
    unittest.main()
