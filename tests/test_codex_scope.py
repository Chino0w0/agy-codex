from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

SERVER = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import codex_scope  # noqa: E402
import routing_hook  # noqa: E402


class TestCodexScope(unittest.TestCase):
    def test_atomic_scope_raw_titles_and_corrupt_recovery(self) -> None:
        with TemporaryDirectory(dir=Path.cwd()) as root:
            data = Path(root)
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
            response = mock.Mock()
            response.__enter__ = lambda self: self
            response.__exit__ = lambda *args: None
            response.read.return_value = json.dumps({"conversation": {"annotations": {"title": "真实标题"}}}).encode()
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


if __name__ == "__main__":
    unittest.main()
