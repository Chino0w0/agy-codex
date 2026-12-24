#!/usr/bin/env python3
"""Unit tests for `codex_telemetry.py`."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_telemetry  # noqa: E402


class TestTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.codex_home = self.root / ".codex"
        self.data_dir = self.root / "plugin_data"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rollout_and_sqlite_invalid_numbers_are_isolated(self):
        rollout = self.codex_home / "rollout-session.jsonl"
        def event(tokens):
            return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": tokens, "output_tokens": 3},
                "last_token_usage": {"input_tokens": tokens}, "model_context_window": 100,
            }}})

        lines = [event(22), event(True), event("junk"), event(float("nan")), event(float("inf")),
                 '{"bad":' + '[' * 1500 + '0' + ']' * 1500 + '}']
        rollout.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        (self.data_dir / "telemetry-cache.json").write_bytes(b'{"bad":NaN}')
        with sqlite3.connect(self.codex_home / "state_5.sqlite") as db:
            db.execute("CREATE TABLE threads(id TEXT, source TEXT, tokens_used, updated_at, rollout_path TEXT)")
            db.executemany("INSERT INTO threads VALUES(?, ?, ?, ?, ?)", [
                ("bad", '{"subagent":NaN}', "oops", float("inf"), ""),
                ("ok", "user", 7, time.time(), str(rollout)),
            ])
        db.close()
        rows = codex_telemetry.read_local_codex_sessions(self.codex_home, self.data_dir)["sessions"]
        sessions = {r["thread_id"]: r for r in rows}
        self.assertEqual(sessions["bad"]["updated_at"], 0.0)
        self.assertEqual(sessions["bad"]["tokens_used"], 0)
        self.assertEqual(sessions["ok"]["tokens_used"], 25)
        detail = codex_telemetry.get_local_session_detail(self.codex_home, self.data_dir, "ok")
        self.assertEqual(detail["context_percent"], 22.0)
        json.dumps(detail, allow_nan=False)

    def test_ledger_upsert_survives_bad_bytes_and_rejects_nan(self):
        path = self.data_dir / codex_telemetry.LEDGER_FILENAME
        path.write_bytes(b'{"run_id":"before"}\n\xff\n{"run_id":"after"}\n')
        codex_telemetry.append_ledger_record(self.data_dir, {"run_id": "new", "tokens_used": 7})
        records, corrupt = codex_telemetry.read_ledger_records_with_diagnostics(self.data_dir)
        self.assertEqual(([r["run_id"] for r in records], corrupt), (["before", "after", "new"], 0))
        previous = path.read_bytes()
        with self.assertRaises(ValueError):
            codex_telemetry.append_ledger_record(self.data_dir, {"run_id": "broken", "duration_sec": float("nan")})
        self.assertEqual(path.read_bytes(), previous)

    def test_ledger_refuses_linked_files_and_locks(self):
        target = self.data_dir / "outside.txt"
        target.write_bytes(b"original")
        for name in (codex_telemetry.LEDGER_FILENAME, ".stats-ledger.lock"):
            parent = self.data_dir / name.strip(".")
            parent.mkdir()
            try:
                (parent / name).symlink_to(target)
            except OSError as exc:
                self.skipTest(f"Symlinks unavailable: {exc}")
            with self.assertRaises(OSError):
                codex_telemetry.append_ledger_record(parent, {"run_id": "new"})
            self.assertEqual(target.read_bytes(), b"original")

    def test_stats_bad_numbers_rejected_before_aggregation_and_cache_rates_clamped(self):
        valid = dict(run_id="good", started_at=time.time(), status="done", duration_sec=1.5,
                     usage={"input_tokens": 10, "cached_input_tokens": 20, "output_tokens": 2})
        records = [valid, None, [], {"started_at": 1e100}]
        for bad in (True, -1, "n/a", float("nan"), float("inf")):
            records.extend([dict(valid, tokens_used=bad), dict(valid, duration_sec=bad),
                            dict(valid, started_at=bad), dict(valid, usage={"input_tokens": bad})])
        stats = codex_telemetry.compute_stats(records, self.codex_home, self.data_dir, time_range="all")
        self.assertEqual(stats["overview"]["total_items"], 1)
        self.assertEqual(stats["overview"]["total_tokens"], 12)
        self.assertEqual(stats["overview"]["avg_duration_sec"], 1.5)
        self.assertEqual(stats["overview"]["cache_hit_rate"], 100.0)
        for axis in ("by_model", "by_provider", "by_role", "by_effort"):
            self.assertEqual(stats[axis][0]["cache_hit_rate"], 100.0)
        json.dumps(stats, allow_nan=False)

    def test_missing_sqlite_graceful_degradation(self) -> None:
        now = time.time()
        plugin_runs = [
            {
                "run_id": "r1",
                "status": "done",
                "started_at": now - 30,
                "duration_sec": 12.5,
                "model": "m1",
                "provider": "p1",
                "effort": "high",
                "tokens_used": 1200,
                "usage": {
                    "input_tokens": 1000,
                    "cached_input_tokens": 400,
                    "output_tokens": 200,
                    "reasoning_output_tokens": 50,
                },
            }
        ]
        stats = codex_telemetry.compute_stats(
            plugin_runs, self.codex_home, self.data_dir, scope="all", time_range="7d"
        )
        self.assertEqual(stats["overview"]["total_items"], 1)
        self.assertEqual(stats["overview"]["total_tokens"], 1200)
        self.assertEqual(stats["overview"]["cache_hit_rate"], 40.0)
        self.assertEqual(stats["overview"]["success_rate"], 100.0)
        self.assertTrue(len(stats["warnings"]) >= 1)

    def test_sqlite_jsonl_enrichment_dedup_and_detail(self) -> None:
        now = time.time()
        now_ms = int(now * 1000)

        rollout_user = self.codex_home / "sessions" / "rollout-user.jsonl"
        rollout_user.parent.mkdir(parents=True, exist_ok=True)
        rollout_lines = [
            {"type": "session_meta", "payload": {"id": "thr-user-1"}},
            {"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "high", "cwd": "E:\\Proj"}},
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "Inspect telemetry pipeline."},
            },
            {
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "Checked pipeline and found no issues."},
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 5000,
                            "output_tokens": 500,
                            "reasoning_output_tokens": 100,
                            "total_tokens": 10500,
                        },
                        "last_token_usage": {
                            "input_tokens": 4000,
                            "cached_input_tokens": 2000,
                            "output_tokens": 200,
                            "reasoning_output_tokens": 50,
                            "total_tokens": 4200,
                        },
                        "model_context_window": 100000,
                    },
                },
            },
        ]
        rollout_user.write_text(
            "\n".join(json.dumps(x) for x in rollout_lines) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        db_path = self.codex_home / "state_5.sqlite"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT,
                created_at INTEGER,
                updated_at INTEGER,
                created_at_ms INTEGER,
                updated_at_ms INTEGER,
                source TEXT,
                model_provider TEXT,
                cwd TEXT,
                title TEXT,
                tokens_used INTEGER,
                model TEXT,
                reasoning_effort TEXT,
                thread_source TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE thread_spawn_edges (
                parent_thread_id TEXT,
                child_thread_id TEXT,
                status TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "thr-user-1",
                str(rollout_user),
                int(now - 60),
                int(now - 10),
                now_ms - 60000,
                now_ms - 10000,
                "cli",
                "custom",
                "\\\\?\\E:\\AgentProject\\Demo",
                "User session",
                999,  # overridden by rollout total_token_usage
                "gpt-6.2-sol",
                "high",
                "user",
            ),
        )
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "thr-sub-1",
                "",
                int(now - 50),
                int(now - 20),
                now_ms - 50000,
                now_ms - 20000,
                '{"subagent":{"thread_spawn":{"parent_thread_id":"thr-user-1"}}}',
                "custom",
                "\\\\?\\E:\\AgentProject\\Demo",
                "Subagent task",
                2000,
                "gpt-6.2-sol",
                "low",
                "subagent",
            ),
        )
        # Thread belonging to a plugin run (must be deduplicated out of codex_local!)
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "thr-plugin-dup",
                "",
                int(now - 40),
                int(now - 5),
                now_ms - 40000,
                now_ms - 5000,
                "exec",
                "custom",
                "E:\\AgentProject\\Demo",
                "Plugin dup",
                3000,
                "gpt-6.2-sol",
                "medium",
                "user",
            ),
        )
        conn.execute(
            "INSERT INTO thread_spawn_edges VALUES (?, ?, ?)",
            ("thr-user-1", "thr-sub-1", "closed"),
        )
        conn.commit()
        conn.close()

        # Verify session listing & Windows \\?\ normalization
        local = codex_telemetry.read_local_codex_sessions(self.codex_home, self.data_dir)
        self.assertEqual(len(local["sessions"]), 3)
        u_sess = next(s for s in local["sessions"] if s["thread_id"] == "thr-user-1")
        self.assertEqual(u_sess["cwd"], "E:\\AgentProject\\Demo")
        self.assertEqual(u_sess["tokens_used"], 10500)
        # Cache file created
        self.assertTrue((self.data_dir / "telemetry-cache.json").is_file())

        # Detail view: context_percent from last_token_usage (4000 / 100000 = 4.0%) + spawn tree + snippets
        detail = codex_telemetry.get_local_session_detail(self.codex_home, self.data_dir, "thr-user-1")
        self.assertEqual(detail["context_percent"], 4.0)
        self.assertEqual(len(detail["child_details"]), 1)
        self.assertEqual(detail["child_details"][0]["thread_id"], "thr-sub-1")
        self.assertEqual(len(detail["snippets"]), 2)

        # Stats with dedup against plugin run sharing session_id="thr-plugin-dup"
        plugin_runs = [
            {
                "run_id": "run-1",
                "session_id": "thr-plugin-dup",
                "status": "done",
                "started_at": now - 40,
                "duration_sec": 10.0,
                "model": "gpt-6.2-sol",
                "provider": "custom",
                "effort": "medium",
                "tokens_used": 3000,
                "usage": {
                    "input_tokens": 2500,
                    "cached_input_tokens": 1000,
                    "output_tokens": 500,
                    "reasoning_output_tokens": 0,
                },
            },
            {
                "run_id": "run-2",
                "status": "error",
                "started_at": now - 20,
                "duration_sec": 4.0,
                "model": "other-m",
                "provider": "custom",
                "effort": "low",
                "tokens_used": 500,
                "error": "boom",
            },
        ]
        stats_all = codex_telemetry.compute_stats(
            plugin_runs, self.codex_home, self.data_dir, scope="all", time_range="7d"
        )
        # 2 plugin runs + 2 non-dup local threads (thr-user-1, thr-sub-1) = 4
        self.assertEqual(stats_all["overview"]["total_items"], 4)
        self.assertEqual(stats_all["overview"]["plugin_run_count"], 2)
        self.assertEqual(stats_all["overview"]["local_user_session_count"], 1)
        self.assertEqual(stats_all["overview"]["local_subagent_count"], 1)
        # Total tokens = 3000 + 500 + 10500 + 2000 = 16000
        self.assertEqual(stats_all["overview"]["total_tokens"], 16000)
        # Success rate & avg duration strictly over plugin runs: 1/2 = 50.0%, (10+4)/2 = 7.0
        self.assertEqual(stats_all["overview"]["success_rate"], 50.0)
        self.assertEqual(stats_all["overview"]["avg_duration_sec"], 7.0)
        # Cache hit rate over items with detailed input_tokens: (1000+5000)/(2500+10000) = 6000/12500 = 48.0%
        self.assertEqual(stats_all["overview"]["cache_hit_rate"], 48.0)

        # Scope codex_local strictly excludes thr-plugin-dup
        stats_local = codex_telemetry.compute_stats(
            plugin_runs, self.codex_home, self.data_dir, scope="codex_local", time_range="7d"
        )
        self.assertEqual(stats_local["overview"]["total_items"], 2)
        self.assertIsNone(stats_local["overview"]["success_rate"])
        self.assertIsNone(stats_local["overview"]["avg_duration_sec"])

    def test_default_antigravity_scope_ignores_sqlite_and_tracks_sessions_roles_archive(self) -> None:
        now = time.time()
        # Seed a local SQLite DB with a large token count; default scope="antigravity" must ignore it
        db_path = self.codex_home / "state_5.sqlite"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT,
                created_at INTEGER,
                updated_at INTEGER,
                created_at_ms INTEGER,
                updated_at_ms INTEGER,
                source TEXT,
                model_provider TEXT,
                cwd TEXT,
                title TEXT,
                tokens_used INTEGER,
                model TEXT,
                reasoning_effort TEXT,
                thread_source TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "thr-local-ignored",
                "",
                int(now - 30),
                int(now - 10),
                int((now - 30) * 1000),
                int((now - 10) * 1000),
                "cli",
                "openai",
                "E:\\Demo",
                "Local CLI session",
                99999,
                "gpt-5.2-codex",
                "high",
                "user",
            ),
        )
        conn.commit()
        conn.close()

        runs_dir = self.data_dir / "runs"
        plugin_runs = [
            {
                "run_id": "r-a1",
                "status": "done",
                "started_at": now - 120,
                "finished_at": now - 100,
                "closed_at": now - 90,
                "duration_sec": 20.0,
                "model": "m1",
                "provider": "p1",
                "effort": "high",
                "role": "coding",
                "parent_session_id": "conv-a",
                "parent_session_title": "Session A",
                "tokens_used": 1000,
                "usage": {
                    "input_tokens": 800,
                    "cached_input_tokens": 400,
                    "output_tokens": 200,
                    "reasoning_output_tokens": 30,
                },
            },
            {
                "run_id": "r-a2",
                "status": "done",
                "started_at": now - 80,
                "finished_at": now - 60,
                "closed_at": now - 50,
                "duration_sec": 20.0,
                "model": "m1",
                "provider": "p1",
                "effort": "medium",
                "role": "review",
                "parent_session_id": "conv-a",
                "parent_session_title": "Session A",
                "tokens_used": 600,
                "usage": {
                    "input_tokens": 500,
                    "cached_input_tokens": 250,
                    "output_tokens": 100,
                    "reasoning_output_tokens": 10,
                },
            },
            {
                "run_id": "r-b1",
                "status": "done",
                "started_at": now - 40,
                "finished_at": now - 20,
                "duration_sec": 20.0,
                "model": "m2",
                "provider": "p1",
                "effort": "low",
                "role": "coding",
                "parent_session_id": "conv-b",
                "parent_session_title": "Session B",
                "tokens_used": 500,
            },
        ]
        for run in plugin_runs:
            rdir = runs_dir / run["run_id"]
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "state.json").write_text(json.dumps(run), encoding="utf-8", newline="\n")
            (rdir / "events.jsonl").write_text('{"seq":1,"kind":"status"}\n', encoding="utf-8", newline="\n")

        # Default scope must be "antigravity"
        stats = codex_telemetry.compute_stats(
            plugin_runs, self.codex_home, self.data_dir, time_range="7d"
        )
        self.assertEqual(stats["scope"], "antigravity")
        ov = stats["overview"]
        self.assertEqual(ov["plugin_run_count"], 3)
        self.assertEqual(ov["local_user_session_count"], 0)
        self.assertEqual(ov["local_subagent_count"], 0)
        self.assertEqual(ov["total_tokens"], 2100)
        self.assertEqual(ov["session_count"], 2)
        self.assertGreaterEqual(ov["archive_24h_count"], 2)
        self.assertGreater(ov["archive_storage_bytes"], 0)

        by_role = {row["name"]: row for row in stats["by_role"]}
        self.assertIn("coding", by_role)
        self.assertIn("review", by_role)
        self.assertEqual(by_role["coding"]["count"], 2)
        self.assertEqual(by_role["coding"]["tokens"], 1500)
        self.assertEqual(by_role["review"]["count"], 1)
        self.assertEqual(by_role["review"]["tokens"], 600)

        # Ensure zero cost/price fields anywhere in stats keys
        def collect_keys(obj: object) -> set[str]:
            keys: set[str] = set()
            if isinstance(obj, dict):
                for k, v in obj.items():
                    keys.add(str(k).lower())
                    keys.update(collect_keys(v))
            elif isinstance(obj, list):
                for item in obj:
                    keys.update(collect_keys(item))
            return keys

        all_keys = collect_keys(stats)
        for forbidden in ("cost", "price", "usd", "amount"):
            self.assertFalse(any(forbidden in k for k in all_keys), f"Unexpected cost key matching {forbidden}")

    def test_ledger_append_and_read_dedup_by_run_id(self) -> None:
        now = time.time()
        codex_telemetry.append_ledger_record(
            self.data_dir,
            {
                "run_id": "run-dup",
                "status": "done",
                "started_at": now - 100,
                "tokens_used": 1000,
                "role": "coding",
            },
        )
        codex_telemetry.append_ledger_record(
            self.data_dir,
            {
                "run_id": "run-dup",
                "status": "done",
                "started_at": now - 100,
                "tokens_used": 2200,
                "closed": True,
                "closed_at": now,
                "role": "coding",
            },
        )
        codex_telemetry.append_ledger_record(
            self.data_dir,
            {
                "run_id": "run-other",
                "status": "error",
                "started_at": now - 50,
                "tokens_used": 300,
                "role": "debug",
            },
        )

        ledger_lines = [
            ln
            for ln in (self.data_dir / "stats-ledger.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        self.assertEqual(len(ledger_lines), 2, f"Expected exact 2 upserted lines on disk, got: {ledger_lines!r}")

        records = codex_telemetry.read_ledger_records(self.data_dir)
        self.assertEqual(len(records), 2)
        by_id = {r["run_id"]: r for r in records}
        self.assertEqual(by_id["run-dup"]["tokens_used"], 2200)
        self.assertTrue(by_id["run-dup"]["closed"])
        self.assertEqual(by_id["run-other"]["status"], "error")

    def test_prune_expired_runs_archives_to_ledger_and_compute_stats_includes_it(self) -> None:
        now = time.time()
        runs_dir = self.data_dir / "runs"

        expired_run = {
            "run_id": "run-expired",
            "status": "done",
            "started_at": now - 30 * 3600,
            "finished_at": now - 29 * 3600,
            "duration_sec": 15.0,
            "model": "m-old",
            "provider": "p1",
            "effort": "medium",
            "role": "coding",
            "parent_session_id": "conv-old",
            "tokens_used": 1500,
        }
        fresh_run = {
            "run_id": "run-fresh",
            "status": "done",
            "started_at": now - 2 * 3600,
            "finished_at": now - 1 * 3600,
            "duration_sec": 8.0,
            "model": "m-new",
            "provider": "p1",
            "effort": "high",
            "role": "review",
            "parent_session_id": "conv-new",
            "tokens_used": 500,
        }
        running_old_run = {
            "run_id": "run-running-old",
            "status": "running",
            "started_at": now - 48 * 3600,
            "model": "m-new",
            "provider": "p1",
            "effort": "high",
            "role": "coding",
            "parent_session_id": "conv-new",
            "tokens_used": 200,
        }

        for r in (expired_run, fresh_run, running_old_run):
            rdir = runs_dir / r["run_id"]
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "state.json").write_text(json.dumps(r), encoding="utf-8", newline="\n")
            (rdir / "events.jsonl").write_text('{"seq":1,"kind":"status"}\n', encoding="utf-8", newline="\n")

        expired_run.update(codex_home_mode="private", session_id="12345678-abcd-1234-beef-123456789012")
        (runs_dir / "run-expired" / "state.json").write_text(json.dumps(expired_run), encoding="utf-8")
        for rid, pinned in (("disk-pin", True), ("argument-pin", False), ("protected", False)):
            path = runs_dir / rid / "state.json"
            path.parent.mkdir()
            path.write_text(json.dumps({**expired_run, "run_id": rid, "pinned": pinned}), encoding="utf-8")
        rolled_back = runs_dir / "rolled-back" / "state.json"
        rolled_back.parent.mkdir()
        rolled_back.write_text(json.dumps({**expired_run, "launch_rolled_back": True,
                                          "session_id": "12345678-abcd-1234-beef-123456789013"}), encoding="utf-8")
        pruned = codex_telemetry.prune_expired_runs(
            self.data_dir, retention_hours=24, pinned_run_ids={"argument-pin"}, protected_run_ids={"protected"},
        )
        self.assertEqual(pruned, {"pruned": 2, "pruned_run_ids": ["rolled-back", "run-expired"],
                                  "private_session_ids": [expired_run["session_id"]]})
        self.assertFalse(rolled_back.parent.exists())
        for rid in ("disk-pin", "argument-pin", "protected"):
            self.assertTrue((runs_dir / rid / "state.json").is_file())

        self.assertFalse((runs_dir / "run-expired").exists())
        self.assertTrue((runs_dir / "run-fresh").is_dir())
        self.assertTrue((runs_dir / "run-running-old").is_dir())
        self.assertTrue((self.data_dir / "stats-ledger.jsonl").is_file())

        ledger = codex_telemetry.read_ledger_records(self.data_dir)
        self.assertEqual([r.get("run_id") for r in ledger], ["run-expired"])

        stats = codex_telemetry.compute_stats(
            [fresh_run, running_old_run], self.codex_home, self.data_dir, time_range="7d"
        )
        self.assertEqual(stats["overview"]["plugin_run_count"], 3)
        self.assertEqual(stats["overview"]["total_tokens"], 2200)

    def test_private_session_cleanup_requires_managed_home_and_valid_uuid(self) -> None:
        catalog = codex_telemetry.codex_catalog
        sid = "12345678-abcd-1234-beef-123456789012"
        name = f"rollout-2026-12-01-{sid.upper()}.jsonl"
        unrelated = f"rollout-{sid}.txt"
        private = catalog.get_private_codex_home(self.data_dir)
        personal = self.codex_home / "sessions" / name
        personal.parent.mkdir()
        personal.touch()
        rollout = private / "sessions" / "2026" / "12" / "01" / name
        rollout.parent.mkdir(parents=True)
        rollout.touch()
        self.assertEqual(codex_telemetry.delete_private_codex_sessions(self.data_dir, [sid]), 0)
        marker = {"plugin": "agy-codex", "schema": 1, "kind": "private-codex-home", "created_at": "2026-01-01T00:00:00Z"}
        (private / catalog.PRIVATE_CODEX_HOME_MARKER).write_text(json.dumps(marker), encoding="utf-8")
        unsafe = rollout.with_name("rollout-not-a-uuid.jsonl")
        unsafe.touch()
        rollout.with_name(unrelated).touch()
        (private / name).touch()  # Never scan outside sessions/.
        try:
            (private / "sessions" / "outside").symlink_to(personal.parent, target_is_directory=True)
        except OSError:  # Windows sandbox may disallow creating symbolic links.
            pass
        self.assertEqual(codex_telemetry.delete_private_codex_sessions(self.data_dir, ["not-a-uuid", "../" + sid]), 0)
        self.assertEqual(codex_telemetry.delete_private_codex_sessions(self.data_dir, [sid, sid.upper()]), 1)
        self.assertFalse(rollout.exists())
        for path in (personal, unsafe, rollout.with_name(unrelated), private / name):
            self.assertTrue(path.is_file(), path)

    def test_private_session_cleanup_refuses_directory_identity_swap(self) -> None:
        catalog = codex_telemetry.codex_catalog
        sid = "12345678-abcd-1234-beef-123456789012"
        sessions = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        directory = sessions / "2026"
        directory.mkdir(parents=True)
        rollout = directory / f"rollout-{sid}.jsonl"
        rollout.write_text("original", encoding="utf-8")
        before = codex_telemetry._unlink_verified_rollout
        lstat = Path.lstat

        def swap_directory_identity(child, identity, directories, fd):
            def changed_lstat(path, *args, **kwargs):
                info = lstat(path, *args, **kwargs)
                if path == child.parent:
                    return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=info.st_ino + 1)
                return info

            # Keep file identity unchanged so only the parent identity check can refuse the unlink.
            with patch.object(Path, "lstat", changed_lstat):
                return before(child, identity, directories, fd)

        with (patch.object(codex_telemetry, "_unlink_verified_rollout", side_effect=swap_directory_identity) as hook,
              patch.object(os, "unlink", wraps=os.unlink) as unlink):
            self.assertEqual(codex_telemetry.delete_private_codex_sessions(self.data_dir, [sid]), 0)
            hook.assert_called_once()
            unlink.assert_not_called()
        self.assertEqual(rollout.read_text(encoding="utf-8"), "original")

    def test_private_session_cleanup_refuses_file_identity_swap(self) -> None:
        catalog = codex_telemetry.codex_catalog
        sid = "87654321-abcd-1234-beef-123456789012"
        sessions = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        directory = sessions / "2026"
        directory.mkdir(parents=True)
        rollout = directory / f"rollout-{sid}.jsonl"
        rollout.write_text("original", encoding="utf-8")
        before = codex_telemetry._unlink_verified_rollout

        def swap_file_before_unlink(child, identity, directories, fd):
            replacement = child.with_name("replacement.tmp")
            replacement.write_text("victim", encoding="utf-8")
            os.replace(replacement, child)
            # Passing original identity must fail against the newly swapped file object.
            return before(child, identity, directories, fd)

        with patch.object(codex_telemetry, "_unlink_verified_rollout", side_effect=swap_file_before_unlink) as hook:
            self.assertEqual(codex_telemetry.delete_private_codex_sessions(self.data_dir, [sid]), 0)
            hook.assert_called_once()
        self.assertEqual(rollout.read_text(encoding="utf-8"), "victim")

    def test_private_session_cleanup_refuses_moved_directory_outside_sessions(self) -> None:
        catalog = codex_telemetry.codex_catalog
        sid = "99999999-abcd-1234-beef-123456789012"
        sessions = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        directory = sessions / "2026"
        directory.mkdir(parents=True)
        rollout = directory / f"rollout-{sid}.jsonl"
        rollout.write_text("do-not-delete", encoding="utf-8")
        outside_dir = self.root / "outside-2026"
        before = codex_telemetry._unlink_verified_rollout

        def move_dir_outside(child, identity, directories, fd):
            directory.rename(outside_dir)
            # Even if called with the moved path or original path, cleanup must refuse to delete outside sessions.
            moved_res = before(outside_dir / child.name, identity, directories, fd)
            orig_res = before(child, identity, directories, fd)
            return bool(moved_res or orig_res)

        with patch.object(codex_telemetry, "_unlink_verified_rollout", side_effect=move_dir_outside) as hook:
            self.assertEqual(codex_telemetry.delete_private_codex_sessions(self.data_dir, [sid]), 0)
            hook.assert_called_once()
        self.assertEqual((outside_dir / f"rollout-{sid}.jsonl").read_text(encoding="utf-8"), "do-not-delete")

    @unittest.skipUnless(os.name == "nt", "Windows NTFS directory handle DELETE exclusion")
    def test_private_session_cleanup_pins_directory_against_concurrent_delete(self) -> None:
        import ctypes
        import ctypes.wintypes as wt

        catalog = codex_telemetry.codex_catalog
        sid = "77777777-abcd-1234-beef-123456789012"
        sessions = catalog.ensure_private_codex_home(self.data_dir, self.codex_home) / "sessions"
        directory = sessions / "2026"
        directory.mkdir(parents=True)
        rollout = directory / f"rollout-{sid}.jsonl"
        rollout.write_text("pinned", encoding="utf-8")
        outside_dir = self.root / "moved-while-pinned"
        before = codex_telemetry._unlink_verified_rollout
        orig_lstat = Path.lstat
        checked = {"delete_err": None, "rename_blocked": False}

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
        k32.CreateFileW.restype = wt.HANDLE
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        inv = ctypes.c_void_p(-1).value

        def verify_pinned_during_unlink(child, identity, directories, fd):
            def lstat_while_pinned(path, *args, **kwargs):
                if path == child.parent and checked["delete_err"] is None:
                    h_del = k32.CreateFileW(str(child.parent), 0x00010000, 0x7, None, 3, 0x02000000, None)
                    if h_del not in (None, 0, inv):
                        k32.CloseHandle(h_del)
                        checked["delete_err"] = 0
                    else:
                        checked["delete_err"] = ctypes.get_last_error()
                    try:
                        child.parent.rename(outside_dir)
                    except PermissionError:
                        checked["rename_blocked"] = True
                return orig_lstat(path, *args, **kwargs)

            with patch.object(Path, "lstat", lstat_while_pinned):
                return before(child, identity, directories, fd)

        with patch.object(codex_telemetry, "_unlink_verified_rollout", side_effect=verify_pinned_during_unlink):
            self.assertEqual(codex_telemetry.delete_private_codex_sessions(self.data_dir, [sid]), 1)
        self.assertEqual(checked["delete_err"], 32)  # ERROR_SHARING_VIOLATION
        self.assertTrue(checked["rename_blocked"])
        self.assertFalse(rollout.exists())
        self.assertFalse(outside_dir.exists())

    def test_partial_status_counted_as_non_done_issue(self) -> None:
        now = time.time()
        plugin_runs = [
            {
                "run_id": "run-partial-1",
                "status": "partial",
                "started_at": now - 30,
                "duration_sec": 9.5,
                "model": "m1",
                "provider": "p1",
                "effort": "high",
                "tokens_used": 900,
                "error": "Only updated backend; tests pending",
            }
        ]
        stats = codex_telemetry.compute_stats(
            plugin_runs, self.codex_home, self.data_dir, scope="antigravity", time_range="7d"
        )
        self.assertEqual(stats["overview"]["done_count"], 0)
        self.assertEqual(stats["overview"]["error_count"], 1)
        self.assertEqual(stats["overview"]["success_rate"], 0.0)
        self.assertTrue(
            any(err.get("run_id") == "run-partial-1" for err in stats["recent_errors"]),
            f"Expected run-partial-1 in recent_errors, got: {stats['recent_errors']!r}",
        )

    def test_ledger_preserves_session_source_unicode_sep_and_dim_success_rate(self) -> None:
        now = time.time()
        codex_telemetry.append_ledger_record(
            self.data_dir,
            {
                "run_id": "run-unicode-1",
                "source": "cli",
                "session_id": "sess-cli-42",
                "title": "Line\u2028Break\u2029Title",
                "status": "done",
                "started_at": now - 60,
                "finished_at": now - 30,
                "tokens_used": 500,
                "role": "coding",
            },
        )
        raw_lines = [
            ln
            for ln in (self.data_dir / "stats-ledger.jsonl").read_text(encoding="utf-8").split("\n")
            if ln.strip()
        ]
        self.assertEqual(len(raw_lines), 1)
        recs = codex_telemetry.read_ledger_records(self.data_dir)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["session_id"], "sess-cli-42")
        self.assertEqual(recs[0]["source"], "cli")
        self.assertEqual(recs[0]["title"], "Line\u2028Break\u2029Title")

        running_only = [
            {
                "run_id": "run-live-1",
                "status": "running",
                "started_at": now - 10,
                "model": "m-live",
                "provider": "p1",
                "effort": "high",
                "role": "coding",
                "tokens_used": 0,
            }
        ]
        stats_live = codex_telemetry.compute_stats(
            running_only, self.codex_home, self.data_dir, scope="antigravity", time_range="7d"
        )
        live_model = next(r for r in stats_live["by_model"] if r["name"] == "m-live")
        self.assertEqual(live_model["done_count"], 0)
        self.assertIsNone(live_model["success_rate"])

    def test_stats_v2_status_and_reliability(self) -> None:
        now = time.time()
        statuses = ("done", "blocked", "partial", "error", "cancelled", "running", "novel-status")
        runs = [
            {
                "run_id": status, "status": status, "started_at": now,
                "model": "m1", "provider": "p1", "effort": "high", "role": "coding",
            }
            for status in statuses
        ]
        runs[0].update(origin="user", raw=True)
        runs[1]["raw"] = True
        stats = codex_telemetry.compute_stats(runs, self.codex_home, self.data_dir, time_range="all")
        overview = stats["overview"]
        self.assertEqual(stats["stats_version"], 2)
        counts = dict.fromkeys(statuses[:5], 1)
        self.assertEqual(overview["counts_by_status"], {**counts, "running": 1, "unknown": 1})
        self.assertEqual(overview["execution_reliability"], {"numerator": 3, "denominator": 4, "pct": 75.0})
        self.assertEqual(overview["error_count"], 3)
        for key in ("blocked_count", "partial_count", "technical_error_count", "unknown_count", "user_direct_count"):
            self.assertEqual(overview[key], 1, key)
        self.assertEqual(overview["raw_count"], 2)
        self.assertEqual([e["status"] for e in stats["recent_technical_errors"]], ["error"])
        self.assertEqual({e["status"] for e in stats["recent_blocked"]}, {"blocked", "partial"})
        self.assertEqual({e["status"] for e in stats["recent_errors"]}, {"blocked", "partial", "error"})
        for bucket in ("daily", "by_model", "by_provider", "by_effort", "by_role"):
            row, = stats[bucket]
            self.assertEqual(row["counts_by_status"], counts, bucket)
            self.assertEqual(row["execution_reliability_pct"], 75.0, bucket)

    def test_stats_v2_zero_denominators(self) -> None:
        runs = [{"run_id": "active", "status": "running", "started_at": time.time()}]
        stats = codex_telemetry.compute_stats(runs, self.codex_home, self.data_dir, time_range="all")
        no_sample = {"numerator": 0, "denominator": 0, "pct": None}
        self.assertEqual(stats["overview"]["execution_reliability"], no_sample)
        self.assertEqual(stats["overview"]["first_pass"], {**no_sample, "unknown_groups": 0})
        self.assertIsNone(stats["daily"][0]["execution_reliability_pct"])
        self.assertIsNone(stats["by_model"][0]["execution_reliability_pct"])

    def test_stats_v2_corrupt_ledger_lines_are_skipped_independently(self) -> None:
        ledger = self.data_dir / codex_telemetry.LEDGER_FILENAME
        ledger.write_bytes(b"\n".join((
            b'{"run_id":"before","status":"done","tokens_used":"10"}',
            b'{"run_id":"bad-byte","title":"\xff"}',
            b'{"run_id":"bad-json"',
            b'{"run_id":"bad-ts","started_at":"not-a-number"}',
            b'{"run_id":"bad-usage","usage":{"input_tokens":[]}}',
            b'{"run_id":"bad-date-range","started_at":1e100}',
            b'[]',
            b'{"run_id":"before","tokens_used":"invalid"}',
            b'{"run_id":"after","status":"error","tokens_used":15}',
            b'',
        )))
        original = ledger.read_bytes()
        records, corrupt_count = codex_telemetry.read_ledger_records_with_diagnostics(self.data_dir)
        self.assertEqual(corrupt_count, 7)
        self.assertEqual([r["run_id"] for r in records], ["before", "after"])
        self.assertEqual(codex_telemetry.read_ledger_records(self.data_dir), records)
        stats = codex_telemetry.compute_stats([], self.codex_home, self.data_dir, time_range="all")
        self.assertEqual(stats["overview"]["corrupt_ledger_lines"], 7)
        self.assertEqual(stats["overview"]["total_tokens"], 25)
        self.assertTrue(any("7 条损坏记录" in warning for warning in stats["warnings"]))
        self.assertEqual(ledger.read_bytes(), original)

    def test_stats_v2_first_pass_uses_full_explicit_lineage_before_filtering(self) -> None:
        now = time.time()

        def run(run_id, status, **metadata):
            return dict(run_id=run_id, status=status, started_at=now, model="m1", provider="p1", **metadata)

        outside = run("outside", "blocked", thread_group_id="old", turn_index=1)
        outside["started_at"] -= 8 * 86400
        failed_first = run("first-blocked", "blocked", thread_group_id="retry", turn_index=1, raw=False, origin="assistant")
        filtered = run("first-filtered", "done", thread_group_id="filtered")
        filtered.update(model="m2", provider="p2")
        for archived in (outside, failed_first, filtered):
            codex_telemetry.append_ledger_record(self.data_dir, archived)
        archived = {r["run_id"]: r for r in codex_telemetry.read_ledger_records(self.data_dir)}
        self.assertEqual(archived["first-blocked"]["origin"], "assistant")
        self.assertIs(archived["first-blocked"]["raw"], False)
        self.assertEqual(archived["first-blocked"]["thread_group_id"], "retry")
        self.assertEqual(archived["first-blocked"]["turn_index"], 1)
        runs = [
            run("retry-done", "done", thread_group_id="retry", parent_run_id="first-blocked", turn_index=2),
            run("old-done", "done", thread_group_id="old", parent_run_id="outside", turn_index=2),
            run("filtered-done", "done", thread_group_id="filtered", parent_run_id="first-filtered"),
            run("fallback-later", "blocked", thread_group_id="fallback"),
            run("fallback-first", "done", thread_group_id="fallback"),
            run("no-root", "done", thread_group_id="incomplete", parent_run_id="missing"),
            run("direct", "done", thread_group_id="direct", origin="user"),
            run("raw", "done", thread_group_id="raw", raw=True),
            run("legacy-1", "done", title="same", cwd="same"),
            run("legacy-2", "error", title="same", cwd="same"),
            run("legacy-running", "running"),
            run("running-first", "running", thread_group_id="running", turn_index=1),
            run("running-next", "done", thread_group_id="running", parent_run_id="running-first"),
        ]
        runs[4]["started_at"] -= 10
        codex_telemetry.append_ledger_record(self.data_dir, runs[0])
        archived_followup = next(r for r in codex_telemetry.read_ledger_records(self.data_dir) if r["run_id"] == "retry-done")
        self.assertEqual(archived_followup["parent_run_id"], "first-blocked")
        expected = {"numerator": 1, "denominator": 2, "pct": 50.0, "unknown_groups": 2}
        for filters in ({"model": "m1"}, {"provider": "p1"}):
            stats = codex_telemetry.compute_stats(runs, self.codex_home, self.data_dir, time_range="7d", **filters)
            self.assertEqual(stats["overview"]["first_pass"], expected, filters)

    def test_stats_v2_first_pass_excludes_explicit_followups_without_parents(self) -> None:
        def run(group, run_id, ts, status="done", **extra):
            return dict(thread_group_id=group, run_id=run_id, started_at=ts, status=status, **extra)

        followup = run("mixed", "archived-followup", 300, turn_index=2)
        codex_telemetry.append_ledger_record(self.data_dir, followup)
        runs = [
            run("second-only", "second", 200, turn_index=2),
            run("mixed", "unindexed-root", 100),
            run("explicit-first", "unindexed-early", 100),
            run("explicit-first", "first", 200, status="blocked", turn_index=1),
            run("legacy", "root", 100),
            run("legacy", "child", 200, status="error", parent_run_id="root"),
        ]
        stats = codex_telemetry.compute_stats(runs, self.codex_home, self.data_dir, time_range="all")
        self.assertEqual(stats["overview"]["first_pass"], {
            "numerator": 1, "denominator": 2, "pct": 50.0, "unknown_groups": 0,
        })

    def test_stats_v2_deduplicates_archived_and_active_threads_across_time_window(self) -> None:
        now = time.time()
        old_ts = now - 8 * 86400
        codex_telemetry.append_ledger_record(self.data_dir, {
            "run_id": "archived", "session_id": "archived-thread", "status": "done", "started_at": old_ts,
        })
        active = [{"run_id": "active", "session_id": "active-thread", "started_at": old_ts, "status": "running"}]
        sessions = [
            {"thread_id": thread_id, "updated_at": now, "tokens_used": 10}
            for thread_id in ("archived-thread", "active-thread", "local-thread")
        ]
        with patch.object(codex_telemetry, "read_local_codex_sessions", return_value={"sessions": sessions}):
            for scope in ("all", "codex_local"):
                with self.subTest(scope=scope):
                    stats = codex_telemetry.compute_stats(active, self.codex_home, self.data_dir, scope=scope, time_range="7d")
                    self.assertEqual(stats["overview"]["plugin_run_count"], 0)
                    self.assertEqual(stats["overview"]["local_user_session_count"], 1)
                    self.assertEqual(stats["overview"]["total_tokens"], 10)

    def test_rapid_back_to_back_and_concurrent_ledger_writes_never_lock_timeout(self) -> None:
        import concurrent.futures

        now = time.time()
        # Rapid sequential writes (regression for Windows os.fstat != Path.stat lock leak)
        for i in range(8):
            codex_telemetry.append_ledger_record(
                self.data_dir,
                {
                    "run_id": f"seq-run-{i}",
                    "status": "done",
                    "started_at": now - 10 + i,
                    "closed": True,
                    "closed_at": now + i,
                    "tokens_used": 100 * (i + 1),
                },
            )

        # Concurrent multi-threaded writes
        def _worker(idx: int) -> None:
            codex_telemetry.append_ledger_record(
                self.data_dir,
                {
                    "run_id": f"thr-run-{idx}",
                    "status": "done",
                    "started_at": now + idx,
                    "tokens_used": 50 * (idx + 1),
                },
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(_worker, range(12)))

        records = codex_telemetry.read_ledger_records(self.data_dir)
        self.assertEqual(len(records), 20)


if __name__ == "__main__":
    unittest.main()
