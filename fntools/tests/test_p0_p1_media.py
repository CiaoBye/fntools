"""P0+P1 审计修复回归测试：客户端安全/并发、影视补丁、弹幕、音乐补丁与本地歌词待导入。"""
from __future__ import annotations

import atexit
import io
import json
import os
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

SERVER_DIR = Path(__file__).resolve().parents[1] / "app" / "server"
sys.path.insert(0, str(SERVER_DIR))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-p0p1-media-"))
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")

from clients import fn_cloud, http_ipv4, media as media_mod, secure_download  # noqa: E402
from clients.emby import EmbyClient  # noqa: E402
from clients.fanart import FanartClient, FanartError  # noqa: E402
from clients.media import MediaClient  # noqa: E402
from clients.tmdb import TmdbClient, TmdbError  # noqa: E402
from core import patch as _patch  # noqa: E402
from core import store as _store  # noqa: E402
from patches import danmaku, emby_poster_sync as eps, hide_no_avatar_actors as hide, library_cover_sync as lcs, music_artist_enhancer as mae, music_auto_refresh as mar, music_features as mf, poster_search_all_langs as psal  # noqa: E402
from patches.music_lyrics_refresh import LocalLyricsStore, LyricsRefreshError  # noqa: E402


def _addrs(ip: str, port: int = 443):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sa = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sa)]


