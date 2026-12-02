"""P0/P1 图标模块审计修复回归测试。

覆盖：
1. fnos-app-icons verify() 不向 /usr/trim/www 写入探针文件；
2. on_rollback() 清理三项图标在 state.json 中的 assignments（含单条与全量场景）；
3. docker-icon-manager / compose-icons 未开启时拒绝写接口（409），允许只读与 /forget；
4. DockerIconManager.icon_bytes 支持 source=docker/upload/url 并防路径穿越；
5. Compose CLIENT_SCRIPT 支持中文项目名匹配与 MutationObserver 防抖，_reinject 支持自定义端口；
6. fnos-app-icons POST /reapply 路由与 existed_before 记录；
7. 多 tag 镜像 slug 识别与 _api_images 优先匹配容器/已分配 slug；
8. IconLibrary 文件指纹校验缓存与死代码移除；
9. check().details.support_level 声明。
"""

from __future__ import annotations

import atexit
import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

_SERVER = Path(__file__).resolve().parents[1] / "app" / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

_IMPORT_ROOT = Path(tempfile.mkdtemp(prefix="fntools-p0p1-icons-import-"))
atexit.register(shutil.rmtree, _IMPORT_ROOT, ignore_errors=True)
os.environ.setdefault("TRIM_PKGVAR", str(_IMPORT_ROOT / "var"))

from clients import icon_library  # noqa: E402
from clients.docker_api import ContainerInfo, DockerClient  # noqa: E402
from clients.icon_library import IconLibrary  # noqa: E402
from core import backup, docker_web_mount, env, store, workers  # noqa: E402
from core import patch as _patch  # noqa: E402
from patches import compose_icons, docker_icon_manager, fnos_app_icons  # noqa: E402
from patches._icons import common as icon_common  # noqa: E402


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

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def _png(tag: bytes = b"x") -> bytes:
    return (PNG_MAGIC + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
            + _chunk(b"tEXt", b"tag\x00" + tag)
            + _chunk(b"IDAT", zlib.compress(b"\x00" * 5))
            + _chunk(b"IEND", b""))


ICON_A = _png(b"a")
ICON_B = _png(b"b")
OFFICIAL = _png(b"official")


class _Isolated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-p0p1-icons-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        runtime = self.root / "runtime"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.fake_bm = _FakeBindMount()
        docker_html = self.root / "www" / "apps" / "docker" / "index.html"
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
            (compose_icons, "FNOS_DOCKER_INDEX", docker_html),
            (compose_icons, "DOCKERMGR_CONF", self.root / "dockermgr.conf"),
            (docker_web_mount, "DOCKER_HTML", docker_html),
            (docker_web_mount, "STATIC_DIR", self.root / "dockermgr_static"),
            (docker_web_mount, "_bind_mount", self.fake_bm),
        ]:
            self.stack.enter_context(patch.object(obj, name, value))
        with icon_library._FAILED_LOCK:
            icon_library._FAILED.clear()
        with icon_library._VALID_PNG_LOCK:
            icon_library._VALID_PNG_CACHE.clear()


class AppIconsFixTest(_Isolated):
    def setUp(self):
        super().setUp()
        self.apps = fnos_app_icons.FNOS_APP_ICONS_DIR
        for appid in ("trim.docker", "trim.media"):
            (self.apps / appid).mkdir(parents=True)
            (self.apps / appid / "icon.png").write_bytes(OFFICIAL)
        self.p = fnos_app_icons.FnosAppIcons()
        store.set_patch_state(fnos_app_icons.PATCH_ID, assignments={}, enabled=True)

    def test_verify_does_not_write_probe_file(self):
        ctx = _patch.build_ctx(self.p, with_backup=False)
        with patch.object(Path, "write_bytes", side_effect=AssertionError("禁止写 www 探针")):
            ok, msg = self.p.verify(ctx)
        self.assertTrue(ok, msg)
        self.assertFalse((self.apps / "trim.docker" / ".fntools-write-probe").exists())

    def test_write_records_mount_and_reapply_route(self):
        b64 = base64.b64encode(ICON_A).decode()
        code, res = self.p.handle_request("POST", "/assign", {"app": "trim.docker", "image_base64": b64})
        self.assertEqual(code, 200, res)
        self.assertTrue(self.p._assignments()["trim.docker"]["mounted"])
        self.assertTrue(self.fake_bm.is_mounted(self.apps / "trim.docker" / "icon.png"))
        self.assertEqual((self.apps / "trim.docker" / "icon.png").read_bytes(), OFFICIAL)

        # 模拟重启或重新加载后挂载消失（overridden）
        self.fake_bm.mounted.clear()
        store.set_patch_state(fnos_app_icons.PATCH_ID, enabled=False)
        code_off, _ = self.p.handle_request("POST", "/reapply", {"app": "trim.docker"})
        self.assertEqual(code_off, 409)

        store.set_patch_state(fnos_app_icons.PATCH_ID, enabled=True)
        code_on, res_on = self.p.handle_request("POST", "/reapply", {"app": "trim.docker"})
        self.assertEqual(code_on, 200, res_on)
        self.assertEqual(res_on["reapplied"], 1)
        self.assertTrue(self.fake_bm.is_mounted(self.apps / "trim.docker" / "icon.png"))

    def test_on_rollback_clears_reverted_assignments(self):
        self.p._write_icon("trim.docker", ICON_A, source="upload", name="a")
        self.p._write_icon("trim.media", ICON_B, source="upload", name="b")
        self.assertTrue(self.fake_bm.is_mounted(self.apps / "trim.docker" / "icon.png"))
        self.p.on_rollback(_patch.PatchContext(backup=None))
        self.assertEqual(self.p._assignments(), {})
        self.assertFalse(self.fake_bm.is_mounted(self.apps / "trim.docker" / "icon.png"))
        self.assertFalse(self.p._stored_path("trim.docker").exists())

    def test_check_includes_support_level(self):
        st = self.p.check(_patch.build_ctx(self.p, with_backup=False))
        self.assertEqual(st.details.get("support_level"), "supported")
        self.assertEqual(st.details.get("mount_mode"), "bind_ro")


