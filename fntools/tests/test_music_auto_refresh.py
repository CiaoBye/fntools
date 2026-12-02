"""Real file/SQLite tests for stable, conservative background music refresh."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from patches import music_auto_refresh as auto
from patches.music_auto_refresh import MusicFileWatcher


class MusicFileWatcherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = self.root / "music.db"
        self.audio = self.root / "song.m4a"
        self.audio.write_bytes(b"audio")
        self.lyric = self.root / "SONG.LRC"
        self.lyric.write_text("old", encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.executescript("""
                CREATE TABLE audio_file(id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE track(id INTEGER PRIMARY KEY, guid TEXT, audio_file_id INTEGER, is_cue INT);
            """)
            connection.execute("INSERT INTO audio_file VALUES(1, ?)", (str(self.audio),))
            connection.execute("INSERT INTO track VALUES(1, 'track-guid', 1, 0)")
        self.now = 100.0
        self.service = SimpleNamespace(_find_music_db=lambda: self.db,
            refresh_metadata=Mock(return_value={"refreshed": 1, "metadata_refreshed": 1,
                "lyrics_updated": 2, "failed": [], "lyric_issues": [], "missing_names": []}))
        self.state = self.root / "state.json"
        self.watcher = self.make_watcher()
        self.addCleanup(self.watcher.stop)

    def make_watcher(self, **options):
        return MusicFileWatcher(self.service, self.state, clock=lambda: self.now, **options)

    def poll(self, after=0, token="token-secret"):
        self.now += after
        return self.watcher.poll_once(token)

    def change(self):
        self.lyric.write_text("[00:24]new lyrics", encoding="utf-8")

    def test_first_poll_persists_baseline_without_refresh_or_token(self):
        self.assertEqual(self.poll(token="")["baseline_count"], 1)
        saved = json.loads(self.state.read_text())
        self.assertIn(str(self.lyric), saved["files"]["track-guid"]["sidecars"])
        self.assertNotIn("token-secret", self.state.read_text())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.service.refresh_metadata.assert_not_called()

    def test_unchanged_files_never_call_refresh(self):
        self.poll()
        self.poll(30)
        self.poll(30)
        self.service.refresh_metadata.assert_not_called()
        self.assertEqual(self.watcher.status()["pending"], 0)

    def test_two_stable_observations_and_delay_then_exactly_one_refresh(self):
        self.poll()
        self.change()
        self.assertEqual(self.poll()["pending"], 1)
        self.poll(4)
        self.service.refresh_metadata.assert_not_called()
        result = self.poll(1)
        self.service.refresh_metadata.assert_called_once_with(["track-guid"], "token-secret")
        self.assertEqual(result["last_result"]["lyrics_updated"], 2)
        self.assertEqual(result["pending"], 0)
        self.poll(30)
        self.service.refresh_metadata.assert_called_once()

    def test_continuous_writes_restart_stability_delay(self):
        self.poll()
        self.change()
        self.poll()
        self.lyric.write_text("changed again", encoding="utf-8")
        self.poll(5)
        self.service.refresh_metadata.assert_not_called()
        self.poll(5)
        self.service.refresh_metadata.assert_called_once()

    def test_ctime_detects_equal_length_content_with_preserved_mtime(self):
        self.poll()
        previous = self.audio.stat()
        time.sleep(0.002)
        self.audio.write_bytes(b"other")
        os.utime(self.audio, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.poll()
        self.poll(5)
        self.service.refresh_metadata.assert_called_once()

    def test_new_tracks_and_cue_tracks_are_not_refreshed(self):
        self.poll()
        other = self.root / "new.mp3"
        other.write_bytes(b"new")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO audio_file VALUES(2, ?)", (str(other),))
            connection.execute("INSERT INTO track VALUES(2, 'new-guid', 2, 0)")
            connection.execute("INSERT INTO track VALUES(3, 'cue-guid', 2, 1)")
        self.assertEqual(self.poll()["baseline_count"], 2)
        self.poll(30)
        self.service.refresh_metadata.assert_not_called()

    def test_restart_uses_persisted_baseline_and_detects_changes_during_downtime(self):
        self.poll()
        self.change()
        self.watcher = self.make_watcher()
        self.addCleanup(self.watcher.stop)
        self.assertEqual(self.poll()["pending"], 1)
        self.poll(5)
        self.service.refresh_metadata.assert_called_once()

    def test_missing_lyric_and_audio_preserve_baseline(self):
        self.poll()
        original = self.state.read_text()
        self.lyric.unlink()
        self.assertIn("外置歌词", self.poll()["error"])
        self.poll(30)
        self.audio.unlink()
        result = self.poll()
        self.assertEqual(result["error"], "")
        self.assertEqual(result["missing_files"], 1)
        self.assertEqual(self.state.read_text(), original)
        self.service.refresh_metadata.assert_not_called()

    def test_missing_audio_or_directory_is_skipped_without_failure_or_warning(self):
        self.poll()
        original = self.state.read_text()
        self.audio.unlink()
        with patch("patches.music_auto_refresh._log.warn") as warning:
            for after in (0, 30):
                result = self.poll(after)
                self.assertEqual(result["missing_files"], 1)
                self.assertEqual(result["last_result"]["missing_files"], 1)
                self.assertEqual(result["last_result"]["failed_count"], 0)
                self.assertEqual(result["error"], "")
            warning.assert_not_called()
        self.assertEqual(self.state.read_text(), original)
        self.service.refresh_metadata.assert_not_called()
        with patch.object(self.watcher, "_directory_sidecars", side_effect=FileNotFoundError("gone")):
            result = self.poll(30)
            self.assertEqual(result["missing_files"], 1)
            self.assertEqual(result["last_result"]["failed_count"], 0)
        self.assertEqual(self.state.read_text(), original)

    def test_directory_read_error_does_not_advance_baseline(self):
        self.poll()
        original = self.state.read_text()
        self.change()
        with patch.object(self.watcher, "_directory_sidecars", side_effect=PermissionError("unreadable")):
            self.assertIn("读取文件失败", self.poll(30)["error"])
        self.assertEqual(self.state.read_text(), original)
        self.service.refresh_metadata.assert_not_called()

    def test_failure_retries_after_backoff(self):
        self.lyric.write_text("original", encoding="utf-8")
        self.poll()
        original = self.state.read_text()
        self.change()
        self.poll()
        self.service.refresh_metadata.return_value = {"refreshed": 0, "failed": ["problem"]}
        self.assertIn("未全部成功", self.poll(5)["error"])
        self.assertEqual(self.state.read_text(), original)
        self.poll(59)
        self.assertEqual(self.service.refresh_metadata.call_count, 1)
        self.service.refresh_metadata.return_value = {"refreshed": 1, "lyrics_updated": 1}
        self.assertEqual(self.poll(1)["pending"], 0)
        self.assertEqual(self.service.refresh_metadata.call_count, 2)

    def test_partial_results_advance_baseline_and_record_issue_without_retry(self):
        # 元数据已刷新、只剩歌词 / 名称问题时：推进基线、单独记录，不再重试（审计修复）
        for issue in ("lyric_issues", "missing_names"):
            with self.subTest(issue=issue):
                self.state.unlink(missing_ok=True)
                self.watcher = self.make_watcher()
                self.addCleanup(self.watcher.stop)
                self.service.refresh_metadata.reset_mock()
                self.lyric.write_text("original", encoding="utf-8")
                self.poll()
                original = self.state.read_text()
                self.change()
                self.poll()
                self.service.refresh_metadata.return_value = {
                    "refreshed": 0 if issue == "lyric_issues" else 1,
                    "metadata_refreshed": 1, issue: ["problem"]}
                status = self.poll(5)
                self.assertEqual(status["pending"], 0)
                self.assertEqual(status["error"], "")
                self.assertEqual(status["issues_count"], 1)
                self.assertEqual(status["issues"][0][issue], ["problem"])
                self.assertNotEqual(self.state.read_text(), original)
                self.poll(3600)
                self.assertEqual(self.service.refresh_metadata.call_count, 1)

    def test_no_token_waits_without_losing_changes(self):
        self.poll()
        self.change()
        self.poll()
        self.assertIn("登录授权", self.poll(30, token="")["error"])
        self.service.refresh_metadata.assert_not_called()
        self.poll()
        self.service.refresh_metadata.assert_called_once()

    def test_file_changes_during_refresh_never_advance_baseline(self):
        self.poll()
        original = self.state.read_text()
        self.change()
        self.poll()
        def refresh(guids, token):
            self.lyric.write_text("changed during refresh", encoding="utf-8")
            return {"refreshed": 1}
        self.service.refresh_metadata.side_effect = refresh
        self.assertIn("继续变化", self.poll(5)["error"])
        self.assertEqual(self.state.read_text(), original)

    def test_directory_is_listed_once_for_unchanged_tracks_in_same_folder(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO track VALUES(2, 'second-guid', 1, 0)")
        with patch.object(self.watcher, "_directory_sidecars", wraps=self.watcher._directory_sidecars) as listing:
            self.poll()
            self.assertEqual(listing.call_count, 1)

    def test_limit_preserves_pending_tracks_for_next_poll(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO track VALUES(2, 'second-guid', 1, 0)")
        self.watcher = self.make_watcher(max_per_poll=1)
        self.addCleanup(self.watcher.stop)
        self.poll()
        self.change()
        self.poll()
        self.assertEqual(self.poll(5)["pending"], 1)
        self.assertEqual(self.service.refresh_metadata.call_count, 1)
        self.assertEqual(self.poll(30)["pending"], 0)
        self.assertEqual(self.service.refresh_metadata.call_count, 2)

    def test_stop_waits_for_inflight_track_and_prevents_next_write(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO track VALUES(2, 'second-guid', 1, 0)")
        self.poll()
        self.change()
        self.poll()
        self.now += 5
        entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
        def refresh(guids, token):
            entered.set()
            release.wait(3)
            return {"refreshed": 1}
        self.service.refresh_metadata.side_effect = refresh
        polling = threading.Thread(target=self.watcher.poll_once, args=("token-secret",))
        polling.start()
        self.assertTrue(entered.wait(1))
        stopper = threading.Thread(target=lambda: (self.watcher.stop(), stopped.set()))
        stopper.start()
        self.assertFalse(stopped.wait(0.03))
        release.set()
        polling.join(2)
        stopper.join(2)
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.service.refresh_metadata.call_count, 1)
        self.poll(30)
        self.assertEqual(self.service.refresh_metadata.call_count, 1)

    def test_worker_lifecycle_is_idempotent_and_restartable(self):
        self.watcher = self.make_watcher(interval=0.01)
        self.addCleanup(self.watcher.stop)
        self.watcher.start(lambda: "token-secret")
        first = self.watcher._thread
        self.watcher.start(lambda: "another-token")
        self.assertIs(self.watcher._thread, first)
        self.watcher.stop()
        self.assertFalse(first.is_alive())
        self.assertFalse(self.watcher.status()["running"])
        self.watcher.start(lambda: "token-secret")
        self.assertIsNot(self.watcher._thread, first)
        self.watcher.stop()
        self.service.refresh_metadata.assert_not_called()

    def test_stop_has_deadline_and_does_not_replace_busy_thread(self):
        entered, release = threading.Event(), threading.Event()
        def get_token():
            entered.set()
            release.wait(2)
            return "token-secret"
        self.watcher.start(get_token)
        first = self.watcher._thread
        try:
            self.assertTrue(entered.wait(1))
            with patch.object(auto, "STOP_TIMEOUT", 0.02):
                start = time.monotonic()
                self.watcher.stop()
                self.assertLess(time.monotonic() - start, 0.5)
                self.watcher.start(lambda: "new-token")
            self.assertIs(self.watcher._thread, first)
        finally:
            release.set()
            first.join(1)
        self.assertFalse(first.is_alive())
        self.service.refresh_metadata.assert_not_called()

    def test_worker_rechecks_activation_at_metadata_write(self):
        state = {"enabled": True, "worker_generation": 1, "worker_activation": 1}
        self.watcher = self.make_watcher(patch_id="music-auto-refresh")
        self.addCleanup(self.watcher.stop)
        writes = []
        def refresh(guids, token, *, can_write):
            state["enabled"] = False
            if can_write():
                writes.extend(guids)
            return {"refreshed": 0}
        self.service.refresh_metadata.side_effect = refresh
        with patch.object(auto.workers, "is_host", return_value=True), \
                patch.object(auto.workers.store, "patch_state", side_effect=lambda _: dict(state)):
            self.watcher._stop = auto.workers.Run("music-auto-refresh")
            self.poll()
            self.change()
            self.poll()
            self.poll(10)
            self.service.refresh_metadata.assert_called_once()
            self.assertEqual(writes, [])
            self.assertEqual(json.loads(self.state.read_text())["worker_activation"], 1)

    def test_worker_rebases_after_disable_but_retains_baseline_on_reapply(self):
        state = {"enabled": True, "worker_generation": 1, "worker_activation": 1}
        self.watcher = self.make_watcher(patch_id="music-auto-refresh")
        self.addCleanup(self.watcher.stop)
        with patch.object(auto.workers, "is_host", return_value=True), \
                patch.object(auto.workers.store, "patch_state", side_effect=lambda _: dict(state)):
            self.watcher._stop = auto.workers.Run("music-auto-refresh")
            self.poll()
            state["enabled"] = False
            self.change()
            self.poll()
            state.update(enabled=True, worker_generation=2, worker_activation=2)
            self.watcher._stop = auto.workers.Run("music-auto-refresh")
            self.poll()
            self.poll(10)
            self.service.refresh_metadata.assert_not_called()
            self.lyric.write_text("edited while enabled", encoding="utf-8")
            state["worker_generation"] = 3
            self.watcher._stop = auto.workers.Run("music-auto-refresh")
            self.poll()
            self.poll(10)
            self.service.refresh_metadata.assert_called_once()

    def test_explicit_reset_baselines_existing_difference_without_writing(self):
        self.poll()
        self.change()
        self.watcher.reset_baseline()
        self.assertEqual(self.watcher.status()["baseline_count"], 0)
        self.poll()
        self.poll(30)
        self.service.refresh_metadata.assert_not_called()
        self.assertEqual(self.watcher.status()["baseline_count"], 1)

    def test_idle_retains_last_success_and_backoff_retains_failure_status(self):
        self.poll()
        self.change()
        self.poll()
        success = self.poll(5)["last_success"]
        self.poll(30)
        self.assertEqual(self.watcher.status()["last_success"], success)
        self.lyric.write_text("another change", encoding="utf-8")
        self.poll()
        self.service.refresh_metadata.return_value = {"refreshed": 0, "failed": ["denied"]}
        failure = self.poll(5)["last_failure"]
        self.assertIn("未全部成功", self.poll(30)["error"])
        self.assertEqual(self.watcher.status()["last_failure"], failure)

    def test_failed_state_persistence_is_retried_on_unchanged_poll(self):
        persist = self.watcher._persist
        with patch.object(self.watcher, "_persist", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.poll()["error"])
        with patch.object(self.watcher, "_persist", wraps=persist) as save:
            self.poll(30)
            save.assert_called_once()
        self.assertEqual(json.loads(self.state.read_text())["files"].keys(), {"track-guid"})
        self.service.refresh_metadata.assert_not_called()


if __name__ == "__main__":
    unittest.main()
