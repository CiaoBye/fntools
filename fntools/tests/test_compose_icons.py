"""Compose 项目图标补丁的单元测试（docker_web_mount + bind_mount_ro 架构）。"""

from __future__ import annotations

import atexit
import base64
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

_SERVER = Path(__file__).resolve().parent.parent / "app" / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-compose-icons-"))
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

from core import docker_web_mount  # noqa: E402
from core import patch as _patch  # noqa: E402
from core import store as _store  # noqa: E402
from patches import compose_icons as m  # noqa: E402
from patches._icons import web_map  # noqa: E402

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

FAKE_INDEX = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<script type="module" src="./assets/index-abc.js"></script></head>'
    '<body><div id="root"></div></body></html>'
)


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


class ComposeInjectTest(unittest.TestCase):
    def setUp(self):
        self.root = _TMP / f"case-{self._testMethodName}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.index = self.root / "www" / "apps" / "docker" / "index.html"
        self.index.parent.mkdir(parents=True, exist_ok=True)
        self.index.write_text(FAKE_INDEX, encoding="utf-8")
        self.static_dir = self.root / "dockermgr" / "images" / "fntools-docker"
        self.conf = self.root / "dockermgr.conf"
        self.conf.write_text(json.dumps({
            "projects": [
                {"name": "emby", "folder": "/vol1/1000/Docker/Emby", "source": 1},
                {"name": "Moviepilot", "folder": "/vol1/1000/Docker/Moviepilot"},
                {"name": "bad/name", "folder": "/x"},
            ]
        }), encoding="utf-8")
        self.fake_bm = _FakeBindMount()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        runtime = self.root / "var"
        for obj, attr, val in [
            (m._env, "DATA_ROOT", runtime),
            (m, "FNOS_DOCKER_INDEX", self.index),
            (m, "DOCKERMGR_CONF", self.conf),
            (docker_web_mount, "DOCKER_HTML", self.index),
            (docker_web_mount, "STATIC_DIR", self.static_dir),
            (docker_web_mount, "_bind_mount", self.fake_bm),
            (_store.STATE, "path", runtime / "state.json"),
            (_store.CONFIG, "path", runtime / "config.json"),
        ]:
            self.stack.enter_context(patch.object(obj, attr, val))
        self.patch = m.ComposeIcons()
        _store.set_patch_state(m.PATCH_ID, assignments={}, enabled=False)
        _store.set_patch_state("docker-icon-manager", enabled=False)

    # ---- 项目清单 -----------------------------------------------------------
    def test_projects_from_config(self):
        names = [p["name"] for p in self.patch._projects()]
        self.assertIn("emby", names)
        self.assertIn("moviepilot", names, "项目名应统一为小写")
        self.assertNotIn("bad/name", names, "含路径成分的项目名必须被过滤")

    def test_map_reads_compose_config_from_registered_patch(self):
        with patch.object(_patch, "get", return_value=self.patch) as get_patch:
            projects = web_map.list_compose_projects()
        get_patch.assert_called_once_with(m.PATCH_ID)
        self.assertIn("emby", {project["name"] for project in projects})

    def test_safe_project(self):
        self.assertEqual(m.safe_project("Emby"), "emby")
        self.assertEqual(m.safe_project("my-stack_2"), "my-stack_2")
        for bad in ("../evil", "a/b", "..", "", "x" * 80):
            self.assertEqual(m.safe_project(bad), "", bad)

    def test_missing_config_is_empty_not_crash(self):
        with patch.object(m, "DOCKERMGR_CONF", self.root / "not-there.json"):
            self.assertEqual(self.patch._projects(), [])

    # ---- 只读挂载与卸载（零写入 /usr/trim/www） -------------------------------
    def test_apply_mounts_ro_without_modifying_original_html(self):
        ctx = _patch.build_ctx(self.patch, with_backup=False)
        result = self.patch.apply(ctx)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.index.read_text(encoding="utf-8"), FAKE_INDEX,
                         "只读挂载模式绝对不能写底层 /usr/trim/www 文件")
        self.assertTrue(self.fake_bm.is_mounted(self.index))
        mounted_copy = self.fake_bm.mounted[str(self.index)]
        self.assertIn("/docker/images/fntools-docker/patch.js",
                      mounted_copy.read_text(encoding="utf-8"))
        self.assertTrue((self.static_dir / "patch.js").is_file())
        self.assertTrue((self.static_dir / "map.json").is_file())
        self.assertEqual(self.patch.verify(ctx), (True, ""))

        self.assertTrue(self.patch.revert(ctx).ok)
        self.assertFalse(self.fake_bm.is_mounted(self.index))
        self.assertEqual(self.index.read_text(encoding="utf-8"), FAKE_INDEX)

    def test_apply_is_idempotent_without_remount_when_unchanged(self):
        ctx = _patch.build_ctx(self.patch, with_backup=False)
        self.assertTrue(self.patch.apply(ctx).ok)
        mount_calls_1 = len(self.fake_bm.events)
        self.assertTrue(self.patch.apply(ctx).ok)
        self.assertEqual(len(self.fake_bm.events), mount_calls_1,
                         "patch.js 未变化时不应反复 remount")

    def test_check_reports_unmounted_and_supported(self):
        ctx = _patch.build_ctx(self.patch, with_backup=False)
        self.patch.apply(ctx)
        st = self.patch.check(ctx)
        self.assertTrue(st.details["mounted"])
        self.assertEqual(st.details["support_level"], "supported")
        self.assertEqual(st.details["mount_mode"], "bind_ro")

        # 模拟重启后挂载消失
        self.fake_bm.mounted.clear()
        status = self.patch.check(ctx)
        self.assertFalse(status.details["mounted"])
        self.assertFalse(status.healthy)
        self.assertIn("挂载", status.message)

        # on_start 自动恢复挂载
        self.patch.on_start(ctx)
        self.assertTrue(self.fake_bm.is_mounted(self.index))

    # ---- 图标写入不触发重挂 HTML --------------------------------------------
    def test_write_then_restore_icon_updates_map_without_remount(self):
        ctx = _patch.build_ctx(self.patch, with_backup=False)
        self.assertTrue(self.patch.apply(ctx).ok)
        events_after_apply = len(self.fake_bm.events)

        self.patch._write_icon("emby", PNG_BYTES, source="hd", name="emby-1")
        self.assertTrue(self.patch._icon_path("emby").exists())
        self.assertTrue((self.static_dir / "compose" / "emby.png").is_file())
        self.assertEqual(len(self.fake_bm.events), events_after_apply,
                         "换图标仅更新 map.json 与 PNG，不应重挂 HTML")
        map_data = json.loads((self.static_dir / "map.json").read_text(encoding="utf-8"))
        self.assertIn("emby", map_data["compose"])

        code, res = self.patch._api_restore({"project": "emby"})
        self.assertEqual(code, 200)
        self.assertEqual(res["restored"], 1)
        self.assertFalse((self.static_dir / "compose" / "emby.png").exists())
        map_after = json.loads((self.static_dir / "map.json").read_text(encoding="utf-8"))
        self.assertNotIn("emby", map_after["compose"])

    def test_map_only_lists_existing_icons(self):
        self.patch._write_icon("emby", PNG_BYTES, source="hd", name="x")
        self.patch._icon_path("emby").unlink()
        self.assertEqual(self.patch._api_map()[1]["count"], 0)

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

    def test_icon_bytes_rejects_symlinks_and_invalid_png(self):
        self.patch._write_icon("emby", PNG_BYTES, source="hd", name="x")
        target = self.patch._icon_path("emby")
        other = self.root / "other.png"
        target.rename(other)
        target.symlink_to(other)
        self.assertIsNone(self.patch.icon_bytes("compose", "emby"))
        target.unlink()
        target.write_bytes(b"invalid image")
        self.assertIsNone(self.patch.icon_bytes("compose", "emby"))

    def test_script_is_served_for_js_route(self):
        code, body = self.patch.handle_request("GET", "/script.js", {})
        self.assertEqual(code, 200)
        self.assertIn("PREFIX = '/docker/images/fntools-docker'", body)
        self.assertIn("MAP_URL = PREFIX + '/map.json'", body)
        self.assertIn("MutationObserver", body)


class ComposeMetaTest(unittest.TestCase):
    def test_registered_in_icons_group(self):
        _patch.load_patches()
        p = _patch.get(m.PATCH_ID)
        self.assertIsNotNone(p, "Compose 图标补丁应已注册")
        self.assertEqual(p.meta.group, "docker")
        self.assertFalse(p.meta.default_enabled)

    def test_ui_declares_feature(self):
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _ui_loader as ui_loader
        ui = ui_loader.load_ui_bundle()
        self.assertIn("'compose-icons': 'docker'", ui)
        self.assertIn("compose-manage", ui)
        self.assertIn("/api/patch-custom/compose-icons", ui)


if __name__ == "__main__":
    unittest.main(verbosity=2)
