"""CLI engine regression tests using local child processes only."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_run  # noqa: E402


class ExecEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="agy-exec-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.data = self.root / "data"
        self.log = self.root / "codex.log"
        self.output = self.root / "output.txt"

    def execute(self, script, *, prompt=None, timeout=5, review=False):
        return codex_run.run_codex(
            [sys.executable, "-I", "-c", script, str(self.log), str(self.output)],
            self.log, self.output, timeout, quiet=True, raw=True, stdin_prompt=prompt,
            codex_home=self.home, data_dir=self.data, cwd=self.root, native_review=review,
        )

    def test_drains_stdout_before_child_reads_large_prompt_and_streams_log(self):
        script = """
import sys, time
from pathlib import Path
log, output = map(Path, sys.argv[1:])
print('model: local-model')
for i in range(512):
    print('x' * 2048)
sys.stdout.flush()
for _ in range(200):
    if log.exists() and log.stat().st_size > 500000:
        break
    time.sleep(.01)
else:
    sys.exit(2)
output.write_text(str(len(sys.stdin.read())), encoding='utf-8')
print('tokens used')
print('1,234')
"""
        prompt = "a" * (2 * 1024 * 1024)
        result = self.execute(script, prompt=prompt)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["result"], str(len(prompt)))
        self.assertEqual((result["model"], result["tokens_used"]), ("local-model", 1234))
        self.assertGreater(self.log.stat().st_size, 1024 * 1024)

    def test_timeout_while_child_never_reads_prompt(self):
        start = time.monotonic()
        result = self.execute("import time; time.sleep(20)", prompt="x" * 2_000_000, timeout=1)
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual((result["exit_code"], result["timed_out"]), (124, True))
        self.assertIn("Timed out after 1s", self.log.read_text(encoding="utf-8"))

    def test_log_open_failure_terminates_spawned_child(self):
        self.log = self.root / "missing" / "codex.log"
        with mock.patch.object(codex_run, "terminate_process_tree", wraps=codex_run.terminate_process_tree) as tree:
            with self.assertRaises(FileNotFoundError):
                self.execute("import time; time.sleep(20)")
        self.assertIsNotNone(tree.call_args.args[0].poll())

    def test_invalid_event_shapes_and_invalid_utf8_do_not_abort_execution(self):
        result = self.execute("""
import sys
from pathlib import Path
print('{"type":"item.completed","item":[42]}')
print('{"type":"turn.completed","usage":{"input_tokens":NaN}}')
print('{"nested":' + '[' * 2000 + ']' * 2000 + '}')
print('{"type":"turn.completed","usage":{"input_tokens":"42","cached_input_tokens":true,"output_tokens":-2}}')
print('{"type":"turn.completed","usage":{"input_tokens":false,"output_tokens":7,"reasoning_output_tokens":{}}}')
Path(sys.argv[2]).write_bytes(bytes([65, 255, 66]))
""")
        self.assertEqual(result["result"], "A\ufffdB")
        self.assertEqual(result["tokens_used"], 49)
        self.assertEqual(result["usage"]["cached_input_tokens"], 0)

    def test_review_uses_last_text_block_not_source_events(self):
        result = self.execute("""
print('codex')
print('Reviewing.')
print('{"type":"turn.failed","message":"source text","model":"not-a-model"}')
print('  CODEX ')
print('The refactor preserves both return paths.')
print('tokens used')
print('4,321')
""", review=True)
        self.assertEqual(result["status"], "done")
        self.assertIsNone(result["model"])
        self.assertEqual(result["tokens_used"], 4321)
        self.assertEqual(result["result"], "The refactor preserves both return paths.")
        self.assertEqual(self.execute("print('codex')", review=True)["status"], "error")

    def test_review_target_rejects_search_before_probe_and_cli_validates_git_ref(self):
        with self.assertRaisesRegex(ValueError, "search"):
            codex_run.build_codex_command("codex", self.root, self.output, search=True,
                                          review_target={"kind": "uncommitted"})
        argv = ["codex_run", "review", "-C", str(self.root), "--base=--unsafe", "--log-dir", str(self.data)]
        with (mock.patch.object(sys, "argv", argv),
              mock.patch.object(codex_run, "find_codex_bin", return_value="codex"),
              mock.patch.object(codex_run, "get_codex_home", return_value=self.home),
              mock.patch.object(codex_run, "get_plugin_data_dir", return_value=self.data),
              mock.patch.object(codex_run, "validate_review_target", wraps=codex_run.validate_review_target) as validate,
              self.assertRaisesRegex(ValueError, "non-option")):
            codex_run.main()
        validate.assert_called_once_with(self.root.resolve(), {"kind": "base", "ref": "--unsafe"})

    def test_windows_batch_shim_checks_complete_command_not_just_images(self):
        caps = {"probed": True, "flags": list(codex_run._CLI_CAPABILITIES), "resume_flags": []}
        config = {"requested": {}, "effective": {"mode": "read-only", "config_mode": "inherit"},
                  "wb_cfg": {}, "worker_cfg": {}, "catalog_path": None, "warnings": []}

        def build(executable="codex.cmd", cwd=self.root, output=self.output, model="ok", **kwargs):
            resolved = {**config, "effective": {**config["effective"], "model": model}}
            return codex_run.build_codex_command(
                executable, cwd, output, codex_home=self.home, data_dir=self.data,
                check_git=False, resolved_config=resolved, **kwargs,
            ).argv

        with (mock.patch.object(codex_run, "os", wraps=os) as system,
              mock.patch.object(codex_run, "probe_cli_capabilities", return_value=caps),
              mock.patch.object(codex_run, "build_worker_env", return_value={}),
              mock.patch.object(codex_run, "_codex_launcher", side_effect=lambda binary: [binary])):
            system.name = "nt"
            self.assertEqual(build()[0], "codex.cmd")
            self.assertEqual(build("codex.exe", model="a&b")[0], "codex.exe")
            for kwargs in ({"cwd": self.root / "bad&dir"}, {"output": self.root / "bad%dir"},
                           {"add_dir": ["bad!dir"]}, {"model": 'bad"name'}, {"model": "bad^name"}):
                with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "metacharacters"):
                    build("codex.BAT", **kwargs)
