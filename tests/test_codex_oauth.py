"""Private OAuth lifecycle without contacting external services."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "agy-codex" / "server"))
import codex_catalog
import codex_oauth as oauth

FAKE = r'''
import os, pathlib, sys, time
home = pathlib.Path(os.environ['CODEX_HOME'])
assert 'OPENAI_API_KEY' not in os.environ
assert not any(k.startswith('ANTIGRAVITY_') for k in os.environ)
assert os.environ['NO_COLOR'] == '1'
if 'app-server' in sys.argv:
    import json
    for line in sys.stdin:
        msg = json.loads(line)
        if 'id' not in msg:
            continue
        if msg['method'] == 'initialize':
            result = {}
        else:
            assert msg['method'] == 'account/read' and msg['params']['refreshToken'] is True
            valid = (home/'auth.json').read_bytes() != b'expired'
            result = {'account': {'type': 'chatgpt'} if valid else None}
        print(json.dumps({'id': msg['id'], 'result': result}), flush=True)
    sys.exit(0)
assert not (home/'auth.json').exists()
if sys.argv[1] == 'device': assert '--device-auth' in sys.argv
assert 'login' in sys.argv
print('access_token=NEVER_SHOW_THIS', flush=True)
print('https://example.org/?secret=NEVER_SHOW_THIS', flush=True)
print('https://auth.openai.com/codex/device and code ABCD-EFGH', flush=True)
(home/'auth.json').write_text('{"tokens":{"access_token":"oauth-private-only"}}')
if sys.argv[1] == 'hold': time.sleep(30)
if sys.argv[1] == 'fail': sys.exit(1)
'''


class PrivateOAuthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.data, self.source = root / 'plugin', root / 'personal'
        self.source.mkdir()
        self.personal = self.source / 'auth.json'
        self.personal.write_bytes(b'PERSONAL MUST NOT MOVE')
        self.home = codex_catalog.get_private_codex_home_by_id(self.data, oauth.OAUTH_PRIVATE_HOME_ID)
        verify = patch.object(oauth, '_verify', wraps=oauth._verify)
        self.verify = verify.start()
        self.addCleanup(verify.stop)

    def status(self):
        return oauth.get_private_oauth_status(self.data, self.source)

    def until(self, fn):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if result := fn():
                return result
            time.sleep(0.02)
        self.fail('OAuth state did not settle')

    def start(self, mode, *, device_auth=True):
        def cleanup():
            oauth.cancel_private_oauth_login(self.data)
            self.until(lambda: self.home not in oauth._jobs)
        self.addCleanup(cleanup)
        with patch.object(oauth.codex_run, '_codex_launcher', return_value=[sys.executable, '-u', '-c', FAKE, mode]), \
                patch.dict(os.environ, {'OPENAI_API_KEY': 'NEVER_INHERIT', 'ANTIGRAVITY_CSRF_TOKEN': 'test-only',
                                        'ANTIGRAVITY_SIDECAR_UI_TOKEN': 'test-only', 'ANTIGRAVITY_LS_ADDRESS': 'local'}):
            return oauth.start_private_oauth_login(self.data, self.source, codex_bin=sys.executable, device_auth=device_auth)

    def test_success_verifies_private_account_then_logout_leaves_personal_auth_untouched(self):
        self.assertEqual(self.status()['status'], 'not_logged_in')
        self.assertEqual(self.start('ok')['status'], 'login_pending')
        ready = self.until(lambda: info if (info := self.status())['ready'] else None)
        self.assertTrue(ready['handshake_verified'])
        self.assertTrue(ready['private_oauth']['auth_exists'])
        self.verify.assert_called_once()
        self.assertEqual(self.verify.call_args.args[0].home, self.home)
        self.assertTrue((self.home / 'auth.json').is_file())
        self.assertEqual(oauth.logout_private_oauth(self.data)['status'], 'not_logged_in')
        self.assertFalse((self.home / 'auth.json').exists())
        self.assertFalse((self.home / oauth._HANDSHAKE).exists())
        self.assertEqual(self.personal.read_bytes(), b'PERSONAL MUST NOT MOVE')

    def test_single_flight_display_is_redacted_and_cancel_rolls_back(self):
        self.start('hold')
        display = self.until(lambda: (info if (info := self.status()).get('login_url') else None))
        self.assertEqual(display['login_url'], 'https://auth.openai.com/codex/device')
        self.assertEqual(display['device_code'], 'ABCD-EFGH')
        self.assertNotIn('NEVER_SHOW_THIS', repr(display))
        proc = oauth._jobs[self.home].proc
        self.start('hold')
        self.assertIs(oauth._jobs[self.home].proc, proc)
        self.assertEqual(oauth.logout_private_oauth(self.data)['reason_code'], 'cancel_login_first')
        oauth.cancel_private_oauth_login(self.data)
        self.until(lambda: self.status()['status'] == 'cancelled')
        self.assertFalse((self.home / 'auth.json').exists())
        self.assertEqual(self.personal.read_bytes(), b'PERSONAL MUST NOT MOVE')

    def test_failed_official_login_removes_partial_private_credentials(self):
        self.start('fail')
        self.until(lambda: self.status()['status'] == 'login_failed')
        self.assertFalse((self.home / 'auth.json').exists())
        self.verify.assert_not_called()

    def test_refuse_overlapping_home_and_hardlinked_auth(self):
        self.assertEqual(oauth.get_private_oauth_status(self.data, self.data)['status'], 'unsafe_home')
        self.start('ok')
        self.until(lambda: self.status()['ready'])
        auth = self.home / 'auth.json'
        auth.unlink()
        os.link(self.personal, auth)
        self.assertEqual(self.status()['status'], 'unsafe_home')
        self.assertEqual(oauth.logout_private_oauth(self.data)['status'], 'unsafe_home')
        self.assertEqual(self.personal.read_bytes(), b'PERSONAL MUST NOT MOVE')

    def test_expired_handshake_never_reports_ready_state(self):
        import json
        self.start('ok')
        self.until(lambda: self.status()['ready'])
        hs_path = self.home / oauth._HANDSHAKE
        receipt = json.loads(hs_path.read_text(encoding='utf-8'))
        receipt['verified_at'] = time.time() - (oauth._HANDSHAKE_TTL + 60)
        hs_path.write_text(json.dumps(receipt), encoding='utf-8')
        expired = self.status()
        self.assertFalse(expired['ready'])
        self.assertEqual(expired['status'], 'verification_required')
        self.assertEqual(expired['state'], 'verification_required')
        self.assertEqual(expired['private_oauth']['state'], 'verification_required')
        self.assertFalse(expired['private_oauth']['ready'])
        self.assertTrue(expired['private_oauth']['auth_exists'])

    def test_existing_auth_failed_refresh_then_interactive_login(self):
        self.start('ok')
        self.until(lambda: self.status()['ready'])
        (self.home / oauth._HANDSHAKE).unlink()
        (self.home / 'auth.json').write_bytes(b'expired')
        self.assertTrue(self.start('ok', device_auth=False)['private_oauth']['auth_exists'])
        self.until(lambda: self.status()['status'] == 'login_failed')
        self.assertTrue(self.status()['private_oauth']['auth_exists'])
        self.assertIsNone(self.verify.call_args.args[0].proc)
        self.start('ok', device_auth=False)
        self.until(lambda: self.status()['ready'])
        self.assertIsNotNone(self.verify.call_args.args[0].proc)
        self.assertEqual(self.personal.read_bytes(), b'PERSONAL MUST NOT MOVE')

    def test_device_auth_forces_login_with_stale_credentials(self):
        self.start('ok')
        self.until(lambda: self.status()['ready'])
        (self.home / oauth._HANDSHAKE).unlink()
        self.start('device')
        self.until(lambda: self.status()['ready'])
        self.assertIsNotNone(self.verify.call_args.args[0].proc)
        self.assertEqual(self.verify.call_count, 2)
        self.assertEqual(self.personal.read_bytes(), b'PERSONAL MUST NOT MOVE')

    def test_capture_strips_ansi_and_keeps_first_valid_url_and_device_code(self):
        job = oauth._Job(self.home, self.source, -1, True)
        oauth._capture(job, 'CODEX-HOME 12345678-ABCD-4567-EFFF-1234567890AB')
        self.assertIsNone(job.device_code)
        oauth._capture(job, 'https://auth.openai.com/device?secret=NO')
        self.assertIsNone(job.login_url)
        esc = chr(27)
        oauth._capture(job, f'{esc}[32mhttps://auth.openai.com/codex/device.:,;){esc}[0m')
        oauth._capture(job, f'{esc}[1mABCD-{esc}[32mEFGH{esc}[0m')
        oauth._capture(job, 'https://auth.openai.com/activate SECOND: AAAA-BBBB')
        self.assertEqual(job.login_url, 'https://auth.openai.com/codex/device')
        self.assertEqual(job.device_code, 'ABCD-EFGH')
