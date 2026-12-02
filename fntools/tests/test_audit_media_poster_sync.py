"""审计修复回归：Emby → 飞牛影视海报同步（库范围、按类型基线、webhook 队列、自测 dry-run、解锁）。"""
import copy
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
from clients.emby import EmbyItem
from clients.media import ApiResponse
from core.patch import PatchContext
from patches import emby_poster_sync as sync

JPEG = b"\xff\xd8\xff" + b"0" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"0" * 32


class _Harness(unittest.TestCase):
    def setUp(self):
        self.worker = sync.EmbyPosterSync()
        self.cfg = {"image_types": ["Primary"], "first_run_mode": "sync",
                    "media_token": "t", "poll_interval": 0}
        self.state = {"enabled": True}
        self.items = [EmbyItem(id="1", name="A", item_type="Movie",
                               image_tags={"Primary": "p2"}, provider_ids={"Tmdb": "1"})]
        self.emby = Mock()
        self.emby.items.side_effect = lambda **kw: self.items
        self.emby.item.side_effect = lambda item_id: next(i for i in self.items if i.id == item_id)
        self.emby.virtual_folders.return_value = []
        self.media = Mock()
        self.media.mdb_libraries.return_value = []

        def start(target, name, **kw):
            active = patch.object(target, name, **kw)
            mock = active.start()
            self.addCleanup(active.stop)
            return mock

        start(self.worker, "_emby", return_value=self.emby)
        start(self.worker, "_media", return_value=self.media)
        start(sync._store.CONFIG, "all", side_effect=lambda: self.cfg)
        start(sync._store.CONFIG, "get", side_effect=lambda k, d=None: self.cfg.get(k, d))
        start(sync._store, "patch_state", side_effect=lambda _: copy.deepcopy(self.state))
        start(sync._store, "set_patch_state", side_effect=lambda _, **kw: self.state.update(kw))
        start(sync._store, "update_patch_mapping", side_effect=self._update_mapping)
        start(sync, "_log")

    def _update_mapping(self, _pid, field, key, entry):
        mapping = self.state.setdefault(field, {})
        if entry is None:
            mapping.pop(key, None)
        else:
            mapping[key] = entry


class LibraryScopeFailureTests(_Harness):
    def test_scope_read_error_aborts_poll_and_keeps_baseline(self):
        self.state["emby_tags"] = {"1": {"tags": {"Primary": "p1"}}}
        self.emby.virtual_folders.side_effect = RuntimeError("Emby 500")
        with patch.object(self.worker, "sync_item") as sync_item:
            result = self.worker.poll_once()
        self.assertFalse(result["ok"])
        self.assertIn("媒体库目录", result["message"])
        sync_item.assert_not_called()
        self.assertEqual(self.state["emby_tags"], {"1": {"tags": {"Primary": "p1"}}})
        self.assertGreater(self.worker._retry_at, 0)

    def test_malformed_library_list_is_a_read_error(self):
        self.media.mdb_libraries.return_value = {"oops": True}
        with patch.object(self.worker, "sync_item") as sync_item:
            self.assertFalse(self.worker.poll_once()["ok"])
        sync_item.assert_not_called()

    def test_webhook_skips_when_scope_cannot_be_read(self):
        self.media.mdb_libraries.side_effect = RuntimeError("影视离线")
        with patch.object(self.worker, "sync_item") as sync_item:
            r = self.worker._handle_webhook_inner({"Event": "item.updated", "Item": {"Id": "1"}})
        self.assertFalse(r["ok"])
        self.assertIn("稍后由轮询重试", r["message"])
        sync_item.assert_not_called()

    def test_sync_item_route_returns_503_on_scope_error(self):
        self.media.mdb_libraries.side_effect = RuntimeError("影视离线")
        with patch.object(self.worker, "sync_item") as sync_item:
            code, body = self.worker.handle_request("POST", "/sync-item", {"tmdb": "1"})
        self.assertEqual(code, 503)
        sync_item.assert_not_called()

    def test_sync_item_route_rejects_invalid_item_id_before_querying_emby(self):
        for identifier in ("../Items", "..", "1/2", "1%2F2", "1?x=2", "1#2"):
            with self.subTest(identifier=identifier):
                status, body = self.worker.handle_request(
                    "POST", "/sync-item", {"item_id": identifier, "tmdb": "1"})
                self.assertEqual(status, 400)
                self.assertIn("无效的 Emby 条目 ID", body["error"])
        self.emby.item.assert_not_called()
        self.emby.items.assert_not_called()


