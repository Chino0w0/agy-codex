"""End-to-end per-model admission, including shared storage and the real Broker launch path."""
from __future__ import annotations

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

try:
    from ._mcp_test_base import McpServerTestBase, codex_run, mcp_server
    from .test_runtime_broker import FAKE
except ImportError:
    from _mcp_test_base import McpServerTestBase, codex_run, mcp_server
    from test_runtime_broker import FAKE

import codex_storage
import run_capacity
import runtime_broker

A, B = "demo/model-a", "demo/model-b"


class TestModelAdmission(McpServerTestBase):
    def setUp(self):
        super().setUp()
        self.manager.save_workbench_config({
            "mapping": {"max_concurrent_runs": 5},
            "limits": {"model_concurrency_limits": {A: 1}},
            "custom_models": [{"slug": A}, {"slug": B}],
        })
        self.manager.enable_broker = False
        self.params = {"prompt": "check", "mode": "read-only", "cwd": str(self.workdir)}
        # 显式放行本地 CLI，慢机器上也不会在第二轮准入前意外释放配额。
        peer = self.root / "fake_codex.py"
        source = peer.read_text(encoding="utf-8").replace("sleep_sec = 3.0", """deadline = time.monotonic() + 30
    while not (workspace / 'release').exists() and time.monotonic() < deadline:
        time.sleep(0.02)""")
        peer.write_text(source, encoding="utf-8", newline=chr(10))

    def _start(self, **kwargs):
        return self._runtime_tool("start_codex_task", **{**self.params, **kwargs})

    def _assert_full(self, payload, holder):
        self.assertIs(payload["ok"], False)
        self.assertEqual(payload["reason_code"], "model_capacity_exhausted")
        self.assertEqual((payload["active_for_model"], payload["model_limit"]), (1, 1))
        self.assertEqual(payload["active_run_ids"], [holder])
        for word in (A, "1/1", holder, "等待", "其他模型"):
            self.assertIn(word, payload["error"])

    def _finish(self, rid):
        (self.workdir / "release").touch()
        self.assertEqual(self.manager.wait_runs([rid], timeout=10)["status"], "done")

    def test_default_model_is_visible_in_brief_and_other_models_keep_global_slots(self):
        started = self._start(prompt="SLEEP_LONG")  # 由 config.toml 选出 effective.model。
        rid = started["run_id"]
        self.assertEqual(started["effective"]["model"], A)
        self.assertEqual(run_capacity.disk_active_models(self.data_dir), {rid: A})
        response = self._call_tool_raw(42, "list_codex_models", {})["result"]
        payload, text = response["structuredContent"], response["content"][0]["text"]
        self.assertEqual(payload["model_concurrency_limits"], {A: 1})
        rows = {item["slug"]: item for item in payload["models"]}
        self.assertEqual((rows[A]["max_concurrency"], rows[A]["active_for_model"]), (1, 1))
        self.assertNotIn("max_concurrency", rows[B])
        self.assertIn("model_limits", text)
        self.assertIn("1/1", text)
        before = set(self.manager.runs_dir.iterdir())
        with (mock.patch.object(codex_run, "create_isolated_worktree", wraps=codex_run.create_isolated_worktree) as create,
              mock.patch.object(mcp_server.codex_catalog, "atomic_write_text", wraps=mcp_server.codex_catalog.atomic_write_text) as write):
            self._assert_full(self._start(model=A.upper(), mode="write", worktree="no-slot"), rid)
            self._assert_full(self._runtime_tool("start_user_task", **self.params, model=A), rid)
        create.assert_not_called()
        self.assertFalse(any(c.args[0].name in {"prompt.txt", "launch-spec.json"} for c in write.call_args_list))
        self.assertEqual(set(self.manager.runs_dir.iterdir()), before)
        b = self._start(model=B)
        self.assertEqual(self.manager.wait_runs([b["run_id"]], timeout=10)["status"], "done")
        self._finish(rid)
        next_run = self._start(model=A.upper())
        self._finish(next_run["run_id"])

    def test_reply_followup_retry_leave_original_head_and_request_ids_reusable(self):
        original = self._start()
        rid = original["run_id"]
        self.assertEqual(self.manager.wait_runs([rid], timeout=10)["status"], "done")
        busy = self._start(prompt="SLEEP_LONG")["run_id"]
        before = set(self.manager.runs_dir.iterdir())
        group = self.manager._read_groups()[rid]
        request = dict(run_id=rid, request_id="again", prompt="continue", reply_token=original["reply_token"])
        self._assert_full(self._runtime_tool("reply_codex_task", **request), busy)
        self._assert_full(self._runtime_tool("send_followup", run_id=rid, prompt="next", request_id="human"), busy)
        self._assert_full(self._runtime_tool("retry_run", run_id=rid, request_id="retry"), busy)
        self.assertEqual(self.manager._read_groups()[rid], group)
        self.assertEqual(set(self.manager.runs_dir.iterdir()), before)
        self._finish(busy)
        reply = self._runtime_tool("reply_codex_task", **request)
        self.assertTrue(reply["ok"])
        self._finish(reply["run_id"])

    def test_simultaneous_cold_launch_cannot_bypass_broker_capacity_via_exec(self):
        # 先让私有目录收据停在临时文件已写、尚未替换的窗口，再启动另一个模型。
        replacing, decided, resume = threading.Event(), threading.Event(), threading.Event()
        replace = codex_storage.os.replace
        lock = codex_storage._workbench_config_lock
        marker = codex_storage.get_private_codex_home(self.data_dir) / codex_storage.PRIVATE_HOME_RECEIPT

        def pause(src, dest):
            if dest == marker:
                replacing.set()
                self.assertTrue(resume.wait(10))
            return replace(src, dest)

        def observe_lock(root):
            if replacing.is_set():
                decided.set()
            return lock(root)

        self.manager.broker = broker = mock.Mock()
        broker.active_run_count.return_value = 0
        broker.start_managed_turn.return_value = {"status": "error", "reason_code": "pool_exhausted"}
        with (ThreadPoolExecutor(max_workers=2) as pool,
              mock.patch.object(codex_storage.os, "replace", side_effect=pause),
              mock.patch.object(codex_storage, "_workbench_config_lock", side_effect=observe_lock),
              mock.patch.object(self.manager, "_execute_broker", wraps=self.manager._execute_broker) as execute):
            first = pool.submit(self.manager.start_run, {**self.params, "model": A})
            try:
                self.assertTrue(replacing.wait(8))
                second = pool.submit(self.manager.start_run, {**self.params, "model": B})
                second.add_done_callback(lambda _: decided.set())
                self.assertTrue(decided.wait(8))
            finally:
                resume.set()
            for task in (first, second):
                with self.assertRaisesRegex(mcp_server.CapacityExhaustedError, "pool_exhausted"):
                    task.result(timeout=10)
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(broker.start_managed_turn.call_count, 2)
            self.assertFalse(self.manager._read_groups())
            self.assertFalse(list(self.manager.runs_dir.iterdir()))

    def test_two_managers_both_pass_preflight_but_only_one_can_write_launch_files(self):
        other = mcp_server.RunManager(self.data_dir, self.codex_home, enable_broker=False)
        barrier = threading.Barrier(2)
        writes = []
        original = mcp_server.codex_catalog.atomic_write_text

        def record(path, text):
            if path.name in ("prompt.txt", "launch-spec.json"):
                writes.append((path.parent.name, path.name))
            return original(path, text)

        def attempt(manager, model):
            check = manager._check_launch_capacity

            def sync_preflight(cfg, slug, groups=None):
                result = check(cfg, slug, groups)
                if groups is None:
                    barrier.wait(timeout=10)
                return result

            with mock.patch.object(manager, "_check_launch_capacity", side_effect=sync_preflight):
                try:
                    return manager.start_run({**self.params, "model": model, "prompt": "SLEEP_LONG"})
                except mcp_server.CapacityExhaustedError as exc:
                    return exc

        try:
            with (ThreadPoolExecutor(max_workers=2) as pool,
                  mock.patch.object(mcp_server.codex_catalog, "atomic_write_text", side_effect=record)):
                tasks = [pool.submit(attempt, self.manager, A), pool.submit(attempt, other, A.upper())]
                results = [task.result(timeout=15) for task in tasks]
            winner, = [x for x in results if isinstance(x, mcp_server.RunState)]
            failure, = [x for x in results if isinstance(x, mcp_server.CapacityExhaustedError)]
            self._assert_full(failure.payload(), winner.run_id)
            self.assertEqual(writes, [(winner.run_id, "prompt.txt"), (winner.run_id, "launch-spec.json")])
            self.assertEqual(set(self.manager._read_groups()), {winner.run_id})
            (self.workdir / "release").touch()
            self.assertTrue(winner.done_event.wait(10))
        finally:
            (self.workdir / "release").touch()
            other.shutdown()

    def test_real_broker_race_rolls_back_pending_reply_and_deduplicates_mirror(self):
        broker = runtime_broker.RuntimeBroker(self.data_dir)
        with runtime_broker.RuntimeBrokerServer(self.data_dir, broker=broker):
            self.manager.broker = runtime_broker.RuntimeBrokerClient(self.data_dir)
            actual = broker.start_managed_turn
            lower_on_arrival = threading.Event()

            def local_peer(group_id, **kwargs):
                if lower_on_arrival.is_set():
                    lower_on_arrival.clear()
                    # 模拟其他窗口修改配置发生在管理器登记后、Broker 原子准入前。
                    self.manager.save_workbench_config({"limits": {"model_concurrency_limits": {A: 1}}})
                kwargs["cmd"] = [sys.executable, "-u", "-c", FAKE, str(self.root)]
                return actual(group_id, **kwargs)

            def complete(rid):
                peer = broker._runs[rid].client
                handoff = {"status": "done", "summary": "ok", "verification": [],
                           "changed_files": [], "risks": [], "next_steps": []}
                peer.request("test/complete", {"final": json.dumps(handoff)}, timeout=4)
                self.assertEqual(self.manager.wait_runs([rid], timeout=10)["status"], "done")

            with mock.patch.object(broker, "start_managed_turn", side_effect=local_peer):
                first = self._start()
                rid = first["run_id"]
                self.assertEqual(first["backend"], "broker")
                complete(rid)
                after_release = self._start()
                self.assertIsNone(after_release.get("reason_code"))
                busy = after_release["run_id"]
                # 新任务已立即拿到空槽。原轮镜像稍后补写 session_id，等它落盘后再比较回滚前后的整组。
                worker = self.manager._runs[rid].worker
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                self.manager.save_workbench_config({"limits": {"model_concurrency_limits": {A: 2}}})
                payload = self._runtime_tool("list_codex_models")
                self.assertEqual(payload["active_runs"], 1)
                self.assertEqual(next(m for m in payload["models"] if m["slug"] == A)["active_for_model"], 1)
                before = set(self.manager.runs_dir.iterdir())
                group = self.manager._read_groups()[rid]
                lower_on_arrival.set()
                params = dict(run_id=rid, request_id="same", reply_token=first["reply_token"], prompt="review")
                rejected = self._runtime_tool("reply_codex_task", **params)
                self.assertFalse(lower_on_arrival.is_set())
                self._assert_full(rejected, busy)
                self.assertEqual(self.manager._read_groups()[rid], group)
                self.assertEqual(set(self.manager.runs_dir.iterdir()), before)
                self.assertEqual(set(self.manager._runs), {rid, busy})
                complete(busy)
                reply = self._runtime_tool("reply_codex_task", **params)
                self.assertTrue(reply["ok"])
                complete(reply["run_id"])
