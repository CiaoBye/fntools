"""Recovery audit regressions using actual files and independent processes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SERVER = Path(__file__).resolve().parents[1] / "app/server"
sys.path.insert(0, str(SERVER))
from core import backup, env, store
from core import patch as lifecycle
from core.locking import OPERATIONS


class RecoveryAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fntools-audit-recovery-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for obj, name, value in [
            (env, "DATA_ROOT", self.root), (env, "BACKUP_DIR", self.root / "backups"),
            (env, "ensure_dirs", lambda: None),
            (store.STATE, "path", self.root / "state.json"),
            (store.CONFIG, "path", self.root / "config.json"),
            (backup._log, "audit", lambda *a, **k: None),
        ]:
            active = patch.object(obj, name, value)
            active.start()
            self.addCleanup(active.stop)
        self.target = self.root / "file.txt"
        self.target.write_text("original")

    def worker(self, *, fail=False):
        target = self.target
        class Worker(lifecycle.Patch):
            meta = lifecycle.PatchMeta(id="audit-worker", name="Audit", mode="inject")
            def apply(self, ctx):
                if target.read_text() == "original":
                    ctx.write(target, "patched")
                return lifecycle.ApplyResult(ok=not fail)
        return Worker()

    def test_failed_apply_and_failed_rollback_can_be_disabled_later(self):
        write = backup.atomic_write
        def denied(path, content, **kw):
            if content == b"original":
                raise PermissionError("restore unavailable")
            return write(path, content, **kw)
        worker = self.worker(fail=True)
        with patch.object(backup, "atomic_write", side_effect=denied):
            result = lifecycle.enable(worker)
        self.assertFalse(result.ok)
        rec = backup.find_record(result.backup_id)
        self.assertFalse(rec.applied)
        self.assertEqual(rec.phase, "rollback-pending")
        self.assertTrue(lifecycle.disable(worker).ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_uncommitted_tracked_write_is_recovered_by_rollback_all(self):
        mgr = backup.BackupManager("audit-pending")
        backup.write_file_tracked(mgr, self.target, "patched")
        self.assertFalse(backup.find_record(mgr.record.backup_id).applied)
        result = backup.rollback_all()
        self.assertEqual(len(result), 1)
        self.assertFalse(result[0]["errors"] or result[0]["skipped"])
        self.assertEqual(self.target.read_text(), "original")

    def test_failed_service_stop_keeps_enabled_until_retry_succeeds(self):
        worker = self.worker()
        worker.meta.mode = "service"
        store.set_patch_state(worker.meta.id, enabled=True)
        worker.revert = lambda ctx: lifecycle.ApplyResult(ok=False, message="worker still running")
        self.assertFalse(lifecycle.disable(worker).ok)
        self.assertTrue(store.patch_state(worker.meta.id)["enabled"])
        worker.revert = lambda ctx: lifecycle.ApplyResult(ok=True)
        self.assertTrue(lifecycle.disable(worker).ok)
        self.assertFalse(store.patch_state(worker.meta.id)["enabled"])

    def test_remote_service_disable_clears_obsolete_backup_reference(self):
        worker = self.worker()
        worker.meta.mode = "service"
        worker.meta.file_recovery_required = False
        store.set_patch_state(worker.meta.id, enabled=True, backup_id="missing-old-empty-record")
        result = lifecycle.disable(worker)
        self.assertTrue(result.ok)
        self.assertTrue(result.warnings)
        state = store.patch_state(worker.meta.id)
        self.assertFalse(state["enabled"] or state["rollback_pending"])
        self.assertIsNone(state["backup_id"])

    def test_remote_service_reenable_does_not_keep_obsolete_backup_reference(self):
        worker = self.worker()
        worker.meta.mode = "service"
        worker.meta.file_recovery_required = False
        worker.apply = lambda ctx: lifecycle.ApplyResult(ok=True)
        store.set_patch_state(worker.meta.id, enabled=True, backup_id="missing-old-empty-record")
        self.assertTrue(lifecycle.enable(worker).ok)
        self.assertIsNone(store.patch_state(worker.meta.id)["backup_id"])

    def test_missing_file_recovery_point_remains_a_failure_for_other_patches(self):
        for mode in ("inject", "service"):
            worker = self.worker()
            worker.meta.mode = mode
            store.set_patch_state(worker.meta.id, enabled=True, backup_id="missing-file-record")
            self.assertFalse(lifecycle.disable(worker).ok)
            self.assertTrue(store.patch_state(worker.meta.id)["rollback_pending"])

    def test_remote_service_still_restores_an_existing_file_snapshot(self):
        worker = self.worker()
        worker.meta.mode = "service"
        worker.meta.file_recovery_required = False
        self.assertTrue(lifecycle.enable(worker).ok)
        self.assertEqual(self.target.read_text(), "patched")
        self.assertTrue(lifecycle.disable(worker).ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_crash_after_track_preserves_intent_and_external_change(self):
        script = """