class DockerIconsFixTest(_Isolated):
    def setUp(self):
        super().setUp()
        self.icons = docker_icon_manager.FNOS_ICONS_DIR
        self.icons.mkdir()
        docker_web_mount.DOCKER_HTML.parent.mkdir(parents=True, exist_ok=True)
        docker_web_mount.DOCKER_HTML.write_text("<html><head></head><body></body></html>", encoding="utf-8")
        self.p = docker_icon_manager.DockerIconManager()
        store.set_patch_state(docker_icon_manager.PATCH_ID, assignments={}, enabled=True)

    def test_disabled_rejects_write_routes_but_allows_read_and_forget(self):
        store.set_patch_state(docker_icon_manager.PATCH_ID, enabled=False)
        for route in ("/assign", "/upload", "/from-url", "/reapply", "/restore", "/cache-all",
                      "/container-assign", "/container-upload", "/container-from-url", "/container-restore"):
            code, body = self.p.handle_request("POST", route, {})
            self.assertEqual(code, 409, (route, body))
        # 只读和 /forget 仍放行
        self.assertEqual(self.p.handle_request("GET", "/status", {})[0], 200)
        self.assertEqual(self.p.handle_request("POST", "/forget", {"slug": "none"})[0], 200)

    def test_icon_bytes_supports_docker_upload_url_and_blocks_traversal(self):
        self.p._write_icon("demo", ICON_A, container="demo", source="upload", name="demo.png")
        for src in ("docker", "upload", "url"):
            self.assertEqual(self.p.icon_bytes(src, "demo"), ICON_A, src)
        # 即使目标目录删除，也应能从副本读取
        (self.icons / "demo.png").unlink()
        self.assertEqual(self.p.icon_bytes("docker", "demo"), ICON_A)
        self.assertIsNone(self.p.icon_bytes("docker", "../etc/passwd"))
        self.assertIsNone(self.p.icon_bytes("docker", "missing"))

    def test_on_rollback_clears_reverted_assignments(self):
        entry = self.p._write_icon("demo", ICON_A, container="demo", source="upload", name="demo")
        rec = backup.find_record(entry["backup_id"])
        mgr = backup.BackupManager.__new__(backup.BackupManager)
        mgr.record = rec
        mgr.rollback(force=True)
        failure = {"ok": False, "message": "foreign mount"}
        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value=failure), \
             self.assertLogs("fntools.dockericons", level="WARNING") as logged:
            self.p.on_rollback(_patch.PatchContext(backup=mgr))
        self.assertIn("foreign mount", logged.output[0])
        self.assertNotIn("demo", self.p._assignments())
        self.assertFalse(self.p._stored_path("demo").exists())

    def test_lifecycle_surfaces_web_mount_failure_as_warning(self):
        failure = {"ok": False, "message": "foreign mount"}
        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value=failure), \
             patch.object(docker_web_mount, "refresh_on_start", return_value=failure), \
             patch.object(workers, "is_host", return_value=True), \
             patch.object(self.p, "_containers", return_value=[]), \
             patch.object(self.p, "_auto_detect_enabled", return_value=False):
            with self.assertLogs("fntools.dockericons", level="WARNING") as logged:
                enabled = self.p.apply(_patch.PatchContext())
                self.p.on_start(_patch.PatchContext())
                disabled = self.p.revert(_patch.PatchContext())
        expected = "同步 Docker 页面挂载失败：foreign mount"
        self.assertTrue(enabled.ok)
        self.assertEqual(enabled.warnings, [expected])
        self.assertTrue(disabled.ok)
        self.assertEqual(disabled.warnings, [expected])
        self.assertEqual([record.getMessage() for record in logged.records], [expected] * 3)

    def test_auto_commit_rechecks_persisted_stop_before_writing(self):
        container = ContainerInfo(id="demo", name="demo", image="demo:latest", state="running")
        pid = self.p.meta.id
        for disabled in ("patch", "setting"):
            with self.subTest(disabled=disabled):
                store.set_patch_state(pid, enabled=True, worker_generation=1)
                store.CONFIG.set("docker_auto_detect_icons", True)
                def containers(**kwargs):
                    if disabled == "patch":
                        store.set_patch_state(pid, worker_generation=2)
                    else:
                        store.CONFIG.set("docker_auto_detect_icons", False)
                    return [container]
                with patch.object(workers, "is_host", return_value=True), \
                        patch.object(self.p, "_containers", side_effect=containers), \
                        patch.object(self.p, "_write_container_icon") as write, \
                        patch.object(self.p, "_write_icon") as write_image:
                    run = workers.Run(pid)
                    ok, _ = self.p._commit_auto_icon(
                        container_name="demo", slug="demo", native_slug="demo", exclusive_image=False,
                        container_id="demo", data=ICON_A, source="auto", stop=run,
                    )
                self.assertFalse(ok)
                write.assert_not_called()
                write_image.assert_not_called()

    def test_apply_never_starts_cli_watcher_and_reconcile_signals_external_disable(self):
        pid = self.p.meta.id
        store.set_patch_state(pid, enabled=False)
        with patch.object(self.p, "_start_auto_watcher") as start, \
             patch.object(self.p, "_containers", return_value=[]), \
             patch.object(docker_web_mount, "sync_docker_web_mount", return_value={"ok": True}):
            self.assertTrue(self.p.apply(_patch.PatchContext()).ok)
            start.assert_not_called()
            self.assertFalse(store.patch_state(pid)["enabled"])
        for disabled in ("patch", "setting"):
            stop = threading.Event()
            store.set_patch_state(pid, enabled=disabled != "patch")
            store.CONFIG.set("docker_auto_detect_icons", disabled != "setting")
            with patch.object(workers, "is_host", return_value=True), \
                    patch.object(docker_icon_manager.DockerIconManager, "_auto_stop", stop):
                self.p.reconcile_worker(_patch.PatchContext())
            self.assertTrue(stop.is_set())

    def test_icon_mutations_log_web_mount_failure_after_writes(self):
        store.set_patch_state("compose-icons", enabled=True)
        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value={"ok": True}):
            self.p._write_fallback_image({"stem": "fallback"}, ICON_A, source="upload", name="a.png")
        failure = {"ok": False, "message": "foreign mount"}
        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value=failure):
            with self.assertLogs("fntools.dockericons", level="WARNING") as logged:
                self.p._write_icon("demo", ICON_A, container="demo", source="upload", name="a.png")
                self.assertEqual((self.icons / "demo.png").read_bytes(), ICON_A)
                status, restored = self.p.handle_request("POST", "/restore", {"slug": "demo"})
                self.assertEqual((status, restored["restored"]), (200, 1))
                self.p._write_icon("demo", ICON_A, container="demo", source="upload", name="a.png")
                status, forgotten = self.p.handle_request("POST", "/forget", {"slug": "demo"})
                self.assertEqual((status, forgotten["status"]), (200, "forgotten"))
                status, restored = self.p.handle_request("POST", "/restore", {"slug": "fallback"})
                self.assertEqual((status, restored["restored"]), (200, 1))
        self.assertEqual([record.getMessage() for record in logged.records],
                         ["同步 Docker 页面挂载失败：foreign mount"] * 5)

    def test_fallback_icon_rolls_back_new_and_replaced_files_on_mount_failure(self):
        meta = {"stem": "fallback"}
        stored = self.p._fallback_stored_path("fallback")
        static = self.p._fallback_static_path("fallback")
        failure = {"ok": False, "message": "foreign mount"}
        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value=failure):
            with self.assertRaisesRegex(OSError, "foreign mount"):
                self.p._write_fallback_image(meta, ICON_A, source="upload", name="a.png")
        self.assertFalse(stored.exists())
        self.assertFalse(static.exists())
        self.assertNotIn("fallback", self.p._fallback_assignments())

        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value={"ok": True}):
            previous = self.p._write_fallback_image(meta, ICON_A, source="upload", name="a.png")
        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value=failure):
            with self.assertRaisesRegex(OSError, "foreign mount"):
                self.p._write_fallback_image(meta, ICON_B, source="upload", name="b.png")
        self.assertEqual(stored.read_bytes(), ICON_A)
        self.assertEqual(static.read_bytes(), ICON_A)
        self.assertEqual(self.p._fallback_assignments()["fallback"], previous)

    def test_reapply_stored_data_rejects_symlink_and_oversize(self):
        entry = self.p._write_icon("demo", ICON_A, container="demo", source="upload", name="demo")
        self.assertEqual(self.p._stored_data("demo", entry), ICON_A)
        stored = self.p._stored_path("demo")
        stored.unlink()
        stored.symlink_to(self.icons / "demo.png")
        self.assertIsNone(self.p._stored_data("demo", entry))
        stored.unlink()
        with stored.open("wb") as stream:
            stream.truncate(docker_icon_manager.MAX_ICON_BYTES + 1)
        self.assertIsNone(self.p._stored_data("demo", entry))

    def test_container_icon_preserves_previous_state_on_web_mount_failure(self):
        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value={"ok": True}):
            previous = self.p._write_container_icon("demo", ICON_A, source="upload", name="a.png")
        failure = {"ok": False, "message": "foreign mount"}
        with patch.object(docker_web_mount, "sync_docker_web_mount", return_value=failure):
            with self.assertRaisesRegex(OSError, "foreign mount"):
                self.p._write_container_icon("demo", ICON_B, source="upload", name="b.png")
            self.assertEqual(self.p._container_assignments()["demo"], previous)
            self.assertEqual(self.p._container_stored_path("demo").read_bytes(), ICON_A)
            self.assertEqual(self.p._container_static_path("demo").read_bytes(), ICON_A)
            with self.assertLogs("fntools.dockericons", level="WARNING") as logged:
                status, restored = self.p.handle_request("POST", "/container-restore", {"container": "demo"})
        self.assertEqual((status, restored["restored"]), (200, 1))
        self.assertIn("foreign mount", logged.output[0])

    def test_multitag_image_slugs_and_preferred_slug(self):
        client = DockerClient("/nonexistent")
        fake_images = [{
            "Id": "sha256:1234567890abcdef",
            "RepoTags": ["registry.local/team/app:v1", "app:latest"],
            "Size": 100,
        }]
        with patch.object(DockerClient, "_get", return_value=fake_images):
            images = client.list_images()
        self.assertEqual(images[0]["slug"], "registry.local_team_app")
        self.assertEqual(images[0]["slugs"], ["registry.local_team_app", "app"])

        # 容器使用的是第二个 tag (app:latest -> app)
        self.p._docker = lambda: type("D", (), {"list_images": staticmethod(lambda: images)})()  # type: ignore[assignment]
        self.p._containers = lambda **kw: [ContainerInfo(id="c" * 64, name="myapp", image="app:latest")]  # type: ignore[assignment]
        self.assertIn("app", self.p._known_slugs())
        self.assertIn("registry.local_team_app", self.p._known_slugs())

        code, body = self.p._api_images()
        self.assertEqual(code, 200)
        self.assertEqual(body["images"][0]["slug"], "app")
        self.assertEqual(body["images"][0]["used_by"], ["myapp"])

    def test_url_assign_records_url_source_and_support_level(self):
        self.p._docker = lambda: type("D", (), {"list_images": staticmethod(lambda: [{"id": "1", "slug": "demo", "slugs": ["demo"], "primary_tag": "demo:latest", "tags": ["demo:latest"], "size": 1}])})()  # type: ignore[assignment]
        self.p._containers = lambda **kw: []  # type: ignore[assignment]
        with patch("patches.docker_icon_manager.secure_download.download_image", return_value=ICON_A):
            code, res = self.p.handle_request("POST", "/assign", {"slug": "demo", "url": "https://example.com/demo.png"})
        self.assertEqual(code, 200, res)
        self.assertEqual(self.p._assignments()["demo"]["source"], "url")

        sock = self.root / "docker.sock"
        sock.touch()
        with patch.object(docker_icon_manager, "DOCKER_SOCKET", sock):
            st = self.p.check(_patch.build_ctx(self.p, with_backup=False))
        self.assertEqual(st.details.get("support_level"), "supported")

    def test_container_independent_icons_and_source_bytes(self):
        c1 = ContainerInfo(id="a" * 64, name="web-1", image="nginx:latest")
        c2 = ContainerInfo(id="b" * 64, name="web-2", image="nginx:latest")
        self.p._docker = lambda: type("D", (), {"list_images": staticmethod(lambda: [])})()  # type: ignore[assignment]
        self.p._containers = lambda **kw: [c1, c2]  # type: ignore[assignment]

        b64 = base64.b64encode(ICON_A).decode()
        code, res = self.p.handle_request("POST", "/container-upload", {
            "container": "web-1", "data_base64": b64, "filename": "custom.png",
        })
        self.assertEqual(code, 200, res)
        self.assertEqual(self.p.icon_bytes("container", "web-1"), ICON_A)
        self.assertTrue(self.fake_bm.is_mounted(docker_web_mount.DOCKER_HTML))
        map_data = json.loads((docker_web_mount.STATIC_DIR / "map.json").read_text(encoding="utf-8"))
        self.assertIn("web-1", map_data["containers"])
        self.assertNotIn("web-2", map_data["containers"])

        code_list, body = self.p.handle_request("GET", "/containers", {})
        self.assertEqual(code_list, 200)
        by_name = {c["name"]: c for c in body["containers"]}
        self.assertTrue(by_name["web-1"]["custom"])
        self.assertEqual(by_name["web-1"]["icon"]["name"], "custom.png")
        self.assertFalse(by_name["web-2"]["custom"])
        self.assertIsNone(by_name["web-2"]["icon"])

        with patch("patches.docker_icon_manager.secure_download.download_image", return_value=ICON_B):
            code_u, _ = self.p.handle_request("POST", "/container-from-url", {
                "container": "web-2", "url": "https://example.com/w2.png",
            })
        self.assertEqual(code_u, 200)
        self.assertEqual(self.p.icon_bytes("container", "web-2"), ICON_B)

        code_r, res_r = self.p.handle_request("POST", "/container-restore", {"container": "web-1"})
        self.assertEqual(code_r, 200, res_r)
        self.assertIsNone(self.p.icon_bytes("container", "web-1"))
        map_after = json.loads((docker_web_mount.STATIC_DIR / "map.json").read_text(encoding="utf-8"))
        self.assertNotIn("web-1", map_after["containers"])
        self.assertIn("web-2", map_after["containers"])

    def test_slugless_image_fallback(self):
        fake_imgs = [{
            "id": "sha256:deadbeef1234",
            "slug": "",
            "slugs": [],
            "primary_tag": "<none>:<none>",
            "tags": [],
            "size": 10,
        }]
        self.p._docker = lambda: type("D", (), {"list_images": staticmethod(lambda: fake_imgs)})()  # type: ignore[assignment]
        self.p._containers = lambda **kw: []  # type: ignore[assignment]
        _, img_body = self.p._api_images()
        self.assertTrue(img_body["images"][0]["fallback"])
        fb_slug = img_body["images"][0]["slug"]

        b64 = base64.b64encode(ICON_A).decode()
        code, res = self.p.handle_request("POST", "/assign", {
            "slug": fb_slug,
            "image_base64": b64,
        })
        self.assertEqual(code, 200, res)
        self.assertTrue(res.get("fallback"))
        self.assertEqual(self.p.icon_bytes("image-fallback", fb_slug), ICON_A)
        self.assertTrue(self.fake_bm.is_mounted(docker_web_mount.DOCKER_HTML))
        map_data = json.loads((docker_web_mount.STATIC_DIR / "map.json").read_text(encoding="utf-8"))
        self.assertTrue(map_data["images"])
        self.assertTrue(any(f"/images/{fb_slug}.png" in v for v in map_data["images"].values()))

        # 关闭前先测试恢复兜底图标
        code_r, res_r = self.p.handle_request("POST", "/restore", {"all": True})
        self.assertEqual(code_r, 200, res_r)
        self.assertEqual(res_r["restored"], 1)
        self.assertIsNone(self.p.icon_bytes("image-fallback", fb_slug))


