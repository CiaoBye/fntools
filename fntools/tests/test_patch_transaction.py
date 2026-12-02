#!/usr/bin/env python3
"""Exercise enable transactions against real temporary files and backup records."""
import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "server"))
from core import backup, env, store
from core import patch as lifecycle


class ProcessInterrupted(BaseException):
    """Simulates abrupt process loss outside normal exception handling."""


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
            (env, "DATA_ROOT", {"new": self.root}),
            (env, "ensure_dirs", {"return_value": None}),
            (lifecycle, "_log", {}),
            (backup, "_log", {}),
            (lifecycle._store.CONFIG, "all", {"return_value": {}}),
            (lifecycle._store, "patch_state", {"side_effect": lambda _: copy.deepcopy(self.state)}),
            (lifecycle._store, "set_patch_state", {"side_effect": lambda _, **values: self.state.update(values)}),
            (store.STATE, "get", {"side_effect": lambda _, default=None: {self.worker.meta.id: self.state}}),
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

    def replace_bundle(self):
        old_target = self.target
        old_target.unlink()
        self.target = self.root / "bundle-new.js"
        self.target.write_text("new official bundle")
        self.worker.target = self.target
        return old_target

    def interrupt_retirement(self):
        old_id = lifecycle.enable(self.worker).backup_id
        old_target = self.replace_bundle()
        retire = backup.retire_superseded

        def interrupt(patch_id, keep_id):
            if keep_id != old_id:
                self.assertEqual(self.state["backup_id"], keep_id)
                raise ProcessInterrupted()
            return retire(patch_id, keep_id)

        with patch.object(backup, "retire_superseded", side_effect=interrupt):
            with self.assertRaises(ProcessInterrupted):
                lifecycle.enable(self.worker)
        new_id = self.state["backup_id"]
        self.assertNotEqual(new_id, old_id)
        self.assertFalse(backup.find_record(old_id).reverted)
        self.assertEqual(backup.interrupted_records(), [])
        return old_target, old_id, new_id

    def test_failed_state_write_preserves_old_and_unpublished_recovery_points(self):
        old_id = lifecycle.enable(self.worker).backup_id
        self.replace_bundle()
        with patch.object(store, "set_patch_state", side_effect=OSError("state disk full")):
            with self.assertRaisesRegex(OSError, "state disk full"):
                lifecycle.enable(self.worker)

        self.assertEqual(self.state["backup_id"], old_id)
        backup.reconcile_superseded()
        old = backup.find_record(old_id)
        self.assertFalse(old.reverted)
        [unpublished] = backup.interrupted_records()
        self.assertTrue(unpublished.applied)
        self.assertNotEqual(old_id, unpublished.backup_id)
        self.assertEqual(backup.in_use_by(unpublished.backup_id), self.worker.meta.id)

        result = lifecycle.rollback_backup(unpublished.backup_id)
        self.assertEqual(result["restored"], [str(self.target)])
        self.assertEqual(self.target.read_text(), "new official bundle")
        self.assertEqual(self.state["backup_id"], old_id)
        self.assertFalse(backup.find_record(old_id).reverted)

    def test_startup_reconciles_interrupted_handoff_with_legacy_records(self):
        old_target, old_id, new_id = self.interrupt_retirement()
        # Simulate a legacy active record written before the state_handoff marker.
        active = backup.find_record(new_id)
        active.meta.pop("state_handoff")
        active.save()
        backup.reconcile_superseded()
        self.assertEqual(backup.find_record(old_id).meta["superseded_by"], new_id)
        self.assertEqual([row["backup_id"] for row in backup.rollback_all()], [new_id])
        self.assertFalse(old_target.exists())
        self.assertEqual(self.target.read_text(), "new official bundle")

    def test_disable_reconciles_interrupted_handoff_before_rollback(self):
        old_target, old_id, new_id = self.interrupt_retirement()
        self.assertTrue(lifecycle.disable(self.worker).ok)
        self.assertEqual(backup.find_record(old_id).meta["superseded_by"], new_id)
        self.assertTrue(backup.find_record(new_id).reverted)
        self.assertFalse(old_target.exists())

    def test_reenable_reconciles_interrupted_handoff(self):
        _, old_id, new_id = self.interrupt_retirement()
        self.assertEqual(lifecycle.enable(self.worker).backup_id, new_id)
        self.assertEqual(backup.find_record(old_id).meta["superseded_by"], new_id)

    def test_explicit_old_rollback_reconciles_interrupted_handoff_first(self):
        old_target, old_id, new_id = self.interrupt_retirement()
        result = lifecycle.rollback_backup(old_id, force=True)
        self.assertEqual(result["restored"], [])
        self.assertFalse(old_target.exists())
        self.assertEqual(self.state["backup_id"], new_id)
        self.assertEqual(self.target.read_text(), "patched")

    def test_folded_record_write_before_cleanup_leaves_one_effective_recovery_point(self):
        first = lifecycle.enable(self.worker)
        self.worker.content = "patched v2"
        with patch.object(backup, "delete_record", side_effect=ProcessInterrupted()):
            with self.assertRaises(ProcessInterrupted):
                lifecycle.enable(self.worker)
        current = backup.find_record(first.backup_id)
        folded_id = current.meta["folded_apply_id"]
        self.assertFalse(backup.find_record(folded_id).reverted)

        backup.reconcile_superseded()
        self.assertEqual(backup.find_record(folded_id).meta["superseded_by"], first.backup_id)
        self.assertTrue(lifecycle.disable(self.worker).ok)
        self.assertEqual(self.target.read_text(), "original")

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

    def test_rewrite_on_same_resource_folds_into_original_record(self):
        """重写注入保留首个恢复点，且不留下孤儿记录；卸载式全部回滚可干净还原。"""
        first = lifecycle.enable(self.worker)
        self.worker.content = "patched v2"
        second = lifecycle.enable(self.worker)
        self.assertEqual(second.backup_id, first.backup_id)
        self.assertEqual(len(list(env.BACKUP_DIR.glob("*.json"))), 1)
        results = backup.rollback_all()
        self.assertEqual([r["skipped"] for r in results], [[]])
        self.assertEqual(self.target.read_text(), "original")

    def test_upgrade_retires_superseded_record_and_never_recreates_old_file(self):
        first = lifecycle.enable(self.worker)
        # 应用升级：带哈希的旧资源被删除，换成新文件名
        self.target.unlink()
        self.target = self.root / "bundle-new.js"
        self.target.write_text("new official bundle")
        self.worker.target = self.target
        second = lifecycle.enable(self.worker)
        old = backup.find_record(first.backup_id)
        self.assertTrue(old.reverted)
        self.assertEqual(old.meta.get("superseded_by"), second.backup_id)
        results = backup.rollback_all()
        self.assertEqual([r["backup_id"] for r in results], [second.backup_id])
        self.assertFalse((self.root / "bundle.js").exists())
        self.assertEqual(self.target.read_text(), "new official bundle")

    def test_retire_keeps_non_enable_records(self):
        first = lifecycle.enable(self.worker)
        cover = self.root / "artist.jpg"
        cover.write_bytes(b"old")
        mgr = backup.BackupManager("transaction-test", reason="在线更换歌手封面：A")
        mgr.track(cover)
        cover.write_bytes(b"new")
        mgr.commit()
        backup.retire_superseded("transaction-test", first.backup_id)
        self.assertFalse(backup.find_record(mgr.record.backup_id).reverted)

    def test_gzip_recompressed_original_content_counts_as_clean(self):
        import gzip
        self.target.write_bytes(gzip.compress(b"original", mtime=1))
        self.worker.content = "patched"
        self.worker.apply = lambda ctx: (ctx.write(self.target, gzip.compress(b"patched", mtime=0)),
                                         lifecycle.ApplyResult(ok=True))[1]
        applied = lifecycle.enable(self.worker)
        # 补丁自身 revert 以另一种压缩参数写回了原文内容
        self.target.write_bytes(gzip.compress(b"original", mtime=0))
        rec = backup.find_record(applied.backup_id)
        mgr = backup.BackupManager.__new__(backup.BackupManager)
        mgr.record, mgr._counter = rec, 0
        self.assertEqual(mgr.rollback()["skipped"], [])
        self.assertEqual(self.target.read_bytes(), gzip.compress(b"original", mtime=1))

    def test_deleting_records_collects_unreferenced_blobs(self):
        applied = lifecycle.enable(self.worker)
        self.assertTrue(lifecycle.disable(self.worker).ok)
        blobs = list((env.BACKUP_DIR / "blobs").glob("*/*"))
        self.assertTrue(blobs)
        for blob in blobs:
            os.utime(blob, (0, 0))
        self.assertTrue(backup.delete_record(applied.backup_id))
        self.assertEqual(list((env.BACKUP_DIR / "blobs").glob("*/*")), [])