class PerTypeBaselineTests(_Harness):
    def test_poll_skips_a_changed_item_sharing_an_unchanged_items_target(self):
        self.items.append(EmbyItem(id="2", name="A", item_type="Movie",
                                   image_tags={"Primary": "p2"}, provider_ids={"Tmdb": "1"}))
        self.state["emby_tags"] = {"1": {"tags": {"Primary": "p1"}},
                                   "2": {"tags": {"Primary": "p2"}}}
        entries = [{"guid": "g", "title": "A", "trim_id": "tm1", "type": "movie"}]
        with patch.object(self.worker, "fetch_media_entries", return_value=entries), \
                patch.object(self.worker, "sync_item") as write:
            result = self.worker.poll_once()
            write.assert_not_called()
        self.assertEqual(self.state["poll_pending"], ["1"])
        self.assertEqual(self.state["emby_tags"]["1"]["tags"]["Primary"], "p1")
        error, = result["errors"]
        self.assertEqual(error["target_guid"], "g")
        self.assertIn("1、2", error["error"])
        with patch.object(self.worker, "_scan_exceptions", return_value={
            "items": {"1": self.items[0]}, "seasons": {}, "libraries": [],
            "rows": {"1": {"target_guid": "g", "reason": ""}}, "scanned_at": "now",
        }):
            _, page = self.worker._list_exceptions({})
        self.assertIn("映射冲突", page["rows"][0]["detail"])
        self.assertFalse(page["rows"][0]["retryable"])
        self.assertEqual(self.worker._retry_exception({"id": "1", "target_guid": "g"})[0], 409)
        with patch.object(self.worker, "fetch_media_entries", return_value=entries), \
                patch.object(self.worker, "sync_item") as write:
            forced = self.worker.poll_once(force=True)
            write.assert_not_called()
        self.assertEqual({row["id"] for row in forced["errors"]}, {"1", "2"})

    def test_season_poll_skips_distinct_sources_sharing_a_season_target(self):
        parents = [EmbyItem(id=key, name="S", item_type="Series", provider_ids={"Tmdb": "2"})
                   for key in ("p1", "p2")]
        seasons = [EmbyItem(id=key, name="第 1 季", item_type="Season", series_id=parent.id,
                            index_number=1, image_tags={"Primary": "new"})
                   for key, parent in zip(("s1", "s2"), parents)]
        self.emby.items.side_effect = lambda item_types, **_: seasons if item_types == "Season" else parents
        self.state["emby_tags"] = {"p1": {}, "p2": {}}
        self.state["season_tags"] = {"s1": {"tag": "old"}, "s2": {"tag": "new"}}
        self.media.seasons.return_value = [{"guid": "fn-season", "season_number": 1}]
        entries = [{"guid": "series", "title": "S", "trim_id": "tm2", "type": "series"}]
        with patch.object(self.worker, "fetch_media_entries", return_value=entries), \
                patch.object(self.worker, "_sync_season_poster") as write:
            result = self.worker.poll_once()
            write.assert_not_called()
        error, = result["errors"]
        self.assertEqual(error["id"], "s1")
        self.assertIn("fn-season", error["error"])
        self.assertIn("s1、s2", error["error"])
        self.assertEqual(self.state["season_tags"]["s1"]["tag"], "old")
        self.assertEqual(result["seasons_unmatched"], 1)
        self.assertEqual(result["season_failure_sources"], {"s1": "p1"})
        self.media.seasons.assert_called_once_with("series")

    def test_only_failed_type_is_retried_and_success_never_reuploaded(self):
        self.cfg["image_types"] = ["Primary", "Backdrop", "Logo"]
        self.items[0].image_tags = {"Primary": "p2", "Logo": "l2"}
        self.items[0].backdrop_tags = ["b2"]
        self.state["emby_tags"] = {"1": {"tags": {"Primary": "p1", "Backdrop": "b1", "Logo": "l1"}}}
        calls = []

        def fake_sync(item, **kw):
            calls.append(kw["image_types"])
            return {"synced": [k for k in kw["image_types"] if k != "Logo"],
                    "errors": ["Logo: 上传失败"] if "Logo" in kw["image_types"] else []}

        with patch.object(self.worker, "sync_item", side_effect=fake_sync), \
                patch.object(self.worker, "fetch_media_entries", return_value=[{"guid": "g"}]):
            first = self.worker.poll_once()
            second = self.worker.poll_once()
        self.assertEqual(calls, [["Primary", "Backdrop", "Logo"], ["Logo"]])
        self.assertEqual(len(first["errors"]), 1)
        self.assertEqual(self.state["emby_tags"]["1"]["tags"],
                         {"Primary": "p2", "Backdrop": "b2", "Logo": "l1"})
        self.assertEqual(self.state["poll_pending"], ["1"])
        self.assertEqual(len(second["errors"]), 1)

    def test_unsupported_types_are_filtered_and_never_retried(self):
        self.cfg["image_types"] = ["Primary", "Thumb", "Banner"]
        self.items[0].image_tags = {"Primary": "p2", "Thumb": "t", "Banner": "b"}
        # 旧格式基线：整条提交、带有不支持的类型
        self.state["emby_tags"] = {"1": {"name": "A", "type": "Movie",
                                         "tags": {"Primary": "p2", "Thumb": "old"}}}
        with patch.object(self.worker, "sync_item") as sync_item:
            result = self.worker.poll_once()
        sync_item.assert_not_called()
        self.assertEqual(result["changed"], 0)
        self.assertEqual(result["skipped_image_types"], ["Thumb", "Banner"])

    def test_sync_item_skips_unsupported_types_without_writing(self):
        item = EmbyItem(id="9", name="X", item_type="Movie", image_tags={"Primary": "p", "Thumb": "t"})
        self.emby.download_image.return_value = (JPEG, "image/jpeg")
        with patch.object(self.worker, "_match_media_item", return_value=({"guid": "g"}, "")), \
                patch.object(self.worker, "_write_image", return_value={"ok": True}) as write:
            r = self.worker.sync_item(item, cfg={"image_types": ["Primary", "Thumb"]},
                                      emby=self.emby, media=self.media, entries=[])
        self.assertEqual(r["synced"], ["Primary"])
        self.assertEqual(r["skipped"], ["Thumb"])
        self.assertNotIn("errors", r)
        self.assertEqual([c.args[2] for c in write.call_args_list], ["Primary"])

    def test_default_image_types_are_one_constant(self):
        self.assertEqual(sync.EmbyPosterSync.meta.config_schema["image_types"]["default"],
                         list(sync.DEFAULT_IMAGE_TYPES))
        self.assertEqual(sync.image_types_of({}), (list(sync.DEFAULT_IMAGE_TYPES), []))
        self.cfg.pop("image_types")
        self.cfg["first_run_mode"] = "baseline"
        self.worker.poll_once()
        self.assertEqual(set(self.state["emby_tags"]["1"]["tags"]), set(sync.DEFAULT_IMAGE_TYPES))
        from core import store
        self.assertEqual(store.CONFIG.defaults["image_types"], list(sync.DEFAULT_IMAGE_TYPES))


