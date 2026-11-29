"""审计修复回归（服务端 / 核心 / 生命周期），不访问网络与真实 NAS 文件。"""

import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "app" / "server"
sys.path.insert(0, str(SERVER))

import server
from core import backup, env, store
from core import patch as lifecycle


def handler(*, path="/api/config", origin="", host="nas.test:18080", **headers):
    h = server.Handler.__new__(server.Handler)
    h.headers = {"Host": host, "Origin": origin, **headers}
    h.path = path
    h.json = Mock()
    h._send = Mock()
    return h


def personal(key, default=None):
    return False if key == "require_admin_token" else default


class TempDataMixin:
    def make_tmp(self) -> Path:
        tmp = tempfile.TemporaryDirectory(prefix="fntools-audit-core-")
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)


# ---- P0#2 改地址清凭据 / 影视登录目标 ------------------------------------------
class AddressCredentialTests(unittest.TestCase):
    def post_config(self, body, saved):
        h = handler()
        h.read_json = Mock(return_value=body)
        written = {}
        with patch.object(server._store.CONFIG, "all", return_value=dict(saved)), \
             patch.object(server._store.CONFIG, "update",
                          side_effect=lambda values: written.update(values)), \
             patch.object(server, "public_config", return_value={}):
            h._api("POST", "/api/config", {})
        return h.json.call_args.args, written

    def test_changing_emby_url_without_new_key_clears_saved_key(self):
        (code, data), written = self.post_config(
            {"emby_url": "http://attacker.test:8096", "emby_token": "abcd********wxyz"},
            {"emby_url": "http://emby.test:8096", "emby_token": "saved-secret"})
        self.assertEqual(code, 200)
        self.assertEqual(written["emby_url"], "http://attacker.test:8096")
        self.assertEqual(written["emby_token"], "")
        self.assertEqual(data["cleared"], ["emby_token"])

    def test_changing_address_with_new_key_keeps_new_key(self):
        (_, data), written = self.post_config(
            {"emby_url": "http://new.test:8096", "emby_token": "fresh-key"},
            {"emby_url": "http://emby.test:8096", "emby_token": "saved-secret"})
        self.assertEqual(written["emby_token"], "fresh-key")
        self.assertEqual(data["cleared"], [])

    def test_same_address_keeps_saved_key(self):
        (_, data), written = self.post_config(
            {"emby_url": "http://emby.test:8096/", "emby_token": "abcd********wxyz"},
            {"emby_url": "http://emby.test:8096", "emby_token": "saved-secret"})
        self.assertNotIn("emby_token", written)
        self.assertEqual(data["cleared"], [])

    def test_changing_media_base_clears_media_token(self):
        (_, data), written = self.post_config(
            {"media_base": "http://10.0.0.9:5666"},
            {"media_base": "http://127.0.0.1:5666", "media_token": "media-secret"})
        self.assertEqual(written["media_token"], "")
        self.assertEqual(data["cleared"], ["media_token"])

    def test_legacy_media_host_is_ignored_by_config_api(self):
        self.assertNotIn("media_host", store.CONFIG_WHITELIST)
        _, written = self.post_config(
            {"media_host": "10.0.0.9"},
            {"media_base": "http://127.0.0.1:5666", "media_token": "media-secret"})
        self.assertNotIn("media_host", written)
        self.assertNotIn("media_token", written)

    def test_proxy_change_does_not_clear_https_api_tokens(self):
        _, written = self.post_config(
            {"tmdb_proxy_url": "http://10.0.0.2:1080"},
            {"tmdb_proxy_url": "", "tmdb_token": "tmdb-secret"})
        self.assertNotIn("tmdb_token", written)

    def test_media_login_rejects_public_target_even_if_configured(self):
        h = handler()
        h.read_json = Mock(return_value={"username": "u", "password": "p"})
        with patch.object(server._store.CONFIG, "all",
                          return_value={"media_base": "http://evil.example:5666"}), \
             patch("clients.media.MediaClient") as client:
            h._api("POST", "/api/media/login", {})
            client.assert_not_called()
        self.assertEqual(h.json.call_args.args[0], 400)

    def test_media_login_allows_private_target(self):
        h = handler()
        h.read_json = Mock(return_value={"username": "u", "password": "p",
                                         "media_base": "http://192.168.1.5:5666"})
        with patch.object(server._store.CONFIG, "all", return_value={}), \
             patch.object(server._store.CONFIG, "update"), \
             patch("clients.media.MediaClient") as client:
            client.return_value.login.return_value = Mock(ok=True, error="")
            client.return_value.token = "tok"
            client.return_value.check_token.return_value = (True, "ok")
            h._api("POST", "/api/media/login", {})
        client.assert_any_call("http://192.168.1.5:5666", "")
        self.assertTrue(h.json.call_args.args[1]["ok"])


