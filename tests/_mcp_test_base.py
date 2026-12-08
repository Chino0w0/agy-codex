"""Shared fixtures and helpers for the MCP server integration tests."""

from __future__ import annotations


from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque, namedtuple
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_run  # noqa: E402
import mcp_server  # noqa: E402


FAKE_CODEX_SCRIPT = r"""
import json, os, sys, time, uuid
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.172.0", flush=True)
    sys.exit(0)
if "--help" in args and "exec" in args:
    print(
        "Usage: codex exec [OPTIONS]\n"
        "  --ignore-user-config\n"
        "  --sandbox <MODE>\n"
        "  --output-schema <FILE>\n"
        "  --json\n"
        "  --ephemeral\n"
        "  --thread-source <SRC>\n"
        "  --image <FILE>\n",
        flush=True,
    )
    sys.exit(0)
out_file = None
sleep_sec = 0.05
for i, a in enumerate(args):
    if a == "-o" and i + 1 < len(args):
        out_file = Path(args[i + 1])
workspace = Path(args[args.index("-C") + 1]) if "-C" in args else Path.cwd()
prompt = args[-1] if args else ""
if prompt == "-":
    prompt = sys.stdin.read()
if "SLEEP_LONG" in prompt:
    sleep_sec = 3.0

if "review" in args:
    assert args.index("-C") < args.index("review")
    assert args[args.index("-s") + 1] == "read-only"
    assert "--json" not in args and "--output-schema" not in args
    if "--uncommitted" in args:
        (workspace / "working.txt").write_text("edited during review", encoding="utf-8")
        text = '{"findings":[{"message":"Example finding","path":"working.txt","line":1}]}'
    elif "--base" in args:
        text = "No issues found."
    else:
        text = "Still reviewing."
    out_file.with_name("worker-argv.json").write_text(json.dumps({"args": args}), encoding="utf-8")
    out_file.write_text(text, encoding="utf-8")
    sys.exit(0)

sid = args[-2] if "resume" in args else str(uuid.uuid4())
print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
if out_file:
    out_file.with_name("worker-argv.json").write_text(json.dumps({
        "args": args, "home": os.environ.get("CODEX_HOME"),
    }), encoding="utf-8")
print(json.dumps({
    "type": "item.completed",
    "item": {"id": "cmd_1", "type": "command_execution", "command": "pwsh -c 'pytest -q'", "status": "completed", "exit_code": 0, "aggregated_output": "1 passed"}
}), flush=True)
time.sleep(sleep_sec)
if "WRITE_WORKTREE_OUTPUT" in prompt:
    (workspace / "working.txt").write_text("tracked edit", encoding="utf-8")
    (workspace / "untracked.txt").write_text("new output", encoding="utf-8")
if "STILL_INVESTIGATING" in prompt:
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Still investigating."}}), flush=True)
    sys.exit(0)
handoff = {
    "status": "done",
    "summary": f"Handled: {prompt[:40]}",
    "changed_files": ["src/demo.py"],
    "verification": [{"command": "pytest -q", "passed": True, "notes": "1 passed"}],
    "risks": [],
    "next_steps": []
}
if out_file:
    out_file.write_text(json.dumps(handoff), encoding="utf-8")
print(json.dumps({
    "type": "item.completed",
    "item": {"id": "msg_1", "type": "agent_message", "text": json.dumps(handoff)}
}), flush=True)
print(json.dumps({
    "type": "turn.completed",
    "usage": {"input_tokens": 1200, "cached_input_tokens": 600, "output_tokens": 150, "reasoning_output_tokens": 20}
}), flush=True)
"""




class McpServerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.codex_home = self.root / ".codex"
        self.data_dir = self.root / "plugin_data"
        self.workdir = self.root / "repo"
        self.codex_home.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workdir.mkdir(parents=True, exist_ok=True)

        (self.codex_home / "config.toml").write_text(
            '\n'.join(
                [
                    'model = "demo/model-a"',
                    'model_provider = "gw"',
                    'model_reasoning_effort = "high"',
                    "",
                    "[model_providers.gw]",
                    'name = "Gateway"',
                    'base_url = "https://gw.example.com/v1"',
                    'experimental_bearer_token = "secret-gw-token-999"',
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

        # Create a fake executable wrapper script invoking python with FAKE_CODEX_SCRIPT
        fake_py = self.root / "fake_codex.py"
        fake_py.write_text(FAKE_CODEX_SCRIPT, encoding="utf-8", newline="\n")
        if os.name == "nt":
            fake_bin = self.root / "fake_codex.cmd"
            fake_bin.write_text(f'@echo off\r\n"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
        else:
            fake_bin = self.root / "fake_codex.sh"
            fake_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
            fake_bin.chmod(0o755)
        self.fake_bin = fake_bin

        self._old_env = {
            "CODEX_HOME": os.environ.get("CODEX_HOME"),
            "AGY_CODEX_DATA_DIR": os.environ.get("AGY_CODEX_DATA_DIR"),
            "CODEX_BIN": os.environ.get("CODEX_BIN"),
            "ANTIGRAVITY_CONVERSATION_ID": os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
            "GIT_CEILING_DIRECTORIES": os.environ.get("GIT_CEILING_DIRECTORIES"),
        }
        os.environ["CODEX_HOME"] = str(self.codex_home)
        os.environ["AGY_CODEX_DATA_DIR"] = str(self.data_dir)
        os.environ["CODEX_BIN"] = str(self.fake_bin)
        os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root.resolve())

        self.manager = mcp_server.RunManager(data_dir=self.data_dir, codex_home=self.codex_home)
        self.server = mcp_server.McpServer(manager=self.manager)

    def tearDown(self) -> None:
        self.manager.shutdown()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        # Windows may observe a directory entry that disappeared after the rmtree scan.
        for attempt in range(5):
            try:
                self._tmp.cleanup()
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (32, 145) or attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _call_tool_raw(self, req_id: int, name: str, arguments: dict[str, object]) -> dict[str, object]:
        return self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )

    def _assert_rejected(self, resp: dict[str, object]) -> str:
        if "error" in resp:
            err_obj = resp["error"]
            msg = str(err_obj.get("message") or "")
            self.assertTrue(len(msg) > 0)
            return msg
        result = resp.get("result") or {}
        sc = result.get("structuredContent") or {}
        is_err = bool(result.get("isError")) or sc.get("ok") is False
        self.assertTrue(is_err, f"Expected tool call to be rejected, got: {resp!r}")
        msg = str(sc.get("error") or sc.get("message") or "")
        if not msg and isinstance(result.get("content"), list) and result["content"]:
            msg = str(result["content"][0].get("text") or "")
        self.assertTrue(len(msg) > 0)
        return msg

    def _test_state(self, run_id: str = "test-run", **kwargs) -> mcp_server.RunState:
        return mcp_server.RunState(run_id, str(self.workdir), "read-only", "isolated",
                                   None, None, None, None, "test", **kwargs)

    def _runtime_tool(self, name, **arguments):
        response = self._call_tool_raw(251, name, arguments)
        self.assertIn("result", response, response)
        return response["result"]["structuredContent"]

    def _completed_runtime_run(self, **kwargs):
        params = {"prompt": "Full original contract for the runtime tests", "cwd": str(self.workdir), **kwargs}
        run = self._runtime_tool("start_codex_task", **params)
        self.assertEqual(self.manager.wait_runs([run["run_id"]], timeout=10)["status"], "done")
        return self.manager._get_summary(run["run_id"])

    def _write_lifecycle_state(self, rid, **fields):
        path = self.manager._state_path(rid)
        mcp_server.codex_catalog.atomic_write_text(path, json.dumps({
            "run_id": rid, "status": "done", "started_at": time.time(), **fields,
        }))
        return path

    def _init_review_repo(self) -> str:
        if not codex_run.find_git_bin(codex_run.build_exec_env()):
            self.skipTest("Git not installed")

        def git(*args):
            result = codex_run.run_git(self.workdir, list(args))
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        git("init", "-q")
        (self.workdir / "working.txt").write_text("tracked baseline", encoding="utf-8")
        git("add", "working.txt")
        tree = git("write-tree")
        oid = git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit-tree", tree, "-m", "fixture")
        git("update-ref", "HEAD", oid)
        git("update-ref", "refs/heads/review-base", oid)
        return oid

