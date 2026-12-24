"""Core MCP protocol, routing, and Codex command tests."""

from __future__ import annotations

try:
    from ._mcp_test_base import *  # noqa: F401,F403
except ImportError:  # pragma: no cover - supports direct test-file execution
    from _mcp_test_base import *  # noqa: F401,F403


class TestMcpServerAndRunner(McpServerTestBase):
    def test_protocol_and_visibility_separation(self) -> None:
        init = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "agy-codex")
        self.assertEqual(init["result"]["serverInfo"]["version"], mcp_server.SERVER_VERSION)

        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
        for model_tool in (
            "list_codex_models",
            "start_codex_task",
            "wait_codex_task",
            "get_codex_task_status",
            "stop_codex_task",
            "close_codex_task",
            "open_codex_panel",
            "steer_codex_task",
        ):
            self.assertIn(model_tool, tools)
            self.assertNotEqual(
                ((tools[model_tool].get("_meta") or {}).get("ui") or {}).get("visibility"),
                ["app"],
            )

        for app_tool in (
            "start_user_task",
            "check_for_updates",
            "start_plugin_update",
            "get_update_status",
            "get_run_events",
            "list_runs",
            "close_run",
            "reopen_run",
            "pin_run",
            "destroy_run",
            "get_history",
            "send_followup",
            "toggle_codex_enabled",
            "toggle_exclude_orchestrator",
            "get_stats",
            "get_workbench_config",
            "save_workbench_config",
            "preview_resolved_command",
            "run_doctor",
            "cancel_run",
            "steer_run",
            "start_private_oauth_login",
            "get_private_oauth_status",
            "cancel_private_oauth_login",
            "logout_private_oauth",
        ):
            self.assertIn(app_tool, tools)
            self.assertEqual(tools[app_tool]["_meta"]["ui"]["visibility"], ["app"])

        visible = [tool for tool in tools.values() if ((tool.get("_meta") or {}).get("ui") or {}).get("visibility") != ["app"]]
        self.assertEqual(len(visible), 10)
        self.assertLessEqual(len(json.dumps(visible, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
                             8908)
        start_schema = tools["start_codex_task"]["inputSchema"]
        self.assertEqual(start_schema["oneOf"], [{"required": ["prompt"]}, {"required": ["review_target"]}])
        start_props = start_schema["properties"]
        self.assertEqual(start_props["persist"]["default"], "auto")
        for field_name in ("context_files", "acceptance_criteria", "non_goals", "review_target"):
            self.assertIn(field_name, start_props)

        defined_names = {t["name"] for t in mcp_server.TOOLS_DEF}
        for removed_tool in ("list_local_sessions", "get_local_session_detail"):
            self.assertNotIn(removed_tool, tools)
            self.assertNotIn(removed_tool, defined_names)

        tab_prop = tools["open_codex_panel"]["inputSchema"]["properties"]["tab"]
        self.assertIn("history", tab_prop.get("enum", []))

        self.assertIsNone(((tools["start_codex_task"].get("_meta") or {}).get("ui") or {}).get("resourceUri"))
        self.assertEqual(tools["open_codex_panel"]["_meta"]["ui"]["resourceUri"], mcp_server.APP_URI)
        panel_meta = tools["open_codex_panel"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]
        self.assertEqual({e["type"] for e in panel_meta}, {"aux_pane", "global"})
        aux = next(entry for entry in panel_meta if entry["type"] == "aux_pane")
        self.assertTrue(aux["hideFloatingComposer"])
        self.assertNotIn("hideFloatingComposer", next(e for e in panel_meta if e["type"] == "global"))
        manifest = Path(mcp_server.__file__).resolve().parents[1] / "sidecars/workbench/sidecar.json"
        self.assertIs(json.loads(manifest.read_text(encoding="utf-8"))["agent_permissions"]["allows_user_interactions"], False)

        res_read = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": mcp_server.APP_URI}}
        )
        self.assertEqual(res_read["result"]["contents"][0]["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(res_read["result"]["contents"][0]["_meta"], {"ui": {"prefersBorder": False}})

    def test_user_direct_can_start_and_resume_while_disabled(self) -> None:
        self._call_tool_raw(4, "toggle_codex_enabled", {"enabled": False})
        args = {"prompt": "Hello Codex", "cwd": str(self.workdir), "mode": "write"}
        self.assertIn("error", self._call_tool_raw(5, "start_codex_task", {**args, "origin": "user"}))
        result = self._call_tool_raw(6, "start_user_task", args)["result"]["structuredContent"]
        self.assertEqual(result["origin"], "user")
        self.assertTrue(result["persist"])
        self.assertTrue(result["raw"])
        self.assertEqual(result["role"], "用户直连")
        self.assertEqual(result["parent_session_id"], "user-direct")
        self.assertEqual(result["parent_session_title"], "用户直连 Codex")
        self.assertFalse(any("Write task prompt is short" in message for message in result["warnings"]))
        self.assertEqual(result["runs"][0]["run_id"], result["run_id"])
        run_id = result["run_id"]
        done = self.manager.wait_runs([run_id], timeout=10)
        self.assertEqual(done["status"], "done")
        self.assertIsInstance(done["result"], str)
        self.assertEqual(codex_run.normalize_session_uuid(done["session_id"]), done["session_id"])

        # 从新 RunManager 的磁盘记录恢复，确保重启后仍保留直连属性。
        second = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
        self.addCleanup(second.shutdown)
        summary = second.send_followup(run_id, "Follow-up question")
        self.assertTrue(summary["ok"], summary)
        for key in ("origin", "raw", "role", "parent_session_id", "parent_session_title", "cwd", "mode", "model",
                    "provider", "effort", "preset", "config_mode", "persist"):
            self.assertEqual(summary[key], done[key], key)
        followup = second.wait_runs([summary["run_id"]], timeout=10)
        self.assertEqual(followup["session_id"], done["session_id"])
        self.assertEqual(followup["status"], "done")

        for name in ("open_codex_panel", "list_runs", "get_workbench_config"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "user-direct"}):
                args = {"parent_session_id": "user-direct"} if name == "get_workbench_config" else {}
                if name == "open_codex_panel":
                    untrusted = self._call_tool_raw(7, name, args)["result"]["structuredContent"]
                    self.assertEqual(untrusted["default_cwd"], "")
                    payload = self.server._call_tool(name, args, trusted_ui=True)["structuredContent"]
                else:
                    payload = self._call_tool_raw(7, name, args)["result"]["structuredContent"]
                self.assertEqual(Path(payload["default_cwd"]).resolve(), self.workdir.resolve())
                if name == "get_workbench_config":
                    self.assertEqual(payload["plugin_version"], payload["disk_version"])

    def test_default_cwd_uses_only_host_workspace_or_same_session(self) -> None:
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_WORKSPACE_ROOT": "", "WORKSPACE_FOLDER": "",
                                         "ANTIGRAVITY_CONVERSATION_ID": ""}):
            run = self.manager.start_run({"prompt": "scoped", "cwd": str(self.workdir), "conversation_id": "one"})
            self.assertTrue(run.done_event.wait(10))
            self.assertEqual(self.manager.infer_default_cwd("one"), str(self.workdir.resolve()))
            self.assertEqual(self.manager.infer_default_cwd("two"), "")
            self.assertEqual(self.manager.infer_default_cwd(), "")
            with mock.patch.dict(os.environ, {"WORKSPACE_FOLDER": str(self.root)}):
                self.assertEqual(self.manager.infer_default_cwd("one"), str(self.root.resolve()))
                with mock.patch.dict(os.environ, {"ANTIGRAVITY_WORKSPACE_ROOT": str(self.workdir)}):
                    self.assertEqual(self.manager.infer_default_cwd("two"), str(self.workdir.resolve()))

    def test_workbench_config_default_cwd_requires_explicit_session(self) -> None:
        env = {"ANTIGRAVITY_WORKSPACE_ROOT": "", "WORKSPACE_FOLDER": "", "ANTIGRAVITY_CONVERSATION_ID": "one"}
        with mock.patch.dict(os.environ, env):
            run = self.manager.start_run({"prompt": "scoped", "cwd": str(self.workdir), "conversation_id": "one"})
            self.assertTrue(run.done_event.wait(10))
            tools = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
            tool = next(t for t in tools if t["name"] == "get_workbench_config")
            self.assertEqual(tool["inputSchema"]["properties"]["parent_session_id"], {"type": "string"})
            for args, expected in (({}, ""), ({"parent_session_id": " "}, ""),
                                   ({"parent_session_id": "two"}, ""),
                                   ({"parent_session_id": "one"}, str(self.workdir.resolve()))):
                with self.subTest(args=args):
                    reply = self._call_tool_raw(2, "get_workbench_config", args)
                    self.assertEqual(reply["result"]["structuredContent"]["default_cwd"], expected)

    def test_run_cwd_validation_happens_before_creating_resources(self) -> None:
        base = {"prompt": "invalid cwd", "worktree": "not-created"}
        for cwd in ({}, {"cwd": ""}, {"cwd": "."}, {"cwd": "relative/path"}):
            with self.subTest(cwd=cwd), self.assertRaisesRegex(ValueError, "explicit absolute 'cwd'"):
                self.manager.start_run({**base, **cwd})
        for cwd in ("", str(self.root / "absent")):
            with self.subTest(cwd=cwd), self.assertRaisesRegex(ValueError, "directory"):
                self.manager.start_run({**base, "mode": "read-only", "cwd": cwd})
        self.assertEqual(list(self.manager.runs_dir.iterdir()), [])
        self.assertFalse((self.data_dir / "worktrees").exists())

    def test_update_tool_routes(self) -> None:
        updater = mcp_server.codex_updater
        root = mcp_server.PLUGIN_ROOT
        with mock.patch.object(updater, "check_for_updates", return_value={"latest_id": "1.6.0"}) as check:
            result = self._call_tool_raw(8, "check_for_updates", {"force": True, "channel": "release", "dismiss_version": "1.6.0", "respect_auto_check": True})
            self.assertEqual(result["result"]["structuredContent"], {"latest_id": "1.6.0"})
            check.assert_called_once_with(root, self.data_dir, force=True, channel="release", dismiss_version="1.6.0",
                                          respect_auto_check=True)
        with mock.patch.object(updater, "start_plugin_update", return_value={"status": "checking"}) as start:
            result = self._call_tool_raw(9, "start_plugin_update", {"channel": "main", "expected_version": "1.6.0"})
            self.assertEqual(result["result"]["structuredContent"], {"status": "checking"})
            start.assert_called_once_with(root, self.data_dir, channel="main", expected_version="1.6.0", codex_home=self.codex_home)
        result = self._call_tool_raw(10, "get_update_status", {})["result"]["structuredContent"]
        self.assertEqual(result["status"], "idle")
        self.assertEqual(result["current_version"], updater.read_local_install_info(root)["current_version"])

    def test_cli_capability_probe_cache_validation_and_search_position(self) -> None:
        exec_help_lines = [
            "Usage: codex exec [OPTIONS]", "  --ignore-user-config", "  -s, --sandbox <MODE>",
            "  --output-schema <FILE>", "  --json", "  --ephemeral", "  --search", "  -i, --image <FILE>",
        ]
        replies = {("--version",): "codex-cli 1.0", ("exec", "--help"): chr(10).join(exec_help_lines),
                   ("exec", "resume", "--help"): chr(10).join(("Usage: codex exec resume", "  --json"))}

        def cli_probe(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, replies[tuple(args[1:])], "")

        with mock.patch.object(codex_run.subprocess, "run", side_effect=cli_probe) as probe:
            caps = codex_run.probe_cli_capabilities(str(self.fake_bin))
            self.assertTrue(caps["probed"])
            self.assertIn("image", caps["flags"])
            self.assertEqual(caps["resume_flags"], ["json"])
            options = {"codex_home": self.codex_home, "data_dir": self.data_dir, "check_git": False}
            with self.assertLogs(codex_run.__name__, level="WARNING"):
                cmd, meta = codex_run.build_codex_command(str(self.fake_bin), self.workdir, self.root / "out",
                                                         search=True, **options)
            self.assertEqual(cmd[1:3], ["--search", "exec"])
            self.assertNotIn("--thread-source", cmd)
            self.assertTrue(any("--thread-source" in msg for msg in meta["warnings"]))
            resume, _ = codex_run.build_codex_command(str(self.fake_bin), self.workdir, self.root / "out",
                                                      subcommand="resume", **options)
            resume.extend(["resume", "test-session", "-"])
            self.assertLess(resume.index("-s"), resume.index("resume"))
            self.assertLess(resume.index("-C"), resume.index("resume"))
            self.assertEqual(probe.call_count, 3)
            with self.fake_bin.open("ab") as fh:
                fh.write(b" ")
            replies[("exec", "--help")] = chr(10).join(
                line for line in exec_help_lines if line.strip() not in {"--ignore-user-config", "--json"}
            )
            with self.assertRaisesRegex(RuntimeError, r"Incompatible Codex CLI.+--ignore-user-config.+--json"):
                codex_run.build_codex_command(str(self.fake_bin), self.workdir, self.root / "out", **options)
            self.assertEqual(probe.call_count, 6)

    def test_install_receipt_defaults_and_doctor_auth_source(self) -> None:
        self.assertTrue((self.data_dir / mcp_server.codex_catalog.DATA_RECEIPT_FILENAME).is_file())
        receipt = {"codexHome": str(self.codex_home), "dataDir": str(self.data_dir)}
        with (mock.patch.dict(os.environ, {"CODEX_HOME": "", "AGY_CODEX_DATA_DIR": "", "CODEX_WORKER_DATA_DIR": ""}),
              mock.patch.object(mcp_server.codex_catalog, "read_install_receipt", return_value=receipt)):
            self.assertEqual(codex_run.get_codex_home(), self.codex_home)
            self.assertEqual(codex_run.get_plugin_data_dir(), self.data_dir)
            report = codex_run.doctor_report()
            self.assertIn("capabilities", report["checks"]["codex_bin"])
            self.assertTrue(report["checks"]["codex_bin"]["capabilities"]["probed"])
            self.assertTrue(report["checks"]["codex_bin"]["ok"])
            auth = report["checks"]["auth"]
            self.assertEqual((auth["status"], auth["provider"], auth["source"]),
                             ("ready", "gw", "experimental_bearer_token"))
            self.assertTrue(auth["provider_auth_configured"])
            self.assertNotIn("secret-gw-token-999", json.dumps(report))

    def test_read_only_storage_allows_handshake_and_queries_but_rejects_writes(self) -> None:
        with mock.patch.object(mcp_server.codex_catalog, "ensure_data_receipt", side_effect=PermissionError("denied")):
            self.server = mcp_server.McpServer(mcp_server.RunManager(data_dir=self.data_dir))
        result = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIn("result", result)
        for tool in ("list_codex_models", "get_workbench_config", "get_stats"):
            self.assertIn("result", self._call_tool_raw(2, tool, {}), tool)
        for tool, args in (("start_codex_task", {"cwd": str(self.workdir), "prompt": "task"}),
                           ("save_workbench_config", {"enabled": False})):
            result = self._call_tool_raw(2, tool, args)
            self.assertIn("not writable", result["error"]["message"])
            self.assertIn("AGY_CODEX_DATA_DIR", result["error"]["message"])

    def test_unknown_data_directory_is_not_claimed(self) -> None:
        catalog = mcp_server.codex_catalog
        receipt_name = catalog.DATA_RECEIPT_FILENAME
        valid = json.loads((self.data_dir / receipt_name).read_text(encoding="utf-8"))
        invalid_receipts = (None, {"product": "agy-codex"}, {**valid, "schema_version": True},
                            {**valid, "product": "another-product"}, {**valid, "created_at": "invalidZ"},
                            {**valid, "created_at": "2026-05-01T01:23:45+00:00"})
        for i, receipt in enumerate(invalid_receipts):
            with self.subTest(receipt=receipt):
                directory = self.root / f"unknown-{i}"
                directory.mkdir()
                (directory / "unrelated.txt").write_text("preserve", encoding="utf-8")
                if receipt is not None:
                    (directory / receipt_name).write_text(json.dumps(receipt), encoding="utf-8")
                before = {f.name: f.read_bytes() for f in directory.iterdir()}
                with mock.patch.object(catalog, "ensure_data_receipt") as ensure:
                    manager = mcp_server.RunManager(directory, self.codex_home)
                    ensure.assert_not_called()
                self.assertEqual(manager.storage_error,
                                 f"Refusing to claim non-empty directory without valid Agy Codex data receipt: {directory}")
                with self.assertRaisesRegex(ValueError, "Refusing to claim"):
                    manager.start_run({"prompt": "task", "cwd": str(self.workdir)})
                self.server = mcp_server.McpServer(manager)
                self.assertIn("result", self._call_tool_raw(2, "list_codex_models", {}))
                self.assertEqual({f.name: f.read_bytes() for f in directory.iterdir()}, before)

        owned = self.root / "owned"
        owned.mkdir()
        (owned / receipt_name).write_text(json.dumps(valid), encoding="utf-8")
        (owned / "unrelated.txt").write_text("preserve", encoding="utf-8")
        self.assertIsNone(mcp_server.RunManager(owned, self.codex_home).storage_error)
        self.assertTrue((owned / "runs").is_dir())

    def test_default_data_directory_only_migrates_known_files(self) -> None:
        home = self.root / "legacy-home"
        directory = home / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
        directory.mkdir(parents=True)
        (directory / "workbench-config.json").write_text("{}", encoding="utf-8")
        receipt = directory / mcp_server.codex_catalog.DATA_RECEIPT_FILENAME
        with mock.patch.object(Path, "home", return_value=home):
            unrelated = directory / "unrelated.txt"
            unrelated.write_text("preserve", encoding="utf-8")
            rejected = mcp_server.RunManager(directory, self.codex_home)
            self.assertIn("Refusing to claim", rejected.storage_error)
            self.assertFalse(receipt.exists())
            self.assertFalse(rejected.runs_dir.exists())
            unrelated.unlink()
            self.assertIsNone(mcp_server.RunManager(directory, self.codex_home).storage_error)
            self.assertTrue(receipt.is_file())

    def test_doctor_rejects_python_310_and_incompatible_default_cli(self) -> None:
        version = namedtuple("Version", "major minor micro")(3, 10, 0)
        caps = dict(probed=True, version_ok=True, version="old CLI",
                    flags=["ignore_user_config", "sandbox", "json", "output_schema"], resume_flags=[])
        with (mock.patch.object(sys, "version_info", version),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps),
              mock.patch("builtins.print")):
            self.assertEqual(codex_run.run_doctor(), 1)
            report = codex_run.doctor_report(self.codex_home, self.data_dir)
        self.assertFalse(report["checks"]["python"]["ok"])
        self.assertFalse(report["checks"]["codex_bin"]["ok"])
        capabilities = report["checks"]["codex_bin"]["capabilities"]
        self.assertTrue(capabilities["version_ok"])
        self.assertFalse(capabilities["default_run_supported"])
        self.assertEqual(capabilities["missing_required"], ["ephemeral"])
        supported = {**caps, "flags": [*caps["flags"], "ephemeral"]}
        with mock.patch.object(codex_run, "probe_cli_capabilities", return_value=supported):
            report = codex_run.doctor_report(self.codex_home, self.data_dir)
        self.assertTrue(report["checks"]["python"]["ok"])
        self.assertTrue(report["checks"]["codex_bin"]["ok"])
        capabilities = report["checks"]["codex_bin"]["capabilities"]
        self.assertTrue(capabilities["default_run_supported"])
        self.assertEqual(capabilities["missing_required"], [])

    def test_preflight_failure_leaves_no_run_or_worktree(self) -> None:
        base = {"prompt": "preflight", "cwd": str(self.workdir), "worktree": "not-created", "persist": False}
        with mock.patch.object(codex_run, "find_codex_bin", side_effect=FileNotFoundError("missing CLI")):
            with self.assertRaisesRegex(FileNotFoundError, "missing CLI"):
                self.manager.start_run(base)
        with self.assertRaisesRegex(ValueError, "Unknown preset"):
            self.manager.start_run({**base, "preset": "unknown"})
        caps = {"probed": True, "flags": ["ignore_user_config", "sandbox", "output_schema"]}
        with mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps):
            with self.assertRaisesRegex(RuntimeError, "required flags.+--json"):
                self.manager.start_run(base)
        caps["flags"].extend(["json", "thread_source"])
        with mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps):
            with self.assertRaisesRegex(RuntimeError, r"required flags.+--ephemeral"):
                self.manager.start_run(base)
            for kwargs in ({"persist": True}, {"allow_ephemeral": False}):
                cmd, _ = codex_run.build_codex_command(str(self.fake_bin), self.workdir, self.root / "out", **kwargs)
                self.assertNotIn("--ephemeral", cmd)
        self.assertEqual(list(self.manager.runs_dir.iterdir()), [])
        self.assertFalse((self.data_dir / "worktrees").exists())
        cli_logs = self.root / "cli-logs"
        argv = ["codex_run.py", "exec", "-C", str(self.workdir), "--prompt", "test",
                "--log-dir", str(cli_logs), "--worktree", "not-created", "--preset", "unknown"]
        with mock.patch.object(sys, "argv", argv), self.assertRaisesRegex(ValueError, "Unknown preset"):
            codex_run.main()
        with (mock.patch.object(sys, "argv", argv[:-2]),
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps),
              self.assertRaisesRegex(RuntimeError, r"required flags.+--ephemeral")):
            codex_run.main()
        self.assertFalse(cli_logs.exists())
        self.assertFalse((self.data_dir / "worktrees").exists())

    def test_launch_failure_rolls_back_new_git_worktree_and_branch(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com",
                                 "commit", "--allow-empty", "-m", "base"]):
            result = codex_run.run_git(self.workdir, args)
            self.assertEqual(result.returncode, 0, result.stderr)
        codex_run.probe_cli_capabilities(str(self.fake_bin))
        original_popen = subprocess.Popen

        def fail_worker(args, *rest, **kwargs):
            if "-o" in args:
                raise OSError("simulated launch failure")
            return original_popen(args, *rest, **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=fail_worker):
            state = self.manager.start_run({"cwd": str(self.workdir), "prompt": "test", "worktree": "rollback-mcp"})
            self.assertTrue(state.done_event.wait(10))
            self.assertEqual(state.status, "error")
            self.assertIn("simulated launch failure", state.error)
            argv = ["codex_run.py", "exec", "-C", str(self.workdir), "--prompt", "test",
                    "--log-dir", str(self.root / "cli-logs"), "--worktree", "rollback-cli"]
            with mock.patch.object(sys, "argv", argv), self.assertRaisesRegex(OSError, "simulated launch failure"):
                codex_run.main()
        self.assertEqual(list((self.data_dir / "worktrees").iterdir()), [])
        branches = codex_run.run_git(self.workdir, ["branch", "--list", "codex/rollback-*"])
        self.assertEqual(branches.returncode, 0, branches.stderr)
        self.assertFalse(branches.stdout.strip())

    def test_persisted_pid_missing_or_reused_does_not_signal(self) -> None:
        examples = ((None, 456, True, "running"), (123, None, True, "running"),
                    (True, 456, True, "running"), (123, 456, True, "error"), (123, 123, False, "error"))
        for index, (created, current, alive, status) in enumerate(examples):
            with self.subTest(created=created, current=current, alive=alive):
                run_id = f"external-{index}"
                path = self.manager._state_path(run_id)
                mcp_server.codex_catalog.atomic_write_text(path, json.dumps({
                    "run_id": run_id, "status": "running", "pid": 4242, "process_create_time": created,
                    "owner_instance_id": "previous-manager", "started_at": time.time(),
                }))
                exit_check = (mock.patch.object(codex_run, "_open_windows_process",
                                                return_value=(mock.Mock(GetLastError=mock.Mock(return_value=87)), None))
                              if os.name == "nt" and not alive else nullcontext())
                with (exit_check, mock.patch.object(codex_run, "is_pid_alive", return_value=alive),
                      mock.patch.object(codex_run, "get_process_create_time", return_value=current),
                      mock.patch.object(codex_run, "terminate_verified_process") as terminate,
                      mock.patch.object(os, "kill", side_effect=ProcessLookupError) as kill):
                    summary = self.manager._get_summary(run_id)
                    self.assertEqual(summary["status"], status)
                    self.assertIs(summary["process_verified"], False)
                    cancelled = self.manager.cancel_run(run_id)
                    self.assertEqual(cancelled["status"], "cancelled")
                    self.assertIn("无法核实原进程所有权", cancelled["error"])
                    flag = json.loads(path.with_name("cancel.flag").read_text(encoding="utf-8"))
                    self.assertEqual(flag["reason"], cancelled["error"])
                    self.assertEqual(flag["cancelled_at"], cancelled["finished_at"])
                    terminate.assert_not_called()
                    if not alive and os.name != "nt":
                        kill.assert_called_once_with(4242, 0)
                    else:
                        kill.assert_not_called()

    def test_macos_process_start_time_uses_controlled_ps_and_matches_snapshot(self) -> None:
        started = "Fri May 1 12:34:56 2026"
        ps = subprocess.CompletedProcess([], 0, "  Fri  May  1 12:34:56 2026  " + chr(10), "")
        with (mock.patch.object(codex_run.os, "name", "posix"), mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(codex_run, "is_pid_alive", return_value=True),
              mock.patch.object(subprocess, "run", return_value=ps) as run):
            self.assertEqual(codex_run.get_process_create_time(4242), started)
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["/bin/ps", "-p", "4242", "-o", "lstart="])
            self.assertEqual((kwargs["env"]["LC_ALL"], kwargs["env"]["TZ"], kwargs["timeout"]), ("C", "UTC", 2))
            snapshot = {"status": "running", "pid": 4242, "process_create_time": started}
            self.assertTrue(self.manager._normalize_persisted_state(snapshot)["process_verified"])
            run.side_effect = subprocess.TimeoutExpired(args[0], 2)
            self.assertIsNone(codex_run.get_process_create_time(4242))

    def test_cancel_flag_wins_interleaved_worker_snapshots_in_mcp_and_cli(self) -> None:
        external = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
        self.addCleanup(external.shutdown)
        writer = codex_run.write_run_snapshot
        for source in ("mcp", "cli"):
            for phase in ("running", "done"):
                with self.subTest(source=source, phase=phase):
                    run_id = f"race-{source}-{phase}"
                    path = self.manager._state_path(run_id)
                    if source == "mcp":
                        state = mcp_server.RunState(run_id=run_id, cwd=str(self.workdir), mode="write",
                                                    config_mode="isolated", model=None, provider=None,
                                                    effort=None, preset=None, prompt="stale snapshot", raw=True)

                        def progress():
                            self.manager._persist_state(state, force=True)

                        def finish():
                            self.manager._finish_worker(state, mock.Mock(returncode=0), 0, False, None, None, {}, deque())
                    else:
                        syncer = codex_run.PanelStateSyncer(self.manager.runs_dir, {"run_id": run_id})
                        state = syncer.state

                        def progress():
                            syncer.write(force=True)

                        def finish():
                            state.update(status="done", ok=True)
                            syncer.write(force=True)

                    progress()
                    cancelled = []

                    def interleave(target, payload, **kwargs):
                        # 另一管理器在旧快照生成后、替换 state.json 前完成取消。
                        self.assertEqual((target, payload["status"]), (path, phase))
                        cancelled.append(external.cancel_run(run_id))
                        self.assertTrue(path.with_name("cancel.flag").is_file())
                        return writer(target, payload, **kwargs)

                    with mock.patch.object(codex_run, "write_run_snapshot", side_effect=interleave):
                        (progress if phase == "running" else finish)()
                    self.assertEqual(len(cancelled), 1)
                    if phase == "running":
                        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "cancelled")
                        progress()
                        finish()
                    final = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(final["status"], "cancelled")
                    self.assertEqual(final["error"], cancelled[0]["error"])
                    self.assertEqual(external._get_summary(run_id)["status"], "cancelled")
                    self.assertEqual(state.status if source == "mcp" else state["status"], "cancelled")

    def test_persisted_verified_cancel_is_kept_by_original_worker(self) -> None:
        state = self.manager.start_run({"prompt": "SLEEP_LONG external cancel", "cwd": str(self.workdir)})
        external = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
        self.addCleanup(external.shutdown)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if external._get_summary(state.run_id)["status"] == "running":
                break
            time.sleep(0.02)
        self.assertEqual(external._get_summary(state.run_id)["status"], "running")
        with mock.patch.object(codex_run, "terminate_verified_process", wraps=codex_run.terminate_verified_process) as fallback:
            stopped = external.cancel_run(state.run_id)
            fallback.assert_not_called()
        self.assertEqual((stopped["status"], stopped["error"]), ("cancelled", "Cancelled by user."))
        self.assertTrue(state.done_event.wait(5))
        self.assertEqual(self.manager._get_summary(state.run_id)["status"], "cancelled")
        self.assertEqual(external._get_summary(state.run_id)["status"], "cancelled")

    def test_windows_pid_probe_uses_read_only_handle(self) -> None:
        current_pid = os.getpid()
        kernel = codex_run.ctypes.windll.kernel32
        original = kernel.OpenProcess
        with (mock.patch.object(kernel, "OpenProcess", wraps=original) as open_process,
              mock.patch.object(os, "kill") as kill, mock.patch.object(subprocess, "run") as run):
            self.assertTrue(codex_run.is_pid_alive(current_pid))
            self.assertIsInstance(codex_run.get_process_create_time(current_pid), int)
            self.assertEqual(open_process.call_args_list, [mock.call(0x1000, False, current_pid)] * 2)
            open_process.return_value = None
            self.assertFalse(codex_run.is_pid_alive(current_pid))
            self.assertIsNone(codex_run.get_process_create_time(current_pid))
            kill.assert_not_called()
            run.assert_not_called()

    def test_structured_classifier_and_both_execution_paths_normalize_handoff(self) -> None:
        defaults = dict(raw=False, exit_code=0, timed_out=False, cancelled=False, parsed_result=None, error=None)
        valid = {"status": "done", "summary": "ok", "changed_files": [], "risks": [], "next_steps": [],
                 "verification": [{"command": "pytest -q", "passed": True, "notes": "ok"}]}
        self.assertEqual(codex_run.classify_terminal_result(**defaults)[0], "error")
        self.assertEqual(codex_run.classify_terminal_result(**{**defaults, "parsed_result": "plain text"})[0], "error")
        aliases = {"done": ("OK", "success", "succeeded", "passed", "completed", "complete", "finished"),
                   "partial": ("incomplete",), "blocked": ("needs_decision",)}
        for status, inputs in aliases.items():
            for alias in inputs:
                with self.subTest(alias=alias):
                    normalized, warnings = codex_run.normalize_handoff_payload(None, {**valid, "status": alias})
                    self.assertEqual(normalized, {**valid, "status": status})
                    self.assertTrue(warnings)
        wrapped = 'Intro\n```json\n{"status":"incomplete","message":"Braces } in a string","changed_files":"a.py",' \
                  '"risks":[null,4],"verification":["python -B -m unittest",{"cmd":"pytest","passed":false}]}\n```\nEnd'
        self.assertTrue(codex_run.is_structured_handoff_text(wrapped))
        expected = {"status": "partial", "summary": "Braces } in a string", "changed_files": ["a.py"], "risks": ["4"],
                    "next_steps": [], "verification": [{"command": "pytest", "passed": False, "notes": ""}]}
        normalized_wrapped, wrapped_warnings = codex_run.normalize_handoff_payload(wrapped, None)
        self.assertEqual(normalized_wrapped, expected)
        self.assertTrue(any("Omitted unverified command string" in w for w in wrapped_warnings))
        self.assertEqual(codex_run.normalize_handoff_payload('Prefix {"output":"finished"} suffix', None)[0]["summary"], "finished")
        check = codex_run.normalize_handoff_payload(None, {"conclusion": "finished", "verification": {"name": "check", "exit_code": 0}})
        self.assertEqual(check[0]["verification"], [{"command": "check", "passed": True, "notes": ""}])
        self.assertTrue(any("defaulted to done" in w for w in check[1]))
        for status in ("done", "partial", "blocked"):
            result = codex_run.classify_terminal_result(**{**defaults, "parsed_result": {**valid, "status": status}})
            self.assertEqual(result, (status, None if status == "done" else "ok"))
        cases = (({"raw": True}, "done"), ({"raw": True, "timed_out": True}, "error"),
                 ({"raw": True, "exit_code": 1}, "error"), ({"timed_out": True, "cancelled": True}, "cancelled"))
        for overrides, terminal in cases:
            self.assertEqual(codex_run.classify_terminal_result(**{**defaults, **overrides})[0], terminal)

        output = self.root / "missing-output"
        direct = codex_run.run_codex([sys.executable, "-c", "pass"], self.root / "direct.log", output, 0, quiet=True,
                                     codex_home=self.codex_home, data_dir=self.data_dir)
        self.assertEqual((direct["status"], direct["error"]),
                         ("error", "Structured handoff output missing required fields or invalid schema"))
        build = codex_run.build_codex_command

        def no_output(*args, **kwargs):
            _, meta = build(*args, **kwargs)
            return [sys.executable, "-c", "pass"], meta

        with mock.patch.object(codex_run, "build_codex_command", side_effect=no_output):
            state = self.manager.start_run({"prompt": "no output", "cwd": str(self.workdir)})
        self.assertTrue(state.done_event.wait(10))
        self.assertEqual((state.status, state.error), (direct["status"], direct["error"]))
        self.assertIn("error", [event["kind"] for event in state.events])

        strict = json.dumps({**expected, "verification": ["not actually run", *expected["verification"]]})
        for text, status, wait_for_file in ((strict, "partial", True), ("  Still investigating.  ", "error", False)):
            with self.subTest(status=status):
                event = {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
                base = "import json,sys; sys.stdin.read(); print(" + repr(json.dumps(event)) + "); "
                if wait_for_file:
                    base += "from pathlib import Path; Path(sys.argv[1]).write_text(" + repr(text) + ",encoding='utf-8'); "
                direct = codex_run.run_codex([sys.executable, "-c", base, str(output)], self.root / "direct.log", output, 0,
                                             quiet=True, codex_home=self.codex_home, data_dir=self.data_dir)

                def gateway_output(*args, **kwargs):
                    _, metadata = build(*args, **kwargs)
                    return [sys.executable, "-c", base, str(args[2])], metadata

                with mock.patch.object(codex_run, "build_codex_command", side_effect=gateway_output):
                    state = self.manager.start_run({"prompt": "gateway output", "cwd": str(self.workdir)})
                self.assertTrue(state.done_event.wait(10))
                self.assertEqual((state.status, direct["status"]), (status, status))
                self.assertEqual(state.result, direct["result"])
                self.assertTrue(direct["warnings"])
                self.assertIn(direct["warnings"][0], state.warnings)
                if status == "partial":
                    self.assertEqual(state.result, expected)
                    self.assertNotIn("commentary", [event["kind"] for event in state.events])
                else:
                    self.assertIsNone(state.result)
                    self.assertEqual(state.diagnostic_output, "Still investigating.")
                output.unlink(missing_ok=True)

    def test_briefs_keep_all_adjudication_risks_and_offer_account_default(self) -> None:
        risks = [f"risk-{n:02}" for n in range(15)]
        for status in ("done", "blocked", "partial"):
            report = mcp_server.format_wait_or_status_brief({"run_id": "digest", "status": status, "result": {"risks": risks}})
            self.assertIn(risks[9], report)
            if status == "done":
                self.assertNotIn(risks[-1], report)
                self.assertIn("+5 more", report)
            else:
                self.assertIn(risks[-1], report)
        models = {"models": [], "all_models_count": 0, "effective_defaults": {"model": None}}
        report = mcp_server.format_models_brief(models)
        self.assertIn("直接调用 `start_codex_task`（省略 `model` 参数）", report)
        self.assertIn("实际模型身份以运行期观测为准", report)
        self.assertNotIn("省略 `model` 参数", mcp_server.format_models_brief({**models, "default_model_blocked": True}))

    def test_model_brief_uses_unfiltered_count_and_start_blocks_excluded_default(self) -> None:
        catalog = mcp_server.codex_catalog
        payload = {"models": [], "all_models_count": 1, "visible_models_count": 0,
                   "effective_defaults": {"model": None}, "default_model_blocked": False}
        with (mock.patch.object(catalog, "discover_models_and_config", return_value=payload),
              mock.patch.object(catalog, "resolve_effective_run_config") as resolve):
            reply = self._call_tool_raw(2, "list_codex_models", {"query": "no match"})["result"]
            self.assertNotIn("省略 `model` 参数", reply["content"][0]["text"])
            resolve.assert_not_called()

        self.manager.save_workbench_config({"excluded_models": ["demo/model-a"]})
        reply = self._call_tool_raw(3, "list_codex_models", {})["result"]
        self.assertTrue(reply["structuredContent"]["default_model_blocked"])
        self.assertIn("Choose another model or remove its exclusion", reply["content"][0]["text"])
        self.assertNotIn("省略 `model` 参数", reply["content"][0]["text"])
        base = {"prompt": "blocked default", "cwd": str(self.workdir)}
        with mock.patch.object(codex_run, "find_codex_bin") as find:
            with self.assertRaisesRegex(ValueError, "default Codex model is excluded"):
                self.manager.start_run(base)
            find.assert_not_called()
        self.assertEqual(list(self.manager.runs_dir.iterdir()), [])
        explicit = self.manager.start_run({**base, "model": "demo/model-b"})
        self.assertTrue(explicit.done_event.wait(10))
        self.assertEqual(explicit.status, "done")

    def test_token_snapshots_prefer_last_usage_and_never_reuse_resume_total(self) -> None:
        def state(resume=None):
            return mcp_server.RunState(run_id="snapshot" if not resume else "resumed", cwd=str(self.workdir),
                                       mode="read-only", config_mode="isolated", model=None, provider=None,
                                       effort=None, preset=None, prompt="test", resume_session_id=resume)

        def snapshot(st, **info):
            self.manager._handle_json_event(st, {"type": "event_msg", "payload": {"type": "token_count", "info": info}})

        first, resumed = state(), state("previous-session")
        total = {"input_tokens": 1200, "output_tokens": 150}
        last = {"input_tokens": 200, "output_tokens": 25}
        snapshot(first, total_token_usage=total)
        snapshot(resumed, total_token_usage=total)
        self.assertEqual((first.tokens_used, first.usage_source), (1350, "total_token_usage"))
        self.assertIsNone(first.context_tokens)
        self.assertEqual((resumed.tokens_used, resumed.usage_source), (None, "none"))
        for st in (first, resumed):
            snapshot(st, total_token_usage=total, last_token_usage=last)
            snapshot(st, total_token_usage=total)
            self.assertEqual((st.tokens_used, st.usage_source), (225, "last_token_usage"))
            self.manager._handle_json_event(st, {"type": "turn.completed", "usage": {"output_tokens": 2}})
            snapshot(st, total_token_usage=total, last_token_usage=last)
            self.assertEqual((st.tokens_used, st.to_summary_dict()["usage_source"]), (2, "turn.completed"))

    def test_preview_doctor_models_and_empty_panel(self) -> None:
        models_res = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "list_codex_models", "arguments": {}}}
        )["result"]["structuredContent"]
        self.assertNotIn("secret-gw-token-999", json.dumps(models_res))
        self.assertTrue(any(p["id"] == "gw" for p in models_res["providers"]))

        preview_res = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "preview_resolved_command", "arguments": {"preset": "debug"}},
            }
        )["result"]["structuredContent"]
        self.assertNotIn("secret-gw-token-999", json.dumps(preview_res))
        self.assertIn("xhigh", json.dumps(preview_res))

        panel_res = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "open_codex_panel", "arguments": {}}}
        )["result"]["structuredContent"]
        self.assertEqual(panel_res["view"], "panel")
        self.assertEqual(panel_res["tab"], "subagents")

        doc_res = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "run_doctor", "arguments": {}}}
        )["result"]["structuredContent"]
        self.assertTrue(doc_res["checks"]["auth"]["ok"])
        self.assertNotIn("secret-gw-token-999", json.dumps(doc_res))

    def test_end_to_end_start_status_rolling_wait_and_stop(self) -> None:
        # Start two runs: one fast, one slow
        r_fast = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "start_codex_task",
                    "arguments": {"prompt": "Quick task", "cwd": str(self.workdir), "preset": "fast"},
                },
            }
        )["result"]["structuredContent"]
        r_slow = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "start_codex_task",
                    "arguments": {"prompt": "SLEEP_LONG task", "cwd": str(self.workdir), "mode": "read-only"},
                },
            }
        )["result"]["structuredContent"]

        # Non-blocking status check
        st = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {"name": "get_codex_task_status", "arguments": {"run_ids": [r_fast["run_id"], r_slow["run_id"]]}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(len(st["runs"]), 2)

        # Rolling wait with wait_mode="any" returns fast run while slow is still running
        w_any = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 23,
                "method": "tools/call",
                "params": {
                    "name": "wait_codex_task",
                    "arguments": {"run_ids": [r_fast["run_id"], r_slow["run_id"]], "wait_mode": "any", "timeout": 10},
                },
            }
        )["result"]["structuredContent"]
        self.assertFalse(w_any["wait_timed_out"])
        self.assertIn(r_fast["run_id"], w_any["finished_ids"])

        # Waiting briefly on slow run returns wait_timed_out=True without failing it
        w_to = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 24,
                "method": "tools/call",
                "params": {"name": "wait_codex_task", "arguments": {"run_id": r_slow["run_id"], "timeout": 1}},
            }
        )["result"]["structuredContent"]
        self.assertTrue(w_to.get("wait_timed_out"))
        self.assertEqual(w_to.get("status"), "running")

        # Stop slow run cleanly
        stopped = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 25,
                "method": "tools/call",
                "params": {"name": "stop_codex_task", "arguments": {"run_id": r_slow["run_id"], "reply_token": r_slow["reply_token"]}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(stopped["status"], "cancelled")

        # Verify fast run completed with structured result and stripped pwsh wrapper
        ev_fast = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 26,
                "method": "tools/call",
                "params": {"name": "get_run_events", "arguments": {"run_id": r_fast["run_id"]}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(ev_fast["status"], "done")
        self.assertEqual(ev_fast["tokens_used"], 1350)
        self.assertEqual(ev_fast["result"]["changed_files"], ["src/demo.py"])
        cmd_ev = next(e for e in ev_fast["events"] if e["kind"] == "command")
        self.assertEqual(cmd_ev["display_command"], "pytest -q")

        # Verify events.jsonl is stored separately and state.json does not embed events
        run_dir = self.data_dir / "runs" / r_fast["run_id"]
        state_disk = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("events", state_disk)
        events_file = run_dir / "events.jsonl"
        self.assertTrue(events_file.is_file())
        disk_events = [
            json.loads(line)
            for line in events_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertTrue(len(disk_events) >= 1)
        self.assertEqual(len(ev_fast["events"]), len(disk_events))

    def test_list_codex_models_never_lists_hidden_models(self) -> None:
        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "demo/visible-m"',
                    'model_provider = "gw"',
                    'model_catalog_json = "models-catelog.local.json"',
                    "",
                    "[model_providers.gw]",
                    'name = "Gateway"',
                    'base_url = "https://gw.example.com/v1"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        (self.codex_home / "models-catelog.local.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "demo/visible-m",
                            "display_name": "Visible Model",
                            "visibility": "list",
                            "supported_reasoning_levels": ["low", "medium", "high"],
                        },
                        {
                            "slug": "demo/hidden-m",
                            "display_name": "Hidden Model",
                            "visibility": "hide",
                            "supported_reasoning_levels": ["low", "medium"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
            newline="\n",
        )

        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 30, "method": "tools/list"})
        list_tool = next(t for t in tools_resp["result"]["tools"] if t["name"] == "list_codex_models")
        self.assertNotIn("include_hidden", list_tool["inputSchema"]["properties"])

        for call_id, args in ((31, {}), (32, {"include_hidden": True})):
            res = self.server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": call_id,
                    "method": "tools/call",
                    "params": {"name": "list_codex_models", "arguments": args},
                }
            )["result"]["structuredContent"]
            slugs = [m["slug"] for m in res["models"]]
            self.assertIn("demo/visible-m", slugs)
            self.assertNotIn("demo/hidden-m", slugs)
            self.assertNotIn("hidden_models_count", res)
            self.assertEqual(res["all_models_count"], res["visible_models_count"])

        wb_default = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 33, "method": "tools/call", "params": {"name": "get_workbench_config", "arguments": {}}}
        )["result"]["structuredContent"]
        self.assertNotIn("demo/hidden-m", [m["slug"] for m in wb_default["models"]])

        wb_inc = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 34,
                "method": "tools/call",
                "params": {"name": "get_workbench_config", "arguments": {"include_hidden": True}},
            }
        )["result"]["structuredContent"]
        self.assertIn("demo/hidden-m", [m["slug"] for m in wb_inc["models"]])

    def test_subagent_declaration_in_inherit_and_profile_modes(self) -> None:
        for cfg_mode in ("inherit", "profile"):
            cmd, _ = codex_run.build_codex_command(
                str(self.fake_bin),
                self.workdir,
                self.root / f"out-{cfg_mode}.json",
                codex_home=self.codex_home,
                data_dir=self.data_dir,
                cli_config_mode=cfg_mode,
                check_git=False,
            )
            joined = " ".join(cmd)
            self.assertIn("agents.enabled=false", joined)
            self.assertIn("features.multi_agent=false", joined)
            self.assertIn("SUBAGENT ROLE DECLARATION", joined)

        ephemeral_cmd, _ = codex_run.build_codex_command(
            str(self.fake_bin),
            self.workdir,
            self.root / "out-ephemeral.json",
            codex_home=self.codex_home,
            data_dir=self.data_dir,
            persist=False,
            check_git=False,
        )
        self.assertIn("--ephemeral", ephemeral_cmd)
        self.assertIn("--thread-source", ephemeral_cmd)
        ts_idx = ephemeral_cmd.index("--thread-source")
        self.assertEqual(ephemeral_cmd[ts_idx + 1], "subagent")

    def test_strip_shell_wrapper_windows_paths_and_blocked_handoff(self) -> None:
        self.assertEqual(
            codex_run.strip_shell_wrapper(
                '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -Command "python --version"'
            ),
            "python --version",
        )
        self.assertEqual(
            codex_run.strip_shell_wrapper('"C:\\windows\\system32\\bash.exe" -lc \'ls -la\''),
            "ls -la",
        )

        wt_root = codex_run.get_worktree_root(self.data_dir)
        self.assertEqual(wt_root, (self.data_dir / "worktrees").resolve())

        blocked_py = self.root / "fake_blocked.py"
        blocked_py.write_text(
            '\n'.join(
                [
                    "import json, sys",
                    "from pathlib import Path",
                    "args = sys.argv[1:]",
                    "if args == ['--version']: print('codex-cli 0.172.0'); sys.exit(0)",
                    "if '--help' in args and 'exec' in args: print('Usage: codex exec\\n  --ignore-user-config\\n  --sandbox\\n  --output-schema\\n  --json\\n  --ephemeral\\n  --thread-source\\n'); sys.exit(0)",
                    "out_file = next((Path(args[i+1]) for i, a in enumerate(args) if a == '-o' and i + 1 < len(args)), None)",
                    'payload = {"status": "blocked", "summary": "sandbox policy rejected shell", "changed_files": [], "verification": [], "risks": [], "next_steps": []}',
                    "if out_file: out_file.write_text(json.dumps(payload), encoding='utf-8')",
                    'print(json.dumps({"type": "thread.started", "thread_id": "0199-blocked-1"}), flush=True)',
                    'print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": json.dumps(payload)}}), flush=True)',
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )
        if os.name == "nt":
            blocked_bin = self.root / "fake_blocked.cmd"
            blocked_bin.write_text(f'@echo off\r\n"{sys.executable}" "{blocked_py}" %*\r\n', encoding="utf-8")
        else:
            blocked_bin = self.root / "fake_blocked.sh"
            blocked_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{blocked_py}" "$@"\n', encoding="utf-8")
            blocked_bin.chmod(0o755)
        os.environ["CODEX_BIN"] = str(blocked_bin)

        started = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 40,
                "method": "tools/call",
                "params": {"name": "start_codex_task", "arguments": {"prompt": "check", "cwd": str(self.workdir)}},
            }
        )["result"]["structuredContent"]
        waited = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 41,
                "method": "tools/call",
                "params": {"name": "wait_codex_task", "arguments": {"run_id": started["run_id"], "timeout": 10,
                    "reply_token": started["reply_token"]}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "blocked")
        self.assertFalse(waited["ok"])
        self.assertIn("sandbox policy rejected shell", waited["error"])

    def test_multiline_prompt_delivered_via_stdin(self) -> None:
        multiline_prompt = "Line 1 header\nLine 2 BODY_OK\nLine 3 TAIL_MARKER"
        started = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 50,
                "method": "tools/call",
                "params": {
                    "name": "start_codex_task",
                    "arguments": {"prompt": multiline_prompt, "cwd": str(self.workdir)},
                },
            }
        )["result"]["structuredContent"]
        waited = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 51,
                "method": "tools/call",
                "params": {"name": "wait_codex_task", "arguments": {"run_id": started["run_id"], "timeout": 10,
                    "reply_token": started["reply_token"]}},
            }
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "done")
        self.assertIn("Line 2 BODY_OK", waited["result"]["summary"])

    def test_toggle_codex_enabled_blocks_and_reenables_start_codex_task(self) -> None:
        disabled = self._call_tool_raw(60, "toggle_codex_enabled", {"enabled": False})["result"]["structuredContent"]
        self.assertIs(disabled["enabled"], False)

        blocked_resp = self._call_tool_raw(
            61,
            "start_codex_task",
            {"prompt": "Should fail while disabled", "cwd": str(self.workdir)},
        )
        err_msg = self._assert_rejected(blocked_resp)
        self.assertTrue(
            any(tok in err_msg.lower() for tok in ("disabled", "paused", "enabled", "暂停", "关闭")),
            f"Unexpected toggle block message: {err_msg!r}",
        )

        reenabled = self._call_tool_raw(62, "toggle_codex_enabled", {"enabled": True})["result"]["structuredContent"]
        self.assertIs(reenabled["enabled"], True)

        started = self._call_tool_raw(
            63,
            "start_codex_task",
            {"prompt": "Allowed after re-enable", "cwd": str(self.workdir)},
        )["result"]["structuredContent"]
        waited = self._call_tool_raw(
            64,
            "wait_codex_task",
            {"run_id": started["run_id"], "timeout": 10},
        )["result"]["structuredContent"]
        self.assertEqual(waited["status"], "done")

    def test_stdio_get_workbench_config_and_doctor_no_deadlock(self) -> None:
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.codex_home)
        env["CODEX_BIN"] = str(self.fake_bin)
        proc = subprocess.Popen(
            [
                sys.executable,
                str(SERVER_DIR / "mcp_server.py"),
                "--data-dir",
                str(self.data_dir),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def rpc(payload: dict[str, object], timeout_sec: float = 5.0) -> dict[str, object]:
            proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            proc.stdin.flush()
            box: list[bytes] = []
            reader = threading.Thread(
                target=lambda: box.append(proc.stdout.readline()),
                daemon=True,
            )
            reader.start()
            reader.join(timeout_sec)
            self.assertFalse(reader.is_alive(), f"Timed out waiting for stdio reply to {payload.get('method')}")
            self.assertTrue(box and box[0], "Empty stdio response line")
            return json.loads(box[0].decode("utf-8"))

        try:
            init_res = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            )
            self.assertIn("result", init_res)

            wb_res = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_workbench_config", "arguments": {"include_hidden": False}},
                }
            )
            wb_sc = wb_res["result"]["structuredContent"]
            self.assertIn("models", wb_sc)
            self.assertIn("workbench_config", wb_sc)
            self.assertIn("checks", wb_sc["doctor"])

            doc_res = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "run_doctor", "arguments": {}},
                }
            )
            doc_sc = doc_res["result"]["structuredContent"]
            self.assertIn("checks", doc_sc)
            self.assertTrue(doc_sc["checks"]["python"]["ok"])
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.terminate()
            proc.wait(timeout=5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def test_list_codex_models_concise_brief_and_start_status_briefs(self) -> None:
        resp = self._call_tool_raw(140, "list_codex_models", {})["result"]
        brief_text = resp["content"][0]["text"]
        sc = resp["structuredContent"]
        self.assertTrue(brief_text.startswith("# Agy Codex Dispatch Brief"))
        self.assertIn("demo/model-a", brief_text)
        self.assertIn("Presets", brief_text)
        self.assertIn("Available Models", brief_text)
        self.assertNotIn("\u00b7", brief_text)
        self.assertLess(len(brief_text), 3500)
        self.assertIn("active_runs", sc)
        self.assertEqual(sc.get("recommended_wait_timeout_sec"), 120)

        start_resp = self._call_tool_raw(
            141,
            "start_codex_task",
            {"prompt": "Brief check task", "cwd": str(self.workdir), "preset": "fast"},
        )["result"]
        start_text = start_resp["content"][0]["text"]
        self.assertTrue(start_text.startswith("Started Codex task:"))
        self.assertFalse(start_text.lstrip().startswith("{"))
        rid = start_resp["structuredContent"]["run_id"]

        status_resp = self._call_tool_raw(
            142, "get_codex_task_status", {"run_id": rid}
        )["result"]
        self.assertTrue(status_resp["content"][0]["text"].startswith("Codex Status"))

        wait_resp = self._call_tool_raw(
            143, "wait_codex_task", {"run_id": rid, "timeout": 10}
        )["result"]
        self.assertTrue(wait_resp["content"][0]["text"].startswith("Codex Wait Result"))

        close_resp = self._call_tool_raw(144, "close_codex_task", {"run_id": rid})["result"]
        self.assertTrue(close_resp["content"][0]["text"].startswith("Closed Codex task(s):"))

    def test_wait_codex_task_clamps_timeout_to_120(self) -> None:
        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 150, "method": "tools/list"})
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
        self.assertEqual(tools["start_codex_task"]["inputSchema"]["properties"]["timeout"]["default"], 0)
        wait_timeout_schema = tools["wait_codex_task"]["inputSchema"]["properties"]["timeout"]
        self.assertEqual(wait_timeout_schema["default"], 120)
        self.assertEqual(wait_timeout_schema["maximum"], 120)

        recorded_timeouts: list[int] = []
        orig_wait = self.manager.wait_runs

        def fake_wait_runs(run_ids, *, wait_mode="all", timeout=120, **kwargs):
            recorded_timeouts.append(timeout)
            return {
                "run_id": run_ids[0],
                "status": "running",
                "title": "probe",
                "wait_timed_out": True,
                "still_running_ids": list(run_ids),
            }

        self.manager.wait_runs = fake_wait_runs  # type: ignore[method-assign]
        try:
            clamped_res = self._call_tool_raw(
                151, "wait_codex_task", {"run_id": "fake-run", "timeout": 300}
            )["result"]["structuredContent"]
            default_res = self._call_tool_raw(
                152, "wait_codex_task", {"run_id": "fake-run"}
            )["result"]["structuredContent"]
        finally:
            self.manager.wait_runs = orig_wait  # type: ignore[method-assign]

        self.assertEqual(recorded_timeouts, [120, 120])
        self.assertEqual(clamped_res.get("wait_timeout_clamped_sec"), 120)
        self.assertIsNone(default_res.get("wait_timeout_clamped_sec"))

    def test_invalid_run_ids_rejected_by_every_entry_point(self) -> None:
        for rid in ("../evil", str(self.root.resolve()), "bad/id", "bad\\id", "a..b"):
            for operation in (
                lambda: self.manager.get_run_events(rid),
                lambda: self.manager.get_status([rid]),
                lambda: self.manager.wait_runs([rid]),
                lambda: self.manager.cancel_run(rid),
                lambda: self.manager.close_runs([rid], closed_by="test"),
                lambda: self.manager.reopen_run(rid),
                lambda: self.manager.send_followup(rid, "test"),
            ):
                with self.subTest(rid=rid), self.assertRaisesRegex(ValueError, "Invalid run_id"):
                    operation()

    def test_worker_timeout_defaults_to_unlimited_and_explicit_zero_overrides(self) -> None:
        params = {"prompt": "run without an explicit limit", "cwd": str(self.workdir)}
        with mock.patch.object(mcp_server.threading, "Timer") as timer:
            state = self.manager.start_run(params)
            self.assertEqual(state.timeout_sec, 0)
            self.assertEqual(self.manager.wait_runs([state.run_id], timeout=5)["status"], "done")
            mcp_server.codex_catalog.save_workbench_config({"mapping": {"worker_timeout_sec": 1}}, self.data_dir)
            unlimited = self.manager.start_run({**params, "timeout": 0})
            self.assertEqual(unlimited.timeout_sec, 0)
            self.assertEqual(self.manager.wait_runs([unlimited.run_id], timeout=5)["status"], "done")
            timer.assert_not_called()
        with self.assertRaisesRegex(ValueError, "non-negative"):
            self.manager.start_run({**params, "timeout": -1})
        state = self.manager.start_run({**params, "prompt": "SLEEP_LONG"})
        self.assertEqual(state.timeout_sec, 1)
        self.assertEqual(self.manager.wait_runs([state.run_id], timeout=5)["exit_code"], 124)

    def test_workbench_config_returns_diagnostics_for_broken_toml(self) -> None:
        for filename in ("config.toml", "worker.config.toml"):
            with self.subTest(filename=filename):
                path = self.codex_home / filename
                original = path.read_bytes() if path.exists() else None
                path.write_text("[broken", encoding="utf-8")
                try:
                    payload = self._runtime_tool("get_workbench_config")
                    self.assertEqual(payload["doctor"]["onboarding"]["status"], "config_error")
                    self.assertEqual(payload["models"], [])
                    self.assertEqual(payload["effective_defaults"], {})
                    self.assertFalse(payload["catalog_loaded"])
                    self.assertIn(filename, payload["warnings"][0])
                finally:
                    if original is None:
                        path.unlink()
                    else:
                        path.write_bytes(original)

    def test_save_workbench_config_keeps_excluded_models_and_get_metadata(self) -> None:
        saved = self._runtime_tool("save_workbench_config", excluded_models=["demo/model-a"])
        current = self._runtime_tool("get_workbench_config")
        for payload in (saved, current):
            model = next(m for m in payload["models"] if m["slug"] == "demo/model-a")
            self.assertTrue(model["excluded"])
            self.assertIn("probe", model)
            for field in ("doctor", "cli_install", "private_persist_eligible", "server_version", "plugin_version"):
                self.assertIn(field, payload)
        self.assertEqual(saved["saved"]["excluded_models"], ["demo/model-a"])

    def test_normal_git_run_invokes_exact_safe_directory_forwarding(self) -> None:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git is not installed")
        init = codex_run.run_git(self.workdir, ["init"])
        self.assertEqual(init.returncode, 0, init.stderr)
        with (mock.patch.object(codex_run, "is_git_repo", return_value=False),
              mock.patch.object(codex_run, "apply_worktree_git_safe_dirs",
                                wraps=codex_run.apply_worktree_git_safe_dirs) as forward):
            self._completed_runtime_run()
        forward.assert_called_once()
        self.assertEqual(forward.call_args.args[1:], (None, self.workdir.resolve()))

    def test_review_target_brief_expands_verdict_and_findings(self) -> None:
        findings = [
            {"path": "src/app.py", "line": 42, "message": "Null dereference on empty payload"},
            {"path": "src/util.py", "message": "Missing error handling"},
            {"message": "General style issue"},
        ] + [{"path": f"src/f{i}.py", "line": i + 1, "message": f"Finding #{i}"} for i in range(4, 13)]
        payload = {
            "run_id": "rev-brief-1",
            "status": "done",
            "duration_sec": 3.2,
            "result": {
                "kind": "review",
                "target": {"kind": "uncommitted"},
                "verdict": "findings",
                "target_changed": True,
                "summary": "Review reported findings.",
                "findings": findings,
            },
        }
        brief = mcp_server.format_wait_or_status_brief(payload, is_wait=True)
        self.assertIn("verdict=findings", brief)
        self.assertIn("target_changed=true", brief)
        self.assertIn("findings (12):", brief)
        self.assertIn("src/app.py:42: Null dereference on empty payload", brief)
        self.assertIn("src/util.py: Missing error handling", brief)
        self.assertIn("General style issue", brief)
        self.assertIn("(+2 more findings)", brief)
        self.assertNotIn("Finding #12", brief)

    def test_workbench_reports_loaded_server_separately_from_disk(self) -> None:
        installed = self.root / "agy-codex"
        installed.mkdir()
        (installed / "plugin.json").write_text('{"version":"2.0.0"}', encoding="utf-8")
        (installed / ".agy-codex-install.json").write_text(json.dumps({"product": "agy-codex", "commitSha": "b" * 40}), encoding="utf-8")
        with (mock.patch.object(mcp_server, "PLUGIN_ROOT", installed), mock.patch.object(mcp_server, "STARTUP_COMMIT", "a" * 40)):
            for name in ("open_codex_panel", "list_runs", "get_workbench_config", "get_update_status"):
                with self.subTest(name=name):
                    payload = self._runtime_tool(name)
                    self.assertEqual((payload["server_version"], payload["server_commit"]), (mcp_server.SERVER_VERSION, "a" * 40))
                    self.assertEqual((payload["disk_version"], payload["disk_commit"]), ("2.0.0", "b" * 40))

    def test_exec_fork_uses_owned_read_only_recorded_clean_head(self):
        oid = self._init_review_repo()
        request = {"cwd": str(self.workdir), "mode": "read-only", "prompt": "Inspect the fixed Git baseline."}
        source = self.server._call_tool("start_codex_task", request)["structuredContent"]
        run_id = source["run_id"]
        completed = self.manager.wait_runs([run_id], timeout=5)
        self.assertEqual(completed["status"], "done")
        self.assertEqual(self.manager._read_launch_spec(run_id)["git_head_oid"], oid)
        fork = {**request, "fork_from_run_id": run_id, "reply_token": source["reply_token"]}
        with self.assertRaisesRegex(ValueError, "fork_scope_mismatch"):
            self.server._call_tool("start_codex_task", {**fork, "reply_token": "wrong"})
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.server._call_tool("start_codex_task", {**fork, "mode": "write"})
        with self.assertRaisesRegex(ValueError, "cannot be combined with session_id"):
            self.server._call_tool("start_codex_task", {**fork, "session_id": completed["session_id"]})
        dirt = self.workdir / "untracked.txt"
        dirt.write_text("dirty", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "fork_dirty_baseline"):
            self.server._call_tool("start_codex_task", fork)
        dirt.unlink()
        result = self.server._call_tool("start_codex_task", fork)["structuredContent"]
        self.assertEqual(result["forked_from_run_id"], run_id)
        finished = self.manager.wait_runs([result["run_id"]], timeout=5)
        self.assertEqual(finished["status"], "done")
        self.assertNotEqual(finished["session_id"], completed["session_id"])
        argv = json.loads(self.manager._run_file(result["run_id"], "worker-argv.json").read_text(encoding="utf-8"))["args"]
        self.assertEqual(argv[-3:], ["fork", completed["session_id"], "-"])
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        unavailable = self.server._call_tool("steer_codex_task", {"run_id": run_id, "expected_turn_id": "t",
            "expected_control_seq": 0, "request_id": "exec-is-not-live", "prompt": "more", "reply_token": source["reply_token"]})
        self.assertEqual(unavailable["structuredContent"]["reason_code"], "steer_unavailable")

    def test_native_review_target_validation_and_mutual_exclusion(self) -> None:
        cwd = str(self.workdir)
        rejected = self._call_tool_raw(501, "start_codex_task", {"cwd": cwd, "review_target": {"kind": "uncommitted"}})
        self.assertIn("Git worktree", rejected["error"]["message"])
        oid = self._init_review_repo()
        for invalid in ({"kind": "uncommitted", "sha": oid}, {"kind": "base"}, {"kind": []},
                        {"kind": "base", "ref": "-evil"}, {"kind": "base", "ref": "HEAD\n"},
                        {"kind": "commit", "sha": "missing"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                codex_run.validate_review_target(self.workdir, invalid)
        for key, value in ({"prompt": "custom", "preset": "review", "mode": "write", "add_dir": [],
                            "session_id": "01234567-89ab-cdef-0123-456789abcdef"}).items():
            with self.subTest(key=key):
                rejected = self._call_tool_raw(502, "start_codex_task", {"cwd": cwd, key: value,
                                                                       "review_target": {"kind": "uncommitted"}})
                self.assertIn("mutually exclusive", rejected["error"]["message"])
        self.assertIn("error", self._call_tool_raw(503, "start_codex_task", {"cwd": cwd}))
        rejected = self._call_tool_raw(504, "start_codex_task", {
            "cwd": cwd, "search": True, "review_target": {"kind": "uncommitted"},
        })
        self.assertIn("search", rejected["error"]["message"])
        # The same porcelain status must not mask a content-only mutation.
        (self.workdir / "working.txt").write_text("edited before review", encoding="utf-8")
        for target, flags, verdict, changed in (
            ({"kind": "uncommitted"}, ["--uncommitted"], "findings", True),
            ({"kind": "base", "ref": "review-base"}, ["--base", "review-base"], "no_findings", False),
            ({"kind": "commit", "sha": oid}, ["--commit", oid], "inconclusive", False),
        ):
            with self.subTest(target=target):
                start = self._runtime_tool("start_codex_task", cwd=cwd, review_target=target, persist=False)
                argv_path = Path(start["output_file"]).with_name("worker-argv.json")
                result = self.manager.wait_runs([start["run_id"]], timeout=10)
                review = result["review_result"]
                self.assertIn(" ".join(flags), result["task_prompt"])
                self.assertEqual(result["last_agent_message"], review["summary"])
                self.assertEqual(result["result"], review)
                self.assertEqual((review["kind"], review["verdict"], review["target_changed"]), ("review", verdict, changed))
                self.assertEqual(review["target"]["base_oid"], oid)
                self.assertEqual(Path(review["target"]["repo_root"]), self.workdir.resolve())
                self.assertFalse(result["can_resume_next_turn"])
                argv = json.loads(argv_path.read_text(encoding="utf-8"))["args"]
                self.assertEqual(argv[argv.index("review") + 1:], flags)
                self.assertIn("--ignore-user-config", argv)
                self.assertIn("features.browser_use=false", argv)

    def test_wait_only_completes_for_known_terminal_statuses(self) -> None:
        starts = {"run_id": "a", "status": "starting"}
        done = {"run_id": "b", "status": "done"}
        with mock.patch.object(self.manager, "_get_summary", side_effect=[starts, done]):
            result = self.manager.wait_runs(["a", "b"], wait_mode="any", timeout=1)
        self.assertEqual(result["finished_ids"], ["b"])
        self.assertEqual(result["still_running_ids"], ["a"])

    def test_progress_tool_resource_and_layout_sidecar_gate(self) -> None:
        run = self._completed_runtime_run(mode="read-only")
        with mock.patch.object(mcp_server.codex_catalog, "read_install_receipt", return_value={"uiLayout": "sidecar-capsule"}):
            response = self.server.handle_request({"jsonrpc": "2.0", "id": 254, "method": "tools/list"})
        tools = {tool["name"]: tool for tool in response["result"]["tools"]}
        self.assertEqual(tools["show_codex_progress"]["_meta"], {"ui": {"resourceUri": mcp_server.PROGRESS_URI}})
        self.assertEqual(tools["get_progress_snapshot"]["_meta"], {"ui": {"visibility": ["app"]}})
        self.assertEqual([e["type"] for e in tools["open_codex_panel"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]], ["global"])
        self.assertEqual(set(tools["reply_codex_task"]["inputSchema"]["properties"]), {"run_id", "prompt", "request_id", "images", "reply_token", "context_files"})
        self.assertFalse(tools["reply_codex_task"]["inputSchema"]["additionalProperties"])
        self.assertEqual(tools["start_codex_task"]["inputSchema"]["properties"]["reply_token"]["type"], "string")
        for layout in ("mcp-only", "mcp-default"):
            with mock.patch.object(mcp_server.codex_catalog, "read_install_receipt", return_value={"uiLayout": layout}):
                response = self.server.handle_request({"jsonrpc": "2.0", "id": 254, "method": "tools/list"})
            panel = next(t for t in response["result"]["tools"] if t["name"] == "open_codex_panel")
            self.assertEqual([e["type"] for e in panel["_meta"]["com.google.antigravity/ui"]["entrypoints"]], ["aux_pane", "global"])
        with mock.patch.object(mcp_server, "load_progress_html", return_value="<!doctype html><title>Progress</title>"):
            response = self.server.handle_request({"jsonrpc": "2.0", "id": 255, "method": "resources/read",
                                                  "params": {"uri": mcp_server.PROGRESS_URI}})
        self.assertIn("Progress", response["result"]["contents"][0]["text"])
        self.assertEqual(
            response["result"]["contents"][0]["_meta"],
            {"ui": {"prefersBorder": False}, "com.google.antigravity/ui": {"scrollable": False}},
        )
        for ready in (False, True):
            with mock.patch.object(mcp_server.codex_catalog, "check_sidecar_ready", return_value={"ready": ready}) as check:
                result = self._call_tool_raw(256, "show_codex_progress", {"run_ids": [run["run_id"]]})["result"]
            self.assertNotIn("sidecar://agy-codex/workbench/", result["content"][0]["text"])
            self.assertIn("wait_codex_task", result["content"][0]["text"])
            self.assertEqual(result["structuredContent"]["sidecar_ready"], ready)
            check.assert_called_once_with(self.data_dir, pid_alive_fn=codex_run.is_pid_alive)

    def test_start_summary_has_sidecar_readiness_and_progress_first_note(self) -> None:
        for ready in (False, True):
            with mock.patch.object(mcp_server.codex_catalog, "check_sidecar_ready", return_value={"ready": ready}):
                result = self._call_tool_raw(257, "start_codex_task", {
                    "cwd": str(self.workdir), "mode": "read-only", "prompt": "dispatch",
                })["result"]
            summary, brief = result["structuredContent"], result["content"][0]["text"]
            self.assertIs(summary["sidecar_ready"], ready)
            self.assertLess(summary["note"].index("show_codex_progress"), summary["note"].index("open_codex_panel"))
            self.assertIn(summary["note"], brief)
            self.assertEqual("sidecar://agy-codex/workbench/" in brief, ready)
            self.assertEqual("[Open Agy Codex](sidecar://agy-codex/workbench/)" in brief, ready)
            self.assertNotIn("dispatch progress update", brief)
            self.assertEqual("at the end of your final user reply only" in brief, ready)
            if "reply_token" in summary:
                self.assertIn("never put in prompts, files, or user replies", brief)
            self.manager.wait_runs([summary["run_id"]], timeout=10)


if __name__ == "__main__":
    unittest.main()
