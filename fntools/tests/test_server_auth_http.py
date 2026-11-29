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

    def test_explicit_personal_mode_skips_token_and_keeps_origin_gate(self):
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

    def test_session_endpoint_rejects_cross_origin_and_supports_logout_revocation(self):
        token = server.ADMIN_TOKEN_FILE.read_text(encoding="ascii").strip()
        status, _, _ = self.request(
            "/api/auth/session", method="POST",
            headers={"Authorization": "Bearer " + token, "Origin": "http://evil.test"},
            body={},
        )
        self.assertEqual(status, 403)
        status, _, _ = self.request(
            "/api/auth/session", method="POST",
            headers={"Authorization": "Bearer " + token, "Sec-Fetch-Site": "cross-site"},
            body={},
        )
        self.assertEqual(status, 403)

        revoke_file = Path(self.tempdir.name) / "revoked_sessions.json"
        with patch.object(server, "SESSION_REVOKE_FILE", revoke_file):
            status, headers, _ = self.request(
                "/api/auth/session", method="POST",
                headers={"Authorization": "Bearer " + token, "Origin": self.base},
                body={},
            )
            self.assertEqual(status, 200)
            cookie = headers.get("Set-Cookie").split(";", 1)[0]
            self.assertEqual(self.request("/api/config", headers={"Cookie": cookie})[0], 200)
            logout_status, logout_headers, _ = self.request(
                "/api/auth/logout", method="POST",
                headers={"Cookie": cookie, "Origin": self.base},
                body={},
            )
            self.assertEqual(logout_status, 200)
            self.assertIn("Max-Age=0", logout_headers.get("Set-Cookie", ""))
            self.assertEqual(self.request("/api/config", headers={"Cookie": cookie})[0], 401)

    def test_double_slash_and_static_config_cannot_bypass_auth(self):
        for raw_req in (
            b"GET //api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET //api/env HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET //api/logs HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET //api/backups HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
        ):
            resp = self.raw(raw_req)
            self.assertIn(b" 401 ", resp.split(b"\r\n")[0], raw_req)

        static_cfg = self.raw(b"GET /config HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        self.assertIn(b" 404 ", static_cfg.split(b"\r\n")[0])


class DefaultFailClosedAndWebhookHttpTests(unittest.TestCase):
    """未显式关闭鉴权时（缺省/缺少键/空配置）全量管理路由强校验 401，Webhook 独立验签放行。"""

    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory(prefix="fntools-default-auth-")
        root = Path(cls.tempdir.name)
        cls.cfg_store = server._store.Store(
            root / "config.json",
            defaults=dict(server._store.CONFIG.defaults),
        )
        cls.state_store = server._store.Store(root / "state.json", defaults={"patches": {}})
        cls.cfg_patch = patch.object(server._store, "CONFIG", cls.cfg_store)
        cls.state_patch = patch.object(server._store, "STATE", cls.state_store)
        cls.token_patch = patch.object(server, "ADMIN_TOKEN_FILE", root / "admin_token")
        cls.revoke_patch = patch.object(server, "SESSION_REVOKE_FILE", root / "revoked_sessions.json")
        cls.drift_patch = patch.object(server.env, "DATA_ROOT_DRIFTED", False)
        for p in (cls.cfg_patch, cls.state_patch, cls.token_patch, cls.revoke_patch, cls.drift_patch):
            p.start()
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
        for p in (cls.drift_patch, cls.revoke_patch, cls.token_patch, cls.state_patch, cls.cfg_patch):
            p.stop()
        cls.tempdir.cleanup()

    def request(self, path, *, method="GET", headers=None, body=None):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers or {},
            method=method,
        )
        try:
            resp = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as exc:
            resp = exc
        with resp:
            return resp.status, resp.headers, json.loads(resp.read())

    def test_missing_require_admin_token_in_config_still_enforces_401_and_allows_webhook(self):
        # 复现 NAS 现网审计场景：config.json 缺少 require_admin_token 键且无 .auth_required
        self.cfg_store.update({
            "emby_url": "http://192.168.31.100:8096",
            "webhook_token": "hook-secret-24-chars-ok",
        })
        self.assertTrue(server._admin_auth_required())

        status, _, auth_info = self.request("/api/auth/status")
        self.assertEqual(status, 200)
        self.assertTrue(auth_info["required"])
        self.assertFalse(auth_info["authenticated"])

        # 所有管理读/写/补丁/恢复接口均强校验返回 401
        for method, path in (
            ("GET", "/api/config"),
            ("POST", "/api/config"),
            ("GET", "/api/env"),
            ("GET", "/api/version"),
            ("POST", "/api/restart"),
            ("GET", "/api/patches"),
            ("POST", "/api/patches/enable-recommended"),
            ("POST", "/api/patches/danmaku/enable"),
            ("POST", "/api/patches/danmaku/disable"),
            ("GET", "/api/patches/danmaku/config"),
            ("GET", "/api/patches/danmaku/logs"),
            ("POST", "/api/patch-custom/emby-poster-sync/poll"),
            ("GET", "/api/patch-custom/music-artist-enhancer/settings"),
            ("GET", "/api/backups"),
            ("POST", "/api/backups/prune-reverted"),
            ("GET", "/api/backups/any-id/preview"),
            ("POST", "/api/backups/any-id/rollback"),
            ("DELETE", "/api/backups/any-id"),
            ("POST", "/api/rollback-all"),
            ("GET", "/api/logs"),
            ("POST", "/api/test/emby"),
            ("POST", "/api/test/media"),
            ("POST", "/api/media/login"),
            ("POST", "/api/media/logout"),
            ("POST", "/api/auth/logout"),
            ("POST", "/api/health"),
        ):
            code, _, _ = self.request(path, method=method, body={} if method == "POST" else None)
            self.assertEqual(code, 401, f"{method} {path} expected 401, got {code}")

        # 公开健康检查仍可用且不泄漏敏感信息
        h_code, _, health = self.request("/api/health")
        self.assertEqual(h_code, 200)
        self.assertTrue(health["ok"])
        self.assertNotIn("emby_token", health)

        # Emby Webhook 不受管理员令牌拦截影响，仅校验 webhook_token
        bad_hook_code, _, _ = self.request("/hook/emby/wrong-hook", method="POST", body={"Event": "item.updated"})
        self.assertEqual(bad_hook_code, 403)
        extra_hook_code, _, _ = self.request(
            "/hook/emby/hook-secret-24-chars-ok/extra",
            method="POST",
            body={"Event": "item.updated"},
        )
        self.assertEqual(extra_hook_code, 404)
        with patch.object(server._patch, "get", return_value=None):
            ok_hook_code, _, hook_body = self.request(
                "/hook/emby/hook-secret-24-chars-ok",
                method="POST",
                body={"Event": "item.updated"},
            )
        # 路由与 webhook_token 已放行（因桩 patch.get=None 返回 404「海报同步补丁未加载」而非 401/403）
        self.assertEqual(ok_hook_code, 404)
        self.assertIn("未加载", hook_body["error"])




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