# ---- P0#4 配置值校验 -----------------------------------------------------------
class ConfigValidationTests(unittest.TestCase):
    def test_coerce_types_from_defaults(self):
        c = store.coerce_config_value
        self.assertIs(c("sync_enabled", "false"), False)
        self.assertIs(c("sync_enabled", "TRUE"), True)
        self.assertIs(c("require_admin_token", "1"), True)
        self.assertEqual(c("poll_interval", "120"), 120)
        self.assertEqual(c("poll_interval", 30.0), 30)
        self.assertEqual(c("image_types", "Primary, Logo,Primary"), ["Primary", "Logo"])
        self.assertEqual(c("emby_url", " http://a.test:8096/emby "), "http://a.test:8096/emby")
        self.assertEqual(c("icon_cache_dir", ""), "")
        self.assertEqual(c("icon_cache_dir", "/vol1/icons"), "/vol1/icons")
        self.assertEqual(c("first_run_mode", "Sync"), "sync")

    def test_invalid_values_are_rejected(self):
        bad = [
            ("sync_enabled", "maybe"), ("sync_enabled", 5), ("poll_interval", "abc"),
            ("poll_interval", True), ("poll_interval", -1), ("poll_interval", 10 ** 9),
            ("image_types", ["Primary", "Evil"]), ("image_types", 3),
            ("emby_url", "ftp://a.test"), ("emby_url", "file:///etc/passwd"),
            ("emby_url", "http://user:pw@a.test"), ("media_base", "javascript:alert(1)"),
            ("tmdb_proxy_url", "http://proxy.test:1080/path"),
            ("icon_cache_dir", "relative/dir"), ("icon_local_dir", "/vol1/../etc"),
            ("assets_dir", "/a/\x00b"), ("emby_token", "a\r\nX-Injected: 1"),
            ("emby_token", 123), ("sync_mode", "download"),
        ]
        for key, value in bad:
            with self.assertRaises(store.ConfigValueError, msg=f"{key}={value!r}"):
                store.coerce_config_value(key, value)

    def test_api_rejects_invalid_and_ignores_unknown_keys(self):
        h = handler()
        h.read_json = Mock(return_value={"poll_interval": "abc", "icon_local_dir": "x"})
        with patch.object(server._store.CONFIG, "update") as update:
            h._api("POST", "/api/config", {})
            update.assert_not_called()
        code, data = h.json.call_args.args
        self.assertEqual(code, 400)
        self.assertEqual(set(data["invalid"]), {"poll_interval", "icon_local_dir"})

        h = handler()
        h.read_json = Mock(return_value={"require_admin_token": False, "sync_enabled": "false"})
        with patch.object(server._store.CONFIG, "all", return_value={}), \
             patch.object(server._store.CONFIG, "update") as update, \
             patch.object(server, "public_config", return_value={}):
            h._api("POST", "/api/config", {})
        update.assert_called_once_with({"sync_enabled": False})
        self.assertEqual(h.json.call_args.args[1]["ignored"], ["require_admin_token"])

    def test_cli_config_set_converts_types(self):
        with tempfile.TemporaryDirectory(prefix="fntools-cli-config-") as tmp:
            run_env = {**os.environ, "TRIM_PKGVAR": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            out = subprocess.run(
                [sys.executable, str(SERVER / "bin" / "fntools"), "config",
                 "--set", "sync_enabled=false", "--set", "poll_interval=90",
                 "--set", "image_types=Primary,Logo"],
                env=run_env, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            saved = json.loads((Path(tmp) / "config.json").read_text())
            self.assertIs(saved["sync_enabled"], False)
            self.assertEqual(saved["poll_interval"], 90)
            self.assertEqual(saved["image_types"], ["Primary", "Logo"])
            bad = subprocess.run(
                [sys.executable, str(SERVER / "bin" / "fntools"), "config",
                 "--set", "poll_interval=soon"],
                env=run_env, capture_output=True, text=True, timeout=60)
            self.assertEqual(bad.returncode, 1)
            self.assertEqual(json.loads((Path(tmp) / "config.json").read_text())["poll_interval"], 90)


# ---- P1#11 配置读失败不覆盖 ------------------------------------------------------
class StoreReadFailureTests(TempDataMixin, unittest.TestCase):
    def test_missing_file_returns_defaults(self):
        s = store.Store(self.make_tmp() / "config.json", defaults={"a": 1})
        self.assertEqual(s.all(), {"a": 1})
        self.assertEqual(s.read_error, "")

    def test_corrupt_file_is_never_overwritten_and_backup_is_used(self):
        path = self.make_tmp() / "config.json"
        s = store.Store(path, defaults={"a": 1})
        s.set("token", "first")
        s.set("token", "second")            # 第二次写入时，第一次的内容进入 .bak
        bak = path.with_name("config.json.bak")
        self.assertEqual(json.loads(bak.read_text())["token"], "first")
        path.write_text("{ broken json")
        with patch.object(store, "_LOCK", store._LOCK):
            view = s.all()
        self.assertEqual(view["token"], "first")      # 读取退回最近可读的 .bak
        self.assertTrue(s.read_error)
        for write in (lambda: s.set("x", 1), lambda: s.update({"x": 1}), lambda: s.delete("token")):
            with self.assertRaises(store.StoreReadError):
                write()
        self.assertEqual(path.read_text(), "{ broken json")
        self.assertEqual(json.loads(bak.read_text())["token"], "first")

    def test_read_error_is_not_treated_as_empty(self):
        path = self.make_tmp() / "state.json"
        path.write_text("[]")
        with self.assertRaises(store.StoreReadError):
            store._load(path)
        with patch.object(Path, "read_text", side_effect=PermissionError("EIO")):
            with self.assertRaises(store.StoreReadError):
                store._load(path)

    def test_patch_state_refuses_to_write_over_corrupt_state(self):
        path = self.make_tmp() / "state.json"
        path.write_text("\x00\x00garbage")
        with patch.object(store.STATE, "path", path):
            with self.assertRaises(store.StoreReadError):
                store.set_patch_state("p", enabled=True)
        self.assertEqual(path.read_text(), "\x00\x00garbage")


# ---- P1#12 备份块完整性 / 属主 ----------------------------------------------------
class BackupIntegrityTests(TempDataMixin, unittest.TestCase):
    def setUp(self):
        self.root = self.make_tmp()
        for obj, name, kwargs in [
            (env, "BACKUP_DIR", {"new": self.root / "backups"}),
            (env, "ensure_dirs", {"return_value": None}),
            (backup, "_log", {}),
        ]:
            active = patch.object(obj, name, **kwargs)
            active.start()
            self.addCleanup(active.stop)

    def test_snapshot_hash_matches_blob_and_owner_is_recorded(self):
        target = self.root / "bundle.js"
        target.write_text("original")
        mgr = backup.BackupManager("integrity")
        item = mgr.track(target)
        blob = env.BACKUP_DIR / item.blob
        self.assertEqual(backup.sha256_file(blob), item.sha256)
        self.assertEqual(blob.read_text(), "original")
        st = target.stat()
        self.assertEqual((item.uid, item.gid), (st.st_uid, st.st_gid))
        self.assertFalse(list((env.BACKUP_DIR / "blobs").glob(".incoming-*")))

    def test_corrupted_blob_is_not_restored(self):
        target = self.root / "bundle.js"
        target.write_text("original")
        mgr = backup.BackupManager("integrity")
        backup.write_file_tracked(mgr, target, "patched")
        mgr.commit()
        item = mgr.record.items[0]
        (env.BACKUP_DIR / item.blob).write_text("tampered")
        res = mgr.rollback()
        self.assertTrue(res["errors"])
        self.assertIn("sha256", res["errors"][0]["error"])
        self.assertEqual(target.read_text(), "patched")
        self.assertFalse(mgr.record.reverted)

    def test_restoring_deleted_file_restores_owner(self):
        target = self.root / "bundle.js"
        target.write_text("original")
        mgr = backup.BackupManager("integrity")
        backup.write_file_tracked(mgr, target, "patched")
        mgr.commit()
        target.unlink()
        mgr.record.items[0].uid, mgr.record.items[0].gid = 4321, 8765
        mgr.record.save()
        with patch.object(backup.os, "chown") as chown:
            res = mgr.rollback()
        self.assertEqual(res["restored"], [str(target)])
        self.assertEqual(target.read_text(), "original")
        chown.assert_any_call(target, 4321, 8765, follow_symlinks=False)

    def test_legacy_record_without_owner_fields_loads(self):
        rec = {"backup_id": "legacy", "patch_id": "p", "created_at": "2026-01-01 00:00:00",
               "reason": "apply", "applied": True, "phase": "committed",
               "items": [{"path": "/x", "kind": "file", "existed": True, "blob": None,
                          "sha256": "00", "future_field": 1}]}
        (env.BACKUP_DIR).mkdir(parents=True, exist_ok=True)
        (env.BACKUP_DIR / "legacy.json").write_text(json.dumps(rec))
        loaded = backup.find_record("legacy")
        self.assertIsNone(loaded.items[0].uid)

    def test_in_use_and_interrupted_records(self):
        target = self.root / "bundle.js"
        target.write_text("original")
        mgr = backup.BackupManager("p1")
        backup.write_file_tracked(mgr, target, "patched")     # 未提交：模拟进程中断
        self.assertEqual([r.backup_id for r in backup.interrupted_records()],
                         [mgr.record.backup_id])
        mgr.commit()
        self.assertEqual(backup.interrupted_records(), [])
        with patch.object(store.STATE, "get", return_value={"p1": {"backup_id": mgr.record.backup_id}}):
            self.assertEqual(backup.in_use_by(mgr.record.backup_id), "p1")
            mgr.rollback()
            self.assertIsNone(backup.in_use_by(mgr.record.backup_id))


# ---- P1#5 dry-run 由框架强制 ------------------------------------------------------
class CarelessPatch(lifecycle.Patch):
    """故意不判断 ctx.dry_run 的补丁。"""
    meta = lifecycle.PatchMeta(id="careless-dry-run", name="Careless", mode="inject")

    def __init__(self, target, bypass=False):
        self.target = target
        self.bypass = bypass

    def apply(self, ctx):
        if self.bypass:
            ctx.backup.track(self.target)           # 绕过 ctx.write 直接改文件
            self.target.write_text("bypassed")
        else:
            ctx.write(self.target, "patched")
        return lifecycle.ApplyResult(ok=True, message="applied")

    def revert(self, ctx):
        ctx.write(self.target, "reverted")
        return lifecycle.ApplyResult(ok=True)


class DryRunTests(TempDataMixin, unittest.TestCase):
    def setUp(self):
        self.root = self.make_tmp()
        self.target = self.root / "bundle.js"
        self.target.write_text("original")
        self.state = {"enabled": True, "backup_id": None}
        self.state_writes = []
        for obj, name, kwargs in [
            (env, "BACKUP_DIR", {"new": self.root / "backups"}),
            (env, "ensure_dirs", {"return_value": None}),
            (lifecycle, "_log", {}),
            (backup, "_log", {}),
            (lifecycle._store.CONFIG, "all", {"return_value": {}}),
            (lifecycle._store, "patch_state", {"side_effect": lambda _: copy.deepcopy(self.state)}),
            (lifecycle._store, "set_patch_state",
             {"side_effect": lambda _, **values: self.state_writes.append(values)}),
        ]:
            active = patch.object(obj, name, **kwargs)
            active.start()
            self.addCleanup(active.stop)

    def records(self):
        return list((self.root / "backups").glob("*.json")) if (self.root / "backups").exists() else []

    def test_enable_dry_run_through_ctx_never_writes(self):
        res = lifecycle.enable(CarelessPatch(self.target), dry_run=True)
        self.assertTrue(res.ok)
        self.assertEqual(self.target.read_text(), "original")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.state_writes, [])
        self.assertTrue(any("[dry-run]" in a and str(self.target) in a for a in res.actions))

    def test_disable_dry_run_never_writes(self):
        res = lifecycle.disable(CarelessPatch(self.target), dry_run=True)
        self.assertTrue(res.ok)
        self.assertEqual(self.target.read_text(), "original")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.state_writes, [])

    def test_bypassing_write_is_restored_and_record_removed(self):
        res = lifecycle.enable(CarelessPatch(self.target, bypass=True), dry_run=True)
        self.assertEqual(self.target.read_text(), "original")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.state_writes, [])
        self.assertTrue(res.warnings)

    def test_real_enable_still_writes(self):
        res = lifecycle.enable(CarelessPatch(self.target))
        self.assertTrue(res.ok, res.message)
        self.assertEqual(self.target.read_text(), "patched")
        self.assertTrue(self.state_writes)


