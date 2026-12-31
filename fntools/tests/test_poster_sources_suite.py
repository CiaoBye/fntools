#!/usr/bin/env python3
"""海报三源客户端（TMDB / Fanart / FnCloud）与海报搜索补丁综合测试。"""
from __future__ import annotations

import io
import json
import struct
import sys
import urllib.error
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _helpers as H  # noqa: E402

from clients.fanart import FanartClient, FanartError  # noqa: E402
from clients.fn_cloud import AUDITED_SHA256S, FnCloudClient, FnCloudError, _OFFICIAL_CLIENT_ID, _OFFICIAL_MATERIAL, check_binary_compatibility  # noqa: E402
from clients.tmdb import TmdbClient, TmdbError  # noqa: E402
from core import patch, store  # noqa: E402
from patches import poster_search_all_langs  # noqa: E402


class _Resp:
    def __init__(self, body: bytes, *, url: str = "", ctype: str = "image/jpeg"):
        self._body, self.url, self.headers = body, url, {"Content-Type": ctype}
    def read(self, n: int = -1) -> bytes: return self._body[:n] if n >= 0 else self._body
    def geturl(self) -> str: return self.url
    def __enter__(self): return self
    def __exit__(self, *a): pass


class PosterSourcesTests(unittest.TestCase):
    def test_tmdb_client_auth_validation_and_download(self):
        # 32 位十六进制走 api_key，其余走 Bearer
        req_key = TmdbClient("a" * 32)._auth_request("https://api.themoviedb.org/3/movie/1/images")
        self.assertIn("api_key=" + "a" * 32, req_key.full_url)
        req_tok = TmdbClient("eyJhbGciOiJIUzI1NiJ9")._auth_request("https://api.themoviedb.org/3/movie/1/images")
        self.assertTrue(req_tok.headers["Authorization"].startswith("Bearer "))

        # 非法路径/代理/类型均拒绝
        with self.assertRaises(TmdbError): TmdbClient("k", proxy_url="socks5://127.0.0.1:1080")
        with self.assertRaises(TmdbError): TmdbClient.image_url("/../etc/passwd.jpg")
        with self.assertRaises(TmdbError): TmdbClient("k").images("bad", "123")

        cli = TmdbClient("a" * 32)
        jpg = H.make_jpeg()
        with mock.patch.object(cli, "_open_image", return_value=_Resp(jpg, url="https://image.tmdb.org/t/p/w500/abc.jpg")):
            self.assertEqual(cli.download("/abc.jpg", size="w500"), jpg)
        # 跨主机响应或非位图魔数拒绝
        with mock.patch.object(cli, "_open_image", return_value=_Resp(b"<html>bad</html>", url="https://image.tmdb.org/t/p/w500/abc.jpg")):
            with self.assertRaises(TmdbError):
                cli.download("/abc.jpg")

    def test_fanart_client_id_selection_404_and_preview_fallback(self):
        cli = FanartClient("fanartkey")
        # 路径防穿越与 preview/fanart 切换
        self.assertEqual(FanartClient.image_url("/fanart/movies/1/a.jpg", preview=True), "https://assets.fanart.tv/preview/movies/1/a.jpg")
        with self.assertRaises(FanartError):
            FanartClient.image_url("/fanart/../secret.jpg")

        # 404 返回空字典而非报错
        err404 = urllib.error.HTTPError("https://webservice.fanart.tv/v3/movies/1", 404, "Not Found", {}, io.BytesIO(b""))
        with mock.patch.object(cli, "_open", side_effect=err404):
            self.assertEqual(cli.images("movie", "1"), {})

        # preview 404 自动回退原图
        jpg = H.make_jpeg()
        seen_urls: list[str] = []
        def _fake_open(url: str):
            seen_urls.append(url)
            if "/preview/" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
            return _Resp(jpg, url=url)
        with mock.patch.object(cli, "_open_image", side_effect=_fake_open):
            self.assertEqual(cli.download("/fanart/movies/1/a.jpg", preview=True), jpg)
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("/preview/", seen_urls[0])
        self.assertIn("/fanart/", seen_urls[1])

    def test_fn_cloud_elf_compat_cdn_allowlist_and_download(self):
        # 构造最小合法 x86_64 ELF + 官方签名模板和凭据
        elf = bytearray(128)
        elf[0:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", elf, 18, 62)
        fake_bin = bytes(elf) + b"%s_%s_%d_%d_%s_%s" + b"nonce=%d&timestamp=%d&sign=%s" + _OFFICIAL_CLIENT_ID.encode() + _OFFICIAL_MATERIAL.encode()
        ok, _, creds = check_binary_compatibility(fake_bin)
        self.assertTrue(ok)
        self.assertEqual(creds, (_OFFICIAL_CLIENT_ID, _OFFICIAL_MATERIAL))
        self.assertFalse(check_binary_compatibility(b"not-an-elf")[0])
        self.assertIn("0.10.0", AUDITED_SHA256S)
        self.assertEqual(len(AUDITED_SHA256S["0.10.0"]), 64)

        # CDN 重定向严格白名单
        good = "https://media-static.fnnas.com/t/p/original/abc123.jpg?x-oss-process=image/resize,w_500"
        self.assertEqual(FnCloudClient._cdn_location(good), good)
        for bad in ("http://media-static.fnnas.com/t/p/original/a.jpg", "https://evil.test/t/p/original/a.jpg",
                    "https://media-static.fnnas.com/t/p/original/a.jpg#frag"):
            with self.assertRaises(FnCloudError):
                FnCloudClient._cdn_location(bad)

        with H.isolated_env() as root:
            bp = root / "trim-media"; bp.write_bytes(fake_bin)
            cli = FnCloudClient(bp)
            self.assertTrue(cli.check_compatibility()["compatible"])
            jpg = H.make_jpeg()
            req_log = []
            def _open(req):
                req_log.append((req.full_url, dict(req.header_items())))
                if req.full_url.startswith("https://mediasvc.fnnas.com"):
                    raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": good}, io.BytesIO(b""))
                return _Resp(jpg, url=good)
            with mock.patch.object(cli, "_open", side_effect=_open):
                self.assertEqual(cli.download("/abc123.jpg"), jpg)
            # CDN 请求绝不携带源站 authx 签名
            self.assertIn("Authx", req_log[0][1])
            self.assertNotIn("Authx", req_log[1][1])

    def test_poster_search_all_langs_inject_and_revert(self):
        with H.isolated_env() as root:
            assets = root / "assets"; assets.mkdir()
            bundle = assets / "poster-xyz.js"
            orig = 'const f=()=>{const r=o.getFromCloud({category:a,guid:b,photo_type:c});return r}'
            bundle.write_text(orig, encoding="utf-8")
            store.CONFIG.set("assets_dir", str(assets))
            p = poster_search_all_langs.PosterSearchAllLanguages()
            # 无法识别的精简假包应明确拒绝修改，不破坏原文件
            res = patch.enable(p)
            self.assertFalse(res.ok)
            self.assertEqual(bundle.read_text(encoding="utf-8"), orig)

            # 飞牛影视 0.10.0 完整 6 锚点（非 gzip 纯文本）支持启用、校验、切源与无损还原
            v0100 = poster_search_all_langs.POSTER_VARIANTS[-1]
            orig_0100 = (
                f'uH=(n,d)=>({{className:"a",{v0100["preview"]}x}}),'
                f'fH=({{destroyModal:e,selectedHashPath:t,params:n,onConfirm:r}})=>{{let{{t:i}}=l(),'
                f'{v0100["state"]}n.guid?(e&&await vt(e),{v0100["source"]}),'
                f'{v0100["refresh"]},p=!!(s||u||!a),{v0100["confirm"]},h=!0;'
                f'return(0,q.jsxs)(H.Content,{{{v0100["content"]}(0,q.jsx)(dH,{{}})}})}}'
            )
            bundle.write_text(orig_0100, encoding="utf-8")
            st0 = p.check(patch.build_ctx(p, with_backup=False))
            self.assertTrue(st0.available and not st0.enabled, st0.message)
            r_en = patch.enable(p)
            self.assertTrue(r_en.ok, r_en.message)
            injected = bundle.read_text(encoding="utf-8")
            self.assertIn(poster_search_all_langs.IMAGE_MARKER, injected)
            self.assertIn(poster_search_all_langs.IMPORT_MARKER, injected)
            self.assertIn('src:n.fntools_preview||QE(d),loader:', injected)
            self.assertTrue(p.verify(patch.build_ctx(p, with_backup=False))[0])
            # 脱离备份也应能通过源码还原器精确复原，且 patch.disable 完整还原无残留
            restored, r_cnt = poster_search_all_langs.restore_poster_search_injections(injected)
            self.assertEqual(restored, orig_0100)
            self.assertGreater(r_cnt, 0)
            r_dis = patch.disable(p)
            self.assertTrue(r_dis.ok, r_dis.message)
            self.assertEqual(bundle.read_text(encoding="utf-8"), orig_0100)
            self.assertTrue(p.residue_free(patch.build_ctx(p, with_backup=False)))


if __name__ == "__main__":
    unittest.main()
