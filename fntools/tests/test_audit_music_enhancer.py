#!/usr/bin/env python3
"""审计回归（2026-10-25）：飞牛音乐歌手封面 / 元数据补丁。

覆盖：在线下载 SSRF 与魔数校验、base64 上传校验、歌手目录精确匹配、
整库导入的事务与原子写、旧封面清理、属主保留、album 回传、重量级扫描互斥。
全部离线运行：DNS / socket 均为模拟。
"""

import base64
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from patches import music_artist_enhancer as mae
from patches.music_artist_enhancer import MusicArtistEnhancer, detect_image_type, download_image

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00jpeg-body"
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRpng-body"
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 webp-body"


def _addrinfo(ip, port=80):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]


class _FakeResp:
    def __init__(self, body, headers=None):
        self._body = body
        self._pos = 0
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        if self._pos >= len(self._body):
            return b""
        chunk = self._body[self._pos:self._pos + (n if n and n > 0 else len(self._body))]
        self._pos += len(chunk)
        return chunk


class _FakeOpener:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = headers or {}
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        return _FakeResp(self.body, self.headers)


class DownloadImageSecurityTests(unittest.TestCase):
    def test_magic_detection(self):
        self.assertEqual(detect_image_type(JPEG), "image/jpeg")
        self.assertEqual(detect_image_type(PNG), "image/png")
        self.assertEqual(detect_image_type(WEBP), "image/webp")
        self.assertEqual(detect_image_type(b"<html><body>not image</body></html>"), "")
        self.assertEqual(detect_image_type(b"GIF89a" + b"\x00" * 10), "")
        self.assertEqual(detect_image_type(b""), "")

    def test_file_scheme_rejected_without_opening(self):
        target = Path(tempfile.mkdtemp()) / "secret.jpg"
        target.write_bytes(JPEG)
        self.addCleanup(shutil.rmtree, target.parent, True)
        with patch("urllib.request.urlopen") as urlopen, \
             patch.object(mae.http_ipv4, "build_pinned_opener") as opener:
            for url in (f"file://{target}", "ftp://example.com/a.jpg", "gopher://x/", "/etc/passwd"):
                with self.subTest(url=url):
                    with self.assertRaises(ValueError):
                        download_image(url)
        urlopen.assert_not_called()
        opener.assert_not_called()

    def test_loopback_and_private_hosts_rejected(self):
        for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.2", "169.254.169.254"):
            with self.subTest(ip=ip), \
                 patch("socket.getaddrinfo", return_value=_addrinfo(ip)), \
                 patch.object(mae.http_ipv4, "build_pinned_opener") as opener:
                with self.assertRaises(ValueError):
                    download_image(f"http://{ip}/a.jpg")
                with self.assertRaises(ValueError):
                    download_image("http://evil.example.com/a.jpg")   # DNS 指向内网
                opener.assert_not_called()

    def test_non_standard_port_rejected(self):
        with patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34", 8080)), \
             patch.object(mae.http_ipv4, "build_pinned_opener") as opener:
            with self.assertRaises(ValueError):
                download_image("http://img.example.com:8080/a.jpg")
            opener.assert_not_called()

    def test_non_image_body_rejected(self):
        fake = _FakeOpener(b"<html>error page</html>" * 4, {"Content-Type": "image/jpeg"})
        with patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")), \
             patch.object(mae.http_ipv4, "build_pinned_opener", return_value=fake):
            with self.assertRaises(ValueError):
                download_image("http://imge.kugou.com/a.jpg")

    def test_public_http_image_allowed_and_pinned(self):
        fake = _FakeOpener(JPEG)
        with patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")), \
             patch.object(mae.http_ipv4, "build_pinned_opener", return_value=fake) as build:
            data, ctype = download_image("http://imge.kugou.com/soft/collection/1.jpg")
        self.assertEqual(data, JPEG)
        self.assertEqual(ctype, "image/jpeg")
        host, addresses = build.call_args[0][:2]
        self.assertEqual(host, "imge.kugou.com")
        self.assertEqual(addresses[0][4][0], "93.184.216.34")
        self.assertEqual(fake.requests[0].get_header("Referer"), "http://www.kugou.com/")

    def test_oversize_rejected(self):
        fake = _FakeOpener(JPEG + b"\x00" * (1024 * 1024 + 10))
        with patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34", 443)), \
             patch.object(mae.http_ipv4, "build_pinned_opener", return_value=fake):
            with self.assertRaises(ValueError):
                download_image("https://p1.music.126.net/a.jpg", max_size_mb=1)


