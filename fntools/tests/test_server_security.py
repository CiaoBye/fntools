"""Security and failed-sync regressions without network or NAS access."""

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

import server
from clients.emby import EmbyClient, EmbyFetchError
from patches.emby_poster_sync import EmbyPosterSync


TOKEN = "a" * 43


def token_mode_config(key, default=None):
    return {"require_admin_token": "true",
            "media_base": "http://127.0.0.1:5666"}.get(key, default)


def handler(*, origin="", authorization="", cookie="", path="/api/config"):
    h = server.Handler.__new__(server.Handler)
    h.headers = {"Host": "nas.test:18080", "Origin": origin,
                 "Authorization": authorization, "Cookie": cookie}
    h.path = path
    h.json = Mock()
    return h


class ApiAuthTests(unittest.TestCase):
    def setUp(self):
        active = patch.object(server, "_admin_token", return_value=TOKEN)
        active.start()
        self.addCleanup(active.stop)
        required = patch.object(server, "_admin_auth_required", return_value=True)
        required.start()
        self.addCleanup(required.stop)

    def test_personal_mode_has_no_login_but_rejects_foreign_browser_writes(self):
        with patch.object(server, "_admin_auth_required", return_value=False), \
             patch.object(server, "_trusted_host", return_value=True), \
             patch.object(server, "_admin_token", side_effect=AssertionError("不应读取令牌")):
            self.assertTrue(handler()._authorize_api("GET", "/api/config"))
            self.assertTrue(handler()._authorize_api("POST", "/api/config"))
            self.assertTrue(handler(origin="http://nas.test:18080")._authorize_api(
                "POST", "/api/config"))
            foreign = handler(origin="http://evil.test:18080")
            self.assertFalse(foreign._authorize_api("POST", "/api/config"))
            self.assertEqual(foreign.json.call_args.args[0], 403)

    def test_personal_mode_rejects_untrusted_host_names(self):
        """DNS 重绑定时 Origin 与 Host 同为攻击者域名，必须按主机名拒绝。"""
        config = {"require_admin_token": False, "allowed_hosts": "files.example"}
        with patch.object(server, "_admin_auth_required", return_value=False), \
             patch.object(server._store.CONFIG, "get",
                          side_effect=lambda key, default=None: config.get(key, default)), \
             patch.object(server.socket, "gethostname", return_value="AyuanFN"):
            rebound = handler(origin="http://evil.example:18080")
            rebound.headers["Host"] = "evil.example:18080"
            self.assertFalse(rebound._authorize_api("POST", "/api/config"))
            self.assertEqual(rebound.json.call_args.args[0], 403)
            for host in ("192.168.31.100:18080", "[::1]:18080", "localhost:18080",
                         "ayuanfn:18080", "AyuanFN.local:18080", "abc.fnos.net",
                         "files.example:18080"):
                h = handler()
                h.headers["Host"] = host
                self.assertTrue(h._authorize_api("GET", "/api/config"), host)

    def test_public_config_masks_webhook_token(self):
        with patch.object(server._store.CONFIG, "all",
                          return_value={"webhook_token": "w" * 24}):
            cfg = server.public_config()
        self.assertNotEqual(cfg["webhook_token"], "w" * 24)
        self.assertTrue(cfg["webhook_token_set"])

    def test_admin_api_requires_credential(self):
        h = handler()
        self.assertFalse(h._authorize_api("GET", "/api/config"))
        self.assertEqual(h.json.call_args.args[0], 401)
        self.assertTrue(h._authorize_api("GET", "/api/health"))
        self.assertTrue(h._authorize_api(
            "GET", "/api/patch-custom/music-artist-enhancer/script.js"))

    def test_session_endpoint_issues_http_only_cookie_only_for_valid_bearer(self):
        h = handler(authorization="Bearer " + TOKEN)
        h.connection = Mock()
        h._send = Mock()
        h._api("POST", "/api/auth/session", {})
        code, payload = h._send.call_args.args[:2]
        cookie = h._send.call_args.kwargs["extra"]["Set-Cookie"]
        self.assertEqual((code, payload), (200, b'{"ok":true}'))
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Path=/api/", cookie)
        self.assertNotIn(TOKEN, cookie)

        invalid = handler(authorization="Bearer wrong")
        invalid._send = Mock()
        invalid._api("POST", "/api/auth/session", {})
        self.assertEqual(invalid.json.call_args.args[0], 401)
        invalid._send.assert_not_called()

    def test_session_cookie_expires_server_side(self):
        now = int(time.time())
        self.assertTrue(server._valid_session(TOKEN, server._session_value(TOKEN, now)))
        self.assertFalse(server._valid_session(
            TOKEN, server._session_value(TOKEN, now - 86401)))
        self.assertFalse(server._valid_session(TOKEN, "9" * 10000 + ".bad"))

    def test_bearer_cli_and_cookie_origin_policy(self):
        bearer = handler(authorization="Bearer " + TOKEN)
        self.assertTrue(bearer._authorize_api("POST", "/api/config"))

        cookie = server.SESSION_COOKIE + "=" + server._session_value(TOKEN)
        same = handler(origin="http://nas.test:18080", cookie=cookie)
        self.assertTrue(same._authorize_api("POST", "/api/config"))

        foreign = handler(origin="http://evil.test:18080", cookie=cookie)
        self.assertFalse(foreign._authorize_api("POST", "/api/config"))
        self.assertEqual(foreign.json.call_args.args[0], 403)

        media = handler(origin="http://nas.test:5666", cookie=cookie,
                        path="/api/patch-custom/music-artist-enhancer/save-cover")
        with patch.object(server._store.CONFIG, "get", side_effect=token_mode_config):
            self.assertTrue(media._authorize_api(
                "POST", "/api/patch-custom/music-artist-enhancer/save-cover"))
            self.assertFalse(media._authorize_api("POST", "/api/config"))

        film = handler(origin="http://nas.test:8005", cookie=cookie,
                       path="/api/patch-custom/poster-search-all-langs/images")
        with patch.object(server._store.CONFIG, "get", side_effect=token_mode_config), \
             patch.object(server, "_film_browser_port", return_value=8005):
            self.assertTrue(film._authorize_api(
                "POST", "/api/patch-custom/poster-search-all-langs/images"))
            self.assertFalse(film._authorize_api("POST", "/api/config"))
            self.assertFalse(film._authorize_api(
                "POST", "/api/patch-custom/music-artist-enhancer/save-cover"))

    def test_origin_and_bearer_edge_cases_are_rejected(self):
        """空 Host、含 user@host 的 Host、以及畸形 Bearer 头均不得绕过来源或鉴权校验。"""
        with patch.object(server._store.CONFIG, "get", return_value="http://127.0.0.1:5666"):
            no_host = handler(origin="http://:5666")
            no_host.headers["Host"] = ""
            self.assertIsNone(no_host._poster_origin())
            self.assertFalse(no_host._same_origin())

            userinfo_host = handler(origin="http://nas.test:18080")
            userinfo_host.headers["Host"] = "evil@nas.test:18080"
            self.assertFalse(userinfo_host._same_origin())
            self.assertIsNone(userinfo_host._poster_origin())

        self.assertEqual(server._extract_bearer({"Authorization": "Bearer   " + TOKEN + "  "}), TOKEN)
        self.assertEqual(server._extract_bearer({"Authorization": "bearer " + TOKEN}), TOKEN)
        self.assertEqual(server._extract_bearer({"Authorization": "Basic abc"}), "")

    def test_admin_token_file_enforces_0600_and_rejects_symlinks_and_cli_creates_artifacts(self):
        import os
        import stat
        import subprocess
        import tempfile
        import threading

        with tempfile.TemporaryDirectory(prefix="fntools-tok-hardening-") as tmp_dir:
            tmp = Path(tmp_dir)
            tok_file = tmp / "admin_token"
            tok_file.write_text(TOKEN + "\n", encoding="ascii")
            tok_file.chmod(0o700)
            loaded = server._auth.read_or_create_admin_token(tok_file, threading.Lock())
            self.assertEqual(loaded, TOKEN)
            self.assertEqual(tok_file.stat().st_mode & 0o777, 0o600)

            link_file = tmp / "admin_token_link"
            link_file.symlink_to(tok_file)
            with self.assertRaises(OSError):
                server._auth.read_or_create_admin_token(link_file, threading.Lock())

            cli_dir = tmp / "cli_data"
            cli_dir.mkdir()
            run_env = {**os.environ, "TRIM_PKGVAR": str(cli_dir), "PYTHONDONTWRITEBYTECODE": "1"}
            res = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parents[1] / "app" / "server" / "bin" / "fntools"),
                 "config", "--set", "require_admin_token=true"],
                env=run_env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertNotIn((cli_dir / "admin_token").read_text(encoding="ascii").strip(), res.stdout)
            for fname in ("admin_token", ".auth_required"):
                p = cli_dir / fname
                self.assertTrue(p.is_file(), fname)
                st = p.lstat()
                self.assertTrue(stat.S_ISREG(st.st_mode))
                self.assertEqual(st.st_mode & 0o777, 0o600)

    def test_cookie_does_not_allow_unknown_cross_port(self):
        cookie = server.SESSION_COOKIE + "=" + server._session_value(TOKEN)
        h = handler(origin="http://nas.test:9999", cookie=cookie,
                    path="/api/patch-custom/music-artist-enhancer/save-cover")
        with patch.object(server._store.CONFIG, "get", side_effect=token_mode_config):
            self.assertFalse(h._authorize_api(
                "POST", "/api/patch-custom/music-artist-enhancer/save-cover"))

    def test_webhook_token_is_redacted_from_http_log(self):
        h = handler()
        h.address_string = Mock(return_value="127.0.0.1")
        with patch.object(server._log, "info") as log:
            h.log_message('"POST /hook/emby/secret123 HTTP/1.1" %s -', 200)
        line = log.call_args.args[0]
        self.assertNotIn("secret123", line)
        self.assertIn("<redacted>", line)

    def test_emby_test_cannot_reuse_saved_token_on_other_base(self):
        h = handler()
        h.read_json = Mock(return_value={"emby_url": "http://attacker.test:8096",
                                         "emby_token": "********"})
        with patch.object(server._store.CONFIG, "all", return_value={
                "emby_url": "http://emby.test:8096", "emby_token": "saved-secret"}), \
                patch("clients.emby.EmbyClient") as client:
            h._api("POST", "/api/test/emby", {})
            client.assert_not_called()
        self.assertEqual(h.json.call_args.args[0], 400)

        h.read_json.return_value = {"emby_url": "http://attacker.test:8096",
                                    "emby_token": "fresh-token"}
        with patch.object(server._store.CONFIG, "all", return_value={
                "emby_url": "http://emby.test:8096", "emby_token": "saved-secret"}), \
                patch("clients.emby.EmbyClient") as client:
            client.return_value.test.return_value = (True, "ok")
            h._api("POST", "/api/test/emby", {})
            client.assert_called_once_with("http://attacker.test:8096", "fresh-token")

    def test_media_test_cannot_send_saved_token_to_other_base(self):
        h = handler()
        h.read_json = Mock(return_value={"media_base": "http://attacker.test:5666"})
        with patch.object(server._store.CONFIG, "all", return_value={
                "media_base": "http://127.0.0.1:5666", "media_token": "saved-secret"}), \
                patch("clients.media.MediaClient") as client:
            h._api("POST", "/api/test/media", {})
            client.assert_not_called()
        self.assertEqual(h.json.call_args.args[0], 400)

    def test_partial_backup_rollback_is_reported_incomplete(self):
        h = handler()
        h.read_json = Mock(return_value={})
        with patch.object(server._backup, "find_record", return_value=Mock()), \
                patch.object(server._backup.BackupManager, "rollback", return_value={
                    "restored": [], "removed": [], "skipped": [{"path": "/changed"}],
                    "errors": []}):
            h._api("POST", "/api/backups/test-id/rollback", {})
        self.assertFalse(h.json.call_args.args[1]["ok"])

    def test_rollback_all_reports_disable_failure(self):
        h = handler()
        h.read_json = Mock(return_value={"force": True})
        patch_obj = Mock()
        patch_obj.meta.id = "test-patch"
        with patch.object(server._patch, "all_patches", return_value=[patch_obj]), \
                patch.object(server._patch, "status_of", return_value=Mock(enabled=True)), \
                patch.object(server._patch, "disable", return_value=Mock(
                    to_dict=lambda: {"ok": False, "message": "partial"})) as disable, \
                patch.object(server._backup, "rollback_all", return_value=[]), \
                patch.object(server._store, "patch_state", return_value={"enabled": True}), \
                patch.object(server._patch._bind_mount, "mounted_targets", return_value=[]):
            h._api("POST", "/api/rollback-all", {})
        disable.assert_called_once_with(patch_obj, force=True)
        self.assertFalse(h.json.call_args.args[1]["ok"])


