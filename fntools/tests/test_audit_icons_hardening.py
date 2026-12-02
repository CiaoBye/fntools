"""审计（2026-10-25）图标模块问题的回归测试。

覆盖：缩略图来源分派、只下载索引内名字与负缓存、本地目录安全、PNG 结构校验、
系统应用图标的启用检查与 appid 校验、容器 slug 白名单、被系统覆盖检测与重新应用、
放弃记录、dry-run 不落盘、Compose loader 端口更新与卡片匹配、索引缓存。
全部在临时目录上运行，不触碰真实 /usr/trim 路径，也不联网。
"""

from __future__ import annotations

import json
import atexit
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import zlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

_SERVER = Path(__file__).resolve().parents[1] / "app" / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))
_IMPORT_ROOT = Path(tempfile.mkdtemp(prefix="fntools-audit-icons-import-"))
atexit.register(shutil.rmtree, _IMPORT_ROOT, ignore_errors=True)
os.environ.setdefault("TRIM_PKGVAR", str(_IMPORT_ROOT / "var"))

from clients import docker_api, icon_library  # noqa: E402
from clients.docker_api import ContainerInfo, DockerUnavailable  # noqa: E402
from clients.icon_library import IconLibrary, IconLibraryError, png_problem  # noqa: E402
from core import backup, docker_web_mount, env, store  # noqa: E402
from core import patch as _patch  # noqa: E402
from patches import compose_icons, docker_icon_manager, fnos_app_icons  # noqa: E402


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


def make_png(tag: bytes = b"x", width: int = 1, height: int = 1) -> bytes:
    """结构完整的 PNG（像素数据只为凑结构，不要求能解码出声明的尺寸）。"""
    return (PNG_MAGIC + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + _chunk(b"tEXt", b"tag\x00" + tag)
            + _chunk(b"IDAT", zlib.compress(b"\x00" * 5))
            + _chunk(b"IEND", b""))


ICON_A = make_png(b"a")
ICON_B = make_png(b"b")
OFFICIAL = make_png(b"official")


class DockerEventStreamTests(unittest.TestCase):
    def test_chunk_header_survives_idle_poll_and_stream_stops_without_eof(self):
        stop = threading.Event()
        idle = threading.Event()
        delivered = threading.Event()
        seen = []
        errors = []
        read_timeout = 0.03
        poller = docker_api.select.poll()

        def observe_idle(timeout):
            ready = poller.poll(timeout)
            if not ready:
                idle.set()
            return ready

        def connect(conn):
            client.settimeout(conn.timeout)
            conn.sock = client

        def consume():
            try:
                for event in docker_api.DockerClient().iter_container_start_events(
                    stop, read_timeout=read_timeout,
                ):
                    seen.append(event)
                    delivered.set()
            except Exception as exc:
                errors.append(exc)

        client, daemon = socket.socketpair()
        event = {"id": "new-container"}
        payload = json.dumps(event).encode() + b"\n"
        chunk = f"{len(payload):x}\r\n".encode() + payload + b"\r\n"
        with client, daemon, \
                patch.object(docker_api._UnixHTTPConnection, "connect", connect), \
                patch.object(docker_api.select, "poll",
                             return_value=MagicMock(register=poller.register,
                                                    poll=observe_idle)):
            daemon.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                           b"Connection: close\r\n\r\n" + chunk[:1])
            worker = threading.Thread(target=consume, daemon=True)
            worker.start()
            try:
                self.assertTrue(idle.wait(1), "事件连接应在半个 chunk 头后空闲轮询")
                daemon.sendall(chunk[1:])
                self.assertTrue(delivered.wait(1), "空闲后应继续收到同一连接上的事件")
            finally:
                stop.set()
                worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(seen, [event])
            self.assertEqual(errors, [])
            self.assertEqual(client.fileno(), -1)


