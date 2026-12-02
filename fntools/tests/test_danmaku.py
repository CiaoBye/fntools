#!/usr/bin/env python3
"""影视弹幕补丁测试：写入 / 回滚的文件事务、地址校验、状态检测、脚本逻辑（node）。"""

from __future__ import annotations

import atexit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[1] / "app" / "server"
sys.path.insert(0, str(SERVER_DIR))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-danmaku-test-"))
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")

from core import patch as _patch  # noqa: E402
from core import store as _store  # noqa: E402
from patches import danmaku  # noqa: E402
from patches.danmaku import (  # noqa: E402
    CONFIG_NAME, HTML_MARKER_END, HTML_MARKER_START, SCRIPT_NAME, DanmakuError, DanmakuPatch,
    config_json, make_inject_tag, misaka_base, misaka_status, script_source,
)

INDEX = "<!doctype html><html><head></head><body><div id=\"root\"></div></body></html>"
URL = "https://misaka.test/api/v1/tok123"


class BaseUrlTests(unittest.TestCase):
    def test_valid_and_trailing_slash(self):
        self.assertEqual(misaka_base({"danmaku_url": " http://h:7768/api/v1/tok/ "}),
                         "http://h:7768/api/v1/tok")

    def test_rejects_bad_values(self):
        for bad in ("", "ftp://h/x", "http://u:p@h/x", "http://h/x?a=1", "http://h/x#f", "not a url"):
            with self.assertRaises(DanmakuError, msg=bad):
                misaka_base({"danmaku_url": bad})

    def test_config_json_contains_only_base(self):
        self.assertEqual(json.loads(config_json({"danmaku_url": URL + "/"})), {"base": URL})


class StatusTests(unittest.TestCase):
    def _open(self, **kwargs):
        return patch.object(danmaku.urllib.request.OpenerDirector, "open", **kwargs)

    def _resp(self, payload: bytes):
        class R:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s, n=-1): return payload if n < 0 else payload[:n]
        return R()

    def test_not_configured(self):
        self.assertFalse(misaka_status({})["configured"])

    def test_reachable_https(self):
        body = json.dumps({"success": True, "serverName": "Misaka", "version": "2.8.9"}).encode()
        with self._open(return_value=self._resp(body)):
            res = misaka_status({"danmaku_url": URL})
        self.assertTrue(res["reachable"] and res["https"])

    def test_http_is_flagged(self):
        body = json.dumps({"success": True, "version": "1"}).encode()
        with self._open(return_value=self._resp(body)):
            res = misaka_status({"danmaku_url": "http://h:7768/api/v1/t"})
        self.assertTrue(res["reachable"])
        self.assertFalse(res["https"])
        self.assertIn("HTTPS 页面无法使用", res["message"])

    def test_rejected_and_garbage(self):
        with self._open(return_value=self._resp(b'{"success": false}')):
            self.assertFalse(misaka_status({"danmaku_url": URL})["reachable"])
        with self._open(return_value=self._resp(b"<html>")):
            self.assertIn("不是有效 JSON", misaka_status({"danmaku_url": URL})["message"])

    def test_network_error_does_not_leak_url(self):
        with self._open(side_effect=OSError("boom tok123")):
            res = misaka_status({"danmaku_url": URL})
        self.assertFalse(res["reachable"])
        self.assertNotIn("tok123", json.dumps(res, ensure_ascii=False))

    def test_oversize_json_is_rejected_even_if_the_allowed_prefix_is_valid(self):
        prefix = b'{"success":true}'
        valid_at_limit = prefix.ljust(danmaku.MAX_STATUS_BYTES)
        with self._open(return_value=self._resp(valid_at_limit)):
            self.assertTrue(misaka_status({"danmaku_url": URL})["reachable"])
        with self._open(return_value=self._resp(valid_at_limit + b" ")):
            res = misaka_status({"danmaku_url": URL})
        self.assertFalse(res["reachable"])
        self.assertIn("超过大小限制", res["message"])

    def test_same_origin_redirect_is_not_followed(self):
        requests = []

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/second")
                self.end_headers()

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/api/v1/tok123"
                res = misaka_status({"danmaku_url": url})
            finally:
                server.shutdown()
                worker.join()
        self.assertFalse(res["reachable"])
        self.assertEqual(res["message"], "御坂返回 HTTP 302")
        self.assertEqual(requests, ["/api/v1/tok123/api/v2/version"])


class InjectTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_TMP))
        (self.dir / "static").mkdir()
        self.html = self.dir / "index.html"
        self.html.write_text(INDEX, encoding="utf-8")
        self.js = self.dir / "static" / SCRIPT_NAME
        self.cfg = self.dir / "static" / CONFIG_NAME
        self.patch = DanmakuPatch()
        _store.set_patch_state(self.patch.meta.id, enabled=False, backup_id=None, rollback_pending=False)

    def ctx(self, **extra):
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        ctx.settings = {"media_web_html": str(self.html), "danmaku_url": URL, **extra}
        return ctx

    def test_tag_is_same_origin_with_content_hash(self):
        tag = make_inject_tag("abc")
        self.assertTrue(tag.startswith(HTML_MARKER_START) and tag.endswith(HTML_MARKER_END))
        self.assertIn('src="/v/static/fntools-danmaku.js?v=', tag)
        self.assertNotIn("http", tag)                     # 同源相对路径，不会触发混合内容
        self.assertNotEqual(make_inject_tag("abc"), make_inject_tag("abd"))

    def test_apply_writes_three_files_idempotently(self):
        res = self.patch.apply(self.ctx())
        self.assertTrue(res.ok, res.message)
        self.assertEqual(self.js.read_text(encoding="utf-8"), script_source())
        self.assertEqual(json.loads(self.cfg.read_text(encoding="utf-8")), {"base": URL})
        html = self.html.read_text(encoding="utf-8")
        self.assertEqual(html.count(HTML_MARKER_START), 1)
        self.assertTrue(html.endswith("</body></html>"))
        self.assertTrue(self.patch.verify(self.ctx())[0])

        before = html
        again = self.patch.apply(self.ctx())
        self.assertTrue(again.ok)
        self.assertEqual(again.actions, [])
        self.assertEqual(self.html.read_text(encoding="utf-8"), before)

    def test_changed_url_rewrites_config_only_effectively(self):
        self.patch.apply(self.ctx())
        res = self.patch.apply(self.ctx(danmaku_url="https://other.test/api/v1/zzz"))
        self.assertTrue(res.ok)
        self.assertEqual(json.loads(self.cfg.read_text(encoding="utf-8"))["base"],
                         "https://other.test/api/v1/zzz")
        self.assertEqual(self.html.read_text(encoding="utf-8").count(HTML_MARKER_START), 1)

    def test_revert_restores_original_and_deletes_files(self):
        self.patch.apply(self.ctx())
        rev = self.patch.revert(self.ctx())
        self.assertTrue(rev.ok)
        self.assertEqual(self.html.read_text(encoding="utf-8"), INDEX)
        self.assertFalse(self.js.exists() or self.cfg.exists())
        self.assertTrue(self.patch.residue_free(self.ctx()))

    def test_revert_preserves_untracked_content_not_matching_generated_files(self):
        self.patch.apply(self.ctx())
        self.js.write_text("untracked external script", encoding="utf-8")
        rev = self.patch.revert(self.ctx())
        self.assertTrue(rev.ok)
        self.assertEqual(self.html.read_text(encoding="utf-8"), INDEX)
        self.assertEqual(self.js.read_text(encoding="utf-8"), "untracked external script")
        self.assertFalse(self.cfg.exists())

    def test_apply_requires_configured_url(self):
        res = self.patch.apply(self.ctx(danmaku_url=""))
        self.assertFalse(res.ok)
        self.assertIn("尚未配置", res.message)
        self.assertEqual(self.html.read_text(encoding="utf-8"), INDEX)
        self.assertFalse(self.js.exists())

    def test_apply_refuses_page_without_body(self):
        self.html.write_text("<html></html>", encoding="utf-8")
        self.assertFalse(self.patch.apply(self.ctx()).ok)
        self.assertEqual(self.html.read_text(encoding="utf-8"), "<html></html>")
        self.assertFalse(self.js.exists())

    def test_dry_run_does_not_write(self):
        ctx = self.ctx()
        ctx.dry_run = True
        self.assertTrue(self.patch.apply(ctx).ok)
        self.assertEqual(self.html.read_text(encoding="utf-8"), INDEX)
        self.assertFalse(self.js.exists() or self.cfg.exists())

    def test_http_url_warns(self):
        res = self.patch.apply(self.ctx(danmaku_url="http://h:7768/api/v1/t"))
        self.assertTrue(res.ok)
        self.assertTrue(any("HTTPS" in w for w in res.warnings))

    def test_check_reports_each_stage(self):
        with patch.object(danmaku._store, "patch_state", return_value={"enabled": True}):
            self.assertFalse(self.patch.check(self.ctx()).healthy)                # 未挂载
            self.patch.apply(self.ctx())
            st = self.patch.check(self.ctx())
            self.assertTrue(st.healthy, st.message)
            st = self.patch.check(self.ctx(danmaku_url="https://other.test/api/v1/zzz"))
            self.assertFalse(st.healthy)
            self.assertIn("应用地址", st.message)                                   # 地址已改未应用
            st = self.patch.check(self.ctx(danmaku_url=""))
            self.assertIn("尚未配置", st.message)
            self.js.write_text("old", encoding="utf-8")
            self.assertIn("不是最新", self.patch.check(self.ctx()).message)

    def test_full_enable_disable_cycle_through_framework(self):
        """走真实的 enable / disable：新增文件删除、入口还原，且无漂移报错。"""
        original_get = _store.CONFIG.get
        settings = {"media_web_html": str(self.html), "danmaku_url": URL}
        with patch.object(_store.CONFIG, "all", return_value=settings), \
                patch.object(_store.CONFIG, "get", side_effect=lambda k, d=None: settings.get(k, original_get(k, d))):
            res = _patch.enable(self.patch)
            self.assertTrue(res.ok, res.message)
            self.assertTrue(self.js.exists() and self.cfg.exists())
            off = _patch.disable(self.patch)
            self.assertTrue(off.ok, off.message)
        self.assertEqual(self.html.read_text(encoding="utf-8"), INDEX)
        self.assertFalse(self.js.exists() or self.cfg.exists())
        self.assertTrue(self.patch.residue_free(self.ctx()))

    def test_disable_rolls_back_static_files_and_retains_only_html_drift(self):
        original_cfg = b"original config owned by another tool"
        self.cfg.write_bytes(original_cfg)
        settings = {"media_web_html": str(self.html), "danmaku_url": URL}
        with patch.object(_store.CONFIG, "all", return_value=settings):
            on = _patch.enable(self.patch)
            self.assertTrue(on.ok, on.message)
            written_cfg = self.cfg.read_bytes()
            self.cfg.write_bytes(b"external edit since enable")
            self.html.write_text(self.html.read_text().replace("root", "updated-root"))
            alias = self.dir / "alias"
            alias.symlink_to(self.dir, target_is_directory=True)
            settings["media_web_html"] = str(alias / self.html.name)

            off = _patch.disable(self.patch)
            self.assertFalse(off.ok)
            self.assertIn("保留其他补丁改动1", off.message)
            self.assertTrue(_store.patch_state(self.patch.meta.id)["rollback_pending"])
            self.assertEqual(self.cfg.read_bytes(), b"external edit since enable")
            self.assertFalse(self.js.exists())
            self.assertEqual(self.html.read_text(), INDEX.replace("root", "updated-root"))

            self.cfg.write_bytes(written_cfg)
            retry = _patch.disable(self.patch)
            self.assertTrue(retry.ok, retry.message)
            self.assertFalse(_store.patch_state(self.patch.meta.id)["rollback_pending"])
        self.assertEqual(self.cfg.read_bytes(), original_cfg)
        self.assertFalse(self.js.exists())
        self.assertEqual(self.html.read_text(), INDEX.replace("root", "updated-root"))

    def test_disable_preserves_edits_to_new_static_files(self):
        settings = {"media_web_html": str(self.html), "danmaku_url": URL}
        with patch.object(_store.CONFIG, "all", return_value=settings):
            on = _patch.enable(self.patch)
            self.assertTrue(on.ok, on.message)
            self.js.write_bytes(b"external script edit")
            self.cfg.write_bytes(b"external config edit")
            off = _patch.disable(self.patch)
        self.assertFalse(off.ok)
        self.assertEqual(self.js.read_bytes(), b"external script edit")
        self.assertEqual(self.cfg.read_bytes(), b"external config edit")
        self.assertEqual(self.html.read_text(), INDEX)
        self.assertTrue(_store.patch_state(self.patch.meta.id)["rollback_pending"])

    def test_repeated_disable_keeps_restored_config_through_path_alias(self):
        original_settings = {"media_web_html": str(self.html), "danmaku_url": URL}
        later_settings = {**original_settings, "danmaku_url": "https://other.test/api/v1/token"}
        original_config = config_json(later_settings)
        self.cfg.write_text(original_config)
        with patch.object(_store.CONFIG, "all", return_value=original_settings):
            on = _patch.enable(self.patch)
        self.assertTrue(on.ok, on.message)
        with patch.object(_store.CONFIG, "all", return_value=later_settings):
            off = _patch.disable(self.patch)
        self.assertTrue(off.ok, off.message)
        self.assertEqual(self.cfg.read_text(), original_config)

        alias = self.dir / "alias"
        alias.symlink_to(self.dir, target_is_directory=True)
        later_settings["media_web_html"] = str(alias / self.html.name)
        with patch.object(_store.CONFIG, "all", return_value=later_settings):
            retry = _patch.disable(self.patch)
        self.assertTrue(retry.ok, retry.message)
        self.assertEqual(self.cfg.read_text(), original_config)

    def test_handle_request_only_exposes_status(self):
        with patch.object(danmaku, "misaka_status", return_value={"reachable": True}):
            self.assertEqual(self.patch.handle_request("GET", "/status", {}), (200, {"reachable": True}))
        for method, path in (("POST", "/status"), ("GET", "/script.js"), ("GET", "/resolve"),
                             ("GET", "/comment")):
            self.assertIsNone(self.patch.handle_request(method, path, {}), (method, path))


