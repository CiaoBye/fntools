"""自建 Docker 容器图标自动探测与后台自动应用单元测试。

覆盖：
  * 纯标准库 ICO -> PNG 转换（内嵌 PNG 帧、32-bit BGRA BMP 帧、24-bit BGR + AND mask）；
  * HTML <link> / <base> / manifest.json / data:image URL 解析；
  * 本机容器端口实测探测（PNG / ICO / SVG）与跨端口重定向 SSRF 防护；
  * LABEL 声明式图标（容器内 archive 读取与站内相对路径）；
  * DockerIconManager 自动发现集成：独占镜像写原生目录、共享基础镜像写容器独立图标、
    不覆盖已有外部/手动图标、主动还原后不再自动写回、/probe 与 /auto-detect 接口。
"""

from __future__ import annotations

import atexit
import http.server
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_SERVER = Path(__file__).resolve().parent.parent / "app" / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-probe-test-"))
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

from clients import container_icon_probe as probe, icon_codec  # noqa: E402
from clients.docker_api import ContainerInfo  # noqa: E402
from clients.icon_library import is_png, png_problem  # noqa: E402
from core import docker_web_mount as _docker_web  # noqa: E402
from core import store as _store  # noqa: E402
from patches import docker_icon_manager as m  # noqa: E402
from patches._icons import web_map as _web_map  # noqa: E402


def _make_png(w: int, h: int, rgba: tuple[int, int, int, int] = (200, 40, 30, 255)) -> bytes:
    pixel = bytes(rgba)
    return probe._encode_rgba_png(w, h, pixel * (w * h))


def _make_ico_with_png(png_data: bytes, w: int = 64, h: int = 64) -> bytes:
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", w % 256, h % 256, 0, 0, 1, 32, len(png_data), 6 + 16)
    return header + entry + png_data


