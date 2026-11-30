"""Integration tests for the standard-library sidecar and its read-only contract."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote


SERVER = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server" / "sidecar_server.py"
PORT_ENV = "ANTIGRAVITY_SIDECAR_WEB_PORT"
TOKEN_ENV = "ANTIGRAVITY_SIDECAR_UI_TOKEN"
TOKEN = "host-secret+x/y&z"
# Windows TerminateProcess 不派发 Python SIGTERM；以 stdin 触发真实 SIGINT 处理器。
RUN_WITH_INTERRUPT = """
import _thread, runpy, sys, threading
def interrupt_on_input():
    if sys.stdin.buffer.read(1):
        _thread.interrupt_main()
threading.Thread(target=interrupt_on_input, daemon=True).start()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n", encoding="utf-8", newline="\n")


class TestSidecar(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "plugin data"
        self.data.mkdir()
        self.marker = self.data / ".agy-codex-data.json"
        write_json(self.marker, {"product": "agy-codex", "schema_version": 1, "created_at": "2026-01-01T00:00:00Z"})
        self.ready = self.data / "sidecar-ready.json"
        self.env = {k: v for k, v in os.environ.items() if k not in {PORT_ENV, TOKEN_ENV, "AGY_CODEX_DATA_DIR"}}

    def _request(self, method: str, path: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            conn.request(method, path, headers=headers or {})
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def _stop(self, proc: subprocess.Popen) -> tuple[str, str]:
        try:
            out, err = proc.communicate(input=b"x", timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5)
            self.fail("Sidecar did not stop after interrupt")
        return out.decode("utf-8"), err.decode("utf-8")

    def _cleanup_process(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            self._stop(proc)
        else:
            proc.communicate(timeout=5)

    def _launch(self, *, interval: str = "60", ttl: str = "30", use_env: bool = False) -> subprocess.Popen:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        env = {**self.env, PORT_ENV: str(self.port), TOKEN_ENV: TOKEN}
        args = ["--heartbeat-interval", interval, "--heartbeat-ttl", ttl]
        if use_env:
            env["AGY_CODEX_DATA_DIR"] = str(self.data)
        else:
            args += ["--data-dir", str(self.data)]
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", RUN_WITH_INTERRUPT, str(SERVER), *args],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self._cleanup_process, proc)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                code, _, _ = self._request("GET", "/healthz", {"x-sidecar-token": TOKEN})
                if code == 200:
                    return proc
            except OSError:
                time.sleep(0.03)
        self.fail(f"Sidecar did not reach healthy state; process poll={proc.poll()}")

    def test_missing_and_invalid_host_credentials_exit_without_files(self) -> None:
        for port, token in [(None, TOKEN), ("12345", None), ("12345", ""), ("invalid", TOKEN), ("0", TOKEN),
                            ("65536", TOKEN), ("-1", TOKEN), ("1.5", TOKEN)]:
            with self.subTest(port=port, token_present=bool(token)):
                env = self.env.copy()
                if port is not None:
                    env[PORT_ENV] = port
                if token is not None:
                    env[TOKEN_ENV] = token
                proc = subprocess.run([sys.executable, "-B", str(SERVER)], env=env, capture_output=True, timeout=4)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(b"not starting", proc.stderr)
                self.assertNotIn(TOKEN.encode(), proc.stderr + proc.stdout)
                self.assertFalse(self.ready.exists())

    def test_token_match_uses_constant_time_comparison(self) -> None:
        spec = importlib.util.spec_from_file_location("tested_sidecar", SERVER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        handler = module.Handler.__new__(module.Handler)
        handler.server = SimpleNamespace(token=TOKEN.encode())
        with mock.patch.object(module.hmac, "compare_digest", wraps=hmac.compare_digest) as compare:
            self.assertTrue(handler._matches_token(TOKEN))
            compare.assert_called_once_with(TOKEN.encode(), TOKEN.encode())
            compare.reset_mock()
            self.assertFalse(handler._matches_token("wrong", header=True))
            self.assertTrue(compare.called)

    def test_origin_session_auth_and_security_headers_never_log_credentials(self) -> None:
        proc = self._launch()
        bad = "BAD-TOKEN-DO-NOT-LOG"
        for path, headers in [("/healthz", {"x-sidecar-token": bad}), ("/?token=" + bad, {}),
                              ("/api/snapshot?token=" + quote(TOKEN), {}), ("/api/snapshot", {})]:
            with self.subTest(path=path, headers=headers):
                self.assertEqual(self._request("GET", path, headers)[0], 401)
        self.assertEqual(self._request("GET", "/healthz", {"x-sidecar-token": TOKEN})[0], 200)
        self.assertEqual(self._request("GET", "/healthz", {"Authorization": "Bearer " + TOKEN})[0], 200)
        code, redirect, body = self._request("GET", "/?token=" + quote(TOKEN, safe=""))
        self.assertEqual((code, body), (302, b""))
        self.assertRegex(redirect["Location"], r"^/#sid=[a-f0-9]{64}$")
        sid = redirect["Location"].split("=", 1)[1]
        self.assertNotIn(TOKEN, redirect["Location"])
        code, page_headers, page = self._request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("完整工作台".encode(), page)
        self.assertNotIn(TOKEN.encode(), page)
        self.assertNotIn(sid.encode(), page)
        self.assertEqual(self._request("GET", "/healthz", {"x-sidecar-token": sid})[0], 200)
        code, snapshot_headers, body = self._request("GET", "/api/snapshot", {"Authorization": "Bearer " + sid})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["groups"], [])
        denied = self._request("GET", "/healthz", {"Cookie": f"agy_codex_sidecar_session={sid}"})[1]
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as conn:
            conn.sendall(b"GET /healthz\r\n\r\n")
            with conn.makefile("rb") as raw:
                response = raw.read()
        self.assertIn(b"401 Unauthorized", response)
        self.assertIn(b"Cache-Control: no-store", response)
        for headers in (redirect, page_headers, snapshot_headers, denied):
            self.assertNotIn("Set-Cookie", headers)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(headers["Pragma"], "no-cache")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'; style-src 'unsafe-inline'; "
                             "script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:")
        out, err = self._stop(proc)
        self.assertEqual(proc.returncode, 0, err)
        for secret in (bad, TOKEN, quote(TOKEN, safe=""), sid):
            self.assertNotIn(secret, out + err)

    def test_headless_chromium_isolates_session_storage_between_ports_in_same_tab(self) -> None:
        chrome = next((exe for name in ("chromium", "chromium-browser", "google-chrome", "chrome", "msedge")
                       if (exe := shutil.which(name))), None)
        if not chrome and os.name == "nt":
            chrome = next((str(path) for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
                           if (base := os.environ.get(env))
                           for relative in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe")
                           if (path := Path(base) / relative).is_file()), None)
        node = shutil.which("node")
        if not chrome or not node or subprocess.run([node, "-e", "process.exit(typeof WebSocket!=='function'?1:0)"],
                                                    timeout=5, capture_output=True).returncode:
            self.skipTest("Chromium and Node with built-in WebSocket are required for browser smoke coverage")
        origins, sids = [], []
        for _ in range(2):
            self._launch()
            origins.append(f"http://127.0.0.1:{self.port}")
            _, headers, _ = self._request("GET", "/?token=" + quote(TOKEN, safe=""))
            self.assertNotIn("Set-Cookie", headers)
            sids.append(headers["Location"].split("=", 1)[1])
        self.assertNotEqual(*sids)
        self.assertEqual(self._request("GET", "/api/snapshot", {"Authorization": "Bearer " + sids[0]})[0], 401)
        profile = self.root / "chromium-profile"
        browser = subprocess.Popen([
            chrome, "--headless", "--disable-gpu", "--disable-background-networking", "--disable-component-update",
            "--no-first-run", "--no-default-browser-check", "--disable-sync", "--remote-debugging-port=0",
            f"--user-data-dir={profile}", "about:blank",
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop_browser, browser)
        port_file = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 10
        port = None
        while time.monotonic() < deadline and browser.poll() is None:
            if port_file.is_file():
                if lines := port_file.read_text(encoding="utf-8").splitlines():
                    port = lines[0]
                    break
            time.sleep(.05)
        self.assertIsNotNone(port, f"Chromium did not publish its debugging port: {browser.poll()}")
        program = r"""
const [port,a,b,query,sidA,sidB]=process.argv.slice(1);
(async()=>{
  const tabs=await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const ws=new WebSocket(tabs.find(tab=>tab.type==='page').webSocketDebuggerUrl);
  await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject;});
  let next=0;
  const pending=new Map();
  ws.onmessage=({data})=>{const msg=JSON.parse(data);if(pending.has(msg.id))pending.get(msg.id)(msg);};
  const call=(method,params)=>new Promise((resolve,reject)=>{
    const id=++next;pending.set(id,msg=>{pending.delete(id);msg.error?reject(msg.error):resolve(msg.result);});
    ws.send(JSON.stringify({id,method,params}));
  });
  async function verify(url,origin,sid,notice){
    await call('Page.navigate',{url});
    for(let i=0;i<100;i++){
      await new Promise(resolve=>setTimeout(resolve,50));
      const r=await call('Runtime.evaluate',{returnByValue:true,expression:`({origin:location.origin,
        url:location.href,sid:sessionStorage.getItem('agy_codex_sidecar_sid'),
        notice:document.querySelector('#notice')?.textContent||''})`});
      const data=r.result.value;
      if(data?.origin===origin&&data.url===origin+'/'&&data.sid===sid&&data.notice.includes(notice))return;
    }
    throw new Error('Unexpected sessionStorage or snapshot state after navigation');
  }
  try{
    await verify(a+query,a,sidA,'当前范围没有任务');
    await verify(b+'/',b,null,'认证已失效');
    await verify(b+query,b,sidB,'当前范围没有任务');
    await verify(a+'/',a,sidA,'当前范围没有任务');
    await verify(b+'/',b,sidB,'当前范围没有任务');
  }finally{ws.close();}
})().catch(error=>{console.error(error);process.exit(1);});
"""
        result = subprocess.run([node, "-e", program, port, *origins, "/?token=" + quote(TOKEN, safe=""), *sids],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))

    @staticmethod
    def _stop_browser(browser: subprocess.Popen) -> None:
        if browser.poll() is None:
            browser.terminate()
        try:
            browser.wait(timeout=8)
        except subprocess.TimeoutExpired:
            browser.kill()
            browser.wait(timeout=5)

    def test_heartbeat_is_refreshed_secret_free_and_owned_by_this_instance(self) -> None:
        proc = self._launch(interval="0.07", ttl="2", use_env=True)
        ready = json.loads(self.ready.read_bytes())
        self.assertEqual(set(ready), {"product", "layout", "instance_id", "data_dir_hash", "pid", "updated_at", "ttl_sec"})
        self.assertEqual(ready["layout"], "sidecar-capsule")
        self.assertEqual(ready["product"], "agy-codex")
        self.assertEqual(ready["pid"], proc.pid)
        self.assertEqual(ready["ttl_sec"], 2)
        self.assertEqual(ready["data_dir_hash"], hashlib.sha256(str(self.data.resolve()).encode()).hexdigest()[:16])
        self.assertEqual(str(uuid.UUID(ready["instance_id"])), ready["instance_id"])
        self.assertNotIn(TOKEN.encode(), self.ready.read_bytes())
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            next_ready = json.loads(self.ready.read_bytes())
            if next_ready["updated_at"] > ready["updated_at"]:
                break
            time.sleep(0.02)
        self.assertGreater(next_ready["updated_at"], ready["updated_at"])
        self.assertEqual(next_ready["instance_id"], ready["instance_id"])
        marker_before = self.marker.read_bytes()
        self._stop(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(set(self.data.iterdir()), {self.marker})
        self.assertEqual(self.marker.read_bytes(), marker_before)

        proc = self._launch()
        other = {**ready, "instance_id": str(uuid.uuid4())}
        write_json(self.ready, other)
        self._stop(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(self.ready.read_bytes()), other)

    def test_unowned_and_missing_roots_are_not_modified(self) -> None:
        self.marker.unlink()
        proc = self._launch()
        self._stop(proc)
        self.assertEqual(list(self.data.iterdir()), [])
        self.data.rmdir()
        proc = self._launch()
        self._stop(proc)
        self.assertFalse(self.data.exists())

    def test_snapshot_projects_only_allowed_fields_and_filters_grouped_runs(self) -> None:
        raw = {
            "run_id": "one", "thread_group_id": "thread", "turn_index": 1, "title": "Read only", "status": "done",
            "parent_session_id": "parent-a", "parent_session_title": "Session A", "started_at": 1,
            "completed_commands": 4, "work_digest": "first summary", "health_reason": {"secret": "hidden"},
            "prompt": "raw prompt secret", "result": {"summary": "raw result secret"},
            "log_file": "raw log path", "output_file": "raw output path", "cwd": "raw cwd path",
        }
        state1, state2, state3 = (self.data / "runs" / name / "state.json" for name in ("one", "two", "three"))
        write_json(state1, raw)
        write_json(state2, {**raw, "run_id": "two", "turn_index": 2, "status": "running", "started_at": 2,
                            "work_digest": "X" * 200, "closed": True})
        write_json(state3, {"run_id": "three", "parent_session_id": "parent-b", "status": "running"})
        config = self.data / "workbench-config.json"
        ledger = self.data / "stats-ledger.jsonl"
        write_json(config, {"ssh_key": "private-config"})
        ledger.write_bytes(b"ledger is not a source\n")
        checked = (state1, state2, state3, config, ledger)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in checked}
        self._launch()
        auth = {"x-sidecar-token": TOKEN}
        status, headers, body = self._request("GET", "/api/snapshot", auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual({group["thread_group_id"] for group in json.loads(body)["groups"]}, {"thread", "three"})
        status, _, body = self._request("GET", "/api/snapshot?parent_session_id=parent-a&include_closed=1", auth)
        self.assertEqual(status, 200)
        self.assertEqual(len(groups := json.loads(body)["groups"]), 1)
        group = groups[0]
        self.assertEqual(group["thread_group_id"], "thread")
        self.assertEqual(group["turn_count"], 2)
        self.assertEqual(group["status"], "running")
        self.assertEqual(group["latest_summary"], "X" * 140)
        first = group["turns"][0]
        self.assertEqual(first["completed_commands"], 4)
        self.assertEqual(first["health_reason"], "")
        self.assertEqual([turn["run_id"] for turn in group["turns"]], ["one", "two"])
        for omitted in (b"prompt", b"log_file", b"output_file", b"result", b"cwd", b"secret", b"raw ",
                        b"private-config", b"parent-b", b"ledger"):
            self.assertNotIn(omitted, body)
        for filters in ("parent_session_id=", "parent_session_id=%00a", "parent_session_id=%C2%85", "parent_session_id=%FF",
                        "parent_session_id=" + "x" * 257, "include_closed=2", "include_closed=0&include_closed=1"):
            with self.subTest(filters=filters):
                self.assertEqual(self._request("GET", "/api/snapshot?" + filters, auth)[0], 400)
        for method in ("POST", "HEAD", "OPTIONS", "PATCH", "CUSTOM"):
            code, headers, _ = self._request(method, "/api/snapshot", auth)
            self.assertEqual((code, headers["Allow"]), (405, "GET"))
        for path in ("/workbench-config.json", "/../api/snapshot", "/%2E%2E/workbench-config.json", "//api/snapshot"):
            self.assertEqual(self._request("GET", path, auth)[0], 404)
        for path, (content, mtime) in before.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (content, mtime))


if __name__ == "__main__":
    unittest.main()
