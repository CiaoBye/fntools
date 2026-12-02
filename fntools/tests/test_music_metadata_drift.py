#!/usr/bin/env python3
"""飞牛音乐「元数据差异检测」测试套件。

背景：飞牛的「扫描音乐库」只做文件系统↔数据库的增删对比，
已入库文件一律跳过重新解析，因此在外部软件改完内嵌标签后
界面仍是旧值（NAS 实测确认）。本套件锁住检测逻辑的几条关键性质：
能发现真实差异、不把「顺序不同」误报成差异、快速模式确实跳过未改动文件。
"""

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from clients.http_ipv4 import NoRedirectHandler
from patches._music import metadata_sync, online_search
from patches.music_artist_enhancer import MusicArtistEnhancer


class TestMetadataDrift(unittest.TestCase):
    def setUp(self):
        self.patch = MusicArtistEnhancer()
        self.tmp = tempfile.mkdtemp(prefix="fntools-drift-test-")
        self.db_path = Path(self.tmp) / "music.db"
        self.media = Path(self.tmp) / "media"
        self.media.mkdir(parents=True, exist_ok=True)

        # 三首曲目，对应三种情形
        self.files = {}
        for name in ("a.flac", "b.flac", "c.flac"):
            f = self.media / name
            f.write_bytes(b"fake audio")
            self.files[name] = f

        self._init_db()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _init_db(self):
        now = int(time.time())
        with sqlite3.connect(str(self.db_path)) as conn:
            c = conn.cursor()
            c.executescript("""
                CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT);
                CREATE TABLE album (id INTEGER PRIMARY KEY, guid TEXT, name TEXT);
                CREATE TABLE genre (id INTEGER PRIMARY KEY, guid TEXT, name TEXT);
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT, size INTEGER);
                CREATE TABLE track (
                    id INTEGER PRIMARY KEY, guid TEXT, audio_file_id INTEGER, album_id INTEGER,
                    title TEXT, year INTEGER, is_cue INTEGER DEFAULT 0, updated_at TIMESTAMP
                );
                CREATE TABLE track_artist (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    track_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0);
                CREATE TABLE track_genre (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    track_id INTEGER, genre_id INTEGER);
            """)
            c.execute("INSERT INTO artist (id, guid, name) VALUES (1, 'ar-1', '腰')")
            c.execute("INSERT INTO artist (id, guid, name) VALUES (2, 'ar-2', '野外合作社')")
            c.execute("INSERT INTO album (id, guid, name) VALUES (10, 'al-10', '明日小城')")
            c.execute("INSERT INTO genre (id, guid, name) VALUES (20, 'ge-20', '摇滚')")
            c.execute("INSERT INTO genre (id, guid, name) VALUES (21, 'ge-21', '民谣')")

            for tid, (fname, title) in enumerate(
                    (("a.flac", "失语"), ("b.flac", "旧标题"), ("c.flac", "某曲")), start=1):
                c.execute("INSERT INTO audio_file (id, path, size) VALUES (?, ?, ?)",
                          (tid, str(self.files[fname]), 100))
                c.execute("INSERT INTO track (id, guid, audio_file_id, album_id, title, is_cue, updated_at)"
                          " VALUES (?, ?, ?, 10, ?, 0, datetime('now'))",
                          (tid, f"tr-{tid}", tid, title))
                c.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (?, 1, 0)", (tid,))
            c.execute("INSERT INTO track_genre (track_id, genre_id) VALUES (1, 20)")
            c.execute("INSERT INTO track_genre (track_id, genre_id) VALUES (2, 20)")
            c.execute("INSERT INTO track_genre (track_id, genre_id) VALUES (3, 20)")

    def _run(self, tags_by_name, full=False):
        """把文件名映射到预设标签，跑一次检测。"""
        def fake_tags(path):
            return tags_by_name.get(Path(path).name, {})
        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
             patch.object(MusicArtistEnhancer, "_read_audio_tags", side_effect=fake_tags):
            return self.patch.scan_metadata_drift(full=full)

    def test_全一致时不报差异(self):
        res = self._run({
            "a.flac": {"title": "失语", "artist": "腰", "album": "明日小城", "genre": "摇滚"},
            "b.flac": {"title": "旧标题", "artist": "腰", "album": "明日小城", "genre": "摇滚"},
            "c.flac": {"title": "某曲", "artist": "腰", "album": "明日小城", "genre": "摇滚"},
        }, full=True)
        self.assertEqual(res["drifted"], 0, f"不应有差异，实际：{res['items']}")
        self.assertEqual(res["checked"], 3)

    def test_能发现标题与风格差异(self):
        res = self._run({
            "a.flac": {"title": "失语", "artist": "腰", "album": "明日小城", "genre": "摇滚"},
            "b.flac": {"title": "新标题", "artist": "腰", "album": "明日小城", "genre": "民谣"},
            "c.flac": {"title": "某曲", "artist": "野外合作社", "album": "明日小城", "genre": "摇滚"},
        }, full=True)
        self.assertEqual(res["drifted"], 2)
        by_title = {i["title"]: i for i in res["items"]}
        fields_b = {d["field"] for d in by_title["旧标题"]["diffs"]}
        self.assertEqual(fields_b, {"标题", "风格"})
        fields_c = {d["field"] for d in by_title["某曲"]["diffs"]}
        self.assertEqual(fields_c, {"艺术家"})

    def test_能发现年份标签与曲库年份差异(self):
        res = self._run({
            "a.flac": {"title": "失语", "artist": "腰", "album": "明日小城",
                       "genre": "摇滚", "year": "2021"},
        }, full=True)
        self.assertEqual(res["drifted"], 1)
        self.assertEqual(res["items"][0]["title"], "失语")
        self.assertEqual(res["items"][0]["diffs"], [
            {"field": "年份", "db": "", "file": "2021"},
        ])

    def test_评论后文提及歌手旧专辑时不误判为当前发行年(self):
        """当前专辑标签有 2006，评论后文虽提到 1978 年发行旧作，也不能覆盖它。"""
        tags = {
            "date": "2006-03-06",
            "comment": (
                "★ 2006年第三张个人专辑\n\n"
                "David分别在1978年推出《David Gilmour》和1984年的《About Face》，"
                "睽违22年后第三张专辑《On An Island》终告问世。"
            ),
        }
        self.assertEqual(MusicArtistEnhancer._extract_audio_year(tags), "2006")

    def test_FLAC_DATE时间标签可解析年份而评论版权不参与(self):
        tags = {
            "DATE": "2008-09-25",
            "COMMENT": "2021年8月18日出版",
            "COPYRIGHT": "© 2021 某唱片公司",
        }
        self.assertEqual(MusicArtistEnhancer._extract_audio_year(tags), "2008")
        self.assertEqual(
            MusicArtistEnhancer._extract_audio_year({"comment": "2021年出版", "copyright": "2021"}),
            "",
        )

    def test_YEAR优先于ORIGINALYEAR且支持紧凑日期(self):
        """再版专辑同时带 YEAR 与 ORIGINALYEAR 时，与飞牛入库口径一致取 YEAR。"""
        self.assertEqual(MusicArtistEnhancer._extract_audio_year(
            {"YEAR": "2015", "ORIGINALYEAR": "1987"}), "2015")
        self.assertEqual(MusicArtistEnhancer._extract_audio_year(
            {"DATE": "2015", "ORIGINALDATE": "1987"}), "1987")
        self.assertEqual(MusicArtistEnhancer._extract_audio_year({"date": "20190301"}), "2019")
        self.assertEqual(MusicArtistEnhancer._extract_audio_year({"date": "201903"}), "")

    def test_缺失年份扫描只查空年份且支持入库水位(self):
        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
             patch.object(MusicArtistEnhancer, "_read_audio_year",
                          side_effect=lambda path: "2008" if Path(path).name == "b.flac" else ""):
            res = self.patch.scan_missing_years(after_id=1)
        self.assertEqual(res["checked"], 2)
        self.assertEqual(res["with_time_year"], 1)
        self.assertEqual(res["items"], [{"guid": "tr-2", "title": "旧标题", "year": "2008"}])

    def test_入库水位返回现存曲目最大ID(self):
        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path):
            self.assertEqual(self.patch.get_track_ingest_watermark(), {"max_track_id": 3})

    def test_艺术家顺序不同不算差异(self):
        """库里 group_concat 不保证顺序，顺序差异属展示细节，误报会淹没真实差异。"""
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (1, 2, 1)")
        res = self._run({
            "a.flac": {"title": "失语", "artist": "野外合作社 / 腰", "album": "明日小城", "genre": "摇滚"},
            "b.flac": {"title": "旧标题", "artist": "腰", "album": "明日小城", "genre": "摇滚"},
            "c.flac": {"title": "某曲", "artist": "腰", "album": "明日小城", "genre": "摇滚"},
        }, full=True)
        self.assertEqual(res["drifted"], 0, f"顺序差异被误报：{res['items']}")

    def test_快速模式跳过未改动的文件(self):
        """默认只查「文件 mtime 晚于库记录更新时间」的曲目：外部软件改完标签 mtime 必变。"""
        old = time.time() - 86400
        for f in self.files.values():
            os.utime(f, (old, old))          # 三个文件都很旧
        res = self._run({
            "b.flac": {"title": "新标题", "artist": "腰", "album": "明日小城", "genre": "摇滚"},
        }, full=False)
        self.assertEqual(res["checked"], 0, "快速模式不应检查 mtime 未更新的文件")
        self.assertEqual(res["drifted"], 0)

        # 把 b 的 mtime 刷新后再查，应恰好命中它
        os.utime(self.files["b.flac"], None)
        res2 = self._run({
            "b.flac": {"title": "新标题", "artist": "腰", "album": "明日小城", "genre": "摇滚"},
        }, full=False)
        self.assertEqual(res2["checked"], 1)
        self.assertEqual(res2["drifted"], 1)

    def test_读不出标签的文件不计入差异(self):
        """ffprobe 失败（不支持的格式/权限）返回空字典，不能据此判定「标签被清空了」。"""
        res = self._run({}, full=True)
        self.assertEqual(res["drifted"], 0)
        self.assertEqual(res["checked"], 3)

    def test_文件已删除时跳过而不报错(self):
        os.remove(self.files["a.flac"])
        res = self._run({}, full=True)
        self.assertGreaterEqual(res["skipped"], 1)
        self.assertEqual(res["drifted"], 0)



