#!/usr/bin/env python3
"""图标库、安全下载、容器图标探测、Docker API 与图标补丁综合测试。"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _helpers as H  # noqa: E402

from clients import container_icon_probe as probe, docker_api, icon_codec, icon_library as ilib, secure_download  # noqa: E402
from core import docker_web_mount, patch  # noqa: E402
from patches import compose_icons, docker_icon_manager, fnos_app_icons  # noqa: E402


class IconLibraryAndCodecTests(unittest.TestCase):
    def test_png_validation_and_library_search_match_recommend(self):
        with H.isolated_env() as root:
            png = H.make_png(16, 16)
            self.assertEqual(ilib.png_problem(png), "")
            self.assertNotEqual(ilib.png_problem(b"not-a-png"), "")
            self.assertNotEqual(ilib.png_problem(png[:-4]), "")
            self.assertNotEqual(ilib.png_problem(png + b"extra"), "")

            idx = root / "index.json"
            idx.write_text(json.dumps({
                "version": 2, "updated_at": 1000,
                "sources": {"hd": {"repo": "xushier/HD-Icons", "ref": "main", "dir": "border-radius"},
                            "dash": {"repo": "homarr-labs/dashboard-icons", "ref": "main", "dir": "png"}},
                "hd": ["qbittorrent", "qbittorrent-2", "immich", "jellyfin"],
                "dash": ["qbittorrent", "nginx", "immich"],
                "aliases": {"qbittorrent": "下载器 qBittorrent", "immich": "相册 Immich"},
            }), encoding="utf-8")
            local_dir = root / "local"
            local_dir.mkdir()
            (local_dir / "custom-app.png").write_bytes(png)
            # 软链不得被 local_names 或 read_validated_png 接受
            os.symlink(local_dir / "custom-app.png", local_dir / "evil-link.png")

            lib = ilib.IconLibrary(root / "cache", idx, local_dir=local_dir, overlay_index_path=root / "overlay.json")
            self.assertEqual(lib.local_names(), ["custom-app"])
            self.assertIsNone(ilib.read_validated_png(local_dir / "evil-link.png", roots=[local_dir]))
            self.assertEqual(lib.label_of("hd", "qbittorrent-2"), "下载器 qBittorrent #2")

            # 中英文检索与分页
            r_cn = lib.search("相册", source="all")
            self.assertEqual(r_cn["total"], 2)
            r_en = lib.search("qbit", source="hd", page=1, limit=1)
            self.assertEqual(r_en["total"], 2)
            self.assertEqual(len(r_en["items"]), 1)

            # 自动匹配与推荐
            self.assertEqual(lib.auto_match(["linuxserver/qbittorrent:latest"], source="dash"), ("dash", "qbittorrent"))
            rec = lib.recommend(["my-immich-server"], source="hd", limit=3)
            self.assertTrue(rec and rec[0]["name"] == "immich")

            # 非索引名拒绝构造 URL（防 SSRF/任意落盘）
            with self.assertRaises(ilib.IconLibraryError):
                lib.url_candidates("dash", "not-in-index")
            with self.assertRaises(ilib.IconLibraryError):
                lib.cache_path("dash", "../escape")

    def test_ico_bmp_decode_and_svg_xxe_sanitizer(self):
        ico = H.make_bmp_ico(16, 16, 32)
        self.assertEqual(icon_codec.detect_image_mime(ico), "image/x-icon")
        out_png = icon_codec.ico_to_png(ico)
        self.assertIsNotNone(out_png)
        self.assertEqual(ilib.png_problem(out_png), "")
        self.assertEqual(icon_codec._png_dimensions(out_png), (16, 16))

        # SVG 消毒：拒绝 DOCTYPE/ENTITY/XInclude 及字符实体绕过
        self.assertIsNone(icon_codec._sanitize_svg(b'<!DOCTYPE svg><svg/>'))
        self.assertIsNone(icon_codec._sanitize_svg(b'<svg><xi:include href="file:///etc/passwd"/></svg>'))
        self.assertIsNone(icon_codec._sanitize_svg(b'<svg><image href="&#104;ttps://evil.test/x.png"/></svg>'))
        safe_svg = icon_codec._sanitize_svg(b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="5"/></svg>')
        self.assertIsNotNone(safe_svg)
        stripped = icon_codec._sanitize_svg(b'<svg><image href="https://evil.test/a.png"/></svg>')
        self.assertNotIn(b"evil.test", stripped)

    def test_secure_download_ssrf_and_redirect_guards(self):
        # 协议、端口、账号密码、私网/回环/NAT64/IPv4-mapped IPv6 一律拒绝
        for bad_url in ("http://example.com/a.png", "ftp://example.com/a.png",
                        "https://user:pass@example.com/a.png", "https://example.com:8443/a.png",
                        "https://example.com:80/a.png"):
            with self.assertRaises(secure_download.DownloadError):
                secure_download.download_image(bad_url)

        for priv_ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "::ffff:127.0.0.1", "64:ff9b::10.0.0.1"):
            fam = socket.AF_INET6 if ":" in priv_ip else socket.AF_INET
            fake_info = [(fam, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (priv_ip, 443))]
            with mock.patch("socket.getaddrinfo", return_value=fake_info):
                with self.assertRaises(secure_download.DownloadError):
                    secure_download.download_image("https://public.example/icon.png")

    def test_container_probe_html_endpoints_local_fetch_and_docker_slug(self):
        # Docker image_slug / safe_icon_stem
        self.assertEqual(docker_api.image_slug("ghcr.io/sagernet/sing-box:v1.9"), "ghcr.io_sagernet_sing-box")
        self.assertEqual(docker_api.image_slug("sha256:abcdef123456"), "")
        self.assertEqual(docker_api.safe_icon_stem("../foo/bar.png"), "bar")

        # 路径拼接防越界
        self.assertEqual(probe._safe_container_join("/app/public", "/logo.png"), "/app/public/logo.png")
        self.assertEqual(probe._safe_container_join("/app/public", "../../etc/passwd"), "")

        # 端口推导跳过 NON_WEB_PORTS 并偏好 Web 端口
        c = docker_api.ContainerInfo(
            id="abc123456789", name="web", image="nginx:latest", state="running",
            ports=[{"ip": "0.0.0.0", "private_port": 3306, "public_port": 3306, "type": "tcp"},
                   {"ip": "0.0.0.0", "private_port": 80, "public_port": 8080, "type": "tcp"}],
        )
        self.assertEqual(probe._discover_endpoints(c), [("127.0.0.1", 8080)])

        # 真实本地 HTTP 探测 + 跨端口重定向拒绝
        png = H.make_png(128, 128)
        class _H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                if self.path == "/":
                    html = b'<html><head><link rel="apple-touch-icon" sizes="128x128" href="/icon.png"></head></html>'
                    self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(html)
                elif self.path == "/icon.png":
                    self.send_response(200); self.send_header("Content-Type", "image/png"); self.end_headers(); self.wfile.write(png)
                elif self.path == "/redir":
                    self.send_response(302); self.send_header("Location", "http://127.0.0.1:1/secret"); self.end_headers()
                else:
                    self.send_response(404); self.end_headers()

        with H.local_http_server(_H) as (httpd, base):
            port = httpd.server_address[1]
            c.ports = [{"ip": "127.0.0.1", "private_port": 80, "public_port": port, "type": "tcp"}]
            best = probe.probe_best_png(c)
            self.assertIsNotNone(best)
            self.assertEqual((best.width, best.height), (128, 128))
            # 跨端口重定向必须返回 None
            self.assertIsNone(probe._http_fetch_local(f"{base}/redir", allowed_host="127.0.0.1", allowed_port=port, max_bytes=1024))

    def test_docker_web_mount_and_icon_patches_smoke(self):
        with H.isolated_env() as root:
            html_file = root / "index.html"
            html_file.write_text("<html><head></head><body></body></html>", encoding="utf-8")
            static_dir = root / "fntools-docker"
            with mock.patch.object(docker_web_mount, "DOCKER_HTML", html_file), \
                 mock.patch.object(docker_web_mount, "STATIC_DIR", static_dir), \
                 mock.patch.object(docker_web_mount._bind_mount, "is_mounted", return_value=False), \
                 mock.patch.object(docker_web_mount._bind_mount, "bind_mount_ro", return_value=(True, "mounted")):
                res = docker_web_mount.sync_docker_web_mount(mapping={"images": {}, "containers": {"app": "/x.png"}, "compose": {}}, needed=True)
                self.assertTrue(res["ok"])
                self.assertTrue((static_dir / "patch.js").is_file())
                self.assertTrue((static_dir / "map.json").is_file())
            self.assertEqual(docker_web_mount.strip_marker(docker_web_mount.build_injected_html("<head></head>", "12345678")), "<head></head>")

            # DockerClient.list_containers 端口解析（仅 PrivatePort / 仅 PublicPort / 双向 / 忽略 UDP）
            cli = docker_api.DockerClient("/nonexistent.sock")
            with mock.patch.object(cli, "_get", return_value=[{
                "Id": "abc123456789", "Names": ["/web"], "Image": "nginx:latest", "State": "running", "Status": "Up",
                "Ports": [
                    {"IP": "0.0.0.0", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
                    {"PrivatePort": 443, "Type": "tcp"},
                    {"PublicPort": 9000, "Type": "tcp"},
                    {"PrivatePort": 53, "PublicPort": 53, "Type": "udp"},
                ],
            }]):
                ctrs = cli.list_containers()
                self.assertEqual(len(ctrs), 1)
                self.assertEqual([(p["private_port"], p["public_port"]) for p in ctrs[0].ports], [(80, 8080), (443, 0), (0, 9000)])

            # 三个图标补丁元数据与 check 正常（含 ContainerInfo 活跃计数口径防回归）
            for cls, grp in ((docker_icon_manager.DockerIconManager, "docker"), (compose_icons.ComposeIcons, "docker"), (fnos_app_icons.FnosAppIcons, "docker")):
                p = cls()
                self.assertEqual(p.meta.group, grp)
                self.assertIsInstance(p.check(patch.build_ctx(p, with_backup=False)), patch.PatchStatus)
            mgr_chk = docker_icon_manager.DockerIconManager()
            fake_sock = mock.Mock(); fake_sock.exists.return_value = True
            with mock.patch.object(docker_icon_manager, "DOCKER_SOCKET", fake_sock), \
                 mock.patch.object(mgr_chk, "_docker", return_value=mock.Mock(list_images=lambda: [{"slug": "nginx"}])), \
                 mock.patch.object(mgr_chk, "_containers", return_value=ctrs), \
                 mock.patch.object(mgr_chk, "_assignments", return_value={"nginx": {}, "stale-img": {}}), \
                 mock.patch.object(mgr_chk, "_container_assignments", return_value={"web": {}, "stale-ctr": {}}), \
                 mock.patch.object(mgr_chk, "_icon_state", return_value={"overridden": False}), \
                 mock.patch.object(docker_icon_manager, "_probe_writable", return_value=True):
                st_chk = mgr_chk.check(patch.build_ctx(mgr_chk, with_backup=False))
                self.assertEqual(st_chk.message, "1 个镜像（已换 1）· 1 个容器（独立 1）")

            # M3: Docker 拓扑不可用时延后不提交；独占转共享迁移若旧镜像还原失败返回 False
            from patches._icons import auto_detect
            mgr = docker_icon_manager.DockerIconManager()
            with mock.patch.object(mgr, "_enabled", return_value=True), \
                 mock.patch.object(auto_detect, "_watch_active", return_value=True), \
                 mock.patch.object(mgr, "_containers", side_effect=docker_api.DockerUnavailable("down")):
                ok_c, msg_c = auto_detect.commit_auto_icon(
                    mgr, cls=docker_icon_manager.DockerIconManager, container_name="app",
                    slug="app", native_slug="app", exclusive_image=True, data=H.make_png(), source="auto-web",
                )
                self.assertFalse(ok_c)
                self.assertIn("Docker 暂不可用", msg_c)

            icons_dir = root / "icons"
            icons_dir.mkdir()
            png_bytes = H.make_png()
            (icons_dir / "app.png").write_bytes(png_bytes)
            import hashlib
            digest = hashlib.sha256(png_bytes).hexdigest()
            entry = {"container": "app", "source": "auto-web", "sha256": digest, "name": "app"}
            with mock.patch.object(auto_detect, "_detection_active", return_value=True), \
                 mock.patch.object(mgr, "_assignments", return_value={"app": entry}), \
                 mock.patch.object(mgr, "_icons_dir", return_value=icons_dir), \
                 mock.patch.object(mgr, "_container_assignments", return_value={"app": {}}), \
                 mock.patch.object(mgr, "_restore_slugs", return_value={"results": [{"slug": "app", "status": "failed"}], "restored": 0}):
                self.assertFalse(auto_detect.migrate_exclusive_auto_to_container(mgr, "app", entry, []))


if __name__ == "__main__":
    unittest.main()
