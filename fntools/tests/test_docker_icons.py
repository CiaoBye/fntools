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
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SERVER = Path(__file__).resolve().parent.parent / "app" / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-docker-icons-"))
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

from clients.docker_api import ContainerInfo, DockerUnavailable, image_slug, safe_icon_stem  # noqa: E402
from clients.icon_library import IconLibrary, is_png, safe_icon_name  # noqa: E402
from core import patch as _patch  # noqa: E402
from core import locking, store  # noqa: E402
from patches import docker_icon_manager as m  # noqa: E402
from patches._icons import auto_detect, common  # noqa: E402

#: 1x1 透明 PNG
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class OutboundProxyTest(unittest.TestCase):
    def test_library_and_direct_download_only_use_valid_forward_proxy(self):
        mgr = m.DockerIconManager()
        config = {"poster_proxy_url": "https://panel.test"}
        ctx = SimpleNamespace(settings=dict(config))
        with patch.object(store.CONFIG, "get", side_effect=config.get), \
                patch.object(common.secure_download, "download_image", return_value=PNG_BYTES) as download:
            for value, expected in (
                ("", ""), ("https://proxy.test:3128", ""), ("http://proxy.test:0", ""),
                ("http://proxy.test:3128/path", ""), ("http://u:p@proxy.test:3128", ""),
                ("http://pro xy.test:3128", ""), ("http://proxy.test:3128", "http://proxy.test:3128"),
            ):
                with self.subTest(proxy=value):
                    config["tmdb_proxy_url"] = value
                    self.assertEqual(common.build_library().proxy_url, expected)
                    self.assertEqual(mgr._library(ctx).proxy_url, expected)
                    url = "https://icons.test/icon.png"
                    self.assertEqual(common.resolve_icon_payload({"url": url}, library_fn=mgr._library)[0],
                                     PNG_BYTES)
                    download.assert_called_with(url, proxy_url=expected)

    def test_manual_and_automatic_probes_share_outbound_proxy_policy(self):
        mgr = m.DockerIconManager()
        container = SimpleNamespace(id="probe-test", name="sample", state="running",
                                    image="sample:latest", slug="sample", labels={}, ports={})
        docker = object()
        config = {"poster_proxy_url": "https://panel.test"}
        with patch.object(store.CONFIG, "get", side_effect=config.get), \
                patch.object(mgr, "_docker", return_value=docker), \
                patch.object(mgr, "_containers", return_value=[container]), \
                patch.object(mgr, "_icons_dir", return_value=_TMP), \
                patch.object(m.DockerIconManager, "_probe_cooldown", {}), \
                patch.object(m._probe, "probe_container_icons", return_value=[]) as probe:
            for proxy in ("", "http://proxy.test:3128"):
                config["tmdb_proxy_url"] = proxy
                mgr._api_probe({"container": "sample"})
                probe.assert_called_with(container, docker, proxy_url=proxy, png_only=False, max_candidates=6)
                auto_detect.auto_detect_container(
                    mgr, m.DockerIconManager, container, slug_counts={}, image_counts={}, docker=docker,
                    assignments={}, container_assignments={}, skipped_slugs={}, skipped_containers={},
                    force=True,
                )
                probe.assert_called_with(container, docker, proxy_url=proxy, png_only=True, max_candidates=3)


