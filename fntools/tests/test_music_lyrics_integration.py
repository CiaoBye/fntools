"""Exercise lyric-only drift and the authenticated metadata refresh entry point."""
import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from patches.music_artist_enhancer import MusicArtistEnhancer, _heavy_scan_lock
from patches.music_lyrics_refresh import LocalLyricsStore


class LyricsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "music.db"
        self.audio = self.root / "song.m4a"
        self.audio.write_bytes(b"audio")
        self.sidecar = self.root / "SONG.LRC"
        self.sidecar.write_text("[00:24.00]新歌词", encoding="utf-8")
        self.guid = "a" * 32
        self.stored = "6" * 32
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE artist(id INTEGER PRIMARY KEY,guid TEXT,name TEXT);
                CREATE TABLE genre(id INTEGER PRIMARY KEY,guid TEXT,name TEXT);
                CREATE TABLE album(id INTEGER PRIMARY KEY,guid TEXT,name TEXT);
                CREATE TABLE audio_file(id INTEGER PRIMARY KEY,path TEXT,size INTEGER);
                CREATE TABLE track(id INTEGER PRIMARY KEY,guid TEXT,audio_file_id INTEGER,
                    title TEXT,cover_guid TEXT,year INTEGER,is_cue INTEGER,
                    updated_at DATETIME,album_id INTEGER);
                CREATE TABLE track_artist(track_id INTEGER,artist_id INTEGER);
                CREATE TABLE track_genre(track_id INTEGER,genre_id INTEGER);
                CREATE TABLE lyric(id INTEGER PRIMARY KEY,guid TEXT,track_id INTEGER,
                    source INTEGER,stored_guid TEXT,created_at DATETIME,updated_at DATETIME);
            """)
            conn.execute("INSERT INTO audio_file VALUES(1,?,5)", (str(self.audio),))
            conn.execute("INSERT INTO track VALUES(7,?,1,'歌曲','cover',2020,0,datetime('now'),NULL)", (self.guid,))
            conn.execute("INSERT INTO lyric VALUES(8,?,7,2,?,datetime('now'),datetime('now'))", ("b" * 32, self.stored))
        self.shard = self.root / "lyric-06.db"
        with closing(sqlite3.connect(self.shard)) as conn, conn:
            conn.execute("CREATE TABLE lyric_content(guid TEXT PRIMARY KEY,content BLOB NOT NULL,created_at DATETIME) WITHOUT ROWID")
            conn.execute("INSERT INTO lyric_content VALUES(?,?,datetime('now'))", (self.stored, "旧歌词".encode()))
        self.store = LocalLyricsStore(self.db, self.root, self.root / "backups")
        self.svc = MusicArtistEnhancer()
        self.tags = {"title": "歌曲", "artist": "", "album": "", "genre": "", "year": "2020", "lyrics": ""}

    def test_sidecar_only_edit_is_found_even_when_audio_is_older(self):
        old = time.time() - 100
        os.utime(self.audio, (old, old))
        with patch.object(self.svc, "_find_music_db", return_value=self.db), \
             patch.object(self.svc, "_local_lyrics_store", return_value=self.store), \
             patch.object(self.svc, "_read_audio_tags", return_value=self.tags):
            result = self.svc.scan_metadata_drift()
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["drifted"], 1)
        self.assertEqual(result["items"][0]["diffs"][0]["field"], "外置歌词")
        self.assertEqual(result["lyric_issues"], [])

    def test_edit_just_before_db_second_boundary_is_not_skipped(self):
        # updated_at 只精确到秒：文件在入库记录前 0.5 秒被改，仍须进入检查。
        with closing(sqlite3.connect(self.db)) as conn, conn:
            db_ts = conn.execute("SELECT strftime('%s', updated_at) FROM track").fetchone()[0]
        edited = int(db_ts) - 0.5
        os.utime(self.audio, (edited - 100, edited - 100))
        os.utime(self.sidecar, (edited, edited))
        with patch.object(self.svc, "_find_music_db", return_value=self.db), \
             patch.object(self.svc, "_local_lyrics_store", return_value=self.store), \
             patch.object(self.svc, "_read_audio_tags", return_value=self.tags):
            result = self.svc.scan_metadata_drift()
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["drifted"], 1)

    def refresh(self, api):
        with patch.object(self.svc, "_find_music_db", return_value=self.db), \
             patch.object(self.svc, "_local_lyrics_store", return_value=self.store), \
             patch.object(self.svc, "_read_audio_tags", return_value=self.tags), \
             patch.object(self.svc, "_music_api", side_effect=api):
            return self.svc.refresh_metadata([self.guid], "test-token")

    def current(self):
        return {"track": {"guid": self.guid, "coverId": "cover-id", "discNo": 2,
                          "trackNo": 3, "year": 2020, "artists": [], "genres": []}}

    def content(self):
        with closing(sqlite3.connect(self.shard)) as conn:
            return conn.execute("SELECT content FROM lyric_content").fetchone()[0]

    def test_one_refresh_updates_lyrics_and_preserves_cover_fields(self):
        bodies = []
        def api(path, token, body=None):
            if body is None:
                return True, self.current()
            bodies.append(body)
            return True, None
        result = self.refresh(api)
        self.assertEqual(result["refreshed"], 1)
        self.assertEqual(result["lyrics_updated"], 1)
        self.assertEqual(result["lyric_issues"], [])
        self.assertEqual(bodies[0]["coverGUID"], "cover")
        self.assertEqual(bodies[0]["trackNo"], 3)
        self.assertEqual(self.content(), self.sidecar.read_bytes())
        self.assertTrue(Path(result["lyric_backups"][0]).is_file())

    def test_failed_or_mismatched_official_auth_does_not_write_lyrics(self):
        for response in ((False, "HTTP 401"), (True, {"track": {"guid": "other"}})):
            result = self.refresh(lambda *args: response)
            self.assertEqual(result["lyrics_updated"], 0)
            self.assertEqual(result["metadata_refreshed"], 0)
            self.assertTrue(result["failed"])
            self.assertEqual(self.content(), "旧歌词".encode())

    def test_failed_metadata_post_does_not_write_lyrics(self):
        result = self.refresh(lambda path, token, body=None:
                              (True, self.current()) if body is None else (False, "HTTP 500"))
        self.assertEqual(result["lyrics_updated"], 0)
        self.assertEqual(self.content(), "旧歌词".encode())

    def test_file_change_during_official_request_reports_partial_success(self):
        def api(path, token, body=None):
            if body is None:
                return True, self.current()
            self.sidecar.write_text("[00:25.00]后来的修改", encoding="utf-8")
            return True, None
        result = self.refresh(api)
        self.assertEqual(result["metadata_refreshed"], 1)
        self.assertEqual(result["refreshed"], 0)
        self.assertEqual(result["lyrics_updated"], 0)
        self.assertTrue(result["lyric_issues"])
        self.assertEqual(self.content(), "旧歌词".encode())

    def test_preserved_size_and_mtime_do_not_bypass_file_change_check(self):
        plan = self.store.inspect(self.guid, str(self.audio), "")
        original = self.sidecar.stat()
        self.sidecar.write_text("[00:24.00]后歌词", encoding="utf-8")
        self.assertEqual(self.sidecar.stat().st_size, original.st_size)
        os.utime(self.sidecar, ns=(original.st_atime_ns, original.st_mtime_ns))
        result = self.store.apply(plan)
        self.assertEqual(result["updated"], 0)
        self.assertTrue(result["issues"])
        self.assertEqual(self.content(), "旧歌词".encode())

    def test_tag_reader_returns_lyrics_but_rejects_changed_audio(self):
        payload = json.dumps({"format": {"tags": {"lyrics": "[00:24.00]新歌词", "title": "歌曲"}}})
        with patch("patches.music_artist_enhancer.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stdout=payload)):
            tags = self.svc._read_audio_tags(str(self.audio))
        self.assertEqual(tags["lyrics"], "[00:24.00]新歌词")
        def modify(*args, **kwargs):
            self.audio.write_bytes(b"replacement")
            return SimpleNamespace(returncode=0, stdout=payload)
        with patch("patches.music_artist_enhancer.subprocess.run", side_effect=modify):
            self.assertEqual(self.svc._read_audio_tags(str(self.audio)), {})

    def test_mp3_language_tag_is_read_and_conflicting_lyrics_are_reported(self):
        for values, expected in (({"lyrics-eng": "[00:01.00]新歌词"}, "[00:01.00]新歌词"),
                                 ({"lyrics-eng": "English", "lyrics-chi": "中文"}, None)):
            payload = json.dumps({"format": {"tags": values}})
            with patch("patches.music_artist_enhancer.subprocess.run",
                       return_value=SimpleNamespace(returncode=0, stdout=payload)):
                tags = self.svc._read_audio_tags(str(self.audio))
            self.assertEqual(tags["lyrics"], expected)
            self.assertEqual(bool(tags["_lyrics_issue"]), expected is None)

    def test_only_audio_stream_lyrics_are_used(self):
        payload = {"format": {}, "streams": [
            {"codec_type": "audio", "tags": {"lyrics": "[00:01.00]流歌词"}},
            {"codec_type": "video", "tags": {"lyrics": "封面字段"}},
        ]}
        with patch("patches.music_artist_enhancer.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload))):
            tags = self.svc._read_audio_tags(str(self.audio))
        self.assertEqual(tags["lyrics"], "[00:01.00]流歌词")

    def test_cue_subtrack_cannot_be_refreshed_as_whole_audio_file(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE track SET is_cue=1")
        def no_request(*args):
            self.fail("CUE refresh must not call metadata API")
        result = self.refresh(no_request)
        self.assertEqual(result["metadata_refreshed"], 0)
        self.assertTrue(result["failed"])
        plan = self.store.inspect(self.guid, str(self.audio), "")
        self.assertEqual(plan["changes"], [])
        self.assertTrue(plan["issues"])
        self.assertEqual(self.content(), "旧歌词".encode())

    def import_candidates(self, **body):
        with patch.object(self.svc, "_find_music_db", return_value=self.db):
            return self.svc.handle_request("POST", "/lyrics-import-candidates", body)

    def add_track(self, track_id, *, is_cue=0):
        audio = self.root / f"track-{track_id}.m4a"
        audio.write_bytes(b"audio")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO audio_file VALUES (?, ?, 5)", (track_id, str(audio)))
            conn.execute("INSERT INTO track VALUES (?, ?, ?, ?, NULL, NULL, ?, NULL, NULL)",
                         (track_id, f"{track_id:032x}", track_id, f"Track {track_id}", is_cue))
        return audio

    def test_import_candidates_are_paged_and_never_write_or_return_lyric_text(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE lyric SET source=3 WHERE track_id=7")
        self.add_track(20).with_suffix(".LRC").write_text("[00:00.01]绝不返回正文", encoding="utf-8")
        ambiguous = self.add_track(21)
        ambiguous.with_suffix(".lrc").write_text("[00:00.01]一", encoding="utf-8")
        ambiguous.with_suffix(".txt").write_text("[00:00.01]二", encoding="utf-8")
        self.add_track(22, is_cue=1).with_suffix(".lrc").write_bytes(b"cue only")
        self.add_track(23).with_suffix(".lrc").write_bytes(b"\x80\x80")
        txt_only = self.add_track(24)
        txt_only.with_suffix(".txt").write_bytes(b"txt only")
        before = self.db.read_bytes(), self.shard.read_bytes()

        status, first = self.import_candidates(limit=2)
        self.assertEqual(status, 200)
        self.assertEqual((first["checked"], first["next_cursor"]), (2, 21))
        self.assertEqual([item["title"] for item in first["items"]], ["Track 20"])
        self.assertIn("不唯一", first["issues"][0]["reason"])
        self.assertNotIn("绝不返回正文", json.dumps(first, ensure_ascii=False))

        status, second = self.import_candidates(cursor=first["next_cursor"], limit=2)
        self.assertEqual(status, 200)
        self.assertEqual((second["checked"], second["next_cursor"]), (2, None))
        self.assertEqual(second["items"], [])
        self.assertIn("编码", second["issues"][0]["reason"])
        self.assertEqual((self.db.read_bytes(), self.shard.read_bytes()), before)
        self.assertFalse((self.root / "backups").exists())

    def test_import_candidates_report_busy_invalid_and_unknown_schema(self):
        self.assertEqual(self.import_candidates(cursor=True)[0], 400)
        self.assertEqual(self.import_candidates(limit=251)[0], 400)
        with _heavy_scan_lock:
            self.assertEqual(self.import_candidates()[0], 409)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("ALTER TABLE lyric ADD COLUMN unsupported TEXT")
        status, result = self.import_candidates()
        self.assertEqual(status, 422)
        self.assertIn("表结构不兼容", result["error"])

    def test_import_candidates_are_not_cached_when_sidecar_changes(self):
        audio = self.add_track(20)
        self.assertEqual(self.import_candidates()[1]["items"], [])
        audio.with_suffix(".lrc").write_bytes(b"[00:00.01]lyrics")
        self.assertEqual(len(self.import_candidates()[1]["items"]), 1)


if __name__ == "__main__":
    unittest.main()
