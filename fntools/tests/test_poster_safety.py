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

    def test_movie_trim_id_uses_tm_prefix(self):
        entry = {"guid": "right", "title": "完全不同", "type": "Movie", "trim_id": "tm100"}
        self.assertEqual(self.match([entry])["guid"], "right")
        # 被识别成别的片子（tm 前缀的 ID 不同）时，不能再靠同名兜底写进去
        self.assertIsNone(self.match([{"guid": "wrong", "title": "Same title",
                                      "type": "Movie", "trim_id": "tm200"}]))

    def test_duplicate_identity_is_reported_as_ambiguous(self):
        entries = [{"guid": "a", "title": "小城之春", "trim_id": "tm100", "ancestor_name": "A2_华语电影"},
                   {"guid": "b", "title": "小城之春", "trim_id": "tm100", "ancestor_name": "A1_欧美电影"}]
        target, reason = self.worker._match_media_item(self.item, None, entries=entries)
        self.assertIsNone(target)
        self.assertIn("tmdb=100", reason)
        self.assertIn("A1_欧美电影", reason)
        result = self.worker.sync_item(self.item, cfg={"image_types": ["Primary"]},
                                       emby=Mock(), media=None, entries=entries)
        self.assertTrue(result["unmatched"])
        self.assertTrue(result["ambiguous"])
        result = self.worker.sync_item(self.item, cfg={"image_types": ["Primary"]},
                                       emby=Mock(), media=None, entries=[{"guid": "x", "title": "Other", "trim_id": "tm9"}])
        self.assertFalse(result["ambiguous"])
        self.assertEqual(result["message"], sync.MEDIA_NOT_FOUND)

    def test_tmdb_marker_must_match_the_complete_number(self):
        self.item.provider_ids = {"Tmdb": "12"}
        self.assertIsNone(self.match([{"guid": "wrong", "title": "Other {tmdbid=123}"}]))
        self.assertEqual(self.match([{"guid": "right", "title": "Other {tmdbid=12}"}])["guid"], "right")

    def test_svg_logo_is_skipped_not_failed_and_poster_still_syncs(self):
        item = EmbyItem(id="9944", name="Good Will Hunting", item_type="Movie",
                        provider_ids={"Tmdb": "489"},
                        image_tags={"Primary": "p1", "Logo": "l1"})
        emby = Mock()
        emby.image_url.return_value = "http://emby/img"
        emby.download_image.side_effect = lambda _id, kind, **kw: (
            (b"<?xml version='1.0'?><svg/>", "image/svg+xml") if kind == "Logo"
            else (b"\xff\xd8\xff" + b"0" * 20, "image/jpeg"))
        with patch.object(self.worker, "_match_media_item", return_value=({"guid": "g", "name": "x"}, "")), \
             patch.object(self.worker, "_write_image", return_value={"ok": True}) as write:
            r = self.worker.sync_item(item, cfg={"image_types": ["Primary", "Logo"]},
                                      emby=emby, media=None, entries=[])
        self.assertEqual(r["synced"], ["Primary"])
        self.assertEqual(r["skipped"], ["Logo"])
        self.assertNotIn("errors", r)
        self.assertEqual(write.call_count, 1)

    def test_strm_list_duplicates_do_not_override_real_library_items(self):
        real = EmbyItem(id="3899", name="一一", item_type="Movie", provider_ids={"Tmdb": "25538"},
                        path="/Media/Link/Filmlink/华语电影/一一 (2000)/一一.mkv")
        shadow = EmbyItem(id="3968", name="一一", item_type="Movie", provider_ids={"Tmdb": "25538"},
                          path="/Media/Link/Filmlist/电影100/一一--724f.strm")
        only_in_list = EmbyItem(id="1", name="独有", item_type="Movie", provider_ids={"Tmdb": "7"},
                                path="/Media/Link/Filmlist/电影100/独有.strm")
        tv = EmbyItem(id="9", name="一一", item_type="Series", provider_ids={"Tmdb": "25538"},
                      path="/Media/Link/TVlink/x.strm")
        kept, dropped = sync.drop_list_duplicates([shadow, real, only_in_list, tv])
        self.assertEqual([i.id for i in kept], ["3899", "1", "9"])
        self.assertEqual([i.id for i in dropped], ["3968"])

    def test_strm_items_are_never_synced_even_without_real_twin(self):
        only_in_list = EmbyItem(id="1813", name="蓝白红三部曲之红", item_type="Movie",
                                provider_ids={"Tmdb": "110"}, image_tags={"Primary": "p"},
                                path="/Media/Link/Filmlist/电影100/Red.strm")
        self.assertFalse(sync._is_syncable(only_in_list))
        r = self.worker.sync_item(only_in_list, cfg={"image_types": ["Primary"]},
                                  emby=Mock(), media=None, entries=[])
        self.assertEqual(r["synced"], [])
        self.assertNotIn("unmatched", r)
        emby = Mock()
        emby.item.return_value = only_in_list
        with patch.object(self.worker, "_emby", return_value=emby), \
             patch.object(self.worker, "_media"), \
             patch.object(sync, "parse_webhook",
                          return_value=Mock(event="item.update", item_id="1813", name="红")), \
             patch.object(self.worker, "sync_item") as sync_item:
            self.assertTrue(self.worker._handle_webhook_inner({})["ok"])
        sync_item.assert_not_called()

    def test_library_dirs_match_by_trailing_components_only(self):
        same = sync._same_dir
        parts = sync._path_parts
        self.assertTrue(same(parts("/Media/Link/Filmlink/欧美电影"),
                             parts("/vol2/1000/Media/Link/Filmlink/欧美电影/")))
        self.assertTrue(same(parts("D:\\Media\\欧美电影"), parts("/vol1/Media/欧美电影")))
        self.assertFalse(same(parts("/Media/Link/Filmlink/欧美电影2"),
                              parts("/vol2/1000/Media/Link/Filmlink/欧美电影")))
        self.assertFalse(same(parts("/"), parts("/vol1")))
        # 只有末级一级相同太宽泛，不能当成同一个库目录
        self.assertFalse(same(parts("/Media"), parts("/vol1/x/Media")))
        self.assertFalse(same(parts("/Movies"), parts("/vol1/1000/Movies")))
        self.assertTrue(same(parts("/Movies"), parts("/Movies/")))

    def test_webhook_outside_shared_libraries_is_ignored(self):
        item = EmbyItem(id="9", name="片单", item_type="Movie", image_tags={"Primary": "p"},
                        path="/Media/Link/Filmlist/电影100/X/X.mkv")
        emby = Mock()
        emby.item.return_value = item
        emby.virtual_folders.return_value = [
            {"name": "A1", "locations": ["/Media/Link/Filmlink/欧美电影"]},
            {"name": "电影100", "locations": ["/Media/Link/Filmlist/电影100"]}]
        media = Mock()
        media.mdb_libraries.return_value = [{"guid": "1", "title": "A1",
                                             "dirs": ["/vol2/1000/Media/Link/Filmlink/欧美电影"]}]
        with patch.object(self.worker, "_emby", return_value=emby), \
             patch.object(self.worker, "_media", return_value=media), \
             patch.object(sync, "parse_webhook",
                          return_value=Mock(event="item.update", item_id="9", name="片单")), \
             patch.object(self.worker, "sync_item") as sync_item:
            r = self.worker._handle_webhook_inner({})
        self.assertTrue(r["ok"])
        self.assertIn("不在飞牛影视也有的媒体库", r["message"])
        sync_item.assert_not_called()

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
