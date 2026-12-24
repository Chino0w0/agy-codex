#!/usr/bin/env python3
"""Unit tests for `codex_catalog.py`."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_catalog  # noqa: E402
import codex_run  # noqa: E402


class TestCatalogAndWhitelist(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.codex_home = self.root / ".codex"
        self.data_dir = self.root / "plugin_data"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_official_native_without_catalog(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-5.2-codex"\nmodel_reasoning_effort = "high"\n',
            encoding="utf-8",
            newline="\n",
        )
        (self.codex_home / "models_cache.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-5.2-codex",
                            "display_name": "gpt-5.2-codex",
                            "visibility": "list",
                            "default_reasoning_level": "medium",
                            "supported_reasoning_levels": [
                                {"effort": "low"},
                                {"effort": "medium"},
                                {"effort": "high"},
                                {"effort": "xhigh"},
                            ],
                            "context_window": 272000,
                        }
                    ]
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        disc = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        self.assertTrue(disc["models_cache_loaded"])
        self.assertFalse(disc["catalog_loaded"])
        self.assertEqual(disc["providers"][0]["id"], "openai")
        self.assertEqual(disc["effective_defaults"]["model"], "gpt-5.2-codex")
        self.assertEqual(disc["effective_defaults"]["effort"], "high")

        # Arbitrary custom model without catalog passes through verbatim
        overrides, meta = codex_catalog.collect_isolated_overrides(
            self.codex_home,
            self.data_dir,
            cli_model="my-unlisted-model",
            cli_effort="xhigh",
        )
        ov_dict = dict(overrides)
        self.assertEqual(ov_dict["model"], "my-unlisted-model")
        self.assertEqual(ov_dict["model_reasoning_effort"], "xhigh")
        self.assertNotIn("model_catalog_json", ov_dict)
        self.assertEqual(meta["warnings"], [])

    def test_custom_catalog_suppresses_cache_by_default_and_stably_orders_models(self) -> None:
        (self.codex_home / "config.toml").write_text('model = "configured"\nmodel_catalog_json = "catalog.json"\n', encoding="utf-8")
        for name, slugs in (("catalog.json", ["catalog-1", "catalog-2", "default"]),
                            ("models_cache.json", ["cached-2", "catalog-2", "cached-1"])):
            (self.codex_home / name).write_text(json.dumps({"models": [{"slug": slug} for slug in slugs]}), encoding="utf-8")
        codex_catalog.save_workbench_config({"defaults": {"model": "default"},
                                             "custom_models": [{"slug": "custom-2"}, {"slug": "custom-1"}]}, self.data_dir)

        def discover(expect_cache_loaded: bool):
            found = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
            self.assertEqual(found["models_cache_loaded"], expect_cache_loaded)
            return [model["slug"] for model in found["models"]]

        expected = ["default", "custom-2", "custom-1", "catalog-1", "catalog-2", "configured"]
        self.assertEqual(discover(False), expected)
        codex_catalog.save_workbench_config({"mapping": {"include_models_cache": True}}, self.data_dir)
        self.assertEqual(discover(True), [*expected, "cached-2", "cached-1"])
        with self.assertRaisesRegex(ValueError, "mapping.include_models_cache"):
            codex_catalog.save_workbench_config({"mapping": {"include_models_cache": "true"}}, self.data_dir)
        (self.codex_home / "config.toml").write_text('model = "configured"\n', encoding="utf-8")
        codex_catalog.save_workbench_config({"mapping": {"include_models_cache": False}}, self.data_dir)
        self.assertEqual(discover(True), ["custom-2", "custom-1", "configured", "cached-2", "catalog-2", "cached-1"])

    def test_custom_relay_provider_and_secret_redaction(self) -> None:
        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "relay/gpt-custom"',
                    'model_provider = "relay"',
                    'model_reasoning_effort = "xhigh"',
                    "",
                    "[model_providers.relay]",
                    'name = "Relay Gateway"',
                    'base_url = "https://relay.example.com/v1"',
                    'wire_api = "responses"',
                    'experimental_bearer_token = "sk-super-secret-token-123"',
                    "",
                    "[model_providers.relay.http_headers]",
                    'X-Custom-Auth = "header-secret-456"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        codex_catalog.save_workbench_config(
            {
                "custom_models": [
                    {
                        "slug": "relay/fast-coder",
                        "display_name": "Fast Coder",
                        "provider": "relay",
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": ["low", "medium", "high", "xhigh"],
                        "context_window": 256000,
                    }
                ]
            },
            self.data_dir,
        )

        disc = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        serialized_disc = json.dumps(disc)
        self.assertNotIn("sk-super-secret-token-123", serialized_disc)
        self.assertNotIn("header-secret-456", serialized_disc)
        self.assertTrue(any(p["id"] == "relay" and p["has_auth_token"] for p in disc["providers"]))
        self.assertTrue(any(m["slug"] == "relay/fast-coder" and m["source"] == "custom" for m in disc["models"]))

        secret_env: dict[str, str] = {}
        overrides, meta = codex_catalog.collect_isolated_overrides(
            self.codex_home, self.data_dir, cli_model="relay/fast-coder", cli_effort="xhigh",
            out_secret_env=secret_env,
        )
        ov_dict = dict(overrides)
        # Raw secrets never enter -c argv overrides; they are injected via ephemeral env vars.
        serialized_ov = json.dumps(overrides)
        self.assertNotIn("sk-super-secret-token-123", serialized_ov)
        self.assertNotIn("header-secret-456", serialized_ov)
        env_key = ov_dict["model_providers.relay.env_key"]
        header_env = ov_dict["model_providers.relay.env_http_headers.X-Custom-Auth"]
        self.assertEqual(secret_env[env_key], "sk-super-secret-token-123")
        self.assertEqual(secret_env[header_env], "header-secret-456")
        # Metadata redacts secrets completely
        serialized_meta = json.dumps(meta)
        self.assertNotIn("sk-super-secret-token-123", serialized_meta)
        self.assertNotIn("header-secret-456", serialized_meta)
        self.assertEqual(meta["redacted_overrides"]["model_providers.relay.env_key"], env_key)
        self.assertEqual(
            meta["redacted_overrides"]["model_providers.relay.env_http_headers.X-Custom-Auth"], "<redacted>"
        )

    def test_catalog_json_relative_path_visibility_effort_clamp_and_context_window(self) -> None:
        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "relay/model-pro"',
                    'model_provider = "custom"',
                    'model_reasoning_effort = "xhigh"',
                    'model_catalog_json = "models-catalog.local.json"',
                    "model_context_window = 922000",
                    "model_auto_compact_token_limit = 750000",
                    'custom_extra_flag = "enabled-val"',
                    "",
                    "[model_providers.custom]",
                    'name = "Local Gateway"',
                    'base_url = "http://127.0.0.1:4099/v1"',
                    'wire_api = "responses"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        catalog_path = self.codex_home / "models-catalog.local.json"
        catalog_path.write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "relay/model-pro",
                            "display_name": "[Relay]Model-Pro",
                            "visibility": "list",
                            "default_reasoning_level": "medium",
                            "supported_reasoning_levels": [
                                {"effort": "low"},
                                {"effort": "medium"},
                                {"effort": "high"},
                                {"effort": "xhigh"},
                                {"effort": "max"},
                            ],
                            "context_window": 922000,
                        },
                        {
                            "slug": "relay/model-fast",
                            "display_name": "[Relay]Model-Fast",
                            "visibility": "list",
                            "default_reasoning_level": "medium",
                            "supported_reasoning_levels": [
                                {"effort": "none"},
                                {"effort": "low"},
                                {"effort": "medium"},
                                {"effort": "high"},
                            ],
                            "context_window": 1048576,
                        },
                        {
                            "slug": "relay/hidden-legacy",
                            "display_name": "Hidden Legacy",
                            "visibility": "hide",
                            "supported_reasoning_levels": ["low", "medium"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
            newline="\n",
        )

        # Visibility filtering in discovery
        disc_default = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        self.assertEqual(disc_default["visible_models_count"], 2)
        self.assertEqual(disc_default["hidden_models_count"], 1)
        self.assertEqual(len(disc_default["models"]), 2)

        disc_all = codex_catalog.discover_models_and_config(
            self.codex_home, self.data_dir, include_hidden=True
        )
        self.assertEqual(len(disc_all["models"]), 3)

        # Same model forwards context window and resolves relative catalog path cleanly as valid TOML
        ov_same, meta_same = codex_catalog.collect_isolated_overrides(
            self.codex_home, self.data_dir
        )
        ov_same_dict = dict(ov_same)
        self.assertEqual(ov_same_dict["model_catalog_json"], str(catalog_path.resolve()))
        self.assertEqual(ov_same_dict["model_context_window"], 922000)
        self.assertEqual(ov_same_dict["model_auto_compact_token_limit"], 750000)
        self.assertEqual(ov_same_dict["agents.enabled"], False)
        self.assertEqual(ov_same_dict["features.multi_agent"], False)
        self.assertIn("SUBAGENT ROLE DECLARATION", ov_same_dict["developer_instructions"])
        # Ensure TOML literal round-trip parses cleanly (important for Windows backslashes)
        toml_expr = f"model_catalog_json = {codex_catalog.to_toml_literal(ov_same_dict['model_catalog_json'])}"
        self.assertEqual(tomllib.loads(toml_expr)["model_catalog_json"], str(catalog_path.resolve()))

        # Overriding model omits config.toml context_window (same_model_only) and clamps debug xhigh -> high
        ov_fast, meta_fast = codex_catalog.collect_isolated_overrides(
            self.codex_home,
            self.data_dir,
            cli_model="relay/model-fast",
            preset="debug",
        )
        ov_fast_dict = dict(ov_fast)
        self.assertEqual(ov_fast_dict["model_reasoning_effort"], "high")
        self.assertEqual(meta_fast["original_effort"], "xhigh")
        self.assertTrue(any("effort clamped: xhigh -> high" in w for w in meta_fast["warnings"]))
        self.assertNotIn("model_context_window", ov_fast_dict)

        # Passthrough effort_policy + always_forward context_window + extra_whitelist_keys + allow_nested_subagents + catalog_mode off
        codex_catalog.save_workbench_config(
            {
                "mapping": {
                    "effort_policy": "passthrough",
                    "context_window_policy": "always_forward",
                    "extra_whitelist_keys": ["custom_extra_flag"],
                    "allow_nested_subagents": True,
                    "catalog_mode": "off",
                },
                "excluded_models": ["relay/hidden-legacy"],
            },
            self.data_dir,
        )
        with self.assertRaisesRegex(ValueError, "excluded_models"):
            codex_catalog.collect_isolated_overrides(
                self.codex_home, self.data_dir, cli_model="relay/hidden-legacy"
            )
        ov_custom, meta_custom = codex_catalog.collect_isolated_overrides(
            self.codex_home, self.data_dir, cli_model="relay/allowed", cli_effort="xhigh"
        )
        ov_custom_dict = dict(ov_custom)
        self.assertEqual(ov_custom_dict["model_reasoning_effort"], "xhigh")
        self.assertEqual(ov_custom_dict["model_context_window"], 922000)
        self.assertEqual(ov_custom_dict["custom_extra_flag"], "enabled-val")
        self.assertNotIn("model_catalog_json", ov_custom_dict)
        self.assertNotIn("agents.enabled", ov_custom_dict)
        self.assertNotIn("features.multi_agent", ov_custom_dict)
        self.assertIn("SUBAGENT ROLE DECLARATION", ov_custom_dict["developer_instructions"])
        self.assertIn("Nested subagents are explicitly enabled", ov_custom_dict["developer_instructions"])
        self.assertFalse(any("excluded_models" in w for w in meta_custom["warnings"]))

    def test_precedence_layers_and_custom_catalog_mode(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "base-m"\nmodel_reasoning_effort = "low"\n',
            encoding="utf-8",
            newline="\n",
        )
        (self.codex_home / "worker.config.toml").write_text(
            'model = "worker-m"\n',
            encoding="utf-8",
            newline="\n",
        )
        custom_cat = self.root / "extra-cat.json"
        custom_cat.write_text(
            json.dumps([{"id": "extra/m1", "provider": "p2", "supported_reasoning_levels": ["medium"]}]),
            encoding="utf-8",
            newline="\n",
        )
        codex_catalog.save_workbench_config(
            {
                "defaults": {"model": "wb-m", "effort": "medium"},
                "mapping": {"catalog_mode": "custom", "catalog_path_override": str(custom_cat)},
            },
            self.data_dir,
        )
        res = codex_catalog.resolve_effective_run_config(
            self.codex_home, self.data_dir, cli_model="extra/m1"
        )
        self.assertEqual(res["effective"]["model"], "extra/m1")
        # Auto-switches provider when model declares provider and caller did not specify one
        self.assertEqual(res["effective"]["provider"], "p2")
        self.assertEqual(res["catalog_path"], str(custom_cat.resolve()))

    def test_windows_sandbox_and_allow_login_shell_forwarded(self) -> None:
        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "gpt-5.2-codex"',
                    "allow_login_shell = true",
                    "",
                    "[windows]",
                    'sandbox = "unelevated"',
                    "",
                    "[sandbox_workspace_write]",
                    "network_access = false",
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        overrides, meta = codex_catalog.collect_isolated_overrides(self.codex_home, self.data_dir)
        ov_dict = dict(overrides)
        self.assertEqual(ov_dict["allow_login_shell"], True)
        self.assertEqual(ov_dict["windows.sandbox"], "unelevated")
        self.assertEqual(ov_dict["sandbox_workspace_write.network_access"], False)
        self.assertEqual(meta["redacted_overrides"]["windows.sandbox"], "unelevated")

    def test_forwarded_mcp_servers_and_secret_redaction(self) -> None:
        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "gpt-5.2-codex"',
                    "",
                    "[mcp_servers.code_search]",
                    'type = "stdio"',
                    'command = "C:/bin/code_search.exe"',
                    'args = ["serve", "--enable-shell"]',
                    "",
                    "[mcp_servers.code_search.env]",
                    'CODE_SEARCH_BASH = "D:/Git/bin/bash.exe"',
                    'API_KEY = "super-secret-search-key"',
                    "",
                    "[mcp_servers.node_repl]",
                    'command = "C:/bin/node_repl.exe"',
                    "args = []",
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        # Default: no MCP servers forwarded in isolated mode, but discovery lists them without env secrets
        disc = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        mcp_ids = {m["id"] for m in disc["mcp_servers"]}
        self.assertEqual(mcp_ids, {"code_search", "node_repl"})
        self.assertNotIn("super-secret-search-key", json.dumps(disc))

        ov_def, _ = codex_catalog.collect_isolated_overrides(self.codex_home, self.data_dir)
        self.assertFalse(any(k.startswith("mcp_servers.") for k, _ in ov_def))

        # Opt-in forward code_search only
        codex_catalog.save_workbench_config(
            {"mapping": {"forwarded_mcp_servers": ["code_search"]}}, self.data_dir
        )
        secret_env = {}
        ov_fwd, meta_fwd = codex_catalog.collect_isolated_overrides(
            self.codex_home, self.data_dir, out_secret_env=secret_env,
        )
        ov_dict = dict(ov_fwd)
        self.assertNotIn("mcp_servers.code_search.type", ov_dict)
        self.assertEqual(ov_dict["features.code_mode.direct_only_tool_namespaces"], ["mcp__code_search"])
        self.assertEqual(ov_dict["mcp_servers.code_search.command"], "C:/bin/code_search.exe")
        self.assertEqual(ov_dict["mcp_servers.code_search.args"], ["serve", "--enable-shell"])
        self.assertEqual(
            codex_catalog.to_toml_literal(ov_dict["mcp_servers.code_search.args"]),
            '["serve", "--enable-shell"]',
        )
        self.assertEqual(ov_dict["mcp_servers.code_search.env_vars"], ["CODE_SEARCH_BASH", "API_KEY"])
        self.assertEqual(secret_env, {"CODE_SEARCH_BASH": "D:/Git/bin/bash.exe", "API_KEY": "super-secret-search-key"})
        self.assertFalse(any(k.startswith("mcp_servers.code_search.env.") for k in ov_dict))
        self.assertNotIn("super-secret-search-key", json.dumps(ov_fwd))
        self.assertFalse(any(k.startswith("mcp_servers.node_repl") for k in ov_dict))
        self.assertNotIn("super-secret-search-key", json.dumps(meta_fwd))
        self.assertNotIn("mcp_servers.code_search.env.API_KEY", meta_fwd["redacted_overrides"])

    def test_v11_workbench_defaults_validation_and_retention_clamping(self) -> None:
        self.assertIs(codex_catalog.DEFAULT_WORKBENCH_CONFIG["enabled"], True)
        self.assertIs(codex_catalog.DEFAULT_WORKBENCH_CONFIG["exclude_orchestrator_models"], True)
        self.assertEqual(codex_catalog.DEFAULT_WORKBENCH_CONFIG["mapping"]["retention_hours"], 24)

        saved_low = codex_catalog.save_workbench_config(
            {
                "enabled": False,
                "exclude_orchestrator_models": False,
                "mapping": {"retention_hours": 0},
            },
            self.data_dir,
        )
        self.assertIs(saved_low["enabled"], False)
        self.assertIs(saved_low["exclude_orchestrator_models"], False)
        self.assertEqual(saved_low["mapping"]["retention_hours"], 1)

        reloaded_low = codex_catalog.load_workbench_config(self.data_dir)
        self.assertIs(reloaded_low["enabled"], False)
        self.assertIs(reloaded_low["exclude_orchestrator_models"], False)
        self.assertEqual(reloaded_low["mapping"]["retention_hours"], 1)

        saved_high = codex_catalog.save_workbench_config(
            {"mapping": {"retention_hours": 999}},
            self.data_dir,
        )
        self.assertEqual(saved_high["mapping"]["retention_hours"], 168)

        saved_mid = codex_catalog.save_workbench_config(
            {
                "enabled": True,
                "exclude_orchestrator_models": True,
                "mapping": {"retention_hours": 72},
            },
            self.data_dir,
        )
        self.assertIs(saved_mid["enabled"], True)
        self.assertIs(saved_mid["exclude_orchestrator_models"], True)
        self.assertEqual(saved_mid["mapping"]["retention_hours"], 72)

    def test_orchestrator_guard_and_catalog_metadata_preservation(self) -> None:
        self.assertTrue(codex_catalog.is_orchestrator_model("demo/orchestrator-v1"))
        self.assertFalse(codex_catalog.is_orchestrator_model("demo/gpt-5.2-codex"))

        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "demo/coder-v1"',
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
                            "slug": "demo/coder-v1",
                            "display_name": "Coder V1",
                            "visibility": "list",
                            "tool_mode": "native",
                            "supports_search_tool": True,
                            "supported_reasoning_levels": ["low", "medium", "high"],
                        },
                        {
                            "slug": "demo/orchestrator-v1",
                            "display_name": "Team Orchestrator",
                            "visibility": "list",
                            "tool_mode": "xml",
                            "supports_search_tool": False,
                            "supported_reasoning_levels": ["medium", "high"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
            newline="\n",
        )

        disc = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        coder = next(m for m in disc["models"] if m["slug"] == "demo/coder-v1")
        self.assertFalse(coder.get("orchestrator_excluded"))
        self.assertFalse(coder.get("excluded"))
        self.assertEqual(coder.get("tool_mode"), "native")
        self.assertIs(coder.get("supports_search_tool"), True)

        orch = next(m for m in disc["models"] if m["slug"] == "demo/orchestrator-v1")
        self.assertTrue(orch.get("orchestrator_excluded"))
        self.assertTrue(orch.get("excluded"))
        self.assertEqual(orch.get("tool_mode"), "xml")
        self.assertIs(orch.get("supports_search_tool"), False)

        with self.assertRaises(ValueError):
            codex_catalog.resolve_effective_run_config(
                self.codex_home,
                self.data_dir,
                cli_model="demo/orchestrator-v1",
            )

        codex_catalog.save_workbench_config({"exclude_orchestrator_models": False}, self.data_dir)
        allowed = codex_catalog.resolve_effective_run_config(
            self.codex_home,
            self.data_dir,
            cli_model="demo/orchestrator-v1",
        )
        self.assertEqual(allowed["effective"]["model"], "demo/orchestrator-v1")

    def test_v111_subagent_prefix_exec_env_git_safe_directory_and_short_title(self) -> None:
        prefix = codex_catalog.SUBAGENT_ROLE_PREFIX
        prefix_lower = prefix.lower()
        self.assertIn("before", prefix_lower)
        self.assertIn("blocked", prefix_lower)
        self.assertTrue(
            any(tok in prefix_lower for tok in ("reference", "context")),
            f"SUBAGENT_ROLE_PREFIX should instruct reading reference/context files: {prefix!r}",
        )
        for name, text in (("SUBAGENT_ROLE_PREFIX", codex_catalog.SUBAGENT_ROLE_PREFIX),
                           ("NESTED_SUBAGENT_PREFIX", codex_catalog.NESTED_SUBAGENT_PREFIX)):
            low = text.lower()
            self.assertIn("msedge.exe", low, f"{name} must prohibit headless Edge inside Windows restricted sandbox")
            self.assertIn("chrome.exe", low, f"{name} must prohibit headless Chrome inside Windows restricted sandbox")

        git_keys = (
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_KEY_0",
            "GIT_CONFIG_VALUE_0",
            "GIT_CONFIG_KEY_1",
            "GIT_CONFIG_VALUE_1",
        )
        saved_env = {k: os.environ.get(k) for k in git_keys}
        try:
            for k in git_keys:
                os.environ.pop(k, None)
            env_fresh = codex_run.build_exec_env()
            self.assertNotIn("GIT_CONFIG_COUNT", env_fresh)
            self.assertNotIn("GIT_CONFIG_KEY_0", env_fresh)

            os.environ["GIT_CONFIG_COUNT"] = "1"
            os.environ["GIT_CONFIG_KEY_0"] = "user.name"
            os.environ["GIT_CONFIG_VALUE_0"] = "Tester"
            self.assertEqual(codex_run.build_exec_env()["GIT_CONFIG_COUNT"], "1")
            repo_root = self.root.resolve()
            env_append = codex_run.build_exec_env(repo_root)
            self.assertEqual(env_append["GIT_CONFIG_COUNT"], "2")
            self.assertEqual(env_append["GIT_CONFIG_KEY_0"], "user.name")
            self.assertEqual(env_append["GIT_CONFIG_VALUE_0"], "Tester")
            self.assertEqual(env_append["GIT_CONFIG_KEY_1"], "safe.directory")
            self.assertEqual(env_append["GIT_CONFIG_VALUE_1"], repo_root.as_posix())
        finally:
            for k, old_val in saved_env.items():
                if old_val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_val

        self.assertEqual(codex_run.derive_short_title("任务：实现登录接口"), "实现登录接口")
        self.assertEqual(codex_run.derive_short_title("[Tag] Fix auth bug"), "Fix auth bug")
        self.assertEqual(
            codex_run.derive_short_title("Task: Refactor cache layer", limit=32),
            "Refactor cache layer",
        )
        default_capped = codex_run.derive_short_title("Task: Refactor cache layer")
        self.assertLessEqual(len(default_capped), 16)
        self.assertFalse(default_capped.startswith("Task:"))
        capped = codex_run.derive_short_title("Task: " + ("X" * 120))
        self.assertFalse(capped.startswith("Task:"))
        self.assertGreater(len(capped), 0)
        self.assertLessEqual(len(capped), 16)

    def test_probe_minimal_strips_optional_overrides_without_changing_other_launches(self) -> None:
        (self.codex_home / "config.toml").write_text(
            'model = "model"\ncli_auth_credentials_store = "keyring"\nweb_search = "live"\n'
            '[mcp_servers.example]\ncommand = "do-not-run"\n'
            '[shell_environment_policy.set]\nDEMO_SECRET = "not-in-probe"\n',
            encoding="utf-8",
        )
        codex_catalog.save_workbench_config({"mapping": {"forwarded_mcp_servers": ["example"],
                                                        "allow_nested_subagents": True,
                                                        "extra_whitelist_keys": ["web_search"]}}, self.data_dir)
        overrides, minimal = codex_catalog.collect_isolated_overrides(
            self.codex_home, self.data_dir, extra_instructions="not-in-probe", probe_minimal=True,
        )
        overrides = dict(overrides)
        self.assertEqual(overrides["cli_auth_credentials_store"], "keyring")
        self.assertEqual(overrides["web_search"], "disabled")
        self.assertFalse(overrides["features.multi_agent"])
        self.assertEqual(overrides["developer_instructions"],
                         "You are responding to a minimal connectivity check. Reply briefly with OK.")
        self.assertFalse(any(key.startswith(("mcp_servers.", "shell_environment_policy."))
                             for key in minimal["whitelisted_keys"]))

        capabilities = {"probed": True, "flags": [*codex_run._DEFAULT_RUN_CAPABILITIES, "thread_source"], "resume_flags": []}
        with (mock.patch.object(codex_run, "probe_cli_capabilities", return_value=capabilities),
              mock.patch.object(codex_run, "is_git_repo", return_value=False) as git):
            paths = {"codex_home": self.codex_home, "data_dir": self.data_dir}
            ordinary, _ = codex_run.build_codex_command("codex", self.root, self.root / "out", check_git=False, **paths)
            probe, _ = codex_run.build_codex_command("codex", self.root, self.root / "out", check_git=False,
                                                     probe_minimal=True, **paths)
            git.assert_not_called()
            self.assertNotIn("--skip-git-repo-check", ordinary)
            self.assertIn("--skip-git-repo-check", probe)
            self.assertIn("mcp_servers.example.command=\"do-not-run\"", ordinary)
            ordinary, _ = codex_run.build_codex_command("codex", self.root, self.root / "out", check_git=True, **paths)
            git.assert_called_once_with(self.root)
            self.assertIn("--skip-git-repo-check", ordinary)

    def test_timeout_settings_accept_only_bounded_integers(self) -> None:
        for key in ("worker_timeout_sec", "idle_timeout_sec"):
            self.assertEqual(codex_catalog.load_workbench_config(self.data_dir)["mapping"][key], 0)
            for bad in (-1, 86401, False, 1.5, "100", None):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    codex_catalog.save_workbench_config({"mapping": {key: bad}}, self.data_dir)
            saved = codex_catalog.save_workbench_config({"mapping": {key: 86400}}, self.data_dir)
            self.assertEqual(saved["mapping"][key], 86400)

    def test_isolation_redacts_urls_and_disallows_policy_override(self) -> None:
        server_id = "sample-service"
        endpoint = "https://sample-user:sample-pass@example.invalid/api?api_key=sample-key#private"
        safe_url = "https://example.invalid/api"
        (self.codex_home / "config.toml").write_text(
            f'''approval_policy = "always"
sandbox_mode = "danger-full-access"
"features.multi_agent_v2" = true
sample_pref = "safe"
model_provider = "provider-fixture"
[model_providers.provider-fixture]
base_url = "{endpoint}"
[mcp_servers.{server_id}]
url = "{endpoint}"
''', encoding="utf-8",
        )
        for key in ("approval_policy", "sandbox_mode", "features.multi_agent_v2", "agents",
                    "model", "model_provider", "developer_instructions", "foo..bar", "../x"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                codex_catalog.save_workbench_config({"mapping": {"extra_whitelist_keys": [key]}}, self.data_dir)
        cfg = {"mapping": {"extra_whitelist_keys": ["sample_pref", "approval_policy", "sandbox_mode",
                                                    "features.multi_agent_v2"],
                           "forwarded_mcp_servers": [server_id]}}
        (self.data_dir / "workbench-config.json").write_text(json.dumps(cfg), encoding="utf-8")
        disc = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        self.assertEqual(disc["providers"][0]["base_url"], safe_url)
        self.assertEqual(disc["mcp_servers"][0]["url"], safe_url)
        # Credential-bearing provider base_url is rejected instead of entering argv or config.toml
        with self.assertRaisesRegex(ValueError, "must not embed credentials"):
            codex_catalog.collect_isolated_overrides(self.codex_home, self.data_dir)
        (self.codex_home / "config.toml").write_text(
            f'''approval_policy = "always"
sandbox_mode = "danger-full-access"
"features.multi_agent_v2" = true
sample_pref = "safe"
model_provider = "provider-fixture"
[model_providers.provider-fixture]
base_url = "{safe_url}"
[mcp_servers.{server_id}]
url = "{endpoint}"
''', encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "mcp_servers.*url must not embed credentials"):
            codex_catalog.collect_isolated_overrides(self.codex_home, self.data_dir)
        config = self.codex_home / "config.toml"
        config.write_text(config.read_text(encoding="utf-8").replace(endpoint, safe_url), encoding="utf-8", newline="\n")
        values, meta = codex_catalog.collect_isolated_overrides(self.codex_home, self.data_dir)
        overrides = dict(values)
        self.assertEqual(overrides["approval_policy"], "never")
        self.assertEqual(overrides["sandbox_mode"], "workspace-write")
        for key in ("features.multi_agent", "features.multi_agent_v2", "agents.enabled"):
            self.assertIs(overrides[key], False)
        self.assertEqual(overrides["sample_pref"], "safe")
        self.assertEqual(overrides["model_providers.provider-fixture.base_url"], safe_url)
        self.assertEqual(overrides[f"mcp_servers.{server_id}.url"], safe_url)
        self.assertEqual(meta["redacted_overrides"][f"mcp_servers.{server_id}.url"], safe_url)
        for key in ("model_providers.provider-fixture.base_url", f"mcp_servers.{server_id}.url"):
            self.assertEqual(codex_run.sanitize_command_for_meta(["-c", f'{key}="{endpoint}"'], False),
                             ["-c", f'{key}="{safe_url}"'])
        self.assertEqual(codex_catalog.redact_url(safe_url + "?page=2#private"), safe_url + "?page=2")

    def test_excluded_default_is_skipped_but_explicit_override_is_blocked(self) -> None:
        excluded, fallback = "excluded-fixture", "fallback-fixture"
        (self.codex_home / "config.toml").write_text(f'model = "{fallback}"\n', encoding="utf-8")
        codex_catalog.save_workbench_config(
            {"defaults": {"model": excluded}, "excluded_models": [excluded]}, self.data_dir
        )
        automatic = codex_catalog.resolve_effective_run_config(self.codex_home, self.data_dir)
        self.assertEqual(automatic["effective"]["model"], fallback)
        self.assertFalse(automatic["default_model_blocked"])
        with self.assertRaisesRegex(ValueError, "excluded_models"):
            codex_catalog.resolve_effective_run_config(self.codex_home, self.data_dir, cli_model=excluded)
        explicit = codex_catalog.resolve_effective_run_config(
            self.codex_home, self.data_dir, cli_model=excluded, enforce_excluded_guard=False
        )
        self.assertEqual(explicit["effective"]["model"], excluded)
        self.assertIn("excluded_models", " ".join(explicit["warnings"]))
        codex_catalog.save_workbench_config({"excluded_models": [excluded, fallback]}, self.data_dir)
        blocked = codex_catalog.resolve_effective_run_config(self.codex_home, self.data_dir)
        self.assertIsNone(blocked["effective"]["model"])
        self.assertIs(blocked["default_model_blocked"], True)
        discovered = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        self.assertIs(discovered["default_model_blocked"], True)
        self.assertIs(discovered["catalog_empty"], False)
        no_catalog = codex_catalog.discover_models_and_config(self.root / "empty-home", self.data_dir)
        self.assertEqual(no_catalog["models"], [])
        self.assertIs(no_catalog["catalog_empty"], True)
        codex_catalog.save_workbench_config({"custom_models": [{"slug": "selectable"}]}, self.data_dir)
        filtered = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir, query="no-match")
        self.assertEqual(filtered["models"], [])
        self.assertIs(filtered["catalog_empty"], False)

    def test_data_receipt_atomic_creation_and_valid_receipt_preservation(self) -> None:
        data_dir = self.root / "new-data"
        path = codex_catalog.ensure_data_receipt(data_dir)
        self.assertEqual(path, data_dir / ".agy-codex-data.json")
        receipt = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(codex_catalog.is_valid_data_receipt(data_dir))
        self.assertEqual(set(receipt), {"product", "schema_version", "created_at"})
        self.assertEqual(receipt["product"], "agy-codex")
        self.assertIs(type(receipt["schema_version"]), int)
        self.assertEqual(receipt["schema_version"], 1)
        self.assertTrue(receipt["created_at"].endswith("Z"))
        stamp = datetime.fromisoformat(receipt["created_at"][:-1] + "+00:00")
        self.assertLess(abs((datetime.now(timezone.utc) - stamp).total_seconds()), 60)
        original = path.read_bytes() + b" "
        path.write_bytes(original)
        codex_catalog.save_workbench_config({"enabled": False}, data_dir)
        self.assertEqual(codex_catalog.ensure_data_receipt(data_dir), path)
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue((data_dir / ".workbench-config.lock").is_file())

    def test_only_known_default_data_entries_allow_legacy_receipt_migration(self) -> None:
        home = self.root / "home"
        default = home / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
        custom = self.root / "agy-codex"
        for directory in (default, custom):
            (directory / "runs").mkdir(parents=True)
            (directory / "update-check.json").touch()
            (directory / "update-lock.guard").touch()
        unknown = default / "unknown.txt"
        unknown.touch()
        with mock.patch.object(Path, "home", return_value=home):
            for directory in (default, custom):
                with self.assertRaisesRegex(ValueError, "Refusing to claim non-empty directory"):
                    codex_catalog.ensure_data_receipt(directory)
                self.assertFalse((directory / ".workbench-config.lock").exists())
                self.assertFalse((directory / codex_catalog.DATA_RECEIPT_FILENAME).exists())
            unknown.unlink()
            self.assertTrue(codex_catalog.ensure_data_receipt(default).is_file())
            self.assertTrue(codex_catalog.is_valid_data_receipt(default))
            self.assertFalse(codex_catalog.is_valid_data_receipt(custom))
            with self.assertRaisesRegex(ValueError, "Refusing to claim non-empty directory"):
                codex_catalog.save_workbench_config({}, custom)
            self.assertFalse((custom / ".workbench-config.lock").exists())

    def test_data_receipt_rejects_symlinks(self) -> None:
        path = self.data_dir / codex_catalog.DATA_RECEIPT_FILENAME
        target = self.root / "unrelated.json"
        target.write_text("{}", encoding="utf-8")
        try:
            path.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"Symlinks not available: {exc}")
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            codex_catalog.ensure_data_receipt(self.data_dir)
        self.assertEqual(target.read_text(encoding="utf-8"), "{}")
        self.assertTrue(path.is_symlink())

    def test_read_install_receipt_valid_and_invalid_formats(self) -> None:
        path = self.root / ".agy-codex-install.json"
        self.assertEqual(codex_catalog.read_install_receipt(self.root), {})
        for invalid in (
            '{', '[]', '{"dataDir": 9}', '{}', '{"name": "other"}', '{"product": "other"}',
            '{"product": "agy-codex", "dataDir": "relative/directory"}',
            '{"product": "agy-codex", "codexHome": " "}',
            '{"product": "agy-codex", "codexHome": null}',
        ):
            with self.subTest(invalid=invalid):
                path.write_text(invalid, encoding="utf-8")
                self.assertEqual(codex_catalog.read_install_receipt(self.root), {})
        receipt = {"name": "agy-codex", "codexHome": str(self.codex_home), "dataDir": str(self.data_dir)}
        path.write_text(json.dumps(receipt), encoding="utf-8-sig")
        self.assertEqual(codex_catalog.read_install_receipt(self.root), receipt)
        with mock.patch.object(codex_catalog, "__file__", str(self.root / "server" / "codex_catalog.py")):
            self.assertEqual(codex_catalog.read_install_receipt(), receipt)

    def test_read_install_receipt_rejects_linked_receipt(self) -> None:
        path = self.root / ".agy-codex-install.json"
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"product": "agy-codex"}), encoding="utf-8")
        try:
            path.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"Symlinks not available: {exc}")
        self.assertEqual(codex_catalog.read_install_receipt(self.root), {})

    def test_install_receipt_validates_optional_ui_layout(self) -> None:
        path = self.root / ".agy-codex-install.json"
        for layout in ("mcp-default", "mcp-only", "sidecar-capsule", "sidecar", " sidecar-capsule", None, {}, 42):
            with self.subTest(layout=layout):
                receipt = {"product": "agy-codex", "uiLayout": layout}
                path.write_text(json.dumps(receipt), encoding="utf-8")
                expected = receipt if layout in ("mcp-default", "mcp-only", "sidecar-capsule") else {}
                self.assertEqual(codex_catalog.read_install_receipt(self.root), expected)

    def _sidecar_heartbeat(self) -> dict:
        fingerprint = hashlib.sha256(str(self.data_dir.resolve()).encode("utf-8")).hexdigest()[:16]
        self.assertEqual(codex_catalog.data_dir_fingerprint(self.data_dir), fingerprint)
        return {
            "product": "agy-codex", "layout": "sidecar-capsule", "data_dir_hash": fingerprint,
            "updated_at": 1000, "ttl_sec": 120, "pid": 123, "instance_id": "test-instance",
        }

    def test_sidecar_heartbeat_requires_fresh_same_root_metadata_and_live_pid(self) -> None:
        path = self.data_dir / codex_catalog.SIDECAR_READY_FILENAME
        check = codex_catalog.check_sidecar_ready
        missing = check(self.data_dir, now=1000)
        self.assertFalse(missing["ready"])
        self.assertIsNone(missing["link"])
        self.assertTrue(missing["reason"])
        heartbeat = self._sidecar_heartbeat()
        path.write_text(json.dumps({**heartbeat, "token": "fixture-secret", "port": 9876}), encoding="utf-8")
        alive = mock.Mock(return_value=True)
        self.assertEqual(check(self.data_dir, now=1120, pid_alive_fn=alive), {
            "ready": True, "reason": None, "instance_id": "test-instance", "age_sec": 120.0,
            "link": "[Open Agy Codex](sidecar://agy-codex/workbench/)", "host_mcp_status": None,
        })
        alive.assert_called_once_with(123)
        self.assertEqual(check(self.data_dir, now=1000)["age_sec"], 0.0)
        other_root = self.root / "other-data"
        other_root.mkdir()
        (other_root / path.name).write_bytes(path.read_bytes())
        self.assertFalse(check(other_root, now=1000)["ready"])
        for now, pid_alive_fn in ((999.9, None), (1120.1, None), (1000, lambda _: False),
                                  (1000, mock.Mock(side_effect=ProcessLookupError))):
            with self.subTest(now=now, predicate=pid_alive_fn):
                result = check(self.data_dir, now=now, pid_alive_fn=pid_alive_fn)
                self.assertFalse(result["ready"])
                self.assertIsNone(result["link"])
                self.assertTrue(result["reason"])
        for field, invalid in (
            ("product", "other"), ("layout", "mcp-default"), ("pid", 0), ("pid", True), ("pid", 1.5),
            ("updated_at", "1000"), ("updated_at", True), ("updated_at", float("inf")),
            ("ttl_sec", 121), ("ttl_sec", -1), ("ttl_sec", True), ("ttl_sec", "120"),
        ):
            with self.subTest(field=field, invalid=invalid):
                path.write_text(json.dumps({**heartbeat, field: invalid}), encoding="utf-8")
                result = check(self.data_dir, now=1000)
                self.assertFalse(result["ready"])
                self.assertIsNone(result["link"])
        path.write_text("{", encoding="utf-8")
        self.assertFalse(check(self.data_dir, now=1000)["ready"])

    def test_sidecar_heartbeat_rejects_link(self) -> None:
        target = self.root / "heartbeat.json"
        target.write_text(json.dumps(self._sidecar_heartbeat()), encoding="utf-8")
        try:
            (self.data_dir / codex_catalog.SIDECAR_READY_FILENAME).symlink_to(target)
        except OSError as exc:
            self.skipTest(f"Symlinks not available: {exc}")
        self.assertFalse(codex_catalog.check_sidecar_ready(self.data_dir, now=1000)["ready"])

    def test_adversarial_review_preset_is_read_only_and_appends_instructions(self) -> None:
        resolved = codex_catalog.resolve_effective_run_config(self.codex_home, self.data_dir, preset="adversarial-review")
        self.assertEqual(resolved["effective"]["effort"], "high")
        self.assertEqual(resolved["effective"]["mode"], "read-only")
        instructions = codex_catalog.ADVERSARIAL_REVIEW_INSTRUCTIONS
        self.assertEqual(resolved["preset_instructions"], instructions)
        self.assertTrue(instructions.startswith("[ADVERSARIAL REVIEW v1]"))
        self.assertIn("status='done'", instructions)
        self.assertIsNone(codex_catalog.resolve_effective_run_config(self.codex_home, self.data_dir)["preset_instructions"])
        self.assertEqual(codex_catalog.build_worker_developer_instructions({}, extra_instructions="First\n second"),
                         codex_catalog.DEFAULT_DEVELOPER_INSTRUCTIONS + " First second")
        for extra in ("Check local invariants.\nRecord evidence.", instructions):
            overrides, _ = codex_catalog.collect_isolated_overrides(
                self.codex_home, self.data_dir, preset="adversarial-review", extra_instructions=extra,
            )
            values = dict(overrides)
            self.assertEqual(values["sandbox_mode"], "read-only")
            self.assertIn(" ".join(extra.split()), values["developer_instructions"])
            self.assertNotIn("\n", values["developer_instructions"])
            self.assertEqual(values["developer_instructions"].count(instructions), 1)
        codex_catalog.save_workbench_config({"presets": {"adversarial-review": {"mode": "write"}}}, self.data_dir)
        resolved = codex_catalog.resolve_effective_run_config(self.codex_home, self.data_dir, preset="adversarial-review")
        self.assertEqual(resolved["mode"], "read-only")
        with self.assertRaisesRegex(ValueError, "Preset 'adversarial-review' is strictly read-only"):
            codex_catalog.resolve_effective_run_config(
                self.codex_home, self.data_dir, preset="adversarial-review", cli_mode="write",
            )

    def test_nonempty_legacy_presets_receive_new_defaults_and_keep_overrides(self) -> None:
        codex_catalog.ensure_data_receipt(self.data_dir)
        path = self.data_dir / "workbench-config.json"
        legacy = {"presets": {"coding": {"label": "Custom coding", "effort": "low"}, "audit": {"model": "sample"}}}
        path.write_text(json.dumps(legacy), encoding="utf-8")
        loaded = codex_catalog.load_workbench_config(self.data_dir)
        self.assertEqual(loaded["presets"]["adversarial-review"], codex_catalog.DEFAULT_PRESETS["adversarial-review"])
        self.assertEqual(loaded["presets"]["coding"]["label"], "Custom coding")
        self.assertEqual(loaded["presets"]["coding"]["effort"], "low")
        self.assertEqual(loaded["presets"]["audit"]["model"], "sample")
        path.write_text(json.dumps({**legacy, "disabled_presets": ["adversarial-review", "fast"]}), encoding="utf-8")
        for config in (codex_catalog.load_workbench_config(self.data_dir),
                       codex_catalog.save_workbench_config({"enabled": False}, self.data_dir)):
            self.assertIn("adversarial-review", config["presets"])
            self.assertIn("fast", config["presets"])
            self.assertNotIn("adversarial-review", codex_catalog.active_presets(config))
            self.assertNotIn("fast", codex_catalog.active_presets(config))
            self.assertIn("audit", config["presets"])
        restored = codex_catalog.save_workbench_config({"disabled_presets": ["debug"]}, self.data_dir)
        self.assertIn("adversarial-review", restored["presets"])
        self.assertNotIn("debug", codex_catalog.active_presets(restored))
        explicit = codex_catalog.save_workbench_config(
            {"disabled_presets": ["review"], "presets": {"review": {"label": "Explicit review"}}}, self.data_dir,
        )
        self.assertEqual(explicit["presets"]["review"]["label"], "Explicit review")
        for invalid in ("review", None, [1], ["review", False]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "disabled_presets"):
                codex_catalog.save_workbench_config({"disabled_presets": invalid}, self.data_dir)

    def test_disabled_preset_keeps_custom_definition_and_cannot_dispatch(self) -> None:
        customized = {"model": "sample", "effort": "low", "provider": "gateway"}
        codex_catalog.save_workbench_config({"presets": {"review": customized}}, self.data_dir)
        disabled = codex_catalog.save_workbench_config({"disabled_presets": ["review", " review "]}, self.data_dir)
        self.assertEqual(disabled["disabled_presets"], ["review"])
        catalog = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        self.assertNotIn("review", catalog["presets"])
        self.assertNotIn("review", codex_catalog.active_presets(disabled))
        self.assertEqual(catalog["workbench_config"]["presets"]["review"], disabled["presets"]["review"])
        with self.assertRaisesRegex(ValueError, "Unknown preset"):
            codex_catalog.resolve_effective_run_config(self.codex_home, self.data_dir, preset="review")
        restored = codex_catalog.save_workbench_config({"disabled_presets": []}, self.data_dir)
        active = codex_catalog.active_presets(restored)["review"]
        self.assertEqual({key: active[key] for key in customized}, customized)

    def test_private_home_receipt_does_not_claim_overlapping_or_nonempty_directory(self) -> None:
        catalog = codex_catalog
        catalog.ensure_data_receipt(self.data_dir)
        private = catalog.get_private_codex_home(self.data_dir)
        for source in (private, private / "personal", self.data_dir):
            with self.subTest(source=source):
                expected = "Private CODEX_HOME overlaps personal CODEX_HOME."
                self.assertEqual(catalog.can_use_private_codex_home(source, self.data_dir), (False, expected))
                with self.assertRaisesRegex(ValueError, "overlaps"):
                    catalog.ensure_private_codex_home(self.data_dir, source)
        private.mkdir()
        personal = private / "auth.json"
        personal.write_text("do not claim", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "valid ownership receipt"):
            catalog.ensure_private_codex_home(self.data_dir, self.codex_home)
        self.assertFalse(catalog.is_managed_private_codex_home(private))
        personal.unlink()
        self.assertEqual(catalog.ensure_private_codex_home(self.data_dir, self.codex_home), private.resolve())
        self.assertTrue(catalog.is_managed_private_codex_home(private))
        self.assertEqual(catalog.ensure_private_codex_home(self.data_dir, self.codex_home), private.resolve())

    def test_private_home_receipts_map_default_and_named_homes_and_filter_invalid_markers(self) -> None:
        catalog = codex_catalog
        default = catalog.get_private_codex_home(self.data_dir)
        self.assertEqual(catalog.get_private_codex_home_by_id(str(self.data_dir)), default)
        default.mkdir()
        old = {"plugin": "agy-codex", "schema": 1, "kind": "private-codex-home",
               "created_at": "2026-01-01T00:00:00Z"}
        (default / catalog.PRIVATE_HOME_RECEIPT).write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(catalog.ensure_private_codex_home_with_receipt(self.data_dir, self.codex_home),
                         (default.resolve(), "default"))
        named = self.data_dir / "private_homes" / "relay-1"
        self.assertEqual(catalog.ensure_private_codex_home_with_receipt(str(self.data_dir), str(self.codex_home),
                                                                        home_id="relay-1"),
                         (named.resolve(), "relay-1"))
        marker_path = named / catalog.PRIVATE_HOME_RECEIPT
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        self.assertEqual({k: marker[k] for k in old if k != "created_at"},
                         {k: old[k] for k in old if k != "created_at"})
        self.assertEqual((marker["product"], marker["home_id"]), ("agy-codex", "relay-1"))
        self.assertTrue(catalog.is_managed_private_codex_home(named))
        catalog.ensure_private_codex_home_with_receipt(self.data_dir, self.codex_home, home_id="relay-1")
        self.assertEqual(json.loads(marker_path.read_text(encoding="utf-8")), marker)
        duplicate = named.with_name("copy")
        duplicate.mkdir()
        (duplicate / catalog.PRIVATE_HOME_RECEIPT).write_text(json.dumps(marker), encoding="utf-8")
        receipts = catalog.list_private_home_receipts(self.data_dir)
        self.assertEqual([(row["home_id"], row["path"]) for row in receipts],
                         [("default", default), ("relay-1", named)])
        self.assertEqual(receipts[0]["created_at"], old["created_at"])
        for home_id in ("", "..", "../safe", "a:b", r"a\b", "con", "lpt1", "a" * 65):
            with self.subTest(home_id=home_id), self.assertRaisesRegex(ValueError, "ID"):
                catalog.get_private_codex_home_by_id(self.data_dir, home_id)
        with self.assertRaisesRegex(ValueError, "overlaps"):
            catalog.ensure_private_codex_home_with_receipt(self.data_dir, named / "personal", home_id="relay-1")
        origin = {"OPENAI_API_KEY": "fixture"}
        self.assertTrue(catalog.can_use_private_codex_home(default, self.data_dir, env=origin, home_id="relay-1")[0])
        self.assertFalse(catalog.can_use_private_codex_home(named, self.data_dir, env=origin, home_id="relay-1")[0])

    def test_browser_and_computer_features_are_hard_disabled_in_both_isolation_modes(self) -> None:
        catalog = codex_catalog
        protected = ("features.browser_use", "features.computer_use", "features.multi_agent", "features.multi_agent_v2",
                     "features.multi_agent_future", "agents.enabled", "features", "agents",
                     "features.browser_use.enabled", "features.computer_use.enabled")
        for key in protected:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Reserved or invalid"):
                catalog.save_workbench_config({"mapping": {"extra_whitelist_keys": [key]}}, self.data_dir)
        resolved = catalog.resolve_effective_run_config(self.codex_home, self.data_dir)
        resolved["wb_cfg"]["mapping"]["extra_whitelist_keys"] = [*protected, "safe_flag", 5]
        resolved["base_cfg"].update(dict.fromkeys((*protected, "safe_flag"), True))
        resolved["worker_cfg"].update(dict.fromkeys(protected, True))
        for minimal in (False, True):
            with self.subTest(probe=minimal):
                values, meta = catalog.collect_isolated_overrides(probe_minimal=minimal, resolved_config=resolved)
                overrides = dict(values)
                for key in protected[:4] + ("agents.enabled",):
                    self.assertIs(overrides[key], False)
                    self.assertIs(meta["redacted_overrides"][key], False)
                for key in protected[4:5] + protected[6:]:
                    self.assertNotIn(key, overrides)
                self.assertEqual("safe_flag" in overrides, not minimal)

    def test_private_codex_home_eligibility_uses_active_provider_and_copies_nothing(self) -> None:
        catalog = codex_catalog
        self.assertEqual(catalog.load_workbench_config(self.data_dir)["mapping"]["subagent_storage_mode"], "private")
        saved = catalog.save_workbench_config({"mapping": {"subagent_storage_mode": "shared"}}, self.data_dir)
        self.assertEqual(saved["mapping"]["subagent_storage_mode"], "shared")
        self.assertEqual(catalog.load_workbench_config(self.data_dir)["mapping"]["subagent_storage_mode"], "shared")
        private_home = catalog.get_private_codex_home(str(self.data_dir))
        self.assertEqual(private_home, self.data_dir / "codex_home")
        login = self.codex_home / "auth.json"
        oauth = '{"tokens": {"access_token": "fixture-personal-oauth"}}'
        login.write_text(oauth, encoding="utf-8")
        config = self.codex_home / "config.toml"
        gateway = 'model_provider = "relay"\n[model_providers.relay]\nbase_url = "https://relay.invalid"\n'
        for text, env, source in (
            (gateway + 'env_key = "RELAY_KEY"\n', {"RELAY_KEY": "fixture-env"}, "provider_env_key"),
            (gateway + 'experimental_bearer_token = "fixture-token"\n', {}, "experimental_bearer_token"),
            (gateway + 'api_key = "fixture-apikey"\n', {}, "api_key"),
            (gateway + 'requires_openai_auth = false\n', {}, "anonymous_endpoint"),
            ("", {"CODEX_API_KEY": "fixture-codex"}, "CODEX_API_KEY"),
            ("", {"OPENAI_API_KEY": "fixture-openai"}, "OPENAI_API_KEY"),
        ):
            with self.subTest(source=source):
                config.write_text(text, encoding="utf-8")
                resolved = catalog.resolve_effective_run_config(self.codex_home, self.data_dir)
                self.assertEqual(catalog.can_use_private_codex_home(self.codex_home, self.data_dir, cfg=resolved, env=env),
                                 (True, f"private_isolated:{source}"))
        config.write_text("", encoding="utf-8")
        ok, reason = catalog.can_use_private_codex_home(self.codex_home, self.data_dir, env={})
        self.assertFalse(ok)
        self.assertIn("auth.json", reason)
        self.assertIn("shared", reason)
        self.assertNotIn("fixture-personal-oauth", reason)
        self.assertFalse(private_home.exists())
        self.assertEqual(login.read_text(encoding="utf-8"), oauth)
        login.write_text("{}", encoding="utf-8")
        config.write_text('cli_auth_credentials_store = "keyring"\n', encoding="utf-8")
        ok, reason = catalog.can_use_private_codex_home(self.codex_home, self.data_dir, env={})
        self.assertFalse(ok)
        self.assertIn("keyring", reason)
        config.write_text(gateway + 'env_key = "RELAY_KEY"\n', encoding="utf-8")
        self.assertFalse(catalog.can_use_private_codex_home(self.codex_home, self.data_dir, env={})[0])

    def test_workbench_rejects_same_invalid_enums_on_load_and_save(self) -> None:
        codex_catalog.ensure_data_receipt(self.data_dir)
        path = self.data_dir / "workbench-config.json"
        for section, key, value in (
            ("defaults", "mode", "readonly"), ("defaults", "config_mode", "isolated-profile"),
            ("mapping", "catalog_mode", "automatic"), ("mapping", "effort_policy", "clamp"),
            ("mapping", "context_window_policy", "forward"), ("defaults", "mode", None),
            ("mapping", "subagent_storage_mode", "personal"), ("mapping", "subagent_storage_mode", " shared"),
            ("mapping", "subagent_storage_mode", False), ("mapping", "subagent_storage_mode", None),
        ):
            with self.subTest(field=f"{section}.{key}", value=value):
                bad = {section: {key: value}}
                encoded = json.dumps(bad).encode()
                path.write_bytes(encoded)
                loaded = codex_catalog.load_workbench_config(self.data_dir)
                self.assertFalse(loaded["enabled"])
                self.assertFalse(loaded["intercept_native_subagents"])
                self.assertIn(f"{section}.{key}", loaded["_config_error"])
                with self.assertRaisesRegex(ValueError, "repair it before saving"):
                    codex_catalog.save_workbench_config({"enabled": True}, self.data_dir)
                self.assertEqual(path.read_bytes(), encoded)
                path.unlink()
                with self.assertRaisesRegex(ValueError, f"Invalid {section}.{key}"):
                    codex_catalog.save_workbench_config(bad, self.data_dir)
                self.assertFalse(path.exists())

    def test_workbench_corrupt_configs_are_preserved_and_bom_supported(self) -> None:
        codex_catalog.ensure_data_receipt(self.data_dir)
        path = self.data_dir / "workbench-config.json"
        for contents in (b'{', b'[]', b'null', b'{"mapping": []}', b'{"enabled": "false"}',
                         b'{"defaults": {"model": 7}}', b'{"mapping": {"allow_nested_subagents": "false"}}',
                         b'{"mapping": {"auto_check_updates": "false"}}', b'{"excluded_models": [9]}',
                         b'{"mapping": {"native_passthrough_subagents": [false]}}',
                         b'{"disabled_presets": "review"}', b'{"disabled_presets": [42]}',
                         b'{"unknown": NaN}', bytes([255])):
            with self.subTest(contents=contents):
                path.write_bytes(contents)
                cfg = codex_catalog.load_workbench_config(self.data_dir)
                self.assertIs(cfg["enabled"], False)
                self.assertIs(cfg["intercept_native_subagents"], False)
                self.assertTrue(cfg["_config_error"])
                with self.assertRaisesRegex(ValueError, "repair it before saving"):
                    codex_catalog.save_workbench_config({"enabled": True}, self.data_dir)
                self.assertEqual(path.read_bytes(), contents)
        path.write_text('{"enabled": false}', encoding="utf-8-sig")
        cfg = codex_catalog.load_workbench_config(self.data_dir)
        self.assertNotIn("_config_error", cfg)
        self.assertIs(cfg["enabled"], False)
        self.assertIs(cfg["mapping"]["auto_check_updates"], True)
        saved = codex_catalog.save_workbench_config({"mapping": {"auto_check_updates": False}}, self.data_dir)
        self.assertIs(saved["mapping"]["auto_check_updates"], False)
        self.assertIs(codex_catalog.load_workbench_config(self.data_dir)["mapping"]["auto_check_updates"], False)
        with self.assertRaises(ValueError):
            codex_catalog.save_workbench_config({"mapping": {"auto_check_updates": "false"}}, self.data_dir)
        self.assertIs(codex_catalog._parse_strict_bool("false", False), False)
        self.assertIs(codex_catalog._parse_strict_bool("false", True), True)

    def test_workbench_partial_saves_are_serialized_across_processes(self) -> None:
        codex_catalog.save_workbench_config({}, self.data_dir)
        script = '''
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import codex_catalog as catalog
started = Path(sys.argv[4])
data_dir = Path(sys.argv[2])
load = catalog.load_workbench_config
def delayed_load(path):
    config = load(path)
    if started.name == "first-loaded":
        started.touch()
        deadline = time.monotonic() + 4
        while not (started.parent / "second-started").is_file():
            if time.monotonic() > deadline:
                raise RuntimeError("concurrent save did not start")
            time.sleep(0.01)
        time.sleep(0.25)
    return config
catalog.load_workbench_config = delayed_load
if started.name == "second-started":
    started.touch()
catalog.save_workbench_config(json.loads(sys.argv[3]), data_dir)
'''
        prefix = [sys.executable, "-c", script, str(SERVER_DIR), str(self.data_dir)]
        first_ready = self.root / "first-loaded"
        with subprocess.Popen([*prefix, '{"enabled": false}', str(first_ready)]) as first:
            try:
                deadline = time.monotonic() + 5
                while not first_ready.is_file() and first.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(first_ready.is_file(), "first writer did not reach its read")
                second = subprocess.run(
                    [*prefix, '{"mapping": {"auto_check_updates": false}}', str(self.root / "second-started")],
                    timeout=8, check=True,
                )
                self.assertEqual(second.returncode, 0)
                self.assertEqual(first.wait(timeout=8), 0)
            finally:
                if first.poll() is None:
                    first.kill()
        cfg = codex_catalog.load_workbench_config(self.data_dir)
        self.assertIs(cfg["enabled"], False)
        self.assertIs(cfg["mapping"]["auto_check_updates"], False)

    def test_active_provider_matches_run_resolution_priority(self) -> None:
        base_path = self.codex_home / "config.toml"
        worker_path = self.codex_home / "worker.config.toml"
        base_path.write_text('model = "shared"\nmodel_provider = "base"\n', encoding="utf-8")
        worker_path.write_text('model_provider = "worker"\n', encoding="utf-8")
        for provider, defaults, custom_models, worker_text, base_text in (
            ("workbench", {"provider": "workbench"}, [{"slug": "shared", "provider": "model"}], None, None),
            ("model", {}, [{"slug": "shared", "provider": "model"}], None, None),
            ("worker", {}, [{"slug": "shared"}], None, None),
            ("base", {}, [], '', None),
            ("openai", {}, [], '', ''),
        ):
            with self.subTest(provider=provider):
                if worker_text is not None:
                    worker_path.write_text(worker_text, encoding="utf-8")
                if base_text is not None:
                    base_path.write_text(base_text, encoding="utf-8")
                cfg = {"defaults": defaults, "custom_models": custom_models}
                run = codex_catalog.resolve_effective_run_config(self.codex_home, self.data_dir, workbench_config=cfg)
                for snapshot in (cfg, run):
                    auth = codex_catalog.check_active_provider_auth(self.codex_home, self.data_dir, cfg=snapshot, env={})
                    self.assertEqual(auth["provider"], provider)
                    self.assertEqual(auth["provider"], run["effective"]["provider"])
                    self.assertFalse(auth["ok"])

    def test_active_provider_auth_credential_order_and_secret_free_output(self) -> None:
        base = self.codex_home / "config.toml"
        worker = self.codex_home / "worker.config.toml"
        login = self.codex_home / "auth.json"
        base.write_text(
            'model_provider = "selected"\ncli_auth_credentials_store = "keyring"\n'
            '[model_providers.selected]\nbase_url = "https://selected.invalid"\nenv_key = "BASE_KEY"\n'
            '[model_providers.inactive]\nexperimental_bearer_token = "fake-inactive-secret"\n',
            encoding="utf-8",
        )
        env = {"WORKER_KEY": "fake-env-secret", "CODEX_API_KEY": "fake-codex-secret", "OPENAI_API_KEY": "fake-openai-secret"}
        token_lines = 'experimental_bearer_token = "fake-bearer-secret"\napi_key = "fake-api-secret"\n'

        def select_worker(overrides: str) -> None:
            worker.write_text('[model_providers.selected]\nenv_key = "WORKER_KEY"\n' + overrides, encoding="utf-8")

        def check(status: str, source: str, current_env=None):
            result = codex_catalog.check_active_provider_auth(self.codex_home, self.data_dir, env=current_env or {})
            self.assertEqual(set(result), {"status", "ok", "provider", "source", "detail"})
            self.assertEqual((result["status"], result["ok"], result["source"]), (status, status == "ready", source))
            self.assertNotIn("fake-", json.dumps(result))

        login.write_text('{"tokens": {"access_token": "fake-oauth-secret"}}', encoding="utf-8")
        select_worker(token_lines)
        check("ready", "provider_env_key", env)
        check("ready", "experimental_bearer_token", {**env, "WORKER_KEY": " "})
        select_worker(token_lines.split('\n', 1)[1])
        check("ready", "api_key", {"CODEX_API_KEY": env["CODEX_API_KEY"]})
        select_worker('requires_openai_auth = false\n')
        check("unconfigured", "missing_env:WORKER_KEY", {"CODEX_API_KEY": env["CODEX_API_KEY"]})
        check("unconfigured", "missing_env:WORKER_KEY", {"OPENAI_API_KEY": env["OPENAI_API_KEY"]})
        select_worker('requires_openai_auth = true\n')
        check("unconfigured", "missing_env:WORKER_KEY", {"BASE_KEY": "fake-base-secret"})

        base.write_text(base.read_text(encoding="utf-8").replace('env_key = "BASE_KEY"\n', ''), encoding="utf-8")
        worker.write_text('[model_providers.selected]\nrequires_openai_auth = false\n', encoding="utf-8")
        check("ready", "anonymous_endpoint", env)
        worker.write_text('[model_providers.selected]\nrequires_openai_auth = true\n', encoding="utf-8")
        check("ready", "CODEX_API_KEY", env)
        check("ready", "OPENAI_API_KEY", {"OPENAI_API_KEY": env["OPENAI_API_KEY"]})
        check("ready", "auth.json")
        for invalid in ('{', '[]', '{}', '{"tokens": {}}', '{"OPENAI_API_KEY": " ", "token": false}', '{"auth_mode": "chatgpt"}'):
            with self.subTest(invalid=invalid):
                login.write_text(invalid, encoding="utf-8")
                check("unknown", "keyring")
        base.write_text(base.read_text(encoding="utf-8").replace('"keyring"', '"file"'), encoding="utf-8")
        check("unconfigured", "none")
        worker.write_text('', encoding="utf-8")
        check("unconfigured", "none", env)
        base.write_text('', encoding="utf-8")
        check("ready", "OPENAI_API_KEY", {"OPENAI_API_KEY": env["OPENAI_API_KEY"]})
        login.write_text('{"OPENAI_API_KEY": "fake-login-key"}', encoding="utf-8-sig")
        check("ready", "auth.json")

    def test_redact_proxy_values_and_sensitive_map_values_without_losing_keys(self) -> None:
        proxy = "socks5h://proxy-user:proxy-pass@localhost:1060/v1?signature=hidden#private"
        web = "HTTPS://person:pw@example.invalid/v1?page=3#fragment"
        for proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            with self.subTest(key=proxy_key):
                self.assertEqual(codex_catalog.redact_value_for_key(f"shell_environment_policy.set.{proxy_key}", proxy),
                                 "socks5h://localhost:1060/v1")
        self.assertEqual(codex_catalog.redact_value_for_key("unknown_preference", web), "https://example.invalid/v1?page=3")
        self.assertEqual(codex_catalog.redact_value_for_key("preference", "https://example.invalid/?access-token=raw"),
                         "https://example.invalid/")
        self.assertEqual(codex_catalog.redact_value_for_key('config.env."nested.env_key"', "opaque"), "<redacted>")
        self.assertEqual(codex_catalog.redact_value_for_key("config.http_headers.HTTPS_PROXY", proxy), "<redacted>")
        self.assertEqual(codex_catalog.redact_value_for_key("url_list", [web, proxy]),
                         ["https://example.invalid/v1?page=3", "socks5h://localhost:1060/v1"])
        for section in ("http_headers", "env_http_headers", "env", "query_params", "credentials"):
            with self.subTest(section=section):
                self.assertEqual(codex_catalog.redact_value_for_key(f"config.{section}", {
                    "generic": "raw", "hidden_url": web, "env_key": "ENV_NAME", "nested": {"value": 42},
                }), {"generic": "<redacted>", "hidden_url": "<redacted>", "env_key": "<redacted>",
                     "nested": {"value": "<redacted>"}})
        provider = codex_catalog.redact_value_for_key("model_providers.example-api-key", {
            "env_key": "ENV_NAME", "requires_openai_auth": False,
            "http_headers": {"env_key": "opaque", "requires_openai_auth": "secret"},
        })
        self.assertEqual(provider, {
            "env_key": "ENV_NAME", "requires_openai_auth": False,
            "http_headers": {"env_key": "<redacted>", "requires_openai_auth": "<redacted>"},
        })
        self.assertEqual(codex_catalog.redact_value_for_key("shell_environment_policy.set.env_key", "opaque"),
                         "<redacted>")
        (self.codex_home / "config.toml").write_text(
            f'[shell_environment_policy.set]\nHTTPS_PROXY = "{proxy}"\n', encoding="utf-8"
        )
        secret_env = {}
        values, meta = codex_catalog.collect_isolated_overrides(self.codex_home, self.data_dir, out_secret_env=secret_env)
        key = "shell_environment_policy.set.HTTPS_PROXY"
        self.assertNotIn(key, dict(values))
        self.assertEqual(secret_env["HTTPS_PROXY"], proxy)
        self.assertNotIn("proxy-pass", json.dumps(values))
        self.assertIn("HTTPS_PROXY", meta["env_set_keys"])
        self.assertNotIn("proxy-pass", json.dumps(meta))

    def test_worker_role_migrates_stock_profiles_and_retains_custom_text(self) -> None:
        profile = SERVER_DIR.parents[2] / "profiles" / "worker.config.toml"
        stock = tomllib.loads(profile.read_text(encoding="utf-8"))["developer_instructions"]
        self.assertEqual(" ".join(stock.split()), codex_catalog.DEFAULT_DEVELOPER_INSTRUCTIONS)
        legacy = (
            '[SUBAGENT ROLE DECLARATION / 子代理身份声明] You are a LEAF SUBAGENT; immediately return `blocked`. '
            'Keep the final JSON handoff concise (short summary, key file paths, compact verification notes) '
            'and finish writing it well before timeout. Do not ask interactive follow-up questions, and do not '
            'modify files outside the requested scope. Run concrete verification commands (tests, linters, or '
            'scripts) for every change when possible. Report concise, factual results: changed file paths, '
            'exact verification commands and outcomes, and any remaining risks or blockers.'
        )
        for nested in (False, True):
            policy = codex_catalog.NESTED_SUBAGENT_INSTRUCTIONS if nested else codex_catalog.DEFAULT_DEVELOPER_INSTRUCTIONS
            with self.subTest(nested=nested):
                for text in (stock, legacy, ""):
                    actual = codex_catalog.build_worker_developer_instructions({"developer_instructions": text}, allow_nested=nested)
                    self.assertEqual(actual, policy)
                    self.assertEqual(actual.count("[SINGLE-PASS PRECHECK]"), 1)
                    self.assertNotIn("immediately return", actual)
                    self.assertIn('`status: "blocked"`', actual)
                    self.assertIn('`status: "partial"`', actual)
                    for req_key in ("status", "summary", "changed_files", "verification", "risks", "next_steps"):
                        self.assertIn(req_key, actual)
                    self.assertIn("done, partial, or blocked", actual)
                    self.assertNotIn("|", actual)
                for text in (stock, legacy, codex_catalog.NESTED_SUBAGENT_INSTRUCTIONS,
                             '[SUBAGENT ROLE DECLARATION] immediately return `blocked`.'):
                    actual = codex_catalog.build_worker_developer_instructions(
                        {"developer_instructions": text + "\n\nKeep a custom\nparagraph."}, allow_nested=nested
                    )
                    self.assertEqual(actual, policy + " Keep a custom paragraph.")
                # Previous v1.6.1 stock profile (already has SINGLE-PASS PRECHECK, lacks v1.6.2 Chromium guard)
                v161_stock = (
                    '[SUBAGENT ROLE DECLARATION / 子代理身份声明] You are running as a non-interactive LEAF SUBAGENT. '
                    'Execute this task directly yourself with zero nested subagent spawning. '
                    '[SINGLE-PASS PRECHECK] Before the first edit, read all whitelisted anchors. '
                    'Keep the final JSON handoff concise (short summary, key file paths, compact verification notes) '
                    'and finish writing it well before timeout. Do not ask interactive follow-up questions, and do not '
                    'modify files outside the requested scope. Run concrete verification commands (tests, linters, or '
                    'scripts) for every change when possible. Report concise, factual results: changed file paths, '
                    'exact verification commands and outcomes, and any remaining risks or blockers.'
                )
                migrated = codex_catalog.build_worker_developer_instructions(
                    {"developer_instructions": v161_stock + "\n\nCustom user rule."}, allow_nested=nested,
                )
                self.assertEqual(migrated, policy + " Custom user rule.")
                self.assertEqual(migrated.count("SUBAGENT ROLE DECLARATION"), 1)
                if nested:
                    self.assertNotIn("zero nested subagent spawning", migrated)
                custom_only = codex_catalog.build_worker_developer_instructions(
                    {"developer_instructions": "Keep the user's custom instructions."}, allow_nested=nested
                )
                self.assertEqual(custom_only, policy + " Keep the user's custom instructions.")

    @unittest.skipUnless(os.name == "nt", "Windows npm launcher")
    def test_windows_npm_launcher_prefers_native_and_keeps_non_npm_shim(self) -> None:
        shim = self.root / "codex.cmd"
        shim.touch()
        package = self.root / "node_modules" / "@openai" / "codex"
        with mock.patch.dict(os.environ, {"CODEX_BIN": str(shim)}):
            self.assertEqual(codex_run.find_codex_bin(), str(shim))
            self.assertEqual(codex_run._codex_launcher(str(shim)), [str(shim)])
            (package / "bin").mkdir(parents=True)
            entry, node = package / "bin" / "codex.js", self.root / "node.exe"
            entry.touch()
            node.touch()
            self.assertEqual(codex_run._codex_launcher(str(shim)), [str(node), str(entry)])
            native = package / "bin" / "codex.exe"
            native.touch()
            self.assertEqual(codex_run.find_codex_bin(), str(native))
            self.assertEqual(codex_run._codex_launcher(str(shim)), [str(native)])


    def test_astra_rereview_receipt_conflict_tilde_preset_mode_and_legacy_migration(self) -> None:
        plugin_dir = self.root / "fake_plugin"
        plugin_dir.mkdir()
        receipt_path = plugin_dir / ".agy-codex-install.json"
        receipt_path.write_text(json.dumps({"product": "other", "name": "agy-codex"}), encoding="utf-8")
        self.assertEqual(codex_catalog.read_install_receipt(plugin_dir), {})

        receipt_path.write_text(json.dumps({"product": "agy-codex", "dataDir": "~/private"}), encoding="utf-8")
        self.assertEqual(codex_catalog.read_install_receipt(plugin_dir), {})

        ddir = self.root / "bad_preset_data"
        ddir.mkdir()
        (ddir / "workbench-config.json").write_text(
            json.dumps({"enabled": True, "presets": {"audit": {"mode": "read_only"}}}),
            encoding="utf-8",
        )
        loaded = codex_catalog.load_workbench_config(ddir)
        self.assertFalse(loaded["enabled"])
        self.assertFalse(loaded["intercept_native_subagents"])
        self.assertIn("presets.audit.mode", str(loaded.get("_config_error") or ""))

        legacy_dir = self.root / "legacy_min_data"
        legacy_dir.mkdir()
        (legacy_dir / codex_catalog.DATA_RECEIPT_FILENAME).write_text(
            json.dumps({"product": "agy-codex"}), encoding="utf-8"
        )
        (legacy_dir / "runs").mkdir()
        codex_catalog.ensure_data_receipt(legacy_dir)
        self.assertTrue(codex_catalog.is_valid_data_receipt(legacy_dir))

    def test_disabled_models_cache_with_overflow_context_window_does_not_break_catalog(self) -> None:
        cat_path = self.codex_home / "custom-cat.json"
        cat_path.write_text(json.dumps({"models": [{"slug": "gw/clean", "context_window": 128000}]}), encoding="utf-8")
        (self.codex_home / "config.toml").write_text(
            f'model = "gw/clean"\nmodel_catalog_json = {json.dumps(str(cat_path))}\n', encoding="utf-8",
        )
        (self.codex_home / "models_cache.json").write_text(
            '{"models": [{"slug": "legacy/bad", "context_window": 1e400}]}', encoding="utf-8",
        )
        # With include_models_cache=False (default), models_cache.json is skipped cleanly
        disc = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        self.assertEqual([m["slug"] for m in disc["models"]], ["gw/clean"])
        # Even when include_models_cache=True, non-finite 1e400 context_window must not crash with OverflowError
        codex_catalog.save_workbench_config({"mapping": {"include_models_cache": True}}, self.data_dir)
        disc_inc = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        by_slug = {m["slug"]: m for m in disc_inc["models"]}
        self.assertIn("legacy/bad", by_slug)
        self.assertIsNone(by_slug["legacy/bad"]["context_window"])


if __name__ == "__main__":
    unittest.main()
