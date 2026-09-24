#!/usr/bin/env python3
"""部分回滚可重试与并发补丁状态的回归测试。"""

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from core import backup, env, store


class RecoverySafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-recovery-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for obj, name, value in [
            (env, "BACKUP_DIR", self.root / "backups"),
            (env, "ensure_dirs", lambda: None),
            (store.STATE, "path", self.root / "state.json"),
            (backup._log, "audit", lambda *args, **kwargs: None),
        ]:
            active = patch.object(obj, name, value)
            active.start()
            self.addCleanup(active.stop)

    def _modified_pair(self):
        first, second = self.root / "first.txt", self.root / "second.txt"
        first.write_text("original first")
        second.write_text("original second")
        mgr = backup.BackupManager("recovery-test")
        backup.write_file_tracked(mgr, first, "patched first")
        backup.write_file_tracked(mgr, second, "patched second")
        mgr.commit()
        return mgr, first, second

    def test_skipped_item_remains_pending_and_force_only_retries_pending_item(self):
        mgr, first, second = self._modified_pair()
        second.write_text("external change")

        partial = mgr.rollback()
        self.assertEqual(len(partial["skipped"]), 1)
        self.assertEqual(first.read_text(), "original first")
        record = backup.find_record(mgr.record.backup_id)
        self.assertFalse(record.reverted)
        self.assertIsNone(record.reverted_at)
        self.assertEqual(record.rollback_completed, [0])

        # 已还原的文件后来又被用户修改；强制重试只处理上次跳过的文件。
        first.write_text("changed after partial rollback")
        retried = backup.rollback_all(force=True)
        self.assertEqual(len(retried), 1)
        self.assertEqual(retried[0]["skipped"], [])
        self.assertEqual(second.read_text(), "original second")
        self.assertEqual(first.read_text(), "changed after partial rollback")
        self.assertTrue(backup.find_record(mgr.record.backup_id).reverted)

    def test_normal_retry_finishes_when_drift_is_resolved(self):
        mgr, _, second = self._modified_pair()
        second.write_text("external change")
        mgr.rollback()
        second.write_text("patched second")

        fresh = backup.find_record(mgr.record.backup_id)
        retry = backup.BackupManager.__new__(backup.BackupManager)
        retry.record = fresh
        retry._counter = 0
        result = retry.rollback()
        self.assertFalse(result["skipped"] or result["errors"])
        self.assertEqual(second.read_text(), "original second")
        self.assertTrue(backup.find_record(mgr.record.backup_id).reverted)

    def test_concurrent_patch_state_updates_keep_both_patches(self):
        barrier = threading.Barrier(2)
        original_get = store.STATE.get

        def synchronized_get(*args, **kwargs):
            value = original_get(*args, **kwargs)
            barrier.wait(timeout=2)
            return value

        errors = []

        def update(patch_id):
            try:
                store.set_patch_state(patch_id, enabled=True)
            except Exception as exc:
                errors.append(exc)

        # 旧实现从 STATE.get 取同一快照，再分别写回，必定覆盖其中一个补丁。
        with patch.object(store.STATE, "get", side_effect=synchronized_get):
            threads = [threading.Thread(target=update, args=(name,)) for name in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)

        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(set(store.STATE.all()["patches"]), {"a", "b"})


if __name__ == "__main__":
    unittest.main()