class ServerWiringTests(unittest.TestCase):
    def test_url_is_a_secret_config_key(self):
        import server
        self.assertIn("danmaku_url", server.SECRET_KEYS)
        self.assertIn("danmaku_url", server.CONFIG_WHITELIST)

    def test_no_public_or_cors_route_for_danmaku(self):
        import server
        H = server.Handler
        self.assertFalse(H._is_cors_allowed("/api/patch-custom/danmaku/status"))
        self.assertFalse(hasattr(server, "GatewayHandler"))


@unittest.skipUnless(shutil.which("node"), "需要 node")
class OverlayScriptTests(unittest.TestCase):
    """用 node 加载 danmaku_overlay.js：MD5、请求签名、文件名、数据流、混合内容拦截。"""

    @classmethod
    def setUpClass(cls):
        script = Path(__file__).resolve().parent / "danmaku_overlay_check.cjs"
        proc = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=60)
        cls.out = json.loads(proc.stdout)
        assert "error" not in cls.out, cls.out

    def test_md5_matches_reference(self):
        self.assertTrue(all(self.out["md5"]), self.out["md5"])

    def test_request_signature_matches_media_client_formula(self):
        self.assertTrue(self.out["sign"])

    def test_file_names(self):
        self.assertEqual(self.out["names"], ["嫁金钗 S01E03", "嫁金钗", "哈利·波特 (2004)", "某电影", "剧 S12E105"])

    def test_token_is_read_from_cookie_with_storage_fallback(self):
        self.assertEqual(self.out["tokens"], ["abc/def", "ls-token", "", "ls-empty-cookie"])

    def test_no_credentials_means_no_item_request(self):
        self.assertEqual(self.out["anonItemCalls"], 0)

    def test_parse_sorts_and_drops_invalid(self):
        self.assertEqual(self.out["parse"], [[1.25, 5, "#0000ff", "先"], [5.5, 1, "#ffffff", "后"]])

    def test_end_to_end_flow(self):
        flow = self.out["flow"]
        self.assertEqual(flow["state"]["count"], 1)
        self.assertEqual(flow["itemHeaders"], ["Authorization", "X-Trim-Client", "X-Trim-Client-Version", "authx"])
        self.assertEqual(flow["itemAuth"], "tok123")
        self.assertEqual(flow["matchUrl"], "https://misaka.test/api/v1/TOKEN/api/v2/match")
        self.assertEqual(json.loads(flow["matchBody"]), {"fileName": "嫁金钗 S01E02"})
        self.assertEqual(flow["commentUrls"], ["https://misaka.test/api/v1/TOKEN/api/v2/comment/25000001010002"])

    def test_https_page_never_requests_http_misaka(self):
        self.assertEqual(self.out["mixed"], 0)

    def test_fractional_dpr_and_leave_cleanup(self):
        lc = self.out["lifecycle"]
        self.assertEqual(lc["transformsAfter2Frames"], 1)
        self.assertEqual(lc["canvasSize"], [1066, 600])
        self.assertEqual(lc["canvasClearedAfterLeave"], [0, 0])
        self.assertGreaterEqual(lc["canceledCount"], 1)
        self.assertFalse(lc["attachedAfterLeave"])
        self.assertEqual(lc["activeRafAfterLeave"], 0)
        self.assertEqual(lc["cookieThrowFallback"], "fallback-tok")
        self.assertFalse(lc["attachedOnNonPlayerRoute"])
        self.assertEqual(lc["samePhysicalDprSwapTransforms"], [1, 2])
        self.assertEqual(lc["samePhysicalDprSwapStyle"], ["400px", "225px"])


if __name__ == "__main__":
    unittest.main()
