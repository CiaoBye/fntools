"""Request-size, log-argument and media-login target hardening."""

import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

import server


class HardeningTests(unittest.TestCase):
    def test_private_base_only(self):
        for ok in ("http://192.168.1.2:5666", "127.0.0.1:5666", "http://localhost:5666"):
            self.assertTrue(server._is_private_base(ok), ok)
        for bad in ("http://evil.example", "https://8.8.8.8", "http://[2606:4700::1111]"):
            self.assertFalse(server._is_private_base(bad), bad)

    def test_int_arg_never_raises(self):
        self.assertEqual(server._int_arg("abc", 100), 100)
        self.assertEqual(server._int_arg("99999", 100), 5000)
        self.assertEqual(server._int_arg("-3", 100), 1)

    def test_oversized_body_rejected(self):
        h = server.Handler.__new__(server.Handler)
        h.headers = {"Content-Length": str(server.Handler.MAX_BODY_BYTES + 1)}
        h.rfile = io.BytesIO(b"{}")
        with self.assertRaises(server._BodyTooLarge):
            h.read_json()


if __name__ == "__main__":
    unittest.main()
