"""MCP task lifecycle, follow-up, retry, and retention tests."""

from __future__ import annotations

try:
    from ._mcp_test_base import *  # noqa: F401,F403
except ImportError:  # pragma: no cover - supports direct test-file execution
    from _mcp_test_base import *  # noqa: F401,F403

import run_execution
import tempfile


class TestMcpLifecycleRegressions(unittest.TestCase):
    def test_run_state_lock_is_safe_for_concurrent_threads(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state_path = Path(temp.name) / "state.json"
        barrier = threading.Barrier(12)
        overlap = peak = 0
        errors: list[BaseException] = []

        def worker() -> None:
            nonlocal overlap, peak
            try:
                barrier.wait(timeout=5)
                with codex_run.run_state_lock(state_path):
                    overlap += 1
                    peak = max(peak, overlap)
                    time.sleep(0.005)
                    overlap -= 1
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(peak, 1)
        self.assertNotIn(os.path.normcase(str(state_path.with_name(".state.lock"))), codex_run._RUN_STATE_LOCKS)

    def test_lock_deadline_reclaims_local_and_cross_process_waiters(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "state.json"
            key = os.path.normcase(str(path.with_name(".state.lock")))
            with self.assertRaisesRegex(RuntimeError, "body error"):
                with codex_run.run_state_lock(path):
                    with self.assertRaises(TimeoutError):
                        with codex_run.run_state_lock(path, timeout=0.05):
                            self.fail("same-thread reentry")
                    child = """
import sys
from pathlib import Path
import codex_run
try:
    with codex_run.run_state_lock(Path(sys.argv[1]), timeout=0.1):
        raise AssertionError('unexpected cross-process entry')
except TimeoutError:
    assert not codex_run._RUN_STATE_LOCKS
"""
                    subprocess.run([sys.executable, "-B", "-c", child, str(path)], check=True,
                                   cwd=Path(codex_run.__file__).parent, timeout=8)
                    raise RuntimeError("body error")
            self.assertNotIn(key, codex_run._RUN_STATE_LOCKS)
            with codex_run.run_state_lock(path, timeout=0.3):
                pass
            self.assertNotIn(key, codex_run._RUN_STATE_LOCKS)

    def test_read_only_broker_cache_is_verified_before_first_start_and_reset_on_failure(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager.broker = manager.storage_error = None
        manager._broker_guard = threading.RLock()
        manager._broker_version_verified = manager._ui_attached = False
        manager.data_dir = Path("test-data")
        client_cls = mcp_server.runtime_broker.RuntimeBrokerClient
        verified = client_cls.__new__(client_cls)
        verified.get_run = mock.Mock(side_effect=ConnectionError("broken pipe"))
        with (
            mock.patch.object(Path, "is_file", return_value=True),
            mock.patch.object(client_cls, "__init__", return_value=None),
            mock.patch.object(client_cls, "attach_ui") as attach_ui,
            mock.patch.object(mcp_server.runtime_broker, "start_or_connect_broker", return_value=verified) as start,
        ):
            manager.attach_ui()
            unverified = manager._broker_client()
            self.assertIsInstance(unverified, client_cls)
            attach_ui.assert_called_once_with()
            self.assertIs(manager._broker_client(), unverified)
            self.assertFalse(manager._broker_version_verified)
            start.assert_not_called()
            self.assertIs(manager._broker_client(start=True), verified)
            self.assertIs(manager._broker_client(start=True), verified)
            start.assert_called_once_with(manager.data_dir, enable_ui=False)
            self.assertEqual(attach_ui.call_count, 2)
            self.assertEqual(manager._broker_call("get_run", "run1"), {"reason_code": "transport_lost"})
            self.assertIsNone(manager.broker)
            self.assertFalse(manager._broker_version_verified)
            for injected in (mock.Mock(), mcp_server.runtime_broker.RuntimeBroker.__new__(mcp_server.runtime_broker.RuntimeBroker)):
                manager.broker = injected
                self.assertIs(manager._broker_client(start=True), injected)
            self.assertEqual(start.call_count, 1)

    def test_in_memory_terminal_overlay_advances_only_display_cursor(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager._lock = threading.Lock()
        manager._cache_lock = threading.Lock()
        manager._first_offline_monotonic = {}
        manager._reconcile_attempts = {}
        manager.data_dir = Path("data")
        manager.runs_dir = manager.data_dir / "runs"
        state = mcp_server.RunState(run_id="run1", cwd="work", mode="read-only", config_mode="isolated",
                                   model=None, provider=None, effort=None, preset=None, prompt="test", backend="broker")
        started = {"kind": "command", "item_id": "last", "status": "in_progress", "command": "echo last"}
        steer = {"kind": "steer", "item_id": "control-3", "actor": "user", "text": "Keep going",
                 "disposition": "accepted", "ts": state.started_at + 1}
        done = {**started, "status": "completed", "exit_code": 0}
        state.events = [{**started, "seq": 1}, {**steer, "seq": 2}]
        state.seq = 2
        manager._runs = {state.run_id: state}
        manager._evict_if_destroyed_on_disk = mock.Mock(return_value=False)
        manager._load_persisted_state = mock.Mock(return_value=None)
        manager._apply_cancellation = mock.Mock()
        manager._with_recovery = mock.Mock()
        manager._attach_control_summary = mock.Mock()
        manager._broker_call = mock.Mock(return_value={"status": "done", "finished_at": state.started_at + 2,
                                                     "telemetry": {"activity_events": [started, steer, done]}})
        result = manager.get_run_events(state.run_id, since_seq=2)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["latest_seq"], 3)
        self.assertEqual(state.seq, 2)
        self.assertEqual([(e["item_id"], e["status"], e["seq"]) for e in result["events"]], [("last", "completed", 3)])
        manager._broker_call.assert_called_once_with("get_run", "run1")
        self.assertEqual(manager.get_run_events(state.run_id, since_seq=3)["events"], [])

    def test_control_conflict_and_wait_exclude_other_turns(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager.data_dir = Path("data")
        manager.runs_dir = manager.data_dir / "runs"
        manager._read_groups = mock.Mock(return_value={"first": {"turns": ["first", "second"]}})
        manager._read_launch_spec = mock.Mock(return_value={"backend": "broker"})
        manager._load_persisted_state = mock.Mock(return_value={"turn_index": 2})
        events = [{"seq": i, "kind": "steer", "actor": "user", "disposition": "accepted", **fields}
                  for i, fields in enumerate(({}, {"run_id": "first"}, {"run_id": "second"}), 1)]
        manager._broker_call = mock.Mock(side_effect=lambda method, *a, **kw: (
            {"control_events": {"second": events}} if method == "wait_for_events" else
            {"disposition": "rejected", "reason_code": "control_conflict", "control_events": events}
        ))
        conflict = manager.steer_run("second", "t2", "request1", 0, prompt="keep going", actor="user")
        self.assertIn("刷新", conflict["error"])
        page = manager._control_page([{"run_id": "second", "thread_group_id": "first", "backend": "broker",
                                       "turn_index": 2}], {"second": 0})
        self.assertEqual(conflict["control_events"], page["control_events"]["second"])
        self.assertEqual([(event["run_id"], event["seq"]) for event in conflict["control_events"]], [("second", 3)])

    def test_scope_and_status_are_filtered_before_windowing(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        bulk = [{"run_id": f"run-{i}", "parent_session_id": "other", "status": "running", "started_at": i + 5}
                for i in range(510)]
        target = {"run_id": "target", "parent_session_id": "wanted", "status": "done", "started_at": 1}
        unrelated = {**target, "run_id": "newer-target", "status": "running", "started_at": 2}
        manager.list_runs = mock.Mock(return_value=[*bulk, target, unrelated])
        snapshot = mcp_server.McpServer(manager)._scan_runs_snapshot(status="done", scope_sid="wanted", limit=1)
        self.assertEqual(snapshot["runs"], [target])
        sessions = manager.summarize_active_sessions(snapshot["all_unclosed"])
        self.assertEqual({s["session_id"]: s["total_count"] for s in sessions}, {"other": 510, "wanted": 2})
        manager.list_runs.assert_called_once_with(limit=None, include_closed=True)

    def test_reply_metadata_is_available_before_brief(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager.data_dir = Path("data")
        manager.reply_run = mock.Mock(return_value={"ok": True, "run_id": "continued", "parent_session_id": "scope"})
        manager.record_active_scope = mock.Mock()
        manager.active_count = mock.Mock(return_value=4)
        manager.codex_home = None
        with (
            mock.patch.object(mcp_server.codex_catalog, "load_workbench_config", return_value={"mapping": {"max_concurrent_runs": 8}}),
            mock.patch.object(mcp_server.codex_catalog, "check_sidecar_ready", return_value={"ready": False}),
            mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "scope"}),
        ):
            result = mcp_server.McpServer(manager)._call_tool("reply_codex_task", {"run_id": "old", "prompt": "next", "request_id": "req1"})
        payload = result["structuredContent"]
        self.assertEqual((payload["active_runs"], payload["max_concurrent_runs"], payload["sidecar_ready"]), (4, 8, False))
        self.assertIn("show_codex_progress", payload["note"])
        self.assertIn("Sidecar is not ready", payload["note"])
        self.assertIn("slots=4/8", result["content"][0]["text"])
        manager.record_active_scope.assert_called_once_with("scope", None, resolve_remote_title=True)

    def test_scope_resolution_looks_up_a_real_title_even_when_supplied(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        with tempfile.TemporaryDirectory() as root:
            manager.data_dir = Path(root)
            manager.storage_error = None
            mcp_server.codex_catalog.ensure_data_receipt(manager.data_dir)
            with mock.patch.object(mcp_server.codex_scope, "lookup_conversation_title", side_effect=["Remote", None]) as lookup:
                self.assertEqual(manager.record_active_scope("scope", "Supplied", resolve_remote_title=True)["authoritative_title"],
                                 "Remote")
                self.assertIsNone(manager.record_active_scope("scope", "Supplied", resolve_remote_title=True)["authoritative_title"])
                self.assertEqual(manager.read_active_scope(), ("scope", "Supplied"))
        self.assertEqual(lookup.call_count, 2)

    def test_authoritative_cached_title_overrides_active_sessions_and_history_search(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager.data_dir = Path("data")
        manager.list_runs = mock.Mock(return_value=[{"run_id": "run1", "parent_session_id": "scope", "pinned": False,
                                                    "parent_session_title": "Stale display", "started_at": 1}])
        manager.read_active_scope = mock.Mock(return_value=("scope", "Stale active"))
        manager.group_summaries = mock.Mock(return_value=[])
        manager._retention_hours = mock.Mock(return_value=48)
        with mock.patch.object(mcp_server.codex_scope, "read_cached_titles", return_value={"scope": "True Title"}, create=True):
            history = manager.get_history(query="true title")
            meta = mcp_server.McpServer(manager)._active_session_meta(manager.list_runs(), scope_sid="scope")
        self.assertEqual(history["matched_runs"], 1)
        self.assertEqual(history["sessions"][0]["title"], "True Title")
        self.assertEqual(history["sessions"][0]["parent_session_title"], "True Title")
        self.assertEqual(meta["active_sessions"][0]["title"], "True Title")
        self.assertEqual(meta["latest_session_title"], "True Title")
        with mock.patch.object(mcp_server.codex_scope, "read_cached_titles", None, create=True):
            self.assertEqual(manager._cached_scope_titles(manager.data_dir), {})

    def test_project_name_and_active_scope_seq_metadata(self) -> None:
        wt_run = {
            "run_id": "r-wt",
            "parent_session_id": "conv-proj",
            "parent_session_title": "插件测试专员",
            "started_at": 20.0,
            "cwd": r"C:\Users\Administrator\.gemini\antigravity\plugin_data\agy-codex\worktrees\wt-feature",
            "worktree": {"base_repo": r"E:\Projects\02_AI_Apps\agy-codex"},
            "pinned": False,
        }
        git_common_run = {
            "run_id": "r-gc",
            "parent_session_id": "conv-gc",
            "parent_session_title": "仓库审查",
            "started_at": 15.0,
            "cwd": r"C:\Users\Administrator\.gemini\antigravity\plugin_data\agy-codex\worktrees\wt-only",
            "worktree": {"git_common_dir": r"E:\Projects\02_AI_Apps\MemoryChat\.git"},
            "pinned": False,
        }
        empty_run = {
            "run_id": "r-none",
            "parent_session_id": "conv-none",
            "parent_session_title": "日常问答",
            "started_at": 10.0,
            "cwd": "",
            "pinned": False,
        }
        self.assertEqual(mcp_server.RunManager._run_project_name(wt_run), "agy-codex")
        self.assertEqual(mcp_server.RunManager._run_project_name(git_common_run), "MemoryChat")
        self.assertIsNone(mcp_server.RunManager._run_project_name(empty_run))
        self.assertIsNone(mcp_server.RunManager._run_project_name({
            "cwd": r"C:\Users\Administrator\.gemini\antigravity\plugin_data\agy-codex\worktrees\wt-orphan",
        }))
        sessions = mcp_server.RunManager.summarize_active_sessions(
            [wt_run, git_common_run, empty_run],
            extra_sessions=(("conv-fresh", "空白主会话", "alpha-app"),),
        )
        by_id = {s["session_id"]: s for s in sessions}
        self.assertEqual(by_id["conv-proj"]["project_name"], "agy-codex")
        self.assertEqual(by_id["conv-gc"]["project_name"], "MemoryChat")
        self.assertIsNone(by_id["conv-none"]["project_name"])
        self.assertEqual(by_id["conv-fresh"]["project_name"], "alpha-app")

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            mcp_server.codex_catalog.ensure_data_receipt(data)
            mcp_server.codex_scope.record_active_scope(data, "conv-fresh", "空白主会话", fallback_workspace="alpha-app")
            manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
            manager.data_dir = data
            manager.storage_error = None
            meta = mcp_server.McpServer(manager)._active_session_meta([wt_run, empty_run])
            self.assertEqual(meta["latest_session_id"], "conv-fresh")
            self.assertEqual(meta["latest_session_title"], "空白主会话")
            self.assertEqual(meta["latest_session_project"], "alpha-app")
            self.assertEqual(meta["latest_session_seq"], 1)

    def test_terminal_broker_merge_preserves_persisted_live_diff_preview(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager._runs = {}
        diff_text = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
        merged = manager._broker_merge({
            "run_id": "done-non-wt",
            "backend": "broker",
            "status": "done",
            "finished_at": 100.0,
            "live_diff_preview": diff_text,
        })
        self.assertEqual(merged["live_diff_preview"], diff_text)


    def test_p0_capacity_error_is_structured_without_run_registration(self) -> None:
        exc = mcp_server.CapacityExhaustedError(5, 5)
        self.assertEqual((exc.reason_code, exc.active_runs, exc.max_concurrent_runs), ("capacity_exhausted", 5, 5))
        self.assertIn("max_concurrent_runs", str(exc))
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager._runs = {}
        manager._lock = threading.Lock()
        state = mcp_server.RunState(
            run_id="capacity-test", cwd=".", mode="read-only", config_mode="isolated",
            model=None, provider=None, effort=None, preset=None, prompt="test",
        )
        manager._runs[state.run_id] = state
        self.assertEqual(manager.active_count(), 1)
        self.assertNotIn("capacity-test-2", manager._runs)

    def test_p1_status_projection_keeps_safe_metadata_for_same_owner(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager.owner_instance_id = "owner"
        manager._read_groups = mock.Mock(return_value={"g": {
            "trusted_owner_session_id": None, "origin": "agent", "head_run_id": "r1", "turns": ["r1"],
        }})
        summary = {
            "run_id": "r1", "thread_group_id": "g", "owner_instance_id": "owner",
            "title": "safe title", "model": "demo/model", "effort": "medium",
            "usage": {"input_tokens": 2}, "elapsed_sec": 1.5, "command_count": 3,
            "prompt": "secret prompt", "control_events": [{"text": "secret"}],
            "latest_event": {"kind": "command", "text": "safe"}, "status": "done",
        }
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            self.assertFalse(manager._reply_authorized(manager._read_groups()["g"]))
            result = manager.redact_model_recovery([summary], reply_token=None)[0]
        for key in ("title", "model", "effort", "usage", "elapsed_sec", "command_count"):
            self.assertIn(key, result)
        for key in ("prompt", "control_events"):
            self.assertNotIn(key, result)

    def test_p1_usage_backfill_separates_cumulative_and_last_turn(self) -> None:
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        manager.data_dir = Path("data")
        manager._cache_lock = threading.Lock()
        manager._rollout_usage_cache = {}
        rollout = Path("data") / "codex_home" / "sessions" / "rollout-test.jsonl"
        manager._rollout_usage_cache = {}
        for resume, expected_input in ((None, 900), ("prior", 100)):
            state = mcp_server.RunState(
                run_id=f"usage-{resume or 'first'}", cwd=".", mode="read-only", config_mode="isolated",
                model=None, provider=None, effort=None, preset=None, prompt="test", persist=True,
                codex_home_mode="private", runtime_codex_home=Path("data") / "codex_home",
                session_id="00000000-0000-0000-0000-000000000001", resume_session_id=resume,
            )
            with (
                mock.patch.object(run_execution, "_find_private_rollout", return_value=rollout),
                mock.patch.object(run_execution.codex_telemetry, "parse_rollout_tail", return_value=({
                    "last_token_usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
                    "total_token_usage": {"input_tokens": 900, "output_tokens": 90, "total_tokens": 990},
                }, None)),
            ):
                self.assertTrue(manager._backfill_usage_from_private_rollout(state, force=True))
            self.assertEqual(state.usage["input_tokens"], expected_input)
            self.assertEqual(state.usage_source, "private_rollout")
            self.assertEqual(state.tokens_used, expected_input + (10 if resume else 90))
            self.assertEqual(state.last_turn_usage["input_tokens"], 100)

    def test_p2_worker_decoding_and_event_persistence_warning_are_bounded(self) -> None:
        with mock.patch.object(run_execution.locale, "getpreferredencoding", return_value="cp936"):
            self.assertEqual(run_execution._decode_worker_line("中文".encode("cp936"), is_stderr=True), "中文")
        self.assertEqual(run_execution._decode_worker_line("中文".encode("utf-8"), is_stderr=False), "中文")
        manager = mcp_server.RunManager.__new__(mcp_server.RunManager)
        with tempfile.TemporaryDirectory() as tmp:
            manager._events_path = mock.Mock(return_value=Path(tmp) / "missing" / "events.jsonl")
            state = mcp_server.RunState(
                run_id="events-warning", cwd=".", mode="read-only", config_mode="isolated",
                model=None, provider=None, effort=None, preset=None, prompt="test",
            )
            with mock.patch.object(Path, "open", side_effect=OSError("read-only")):
                manager._append_event(state, {"kind": "log", "text": "one"})
                manager._append_event(state, {"kind": "log", "text": "two"})
            self.assertTrue(state.events_persistence_degraded)
            self.assertEqual([w for w in state.warnings if w.startswith("events_persistence_degraded:")], [
                "events_persistence_degraded: failed to persist run events to events.jsonl",
            ])



class TestMcpLifecycle(McpServerTestBase):
    def test_diff_preview_uses_full_metadata_and_redacts_paths_before_display(self):
        rid = "diff-metadata"
        run = self.manager.runs_dir / rid
        (run / "artifacts").mkdir(parents=True)
        patch = b"diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n"
        (run / "artifacts" / "diff.patch").write_bytes(patch)
        secret = "synthetic-runtime-value-999"
        handoff = {"source": "observed_git", "file_count": 257, "added_lines": 521, "deleted_lines": 33,
                   "observed_files": [f"{secret}.txt", *[f"file-{i}" for i in range(199)]], "truncated": True}
        (run / "state.json").write_text(json.dumps({"reverse_handoff": handoff}), encoding="utf-8", newline="\n")
        with mock.patch.dict(os.environ, {"TEST_API_KEY": secret}):
            preview = self.manager.get_run_diff_preview(rid, max_bytes=8)
        self.assertEqual(preview["stat_counts"], {"files": 257, "additions": 521, "deletions": 33})
        self.assertEqual(preview["observed_files"][0], "[redacted].txt")
        self.assertEqual(len(preview["observed_files"]), 128)
        self.assertNotIn(secret, json.dumps(preview))
        self.assertTrue(preview["truncated"])
        self.assertEqual(preview["diff"].encode(), patch[:8])

    def test_diff_preview_fallback_counts_quoted_and_deleted_files_before_slice(self):
        rid = "diff-fallback"
        run = self.manager.runs_dir / rid
        (run / "artifacts").mkdir(parents=True)
        (run / "state.json").write_bytes(b'{"reverse_handoff":{"file_count":true}}')
        patch = (
            'diff --git a/space name b/space name\n--- a/space name\t\n+++ b/space name\t\n'
            '@@ -1 +1 @@\n--- removed\n+++ added\n'
            'diff --git "a/\\344\\270\\255 \\"quote\\"" "b/\\344\\270\\255 \\"quote\\""\n'
            '--- /dev/null\n+++ "b/\\344\\270\\255 \\"quote\\""\n@@ -0,0 +1 @@\n+' + 'x' * 4096 + '\n'
            'diff --git a/old file b/old file\n--- a/old file\t\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n'
            'diff --git "a/\\346\\226\\207" "b/\\346\\226\\207"\n'
            '--- "a/\\346\\226\\207"\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n'
        )
        (run / "artifacts" / "diff.patch").write_text(patch, encoding="utf-8", newline="\n")
        preview = self.manager.get_run_diff_preview(rid, max_bytes=16)
        self.assertEqual(preview["diff"], patch[:16])
        self.assertEqual(preview["stat_counts"], {"files": 4, "additions": 2, "deletions": 3})
        self.assertEqual(preview["observed_files"], ["space name", '中 "quote"', "old file", "文"])

    def test_p0_pre_start_rejection_marks_launch_failed_and_preserves_diagnostic(self):
        from concurrent.futures import ThreadPoolExecutor
        broker = self.manager.broker = mock.Mock(active_run_count=mock.Mock(return_value=0))
        broker.start_managed_turn.return_value = {
            "status": "error", "reason_code": "pool_exhausted", "error": "pool is full",
            "diagnostic_output": "pool diagnostic", "thread_id": None, "turn_id": None,
        }
        params = {"cwd": str(self.workdir), "mode": "read-only", "prompt": "inspect"}
        with (mock.patch.object(self.manager, "_execute_broker", wraps=self.manager._execute_broker) as execute,
              ThreadPoolExecutor(max_workers=3) as pool):
            futures = [pool.submit(self.manager.start_run, params) for _ in range(3)]
            for future in futures:
                with self.assertRaisesRegex(mcp_server.CapacityExhaustedError, "pool_exhausted"):
                    future.result(timeout=8)
        self.assertEqual(broker.start_managed_turn.call_count, 3)
        self.assertFalse(self.manager._read_groups())
        self.assertEqual(self.manager.active_count(), 0)
        self.assertEqual(execute.call_count, 3)
        self.assertFalse(self.manager._runs)
        for call in execute.call_args_list:
            state = call.args[0]
            state.worker.join(timeout=2)
            self.assertFalse(state.worker.is_alive())
            self.assertTrue(state.launch_failed and state.launch_rolled_back and state.done_event.is_set())
            self.assertFalse(state.launch_confirmed)
            self.assertEqual(state.reason_code, "pool_exhausted")
            self.assertEqual(state.diagnostic_output, "pool diagnostic")
            self.assertFalse((self.manager.runs_dir / state.run_id).exists())

    def test_cancel_flag_persist_notifies_after_unlock(self):
        state = self._test_state()
        self.manager._persist_state(state, force=True)
        state.process = mock.Mock(poll=mock.Mock(return_value=None))
        self.manager._write_cancel_flag(state.run_id, "stop", time.time())
        def terminate(proc):
            self.assertFalse(state.lock._is_owned())
            with codex_run.run_state_lock(self.manager._groups_path, lock_name=".run-lifecycle.lock", timeout=0.1):
                pass
        with mock.patch.object(codex_run, "terminate_process_tree", side_effect=terminate) as stop:
            self.manager._persist_state(state, force=True)
        stop.assert_called_once_with(state.process)
        self.assertTrue(state.done_event.is_set())
        self.assertEqual(state.status, "cancelled")

    def test_pending_launch_releases_groups_and_times_out(self):
        from concurrent.futures import ThreadPoolExecutor
        entered, release = threading.Event(), threading.Event()
        broker = self.manager.broker = mock.Mock(active_run_count=mock.Mock(return_value=0))
        broker.get_run.return_value = {"reason_code": "run_not_found"}
        def launch(*args, **kwargs):
            entered.set()
            release.wait(8)
            return {"status": "error", "reason_code": "pool_exhausted"}
        broker.start_managed_turn.side_effect = launch
        with mock.patch.object(mcp_server, "_LAUNCH_WAIT_SECONDS", 1.5), ThreadPoolExecutor(max_workers=2) as pool:
            try:
                start = pool.submit(self.manager.start_run, {"cwd": str(self.workdir), "mode": "read-only", "prompt": "slow"})
                self.assertTrue(entered.wait(6))
                rid, = self.manager._read_groups()
                self.assertEqual(pool.submit(self.manager.list_runs).result(timeout=1)[0]["run_id"], rid)
                reply = pool.submit(self.manager.reply_run, rid, "next", "r1", model_visible=False).result(timeout=1)
                self.assertEqual(reply["reason_code"], "running")
                self.assertFalse(start.done())
                with self.assertRaisesRegex(RuntimeError, "Timed out"):
                    start.result(timeout=4)
                self.assertNotIn(rid, self.manager._read_groups())
                self.assertEqual(self.manager._load_persisted_state(rid)["reason_code"], "launch_timeout")
            finally:
                release.set()
                for state in tuple(self.manager._runs.values()):
                    state.worker.join(timeout=2)

    def test_offline_group_operations_never_reenter_file_lock(self):
        self.manager.enable_broker = False
        original = codex_run.run_state_lock
        def guarded(path, **kwargs):
            return original(path, **{**kwargs, "timeout": 0.15})
        with mock.patch.object(codex_run, "run_state_lock", side_effect=guarded), self.assertNoLogs("mcp_server", level="WARNING"):
            for op in ("reopen", "pin", "close", "destroy"):
                rid = f"offline-{op}"
                turns = [rid, rid + "-last"]
                for turn in turns:
                    self._write_lifecycle_state(turn, status="running", backend="broker", started_at=time.time()-600,
                                                thread_group_id=rid, mode="read-only", cwd=str(self.workdir))
                    # 这里验证宽限期结束后的组锁重入，不通过旧的墙钟时间跳过宽限期。
                    self.manager._first_offline_monotonic[turn] = time.monotonic() - 16
                with self.manager._locked_groups() as groups:
                    groups[rid] = {"head_run_id": turns[-1], "turns": turns, "closed": op == "reopen", "status": "running"}
                    self.manager._write_groups(groups)
                if op == "reopen":
                    self.manager.reopen_run(rid)
                elif op == "pin":
                    self.manager.pin_run(rid)
                elif op == "close":
                    self.manager.close_runs([rid], closed_by="user")
                else:
                    self.manager.destroy_run(rid)
                    self.assertNotIn(rid, self.manager._read_groups())
                    continue
                self.assertEqual(self.manager._read_groups()[rid]["status"], "error")

    def test_oauth_reconcile_never_writes_relay_and_reuses_pool_policy(self):
        home_id = run_execution.codex_oauth.OAUTH_PRIVATE_HOME_ID
        home, _ = mcp_server.codex_catalog.ensure_private_codex_home_with_receipt(
            self.data_dir, self.codex_home, home_id=home_id)
        (home / "auth.json").write_text("{}", encoding="utf-8", newline=chr(10))
        spec = {"home_id": home_id, "backend": "broker", "mode": "read-only", "cwd": str(self.workdir),
                "thread_group_id": "thread-1", "effective": {"provider": "openai"}}
        relay = {"base_url": "https://relay.invalid"}
        layer = {"model_providers": {"openai": relay}, "provider_config": relay, **relay}
        resolved = {"effective": spec["effective"], "base_cfg": layer, "worker_cfg": layer, **layer,
                    "preset_instructions": "Read the project notes first."}
        with (
            mock.patch.object(self.manager, "_read_launch_spec", return_value=spec),
            mock.patch.object(mcp_server.codex_catalog, "resolve_effective_run_config", return_value=resolved),
            mock.patch.object(run_execution.codex_oauth, "get_private_oauth_status", return_value={"ready": True}),
            mock.patch.object(codex_run, "probe_cli_capabilities", return_value={"version": "v-test"}),
            mock.patch.object(self.manager, "_broker_call", return_value={"status": "running"}) as rpc,
        ):
            self.manager._reconcile_broker_run("run-next")
        self.assertEqual(rpc.call_args.kwargs["pool_key"][-1], "thread-1")
        generated = (home / "config.toml").read_text(encoding="utf-8")
        self.assertNotIn("relay.invalid", generated)
        self.assertNotIn("model_providers", generated)
        self.assertIn("Read the project notes first.", generated)
        self.assertIn("model_providers", layer)

    def test_custom_provider_environment_is_redacted(self):
        value = os.urandom(16).hex()
        (self.codex_home / "config.toml").write_text(
            '[model_providers.local]' + chr(10) + 'env_key = "OPAQUE_SETTING"', encoding="utf-8", newline=chr(10))
        with mock.patch.dict(os.environ, {"OPAQUE_SETTING": value}):
            values = mcp_server._collect_runtime_secret_values(self.codex_home)
            self.assertTrue(value in values)
            self.assertEqual(mcp_server._redact_credentials_text(value, extra_secrets=values), "[redacted]")

    def test_wait_runs_recomputes_local_fallback_after_broker_wait(self):
        rid = "wait-budget"
        self._write_lifecycle_state(rid, backend="broker", status="running")
        broker = self.manager.broker = mock.Mock()
        broker.get_run.return_value = {"status": "running"}
        for spent, closing, expected in ((119.875, False, [0.125]), (118, True, [0.5]), (120, True, [])):
            with self.subTest(spent=spent, closing=closing):
                clock = 500.0
                waits = []
                budgets = []

                def long_poll(ids, *, timeout, **kwargs):
                    nonlocal clock
                    self.assertEqual(ids, [rid])
                    self.assertLess(len(budgets), 2)
                    budgets.append(timeout)
                    clock += min(timeout, spent)
                    if not closing:
                        raise ConnectionError("disconnected")
                    return {"wake_reason": "broker_closing"}

                def local_wait(*, timeout):
                    nonlocal clock
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, min(0.5, 620 - clock))
                    waits.append(timeout)
                    clock += timeout

                broker.wait_for_events.side_effect = long_poll
                with (mock.patch("run_lifecycle.time", wraps=time) as timer,
                      mock.patch.object(self.manager._any_done_cond, "wait", side_effect=local_wait)):
                    timer.monotonic.side_effect = lambda: clock
                    result = self.manager.wait_runs([rid], timeout=120)
                self.assertTrue(result["wait_timed_out"])
                self.assertEqual(budgets[0], 120)
                self.assertEqual(waits, expected)
                self.assertEqual(clock, 620)

    def test_legacy_broker_without_exec_pid_observes_monotonic_grace(self):
        rid = "legacy-broker"
        start = time.time() - 600
        fields = dict(status="running", backend="broker", started_at=start, timeout_sec=1200)
        self._write_lifecycle_state(rid, **fields, updated_at=start)
        with (mock.patch("run_execution.time", wraps=time) as timer,
              mock.patch.object(self.manager, "_persisted_process_identity", side_effect=AssertionError("CLI probe"))):
            timer.monotonic.return_value = 100
            first = self.manager._get_summary(rid)
            self.assertEqual(first["status"], "running")
            self.assertGreaterEqual(first["elapsed_sec"], 600)
            self.assertAlmostEqual(first["remaining_timeout_sec"], 600, delta=5)
            self.assertEqual(self.manager._first_offline_monotonic[rid], 100)
            self._write_lifecycle_state(rid, **fields, updated_at=time.time())
            timer.monotonic.return_value = 114.99
            self.assertEqual(self.manager._get_summary(rid)["status"], "running")
            timer.monotonic.return_value = 115
            terminal = self.manager._get_summary(rid)
            self.assertEqual((terminal["status"], terminal["reason_code"]), ("error", "broker_offline"))
            self.assertNotIn(rid, self.manager._first_offline_monotonic)

    def test_attention_and_sessions_ignore_heartbeat_and_input_order(self):
        def row(sid, started, activity, **kw):
            return dict(run_id=sid, parent_session_id=sid, started_at=started, last_activity_at=activity,
                        updated_at=5000 + started, status="running", **kw)

        rows = [row("z", 4, 10), row("a", 4, 10), row("b", 2, 10), row("newest", 5, 11),
                row("question", 1, 3, pending_question={"question": "continue?"}),
                row("stall", 1, 4, health="stalled"), row("legacy", 1, None)]
        sessions = self.manager.summarize_active_sessions(rows)
        attention = self.manager.summarize_attention_runs(rows)
        self.assertEqual([x["session_id"] for x in sessions], ["stall", "question", "newest", "z", "a", "b", "legacy"])
        self.assertEqual([x["latest_ts"] for x in sessions], [4, 3, 11, 10, 10, 10, 1])
        self.assertEqual([(x["kind"], x["last_activity_at"], x["updated_at"]) for x in attention],
                         [("question_pending", 3, 3), ("stalled", 4, 4)])
        rows.reverse()
        for i, run in enumerate(rows):
            run["updated_at"] = 9000 + i
        self.assertEqual(self.manager.summarize_active_sessions(rows), sessions)
        self.assertEqual(self.manager.summarize_attention_runs(rows), attention)

    def test_list_window_skips_closed_and_old_terminal_but_keeps_old_active(self):
        now = time.time()
        self.manager._last_prune_ts = now
        groups = {}

        def add(second, suffix, *, closed=False, running=False, fraction=0.0, sid="wanted"):
            rid = f"20261223-1000{second:02d}-{suffix}"
            status = "running" if running else "done"
            self._write_lifecycle_state(rid, started_at=now - 60 + second + fraction, thread_group_id=rid,
                                        parent_session_id=sid, status=status, backend="broker" if running else "exec")
            groups[rid] = dict(head_run_id=rid, turns=[rid], closed=closed, status=status, parent_session_id=sid)
            return rid

        closed = add(50, "closed", closed=True)
        other = add(49, "other", sid="other")
        older = add(48, "z", fraction=0.1)
        newest = add(48, "a", fraction=0.9)
        for second in range(5, 45):
            add(second, "old")
        active = add(1, "active", running=True)
        self.manager._write_groups(groups)
        broker = self.manager.broker = mock.Mock()
        broker.get_run.return_value = {"status": "running", "recovery": {"can_steer_live": True, "next_action": "steer"}}
        with mock.patch.object(self.manager, "_load_persisted_state", wraps=self.manager._load_persisted_state) as load:
            rows = self.manager.list_runs(limit=2, parent_session_id="wanted")
        self.assertEqual([r["run_id"] for r in rows], [active, newest])
        self.assertTrue(rows[0]["can_steer_live"])
        self.assertEqual(rows[0]["next_action"], "steer")
        self.assertEqual([c.args[0] for c in load.call_args_list], [other, older, newest, active])
        broker.get_run.assert_called_once_with(active)
        self.assertNotIn(closed, self.manager._summary_cache)

    def test_list_runs_reuses_broker_snapshot_for_memory_disk_and_off_window_head(self):
        self.manager._last_prune_ts = time.time()
        state = self._test_state("local-head", backend="broker", thread_group_id="local-head")
        self.manager._runs[state.run_id] = state
        self.manager._persist_state(state, force=True)
        self._write_lifecycle_state("first", thread_group_id="first", status="done", finished_at=time.time())
        self._write_lifecycle_state("disk-head", thread_group_id="first", backend="broker", status="running")
        self.manager._write_groups({
            "local-head": {"turns": ["local-head"], "head_run_id": "local-head", "status": "running"},
            "first": {"turns": ["first", "disk-head"], "head_run_id": "disk-head", "status": "running"},
        })
        broker = self.manager.broker = mock.Mock(spec=["get_run"])
        broker.get_run.return_value = {"status": "running", "turn_id": "active", "transport": "connected"}
        for status in ("all", "done"):
            with self.subTest(status=status):
                broker.reset_mock()
                result = self._runtime_tool("list_runs", status=status)
                self.assertEqual(result["global_active_runs"], 2)
                self.assertCountEqual(broker.get_run.call_args_list, [mock.call("local-head"), mock.call("disk-head")])
                if status == "done":
                    self.assertEqual([r["run_id"] for r in result["runs"]], ["first"])
                    self.assertEqual(result["groups"][0]["head_run_id"], "disk-head")
                    self.assertEqual(result["groups"][0]["status"], "running")

    def test_list_snapshot_reuses_closed_cache_but_rechecks_changes(self):
        self.manager._last_prune_ts = time.time()
        rid = "historical"
        self._write_lifecycle_state(rid, status="done", closed=True)
        result = self._runtime_tool("list_runs")
        self.assertEqual((result["closed_24h_count"], result["total_unclosed_runs"]), (1, 0))
        with mock.patch.object(self.manager, "_load_persisted_state", wraps=self.manager._load_persisted_state) as load:
            warm = self._runtime_tool("list_runs")
            self.assertEqual(warm["closed_24h_count"], 1)
            load.assert_not_called()
            self._write_lifecycle_state(rid, status="done", closed=False, title="reopened")
            reopened = self._runtime_tool("list_runs")
            load.assert_called_once_with(rid)
        self.assertEqual(reopened["closed_24h_count"], 0)
        self.assertEqual([r["title"] for r in reopened["runs"]], ["reopened"])

    def test_list_runs_tool_uses_one_disk_scan(self) -> None:
        with mock.patch.object(self.manager, "list_runs", wraps=self.manager.list_runs) as listed:
            payload = self._call_tool_raw(1, "list_runs", {})["result"]["structuredContent"]
        self.assertIn("runs", payload)
        self.assertEqual(listed.call_count, 1)

    def test_run_path_validation_does_not_resolve_hot_path(self) -> None:
        with mock.patch.object(Path, "resolve", side_effect=AssertionError("hot path resolve")):
            self.assertEqual(self.manager._validate_run_id("safe-run"), "safe-run")
            self.assertEqual(self.manager._run_file("safe-run", "state.json"), self.manager.runs_dir / "safe-run" / "state.json")
        for value in ("../escape", "a/b", "a\\b", ".."):
            with self.assertRaises(ValueError):
                self.manager._validate_run_id(value)

    def test_terminal_broker_merge_skips_get_run(self) -> None:
        data = {
            "run_id": "terminal-broker", "backend": "broker", "status": "done",
            "finished_at": 123.0, "ephemeral_broker": False, "last_turn_usage": None,
            "codex_home_mode": "shared", "context_window": None,
        }
        with mock.patch.object(self.manager, "_broker_call", side_effect=AssertionError("unexpected IPC")):
            merged = self.manager._broker_merge(data)
        self.assertEqual(merged["status"], "done")
        self.assertFalse(merged["can_steer_live"])
        self.assertIsNone(merged["active_turn_id"])

    def test_execute_broker_counts_commands_only_after_completion(self) -> None:
        state = mcp_server.RunState(
            run_id="broker-command-lifecycle", cwd=str(self.workdir), mode="read-only", config_mode="isolated",
            model=None, provider=None, effort=None, preset=None, prompt="Check command status",
            backend="broker", raw=True,
        )
        started = {"kind": "command", "item_id": "c1", "command": "echo hello", "status": "inProgress"}
        completed = {**started, "status": "completed", "exit_code": 0, "output": "hello"}
        running_view = {"status": "running", "completed_commands": 0,
                        "telemetry": {"activity_events": [started]}}
        stamp = state.started_at + 1.25
        control = {"kind": "steer", "item_id": "control-5", "actor": "agent", "disposition": "accepted",
                   "ts": stamp, "text": "Use reply_token=do-not-display /home/private/item",
                   "attachments": {"images": 1, "context_files": [r"C:\private\notes.md", "artifact:report"], "reply_token": "no"}}
        answer = {**control, "kind": "question_answer", "item_id": "control-6", "text": "Yes", "actor": "user"}
        answer.pop("attachments")
        answer.pop("disposition")
        rejected = {**control, "disposition": "rejected", "item_id": "control-7"}
        finished_view = {"status": "done", "finished_at": time.time(), "completed_commands": 1,
                         "telemetry": {"activity_events": [started, completed, control, control, answer, rejected]}}
        replay_view = {**running_view, "telemetry": {"activity_events": [{**started, "status": " RUnNiNg "}]}}
        outcomes = mock.Mock(wraps=state.record_command_outcome)

        def poll():
            self.assertEqual(state.completed_commands, 0)
            outcomes.assert_not_called()
            rows = self.manager._read_persisted_events(state.run_id)
            self.assertEqual([(ev["kind"], ev["status"], ev["exit_code"]) for ev in rows],
                             [("command", "in_progress", None)])
            return next(updates)

        updates = iter([replay_view, finished_view])
        with (
            mock.patch("run_execution.build_secret_free_app_server_config", return_value=("", {}, "policy")),
            mock.patch("run_execution.write_private_app_server_config"),
            mock.patch.object(mcp_server.codex_catalog, "_read_private_home_receipt"),
            mock.patch.object(mcp_server.codex_catalog, "_workbench_config_lock", return_value=nullcontext()),
            mock.patch.object(codex_run, "build_worker_env", return_value={}),
            mock.patch.object(codex_run, "probe_cli_capabilities", return_value={}),
            mock.patch.object(self.manager._broker_stop, "wait", return_value=False),
            mock.patch.object(state, "record_command_outcome", outcomes),
            mock.patch.object(self.manager, "_record_group_session"),
            mock.patch.object(self.manager, "_append_ledger"),
            mock.patch.object(self.manager, "_broker_call", side_effect=lambda method, *a, **kw: (
                running_view if method == "start_managed_turn" else poll()
            )) as broker_call,
        ):
            self.manager._execute_broker(state, str(self.fake_bin), {}, self.codex_home, None, None, None, None)

        self.assertEqual([call.args[0] for call in broker_call.call_args_list],
                         ["start_managed_turn", "get_run", "get_run"])
        self.assertEqual(state.completed_commands, 1)
        outcomes.assert_called_once_with("echo hello", 0, "hello")
        rows = self.manager._read_persisted_events(state.run_id)
        self.assertEqual([row["status"] for row in rows[:2]], ["in_progress", "completed"])
        self.assertEqual([row["kind"] for row in rows], ["command", "command", "steer", "question_answer"])
        self.assertEqual(rows[2]["attachments"], {"images": 1, "context_files": ["notes.md", "artifact:report"]})
        for row in rows[2:]:
            self.assertEqual((row["ts"], row["wall_ts"], row["disposition"]), (1.25, stamp, "accepted"))
            self.assertNotIn("do-not-display", row["text"])
            self.assertNotIn("/home/private", row["text"])

    def test_persisted_broker_overlay_tracks_changes_without_losing_mirror_events(self) -> None:
        run_id = "broker-cross-process-events"
        state = mcp_server.RunState(
            run_id=run_id, cwd=str(self.workdir), mode="read-only", config_mode="isolated",
            model=None, provider=None, effort=None, preset=None, prompt="Check live events", backend="broker",
            owner_pid=self.manager.owner_pid, owner_process_create_time=self.manager.owner_process_create_time,
            owner_instance_id=self.manager.owner_instance_id,
        )
        self.manager._persist_state(state, force=True)
        command = {"kind": "command", "item_id": "c1", "status": "inProgress", "command": "echo hello",
                   "ts": state.started_at + 1}
        file_change = {"kind": "file_change", "item_id": "f1", "status": "completed",
                       "changes": [{"kind": "modify", "path": "src/app.py"}], "ts": state.started_at + 2}
        commentary = {"kind": "commentary", "text": "Checking sk-regression-secret-123", "ts": state.started_at + 3}
        view = {"status": "running", "thread_id": "broker-thread", "turn_id": "broker-turn",
                "in_flight_command": "echo hello", "telemetry": {"activity_events": [command, file_change, commentary]}}
        broker = mock.Mock()
        broker.get_run.return_value = view
        sidecar = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home, broker=broker)
        self.addCleanup(sidecar.shutdown)

        def poll(since_seq):
            broker.reset_mock()
            result = sidecar.get_run_events(run_id, since_seq=since_seq)
            self.assertEqual(broker.mock_calls, [mock.call.get_run(run_id)])
            return result

        self.assertNotIn(run_id, sidecar._runs)
        self.assertFalse(self.manager._events_path(run_id).exists())
        first = poll(0)
        self.assertEqual(first["latest_seq"], 3)
        self.assertEqual(poll(first["latest_seq"])["events"], [])
        self.assertEqual(self.manager._load_persisted_state(run_id)["seq"], 0)
        self.assertEqual(first["active_turn_id"], "broker-turn")
        self.assertEqual([event["kind"] for event in first["events"]], ["command", "file_change", "commentary"])
        self.assertEqual([event["seq"] for event in first["events"]], [1, 2, 3])
        self.assertEqual(first["events"][0]["status"], "in_progress")
        self.assertEqual(first["events"][1]["changes"], file_change["changes"])
        anonymous_id = first["events"][2]["item_id"]
        self.assertTrue(anonymous_id)
        self.assertNotIn("sk-regression-secret-123", first["events"][2]["text"])
        self.assertEqual(poll(0)["events"][2]["item_id"], anonymous_id)

        # The journal can be ahead of state.json, and the broker can still retain its old start.
        completed = {**command, "status": "completed", "exit_code": 0, "output": "hello"}
        self.manager._append_event(state, completed.copy())
        caught_up = poll(first["latest_seq"])
        self.assertEqual(caught_up["latest_seq"], 4)
        self.assertEqual([(ev["item_id"], ev.get("status")) for ev in caught_up["events"]], [("c1", "completed")])
        self.assertEqual({ev["item_id"] for ev in poll(0)["events"]}, {"c1", "f1", anonymous_id})
        view["telemetry"]["activity_events"] = [file_change, commentary]
        incremental = poll(caught_up["latest_seq"])
        self.assertEqual(incremental["events"], [])
        # The worker's projection supplies the same IDs when the remaining events are persisted.
        for event in self.manager._broker_activity_events(view, started_at=state.started_at):
            self.manager._append_event(state, event)
        reconciled = poll(incremental["latest_seq"])
        self.assertEqual(reconciled["latest_seq"], 4)
        self.assertEqual(reconciled["events"], [])
        self.assertEqual(len(poll(0)["events"]), 3)

        # Legacy brokers may only supply the command list, whose rows can omit kind.
        command = {"item_id": "c2", "command": "echo next", "status": "running"}
        view["telemetry"] = {"command_events": [command]}
        legacy = poll(4)
        self.assertEqual(legacy["latest_seq"], 5)
        self.assertEqual([(ev["seq"], ev["kind"], ev["item_id"], ev["status"]) for ev in legacy["events"]],
                         [(5, "command", "c2", "in_progress")])
        command["output"] = "new output"
        changed = poll(5)
        self.assertEqual([(ev["seq"], ev["output"]) for ev in changed["events"]], [(6, "new output")])
        self.assertEqual(poll(6)["events"], [])
        # A second subscriber with an older cursor still receives this revision.
        self.assertEqual(poll(5)["events"], changed["events"])
        self.manager._append_event(state, {"kind": "log", "text": "durable only"})
        self.assertEqual([(ev["seq"], ev["text"]) for ev in poll(6)["events"]], [(7, "durable only")])
        self.assertEqual(poll(7)["events"], [])

    def test_control_journal_cache_hits_and_invalidates_on_change_or_delete(self) -> None:
        gid = "20261206-journal-cache"
        journal_path = self.data_dir / "broker-control" / f"{gid}.json"
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text(
            json.dumps({
                "control_seq": 1,
                "events": [{"seq": 1, "kind": "steer", "actor": "agent", "disposition": "accepted", "run_id": gid}],
            }),
            encoding="utf-8",
        )
        events1, steer1, seq1 = self.manager._control_events_for_run(gid, gid)
        self.assertEqual((len(events1), steer1, seq1), (1, 1, 1))
        with mock.patch("os.open", side_effect=AssertionError("expected mtime/size cache hit")):
            events2, steer2, seq2 = self.manager._control_events_for_run(gid, gid)
        self.assertEqual((len(events2), steer2, seq2), (1, 1, 1))
        journal_path.write_text(
            json.dumps({
                "control_seq": 2,
                "events": [
                    {"seq": 1, "kind": "steer", "actor": "agent", "disposition": "accepted", "run_id": gid},
                    {"seq": 2, "kind": "steer", "actor": "user", "disposition": "accepted", "run_id": gid},
                ],
            }),
            encoding="utf-8",
        )
        events3, steer3, seq3 = self.manager._control_events_for_run(gid, gid)
        self.assertEqual((len(events3), steer3, seq3), (2, 2, 2))
        journal_path.unlink()
        self.assertEqual(self.manager._control_events_for_run(gid, gid), ([], 0, 0))

    def test_strip_sidecar_env_stabilizes_broker_generation_hash(self) -> None:
        mcp_env = {"PATH": "/usr/bin", "CODEX_HOME": "/tmp/home"}
        sidecar_env = {
            **mcp_env,
            "ANTIGRAVITY_SIDECAR_UI_TOKEN": "tok",
            "ANTIGRAVITY_SIDECAR_WEB_PORT": "54321",
            "antigravity_sidecar_extra": "1",
        }
        self.manager._strip_sidecar_env(mcp_env)
        self.manager._strip_sidecar_env(sidecar_env)
        self.assertEqual(self.manager._hash_payload(mcp_env), self.manager._hash_payload(sidecar_env))
        self.assertEqual(sidecar_env, {"PATH": "/usr/bin", "CODEX_HOME": "/tmp/home"})

    def test_start_persists_authoritative_title_ahead_of_requested_title(self) -> None:
        with mock.patch.object(mcp_server.codex_scope, "read_cached_titles",
                               return_value={"session1": "Real conversation"}, create=True):
            reply = self._call_tool_raw(1, "start_codex_task", {
                "cwd": str(self.workdir), "prompt": "Check the display title", "conversation_id": "session1",
                "conversation_title": "Workspace placeholder",
            })["result"]["structuredContent"]
        self.assertEqual(reply["parent_session_title"], "Real conversation")
        self.assertEqual(self.manager._load_persisted_state(reply["run_id"])["parent_session_title"], "Real conversation")

    def test_close_codex_task_history_grouping_running_guard_and_reopen(self) -> None:
        finished_start = self._call_tool_raw(
            70,
            "start_codex_task",
            {
                "prompt": "Implement auth helper",
                "cwd": str(self.workdir),
                "title": "Auth refactor",
                "role": "coding",
                "conversation_id": "conv-123",
                "conversation_title": "Main Feature Thread",
            },
        )["result"]["structuredContent"]
        fast_id = finished_start["run_id"]
        waited = self._call_tool_raw(71, "wait_codex_task", {"run_id": fast_id, "timeout": 10})["result"]["structuredContent"]
        self.assertEqual(waited["status"], "done")

        slow_start = self._call_tool_raw(
            72,
            "start_codex_task",
            {"prompt": "SLEEP_LONG running guard", "cwd": str(self.workdir)},
        )["result"]["structuredContent"]
        slow_id = slow_start["run_id"]

        # Must refuse closing a still-running run
        refused_resp = self._call_tool_raw(73, "close_codex_task", {"run_id": slow_id})
        refused_msg = self._assert_rejected(refused_resp)
        self.assertTrue(
            any(tok in refused_msg.lower() for tok in ("running", "stop", "运行")),
            f"Unexpected running close refusal message: {refused_msg!r}",
        )
        self._call_tool_raw(74, "stop_codex_task", {"run_id": slow_id, "reply_token": slow_start["reply_token"]})

        # Closing finished run sets closed_by="agent" and removes it from default list_runs
        close_response = self._call_tool_raw(75, "close_codex_task", {"run_id": fast_id})
        self.assertIn("result", close_response, close_response)
        closed = close_response["result"]["structuredContent"]
        self.assertEqual(closed["closed_by"], "agent")
        self.assertIsNotNone(closed.get("closed_at"))

        active_runs = self._call_tool_raw(76, "list_runs", {})["result"]["structuredContent"]["runs"]
        self.assertNotIn(fast_id, [r["run_id"] for r in active_runs])

        all_runs = self._call_tool_raw(77, "list_runs", {"include_closed": True})["result"]["structuredContent"]["runs"]
        self.assertIn(fast_id, [r["run_id"] for r in all_runs])

        # Inspectable in get_history grouped by parent_session_id / parent_session_title
        hist = self._call_tool_raw(78, "get_history", {})["result"]["structuredContent"]
        groups = hist.get("groups") or []
        group = next((g for g in groups if g.get("parent_session_id") == "conv-123"), None)
        self.assertIsNotNone(group, f"Missing conv-123 group in history: {hist!r}")
        self.assertEqual(group["parent_session_title"], "Main Feature Thread")
        hist_run = next((r for r in group["runs"] if r["run_id"] == fast_id), None)
        self.assertIsNotNone(hist_run)
        self.assertEqual(hist_run["role"], "coding")
        self.assertEqual(hist_run["closed_by"], "agent")
        self.assertTrue(bool(hist_run.get("work_digest")))

        # reopen_run restores the run to active monitor
        reopened = self._call_tool_raw(79, "reopen_run", {"run_id": fast_id})["result"]["structuredContent"]
        self.assertIsNone(reopened.get("closed_at"))
        active_after = self._call_tool_raw(80, "list_runs", {})["result"]["structuredContent"]["runs"]
        self.assertIn(fast_id, [r["run_id"] for r in active_after])

    def test_concurrent_wait_does_not_block_ui_and_close_requests(self) -> None:
        fast_start = self._call_tool_raw(
            90,
            "start_codex_task",
            {"prompt": "Fast concurrent task", "cwd": str(self.workdir), "preset": "fast"},
        )["result"]["structuredContent"]
        fast_id = fast_start["run_id"]
        fast_done = self._call_tool_raw(
            91, "wait_codex_task", {"run_id": fast_id, "timeout": 10}
        )["result"]["structuredContent"]
        self.assertEqual(fast_done["status"], "done")

        slow_start = self._call_tool_raw(
            92,
            "start_codex_task",
            {"prompt": "SLEEP_LONG concurrent wait", "cwd": str(self.workdir), "mode": "read-only"},
        )["result"]["structuredContent"]
        slow_id = slow_start["run_id"]

        req_r_fd, req_w_fd = os.pipe()
        resp_r_fd, resp_w_fd = os.pipe()
        r_stream = os.fdopen(req_r_fd, "r", encoding="utf-8", buffering=1)
        req_writer = os.fdopen(req_w_fd, "w", encoding="utf-8", buffering=1)
        w_stream = os.fdopen(resp_w_fd, "w", encoding="utf-8", buffering=1)
        resp_reader = os.fdopen(resp_r_fd, "r", encoding="utf-8", buffering=1)

        resp_q: queue.Queue[tuple[float, dict[str, object]]] = queue.Queue()

        def read_responses() -> None:
            for raw in resp_reader:
                line = raw.strip()
                if not line:
                    continue
                resp_q.put((time.monotonic(), json.loads(line)))

        srv_thread = threading.Thread(
            target=mcp_server.serve_stdio,
            args=(self.server, r_stream, w_stream),
            daemon=True,
        )
        reader_thread = threading.Thread(target=read_responses, daemon=True)
        srv_thread.start()
        reader_thread.start()

        try:
            t0 = time.monotonic()
            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 100,
                    "method": "tools/call",
                    "params": {"name": "wait_codex_task", "arguments": {"run_id": slow_id, "timeout": 10}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 101,
                    "method": "tools/call",
                    "params": {"name": "list_runs", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 102,
                    "method": "tools/call",
                    "params": {"name": "get_run_events", "arguments": {"run_id": fast_id}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 103,
                    "method": "tools/call",
                    "params": {"name": "close_run", "arguments": {"run_id": fast_id}},
                },
            ]
            req_writer.write(json.dumps(requests[0]) + "\n")
            req_writer.flush()
            time.sleep(0.05)
            for req in requests[1:]:
                req_writer.write(json.dumps(req) + "\n")
            req_writer.flush()

            arrival_order: list[int] = []
            arrivals: dict[int, float] = {}
            responses: dict[int, dict[str, object]] = {}
            for _ in range(4):
                ts, msg = resp_q.get(timeout=10.0)
                rid = int(msg["id"])  # type: ignore[arg-type]
                arrival_order.append(rid)
                arrivals[rid] = ts - t0
                responses[rid] = msg

            for rid in (100, 101, 102, 103):
                self.assertIn("result", responses[rid], f"Unexpected response for {rid}: {responses[rid]!r}")

            self.assertEqual(responses[100]["result"]["structuredContent"]["status"], "done")
            self.assertIn(fast_id, responses[103]["result"]["structuredContent"]["closed_ids"])
            for interactive_id in (101, 102, 103):
                self.assertLess(arrivals[interactive_id], 1.5)
                self.assertLess(
                    arrival_order.index(interactive_id),
                    arrival_order.index(100),
                    f"Interactive request {interactive_id} waited for wait_codex_task: order={arrival_order}",
                )
        finally:
            try:
                self._call_tool_raw(104, "stop_codex_task", {"run_id": slow_id, "reply_token": slow_start["reply_token"]})
            except Exception:
                pass
            for stream in (req_writer, r_stream, w_stream, resp_reader):
                try:
                    stream.close()
                except Exception:
                    pass
            srv_thread.join(timeout=5.0)
            reader_thread.join(timeout=5.0)

    def test_running_state_persists_pid_and_survives_fresh_manager_read(self) -> None:
        started = self._call_tool_raw(
            110,
            "start_codex_task",
            {"prompt": "SLEEP_LONG pid persistence", "cwd": str(self.workdir), "mode": "read-only"},
        )["result"]["structuredContent"]
        run_id = started["run_id"]
        state_path = self.data_dir / "runs" / run_id / "state.json"

        try:
            state_disk: dict[str, object] = {}
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if state_path.is_file():
                    try:
                        loaded = json.loads(state_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and isinstance(loaded.get("pid"), int):
                            state_disk = loaded
                            break
                    except Exception:
                        pass
                time.sleep(0.05)

            self.assertIsInstance(state_disk.get("pid"), int)
            self.assertGreater(int(state_disk["pid"]), 0)  # type: ignore[arg-type]
            self.assertEqual(state_disk.get("owner_instance_id"), self.manager.owner_instance_id)
            if os.name == "nt" or sys.platform.startswith("linux"):
                self.assertIsInstance(state_disk.get("process_create_time"), int)
            for key in ("updated_at", "timeout_sec", "remaining_timeout_sec"):
                self.assertIn(key, state_disk, f"Missing {key!r} in state.json: {state_disk!r}")

            fresh_manager = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
            fresh_runs = fresh_manager.list_runs(limit=20)
            live_run = next((r for r in fresh_runs if r["run_id"] == run_id), None)
            self.assertIsNotNone(live_run)
            self.assertEqual(live_run["status"], "running" if state_disk.get("process_create_time") is not None else "error")
        finally:
            self._call_tool_raw(111, "stop_codex_task", {"run_id": run_id, "reply_token": started["reply_token"]})

    def test_prompt_txt_full_retrieval_context_files_and_short_write_warning(self) -> None:
        spec_file = self.workdir / "spec.md"
        spec_file.write_text("# Contract Spec\nEndpoint: /api/v1/items\n", encoding="utf-8", newline="\n")

        long_prompt = "Implement full workflow context. " + ("DETAIL_" * 90) + " TAIL_END_MARKER"
        self.assertGreater(len(long_prompt), 500)

        started = self._call_tool_raw(
            120,
            "start_codex_task",
            {
                "prompt": long_prompt,
                "cwd": str(self.workdir),
                "mode": "write",
                "context_files": ["spec.md"],
                "acceptance_criteria": ["python -m unittest passes"],
                "non_goals": ["Do not touch frontend"],
            },
        )["result"]["structuredContent"]
        run_id = started["run_id"]
        waited = self._call_tool_raw(
            121, "wait_codex_task", {"run_id": run_id, "timeout": 10}
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "done")

        prompt_txt = self.data_dir / "runs" / run_id / "prompt.txt"
        self.assertTrue(prompt_txt.is_file())
        prompt_text = prompt_txt.read_text(encoding="utf-8")
        self.assertIn("TAIL_END_MARKER", prompt_text)
        self.assertIn("spec.md", prompt_text)
        self.assertIn("python -m unittest passes", prompt_text)
        self.assertIn("Do not touch frontend", prompt_text)

        listed = self._call_tool_raw(122, "list_runs", {})["result"]["structuredContent"]["runs"]
        run_item = next(r for r in listed if r["run_id"] == run_id)
        self.assertNotIn("prompt", run_item)
        self.assertLessEqual(len(run_item["prompt_preview"]), 180)
        self.assertNotIn("TAIL_END_MARKER", run_item["prompt_preview"])

        events_res = self._call_tool_raw(
            123, "get_run_events", {"run_id": run_id}
        )["result"]["structuredContent"]
        self.assertIn("[READ-FIRST CONTEXT FILES]", events_res["prompt"])
        self.assertIn("TAIL_END_MARKER", events_res["prompt"])

        short_start = self._call_tool_raw(
            124,
            "start_codex_task",
            {"prompt": "fix bug", "cwd": str(self.workdir), "mode": "write"},
        )["result"]["structuredContent"]
        self.assertTrue(
            len(short_start.get("warnings") or []) >= 1,
            f"Expected warning for short write prompt without context_files, got: {short_start!r}",
        )
        self._call_tool_raw(125, "wait_codex_task", {"run_id": short_start["run_id"], "timeout": 10})

    def test_partial_handoff_status_and_toggle_exclude_orchestrator(self) -> None:
        partial_py = self.root / "fake_partial.py"
        partial_py.write_text(
            "\n".join(
                [
                    "import json, sys",
                    "from pathlib import Path",
                    "args = sys.argv[1:]",
                    "if args == ['--version']: print('codex-cli 0.172.0'); sys.exit(0)",
                    "if '--help' in args and 'exec' in args: print('Usage: codex exec\\n  --ignore-user-config\\n  --sandbox\\n  --output-schema\\n  --json\\n  --ephemeral\\n  --thread-source\\n'); sys.exit(0)",
                    "out_file = next((Path(args[i+1]) for i, a in enumerate(args) if a == '-o' and i + 1 < len(args)), None)",
                    'payload = {"status": "partial", "summary": "only edited 1 of 2 files", "changed_files": ["a.py"], "verification": [], "risks": ["b.py pending"], "next_steps": ["finish b.py"]}',
                    "if out_file: out_file.write_text(json.dumps(payload), encoding='utf-8')",
                    'print(json.dumps({"type": "thread.started", "thread_id": "0199-partial-1"}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": json.dumps(payload)}}), flush=True)',
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )
        if os.name == "nt":
            partial_bin = self.root / "fake_partial.cmd"
            partial_bin.write_text(f'@echo off\r\n"{sys.executable}" "{partial_py}" %*\r\n', encoding="utf-8")
        else:
            partial_bin = self.root / "fake_partial.sh"
            partial_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{partial_py}" "$@"\n', encoding="utf-8")
            partial_bin.chmod(0o755)
        os.environ["CODEX_BIN"] = str(partial_bin)

        started = self._call_tool_raw(
            130,
            "start_codex_task",
            {"prompt": "partial check", "cwd": str(self.workdir)},
        )["result"]["structuredContent"]
        waited = self._call_tool_raw(
            131, "wait_codex_task", {"run_id": started["run_id"], "timeout": 10, "reply_token": started["reply_token"]}
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "partial")
        self.assertFalse(waited["ok"])
        self.assertEqual(waited["recent_errors"], [])
        self.assertNotIn("error", [e["kind"] for e in self.manager.get_run_events(started["run_id"])["events"]])
        history = self.manager.get_history(filter_mode="issue")
        self.assertIn(started["run_id"], [r["run_id"] for g in history["groups"] for r in g["runs"]])
        self.assertEqual(history["groups"][0]["issue_count"], 1)
        for index, panel_meta in enumerate(
            (None, {"run_id": "cli-partial-1", "cwd": str(self.workdir), "prompt": "partial"})
        ):
            with self.subTest(panel_meta=panel_meta):
                output = self.root / f"cli-output-{index}.json"
                result = codex_run.run_codex(
                    [sys.executable, str(partial_py), "-o", str(output)], self.root / f"cli-{index}.log", output,
                    0, quiet=True, panel_meta=panel_meta, data_dir=self.data_dir,
                )
                self.assertEqual(result["status"], "partial")
                self.assertFalse(result["ok"])

        self._call_tool_raw(
            132,
            "save_workbench_config",
            {
                "exclude_orchestrator_models": True,
                "defaults": {"model": "demo/custom-keep", "effort": "high"},
                "mapping": {"retention_hours": 48, "max_concurrent_runs": 3},
            },
        )
        toggled = self._call_tool_raw(
            133, "toggle_exclude_orchestrator", {"enabled": False}
        )["result"]["structuredContent"]
        self.assertIs(toggled["exclude_orchestrator_models"], False)

        wb_after = self._call_tool_raw(134, "get_workbench_config", {})["result"]["structuredContent"]
        cfg = wb_after["workbench_config"]
        self.assertIs(cfg["exclude_orchestrator_models"], False)
        self.assertEqual(cfg["defaults"]["model"], "demo/custom-keep")
        self.assertEqual(cfg["defaults"]["effort"], "high")
        self.assertEqual(cfg["mapping"]["retention_hours"], 48)
        self.assertEqual(cfg["mapping"]["max_concurrent_runs"], 3)

        toggled_int = self._call_tool_raw(
            135, "toggle_intercept_native_subagents", {"enabled": False}
        )["result"]["structuredContent"]
        self.assertIs(toggled_int["intercept_native_subagents"], False)

        saved_pass = self._call_tool_raw(
            136,
            "save_workbench_config",
            {"mapping": {"native_passthrough_subagents": ["browser", "custom-native"]}},
        )["result"]["structuredContent"]
        self.assertEqual(
            saved_pass["workbench_config"]["mapping"]["native_passthrough_subagents"],
            ["browser", "custom-native"],
        )
        self.assertIs(saved_pass["workbench_config"]["intercept_native_subagents"], False)

    def test_conversation_isolation_in_panel_list_close_and_user_task(self) -> None:
        conv_a = "conv-isolation-a"
        conv_b = "conv-isolation-b"
        run_a = self._call_tool_raw(
            170,
            "start_codex_task",
            {
                "prompt": "Task in conversation A",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_a,
                "conversation_title": "Conversation A",
            },
        )["result"]["structuredContent"]
        run_b = self._call_tool_raw(
            171,
            "start_codex_task",
            {
                "prompt": "Task in conversation B",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_b,
                "conversation_title": "Conversation B",
            },
        )["result"]["structuredContent"]
        self._call_tool_raw(
            172, "wait_codex_task", {"run_ids": [run_a["run_id"], run_b["run_id"]], "timeout": 10}
        )

        # Opening panel with run_id from conv A automatically isolates Active Monitor to conv A
        panel_a = self._call_tool_raw(
            173, "open_codex_panel", {"tab": "subagents", "run_id": run_a["run_id"], "reply_token": run_a["reply_token"]}
        )["result"]["structuredContent"]
        self.assertEqual(panel_a["scope_session_id"], conv_a)
        self.assertEqual(panel_a["scope_mode"], "session")
        self.assertEqual([r["run_id"] for r in panel_a["runs"]], [run_a["run_id"]])
        self.assertGreaterEqual(panel_a["other_sessions_runs"], 1)
        self.assertGreaterEqual(panel_a["total_unclosed_runs"], 2)

        # Opening panel with no run_id/conversation_id and no env var (global left sidebar) shows both
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            panel_all = self._call_tool_raw(
                174, "open_codex_panel", {"tab": "subagents"}
            )["result"]["structuredContent"]
        self.assertIsNone(panel_all["scope_session_id"])
        self.assertEqual(panel_all["scope_mode"], "all")
        all_ids = {r["run_id"] for r in panel_all["runs"]}
        self.assertTrue({run_a["run_id"], run_b["run_id"]}.issubset(all_ids))

        # Opening panel when ANTIGRAVITY_CONVERSATION_ID env var is set auto-scopes to that conversation
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": conv_b}):
            panel_env = self._call_tool_raw(
                180, "open_codex_panel", {"tab": "subagents"}
            )["result"]["structuredContent"]
        self.assertEqual(panel_env["scope_session_id"], conv_b)
        self.assertEqual(panel_env["scope_mode"], "session")
        self.assertEqual([r["run_id"] for r in panel_env["runs"]], [run_b["run_id"]])

        # Direct user chat launched from scoped conv A stays in conv A and never leaks to conv B
        user_a = self._call_tool_raw(
            175,
            "start_user_task",
            {
                "prompt": "Direct follow-up in conv A",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_a,
                "conversation_title": "Conversation A",
            },
        )["result"]["structuredContent"]
        self._call_tool_raw(176, "wait_codex_task", {"run_id": user_a["run_id"], "timeout": 10})
        self.assertEqual(user_a["parent_session_id"], conv_a)
        self.assertEqual(user_a["origin"], "user")
        list_b = self._call_tool_raw(
            177, "list_runs", {"parent_session_id": conv_b}
        )["result"]["structuredContent"]
        self.assertEqual([r["run_id"] for r in list_b["runs"]], [run_b["run_id"]])
        self.assertGreaterEqual(list_b["other_sessions_runs"], 2)

        # Batch archive scoped to conv A must NOT archive conv B's finished run
        closed_a = self._call_tool_raw(
            178, "close_run", {"close_all_finished": True, "parent_session_id": conv_a}
        )["result"]["structuredContent"]
        self.assertIn(run_a["run_id"], closed_a["closed_ids"])
        self.assertIn(user_a["run_id"], closed_a["closed_ids"])
        self.assertNotIn(run_b["run_id"], closed_a["closed_ids"])
        self.assertEqual(closed_a["runs"], [])
        self.assertGreaterEqual(closed_a["other_sessions_runs"], 1)

        # Verify conv B's run is still open and unarchived
        list_b_after = self._call_tool_raw(
            179, "list_runs", {"parent_session_id": conv_b}
        )["result"]["structuredContent"]
        self.assertEqual([r["run_id"] for r in list_b_after["runs"]], [run_b["run_id"]])

        # Verify infer_default_cwd prefers worktree.base_repo over plugin_data/worktrees/*
        fake_wt_dir = self.data_dir / "worktrees" / "ephemeral-wt"
        fake_wt_dir.mkdir(parents=True, exist_ok=True)
        wt_run_dir = self.data_dir / "runs" / "20990101-000000-wt0001"
        wt_run_dir.mkdir(parents=True, exist_ok=True)
        (wt_run_dir / "state.json").write_text(
            json.dumps({
                "run_id": "20990101-000000-wt0001",
                "status": "done",
                "started_at": time.time() + 1000,
                "cwd": str(fake_wt_dir),
                "parent_session_id": "conv-wt",
                "worktree": {"path": str(fake_wt_dir), "base_repo": str(self.workdir)},
            }),
            encoding="utf-8",
        )
        inferred = self.manager.infer_default_cwd(parent_session_id="conv-wt")
        self.assertEqual(Path(inferred).resolve(), self.workdir.resolve())

    def test_pin_preserves_group_until_unpinned_and_history_excludes_destroyed_runs(self) -> None:
        first = self._completed_runtime_run(persist=True)
        rid = first["run_id"]
        self.assertEqual(first["codex_home_mode"], "private")
        pinned = self._runtime_tool("pin_run", run_id=rid)
        self.assertTrue(pinned["pinned"])
        self.assertFalse(pinned["group"]["closed"])
        reply = self._runtime_tool("send_followup", run_id=rid, prompt="Continue the work")
        reply_id = reply["run_id"]
        self.manager.wait_runs([reply_id], timeout=10)
        self.assertTrue(reply["pinned"])
        self.assertEqual(reply["pinned_at"], pinned["pinned_at"])
        self._runtime_tool("close_run", run_id=reply_id)
        temporary = self._completed_runtime_run(persist=False)
        tmp_id = temporary["run_id"]
        stats_before = self._runtime_tool("get_stats", time_range="all")["overview"]
        self.assertEqual(stats_before["plugin_run_count"], 3)
        self.assertEqual(stats_before["total_tokens"], 4050)
        catalog = mcp_server.codex_catalog
        private_rollout = catalog.get_private_codex_home(self.data_dir) / "sessions" / f'rollout-{first["session_id"]}.jsonl'
        personal_rollout = self.codex_home / "sessions" / private_rollout.name
        for path in (private_rollout, personal_rollout):
            path.parent.mkdir(exist_ok=True)
            path.touch()
        fresh = mcp_server.RunManager(self.data_dir, self.codex_home)
        self.addCleanup(fresh.shutdown)
        future = time.time() + 25 * 3600
        with mock.patch.object(time, "time", return_value=future):
            fresh._maybe_prune_expired(force=True)
            self.assertEqual(set(fresh._read_groups()), {rid})
            history = fresh.get_history()
            self.assertEqual((history["pinned_count"], history["temporary_count"]), (2, 0))
            self.assertEqual(history["sessions"][0]["pinned_count"], 2)
            self.assertEqual({run["run_id"] for run in history["runs"]}, {rid, reply_id})
            self.assertEqual(fresh.get_history(filter_mode="pinned")["total_runs"], 2)
            self.assertEqual(fresh.get_history(filter_mode="closed")["total_runs"], 2)
            for mode in ("temporary", "active", "issue"):
                self.assertEqual(fresh.get_history(filter_mode=mode)["total_runs"], 0)
            self.assertTrue(private_rollout.is_file())
            self.assertFalse((fresh.runs_dir / tmp_id).exists())
            self.assertIsNone(history["groups"][0]["expires_at"])
            unpinned = fresh.pin_run(reply_id, False)
            self.assertIsNone(unpinned["pinned_at"])
            self.assertEqual(unpinned["group"]["ttl_remaining_sec"], 0)
            fresh._maybe_prune_expired(force=True)
            self.assertEqual(fresh._read_groups(), {})
            self.assertEqual(fresh.get_history()["runs"], [])
            self.assertEqual(self.manager.get_history()["runs"], [])  # Stale in-memory states are not history.
            self.assertFalse(private_rollout.exists())
            self.assertTrue(personal_rollout.is_file())
        stats_after = self._runtime_tool("get_stats", time_range="all")["overview"]
        for key in ("plugin_run_count", "total_tokens"):
            self.assertEqual(stats_after[key], stats_before[key])
        self.assertEqual(set(fresh.runs_dir.iterdir()), set())

    def test_running_or_recent_turn_protects_group_and_destroy_refreshes(self) -> None:
        first = self._completed_runtime_run(persist=True)
        rid = first["run_id"]
        fresh = mcp_server.RunManager(self.data_dir, self.codex_home)
        self.addCleanup(fresh.shutdown)
        snap = fresh._state_path(rid)
        old = json.loads(snap.read_text(encoding="utf-8"))
        old.update(started_at=time.time() - 90000, finished_at=time.time() - 90000)
        codex_run.write_run_snapshot(snap, old)
        reply = self._runtime_tool("send_followup", run_id=rid, prompt="SLEEP_LONG live turn")
        reply_id = reply["run_id"]
        fresh._maybe_prune_expired(force=True)
        self.assertTrue(snap.is_file())
        with self.assertRaisesRegex(ValueError, "Cannot destroy a running task; stop it first"):
            fresh.destroy_run(rid)
        self.assertTrue(fresh.pin_run(reply_id)["group"]["pinned"])
        self.manager.wait_runs([reply_id], timeout=10)
        self.assertTrue(json.loads(fresh._state_path(reply_id).read_text(encoding="utf-8"))["pinned"])
        fresh.pin_run(rid, False)
        fresh._maybe_prune_expired(force=True)
        self.assertTrue(snap.is_file())  # The latest turn, not the first, controls expiry.
        active = self._runtime_tool("destroy_run", run_id=rid)
        self.assertEqual(active["destroyed_ids"], [rid, reply_id])
        self.assertEqual(active["runs"], [])
        self.assertEqual(active["total_unclosed_runs"], 0)
        self.assertEqual(fresh._read_groups(), {})
        self.assertTrue((self.data_dir / "stats-ledger.jsonl").is_file())

    def test_destroy_never_cleans_session_for_shared_or_temporary_run(self) -> None:
        catalog = mcp_server.codex_catalog
        private = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        private.mkdir()
        sid = "12345678-abcd-1234-beef-123456789012"
        rollout = private / f"rollout-{sid}.jsonl"
        rollout.touch()
        for mode in ("shared", "temporary", "private"):
            path = self.manager._state_path(mode)
            path.parent.mkdir()
            data = {"status": "done", "codex_home_mode": mode, "session_id": sid, "started_at": time.time()}
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(self.manager.destroy_run(mode)["deleted_private_sessions"], int(mode == "private"))
            self.assertEqual(rollout.exists(), mode != "private")
            self.assertFalse(path.parent.exists())
        for bad_id in (None, "../run", 123):
            with self.assertRaises(ValueError):
                self.manager.destroy_run(bad_id)
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.manager.pin_run("not-a-run", "false")

    def test_prune_rolled_back_followup_preserves_original_session_without_ledger_entry(self) -> None:
        catalog = mcp_server.codex_catalog
        sessions = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        sessions.mkdir()
        sid = "12345678-abcd-1234-beef-123456789012"
        rollout = sessions / f"rollout-{sid}.jsonl"
        rollout.write_text("original", encoding="utf-8")
        now = time.time()
        original = self._write_lifecycle_state("pinned-root", pinned=True, codex_home_mode="private", session_id=sid)
        rolled_back = self._write_lifecycle_state("rolled-back", status="error", started_at=now - 100000,
                                                  session_id=sid, codex_home_mode="private", launch_rolled_back=True)
        self.manager._write_groups({"pinned-root": {"turns": ["pinned-root"], "head_run_id": "pinned-root",
                                                    "session_id": sid, "codex_home_mode": "private", "pinned": True}})
        with mock.patch.object(mcp_server.codex_telemetry, "delete_private_codex_sessions",
                               wraps=mcp_server.codex_telemetry.delete_private_codex_sessions) as delete:
            self.manager._maybe_prune_expired(force=True)
            delete.assert_not_called()
        self.assertFalse(rolled_back.parent.exists())
        self.assertFalse((self.data_dir / mcp_server.codex_telemetry.LEDGER_FILENAME).exists())
        self.assertTrue(original.is_file())
        self.assertEqual(rollout.read_text(encoding="utf-8"), "original")

    def test_private_cleanup_subtracts_surviving_disk_and_group_references(self) -> None:
        catalog = mcp_server.codex_catalog
        sessions = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        sessions.mkdir()
        now = time.time()
        for source, method in (("group", "prune"), ("disk", "destroy")):
            with self.subTest(source=source, method=method):
                sid = "12345678-abcd-1234-beef-123456789012"
                rollout = sessions / f"rollout-{sid}.jsonl"
                rollout.touch()
                survivor = self._write_lifecycle_state("survivor", session_id=sid.upper() if source == "disk" else None)
                if source == "group":
                    self.manager._write_groups({"surviving-group": {"turns": ["survivor"], "head_run_id": "survivor",
                                                                      "session_id": sid.upper()}})
                candidate = self._write_lifecycle_state(f"candidate-{method}", started_at=now - 100000,
                                                        codex_home_mode="private", session_id=sid)
                if method == "prune":
                    self.manager._maybe_prune_expired(force=True)
                else:
                    self.assertEqual(self.manager.destroy_run(candidate.parent.name)["deleted_private_sessions"], 0)
                self.assertFalse(candidate.parent.exists())
                self.assertTrue(rollout.is_file())
                self.manager._write_groups({})
                # A rollback's inherited session ID does not count as a surviving reference.
                survivor.write_text(json.dumps({"status": "error", "launch_rolled_back": True, "session_id": sid}),
                                    encoding="utf-8")
                self._write_lifecycle_state("last-owner", codex_home_mode="private", session_id=sid)
                self.assertEqual(self.manager.destroy_run("last-owner")["deleted_private_sessions"], 1)
                self.assertFalse(rollout.exists())

    def test_reconcile_exited_and_reused_pid_before_destroy_and_prune(self) -> None:
        worker = subprocess.Popen([sys.executable, "-c", "pass"])
        worker.wait(timeout=5)
        stale = self._write_lifecycle_state("exited-worker", status="running", pid=worker.pid,
                                            owner_instance_id="old-manager")
        self.assertEqual(self.manager.destroy_run("exited-worker")["destroyed_ids"], ["exited-worker"])
        self.assertFalse(stale.parent.exists())
        now = time.time()
        stale = self._write_lifecycle_state("reused-worker", status="running", pid=os.getpid(),
                                            process_create_time=1, started_at=now - 100000)
        self.manager._write_groups({"orphan-group": {"turns": ["reused-worker"], "head_run_id": "reused-worker"}})
        original_prune = mcp_server.codex_telemetry.prune_expired_runs

        def prune_after_check(*args, **kwargs):
            persisted = json.loads(stale.read_bytes())
            self.assertEqual(persisted["status"], "error")
            self.assertEqual(persisted["error"], "Process exited unexpectedly.")
            self.assertIsInstance(persisted["finished_at"], float)
            return original_prune(*args, **kwargs)

        with (mock.patch.object(codex_run, "get_process_create_time", return_value=2),
              mock.patch.object(mcp_server.codex_telemetry, "prune_expired_runs", side_effect=prune_after_check) as prune):
            self.manager._maybe_prune_expired(force=True)
            prune.assert_called_once()
        self.assertFalse(stale.parent.exists())
        ledger = mcp_server.codex_telemetry.read_ledger_records(self.data_dir)
        self.assertEqual({r["run_id"]: r["status"] for r in ledger}, {"exited-worker": "error", "reused-worker": "error"})

    def test_lifecycle_protects_live_and_unverifiable_running_states(self) -> None:
        for label, fields in (("live", {"pid": os.getpid(), "process_create_time": 2}),
                              ("unverified", {"pid": os.getpid()}), ("no-pid", {}),
                              ("probe-denied", {"pid": 4242, "process_create_time": 2})):
            with self.subTest(label=label):
                path = self._write_lifecycle_state(label, status="running", started_at=time.time() - 100000, **fields)
                with (mock.patch.object(codex_run, "get_process_create_time", return_value=2),
                      mock.patch.object(codex_run, "is_pid_alive", side_effect=lambda pid: pid == os.getpid()),
                      mock.patch.object(codex_run, "_open_windows_process", return_value=(mock.Mock(GetLastError=lambda: 5), None)),
                      mock.patch.object(os, "kill", side_effect=PermissionError)):
                    self.assertEqual(self.manager._get_summary(label)["status"], "running")
                    with self.assertRaisesRegex(ValueError, "Cannot destroy a running task"):
                        self.manager.destroy_run(label)
                    self.manager._maybe_prune_expired(force=True)
                self.assertEqual(json.loads(path.read_bytes())["status"], "running")

    def test_history_filters_all_disk_runs_before_pagination(self) -> None:
        now = time.time()
        for i in range(505):
            self._write_lifecycle_state(f"history-{i:03}", started_at=now - i, pinned=i == 504,
                                        title="Matched keyword" if i < 90 else "Other title")
        pinned = self.manager.get_history(filter_mode="pinned")
        self.assertEqual([r["run_id"] for r in pinned["runs"]], ["history-504"])
        self.assertEqual((pinned["total_runs"], pinned["matched_runs"], pinned["returned_runs"]), (1, 1, 1))
        self.assertEqual((pinned["pinned_count"], pinned["temporary_count"]), (1, 504))
        matching = self.manager.get_history(query="keyword", limit=80)
        self.assertEqual((matching["total_runs"], matching["matched_runs"], matching["returned_runs"]), (90, 90, 80))
        self.assertEqual((matching["pinned_count"], matching["temporary_count"]), (1, 504))

    def test_context_metrics_use_reported_latest_turn_and_persist(self) -> None:
        self.manager.save_workbench_config({"custom_models": [{"slug": "demo/model-a", "context_window": 2400}]})
        configured = self._completed_runtime_run()
        self.assertEqual((configured["context_window"], configured["context_tokens"], configured["context_usage_pct"]),
                         (2400, None, None))
        state = self._test_state("latest-turn", turn_index=2)
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "context_window": 200, "last_token_usage": {"input_tokens": 100},
            "total_token_usage": {"input_tokens": 5000},
        }}})
        self.manager._handle_json_event(state, {"type": "turn.completed", "usage": {"input_tokens": 400}})
        self.assertEqual((state.context_tokens, state.context_usage_pct, state.tokens_used), (100, 50.0, 400))
        state.status = "done"
        self.manager._persist_state(state, force=True)
        disk = mcp_server.RunManager(self.data_dir, self.codex_home)._get_summary(state.run_id)
        self.assertEqual((disk["context_tokens"], disk["context_usage_pct"], disk["tokens_used"]), (100, 50.0, 400))
        self.assertEqual(disk["last_turn_usage"]["input_tokens"], 100)
        # These snapshots may have been copied from cumulative turn usage by older versions.
        legacy = self.manager._normalize_persisted_state({
            "status": "done", "context_window": 100, "usage": {"input_tokens": 25},
            "last_turn_usage": {"input_tokens": 25}, "usage_source": "turn.completed",
        })
        self.assertIsNone(legacy["context_tokens"])
        self.assertIsNone(legacy["context_usage_pct"])
        invalid = self.manager._normalize_persisted_state({"status": "done", "context_window": True})
        self.assertIsNone(invalid["context_window"])
        self.assertIsNone(invalid["context_usage_pct"])

    def test_round2_explicit_zero_last_token_usage_clears_stale_context(self) -> None:
        state = self._test_state("zero-turn")
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "context_window": 200, "last_token_usage": {"input_tokens": 100, "total_tokens": 120},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (100, 50.0))
        # Output-only events do not report input/total context occupancy and must preserve the last known value.
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "last_token_usage": {"output_tokens": 7},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (100, 50.0))
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "last_token_usage": {"input_tokens": 0, "total_tokens": 0},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (None, None))
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "last_token_usage": {"input_tokens": 0, "total_tokens": 80},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (80, 40.0))
        self.manager._handle_json_event(state, {"type": "event_msg", "payload": {"info": {
            "last_token_usage": {},
        }}})
        self.assertEqual((state.context_tokens, state.context_usage_pct), (80, 40.0))

    def test_exec_run_backfills_context_usage_from_private_rollout(self) -> None:
        session_uuid = "01a23b8d-8f28-7050-8f69-fa93c98b121e"
        private_home, _ = mcp_server.codex_catalog.ensure_private_codex_home_with_receipt(self.data_dir, self.codex_home)
        rollout_dir = private_home / "sessions" / "2026" / "12" / "04"
        rollout_dir.mkdir(parents=True, exist_ok=True)
        rollout = rollout_dir / f"rollout-2026-12-04T09-00-00-{session_uuid}.jsonl"
        rollout.write_text(
            "\n".join([
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": None}}),
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                    "model_context_window": 1000000,
                    "last_token_usage": {"input_tokens": 50000, "cached_input_tokens": 10000, "output_tokens": 500, "total_tokens": 50500},
                    "total_token_usage": {"input_tokens": 50000, "output_tokens": 500, "total_tokens": 50500},
                }}}),
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                    "model_context_window": 1000000,
                    "last_token_usage": {"input_tokens": 125000, "cached_input_tokens": 110000, "output_tokens": 1200, "reasoning_output_tokens": 300, "total_tokens": 126200},
                    "total_token_usage": {"input_tokens": 294868, "cached_input_tokens": 269500, "output_tokens": 3000, "total_tokens": 297868},
                }}}),
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": None}}),
            ]) + "\n",
            encoding="utf-8",
        )
        run_id = "rollout-backfill-exec"
        folder = self.manager.runs_dir / run_id
        folder.mkdir(parents=True, exist_ok=True)
        state = self._test_state(run_id)
        state.codex_home_mode = "private"
        state.runtime_codex_home = private_home
        state.output_file = str(folder / "output.json")
        state.log_file = str(folder / "codex.log")
        self.manager._persist_state(state, force=True)
        handoff = json.dumps({
            "status": "done", "summary": "Completed.", "changed_files": [], "verification": [],
            "risks": [], "next_steps": [],
        })
        code = (
            "import json, sys; from pathlib import Path; "
            f"print(json.dumps({{'type': 'thread.started', 'thread_id': {session_uuid!r}}}), flush=True); "
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 294868, 'cached_input_tokens': 269500, 'output_tokens': 3000}}), flush=True); "
            f"Path({str(folder / 'output.json')!r}).write_text({handoff!r}, encoding='utf-8')"
        )
        self.manager._execute_worker(state, [sys.executable, "-c", code], folder / "codex.log", folder / "output.json", 30)
        self.assertEqual(state.status, "done")
        self.assertEqual(state.context_window, 1000000)
        self.assertEqual(state.context_tokens, 125000)
        self.assertEqual(state.context_usage_pct, 12.5)
        self.assertIsNotNone(state.last_turn_usage)
        disk = mcp_server.RunManager(self.data_dir, self.codex_home)._get_summary(run_id)
        self.assertEqual(disk["last_turn_usage_source"], "last_token_usage")
        self.assertEqual((disk["context_tokens"], disk["context_usage_pct"]), (125000, 12.5))

        # Non-private modes must never read rollout files.
        shared_state = self._test_state("rollout-no-shared")
        shared_state.codex_home_mode = "shared"
        shared_state.runtime_codex_home = private_home
        shared_state.session_id = session_uuid
        self.assertFalse(self.manager._backfill_usage_from_private_rollout(shared_state, force=True))
        self.assertIsNone(shared_state.last_turn_usage)

        # Broker telemetry tokenUsage should also populate context_usage_pct.
        broker_summary = {
            "run_id": "broker-usage-1", "backend": "broker", "status": "running", "context_window": None,
            "last_turn_usage": None, "usage": None, "tokens_used": None,
        }
        merged = self.manager._broker_merge(broker_summary, view={
            "run_id": "broker-usage-1", "status": "running", "thread_id": session_uuid, "turn_id": "t1",
            "transport": "attached", "control_seq": 0, "recovery": {"can_steer_live": True, "next_action": "wait"},
            "pending_questions": [],
            "telemetry": {"thread/tokenUsage/updated": {"tokenUsage": {
                "modelContextWindow": 500000,
                "last": {"inputTokens": 50000, "cachedInputTokens": 20000, "outputTokens": 1000, "totalTokens": 51000},
                "total": {"inputTokens": 150000, "cachedInputTokens": 80000, "outputTokens": 4000, "totalTokens": 154000},
            }}},
        })
        self.assertEqual(merged["context_window"], 500000)
        self.assertEqual(merged["context_tokens"], 50000)
        self.assertEqual(merged["context_usage_pct"], 10.0)
        self.assertEqual(merged["last_turn_usage_source"], "last_token_usage")
        self.assertEqual(merged["tokens_used"], 154000)

    def test_live_control_metadata_rendered_in_start_wait_and_status_briefs(self) -> None:
        start_brief = mcp_server.format_start_brief({
            "run_id": "run-live-1",
            "title": "Live Broker Task",
            "model": "axon/deepseek-flash",
            "provider": "custom",
            "effort": "low",
            "mode": "write",
            "can_steer_live": True,
            "active_turn_id": "turn-live-1",
            "control_seq": 0,
        })
        self.assertIn("can_steer_live=true", start_brief)
        self.assertIn("turn_id=turn-live-1", start_brief)
        self.assertIn("control_seq=0", start_brief)

        no_steer_brief = mcp_server.format_start_brief({
            "run_id": "run-exec-1",
            "title": "Exec Task",
            "can_steer_live": False,
        })
        self.assertNotIn("can_steer_live=true", no_steer_brief)

        status_brief = mcp_server.format_wait_or_status_brief({
            "active_runs": 1,
            "max_concurrent_runs": 5,
            "runs": [{
                "run_id": "run-live-2",
                "status": "running",
                "title": "Question Run",
                "model": "axon/deepseek-flash",
                "effort": "low",
                "can_steer_live": True,
                "active_turn_id": "turn-live-2",
                "control_seq": 3,
                "pending_question": {
                    "question_id": "q-arch-1",
                    "turn_id": "turn-live-2",
                    "header": "Storage choice",
                    "question": "Use SQLite or JSONL?",
                    "options": [
                        {"label": "SQLite", "description": "ACID local DB"},
                        {"label": "JSONL", "description": "Append-only log"},
                    ],
                    "is_other": True,
                },
            }],
        }, is_wait=False)
        self.assertIn("live_control: can_steer_live=true | turn_id=turn-live-2 | control_seq=3", status_brief)
        self.assertIn("question_id=q-arch-1", status_brief)
        self.assertIn("Storage choice", status_brief)
        self.assertIn("Use SQLite or JSONL?", status_brief)
        self.assertIn("SQLite (ACID local DB)", status_brief)
        self.assertIn("JSONL (Append-only log)", status_brief)
        self.assertIn("other allowed", status_brief)

        wait_brief = mcp_server.format_wait_or_status_brief({
            "run_id": "run-live-2",
            "status": "running",
            "title": "Steered Run",
            "wait_mode": "single",
            "wait_timed_out": False,
            "wake_reason": "control_changed",
            "can_steer_live": True,
            "active_turn_id": "turn-live-2",
            "control_seq": 4,
            "has_more": True,
            "control_events": {
                "run-live-2": [
                    {"seq": 4, "kind": "steer", "actor": "user", "disposition": "accepted", "reason_code": None, "summary": "steer"},
                ],
            },
        }, is_wait=True)
        self.assertIn("wake_reason=control_changed", wait_brief)
        self.assertIn("live_control: can_steer_live=true | turn_id=turn-live-2 | control_seq=4", wait_brief)
        self.assertIn("control_events (run-live-2):", wait_brief)
        self.assertIn("#4 user/steer:accepted", wait_brief)
        self.assertIn("has_more=true", wait_brief)
        self.assertIn("A human supplemented the active turn.", wait_brief)

        # Compound secret env vars inside pending_question text must be redacted before brief display.
        pq = mcp_server._pending_question({
            "question_id": "q-sec",
            "turn_id": "turn-live-2",
            "header": "Check AWS_SECRET_ACCESS_KEY=supersecret123",
            "question": "Verify AZURE_API_KEY_PRIMARY=azkey999 and MY_TOKEN_VALUE=tok777",
            "options": [{"label": "OK", "description": "Use DB_PASSWORD_PROD=pw888"}],
        })
        self.assertIsNotNone(pq)
        pq_brief = mcp_server.format_wait_or_status_brief({
            "run_id": "run-live-sec",
            "status": "running",
            "pending_question": pq,
        }, is_wait=False)
        for leaked in ("supersecret123", "azkey999", "tok777", "pw888"):
            self.assertNotIn(leaked, pq_brief)

        # reply_codex_task must also emit plain-text start/live-control brief (or concise rejection brief).
        with mock.patch.object(
            self.manager, "reply_run",
            return_value={
                "ok": True, "run_id": "run-reply-2", "title": "Follow-up",
                "model": "axon/deepseek-flash", "provider": "custom", "effort": "low", "mode": "write",
                "can_steer_live": True, "active_turn_id": "turn-reply-2", "control_seq": 1,
            },
        ):
            raw_resp = self._call_tool_raw(299, "reply_codex_task", {"run_id": "run-1", "prompt": "next", "request_id": "req-1"})
            reply_text = raw_resp["result"]["content"][0]["text"]
            self.assertIn("Started Codex task: run-reply-2", reply_text)
            self.assertIn("can_steer_live=true | turn_id=turn-reply-2 | control_seq=1", reply_text)

    def test_round2_reconcile_preserves_legacy_events_and_respects_live_owner_pid(self) -> None:
        dead_cli = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_cli.wait(timeout=5)
        legacy_events = [{"seq": 1, "kind": "commentary", "text": "legacy embedded event"}]
        legacy_path = self._write_lifecycle_state(
            "legacy-embedded", status="running", pid=dead_cli.pid,
            owner_instance_id="old-manager", events=legacy_events, seq=1,
        )
        with self.manager._locked_run_storage():
            reconciled = self.manager._reconcile_dead_persisted_run("legacy-embedded")
        self.assertIsNotNone(reconciled)
        self.assertEqual(reconciled["status"], "error")
        self.assertNotIn("events", reconciled)
        on_disk = json.loads(legacy_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["status"], "error")
        self.assertEqual(on_disk["events"], legacy_events)
        self.assertEqual(on_disk["seq"], 1)

        live_owner_ct = codex_run.get_process_create_time(os.getpid())
        finishing_path = self._write_lifecycle_state(
            "finishing-other-manager", status="running", pid=dead_cli.pid,
            owner_instance_id="other-live-manager",
            owner_pid=os.getpid(), owner_process_create_time=live_owner_ct,
        )
        self.assertEqual(self.manager._get_summary("finishing-other-manager")["status"], "running")
        with self.assertRaisesRegex(ValueError, "Cannot destroy a running task"):
            self.manager.destroy_run("finishing-other-manager")
        self.assertEqual(json.loads(finishing_path.read_text(encoding="utf-8"))["status"], "running")

        dead_owner = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_owner.wait(timeout=5)
        self._write_lifecycle_state(
            "crashed-other-manager", status="running", pid=dead_cli.pid,
            owner_instance_id="dead-manager", owner_pid=dead_owner.pid,
        )
        self.assertEqual(self.manager.destroy_run("crashed-other-manager")["destroyed_ids"], ["crashed-other-manager"])

    def test_round2_evict_destroyed_when_state_missing_but_parent_dir_exists(self) -> None:
        state = self._test_state("orphan-dir", status="done")
        self.manager._persist_state(state, force=True)
        self.manager._runs[state.run_id] = state
        self.manager._get_summary(state.run_id)
        state_path = self.manager._state_path(state.run_id)
        state_path.unlink()
        # Keep the run directory present (e.g., recreated by a concurrent lock file).
        (state_path.parent / ".state.lock").write_text("", encoding="utf-8")
        self.assertTrue(state_path.parent.is_dir())
        with self.assertRaisesRegex(ValueError, "Unknown run_id: orphan-dir"):
            self.manager._get_summary(state.run_id)
        self.assertNotIn(state.run_id, self.manager._runs)
        self.assertNotIn(state.run_id, self.manager._summary_cache)

    def test_retry_worktree_and_clone_contract(self) -> None:
        prompt = "Original editable prompt: " + "long input " * 30
        (self.workdir / "docs").mkdir()
        (self.workdir / "docs" / "design.md").write_text("Design fixture", encoding="utf-8")
        first = self._completed_runtime_run(prompt=prompt, context_files=["docs/design.md"],
                                            acceptance_criteria=["keep full contract"], non_goals=["no unrelated edits"])
        rid = first["run_id"]
        blocked = self._runtime_tool("retry_run", run_id=rid, request_id="non-git")
        self.assertEqual(blocked["reason_code"], "non_git_write_retry_requires_clone")
        self.assertIn("dispatch a new task from the main conversation or enable allow_in_place", blocked["error"])
        clone = self._runtime_tool("get_clone_draft", run_id=rid)["draft"]
        self.assertEqual((clone["prompt"], clone["context_files"], clone["acceptance_criteria"], clone["non_goals"]),
                         (prompt, ["docs/design.md"], ["keep full contract"], ["no unrelated edits"]))
        self.assertEqual(clone["cloned_from_run_id"], rid)
        new = self._runtime_tool("start_user_task", **clone)
        self.assertEqual(new["cloned_from_run_id"], rid)
        in_place = self._runtime_tool("retry_run", run_id=rid, request_id="yes-gitless", allow_in_place=True)
        self.assertEqual((in_place["cwd"], in_place["retry_of_run_id"], in_place["turn_index"]), (str(self.workdir.resolve()), rid, 2))
        self.assertEqual(self._runtime_tool("retry_run", run_id=rid, request_id="yes-gitless", allow_in_place=True)["run_id"],
                         in_place["run_id"])
        self.manager.wait_runs([in_place["run_id"], new["run_id"]], timeout=10)
        records = {entry["run_id"]: entry for entry in mcp_server.codex_telemetry.read_ledger_records(self.data_dir)}
        self.assertEqual(records[in_place["run_id"]]["retry_of_run_id"], rid)
        self.assertEqual(records[new["run_id"]]["cloned_from_run_id"], rid)
        read_only = self._completed_runtime_run(mode="read-only")
        retry_read = self._runtime_tool("retry_run", run_id=read_only["run_id"], request_id="readonly", worktree="ignored")
        self.assertEqual((retry_read["cwd"], retry_read["worktree"]), (str(self.workdir.resolve()), None))
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            return
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base"]):
            result = codex_run.run_git(self.workdir, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        original = self._completed_runtime_run(worktree="original-tree")
        retry = self._runtime_tool("retry_run", run_id=original["run_id"], request_id="git", worktree="new-tree")
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(retry["worktree"]["branch"], "codex/new-tree")
        self.assertNotEqual(retry["cwd"], original["cwd"])
        done = self.manager.wait_runs([retry["run_id"]], timeout=10)
        self.assertNotEqual(done["session_id"], original["session_id"])
        self.assertEqual(self._runtime_tool("list_runs")["groups"][0]["head_run_id"], done["run_id"])

    def test_retry_does_not_reuse_or_fork_a_worktree_on_another_branch(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com",
                                 "commit", "--allow-empty", "-m", "base"]):
            result = codex_run.run_git(self.workdir, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        for mode in ("read-only", "write"):
            with self.subTest(mode=mode):
                root = self._completed_runtime_run(mode=mode, worktree=f"old-{mode}")
                tree = Path(root["cwd"])
                result = codex_run.run_git(tree, ["checkout", "-b", f"other-{mode}"])
                self.assertEqual(result.returncode, 0, result.stderr)
                with mock.patch.object(codex_run, "create_isolated_worktree") as create:
                    reply = self.manager.retry_run(root["run_id"], "retry-tree")
                self.assertEqual(reply["reason_code"], "worktree_missing")
                create.assert_not_called()

    def test_disk_turn_index_must_be_positive_int(self) -> None:
        for index, raw in enumerate((False, 0, -1, "<div>", 2.0, None, 3)):
            run_id = f"20260101-000000-turn{index}"
            path = self.manager._state_path(run_id)
            path.parent.mkdir()
            path.write_text(json.dumps({"status": "done", "turn_index": raw}), encoding="utf-8")
            self.assertEqual(self.manager._get_summary(run_id)["turn_index"], 3 if raw == 3 else 1)

    def test_managed_start_steer_wait_answer_fork_and_interrupt(self):
        from tests.test_runtime_broker import FAKE, eventually, wire
        from runtime_broker import RuntimeBroker, RuntimeBrokerClient, RuntimeBrokerServer
        from sidecar_server import SidecarHTTPServer

        self._init_review_repo()
        broker = RuntimeBroker(self.data_dir)
        with RuntimeBrokerServer(self.data_dir, broker=broker):
            self.manager.broker = RuntimeBrokerClient(self.data_dir)
            actual_launch = broker.start_managed_turn

            def fake_launch(group_id, **kwargs):
                return actual_launch(group_id, **{**kwargs, "cmd": [sys.executable, "-u", "-c", FAKE, str(self.root)]})

            fake_patch = mock.patch.object(broker, "start_managed_turn", side_effect=fake_launch)
            fake_patch.start()
            self.addCleanup(fake_patch.stop)
            def call(name, **args):
                return self.server._call_tool(name, args)["structuredContent"]

            new = {"cwd": str(self.workdir), "mode": "read-only", "prompt": "Inspect this baseline.", "context_files": ["working.txt"]}
            started = call("start_codex_task", **new)
            self.assertTrue(started["can_steer_live"])
            self.assertEqual(started["transport_state"], "attached")
            with SidecarHTTPServer(0, "test-token", self.data_dir, broker=self.manager.broker):
                self.assertTrue(broker.ui_attached)
            self.assertFalse(broker.ui_attached)
            self.assertEqual(broker.get_run(started["run_id"])["status"], "running")
            run, turn, token = started["run_id"], started["active_turn_id"], started["reply_token"]
            base = {"run_id": run, "expected_turn_id": turn, "expected_control_seq": 0, "request_id": "steer-1"}
            denied = call("steer_codex_task", **base, prompt="wrong conversation")
            self.assertEqual(denied["reason_code"], "session_scope_mismatch")
            with self.assertRaisesRegex(ValueError, "either prompt"):
                call("steer_codex_task", **base, answer={"question_id": "q", "answer_text": "x"}, context_files=[])
            response = self.server.handle_request({"jsonrpc": "2.0", "id": 88, "method": "tools/call",
                                                   "params": {"name": "steer_run", "arguments": {**base, "prompt": "spoof"}}})
            self.assertIn("error", response)
            accepted = call("steer_run", **base, prompt="from the human sk-secret-steer-99999999", context_files=["working.txt"])
            self.assertEqual((accepted["actor"], accepted["disposition"]), ("user", "accepted"))
            control = call("get_codex_task_status", run_id=run, after_control_seq={run: 0}, reply_token=token)
            self.assertEqual(control["wake_reason"], "control_changed")
            self.assertEqual(control["control_events"][run][0]["actor"], "user")
            self.assertEqual(control["control_events"][run][0]["run_id"], run)
            self.assertIn("from the human", control["control_events"][run][0].get("prompt_preview", ""))
            self.assertNotIn("sk-secret-steer-99999999", repr(control["control_events"]))
            hidden = call("get_codex_task_status", run_id=run, after_control_seq={run: 0})
            self.assertEqual(hidden["control_events"], {})
            self.assertNotIn("active_turn_id", hidden["runs"][0])

            peer = broker._run(run).client
            peer.request("test/question", {})
            wait = call("wait_codex_task", run_id=run, after_control_seq={run: accepted["control_seq"]}, timeout=2, reply_token=token)
            self.assertEqual(wait["wake_reason"], "question_pending")
            self.assertEqual(wait["pending_question"]["question_id"], "q1")
            answer = {"question_id": "q1", "answer_text": "Use the first option."}
            delivered = call("steer_codex_task", **{**base, "expected_control_seq": wait["control_seq"], "request_id": "answer-1"},
                             answer=answer, reply_token=token)
            self.assertEqual(delivered["disposition"], "accepted")
            final = {"status": "done", "summary": "Managed summary", "changed_files": [], "verification": [], "risks": [], "next_steps": []}
            peer.request("test/complete", {"final": json.dumps(final)})
            terminal = call("wait_codex_task", run_id=run, timeout=2, reply_token=token)
            self.assertEqual(terminal["result"], final)
            self.assertNotIn("wake_reason", terminal)
            self.assertEqual(terminal["reverse_handoff"]["source"], "unknown")
            fork = call("start_codex_task", **new, fork_from_run_id=run, reply_token=token)
            self.assertEqual(fork["forked_from_run_id"], run)
            self.assertEqual(wire(self.root, "thread/fork")[0]["params"]["lastTurnId"], turn)
            stopped = call("stop_codex_task", run_id=fork["run_id"], reply_token=fork["reply_token"])
            self.assertEqual(stopped["status"], "interrupting")
            self.assertEqual(len(wire(self.root, "turn/interrupt")), 1)
            broker._run(fork["run_id"]).client.request("test/complete", {"status": "interrupted"})
            eventually(lambda: broker.get_run(fork["run_id"])["status"] == "cancelled")

    def test_strict_terminal_recovery_and_authorization_on_status_wait_and_panel(self) -> None:
        start = self._runtime_tool("start_codex_task", prompt="STILL_INVESTIGATING", cwd=str(self.workdir), mode="read-only")
        rid, token = start["run_id"], start["reply_token"]
        response = self._call_tool_raw(504, "wait_codex_task", {"run_id": rid, "timeout": 10, "reply_token": token})["result"]
        result = response["structuredContent"]
        self.assertEqual((result["status"], result["exit_code"], result["result"]), ("error", 0, None))
        self.assertEqual(result["diagnostic_output"], "Still investigating.")
        self.assertEqual(result["last_agent_message"], "Still investigating.")
        self.assertEqual(result["handoff_failure_reason"], "missing_structured_handoff")
        self.assertTrue(result["session_id_seen"])
        self.assertTrue(result["can_resume_next_turn"])
        self.assertFalse(result["can_steer_live"])
        self.assertEqual(result["next_action"], "reply")
        self.assertIn("reply_codex_task", response["content"][0]["text"])
        fresh = mcp_server.RunManager(self.data_dir, self.codex_home)
        self.addCleanup(fresh.shutdown)
        self.assertTrue(fresh._get_summary(rid)["can_resume_next_turn"])
        self.assertEqual(fresh._get_summary(rid)["last_agent_message"], "Still investigating.")
        self.assertTrue(next(r for r in fresh.list_runs() if r["run_id"] == rid)["can_resume_next_turn"])
        panel = self._runtime_tool("open_codex_panel", run_id=rid, reply_token=token)
        self.assertTrue(panel["runs"][0]["can_resume_next_turn"])
        unauthorized = self._runtime_tool("get_codex_task_status", run_id=rid)["runs"][0]
        self.assertEqual((unauthorized["session_id"], unauthorized["next_action"], unauthorized["persist_requested"],
                          unauthorized["can_resume_next_turn"], unauthorized["expires_at"],
                          unauthorized.get("last_agent_message")), (None, "none", None, False, None, None))
        denied = self._runtime_tool("reply_codex_task", run_id=rid, prompt="Continue", request_id="denied")
        self.assertEqual((denied["next_action"], denied["session_id_seen"], denied["thread_group_id"]), ("none", False, None))
        reply = self._runtime_tool("reply_codex_task", run_id=rid, prompt="Continue", request_id="resume", reply_token=token)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["session_id"], result["session_id"])
        self.assertEqual(reply["next_action"], "wait")
        self.assertFalse(reply["can_resume_next_turn"])
        self.assertEqual(self.manager.wait_runs([reply["run_id"]], timeout=10)["status"], "done")
        self.assertFalse(fresh._get_summary(rid)["can_resume_next_turn"])

    def test_forward_batches_and_observed_worktree_artifact(self) -> None:
        oid = self._init_review_repo()
        image = self.workdir / "diagram.png"
        first_bytes = b"\x89PNG\r\n\x1a\noriginal"
        image.write_bytes(first_bytes)
        reference = self.root / "reference.md"
        reference.write_text("trusted registration, untrusted reference contents", encoding="utf-8")
        self.manager.artifact_registry["reference"] = reference
        start = self._runtime_tool("start_codex_task", prompt="WRITE_WORKTREE_OUTPUT", cwd=str(self.workdir),
                                   worktree="observed-tree", images=[image.name], context_files=["artifact:reference"])
        rid = start["run_id"]
        result = self.manager.wait_runs([rid], timeout=10)
        self.assertEqual(result["worktree"]["base_oid"], oid)
        reverse = result["reverse_handoff"]
        self.assertEqual((reverse["source"], reverse["artifact_ref"], reverse["truncated"]),
                         ("observed_git", "artifacts/diff.patch", False))
        self.assertEqual(set(reverse["observed_files"]), {"working.txt", "untracked.txt"})
        root_dir = self.manager.runs_dir / rid
        patch = (root_dir / reverse["artifact_ref"]).read_text(encoding="utf-8")
        self.assertIn("tracked edit", patch)
        self.assertIn("untracked.txt", patch)
        self.assertIn("artifact_ref=artifacts/diff.patch", mcp_server.format_wait_or_status_brief(result))
        self.assertIn("untrusted reference contents", (root_dir / "prompt.txt").read_text(encoding="utf-8"))
        followup_image = Path(start["cwd"]) / image.name
        next_bytes = b"\x89PNG\r\n\x1a\nnew contents"
        followup_image.write_bytes(next_bytes)
        followup = self._runtime_tool("reply_codex_task", run_id=rid, request_id="batch2", reply_token=start["reply_token"],
                                      prompt="Inspect second batch", images=[image.name])
        self.assertTrue(followup["ok"], followup)
        self.assertEqual((followup["handoff_batch_seq"], followup["handoff_run_bytes"]), (2, len(first_bytes) + len(next_bytes)))
        self.assertEqual((root_dir / "handoff" / "001" / "img_01.png").read_bytes(), first_bytes)
        next_dir = self.manager.runs_dir / followup["run_id"]
        self.assertEqual((next_dir / "handoff" / "002" / "img_01.png").read_bytes(), next_bytes)
        self.assertEqual(self.manager.wait_runs([followup["run_id"]], timeout=10)["status"], "done")

    def test_private_home_prune_keeps_failed_cleanup_references_for_retry(self) -> None:
        now = time.time()
        older = now - 25 * 3600
        home_id = "relay-fixture"
        home, _ = mcp_server.codex_catalog.ensure_private_codex_home_with_receipt(
            self.data_dir, self.codex_home, home_id=home_id,
        )
        sessions = home / "sessions"
        sessions.mkdir()
        ids = ("01234567-89ab-cdef-0123-456789abcdef", "11111111-aaaa-bbbb-cccc-0123456789ab")
        rollouts = []
        for run_id, sid in zip(("first-turn", "second-turn"), ids):
            self._write_lifecycle_state(run_id, status="done", finished_at=older, started_at=older - 1,
                                        persist=True, codex_home_mode="private", home_id=home_id, session_id=sid)
            path = sessions / f"rollout-{sid}.jsonl"
            path.write_text("fixture", encoding="utf-8")
            rollouts.append(path)
        self.manager._write_groups({"expired-group": {"turns": ["first-turn", "second-turn"],
            "head_run_id": "second-turn", "status": "done", "session_id": ids[-1], "home_id": home_id,
            "codex_home_mode": "private", "finished_at": older}})
        with mock.patch.object(mcp_server.codex_telemetry, "_unlink_verified_rollout",
                               side_effect=PermissionError("locked rollout")):
            with self.assertLogs(mcp_server.__name__, level="WARNING"):
                self.manager._maybe_prune_expired(force=True)
        self.assertEqual(len(self.manager.last_private_home_prune["errors"]), 2)
        self.assertIn("expired-group", self.manager._read_groups())
        self.assertTrue(all(path.is_file() for path in rollouts))
        self.manager._maybe_prune_expired(force=True)
        pruned = self.manager.last_private_home_prune["pruned_sessions"]
        self.assertEqual({(item["home_id"], item["session_id"]) for item in pruned}, {(home_id, sid) for sid in ids})
        self.assertFalse(any(path.exists() for path in rollouts))
        self.assertEqual(self.manager._read_groups(), {})

    def test_list_runs_skips_git_and_policy_checks_for_closed_and_other_session_runs(self) -> None:
        now = time.time()
        resolved_workdir = self.workdir.resolve()
        groups: dict[str, dict[str, object]] = {}
        entries = [
            ("run-target-open", "conv-target", False),
            ("run-other-open", "conv-other", False),
            ("run-target-closed", "conv-target", True),
            ("run-other-closed", "conv-other", True),
        ]
        for idx, (rid, sid, closed) in enumerate(entries):
            session_uuid = f"01960f50-5e72-7000-8000-{idx:012d}"
            self._write_lifecycle_state(
                rid, status="done", started_at=now - idx * 10, finished_at=now - idx * 10 + 1,
                parent_session_id=sid, parent_session_title=sid, persist=True, persist_effective=True,
                codex_home_mode="private", home_id="default", session_id=session_uuid, closed=closed,
            )
            (self.manager.runs_dir / rid / "launch-spec.json").write_text(json.dumps({
                "version": 1, "run_id": rid, "thread_group_id": rid, "origin": "agent",
                "mode": "write", "config_mode": "isolated", "cwd": str(resolved_workdir),
                "persist": True, "persist_requested": True, "persist_effective": True,
                "codex_home_mode": "private", "home_id": "default", "codex_home_path": str(self.codex_home),
                "raw": False, "search": False, "add_dir": [], "timeout_sec": 0,
                "role": "Worker", "title": rid, "worktree": {"path": str(resolved_workdir), "branch": "main", "base_repo": str(resolved_workdir)},
                "contract": {"prompt": "test", "cwd": str(resolved_workdir), "mode": "write"},
                "effective": {"model": "demo", "effort": "medium"}, "policy_fingerprint": f"fp-{rid}",
            }), encoding="utf-8")
            groups[rid] = {
                "thread_group_id": rid, "head_run_id": rid, "turns": [rid], "session_id": session_uuid,
                "parent_session_id": sid, "parent_session_title": sid, "origin": "agent",
                "closed": closed, "closed_at": (now - 5) if closed else None, "closed_by": "user" if closed else None,
                "pinned": False, "pinned_at": None, "status": "done", "persist": True,
                "persist_effective": True, "codex_home_mode": "private", "home_id": "default",
                "codex_home_path": str(self.codex_home),
            }
        self.manager._write_groups(groups)
        self.manager._last_prune_ts = time.time()

        checked_worktrees: list[str] = []
        checked_policies: list[str] = []

        def fake_wt(spec, *, use_cache=True):
            checked_worktrees.append(spec["run_id"])
            return True

        def fake_policy(spec, group, *, use_cache=True):
            checked_policies.append(spec["run_id"])
            return True

        with (
            mock.patch.object(self.manager, "_worktree_intact", side_effect=fake_wt),
            mock.patch.object(self.manager, "_current_policy_matches", side_effect=fake_policy),
        ):
            payload = self._runtime_tool("list_runs", parent_session_id="conv-target")
        self.assertEqual([r["run_id"] for r in payload["runs"]], ["run-target-open"])
        self.assertEqual(checked_worktrees, ["run-target-open"])
        self.assertEqual(checked_policies, ["run-target-open"])

        # Real _worktree_intact cache avoids repeating git subprocesses on hot switches.
        fake_git = mock.Mock(returncode=0, stdout="refs/heads/main\n")
        fake_common = mock.Mock(returncode=0, stdout=str(self.workdir / ".git") + "\n")
        with mock.patch.object(mcp_server.codex_run, "run_git", side_effect=[fake_git, fake_common, fake_common]) as git_mock:
            spec = json.loads((self.manager.runs_dir / "run-target-open" / "launch-spec.json").read_text(encoding="utf-8"))
            self.assertTrue(self.manager._worktree_intact(spec))
            self.assertTrue(self.manager._worktree_intact(spec))
            self.assertEqual(git_mock.call_count, 3)

    def test_maybe_prune_expired_non_forced_runs_asynchronously(self) -> None:
        started = threading.Event()
        release = threading.Event()
        orig = mcp_server.codex_telemetry.prune_expired_runs

        def slow_prune(*args, **kwargs):
            started.set()
            release.wait(timeout=2.0)
            return orig(*args, **kwargs)

        import run_lifecycle
        self.manager._last_prune_ts = 0.0
        with run_lifecycle._PRUNE_STATE_LOCK:
            run_lifecycle._LAST_PRUNE_BY_DIR.pop(
                run_lifecycle._prune_dir_key(self.data_dir), None,
            )
        with mock.patch.object(mcp_server.codex_telemetry, "prune_expired_runs", side_effect=slow_prune):
            t0 = time.perf_counter()
            self.manager._maybe_prune_expired(force=False)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 150.0)
            self.assertTrue(started.wait(timeout=2.0))
            release.set()
            prune_thread = self.manager._prune_thread
            if prune_thread is not None:
                prune_thread.join(timeout=2.0)

    def test_send_followup_marks_user_turn_origin_accepts_plain_text_and_preserves_agent_turn3(self) -> None:
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-followup"}):
            turn1 = self._completed_runtime_run(mode="read-only", prompt="Initial agent analysis")
            self.assertEqual(turn1["origin"], "agent")
            self.assertEqual(turn1["turn_origin"], "agent")
            self.assertFalse(turn1["raw"])

            # Turn 2: human send_followup with plain-text model reply (STILL_INVESTIGATING -> non-JSON text).
            turn2 = self._runtime_tool("send_followup", run_id=turn1["run_id"],
                                       prompt="STILL_INVESTIGATING 请直接用自然语言告诉我排查结论")
            self.assertTrue(turn2["ok"], turn2)
            self.assertEqual(turn2["origin"], "agent")
            self.assertEqual(turn2["turn_origin"], "user")
            self.assertTrue(turn2["raw"])
            done2 = self.manager.wait_runs([turn2["run_id"]], timeout=10)
            self.assertEqual(done2["status"], "done", done2)
            self.assertIsNone(done2.get("handoff_failure_reason"))
            self.assertEqual(done2["result"], "Still investigating.")
            self.assertEqual(done2["origin"], "agent")
            self.assertEqual(done2["turn_origin"], "user")
            argv2 = json.loads(Path(done2["output_file"]).with_name("worker-argv.json").read_text(encoding="utf-8"))
            self.assertNotIn("--output-schema", argv2["args"])

            # Turn 3: human send_followup where model still replies with valid JSON handoff -> decoded cleanly.
            turn3 = self._runtime_tool("send_followup", run_id=done2["run_id"], prompt="再帮我确认一下结果")
            self.assertTrue(turn3["ok"], turn3)
            done3 = self.manager.wait_runs([turn3["run_id"]], timeout=10)
            self.assertEqual(done3["status"], "done", done3)
            self.assertIsInstance(done3["result"], dict)
            self.assertEqual(done3["turn_origin"], "user")

            # Turn 4: main agent resumes via reply_codex_task -> policy fingerprint still matches, strict schema restored.
            turn4 = self._runtime_tool("reply_codex_task", run_id=done3["run_id"],
                                       prompt="Continue structured agent task", request_id="agent-turn-4")
            self.assertTrue(turn4["ok"], turn4)
            self.assertEqual(turn4["origin"], "agent")
            self.assertEqual(turn4["turn_origin"], "agent")
            self.assertFalse(turn4["raw"])
            done4 = self.manager.wait_runs([turn4["run_id"]], timeout=10)
            self.assertEqual(done4["status"], "done", done4)
            argv4 = json.loads(Path(done4["output_file"]).with_name("worker-argv.json").read_text(encoding="utf-8"))
            self.assertIn("--output-schema", argv4["args"])


if __name__ == "__main__":
    unittest.main()
