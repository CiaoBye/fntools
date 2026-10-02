"""Compose 项目图标补丁的单元测试。

覆盖：项目清单读取、注入与精确还原（往返必须与原文逐字节一致）、
图标写入与还原、map 下发、以及「注入缺失」的健康提示。
"""

from __future__ import annotations

import atexit
import base64
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_SERVER = Path(__file__).resolve().parent.parent / "app" / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-compose-icons-"))
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

from core import patch as _patch  # noqa: E402
from core import store as _store  # noqa: E402
from patches import compose_icons as m  # noqa: E402

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

#: 一个最小但结构真实的飞牛 Docker 页面
FAKE_INDEX = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<script type="module" src="./assets/index-abc.js"></script></head>'
    '<body><div id="root"></div></body></html>'
)


class ComposeInjectTest(unittest.TestCase):
    def setUp(self):
        self.root = _TMP / f"case-{self._testMethodName}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.index = self.root / "index.html"
        self.index.write_text(FAKE_INDEX, encoding="utf-8")
        self.conf = self.root / "dockermgr.conf"
        self.conf.write_text(json.dumps({
            "projects": [
                {"name": "emby", "folder": "/vol1/1000/Docker/Emby", "source": 1},
                {"name": "Moviepilot", "folder": "/vol1/1000/Docker/Moviepilot"},
                {"name": "bad/name", "folder": "/x"},
            ]
        }), encoding="utf-8")
        self._orig_index = m.FNOS_DOCKER_INDEX
        self._orig_conf = m.DOCKERMGR_CONF
        self._orig_data = m._env.DATA_ROOT
        m.FNOS_DOCKER_INDEX = self.index
        m.DOCKERMGR_CONF = self.conf
        m._env.DATA_ROOT = _TMP / "var"
        self.patch = m.ComposeIcons()
        # 状态是全局的（同一份 state.json），用例之间必须隔离
        _store.set_patch_state(m.PATCH_ID, assignments={}, enabled=False)

    def tearDown(self):
        m.FNOS_DOCKER_INDEX = self._orig_index
        m.DOCKERMGR_CONF = self._orig_conf
        m._env.DATA_ROOT = self._orig_data

    # ---- 项目清单 -----------------------------------------------------------
    def test_projects_from_config(self):
        names = [p["name"] for p in self.patch._projects()]
        self.assertIn("emby", names)
        self.assertIn("moviepilot", names, "项目名应统一为小写")
        self.assertNotIn("bad/name", names, "含路径成分的项目名必须被过滤")

    def test_safe_project(self):
        self.assertEqual(m.safe_project("Emby"), "emby")
        self.assertEqual(m.safe_project("my-stack_2"), "my-stack_2")
        for bad in ("../evil", "a/b", "..", "", "x" * 80):
            self.assertEqual(m.safe_project(bad), "", bad)

    def test_missing_config_is_empty_not_crash(self):
        m.DOCKERMGR_CONF = self.root / "not-there.json"
        try:
            self.assertEqual(self.patch._projects(), [])
        finally:
            m.DOCKERMGR_CONF = self.conf

    # ---- 注入与还原 ---------------------------------------------------------
    def test_inject_and_revert_is_byte_identical(self):
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        result = self.patch.apply(ctx)
        self.assertTrue(result.ok, result.message)
        injected = self.index.read_text(encoding="utf-8")
        self.assertIn(m.MARKER_START, injected)
        self.assertIn("compose-icons/script.js", injected)
        self.assertIn("</head>", injected, "注入不应破坏 </head>")

        self.assertEqual(self.patch.verify(ctx), (True, ""))
        self.assertTrue(self.patch.revert(ctx).ok)
        after = self.index.read_text(encoding="utf-8")
        self.assertEqual(after, FAKE_INDEX, "还原后必须与原文逐字节一致")
        self.assertNotIn(m.MARKER_START, after)

    def test_apply_is_idempotent(self):
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        self.patch.apply(ctx)
        once = self.index.read_text(encoding="utf-8")
        second = self.patch.apply(ctx)
        self.assertTrue(second.ok)
        self.assertEqual(self.index.read_text(encoding="utf-8"), once,
                         "重复 apply 不应叠加注入")

    def test_strip_keeps_other_changes(self):
        text = f"<html><head>{m.MARKER_START}<script>x</script>{m.MARKER_END}<title>t</title></head></html>"
        stripped = m.strip_marker(text)
        self.assertEqual(stripped, "<html><head><title>t</title></head></html>")

    def test_check_reports_missing_injection(self):
        from core import store as _store
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        self.patch.apply(ctx)
        _store.set_patch_state(m.PATCH_ID, enabled=True)
        self.assertTrue(self.patch.check(ctx).details["injected"])
        # 模拟飞牛升级覆盖了页面
        self.index.write_text(FAKE_INDEX, encoding="utf-8")
        status = self.patch.check(ctx)
        self.assertFalse(status.details["injected"])
        self.assertFalse(status.healthy)
        self.assertIn("还原", status.message, "应如实说明被飞牛还原")

    def test_reinject_is_manual_only(self):
        """_reinject 只作为显式工具保留：不再有守护线程自动反复重写。

        实测飞牛会在约 10 秒内还原 www，自动重写会变成「写→还原」拉锯，
        并让飞牛反复重建 www（前端会「连接已断开」）。
        """
        import inspect
        src = inspect.getsource(m.ComposeIcons)
        self.assertNotIn("_watch_loop", src, "不应再有自动重写守护")
        self.assertNotIn("_ensure_watch", src)
        # on_start 必须是空实现
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        self.assertIsNone(self.patch.on_start(ctx))

    def test_reinject_still_works_when_called(self):
        """显式调用时仍能把注入写回（未来配合归档方案使用）。"""
        from core import store as _store
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        self.patch.apply(ctx)
        _store.set_patch_state(m.PATCH_ID, enabled=True)
        self.index.write_text(FAKE_INDEX, encoding="utf-8")   # 系统重建
        self.assertFalse(self.patch._injected())
        self.assertTrue(self.patch._reinject())
        self.assertTrue(self.patch._injected())
        self.assertTrue(self.patch.check(ctx).details["injected"])
        # 图标设置不受影响（存在 FnTools 数据目录，不在 www 里）
        self.patch._write_icon("emby", PNG_BYTES, source="hd", name="emby-1")
        self.assertEqual(self.patch._api_map()[1]["count"], 1)

    # ---- 图标 ---------------------------------------------------------------
    def test_write_then_restore_icon(self):
        self.patch._write_icon("emby", PNG_BYTES, source="hd", name="emby-1")
        target = self.patch._icon_path("emby")
        self.assertTrue(target.exists())
        code, data = self.patch._api_map()
        self.assertEqual(code, 200)
        self.assertIn("emby", data["projects"])
        self.assertIn("source=compose", data["projects"]["emby"])

        code, res = self.patch._api_restore({"project": "emby"})
        self.assertEqual(res["restored"], 1)
        self.assertFalse(target.exists())
        self.assertEqual(self.patch._api_map()[1]["count"], 0)

    def test_map_only_lists_existing_icons(self):
        self.patch._write_icon("emby", PNG_BYTES, source="hd", name="x")
        self.patch._icon_path("emby").unlink()   # 记录还在但文件没了
        self.assertEqual(self.patch._api_map()[1]["count"], 0,
                         "文件不存在时不应下发映射")

    def test_reject_unknown_project_and_bad_icon(self):
        with self.assertRaises(ValueError):
            self.patch._api_assign({"project": "nope", "image_base64": "aGk="})
        with self.assertRaises(ValueError):
            self.patch._write_icon("../evil", PNG_BYTES, source="", name="")
        with self.assertRaises(ValueError):
            self.patch._write_icon("emby", b"not-a-png", source="", name="")

    def test_icon_bytes_for_thumbnail_endpoint(self):
        self.patch._write_icon("emby", PNG_BYTES, source="hd", name="x")
        self.assertEqual(self.patch.icon_bytes("compose", "emby"), PNG_BYTES)
        self.assertIsNone(self.patch.icon_bytes("hd", "emby"))
        self.assertIsNone(self.patch.icon_bytes("compose", "../etc/passwd"))

    def test_script_is_served_for_js_route(self):
        code, body = self.patch.handle_request("GET", "/script.js", {})
        self.assertEqual(code, 200)
        self.assertIn("/api/patch-custom/compose-icons", body)
        self.assertIn("'/map'", body)
        self.assertIn("MutationObserver", body)
        self.assertIn('img[src*="project-"]', body, "应只认默认项目图的 img")


class ComposeMetaTest(unittest.TestCase):
    def test_registered_in_icons_group(self):
        _patch.load_patches()
        p = _patch.get(m.PATCH_ID)
        self.assertIsNotNone(p, "Compose 图标补丁应已注册")
        self.assertEqual(p.meta.group, "docker")
        self.assertFalse(p.meta.default_enabled, "注入页面属于侵入操作，默认不开启")

    def test_ui_declares_feature(self):
        ui = (_SERVER.parent / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("'compose-icons': 'docker'", ui)
        self.assertIn("compose-manage", ui)
        self.assertIn("/api/patch-custom/compose-icons", ui)

    def test_images_view_only(self):
        """图标按镜像设置，面板不再提供容器视图（容器与镜像共用同一文件）。"""
        ui = (_SERVER.parent / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("/images`", ui)
        self.assertNotIn("docker-tab-containers", ui)


if __name__ == "__main__":
    unittest.main(verbosity=2)
