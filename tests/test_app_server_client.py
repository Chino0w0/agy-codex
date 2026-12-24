"""Tests for the app-server client transport, pooling, and diagnostics."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from codex_app_server_client import (  # noqa: E402
    AppServerClient,
    AppServerError,
    AppServerPool,
    build_secret_free_app_server_config,
    redact_diagnostic_text,
    write_private_app_server_config,
)


FAKE_SERVER = r'''
import json, os, sys, time

for line in sys.stdin:
    try:
        msg = json.loads(line)
    except Exception:
        continue
    if "method" not in msg or "id" not in msg:
        continue
    rid = msg["id"]
    method = msg["method"]
    params = msg.get("params") or {}
    def send(value):
        sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    if method == "initialize":
        send({"jsonrpc":"2.0", "id":rid, "result":{"server":"fake", "ok":True}})
    elif method == "fixture/env":
        send({"jsonrpc":"2.0", "id":rid, "result":{key:os.environ.get(key) for key in params["keys"]}})
    elif method == "thread/start":
        send({"jsonrpc":"2.0", "id":rid, "result":{"thread":{"id":"thread-1"}}})
    elif method == "thread/resume":
        send({"jsonrpc":"2.0", "id":rid, "result":{"thread":{"id":params.get("threadId")}, "resumed":True}})
    elif method == "thread/read":
        send({"jsonrpc":"2.0", "id":rid, "result":{"thread":{"id":params.get("threadId"), "turns":[{"id":"turn-1", "status":"inProgress"}] if params.get("includeTurns") is True else []}}})
    elif method == "thread/fork":
        send({"jsonrpc":"2.0", "id":rid, "result":{"thread":{"id":"fork-1"}, "source":params.get("threadId")}})
    elif method == "turn/start":
        send({"jsonrpc":"2.0", "id":rid, "result":{"turn":{"id":"turn-1", "status":"inProgress"}}})
        for name in ("turn/started", "codex/event/turn_context", "turn_context", "turn/context"):
            send({"jsonrpc":"2.0", "method":name, "params":{"threadId":params["threadId"], "turnId":"turn-1", "model":"test-model", "effort":"high"}})
        send({"jsonrpc":"2.0", "method":"thread/status/changed", "params":{"threadId":params["threadId"], "status":{"type":"active"}}})
        send({"jsonrpc":"2.0", "method":"turn/diff/updated", "params":{"threadId":params["threadId"], "turnId":"turn-1", "diff":"diff-one"}})
        send({"jsonrpc":"2.0", "method":"turn/plan/updated", "params":{"threadId":params["threadId"], "turnId":"turn-1", "plan":[]}})
        send({"jsonrpc":"2.0", "method":"thread/tokenUsage/updated", "params":{"threadId":params["threadId"], "turnId":"turn-1", "tokenUsage":{"total":{"inputTokens":1,"outputTokens":2}}}})
        send({"jsonrpc":"2.0", "method":"error", "params":{"threadId":params["threadId"], "turnId":"turn-1", "willRetry":True, "error":{"message":"retry"}}})
        send({"jsonrpc":"2.0", "method":"turn/completed", "params":{"threadId":params["threadId"], "turn":{"id":"turn-1", "status":"completed"}}})
        if params.get("input") and params["input"][0].get("text") == "ask":
            send({"jsonrpc":"2.0", "id":"question-1", "method":"item/tool/requestUserInput", "params":{"header":"h", "id":"q1", "question":"Choose"}})
        if params.get("input") and params["input"][0].get("text") == "all-requests":
            methods = ["item/commandExecution/requestApproval", "item/fileChange/requestApproval", "item/tool/requestUserInput", "mcpServer/elicitation/request", "item/permissions/requestApproval", "item/tool/call", "account/chatgptAuthTokens/refresh", "attestation/generate", "applyPatchApproval", "execCommandApproval"]
            for index, request_method in enumerate(methods, 100):
                send({"jsonrpc":"2.0", "id":index, "method":request_method, "params":{}})
    elif method == "turn/steer":
        send({"jsonrpc":"2.0", "id":rid, "result":{"accepted":True, "params":params}})
    elif method == "turn/interrupt":
        send({"jsonrpc":"2.0", "id":rid, "result":{"interrupted":True, "params":params}})
    elif method == "complete_and_exit":
        send({"method":"item/started", "params":{}})
        send({"method":"turn/completed", "params":{"turn":{"id":"turn-1", "status":"completed"}}})
        sys.exit(0)
    elif method == "emit_unknown":
        send({"jsonrpc":"2.0", "id":rid, "method":"unknown/request", "params":{}})
        send({"jsonrpc":"2.0", "id":rid, "result":{"ok":True}})
    else:
        send({"jsonrpc":"2.0", "id":rid, "result":{"method":method, "params":params}})
'''


class AppServerClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix=".test-app-server-")
        self.root = Path(self.tmp.name)
        self.script = self.root / "fake_app_server.py"
        self.script.write_text(FAKE_SERVER, encoding="utf-8")
        self.cmd = [sys.executable, str(self.script), "--safe-mode"]
        self.env = dict(os.environ)
        self.env["FAKE_MARKER"] = "safe"

    def tearDown(self):
        self.tmp.cleanup()

    def client(self, **kwargs):
        return AppServerClient(self.cmd, cwd=self.root, env=self.env, **kwargs)

    def test_handshake_and_core_methods(self):
        client = self.client()
        try:
            self.assertEqual(client.initialize()["server"], "fake")
            thread = client.thread_start(cwd=str(self.root))
            self.assertEqual(thread["thread"]["id"], "thread-1")
            self.assertTrue(client.thread_resume("thread-1")["resumed"])
            self.assertEqual(client.thread_read("thread-1")["thread"]["id"], "thread-1")
            self.assertEqual(client.thread_fork("thread-1", last_turn_id="turn-0")["thread"]["id"], "fork-1")
            turn = client.turn_start("thread-1", [{"type": "text", "text": "hello"}], effort="high")
            self.assertEqual(turn["turn"]["id"], "turn-1")
            steered = client.turn_steer("thread-1", "turn-1", [{"type": "text", "text": "more"}])
            self.assertTrue(steered["accepted"])
            self.assertEqual(steered["params"], {"threadId":"thread-1", "expectedTurnId":"turn-1", "input":[{"type":"text","text":"more"}]})
            self.assertTrue(client.turn_interrupt("thread-1", "turn-1")["interrupted"])
        finally:
            client.close()

    def test_notification_dispatch_and_replacement_snapshot(self):
        events = []
        done = threading.Event()
        def on_notification(method, params):
            events.append((method, params))
            if method == "turn/completed":
                done.set()
        client = self.client(on_notification=on_notification)
        try:
            client.turn_start("thread-1", [{"type":"text", "text":"hello"}])
            self.assertTrue(done.wait(2))
            methods = {method for method, _ in events}
            for method in ("turn/started", "codex/event/turn_context", "turn_context", "turn/context"):
                self.assertEqual(dict(events)[method], {"threadId": "thread-1", "turnId": "turn-1",
                                                        "model": "test-model", "effort": "high"})
            self.assertIn("thread/status/changed", methods)
            self.assertIn("turn/diff/updated", methods)
            self.assertIn("turn/plan/updated", methods)
            self.assertIn("thread/tokenUsage/updated", methods)
            self.assertIn("error.willRetry", methods)
            self.assertIn("turn/completed", methods)
            self.assertEqual(client.turn_diff_snapshots[("thread-1", "turn-1")], "diff-one")
        finally:
            client.close()

    def test_fail_closed_server_requests_and_question_callback(self):
        responses = []
        lock = threading.Lock()
        original = AppServerClient.respond_server_request
        def capture(self, rpc_id, *, result=None, error=None):
            with lock:
                responses.append((rpc_id, result, error))
            return original(self, rpc_id, result=result, error=error)
        AppServerClient.respond_server_request = capture
        try:
            client = self.client(on_question_request=lambda params: {"answers": {"q1": "yes"}})
            try:
                client.turn_start("thread-1", [{"type":"text", "text":"all-requests"}])
                deadline = time.time() + 2
                while len(responses) < 10 and time.time() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(responses), 10)
                by_id = {rid: (result, error) for rid, result, error in responses}
                self.assertEqual(by_id[102][0], {"answers": {"q1": "yes"}})
                for rid in (100,101,103,104,105,106,107,108,109):
                    self.assertIsNone(by_id[rid][0])
                    self.assertEqual(by_id[rid][1]["code"], -32002)
            finally:
                client.close()
        finally:
            AppServerClient.respond_server_request = original

    def test_question_without_handler_is_denied(self):
        responses = []
        original = AppServerClient.respond_server_request
        def capture(self, rpc_id, *, result=None, error=None):
            responses.append((rpc_id, result, error))
            return original(self, rpc_id, result=result, error=error)
        AppServerClient.respond_server_request = capture
        try:
            client = self.client()
            try:
                client.turn_start("thread-1", [{"type":"text", "text":"ask"}])
                deadline = time.time() + 2
                while not responses and time.time() < deadline:
                    time.sleep(0.01)
                self.assertEqual(responses[0][2]["code"], -32001)
                self.assertEqual(responses[0][2]["message"], "question_handler_unavailable")
            finally:
                client.close()
        finally:
            AppServerClient.respond_server_request = original

    def test_toml_round_trip_non_bmp_keys_values_and_controls(self):
        import tomllib
        import codex_app_server_client as asc

        key = 'emoji-🧪"'
        value = 'quote=" control=\x00\x1f\x7f\b\t\n\f\r🧪' + chr(92) + chr(0xD800)
        encoded = asc._toml_scalar({key: [value]})
        self.assertEqual(tomllib.loads("nested = " + encoded)["nested"], {key: [value[:-1] + "\ufffd"]})
        self.assertNotIn(r"\ud83e", encoded.lower())

    def test_close_forced_kill_terminates_process_tree(self):
        import queue
        from unittest import mock
        import codex_app_server_client as asc

        class _Process:
            def __init__(self):
                self.stdin = mock.Mock()
                self.stdout = mock.Mock()
                self.stderr = mock.Mock()
                self.wait_calls = 0

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                self.wait_calls += 1
                if self.wait_calls == 1:
                    raise subprocess.TimeoutExpired(["fake"], timeout)
                return 0

        class _Thread:
            def is_alive(self):
                return False

            def join(self, timeout=None):
                pass

        client = AppServerClient.__new__(AppServerClient)
        client._lock = threading.RLock()
        client._write_lock = threading.Lock()
        client._closed = False
        client._disconnected = False
        client._pending = {}
        client.on_disconnect = None
        client.process = _Process()
        client._reader = client._stderr_reader = client._notif_worker = _Thread()
        client._notif_queue = queue.Queue()
        with mock.patch.object(asc.codex_process, "terminate_process_tree") as terminate_tree:
            client.close(timeout=0.01)
        terminate_tree.assert_called_once_with(client.process, force=True)

    def test_windows_close_waits_for_eof_then_uses_tree_before_direct_kill(self):
        import queue
        from unittest import mock
        import codex_app_server_client as asc

        client = AppServerClient.__new__(AppServerClient)
        client._lock = threading.RLock()
        client._write_lock = threading.Lock()
        client._closed = client._disconnected = False
        client._pending, client._notif_queue = {}, queue.Queue()
        client._reader = threading.current_thread()
        client._stderr_reader = client._notif_worker = mock.Mock()
        client._stderr_reader.join.side_effect = RuntimeError("join failed")
        proc = client.process = mock.Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = subprocess.TimeoutExpired(["test"], 0.5)
        proc.kill.side_effect = OSError("already gone")
        proc.stdin.close.side_effect = [RuntimeError("write collision"), None]
        with (mock.patch.object(asc, "os", name="nt") as system,
              mock.patch.object(asc.codex_process, "terminate_process_tree") as tree):
            system.name = "nt"
            proc.attach_mock(tree, "tree")
            client.close(timeout=3.0)
        proc.terminate.assert_not_called()
        self.assertEqual(proc.wait.call_args_list[0], mock.call(timeout=0.5))
        tree.assert_called_once_with(proc, force=True)
        calls = [call[0] for call in proc.mock_calls if call[0] in ("stdin.close", "wait", "tree", "kill")]
        self.assertEqual(calls, ["stdin.close", "wait", "tree", "wait", "kill", "wait", "stdin.close"])
        self.assertTrue(client._disconnected)

    def test_close_unblocks_real_full_stdin_pipe(self):
        script = "import time; time.sleep(20)"
        client = AppServerClient([sys.executable, "-c", script], cwd=self.root, env=self.env)
        self.addCleanup(client.close)
        errors = []

        def send():
            try:
                client.notify("flood", {"data": "x" * (2 * 1024 * 1024)})
            except AppServerError as exc:
                errors.append(exc.reason_code)

        writer = threading.Thread(target=send, daemon=True)
        writer.start()
        deadline = time.monotonic() + 2
        while not client._write_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(client._write_lock.locked())
        start = time.monotonic()
        client.close(timeout=0.5)
        writer.join(1)
        self.assertLess(time.monotonic() - start, 5.0)
        self.assertFalse(writer.is_alive())
        self.assertEqual(errors, ["transport_lost"])
        self.assertIsNotNone(client.process.poll())
        self.assertTrue(client.process.stdin.closed)

    def test_eof_wakes_rpc_but_disconnect_waits_for_notifications_even_on_close(self):
        started, release, disconnected = threading.Event(), threading.Event(), threading.Event()
        order = []

        def notify(method, params):
            if method == "item/started":
                started.set()
                release.wait(5)
                raise ValueError("isolated notification error")
            order.append((method, threading.current_thread()))

        def disconnect(reason):
            order.append((reason, threading.current_thread()))
            disconnected.set()

        client = self.client(on_notification=notify, on_disconnect=disconnect)
        try:
            with self.assertRaises(AppServerError) as ctx:
                client.request("complete_and_exit", {}, timeout=2)
            self.assertEqual(ctx.exception.reason_code, "transport_lost")
            self.assertTrue(started.wait(1))
            self.assertFalse(client._pending)
            self.assertFalse(disconnected.wait(0.05))
            self.assertFalse(client.notifications_drained)
            client.close(timeout=0.1)
            self.assertFalse(disconnected.is_set())
        finally:
            release.set()
            client.close()
            client._notif_worker.join(2)
        self.assertFalse(client._notif_worker.is_alive())
        self.assertTrue(client.notifications_drained)
        self.assertEqual(order, [("turn/completed", client._notif_worker), ("eof", client._notif_worker)])

    def test_transport_loss_wakes_pending_request(self):
        client = self.client()
        try:
            client.process.terminate()
            with self.assertRaises(AppServerError) as ctx:
                client.request("slow", {}, timeout=2)
            self.assertEqual(ctx.exception.reason_code, "transport_lost")
        finally:
            client.close()

    def test_secret_free_config_and_private_write(self):
        secret = "SYNTHETIC_SECRET_42"
        resolved = {
            "effective": {"model": "gpt-test", "provider": "relay", "effort": "medium"},
            "model_providers": {"relay": {
                "base_url": "https://relay.example/v1", "wire_api": "responses",
                "api_key": secret, "http_headers": {"X-Relay": "HEADER_SECRET_42"},
            }},
            "shell_environment_policy": {"set": {"RELAY_SECRET": secret}},
        }
        toml, child_env, policy_hash = build_secret_free_app_server_config(resolved, sandbox_mode="workspace-write", extra_instructions="work safely")
        self.assertNotIn(secret, toml)
        self.assertNotIn("HEADER_SECRET_42", toml)
        self.assertEqual(len(policy_hash), 16)
        self.assertIn(secret, child_env.values())
        self.assertIn("HEADER_SECRET_42", child_env.values())
        self.assertIn("RELAY_SECRET", child_env)
        path = write_private_app_server_config(self.root / "private-home", toml)
        self.assertEqual(path.read_text(encoding="utf-8"), toml)
        self.assertNotIn(secret, path.read_text(encoding="utf-8"))
        self.assertNotIn(secret, " ".join(self.cmd))

    def test_app_server_process_filters_host_credentials(self):
        blocked = ["ANTIGRAVITY_SIDECAR_UI_TOKEN", "ANTIGRAVITY_SIDECAR_OTHER",
                   "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS"]
        self.env.update(dict.fromkeys(blocked, "synthetic-host-value"))
        client = self.client()
        try:
            actual = client.request("fixture/env", {"keys": [*blocked, "FAKE_MARKER"]}, timeout=5)
        finally:
            client.close()
        self.assertEqual(actual, {**dict.fromkeys(blocked), "FAKE_MARKER": "safe"})
        self.assertEqual(self.env[blocked[0]], "synthetic-host-value")

    def test_private_config_rejects_linked_ancestor_and_catalog_parent(self):
        import codex_app_server_client as app

        real = self.root / "real"
        real.mkdir()
        link = self.root / "linked"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(real), str(link))
        else:
            link.symlink_to(real, target_is_directory=True)
        self.assertTrue(app._is_reparse_or_link(link))
        with self.assertRaises(ValueError):
            write_private_app_server_config(link / "nested", 'model = "fixture"')
        self.assertFalse((real / "nested").exists())
        (real / "models.json").write_text("{}", encoding="utf-8")
        text, _, _ = build_secret_free_app_server_config(
            {"catalog_path": str(link / "models.json")}, sandbox_mode="read-only",
        )
        self.assertNotIn("model_catalog_json", text)

    def test_private_config_retries_transient_windows_replace_failures(self):
        from unittest import mock

        replace = os.replace
        attempts = []

        def transient(source, target):
            attempts.append(target)
            if len(attempts) <= 3:
                error = PermissionError("transient fixture")
                error.winerror = (5, 32, 33)[len(attempts) - 1]
                raise error
            replace(source, target)

        with mock.patch.object(os, "replace", transient):
            path = write_private_app_server_config(self.root / "private", 'model = "fixture"\n')
        self.assertEqual(len(attempts), 4)
        self.assertEqual(path.read_bytes(), b'model = "fixture"\n')
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_build_user_inputs(self):
        items = AppServerClient.build_user_inputs("prompt", staged_images=[{"path":"/tmp/a.png"}], excerpts=[{"path":"x.py", "text":"print(1)"}])
        self.assertEqual(items[0], {"type":"text", "text":"prompt"})
        self.assertEqual(items[1]["type"], "text")
        self.assertEqual(items[2], {"type":"localImage", "path":"/tmp/a.png", "detail":"auto"})

    def test_diagnostic_redaction_covers_compound_secret_fields_and_reply_token(self):
        text = "AWS_SECRET_ACCESS_KEY=aws-secret AZURE_API_KEY_PRIMARY=azure-secret DB_PASSWORD_PROD=db-secret reply_token=reply-secret"
        clean = redact_diagnostic_text(text)
        self.assertNotIn("aws-secret", clean)
        self.assertNotIn("azure-secret", clean)
        self.assertNotIn("db-secret", clean)
        self.assertNotIn("reply-secret", clean)
        self.assertEqual(clean.count("<redacted>"), 4)

    def test_secret_free_config_forwards_verified_model_catalog_path(self):
        catalog = self.root / "models.json"
        catalog.write_text("{}", encoding="utf-8")
        toml, _, _ = build_secret_free_app_server_config(
            {"effective": {"provider": "relay"}, "catalog_path": str(catalog)},
            sandbox_mode="read-only",
        )
        import tomllib
        self.assertEqual(tomllib.loads(toml)["model_catalog_json"], str(catalog))

    def test_pool_isolation_and_idle_eviction(self):
        pool = AppServerPool(max_clients=2, idle_timeout_sec=0.1)
        key1 = ("home-a", 1, "policy-a", "0.172.0", "thread-a")
        key2 = ("home-b", 1, "policy-a", "0.172.0", "thread-a")
        c1 = pool.acquire(key1, cmd=self.cmd, cwd=self.root, env=self.env)
        c2 = pool.acquire(key2, cmd=self.cmd, cwd=self.root, env=self.env)
        self.assertIsNot(c1, c2)
        self.assertIs(c1, pool.acquire(key1, cmd=self.cmd, cwd=self.root, env=self.env))
        c1._last_used = 1.0
        c2._last_used = 100.15
        self.assertEqual(pool.evict_idle(now=100.2), [key1])
        self.assertEqual(len(pool), 1)
        pool.shutdown_all()
        self.assertEqual(len(pool), 0)

    def test_pending_question_callback_owns_reply_and_exact_rpc_id(self):
        seen = []
        pending = threading.Event()

        def receive(rpc_id, params):
            seen.append((rpc_id, params))
            pending.set()

        client = self.client(on_question_pending=receive, on_question_request=lambda _: {"unexpected": True})
        try:
            responses = []
            original = client.respond_server_request
            client.respond_server_request = lambda rpc_id, **message: responses.append((rpc_id, message))
            client.turn_start("thread-1", [{"type": "text", "text": "ask"}])
            self.assertTrue(pending.wait(2))
            self.assertEqual(seen[0][0], "question-1")
            self.assertEqual(seen[0][1]["id"], "q1")
            self.assertEqual(responses, [])
            client.respond_server_request = original
            client.respond_server_request(seen[0][0], result={"answers": {}})
            client.close()
            with self.assertRaises(AppServerError) as ctx:
                client.respond_server_request(seen[0][0], result={})
            self.assertEqual(ctx.exception.reason_code, "transport_lost")
        finally:
            client.close()

    def test_pool_exhaustion_never_evicts_active_lease(self):
        pool = AppServerPool(max_clients=1, idle_timeout_sec=0.01)
        key = ("home-a", 1, "policy", "0.172.0", "thread-a")
        other = (*key[:4], "thread-b")
        opts = {"cmd": self.cmd, "cwd": self.root, "env": self.env}
        try:
            first = pool.acquire(key, lease=True, **opts)
            pool.acquire_lease(key)
            pool.release_lease(key)
            self.assertEqual(pool.evict_idle(now=first.last_used + 100), [])
            with self.assertRaises(AppServerError) as ctx:
                pool.acquire(other, **opts)
            self.assertEqual(ctx.exception.reason_code, "pool_exhausted")
            self.assertIsNone(first.process.poll())
            pool.release_lease(key)
            self.assertIsNot(pool.acquire(other, **opts), first)
            self.assertIsNotNone(first.process.poll())
        finally:
            pool.shutdown_all()

    def test_reconnect_and_thread_read(self):
        first = self.client()
        self.assertEqual(first.thread_read("thread-1")["thread"]["id"], "thread-1")
        first.close()
        second = self.client()
        try:
            self.assertEqual(second.thread_read("thread-1")["thread"]["turns"], [])
            self.assertEqual(second.thread_read("thread-1", include_turns=True)["thread"]["turns"],
                             [{"id": "turn-1", "status": "inProgress"}])
        finally:
            second.close()

    def test_rejects_credentialed_base_url_and_disables_browser_computer_use(self):
        for bad_url in (
            "https://user:secret-pass@relay.example.invalid/v1",
            "https://relay.example.invalid/v1?api_key=sk-leak-123",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                build_secret_free_app_server_config(
                    {"effective": {"provider": "relay"}, "model_providers": {"relay": {"base_url": bad_url}}},
                    sandbox_mode="read-only",
                )
        import tomllib
        toml, _, _ = build_secret_free_app_server_config(
            {"effective": {"provider": "relay"},
             "model_providers": {"relay": {"base_url": "https://relay.example.invalid/v1",
                                           "query_params": {"deployment": "blue"}}}},
            sandbox_mode="read-only",
        )
        parsed = tomllib.loads(toml)
        self.assertFalse(parsed["features"]["browser_use"])
        self.assertFalse(parsed["features"]["computer_use"])
        self.assertEqual(parsed["model_providers"]["relay"]["query_params"], {"deployment": "blue"})

    def test_pool_replaces_disconnected_client_on_same_key(self):
        pool = AppServerPool(max_clients=2, idle_timeout_sec=60.0)
        key = ("home-a", 1, "policy-a", "0.172.0", "thread-a")
        try:
            first = pool.acquire(key, cmd=self.cmd, cwd=self.root, env=self.env)
            first._disconnected = True
            second = pool.acquire(key, cmd=self.cmd, cwd=self.root, env=self.env)
            self.assertIsNot(first, second)
        finally:
            pool.shutdown_all()

    def test_secret_free_config_includes_provider_name_and_allowlisted_booleans(self):
        import tomllib
        resolved = {
            "effective": {"model": "axon/deepseek-flash", "provider": "custom", "effort": "low"},
            "base_cfg": {
                "model_providers": {
                    "custom": {
                        "name": "Local LiteLLM",
                        "base_url": "http://127.0.0.1:4002/v1",
                        "wire_api": "responses",
                        "env_key": "LITELLM_API_KEY",
                        "requires_openai_auth": False,
                        "supports_websockets": True,
                    }
                }
            },
        }
        toml, _, _ = build_secret_free_app_server_config(resolved, sandbox_mode="workspace-write")
        parsed = tomllib.loads(toml)
        provider_tbl = parsed["model_providers"]["custom"]
        self.assertEqual(provider_tbl["name"], "Local LiteLLM")
        self.assertIs(provider_tbl["requires_openai_auth"], False)
        self.assertIs(provider_tbl["supports_websockets"], True)

        # Fallback provider name when name is omitted or blank; ignore non-boolean flags.
        resolved_fallback = {
            "effective": {"model": "gpt-test", "provider": "relay"},
            "model_providers": {
                "relay": {
                    "name": "   ",
                    "base_url": "https://relay.example.invalid/v1",
                    "requires_openai_auth": "sk-not-a-bool",
                    "supports_websockets": 1,
                }
            },
        }
        toml_fb, _, _ = build_secret_free_app_server_config(resolved_fallback, sandbox_mode="read-only")
        parsed_fb = tomllib.loads(toml_fb)
        self.assertEqual(parsed_fb["model_providers"]["relay"]["name"], "relay")
        self.assertNotIn("requires_openai_auth", parsed_fb["model_providers"]["relay"])
        self.assertNotIn("supports_websockets", parsed_fb["model_providers"]["relay"])

        # Headers-only custom provider must still emit [model_providers.<id>] table with name.
        resolved_hdr = {
            "effective": {"model": "gpt-test", "provider": "hdr-only"},
            "model_providers": {
                "hdr-only": {
                    "http_headers": {"X-Relay": "SYNTHETIC_HDR_SECRET"},
                }
            },
        }
        toml_hdr, hdr_env, _ = build_secret_free_app_server_config(resolved_hdr, sandbox_mode="read-only")
        parsed_hdr = tomllib.loads(toml_hdr)
        self.assertNotIn("SYNTHETIC_HDR_SECRET", toml_hdr)
        self.assertIn("SYNTHETIC_HDR_SECRET", hdr_env.values())
        self.assertEqual(parsed_hdr["model_providers"]["hdr-only"]["name"], "hdr-only")
        self.assertIn("X-Relay", parsed_hdr["model_providers"]["hdr-only"]["env_http_headers"])

    def test_initialize_sends_initialized_notification(self):
        wire_log = self.root / "init_wire.jsonl"
        recorder = self.root / "init_server.py"
        recorder.write_text(textwrap.dedent("""\
            import json, sys
            from pathlib import Path
            log = Path(sys.argv[1])
            for line in sys.stdin:
                msg = json.loads(line)
                with log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(msg) + "\\n")
                if "id" in msg and msg.get("method") == "initialize":
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"ok": True}}) + "\\n")
                    sys.stdout.flush()
                elif "id" in msg:
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}) + "\\n")
                    sys.stdout.flush()
        """), encoding="utf-8")
        client = AppServerClient([sys.executable, str(recorder), str(wire_log)], cwd=self.root, env=self.env)
        try:
            self.assertTrue(client.initialize()["ok"])
            # Synchronize with a follow-up request so the server has processed the preceding notification.
            client.request("ping", {})
            messages = [json.loads(line) for line in wire_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([m.get("method") for m in messages[:2]], ["initialize", "initialized"])
            self.assertNotIn("id", messages[1])
        finally:
            client.close()

    def test_pool_client_alive_checks_real_process_poll(self):
        pool = AppServerPool(max_clients=2, idle_timeout_sec=60.0)
        key = ("home-a", 1, "policy-a", "0.172.0", "thread-alive")
        try:
            first = pool.acquire(key, cmd=self.cmd, cwd=self.root, env=self.env)
            first.process.terminate()
            first.process.wait(timeout=3)
            # Simulate checking liveness before the reader thread sets _disconnected.
            first._disconnected = False
            first._closed = False
            self.assertFalse(AppServerPool._client_alive(first))
            second = pool.acquire(key, cmd=self.cmd, cwd=self.root, env=self.env)
            self.assertIsNot(first, second)
        finally:
            pool.shutdown_all()

    def test_pool_default_max_clients_at_least_five(self):
        pool = AppServerPool()
        self.assertGreaterEqual(pool.max_clients, 5)

    def test_stderr_ring_buffer_is_bounded_and_redacts_secrets(self):
        noisy = self.root / "noisy_stderr.py"
        noisy.write_text(textwrap.dedent("""\
            import json, sys
            for i in range(80):
                sys.stderr.write(f"line-{i:02d} diag Bearer SECRET_BEARER_999 sk-proj-SYNTHETIC9999999999 ENV_SUPER_SECRET_XYZ https://user:pass@relay.invalid/v1?api_key=abc\\n")
            sys.stderr.flush()
            for line in sys.stdin:
                msg = json.loads(line)
                if "id" in msg:
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"ok": True}}) + "\\n")
                    sys.stdout.flush()
        """), encoding="utf-8")
        env = dict(self.env, CUSTOM_API_KEY="ENV_SUPER_SECRET_XYZ")
        client = AppServerClient([sys.executable, str(noisy)], cwd=self.root, env=env)
        try:
            client.request("ping", {})
            deadline = time.monotonic() + 2.0
            while not any("line-79 diag" in line for line in client.stderr_tail(64)) and time.monotonic() < deadline:
                time.sleep(0.01)
            lines = client.stderr_tail(64)
            self.assertTrue(lines)
            self.assertLessEqual(len(lines), 64)
            joined = "\n".join(lines)
            self.assertIn("line-79 diag", joined)
            self.assertNotIn("line-00 diag", joined)
            for secret in ("SECRET_BEARER_999", "sk-proj-SYNTHETIC9999999999", "ENV_SUPER_SECRET_XYZ", "user:pass", "api_key=abc"):
                self.assertNotIn(secret, joined)
        finally:
            client.close()

    @unittest.skipUnless(os.name == "nt", "Windows console suppression flags")
    def test_windows_popen_uses_create_no_window_and_hidden_startupinfo(self):
        from unittest import mock
        captured: dict[str, object] = {}
        real_popen = subprocess.Popen

        def spy_popen(*args, **kwargs):
            captured.update(kwargs)
            return real_popen(*args, **kwargs)

        with mock.patch("codex_app_server_client.subprocess.Popen", side_effect=spy_popen):
            client = self.client()
            try:
                self.assertTrue(client.initialize()["ok"])
            finally:
                client.close()

        flags = int(captured.get("creationflags") or 0)
        self.assertTrue(flags & subprocess.CREATE_NO_WINDOW, f"missing CREATE_NO_WINDOW in {flags:#x}")
        self.assertFalse(flags & subprocess.DETACHED_PROCESS, f"unexpected DETACHED_PROCESS in {flags:#x}")
        si = captured.get("startupinfo")
        self.assertIsNotNone(si)
        self.assertTrue(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
        self.assertEqual(si.wShowWindow, subprocess.SW_HIDE)

    def test_secret_free_config_forwards_windows_and_sandbox_workspace_write_allowlist(self):
        import tomllib
        resolved = {
            "effective": {"model": "axon/deepseek-flash", "provider": "custom"},
            "base_cfg": {
                "allow_login_shell": True,
                "windows": {
                    "sandbox": "unelevated",
                    "sandbox_private_desktop": True,
                    "secret_key": "SHOULD_NOT_APPEAR",
                },
                "sandbox_workspace_write": {
                    "network_access": False,
                    "exclude_tmpdir_env_var": True,
                    "exclude_slash_tmp": False,
                    "writable_roots": ["C:/Windows", "/etc"],
                },
            },
            "worker_cfg": {
                "sandbox_workspace_write": {
                    "exclude_slash_tmp": True,
                }
            },
        }
        toml, _, policy_a = build_secret_free_app_server_config(resolved, sandbox_mode="workspace-write")
        parsed = tomllib.loads(toml)
        self.assertIs(parsed["allow_login_shell"], True)
        self.assertEqual(parsed["windows"], {"sandbox": "unelevated", "sandbox_private_desktop": True})
        self.assertEqual(
            parsed["sandbox_workspace_write"],
            {"network_access": False, "exclude_tmpdir_env_var": True, "exclude_slash_tmp": True},
        )
        self.assertNotIn("SHOULD_NOT_APPEAR", toml)
        self.assertNotIn("writable_roots", toml)

        # Invalid/unsafe windows.sandbox values must be rejected/ignored.
        bad = {
            "effective": {"model": "gpt-test", "provider": "custom"},
            "base_cfg": {
                "windows": {"sandbox": "danger-full-access"},
                "sandbox_workspace_write": {"network_access": "yes", "writable_roots": ["/"]},
            },
        }
        bad_toml, _, policy_b = build_secret_free_app_server_config(bad, sandbox_mode="workspace-write")
        bad_parsed = tomllib.loads(bad_toml)
        self.assertNotIn("windows", bad_parsed)
        self.assertNotIn("sandbox_workspace_write", bad_parsed)
        self.assertNotEqual(policy_a, policy_b)

        # Read-only mode keeps [windows] but does not emit [sandbox_workspace_write].
        ro_toml, _, _ = build_secret_free_app_server_config(resolved, sandbox_mode="read-only")
        ro_parsed = tomllib.loads(ro_toml)
        self.assertEqual(ro_parsed["windows"], {"sandbox": "unelevated", "sandbox_private_desktop": True})
        self.assertNotIn("sandbox_workspace_write", ro_parsed)

    def test_secret_free_config_forwards_context_window_respecting_policy(self):
        import tomllib
        # 1. Catalog matched_model window applies even when switching away from base default model.
        switched = {
            "effective": {"model": "axon/deepseek-flash", "provider": "custom"},
            "matched_model": {"slug": "axon/deepseek-flash", "context_window": 1000000},
            "base_cfg": {"model": "axon/gpt-6.2-sol", "model_context_window": 922000, "model_auto_compact_token_limit": 800000},
            "wb_cfg": {"mapping": {"context_window_policy": "same_model_only"}},
        }
        p1 = tomllib.loads(build_secret_free_app_server_config(switched, sandbox_mode="write")[0])
        self.assertEqual(p1["model_context_window"], 1000000)
        self.assertNotIn("model_auto_compact_token_limit", p1)

        # 2. Same model inherits base_cfg model_context_window and model_auto_compact_token_limit.
        same = {
            "effective": {"model": "axon/gpt-6.2-sol", "provider": "custom"},
            "base_cfg": {"model": "axon/gpt-6.2-sol", "model_context_window": 922000, "model_auto_compact_token_limit": 800000},
            "wb_cfg": {"mapping": {"context_window_policy": "same_model_only"}},
        }
        p2 = tomllib.loads(build_secret_free_app_server_config(same, sandbox_mode="write")[0])
        self.assertEqual(p2["model_context_window"], 922000)
        self.assertEqual(p2["model_auto_compact_token_limit"], 800000)

        # 3. always_forward forwards base_cfg window across different models; never_forward omits it.
        always = {
            "effective": {"model": "axon/other", "provider": "custom"},
            "base_cfg": {"model": "axon/gpt-6.2-sol", "model_context_window": 512000},
            "wb_cfg": {"mapping": {"context_window_policy": "always_forward"}},
        }
        self.assertEqual(tomllib.loads(build_secret_free_app_server_config(always, sandbox_mode="write")[0])["model_context_window"], 512000)

        never = {
            "effective": {"model": "axon/gpt-6.2-sol", "provider": "custom"},
            "base_cfg": {"model": "axon/gpt-6.2-sol", "model_context_window": 512000},
            "wb_cfg": {"mapping": {"context_window_policy": "never_forward"}},
        }
        self.assertNotIn("model_context_window", tomllib.loads(build_secret_free_app_server_config(never, sandbox_mode="write")[0]))

        # 4. Non-positive or bool values must be ignored.
        invalid_cw = {
            "effective": {"model": "axon/gpt-6.2-sol", "provider": "custom"},
            "matched_model": {"context_window": True},
            "base_cfg": {"model": "axon/gpt-6.2-sol", "model_context_window": -10},
        }
        self.assertNotIn("model_context_window", tomllib.loads(build_secret_free_app_server_config(invalid_cw, sandbox_mode="write")[0]))

    def test_real_codex_app_server_zero_network_custom_provider_and_sandbox_smoke(self):
        """Real-binary zero-network smoke test: verifies generated config loads cleanly and keeps workspaceWrite."""
        import codex_run
        try:
            codex_bin = codex_run.find_codex_bin()
        except OSError:
            self.skipTest("codex CLI not installed in this environment")
        launcher = codex_run._codex_launcher(codex_bin)
        if not codex_run.supports_app_server(codex_bin):
            self.skipTest("installed codex CLI does not support app-server --stdio")

        home = self.root / "real-cli-private-home"
        ws = self.root / "real-cli-ws"
        ws.mkdir(exist_ok=True)
        resolved = {
            "effective": {"model": "axon/deepseek-flash", "provider": "custom", "effort": "low"},
            "matched_model": {"slug": "axon/deepseek-flash", "context_window": 1000000},
            "base_cfg": {
                "allow_login_shell": True,
                "windows": {"sandbox": "unelevated"},
                "sandbox_workspace_write": {"network_access": False},
                "model_providers": {
                    "custom": {
                        "name": "Local Smoke Provider",
                        "base_url": "http://127.0.0.1:9/v1",
                        "wire_api": "responses",
                        "env_key": "AGY_SMOKE_TEST_KEY",
                        "requires_openai_auth": False,
                    }
                },
            },
            "env": {"AGY_SMOKE_TEST_KEY": "sk-smoke-zero-network"},
        }
        toml, child_env, _ = build_secret_free_app_server_config(resolved, sandbox_mode="workspace-write")
        write_private_app_server_config(home, toml)
        # Minimal allowlisted OS environment: explicitly exclude proxies and ambient credentials.
        safe_keys = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA")
        env = {k: v for k, v in os.environ.items() if k.upper() in safe_keys}
        env.update(child_env)
        env["CODEX_HOME"] = str(home)
        env["NO_PROXY"] = "*"
        client = AppServerClient([*launcher, "app-server", "--stdio"], cwd=ws, env=env)
        try:
            init_resp = client.initialize(timeout=10.0)
            self.assertIsInstance(init_resp, dict)
            write_thr = client.thread_start(
                cwd=str(ws),
                model="axon/deepseek-flash",
                sandbox="workspace-write",
                approval_policy="never",
                ephemeral=True,
                timeout=10.0,
            )
            self.assertTrue(write_thr.get("thread", {}).get("id"), write_thr)
            self.assertEqual(write_thr.get("sandbox", {}).get("type"), "workspaceWrite", write_thr)

            ro_thr = client.thread_start(
                cwd=str(ws),
                model="axon/deepseek-flash",
                sandbox="read-only",
                approval_policy="never",
                ephemeral=True,
                timeout=10.0,
            )
            self.assertTrue(ro_thr.get("thread", {}).get("id"), ro_thr)
            self.assertEqual(ro_thr.get("sandbox", {}).get("type"), "readOnly", ro_thr)
        finally:
            client.close()

    def test_windows_no_window_popen_kwargs_cross_platform(self):
        from types import SimpleNamespace
        from unittest import mock
        import codex_app_server_client as asc
        with mock.patch.object(asc.os, "name", "posix"):
            self.assertEqual(asc.windows_no_window_popen_kwargs(), {})
            self.assertEqual(asc.windows_no_window_popen_kwargs(new_process_group=True), {})
        fake_sub = SimpleNamespace(
            CREATE_NO_WINDOW=0x08000000,
            CREATE_NEW_PROCESS_GROUP=0x00000200,
            STARTF_USESHOWWINDOW=0x00000001,
            SW_HIDE=0,
            STARTUPINFO=lambda: SimpleNamespace(dwFlags=0, wShowWindow=1),
        )
        with mock.patch.object(asc.os, "name", "nt"), mock.patch.object(asc, "subprocess", fake_sub):
            kw = asc.windows_no_window_popen_kwargs(new_process_group=True)
            self.assertEqual(kw["creationflags"], 0x08000200)
            self.assertEqual(kw["startupinfo"].dwFlags, 0x00000001)
            self.assertEqual(kw["startupinfo"].wShowWindow, 0)


if __name__ == "__main__":
    unittest.main()
