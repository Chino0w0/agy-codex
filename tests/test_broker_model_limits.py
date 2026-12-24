"""Model admission through the real Broker, its OS IPC and a local stdio peer."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__:
    from .test_runtime_broker import FAKE, SERVER, eventually, wire
else:
    from test_runtime_broker import FAKE, SERVER, eventually, wire

import codex_catalog
import codex_run
from run_errors import CapacityExhaustedError
from runtime_broker import GroupControlLedger, RuntimeBroker, RuntimeBrokerClient, RuntimeBrokerServer

A, B = "demo/model-a", "demo/model-b"


class BrokerModelLimitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="agy-b7-broker-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        home, _ = codex_catalog.ensure_private_codex_home_with_receipt(self.data, self.root / "unused-home")
        self.env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH") if k in os.environ}
        self.env.update(CODEX_HOME=str(home), TMP=str(self.root), TEMP=str(self.root))
        self.cmd = [sys.executable, "-I", "-B", "-u", "-c", FAKE, str(self.root)]
        codex_catalog.save_workbench_config({
            "mapping": {"max_concurrent_runs": 5}, "limits": {"model_concurrency_limits": {A: 1}},
        }, self.data)

    def _launch(self, rid, model=A, *, thread_model=None, hold=None):
        return dict(run_id=rid, prompt="isolated", cwd=str(self.cwd), env=self.env,
                    cmd=[*self.cmd, hold] if hold else self.cmd,
                    thread_options={"model": thread_model} if thread_model else {},
                    turn_options={"model": model} if model else {})

    def _finish(self, broker, rid, status="completed"):
        broker._run(rid).client.request("test/complete", {"status": status})
        result = broker.wait_for_events([rid], timeout=5)["runs"][0]
        self.assertEqual(result["status"], "cancelled" if status == "interrupted" else "done")

    def _assert_full(self, result, holder):
        self.assertIs(result.get("ok"), False, result)
        self.assertEqual(result["reason_code"], "model_capacity_exhausted")
        self.assertEqual((result["model"], result["active_for_model"], result["model_limit"]), (A, 1, 1))
        self.assertEqual(result["active_run_ids"], [holder])
        self.assertEqual(result["max_concurrent_runs"], 5)
        for part in (A, "1/1", holder, "等待", "其他模型"):
            self.assertIn(part, result["error"])
        self.assertNotIn("turn_id", result)

    def test_direct_fallback_and_override_preserve_previous_head_until_slot_released(self):
        with RuntimeBroker(self.data) as broker:
            first = self._launch("Holder", A.upper(), thread_model=B, hold="observe")
            run = broker.start_managed_turn("first", **first)
            self.assertEqual(run["observed"]["model"], "reported")
            replay = broker.start_managed_turn("first", **first)
            self.assertEqual(replay["turn_id"], run["turn_id"])
            other = broker.start_managed_turn("follow", **self._launch("previous", B, thread_model=A))
            self.assertEqual(broker.active_models(), {"Holder": A.upper(), "previous": B})
            self._finish(broker, "previous")
            ledger = self.data / "broker-control" / "follow.json"
            before = ledger.read_bytes()
            follow = self._launch("next", None, thread_model=A)
            with self.assertRaises(CapacityExhaustedError) as caught:
                broker.start_managed_turn("follow", thread_id=other["thread_id"], **follow)
            self._assert_full(caught.exception.payload(), "Holder")
            self.assertEqual(ledger.read_bytes(), before)
            self.assertEqual(broker.get_run("next")["reason_code"], "run_not_found")
            self.assertFalse((self.data / "runs" / "next").exists())
            self.assertEqual(len(wire(self.root, "turn/start")), 2)
            self.assertFalse(wire(self.root, "thread/resume"))
            self._finish(broker, "Holder")
            accepted = broker.start_managed_turn("follow", thread_id=other["thread_id"], **follow)
            self.assertEqual(accepted["status"], "running")
            self.assertEqual(broker.active_models(), {"next": A})
            self._finish(broker, "next")
            self.assertFalse(broker.active_models())

    def test_ipc_processes_race_one_slot_and_interrupt_keeps_it_until_completion(self):
        # 两个独立进程通过系统 IPC 竞争；阻塞胜者的 turn/start 回包，确保败者看到 starting。
        code = """
import json, sys
sys.path.insert(0, sys.argv[1])
from runtime_broker import RuntimeBrokerClient
with RuntimeBrokerClient(sys.argv[2]) as client:
    args = json.load(sys.stdin)
    print(json.dumps(client.start_managed_turn(args['run_id'], **args)))
