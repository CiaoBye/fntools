"""Refuse ambiguous identities and wait/cancel in-flight poster writes on disable."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from clients.emby import EmbyItem
from core.patch import PatchContext
from patches import emby_poster_sync as sync


class PosterSafetyTests(unittest.TestCase):
    def setUp(self):
        self.worker = sync.EmbyPosterSync()
        self.worker._stop_worker()
        self.item = EmbyItem(id="source", name="Same title", item_type="Movie",
                             provider_ids={"Tmdb": "100"}, image_tags={"Primary": "new"})
        self.addCleanup(self.worker._stop_worker)
        active = patch.object(sync, "_log")
        active.start(); self.addCleanup(active.stop)

    def match(self, entries):
        return self.worker._find_media_item(self.item, None, entries=entries)

    def test_explicit_identity_conflict_cannot_fall_back_to_title_or_path(self):
        self.item.path = "/source/folder"
        self.assertIsNone(self.match([{"guid": "wrong", "title": "Same title",
                                      "trim_id": "tt200", "path": "/target/folder"}]))

    def test_tmdb_marker_must_match_the_complete_number(self):
        self.item.provider_ids = {"Tmdb": "12"}
        self.assertIsNone(self.match([{"guid": "wrong", "title": "Other {tmdbid=123}"}]))
        self.assertEqual(self.match([{"guid": "right", "title": "Other {tmdbid=12}"}])["guid"], "right")

    def test_movie_and_tv_same_tmdb_number_do_not_match(self):
        entries = [{"guid": "tv", "title": "TV", "type": "tv", "trim_id": "tt100"},
                   {"guid": "movie", "title": "Movie", "type": "movie", "trim_id": "tt100"}]
        self.assertEqual(self.match(entries)["guid"], "movie")
        self.assertIsNone(self.match(entries[:1]))

    def test_multiple_matching_id_or_titles_are_refused(self):
        self.assertIsNone(self.match([{"guid": str(n), "trim_id": "tt100"} for n in range(2)]))
        self.item.provider_ids = {}
        self.assertIsNone(self.match([{"guid": str(n), "title": "Same title"} for n in range(2)]))

    def test_different_year_remakes_are_refused(self):
        self.item.provider_ids = {}
        self.item.name = "Same title (2024)"
        self.assertIsNone(self.match([{"guid": "old", "title": "Same title (1980)"}]))

    def test_conflicting_imdb_rejects_otherwise_matching_tmdb(self):
        self.item.provider_ids["Imdb"] = "tt12345"
        self.assertIsNone(self.match([{"guid": "wrong", "trim_id": "tt100", "imdb_id": "tt99999"}]))

    def test_disable_waits_for_download_and_cancels_upload(self):
        entered, release = threading.Event(), threading.Event()
        emby = Mock()
        emby.items.return_value = [self.item]
        def download(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return b"image", "image/png"
        emby.download_image.side_effect = download
        cfg = {"poll_interval": 300, "first_run_mode": "sync", "image_types": ["Primary"]}
        state = {"enabled": True}
        outcomes = []
        with patch.object(sync._store.CONFIG, "all", return_value=cfg), \
             patch.object(sync._store, "patch_state", side_effect=lambda _: dict(state)), \
             patch.object(sync._store, "set_patch_state", side_effect=lambda _, **kw: state.update(kw)), \
             patch.object(self.worker, "_emby", return_value=emby), \
             patch.object(self.worker, "_media", return_value=Mock()), \
             patch.object(self.worker, "fetch_media_entries", return_value=[{"guid": "target", "trim_id": "tt100"}]), \
             patch.object(self.worker, "_write_image") as write:
            self.worker._start_worker()
            self.assertTrue(entered.wait(2))
            thread = sync.EmbyPosterSync._thread
            disabling = threading.Thread(target=lambda: outcomes.append(self.worker.revert(PatchContext())))
            disabling.start()
            self.assertTrue(sync.EmbyPosterSync._stop_flag.wait(2))
            self.assertTrue(disabling.is_alive())
            release.set()
            disabling.join(3)
            self.assertFalse(disabling.is_alive() or thread.is_alive())
            self.assertTrue(outcomes[0].ok)
            self.assertFalse(state["enabled"])
            write.assert_not_called()

    def test_stop_timeout_does_not_claim_success_or_start_another_worker(self):
        thread = Mock()
        thread.is_alive.return_value = True
        with patch.object(sync.EmbyPosterSync, "_thread", thread), \
             patch.object(sync.EmbyPosterSync, "_stop_flag", threading.Event()):
            self.assertFalse(self.worker.revert(PatchContext()).ok)
            self.assertIs(sync.EmbyPosterSync._thread, thread)
            with self.assertRaises(RuntimeError):
                self.worker._start_worker()

    def test_cancelled_startup_timer_does_not_scan(self):
        stop = threading.Event(); stop.set()
        with patch.object(self.worker, "poll_once") as poll:
            self.worker._initial_scan(stop)
        poll.assert_not_called()


if __name__ == "__main__":
    unittest.main()
