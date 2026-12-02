"""Read-only rollback previews follow the active recovery rules."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

import server
from core import backup, env


class BackupPreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-backup-preview-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for owner, name, value in (
            (env, "DATA_ROOT", self.root / "data"),
            (env, "BACKUP_DIR", self.root / "data" / "backups"),
            (env, "LOG_DIR", self.root / "data" / "logs"),
            (backup._log, "audit", Mock()),
        ):
            active = patch.object(owner, name, value)
            active.start()
            self.addCleanup(active.stop)

    def changed_file(self, manager, name):
        target = self.root / name
        target.write_text(f"original {name}")
        backup.write_file_tracked(manager, target, f"patched {name}")
        return target

    def test_preview_matches_rollback_actions_without_writing(self):
        manager = backup.BackupManager("preview")
        restore = self.changed_file(manager, "restore")
        remove = self.root / "remove"
        backup.write_file_tracked(manager, remove, "created by patch")
        drift = self.changed_file(manager, "drift")
        missing = self.changed_file(manager, "missing")
        corrupt = self.changed_file(manager, "corrupt")
        absent = self.root / "absent"
        manager.track(absent)
        manager.commit()
        drift.write_text("external change")
        blobs = {item.path: env.BACKUP_DIR / item.blob for item in manager.record.items if item.blob}
        blobs[str(missing)].unlink()
        blobs[str(corrupt)].write_text("bad backup data")
        before_journal = manager.record.path.read_bytes()
        before_names = sorted(self.root.rglob("*"))

        preview = backup.preview_rollback(manager.record.backup_id)

        self.assertFalse(preview["ok"])
        self.assertEqual(preview["phase"], "committed")
        rows = {row["path"]: row for row in preview["items"]}
        self.assertEqual({name: rows[str(target)]["action"] for name, target in
                          (("restore", restore), ("remove", remove), ("drift", drift),
                           ("missing", missing), ("corrupt", corrupt), ("absent", absent))},
                         {"restore": "restore", "remove": "remove", "drift": "skip",
                          "missing": "error", "corrupt": "error", "absent": "unchanged"})
        self.assertIn("sha256", rows[str(corrupt)]["reason"])
        self.assertEqual(restore.read_text(), "patched restore")
        self.assertEqual(remove.read_text(), "created by patch")
        self.assertEqual(drift.read_text(), "external change")
        self.assertEqual(manager.record.path.read_bytes(), before_journal)
        self.assertEqual(sorted(self.root.rglob("*")), before_names)

        result = backup.rollback_record(manager.record.backup_id)
        self.assertEqual(result["restored"], [str(restore)])
        self.assertEqual(result["removed"], [str(remove)])
        self.assertEqual([row["path"] for row in result["skipped"]], [str(drift)])
        self.assertEqual({row["path"] for row in result["errors"]}, {str(missing), str(corrupt)})
        retry = backup.preview_rollback(manager.record.backup_id)
        self.assertEqual(retry["phase"], "rollback-pending")
        retried = {row["path"]: row["action"] for row in retry["items"]}
        self.assertEqual(retried[str(restore)], "unchanged")
        self.assertEqual(retried[str(remove)], "unchanged")

    def test_interrupted_record_leaves_unverified_change_in_place(self):
        manager = backup.BackupManager("interrupted")
        changed = self.root / "changed"
        changed.write_text("original changed")
        manager.track(changed)
        changed.write_text("patched changed")
        stable = self.root / "stable"
        stable.write_text("untouched")
        manager.track(stable)
        before = manager.record.path.read_bytes()

        preview = backup.preview_rollback(manager.record.backup_id)

        self.assertFalse(preview["ok"])
        self.assertEqual(preview["phase"], "pending")
        self.assertEqual([(row["path"], row["action"]) for row in preview["items"]],
                         [(str(stable), "unchanged"), (str(changed), "skip")])
        self.assertEqual(changed.read_text(), "patched changed")
        self.assertEqual(manager.record.path.read_bytes(), before)

    def test_non_object_record_is_reported_and_protects_blobs_from_gc(self):
        valid = backup.BackupManager("valid")
        self.changed_file(valid, "valid")
        valid.commit()
        orphan = env.BACKUP_DIR / "blobs" / "zz" / "orphan"
        orphan.parent.mkdir()
        orphan.write_bytes(b"old unreferenced data")
        old = time.time() - 7200
        os.utime(orphan, (old, old))

        for value in (None, [], "text", 1, True):
            with self.subTest(value=value):
                bad = env.BACKUP_DIR / "bad.json"
                bad.write_text(json.dumps(value))
                with self.assertRaisesRegex(ValueError, "JSON 对象"):
                    backup.BackupRecord.load(bad)
                records, errors = backup.scan_records()
                self.assertEqual([rec.backup_id for rec in records], [valid.record.backup_id])
                self.assertEqual([err["backup_id"] for err in errors], [bad.stem])
                self.assertEqual(backup.gc_blobs(), 0)
                self.assertTrue(orphan.exists())
        bad.unlink()
        self.assertEqual(backup.gc_blobs(), 1)
        self.assertFalse(orphan.exists())

    def test_interrupted_disable_uses_original_recovery_point(self):
        applied = backup.BackupManager("linked")
        target = self.changed_file(applied, "linked")
        applied.commit()
        cleanup = backup.BackupManager("linked", meta={
            "recovery_role": "revert", "source_backup_id": applied.record.backup_id,
        })
        cleanup.track(target)

        preview = backup.preview_rollback(cleanup.record.backup_id)

        self.assertTrue(preview["ok"])
        self.assertEqual(preview["source_backup_id"], applied.record.backup_id)
        self.assertEqual(preview["items"], [{"path": str(target), "action": "restore"}])
        self.assertEqual(backup.find_record(cleanup.record.backup_id).phase, "pending")
        self.assertEqual(backup.find_record(applied.record.backup_id).phase, "committed")
        self.assertEqual(target.read_text(), "patched linked")

        applied.record.path.unlink()
        preview = backup.preview_rollback(cleanup.record.backup_id)
        self.assertFalse(preview["ok"])
        self.assertEqual(preview["items"][0]["action"], "error")
        self.assertIn("原始恢复点", preview["items"][0]["reason"])

    def test_cleanup_recovery_cycle_returns_error(self):
        left = backup.BackupManager("cycle")
        right = backup.BackupManager("cycle")
        left.record.meta = {"recovery_role": "revert", "source_backup_id": right.record.backup_id}
        right.record.meta = {"recovery_role": "revert", "source_backup_id": left.record.backup_id}
        left.record.save()
        right.record.save()

        preview = backup.preview_rollback(left.record.backup_id)
        self.assertFalse(preview["ok"])
        self.assertIn("引用形成循环", preview["items"][0]["reason"])
        self.assertTrue(backup.rollback_record(left.record.backup_id)["errors"])

    def test_missing_directory_snapshot_does_not_delete_live_directory(self):
        manager = backup.BackupManager("directory")
        directory = self.root / "directory"
        directory.mkdir()
        item = manager.track(directory)
        (directory / "existing").write_text("live data")
        manager.commit()
        shutil.rmtree(env.BACKUP_DIR / item.blob)

        preview = backup.preview_rollback(manager.record.backup_id)
        self.assertEqual(preview["items"][0]["action"], "error")
        self.assertTrue(backup.rollback_record(manager.record.backup_id)["errors"])
        self.assertEqual((directory / "existing").read_text(), "live data")

    def test_preview_route_handles_legacy_record_and_rejects_other_methods(self):
        manager = backup.BackupManager("legacy")
        target = self.changed_file(manager, "legacy")
        manager.commit()
        raw = json.loads(manager.record.path.read_text())
        for field in ("phase", "created_ns", "rollback_completed"):
            raw.pop(field)
        for field in ("uid", "gid", "after_sha256"):
            raw["items"][0].pop(field)
        manager.record.path.write_text(json.dumps(raw))
        handler = server.Handler.__new__(server.Handler)
        handler.json = Mock()
        handler.read_json = Mock(side_effect=AssertionError("no request body expected"))
        path = f"/api/backups/{manager.record.backup_id}/preview"

        handler._api_inner("GET", path, {})
        code, preview = handler.json.call_args.args
        self.assertEqual(code, 200)
        self.assertEqual(preview["phase"], "committed")
        self.assertEqual(preview["items"], [{"path": str(target), "action": "restore"}])
        handler._api_inner("GET", "/api/backups/unknown/preview", {})
        self.assertEqual(handler.json.call_args.args[0], 404)
        for method in ("POST", "DELETE"):
            handler._api_inner(method, path, {})
            self.assertEqual(handler.json.call_args.args[0], 405)
        self.assertTrue(manager.record.path.exists())


if __name__ == "__main__":
    unittest.main()