class _MusicFixture(unittest.TestCase):
    """最小化的飞牛音乐库：歌手目录、客串曲目、多歌手合集目录。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fntools-audit-music-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._patches = [
            patch("core.env.DATA_ROOT", self.tmp / "data"),
            patch("core.env.BACKUP_DIR", self.tmp / "data" / "backups"),
            patch("core.env.LOG_DIR", self.tmp / "data" / "logs"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        self.patch = MusicArtistEnhancer()
        self.db = self.tmp / "music.db"
        self.cover_root = self.tmp / "cover" / "artist"
        self.cover_root.mkdir(parents=True)
        media = self.tmp / "media"
        # 周杰伦：标准 <歌手>/<专辑>/<曲目>
        self.jay_dir = media / "周杰伦"
        (self.jay_dir / "范特西").mkdir(parents=True)
        jay_track = self.jay_dir / "范特西" / "01.flac"
        jay_track.write_bytes(b"a")
        # 费玉清：只在周杰伦的专辑里客串（目录属于周杰伦）
        guest_track = self.jay_dir / "范特西" / "02 千里之外.flac"
        guest_track.write_bytes(b"a")
        # 合集目录「群星 & 周杰伦」：多歌手目录，不能归给任何一位
        self.multi_dir = media / "群星 & 周杰伦"
        self.multi_dir.mkdir(parents=True)
        multi_track = self.multi_dir / "01.flac"
        multi_track.write_bytes(b"a")
        # 合集目录里放一张别人的 artist.jpg：模糊匹配时会被错误导入
        (self.multi_dir / "artist.jpg").write_bytes(JPEG + b"multi")
        # 名字里带装饰符号：规范化后与目录名相等
        self.gem_dir = media / "G.E.M. 邓紫棋"
        (self.gem_dir / "新的心跳").mkdir(parents=True)
        gem_track = self.gem_dir / "新的心跳" / "01.flac"
        gem_track.write_bytes(b"a")
        (self.gem_dir / "artist.jpg").write_bytes(JPEG + b"gem")

        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
                CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT,
                                     cover_guid TEXT, updated_at TIMESTAMP);
                CREATE TABLE album (id INTEGER PRIMARY KEY, name TEXT, cover_guid TEXT);
                CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, album_id INTEGER,
                                    audio_file_id INTEGER, title TEXT, cover_guid TEXT,
                                    is_cue INTEGER DEFAULT 0);
                CREATE TABLE track_artist (id INTEGER PRIMARY KEY AUTOINCREMENT,
                                           track_id INTEGER, artist_id INTEGER);
                CREATE TABLE album_artist (id INTEGER PRIMARY KEY AUTOINCREMENT,
                                           album_id INTEGER, artist_id INTEGER);
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
            """)
            conn.executemany("INSERT INTO artist (id, guid, name, cover_guid) VALUES (?,?,?,NULL)", [
                (1, "g1", "周杰伦"), (2, "g2", "费玉清"), (3, "g3", "群星"),
                (4, "g4", "邓紫棋 G.E.M."), (5, "g5", "G.E.M.邓紫棋"), (6, "g6", "  "),
            ])
            conn.executemany("INSERT INTO audio_file VALUES (?, ?)", [
                (101, str(jay_track)), (102, str(guest_track)), (103, str(multi_track)),
                (104, str(gem_track)),
            ])
            conn.executemany("INSERT INTO track (id, guid, album_id, audio_file_id, title) VALUES (?,?,?,?,?)", [
                (201, "t1", 301, 101, "爱在西元前"), (202, "t2", 301, 102, "千里之外"),
                (203, "t3", 302, 103, "合集曲"), (204, "t4", 303, 104, "新的心跳"),
            ])
            conn.executemany("INSERT INTO track_artist (track_id, artist_id) VALUES (?, ?)", [
                (203, 1),            # 周杰伦的第一条样本落在合集目录里
                (201, 1), (202, 1), (202, 2), (203, 3), (204, 5), (204, 6),
            ])
            conn.executemany("INSERT INTO album_artist (album_id, artist_id) VALUES (?, ?)",
                             [(301, 1), (302, 3), (303, 5)])
        self._find = [
            patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db),
            patch.object(MusicArtistEnhancer, "_find_cover_root", return_value=self.cover_root),
        ]
        for p in self._find:
            p.start()
            self.addCleanup(p.stop)

    def artists(self):
        with sqlite3.connect(self.db) as conn:
            return self.patch._collect_artists_with_dirs(conn)

    def cover_of(self, aid):
        with sqlite3.connect(self.db) as conn:
            return conn.execute("SELECT cover_guid FROM artist WHERE id = ?", (aid,)).fetchone()[0]


