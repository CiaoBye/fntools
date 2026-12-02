"""安全图标下载的连接边界回归；所有 DNS、socket、TLS 均为模拟，不联网。"""

import io
import socket
import ssl
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from clients import http_ipv4, secure_download as download


PNG = b"\x89PNG\r\n\x1a\nfixture"
PUBLIC_IP = "93.184.216.34"


def addresses(ip=PUBLIC_IP, port=443):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]


def response(body=PNG, status="200 OK", headers=None):
    headers = {"Content-Type": "image/png", "Content-Length": str(len(body)),
               **(headers or {})}
    raw = f"HTTP/1.1 {status}\r\n".encode("ascii")
    raw += b"".join(f"{key}: {value}\r\n".encode("ascii") for key, value in headers.items())
    return raw + b"\r\n" + body


class FakeSocket:
    def __init__(self, *responses, connect_error=None):
        self.responses = list(responses or [response()])
        self.connected = []
        self.sent = []
        self.closed = False
        self.connect_error = connect_error

    def settimeout(self, timeout):
        pass

    def setsockopt(self, *args):
        pass

    def connect(self, address):
        self.connected.append(address)
        if self.connect_error:
            raise self.connect_error

    def sendall(self, data):
        self.sent.append(data)

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self.responses.pop(0))

    def close(self):
        self.closed = True


