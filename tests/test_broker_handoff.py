"""Runtime broker handoff and UI attachment over local IPC."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from unittest import mock

SERVER = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import runtime_broker as rb


class BrokerHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="agy-handoff-")
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name).resolve()

    @staticmethod
    def _reap_on_failure(child: subprocess.Popen) -> None:
        # 正常路径必须通过 shutdown_if_idle 退出，失败兜底只处理本测试启动的子进程。
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=3)

    def test_idle_subprocess_releases_owner_for_immediate_restart(self) -> None:
        children = []
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            # 保留真实进程句柄，以便等到退出就检查磁盘，不做陈旧文件清理或重试。
            child = popen(*args, **kwargs)
            self.addCleanup(self._reap_on_failure, child)
            children.append(child)
            return child

        with mock.patch.object(rb.subprocess, "Popen", spawn):
            for epoch in (1, 2):
                with rb.start_or_connect_broker(self.data) as client:
                    self.assertEqual(len(children), epoch)
                    self.assertEqual(client.pid, children[-1].pid)
                    self.assertEqual(client.ping()["owner_epoch"], epoch)
                    self.assertTrue((self.data / rb.BROKER_INFO_FILE).is_file())
                    self.assertTrue((self.data / rb.TOKEN_FILE).is_file())
                    self.assertTrue(client.shutdown_if_idle()["shutdown"])
                self.assertEqual(children[-1].wait(timeout=3), 0)
                for name in (rb.BROKER_INFO_FILE, rb.TOKEN_FILE, rb.IPC_SOCKET_FILE):
                    self.assertFalse((self.data / name).exists(), name)

        # 锁文件应保留，锁本身必须已释放。
        self.assertTrue((self.data / rb.LOCK_FILE).is_file())
        with rb.BrokerSingletonLock(self.data) as owner:
            self.assertEqual(owner.owner_epoch, 3)

    def test_concurrent_close_waits_for_owner_release(self) -> None:
        entered, resume = threading.Event(), threading.Event()
        with rb.RuntimeBrokerServer(self.data) as server, ThreadPoolExecutor(max_workers=2) as pool:
            release = server.broker.owner.release

            def delayed_release():
                entered.set()
                resume.wait(timeout=5)
                release()

            with mock.patch.object(server.broker.owner, "release", side_effect=delayed_release) as cleanup:
                first = pool.submit(server.close)
                try:
                    self.assertTrue(entered.wait(timeout=3))
                    second = pool.submit(server.close)
                    with self.assertRaises(FutureTimeout):
                        second.result(timeout=0.1)
                finally:
                    resume.set()
                first.result(timeout=3)
                second.result(timeout=3)
                cleanup.assert_called_once_with()

    def test_attach_ui_uses_short_ipc_timeout(self) -> None:
        with rb.RuntimeBrokerServer(self.data), rb.RuntimeBrokerClient(self.data) as client:
            with mock.patch.object(client, "_call", wraps=client._call) as call:
                self.assertTrue(client.attach_ui()["ui_attached"])
            call.assert_called_once_with("attach_ui", {}, 2.0)


if __name__ == "__main__":
    unittest.main()
