"""Tests for Codex scope markers and isolation behavior."""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

SERVER = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import codex_scope  # noqa: E402
import codex_storage  # noqa: E402
import routing_hook  # noqa: E402
import sidecar_server  # noqa: E402


class TestCodexScope(unittest.TestCase):
    def test_atomic_scope_raw_titles_and_corrupt_recovery(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            codex_storage.ensure_data_receipt(data)
            (data / codex_scope.ACTIVE_SCOPE_FILENAME).write_text("{corrupt", encoding="utf-8")
            result = codex_scope.record_active_scope(data, "cid", fallback_workspace="workspace")
            self.assertIsNotNone(result)
            self.assertEqual(result["conversation_title"], "workspace")
            self.assertEqual(codex_scope.read_active_scope(data), ("cid", "workspace"))
            self.assertTrue(codex_scope.is_raw_session_id_title("cid", "cid"))
            self.assertEqual(codex_scope.clean_scope_title("A\u00b7B\n"), "AB")

    def test_loopback_query_bypass_proxy_and_cache(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            codex_storage.ensure_data_receipt(data)
            response = mock.Mock()
            response.__enter__ = lambda self: self
            response.__exit__ = lambda *args: None
            response.read.return_value = json.dumps({
                "conversation": {"annotations": {"title": "真实标题"}},
                "state": {"summary": "Must not override annotations"},
            }).encode()
            fake_opener = mock.Mock()
            fake_opener.open.return_value = response
            with mock.patch("codex_scope.urllib.request.build_opener", return_value=fake_opener):
                title = codex_scope.lookup_conversation_title(
                    data,
                    "cid",
                    env={"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1234", "ANTIGRAVITY_CSRF_TOKEN": "secret"},
                )
                self.assertEqual(title, "真实标题")
                self.assertEqual(codex_scope.lookup_conversation_title(data, "cid", env={}), "真实标题")
                fake_opener.open.assert_called_once()
                response.read.assert_called_once_with(262144)

    def test_title_cache_refreshes_after_sixty_seconds(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            codex_storage.ensure_data_receipt(data)
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.read.side_effect = [
                b'{"state":{"summary":"Original"}}',
                b'{"annotations":{"title":"Renamed"}}',
            ]
            opener = mock.Mock()
            opener.open.return_value = response
            env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1234", "ANTIGRAVITY_CSRF_TOKEN": "token"}
            with mock.patch("codex_scope.urllib.request.build_opener", return_value=opener), \
                    mock.patch("codex_scope.time.time") as now:
                now.return_value = 100.0
                self.assertEqual(codex_scope.lookup_conversation_title(data, "cid", env=env), "Original")
                req = opener.open.call_args.args[0]
                self.assertEqual({key.lower(): value for key, value in req.header_items()}, {
                    "content-type": "application/json",
                    "connect-protocol-version": "1",
                    "x-antigravity-csrf-token": "token",
                })
                now.return_value = 159.0
                self.assertEqual(codex_scope.lookup_conversation_title(data, "cid", env=env), "Original")
                opener.open.assert_called_once()
                now.return_value = 161.0
                self.assertEqual(codex_scope.lookup_conversation_title(data, "cid", env=env), "Renamed")
                self.assertEqual(opener.open.call_count, 2)
                self.assertEqual(codex_scope.read_cached_titles(data), {"cid": "Renamed"})

    def test_read_cached_titles_filters_unusable_records(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            path = data / codex_scope.TITLE_CACHE_FILENAME
            uuid_title = "fbc6957c-7cb0-4fb2-a48a-91f6e7095112"
            path.write_text(json.dumps({
                "real": {"title": "  Real title\n"},
                "empty": {"title": "\n"},
                "raw": {"title": "raw"},
                uuid_title: {"title": uuid_title},
                "bad-value": ["invalid"],
            }), encoding="utf-8")
            self.assertEqual(codex_scope.read_cached_titles(data), {"real": "Real title"})
            with mock.patch.object(codex_scope, "_is_link", side_effect=lambda p: p == path):
                self.assertEqual(codex_scope.read_cached_titles(data), {})
            path.write_text("[]", encoding="utf-8")
            self.assertEqual(codex_scope.read_cached_titles(data), {})

    def test_record_scope_uses_remote_cache_argument_then_workspace(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            codex_storage.ensure_data_receipt(data)
            (data / codex_scope.TITLE_CACHE_FILENAME).write_text(
                json.dumps({"cid": {"title": "Cached title", "updated_at": 0}}), encoding="utf-8",
            )
            cases = [
                ("cid", "Live title", "Agent title", "Live title"),
                ("cid", None, "Agent title", "Cached title"),
                ("not-cached", None, "Agent title", "Agent title"),
                ("not-cached", None, None, "Agent title"),
                ("not-cached-fresh", None, None, "Workspace"),
            ]
            for cid, remote, title, expected in cases:
                with self.subTest(cid=cid, remote=remote, title=title), mock.patch.object(
                    codex_scope, "lookup_conversation_title", return_value=remote,
                ) as lookup:
                    result = codex_scope.record_active_scope(
                        data, cid, title, resolve_remote_title=True, env={}, fallback_workspace="Workspace",
                    )
                    lookup.assert_called_once_with(data, cid, env={})
                    self.assertEqual(result["conversation_title"], expected)
            cached_without_lookup = codex_scope.record_active_scope(data, "cid", "Agent title")
            self.assertEqual(cached_without_lookup["conversation_title"], "Cached title")

    def test_record_scope_preserves_title_only_for_same_conversation(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            codex_storage.ensure_data_receipt(data)
            codex_scope.record_active_scope(data, "cid", "Previous title")
            result = codex_scope.record_active_scope(data, "cid")
            self.assertEqual(result["conversation_title"], "Previous title")
            self.assertEqual(result["seq"], 2)
            self.assertEqual(codex_scope.read_active_scope(data), ("cid", "Previous title"))
            result = codex_scope.record_active_scope(data, "other", fallback_workspace="Workspace")
            self.assertEqual(result["conversation_title"], "Workspace")

    def test_loopback_accepts_http_prefix_without_weakening_address_checks(self) -> None:
        with mock.patch.object(codex_scope.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 8080))]):
            for address, expected in (
                ("hTtP://127.0.0.1:8080", "127.0.0.1:8080"),
                ("http://localhost:8080", "127.0.0.1:8080"),
                ("http://[::1]:8080", "[::1]:8080"),
                ("https://127.0.0.1:80", None),
                ("http://127.0.0.1:80/x", None),
                ("http://user@127.0.0.1:80", None),
                ("http://127.0.0.1:80?x", None),
                ("http:// 127.0.0.1:80", None),
                ("http://192.0.2.9:80", None),
            ):
                with self.subTest(address=address):
                    self.assertEqual(codex_scope._loopback_address(address), expected)

    def test_sync_lists_valid_titles_then_fetches_six_unique_stale_or_missing_ids(self) -> None:
        uuid_title = "fbc6957c-7cb0-4fb2-a48a-91f6e7095112"
        env = {"ANTIGRAVITY_LS_ADDRESS": "http://127.0.0.1:1234", "ANTIGRAVITY_CSRF_TOKEN": "token"}
        calls = []

        def open_request(req, *, timeout):
            method = req.full_url.rsplit("/", 1)[-1]
            body = json.loads(req.data)
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual({key.lower(): value for key, value in req.header_items()}, {
                "content-type": "application/json", "connect-protocol-version": "1", "x-antigravity-csrf-token": "token",
            })
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 0.4)
            calls.append((method, body))
            if method == "ListConversations":
                data = {"conversations": [
                    {"id": "list", "annotations": {"title": "Native name"}, "state": {"summary": "Not selected"}},
                    {"conversationId": "summary", "state": {"summary": "Summary fallback"}},
                    {"id": "raw", "annotations": {"title": "raw"}},
                    {"id": "uuid-title", "annotations": {"title": uuid_title}},
                    {"id": "  ", "annotations": {"title": "Missing ID"}},
                    None,
                ]}
            else:
                data = {"conversation": {"annotations": {"title": "Fetched " + body["conversationId"]}}}
            response = mock.MagicMock()
            response.__enter__.return_value = response

            def read(limit):
                self.assertEqual(limit, (512 if method == "ListConversations" else 256) * 1024)
                return json.dumps(data).encode()

            response.read.side_effect = read
            return response

        with (TemporaryDirectory(dir=Path.cwd()) as root,
              mock.patch.object(codex_scope.urllib.request, "build_opener") as build,
              mock.patch.object(codex_scope.time, "time") as clock,
              mock.patch.dict(codex_scope._LIST_SYNC_TIMES, clear=True)):
            data = Path(root)
            codex_storage.ensure_data_receipt(data)
            child = data / "child"
            child.mkdir()
            (data / codex_scope.TITLE_CACHE_FILENAME).write_text(json.dumps({
                "fresh": {"title": "Fresh title", "updated_at": 90},
                "stale": {"title": "Old title", "updated_at": 1},
            }), encoding="utf-8")
            build.return_value.open.side_effect = open_request
            clock.return_value = 100
            result = codex_scope.sync_conversation_titles(data, [
                "list", "  ", "default", "UNSCOPED", "user-direct", "fresh", "stale", "stale", *map(str, range(7)),
            ], env=env)
            self.assertEqual(calls, [
                ("ListConversations", {"pageSize": 50, "includeArchived": False}),
                *[("GetConversation", {"conversationId": cid}) for cid in ("stale", "0", "1", "2", "3", "4")],
            ])
            self.assertEqual(build.call_args.args[0].proxies, {})
            self.assertIsNone(build.call_args.args[1].redirect_request(None, None, 302, None, {}, "http://example.com"))
            self.assertEqual(result, {
                "list": "Native name", "summary": "Summary fallback", "fresh": "Fresh title", "stale": "Fetched stale",
                **{str(i): f"Fetched {i}" for i in range(5)},
            })
            self.assertEqual(codex_scope.read_cached_titles(data), result)

            clock.return_value = 159
            self.assertEqual(codex_scope.sync_conversation_titles(child / "..", env=env), result)
            self.assertEqual(len(calls), 7)
            self.assertEqual(codex_scope.sync_conversation_titles(data, ["unseen"], env={}), result)
            self.assertEqual(len(calls), 7)
            clock.return_value = 160
            codex_scope.sync_conversation_titles(data, env=env)
            self.assertEqual(calls[-1][0], "ListConversations")
            self.assertEqual(len(calls), 8)

    def test_sync_timeout_degrades_to_stale_cache_without_spending_budget_on_get(self) -> None:
        with (TemporaryDirectory(dir=Path.cwd()) as root,
              mock.patch.object(codex_scope, "_conversation_opener") as opener,
              mock.patch.object(codex_scope.time, "monotonic", side_effect=[2., 2., 2.1, 2.5]),
              mock.patch.dict(codex_scope._LIST_SYNC_TIMES, clear=True)):
            data = Path(root)
            (data / codex_scope.TITLE_CACHE_FILENAME).write_text(
                json.dumps({"stale": {"title": "Offline title", "updated_at": 0}}), encoding="utf-8",
            )
            opener.return_value.open.side_effect = TimeoutError
            self.assertEqual(codex_scope.sync_conversation_titles(data, ["stale"], env={
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1234", "ANTIGRAVITY_CSRF_TOKEN": "token",
            }), {"stale": "Offline title"})
            opener.return_value.open.assert_called_once()
            self.assertAlmostEqual(opener.return_value.open.call_args.kwargs["timeout"], 0.3)

    def test_snapshot_uses_cached_titles_and_latest_started_at(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            (data / codex_scope.TITLE_CACHE_FILENAME).write_text(
                json.dumps({"cached": {"title": "Native name"}}), encoding="utf-8",
            )
            for session in ("cached", "uncached"):
                for turn, title, started_at in ((1, "A older run", 1), (2, "Z newer run", 2)):
                    run_dir = data / "runs" / f"{session}-{turn}"
                    run_dir.mkdir(parents=True)
                    (run_dir / "state.json").write_text(json.dumps({
                        "thread_group_id": session, "turn_index": turn, "started_at": started_at,
                        "parent_session_id": session, "parent_session_title": title,
                    }), encoding="utf-8")
            result = sidecar_server.snapshot(data, None, False)
            self.assertEqual(result["sessions"], [
                {"id": "cached", "title": "Native name"}, {"id": "uncached", "title": "Z newer run"},
            ])
            runs_by_group = {group["thread_group_id"]: group["turns"] for group in result["groups"]}
            self.assertEqual([run["parent_session_title"] for run in runs_by_group["cached"]],
                             ["Native name", "Native name"])
            self.assertEqual([run["parent_session_title"] for run in runs_by_group["uncached"]],
                             ["A older run", "Z newer run"])

    def test_snapshot_projection_keeps_nonnegative_diff_counts_without_prompt_preview(self) -> None:
        run = sidecar_server._project({
            "reverse_handoff": {
                "source": "observed_git", "added_lines": 2, "deleted_lines": 0, "file_count": 1,
                "prompt_preview": "hidden",
            },
            "prompt_preview": "hidden",
        }, "run")
        self.assertEqual({key: run["reverse_handoff"][key] for key in ("added_lines", "deleted_lines", "file_count")},
                         {"added_lines": 2, "deleted_lines": 0, "file_count": 1})
        self.assertNotIn("prompt_preview", json.dumps(run))
        invalid = sidecar_server._project({"reverse_handoff": {
            "source": "observed_git", "added_lines": True, "deleted_lines": -1, "file_count": "2",
        }}, "run")["reverse_handoff"]
        self.assertFalse({"added_lines", "deleted_lines", "file_count"} & invalid.keys())

    def test_non_loopback_rejected(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            self.assertIsNone(
                codex_scope.lookup_conversation_title(
                    Path(root),
                    "cid",
                    env={"ANTIGRAVITY_LS_ADDRESS": "evil.example:80", "ANTIGRAVITY_CSRF_TOKEN": "secret"},
                )
            )
            self.assertIsNone(
                codex_scope.lookup_conversation_title(
                    Path(root),
                    "cid",
                    env={"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:80@evil.example", "ANTIGRAVITY_CSRF_TOKEN": "secret"},
                )
            )

    def test_pre_invocation_and_session_start_sidecar_ready_hint(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root) / "data"
            codex_home = Path(root) / "codex"
            data.mkdir()
            codex_storage.ensure_data_receipt(data)
            codex_home.mkdir()
            res = routing_hook.handle_pre_invocation(
                {"conversationId": "conv-abc", "workspacePaths": [str(Path(root) / "my-proj")]},
                data,
            )
            self.assertEqual(res, {})
            self.assertEqual(codex_scope.read_active_scope(data), ("conv-abc", "my-proj"))

            with mock.patch.object(
                routing_hook,
                "_inspect_codex_readiness",
                return_value=({"effective": {"model": "gpt-test"}, "models": [{"slug": "gpt-test"}]}, None),
            ), mock.patch.object(
                routing_hook.codex_catalog,
                "check_sidecar_ready",
                return_value={"ready": True},
            ):
                start = routing_hook.handle_session_start({"conversationId": "conv-abc"}, codex_home, data)
                msg = start["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("sidecar_ready=true", msg)
                self.assertIn("[Open Agy Codex](sidecar://agy-codex/workbench/)", msg)

    def test_localhost_poisoning_rejected_and_verified_loopback_canonicalized(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            codex_storage.ensure_data_receipt(data)
            # 1. Poisoned localhost resolving to non-loopback IP must be rejected fail-closed.
            with mock.patch(
                "codex_scope.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("192.0.2.10", 8080))],
            ), mock.patch("codex_scope.urllib.request.build_opener") as mock_opener:
                self.assertIsNone(
                    codex_scope.lookup_conversation_title(
                        data,
                        "cid-poison",
                        env={"ANTIGRAVITY_LS_ADDRESS": "localhost:8080", "ANTIGRAVITY_CSRF_TOKEN": "secret"},
                    )
                )
                mock_opener.assert_not_called()

            # 2. Valid localhost connects directly to literal 127.0.0.1 (no hostname in URL) and IPv6 literal works.
            response = mock.Mock()
            response.__enter__ = lambda self: self
            response.__exit__ = lambda *args: None
            response.read.return_value = json.dumps({"annotations": {"title": "本地回环标题"}}).encode()
            fake_opener = mock.Mock()
            fake_opener.open.return_value = response
            with mock.patch(
                "codex_scope.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("127.0.0.1", 8080))],
            ), mock.patch("codex_scope.urllib.request.build_opener", return_value=fake_opener):
                title = codex_scope.lookup_conversation_title(
                    data,
                    "cid-local",
                    env={"ANTIGRAVITY_LS_ADDRESS": "localhost:8080", "ANTIGRAVITY_CSRF_TOKEN": "secret"},
                )
                self.assertEqual(title, "本地回环标题")
                req_url = fake_opener.open.call_args[0][0].full_url
                self.assertTrue(req_url.startswith("http://127.0.0.1:8080/"))

            self.assertEqual(codex_scope._loopback_address("[::1]:9000"), "[::1]:9000")
            self.assertIsNone(codex_scope._loopback_address("169.254.169.254:80"))
            self.assertIsNone(codex_scope._loopback_address("0.0.0.0:8080"))
            self.assertIsNone(codex_scope._loopback_address("127.0.0.1:0"))
            self.assertIsNone(codex_scope._loopback_address("127.0.0.1:70000"))

    def test_contended_scope_lock_does_not_block_other_roots(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import contextmanager

        entered, release = threading.Event(), threading.Event()
        with TemporaryDirectory() as td, ThreadPoolExecutor(max_workers=2) as pool:
            codex_storage.ensure_data_receipt(Path(td))
            other = Path(td) / "other"
            other.mkdir()
            codex_storage.ensure_data_receipt(other)
            codex_scope.record_active_scope(other, "reader", "Some title")
            original_lock = codex_storage.file_lock

            @contextmanager
            def contended(path):
                if path.parent == Path(td):
                    entered.set()
                    if not release.wait(3):
                        raise TimeoutError
                with original_lock(path):
                    yield

            with mock.patch.object(codex_storage, "file_lock", contended):
                writer = pool.submit(codex_scope.record_active_scope, Path(td), "writer")
                try:
                    self.assertTrue(entered.wait(1))
                    result = pool.submit(codex_scope.read_active_scope, other).result(timeout=1)
                    self.assertEqual(result, ("reader", "Some title"))
                finally:
                    release.set()
                self.assertEqual(writer.result(timeout=2)["seq"], 1)

    def test_workbench_config_lock_uses_checked_file_lock(self) -> None:
        with TemporaryDirectory() as td, mock.patch.object(
            codex_storage, "file_lock", wraps=codex_storage.file_lock,
        ) as lock:
            with codex_storage._workbench_config_lock(Path(td)):
                lock.assert_called_once_with(Path(td) / ".workbench-config.lock")

    def test_windows_lock_retry_budget_and_unrelated_errors(self) -> None:
        clock = [0.0]
        def sleep(seconds):
            clock[0] += seconds

        path = Path("busy.lock")
        crt = mock.Mock()
        crt.locking.side_effect = PermissionError(errno.EACCES, "busy")
        with mock.patch.dict(sys.modules, {"msvcrt": crt}), mock.patch.object(
            codex_storage.time, "monotonic", side_effect=lambda: clock[0],
        ), mock.patch.object(codex_storage.time, "sleep", side_effect=sleep) as slept:
            with self.assertRaisesRegex(TimeoutError, "busy.lock"):
                codex_storage._lock_windows_file(42, path, timeout=0.2)
            self.assertAlmostEqual(clock[0], 0.2)
            delays = [call.args[0] for call in slept.call_args_list]
            self.assertEqual(delays[:3], [0.005, 0.01, 0.02])
            self.assertLessEqual(max(delays), 0.05)
            crt.locking.assert_called_with(42, crt.LK_NBLCK, 1)
            crt.locking.side_effect = OSError(errno.EBADF, "invalid")
            slept.reset_mock()
            with self.assertRaises(OSError) as caught:
                codex_storage._lock_windows_file(42, path)
            self.assertEqual(caught.exception.errno, errno.EBADF)
            slept.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows byte-range lock")
    def test_native_windows_lock_released_after_contention(self) -> None:
        with TemporaryDirectory() as td:
            path = Path(td) / "busy.lock"
            with codex_storage.file_lock(path), path.open("r+b") as other:
                with self.assertRaisesRegex(TimeoutError, "busy.lock"):
                    codex_storage._lock_windows_file(other.fileno(), path, timeout=0.03)
            with codex_storage.file_lock(path):
                pass

    def test_concurrent_scope_and_title_cache_writes_preserve_all_entries(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
            codex_storage.ensure_data_receipt(data)

            def fake_open(req, timeout=None):
                payload = json.loads(req.data.decode("utf-8"))
                cid = payload["conversationId"]
                resp = mock.Mock()
                resp.__enter__ = lambda self: self
                resp.__exit__ = lambda *args: None
                resp.read.return_value = json.dumps({"annotations": {"title": f"会话标题-{cid}"}}).encode()
                return resp

            opener = mock.Mock()
            opener.open.side_effect = fake_open

            def write_title(idx: int) -> str | None:
                return codex_scope.lookup_conversation_title(
                    data,
                    f"cid-{idx:02d}",
                    env={"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1234", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                )

            with mock.patch("codex_scope.urllib.request.build_opener", return_value=opener):
                with ThreadPoolExecutor(max_workers=8) as pool:
                    results = list(pool.map(write_title, range(24)))
            self.assertEqual(len(results), 24)
            cache = json.loads((data / codex_scope.TITLE_CACHE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(len(cache), 24)
            for idx in range(24):
                self.assertEqual(cache[f"cid-{idx:02d}"]["title"], f"会话标题-cid-{idx:02d}")

            # Monotonic seq increments cleanly across sequential/concurrent record_active_scope writes.
            r1 = codex_scope.record_active_scope(data, "conv-a", "A", fallback_workspace="agy-codex")
            r2 = codex_scope.record_active_scope(data, "conv-a")
            self.assertEqual(r1["seq"], 1)
            self.assertEqual(r2["seq"], 2)
            self.assertEqual(r2["workspace"], "agy-codex")
            self.assertEqual(codex_scope.read_active_scope_meta(data), {
                "conversation_id": "conv-a",
                "conversation_title": "A",
                "workspace": "agy-codex",
                "seq": 2,
            })
            r3 = codex_scope.record_active_scope(data, "conv-b", "B")
            self.assertEqual(r3["seq"], 3)
            self.assertIsNone(r3["workspace"])
            self.assertEqual(codex_scope.read_active_scope_meta(data), {
                "conversation_id": "conv-b",
                "conversation_title": "B",
                "workspace": None,
                "seq": 3,
            })

    def test_title_sync_needed_respects_ttl_and_missing_candidates(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as td:
            data = Path(td)
            codex_storage.ensure_data_receipt(data)
            self.assertTrue(codex_scope.title_sync_needed(data, ("conv-1",)))
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = json.dumps({
                "conversations": [{"id": "conv-1", "annotations": {"title": "主会话一"}}],
            }).encode()
            opener = mock.Mock()
            opener.open.return_value = response
            with mock.patch("codex_scope.urllib.request.build_opener", return_value=opener):
                synced = codex_scope.sync_conversation_titles(
                    data, ("conv-1",),
                    env={"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:4321", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                    cache_ttl_sec=60.0,
                )
            self.assertEqual(synced.get("conv-1"), "主会话一")
            self.assertFalse(codex_scope.title_sync_needed(data, ("conv-1",), cache_ttl_sec=60.0))
            self.assertTrue(codex_scope.title_sync_needed(data, ("conv-1", "conv-missing"), cache_ttl_sec=60.0))
            self.assertTrue(codex_scope.title_sync_needed(data, ("conv-1",), cache_ttl_sec=0.0))


if __name__ == "__main__":
    unittest.main()
