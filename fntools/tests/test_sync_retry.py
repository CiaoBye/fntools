#!/usr/bin/env python3
"""Regression tests for poll retries and complete library scans (no NAS calls)."""
import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "server"))
from clients.emby import EmbyClient, EmbyItem
from clients.media import ApiResponse
from patches import emby_poster_sync as sync


class PollRetryTests(unittest.TestCase):
    def setUp(self):
        self.worker = sync.EmbyPosterSync()
        self.cfg = {"image_types": ["Primary"], "first_run_mode": "sync",
                    "media_token": "test-token", "poll_interval": 0}
        self.state = {}
        self.items = [EmbyItem(id=str(n), name=f"Movie {n}", item_type="Movie",
                               image_tags={"Primary": "new"}) for n in range(75)]
        self.emby = Mock()
        self.emby.items.side_effect = lambda **kwargs: self.items
        for target, kwargs in [
            ("_emby", {"return_value": self.emby}),
            ("_media", {"return_value": Mock()}),
            ("fetch_media_entries", {"return_value": [{"guid": "target"}]}),
            ("sync_item", {"return_value": {"synced": ["Primary"]}}),
        ]:
            active = patch.object(self.worker, target, **kwargs)
            active.start()
            self.addCleanup(active.stop)
        for target, kwargs in [
            (sync._store.CONFIG, {"all": lambda: self.cfg}),
        ]:
            for name, value in kwargs.items():
                active = patch.object(target, name, side_effect=value)
                active.start()
                self.addCleanup(active.stop)
        active = patch.object(sync._store, "patch_state", side_effect=lambda _: copy.deepcopy(self.state))
        active.start()
        self.addCleanup(active.stop)
        active = patch.object(sync._store, "set_patch_state", side_effect=lambda _, **values: self.state.update(values))
        self.set_state = active.start()
        self.addCleanup(active.stop)
        active = patch.object(sync, "_log")
        active.start()
        self.addCleanup(active.stop)
        # 两边媒体库目录都能读到但对应不上 → 按全部条目匹配（读取失败则会中止本轮）。
        self.emby.virtual_folders.return_value = []
        self.worker._media.return_value.mdb_libraries.return_value = []
        for name, value in (("_retry_at", 0.0), ("_retry_count", 0)):
            active = patch.object(sync.EmbyPosterSync, name, value)
            active.start()
            self.addCleanup(active.stop)

    def test_more_than_fifty_changes_are_all_synced(self):
        result = self.worker.poll_once()
        self.assertEqual(len(result["synced"]), 75)
        self.assertEqual(len(self.state["emby_tags"]), 75)
        self.worker.fetch_media_entries.assert_called_once()
        self.worker.sync_item.reset_mock()
        self.assertEqual(self.worker.poll_once()["changed"], 0)
        self.worker.sync_item.assert_not_called()

    def _twin_items(self):
        real = EmbyItem(id="3899", name="一一", item_type="Movie", image_tags={"Primary": "real"},
                        provider_ids={"Tmdb": "25538"}, path="/Media/Link/Filmlink/华语电影/一一.mkv")
        shadow = EmbyItem(id="3968", name="一一", item_type="Movie", image_tags={"Primary": "badged"},
                          provider_ids={"Tmdb": "25538"}, path="/Media/Link/Filmlist/电影100/一一.strm")
        other = EmbyItem(id="1", name="其他", item_type="Movie", image_tags={"Primary": "o"},
                         provider_ids={"Tmdb": "1"}, path="/Media/Link/Filmlink/x.mkv")
        return real, shadow, other

    def test_strm_list_duplicate_is_never_synced(self):
        real, shadow, other = self._twin_items()
        self.items = [shadow, real, other]
        self.worker.poll_once()
        synced_ids = [c.args[0].id for c in self.worker.sync_item.call_args_list]
        self.assertNotIn("3968", synced_ids)
        self.assertIn("3899", synced_ids)
        self.assertNotIn("3968", self.state["emby_tags"])

    def test_strm_only_item_is_skipped_not_unmatched(self):
        real, _, other = self._twin_items()
        downloading = EmbyItem(id="1813", name="红", item_type="Movie", image_tags={"Primary": "p"},
                               provider_ids={"Tmdb": "110"}, path="/Media/Link/Filmlist/电影100/Red.strm")
        self.items = [real, other, downloading]
        result = self.worker.poll_once()
        self.assertEqual(result["strm_only_skipped"], 1)
        self.assertEqual(result["unmatched"], [])
        self.assertNotIn("1813", [c.args[0].id for c in self.worker.sync_item.call_args_list])
        self.assertNotIn("1813", self.state["poll_pending"])

    def test_only_items_in_libraries_shared_with_fnos_are_synced(self):
        def movie(id_, path):
            return EmbyItem(id=id_, name=id_, item_type="Movie", image_tags={"Primary": "p"},
                            provider_ids={"Tmdb": id_}, path=path)
        self.items = [movie("shared", "/Media/Link/Filmlink/欧美电影/A (2000)/A.mkv"),
                      movie("by-name", "/mnt/other/华语电影/B/B.mkv"),
                      movie("list", "/Media/Link/Filmlist/电影100/C/C.mkv"),
                      movie("prefix", "/Media/Link/Filmlink/欧美电影2/D/D.mkv")]
        self.emby.virtual_folders.return_value = [
            {"name": "A1_欧美电影", "locations": ["/Media/Link/Filmlink/欧美电影"]},
            {"name": "A2_华语电影", "locations": ["/mnt/other/华语电影"]},
            {"name": "电影100", "locations": ["/Media/Link/Filmlist/电影100"]},
            {"name": "合集", "locations": []}]
        self.worker._media.return_value.mdb_libraries.return_value = [
            {"guid": "1", "title": "A1_欧美电影", "dirs": ["/vol2/1000/Media/Link/Filmlink/欧美电影/"]},
            {"guid": "2", "title": "A2_华语电影", "dirs": ["/vol2/1000/Media/Link/Filmlink/华语电影/"]}]
        result = self.worker.poll_once()
        synced = sorted(c.args[0].id for c in self.worker.sync_item.call_args_list)
        self.assertEqual(synced, ["by-name", "shared"])
        self.assertEqual(result["outside_library_skipped"], 2)
        self.assertEqual(result["libraries"]["emby_only"], ["电影100", "合集"])
        self.assertEqual(result["unmatched"], [])

    def test_unrelated_library_paths_fall_back_to_all_items(self):
        self.items = self.items[:2]
        self.emby.virtual_folders.return_value = [{"name": "Movies", "locations": ["/data/movies"]}]
        self.worker._media.return_value.mdb_libraries.return_value = [
            {"guid": "1", "title": "电影", "dirs": ["/vol1/1000/film"]}]
        self.worker.poll_once()
        self.assertEqual(self.worker.sync_item.call_count, 2)

    def test_existing_overwritten_real_items_are_repaired_once(self):
        real, shadow, other = self._twin_items()
        self.items = [shadow, real, other]
        # 旧版本已把榜单图推过去并记录了真实条目的标记：标记看起来「无变化」
        self.state["emby_tags"] = {"3899": {"tags": {"Primary": "real"}},
                                   "3968": {"tags": {"Primary": "badged"}},
                                   "1": {"tags": {"Primary": "o"}}}
        result = self.worker.poll_once()
        self.assertEqual([c.args[0].id for c in self.worker.sync_item.call_args_list], ["3899"])
        self.assertEqual(result["list_duplicates_skipped"], 1)
        self.assertTrue(self.state["shadow_repaired"])
        self.worker.sync_item.reset_mock()
        self.worker.poll_once()
        self.worker.sync_item.assert_not_called()

    def test_failed_repair_stays_pending_and_is_retried(self):
        real, shadow, other = self._twin_items()
        self.items = [shadow, real, other]
        self.state["emby_tags"] = {"3899": {"tags": {"Primary": "real"}},
                                   "1": {"tags": {"Primary": "o"}}}
        self.worker.sync_item.return_value = {"synced": [], "errors": ["Primary: upload failed"]}
        self.worker.poll_once()
        self.assertNotIn("3899", self.state["emby_tags"])
        self.worker.sync_item.reset_mock()
        self.worker.sync_item.return_value = {"synced": ["Primary"]}
        self.worker.poll_once()
        self.assertEqual([c.args[0].id for c in self.worker.sync_item.call_args_list], ["3899"])

    def test_returned_error_preserves_version_and_retries(self):
        self.items = self.items[:1]
        self.state["emby_tags"] = {"0": {"tags": {"Primary": "old"}}}
        self.worker.sync_item.side_effect = [
            {"synced": [], "errors": ["Primary: upload failed"]},
            {"synced": ["Primary"]},
        ]
        result = self.worker.poll_once()
        self.assertIn("upload failed", result["errors"][0]["error"])
        self.assertEqual(self.state["emby_tags"]["0"]["tags"]["Primary"], "old")
        self.assertEqual(len(self.worker.poll_once()["synced"]), 1)
        self.assertEqual(self.state["emby_tags"]["0"]["tags"]["Primary"], "new")
        self.assertEqual(self.state["poll_pending"], [])

    def test_partial_failure_does_not_acknowledge_all_images(self):
        self.items = self.items[:1]
        self.items[0].backdrop_tags = ["background"]
        self.cfg["image_types"] = ["Primary", "Backdrop"]
        self.worker.sync_item.return_value = {"synced": ["Primary"], "errors": ["Backdrop: failed"]}
        self.worker.poll_once()
        # 按图片类型提交：成功的 Primary 记下新标记，失败的 Backdrop 不确认，条目继续待重试。
        self.assertEqual(self.state["emby_tags"]["0"]["tags"], {"Primary": "new"})
        self.assertEqual(self.state["poll_pending"], ["0"])
        self.worker.sync_item.reset_mock()
        self.worker.sync_item.return_value = {"synced": ["Backdrop"]}
        self.worker.poll_once()
        self.assertEqual(self.worker.sync_item.call_args.kwargs["image_types"], ["Backdrop"])
        self.assertEqual(self.state["emby_tags"]["0"]["tags"],
                         {"Primary": "new", "Backdrop": "background"})
        self.assertEqual(self.state["poll_pending"], [])

    def test_forced_failure_is_retried_in_default_baseline_mode(self):
        self.items = self.items[:1]
        self.cfg["first_run_mode"] = "baseline"
        self.worker.sync_item.side_effect = [RuntimeError("offline"), {"synced": ["Primary"]}]
        first = self.worker.poll_once(ignore_first_run=True)
        self.assertEqual(len(first["errors"]), 1)
        second = self.worker.poll_once()
        self.assertEqual(len(second["synced"]), 1)
        self.assertNotIn("first_run", second)

    def test_unmatched_target_remains_pending(self):
        self.items = self.items[:1]
        self.worker.sync_item.return_value = {"synced": [], "message": "target missing"}
        self.worker.poll_once()
        self.assertNotIn("0", self.state["emby_tags"])
        self.assertEqual(self.state["poll_pending"], ["0"])

    def test_missing_media_item_is_skipped_but_kept_for_later_retry(self):
        self.items = self.items[:1]
        self.worker.sync_item.return_value = {"synced": [], "unmatched": True,
                                              "message": "飞牛影视中未找到对应条目"}
        result = self.worker.poll_once()
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(result["unmatched"]), 1)
        self.assertEqual(self.state["poll_pending"], ["0"])
        self.assertNotIn("0", self.state["emby_tags"])

    def test_media_list_failure_preserves_baseline(self):
        self.items = self.items[:1]
        self.state["emby_tags"] = {"0": {"tags": {"Primary": "old"}}}
        self.worker.fetch_media_entries.side_effect = RuntimeError("影视列表请求失败")
        result = self.worker.poll_once()
        self.assertFalse(result["ok"])
        self.assertIn("影视列表请求失败", result["errors"][0]["error"])
        self.assertEqual(self.state["emby_tags"]["0"]["tags"]["Primary"], "old")
        self.worker.sync_item.assert_not_called()

    def test_legacy_unmatched_does_not_mark_service_unhealthy(self):
        self.state.update(enabled=True, last_result={"errors": [
            {"id": "1", "error": "飞牛影视中未找到对应条目"}]})
        self.emby.test.return_value = (True, "Emby")
        self.worker._media.return_value.check_token.return_value = (True, "")
        status = self.worker.check(Mock(settings={}))
        self.assertTrue(status.healthy)
        self.assertIn("1 个 Emby 条目不在飞牛影视库中", status.message)
        self.assertIn("定时轮询已关闭", status.message)

    def test_ambiguous_match_is_reported_separately(self):
        self.state.update(enabled=True, last_result={"unmatched": [
            {"id": "1", "name": "小城之春", "ambiguous": True, "reason": "x"},
            {"id": "2", "name": "红"}]})
        self.emby.test.return_value = (True, "Emby")
        self.worker._media.return_value.check_token.return_value = (True, "")
        status = self.worker.check(Mock(settings={}))
        self.assertIn("1 个条目在飞牛影视中对应多个条目（小城之春）", status.message)
        self.assertIn("1 个 Emby 条目不在飞牛影视库中", status.message)

    def test_boxset_is_not_synced_or_reported_unmatched(self):
        self.items = self.items[:1] + [EmbyItem(id="set", name="教父（系列）", item_type="BoxSet",
                                                  image_tags={"Primary": "new"})]
        result = self.worker.poll_once()
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["unmatched"], [])
        self.assertEqual(self.worker.sync_item.call_count, 1)
        self.assertNotIn("set", self.state["emby_tags"])
        self.assertEqual(self.state["poll_pending"], [])

    def test_boxset_webhook_is_ignored(self):
        self.emby.item.return_value = EmbyItem(id="set", name="合集", item_type="BoxSet")
        with patch.object(sync, "parse_webhook",
                          return_value=Mock(event="item.update", item_id="set", name="合集")):
            result = self.worker._handle_webhook_inner({})
        self.assertTrue(result["ok"])
        self.worker.sync_item.assert_not_called()

    def test_failure_schedules_quick_retries_then_falls_back(self):
        self.items = self.items[:1]
        self.worker.sync_item.return_value = {"synced": [], "errors": ["Primary: 人物不存在"]}
        cls = sync.EmbyPosterSync
        with patch.object(sync.time, "monotonic", return_value=1000.0):
            for delay in sync.QUICK_RETRY_DELAYS:
                self.worker.poll_once()
                self.assertEqual(cls._retry_at, 1000.0 + delay)
            self.worker.poll_once()
            self.assertEqual(cls._retry_at, 0.0)
            self.worker.sync_item.return_value = {"synced": ["Primary"]}
            self.worker.poll_once()
        self.assertEqual((cls._retry_at, cls._retry_count), (0.0, 0))

    def test_dry_run_does_not_schedule_retry(self):
        self.items = self.items[:1]
        self.worker.sync_item.return_value = {"synced": [], "errors": ["boom"]}
        self.worker.poll_once(dry_run=True)
        self.assertEqual(sync.EmbyPosterSync._retry_at, 0.0)

    def test_single_emby_item_falls_back_to_list_when_detail_returns_404(self):
        client = EmbyClient("http://localhost:8096", "token")
        with patch.object(client, "api", return_value=(False, None, "HTTP 404")), \
                patch.object(client, "items", return_value=[self.items[0]]) as items:
            self.assertEqual(client.item("0").id, "0")
            items.assert_called_once()

    def test_initial_baseline_and_dry_run_are_preserved(self):
        self.cfg["first_run_mode"] = "baseline"
        self.worker.poll_once(dry_run=True)
        self.set_state.assert_not_called()
        self.worker.sync_item.assert_not_called()
        self.worker.poll_once()
        self.assertEqual(len(self.state["emby_tags"]), 75)
        self.worker.sync_item.assert_not_called()
        original = copy.deepcopy(self.state)
        self.items[0].image_tags["Primary"] = "updated"
        self.worker.poll_once(dry_run=True)
        self.assertEqual(self.state, original)


