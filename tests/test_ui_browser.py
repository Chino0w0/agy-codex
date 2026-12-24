"""Real Chromium monitor checks, using only an isolated profile and synthetic data."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


TESTS = Path(__file__).resolve().parent
UI = TESTS.parent / "plugin" / "agy-codex" / "ui-src"


def find_chrome():
    if os.name == "nt":
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base and (exe := Path(base) / "Google/Chrome/Application/chrome.exe").is_file():
                return str(exe)
    names = ("google-chrome", "chrome", "chromium", "chromium-browser", "msedge")
    return next((exe for name in names if (exe := shutil.which(name))), None)


class TestUiBrowser(unittest.TestCase):
    def test_monitor_interactions(self):
        if os.name == "nt" and (
            os.environ.get("AGY_CODEX_RUN_BROWSER_TESTS") != "1"
            or os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1"
            or os.environ.get("CODEX_SANDBOX")
        ):
            self.skipTest("Set AGY_CODEX_RUN_BROWSER_TESTS=1 on a trusted non-sandbox Windows host")
        chrome, node = find_chrome(), shutil.which("node")
        if not chrome or not node or not (UI / "node_modules/esbuild").is_dir():
            self.skipTest("Chromium, Node and the UI build dependencies are required")
        if subprocess.run([node, "-e", "process.exit(typeof WebSocket === 'function' ? 0 : 1)"],
                          timeout=5, capture_output=True).returncode:
            self.skipTest("Node with built-in WebSocket is required")

        with tempfile.TemporaryDirectory(prefix="agy-ui-chrome-") as profile:
            with subprocess.Popen([
                chrome, "--headless", "--no-first-run", "--no-default-browser-check", "--disable-gpu",
                "--disable-background-networking", "--disable-component-update", "--disable-sync",
                "--disable-extensions", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND",
                "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank",
            ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as browser:
                try:
                    port = self.wait_for_port(browser, Path(profile) / "DevToolsActivePort")
                    result = subprocess.run(
                        [node, str(TESTS / "ui_browser.mjs"), port], cwd=UI, timeout=45,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                    )
                    self.assertEqual(result.returncode, 0, result.stdout)
                    if os.environ.get("AGY_CODEX_RUN_BROWSER_TESTS") == "1":
                        print(result.stdout, end="")
                finally:
                    # 正常由 CDP 关闭浏览器；驱动异常时也只回收这次启动的进程。
                    try:
                        browser.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        browser.kill()

    def wait_for_port(self, browser, path):
        deadline = time.monotonic() + 10
        while browser.poll() is None and time.monotonic() < deadline:
            if path.is_file():
                lines = path.read_text(encoding="utf-8").splitlines()
                if lines and lines[0].isdigit():
                    return lines[0]
            time.sleep(0.05)
        self.fail(f"Chrome did not publish its debugging port (exit={browser.poll()})")
