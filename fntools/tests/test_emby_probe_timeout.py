#!/usr/bin/env python3
"""Emby 客户端探测超时契约。

背景：补丁的 `check()` 会在**服务启动路径**上同步执行（`core/patch.py` 的启动循环），
而其中包含一次 Emby 连通性探测。若 Emby 离线、地址填错或网络不通，
30 秒的连接超时会让服务在这段时间内完全不监听端口 ——
前端 iframe 打不开或长时间空白，用户会以为应用坏了。

因此探测必须用独立的短超时快速失败，而真正同步图片时仍用完整超时。
这些断言用于防止「有人把 test() 改回长超时」这类回归。
"""

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from clients.emby import EmbyClient


class EmbyProbeTimeoutTests(unittest.TestCase):
    def test_probe_timeout_is_short(self):
        """探测超时必须显著短于完整超时，否则启动会被拖慢。"""
        self.assertLessEqual(EmbyClient.PROBE_TIMEOUT, 5)
        self.assertGreater(EmbyClient.PROBE_TIMEOUT, 0)

    def test_probe_timeout_defaults_from_class_constant(self):
        client = EmbyClient("http://127.0.0.1:8096", "token")
        self.assertEqual(client.probe_timeout, EmbyClient.PROBE_TIMEOUT)
        self.assertEqual(client.timeout, 30)

    def test_probe_timeout_can_be_overridden(self):
        client = EmbyClient("http://127.0.0.1:8096", "token", probe_timeout=1)
        self.assertEqual(client.probe_timeout, 1)
        self.assertEqual(client.timeout, 30)

    def test_test_uses_probe_timeout(self):
        """test() 必须把 probe_timeout 传给 api()。"""
        client = EmbyClient("http://127.0.0.1:8096", "token")
        client.api = Mock(return_value=(True, {"ServerName": "MyEmby", "Version": "4.10"}, ""))
        ok, msg = client.test()
        self.assertTrue(ok)
        self.assertEqual(msg, "MyEmby 4.10")
        self.assertEqual(client.api.call_args.kwargs.get("timeout"), EmbyClient.PROBE_TIMEOUT)

    def test_other_calls_keep_full_timeout(self):
        """非探测调用不能被探测超时污染，否则大库同步会中途超时。"""
        client = EmbyClient("http://127.0.0.1:8096", "token")
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, timeout=None):
            captured["timeout"] = timeout
            return FakeResponse()

        with patch("urllib.request.urlopen", fake_urlopen):
            client.api("/Items")
        self.assertEqual(captured["timeout"], 30, "普通接口调用应使用完整超时")

        with patch("urllib.request.urlopen", fake_urlopen):
            client.api("/System/Info", timeout=client.probe_timeout)
        self.assertEqual(captured["timeout"], EmbyClient.PROBE_TIMEOUT)

    def test_unreachable_host_fails_fast(self):
        """端到端：不可达地址必须在数秒内返回失败，而不是等满 30 秒。"""
        # 保留端口常用做法：TEST-NET-1 地址不可路由，连接会失败或被拒绝。
        client = EmbyClient("http://192.0.2.1:8096", "token")
        start = time.time()
        ok, msg = client.test()
        elapsed = time.time() - start
        self.assertFalse(ok)
        self.assertTrue(msg)
        self.assertLess(
            elapsed, EmbyClient.PROBE_TIMEOUT + 3,
            f"探测耗时 {elapsed:.1f}s，说明仍在用长超时",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
