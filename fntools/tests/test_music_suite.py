#!/usr/bin/env python3
"""飞牛音乐全栈测试：封面增强、功能拆分、专辑艺术家净化、年份与歌词刷新、自动监听。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _helpers as H  # noqa: E402

from core import locking, patch, store  # noqa: E402
from patches import music_artist_enhancer as mae, music_auto_refresh as mar, music_features as mf, music_lyrics_refresh as mlr  # noqa: E402
from patches._music import album_align, album_cover, album_dedup, metadata_sync  # noqa: E402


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

    def test_album_artist_incremental_align_semantic_revert_and_force_close(self):
        with H.isolated_env() as root:
            db = root / "music_real.db"
            conn = sqlite3.connect(str(db))
            conn.executescript("""
                CREATE TABLE artist (id INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE, name TEXT, cover_guid TEXT, updated_at TEXT DEFAULT '2026-01-01');
                CREATE TABLE album (id INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE, name TEXT, release_date TEXT, metadata_mode INTEGER DEFAULT 1, cover_guid TEXT, updated_at TEXT DEFAULT '2026-01-01');
                CREATE TABLE album_artist (id INTEGER PRIMARY KEY AUTOINCREMENT, album_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0, created_at TEXT DEFAULT '2026-01-01', updated_at TEXT DEFAULT '2026-01-01');
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT);
                CREATE TABLE track (id INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE, title TEXT, album_id INTEGER, audio_file_id INTEGER, cover_guid TEXT, year INTEGER, is_cue INTEGER DEFAULT 0, updated_at TEXT DEFAULT '2026-01-01');
                CREATE TABLE genre (id INTEGER PRIMARY KEY, guid TEXT, name TEXT);
                CREATE TABLE track_artist (id INTEGER PRIMARY KEY AUTOINCREMENT, track_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0, created_at TEXT DEFAULT '2026-01-01', updated_at TEXT DEFAULT '2026-01-01');
                INSERT INTO artist (id, guid, name) VALUES (1, 'a-1', '主歌手'), (2, 'a-2', '客串一');
                INSERT INTO album (id, guid, name) VALUES (10, 'al-10', '专辑一');
                INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES (10, 1, 0);
                INSERT INTO audio_file (id, path) VALUES (50, '/m/1.flac'), (51, '/m/2.flac');
                INSERT INTO track (id, guid, title, album_id, audio_file_id) VALUES (100, 't-100', '歌1', 10, 50), (101, 't-101', '歌2', 10, 51);
                INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (100, 1, 0), (100, 2, 1), (101, 1, 0), (101, 2, 1);
            """)
            conn.commit(); conn.close()

            # 首次净化
            r1 = album_align.align_album_artists(db, mae._music_write_lock)
            self.assertTrue(r1["ok"])
            self.assertEqual((r1["aligned_tracks_count"], r1["removed_artists_count"]), (2, 1))

            # 新入库合唱曲目与客串歌手 → 增量再净化生效且保留首次原始快照
            conn = sqlite3.connect(str(db))
            conn.executescript("""
                INSERT INTO artist (id, guid, name) VALUES (3, 'a-3', '新客串');
                INSERT INTO audio_file (id, path) VALUES (52, '/m/3.flac');
                INSERT INTO track (id, guid, title, album_id, audio_file_id) VALUES (102, 't-102', '新歌3', 10, 52);
                INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (102, 1, 0), (102, 3, 1);
            """)
            conn.commit(); conn.close()
            self.assertTrue(album_align.needs_align(db))
            r2 = album_align.align_album_artists(db, mae._music_write_lock)
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["incremental"])
            self.assertEqual((r2["aligned_tracks_count"], r2["removed_artists_count"]), (1, 1))

            # 模拟刷新元数据重写 track_artist 自增 id/时间戳（语义未变）以及删除 track 101
            conn = sqlite3.connect(str(db))
            conn.execute("DELETE FROM track_artist WHERE track_id = 100")
            conn.execute("INSERT INTO track_artist (id, track_id, artist_id, artist_order, created_at, updated_at) VALUES (999, 100, 1, 0, '2026-12-12', '2026-12-12')")
            conn.execute("DELETE FROM track WHERE id = 101")
            conn.execute("DELETE FROM track_artist WHERE track_id = 101")
            conn.commit(); conn.close()

            # 语义还原应一次性成功并删掉 journal，不因自增 id/时间戳变动或删歌卡死
            rev = album_align.revert_album_artists(db, mae._music_write_lock)
            self.assertTrue(rev["ok"], rev)
            self.assertEqual(rev["obsolete_count"], 1)
            self.assertFalse(album_align.align_journal_status(db)[0])
            conn = sqlite3.connect(str(db))
            t100 = sorted(conn.execute("SELECT artist_id FROM track_artist WHERE track_id = 100").fetchall())
            t102 = sorted(conn.execute("SELECT artist_id FROM track_artist WHERE track_id = 102").fetchall())
            conn.close()
            self.assertEqual(t100, [(1,), (2,)])
            self.assertEqual(t102, [(1,), (3,)])

            # 外部真实修改为第三位歌手 → 非 force 报错可强关，force=True 保留现曲库并清空记录
            album_align.align_album_artists(db, mae._music_write_lock)
            conn = sqlite3.connect(str(db))
            conn.execute("INSERT INTO artist (id, guid, name) VALUES (88, 'a-88', '手动改歌手')")
            conn.execute("UPDATE track_artist SET artist_id = 88 WHERE track_id = 100")
            conn.commit(); conn.close()
            rev_blocked = album_align.revert_album_artists(db, mae._music_write_lock, force=False)
            self.assertFalse(rev_blocked["ok"])
            self.assertTrue(rev_blocked["can_force"])
            self.assertGreater(rev_blocked["pending_count"], 0)

            rev_force = album_align.revert_album_artists(db, mae._music_write_lock, force=True)
            self.assertTrue(rev_force["ok"])
            self.assertGreater(rev_force["abandoned_count"], 0)
            self.assertFalse(album_align.align_journal_status(db)[0])
            conn = sqlite3.connect(str(db))
            self.assertEqual(conn.execute("SELECT artist_id FROM track_artist WHERE track_id = 100").fetchall(), [(88,)])
            conn.close()

            # can_write 返回 False 时锁内直接取消写入，不重建 _fntools_align_journal
            r_cancel = album_align.align_album_artists(db, mae._music_write_lock, can_write=lambda: False)
            self.assertFalse(r_cancel["ok"])
            self.assertTrue(r_cancel.get("cancelled"))
            self.assertFalse(album_align.align_journal_status(db)[0])

            # 净化开启时 refresh_metadata 保留专辑艺术家，不把客串写回库里
            store.set_patch_state(mf.ALIGN_ID, enabled=True)
            loader = mae.MusicArtistEnhancer()
            posted = []
            def fake_api(path, token, body=None):
                if body is None:
                    return True, {"track": {"guid": "t-100", "title": "歌1", "album": {"name": "专辑一"},
                                            "artists": [{"guid": "a-1", "name": "主歌手"}], "genres": [], "year": None}}
                posted.append(body)
                return True, None
            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "_music_api", side_effect=fake_api), \
                 mock.patch.object(loader, "_read_audio_tags", return_value={"title": "歌1", "artist": "主歌手 / 客串一", "album": "专辑一", "genre": "", "year": "2020"}), \
                 mock.patch.object(loader, "_local_lyrics_store", return_value=None):
                res_m = metadata_sync.refresh_metadata(loader, ["t-100"], "tok")
                self.assertEqual(res_m["refreshed"], 1)
                self.assertEqual(posted[-1]["artistGUIDs"], ["a-1"])
                self.assertEqual(res_m["missing_names"], [])

    def test_album_dedup_merge_backfill_zombies_and_preserve_listening_data(self):
        with H.isolated_env() as root:
            db = root / "music_dedup.db"
            conn = sqlite3.connect(str(db))
            conn.executescript("""
                CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT);
                CREATE TABLE album (id INTEGER PRIMARY KEY, guid TEXT, name TEXT, release_date TEXT, cover_guid TEXT, total_track INTEGER, metadata_mode INTEGER DEFAULT 1, updated_at TEXT);
                CREATE TABLE album_artist (id INTEGER PRIMARY KEY AUTOINCREMENT, album_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0);
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT, album_id INTEGER, audio_file_id INTEGER, shared_library_id INTEGER DEFAULT 1,
                                    year INTEGER, is_cue INTEGER DEFAULT 0, is_audio_file_deleted INTEGER DEFAULT 0, is_admin_deleted INTEGER DEFAULT 0, updated_at TEXT);
                CREATE TABLE track_artist (track_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0);
                CREATE TABLE play_history (user_id INTEGER, track_id INTEGER, play_count INTEGER);
                CREATE TABLE favorite_track (user_id INTEGER, track_id INTEGER);
                CREATE TABLE playlist_track (playlist_id INTEGER, track_id INTEGER);

                INSERT INTO artist VALUES (1, 'ar-1', '歌手甲');
                -- 3 张同名分裂专辑：#1 无日期无封面，#2 2020 有封面，#3 2020-07-22 无封面
                INSERT INTO album VALUES
                    (1, 'al-1', '同名专', NULL, NULL, 1, 1, '2026-01-01'),
                    (2, 'al-2', '同名专', '2020', 'cov-ok', 1, 1, '2026-01-01'),
                    (3, 'al-3', '同名专', '2020-07-22', NULL, 1, 1, '2026-01-01'),
                    -- #4 0曲目僵尸，#5 仅软删除曲目（不得删），#6 待回填历史老专，#7 日期冲突老专
                    (4, 'al-4', '空僵尸专', NULL, NULL, 0, 1, '2026-01-01'),
                    (5, 'al-5', '软删保留专', NULL, NULL, 0, 1, '2026-01-01'),
                    (6, 'al-6', '历史老专', NULL, NULL, 1, 1, '2026-01-01'),
                    (7, 'al-7', '日期冲突专', NULL, NULL, 2, 1, '2026-01-01');
                INSERT INTO album_artist (album_id, artist_id) VALUES (1, 1), (2, 1), (3, 1), (4, 1), (5, 1), (6, 1), (7, 1);
                INSERT INTO audio_file VALUES
                    (1, '/m/s1.flac'), (2, '/m/s2.flac'), (3, '/m/s3.flac'),
                    (5, '/m/soft.flac'), (6, '/m/old.flac'), (7, '/m/c1.flac'), (8, '/m/c2.flac');
                INSERT INTO track VALUES
                    (10, 'tr-10', '曲1', 1, 1, 1, 2020, 0, 0, 0, '2026-01-01'),
                    (11, 'tr-11', '曲2', 2, 2, 1, 2020, 0, 0, 0, '2026-01-01'),
                    (12, 'tr-12', '曲3', 3, 3, 1, 2020, 0, 0, 0, '2026-01-01'),
                    (15, 'tr-15', '已软删', 5, 5, 1, 2020, 0, 1, 0, '2026-01-01'),
                    (16, 'tr-16', '老歌', 6, 6, 1, 2019, 0, 0, 0, '2026-01-01'),
                    (17, 'tr-17', '冲突1', 7, 7, 1, 2018, 0, 0, 0, '2026-01-01'),
                    (18, 'tr-18', '冲突2', 7, 8, 1, 2019, 0, 0, 0, '2026-01-01');
                INSERT INTO play_history VALUES (1, 10, 5), (1, 11, 3), (1, 12, 8);
                INSERT INTO favorite_track VALUES (1, 10), (1, 12);
                INSERT INTO playlist_track VALUES (9, 10), (9, 11);
            """)
            conn.commit(); conn.close()

            fake_tags = {"/m/old.flac": {"DATE": "2019-05-01"}, "/m/c1.flac": {"YEAR": "2018"}, "/m/c2.flac": {"YEAR": "2019"}}
            def fake_ffprobe(cmd, **kw):
                tags = fake_tags.get(cmd[-1], {})
                return mock.Mock(returncode=0, stdout=json.dumps({"format": {"tags": tags}}))

            self.assertTrue(album_dedup.has_album_dedup_work(db))
            plan = album_dedup.plan_album_maintenance(db, include_backfill=True, runner=fake_ffprobe)
            self.assertEqual(plan["summary"]["duplicate_groups"], 1)
            self.assertEqual(plan["summary"]["zombies"], 1)
            self.assertEqual(plan["summary"]["backfill_albums"], 1)
            self.assertEqual(plan["summary"]["backfill_conflicts"], 1)

            rebuilt = []
            fake_svc = mock.Mock()
            fake_svc._music_api.side_effect = lambda p, tok, b=None: (rebuilt.append((p, tok)), (True, None))[1]
            res = album_dedup.apply_album_maintenance(db, mae._music_write_lock, service=fake_svc, token="adm-tok",
                                                      merge_duplicates=True, clean_zombies=True, backfill_dates=True, runner=fake_ffprobe)
            self.assertTrue(res["ok"])
            self.assertEqual((res["merged_groups"], res["dropped_albums"], res["cleaned_zombies"], res["backfilled_albums"]), (1, 2, 1, 1))
            self.assertTrue(res["index_rebuilt"])
            self.assertEqual(rebuilt, [("/search/index/rebuild", "adm-tok")])

            conn = sqlite3.connect(str(db))
            # 3 张同名专合并到带封面的 #2，日期升级为 2020-07-22，3 首曲目都在 #2
            kept = conn.execute("SELECT id, release_date, cover_guid, total_track FROM album WHERE name = '同名专'").fetchall()
            self.assertEqual(kept, [(2, "2020-07-22", "cov-ok", 3)])
            self.assertEqual({r[0] for r in conn.execute("SELECT album_id FROM track WHERE id IN (10, 11, 12)").fetchall()}, {2})
            # 僵尸 #4 已删，软删专 #5 完好保留，历史老专 #6 回填 2019-05-01，冲突专 #7 保持 NULL
            self.assertIsNone(conn.execute("SELECT 1 FROM album WHERE id = 4").fetchone())
            self.assertIsNotNone(conn.execute("SELECT 1 FROM album WHERE id = 5").fetchone())
            self.assertEqual(conn.execute("SELECT release_date FROM album WHERE id = 6").fetchone()[0], "2019-05-01")
            self.assertIsNone(conn.execute("SELECT release_date FROM album WHERE id = 7").fetchone()[0])
            # 听歌数据 100% 不变
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM play_history").fetchone()[0], 3)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM favorite_track").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM playlist_track").fetchone()[0], 2)
            conn.close()
            self.assertFalse(album_dedup.has_album_dedup_work(db))

            # 验证自动刷新巡检兜底：FLAC 原生重扫清空 year 后自动触发 refresh_missing_years + 自动合并新分裂专辑
            audio_dir = root / "watch_audio"; audio_dir.mkdir()
            song = audio_dir / "s1.flac"; song.write_bytes(b"fLaC-fake")
            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE audio_file SET path = ? WHERE id = 1", (str(song),))
            conn.execute("DELETE FROM track WHERE id != 10")
            conn.execute("INSERT INTO album VALUES (99, 'al-99', '空僵尸2', NULL, NULL, 0, 1, '2026-01-01')")
            conn.commit(); conn.close()

            loader = mae.MusicArtistEnhancer()
            watcher = mar.MusicFileWatcher(loader, root / "watch-state.json")
            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "refresh_missing_years", return_value={"refreshed": 1}) as m_yr, \
                 mock.patch.object(loader, "_music_api", return_value=(True, None)):
                watcher.poll_once("adm-tok")
                m_yr.assert_not_called()
                # 首轮末尾自动清掉空僵尸 #99
                conn = sqlite3.connect(str(db))
                self.assertIsNone(conn.execute("SELECT 1 FROM album WHERE id = 99").fetchone())
                # 模拟飞牛原生重扫把 track #10 的 year 刷回 NULL（文件签名未变）
                conn.execute("UPDATE track SET year = NULL WHERE id = 10")
                conn.commit(); conn.close()
                watcher.poll_once("adm-tok")
                m_yr.assert_called_once_with(["tr-10"], "adm-tok")

    def test_multi_artist_separators_and_exact_name_preservation(self):
        with H.isolated_env() as root:
            db = H.make_music_db(root / "music_sep.db")
            alb_dir = root / "media" / "专辑"; alb_dir.mkdir(parents=True)
            f1 = alb_dir / "01.flac"; f1.write_bytes(b"fLaC-1")
            f2 = alb_dir / "02.mp3"; f2.write_bytes(b"ID3-2")
            conn = sqlite3.connect(str(db))
            conn.executescript(f"""
                CREATE TABLE track_genre (track_id INTEGER, genre_id INTEGER);
                INSERT INTO artist (id, guid, name) VALUES
                    (1, 'a-1', '五条人'), (2, 'a-2', '左小诅咒'), (3, 'a-3', 'AC/DC');
                INSERT INTO genre (id, guid, name) VALUES (1, 'g-1', '民谣'), (2, 'g-2', '摇滚');
                INSERT INTO album (id, guid, name, release_year) VALUES (10, 'al-10', '合作辑', 2023);
                INSERT INTO audio_file (id, path) VALUES (50, '{f1}'), (51, '{f2}');
                INSERT INTO track (id, guid, title, album_id, audio_file_id, path, year, is_cue)
                    VALUES (100, 't-100', '歌1', 10, 50, '{f1}', 2023, 0),
                           (101, 't-101', '歌2', 10, 51, '{f2}', 2023, 0);
                INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (100, 1, 0), (100, 2, 1), (101, 3, 0);
                INSERT INTO track_genre (track_id, genre_id) VALUES (100, 1), (100, 2), (101, 2);
            """)
            conn.commit(); conn.close()

            # 兼容 FLAC 多值拼接 `;`、非 FLAC `; `、历史 `；` 与 `/`
            self.assertEqual(metadata_sync.split_names("五条人;左小诅咒"), ["五条人", "左小诅咒"])
            self.assertEqual(metadata_sync.split_names("五条人; 左小诅咒"), ["五条人", "左小诅咒"])
            self.assertEqual(metadata_sync.split_names("五条人；左小诅咒"), ["五条人", "左小诅咒"])
            self.assertEqual(metadata_sync.split_names("五条人 / 左小诅咒"), ["五条人", "左小诅咒"])
            self.assertTrue(metadata_sync.same_names(["五条人", "左小诅咒"], "五条人;左小诅咒"))
            self.assertTrue(metadata_sync.same_names(["五条人", "左小诅咒"], "左小诅咒; 五条人; 五条人"))
            self.assertTrue(metadata_sync.same_names(["AC/DC"], "AC/DC", known_names={"ac/dc"}))

            loader = mae.MusicArtistEnhancer()
            posted = []
            def fake_api(path, token, body=None):
                if body is None:
                    return True, {"track": {"guid": path.split("guid=")[-1], "title": "歌", "album": {"name": "合作辑"},
                                            "artists": [], "genres": [], "year": 2023}}
                posted.append(body)
                return True, None
            tags_by_path = {
                str(f1): {"title": "歌1", "artist": "五条人;左小诅咒", "album": "合作辑", "genre": "民谣; 摇滚", "year": "2023"},
                str(f2): {"title": "歌2", "artist": "AC/DC", "album": "合作辑", "genre": "摇滚", "year": "2023"},
            }
            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "_music_api", side_effect=fake_api), \
                 mock.patch.object(loader, "_read_audio_tags", side_effect=lambda p: tags_by_path[p]), \
                 mock.patch.object(loader, "_local_lyrics_store", return_value=None), \
                 mock.patch("patches._music.metadata_sync.shutil.which", return_value="/usr/bin/ffprobe"):
                drift = metadata_sync.scan_metadata_drift(loader, full=True)
                self.assertEqual(drift["drifted"], 0, drift)
                res = metadata_sync.refresh_metadata(loader, ["t-100", "t-101"], "tok")
                self.assertEqual(res["refreshed"], 2)
                self.assertEqual(res["missing_names"], [])
                self.assertEqual(posted[0]["artistGUIDs"], ["a-1", "a-2"])
                self.assertEqual(posted[0]["genreGUIDs"], ["g-1", "g-2"])
                self.assertEqual(posted[1]["artistGUIDs"], ["a-3"])

    def test_watcher_skips_synced_db_coalesces_dir_and_heals_empty_sidecar(self):
        with H.isolated_env() as root:
            db = H.make_music_db(root / "music_watch.db")
            lyric_root = root / "lyric-sqlite"; lyric_root.mkdir()
            alb_dir = root / "media" / "专辑"; alb_dir.mkdir(parents=True)
            f1 = alb_dir / "01.flac"; f1.write_bytes(b"fLaC-1")
            f2 = alb_dir / "02.flac"; f2.write_bytes(b"fLaC-2")
            f_del = alb_dir / "99.flac"; f_del.write_bytes(b"fLaC-del")
            lrc1 = alb_dir / "01.lrc"; lrc1.write_text("\n[00:01.00]Hello\n", encoding="utf-8")
            lrc_empty = alb_dir / "02.lrc"; lrc_empty.write_bytes(b"")

            shard = lyric_root / "lyric-00.db"
            sc = sqlite3.connect(str(shard))
            sc.execute("CREATE TABLE lyric_content (guid TEXT PRIMARY KEY, content BLOB, created_at DATETIME)")
            sc.execute("INSERT INTO lyric_content VALUES (?, ?, '2026-01-01')", ("0" * 32, "\n[00:01.00]Hello\n".encode("utf-8")))
            sc.commit(); sc.close()

            conn = sqlite3.connect(str(db))
            conn.executescript(f"""
                ALTER TABLE track ADD COLUMN is_audio_file_deleted INTEGER DEFAULT 0;
                ALTER TABLE track ADD COLUMN is_admin_deleted INTEGER DEFAULT 0;
                DROP TABLE lyric;
                CREATE TABLE lyric (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT, track_id INTEGER, source INTEGER,
                    stored_guid TEXT, created_at DATETIME, updated_at DATETIME, path TEXT
                );
                INSERT INTO artist (id, guid, name) VALUES (1, 'a-1', '五条人');
                INSERT INTO album (id, guid, name, release_year) VALUES (10, 'al-10', '梦幻丽莎发廊', 2016);
                INSERT INTO audio_file (id, path) VALUES (50, '{f1}'), (51, '{f2}'), (52, '{f_del}');
                INSERT INTO track (id, guid, title, album_id, audio_file_id, path, year, is_cue, is_audio_file_deleted)
                    VALUES (100, 't-100', '歌1', 10, 50, '{f1}', 2016, 0, 0),
                           (101, 't-101', '歌2', 10, 51, '{f2}', 2016, 0, 0),
                           (102, 't-102', '已软删', 10, 52, '{f_del}', 2016, 0, 1);
                INSERT INTO track_artist (track_id, artist_id) VALUES (100, 1), (101, 1);
                INSERT INTO lyric (id, guid, track_id, source, stored_guid, created_at, updated_at, path)
                    VALUES (1, 'ly-1', 100, 2, '{"0" * 32}', '2026-01-01', '2026-01-01', '{lrc1}');
            """)
            conn.commit(); conn.close()
            f_del.unlink()  # 软删曲目在磁盘已不存在，不得计入 missing_files

            loader = mae.MusicArtistEnhancer()
            lstore = mlr.LocalLyricsStore(db, lyric_root, root / "lyric-bak")
            # 首尾空白 1 字节等价歌词不触发伪变更
            self.assertEqual(lstore.inspect("t-100", str(f1), None)["changes"], [])

            now_t = [1000.0]
            watcher = mar.MusicFileWatcher(loader, root / "watch.json", stable_seconds=5, clock=lambda: now_t[0])
            tags = {
                str(f1): {"title": "歌1", "artist": "五条人", "album": "梦幻丽莎发廊", "genre": "", "year": "2016"},
                str(f2): {"title": "歌2", "artist": "五条人", "album": "梦幻丽莎发廊", "genre": "", "year": "2016"},
            }
            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "_local_lyrics_store", return_value=lstore), \
                 mock.patch.object(loader, "_read_audio_tags", side_effect=lambda p: tags[p]), \
                 mock.patch.object(loader, "refresh_metadata", return_value={"items": [], "refreshed": 0}) as m_ref:
                st0 = watcher.poll_once("tok")
                self.assertEqual(st0["baseline_count"], 2)
                self.assertEqual(st0["missing_files"], 0)

                # 模拟 Cratelist 写盘 + 删除 0 字节空 .lrc，且飞牛原生已同步入库（DB 已与磁盘一致）
                now_t[0] += 10.0
                f1.write_bytes(b"fLaC-1-reencoded")
                lrc_empty.unlink()
                watcher.poll_once("tok")
                now_t[0] += 10.0
                st1 = watcher.poll_once("tok")
                m_ref.assert_not_called()
                self.assertEqual(st1["error"], "")

                # 模拟仅 f1 有真实标题差异，且同目录 f2 在下一轮才变稳：f1 应等 f2 一起合并批量刷新
                now_t[0] += 10.0
                f1.write_bytes(b"fLaC-1-v2")
                tags[str(f1)]["title"] = "歌1-新版"
                watcher.poll_once("tok")  # f1 obs=1
                now_t[0] += 10.0
                f2.write_bytes(b"fLaC-2-v2")
                tags[str(f2)]["title"] = "歌2-新版"
                watcher.poll_once("tok")  # f1 obs=2，但同目录 f2 刚 obs=1 -> 同目录合并暂缓
                m_ref.assert_not_called()

                now_t[0] += 10.0
                m_ref.return_value = {"items": [{"guid": "t-100"}, {"guid": "t-101"}], "refreshed": 2, "metadata_refreshed": 2, "lyrics_updated": 0}
                st2 = watcher.poll_once("tok")
                m_ref.assert_called_once_with(["t-100", "t-101"], "tok")
                self.assertEqual(st2["last_result"]["refreshed"], 2)

                # 已入库的非空外置歌词被移除时仍必须拦截并告警保护
                now_t[0] += 10.0
                lrc1.unlink()
                st3 = watcher.poll_once("tok")
                self.assertIn("外置歌词已移除或改名", st3["error"])

    def test_year_review_collector_report_and_cover_security(self) -> None:
        """年度听歌总结：覆盖 L0 示例预览、L1 原生降级、L2 增量/窗口/重置、封面安全代理与纯音乐输出契约。"""
        import os
        import tempfile
        from patches._music import year_review_report as yrr, year_review_store as yrs
        from patches import music_year_review as myr

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "music.db"
            cov_root = root / "cover"
            guid = "ab12cd34ef567890"
            ar_guid = "cd34ef56ab127890"
            alb_dir = cov_root / "album" / guid[:2]
            ar_dir = cov_root / "artist" / ar_guid[:2]
            alb_dir.mkdir(parents=True); ar_dir.mkdir(parents=True)
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            (alb_dir / f"{guid}_w600.jpg").write_bytes(png_bytes)
            (ar_dir / ar_guid).write_bytes(png_bytes)
            (alb_dir / "bad_guid_123456.jpg").write_bytes(b"not-an-image-at-all")
            link_target = root / "secret.png"
            link_target.write_bytes(png_bytes)
            os.symlink(link_target, alb_dir / "sym1234567890_w600.jpg")

            conn = sqlite3.connect(str(db))
            conn.executescript(f"""
                CREATE TABLE user (id INTEGER PRIMARY KEY, name TEXT, role TEXT, status TEXT);
                CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT, cover_guid TEXT);
                CREATE TABLE album (id INTEGER PRIMARY KEY, guid TEXT, name TEXT, cover_guid TEXT, release_date TEXT);
                CREATE TABLE album_artist (album_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0);
                CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT, album_id INTEGER, cover_guid TEXT, year INTEGER, duration_ms INTEGER);
                CREATE TABLE track_artist (id INTEGER PRIMARY KEY, track_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0);
                CREATE TABLE genre (id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE track_genre (id INTEGER PRIMARY KEY, track_id INTEGER, genre_id INTEGER);
                CREATE TABLE play_history (id INTEGER PRIMARY KEY, user_id INTEGER, track_id INTEGER, play_count INTEGER, created_at TEXT, updated_at TEXT);
                INSERT INTO user VALUES (1, 'Ayuan', 'admin', 'active'), (2, 'Guest', 'user', NULL);
                INSERT INTO artist VALUES (1, 'ar-1', 'Pink Floyd', '{ar_guid}'), (2, 'ar-2', '万能青年旅店', NULL);
                INSERT INTO album VALUES (10, 'al-10', 'The Dark Side of the Moon', '{guid}', '1973-03-01'), (20, 'al-20', '冀西南林路行', NULL, '2020-12-22');
                INSERT INTO album_artist VALUES (10, 1, 0), (20, 2, 0);
                INSERT INTO track VALUES (100, 'tr-100', 'Time', 10, NULL, 1973, 413000), (200, 'tr-200', '采石', 20, NULL, 2020, 420000);
                INSERT INTO track_artist VALUES (1, 100, 1, 0), (2, 200, 2, 0);
                INSERT INTO genre VALUES (1, '摇滚'), (2, '前卫摇滚');
                INSERT INTO track_genre VALUES (1, 100, 2), (2, 200, 1);
            """)
            conn.commit(); conn.close()

            ev_store = yrs.YearReviewEventStore(root / "events.db")

            # 1. 空播放历史 -> L0 示例预览自动借用真实曲库专辑与歌手头像，且不含无损/采样率等硬件键
            with mock.patch.object(yrr, "discover_cover_base_roots", return_value=[cov_root]):
                r0 = yrr.build_year_review_report(db, ev_store, year=2026)
                self.assertTrue(r0["ok"] and r0["is_sample"] and r0["data_level"] == "L0")
                self.assertEqual(r0["user_name"], "全部用户")
                self.assertEqual(r0["top_albums"][0]["name"], "The Dark Side of the Moon")
                self.assertIn(f"kind=album&guid={guid}", r0["top_albums"][0]["cover_url"])
                self.assertIn(f"kind=artist&guid={ar_guid}", r0["top_artists"][0]["cover_url"])
                r_guest = yrr.build_year_review_report(db, ev_store, year=2026, user_id=2)
                self.assertTrue(r_guest["ok"] and r_guest["is_sample"] and r_guest["user_name"] == "Guest")
            self.assertNotIn("hires", json.dumps(r0, ensure_ascii=False).lower())

            # 2. 原生 play_history 有数据但未采集 -> L1 原生累计
            conn = sqlite3.connect(str(db))
            conn.execute("INSERT INTO play_history VALUES (1, 1, 100, 5, '2026-01-10 20:00:00+08:00', '2026-02-10 23:15:00+08:00')")
            conn.commit(); conn.close()
            r1 = yrr.build_year_review_report(db, ev_store, year=2026)
            self.assertFalse(r1["is_sample"])
            self.assertEqual(r1["data_level"], "L1")
            self.assertEqual(r1["summary"]["total_plays"], 5)

            # 3. 首次采集只建立基线（不造假今天播放）
            c0 = ev_store.collect_once(db)
            self.assertTrue(c0["baseline_init"])
            self.assertEqual(c0["added_plays"], 0)

            # 4. 单次精确增量 (+1) 与批量增量 (+3 拆分为 1 exact + 2 window)
            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE play_history SET play_count=6, updated_at='2026-11-14 02:47:12.123456789+08:00' WHERE id=1")
            conn.execute("INSERT INTO play_history VALUES (2, 1, 200, 3, '2026-11-15 22:10:00+08:00', '2026-11-15 22:30:00+08:00')")
            conn.commit(); conn.close()
            c1 = ev_store.collect_once(db)
            self.assertEqual(c1["added_plays"], 4)
            self.assertEqual(c1["added_events"], 3)

            r2 = yrr.build_year_review_report(db, ev_store, year=2026)
            self.assertEqual(r2["data_level"], "L2")
            self.assertEqual(r2["summary"]["total_plays"], 9)  # 5 历史累计 + 4 新增增量，无损合并且不双算
            self.assertEqual(r2["summary"]["latest_night"]["time"], "02:47")
            self.assertEqual(r2["top_tracks"][0]["title"], "Time")

            # 5. 清空历史（负增量）仅重置基线，不产生负事件
            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE play_history SET play_count=1 WHERE id=2")
            conn.commit(); conn.close()
            c2 = ev_store.collect_once(db)
            self.assertEqual(c2["added_plays"], 0)
            self.assertEqual(c2["resets"], 1)

            # 6. 同源封面读取安全校验：合法返回、路径穿越/非法 kind/非图片/符号链接一律拒绝
            ok_cov = yrr.read_music_cover([cov_root], "album", guid)
            self.assertIsNotNone(ok_cov)
            self.assertEqual(ok_cov[1], "image/png")
            self.assertIsNone(yrr.read_music_cover([cov_root], "album", "../secret"))
            self.assertIsNone(yrr.read_music_cover([cov_root], "other", guid))
            self.assertIsNone(yrr.read_music_cover([cov_root], "album", "bad_guid_123456"))
            self.assertIsNone(yrr.read_music_cover([cov_root], "album", "sym1234567890"))

            # 7. Patch 自定义接口基本契约
            patch_obj = myr.MusicYearReview()
            with mock.patch.object(myr, "_find_music_db", return_value=db), \
                 mock.patch.object(myr._env, "DATA_ROOT", root):
                code, rep = patch_obj.handle_request("GET", "/report", {"year": "2026", "sample": "1"})
                self.assertEqual(code, 200)
                self.assertTrue(rep["ok"] and rep["is_sample"])
                code2, rst = patch_obj.handle_request("POST", "/reset", {})
                self.assertEqual(code2, 200)
                self.assertTrue(rst["ok"])

            # 8. 年度总结只读报告与封面接口默认免密直开（写操作仍受鉴权保护）
            import server as _srv
            self.assertIn("/api/patch-custom/music-year-review/report", _srv.Handler.PUBLIC_GET_API_PATHS)
            self.assertIn("/api/music-cover", _srv.Handler.PUBLIC_GET_API_PATHS)
            self.assertNotIn("/api/patch-custom/music-year-review/reset", _srv.Handler.PUBLIC_API_PATHS)

    def test_year_review_reconcile_worker_no_deadlock_on_unchanged_stamp(self) -> None:
        """Issue #2 回归：music.db 未变更且超过轮询间隔时，reconcile_worker 与 check 不得发生锁重入自死锁。"""
        import tempfile
        import threading
        from core.patch import PatchContext
        from patches import music_year_review as myr

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "music.db"
            conn = sqlite3.connect(str(db))
            conn.executescript("""
                CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT, album_id INTEGER, cover_guid TEXT, year INTEGER, duration_ms INTEGER);
                CREATE TABLE play_history (id INTEGER PRIMARY KEY, user_id INTEGER, track_id INTEGER, play_count INTEGER, created_at TEXT, updated_at TEXT);
                INSERT INTO track VALUES (1, 'tr-1', 'Song', 0, NULL, 2026, 200000);
                INSERT INTO play_history VALUES (1, 1, 1, 2, '2026-12-01 10:00:00+08:00', '2026-12-01 10:05:00+08:00');
            """)
            conn.commit(); conn.close()

            patch_obj = myr.MusicYearReview()
            ctx = PatchContext(dry_run=False, force=False)
            now_box = [100.0]
            errs: list[BaseException] = []

            def _run_with_timeout(fn, timeout: float = 2.0):
                t = threading.Thread(target=lambda: _capture(fn), daemon=True)
                t.start()
                t.join(timeout)
                self.assertFalse(t.is_alive(), "reconcile_worker/check 发生锁死或超时阻塞")
                if errs:
                    raise errs.pop(0)

            def _capture(fn):
                try:
                    fn()
                except BaseException as exc:
                    errs.append(exc)

            with mock.patch.object(myr, "_find_music_db", return_value=db), \
                 mock.patch.object(myr._env, "DATA_ROOT", root), \
                 mock.patch.object(myr.workers, "is_host", return_value=True), \
                 mock.patch.object(myr._store, "patch_state", return_value={"enabled": True, "stopping": False}), \
                 mock.patch.object(myr.time, "monotonic", side_effect=lambda: now_box[0]):
                res = patch_obj.apply(ctx)
                self.assertTrue(res.ok)

                # 超过 _MIN_POLL_GAP (25s) 且库文件指纹未变：过去此处会自死锁并卡死后续 check()
                now_box[0] += myr._MIN_POLL_GAP + 5.0
                _run_with_timeout(lambda: patch_obj.reconcile_worker(ctx))
                status_box: list[object] = []
                _run_with_timeout(lambda: status_box.append(patch_obj.check(ctx)))
                self.assertTrue(status_box and status_box[0].available and status_box[0].enabled)

                # 再推进一个轮询间隔验证不会误触发重复阻塞或跳过失败
                now_box[0] += myr._MIN_POLL_GAP + 5.0
                _run_with_timeout(lambda: patch_obj.reconcile_worker(ctx))

    def test_background_health_check_skips_local_music_dir_scan(self):
        import threading
        import server_lifecycle as sl

        with H.isolated_env() as root:
            db, cover_root, web_html = _setup_music_fixture(root)
            loader = patch.get(mf.LOADER_ID) or mae.MusicArtistEnhancer()
            cover = patch.get(mf.COVER_ID) or mf.MusicArtistCover()
            patch._REGISTRY[mf.LOADER_ID] = loader
            patch._REGISTRY[mf.COVER_ID] = cover

            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "_find_cover_root", return_value=cover_root), \
                 mock.patch.object(loader, "_find_web_html", return_value=web_html):
                self.assertTrue(patch.enable(cover).ok)

                # 1) 交互查询（默认 background=False）仍返回本地封面统计
                ui_st = patch.status_of(cover)
                self.assertEqual(ui_st.details["stats"]["has_local"], 1)

                # 2) 后台健康巡检（background=True 及 _check_enabled_patches）绝不触碰音乐目录 / artist.jpg
                with mock.patch.object(mae, "is_valid_image_file", side_effect=AssertionError("后台巡检不得读取机械盘本地封面")), \
                     mock.patch.object(mae.MusicArtistEnhancer, "_match_artist_dir", side_effect=AssertionError("后台巡检不得扫描音乐目录")):
                    bg_st = patch.status_of(cover, background=True)
                    self.assertTrue(bg_st.available and bg_st.enabled and bg_st.healthy)
                    self.assertEqual(bg_st.details["stats"]["total"], 2)
                    sl._check_enabled_patches(threading.Event())

                # 3) is_valid_image_file 在无 O_NOATIME 权限时可安全回退
                art_jpg = next(root.rglob("artist.jpg"))
                real_open = mae.os.open
                called = []
                def _deny_noatime(path, flags, *a, **kw):
                    called.append(flags)
                    if (na := getattr(mae.os, "O_NOATIME", 0)) and (flags & na):
                        raise PermissionError("noatime denied")
                    return real_open(path, flags, *a, **kw)
                with mock.patch.object(mae.os, "open", side_effect=_deny_noatime):
                    self.assertTrue(mae.is_valid_image_file(art_jpg))
                self.assertTrue(called)

    def test_album_cover_import_safety_shared_dir_optin_and_cancellation(self):
        with H.isolated_env() as root:
            db = H.make_music_db(root / "music_alb.db")
            artist_root = root / "cover" / "artist"; artist_root.mkdir(parents=True)
            # 故意不预建 cover/album，验证首用自动建目录
            album_root = root / "cover" / "album"
            web_html = root / "web" / "index.html"; web_html.parent.mkdir(parents=True)
            web_html.write_text("<!doctype html><html><head></head><body></body></html>", encoding="utf-8")

            def _jpeg(tag: bytes) -> bytes:
                return H.make_jpeg()[:-2] + tag + b"\xff\xd9"

            # 专辑 1：Cover.jpg（2024 mtime）优先于 folder.jpg 覆盖内嵌，且保护被 track 引用的旧封面不删
            dir1 = root / "media" / "许嵩" / "单曲合辑"; dir1.mkdir(parents=True)
            s1 = dir1 / "01.flac"; s1.write_bytes(b"fLaC-1")
            jpg_local = _jpeg(b"local-cover")
            local_cov = dir1 / "Cover.jpg"; local_cov.write_bytes(jpg_local)
            os.utime(local_cov, (1726963200, 1726963200))
            (dir1 / "folder.jpg").write_bytes(_jpeg(b"folder-fallback"))
            old_shared_guid = "aa" + "1" * 30
            old_shared_file = album_root / old_shared_guid[:2] / old_shared_guid
            old_shared_file.parent.mkdir(parents=True, exist_ok=True)
            old_shared_file.write_bytes(_jpeg(b"old-embed-shared"))

            # 专辑 2：只有 Folder.PNG，旧封面未被任何 track 引用 → 更新后应自动清理旧封面与缩略图
            dir2 = root / "media" / "歌手B" / "专辑2"; dir2.mkdir(parents=True)
            s2 = dir2 / "01.mp3"; s2.write_bytes(b"ID3-2")
            (dir2 / "Folder.PNG").write_bytes(H.make_png())
            old_orphan_guid = "bb" + "2" * 30
            old_orphan_file = album_root / old_orphan_guid[:2] / old_orphan_guid
            old_orphan_thumb = album_root / old_orphan_guid[:2] / f"{old_orphan_guid}_w600.jpg"
            old_orphan_file.parent.mkdir(parents=True, exist_ok=True)
            old_orphan_file.write_bytes(_jpeg(b"old-orphan"))
            old_orphan_thumb.write_bytes(_jpeg(b"old-thumb"))

            # 专辑 3：单专辑跨双碟目录且封面内容不同 → 冲突跳过
            dir3a = root / "media" / "合辑" / "Disc1"; dir3a.mkdir(parents=True)
            dir3b = root / "media" / "合辑" / "Disc2"; dir3b.mkdir(parents=True)
            s3a = dir3a / "01.flac"; s3a.write_bytes(b"fLaC-3a")
            s3b = dir3b / "02.flac"; s3b.write_bytes(b"fLaC-3b")
            (dir3a / "cover.jpg").write_bytes(_jpeg(b"disc1"))
            (dir3b / "COVER.JPG").write_bytes(_jpeg(b"disc2"))

            # 专辑 4：歌手目录仅有 cover.jpg → 歌手封面不误读，但独占专辑正常导入
            art_only_dir = root / "media" / "纯专辑歌手"; art_only_dir.mkdir(parents=True)
            s4 = art_only_dir / "track.flac"; s4.write_bytes(b"fLaC-4")
            (art_only_dir / "cover.jpg").write_bytes(_jpeg(b"artist-only-album"))

            # 专辑 5 & 6：多专辑共享同一「单曲杂锦」目录，目录内有 cover.jpg → 必须全部跳过防误覆盖
            shared_dir = root / "media" / "华语单曲"; shared_dir.mkdir(parents=True)
            s5 = shared_dir / "song5.flac"; s5.write_bytes(b"fLaC-5")
            s6 = shared_dir / "song6.flac"; s6.write_bytes(b"fLaC-6")
            (shared_dir / "cover.jpg").write_bytes(_jpeg(b"shared-dir-cover"))

            conn = sqlite3.connect(str(db))
            conn.executescript(f"""
                INSERT INTO artist (id, guid, name, cover_guid) VALUES (1, 'a-1', '纯专辑歌手', NULL);
                INSERT INTO album (id, guid, name, cover_guid, release_year) VALUES
                    (10, 'al-10', '单曲合辑', '{old_shared_guid}', 2024),
                    (20, 'al-20', '专辑2', '{old_orphan_guid}', 2025),
                    (30, 'al-30', '双碟合辑', NULL, 2025),
                    (40, 'al-40', '纯专辑歌手专辑', NULL, 2025),
                    (50, 'al-50', '共享目录专辑A', 'keep-orig-50', 2025),
                    (60, 'al-60', '共享目录专辑B', 'keep-orig-60', 2025);
                INSERT INTO audio_file (id, path) VALUES
                    (1, '{s1}'), (2, '{s2}'), (3, '{s3a}'), (4, '{s3b}'), (5, '{s4}'), (6, '{s5}'), (7, '{s6}');
                INSERT INTO track (id, guid, title, album_id, audio_file_id, path, cover_guid) VALUES
                    (101, 't-101', '七号公园', 10, 1, '{s1}', '{old_shared_guid}'),
                    (102, 't-102', '歌2', 20, 2, '{s2}', NULL),
                    (103, 't-103', '歌3a', 30, 3, '{s3a}', NULL),
                    (104, 't-104', '歌3b', 30, 4, '{s3b}', NULL),
                    (105, 't-105', '歌4', 40, 5, '{s4}', NULL),
                    (106, 't-106', '歌5', 50, 6, '{s5}', NULL),
                    (107, 't-107', '歌6', 60, 7, '{s6}', NULL);
                INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (105, 1, 0);
            """)
            conn.commit(); conn.close()

            # 1) 歌手封面候选不再包含 cover.jpg / folder.jpg
            self.assertNotIn("cover.jpg", mae.COVER_FILENAMES)
            self.assertNotIn("folder.jpg", mae.COVER_FILENAMES)
            loader = mae.MusicArtistEnhancer()
            cover_patch = mf.MusicArtistCover()
            patch._REGISTRY[mf.LOADER_ID] = loader
            patch._REGISTRY[mf.COVER_ID] = cover_patch

            with mock.patch.object(loader, "_find_music_db", return_value=db), \
                 mock.patch.object(loader, "_find_cover_root", return_value=artist_root), \
                 mock.patch.object(loader, "_find_web_html", return_value=web_html):
                self.assertEqual(loader.scan_and_import_local_covers(force=True)["imported_count"], 0)
                self.assertIsNone(sqlite3.connect(str(db)).execute("SELECT cover_guid FROM artist WHERE id=1").fetchone()[0])

                # 2) API 导入：专辑 10/20/40 导入；专辑 30 冲突跳过；专辑 50/60 共享目录跳过且原封面不受影响
                code, resp = cover_patch.handle_request("POST", "/scan-import-album-covers", {})
                self.assertEqual(code, 200)
                self.assertTrue(resp["ok"], resp)
                d = resp["data"]
                self.assertEqual(d["imported_count"], 3)
                self.assertEqual(d["shared_dir_skipped_count"], 2)
                self.assertEqual(d["conflict_count"], 1)
                self.assertEqual(d["removed_old_covers"], 1)

                conn = sqlite3.connect(str(db))
                g10, g20, g50, g60 = [conn.execute("SELECT cover_guid FROM album WHERE id=?", (i,)).fetchone()[0] for i in (10, 20, 50, 60)]
                t101 = conn.execute("SELECT cover_guid FROM track WHERE id=101").fetchone()[0]
                conn.close()
                self.assertNotEqual(g10, old_shared_guid)
                self.assertEqual(t101, old_shared_guid)
                self.assertTrue(old_shared_file.is_file(), "旧内嵌封面仍被 track 引用，禁止删除")
                self.assertFalse(old_orphan_file.exists(), "零引用旧专辑封面应自动清理")
                self.assertFalse(old_orphan_thumb.exists(), "零引用旧专辑缩略图应一并清理")
                self.assertEqual((g50, g60), ("keep-orig-50", "keep-orig-60"))
                written_10 = album_root / g10[:2] / g10
                self.assertEqual(written_10.read_bytes(), jpg_local)
                self.assertEqual(written_10.stat().st_mode & 0o777, 0o644)

                # 3) 幂等
                res2 = album_cover.scan_and_import_album_covers(db, mae._music_write_lock, cover_root=album_root)
                self.assertEqual(res2["imported_count"], 0)
                self.assertEqual(res2["up_to_date_count"], 3)

                # 4) 自动刷新默认关闭 sync_local_album_covers，不静默覆盖；显式开启后才自动同步
                store.set_patch_state(mf.COVER_ID, enabled=True)
                jpg_updated = _jpeg(b"updated-cover")
                (dir2 / "Cover.jpg").write_bytes(jpg_updated)
                watcher = mar.MusicFileWatcher(loader, root / "watch_alb.json", stable_seconds=0, write_lock=mae._music_write_lock)
                watcher.poll_once("")
                self.assertEqual(sqlite3.connect(str(db)).execute("SELECT cover_guid FROM album WHERE id=20").fetchone()[0], g20)

                store.update_config({"sync_local_album_covers": True})
                watcher.poll_once("")
                g20_new = sqlite3.connect(str(db)).execute("SELECT cover_guid FROM album WHERE id=20").fetchone()[0]
                self.assertNotEqual(g20_new, g20)
                self.assertEqual((album_root / g20_new[:2] / g20_new).read_bytes(), jpg_updated)

                # 5) 停用/锁竞争时不阻塞死锁且不写入：主线程持有 OPERATIONS 时后台同步应快速取消退出且不遗留孤儿文件
                jpg_v3 = _jpeg(b"blocked-by-ops")
                (dir2 / "Cover.jpg").write_bytes(jpg_v3)
                before_files = sorted(p.name for p in album_root.rglob("*") if p.is_file())
                bg_res: dict = {}
                with locking.OPERATIONS:
                    t = threading.Thread(target=lambda: bg_res.update(
                        album_cover.scan_and_import_album_covers(db, mae._music_write_lock, cover_root=album_root, can_write=lambda: True)
                    ))
                    t.start(); t.join(timeout=3.0)
                    self.assertFalse(t.is_alive(), "后台同步在 OPERATIONS 被占用时不得长期阻塞死锁")
                self.assertTrue(bg_res.get("cancelled"))
                self.assertEqual(bg_res.get("imported_count"), 0)
                self.assertEqual(sqlite3.connect(str(db)).execute("SELECT cover_guid FROM album WHERE id=20").fetchone()[0], g20_new)
                self.assertEqual(sorted(p.name for p in album_root.rglob("*") if p.is_file()), before_files)

                # 6) 无 cover/album 子目录（仅 cover/ 存在）时能自动创建并导入
                fresh_cover_base = root / "fresh_cover"
                (fresh_cover_base / "artist").mkdir(parents=True)
                fresh_album_root = fresh_cover_base / "album"
                self.assertFalse(fresh_album_root.exists())
                res_fresh = album_cover.scan_and_import_album_covers(db, mae._music_write_lock, cover_root=fresh_album_root, force=True)
                self.assertTrue(res_fresh["ok"] and res_fresh["imported_count"] == 3 and fresh_album_root.is_dir())

    def test_combo_album_artist_optin_band_guards_preview_and_safe_revert(self):
        with H.isolated_env() as root:
            self.assertIn("fold_combo_album_artists", store.CONFIG_WHITELIST)
            self.assertFalse(store.CONFIG.get("fold_combo_album_artists"))

            db = H.make_music_db(root / "music_combo.db")
            conn = sqlite3.connect(str(db))
            conn.executescript("""
                INSERT INTO artist (id, guid, name) VALUES
                    (1, 'a-jay', '周杰伦'),
                    (2, 'a-combo', '周杰伦, Hosea, 柯有伦 & 杨瑞代'),
                    (3, 'a-ewf', 'Earth, Wind & Fire'),
                    (4, 'a-tyler', 'Tyler, The Creator'),
                    (5, 'a-tyler-solo', 'Tyler'),
                    (6, 'a-sg', 'Simon & Garfunkel'),
                    (7, 'a-bm', 'Bob Marley'),
                    (8, 'a-bmw', 'Bob Marley & The Wailers'),
                    (9, 'a-foo', 'Foo'),
                    (10, 'a-foof', 'Foo Feature'),
                    (11, 'a-fooftw', 'Foo FTW'),
                    (12, 'a-feat', '周杰伦 (feat. 温岚)'),
                    (13, 'a-wknd', 'The Weeknd'),
                    (14, 'a-jwknd', '周杰伦, The Weeknd'),
                    (15, 'a-m', 'M'),
                    (16, 'a-mm', 'M & M'),
                    (17, 'a-orphan-combo', '周杰伦, 孤儿合作者');
                INSERT INTO album (id, guid, name, release_year) VALUES
                    (10, 'al-fan', '范特西', 2001), (20, 'al-rock', '摇滚圣徒', 2026),
                    (30, 'al-ewf', 'September', 1978), (40, 'al-tyler', 'IGOR', 2019),
                    (50, 'al-tyler-solo', 'Other', 2020), (60, 'al-sg', 'Bridge', 1970),
                    (70, 'al-bm', 'Legend', 1984), (80, 'al-bmw', 'Exodus', 1977),
                    (90, 'al-foo', 'Foo1', 2020), (100, 'al-foof', 'FooF', 2021),
                    (110, 'al-fooftw', 'FooW', 2021), (120, 'al-feat', '屋顶', 2001),
                    (130, 'al-wknd', 'After Hours', 2020), (140, 'al-jwknd', 'Collab', 2025),
                    (150, 'al-m', 'M1', 2010), (160, 'al-mm', 'MM', 2011);
                INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES
                    (10, 1, 0), (20, 2, 0), (30, 3, 0), (40, 4, 0), (50, 5, 0), (60, 6, 0),
                    (70, 7, 0), (80, 8, 0), (90, 9, 0), (100, 10, 0), (110, 11, 0),
                    (120, 12, 0), (130, 13, 0), (140, 14, 0), (150, 15, 0), (160, 16, 0),
                    (999, 17, 0);
                INSERT INTO audio_file (id, path) VALUES (1, '/m/1.mp3'), (2, '/m/2.m4a'), (12, '/m/12.mp3'), (14, '/m/14.mp3');
                INSERT INTO track (id, guid, title, album_id, audio_file_id, path) VALUES
                    (101, 't-1', '爱在西元前', 10, 1, '/m/1.mp3'),
                    (102, 't-2', '摇滚圣徒', 20, 2, '/m/2.m4a'),
                    (112, 't-12', '屋顶', 120, 12, '/m/12.mp3'),
                    (114, 't-14', 'Collab', 140, 14, '/m/14.mp3');
                INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES
                    (101, 1, 0), (102, 2, 0), (112, 12, 0), (114, 14, 0);
            """)
            conn.commit(); conn.close()

            # 1) 默认关闭：不触发自动对齐，也不折叠合体歌手，但统计与预览端点可读出命中清单
            self.assertFalse(album_align.needs_align(db))
            self.assertTrue(album_align.needs_align(db, fold_combo=True))
            st = album_align.get_album_artist_stats(db)
            self.assertEqual({c["name"] for c in st["combo_artists"]},
                             {"周杰伦, Hosea, 柯有伦 & 杨瑞代", "周杰伦 (feat. 温岚)", "周杰伦, The Weeknd"})
            self.assertEqual(album_align.align_album_artists(db, mae._music_write_lock)["folded_albums_count"], 0)

            loader = mae.MusicArtistEnhancer()
            patch._REGISTRY[mf.LOADER_ID] = loader
            align_patch = mf.MusicArtistAlign()
            with mock.patch.object(loader, "_find_music_db", return_value=db):
                code, prev = align_patch.handle_request("GET", "/combo-preview", {})
                self.assertEqual(code, 200)
                self.assertFalse(prev["enabled"])
                self.assertEqual(prev["total"], 3)

                # 2) 开启子选项后执行净化：精准归并 3 张专辑，保护所有乐队/词边界/单字母，且孤儿 album_artist 不崩溃
                store.CONFIG.set("fold_combo_album_artists", True)
                res_apply = align_patch.apply(patch.build_ctx(align_patch, with_backup=False))
                self.assertTrue(res_apply.ok, res_apply.message)
                self.assertIn("归并 3 张合体歌手专辑", res_apply.message)

            conn = sqlite3.connect(str(db))
            names = {r[0] for r in conn.execute("SELECT name FROM artist").fetchall()}
            for removed in ("周杰伦, Hosea, 柯有伦 & 杨瑞代", "周杰伦 (feat. 温岚)", "周杰伦, The Weeknd"):
                self.assertNotIn(removed, names)
            for keep in ("周杰伦", "Earth, Wind & Fire", "Tyler, The Creator", "Tyler", "Simon & Garfunkel",
                         "Bob Marley", "Bob Marley & The Wailers", "Foo", "Foo Feature", "Foo FTW", "The Weeknd", "M", "M & M"):
                self.assertIn(keep, names)
            for aid in (20, 120, 140):
                self.assertEqual(conn.execute("SELECT artist_id FROM album_artist WHERE album_id=?", (aid,)).fetchall(), [(1,)])
            conn.close()
            self.assertFalse(album_align.needs_align(db, fold_combo=True))

            # 3) 完整可逆还原
            rev = album_align.revert_album_artists(db, mae._music_write_lock)
            self.assertTrue(rev["ok"], rev)
            conn = sqlite3.connect(str(db))
            self.assertIn("周杰伦, Hosea, 柯有伦 & 杨瑞代", {r[0] for r in conn.execute("SELECT name FROM artist").fetchall()})
            self.assertEqual(conn.execute("SELECT artist_id FROM album_artist WHERE album_id=20").fetchall(), [(2,)])
            conn.close()

            # 4) 推断补齐 + 折叠遇冲突还原：不静默丢弃 album_artist 日志，冲突解除后可完整删回空
            db_inf = H.make_music_db(root / "music_combo_inf.db")
            conn = sqlite3.connect(str(db_inf))
            conn.executescript("""
                INSERT INTO artist (id, guid, name) VALUES (1, 'a1', '周杰伦'), (2, 'a2', '周杰伦, Hosea'), (99, 'a99', '第三方');
                INSERT INTO album (id, guid, name) VALUES (10, 'al10', '范特西'), (20, 'al20', '无AA单曲');
                INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES (10, 1, 0);
                INSERT INTO audio_file (id, path) VALUES (1, '/m/1.mp3'), (2, '/m/2.mp3');
                INSERT INTO track (id, guid, title, album_id, audio_file_id, path) VALUES
                    (101, 't1', '爱在西元前', 10, 1, '/m/1.mp3'), (102, 't2', '单曲', 20, 2, '/m/2.mp3');
                INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (101, 1, 0), (102, 2, 0);
            """)
            conn.commit(); conn.close()
            r_inf = album_align.align_album_artists(db_inf, mae._music_write_lock, fold_combo=True)
            self.assertTrue(r_inf["ok"] and r_inf["folded_albums_count"] == 1)
            conn = sqlite3.connect(str(db_inf))
            conn.execute("UPDATE album_artist SET artist_id = 99 WHERE album_id = 20")
            conn.commit(); conn.close()
            rev1 = album_align.revert_album_artists(db_inf, mae._music_write_lock)
            self.assertFalse(rev1["ok"])
            self.assertEqual(rev1["pending_count"], 2)
            conn = sqlite3.connect(str(db_inf))
            conn.execute("UPDATE album_artist SET artist_id = 1 WHERE album_id = 20")
            conn.commit(); conn.close()
            rev2 = album_align.revert_album_artists(db_inf, mae._music_write_lock)
            self.assertTrue(rev2["ok"], rev2)
            conn = sqlite3.connect(str(db_inf))
            self.assertEqual(conn.execute("SELECT artist_id FROM album_artist WHERE album_id = 20").fetchall(), [])
            conn.close()

            # 5) album_artist 含未兼容 NOT NULL 必填列时直接中止并报错
            db_col = H.make_music_db(root / "music_combo_col.db")
            conn = sqlite3.connect(str(db_col))
            conn.executescript("""
                DROP TABLE album_artist;
                CREATE TABLE album_artist (album_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0, extra_req TEXT NOT NULL);
                INSERT INTO artist (id, guid, name) VALUES (1, 'a1', '周杰伦'), (2, 'a2', '周杰伦, 费玉清');
                INSERT INTO album (id, guid, name) VALUES (10, 'al10', '范特西'), (20, 'al20', '千里之外');
                INSERT INTO album_artist (album_id, artist_id, artist_order, extra_req) VALUES (10, 1, 0, 'x'), (20, 2, 0, 'y');
            """)
            conn.commit(); conn.close()
            with self.assertRaisesRegex(RuntimeError, "album_artist 表存在未兼容的必填列"):
                album_align.align_album_artists(db_col, mae._music_write_lock, fold_combo=True)


if __name__ == "__main__":
    unittest.main()
