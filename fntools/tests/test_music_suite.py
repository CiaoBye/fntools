#!/usr/bin/env python3
"""飞牛音乐全栈测试：封面增强、功能拆分、专辑艺术家净化、年份与歌词刷新、自动监听。"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _helpers as H  # noqa: E402

from core import patch, store  # noqa: E402
from patches import music_artist_enhancer as mae, music_auto_refresh as mar, music_features as mf, music_lyrics_refresh as mlr  # noqa: E402
from patches._music import album_align, metadata_sync  # noqa: E402


def _setup_music_fixture(root: Path) -> tuple[Path, Path, Path]:
    db = H.make_music_db(root / "music.db")
    cover_root = root / "covers" / "artist"; cover_root.mkdir(parents=True)
    web_html = root / "web" / "index.html"; web_html.parent.mkdir(parents=True)
    web_html.write_text("<!doctype html><html><head></head><body><div id='app'></div></body></html>", encoding="utf-8")
    media_dir = root / "media" / "周杰伦"; media_dir.mkdir(parents=True)
    song_file = media_dir / "track1.mp3"; song_file.write_bytes(b"ID3-fake-audio")
    (media_dir / "artist.jpg").write_bytes(H.make_jpeg())
    (media_dir / "track1.lrc").write_text("[00:01.00]Hello world\n", encoding="utf-8")

    conn = sqlite3.connect(str(db))
    conn.executescript(f"""
        INSERT INTO artist (id, guid, name, cover_guid) VALUES (1, 'a-1', '周杰伦', NULL), (2, 'a-2', '客串歌手', NULL);
        INSERT INTO album (id, guid, name, release_year) VALUES (10, 'al-10', '范特西', 2001);
        INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES (10, 1, 0);
        INSERT INTO audio_file (id, path) VALUES (50, '{song_file}');
        INSERT INTO track (id, guid, title, album_id, audio_file_id, path, release_year, lyric_id) VALUES (100, 's-100', '爱在西元前', 10, 50, '{song_file}', 0, 1);
        INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (100, 1, 0), (100, 2, 1);
        INSERT INTO lyric (id, guid, path, content, source, type, offset) VALUES (1, 'ly-1', '{media_dir / "track1.lrc"}', '[00:01.00]Old lyric', 'local', 0, 0);
        INSERT INTO user (id, username, role, status) VALUES (1, 'admin', 'admin', 'active');
        INSERT INTO user_token (id, user_id, token, expired_at, updated_at) VALUES (1, 1, 'ValidAdminToken1234567890', datetime('now', '+1 day'), datetime('now'));
    """)
    conn.commit(); conn.close()
    return db, cover_root, web_html


class MusicFullSuiteTests(unittest.TestCase):
    def test_music_features_loader_sync_migration_and_artist_cover_import(self):
        with H.isolated_env() as root:
            db, cover_root, web_html = _setup_music_fixture(root)
            loader = patch.get(mf.LOADER_ID) or mae.MusicArtistEnhancer()
            cover = patch.get(mf.COVER_ID) or mf.MusicArtistCover()
            meta = patch.get(mf.METADATA_ID) or mf.MusicMetadataSync()
            patch._REGISTRY[mf.LOADER_ID] = loader
            patch._REGISTRY[mf.COVER_ID] = cover
            patch._REGISTRY[mf.METADATA_ID] = meta

            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "_find_cover_root", return_value=cover_root), \
                 mock.patch.object(loader, "_find_web_html", return_value=web_html):
                # 启用歌手封面 → 自动挂载网页脚本
                r1 = patch.enable(cover)
                self.assertTrue(r1.ok, r1.message)
                self.assertIn(mae.HTML_MARKER_START, web_html.read_text(encoding="utf-8"))

                # 批量导入本地 artist.jpg
                imp = loader.scan_and_import_local_covers(force=True)
                self.assertEqual(len(imp["imported"]), 1)
                self.assertEqual(loader.get_artist_stats(db)["has_cover"], 1)

                # 停用歌手封面且元数据同步未启用 → 自动卸载网页脚本
                r2 = patch.disable(cover)
                self.assertTrue(r2.ok)
                self.assertNotIn(mae.HTML_MARKER_START, web_html.read_text(encoding="utf-8"))

                # 异常传播：loader status_of 报错必须阻断 feature.apply
                with mock.patch.object(mf._patch, "status_of", side_effect=OSError("网页不可读")):
                    bad = cover.apply(patch.build_ctx(cover))
                    self.assertFalse(bad.ok)
                    self.assertIn("网页不可读", bad.message)

    def test_album_artist_align_journal_and_conflict_safe_revert(self):
        with H.isolated_env() as root:
            db, _, _ = _setup_music_fixture(root)
            res = album_align.align_album_artists(db, mae._music_write_lock)
            self.assertTrue(res["ok"])
            self.assertEqual(res["removed_artists_count"], 1)
            self.assertTrue(album_align.align_journal_status(db)[0])

            # 净化后新增的歌手在还原时必须保留
            conn = sqlite3.connect(str(db))
            conn.execute("INSERT INTO artist (id, guid, name) VALUES (99, 'a-99', '新入库歌手')")
            conn.commit(); conn.close()

            rev = album_align.revert_album_artists(db, mae._music_write_lock)
            self.assertTrue(rev["ok"])
            self.assertFalse(album_align.align_journal_status(db)[0])
            conn = sqlite3.connect(str(db))
            names = {r[0] for r in conn.execute("SELECT name FROM artist").fetchall()}
            conn.close()
            self.assertEqual(names, {"周杰伦", "客串歌手", "新入库歌手"})

    def test_metadata_year_extraction_and_lyrics_codec_guards(self):
        with H.isolated_env() as root:
            # 年份优先级 YEAR > RELEASEDATE > DATE，忽略 comment
            self.assertEqual(metadata_sync.extract_audio_year({"YEAR": "2003", "DATE": "1999"}), "2003")
            self.assertEqual(metadata_sync.extract_audio_year({"DATE": "2001-09-14", "COMMENT": "1988"}), "2001")
            self.assertEqual(metadata_sync.extract_audio_year({"COMMENT": "recorded in 1995"}), "")

            # 歌词编解码、空歌词保护与超大文件拒绝
            self.assertEqual(mlr._decode("\ufeff[00:01.00]Line\n"), b"[00:01.00]Line")
            with self.assertRaises(mlr.LyricsRefreshError):
                mlr._decode("   \n  ")
            enc = mlr._value("歌词内容")
            self.assertEqual(mlr._unvalue(enc), "歌词内容")

    def test_auto_refresh_baseline_stability_and_admin_token(self):
        with H.isolated_env() as root:
            db, _, _ = _setup_music_fixture(root)
            loader = mae.MusicArtistEnhancer()
            patch._REGISTRY[mf.LOADER_ID] = loader
            ar = mf.MusicAutoRefresh()
            with mock.patch.object(loader, "_find_music_db", return_value=db):
                self.assertEqual(ar._token(), "ValidAdminToken1234567890")
                watcher = mar.MusicFileWatcher(loader, root / "music-auto-refresh.json")
                # 首次扫描仅建基线，不触发刷新
                with mock.patch.object(loader, "refresh_metadata", return_value={"ok": True, "refreshed": 0}) as mref:
                    watcher.poll_once("ValidAdminToken1234567890")
                    mref.assert_not_called()
                self.assertEqual(watcher.status().get("baseline_count"), 1)

                # L1: 重扫描结果缓存不超过容量上限 16
                mae._invalidate_scan_cache()
                for idx in range(20):
                    loader._run_heavy_scan(("k", idx), lambda i=idx: {"idx": i})
                self.assertLessEqual(len(mae._scan_cache), 16)

                # M8: 停用超时标记 stopping=True，期间 reconcile_worker 不得重启线程
                store.set_patch_state(ar.meta.id, enabled=True)
                with mock.patch.object(ar.watcher, "stop", return_value=False), \
                     mock.patch.object(ar.watcher, "start") as m_start, \
                     mock.patch.object(mf.workers, "is_host", return_value=True):
                    res_stop = ar.revert(patch.build_ctx(ar, with_backup=False))
                    self.assertFalse(res_stop.ok)
                    self.assertTrue(store.patch_state(ar.meta.id).get("stopping"))
                    ar.reconcile_worker(patch.build_ctx(ar, with_backup=False))
                    m_start.assert_not_called()

    def test_metadata_post_payload_extracts_album_name_from_object(self):
        with H.isolated_env() as root:
            db, _, _ = _setup_music_fixture(root)
            loader = mae.MusicArtistEnhancer()
            posted: list[dict] = []
            cur_resp = {
                "track": {
                    "guid": "s-100", "title": "爱在西元前",
                    "album": {"guid": "al-10", "name": "范特西", "releaseDate": None},
                    "artists": [{"guid": "a-1", "name": "周杰伦"}], "genres": [],
                    "coverId": "track_cov", "discNo": 1, "trackNo": 1, "year": None,
                }
            }

            def fake_api(path: str, token: str, body: dict | None = None):
                if body is None:
                    return True, cur_resp
                posted.append(body)
                return True, None

            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "_music_api", side_effect=fake_api), \
                 mock.patch.object(loader, "_read_audio_year", return_value="2001"), \
                 mock.patch.object(loader, "_read_audio_tags", return_value={"title": "爱在西元前", "artist": "周杰伦", "album": "", "genre": "", "year": "2001"}), \
                 mock.patch.object(loader, "_local_lyrics_store", return_value=None):
                res_year = metadata_sync.refresh_missing_years(loader, ["s-100"], "tok")
                self.assertEqual(res_year["refreshed"], 1)
                self.assertEqual(posted[-1]["album"], "范特西")
                self.assertEqual(posted[-1]["year"], 2001)

                res_meta = metadata_sync.refresh_metadata(loader, ["s-100"], "tok")
                self.assertEqual(res_meta["refreshed"], 1)
                self.assertEqual(posted[-1]["album"], "范特西")

            self.assertIsNone(metadata_sync._track_album_name({"guid": "al-10", "name": "  "}))
            self.assertEqual(metadata_sync._track_album_name("  范特西  "), "范特西")
            self.assertIsNone(metadata_sync._track_album_name(None))

            # M1: 刷新载荷优先取最新 cur_track 的 title 与 coverGUID，不回写旧库字段
            posted.clear()
            cur_resp["track"]["title"] = "最新手动标题"
            cur_resp["track"]["coverGUID"] = "fresh_cov_guid"
            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "_music_api", side_effect=fake_api), \
                 mock.patch.object(loader, "_read_audio_tags", return_value={"title": "", "artist": "周杰伦", "album": "", "genre": "", "year": "2001"}), \
                 mock.patch.object(loader, "_local_lyrics_store", return_value=None):
                res_m1 = metadata_sync.refresh_metadata(loader, ["s-100"], "tok")
                self.assertEqual(res_m1["refreshed"], 1)
                self.assertEqual(posted[-1]["title"], "最新手动标题")
                self.assertEqual(posted[-1]["coverGUID"], "fresh_cov_guid")

            # L2: 刷新 API 拒绝非列表或非字符串元素 guids
            _, bad_str = loader._api_refresh_metadata({"guids": "s-100", "token": "tok"})
            self.assertFalse(bad_str["ok"])
            _, bad_elem = loader._api_refresh_missing_years({"guids": [{"a": 1}], "token": "tok"})
            self.assertFalse(bad_elem["ok"])

            # M9: 多存储卷封面跨卷识别与清理
            vol1, vol2 = root / "vol1-cov", root / "vol2-cov"
            vol1.mkdir(); (vol2 / "ab").mkdir(parents=True)
            cg = "ab" + "0" * 30
            (vol2 / "ab" / cg).write_bytes(H.make_png())
            found = loader._find_existing_cover([vol1, vol2], cg)
            self.assertEqual(found, vol2 / "ab" / cg)


if __name__ == "__main__":
    unittest.main()
