"""Icon recovery baselines, legacy migrations and concurrent assignment safety."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import sys
import subprocess
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

_SERVER = Path(__file__).resolve().parents[1] / "app" / "server"
sys.path.insert(0, str(_SERVER))
_IMPORT_ROOT = Path(tempfile.mkdtemp(prefix="fntools-icon-recovery-import-"))
os.environ["TRIM_PKGVAR"] = str(_IMPORT_ROOT / "var")
atexit.register(shutil.rmtree, _IMPORT_ROOT, ignore_errors=True)

from core import backup, env, store
from patches import compose_icons, docker_icon_manager, fnos_app_icons

PNG = b"\x89PNG\r\n\x1a\n"
ORIGINAL, FIRST, SECOND, THIRD, UPGRADED = [PNG + value for value in
    (b"official", b"first", b"second", b"third", b"new-official")]


class IconRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fntools-icon-recovery-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        runtime = self.root / "runtime"
        for obj, name, value in [
            (env, "DATA_ROOT", runtime),
            (env, "BACKUP_DIR", runtime / "backups"),
            (env, "LOG_DIR", runtime / "logs"),
            (env, "ensure_dirs", lambda: None),
            (store.STATE, "path", runtime / "state.json"),
            (store.CONFIG, "path", runtime / "config.json"),
            (backup, "_log", MagicMock()),
            (docker_icon_manager, "FNOS_ICONS_DIR", self.root / "docker"),
            (fnos_app_icons, "FNOS_APP_ICONS_DIR", self.root / "apps"),
        ]:
            self.stack.enter_context(patch.object(obj, name, value))
        self.docker = docker_icon_manager.DockerIconManager()
        self.apps = fnos_app_icons.FnosAppIcons()
        self.compose = compose_icons.ComposeIcons()
        self.docker._icons_dir().mkdir()
        self.app_target = self.apps._target("trim.docker")
        self.app_target.parent.mkdir(parents=True)
        self.app_target.write_bytes(ORIGINAL)

    def _docker_write(self, data, slug="demo"):
        return self.docker._write_icon(slug, data, container=slug, source="upload", name=slug)

    def _app_write(self, data):
        return self.apps._write_icon("trim.docker", data, source="upload", name="demo")

    def _legacy_history(self, patch_id, target, contents):
        records = []
        for data in contents:
            manager = backup.BackupManager(patch_id, reason="legacy icon replacement")
            manager.track(target)
            backup.atomic_write(target, data, mode=0o644)
            records.append(manager.commit())
        # Real older installations lack the new transaction fields.
        for record in records:
            legacy = record.to_dict()
            legacy.pop("created_ns", None)
            legacy.pop("phase", None)
            record.path.write_text(json.dumps(legacy), encoding="utf-8")
        return records

    def test_docker_repeated_replace_restores_first_original(self):
        target = self.docker._icons_dir() / "demo.png"
        target.write_bytes(ORIGINAL)
        first = self._docker_write(FIRST)
        second = self._docker_write(SECOND)
        self.assertEqual(first["backup_id"], second["backup_id"])
        self.assertTrue(second["existed_before"])
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertEqual(target.read_bytes(), ORIGINAL)
        self.assertEqual(backup.rollback_all(), [])

    def test_docker_repeated_new_icon_restore_removes_it(self):
        first = self._docker_write(FIRST)
        second = self._docker_write(SECOND)
        self.assertEqual(first["backup_id"], second["backup_id"])
        self.assertFalse(second["existed_before"])
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertFalse((self.docker._icons_dir() / "demo.png").exists())
        self.assertEqual(backup.rollback_all(), [])

    def test_apps_repeated_replace_restores_first_original(self):
        first, second = self._app_write(FIRST), self._app_write(SECOND)
        self.assertEqual(first["backup_id"], second["backup_id"])
        self.assertEqual(self.apps._restore_apps(["trim.docker"])["restored"], 1)
        self.assertEqual(self.app_target.read_bytes(), ORIGINAL)
        self.assertEqual(backup.rollback_all(), [])

    def test_docker_restore_migrates_legacy_chain(self):
        target = self.docker._icons_dir() / "demo.png"
        target.write_bytes(ORIGINAL)
        records = self._legacy_history(docker_icon_manager.PATCH_ID, target, (FIRST, SECOND, THIRD))
        self.docker._save_assignment("demo", {"file": "demo.png", "backup_id": records[-1].backup_id,
            "sha256": hashlib.sha256(THIRD).hexdigest(), "existed_before": True})
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertEqual(target.read_bytes(), ORIGINAL)
        self.assertTrue(all(r.reverted for r in backup.list_records()))
        self.assertEqual(backup.rollback_all(force=True), [])

    def test_app_write_migrates_legacy_chain(self):
        records = self._legacy_history(fnos_app_icons.PATCH_ID, self.app_target, (FIRST, SECOND))
        self.apps._save_assignment("trim.docker", {"backup_id": records[-1].backup_id,
            "sha256": hashlib.sha256(SECOND).hexdigest()})
        latest = self._app_write(THIRD)
        self.assertEqual(latest["backup_id"], records[0].backup_id)
        self.assertEqual(self.apps._restore_apps(["trim.docker"])["restored"], 1)
        self.assertEqual(self.app_target.read_bytes(), ORIGINAL)
        self.assertEqual(backup.rollback_all(force=True), [])

    def test_legacy_migration_keeps_retryable_baseline_after_drift(self):
        records = self._legacy_history(fnos_app_icons.PATCH_ID, self.app_target, (FIRST, SECOND))
        self.apps._save_assignment("trim.docker", {"backup_id": records[-1].backup_id,
            "sha256": hashlib.sha256(SECOND).hexdigest()})
        self.app_target.write_bytes(THIRD)
        for _ in range(2):
            result = self.apps._restore_apps(["trim.docker"])
            self.assertEqual(result["restored"], 0)
            self.assertEqual(result["results"][0]["status"], "skipped")
            self.assertEqual(self.app_target.read_bytes(), THIRD)
            self.assertEqual(self.apps._assignments()["trim.docker"]["backup_id"], records[0].backup_id)
        self.app_target.write_bytes(SECOND)
        self.assertEqual(self.apps._restore_apps(["trim.docker"])["restored"], 1)
        self.assertEqual(self.app_target.read_bytes(), ORIGINAL)

    def test_interrupted_legacy_migration_follows_superseded_reference(self):
        target = self.docker._icons_dir() / "demo.png"
        target.write_bytes(ORIGINAL)
        records = self._legacy_history(docker_icon_manager.PATCH_ID, target, (FIRST, SECOND))
        entry = {"file": "demo.png", "backup_id": records[-1].backup_id,
            "sha256": hashlib.sha256(SECOND).hexdigest(), "existed_before": True}
        self.docker._save_assignment("demo", entry)
        # Migration finished its record updates, but crashed before updating STATE.
        from core import icon_recovery
        icon_recovery.normalize(docker_icon_manager.PATCH_ID, target, entry)
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertEqual(target.read_bytes(), ORIGINAL)

    def test_system_upgrade_uses_new_official_baseline(self):
        old = self._app_write(FIRST)
        self.app_target.write_bytes(UPGRADED)
        latest = self._app_write(SECOND)
        self.assertNotEqual(latest["backup_id"], old["backup_id"])
        self.assertTrue(backup.find_record(old["backup_id"]).reverted)
        self.assertEqual(self.apps._restore_apps(["trim.docker"])["restored"], 1)
        self.assertEqual(self.app_target.read_bytes(), UPGRADED)
        self.assertEqual(backup.rollback_all(force=True), [])

    def test_restore_missing_records_upgrade_original(self):
        self._app_write(FIRST)
        self.app_target.write_bytes(UPGRADED)
        self.assertEqual(self.apps.restore_missing(), 1)
        self.assertEqual(self.app_target.read_bytes(), FIRST)
        self.assertEqual(self.apps._restore_apps(["trim.docker"])["restored"], 1)
        self.assertEqual(self.app_target.read_bytes(), UPGRADED)

    def test_restore_missing_keeps_original_if_target_was_deleted(self):
        self._app_write(FIRST)
        self.app_target.unlink()
        self.assertEqual(self.apps.restore_missing(), 1)
        self.assertEqual(self.apps._restore_apps(["trim.docker"])["restored"], 1)
        self.assertEqual(self.app_target.read_bytes(), ORIGINAL)

    def test_missing_backup_does_not_delete_originally_existing_docker_icon(self):
        target = self.docker._icons_dir() / "demo.png"
        target.write_bytes(ORIGINAL)
        entry = self._docker_write(FIRST)
        backup.find_record(entry["backup_id"]).path.unlink()
        result = self.docker._restore_slugs(["demo"])
        self.assertEqual(result["restored"], 0)
        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertEqual(target.read_bytes(), FIRST)
        self.assertIn("demo", self.docker._assignments())

    def test_missing_backup_can_remove_verified_new_docker_icon(self):
        entry = self._docker_write(FIRST)
        backup.find_record(entry["backup_id"]).path.unlink()
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertFalse((self.docker._icons_dir() / "demo.png").exists())

    def test_compose_restore_keeps_foreign_change(self):
        self.compose._write_icon("demo", FIRST, source="upload", name="demo")
        target = self.compose._icon_path("demo")
        target.write_bytes(SECOND)
        _, result = self.compose._api_restore({"project": "demo"})
        self.assertEqual(result["restored"], 0)
        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertEqual(target.read_bytes(), SECOND)
        self.assertIn("demo", self.compose._assignments())

    def test_compose_atomic_write_failure_keeps_old_content(self):
        self.compose._write_icon("demo", FIRST, source="upload", name="first")
        target = self.compose._icon_path("demo")
        original_replace = backup.os.replace

        def fail_target(source, destination):
            if Path(destination) == target:
                raise OSError("simulate failed icon replace")
            return original_replace(source, destination)

        with patch.object(backup.os, "replace", side_effect=fail_target):
            with self.assertRaises(OSError):
                self.compose._write_icon("demo", SECOND, source="upload", name="second")
        self.assertEqual(target.read_bytes(), FIRST)
        self.assertEqual(self.compose._assignments()["demo"]["name"], "first")
        self.assertEqual(list(target.parent.glob(".fntools-*.tmp")), [])

    def test_concurrent_assignment_updates_preserve_different_keys(self):
        for feature in (self.docker, self.apps, self.compose):
            barrier, errors = threading.Barrier(8), []

            def save(index):
                try:
                    barrier.wait(timeout=5)
                    feature._save_assignment(f"item-{index}", {"name": str(index)})
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=save, args=(i,)) for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertFalse(errors)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(set(feature._assignments()), {f"item-{i}" for i in range(8)})

    def test_concurrent_same_icon_writes_keep_original(self):
        target = self.docker._icons_dir() / "demo.png"
        target.write_bytes(ORIGINAL)
        barrier, errors = threading.Barrier(2), []

        def write(data):
            try:
                barrier.wait(timeout=5)
                self._docker_write(data)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(data,)) for data in (FIRST, SECOND)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertEqual(target.read_bytes(), ORIGINAL)

    def test_cross_process_assignment_updates_keep_both_keys(self):
        code = """
import sys
sys.path.insert(0, sys.argv[1])
from patches import docker_icon_manager, fnos_app_icons, compose_icons
feature = {'docker': docker_icon_manager.DockerIconManager,
           'apps': fnos_app_icons.FnosAppIcons,
           'compose': compose_icons.ComposeIcons}[sys.argv[2]]
feature._save_assignment(sys.argv[3], {'name': sys.argv[3]})
"""
        child_env = dict(os.environ, TRIM_PKGVAR=str(env.DATA_ROOT), PYTHONDONTWRITEBYTECODE="1")
        for name, feature in (("docker", self.docker), ("apps", self.apps), ("compose", self.compose)):
            children = [subprocess.Popen([sys.executable, "-c", code, str(_SERVER), name, key],
                env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for key in ("first", "second")]
            for child in children:
                _, errors = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, errors.decode())
            self.assertEqual(set(feature._assignments()), {"first", "second"})


if __name__ == "__main__":
    unittest.main()
