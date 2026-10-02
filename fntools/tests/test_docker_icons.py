"""Docker 容器图标补丁的单元测试。

覆盖：
  * 镜像 slug -> 图标文件名的映射规则（fnOS 原生界面按 slug 请求图标）；
  * 图标库索引、搜索、自动匹配与名称安全；
  * 图标写入与还原（在临时目录上模拟 fnOS 图标目录，不触碰真实系统路径）；
  * 补丁元数据与面板分组（新增分组必须同步声明，否则部署门禁失败）。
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

_TMP = Path(tempfile.mkdtemp(prefix="fntools-docker-icons-"))
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

from clients.docker_api import image_slug, safe_icon_stem  # noqa: E402
from clients.icon_library import IconLibrary, is_png, safe_icon_name  # noqa: E402
from core import patch as _patch  # noqa: E402
from patches import docker_icon_manager as m  # noqa: E402

#: 1x1 透明 PNG
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class SlugRuleTest(unittest.TestCase):
    """图标文件名 = 镜像名去掉 tag/digest、把 / 换成 _。"""

    def test_slug_from_image(self):
        cases = {
            "plexinc/pms-docker:latest": "plexinc_pms-docker",
            "postgres:16-alpine": "postgres",
            "ghcr.io/sagernet/sing-box:v1.9": "ghcr.io_sagernet_sing-box",
            "lscr.io/linuxserver/transmission:latest": "lscr.io_linuxserver_transmission",
            "nginx": "nginx",
        }
        for image, expect in cases.items():
            self.assertEqual(image_slug(image), expect, image)

    def test_slug_rejects_unusable_input(self):
        for bad in ("", "sha256:abc123", None, "   "):
            self.assertEqual(image_slug(bad), "")  # type: ignore[arg-type]

    def test_icon_stem_is_path_safe(self):
        self.assertEqual(safe_icon_stem("web.png"), "web")
        self.assertEqual(safe_icon_stem("ns/web"), "web")
        for bad in ("..", ".", "", "a/b/..", "../etc/passwd", "/"):
            self.assertNotIn("..", safe_icon_stem(bad))

    def test_safe_icon_name_rejects_traversal(self):
        self.assertEqual(safe_icon_name("emby"), "emby")
        for bad in ("../etc/passwd", "a/b", "..", "", "a\\b", ".hidden"):
            self.assertEqual(safe_icon_name(bad), "", bad)


class IconLibraryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = IconLibrary(_TMP / "icon-cache", m.LIBRARY_INDEX)

    def test_index_is_loaded(self):
        self.assertGreater(len(self.lib.names("dash")), 1000)
        self.assertGreater(len(self.lib.names("hd")), 500)
        self.assertTrue(self.lib.sources().get("dash", {}).get("repo"))

    def test_search_by_english_name(self):
        res = self.lib.search("emby", limit=10)
        self.assertGreater(res["total"], 0)
        self.assertTrue(any(i["name"] == "emby" for i in res["items"]))

    def test_search_by_chinese_alias(self):
        res = self.lib.search("下载", limit=10)
        self.assertGreater(res["total"], 0)
        labels = [i["label"] for i in res["items"]]
        self.assertTrue(any("下载" in lb for lb in labels), labels)

    def test_search_pagination(self):
        first = self.lib.search("", page=1, limit=5)
        second = self.lib.search("", page=2, limit=5)
        self.assertEqual(first["limit"], 5)
        self.assertEqual(len(first["items"]), 5)
        self.assertNotEqual(first["items"][0]["name"], second["items"][0]["name"])

    def test_auto_match_prefers_exact_then_prefix(self):
        self.assertEqual(self.lib.auto_match(["Emby"]), ("dash", "emby"))
        matched = self.lib.auto_match(["Moviepilot", "moviepilot-v3"])
        self.assertIsNotNone(matched)
        self.assertEqual(matched[0], "dash")

    def test_auto_match_ignores_too_short_hints(self):
        self.assertIsNone(self.lib.auto_match(["a", ""]))

    def test_url_candidates_are_https(self):
        urls = self.lib.url_candidates("dash", "emby")
        self.assertTrue(urls[0].startswith("https://raw.githubusercontent.com/"))
        self.assertTrue(all(u.endswith("emby.png") for u in urls))

    def test_cache_path_isolated_per_source(self):
        p1 = self.lib.cache_path("dash", "emby")
        p2 = self.lib.cache_path("hd", "emby")
        self.assertNotEqual(p1, p2)
        self.assertTrue(str(p1).startswith(str(_TMP)))

    def test_cache_path_rejects_traversal(self):
        from clients.icon_library import IconLibraryError
        with self.assertRaises(IconLibraryError):
            self.lib.cache_path("dash", "../../etc/passwd")

    def test_png_detection(self):
        self.assertTrue(is_png(PNG_BYTES))
        self.assertFalse(is_png(b"GIF89a"))


class IconWriteTest(unittest.TestCase):
    """在临时目录上验证写入与还原，不触碰真实 /usr/trim 路径。"""

    def setUp(self):
        self.icons_dir = _TMP / "fnos-icons" / f"case-{self._testMethodName}"
        self._orig_icons_dir = m.FNOS_ICONS_DIR
        self._orig_data_root = m._env.DATA_ROOT
        m.FNOS_ICONS_DIR = self.icons_dir
        m._env.DATA_ROOT = _TMP / "var"
        self.patch = m.DockerIconManager()

    def tearDown(self):
        m.FNOS_ICONS_DIR = self._orig_icons_dir
        m._env.DATA_ROOT = self._orig_data_root

    def test_apply_creates_icon_dir(self):
        ctx = _patch.build_ctx(self.patch, with_backup=True)
        result = self.patch.apply(ctx)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(self.icons_dir.is_dir())

    def test_write_then_restore_removes_new_file(self):
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        entry = self.patch._write_icon("demo_slug", PNG_BYTES, container="demo",
                                       source="dash", name="demo")
        target = self.icons_dir / "demo_slug.png"
        self.assertTrue(target.exists())
        self.assertEqual(entry["sha256"], m._sha256(PNG_BYTES))

        res = self.patch._restore_slugs(["demo_slug"])
        self.assertEqual(res["restored"], 1)
        self.assertFalse(target.exists(), "新增的图标文件应被删除")

    def test_write_replaces_existing_and_restore_brings_it_back(self):
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        target = self.icons_dir / "demo_slug.png"
        original = b"\x89PNG\r\n\x1a\n" + b"original-content"
        target.write_bytes(original)

        self.patch._write_icon("demo_slug", PNG_BYTES, container="demo",
                               source="dash", name="demo")
        self.assertEqual(target.read_bytes(), PNG_BYTES)

        res = self.patch._restore_slugs(["demo_slug"])
        self.assertEqual(res["restored"], 1)
        self.assertEqual(target.read_bytes(), original, "应还原为原始文件内容")

    def test_restore_skips_externally_modified_file(self):
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        self.patch._write_icon("demo_slug", PNG_BYTES, container="demo",
                               source="dash", name="demo")
        target = self.icons_dir / "demo_slug.png"
        # 模拟「用户在别处又改过这个文件」：备份回滚不应覆盖它
        target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"changed-by-someone-else")
        res = self.patch._restore_slugs(["demo_slug"])
        statuses = [r["status"] for r in res["results"]]
        self.assertIn(statuses[0], ("skipped", "failed"))
        self.assertTrue(target.exists())

    def test_reject_non_png_and_oversize(self):
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(ValueError):
            self.patch._write_icon("bad", b"not-a-png", container="x", source="", name="")
        with self.assertRaises(ValueError):
            self.patch._write_icon("bad", b"\x89PNG\r\n\x1a\n" + b"0" * (m.MAX_ICON_BYTES),
                                   container="x", source="", name="")

    def test_reject_unsafe_slug(self):
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        for bad in ("../evil", "a/b", "..", "", "x\\y"):
            with self.assertRaises(ValueError, msg=bad):
                self.patch._write_icon(bad, PNG_BYTES, container="x", source="", name="")
        self.assertFalse((self.icons_dir.parent / "evil.png").exists())

    def test_external_icon_is_marked_not_default(self):
        """文件在但无记录（手动放入 / 旧版本留下）时标记为「外部」，而不是「默认」。"""
        from clients.docker_api import ContainerInfo
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        (self.icons_dir / "demo_slug.png").write_bytes(PNG_BYTES)
        fake = ContainerInfo(id="a" * 64, name="demo", image="demo_slug")
        self.patch._containers = lambda **kw: [fake]  # type: ignore[assignment]
        code, data = self.patch._api_containers()
        self.assertEqual(code, 200)
        icon = data["containers"][0]["icon"]
        self.assertTrue(icon["external"])
        self.assertFalse(icon["assigned"])
        self.assertTrue(icon["exists"])

    def test_icon_bytes_returns_none_when_download_fails(self):
        """下载失败（无外网 / 图标不存在）时返回 None，而不是抛错打断面板。"""
        from unittest import mock

        from clients.icon_library import IconLibraryError
        with mock.patch.object(IconLibrary, "ensure_cached",
                               side_effect=IconLibraryError("boom")):
            self.assertIsNone(self.patch.icon_bytes("dash", "whatever"))


class PatchMetaTest(unittest.TestCase):
    def test_registered_with_docker_group(self):
        _patch.load_patches()
        p = _patch.get(m.PATCH_ID)
        self.assertIsNotNone(p, "补丁应已注册")
        self.assertEqual(p.meta.group, "docker")
        self.assertFalse(p.meta.hidden)
        self.assertEqual(p.meta.to_dict()["group"], "docker")

    def test_ui_declares_docker_group(self):
        ui = (_SERVER.parent / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("{ id: 'docker', icon: 'docker', label: '图标' }", ui)
        self.assertIn("icon_cache_dir", ui)
        self.assertIn("docker-cache-all", ui)
        self.assertIn("'docker-icon-manager': 'docker'", ui)
        self.assertIn("/api/patch-custom/docker-icon-manager", ui)
        self.assertIn("docker-manage", ui)

    def test_revert_keeps_user_icons(self):
        """关闭功能不应删除用户已换的图标（图标是用户数据）。"""
        icons_dir = _TMP / "fnos-icons" / "revert-keeps"
        orig = m.FNOS_ICONS_DIR
        m.FNOS_ICONS_DIR = icons_dir
        try:
            icons_dir.mkdir(parents=True, exist_ok=True)
            p = m.DockerIconManager()
            p._write_icon("keep_me", PNG_BYTES, container="keep", source="dash", name="x")
            ctx = _patch.build_ctx(p, with_backup=True)
            result = p.revert(ctx)
            self.assertTrue(result.ok)
            self.assertTrue((icons_dir / "keep_me.png").exists(), "关闭功能不应删图标")
            p._restore_slugs(["keep_me"])
        finally:
            m.FNOS_ICONS_DIR = orig


class CacheLocalizationTest(unittest.TestCase):
    """图标库本地化：默认 HD 源、缓存目录可配、批量下载可断点续传。"""

    def setUp(self):
        self._orig_dir = m._cache_snapshot()
        m._CACHE_JOB.update({"running": False, "done": 0, "failed": 0, "total": 0,
                             "message": "", "cached": 0, "started": 0.0, "finished": 0.0})
        self._orig_icons = m.FNOS_ICONS_DIR
        m.FNOS_ICONS_DIR = _TMP / "fnos-icons" / "cache-case"
        self.patch = m.DockerIconManager()

    def tearDown(self):
        m._CACHE_JOB.update(self._orig_dir)
        m.FNOS_ICONS_DIR = self._orig_icons

    def test_default_source_is_hd(self):
        self.assertEqual(m.DEFAULT_SOURCE, "hd")

    def test_local_dir_takes_priority_over_download(self):
        """自己下载的图标按原名放进去就直接命中，完全不联网。"""
        local = _TMP / "my-icons"
        local.mkdir(parents=True, exist_ok=True)
        (local / "emby-1.png").write_bytes(PNG_BYTES)
        lib = IconLibrary(_TMP / "cache-local-case", m.LIBRARY_INDEX, local_dir=local)

        path = lib.ensure_cached("hd", "emby-1")
        self.assertEqual(path, local / "emby-1.png")
        self.assertEqual(path.read_bytes(), PNG_BYTES)
        self.assertIsNone(lib.local_path("not-downloaded-yet"))
        self.assertIsNone(lib.local_path("../../etc/passwd"))

        res = lib.search("emby-1", limit=5)
        hits = [i for i in res["items"] if i["name"] == "emby-1"]
        self.assertTrue(hits and hits[0]["cached"], "本地已有的图标应显示为已缓存")

    def test_hd_index_matches_source_repository(self):
        """内置 hd 清单取自源站真实文件列表，不应再混入不存在的名字。"""
        names = self.lib_hd_names()
        self.assertGreater(len(names), 900)
        self.assertIn("emby-1", names)
        self.assertIn("docker-1", names)

    def lib_hd_names(self):
        from clients.icon_library import IconLibrary as _IL
        return _IL(_TMP / "idx-check", m.LIBRARY_INDEX).names("hd")

    def test_cache_dir_defaults_to_data_dir(self):
        from unittest import mock

        from core import store as _store

        def with_config(value):
            """只覆盖 icon_cache_dir，其他配置键仍走真实读取。"""
            return mock.patch.object(
                _store.CONFIG, "get",
                side_effect=lambda k, d=None: value if k == "icon_cache_dir" else d)

        with with_config(""):
            self.assertEqual(self.patch._cache_dir().name, "icon-cache")
        with with_config(str(_TMP / "my-icons")):
            self.assertEqual(self.patch._cache_dir(), _TMP / "my-icons")
        # 相对路径不接受，避免跟着进程工作目录漂移
        with with_config("relative/icons"):
            self.assertEqual(self.patch._cache_dir().name, "icon-cache")

    def test_cache_status_shape(self):
        st = self.patch.cache_status()
        for key in ("running", "total", "done", "failed", "message", "library",
                    "cached_by_source", "cached_total", "cache_dir", "elapsed"):
            self.assertIn(key, st)
        self.assertIn("hd", st["library"])
        self.assertEqual(st["default_source"], "hd")

    def test_cache_all_skips_existing_and_finishes(self):
        import time as _time
        from unittest import mock

        from clients.icon_library import IconLibraryError
        # 用极小的工作集 + 必然失败的下载，验证计数与收尾状态（不联网）
        tiny = ["icon-a", "icon-b", "icon-c"]
        with mock.patch.object(IconLibrary, "names", return_value=tiny), \
                mock.patch.object(IconLibrary, "ensure_cached",
                                  side_effect=IconLibraryError("no-network")):
            started = self.patch.start_cache_all("hd")
            self.assertEqual(started["total"], len(tiny))
            for _ in range(200):
                if not self.patch.cache_status()["running"]:
                    break
                _time.sleep(0.05)
            final = self.patch.cache_status()
        self.assertFalse(final["running"], "后台任务应已收尾")
        self.assertEqual(final["done"], len(tiny))
        self.assertEqual(final["failed"], len(tiny))
        self.assertIn("失败", final["message"])

    def test_cache_all_is_idempotent_while_running(self):
        with m._CACHE_LOCK:
            m._CACHE_JOB.update({"running": True, "total": 10, "done": 3})
        try:
            again = self.patch.start_cache_all("hd")
            self.assertTrue(again["running"])
            self.assertEqual(again["done"], 3, "已在跑时不应重复启动")
        finally:
            with m._CACHE_LOCK:
                m._CACHE_JOB.update({"running": False, "done": 0, "total": 0})


if __name__ == "__main__":
    unittest.main(verbosity=2)
