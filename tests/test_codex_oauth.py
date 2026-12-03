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
        verify = patch.object(oauth, '_verify', return_value=True)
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

    def start(self, mode):
        def cleanup():
            oauth.cancel_private_oauth_login(self.data)
            self.until(lambda: self.home not in oauth._jobs)
        self.addCleanup(cleanup)
        with patch.object(oauth.codex_run, '_codex_launcher', return_value=[sys.executable, '-u', '-c', FAKE, mode]), \
                patch.dict(os.environ, {'OPENAI_API_KEY': 'NEVER_INHERIT'}):
            return oauth.start_private_oauth_login(self.data, self.source, codex_bin=sys.executable, device_auth=True)

    def test_success_verifies_private_account_then_logout_leaves_personal_auth_untouched(self):
        self.assertEqual(self.status()['status'], 'not_logged_in')
        self.assertEqual(self.start('ok')['status'], 'login_pending')
        ready = self.until(lambda: info if (info := self.status())['ready'] else None)
        self.assertTrue(ready['handshake_verified'])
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