class ComposeIconsFixTest(_Isolated):
    def setUp(self):
        super().setUp()
        docker_web_mount.DOCKER_HTML.parent.mkdir(parents=True, exist_ok=True)
        docker_web_mount.DOCKER_HTML.write_text("<html><head></head><body></body></html>", encoding="utf-8")
        compose_icons.DOCKERMGR_CONF.write_text(json.dumps({"projects": [{"name": "我的项目"}, {"name": "emby"}]}), encoding="utf-8")
        self.p = compose_icons.ComposeIcons()
        store.set_patch_state(compose_icons.PATCH_ID, assignments={}, enabled=True)

    def test_disabled_rejects_write_routes(self):
        store.set_patch_state(compose_icons.PATCH_ID, enabled=False)
        for route in ("/assign", "/from-url", "/restore"):
            code, _ = self.p.handle_request("POST", route, {})
            self.assertEqual(code, 409, route)
        self.assertEqual(self.p.handle_request("GET", "/status", {})[0], 200)

    def test_from_url_forget_and_on_rollback_shared_mount_refcount(self):
        with patch("patches.compose_icons.secure_download.download_image", return_value=ICON_A):
            code, res = self.p.handle_request("POST", "/from-url", {
                "project": "emby", "url": "https://example.com/emby.png",
            })
        self.assertEqual(code, 200, res)
        self.assertTrue(self.fake_bm.is_mounted(docker_web_mount.DOCKER_HTML))

        # 同时让 docker-icon-manager 持有容器图标时，关闭 compose-icons 不会提前卸掉共享挂载
        store.set_patch_state(docker_icon_manager.PATCH_ID, enabled=True)
        dm = docker_icon_manager.DockerIconManager()
        dm._containers = lambda **kw: [ContainerInfo(id="c" * 64, name="svc", image="alpine:latest")]  # type: ignore[assignment]
        dm._write_container_icon("svc", ICON_B, source="upload", name="svc")
        self.assertTrue(self.p.revert(_patch.build_ctx(self.p, with_backup=False)).ok)
        self.assertTrue(self.fake_bm.is_mounted(docker_web_mount.DOCKER_HTML), "docker 容器图标仍在用时应保持挂载")

        # 清理两边映射后共享挂载自动解除
        dm.handle_request("POST", "/container-restore", {"container": "svc"})
        store.set_patch_state(docker_icon_manager.PATCH_ID, enabled=False)
        docker_web_mount.sync_docker_web_mount(dry_run=False)
        self.assertFalse(self.fake_bm.is_mounted(docker_web_mount.DOCKER_HTML))

        # /forget 与 on_rollback
        store.set_patch_state(compose_icons.PATCH_ID, enabled=True)
        self.p._write_icon("emby", ICON_A, source="upload", name="emby")
        self.assertIn("emby", self.p._assignments())
        code_f, _ = self.p.handle_request("POST", "/forget", {"project": "emby"})
        self.assertEqual(code_f, 200)
        self.assertEqual(self.p._assignments(), {})

        self.p._write_icon("emby", ICON_A, source="upload", name="emby")
        self.assertTrue(self.p._static_icon_path("emby").is_file())
        store.set_patch_state(compose_icons.PATCH_ID, enabled=False)
        self.p.on_rollback(_patch.PatchContext(backup=None))
        self.assertEqual(self.p._assignments(), {})
        self.assertFalse(self.p._static_icon_path("emby").exists())
        self.assertFalse(self.fake_bm.is_mounted(docker_web_mount.DOCKER_HTML))

        st = self.p.check(_patch.build_ctx(self.p, with_backup=False))
        self.assertEqual(st.details.get("support_level"), "supported")
        self.assertEqual(st.details.get("mount_mode"), "bind_ro")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行注入脚本")
    def test_client_script_matches_unicode_chinese_project_name(self):
        harness = r"""
const vm = require('vm');
function El(tag, text, kids, attrs) {
  this.tag = tag; this.ownText = text || ''; this.children = kids || [];
  this.attrs = attrs || {}; this.parentElement = null;
  this.children.forEach(c => c.parentElement = this);
}
El.prototype = {
  get textContent() { return this.ownText + this.children.map(c => c.textContent).join(''); },
  get nextElementSibling() {
    if (!this.parentElement) return null;
    const kids = this.parentElement.children;
    const idx = kids.indexOf(this);
    return idx >= 0 && idx + 1 < kids.length ? kids[idx + 1] : null;
  },
  getAttribute(k) { return this.attrs[k] || null; },
  setAttribute(k, v) { this.attrs[k] = v; },
  removeAttribute(k) { delete this.attrs[k]; },
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
  all() { return this.children.reduce((a, c) => a.concat([c], c.all()), []); },
  querySelectorAll(sel) {
    const nodes = this.all();
    if (sel === '*') return nodes;
    if (sel === '[title]') return nodes.filter(n => Boolean(n.attrs.title));
    if (sel === 'img') return nodes.filter(n => n.tag === 'img');
    return [];
  },
};
const img = new El('img', '', [], {src: '/docker/images/project-default.png'});
const wrap = new El('div', '', [img], {class: 'relative rounded-lg'});
const info = new El('div', '', [new El('span', '我的项目', [], {title: '我的项目'})]);
const card = new El('div', '', [wrap, info]);
const body = new El('body', '', [card]);
const sandbox = {URL, console, location: {pathname: '/docker/compose'},
  fetch: () => Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({
    images: {}, containers: {},
    compose: {'我的项目': '/docker/images/fntools-docker/compose/test.png?v=1'}})}),
  document: {readyState: 'complete', body, querySelectorAll: s => body.querySelectorAll(s)},
  MutationObserver: function () { this.observe = () => {}; }, setInterval: () => {}};
vm.runInNewContext(SCRIPT, sandbox);
setImmediate(() => setImmediate(() => process.stdout.write(JSON.stringify({src: img.attrs.src}))));
""".replace("SCRIPT", json.dumps(compose_icons.CLIENT_SCRIPT))
        out = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=10, check=True)
        res = json.loads(out.stdout)
        self.assertIn("/compose/test.png", res["src"])


