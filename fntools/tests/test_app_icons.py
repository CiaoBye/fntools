"""系统应用图标补丁的单元测试（只读 mount --bind 架构）。

覆盖：应用目录扫描、id 安全校验、只读挂载写入与卸载还原、
未挂载（overridden）检测与恢复挂载、缩略图接口、on_start 自动恢复与面板声明。
"""

from __future__ import annotations

import atexit
import base64
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_SERVER = Path(__file__).resolve().parent.parent / "app" / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-app-icons-"))
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

from core import bind_mount  # noqa: E402
from core import patch as _patch  # noqa: E402
from core import store as _store  # noqa: E402
from patches import fnos_app_icons as m  # noqa: E402

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
ORIGINAL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYPgPAAEDAQAIicLsAAAAAElFTkSuQmCC"
)
APPS = ("trim.docker", "trim.media", "trim.photos", "trim_underscore")


class _FakeBindMount:
    def __init__(self):
        self.mounted: dict[str, Path] = {}
        self.events: list[tuple[str, str]] = []

    def is_mounted(self, target: Path) -> bool:
        return str(target) in self.mounted

    def bind_mount_ro(self, src: Path, target: Path, *, dry_run: bool = False):
        if dry_run:
            return True, "dry-run"
        self.events.append(("bind_mount_ro", str(target)))
        self.mounted[str(target)] = Path(src)
        return True, "mounted"

    def bind_umount(self, target: Path, *, dry_run: bool = False):
        if dry_run:
            return True, "dry-run"
        self.events.append(("bind_umount", str(target)))
        self.mounted.pop(str(target), None)
        return True, "unmounted"

    def remount_replace(self, src: Path, target: Path, write_fn, *, dry_run: bool = False):
        if dry_run:
            return True, "dry-run"
        self.bind_umount(target)
        write_fn(src)
        return self.bind_mount_ro(src, target)


