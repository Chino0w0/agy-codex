#!/usr/bin/env python3
"""Unit and live-subprocess tests for `routing_hook.py` (SessionStart & PreToolUse)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex"
SERVER_DIR = PLUGIN_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_catalog  # noqa: E402
import routing_hook  # noqa: E402


class TestRoutingHook(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.codex_home = self.root / ".codex"
        self.data_dir = self.root / "plugin_data"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        fake_py = self.root / "fake_codex.py"
        fake_py.write_text("print('codex-cli 0.172.0')\n", encoding="utf-8")
        if os.name == "nt":
            self.fake_bin = self.root / "fake_codex.cmd"
            self.fake_bin.write_text(f'@echo off\r\n"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
        else:
            self.fake_bin = self.root / "fake_codex.sh"
            self.fake_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            self.fake_bin.chmod(0o755)

        (self.codex_home / "config.toml").write_text(
            'model = "gpt-5.4"\nmodel_provider = "openai"\n',
            encoding="utf-8",
            newline="\n",
        )
        (self.codex_home / "auth.json").write_text('{"token": "ok"}\n', encoding="utf-8")

        self._old_env = {
            k: os.environ.get(k)
            for k in ("CODEX_HOME", "AGY_CODEX_DATA_DIR", "PLUGIN_DATA", "CODEX_BIN", "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_WORKER_DATA_DIR")
        }
        os.environ["CODEX_HOME"] = str(self.codex_home)
        os.environ["AGY_CODEX_DATA_DIR"] = str(self.data_dir)
        os.environ["PLUGIN_DATA"] = str(self.data_dir)
        os.environ["CODEX_BIN"] = str(self.fake_bin)
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("CODEX_API_KEY", None)

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _subagent_payload(self, type_name: str = "implementer", user_input: str = "修复登录页样式") -> dict[str, object]:
        return {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "id": "tool_1",
                "name": "invoke_subagent",
                "args": {"TypeName": type_name, "Role": "Worker", "Prompt": "Do task"},
            },
            "lastUserInput": user_input,
        }

    def test_1_fresh_install_defaults_redirect_general_subagent(self) -> None:
        # No workbench-config.json yet; config.toml has compliant model gpt-5.4
        res = routing_hook.handle_pre_tool_use(
            self._subagent_payload("implementer"), self.codex_home, self.data_dir
        )
        self.assertEqual(res["decision"], "deny")
        self.assertIn("gpt-5.4", res["reason"])
        self.assertIn("start_codex_task", res["reason"])

        research_res = routing_hook.handle_pre_tool_use(
            self._subagent_payload("research"), self.codex_home, self.data_dir
        )
        self.assertEqual(research_res["decision"], "deny")

        ss = routing_hook.handle_session_start({}, self.codex_home, self.data_dir)
        msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("默认路由已激活", msg)
        self.assertIn("gpt-5.4", msg)
        self.assertIn("未配置时不限总时长", msg)
        self.assertIn("timeout=120", msg)

    def test_2_switch_off_allows_native_subagent_immediately(self) -> None:
        codex_catalog.save_workbench_config({"enabled": False}, self.data_dir)
        res = routing_hook.handle_pre_tool_use(
            self._subagent_payload("implementer"), self.codex_home, self.data_dir
        )
        self.assertEqual(res, {"decision": "allow"})
        ss = routing_hook.handle_session_start({}, self.codex_home, self.data_dir)
        self.assertIn("enabled=false", ss["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_3_intercept_subswitch_off_allows_native(self) -> None:
        codex_catalog.save_workbench_config(
            {"enabled": True, "intercept_native_subagents": False}, self.data_dir
        )
        res = routing_hook.handle_pre_tool_use(
            self._subagent_payload("implementer"), self.codex_home, self.data_dir
        )
        self.assertEqual(res, {"decision": "allow"})
        ss = routing_hook.handle_session_start({}, self.codex_home, self.data_dir)
        self.assertIn("intercept_native_subagents=false", ss["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_4_builtin_and_custom_passthrough_subagents_allowed(self) -> None:
        for native_only in ("browser", "image-generator", "flutter_a11y_agent", "bundle-scrubber", "session-analyst"):
            res = routing_hook.handle_pre_tool_use(
                self._subagent_payload(native_only), self.codex_home, self.data_dir
            )
            self.assertEqual(res, {"decision": "allow"}, msg=f"{native_only} should pass through")

        codex_catalog.save_workbench_config(
            {"mapping": {"native_passthrough_subagents": ["browser", "custom-helper"]}},
            self.data_dir,
        )
        custom_res = routing_hook.handle_pre_tool_use(
            self._subagent_payload("custom-helper"), self.codex_home, self.data_dir
        )
        self.assertEqual(custom_res, {"decision": "allow"})

    def test_5_explicit_user_native_override_allowed(self) -> None:
        for phrase in ("这个任务不用 Codex，直接用原生子代理", "please bypass codex for this step"):
            res = routing_hook.handle_pre_tool_use(
                self._subagent_payload("implementer", user_input=phrase),
                self.codex_home,
                self.data_dir,
            )
            self.assertEqual(res, {"decision": "allow"}, msg=f"Should allow for override: {phrase}")

        for negated in ("Do not use native subagent; use Codex", "不要用原生子代理，直接派给 Codex"):
            res = routing_hook.handle_pre_tool_use(
                self._subagent_payload("implementer", user_input=negated),
                self.codex_home,
                self.data_dir,
            )
            self.assertEqual(res["decision"], "deny", msg=f"Should NOT allow native on negated phrase: {negated}")

    def test_6_unready_binary_or_auth_fails_open(self) -> None:
        # Missing auth -> fail-open allow + helpful SessionStart notice
        (self.codex_home / "auth.json").unlink()
        res = routing_hook.handle_pre_tool_use(
            self._subagent_payload("implementer"), self.codex_home, self.data_dir
        )
        self.assertEqual(res, {"decision": "allow"})
        ss = routing_hook.handle_session_start({}, self.codex_home, self.data_dir)
        self.assertIn("自动放行 Antigravity 原生子代理", ss["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Missing binary -> fail-open allow
        (self.codex_home / "auth.json").write_text('{"token": "ok"}\n', encoding="utf-8")
        os.environ["CODEX_BIN"] = str(self.root / "nonexistent-codex.exe")
        orig_which = routing_hook.codex_run.shutil.which
        orig_is_file = routing_hook.Path.is_file
        try:
            routing_hook.codex_run.shutil.which = lambda *_a, **_kw: None  # type: ignore[assignment]
            ready, reason, _ = routing_hook.check_codex_readiness(self.codex_home, self.data_dir)
            if not ready:
                self.assertIn("codex CLI", reason or "")
                res_no_bin = routing_hook.handle_pre_tool_use(
                    self._subagent_payload("implementer"), self.codex_home, self.data_dir
                )
                self.assertEqual(res_no_bin, {"decision": "allow"})
        finally:
            routing_hook.codex_run.shutil.which = orig_which  # type: ignore[assignment]
            routing_hook.Path.is_file = orig_is_file  # type: ignore[misc]

    def _decision_for_args(self, args: object) -> dict[str, object]:
        return routing_hook.handle_pre_tool_use(
            {"toolCall": {"name": "invoke_subagent", "args": args}}, self.codex_home, self.data_dir
        )

    def _session_message(self, data_dir: Path | None = None) -> str:
        result = routing_hook.handle_session_start({}, self.codex_home, data_dir or self.data_dir)
        return result["injectSteps"][0]["systemMessage"]["systemMessage"]

    def test_v160_workflow_prompts_one_progress_card_and_same_thread_reply(self) -> None:
        denied = self._decision_for_args({"TypeName": "implementer"})
        self.assertEqual(denied["decision"], "deny")
        for message in (self._session_message(), denied["reason"]):
            self.assertIn("show_codex_progress(run_ids=[...], conversation_id=...)", message)
            self.assertIn("单张紧凑内联进度卡", message)
            self.assertIn("wait_codex_task(..., timeout=120)", message)
            self.assertIn("reply_codex_task(run_id, prompt, request_id, images?)", message)
            self.assertIn("原线程一次回应全部编号", message)
            self.assertIn("禁止盲目 R3", message)
            self.assertIn("adversarial-review", message)
            self.assertIn("PNG/JPEG", message)
            self.assertIn("私有 CODEX_HOME", message)
            self.assertIn("明确回报 `sidecar_ready=true`", message)
            self.assertNotIn("sidecar://", message)
            self.assertNotIn("open_codex_panel", message)

    def test_unselected_provider_auth_fails_open(self) -> None:
        (self.codex_home / "auth.json").unlink()
        (self.codex_home / "config.toml").write_text(
            'model = "default"\nmodel_provider = "selected"\n'
            '[model_providers.selected]\nbase_url = "https://selected.invalid/v1"\nenv_key = "MISSING"\n'
            '[model_providers.other]\nbase_url = "https://other.invalid/v1"\nrequires_openai_auth = false\n',
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CODEX_BIN": str(self.fake_bin)}, clear=True):
            self.assertEqual(self._decision_for_args({"TypeName": "implementer"}), {"decision": "allow"})

    def test_only_hard_excluded_default_fails_open(self) -> None:
        config = self.codex_home / "config.toml"
        for model in ("blocked-model", "my-orchestrator-model"):
            with self.subTest(model=model):
                config.write_text(f'model = "{model}"\n', encoding="utf-8")
                codex_catalog.save_workbench_config({"excluded_models": ["blocked-model"]}, self.data_dir)
                self.assertEqual(self._decision_for_args({"TypeName": "implementer"}), {"decision": "allow"})
                message = self._session_message()
                self.assertIn("均被排除", message)
                self.assertNotIn(model, message)

    def test_oauth_empty_catalog_redirects_to_account_default(self) -> None:
        (self.codex_home / "config.toml").write_text('', encoding="utf-8")
        (self.codex_home / "auth.json").write_text('{"tokens": {"access_token": "oauth-fixture"}}', encoding="utf-8")
        default_hint = "Codex 账号默认模型（实际身份以运行观测为准）"
        result = self._decision_for_args({"TypeName": "implementer"})
        self.assertEqual(result["decision"], "deny")
        self.assertIn(default_hint, result["reason"])
        self.assertNotIn("list_codex_models", result["reason"])
        self.assertIn("[SINGLE-PASS PRECHECK]", result["reason"])
        message = self._session_message()
        self.assertIn(default_hint, message)
        self.assertNotIn("list_codex_models", message)
        self.assertIn("[SINGLE-PASS PRECHECK]", message)

    def test_nonempty_catalog_without_default_still_offers_model_selection(self) -> None:
        (self.codex_home / "config.toml").write_text('', encoding="utf-8")
        (self.codex_home / "models_cache.json").write_text('[{"slug": "available-model"}]', encoding="utf-8")
        result = self._decision_for_args({"TypeName": "implementer"})
        self.assertEqual(result["decision"], "deny")
        self.assertIn("请先调用 `list_codex_models`", result["reason"])

    def test_batch_all_general_redirects_but_ambiguous_or_native_items_fail_open(self) -> None:
        general = [{"TypeName": "Implementer"}, {"typeName": "research"}, {"type_name": "general"}]
        for key in ("Subagents", "subagents"):
            with self.subTest(key=key):
                result = self._decision_for_args(json.dumps({key: general}))
                self.assertEqual(result["decision"], "deny")
                self.assertIn("`implementer`、`research`、`general`", result["reason"])
        codex_catalog.save_workbench_config(
            {"mapping": {"native_passthrough_subagents": ["research"]}}, self.data_dir
        )
        for entry in (None, "implementer", {}, {"TypeName": ""}, {"TypeName": 42},
                      {"TypeName": "browser"}, {"TypeName": "image-generator"},
                      {"TypeName": "flutter_a11y_agent"}, {"TypeName": "research"},
                      {"TypeName": "unknown-agent"}, {"TypeName": "general", "typeName": "browser"}):
            with self.subTest(entry=entry):
                self.assertEqual(self._decision_for_args({"Subagents": [general[0], entry]}), {"decision": "allow"})
        for args in ({}, {"TypeName": "unknown-agent"}, {"Subagents": []}, {"Subagents": general[0]}):
            self.assertEqual(self._decision_for_args(args), {"decision": "allow"})

    def test_damaged_config_and_unwritable_data_directory_fail_open(self) -> None:
        args = {"TypeName": "implementer"}
        cfg = self.data_dir / "workbench-config.json"
        damaged = b'{"enabled":"false"}'
        cfg.write_bytes(damaged)
        self.assertEqual(self._decision_for_args(args), {"decision": "allow"})
        self.assertEqual(cfg.read_bytes(), damaged)
        self.assertIn("配置损坏", self._session_message())
        readonly_dir = self.root / "workspace-readonly"
        readonly_dir.mkdir()
        with mock.patch.object(routing_hook.tempfile, "TemporaryFile", side_effect=PermissionError):
            res = routing_hook.handle_pre_tool_use(self._subagent_payload(), self.codex_home, readonly_dir)
            self.assertEqual(res, {"decision": "allow"})
            self.assertIn("不可写", self._session_message(readonly_dir))
        not_dir = self.root / "workbench-file"
        not_dir.touch()
        self.assertEqual(routing_hook.handle_pre_tool_use(self._subagent_payload(), self.codex_home, not_dir),
                         {"decision": "allow"})

    def test_main_uses_install_receipt_only_for_missing_environment_paths(self) -> None:
        receipt = {"codexHome": str(self.root / "receipt-codex"), "dataDir": str(self.root / "receipt-data")}
        for env, expected_home, expected_data in (
            ({}, Path(receipt["codexHome"]), Path(receipt["dataDir"])),
            ({"CODEX_HOME": str(self.codex_home)}, self.codex_home, Path(receipt["dataDir"])),
            ({"AGY_CODEX_DATA_DIR": str(self.data_dir)}, Path(receipt["codexHome"]), self.data_dir),
            ({"CODEX_WORKER_DATA_DIR": str(self.data_dir), "CODEX_HOME": " ", "PLUGIN_DATA": " "},
             Path(receipt["codexHome"]), self.data_dir),
            ({"PLUGIN_DATA": str(self.data_dir), "AGY_CODEX_DATA_DIR": str(self.root / "ignored")},
             Path(receipt["codexHome"]), self.data_dir),
        ):
            with (self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(codex_catalog, "read_install_receipt", return_value=receipt),
                  mock.patch.object(routing_hook, "handle_pre_tool_use", return_value={"decision": "allow"}) as handle,
                  mock.patch.object(routing_hook.sys, "stdin", io.StringIO("{}")),
                  mock.patch.object(routing_hook.sys, "stdout", io.StringIO())):
                self.assertEqual(routing_hook.main(["PreToolUse"]), 0)
                handle.assert_called_once_with({}, expected_home, expected_data)

    def test_8_malformed_stdin_fails_open(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SERVER_DIR / "routing_hook.py"), "PreToolUse"],
            input="{not-valid-json",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.strip()), {"decision": "allow"})

    def test_9_live_subprocess_session_start_and_pre_tool_use(self) -> None:
        p1 = subprocess.run(
            [sys.executable, str(SERVER_DIR / "routing_hook.py"), "SessionStart"],
            input=json.dumps({"conversationId": "conv-live-1", "hookEventName": "SessionStart"}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
        self.assertEqual(p1.returncode, 0)
        out1 = json.loads(p1.stdout)
        self.assertIn("injectSteps", out1)

        p2 = subprocess.run(
            [sys.executable, str(SERVER_DIR / "routing_hook.py"), "PreToolUse"],
            input=json.dumps(self._subagent_payload("implementer")),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
        self.assertEqual(p2.returncode, 0)
        out2 = json.loads(p2.stdout)
        self.assertEqual(out2["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
