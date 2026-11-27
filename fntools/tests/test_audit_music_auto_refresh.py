"""审计回归（2026-10-25）：自动刷新元数据的重试策略、日志去重与检测间隔。"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from patches import music_auto_refresh as mar
from patches.music_auto_refresh import MusicFileWatcher


class AutoRefreshRetryPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = self.root / "music.db"
        self.audio = self.root / "song.flac"
        self.audio.write_bytes(b"audio")
        self.lyric = self.root / "song.lrc"
        self.lyric.write_text("old", encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.executescript("""
                CREATE TABLE audio_file(id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE track(id INTEGER PRIMARY KEY, guid TEXT, audio_file_id INTEGER, is_cue INT);
            """)
            connection.execute("INSERT INTO audio_file VALUES(1, ?)", (str(self.audio),))
            connection.execute("INSERT INTO track VALUES(1, 'g', 1, 0)")
        self.now = 1000.0
        self.service = SimpleNamespace(
            _find_music_db=lambda: self.db,
            refresh_metadata=Mock(return_value={"refreshed": 0, "failed": [{"error": "x"}]}))
        self.watcher = MusicFileWatcher(self.service, self.root / "state.json",
                                        clock=lambda: self.now)
        self.addCleanup(self.watcher.stop)

    def poll(self, after=0):
        self.now += after
        return self.watcher.poll_once("token")

    def make_pending(self):
        self.poll()
        self.lyric.write_text("new", encoding="utf-8")
        self.poll()

    def test_default_interval_is_300_seconds(self):
        self.assertEqual(mar.DEFAULT_INTERVAL, 300)
        self.assertEqual(self.watcher.current_interval(), 300)
        dynamic = MusicFileWatcher(self.service, self.root / "s2.json",
                                   interval_provider=lambda: 45)
        self.assertEqual(dynamic.current_interval(), 45)
        broken = MusicFileWatcher(self.service, self.root / "s3.json", interval=120,
                                  interval_provider=Mock(side_effect=ValueError))
        self.assertEqual(broken.current_interval(), 120)

    def test_exponential_backoff_then_give_up_and_flag_manual(self):
        self.make_pending()
        delays = []
        self.now += 5
        for _ in range(mar.MAX_ATTEMPTS):
            before = self.service.refresh_metadata.call_count
            self.watcher.poll_once("token")
            self.assertEqual(self.service.refresh_metadata.call_count, before + 1)
            pending = self.watcher._pending.get("g")
            if pending is None:
                break
            delay = pending["retry_at"] - self.now
            delays.append(delay)
            # 退避未到不重试
            self.now += delay - 1
            self.watcher.poll_once("token")
            self.assertEqual(self.service.refresh_metadata.call_count, before + 1)
            self.now += 1
        self.assertEqual(delays[:4], [60, 120, 240, 480])
        self.assertTrue(all(d <= mar.MAX_BACKOFF_SECONDS for d in delays))
        self.assertEqual(self.service.refresh_metadata.call_count, mar.MAX_ATTEMPTS)
        status = self.watcher.status()
        self.assertEqual(status["needs_attention_count"], 1)
        self.assertEqual(status["needs_attention"][0]["attempts"], mar.MAX_ATTEMPTS)
        self.assertIn("手动", status["error"])
        # 放弃后不再自动处理
        self.poll(mar.MAX_BACKOFF_SECONDS * 2)
        self.poll(mar.MAX_BACKOFF_SECONDS * 2)
        self.assertEqual(self.service.refresh_metadata.call_count, mar.MAX_ATTEMPTS)
        # 文件再次变化：重新进入自动流程
        self.lyric.write_text("newer", encoding="utf-8")
        self.service.refresh_metadata.return_value = {"refreshed": 1, "metadata_refreshed": 1}
        self.poll()
        self.poll(5)
        self.assertEqual(self.service.refresh_metadata.call_count, mar.MAX_ATTEMPTS + 1)
        status = self.watcher.status()
        self.assertEqual(status["needs_attention_count"], 0)
        self.assertEqual(status["error"], "")

    def test_backoff_is_capped(self):
        watcher = MusicFileWatcher(self.service, self.root / "cap.json", clock=lambda: self.now,
                                   backoff_seconds=60, max_backoff_seconds=200, max_attempts=10)
        pending = {"snapshot": {}, "attempts": 5}
        watcher._record_failure("g", pending, {"guid": "g", "error": "e"}, 0)
        self.assertEqual(pending["retry_at"], 200)

    def test_warn_only_on_first_failure_and_on_give_up(self):
        with patch.object(mar._log, "warn") as warn:
            self.make_pending()
            self.now += 5
            for _ in range(mar.MAX_ATTEMPTS):
                self.watcher.poll_once("token")
                pending = self.watcher._pending.get("g")
                if pending is None:
                    break
                self.now = pending["retry_at"]
        messages = [c.args[0] for c in warn.call_args_list]
        self.assertEqual(len(messages), 2, messages)
        self.assertIn("将在 60 秒后重试", messages[0])
        self.assertIn("已停止自动处理", messages[1])

    def test_partial_issue_logged_once_and_not_retried(self):
        self.service.refresh_metadata.return_value = {
            "refreshed": 0, "metadata_refreshed": 1, "lyric_issues": [{"guid": "g"}]}
        with patch.object(mar._log, "warn") as warn:
            self.make_pending()
            status = self.poll(5)
            self.poll(3600)
            self.poll(3600)
        self.assertEqual(self.service.refresh_metadata.call_count, 1)
        self.assertEqual(status["issues_count"], 1)
        self.assertEqual(warn.call_count, 1)

    def test_unchanged_baseline_is_not_rewritten(self):
        self.poll()
        state = self.root / "state.json"
        stamp = state.stat().st_mtime_ns
        with patch.object(self.watcher, "_persist", wraps=self.watcher._persist) as persist:
            for _ in range(3):
                self.poll(300)
            persist.assert_not_called()
        self.assertEqual(state.stat().st_mtime_ns, stamp)


class AutoRefreshIntervalConfigTests(unittest.TestCase):
    def test_interval_from_config_with_bounds(self):
        from patches import music_features as mf
        for raw, expected in ((None, 300), ("", 300), ("abc", 300), (0, 300), (-5, 300),
                              (10, 30), (600, 600), ("900", 900), (10 ** 9, 86400)):
            with self.subTest(raw=raw), \
                 patch.object(mf._store.CONFIG, "get", return_value=raw):
                self.assertEqual(mf.auto_refresh_interval(), expected)
        patch_obj = mf.MusicAutoRefresh
        self.assertIn(mf.AUTO_REFRESH_INTERVAL_KEY, patch_obj.meta.config_schema)
        self.assertEqual(patch_obj.meta.config_schema[mf.AUTO_REFRESH_INTERVAL_KEY]["default"], 300)


if __name__ == "__main__":
    unittest.main()
