"""Recovery, persistence, and receipt-backed F1 pruning tests."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_catalog
import codex_recovery as recovery
import codex_telemetry

SID = "01234567-89ab-cdef-0123-456789abcdef"
OTHER_SID = "11111111-aaaa-bbbb-cccc-0123456789ab"
NOW = 100_000
CUTOFF = NOW - 3600


class TestRecoveryState(unittest.TestCase):
    def setUp(self):
        self.summary = {"run_id": "head", "status": "error", "session_id": SID.upper(), "finished_at": NOW - 5}
        self.group = {"head_run_id": "head", "session_id": SID, "closed": False}
        self.spec = {"persist_requested": "auto", "persist_effective": True, "codex_home_mode": "private"}
        clock = mock.patch.object(recovery.time, "time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def state(self, **overrides):
        params = dict(summary=self.summary, group=self.group, spec=self.spec, authorized=True,
                      worktree_intact=True, policy_matches=True, retention_hours=1)
        return recovery.compute_recovery_state(**{**params, **overrides})

    def test_terminal_set_error_resume_and_running_actions(self):
        self.assertEqual(recovery.TERMINAL_RUN_STATUSES,
                         {"done", "partial", "blocked", "error", "cancelled", "expired"})
        state = self.state()
        self.assertTrue(state["session_id_seen"])
        self.assertTrue(state["can_resume_next_turn"])
        self.assertFalse(state["can_steer_live"])
        self.assertEqual((state["next_action"], state["expires_at"]), ("reply", NOW + 3595))
        running = {**self.summary, "status": "running", "session_id": None}
        result = self.state(summary=running)
        self.assertFalse(result["session_id_seen"])
        self.assertFalse(result["can_resume_next_turn"])
        self.assertEqual((result["next_action"], result["expires_at"]), ("wait", None))
        steer = self.state(summary=running, live_broker_attached=True, active_turn_id="turn-1")
        self.assertTrue(steer["can_steer_live"])
        self.assertEqual(steer["next_action"], "steer")
        for status in ("running", "starting", "interrupting", "other", "error"):
            with self.subTest(status=status):
                value = self.state(summary={**self.summary, "status": status}, needs_reconcile=True,
                                   live_broker_attached=True, active_turn_id="turn-1")
                self.assertEqual(value["next_action"], {"other": "wait", "error": "reply"}.get(status, "reconcile"))
                self.assertEqual(value["can_steer_live"], status == "running")

    def test_reply_guards_and_full_unauthorized_redaction(self):
        for overrides in (
            {"spec": None}, {"group": None}, {"worktree_intact": False}, {"policy_matches": False},
            {"group": {**self.group, "head_run_id": "new-head"}}, {"group": {**self.group, "closed": True}},
            {"group": {**self.group, "session_id": OTHER_SID}}, {"spec": {"persist_effective": False}},
        ):
            with self.subTest(overrides=overrides):
                result = self.state(**overrides)
                self.assertTrue(result["session_id_seen"])
                self.assertFalse(result["can_resume_next_turn"])
                self.assertEqual(result["next_action"], "none")
        for fields in ({"session_id": "bad"}, {"status": "expired"}, {"expired": True}, {"finished_at": CUTOFF - 1}):
            self.assertEqual(self.state(summary={**self.summary, **fields})["next_action"], "none")
        self.assertFalse(self.state(summary={**self.summary, "session_id": "bad"})["session_id_seen"])
        self.assertEqual(self.state(summary={**self.summary, "finished_at": CUTOFF})["next_action"], "reply")
        self.assertIsNone(self.state(group={**self.group, "pinned": True})["expires_at"])
        self.assertEqual(self.state(authorized=False, active_turn_id="turn-1", live_broker_attached=True),
                         {"session_id_seen": False, "can_steer_live": False, "can_resume_next_turn": False,
                          "next_action": "none", "persist_requested": None, "persist_effective": False,
                          "codex_home_mode": "temporary", "persist_fallback_reason": None, "expires_at": None})

    def test_spec_group_summary_precedence_and_legacy_persist(self):
        self.group.update(persist_requested=True, codex_home_mode="shared", persist_fallback_reason="group reason")
        self.summary.update(persist_effective=False, codex_home_mode="temporary", persist_fallback_reason="summary reason")
        value = self.state(spec={"persist": True, "persist_fallback_reason": None})
        self.assertEqual(value["next_action"], "reply")
        self.assertIs(value["persist_requested"], True)
        self.assertIs(value["persist_effective"], True)
        self.assertEqual(value["codex_home_mode"], "shared")
        self.assertIsNone(value["persist_fallback_reason"])
        self.assertEqual(self.state()["codex_home_mode"], "private")


class TestPersistenceAndPrune(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "personal"
        self.source.mkdir()
        self.data = self.root / "plugin-data"

    def test_persistence_matrix_no_shared_auto_and_read_only_planning(self):
        (self.source / "auth.json").write_text(json.dumps({"tokens": {"access_token": "fixture"}}), encoding="utf-8")
        for mode, request, kind, origin in itertools.product(
            ("read-only", "write"), ("auto", True, False, None),
            ("private_eligible", "oauth_only", "shared_oauth", "shared_eligible"), ("agent", "user"),
        ):
            with self.subTest(mode=mode, request=request, kind=kind, origin=origin):
                resolved = codex_catalog.resolve_effective_run_config(self.source, self.data, cli_mode=mode)
                shared = kind.startswith("shared")
                eligible = kind.endswith("eligible")
                if shared:
                    resolved["wb_cfg"]["mapping"]["subagent_storage_mode"] = "shared"
                def decide(**extra):
                    return recovery.resolve_persistence_policy(request, resolved, self.source, self.data, origin,
                                                               env={"OPENAI_API_KEY": "fixture"} if eligible else {}, **extra)
                probe = decide(is_probe=True)
                self.assertFalse(probe["persist_effective"])
                self.assertEqual(probe["codex_home_mode"], "temporary")
                if request is True and not eligible and not shared:
                    with self.assertRaisesRegex(ValueError, r"Cannot use persist=True:.*auth[.]json"):
                        decide()
                    continue
                expected = ("temporary" if request is False else "shared" if request is True and shared
                            else "private" if eligible else "temporary")
                result = decide(home_id="relay")
                self.assertEqual(result["persist_requested"], "auto" if request is None else request)
                self.assertEqual(result["codex_home_mode"], expected)
                self.assertEqual(result["persist_effective"], expected != "temporary")
                self.assertEqual(result["home_id"], "relay" if expected == "private" else None)
                self.assertEqual(result["runtime_home"], self.data / "private_homes" / "relay"
                                 if expected == "private" else self.source)
                self.assertEqual(bool(result["persist_fallback_reason"]), request is not False and expected == "temporary")
        self.assertFalse(self.data.exists())

    def test_persistence_value_validation_and_nonisolated_fallback(self):
        resolved = codex_catalog.resolve_effective_run_config(self.source, self.data, cli_config_mode="inherit")
        for value in (1, 0, "AUTO", "true", (), []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                recovery.resolve_persistence_policy(value, resolved, self.source, self.data, "agent")
        args = (resolved, self.source, self.data, "user")
        result = recovery.resolve_persistence_policy("auto", *args)
        self.assertEqual(result["codex_home_mode"], "temporary")
        self.assertIn("isolated", result["persist_fallback_reason"])
        with self.assertRaisesRegex(ValueError, "Cannot use persist=True:.*isolated"):
            recovery.resolve_persistence_policy(True, *args)
        resolved["wb_cfg"]["mapping"]["subagent_storage_mode"] = "shared"
        self.assertEqual(recovery.resolve_persistence_policy(True, *args)["codex_home_mode"], "shared")

    def home(self, home_id="default"):
        return codex_catalog.ensure_private_codex_home_with_receipt(self.data, self.source, home_id=home_id)[0]

    def rollout(self, home_id="default", sid=SID):
        path = self.home(home_id) / "sessions" / "2026" / "12" / f"rollout-2026-12-01-{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
        return path

    def group(self, home_id="default", sid=SID, **overrides):
        return {"home_id": home_id, "session_id": sid, "codex_home_mode": "private", "status": "done",
                "finished_at": CUTOFF - 1, **overrides}

    def prune(self, groups, **kwargs):
        return recovery.prune_expired_private_homes(self.data, groups, retention_hours=1, now=NOW,
                                                    **{"source_codex_home": self.source, **kwargs})

    def test_receipt_prune_ttl_boundary_shared_references_and_home_partitioning(self):
        path = self.rollout()
        same_id_named = self.rollout("relay")
        unrelated = self.rollout(sid=OTHER_SID)
        non_rollout = path.with_name(f"other-{SID}.jsonl")
        non_rollout.write_text("preserve", encoding="utf-8")
        receipt = self.home() / codex_catalog.PRIVATE_HOME_RECEIPT
        marker = json.loads(receipt.read_text(encoding="utf-8"))
        del marker["home_id"], marker["product"]
        receipt.write_text(json.dumps(marker), encoding="utf-8")
        groups = {"expired": self.group(), "duplicate": self.group(sid=SID.upper()),
                  "relay": self.group("relay", closed_at=CUTOFF)}
        result = self.prune(groups)
        self.assertEqual(result["pruned_sessions"], [{"home_id": "default", "session_id": SID,
                                                       "group_id": "duplicate", "removed_files": 1}])
        self.assertEqual(result["skipped_active"][0]["reason"], "unexpired")
        self.assertEqual(result["errors"], [])
        self.assertFalse(path.exists())
        self.assertTrue(all(p.is_file() for p in (same_id_named, unrelated, non_rollout, receipt)))
        groups["relay"]["closed_at"] -= 0.01
        self.assertEqual(self.prune(groups)["pruned_sessions"][0]["home_id"], "relay")
        self.assertFalse(same_id_named.exists())

    def test_null_home_id_protects_default_session_without_merging_named_homes(self):
        path = self.rollout()
        named = self.rollout("relay")
        groups = {"expired": self.group(), "pin": self.group(None, pinned=True), "relay": self.group("relay")}
        result = self.prune(groups)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["skipped_active"], [{"home_id": "default", "session_id": SID,
                                                     "group_id": "pin", "reason": "pinned"}])
        self.assertTrue(path.exists())
        self.assertFalse(named.exists())

    def test_prune_keeps_active_pinned_newer_and_unverified_references(self):
        path = self.rollout()
        groups = {"expired": self.group(), "protect": self.group()}
        for fields, reason in (
            ({"pinned": True}, "pinned"), ({"finished_at": CUTOFF + 1}, "unexpired"),
            ({"status": "starting"}, "non_terminal"), ({"finished_at": 0}, "unverified"),
        ):
            with self.subTest(fields=fields):
                groups["protect"] = self.group(**fields)
                self.assertEqual(self.prune(groups)["skipped_active"][0]["reason"], reason)
                self.assertTrue(path.exists())
        protected = self.prune(groups, active_home_ids={"default"})
        self.assertEqual(protected["skipped_active"][0]["reason"], "active_home")
        self.assertTrue(path.exists())

    def test_prune_callback_checks_every_turn_before_deletion_and_reports_read_error(self):
        path = self.rollout()
        groups = {"test": self.group(turns=["first", "last"])}
        first = {"status": "done", "finished_at": CUTOFF - 2}
        for last in (None, {"status": "running", "finished_at": CUTOFF - 1},
                     {"status": "done", "finished_at": CUTOFF}):
            with self.subTest(last=last):
                load = mock.Mock(side_effect=[first, last])
                self.assertEqual(self.prune(groups, load_turn_summary=load)["pruned_sessions"], [])
                self.assertEqual(load.call_args_list, [mock.call("first"), mock.call("last")])
                self.assertTrue(path.exists())
        failed = self.prune(groups, load_turn_summary=mock.Mock(side_effect=OSError("cannot read")))
        self.assertIn("cannot read", failed["errors"][0]["error"])
        self.assertTrue(path.exists())
        groups["test"].pop("status")
        groups["test"].pop("finished_at")
        self.assertEqual(self.prune(groups, load_turn_summary=lambda _: first)["pruned_sessions"][0]["removed_files"], 1)

    def test_prune_errors_are_observable_and_retryable(self):
        path = self.rollout("relay")
        groups = {"test": self.group("relay")}
        with mock.patch.object(codex_telemetry, "_unlink_verified_rollout", side_effect=PermissionError("locked")):
            result = self.prune(groups)
        self.assertEqual(result["pruned_sessions"], [])
        self.assertEqual(result["errors"], [{"home_id": "relay", "session_id": SID, "path": str(path), "error": "locked"}])
        self.assertTrue(path.exists())
        self.assertEqual(self.prune(groups)["pruned_sessions"][0]["removed_files"], 1)
        self.assertEqual(self.prune(groups)["errors"], [])

    def test_prune_refuses_personal_and_unreceipted_homes(self):
        path = self.rollout()
        groups = {"test": self.group()}
        result = self.prune(groups, source_codex_home=self.home() / "personal")
        self.assertIn("overlaps personal", result["errors"][0]["error"])
        self.assertTrue(path.exists())
        data_receipt = self.data / codex_catalog.DATA_RECEIPT_FILENAME
        protected_receipt = {**json.loads(data_receipt.read_text(encoding="utf-8")), "protected_private_codex_home": True}
        data_receipt.write_text(json.dumps(protected_receipt), encoding="utf-8")
        self.assertIn("preserved", self.prune(groups)["errors"][0]["error"])
        del protected_receipt["protected_private_codex_home"]
        data_receipt.write_text(json.dumps(protected_receipt), encoding="utf-8")
        (self.home() / codex_catalog.PRIVATE_HOME_RECEIPT).unlink()
        self.assertTrue(self.prune(groups)["errors"])
        self.assertTrue(path.exists())

    def test_prune_refuses_symlink_or_windows_junction_in_session_tree(self):
        home = self.home()
        outside = self.root / "outside"
        outside.mkdir()
        victim = outside / f"rollout-{SID}.jsonl"
        victim.write_text("do not remove", encoding="utf-8")
        sessions = home / "sessions"
        sessions.mkdir()
        link = sessions / "linked"
        if os.name == "nt":
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            link.symlink_to(outside, target_is_directory=True)
        result = self.prune({"expired": self.group()})
        self.assertEqual(result["pruned_sessions"], [])
        self.assertEqual(result["errors"][0]["path"], str(link))
        self.assertTrue(victim.is_file())


if __name__ == "__main__":
    unittest.main()
