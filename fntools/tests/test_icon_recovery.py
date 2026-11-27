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

from core import backup, docker_web_mount, env, store
from patches import compose_icons, docker_icon_manager, fnos_app_icons


class _FakeBindMount:
    def __init__(self):
        self.mounted: dict[str, Path] = {}

    def is_mounted(self, target: Path) -> bool:
        return str(target) in self.mounted

    def bind_mount_ro(self, src: Path, target: Path, *, dry_run: bool = False):
        if dry_run:
            return True, "dry-run"
        self.mounted[str(target)] = Path(src)
        return True, "mounted"

    def bind_umount(self, target: Path, *, dry_run: bool = False):
        if dry_run:
            return True, "dry-run"
        self.mounted.pop(str(target), None)
        return True, "unmounted"

    def remount_replace(self, src: Path, target: Path, write_fn, *, dry_run: bool = False):
        if dry_run:
            return True, "dry-run"
        self.bind_umount(target)
        write_fn(src)
        return self.bind_mount_ro(src, target)

PNG = b"\x89PNG\r\n\x1a\n"


def _chunk(kind, data):
    import struct
    import zlib
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def _png(tag):
    """结构完整的 1x1 PNG；用 tEXt 块区分内容（写入侧会校验 PNG 完整性）。"""
    import struct
    import zlib
    return (PNG + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
            + _chunk(b"tEXt", b"tag\x00" + tag)
            + _chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\x00"))
            + _chunk(b"IEND", b""))


ORIGINAL, FIRST, SECOND, THIRD, UPGRADED = [_png(value) for value in
    (b"official", b"first", b"second", b"third", b"new-official")]


class IconRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fntools-icon-recovery-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        runtime = self.root / "runtime"
        self.fake_bm = _FakeBindMount()
        docker_html = self.root / "www" / "apps" / "docker" / "index.html"
        docker_html.parent.mkdir(parents=True)
        docker_html.write_text("<html><head></head><body></body></html>", encoding="utf-8")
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
            (fnos_app_icons, "_bind_mount", self.fake_bm),
            (docker_web_mount, "DOCKER_HTML", docker_html),
            (docker_web_mount, "STATIC_DIR", self.root / "dockermgr_static"),
            (docker_web_mount, "_bind_mount", self.fake_bm),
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

    def test_apps_repeated_replace_keeps_original_and_unmounts_on_restore(self):
        first, second = self._app_write(FIRST), self._app_write(SECOND)
        self.assertTrue(first["mounted"])
        self.assertTrue(second["mounted"])
        self.assertTrue(self.fake_bm.is_mounted(self.app_target))
        self.assertEqual(self.apps._stored_path("trim.docker").read_bytes(), SECOND)
        self.assertEqual(self.app_target.read_bytes(), ORIGINAL)
        self.assertEqual(self.apps._restore_apps(["trim.docker"])["restored"], 1)
        self.assertFalse(self.fake_bm.is_mounted(self.app_target))
        self.assertFalse(self.apps._stored_path("trim.docker").exists())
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

    def test_docker_write_migrates_legacy_chain(self):
        target = self.docker._icons_dir() / "demo.png"
        target.write_bytes(ORIGINAL)
        records = self._legacy_history(docker_icon_manager.PATCH_ID, target, (FIRST, SECOND))
        self.docker._save_assignment("demo", {"file": "demo.png", "backup_id": records[-1].backup_id,
            "sha256": hashlib.sha256(SECOND).hexdigest(), "existed_before": True})
        latest = self._docker_write(THIRD)
        self.assertEqual(latest["backup_id"], records[0].backup_id)
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertEqual(target.read_bytes(), ORIGINAL)
        self.assertEqual(backup.rollback_all(force=True), [])

    def test_legacy_migration_keeps_retryable_baseline_after_drift(self):
        target = self.docker._icons_dir() / "demo.png"
        target.write_bytes(ORIGINAL)
        records = self._legacy_history(docker_icon_manager.PATCH_ID, target, (FIRST, SECOND))
        self.docker._save_assignment("demo", {"file": "demo.png", "backup_id": records[-1].backup_id,
            "sha256": hashlib.sha256(SECOND).hexdigest(), "existed_before": True})
        target.write_bytes(THIRD)
        for _ in range(2):
            result = self.docker._restore_slugs(["demo"])
            self.assertEqual(result["restored"], 0)
            self.assertEqual(result["results"][0]["status"], "skipped")
            self.assertEqual(target.read_bytes(), THIRD)
            self.assertEqual(self.docker._assignments()["demo"]["backup_id"], records[0].backup_id)
        target.write_bytes(SECOND)
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertEqual(target.read_bytes(), ORIGINAL)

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

    def test_docker_system_upgrade_uses_new_official_baseline(self):
        target = self.docker._icons_dir() / "demo.png"
        target.write_bytes(ORIGINAL)
        old = self._docker_write(FIRST)
        target.write_bytes(UPGRADED)
        latest = self._docker_write(SECOND)
        self.assertNotEqual(latest["backup_id"], old["backup_id"])
        self.assertTrue(backup.find_record(old["backup_id"]).reverted)
        self.assertEqual(self.docker._restore_slugs(["demo"])["restored"], 1)
        self.assertEqual(target.read_bytes(), UPGRADED)
        self.assertEqual(backup.rollback_all(force=True), [])

    def test_apps_restore_missing_remounts_and_keeps_upgraded_underlying_file(self):
        self._app_write(FIRST)
        self.fake_bm.mounted.clear()
        self.app_target.write_bytes(UPGRADED)
        self.assertEqual(self.apps.restore_missing(), 1)
        self.assertTrue(self.fake_bm.is_mounted(self.app_target))
        self.assertEqual(self.apps._restore_apps(["trim.docker"])["restored"], 1)
        self.assertFalse(self.fake_bm.is_mounted(self.app_target))
        self.assertEqual(self.app_target.read_bytes(), UPGRADED)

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