class ArtistDirectoryMatchingTests(_MusicFixture):
    def test_only_exact_normalized_directory_counts(self):
        artists = self.artists()
        # 第一条样本在合集目录，仍能通过全部曲目路径找到自己的目录
        self.assertEqual(artists[1]["artist_dir"], str(self.jay_dir))
        self.assertEqual(artists[1]["local_cover"], "")
        # 客串歌手：样本目录属于周杰伦 → 不认定
        self.assertEqual(artists[2]["artist_dir"], "")
        # 「群星 & 周杰伦」不等于「群星」→ 不认定，也不导入里面的 artist.jpg
        self.assertEqual(artists[3]["artist_dir"], "")
        self.assertEqual(artists[3]["local_cover"], "")
        # 装饰符号规范化后相等才算
        self.assertEqual(artists[5]["artist_dir"], str(self.gem_dir))
        self.assertTrue(artists[5]["local_cover"].endswith("artist.jpg"))
        # 词序不同（「邓紫棋 G.E.M.」）不做模糊匹配
        self.assertNotIn(4, artists)  # 该歌手没有曲目，不出现在列表里
        # 歌手名为空直接跳过
        self.assertEqual(artists[6]["artist_dir"], "")

    def test_import_skips_unmatched_and_multi_artist_dirs(self):
        res = self.patch.scan_and_import_local_covers()
        self.assertEqual(res["imported_count"], 1)
        self.assertEqual(res["imported"][0]["id"], 5)
        self.assertIsNone(self.cover_of(3))

    def test_save_local_skipped_for_guest_artist(self):
        res = self.patch.save_artist_cover(artist_id=2, image_bytes=JPEG, save_local=True)
        self.assertIsNone(res["saved_local_path"])
        self.assertFalse((self.jay_dir / "artist.jpg").exists())
        self.assertFalse((self.jay_dir / "范特西" / "artist.jpg").exists())
        self.assertTrue((self.cover_root / res["cover_guid"][:2] / res["cover_guid"]).is_file())

    def test_save_local_writes_into_matched_dir(self):
        res = self.patch.save_artist_cover(artist_id=1, image_bytes=PNG, save_local=True)
        self.assertEqual(res["saved_local_path"], str(self.jay_dir / "artist.jpg"))
        self.assertEqual((self.jay_dir / "artist.jpg").read_bytes(), PNG)
        self.assertFalse((self.multi_dir / "artist.jpg").read_bytes() == PNG)


class SaveCoverValidationTests(_MusicFixture):
    def test_non_image_bytes_rejected_before_write(self):
        with self.assertRaises(ValueError):
            self.patch.save_artist_cover(artist_id=1, image_bytes=b"<script>x</script>" * 3)
        self.assertEqual(list(self.cover_root.rglob("*")), [])
        self.assertIsNone(self.cover_of(1))

    def test_base64_upload_validated(self):
        code, data = self.patch.handle_request("POST", "/save-cover", {
            "artist_id": 1, "image_base64": "data:image/jpeg;base64,!!!not-base64!!!"})
        self.assertEqual(code, 400)
        code, data = self.patch.handle_request("POST", "/save-cover", {
            "artist_id": 1, "save_local": False,
            "image_base64": base64.b64encode(b"plain text, not an image").decode()})
        self.assertEqual(code, 400)
        self.assertIsNone(self.cover_of(1))
        code, data = self.patch.handle_request("POST", "/save-cover", {
            "artist_id": 1, "save_local": False,
            "image_base64": "data:image/webp;base64," + base64.b64encode(WEBP).decode()})
        self.assertEqual(code, 200, data)

    def test_unsafe_image_url_rejected_with_400(self):
        code, data = self.patch.handle_request("POST", "/save-cover", {
            "artist_id": 1, "image_url": "file:///etc/passwd", "save_local": False})
        self.assertEqual(code, 400)
        self.assertIsNone(self.cover_of(1))


