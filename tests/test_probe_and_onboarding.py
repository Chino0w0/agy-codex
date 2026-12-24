"""Focused tests for the v1.7 connectivity probe, onboarding and Git trust."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_catalog  # noqa: E402
import codex_probe  # noqa: E402
import codex_run  # noqa: E402


class TestProbeAndOnboarding(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "codex"
        self.data = self.root / "data"
        self.home.mkdir()

    def configure_gateway(self, base_url: str = "https://relay.invalid/v1") -> None:
        (self.home / "config.toml").write_text(
            'model = "default-model"\nmodel_provider = "openai"\n'
            '[mcp_servers.test]\ncommand = "do-not-execute"\n'
            '[model_providers.relay]\nname = "Relay"\n'
            f'base_url = {json.dumps(base_url)}\nwire_api = "responses"\n'
            'env_key = "RELAY_TOKEN"\nexperimental_bearer_token = "sk-fake-relay-secret"\n',
            encoding="utf-8",
        )
        codex_catalog.save_workbench_config({
            "custom_models": [{"slug": "remote/model", "provider": "relay"}],
            "mapping": {"forwarded_mcp_servers": ["test"]},
            "defaults": {"provider": None},
        }, self.data)

    def capabilities(self, flags: set[str] | None = None) -> dict:
        return {"probed": True, "version_ok": True, "version": "codex-cli 1.0.0", "resume_flags": [],
                "flags": sorted(codex_run._DEFAULT_RUN_CAPABILITIES if flags is None else flags)}

    def discovered_state(self, model: str) -> dict:
        discovery = codex_catalog.discover_models_and_config(self.home, self.data)
        [row] = codex_probe.attach_probe_states(
            [entry for entry in discovery["models"] if entry["slug"] == model],
            self.data, discovery["providers"], discovery["effective_defaults"],
        )
        return row["probe"]

    def test_fingerprint_sorts_routing_query_and_ignores_credentials(self) -> None:
        provider = {"id": "relay", "wire_api": "responses", "env_key": "RELAY_KEY"}
        original = {**provider, "base_url": "HTTPS://alice:secret@RELAY.invalid/v1/?region=us&api_key=aaa&deployment=blue#x"}
        same = {**provider, "base_url": "https://relay.invalid/v1?deployment=blue&api_key=bbb&region=us&X-Sig=ccc",
                "api_key": "sk-secret"}
        defaults = {"provider": "relay"}
        fingerprint = codex_probe.probe_fingerprint(" test/model ", None, [original], defaults)
        self.assertRegex(fingerprint, r"^[0-9a-f]{64}$")
        self.assertEqual(fingerprint, codex_probe.probe_fingerprint("test/model", "relay", [same], {}))
        self.assertNotEqual(fingerprint, codex_probe.probe_fingerprint("test/model", "other", [same], defaults))
        for key, changed in (("base_url", same["base_url"].replace("blue", "green")),
                             ("base_url", same["base_url"].replace("/v1", "/v2")),
                             ("wire_api", "chat"), ("env_key", "NEW_KEY")):
            with self.subTest(key=key):
                self.assertNotEqual(fingerprint, codex_probe.probe_fingerprint(
                    "test/model", None, [{**same, key: changed}], defaults,
                ))

    def test_probe_uses_row_provider_isolated_and_does_not_write_run_data(self) -> None:
        self.configure_gateway()
        sessions = self.home / "sessions"
        sessions.mkdir()
        sentinel = sessions / "keep.jsonl"
        sentinel.write_text("personal data\n", encoding="utf-8")
        cli = self.root / "fake_cli.py"
        cli.write_text(
            '''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
assert Path.cwd().name.startswith("agy-codex-probe-")
assert not list(Path.cwd().iterdir())
assert sys.stdin.read() == "Reply with OK."
assert os.environ["CODEX_HOME"]
assert set(("--ephemeral", "--ignore-user-config", "--skip-git-repo-check", "--json")) <= set(args)
assert args[args.index("-s") + 1] == "read-only"
assert 'model_provider="relay"' in args
assert 'model_providers.relay.env_key="RELAY_TOKEN"' in args
assert 'web_search="disabled"' in args
assert "--output-schema" not in args and "--search" not in args and "--thread-source" not in args
assert not any(arg.startswith("mcp_servers.") for arg in args)
Path(args[args.index("-o") + 1]).write_text("OK", encoding="utf-8")
print(json.dumps({"type": "thread.started", "model": "remote/resolved"}))
''',
            encoding="utf-8",
        )
        self.assertEqual(self.discovered_state("remote/model")["status"], "untested")
        flags = set(codex_run._DEFAULT_RUN_CAPABILITIES) - {"output_schema"}
        with (mock.patch.object(codex_run, "find_codex_bin", return_value=str(cli)),
              mock.patch.object(codex_run, "_codex_launcher", return_value=[sys.executable, str(cli)]),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities(flags)),
              mock.patch.object(codex_run, "is_git_repo", side_effect=AssertionError("must not inspect Git"))):
            result = codex_probe.probe_model_connectivity(self.home, self.data, model=" remote/model ")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["provider"], "relay")
        self.assertEqual(result["observed_model"], "remote/resolved")
        self.assertEqual(self.discovered_state("remote/model")["status"], "verified")
        self.assertEqual(codex_probe.load_probe_cache(self.data)["remote/model"], result)
        self.assertNotIn("sk-fake-relay-secret", (self.data / codex_probe.PROBE_CACHE_FILENAME).read_text(encoding="utf-8"))
        for name in ("runs", "stats-ledger.jsonl", "thread-groups.json"):
            self.assertFalse((self.data / name).exists(), name)
        self.assertEqual(list(sessions.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "personal data\n")
        self.configure_gateway("https://relay.invalid/v2")
        self.assertEqual(self.discovered_state("remote/model")["status"], "untested")

    def test_explicit_provider_precedes_model_provider_and_default_precedes_none(self) -> None:
        self.configure_gateway()
        done = (json.dumps({"type": "turn.completed"}), "", 0, False)
        with (mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities()),
              mock.patch.object(codex_probe, "_run_probe", return_value=done) as run):
            explicit = codex_probe.probe_model_connectivity(
                self.home, self.data, model="remote/model", provider="openai", timeout=1000,
            )
            self.assertEqual(explicit["provider"], "openai")
            self.assertEqual(run.call_args.kwargs["timeout"], 60)
            self.assertIn('model_provider="openai"', run.call_args.args[0])
            self.assertEqual(self.discovered_state("remote/model")["status"], "untested")
            default = codex_probe.probe_model_connectivity(self.home, self.data, model="unlisted")
            self.assertEqual(default["provider"], "openai")

    def test_workbench_provider_matches_dispatch_probe_and_badge(self) -> None:
        slug = "remote/model"
        catalog = self.home / "catalog.json"
        catalog.write_text(json.dumps([{"slug": slug, "provider": "provider_a"}]), encoding="utf-8")
        (self.home / "config.toml").write_text(
            """model = "unrelated-default"