class NetworkClientHardeningTests(unittest.TestCase):
    def test_secure_download_blocks_mapped_nat64_tunnel_and_mismatched_ports(self):
        for ip in ("::ffff:127.0.0.1", "::ffff:169.254.169.254", "64:ff9b::127.0.0.1",
                   "64:ff9b:1::127.0.0.1", "2002:7f00:1::", "2001:0:4136:e378:8000:63bf:3fff:fdd2"):
            with self.subTest(ip=ip), patch.object(secure_download.socket, "getaddrinfo",
                                                    return_value=_addrs(ip)):
                with self.assertRaises(secure_download.DownloadError):
                    secure_download.download_image("https://icons.example/a.png")
        for url in ("http://icons.example:443/a.png", "https://icons.example:80/a.png"):
            with self.subTest(url=url), patch.object(secure_download.socket, "getaddrinfo") as dns:
                with self.assertRaises(secure_download.DownloadError):
                    secure_download.download_image(url, allow_http=True)
                dns.assert_not_called()

    def test_http_ipv4_ttl_blacklist_brackets_and_none_timeout(self):
        with http_ipv4._ADDR_LOCK:
            http_ipv4._GOOD_ADDR.clear()
            http_ipv4._BAD_ADDRS["1.2.3.4"] = time.monotonic() - 1.0
            http_ipv4._prune_bad_addrs(time.monotonic())
            self.assertNotIn("1.2.3.4", http_ipv4._BAD_ADDRS)

        conn = http_ipv4._PinnedHTTPSConnection(
            "proxy.local", port=3128, target_host="v6.example",
            addresses=_addrs("2606:4700:4700::1111", 443), proxied=True,
        )
        with patch.object(http_ipv4.http.client.HTTPConnection, "set_tunnel") as st:
            conn.set_tunnel("v6.example", 443)
        st.assert_called_once_with("[2606:4700:4700::1111]", 443, headers=None)

        sock = Mock()
        pconn = http_ipv4._PinnedHTTPConnection(
            "1.1.1.1", port=80, target_host="1.1.1.1", addresses=_addrs("1.1.1.1", 80), timeout=None,
        )
        with patch.object(http_ipv4.socket, "socket", return_value=sock):
            pconn.connect()
        sock.connect.assert_called_once_with(("1.1.1.1", 80))

    def test_emby_sanitizes_token_and_quotes_api_post(self):
        client = EmbyClient("http://emby.local:8096", "tok&secret=1")
        with patch("urllib.request.urlopen", side_effect=OSError("boom http://emby.local:8096/System/Info?api_key=tok&secret=1")):
            ok, _, err = client.api("/System/Info")
        self.assertFalse(ok)
        self.assertNotIn("tok&secret=1", err)
        self.assertIn("<已隐藏>", err)

        resp = Mock()
        resp.__enter__ = Mock(return_value=resp)
        resp.__exit__ = Mock(return_value=False)
        resp.read.return_value = b"{}"
        with patch("urllib.request.urlopen", return_value=resp) as uo:
            ok, _, _ = client.api_post("/Plugins/Webhooks/Configuration", {})
        self.assertTrue(ok)
        self.assertIn("api_key=tok%26secret%3D1", uo.call_args.args[0].full_url)

    def test_loopback_clients_bypass_env_proxy(self):
        resp = Mock()
        resp.__enter__ = Mock(return_value=resp)
        resp.__exit__ = Mock(return_value=False)
        resp.status = 200
        resp.read.return_value = b'{"code":0,"data":{}}'
        opener = Mock()
        opener.open.return_value = resp
        with patch.dict(os.environ, {"http_proxy": "http://10.0.0.1:8888", "https_proxy": "http://10.0.0.1:8888"}), \
                patch("urllib.request.build_opener", return_value=opener) as build:
            res = MediaClient("http://127.0.0.1:5666", "t").version()
        self.assertTrue(res.ok)
        self.assertEqual(build.call_args.args[0].proxies, {})

    def test_tmdb_rejects_svg_and_oversized_json_and_fanart_limits_json(self):
        svg_resp = Mock()
        svg_resp.__enter__ = Mock(return_value=svg_resp)
        svg_resp.__exit__ = Mock(return_value=False)
        svg_resp.url = "https://image.tmdb.org/t/p/original/a.png"
        svg_resp.headers = {"Content-Type": "image/svg+xml"}
        svg_resp.read.return_value = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
        opener = Mock()
        opener.open.return_value = svg_resp
        with patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaisesRegex(TmdbError, "位图"):
                TmdbClient("k").download("/a.png")

        big_json = Mock()
        big_json.__enter__ = Mock(return_value=big_json)
        big_json.__exit__ = Mock(return_value=False)
        big_json.read.return_value = b"x" * (16 * 1024 * 1024 + 1)
        with patch("urllib.request.urlopen", return_value=big_json):
            with self.assertRaises(TmdbError):
                TmdbClient("k").images("movie", "42")
            with self.assertRaisesRegex(FanartError, "上限"):
                FanartClient("k").images("movie", "42")

    def test_fn_cloud_cache_supports_multiple_paths(self):
        fn_cloud._clear_binary_cache()
        self.addCleanup(fn_cloud._clear_binary_cache)
        d = Path(tempfile.mkdtemp(dir=_TMP))
        p1, p2 = d / "bin1", d / "bin2"
        elf = (b"\x7fELF\x02\x01" + b"\x00" * 12 + struct.pack("<H", 62) + b"\x00" * 100
               + b"%s_%s_%d_%d_%s_%s\x00nonce=%d&timestamp=%d&sign=%s\x00"
               + fn_cloud._OFFICIAL_CLIENT_ID.encode() + b"\x00" + fn_cloud._OFFICIAL_MATERIAL.encode())
        p1.write_bytes(elf)
        p2.write_bytes(elf)
        self.assertTrue(fn_cloud.FnCloudClient(p1).check_compatibility()["compatible"])
        self.assertTrue(fn_cloud.FnCloudClient(p2).check_compatibility()["compatible"])
        self.assertIn(str(p1), fn_cloud._BINARY_CACHE)
        self.assertIn(str(p2), fn_cloud._BINARY_CACHE)