class CoverLifecycleTests(_MusicFixture):
    def test_replacing_cover_removes_unreferenced_old_file(self):
        first = self.patch.save_artist_cover(artist_id=5, image_bytes=JPEG, save_local=False)
        old = self.cover_root / first["cover_guid"][:2] / first["cover_guid"]
        self.assertTrue(old.is_file())
        second = self.patch.save_artist_cover(artist_id=5, image_bytes=PNG, save_local=False)
        self.assertTrue(second["removed_old_cover"])
        self.assertFalse(old.exists())
        self.assertTrue((self.cover_root / second["cover_guid"][:2] / second["cover_guid"]).is_file())

    def test_old_cover_still_referenced_is_kept(self):
        first = self.patch.save_artist_cover(artist_id=5, image_bytes=JPEG, save_local=False)
        with sqlite3.connect(self.db) as conn:
            # 另一条记录（其他歌手 / 专辑）仍引用旧封面
            conn.execute("INSERT INTO album (id, name, cover_guid) VALUES (9, 'x', ?)",
                         (first["cover_guid"],))
        second = self.patch.save_artist_cover(artist_id=5, image_bytes=PNG, save_local=False)
        self.assertFalse(second["removed_old_cover"])
        self.assertTrue((self.cover_root / first["cover_guid"][:2] / first["cover_guid"]).is_file())

    def test_unsafe_guid_never_deleted(self):
        outside = self.tmp / "outside"
        outside.write_bytes(b"keep")
        with sqlite3.connect(self.db) as conn:
            removed = self.patch._remove_unreferenced_covers(
                conn, self.cover_root, {"../../outside", "..", ""})
        self.assertEqual(removed, [])
        self.assertTrue(outside.exists())

    def test_bulk_import_writes_files_before_short_batched_updates(self):
        events = []
        real_write = mae._atomic_write_image

        def tracking_write(target, data, mode=0o644):
            # 写文件时数据库不能处于写事务中：另开连接应能立即拿到写锁
            probe = sqlite3.connect(self.db, timeout=0)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
                events.append("write-unlocked")
            finally:
                probe.close()
            return real_write(target, data, mode)

        (self.jay_dir / "artist.jpg").write_bytes(JPEG + b"jay")
        with patch.object(mae, "_atomic_write_image", side_effect=tracking_write):
            res = self.patch.scan_and_import_local_covers(force=True)
        self.assertEqual(res["imported_count"], 2)
        self.assertEqual(events, ["write-unlocked", "write-unlocked"])
        for aid in (1, 5):
            guid = self.cover_of(aid)
            self.assertTrue((self.cover_root / guid[:2] / guid).is_file())
        # 不留下临时文件
        self.assertEqual([p for p in self.cover_root.rglob(".*")], [])

    def test_reimport_after_external_change_cleans_previous_cover(self):
        art = self.gem_dir / "artist.jpg"
        first = self.patch.scan_and_import_local_covers(force=True)
        old_guid = first["imported"][0]["cover_guid"]
        art.write_bytes(JPEG + b"changed")
        second = self.patch.scan_and_import_local_covers(force=True)
        self.assertNotEqual(second["imported"][0]["cover_guid"], old_guid)
        self.assertEqual(second["removed_old_covers"], 1)
        self.assertFalse((self.cover_root / old_guid[:2] / old_guid).exists())


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fntools-owner-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_owner_taken_from_existing_file_then_parent(self):
        existing = self.tmp / "artist.jpg"
        existing.write_bytes(JPEG)
        st = existing.stat()
        self.assertEqual(mae._owner_for(existing), (st.st_uid, st.st_gid))
        pst = self.tmp.stat()
        self.assertEqual(mae._owner_for(self.tmp / "new.jpg"), (pst.st_uid, pst.st_gid))

    def test_atomic_write_restores_original_owner(self):
        target = self.tmp / "artist.jpg"
        target.write_bytes(JPEG)
        calls = []
        with patch.object(mae, "_owner_for", return_value=(4321, 8765)), \
             patch.object(mae.os, "chown", side_effect=lambda p, u, g: calls.append((Path(p), u, g))):
            mae._atomic_write_image(target, PNG)
        self.assertEqual(target.read_bytes(), PNG)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1:], (4321, 8765))
        self.assertTrue(calls[0][0].name.startswith(".artist.jpg.fntools-"))

    def test_chown_permission_error_does_not_break_write(self):
        target = self.tmp / "artist.jpg"
        with patch.object(mae, "_owner_for", return_value=(4321, 8765)), \
             patch.object(mae.os, "geteuid", return_value=1000, create=True), \
             patch.object(mae.os, "chown", side_effect=PermissionError("not root")):
            mae._atomic_write_image(target, JPEG)
        self.assertEqual(target.read_bytes(), JPEG)
        self.assertEqual(list(self.tmp.glob(".*")), [])