# ---- P1#6 / P1#7 / P2 接口分发与限流 ------------------------------------------------
class EndpointTests(unittest.TestCase):
    def test_preview_endpoints_have_concurrency_limit(self):
        slots = []
        for _ in range(server.PREVIEW_CONCURRENCY):
            self.assertTrue(server._PREVIEW_SLOTS.acquire(blocking=False))
            slots.append(1)
        try:
            for path in ("/api/fn-preview", "/api/tmdb-preview", "/api/fanart-preview"):
                h = handler(path=path)
                with patch.object(server, "is_poster_search_enabled",
                                  side_effect=AssertionError("超出并发不应继续处理")):
                    h._api("GET", path, {"path": "/a.jpg"})
                self.assertEqual(h.json.call_args.args[0], 429, path)
        finally:
            for _ in slots:
                server._PREVIEW_SLOTS.release()
        h = handler(path="/api/fn-preview")
        with patch.object(server, "is_poster_search_enabled", return_value=False):
            h._api("GET", "/api/fn-preview", {"path": "/a.jpg"})
        self.assertEqual(h.json.call_args.args[0], 409)

    def test_docker_icon_is_dispatched_by_source(self):
        patches = {pid: Mock(icon_bytes=Mock(return_value=b"\x89PNG" + pid.encode()))
                   for pid in ("docker-icon-manager", "fnos-app-icons", "compose-icons")}
        for source, expected in (("compose", "compose-icons"), ("app", "fnos-app-icons"),
                                 ("hd", "docker-icon-manager"), ("dash", "docker-icon-manager"),
                                 ("", "docker-icon-manager")):
            for p in patches.values():
                p.icon_bytes.reset_mock()
            h = handler(path="/api/docker-icon")
            with patch.object(server._patch, "get", side_effect=patches.get):
                h._api("GET", "/api/docker-icon", {"source": source, "name": "emby"})
            for pid, p in patches.items():
                if pid == expected:
                    p.icon_bytes.assert_called_once()
                else:
                    p.icon_bytes.assert_not_called()
        for p in patches.values():
            p.icon_bytes.reset_mock()
        patches["compose-icons"].icon_bytes.return_value = None
        h = handler(path="/api/docker-icon")
        with patch.object(server._patch, "get", side_effect=patches.get):
            h._api("GET", "/api/docker-icon", {"source": "compose", "name": "emby"})
        self.assertEqual(h.json.call_args.args[0], 404)
        patches["docker-icon-manager"].icon_bytes.assert_not_called()

    def test_upload_paths_have_larger_body_limit(self):
        for path in server.Handler.UPLOAD_PATHS:
            self.assertEqual(handler(path=path)._body_limit(path), 8 * 1024 * 1024)
        self.assertEqual(handler()._body_limit("/api/config"), 1024 * 1024)
        self.assertEqual(handler()._body_limit(
            "/api/patch-custom/music-artist-enhancer/diagnose"), 1024 * 1024)
        big = str(3 * 1024 * 1024)
        h = handler(path="/api/patch-custom/docker-icon-manager/upload", **{"Content-Length": big})
        self.assertTrue(h._prepare_body("/api/patch-custom/docker-icon-manager/upload"))
        h = handler(**{"Content-Length": big})
        self.assertFalse(h._prepare_body("/api/config"))
        self.assertEqual(h.json.call_args.args[0], 413)

    def test_backup_in_use_cannot_be_deleted(self):
        for method, path in (("DELETE", "/api/backups/rec-1"),
                             ("POST", "/api/backups/rec-1/delete")):
            h = handler(path=path)
            with patch.object(server._backup, "in_use_by", return_value="emby-poster-sync"), \
                 patch.object(server._backup, "delete_record") as delete:
                h._api(method, path, {})
                delete.assert_not_called()
            self.assertEqual(h.json.call_args.args[0], 409)
        h = handler(path="/api/backups/rec-2")
        with patch.object(server._backup, "in_use_by", return_value=None), \
             patch.object(server._backup, "delete_record", return_value=True) as delete:
            h._api("DELETE", "/api/backups/rec-2", {})
        delete.assert_called_once_with("rec-2")
        self.assertEqual(h.json.call_args.args[0], 200)

    def test_backup_list_marks_in_use_records(self):
        from types import SimpleNamespace
        def rec(bid, reverted=False):
            return SimpleNamespace(backup_id=bid, patch_id="p", created_at="", reason="", items=[1],
                                   applied=True, reverted=reverted, phase="", applied_at="",
                                   reverted_at="")
        h = handler(path="/api/backups")
        state = {"patches": {"poster-search-all-langs": {"backup_id": "rec-1"},
                             "danmaku": {"backup_id": "rec-3"}, "x": "bad"}}
        with patch.object(server._backup, "list_records",
                          return_value=[rec("rec-1"), rec("rec-2"), rec("rec-3", reverted=True)]), \
             patch.object(server._store.STATE, "get", side_effect=lambda k, d=None: state.get(k, d)):
            h._api("GET", "/api/backups", {})
        rows = {r["backup_id"]: r["in_use_by"] for r in h.json.call_args.args[1]["backups"]}
        self.assertEqual(rows, {"rec-1": "poster-search-all-langs", "rec-2": None, "rec-3": None})
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _ui_loader as ui_loader
        ui = ui_loader.load_ui_bundle()
        self.assertIn("b.in_use_by", ui)