class WebhookAndManualCommitTests(_Harness):
    def test_webhook_success_updates_baseline_so_poll_does_not_reupload(self):
        self.state["emby_tags"] = {"1": {"tags": {"Primary": "p1"}}, "2": {"tags": {"Primary": "x"}}}
        self.state["poll_pending"] = ["1"]
        with patch.object(self.worker, "sync_item", return_value={"synced": ["Primary"]}) as sync_item:
            r = self.worker._handle_webhook_inner({"Event": "item.updated", "Item": {"Id": "1"}})
            self.assertTrue(r["ok"])
            self.assertEqual(self.state["emby_tags"]["1"]["tags"], {"Primary": "p2"})
            self.assertEqual(self.state["poll_pending"], [])
            sync_item.reset_mock()
            self.items.append(EmbyItem(id="2", name="B", item_type="Movie", image_tags={"Primary": "x"}))
            self.assertEqual(self.worker.poll_once()["changed"], 0)
            sync_item.assert_not_called()

    def test_webhook_before_baseline_does_not_create_partial_baseline(self):
        with patch.object(self.worker, "sync_item", return_value={"synced": ["Primary"]}):
            self.worker._handle_webhook_inner({"Event": "item.updated", "Item": {"Id": "1"}})
        self.assertNotIn("emby_tags", self.state)

    def test_sync_item_route_commits_tags_but_dry_run_does_not(self):
        self.state["emby_tags"] = {"1": {"tags": {"Primary": "p1"}}}
        with patch.object(self.worker, "sync_item", return_value={"synced": ["Primary(dry-run)"]}):
            code, _ = self.worker.handle_request("POST", "/sync-item", {"item_id": "1", "dry_run": True})
        self.assertEqual(code, 200)
        self.assertEqual(self.state["emby_tags"]["1"]["tags"], {"Primary": "p1"})
        with patch.object(self.worker, "sync_item", return_value={"synced": ["Primary"]}):
            self.worker.handle_request("POST", "/sync-item", {"item_id": "1"})
        self.assertEqual(self.state["emby_tags"]["1"]["tags"], {"Primary": "p2"})

    def test_manual_routes_wait_for_sync_lock_then_report_busy(self):
        held, release = threading.Event(), threading.Event()

        def hold():
            with self.worker._webhook_lock:
                held.set()
                release.wait(5)

        t = threading.Thread(target=hold)
        t.start()
        self.assertTrue(held.wait(2))
        try:
            with patch.object(sync, "MANUAL_LOCK_TIMEOUT", 0.05), \
                    patch.object(self.worker, "sync_item") as sync_item:
                code, _ = self.worker.handle_request("POST", "/sync-item", {"item_id": "1"})
                self.assertEqual(code, 409)
                code, _ = self.worker.handle_request("POST", "/selftest", {"write": True, "tmdb": "1"})
                self.assertEqual(code, 409)
                sync_item.assert_not_called()
        finally:
            release.set()
            t.join()

    def test_webhook_is_queued_and_returns_while_poll_holds_lock(self):
        held, release = threading.Event(), threading.Event()
        processed = threading.Event()

        def hold():
            with self.worker._webhook_lock:
                held.set()
                release.wait(5)

        def inner(payload, *, stop):
            processed.set()
            return {"ok": True}

        t = threading.Thread(target=hold)
        t.start()
        self.assertTrue(held.wait(2))
        try:
            with patch.object(sync.workers, "is_host", return_value=True), \
                    patch.object(self.worker, "_handle_webhook_inner", side_effect=inner):
                started = time.monotonic()
                r = self.worker.handle_webhook({"Event": "item.updated", "Item": {"Id": "1"}})
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertTrue(r["ok"] and r["queued"])
                # 同一条目重复事件只排队一次
                self.worker.handle_webhook({"Event": "item.updated", "Item": {"Id": "1"}})
                self.assertFalse(processed.wait(0.2))
                release.set()
                self.assertTrue(processed.wait(3))
                thread = self.worker._webhook_thread
                if thread is not None:
                    thread.join(3)
        finally:
            release.set()
            t.join()
        self.assertEqual(self.worker._webhook_queue, {})
        self.assertFalse(self.worker.handle_webhook({})["ok"])

    def test_disable_clears_pending_webhooks(self):
        self.worker._webhook_queue["x"] = {}
        with patch.object(self.worker, "_stop_worker", return_value=True):
            self.assertTrue(self.worker.revert(PatchContext()).ok)
        self.assertEqual(self.worker._webhook_queue, {})

    def test_reconcile_never_overlaps_workers_across_external_activation(self):
        entered, release = threading.Event(), threading.Event()
        runs = []
        def scan(stop):
            runs.append(stop.generation)
            entered.set()
            release.wait(2)
        self.state.update(enabled=False, worker_generation=1)
        ctx = PatchContext()
        with patch.object(sync.workers, "is_host", return_value=True), \
                patch.object(self.worker, "_poll_loop", side_effect=scan):
            try:
                self.worker.reconcile_worker(ctx)
                self.assertIsNone(self.worker._thread)
                self.state["enabled"] = True
                self.worker.reconcile_worker(ctx)
                self.assertTrue(entered.wait(1))
                prior = self.worker._thread
                self.state["enabled"] = False
                self.worker.reconcile_worker(ctx)
                self.assertTrue(self.worker._stop_flag.is_set())
                self.state.update(enabled=True, worker_generation=2)
                self.worker.reconcile_worker(ctx)
                self.assertIs(self.worker._thread, prior)
                release.set()
                prior.join(1)
                self.assertFalse(prior.is_alive())
                entered.clear()
                self.worker.reconcile_worker(ctx)
                self.assertTrue(entered.wait(1))
                self.assertEqual(runs, [1, 2])
            finally:
                release.set()
                self.worker.on_stop(ctx)


