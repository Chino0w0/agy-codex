#!/usr/bin/env python3
"""Unit and live-subprocess tests for `routing_hook.py` (SessionStart & PreToolUse)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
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
        codex_catalog.ensure_data_receipt(self.data_dir)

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

    def test_all_scope_hooks_resolve_authoritative_title_over_supplied_title(self) -> None:
        payload = {
            "conversationId": "cid", "conversationTitle": "Agent title",
            "workspacePaths": [str(self.root / "workspace")],
        }
        codex_catalog.save_workbench_config({"enabled": False}, self.data_dir)
        handlers = (
            lambda: routing_hook.handle_pre_invocation(payload, self.data_dir),
            lambda: routing_hook.handle_session_start(payload, self.codex_home, self.data_dir),
            lambda: routing_hook.handle_pre_tool_use(payload, self.codex_home, self.data_dir),
        )
        for index, handler in enumerate(handlers):
            native_title = f"Native title {index}"
            with self.subTest(hook=index), mock.patch.object(
                routing_hook.codex_scope, "lookup_conversation_title", return_value=native_title,
            ) as lookup:
                handler()
                lookup.assert_called_once_with(self.data_dir, "cid", env=None)
                self.assertEqual(routing_hook.codex_scope.read_active_scope(self.data_dir), ("cid", native_title))

    def test_pre_invocation_skips_later_calls_and_unchanged_effective_scope(self) -> None:
        scope = routing_hook.codex_scope
        payload = {
            "conversationId": "cid", "conversationTitle": " Title\n",
            "workspacePaths": [str(self.root / "workspace")], "invocationNum": 0,
        }
        with mock.patch.object(scope, "lookup_conversation_title", return_value=None):
            routing_hook.handle_pre_invocation(payload, self.data_dir)
            self.assertEqual(scope.read_active_scope_meta(self.data_dir)["seq"], 1)
            with mock.patch.object(scope, "record_active_scope") as record, mock.patch.object(
                routing_hook, "_data_dir_writable",
            ) as writable:
                for repeat in (payload, {"conversationId": "cid"}, {**payload, "conversationTitle": "Title"},
                               {**payload, "invocationNum": 1, "conversationId": "other"}):
                    self.assertEqual(routing_hook.handle_pre_invocation(repeat, self.data_dir), {})
                record.assert_not_called()
                writable.assert_not_called()
            for seq, changes in enumerate((
                {"conversationTitle": "New title"}, {"workspacePaths": [str(self.root / "other")]},
                {"conversationId": "other", "invocationNum": None},
            ), start=2):
                payload.update(changes)
                routing_hook.handle_pre_invocation(payload, self.data_dir)
                self.assertEqual(scope.read_active_scope_meta(self.data_dir)["seq"], seq)

    def test_host_mcp_disabled_fails_open(self) -> None:
        for code in ("DISABLED_BY_ADMIN", "DISABLED", "ERROR", "FAILED", "BLOCKED", "DISCONNECTED", "NOT_REGISTERED"):
            status = f"MCP_SERVER_STATUS_{code}"
            sidecar = {"ready": True, "host_mcp_status": {
                "server_name": "agy-codex_codex", "status": status, "ready": False, "checked_at": time.time(),
            }}
            expected = (
                "agy-codex MCP 未拉起或已被禁用（MCP_SERVER_STATUS_DISABLED_BY_ADMIN），当前无法派发 Codex，"
                "本轮先回退原生子代理；若用户未主动禁用，多为启动时未完成加载，可提示用户重启 Antigravity 恢复"
                if code == "DISABLED_BY_ADMIN" else
                f"agy-codex MCP 当前未连接（{status}），当前无法派发 Codex，本轮先回退原生子代理；"
                "可提示用户刷新 MCP 或重启 Antigravity 恢复"
            )
            with self.subTest(status=status), mock.patch.object(
                routing_hook.codex_catalog, "check_sidecar_ready", return_value=sidecar,
            ):
                self.assertEqual(routing_hook._inspect_codex_readiness(self.codex_home, self.data_dir, None),
                                 (None, expected))
                decision = routing_hook.handle_pre_tool_use(
                    self._subagent_payload("implementer"), self.codex_home, self.data_dir,
                )
                self.assertEqual(decision, {"decision": "allow"})
                message = self._session_message()
                self.assertIn(expected, message)
                self.assertIn("自动放行 Antigravity 原生子代理", message)

    def test_only_known_fresh_host_failures_affect_routing_and_messages(self) -> None:
        base = {"server_name": "agy-codex_codex", "ready": False, "checked_at": time.time(),
                "status": "MCP_SERVER_STATUS_DISABLED_BY_ADMIN"}
        for sample in (
            None, {**base, "checked_at": time.time() - 31}, {**base, "server_name": "other"},
            {**base, "status": "MCP_SERVER_STATUS_UNKNOWN", "ready": None},
            {**base, "status": "MCP_SERVER_STATUS_ERROR\nINJECTED"},
        ):
            with self.subTest(sample=sample), mock.patch.object(
                codex_catalog, "check_sidecar_ready", return_value={"ready": True, "host_mcp_status": sample},
            ) as check:
                self.assertEqual(self._decision_for_args({"TypeName": "implementer"})["decision"], "deny")
                self.assertNotIn("INJECTED", self._session_message())
                self.assertEqual(check.call_count, 2)
        with mock.patch.object(codex_catalog, "check_sidecar_ready", side_effect=OSError):
            self.assertIn("默认路由已激活", self._session_message())

    def test_mcp_only_layout_ignores_sidecar_diagnostics(self) -> None:
        with mock.patch.object(codex_catalog, "read_install_receipt", return_value={"uiLayout": "mcp-only"}),                 mock.patch.object(codex_catalog, "check_sidecar_ready") as check:
            self.assertEqual(self._decision_for_args({"TypeName": "implementer"})["decision"], "deny")
            self.assertNotIn("sidecar_ready", self._session_message())
            check.assert_not_called()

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

        for subagent in (
            "self",
            "general",
            "implementer-flash",
            "implementer-pro",
            "code-reviewer",
            "spec-reviewer",
            "final-reviewer",
            "re-reviewer",
        ):
            with self.subTest(subagent=subagent):
                sub_res = routing_hook.handle_pre_tool_use(
                    self._subagent_payload(subagent), self.codex_home, self.data_dir
                )
                self.assertEqual(sub_res["decision"], "deny")
                self.assertIn(f"`{subagent}`", sub_res["reason"])

        ss = routing_hook.handle_session_start({}, self.codex_home, self.data_dir)
        msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("默认路由已激活", msg)
        self.assertIn("gpt-5.4", msg)
        self.assertIn("max_concurrent_runs=5", msg)
        self.assertIn("优先主动派给", msg)
        self.assertIn("codex-dispatch", msg)
        self.assertIn("codex-parallel-worktree", msg)
        self.assertIn("codex-second-opinion", msg)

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
            {"mapping": {"native_passthrough_subagents": ["browser", "custom-helper", "self", "code-reviewer"]}},
            self.data_dir,
        )
        for allowed in ("custom-helper", "self", "code-reviewer"):
            with self.subTest(allowed=allowed):
                custom_res = routing_hook.handle_pre_tool_use(
                    self._subagent_payload(allowed), self.codex_home, self.data_dir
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

    def test_session_limits_use_active_disk_heads_without_starting_broker(self) -> None:
        import run_capacity

        groups = {}
        for i, status in enumerate(("starting", "running", "interrupting", "done")):
            rid = f"private-run-{i}"
            groups[rid] = {"status": status, "head_run_id": rid, "turns": [rid]}
            directory = self.data_dir / "runs" / rid
            directory.mkdir(parents=True)
            state = {"run_id": rid, "thread_group_id": rid, "status": status, "model": "other",
                     "effective": {"model": " gpt-5.4 "}, "owner_pid": os.getpid()}
            if status == "running":
                state.update(backend="broker", launch_confirmed=True)
            (directory / "state.json").write_text(json.dumps(state), encoding="utf-8", newline="\n")
        (self.data_dir / "thread-groups.json").write_text(json.dumps(groups), encoding="utf-8", newline="\n")
        codex_catalog.save_workbench_config({"limits": {"model_concurrency_limits": {
            "other": 2, "third": 1, "fourth": 1, "GPT-5.4": 3,
        }}}, self.data_dir)
        for intercept in (True, False):
            codex_catalog.save_workbench_config({"intercept_native_subagents": intercept}, self.data_dir)
            with (self.subTest(intercept=intercept),
                  mock.patch.object(run_capacity, "disk_active_models", wraps=run_capacity.disk_active_models) as snapshot,
                  mock.patch("runtime_broker.start_or_connect_broker", side_effect=AssertionError) as start,
                  mock.patch.object(subprocess, "Popen", side_effect=AssertionError) as spawn):
                message = self._session_message()
                snapshot.assert_called_once_with(self.data_dir)
                start.assert_not_called()
                spawn.assert_not_called()
                self.assertIn("model_limits: GPT-5.4=3 (active=3/3)", message)
                self.assertIn("other=2 (active=0/2)", message)
                self.assertIn("(+1 more)", message)
                self.assertNotIn("直派", message)
                self.assertNotIn("private-run", message)

    def test_session_skips_unconfigured_snapshot_and_redacts_model_fields(self) -> None:
        with mock.patch("run_capacity.disk_active_models", side_effect=OSError) as snapshot:
            self.assertNotIn("model_limits", self._session_message())
            snapshot.assert_not_called()
            codex_catalog.save_workbench_config({
                "defaults": {"model": "default\nFORGED Bearer opaque-sample"},
                "limits": {"model_concurrency_limits": {"api_key=opaque-value": 1}},
            }, self.data_dir)
            message = self._session_message()
            snapshot.assert_called_once_with(self.data_dir)
        self.assertIn("默认路由已激活", message)
        self.assertIn("model_limits: [redacted]=1 (active=?/1)", message)
        self.assertNotIn("opaque", message)
        self.assertNotIn("\n", message)

    def test_slim_always_on_routing_stub_and_skill_sync_invariants(self) -> None:
        agents_md = (PLUGIN_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertLess(len(agents_md), 560)
        for token in (
            "enabled=true",
            "intercept_native_subagents=true",
            "enabled=false",
            "`intercept_native_subagents=false` 且用户未指定 Codex",
            "优先主动派给 `agy-codex` MCP",
            "不要主 Agent 全程包办",
            "codex exec",
            "invoke_subagent",
            "codex-dispatch",
            "codex-parallel-worktree",
            "codex-second-opinion",
            "reply_token",
            "绝不写入 prompt、文件或用户回复",
            "仅在最终答复末尾附一次",
            "MCP 不会自动唤醒",
            "wait_codex_task",
        ):
            self.assertIn(token, agents_md)
        self.assertNotIn("[SINGLE-PASS PRECHECK]", agents_md)

        denied = self._decision_for_args({"TypeName": "implementer"})
        self.assertEqual(denied["decision"], "deny")
        active_msg = self._session_message()
        self.assertLess(len(active_msg), 300)
        codex_catalog.save_workbench_config({"enabled": True, "intercept_native_subagents": False}, self.data_dir)
        ondemand_msg = self._session_message()
        self.assertLess(len(ondemand_msg), 300)
        for message in (active_msg, ondemand_msg, denied["reason"]):
            self.assertIn("codex-dispatch", message)
            self.assertIn("codex-parallel-worktree", message)
            self.assertIn("codex-second-opinion", message)
            self.assertNotIn("[SINGLE-PASS PRECHECK]", message)
            self.assertNotIn("sidecar://", message)
            self.assertNotIn("open_codex_panel", message)
            self.assertNotIn("私有 CODEX_HOME", message)

        required_skill_invariants = (
            "绝不选择 Orchestrator 编排类模型或已排除模型",
            "如实区分 `requested` / `effective` / `observed` 身份，缺失即报未知，禁止猜值",
            "reply_codex_task(run_id, prompt, request_id, reply_token=..., images?)",
            "start_codex_task(session_id=...)",
            "start_codex_task(fork_from_run_id=...",
            "stop_codex_task(run_id=..., reply_token=...)",
            "reply_tokens",
            "~/.codex/worker.config.toml",
            "最终答复前必须逐项等到终态并验收",
            "Treat it as a secret: do not put it in prompts, files, or user-facing replies.",
            "批量清理时附带 `conversation_id`",
            "[Open Agy Codex](sidecar://agy-codex/workbench/)",
            "仅在最终答复末尾独立一行附一次",
            "MCP 不会自动唤醒主 Agent",
            "收尾前必须调用 `wait_codex_task`",
            "勿回塞已完成的 `run_id`",
            "after_control_seq",
            "show_codex_progress(run_ids=[...], conversation_id=...)",
            "timeout=120",
            "Windows 沙箱任务禁止要求 Codex 启动无头",
            "`health=\"stalled\"` 或 `\"loop_warning\"`",
            "结合 `health_reason` / `recent_errors` 决定继续",
            "stop_codex_task",
            "禁止重复",
            "发车不干等",
            "next_action=\"reply\"",
            "steer_codex_task",
            "question_pending",
            "[SINGLE-PASS PRECHECK]",
            "close_codex_task",
        )
        for skill_name in ("codex-dispatch", "codex-parallel-worktree", "codex-second-opinion"):
            skill_text = (PLUGIN_ROOT / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("本次派发进度消息", skill_text)
            self.assertEqual(skill_text.count("[Open Agy Codex](sidecar://agy-codex/workbench/)"), 1)
            for invariant in required_skill_invariants:
                self.assertIn(invariant, skill_text, msg=f"{skill_name} missing {invariant}")

    def test_ready_sidecar_hint_is_for_the_final_reply_only(self) -> None:
        with mock.patch.object(codex_catalog, "check_sidecar_ready", return_value={"ready": True}):
            message = self._session_message()
        self.assertIn("仅在最终答复末尾", message)
        self.assertNotIn("同轮进度", message)
        self.assertEqual(message.count("[Open Agy Codex](sidecar://agy-codex/workbench/)"), 1)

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
        self.assertNotIn("[SINGLE-PASS PRECHECK]", result["reason"])
        self.assertIn("codex-dispatch", result["reason"])
        message = self._session_message()
        self.assertIn(default_hint, message)
        self.assertNotIn("list_codex_models", message)
        self.assertNotIn("[SINGLE-PASS PRECHECK]", message)
        self.assertIn("codex-dispatch", message)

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

    def test_main_prefers_installed_data_binding_over_environment(self) -> None:
        receipt = {"codexHome": str(self.root / "receipt-codex"), "dataDir": str(self.root / "receipt-data")}
        for env, expected_home, expected_data in (
            ({}, Path(receipt["codexHome"]), Path(receipt["dataDir"])),
            ({"CODEX_HOME": str(self.codex_home)}, self.codex_home, Path(receipt["dataDir"])),
            ({"AGY_CODEX_DATA_DIR": str(self.data_dir)}, Path(receipt["codexHome"]), Path(receipt["dataDir"])),
            ({"CODEX_WORKER_DATA_DIR": str(self.data_dir), "CODEX_HOME": " ", "PLUGIN_DATA": " "},
             Path(receipt["codexHome"]), Path(receipt["dataDir"])),
            ({"PLUGIN_DATA": str(self.data_dir), "AGY_CODEX_DATA_DIR": str(self.root / "ignored")},
             Path(receipt["codexHome"]), Path(receipt["dataDir"])),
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

    def test_root_conversation_scope_wins(self) -> None:
        payload = {
            "rootConversationId": "root-conversation",
            "conversationId": "child-conversation",
            "conversationTitle": "Child title",
        }
        with mock.patch.object(routing_hook.codex_scope, "record_active_scope") as record:
            routing_hook.handle_pre_invocation(payload, self.data_dir)
        self.assertEqual(record.call_args.args[1:], ("root-conversation", None))
        self.assertEqual(record.call_args.kwargs["thread_session_id"], "child-conversation")

    def test_override_requires_an_agent_and_honors_chinese_boundaries(self):
        for text, expected in (("用原生 CSS", False), ("用原生子代理", True), ("使用原生 agent", True),
                               ("不要用codex做这个", True), ("不要用codex2", False), ("不要用原生代理", False)):
            with self.subTest(text=text):
                self.assertEqual(any(m.group("override") for m in routing_hook.USER_NATIVE_OVERRIDE_RE.finditer(text)), expected)


if __name__ == "__main__":
    unittest.main()
