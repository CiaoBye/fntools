#!/usr/bin/env python3
"""Regression tests for poll retries and complete library scans (no NAS calls)."""
import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "server"))
from clients.emby import EmbyItem
from patches import emby_poster_sync as sync


class PollRetryTests(unittest.TestCase):
    def setUp(self):
        self.worker = sync.EmbyPosterSync()
        self.cfg = {"image_types": ["Primary"], "first_run_mode": "sync"}
        self.state = {}
        self.items = [EmbyItem(id=str(n), name=f"Movie {n}", item_type="Movie",
                               image_tags={"Primary": "new"}) for n in range(75)]
        self.emby = Mock()
        self.emby.items.side_effect = lambda **kwargs: self.items
        for target, kwargs in [
            ("_emby", {"return_value": self.emby}),
            ("_media", {"return_value": Mock()}),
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
