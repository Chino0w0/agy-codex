"""Regression tests for per-run token accounting at the Broker and exec boundaries."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_catalog
import codex_telemetry
from mcp_server import RunManager, RunState


class TestUsageAccounting(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manager = RunManager(self.root / "data", self.root / "source", enable_broker=False)

    def state(self, rid, **kwargs):
        return RunState(run_id=rid, cwd=str(self.root), mode="read-only", config_mode="isolated",
                        model=None, provider=None, effort=None, preset=None, prompt="test", **kwargs)

    @staticmethod
    def view(session, total, last=None):
        return {"status": "done", "thread_id": session, "turn_id": "turn", "finished_at": time.time(),
                "transport": "attached", "telemetry": {"thread/tokenUsage/updated": {
                    "tokenUsage": {"total": total, "last": last},
                }}}

    def mirror(self, state, session, total):
        view = self.view(session, total, {"inputTokens": 21, "outputTokens": 4})
        with (patch.object(self.manager, "_managed_launch_context", return_value=("read-only", {})),
              patch.object(self.manager, "_broker_call", return_value=view) as rpc):
            self.manager._execute_broker(state, "codex", {}, self.root, None,
                                         "original" if state.forked_from_run_id else None, None, {})
        self.assertEqual(rpc.call_args_list[0].args[0], "start_managed_turn")
        self.assertEqual(state.status, "done", state.error)
        return self.manager._load_persisted_state(state.run_id)

    def test_real_mirror_reply_fork_and_followup_ledger_count_only_deltas(self):
        first = self.state("first", backend="broker", thread_group_id="g")
        start = self.mirror(first, "original", {"inputTokens": 4500, "outputTokens": 175,
                                                "cachedInputTokens": 400, "reasoningOutputTokens": 24})
        self.assertEqual(start["thread_total"]["total_tokens"], 4675)
        for fork in (False, True):
            rid, group, sid = ("fork", "g2", "branch") if fork else ("reply", "g", "original")
            child = self.state(rid, backend="broker", thread_group_id=group, turn_index=1 if fork else 2,
                               forked_from_run_id="first" if fork else None, parent_run_id=None if fork else "first")
            summary = self.mirror(child, sid, {"inputTokens": 8500, "outputTokens": 460,
                                               "cachedInputTokens": 900, "reasoningOutputTokens": 45})
            self.assertEqual(summary["tokens_used"], 4285)
            self.assertEqual(summary["thread_total"]["total_tokens"], 8960)
            self.assertEqual(summary["usage"], {"input_tokens": 4000, "output_tokens": 285,
                                                 "cached_input_tokens": 500, "reasoning_output_tokens": 21})
        follow = self.state("follow", backend="broker", thread_group_id="g2", parent_run_id="fork", turn_index=2)
        summary = self.mirror(follow, "branch", {"inputTokens": 8700, "outputTokens": 500,
                                                  "cachedInputTokens": 905, "reasoningOutputTokens": 45})
        self.assertEqual(summary["tokens_used"], 240)
        records = {r["run_id"]: r for r in codex_telemetry.read_ledger_records(self.manager.data_dir)}
        self.assertEqual(records["fork"]["forked_from_run_id"], "first")
        self.assertEqual(records["fork"]["turn_origin"], "agent")
        self.assertEqual(records["fork"]["last_turn_usage"]["total_tokens"], 25)
        self.assertEqual(records["fork"]["thread_total"]["total_tokens"], 8960)
        self.assertEqual(records["fork"]["usage_source"], "thread/tokenUsage/updated:delta")
        stats = codex_telemetry.compute_stats([], data_dir=self.manager.data_dir, time_range="all")
        self.assertEqual(stats["overview"]["total_tokens"], 4675 + 4285 * 2 + 240)

    def test_legacy_scalar_baseline_missing_wrong_group_and_rollback(self):
        self.manager._persist_state(self.state("old", backend="broker", thread_group_id="g", tokens_used=4675,
                                               usage_source="thread/tokenUsage/updated"), force=True)
        def merge(total, *, group="g", parent="old", last=None):
            data = dict(run_id="reply", backend="broker", thread_group_id=group, parent_run_id=parent)
            return self.manager._broker_merge(data, view=self.view("session", {"totalTokens": total}, last))

        scalar = merge(8960)
        self.assertEqual(scalar["tokens_used"], 4285)
        self.assertIsNone(scalar["usage"])
        for values in (dict(total=8960, group="wrong"), dict(total=8960, parent="missing"), dict(total=10)):
            with self.subTest(values=values):
                unknown = merge(**values)
                self.assertIsNone(unknown["tokens_used"])
                self.assertIsNone(unknown["usage"])
                self.assertEqual(merge(last={"inputTokens": 6, "outputTokens": 1}, **values)["tokens_used"], 7)

    def test_repeated_terminal_view_keeps_settled_delta_without_parent_snapshot(self):
        self.manager._persist_state(self.state("old", backend="broker", thread_group_id="g", tokens_used=4675),
                                    force=True)
        view = self.view("session", {"totalTokens": 8960}, {"inputTokens": 7})
        summary = self.manager._broker_merge(dict(run_id="next", backend="broker", thread_group_id="g",
                                                  parent_run_id="old"), view=view)
        self.assertEqual(summary["tokens_used"], 4285)
        # 新数据目录中没有旧父轮，重复读取已结算的相同快照不应降级为 last。
        fresh = RunManager(self.root / "fresh", self.root / "source", enable_broker=False)
        self.assertEqual(fresh._broker_merge(summary, view=view)["tokens_used"], 4285)

    def test_oauth_rollout_snapshot_replaced_by_first_authoritative_event(self):
        home = codex_catalog.get_private_codex_home_by_id(self.manager.data_dir, "oauth-private")
        sid = "01a23b8d-8f28-7050-8f69-fa93c98b121e"
        path = home / "sessions" / "2026" / "12" / "04" / f"rollout-2026-12-04-{sid}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "model_context_window": 10000,
            "total_token_usage": {"input_tokens": 900, "output_tokens": 90, "cached_input_tokens": 500},
            "last_token_usage": {"input_tokens": 100, "output_tokens": 10},
        }}}) + "\n", encoding="utf-8", newline="\n")
        state = self.state("oauth", codex_home_mode="private", runtime_codex_home=home, session_id=sid)
        self.assertFalse(self.manager._backfill_usage_from_private_rollout(state, force=True))
        state.home_id = "oauth-private"
        self.manager._handle_json_event(state, {"type": "turn.started"})
        snapshot = state.to_summary_dict()
        self.assertEqual(snapshot["usage_source"], "private_rollout")
        self.assertEqual(snapshot["tokens_used"], 990)
        self.assertEqual(snapshot["context_tokens"], 100)
        self.assertFalse(state.saw_usage)
        for tokens, expected in ((120, 129), (500, 638)):
            self.manager._handle_json_event(state, {"type": "turn.completed", "usage": {
                "input_tokens": tokens, "output_tokens": 9, "cached_input_tokens": 8,
            }})
            self.assertEqual(state.tokens_used, expected)
            self.assertEqual(state.usage_source, "turn.completed")
        self.assertFalse(self.manager._backfill_usage_from_private_rollout(state, force=True))
        saved = self.manager._load_persisted_state(state.run_id)
        self.assertEqual(saved["tokens_used"], 638)
        self.assertEqual(saved["usage"]["cached_input_tokens"], 16)

    def test_exec_invalid_snapshot_fields_do_not_break_the_next_event(self):
        state = self.state("invalid")
        self.manager._handle_json_event(state, {"type": "event_msg", "usage": {
            "input_tokens": True, "output_tokens": -42, "total_tokens": "junk", "cached_input_tokens": [],
        }})
        self.assertEqual(state.tokens_used, 0)
        self.manager._handle_json_event(state, {"type": "turn.completed", "usage": {"input_tokens": 2}})
        self.assertEqual(state.tokens_used, 2)