import os,sys
sys.path.insert(0,sys.argv[1])
from core.backup import BackupManager
from pathlib import Path
manager=BackupManager('crash-test')
manager.track(sys.argv[2])
Path(sys.argv[2]).write_text('unconfirmed crash write')
os._exit(0)
"""
        process_env = {**os.environ, "TRIM_PKGVAR": str(self.root), "PYTHONDONTWRITEBYTECODE": "1"}
        subprocess.run([sys.executable, "-c", script, str(SERVER), str(self.target)],
                       env=process_env, check=True, timeout=10)
        self.assertTrue(backup.list_records())
        result = backup.rollback_all()
        self.assertTrue(result[0]["skipped"])
        self.assertEqual(self.target.read_text(), "unconfirmed crash write")
        backup.rollback_all(force=True)
        self.assertEqual(self.target.read_text(), "original")

    def test_pending_without_write_finishes_safely(self):
        manager = backup.BackupManager("not-written")
        manager.track(self.target)
        result = backup.rollback_all()
        self.assertFalse(result[0]["skipped"] or result[0]["errors"])
        self.assertTrue(backup.find_record(manager.record.backup_id).reverted)

    def test_failed_precise_revert_cannot_reinstall_patch_during_rollback_all(self):
        worker = self.worker()
        self.assertTrue(lifecycle.enable(worker).ok)
        def failed_revert(ctx):
            ctx.write(self.target, "original")
            return lifecycle.ApplyResult(ok=False, message="cleanup failed")
        worker.revert = failed_revert
        self.assertFalse(lifecycle.disable(worker).ok)
        self.assertEqual(self.target.read_text(), "original")
        backup.rollback_all()
        self.assertEqual(self.target.read_text(), "original")

    def test_interrupted_precise_revert_follows_original_recovery_point(self):
        applied = lifecycle.enable(self.worker())
        cleanup = backup.BackupManager("audit-worker", meta={"recovery_role": "revert",
                                                          "source_backup_id": applied.backup_id})
        backup.write_file_tracked(cleanup, self.target, "partially cleaned")
        backup.rollback_all(force=True)
        self.assertEqual(self.target.read_text(), "original")
        self.assertTrue(backup.find_record(cleanup.record.backup_id).reverted)

    def test_stale_rollback_does_not_overwrite_changes_after_completed_restore(self):
        manager = backup.BackupManager("stale")
        backup.write_file_tracked(manager, self.target, "patched")
        manager.commit()
        stale = backup.BackupManager.__new__(backup.BackupManager)
        stale.record = backup.find_record(manager.record.backup_id)
        stale._counter = 0
        manager.rollback()
        self.target.write_text("user change after restore")
        result = stale.rollback(force=True)
        self.assertEqual(result["restored"], [])
        self.assertEqual(self.target.read_text(), "user change after restore")

    def test_same_second_reverse_uuid_still_restores_original(self):
        with patch.object(backup.uuid, "uuid4", side_effect=[SimpleNamespace(hex="ffffff"),
                                                           SimpleNamespace(hex="000000")]), \
             patch.object(backup.time, "strftime", return_value="20261002-120000"):
            for content in ("first", "second"):
                manager = backup.BackupManager("icon")
                backup.write_file_tracked(manager, self.target, content)
                manager.commit()
        results = backup.rollback_all()
        self.assertTrue(all(not (r["skipped"] or r["errors"]) for r in results))
        self.assertEqual(self.target.read_text(), "original")

    def test_concurrent_enable_is_serial_and_keeps_original(self):
        worker = self.worker()
        original_apply = worker.apply
        entered = threading.Event()
        release = threading.Event()
        calls = []
        def blocked(ctx):
            calls.append(threading.current_thread().name)
            entered.set()
            release.wait(3)
            return original_apply(ctx)
        worker.apply = blocked
        results = []
        first = threading.Thread(target=lambda: results.append(lifecycle.enable(worker)), name="first")
        second = threading.Thread(target=lambda: results.append(lifecycle.enable(worker)), name="second")
        first.start()
        self.assertTrue(entered.wait(2))
        second.start()
        time.sleep(0.05)
        self.assertEqual(calls, ["first"])
        release.set()
        first.join(3); second.join(3)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.ok for r in results))
        self.assertTrue(lifecycle.disable(worker).ok)
        self.assertEqual(self.target.read_text(), "original")

    def test_operation_lock_blocks_another_process_but_not_state_reads(self):
        script = """