# ---- P2 音乐跨源 / 跨站 GET -----------------------------------------------------------
class CrossSiteTests(unittest.TestCase):
    MUSIC = "/api/patch-custom/music-artist-enhancer/"

    def test_music_cors_only_for_paths_used_by_injected_script(self):
        script = (ROOT / "app" / "ui" / "music_enhancer.js").read_text(encoding="utf-8")
        import re
        used = set(re.findall(r"\$\{API_BASE\}/([a-z0-9-]+)", script))
        self.assertTrue(used)
        for sub in used:
            self.assertTrue(server.Handler._is_cors_allowed(self.MUSIC + sub), sub)
        for sub in ("diagnose", "refresh-metadata", "metadata-drift", "align-status"):
            self.assertFalse(server.Handler._is_cors_allowed(self.MUSIC + sub), sub)

    def test_foreign_music_origin_cannot_call_non_whitelisted_write(self):
        with patch.object(server._store.CONFIG, "get", side_effect=personal), \
             patch.object(server, "_trusted_host", return_value=True):
            h = handler(path=self.MUSIC + "refresh-metadata", origin="http://nas.test:5666")
            self.assertFalse(h._authorize_api("POST", self.MUSIC + "refresh-metadata"))
            h = handler(path=self.MUSIC + "save-cover", origin="http://nas.test:5666")
            self.assertTrue(h._authorize_api("POST", self.MUSIC + "save-cover"))

    def test_cross_site_get_is_rejected_in_personal_mode(self):
        drift = self.MUSIC + "metadata-drift"
        with patch.object(server._store.CONFIG, "get", side_effect=personal), \
             patch.object(server, "_trusted_host", return_value=True):
            # <img> 不带 Origin，但带 Sec-Fetch-Site
            for site in ("cross-site", "same-site"):
                h = handler(path=drift, **{"Sec-Fetch-Site": site})
                self.assertFalse(h._authorize_api("GET", drift), site)
                self.assertEqual(h.json.call_args.args[0], 403)
            # 跨源 fetch 带 Origin
            h = handler(path=drift, origin="http://evil.test")
            self.assertFalse(h._authorize_api("GET", drift))
            # 面板自身、命令行
            h = handler(path=drift, origin="http://nas.test:18080", **{"Sec-Fetch-Site": "same-origin"})
            self.assertTrue(h._authorize_api("GET", drift))
            self.assertTrue(handler(path=drift)._authorize_api("GET", drift))
            # 注入脚本（白名单源的 CORS 请求）
            h = handler(path=self.MUSIC + "missing-years", origin="http://nas.test:5666",
                        **{"Sec-Fetch-Site": "same-site"})
            self.assertTrue(h._authorize_api("GET", self.MUSIC + "missing-years"))
            # 公开接口（被页面当 <img> 使用）不受影响
            h = handler(path="/api/docker-icon", **{"Sec-Fetch-Site": "same-site"})
            self.assertTrue(h._authorize_api("GET", "/api/docker-icon"))

    def test_pinned_fn_connect_host_disables_suffix_wildcard(self):
        config = {"require_admin_token": False, "allowed_hosts": ""}
        with patch.object(server._store.CONFIG, "get",
                          side_effect=lambda k, d=None: config.get(k, d)):
            self.assertTrue(server._trusted_host("anyone.fnos.net"))
            config["allowed_hosts"] = "mine.fnos.net"
            self.assertTrue(server._trusted_host("mine.fnos.net"))
            self.assertTrue(server._trusted_host("MINE.fnos.net:443"))
            self.assertFalse(server._trusted_host("attacker.fnos.net"))
            self.assertFalse(server._trusted_host("attacker.fnnas.net"))
            self.assertTrue(server._trusted_host("192.168.1.2:18080"))