class IconLibraryCacheTest(_Isolated):
    def test_save_uploaded_removed_and_png_validation_cached(self):
        self.assertFalse(hasattr(IconLibrary, "save_uploaded"))
        lib = IconLibrary(self.root / "cache", docker_icon_manager.LIBRARY_INDEX)
        name = lib.names("hd")[0]
        target = lib.cache_path("hd", name)
        target.parent.mkdir(parents=True)
        target.write_bytes(ICON_A)
        with patch("clients.icon_library.is_png", wraps=icon_library.is_png) as spy:
            self.assertEqual(lib.ensure_cached("hd", name), target)
            self.assertEqual(lib.ensure_cached("hd", name), target)
            self.assertEqual(spy.call_count, 1)

    def test_local_payload_uses_one_nofollow_open(self):
        directory = self.root / "local"
        directory.mkdir()
        lib = IconLibrary(self.root / "cache", docker_icon_manager.LIBRARY_INDEX, local_dir=directory)
        name = lib.names("hd")[0]
        target = directory / f"{name}.png"
        target.write_bytes(ICON_A)
        for source in ("local", "hd"):
            with self.subTest(source=source), patch.object(os, "open", wraps=os.open) as opened:
                self.assertEqual(
                    icon_common.resolve_icon_payload({"source": source, "name": name}, library_fn=lambda: lib),
                    (ICON_A, source, name),
                )
                opened.assert_called_once()
                self.assertEqual(opened.call_args.args[0], target)
                self.assertTrue(opened.call_args.args[1] & os.O_NOFOLLOW)

    def test_local_fallback_rejects_symlinks_and_oversized_files(self):
        directory = self.root / "local"
        directory.mkdir()
        lib = IconLibrary(self.root / "cache", docker_icon_manager.LIBRARY_INDEX, local_dir=directory)
        fallback = directory / "selfhst__test-icon.png"
        fallback.write_bytes(ICON_B)
        (directory / "test-icon.png").symlink_to(fallback)
        oversized = directory / "hd__test-icon.png"
        with oversized.open("wb") as fh:
            fh.write(ICON_A)
            fh.truncate(icon_library.MAX_ICON_BYTES + 1)
        with patch.object(lib, "download") as download:
            self.assertEqual(lib.ensure_cached("local", "test-icon"), fallback)
            self.assertEqual(lib.read_cached_bytes("local", "test-icon", allow_download=False), ICON_B)
            fallback.unlink()
            self.assertIsNone(lib.read_cached_bytes("local", "test-icon", allow_download=False))
            download.assert_not_called()