class TestMetadataRefresh(unittest.TestCase):
    """刷新走飞牛官方接口：只动元数据，不碰收藏 / 历史 / 歌单 / 封面。"""

    def setUp(self):
        self.patch = MusicArtistEnhancer()
        self.tmp = tempfile.mkdtemp(prefix="fntools-refresh-test-")
        self.db_path = Path(self.tmp) / "music.db"
        self.audio = Path(self.tmp) / "a.flac"
        self.audio.write_bytes(b"fake audio")
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.executescript("""
                CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT);
                CREATE TABLE genre (id INTEGER PRIMARY KEY, guid TEXT, name TEXT);
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE track (
                    id INTEGER PRIMARY KEY, guid TEXT, audio_file_id INTEGER,
                    title TEXT, cover_guid TEXT, year INTEGER,
                    is_cue INTEGER DEFAULT 0, updated_at TIMESTAMP
                );
            """)
            conn.execute("INSERT INTO artist (guid, name) VALUES ('AG-摇滚人', '腰')")
            conn.execute("INSERT INTO genre (guid, name) VALUES ('GG-摇滚', '摇滚')")
            conn.execute("INSERT INTO audio_file (id, path) VALUES (1, ?)", (str(self.audio),))
            conn.execute("INSERT INTO track (id, guid, audio_file_id, title, cover_guid)"
                         " VALUES (7, 'TG-1', 1, '旧标题', 'coverguid-1')")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, tags, current=None, token="tok"):
        calls = []
        current = current or {"track": {
            "guid": "TG-1", "coverId": "track_abc",
            "discNo": 1, "trackNo": 3, "year": 2019,
            "artists": [{"guid": "AG-摇滚人"}], "genres": [{"guid": "GG-摇滚"}],
        }}

        def fake_api(path, tk, body=None):
            calls.append({"path": path, "body": body, "token": tk})
            if body is None:
                return True, current
            return True, None

        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
             patch.object(MusicArtistEnhancer, "_read_audio_tags", return_value=tags), \
             patch.object(MusicArtistEnhancer, "_music_api", side_effect=fake_api):
            res = self.patch.refresh_metadata(["TG-1"], token)
        posts = [c for c in calls if c["body"] is not None]
        return res, posts

    def test_刷新时原样保留封面与曲序(self):
        """刷新元数据绝不能顺手清掉封面/碟号/曲号 —— 那些用户没改。"""
        res, posts = self._run({"title": "新标题", "artist": "腰", "album": "新专辑", "genre": "摇滚"})
        self.assertEqual(res["refreshed"], 1)
        body = posts[0]["body"]
        self.assertEqual(body["coverId"], "track_abc", "封面被清掉了")
        self.assertEqual(body["coverGUID"], "coverguid-1", "封面 GUID 被清掉了")
        self.assertEqual(body["discNo"], 1)
        self.assertEqual(body["trackNo"], 3)
        self.assertEqual(body["year"], 2019)
        self.assertEqual(body["title"], "新标题")
        self.assertEqual(body["album"], "新专辑")
        self.assertEqual(body["artistGUIDs"], ["AG-摇滚人"])
        self.assertEqual(body["genreGUIDs"], ["GG-摇滚"])

    def test_只按歌曲DATE时间标签读取年份并写回(self):
        """DATE 是本歌曲的时间字段；评论和版权中的年份必须忽略。"""
        payload = {
            "format": {"tags": {
                "title": "无嫫歌",
                "artist": "腰",
                "album": "新专辑",
                "genre": "摇滚",
                "date": "2008-09-25",
                "copyright": "© 2021 北京摩登天空文化发展有限公司",
                "comment": "2021年8月18日，专辑正式出版。",
            }}
        }
        calls = []

        def fake_api(path, token, body=None):
            calls.append({"path": path, "body": body})
            if body is None:
                return True, {"track": {
                    "guid": "TG-1", "coverId": "track_abc", "discNo": 1,
                    "trackNo": 3, "year": None, "artists": [], "genres": [],
                }}
            return True, None

        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
             patch("patches.music_artist_enhancer.subprocess.run",
                   return_value=SimpleNamespace(stdout=json.dumps(payload), returncode=0)), \
             patch.object(MusicArtistEnhancer, "_music_api", side_effect=fake_api):
            res = self.patch.refresh_metadata(["TG-1"], "tok")

        post = next(c["body"] for c in calls if c["body"] is not None)
        self.assertEqual(res["metadata_refreshed"], 1)
        self.assertEqual(post["year"], 2008)

    def test_缺失年份修复只补空年份并保留曲目其他字段(self):
        calls = []

        def fake_api(path, token, body=None):
            calls.append({"path": path, "body": body})
            if body is None:
                return True, {"track": {
                    "guid": "TG-1", "title": "旧标题", "album": "专辑",
                    "coverId": "cover-id", "discNo": 2, "trackNo": 4,
                    "year": None, "artists": [{"guid": "AG-摇滚人"}],
                    "genres": [{"guid": "GG-摇滚"}],
                }}
            return True, None

        def read_year(_path):
            with sqlite3.connect(str(self.db_path)) as conn:
                conn.execute("UPDATE track SET cover_guid = 'new-cover' WHERE guid = 'TG-1'")
            return "2008"

        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
             patch.object(MusicArtistEnhancer, "_read_audio_year", side_effect=read_year), \
             patch.object(MusicArtistEnhancer, "_music_api", side_effect=fake_api):
            result = self.patch.refresh_missing_years(["TG-1"], "tok")

        post = next(c["body"] for c in calls if c["body"] is not None)
        self.assertEqual(result["refreshed"], 1)
        self.assertEqual(post["year"], 2008)
        self.assertEqual(post["title"], "旧标题")
        self.assertEqual(post["artistGUIDs"], ["AG-摇滚人"])
        self.assertEqual(post["genreGUIDs"], ["GG-摇滚"])
        self.assertEqual(post["coverId"], "cover-id")
        self.assertEqual(post["coverGUID"], "new-cover")
        self.assertEqual(post["discNo"], 2)
        self.assertEqual(post["trackNo"], 4)

    def test_缺失年份修复拒绝其他曲目的响应(self):
        for payload in ({"track": {"guid": "TG-2"}}, {"track": ["TG-1"]}, ["TG-1"]):
            with self.subTest(payload=payload), \
                 patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
                 patch.object(MusicArtistEnhancer, "_read_audio_year", return_value="2008"), \
                 patch.object(MusicArtistEnhancer, "_music_api", return_value=(True, payload)) as music_api:
                result = self.patch.refresh_missing_years(["TG-1"], "tok")
                self.assertEqual(result["failed_count"], 1)
                self.assertEqual(result["refreshed"], 0)
                music_api.assert_called_once_with("/track/metadata?guid=TG-1", "tok")

    def test_刷新超过500个GUID会分批查询且不会重复写入(self):
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("INSERT INTO track (guid, audio_file_id, title) VALUES ('TG-2', 1, '第二首')")
        queries = []
        connect_ro = metadata_sync.connect_ro

        def trace_connection(*args, **kwargs):
            conn = connect_ro(*args, **kwargs)
            conn.set_trace_callback(queries.append)
            return conn

        def fake_api(path, _token, body=None):
            return (True, {"track": {"guid": path.split("=")[-1]}}) if body is None else (True, None)

        guids = ["TG-1", *(f"missing-{i}" for i in range(499)), "TG-2", "TG-1"]
        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
             patch.object(MusicArtistEnhancer, "_read_audio_tags", return_value={"title": "新标题"}), \
             patch.object(MusicArtistEnhancer, "_music_api", side_effect=fake_api), \
             patch.object(metadata_sync, "connect_ro", side_effect=trace_connection):
            result = self.patch.refresh_metadata(guids, "tok")
        self.assertEqual(result["requested"], 502)
        self.assertEqual(result["refreshed"], 2)
        track_queries = [query for query in queries if "WHERE t.guid IN" in query]
        self.assertEqual(len(track_queries), 2)
        self.assertNotIn("'TG-2'", track_queries[0])
        self.assertIn("'TG-2'", track_queries[1])

    def test_已有年份不被缺失年份修复覆盖(self):
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("UPDATE track SET year = 2021 WHERE guid = 'TG-1'")
        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
             patch.object(MusicArtistEnhancer, "_read_audio_year", return_value="2008"), \
             patch.object(MusicArtistEnhancer, "_music_api") as music_api:
            result = self.patch.refresh_missing_years(["TG-1"], "tok")
        music_api.assert_not_called()
        self.assertEqual(result["found"], 0)
        self.assertEqual(result["refreshed"], 0)

    def test_库里没有的艺术家不清空原值(self):
        """文件里写了库里不存在的艺术家时，应保留原有艺术家并回报该名字。"""
        res, posts = self._run({"title": "新标题", "artist": "某个新乐队", "genre": "新风格"})
        body = posts[0]["body"]
        self.assertEqual(body["artistGUIDs"], ["AG-摇滚人"], "原有艺术家被清空了")
        self.assertEqual(body["genreGUIDs"], ["GG-摇滚"], "原有风格被清空了")
        self.assertIn("某个新乐队", res["missing_names"])
        self.assertIn("新风格", res["missing_names"])

    def test_文件标签可完整解析时替换旧艺术家与风格(self):
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("INSERT INTO artist (guid, name) VALUES ('AG-新', '新歌手')")
            conn.execute("INSERT INTO genre (guid, name) VALUES ('GG-新', '新风格')")
        res, posts = self._run({
            "title": "新标题", "artist": "新歌手", "genre": "新风格",
        })
        self.assertEqual(res["refreshed"], 1)
        self.assertEqual(posts[0]["body"]["artistGUIDs"], ["AG-新"])
        self.assertEqual(posts[0]["body"]["genreGUIDs"], ["GG-新"])

    def test_缺少令牌时直接报错不调用接口(self):
        res, posts = self._run({"title": "x"}, token="")
        self.assertIn("error", res)
        self.assertEqual(posts, [], "没有令牌却仍然发起了调用")

    def test_刷新的曲目不存在时如实回报(self):
        with patch.object(MusicArtistEnhancer, "_find_music_db", return_value=self.db_path), \
             patch.object(MusicArtistEnhancer, "_read_audio_tags", return_value={"title": "x"}), \
             patch.object(MusicArtistEnhancer, "_music_api", return_value=(True, None)):
            res = self.patch.refresh_metadata(["不存在的GUID"], "tok")
        self.assertEqual(res["found"], 0)
        self.assertEqual(res["refreshed"], 0)