class SelftestAndWriteTests(_Harness):
    def _prepare_selftest(self):
        self.emby.test.return_value = (True, "Emby")
        self.media.check_token.return_value = (True, "")
        self.emby.download_image.return_value = (JPEG, "image/jpeg")
        self.media.get_edit_detail.return_value = ApiResponse(True, 200, {"data": {
            "item_guid": "g", "title": "A", "posters": "img/old.jpg"}})
        entries = [{"guid": "g", "title": "A", "trim_id": "tm1", "type": "movie"}]
        return patch.object(self.worker, "fetch_media_entries", return_value=entries)

    def test_selftest_is_dry_run_by_default(self):
        with self._prepare_selftest(), patch.object(self.worker, "_write_image") as write:
            code, r = self.worker.handle_request("POST", "/selftest", {})
        self.assertEqual(code, 200)
        self.assertTrue(r["ok"] and r["dry_run"])
        self.assertIn("read_edit_detail", [s["step"] for s in r["steps"]])
        write.assert_not_called()
        self.media.upload_image.assert_not_called()
        self.media.save_edit_detail.assert_not_called()

    def test_selftest_write_requires_explicit_item(self):
        with self._prepare_selftest(), patch.object(self.worker, "_write_image") as write:
            self.assertEqual(self.worker.handle_request("POST", "/selftest", {"write": True})[0], 400)
            code, r = self.worker.handle_request("POST", "/selftest", {"write": "true", "tmdb": "1"})
        self.assertEqual(code, 200)
        write.assert_called_once()

    def test_webp_is_uploaded_with_webp_suffix(self):
        self.assertEqual(sync._image_suffix(WEBP), ".webp")
        self.assertEqual(sync._image_suffix(JPEG), ".jpg")
        self.assertEqual(sync._image_suffix(b"\x89PNG\r\n\x1a\n"), ".png")
        suffixes = []
        detail = {"item_guid": "g", "title": "A", "posters": "img/old.jpg", "posters_locked": False}

        def upload(path, **kw):
            suffixes.append(Path(path).suffix)
            detail["title"] = "上传期间用户修改的标题"
            return ApiResponse(True, 200, {"data": {"hash_path": "img/new.webp"}})

        self.media.upload_image.side_effect = upload
        self.media.save_edit_detail.return_value = ApiResponse(True, 200, {"code": 0})

        def read_detail(guid):
            save = self.media.save_edit_detail.call_args
            return ApiResponse(True, 200, {"data": dict(save.args[0] if save else detail)})

        self.media.get_edit_detail.side_effect = read_detail
        r = self.worker._write_image(self.media, {"guid": "g", "title": "A"}, "Primary", WEBP, self.cfg)
        self.assertTrue(r["ok"], r)
        self.assertEqual(suffixes, [".webp"])
        self.assertEqual(self.media.save_edit_detail.call_args.args[0]["title"], "上传期间用户修改的标题")
        self.assertEqual(self.state["locked_targets"]["g"]["fields"], ["posters"])

    def test_preexisting_and_unknown_locks_are_never_recorded(self):
        self.media.upload_image.return_value = ApiResponse(True, 200, {"data": {"hash_path": "new"}})
        self.media.save_edit_detail.return_value = ApiResponse(True, 200, {})
        for old_lock in ({"posters_locked": True}, {}):
            detail = {"item_guid": "g", "title": "A", "posters": "old", **old_lock}
            self.media.get_edit_detail.side_effect = [
                ApiResponse(True, 200, {"data": detail}),
                ApiResponse(True, 200, {"data": {**detail, "posters": "new", "posters_locked": True}}),
            ]
            result = self.worker._write_image(self.media, {"guid": "g"}, "Primary", JPEG, self.cfg)
            self.assertTrue(result["ok"], result)
            self.assertFalse(self.state.get("locked_targets"))

    def test_lock_record_write_failure_is_reported(self):
        detail = {"item_guid": "g", "title": "A", "posters": "old", "posters_locked": False}
        self.media.upload_image.return_value = ApiResponse(True, 200, {"data": {"hash_path": "new"}})
        self.media.save_edit_detail.return_value = ApiResponse(True, 200, {})
        self.media.get_edit_detail.side_effect = [
            ApiResponse(True, 200, {"data": detail}),
            ApiResponse(True, 200, {"data": {**detail, "posters": "new", "posters_locked": True}}),
        ]
        with patch.object(sync._store, "update_patch_mapping", side_effect=OSError("disk full")):
            result = self.worker._write_image(self.media, {"guid": "g"}, "Primary", JPEG, self.cfg)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "lock_record")
        self.assertIn("disk full", result["error"])
        sync._log.warn.assert_called_once()


