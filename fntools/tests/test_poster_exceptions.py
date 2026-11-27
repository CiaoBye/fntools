#!/usr/bin/env python3
"""Regression tests for the read-only poster exception list and targeted retries."""
import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from clients.emby import EmbyItem
from patches import emby_poster_sync as sync


class PosterExceptionTests(unittest.TestCase):
    def setUp(self):
        self.worker = sync.EmbyPosterSync()
        self.cfg = {"media_token": "media-secret", "emby_token": "emby-secret",
                    "image_types": ["Primary", "Logo"]}
        self.state = {"enabled": True}
        self.emby, self.media = Mock(), Mock()
        self.emby.virtual_folders.return_value = [
            {"name": "影视", "locations": ["/source/movies"]},
            {"name": "榜单", "locations": ["/source/rankings"]},
        ]
        self.media.mdb_libraries.return_value = [{"title": "影视", "dirs": ["/source/movies"]}]
        self.media.check_token.return_value = (True, "")
        self.items = []
        self.entries = []
        self.emby.items.side_effect = lambda **kwargs: list(self.items)
        self.emby.item.side_effect = lambda item_id: next((i for i in self.items if i.id == item_id), None)
        self.emby.download_image.return_value = (b"\xff\xd8\xffimage", "image/jpeg")
        self.mock(self.worker, "_emby", return_value=self.emby)
        self.mock(self.worker, "_media", return_value=self.media)
        self.mock(self.worker, "fetch_media_entries", side_effect=lambda _: list(self.entries))
        self.write_image = self.mock(self.worker, "_write_image", return_value={"ok": True})
        self.mock(sync, "_log")
        self.mock(sync._store.CONFIG, "all", side_effect=lambda: copy.deepcopy(self.cfg))
        self.mock(sync._store, "patch_state", side_effect=lambda _: copy.deepcopy(self.state))
        self.set_state = self.mock(sync._store, "set_patch_state",
                                   side_effect=lambda _, **values: self.state.update(values))
        self.mock(sync._store, "update_patch_mapping", side_effect=self.update_state_mapping)

    def mock(self, obj, name, **kwargs):
        active = patch.object(obj, name, **kwargs)
        self.addCleanup(active.stop)
        return active.start()

    def update_state_mapping(self, _, field, key, entry):
        self.state.setdefault(field, {})[key] = entry

    def movie(self, item_id, name, *, directory="movies", extension="mkv", tmdb="", images=None):
        item = EmbyItem(item_id, name, "Movie", f"/source/{directory}/{item_id}.{extension}",
                        {"Primary": "v1"} if images is None else images,
                        provider_ids={"Tmdb": tmdb} if tmdb else {})
        self.items.append(item)
        return item

    def query(self, **filters):
        status, result = self.worker.handle_request("POST", "/exceptions", filters)
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"], result)
        return result

    def retry(self, item_id, target_guid):
        return self.worker.handle_request("POST", "/retry-exception",
                                          {"id": item_id, "target_guid": target_guid})

    def failure(self, item, **values):
        self.state.setdefault("last_result", {}).setdefault("errors", []).append(
            {"id": item.id, "name": item.name, "error": "Primary: failed", **values})

    def test_reports_all_items_with_paging_and_scope_without_writing(self):
        for i in range(205):
            self.movie(f"missing-{i:03}", f"Missing {i:03}")
        self.movie("matched", "Matched", tmdb="50")
        self.movie("duplicate", "Matched", directory="rankings", extension="strm", tmdb="50")
        self.movie("strm", "STRM only", directory="rankings", extension="strm")
        self.movie("outside", "Outside", directory="rankings")
        self.movie("empty", "No image", images={})
        self.movie("ambiguous", "Ambiguous")
        self.entries = [{"guid": "matched-fn", "title": "Matched", "trim_id": "tm50"},
                        {"guid": "ambiguous-1", "title": "Ambiguous"},
                        {"guid": "ambiguous-2", "title": "Ambiguous"}]

        result = self.query(refresh=True, library="影视", reason="unmatched", page_size=25, page=9)
        self.assertEqual(result["checked"], 211)
        self.assertEqual(result["total"], 205)
        self.assertEqual(result["rows"][-1]["id"], "missing-204")
        self.assertEqual(result["counts"], {"ambiguous": 1, "unmatched": 205, "no_image": 1})
        rankings = self.query(library="榜单")
        self.assertEqual(rankings["counts"], {"outside_library": 1, "duplicate": 1, "strm": 1})
        self.assertEqual(rankings["libraries"], ["影视", "榜单"])
        self.emby.items.assert_called_once()
        self.assertTrue(self.emby.items.call_args.kwargs["strict"])
        self.set_state.assert_not_called()
        self.write_image.assert_not_called()

    def test_index_keeps_existing_match_rules_and_candidate_order(self):
        items = [
            self.movie("1", "Title", tmdb="42"),
            self.movie("2", "Title (2020)"),
            self.movie("3", "Wrong Title"),
            self.movie("4", "Duplicate", tmdb="10"),
            self.movie("5", "Irrelevant"),
        ]
        items[-1].provider_ids["Imdb"] = "tt123"
        entries = [
            {"guid": "conflict", "trim_id": "tm21", "title": "Title"},
            {"guid": "match-by-path", "title": "Different", "path": "/dir/tmdbid=42/file.mkv"},
            {"guid": "match-by-yearless-title", "title": "Title (2020)"},
            {"guid": "match-by-directory", "title": "Otherwise different", "path": "/other/3.mkv"},
            {"guid": "duplicate-a", "trim_id": "tm10", "title": "Duplicate"},
            {"guid": "irrelevant", "title": "Other"},
            {"guid": "duplicate-b", "trim_id": "tm10", "title": "Duplicate"},
            {"guid": "match-by-imdb", "imdb_id": "TT123", "title": "IMDb title"},
        ]
        for item in items:
            with self.subTest(id=item.id):
                full = self.worker._match_media_item(item, self.media, entries=entries)
                candidates = self.worker._matching_candidates(item, entries, self.worker._matching_index(entries))
                self.assertEqual(full, self.worker._match_media_item(item, self.media, entries=candidates))

    def test_recent_failures_include_legacy_seasons_and_offline_rows(self):
        failed = self.movie("m", "Failed")
        show = EmbyItem("show", "Show", "Series", "/source/movies/show", {"Primary": "series"})
        season = EmbyItem("s", "Season #1", "Season", series_id=show.id, index_number=1)
        self.items.extend([show, season])
        self.entries.extend([{"guid": "m-target", "title": "Failed"}, {"guid": "show-target", "title": "Show"}])
        self.failure(failed, images=["Primary"], target_guid="m-target")
        self.failure(season)
        self.state["last_scan_errors"] = [{"error": "Error for http://emby:8096?api_key=emby-secret"}]
        result = self.query()
        self.assertEqual(result["counts"], {"sync_failed": 1, "season_failed": 1, "scan_failed": 1})
        by_reason = {row["reason"]: row for row in result["rows"]}
        self.assertTrue(by_reason["sync_failed"]["retryable"])
        self.assertEqual(by_reason["season_failed"]["library"], "影视")
        self.assertFalse(by_reason["season_failed"]["retryable"])
        self.assertNotIn("emby-secret", by_reason["scan_failed"]["detail"])
        self.emby.virtual_folders.side_effect = sync.EmbyFetchError("Emby offline")
        result = self.query(refresh=True)
        self.assertIn("Emby offline", result["warning"])
        self.assertFalse(any(row["retryable"] for row in result["rows"]))
        self.assertEqual(result["counts"]["season_failed"], 1)
        self.assertTrue(self.query()["warning"])

    def test_only_failed_image_is_retried_and_state_clears_on_success(self):
        movie = self.movie("10", "Failed", images={"Primary": "p", "Logo": "l"})
        self.entries = [{"guid": "m-target", "title": movie.name}]
        self.failure(movie, error="Logo: upload failed", images=["Logo"], target_guid="m-target")
        self.state["emby_tags"] = {movie.id: {"tags": {"Primary": "p", "Logo": "old"}}}
        self.state["poll_pending"] = [movie.id]
        self.assertTrue(self.query()["rows"][0]["retryable"])
        status, result = self.retry(movie.id, "m-target")
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["synced"], ["Logo"])
        self.emby.download_image.assert_called_once()
        self.assertEqual(self.emby.download_image.call_args.args, (movie.id, "Logo"))
        self.assertEqual(self.state["emby_tags"][movie.id]["tags"], {"Primary": "p", "Logo": "l"})
        self.assertEqual(self.state["poll_pending"], [])
        self.assertEqual(self.query()["total"], 0)
        self.assertEqual(self.retry(movie.id, "m-target")[0], 409)

    def test_refuses_changed_target_ambiguous_scope_disabled_and_bad_ids(self):
        movie = self.movie("1", "Failed")
        self.entries = [{"guid": "m-target", "title": movie.name}]
        self.failure(movie, images=["Primary"], target_guid="m-target")
        self.assertEqual(self.retry("../1", "m-target")[0], 400)
        self.assertEqual(self.retry(movie.id, "m-other")[0], 409)
        self.entries[0]["guid"] = "m-other"
        self.assertEqual(self.retry(movie.id, "m-target")[0], 409)
        self.entries = [{"guid": "m-target", "title": movie.name}, {"guid": "duplicate", "title": movie.name}]
        self.assertEqual(self.retry(movie.id, "m-target")[0], 409)
        self.entries.pop()
        movie.path = "/source/rankings/1.mkv"
        self.assertEqual(self.retry(movie.id, "m-target")[0], 409)
        self.state["enabled"] = False
        self.assertEqual(self.retry(movie.id, "m-target")[0], 409)
        self.write_image.assert_not_called()

    def test_legacy_diagnose_is_still_sampled_under_original_route(self):
        self.movie("1", "Match")
        self.entries = [{"guid": "match-fn", "title": "Match"}]
        self.emby.test.return_value = (True, "Server")
        status, result = self.worker.handle_request("POST", "/diagnose", {})
        self.assertEqual(status, 200)
        self.assertEqual(result["emby"]["sampled"], 1)
        self.assertEqual(result["samples"]["matched"][0]["target"], "Match")
        self.set_state.assert_not_called()


if __name__ == "__main__":
    unittest.main()
