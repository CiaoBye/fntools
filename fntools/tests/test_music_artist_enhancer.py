#!/usr/bin/env python3
"""飞牛音乐歌手封面增强补丁测试套件。"""

import base64
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from core.patch import PatchContext
from patches.music_artist_enhancer import (
    MusicArtistEnhancer,
    make_inject_tag,
    HTML_MARKER_START,
    HTML_MARKER_END,
    search_all_sources,
)


class TestMusicArtistEnhancer(unittest.TestCase):
    def setUp(self):
        self.patch = MusicArtistEnhancer()
        self.tmp_dir = tempfile.mkdtemp(prefix="fntools-music-test-")
        self.db_path = Path(self.tmp_dir) / "music.db"
        self.cover_root = Path(self.tmp_dir) / "cover" / "artist"
        self.cover_root.mkdir(parents=True, exist_ok=True)
        self.html_path = Path(self.tmp_dir) / "static" / "index.html"
        self.html_path.parent.mkdir(parents=True, exist_ok=True)
        self.html_path.write_text("<!DOCTYPE html><html><head></head><body><div id=\"root\"></div></body></html>", encoding="utf-8")

        # 初始化测试数据库与媒体库目录
        self._init_mock_db()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _init_mock_db(self):
        # 创建模拟媒体库目录与音频文件
        self.media_dir = Path(self.tmp_dir) / "media" / "Musiclink"
        artist1_dir = self.media_dir / "田馥甄"
        artist1_album = artist1_dir / "渺小 [FLAC]"
        artist1_album.mkdir(parents=True, exist_ok=True)
        self.track1_file = artist1_album / "01 - 渺小.flac"
        self.track1_file.write_text("fake audio")

        # 写入本地 artist.jpg
        self.artist1_cover = artist1_dir / "artist.jpg"
        self.fake_jpg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00fakejpgdata"
        self.artist1_cover.write_bytes(self.fake_jpg_bytes)

        # 歌手 2：无本地封面
        artist2_dir = self.media_dir / "周杰伦"
        artist2_album = artist2_dir / "范特西"
        artist2_album.mkdir(parents=True, exist_ok=True)
        self.track2_file = artist2_album / "01 - 爱在西元前.flac"
        self.track2_file.write_text("fake audio 2")

        with sqlite3.connect(str(self.db_path)) as conn:
            c = conn.cursor()
            c.execute("""
                CREATE TABLE artist (
                    id INTEGER PRIMARY KEY,
                    guid TEXT,
                    name TEXT,
                    cover_guid TEXT,
                    updated_at TIMESTAMP
                )
            """)
            c.execute("""
                CREATE TABLE track (
                    id INTEGER PRIMARY KEY,
                    album_id INTEGER,
                    audio_file_id INTEGER,
                    title TEXT
                )
            """)
            c.execute("""
                CREATE TABLE album (
                    id INTEGER PRIMARY KEY,
                    name TEXT
                )
            """)
            c.execute("""
                CREATE TABLE track_artist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    track_id INTEGER,
                    artist_id INTEGER,
                    artist_order INTEGER DEFAULT 0
                )
            """)
            c.execute("""
                CREATE TABLE album_artist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    album_id INTEGER,
                    artist_id INTEGER,
                    artist_order INTEGER DEFAULT 0
                )
            """)
            c.execute("""
                CREATE TABLE audio_file (
                    id INTEGER PRIMARY KEY,
                    path TEXT
                )
            """)

            # 插入歌手
            c.execute("INSERT INTO artist (id, guid, name, cover_guid) VALUES (1, 'guid-1', '田馥甄', NULL)")
            c.execute("INSERT INTO artist (id, guid, name, cover_guid) VALUES (2, 'guid-2', '周杰伦', NULL)")

            # 插入专辑
            c.execute("INSERT INTO album (id, name) VALUES (301, '渺小')")
            c.execute("INSERT INTO album (id, name) VALUES (302, '范特西')")

            # 插入专辑艺术家
            c.execute("INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES (301, 1, 0)")
            c.execute("INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES (302, 2, 0)")

            # 插入音频与关联
            c.execute("INSERT INTO audio_file (id, path) VALUES (101, ?)", (str(self.track1_file),))
            c.execute("INSERT INTO audio_file (id, path) VALUES (102, ?)", (str(self.track2_file),))

            c.execute("INSERT INTO track (id, album_id, audio_file_id, title) VALUES (201, 301, 101, '渺小')")
            c.execute("INSERT INTO track (id, album_id, audio_file_id, title) VALUES (202, 302, 102, '爱在西元前')")

            c.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (201, 1, 0)")
            c.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (202, 2, 0)")
            conn.commit()

    def test_make_inject_tag(self):
        tag = make_inject_tag(18080)
        self.assertIn(HTML_MARKER_START, tag)
        self.assertIn(HTML_MARKER_END, tag)
        self.assertIn(":18080/api/patch-custom/music-artist-enhancer/script.js", tag)

    def test_collect_artists_with_local_artist_jpg(self):
        with sqlite3.connect(str(self.db_path)) as conn:
            artists_map = self.patch._collect_artists_with_dirs(conn)
            self.assertEqual(len(artists_map), 2)
            art1 = artists_map[1]
            self.assertEqual(art1["name"], "田馥甄")
            self.assertTrue(art1["local_cover"].endswith("artist.jpg"))
            self.assertTrue(os.path.isfile(art1["local_cover"]))

            art2 = artists_map[2]
            self.assertEqual(art2["name"], "周杰伦")
            self.assertEqual(art2["local_cover"], "")

    def test_scan_and_import_local_covers(self):
        # 覆写路径探测为测试目录
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root):
            res = self.patch.scan_and_import_local_covers()
            self.assertEqual(res["total_artists"], 2)
            self.assertEqual(res["imported_count"], 1)
            self.assertEqual(res["skipped_count"], 1)

            # 验证写入的封面文件与数据库更新
            with sqlite3.connect(str(self.db_path)) as conn:
                c = conn.cursor()
                c.execute("SELECT cover_guid FROM artist WHERE id = 1")
                guid = c.fetchone()[0]
                self.assertIsNotNone(guid)
                self.assertTrue(len(guid) >= 16)

                target_file = self.cover_root / guid[:2] / guid
                self.assertTrue(target_file.is_file())
                self.assertEqual(target_file.read_bytes(), self.fake_jpg_bytes)

    def test_save_artist_cover_and_sync_local(self):
        new_cover_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIFnewartistcoverimage"
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root):
            res = self.patch.save_artist_cover(
                artist_id=2,
                image_bytes=new_cover_bytes,
                save_local=True,
            )
            self.assertTrue(res["ok"])
            guid = res["cover_guid"]

            # 验证官方封面库
            official_file = self.cover_root / guid[:2] / guid
            self.assertTrue(official_file.is_file())
            self.assertEqual(official_file.read_bytes(), new_cover_bytes)

            # 验证本地媒体文件夹 artist.jpg 自动生成
            local_art_jpg = self.media_dir / "周杰伦" / "artist.jpg"
            self.assertTrue(local_art_jpg.is_file())
            self.assertEqual(local_art_jpg.read_bytes(), new_cover_bytes)

    def test_apply_and_revert_web_html(self):
        ctx = PatchContext(
            dry_run=False,
            settings={
                "db_path": str(self.db_path),
                "cover_root": str(self.cover_root),
                "web_html": str(self.html_path),
                "port": 18080,
                "inject_web_button": True,
            },
        )
        # Apply
        res = self.patch.apply(ctx)
        self.assertTrue(res.ok)
        html_after = self.html_path.read_text(encoding="utf-8")
        self.assertIn(HTML_MARKER_START, html_after)
        self.assertIn("18080/api/patch-custom/music-artist-enhancer/script.js", html_after)

        # Revert
        rev_res = self.patch.revert(ctx)
        self.assertTrue(rev_res.ok)
        html_reverted = self.html_path.read_text(encoding="utf-8")
        self.assertNotIn(HTML_MARKER_START, html_reverted)
        self.assertIn("</body>", html_reverted)

    def test_handle_request_endpoints(self):
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root):
            # GET /status
            code, data = self.patch.handle_request("GET", "/status", {})
            self.assertEqual(code, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(data["stats"]["total"], 2)

            # GET /artists
            code, data = self.patch.handle_request("GET", "/artists", {"keyword": "田馥甄"})
            self.assertEqual(code, 200)
            self.assertEqual(data["total"], 1)
            self.assertEqual(data["artists"][0]["name"], "田馥甄")

            # POST /save-cover via base64
            b64_img = base64.b64encode(b"imgdata").decode()
            code, data = self.patch.handle_request("POST", "/save-cover", {
                "artist_name": "田馥甄",
                "image_base64": f"data:image/jpeg;base64,{b64_img}",
                "save_local": True,
            })
            self.assertEqual(code, 200)
            self.assertTrue(data["ok"])

    def test_align_and_revert_album_artists(self):
        # 准备数据：添加主艺术家（五条人）、客串歌手（左小祖咒）、专辑（我爱邓丽君）
        with sqlite3.connect(str(self.db_path)) as conn:
            c = conn.cursor()
            c.execute("INSERT INTO artist (id, guid, name, cover_guid) VALUES (3, 'guid-3', '五条人', NULL)")
            c.execute("INSERT INTO artist (id, guid, name, cover_guid) VALUES (4, 'guid-4', '左小祖咒', NULL)")
            c.execute("INSERT INTO album (id, name) VALUES (303, '我爱邓丽君')")
            c.execute("INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES (303, 3, 0)")

            # 插入合唱曲目：同时关联五条人(3)与左小祖咒(4)
            c.execute("INSERT INTO track (id, album_id, audio_file_id, title) VALUES (203, 303, 101, '瞎子 疯子 骗子')")
            c.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (203, 3, 0)")
            c.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (203, 4, 1)")
            conn.commit()

        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root):

            # 1. 统计检查
            stats = self.patch.get_album_artist_stats()
            self.assertEqual(stats["total_artists"], 4)
            self.assertEqual(stats["album_artists_count"], 3)
            self.assertEqual(stats["guest_artists_count"], 1)
            self.assertEqual(stats["guest_artists"][0]["name"], "左小祖咒")
            self.assertFalse(stats["has_backup"])

            # 2. 执行对齐
            res = self.patch.align_album_artists()
            self.assertTrue(res["ok"])
            self.assertEqual(res["aligned_tracks_count"], 1)
            self.assertEqual(res["removed_artists_count"], 1)
            self.assertEqual(res["removed_artists"][0]["name"], "左小祖咒")
            self.assertEqual(res["total_artists_now"], 3)

            # 验证数据库中曲目 203 仅保留五条人
            with sqlite3.connect(str(self.db_path)) as conn:
                c = conn.cursor()
                c.execute("SELECT artist_id FROM track_artist WHERE track_id = 203")
                t_artists = [r[0] for r in c.fetchall()]
                self.assertEqual(t_artists, [3])

                # 验证左小祖咒已从 artist 表移除
                c.execute("SELECT name FROM artist WHERE id = 4")
                self.assertIsNone(c.fetchone())

            # 3. 还原操作
            rev = self.patch.revert_album_artists()
            self.assertTrue(rev["ok"])
            self.assertEqual(rev["total_artists_now"], 4)

            # 验证曲目 203 恢复双歌手，左小祖咒恢复
            with sqlite3.connect(str(self.db_path)) as conn:
                c = conn.cursor()
                c.execute("SELECT artist_id FROM track_artist WHERE track_id = 203 ORDER BY artist_order ASC")
                t_artists = [r[0] for r in c.fetchall()]
                self.assertEqual(t_artists, [3, 4])

                c.execute("SELECT name FROM artist WHERE id = 4")
                self.assertEqual(c.fetchone()[0], "左小祖咒")

            # 4. REST API 测试
            code, s_data = self.patch.handle_request("GET", "/align-status", {})
            self.assertEqual(code, 200)
            self.assertTrue(s_data["ok"])

            code, a_data = self.patch.handle_request("POST", "/align-album-artists", {})
            self.assertEqual(code, 200)
            self.assertTrue(a_data["ok"])
            self.assertEqual(a_data["data"]["aligned_tracks_count"], 1)

            code, r_data = self.patch.handle_request("POST", "/revert-album-artists", {})
            self.assertEqual(code, 200)
            self.assertTrue(r_data["ok"])


if __name__ == "__main__":
    unittest.main()