# ---- P2 会话撤销 -----------------------------------------------------------------
class LogoutTests(TempDataMixin, unittest.TestCase):
    def test_logout_revokes_current_session_server_side(self):
        token = "k" * 43
        revoke_file = self.make_tmp() / "revoked_sessions.json"
        session = server._session_value(token)
        other = server._session_value(token, int(time.time()) - 5)
        with patch.object(server, "SESSION_REVOKE_FILE", revoke_file), \
             patch.object(server, "_admin_token", return_value=token):
            self.assertTrue(server._valid_session(token, session))
            h = handler(path="/api/auth/logout", Cookie=f"{server.SESSION_COOKIE}={session}")
            h._api("POST", "/api/auth/logout", {})
            self.assertEqual(h._send.call_args.args[0], 200)
            self.assertIn("Max-Age=0", h._send.call_args.kwargs["extra"]["Set-Cookie"])
            self.assertFalse(server._valid_session(token, session))
            self.assertTrue(server._valid_session(token, other))
            self.assertEqual(revoke_file.stat().st_mode & 0o777, 0o600)


# ---- P2 SIGTERM 与中断事务 ---------------------------------------------------------
class SigtermTests(unittest.TestCase):
    def test_sigterm_runs_on_stop_and_closes_server(self):
        fake = Mock()
        fake.meta.id = "service"
        fake.meta.default_enabled = False
        httpd = Mock()
        httpd.server_address = ("0.0.0.0", 1)
        httpd.serve_forever.side_effect = lambda: os.kill(os.getpid(), signal.SIGTERM) or time.sleep(2)
        before = signal.getsignal(signal.SIGTERM)
        with patch.dict(os.environ, {"FNTOOLS_TEST_MODE": "0"}), \
             patch.object(server.env, "ensure_dirs"), \
             patch.object(server, "_ensure_auth_artifacts"), \
             patch.object(server, "report_interrupted_transactions"), \
             patch("clients.media.MediaClient"), \
             patch("clients.media.discover_local_token", return_value=None), \
             patch.object(server._store.CONFIG, "get", return_value=""), \
             patch.object(server._store.STATE, "get", return_value=True), \
             patch.object(server._store.STATE, "read_error", ""), \
             patch.object(server._patch, "load_patches", return_value=[]), \
             patch.object(server._patch, "all_patches", return_value=[fake]), \
             patch.object(server._patch, "status_of", return_value=Mock(enabled=False, details={})), \
             patch.object(server._patch, "build_ctx"), \
             patch.object(server._store, "patch_state", return_value={}), \
             patch.object(server, "health_loop", lambda: None), \
             patch.object(server, "version_watch_loop", lambda: None), \
             patch.object(server, "make_server", return_value=httpd):
            started = time.monotonic()
            server.serve(1)
        self.assertLess(time.monotonic() - started, 1.5)
        fake.on_stop.assert_called_once()
        httpd.server_close.assert_called_once()
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_interrupted_transactions_are_reported(self):
        rec = Mock(backup_id="b1", patch_id="p1", phase="pending", items=[1, 2])
        with patch.object(server._backup, "interrupted_records", return_value=[rec]), \
             patch.object(server._log, "warn") as warn, \
             patch.object(server._log, "audit") as audit:
            server.report_interrupted_transactions()
        self.assertEqual(server._INTERRUPTED["count"], 1)
        self.assertIn("b1", warn.call_args.args[0])
        audit.assert_called_once()
        h = handler(path="/api/health")
        with patch.object(server.env, "version_drift", return_value=(False, "")):
            h._api("GET", "/api/health", {})
        self.assertEqual(h.json.call_args.args[1]["interrupted_backups"], 1)
        server._INTERRUPTED.update(count=0, ids=[])