class EmbyFailureTests(unittest.TestCase):
    def test_strict_items_distinguishes_http_failure_from_empty_library(self):
        client = EmbyClient("http://emby.test", "token")
        client.api = Mock(return_value=(False, None, "HTTP 503"))
        self.assertEqual(client.items(), [])
        with self.assertRaises(EmbyFetchError):
            client.items(strict=True)
        client.api.return_value = (True, {"Items": []}, "")
        self.assertEqual(client.items(strict=True), [])
        client.api.return_value = (True, {"Items": [{}]}, "")
        with self.assertRaises(EmbyFetchError):
            client.items(strict=True)
        client.api.return_value = (True, {"Items": [{"Id": "1"}],
                                          "TotalRecordCount": 2}, "")
        with self.assertRaises(EmbyFetchError):
            client.items(strict=True)

    def test_strict_items_reads_every_page(self):
        client = EmbyClient("http://emby.test", "token")
        client.api = Mock(side_effect=[
            (True, {"Items": [{"Id": "1"}], "TotalRecordCount": 2}, ""),
            (True, {"Items": [{"Id": "2"}], "TotalRecordCount": 2}, ""),
        ])
        items = client.items(strict=True, limit=1)
        self.assertEqual([item.id for item in items], ["1", "2"])
        self.assertEqual(client.api.call_args_list[1].args[1]["StartIndex"], 1)

    def test_poll_retains_baseline_on_error_or_unexpected_empty_list(self):
        worker = EmbyPosterSync()
        emby = Mock()
        emby.virtual_folders.return_value = []
        media = Mock()
        media.mdb_libraries.return_value = []
        state = {"emby_tags": {"old": {"tags": {"Primary": "old"}}}}
        with patch.object(worker, "_emby", return_value=emby), \
                patch.object(worker, "_media", return_value=media), \
                patch.object(server._store.CONFIG, "all", return_value={}), \
                patch.object(server._store, "patch_state", return_value=state), \
                patch.object(server._store, "set_patch_state") as save:
            emby.items.side_effect = EmbyFetchError("offline")
            self.assertFalse(worker.poll_once()["ok"])
            self.assertFalse(worker.poll_once(force=True)["ok"])
            emby.items.side_effect = None
            emby.items.return_value = []
            self.assertFalse(worker.poll_once()["ok"])
            self.assertEqual([call.kwargs for call in save.call_args_list], [
                {"last_scan_errors": [{"error": "offline"}]},
                {"last_scan_errors": [{"error": "offline"}]},
                {"last_scan_errors": [{"error": "Emby 意外返回空媒体库"}]},
            ])

    def test_force_route_does_not_clear_baseline_before_scan(self):
        worker = EmbyPosterSync()
        with patch.object(worker, "poll_once", return_value={"ok": False}) as poll, \
                patch.object(server._store, "set_patch_state") as save:
            code, body = worker.handle_request("POST", "/poll", {"force": True})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        poll.assert_called_once_with(dry_run=False, ignore_first_run=True, force=True)
        save.assert_not_called()

    def test_disabled_webhook_never_fetches_or_writes(self):
        worker = EmbyPosterSync()
        payload = {"Event": "item.updated", "Item": {"Id": "123", "Type": "Movie"}}
        with patch.object(worker, "_emby") as emby, \
                patch.object(server._store, "patch_state", return_value={"enabled": False}), \
                patch.object(server._store.CONFIG, "get", return_value=True):
            result = worker.handle_webhook(payload)
            self.assertFalse(result["ok"])
            emby.assert_not_called()


if __name__ == "__main__":
    unittest.main()
