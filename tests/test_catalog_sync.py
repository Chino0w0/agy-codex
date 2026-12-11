"""Comprehensive tests for Phase 1 Provider `/v1/models` sync & lossless `model_catalog_json` merge."""

from __future__ import annotations

import copy
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_catalog  # noqa: E402
import codex_catalog_sync  # noqa: E402
import codex_storage  # noqa: E402
import mcp_server  # noqa: E402
import sidecar_server  # noqa: E402


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _rich_model(slug: str, *, visibility: str = "list", priority: int = 1000) -> dict:
    return {
        "additional_speed_tiers": ["fast"],
        "availability_nux": None,
        "base_instructions": "Custom Codex instructions verbatim.",
        "context_window": 1050000,
        "default_reasoning_level": "high",
        "default_reasoning_summary": "none",
        "description": f"Rich model metadata for {slug}",
        "display_name": f"[Axon]{slug}",
        "effective_context_window_percent": 95,
        "experimental_supported_tools": ["custom_tool"],
        "input_modalities": ["text", "image"],
        "max_context_window": 1050000,
        "priority": priority,
        "service_tiers": [{"id": "priority", "name": "Fast", "description": "Priority route"}],
        "shell_type": "shell_command",
        "slug": slug,
        "support_verbosity": False,
        "supported_in_api": True,
        "supported_reasoning_levels": [
            {"effort": "low", "description": "Fast responses"},
            {"effort": "medium", "description": "Balanced"},
            {"effort": "high", "description": "Deep reasoning"},
            {"effort": "xhigh", "description": "Extra deep"},
        ],
        "supports_image_detail_original": False,
        "supports_parallel_tool_calls": True,
        "supports_reasoning_summaries": True,
        "supports_search_tool": False,
        "truncation_policy": {"limit": 12345, "mode": "bytes"},
        "upgrade": None,
        "visibility": visibility,
    }


class CatalogSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.codex_home = self.root / "codex_home"
        self.data_dir = self.root / "plugin_data"
        self.codex_home.mkdir(parents=True)
        self.data_dir.mkdir(parents=True)
        _write_json(self.data_dir / codex_storage.DATA_RECEIPT_FILENAME, {
            "product": "agy-codex", "schema_version": 1, "created_at": "2026-12-10T00:00:00Z",
        })
        self.catalog_path = self.codex_home / "models-catelog.local.json"
        self.auth_path = self.codex_home / "auth.json"
        _write_json(self.auth_path, {"OPENAI_API_KEY": "sk-personal-auth-secret-never-touch"})

    def _start_mock_server(self, handler_cls: type[BaseHTTPRequestHandler]) -> int:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv.server_address[1]

    def _write_config(
        self,
        *,
        port: int | None,
        provider: str = "custom",
        default_model: str = "axon/default-gone",
        base_url: str | None = None,
        env_key: str | None = "TEST_GW_KEY",
        bearer: str | None = None,
        include_catalog: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> Path:
        lines = [
            f'model = "{default_model}"',
            f'model_provider = "{provider}"',
        ]
        if include_catalog:
            lines.append(f'model_catalog_json = "{str(self.catalog_path).replace(chr(92), "/")}"')
        lines.append("")
        lines.append(f"[model_providers.{provider}]")
        lines.append(f'name = "Mock {provider}"')
        url = base_url if base_url is not None else (f"http://127.0.0.1:{port}/v1" if port else None)
        if url is not None:
            lines.append(f'base_url = "{url}"')
        if env_key is not None:
            lines.append(f'env_key = "{env_key}"')
        if bearer is not None:
            lines.append(f'experimental_bearer_token = "{bearer}"')
        lines.append("requires_openai_auth = false")
        if extra_headers:
            lines.append(f"[model_providers.{provider}.http_headers]")
            for k, v in extra_headers.items():
                lines.append(f'"{k}" = "{v}"')
        cfg_path = self.codex_home / "config.toml"
        cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        return cfg_path

    def test_sync_preview_both_schemas_4state_diff_auth_and_loopback_proxy_bypass(self) -> None:
        observed_headers: list[dict[str, str]] = []
        mode = {"schema": "data"}
        secret = "sk-test-magpie-secret-987654"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                observed_headers.append({k.lower(): v for k, v in self.headers.items()})
                if self.path != "/v1/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != f"Bearer {secret}":
                    self.send_response(401)
                    self.end_headers()
                    return
                if mode["schema"] == "data":
                    body = {
                        "object": "list",
                        "data": [
                            {"id": "axon/unchanged", "owned_by": "magpie"},
                            {"id": "axon/was-hidden", "owned_by": "magpie"},
                            {"id": "axon/brand-new", "owned_by": "magpie", "context_window": 400000},
                        ],
                    }
                else:
                    body = {
                        "models": [
                            {"slug": "axon/unchanged", "display_name": "Unchanged"},
                            {"slug": "axon/was-hidden", "display_name": "Was Hidden"},
                            {
                                "slug": "axon/brand-new-2",
                                "display_name": "Brand New 2",
                                "max_context_window": 512000,
                                "default_reasoning_level": "high",
                                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                            },
                        ],
                    }
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        port = self._start_mock_server(Handler)
        _write_json(self.catalog_path, {
            "catalog_meta": {"v": 1},
            "models": [
                _rich_model("axon/unchanged", visibility="list", priority=1000),
                _rich_model("axon/was-hidden", visibility="hide", priority=1001),
                _rich_model("axon/default-gone", visibility="list", priority=1002),
                _rich_model("axon/other-gone", visibility="list", priority=1003),
            ],
        })
        self._write_config(port=port, default_model="axon/default-gone", extra_headers={"X-Custom-Header": "ok-hdr"})

        # Even with a broken HTTP_PROXY in env, 127.0.0.1 must bypass system proxy directly.
        env = {
            "TEST_GW_KEY": secret,
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            res_data = codex_catalog.sync_provider_models(self.codex_home, self.data_dir, env=env)

        self.assertTrue(res_data["ok"], res_data)
        self.assertEqual(res_data["provider"], "custom")
        self.assertEqual(res_data["endpoint"], f"http://127.0.0.1:{port}/v1/models")
        self.assertTrue(res_data["catalog_writable"])
        self.assertEqual(res_data["remote_count"], 3)
        self.assertEqual(res_data["unchanged_count"], 1)
        self.assertEqual([m["slug"] for m in res_data["remote_models"]], [
            "axon/unchanged", "axon/was-hidden", "axon/brand-new",
        ])
        self.assertEqual(res_data["remote_models"][0], {
            "slug": "axon/unchanged",
            "display_name": "axon/unchanged",
            "owned_by": "magpie",
            "context_window": codex_catalog_sync.DEFAULT_CONTEXT_WINDOW,
            "default_reasoning_level": codex_catalog_sync.DEFAULT_REASONING_LEVEL,
            "supported_reasoning_levels": list(codex_catalog_sync.DEFAULT_REASONING_LEVELS),
        })
        self.assertEqual([m["slug"] for m in res_data["added"]], ["axon/brand-new"])
        self.assertEqual(res_data["added"][0]["context_window"], 400000)
        self.assertEqual([m["slug"] for m in res_data["unhidden"]], ["axon/was-hidden"])
        missing_by_slug = {m["slug"]: m for m in res_data["missing_upstream"]}
        self.assertEqual(set(missing_by_slug), {"axon/default-gone", "axon/other-gone"})
        self.assertTrue(missing_by_slug["axon/default-gone"]["is_active_default"])
        self.assertFalse(missing_by_slug["axon/other-gone"]["is_active_default"])
        self.assertEqual(observed_headers[0].get("x-custom-header"), "ok-hdr")
        # Secret must NEVER appear anywhere in returned payload.
        self.assertNotIn(secret, json.dumps(res_data, ensure_ascii=False))

        # Switch mock server to `models` schema.
        mode["schema"] = "models"
        res_models = codex_catalog.sync_provider_models(self.codex_home, self.data_dir, env=env)
        self.assertTrue(res_models["ok"], res_models)
        self.assertEqual([m["slug"] for m in res_models["added"]], ["axon/brand-new-2"])
        self.assertEqual(res_models["added"][0]["context_window"], 512000)
        self.assertEqual(res_models["added"][0]["default_reasoning_level"], "high")
        self.assertEqual(res_models["added"][0]["supported_reasoning_levels"], ["low", "high"])
        self.assertEqual(res_models["remote_models"][-1], res_models["added"][0])
        self.assertEqual(set(res_models), {
            "ok", "provider", "endpoint", "catalog_path", "catalog_filename", "catalog_writable",
            "catalog_writable_reason", "remote_count", "remote_models", "unchanged_count", "added",
            "unhidden", "missing_upstream", "warnings", "error",
        })

    def test_models_endpoint_merges_query_params_and_redacts_query_values(self) -> None:
        endpoint, hostname = codex_catalog_sync._build_models_endpoint(
            "https://gateway.example/v1?api-version=2024-01-01&tenant=old",
            {"tenant": "new", "api-key": "query-secret-9876", "limit": 3, "enabled": True},
        )
        self.assertEqual(hostname, "gateway.example")
        self.assertIn("tenant=new", endpoint)
        self.assertIn("api-key=query-secret-9876", endpoint)
        self.assertIn("limit=3", endpoint)
        display = codex_catalog_sync._redact_models_endpoint(endpoint)
        self.assertIn("api-version=2024-01-01", display)
        self.assertNotIn("query-secret-9876", display)
        self.assertNotIn("new", display)

    def test_sync_blocks_redirects_invalid_urls_errors_and_caps_500_models(self) -> None:
        secret = "sk-redirect-secret-token-xyz"
        redirect_target_hit = {"hit": False}

        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                redirect_target_hit["hit"] = True
                self.send_response(200)
                self.end_headers()

        target_port = self._start_mock_server(TargetHandler)
        behavior = {"mode": "redirect"}

        class GatewayHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                m = behavior["mode"]
                if m == "redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{target_port}/steal")
                    self.end_headers()
                elif m == "401":
                    self.send_response(401)
                    self.end_headers()
                elif m == "404":
                    self.send_response(404)
                    self.end_headers()
                elif m == "badjson":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"not-valid-json{{{")
                elif m == "oversize":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"x" * (codex_catalog_sync.MAX_SYNC_RESPONSE_BYTES + 128))
                elif m == "slow":
                    time.sleep(1.4)
                    try:
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b'{"data":[]}')
                    except OSError:
                        pass
                elif m == "many":
                    payload = {"data": [{"id": f"m/{i}"} for i in range(525)]}
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

        gw_port = self._start_mock_server(GatewayHandler)
        _write_json(self.catalog_path, {"models": []})
        self._write_config(port=gw_port, env_key=None, bearer=secret)

        # 1) Redirect blocked without ever hitting redirect target.
        res_redir = codex_catalog.sync_provider_models(self.codex_home, self.data_dir)
        self.assertFalse(res_redir["ok"])
        self.assertIn("重定向", res_redir["error"])
        self.assertFalse(redirect_target_hit["hit"])
        self.assertNotIn(secret, json.dumps(res_redir, ensure_ascii=False))

        # 2) HTTP 401
        behavior["mode"] = "401"
        res_401 = codex_catalog.sync_provider_models(self.codex_home, self.data_dir)
        self.assertFalse(res_401["ok"])
        self.assertIn("401", res_401["error"])
        self.assertNotIn(secret, res_401["error"])

        # 3) HTTP 404
        behavior["mode"] = "404"
        res_404 = codex_catalog.sync_provider_models(self.codex_home, self.data_dir)
        self.assertFalse(res_404["ok"])
        self.assertIn("404", res_404["error"])

        # 4) Invalid JSON
        behavior["mode"] = "badjson"
        res_bad = codex_catalog.sync_provider_models(self.codex_home, self.data_dir)
        self.assertFalse(res_bad["ok"])
        self.assertIn("JSON", res_bad["error"])
        self.assertEqual(res_bad["remote_models"], [])

        # 5) Oversize (> 2 MiB)
        behavior["mode"] = "oversize"
        res_big = codex_catalog.sync_provider_models(self.codex_home, self.data_dir)
        self.assertFalse(res_big["ok"])
        self.assertIn("2 MiB", res_big["error"])

        # 6) Timeout
        behavior["mode"] = "slow"
        res_to = codex_catalog.sync_provider_models(self.codex_home, self.data_dir, timeout=1.0)
        self.assertFalse(res_to["ok"])
        self.assertIn("超时", res_to["error"])

        # 7) Truncation at 500 models with warning
        behavior["mode"] = "many"
        res_many = codex_catalog.sync_provider_models(self.codex_home, self.data_dir)
        self.assertTrue(res_many["ok"])
        self.assertEqual(res_many["remote_count"], 500)
        self.assertEqual(len(res_many["added"]), 500)
        self.assertEqual(len(res_many["remote_models"]), 500)
        self.assertTrue(any("500" in w for w in res_many["warnings"]))

        # 8) Embedded credentials or invalid scheme in base_url rejected
        self._write_config(port=None, base_url="http://user:pass@127.0.0.1:4002/v1", env_key=None)
        res_cred_url = codex_catalog.sync_provider_models(self.codex_home, self.data_dir)
        self.assertFalse(res_cred_url["ok"])
        self.assertIn("内嵌", res_cred_url["error"])
        self.assertNotIn("pass", json.dumps(res_cred_url, ensure_ascii=False))

    def test_discovery_reports_hidden_models_independent_of_query_and_exclusions(self) -> None:
        self._write_config(port=None)
        _write_json(self.catalog_path, {"models": [
            _rich_model("axon/visible"),
            {**_rich_model("axon/hidden", visibility="hide"), "provider": "custom"},
            {**_rich_model("axon/other", visibility="hide"), "provider": "other"},
            _rich_model("axon/providerless", visibility="hide"),
        ]})
        codex_catalog.save_workbench_config({"excluded_models": ["axon/hidden"]}, self.data_dir)
        disc = codex_catalog.discover_models_and_config(
            self.codex_home, self.data_dir, query="visible", provider="custom", include_excluded=False,
        )
        self.assertEqual([m["slug"] for m in disc["models"]], ["axon/visible"])
        self.assertEqual([m["slug"] for m in disc["hidden_models"]], ["axon/hidden", "axon/providerless"])
        self.assertTrue(disc["catalog_writable"])
        self.assertIsNone(disc["catalog_writable_reason"])
        self.assertEqual(disc["catalog_filename"], self.catalog_path.name)

        self.catalog_path.unlink()
        missing = codex_catalog.discover_models_and_config(self.codex_home, self.data_dir)
        self.assertFalse(missing["catalog_writable"])
        self.assertTrue(missing["catalog_writable_reason"])
        self.assertEqual(missing["catalog_filename"], self.catalog_path.name)

    def test_catalog_update_is_lossless_and_reconciles_reasoning_fields(self) -> None:
        model = _rich_model("axon/tune", priority=1940)
        untouched = _rich_model("axon/stay", visibility="hide")
        original = {"catalog_meta": {"keep": [1, None]}, "models": [model, untouched]}
        _write_json(self.catalog_path, original)
        self._write_config(port=None)
        before = self.catalog_path.read_bytes()
        with mock.patch.object(codex_catalog, "save_workbench_config") as save:
            result = codex_catalog.apply_catalog_sync(
                self.codex_home, self.data_dir, target="codex_catalog",
                update=[{"slug": model["slug"], "context_window": 420000,
                         "supported_reasoning_levels": [" low ", "low", {"effort": "xhigh"}]}],
            )
            save.assert_not_called()
        self.assertEqual(result["updated_count"], 1)
        self.assertEqual(Path(result["backup_path"]).read_bytes(), before)
        expected = copy.deepcopy(original)
        expected["models"][0].update(context_window=420000, max_context_window=420000,
                                     supported_reasoning_levels=[
            {"effort": lv, "description": codex_catalog_sync._EFFORT_DESCRIPTIONS[lv]}
            for lv in ("low", "xhigh", "high")
        ])
        self.assertEqual(self.catalog_path.read_bytes(),
                         (json.dumps(expected, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

        result = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir, target="codex_catalog",
            update=[{"slug": model["slug"], "default_reasoning_level": "medium"}],
        )
        self.assertEqual(result["updated_count"], 1)
        updated = json.loads(self.catalog_path.read_text(encoding="utf-8"))["models"][0]
        self.assertEqual(updated["default_reasoning_level"], "medium")
        levels_before = expected["models"][0]["supported_reasoning_levels"]
        self.assertEqual(updated["supported_reasoning_levels"][:-1], levels_before)
        self.assertEqual(updated["supported_reasoning_levels"][-1]["effort"], "medium")

        with mock.patch.object(codex_catalog_sync._storage, "atomic_write_text") as write:
            noop = codex_catalog.apply_catalog_sync(
                self.codex_home, self.data_dir, target="codex_catalog",
                update=[{"slug": model["slug"], "default_reasoning_level": "medium"}],
            )
            write.assert_not_called()
        self.assertEqual(noop["updated_count"], 0)
        self.assertIsNone(noop["backup_path"])

    def test_scheme_a_cleans_workbench_overrides_and_retains_fallback_exclusion(self) -> None:
        _write_json(self.catalog_path, {"models": [
            _rich_model("axon/add-existing", visibility="hide"),
            _rich_model("axon/unhide", visibility="hide"),
            _rich_model("axon/hide-catalog"),
        ]})
        cfg_path = self._write_config(port=None, default_model="axon/fallback")
        stale = ["axon/add-existing", "axon/add-new", "axon/unhide", "axon/hide-catalog", "axon/hide-custom",
                 "axon/orphan"]
        codex_catalog.save_workbench_config({
            "custom_models": [{"slug": slug} for slug in stale] + [{"slug": "axon/local-edit", "context_window": 8192}],
            "excluded_models": stale + ["axon/exclude-only", "axon/unrelated"],
        }, self.data_dir)
        protected = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (cfg_path, self.auth_path)}
        result = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir, target="codex_catalog",
            add=[{"slug": "axon/add-existing"}, {"slug": "axon/add-new"}], unhide=["axon/unhide"],
            hide=["axon/hide-catalog", "axon/hide-custom", "axon/fallback"],
            remove_custom=["axon/hide-catalog", "axon/orphan", "axon/exclude-only"],
            update=[{"slug": "axon/add-new", "display_name": "New Name"},
                    {"slug": "axon/local-edit", "default_reasoning_level": "high"}],
        )
        self.assertEqual(result["added_count"], 1)
        self.assertEqual(result["hidden_count"], 3)
        self.assertEqual(result["updated_count"], 2)
        self.assertEqual(result["removed_custom_count"], 2)
        wb = codex_catalog.load_workbench_config(self.data_dir)
        self.assertEqual(wb["excluded_models"], ["axon/unrelated", "axon/fallback"])
        self.assertEqual(len(wb["custom_models"]), 1)
        self.assertEqual(wb["custom_models"][0]["slug"], "axon/local-edit")
        self.assertEqual(wb["custom_models"][0]["context_window"], 8192)
        self.assertEqual(wb["custom_models"][0]["supported_reasoning_levels"], ["high"])
        visible = {m["slug"]: m for m in result["discover"]["models"]}
        self.assertEqual(visible["axon/add-new"]["display_name"], "New Name")
        self.assertIn("axon/add-existing", visible)
        self.assertIn("axon/unhide", visible)
        self.assertNotIn("axon/hide-catalog", visible)
        self.assertNotIn("axon/hide-custom", visible)
        self.assertTrue(visible["axon/fallback"]["excluded"])
        for path, previous in protected.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), previous)

    def test_catalog_custom_only_changes_create_no_catalog_backup(self) -> None:
        self._write_config(port=None)
        _write_json(self.catalog_path, {"models": []})
        before = self.catalog_path.read_bytes(), self.catalog_path.stat().st_mtime_ns
        codex_catalog.save_workbench_config({
            "custom_models": [{"slug": "axon/update"}, {"slug": "axon/remove"}],
            "excluded_models": ["axon/remove"],
        }, self.data_dir)
        updated = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir, target="codex_catalog",
            update=[{"slug": "axon/update", "context_window": 8192}], hide=["axon/unknown"],
        )
        self.assertEqual(updated["updated_count"], 1)
        self.assertIsNone(updated["backup_path"])
        codex_catalog.save_workbench_config({"mapping": {"catalog_mode": "off"}}, self.data_dir)
        removed = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir, target="codex_catalog", remove_custom=["axon/remove"],
        )
        self.assertEqual(removed["removed_custom_count"], 1)
        self.assertIsNone(removed["backup_path"])
        self.assertFalse(removed["discover"]["catalog_writable"])
        self.assertEqual(removed["discover"]["excluded_models"], ["axon/unknown"])
        self.assertEqual((self.catalog_path.read_bytes(), self.catalog_path.stat().st_mtime_ns), before)

    def test_apply_update_validates_fields_and_conflicting_operations(self) -> None:
        invalid_items = [None, {}, {"slug": ""}, {"slug": "m", "context_window": 1024.5},
                         {"slug": "m", "context_window": True}, {"slug": "m", "context_window": 1023},
                         {"slug": "m", "display_name": "x" * 257}, {"slug": "m", "display_name": "bad\n"},
                         {"slug": "m", "default_reasoning_level": "bad effort"},
                         {"slug": "m", "supported_reasoning_levels": "high"}]
        invalid_ops = [{"update": [item]} for item in invalid_items] + [
            {"update": [{"slug": "m"}] * (codex_catalog_sync.MAX_SYNC_MODELS + 1)},
            {"update": [{"slug": "m"}], "hide": ["m"]},
            {"update": [{"slug": "m"}], "remove_custom": ["m"]},
            {"add": [{"slug": "m"}], "remove_custom": ["m"]},
            {"unhide": ["m"], "remove_custom": ["m"]},
        ]
        for ops in invalid_ops:
            with self.subTest(ops=repr(ops)[:120]), self.assertRaises(ValueError):
                codex_catalog.apply_catalog_sync(self.codex_home, self.data_dir, target="workbench_only", **ops)

    def test_auth_json_cannot_be_configured_as_a_writable_catalog(self) -> None:
        self._write_config(port=None, include_catalog=False)
        _write_json(self.auth_path, {"models": []})
        codex_catalog.save_workbench_config({"mapping": {
            "catalog_mode": "custom", "catalog_path_override": str(self.auth_path),
        }}, self.data_dir)
        before = self.auth_path.read_bytes()
        with self.assertRaisesRegex(ValueError, r"auth\.json"):
            codex_catalog.apply_catalog_sync(
                self.codex_home, self.data_dir, target="codex_catalog", add=[{"slug": "axon/new"}],
            )
        self.assertEqual(self.auth_path.read_bytes(), before)

    def test_apply_codex_catalog_lossless_merge_rolling_backups_and_never_touches_config_or_auth(self) -> None:
        keep_visible = _rich_model("axon/keep-visible", visibility="list", priority=1000)
        to_unhide = _rich_model("axon/was-hidden", visibility="hide", priority=1001)
        to_hide = _rich_model("axon/to-hide", visibility="list", priority=1002)
        orig_doc = {
            "catalog_meta": {"generator": "magpie", "custom_flag": True},
            "models": [copy.deepcopy(keep_visible), copy.deepcopy(to_unhide), copy.deepcopy(to_hide)],
        }
        _write_json(self.catalog_path, orig_doc)
        cfg_path = self._write_config(port=4002, default_model="axon/keep-visible")

        cfg_before = (cfg_path.read_bytes(), cfg_path.stat().st_mtime_ns)
        auth_before = (self.auth_path.read_bytes(), self.auth_path.stat().st_mtime_ns)

        res = codex_catalog.apply_catalog_sync(
            self.codex_home,
            self.data_dir,
            target="codex_catalog",
            provider="custom",
            add=[{
                "slug": "axon/new-pro",
                "display_name": "Axon New Pro",
                "context_window": 400000,
                "default_reasoning_level": "high",
                "supported_reasoning_levels": ["low", "medium", "high", "xhigh"],
            }],
            unhide=["axon/was-hidden"],
            hide=["axon/to-hide"],
        )
        self.assertTrue(res["ok"])
        self.assertEqual((res["added_count"], res["unhidden_count"], res["hidden_count"]), (1, 1, 1))
        self.assertEqual(res["backup_path"], str(self.catalog_path.with_name(f"{self.catalog_path.name}.agy-sync.bak")))
        self.assertTrue(Path(res["backup_path"]).is_file())
        self.assertEqual(json.loads(Path(res["backup_path"]).read_text(encoding="utf-8")), orig_doc)

        # Verify UTF-8 without BOM and lossless merge.
        raw_after = self.catalog_path.read_bytes()
        self.assertFalse(raw_after.startswith(b"\xef\xbb\xbf"))
        doc_after = json.loads(raw_after.decode("utf-8"))
        self.assertEqual(doc_after["catalog_meta"], orig_doc["catalog_meta"])

        by_slug = {m["slug"]: m for m in doc_after["models"]}
        self.assertEqual(by_slug["axon/keep-visible"], keep_visible)
        self.assertEqual(by_slug["axon/was-hidden"], {**to_unhide, "visibility": "list"})
        self.assertEqual(by_slug["axon/to-hide"], {**to_hide, "visibility": "hide"})

        # Verify newly added model conforms to Codex CLI schema and parses via parse_catalog_file.
        added = by_slug["axon/new-pro"]
        self.assertEqual(added["visibility"], "list")
        self.assertTrue(added["supported_in_api"])
        self.assertEqual(added["shell_type"], "shell_command")
        self.assertEqual(added["input_modalities"], ["text", "image"])
        self.assertEqual(added["context_window"], 400000)
        self.assertEqual(added["base_instructions"], "Custom Codex instructions verbatim.")
        self.assertEqual(added["truncation_policy"], {"limit": 12345, "mode": "bytes"})
        self.assertEqual(added["priority"], 1003)
        self.assertEqual([lv["effort"] for lv in added["supported_reasoning_levels"]], ["low", "medium", "high", "xhigh"])
        self.assertTrue(all(isinstance(lv, dict) and "description" in lv for lv in added["supported_reasoning_levels"]))

        parsed_models, parse_err = codex_catalog.parse_catalog_file(self.catalog_path, "catalog")
        self.assertIsNone(parse_err)
        parsed_by_slug = {m["slug"]: m for m in parsed_models}
        self.assertEqual(parsed_by_slug["axon/new-pro"]["supported_reasoning_levels"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(parsed_by_slug["axon/was-hidden"]["visibility"], "list")
        self.assertEqual(parsed_by_slug["axon/to-hide"]["visibility"], "hide")

        # Verify rolling backup caps at 3 files across 4 additional writes.
        for idx in range(4):
            codex_catalog.apply_catalog_sync(
                self.codex_home, self.data_dir,
                target="codex_catalog",
                add=[{"slug": f"axon/extra-{idx}"}],
            )
        baks = sorted(p.name for p in self.codex_home.glob(f"{self.catalog_path.name}.agy-sync.bak*"))
        self.assertEqual(baks, [
            f"{self.catalog_path.name}.agy-sync.bak",
            f"{self.catalog_path.name}.agy-sync.bak.1",
            f"{self.catalog_path.name}.agy-sync.bak.2",
        ])

        # Verify config.toml and auth.json were NEVER modified.
        self.assertEqual((cfg_path.read_bytes(), cfg_path.stat().st_mtime_ns), cfg_before)
        self.assertEqual((self.auth_path.read_bytes(), self.auth_path.stat().st_mtime_ns), auth_before)

    def test_apply_rejects_symlink_catalog_off_and_overlap(self) -> None:
        _write_json(self.catalog_path, {"models": [_rich_model("axon/a")]})
        self._write_config(port=4002)

        # Reject symlink / reparse point.
        with mock.patch.object(codex_storage, "verify_non_link_regular_file", side_effect=ValueError("拒绝写入符号链接")):
            with self.assertRaisesRegex(ValueError, "符号链接|重解析点"):
                codex_catalog.apply_catalog_sync(
                    self.codex_home, self.data_dir, target="codex_catalog", add=[{"slug": "axon/b"}],
                )

        # Reject overlapping slugs across add/unhide/hide.
        with self.assertRaisesRegex(ValueError, "冲突|重叠"):
            codex_catalog.apply_catalog_sync(
                self.codex_home, self.data_dir, target="codex_catalog",
                add=[{"slug": "axon/dup"}], hide=["axon/dup"],
            )

        # Reject codex_catalog when catalog_mode == "off".
        codex_catalog.save_workbench_config({"mapping": {"catalog_mode": "off"}}, self.data_dir)
        with self.assertRaisesRegex(ValueError, "仅同步到插件工作台"):
            codex_catalog.apply_catalog_sync(
                self.codex_home, self.data_dir, target="codex_catalog", add=[{"slug": "axon/b"}],
            )

    def test_apply_workbench_only_updates_workbench_without_touching_codex_files(self) -> None:
        _write_json(self.catalog_path, {"models": [_rich_model("axon/existing", visibility="list")]})
        cfg_path = self._write_config(port=4002)
        codex_catalog.save_workbench_config({"excluded_models": ["axon/excluded-old"]}, self.data_dir)

        cat_before = (self.catalog_path.read_bytes(), self.catalog_path.stat().st_mtime_ns)
        cfg_before = (cfg_path.read_bytes(), cfg_path.stat().st_mtime_ns)
        auth_before = (self.auth_path.read_bytes(), self.auth_path.stat().st_mtime_ns)

        res = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir,
            target="workbench_only",
            provider="custom",
            add=[{"slug": "axon/wb-new", "display_name": "WB New", "context_window": 200000}],
            unhide=["axon/excluded-old"],
            hide=["axon/existing"],
        )
        self.assertTrue(res["ok"])
        self.assertIsNone(res["backup_path"])
        self.assertEqual((res["added_count"], res["unhidden_count"], res["hidden_count"]), (1, 1, 1))

        wb = codex_catalog.load_workbench_config(self.data_dir)
        self.assertIn("axon/wb-new", [m["slug"] for m in wb["custom_models"]])
        self.assertNotIn("axon/excluded-old", wb["excluded_models"])
        self.assertIn("axon/existing", wb["excluded_models"])

        # Nothing in ~/.codex touched!
        self.assertEqual((self.catalog_path.read_bytes(), self.catalog_path.stat().st_mtime_ns), cat_before)
        self.assertEqual((cfg_path.read_bytes(), cfg_path.stat().st_mtime_ns), cfg_before)
        self.assertEqual((self.auth_path.read_bytes(), self.auth_path.stat().st_mtime_ns), auth_before)

    def test_workbench_only_updates_overlays_and_distinguishes_backing_sources(self) -> None:
        _write_json(self.catalog_path, {"models": [_rich_model("axon/catalog"), _rich_model("axon/tune")]})
        cache = self.codex_home / "models_cache.json"
        _write_json(cache, {"models": [_rich_model("axon/cache")]})
        cfg_path = self._write_config(port=None, default_model="axon/config")
        protected = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                     for path in (self.catalog_path, cfg_path, self.auth_path, cache)}
        hide = ["axon/custom-only", "axon/catalog", "axon/cache", "axon/config"]
        codex_catalog.save_workbench_config({
            "custom_models": [{"slug": slug} for slug in hide + ["axon/edit", "axon/remove", "axon/upsert"]],
            "excluded_models": ["axon/custom-only", "axon/remove", "axon/tune", "axon/edit", "axon/upsert"],
        }, self.data_dir)
        result = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir, target="workbench_only", hide=hide,
            remove_custom=["axon/remove", "axon/catalog"],
            add=[{"slug": "axon/upsert", "display_name": "Upserted"}],
            update=[{"slug": "axon/tune", "context_window": 420000,
                     "supported_reasoning_levels": ["xhigh"], "default_reasoning_level": "low"},
                    {"slug": "axon/edit", "display_name": "Edited"}],
        )
        self.assertIsNone(result["backup_path"])
        self.assertEqual((result["hidden_count"], result["updated_count"], result["removed_custom_count"]), (4, 2, 2))
        wb = codex_catalog.load_workbench_config(self.data_dir)
        self.assertEqual(set(wb["excluded_models"]), {"axon/catalog", "axon/cache", "axon/config", "axon/edit"})
        custom = {m["slug"]: m for m in wb["custom_models"]}
        self.assertEqual(set(custom), {"axon/custom-only", "axon/edit", "axon/tune", "axon/upsert"})
        self.assertNotIn("axon/remove", custom)
        self.assertEqual(custom["axon/custom-only"]["visibility"], "hide")
        self.assertEqual(custom["axon/edit"]["display_name"], "Edited")
        self.assertEqual(custom["axon/upsert"]["display_name"], "Upserted")
        self.assertEqual(custom["axon/tune"]["display_name"], "[Axon]axon/tune")
        self.assertEqual(custom["axon/tune"]["context_window"], 420000)
        self.assertEqual(custom["axon/tune"]["supported_reasoning_levels"], ["xhigh", "low"])

        # A custom-only hide is reversible, while explicit remove_custom remains destructive.
        unhide_custom = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir, target="workbench_only", unhide=["axon/custom-only"],
        )
        custom_after_unhide = {m["slug"]: m for m in codex_catalog.load_workbench_config(self.data_dir)["custom_models"]}
        self.assertEqual(unhide_custom["unhidden_count"], 1)
        self.assertEqual(custom_after_unhide["axon/custom-only"]["visibility"], "list")
        for path, previous in protected.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), previous)

        # workbench_only unhide on a catalog-hidden model must create an enabled workbench override without touching ~/.codex.
        _write_json(self.catalog_path, {
            "models": [_rich_model("axon/catalog"), _rich_model("axon/cat-hidden", visibility="hide")],
        })
        cat_snap = (self.catalog_path.read_bytes(), self.catalog_path.stat().st_mtime_ns)
        unhide_res = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir, target="workbench_only", unhide=["axon/cat-hidden"],
        )
        self.assertEqual(unhide_res["unhidden_count"], 1)
        self.assertIn("axon/cat-hidden", [m["slug"] for m in unhide_res["discover"]["models"]])
        self.assertEqual((self.catalog_path.read_bytes(), self.catalog_path.stat().st_mtime_ns), cat_snap)

        # codex_catalog update on a config-only model promotes it cleanly into models-catelog.local.json.
        promo_res = codex_catalog.apply_catalog_sync(
            self.codex_home, self.data_dir, target="codex_catalog",
            update=[{"slug": "axon/config", "context_window": 320000}],
        )
        self.assertEqual(promo_res["updated_count"], 1)
        promo_doc = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        promo_entry = next(m for m in promo_doc["models"] if m["slug"] == "axon/config")
        self.assertEqual(promo_entry["context_window"], 320000)

    def test_non_sidecar_mcp_rejects_private_sync_tools_and_sidecar_allows_them(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                raw = json.dumps({"data": [{"id": "axon/sidecar-new"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        port = self._start_mock_server(Handler)
        _write_json(self.catalog_path, {"models": [
            _rich_model("axon/keep"), _rich_model("axon/sidecar-hidden", visibility="hide"),
        ]})
        codex_catalog.save_workbench_config({"custom_models": [{"slug": "axon/orphan"}]}, self.data_dir)
        self._write_config(port=port, env_key=None)

        mgr = mcp_server.RunManager(self.data_dir, self.codex_home, enable_broker=False)
        self.addCleanup(mgr.shutdown)
        server = mcp_server.McpServer(mgr)

        # Model-visible tools/list count MUST strictly remain 10 and exclude sync tools.
        listed = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        model_visible = [
            t["name"] for t in listed
            if "app" not in (((t.get("_meta") or {}).get("ui") or {}).get("visibility") or [])
        ]
        self.assertEqual(len(model_visible), 10)
        self.assertNotIn("sync_provider_models", model_visible)
        self.assertNotIn("apply_catalog_sync", model_visible)

        # Non-Sidecar MCP tools/call MUST reject both tools.
        for tool_name, args in (
            ("sync_provider_models", {}),
            ("apply_catalog_sync", {"target": "workbench_only", "add": []}),
        ):
            resp = server.handle_request({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": tool_name, "arguments": args},
            })
            self.assertIn("error", resp, f"Expected MCP rejection for {tool_name}: {resp}")
            self.assertIn("Sidecar UI", resp["error"]["message"])

        # Authenticated Sidecar HTTP /api/tool allows both tools end-to-end.
        token = "sidecar-sync-token-001"
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            httpd = sidecar_server.SidecarHTTPServer(0, token, self.data_dir)
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.manager.shutdown)
            sc_port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.shutdown)

            def post_tool(name: str, arguments: dict) -> dict:
                conn = http.client.HTTPConnection("127.0.0.1", sc_port, timeout=5)
                try:
                    conn.request(
                        "POST", "/api/tool",
                        body=json.dumps({"name": name, "arguments": arguments}).encode("utf-8"),
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Origin": f"http://127.0.0.1:{sc_port}",
                            "Content-Type": "application/json",
                        },
                    )
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    return json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            sync_resp = post_tool("sync_provider_models", {})
            self.assertFalse(sync_resp.get("isError"), sync_resp)
            self.assertEqual([m["slug"] for m in sync_resp["structuredContent"]["added"]], ["axon/sidecar-new"])

            apply_resp = post_tool("apply_catalog_sync", {
                "target": "codex_catalog",
                "add": [{"slug": "axon/sidecar-new", "context_window": 272000}],
                "update": [{"slug": "axon/keep", "context_window": 420000}],
                "remove_custom": ["axon/orphan"],
            })
            self.assertFalse(apply_resp.get("isError"), apply_resp)
            sc = apply_resp["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertEqual(sc["added_count"], 1)
            self.assertIn("workbench", sc)
            self.assertIn("axon/sidecar-new", [m["slug"] for m in sc["workbench"]["models"]])
            self.assertEqual((sc["updated_count"], sc["removed_custom_count"]), (1, 1))
            hidden = sc["workbench"]["hidden_models"]
            self.assertEqual([m["slug"] for m in hidden], ["axon/sidecar-hidden"])
            self.assertEqual(hidden[0]["probe"]["status"], "untested")


if __name__ == "__main__":
    unittest.main()
