"""Offline regression coverage for data ownership, scope ordering and process boundaries."""
from __future__ import annotations

import io
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_scope as scope
import codex_storage as storage
import codex_telemetry as telemetry
import codex_workbench_config
import routing_hook


class TestStorageControl(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="agy-storage-control-"))
        self.root = Path(temp).resolve()
        self.data = self.root / "data"
        self.home = self.root / "codex"
        self.home.mkdir()
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        env.update({k: str(self.root) for k in ("HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP", "PATH")})
        env.update(CODEX_HOME=str(self.home), AGY_CODEX_DATA_DIR=str(self.data), AGY_CODEX_DISABLE_BROKER="1")
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        self.enterContext(mock.patch.dict(scope._HOST_ENV, clear=True))

    def test_concurrent_first_receipt_written_once_with_or_without_lock_files(self):
        locks = (".workbench-config.lock", ".catalog-sync-32ab09.lock")
        for names in ((), locks):
            with self.subTest(locks=names):
                data = self.root / ("locks" if names else "new")
                if names:
                    data.mkdir()
                    for name in names:
                        (data / name).touch()
                start = threading.Barrier(8, timeout=5)

                def claim():
                    start.wait()
                    path = storage.ensure_data_receipt(data)
                    return path, storage.is_valid_data_receipt(data)

                with (mock.patch.object(storage, "atomic_write_text", wraps=storage.atomic_write_text) as write,
                      ThreadPoolExecutor(max_workers=start.parties) as pool):
                    futures = [pool.submit(claim) for _ in range(start.parties)]
                    results = [f.result(timeout=10) for f in futures]
                self.assertEqual(results, [(data / storage.DATA_RECEIPT_FILENAME, True)] * start.parties)
                write.assert_called_once()
                self.assertTrue(all((data / name).is_file() for name in names))

    def test_receipt_rechecks_foreign_entry_after_waiting_for_workbench_lock(self):
        # 主线程持有真实文件锁，等另一线程通过首次检查，再放入不属于插件的文件。
        entering = threading.Event()
        lock = storage._workbench_config_lock

        def observed_lock(data):
            entering.set()
            return lock(data)

        with ThreadPoolExecutor(max_workers=1) as pool, mock.patch.object(storage, "_workbench_config_lock", observed_lock):
            with lock(self.data):
                claim = pool.submit(storage.ensure_data_receipt, self.data)
                self.assertTrue(entering.wait(5))
                foreign = self.data / "personal.txt"
                foreign.write_bytes(b"untouched")
            with self.assertRaises(ValueError):
                claim.result(timeout=5)
        self.assertEqual(foreign.read_bytes(), b"untouched")
        self.assertFalse((self.data / storage.DATA_RECEIPT_FILENAME).exists())

    def _invoke_hook(self, cid, receipt, *args):
        payload = json.dumps({"conversationId": cid, "conversationTitle": "Title " + cid})
        with (mock.patch.object(routing_hook.codex_catalog, "read_install_receipt", return_value=receipt),
              mock.patch.object(sys, "stdin", io.StringIO(payload)), mock.patch.object(sys, "stdout", io.StringIO())):
            self.assertEqual(routing_hook.main(["PreInvocation", *args]), 0)

    def test_hook_uses_explicit_then_install_then_env_and_never_claims_foreign_data(self):
        installed, explicit = self.root / "installed", self.root / "explicit"
        receipt = {"dataDir": str(installed)}
        os.environ["PLUGIN_DATA"] = str(self.data)
        for data in (installed, explicit, self.data):
            storage.ensure_data_receipt(data)
        self._invoke_hook("explicit", receipt, "--data-dir", str(explicit))
        self._invoke_hook("installed", receipt)
        self._invoke_hook("env", {})
        for data, cid in ((explicit, "explicit"), (installed, "installed"), (self.data, "env")):
            self.assertEqual(scope.read_active_scope(data), (cid, "Title " + cid))
            self.assertEqual(scope.read_active_scope_meta(data)["seq"], 1)

        foreign = self.root / "unclaimed"
        foreign.mkdir()
        self._invoke_hook("unclaimed", receipt, "--data-dir", str(foreign))
        self.assertEqual(list(foreign.iterdir()), [])
        self.assertIsNone(scope.record_active_scope(foreign, "unclaimed", "No owner"))
        self.assertEqual(list(foreign.iterdir()), [])
        self.assertEqual(scope.read_active_scope_meta(installed)["seq"], 1)
        self.assertEqual(scope.read_active_scope_meta(self.data)["seq"], 1)

    def test_slow_title_and_sentinel_ids_cannot_overwrite_new_scope(self):
        import mcp_server

        manager = mcp_server.RunManager(self.data, self.home, enable_broker=False)
        self.addCleanup(manager.shutdown)
        self.assertIsNotNone(manager.record_active_scope("first", "First"))
        started, release = threading.Event(), threading.Event()

        def slow_title(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError
            return "Late title"

        marker = self.data / scope.ACTIVE_SCOPE_FILENAME
        with (mock.patch.object(scope, "lookup_conversation_title", slow_title),
              ThreadPoolExecutor(max_workers=2) as pool):
            pending = pool.submit(manager.record_active_scope, "first", resolve_remote_title=True)
            try:
                self.assertTrue(started.wait(5))
                switched = pool.submit(manager.record_active_scope, "next", "Next").result(timeout=3)
                self.assertEqual(switched["seq"], 2)
                expected = marker.read_bytes()
            finally:
                release.set()
            self.assertIsNone(pending.result(timeout=5))
        for cid in ("default", "unscoped", "user-direct", " UNSCOPED "):
            with self.subTest(cid=cid):
                self.assertIsNone(manager.record_active_scope(cid, "Invalid"))
                self.assertIsNone(scope.record_active_scope(self.data, cid, "Invalid"))
                self.assertEqual(marker.read_bytes(), expected)
        self.assertEqual(manager.read_active_scope(), ("next", "Next"))

    def test_production_telemetry_does_not_rebind_implementation_modules(self):
        with mock.patch.object(telemetry, "setattr", wraps=setattr, create=True) as assign:
            self.assertEqual(telemetry.read_local_codex_sessions(self.home, self.data)["sessions"], [])
            self.assertEqual(telemetry.prune_expired_runs(self.data / "runs", self.data)["pruned"], 0)
        assign.assert_not_called()

    def test_concurrent_facade_patch_restores_only_after_last_exit_even_on_error(self):
        module = telemetry._local_sessions
        original = module.find_latest_state_db
        entered, finish = threading.Event(), threading.Event()

        def overlapping_call():
            with telemetry._facade_bindings(module, telemetry._LOCAL_BRIDGED):
                entered.set()
                self.assertTrue(finish.wait(5))
                self.assertIs(module.find_latest_state_db, replacement)
                raise RuntimeError("test exit")

        with (mock.patch.object(telemetry, "find_latest_state_db", return_value=None) as replacement,
              ThreadPoolExecutor(max_workers=1) as pool):
            try:
                with telemetry._facade_bindings(module, telemetry._LOCAL_BRIDGED):
                    self.assertIs(module.find_latest_state_db, replacement)
                    other = pool.submit(overlapping_call)
                    self.assertTrue(entered.wait(3))
                self.assertIs(module.find_latest_state_db, replacement)
            finally:
                finish.set()
            with self.assertRaisesRegex(RuntimeError, "test exit"):
                other.result(timeout=5)
            self.assertIs(module.find_latest_state_db, original)

    def test_script_main_retry_preserves_shared_capacity_reason(self):
        codex_workbench_config.save_workbench_config({"mapping": {"max_concurrent_runs": 1}}, self.data)
        previous = self.data / "runs" / "previous"
        previous.mkdir(parents=True)
        spec = {
            "contract": {"prompt": "retry"}, "cwd": str(self.root), "mode": "read-only", "config_mode": "isolated",
            "search": False, "add_dir": [], "raw": False, "origin": "agent", "role": None, "title": "previous",
            "timeout_sec": 0, "effective": {}, "persist": False,
        }
        (previous / "launch-spec.json").write_text(json.dumps(spec), encoding="utf-8", newline="\n")
        # 新解释器运行脚本入口，stdio EOF 正常退出后用该入口的类验证真实容量检查和重试错误转换。
        probe = dedent("""\
            import json, runpy, sys
            from pathlib import Path
            sys.argv = sys.argv[1:]
            try:
                runpy.run_path(sys.argv[0], run_name="__main__")
            except SystemExit as exc:
                if exc.code != 0:
                    raise
            import run_errors, run_lifecycle
            mcp = sys.modules["mcp_server"]
            assert mcp.__name__ == "__main__" and run_lifecycle._mcp() is mcp
            assert mcp.CapacityExhaustedError is run_errors.CapacityExhaustedError
            manager = mcp.RunManager(Path(sys.argv[-1]), enable_broker=False)
            manager._write_groups({"group": {"turns": ["previous"], "head_run_id": "previous", "request_ids": {}}})
            manager._runs["busy"] = mcp.RunState(
                run_id="busy", cwd=str(Path.cwd()), mode="read-only", config_mode="isolated",
                model=None, provider=None, effort=None, preset=None, prompt="busy",
            )
            result = manager.retry_run("previous", "retry-at-capacity")
            print(json.dumps([result["ok"], result["reason_code"], list(manager._runs)]))
            manager.shutdown()
        """)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", probe, str(SERVER_DIR / "mcp_server.py"), "--data-dir", str(self.data)],
            cwd=self.root, env={**os.environ, "CODEX_BIN": sys.executable}, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", timeout=12,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), [False, "capacity_exhausted", ["busy"]])

    @unittest.skipUnless(os.name == "nt", "Windows socket exclusivity")
    def test_windows_sidecar_rejects_a_second_reusable_bind(self):
        import sidecar_server as sidecar

        storage.ensure_data_receipt(self.data)
        with sidecar.SidecarHTTPServer(0, secrets.token_hex(), self.data) as server, socket.socket() as other:
            try:
                self.assertFalse(server.allow_reuse_address)
                self.assertTrue(server.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE))
                other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    other.bind(server.server_address)
            finally:
                server.manager.shutdown()

    def test_sidecar_consumes_host_credentials_before_constructing_server(self):
        import sidecar_server as sidecar

        ui_key = "ANTIGRAVITY_SIDECAR_UI_TOKEN"
        ui_token = secrets.token_hex()
        host = {"ANTIGRAVITY_CSRF_TOKEN": secrets.token_hex(), "ANTIGRAVITY_LS_ADDRESS": "offline.invalid"}
        os.environ.update({**host, ui_key: ui_token, "ANTIGRAVITY_SIDECAR_WEB_PORT": "12345"})
        server = mock.MagicMock(requested_exit_code=0)
        server.stopped.is_set.return_value = True

        def construct(port, token, data_dir):
            self.assertFalse({ui_key, *host}.intersection(os.environ))
            self.assertTrue(token == ui_token and scope.host_environment() == host)
            return server

        with (mock.patch.object(sidecar, "SidecarHTTPServer", construct), mock.patch.object(sidecar, "Heartbeat")):
            self.assertEqual(sidecar.main(["--data-dir", str(self.data)]), 0)
        server.manager.shutdown.assert_called_once()