import sys
sys.path.insert(0,sys.argv[1])
from core.locking import OPERATIONS
from pathlib import Path
Path(sys.argv[2]).write_text('ready')
with OPERATIONS:
    Path(sys.argv[3]).write_text('acquired')
"""
        ready, acquired = self.root / "ready", self.root / "acquired"
        process_env = {**os.environ, "TRIM_PKGVAR": str(self.root), "PYTHONDONTWRITEBYTECODE": "1"}
        with OPERATIONS:
            child = subprocess.Popen([sys.executable, "-c", script, str(SERVER), str(ready), str(acquired)],
                                     env=process_env)
            self.addCleanup(lambda: child.poll() is None and child.kill())
            limit = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < limit:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            self.assertFalse(acquired.exists())
            state_read = threading.Thread(target=store.CONFIG.all)
            state_read.start(); state_read.join(2)
            self.assertFalse(state_read.is_alive())
        self.assertEqual(child.wait(timeout=3), 0)
        self.assertTrue(acquired.exists())

    def test_cross_process_config_updates_keep_all_keys(self):
        script = """
import sys
sys.path.insert(0,sys.argv[1])
from core.store import CONFIG
for n in range(12):
    CONFIG.set(sys.argv[2]+str(n),n)
"""
        process_env = {**os.environ, "TRIM_PKGVAR": str(self.root), "PYTHONDONTWRITEBYTECODE": "1"}
        children = [subprocess.Popen([sys.executable, "-c", script, str(SERVER), prefix], env=process_env)
                    for prefix in ("a", "b")]
        for child in children:
            self.assertEqual(child.wait(timeout=10), 0)
        values = store.CONFIG.all()
        self.assertTrue(all(values[prefix + str(n)] == n for prefix in ("a", "b") for n in range(12)))

    def test_secret_temp_is_private_and_failure_cleans_it(self):
        config = self.root / "config.json"
        store.save_json_atomic(config, {"token": "old"})
        temps = []
        def denied(src, dst):
            temps.append(Path(src))
            self.assertEqual(Path(src).stat().st_mode & 0o777, 0o600)
            raise OSError("disk failure")
        with patch.object(store.os, "replace", side_effect=denied):
            with self.assertRaises(OSError):
                store.save_json_atomic(config, {"token": "new"})
        self.assertTrue(temps)
        self.assertTrue(all(not p.exists() for p in temps))
        self.assertEqual(store._load(config), {"token": "old"})
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