"""
        gate = threading.Barrier(2)

        def compete(rid, model):
            gate.wait(timeout=5)
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(SERVER), str(self.data)],
                input=json.dumps(self._launch(rid, model, hold="turn/start")), env=self.env,
                capture_output=True, encoding="utf-8", timeout=15, check=True,
            )
            return json.loads(proc.stdout)

        with RuntimeBrokerServer(self.data) as server, RuntimeBrokerClient(self.data) as client:
            broker = server.broker
            choices = {"one": A, "two": A.upper()}
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {rid: pool.submit(compete, rid, model) for rid, model in choices.items()}
                eventually(lambda: wire(self.root, "turn/start"))
                ping = client.ping()
                self.assertEqual((ping["starting"], ping["active_runs"], ping["lease_count"]), (1, 1, 1))
                winner, = ping["active_models"]
                loser, = choices.keys() - {winner}
                peer = broker._run(winner).client
                try:
                    self.assertEqual(ping["active_models"], {winner: choices[winner]})
                    rejected = futures[loser].result(timeout=5)
                    self._assert_full(rejected, winner)
                    self.assertNotIn(loser, broker._groups)
                    self.assertNotIn(loser, broker._key_owners.values())
                    self.assertEqual(client.get_run(loser)["reason_code"], "run_not_found")
                    self.assertFalse((self.data / "broker-control" / f"{loser}.json").exists())
                    self.assertFalse((self.data / "runs" / loser).exists())
                    self.assertEqual(len(wire(self.root, "turn/start")), 1)
                finally:
                    peer.request("test/release", {"method": "turn/start"})
                self.assertEqual(futures[winner].result(timeout=5)["status"], "running")
            self.assertEqual(client.interrupt_turn(winner)["status"], "interrupting")
            self.assertEqual(client.start_managed_turn(loser, **self._launch(loser)), rejected)
            self._finish(broker, winner, "interrupted")
            self.assertEqual(client.ping()["active_models"], {})
            self.assertEqual(client.start_managed_turn(loser, **self._launch(loser))["status"], "running")
            self._finish(broker, loser)

    def test_restart_honors_effective_model_but_never_infers_it_from_legacy_observations(self):
        with RuntimeBroker(self.data) as broker:
            run = broker.start_managed_turn("first", **self._launch("holder", hold="observe"))
            self.assertEqual(run["observed"]["model"], "reported")
        GroupControlLedger(self.data, "legacy").save_run({
            "group_id": "legacy", "run_id": "old", "status": "running", "thread_id": "t", "turn_id": "u",
            "observed": {"model": A},
        }, head=True)
        with RuntimeBroker(self.data) as successor:
            self.assertEqual(successor.active_models(), {"holder": A, "old": None})
            with self.assertRaises(CapacityExhaustedError) as caught:
                successor.start_managed_turn("second", **self._launch("next"))
            self._assert_full(caught.exception.payload(), "holder")
            view = successor.reconcile_run("holder", cmd=self.cmd, env=self.env)
            self.assertEqual((view["status"], view["reason_code"]), ("error", "transport_lost"))
            self.assertEqual(successor.start_managed_turn("second", **self._launch("next"))["status"], "running")
            self._finish(successor, "next")

    def test_unlimited_model_keeps_existing_pool_exhaustion_contract(self):
        with RuntimeBroker(self.data, max_clients=1) as broker:
            first = broker.start_managed_turn("first", **self._launch("unknown", None, hold="observe"))
            self.assertEqual(first["observed"]["model"], "reported")
            self.assertEqual(broker.active_models(), {"unknown": None})
            result = broker.start_managed_turn("second", **self._launch("other", B))
            self.assertEqual((result["status"], result["reason_code"]), ("error", "pool_exhausted"))
            self._finish(broker, "unknown")

    def test_disk_exec_and_pending_launch_count_once_and_local_terminal_wins(self):
        groups = {}

        def head(rid, backend, status, confirmed):
            groups[rid] = {"head_run_id": rid, "turns": [rid], "status": status}
            if not confirmed:
                groups[rid]["pending_launch"] = None
            state = {"run_id": rid, "backend": backend, "status": status, "launch_confirmed": confirmed,
                     "owner_pid": os.getpid(), "effective": {"model": A.upper()}, "model": B}
            codex_catalog.atomic_write_text(self.data / "runs" / rid / "state.json", json.dumps(state))
            codex_catalog.atomic_write_text(self.data / "thread-groups.json", json.dumps(groups))

        with RuntimeBrokerServer(self.data) as server, RuntimeBrokerClient(self.data) as client:
            broker = server.broker
            codex_catalog.save_workbench_config({"limits": {"model_concurrency_limits": {A: 2}}}, self.data)
            head("pending", "broker", "starting", False)
            lock_name = ".thread-groups.lock"
            lock_key = os.path.normcase(os.path.abspath(self.data / lock_name))

            def broker_waiting():
                with codex_run._RUN_STATE_LOCKS_GUARD:
                    return codex_run._RUN_STATE_LOCKS[lock_key][1] == 2

            with ThreadPoolExecutor(max_workers=1) as pool:
                with codex_run.run_state_lock(self.data / "thread-groups.json", lock_name=lock_name):
                    attempt = pool.submit(client.start_managed_turn, "first", **self._launch("pending"))
                    eventually(broker_waiting)
                    # 管理器持锁检查 Broker 后才登记 exec；等待期间 ping 仍可完成。
                    self.assertEqual(client.ping()["active_models"], {})
                    head("exec", "exec", "running", True)
                    codex_catalog.save_workbench_config({"limits": {"model_concurrency_limits": {A: 1}}}, self.data)
                self._assert_full(attempt.result(timeout=5), "exec")
            head("exec", "exec", "done", True)
            with self.assertRaises(CapacityExhaustedError) as caught:
                broker.start_managed_turn("second", **self._launch("next"))
            self._assert_full(caught.exception.payload(), "pending")
            self.assertFalse(broker.active_models())
            self.assertEqual(broker.start_managed_turn("first", **self._launch("pending"))["status"], "running")
            with self.assertRaises(CapacityExhaustedError) as caught:
                broker.start_managed_turn("second", **self._launch("next"))
            self._assert_full(caught.exception.payload(), "pending")
            self._finish(broker, "pending")
            # 模拟管理器尚未看到终态的快照；旧占位不能重新占用已释放的配额。
            head("pending", "broker", "starting", False)
            self.assertEqual(broker.start_managed_turn("second", **self._launch("next"))["status"], "running")
            self._finish(broker, "next")
