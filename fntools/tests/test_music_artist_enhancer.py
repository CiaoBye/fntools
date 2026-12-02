#!/usr/bin/env python3
"""飞牛音乐歌手封面增强补丁测试套件。"""

import base64
import io
import json
import os
import shutil
import sqlite3
import ssl
import sys
import tempfile
import time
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
    SSL_CONTEXT,
)


class TestMusicArtistEnhancer(unittest.TestCase):
    def setUp(self):
        self.patch = MusicArtistEnhancer()
        self.tmp_dir = tempfile.mkdtemp(prefix="fntools-music-test-")
        self._env_patches = [
            patch("core.env.DATA_ROOT", Path(self.tmp_dir) / "fntools-data"),
            patch("core.env.BACKUP_DIR", Path(self.tmp_dir) / "fntools-data" / "backups"),
            patch("core.env.LOG_DIR", Path(self.tmp_dir) / "fntools-data" / "logs"),
        ]
        for env_patch in self._env_patches:
            env_patch.start()
        self.db_path = Path(self.tmp_dir) / "music.db"
        self.cover_root = Path(self.tmp_dir) / "cover" / "artist"
        self.cover_root.mkdir(parents=True, exist_ok=True)
        self.html_path = Path(self.tmp_dir) / "static" / "index.html"
        self.html_path.parent.mkdir(parents=True, exist_ok=True)
        self.html_path.write_text("<!DOCTYPE html><html><head></head><body><div id=\"root\"></div></body></html>", encoding="utf-8")

        # 初始化测试数据库与媒体库目录
        self._init_mock_db()

    def tearDown(self):
        for env_patch in reversed(self._env_patches):
            env_patch.stop()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_integer_routes_reject_boolean_values(self):
        for method, route, key in (
            ("GET", "/metadata-drift", "limit"),
            ("GET", "/missing-years", "after_id"),
            ("POST", "/scan-import-local", "artist_id"),
            ("POST", "/save-cover", "artist_id"),
            ("POST", "/lyrics-import-candidates", "cursor"),
            ("POST", "/lyrics-import-candidates", "limit"),
        ):
            for value in (True, False):
                with self.subTest(route=route, key=key, value=value):
                    status, _ = self.patch.handle_request(method, route, {key: value})
                    self.assertEqual(status, 400)

    def test_loader_health_follows_injection(self):
        """网页加载器开启却没挂上（被音乐升级覆盖）时报告异常，挂上后恢复健康。"""
        settings = {"db_path": str(self.db_path), "web_html": str(self.html_path)}
        with patch("patches.music_artist_enhancer._store.patch_state",
                   return_value={"enabled": True}):
            missing = self.patch.check(PatchContext(settings=settings))
            self.assertTrue(missing.enabled)
            self.assertFalse(missing.healthy)
            self.assertFalse(missing.details["is_injected"])
            self.html_path.write_text(self.html_path.read_text() + HTML_MARKER_START)
            dangling = self.patch.check(PatchContext(settings=settings))
            self.assertFalse(dangling.healthy)
            self.html_path.write_text("<html><body>" + make_inject_tag(18080) + "</body></html>")
            restored = self.patch.check(PatchContext(settings=settings))
            self.assertTrue(restored.healthy)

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

    def test_online_image_requests_verify_tls(self):
        self.assertTrue(SSL_CONTEXT.check_hostname)
        self.assertEqual(SSL_CONTEXT.verify_mode, ssl.CERT_REQUIRED)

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

    def test_scan_and_import_force_refresh(self):
        """强制刷新必须忽略时间戳重新导入；默认模式应跳过已最新的歌手。"""
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root):
            first = self.patch.scan_and_import_local_covers()
            self.assertEqual(first["imported_count"], 1)
            self.assertFalse(first["force"])

            # 第二次默认调用：本地文件未变 → 应识别为「已是最新」而不是重复导入
            second = self.patch.scan_and_import_local_covers()
            self.assertEqual(second["imported_count"], 0)
            self.assertEqual(second["up_to_date_count"], 1)

            # 强制刷新：即使时间戳没变也要重新导入
            forced = self.patch.scan_and_import_local_covers(force=True)
            self.assertEqual(forced["imported_count"], 1)
            self.assertTrue(forced["force"])

    def test_scan_and_import_detects_external_change(self):
        """第三方软件改过 artist.jpg（时间戳更新）后，默认模式应重新导入。"""
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root):
            self.patch.scan_and_import_local_covers()
            # 模拟外部工具替换图片并写入更新的时间戳
            new_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00EXTERNAL"
            self.artist1_cover.write_bytes(new_bytes)
            future = time.time() + 60
            os.utime(self.artist1_cover, (future, future))

            res = self.patch.scan_and_import_local_covers()
            self.assertEqual(res["imported_count"], 1, "外部改动应被重新导入")
            with sqlite3.connect(str(self.db_path)) as conn:
                guid = conn.execute("SELECT cover_guid FROM artist WHERE id = 1").fetchone()[0]
            stored = self.cover_root / guid[:2] / guid
            self.assertEqual(stored.read_bytes(), new_bytes, "封面库应更新为外部改动后的图片")

    def test_single_import_does_not_touch_another_artist(self):
        other_cover = self.media_dir / "周杰伦" / "artist.jpg"
        other_cover.write_bytes(self.fake_jpg_bytes + b"other")
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root):
            code, response = self.patch.handle_request(
                "POST", "/scan-import-local", {"artist_id": 1})
        self.assertEqual(code, 200)
        self.assertEqual(response["data"]["total_artists"], 1)
        self.assertEqual(response["data"]["imported_count"], 1)
        with sqlite3.connect(str(self.db_path)) as conn:
            self.assertIsNotNone(conn.execute(
                "SELECT cover_guid FROM artist WHERE id = 1").fetchone()[0])
            self.assertIsNone(conn.execute(
                "SELECT cover_guid FROM artist WHERE id = 2").fetchone()[0])

    def test_diagnose_reports_missing_environment(self):
        """体检报告必须结构完整，并在缺数据库时给出结论与提示。"""
        with patch.object(self.patch, "_find_music_db", return_value=None), \
             patch.object(self.patch, "_find_cover_root", return_value=None), \
             patch.object(self.patch, "_find_web_html", return_value=None):
            report = self.patch.diagnose(None)
        self.assertIn("checks", report)
        self.assertIn("conclusion", report)
        self.assertIn("fingerprint", report)
        self.assertFalse(report["ok"])
        names = {c["name"]: c for c in report["checks"]}
        self.assertIn("找到 music.db", names)
        self.assertFalse(names["找到 music.db"]["ok"])
        self.assertIn("hint", names["找到 music.db"])
        self.assertIn("python", report["fingerprint"])

    def test_diagnose_verifies_db_schema(self):
        """体检要真正校验表结构，而不只是看文件是否存在。"""
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root), \
             patch.object(self.patch, "_find_web_html", return_value=None):
            report = self.patch.diagnose(None)
        names = {c["name"]: c for c in report["checks"]}
        self.assertIn("数据库表结构完整", names)
        self.assertTrue(names["数据库表结构完整"]["ok"], names["数据库表结构完整"]["detail"])
        self.assertIn("artist.columns", report["fingerprint"])

    def test_kugou_parses_new_array_payload(self):
        """酷狗接口已把 data 从 {info:[...]} 改成数组，且不再返回图片字段。

        此前只按旧结构解析 → 整个酷狗源静默返回 0 条（实测 6 位歌手全空）。
        """
        new_payload = json.dumps({
            "status": 1,
            "data": [{"singername": "周杰伦", "singerid": 3520}],
        }).encode("utf-8")

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = io.BytesIO(new_payload)
            from patches.music_artist_enhancer import search_kugou_artists
            results = search_kugou_artists("周杰伦", limit=5)
        self.assertEqual(len(results), 1, "新结构数组必须能解析出结果")
        self.assertEqual(results[0]["name"], "周杰伦")
        self.assertEqual(results[0]["artist_id"], "3520")
        self.assertIn("imge.kugou.com", results[0]["avatar_url"])
        self.assertIn("3520", results[0]["avatar_url"])

    def test_kugou_keeps_backward_compatibility(self):
        """旧结构（data.info + imgurl）仍要能解析，避免老环境回退。"""
        old_payload = json.dumps({
            "status": 1,
            "data": {"info": [{"singername": "老结构", "singerid": 999,
                               "imgurl": "https://imge.kugou.com/x/{size}.jpg",
                               "albumcount": 3, "songcount": 20}]},
        }).encode("utf-8")

        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = io.BytesIO(old_payload)
            from patches.music_artist_enhancer import search_kugou_artists
            results = search_kugou_artists("老结构", limit=5)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["album_count"], 3)
        self.assertIn("480", results[0]["avatar_url"], "{size} 占位符应被替换")

    def test_search_all_sources_dedup_and_relevance(self):
        """同名歌手去重，且正主排在派生账号（翻唱号/粉丝号）之前。"""
        from patches.music_artist_enhancer import search_all_sources

        def fake_netease(kw, limit=8):
            return [
                {"platform": "netease", "platform_name": "网易云音乐", "name": "周杰伦",
                 "avatar_url": "https://n/1.jpg", "song_count": 1000},
                {"platform": "netease", "platform_name": "网易云音乐", "name": "周杰伦",
                 "avatar_url": "https://n/2.jpg", "song_count": 5},
            ]

        def fake_qq(kw, limit=8):
            return [
                {"platform": "qq", "platform_name": "QQ音乐", "name": "周杰伦战队",
                 "avatar_url": "https://q/1.jpg", "song_count": 3},
                {"platform": "qq", "platform_name": "QQ音乐", "name": "周杰伦",
                 "avatar_url": "https://q/2.jpg", "song_count": 800},
            ]

        def fake_kugou(kw, limit=8):
            return [
                {"platform": "kugou", "platform_name": "酷狗音乐", "name": "张悬",
                 "avatar_url": "https://k/1.jpg", "song_count": 500},
            ]

        with patch("patches.music_artist_enhancer.search_netease_artists", fake_netease), \
             patch("patches.music_artist_enhancer.search_qq_artists", fake_qq), \
             patch("patches.music_artist_enhancer.search_kugou_artists", fake_kugou):
            results = search_all_sources("周杰伦", "all")

        names = [r["name"] for r in results]
        self.assertEqual(names.count("周杰伦"), 1, "同名歌手应只保留一条")
        self.assertEqual(names[0], "周杰伦", "正主必须排第一")
        self.assertIn("张悬", names, "非同名歌手不应被误删")
        if "周杰伦战队" in names:
            self.assertGreater(names.index("周杰伦战队"), names.index("周杰伦"))
        kept = next(r for r in results if r["name"] == "周杰伦")
        self.assertEqual(kept["song_count"], 1000, "应保留歌曲数更多的平台结果")

    def test_derived_account_detection(self):
        """派生账号识别：后缀型干扰项要被认出，正常名字不能被误伤。"""
        from patches.music_artist_enhancer import _is_derived_account, _normalize_artist_name
        # 中文运营词后缀 → 派生账号
        for name in ["周杰伦战队", "周杰伦个人主播", "周杰伦微博台"]:
            with self.subTest(name=name):
                self.assertTrue(_is_derived_account(name, "周杰伦"))
        # 纯装饰符号后缀（如「周杰伦.」）在归一化后与关键词同名，
        # 由同名去重处理即可，不需要（也不应该）再判定为派生账号。
        for name in ["周杰伦.", "周杰伦♚"]:
            with self.subTest(name=name):
                self.assertFalse(_is_derived_account(name, "周杰伦"))
                self.assertEqual(_normalize_artist_name(name),
                                 _normalize_artist_name("周杰伦"),
                                 "装饰符号应被归一化去掉，以便同名去重合并")
        for name, kw in [("周杰伦", "周杰伦"), ("安溥 anpu", "安溥"),
                         ("6501乐队", "6501"), ("张悬", "安溥")]:
            with self.subTest(name=name):
                self.assertFalse(_is_derived_account(name, kw))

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
            self.assertEqual(local_art_jpg.stat().st_mode & 0o777, 0o644)
            self.assertTrue((Path(self.tmp_dir) / "fntools-data" / "backups"
                             / f"{res['local_backup_id']}.json").is_file())

    def test_local_write_setting_is_enforced_and_old_cover_is_recoverable(self):
        before = self.artist1_cover.read_bytes()
        # 写盘前有魔数校验：用合法 JPEG 头的数据代表新封面
        new_cover = b"\xff\xd8\xff\xe0\x00\x10JFIF-new-cover"
        self.artist1_cover.chmod(0o666)
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root), \
             patch("patches.music_artist_enhancer._store.CONFIG.get", return_value=False):
            disabled = self.patch.save_artist_cover(
                artist_id=1, image_bytes=new_cover, save_local=True)
            code, status = self.patch.handle_request("GET", "/status", {})
        self.assertEqual(code, 200)
        self.assertFalse(status["save_local_artist_jpg"])
        self.assertIsNone(disabled["saved_local_path"])
        self.assertEqual(self.artist1_cover.read_bytes(), before)

        with patch.object(self.patch, "_find_music_db", return_value=self.db_path), \
             patch.object(self.patch, "_find_cover_root", return_value=self.cover_root), \
             patch("patches.music_artist_enhancer._store.CONFIG.get", return_value=True):
            enabled = self.patch.save_artist_cover(
                artist_id=1, image_bytes=new_cover, save_local=True)
        self.assertEqual(self.artist1_cover.read_bytes(), new_cover)
        self.assertEqual(self.artist1_cover.stat().st_mode & 0o777, 0o644)
        from core.backup import BackupManager, find_record
        record = find_record(enabled["local_backup_id"])
        self.assertIsNotNone(record)
        manager = BackupManager.__new__(BackupManager)
        manager.record = record
        self.assertFalse(manager.rollback()["skipped"])
        self.assertEqual(self.artist1_cover.read_bytes(), before)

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

        # 重复应用不会重复注入
        self.assertTrue(self.patch.apply(ctx).ok)
        self.assertEqual(self.html_path.read_text(encoding="utf-8").count(HTML_MARKER_START), 1)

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
            # 上传内容须通过 JPEG/PNG/WEBP 魔数校验（审计修复后非图片会被拒绝）
            b64_img = base64.b64encode(self.fake_jpg_bytes).decode()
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

    def test_revert_keeps_new_library_rows_and_undoes_album_fill(self):
        # 让对齐先产生新补的 album_artist 行。
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("DELETE FROM album_artist WHERE album_id = 301")
            conn.execute("INSERT INTO artist (id, guid, name) VALUES (3, 'g3', '新入库歌手')")
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            aligned = self.patch.align_album_artists()
            self.assertTrue(aligned["ok"])
            with sqlite3.connect(str(self.db_path)) as conn:
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM album_artist WHERE album_id = 301").fetchone()[0], 1)
                # 模拟对齐后又正常入库的新歌手、曲目与曲目关联。
                conn.execute("INSERT INTO artist (id, guid, name) VALUES (4, 'g4', '后续歌手')")
                conn.execute("INSERT INTO track (id, album_id, title) VALUES (204, 302, '后续曲目')")
                conn.execute("INSERT INTO track_artist (track_id, artist_id) VALUES (204, 4)")
            restored = self.patch.revert_album_artists()
        self.assertTrue(restored["ok"], restored)
        with sqlite3.connect(str(self.db_path)) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM album_artist WHERE album_id = 301").fetchone()[0], 0)
            self.assertEqual(conn.execute(
                "SELECT name FROM artist WHERE id = 4").fetchone()[0], "后续歌手")
            self.assertEqual(conn.execute(
                "SELECT artist_id FROM track_artist WHERE track_id = 204").fetchone()[0], 4)

    def test_align_preserves_artist_unrelated_to_changed_tracks(self):
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("INSERT INTO artist (id, guid, name) VALUES (3, 'g3', '待入库歌手')")
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            result = self.patch.align_album_artists()
        self.assertTrue(result["ok"])
        with sqlite3.connect(str(self.db_path)) as conn:
            self.assertEqual(conn.execute(
                "SELECT name FROM artist WHERE id = 3").fetchone()[0], "待入库歌手")

    def test_align_api_surfaces_pending_restore_error(self):
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("""CREATE TABLE _fntools_align_journal (
                kind TEXT NOT NULL, row_key TEXT NOT NULL,
                before_json TEXT NOT NULL, after_json TEXT NOT NULL,
                PRIMARY KEY (kind, row_key))""")
            before_links = list(conn.execute(
                "SELECT track_id, artist_id FROM track_artist ORDER BY track_id, artist_id"))

        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            status, response = self.patch.handle_request(
                "POST", "/align-album-artists", {})

        self.assertEqual(status, 200)
        self.assertFalse(response["ok"])
        self.assertEqual(
            response["error"], "已有待还原的歌手对齐记录，请先还原后再对齐")
        self.assertEqual(response["data"]["error"], response["error"])
        with sqlite3.connect(str(self.db_path)) as conn:
            after_links = list(conn.execute(
                "SELECT track_id, artist_id FROM track_artist ORDER BY track_id, artist_id"))
        self.assertEqual(after_links, before_links, "冲突被拒绝时不应改动歌手关联")

    def test_align_preserves_legacy_snapshot_and_adds_revertible_journal(self):
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("INSERT INTO artist (id, guid, name) VALUES (3, 'legacy-test', '客串')")
            conn.execute(
                "INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (201, 3, 1)")
            conn.execute(
                "CREATE TABLE _fntools_backup_track_artist AS SELECT * FROM track_artist")
            conn.execute(
                "CREATE TABLE _fntools_backup_artist AS SELECT * FROM artist")
            legacy_tracks = list(conn.execute(
                "SELECT * FROM _fntools_backup_track_artist ORDER BY rowid"))
            legacy_artists = list(conn.execute(
                "SELECT * FROM _fntools_backup_artist ORDER BY rowid"))

        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            result = self.patch.align_album_artists()
        self.assertTrue(result["ok"], result)

        with sqlite3.connect(str(self.db_path)) as conn:
            self.assertGreater(conn.execute(
                "SELECT COUNT(*) FROM _fntools_align_journal").fetchone()[0], 0)
            self.assertEqual(list(conn.execute(
                "SELECT * FROM _fntools_backup_track_artist ORDER BY rowid")), legacy_tracks)
            self.assertEqual(list(conn.execute(
                "SELECT * FROM _fntools_backup_artist ORDER BY rowid")), legacy_artists)

        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            reverted = self.patch.revert_album_artists()
        self.assertTrue(reverted["ok"], reverted)
        with sqlite3.connect(str(self.db_path)) as conn:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("_fntools_align_journal", names)
            self.assertIn("_fntools_backup_track_artist", names)
            self.assertIn("_fntools_backup_artist", names)
            self.assertEqual(list(conn.execute(
                "SELECT * FROM _fntools_backup_track_artist ORDER BY rowid")), legacy_tracks)
            self.assertEqual(list(conn.execute(
                "SELECT * FROM _fntools_backup_artist ORDER BY rowid")), legacy_artists)

    def test_revert_skips_track_changed_after_alignment(self):
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("INSERT INTO artist (id, guid, name) VALUES (3, 'g3', '客串')")
            conn.execute("INSERT INTO album (id, name) VALUES (303, '合唱')")
            conn.execute("INSERT INTO album_artist (album_id, artist_id) VALUES (303, 1)")
            conn.execute("INSERT INTO track (id, album_id, title) VALUES (203, 303, '合唱曲')")
            conn.execute("INSERT INTO track_artist (track_id, artist_id) VALUES (203, 1)")
            conn.execute("INSERT INTO track_artist (track_id, artist_id) VALUES (203, 3)")
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            self.assertTrue(self.patch.align_album_artists()["ok"])
            with sqlite3.connect(str(self.db_path)) as conn:
                conn.execute("INSERT INTO track_artist (track_id, artist_id) VALUES (203, 2)")
            result = self.patch.revert_album_artists()
        self.assertFalse(result["ok"])
        self.assertGreater(result["pending_count"], 0)
        with sqlite3.connect(str(self.db_path)) as conn:
            artists = [r[0] for r in conn.execute(
                "SELECT artist_id FROM track_artist WHERE track_id = 203")]
        self.assertIn(2, artists, "后续编辑不得被还原覆盖")

    def _align_guest_for_identity_test(self, *, legacy=False):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("ALTER TABLE track ADD COLUMN guid TEXT")
            conn.execute("UPDATE track SET guid = 'track-' || id")
            conn.execute("INSERT INTO artist(id,guid,name) VALUES(3,'original-guest','原客串')")
            conn.execute("INSERT INTO track_artist(track_id,artist_id,artist_order) VALUES(201,3,1)")
        self.assertTrue(self.patch.align_album_artists()["ok"])
        if legacy:
            with sqlite3.connect(self.db_path) as conn:
                value = conn.execute("SELECT before_json FROM _fntools_align_journal "
                                     "WHERE kind='track_artist' AND row_key='201'").fetchone()[0]
                conn.execute("UPDATE _fntools_align_journal SET before_json=? "
                             "WHERE kind='track_artist' AND row_key='201'",
                             (json.dumps(json.loads(value)["rows"]),))

    def test_revert_artist_id_reuse_preserves_links_and_can_retry(self):
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            self._align_guest_for_identity_test()
            with sqlite3.connect(self.db_path) as conn:
                new_id = conn.execute("INSERT INTO artist(guid,name) VALUES('new-artist','新扫描歌手')").lastrowid
                self.assertEqual(new_id, 3, "SQLite 自然复用已删除的最高歌手 ID")
                links = list(conn.execute("SELECT * FROM track_artist WHERE track_id=201"))
            result = self.patch.revert_album_artists()
            self.assertFalse(result["ok"])
            self.assertEqual(result["pending_count"], 2)
            with sqlite3.connect(self.db_path) as conn:
                self.assertEqual(list(conn.execute("SELECT * FROM track_artist WHERE track_id=201")), links)
                self.assertEqual(conn.execute("SELECT guid FROM artist WHERE id=3").fetchone()[0], "new-artist")
                conn.execute("DELETE FROM artist WHERE id=3")
            self.assertTrue(self.patch.revert_album_artists()["ok"])
            with sqlite3.connect(self.db_path) as conn:
                self.assertEqual(conn.execute("SELECT guid FROM artist WHERE id=3").fetchone()[0], "original-guest")
                self.assertEqual(conn.execute("SELECT count(*) FROM track_artist WHERE track_id=201 AND artist_id=3").fetchone()[0], 1)

    def test_legacy_journal_blocks_artist_conflict_and_retries(self):
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            self._align_guest_for_identity_test(legacy=True)
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("INSERT INTO artist(guid,name) VALUES('replacement','新歌手')")
            self.assertEqual(self.patch.revert_album_artists()["pending_count"], 2)
            with sqlite3.connect(self.db_path) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM track_artist WHERE track_id=201 AND artist_id=3").fetchone()[0], 0)
                conn.execute("DELETE FROM artist WHERE id=3")
            self.assertTrue(self.patch.revert_album_artists()["ok"])

    def test_legacy_journal_without_conflicts_remains_revertible(self):
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            self._align_guest_for_identity_test(legacy=True)
            self.assertTrue(self.patch.revert_album_artists()["ok"])

    def test_revert_preserves_track_with_reused_identity(self):
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            self._align_guest_for_identity_test()
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("UPDATE track SET guid='replacement-track' WHERE id=201")
                links = list(conn.execute("SELECT * FROM track_artist WHERE track_id=201"))
            result = self.patch.revert_album_artists()
            self.assertFalse(result["ok"])
            self.assertEqual(result["pending_count"], 1)
            with sqlite3.connect(self.db_path) as conn:
                self.assertEqual(list(conn.execute("SELECT * FROM track_artist WHERE track_id=201")), links)
                self.assertEqual(conn.execute("SELECT guid FROM track WHERE id=201").fetchone()[0], "replacement-track")

    def test_revert_checks_identity_of_artist_not_deleted_by_alignment(self):
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            self._align_guest_for_identity_test()
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("UPDATE artist SET guid='replacement-main' WHERE id=1")
                links = list(conn.execute("SELECT * FROM track_artist WHERE track_id=201"))
            result = self.patch.revert_album_artists()
            self.assertFalse(result["ok"])
            with sqlite3.connect(self.db_path) as conn:
                self.assertEqual(list(conn.execute("SELECT * FROM track_artist WHERE track_id=201")), links)

    def test_revert_checks_artist_only_in_alignment_target(self):
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("INSERT INTO artist(id,guid,name) VALUES(3,'guest','客串')")
                conn.execute("UPDATE track_artist SET artist_id=3 WHERE track_id=201")
            self.assertTrue(self.patch.align_album_artists()["ok"])
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("UPDATE artist SET guid='replacement-main' WHERE id=1")
                links = list(conn.execute("SELECT * FROM track_artist WHERE track_id=201"))
            self.assertFalse(self.patch.revert_album_artists()["ok"])
            with sqlite3.connect(self.db_path) as conn:
                self.assertEqual(list(conn.execute("SELECT * FROM track_artist WHERE track_id=201")), links)

    def test_revert_accepts_metadata_edits_with_unchanged_guids(self):
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            self._align_guest_for_identity_test()
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("UPDATE track SET title='新标题' WHERE id=201")
                conn.execute("UPDATE artist SET name='新歌手名称' WHERE id=1")
            self.assertTrue(self.patch.revert_album_artists()["ok"])
            with sqlite3.connect(self.db_path) as conn:
                self.assertEqual(conn.execute("SELECT title FROM track WHERE id=201").fetchone()[0], "新标题")
                self.assertEqual(conn.execute("SELECT name FROM artist WHERE id=1").fetchone()[0], "新歌手名称")

    def test_album_fill_revert_preserves_reused_album_identity(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("ALTER TABLE album ADD COLUMN guid TEXT")
            conn.execute("UPDATE album SET guid='album-' || id")
            conn.execute("DELETE FROM album_artist WHERE album_id=301")
        with patch.object(self.patch, "_find_music_db", return_value=self.db_path):
            self.assertTrue(self.patch.align_album_artists()["ok"])
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("UPDATE album SET guid='replacement-album' WHERE id=301")
            self.assertFalse(self.patch.revert_album_artists()["ok"])
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM album_artist WHERE album_id=301").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