class StaleLegacyBackupCompatTest(_Isolated):
    def test_icon_patches_clear_stale_missing_backup_id_on_enable_and_disable(self):
        """升级到只读挂载版后，旧版 state.json 残留的失效 backup_id 不应导致停用报错。"""
        html = self.root / "docker" / "index.html"
        html.parent.mkdir(parents=True, exist_ok=True)
        html.write_text("<html><body></body></html>", encoding="utf-8")
        static_dir = self.root / "static"
        icons_dir = self.root / "app-icons"
        (icons_dir / "trim.text-editor").mkdir(parents=True, exist_ok=True)
        (icons_dir / "trim.text-editor" / "icon.png").write_bytes(ICON_A)
        dockermgr_conf = self.root / "dockermgr.json"
        dockermgr_conf.write_text(json.dumps({"projects": []}), encoding="utf-8")

        compose_p = compose_icons.ComposeIcons()
        app_p = fnos_app_icons.FnosAppIcons()
        docker_p = docker_icon_manager.DockerIconManager()
        self.assertFalse(compose_p.meta.file_recovery_required)
        self.assertFalse(app_p.meta.file_recovery_required)
        self.assertFalse(docker_p.meta.file_recovery_required)

        store.set_patch_state(
            compose_icons.PATCH_ID,
            enabled=False,
            backup_id="20261002-013312-compose-icons-missing",
        )
        store.set_patch_state(
            fnos_app_icons.PATCH_ID,
            enabled=False,
            backup_id="20261002-013312-fnos-app-icons-missing",
        )
        with patch.object(compose_icons, "FNOS_DOCKER_INDEX", html), \
             patch.object(compose_icons, "DOCKERMGR_CONF", dockermgr_conf), \
             patch.object(compose_icons._docker_web, "DOCKER_HTML", html), \
             patch.object(compose_icons._docker_web, "STATIC_DIR", static_dir), \
             patch.object(compose_icons._docker_web, "sync_docker_web_mount", return_value={"ok": True, "mounted": True, "message": "ok"}), \
             patch.object(compose_icons._docker_web, "is_mounted", return_value=True), \
             patch.object(fnos_app_icons, "FNOS_APP_ICONS_DIR", icons_dir), \
             patch.object(compose_p.meta, "requires_paths", [str(html)]), \
             patch.object(compose_p.meta, "needs_root", False), \
             patch.object(app_p.meta, "requires_paths", [str(icons_dir)]), \
             patch.object(app_p.meta, "needs_root", False):
            en_c = _patch.enable(compose_p)
            self.assertTrue(en_c.ok, en_c.message)
            self.assertIsNone(store.patch_state(compose_icons.PATCH_ID).get("backup_id"))
            dis_c = _patch.disable(compose_p)
            self.assertTrue(dis_c.ok, dis_c.message)
            self.assertFalse(store.patch_state(compose_icons.PATCH_ID).get("rollback_pending"))

            # 若用户未先 enable、直接对含旧失效 backup_id 的已启用态执行 disable，也应平滑清理
            store.set_patch_state(
                compose_icons.PATCH_ID,
                enabled=True,
                backup_id="20261002-013312-compose-icons-missing",
            )
            dis_c2 = _patch.disable(compose_p)
            self.assertTrue(dis_c2.ok, dis_c2.message)
            self.assertIsNone(store.patch_state(compose_icons.PATCH_ID).get("backup_id"))
            self.assertFalse(store.patch_state(compose_icons.PATCH_ID).get("rollback_pending"))

            en_a = _patch.enable(app_p)
            self.assertTrue(en_a.ok, en_a.message)
            self.assertIsNone(store.patch_state(fnos_app_icons.PATCH_ID).get("backup_id"))
            dis_a = _patch.disable(app_p)
            self.assertTrue(dis_a.ok, dis_a.message)
            self.assertFalse(store.patch_state(fnos_app_icons.PATCH_ID).get("rollback_pending"))


