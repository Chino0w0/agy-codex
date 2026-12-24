"""Model-facing status and wait must authorize each run before rendering either payload."""

from __future__ import annotations

import json
import os
import sys
from unittest import mock

try:
    from ._mcp_test_base import McpServerTestBase, mcp_server
    from .test_runtime_broker import FAKE, eventually
except ImportError:  # unittest discover -s tests
    from _mcp_test_base import McpServerTestBase, mcp_server
    from test_runtime_broker import FAKE, eventually


class TestStatusProjection(McpServerTestBase):
    TOOLS = ("get_codex_task_status", "wait_codex_task")

    def _start(self, label, **kwargs):
        return self._runtime_tool(
            "start_codex_task", prompt=f"private-prompt-{label}", title=f"Task {label}",
            cwd=str(self.workdir), mode="read-only", **kwargs,
        )

    def _poll(self, tool, **arguments):
        if tool == "wait_codex_task":
            arguments.setdefault("timeout", 2)
        response = self._call_tool_raw(901, tool, arguments)
        self.assertNotIn("error", response)
        result = response["result"]
        return result["structuredContent"], result["content"][0]["text"]

    def test_unscoped_owner_keeps_usage_but_not_task_or_event_bodies(self):
        started = self._start("local")
        rid = started["run_id"]
        complete = self.manager.wait_runs([rid], timeout=10)
        self.assertEqual(complete["status"], "done")
        self.assertEqual(complete["tokens_used"], 1350)
        self.assertTrue(complete["model"])
        for tool in self.TOOLS:
            with self.subTest(tool=tool):
                payload, brief = self._poll(tool, run_id=rid)
                item = payload["runs"][0] if "runs" in payload else payload
                self.assertIs(item["authorized"], False)
                for key in ("title", "model", "effort", "mode", "tokens_used", "usage", "completed_commands"):
                    self.assertEqual(item[key], complete[key], key)
                self.assertEqual(item["has_pending_question"], False)
                self.assertIn(complete["model"], brief)
                self.assertIn("tokens=1350", brief)
                for field in ("prompt", "prompt_preview", "task_prompt", "control_events", "in_flight_command",
                              "error", "work_digest", "result", "diagnostic_output", "log_file", "cwd", "reverse_handoff"):
                    self.assertNotIn(field, item)
                self.assertNotIn("private-prompt-local", json.dumps(payload) + brief)
                if tool == "get_codex_task_status":
                    self.assertEqual(item["latest_event"], {"kind": "turn_done"})
                    self.assertGreater(item["event_count"], 0)

    def test_local_whitelist_redacts_legacy_title_nested_usage_and_unknown_fields(self):
        rid = "local-snapshot"
        self._write_lifecycle_state(
            rid, owner_instance_id=self.manager.owner_instance_id, origin="agent", title="Task TOKEN=fixture-abc",
            model="demo/model", effort="medium", reason_code="timeout", command_count=3,
            pending_question={"question": "private-question"}, new_field="private-new-field",
            usage={"input_tokens": 1, "output_tokens": "private-output", "preview": "private-preview"},
            latest_event={"kind": "commentary", "text": "private-commentary"},
        )
        payload, brief = self._poll("wait_codex_task", run_id=rid)
        self.assertEqual(payload["title"], "Task [redacted]")
        self.assertEqual(payload["usage"], {"input_tokens": 1})
        self.assertEqual(payload["latest_event"], {"kind": "commentary"})
        self.assertEqual(payload["command_count"], 3)
        self.assertEqual(payload["reason_code"], "timeout")
        self.assertIs(payload["has_pending_question"], True)
        self.assertNotIn("private-", json.dumps(payload) + brief)
        self.assertNotIn("fixture-abc", json.dumps(payload) + brief)

    def test_host_scope_user_origin_and_other_instance_remain_strict(self):
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "owner"}):
            owned = self._start("bound")
            user = self._runtime_tool("start_user_task", prompt="private-user", cwd=str(self.workdir))
            self.manager.wait_runs([owned["run_id"], user["run_id"]], timeout=10)
            for tool in self.TOOLS:
                data, _ = self._poll(tool, run_ids=[owned["run_id"], user["run_id"]])
                self.assertIn("result", data["runs"][0])
                self._assert_strict(data["runs"][1])
        for scope in ("other", ""):
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": scope}):
                for tool in self.TOOLS:
                    data, brief = self._poll(tool, run_id=owned["run_id"],
                                             reply_tokens={owned["run_id"]: owned["reply_token"]})
                    self._assert_strict(data["runs"][0] if "runs" in data else data)
                    self.assertNotIn("Task bound", brief)
        unbound = self._start("unbound")
        self.manager.wait_runs([unbound["run_id"]], timeout=10)
        other = mcp_server.RunManager(self.data_dir, self.codex_home)
        try:
            rid = unbound["run_id"]
            self._assert_strict(other.get_status([rid], model_visible=True)["runs"][0])
            self._assert_strict(other.wait_runs([rid], timeout=1, model_visible=True))
            authorized = other.wait_runs([rid], timeout=1, model_visible=True, reply_tokens={rid: unbound["reply_token"]})
            self.assertIn("result", authorized)
        finally:
            other.shutdown()

    def _assert_strict(self, item):
        self.assertIs(item["authorized"], False)
        self.assertEqual(item["reason_code"], "session_scope_mismatch")
        for key in ("title", "model", "tokens_used", "usage", "prompt", "prompt_preview", "task_prompt", "result",
                    "latest_event", "in_flight_command", "pending_question", "has_pending_question", "control_events"):
            self.assertNotIn(key, item)

    def test_batch_tokens_are_run_bound_and_do_not_override_host_isolation(self):
        left, right = self._start("left"), self._start("right")
        a, b = left["run_id"], right["run_id"]
        ta, tb = left["reply_token"], right["reply_token"]
        self.manager.wait_runs([a, b], timeout=10)
        cases = (
            ("both", {"reply_tokens": {a: ta, b: tb}}, {a, b}),
            ("missing", {"reply_tokens": {b: tb}}, {b}),
            ("wrong", {"reply_tokens": {a: ta, b: ta}}, {a}),
            ("swapped", {"reply_tokens": {a: tb, b: ta}}, set()),
            ("invalid-entry", {"reply_tokens": {a: [], b: tb}}, {b}),
            ("single", {"reply_token": tb}, {b}),
            ("fallback", {"reply_token": ta, "reply_tokens": {b: tb}}, {a, b}),
            ("override", {"reply_token": ta, "reply_tokens": {a: tb, b: tb}}, {b}),
        )
        for tool in self.TOOLS:
            for label, credentials, full in cases:
                with self.subTest(tool=tool, case=label):
                    data, brief = self._poll(tool, run_ids=[b, a], **credentials)
                    self.assertEqual([r["run_id"] for r in data["runs"]], [b, a])
                    for item in data["runs"]:
                        self.assertEqual("result" in item, item["run_id"] in full)
                        self.assertNotIn("prompt", item)
                        self.assertEqual(item["tokens_used"], 1350)
                    self.assertFalse(any(token in json.dumps(data) + brief for token in (ta, tb)))

    def test_broker_polling_filters_cursors_events_and_pending_questions_per_run(self):
        from runtime_broker import RuntimeBroker, RuntimeBrokerClient, RuntimeBrokerServer

        broker = RuntimeBroker(self.data_dir)
        original_start = broker.start_managed_turn

        def launch(group_id, **kwargs):
            # 只替换外部 app-server；启动、授权、控制账本和等待均走真实 MCP 与 Broker。
            kwargs["cmd"] = [sys.executable, "-u", "-c", FAKE, str(self.root)]
            return original_start(group_id, **kwargs)

        with RuntimeBrokerServer(self.data_dir, broker=broker), mock.patch.object(broker, "start_managed_turn", launch):
            self.manager.broker = RuntimeBrokerClient(self.data_dir)
            left, right = self._start("left"), self._start("right")
            a, b = left["run_id"], right["run_id"]
            try:
                for item, label in ((left, "left"), (right, "right")):
                    receipt = self._runtime_tool(
                        "steer_codex_task", run_id=item["run_id"], expected_turn_id=item["active_turn_id"],
                        expected_control_seq=0, request_id=f"steer-{label}", prompt=f"private-control-{label}",
                        reply_token=item["reply_token"],
                    )
                    self.assertEqual(receipt["disposition"], "accepted")
                peer = broker._run(b).client
                peer._dispatch_notification("item/started", {
                    "threadId": broker.get_run(b)["thread_id"], "turnId": right["active_turn_id"],
                    "item": {"id": "cmd-active", "type": "commandExecution", "status": "in_progress",
                             "command": "echo private-command-right"},
                })
                eventually(lambda: broker.get_run(b)["in_flight_command"])
                peer.request("test/question", {})
                eventually(lambda: broker.get_run(b)["pending_questions"])
                progress = self._runtime_tool("get_progress_snapshot", run_ids=[a, b])
                self.assertEqual(progress["attention_count"], 1)
                self.assertEqual(progress["items"][1]["attention_kind"], "question_pending")
                self.assertNotIn("Which option?", json.dumps(progress))
                only_a = {a: left["reply_token"], b: left["reply_token"]}
                both = {a: left["reply_token"], b: right["reply_token"]}
                status, _ = self._poll("get_codex_task_status", reply_tokens=only_a)
                self.assertEqual({r["run_id"] for r in status["runs"]}, {a, b})
                with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "foreign"}):
                    hidden, _ = self._poll("get_codex_task_status", reply_tokens=both)
                    self.assertEqual(hidden["runs"], [])
                for tool in self.TOOLS:
                    args = {"run_ids": [a, b], "after_control_seq": {a: 0, b: 0}}
                    restricted, brief = self._poll(tool, **args, reply_tokens=only_a)
                    self.assertEqual(restricted["wake_reason"], "control_changed")
                    self.assertEqual(set(restricted["control_events"]), {a})
                    self.assertIn("private-control-left", json.dumps(restricted["control_events"]))
                    self.assertIs(restricted["runs"][1]["has_pending_question"], True)
                    self.assertEqual(restricted["runs"][1]["command_type"], "command_execution")
                    self.assertNotIn("in_flight_command", restricted["runs"][1])
                    for text in ("private-command-right", "private-control-right", "Which option?"):
                        self.assertNotIn(text, json.dumps(restricted) + brief)
                    full, _ = self._poll(tool, **args, reply_tokens=both)
                    self.assertEqual(full["wake_reason"], "question_pending")
                    self.assertEqual(set(full["control_events"]), {a, b})
                    self.assertEqual(full["runs"][1]["pending_question"]["question_id"], "q1")
                    self.assertEqual(full["runs"][1]["pending_question"]["deadline_at"],
                                     broker.get_run(b)["pending_questions"][0]["deadline_at"])
                    self.assertIn("private-command-right", full["runs"][1]["in_flight_command"])
                # A 的控制游标已读完，B 未获授权的待答问题不能唤醒 A 的长轮询。
                waiting, _ = self._poll(
                    "wait_codex_task", run_ids=[a, b], reply_tokens=only_a, timeout=1,
                    after_control_seq={a: broker.get_run(a)["control_seq"], b: 0},
                )
                self.assertIs(waiting["wait_timed_out"], True)
                self.assertEqual(waiting["wake_reason"], "timeout")
                self.assertNotIn(b, waiting["control_events"])
            finally:
                for rid in (a, b):
                    broker._run(rid).client.request("test/complete", {"status": "interrupted"})
                eventually(lambda: all(broker.get_run(rid)["status"] == "cancelled" for rid in (a, b)))
                self.manager.wait_runs([a, b], timeout=5)

    def test_get_wait_and_stop_tool_schemas(self):
        response = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in response["result"]["tools"]}
        for name in self.TOOLS:
            props = tools[name]["inputSchema"]["properties"]
            self.assertEqual(props["reply_token"]["type"], "string")
            self.assertEqual(props["reply_tokens"]["type"], "object")
            self.assertEqual(props["reply_tokens"]["additionalProperties"]["type"], "string")
        for name in ("start_codex_task", "wait_codex_task", "show_codex_progress"):
            self.assertIn("wake", tools[name]["description"].lower())
        stop = tools["stop_codex_task"]["inputSchema"]
        self.assertNotIn("reason", stop["required"])
        self.assertEqual(stop["properties"]["reason"]["type"], "string")
        self.assertEqual(tools["save_workbench_config"]["inputSchema"]["properties"]["stop_guard"]["type"], "boolean")
