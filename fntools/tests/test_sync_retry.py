#!/usr/bin/env python3
"""Regression tests for poll retries and complete library scans (no NAS calls)."""
import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "server"))
from clients.emby import EmbyClient, EmbyItem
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

    def test_more_than_fifty_changes_are_all_synced(self):
        result = self.worker.poll_once()
        self.assertEqual(len(result["synced"]), 75)
        self.assertEqual(len(self.state["emby_tags"]), 75)
        self.worker.fetch_media_entries.assert_called_once()
        self.worker.sync_item.reset_mock()
        self.assertEqual(self.worker.poll_once()["changed"], 0)
        self.worker.sync_item.assert_not_called()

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
        self.assertNotIn("0", self.state["emby_tags"])
        self.assertEqual(self.state["poll_pending"], ["0"])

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


if __name__ == "__main__":
    unittest.main()
