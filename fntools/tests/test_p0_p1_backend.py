"""P0 + P1 后端安全、状态同步、回滚与生命周期回归测试。"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "app" / "server"
sys.path.insert(0, str(SERVER))

import server
from core import backup, env, exec as core_exec, patch as lifecycle, store


def _handler(*, path="/api/config", origin="", host="nas.test:18080", **headers):
    h = server.Handler.__new__(server.Handler)
    h.headers = {"Host": host, "Origin": origin, **headers}
    h.path = path
    h.json = Mock()
    h._send = Mock()
    return h


class P0P1BackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-p0p1-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for obj, name, value in (
            (env, "DATA_ROOT", self.root / "data"),
            (env, "BACKUP_DIR", self.root / "data" / "backups"),
            (env, "LOG_DIR", self.root / "data" / "logs"),
            (env, "ensure_dirs", lambda: (self.root / "data" / "backups").mkdir(parents=True, exist_ok=True)),
            (store.STATE, "path", self.root / "data" / "state.json"),
            (store.CONFIG, "path", self.root / "data" / "config.json"),
            (backup._log, "audit", lambda *a, **kw: None),
            (lifecycle._log, "audit", lambda *a, **kw: None),
        ):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.root / "data" / "logs").mkdir(parents=True, exist_ok=True)

    # 1. H1: uninstall_init 真实卸载时序（先有 manifest -> 被平台删除 -> 不重装 -> 执行回滚）
    def test_h1_real_uninstall_waits_for_manifest_disappear_then_rolls_back(self):
        work = self.root / "u1"
        cmd_dir = work / "cmd"
        cmd_dir.mkdir(parents=True)
        for name in ("_common.sh", "uninstall_init"):
            (cmd_dir / name).write_text((ROOT / "cmd" / name).read_text(encoding="utf-8"))
        calls = work / "calls.log"
        bin_dir = work / "target" / "server" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "fntools").write_text(
            f'import sys\nopen({str(calls)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
        )
        manifest = work / "manifest"
        manifest.write_text("version = 0.8.0\n")
        data = work / "var"
        run_env = {k: v for k, v in os.environ.items() if not k.startswith("TRIM_")}
        run_env.update(
            TRIM_APPDEST=str(work / "target"),
            TRIM_PKGVAR=str(data),
            TRIM_APP_STATUS="UNINSTALL",
            FNTOOLS_UNINSTALL_WAIT="1",
            FNTOOLS_UNINSTALL_DISAPPEAR_WAIT="5",
            FNTOOLS_UNINSTALL_FOREGROUND="0",
            FNTOOLS_APP_MANIFEST=str(manifest),
        )
        res = subprocess.run(["bash", str(cmd_dir / "uninstall_init")], env=run_env,
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)
        # 模拟平台在卸载回调后删除 manifest（此前 t=0 立即判升级会直接错过回滚）
        time.sleep(0.3)
        manifest.unlink()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not calls.exists():
            time.sleep(0.1)
        self.assertTrue(calls.exists(), (data / "logs" / "uninstall.log").read_text(encoding="utf-8"))
        self.assertEqual(calls.read_text().strip(), "rollback-all")

    def test_h1_real_upgrade_reinstall_after_disappear_skips_rollback(self):
        work = self.root / "u2"
        cmd_dir = work / "cmd"
        cmd_dir.mkdir(parents=True)
        for name in ("_common.sh", "uninstall_init"):
            (cmd_dir / name).write_text((ROOT / "cmd" / name).read_text(encoding="utf-8"))
        calls = work / "calls.log"
        bin_dir = work / "target" / "server" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "fntools").write_text(
            f'import sys\nopen({str(calls)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
        )
        manifest = work / "manifest"
        manifest.write_text("version = 0.8.0\n")
        data = work / "var"
        run_env = {k: v for k, v in os.environ.items() if not k.startswith("TRIM_")}
        run_env.update(
            TRIM_APPDEST=str(work / "target"),
            TRIM_PKGVAR=str(data),
            TRIM_APP_STATUS="UNINSTALL",
            FNTOOLS_UNINSTALL_WAIT="3",
            FNTOOLS_UNINSTALL_DISAPPEAR_WAIT="5",
            FNTOOLS_UNINSTALL_FOREGROUND="0",
            FNTOOLS_APP_MANIFEST=str(manifest),
        )
        subprocess.run(["bash", str(cmd_dir / "uninstall_init")], env=run_env, check=True, timeout=15)
        time.sleep(0.2)
        manifest.unlink()
        time.sleep(1.2)
        manifest.write_text("version = 0.8.1\n")
        log_file = data / "logs" / "uninstall.log"
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if log_file.exists() and "检测到应用已重新安装（升级）" in log_file.read_text(encoding="utf-8"):
                break
            time.sleep(0.1)
        self.assertFalse(calls.exists())
        self.assertIn("检测到应用已重新安装（升级）", log_file.read_text(encoding="utf-8"))

    # 2. H2 + H4-hook: 单条回滚同步 state.json 与 on_rollback 钩子
    def test_h2_rollback_backup_syncs_state_and_calls_on_rollback(self):
        target = self.root / "target.js"
        target.write_text("orig")
        hook_calls = []

        class DummyPatch(lifecycle.Patch):
            meta = lifecycle.PatchMeta(id="dummy-h2", name="Dummy", mode="inject")

            def apply(self, ctx):
                ctx.write(target, "patched")
                return lifecycle.ApplyResult(ok=True)

            def on_rollback(self, ctx):
                hook_calls.append(ctx.backup.record.backup_id if ctx.backup else None)

        p = DummyPatch()
        with patch.dict(lifecycle._REGISTRY, {"dummy-h2": p}):
            applied = lifecycle.enable(p)
            self.assertTrue(applied.ok)
            store.set_patch_state("dummy-h2", degraded=True, degraded_reason="stale")

            res = lifecycle.rollback_backup(applied.backup_id)
            self.assertIsNotNone(res)
            self.assertEqual(res["restored"], [str(target)])
            st = store.patch_state("dummy-h2")
            self.assertFalse(st["enabled"])
            self.assertIsNone(st["backup_id"])
            self.assertFalse(st["degraded"])
            self.assertFalse(st["rollback_pending"])
            self.assertEqual(hook_calls, [applied.backup_id])

    def test_h2_single_item_backup_rollback_invokes_on_rollback_without_disabling_patch(self):
        from patches import docker_icon_manager as dim

        icons_dir = self.root / "docker_images"
        icons_dir.mkdir(parents=True, exist_ok=True)
        icon_file = icons_dir / "nginx.png"
        original_png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89" + b"\x00\x00\x00\x00IEND\xaeB`\x82"
        icon_file.write_bytes(original_png)

        mgr = backup.BackupManager("docker-icon-manager", reason="设置 Docker 图标：web -> nginx.png")
        backup.write_file_tracked(mgr, icon_file, original_png + b"custom")
        mgr.commit()
        bid = mgr.record.backup_id

        stored_dir = self.root / "data" / "docker-icons"
        stored_dir.mkdir(parents=True, exist_ok=True)
        (stored_dir / "nginx.png").write_bytes(original_png + b"custom")
        (stored_dir / "redis.png").write_bytes(original_png + b"other")

        store.set_patch_state(
            "docker-icon-manager",
            enabled=True,
            assignments={
                "nginx": {"backup_id": bid, "source": "hd", "name": "nginx"},
                "redis": {"backup_id": "other-bid", "source": "hd", "name": "redis"},
            },
        )
        patch_obj = dim.DockerIconManager()
        with patch.dict(lifecycle._REGISTRY, {"docker-icon-manager": patch_obj}), \
             patch.object(patch_obj, "_icons_dir", return_value=icons_dir):
            res = lifecycle.rollback_backup(bid)

        self.assertIsNotNone(res)
        self.assertEqual(res["restored"], [str(icon_file)])
        self.assertEqual(icon_file.read_bytes(), original_png)
        st = store.patch_state("docker-icon-manager")
        self.assertTrue(st["enabled"])
        self.assertNotIn("nginx", st["assignments"])
        self.assertIn("redis", st["assignments"])
        self.assertFalse((stored_dir / "nginx.png").exists())
        self.assertTrue((stored_dir / "redis.png").exists())

    # 3. H4-skip: 目标已与原备份内容一致时跳过 atomic_write
    def test_h4_skip_avoids_atomic_write_when_content_already_matches(self):
        target = self.root / "www.js"
        target.write_text("official")
        mgr = backup.BackupManager("h4-skip")
        backup.write_file_tracked(mgr, target, "patched")
        mgr.commit()
        # 模拟飞牛 trim_recover 已在外部将文件还原回原内容
        target.write_text("official")
        with patch.object(backup, "atomic_write", side_effect=AssertionError("不应重写一致文件")):
            preview = backup.preview_rollback(mgr.record.backup_id)
            self.assertTrue(preview["ok"])
            self.assertEqual(preview["items"][0]["action"], "unchanged")
            res = backup.rollback_record(mgr.record.backup_id)
        self.assertFalse(res["errors"] or res["skipped"])
        self.assertTrue(backup.find_record(mgr.record.backup_id).reverted)

    # 4. M3 + M4: PUBLIC_API_PATHS Sec-Fetch-Site 与空 Host 拒绝
    def test_m3_m4_sec_fetch_site_and_empty_host(self):
        self.assertFalse(server._trusted_host(""))
        with patch.object(server._store.CONFIG, "get",
                          side_effect=lambda k, d=None: False if k == "require_admin_token" else d):
            no_host = _handler(host="", path="/api/config")
            self.assertFalse(no_host._authorize_api("GET", "/api/config"))
            self.assertEqual(no_host.json.call_args.args[0], 403)

        for pub in ("/api/fn-preview", "/api/tmdb-preview", "/api/fanart-preview", "/api/docker-icon"):
            h = _handler(path=pub, **{"Sec-Fetch-Site": "cross-site"})
            self.assertFalse(h._authorize_api("GET", pub), pub)
            self.assertEqual(h.json.call_args.args[0], 403)

            same_site = _handler(path=pub, **{"Sec-Fetch-Site": "same-site"})
            self.assertTrue(same_site._authorize_api("GET", pub), pub)

    # 5. M5: root 运行时拒绝不安全的 /tmp 回退目录
    def test_m5_root_rejects_symlink_or_nonroot_tmp_dir(self):
        unsafe_link = Path("/tmp/fntools-unsafe-link-test")
        if unsafe_link.exists() or unsafe_link.is_symlink():
            unsafe_link.unlink()
        unsafe_link.symlink_to(self.root)
        self.addCleanup(lambda: unsafe_link.unlink() if unsafe_link.is_symlink() else None)
        with patch.object(env.os, "geteuid", return_value=0):
            self.assertFalse(env._ensure_safe_dir(unsafe_link))

    # 6. M6: enable/disable 清 degraded；合并重写重置 phase 与 rollback_completed
    def test_m6_degraded_cleared_and_merge_resets_rollback_pending(self):
        target = self.root / "m6.js"
        target.write_text("orig")

        class M6Patch(lifecycle.Patch):
            meta = lifecycle.PatchMeta(id="m6", name="M6", mode="inject")

            def apply(self, ctx):
                ctx.write(target, "patched")
                return lifecycle.ApplyResult(ok=True)

            def revert(self, ctx):
                return lifecycle.ApplyResult(ok=True)

        p = M6Patch()
        first = lifecycle.enable(p)
        rec = backup.find_record(first.backup_id)
        rec.phase = "rollback-pending"
        rec.rollback_completed = [0]
        rec.save()
        store.set_patch_state("m6", degraded=True, degraded_reason="overwritten", degraded_at="2026-01-01")

        second = lifecycle.enable(p)
        self.assertTrue(second.ok)
        self.assertEqual(second.backup_id, first.backup_id)
        merged = backup.find_record(first.backup_id)
        self.assertEqual(merged.phase, "committed")
        self.assertEqual(merged.rollback_completed, [])
        self.assertFalse(store.patch_state("m6")["degraded"])
        self.assertEqual(store.patch_state("m6")["degraded_reason"], "")

        store.set_patch_state("m6", degraded=True, degraded_reason="again")
        self.assertTrue(lifecycle.disable(p).ok)
        self.assertFalse(store.patch_state("m6")["degraded"])

    # 7. M7: BackupRecord 未知字段兼容性 & gc_blobs 遇到损坏记录中止回收
    def test_m7_unknown_record_fields_and_gc_blobs_abort_on_corrupt_json(self):
        target = self.root / "m7.txt"
        target.write_text("hello")
        mgr = backup.BackupManager("m7")
        item = mgr.track(target)
        mgr.commit()
        raw = json.loads(mgr.record.path.read_text(encoding="utf-8"))
        raw["future_top_level_field"] = {"x": 1}
        mgr.record.path.write_text(json.dumps(raw), encoding="utf-8")
        loaded = backup.find_record(mgr.record.backup_id)
        self.assertIsNotNone(loaded)

        # 放入一个旧的未引用 blob，再写入一个损坏的 json，gc_blobs 必须中止不删 blob
        orphan = env.BACKUP_DIR / "blobs" / "aa" / ("a" * 64)
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"orphan")
        old_ts = time.time() - 7200
        os.utime(orphan, (old_ts, old_ts))
        (env.BACKUP_DIR / "corrupt.json").write_text("{bad json")
        self.assertEqual(backup.gc_blobs(), 0)
        self.assertTrue(orphan.exists())

    # 8. M8: symlink 漂移拒绝、copy_file_tracked 原子写、CODE_WATCH_FILES 与优雅重启
    def test_m8_symlink_drift_atomic_copy_and_code_watch(self):
        for rel in ("patches/danmaku.py", "patches/library_cover_sync.py",
                    "clients/emby.py", "clients/media.py"):
            self.assertIn(rel, env.CODE_WATCH_FILES)

        outside = self.root / "outside.txt"
        outside.write_text("secret")
        target = self.root / "link_target.txt"
        target.write_text("orig")
        mgr = backup.BackupManager("m8")
        backup.write_file_tracked(mgr, target, "patched")
        mgr.commit()
        target.unlink()
        target.symlink_to(outside)

        res = backup.rollback_record(mgr.record.backup_id)
        self.assertEqual(len(res["skipped"]), 1)
        self.assertIn("符号链接", res["skipped"][0]["reason"])
        self.assertEqual(outside.read_text(), "secret")

        src = self.root / "src.bin"
        dst = self.root / "dst.bin"
        src.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 16)
        mgr2 = backup.BackupManager("m8-copy")
        backup.copy_file_tracked(mgr2, src, dst, mode=0o640)
        mgr2.commit()
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        self.assertEqual(dst.stat().st_mode & 0o777, 0o640)

        with patch.object(server.os, "kill", side_effect=OSError("boom")) as kill_mock, \
             patch.object(server.os, "_exit") as exit_mock:
            server._graceful_shutdown_or_exit(fallback_timeout=0.01)
        kill_mock.assert_called_once()
        exit_mock.assert_called_once_with(0)

    # 9. Item 10: /api/docker-icon?source=docker、DELETE unquote、安全 bool、畸形 JSON、exec shell=False、CLI 脱敏
    def test_item10_hardening_details(self):
        # _as_bool: "false" 不得被判为 True
        self.assertFalse(server._as_bool("false"))
        self.assertFalse(server._as_bool("0"))
        self.assertTrue(server._as_bool("true"))

        # read_json 畸形 JSON 抛 _InvalidJSON，_dispatch 回 400
        h = _handler(path="/api/config")
        h.headers["Content-Length"] = "4"
        h.rfile = Mock()
        h.rfile.read.return_value = b"{bad"
        h.connection = None
        with patch.object(h, "_authorize_api", return_value=True):
            h._route("POST")
        self.assertEqual(h.json.call_args.args[0], 400)

        # /api/docker-icon?source=docker 透传给 docker-icon-manager
        mgr_patch = Mock(icon_bytes=Mock(return_value=b"\x89PNGdata"))
        h2 = _handler(path="/api/docker-icon")
        with patch.object(server._patch, "get", side_effect=lambda pid: mgr_patch if pid == "docker-icon-manager" else None), \
             patch.object(h2, "_auth_kind", return_value=""):
            h2._api("GET", "/api/docker-icon", {"source": "docker", "name": "nginx"})
        mgr_patch.icon_bytes.assert_called_once_with("docker", "nginx", cache_only=True)
        self.assertEqual(h2._send.call_args.args[0], 200)

        # DELETE /api/backups/<encoded> 正确 unquote 且拒绝多余路径
        h3 = _handler(path="/api/backups/rec%201")
        with patch.object(server._backup, "in_use_by", return_value=None) as in_use, \
             patch.object(server._backup, "delete_record", return_value=True) as delete_rec:
            h3._api("DELETE", "/api/backups/rec%201", {})
        in_use.assert_called_once_with("rec 1")
        delete_rec.assert_called_once_with("rec 1")

        h4 = _handler(path="/api/backups/rec-1/extra")
        h4._api("DELETE", "/api/backups/rec-1/extra", {})
        self.assertEqual(h4.json.call_args.args[0], 404)

        # exec.Runner shell=False 真正不经过 shell
        runner = core_exec.Runner(dry_run=False, patch="test")
        marker = self.root / "should_not_expand"
        r = runner.run(f"echo ok; touch {marker}", shell=False)
        self.assertFalse(marker.exists())
        self.assertTrue(r.ok)

        # CLI config 脱敏 danmaku_url 及短密钥
        run_env = {**os.environ, "TRIM_PKGVAR": str(self.root / "cli_var"), "PYTHONDONTWRITEBYTECODE": "1"}
        (self.root / "cli_var").mkdir(parents=True, exist_ok=True)
        (self.root / "cli_var" / "config.json").write_text(json.dumps({
            "danmaku_url": "https://misaka.example/secret-token-123",
            "emby_token": "123456",
        }))
        out = subprocess.run([sys.executable, str(SERVER / "bin" / "fntools"), "config"],
                             env=run_env, capture_output=True, text=True, timeout=15)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("secret-token-123", out.stdout)
        self.assertNotIn("123456", out.stdout)
        self.assertIn("******", out.stdout)


if __name__ == "__main__":
    unittest.main()