class SecureDownloadTests(unittest.TestCase):
    def setUp(self):
        self.real_context_factory = ssl.create_default_context
        self.context = Mock()
        self.context.wrap_socket.side_effect = lambda sock, **kwargs: sock
        context_patch = patch.object(http_ipv4.ssl, "create_default_context", return_value=self.context)
        context_patch.start()
        self.addCleanup(context_patch.stop)
        bypass_patch = patch("urllib.request.proxy_bypass", return_value=False)
        bypass_patch.start()
        self.addCleanup(bypass_patch.stop)

    def test_dns_rebinding_cannot_change_actual_connection(self):
        sock = FakeSocket()
        with patch.object(download.socket, "getaddrinfo",
                          side_effect=[addresses(), addresses("127.0.0.1")]) as dns, \
                patch.object(http_ipv4.socket, "socket", return_value=sock):
            self.assertEqual(download.download_image("https://icons.example/icon.png"), PNG)
        self.assertEqual(dns.call_count, 1, "连接时不得再次解析目标域名")
        self.assertEqual(sock.connected, [(PUBLIC_IP, 443)])
        self.assertIn(b"Host: icons.example\r\n", b"".join(sock.sent))
        self.context.wrap_socket.assert_called_once_with(sock, server_hostname="icons.example")

    def test_dns_deadline_bounds_stalled_workers_and_slots_recover(self):
        release = threading.Event()
        workers = []

        def resolve(*args, **kwargs):
            workers.append(threading.current_thread())
            release.wait(2)
            return addresses()

        url = "https://icons.example/icon.png"
        sock = FakeSocket()
        with patch.object(download, "_DNS_SLOTS", threading.BoundedSemaphore(1)), \
                patch.object(download.socket, "getaddrinfo", side_effect=resolve) as dns, \
                patch.object(http_ipv4.socket, "socket", return_value=sock) as create:
            try:
                for error in ("解析域名", "等待域名解析"):
                    with self.assertRaisesRegex(download.DownloadError, f"下载超时：{error}"):
                        download.download_image(url, deadline=time.monotonic() + 0.05)
                dns.assert_called_once()
                create.assert_not_called()
            finally:
                release.set()
                for worker in workers:
                    worker.join(1)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(download.download_image(url), PNG)

    def test_redirect_dns_uses_same_deadline_and_never_connects_after_expiry(self):
        release = threading.Event()
        workers = []
        first = FakeSocket(response(b"", "302 Found", {"Location": "https://next.example/icon.png"}))

        def resolve(host, *args, **kwargs):
            if host == "next.example":
                workers.append(threading.current_thread())
                release.wait(2)
            return addresses()

        with patch.object(download.socket, "getaddrinfo", side_effect=resolve) as dns, \
                patch.object(http_ipv4.socket, "socket", return_value=first) as create:
            try:
                with self.assertRaisesRegex(download.DownloadError, "解析域名 next.example"):
                    download.download_image("https://icons.example/icon.png",
                                            deadline=time.monotonic() + 0.1)
                self.assertEqual([call.args[0] for call in dns.call_args_list],
                                 ["icons.example", "next.example"])
                create.assert_called_once()
            finally:
                release.set()
                for worker in workers:
                    worker.join(1)

    def test_mixed_public_and_private_answers_rejected_before_connection(self):
        with patch.object(download.socket, "getaddrinfo",
                          return_value=addresses() + addresses("192.168.1.1")), \
                patch.object(http_ipv4.socket, "socket") as create:
            with self.assertRaises(download.DownloadError):
                download.download_image("https://icons.example/icon.png")
            create.assert_not_called()

    def test_non_public_address_ranges_rejected(self):
        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1",
                   "0.0.0.0", "224.0.0.1", "::1", "fc00::1", "fe80::1", "ff02::1"):
            with self.subTest(ip=ip), patch.object(download.socket, "getaddrinfo",
                                                 return_value=addresses(ip)):
                with self.assertRaises(download.DownloadError):
                    download.download_image("https://icons.example/icon.png")

    def test_redirect_resolves_and_pins_each_hop(self):
        first = FakeSocket(response(b"", "302 Found", {"Location": "https://next.example/icon.png"}))
        second = FakeSocket()
        with patch.object(download.socket, "getaddrinfo",
                          side_effect=[addresses(), addresses("1.1.1.1")]) as dns, \
                patch.object(http_ipv4.socket, "socket", side_effect=[first, second]):
            self.assertEqual(download.download_image("https://icons.example/icon.png"), PNG)
        self.assertEqual([call.args[0] for call in dns.call_args_list], ["icons.example", "next.example"])
        self.assertEqual(first.connected, [(PUBLIC_IP, 443)])
        self.assertEqual(second.connected, [("1.1.1.1", 443)])
        self.assertEqual([call.kwargs["server_hostname"] for call in self.context.wrap_socket.call_args_list],
                         ["icons.example", "next.example"])

    def test_redirect_to_private_target_rejected(self):
        first = FakeSocket(response(b"", "302 Found", {"Location": "https://private.example/icon.png"}))
        with patch.object(download.socket, "getaddrinfo",
                          side_effect=[addresses(), addresses("127.0.0.1")]), \
                patch.object(http_ipv4.socket, "socket", return_value=first) as create:
            with self.assertRaises(download.DownloadError):
                download.download_image("https://icons.example/icon.png")
        self.assertEqual(create.call_count, 1)

    def test_same_host_redirect_still_gets_new_validation(self):
        first = FakeSocket(response(b"", "302 Found", {"Location": "/next.png"}))
        with patch.object(download.socket, "getaddrinfo",
                          side_effect=[addresses(), addresses("127.0.0.1")]), \
                patch.object(http_ipv4.socket, "socket", return_value=first):
            with self.assertRaises(download.DownloadError):
                download.download_image("https://icons.example/icon.png")

    def test_https_proxy_connects_literal_ip_and_tls_uses_original_domain(self):
        sock = FakeSocket(response(b""), response())
        with patch.object(download.socket, "getaddrinfo", return_value=addresses()) as dns, \
                patch.object(http_ipv4.socket, "create_connection", return_value=sock) as proxy_connect:
            self.assertEqual(download.download_image("https://icons.example/icon.png",
                                                    proxy_url="http://proxy.local:3128"), PNG)
        self.assertEqual(dns.call_count, 1)
        self.assertEqual(proxy_connect.call_args.args[0], ("proxy.local", 3128))
        self.assertIn(f"CONNECT {PUBLIC_IP}:443 HTTP/".encode("ascii"), sock.sent[0])
        self.assertNotIn(b"CONNECT icons.example", sock.sent[0])
        self.assertIn(b"Host: icons.example\r\n", b"".join(sock.sent[1:]))
        self.context.wrap_socket.assert_called_once_with(sock, server_hostname="icons.example")

    def test_https_proxy_redirect_pins_new_target_and_uses_new_tls_identity(self):
        first = FakeSocket(response(b""), response(b"", "302 Found", {
            "Location": "https://next.example/icon.png"}))
        second = FakeSocket(response(b""), response())
        with patch.object(download.socket, "getaddrinfo",
                          side_effect=[addresses(), addresses("1.1.1.1")]), \
                patch.object(http_ipv4.socket, "create_connection", side_effect=[first, second]):
            self.assertEqual(download.download_image("https://icons.example/icon.png",
                                                    proxy_url="http://proxy.local:3128"), PNG)
        self.assertIn(f"CONNECT {PUBLIC_IP}:443".encode("ascii"), first.sent[0])
        self.assertIn(b"CONNECT 1.1.1.1:443", second.sent[0])
        self.assertEqual([call.kwargs["server_hostname"] for call in self.context.wrap_socket.call_args_list],
                         ["icons.example", "next.example"])

    def test_http_proxy_forwards_literal_target_and_original_host(self):
        sock = FakeSocket()
        with patch.object(download.socket, "getaddrinfo", return_value=addresses(port=80)) as dns, \
                patch.object(http_ipv4.socket, "create_connection", return_value=sock):
            self.assertEqual(download.download_image("http://icons.example/icon.png?q=1", allow_http=True,
                                                    proxy_url="http://proxy.local:3128"), PNG)
        self.assertEqual(dns.call_count, 1)
        raw = b"".join(sock.sent)
        self.assertIn(f"GET http://{PUBLIC_IP}:80/icon.png?q=1 HTTP/".encode("ascii"), raw)
        self.assertIn(b"Host: icons.example\r\n", raw)
        self.context.wrap_socket.assert_not_called()

    def test_proxy_auth_stays_on_connect_not_origin_request(self):
        sock = FakeSocket(response(b""), response())
        with patch.object(download.socket, "getaddrinfo", return_value=addresses()), \
                patch.object(http_ipv4.socket, "create_connection", return_value=sock):
            download.download_image("https://icons.example/icon.png",
                                    proxy_url="http://demo:secret@proxy.local:3128")
        self.assertIn(b"Proxy-Authorization: Basic ", sock.sent[0])
        self.assertNotIn(b"Proxy-Authorization", b"".join(sock.sent[1:]))

    def test_unsupported_proxy_is_rejected_without_connection(self):
        for proxy in ("socks5://proxy.local:1080", "https://proxy.local:3128",
                      "http://proxy.local:0", "http://proxy.local:3128/path"):
            with self.subTest(proxy=proxy), \
                    patch.object(download.socket, "getaddrinfo", return_value=addresses()), \
                    patch.object(http_ipv4.socket, "socket") as create:
                with self.assertRaises(download.DownloadError):
                    download.download_image("https://icons.example/icon.png", proxy_url=proxy)
                create.assert_not_called()

    def test_tls_verification_failure_is_not_downgraded_or_retried_insecurely(self):
        self.context.wrap_socket.side_effect = ssl.SSLCertVerificationError("wrong domain")
        sock = FakeSocket()
        with patch.object(download.socket, "getaddrinfo", return_value=addresses()), \
                patch.object(http_ipv4.socket, "socket", return_value=sock):
            with self.assertRaises(download.DownloadError):
                download.download_image("https://icons.example/icon.png")
        self.assertTrue(sock.closed)
        self.assertEqual(self.context.wrap_socket.call_count, 1)

    def test_default_tls_context_requires_trusted_certificate_and_matching_host(self):
        with patch.object(http_ipv4.ssl, "create_default_context", wraps=self.real_context_factory):
            opener = http_ipv4.build_pinned_opener("icons.example", addresses())
        handler = next(h for h in opener.handlers if isinstance(h, http_ipv4._PinnedHTTPSHandler))
        self.assertEqual(handler._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(handler._context.check_hostname)

    def test_direct_connection_falls_back_only_within_validated_addresses(self):
        first = FakeSocket(connect_error=ConnectionRefusedError())
        second = FakeSocket()
        with patch.object(download.socket, "getaddrinfo",
                          return_value=addresses() + addresses("1.1.1.1")) as dns, \
                patch.object(http_ipv4.socket, "socket", side_effect=[first, second]):
            self.assertEqual(download.download_image("https://icons.example/icon.png"), PNG)
        self.assertEqual(dns.call_count, 1)
        self.assertTrue(first.closed)
        self.assertEqual(second.connected, [("1.1.1.1", 443)])

    def test_ipv6_only_public_target_keeps_original_tls_identity(self):
        ip = "2606:4700:4700::1111"
        sock = FakeSocket()
        with patch.object(download.socket, "getaddrinfo", return_value=addresses(ip)), \
                patch.object(http_ipv4.socket, "socket", return_value=sock) as create:
            self.assertEqual(download.download_image("https://icons.example/icon.png"), PNG)
        self.assertEqual(create.call_args.args[0], socket.AF_INET6)
        self.assertEqual(sock.connected, [(ip, 443, 0, 0)])

    def test_ipv4_preferred_without_ignoring_unsafe_ipv6(self):
        sock = FakeSocket()
        with patch.object(download.socket, "getaddrinfo",
                          return_value=addresses("2606:4700:4700::1111") + addresses()), \
                patch.object(http_ipv4.socket, "socket", return_value=sock):
            self.assertEqual(download.download_image("https://icons.example/icon.png"), PNG)
        self.assertEqual(sock.connected, [(PUBLIC_IP, 443)])

    def test_invalid_scheme_port_and_credentials_rejected_before_dns(self):
        for url in ("file:///etc/passwd", "http://icons.example/i.png", "https://icons.example:0/i.png",
                    "https://icons.example:22/i.png", "https://icons.example:bad/i.png",
                    "https://user:secret@icons.example/i.png"):
            with self.subTest(url=url), patch.object(download.socket, "getaddrinfo") as dns:
                with self.assertRaises(download.DownloadError):
                    download.download_image(url)
                dns.assert_not_called()

    def test_png_and_size_limits_are_preserved(self):
        cases = (response(b"not-png"), response(b""),
                 response(headers={"Content-Length": str(download.MAX_ICON_BYTES + 1)}),
                 response(headers={"Content-Type": "text/plain"}))
        for raw in cases:
            with self.subTest(raw=raw[:100]), \
                    patch.object(download.socket, "getaddrinfo", return_value=addresses()), \
                    patch.object(http_ipv4.socket, "socket", return_value=FakeSocket(raw)):
                with self.assertRaises(download.DownloadError):
                    download.download_image("https://icons.example/icon.png")

    def test_streaming_limit_with_no_content_length(self):
        raw = b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n\r\n" + PNG + b"x" * 1024
        with patch.object(download, "MAX_ICON_BYTES", 100), \
                patch.object(download.socket, "getaddrinfo", return_value=addresses()), \
                patch.object(http_ipv4.socket, "socket", return_value=FakeSocket(raw)):
            with self.assertRaises(download.DownloadError):
                download.download_image("https://icons.example/icon.png")

    def test_redirect_limit_is_preserved(self):
        sockets = [FakeSocket(response(b"", "302 Found", {"Location": "/next.png"}))
                   for _ in range(download.MAX_REDIRECTS + 1)]
        with patch.object(download.socket, "getaddrinfo", return_value=addresses()) as dns, \
                patch.object(http_ipv4.socket, "socket", side_effect=sockets):
            with self.assertRaisesRegex(download.DownloadError, "重定向次数"):
                download.download_image("https://icons.example/icon.png")
        self.assertEqual(dns.call_count, download.MAX_REDIRECTS + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