class UnlockTests(_Harness):
    def test_legacy_records_cannot_unlock_unproven_locks(self):
        self.state["locked_targets"] = {"g": {"name": "A", "fields": ["posters"]}}
        self.assertEqual(self.worker.unlock_locked()["items"], [])
        self.assertFalse(self.worker.unlock_locked(guid="g", dry_run=False)["ok"])
        self.media.get_edit_detail.assert_not_called()
        self.media.save_edit_detail.assert_not_called()

    def test_unlock_only_recorded_items_and_fields(self):
        self.state["locked_targets"] = {"g": {"name": "A", "fields": ["posters"], "verified_transition": True}}
        code, preview = self.worker.handle_request("POST", "/unlock-locked", {})
        self.assertEqual(code, 200)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["count"], 1)
        self.media.save_edit_detail.assert_not_called()

        detail = {"item_guid": "g", "title": "A", "posters": "img/x.jpg", "posters_locked": True,
                  "backdrops": "img/b.jpg", "backdrops_locked": True, "title_locked": True,
                  "path": "/internal"}
        after = {**detail, "posters_locked": False}
        self.media.get_edit_detail.side_effect = [ApiResponse(True, 200, {"data": detail}),
                                                  ApiResponse(True, 200, {"data": after})]
        self.media.save_edit_detail.return_value = ApiResponse(True, 200, {"code": 0})
        code, r = self.worker.handle_request("POST", "/unlock-locked", {"dry_run": False})
        self.assertTrue(r["ok"], r)
        payload = self.media.save_edit_detail.call_args.args[0]
        self.assertIs(payload["posters_locked"], False)
        # 用户自己锁定的其它字段保持不变，内部字段不回传
        self.assertIs(payload["backdrops_locked"], True)
        self.assertIs(payload["title_locked"], True)
        self.assertNotIn("path", payload)
        self.assertEqual(self.state["locked_targets"], {})
        self.assertEqual(self.worker.handle_request("POST", "/unlock-locked",
                                                    {"guid": "../x", "dry_run": False})[0], 400)
        self.assertFalse(self.worker.unlock_locked(guid="other", dry_run=False)["ok"])