class SeasonPosterTests(unittest.TestCase):
    JPEG = b"\xff\xd8\xff" + b"0" * 32

    def setUp(self):
        self.worker = sync.EmbyPosterSync()
        self.cfg = {"image_types": ["Primary"], "first_run_mode": "baseline",
                    "media_token": "t", "poll_interval": 0}
        self.series = EmbyItem(id="s", name="现在就出发", item_type="Series",
                               image_tags={"Primary": "p"})
        self.state = {"emby_tags": {"s": {"name": "现在就出发", "type": "Series",
                                          "tags": {"Primary": "p"}}}}
        self.seasons = [self.season("a", "第 1 季", 1, "t1"), self.season("b", "第 2 季", 2, "t2")]
        self.emby = Mock()
        self.emby.items.side_effect = self.scan
        self.emby.virtual_folders.return_value = []
        self.emby.download_image.return_value = (self.JPEG, "image/jpeg")
        self.media = Mock()
        self.media.mdb_libraries.return_value = []
        self.media.seasons.return_value = [{"guid": "g1", "season_number": 1},
                                           {"guid": "g2", "season_number": 2}]
        self.written = []
        self.write_result = {"ok": True}
        def write(media, target, itype, data, cfg, **kwargs):
            self.write_kwargs = kwargs
            self.written.append((target["guid"], itype, target["title"]))
            return dict(self.write_result)
        for name, kwargs in [("_emby", {"return_value": self.emby}),
                             ("_media", {"return_value": self.media}),
                             ("fetch_media_entries", {"return_value": [{"guid": "fn-series"}]}),
                             ("_match_media_item", {"return_value": ({"guid": "fn-series"}, "")}),
                             ("_write_image", {"side_effect": write})]:
            active = patch.object(self.worker, name, **kwargs)
            active.start()
            self.addCleanup(active.stop)
        for active in (patch.object(sync._store.CONFIG, "all", side_effect=lambda: self.cfg),
                       patch.object(sync._store, "patch_state",
                                    side_effect=lambda _: copy.deepcopy(self.state)),
                       patch.object(sync._store, "set_patch_state",
                                    side_effect=lambda _, **values: self.state.update(values)),
                       patch.object(sync, "_log"),
                       patch.object(sync.EmbyPosterSync, "_retry_at", 0.0),
                       patch.object(sync.EmbyPosterSync, "_retry_count", 0)):
            active.start()
            self.addCleanup(active.stop)

    @staticmethod
    def season(sid, name, number, tag, series="s"):
        return EmbyItem(id=sid, name=name, item_type="Season", series_id=series,
                        index_number=number, image_tags={"Primary": tag} if tag else {})

    def scan(self, **kwargs):
        if kwargs.get("item_types") == "Season":
            if isinstance(self.seasons, Exception):
                raise self.seasons
            return self.seasons
        return [self.series]

    def baseline(self):
        self.state["season_tags"] = {s.id: {"name": s.name, "tag": s.tag_of("Primary")}
                                     for s in self.seasons}

    def test_first_scan_only_records_baseline(self):
        result = self.worker.poll_once()
        self.assertTrue(result["season_first_run"])
        self.assertEqual(self.written, [])
        self.assertEqual(self.state["season_tags"]["a"],
                         {"name": "现在就出发 第 1 季", "tag": "t1"})
        self.seasons[0].image_tags["Primary"] = "t1-new"
        self.worker.poll_once()
        self.assertEqual([w[0] for w in self.written], ["g1"])

    def test_first_scan_honours_sync_mode(self):
        self.cfg["first_run_mode"] = "sync"
        self.worker.poll_once()
        self.assertEqual(sorted(w[0] for w in self.written), ["g1", "g2"])

    def test_changed_season_goes_to_matching_season_and_only_once(self):
        self.baseline()
        self.seasons[1].image_tags["Primary"] = "t2-new"
        result = self.worker.poll_once()
        self.assertEqual(self.written, [("g2", "Primary", "现在就出发 第 2 季")])
        self.assertEqual(result["synced"], [{"id": "b", "name": "现在就出发 第 2 季",
                                             "images": ["Primary"]}])
        self.assertEqual(result["seasons_changed"], 1)
        self.assertEqual(self.state["season_tags"]["b"]["tag"], "t2-new")
        self.assertEqual(self.worker.poll_once()["message"], "无变化")
        self.assertEqual(len(self.written), 1)

    def test_season_missing_on_fnos_is_skipped_without_error_and_retried(self):
        self.baseline()
        self.seasons.append(self.season("z", "特别篇", 0, "t0"))
        result = self.worker.poll_once()
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["seasons_unmatched"], 1)
        self.assertNotIn("z", self.state["season_tags"])
        self.media.seasons.return_value.append({"guid": "g0", "season_number": 0})
        self.worker.poll_once()
        self.assertEqual([w[0] for w in self.written], ["g0"])

    def test_duplicate_season_numbers_are_never_written(self):
        self.baseline()
        self.seasons[0].image_tags["Primary"] = "new"
        self.media.seasons.return_value.append({"guid": "g1b", "season_number": 1})
        self.worker.poll_once()
        self.assertEqual(self.written, [])
        self.assertEqual(self.state["season_tags"]["a"]["tag"], "t1")

    def test_failed_write_is_reported_and_retried(self):
        self.baseline()
        self.seasons[0].image_tags["Primary"] = "new"
        self.write_result = {"ok": False, "error": "保存失败"}
        result = self.worker.poll_once()
        self.assertEqual(result["errors"], [{"id": "a", "name": "现在就出发 第 1 季",
                                             "error": "Primary: 保存失败"}])
        self.assertEqual(self.state["season_tags"]["a"]["tag"], "t1")
        self.write_result = {"ok": True}
        self.assertEqual(self.worker.poll_once()["errors"], [])
        self.assertEqual(self.state["season_tags"]["a"]["tag"], "new")

    def test_failed_forced_write_is_retried_by_next_normal_poll(self):
        self.baseline()
        active = patch.object(self.worker, "sync_item", return_value={"synced": ["Primary"]})
        active.start()
        self.addCleanup(active.stop)
        self.write_result = {"ok": False, "error": "Invalid Params"}
        self.assertEqual(len(self.worker.poll_once(force=True, ignore_first_run=True)["errors"]), 2)
        self.assertEqual(self.state["season_tags"], {})
        self.write_result = {"ok": True}
        self.written.clear()
        self.assertEqual(self.worker.poll_once()["errors"], [])
        self.assertEqual(sorted(w[0] for w in self.written), ["g1", "g2"])
        self.assertEqual(self.state["season_tags"]["a"]["tag"], "t1")

    def _many_seasons(self, written):
        self.seasons = [self.season(str(n), f"第 {n} 季", n, f"t{n}") for n in range(1, 5)]
        self.media.seasons.return_value = [{"guid": f"g{n}", "season_number": n} for n in range(1, 5)]
        self.baseline()
        self.state["locked_targets"] = {f"g{n}": {"name": f"现在就出发 第 {n} 季"} for n in written}

    def test_seasons_missed_by_old_forced_sync_are_retried_once(self):
        self._many_seasons([1, 2, 3])
        self.write_result = {"ok": False, "error": "Invalid Params"}
        self.assertEqual(self.worker.poll_once()["seasons_changed"], 1)
        self.assertEqual([w[0] for w in self.written], ["g4"])
        self.assertTrue(self.state["season_retry_repaired"])
        self.write_result = {"ok": True}
        self.worker.poll_once()
        self.assertEqual([w[0] for w in self.written], ["g4", "g4"])
        self.worker.poll_once()
        self.assertEqual(len(self.written), 2)

    def test_baseline_only_seasons_are_not_treated_as_missed(self):
        self._many_seasons([1])
        self.assertEqual(self.worker.poll_once().get("seasons_changed"), 0)
        self.assertEqual(self.written, [])

    def test_season_write_limits_credit_roles(self):
        self.baseline()
        self.seasons[0].image_tags["Primary"] = "new"
        self.worker.poll_once()
        self.assertEqual(self.write_kwargs, {"role_limit": sync.SEASON_CREDIT_ROLE_MAX})

    def test_payload_truncates_only_long_roles_without_touching_source(self):
        long_role = "Homer Simpson / " * 8
        detail = {"title": "第 1 季", "posters": "old",
                  "credits": [{"name": "a", "role": long_role}, {"name": "b", "role": "短"},
                              {"name": "c"}]}
        payload = self.worker._build_save_payload("g", "Primary", "h", detail, role_limit=50)
        self.assertEqual(payload["credits"][0]["role"], long_role[:50].rstrip())
        self.assertEqual(payload["credits"][0]["name"], "a")
        self.assertEqual(payload["credits"][1:], detail["credits"][1:])
        self.assertEqual(detail["credits"][0]["role"], long_role)
        unchanged = self.worker._build_save_payload("g", "Primary", "h", detail)
        self.assertEqual(unchanged["credits"], detail["credits"])

    def test_force_resyncs_every_season_with_poster(self):
        self.baseline()
        self.seasons.append(self.season("n", "第 3 季", 3, ""))
        self.worker.poll_once(force=True, ignore_first_run=True)
        self.assertEqual(sorted(w[0] for w in self.written), ["g1", "g2"])

    def test_season_of_series_outside_scope_is_ignored(self):
        self.baseline()
        self.seasons.append(self.season("x", "第 1 季", 1, "t", series="elsewhere"))
        result = self.worker.poll_once()
        self.assertEqual(result["seasons_checked"], 2)
        self.assertEqual(self.written, [])

    def test_failed_or_empty_season_scan_keeps_baseline(self):
        self.baseline()
        before = copy.deepcopy(self.state["season_tags"])
        self.seasons = sync.EmbyFetchError("boom")
        self.assertIn("boom", str(self.worker.poll_once()["errors"]))
        self.assertEqual(self.state["season_tags"], before)
        self.seasons = []
        self.worker.poll_once()
        self.assertEqual(self.state["season_tags"], before)

    def test_primary_disabled_skips_seasons(self):
        self.cfg["image_types"] = ["Backdrop"]
        self.worker.poll_once()
        self.assertFalse(any(c.kwargs.get("item_types") == "Season"
                             for c in self.emby.items.call_args_list))

    def test_dry_run_never_writes_or_commits(self):
        self.baseline()
        self.seasons[0].image_tags["Primary"] = "new"
        result = self.worker.poll_once(dry_run=True)
        self.assertEqual(result["synced"][0]["images"], ["Primary(dry-run)"])
        self.assertEqual(self.written, [])
        self.assertEqual(self.state["season_tags"]["a"]["tag"], "t1")

    def test_media_client_parses_season_list(self):
        client = sync.MediaClient("http://x", "t")
        rows = [{"guid": "g", "season_number": 1}]
        with patch.object(client, "request") as request:
            request.return_value = sync_api(True, {"data": rows})
            self.assertEqual(client.seasons("abc"), rows)
            request.assert_called_once_with("/season/list/abc")
            request.return_value = sync_api(True, {"data": {"list": rows}})
            self.assertEqual(client.seasons("abc"), rows)
            request.return_value = sync_api(False, None, "Invalid Params")
            with self.assertRaises(RuntimeError):
                client.seasons("abc")


def sync_api(ok, data, error=""):
    return ApiResponse(ok, 200 if ok else 500, data, error=error)


if __name__ == "__main__":
    unittest.main()