class AutoWatcherTest(unittest.TestCase):
    def test_backoff_grows_across_failure_and_eof_then_resets_on_event(self):
        mgr = m.DockerIconManager()
        docker = MagicMock()
        docker.iter_container_start_events.side_effect = [
            DockerUnavailable("no daemon"), iter(()), iter([{"id": "started"}]), iter(()),
        ]
        stop = threading.Event()
        with patch.object(mgr, "_enabled", return_value=True), \
                patch.object(mgr, "_auto_detect_enabled", return_value=True), \
                patch.object(mgr, "_docker", return_value=docker), \
                patch.object(mgr, "auto_detect_once", return_value={}) as detect, \
                patch.object(auto_detect, "maybe_auto_refresh_index"), \
                patch.object(stop, "wait", side_effect=[False] * 5 + [True]) as wait:
            mgr._auto_watch_loop(stop, getattr(type(mgr), "_auto_gen", 0))
        self.assertEqual([call.args[0] for call in wait.call_args_list], [5, 5, 10, 3, 5, 10])
        self.assertIn({"started"}, [call.kwargs.get("container_ids") for call in detect.call_args_list])

    def test_scan_rechecks_activation_after_listing_containers(self):
        mgr = m.DockerIconManager()
        containers = [ContainerInfo(id=name, name=name, image="nginx") for name in ("a", "b")]
        cls = type(mgr)
        for edge in ("stop", "disabled", "generation"):
            with self.subTest(edge=edge), patch.object(cls, "_auto_gen", 1, create=True), \
                    patch.object(mgr, "_enabled", return_value=True) as enabled, \
                    patch.object(mgr, "_docker"), \
                    patch.object(mgr, "_assignments", return_value={"nginx": {"source": "auto-web"}}), \
                    patch.object(mgr, "_migrate_exclusive_auto_to_container") as migrate, \
                    patch.object(mgr, "_auto_detect_container") as detect:
                stop = threading.Event()

                def list_containers(**kwargs):
                    if edge == "stop":
                        stop.set()
                    if edge == "disabled":
                        enabled.return_value = False
                    if edge == "generation":
                        cls._auto_gen += 1
                    return containers

                with patch.object(mgr, "_containers", side_effect=list_containers):
                    self.assertEqual(mgr.auto_detect_once(stop=stop, watcher_gen=1)["checked"], 0)
                migrate.assert_not_called()
                detect.assert_not_called()

    def test_probe_cooldown_forgets_oldest_entries_at_capacity(self):
        mgr = m.DockerIconManager()
        cls = type(mgr)
        kwargs = dict(slug_counts={}, image_counts={}, docker=MagicMock(),
                      assignments={}, container_assignments={}, skipped_slugs={}, skipped_containers={})
        with patch.object(cls, "_probe_cooldown", {}), \
                patch.object(auto_detect, "AUTO_PROBE_COOLDOWN_LIMIT", 2), \
                patch.object(m._probe, "probe_container_icons", return_value=[]) as probe:
            for name in ("a", "b", "c", "c"):
                c = ContainerInfo(id=name, name=name, image="nginx", state="running")
                auto_detect.auto_detect_container(mgr, cls, c, **kwargs)
            self.assertEqual(set(cls._probe_cooldown), {("b", "nginx"), ("c", "nginx")})
            self.assertEqual(probe.call_count, 3)

    def test_migration_checks_generation_after_read_before_writing(self):
        mgr = m.DockerIconManager()
        cls = type(mgr)
        containers = [ContainerInfo(id=name, name=name, image="nginx") for name in ("a", "b")]
        entry = {"source": "auto-web", "container": "a", "sha256": m._sha256(PNG_BYTES)}

        def read_icon(*args, **kwargs):
            cls._auto_gen += 1
            return PNG_BYTES

        with patch.object(cls, "_auto_gen", 1, create=True), \
                patch.object(mgr, "_enabled", return_value=True), \
                patch.object(mgr, "_assignments", return_value={"nginx": entry}), \
                patch.object(mgr, "_container_assignments", return_value={}), \
                patch.object(auto_detect, "read_regular_nofollow", side_effect=read_icon), \
                patch.object(mgr, "_write_container_icon") as write, \
                patch.object(mgr, "_restore_slugs") as restore:
            self.assertFalse(mgr._migrate_exclusive_auto_to_container(
                "nginx", entry, containers, watcher_gen=1,
            ))
        write.assert_not_called()
        restore.assert_not_called()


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

    def test_fallback_restore_holds_operation_lock_for_single_and_bulk(self):
        for request in ({"slug": "fallback"}, {"all": True}):
            with self.subTest(request=request), \
                    patch.object(locking, "OPERATIONS", MagicMock()) as lock, \
                    patch.object(self.patch, "_assignments", return_value={}), \
                    patch.object(self.patch, "_fallback_assignments", return_value={"fallback": {}}), \
                    patch.object(self.patch, "_fallback_stored_path", return_value=MagicMock()), \
                    patch.object(self.patch, "_fallback_static_path", return_value=MagicMock()), \
                    patch.object(self.patch, "_save_fallback_assignment") as save, \
                    patch.object(self.patch, "_mark_auto_skipped_slug"), \
                    patch.object(self.patch, "_sync_web_mount"):
                def save_while_locked(*args):
                    lock.__enter__.assert_called_once()
                    lock.__exit__.assert_not_called()

                save.side_effect = save_while_locked
                status, result = self.patch._api_restore(request)
                self.assertEqual((status, result["restored"]), (200, 1))
                save.assert_called_once_with("fallback", None)
                lock.__exit__.assert_called_once()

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
        """无容器独立图标时返回 custom=False；底层镜像图保留。"""
        from clients.docker_api import ContainerInfo
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        (self.icons_dir / "demo_slug.png").write_bytes(PNG_BYTES)
        fake = ContainerInfo(id="a" * 64, name="demo", image="demo_slug")
        self.patch._containers = lambda **kw: [fake]  # type: ignore[assignment]
        code, data = self.patch._api_containers()
        self.assertEqual(code, 200)
        row = data["containers"][0]
        self.assertFalse(row["custom"])
        self.assertIsNone(row["icon"])
        self.assertTrue(row["image_external"])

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

    def test_images_and_containers_tabs_declared(self):
        """面板已升级为「本地镜像 | 容器」双视图。"""
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _ui_loader as ui_loader
        ui = ui_loader.load_ui_bundle()
        self.assertIn("/images`", ui)
        self.assertIn("/containers", ui)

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
        runtime = _TMP / self._testMethodName
        for patcher in (patch.object(store.STATE, "path", runtime / "state.json"),
                        patch.object(m._env, "DATA_ROOT", runtime),
                        patch.object(m.workers, "is_host", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        store.set_patch_state(m.PATCH_ID, enabled=True, worker_generation=1)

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

    def test_cache_worker_cannot_write_after_disable_and_reenable(self):
        lib = IconLibrary(_TMP / self._testMethodName / "cache", m.LIBRARY_INDEX)
        icon = "emby-1"

        def download(*args):
            store.set_patch_state(m.PATCH_ID, enabled=False)
            store.set_patch_state(m.PATCH_ID, enabled=True, worker_generation=2)
            return PNG_BYTES

        job = dict(m._CACHE_JOB, running=True)
        with patch.object(self.patch, "_library", return_value=lib), \
                patch.object(lib, "names", return_value=[icon]), \
                patch.object(lib, "download", side_effect=download) as fetch:
            auto_detect.run_cache_worker(self.patch, "hd", m.workers.Run(m.PATCH_ID), job, threading.Lock())
        fetch.assert_called_once_with("hd", icon)
        self.assertFalse(lib.cache_path("hd", icon).exists())
        self.assertFalse(job["running"])
        self.assertEqual(job["message"], "下载已停止")


if __name__ == "__main__":
    unittest.main(verbosity=2)
