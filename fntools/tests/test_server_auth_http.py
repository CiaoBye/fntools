"""HTTP-level admin authentication regression (loopback only)."""

import json
import socket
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

    def raw(self, request: bytes) -> bytes:
        with socket.create_connection(self.base[len("http://"):].split(":"), timeout=5) as conn:
            conn.sendall(request)
            return conn.recv(4096)

    def test_non_ascii_credentials_are_rejected_not_500(self):
        head = b"GET /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n"
        bearer = self.raw(head + b"Authorization: Bearer \xe9\xe9\r\n\r\n")
        self.assertIn(b" 401 ", bearer.split(b"\r\n")[0])
        cookie = self.raw(head + b"Cookie: fntools_session=1700000000.\xe9\r\n\r\n")
        self.assertIn(b" 401 ", cookie.split(b"\r\n")[0])
        session = self.raw(b"POST /api/auth/session HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                           b"Content-Length: 0\r\nConnection: close\r\n"
                           b"Authorization: Bearer \xe9\r\n\r\n")
        self.assertIn(b" 401 ", session.split(b"\r\n")[0])

    def test_safe_equal_handles_non_ascii(self):
        self.assertTrue(server._safe_equal("令牌", "令牌"))
        self.assertFalse(server._safe_equal("令牌", "token"))
        self.assertFalse(server._safe_equal("\udce9", "abc"))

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




class SlowClientTests(unittest.TestCase):
    def test_idle_connection_is_closed_instead_of_holding_a_thread(self):
        self.assertGreater(server.Handler.timeout, 0)

        class Fast(server.Handler):
            timeout = 0.5
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Fast)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.create_connection(("127.0.0.1", httpd.server_address[1]), timeout=5) as conn:
                conn.sendall(b"GET /api/health HTTP/1.1\r\nHost: x\r\n")   # 请求头始终不结束
                self.assertEqual(conn.recv(1024), b"")                          # 服务端超时后主动断开
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()