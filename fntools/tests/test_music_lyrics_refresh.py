"""Contract tests use real SQLite shards, not mocked persistence."""
import codecs
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))
from patches.music_lyrics_refresh import LocalLyricsStore, MAX_CONTENT_BYTES


@contextmanager
def database(path):
    conn = sqlite3.connect(path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


class TestLocalLyricsStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "music.db"
        self.shards = self.root / "lyrics"
        self.shards.mkdir()
        self.audio = self.root / "Track.m4a"
        self.audio.write_bytes(b"audio")
        self.sidecar = self.root / "TRACK.LRC"
        self.sidecar.write_text("[00:01.00]新外置", encoding="utf-8")
        self.store = LocalLyricsStore(self.db, self.shards, self.root / "backups")
        with database(self.db) as conn:
            conn.executescript("""
                CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT NOT NULL UNIQUE, audio_file_id INTEGER);
                CREATE TABLE lyric (id INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT NOT NULL UNIQUE,
                    track_id INTEGER NOT NULL, source INTEGER NOT NULL, stored_guid TEXT,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE user_track_lyric_preference (user_id INTEGER, track_id INTEGER, lyric_id INTEGER);
                CREATE TABLE user_track_lyric_offset (user_id INTEGER, track_id INTEGER, lyric_id INTEGER, offset_ms INTEGER);
                INSERT INTO track VALUES (7, 'track-guid', 4);
                INSERT INTO user_track_lyric_preference VALUES (3, 7, 10);
                INSERT INTO user_track_lyric_offset VALUES (3, 7, 10, 120);
            """)
            conn.execute("INSERT INTO audio_file VALUES (4, ?)", (str(self.audio),))
            for i, source in enumerate((1, 2, 3, 4)):
                conn.execute("INSERT INTO lyric(id,guid,track_id,source,stored_guid) VALUES (?,?,?,?,?)",
                             (10+i, f"lyric-{i}", 7, source, f"{i:x}" + "a"*31))
        for i in range(4):
            with database(self.shards / f"lyric-{i:02x}.db") as conn:
                conn.execute("CREATE TABLE lyric_content (guid TEXT PRIMARY KEY NOT NULL, content BLOB NOT NULL, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP) WITHOUT ROWID")
                conn.execute("INSERT INTO lyric_content(guid,content) VALUES (?,?)", (f"{i:x}"+"a"*31, b"old"))

    def tearDown(self):
        self.temp.cleanup()

    def plan(self, **kwargs):
        return self.store.inspect("track-guid", self.audio, "[00:01.00]新内嵌", **kwargs)

    def content(self, index):
        with database(self.shards / f"lyric-{index:02x}.db") as conn:
            return conn.execute("SELECT content FROM lyric_content").fetchone()[0]

    def set_content(self, index, value):
        with database(self.shards / f"lyric-{index:02x}.db") as conn:
            conn.execute("UPDATE lyric_content SET content=?", (value,))

    def snapshot(self):
        with database(self.db) as conn:
            return {t: conn.execute(f'SELECT * FROM "{t}"').fetchall() for t in
                    ("track", "lyric", "user_track_lyric_preference", "user_track_lyric_offset")}

    def test_apply_preserves_all_ids_and_settings_and_other_sources(self):
        before = self.snapshot()
        plan = self.plan()
        self.assertEqual(len(plan["changes"]), 2)
        self.assertEqual(plan["issues"], [])
        self.assertEqual(self.content(0), b"old")  # inspect never writes
        res = self.store.apply(plan)
        self.assertEqual(res["updated"], 2)
        self.assertEqual(res["issues"], [])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.content(0), "[00:01.00]新内嵌".encode())
        self.assertEqual(self.content(1), "[00:01.00]新外置".encode())
        self.assertEqual((self.content(2), self.content(3)), (b"old", b"old"))
        journal = json.loads(Path(res["backup"]).read_text())
        self.assertEqual(journal["changes"][0]["old"]["type"], "blob")
        self.assertNotIn("old_content", journal["changes"][0])
        self.assertEqual(self.plan()["changes"], [])
        self.assertEqual(self.store.apply(self.plan())["updated"], 0)

    def test_restore_preserves_old_sqlite_type(self):
        self.set_content(0, "old text")
        res = self.store.apply(self.plan())
        self.assertEqual(self.store.restore(res["backup"])["updated"], 2)
        self.assertEqual(self.content(0), "old text")
        self.assertEqual(self.content(1), b"old")

    def test_restore_journal_handles_partial_commit_and_is_idempotent(self):
        plan = self.plan()
        backup = self.store._backup(plan)
        self.set_content(0, plan["changes"][0]["new_content"])
        result = self.store.restore(backup)
        self.assertEqual(result["updated"], 1)
        self.assertEqual((self.content(0), self.content(1)), (b"old", b"old"))
        self.assertEqual(self.store.restore(backup)["updated"], 0)

    def test_rebound_audio_file_refuses_update(self):
        plan = self.plan()
        with database(self.db) as conn:
            conn.execute("INSERT INTO audio_file VALUES (5, 'elsewhere.m4a')")
            conn.execute("UPDATE track SET audio_file_id=5 WHERE id=7")
        self.assertEqual(self.store.apply(plan)["updated"], 0)
        self.assertEqual((self.content(0), self.content(1)), (b"old", b"old"))

    def test_restore_does_not_overwrite_later_changes(self):
        res = self.store.apply(self.plan())
        self.set_content(1, b"later")
        undone = self.store.restore(res["backup"])
        self.assertEqual(undone["updated"], 0)
        self.assertTrue(undone["issues"])
        self.assertEqual(self.content(0), "[00:01.00]新内嵌".encode())
        self.assertEqual(self.content(1), b"later")

    def test_file_changes_invalidate_plan(self):
        for file in (self.audio, self.sidecar):
            plan = self.plan()
            file.write_bytes(b"changed")
            result = self.store.apply(plan)
            self.assertEqual(result["updated"], 0)
            self.assertTrue(result["issues"])
            self.assertEqual((self.content(0), self.content(1)), (b"old", b"old"))

    def test_signature_covers_upstream_tag_read(self):
        sig = LocalLyricsStore.file_signature(self.audio)
        self.audio.write_bytes(b"changed")
        plan = self.plan(audio_signature=sig)
        self.assertEqual(plan["changes"], [])
        self.assertTrue(plan["issues"])

    def test_content_and_identity_changes_invalidate_all_updates(self):
        plan = self.plan()
        self.set_content(1, b"later")
        self.assertEqual(self.store.apply(plan)["updated"], 0)
        self.assertEqual(self.content(0), b"old")
        self.set_content(1, b"old")
        plan = self.plan()
        with database(self.db) as conn:
            conn.execute("UPDATE lyric SET guid='changed' WHERE id=11")
        self.assertEqual(self.store.apply(plan)["updated"], 0)
        self.assertEqual(self.content(0), b"old")

    def test_ambiguity_shared_content_and_unknown_schema_fail_closed(self):
        extra = self.root / "Track.txt"
        extra.write_text("ambiguous")
        plan = self.plan()
        self.assertEqual([c["source"] for c in plan["changes"]], [1])
        self.assertTrue(any("不唯一" in x for x in plan["issues"]))
        extra.unlink()
        with database(self.db) as conn:
            conn.execute("INSERT INTO lyric(guid,track_id,source,stored_guid) VALUES ('shared',7,4,?)", ("0"+"a"*31,))
        self.assertEqual([c["source"] for c in self.plan()["changes"]], [2])
        with database(self.db) as conn:
            conn.execute("ALTER TABLE lyric ADD COLUMN unknown TEXT")
        self.assertEqual(self.plan()["changes"], [])

    def test_music_1_1_19_lyric_path_column_is_supported(self):
        # 飞牛音乐 1.1.19（sqlite_v5.sql）给 lyric 表追加了 path TEXT 列。
        with database(self.db) as conn:
            conn.execute("ALTER TABLE lyric ADD COLUMN path TEXT")
            conn.execute("CREATE INDEX idx_lyric_path ON lyric (path)")
        res = self.store.apply(self.plan())
        self.assertEqual(res["updated"], 2)
        self.assertEqual(res["issues"], [])
        self.assertEqual(self.content(1), "[00:01.00]新外置".encode())

    def test_lyric_path_must_point_at_the_sidecar_being_written(self):
        with database(self.db) as conn:
            conn.execute("ALTER TABLE lyric ADD COLUMN path TEXT")
            conn.execute("UPDATE lyric SET path=? WHERE source=2", (str(self.sidecar),))
        plan = self.plan()
        self.assertEqual(sorted(c["source"] for c in plan["changes"]), [1, 2])
        with database(self.db) as conn:
            conn.execute("UPDATE lyric SET path=? WHERE source=2", (str(self.root / "other.lrc"),))
        self.assertEqual(self.store.apply(plan)["updated"], 0)
        plan = self.plan()
        self.assertEqual([c["source"] for c in plan["changes"]], [1])
        self.assertTrue(any("不一致" in x for x in plan["issues"]))
        with database(self.db) as conn:
            conn.execute("ALTER TABLE lyric DROP COLUMN path")
            conn.execute("ALTER TABLE lyric ADD COLUMN path INTEGER")
        self.assertEqual(self.plan()["changes"], [])

    def test_multiple_same_source_keeps_that_source(self):
        with database(self.db) as conn:
            conn.execute("INSERT INTO lyric(guid,track_id,source,stored_guid) VALUES ('second',7,1,?)", ("4"+"a"*31,))
        plan = self.plan()
        self.assertEqual([c["source"] for c in plan["changes"]], [2])
        self.assertTrue(any("多个" in x for x in plan["issues"]))

    def test_new_sidecar_after_inspect_invalidates_apply(self):
        plan = self.plan()
        (self.root / "Track.txt").write_text("new")
        self.assertEqual(self.store.apply(plan)["updated"], 0)

    def test_missing_empty_and_unsupported_encoding_preserve_old(self):
        self.sidecar.unlink()
        plan = self.store.inspect("track-guid", self.audio, None)
        self.assertEqual(plan["changes"], [])
        self.assertEqual(len(plan["issues"]), 2)
        for raw in (b"", b"\xff\xfe\x01", b"\xff\x80", b"x"*(MAX_CONTENT_BYTES+1)):
            self.sidecar.write_bytes(raw)
            plan = self.store.inspect("track-guid", self.audio, "")
            self.assertEqual(plan["changes"], [])
            self.assertTrue(plan["issues"])
        for raw in (codecs.BOM_UTF8 + "新".encode(), "新".encode("utf-16")):
            self.sidecar.write_bytes(raw)
            plan = self.store.inspect("track-guid", self.audio, None)
            self.assertEqual(plan["changes"][0]["new_content"], "新".encode())

    def test_absent_source_reports_new_lyrics_without_creating_records(self):
        with database(self.db) as conn:
            conn.execute("DELETE FROM lyric WHERE source IN (1,2)")
        plan = self.plan()
        self.assertEqual(plan["changes"], [])
        self.assertEqual(len(plan["issues"]), 2)
        self.sidecar.unlink()
        plan = self.store.inspect("track-guid", self.audio, "")
        self.assertEqual(plan["issues"], [])

    def test_missing_db_is_not_created(self):
        self.db.unlink()
        self.assertEqual(self.plan()["changes"], [])
        self.assertFalse(self.db.exists())

    def test_partial_failure_is_compensated_after_durable_backup(self):
        connect = self.store._connect
        write_content = self.store._write_content
        backup = self.store._backup
        begins = []

        def track_locks(path, readonly=False):
            conn = connect(path, readonly=readonly)
            if not readonly:
                conn.set_trace_callback(lambda sql: begins.append(path.name) if sql == "BEGIN IMMEDIATE" else None)
            return conn

        def save_backup(plan):
            with database(self.db) as contender:
                contender.execute("PRAGMA busy_timeout=0")
                contender.execute("BEGIN IMMEDIATE")
            return backup(plan)

        def write(conn, change, before, after):
            self.assertTrue(list((self.root / "backups").glob("*.json")))
            with database(self.db) as contender:
                contender.execute("PRAGMA busy_timeout=0")
                with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                    contender.execute("BEGIN IMMEDIATE")
            if change["source"] == 2 and after == "new":
                raise sqlite3.OperationalError("injected failure")
            write_content(conn, change, before, after)

        plan = self.plan()
        plan["changes"].reverse()
        with (patch.object(self.store, "_connect", side_effect=track_locks),
              patch.object(self.store, "_backup", side_effect=save_backup),
              patch.object(self.store, "_write_content", side_effect=write)):
            result = self.store.apply(plan)
        self.assertEqual(begins, ["music.db", "lyric-00.db", "lyric-01.db", "lyric-00.db"])
        self.assertEqual(result["updated"], 0)
        self.assertTrue(result["recovered"])
        self.assertTrue(result["backup"])
        self.assertEqual((self.content(0), self.content(1)), (b"old", b"old"))

    def test_failed_restore_reapplies_committed_change_under_main_write_lock(self):
        result = self.store.apply(self.plan())
        write_content = self.store._write_content

        def write(conn, change, before, after):
            if after == "new":
                with database(self.db) as contender:
                    contender.execute("PRAGMA busy_timeout=0")
                    with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                        contender.execute("BEGIN IMMEDIATE")
            if change["source"] == 2 and after == "old":
                raise sqlite3.OperationalError("injected restore failure")
            write_content(conn, change, before, after)

        with patch.object(self.store, "_write_content", side_effect=write):
            restored = self.store.restore(result["backup"])
        self.assertEqual(restored["updated"], 0)
        self.assertTrue(restored["recovered"])
        self.assertTrue(any("歌词回滚失败" in issue for issue in restored["issues"]))
        self.assertEqual(self.content(0), "[00:01.00]新内嵌".encode())
        self.assertEqual(self.content(1), "[00:01.00]新外置".encode())

    def test_compensation_failure_reports_remaining_update(self):
        original = self.store._write_content
        def write(conn, change, before, after):
            if change["source"] == 2 or after == "old":
                raise sqlite3.OperationalError("injected failure")
            original(conn, change, before, after)
        with patch.object(self.store, "_write_content", side_effect=write):
            result = self.store.apply(self.plan())
        self.assertEqual(result["updated"], 1)
        self.assertFalse(result["recovered"])
        self.assertTrue(any("补偿失败" in x for x in result["issues"]))
        self.assertEqual(self.content(1), b"old")

    def test_backup_failure_prevents_any_write(self):
        with patch("patches.music_lyrics_refresh._fs.fsync_dir", side_effect=OSError("disk full")):
            result = self.store.apply(self.plan())
        self.assertEqual(result["updated"], 0)
        self.assertIsNone(result["backup"])
        self.assertTrue(any("歌词备份写入失败" in issue and "disk full" in issue for issue in result["issues"]))
        self.assertEqual(list((self.root / "backups").iterdir()), [])
        self.assertEqual((self.content(0), self.content(1)), (b"old", b"old"))

    def test_malformed_backup_reports_read_failure(self):
        backup = self.root / "bad-lyrics-backup.json"
        backup.write_text("[]", encoding="utf-8")
        result = self.store.restore(backup)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["backup"], str(backup))
        self.assertIn("歌词备份读取失败", result["issues"][0])


if __name__ == "__main__":
    unittest.main()
