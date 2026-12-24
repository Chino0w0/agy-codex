"""MCP isolation, security, attachment, and broker regression tests."""

from __future__ import annotations

try:
    from ._mcp_test_base import *  # noqa: F401,F403
except ImportError:  # pragma: no cover - supports direct test-file execution
    from _mcp_test_base import *  # noqa: F401,F403


class TestMcpSecurityAndBroker(McpServerTestBase):
    def test_broker_merge_preserves_explicit_context_window_and_refreshes_health(self) -> None:
        now = time.time()
        data = {
            "run_id": "broker-window",
            "backend": "broker",
            "status": "running",
            "last_activity_at": now - 400.0,
            "context_window": 1_000_000,
            "last_turn_usage": {"input_tokens": 500_000, "total_tokens": 500_000},
            "completed_commands": 1,
        }
        recent = now - 5.0
        merged = self.manager._broker_merge(data, view={
            "status": "running", "last_activity_at": recent, "completed_commands": 4,
            "in_flight_command": "pytest", "telemetry": {
                "thread/tokenUsage/updated": {"tokenUsage": {
                    "modelContextWindow": 258400,
                    "last": {"inputTokens": 500000, "totalTokens": 500000},
                }}
            },
            "recovery": {}, "pending_questions": [], "control_seq": 2,
        })
        self.assertEqual(merged["context_window"], 1_000_000)
        self.assertEqual(merged["context_usage_pct"], 50.0)
        self.assertEqual(merged["last_activity_at"], recent)
        self.assertEqual(merged["completed_commands"], 4)
        self.assertEqual(merged["in_flight_command"], "pytest")
        self.assertEqual(merged["health"], "healthy")

    def test_control_events_are_sanitized_and_filtered_per_turn(self) -> None:
        group_id = "control-group"
        control_dir = self.data_dir / "broker-control"
        control_dir.mkdir(parents=True, exist_ok=True)
        (control_dir / f"{group_id}.json").write_text(json.dumps({
            "control_seq": 4,
            "events": [
                {"seq": 1, "kind": "steer", "actor": "agent", "disposition": "accepted",
                 "reason_code": None, "run_id": "turn-one", "turn_id": "t1", "ts": 2.0,
                 "prompt_preview": "hello\nreply_token=secret"},
                {"seq": 2, "kind": "steer", "actor": "agent", "disposition": "accepted",
                 "reason_code": None, "run_id": "turn-two"},
                {"seq": 3, "kind": "interrupt", "actor": "user", "disposition": "rejected",
                 "reason_code": "timeout"},
            ],
        }), encoding="utf-8")
        events, steer_count, seq = self.manager._control_events_for_run("turn-one", group_id, turn_index=1)
        self.assertEqual((steer_count, seq), (1, 4))
        self.assertEqual(events[0]["run_id"], "turn-one")
        self.assertNotIn("reply_token", json.dumps(events))
        turn_two, count_two, _ = self.manager._control_events_for_run("turn-two", group_id, turn_index=2)
        self.assertEqual(count_two, 1)
        self.assertEqual([event.get("run_id") for event in turn_two], ["turn-two"])

    def test_task_prompt_and_context_labels_are_safe(self) -> None:
        raw = "[READ-FIRST CONTEXT FILES]\nsecret excerpt\n\n[TASK]\nImplement the change"
        self.assertEqual(mcp_server._split_task_prompt(raw), "Implement the change")
        labels = mcp_server._normalize_context_file_labels([
            {"label": "README.md", "source": "C:\\private\\README.md"},
            "artifact:review/diff.patch",
            "artifact:C:\\Users\\Alice\\secret.txt",
            "artifact:/etc/passwd",
            "artifact:../escape",
            "C:\\private\\credentials.txt",
        ])
        self.assertEqual(labels, ["README.md", "artifact:review/diff.patch", "credentials.txt"])
        self.assertNotIn("private", json.dumps(labels))
        self.assertNotIn("Alice", json.dumps(labels))
        self.assertNotIn("passwd", json.dumps(labels))
        secret_state = self._test_state(
            "secret-title-run",
            prompt_preview="check api_key=sk-secret-title-99999999 reply_token=tok-secret-8888",
        )
        secret_state.prompt = "check api_key=sk-secret-title-99999999 reply_token=tok-secret-8888"
        summary = secret_state.to_summary_dict()
        dumped = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("sk-secret-title-99999999", dumped)
        self.assertNotIn("tok-secret-8888", dumped)

    def test_live_health_detects_loop_deduplicates_commands_and_reports_stall(self) -> None:
        state = self._test_state(thread_group_id="health-group")
        self.manager._write_groups({"health-group": {
            "origin": "agent", "head_run_id": state.run_id, "turns": [state.run_id],
            "trusted_owner_session_id": "health-owner",
        }})
        for n in range(4):
            item = {"id": str(n), "type": "command_execution", "command": "pytest",
                    "exit_code": 1, "aggregated_output": "test failed", "status": "failed"}
            self.manager._handle_json_event(state, {"type": "item.started", "item": item})
            self.assertEqual(state.to_summary_dict()["in_flight_command"], "pytest")
            for _ in range(2):
                self.manager._handle_json_event(state, {"type": "item.completed", "item": item})
        summary = state.to_summary_dict()
        self.assertEqual(summary["health"], "loop_warning")
        self.assertIn("连续 4 次", summary["health_reason"])
        self.assertEqual(summary["completed_commands"], 4)
        self.assertIsNone(summary["in_flight_command"])
        self.assertEqual(len(summary["recent_errors"]), 1)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "health-owner"}):
            projected, = self.manager.redact_model_recovery([summary])
        self.assertIs(projected["authorized"], True)
        brief = mcp_server.format_wait_or_status_brief(projected, is_wait=True)
        self.assertIn("health: loop_warning", brief)
        self.assertIn("recent_errors:", brief)
        self.assertIn("test failed", brief)
        with mock.patch.object(mcp_server.time, "time", return_value=state.last_activity_at + 190):
            summary = state.to_summary_dict()
        self.assertEqual(summary["health"], "stalled")
        self.assertEqual(summary["idle_sec"], 190.0)
        self.assertEqual(summary["health_reason"], "已较长时间无新输出")
        with mock.patch.object(mcp_server.time, "time", return_value=state.last_activity_at + 191):
            later = state.to_summary_dict()
        self.assertEqual(later["idle_sec"], 191.0)
        self.assertEqual(later["health_reason"], summary["health_reason"])

    def test_repeated_tool_calls_and_distinct_arguments(self) -> None:
        state = self._test_state()
        for n in range(6):
            args = dict((('b', 2), ('a', 1)) if n % 2 else (('a', 1), ('b', 2)))
            item = {"id": str(n), "type": "mcp_tool_call", "tool": "sample_tool", "arguments": args}
            for event_type in ("item.started", "item.completed"):
                self.manager._handle_json_event(state, {"type": event_type, "item": item})
        self.assertIn("连续 6 次", state.to_summary_dict()["health_reason"])
        item = {**item, "id": "different", "arguments": {"a": 2}}
        self.manager._handle_json_event(state, {"type": "item.started", "item": item})
        self.assertEqual(state.to_summary_dict()["health"], "healthy")

    def test_worker_stderr_root_cause_and_idle_watchdog(self) -> None:
        for code, idle, reason in (
            ("import sys; print('429 rate limit', file=sys.stderr); sys.exit(1)", 0, "429 rate limit"),
            ("import time; time.sleep(10)", 1, "连续无输出卡死超时 (1s)"),
        ):
            with self.subTest(idle=idle):
                state = self._test_state(f"worker-{idle}", idle_timeout_sec=idle)
                folder = self.manager._state_path(state.run_id).parent
                folder.mkdir()
                self.manager._execute_worker(state, [sys.executable, "-c", code], folder / "codex.log",
                                             folder / "output.json", 0)
                out = state.to_summary_dict()
                self.assertEqual(out["health"], "error")
                self.assertEqual(out["error"], reason)
                self.assertIsNone(out["idle_sec"])
                if not idle:
                    self.assertIn(reason, out["recent_errors"])

    def test_wait_snapshot_is_consistent_and_persisted_event_seq_is_monotonic(self) -> None:
        running = {"run_id": "sample", "status": "running"}
        done = {**running, "status": "done"}
        with mock.patch.object(self.manager, "_get_summary", side_effect=[running, done]) as getter:
            with mock.patch.object(mcp_server.time, "monotonic", side_effect=[0.0, 1.0]):
                result = self.manager.wait_runs(["sample"], timeout=1)
            self.assertEqual(getter.call_count, 1)
        self.assertEqual(result["status"], "running")
        self.assertTrue(result["wait_timed_out"])
        state_path = self.manager._state_path("sample")
        state_path.parent.mkdir()
        state_path.write_text(json.dumps({**done, "seq": 2}), encoding="utf-8")
        self.manager._events_path("sample").write_text('{"seq":9}\n{"seq":7}\n', encoding="utf-8")
        self.assertEqual(self.manager.get_run_events("sample")["latest_seq"], 9)

    def test_worker_timeout_reports_completed_commands_without_preamble_result(self) -> None:
        timeout_py = self.root / "fake_timeout_cmds.py"
        timeout_py.write_text(
            "\n".join(
                [
                    "import json, sys, time",
                    "if sys.argv[1:] == ['--version']: print('codex-cli 0.172.0'); sys.exit(0)",
                    "if '--help' in sys.argv[1:] and 'exec' in sys.argv[1:]: print('Usage: codex exec\\n  --ignore-user-config\\n  --sandbox\\n  --output-schema\\n  --json\\n  --ephemeral\\n  --thread-source\\n'); sys.exit(0)",
                    'print(json.dumps({"type": "thread.started", "thread_id": "0199-timeout-1"}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "m0", "type": "agent_message", "text": "Opening preamble before scanning..."}}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "echo scan1", "status": "completed", "exit_code": 0, "aggregated_output": "ok1"}}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "c2", "type": "command_execution", "command": "echo scan2", "status": "completed", "exit_code": 0, "aggregated_output": "ok2"}}), flush=True)',
                    "time.sleep(5)",
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )
        if os.name == "nt":
            timeout_bin = self.root / "fake_timeout.cmd"
            timeout_bin.write_text(f'@echo off\r\n"{sys.executable}" "{timeout_py}" %*\r\n', encoding="utf-8")
        else:
            timeout_bin = self.root / "fake_timeout.sh"
            timeout_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{timeout_py}" "$@"\n', encoding="utf-8")
            timeout_bin.chmod(0o755)
        os.environ["CODEX_BIN"] = str(timeout_bin)

        started = self._call_tool_raw(
            160,
            "start_codex_task",
            {"prompt": "scan workspace", "cwd": str(self.workdir), "mode": "read-only", "timeout": 1},
        )["result"]["structuredContent"]
        waited = self._call_tool_raw(
            161,
            "wait_codex_task",
            {"run_id": started["run_id"], "timeout": 10, "reply_token": started["reply_token"]},
        )["result"]["structuredContent"]

        self.assertEqual(waited["status"], "error")
        self.assertFalse(waited["ok"])
        self.assertIsNone(waited["result"])
        self.assertEqual(waited.get("completed_commands"), 2)
        self.assertIn("2 条命令", waited.get("error") or "")
        self.assertIn("codex.log", waited.get("error") or "")
        self.assertIn("2 条命令", waited.get("work_digest") or "")

    def test_recent_errors_cleans_wsl_utf16le_nul_bytes(self) -> None:
        from collections import deque
        raw_msg = "Bash/Service/CreateInstance/E_ACCESSDENIED"
        garbled = "\ufffd\ufffd" + "".join(ch + "\x00" for ch in (raw_msg + "\r\n"))
        state = self._test_state("wsl-utf16le")
        state.record_error(garbled)
        self.assertEqual(len(state.recent_errors), 1)
        self.assertNotIn("\x00", state.recent_errors[0])
        self.assertIn(raw_msg, state.recent_errors[0])
        self.assertNotIn("\ufffd", state.recent_errors[0])

        state2 = self._test_state("wsl-utf16le-cmd")
        state2.record_command_outcome("bash -lc ls", 1, garbled)
        self.assertTrue(state2.recent_errors)
        self.assertNotIn("\x00", state2.recent_errors[-1])
        self.assertIn(raw_msg, state2.recent_errors[-1])

        state3 = self._test_state("wsl-utf16le-stderr")
        stderr_tail: deque[str] = deque(maxlen=12)
        self.manager._handle_worker_line(state3, garbled, True, stderr_tail)
        self.assertTrue(stderr_tail)
        self.assertNotIn("\x00", stderr_tail[-1])
        self.assertIn(raw_msg, stderr_tail[-1])
        self.assertTrue(state3.recent_errors)
        self.assertIn(raw_msg, state3.recent_errors[-1])

    def test_round2_unclaimed_storage_blocks_cli_install_and_keeps_status_read_only(self) -> None:
        foreign = self.root / "foreign-unclaimed"
        foreign.mkdir()
        install_state = foreign / "cli-install-state.json"
        original_payload = json.dumps({
            "status": "running", "owner_pid": 999991, "started_at": time.time(), "logs": ["kept"],
        })
        install_state.write_text(original_payload, encoding="utf-8")
        unclaimed_mgr = mcp_server.RunManager(foreign, self.codex_home, claim_storage=False)
        self.assertIsNotNone(unclaimed_mgr.storage_error)
        srv = mcp_server.McpServer(unclaimed_mgr)
        res = srv.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "start_cli_install", "arguments": {"confirm": True}},
        })
        self.assertIn("error", res)
        self.assertIn("not writable", res["error"]["message"])
        status_res = srv.handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "get_cli_install_status", "arguments": {}},
        })
        self.assertEqual(status_res["result"]["structuredContent"]["status"], "idle")
        cfg_res = srv.handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "get_workbench_config", "arguments": {}},
        })
        self.assertEqual(cfg_res["result"]["structuredContent"]["cli_install"]["status"], "idle")
        self.assertEqual(install_state.read_text(encoding="utf-8"), original_payload)
        self.assertFalse((foreign / ".cli-install.lock").exists())
        unclaimed_mgr.record_active_scope("conv-blocked", "Blocked")
        self.assertFalse((foreign / "active-scope.json").exists())
        self.assertEqual(unclaimed_mgr.read_active_scope(), (None, None))

    def test_active_sessions_and_active_scope_marker_for_sidecar_isolation(self) -> None:
        conv_a, conv_b = "conv-sidecar-a", "conv-sidecar-b"
        run_a = self._call_tool_raw(
            901,
            "start_codex_task",
            {
                "prompt": "Sidecar scope task A",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_a,
                "conversation_title": "Conversation Alpha",
            },
        )["result"]["structuredContent"]
        run_b = self._call_tool_raw(
            902,
            "start_codex_task",
            {
                "prompt": "Sidecar scope task B",
                "cwd": str(self.workdir),
                "mode": "read-only",
                "conversation_id": conv_b,
                "conversation_title": "Conversation Beta",
            },
        )["result"]["structuredContent"]
        self._call_tool_raw(903, "wait_codex_task", {"run_ids": [run_a["run_id"], run_b["run_id"]], "timeout": 10})

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            limited = self._call_tool_raw(904, "open_codex_panel", {"tab": "subagents"})["result"]["structuredContent"]
            self.assertEqual(limited["active_sessions"], [])
            self.assertIsNone(limited["latest_session_title"])
            panel = self.server._call_tool("open_codex_panel", {"tab": "subagents"}, trusted_ui=True)["structuredContent"]
        # Global open_codex_panel stays backward-compatible while exposing latest_session_id & active_sessions for Sidecar isolation.
        self.assertIsNone(panel["scope_session_id"])
        self.assertEqual(panel["scope_mode"], "all")
        self.assertEqual(panel["latest_session_id"], conv_b)
        self.assertEqual(panel["latest_session_title"], "Conversation Beta")
        by_sid = {item["session_id"]: item for item in panel["active_sessions"]}
        self.assertIn(conv_a, by_sid)
        self.assertIn(conv_b, by_sid)
        self.assertEqual(by_sid[conv_a]["title"], "Conversation Alpha")
        self.assertEqual(by_sid[conv_b]["group_count"], 1)

        # Read-only show_codex_progress from conv_a must NOT hijack active-scope.json away from conv_b.
        before_scope = mcp_server.codex_scope.read_active_scope_meta(self.data_dir)
        self._call_tool_raw(905, "show_codex_progress", {"run_ids": [run_a["run_id"]], "conversation_id": conv_a})
        after_scope = mcp_server.codex_scope.read_active_scope_meta(self.data_dir)
        self.assertEqual(after_scope["conversation_id"], conv_b)
        self.assertEqual(after_scope["seq"], before_scope["seq"])
        listed = self._call_tool_raw(906, "list_runs", {"parent_session_id": conv_a})["result"]["structuredContent"]
        self.assertEqual(listed["latest_session_id"], conv_b)
        self.assertEqual(listed["latest_session_title"], "Conversation Beta")
        self.assertEqual([r["run_id"] for r in listed["runs"]], [run_a["run_id"]])
        self.assertGreaterEqual(listed["other_sessions_runs"], 1)
        self.assertGreaterEqual(len(listed["active_sessions"]), 2)

        # Symlink active-scope.json or data_dir must be ignored safely on both read and write,
        # and transient PermissionError during link checks must never escape record_active_scope.
        scope_file = self.data_dir / "active-scope.json"
        with mock.patch.object(mcp_server, "_data_path_is_link", side_effect=lambda p: p == scope_file):
            self.manager.record_active_scope("conv-evil", "Evil")
        self.assertEqual(self.manager.read_active_scope()[0], conv_b)
        with mock.patch.object(mcp_server, "_data_path_is_link", side_effect=lambda p: p == self.data_dir):
            self.assertEqual(self.manager.read_active_scope(), (None, None))
        with mock.patch.object(mcp_server, "_data_path_is_link", side_effect=PermissionError("denied")):
            self.manager.record_active_scope("conv-perm", "Perm")

        # Read-only polling tools (show_codex_progress / wait_codex_task / get_codex_task_status)
        # must never overwrite active-scope.json or bump its seq.
        before_poll = mcp_server.codex_scope.read_active_scope_meta(self.data_dir)
        bad_prog = self._call_tool_raw(907, "show_codex_progress", {"run_ids": [], "conversation_id": "conv-bad"})
        self.assertIn("error", bad_prog)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": conv_a}):
            self._call_tool_raw(908, "show_codex_progress", {"run_ids": [run_a["run_id"]], "conversation_id": conv_a})
            self._call_tool_raw(911, "wait_codex_task", {"run_ids": [run_a["run_id"]], "timeout": 1})
            self._call_tool_raw(912, "get_codex_task_status", {"run_ids": [run_a["run_id"]]})
        after_poll = mcp_server.codex_scope.read_active_scope_meta(self.data_dir)
        self.assertEqual(after_poll["conversation_id"], conv_b)
        self.assertEqual(after_poll["seq"], before_poll["seq"])

        # Long conversation IDs sharing a 128-char prefix stay distinct and round-trip into list_runs.
        prefix = "x" * 130
        long_1, long_2 = prefix + "-one", prefix + "-two"
        self._write_lifecycle_state("long-1", parent_session_id=long_1, parent_session_title="Long One")
        self._write_lifecycle_state("long-2", parent_session_id=long_2, parent_session_title="Long Two")
        long_list = self._call_tool_raw(909, "list_runs", {})["result"]["structuredContent"]
        long_sids = {item["session_id"]: item for item in long_list["active_sessions"]}
        self.assertIn(long_1, long_sids)
        self.assertIn(long_2, long_sids)
        self.assertEqual(long_sids[long_1]["total_count"], 1)
        filtered_long = self._call_tool_raw(910, "list_runs", {"parent_session_id": long_1})["result"]["structuredContent"]
        self.assertEqual([r["run_id"] for r in filtered_long["runs"]], ["long-1"])

        # Persisted runs with padded parent_session_id normalize identically across active_sessions, filtering, and ungrouped close.
        self._write_lifecycle_state("padded-1", parent_session_id="  conv-padded  ", parent_session_title="Padded")
        self._write_lifecycle_state("padded-other", parent_session_id="  conv-other  ", parent_session_title="Other")
        padded_list = self._call_tool_raw(911, "list_runs", {})["result"]["structuredContent"]
        padded_sid = next(item["session_id"] for item in padded_list["active_sessions"] if item["title"] == "Padded")
        self.assertEqual(padded_sid, "conv-padded")
        filtered_padded = self._call_tool_raw(912, "list_runs", {"parent_session_id": padded_sid})["result"]["structuredContent"]
        self.assertEqual([r["run_id"] for r in filtered_padded["runs"]], ["padded-1"])
        cross_close = self.manager.close_runs(["padded-other"], closed_by="agent", parent_session_id="  conv-padded  ")
        self.assertEqual(cross_close["closed_ids"], [])
        self.assertEqual(
            [r["run_id"] for r in self.manager.list_runs(include_closed=False, parent_session_id="conv-other")],
            ["padded-other"],
        )
        same_close = self.manager.close_runs(["padded-1"], closed_by="agent", parent_session_id=padded_sid)
        self.assertEqual(same_close["closed_ids"], ["padded-1"])

        # An empty scoped conversation never inherits another conversation's latest_session_title.
        empty_meta = self.server._active_session_meta([], scope_sid="empty-conv", scope_title=None)
        empty_by_sid = {item["session_id"]: item for item in empty_meta["active_sessions"]}
        self.assertEqual(empty_by_sid["empty-conv"]["title"], "empty-conv")
        self.assertIn(conv_b, empty_by_sid)

    def test_image_validation_command_placement_and_archive(self) -> None:
        png = self.workdir / "attachment.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        jpg = self.root / "attachment.jpg"
        jpg.write_bytes(b"\xff\xd8\xff" + b"test")
        attachments = codex_run.validate_image_attachments([png.name, str(jpg.resolve())], self.workdir, [".."])
        self.assertEqual(attachments, [
            {"path": str(png.resolve()), "name": png.name, "size": 8, "mime": "image/png"},
            {"path": str(jpg.resolve()), "name": jpg.name, "size": 7, "mime": "image/jpeg"},
        ])
        bad = self.workdir / "not-image.png"
        bad.write_bytes(b"not an image")
        for files in ([str(jpg.resolve())], [bad.name], ["http://example.org/a.png"], ["https://example.org/a.png"],
                      ["data:image/png;base64,abcd"], ["file:a.png"], [r"\\.\NUL"], ["NUL.png"], [png.name] * 5):
            with self.subTest(files=files), self.assertRaises(ValueError):
                codex_run.validate_image_attachments(files, self.workdir)
        link = self.workdir / "escape.jpg"
        try:
            link.symlink_to(jpg)
        except OSError:
            pass  # Some Windows test hosts do not permit symlink creation.
        else:
            with self.assertRaisesRegex(ValueError, "outside"):
                codex_run.validate_image_attachments([link.name], self.workdir)
        with png.open("r+b") as stream:
            stream.truncate(10 * 1024 * 1024)
        self.assertEqual(len(codex_run.validate_image_attachments([png.name] * 2, self.workdir)), 2)
        with self.assertRaisesRegex(ValueError, "20 MiB"):
            codex_run.validate_image_attachments([png.name] * 3, self.workdir)
        with png.open("r+b") as stream:
            stream.truncate(10 * 1024 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, "10 MiB"):
            codex_run.validate_image_attachments([png.name], self.workdir)
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        sid = "018f11a0-1234-7654-8000-000000000001"
        kwargs = {"images": [png.name], "check_git": False, "search": True}
        args = (str(self.fake_bin), self.workdir, self.root / "output.json")
        fresh, _ = codex_run.build_codex_command(*args, **kwargs)
        flag = f"--image={png.resolve()}"
        self.assertEqual(fresh[-5:], [flag, "--json", "-o", str(args[2]), "-"])
        self.assertNotIn("-i", fresh)
        self.assertLess(fresh.index("--search"), fresh.index("exec"))
        resume, _ = codex_run.build_codex_command(*args, resume_session_id=sid, **kwargs)
        self.assertEqual(resume[-4:], ["resume", flag, sid, "-"])
        self.assertNotIn("-i", resume)
        last, _ = codex_run.build_codex_command(*args, resume_last=True, **kwargs)
        self.assertEqual(last[-4:], ["resume", flag, "--last", "-"])
        self.assertFalse({"--ephemeral", "--thread-source"} & set(last))
        self.assertLess(resume.index("-s"), resume.index("resume"))
        self.assertLess(resume.index("-C"), resume.index("resume"))
        self.assertFalse({"--ephemeral", "--thread-source"} & set(resume))
        caps = codex_run.probe_cli_capabilities(str(self.fake_bin))
        for field, opts in (("flags", {}), ("resume_flags", {"resume_session_id": sid})):
            with mock.patch.object(codex_run, "probe_cli_capabilities",
                                   return_value={**caps, field: [f for f in caps[field] if f != "image"]}), \
                    self.assertRaisesRegex(ValueError, "unsupported_image_flag"):
                codex_run.build_codex_command(*args, **opts, **kwargs)
        for config_mode in ("isolated", "profile", "inherit"):
            review, _ = codex_run.build_codex_command(*args, preset="adversarial-review", cli_config_mode=config_mode)
            instruction = mcp_server.codex_catalog.ADVERSARIAL_REVIEW_INSTRUCTIONS.splitlines()[0]
            self.assertTrue(any(instruction in part for part in review))
        with mock.patch.object(codex_run.subprocess, "run", return_value=mock.Mock(returncode=0)) as proc:
            self.assertEqual(codex_run.archive_codex_thread(str(self.fake_bin), sid, env={"CODEX_HOME": "private"}), (True, None))
            self.assertEqual(proc.call_args.args[0][-2:], ["archive", sid])
            self.assertEqual(proc.call_args.kwargs["env"], {"CODEX_HOME": "private"})
            self.assertFalse(codex_run.archive_codex_thread(str(self.fake_bin), "--last")[0])
            self.assertEqual(proc.call_count, 1)

    def test_mcp_stages_comma_image_from_open_file_and_redacts_relative_path(self) -> None:
        image = self.workdir / "sub" / "diagram,final.png"
        image.parent.mkdir()
        checked = b"\x89PNG\r\n\x1a\nverified content"
        image.write_bytes(checked)
        before_worker = subprocess.Popen

        def change_original(argv, *args, **kwargs):
            if any(arg.startswith("--image=") for arg in argv) and "-o" in argv:
                image.write_bytes(b"not an image anymore")
                staged = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--image=")))
                self.assertEqual(staged.name, "img_01.png")
                self.assertNotIn(",", str(staged))
                self.assertEqual(staged.read_bytes(), checked)
            return before_worker(argv, *args, **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=change_original) as launch:
            run = self._completed_runtime_run(mode="read-only", prompt="Inspect sub/diagram,final.png", images=["sub/diagram,final.png"])
        argv = next(call.args[0] for call in launch.call_args_list if any(arg.startswith("--image=") for arg in call.args[0]) and "-o" in call.args[0])
        self.assertEqual(Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--image="))).resolve(), (Path(run["output_file"]).parent / "handoff" / "001" / "img_01.png").resolve())
        self.assertEqual(image.read_bytes(), b"not an image anymore")
        self.assertEqual(self.manager.get_clone_draft(run["run_id"])["draft"]["images"], ["sub/diagram,final.png"])
        self.assertNotIn("staged_path", json.dumps(self.manager._read_launch_spec(run["run_id"])))
        ledger = (self.data_dir / "stats-ledger.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("sub/diagram,final.png", ledger)
        self.assertIn("<image>", ledger)
        variants = self.manager._redact_attachment_paths({"work_digest": r"Look at sub\diagram,final.png"}, ["sub/diagram,final.png"])
        self.assertEqual(variants["work_digest"], "Look at <image>")

    def test_unc_and_ads_image_paths_rejected_without_resolving_or_opening(self) -> None:
        backslash = chr(92)
        bad_paths = (backslash * 2 + backslash.join(("server", "share", "x.png")), "//server/share/x.png",
                     backslash * 2 + backslash.join(("?", "UNC", "server", "share", "x.png")), "x.png:ads")
        for bad_path in bad_paths:
            with (self.subTest(path=bad_path), mock.patch.object(Path, "resolve") as resolve,
                  mock.patch.object(os, "open") as open_fd):
                with self.assertRaises(ValueError):
                    codex_run.validate_image_attachments(["valid-first.png", bad_path], self.workdir)
                resolve.assert_not_called()
                open_fd.assert_not_called()

    def test_mapped_drive_image_is_rejected_before_resolve(self) -> None:
        with (mock.patch.object(codex_run, "_windows_drive_is_remote", side_effect=lambda drive: drive == "Z:"),
              mock.patch.object(Path, "resolve") as resolve, mock.patch.object(os, "open") as open_fd):
            with self.assertRaisesRegex(ValueError, "mapped network drive"):
                codex_run.validate_image_attachments(["Z:/x.png"], self.workdir)
            resolve.assert_not_called()
            open_fd.assert_not_called()

    def test_image_stream_enforces_quota_when_stat_understates_size(self) -> None:
        image = self.workdir / "growing.png"
        with image.open("wb") as file:
            file.write(b"\x89PNG\r\n\x1a\n")
            file.truncate(10 * 1024 * 1024 + 1)
        metrics = list(image.stat())
        metrics[6] = 8
        stage = self.root / "staging"
        with (mock.patch.object(codex_run.os, "fstat", return_value=os.stat_result(metrics)),
              self.assertRaisesRegex(ValueError, "exceeds 10 MiB")):
            codex_run.validate_image_attachments([image.name], self.workdir, staging_dir=stage)
        self.assertFalse(list(stage.iterdir()))

    def test_cli_persist_uses_private_or_shared_home_and_cleans_staged_images(self) -> None:
        image = self.workdir / "a,b.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        log_dir = self.root / "cli-logs"
        argv = ["codex_run.py", "exec", "-C", str(self.workdir), "--prompt", "attachment", "--persist",
                "--log-dir", str(log_dir), "--quiet", "--no-panel-sync", "--image", image.name]
        with (mock.patch.object(sys, "argv", argv + ["--config-mode", "inherit"]),
              self.assertRaisesRegex(ValueError, "private CODEX_HOME requires config_mode='isolated'")):
            codex_run.main()
        for storage in ("private", "shared"):
            self.manager.save_workbench_config({"mapping": {"subagent_storage_mode": storage}})
            with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
                self.assertEqual(codex_run.main(), 0)
            home = self.data_dir / "codex_home" if storage == "private" else self.codex_home
            records = [json.loads(p.read_text(encoding="utf-8")) for p in log_dir.glob("*/worker-argv.json")]
            record = next(r for r in records if Path(r["home"]).resolve() == home.resolve())
            staged = Path(next(arg.split("=", 1)[1] for arg in record["args"] if arg.startswith("--image=")))
            self.assertEqual(staged.name, "img_01.png")
            self.assertFalse(staged.exists())
            if storage == "private":
                self.assertTrue(mcp_server.codex_catalog.is_managed_private_codex_home(home))
                self.assertFalse((self.codex_home / "sessions").exists())

    def test_automatic_private_persistence_uses_resolved_provider_and_falls_back(self) -> None:
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            read = self._completed_runtime_run(mode="read-only")
            self.assertEqual((read["persist"], read["resumable"], read["parent_session_id"],
                              read["parent_session_title"], read["scope_unknown"]),
                             (True, True, "unscoped", "未绑定会话", True))
            self.assertEqual((read["persist_requested"], read["home_id"]), ("auto", "default"))
            for record in (self.manager._read_launch_spec(read["run_id"]), self.manager._load_persisted_state(read["run_id"]),
                           self.manager._read_groups()[read["run_id"]]):
                self.assertEqual({k: record[k] for k in ("persist_requested", "persist_effective", "home_id",
                                                        "codex_home_mode", "persist_fallback_reason")},
                                 {"persist_requested": "auto", "persist_effective": True, "home_id": "default",
                                  "codex_home_mode": "private", "persist_fallback_reason": None})
            temporary = self._completed_runtime_run(mode="read-only", persist=False)
            self.assertFalse(temporary["persist_effective"])
            self.assertIs(temporary["persist_requested"], False)
        with mock.patch.object(mcp_server.codex_catalog, "can_use_private_codex_home", wraps=
                               mcp_server.codex_catalog.can_use_private_codex_home) as auth:
            write = self._completed_runtime_run(mode="write", provider="gw")
        self.assertEqual(auth.call_args.kwargs["cfg"]["effective"]["provider"], "gw")
        self.assertIs(auth.call_args.kwargs["env"], os.environ)
        self.assertTrue(write["resumable"])
        self.assertEqual(write["codex_home_mode"], "private")
        runtime_home = mcp_server.codex_catalog.get_private_codex_home(self.data_dir).resolve()
        argv = Path(write["output_file"]).with_name("worker-argv.json")
        self.assertEqual(Path(json.loads(argv.read_text(encoding="utf-8"))["home"]), runtime_home)
        self.assertFalse((runtime_home / "config.toml").exists())
        self.assertFalse((runtime_home / "auth.json").exists())
        for config_mode in ("profile", "inherit"):
            fallback = self._completed_runtime_run(mode="write", config_mode=config_mode)
            self.assertFalse(fallback["resumable"])
            self.assertEqual(fallback["persist_fallback_reason"], "Private CODEX_HOME persistence requires config_mode='isolated'.")
            with self.assertRaisesRegex(ValueError, "requires config_mode='isolated'"):
                self.manager.start_run({"prompt": "explicit", "cwd": str(self.workdir), "persist": True,
                                        "config_mode": config_mode})
        with mock.patch.object(mcp_server.codex_catalog, "can_use_private_codex_home", return_value=(False, "missing auth")):
            fallback = self._completed_runtime_run(mode="write")
            self.assertEqual((fallback["resumable"], fallback["persist_fallback_reason"]), (False, "missing auth"))
            with self.assertRaisesRegex(ValueError, "Cannot use persist=True: missing auth"):
                self.manager.start_run({"prompt": "explicit", "cwd": str(self.workdir), "persist": True})
        self.manager.save_workbench_config({"mapping": {"subagent_storage_mode": "shared"}})
        shared = self._completed_runtime_run(config_mode="inherit", persist=True)
        self.assertEqual(shared["codex_home_mode"], "shared")
        self.assertEqual(codex_run.build_worker_env(self.codex_home, self.data_dir, runtime_codex_home=runtime_home)["CODEX_HOME"],
                         str(runtime_home))

    def test_reply_scoping_idempotency_frozen_policy_and_progress_head(self) -> None:
        png = self.workdir / "private-image.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-a"}):
            root = self._completed_runtime_run(mode="write", search=True, add_dir=[str(self.workdir)], timeout=9)
        run_id = root["run_id"]
        args = {"run_id": run_id, "prompt": "continue without widening permissions", "request_id": "reply-1", "images": [png.name]}
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-b"}):
            self.assertEqual(self._runtime_tool("reply_codex_task", **args)["reason_code"], "session_scope_mismatch")
        self.manager.save_workbench_config({"enabled": False})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-a"}):
            self.assertEqual(self._runtime_tool("reply_codex_task", **args)["reason_code"], "disabled")
        self.manager.save_workbench_config({"enabled": True, "mapping": {"allow_nested_subagents": True}})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-a"}):
            self.assertEqual(self._runtime_tool("reply_codex_task", **args)["reason_code"], "policy_changed")
            self.manager.save_workbench_config({"mapping": {"allow_nested_subagents": False}})
            reply = self._runtime_tool("reply_codex_task", **args)
            self.assertTrue(reply["ok"], reply)
            reply_id = reply["run_id"]
            self.assertEqual((reply["thread_group_id"], reply["parent_run_id"], reply["turn_index"]), (run_id, run_id, 2))
            second = mcp_server.RunManager(self.data_dir, self.codex_home)
            self.addCleanup(second.shutdown)
            self.assertEqual(second.reply_run(**args)["run_id"], reply_id)
            self.assertEqual(second.reply_run(**{**args, "prompt": "different"})["reason_code"], "idempotency_conflict")
            self.assertEqual(second.reply_run(**{**args, "request_id": "reply-2"})["reason_code"], "stale_head")
            self.manager.wait_runs([reply_id], timeout=10)
            snapshot = self._runtime_tool("show_codex_progress", run_ids=[run_id, reply_id], conversation_id="conv-a")
            self.assertEqual(set(snapshot), {"conversation_id", "requested_run_ids", "items", "running_count",
                                             "done_count", "attention_count", "sidecar_ready", "updated_at"})
            self.assertEqual([(item["run_id"], item["turn_count"]) for item in snapshot["items"]], [(reply_id, 2)])
            self.assertEqual(self._runtime_tool("get_progress_snapshot", run_ids=[run_id])["items"][0]["head_run_id"], reply_id)
            argv = json.loads(Path(reply["output_file"]).with_name("worker-argv.json").read_text(encoding="utf-8"))
            staged = (Path(reply["output_file"]).parent / "handoff" / "001" / "img_01.png").resolve()
            self.assertEqual(argv["args"][-4:], ["resume", f"--image={staged}", root["session_id"], "-"])
            self.assertIn("--search", argv["args"])
            self.assertIn("--add-dir", argv["args"])
            self.assertEqual(reply["timeout_sec"], 9)
            close = self._runtime_tool("close_codex_task", run_id=run_id)
            self.assertEqual(set(close["closed_ids"]), {run_id, reply_id})
            closed = self._runtime_tool("reply_codex_task", run_id=reply_id, prompt="closed", request_id="closed")
            self.assertEqual(closed["reason_code"], "closed")
        self.assertNotIn(str(png.resolve()), (self.data_dir / "stats-ledger.jsonl").read_text(encoding="utf-8"))
        self.assertNotIn('"images"', (self.data_dir / "stats-ledger.jsonl").read_text(encoding="utf-8"))
        history = self._runtime_tool("get_history")
        self.assertEqual(history["groups"][0]["head_run_id"], reply_id)
        self.assertIsNone(history["groups"][0]["context_tokens"])
        self.assertEqual(history["groups"][0]["total_tokens"], 2700)
        limited_group = self.manager.get_history(limit=1)["groups"][0]
        self.assertEqual(limited_group["total_tokens"], 2700)
        self.assertGreater(limited_group["total_duration_sec"], 0)
        self.assertEqual(len(history["runs"]), 2)

    def test_reply_rejects_user_thread_and_unowned_uuid_even_while_paused(self) -> None:
        user = self._runtime_tool("start_user_task", prompt="User thread", cwd=str(self.workdir))
        sid = self.manager.wait_runs([user["run_id"]], timeout=10)["session_id"]
        self.manager.save_workbench_config({"enabled": False})
        args = {"run_id": user["run_id"], "prompt": "Not yours", "request_id": "model"}
        rejection = self._runtime_tool("reply_codex_task", **args)
        self.assertEqual(rejection["reason_code"], "user_thread_forbidden")
        self.assertIn("error", self._call_tool_raw(252, "reply_codex_task", {**args, "conversation_id": "forged"}))
        self.assertEqual(self._runtime_tool("start_codex_task", prompt="Not yours", session_id=sid)["reason_code"], "user_thread_forbidden")
        self.assertIn("error", self._call_tool_raw(252, "start_codex_task", {"prompt": "unowned", "session_id": "--last"}))
        unowned = self._runtime_tool("start_codex_task", prompt="unowned", session_id="018f11a0-1234-7654-8000-000000000001")
        self.assertEqual(unowned["reason_code"], "session_scope_mismatch")
        follow = self._runtime_tool("send_followup", run_id=user["run_id"], prompt="User follow-up", request_id="user-req")
        self.assertTrue(follow["ok"], follow)
        self.assertEqual(follow["origin"], "user")

    def test_trusted_thread_owner_is_not_model_supplied_and_missing_scope_fails_closed(self) -> None:
        scope = {"ANTIGRAVITY_CONVERSATION_ID": "conv-b"}
        with mock.patch.dict(os.environ, scope):
            root = self._completed_runtime_run(conversation_id="conv-a")
            old = self._completed_runtime_run(conversation_id="legacy-display")
        path = self.data_dir / "thread-groups.json"
        groups = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(groups[root["run_id"]]["trusted_owner_session_id"], "conv-b")
        # 未经 Hook 确认的自报 ID 不得抢占宿主跟随焦点。
        self.assertEqual(root["parent_session_id"], "conv-b")
        groups[old["run_id"]].pop("trusted_owner_session_id")
        path.write_text(json.dumps(groups), encoding="utf-8")

        def model_replies(run, host):
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": host}):
                return (
                    self._runtime_tool("reply_codex_task", run_id=run["run_id"], prompt="continue", request_id="reply"),
                    self._runtime_tool("start_codex_task", session_id=run["session_id"], prompt="continue"),
                )

        for run, host in ((root, ""), (root, "conv-a"), (old, "conv-b")):
            with self.subTest(run=run["run_id"], host=host):
                self.assertEqual([res["reason_code"] for res in model_replies(run, host)], ["session_scope_mismatch"] * 2)
        with mock.patch.dict(os.environ, scope):
            reply = self._runtime_tool("start_codex_task", session_id=root["session_id"], prompt="same owner")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["parent_session_id"], "conv-b")
        self.manager.wait_runs([reply["run_id"]], timeout=10)

    def test_reply_token_without_host_scope_is_thread_bound_and_never_persisted(self) -> None:
        import hashlib
        import sidecar_server

        def launch(scope=None):
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": scope or ""}):
                result = self._call_tool_raw(1, "start_codex_task", {"cwd": str(self.workdir), "prompt": "Root"})["result"]
            payload = result["structuredContent"]
            self.assertRegex(payload["reply_token"], r"^[A-Za-z0-9_-]{32}$")
            self.assertIn(f"Reply token: {payload['reply_token']}", result["content"][0]["text"])
            return {**self.manager.wait_runs([payload["run_id"]], timeout=10), "reply_token": payload["reply_token"]}

        root, other = launch(), launch("trusted")
        token, other_token = root["reply_token"], other["reply_token"]
        self.assertNotEqual(token, other_token)
        args = dict(run_id=root["run_id"], prompt="Next turn", request_id="reply")
        for invalid in ({}, {"reply_token": other_token}, {"reply_token": "test"}):
            self.assertEqual(self._runtime_tool("reply_codex_task", **args, **invalid)["reason_code"], "session_scope_mismatch")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "different"}):
            wrong = {**args, "run_id": other["run_id"], "reply_token": other_token}
            self.assertEqual(self._runtime_tool("reply_codex_task", **wrong)["reason_code"], "session_scope_mismatch")
            self.assertEqual(self._runtime_tool("start_codex_task", session_id=other["session_id"],
                                               prompt="No", reply_token=other_token)["reason_code"], "session_scope_mismatch")
        first = self._runtime_tool("reply_codex_task", **args, reply_token=token)
        self.assertEqual(first["turn_index"], 2)
        self.assertNotIn("reply_token", first)
        self.manager.wait_runs([first["run_id"]], timeout=10)
        next_turn = self._runtime_tool("start_codex_task", session_id=root["session_id"], prompt="Continue", reply_token=token)
        self.assertEqual(next_turn["turn_index"], 3)
        self.assertNotIn("reply_token", next_turn)
        self.manager.wait_runs([next_turn["run_id"]], timeout=10)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        groups_path = self.data_dir / "thread-groups.json"
        groups = json.loads(groups_path.read_text(encoding="utf-8"))
        self.assertEqual(groups[root["run_id"]]["reply_token_hash"], digest)
        self.assertEqual(groups[root["run_id"]]["turn_count"], 3)
        for value in (self._runtime_tool("list_runs"), self._runtime_tool("get_history"),
                      sidecar_server.snapshot(self.data_dir, None, False)):
            self.assertNotIn("reply_token", json.dumps(value))
        for file in self.data_dir.rglob("*"):
            if file.is_file():
                contents = file.read_bytes()
                self.assertNotIn(token.encode(), contents, file)
                self.assertNotIn(other_token.encode(), contents, file)
                if file != groups_path:
                    self.assertNotIn(digest.encode(), contents, file)

    def test_user_oauth_persistence_fallback_and_workbench_metadata(self) -> None:
        (self.codex_home / "config.toml").write_text('model = "demo"\n', encoding="utf-8")
        (self.codex_home / "auth.json").write_text('{"auth_mode":"chatgpt","tokens":{"access_token":"fake-oauth"}}', encoding="utf-8")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "", "CODEX_API_KEY": ""}):
            run = self._runtime_tool("start_user_task", cwd=str(self.workdir), prompt="Direct OAuth")
            self.assertEqual(run["persist_requested"], "auto")
            self.assertFalse(run["persist"])
            self.assertEqual(run["codex_home_mode"], "temporary")
            self.assertIn("auth.json", run["persist_fallback_reason"])
            self.assertTrue(any("running as temporary session" in message for message in run["warnings"]))
            self.manager.wait_runs([run["run_id"]], timeout=10)
            error = self._call_tool_raw(12, "start_codex_task", {"cwd": str(self.workdir), "prompt": "Strict", "persist": True})
            self.assertIn("Cannot use persist=True", error["error"]["message"])
            for tool in ("open_codex_panel", "list_runs", "get_workbench_config"):
                payload = self._runtime_tool(tool)
                self.assertEqual(payload["subagent_storage_mode"], "private")
                self.assertIs(payload["private_persist_eligible"], False)
                self.assertIn("auth.json", payload["private_persist_reason"])
        self.manager.save_workbench_config({"defaults": {"config_mode": "inherit"}, "mapping": {"subagent_storage_mode": "shared"}})
        payload = self._runtime_tool("get_workbench_config")
        self.assertEqual(payload["subagent_storage_mode"], "shared")
        self.assertIs(payload["private_persist_eligible"], False)
        self.assertIn("requires config_mode", payload["private_persist_reason"])

    def test_actual_mcp_access_override_changes_frozen_policy_without_plaintext(self) -> None:
        cfg = self.codex_home / "config.toml"
        original = cfg.read_text(encoding="utf-8")
        mcp = ('\n[mcp_servers.safety]\ncommand = "external-mcp"\n[mcp_servers.safety.env]\n'
               'ACCESS_MODE = "readonly"\nSYNTHETIC_TOKEN = "do-not-persist-mcp-key"\n')
        self.manager.save_workbench_config({"mapping": {"forwarded_mcp_servers": ["safety"]}})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "owner"}):
            for mode in ("isolated", "inherit"):
                with self.subTest(config_mode=mode):
                    if mode == "inherit":
                        self.manager.save_workbench_config({"mapping": {"subagent_storage_mode": "shared"}})
                    cfg.write_text(original + mcp, encoding="utf-8", newline="\n")
                    run = self._completed_runtime_run(config_mode=mode, persist=True)
                    base = self.manager.runs_dir / run["run_id"]
                    for file in (base / "state.json", base / "launch-spec.json"):
                        text = file.read_text(encoding="utf-8")
                        for value in ("raw_overrides", "do-not-persist-mcp-key", "readonly"):
                            self.assertNotIn(value, text)
                    cfg.write_text(original + mcp.replace('"readonly"', '"write"'), encoding="utf-8", newline="\n")
                    reply = self._runtime_tool("reply_codex_task", run_id=run["run_id"], prompt="follow up", request_id="policy")
                    retry = self._runtime_tool("retry_run", run_id=run["run_id"], request_id="retry-policy", allow_in_place=True)
                    self.assertEqual((reply["reason_code"], retry["reason_code"]), ("policy_changed", "policy_changed"))

    def test_interrupted_registration_keeps_original_head_and_replay_never_fakes_success(self) -> None:
        root = self._completed_runtime_run()
        rid = root["run_id"]
        groups_path = self.manager._groups_path

        real_start = threading.Thread.start

        def crash_after_registration(_thread):
            # Windows Popen 探测也会开读管道线程；只中断已登记的目标 Worker。
            if not any(item.worker is _thread for item in self.manager._runs.values()):
                return real_start(_thread)
            groups = json.loads(groups_path.read_text(encoding="utf-8"))
            next_run = self.manager.runs_dir / groups[rid]["head_run_id"]
            self.assertNotEqual(next_run.name, rid)
            for name in ("state.json", "launch-spec.json", "prompt.txt"):
                self.assertTrue((next_run / name).is_file())
            raise KeyboardInterrupt("simulated process interruption")

        with (mock.patch.object(threading.Thread, "start", autospec=True, side_effect=crash_after_registration),
              self.assertRaises(KeyboardInterrupt)):
            self.manager.send_followup(rid, "reply text", request_id="crash")
        fresh = mcp_server.RunManager(self.data_dir, self.codex_home)
        self.addCleanup(fresh.shutdown)
        with fresh._locked_groups() as groups:
            self.assertEqual(groups[rid]["head_run_id"], rid)
            self.assertNotIn("crash", groups[rid]["request_ids"])
            for offset, reason in ((0, "launch_failed"), (90000, "expired")):
                groups[rid]["request_ids"][reason] = {
                    "run_id": "20260101-000000-missing", "created_at": time.time() - offset,
                    "payload_hash": fresh._hash_payload(["reply", rid, "reply text", []]),
                }
            fresh._write_groups(groups)
        for reason in ("launch_failed", "expired"):
            result = fresh.send_followup(rid, "reply text", request_id=reason)
            self.assertEqual((result["ok"], result["reason_code"]), (False, reason))
        reply = fresh.send_followup(rid, "reply text", request_id="crash")
        self.assertTrue(reply["ok"], reply)
        fresh.wait_runs([reply["run_id"]], timeout=10)

    def test_reply_optimistic_lock_is_cross_process(self) -> None:
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "race-owner"}):
            root = self._completed_runtime_run(mode="write")
        gate = self.root / "go"
        program = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from mcp_server import RunManager