class _Isolated(unittest.TestCase):
    """把数据目录、状态文件、备份目录与系统图标目录都指到临时目录。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fntools-audit-icons-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        runtime = self.root / "runtime"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.fake_bm = _FakeBindMount()
        docker_html = self.root / "www" / "index.html"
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
        # 负缓存是进程级的，用例之间要隔离
        with icon_library._FAILED_LOCK:
            icon_library._FAILED.clear()


# ---- 3. PNG 结构校验 ----------------------------------------------------------
class PngValidationTest(unittest.TestCase):
    def test_valid_png_passes(self):
        self.assertEqual(png_problem(ICON_A), "")
        self.assertTrue(icon_library.is_png(ICON_A))

    def test_header_only_and_truncated_rejected(self):
        self.assertTrue(png_problem(PNG_MAGIC + b"garbage"))
        self.assertTrue(png_problem(ICON_A[:-6]), "缺 IEND 的截断文件必须拒绝")
        self.assertTrue(png_problem(b"GIF89a"))

    def test_trailing_data_rejected(self):
        self.assertIn("IEND", png_problem(ICON_A + b"<script>"))

    def test_dimension_limit(self):
        self.assertEqual(png_problem(make_png(width=2048, height=2048)), "")
        self.assertIn("超过上限", png_problem(make_png(width=20000, height=1)))
        self.assertIn("超过上限", png_problem(make_png(width=1, height=4096)))
        self.assertTrue(png_problem(make_png(width=0, height=1)))

    def test_bad_crc_rejected(self):
        broken = bytearray(ICON_A)
        broken[20] ^= 0xFF          # IHDR 宽度字段被篡改，CRC 对不上
        self.assertIn("校验", png_problem(bytes(broken)))


# ---- 2 / 12. 图标库：只下载索引内名字、负缓存、本地目录安全、索引缓存 ------------
class IconLibraryAuditTest(_Isolated):
    def setUp(self):
        super().setUp()
        self.local = self.root / "local"
        self.local.mkdir()
        self.lib = IconLibrary(self.root / "cache", docker_icon_manager.LIBRARY_INDEX,
                               local_dir=self.local)

    def test_unknown_name_never_hits_network(self):
        with patch.object(IconLibrary, "_open", side_effect=AssertionError("不应联网")):
            with self.assertRaises(IconLibraryError):
                self.lib.ensure_cached("hd", "definitely-not-in-index-xyz")
            with self.assertRaises(IconLibraryError):
                self.lib.url_candidates("hd", "definitely-not-in-index-xyz")
            # 未知源不再悄悄回退到 dash
            with self.assertRaises(IconLibraryError):
                self.lib.url_candidates("compose", "emby")
        self.assertFalse((self.root / "cache").exists(), "无效请求不应落盘")

    def test_failed_download_is_negatively_cached(self):
        name = self.lib.names("hd")[0]
        opener = MagicMock(side_effect=urllib.error.URLError("offline"))
        with patch.object(IconLibrary, "_open", opener):
            with self.assertRaises(IconLibraryError):
                self.lib.ensure_cached("hd", name)
            first_calls = opener.call_count
            self.assertGreaterEqual(first_calls, 1)
            with self.assertRaises(IconLibraryError) as ctx:
                self.lib.ensure_cached("hd", name)
        self.assertEqual(opener.call_count, first_calls, "负缓存期内不应再次联网")
        self.assertIn("稍后", str(ctx.exception))

    def test_corrupt_cache_file_is_redownloaded(self):
        name = self.lib.names("hd")[0]
        target = self.lib.cache_path("hd", name)
        target.parent.mkdir(parents=True)
        target.write_bytes(PNG_MAGIC + b"broken")
        with patch.object(IconLibrary, "download", return_value=ICON_A) as dl:
            path = self.lib.ensure_cached("hd", name)
        dl.assert_called_once()
        self.assertEqual(path.read_bytes(), ICON_A)

    def test_local_dir_rejects_invalid_png_and_symlink_escape(self):
        name = self.lib.names("hd")[0]
        (self.local / f"{name}.png").write_bytes(PNG_MAGIC + b"not-really")
        self.assertIsNone(self.lib.local_path(name), "只有头的伪 PNG 不应被返回")

        outside = self.root / "outside.png"
        outside.write_bytes(ICON_A)
        (self.local / f"{name}.png").unlink()
        (self.local / f"{name}.png").symlink_to(outside)
        self.assertIsNone(self.lib.local_path(name), "符号链接不能把读取引到目录外")

        (self.local / f"{name}.png").unlink()
        (self.local / f"{name}.png").write_bytes(ICON_A)
        self.assertEqual(self.lib.local_path(name), self.local / f"{name}.png")
        self.assertIsNone(self.lib.local_path("../outside"))

    def test_local_dir_only_serves_index_names(self):
        (self.local / "private-file.png").write_bytes(ICON_A)
        with self.assertRaises(IconLibraryError):
            self.lib.ensure_cached("hd", "private-file")

    def test_index_parsed_once_per_mtime(self):
        index = self.root / "index.json"
        index.write_text(json.dumps({"sources": {"hd": {"repo": "a/b"}}, "hd": ["one"]}),
                         encoding="utf-8")
        a = IconLibrary(self.root / "c1", index)
        b = IconLibrary(self.root / "c2", index)
        self.assertIs(a.index(), b.index(), "同一 mtime 下应复用解析结果")
        self.assertTrue(a.has_name("hd", "one"))
        index.write_text(json.dumps({"sources": {"hd": {"repo": "a/b"}}, "hd": ["one", "two"]}),
                         encoding="utf-8")
        st = index.stat()
        os.utime(index, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
        self.assertTrue(b.has_name("hd", "two"), "文件变化后应重新解析")


# ---- 1 / 6 / 7 / 8 / 9 / 10. 容器图标 -----------------------------------------
class _FakeDocker:
    def __init__(self, slugs):
        self.slugs = slugs

    def list_images(self):
        return [{"id": s[:12], "tags": [f"{s}:latest"], "primary_tag": f"{s}:latest",
                 "slug": s, "size": 1} for s in self.slugs]


class DockerIconAuditTest(_Isolated):
    def setUp(self):
        super().setUp()
        self.icons = docker_icon_manager.FNOS_ICONS_DIR
        self.icons.mkdir()
        self.p = docker_icon_manager.DockerIconManager()
        store.set_patch_state(docker_icon_manager.PATCH_ID, assignments={}, enabled=True)
        self.fake = _FakeDocker(["demo"])
        self.p._docker = lambda: self.fake  # type: ignore[assignment]
        self.p._containers = lambda **kw: [  # type: ignore[assignment]
            ContainerInfo(id="c" * 64, name="web", image="webimg:1")]

    def _assign(self, slug, data=ICON_A):
        import base64
        return self.p.handle_request("POST", "/assign", {
            "slug": slug, "container": slug,
            "image_base64": base64.b64encode(data).decode()})

    def test_icon_bytes_unknown_source_returns_none(self):
        with patch.object(IconLibrary, "ensure_cached",
                          side_effect=AssertionError("不应查图标库")):
            self.assertIsNone(self.p.icon_bytes("compose", "emby"))
            self.assertIsNone(self.p.icon_bytes("app", "trim.docker"))

    def test_slug_must_belong_to_local_images_or_containers(self):
        code, body = self._assign("random-file")
        self.assertEqual(code, 400, body)
        self.assertFalse((self.icons / "random-file.png").exists())
        self.assertEqual(self._assign("demo")[0], 200)
        self.assertEqual(self._assign("webimg")[0], 200, "容器使用的镜像 slug 也应允许")

    def test_slug_rejected_when_docker_unavailable(self):
        def boom():
            raise DockerUnavailable("socket missing")
        self.p._docker = boom  # type: ignore[assignment]
        code, body = self._assign("demo")
        self.assertEqual(code, 503)
        self.assertIn("拒绝写入", body["error"])
        self.assertFalse((self.icons / "demo.png").exists())

    def test_non_png_upload_rejected(self):
        code, _ = self._assign("demo", PNG_MAGIC + b"fake")
        self.assertEqual(code, 400)
        self.assertFalse((self.icons / "demo.png").exists())

    def test_assign_message_mentions_browser_cache(self):
        code, body = self._assign("demo")
        self.assertEqual(code, 200)
        self.assertIn("Ctrl+F5", body["message"])
        self.assertIn("1 小时", body["message"])

    def test_overridden_detected_and_reapply_restores_icon(self):
        target = self.icons / "demo.png"
        target.write_bytes(OFFICIAL)
        self._assign("demo", ICON_A)
        _, data = self.p._api_images()
        self.assertFalse(data["images"][0]["icon"]["overridden"])

        target.write_bytes(make_png(b"upgraded-official"))     # 系统升级盖回官方图标
        _, data = self.p._api_images()
        icon = data["images"][0]["icon"]
        self.assertTrue(icon["assigned"])
        self.assertTrue(icon["overridden"])
        sock = self.root / "docker.sock"
        sock.touch()
        with patch.object(docker_icon_manager, "DOCKER_SOCKET", sock):
            status = self.p.check(_patch.build_ctx(self.p, with_backup=False))
        self.assertEqual(status.details["overridden"], 1)
        self.assertIn("重新应用", status.message)

        code, res = self.p.handle_request("POST", "/reapply", {"slug": "demo"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["reapplied"], 1, res)
        self.assertEqual(target.read_bytes(), ICON_A)
        _, data = self.p._api_images()
        self.assertFalse(data["images"][0]["icon"]["overridden"])
        # 还原应回到升级后的新官方图标，而不是旧版本
        self.p._restore_slugs(["demo"])
        self.assertEqual(target.read_bytes(), make_png(b"upgraded-official"))

    def test_reapply_skips_intact_icon(self):
        self._assign("demo")
        code, res = self.p.handle_request("POST", "/reapply", {"slug": "demo"})
        self.assertEqual(code, 200)
        self.assertEqual(res["results"][0]["status"], "skipped")

    def test_forget_drops_record_but_keeps_file(self):
        target = self.icons / "demo.png"
        target.write_bytes(OFFICIAL)
        self._assign("demo", ICON_A)
        backup_id = self.p._assignments()["demo"]["backup_id"]
        target.write_bytes(ICON_B)                       # 外部改动：还原会跳过
        self.assertEqual(self.p._restore_slugs(["demo"])["results"][0]["status"], "skipped")

        code, res = self.p.handle_request("POST", "/forget", {"slug": "demo"})
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "forgotten")
        self.assertNotIn("demo", self.p._assignments())
        self.assertEqual(target.read_bytes(), ICON_B, "放弃记录不能动文件")
        rec = backup.find_record(backup_id)
        self.assertTrue(rec.reverted)
        self.assertIn("discarded_at", rec.meta)
        self.assertFalse(self.p._stored_path("demo").exists())
        self.assertEqual(self.p.handle_request("POST", "/forget", {})[0], 400)

    def test_dry_run_apply_and_revert_do_not_touch_disk_or_state(self):
        shutil.rmtree(self.icons)
        store.set_patch_state(docker_icon_manager.PATCH_ID, enabled=False)
        ctx = _patch.build_ctx(self.p, dry_run=True, with_backup=False)
        self.assertTrue(self.p.apply(ctx).ok)
        self.assertFalse(self.icons.exists(), "预演不应创建目录")
        self.assertFalse(store.patch_state(docker_icon_manager.PATCH_ID).get("enabled"))
        store.set_patch_state(docker_icon_manager.PATCH_ID, enabled=True)
        self.assertTrue(self.p.revert(ctx).ok)
        self.assertTrue(store.patch_state(docker_icon_manager.PATCH_ID).get("enabled"))


# ---- 4 / 5 / 8 / 10. 系统应用图标 ---------------------------------------------
class AppIconAuditTest(_Isolated):
    def setUp(self):
        super().setUp()
        self.apps_dir = fnos_app_icons.FNOS_APP_ICONS_DIR
        for appid in ("trim.docker", "trim.media"):
            (self.apps_dir / appid).mkdir(parents=True)
            (self.apps_dir / appid / "icon.png").write_bytes(OFFICIAL)
        (self.apps_dir / "no-icon-app").mkdir()
        (self.apps_dir / "icon.png").write_bytes(OFFICIAL)
        self.p = fnos_app_icons.FnosAppIcons()
        store.set_patch_state(fnos_app_icons.PATCH_ID, assignments={}, enabled=True)

    def _assign(self, appid, data=ICON_A):
        import base64
        return self.p.handle_request("POST", "/assign", {
            "app": appid, "image_base64": base64.b64encode(data).decode()})

    def test_assign_requires_enabled_but_restore_does_not(self):
        self.assertEqual(self._assign("trim.docker")[0], 200)
        self.assertTrue(self.fake_bm.is_mounted(self.apps_dir / "trim.docker" / "icon.png"))
        store.set_patch_state(fnos_app_icons.PATCH_ID, enabled=False)
        code, body = self._assign("trim.media")
        self.assertEqual(code, 409)
        self.assertIn("未开启", body["error"])
        self.assertFalse(self.fake_bm.is_mounted(self.apps_dir / "trim.media" / "icon.png"))
        # 停用后仍能清理残留：解除只读挂载并恢复原图
        code, res = self.p.handle_request("POST", "/restore", {"app": "trim.docker"})
        self.assertEqual(code, 200)
        self.assertEqual(res["restored"], 1)
        self.assertFalse(self.fake_bm.is_mounted(self.apps_dir / "trim.docker" / "icon.png"))
        self.assertEqual((self.apps_dir / "trim.docker" / "icon.png").read_bytes(), OFFICIAL)

    def test_appid_dot_and_unknown_rejected(self):
        for bad in (".", "._icon", ".hidden"):
            self.assertEqual(fnos_app_icons._safe_appid(bad), "", bad)
            self.assertEqual(self._assign(bad)[0], 400, bad)
        self.assertEqual((self.apps_dir / "icon.png").read_bytes(), OFFICIAL,
                         "不能写到图标根目录下的 icon.png")
        self.assertEqual(self._assign("no-icon-app")[0], 400, "不在应用清单里的目录不可写")
        self.assertIsNone(self.p.icon_bytes("app", "no-icon-app"))

    def test_non_png_rejected(self):
        self.assertEqual(self._assign("trim.docker", PNG_MAGIC + b"x")[0], 400)

    def test_forget_keeps_file(self):
        self._assign("trim.docker")
        target = self.apps_dir / "trim.docker" / "icon.png"
        stored = self.p._stored_path("trim.docker")
        target.write_bytes(ICON_B)
        store.set_patch_state(fnos_app_icons.PATCH_ID, enabled=False)
        code, res = self.p.handle_request("POST", "/forget", {"app": "trim.docker"})
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "forgotten")
        self.assertNotIn("trim.docker", self.p._assignments())
        self.assertFalse(self.fake_bm.is_mounted(target))
        self.assertEqual(target.read_bytes(), ICON_B)
        self.assertFalse(stored.exists())

    def test_dry_run_does_not_change_state(self):
        store.set_patch_state(fnos_app_icons.PATCH_ID, enabled=False)
        ctx = _patch.build_ctx(self.p, dry_run=True, with_backup=False)
        self.assertTrue(self.p.apply(ctx).ok)
        self.assertFalse(store.patch_state(fnos_app_icons.PATCH_ID).get("enabled"))


# ---- 10 / 11. Compose -----------------------------------------------------------
FAKE_INDEX = '<!doctype html><html><head><meta charset="utf-8"></head><body></body></html>'


class ComposeAuditTest(_Isolated):
    def setUp(self):
        super().setUp()
        index = docker_web_mount.DOCKER_HTML
        index.parent.mkdir(parents=True)
        index.write_text(FAKE_INDEX, encoding="utf-8")
        compose_icons.DOCKERMGR_CONF.write_text(
            json.dumps({"projects": [{"name": "emby"}]}), encoding="utf-8")
        self.p = compose_icons.ComposeIcons()
        store.set_patch_state(compose_icons.PATCH_ID, assignments={}, enabled=False)

    def _ctx(self, dry_run=False):
        return _patch.build_ctx(self.p, dry_run=dry_run, with_backup=True)

    def test_apply_mounts_readonly_without_touching_index_file(self):
        index = docker_web_mount.DOCKER_HTML
        self.assertTrue(self.p.apply(self._ctx()).ok)
        self.assertTrue(self.fake_bm.is_mounted(index))
        self.assertEqual(index.read_text(encoding="utf-8"), FAKE_INDEX, "底层 www 文件不可改写")
        mounted_html = self.fake_bm.mounted[str(index)].read_text(encoding="utf-8")
        self.assertIn("/docker/images/fntools-docker/patch.js", mounted_html)
        res = self.p.apply(self._ctx())
        self.assertTrue(res.ok)
        self.assertTrue(self.p.revert(self._ctx()).ok)
        self.assertFalse(self.fake_bm.is_mounted(index))

    def test_dry_run_apply_and_revert_do_not_write(self):
        index = docker_web_mount.DOCKER_HTML
        res = self.p.apply(self._ctx(dry_run=True))
        self.assertTrue(res.ok)
        self.assertTrue(res.actions)
        self.assertFalse(self.fake_bm.is_mounted(index), "预演不能建立挂载")
        self.assertEqual(index.read_text(encoding="utf-8"), FAKE_INDEX, "预演不能写 www")
        self.assertFalse(store.patch_state(compose_icons.PATCH_ID).get("enabled"))

        self.assertTrue(self.p.apply(self._ctx()).ok)
        self.assertTrue(self.fake_bm.is_mounted(index))
        self.assertTrue(self.p.revert(self._ctx(dry_run=True)).ok)
        self.assertTrue(self.fake_bm.is_mounted(index))
        self.assertTrue(store.patch_state(compose_icons.PATCH_ID).get("enabled"))

    def test_write_rejects_invalid_png(self):
        with self.assertRaises(ValueError):
            self.p._write_icon("emby", PNG_MAGIC + b"fake", source="", name="")
        self.p._write_icon("emby", ICON_A, source="upload", name="emby")


#: 极简 DOM：两张卡片放在同一个网格里，项目名一个是另一个的子串（匹配 docker_web_mount.CLIENT_PATCH_JS）
_DOM_HARNESS = r"""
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
function card(title, extra) {
  const img = new El('img', '', [], {src: '/docker/images/project-default.png'});
  const wrap = new El('div', '', [img], {class: 'relative rounded-lg'});
  const info = new El('div', '', [
    new El('span', title, [], {title}),
    new El('span', extra || '运行中', [], {}),
  ]);
  return {img, node: new El('div', '', [wrap, info])};
}
const a = card('emby'), b = card('embyserver', '包含 emby 字样的描述');
const grid = new El('div', '', [a.node, b.node]);
const body = new El('body', '', [grid]);
const sandbox = {URL, console, location: {pathname: '/docker/compose'},
  fetch: () => Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({
    images: {}, containers: {},
    compose: {
      emby: '/docker/images/fntools-docker/compose/emby.png?v=1',
      embyserver: '/docker/images/fntools-docker/compose/embyserver.png?v=1',
    }})}),
  document: {readyState: 'complete', body, querySelectorAll: s => body.querySelectorAll(s)},
  MutationObserver: function () { this.observe = () => {}; }, setInterval: () => {}};
vm.runInNewContext(SCRIPT, sandbox);
setImmediate(() => setImmediate(() => process.stdout.write(JSON.stringify({a: a.img.attrs.src, b: b.img.attrs.src}))));
"""


class ComposeScriptMatchTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行注入脚本")
    def test_title_exact_match_within_single_card(self):
        code = _DOM_HARNESS.replace("SCRIPT", json.dumps(compose_icons.CLIENT_SCRIPT))
        out = subprocess.run(["node", "-e", code], capture_output=True, text=True,
                             timeout=10, check=True)
        result = json.loads(out.stdout)
        self.assertIn("/compose/emby.png", result["a"], result)
        self.assertIn("/compose/embyserver.png", result["b"],
                      f"子串 emby 不应抢走 embyserver 卡片：{result}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
