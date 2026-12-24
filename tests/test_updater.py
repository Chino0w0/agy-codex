"""Offline tests of GitHub update checks, download safety, and installation."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.response
import zipfile
from email.message import Message
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_updater as updater  # noqa: E402


class TestUpdater(unittest.TestCase):
    repo = "ExampleOrg/example-plugin"
    latest_url = f"https://api.github.com/repos/{repo}/releases/latest"
    web_latest_url = f"https://github.com/{repo}/releases/latest"
    commit_url = f"https://api.github.com/repos/{repo}/commits/main"
    commit = "b" * 40
    manifest_url = f"https://raw.githubusercontent.com/{repo}/{commit}/plugin/agy-codex/plugin.json"
    main_zip_url = f"https://codeload.github.com/{repo}/zip/{commit}"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.plugin = self.root / "plugins" / "agy-codex"
        self.plugin.mkdir(parents=True)
        self.data = self.root / "data"
        self.data.mkdir()
        self.metadata = {"name": "agy-codex", "version": "1.5.0", "repository": f"https://github.com/{self.repo}"}
        self.write_json(self.plugin / "plugin.json", self.metadata)
        self.receipt = self.plugin / ".agy-codex-install.json"
        self.write_json(self.receipt, {"product": "agy-codex"})
        env = mock.patch.dict(os.environ, {"AGY_CODEX_UPDATE_REPO": "", "HOME": str(self.root),
                                           "USERPROFILE": str(self.root), "CODEX_HOME": "", "AGY_CODEX_DATA_DIR": ""})
        env.start()
        self.addCleanup(env.stop)

    @staticmethod
    def write_json(path: Path, value: dict) -> None:
        path.write_text(json.dumps(value), encoding="utf-8")

    @staticmethod
    def fetcher(responses: dict) -> mock.Mock:
        def fetch(url: str) -> tuple[int, bytes, dict[str, str]]:
            status, body, *headers = responses[url]
            return status, body if isinstance(body, bytes) else json.dumps(body).encode(), headers[0] if headers else {}
        return mock.Mock(side_effect=fetch)

    def test_semver_and_repository(self) -> None:
        ordered = ["1.4.9", "1.5.0-alpha", "1.5.0-alpha.1", "1.5.0-alpha.beta", "1.5.0-beta.2",
                   "1.5.0-beta.11", "1.5.0-rc.1", "v1.5.0", "1.10.0", "2.0.0"]
        for old, new in zip(ordered, ordered[1:]):
            self.assertEqual(updater.compare_versions(old, new), -1)
            self.assertEqual(updater.compare_versions(new, old), 1)
        self.assertEqual(updater.compare_versions("v1.5.0+build.1", "1.5.0+build.2"), 0)
        self.assertEqual(updater.parse_github_repo(self.metadata), self.repo)
        self.assertEqual(updater.parse_github_repo({"repository": "https://github.com.example/a/b"}), updater.DEFAULT_REPO)
        with mock.patch.dict(os.environ, {"AGY_CODEX_UPDATE_REPO": "OtherOwner/alt"}):
            self.assertEqual(updater.parse_github_repo(self.metadata), "OtherOwner/alt")

    def test_atomic_json_retries_sharing_violation_and_rejects_nonfinite_numbers(self) -> None:
        path = self.data / "nested" / "update-state.json"
        replace = os.replace
        attempts = 0

        def replace_after_lock(source, target):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise PermissionError("simulated sharing violation")
            replace(source, target)

        with mock.patch.object(os, "replace", side_effect=replace_after_lock):
            updater._write_json(path, {"message": "已更新"})
        self.assertEqual(attempts, 2)
        original = path.read_bytes()
        self.assertEqual(original, '{\n  "message": "已更新"\n}\n'.encode())
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                updater._write_json(path, {"value": value})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_release_cache_force_and_dismiss(self) -> None:
        release = {"tag_name": "v1.6.0", "html_url": f"https://github.com/{self.repo}/releases/tag/v1.6.0",
                   "body": "note\n" * 300, "published_at": "2025-01-01T00:00:00Z"}
        fetch = self.fetcher({self.latest_url: (200, release)})
        with mock.patch.object(updater.time, "time", return_value=100000) as clock:
            result = updater.check_for_updates(self.plugin, self.data, fetcher=fetch)
            self.assertTrue(result["ok"])
            self.assertEqual(result["channel"], "release")
            self.assertTrue(result["update_available"])
            self.assertEqual(result["latest_id"], "1.6.0")
            self.assertEqual(result["remote_version"], "1.6.0")
            self.assertEqual(result["release_url"], release["html_url"])
            self.assertEqual(result["published_at"], release["published_at"])
            self.assertEqual(len(result["notes"]), 1200)
            self.assertFalse(result["from_cache"])
            clock.return_value += updater.DEFAULT_CHECK_TTL_SEC - 1
            cached = updater.check_for_updates(self.plugin, self.data, fetcher=fetch)
            self.assertTrue(cached["from_cache"])
            fetch.assert_called_once_with(self.latest_url)
            clock.return_value += 1
            self.assertFalse(updater.check_for_updates(self.plugin, self.data, fetcher=fetch)["from_cache"])
            self.assertEqual(fetch.call_count, 2)
            dismissed = updater.check_for_updates(self.plugin, self.data, force=True, dismiss_version=cached["latest_id"], fetcher=fetch)
            self.assertTrue(dismissed["is_dismissed"])
            self.assertEqual(fetch.call_count, 2)
            forced = updater.check_for_updates(self.plugin, self.data, force=True, fetcher=fetch)
            self.assertFalse(forced["from_cache"])
            self.assertTrue(forced["is_dismissed"])
            self.assertEqual(fetch.call_count, 3)
            release["tag_name"] = "v1.6.1"
            new_version = updater.check_for_updates(self.plugin, self.data, force=True, fetcher=fetch)
            self.assertFalse(new_version["is_dismissed"])
            self.assertEqual(new_version["dismissed_version"], cached["latest_id"])

    def test_release_404_falls_back_to_main_and_compares_same_version_commits(self) -> None:
        head = {"sha": self.commit, "commit": {"message": "Changes", "committer": {"date": "2025-01-01T00:00:00Z"}}}
        fetch = self.fetcher({self.latest_url: (404, {}), self.commit_url: (200, head),
                              self.manifest_url: (200, {"version": "1.5.0"})})
        unknown = updater.check_for_updates(self.plugin, self.data, fetcher=fetch)
        self.assertTrue(unknown["ok"])
        self.assertEqual(unknown["channel"], "main")
        self.assertFalse(unknown["update_available"])
        self.assertFalse(unknown["comparable"])
        self.assertIn("SHA", unknown["comparison_reason"])
        self.assertEqual(fetch.call_args_list, [mock.call(url) for url in (self.latest_url, self.commit_url, self.manifest_url)])
        self.write_json(self.receipt, {"name": "agy-codex", "commitSha": "a" * 40})
        fallback = updater.check_for_updates(self.plugin, self.data, fetcher=fetch)
        self.assertTrue(fallback["update_available"])
        self.assertEqual(fallback["remote_commit"], self.commit)
        self.assertEqual(fallback["latest_id"], f"1.5.0@{self.commit[:7]}")
        self.assertEqual(fallback["notes"], "Changes")
        self.assertEqual(fallback["published_at"], head["commit"]["committer"]["date"])
        fetch.reset_mock()
        main = updater.check_for_updates(self.plugin, self.data, channel="main", fetcher=fetch)
        self.assertFalse(main["from_cache"])
        self.assertEqual(fetch.call_args_list, [mock.call(url) for url in (self.commit_url, self.manifest_url)])

    def test_check_handles_network_and_rate_limit(self) -> None:
        for fetch in (mock.Mock(side_effect=TimeoutError("timed out")), self.fetcher({self.latest_url: (403, {}), self.web_latest_url: (503, {})}),
                      self.fetcher({self.latest_url: (429, {}), self.web_latest_url: (429, {})})):
            result = updater.check_for_updates(self.plugin, self.data, force=True, fetcher=fetch)
            self.assertFalse(result["ok"])
            self.assertFalse(result["update_available"])
            self.assertFalse(result["from_cache"])
            self.assertTrue(result["error"])
        with self.assertRaises(ValueError):
            updater.check_for_updates(self.plugin, self.data, channel="nightly")

    def test_explicit_release_404_does_not_contact_main(self) -> None:
        fetch = self.fetcher({self.latest_url: (404, {})})
        result = updater.check_for_updates(self.plugin, self.data, channel="release", fetcher=fetch)
        self.assertFalse(result["ok"])
        self.assertIn("404", result["error"])
        self.assertIn("release", result["error"])
        fetch.assert_called_once_with(self.latest_url)

    def test_failed_check_backoff_is_persisted_and_bypassed_by_force(self) -> None:
        fetch = mock.Mock(side_effect=TimeoutError("offline"))
        state_path = self.data / "update-state.json"
        self.write_json(state_path, {"status": "completed", "existing": True})
        with mock.patch.object(updater.time, "time", return_value=1000) as clock:
            failed = updater.check_for_updates(self.plugin, self.data, fetcher=fetch)
            state = json.loads(state_path.read_bytes())
            self.assertEqual(state, {"status": "completed", "existing": True,
                                     "last_failed_check_at": 1000, "last_error": failed["error"]})
            clock.return_value = 1299.5
            cached = updater.check_for_updates(self.plugin, self.data, fetcher=fetch)
            self.assertFalse(cached["ok"])
            self.assertTrue(cached["from_cache"])
            self.assertEqual(cached["error"], failed["error"])
            self.assertEqual(cached["backoff_remaining_sec"], 1)
            fetch.assert_called_once()
            forced = updater.check_for_updates(self.plugin, self.data, force=True, fetcher=fetch)
            self.assertFalse(forced["from_cache"])
            self.assertEqual(fetch.call_count, 2)
            clock.return_value += 300
            recovery = self.fetcher({self.latest_url: (200, {"tag_name": "v1.6.0"})})
            self.assertTrue(updater.check_for_updates(self.plugin, self.data, fetcher=recovery)["ok"])
            recovery.assert_called_once_with(self.latest_url)
        self.assertEqual(json.loads(state_path.read_bytes()), {"status": "completed", "existing": True})

    def test_auto_check_opt_out_does_not_block_manual_or_forced_check(self) -> None:
        (self.data / "workbench-config.json").write_text(
            json.dumps({"mapping": {"auto_check_updates": False}}), encoding="utf-8-sig",
        )
        fetch = self.fetcher({self.latest_url: (200, {"tag_name": "v1.6.0"})})
        result = updater.check_for_updates(self.plugin, self.data, respect_auto_check=True, fetcher=fetch)
        self.assertTrue(result["ok"])
        self.assertTrue(result["skipped"])
        self.assertTrue(result["auto_check_disabled"])
        fetch.assert_not_called()
        self.assertTrue(updater.check_for_updates(self.plugin, self.data, fetcher=fetch)["ok"])
        self.assertTrue(updater.check_for_updates(self.plugin, self.data, force=True, respect_auto_check=True, fetcher=fetch)["ok"])
        self.assertEqual(fetch.call_count, 2)

    def test_rate_limit_uses_release_tag_and_never_main_without_confirmed_404(self) -> None:
        tag_url = f"https://github.com/{self.repo}/releases/tag/v1.6.0"
        for channel in ("auto", "release"):
            for status in (403, 429):
                with self.subTest(channel=channel, status=status):
                    fetch = self.fetcher({self.latest_url: (status, {}),
                                          self.web_latest_url: (302, b"", {"Location": tag_url})})
                    remote, archive, _ = updater._remote_update(self.repo, channel, fetch)
                    self.assertEqual((remote["channel"], remote["remote_version"]), ("release", "1.6.0"))
                    self.assertEqual(archive, f"https://codeload.github.com/{self.repo}/zip/refs/tags/v1.6.0")
                    self.assertEqual(fetch.call_args_list, [mock.call(self.latest_url), mock.call(self.web_latest_url)])
            for response in ((302, b"", {"location": tag_url.replace(self.repo, "other/other")}),
                             (302, b"", {"Location": tag_url.replace("v1.6.0", "main")}), (200, b""), (503, b"")):
                with self.subTest(channel=channel, response=response):
                    fetch = self.fetcher({self.latest_url: (429, {}), self.web_latest_url: response})
                    result = updater.check_for_updates(self.plugin, self.data, channel=channel, force=True, fetcher=fetch)
                    self.assertFalse(result["ok"])
                    self.assertEqual(fetch.call_args_list, [mock.call(self.latest_url), mock.call(self.web_latest_url)])

    def test_auto_update_rejects_release_to_main_change_even_at_same_version(self) -> None:
        fetch = self.fetcher({self.latest_url: (404, {}), self.commit_url: (200, {"sha": self.commit}),
                              self.manifest_url: (200, {"version": "1.6.0"})})
        result = updater.start_plugin_update(self.plugin, self.data, expected_version="1.6.0", fetcher=fetch, sync=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("通道", result["error"])
        self.assertEqual(fetch.call_count, 3)

    def test_rate_limit_falls_back_to_main_atom_only_after_no_release_or_explicit_main(self) -> None:
        atom_url = f"https://github.com/{self.repo}/commits/main.atom"
        atom_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?><feed><entry>'
            b"<id>tag:github.com,2008:Grit::Commit/" + self.commit.encode() + b"</id>"
            b"<title>feat: rate-limit-free sync &amp; tests</title>"
            b"<updated>2026-11-27T09:48:40Z</updated>"
            b"</entry></feed>"
        )
        fetch = self.fetcher({
            self.latest_url: (403, {}),
            self.web_latest_url: (404, {}),
            self.commit_url: (429, {}),
            atom_url: (200, atom_xml),
            self.manifest_url: (200, {"version": "1.6.0"}),
        })
        res_auto = updater.check_for_updates(self.plugin, self.data, force=True, channel="auto", fetcher=fetch)
        self.assertTrue(res_auto["ok"])
        self.assertEqual(res_auto["channel"], "main")
        self.assertTrue(res_auto["update_available"])
        self.assertEqual(res_auto["remote_version"], "1.6.0")
        self.assertEqual(res_auto["remote_commit"], self.commit)
        self.assertEqual(res_auto["notes"], "feat: rate-limit-free sync & tests")

        res_main = updater.check_for_updates(self.plugin, self.data, force=True, channel="main", fetcher=fetch)
        self.assertTrue(res_main["ok"])
        self.assertEqual(res_main["channel"], "main")
        self.assertEqual(res_main["remote_commit"], self.commit)

    def test_fetch_drops_api_auth_on_redirect_and_intercepts_latest_tag(self) -> None:
        seen = []
        cdn = f"https://codeload.github.com/{self.repo}/zip/v1.6.0"
        tag = f"https://github.com/{self.repo}/releases/tag/v1.6.0"
        redirects = {self.latest_url: cdn, self.web_latest_url: tag}

        class OfflineHTTPS(urllib.request.HTTPSHandler):
            def https_open(self, request):
                seen.append((request.full_url, request.get_header("Authorization")))
                headers = Message()
                status = 200
                if request.full_url in redirects:
                    headers["Location"] = redirects[request.full_url]
                    status = 302
                response = urllib.response.addinfourl(io.BytesIO(), headers, request.full_url, status)
                response.msg = "Found" if status == 302 else "OK"
                return response

        opener = urllib.request.build_opener(updater._GitHubRedirectHandler(), OfflineHTTPS())
        with (mock.patch.object(updater.urllib.request, "build_opener", return_value=opener),
              mock.patch.dict(os.environ, {"GITHUB_TOKEN": "test-only"})):
            self.assertEqual(updater._fetch(self.latest_url)[0], 200)
            status, _, headers = updater._fetch(self.web_latest_url)
            self.assertEqual((status, headers["Location"]), (302, tag))
        self.assertEqual(seen, [(self.latest_url, "Bearer test-only"), (cdn, None), (self.web_latest_url, None)])

    def test_download_blocks_non_https_and_off_domain_redirects(self) -> None:
        url = "https://github.com/example/source"
        second = "https://objects.githubusercontent.com/example/source"
        for unsafe in ("http://github.com/example/source", "https://github.com.example/source", "https://example.com/source"):
            with self.subTest(unsafe=unsafe):
                fetch = mock.Mock()
                with self.assertRaises(ValueError):
                    updater._download_zip(unsafe, self.root / "download.zip", fetcher=fetch)
                fetch.assert_not_called()
                seen = []

                class FakeHTTPS(urllib.request.HTTPSHandler):
                    def https_open(self, request):
                        seen.append(request.full_url)
                        headers = Message()
                        headers["Location"] = {url: second, second: unsafe}[request.full_url]
                        response = urllib.response.addinfourl(io.BytesIO(), headers, request.full_url, 302)
                        response.msg = "Found"
                        return response

                opener = urllib.request.build_opener(updater._GitHubRedirectHandler(), FakeHTTPS())
                with mock.patch.object(updater.urllib.request, "build_opener", return_value=opener), \
                     mock.patch.object(urllib.request.HTTPHandler, "http_open", side_effect=AssertionError("HTTP requested")):
                    with self.assertRaises(ValueError):
                        updater._fetch(url)
                self.assertEqual(seen, [url, second])

    def test_download_rejects_oversize_stream_and_sha_mismatch(self) -> None:
        url = "https://github.com/example/source"
        target = self.root / "download.zip"
        self.assertEqual(updater.MAX_DOWNLOAD_BYTES, 32 * 1024 * 1024)
        for content_length in (None, str(updater.MAX_DOWNLOAD_BYTES + 1)):
            with self.subTest(content_length=content_length):
                response = io.BytesIO(b"x" * 33)
                response.headers = {} if content_length is None else {"Content-Length": content_length}
                with mock.patch.object(updater, "MAX_DOWNLOAD_BYTES", 32), self.assertRaisesRegex(ValueError, "32 MB"):
                    updater._read_limited(response)
        body = b"example"
        fetch = self.fetcher({url: (200, body)})
        with mock.patch.object(updater, "MAX_DOWNLOAD_BYTES", len(body) - 1), self.assertRaisesRegex(ValueError, "32 MB"):
            updater._download_zip(url, target, fetcher=fetch)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            updater._download_zip(url, target, fetcher=fetch, expected_sha256="0" * 64)
        self.assertFalse(target.exists())
        updater._download_zip(url, target, fetcher=fetch, expected_sha256=hashlib.sha256(body).hexdigest())
        self.assertEqual(target.read_bytes(), body)

    def test_extract_rejects_zip_slip_absolute_windows_and_symlinks(self) -> None:
        archive = self.root / "malicious.zip"
        dest = self.root / "extracted"
        link = zipfile.ZipInfo("folder/link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entry in ("../escaped.txt", "folder/../../escaped.txt", "/absolute.txt", "C:/drive.txt", "C:drive.txt",
                      "folder" + chr(92) + ".." + chr(92) + "escaped.txt", "folder/normal.txt:alternate", link):
            with self.subTest(entry=entry):
                with zipfile.ZipFile(archive, "w") as out:
                    out.writestr("folder/install.py", "# not executable")
                    out.writestr("folder/plugin/agy-codex/plugin.json", "{}")
                    out.writestr("folder/plugin/agy-codex/assets/app.html", "<html></html>")
                    out.writestr(entry, "../escaped.txt")
                with self.assertRaises(ValueError):
                    updater._safe_extract_zip(archive, dest)
                self.assertFalse((self.root / "escaped.txt").exists())
                self.assertFalse(any(dest.iterdir()))

    def test_dev_checkout_is_not_overwritten(self) -> None:
        repo = self.root / "source"
        dev_plugin = repo / "plugin" / "agy-codex"
        dev_plugin.mkdir(parents=True)
        (repo / ".git").write_text("gitdir: ../worktree", encoding="utf-8")
        self.write_json(dev_plugin / "plugin.json", self.metadata)
        self.write_json(dev_plugin / self.receipt.name, {"product": "agy-codex"})
        local = updater.read_local_install_info(dev_plugin)
        self.assertFalse(local["can_self_update"])
        self.assertIn("git pull", local["self_update_blocked_reason"])
        fetch = mock.Mock()
        result = updater.start_plugin_update(
            dev_plugin, self.data, plugins_dir_override=self.plugin.parent, fetcher=fetch, sync=True,
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], local["self_update_blocked_reason"])
        fetch.assert_not_called()
        self.assertFalse((self.data / "update.lock").exists())

    def test_stale_lock_is_recovered_by_age_or_dead_pid(self) -> None:
        state = self.data / "update-state.json"
        lock = self.data / "update.lock"
        for stale_by_age, pid_alive in ((True, True), (False, False)):
            with self.subTest(stale_by_age=stale_by_age):
                self.write_json(state, {"status": "installing"})
                self.write_json(lock, {"pid": os.getpid()})
                if stale_by_age:
                    old = time.time() - updater.STALE_LOCK_SEC - 10
                    os.utime(lock, (old, old))
                with mock.patch.object(updater, "_pid_alive", return_value=pid_alive):
                    result = updater.get_update_status(self.plugin, self.data)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"], "上次更新进程异常中断，请重试")
                self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["status"], "failed")
                self.assertFalse(lock.exists())

    def test_previous_completion_does_not_hide_next_release(self) -> None:
        path = self.data / "update-state.json"
        record = {"status": "completed", "target_version": "1.5.0", "restart_required": True,
                  "completed_by": "previous", "instance_id": "stale", "pid": 123, "unknown_field": "internal"}
        self.write_json(path, record)
        fetch = self.fetcher({self.latest_url: (200, {"tag_name": "v1.6.0"})})
        check = updater.check_for_updates(self.plugin, self.data, fetcher=fetch)
        self.assertTrue(check["update_available"])
        self.write_json(self.data / "update-check.json", {**check, "unknown_field": "internal"})
        status = updater.get_update_status(self.plugin, self.data)
        self.assertEqual(status["status"], "idle")
        self.assertFalse(status["restart_required"])
        self.assertTrue(status["check"]["update_available"])
        self.assertNotIn("unknown_field", status["check"])
        self.assertRegex(status["instance_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(status["instance_id"], updater.get_update_status(self.plugin, self.data)["instance_id"])
        self.assertFalse({"pid", "completed_by", "unknown_field"}.intersection(status))
        self.assertEqual(json.loads(path.read_bytes()), record)
        # 切换到另一份安装后，旧检查也不应继续报告仍有更新。
        self.write_json(self.plugin / "plugin.json", {**self.metadata, "version": "1.6.0"})
        changed = updater.get_update_status(self.plugin, self.data)
        self.assertIsNone(changed["check"])
        self.assertFalse(changed["restart_required"])

    def test_main_restart_is_scoped_to_running_commit_not_only_version(self) -> None:
        self.write_json(self.receipt, {"product": "agy-codex", "commitSha": self.commit})
        state = {"status": "completed", "target_version": "1.5.0", "target_commit": self.commit,
                 "restart_required": True, "completed_by": "other", "channel": "main"}
        self.write_json(self.data / "update-state.json", state)
        next_sha = "c" * 40
        fetch = self.fetcher({self.commit_url: (200, {"sha": next_sha}),
                              self.manifest_url.replace(self.commit, next_sha): (200, self.metadata)})
        check = updater.check_for_updates(self.plugin, self.data, channel="main", fetcher=fetch)
        self.assertTrue(check["update_available"])
        with mock.patch.multiple(updater, _RUNNING_ROOT=self.plugin, _RUNNING_VERSION="1.5.0", _RUNNING_COMMIT="a" * 40):
            old = updater.get_update_status(self.plugin, self.data)
            self.assertTrue(old["restart_required"])
            self.assertEqual(old["status"], "completed")
            self.assertEqual(old["check"]["remote_commit"], next_sha)
            self.assertNotIn("completed_by", old)
            with mock.patch.object(updater, "_RUNNING_COMMIT", self.commit.upper()):
                current = updater.get_update_status(self.plugin, self.data)
                self.assertEqual(current["status"], "idle")
                self.assertFalse(current["restart_required"])
                self.assertTrue(current["check"]["update_available"])
            self.assertTrue(updater.get_update_status(self.plugin, self.data)["restart_required"])

    def test_async_update_has_only_one_active_owner(self) -> None:
        entered, ready = threading.Event(), threading.Event()

        def fetch(url: str):
            entered.set()
            ready.wait(5)
            return 429, b"", {}

        result = updater.start_plugin_update(self.plugin, self.data, fetcher=fetch)
        self.assertEqual(result["status"], "checking")
        try:
            self.assertTrue(entered.wait(5))
            duplicate = updater.start_plugin_update(self.plugin, self.data, fetcher=mock.Mock(side_effect=AssertionError), sync=True)
            self.assertEqual(duplicate["started_at"], result["started_at"])
            self.assertEqual(duplicate["status"], "checking")
        finally:
            ready.set()
        deadline = time.monotonic() + 5
        lock = self.data / "update.lock"
        while lock.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(lock.exists())
        self.assertEqual(updater.get_update_status(self.plugin, self.data)["status"], "failed")

    def make_archive(self, version: str) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name in (
                "install.py", "profiles/worker.config.toml", "plugin/agy-codex/mcp_config.json",
                "plugin/agy-codex/hooks.json", "plugin/agy-codex/sidecars/workbench/sidecar.json",
                "plugin/agy-codex/server/sidecar_server.py",
                "plugin/agy-codex/server/codex_storage.py",
                "plugin/agy-codex/server/codex_workbench_config.py",
                "plugin/agy-codex/server/codex_catalog.py",
            ):
                archive.write(REPO_ROOT / name, f"fixture/{name}")
            archive.writestr("fixture/plugin/agy-codex/plugin.json", json.dumps({**self.metadata, "version": version}))
            archive.writestr("fixture/plugin/agy-codex/assets/app.html", "<html>new</html>")
        return buffer.getvalue()

    def test_main_update_invokes_real_installer_and_records_commit(self) -> None:
        codex_home = self.root / "codex-home"
        version = "1.6.0"
        fetch = self.fetcher({
            self.commit_url: (200, {"sha": self.commit, "commit": {"message": "Update fixtures"}}),
            self.manifest_url: (200, {"version": version}),
            self.main_zip_url: (200, self.make_archive(version)),
        })
        result = updater.start_plugin_update(self.plugin, self.data, channel="main", expected_version=f"{version}@{self.commit[:7]}",
                                             codex_home=codex_home, plugins_dir_override=self.plugin.parent,
                                             fetcher=fetch, sync=True)
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertTrue(result["restart_required"])
        self.assertEqual(result["target_version"], version)
        self.assertEqual(result["target_commit"], self.commit)
        self.assertEqual(result["current_commit"], self.commit)
        manifest = json.loads((self.plugin / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], version)
        receipt = json.loads((self.plugin / ".agy-codex-install.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["commitSha"], self.commit)
        self.assertEqual(receipt["codexHome"], str(codex_home))
        self.assertTrue(updater.read_local_install_info(self.plugin)["can_self_update"])
        state = json.loads((self.data / "update-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["completed_by"], result["instance_id"])
        with mock.patch.object(updater, "_INSTANCE_ID", "reloaded"):
            reloaded = updater.get_update_status(self.plugin, self.data)
            self.assertEqual(reloaded["instance_id"], "reloaded")
            self.assertFalse(reloaded["restart_required"])
        self.assertFalse(result["check"]["update_available"])
        self.assertTrue((codex_home / "worker.config.toml").is_file())
        self.assertFalse((self.data / "update.lock").exists())
        self.assertEqual(list(self.plugin.parent.glob(".agy-codex-update-*")), [])
        self.assertFalse((self.data / "update-jobs").exists())

    def test_cleanup_error_after_real_install_preserves_completed_and_unbound_defaults(self) -> None:
        version = "1.6.0"
        fetch = self.fetcher({self.commit_url: (200, {"sha": self.commit}),
                              self.manifest_url: (200, {"version": version}),
                              self.main_zip_url: (200, self.make_archive(version))})
        cleanup = tempfile.TemporaryDirectory.cleanup

        def fail_after_cleanup(directory):
            cleanup(directory)
            raise PermissionError("simulated cleanup failure")

        ambient = self.root / "ambient"
        with (mock.patch.object(tempfile.TemporaryDirectory, "cleanup", fail_after_cleanup),
              mock.patch.dict(os.environ, {"CODEX_HOME": str(ambient), "AGY_CODEX_DATA_DIR": str(self.data)}),
              self.assertLogs(updater.__name__, level="WARNING")):
            result = updater.start_plugin_update(self.plugin, self.data, channel="main", codex_home=ambient,
                                                 fetcher=fetch, sync=True)
        for status in (result, json.loads((self.data / "update-state.json").read_bytes())):
            self.assertEqual(status["status"], "completed", status.get("error"))
            self.assertTrue(status["restart_required"])
        self.assertFalse((self.data / "update.lock").exists())
        receipt = json.loads(self.receipt.read_bytes())
        self.assertNotIn("codexHome", receipt)
        self.assertNotIn("dataDir", receipt)
        server = json.loads((self.plugin / "mcp_config.json").read_bytes())["mcpServers"]["codex"]
        self.assertNotIn("env", server)
        self.assertIn("${PLUGIN_DATA}", server["args"])

    def test_online_upgrade_preserves_existing_home_data_and_layout_over_runtime_defaults(self) -> None:
        home = self.root / "pinned home"
        self.write_json(self.receipt, {"product": "agy-codex", "version": "1.8.2", "uiLayout": "sidecar-capsule",
                                      "codexHome": str(home), "dataDir": str(self.data)})
        version = "1.8.3"
        fetch = self.fetcher({self.commit_url: (200, {"sha": self.commit}),
                              self.manifest_url: (200, {"version": version}),
                              self.main_zip_url: (200, self.make_archive(version))})
        result = updater.start_plugin_update(self.plugin, self.data, channel="main", codex_home=self.root / ".codex",
                                             fetcher=fetch, sync=True)
        self.assertEqual(result["status"], "completed", result["error"])
        receipt = json.loads(self.receipt.read_bytes())
        self.assertEqual((receipt["uiLayout"], receipt["codexHome"], receipt["dataDir"]),
                         ("sidecar-capsule", str(home), str(self.data)))
        self.assertFalse((self.root / ".codex").exists())
        sidecar = json.loads((self.plugin / "sidecars/workbench/sidecar.json").read_bytes())
        self.assertEqual(sidecar["env"], {"CODEX_HOME": str(home), "AGY_CODEX_DATA_DIR": str(self.data)})

    def test_update_rejects_overlaps_before_claiming_or_downloading(self) -> None:
        home = self.root / "home"
        fetch = mock.Mock()
        for data in (self.root, self.plugin.parent, self.plugin.parent / "nested", home, home / "data"):
            with self.subTest(data=data):
                result = updater.start_plugin_update(self.plugin, data, codex_home=home, fetcher=fetch, sync=True)
                self.assertEqual(result["status"], "failed")
                self.assertIn("重叠", result["error"])
                self.assertFalse((data / ".agy-codex-data.json").exists())
                self.assertFalse((data / "update.lock").exists())
        fetch.assert_not_called()

    def test_installer_child_has_no_host_or_api_credentials(self) -> None:
        source = self.root / "installer"
        source.mkdir()
        keys = ("ANTIGRAVITY_SIDECAR_UI_TOKEN", "ANTIGRAVITY_SIDECAR_EXTRA", "ANTIGRAVITY_CSRF_TOKEN",
                "ANTIGRAVITY_LS_ADDRESS", "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")
        (source / "install.py").write_text(
            f"import os; assert not set({keys!r}).intersection(os.environ)", encoding="utf-8")
        with mock.patch.dict(os.environ, dict.fromkeys(keys, "test-only")):
            updater._plugin_install(source, self.plugin.parent, self.root / "codex", self.data, None)

    def test_plugin_install_preserves_target_layout(self) -> None:
        source = self.root / "source"
        source.mkdir()
        (source / "install.py").write_text("# Supports --commit-sha and --ui-layout (including mcp-only)\n", encoding="utf-8")
        for layout in ("mcp-default", "mcp-only", "sidecar-capsule"):
            self.write_json(self.receipt, {"product": "agy-codex", "uiLayout": layout})
            with mock.patch.object(updater.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
                updater._plugin_install(source, self.plugin.parent, self.root / "codex-home", self.data, self.commit)
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("--ui-layout") + 1], layout)
            self.assertEqual(command[command.index("--commit-sha") + 1], self.commit)

    def test_unmanaged_target_rejected_before_network_or_install(self) -> None:
        override = self.root / "override"
        unrelated = override / "agy-codex"
        unrelated.mkdir(parents=True)
        self.write_json(unrelated / "plugin.json", self.metadata)
        self.write_json(unrelated / self.receipt.name, {"product": "other"})
        fetch = mock.Mock()
        result = updater.start_plugin_update(self.plugin, self.data, plugins_dir_override=override, fetcher=fetch, sync=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("收据", result["error"])
        self.receipt.write_text("not JSON", encoding="utf-8")
        self.assertFalse(updater.read_local_install_info(self.plugin)["can_self_update"])
        wrong_name = self.plugin.with_name("other")
        wrong_name.mkdir()
        self.write_json(wrong_name / self.receipt.name, {"product": "agy-codex"})
        self.assertFalse(updater.read_local_install_info(wrong_name)["can_self_update"])
        fetch.assert_not_called()
        self.assertFalse((self.data / "update.lock").exists())

    def test_same_version_main_without_local_commit_is_not_comparable(self) -> None:
        fetch = self.fetcher({
            self.commit_url: (200, {"sha": self.commit}),
            self.manifest_url: (200, {"version": self.metadata["version"]}),
        })
        result = updater.check_for_updates(self.plugin, self.data, channel="main", fetcher=fetch)
        self.assertTrue(result["ok"])
        self.assertFalse(result["update_available"])
        self.assertIs(result["comparable"], False)
        self.assertIn("SHA", result["comparison_reason"])
        cached = updater.check_for_updates(self.plugin, self.data, channel="main", fetcher=fetch)
        self.assertTrue(cached["from_cache"])
        self.assertEqual(cached["comparison_reason"], result["comparison_reason"])

    def test_update_rejects_unowned_nonempty_custom_data_before_creating_locks(self) -> None:
        (self.data / "runs").mkdir()
        fetch = mock.Mock()
        result = updater.start_plugin_update(self.plugin, self.data, fetcher=fetch, sync=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("Refusing to claim non-empty directory", result["error"])
        self.assertEqual(list(self.data.iterdir()), [self.data / "runs"])
        fetch.assert_not_called()

    def test_release_prefers_matching_asset_and_ignores_other_asset_digests(self) -> None:
        tag, version = "v1.6.0", "1.6.0"
        archive = self.make_archive(version)
        archive_name = f"agy-codex-{tag}.zip"
        zip_url = f"https://github.com/{self.repo}/releases/download/{tag}/{archive_name}"
        alternate_name = f"agy-codex-{version}.zip"
        release = {"tag_name": tag, "assets": [
            {"name": alternate_name, "browser_download_url": zip_url + "-alt", "digest": "sha256:" + "1" * 64},
            {"name": alternate_name + ".sha256", "browser_download_url": zip_url + "-alt.sha256"},
            {"name": archive_name, "browser_download_url": zip_url, "digest": "sha256:" + hashlib.sha256(archive).hexdigest()},
        ]}
        fetch = self.fetcher({self.latest_url: (200, release), zip_url: (200, archive)})
        result = updater.start_plugin_update(self.plugin, self.data, channel="release", codex_home=self.root / "codex",
                                             fetcher=fetch, sync=True)
        self.assertEqual(result["status"], "completed", result["error"])
        fetch.assert_has_calls([mock.call(self.latest_url), mock.call(zip_url)])
        self.assertEqual(fetch.call_count, 2)

    def test_release_falls_back_to_source_zip_without_unrelated_checksum(self) -> None:
        tag = "v1.6.0"
        archive_name = f"agy-codex-{tag}.zip"
        release = {"tag_name": tag, "assets": [
            {"name": archive_name, "digest": "sha256:" + "0" * 64},
            {"name": archive_name + ".sha256", "browser_download_url": "https://github.com/checksum"},
        ]}
        fetch = self.fetcher({self.latest_url: (200, release)})
        remote, url, digest = updater._remote_update(self.repo, "release", fetch)
        self.assertEqual(remote["remote_version"], "1.6.0")
        self.assertEqual(url, f"https://codeload.github.com/{self.repo}/zip/refs/tags/{tag}")
        self.assertIsNone(digest)
        fetch.assert_called_once_with(self.latest_url)

    def test_release_checksum_mismatch_stops_before_install(self) -> None:
        tag = "v1.6.0"
        archive_name = f"agy-codex-{tag}.zip"
        sha_url = f"https://github.com/{self.repo}/releases/download/{tag}/{archive_name}.sha256"
        zip_url = f"https://github.com/{self.repo}/releases/download/{tag}/{archive_name}"
        release = {"tag_name": tag, "assets": [
            {"name": archive_name, "browser_download_url": zip_url, "digest": "sha256:" + "0" * 64},
            {"name": archive_name + ".sha256", "browser_download_url": sha_url, "digest": "sha256:" + "1" * 64},
        ]}
        fetch = self.fetcher({self.latest_url: (200, release), zip_url: (200, self.make_archive("1.6.0")),
                              sha_url: (200, ("0" * 64 + f"  {archive_name}").encode())})
        with mock.patch.object(updater, "_plugin_install") as install:
            result = updater.start_plugin_update(self.plugin, self.data, channel="release", fetcher=fetch, sync=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("SHA-256", result["error"])
        install.assert_not_called()
        self.assertEqual(fetch.call_args_list, [mock.call(url) for url in (self.latest_url, sha_url, zip_url)])

    def test_mcp_only_downgrades_to_mcp_default_for_legacy_installer(self) -> None:
        (self.plugin / ".agy-codex-install.json").write_text(
            json.dumps({"product": "agy-codex", "name": "agy-codex", "uiLayout": "mcp-only"}), encoding="utf-8",
        )
        legacy_src = self.root / "legacy_src"
        legacy_src.mkdir()
        (legacy_src / "install.py").write_text(
            'choices=("mcp-default", "sidecar-capsule")\n# --ui-layout\n', encoding="utf-8",
        )
        with mock.patch.object(updater.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as run_mock:
            updater._plugin_install(legacy_src, self.plugin.parent, self.root / "codex", self.data, None)
        args = run_mock.call_args.args[0]
        self.assertEqual(args[args.index("--ui-layout") + 1], "mcp-default")
