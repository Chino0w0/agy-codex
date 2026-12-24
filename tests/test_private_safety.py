"""Offline cleanup and worktree boundaries using real directory links."""
from __future__ import annotations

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
import codex_git
import codex_retention as retention
from codex_process import child_process_env


class TestPrivateSafety(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.victim = self.outside / "preserve.txt"
        self.victim.write_bytes(b"do not delete")

    def link(self, path, target):
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)],
                           env=child_process_env(), capture_output=True, check=True, timeout=5)
        else:
            path.symlink_to(target, target_is_directory=True)

    def expired(self, root):
        run = root / "runs" / "expired"
        run.mkdir(parents=True)
        (run / "state.json").write_text(json.dumps({"status": "done", "finished_at": 1}), encoding="utf-8")
        return run

    def test_worktree_refuses_junction_data_root_before_creating_directories(self):
        repo = self.root / "repo"
        repo.mkdir()
        for args in (["init", "-q"], ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                    "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={repo / 'no-hooks'}",
                                    "commit", "--allow-empty", "-m", "test"]):
            subprocess.run(["git", *args], cwd=repo, env=child_process_env(), capture_output=True, check=True, timeout=10)
        self.link(self.data, self.outside)
        with self.assertRaisesRegex(ValueError, "non-linked"):
            codex_git.create_isolated_worktree(repo, "example", "run", data_dir=self.data)
        self.assertFalse((self.outside / "worktrees").exists())

    def test_prune_refuses_linked_ancestor_above_data_dir(self):
        original = self.expired(self.outside / "data")
        self.link(self.data, self.outside)
        data = self.data / "data"
        self.assertIsNone(retention.verified_run_directory(data / "runs", "expired"))
        self.assertEqual(retention.prune_expired_runs(data)["pruned"], 0)
        self.assertTrue((original / "state.json").is_file())
        self.assertEqual(list((self.outside / "data").iterdir()), [self.outside / "data" / "runs"])

    def test_nested_junction_refused_before_partial_removal(self):
        run = self.expired(self.data)
        folder = run / "nested"
        folder.mkdir()
        self.link(folder / "link", self.outside)
        self.assertEqual(retention.prune_expired_runs(self.data)["pruned"], 0)
        self.assertTrue((run / "state.json").is_file())
        self.assertEqual(self.victim.read_bytes(), b"do not delete")
        self.assertTrue((folder / "link").exists())

    def test_prune_rechecks_identity_after_accounting(self):
        run = self.expired(self.data)
        moved = self.root / "moved"

        def swap(*args):
            run.rename(moved)
            run.mkdir()
            (run / "new.txt").write_bytes(b"keep replacement")

        with mock.patch.object(retention, "append_ledger_record", side_effect=swap):
            self.assertEqual(retention.prune_expired_runs(self.data)["pruned"], 0)
        self.assertTrue((moved / "state.json").is_file())
        self.assertEqual((run / "new.txt").read_bytes(), b"keep replacement")

    def test_tilde_data_dir_respects_protected_private_home(self):
        sid = "01234567-89ab-cdef-0123-456789abcdef"
        home = codex_catalog.ensure_private_codex_home(self.data, self.root / "personal")
        rollout = home / "sessions" / f"rollout-{sid}.jsonl"
        rollout.parent.mkdir()
        rollout.write_bytes(b"preserve")
        receipt = self.data / codex_catalog.DATA_RECEIPT_FILENAME
        data = json.loads(receipt.read_bytes())
        data["protected_private_codex_home"] = True
        receipt.write_text(json.dumps(data), encoding="utf-8")
        with mock.patch.dict(os.environ, {"USERPROFILE": str(self.root), "HOME": str(self.root)}):
            self.assertEqual(retention.delete_private_codex_sessions(Path("~/data"), [sid]), 0)
            self.assertTrue(rollout.exists())
            data["protected_private_codex_home"] = False
            receipt.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(retention.delete_private_codex_sessions(Path("~/data"), [sid]), 1)
            self.assertFalse(rollout.exists())
