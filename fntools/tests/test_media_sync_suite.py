#!/usr/bin/env python3
"""媒体客户端契约、Emby 海报同步、媒体库封面同步与无头像演员过滤综合测试。"""
from __future__ import annotations

import gzip
import json
import sys
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _helpers as H  # noqa: E402

from clients.emby import EmbyClient, EmbyFetchError, EmbyItem, is_safe_emby_path_segment, parse_webhook, shrink_to_limit  # noqa: E402
from clients.media import ApiResponse, MediaApiError, MediaClient, discover_local_token, normalize_base  # noqa: E402
from core import patch, store  # noqa: E402
from patches import emby_poster_sync, hide_no_avatar_actors, library_cover_sync  # noqa: E402
from patches._media_sync import matcher, writer  # noqa: E402


class MediaClientContractTests(unittest.TestCase):
    def test_media_normalize_credentials_and_singular_vs_plural_contract(self):
        self.assertEqual(normalize_base("192.168.1.5:5666/v/api/v1/"), "http://192.168.1.5:5666")
        self.assertEqual(MediaClient(token="").credential_kind(), "none")
        self.assertEqual(MediaClient(token="abcdef1234567890").credential_kind(), "token")
        self.assertEqual(MediaClient(token="a=1; b=2").credential_kind(), "cookie")
        self.assertEqual(MediaClient(token="Cookie: sid=xyz")._auth_headers(), {"Cookie": "sid=xyz"})
        # 非回环地址禁止触发本地 SQLite token 探测
        self.assertIsNone(discover_local_token("http://192.168.1.9:5666"))

        captured: list[tuple[str, dict, bytes]] = []
        class _MediaH(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                captured.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(b'{"code":0,"data":{"url":"/tmp/hash.jpg"}}')

        with H.local_http_server(_MediaH) as (_, base), H.isolated_env() as root:
            cli = MediaClient(base, "tok123")
            img = root / "p.png"; img.write_bytes(H.make_png())
            # 飞牛契约：upload 用单数 image_type，getFromCloud 用复数 photo_type
            r1 = cli.upload_image(img, image_type="Primary")
            self.assertTrue(r1.ok)
            self.assertIn(b'name="image_type"\r\n\r\nposter\r\n', captured[-1][2])
            self.assertEqual(captured[-1][1]["x-trim-client"], "web")
            self.assertEqual(captured[-1][1]["x-trim-client-version"], "17914")
            self.assertIn("sign=", captured[-1][1]["authx"])

            r2 = cli.image_from_cloud(guid="g1", category="movie", photo_type="Primary")
            self.assertTrue(r2.ok)
            self.assertEqual(json.loads(captured[-1][2])["photo_type"], "posters")

    def test_mdb_libraries_rejects_malformed_payload(self):
        cli = MediaClient("http://127.0.0.1:5666", "t")
        with mock.patch.object(cli, "mdb_list", return_value=ApiResponse(True, 200, {"data": {"bad": 1}})):
            with self.assertRaises(MediaApiError):
                cli.mdb_libraries()
        with mock.patch.object(cli, "mdb_list", return_value=ApiResponse(True, 200, {"data": [{"guid": "", "title": "A"}]})):
            with self.assertRaises(MediaApiError):
                cli.mdb_libraries()

    def test_emby_client_safety_pagination_and_shrink(self):
        self.assertTrue(is_safe_emby_path_segment("abc_123-xyz"))
        self.assertFalse(is_safe_emby_path_segment("../etc"))
        ev = parse_webhook({"Event": "item.updated", "Item": {"Id": "42", "Type": "Movie", "Name": "Dune"}})
        self.assertEqual((ev.event, ev.item_id), ("ItemUpdated", "42"))
        self.assertEqual(EmbyClient.PROBE_TIMEOUT, 3)

        # strict=True 分页重复条目与总数变化必须 fail-closed
        cli = EmbyClient("http://127.0.0.1:8096", "key")
        pages = [
            (True, {"Items": [{"Id": "1", "Name": "A"}], "TotalRecordCount": 2}, ""),
            (True, {"Items": [{"Id": "1", "Name": "A"}], "TotalRecordCount": 2}, ""),
        ]
        with mock.patch.object(cli, "api", side_effect=pages):
            with self.assertRaises(EmbyFetchError):
                cli.items(strict=True)

        # shrink_to_limit 对 Logo 使用 webp 保留透明通道，对 Primary 用 jpg
        calls = []
        def _dl(item_id, image_type, **kw):
            calls.append(kw["fmt"])
            return H.make_jpeg(), "image/jpeg"
        import types
        fake_emby = types.SimpleNamespace(download_image=_dl)
        out, _ = shrink_to_limit(fake_emby, "1", "Logo", b"x" * 100, "image/png", tag="t", max_width=2000, limit=50)
        self.assertEqual(calls[0], "webp")
        self.assertTrue(len(out) <= 50)


class MediaSyncAndPatchesTests(unittest.TestCase):
    def test_matcher_strategies_and_ambiguous_rejection(self):
        fn_items = [
            {"guid": "g1", "title": "沙丘", "original_title": "Dune", "release_date": "2021-10-22",
             "type": "Movie", "trim_id": "tm438631", "path": "/vol1/media/Movies/Dune (2021)/Dune.mkv"},
            {"guid": "g2", "title": "同名", "release_date": "2020-01-01", "type": "Movie", "path": "/vol1/a/x.mkv"},
            {"guid": "g3", "title": "同名", "release_date": "2020-01-01", "type": "Movie", "path": "/vol1/b/y.mkv"},
        ]
        idx = matcher.build_matching_index(fn_items)
        # 1) Provider ID 精确命中
        e1 = EmbyItem(id="1", name="Other", item_type="Movie", provider_ids={"Tmdb": "438631"})
        hit, how = matcher.match_media_item(e1, None, entries=matcher.matching_candidates(e1, fn_items, idx))
        self.assertEqual(hit["guid"], "g1")
        # 2) 不同挂载前缀下的路径尾缀命中
        e2 = EmbyItem(id="2", name="X", item_type="Movie", path="/mnt/nas/Movies/Dune (2021)/Dune.mkv")
        hit2, _ = matcher.match_media_item(e2, None, entries=matcher.matching_candidates(e2, fn_items, idx))
        self.assertEqual(hit2["guid"], "g1")
        # 3) 多条同名无路径/ID 区分 → 拒绝错配
        e3 = EmbyItem(id="3", name="同名", item_type="Movie")
        hit3, _ = matcher.match_media_item(e3, None, entries=matcher.matching_candidates(e3, fn_items, idx))
        self.assertIsNone(hit3)

    def test_writer_preserves_metadata_and_sets_plural_locked_fields(self):
        orig = {
            "item_guid": "g1", "title": "Dune", "overview": "Desert planet", "rating": 8.5,
            "path": "/dangerous/path", "files": [{"a": 1}], "streams": [],
            "posters": "/old.jpg", "posters_locked": False,
        }
        payload = writer.build_save_payload("g1", "Primary", "/new.jpg", orig)
        self.assertEqual(payload["title"], "Dune")
        self.assertEqual(payload["overview"], "Desert planet")
        self.assertEqual(payload["posters"], "/new.jpg")
        self.assertTrue(payload["posters_locked"])
        for forbidden in ("path", "files", "streams"):
            self.assertNotIn(forbidden, payload)

    def test_emby_poster_sync_baseline_webhook_and_library_cover_plan(self):
        with H.isolated_env():
            p = emby_poster_sync.EmbyPosterSync()
            # 未配置凭据时 check 返回不可用或未就绪，不抛异常
            st = p.check(patch.build_ctx(p, with_backup=False))
            self.assertIsInstance(st, patch.PatchStatus)
            # handle_webhook 非法 payload 返回 ok=False 而非抛 500
            res = p.handle_webhook({"bad": 1})
            self.assertFalse(res.get("ok"))

            # LibraryCoverSync 预演匹配计划
            lc = library_cover_sync.LibraryCoverSync()
            fake_emby = mock.MagicMock()
            fake_emby.library_covers.return_value = [{"name": "电影", "id": "e1", "tag": "t1"}]
            fake_media = mock.MagicMock()
            fake_media.mdb_libraries.return_value = [{"guid": "m1", "title": "电影", "dirs": []}]
            plan = lc.build_plan({}, fake_media, fake_emby)
            self.assertEqual(len(plan["items"]), 1)
            self.assertEqual(plan["items"][0]["action"], "upload")

            # M8: EmbyPosterSync 停用超时置 stopping=True，reconcile_worker 不再拉起线程
            eps = emby_poster_sync.EmbyPosterSync()
            store.set_patch_state(eps.meta.id, enabled=True)
            with mock.patch.object(eps, "_stop_worker", return_value=False), \
                 mock.patch.object(eps, "_start_worker") as m_start, \
                 mock.patch.object(emby_poster_sync.workers, "is_host", return_value=True):
                res_rev = eps.revert(patch.build_ctx(eps, with_backup=False))
                self.assertFalse(res_rev.ok)
                self.assertTrue(store.patch_state(eps.meta.id).get("stopping"))
                eps.reconcile_worker(patch.build_ctx(eps, with_backup=False))
                m_start.assert_not_called()

    def test_hide_no_avatar_actors_gzip_roundtrip_and_revert(self):
        with H.isolated_env() as root:
            assets = root / "assets"; assets.mkdir()
            bundle = assets / "index-abc.js"
            orig_js = f'var x=1;{hide_no_avatar_actors.BH_ANCHOR}s=1;return n}}'
            bundle.write_bytes(gzip.compress(orig_js.encode("utf-8"), mtime=0))
            store.CONFIG.set("assets_dir", str(assets))

            p = hide_no_avatar_actors.HideNoAvatarActors()
            r1 = patch.enable(p)
            self.assertTrue(r1.ok, r1.message)
            st = patch.status_of(p)
            self.assertTrue(st.enabled)
            # 停用后完美还原回原始 gzip 内容
            r2 = patch.disable(p)
            self.assertTrue(r2.ok, r2.message)
            self.assertEqual(gzip.decompress(bundle.read_bytes()).decode("utf-8"), orig_js)

            # 飞牛影视 0.10.0：纯文本（非 gzip）bundle + FU_ANCHOR / React K 往返与还原
            bundle.unlink()
            plain_bundle = assets / "main-0100.js"
            orig_0100 = f'var N={{Director:"Director"}};{hide_no_avatar_actors.FU_ANCHOR}a=u();return n}}'
            plain_bundle.write_text(orig_0100, encoding="utf-8")
            r3 = patch.enable(p)
            self.assertTrue(r3.ok, r3.message)
            injected = plain_bundle.read_text(encoding="utf-8")
            self.assertIn("(0,K.useMemo)", injected)
            self.assertIn("p?.job===N?.Director", injected)
            self.assertTrue(p.verify(patch.build_ctx(p, with_backup=False))[0])
            r4 = patch.disable(p)
            self.assertTrue(r4.ok, r4.message)
            self.assertEqual(plain_bundle.read_text(encoding="utf-8"), orig_0100)
            self.assertTrue(p.residue_free(patch.build_ctx(p, with_backup=False)))


if __name__ == "__main__":
    unittest.main()
