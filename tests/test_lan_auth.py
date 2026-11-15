"""
Tests for LAN sign-in: server-side PKCE (/local/auth/start), the Yoto
callback check, Host-derived redirect URIs, and /favicon.ico. Yoto is never
contacted: _callback_allowed is mocked or fed fake responses.

Run:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import sys
import threading
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


class PkceTests(unittest.TestCase):
    def test_challenge_is_s256_of_verifier(self):
        v, c = server._pkce_pair()
        self.assertRegex(v, r'^[A-Za-z0-9_-]{43}$')
        want = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(c, want)
        self.assertNotEqual(server._pkce_pair()[0], v)

    def test_redirect_uri_from_host(self):
        f = server._redirect_uri_for_host
        self.assertEqual(f('Minilith.local:8765'), 'http://minilith.local:8765/')
        self.assertEqual(f('192.168.86.34:8765'), 'http://192.168.86.34:8765/')
        self.assertEqual(f('localhost:8765'), 'http://localhost:8765/')
        self.assertEqual(f('[::1]:8765'), 'http://[::1]:8765/')
        for bad in ('', 'evil.com/x', 'a b', 'host:port', 'x"y', 'evil.com@x'):
            self.assertIsNone(f(bad), bad)

    def test_authorize_url(self):
        u = urllib.parse.urlsplit(server._authorize_url('CID12345', 'http://minilith.local:8765/', 'CH', 'ST'))
        self.assertEqual((u.scheme, u.netloc, u.path), ('https', 'login.yotoplay.com', '/authorize'))
        q = dict(urllib.parse.parse_qsl(u.query))
        self.assertEqual(q['redirect_uri'], 'http://minilith.local:8765/')
        self.assertEqual(q['code_challenge_method'], 'S256')
        self.assertEqual((q['client_id'], q['code_challenge'], q['state'], q['response_type']),
                         ('CID12345', 'CH', 'ST', 'code'))
        self.assertIn('offline_access', q['scope'])


class CallbackCheckTests(unittest.TestCase):
    def _http_error(self, code, body=b''):
        return urllib.error.HTTPError('u', code, 'x', {}, io.BytesIO(body))

    def _with(self, exc):
        opener = mock.Mock()
        opener.open.side_effect = exc
        return mock.patch.object(server.urllib.request, 'build_opener', return_value=opener)

    def test_mismatch_is_false(self):
        with self._with(self._http_error(403, b'<p>Callback URL mismatch.</p>')):
            self.assertIs(server._callback_allowed('https://login.example/authorize'), False)

    def test_redirect_is_true(self):
        with self._with(self._http_error(302)):
            self.assertIs(server._callback_allowed('https://login.example/authorize'), True)

    def test_unknown_is_none(self):
        with self._with(urllib.error.URLError('offline')):
            self.assertIsNone(server._callback_allowed('https://login.example/authorize'))
        with self._with(self._http_error(500, b'oops')):
            self.assertIsNone(server._callback_allowed('https://login.example/authorize'))


class EndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.http.server.ThreadingHTTPServer(('127.0.0.1', 0), server.YotoHandler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def req(self, method, path, body=None, host=None, origin=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        h = {'Host': host or f'Minilith.local:{self.port}', 'Content-Type': 'application/json'}
        if origin:
            h['Origin'] = origin
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def test_start_returns_authorize_url_for_lan_host(self):
        origin = f'http://minilith.local:{self.port}'
        with mock.patch.object(server, '_callback_allowed', return_value=True):
            st, data = self.req('POST', '/local/auth/start', {'client_id': 'u8zhTESTclient'}, origin=origin)
        self.assertEqual(st, 200, data)
        d = json.loads(data)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(d['authorize_url']).query))
        self.assertEqual(d['redirect_uri'], f'http://minilith.local:{self.port}/')
        self.assertEqual(q['redirect_uri'], d['redirect_uri'])
        self.assertEqual(q['state'], d['state'])
        want = base64.urlsafe_b64encode(hashlib.sha256(d['verifier'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(q['code_challenge'], want)

    def test_start_reports_callback_not_allowed(self):
        with mock.patch.object(server, '_callback_allowed', return_value=False):
            st, data = self.req('POST', '/local/auth/start', {'client_id': 'u8zhTESTclient'})
        self.assertEqual(st, 409)
        d = json.loads(data)
        self.assertEqual(d['error'], 'callback_not_allowed')
        self.assertIn('dashboard.yoto.dev', d['message'])
        self.assertEqual(d['localhost_url'], f'http://localhost:{self.port}/')

    def test_start_network_unknown_still_returns_url(self):
        with mock.patch.object(server, '_callback_allowed', return_value=None):
            st, data = self.req('POST', '/local/auth/start', {'client_id': 'u8zhTESTclient'})
        self.assertEqual(st, 200)
        self.assertIn('authorize_url', json.loads(data))

    def test_start_rejects_bad_input(self):
        with mock.patch.object(server, '_callback_allowed', return_value=True) as chk:
            self.assertEqual(self.req('POST', '/local/auth/start', {})[0], 400)
            self.assertEqual(self.req('POST', '/local/auth/start', {'client_id': 'x y'})[0], 400)
            self.assertEqual(self.req('POST', '/local/auth/start', {'client_id': 'u8zhTESTclient'},
                                      origin='http://evil.example')[0], 403)
            chk.assert_not_called()

    def test_favicon_204(self):
        self.assertEqual(self.req('GET', '/favicon.ico')[0], 204)


if __name__ == '__main__':
    unittest.main()
