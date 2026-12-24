"""Tests for Codex handoff parsing, validation, and persistence."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import uuid
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "plugin" / "agy-codex" / "server"))

import codex_catalog
import codex_handoff as handoff
import codex_run


PNG = b"\x89PNG\r\n\x1a\n"
MIB = 1024 * 1024
OK = {"exit_code": 0, "timed_out": False, "cancelled": False}
TARGET = {"kind": "base", "ref": "main"}


def final(status="done", **changes):
    return {"status": status, "summary": "Finished.", "changed_files": [], "verification": [],
            "risks": [], "next_steps": [], **changes}


class TestDecoders(unittest.TestCase):
    def test_plain_commentary_never_normalizes_to_done(self):
        payload, warnings, reason = handoff.decode_structured_handoff("", "Still investigating.", **OK)
        self.assertIsNone(payload)
        self.assertTrue(warnings)
        self.assertEqual(reason, "missing_structured_handoff")

    def test_missing_status_and_other_required_fields_rejected(self):
        for key in ("status", "summary", "changed_files", "verification", "risks"):
            with self.subTest(key=key):
                obj = final()
                del obj[key]
                payload, warnings, reason = handoff.decode_structured_handoff(json.dumps(obj), "", **OK)
                self.assertIsNone(payload)
                self.assertTrue(warnings)
                self.assertEqual(reason, "incomplete_structured_handoff")
        self.assertEqual(handoff.decode_structured_handoff('{"status":"done","summary":"yes"}', "", **OK)[2],
                         "incomplete_structured_handoff")

    def test_truncated_json_and_trailing_junk_rejected(self):
        complete = json.dumps(final())
        for text in ('{"status":"done","sum', '{"nested":' + complete, complete + ' junk',
                     '[{}]', '```json\n' + complete + '\n```\nmore',
                     complete[:-1] + ',"status":"done"}', complete[:-1] + ',"next_steps":NaN}'):
            with self.subTest(text=text):
                self.assertIsNone(handoff.decode_structured_handoff(text, "", **OK)[0])

    def test_invalid_status_summary_and_fields_rejected(self):
        for obj in (final("success"), final("error"), final("failed"), final("DONE"), final(None),
                    final(""), final(" done "), final(summary="  "), final(summary=42),
                    final(verification={}), final(changed_files="one.py"), final(extra=True)):
            with self.subTest(obj=obj):
                payload, warnings, reason = handoff.decode_structured_handoff(json.dumps(obj), "", **OK)
                self.assertIsNone(payload)
                self.assertTrue(warnings)
                self.assertEqual(reason, "invalid_structured_handoff")

    def test_cancelled_with_late_final_ignored(self):
        text = json.dumps(final())
        for raw, last in ((text, ""), ("Still investigating.", text)):
            self.assertEqual(handoff.decode_structured_handoff(raw, last, **(OK | {"cancelled": True})),
                             (None, [], "cancelled"))

    def test_timeout_and_exit_code_require_valid_terminal_evidence(self):
        for flags, reason in (({"timed_out": True}, "timed_out"), ({"exit_code": 17}, "exit_code_17")):
            with self.subTest(flags=flags):
                self.assertEqual(handoff.decode_structured_handoff("", "Still investigating.", **(OK | flags)),
                                 (None, [], reason))
                self.assertEqual(handoff.decode_structured_handoff("", json.dumps(final("partial")), **(OK | flags)),
                                 (final("partial"), [], None))

    def test_valid_six_field_handoff_and_verification_filter(self):
        for status in ("done", "partial", "blocked"):
            with self.subTest(status=status):
                obj = final(status)
                self.assertEqual(handoff.decode_structured_handoff(json.dumps(obj), "", **OK), (obj, [], None))
                fenced = "```json\n" + json.dumps(obj) + "\n```"
                self.assertEqual(handoff.decode_structured_handoff("Commentary", fenced, **OK), (obj, [], None))
        obj = final(verification=["not run", {"command": "uncertain"}, {"cmd": "unit", "status": "passed"},
                                  {"name": "lint", "exit_code": 2}, {"command": "pack", "passed": "false"}],
                    changed_files=[{"path": "test.py", "summary": "updated"}])
        payload, warnings, reason = handoff.decode_structured_handoff(json.dumps(obj), "", **OK)
        self.assertIsNone(reason)
        self.assertEqual(len(warnings), 2)
        self.assertEqual(payload["changed_files"], ["[test.py] updated"])
        self.assertEqual(payload["verification"], [{"command": "unit", "passed": True, "notes": ""},
                                                    {"command": "lint", "passed": False, "notes": "exit_code=2"},
                                                    {"command": "pack", "passed": False, "notes": ""}])

    def test_single_pass_precheck_blocked_decision_list_accepted(self):
        obj = final(
            "blocked",
            summary="Read-only sandbox prevents modifying target.py; awaiting parent decision.",
            risks=[
                {
                    "id": "R1",
                    "file": "src/target.py",
                    "conflict": "Task asks to edit src/target.py, but sandbox is read-only.",
                    "decision_needed": "Confirm whether to re-dispatch in write mode.",
                },
                {"blocker": "Missing schema", "reason": "Contract doc not found."},
            ],
        )
        payload, warnings, reason = handoff.decode_structured_handoff(json.dumps(obj), "", **OK)
        self.assertIsNone(reason)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(len(payload["risks"]), 2)
        self.assertIn("#R1", payload["risks"][0])
        self.assertIn("src/target.py", payload["risks"][0])
        self.assertIn("conflict:", payload["risks"][0])
        self.assertIn("decision:", payload["risks"][0])
        self.assertIn("Missing schema", payload["risks"][1])
        self.assertTrue(warnings)

    def test_gateway_compat_variants_normalized_with_warnings(self):
        # Case A (20261203-185742-13984e): status="completed", omitted next_steps, string verification list.
        case_a = {
            "status": "completed",
            "summary": "Wrote Markdown report with all 4 sections.",
            "changed_files": ["debate.md"],
            "verification": ["Verified all 4 headings present"],
            "risks": [],
        }
        payload_a, warnings_a, reason_a = handoff.decode_structured_handoff(json.dumps(case_a), "", **OK)
        self.assertIsNone(reason_a)
        self.assertEqual(payload_a["status"], "done")
        self.assertEqual(payload_a["next_steps"], [])
        self.assertEqual(payload_a["verification"], [])
        self.assertGreaterEqual(len(warnings_a), 3)

        # Case B (20261203-191115-46e46d): remaining_risks alias, omitted next_steps, result: "PASS..." / "FAIL...".
        case_b = {
            "status": "partial",
            "summary": "Implemented module with 4/4 unit tests passing.",
            "changed_files": ["mod.py", "test_mod.py"],
            "verification": [
                {"command": "python -m unittest", "result": "PASS (4/4 tests passed)"},
                {"command": "ruff check", "result": "FAIL: 1 lint warning"},
            ],
            "remaining_risks": ["Follow-up cleanup pending"],
        }
        payload_b, warnings_b, reason_b = handoff.decode_structured_handoff(json.dumps(case_b), "", **OK)
        self.assertIsNone(reason_b)
        self.assertEqual(payload_b["status"], "partial")
        self.assertEqual(payload_b["risks"], ["Follow-up cleanup pending"])
        self.assertEqual(payload_b["next_steps"], [])
        self.assertEqual(
            payload_b["verification"],
            [
                {"command": "python -m unittest", "passed": True, "notes": "PASS (4/4 tests passed)"},
                {"command": "ruff check", "passed": False, "notes": "FAIL: 1 lint warning"},
            ],
        )
        self.assertTrue(warnings_b)

        # Duplicate risks + remaining_risks must still be rejected.
        dup = {**final(), "remaining_risks": ["dup"]}
        self.assertEqual(handoff.decode_structured_handoff(json.dumps(dup), "", **OK)[2],
                         "invalid_structured_handoff")

        # String-only verification never promotes to passed=True.
        str_only, str_warnings, str_reason = handoff.decode_structured_handoff(
            json.dumps(final(verification=["not run"])), "", **OK,
        )
        self.assertIsNone(str_reason)
        self.assertEqual(str_only["verification"], [])
        self.assertTrue(any("not run" in w for w in str_warnings))

    def test_trailing_unique_json_fence_after_preamble_accepted_with_warning(self):
        blocked = final(
            "blocked",
            summary="Sandbox prevented writing target file.",
            risks=[{"id": "R1", "file": "app.py", "conflict": "Read-only sandbox", "decision_needed": "Enable write mode"}],
        )
        with_preamble = (
            "I verified the repository state, and the sandbox blocked editing.\n"
            "Returning the structured handoff below:\n\n"
            "```json\n" + json.dumps(blocked) + "\n```"
        )
        payload, warnings, reason = handoff.decode_structured_handoff("", with_preamble, **OK)
        self.assertIsNone(reason)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["status"], "blocked")
        self.assertTrue(any("preamble" in w.lower() or "fenced" in w.lower() for w in warnings))

        # Trailing junk after closing fence must still be rejected.
        trailing_junk = with_preamble + "\nHope this helps!"
        self.assertIsNone(handoff.decode_structured_handoff("", trailing_junk, **OK)[0])

        # Multiple json fences must still be rejected.
        two_fences = "Note:\n```json\n" + json.dumps(final()) + "\n```\n```json\n" + json.dumps(blocked) + "\n```"
        self.assertIsNone(handoff.decode_structured_handoff("", two_fences, **OK)[0])

        # Truncated trailing json fence must fail as malformed_structured_handoff.
        truncated_fence = "Summary:\n```json\n{\"status\":\"done\",\"sum\n```"
        bad_payload, _, bad_reason = handoff.decode_structured_handoff("", truncated_fence, **OK)
        self.assertIsNone(bad_payload)
        self.assertEqual(bad_reason, "malformed_structured_handoff")

        # Duplicate keys inside trailing json fence must still be rejected.
        dup_key_fence = "Note:\n```json\n" + json.dumps(final())[:-1] + ',"status":"done"}\n```'
        self.assertIsNone(handoff.decode_structured_handoff("", dup_key_fence, **OK)[0])

        # Non-json code fence before trailing json fence must be rejected.
        prior_code_fence = (
            "Snippet:\n```python\nprint('hi')\n```\n\n"
            "```json\n" + json.dumps(blocked) + "\n```"
        )
        self.assertIsNone(handoff.decode_structured_handoff("", prior_code_fence, **OK)[0])

    def review(self, raw="", last="", *, target_changed=False, **overrides):
        result = handoff.decode_native_review(raw, last, target=TARGET, target_changed=target_changed, **(OK | overrides))
        self.assertEqual(result["kind"], "review")
        self.assertEqual(result["target"], TARGET)
        self.assertIsNot(result["target"], TARGET)
        self.assertIs(result["target_changed"], target_changed)
        return result

    def test_native_review_findings_keep_only_explicit_location(self):
        data = {"findings": [
            {"message": "Problem", "path": "alpha.py", "line": 17},
            {"message": "No line evidence", "path": "beta.py"},
            {"title": "Native finding", "code_location": {
                "absolute_file_path": "gamma.py", "line_range": {"start": 9, "end": 12}}},
            {"message": "No location", "line": True},
        ]}
        findings = self.review(json.dumps(data), target_changed=True)
        self.assertEqual(findings["verdict"], "findings")
        self.assertEqual(findings["findings"], [{"message": "Problem", "path": "alpha.py", "line": 17},
                                                {"message": "No line evidence", "path": "beta.py"},
                                                {"message": "Native finding", "path": "gamma.py", "line": 9},
                                                {"message": "No location"}])
        text = "Review output:\n- [P1] Fix it \u2014 src/file.py:20-22\n- [P2] Another finding"
        self.assertEqual(self.review(text)["findings"], [{"message": "Fix it", "path": "src/file.py", "line": 20},
                                                         {"message": "Another finding"}])

    def test_native_review_no_findings_needs_explicit_evidence(self):
        for text in ("No issues found.", "no findings", "\u672a\u53d1\u73b0\u95ee\u9898", '{"findings":[]}'):
            with self.subTest(text=text):
                self.assertEqual(self.review("", text)["verdict"], "no_findings")

    def test_native_review_strips_cli_role_tokens_and_preserves_plain_text(self):
        for text in ("codex\nNo issues found.", "No issues found.\n\ntokens used\n1,234",
                     " CoDeX  \r\nNo issues found.\r\n\r\nTokens Used\r\n  2,300  "):
            with self.subTest(text=text):
                result = self.review(text)
                self.assertFalse(result["failed"])
                self.assertEqual((result["summary"], result["verdict"]), ("No issues found.", "no_findings"))
        result = self.review("codex\n", "codex\nLooks consistent.\n\napi_key=test-value-only\ntokens used\n7")
        self.assertEqual(result["summary"], "Looks consistent.\n\napi_key=<redacted>")
        self.assertFalse(result["failed"])
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertEqual(self.review("I didn't identify any actionable bugs.")["verdict"], "no_findings")

    def test_no_findings_needs_available_checkout_and_context(self):
        for text in ("I could not find any issues because the checkout was unavailable",
                     "No findings. Missing context prevented a review.", "未发现问题，但无法检出代码。",
                     '{"findings":[],"summary":"No findings. I could not inspect the diff."}'):
            with self.subTest(text=text):
                result = self.review(text)
                self.assertEqual(result["verdict"], "inconclusive")
                self.assertFalse(result["failed"])
        for text in ("", "codex\ntokens used\n12", "ERROR request failed", "fatal: bad ref",
                     '{"status":"failed","findings":[]}'):
            with self.subTest(text=text):
                self.assertTrue(self.review(text)["failed"])

    def test_native_review_inconclusive_for_partial_or_failed_output(self):
        for text in ("", "reviewing", "No issues found so far", "No issues were checked",
                     '{"findings":[]', '{"findings":[{}]}',
                     '{"findings":[],"status":"failed"}', '{"findings":[]} trailing'):
            with self.subTest(text=text):
                self.assertEqual(self.review(text)["verdict"], "inconclusive")
        self.assertEqual(self.review('{"verdict":"inconclusive"}', "No issues found")["verdict"], "inconclusive")
        for flags in ({"cancelled": True}, {"timed_out": True}, {"exit_code": 4}):
            with self.subTest(flags=flags):
                self.assertEqual(self.review("No issues found", **flags)["verdict"], "inconclusive")


class HandoffFilesystemCase(unittest.TestCase):
    def setUp(self):
        self.root = REPO_ROOT / (".handoff-test-" + uuid.uuid4().hex)
        self.root.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        self.addCleanup(self.clean_fixture)
        self.root = self.root.resolve()
        self.cwd, self.run, self.brain = (self.root / name for name in ("workspace", "run", "Brain"))
        self.cwd.mkdir()
        self.run.mkdir()
        self.brain.mkdir()

    def clean_fixture(self):
        self.assertEqual(self.root.resolve().parent, REPO_ROOT)

        def remove_readonly(func, path, _exc):
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
            func(path)

        shutil.rmtree(self.root, onerror=remove_readonly)

    def stage(self, seq=1, **kwargs):
        return handoff.stage_handoff_batch(self.run, seq, cwd=self.cwd, **kwargs)


class TestForwardHandoff(HandoffFilesystemCase):
    def test_two_batches_never_overwrite_staged_images_and_run_quota(self):
        image = self.cwd / "input.png"
        image.write_bytes(PNG + b"A" * (10 * MIB - len(PNG)))
        first = self.stage(images=[image.name])
        image.write_bytes(PNG + b"B" * (10 * MIB - len(PNG)))
        second = self.stage(2, images=[image.name], existing_run_bytes=first["total_run_bytes"])
        expected_dir = self.run / "handoff"
        first_path = Path(first["images"][0]["staged_path"])
        second_path = Path(second["images"][0]["staged_path"])
        self.assertEqual(first_path, expected_dir / "001" / "img_01.png")
        self.assertEqual(second_path, expected_dir / "002" / "img_01.png")
        self.assertEqual(first_path.read_bytes()[len(PNG)], ord("A"))
        self.assertEqual(second_path.read_bytes()[len(PNG)], ord("B"))
        self.assertEqual(first["bytes_added"], 10 * MIB)
        self.assertEqual(second["total_run_bytes"], 20 * MIB)
        with self.assertRaisesRegex(ValueError, "20 MiB"):
            self.stage(3, images=[image.name], existing_run_bytes=second["total_run_bytes"])
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.stage(images=[image.name])
        self.assertFalse((expected_dir / "003").exists())

    def test_images_enforce_signature_count_size_and_registered_sources(self):
        image = self.brain / "one.jpg"
        image.write_bytes(b"\xff\xd8\xfftest")
        invalid = self.cwd / "invalid.png"
        invalid.write_bytes(b"not an image")
        with self.assertRaises(ValueError):
            self.stage(images=[str(image)])
        with self.assertRaisesRegex(ValueError, "PNG or JPEG"):
            self.stage(images=[invalid.name])
        with self.assertRaisesRegex(ValueError, "at most 4"):
            self.stage(images=[invalid.name] * 5)
        with invalid.open("wb") as stream:
            stream.write(PNG)
            stream.truncate(10 * MIB + 1)
        with self.assertRaisesRegex(ValueError, "10 MiB"):
            self.stage(images=[invalid.name])
        batch = self.stage(images=["artifact:photo", str(image)], artifact_registry={"photo": image},
                           add_dir=[str(self.brain)])
        self.assertEqual(batch["images"][0]["mime"], "image/jpeg")
        self.assertEqual(Path(batch["images"][1]["staged_path"]).read_bytes(), image.read_bytes())

    def test_external_artifact_requires_trusted_registry_and_no_add_dir(self):
        reference = self.brain / "reference.md"
        marker = "registered marker 0f98bee1"
        reference.write_text(marker, encoding="utf-8")
        batch = self.stage(context_files=["artifact:spec1"], artifact_registry={"spec1": reference})
        self.assertEqual(batch["excerpts"], [{"label": "reference.md", "source": "artifact:spec1",
                                             "content": marker, "truncated": False}])
        for bad in (str(reference), "../Brain/reference.md", "artifact:missing", "artifact:", "//server/share/report",
                    "reference.md:alternate"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.stage(2, context_files=[bad], add_dir=[str(self.brain)], artifact_registry={"spec1": reference})
        for name in (".env", ".env.test", "AUTH.JSON", "suite.pem", "id_rsa.pub", "client.key", "credentials.json"):
            path = self.brain / name
            path.write_bytes(b"secret")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "sensitive"):
                self.stage(2, context_files=["artifact:secret"], artifact_registry={"secret": path})
        local = self.cwd / "local.md"
        local.write_bytes(b"local")
        self.assertEqual(self.stage(2, context_files=[local.name])["excerpts"][0]["source"], local.name)

    def test_reparse_rejection_for_registry_and_batch_path(self):
        linked = self.brain / "junction"
        linked.mkdir()
        fake_target = (linked / "report.txt")
        fake_target.write_bytes(b"reference")
        original = codex_catalog._is_link_or_reparse_point
        with mock.patch.object(codex_catalog, "_is_link_or_reparse_point", side_effect=lambda p: p == linked or original(p)):
            with self.assertRaisesRegex(ValueError, "reparse"):
                self.stage(context_files=["artifact:r"], artifact_registry={"r": fake_target})
        batch = self.run / "handoff" / "001"
        batch.parent.mkdir()
        with mock.patch.object(codex_catalog, "_is_link_or_reparse_point", side_effect=lambda p: p == batch or original(p)):
            with self.assertRaisesRegex(ValueError, "reparse"):
                self.stage()

    def test_real_junction_or_symlink_rejected(self):
        reference = self.brain / "reference.md"
        reference.write_bytes(b"external")
        link = self.cwd / "linked"
        if os.name == "nt":
            # Exercise real FILE_ATTRIBUTE_REPARSE_POINT, not just Python's symlink detection.
            proc = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(self.brain)],
                                  capture_output=True, **codex_run._silent_subprocess_kwargs())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(self.brain, target_is_directory=True)
        for kwargs in ({"context_files": ["linked/reference.md"]},
                       {"context_files": ["artifact:r"], "artifact_registry": {"r": link / reference.name}}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "reparse"):
                self.stage(**kwargs)

    def test_mapped_drive_rejected_before_open(self):
        with mock.patch.object(codex_run, "_windows_drive_is_remote", side_effect=lambda drive: drive.upper() == "Z:"):
            with self.assertRaisesRegex(ValueError, "mapped network drive"):
                self.stage(context_files=["Z:/network/file.txt"])

    def test_context_excerpt_byte_limit_and_read_only_large_snapshot(self):
        small = "\u00e9".encode("utf-8") * 8192
        for i in range(4):
            (self.cwd / f"small_{i}.md").write_bytes(small)
        large_path = self.brain / "large.md"
        large = b"X" * (16 * 1024 + 1)
        large_path.write_bytes(large)
        names = [f"small_{i}.md" for i in range(4)] + ["artifact:large"]
        batch = self.stage(context_files=names, artifact_registry={"large": large_path})
        self.assertEqual(sum(len(item["content"].encode("utf-8")) for item in batch["excerpts"]), 48 * 1024)
        self.assertTrue(batch["excerpts"][-1]["truncated"])
        dest = Path(batch["context_items"][-1]["staged_path"])
        self.assertEqual(dest.parent, self.run / "handoff" / "001")
        self.assertFalse(dest.stat().st_mode & stat.S_IWRITE)
        large_path.write_bytes(b"new contents")
        self.assertEqual(dest.read_bytes(), large)
        self.assertEqual(batch["bytes_added"], len(large))
        large_path.write_bytes(large)
        with self.assertRaisesRegex(ValueError, "20 MiB"):
            self.stage(2, context_files=["artifact:large"], artifact_registry={"large": large_path},
                       existing_run_bytes=20 * MIB - len(large) + 1)
        large_path.write_bytes(b"no\0text")
        with self.assertRaisesRegex(ValueError, "UTF-8 text"):
            self.stage(2, context_files=["artifact:large"], artifact_registry={"large": large_path})


class TestReverseHandoff(HandoffFilesystemCase):
    def git(self, cwd, *args):
        proc = codex_run.run_git(cwd, list(args))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def setUp(self):
        super().setUp()
        self.git(self.cwd, "init", "-q")
        self.git(self.cwd, "config", "user.email", "test@example.invalid")
        self.git(self.cwd, "config", "user.name", "Handoff Test")
        self.git(self.cwd, "config", "core.autocrlf", "false")
        self.git(self.cwd, "config", "commit.gpgsign", "false")
        (self.cwd / "tracked.txt").write_bytes(b"before\n")
        (self.cwd / "tracked.bin").write_bytes(b"\x00before")
        self.git(self.cwd, "add", "--", "tracked.txt", "tracked.bin")
        tree_oid = self.git(self.cwd, "write-tree")
        self.base = self.git(self.cwd, "commit-tree", tree_oid, "-m", "baseline")
        self.git(self.cwd, "update-ref", "HEAD", self.base)
        self.work = self.root / "isolated"
        self.git(self.cwd, "worktree", "add", "--detach", "-q", str(self.work), self.base)

    def collect(self, cwd, worktree, changed=(), *, base=None):
        return handoff.collect_reverse_handoff(self.run, cwd, worktree=worktree, base_oid=base or self.base,
                                               model_changed_files=changed)

    def test_reverse_handoff_distinguishes_worktree_git_vs_shared_workspace(self):
        (self.cwd / "other-person.txt").write_bytes(b"someone else's work")
        (self.work / "tracked.txt").write_bytes(b"shell-written\n")
        (self.work / "tracked.bin").write_bytes(b"\x00after")
        (self.work / "untracked.bin").write_bytes(b"\x00not serialized")
        (self.work / "untracked.txt").write_bytes(b"list only")
        with mock.patch.object(codex_run, "run_git", side_effect=AssertionError("shared workspace must not query Git")):
            reported = self.collect(self.cwd, None, ["claimed.txt"])
            unknown = self.collect(self.cwd, None)
        self.assertEqual(reported["source"], "model_reported")
        self.assertIsNone(reported["artifact_ref"])
        self.assertEqual(reported["observed_files"], [])
        self.assertEqual(reported["model_reported_files"], ["claimed.txt"])
        self.assertEqual(unknown["source"], "unknown")
        self.assertEqual(self.collect(self.cwd, {"path": str(self.cwd)})["source"], "unknown")
        self.assertEqual(self.collect(self.work, {"path": str(self.work)}, base="f" * 40)["source"], "unknown")
        result = self.collect(self.work, {"path": str(self.work)}, ["claimed.txt"])
        self.assertEqual(result["source"], "observed_git")
        self.assertEqual(result["artifact_ref"], "artifacts/diff.patch")
        self.assertEqual(result["observed_files"], ["tracked.bin", "tracked.txt", "untracked.bin", "untracked.txt"])
        self.assertEqual(result["model_reported_files"], ["claimed.txt"])
        self.assertFalse(result["truncated"])
        self.assertEqual((result["added_lines"], result["deleted_lines"], result["file_count"]), (2, 1, 4))
        self.assertEqual(result["stats"], "4 个文件 (+2 / -1)")
        patch = (self.run / result["artifact_ref"]).read_text(encoding="utf-8")
        self.assertIn("+shell-written", patch)
        self.assertIn("Binary files a/tracked.bin and b/tracked.bin differ", patch)
        self.assertIn('"untracked.bin": bytes=15, binary=yes', patch)
        self.assertIn("--- /dev/null\n+++ b/untracked.txt\n@@ -0,0 +1,1 @@\n+list only\n", patch)
        self.assertNotIn("not serialized", patch)
        self.assertNotIn("other-person.txt", patch)

    def test_untracked_only_diff_and_stats_with_redaction(self):
        secret = "sk-proj-SYNTHETIC1234567890ABCDEF"
        (self.work / "new.txt").write_bytes(f"first line\nkey={secret}".encode("utf-8"))
        (self.work / "empty.txt").touch()
        result = self.collect(self.work, {"path": str(self.work)})
        self.assertEqual(result["observed_files"], ["empty.txt", "new.txt"])
        self.assertEqual((result["added_lines"], result["deleted_lines"], result["file_count"]), (2, 0, 2))
        self.assertEqual(result["stats"], "2 \u4e2a\u6587\u4ef6 (+2 / -0)")
        self.assertFalse(result["truncated"])
        patch = (self.run / result["artifact_ref"]).read_text(encoding="utf-8")
        self.assertIn("diff --git a/new.txt b/new.txt\nnew file mode 100644\n--- /dev/null\n+++ b/new.txt\n"
                      "@@ -0,0 +1,2 @@\n+first line\n+key=<redacted>\n\\ No newline at end of file\n", patch)
        self.assertIn("--- /dev/null\n+++ b/empty.txt\n", patch)
        self.assertNotIn(secret, patch)

    def test_untracked_size_binary_and_patch_budget_fallbacks(self):
        limit = 64 * 1024
        (self.work / "a-exact.txt").write_bytes(b"A" * (limit - 1) + b"\n")
        (self.work / "b-large.txt").write_bytes(b"L" * (limit + 1))
        (self.work / "c-binary.txt").write_bytes(b"B" * 8000 + b"\0 binary payload")
        (self.work / "d-over-budget.txt").write_bytes(b"D" * 128 + b"\n")
        budget = limit + 245
        with mock.patch.object(handoff, "_PATCH_LIMIT", budget):
            result = self.collect(self.work, {"path": str(self.work)})
        self.assertTrue(result["truncated"])
        self.assertEqual((result["added_lines"], result["deleted_lines"], result["file_count"]), (2, 0, 4))
        patch = (self.run / result["artifact_ref"]).read_bytes()
        self.assertLessEqual(len(patch), budget)
        self.assertIn(b"+++ b/a-exact.txt\n", patch)
        self.assertIn(b'# "b-large.txt": bytes=65537, binary=no\n', patch)
        self.assertIn(b'# "c-binary.txt": bytes=8016, binary=yes\n', patch)
        self.assertIn(b'# "d-over-budget.txt": bytes=129, binary=no\n', patch)
        self.assertNotIn(b"binary payload", patch)
        self.assertNotIn(b"+++ b/d-over-budget.txt", patch)

    def test_clean_worktree_has_empty_stats(self):
        result = self.collect(self.work, {"path": str(self.work)})
        self.assertEqual(result["source"], "observed_git")
        self.assertEqual(result["observed_files"], [])
        self.assertEqual((result["stats"], result["added_lines"], result["deleted_lines"], result["file_count"]),
                         ("", 0, 0, 0))

    def test_literal_pathspec_environment_keeps_tracked_patch_and_excludes_sensitive_match(self):
        (self.work / "[.]env").write_bytes(b"literal name\n")
        (self.work / ".env").write_bytes(b"must not leak\n")
        (self.work / "tracked.txt").write_bytes(b"after\n")
        self.git(self.work, "add", "-f", "--", ".")
        with mock.patch.dict(os.environ, {"GIT_LITERAL_PATHSPECS": "1"}):
            result = self.collect(self.work, {"path": str(self.work)})
        self.assertEqual(result["observed_files"], ["[.]env", "tracked.txt"])
        self.assertEqual((result["added_lines"], result["deleted_lines"]), (2, 1))
        patch = (self.run / result["artifact_ref"]).read_bytes()
        self.assertIn(b"+literal name", patch)
        self.assertIn(b"+after", patch)
        self.assertNotIn(b"must not leak", patch)

    def test_literal_file_to_directory_does_not_reinclude_sensitive_descendants(self):
        parent = self.work / "tracked.txt"
        parent.rename(self.work / "renamed.txt")
        parent.mkdir()
        (parent / ".env").write_bytes(b"not-for-the-patch\n")
        (parent / "中文 name.txt").write_bytes(b"safe child\n")
        self.git(self.work, "add", "-f", "--", ".")
        result = self.collect(self.work, {"path": str(self.work)})
        self.assertEqual(result["omitted_sensitive_count"], 1)
        self.assertEqual(result["observed_files"], ["renamed.txt", "tracked.txt", "tracked.txt/中文 name.txt"])
        patch = (self.run / result["artifact_ref"]).read_bytes()
        self.assertNotIn(b"not-for-the-patch", patch)
        self.assertNotIn(b"tracked.txt/.env", patch)
        self.assertIn(b"-before", patch)
        self.assertEqual(patch.count(b"+safe child"), 1)
        self.assertEqual((result["added_lines"], result["deleted_lines"]), (2, 1))

    def test_prefer_nul_stdin_for_both_diff_commands_when_supported(self):
        (self.work / "tracked.txt").write_bytes(b"after\n")
        (self.work / "two words.txt").write_bytes(b"new file\n")
        self.git(self.work, "add", "--", "two words.txt")
        invoke = codex_run.run_git_limited.__wrapped__  # 绕过会再次分发到 mock 的 facade。
        modes = []

        def supported(cwd, args, *, max_bytes, stdin_bytes):
            if "--numstat" in args or "--patch" in args:
                modes.append("stat" if "--numstat" in args else "patch")
                self.assertLess(args.index("--literal-pathspecs"), args.index("diff"))
                self.assertIn("--pathspec-from-file=-", args)
                self.assertIn("--pathspec-file-nul", args)
                self.assertNotIn("tracked.txt", args)
                self.assertEqual(stdin_bytes.rstrip(b"\0").split(b"\0"), [b"tracked.txt", b"two words.txt"])
                args = [a for a in args if not a.startswith("--pathspec-")]
                args += ["--", "tracked.txt", "two words.txt"]
                stdin_bytes = None
            return invoke(cwd, args, max_bytes=max_bytes, stdin_bytes=stdin_bytes)

        with mock.patch.object(codex_run, "run_git_limited", side_effect=supported):
            result = self.collect(self.work, {"path": str(self.work)})
        self.assertEqual(modes, ["stat", "patch"])
        self.assertEqual((result["added_lines"], result["deleted_lines"]), (2, 1))

    def test_unsupported_pathspec_file_batches_by_quoted_utf16_length_and_counts_before_slice(self):
        names = [f"{i:03} {'x' * 103} \U0001f30d.txt" for i in range(300)]
        for name in names:
            (self.work / name).write_bytes(b"new\n")
        self.git(self.work, "add", "--", ".")
        invoke = codex_run.run_git_limited.__wrapped__  # 绕过会再次分发到 mock 的 facade。
        collected = {"--numstat": [], "--patch": []}
        def unsupported(cwd, args, *, max_bytes, stdin_bytes):
            if "--pathspec-from-file=-" in args:
                return 129, b"", False
            for mode in collected:
                if mode in args:
                    self.assertLess(args.index("--literal-pathspecs"), args.index("diff"))
                    argv, _ = codex_run._git_invocation(cwd, args)
                    self.assertLess(len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2, 32767)
                    collected[mode].append(args[args.index("--") + 1:])
            return invoke(cwd, args, max_bytes=max_bytes, stdin_bytes=stdin_bytes)

        with mock.patch.object(codex_run, "run_git_limited", side_effect=unsupported):
            result = self.collect(self.work, {"path": str(self.work)})
        for batches in collected.values():
            self.assertGreater(len(batches), 1)
            self.assertEqual([name for batch in batches for name in batch], names)
        self.assertEqual(result["observed_files"], names[:200])
        self.assertEqual(result["file_count"], 300)
        self.assertEqual(result["added_lines"], 300)
        self.assertTrue(result["truncated"])
        self.assertIn("300", result["stats"])

    def test_worktree_patch_is_byte_bounded_and_keeps_full_path_list(self):
        (self.work / "tracked.txt").write_bytes("\u00e9".encode("utf-8") * (160 * 1024) + b"\n")
        (self.work / "other.txt").write_bytes(b"another path")
        result = self.collect(self.work, {"path": str(self.work)})
        self.assertTrue(result["truncated"])
        self.assertEqual(result["observed_files"], ["other.txt", "tracked.txt"])
        patch = (self.run / "artifacts" / "diff.patch").read_bytes()
        self.assertLessEqual(len(patch), 256 * 1024)
        self.assertGreaterEqual(len(patch), 256 * 1024 - 3)
        self.assertTrue(patch.decode("utf-8").startswith("diff --git"))

    def test_reverse_handoff_omits_tracked_and_untracked_sensitive_files(self):
        # Commit a tracked .env on base commit, then modify it in the worktree alongside a safe file.
        env_file = self.cwd / ".env"
        env_file.write_text("SECRET_KEY=OLD_SYNTHETIC_SECRET_111\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.cwd), "add", ".env"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.cwd), "commit", "-m", "track env"], check=True, capture_output=True)
        new_base = subprocess.run(["git", "-C", str(self.cwd), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        wt2 = self.root / "work-secret"
        subprocess.run(["git", "-C", str(self.cwd), "worktree", "add", "--detach", str(wt2), new_base], check=True, capture_output=True)
        self.addCleanup(subprocess.run, ["git", "-C", str(self.cwd), "worktree", "remove", "--force", str(wt2)], capture_output=True)
        (wt2 / ".env").write_text("SECRET_KEY=NEW_SYNTHETIC_SECRET_222\n", encoding="utf-8")
        (wt2 / "auth.json").write_text('{"token":"UNTRACKED_SECRET_333"}\n', encoding="utf-8")
        (wt2 / "tracked.txt").write_text("safe-edit\n", encoding="utf-8")
        result = self.collect(wt2, {"path": str(wt2)}, base=new_base)
        self.assertEqual(result["source"], "observed_git")
        self.assertEqual(result["observed_files"], ["tracked.txt"])
        self.assertEqual(result.get("omitted_sensitive_count"), 2)
        patch = (self.run / "artifacts" / "diff.patch").read_text(encoding="utf-8")
        self.assertIn("+safe-edit", patch)
        self.assertNotIn("OLD_SYNTHETIC_SECRET_111", patch)
        self.assertNotIn("NEW_SYNTHETIC_SECRET_222", patch)
        self.assertNotIn("UNTRACKED_SECRET_333", patch)
        self.assertNotIn(".env", result["stats"])

    def test_rejects_malformed_nested_items_and_partial_review_no_findings(self):
        for bad in (
            final(changed_files=[42]),
            final(changed_files=[{"unexpected": 42}]),
            final(risks=[None]),
            final(risks=[{"unexpected": 42}]),
            final(next_steps=[{}]),
            final(next_steps=[{"unexpected": 42}]),
            final(verification=[{}]),
            final(verification=[42]),
            final(verification=[""]),
            final(verification=[{"command": "uncertain"}]),
        ):
            with self.subTest(bad=bad):
                payload, warnings, reason = handoff.decode_structured_handoff(json.dumps(bad), "", **OK)
                self.assertIsNone(payload)
                self.assertEqual(reason, "invalid_structured_handoff")
                self.assertTrue(warnings)
        partial_review = handoff.decode_native_review(
            json.dumps({"status": "partial", "findings": []}), "", target=TARGET, **OK,
        )
        self.assertEqual(partial_review["verdict"], "inconclusive")

    def test_truncated_quoted_private_key_stops_at_next_file(self):
        patch = ('diff --git a/one b/one\n+  "-----BEGIN PGP PRIVATE KEY BLOCK-----\n'
                 '+synthetic-body\ndiff --git a/two b/two\n+keep-this\n'
                 "-  '-----BEGIN RSA PRIVATE KEY-----\n-other-body\n-  '-----END RSA PRIVATE KEY-----\n"
                 '+safe-after-end\n')
        safe = handoff._redact_patch_text(patch)
        self.assertEqual(safe.count("<redacted-private-key>"), 2)
        self.assertNotIn("synthetic-body", safe)
        self.assertNotIn("other-body", safe)
        self.assertIn("\ndiff --git a/two b/two\n+keep-this\n", safe)
        self.assertIn("+safe-after-end", safe)

    def test_tracked_token_crossing_patch_limit_redacted_before_slice(self):
        token = "sk-proj-SYNTHETIC1234567890ABCDEF"
        (self.work / "tracked.txt").write_bytes(("safe prefix " + token + "\n").encode("utf-8"))
        full = handoff._git_limited(self.work, "diff", "--no-color", "--patch", self.base, "--", "tracked.txt",
                                    max_bytes=8192)[0]
        cap = full.index(token.encode("ascii")) + 6
        with mock.patch.object(handoff, "_PATCH_LIMIT", cap):
            result = self.collect(self.work, {"path": str(self.work)})
        patch = (self.run / result["artifact_ref"]).read_bytes()
        self.assertTrue(result["truncated"])
        self.assertEqual(len(patch), cap)
        self.assertTrue(patch.endswith(b"safe prefix <redac"))
        self.assertNotIn(b"sk-pro", patch)

    def test_reverse_handoff_redacts_in_file_credentials_in_diff_patch(self):
        secret_content = "\n".join([
            'API_KEY = "sk-proj-SYNTHETIC1234567890ABCDEF"',
            'AUTH = "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"',
            'URL = "https://alice:supersecretpass@relay.example.invalid/v1"',
            'SAFE_URL = "https://docs.example.invalid/guide"',
            "-----BEGIN PRIVATE KEY-----",
            "MIIEvgIBADANBgkqhkiG9w0SYNTHETICKEYBODY",
            "-----END PRIVATE KEY-----",
        ]) + "\n"
        (self.work / "tracked.txt").write_text(secret_content, encoding="utf-8")
        result = self.collect(self.work, {"path": str(self.work)})
        self.assertEqual(result["source"], "observed_git")
        patch = (self.run / result["artifact_ref"]).read_text(encoding="utf-8")
        for secret in (
            "sk-proj-SYNTHETIC1234567890ABCDEF",
            "eyJhbGciOiJIUzI1NiJ9",
            "supersecretpass",
            "MIIEvgIBADANBgkqhkiG9w0SYNTHETICKEYBODY",
        ):
            self.assertNotIn(secret, patch)
        self.assertIn("<redacted>", patch)
        self.assertIn("https://docs.example.invalid/guide", patch)


if __name__ == "__main__":
    unittest.main()
