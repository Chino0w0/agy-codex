"""端到端区分宿主身份、展示归组和持有凭据的本地用户界面。"""
from __future__ import annotations

import json
import os
from unittest import mock

try:
    from ._mcp_test_base import McpServerTestBase, mcp_server
except ImportError:
    from _mcp_test_base import McpServerTestBase, mcp_server

import routing_hook


class TestControlSafety(McpServerTestBase):
    def _start(self, prompt, **kwargs):
        return self._runtime_tool("start_codex_task", prompt=prompt, cwd=str(self.workdir), **kwargs)

    def test_add_dir_requires_array_and_exec_stop_requires_authentication(self):
        response = self._call_tool_raw(1, "start_codex_task", {
            "prompt": "check", "cwd": str(self.workdir), "add_dir": "E:/a",
        })
        self.assertIn("add_dir", self._assert_rejected(response))
        self.assertFalse(self.manager._read_groups())
        started = self._start("SLEEP_LONG")
        rid = started["run_id"]
        self.assertEqual(started["backend"], "exec")
        self.assertFalse(self._runtime_tool("show_codex_progress", run_ids=[rid], conversation_id="fake")["items"])
        rejected = self._runtime_tool("stop_codex_task", run_id=rid)
        self.assertEqual(rejected["reason_code"], "session_scope_mismatch")
        self.assertEqual(self.manager._get_summary(rid)["status"], "running")
        accepted = self._runtime_tool("stop_codex_task", run_id=rid, reply_token=started["reply_token"])
        self.assertNotEqual(accepted.get("reason_code"), "session_scope_mismatch")
        self.assertEqual(self.manager.wait_runs([rid], timeout=10)["status"], "cancelled")

    def test_child_dispatch_keeps_root_scope_without_granting_it_control(self):
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "C"}):
            routing_hook.handle_pre_invocation({
                "rootConversationId": "R", "conversationId": "C", "conversationTitle": "child only",
                "workspacePaths": [str(self.workdir)],
            }, self.data_dir)
            before = mcp_server.codex_scope.read_active_scope_meta(self.data_dir)
            self.assertEqual((before["conversation_id"], before["thread_session_id"]), ("R", "C"))
            started = self._start("SLEEP_LONG", conversation_id="C", conversation_title="child only")
            rid = started["run_id"]
            group = self.manager._read_groups()[rid]
            self.assertEqual(group["trusted_owner_session_id"], "C")
            self.assertEqual(started["parent_session_id"], "R")
            self.assertNotEqual(started["parent_session_title"], "child only")
            current = mcp_server.codex_scope.read_active_scope_meta(self.data_dir)
            self.assertEqual(current["seq"], before["seq"] + 1)
            self.assertNotEqual(current["conversation_title"], "child only")
            progress = self._runtime_tool("show_codex_progress", conversation_id="other", run_ids=[rid])
            self.assertEqual(progress["conversation_id"], "R")
            self.assertEqual([i["run_id"] for i in progress["items"]], [rid])
            panel = self._runtime_tool("open_codex_panel", run_id=rid)
            self.assertEqual(panel["scope_session_id"], "R")
            self.assertEqual(panel["runs"][0]["run_id"], rid)
        for foreign in ("", "R", "X"):
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": foreign}):
                progress = self._runtime_tool("show_codex_progress", run_ids=[rid], conversation_id="R")
                self.assertEqual(progress["items"], [])
                denied = self._runtime_tool("stop_codex_task", run_id=rid, reply_token=started["reply_token"])
                self.assertEqual(denied["reason_code"], "session_scope_mismatch")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "C"}):
            self._runtime_tool("stop_codex_task", run_id=rid)
            self.assertEqual(self.manager.wait_runs([rid], timeout=10)["status"], "cancelled")

    def test_model_panel_cannot_promote_itself_or_refetch_a_foreign_head(self):
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "private-scope"}):
            first = self._start("first message", title="private-title", conversation_title="private-conversation")
            rid = first["run_id"]
            self.assertEqual(self.manager.wait_runs([rid], timeout=10)["status"], "done")
            reply = self._runtime_tool("reply_codex_task", run_id=rid, prompt="STILL_INVESTIGATING", request_id="next")
            self.assertTrue(reply["ok"])
            head = reply["run_id"]
            self.assertEqual(self.manager.wait_runs([head], timeout=10)["status"], "error")
        trusted = self.server._call_tool("open_codex_panel", {"run_id": rid}, trusted_ui=True)["structuredContent"]
        self.assertEqual(trusted["groups"][0]["turns"], [rid, head])
        self.assertEqual(trusted["attention_runs"][0]["run_id"], head)
        self.assertEqual(trusted["scope_session_title"], "private-conversation")
        model = self._runtime_tool("open_codex_panel", trusted_ui=True, run_id=rid,
                                   conversation_id="private-scope", reply_token=first["reply_token"])
        self.assertEqual(model["attention_count"], 1)
        self.assertEqual(model["attention_runs"], [])
        self.assertEqual(model["active_sessions"], [])
        self.assertIsNone(model["scope_session_title"])
        self.assertIsNone(model["scope_session_project"])
        self.assertNotIn("private-title", json.dumps(model))
        self.assertNotIn("private-conversation", json.dumps(model))
        self.assertEqual(len(model["groups"]), 2)
        for group in model["groups"]:
            self.assertIs(group["authorized"], False)
            self.assertEqual(group["turns"], [group["head_run_id"]])
        old = next(r for r in model["runs"] if r["run_id"] == rid)
        again = self.manager.group_summaries([old], snapshot_runs=trusted["runs"])
        self.assertNotIn(head, json.dumps(again))
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "other-scope"}):
            own = self._start("STILL_INVESTIGATING", conversation_id="private-scope")
            self.assertEqual(self.manager.wait_runs([own["run_id"]], timeout=10)["status"], "error")
            limited = self._runtime_tool("open_codex_panel", run_id=rid)
            self.assertEqual(limited["scope_session_id"], "other-scope")
            self.assertEqual([r["run_id"] for r in limited["attention_runs"]], [own["run_id"]])
            self.assertNotIn("private-scope", json.dumps(limited))

    def test_local_progress_collapses_unauthorized_multi_turn_details(self):
        first = self._start("check", conversation_id="display")
        rid = first["run_id"]
        self.assertEqual(self.manager.wait_runs([rid], timeout=10)["status"], "done")
        reply = self._runtime_tool("reply_codex_task", run_id=rid, prompt="next", request_id="again",
                                   reply_token=first["reply_token"])
        head = reply["run_id"]
        self.assertEqual(self.manager.wait_runs([head], timeout=10)["status"], "done")
        stale = self._runtime_tool("show_codex_progress", run_ids=[rid], conversation_id="display")
        self.assertEqual(stale["items"], [])
        current = self._runtime_tool("show_codex_progress", run_ids=[head], conversation_id="display")
        self.assertNotIn(rid, json.dumps(current))
        self.assertIsNone(current["conversation_id"])
        self.assertEqual(current["items"][0]["turn_count"], 1)
        self.assertIsNone(current["items"][0]["latest_step"])
