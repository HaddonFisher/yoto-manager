"""
Tests for 1Password-backed Dropbox credentials, PKCE sign-in, and
install.py --dropbox-login. `op` and Dropbox are mocked; no real secrets
are read. Several tests assert the fake secret values never appear in
printed output, exception text, or op's command-line arguments.

Run:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import audiobooks as ab  # noqa: E402
import install  # noqa: E402
import onepassword as op  # noqa: E402

KEY, SECRET, REFRESH, SA_TOKEN = 'KEY-abc123', 'SECRET-def456', 'REFRESH-ghi789', 'ops_SATOKEN'
PREFIX = 'op://Yoto/Dropbox Yoto Audiobooks'


class FakeOp:
    """Stands in for subprocess.run(['op', ...]) with a tiny in-memory vault."""

    def __init__(self, fields=None, readonly=False):
        self.items = {('Yoto', 'Dropbox Yoto Audiobooks'): {
            'id': 'x', 'title': 'Dropbox Yoto Audiobooks',
            'fields': [{'id': k, 'label': k, 'type': 'CONCEALED', 'value': v}
                       for k, v in (fields if fields is not None
                                    else {'app_key': KEY, 'app_secret': SECRET}).items()],
        }}
        self.readonly = readonly
        self.calls = []

    def __call__(self, args, input=None, env=None, **kw):
        self.calls.append({'args': args, 'input': input,
                           'has_token': bool((env or {}).get('OP_SERVICE_ACCOUNT_TOKEN'))})
        cmd = args[1:]
        ok = lambda out='': subprocess.CompletedProcess(args, 0, out, '')
        err = lambda msg: subprocess.CompletedProcess(args, 1, '', f'[ERROR] {msg}\n')
        if cmd[0] == 'read':
            vault, item, *_, field = cmd[-1][len('op://'):].split('/')
            it = self.items.get((vault, item))
            f = next((f for f in (it or {}).get('fields', []) if f['label'] == field), None)
            return ok(f['value']) if f else err(f'could not read secret {cmd[-1]}: not found')
        if cmd[:2] == ['item', 'get']:
            it = self.items.get((cmd[4], cmd[2]))
            return ok(json.dumps(it)) if it else err('item not found')
        if cmd[:2] == ['item', 'edit']:
            if self.readonly and self.calls[-1]['has_token']:
                return err("You don't have the permission to perform this action")
            self.items[(cmd[4], cmd[2])] = json.loads(input)
            return ok('{}')
        return err('unknown')

    def field(self, label):
        it = self.items[('Yoto', 'Dropbox Yoto Audiobooks')]
        return next((f for f in it['fields'] if f['label'] == label), None)


class OnePasswordBase(unittest.TestCase):
    def setUp(self):
        op.clear_cache()
        self.tmp = Path(tempfile.mkdtemp())
        self.token_file = self.tmp / 'op-token'
        self.token_file.write_text(SA_TOKEN + '\n')
        self.token_file.chmod(0o600)
        self.cfg = {'onepassword': {'service_account_token_file': str(self.token_file)},
                    'dropbox': {f'{f}_ref': f'{PREFIX}/{f}' for f in ab.DROPBOX_FIELDS}}
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop('OP_SERVICE_ACCOUNT_TOKEN', None)
        self.binary = mock.patch.object(op, 'op_binary', return_value='/opt/homebrew/bin/op')
        self.binary.start()

    def tearDown(self):
        self.binary.stop()
        self.env.stop()
        op.clear_cache()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


class OpReadTests(OnePasswordBase):
    def test_reads_with_service_account_and_caches(self):
        fake = FakeOp()
        with mock.patch.object(op.subprocess, 'run', fake):
            self.assertEqual(op.op_read(f'{PREFIX}/app_key', self.cfg), KEY)
            self.assertEqual(op.op_read(f'{PREFIX}/app_key', self.cfg), KEY)
        self.assertEqual(len(fake.calls), 1, 'second read must come from the in-memory cache')
        self.assertTrue(fake.calls[0]['has_token'])
        self.assertEqual(fake.calls[0]['args'][1:3], ['read', '--no-newline'])

    def test_env_var_wins_over_token_file(self):
        os.environ['OP_SERVICE_ACCOUNT_TOKEN'] = 'from-env'
        self.assertEqual(op.op_env(self.cfg)['OP_SERVICE_ACCOUNT_TOKEN'], 'from-env')

    def test_no_token_refuses_instead_of_prompting_touch_id(self):
        self.token_file.unlink()
        with mock.patch.object(op.subprocess, 'run') as run:
            with self.assertRaises(op.OnePasswordError) as cm:
                op.op_read(f'{PREFIX}/app_key', self.cfg)
        run.assert_not_called()
        self.assertIn('service-account token', str(cm.exception))
        # install.py may fall back to the desktop app
        self.assertNotIn('OP_SERVICE_ACCOUNT_TOKEN', op.op_env(self.cfg, allow_desktop=True))

    def test_world_readable_token_file_rejected(self):
        self.token_file.chmod(0o644)
        with self.assertRaises(op.OnePasswordError) as cm:
            op.op_env(self.cfg)
        self.assertIn('chmod 600', str(cm.exception))
        self.assertNotIn(SA_TOKEN, str(cm.exception))

    def test_errors_name_the_reference_not_values(self):
        fake = FakeOp(fields={'app_key': KEY})
        with mock.patch.object(op.subprocess, 'run', fake):
            with self.assertRaises(op.OnePasswordError) as cm:
                op.op_read(f'{PREFIX}/refresh_token', self.cfg)
        msg = str(cm.exception)
        self.assertIn(f'{PREFIX}/refresh_token', msg)
        for secret in (KEY, SECRET, SA_TOKEN):
            self.assertNotIn(secret, msg)

    def test_bad_reference(self):
        with self.assertRaises(op.OnePasswordError):
            op.op_read('Yoto/Dropbox/app_key', self.cfg)

    def test_check_ref_reports_length_only(self):
        with mock.patch.object(op.subprocess, 'run', FakeOp()):
            ok, detail = op.check_ref(f'{PREFIX}/app_secret', self.cfg)
        self.assertTrue(ok)
        self.assertEqual(detail, f'{len(SECRET)} chars')

    def test_timeout_is_reported(self):
        def hang(*a, **k):
            raise subprocess.TimeoutExpired('op', 30)
        with mock.patch.object(op.subprocess, 'run', hang):
            with self.assertRaises(op.OnePasswordError) as cm:
                op.op_read(f'{PREFIX}/app_key', self.cfg)
        self.assertIn('timed out', str(cm.exception))


class OpSetFieldTests(OnePasswordBase):
    def test_adds_concealed_field_via_stdin_not_argv(self):
        fake = FakeOp()
        with mock.patch.object(op.subprocess, 'run', fake):
            op.op_set_field(f'{PREFIX}/refresh_token', REFRESH, self.cfg)
            self.assertEqual(op.op_read(f'{PREFIX}/refresh_token', self.cfg), REFRESH)
        self.assertEqual(fake.field('refresh_token')['value'], REFRESH)
        self.assertEqual(fake.field('refresh_token')['type'], 'CONCEALED')
        self.assertEqual(fake.field('app_key')['value'], KEY, 'other fields untouched')
        for c in fake.calls:
            self.assertFalse(any(REFRESH in a for a in c['args']), 'secret must not be in argv')
        edit = next(c for c in fake.calls if c['args'][1:3] == ['item', 'edit'])
        self.assertIn(REFRESH, edit['input'])

    def test_overwrites_existing_field(self):
        fake = FakeOp(fields={'app_key': KEY, 'refresh_token': 'OLD'})
        with mock.patch.object(op.subprocess, 'run', fake):
            op.op_set_field(f'{PREFIX}/refresh_token', REFRESH, self.cfg)
        it = fake.items[('Yoto', 'Dropbox Yoto Audiobooks')]
        self.assertEqual([f['label'] for f in it['fields']].count('refresh_token'), 1)
        self.assertEqual(fake.field('refresh_token')['value'], REFRESH)


class CredentialResolutionTests(OnePasswordBase):
    def test_refs_resolve_from_1password(self):
        fake = FakeOp(fields={'app_key': KEY, 'app_secret': SECRET, 'refresh_token': REFRESH})
        with mock.patch.object(op.subprocess, 'run', fake):
            c = ab.client_from_config(self.cfg)
        self.assertEqual((c.app_key, c.app_secret, c.refresh_token), (KEY, SECRET, REFRESH))

    def test_plain_values_when_no_refs(self):
        cfg = {'dropbox': {'app_key': 'k', 'app_secret': 's', 'refresh_token': 'r'}}
        with mock.patch.object(op.subprocess, 'run') as run:
            c = ab.client_from_config(cfg)
        run.assert_not_called()
        self.assertEqual((c.app_key, c.refresh_token), ('k', 'r'))

    def test_mixed_ref_and_plain(self):
        cfg = dict(self.cfg, dropbox={'app_key_ref': f'{PREFIX}/app_key', 'refresh_token': 'plain-r'})
        with mock.patch.object(op.subprocess, 'run', FakeOp()):
            c = ab.client_from_config(cfg)
        self.assertEqual((c.app_key, c.app_secret, c.refresh_token), (KEY, '', 'plain-r'))

    def test_failing_ref_does_not_fall_back_to_plain(self):
        cfg = dict(self.cfg)
        cfg['dropbox'] = dict(self.cfg['dropbox'], refresh_token='stale-plain')
        with mock.patch.object(op.subprocess, 'run', FakeOp()):   # no refresh_token field
            with self.assertRaises(ab.DropboxNotConfigured) as cm:
                ab.client_from_config(cfg)
        self.assertIn('refresh_token', str(cm.exception))
        self.assertNotIn(KEY, str(cm.exception))

    def test_refresh_without_secret_omits_client_secret(self):
        sent = []

        def post(url, fields):
            sent.append(fields)
            return {'access_token': 'A', 'expires_in': 100}
        with mock.patch.object(ab, '_post_form', post):
            ab.DropboxClient('k', '', 'r').access_token()
            ab.DropboxClient('k', 's', 'r').access_token()
        self.assertNotIn('client_secret', sent[0])
        self.assertEqual(sent[1]['client_secret'], 's')

    def test_invalid_grant_clears_cache(self):
        op._cache['x'] = 'y'

        def post(url, fields):
            raise ab.DropboxError('Dropbox auth failed (400): {"error": "invalid_grant"}')
        with mock.patch.object(ab, '_post_form', post):
            with self.assertRaises(ab.DropboxError):
                ab.DropboxClient('k', '', 'r').access_token()
        self.assertEqual(op._cache, {})


class PkceTests(unittest.TestCase):
    def test_pair(self):
        v, c = ab.pkce_pair()
        self.assertTrue(43 <= len(v) <= 128)
        expected = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(c, expected)
        self.assertNotEqual(ab.pkce_pair()[0], v)

    def test_authorize_url_has_no_redirect(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(ab.dropbox_authorize_url('KEY', 'CH')).query)
        self.assertEqual(q['code_challenge'], ['CH'])
        self.assertEqual(q['code_challenge_method'], ['S256'])
        self.assertEqual(q['token_access_type'], ['offline'])
        self.assertNotIn('redirect_uri', q)

    def test_exchange_sends_verifier_not_secret(self):
        sent = []
        with mock.patch.object(ab, '_post_form', lambda url, f: sent.append(f) or {}):
            ab.dropbox_exchange_code('KEY', ' CODE ', code_verifier='VER')
        self.assertEqual(sent[0], {'grant_type': 'authorization_code', 'code': 'CODE',
                                   'client_id': 'KEY', 'code_verifier': 'VER'})


class InstallerDropboxLoginTests(OnePasswordBase):
    def _run_login(self, fake, answers, cfg=None):
        it = iter(answers)
        out = io.StringIO()
        exchanged = []

        def exchange(key, code, code_verifier='', app_secret=''):
            exchanged.append((key, code, code_verifier))
            return {'refresh_token': REFRESH, 'access_token': 'short'}

        with mock.patch('builtins.input', lambda p='': next(it)), \
                mock.patch.object(op.subprocess, 'run', fake), \
                mock.patch.object(install, '_pbcopy') as pbcopy, \
                mock.patch.object(ab, 'dropbox_exchange_code', exchange), \
                contextlib.redirect_stdout(out):
            result = install.dropbox_login(cfg if cfg is not None else
                                           {'onepassword': self.cfg['onepassword']})
        return result, out.getvalue(), exchanged, pbcopy

    def assertNoSecrets(self, text):
        for secret in (SECRET, REFRESH, SA_TOKEN):
            self.assertNotIn(secret, text)
        # The app key is Dropbox's public client_id; it may appear only as
        # that parameter of the authorize URL he has to open.
        outside_url = [line for line in text.splitlines()
                       if 'dropbox.com/oauth2/authorize?client_id=' not in line]
        self.assertNotIn(KEY, '\n'.join(outside_url))

    def test_login_saves_refresh_token_in_1password(self):
        fake = FakeOp()
        cfg, out, exchanged, _ = self._run_login(fake, ['y', '', 'THE-CODE', ''])
        self.assertEqual(fake.field('refresh_token')['value'], REFRESH)
        self.assertEqual(exchanged[0][:2], (KEY, 'THE-CODE'))
        self.assertTrue(exchanged[0][2], 'PKCE verifier must be sent')
        dbx = cfg['dropbox']
        self.assertEqual(dbx['refresh_token_ref'], f'{PREFIX}/refresh_token')
        self.assertEqual(dbx['app_secret_ref'], f'{PREFIX}/app_secret')
        self.assertEqual((dbx['app_key'], dbx['app_secret'], dbx['refresh_token']), ('', '', ''))
        self.assertEqual(cfg['audiobooks']['root'], '/audiobooks')
        self.assertIn('code_challenge=', out)
        self.assertIn('via the service account', out)
        self.assertNoSecrets(out)
        edit = next(c for c in fake.calls if c['args'][1:3] == ['item', 'edit'])
        self.assertTrue(edit['has_token'])

    def test_read_only_service_account_falls_back_to_desktop_app(self):
        fake = FakeOp(readonly=True)
        cfg, out, _, _ = self._run_login(fake, ['y', '', 'CODE', ''])
        self.assertEqual(fake.field('refresh_token')['value'], REFRESH)
        self.assertIn("Couldn't save via the service account", out)
        self.assertIn('1Password app', out)
        edits = [c for c in fake.calls if c['args'][1:3] == ['item', 'edit']]
        self.assertEqual([e['has_token'] for e in edits], [True, False])
        self.assertNoSecrets(out)

    def test_both_writes_fail_uses_clipboard_not_stdout(self):
        fake = FakeOp()
        fail = lambda *a, **k: (_ for _ in ()).throw(op.OnePasswordError('denied'))
        with mock.patch.object(op, 'op_set_field', fail), \
                mock.patch.object(install.shutil, 'which', return_value='/usr/bin/pbcopy'):
            cfg, out, _, pbcopy = self._run_login(fake, ['y', '', 'CODE', '', ''])
        self.assertEqual(pbcopy.call_args_list[0].args[0], REFRESH)
        self.assertEqual(pbcopy.call_args_list[-1].args[0], '', 'clipboard cleared after')
        self.assertIn('clipboard', out)
        self.assertNoSecrets(out)

    def test_missing_item_stops_before_sign_in(self):
        fake = FakeOp(fields={})
        cfg, out, exchanged, _ = self._run_login(fake, ['y', ''])
        self.assertEqual(exchanged, [])
        self.assertIn("Create that item with an 'app_key' field", out)

    def test_summary_masks_app_key_and_refs_are_shown(self):
        rows = dict(install._flat_view({'dropbox': {'app_key': KEY,
                                                    'app_key_ref': f'{PREFIX}/app_key'}}))
        self.assertNotIn(KEY, rows['dropbox.app_key'])
        self.assertEqual(rows['dropbox.app_key_ref'], f'{PREFIX}/app_key')

    def test_validation_uses_service_account_and_reports_lengths(self):
        fake = FakeOp(fields={'app_key': KEY, 'app_secret': SECRET, 'refresh_token': REFRESH})
        with mock.patch.object(op.subprocess, 'run', fake):
            results = install.validate_onepassword(self.cfg)
        self.assertEqual([r.status for r in results], ['PASS'] * 3)
        self.assertTrue(all(c['has_token'] for c in fake.calls))
        self.assertNoSecrets(' '.join(r.detail for r in results))

    def test_validation_fails_clearly_without_service_account(self):
        self.token_file.unlink()
        results = install.validate_onepassword(self.cfg)
        self.assertEqual(results[0].status, 'FAIL')
        self.assertIn('Touch ID', results[0].detail)


if __name__ == '__main__':
    unittest.main()