class UnifiedIconReuseAndInheritTest(_Isolated):
    def setUp(self):
        super().setUp()
        docker_icon_manager.FNOS_ICONS_DIR.mkdir(parents=True, exist_ok=True)
        docker_web_mount.DOCKER_HTML.parent.mkdir(parents=True, exist_ok=True)
        docker_web_mount.DOCKER_HTML.write_text("<html><head></head><body></body></html>", encoding="utf-8")
        (fnos_app_icons.FNOS_APP_ICONS_DIR / "trim.media").mkdir(parents=True, exist_ok=True)
        (fnos_app_icons.FNOS_APP_ICONS_DIR / "trim.media" / "icon.png").write_bytes(OFFICIAL)
        compose_icons.DOCKERMGR_CONF.write_text(json.dumps({
            "projects": [
                {"name": "audiobookshelf", "folder": "/vol1/Docker/audiobookshelf"},
                {"name": "emby", "folder": "/vol1/Docker/emby"},
            ]
        }), encoding="utf-8")
        self.dm = docker_icon_manager.DockerIconManager()
        self.cm = compose_icons.ComposeIcons()
        self.am = fnos_app_icons.FnosAppIcons()
        store.set_patch_state(docker_icon_manager.PATCH_ID, assignments={}, enabled=True)
        store.set_patch_state(compose_icons.PATCH_ID, assignments={}, enabled=True)
        store.set_patch_state(fnos_app_icons.PATCH_ID, assignments={}, enabled=True)

    def test_compose_auto_inherits_image_icon_and_prefers_matching_service(self):
        containers = [
            ContainerInfo(id="1" * 64, name="RSSHub", image="diygod/rsshub:latest",
                          state="running", compose_project="audiobookshelf", compose_service="rsshub"),
            ContainerInfo(id="2" * 64, name="Audiobookshelf", image="ghcr.io/advplyr/audiobookshelf:latest",
                          state="running", compose_project="audiobookshelf", compose_service="audiobookshelf"),
            ContainerInfo(id="3" * 64, name="Emby", image="amilys/embyserver:beta",
                          state="running", compose_project="emby", compose_service="emby"),
        ]
        from patches._icons import web_map
        with patch.object(web_map, "_list_containers", return_value=containers):
            self.dm._write_icon("diygod_rsshub", ICON_B, container="RSSHub", source="upload", name="rss.png")
            self.dm._write_icon("ghcr.io_advplyr_audiobookshelf", ICON_A, container="Audiobookshelf", source="upload", name="abs.png")
            self.dm._write_icon("amilys_embyserver", ICON_A, container="Emby", source="hd", name="emby-1")

            map_data = json.loads((docker_web_mount.STATIC_DIR / "map.json").read_text(encoding="utf-8"))
            self.assertIn("/docker/images/ghcr.io_advplyr_audiobookshelf.png", map_data["compose"]["audiobookshelf"])
            self.assertIn("/docker/images/amilys_embyserver.png", map_data["compose"]["emby"])

            # /projects 暴露继承元数据
            code, proj_body = self.cm.handle_request("GET", "/projects", {})
            self.assertEqual(code, 200)
            by_proj = {p["name"]: p for p in proj_body["projects"]}
            self.assertTrue(by_proj["emby"]["icon"]["inherited"])
            self.assertEqual(by_proj["emby"]["icon"]["inherited_slug"], "amilys_embyserver")

            # 单独覆盖 Compose 项目图标优先于继承，还原后立即回落到继承镜像图标
            self.cm._write_icon("emby", ICON_B, source="upload", name="custom.png")
            map_override = json.loads((docker_web_mount.STATIC_DIR / "map.json").read_text(encoding="utf-8"))
            self.assertIn("/fntools-docker/compose/emby.png", map_override["compose"]["emby"])

            code_r, _ = self.cm.handle_request("POST", "/restore", {"project": "emby"})
            self.assertEqual(code_r, 200)
            map_back = json.loads((docker_web_mount.STATIC_DIR / "map.json").read_text(encoding="utf-8"))
            self.assertIn("/docker/images/amilys_embyserver.png", map_back["compose"]["emby"])

    def test_cross_target_reuse_used_icons_and_recommend(self):
        c1 = ContainerInfo(id="a" * 64, name="Emby", image="amilys/embyserver:beta", state="running")
        self.dm._docker = lambda: type("D", (), {"list_images": staticmethod(lambda: [
            {"id": "1", "slug": "amilys_embyserver", "slugs": ["amilys_embyserver"], "primary_tag": "amilys/embyserver:beta", "tags": ["amilys/embyserver:beta"], "size": 1},
            {"id": "2", "slug": "other_app", "slugs": ["other_app"], "primary_tag": "other/app:latest", "tags": ["other/app:latest"], "size": 1},
        ])})()  # type: ignore[assignment]
        self.dm._containers = lambda **kw: [c1]  # type: ignore[assignment]

        # 先上传一次到镜像，再零下载复用到其他镜像、容器、Compose 与系统应用
        self.dm._write_icon("amilys_embyserver", ICON_A, container="Emby", source="upload", name="brand.png")
        code_img, res_img = self.dm.handle_request("POST", "/assign", {
            "slug": "other_app", "reuse_source": "docker", "reuse_name": "amilys_embyserver", "name": "brand.png",
        })
        self.assertEqual(code_img, 200, res_img)
        self.assertEqual(self.dm.icon_bytes("reuse", "other_app"), ICON_A)

        code_c, res_c = self.dm.handle_request("POST", "/container-assign", {
            "container": "Emby", "reuse_source": "docker", "reuse_name": "amilys_embyserver", "name": "brand.png",
        })
        self.assertEqual(code_c, 200, res_c)
        self.assertEqual(self.dm.icon_bytes("container", "Emby"), ICON_A)

        code_p, res_p = self.cm.handle_request("POST", "/assign", {
            "project": "emby", "reuse_source": "docker", "reuse_name": "amilys_embyserver", "name": "brand.png",
        })
        self.assertEqual(code_p, 200, res_p)
        self.assertEqual(self.cm.icon_bytes("compose", "emby"), ICON_A)

        code_a, res_a = self.am.handle_request("POST", "/assign", {
            "app": "trim.media", "reuse_source": "docker", "reuse_name": "amilys_embyserver", "name": "brand.png",
        })
        self.assertEqual(code_a, 200, res_a)
        self.assertEqual(self.am.icon_bytes("app", "trim.media"), ICON_A)

        # /used-icons 按 sha256 去重汇总
        code_u, used_body = self.dm.handle_request("GET", "/used-icons", {})
        self.assertEqual(code_u, 200)
        self.assertEqual(len(used_body["items"]), 1)
        self.assertGreaterEqual(len(used_body["items"][0]["used_in"]), 4)

        # /recommend 与 HD 中文别名匹配
        code_rec, rec_body = self.dm.handle_request("GET", "/recommend", {"q": "embyserver,amilys_embyserver", "limit": 4})
        self.assertEqual(code_rec, 200)
        self.assertTrue(rec_body["items"])
        self.assertTrue(any("emby" in i["name"] for i in rec_body["items"]))

        code_zh, zh_body = self.dm.handle_request("GET", "/library", {"q": "下载", "source": "hd", "limit": 10})
        self.assertEqual(code_zh, 200)
        self.assertGreater(zh_body["total"], 0, "HD 源应能按中文别名搜到下载类图标")


if __name__ == "__main__":
    unittest.main(verbosity=2)