class TestMusicHttpBoundary(unittest.TestCase):
    def test_local_music_api_disables_proxies_and_redirects_and_caps_reads(self):
        response = io.BytesIO(b'{"code":0,"data":42}')
        response.read = Mock(wraps=response.read)
        with patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            self.assertEqual(metadata_sync.music_api("/track/metadata", "secret"), (True, 42))
        proxy, redirect = build_opener.call_args.args
        self.assertIsInstance(proxy, ProxyHandler)
        self.assertEqual(proxy.proxies, {})
        self.assertIsInstance(redirect, NoRedirectHandler)
        response.read.assert_called_once_with(metadata_sync.MUSIC_API_MAX_RESPONSE_BYTES + 1)
        self.assertTrue(response.closed)

    def test_music_api_rejects_oversize_response_and_closes_it(self):
        response = io.BytesIO(b"1234")
        with patch.object(metadata_sync, "MUSIC_API_MAX_RESPONSE_BYTES", 3), \
             patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            ok, error = metadata_sync.music_api("/track/metadata", "secret")
        self.assertFalse(ok)
        self.assertIn("大小限制", error)
        self.assertTrue(response.closed)

    def test_music_and_search_http_errors_are_closed(self):
        for request, result in (
            (lambda: metadata_sync.music_api("/track/metadata", "secret"), (False, "HTTP 302")),
            (lambda: online_search.search_qq_artists("歌手"), []),
        ):
            with self.subTest(result=result):
                response = io.BytesIO()
                error = HTTPError("http://example.org", 302, "Redirect", {}, response)
                with patch("urllib.request.build_opener") as build_opener:
                    build_opener.return_value.open.side_effect = error
                    self.assertEqual(request(), result)
                self.assertTrue(response.closed)

    def test_online_search_limits_response_and_disables_redirects_for_all_sources(self):
        searches = (online_search.search_kugou_artists, online_search.search_netease_artists,
                    online_search.search_qq_artists)
        for search in searches:
            with self.subTest(search=search.__name__):
                response = io.BytesIO(b"1234")
                response.read = Mock(wraps=response.read)
                with patch.object(online_search, "MAX_RESPONSE_BYTES", 3), \
                     patch("urllib.request.build_opener") as build_opener:
                    build_opener.return_value.open.return_value = response
                    self.assertEqual(search("歌手"), [])
                self.assertIsInstance(build_opener.call_args.args[0], NoRedirectHandler)
                response.read.assert_called_once_with(4)
                self.assertTrue(response.closed)