class AppIconTest(unittest.TestCase):
    def setUp(self):
        self.root = _TMP / f"icons-{self._testMethodName}"
        for appid in APPS:
            d = self.root / appid
            d.mkdir(parents=True, exist_ok=True)
            (d / "icon.png").write_bytes(ORIGINAL_PNG)
            (d / "._icon.png").write_bytes(b"mac-metadata")
        (self.root / "icon.png").write_bytes(b"dir-level-icon")
        self._orig_dir = m.FNOS_APP_ICONS_DIR
        self._orig_data = m._env.DATA_ROOT
        m.FNOS_APP_ICONS_DIR = self.root
        m._env.DATA_ROOT = _TMP / "var"
        self.fake_bm = _FakeBindMount()
        self._bm_patcher = patch.object(m, "_bind_mount", self.fake_bm)
        self._bm_patcher.start()
        self.patch = m.FnosAppIcons()
        _store.set_patch_state(m.PATCH_ID, assignments={}, enabled=False)

    def tearDown(self):
        self._bm_patcher.stop()
        m.FNOS_APP_ICONS_DIR = self._orig_dir
        m._env.DATA_ROOT = self._orig_data

    # ---- 扫描与校验 ---------------------------------------------------------
    def test_app_list_only_dirs_with_icon(self):
        self.assertEqual(sorted(self.patch._app_ids()), sorted(APPS))
        self.assertNotIn("icon.png", self.patch._app_ids())
        self.assertNotIn("._icon.png", self.patch._app_ids())

    def test_safe_appid_rejects_path_components(self):
        for bad in ("../etc", "a/b", "..", "", "x" * 80, "trim.docker;rm -rf /"):
            self.assertEqual(m._safe_appid(bad), "", bad)
        self.assertEqual(m._safe_appid("trim.docker"), "trim.docker")
        self.assertEqual(m._safe_appid("trim_core"), "trim_core")

    def test_titles_cover_known_apps(self):
        for appid in ("trim.docker", "trim.media", "trim.photos", "trim.file-manager"):
            self.assertIn(appid, m.APP_TITLES, appid)
        self.assertEqual(m.APP_TITLES.get("some.future-app", "some.future-app"),
                         "some.future-app")

    # ---- 只读挂载写入与还原 -------------------------------------------------
    def test_write_mounts_ro_without_touching_underlying_file_then_restore_umounts(self):
        entry = self.patch._write_icon("trim.docker", PNG_BYTES,
                                       source="hd", name="docker-1")
        target = self.root / "trim.docker" / "icon.png"
        # 底层 /usr/trim/www 原文件绝对不能被改动
        self.assertEqual(target.read_bytes(), ORIGINAL_PNG)
        self.assertTrue(self.fake_bm.is_mounted(target))
        self.assertEqual(self.patch._stored_path("trim.docker").read_bytes(), PNG_BYTES)
        self.assertEqual(entry["sha256"], m._sha256(PNG_BYTES))
        self.assertTrue(entry["mounted"])

        res = self.patch._restore_apps(["trim.docker"])
        self.assertEqual(res["restored"], 1)
        self.assertFalse(self.fake_bm.is_mounted(target))
        self.assertFalse(self.patch._stored_path("trim.docker").exists())
        self.assertEqual(target.read_bytes(), ORIGINAL_PNG)

    def test_reject_bad_input(self):
        with self.assertRaises(ValueError):
            self.patch._write_icon("../evil", PNG_BYTES, source="", name="")
        with self.assertRaises(ValueError):
            self.patch._write_icon("trim.docker", b"not-a-png", source="", name="")
        with self.assertRaises(ValueError):
            self.patch._write_icon("trim.docker",
                                   b"\x89PNG\r\n\x1a\n" + b"0" * (m.MAX_ICON_BYTES),
                                   source="", name="")
        with self.assertRaises(ValueError):
            self.patch._write_icon("no-such-app", PNG_BYTES, source="", name="")

    # ---- 未挂载检测与自动恢复挂载 -------------------------------------------
    def test_unmounted_detected_and_restore_missing_remounts(self):
        self.patch._write_icon("trim.photos", PNG_BYTES, source="hd", name="x")
        target = self.root / "trim.photos" / "icon.png"
        self.assertFalse(self.patch._state_of("trim.photos")["overridden"])
        self.assertTrue(self.patch._state_of("trim.photos")["mounted"])

        # 模拟重启后挂载丢失
        self.fake_bm.mounted.clear()
        st = self.patch._state_of("trim.photos")
        self.assertTrue(st["overridden"])
        self.assertFalse(st["mounted"])

        self.assertEqual(self.patch.restore_missing(), 1)
        self.assertTrue(self.fake_bm.is_mounted(target))
        self.assertFalse(self.patch._state_of("trim.photos")["overridden"])
        # 再次调用幂等跳过
        self.assertEqual(self.patch.restore_missing(), 0)

    def test_on_start_auto_remounts_when_enabled(self):
        _store.set_patch_state(m.PATCH_ID, enabled=True)
        self.patch._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
        self.fake_bm.mounted.clear()
        ctx = _patch.build_ctx(self.patch, with_backup=False)
        self.patch.on_start(ctx)
        self.assertTrue(self.fake_bm.is_mounted(self.root / "trim.docker" / "icon.png"))

    def test_check_reports_mount_status_and_supported(self):
        _store.set_patch_state(m.PATCH_ID, enabled=True)
        self.patch._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
        ctx = _patch.build_ctx(self.patch, with_backup=False)
        status = self.patch.check(ctx)
        self.assertEqual(status.details["mount_mode"], "bind_ro")
        self.assertEqual(status.details["support_level"], "supported")
        self.assertEqual(status.details["mounted_count"], 1)
        self.assertTrue(status.healthy)

        self.fake_bm.mounted.clear()
        status2 = self.patch.check(ctx)
        self.assertEqual(status2.details["overridden"], 1)
        self.assertFalse(status2.healthy)

    def test_api_apps_shape(self):
        code, data = self.patch._api_apps()
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], len(APPS))
        first = data["apps"][0]
        for key in ("id", "title", "assigned", "mounted", "overridden", "exists", "path"):
            self.assertIn(key, first)

    # ---- 缩略图 -------------------------------------------------------------
    def test_icon_bytes_reads_live_and_stored_custom(self):
        self.assertEqual(self.patch.icon_bytes("app", "trim.docker"), ORIGINAL_PNG)
        self.assertIsNone(self.patch.icon_bytes("hd", "docker-1"))
        self.assertIsNone(self.patch.icon_bytes("app", "../etc/passwd"))

        self.patch._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
        self.assertEqual(self.patch.icon_bytes("app", "trim.docker"), PNG_BYTES)

    def test_icon_bytes_rejects_stored_and_live_symlinks(self):
        self.patch._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
        stored = self.patch._stored_path("trim.docker")
        other = self.root / "other.png"
        stored.rename(other)
        stored.symlink_to(other)
        self.assertEqual(self.patch.icon_bytes("app", "trim.docker"), ORIGINAL_PNG)
        target = self.patch._target("trim.docker")
        target.unlink()
        target.symlink_to(other)
        self.assertIsNone(self.patch.icon_bytes("app", "trim.docker"))


class AppIconMetaTest(unittest.TestCase):
    def test_registered_in_icons_group(self):
        _patch.load_patches()
        p = _patch.get(m.PATCH_ID)
        self.assertIsNotNone(p, "系统应用图标补丁应已注册")
        self.assertEqual(p.meta.group, "docker")
        self.assertFalse(p.meta.hidden)

    def test_ui_declares_feature(self):
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _ui_loader as ui_loader
        ui = ui_loader.load_ui_bundle()
        self.assertIn("'fnos-app-icons': 'docker'", ui)
        self.assertIn("appicon-manage", ui)
        self.assertIn("/api/patch-custom/fnos-app-icons", ui)

    def test_revert_umounts_and_keeps_stored_copies(self):
        root = _TMP / "icons-revert"
        (root / "trim.docker").mkdir(parents=True, exist_ok=True)
        (root / "trim.docker" / "icon.png").write_bytes(ORIGINAL_PNG)
        orig = m.FNOS_APP_ICONS_DIR
        m.FNOS_APP_ICONS_DIR = root
        fake_bm = _FakeBindMount()
        with patch.object(m, "_bind_mount", fake_bm):
            try:
                p = m.FnosAppIcons()
                p._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
                self.assertTrue(fake_bm.is_mounted(root / "trim.docker" / "icon.png"))
                ctx = _patch.build_ctx(p, with_backup=True)
                self.assertTrue(p.revert(ctx).ok)
                self.assertFalse(fake_bm.is_mounted(root / "trim.docker" / "icon.png"))
                self.assertTrue(p._stored_path("trim.docker").exists(), "停用应保留自定义副本")
                p._restore_apps(["trim.docker"])
            finally:
                m.FNOS_APP_ICONS_DIR = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