model_catalog_json = "catalog.json"
model_provider = "base"
[model_providers.provider_a]
base_url = "https://a.invalid/v1"
[model_providers.provider_b]
base_url = "https://b.invalid/v1"
""", encoding="utf-8",
        )
        codex_catalog.save_workbench_config({"defaults": {"provider": "provider_b"}}, self.data)
        resolved = codex_catalog.resolve_effective_run_config(self.home, self.data, cli_model=slug)
        self.assertEqual(resolved["matched_model"]["provider"], "provider_a")
        self.assertEqual(resolved["effective"]["provider"], "provider_b")
        done = (json.dumps({"type": "turn.completed"}), "", 0, False)
        with (mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities()),
              mock.patch.object(codex_probe, "_run_probe", return_value=done) as run):
            result = codex_probe.probe_model_connectivity(self.home, self.data, model=slug)
        self.assertEqual(result["provider"], "provider_b")
        self.assertIn('model_provider="provider_b"', run.call_args.args[0])
        discovery = codex_catalog.discover_models_and_config(self.home, self.data)
        self.assertEqual(result["fingerprint"], codex_probe.probe_fingerprint(
            slug, resolved["effective"]["provider"], discovery["providers"], {},
        ))
        badge = self.discovered_state(slug)
        self.assertEqual(badge["status"], "verified")
        self.assertEqual(badge["fingerprint"], result["fingerprint"])

    def test_discovery_fallback_is_not_the_default_models_provider(self) -> None:
        self.configure_gateway()
        codex_catalog.save_workbench_config({
            "defaults": {"model": "remote/model"},
            "custom_models": [{"slug": "remote/model", "provider": "relay"}, {"slug": "other"}],
        }, self.data)
        worker_config = self.home / "worker.config.toml"
        for worker, wanted in (('model_provider = "worker"', "worker"), ("", "openai")):
            with self.subTest(wanted=wanted):
                worker_config.write_text(worker, encoding="utf-8")
                disc = codex_catalog.discover_models_and_config(self.home, self.data)
                self.assertEqual(disc["effective_defaults"]["provider"], "relay")
                resolved = codex_catalog.resolve_effective_run_config(self.home, self.data, cli_model="other")
                self.assertEqual(resolved["effective"]["provider"], wanted)
                providers = codex_catalog._collect_providers(resolved["base_cfg"], resolved["worker_cfg"], wanted)
                expected = codex_probe.probe_fingerprint("other", wanted, providers, {})
                self.assertEqual(self.discovered_state("other")["fingerprint"], expected)
                [row] = codex_probe.attach_probe_states(
                    [{"slug": "other"}], self.data, disc["providers"], {"provider": "relay"}, fallback_provider=wanted,
                )
                self.assertEqual(row["probe"]["fingerprint"], expected)

    def test_explicit_no_fallback_does_not_reuse_legacy_default_model_provider(self) -> None:
        row = {"slug": "other"}
        legacy_defaults = {"provider": "relay"}
        [legacy] = codex_probe.attach_probe_states([row], self.data, [], legacy_defaults)
        [unconfigured] = codex_probe.attach_probe_states([row], self.data, [], legacy_defaults, fallback_provider=None)
        self.assertEqual(legacy["probe"]["fingerprint"], codex_probe.probe_fingerprint("other", "relay", [], {}))
        self.assertEqual(unconfigured["probe"]["fingerprint"], codex_probe.probe_fingerprint("other", "openai", [], {}))

    def test_route_query_survives_catalog_redaction_only_as_a_digest(self) -> None:
        slug = "remote/model"
        cred_url = "https://alice:plain-password@relay.invalid/v1?api_key=opaque-blue&deployment=blue"
        clean_url = "https://relay.invalid/v1?deployment=blue"
        # Credential-bearing base_url is redacted in discovery/logs and refused before entering CLI argv.
        self.configure_gateway(cred_url)
        self.assertEqual(codex_probe._redact_log(cred_url), "https://relay.invalid/v1")
        self.assertEqual(
            codex_catalog._probe_base_url_digest(cred_url),
            codex_catalog._probe_base_url_digest(cred_url.replace("opaque-blue", "rotated-key")),
        )
        self.assertNotEqual(
            codex_catalog._probe_base_url_digest(cred_url),
            codex_catalog._probe_base_url_digest(cred_url.replace("deployment=blue", "deployment=green")),
        )
        with (mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities()),
              mock.patch.object(codex_probe, "_run_probe") as run_probe):
            blocked = codex_probe.probe_model_connectivity(self.home, self.data, model=slug)
        self.assertFalse(blocked["ok"])
        run_probe.assert_not_called()

        # Secret-free URL with routing query param probes cleanly, keeps cache secret-free, and invalidates on route change.
        self.configure_gateway(clean_url)
        done = (json.dumps({"type": "thread.started", "model": slug}) + '\n'
                + json.dumps({"type": "turn.completed"}), "", 0, False)
        with (mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities()),
              mock.patch.object(codex_probe, "_run_probe", return_value=done)):
            result = codex_probe.probe_model_connectivity(self.home, self.data, model=slug)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.discovered_state(slug)["fingerprint"], result["fingerprint"])
        cache = (self.data / codex_probe.PROBE_CACHE_FILENAME).read_text(encoding="utf-8")
        for sensitive in ("opaque-blue", "plain-password", "alice", "deployment", "https://"):
            self.assertNotIn(sensitive, cache)
        self.configure_gateway(clean_url.replace("deployment=blue", "deployment=green"))
        self.assertEqual(self.discovered_state(slug)["status"], "untested")

    def test_bad_model_fails_before_launch_or_cache_write(self) -> None:
        with mock.patch.object(codex_run, "find_codex_bin") as find:
            for model in ("", " ", "--option", "invalid\nmodel", "model;cmd", "sk-fake-secret"):
                with self.subTest(model=model), self.assertRaises(ValueError):
                    codex_probe.probe_model_connectivity(self.home, self.data, model=model)
            find.assert_not_called()
        self.assertFalse(self.data.exists())

    def test_error_categories_are_localized_bounded_and_secret_free(self) -> None:
        for output, exit_code, timed_out, expected in (
            ("401 Unauthorized Bearer abc.def", 1, False, "auth_error"),
            ("invalid_api_key sk-fake-credential", 1, False, "auth_error"),
            ("404 model_not_found API_KEY=opaque-secret", 1, False, "model_not_found"),
            ("quota reached", 1, False, "rate_limited"),
            ("", 429, False, "rate_limited"),
            ("DNS socket ECONNREFUSED", 1, False, "network_error"),
            ("401", 1, True, "timeout"),
            ("bad output sk-fake-credential " + chr(183) + "!" * 500, 1, False, "cli_error"),
        ):
            with self.subTest(expected=expected, output=output[:24]):
                category, summary = codex_probe.classify_probe_error(output, exit_code, timed_out)
                self.assertEqual(category, expected)
                self.assertRegex(summary, r"[\u4e00-\u9fff]")
                self.assertLessEqual(len(summary), 120)
                for sensitive in ("abc.def", "sk-fake-credential", "opaque-secret", chr(183)):
                    self.assertNotIn(sensitive, summary)

    def test_json_failure_is_classified_without_caching_raw_output(self) -> None:
        self.configure_gateway()
        message = json.dumps({"type": "turn.failed", "error": {"message": "401 Bearer opaque-secret"}})
        with (mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities()),
              mock.patch.object(codex_probe, "_run_probe", return_value=(message, "", 0, False))):
            result = codex_probe.probe_model_connectivity(self.home, self.data, model="remote/model")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_category"], "auth_error")
        self.assertEqual(self.discovered_state("remote/model")["status"], "failed")
        self.assertNotIn("opaque-secret", (self.data / codex_probe.PROBE_CACHE_FILENAME).read_text(encoding="utf-8"))

    def test_timeout_terminates_process_tree_and_clamps_lower_bound(self) -> None:
        self.configure_gateway()
        proc = mock.MagicMock(returncode=1)
        proc.__enter__.return_value = proc
        proc.communicate.side_effect = [subprocess.TimeoutExpired("codex", 5), ("", "")]
        with (mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities()),
              mock.patch.object(codex_probe.subprocess, "Popen", return_value=proc) as launch,
              mock.patch.object(codex_run, "terminate_process_tree") as terminate):
            result = codex_probe.probe_model_connectivity(self.home, self.data, model="remote/model", timeout=0)
        self.assertEqual(result["error_category"], "timeout")
        proc.communicate.assert_has_calls([mock.call("Reply with OK.", timeout=5), mock.call(timeout=5)])
        terminate.assert_called_once_with(proc, force=True)
        self.assertFalse(Path(launch.call_args.kwargs["cwd"]).exists())

    def test_attach_copies_rows_and_ignores_prior_provider(self) -> None:
        providers = [{"id": "relay", "base_url": "https://relay.invalid/v1"}, {"id": "alternate"}]
        defaults = {"provider": "relay"}
        original = {"slug": "model", "metadata": {"label": "test"}}
        fingerprint = codex_probe.probe_fingerprint("model", None, providers, defaults)
        codex_probe.save_probe_result(self.data, "model", {"status": "verified", "fingerprint": fingerprint,
                                                          "api_key": "private-token", "latency_ms": 7})
        [enriched] = codex_probe.attach_probe_states([original], self.data, providers, defaults)
        self.assertNotIn("probe", original)
        self.assertIs(enriched["metadata"], original["metadata"])
        self.assertEqual(enriched["probe"]["latency_ms"], 7)
        self.assertNotIn("api_key", codex_probe.load_probe_cache(self.data)["model"])
        for model, changed in (({**original, "provider": "alternate"}, defaults), (original, {"provider": "alternate"})):
            [enriched] = codex_probe.attach_probe_states([model], self.data, providers, changed)
            self.assertEqual(enriched["probe"]["status"], "untested")
            self.assertIsNone(enriched["probe"]["latency_ms"])

    def test_cache_atomic_upserts_and_malformed_snapshot(self) -> None:
        self.data.mkdir()
        path = self.data / codex_probe.PROBE_CACHE_FILENAME
        path.write_text("{invalid json", encoding="utf-8")
        self.assertEqual(codex_probe.load_probe_cache(self.data), {})
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda i: codex_probe.save_probe_result(self.data, f"model-{i}", {"status": "verified"}),
                          range(12)))
        self.assertEqual(len(codex_probe.load_probe_cache(self.data)), 12)
        self.assertTrue((self.data / ".model-probes.lock").is_file())
        self.assertEqual({item.name for item in self.data.iterdir()}, {path.name, ".model-probes.lock"})

    def test_cache_upserts_are_serialized_across_processes(self) -> None:
        code = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import codex_probe
load = codex_probe.load_probe_cache
def delayed_load(data_dir):
    snapshot = load(data_dir)
    time.sleep(.15)
    return snapshot
codex_probe.load_probe_cache = delayed_load
codex_probe.save_probe_result(Path(sys.argv[2]), sys.argv[3], {"status": "verified"})
"""

        def save(index):
            subprocess.run([sys.executable, "-B", "-c", code, str(SERVER_DIR), str(self.data), f"model-{index}"],
                           capture_output=True, check=True, timeout=10)

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(save, range(3)))
        self.assertEqual(set(codex_probe.load_probe_cache(self.data)), {"model-0", "model-1", "model-2"})

    def test_cache_refuses_link_or_reparse_points_for_file_lock_and_ancestors(self) -> None:
        self.data.mkdir()
        for target in (self.data / codex_probe.PROBE_CACHE_FILENAME, self.data / ".model-probes.lock", self.root):
            with self.subTest(target=target):
                with mock.patch.object(codex_catalog, "_is_link_or_reparse_point", side_effect=lambda p: p == target):
                    with self.assertRaisesRegex(ValueError, "reparse"):
                        codex_probe.load_probe_cache(self.data)
                    with self.assertRaisesRegex(ValueError, "reparse"):
                        codex_probe.save_probe_result(self.data, "model", {"status": "verified"})
        self.assertEqual(list(self.data.iterdir()), [])

    def test_doctor_onboarding_all_states_and_optional_npm_version(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
        fake_version = subprocess.CompletedProcess(["npm", "--version"], 0, "11.0.0\n", "")
        with (mock.patch.dict(os.environ, clean_env, clear=True),
              mock.patch.object(codex_run, "find_git_bin", return_value=None),
              mock.patch.object(codex_run, "find_npm_bin", return_value="npm"),
              mock.patch.object(codex_run.subprocess, "run", return_value=fake_version) as run,
              mock.patch.object(codex_run, "find_codex_bin") as find,
              mock.patch.object(codex_run, "probe_cli_capabilities") as capabilities):
            find.side_effect = FileNotFoundError("Codex absent")
            report = codex_run.doctor_report(self.home, self.data)
            self.assertEqual(report["onboarding"]["status"], "missing_cli")
            self.assertEqual(report["checks"]["npm"], {"ok": True, "required": False, "path": "npm", "version": "11.0.0"})
            self.assertEqual(report["onboarding"]["upgrade_command"], "npm install -g @openai/codex@latest")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["npm", "--version"])
            self.assertIs(run.call_args.kwargs["shell"], False)
            find.side_effect, find.return_value = None, "codex"
            capabilities.return_value = self.capabilities({"sandbox"})
            self.assertEqual(codex_run.doctor_report(self.home, self.data)["onboarding"]["status"], "outdated_cli")
            capabilities.return_value = self.capabilities()
            self.assertEqual(codex_run.doctor_report(self.home, self.data)["onboarding"]["status"], "missing_auth")
            with (mock.patch.dict(os.environ, {"OPENAI_API_KEY": "credential-present"}),
                  mock.patch.object(codex_run, "find_npm_bin", return_value=None)):
                report = codex_run.doctor_report(self.home, self.data)
                self.assertTrue(report["ok"])
                self.assertEqual(report["onboarding"]["status"], "ready")
                self.assertFalse(report["onboarding"]["npm_available"])
                self.assertIsNone(report["onboarding"]["npm_path"])
                self.assertNotIn("credential-present", json.dumps(report))
            (self.home / "config.toml").write_text("[invalid", encoding="utf-8")
            self.assertEqual(codex_run.doctor_report(self.home, self.data)["onboarding"]["status"], "config_error")
            (self.home / "config.toml").unlink()
            self.data.mkdir()
            (self.data / "workbench-config.json").write_text("{invalid JSON", encoding="utf-8")
            report = codex_run.doctor_report(self.home, self.data)
            self.assertFalse(report["checks"]["config"]["ok"])
            self.assertEqual(report["onboarding"]["status"], "config_error")

    def test_probe_retries_transient_failures_and_clears_both_success_caches(self):
        binary = self.root / "fake-cli"
        binary.touch()
        calls = []
        codex_run.clear_cli_probe_cache()
        self.addCleanup(codex_run.clear_cli_probe_cache)

        def run(argv, **kwargs):
            self.assertFalse(codex_run._CLI_PROBE_LOCK.locked())
            args = tuple(argv[1:])
            calls.append(args)
            if args in (("exec", "--help"), ("app-server", "--help")) and calls.count(args) == 1:
                raise subprocess.TimeoutExpired(argv, 5)
            return subprocess.CompletedProcess(argv, 0, "Usage: test\n--json\n--stdio", "")

        with mock.patch.object(codex_run.subprocess, "run", side_effect=run):
            self.assertFalse(codex_run.probe_cli_capabilities(str(binary))["probed"])
            self.assertFalse(codex_run.supports_app_server(str(binary)))
            for _ in range(2):
                self.assertTrue(codex_run.probe_cli_capabilities(str(binary))["probed"])
                self.assertTrue(codex_run.supports_app_server(str(binary)))
            self.assertEqual(len(calls), 8)
            codex_run.clear_cli_probe_cache()
            self.assertTrue(codex_run.probe_cli_capabilities(str(binary))["probed"])
            self.assertTrue(codex_run.supports_app_server(str(binary)))
            self.assertEqual(len(calls), 12)

    def test_windows_executable_search_uses_only_absolute_path_directories(self):
        import codex_process

        bin_dir = self.root / "safe-bin"
        bin_dir.mkdir()
        for name in ("codex.exe", "git.exe"):
            (bin_dir / name).touch()
        env = {"PATH": os.pathsep.join(("", ".", "relative", f'"{bin_dir}"'))}
        with (mock.patch.object(codex_process, "os", wraps=os) as system,
              mock.patch.object(codex_process.shutil, "which", side_effect=AssertionError("implicit cwd search")),
              mock.patch.object(codex_process, "_FIND_CODEX_CACHE", None)):
            system.name, system.environ, system.pathsep = "nt", env, os.pathsep
            self.assertEqual(codex_process._absolute_path_dirs(env), [bin_dir])
            self.assertEqual(codex_run.find_codex_bin(), str(bin_dir / "codex.exe"))
            self.assertEqual(codex_run.find_git_bin(env), str(bin_dir / "git.exe"))
            env["PATH"] = "."
            self.assertIsNone(codex_run.find_git_bin(env))
            with self.assertRaises(FileNotFoundError):
                codex_run.find_codex_bin()

    def test_find_npm_can_use_supplied_path(self) -> None:
        npm = self.root / ("npm.cmd" if os.name == "nt" else "npm")
        npm.touch(mode=0o755)
        self.assertEqual(codex_run.find_npm_bin({"PATH": str(self.root)}), str(npm))
        with mock.patch.object(codex_run, "_cli_install_dirs", return_value=[]):
            self.assertIsNone(codex_run.find_npm_bin({"PATH": "."}))

    @unittest.skipUnless(os.name == "nt", "Windows npm fallback paths")
    def test_find_npm_windows_node_fallbacks(self) -> None:
        program_files = self.root / "Program Files"
        local = self.root / "LocalAppData"
        env = {"ProgramFiles": str(program_files), "LOCALAPPDATA": str(local)}
        cases = [program_files / "nodejs" / "npm.cmd",
                 local / "fnm" / "node-versions" / "v20.1.0" / "installation" / "npm.cmd",
                 local / "nvm" / "v20.1.0" / "npm.cmd"]
        for npm in cases:
            with self.subTest(npm=npm):
                npm.parent.mkdir(parents=True, exist_ok=True)
                npm.touch()
                self.assertEqual(codex_run.find_npm_bin(env), str(npm))
                npm.unlink()

    def test_cli_installer_requires_literal_confirmation_and_handles_missing_npm(self) -> None:
        installer = codex_probe.CliInstaller()
        with mock.patch.object(codex_run, "find_npm_bin", return_value=None) as find:
            for confirm in (False, 1, "true", None):
                with self.subTest(confirm=confirm), self.assertRaisesRegex(ValueError, "confirm=true"):
                    installer.start_install(self.home, self.data, confirm=confirm)
            find.assert_not_called()
            self.assertEqual(installer.get_status(self.home, self.data)["status"], "idle")
            self.assertFalse(self.data.exists())
            result = installer.start_install(self.home, self.data, confirm=True)
            self.assertEqual(result["status"], "failed")
            self.assertIn("https://nodejs.org/", result["error"])

    def wait_for_install(self, installer, predicate) -> dict:
        deadline = time.monotonic() + 5
        while True:
            status = installer.get_status(self.home, self.data)
            if predicate(status):
                return status
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for CLI install: {status}")
            time.sleep(0.01)

    def test_cli_installer_single_flight_redacts_tail_and_refreshes_doctor(self) -> None:
        installer, observer = codex_probe.CliInstaller(), codex_probe.CliInstaller()
        progress, release = threading.Event(), threading.Event()
        proc = mock.MagicMock()
        proc.wait.return_value = 0
        real_popen = subprocess.Popen

        def output():
            yield "starting\n"
            if not progress.wait(15):
                return
            yield "working\r"
            if not release.wait(15):
                return
            for i in range(95):
                yield f"progress {i}\n"
            yield ('\x1b[31mBearer token-value sk-fake-secret NPM_TOKEN=some-value '
                   'https://user:pass@npm.invalid/pkg?queryvalue=private credential-env-secret ' + chr(183) + '\x1b[0m\n')

        lines = output()
        proc.stdout.read.side_effect = lambda size: next(lines, "").encode("utf-8")
        sentinel = (self.root / "codex", 1, 1)
        diagnosis = {"onboarding": {"status": "ready"},
                     "endpoint": "https://user:pass@npm.invalid/pkg?queryvalue=private"}

        def doctor(home, data):
            self.assertEqual((home, data), (self.home, self.data))
            self.assertNotIn(sentinel, codex_run._CLI_PROBE_CACHE)
            return diagnosis

        with (mock.patch.object(codex_probe, "_CLI_INSTALLER", installer),
              mock.patch.object(codex_run, "find_npm_bin", return_value="npm.cmd") as find,
              mock.patch.object(codex_run, "build_exec_env", return_value={"NPM_TOKEN": "credential-env-secret"}),
              mock.patch.object(codex_run.subprocess, "Popen", return_value=proc) as launch,
              mock.patch.object(codex_run, "doctor_report", side_effect=doctor) as refresh,
              mock.patch.dict(codex_run._CLI_PROBE_CACHE, {sentinel: {"probed": False}})):
            try:
                first = codex_probe.start_cli_install(self.home, self.data, confirm=True)
                self.assertEqual(first["status"], "running")
                seen = self.wait_for_install(observer, lambda status: status["logs"] == ["starting"])
                self.assertEqual(seen["status"], "running")
                self.assertEqual(seen["owner_pid"], os.getpid())
                self.assertGreaterEqual(seen["updated_at"], first["updated_at"])
                second = observer.start_install(self.home, self.data, confirm=True)
                self.assertEqual(second, {**seen, "already_running": True})
                code = """
import json, sys
sys.path.insert(0, sys.argv[1])
import codex_probe

def deny_launch():
    raise AssertionError('must not discover npm or try to launch another install')

codex_probe.codex_run.find_npm_bin = deny_launch
installer = codex_probe.CliInstaller()
print(json.dumps([installer.get_status(*sys.argv[2:]), installer.start_install(*sys.argv[2:], confirm=True)]))
"""
                with real_popen([sys.executable, "-B", "-c", code, str(SERVER_DIR), str(self.home), str(self.data)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                    try:
                        stdout, stderr = child.communicate(timeout=8)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        raise
                    self.assertEqual(child.returncode, 0, stderr)
                self.assertEqual(json.loads(stdout), [seen, second])
                progress.set()
                live = self.wait_for_install(observer, lambda status: status["logs"] == ["starting", "working"])
                self.assertEqual(live["status"], "running")
                self.assertEqual(live["started_at"], first["started_at"])
            finally:
                progress.set()
                release.set()
                status = self.wait_for_install(observer, lambda status: status["status"] != "running")
            launch.assert_called_once()
            find.assert_called_once()
            refresh.assert_called_once_with(self.home, self.data)
            self.assertEqual(launch.call_args.args[0], ["npm.cmd", "install", "-g", "@openai/codex@latest"])
            self.assertIs(launch.call_args.kwargs["shell"], False)
            self.assertEqual(set(call.args for call in proc.stdout.read.call_args_list), {(4096,)})
            self.assertEqual(status["status"], "completed")
            self.assertEqual(status["doctor"], {**diagnosis, "endpoint": "https://npm.invalid/pkg"})
            self.assertEqual(len(status["logs"]), 80)
            self.assertEqual(status["logs"][0], "progress 16")
            for secret in ("token-value", "sk-fake-secret", "some-value", "user:pass", "queryvalue", "credential-env-secret",
                           chr(183), "\x1b"):
                self.assertNotIn(secret, status["logs"][-1])

    def test_cli_installer_recovers_dead_and_expired_owners(self) -> None:
        installer = codex_probe.CliInstaller()
        self.data.mkdir()
        path = self.data / codex_probe.CLI_INSTALL_STATE_FILENAME
        for dead in (True, False):
            with self.subTest(dead=dead):
                before = time.time()
                path.write_text(json.dumps({
                    "status": "running", "owner_pid": 999991 if dead else os.getpid(),
                    "started_at": before if dead else before - 361, "updated_at": before,
                    "logs": ["saved progress"], "job_id": "stale",
                }), encoding="utf-8")
                with mock.patch.object(codex_run, "is_pid_alive", return_value=not dead) as alive:
                    recovered = installer.get_status(self.home, self.data)
                    if dead:
                        alive.assert_called_once_with(999991)
                self.assertEqual(recovered["status"], "failed")
                self.assertFalse(recovered["ok"])
                self.assertIn("异常退出", recovered["error"])
                self.assertEqual(recovered["logs"], ["saved progress"])
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "failed")
                self.assertFalse(installer._publish(self.data, "stale", status="completed"))
                with mock.patch.object(codex_run, "find_npm_bin", return_value="npm"), mock.patch.object(installer, "_install"):
                    start = installer.start_install(self.home, self.data, confirm=True)
                self.assertEqual(start["status"], "running")
                self.assertEqual(start["logs"], [])
                self.assertNotEqual(json.loads(path.read_text(encoding="utf-8"))["job_id"], "stale")

    def test_cli_installer_refuses_linked_state_lock_and_ancestors(self) -> None:
        installer = codex_probe.CliInstaller()
        self.data.mkdir()
        for target in (self.data / codex_probe.CLI_INSTALL_STATE_FILENAME, self.data / ".cli-install.lock", self.root):
            with self.subTest(target=target):
                with mock.patch.object(codex_catalog, "_is_link_or_reparse_point", side_effect=lambda path: path == target):
                    with self.assertRaisesRegex(ValueError, "reparse"):
                        installer.get_status(self.home, self.data)
                    with self.assertRaisesRegex(ValueError, "reparse"):
                        installer.start_install(self.home, self.data, confirm=True)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_cli_installer_caps_unterminated_log_lines_and_resumes_at_cr_or_lf(self) -> None:
        tail = codex_probe._InstallLogTail(())
        for _ in range(1000):
            self.assertFalse(tail.feed("x" * 4096))
            self.assertLessEqual(len(tail.pending), 8192)
        self.assertEqual(len(tail.pending), 8192)
        self.assertTrue(tail.feed("ignored\rprogress\r\ncomplete\npartial"))
        self.assertEqual(list(tail.lines), ["x" * 2048, "progress", "complete"])
        self.assertEqual(tail.pending, "partial")
        self.assertTrue(tail.feed("", eof=True))
        self.assertEqual(tail.lines[-1], "partial")

    def test_cli_install_timeout_terminates_and_reaps_a_silent_process(self) -> None:
        installer = codex_probe.CliInstaller(timeout=0.2)
        kwargs = codex_run._silent_subprocess_kwargs()
        if os.name != "nt":
            kwargs["start_new_session"] = True
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, **kwargs) as proc:
            with (mock.patch.object(codex_run, "find_npm_bin", return_value="npm"),
                  mock.patch.object(codex_probe, "_launch_cli_install", return_value=proc),
                  mock.patch.object(codex_run, "terminate_process_tree", wraps=codex_run.terminate_process_tree) as terminate):
                try:
                    installer.start_install(self.home, self.data, confirm=True)
                    status = self.wait_for_install(installer, lambda s: s["status"] != "running")
                    terminate.assert_called_once_with(proc, force=True)
                    self.assertEqual(status["status"], "failed")
                    self.assertIn("安装超时", status["error"])
                    self.assertIsNotNone(proc.poll())
                    self.assertEqual(status["exit_code"], proc.returncode)
                    saved = json.loads((self.data / codex_probe.CLI_INSTALL_STATE_FILENAME).read_text(encoding="utf-8"))
                    self.assertEqual(saved["error"], status["error"])
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_normal_repo_git_trust_is_exact_and_does_not_copy_parent_env(self) -> None:
        git_bin = codex_run.find_git_bin(codex_run.build_exec_env())
        if not git_bin:
            self.skipTest("Git is not installed")
        repo = self.root / "normal repo"
        nested = repo / "src" / "deep"
        nested.mkdir(parents=True)
        codex_run.run_git(repo, ["init", "--quiet"]).check_returncode()
        self.assertEqual(codex_run.worktree_safe_git_dirs(None, nested), [
            repo.resolve().as_posix(), (repo / ".git").resolve().as_posix(),
        ])
        cmd = ["codex", "exec", "-s", "read-only", "-C", str(nested)]
        with mock.patch.dict(os.environ, {
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": "parent-secret",
            "OPENAI_API_KEY": "parent-api-key",
        }):
            untouched = list(cmd)
            codex_run.apply_worktree_git_safe_dirs(untouched, None, nested, inherit_policy="all")
            self.assertEqual(untouched, cmd)
            codex_run.apply_worktree_git_safe_dirs(cmd, None, nested, inherit_policy="core")
        joined = "\n".join(cmd)
        self.assertIn('shell_environment_policy.set.GIT_CONFIG_KEY_0="safe.directory"', joined)
        self.assertIn(f'GIT_CONFIG_VALUE_0="{repo.resolve().as_posix()}"', joined)
        self.assertIn(f'GIT_CONFIG_VALUE_1="{(repo / ".git").resolve().as_posix()}"', joined)
        for forbidden in ("parent-secret", "parent-api-key", "extraHeader", "*", nested.resolve().as_posix()):
            self.assertNotIn(forbidden, "\n".join(arg for arg in cmd if arg.startswith("shell_environment_policy.set.")))
        self.assertEqual(codex_run.worktree_safe_git_dirs(None, self.root), [])


    def test_git_trust_recovers_from_owner_check_and_leaves_non_repo_unchanged(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        repo = self.root / "foreign repo"
        nested = repo / "deep"
        nested.mkdir(parents=True)
        codex_run.run_git(repo, ["init", "--quiet"]).check_returncode()
        cmd = ["codex", "exec", "-s", "read-only"]
        with mock.patch.dict(os.environ, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                                          "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "0"}):
            original = cmd[:]
            codex_run.apply_worktree_git_safe_dirs(cmd, None, self.root, inherit_policy="core")
            self.assertEqual(cmd, original)
            result = codex_run.run_git(nested, ["rev-parse", "--show-toplevel"])
            if result.returncode == 0:
                self.skipTest("Git does not simulate different repository ownership")
            self.assertIn("dubious ownership", result.stderr)
            codex_run.apply_worktree_git_safe_dirs(cmd, None, nested, inherit_policy="core")
        entries = [json.loads(arg.split("=", 1)[1]) for arg in cmd
                   if arg.startswith("shell_environment_policy.set.GIT_CONFIG_VALUE_")]
        self.assertEqual(entries, [repo.resolve().as_posix(), (repo / ".git").resolve().as_posix()])

    def test_cli_installer_keeps_running_while_detached_install_pid_is_alive(self) -> None:
        installer = codex_probe.CliInstaller()
        self.data.mkdir()
        path = self.data / codex_probe.CLI_INSTALL_STATE_FILENAME
        dead_owner = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_owner.wait(timeout=5)
        now = time.time()
        live_ct = codex_run.get_process_create_time(os.getpid())
        path.write_text(json.dumps({
            "status": "running", "owner_pid": dead_owner.pid,
            "install_pid": os.getpid(), "install_pid_create_time": live_ct,
            "started_at": now, "updated_at": now, "logs": ["npm running"], "job_id": "detached-1",
        }), encoding="utf-8")
        status = installer.get_status(self.home, self.data)
        self.assertEqual(status["status"], "running")
        with mock.patch.object(codex_run, "find_npm_bin", side_effect=AssertionError("must not start second install")):
            second = installer.start_install(self.home, self.data, confirm=True)
        self.assertTrue(second.get("already_running"))
        self.assertEqual(second["status"], "running")

        # Even past the stale TTL (>360s), a kernel-verified live install_pid must remain running.
        path.write_text(json.dumps({
            "status": "running", "owner_pid": None,
            "install_pid": os.getpid(), "install_pid_create_time": live_ct,
            "started_at": now - codex_probe._CLI_INSTALL_STALE_SEC - 10,
            "updated_at": now - codex_probe._CLI_INSTALL_STALE_SEC - 10,
            "logs": ["long download"], "job_id": "detached-long",
        }), encoding="utf-8")
        long_status = installer.get_status(self.home, self.data)
        self.assertEqual(long_status["status"], "running")
        with mock.patch.object(codex_run, "find_npm_bin", side_effect=AssertionError("must not start duplicate install")):
            dup = installer.start_install(self.home, self.data, confirm=True)
        self.assertTrue(dup.get("already_running"))
        self.assertEqual(dup["status"], "running")

        # Once install_pid identity no longer matches (reused PID), recovery marks the stale job failed.
        path.write_text(json.dumps({
            "status": "running", "owner_pid": dead_owner.pid,
            "install_pid": os.getpid(), "install_pid_create_time": 1,
            "started_at": now, "updated_at": now, "logs": ["stale"], "job_id": "detached-2",
        }), encoding="utf-8")
        with mock.patch.object(codex_run, "get_process_create_time", return_value=2):
            recovered = installer.get_status(self.home, self.data)
        self.assertEqual(recovered["status"], "failed")

    @unittest.skipUnless(os.name == "nt", "Windows Job Object descendant cleanup")
    def test_cli_installer_windows_job_kills_descendant_after_shim_exits(self) -> None:
        shim_code = (
            "import subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(15)']); "
            "print(p.pid, flush=True)"
        )
        # Launch via _launch_popen_in_windows_job (CREATE_SUSPENDED -> Job bind -> ResumeThread).
        proc = codex_probe._launch_popen_in_windows_job([sys.executable, "-B", "-c", shim_code])
        child_pid = None
        try:
            assert proc.stdout is not None
            child_pid = int(proc.stdout.readline().decode("utf-8").strip())
            proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(codex_run.is_pid_alive(child_pid))

            reader_done = threading.Event()

            def drain_stdout() -> None:
                try:
                    assert proc.stdout is not None
                    while proc.stdout.read(4096):
                        pass
                finally:
                    reader_done.set()

            reader = threading.Thread(target=drain_stdout, daemon=True)
            reader.start()
            time.sleep(0.05)

            started = time.monotonic()
            codex_probe.CliInstaller._terminate(proc)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.5)
            self.assertTrue(reader_done.wait(timeout=1.5), "blocked stdout reader did not unblock promptly")
            deadline = time.monotonic() + 1.5
            while codex_run.is_pid_alive(child_pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(codex_run.is_pid_alive(child_pid))
        finally:
            codex_probe._close_windows_job(proc)
            if child_pid and codex_run.is_pid_alive(child_pid):
                codex_run.terminate_process_tree(child_pid, force=True)
            if proc.stdout is not None:
                proc.stdout.close()

        # If Job binding fails, the CREATE_SUSPENDED process must be killed before executing a single instruction.
        marker = self.root / "must-not-run.txt"
        marker_code = f"from pathlib import Path; Path({str(marker)!r}).write_text('ran', encoding='utf-8')"
        with mock.patch.object(codex_probe, "_attach_windows_job", side_effect=OSError("job assign denied")):
            with self.assertRaisesRegex(OSError, "job assign denied"):
                codex_probe._launch_popen_in_windows_job([sys.executable, "-B", "-c", marker_code])
        self.assertFalse(marker.exists())

        # _resume_windows_process_threads must reject still-suspended counts (>1), errors (0xFFFFFFFF), and OpenThread failures.
        for label, returns, expected in (
            ("single-resumed", [1], True),
            ("still-suspended", [2], False),
            ("error-not-masked-by-zero", [0xFFFFFFFF, 0], False),
            ("only-zero-not-suspended", [0], False),
        ):
            with self.subTest(label=label):
                fake_k32 = mock.MagicMock()
                fake_k32.CreateToolhelp32Snapshot.return_value = 99
                idx = {"n": 0}

                def _fill(snap, ptr):
                    import ctypes as _ct
                    ent = _ct.cast(ptr, _ct.POINTER(_ct.c_uint32 * 4)).contents
                    ent[2] = 100 + idx["n"]  # th32ThreadID
                    ent[3] = 4242            # th32OwnerProcessID
                    idx["n"] += 1
                    return 1

                fake_k32.Thread32First.side_effect = _fill
                fake_k32.Thread32Next.side_effect = lambda s, p: _fill(s, p) if idx["n"] < len(returns) else 0
                fake_k32.OpenThread.return_value = 55
                fake_k32.ResumeThread.side_effect = list(returns)
                with mock.patch.object(codex_probe, "_win32_job_api", return_value=fake_k32):
                    self.assertIs(codex_probe._resume_windows_process_threads(4242), expected)
                fake_k32.CloseHandle.assert_any_call(99)

    def test_probe_fingerprint_ignores_code_query_and_includes_standalone_query_params(self) -> None:
        slug = "remote/model"
        url_a = "https://relay.invalid/v1?deployment=blue&code=secret-code-1&oauth_verifier=ver-1"
        url_b = "https://relay.invalid/v1?deployment=blue&code=secret-code-2&oauth_verifier=ver-2"
        self.assertEqual(codex_catalog.redact_url(url_a), "https://relay.invalid/v1")
        self.assertEqual(codex_catalog.redact_url("https://relay.invalid/v1?deployment=blue&oauth_verifier=ver-1"),
                         "https://relay.invalid/v1")
        self.assertEqual(codex_catalog._probe_base_url_digest(url_a), codex_catalog._probe_base_url_digest(url_b))

        def write_cfg(deployment: str, code_val: str | None = None) -> None:
            code_line = f'code = "{code_val}"\n' if code_val is not None else ""
            (self.home / "config.toml").write_text(
                'model = "default-model"\nmodel_provider = "openai"\n'
                '[model_providers.relay]\nname = "Relay"\n'
                'base_url = "https://relay.invalid/v1"\nwire_api = "responses"\n'
                '[model_providers.relay.query_params]\n'
                f'deployment = "{deployment}"\n{code_line}',
                encoding="utf-8",
            )
            codex_catalog.save_workbench_config({
                "custom_models": [{"slug": slug, "provider": "relay"}],
                "defaults": {"provider": None},
            }, self.data)

        # Sensitive query_params.code is refused from entering CLI argv, while non-secret routing query_params works.
        write_cfg("blue", "secret-code-1")
        done = (json.dumps({"type": "turn.completed"}), "", 0, False)
        with (mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities()),
              mock.patch.object(codex_probe, "_run_probe", return_value=done) as run_probe):
            blocked = codex_probe.probe_model_connectivity(self.home, self.data, model=slug)
        self.assertFalse(blocked["ok"])
        run_probe.assert_not_called()

        write_cfg("blue", None)
        with (mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=self.capabilities()),
              mock.patch.object(codex_probe, "_run_probe", return_value=done)):
            result = codex_probe.probe_model_connectivity(self.home, self.data, model=slug)
        self.assertTrue(result["ok"])
        self.assertEqual(self.discovered_state(slug)["status"], "verified")
        cache_text = (self.data / codex_probe.PROBE_CACHE_FILENAME).read_text(encoding="utf-8")
        self.assertNotIn("secret-code-1", cache_text)
        self.assertNotIn("deployment", cache_text)
        # Digest ignores sensitive code param when comparing configs; changing routing query_params invalidates badge.
        write_cfg("blue", "secret-code-2")
        self.assertEqual(self.discovered_state(slug)["status"], "verified")
        write_cfg("green", None)
        self.assertEqual(self.discovered_state(slug)["status"], "untested")


if __name__ == "__main__":
    unittest.main()