class MarkerPatch(lifecycle.Patch):
    """在同一文件末尾追加/精确移除一行标记，模拟两个注入同一资源的补丁。"""

    def __init__(self, patch_id, target):
        self.meta = lifecycle.PatchMeta(id=patch_id, name=patch_id, mode="inject")
        self.target = target
        self.marker = f"// {patch_id}"

    def apply(self, ctx):
        text = self.target.read_text()
        if self.marker not in text and not ctx.dry_run:
            ctx.write(self.target, text + "\n" + self.marker)
        return lifecycle.ApplyResult(ok=True)

    def revert(self, ctx):
        text = self.target.read_text()
        if self.marker in text and not ctx.dry_run:
            ctx.write(self.target, text.replace("\n" + self.marker, ""))
        return lifecycle.ApplyResult(ok=True)

    def residue_free(self, ctx):
        return self.marker not in self.target.read_text()


class SharedFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-shared-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "bundle.js"
        self.target.write_text("original")
        self.states = {}
        for obj, name, kwargs in [
            (env, "BACKUP_DIR", {"new": self.root / "backups"}),
            (env, "ensure_dirs", {"return_value": None}),
            (lifecycle, "_log", {}),
            (backup, "_log", {}),
            (lifecycle._store.CONFIG, "all", {"return_value": {}}),
            (lifecycle._store, "patch_state",
             {"side_effect": lambda pid: copy.deepcopy(self.states.get(pid, {}))}),
            (lifecycle._store, "set_patch_state",
             {"side_effect": lambda pid, **v: self.states.setdefault(pid, {}).update(v)}),
        ]:
            active = patch.object(obj, name, **kwargs)
            active.start()
            self.addCleanup(active.stop)
        self.first = MarkerPatch("first", self.target)
        self.second = MarkerPatch("second", self.target)
        self.assertTrue(lifecycle.enable(self.first).ok)
        self.assertTrue(lifecycle.enable(self.second).ok)

    def test_disabling_earlier_patch_keeps_later_injection(self):
        result = lifecycle.disable(self.first)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(self.states["first"]["rollback_pending"])
        self.assertEqual(self.target.read_text(), "original\n// second")
        self.assertTrue(lifecycle.disable(self.second).ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_disabling_later_patch_restores_exact_bytes(self):
        self.assertTrue(lifecycle.disable(self.second).ok)
        self.assertEqual(self.target.read_text(), "original\n// first")
        self.assertTrue(lifecycle.disable(self.first).ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_foreign_change_without_precise_revert_still_reports_drift(self):
        self.target.write_text("original\n// first\n// second\n// upgrade")
        self.second.residue_free = lambda ctx: None
        result = lifecycle.disable(self.second)
        self.assertFalse(result.ok)
        self.assertTrue(self.states["second"]["rollback_pending"])


if __name__ == "__main__":
    unittest.main()
