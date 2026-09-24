#!/usr/bin/env python3
"""Exercise enable transactions against real temporary files and backup records."""
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "server"))
from core import backup, env
from core import patch as lifecycle


class FilePatch(lifecycle.Patch):
    meta = lifecycle.PatchMeta(id="transaction-test", name="Transaction test", mode="inject")

    def __init__(self, target):
        self.target = target
        self.apply_result = True
        self.verify_result = True
        self.apply_error = None
        self.verify_error = None
        self.content = "patched"

    def apply(self, ctx):
        if not ctx.dry_run and self.target.read_text() != self.content:
            ctx.write(self.target, self.content)
        if self.apply_error:
            raise self.apply_error
        return lifecycle.ApplyResult(ok=self.apply_result, message="apply result")

    def verify(self, ctx):
        if self.verify_error:
            raise self.verify_error
        return self.verify_result, "content check"


class EnableTransactionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-transaction-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "bundle.js"
        self.target.write_text("original")
        self.worker = FilePatch(self.target)
        self.state = {}
        for obj, name, kwargs in [
            (env, "BACKUP_DIR", {"new": self.root / "backups"}),
            (env, "ensure_dirs", {"return_value": None}),
            (lifecycle, "_log", {}),
            (backup, "_log", {}),
            (lifecycle._store.CONFIG, "all", {"return_value": {}}),
            (lifecycle._store, "patch_state", {"side_effect": lambda _: copy.deepcopy(self.state)}),
            (lifecycle._store, "set_patch_state", {"side_effect": lambda _, **values: self.state.update(values)}),
        ]:
            active = patch.object(obj, name, **kwargs)
            active.start()
            self.addCleanup(active.stop)

    def test_repeated_enable_keeps_original_recovery_point(self):
        first = lifecycle.enable(self.worker)
        self.assertTrue(first.ok)
        self.assertTrue(first.backup_id)
        second = lifecycle.enable(self.worker)
        self.assertTrue(second.ok)
        self.assertEqual(second.backup_id, first.backup_id)
        self.assertEqual(self.state["backup_id"], first.backup_id)
        self.assertEqual(len(list(env.BACKUP_DIR.glob("*.json"))), 1)
        self.assertTrue(lifecycle.disable(self.worker).ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_external_upgrade_gets_new_recovery_point(self):
        first = lifecycle.enable(self.worker)
        self.target.write_text("new official bundle")
        second = lifecycle.enable(self.worker)
        self.assertTrue(second.ok)
        self.assertNotEqual(second.backup_id, first.backup_id)
        self.assertEqual(self.state["backup_id"], second.backup_id)
        self.assertTrue(lifecycle.disable(self.worker).ok)
        self.assertEqual(self.target.read_text(), "new official bundle")

    def test_apply_false_restores_file(self):
        self.worker.apply_result = False
        result = lifecycle.enable(self.worker)
        self.assertFalse(result.ok)
        self.assertEqual(self.target.read_text(), "original")
        self.assertFalse(self.state["enabled"])
        self.assertIn("已自动回滚", result.message)

    def test_apply_exception_restores_file(self):
        self.worker.apply_error = RuntimeError("apply exception")
        result = lifecycle.enable(self.worker)
        self.assertFalse(result.ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_verification_false_restores_file(self):
        self.worker.verify_result = False
        result = lifecycle.enable(self.worker)
        self.assertFalse(result.ok)
        self.assertEqual(self.target.read_text(), "original")
        self.assertIn("校验未通过", result.message)
        rec = backup.BackupRecord.load(next(env.BACKUP_DIR.glob("*.json")))
        self.assertFalse(rec.applied)
        self.assertTrue(rec.reverted)

    def test_verification_exception_restores_file(self):
        self.worker.verify_error = RuntimeError("verify exception")
        result = lifecycle.enable(self.worker)
        self.assertFalse(result.ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_failed_reapply_preserves_previous_enabled_state_and_backup(self):
        first = lifecycle.enable(self.worker)
        self.worker.content = "bad update"
        self.worker.verify_result = False
        result = lifecycle.enable(self.worker)
        self.assertFalse(result.ok)
        self.assertEqual(self.target.read_text(), "patched")
        self.assertTrue(self.state["enabled"])
        self.assertEqual(self.state["backup_id"], first.backup_id)
        self.assertTrue(lifecycle.disable(self.worker).ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_commit_failure_restores_file(self):
        with patch.object(backup.BackupManager, "commit", side_effect=OSError("disk full")):
            result = lifecycle.enable(self.worker)
        self.assertFalse(result.ok)
        self.assertEqual(self.target.read_text(), "original")
        self.assertIn("备份提交失败", result.message)

    def test_partial_rollback_does_not_claim_success(self):
        self.worker.apply_result = False
        with patch.object(backup.BackupManager, "rollback", return_value={
                "restored": [], "removed": [], "skipped": [],
                "errors": [{"path": str(self.target), "error": "denied"}]}):
            result = lifecycle.enable(self.worker)
        self.assertFalse(result.ok)
        self.assertIn("自动回滚未完成", result.message)
        self.assertNotIn("已自动回滚", result.message)
        self.assertTrue(result.backup_id)
        self.assertFalse(self.state["enabled"])

    def test_disable_reports_partial_rollback_and_force_can_finish_it(self):
        applied = lifecycle.enable(self.worker)
        self.assertTrue(applied.ok)
        self.target.write_text("external update")

        partial = lifecycle.disable(self.worker)
        self.assertFalse(partial.ok)
        self.assertIn("文件回滚未完成", partial.message)
        self.assertTrue(self.state["rollback_pending"])
        self.assertFalse(backup.find_record(applied.backup_id).reverted)
        self.assertEqual(self.target.read_text(), "external update")

        forced = lifecycle.disable(self.worker, force=True)
        self.assertTrue(forced.ok)
        self.assertFalse(self.state["rollback_pending"])
        self.assertTrue(backup.find_record(applied.backup_id).reverted)
        self.assertEqual(self.target.read_text(), "original")

    def test_dry_run_keeps_files_and_state_unchanged(self):
        self.state.update(enabled=False, backup_id="existing")
        before = copy.deepcopy(self.state)
        result = lifecycle.enable(self.worker, dry_run=True)
        self.assertTrue(result.ok)
        self.assertEqual(self.target.read_text(), "original")
        self.assertEqual(self.state, before)
        self.assertFalse(env.BACKUP_DIR.exists())


if __name__ == "__main__":
    unittest.main()