class VideoAndMusicPatchHardeningTests(unittest.TestCase):
    def test_emby_poster_sync_deps_lock_reset_and_role_limit(self):
        sync = eps.EmbyPosterSync()
        self.assertEqual(sync.meta.requires_modules, [])
        self.assertTrue(sync.dep_status()[0])

        acquired = threading.Event()
        release = threading.Event()

        def hold():
            with sync._webhook_lock:
                acquired.set()
                release.wait(5)

        t = threading.Thread(target=hold)
        t.start()
        acquired.wait(2)
        try:
            with patch.object(eps, "MANUAL_LOCK_TIMEOUT", 0.05):
                self.assertEqual(sync.handle_request("POST", "/poll", {})[0], 409)
        finally:
            release.set()
            t.join()

        with patch.object(eps._store, "set_patch_state") as sps:
            code, body = sync.handle_request("POST", "/baseline/reset", {})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(sps.call_args.kwargs["season_tags"], {})
        self.assertFalse(sps.call_args.kwargs["season_retry_repaired"])

        from clients.emby import EmbyItem
        item = EmbyItem(id="1", name="Movie", item_type="Movie", image_tags={"Primary": "tag1"})
        emby = Mock()
        emby.download_image.return_value = (b"\xff\xd8\xff" + b"0" * 30, "image/jpeg")
        media = Mock()
        with patch.object(sync, "_match_media_item", return_value=({"guid": "g1", "title": "Movie"}, "")), \
                patch.object(sync, "_write_image", return_value={"ok": True}) as wi:
            sync.sync_item(item, cfg={}, emby=emby, media=media, entries=[])
        self.assertEqual(wi.call_args.kwargs["role_limit"], eps.SEASON_CREDIT_ROLE_MAX)

    def test_library_cover_sync_checks_token_and_lock(self):
        patcher = lcs.LibraryCoverSync()
        media = Mock(token="")
        with patch.object(patcher, "_media", return_value=media), patch.object(patcher, "_cfg", return_value={}):
            res = patcher.restore_default("g1")
        self.assertFalse(res["ok"])
        self.assertIn("凭据", res["errors"][0]["error"])

        acquired = threading.Event()
        release = threading.Event()

        def hold():
            with patcher._sync_lock:
                acquired.set()
                release.wait(5)

        t = threading.Thread(target=hold)
        t.start()
        acquired.wait(2)
        try:
            with patch.object(lcs, "MANUAL_LOCK_TIMEOUT", 0.05):
                self.assertEqual(patcher.handle_request("POST", "/sync", {})[0], 409)
        finally:
            release.set()
            t.join()

    def test_poster_search_import_limit_unreadable_js_and_hide_actors_validation(self):
        d = Path(tempfile.mkdtemp(dir=_TMP))
        (d / "broken.js").write_bytes(b"\xff\xfe\xfd")
        p = psal.PosterSearchAllLanguages()
        self.assertEqual(p._candidates(_patch.PatchContext(settings={"assets_dir": str(d)})), [])

        big_client = Mock()
        big_client.download.return_value = b"\xff\xd8\xff" + b"0" * psal.MEDIA_UPLOAD_MAX_BYTES
        with patch.object(p, "_is_enabled", return_value=True), \
                patch.object(p, "_images", return_value=({"images": [{"fntools_tmdb_path": "/a.jpg"}]}, Mock(), big_client)):
            code, body = p.handle_request("POST", "/import", {"guid": "g1", "path": "/a.jpg"})
        self.assertEqual(code, 400)
        self.assertIn("5 MB", body["error"])

        actor_patch = hide.HideNoAvatarActors()
        self.assertEqual(actor_patch.handle_request("POST", "/test-filter", {"persons": "bad"})[0], 400)

    def test_danmaku_revert_missing_html(self):
        d = Path(tempfile.mkdtemp(dir=_TMP))
        (d / "static").mkdir()
        js = d / "static" / danmaku.SCRIPT_NAME
        js.write_text(danmaku.script_source(), encoding="utf-8")
        dp = danmaku.DanmakuPatch()
        ctx = _patch.PatchContext(settings={"media_web_html": str(d / "missing.html")})
        # Override _files to point to missing html + existing js
        with patch.object(dp, "_files", return_value=(d / "missing.html", js, d / "static" / danmaku.CONFIG_NAME)):
            res = dp.revert(ctx)
        self.assertTrue(res.ok)
        self.assertFalse(js.exists())

    def test_list_import_candidates_and_1119_lyric_path_and_symlinks(self):
        d = Path(tempfile.mkdtemp(dir=_TMP))
        db = d / "music.db"
        root = d / "lyric-sqlite"
        root.mkdir()
        conn = sqlite3.connect(str(db))
        conn.executescript("""
            CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT, audio_file_id INTEGER, is_cue INTEGER);
            CREATE TABLE lyric (
                id INTEGER PRIMARY KEY, guid TEXT, track_id INTEGER,
                source INTEGER, stored_guid TEXT, created_at DATETIME, updated_at DATETIME, path TEXT
            );
        """)
        a1 = d / "ok.flac"
        a1.write_bytes(b"audio1")
        (d / "ok.lrc").write_text("[00:01.00]hello", encoding="utf-8")

        a2 = d / "ambig.flac"
        a2.write_bytes(b"audio2")
        (d / "ambig.lrc").write_text("[00:01.00]a", encoding="utf-8")
        (d / "ambig.txt").write_text("b", encoding="utf-8")

        a3 = d / "sym.flac"
        a3.write_bytes(b"audio3")
        (d / "sym.lrc").symlink_to(d / "ok.lrc")

        a4 = d / "badenc.flac"
        a4.write_bytes(b"audio4")
        (d / "badenc.lrc").write_bytes(b"\x80\x81\xfe\xff")

        a5 = d / "haslyric.flac"
        a5.write_bytes(b"audio5")
        (d / "haslyric.lrc").write_text("[00:01.00]db", encoding="utf-8")

        conn.executemany("INSERT INTO audio_file (id, path) VALUES (?, ?)", [
            (1, str(a1)), (2, str(a2)), (3, str(a3)), (4, str(a4)), (5, str(a5)),
        ])
        conn.executemany("INSERT INTO track (id, guid, title, audio_file_id, is_cue) VALUES (?, ?, ?, ?, 0)", [
            (1, "g" * 32, "OK", 1),
            (2, "a" * 32, "Ambig", 2),
            (3, "b" * 32, "Sym", 3),
            (4, "c" * 32, "BadEnc", 4),
            (5, "d" * 32, "HasLyric", 5),
            (6, "e" * 32, "NoAudio", 999),
        ])
        conn.execute(
            "INSERT INTO lyric (id, guid, track_id, source, stored_guid, path) VALUES (1, ?, 5, 2, ?, ?)",
            ("1" * 32, "a" * 32, str(d / "haslyric.lrc")),
        )
        conn.commit()
        conn.close()

        page1 = LocalLyricsStore.list_import_candidates(db, cursor=0, limit=3)
        self.assertEqual(page1["checked"], 3)
        self.assertIsNotNone(page1["next_cursor"])
        self.assertEqual([x["guid"] for x in page1["items"]], ["g" * 32])
        self.assertEqual(len(page1["issues"]), 2)

        page2 = LocalLyricsStore.list_import_candidates(db, cursor=page1["next_cursor"], limit=5)
        self.assertIsNone(page2["next_cursor"])
        self.assertEqual(page2["checked"], 2)  # track 5 skipped because lyric exists
        self.assertEqual(len(page2["issues"]), 2)  # badenc + missing audio

        # MusicArtistEnhancer & MusicFileWatcher symlink guards
        self.assertFalse(mae.is_valid_image_file(d / "sym.lrc"))
        img_real = d / "real.png"
        img_real.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        img_sym = d / "artist.png"
        img_sym.symlink_to(img_real)
        self.assertFalse(mae.is_valid_image_file(img_sym))

        sidecars = mar.MusicFileWatcher._directory_sidecars(d)
        self.assertNotIn("sym", sidecars)

        # inspect() rejects symlinked sidecar
        store = LocalLyricsStore(db, root, d / "bk")
        (d / "haslyric.lrc").unlink()
        (d / "haslyric.lrc").symlink_to(d / "ok.lrc")
        plan = store.inspect("d" * 32, str(a5))
        self.assertTrue(any("符号链接" in issue for issue in plan["issues"]))

    def test_music_align_noop_clears_stale_enabled_state(self):
        align = mf.MusicArtistAlign()
        fake_state = {"enabled": True, "message": align._NOOP_MESSAGE}
        with patch.object(mf._music_service(), "_find_music_db", return_value=Path("/tmp/x.db")), \
                patch.object(mf._music_service(), "get_album_artist_stats", return_value={"album_artists_count": 2, "guest_artists_count": 0}), \
                patch.object(mf, "_align_journal", return_value=(False, False)), \
                patch.object(mf._store, "patch_state", side_effect=lambda _: dict(fake_state)), \
                patch.object(mf._store, "set_patch_state", side_effect=lambda _, **kw: fake_state.update(kw)):
            st = align.check(_patch.PatchContext())
        self.assertFalse(st.enabled)
        self.assertFalse(fake_state["enabled"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