def _make_ico_with_bmp(w: int, h: int, bpp: int = 32, *, zero_alpha: bool = False) -> bytes:
    bih = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, bpp, 0, 0, 0, 0, 0, 0)
    xor_stride = ((w * bpp + 31) // 32) * 4
    xor = bytearray(xor_stride * h)
    for y in range(h):
        for x in range(w):
            if bpp == 32:
                off = y * xor_stride + x * 4
                xor[off:off + 4] = bytes((30, 60, 220, 0 if zero_alpha else 255))
            elif bpp == 24:
                off = y * xor_stride + x * 3
                xor[off:off + 3] = bytes((30, 60, 220))
    and_stride = ((w + 31) // 32) * 4
    and_mask = bytes(and_stride * h)
    dib = bih + bytes(xor) + and_mask
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", w % 256, h % 256, 0, 0, 1, bpp, len(dib), 6 + 16)
    return header + entry + dib


class _MockWebServer:
    """轻量本地 HTTP 测试服务（绑定 127.0.0.1 随机端口）。"""

    def __init__(self, routes: dict[str, tuple[int, str, bytes, dict[str, str] | None]]):
        self.routes = routes
        self.hits: list[str] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.hits.append(self.path)
                item = outer.routes.get(self.path)
                if item is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, ctype, body, extra = item
                self.send_response(code)
                if ctype:
                    self.send_header("Content-Type", ctype)
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                pass

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class IcoAndParserTest(unittest.TestCase):
    def test_ico_with_embedded_png(self):
        png = _make_png(64, 64)
        ico = _make_ico_with_png(png, 64, 64)
        out = probe.ico_to_png(ico)
        self.assertIsNotNone(out)
        self.assertEqual(out, png)
        self.assertEqual(png_problem(out), "")

    def test_ico_with_32bit_bmp_and_zero_alpha_fallback(self):
        ico = _make_ico_with_bmp(16, 16, bpp=32, zero_alpha=True)
        out = probe.ico_to_png(ico)
        self.assertIsNotNone(out)
        self.assertTrue(is_png(out))
        self.assertEqual(png_problem(out), "")
        self.assertEqual(probe._png_dimensions(out), (16, 16))

    def test_ico_with_24bit_bmp(self):
        ico = _make_ico_with_bmp(32, 32, bpp=24)
        out = probe.ico_to_png(ico)
        self.assertIsNotNone(out)
        self.assertEqual(probe._png_dimensions(out), (32, 32))

    def test_ico_rejects_corrupt_bytes(self):
        self.assertIsNone(probe.ico_to_png(b"not-an-ico"))
        self.assertIsNone(probe.ico_to_png(b"\x00\x00\x01\x00\x01\x00"))

    def test_malformed_inline_base64_is_ignored(self):
        for payload in ("a", "aGk", "%E4%B8%AD"):
            with self.subTest(payload=payload):
                self.assertIsNone(probe._decode_data_url(f"data:image/png;base64,{payload}"))
        self.assertEqual(probe._decode_data_url("data:image/png;base64,aGk="),
                         (b"hi", "image/png"))

    def test_parse_html_icons_and_manifest(self):
        html = """<!doctype html>
        <html><head>
          <base href="/app/">
          <link rel="apple-touch-icon" sizes="180x180" href="icons/apple.png">
          <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%3E%3C/svg%3E">
          <link rel="manifest" href="site.webmanifest">
        </head><body></body></html>"""
        icons, manifests = probe.parse_html_icons(html, "http://127.0.0.1:8585/")
        self.assertEqual(len(icons), 2)
        self.assertEqual(icons[0]["url"], "http://127.0.0.1:8585/app/icons/apple.png")
        self.assertEqual(icons[0]["origin"], "apple-touch-icon")
        self.assertTrue(icons[1]["url"].startswith("data:image/svg+xml"))
        self.assertEqual(manifests, ["http://127.0.0.1:8585/app/site.webmanifest"])


class BoundedDecoderTest(unittest.TestCase):
    def test_roundtrip_has_no_preexec_callback(self):
        with mock.patch.object(icon_codec.subprocess, "Popen", wraps=icon_codec.subprocess.Popen) as popen:
            result = icon_codec._run_bounded_subprocess(
                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
                b"decoder input",
            )
        self.assertEqual(result, b"decoder input")
        self.assertNotIn("preexec_fn", popen.call_args.kwargs)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux decoder resource limits")
    def test_decoder_inherits_resource_limits_after_exec(self):
        script = (
            "import json, resource; "
            "print(json.dumps([resource.getrlimit(k) for k in "
            "(resource.RLIMIT_CPU, resource.RLIMIT_AS, resource.RLIMIT_FSIZE)]))"
        )
        result = icon_codec._run_bounded_subprocess([sys.executable, "-c", script], b"")
        self.assertIsNotNone(result)
        for (soft, hard), ceiling in zip(
            json.loads(result), (6, icon_codec.SUBPROCESS_MEM_LIMIT_BYTES, icon_codec.MAX_ICON_BYTES)
        ):
            self.assertEqual(soft, hard)
            self.assertLessEqual(hard, ceiling)


class LocalWebProbeTest(unittest.TestCase):
    def test_probe_prefers_high_res_png_from_html_and_manifest(self):
        png_192 = _make_png(192, 192, (160, 50, 20, 255))
        ico_16 = _make_ico_with_bmp(16, 16, bpp=32)
        manifest = json.dumps({
            "icons": [{"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png"}]
        }).encode("utf-8")
        html = b'<html><head><link rel="manifest" href="/manifest.json"><link rel="icon" href="/favicon.ico"></head></html>'
        srv = _MockWebServer({
            "/": (200, "text/html; charset=utf-8", html, None),
            "/manifest.json": (200, "application/manifest+json", manifest, None),
            "/assets/icon-192.png": (200, "image/png", png_192, None),
            "/favicon.ico": (200, "image/x-icon", ico_16, None),
        })
        try:
            c = ContainerInfo(
                id="aaa111222333",
                name="autolist",
                image="autolist:latest",
                state="running",
                ports=[{"ip": "0.0.0.0", "private_port": 8585, "public_port": srv.port, "type": "tcp"}],
            )
            best = probe.probe_best_png(c)
            self.assertIsNotNone(best)
            self.assertEqual(best.png_data, png_192)
            self.assertEqual(best.origin, "manifest")
        finally:
            srv.close()

    def test_probe_converts_fallback_ico_to_png(self):
        ico_32 = _make_ico_with_bmp(32, 32, bpp=24)
        srv = _MockWebServer({
            "/": (200, "text/html", b"<html><head><title>Storycast</title></head></html>", None),
            "/favicon.ico": (200, "image/x-icon", ico_32, None),
        })
        try:
            c = ContainerInfo(
                id="bbb111222333",
                name="storycast",
                image="storycast:latest",
                state="running",
                ports=[{"ip": "0.0.0.0", "private_port": 8080, "public_port": srv.port, "type": "tcp"}],
            )
            best = probe.probe_best_png(c)
            self.assertIsNotNone(best)
            self.assertIsNotNone(best.png_data)
            self.assertEqual(probe._png_dimensions(best.png_data), (32, 32))
        finally:
            srv.close()

    def test_probe_svg_only_returns_preview_when_no_rasterizer(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="#c33"/></svg>'
        srv = _MockWebServer({
            "/": (200, "text/html", b'<html><head><link rel="icon" type="image/svg+xml" href="/logo.svg"></head></html>', None),
            "/logo.svg": (200, "image/svg+xml", svg, None),
        })
        try:
            c = ContainerInfo(
                id="ccc111222333",
                name="vite-app",
                image="vite-app:latest",
                state="running",
                ports=[{"ip": "0.0.0.0", "private_port": 3000, "public_port": srv.port, "type": "tcp"}],
            )
            with mock.patch.object(probe, "svg_to_png", return_value=None):
                self.assertIsNone(probe.probe_best_png(c))
                cands = probe.probe_container_icons(c, png_only=False)
                self.assertEqual(len(cands), 1)
                preview = cands[0].to_preview_dict()
                self.assertFalse(preview["ready_png"])
                self.assertEqual(preview["mime"], "image/svg+xml")
                self.assertTrue(preview["data_url"].startswith("data:image/svg+xml;base64,"))
        finally:
            srv.close()

    def test_container_fs_fallback_reads_icon_when_http_401(self):
        png = _make_png(128, 128, (255, 210, 28, 255))
        srv = _MockWebServer({
            "/": (401, "text/plain", b"Unauthorized", {"WWW-Authenticate": 'Basic realm="App"'}),
        })
        fake_docker = mock.MagicMock()
        fake_docker.inspect_container.return_value = {"Config": {"WorkingDir": "/app"}}
        fake_docker.read_container_file.side_effect = (
            lambda cid, path, **kw: png if path == "/app/public/icon.png" else None
        )
        try:
            c = ContainerInfo(
                id="auth111222333",
                name="Huangguo",
                image="huangguo-dl-fnos:latest",
                state="running",
                ports=[{"ip": "0.0.0.0", "private_port": 8080, "public_port": srv.port, "type": "tcp"}],
            )
            best = probe.probe_best_png(c, fake_docker)
            self.assertIsNotNone(best)
            self.assertEqual(best.origin, "container-fs")
            self.assertEqual(best.source_url, "container:/app/public/icon.png")
            self.assertEqual(best.png_data, png)
        finally:
            srv.close()

    def test_svg_sanitizer_rejects_xxe_doctype(self):
        bad_svg = b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg>&xxe;</svg>'
        self.assertIsNone(probe._sanitize_svg(bad_svg))
        self.assertIsNone(probe.svg_to_png(bad_svg))
        ext_svg = b'<svg xmlns="http://www.w3.org/2000/svg"><image href="http://127.0.0.1/a.png"/></svg>'
        cleaned = probe._sanitize_svg(ext_svg)
        self.assertIsNotNone(cleaned)
        self.assertNotIn(b"http://127.0.0.1", cleaned)

    def test_blocks_cross_port_redirect_ssrf(self):
        secret_png = _make_png(64, 64, (10, 200, 10, 255))
        other_srv = _MockWebServer({
            "/secret.png": (200, "image/png", secret_png, None),
        })
        app_srv = _MockWebServer({
            "/": (200, "text/html", b'<html><head><link rel="icon" href="/evil.png"></head></html>', None),
            "/evil.png": (302, "", b"", {"Location": f"http://127.0.0.1:{other_srv.port}/secret.png"}),
        })
        try:
            c = ContainerInfo(
                id="ddd111222333",
                name="evil-app",
                image="evil:latest",
                state="running",
                ports=[{"ip": "0.0.0.0", "private_port": 80, "public_port": app_srv.port, "type": "tcp"}],
            )
            self.assertIsNone(probe.probe_best_png(c))
            self.assertEqual(other_srv.hits, [])
        finally:
            app_srv.close()
            other_srv.close()

    def test_label_reads_container_file_even_when_stopped(self):
        png = _make_png(48, 48)
        fake_docker = mock.MagicMock()
        fake_docker.read_container_file.return_value = png
        c = ContainerInfo(
            id="eee111222333",
            name="stopped-app",
            image="stopped-app:latest",
            state="exited",
            labels={"fntools.icon": "/app/public/icon.png"},
        )
        best = probe.probe_best_png(c, fake_docker)
        self.assertIsNotNone(best)
        self.assertEqual(best.origin, "label")
        self.assertEqual(best.png_data, png)
        fake_docker.read_container_file.assert_called_once_with("eee111222333", "/app/public/icon.png", max_bytes=probe.MAX_ICON_BYTES)


class AutoDetectManagerIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="fntools-autodetect-"))
        self.icons_dir = self.root / "dockermgr-images"
        self.icons_dir.mkdir(parents=True, exist_ok=True)
        self.static_dir = self.icons_dir / "fntools-docker"
        self.patcher_icons = mock.patch.object(m, "FNOS_ICONS_DIR", self.icons_dir)
        self.patcher_static = mock.patch.object(_docker_web, "STATIC_DIR", self.static_dir)
        self.patcher_mount = mock.patch.object(_docker_web, "sync_docker_web_mount", return_value={"mounted": False})
        self.patcher_icons.start()
        self.patcher_static.start()
        self.patcher_mount.start()
        m.DockerIconManager._probe_cooldown.clear()
        _store.set_patch_state(
            m.PATCH_ID,
            enabled=True,
            assignments={},
            container_assignments={},
            fallback_image_assignments={},
            auto_skipped_slugs={},
            auto_skipped_containers={},
        )
        self.mgr = m.DockerIconManager()

    def tearDown(self):
        self.patcher_mount.stop()
        self.patcher_static.stop()
        self.patcher_icons.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_default_config_enables_auto_detect(self):
        self.assertTrue(_store.CONFIG.defaults.get("docker_auto_detect_icons"))
        self.assertTrue(self.mgr._auto_detect_enabled())

    def test_exclusive_image_auto_applies_and_restore_marks_skipped(self):
        png = _make_png(128, 128, (180, 30, 30, 255))
        srv = _MockWebServer({
            "/": (200, "text/html", b'<html><head><link rel="apple-touch-icon" href="/icon.png"></head></html>', None),
            "/icon.png": (200, "image/png", png, None),
        })
        c = ContainerInfo(
            id="auto111222333",
            name="autolist",
            image="myrepo/autolist:latest",
            state="running",
            ports=[{"ip": "0.0.0.0", "private_port": 8585, "public_port": srv.port, "type": "tcp"}],
        )
        fake_docker = mock.MagicMock()
        fake_docker.list_containers.return_value = [c]
        fake_docker.list_images.return_value = [{"id": "img1", "tags": ["myrepo/autolist:latest"], "primary_tag": "myrepo/autolist:latest", "slug": "myrepo_autolist", "slugs": ["myrepo_autolist"], "size": 1}]
        try:
            with mock.patch.object(m.DockerIconManager, "_docker", return_value=fake_docker):
                res = self.mgr.auto_detect_once()
                self.assertEqual(res["applied"], 1)
                self.assertEqual(res["items"][0]["target"], "image")
                target_file = self.icons_dir / "myrepo_autolist.png"
                self.assertTrue(target_file.is_file())
                self.assertEqual(target_file.read_bytes(), png)
                self.assertEqual(self.mgr.icon_bytes("auto-apple-touch-icon", "myrepo_autolist"), png)

                code, _ = self.mgr.handle_request("POST", "/restore", {"slug": "myrepo_autolist"})
                self.assertEqual(code, 200)
                self.assertFalse(target_file.exists())
                res2 = self.mgr.auto_detect_once(force=True)
                self.assertEqual(res2["applied"], 0)
                self.assertEqual(res2["items"][0]["status"], "skipped")
                self.assertFalse(target_file.exists())
        finally:
            srv.close()

    def test_does_not_overwrite_existing_external_icon(self):
        external_png = _make_png(64, 64, (10, 10, 200, 255))
        web_png = _make_png(64, 64, (200, 10, 10, 255))
        (self.icons_dir / "storycast.png").write_bytes(external_png)
        srv = _MockWebServer({
            "/": (200, "text/html", b'<html><head><link rel="icon" href="/icon.png"></head></html>', None),
            "/icon.png": (200, "image/png", web_png, None),
        })
        c = ContainerInfo(
            id="ext111222333",
            name="storycast",
            image="storycast:latest",
            state="running",
            ports=[{"ip": "0.0.0.0", "private_port": 8080, "public_port": srv.port, "type": "tcp"}],
        )
        fake_docker = mock.MagicMock()
        fake_docker.list_containers.return_value = [c]
        try:
            with mock.patch.object(m.DockerIconManager, "_docker", return_value=fake_docker):
                res = self.mgr.auto_detect_once()
                self.assertEqual(res["applied"], 0)
                self.assertEqual((self.icons_dir / "storycast.png").read_bytes(), external_png)
        finally:
            srv.close()

    def test_shared_base_image_writes_per_container_icons(self):
        png_a = _make_png(64, 64, (200, 20, 20, 255))
        png_b = _make_png(64, 64, (20, 180, 40, 255))
        srv_a = _MockWebServer({
            "/": (200, "text/html", b'<html><head><link rel="icon" href="/a.png"></head></html>', None),
            "/a.png": (200, "image/png", png_a, None),
        })
        srv_b = _MockWebServer({
            "/": (200, "text/html", b'<html><head><link rel="icon" href="/b.png"></head></html>', None),
            "/b.png": (200, "image/png", png_b, None),
        })
        c_a = ContainerInfo(
            id="shrA111222333",
            name="svc-a",
            image="python:3.11-slim",
            state="running",
            ports=[{"ip": "0.0.0.0", "private_port": 8000, "public_port": srv_a.port, "type": "tcp"}],
        )
        c_b = ContainerInfo(
            id="shrB111222333",
            name="svc-b",
            image="python:3.11-slim",
            state="running",
            ports=[{"ip": "0.0.0.0", "private_port": 8000, "public_port": srv_b.port, "type": "tcp"}],
        )
        fake_docker = mock.MagicMock()
        fake_docker.list_containers.return_value = [c_a, c_b]
        try:
            with mock.patch.object(m.DockerIconManager, "_docker", return_value=fake_docker):
                code, res = self.mgr.handle_request("POST", "/auto-detect", {"force": True})
                self.assertEqual(code, 200)
                self.assertEqual(res["applied"], 2)
                self.assertTrue(all(i["target"] == "container" for i in res["items"]))
                self.assertFalse((self.icons_dir / "python.png").exists())
                ca = self.mgr._container_assignments()
                self.assertIn("svc-a", ca)
                self.assertIn("svc-b", ca)
                self.assertEqual(self.mgr.icon_bytes("container", ca["svc-a"]["stem"]), png_a)
                self.assertEqual(self.mgr.icon_bytes("container", ca["svc-b"]["stem"]), png_b)

                pcode, pres = self.mgr.handle_request("POST", "/probe", {"container": "svc-a"})
                self.assertEqual(pcode, 200)
                self.assertGreaterEqual(pres["count"], 1)
                self.assertTrue(pres["candidates"][0]["ready_png"])
        finally:
            srv_a.close()
            srv_b.close()

    def test_auto_detect_returns_svg_in_convertible_list(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="14" fill="#36f"/></svg>'
        srv = _MockWebServer({
            "/": (200, "text/html", b'<html><head><link rel="icon" type="image/svg+xml" href="/favicon.svg"></head></html>', None),
            "/favicon.svg": (200, "image/svg+xml", svg, None),
        })
        c = ContainerInfo(
            id="svg111222333",
            name="cratelist",
            image="cratelist:local",
            state="running",
            ports=[{"ip": "0.0.0.0", "private_port": 8686, "public_port": srv.port, "type": "tcp"}],
        )
        fake_docker = mock.MagicMock()
        fake_docker.list_containers.return_value = [c]
        try:
            with mock.patch.object(m.DockerIconManager, "_docker", return_value=fake_docker), \
                    mock.patch.object(probe, "svg_to_png", return_value=None):
                code, res = self.mgr.handle_request("POST", "/auto-detect", {"force": True, "include_convertible": True})
                self.assertEqual(code, 200)
                self.assertEqual(res["applied"], 0)
                self.assertEqual(len(res["convertible"]), 1)
                conv = res["convertible"][0]
                self.assertEqual(conv["slug"], "cratelist")
                self.assertEqual(conv["target"], "image")
                self.assertTrue(conv["data_url"].startswith("data:image/svg+xml;base64,"))
        finally:
            srv.close()


class ExpandedIconSourcesAndComposeYamlTest(unittest.TestCase):
    def test_selfhst_source_and_expanded_aliases_loaded(self):
        from clients.icon_library import IconLibrary
        lib = IconLibrary(_TMP / "cache-exp", m.LIBRARY_INDEX)
        self.assertIn("selfhst", lib.sources())
        self.assertGreater(len(lib.names("selfhst")), 7000)
        self.assertGreater(len(lib.names("dash")), 4500)
        self.assertGreater(len(lib.index().get("aliases") or {}), 350)
        urls = lib.url_candidates("selfhst", lib.names("selfhst")[0])
        self.assertTrue(any("selfhst/icons" in u for u in urls))
        res = lib.search("飞牛", source="selfhst", limit=10)
        self.assertGreaterEqual(res["total"], 1)

    def test_local_source_listing_search_and_overlay_merge(self):
        from clients.icon_library import IconLibrary
        root = Path(tempfile.mkdtemp(prefix="fntools-local-ov-"))
        try:
            local_dir = root / "icons-local"
            local_dir.mkdir()
            png = _make_png(64, 64, (40, 120, 220, 255))
            (local_dir / "my-custom-app.png").write_bytes(png)
            overlay = root / "overlay.json"
            overlay.write_text(json.dumps({
                "version": 2,
                "updated_at": 1795700000,
                "selfhst": ["brand-new-2026-app"],
            }), encoding="utf-8")

            lib = IconLibrary(root / "cache", m.LIBRARY_INDEX, local_dir=local_dir, overlay_index_path=overlay)
            self.assertIn("my-custom-app", lib.names("local"))
            s_local = lib.search("custom", source="local")
            self.assertEqual(s_local["total"], 1)
            self.assertTrue(s_local["items"][0]["cached"])
            self.assertEqual(lib.ensure_cached("local", "my-custom-app").read_bytes(), png)
            self.assertTrue(lib.has_name("selfhst", "brand-new-2026-app"))
            self.assertEqual(lib.index_updated_at(), 1795700000)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_compose_yaml_inherits_image_icon_without_running_containers(self):
        root = Path(tempfile.mkdtemp(prefix="fntools-compose-yaml-"))
        try:
            icons_dir = root / "dockermgr-images"
            icons_dir.mkdir()
            proj_dir = root / "plex-proj"
            proj_dir.mkdir()
            (proj_dir / "docker-compose.yml").write_text(
                "services:\n  plex:\n    image: lscr.io/linuxserver/plex:${TAG:-latest}\n",
                encoding="utf-8",
            )
            png = _make_png(64, 64, (230, 160, 20, 255))
            (icons_dir / "lscr.io_linuxserver_plex.png").write_bytes(png)

            _store.set_patch_state(
                m.PATCH_ID,
                enabled=True,
                assignments={"lscr.io_linuxserver_plex": {"source": "hd", "name": "plex-1", "at": 12345}},
            )
            with mock.patch.object(m, "FNOS_ICONS_DIR", icons_dir):
                resolved = _web_map.resolve_compose_inherited(
                    projects=[{"name": "plex", "raw_name": "plex", "folder": str(proj_dir)}],
                    containers=[],
                )
            self.assertIn("plex", resolved)
            self.assertEqual(resolved["plex"]["slug"], "lscr.io_linuxserver_plex")
            self.assertEqual(resolved["plex"]["image"], "lscr.io/linuxserver/plex:latest")
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
