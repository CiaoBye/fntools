"""HTTP-level admin authentication regression (loopback only)."""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))
import server


class AuthHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory(prefix="fntools-auth-test-")
        cls.token_patch = patch.object(server, "ADMIN_TOKEN_FILE",
                                       Path(cls.tempdir.name) / "admin_token")
        cls.token_patch.start()
        cls.auth_patch = patch.object(server._store.CONFIG, "get",
                                      side_effect=lambda key, default=None:
                                      "true" if key == "require_admin_token" else default)
        cls.auth_patch.start()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.token_patch.stop()
        cls.auth_patch.stop()
        cls.tempdir.cleanup()

    def request(self, path, *, method="GET", headers=None, body=None):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers or {}, method=method)
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, json.loads(response.read())

    def test_session_and_csrf_gate(self):
        status, _, _ = self.request("/api/config")
        self.assertEqual(status, 401)
        status, _, public = self.request("/api/auth/status")
        self.assertEqual(status, 200)
        self.assertFalse(public["authenticated"])

        token = server.ADMIN_TOKEN_FILE.read_text(encoding="ascii").strip()
        status, headers, data = self.request(
            "/api/auth/session", method="POST",
            headers={"Authorization": "Bearer " + token}, body={})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        cookie = headers.get("Set-Cookie").split(";", 1)[0]
        self.assertNotIn(token, cookie)

        status, _, _ = self.request("/api/config", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        status, _, _ = self.request("/api/config", method="POST",
                                    headers={"Cookie": cookie}, body={})
        self.assertEqual(status, 403)
        status, _, data = self.request("/api/config", method="POST",
                                       headers={"Cookie": cookie,
                                                "Origin": self.base}, body={})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

    def test_default_personal_mode_skips_token_and_keeps_origin_gate(self):
        with patch.object(server._store.CONFIG, "get", return_value=False), \
             patch.object(server, "_admin_token", side_effect=AssertionError("不应读取令牌")):
            status, _, data = self.request("/api/auth/status")
            self.assertEqual(status, 200)
            self.assertFalse(data["required"])
            self.assertTrue(data["authenticated"])
            self.assertEqual(self.request("/api/config")[0], 200)
            self.assertEqual(self.request("/api/config", method="POST", body={})[0], 200)
            self.assertEqual(self.request("/api/config", method="POST",
                                          headers={"Origin": "http://evil.test"}, body={})[0], 403)


if __name__ == "__main__":
    unittest.main()
