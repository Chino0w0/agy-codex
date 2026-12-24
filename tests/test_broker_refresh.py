"""Manager-side polling, transport recovery and timing contracts."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from unittest import mock

try:
    from ._mcp_test_base import McpServerTestBase
except ImportError:
    from _mcp_test_base import McpServerTestBase

import codex_run
import mcp_server
import run_execution


class BrokerRefreshTests(McpServerTestBase):
    def test_mirror_writes_only_changes_events_heartbeat_and_completion(self):
        state = self._test_state("mirror", backend="broker", thread_group_id="mirror", home_id="default", raw=True)
        home = mcp_server.codex_catalog.ensure_private_codex_home(self.data_dir, self.codex_home)
        counter = 0
        samples = []
        same = {"status": "running", "transport": "attached", "thread_id": "thread"}
        config_locked = False
        real_lock = mcp_server.codex_catalog._workbench_config_lock

        @contextmanager
        def track_lock(*args, **kwargs):
            nonlocal config_locked
            with real_lock(*args, **kwargs):
                config_locked = True
                try:
                    yield
                finally:
                    config_locked = False

        def rpc(method, *args, **kwargs):
            nonlocal counter
            self.assertFalse(config_locked)
            self.assertFalse(state.lock._is_owned())
            if method == "start_managed_turn":
                self.assertIn("pool_key", kwargs)
                return same
            self.assertEqual(method, "get_run")
            counter += 1
            samples.append((state.updated_at, state.last_activity_at))
            if 23 <= counter < 25:
                return {**same, "telemetry": {"activity_events": [{"kind": "commentary", "text": "a new event"}]}}
            if counter >= 25:
                return {**same, "status": "done", "finished_at": time.time()}
            return same

        with (mock.patch.object(mcp_server.codex_catalog, "_workbench_config_lock", track_lock),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value={}),
              mock.patch.object(self.manager, "_broker_call", side_effect=rpc),
              mock.patch.object(run_execution, "time", wraps=time) as clock,
              mock.patch.object(self.manager._broker_stop, "wait", return_value=False),
              mock.patch.object(self.manager, "_persist_state", wraps=self.manager._persist_state) as persist):
            clock.monotonic.side_effect = lambda: 100 + counter * 0.5
            self.manager._execute_broker(state, str(self.fake_bin), {}, home, None, None, None, {})
        self.assertEqual(state.status, "done")
        self.assertEqual(self.manager._load_persisted_state(state.run_id)["status"], "done")
        self.assertEqual(len(set(samples[:20])), 1)
        self.assertEqual(samples[0][1], samples[20][1])
        self.assertEqual(state.seq, 1)
        # 启动确认、首帧、10 秒心跳、新事件和终态。中间 20 多轮没有重复写入。
        self.assertEqual(persist.call_count, 5)

    def test_offline_timer_ignores_writes_resets_on_live_view(self):
        rid = "timer"
        data = dict(run_id=rid, status="running", backend="broker", started_at=time.time() - 90)
        self._write_lifecycle_state(rid, **{k: v for k, v in data.items() if k != "run_id"})
        lost = {"reason_code": "transport_lost"}
        with (mock.patch.object(run_execution, "time", wraps=time) as clock,
              mock.patch.object(self.manager, "_is_broker_offline", return_value=True)):
            for instant in (0, 14.9, 22, 36.9, 37):
                clock.monotonic.return_value = instant
                data["updated_at"] = time.time()
                view = self.manager._refresh_transport(data, lost)
                if instant < 37:
                    self.assertIsNone(view.get("status"))
                if instant == 14.9:
                    self.manager._refresh_transport(data, {"status": "running", "transport": "attached"})
                    self.assertNotIn(rid, self.manager._first_offline_monotonic)
            self.assertEqual((view["status"], view["reason_code"]), ("error", "broker_offline"))
            self.assertNotIn(rid, self.manager._first_offline_monotonic)

    def test_consecutive_lost_backoff_and_rollout_miss_cache(self):
        data = {"run_id": "lost", "backend": "broker", "status": "running"}
        lost = {"status": "running", "transport": "lost", "thread_id": "thread"}
        with (mock.patch.object(self.manager, "_reconcile_broker_run", return_value=lost) as recover,
              mock.patch.object(run_execution, "_find_private_rollout", return_value=None) as find,
              mock.patch.object(run_execution, "time", wraps=time) as clock):
            for moment, expected in ((0, 1), (4, 1), (5, 2), (14, 2), (15, 3), (34, 3),
                                     (35, 4), (64, 4), (65, 5), (95, 6)):
                clock.monotonic.return_value = moment
                self.manager._refresh_transport(data, lost)
                self.assertEqual(recover.call_count, expected, moment)
            self.manager._refresh_transport(data, {**lost, "transport": "attached"})
            self.manager._refresh_transport(data, lost)
            self.assertEqual(recover.call_count, 7)
            for moment in (100, 101, 102.9, 103):
                clock.monotonic.return_value = moment
                self.manager._probe_private_rollout(self.codex_home, "sid")
            self.assertEqual(find.call_count, 2)

    def test_reconcile_uses_private_config_but_does_not_hold_its_lock_during_ipc(self):
        catalog = mcp_server.codex_catalog
        home = catalog.ensure_private_codex_home(self.data_dir, self.codex_home)
        spec = {"home_id": "default", "backend": "broker", "mode": "read-only", "cwd": str(self.workdir),
                "effective": {"provider": "gw"}, "thread_group_id": "group"}
        real_lock = catalog._workbench_config_lock
        held = False

        @contextmanager
        def track(*args, **kwargs):
            nonlocal held
            with real_lock(*args, **kwargs):
                held = True
                try:
                    yield
                finally:
                    held = False

        def rpc(method, rid, **kwargs):
            self.assertFalse(held)
            self.assertEqual(method, "reconcile_run")
            self.assertEqual(kwargs["pool_key"][-1], "group")
            self.assertTrue((home / "config.toml").is_file())
            return {"status": "running"}

        with (mock.patch.object(catalog, "_workbench_config_lock", track),
              mock.patch.object(self.manager, "_read_launch_spec", return_value=spec),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value={}),
              mock.patch.object(self.manager, "_broker_call", side_effect=rpc)):
            self.assertEqual(self.manager._reconcile_broker_run("next")["status"], "running")

    def test_slow_or_failed_attach_does_not_hold_discovery_guard_or_drop_client(self):
        entered, release = threading.Event(), threading.Event()
        client = mock.Mock()

        def blocked():
            entered.set()
            release.wait(4)
            raise TimeoutError()

        client.attach_ui.side_effect = blocked
        self.manager._ui_attached = True
        with mock.patch.object(mcp_server.runtime_broker, "start_or_connect_broker", return_value=client) as connect:
            worker = threading.Thread(target=self.manager._broker_client, kwargs={"start": True})
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                acquired = self.manager._broker_guard.acquire(timeout=0.2)
                self.assertTrue(acquired)
                if acquired:
                    self.manager._broker_guard.release()
                self.assertIs(self.manager._broker_client(), client)
            finally:
                release.set()
                worker.join(timeout=2)
            connect.assert_called_once_with(self.data_dir, enable_ui=False)
        self.assertIs(self.manager.broker, client)

    def test_mismatch_survives_status_and_workbench_refreshes(self):
        mismatch = {"running_version": "test-old", "expected_version": "test-new"}
        self.manager.broker = mock.Mock(version_mismatch=True, version_mismatch_detail=mismatch)
        for name in ("get_update_status", "get_workbench_config"):
            with self.subTest(name=name):
                self.assertEqual(self._runtime_tool(name)["broker_version_mismatch"], mismatch)

    def test_unattended_mirror_reconciles_once_outside_state_lock(self):
        state = self._test_state("unattended", backend="broker", thread_group_id="unattended", home_id="default")
        home = mcp_server.codex_catalog.ensure_private_codex_home(self.data_dir, self.codex_home)
        lost = {"status": "running", "thread_id": "thread", "transport": "lost"}
        entered, resume = threading.Event(), threading.Event()
        calls = []

        def rpc(method, *args, **kwargs):
            calls.append(method)
            if method == "start_managed_turn":
                return lost
            if method == "reconcile_run":
                self.assertFalse(state.lock._is_owned())
                entered.set()
                resume.wait(timeout=4)
            return {"status": "done", "thread_id": "thread", "finished_at": time.time()}

        with (mock.patch.object(codex_run, "probe_cli_capabilities", return_value={}),
              mock.patch.object(self.manager, "_broker_call", side_effect=rpc)):
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(self.manager._execute_broker, state, str(self.fake_bin), {}, home, None, None, None, {})
                try:
                    self.assertTrue(entered.wait(timeout=3))
                    other = self.manager._refresh_transport(state.to_summary_dict(), lost)
                    self.assertEqual(other["transport"], "lost")
                finally:
                    resume.set()
                task.result(timeout=4)
        self.assertEqual(calls, ["start_managed_turn", "reconcile_run"])
        self.assertEqual(state.status, "done")
        self.assertNotIn(state.run_id, self.manager._reconcile_attempts)
