#!/usr/bin/env python3
"""Unit tests for `install.py` and `uninstall.py`."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import venv
from pathlib import Path
from unittest import mock

import install as installer
import uninstall as uninstaller

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_catalog  # noqa: E402
import codex_updater  # noqa: E402


@unittest.skipUnless(os.name == "nt", "Windows PATH and PowerShell wrappers only")
class TestPowerShellWrappers(unittest.TestCase):
    def test_path_order_and_py_launcher_fallback(self) -> None:
        shells = [path for name in ("powershell.exe", "pwsh.exe") if (path := shutil.which(name))]
        self.assertTrue(shells, "A Windows PowerShell host is required")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for wrapper in ("install", "uninstall"):
                shutil.copy2(REPO_ROOT / f"{wrapper}.ps1", root)
                (root / f"{wrapper}.py").write_text(
                    'import sys\nassert sys.argv[1:] == ["--plugins-dir", "with spaces"]\n'
                    f'print("{wrapper}")\nsys.exit(27)\n', encoding="utf-8", newline="\n",
                )
            for command in ("python", "py"):
                dirs = [root / f"{command} candidate {i}" for i in range(3)]
                for i, directory in enumerate(dirs):
                    directory.mkdir()
                    # 第一项模拟不可用别名；第二、三项都可用，必须停在第二项。
                    probe = 'if not "%~1"=="-3.12" exit /b 1\nshift\n' if command == "py" else ""
                    (directory / f"{command}.cmd").write_text(
                        f'@echo off\n>>"%PROBE_LOG%" echo {i}:%~nx1\n'
                        + ('exit /b 1\n' if not i else probe + 'if "%~1"=="-c" (echo True&exit /b 0)\n'
                           '"%SHIM_PYTHON%" "%~1" "%~2" "%~3"\n'), encoding="utf-8", newline="\n",
                    )
                for shell in shells:
                    for wrapper in ("install", "uninstall"):
                        with self.subTest(command=command, shell=shell, wrapper=wrapper):
                            log = root / "probes.txt"
                            log.write_bytes(b"")
                            env = {**os.environ, "PATH": os.pathsep.join(map(str, dirs)), "PROBE_LOG": str(log),
                                   "SHIM_PYTHON": sys.executable, "HOME": temp, "USERPROFILE": temp,
                                   "APPDATA": temp, "LOCALAPPDATA": temp, "POWERSHELL_TELEMETRY_OPTOUT": "1",
                                   "POWERSHELL_UPDATECHECK": "Off", "PSModuleAnalysisCachePath": str(root / "cache")}
                            proc = subprocess.run(
                                [shell, "-NoProfile", "-NonInteractive", "-File", str(root / f"{wrapper}.ps1"),
                                 "--plugins-dir", "with spaces"], cwd=root, env=env, capture_output=True, timeout=15,
                            )
                            self.assertEqual(proc.returncode, 27, proc.stderr)
                            self.assertEqual(proc.stdout.strip(), wrapper.encode())
                            expected = (["0:-c", "1:-c", f"1:{wrapper}.py"] if command == "python" else
                                        ["0:-3", "0:-3.14", "0:-3.13", "0:-3.12", "0:-3.11",
                                         "1:-3", "1:-3.14", "1:-3.13", "1:-3.12", "1:-3.12"])
                            self.assertEqual(log.read_text(encoding="utf-8").splitlines(), expected)


class TestInstaller(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.codex_home = self.home / ".codex"
        self.plugins_dir = self.home / "plugins"
        self.data_dir = self.root / "plugin_data"
        for directory in (self.codex_home, self.plugins_dir, self.data_dir):
            directory.mkdir(parents=True)
        self.installed = self.plugins_dir / "agy-codex"

        self.repo = self.root / "source"
        self.source_plugin = self.repo / "plugin" / "agy-codex"
        for name in ("install.py", "uninstall.py", "profiles/worker.config.toml"):
            dest = self.repo / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / name, dest)
        # 复制全部服务端运行模块与最小插件清单；UI 占位文件始终留在临时目录。
        original = REPO_ROOT / "plugin" / "agy-codex"
        for name in (
            "plugin.json", "hooks.json", "mcp_config.json", "rules/AGENTS.md",
            "skills/codex-dispatch/SKILL.md", "sidecars/workbench/sidecar.json",
        ):
            dest = self.source_plugin / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original / name, dest)
        server_dest = self.source_plugin / "server"
        server_dest.mkdir(parents=True, exist_ok=True)
        for py_file in (original / "server").glob("*.py"):
            shutil.copy2(py_file, server_dest / py_file.name)
        for json_file in (original / "server").glob("*.json"):
            shutil.copy2(json_file, server_dest / json_file.name)
        (server_dest / "README.md").write_text("# Dev guide\n", encoding="utf-8", newline="\n")
        assets = self.source_plugin / "assets"
        assets.mkdir()
        (assets / "app.html").write_text("<html></html>\n", encoding="utf-8", newline="\n")
        (self.source_plugin / "ui-src").mkdir()
        self.env = {
            **os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CODEX_HOME": str(self.codex_home), "AGY_CODEX_DATA_DIR": str(self.data_dir),
            "ANTIGRAVITY_PLUGINS_DIR": str(self.plugins_dir),
            "PLUGIN_DATA": str(self.data_dir), "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1",
        }

    def _run(self, script: str, *args: str, io_encoding: str = "utf-8") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(self.repo / script), *args],
            cwd=self.root,
            env={**self.env, "PYTHONIOENCODING": io_encoding},
            capture_output=True,
            encoding=io_encoding,
            timeout=30,
        )

    def _install(self, *args: str, io_encoding: str = "utf-8") -> subprocess.CompletedProcess[str]:
        return self._run(
            "install.py", "--plugins-dir", str(self.plugins_dir), "--codex-home", str(self.codex_home),
            "--data-dir", str(self.data_dir), "--skip-doctor", *args, io_encoding=io_encoding,
        )

    def _uninstall(self, *args: str, io_encoding: str = "utf-8") -> subprocess.CompletedProcess[str]:
        return self._run(
            "uninstall.py", "--plugins-dir", str(self.plugins_dir), "--data-dir", str(self.data_dir),
            *args, io_encoding=io_encoding,
        )

    def _assert_ok(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def _assert_refused(self, proc: subprocess.CompletedProcess[str], message: str) -> None:
        self.assertNotEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn(message, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def _make_symlink(self, link: Path, target: Path, *, directory: bool = False) -> None:
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation is not available")

    def test_install_preserves_existing_worker_config_and_uninstall_keep_data(self) -> None:
        existing_worker = self.codex_home / "worker.config.toml"
        existing_worker.write_text('# custom user worker\nmodel = "pinned"\n', encoding="utf-8")
        config = self.codex_home / "config.toml"
        config.write_text('model = "pinned"\n', encoding="utf-8")
        self._assert_ok(self._install())
        user_cfg = self.data_dir / "workbench-config.json"
        user_cfg.write_text('{"defaults": {"effort": "xhigh"}}\n', encoding="utf-8")

        self._assert_ok(self._install())
        for name in (
            "plugin.json", "hooks.json", "server/routing_hook.py", "rules/AGENTS.md",
            "skills/codex-dispatch/SKILL.md", ".agy-codex-install.json",
        ):
            self.assertTrue((self.installed / name).is_file(), name)
        self.assertFalse((self.installed / "ui-src").exists())
        self._assert_sidecar(Path(sys.executable), self.data_dir)
        self.assertIn("custom user worker", existing_worker.read_text(encoding="utf-8"))
        self.assertEqual(self._receipt()["profileMeta"], {"path": str(existing_worker), "managed": False})

        self._assert_ok(self._uninstall("--keep-data"))
        self.assertFalse(self.installed.exists())
        self.assertTrue(user_cfg.is_file())
        self.assertTrue(config.is_file())

        self._assert_ok(self._uninstall())
        self.assertFalse(self.data_dir.exists())
        self.assertTrue(config.is_file())

    def _receipt(self) -> dict:
        return json.loads((self.installed / installer.INSTALL_RECEIPT_FILENAME).read_text(encoding="utf-8"))

    def _legacy_personal_home(self, home: Path) -> None:
        # 只重现旧安装留给卸载器的输入。新安装器必须在写入前拒绝这种重叠布局。
        home.mkdir(parents=True, exist_ok=True)
        receipt = self._receipt()
        receipt.update(version="1.8.2", codexHome=str(home),
                       profileMeta={"path": str(home / "worker.config.toml"), "managed": False})
        installer._write_json(self.installed / installer.INSTALL_RECEIPT_FILENAME, receipt)

    def test_python_version_rejected_before_argument_handling(self) -> None:
        for module in (installer, uninstaller):
            with (self.subTest(module=module.__name__), mock.patch.object(module.sys, "version_info", (3, 10)),
                  mock.patch.object(module, "parse_args") as parse, mock.patch.object(module, "_safe_print") as output):
                self.assertEqual(module.main(), 1)
                parse.assert_not_called()
                output.assert_called_once_with("Error: Python 3.11+ is required.", error=True)

    def test_explicit_python_is_validated_before_writing(self) -> None:
        exe = self.root / "not-a-python"
        args = ["install.py", "--plugins-dir", str(self.root / "missing"), "--python", str(exe)]
        invalid = subprocess.CompletedProcess([], 1)
        with mock.patch.object(sys, "argv", args), mock.patch.object(installer.subprocess, "run", return_value=invalid):
            with self.assertRaisesRegex(ValueError, r"Python 3\.11\+"):
                installer.main()
        self.assertFalse((self.root / "missing").exists())

    def test_profile_receipt_refreshes_only_untouched_managed_profiles(self) -> None:
        self.data_dir.rmdir()
        self._assert_ok(self._install("--python", sys.executable))
        worker = self.codex_home / "worker.config.toml"
        receipt = self._receipt()
        self.assertEqual(receipt["product"], "agy-codex")
        self.assertEqual(receipt["pythonExecutable"], sys.executable)
        self.assertEqual(receipt["dataDir"], str(self.data_dir))
        self.assertEqual(receipt["codexHome"], str(self.codex_home))
        self.assertEqual(json.loads((self.data_dir / installer.DATA_RECEIPT_FILENAME).read_bytes())["product"], "agy-codex")
        mcp_cfg = json.loads((self.installed / "mcp_config.json").read_bytes())
        self.assertEqual(mcp_cfg["mcpServers"]["codex"]["env"]["CODEX_HOME"], str(self.codex_home))
        self.assertEqual(receipt["profileMeta"], {"path": str(worker), "sha256": installer.sha256_file(worker), "managed": True})
        template = self.repo / "profiles" / "worker.config.toml"
        template.write_bytes(b"# new template\n")
        self._assert_ok(self._install())
        self.assertEqual(worker.read_bytes(), template.read_bytes())
        self.assertEqual(self._receipt()["profileMeta"]["sha256"], installer.sha256_file(template))
        worker.write_bytes(b"# manual edit\n")
        self._assert_ok(self._install())
        self.assertEqual(self._receipt()["profileMeta"], {"path": str(worker), "managed": False})
        worker.write_bytes(template.read_bytes())
        template.write_bytes(b"# third template\n")
        self._assert_ok(self._install())
        self.assertEqual(worker.read_bytes(), b"# new template\n")
        self.assertIs(self._receipt()["profileMeta"]["managed"], False)

    def test_rebind_refreshes_only_python_binding_and_receipt_hashes(self) -> None:
        self._assert_ok(self._install())
        old = self._receipt()
        env_root = self.root / "Python binding"
        venv.create(env_root, with_pip=False)
        py = env_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        before = {path.relative_to(self.installed).as_posix(): path.read_bytes()
                  for path in self.installed.rglob("*") if path.is_file()}
        source_profile = self.repo / "profiles" / "worker.config.toml"
        source_profile.write_bytes(b"# not for rebind\n")
        self._assert_ok(self._install("--rebind-python", "--python", str(py), "--force"))
        worker = self.codex_home / "worker.config.toml"
        self.assertNotEqual(worker.read_bytes(), source_profile.read_bytes())
        receipt = self._receipt()
        self.assertEqual(receipt["pythonExecutable"], str(py))
        old["pythonExecutable"] = str(py)
        for entry in old["files"]:
            name = entry["path"]
            if name in {"mcp_config.json", "hooks.json", "sidecars/workbench/sidecar.json"}:
                entry["sha256"] = installer.sha256_file(self.installed / name)
            else:
                self.assertEqual((self.installed / name).read_bytes(), before[name])
        self.assertEqual(receipt, old)
        hooks = json.loads((self.installed / "hooks.json").read_bytes())["agy-codex-router"]
        prefix = installer._hook_prefix(str(py), self.installed / "server" / "routing_hook.py")
        self.assertEqual(hooks["SessionStart"][0]["command"], prefix + "SessionStart")
        self.assertEqual(hooks["PreToolUse"][0]["hooks"][0]["command"], prefix + "PreToolUse")
        cfg = json.loads((self.installed / "mcp_config.json").read_bytes())["mcpServers"]["codex"]
        self.assertEqual(cfg["command"], str(py))
        self.assertEqual(cfg["env"]["CODEX_HOME"], str(self.codex_home))

    def _assert_sidecar(self, py: Path, data: Path) -> dict:
        relative = "sidecars/workbench/sidecar.json"
        payload = (self.installed / relative).read_bytes()
        config = json.loads(payload)
        receipt = self._receipt()
        script = self.installed / "server" / "sidecar_server.py"
        self.assertEqual(receipt["uiLayout"], "sidecar-capsule")
        self.assertEqual(receipt["dataDir"], str(data.resolve()))
        self.assertTrue(Path(config["command"]).is_absolute())
        self.assertEqual(config["command"], str(py))
        self.assertEqual(config["args"], [str(script), "--data-dir", str(data.resolve())])
        server = json.loads((self.installed / "mcp_config.json").read_bytes())["mcpServers"]["codex"]
        args = server["args"]
        self.assertEqual(args[args.index("--data-dir") + 1], str(data.resolve()))
        bindings = {"AGY_CODEX_DATA_DIR": str(data.resolve())}
        if "codexHome" in receipt:
            bindings["CODEX_HOME"] = receipt["codexHome"]
        hooks = json.loads((self.installed / "hooks.json").read_bytes())["agy-codex-router"]
        for node in (server, config, hooks["SessionStart"][0], hooks["PreToolUse"][0]["hooks"][0],
                     hooks["PreInvocation"][0], hooks["Stop"][0]):
            self.assertEqual(node["env"], bindings)
        self.assertEqual(
            [item["sha256"] for item in receipt["files"] if item["path"] == relative],
            [hashlib.sha256(payload).hexdigest()],
        )
        if os.name != "nt":
            self.assertTrue(os.access(script, os.X_OK))
        return config

    def test_sidecar_capsule_layout_switch_rebind_and_receipt_hash(self) -> None:
        self.data_dir = self.root / "Data with spaces"
        self._assert_ok(self._install("--ui-layout", "mcp-only"))
        self.assertFalse((self.installed / "sidecars").exists())
        self.assertEqual(self._receipt()["uiLayout"], "mcp-only")
        self._assert_ok(self._install())
        self.assertFalse((self.installed / "sidecars").exists())
        self.assertEqual(self._receipt()["uiLayout"], "mcp-only")
        self._assert_ok(self._install("--ui-layout", "sidecar-capsule"))
        config = self._assert_sidecar(Path(sys.executable), self.data_dir)
        venv_root = self.root / "Capsule Python"
        venv.create(venv_root, with_pip=False)
        py = venv_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self._assert_ok(self._install("--rebind-python", "--python", str(py)))
        self.assertEqual(self._assert_sidecar(py, self.data_dir), {**config, "command": str(py)})
        self._assert_ok(self._install("--ui-layout", "mcp-default"))
        self.assertFalse((self.installed / "sidecars").exists())
        receipt = self._receipt()
        self.assertEqual(receipt["uiLayout"], "mcp-default")
        self.assertFalse(any(item["path"].startswith("sidecars/") for item in receipt["files"]))

    def test_sidecar_capsule_uses_default_data_root_without_override(self) -> None:
        self.env.pop("AGY_CODEX_DATA_DIR")
        self._assert_ok(self._run(
            "install.py", "--plugins-dir", str(self.plugins_dir), "--codex-home", str(self.codex_home),
            "--skip-doctor",
        ))
        data = self.home / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
        self._assert_sidecar(Path(sys.executable), data)
        self.assertTrue(codex_catalog.is_valid_data_receipt(data))

    def test_sidecar_capsule_uses_environment_data_root_without_cli_override(self) -> None:
        self._assert_ok(self._run(
            "install.py", "--plugins-dir", str(self.plugins_dir), "--codex-home", str(self.codex_home),
            "--skip-doctor", "--ui-layout", "sidecar-capsule",
        ))
        self._assert_sidecar(Path(sys.executable), self.data_dir)
        self.assertTrue(codex_catalog.is_valid_data_receipt(self.data_dir))

    def test_manual_upgrade_prefers_cli_then_receipt_including_legacy_environment_home(self) -> None:
        home = self.root / "custom home"
        self.env["CODEX_HOME"] = str(home)
        self._assert_ok(self._run("install.py", "--skip-doctor", "--ui-layout", "mcp-only"))
        receipt = self._receipt()
        self.assertEqual(receipt.pop("codexHome"), str(home))
        self.assertEqual(receipt["dataDir"], str(self.data_dir))
        receipt["version"] = "1.8.2"
        installer._write_json(self.installed / installer.INSTALL_RECEIPT_FILENAME, receipt)
        unrelated = self.root / "ambient"
        self.env.update(CODEX_HOME=str(unrelated / "home"), AGY_CODEX_DATA_DIR=str(unrelated / "data"),
                        PLUGIN_DATA=str(unrelated / "other"))
        for _ in range(2):
            self._assert_ok(self._run("install.py", "--skip-doctor"))
            receipt = self._receipt()
            self.assertEqual(receipt["uiLayout"], "mcp-only")
            self.assertEqual(receipt["codexHome"], str(home))
            self.assertEqual(receipt["dataDir"], str(self.data_dir))
            self.assertFalse(unrelated.exists())
        self.data_dir = self.root / "explicit override"
        self._assert_ok(self._install("--ui-layout", "sidecar-capsule"))
        self.assertEqual(self._receipt()["codexHome"], str(self.codex_home))
        self._assert_sidecar(Path(sys.executable), self.data_dir)

    def test_legacy_updater_can_upgrade_without_binding_default_home_or_bypassing_overlap_guard(self) -> None:
        self.env.pop("CODEX_HOME")
        self.env.pop("AGY_CODEX_DATA_DIR")
        self.data_dir = self.home / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
        self._assert_ok(self._run("install.py", "--skip-doctor"))
        receipt = self._receipt()
        receipt["version"] = "1.8.2"
        self.assertNotIn("codexHome", receipt)
        self.assertEqual(receipt["profileMeta"]["path"], str(self.codex_home / "worker.config.toml"))
        self.assertEqual(receipt["dataDir"], str(self.data_dir))
        installer._write_json(self.installed / installer.INSTALL_RECEIPT_FILENAME, receipt)
        unrelated = self.root / "ambient"
        self.env.update(CODEX_HOME=str(unrelated / "home"), AGY_CODEX_DATA_DIR=str(unrelated / "data"))
        self._assert_ok(self._run("install.py", "--skip-doctor"))
        self.assertNotIn("codexHome", self._receipt())
        self.assertEqual(self._receipt()["profileMeta"], receipt["profileMeta"])
        self._assert_sidecar(Path(sys.executable), self.data_dir)
        self.assertFalse(unrelated.exists())
        installer._write_json(self.installed / installer.INSTALL_RECEIPT_FILENAME, receipt)
        job_id = "a" * 32
        nested = self.data_dir / "update-jobs" / f"{job_id}-fixture" / "source" / "fixture"
        shutil.copytree(self.repo, nested)
        self.repo = nested
        self._assert_refused(self._install(), "overlapping data directory")
        installer._write_json(self.data_dir / "update.lock", {"pid": os.getpid(), "job_id": job_id})
        self._assert_ok(self._install("--ui-layout", "sidecar-capsule"))
        self.assertNotIn("codexHome", self._receipt())
        self._assert_sidecar(Path(sys.executable), self.data_dir)
        self.assertEqual(list(self.plugins_dir.glob(".agy-codex-*")), [])

    def test_commit_sha_receipt_prefers_explicit_value(self) -> None:
        receipt = self.installed / ".agy-codex-install.json"
        sha = "a" * 40
        self._assert_ok(self._install("--commit-sha", sha))
        self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["commitSha"], sha)

        (self.repo / ".git").mkdir()
        git_head = "b" * 40
        git_result = subprocess.CompletedProcess([], 0, stdout=f"{git_head}\n")
        with mock.patch.object(installer.subprocess, "run", return_value=git_result) as git:
            installer.install_plugin(self.repo, self.plugins_dir)
            git.assert_called_once()
            self.assertEqual(git.call_args.args[0], ["git", "-C", str(self.repo), "rev-parse", "HEAD"])
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["commitSha"], git_head)
            git.reset_mock()
            installer.install_plugin(self.repo, self.plugins_dir, commit_sha=sha)
            git.assert_not_called()
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["commitSha"], sha)

    def test_upgrade_preserves_profile_until_forced(self) -> None:
        self._assert_ok(self._install())
        existing_worker = self.codex_home / "worker.config.toml"
        existing_worker.write_text("# Keep this profile\n", encoding="utf-8")
        stale_file = self.installed / "removed-in-upgrade.txt"
        stale_file.write_text("old bundle", encoding="utf-8")
        self._assert_ok(self._install())
        self.assertEqual(existing_worker.read_text(encoding="utf-8"), "# Keep this profile\n")
        self.assertFalse(stale_file.exists())
        self._assert_ok(self._install("--force"))
        self.assertEqual(existing_worker.read_bytes(), (self.repo / "profiles/worker.config.toml").read_bytes())
        self.assertEqual(list(self.plugins_dir.glob(".agy-codex-*")), [])

    def test_force_refuses_symlink_worker_profile(self) -> None:
        target = self.root / "target.toml"
        target.write_text("unchanged", encoding="utf-8")
        worker = self.codex_home / "worker.config.toml"
        self._make_symlink(worker, target)
        self._assert_refused(self._install("--force"), "symlink or reparse point")
        self.assertTrue(worker.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")
        self.assertFalse(self.installed.exists())

    def test_force_refuses_directory_worker_profile(self) -> None:
        worker = self.codex_home / "worker.config.toml"
        worker.mkdir()
        self._assert_refused(self._install("--force"), "not a directory")
        self.assertEqual(list(worker.iterdir()), [])
        self.assertFalse(self.installed.exists())

    def test_refuses_source_plugin_destination(self) -> None:
        metadata = self.source_plugin / "plugin.json"
        original = metadata.read_bytes()
        for destination in (self.repo / "plugin", self.source_plugin):
            with self.subTest(destination=destination):
                self._assert_refused(self._install("--plugins-dir", str(destination)), "source plugin")
        self.assertEqual(metadata.read_bytes(), original)
        self.assertTrue((self.source_plugin / "assets/app.html").is_file())

    def test_refuses_unrelated_plugin_directory(self) -> None:
        self.installed.mkdir()
        metadata = self.installed / "plugin.json"
        metadata.write_text('{"name": "other-plugin"}', encoding="utf-8")
        marker = self.data_dir / "workbench-config.json"
        marker.touch()
        self._assert_refused(self._install(), "not marked as Agy Codex")
        self._assert_refused(self._uninstall(), "without a valid Agy Codex install receipt")
        self.assertEqual(json.loads(metadata.read_text(encoding="utf-8"))["name"], "other-plugin")
        self.assertTrue(marker.is_file())

    def test_invalid_install_receipt_cannot_authorize_install_or_uninstall(self) -> None:
        self.installed.mkdir()
        receipt = self.installed / installer.INSTALL_RECEIPT_FILENAME
        sentinel = self.installed / "user.txt"
        sentinel.touch()
        for invalid in ('{}', '[]', '{"product": "other"}', 'not JSON',
                        '{"product":"other","name":"agy-codex"}', '{"product":"agy-codex","dataDir":"relative"}',
                        '{"product":"agy-codex","codexHome":null}', '{"product":"agy-codex","uiLayout":[]}'):
            with self.subTest(invalid=invalid):
                receipt.write_text(invalid, encoding="utf-8")
                self._assert_refused(self._install(), "not marked as Agy Codex")
                self._assert_refused(self._uninstall("--keep-data"), "without a valid Agy Codex install receipt")
                self.assertTrue(sentinel.is_file())

    def test_profile_writability_is_checked_before_switch(self) -> None:
        self._assert_ok(self._install())
        worker = self.codex_home / "worker.config.toml"
        before = (self.installed / installer.INSTALL_RECEIPT_FILENAME).read_bytes()
        access = os.access
        for blocked in (worker, worker.parent):
            with (self.subTest(blocked=blocked),
                  mock.patch.object(installer.os, "access", side_effect=lambda p, m: p != blocked and access(p, m)),
                  mock.patch.object(installer.os, "replace") as replace):
                with self.assertRaisesRegex(PermissionError, "not writable"):
                    installer.install_plugin(self.repo, self.plugins_dir, target_profile=worker)
                replace.assert_not_called()
            self.assertEqual((self.installed / installer.INSTALL_RECEIPT_FILENAME).read_bytes(), before)
            self.assertEqual(list(self.plugins_dir.glob(".agy-codex-*")), [])

    def test_uninstall_refuses_legacy_plugin_directory_without_receipt(self) -> None:
        self.installed.mkdir()
        shutil.copy2(self.source_plugin / "plugin.json", self.installed / "plugin.json")
        unknown = self.installed / "user.txt"
        unknown.write_text("keep me", encoding="utf-8")
        self._assert_refused(self._uninstall(), "without a valid Agy Codex install receipt")
        self.assertTrue((self.installed / "plugin.json").is_file())
        self.assertEqual(unknown.read_text(encoding="utf-8"), "keep me")
        self._assert_ok(self._install())
        self.assertTrue((self.installed / installer.INSTALL_RECEIPT_FILENAME).is_file())

    def test_uninstall_refuses_source_tree_even_with_valid_receipt(self) -> None:
        self._assert_ok(self._install())
        receipt = self.source_plugin / installer.INSTALL_RECEIPT_FILENAME
        shutil.copy2(self.installed / receipt.name, receipt)
        manifest = self.source_plugin / "plugin.json"
        original = manifest.read_bytes()
        self._assert_refused(self._uninstall("--plugins-dir", str(self.source_plugin.parent)), "source tree")
        # 即使没有 ui-src，也识别 plugin/agy-codex 上方的检出标记。
        (self.source_plugin / "ui-src").rmdir()
        self._assert_refused(self._uninstall("--plugins-dir", str(self.source_plugin.parent)), "source tree")
        self.assertEqual(manifest.read_bytes(), original)
        self.assertTrue(receipt.is_file())
        self.assertTrue(self.data_dir.is_dir())

    def test_real_install_receipts_are_consumed_and_uninstall_preserves_unknown_files(self) -> None:
        commit = "a" * 40
        self._assert_ok(self._install("--commit-sha", commit))
        marker = self.data_dir / installer.DATA_RECEIPT_FILENAME
        original_receipt = marker.read_bytes()
        self.assertEqual(set(json.loads(original_receipt)), {"product", "schema_version", "created_at"})
        self.assertTrue(codex_catalog.is_valid_data_receipt(self.data_dir))
        self.assertEqual(codex_catalog.read_install_receipt(self.installed), self._receipt())
        self.assertEqual(codex_updater.read_local_install_info(self.installed)["current_commit"], commit)
        self.assertTrue(codex_updater.read_local_install_info(self.installed)["can_self_update"])
        codex_catalog.save_workbench_config({"enabled": False}, self.data_dir)
        self.assertEqual(marker.read_bytes(), original_receipt)

        unknown = self.installed / "server" / "user.txt"
        unknown.touch()
        cache = self.installed / "server" / "__pycache__"
        cache.mkdir()
        (cache / "codex_run.cpython-311.pyc").touch()
        self._assert_ok(self._uninstall())
        self.assertEqual(list((self.installed / "server").iterdir()), [unknown])
        receipt = self.installed / installer.INSTALL_RECEIPT_FILENAME
        self.assertEqual(set(self.installed.iterdir()), {unknown.parent, receipt})
        self.assertEqual(self._receipt()["commitSha"], commit)
        self.assertFalse(self.data_dir.exists())
        unknown.unlink()
        self._assert_ok(self._uninstall())
        self.assertFalse(self.installed.exists())

    def test_uninstall_rejects_traversal_in_receipt_before_deleting_any_file(self) -> None:
        self._assert_ok(self._install())
        receipt = self._receipt()
        outside = self.plugins_dir / "user.txt"
        outside.touch()
        receipt["files"].append({"path": "../user.txt"})
        (self.installed / installer.INSTALL_RECEIPT_FILENAME).write_text(json.dumps(receipt), encoding="utf-8")
        self._assert_refused(self._uninstall(), "Invalid file path")
        self.assertTrue(outside.is_file())
        self.assertTrue((self.installed / "plugin.json").is_file())

    def test_refuses_symlink_plugin_and_data_directories(self) -> None:
        target = self.root / "linked-data"
        target.mkdir()
        marker = target / ".agy-codex-install.json"
        marker.write_text("{}", encoding="utf-8")
        self._make_symlink(self.installed, target, directory=True)
        self._assert_refused(self._install(), "symlink or reparse point")
        self._assert_refused(self._uninstall(), "symlink or reparse point")
        self.assertTrue(self.installed.is_symlink())
        self.installed.unlink()
        self._assert_ok(self._install())
        data_link = self.root / "data-link"
        self._make_symlink(data_link, target, directory=True)
        self._assert_refused(self._uninstall("--data-dir", str(data_link)), "symlink or reparse point")
        self.assertTrue(marker.is_file())
        self.assertTrue(self.installed.is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows junctions only")
    def test_refuses_windows_junction_plugin_directory(self) -> None:
        target = self.root / "junction-target"
        target.mkdir()
        marker = target / ".agy-codex-install.json"
        marker.write_text("{}", encoding="utf-8")
        proc = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(self.installed), str(target)],
            capture_output=True, timeout=30,
        )
        if proc.returncode:
            self.skipTest(f"Junction creation unavailable: {proc.stderr!r}")
        self._assert_refused(self._install(), "symlink or reparse point")
        self._assert_refused(self._uninstall(), "symlink or reparse point")
        self.assertTrue(marker.is_file())

    def test_failed_staging_preserves_old_install(self) -> None:
        self._assert_ok(self._install())
        old_receipt = (self.installed / ".agy-codex-install.json").read_bytes()
        old_hooks = (self.installed / "hooks.json").read_bytes()
        (self.source_plugin / "hooks.json").write_text("not JSON", encoding="utf-8")
        fresh = self.root / "new data"
        self._assert_refused(self._install("--data-dir", str(fresh)), "Installation failed")
        self.assertFalse(fresh.exists())
        self.assertEqual((self.installed / "hooks.json").read_bytes(), old_hooks)
        self.assertEqual((self.installed / ".agy-codex-install.json").read_bytes(), old_receipt)
        self.assertEqual(list(self.plugins_dir.glob(".agy-codex-*")), [])

    def test_install_rejects_all_data_overlaps_before_staging_or_claiming(self) -> None:
        plugins = self.root / "new plugins"
        profile = self.root / "profile" / "worker.config.toml"
        home = self.root / "codex"
        for protected in (self.source_plugin, plugins, plugins / "agy-codex", profile.parent, home):
            for data in (protected, protected / "child", protected.parent):
                with self.subTest(data=data), self.assertRaisesRegex(ValueError, "overlapping data directory"):
                    installer.install_plugin(self.repo, plugins, target_profile=profile, data_dir=data, codex_home=home)
                self.assertFalse(plugins.exists())
                self.assertFalse(profile.parent.exists())
                self.assertFalse((data / installer.DATA_RECEIPT_FILENAME).exists())
        self._assert_ok(self._install())
        nested = self.installed / "data"
        codex_catalog.ensure_data_receipt(nested)
        sentinel = nested / "runs"
        sentinel.mkdir()
        self._assert_refused(self._install("--data-dir", str(nested)), "overlapping data directory")
        self.assertTrue(sentinel.is_dir())
        receipt = {**self._receipt(), "dataDir": str(nested)}
        installer._write_json(self.installed / installer.INSTALL_RECEIPT_FILENAME, receipt)
        self._assert_refused(self._install(), "containing its data directory")
        self.assertTrue(sentinel.is_dir())

    def test_failed_switch_restores_old_install(self) -> None:
        self._assert_ok(self._install())
        sentinel = self.installed / "old-install.txt"
        sentinel.touch()
        replace = os.replace

        def fail_switch(source: Path, target: Path) -> None:
            if source == self.installed:
                self.assertEqual(target.parent, self.plugins_dir)
                self.assertTrue(target.name.startswith(".agy-codex-backup-"))
            if source.name.startswith(".agy-codex-stage-"):
                self.assertFalse(self.installed.exists())
                self.assertEqual(source.parent, self.plugins_dir)
                self.assertFalse((source / ".agy-codex-install.json").exists())
                raise OSError("simulated switch failure")
            replace(source, target)

        with mock.patch.object(installer.os, "replace", side_effect=fail_switch):
            with self.assertRaisesRegex(OSError, "simulated switch failure"):
                installer.install_plugin(self.repo, self.plugins_dir)
        self.assertTrue(sentinel.is_file())
        self.assertEqual(list(self.plugins_dir.glob(".agy-codex-*")), [])

    def test_unicode_paths_and_absolute_hook_commands(self) -> None:
        self.plugins_dir = self.home / "Plugin 安装"
        self.codex_home = self.home / "Codex 安装"
        self.data_dir = self.root / "Data 安装"
        self.data_dir.mkdir()
        self.installed = self.plugins_dir / "agy-codex"
        self._assert_ok(self._install(io_encoding="ascii"))
        (self.data_dir / "workbench-config.json").write_text('{"enabled": false}', encoding="utf-8")

        server = json.loads((self.installed / "mcp_config.json").read_text(encoding="utf-8"))
        py_cmd = server["mcpServers"]["codex"]["command"]
        self.assertEqual(py_cmd, sys.executable)
        script = self.installed / "server" / "routing_hook.py"
        self.assertTrue(Path(py_cmd).is_absolute())
        self.assertTrue(script.is_absolute())

        hooks = json.loads((self.installed / "hooks.json").read_text(encoding="utf-8"))["agy-codex-router"]
        self.assertTrue(hooks["enabled"])
        commands = {
            "SessionStart": hooks["SessionStart"][0]["command"],
            "PreToolUse": hooks["PreToolUse"][0]["hooks"][0]["command"],
            "PreInvocation": hooks["PreInvocation"][0]["command"],
        }
        blank_cwd = self.root / "empty cwd"
        blank_cwd.mkdir()
        env = {
            **self.env, "PATH": "", "CODEX_HOME": str(self.codex_home),
            "PLUGIN_DATA": str(self.data_dir), "AGY_CODEX_DATA_DIR": str(self.data_dir),
        }
        for event, command in commands.items():
            with self.subTest(event=event):
                expected = (
                    f'"{py_cmd}" "{script}" {event}'
                    if os.name == "nt"
                    else shlex.join((py_cmd, str(script), event))
                )
                self.assertEqual(command, expected)
                proc = subprocess.run(
                    command, shell=os.name != "nt", cwd=blank_cwd, env=env, input="{}",
                    capture_output=True, encoding="utf-8", timeout=30,
                )
                self._assert_ok(proc)
                result = json.loads(proc.stdout)
                if event == "SessionStart":
                    self.assertIn("enabled=false", result["injectSteps"][0]["systemMessage"]["systemMessage"])
                elif event == "PreInvocation":
                    self.assertEqual(result, {})
                else:
                    self.assertEqual(result, {"decision": "allow"})

        self._assert_ok(self._uninstall(io_encoding="ascii"))
        self.assertFalse(self.installed.exists())
        self.assertFalse(self.data_dir.exists())

    def test_doctor_path_output_with_ascii_redirection(self) -> None:
        self.codex_home = self.home / "Codex 安装"
        doctor = self.source_plugin / "server" / "codex_run.py"
        doctor.write_text(
            'import json, os\nprint(json.dumps({"home": os.environ["CODEX_HOME"]}, ensure_ascii=False))\n',
            encoding="utf-8",
            newline="\n",
        )
        proc = self._run(
            "install.py", "--plugins-dir", str(self.plugins_dir), "--codex-home", str(self.codex_home),
            "--data-dir", str(self.data_dir), io_encoding="ascii",
        )
        self._assert_ok(proc)
        self.assertIn("Codex ??", json.loads(proc.stdout.splitlines()[-1])["home"])

    def test_uninstall_rejects_protected_and_overlapping_data_before_deleting_plugin(self) -> None:
        self._assert_ok(self._install())
        plugin_child = self.installed / "nested-data"
        plugins_child = self.plugins_dir / "nested-data"
        codex_child = self.codex_home / "nested-data"
        for child in (plugin_child, plugins_child, codex_child):
            child.mkdir()
        for protected in (
            self.codex_home, self.home, self.root, self.plugins_dir, self.installed,
            plugin_child, plugins_child, codex_child,
        ):
            with self.subTest(protected=protected):
                marker = protected / "workbench-config.json"
                marker.touch()
                self._assert_refused(self._uninstall("--data-dir", str(protected)), "Refusing to remove")
                self.assertTrue(marker.is_file())
                self.assertTrue((self.installed / ".agy-codex-install.json").is_file())

    def test_install_and_uninstall_reject_unmarked_nonempty_custom_data(self) -> None:
        self._assert_ok(self._install())
        install_receipt = self._receipt()
        self.data_dir = self.data_dir / "agy-codex"
        (self.data_dir / "runs").mkdir(parents=True)
        unrelated = self.data_dir / "unrelated.txt"
        unrelated.touch()
        marker = self.data_dir / installer.DATA_RECEIPT_FILENAME
        for invalid in (None, '{}', '[]', '{"product": "agy-codex"}', 'not JSON'):
            with self.subTest(invalid=invalid):
                if invalid is not None:
                    marker.write_text(invalid, encoding="utf-8")
                self._assert_refused(self._install(), "Refusing to claim non-empty directory")
                self._assert_refused(self._uninstall(), "not marked as Agy Codex")
                if invalid is None:
                    self.assertFalse(marker.exists())
                else:
                    self.assertEqual(marker.read_text(encoding="utf-8"), invalid)
                self.assertFalse((self.data_dir / ".workbench-config.lock").exists())
        self.assertTrue(unrelated.is_file())
        self.assertEqual(self._receipt(), install_receipt)

    def test_uninstall_removes_runtime_artifacts_and_allows_reinstall(self) -> None:
        self._assert_ok(self._install())
        for name in (
            "runtime-broker.token", "runtime-broker.json", "runtime-broker.epoch", "runtime-broker.lock",
            "active-scope.json", "scope-title-cache.json", ".scope.lock", "model-probes.json", ".model-probes.lock",
            ".run-lifecycle.lock", ".catalog-sync-0123456789ab.lock", ".catalog-sync-fedcba987654.lock",
            "cli-install-state.json", ".cli-install.lock", ".stop-guard.lock", "stop-guard.json",
        ):
            (self.data_dir / name).touch()
        endpoint = self.data_dir / "runtime-broker.sock"
        if os.name == "nt":
            endpoint.touch()
        else:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.bind(str(endpoint))
            self.assertTrue(endpoint.is_socket())
        control = self.data_dir / "broker-control"
        control.mkdir()
        (control / "group.json").write_bytes(b"{}\n")
        for home_id in ("default", "oauth-private", "relay-1"):
            private, _ = codex_catalog.ensure_private_codex_home_with_receipt(
                self.data_dir, self.codex_home, home_id=home_id,
            )
            (private / "auth.json").write_bytes(b"{}\n")
            (private / "sessions").mkdir()
            (private / "sessions" / "rollout-test.jsonl").write_bytes(b"{}\n")
        personal = self.codex_home / "auth.json"
        personal.write_bytes(b"synthetic personal data")
        self._assert_ok(self._uninstall())
        self.assertFalse(self.installed.exists())
        self.assertFalse(self.data_dir.exists())
        self.assertEqual(personal.read_bytes(), b"synthetic personal data")
        self._assert_ok(self._install())
        self.assertTrue(codex_catalog.is_valid_data_receipt(self.data_dir))
        self.assertEqual(self._receipt()["dataDir"], str(self.data_dir))

    def test_uninstall_uses_receipt_before_default_with_unset_or_blank_env(self) -> None:
        fallback = self.home / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
        codex_catalog.ensure_data_receipt(fallback)
        sentinel = fallback / "workbench-config.json"
        sentinel.touch()
        for blank in (False, True):
            with self.subTest(blank=blank):
                plugins = self.home / ".gemini" / "config" / "plugins" if blank else self.plugins_dir
                self._assert_ok(self._install("--plugins-dir", str(plugins)))
                if blank:
                    for key in ("ANTIGRAVITY_PLUGINS_DIR", "AGY_CODEX_DATA_DIR", "CODEX_HOME"):
                        self.env[key] = " \t "
                else:
                    self.env.pop("AGY_CODEX_DATA_DIR")
                self._assert_ok(self._run("uninstall.py"))
                self.assertFalse((plugins / "agy-codex").exists())
                self.assertFalse(self.data_dir.exists())
                self.assertTrue(sentinel.is_file())
        # 安装收据也缺失时才清理默认数据目录。
        self._assert_ok(self._run("uninstall.py"))
        self.assertFalse(fallback.exists())

    def test_uninstall_trims_paths_and_respects_cli_then_env_over_receipt(self) -> None:
        override = self.root / "environment data"
        codex_catalog.ensure_data_receipt(override)
        self._assert_ok(self._install())
        self.env.update(ANTIGRAVITY_PLUGINS_DIR=f"  {self.plugins_dir} ", AGY_CODEX_DATA_DIR=f" {override} ",
                        CODEX_HOME=f"  {override / 'personal'} ")
        self._assert_refused(self._run("uninstall.py"), "Refusing to remove")
        self.assertTrue(self.installed.is_dir())
        self.env["CODEX_HOME"] = str(self.codex_home)
        self._assert_ok(self._run("uninstall.py"))
        self.assertFalse(self.installed.exists())
        self.assertFalse(override.exists())
        self.assertTrue(codex_catalog.is_valid_data_receipt(self.data_dir))
        codex_catalog.ensure_data_receipt(override)
        self._assert_ok(self._uninstall())
        self.assertFalse(self.data_dir.exists())
        self.assertTrue(codex_catalog.is_valid_data_receipt(override))

    def test_uninstall_records_personal_home_before_removing_install_receipt(self) -> None:
        self._assert_ok(self._install())
        private = codex_catalog.ensure_private_codex_home(self.data_dir, self.codex_home)
        personal = private / "personal"
        self._legacy_personal_home(personal)
        config = personal / "config.toml"
        config.write_bytes(b"# personal\n")
        self.env.pop("AGY_CODEX_DATA_DIR")
        self._assert_ok(self._run("uninstall.py"))
        self.assertFalse(self.installed.exists())
        receipt = self.data_dir / installer.DATA_RECEIPT_FILENAME
        self.assertIs(json.loads(receipt.read_bytes())["protected_private_codex_home"], True)
        self.env.pop("CODEX_HOME")
        self._assert_ok(self._uninstall())
        self.assertEqual(config.read_bytes(), b"# personal\n")
        self.assertTrue(receipt.is_file())

    def test_uninstall_data_override_still_protects_the_installed_personal_home(self) -> None:
        self._assert_ok(self._install())
        private = codex_catalog.ensure_private_codex_home(self.data_dir, self.codex_home)
        self._legacy_personal_home(private)
        sentinel = private / "config.toml"
        sentinel.write_bytes(b"# personal\n")
        guard = self.data_dir / "stop-guard.json"
        guard.touch()
        override = self.root / "override"
        codex_catalog.ensure_data_receipt(override)
        self._assert_ok(self._uninstall("--data-dir", str(override)))
        self.assertFalse(override.exists())
        self.assertFalse(self.installed.exists())
        self.assertTrue(guard.is_file())
        self._assert_ok(self._uninstall())
        self.assertFalse(guard.exists())
        self.assertEqual(sentinel.read_bytes(), b"# personal\n")

    def test_uninstall_skips_linked_ownership_marker_and_runtime_entries(self) -> None:
        self._assert_ok(self._install())
        outside, _ = codex_catalog.ensure_private_codex_home_with_receipt(
            self.root / "outside", self.codex_home, home_id="oauth-private",
        )
        marker = outside / uninstaller.PRIVATE_CODEX_HOME_MARKER
        private = self.data_dir / "private_homes" / outside.name
        private.mkdir(parents=True)
        sentinel = private / "notes.txt"
        sentinel.touch()
        links = (private / marker.name, self.data_dir / "runtime-broker.token",
                 self.data_dir / ".catalog-sync-0123456789ab.lock")
        for link in links:
            self._make_symlink(link, marker)
        self._make_symlink(self.data_dir / "broker-control", outside, directory=True)
        self._assert_ok(self._uninstall())
        self.assertTrue(marker.is_file())
        self.assertTrue(sentinel.is_file())
        self.assertTrue(all(link.is_symlink() for link in links))
        self.assertTrue((self.data_dir / "broker-control").is_symlink())
        self.assertTrue(codex_catalog.is_valid_data_receipt(self.data_dir))

    def test_uninstall_filters_named_homes_and_preserves_unowned_entries_across_retries(self) -> None:
        self._assert_ok(self._install())
        managed, _ = codex_catalog.ensure_private_codex_home_with_receipt(
            self.data_dir, self.codex_home, home_id="oauth-private",
        )
        personal, _ = codex_catalog.ensure_private_codex_home_with_receipt(
            self.data_dir, self.codex_home, home_id="personal",
        )
        self._legacy_personal_home(personal)
        marker = managed / uninstaller.PRIVATE_CODEX_HOME_MARKER
        container = managed.parent
        invalid = {**json.loads(marker.read_bytes()), "home_id": "invalid-json", "extra": float("nan")}
        unowned = {"unmarked": None, "bad": b"{}", "copy": marker.read_bytes(),
                   "invalid-json": json.dumps(invalid).encode("utf-8")}
        for name, content in unowned.items():
            directory = container / name
            directory.mkdir()
            if content is not None:
                (directory / marker.name).write_bytes(content)
            (directory / "notes.txt").touch()
        (container / "notes.txt").touch()
        (personal / "auth.json").write_bytes(b"synthetic personal data")
        lookalikes = (".catalog-sync-user.lock", ".catalog-sync-0123456789ab.lock.bak")
        for name in lookalikes:
            (self.data_dir / name).touch()
        for _ in range(2):
            self._assert_ok(self._uninstall())
            self.assertFalse(self.installed.exists())
            self.assertFalse(managed.exists())
            self.assertEqual((personal / "auth.json").read_bytes(), b"synthetic personal data")
            self.assertTrue((container / "notes.txt").is_file())
            for name in unowned:
                self.assertTrue((container / name / "notes.txt").is_file())
            self.assertTrue(all((self.data_dir / name).is_file() for name in lookalikes))
            self.assertTrue(codex_catalog.is_valid_data_receipt(self.data_dir))

    def test_reinstall_excludes_only_the_named_home_protected_by_uninstall(self) -> None:
        self._assert_ok(self._install())
        homes = {}
        for home_id in ("default", "relay", "relay-personal"):
            homes[home_id], _ = codex_catalog.ensure_private_codex_home_with_receipt(
                self.data_dir, self.codex_home, home_id=home_id,
            )
        self._legacy_personal_home(homes["relay-personal"])
        self._assert_ok(self._uninstall("--keep-data"))
        self._assert_ok(self._install())
        receipt = json.loads((self.data_dir / installer.DATA_RECEIPT_FILENAME).read_bytes())
        self.assertEqual(receipt["protected_private_home_ids"], ["relay-personal"])
        with self.assertRaisesRegex(ValueError, "previously identified as personal"):
            codex_catalog.ensure_private_codex_home_with_receipt(
                self.data_dir, self.codex_home, home_id="relay-personal",
            )
        visible = {row["home_id"] for row in codex_catalog.list_private_home_receipts(self.data_dir)}
        self.assertEqual(visible, {"default", "relay"})
        self.assertEqual(codex_catalog.ensure_private_codex_home_with_receipt(
            self.data_dir, self.codex_home, home_id="relay",
        ), (homes["relay"], "relay"))

    def test_invalid_named_home_protection_record_does_not_authorize_reuse(self) -> None:
        codex_catalog.ensure_private_codex_home_with_receipt(self.data_dir, self.codex_home, home_id="relay")
        path = self.data_dir / installer.DATA_RECEIPT_FILENAME
        receipt = json.loads(path.read_bytes())
        for invalid in ("relay", [None], {"relay": True}):
            with self.subTest(invalid=invalid):
                receipt["protected_private_home_ids"] = invalid
                path.write_text(json.dumps(receipt), encoding="utf-8", newline="\n")
                with self.assertRaisesRegex(ValueError, "Invalid private home protection record"):
                    codex_catalog.ensure_private_codex_home_with_receipt(
                        self.data_dir, self.codex_home, home_id="relay",
                    )
                self.assertEqual(codex_catalog.list_private_home_receipts(self.data_dir), [])

    def test_uninstall_skips_linked_private_container_and_named_home(self) -> None:
        target, _ = codex_catalog.ensure_private_codex_home_with_receipt(
            self.root / "outside", self.codex_home, home_id="relay-1",
        )
        sentinel = target / "notes.txt"
        sentinel.touch()
        for link_container in (True, False):
            with self.subTest(link_container=link_container):
                self.data_dir = self.root / ("linked-parent" if link_container else "linked-home")
                self._assert_ok(self._install())
                container = self.data_dir / "private_homes"
                if not link_container:
                    container.mkdir()
                link = container if link_container else container / target.name
                destination = target.parent if link_container else target
                if os.name == "nt":
                    proc = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(destination)],
                                          capture_output=True, timeout=30)
                    if proc.returncode:
                        self.skipTest(f"Junction creation unavailable: {proc.stderr!r}")
                else:
                    self._make_symlink(link, destination, directory=True)
                self._assert_ok(self._uninstall())
                self.assertTrue(os.path.lexists(link))
                self.assertTrue(sentinel.is_file())
                self.assertTrue(codex_catalog.is_valid_data_receipt(self.data_dir))

    def test_uninstall_removes_sidecar_data_but_not_user_codex_home(self) -> None:
        self._assert_ok(self._install("--ui-layout", "sidecar-capsule"))
        names = ("sidecar-ready.json", "thread-groups.json", ".thread-groups.lock", ".stop-guard.lock", "stop-guard.json")
        for name in names:
            (self.data_dir / name).touch()
        home = codex_catalog.ensure_private_codex_home(self.data_dir, self.codex_home)
        private = home / "sessions"
        private.mkdir()
        (private / "session.jsonl").touch()
        user = self.codex_home / "config.toml"
        user.write_bytes(b"user Codex configuration")
        self._assert_ok(self._uninstall("--keep-data"))
        self.assertTrue(private.is_dir())
        self.assertTrue(all((self.data_dir / name).is_file() for name in names))
        self._assert_ok(self._uninstall())
        self.assertFalse(self.data_dir.exists())
        self.assertEqual(user.read_bytes(), b"user Codex configuration")

    def test_second_uninstall_preserves_unmarked_private_named_directory(self) -> None:
        self._assert_ok(self._install())
        unmarked = self.data_dir / "codex_home"
        unmarked.mkdir()
        private_data = unmarked / "history.jsonl"
        private_data.write_bytes(b"personal history")
        self._assert_ok(self._uninstall("--keep-data"))
        self.env.pop("CODEX_HOME")
        result = self._uninstall()
        self._assert_ok(result)
        self.assertIn("without a valid private ownership receipt", result.stdout)
        self.assertEqual(private_data.read_bytes(), b"personal history")

    def test_uninstall_preserves_explicit_user_codex_home_under_plugin_data(self) -> None:
        personal = self.data_dir / "codex_home"
        self._assert_ok(self._install())
        self._legacy_personal_home(personal)
        user_config = personal / "config.toml"
        user_config.write_bytes(b"user config must remain")
        self._assert_ok(self._uninstall())
        self.assertEqual(user_config.read_bytes(), b"user config must remain")
        self.assertFalse(self.installed.exists())

    def test_keep_data_remembers_personal_use_of_previously_managed_private_home(self) -> None:
        self._assert_ok(self._install())
        private = codex_catalog.ensure_private_codex_home(self.data_dir, self.codex_home)
        personal = private / "nested-personal-home"
        self._legacy_personal_home(personal)
        (personal / "auth.json").write_bytes(b"personal credential")
        self._assert_ok(self._uninstall("--keep-data"))
        self.env.pop("CODEX_HOME")
        result = self._uninstall()
        self._assert_ok(result)
        self.assertIn("previously identified as personal", result.stdout)
        self.assertEqual((personal / "auth.json").read_bytes(), b"personal credential")

    def test_uninstall_cleans_update_artifacts_but_preserves_nonempty_jobs(self) -> None:
        self._assert_ok(self._install())
        for name in ("update-check.json", "update-state.json", "update-lock.guard", "update.lock"):
            (self.data_dir / name).touch()
        jobs = self.data_dir / "update-jobs"
        jobs.mkdir()
        job = jobs / "pending"
        job.touch()
        marker = self.data_dir / installer.DATA_RECEIPT_FILENAME
        self._assert_ok(self._uninstall())
        self.assertEqual(set(self.data_dir.iterdir()), {jobs, marker})
        self.assertTrue(job.is_file())
        job.unlink()
        self._assert_ok(self._uninstall())
        self.assertFalse(self.data_dir.exists())

    def test_uninstall_preserves_nonempty_worktrees(self) -> None:
        self._assert_ok(self._install())
        worktree = self.data_dir / "worktrees" / "pending"
        worktree.mkdir(parents=True)
        uncommitted = worktree / "uncommitted.txt"
        uncommitted.write_text("keep me", encoding="utf-8")
        runs = self.data_dir / "runs"
        runs.mkdir()
        (runs / "state.json").touch()
        managed_file = self.data_dir / "stats-ledger.jsonl"
        managed_file.touch()
        unrelated = self.data_dir / "unrelated.txt"
        unrelated.touch()
        proc = self._uninstall()
        self._assert_ok(proc)
        self.assertIn("git worktree remove", proc.stdout)
        self.assertFalse(self.installed.exists())
        self.assertFalse(runs.exists())
        self.assertFalse(managed_file.exists())
        self.assertEqual(uncommitted.read_text(encoding="utf-8"), "keep me")
        self.assertTrue(unrelated.is_file())
        marker = self.data_dir / installer.DATA_RECEIPT_FILENAME
        self.assertTrue(marker.is_file())
        uncommitted.unlink()
        worktree.rmdir()
        self._assert_ok(self._uninstall())
        self.assertEqual(set(self.data_dir.iterdir()), {unrelated, marker})
        self.assertTrue(codex_catalog.is_valid_data_receipt(self.data_dir))
        self._assert_ok(self._install())
        self.assertTrue(unrelated.is_file())

    def test_uninstall_removes_empty_worktrees_directory(self) -> None:
        self._assert_ok(self._install())
        (self.data_dir / "worktrees").mkdir()
        self._assert_ok(self._uninstall())
        self.assertFalse(self.data_dir.exists())

    @unittest.skipUnless(os.name == "nt", "Windows in-place fallback only")
    def test_windows_in_place_rolls_back_until_profile_and_receipt_commit(self) -> None:
        stale = self.source_plugin / "assets" / "stale.txt"
        stale.write_bytes(b"old stale")
        self._assert_ok(self._install("--ui-layout", "sidecar-capsule"))
        sidecar = self.installed / "sidecars/workbench/sidecar.json"
        old_sidecar = sidecar.read_bytes()
        profile = self.codex_home / "worker.config.toml"
        old_profile = profile.read_bytes()
        template = self.repo / "profiles" / "worker.config.toml"
        new_profile = old_profile + bytes([10]) + b"# updated"
        template.write_bytes(new_profile)
        old_app = (self.installed / "assets" / "app.html").read_bytes()
        (self.source_plugin / "assets" / "app.html").write_bytes(b"new app")
        stale.unlink()
        new_file = self.source_plugin / "assets" / "new.txt"
        new_file.write_bytes(b"new file")
        receipt = self.installed / installer.INSTALL_RECEIPT_FILENAME
        old_receipt = receipt.read_bytes()
        replace = os.replace
        for fail_at in ("profile", "receipt", None):
            with self.subTest(fail_at=fail_at):
                events = []

                def simulate_lock_and_failure(source: Path, target: Path) -> None:
                    if source == self.installed:
                        raise OSError(13, "simulated Windows sharing violation", str(source), 32)
                    if target == profile and not source.name.startswith(".worker.config.toml-backup-"):
                        events.append("profile")
                        self.assertEqual(receipt.read_bytes(), old_receipt)
                        if fail_at == "profile":
                            raise OSError("profile commit failure")
                    if target == receipt:
                        events.append("receipt")
                        self.assertEqual(profile.read_bytes(), new_profile)
                        if fail_at == "receipt":
                            raise OSError("receipt commit failure")
                    replace(source, target)

                with mock.patch.object(installer.os, "replace", side_effect=simulate_lock_and_failure):
                    if fail_at:
                        with self.assertRaisesRegex(OSError, f"{fail_at} commit failure"):
                            installer.install_plugin(self.repo, self.plugins_dir, target_profile=profile)
                    else:
                        installer.install_plugin(self.repo, self.plugins_dir, target_profile=profile)
                self.assertEqual(events, ["profile"] if fail_at == "profile" else ["profile", "receipt"])
                self.assertEqual(list(self.plugins_dir.glob(".agy-codex-*")), [])
                if fail_at:
                    self.assertEqual(receipt.read_bytes(), old_receipt)
                    self.assertEqual(profile.read_bytes(), old_profile)
                    self.assertEqual((self.installed / "assets" / "app.html").read_bytes(), old_app)
                    self.assertEqual((self.installed / "assets" / stale.name).read_bytes(), b"old stale")
                    self.assertEqual(sidecar.read_bytes(), old_sidecar)
                    self.assertFalse((self.installed / "assets" / new_file.name).exists())
                else:
                    self.assertEqual(self._receipt()["profileMeta"]["sha256"], installer.sha256_file(profile))
                    self.assertFalse((self.installed / "assets" / stale.name).exists())
                    self.assertFalse((self.installed / "sidecars").exists())
                    self.assertEqual((self.installed / "assets" / new_file.name).read_bytes(), b"new file")

    @unittest.skipUnless(os.name == "nt", "Windows directory CWD lock behavior only")
    def test_upgrade_in_place_when_windows_dir_rename_locked(self) -> None:
        self._assert_ok(self._install())
        holder = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(15)"],
            cwd=str(self.installed),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.2)
            proc = self._install()
            self._assert_ok(proc)
            self.assertIn("atomically in place", proc.stdout)
            self.assertTrue((self.installed / ".agy-codex-install.json").is_file())
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_uninstall_preserves_unmanaged_pycache_bytecode(self) -> None:
        self._assert_ok(self._install())
        pycache = self.installed / "server" / "__pycache__"
        pycache.mkdir(parents=True, exist_ok=True)
        managed_pyc = pycache / "codex_run.cpython-314.pyc"
        third_party_pyc = pycache / "user_extra_module.cpython-314.pyc"
        managed_pyc.write_bytes(b"managed")
        third_party_pyc.write_bytes(b"keep-third-party")
        self._assert_ok(self._uninstall("--keep-data"))
        self.assertFalse(managed_pyc.exists())
        self.assertTrue(third_party_pyc.is_file())
        self.assertEqual(third_party_pyc.read_bytes(), b"keep-third-party")

    def test_keep_data_uninstall_protects_receipt_data_dir_personal_home_even_when_env_omitted(self) -> None:
        custom_data = self.root / "custom_data"
        personal_inside = custom_data / "codex_home"
        self._assert_ok(self._install("--data-dir", str(custom_data)))
        self._legacy_personal_home(personal_inside)
        (personal_inside / "auth.json").write_text('{"tokens":{"access_token":"keep"}}', encoding="utf-8")
        # Simulate a previously plugin-created private marker inside a directory later used as personal CODEX_HOME
        (personal_inside / ".agy-codex-private-home.json").write_text(
            json.dumps({"plugin": "agy-codex", "schema": 1, "kind": "private-codex-home", "created_at": "2026-11-30T00:00:00Z"}),
            encoding="utf-8",
        )
        # First uninstall uses --keep-data WITHOUT passing --data-dir or AGY_CODEX_DATA_DIR
        other_env = {**self.env, "CODEX_HOME": str(self.codex_home)}
        other_env.pop("AGY_CODEX_DATA_DIR", None)
        proc1 = subprocess.run(
            [sys.executable, str(self.repo / "uninstall.py"), "--plugins-dir", str(self.plugins_dir), "--keep-data"],
            env=other_env, capture_output=True, text=True,
        )
        self._assert_ok(proc1)
        # Second uninstall explicitly targets custom_data WITHOUT receipt and WITHOUT CODEX_HOME pointing inside it
        proc2 = subprocess.run(
            [sys.executable, str(self.repo / "uninstall.py"), "--plugins-dir", str(self.plugins_dir),
             "--data-dir", str(custom_data)],
            env=other_env, capture_output=True, text=True,
        )
        self._assert_ok(proc2)
        self.assertTrue((personal_inside / "auth.json").is_file())

    def test_install_excludes_dev_server_readme_from_runtime_bundle(self) -> None:
        self._assert_ok(self._install())
        self.assertFalse((self.installed / "server" / "README.md").exists())
        receipt = json.loads((self.installed / installer.INSTALL_RECEIPT_FILENAME).read_text(encoding="utf-8"))
        paths = {entry["path"] for entry in receipt.get("files", [])}
        self.assertNotIn("server/README.md", paths)
        self.assertIn("server/mcp_server.py", paths)


if __name__ == "__main__":
    unittest.main()