class RefreshMetadataAlbumTests(unittest.TestCase):
    def test_missing_album_tag_keeps_current_album(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-album-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        db = tmp / "music.db"
        audio = tmp / "a.flac"
        audio.write_bytes(b"a")
        with sqlite3.connect(db) as conn:
            conn.executescript("""
                CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT,
                                    cover_guid TEXT, is_cue INTEGER, audio_file_id INTEGER);
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE artist (id INTEGER PRIMARY KEY, name TEXT, guid TEXT);
                CREATE TABLE genre (id INTEGER PRIMARY KEY, name TEXT, guid TEXT);
            """)
            conn.execute("INSERT INTO audio_file VALUES (1, ?)", (str(audio),))
            conn.execute("INSERT INTO track VALUES (1, 'tg', '旧标题', 'cv', 0, 1)")
        p = MusicArtistEnhancer()
        sent = []

        def fake_api(path, token, body=None):
            if body is None:
                return True, {"track": {"guid": "tg", "album": "原专辑", "year": 2001,
                                        "artists": [], "genres": []}}
            sent.append(body)
            return True, {}

        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=db), \
             patch.object(MusicArtistEnhancer, "_local_lyrics_store", return_value=None), \
             patch.object(MusicArtistEnhancer, "_read_audio_tags", return_value={"title": "新标题"}), \
             patch.object(MusicArtistEnhancer, "_music_api", side_effect=fake_api):
            p.refresh_metadata(["tg"], "token")
        self.assertEqual(sent[0]["album"], "原专辑")


class HeavyScanMutexTests(unittest.TestCase):
    def setUp(self):
        mae._invalidate_scan_cache()
        self.addCleanup(mae._invalidate_scan_cache)

    def test_concurrent_scan_returns_busy(self):
        p = MusicArtistEnhancer()
        entered, release = threading.Event(), threading.Event()
        results = {}

        def slow_scan(full=False, limit=0):
            entered.set()
            release.wait(3)
            return {"items": [], "drifted": 0}

        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=None), \
             patch.object(MusicArtistEnhancer, "scan_metadata_drift", side_effect=slow_scan), \
             patch.object(MusicArtistEnhancer, "scan_missing_years",
                          side_effect=lambda after_id=None: {"items": []}) as years:
            worker = threading.Thread(target=lambda: results.update(
                first=p.handle_request("GET", "/metadata-drift", {"full": "1"})))
            worker.start()
            self.assertTrue(entered.wait(2))
            code, busy = p.handle_request("GET", "/metadata-drift", {"full": "1"})
            self.assertEqual(code, 200)
            self.assertFalse(busy["ok"])
            self.assertTrue(busy["busy"])
            code, busy_years = p.handle_request("GET", "/missing-years", {})
            self.assertTrue(busy_years["busy"])
            years.assert_not_called()
            release.set()
            worker.join(3)
        self.assertTrue(results["first"][1]["ok"])

    def test_result_cached_briefly_and_invalidated_by_writes(self):
        p = MusicArtistEnhancer()
        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=None), \
             patch.object(MusicArtistEnhancer, "scan_metadata_drift",
                          return_value={"items": [], "drifted": 0}) as scan:
            p.handle_request("GET", "/metadata-drift", {"full": "1"})
            _, second = p.handle_request("GET", "/metadata-drift", {"full": "1"})
            self.assertEqual(scan.call_count, 1)
            self.assertTrue(second["data"]["cached"])
            # 刷新写入后缓存作废
            mae._invalidate_scan_cache()
            p.handle_request("GET", "/metadata-drift", {"full": "1"})
            self.assertEqual(scan.call_count, 2)
            # 缓存过期
            with patch.object(mae, "SCAN_CACHE_TTL", 0):
                p.handle_request("GET", "/metadata-drift", {"full": "1"})
            self.assertEqual(scan.call_count, 3)

    def test_errors_are_not_cached(self):
        p = MusicArtistEnhancer()
        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=None), \
             patch.object(MusicArtistEnhancer, "scan_missing_years",
                          return_value={"error": "未找到飞牛音乐数据库"}) as scan:
            p.handle_request("GET", "/missing-years", {})
            p.handle_request("GET", "/missing-years", {})
        self.assertEqual(scan.call_count, 2)


class MusicWebInfoTests(_MusicFixture):
    def test_artists_and_status_expose_music_web_base(self):
        for path in ("/artists", "/status"):
            with self.subTest(path=path):
                code, data = self.patch.handle_request("GET", path, {})
                self.assertEqual(code, 200)
                web = data["music_web"]
                self.assertEqual(web["http_port"], 5666)
                self.assertEqual(web["https_port"], 5667)
                self.assertEqual(web["cover_path"], "/music/api/v1/static/cover")


if __name__ == "__main__":
    unittest.main(verbosity=2)
