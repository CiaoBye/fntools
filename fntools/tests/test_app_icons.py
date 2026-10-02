"""系统应用图标补丁的单元测试。

覆盖：应用目录扫描、id 安全校验、写入与还原、「被系统覆盖」检测、
缩略图接口，以及面板分组声明（新分组必须同步，否则部署门禁失败）。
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

_SERVER = Path(__file__).resolve().parent.parent / "app" / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-app-icons-"))
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

from core import patch as _patch  # noqa: E402
from core import store as _store  # noqa: E402
from patches import fnos_app_icons as m  # noqa: E402

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
ORIGINAL_PNG = b"\x89PNG\r\n\x1a\n" + b"official-fnos-icon"
APPS = ("trim.docker", "trim.media", "trim.photos", "trim_underscore")


class AppIconTest(unittest.TestCase):
    def setUp(self):
        self.root = _TMP / f"icons-{self._testMethodName}"
        for appid in APPS:
            d = self.root / appid
            d.mkdir(parents=True, exist_ok=True)
            (d / "icon.png").write_bytes(ORIGINAL_PNG)
            (d / "._icon.png").write_bytes(b"mac-metadata")   # 不应被当成应用目录
        # 目录级 icon.png（位于根下，不是应用目录）
        (self.root / "icon.png").write_bytes(b"dir-level-icon")
        self._orig_dir = m.FNOS_APP_ICONS_DIR
        self._orig_data = m._env.DATA_ROOT
        m.FNOS_APP_ICONS_DIR = self.root
        m._env.DATA_ROOT = _TMP / "var"
        self.patch = m.FnosAppIcons()
        # 状态是全局的（同一份 state.json），用例之间必须隔离
        _store.set_patch_state(m.PATCH_ID, assignments={}, enabled=False)

    def tearDown(self):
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
        # 真实设备上的内置应用都应有中文名；未收录的 id 由调用方原样显示
        for appid in ("trim.docker", "trim.media", "trim.photos", "trim.file-manager"):
            self.assertIn(appid, m.APP_TITLES, appid)
        self.assertEqual(m.APP_TITLES.get("some.future-app", "some.future-app"),
                         "some.future-app")

    # ---- 写入与还原 ---------------------------------------------------------
    def test_write_then_restore(self):
        entry = self.patch._write_icon("trim.docker", PNG_BYTES,
                                       source="hd", name="docker-1")
        target = self.root / "trim.docker" / "icon.png"
        self.assertEqual(target.read_bytes(), PNG_BYTES)
        self.assertEqual(entry["sha256"], m._sha256(PNG_BYTES))

        res = self.patch._restore_apps(["trim.docker"])
        self.assertEqual(res["restored"], 1)
        self.assertEqual(target.read_bytes(), ORIGINAL_PNG, "应还原为官方原图标")

    def test_restore_keeps_external_change(self):
        self.patch._write_icon("trim.media", PNG_BYTES, source="hd", name="x")
        target = self.root / "trim.media" / "icon.png"
        target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"changed-outside")
        res = self.patch._restore_apps(["trim.media"])
        self.assertIn(res["results"][0]["status"], ("skipped", "failed"))
        self.assertNotEqual(target.read_bytes(), ORIGINAL_PNG, "不应覆盖外部改动")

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

    # ---- 状态与覆盖检测 -----------------------------------------------------
    def test_overridden_detection(self):
        self.patch._write_icon("trim.photos", PNG_BYTES, source="hd", name="x")
        self.assertFalse(self.patch._state_of("trim.photos")["overridden"])
        # 模拟系统升级重建了 live 资源
        (self.root / "trim.photos" / "icon.png").write_bytes(ORIGINAL_PNG)
        self.assertTrue(self.patch._state_of("trim.photos")["overridden"],
                        "被系统覆盖后应能被检测出来")

    # ---- 自愈：/usr/trim/www 会被飞牛从 www.zip 整体重建 --------------------
    def test_auto_restore_after_system_rebuild(self):
        self.patch._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
        target = self.root / "trim.docker" / "icon.png"
        target.write_bytes(ORIGINAL_PNG)          # 系统重建：官方图标盖回来
        self.assertEqual(self.patch.restore_missing(), 1)
        self.assertEqual(target.read_bytes(), PNG_BYTES, "应从副本自动写回")
        self.assertFalse(self.patch._state_of("trim.docker")["overridden"])

    def test_auto_restore_handles_deleted_file(self):
        """重建后文件暂时不存在，同样要能补回，而不是当成「没有记录」。"""
        self.patch._write_icon("trim.media", PNG_BYTES, source="hd", name="x")
        (self.root / "trim.media" / "icon.png").unlink()
        self.assertTrue(self.patch._state_of("trim.media")["overridden"])
        self.assertEqual(self.patch.restore_missing(), 1)
        self.assertEqual((self.root / "trim.media" / "icon.png").read_bytes(), PNG_BYTES)

    def test_restore_clears_backup_copy(self):
        self.patch._write_icon("trim.photos", PNG_BYTES, source="hd", name="x")
        self.assertTrue(self.patch._stored_path("trim.photos").exists())
        self.patch._restore_apps(["trim.photos"])
        self.assertFalse(self.patch._stored_path("trim.photos").exists(),
                         "还原后副本也应清掉")

    def test_restore_missing_is_noop_when_intact(self):
        self.patch._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
        self.assertEqual(self.patch.restore_missing(), 0, "图标没丢就不该重复写")

    def test_no_automatic_watch(self):
        """飞牛约 10 秒还原 www，自动重写会变成拉锯并让前端反复重连，因此不做守护。"""
        import inspect
        src = inspect.getsource(m.FnosAppIcons)
        self.assertNotIn("_watch_loop", src, "不应再有自动重写守护")
        self.assertNotIn("_ensure_watch", src)
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        self.assertIsNone(self.patch.on_start(ctx))

    def test_check_reports_overridden(self):
        self.patch._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
        (self.root / "trim.docker" / "icon.png").write_bytes(ORIGINAL_PNG)
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        status = self.patch.check(ctx)
        self.assertEqual(status.details["overridden"], 1)
        self.assertIn("覆盖", status.message)

    def test_api_apps_shape(self):
        code, data = self.patch._api_apps()
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], len(APPS))
        first = data["apps"][0]
        for key in ("id", "title", "assigned", "overridden", "exists", "path"):
            self.assertIn(key, first)

    # ---- 缩略图 -------------------------------------------------------------
    def test_icon_bytes_reads_live_icon(self):
        data = self.patch.icon_bytes("app", "trim.docker")
        self.assertEqual(data, ORIGINAL_PNG)
        # 非 app 源交给别的补丁处理
        self.assertIsNone(self.patch.icon_bytes("hd", "docker-1"))
        self.assertIsNone(self.patch.icon_bytes("app", "../etc/passwd"))

    def test_icon_bytes_after_replace(self):
        self.patch._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
        self.assertEqual(self.patch.icon_bytes("app", "trim.docker"), PNG_BYTES)


class AppIconMetaTest(unittest.TestCase):
    def test_registered_in_icons_group(self):
        _patch.load_patches()
        p = _patch.get(m.PATCH_ID)
        self.assertIsNotNone(p, "系统应用图标补丁应已注册")
        self.assertEqual(p.meta.group, "docker")
        self.assertFalse(p.meta.hidden)

    def test_ui_declares_feature(self):
        ui = (_SERVER.parent / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("'fnos-app-icons': 'docker'", ui)
        self.assertIn("appicon-manage", ui)
        self.assertIn("/api/patch-custom/fnos-app-icons", ui)

    def test_revert_keeps_icons(self):
        root = _TMP / "icons-revert"
        (root / "trim.docker").mkdir(parents=True, exist_ok=True)
        (root / "trim.docker" / "icon.png").write_bytes(ORIGINAL_PNG)
        orig = m.FNOS_APP_ICONS_DIR
        m.FNOS_APP_ICONS_DIR = root
        try:
            p = m.FnosAppIcons()
            p._write_icon("trim.docker", PNG_BYTES, source="hd", name="x")
            ctx = _patch.build_ctx(p, with_backup=True)
            self.assertTrue(p.revert(ctx).ok)
            self.assertEqual((root / "trim.docker" / "icon.png").read_bytes(), PNG_BYTES,
                             "关闭功能不应删除已换的图标")
            p._restore_apps(["trim.docker"])
        finally:
            m.FNOS_APP_ICONS_DIR = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