# ---- P0#3 卸载回滚时机 -------------------------------------------------------------
class UninstallLifecycleTests(TempDataMixin, unittest.TestCase):
    """在沙箱里执行卸载脚本；fntools 与 cmd/main 都换成记录参数的桩，绝不触碰真实补丁。"""

    def setUp(self):
        self.root = self.make_tmp()
        self.cmd = self.root / "cmd"
        self.cmd.mkdir()
        for name in ("_common.sh", "uninstall_init", "uninstall_callback"):
            (self.cmd / name).write_text((ROOT / "cmd" / name).read_text(encoding="utf-8"))
        self.calls = self.root / "calls.log"
        (self.cmd / "main").write_text(f'#!/bin/bash\necho "main $*" >> "{self.calls}"\n')
        self.app = self.root / "target"
        bin_dir = self.app / "server" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "fntools").write_text(
            f'import sys\nopen({str(self.calls)!r}, "a").write("fntools " + " ".join(sys.argv[1:]) + "\\n")\n'
            'print("跳过: /usr/trim/www/x.js —— 文件在补丁应用后被外部修改")\n'
            'sys.exit(1)\n')
        self.data = self.root / "var"

    def run_script(self, name, status, app_dest=None, manifest=None):
        run_env = {k: v for k, v in os.environ.items() if not k.startswith("TRIM_")}
        run_env.update(TRIM_APPDEST=str(app_dest or self.app), TRIM_PKGVAR=str(self.data),
                       FNTOOLS_UNINSTALL_WAIT="0", FNTOOLS_UNINSTALL_DISAPPEAR_WAIT="0",
                       FNTOOLS_UNINSTALL_FOREGROUND="1",
                       FNTOOLS_SKIP_HOST_CLEANUP="1",
                       FNTOOLS_APP_MANIFEST=str(manifest or self.root / "no-such-manifest"))
        if status is not None:
            run_env["TRIM_APP_STATUS"] = status
        result = subprocess.run(["bash", str(self.cmd / name)], env=run_env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def calls_made(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def log(self):
        return (self.data / "logs" / "uninstall.log").read_text(encoding="utf-8")

    def test_real_uninstall_rolls_back_from_copied_runner_without_force(self):
        self.run_script("uninstall_init", "UNINSTALL")
        calls = self.calls_made()
        self.assertEqual(calls, ["fntools rollback-all"])
        log = self.log()
        self.assertIn("TRIM_APP_STATUS: UNINSTALL", log)
        self.assertIn("x.js", log)                       # 未回滚的漂移文件写进日志
        self.assertIn("rollback-all --force", log)
        self.assertTrue((self.data / ".uninstall_rollback_done").exists())
        self.assertEqual(list(self.data.glob(".uninstall-runner*")), [])   # 回滚完清理副本

        self.run_script("uninstall_callback", "UNINSTALL", app_dest=self.root / "gone")
        self.assertEqual(self.calls_made().count("fntools rollback-all"), 1)
        self.assertFalse((self.data / ".uninstall_rollback_done").exists())
        self.assertIn("回滚已由 uninstall_init 安排", self.log())

    def test_rollback_runs_even_after_program_dir_is_deleted(self):
        # 真实时序：init 之后平台立即删除程序目录，回滚靠复制到数据目录的副本
        script = (self.cmd / "uninstall_init").read_text(encoding="utf-8")
        hook = 'if [ "${FOREGROUND}" = "1" ]; then'
        (self.cmd / "uninstall_init").write_text(
            script.replace(hook, f'rm -rf "{self.app}"\n                {hook}', 1))
        self.run_script("uninstall_init", "UNINSTALL")
        self.assertFalse(self.app.exists())
        self.assertEqual(self.calls_made(), ["fntools rollback-all"])

    def test_upgrade_reinstall_keeps_patches(self):
        # 实机：升级时 uninstall_init 同样收到 TRIM_APP_STATUS=UNINSTALL，随后应用被重新安装
        manifest = self.root / "manifest"
        manifest.write_text("version = 9.9.9\n")
        self.run_script("uninstall_init", "UNINSTALL", manifest=manifest)
        self.assertEqual(self.calls_made(), [])
        self.assertIn("保留已应用的补丁，不回滚", self.log())
        self.assertEqual(list(self.data.glob(".uninstall-runner*")), [])

    def test_upgrade_flow_never_rolls_back(self):
        for status in ("UPGRADE", None):
            self.run_script("uninstall_init", status)
            self.run_script("uninstall_callback", status)
        self.assertEqual(self.calls_made(), [])
        self.assertIn("TRIM_APP_STATUS: （未设置）", self.log())
        self.assertIn("TRIM_APP_STATUS: UPGRADE", self.log())

    def test_callback_fallback_when_init_did_not_run(self):
        self.run_script("uninstall_callback", "UNINSTALL")
        self.assertEqual(self.calls_made(), ["fntools rollback-all"])

    def test_all_lifecycle_scripts_log_app_status(self):
        for name in ("install_init", "install_callback", "upgrade_init", "upgrade_callback",
                     "uninstall_init", "uninstall_callback", "config_init", "config_callback"):
            self.assertIn("TRIM_APP_STATUS", (ROOT / "cmd" / name).read_text(encoding="utf-8"), name)


class DeployPackageCheckTests(unittest.TestCase):
    def test_deploy_checks_package_for_dev_files_and_tokens(self):
        text = (ROOT / "tools" / "deploy.sh").read_text(encoding="utf-8")
        for needle in ("tests", "tools", r"\.pytest_cache", "admin_token", r"\.pyc$", "app.tgz"):
            self.assertIn(needle, text)

    def test_deploy_supports_install_flag_and_valid_bash_syntax(self):
        deploy_path = ROOT / "tools" / "deploy.sh"
        text = deploy_path.read_text(encoding="utf-8")
        self.assertIn("--install", text)
        self.assertIn("appcenter-cli install-local", text)
        self.assertIn("TRIM_PKGVAR=", text, "远程测试必须注入隔离的 TRIM_PKGVAR，避免污染宿主数据目录")
        res = subprocess.run(["bash", "-n", str(deploy_path)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