class TestMetadataDriftRoute(unittest.TestCase):
    """路由层的参数解析：曾因从 path 取 query 导致「全量检查」永远跑增量。"""

    def test_full_参数从_body_读取(self):
        """服务端把 query 合并进 body 后才分发，path 里已不含 query。

        回归背景：早先写成 `parse_qs(path.partition("?")[2])`，而传进来的 path 是
        剥离 query 后的子路径 —— 取到的永远是空，full 恒为 False，
        「全量检查」按钮点了只会跑增量，且返回体里 full=False。
        """
        p = MusicArtistEnhancer()
        seen = {}
        with patch.object(MusicArtistEnhancer, "scan_metadata_drift",
                          side_effect=lambda full=False, limit=0: seen.update(full=full, limit=limit) or {}):
            p.handle_request("GET", "/metadata-drift", {"full": "1", "limit": "5"})
        self.assertTrue(seen.get("full"), "full=1 未生效（参数被丢弃）")
        self.assertEqual(seen.get("limit"), 5)

    def test_缺失年份路由把扫描水位传给只读扫描(self):
        p = MusicArtistEnhancer()
        seen = {}
        with patch.object(MusicArtistEnhancer, "scan_missing_years",
                          side_effect=lambda after_id=None: seen.update(after_id=after_id) or {"items": []}):
            status, result = p.handle_request("GET", "/missing-years", {"after_id": "42"})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(seen["after_id"], 42)

    def test_入库水位路由返回曲目ID上界(self):
        p = MusicArtistEnhancer()
        with patch.object(MusicArtistEnhancer, "get_track_ingest_watermark",
                          return_value={"max_track_id": 17}):
            status, result = p.handle_request("GET", "/ingest-watermark", {})
        self.assertEqual(status, 200)
        self.assertEqual(result["data"]["max_track_id"], 17)

    def test_full_缺省时为增量模式(self):
        p = MusicArtistEnhancer()
        seen = {}
        with patch.object(MusicArtistEnhancer, "scan_metadata_drift",
                          side_effect=lambda full=False, limit=0: seen.update(full=full) or {}):
            p.handle_request("GET", "/metadata-drift", {})
        self.assertFalse(seen.get("full"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
