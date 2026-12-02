"""审计修复回归（真实 HTTP 连接，仅回环）：请求夹带、分帧校验、并发上限、整体截止时间。"""

import re
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))
import server


class _Running:
    """在随机端口上起一个真实服务实例。"""

    def __init__(self, handler=server.Handler, server_cls=server.FnToolsHTTPServer):
        self.httpd = server_cls(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def _read_all(conn: socket.socket, timeout: float = 2.0) -> bytes:
    """读到连接关闭或空闲超时为止。"""
    conn.settimeout(timeout)
    chunks = []
    while True:
        try:
            data = conn.recv(65536)
        except socket.timeout:
            break
        if not data:
            break
        chunks.append(data)
    return b"".join(chunks)


def _status_lines(raw: bytes) -> list[bytes]:
    # 响应体后面紧跟下一个响应时没有换行分隔，按状态行模式查找
    return re.findall(rb"HTTP/1\.[01] \d{3} ", raw)


class SmugglingTests(unittest.TestCase):
    def setUp(self):
        self.srv = _Running()
        self.addCleanup(self.srv.close)

    def send(self, payload: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.srv.port), timeout=5) as conn:
            conn.sendall(payload)
            return _read_all(conn)

    def test_rejected_write_does_not_execute_smuggled_inner_request(self):
        inner = (b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        outer = (b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                 b"Origin: http://evil.test\r\nContent-Type: text/plain\r\n"
                 b"Content-Length: " + str(len(inner)).encode() + b"\r\n\r\n" + inner)
        with patch.object(server, "_admin_auth_required", return_value=False):
            raw = self.send(outer)
        statuses = _status_lines(raw)
        self.assertEqual(len(statuses), 1, raw)
        self.assertIn(b" 403 ", statuses[0])
        self.assertNotIn(b'"uptime"', raw)

    def test_unauthorized_token_mode_request_body_is_consumed(self):
        inner = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        outer = (b"POST /api/rollback-all HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                 b"Content-Length: " + str(len(inner)).encode() + b"\r\n\r\n" + inner)
        with patch.object(server, "_admin_auth_required", return_value=True), \
             patch.object(server, "_admin_token", return_value="t" * 43):
            raw = self.send(outer)
        statuses = _status_lines(raw)
        self.assertEqual(len(statuses), 1, raw)
        self.assertIn(b" 401 ", statuses[0])

    def test_webhook_token_mismatch_does_not_leave_body_on_connection(self):
        inner = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        outer = (b"POST /hook/emby/wrong HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                 b"Content-Length: " + str(len(inner)).encode() + b"\r\n\r\n" + inner)
        with patch.object(server._store.CONFIG, "get",
                          side_effect=lambda k, d=None: "expected-token" if k == "webhook_token" else d):
            raw = self.send(outer)
        statuses = _status_lines(raw)
        self.assertEqual(len(statuses), 1, raw)
        self.assertIn(b" 403 ", statuses[0])

    def test_keep_alive_still_serves_followup_requests(self):
        """正常的 keep-alive 流水线不受影响：请求体读完后，下一个独立请求照常处理。"""
        first = (b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                 b"Origin: http://evil.test\r\nContent-Length: 2\r\n\r\n{}")
        second = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        with patch.object(server, "_admin_auth_required", return_value=False):
            raw = self.send(first + second)
        statuses = _status_lines(raw)
        self.assertEqual(len(statuses), 2, raw)
        self.assertIn(b" 403 ", statuses[0])
        self.assertIn(b" 200 ", statuses[1])

    def test_transfer_encoding_is_rejected_and_connection_closed(self):
        payload = (b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                   b"Transfer-Encoding: chunked\r\n\r\n"
                   b"2f\r\nGET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n\r\n0\r\n\r\n")
        raw = self.send(payload)
        statuses = _status_lines(raw)
        self.assertEqual(len(statuses), 1, raw)
        self.assertIn(b" 411 ", statuses[0])

    def test_invalid_content_length_is_rejected_and_connection_closed(self):
        for value in (b"abc", b"-5", b"1, 2", b"+3"):
            payload = (b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                       b"Content-Length: " + value + b"\r\n\r\n"
                       b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            raw = self.send(payload)
            statuses = _status_lines(raw)
            self.assertEqual(len(statuses), 1, (value, raw))
            self.assertIn(b" 400 ", statuses[0], value)

    def test_conflicting_duplicate_content_length_is_rejected(self):
        payload = (b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                   b"Content-Length: 2\r\nContent-Length: 40\r\n\r\n{}")
        raw = self.send(payload)
        self.assertIn(b" 400 ", _status_lines(raw)[0])

    def test_oversized_body_is_rejected_before_reading(self):
        payload = (b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                   b"Content-Length: " + str(server.Handler.MAX_BODY_BYTES + 1).encode() +
                   b"\r\n\r\n{}")
        raw = self.send(payload)
        self.assertIn(b" 413 ", _status_lines(raw)[0])


class ConnectionLimitTests(unittest.TestCase):
    def test_connections_beyond_limit_are_closed_immediately(self):
        class Small(server.FnToolsHTTPServer):
            max_connections = 2

        srv = _Running(server_cls=Small)
        self.addCleanup(srv.close)
        held = []
        try:
            for _ in range(2):
                conn = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
                conn.sendall(b"GET /api/health HTTP/1.1\r\n")    # 请求头不结束，占住线程
                held.append(conn)
            time.sleep(0.3)
            with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as extra:
                extra.settimeout(3)
                self.assertEqual(extra.recv(1024), b"")
            held.pop().close()
            time.sleep(0.3)
            with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as ok:
                ok.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                self.assertIn(b" 200 ", _status_lines(_read_all(ok, 3))[0])
        finally:
            for conn in held:
                conn.close()


class RequestDeadlineTests(unittest.TestCase):
    def test_slow_trickle_client_is_cut_off_by_overall_deadline(self):
        class Slow(server.Handler):
            timeout = 5             # 单次读超时远大于整体截止时间
            REQUEST_DEADLINE = 1.0

        srv = _Running(handler=Slow)
        self.addCleanup(srv.close)
        with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as conn:
            start = time.monotonic()
            conn.sendall(b"GET /api/health HTTP/1.1\r\n")
            closed = False
            for _ in range(20):
                try:
                    conn.sendall(b"X-Slow: a\r\n")
                except OSError:
                    closed = True
                    break
                conn.settimeout(0.3)
                try:
                    if conn.recv(1024) == b"":
                        closed = True
                        break
                except socket.timeout:
                    pass
                except OSError:
                    closed = True
                    break
            self.assertTrue(closed, "慢速客户端未被整体截止时间断开")
            self.assertLess(time.monotonic() - start, 4.5)


class ShutdownDrainTests(unittest.TestCase):
    REQUEST = (b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               b"Connection: close\r\nContent-Length: 0\r\n\r\n")

    def hold_request(self, timeout):
        entered = threading.Event()
        release = threading.Event()

        class Hold(server.Handler):
            def _dispatch(self, *_args):
                entered.set()
                if release.wait(5):
                    self.json(200, {"ok": True, "daemon": threading.current_thread().daemon})

        srv = _Running(handler=Hold)
        srv.httpd.drain_timeout = timeout
        self.addCleanup(srv.close)
        self.addCleanup(release.set)
        conn = socket.create_connection(("127.0.0.1", srv.port), timeout=2)
        self.addCleanup(conn.close)
        conn.sendall(self.REQUEST)
        self.assertTrue(entered.wait(2))
        srv.httpd.stopping = True
        return srv, release, conn

    def test_shutdown_rejects_new_writes_and_waits_for_admitted_request(self):
        srv, release, conn = self.hold_request(3)
        with socket.create_connection(("127.0.0.1", srv.port), timeout=2) as after:
            # A request that never supplies a body still receives a complete 503.
            after.sendall(self.REQUEST.replace(b"Length: 0", b"Length: 10"))
            self.assertIn(b" 503 ", _status_lines(_read_all(after))[0])
        self.assertTrue(srv.thread.is_alive())
        release.set()
        response = _read_all(conn)
        self.assertIn(b" 200 ", _status_lines(response)[0])
        self.assertIn(b'"daemon": false', response)
        srv.thread.join(timeout=2)
        self.assertFalse(srv.thread.is_alive())

    def test_drain_deadline_closes_listener_and_allows_write_to_finish(self):
        srv, release, conn = self.hold_request(0.05)
        srv.thread.join(timeout=2)
        self.assertFalse(srv.thread.is_alive())
        srv.httpd.server_close()
        release.set()
        response = _read_all(conn)
        self.assertIn(b" 200 ", _status_lines(response)[0])
        self.assertIn(b'"daemon": false', response)


if __name__ == "__main__":
    unittest.main()
