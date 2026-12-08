"""Tests for Codex broker telemetry collection and reporting."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_broker_telemetry  # noqa: E402
import codex_recovery  # noqa: E402
import runtime_broker  # noqa: E402


class _FakeAppServerClient:
    def __init__(self, *, on_notification=None, on_question_pending=None, on_disconnect=None) -> None:
        self.on_notification = on_notification
        self.on_question_pending = on_question_pending
        self.on_disconnect = on_disconnect
        self.thread_start_calls: list[dict] = []
        self.steer_calls: list[tuple[str, str, list]] = []
        self.notification_snapshots: dict = {}
        self.turn_diff_snapshots: dict = {}
        self.process = mock.Mock(poll=mock.Mock(return_value=None))

    def initialize(self) -> dict:
        return {"ok": True}

    def thread_start(self, **kwargs) -> dict:
        self.thread_start_calls.append(dict(kwargs))
        return {"thread": {"id": "thr-eph-1", "turns": []}}

    def turn_start(self, thread_id: str, inputs: list, **kwargs) -> dict:
        return {"turn": {"id": "turn-eph-1", "status": "inProgress"}}

    def turn_steer(self, thread_id: str, turn_id: str, inputs: list) -> dict:
        self.steer_calls.append((thread_id, turn_id, inputs))
        return {"accepted": True, "turnId": turn_id}

    def close(self) -> None:
        pass


class CodexBrokerTelemetryTests(unittest.TestCase):
    def test_normalize_usage_dict_handles_camel_and_snake_and_rejects_bools(self) -> None:
        parsed = codex_broker_telemetry.normalize_usage_dict({
            "inputTokens": 1200,
            "cached_input_tokens": 800,
            "outputTokens": 150,
            "reasoningOutputTokens": True,
            "totalTokens": -1,
        })
        self.assertEqual(parsed, {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 150})
        self.assertIsNone(codex_broker_telemetry.normalize_usage_dict({"inputTokens": True}))

    def test_normalize_token_usage_notification_supports_both_methods_and_aliases(self) -> None:
        camel = codex_broker_telemetry.normalize_token_usage_notification(
            "thread/tokenUsage/updated",
            {
                "tokenUsage": {
                    "last": {"inputTokens": 1000, "cachedInputTokens": 600, "outputTokens": 40},
                    "total": {"inputTokens": 5000, "outputTokens": 200, "totalTokens": 5200},
                    "modelContextWindow": 922000,
                }
            },
        )
        self.assertEqual(camel["last"]["input_tokens"], 1000)
        self.assertEqual(camel["total"]["total_tokens"], 5200)
        self.assertEqual(camel["model_context_window"], 922000)

        legacy = codex_broker_telemetry.normalize_token_usage_notification(
            "codex/event/token_count",
            {
                "payload": {
                    "info": {
                        "last_token_usage": {"input_tokens": 3300, "output_tokens": 70},
                        "total_token_usage": {"input_tokens": 9900, "output_tokens": 210},
                        "model_context_window": 1000000,
                    }
                }
            },
        )
        self.assertEqual(legacy["last"]["input_tokens"], 3300)
        self.assertEqual(legacy["total"]["input_tokens"], 9900)
        self.assertEqual(legacy["model_context_window"], 1000000)

        zero_window = codex_broker_telemetry.normalize_token_usage_notification(
            "thread/tokenUsage/updated",
            {"token_usage": {"model_context_window": 0, "last_token_usage": {"input_tokens": 50}}},
        )
        self.assertIsNone(zero_window["model_context_window"])

    def test_started_in_progress_status_is_normalized(self) -> None:
        for kind in ("commandExecution", "mcpToolCall", "fileChange"):
            for status in ("inProgress", "running", "completed"):
                with self.subTest(kind=kind, status=status):
                    event = codex_broker_telemetry.normalize_broker_item_event(
                        "item/started", {"id": "start", "type": kind, "status": status, "exitCode": 0}, ts=1.0,
                    )["event"]
                    self.assertEqual(event["status"], "in_progress")
                    self.assertIsNone(event.get("exit_code"))

    def test_normalize_broker_item_event_covers_command_mcp_file_commentary_reasoning(self) -> None:
        cmd_start = codex_broker_telemetry.normalize_broker_item_event(
            "item/started",
            {"id": "c1", "type": "commandExecution", "command": "pwsh -Command \"echo sk-secret12345678\""},
            env_secrets=("sk-secret12345678",),
            ts=10.0,
        )
        self.assertTrue(cmd_start["counts_as_command"])
        self.assertNotIn("sk-secret12345678", cmd_start["in_flight_command"])

        mcp_start = codex_broker_telemetry.normalize_broker_item_event(
            "item/started",
            {"id": "m1", "type": "mcpToolCall", "server": "fastctx", "tool": "run"},
            ts=11.0,
        )
        self.assertTrue(mcp_start["counts_as_command"])
        self.assertEqual(mcp_start["in_flight_command"], "mcp:fastctx.run")
        self.assertEqual(mcp_start["event"]["status"], "in_progress")
        self.assertIsNone(mcp_start["event"]["exit_code"])

        mcp_done = codex_broker_telemetry.normalize_broker_item_event(
            "item/completed",
            {
                "id": "m1",
                "type": "mcpToolCall",
                "server": "runtime_identity",
                "tool": "get_runtime_identity",
                "status": "completed",
                "result": {"content": [{"type": "text", "text": json.dumps({"model": "gpt-test", "reasoning_effort": "high"})}]},
            },
            ts=12.0,
        )
        self.assertEqual(mcp_done["observed_model"], "gpt-test")
        self.assertEqual(mcp_done["observed_effort"], "high")

        fc = codex_broker_telemetry.normalize_broker_item_event(
            "item/completed",
            {"id": "f1", "type": "fileChange", "changes": [{"path": "src/app.py", "kind": "modify"}]},
            ts=13.0,
        )
        self.assertEqual(fc["event_kind"], "file_change")
        self.assertEqual(fc["event"]["changes"][0]["path"], "src/app.py")

        commentary = codex_broker_telemetry.normalize_broker_item_event(
            "item/completed",
            {"id": "a1", "type": "agentMessage", "text": "Checking broker logs now."},
            ts=14.0,
        )
        self.assertEqual(commentary["event_kind"], "commentary")

        handoff = codex_broker_telemetry.normalize_broker_item_event(
            "item/completed",
            {"id": "a2", "type": "agentMessage", "text": json.dumps({"status": "done", "summary": "all good"})},
            ts=15.0,
        )
        self.assertIsNone(handoff)

        reasoning = codex_broker_telemetry.normalize_broker_item_event(
            "item/started",
            {"id": "r1", "type": "reasoning"},
            ts=16.0,
        )
        self.assertEqual(reasoning["event_kind"], "phase")
        self.assertEqual(reasoning["phase"], "thinking")

    def test_compute_live_phase_and_steer_unavailable_reason(self) -> None:
        self.assertEqual(codex_broker_telemetry.compute_live_phase("running"), "starting")
        self.assertEqual(codex_broker_telemetry.compute_live_phase("running", saw_reasoning=True), "thinking")
        self.assertEqual(codex_broker_telemetry.compute_live_phase("running", in_flight_command="git status"), "running_command")
        self.assertEqual(codex_broker_telemetry.compute_live_phase("partial"), "completed")
        self.assertEqual(codex_broker_telemetry.compute_live_phase("blocked"), "completed")

        self.assertIsNone(codex_broker_telemetry.format_steer_unavailable_reason({"status": "running", "can_steer_live": True}))
        self.assertIn("原生 Git 速审", codex_broker_telemetry.format_steer_unavailable_reason({"status": "running", "review_target": {"kind": "uncommitted"}}))
        self.assertIn("私有 OAuth", codex_broker_telemetry.format_steer_unavailable_reason({"status": "running", "persist_fallback_reason": "uses auth.json"}))

    def test_ephemeral_broker_run_supports_live_steer_and_mcp_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cwd = Path(tmp) / "repo"
            data_dir.mkdir()
            cwd.mkdir()
            created: list[_FakeAppServerClient] = []

            class _FakePool:
                max_clients = 5
                client_factory = _FakeAppServerClient

                def get_or_create(self, key, *, cmd, cwd, env, lease, on_notification, on_question_pending, on_disconnect):
                    client = _FakeAppServerClient(
                        on_notification=on_notification,
                        on_question_pending=on_question_pending,
                        on_disconnect=on_disconnect,
                    )
                    created.append(client)
                    return client

                def _client_alive(self, client) -> bool:
                    return True

                def release(self, key) -> None:
                    pass

                def shutdown_all(self) -> None:
                    pass

            broker = runtime_broker.RuntimeBroker(data_dir, pool=_FakePool())
            try:
                view = broker.start_managed_turn(
                    "grp-eph",
                    run_id="20261206-000001-abcdef",
                    cwd=cwd,
                    prompt="read-only check",
                    thread_options={"sandbox": "read-only", "ephemeral": True},
                )
                self.assertTrue(view["ephemeral"])
                self.assertEqual(view["live_phase"], "starting")
                self.assertTrue(view["recovery"]["can_steer_live"])
                self.assertTrue(created[0].thread_start_calls[0]["ephemeral"])

                # Steer works even on ephemeral broker run
                receipt = broker.steer_turn(
                    "grp-eph",
                    run_id="20261206-000001-abcdef",
                    expected_turn_id="turn-eph-1",
                    prompt="focus on docs",
                    request_id="req-1",
                    expected_control_seq=0,
                    actor="user",
                )
                self.assertEqual(receipt["disposition"], "accepted")

                # MCP tool call + token count + reasoning delta notifications update telemetry
                created[0].on_notification("item/reasoning/summaryTextDelta", {"threadId": "thr-eph-1", "turnId": "turn-eph-1"})
                created[0].on_notification(
                    "item/started",
                    {"threadId": "thr-eph-1", "turnId": "turn-eph-1", "item": {"id": "mcp1", "type": "mcpToolCall", "server": "fastctx", "tool": "run"}},
                )
                mid = broker.get_run("20261206-000001-abcdef")
                self.assertEqual(mid["live_phase"], "running_command")
                self.assertEqual(mid["in_flight_command"], "mcp:fastctx.run")

                created[0].on_notification(
                    "item/completed",
                    {"threadId": "thr-eph-1", "turnId": "turn-eph-1", "item": {"id": "mcp1", "type": "mcpToolCall", "server": "fastctx", "tool": "run", "status": "completed"}},
                )
                created[0].on_notification(
                    "codex/event/token_count",
                    {
                        "thread_id": "thr-eph-1",
                        "turn_id": "turn-eph-1",
                        "payload": {"info": {"last_token_usage": {"input_tokens": 2500, "output_tokens": 50}, "model_context_window": 922000}},
                    },
                )
                after = broker.get_run("20261206-000001-abcdef")
                self.assertEqual(after["completed_commands"], 1)
                self.assertEqual(after["live_phase"], "thinking")
                self.assertEqual([ev["kind"] for ev in after["telemetry"]["activity_events"]], ["steer", "command", "command"])
                self.assertEqual(after["telemetry"]["activity_events"][0]["actor"], "user")
                self.assertEqual(after["telemetry"]["activity_events"][0]["disposition"], "accepted")
                self.assertEqual(after["telemetry"]["thread/tokenUsage/updated"]["tokenUsage"]["last"]["input_tokens"], 2500)

                # Recovery keeps can_steer_live independent of persist_effective
                rec = codex_recovery.compute_recovery_state(
                    {"run_id": "20261206-000001-abcdef", "status": "running", "session_id": "01960f50-5e72-7000-8000-000000000001", "persist_effective": False},
                    {"head_run_id": "20261206-000001-abcdef"},
                    {"persist_effective": False},
                    authorized=True,
                    worktree_intact=True,
                    policy_matches=True,
                    live_broker_attached=True,
                    active_turn_id="turn-eph-1",
                )
                self.assertTrue(rec["can_steer_live"])
                self.assertEqual(rec["next_action"], "steer")
            finally:
                broker.close()


if __name__ == "__main__":
    unittest.main()
