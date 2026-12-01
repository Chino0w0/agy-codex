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
            "defaults": {"provider": "openai"},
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

    def test_fingerprint_ignores_credentials_query_and_normalizes_base_url(self) -> None:
        provider = {"id": "relay", "wire_api": "responses", "env_key": "RELAY_KEY"}
        original = {**provider, "base_url": "HTTPS://alice:secret@RELAY.invalid/v1/?api_key=secret#x"}
        same = {**provider, "base_url": "https://relay.invalid/v1?tracking=y", "api_key": "sk-secret"}
        defaults = {"provider": "relay"}
        fingerprint = codex_probe.probe_fingerprint(" test/model ", None, [original], defaults)
        self.assertRegex(fingerprint, r"^[0-9a-f]{64}$")
        self.assertEqual(fingerprint, codex_probe.probe_fingerprint("test/model", "relay", [same], {}))
        self.assertNotEqual(fingerprint, codex_probe.probe_fingerprint("test/model", "other", [same], defaults))
        for key, changed in (("base_url", "https://relay.invalid/v2"), ("wire_api", "chat"), ("env_key", "NEW_KEY")):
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
            result = installer.start_install(self.home, self.data, confirm=True)
            self.assertEqual(result["status"], "failed")
            self.assertIn("https://nodejs.org/", result["error"])

    def test_cli_installer_single_flight_redacts_tail_and_refreshes_doctor(self) -> None:
        installer = codex_probe.CliInstaller()
        started, release = threading.Event(), threading.Event()
        proc = mock.MagicMock()
        proc.__enter__.return_value = proc
        proc.wait.return_value = 0

        def output():
            yield "starting\n"
            started.set()
            if not release.wait(5):
                return
            for i in range(95):
                yield f"progress {i}\n"
            yield ('\x1b[31mBearer token-value sk-fake-secret NPM_TOKEN=some-value '
                   'https://user:pass@npm.invalid/pkg?queryvalue=private credential-env-secret ' + chr(183) + '\x1b[0m\n')

        proc.stdout = output()
        sentinel = (self.root / "codex", 1, 1)
        diagnosis = {"onboarding": {"status": "ready"}}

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
                self.assertTrue(started.wait(5))
                second = codex_probe.start_cli_install(self.home, self.data, confirm=True)
                self.assertTrue(second["already_running"])
                self.assertEqual(second["logs"], ["starting"])
            finally:
                release.set()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    status = codex_probe.get_cli_install_status(self.home, self.data)
                    if status["status"] != "running":
                        break
                    time.sleep(0.01)
            launch.assert_called_once()
            find.assert_called_once()
            refresh.assert_called_once_with(self.home, self.data)
            self.assertEqual(launch.call_args.args[0], ["npm.cmd", "install", "-g", "@openai/codex@latest"])
            self.assertIs(launch.call_args.kwargs["shell"], False)
            self.assertEqual(status["status"], "completed")
            self.assertEqual(status["doctor"], diagnosis)
            self.assertEqual(len(status["logs"]), 80)
            self.assertEqual(status["logs"][0], "progress 16")
            for secret in ("token-value", "sk-fake-secret", "some-value", "user:pass", "queryvalue", "credential-env-secret",
                           chr(183), "\x1b"):
                self.assertNotIn(secret, status["logs"][-1])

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


if __name__ == "__main__":
    unittest.main()