class WebhookRegistrationTests(_Harness):
    def test_loopback_callback_with_remote_emby_is_flagged(self):
        self.cfg.update(media_base="http://127.0.0.1:5666", emby_url="http://192.168.1.5:8096", emby_token="k",
                        webhook_token="tok", poll_interval=0)
        self.emby.test.return_value = (True, "Emby")
        self.emby.ensure_webhook.return_value = (True, "已自动注册 Webhook 到 Emby")
        self.media.check_token.return_value = (True, "")
        self.worker._setup_webhook(threading.Event())
        self.assertEqual(self.emby.ensure_webhook.call_args.args,
                         ("http://127.0.0.1:18080/hook/emby/tok",))
        self.assertIn("Emby 可能无法访问该地址", self.state["webhook"]["warning"])
        status = self.worker.check(PatchContext(settings={}))
        self.assertIn("Emby 可能无法访问该地址", status.message)

    def test_local_emby_with_loopback_callback_is_fine(self):
        self.cfg.update(media_base="http://127.0.0.1:5666", emby_url="http://127.0.0.1:8096",
                        emby_token="k", webhook_token="tok")
        self.emby.test.return_value = (True, "Emby")
        self.emby.ensure_webhook.return_value = (True, "Emby Webhook 已就绪")
        self.media.check_token.return_value = (True, "")
        self.worker._setup_webhook(threading.Event())
        self.assertNotIn("warning", self.state["webhook"])

    def test_old_activation_does_not_save_after_inflight_upload_returns(self):
        self.state["worker_generation"] = 1
        self.media.get_edit_detail.return_value = ApiResponse(
            True, 200, {"data": {"item_guid": "g", "title": "A", "posters": "current"}})

        def upload(*args, **kwargs):
            self.state["worker_generation"] = 2  # External CLI already disabled and re-enabled the patch.
            return ApiResponse(True, 200, {"data": {"hash_path": "img/new.jpg"}})

        with patch.object(sync.workers, "is_host", return_value=True), \
                patch.object(sync._writer, "upload_image_bytes", side_effect=upload):
            stop = sync.workers.Run(self.worker.meta.id)
            result = self.worker._write_image(self.media, {"guid": "g"}, "Primary", JPEG, {}, stop=stop)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "cancelled")
        self.media.save_edit_detail.assert_not_called()

    def test_upload_test_route_is_removed(self):
        self.assertIsNone(self.worker.handle_request("POST", "/upload-test", {}))


if __name__ == "__main__":
    unittest.main()
