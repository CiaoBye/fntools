#!/usr/bin/env python3
"""HTTP 服务、管理员鉴权、会话撤销、CORS/主机安全与前端 UI 启动缓存综合测试。"""
from __future__ import annotations

import gzip
import json
import os
import re
import socket
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _helpers as H  # noqa: E402
from _ui_loader import load_ui_bundle  # noqa: E402

import server as srv  # noqa: E402
import server_auth as auth  # noqa: E402
from core import env, store  # noqa: E402


def _req(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        try: return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
        finally: e.close()


class ServerHttpAuthTests(unittest.TestCase):
    def test_auth_token_session_logout_and_fail_closed(self):
        with H.isolated_env() as root:
            httpd = srv.make_server(0, host="127.0.0.1")
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                # 1) 默认 fail-closed：未登录拒绝 /api/config，允许 /api/health & /api/auth/status
                code, _, raw = _req(f"{base}/api/health")
                self.assertEqual(code, 200)
                self.assertTrue(json.loads(raw)["ok"])
                code, _, _ = _req(f"{base}/api/config")
                self.assertEqual(code, 401)
                # 双斜杠路径不能绕过 /api/ 鉴权
                code, _, _ = _req(f"{base}//api/config")
                self.assertEqual(code, 401)

                # 2) 登录换 cookie（仅同源允许）
                token = srv._admin_token()
                self.assertEqual(stat.S_IMODE(srv.ADMIN_TOKEN_FILE.stat().st_mode), 0o600)
                code, _, _ = _req(f"{base}/api/auth/session", method="POST",
                                  headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"})
                self.assertEqual(code, 403)
                code, hdrs, _ = _req(f"{base}/api/auth/session", method="POST",
                                     headers={"Authorization": f"Bearer {token}", "Origin": base})
                self.assertEqual(code, 200)
                cookie = hdrs["set-cookie"].split(";", 1)[0]

                # 3) cookie 访问与跨源写入拦截
                code, _, _ = _req(f"{base}/api/config", headers={"Cookie": cookie})
                self.assertEqual(code, 200)
                code, _, _ = _req(f"{base}/api/config", method="POST", body=b'{"poll_interval":90}',
                                  headers={"Cookie": cookie, "Origin": "https://evil.example", "Content-Type": "application/json"})
                self.assertEqual(code, 403)

                # 4) 注销撤销会话，原 cookie 失效
                code, _, _ = _req(f"{base}/api/auth/logout", method="POST",
                                  headers={"Cookie": cookie, "Origin": base})
                self.assertEqual(code, 200)
                code, _, _ = _req(f"{base}/api/config", headers={"Cookie": cookie})
                self.assertEqual(code, 401)

                # 5) 撤销表损坏时 cookie 鉴权 fail-closed (401)，Bearer+Cookie 注销返回 500
                code, hdrs2, _ = _req(f"{base}/api/auth/session", method="POST",
                                      headers={"Authorization": f"Bearer {token}", "Origin": base})
                cookie2 = hdrs2["set-cookie"].split(";", 1)[0]
                srv.SESSION_REVOKE_FILE.write_text("{corrupt", encoding="utf-8")
                self.assertFalse(srv._valid_session(token, cookie2.split("=", 1)[1]))
                code_cookie, _, _ = _req(f"{base}/api/auth/logout", method="POST",
                                         headers={"Cookie": cookie2, "Origin": base})
                self.assertEqual(code_cookie, 401)
                with mock.patch.object(srv, "_valid_session", return_value=True):
                    code_500, _, _ = _req(f"{base}/api/auth/logout", method="POST",
                                          headers={"Authorization": f"Bearer {token}", "Cookie": cookie2, "Origin": base})
                self.assertEqual(code_500, 500)
            finally:
                httpd.shutdown(); httpd.server_close(); t.join(timeout=2)

    def test_static_etag_gzip_304_and_security_guards(self):
        with H.isolated_env():
            httpd = srv.make_server(0, host="127.0.0.1")
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                # index.html 替换 __ASSET_V__ 且支持 gzip + 304 空响应体
                code, hdrs, body = _req(f"{base}/", headers={"Accept-Encoding": "gzip"})
                self.assertEqual(code, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                html = gzip.decompress(body).decode("utf-8")
                self.assertNotIn("__ASSET_V__", html)
                self.assertIn("#boot-mask", html)
                etag = hdrs["etag"]
                code304, _, body304 = _req(f"{base}/", headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
                self.assertEqual(code304, 304)
                self.assertEqual(body304, b"")

                # 带正确版本号的静态资产返回 immutable 缓存
                m = re.search(r'/assets/core\.js\?v=([0-9a-f]+)', html)
                self.assertIsNotNone(m)
                c2, h2, _ = _req(f"{base}/assets/core.js?v={m.group(1)}")
                self.assertEqual(c2, 200)
                self.assertIn("immutable", h2["cache-control"])

                # 路径穿越与 /config 禁止访问
                self.assertEqual(_req(f"{base}/config")[0], 404)
                self.assertIn(_req(f"{base}/../manifest")[0], (400, 403, 404))

                # 拒绝 Transfer-Encoding: chunked（411）与超限 Content-Length（413）
                with socket.create_connection(("127.0.0.1", httpd.server_address[1]), timeout=3) as s:
                    s.sendall(b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
                    self.assertIn(b"411", s.recv(512))
                with socket.create_connection(("127.0.0.1", httpd.server_address[1]), timeout=3) as s:
                    s.sendall(b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 99999999\r\n\r\n")
                    self.assertIn(b"413", s.recv(512))

                # M4: 未鉴权带未发送请求体直接 401 + Connection: close（不等读完大请求体）
                with socket.create_connection(("127.0.0.1", httpd.server_address[1]), timeout=3) as s:
                    s.sendall(b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 65536\r\n\r\n")
                    raw_401 = s.recv(1024)
                    self.assertIn(b"401", raw_401)
                    self.assertIn(b"connection: close", raw_401.lower())

                # M5: 异常路径脱敏 Webhook token
                self.assertEqual(srv._redact_path("/hook/emby/SecretTok123"), "/hook/emby/<redacted>")

                # H3 (反代 HTTPS): 本机反代透传 X-Forwarded-Proto: https 签发 Secure Cookie
                tok = srv._admin_token()
                c_login, h_login, _ = _req(
                    f"{base}/api/auth/session", method="POST",
                    headers={"Authorization": f"Bearer {tok}", "X-Forwarded-Proto": "https"},
                )
                self.assertEqual(c_login, 200)
                self.assertIn("Secure", h_login.get("set-cookie", ""))

                # L3: 撤销表损坏时，Bearer 注销仍返回 500 而不静默报成功
                cookie_pair = h_login["set-cookie"].split(";", 1)[0]
                srv.SESSION_REVOKE_FILE.write_text("{broken-json", encoding="utf-8")
                c_out, _, _ = _req(
                    f"{base}/api/auth/logout", method="POST",
                    headers={"Authorization": f"Bearer {tok}", "Cookie": cookie_pair},
                )
                self.assertEqual(c_out, 500)
                srv.SESSION_REVOKE_FILE.unlink(missing_ok=True)

                # M10 & L4: 静态目录默认页软链逃逸被拦截，且同秒同大小 gzip 资产不串缓存
                sub_dir = srv.UI_DIR
                with H.isolated_env() as ui_tmp:
                    outside = ui_tmp / "secret.txt"
                    outside.write_text("TOP_SECRET", encoding="utf-8")
                    fake_ui = ui_tmp / "ui"
                    (fake_ui / "sub").mkdir(parents=True)
                    (fake_ui / "sub" / "index.html").symlink_to(outside)
                    a_js, b_js = fake_ui / "a.js", fake_ui / "b.js"
                    a_js.write_text("const A = '" + "x" * 1200 + "';", encoding="utf-8")
                    b_js.write_text("const B = '" + "y" * 1200 + "';", encoding="utf-8")
                    st_a = a_js.stat()
                    os.utime(b_js, ns=(st_a.st_atime_ns, st_a.st_mtime_ns))
                    with mock.patch.object(srv, "UI_DIR", fake_ui):
                        self.assertEqual(_req(f"{base}/sub")[0], 403)
                        ca, ha, ba = _req(f"{base}/a.js", headers={"Accept-Encoding": "gzip"})
                        cb, hb, bb = _req(f"{base}/b.js", headers={"Accept-Encoding": "gzip"})
                        self.assertEqual((ca, cb), (200, 200))
                        self.assertIn("const A", gzip.decompress(ba).decode("utf-8"))
                        self.assertIn("const B", gzip.decompress(bb).decode("utf-8"))
                _ = sub_dir
            finally:
                httpd.shutdown(); httpd.server_close(); t.join(timeout=2)

    def test_trusted_host_cors_and_private_base_rules(self):
        with H.isolated_env():
            self.assertTrue(auth.trusted_host("127.0.0.1:18080"))
            self.assertTrue(auth.trusted_host("localhost:18080"))
            self.assertTrue(auth.trusted_host("nas.fnos.net"))
            self.assertFalse(auth.trusted_host("evil.example.com"))
            store.CONFIG.set("allowed_hosts", "my.fnos.net,custom.home")
            self.assertTrue(auth.trusted_host("my.fnos.net"))
            self.assertFalse(auth.trusted_host("other.fnos.net"))
            self.assertTrue(auth.trusted_host("custom.home"))

            self.assertTrue(auth.is_private_base("http://127.0.0.1:5666"))
            self.assertTrue(auth.is_private_base("http://192.168.1.5:5666"))
            self.assertFalse(auth.is_private_base("http://8.8.8.8:5666"))
            self.assertFalse(auth.is_private_base("http://0.0.0.0:5666"))

            # 音乐与影视 CORS 仅放行对应同主机网关端口
            self.assertEqual(
                auth.poster_origin({"Origin": "http://192.168.1.5:5666", "Host": "192.168.1.5:18080"}, music=True),
                "http://192.168.1.5:5666",
            )
            self.assertIsNone(
                auth.poster_origin({"Origin": "http://192.168.1.5:9999", "Host": "192.168.1.5:18080"}, music=True)
            )
            self.assertEqual(
                auth.cors_origin({"Origin": "http://192.168.1.5:5666", "Host": "192.168.1.5:18080"},
                                 "/api/patch-custom/compose-icons/map", compose_map_path="/api/patch-custom/compose-icons/map",
                                 is_cors_allowed_fn=lambda _: True, poster_origin_fn=lambda **_: None),
                "http://192.168.1.5:5666",
            )

    def test_ui_contracts_and_music_enhancer_gate(self):
        ui = load_ui_bundle()
        self.assertIn("function renderIconsPage", ui)
        self.assertIn("boot(", ui)
        self.assertIn("esc(", ui)
        enhancer = (H.UI_DIR / "music_enhancer.js").read_text(encoding="utf-8")
        # 路由闸门包住详情页按钮挂载，且为 32x32 圆形 icon-only 按钮
        self.assertIn("/artists", enhancer)
        self.assertIn("artistId", enhancer)
        self.assertIn("aria-label", enhancer)

    def test_backup_delete_http_post_force_and_corrupt_listing(self):
        with H.isolated_env() as root:
            from core import backup
            store.CONFIG.set("require_admin_token", False)
            f = root / "target.txt"; f.write_text("orig", encoding="utf-8")
            mgr = backup.BackupManager("p-http", "apply p-http")
            backup.write_file_tracked(mgr, f, "patched")
            rec = mgr.commit()
            store.set_patch_state("p-http", enabled=True, backup_id=rec.backup_id)
            (env.BACKUP_DIR / "bad-json.json").write_text("{bad", encoding="utf-8")

            httpd = srv.make_server(0, host="127.0.0.1")
            t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            hdrs = {"Origin": base, "Content-Type": "application/json"}
            try:
                status, _, raw = _req(f"{base}/api/backups")
                self.assertEqual(status, 200)
                by_id = {b["backup_id"]: b for b in json.loads(raw)["backups"]}
                self.assertEqual(by_id[rec.backup_id]["in_use_by"], "p-http")
                self.assertEqual(by_id["bad-json"]["phase"], "corrupt")

                # 普通删除活跃备份返回 409 并标明 can_force；force=True 强制删除成功
                s409, _, r409 = _req(f"{base}/api/backups/{rec.backup_id}/delete", method="POST", headers=hdrs, body=b"{}")
                self.assertEqual(s409, 409)
                self.assertTrue(json.loads(r409).get("can_force"))
                s200, _, r200 = _req(f"{base}/api/backups/{rec.backup_id}/delete", method="POST", headers=hdrs, body=b'{"force":true}')
                self.assertEqual(s200, 200)
                self.assertTrue(json.loads(r200).get("ok"))
                self.assertIsNone(backup.find_record(rec.backup_id))

                # 损坏记录可直接删除
                sb, _, _ = _req(f"{base}/api/backups/bad-json/delete", method="POST", headers=hdrs, body=b"{}")
                self.assertEqual(sb, 200)
                self.assertFalse((env.BACKUP_DIR / "bad-json.json").exists())
            finally:
                httpd.shutdown(); httpd.server_close(); t.join(timeout=2)

    def test_self_updater_verify_and_auth(self):
        import io, shutil, tarfile
        import server_updater as upd
        from core import fs as _fs
        self.assertTrue(upd.is_newer_version("0.10.9", "0.10.8"))
        self.assertFalse(upd.is_newer_version("0.10.8", "0.10.8"))
        self.assertEqual(upd.parse_sha256_text("a" * 64 + "  fntools.fpk\n"), "a" * 64)
        with self.assertRaises(ValueError):
            upd.parse_release_payload({"tag_name": "v0.10.9", "prerelease": True})
        rel = upd.parse_release_payload({
            "tag_name": "v9.9.9", "body": "notes", "html_url": "https://github.com/CiaoBye/fntools/releases/tag/v9.9.9",
            "assets": [{"name": "fntools.fpk", "browser_download_url": "https://github.com/CiaoBye/fntools/releases/download/v9.9.9/fntools.fpk", "digest": "sha256:" + "b" * 64}],
        })
        self.assertEqual(rel["latest_version"], "9.9.9")
        self.assertEqual(rel["asset_digest"], "b" * 64)

        def _make_fpk(appname="fntools", ver="9.9.9", bad_member=None):
            inner = io.BytesIO()
            with tarfile.open(fileobj=inner, mode="w:gz") as tf:
                info = tarfile.TarInfo("server/ok.txt"); data = b"ok"; info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            outer = io.BytesIO()
            with tarfile.open(fileobj=outer, mode="w:gz") as tf:
                mf = f"appname = {appname}\nversion = {ver}\n".encode()
                for name, blob in (("manifest", mf), ("app.tgz", inner.getvalue())):
                    ti = tarfile.TarInfo(name); ti.size = len(blob); tf.addfile(ti, io.BytesIO(blob))
                if bad_member:
                    ti = tarfile.TarInfo(bad_member); ti.size = 1; tf.addfile(ti, io.BytesIO(b"x"))
            return outer.getvalue()

        good = _make_fpk()
        stage = upd.verify_and_stage_fpk(good, _fs.sha256_bytes(good), "9.9.9")
        try:
            self.assertTrue((stage / "app" / "server" / "ok.txt").is_file())
            self.assertFalse((stage / "app.tgz").exists())
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        for bad_bytes, sha, ver in (
            (good, "0" * 64, "9.9.9"), (good, "", "9.9.9"),
            (_make_fpk(appname="evil"), None, "9.9.9"), (_make_fpk(ver="0.1.0"), None, "9.9.9"),
            (_make_fpk(bad_member="../escape.txt"), None, "9.9.9"),
        ):
            with self.assertRaises(ValueError):
                upd.verify_and_stage_fpk(bad_bytes, _fs.sha256_bytes(bad_bytes) if sha is None else sha, ver)
        for p in ("/api/update/status", "/api/update/check", "/api/update/apply"):
            self.assertNotIn(p, srv.Handler.PUBLIC_API_PATHS)
        self.assertIn("auto_install_updates", store.CONFIG_WHITELIST)
        with H.isolated_env():
            # 异仓缓存应被屏蔽且禁止用于升级
            upd._save_state({"repo": "other/fork", "latest_version": "9.9.9", "checked_ts": 9e9, "message": "旧仓消息",
                             "asset_url": "https://github.com/other/fork/releases/download/v9.9.9/fntools.fpk"})
            st_other = upd.get_status()
            self.assertEqual(st_other["latest_version"], "")
            self.assertEqual(st_other["message"], "")
            with mock.patch.object(upd, "can_self_update", return_value=(True, "")):
                self.assertFalse(upd.apply_update(trigger="manual")["ok"])
            # 404 检查失败：友好提示、清除旧仓残留、不推进 checked_ts 且按正常间隔冷却
            t0 = 1_700_000_000.0
            with mock.patch.object(upd.time, "time", return_value=t0), \
                 mock.patch.object(upd, "_fetch_bytes", side_effect=RuntimeError("下载失败：HTTP 404")):
                r404 = upd.check_for_updates(silent=True)
                self.assertFalse(r404["ok"])
                self.assertIn("尚未发布正式 Release", r404["error"])
                st_404 = upd._load_state()
                self.assertEqual(st_404.get("checked_ts"), 0.0)
                self.assertEqual(st_404.get("retry_after_ts"), t0 + upd.CHECK_INTERVAL_SEC)
                self.assertEqual(r404["latest_version"], "")
            # 普通临时失败按 1h -> 2h 指数退避，且冷却期内 update_loop 不重复请求
            upd._save_state({"repo": upd.GITHUB_REPO, "checked_ts": 0.0, "check_fail_count": 0, "retry_after_ts": 0.0})
            with mock.patch.object(upd.time, "time", return_value=t0), \
                 mock.patch.object(upd, "_fetch_bytes", side_effect=RuntimeError("网络超时")):
                upd.check_for_updates(silent=True)
                self.assertEqual(upd._load_state().get("retry_after_ts"), t0 + upd.ERROR_RETRY_INTERVAL_SEC)
                upd.check_for_updates(silent=True)
                self.assertEqual(upd._load_state().get("retry_after_ts"), t0 + upd.ERROR_RETRY_INTERVAL_SEC * 2)
            stop_ev = threading.Event()
            with mock.patch.object(upd.time, "time", return_value=t0 + 1800.0), \
                 mock.patch.object(upd, "check_for_updates") as m_chk:
                def _stop_after_wait(_interval): stop_ev.set(); return True
                with mock.patch.object(stop_ev, "wait", side_effect=[False, _stop_after_wait]):
                    upd.update_loop(stop_ev, initial_delay=0.0, wake_interval=0.01)
                m_chk.assert_not_called()
            # 同仓库领先版本判定：展示 is_ahead 但仍遵守 12h 冷却，不绕过 CHECK_INTERVAL_SEC；且屏蔽旧版残留升级提示
            upd._save_state({"repo": upd.GITHUB_REPO, "latest_version": "0.1.0", "checked_ts": t0, "retry_after_ts": 0.0, "phase": "idle", "message": "已升级至 v0.10.11", "last_upgraded_version": "0.10.11"})
            st_ahead = upd.get_status()
            self.assertTrue(st_ahead["is_ahead"])
            self.assertEqual(st_ahead["message"], "")
            upd._save_state({"repo": upd.GITHUB_REPO, "phase": "idle", "message": f"已升级至 v{upd.env.APP_VERSION}", "last_upgraded_version": upd.env.APP_VERSION})
            self.assertEqual(upd.get_status()["message"], f"已升级至 v{upd.env.APP_VERSION}")
            stop_ev2 = threading.Event()
            with mock.patch.object(upd.time, "time", return_value=t0 + 1800.0), \
                 mock.patch.object(upd, "check_for_updates") as m_chk2:
                with mock.patch.object(stop_ev2, "wait", side_effect=[False, True]):
                    upd.update_loop(stop_ev2, initial_delay=0.0, wake_interval=0.01)
                m_chk2.assert_not_called()
            # 正常同仓触发升级
            upd._save_state({"repo": upd.GITHUB_REPO, "latest_version": "9.9.9", "asset_url": "https://github.com/CiaoBye/fntools/releases/download/v9.9.9/fntools.fpk"})
            with mock.patch.object(upd, "can_self_update", return_value=(True, "")), \
                 mock.patch.object(upd, "_run_apply_worker", side_effect=lambda *_: setattr(upd, "_APPLYING", False)):
                res = upd.apply_update(trigger="manual")
                self.assertTrue(res["ok"] and res["target_version"] == "9.9.9")


if __name__ == "__main__":
    unittest.main()
