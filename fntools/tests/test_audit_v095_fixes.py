"""v0.9.5 审计问题全量修复回归测试。

覆盖三批审计修复的核心 P1/P2 项，全程使用临时目录与受控桩对象，绝不触碰宿主路径或现网挂载。
"""

from __future__ import annotations

import copy
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

SERVER_DIR = Path(__file__).resolve().parents[1] / "app" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from clients import container_icon_probe as probe  # noqa: E402
from clients import emby as emby_mod  # noqa: E402
from clients import fanart as fanart_mod  # noqa: E402
from clients import icon_library  # noqa: E402
from clients import media as media_mod  # noqa: E402
from clients import tmdb as tmdb_mod  # noqa: E402
from clients.docker_api import ContainerInfo, DockerUnavailable  # noqa: E402
from core import backup as backup_mod  # noqa: E402
from core import bind_mount  # noqa: E402
from core import docker_web_mount  # noqa: E402
from core import env as env_mod  # noqa: E402
from core import patch as patch_mod  # noqa: E402
from core import store as store_mod  # noqa: E402
from patches import docker_icon_manager as dim_mod  # noqa: E402
from patches import emby_poster_sync as eps_mod  # noqa: E402
from patches import music_artist_enhancer as mae_mod  # noqa: E402
from patches import music_lyrics_refresh as mlr_mod  # noqa: E402
from patches import poster_search_all_langs as psal_mod  # noqa: E402
import server as server_mod  # noqa: E402


import struct
import zlib


def _make_valid_png(w: int = 16, h: int = 16) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00\xff" * w for _ in range(h))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


VALID_PNG = _make_valid_png()
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00" + b"0" * 32


class MusicAlignAndCoverCasTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fntools-v095-music-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "music.db"
        self.cover_root = self.tmp / "covers"
        self.cover_root.mkdir()
        self.artist_dir = self.tmp / "media" / "歌手A"
        (self.artist_dir / "专辑1").mkdir(parents=True)
        self.audio = self.artist_dir / "专辑1" / "01.flac"
        self.audio.write_bytes(b"fake")
        (self.artist_dir / "artist.jpg").write_bytes(VALID_JPEG + b"orig")
        self.patch = mae_mod.MusicArtistEnhancer()
        for p in (
            patch.object(env_mod, "DATA_ROOT", self.tmp / "data"),
            patch.object(env_mod, "BACKUP_DIR", self.tmp / "data" / "backups"),
            patch.object(self.patch, "_find_music_db", return_value=self.db),
            patch.object(self.patch, "_find_cover_root", return_value=self.cover_root),
        ):
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "data" / "backups").mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self, extra_not_null: bool = False):
        if self.db.exists():
            self.db.unlink()
        extra = ", extra_col TEXT NOT NULL" if extra_not_null else ""
        with sqlite3.connect(str(self.db)) as conn:
            conn.executescript(f"""
                CREATE TABLE artist (
                    id INTEGER PRIMARY KEY, guid TEXT, name TEXT,
                    cover_guid TEXT, updated_at TEXT
                );
                CREATE TABLE album (id INTEGER PRIMARY KEY, guid TEXT, title TEXT);
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE track (
                    id INTEGER PRIMARY KEY, guid TEXT, title TEXT,
                    album_id INTEGER, audio_file_id INTEGER, artist_names TEXT
                );
                CREATE TABLE album_artist (
                    album_id INTEGER, artist_id INTEGER, artist_order INTEGER
                );
                CREATE TABLE track_artist (
                    track_id INTEGER, artist_id INTEGER, artist_order INTEGER{extra}
                );
            """)
            conn.execute("INSERT INTO artist VALUES (1, 'g-a', '歌手A', 'old-cover', '2026-01-01')")
            conn.execute("INSERT INTO artist VALUES (2, 'g-b', '歌手B', NULL, '2026-01-01')")
            conn.execute("INSERT INTO album VALUES (10, 'alb-1', '专辑1')")
            conn.execute("INSERT INTO audio_file VALUES (100, ?)", (str(self.audio),))
            conn.execute("INSERT INTO track VALUES (200, 'trk-1', '歌1', 10, 100, '歌手A/歌手B')")
            conn.execute("INSERT INTO album_artist VALUES (10, 1, 0)")
            if extra_not_null:
                conn.execute("INSERT INTO track_artist VALUES (200, 1, 0, 'v')")
                conn.execute("INSERT INTO track_artist VALUES (200, 2, 1, 'v')")
            else:
                conn.execute("INSERT INTO track_artist VALUES (200, 1, 0)")
                conn.execute("INSERT INTO track_artist VALUES (200, 2, 1)")

    def test_music_align_rolls_back_when_track_artist_has_unknown_not_null_column(self):
        self._init_db(extra_not_null=True)
        with self.assertRaisesRegex(RuntimeError, "track_artist|不兼容|NOT NULL"):
            self.patch.align_album_artists()
        with sqlite3.connect(str(self.db)) as conn:
            rows = conn.execute("SELECT track_id, artist_id, artist_order FROM track_artist ORDER BY artist_order").fetchall()
        self.assertEqual(rows, [(200, 1, 0), (200, 2, 1)])

    def test_save_artist_cover_cas_conflict_rolls_back_new_and_local_files(self):
        real_write = mae_mod._atomic_write_image
        swapped = {"done": False}
        written_cover = []

        def intercept_write(target: Path, data: bytes, mode: int = 0o644):
            real_write(target, data, mode)
            if target.parent.parent == self.cover_root and not swapped["done"]:
                written_cover.append(target)
                swapped["done"] = True
                # 模拟写图期间第二连接把 id=1 替换为另一位歌手
                with sqlite3.connect(str(self.db)) as other:
                    other.execute("UPDATE artist SET guid = 'g-other', name = '他人' WHERE id = 1")
                    other.commit()

        with patch.object(mae_mod, "_atomic_write_image", side_effect=intercept_write):
            with self.assertRaisesRegex(RuntimeError, "发生变化|回滚"):
                self.patch.save_artist_cover(artist_id=1, image_bytes=VALID_JPEG + b"new", save_local=True)

        self.assertEqual(len(written_cover), 1)
        self.assertFalse(written_cover[0].exists(), "冲突回滚后必须清理新写入的封面库文件")
        self.assertEqual((self.artist_dir / "artist.jpg").read_bytes(), VALID_JPEG + b"orig",
                         "冲突回滚后必须恢复本地 artist.jpg")
        with sqlite3.connect(str(self.db)) as conn:
            row = conn.execute("SELECT guid, cover_guid FROM artist WHERE id = 1").fetchone()
        self.assertEqual(row, ("g-other", "old-cover"))

    def test_bulk_import_cas_conflict_skips_modified_row_and_cleans_cover(self):
        real_write = mae_mod._atomic_write_image
        written = []

        def intercept_write(target: Path, data: bytes, mode: int = 0o644):
            real_write(target, data, mode)
            written.append(target)
            with sqlite3.connect(str(self.db)) as other:
                other.execute("UPDATE artist SET guid = 'g-replaced' WHERE id = 1")
                other.commit()

        with patch.object(mae_mod, "_atomic_write_image", side_effect=intercept_write):
            res = self.patch.scan_and_import_local_covers(force=True)
        self.assertEqual(res["imported_count"], 0)
        self.assertEqual(res["conflict_count"], 1)
        self.assertTrue(written)
        self.assertFalse(written[0].exists())
        with sqlite3.connect(str(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT cover_guid FROM artist WHERE id = 1").fetchone()[0], "old-cover")

    def test_atomic_write_image_fails_when_root_chown_fails(self):
        target = self.tmp / "root_owned.jpg"
        target.write_bytes(VALID_JPEG)
        with patch.object(mae_mod, "_owner_for", return_value=(1000, 1000)), \
             patch.object(mae_mod.os, "geteuid", return_value=0, create=True), \
             patch.object(mae_mod.os, "chown", side_effect=PermissionError("chown failed")):
            with self.assertRaises(PermissionError):
                mae_mod._atomic_write_image(target, VALID_PNG)
        self.assertEqual(target.read_bytes(), VALID_JPEG)
        self.assertEqual(list(self.tmp.glob(".root_owned.jpg.fntools-*")), [])


class LyricsLockIsolationTests(unittest.TestCase):
    def test_lyrics_refresh_does_not_hold_music_db_write_lock_during_backup(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v095-lyrics-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        db = tmp / "music.db"
        shards = tmp / "shards"
        shards.mkdir()
        audio = tmp / "song.flac"
        audio.write_bytes(b"audio")
        lrc = tmp / "song.lrc"
        lrc.write_text("[00:01.00]新外置歌词\n", encoding="utf-8")
        guid = "0" + "a" * 31
        shard = shards / "lyric-00.db"

        with sqlite3.connect(str(db)) as conn:
            conn.executescript("""
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT NOT NULL UNIQUE, audio_file_id INTEGER);
                CREATE TABLE lyric (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guid TEXT NOT NULL UNIQUE,
                    track_id INTEGER NOT NULL,
                    source INTEGER NOT NULL,
                    stored_guid TEXT,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.execute("INSERT INTO audio_file VALUES (1, ?)", (str(audio),))
            conn.execute("INSERT INTO track VALUES (1, 'track-guid', 1)")
            conn.execute("INSERT INTO lyric (id, guid, track_id, source, stored_guid) VALUES (10, 'lyr-1', 1, 2, ?)", (guid,))
        with sqlite3.connect(str(shard)) as conn:
            conn.execute(
                "CREATE TABLE lyric_content (guid TEXT PRIMARY KEY NOT NULL, content BLOB NOT NULL, "
                "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP) WITHOUT ROWID"
            )
            conn.execute("INSERT INTO lyric_content (guid, content) VALUES (?, ?)", (guid, b"[00:01.00]old\n"))

        store = mlr_mod.LocalLyricsStore(db, shards, tmp / "backups")
        plan = store.inspect("track-guid", str(audio), "")
        self.assertEqual(len(plan["changes"]), 1, plan)

        real_backup = store._backup
        unlocked_during_backup = []

        def probe_backup(p):
            probe_conn = sqlite3.connect(str(db), timeout=0)
            try:
                probe_conn.execute("BEGIN IMMEDIATE")
                probe_conn.rollback()
                unlocked_during_backup.append(True)
            finally:
                probe_conn.close()
            return real_backup(p)

        with patch.object(store, "_backup", side_effect=probe_backup):
            res = store.apply(plan)
        self.assertEqual(res["updated"], 1, res)
        self.assertEqual(unlocked_during_backup, [True])


class MultiFileMergeAndMarkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fntools-v095-dm-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = self.tmp / "data"
        self.backups = self.data / "backups"
        self.backups.mkdir(parents=True)
        self.web_dir = self.tmp / "media_web"
        (self.web_dir / "static").mkdir(parents=True)
        self.html = self.web_dir / "index.html"
        self.html.write_text("<html><body>ok</body></html>", encoding="utf-8")

        self.cfg_store = store_mod.Store(self.data / "config.json", defaults=dict(store_mod.CONFIG.defaults))
        self.state_store = store_mod.Store(self.data / "state.json", defaults={"patches": {}})
        for p in (
            patch.object(env_mod, "DATA_ROOT", self.data),
            patch.object(env_mod, "BACKUP_DIR", self.backups),
            patch.object(store_mod, "CONFIG", self.cfg_store),
            patch.object(store_mod, "STATE", self.state_store),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_multifile_enable_A_reapply_B_disable_does_not_resurrect_A(self):
        class MultiFileTestPatch(patch_mod.Patch):
            meta = patch_mod.PatchMeta(id="test-multifile-merge", name="测试合并", mode="inject")

            def apply(self, ctx):
                cfg_file = Path(ctx.settings["cfg_file"])
                js_file = Path(ctx.settings["js_file"])
                html_file = Path(ctx.settings["media_web_html"])
                ctx.write(js_file, "// test script\n")
                ctx.write(cfg_file, json.dumps({"endpoint": ctx.settings["endpoint"]}))
                html = html_file.read_text(encoding="utf-8")
                ctx.write(html_file, html.replace("</body>", "<!-- m --></body>"))
                return patch_mod.ApplyResult(ok=True, message="ok")

            def revert(self, ctx):
                html_file = Path(ctx.settings["media_web_html"])
                html_file.write_text(html_file.read_text(encoding="utf-8").replace("<!-- m -->", ""), encoding="utf-8")
                return patch_mod.ApplyResult(ok=True, message="ok")

        cfg_file = self.web_dir / "static" / "test-cfg.json"
        js_file = self.web_dir / "static" / "test-script.js"
        self.cfg_store.update({
            "media_web_html": str(self.html),
            "cfg_file": str(cfg_file),
            "js_file": str(js_file),
            "endpoint": "https://service.test/api/v1/SECRET_TOKEN_A",
        })
        tp = MultiFileTestPatch()
        r1 = patch_mod.enable(tp)
        self.assertTrue(r1.ok, r1.message)
        self.assertIn("SECRET_TOKEN_A", cfg_file.read_text(encoding="utf-8"))

        self.cfg_store.set("endpoint", "https://service.test/api/v1/SECRET_TOKEN_B")
        r2 = patch_mod.enable(tp)
        self.assertTrue(r2.ok, r2.message)
        self.assertIn("SECRET_TOKEN_B", cfg_file.read_text(encoding="utf-8"))

        r3 = patch_mod.disable(tp)
        self.assertTrue(r3.ok, r3.message)
        self.assertFalse(cfg_file.exists(), "停用后不得复活含旧 token A 的静态 JSON 配置文件")
        self.assertFalse(js_file.exists(), "停用后静态脚本应已移除")
        self.assertEqual(self.html.read_text(encoding="utf-8"), "<html><body>ok</body></html>")

    def test_truncated_markers_flagged_unhealthy_and_rejected_on_apply(self):
        mae = mae_mod.MusicArtistEnhancer()
        mhtml = self.tmp / "music.html"
        mhtml.write_text("<html><body>" + mae_mod.HTML_MARKER_START + "broken</body></html>", encoding="utf-8")
        mctx = patch_mod.PatchContext(settings={"web_html": str(mhtml)})
        with patch.object(mae_mod._store, "patch_state", return_value={"enabled": True}):
            st = mae.check(mctx)
        self.assertFalse(st.healthy)
        self.assertFalse(mae.apply(mctx).ok)


class CredentialRedirectAndMagicTests(unittest.TestCase):
    def _redirect_err(self, src: str, dst: str) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(src, 302, "Found", {"Location": dst}, io.BytesIO(b""))

    def test_emby_media_tmdb_fanart_block_cross_origin_redirects(self):
        # Emby
        emby = emby_mod.EmbyClient("http://emby.local:8096", "secret-emby-key")
        err = self._redirect_err("http://emby.local:8096/System/Info", "https://evil.example/steal")
        with patch("urllib.request.build_opener") as bo:
            bo.return_value.open.side_effect = err
            ok, _, msg = emby.api("/System/Info")
        self.assertFalse(ok)
        self.assertIn("跨源重定向", msg)
        self.assertEqual(bo.return_value.open.call_count, 1)

        # Media
        media = media_mod.MediaClient("http://127.0.0.1:5666", "secret-media-token")
        err = self._redirect_err("http://127.0.0.1:5666/v/api/v1/user/info", "http://evil.example:5666/steal")
        with patch("urllib.request.build_opener") as bo:
            bo.return_value.open.side_effect = err
            resp = media.user_info()
        self.assertFalse(resp.ok)
        self.assertIn("跨源重定向", resp.error)
        self.assertEqual(bo.return_value.open.call_count, 1)

        # TMDB
        tmdb = tmdb_mod.TmdbClient("secret-tmdb-token")
        err = self._redirect_err("https://api.themoviedb.org/3/movie/1/images", "https://evil.example/steal")
        with patch("urllib.request.build_opener") as bo:
            bo.return_value.open.side_effect = err
            with self.assertRaisesRegex(tmdb_mod.TmdbError, "重定向|失败"):
                tmdb.images("movie", "1")
        self.assertEqual(bo.return_value.open.call_count, 1)

        # Fanart API
        fanart = fanart_mod.FanartClient("secret-fanart-key")
        err = self._redirect_err("https://webservice.fanart.tv/v3/movies/1", "https://evil.example/steal")
        with patch("urllib.request.build_opener") as bo:
            bo.return_value.open.side_effect = err
            with self.assertRaisesRegex(fanart_mod.FanartError, "重定向|失败"):
                fanart.images("movie", "1")
        self.assertEqual(bo.return_value.open.call_count, 1)

    def test_fanart_and_poster_import_reject_invalid_magic_despite_image_ctype(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.url = "https://assets.fanart.tv/fanart/movies/120/movieposter/a.jpg"
        response.headers = {"Content-Type": "image/jpeg"}
        response.read.return_value = b"<html>not an image</html>"
        opener = Mock()
        opener.open.return_value = response
        with patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaisesRegex(fanart_mod.FanartError, "不是有效图片"):
                fanart_mod.FanartClient("key").download("/fanart/movies/120/movieposter/a.jpg")

        p = psal_mod.PosterSearchAllLanguages()
        fake_client = Mock()
        fake_client.download.return_value = b"\x89PNGbad"
        with patch.object(p, "_is_enabled", return_value=True), \
             patch.object(p, "_images", return_value=({"images": [{"fntools_tmdb_path": "/a.png"}]}, Mock(), fake_client)):
            code, body = p.handle_request("POST", "/import", {"path": "/a.png"})
        self.assertEqual(code, 400)
        self.assertIn("有效", body["error"])


class EmbyPosterSyncFixesTests(unittest.TestCase):
    def test_mdb_libraries_distinguishes_valid_empty_from_malformed(self):
        client = media_mod.MediaClient("http://127.0.0.1:5666", "tok")
        with patch.object(client, "mdb_list", return_value=media_mod.ApiResponse(True, 200, {"data": []})):
            self.assertEqual(client.mdb_libraries(), [])
        with patch.object(client, "mdb_list", return_value=media_mod.ApiResponse(True, 200, {"data": {"list": []}})):
            self.assertEqual(client.mdb_libraries(), [])
        for bad in ({"code": 0}, {"data": {}}, {"data": "oops"}, {"data": ["not-a-dict"]}):
            with self.subTest(bad=bad):
                with patch.object(client, "mdb_list", return_value=media_mod.ApiResponse(True, 200, bad)):
                    with self.assertRaises(media_mod.MediaApiError):
                        client.mdb_libraries()

    def test_emby_items_paginates_when_total_record_count_missing(self):
        client = emby_mod.EmbyClient("http://127.0.0.1:8096", "k")
        pages = [
            (True, {"Items": [{"Id": "1", "Name": "A", "Type": "Movie"}]}, ""),
            (True, {"Items": [{"Id": "2", "Name": "B", "Type": "Movie"}]}, ""),
            (True, {"Items": []}, ""),
        ]
        with patch.object(client, "api", side_effect=pages) as api:
            items = client.items(limit=500, strict=True)
        self.assertEqual([i.id for i in items], ["1", "2"])
        self.assertEqual(api.call_count, 3)

    def test_poll_pending_retried_even_when_tag_matches_and_empty_baseline_retry_commits(self):
        worker = eps_mod.EmbyPosterSync()
        cfg = {"image_types": ["Primary"], "first_run_mode": "sync", "media_token": "t", "poll_interval": 0}
        state = {
            "enabled": True,
            "emby_tags": {"1": {"name": "A", "type": "Movie", "tags": {"Primary": "tag1"}}},
            "baseline_initialized": True,
            "poll_pending": ["1"],
            "season_tags": {},
            "season_baseline_initialized": True,
        }
        item = emby_mod.EmbyItem(id="1", name="A", item_type="Movie", image_tags={"Primary": "tag1"})
        emby = Mock()
        emby.items.side_effect = lambda **kw: [] if kw.get("item_types") == "Season" else [item]
        emby.virtual_folders.return_value = []
        media = Mock()
        media.mdb_libraries.return_value = []

        def update_map(_pid, field, key, val):
            m = state.setdefault(field, {})
            if val is None:
                m.pop(key, None)
            else:
                m[key] = val

        with patch.object(worker, "_emby", return_value=emby), \
             patch.object(worker, "_media", return_value=media), \
             patch.object(worker, "fetch_media_entries", return_value=[{"guid": "g1", "title": "A"}]), \
             patch.object(worker, "sync_item", return_value={"synced": ["Primary"]}) as sync_item, \
             patch.object(eps_mod._store.CONFIG, "all", side_effect=lambda: cfg), \
             patch.object(eps_mod._store, "patch_state", side_effect=lambda _: copy.deepcopy(state)), \
             patch.object(eps_mod._store, "set_patch_state", side_effect=lambda _, **kw: state.update(kw)), \
             patch.object(eps_mod._store, "update_patch_mapping", side_effect=update_map), \
             patch.object(eps_mod, "_log"):
            res = worker.poll_once()
            self.assertEqual(len(res["synced"]), 1)
            sync_item.assert_called_once()
            self.assertEqual(state["poll_pending"], [])

            # 首轮全败 emby_tags == {} 但 baseline_initialized=True 时，单条重试成功应写入基线并清 pending
            state["emby_tags"] = {}
            state["baseline_initialized"] = True
            state["poll_pending"] = ["1"]
            worker._exception_cache = ("k", 999999, {})
            worker._commit_item_tags(item, {"synced": ["Primary"]}, ["Primary"])
            self.assertEqual(state["emby_tags"]["1"]["tags"], {"Primary": "tag1"})
            self.assertEqual(state["poll_pending"], [])
            self.assertIsNone(worker._exception_cache)

            # /baseline/reset 清空 last_result 且重置 season_baseline_initialized
            state["last_result"] = {"errors": [{"id": "1", "error": "boom"}]}
            code, _ = worker.handle_request("POST", "/baseline/reset", {})
            self.assertEqual(code, 200)
            self.assertEqual(state["last_result"], {})
            self.assertFalse(state["baseline_initialized"])
            self.assertFalse(state["season_baseline_initialized"])

    def test_season_first_round_baseline_duplicate_source_skip_and_dry_run_checks(self):
        worker = eps_mod.EmbyPosterSync()
        cfg = {"image_types": ["Primary"], "first_run_mode": "baseline", "media_token": "t", "poll_interval": 0}
        state = {"enabled": True}
        series = emby_mod.EmbyItem(id="s1", name="剧A", item_type="Series", image_tags={"Primary": "sp"})
        seasons = [
            emby_mod.EmbyItem(id="sea1", name="第 1 季", item_type="Season", series_id="s1", index_number=1, image_tags={"Primary": "t1"}),
            emby_mod.EmbyItem(id="sea2", name="第 1 季重复", item_type="Season", series_id="s1", index_number=1, image_tags={"Primary": "t2"}),
        ]
        emby = Mock()
        emby.items.side_effect = lambda **kw: seasons if kw.get("item_types") == "Season" else [series]
        emby.virtual_folders.return_value = []
        media = Mock()
        media.mdb_libraries.return_value = []
        media.seasons.return_value = [{"guid": "fn-sea1", "season_number": 1}]

        with patch.object(worker, "_emby", return_value=emby), \
             patch.object(worker, "_media", return_value=media), \
             patch.object(worker, "fetch_media_entries", return_value=[{"guid": "fn-s1", "title": "剧A"}]), \
             patch.object(worker, "_match_media_item", return_value=({"guid": "fn-s1", "title": "剧A"}, "")), \
             patch.object(worker, "_write_image", return_value={"ok": True}) as wi, \
             patch.object(eps_mod._store.CONFIG, "all", side_effect=lambda: cfg), \
             patch.object(eps_mod._store, "patch_state", side_effect=lambda _: copy.deepcopy(state)), \
             patch.object(eps_mod._store, "set_patch_state", side_effect=lambda _, **kw: state.update(kw)), \
             patch.object(eps_mod, "_log"):
            r1 = worker.poll_once()
            self.assertTrue(r1["first_run"])
            self.assertTrue(r1["season_first_run"])
            self.assertIn("sea1", state["season_tags"])
            wi.assert_not_called()

            # 强制同步遇到 Emby 来源重复季号 (s1, 1) 时不得覆盖写入
            seasons[0].image_tags["Primary"] = "t1-new"
            r2 = worker.poll_once()
            self.assertEqual(r2.get("seasons_unmatched"), 1)
            wi.assert_not_called()

        # dry_run 下超过 5MB 也必须报错；apply(dry_run=True) 不写回 media_token
        oversize = VALID_JPEG + b"x" * (eps_mod.MEDIA_UPLOAD_MAX_BYTES + 100)
        emby_big = Mock()
        emby_big.download_image.return_value = (oversize, "image/jpeg")
        with patch.object(worker, "_match_media_item", return_value=({"guid": "g1", "title": "A"}, "")):
            out = worker.sync_item(series, cfg=cfg, emby=emby_big, media=media, entries=[], dry_run=True)
        self.assertTrue(out.get("errors"))
        self.assertEqual(out["synced"], [])

        with patch.object(worker, "_emby", return_value=Mock(test=Mock(return_value=(True, "ok")))), \
             patch.object(worker, "_media", return_value=Mock(base="http://127.0.0.1:5666", check_token=Mock(return_value=(True, "")))), \
             patch.object(eps_mod, "discover_local_token", return_value="discovered-tok"), \
             patch.object(eps_mod._store.CONFIG, "set") as cfg_set:
            res = worker.apply(patch_mod.PatchContext(dry_run=True, settings={"emby_url": "http://127.0.0.1:8096", "emby_token": "t"}))
        self.assertTrue(res.ok)
        cfg_set.assert_not_called()


class SecurityAuthProbeBackupAndMountTests(unittest.TestCase):
    def test_auth_fail_closed_whitelist_and_preview_slot(self):
        self.assertIn("docker_auto_detect_icons", server_mod.CONFIG_WHITELIST)
        self.assertIn("icon_index_auto_update", server_mod.CONFIG_WHITELIST)
        self.assertIn("/api/docker-icon", server_mod.Handler.PREVIEW_PATHS)

        tmp = Path(tempfile.mkdtemp(prefix="fntools-v095-auth-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "config.json").write_text("{broken json", encoding="utf-8")
        fake_cfg = store_mod.Store(tmp / "config.json", defaults=dict(store_mod.CONFIG.defaults))
        with patch.object(server_mod._store, "CONFIG", fake_cfg):
            self.assertTrue(server_mod._admin_auth_required())

        (tmp / "config.json").unlink()
        fake_cfg = store_mod.Store(tmp / "config.json", defaults=dict(store_mod.CONFIG.defaults))
        (tmp / ".auth_required").write_text("1", encoding="utf-8")
        with patch.object(server_mod._store, "CONFIG", fake_cfg):
            self.assertTrue(server_mod._admin_auth_required())

        (tmp / ".auth_required").unlink()
        with patch.object(server_mod._store, "CONFIG", fake_cfg), \
             patch.object(server_mod.env, "DATA_ROOT_DRIFTED", True):
            self.assertTrue(server_mod._admin_auth_required())

    def test_read_validated_png_rejects_symlink_and_bad_png(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v095-png-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        good = tmp / "ok.png"
        good.write_bytes(VALID_PNG)
        self.assertEqual(icon_library.read_validated_png(good, roots=[tmp]), VALID_PNG)
        link = tmp / "link.png"
        link.symlink_to(good)
        self.assertIsNone(icon_library.read_validated_png(link, roots=[tmp]))
        bad = tmp / "bad.png"
        bad.write_bytes(b"not-a-png")
        self.assertIsNone(icon_library.read_validated_png(bad, roots=[tmp]))

    def test_container_probe_blocks_arbitrary_port_label_and_bounds_parsing(self):
        c = ContainerInfo(
            id="cid1", name="svc", image="my/app:latest", state="running",
            labels={"fntools.port": "6379", "homepage.port": "9999"},
            ports=[{"ip": "0.0.0.0", "public_port": 8080, "private_port": 80, "type": "tcp"}],
        )
        eps = probe._discover_endpoints(c)
        self.assertEqual(eps, [("127.0.0.1", 8080)])

        # 超长 <base> 与大量 <link> 有界
        long_base = "http://127.0.0.1/" + "a" * 3000
        links = "".join(f'<link rel="icon" href="/icon{i}.png">' for i in range(60))
        icons, manifests = probe.parse_html_icons(
            f'<html><head><base href="{long_base}">{links}</head></html>',
            "http://127.0.0.1:8080/",
        )
        self.assertLessEqual(len(icons), 32)
        self.assertTrue(all(row["url"].startswith("http://127.0.0.1:8080/icon") for row in icons))
        self.assertEqual(manifests, [])

        # 超大 JPEG 宽高（4096x4096）在调用 ffmpeg 前被直接拒绝
        # 构造最小 JPEG SOF0 段：SOI + SOF0(length=11, P=8, H=4096, W=4096, Nf=1) + EOI
        huge_jpg = b"\xff\xd8\xff\xc0\x00\x0b\x08\x10\x00\x10\x00\x01\x01\x11\x00\xff\xd9"
        with patch.object(probe.subprocess, "Popen") as popen:
            self.assertIsNone(probe.raster_to_png(huge_jpg))
            popen.assert_not_called()

    def test_backup_fifo_corrupt_record_active_owner_and_double_rollback(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v095-bk-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        backups = tmp / "backups"
        backups.mkdir()
        fifo = tmp / "pipe"
        os.mkfifo(fifo)
        with patch.object(env_mod, "BACKUP_DIR", backups):
            with self.assertRaises(backup_mod.BackupError):
                backup_mod.BackupManager("test-fifo")._snapshot_file(fifo)
            (backups / "broken.json").write_text("{bad json", encoding="utf-8")
            valid, corrupt = backup_mod.scan_records()
            self.assertEqual(valid, [])
            self.assertEqual(len(corrupt), 1)

        fake_state = {
            "patches": {
                "docker-icon-manager": {
                    "enabled": True,
                    "assignments": {"plex": {"backup_id": "bk-slug-1"}},
                }
            }
        }
        active_rec = backup_mod.BackupRecord(
            backup_id="bk-slug-1", patch_id="docker-icon-manager", created_at="2026-01-01",
            reason="set icon", reverted=False,
        )
        with patch.object(store_mod.STATE, "all", return_value=fake_state), \
             patch.object(backup_mod, "list_records", return_value=[active_rec]), \
             patch.object(backup_mod, "find_record", return_value=active_rec):
            owners = backup_mod.active_backup_owners()
            self.assertEqual(owners.get("bk-slug-1"), "docker-icon-manager")
            self.assertEqual(backup_mod.in_use_by("bk-slug-1"), "docker-icon-manager")

        # 已回滚记录再次 rollback_backup 不重复触发 on_rollback
        reverted_rec = backup_mod.BackupRecord(
            backup_id="bk-done", patch_id="docker-icon-manager", created_at="2026-01-01",
            reason="done", reverted=True,
        )
        with patch.object(patch_mod._backup, "find_record", return_value=reverted_rec), \
             patch.object(patch_mod._backup, "rollback_record", return_value={"ok": True, "reverted": [], "skipped": [], "errors": []}), \
             patch.object(patch_mod, "_sync_state_after_rollback") as sync_cb:
            patch_mod.rollback_backup("bk-done")
        sync_cb.assert_not_called()

    def test_bind_mount_error_and_remount_replace_compensation(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v095-mnt-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        with patch.object(bind_mount, "MOUNTINFO_PATH", tmp / "nonexistent-mountinfo"):
            with self.assertRaises(bind_mount.MountInfoError):
                bind_mount.is_mounted(tmp / "target", strict=True)

        src = tmp / "src.png"
        dst = tmp / "dst.png"
        src.write_bytes(b"OLD_BYTES")
        dst.write_bytes(b"DST")
        mount_calls = []

        def fake_mount(s, d):
            mount_calls.append(Path(s).read_bytes())
            if len(mount_calls) == 1:
                return False, "mount failed"
            return True, ""

        with patch.object(bind_mount, "is_mounted", return_value=True), \
             patch.object(bind_mount, "bind_umount", return_value=(True, "")), \
             patch.object(bind_mount, "bind_mount_ro", side_effect=fake_mount):
            ok, err = bind_mount.remount_replace(src, dst, lambda p: p.write_bytes(b"NEW_BYTES"))
        self.assertFalse(ok)
        self.assertIn("mount failed", err)
        self.assertEqual(src.read_bytes(), b"OLD_BYTES", "挂载失败必须还原旧文件内容")
        self.assertEqual(mount_calls, [b"NEW_BYTES", b"OLD_BYTES"])

    def test_docker_web_mount_preserves_inherited_on_docker_unavailable_and_music_js_fail_closed(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v095-dwm-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "map.json").write_text(json.dumps({
            "compose": {
                "proj-inherited": f"{docker_web_mount.PUBLIC_PREFIX}/images/nginx.png?v=1",
                "proj-explicit": f"{docker_web_mount.PUBLIC_PREFIX}/compose/proj-explicit.png?v=1",
            },
            "containers": {},
            "images": {},
        }), encoding="utf-8")
        from patches._icons import web_map
        with patch.object(docker_web_mount, "STATIC_DIR", tmp), \
             patch.object(web_map, "_list_containers", side_effect=DockerUnavailable("down")), \
             patch.object(web_map, "_store") as st:
            st.patch_state.side_effect = lambda pid: (
                {"enabled": True, "assignments": {}} if pid == "compose-icons"
                else {"enabled": False}
            )
            m, _needed = web_map.build_map()
        self.assertIn("proj-inherited", m["compose"])
        self.assertNotIn("proj-explicit", m["compose"])

        # 校验 music_enhancer.js 自动补年 fail-closed
        js_src = (Path(__file__).resolve().parents[1] / "app" / "ui" / "music_enhancer.js").read_text(encoding="utf-8")
        self.assertIn("data?.ok === true && data?.data?.auto_fill_year === true", js_src)
        self.assertIn("catch (_) { return false; }", js_src)
        self.assertIn("if (!Number.isSafeInteger(afterId) || afterId < 0)", js_src)


if __name__ == "__main__":
    unittest.main()
