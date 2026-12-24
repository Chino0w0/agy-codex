"""Credential, snapshot and locking boundaries for catalog operations."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_app_server_client as app
import codex_catalog as catalog
import codex_catalog_sync as sync
import codex_storage as storage


class CatalogSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.data = self.root / "data"
        self.config = self.home / "config.toml"
        self.models = self.home / "Models.json"
        self.models.write_text('{"models": []}', encoding="utf-8", newline="\n")
        self.config.write_text('model_catalog_json = "Models.json"\nmodel = "configured"\n',
                               encoding="utf-8", newline="\n")

    def test_sync_never_reads_personal_credentials_for_untrusted_or_explicit_provider(self):
        class GuardedEnvironment(dict):
            def get(self, key, default=None):
                if key in ("CODEX_API_KEY", "OPENAI_API_KEY"):
                    raise AssertionError(f"unexpected personal credential lookup: {key}")
                return super().get(key, default)

        official = "https://api.openai.com/v1"
        denied = [
            ("openai", {"env_key": name, "base_url": official}) for name in ("MISSING", "", None)
        ] + [
            ("openai", {"requires_openai_auth": False, "base_url": official}),
            ("custom", {"requires_openai_auth": True, "env_key": "MISSING", "base_url": official}),
            ("custom", {"requires_openai_auth": True, "base_url": "https://relay.invalid"}),
        ] + [("openai", {"base_url": url, "requires_openai_auth": True}) for url in (
            "http://api.openai.com/v1", "https://api.openai.com.relay.invalid/v1",
            "https://api.openai.com@relay.invalid", "https://relay.invalid", "https://api.openai.com:8443",
        )]
        with mock.patch.object(sync, "_read_auth_json_token", side_effect=AssertionError("unexpected auth.json read")):
            for provider, cfg in denied:
                with self.subTest(provider=provider, cfg=cfg):
                    headers, secrets = sync._resolve_provider_headers(self.home, provider, cfg, GuardedEnvironment())
                    self.assertNotIn("Authorization", headers)
                    self.assertEqual(secrets, [])

    def test_sync_allows_explicit_credentials_and_official_fallback(self):
        (self.home / "auth.json").write_text('{"tokens":{"access_token":"fixture-login"}}', encoding="utf-8")
        relay = {"base_url": "http://gateway.invalid", "requires_openai_auth": False, "env_key": "RELAY"}
        for cfg, env, expected in (
            ({}, {}, "fixture-login"),
            ({"base_url": "https://API.OPENAI.COM:443/v1"}, {"OPENAI_API_KEY": "fixture-personal"}, "fixture-personal"),
            (relay, {"RELAY": "fixture-env"}, "fixture-env"),
            ({**relay, "api_key": "fixture-static"}, {}, "fixture-static"),
            ({**relay, "experimental_bearer_token": "fixture-bearer"}, {}, "fixture-bearer"),
        ):
            with self.subTest(expected=expected):
                headers, secrets = sync._resolve_provider_headers(self.home, "openai", cfg, env)
                self.assertEqual(headers["Authorization"], "Bearer " + expected)
                self.assertIn(expected, secrets)

    def test_sync_strips_entire_url_query_from_connection_errors(self):
        url = "https://gateway.invalid/v1/models?project=x&opaque=one%2Ftwo%2Bthree"
        for error in (urllib.error.URLError(f"failed {url}"), OSError(f"failed {url}")):
            opener = mock.Mock()
            opener.open.side_effect = error
            _, message = sync._fetch_remote_models_json(
                url, "gateway.invalid", {}, timeout=1, secrets=sync._endpoint_query_secrets(url),
                opener_factory=lambda _: opener,
            )
            self.assertIn("gateway.invalid/v1/models", message)
            self.assertNotIn("?", message)
            self.assertNotIn("opaque", message)
            self.assertNotIn("one%2F", message)

    def test_provider_scalar_filter_and_credential_priority(self):
        self.config.write_text('model_provider = "demo-token"\ncli_auth_credentials_store = "keyring"\n'
                               '[model_providers.demo-token]\nname = "Demo"\nwire_api = "responses"\n'
                               'base_url = "https://demo.invalid"\nenv_key = "DEMO_LIVE"\napi_key = "old-static"\n'
                               'extra_token = "unexpected-secret"\n', encoding="utf-8", newline="\n")
        resolved = catalog.resolve_effective_run_config(self.home, self.data)
        cfg = resolved["base_cfg"]["model_providers"]["demo-token"]
        prefix = "model_providers.demo-token."
        for key, value, static, expected in (
            ("DEMO_LIVE", "fresh-value", "old-static", "fresh-value"),
            ("DEMO_LIVE", " ", "old-static", "old-static"),
            ("INVALID-NAME", "not-valid", "old-static", "old-static"),
            (None, None, False, None), (None, None, 123, None), (None, None, "  ", None),
        ):
            with self.subTest(key=key, static=static), mock.patch.dict(os.environ, {key: value} if key else {}, clear=True):
                cfg["api_key"] = static
                if key:
                    cfg["env_key"] = key
                else:
                    cfg.pop("env_key", None)
                env = {}
                pairs, meta = catalog.collect_isolated_overrides(resolved_config=resolved, out_secret_env=env)
                ov = dict(pairs)
                self.assertEqual(ov["cli_auth_credentials_store"], "keyring")
                self.assertEqual(ov[prefix + "wire_api"], "responses")
                self.assertEqual(ov[prefix + "base_url"], "https://demo.invalid")
                self.assertNotIn(prefix + "extra_token", ov)
                self.assertTrue(any("extra_token" in w for w in meta["warnings"]))
                self.assertNotIn("unexpected-secret", str((env, pairs, meta)))
                ref = ov.get(prefix + "env_key")
                text, broker_env, _ = app.build_secret_free_app_server_config(resolved, sandbox_mode="read-only")
                broker_ref = tomllib.loads(text)["model_providers"]["demo-token"].get("env_key")
                self.assertEqual(broker_ref, ref)
                self.assertEqual(broker_env, env)
                if expected:
                    self.assertRegex(ref, r"^[A-Za-z_][A-Za-z0-9_]*\Z")
                    self.assertEqual({**os.environ, **env}[ref], expected)
                    if expected == "fresh-value":
                        self.assertEqual(ref, key)
                        self.assertNotIn("old-static", env.values())
                else:
                    self.assertIsNone(ref)
                    self.assertFalse(env)

    def test_mcp_headers_env_and_shell_secrets_stay_off_argv(self):
        self.config.write_text('[mcp_servers.demo]\ncommand = "fixture"\nenv_vars = ["KEEP", "TOKEN"]\n'
                               '[mcp_servers.demo.env]\nTOKEN = "mcp-value"\n'
                               '[mcp_servers.demo.http_headers]\nX-Auth = "header-value"\n'
                               '[mcp_servers.demo.env_http_headers]\nX-Other = "OTHER_ENV"\n'
                               '[shell_environment_policy.set]\nSERVICE_TOKEN = "shell-value"\n'
                               'RELAY = "https://relay.invalid/?signature=query-value"\n',
                               encoding="utf-8", newline="\n")
        catalog.save_workbench_config({"mapping": {"forwarded_mcp_servers": ["demo"]}}, self.data)
        env = {}
        pairs, meta = catalog.collect_isolated_overrides(self.home, self.data, out_secret_env=env)
        ov = dict(pairs)
        self.assertEqual(ov["mcp_servers.demo.env_vars"], ["KEEP", "TOKEN"])
        self.assertEqual(ov["mcp_servers.demo.env_http_headers.X-Other"], "OTHER_ENV")
        self.assertEqual(env[ov["mcp_servers.demo.env_http_headers.X-Auth"]], "header-value")
        self.assertEqual(env["TOKEN"], "mcp-value")
        self.assertEqual(env["SERVICE_TOKEN"], "shell-value")
        self.assertIn("query-value", env["RELAY"])
        for value in ("mcp-value", "header-value", "shell-value", "query-value"):
            self.assertNotIn(value, str((pairs, meta)))

    def test_mcp_credential_collisions_fail_without_partial_environment(self):
        self.config.write_text('[mcp_servers.one.env]\nAPI_KEY = "first-value"\n'
                               '[mcp_servers.two.env]\nAPI_KEY = "second-value"\n', encoding="utf-8", newline="\n")
        catalog.save_workbench_config({"mapping": {"forwarded_mcp_servers": ["one", "two"]}}, self.data)
        env = {}
        with self.assertRaisesRegex(ValueError, "Conflicting values") as failure:
            catalog.collect_isolated_overrides(self.home, self.data, out_secret_env=env)
        self.assertEqual(env, {})
        self.assertNotIn("first-value", str(failure.exception))
        self.assertNotIn("second-value", str(failure.exception))

    def test_catalog_parser_bounds_bom_constants_and_overflow(self):
        payload = '{"models":[{"slug":"demo","context_window":1e400}]}'
        self.models.write_bytes(payload.encode("utf-8-sig"))
        rows, error = catalog.parse_catalog_file(self.models, "catalog")
        self.assertIsNone(error)
        self.assertIsNone(rows[0]["context_window"])
        for constant in ("NaN", "Infinity", "-Infinity"):
            self.models.write_text(payload.replace("1e400", constant), encoding="utf-8")
            self.assertIn("constant", catalog.parse_catalog_file(self.models, "catalog")[1])
        with self.models.open("wb") as stream:
            stream.write(b'[]')
            stream.seek(16 * 1024 * 1024)
            stream.write(b' ')
        self.assertIn("size", catalog.parse_catalog_file(self.models, "catalog")[1].lower())

    def test_exec_and_broker_freeze_catalog_mode_from_same_snapshot(self):
        import codex_run

        worker = self.home / "worker.config.toml"
        worker.write_text(f'model_catalog_json = "{self.models.as_posix()}"\n', encoding="utf-8", newline="\n")
        capabilities = {"probed": True, "flags": [*codex_run._DEFAULT_RUN_CAPABILITIES, "thread_source"]}
        for mode, changed in (("off", "auto"), ("auto", "off")):
            with self.subTest(mode=mode), mock.patch.object(codex_run, "probe_cli_capabilities", return_value=capabilities):
                catalog.save_workbench_config({"mapping": {"catalog_mode": mode}}, self.data)
                resolved = catalog.resolve_effective_run_config(self.home, self.data)
                catalog.save_workbench_config({"mapping": {"catalog_mode": changed}}, self.data)
                cmd, meta = codex_run.build_codex_command("codex", self.root, self.root / "out", check_git=False,
                                                         codex_home=self.home, data_dir=self.data, resolved_config=resolved)
                text, _, _ = app.build_secret_free_app_server_config(resolved, sandbox_mode="workspace-write")
                paths = [tomllib.loads(arg)["model_catalog_json"] for arg in cmd if arg.startswith("model_catalog_json=")]
                expected = str(self.models) if mode == "auto" else None
                self.assertEqual(meta["catalog_path"], expected)
                self.assertEqual(paths, [expected] if expected else [])
                self.assertEqual(tomllib.loads(text).get("model_catalog_json"), expected)

    def test_invalid_inputs_abort_before_receipts_locks_backups_and_changes(self):
        for file, error in ((self.config, RuntimeError), (self.home / "worker.config.toml", RuntimeError),
                            (self.data / "workbench-config.json", ValueError)):
            with self.subTest(file=file.name):
                self.data.mkdir(exist_ok=True)
                old = file.read_bytes() if file.exists() else None
                file.write_bytes(b"[broken")
                before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
                for target in ("workbench_only", "codex_catalog"):
                    with self.assertRaises(error):
                        catalog.apply_catalog_sync(self.home, self.data, target=target, add=[{"slug": "addition"}])
                self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
                if old is not None:
                    file.write_bytes(old)
                else:
                    file.unlink()

    def test_fresh_data_receipt_precedes_normalized_catalog_lock(self):
        original = storage.file_lock
        locks = []

        @contextmanager
        def observe(path):
            if path.name.startswith(".catalog-sync-"):
                self.assertTrue(storage.is_valid_data_receipt(self.data))
                locks.append(path)
            with original(path):
                yield

        with mock.patch.object(storage, "file_lock", observe):
            result = catalog.apply_catalog_sync(self.home, self.data, target="codex_catalog", add=[{"slug": "new"}])
        key = hashlib.sha256(os.path.normcase(str(self.models.resolve())).encode("utf-8")).hexdigest()[:12]
        self.assertEqual(locks, [self.data / f".catalog-sync-{key}.lock"])
        self.assertEqual(result["added_count"], 1)
        self.assertEqual(json.loads(self.models.read_text(encoding="utf-8"))["models"][0]["slug"], "new")

    def test_remove_and_hide_retains_backing_exclusions_without_counting_already_hidden(self):
        (self.home / "models_cache.json").write_text('{"models":[{"slug":"cached"},{"slug":"hidden"}]}',
                                                     encoding="utf-8")
        for target in ("codex_catalog", "workbench_only"):
            with self.subTest(target=target):
                data = self.data / target
                catalog.save_workbench_config({"custom_models": [
                    {"slug": "configured"}, {"slug": "cached"}, {"slug": "hidden", "visibility": "hide"},
                    {"slug": "orphan", "visibility": "hide"},
                ]}, data)
                slugs = ["configured", "cached", "hidden", "orphan"]
                result = catalog.apply_catalog_sync(self.home, data, target=target, remove_custom=slugs, hide=slugs)
                self.assertEqual(result["hidden_count"], 2)
                self.assertEqual(result["removed_custom_count"], 4)
                wb = catalog.load_workbench_config(data)
                self.assertEqual(wb["custom_models"], [])
                self.assertEqual(set(wb["excluded_models"]), {"configured", "cached", "hidden"})
                again = catalog.apply_catalog_sync(self.home, data, target=target, hide=slugs[:3])
                self.assertEqual(again["hidden_count"], 0)

    def test_concurrent_sync_serializes_workbench_read_modify_write_without_reentry(self):
        storage.ensure_data_receipt(self.data)
        original_lock = storage.file_lock
        local = threading.local()
        barrier = threading.Barrier(4, timeout=5)

        @contextmanager
        def observe(path):
            is_wb = path.name == storage._WORKBENCH_LOCK_FILENAME
            if is_wb:
                self.assertFalse(getattr(local, "locked", False), "non-reentrant workbench lock")
            with original_lock(path):
                if is_wb:
                    local.locked = True
                try:
                    yield
                finally:
                    if is_wb:
                        local.locked = False

        original_apply = sync._apply_workbench_changes

        def require_lock(*args, **kwargs):
            self.assertTrue(getattr(local, "locked", False))
            return original_apply(*args, **kwargs)

        def add(index):
            barrier.wait()
            return catalog.apply_catalog_sync(self.home, self.data, target="workbench_only", add=[{"slug": f"m{index}"}])

        with (mock.patch.object(storage, "file_lock", observe),
              mock.patch.object(sync, "_apply_workbench_changes", require_lock), ThreadPoolExecutor(4) as pool):
            self.assertTrue(all(result["ok"] for result in pool.map(add, range(4))))
        rows = catalog.load_workbench_config(self.data)["custom_models"]
        self.assertEqual({row["slug"] for row in rows}, {"m0", "m1", "m2", "m3"})