run_id, data, home, gate = sys.argv[2:]
manager = RunManager(Path(data), Path(home))
try:
    deadline = time.monotonic() + 10
    while not Path(gate).is_file():
        if time.monotonic() > deadline:
            raise RuntimeError("test gate not opened")
        time.sleep(.01)
    reply = manager.reply_run(run_id, "same request in separate servers", "race-request")
    if reply["ok"]:
        manager.wait_runs([reply["run_id"]], timeout=10)
    print(json.dumps({k: reply.get(k) for k in ("ok", "run_id", "replayed", "turn_index")}))
finally:
    manager.shutdown()
"""
        argv = [sys.executable, "-B", "-c", program, str(SERVER_DIR), root["run_id"], str(self.data_dir),
                str(self.codex_home), str(gate)]
        results = []
        env = {**os.environ, "ANTIGRAVITY_CONVERSATION_ID": "race-owner"}
        with (subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as first,
              subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as second):
            gate.touch()
            for child in (first, second):
                stdout, stderr = child.communicate(timeout=15)
                self.assertEqual(child.returncode, 0, stderr)
                results.append(json.loads(stdout))
        self.assertTrue(all(result["ok"] and result["turn_index"] == 2 for result in results), results)
        self.assertEqual(len({result["run_id"] for result in results}), 1)
        self.assertEqual(sum(bool(result["replayed"]) for result in results), 1)
        registry = json.loads((self.data_dir / "thread-groups.json").read_text(encoding="utf-8"))
        self.assertEqual(registry[root["run_id"]]["turns"], [root["run_id"], results[0]["run_id"]])

    def test_reply_launch_failure_rolls_back_request_and_keeps_original_worktree(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base"]):
            result = codex_run.run_git(self.workdir, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        root = self._completed_runtime_run(worktree="resume-tree")
        run_id, tree = root["run_id"], Path(root["cwd"])
        previous_popen = subprocess.Popen

        def cannot_launch(args, *rest, **kwargs):
            if "resume" in args and "-o" in args:
                raise OSError("simulated CLI spawn failure")
            return previous_popen(args, *rest, **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=cannot_launch):
            failure = self.manager.send_followup(run_id, "try again", request_id="same-request")
        self.assertEqual(failure["reason_code"], "launch_failed")
        self.assertTrue(tree.is_dir())
        groups = json.loads((self.data_dir / "thread-groups.json").read_text(encoding="utf-8"))
        self.assertEqual(groups[run_id]["head_run_id"], run_id)
        self.assertNotIn("same-request", groups[run_id]["request_ids"])
        with mock.patch.object(self.manager, "_read_launch_spec", return_value=None):
            self.assertEqual(self.manager.send_followup(run_id, "try again", request_id="same-request")["reason_code"], "expired")
        reply = self.manager.send_followup(run_id, "try again", request_id="same-request")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["cwd"], root["cwd"])
        self.assertEqual(reply["turn_index"], 2)
        self.manager.wait_runs([reply["run_id"]], timeout=10)
        result = codex_run.run_git(tree, ["switch", "--detach", "HEAD"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.manager.send_followup(reply["run_id"], "branch changed", request_id="third")["reason_code"], "worktree_missing")

    def test_astra_rereview_unprobed_cli_cancel_flag_reap_and_unclaimed_updater_guard(self) -> None:
        # 1. When exec --help probe fails (probed=False), doctor must report codex_bin.ok=False
        #    and build_codex_command must refuse to launch.
        unprobed = {"probed": False, "version_ok": True, "version": "codex-cli 0.1", "flags": [], "resume_flags": []}
        with (
            mock.patch.object(codex_run, "find_codex_bin", return_value=str(self.fake_bin)),
            mock.patch.object(codex_run, "probe_cli_capabilities", return_value=unprobed),
        ):
            rep = codex_run.doctor_report(self.codex_home, self.data_dir)
            self.assertFalse(rep["checks"]["codex_bin"]["ok"])
            self.assertFalse(rep["checks"]["codex_bin"]["capabilities"]["default_run_supported"])
            with self.assertRaisesRegex(RuntimeError, "Unable to verify Codex CLI capabilities"):
                codex_run.build_codex_command(
                    str(self.fake_bin),
                    self.workdir,
                    self.root / "out.json",
                    codex_home=self.codex_home,
                    data_dir=self.data_dir,
                    check_git=False,
                )

        # 2. If another manager already wrote cancel.flag while our owner holds a live Popen,
        #    _cancel_live_run MUST still terminate the live Popen and mark in-memory status cancelled.
        run = self.manager.start_run(
            {"prompt": "SLEEP_LONG external cancel test", "cwd": str(self.workdir), "mode": "read-only"}
        )
        deadline = time.time() + 5
        while run.process is None and time.time() < deadline:
            time.sleep(0.02)
        self.assertIsNotNone(run.process)
        proc = run.process
        self.manager._write_cancel_flag(run.run_id, "Cancelled externally.", time.time())
        cancelled = self.manager._cancel_live_run(run)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(run.status, "cancelled")
        self.assertIsNotNone(proc.poll())
        run.worker.join(10)
        self.assertFalse(run.worker.is_alive())

        # 3. Unclaimed non-empty custom data dir must not be written by check_for_updates or get_update_status
        unknown_dir = self.root / "foreign_dir"
        (unknown_dir / "runs").mkdir(parents=True)
        (unknown_dir / "runs" / "foreign.txt").write_text("do not touch", encoding="utf-8")
        foreign_mgr = mcp_server.RunManager(unknown_dir, self.codex_home)
        foreign_server = mcp_server.McpServer(foreign_mgr)
        self.assertIsNotNone(foreign_server.manager.storage_error)
        chk = foreign_server.handle_request({
            "jsonrpc": "2.0", "id": 901, "method": "tools/call",
            "params": {"name": "check_for_updates", "arguments": {"force": False}},
        })["result"]["structuredContent"]
        self.assertFalse(chk["ok"])
        self.assertFalse((unknown_dir / "update-check.json").exists())
        self.assertFalse((unknown_dir / "update-lock.guard").exists())
        st = foreign_server.handle_request({
            "jsonrpc": "2.0", "id": 902, "method": "tools/call",
            "params": {"name": "get_update_status", "arguments": {}},
        })["result"]["structuredContent"]
        self.assertTrue(st["error"])
        self.assertFalse((unknown_dir / "update-lock.guard").exists())

    def test_astra_rereview_regressions_and_edge_hardening(self) -> None:
        # 1. Root Popen failure must remain visible and retryable (not hidden as launch_rolled_back)
        codex_run.probe_cli_capabilities(str(self.fake_bin))
        with mock.patch.object(mcp_server.subprocess, "Popen", side_effect=OSError("spawn failed")):
            root = self.manager.start_run({"prompt": "initial popen fail", "cwd": str(self.workdir), "mode": "read-only"})
        self.assertTrue(root.done_event.wait(10))
        self.assertFalse(root.launch_rolled_back)
        self.assertEqual(root.status, "error")
        visible_ids = [r["run_id"] for r in self.manager.list_runs(limit=20, include_closed=True)]
        self.assertIn(root.run_id, visible_ids)
        retried = self.manager.retry_run(root.run_id, request_id="retry-after-root-popen-fail")
        self.assertTrue(retried["ok"], retried)
        self.manager.wait_runs([retried["run_id"]], timeout=10)

        # 2. Absolute image path redacts relative-to-cwd forms in work_digest before ledger write
        abs_img = str(self.workdir / "sub" / "chart.png")
        redacted = mcp_server.RunManager._redact_attachment_paths(
            {"cwd": str(self.workdir), "images": [{"path": abs_img}], "work_digest": "See sub/chart.png and sub\\chart.png"},
            [abs_img],
        )
        self.assertNotIn("sub/chart.png", redacted["work_digest"])
        self.assertNotIn("sub\\chart.png", redacted["work_digest"])

        # 3. Local reparse point targeting UNC path is rejected before Path.resolve()
        fake_link = self.workdir / "link_to_net.png"
        fake_lstat = mock.Mock(st_mode=0o120777, st_file_attributes=0x400)
        orig_lstat = Path.lstat
        def fake_lstat_fn(path_self):
            if path_self == fake_link:
                return fake_lstat
            return orig_lstat(path_self)
        with mock.patch.object(Path, "lstat", fake_lstat_fn), \
             mock.patch.object(codex_run.os, "readlink", return_value=r"\\evil-server\share\leak.png"), \
             mock.patch.object(Path, "resolve", side_effect=AssertionError("resolve must not run before reparse check")):
            with self.assertRaisesRegex(ValueError, "network|UNC"):
                codex_run.validate_image_attachments([fake_link.name], self.workdir)

        # 4. Standalone CLI `resume` selects private CODEX_HOME consistently with `exec --persist`
        captured_homes: list[Path] = []
        def fake_run_codex(*args, **kwargs):
            captured_homes.append(Path(kwargs["codex_home"]).resolve())
            return {"ok": True, "status": "done", "session_id": "018f11a0-1234-7654-8000-000000000009"}
        import contextlib, io
        with mock.patch.object(codex_run, "run_codex", side_effect=fake_run_codex), \
             mock.patch.object(codex_run.tempfile, "gettempdir", return_value=str(self.root / "cli_tmp")), \
             mock.patch.object(sys, "argv", ["codex_run.py", "resume", "018f11a0-1234-7654-8000-000000000009",
                                             "--cwd", str(self.workdir), "--prompt", "follow up", "--quiet",
                                             "--log-dir", str(self.root / "cli-logs")]), \
             contextlib.redirect_stdout(io.StringIO()):
            rc = codex_run.main()
        self.assertEqual(rc, 0)
        self.assertEqual(captured_homes, [mcp_server.codex_catalog.get_private_codex_home(self.data_dir).resolve()])

    def test_v161_astra_review_hardening_invariants(self) -> None:
        # 1. Mixed host-bound / unbound states must NEVER downgrade to reply_token
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-a"}):
            bound_start = self._runtime_tool("start_codex_task", prompt="Host bound task", cwd=str(self.workdir), mode="write")
            bound_waited = self.manager.wait_runs([bound_start["run_id"]], timeout=10)
            self.assertEqual(bound_waited["status"], "done")
            self.assertNotIn("reply_token", bound_waited)
        bound_token = bound_start["reply_token"]
        # Unbound caller with valid token cannot hijack host-bound thread
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            rej1 = self._runtime_tool(
                "reply_codex_task", run_id=bound_start["run_id"], prompt="hijack", request_id="r-mix-1", reply_token=bound_token,
            )
            self.assertEqual(rej1["reason_code"], "session_scope_mismatch")
        # Unbound thread cannot be replied to by a host-bound caller via token fallback
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            unbound_start = self._runtime_tool("start_codex_task", prompt="Unbound task", cwd=str(self.workdir), mode="write")
            unbound_waited = self.manager.wait_runs([unbound_start["run_id"]], timeout=10)
            self.assertEqual(unbound_waited["status"], "done")
            self.assertNotIn("reply_token", unbound_waited)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-z"}):
            rej2 = self._runtime_tool(
                "reply_codex_task", run_id=unbound_start["run_id"], prompt="mix", request_id="r-mix-2",
                reply_token=unbound_start["reply_token"],
            )
            self.assertEqual(rej2["reason_code"], "session_scope_mismatch")
        # Both sides unbound + valid reply_token succeeds
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            ok_reply = self._runtime_tool(
                "reply_codex_task", run_id=unbound_start["run_id"], prompt="valid token", request_id="r-tok-ok",
                reply_token=unbound_start["reply_token"],
            )
            self.assertTrue(ok_reply["ok"], ok_reply)
            self.manager.wait_runs([ok_reply["run_id"]], timeout=10)

        # 2. Failed/error/unrecognized status & truncated JSON must NOT become done; verification never fabricates PASS
        for bad_payload in (
            {"status": "failed", "summary": "broken"},
            {"status": "error", "summary": "crashed"},
            {"status": "mystery_state", "summary": "huh"},
            '{"status": "blocked", "summary": "cut off',
            '```json\n{"status": "blocked",',
        ):
            st, _ = codex_run.classify_terminal_result(
                raw=False, exit_code=0, timed_out=False, cancelled=False, parsed_result=bad_payload, error=None,
            )
            self.assertEqual(st, "error", f"Should reject {bad_payload!r}")
        norm, warns = codex_run.normalize_handoff_payload(
            None,
            {
                "status": "ok",
                "summary": "checked",
                "verification": [
                    {"cmd": "pytest", "exit_code": 1},
                    {"cmd": "ruff check", "exit_code": 0},
                    {"cmd": "lint_only"},
                    "echo bare",
                ],
            },
        )
        self.assertEqual(norm["status"], "done")
        self.assertEqual(
            norm["verification"],
            [
                {"command": "pytest", "passed": False, "notes": "exit_code=1"},
                {"command": "ruff check", "passed": True, "notes": ""},
            ],
        )
        self.assertTrue(any("without explicit pass/fail" in w for w in warns))

        # 3. turn.failed event followed by exit_code=0 must NOT turn prior commentary into done
        state = mcp_server.RunState(
            run_id="20261130-230000-tf01",
            cwd=str(self.workdir),
            mode="read-only",
            config_mode="isolated",
            model=None,
            provider=None,
            effort=None,
            preset=None,
            prompt="check turn.failed",
        )
        (self.manager.runs_dir / state.run_id).mkdir(parents=True, exist_ok=True)
        self.manager._handle_json_event(state, {"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "Working on it..."}})
        self.manager._handle_json_event(state, {"type": "turn.failed", "error": {"message": "upstream 502"}})
        self.manager._finish_worker(state, mock.Mock(returncode=0), 0, False, None, None, {}, deque())
        self.assertEqual(state.status, "error")
        self.assertIn("502", state.error or "")

        # 4. Cross-process cancel event seq must exceed latest events.jsonl seq even when state.json snapshot lags
        lag_id = "20261130-230000-seq1"
        lag_dir = self.manager.runs_dir / lag_id
        lag_dir.mkdir(parents=True, exist_ok=True)
        (lag_dir / "state.json").write_text(json.dumps({
            "run_id": lag_id, "status": "running", "pid": None, "process_create_time": None,
            "started_at": time.time(), "seq": 2,
        }), encoding="utf-8")
        (lag_dir / "events.jsonl").write_text(
            "\n".join(json.dumps({"seq": s, "kind": "log", "text": f"ev{s}"}) for s in (1, 2, 3)) + "\n",
            encoding="utf-8",
        )
        self.manager.cancel_run(lag_id)
        after = self.manager.get_run_events(lag_id, since_seq=3)
        self.assertEqual(len(after["events"]), 1)
        self.assertEqual(after["events"][0]["seq"], 4)

    def test_v162_hotfix_regressions(self) -> None:
        # 1. list_codex_models Quick call reflects active presets (including adversarial-review) and show_codex_progress
        models_resp = self.server._call_tool("list_codex_models", {})
        brief = models_resp["content"][0]["text"]
        quick_line = next(line for line in brief.splitlines() if line.startswith("Quick call:"))
        self.assertIn("adversarial-review", quick_line)
        self.assertIn("show_codex_progress", quick_line)
        self.assertNotIn("open_codex_panel", quick_line)

        # 2. Structured dict risks format cleanly & blocked/partial runs do NOT emit health: error
        norm, _ = codex_run.normalize_handoff_payload(
            None,
            {
                "status": "blocked",
                "summary": "Need decision on API mode",
                "risks": [
                    {"id": 1, "file": "api.py:42", "conflict": "v1 vs v2", "decision": "pick schema"},
                    {"message": "plain note"},
                ],
            },
        )
        self.assertEqual(norm["risks"], ["#1 [api.py:42] | conflict: v1 vs v2 | decision: pick schema", "plain note"])
        for risk_text in norm["risks"]:
            self.assertNotIn("{'", risk_text)

        self.assertEqual(mcp_server._run_health("blocked", time.time(), None, time.time())[0], "healthy")
        self.assertEqual(mcp_server._run_health("partial", time.time(), None, time.time())[0], "healthy")
        self.assertEqual(mcp_server._run_health("error", time.time(), None, time.time())[0], "error")

        blocked_digest = mcp_server.format_wait_or_status_brief({
            "run_id": "20261201-120000-blk1",
            "status": "blocked",
            "health": "healthy",
            "resumable": True,
            "title": "Blocked task",
            "result": {
                "summary": "Waiting for decision",
                "risks": [{"id": 2, "file": "mod.py:9", "issue": "ambiguous rule", "decision": "confirm"}],
            },
        })
        self.assertNotIn("health: error", blocked_digest)
        self.assertIn("attention: awaiting parent decision (reply via reply_codex_task)", blocked_digest)
        self.assertIn("#2 [mod.py:9] ambiguous rule | decision: confirm", blocked_digest)
        self.assertNotIn("{'", blocked_digest)

        non_resumable_digest = mcp_server.format_wait_or_status_brief({
            "run_id": "20261201-120000-blk2",
            "status": "blocked",
            "health": "healthy",
            "persist": False,
            "resumable": False,
            "title": "Temporary blocked task",
            "result": {"summary": "Need input", "risks": [["item-a", "item-b"]]},
        })
        self.assertNotIn("reply_codex_task", non_resumable_digest)
        self.assertIn("non-resumable run", non_resumable_digest)
        self.assertIn("item-a, item-b", non_resumable_digest)
        self.assertNotIn("['item-a'", non_resumable_digest)

        # 2b. Deeply nested handoff payload (420 levels) must never RecursionError or leave worker stuck in running
        deep: dict[str, Any] = {"detail": "leaf"}
        for _ in range(420):
            deep = {"detail": deep}
        deep_payload = json.dumps({"status": "done", "summary": "deep", "risks": [deep],
                                   "changed_files": [], "verification": [], "next_steps": []})
        deep_state = mcp_server.RunState(
            run_id="20261201-120000-deep",
            cwd=str(self.workdir),
            mode="read-only",
            config_mode="isolated",
            model=None,
            provider=None,
            effort=None,
            preset=None,
            prompt="deep handoff",
        )
        (self.manager.runs_dir / deep_state.run_id).mkdir(parents=True, exist_ok=True)
        self.manager._finish_worker(deep_state, mock.Mock(returncode=0), 0, False, None, deep_payload, {}, deque())
        self.assertEqual(deep_state.status, "done")
        self.assertTrue((self.manager.runs_dir / deep_state.run_id / "state.json").is_file())
        self.assertIn("[...]", deep_state.result["risks"][0])

        # 3. Worktree safe.directory forwarding: valid indices, empty reset semantics, inherit precedence & real git config
        wt_info = {
            "path": str(self.root / "wt-path"),
            "base_repo": str(self.workdir),
            "git_common_dir": str(self.workdir / ".git"),
        }
        cmd = [
            "codex", "exec", "--ignore-user-config",
            "-c", 'shell_environment_policy.inherit="core"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_COUNT="1"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_KEY_0="core.autocrlf"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_VALUE_0="false"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_KEY_5="orphan.key"',
            "-c", 'shell_environment_policy.set.GIT_CONFIG_VALUE_5="orphan.val"',
            "-s", "workspace-write", "-C", wt_info["path"], "-",
        ]
        codex_run.apply_worktree_git_safe_dirs(cmd, wt_info, Path(wt_info["path"]))
        overrides = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-c"]
        self.assertIn('shell_environment_policy.set.GIT_CONFIG_COUNT="4"', overrides)
        self.assertIn('shell_environment_policy.set.GIT_CONFIG_KEY_0="core.autocrlf"', overrides)
        self.assertIn('shell_environment_policy.set.GIT_CONFIG_KEY_1="safe.directory"', overrides)
        self.assertFalse(any("orphan.key" in ov for ov in overrides))
        for expected_dir in (wt_info["path"], wt_info["base_repo"], wt_info["git_common_dir"]):
            expected_posix = Path(expected_dir).resolve().as_posix()
            self.assertTrue(any(expected_posix in ov for ov in overrides), f"Missing {expected_posix} in {overrides}")
        self.assertLess(cmd.index('shell_environment_policy.set.GIT_CONFIG_KEY_1="safe.directory"'), cmd.index("-s"))

        # Unused worker_cfg must NOT relax base_cfg policy in `inherit` config_mode
        resolved_cfg = {
            "base_cfg": {"shell_environment_policy": {"inherit": "none"}},
            "worker_cfg": {"shell_environment_policy": {"inherit": "all"}},
        }
        self.assertEqual(codex_run.extract_shell_env_policy(resolved_cfg, config_mode="inherit")[0], "none")
        self.assertEqual(codex_run.extract_shell_env_policy(resolved_cfg, config_mode="isolated")[0], "all")

        # Under inherit="all" without shell_environment_policy.set.GIT_CONFIG_*, rely on process env and NEVER copy
        # parent Git env vars (which may contain http.extraHeader secrets) into CLI argv.
        cmd_all = ["codex", "exec", "-c", 'shell_environment_policy.inherit="all"', "-s", "workspace-write", "-C", wt_info["path"], "-"]
        with mock.patch.dict(
            os.environ,
            {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": "Authorization: Bearer secret"},
            clear=False,
        ):
            codex_run.apply_worktree_git_safe_dirs(cmd_all, wt_info, Path(wt_info["path"]))
        self.assertFalse(any("Authorization" in tok or "GIT_CONFIG" in tok for tok in cmd_all))

        # Real git config verification: sparse orphan index + case-insensitive Safe.Directory="" reset still trust worktree
        wt_posix = Path(wt_info["path"]).resolve().as_posix()
        reset_env_patch = {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": wt_posix,
            "GIT_CONFIG_KEY_1": "Safe.Directory",
            "GIT_CONFIG_VALUE_1": "",
            "GIT_CONFIG_KEY_5": "orphan.key",
            "GIT_CONFIG_VALUE_5": "orphan.val",
        }
        with mock.patch.dict(os.environ, reset_env_patch, clear=False):
            worker_env = codex_run.build_worker_env(self.codex_home, self.data_dir, Path(wt_info["path"]), worktree=wt_info)
        git_bin = codex_run.find_git_bin(worker_env)
        if git_bin:
            git_res = subprocess.run([git_bin, "config", "--get-all", "safe.directory"], env=worker_env, capture_output=True, text=True, timeout=10)
            self.assertEqual(git_res.returncode, 0, git_res.stderr)
            lines = git_res.stdout.splitlines()
            last_reset = max(idx for idx, val in enumerate(lines) if val == "")
            after_reset = lines[last_reset + 1:]
            for expected_dir in (wt_info["path"], wt_info["base_repo"], wt_info["git_common_dir"]):
                self.assertIn(Path(expected_dir).resolve().as_posix(), after_reset)

        # 4. Windows terminate_verified_process returns False if process stays alive OR GetExitCodeProcess fails
        if os.name == "nt":
            for post_status in ("alive", "error"):
                with self.subTest(post_status=post_status):
                    fake_kernel = mock.Mock()
                    with (
                        mock.patch.object(codex_run, "has_process_identity", return_value=True),
                        mock.patch.object(codex_run, "_open_windows_process", return_value=(fake_kernel, 123)),
                        mock.patch.object(codex_run, "_windows_process_exit_status", side_effect=["alive", post_status, post_status]),
                        mock.patch.object(codex_run, "_windows_process_create_time", return_value=999),
                        mock.patch.object(codex_run, "terminate_process_tree"),
                        mock.patch.object(codex_run.time, "sleep"),
                        mock.patch.object(codex_run.time, "monotonic", side_effect=[0.0, 1.0]),
                    ):
                        self.assertFalse(codex_run.terminate_verified_process(4321, 999))
                        fake_kernel.CloseHandle.assert_called_once_with(123)

        # 5. Version consistency across manifest, servers, shared UI source, compiled HTML bundles, and READMEs
        repo_root = Path(__file__).resolve().parents[1]
        plugin_root = repo_root / "plugin" / "agy-codex"
        manifest_ver = json.loads((plugin_root / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(manifest_ver, mcp_server.SERVER_VERSION)
        import codex_app_server_client
        import codex_oauth
        import runtime_broker
        import sidecar_server
        for component in (sidecar_server, runtime_broker, codex_app_server_client, codex_oauth):
            self.assertEqual(component.SERVER_VERSION, manifest_ver, component.__name__)
        titles = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
        self.assertEqual(next(title for title in titles if title.startswith("## ") and title != "## Unreleased"), f"## v{manifest_ver}")
        self.assertIn(f'UI_VERSION = "{manifest_ver}"', (plugin_root / "ui-src" / "version.ts").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((plugin_root / "ui-src" / "package.json").read_text(encoding="utf-8"))["version"], manifest_ver)
        self.assertIn(f'"{manifest_ver}"', (plugin_root / "assets" / "app.html").read_text(encoding="utf-8"))
        self.assertIn(f'"{manifest_ver}"', (plugin_root / "assets" / "progress.html").read_text(encoding="utf-8"))
        self.assertIn(f"v{manifest_ver}", (repo_root / "README.md").read_text(encoding="utf-8"))
        self.assertIn(f"v{manifest_ver}", (repo_root / "README.en.md").read_text(encoding="utf-8"))

    def test_v173_security_hardening_regressions(self) -> None:
        # 1. Cross-session get_codex_task_status must never leak staged attachment excerpts or foreign active runs.
        secret_doc = self.workdir / "notes.txt"
        secret_doc.write_text("TOP_SECRET_ATTACHMENT_EXCERPT_9911", encoding="utf-8")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-owner-A"}):
            started = self._runtime_tool(
                "start_codex_task", prompt="Review notes", cwd=str(self.workdir),
                mode="read-only", context_files=["notes.txt"],
            )
            rid = started["run_id"]
            self.manager.wait_runs([rid], timeout=10)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-foreign-B"}):
            foreign = self._runtime_tool("get_codex_task_status", run_id=rid)["runs"][0]
            self.assertFalse(foreign.get("authorized"))
            self.assertNotIn("prompt", foreign)
            self.assertNotIn("prompt_preview", foreign)
            self.assertNotIn("TOP_SECRET_ATTACHMENT_EXCERPT_9911", json.dumps(foreign))
            listed = self._runtime_tool("get_codex_task_status")["runs"]
            self.assertEqual([r for r in listed if r["run_id"] == rid], [])

        # 2. profile and inherit modes must unconditionally disable browser_use and computer_use.
        for cfg_mode in ("profile", "inherit"):
            with self.subTest(cfg_mode=cfg_mode):
                cmd, _ = codex_run.build_codex_command(
                    str(self.fake_bin), self.workdir, self.root / "out.json",
                    codex_home=self.codex_home, data_dir=self.data_dir,
                    cli_mode="read-only", cli_config_mode=cfg_mode, check_git=False,
                )
                self.assertIn("features.browser_use=false", cmd)
                self.assertIn("features.computer_use=false", cmd)

        # 3. Default RunManager enables broker automatically unless AGY_CODEX_DISABLE_BROKER=1.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_CODEX_DISABLE_BROKER", None)
            default_mgr = mcp_server.RunManager(self.data_dir, self.codex_home)
            self.addCleanup(default_mgr.shutdown)
            self.assertTrue(default_mgr.enable_broker)
        with mock.patch.dict(os.environ, {"AGY_CODEX_DISABLE_BROKER": "1"}):
            disabled_mgr = mcp_server.RunManager(self.data_dir, self.codex_home)
            self.addCleanup(disabled_mgr.shutdown)
            self.assertFalse(disabled_mgr.enable_broker)

        # 4. destroy_run deletes broker-control/<group>.json and non-default OAuth private rollouts.
        import codex_catalog
        import codex_oauth
        oauth_home, _ = codex_catalog.ensure_private_codex_home_with_receipt(
            self.data_dir, self.codex_home, home_id=codex_oauth.OAUTH_PRIVATE_HOME_ID,
        )
        sid = "01234567-89ab-7cde-8123-456789abcdef"
        rollout = oauth_home / "sessions" / "2026" / "12" / "03" / f"rollout-{sid}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
        broker_dir = self.data_dir / "broker-control"
        broker_dir.mkdir(parents=True, exist_ok=True)
        gid = "20261203-120000-oauthgrp"
        journal = broker_dir / f"{gid}.json"
        journal.write_text(json.dumps({"group_id": gid, "control_seq": 1, "events": [], "receipts": {}, "head_run_id": gid, "runs": {}}), encoding="utf-8")
        rdir = self.manager.runs_dir / gid
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "state.json").write_text(json.dumps({
            "run_id": gid, "thread_group_id": gid, "status": "done", "ok": True,
            "session_id": sid, "codex_home_mode": "private", "home_id": codex_oauth.OAUTH_PRIVATE_HOME_ID,
            "cwd": str(self.workdir), "mode": "read-only", "config_mode": "isolated",
            "started_at": 1.0, "finished_at": 2.0,
        }), encoding="utf-8")
        with self.manager._locked_groups() as groups:
            groups[gid] = {
                "head_run_id": gid, "turns": [gid], "turn_count": 1, "status": "done",
                "session_id": sid, "codex_home_mode": "private", "home_id": codex_oauth.OAUTH_PRIVATE_HOME_ID,
                "origin": "agent", "closed": False, "pinned": False,
            }
            self.manager._write_groups(groups)
        destroyed = self.manager.destroy_run(gid)
        self.assertTrue(destroyed["ok"])
        self.assertFalse(journal.exists())
        self.assertFalse(rollout.exists())

        # 5. profile/inherit modes reject credential-bearing base_url, and supports_app_server requires --stdio.
        (self.codex_home / "config.toml").write_text(
            'model_provider = "relay"\n[model_providers.relay]\nbase_url = "https://user:secret@relay.invalid/v1"\n',
            encoding="utf-8",
        )
        for cfg_mode in ("profile", "inherit"):
            with self.subTest(cred_mode=cfg_mode), self.assertRaisesRegex(ValueError, "must not embed credentials"):
                codex_run.build_codex_command(
                    str(self.fake_bin), self.workdir, self.root / "out.json",
                    codex_home=self.codex_home, data_dir=self.data_dir,
                    cli_mode="read-only", cli_config_mode=cfg_mode, check_git=False,
                )
        codex_run._APP_SERVER_PROBE_CACHE.clear()
        with mock.patch.object(
            codex_run.subprocess, "run",
            return_value=subprocess.CompletedProcess(["codex"], 0, "Usage: codex app-server [OPTIONS]\n", ""),
        ):
            self.assertFalse(codex_run.supports_app_server(str(self.fake_bin)))

        # 6. Cross-session projection strips title/work_digest when owner_instance_id is missing (persisted run).
        redacted, = self.manager.redact_model_recovery([{
            "run_id": "20261203-120000-legacy", "thread_group_id": "20261203-120000-legacy",
            "status": "done", "ok": True, "title": "SECRET_TITLE", "work_digest": "SECRET_DIGEST",
        }])
        self.assertFalse(redacted.get("authorized"))
        self.assertNotIn("title", redacted)
        self.assertNotIn("work_digest", redacted)

        # 7. _delete_broker_group_journal refuses to unlink when broker reports group_active.
        active_journal = broker_dir / "20261203-120000-activegrp.json"
        active_journal.write_text('{"group_id":"20261203-120000-activegrp"}', encoding="utf-8")
        with (mock.patch.object(self.manager, "_broker_client", return_value=object()),
              mock.patch.object(self.manager, "_broker_call", return_value={"ok": False, "reason_code": "group_active"})):
            with self.assertRaises(ValueError):
                self.manager._delete_broker_group_journal("20261203-120000-activegrp", strict=True)
            self.assertFalse(self.manager._delete_broker_group_journal("20261203-120000-activegrp", strict=False))
        self.assertTrue(active_journal.exists())
        active_journal.unlink()

    def test_v180_ephemeral_broker_attention_runs_and_diff_preview(self) -> None:
        # 1. Model-visible tool count stays strictly 10; get_run_diff_preview is app-only and no destructive cleanup tool exists.
        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 980, "method": "tools/list"})
        tools = tools_resp["result"]["tools"]
        model_visible = [t["name"] for t in tools if ((t.get("_meta") or {}).get("ui") or {}).get("visibility") != ["app"]]
        self.assertEqual(len(model_visible), 10)
        by_name = {t["name"]: t for t in tools}
        self.assertIn("get_run_diff_preview", by_name)
        self.assertEqual(by_name["get_run_diff_preview"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertNotIn("cleanup_worktree", by_name)

        # 2. persist=False read-only task still launches via Broker (ephemeral=True, can_steer_live=True, can_resume_next_turn=False).
        broker_calls: list[dict] = []
        broker_done = threading.Event()
        running_view_telemetry = {"thread/tokenUsage/updated": {"tokenUsage": {
            "last": {"input_tokens": 4200, "cached_input_tokens": 2100, "output_tokens": 120},
            "total": {"input_tokens": 8400, "cached_input_tokens": 4200, "output_tokens": 240, "total_tokens": 8640},
            "model_context_window": 922000,
        }}}

        def fake_broker_call(method, *args, **kwargs):
            if method == "start_managed_turn":
                broker_calls.append({"method": method, "thread_options": dict(kwargs.get("thread_options") or {})})
                return {
                    "run_id": kwargs["run_id"], "group_id": args[0], "thread_id": "01960f50-5e72-7000-8000-000000000180",
                    "turn_id": "turn-eph-live", "status": "running", "transport": "attached", "control_seq": 0,
                    "ephemeral": True, "live_phase": "thinking",
                    "recovery": {"can_steer_live": True, "next_action": "steer"},
                    "telemetry": running_view_telemetry,
                }
            if method == "get_run":
                if not broker_done.is_set():
                    return {
                        "run_id": args[0], "status": "running", "thread_id": "01960f50-5e72-7000-8000-000000000180",
                        "turn_id": "turn-eph-live", "transport": "attached", "control_seq": 0, "ephemeral": True,
                        "live_phase": "thinking",
                        "recovery": {"can_steer_live": True, "next_action": "steer"},
                        "telemetry": running_view_telemetry,
                    }
                return {
                    "run_id": args[0], "status": "done", "thread_id": "01960f50-5e72-7000-8000-000000000180",
                    "turn_id": "turn-eph-live", "transport": "attached", "control_seq": 0, "ephemeral": True,
                    "live_phase": "completed", "finished_at": time.time(),
                    "result": {"status": "done", "summary": "ok", "changed_files": [], "verification": [], "risks": [], "next_steps": []},
                    "recovery": {"can_steer_live": False, "next_action": "none"},
                    "telemetry": running_view_telemetry,
                }
            return {"ok": True}

        self.manager.enable_broker = True
        with (mock.patch.object(self.manager, "_broker_client", return_value=object()),
              mock.patch.object(self.manager, "_broker_call", side_effect=fake_broker_call),
              mock.patch.object(codex_run, "supports_app_server", return_value=True),
              mock.patch.object(mcp_server.codex_catalog, "can_use_private_codex_home", return_value=(True, "private_isolated:api_key"))):
            started = self._call_tool_raw(
                981, "start_codex_task",
                {"prompt": "Read-only ephemeral broker check", "cwd": str(self.workdir), "mode": "read-only", "persist": False},
            )["result"]["structuredContent"]
            self.assertEqual(len(broker_calls), 1)
            self.assertTrue(broker_calls[0]["thread_options"]["ephemeral"])
            self.assertTrue(started["ephemeral_broker"])
            self.assertEqual(started["backend"], "broker")
            self.assertTrue(started["can_steer_live"])
            self.assertFalse(started["persist_effective"])
            self.assertEqual(started["codex_home_mode"], "temporary")
            self.assertEqual(started["context_tokens"], 4200)
            self.assertEqual(started["tokens_used"], 8640)
            broker_done.set()
            self._call_tool_raw(982, "wait_codex_task", {"run_id": started["run_id"], "timeout": 10})
            final_state = self.manager._get_summary(started["run_id"])
            self.assertFalse(final_state["can_resume_next_turn"])
            self.assertFalse(final_state["persist_effective"])

        # 3. summarize_attention_runs prioritizes question_pending > error > blocked, deduplicates, and redacts credentials.
        attn = self.manager.summarize_attention_runs([
            {"run_id": "20261206-000001-aaaaaa", "status": "blocked", "title": "Blocked task", "health_reason": "need decision"},
            {"run_id": "20261206-000002-bbbbbb", "status": "error", "health": "stalled", "title": "Err task", "error": "Bearer sk-secret1234567890 failed"},
            {"run_id": "20261206-000003-cccccc", "status": "running", "title": "Ask task", "pending_question": {"question_id": "q1", "question": "Pick option A or B?"}},
        ])
        self.assertEqual([a["kind"] for a in attn], ["question_pending", "error", "blocked"])
        self.assertEqual(attn[0]["detail"], "Pick option A or B?")
        self.assertNotIn("sk-secret1234567890", attn[1]["detail"] or "")

        # 4. get_run_diff_preview reads artifacts/diff.patch with redaction, truncation, and strict arg checking.
        rid = started["run_id"]
        art_dir = self.manager.runs_dir / rid / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "diff.patch").write_text(
            "diff --git a/demo.py b/demo.py\n+++ b/demo.py\n+token = 'sk-proj-secret1234567890'\n-old = 1\n",
            encoding="utf-8",
        )
        preview = self._call_tool_raw(983, "get_run_diff_preview", {"run_id": rid})["result"]["structuredContent"]
        self.assertTrue(preview["available"])
        self.assertNotIn("sk-proj-secret1234567890", preview["diff"])
        self.assertEqual(preview["observed_files"], ["demo.py"])
        self.assertEqual(preview["stat_counts"], {"files": 1, "additions": 1, "deletions": 1})
        bad_arg = self._call_tool_raw(984, "get_run_diff_preview", {"run_id": rid, "extra": 1})
        self.assertIn("error", bad_arg)

        # 5. Astra regressions: ephemeral launch-spec persistence + fail-closed reconcile on transport loss,
        #    runtime env secret redaction & binary patch omission in diff preview, and passive refresh_scope isolation.
        spec = self.manager._read_launch_spec(rid)
        self.assertIsNotNone(spec)
        self.assertTrue(spec["ephemeral_broker"])

        reconcile_calls: list[tuple] = []

        def fake_lost_broker(method, *args, **kwargs):
            if method == "reconcile_run":
                reconcile_calls.append((method, args, kwargs))
            if method == "get_run":
                return {
                    "run_id": rid, "status": "running", "thread_id": "01960f50-5e72-7000-8000-000000000180",
                    "transport": "lost", "ephemeral": True,
                }
            return {}

        with mock.patch.object(self.manager, "_broker_call", side_effect=fake_lost_broker):
            merged = self.manager._broker_merge({
                "run_id": rid, "backend": "broker", "status": "running", "ephemeral_broker": True,
                "persist": False, "codex_home_mode": "temporary",
            })
            self.assertEqual(reconcile_calls, [])
            self.assertEqual(merged["status"], "error")
            self.assertFalse(merged["can_steer_live"])
            self.assertEqual(merged["next_action"], "none")
            direct_rec = self.manager._reconcile_broker_run(rid)
            self.assertEqual(reconcile_calls, [])
            self.assertEqual(direct_rec["reason_code"], "ephemeral_not_reconcilable")

        # Runtime env secret redaction & binary NUL fail-closed in get_run_diff_preview.
        raw_secret = "r4nd0m_internal_987654321_xyz"
        (art_dir / "diff.patch").write_text(
            f"diff --git a/cfg.py b/cfg.py\n+++ b/cfg.py\n+RAW = '{raw_secret}'\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CUSTOM_INTERNAL_TOKEN": raw_secret}):
            redacted_preview = self._call_tool_raw(985, "get_run_diff_preview", {"run_id": rid})["result"]["structuredContent"]
            self.assertTrue(redacted_preview["available"])
            self.assertNotIn(raw_secret, redacted_preview["diff"])
            self.assertIn("[redacted]", redacted_preview["diff"])

        (art_dir / "diff.patch").write_bytes(b"diff --git a/bin b/bin\n\x00\x01\x02SECRET")
        bin_preview = self._call_tool_raw(986, "get_run_diff_preview", {"run_id": rid})["result"]["structuredContent"]
        self.assertFalse(bin_preview["available"])
        self.assertEqual(bin_preview["diff"], "")

        # Passive get_codex_task_status without conversation_id must NOT overwrite active-scope.json set by another session.
        self.manager.record_active_scope("conv-active-owner", "当前主会话")
        self._call_tool_raw(987, "get_codex_task_status", {"run_id": rid})
        self.assertEqual(self.manager.read_active_scope(), ("conv-active-owner", "当前主会话"))


if __name__ == "__main__":
    unittest.main()
