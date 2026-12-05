"""v0.9.6 Codex 二审复核问题全量闭合回归测试。

覆盖全部 12 项 P1 与 11 项 P2：全程使用临时目录、临时 SQLite 与受控桩对象，
不触碰宿主目录、现网挂载或外部网络。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

SERVER_DIR = Path(__file__).resolve().parents[1] / "app" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from clients import container_icon_probe as probe  # noqa: E402
from clients import docker_api  # noqa: E402
from clients import emby as emby_mod  # noqa: E402
from clients import icon_library  # noqa: E402
from clients import media as media_mod  # noqa: E402
from clients.docker_api import ContainerInfo  # noqa: E402
from core import backup as backup_mod  # noqa: E402
from core import bind_mount  # noqa: E402
from core import docker_web_mount  # noqa: E402
from core import patch as patch_mod  # noqa: E402
from core import store as store_mod  # noqa: E402
from patches import compose_icons as ci_mod  # noqa: E402
from patches import docker_icon_manager as dim_mod  # noqa: E402
from patches import emby_poster_sync as eps_mod  # noqa: E402
from patches import music_artist_enhancer as mae_mod  # noqa: E402
from patches import music_lyrics_refresh as mlr_mod  # noqa: E402
import server as server_mod  # noqa: E402

VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _make_valid_png(w: int = 8, h: int = 8) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + b"\x80\x80\x80\xff" * w for _ in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _make_png_without_idat() -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 8, 8, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


class BatchASecurityBackupAndLifecycleTests(unittest.TestCase):
    """覆盖 P1-1 / P1-3 / P1-4 / P1-7 / P1-9 / P1-10 / P1-11 与服务端鉴权 P2。"""

    def test_p1_1_auth_sentinel_written_on_save_and_fail_closed_cases(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-auth-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = store_mod.Store(tmp / "config.json", {"require_admin_token": False})
        sentinel = tmp / ".auth_required"
        with patch.object(server_mod._store, "CONFIG", cfg), \
             patch.object(server_mod.env, "DATA_ROOT", tmp), \
             patch.object(server_mod.env, "DATA_ROOT_DRIFTED", False):
            # 1. 开启令牌模式时立即落盘哨兵（无需等首次 HTTP 请求）
            cfg.set("require_admin_token", True)
            self.assertTrue(sentinel.exists())
            self.assertTrue(server_mod._admin_auth_required())

            # 2. 首次请求前丢失 config.json -> 哨兵存在，仍要求令牌
            (tmp / "config.json").unlink()
            self.assertTrue(server_mod._admin_auth_required())

            # 3. 已有哨兵但 config.json 退化为 {} -> 仍要求令牌
            (tmp / "config.json").write_text("{}", encoding="utf-8")
            self.assertTrue(server_mod._admin_auth_required())

            # 4. require_admin_token 畸形（null / 非法字符串 / 列表）-> 仍要求令牌
            (tmp / "config.json").write_text(json.dumps({"require_admin_token": None}), encoding="utf-8")
            self.assertTrue(server_mod._admin_auth_required())
            (tmp / "config.json").write_text(json.dumps({"require_admin_token": "malformed"}), encoding="utf-8")
            self.assertTrue(server_mod._admin_auth_required())
            (tmp / "config.json").write_text(json.dumps({"require_admin_token": []}), encoding="utf-8")
            self.assertTrue(server_mod._admin_auth_required())

            # 5. 仅在合法显式关闭令牌模式后清除哨兵并返回 False
            cfg.set("require_admin_token", False)
            self.assertFalse(sentinel.exists())
            self.assertFalse(server_mod._admin_auth_required())

    def test_p1_3_commit_discovered_media_token_rejects_stale_address_or_cleared_token(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-tok-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = store_mod.Store(tmp / "config.json", {
            "media_base": "http://127.0.0.1:5666",
            "media_token": "",
        })
        with patch.object(store_mod, "CONFIG", cfg):
            # 并发中用户把地址改成了另一台主机并清空凭据
            cfg.update({"media_base": "http://10.0.0.9:5666", "media_token": ""})
            committed = store_mod.commit_discovered_media_token(
                "http://127.0.0.1:5666", "old-local-token", expected_old_token=""
            )
            self.assertFalse(committed)
            self.assertEqual(cfg.get("media_token"), "")

            # 地址相同，但用户在探测期间把旧 token 清空了
            cfg.update({"media_base": "http://127.0.0.1:5666", "media_token": ""})
            committed2 = store_mod.commit_discovered_media_token(
                "http://127.0.0.1:5666", "refreshed-token", expected_old_token="previous-token"
            )
            self.assertFalse(committed2)
            self.assertEqual(cfg.get("media_token"), "")

            # 地址与旧凭据均匹配时才原子写入
            committed3 = store_mod.commit_discovered_media_token(
                "http://127.0.0.1:5666", "fresh-local-token", expected_old_token=""
            )
            self.assertTrue(committed3)
            self.assertEqual(cfg.get("media_token"), "fresh-local-token")

    def test_p1_4_save_artist_cover_and_patch_lock_order_no_abba_deadlock(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-lock-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        db = tmp / "music.db"
        cover_root = tmp / "cover" / "artist"
        cover_root.mkdir(parents=True)
        artist_dir = tmp / "media" / "Jay"
        album_dir = artist_dir / "Album1"
        album_dir.mkdir(parents=True)
        audio = album_dir / "song.flac"
        audio.write_bytes(b"fLaC")
        conn = sqlite3.connect(str(db))
        conn.executescript("""
            CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT, cover_guid TEXT, updated_at TEXT);
            CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE track (id INTEGER PRIMARY KEY, album_id INTEGER, audio_file_id INTEGER);
            CREATE TABLE track_artist (track_id INTEGER, artist_id INTEGER, sort_index INTEGER);
            CREATE TABLE album_artist (album_id INTEGER, artist_id INTEGER);
        """)
        conn.execute("INSERT INTO artist VALUES (1, 'g-jay', 'Jay', '', '')")
        conn.execute("INSERT INTO audio_file VALUES (1, ?)", (str(audio),))
        conn.execute("INSERT INTO track VALUES (1, 1, 1)")
        conn.execute("INSERT INTO track_artist VALUES (1, 1, 0)")
        conn.commit()
        conn.close()

        patch_obj = mae_mod.MusicArtistEnhancer()
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def writer():
            try:
                barrier.wait(timeout=3)
                for _ in range(8):
                    patch_obj.save_artist_cover(artist_id=1, image_bytes=VALID_JPEG, save_local=True)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def patch_toggler():
            try:
                barrier.wait(timeout=3)
                for _ in range(15):
                    with backup_mod.OPERATIONS, mae_mod._music_write_lock:
                        time.sleep(0.002)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        with patch.object(patch_obj, "_find_music_db", return_value=db), \
             patch.object(patch_obj, "_find_cover_root", return_value=cover_root), \
             patch.object(backup_mod.env, "BACKUP_DIR", tmp / "backups"), \
             patch.object(mae_mod._store, "CONFIG", store_mod.Store(tmp / "cfg.json", {"save_local_artist_jpg": True})):
            t1 = threading.Thread(target=writer)
            t2 = threading.Thread(target=patch_toggler)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            self.assertFalse(t1.is_alive(), "检测到 save_artist_cover 死锁")
            self.assertFalse(t2.is_alive(), "检测到补丁启停锁死锁")
            self.assertEqual(errors, [])

    def test_p1_7_multifile_enable_A_partial_upgrade_reapply_B_disable_leaves_no_A_token(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-mf-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        web = tmp / "static"
        static_sub = web / "static"
        static_sub.mkdir(parents=True)
        index_html = web / "index.html"
        index_html.write_text("<html><head></head><body>v1</body></html>", encoding="utf-8")
        cfg_json = static_sub / "custom.json"
        js_file = static_sub / "custom.js"

        class MultiFileUpgradePatch(patch_mod.Patch):
            meta = patch_mod.PatchMeta(id="test-p1-7-multifile", name="测试部分升级合并", mode="inject")

            def apply(self, ctx):
                ctx.write(js_file, "// custom script\n")
                ctx.write(cfg_json, json.dumps({"endpoint": ctx.settings["endpoint"]}))
                html = index_html.read_text(encoding="utf-8")
                if "<!-- M -->" not in html:
                    ctx.write(index_html, html.replace("</body>", "<!-- M --></body>"))
                return patch_mod.ApplyResult(ok=True, message="ok")

            def revert(self, ctx):
                if index_html.is_file():
                    html = index_html.read_text(encoding="utf-8").replace("<!-- M -->", "")
                    backup_mod.atomic_write(index_html, html)
                return patch_mod.ApplyResult(ok=True, message="ok")

            def rollback_drift_filter(self, ctx):
                html = index_html.read_text(encoding="utf-8")
                if "<!-- M -->" not in html:
                    loc = index_html.parent.resolve() / index_html.name
                    return lambda _item, path: (path.parent.resolve() / path.name) == loc
                return None

        cfg = store_mod.Store(tmp / "config.json", {
            "endpoint": "https://a.example.com/secret-token-A",
        })
        state = store_mod.Store(tmp / "state.json", {"patches": {}})
        tp = MultiFileUpgradePatch()

        with patch.object(backup_mod.env, "BACKUP_DIR", tmp / "backups"), \
             patch.object(patch_mod._store, "STATE", state), \
             patch.object(patch_mod._store, "CONFIG", cfg), \
             patch.object(store_mod, "STATE", state), \
             patch.object(store_mod, "CONFIG", cfg):
            # 1. 启用 A
            r1 = patch_mod.enable(tp)
            self.assertTrue(r1.ok, r1.message)
            self.assertIn("secret-token-A", cfg_json.read_text(encoding="utf-8"))

            # 2. 模拟官方局部升级：仅覆写 index.html，custom.json 仍在磁盘
            index_html.write_text("<html><head></head><body>upgraded-v2</body></html>", encoding="utf-8")

            # 3. 切换地址到 B 并重新应用
            cfg.set("endpoint", "https://b.example.com/secret-token-B")
            r2 = patch_mod.enable(tp)
            self.assertTrue(r2.ok, r2.message)
            self.assertIn("secret-token-B", cfg_json.read_text(encoding="utf-8"))

            # 4. 停用：绝不能复活含 A 令牌的静态 JSON，且应恢复升级后的 v2 index.html
            r3 = patch_mod.disable(tp)
            self.assertTrue(r3.ok, r3.message)
            self.assertFalse(cfg_json.exists(), "停用后复活了旧的 custom.json")
            self.assertFalse(js_file.exists())
            self.assertEqual(index_html.read_text(encoding="utf-8"),
                             "<html><head></head><body>upgraded-v2</body></html>")

    def test_p1_9_backup_state_read_error_and_legacy_ancestor_chain_protection(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-bk-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        bk_root = tmp / "backups"
        bk_root.mkdir()
        target = tmp / "icon.png"
        target.write_bytes(b"v0-orig")

        st = store_mod.Store(tmp / "state.json", {"patches": {}})
        with patch.object(backup_mod.env, "BACKUP_DIR", bk_root), \
             patch.object(store_mod, "STATE", st):
            # 模拟历史单文件图标链：bk1(v0->v1, applied 未回滚) -> bk2(v1->v2, active)，无 source_backup_id
            bm1 = backup_mod.BackupManager("docker-icon-manager", reason="first")
            bm1.track(target)
            target.write_bytes(b"v1-mid")
            bm1.commit()

            bm2 = backup_mod.BackupManager("docker-icon-manager", reason="second")
            bm2.track(target)
            target.write_bytes(b"v2-cur")
            bm2.commit()

            # 以及被 superseded_by 指向活跃恢复点的已回滚祖先记录
            bm_sup = backup_mod.BackupManager("docker-icon-manager", reason="superseded")
            bm_sup.record.reverted = True
            bm_sup.record.meta = {"superseded_by": bm2.record.backup_id}
            bm_sup.record.save()

            st.set("patches", {"docker-icon-manager": {
                "enabled": True,
                "assignments": {"nginx": {"backup_id": bm_sup.record.backup_id}},
            }})

            owners = backup_mod.active_backup_owners()
            self.assertIn(bm_sup.record.backup_id, owners)
            self.assertIn(bm2.record.backup_id, owners)
            self.assertIn(bm1.record.backup_id, owners)
            self.assertEqual(backup_mod.in_use_by(bm1.record.backup_id), "docker-icon-manager")
            self.assertEqual(backup_mod.in_use_by(bm_sup.record.backup_id), "docker-icon-manager")
            removed_cnt = backup_mod.delete_reverted_records()
            self.assertEqual(removed_cnt, 0)
            self.assertTrue(bm_sup.record.path.exists())

            # state.json 损坏时拒绝删除任何已回滚记录
            bm3 = backup_mod.BackupManager("other", reason="unrelated")
            other_file = tmp / "other.txt"
            other_file.write_text("a", encoding="utf-8")
            bm3.track(other_file)
            other_file.write_text("b", encoding="utf-8")
            bm3.commit()
            bm3.rollback(force=True)
            (tmp / "state.json").write_text("{corrupt-json", encoding="utf-8")
            (tmp / "state.json.bak").unlink(missing_ok=True)
            self.assertEqual(backup_mod.in_use_by(bm3.record.backup_id), "state-unreadable")
            removed_err = backup_mod.delete_reverted_records()
            self.assertEqual(removed_err, 0)
            self.assertTrue(bm3.record.path.exists())

    def test_p1_10_bind_mount_refuses_to_unmount_third_party_mount(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-mnt-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        data_root = tmp / "fntools-var"
        data_root.mkdir()
        src = data_root / "patched.js"
        src.write_text("ok", encoding="utf-8")
        target = tmp / "official" / "app.js"
        target.parent.mkdir(parents=True)
        target.write_text("orig", encoding="utf-8")

        third_party = [{
            "mount_id": "42",
            "dev": "8:1",
            "root": "/etc/third-party/app.js",
            "mountpoint": str(target.resolve()),
        }]
        with patch.object(bind_mount, "_read_mount_entries", return_value=third_party), \
             patch.object(bind_mount, "_run_mount_cmd") as run_mock:
            ok1, msg1 = bind_mount.bind_mount_ro(src, target, owned_roots=(data_root,))
            ok2, msg2 = bind_mount.remount_replace(src, target, lambda _p: None, owned_roots=(data_root,))
            self.assertFalse(ok1)
            self.assertIn("不属于 FnTools", msg1)
            self.assertFalse(ok2)
            self.assertIn("不属于 FnTools", msg2)
            run_mock.assert_not_called()

    def test_p1_11_cmd_scripts_abort_rollback_when_flock_fails(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-cmd-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        flock_stub = bin_dir / "flock"
        flock_stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        flock_stub.chmod(0o755)
        py_called = tmp / "py_called"
        py_stub = bin_dir / "python3"
        py_stub.write_text(f"#!/bin/sh\ntouch '{py_called}'\nexit 0\n", encoding="utf-8")
        py_stub.chmod(0o755)

        appdest = tmp / "appdest"
        pkgvar = tmp / "pkgvar"
        (appdest / "server" / "bin").mkdir(parents=True)
        (appdest / "server" / "bin" / "fntools").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (appdest / "server" / "bin" / "fntools").chmod(0o755)
        pkgvar.mkdir()
        (pkgvar / ".install_gen").write_text("old-gen", encoding="utf-8")
        missing_manifest = tmp / "no-such-manifest"

        env = os.environ.copy()
        env.update({
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "TRIM_APP_STATUS": "UNINSTALL",
            "TRIM_APPDEST": str(appdest),
            "TRIM_PKGVAR": str(pkgvar),
            "FNTOOLS_UNINSTALL_WAIT": "0",
            "FNTOOLS_UNINSTALL_DISAPPEAR_WAIT": "0",
            "FNTOOLS_UNINSTALL_FOREGROUND": "1",
            "FNTOOLS_APP_MANIFEST": str(missing_manifest),
            "FNTOOLS_UNINSTALL_MANIFEST": str(missing_manifest),
        })
        cmd_dir = Path(__file__).resolve().parents[1] / "cmd"
        init = subprocess.run(["bash", str(cmd_dir / "uninstall_init")], env=env, capture_output=True, text=True)
        self.assertNotEqual(init.returncode, 0)
        self.assertFalse(py_called.exists(), "uninstall_init 在 flock 失败后绝不能执行 rollback-all")
        log_text = (pkgvar / "logs" / "uninstall.log").read_text(encoding="utf-8")
        self.assertIn("无法获取生命周期锁", log_text)

        # 删除 marker 以测试 uninstall_callback 兜底路径同样在 flock 失败时放弃回滚
        (pkgvar / ".uninstall_rollback_done").unlink(missing_ok=True)
        callback = subprocess.run(["bash", str(cmd_dir / "uninstall_callback")], env=env, capture_output=True, text=True)
        self.assertNotEqual(callback.returncode, 0)
        self.assertFalse(py_called.exists(), "uninstall_callback 在 flock 失败后绝不能执行 rollback-all")
        log_text2 = (pkgvar / "logs" / "uninstall.log").read_text(encoding="utf-8")
        self.assertIn("兜底回滚，已中止", log_text2)

    def test_p2_server_auth_corrupt_revoke_table_logout_500_and_anon_icon_cache_only(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-srv-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        revoke_file = tmp / "revoked_sessions.json"
        revoke_file.write_text("{corrupt-json", encoding="utf-8")
        with patch.object(server_mod, "SESSION_REVOKE_FILE", revoke_file):
            tok = server_mod._session_value("secret-admin-token")
            self.assertFalse(server_mod._valid_session("secret-admin-token", tok))
            with self.assertRaises(RuntimeError):
                server_mod._revoke_session(tok)

        # 验证 /api/auth/logout 落盘失败返回 500，以及令牌模式匿名访问 /api/docker-icon 仅读缓存
        routes_src = (Path(__file__).resolve().parents[1] / "app" / "server" / "server_routes.py").read_text(encoding="utf-8")
        self.assertIn("cache_only = srv._admin_auth_required() and not h._auth_kind()", routes_src)
        self.assertIn("p.icon_bytes(source, name, cache_only=True)", routes_src)
        self.assertIn("注销失败（服务端撤销会话异常）", routes_src)


class BatchBIconsProbeComposeAndUITests(unittest.TestCase):
    """覆盖 P1-8 与图标库 / 容器探测 / Compose / 挂载 / UI 并发 P2。"""

    def test_p1_8_docker_auto_commit_live_topology_and_migrate_removes_stale_image_icon(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-dim-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        mgr = dim_mod.DockerIconManager()
        c1 = ContainerInfo(id="c1-new", name="app1", image="nginx:latest", image_id="sha256:img1", state="running")
        c2 = ContainerInfo(id="c2-new", name="app2", image="nginx:latest", image_id="sha256:img1", state="running")
        png = _make_valid_png()

        # 1. 探测时以为独占镜像，提交时实时拓扑已变成双容器共享镜像 -> 改写容器级，不写镜像级
        docker_mock = Mock()
        docker_mock.list_containers.return_value = [c1, c2]
        st = store_mod.Store(tmp / "state.json", {"patches": {mgr.meta.id: {"enabled": True}}})
        with patch.object(dim_mod._store, "STATE", st), \
             patch.object(store_mod, "STATE", st), \
             patch.object(mgr, "_docker", return_value=docker_mock), \
             patch.object(mgr, "_write_container_icon", return_value={"ok": True}) as wc_mock, \
             patch.object(mgr, "_write_icon", return_value={"ok": True}) as wi_mock:
            ok, msg = mgr._commit_auto_icon(
                container_name="app1",
                slug="nginx",
                native_slug="nginx",
                exclusive_image=True,
                data=png,
                source="auto-web",
                container_id="c1-new",
                image_id="sha256:img1",
            )
            self.assertTrue(ok, msg)
            wc_mock.assert_called_once()
            wi_mock.assert_not_called()

            # 2. 容器重建后 container_id 变化 -> 拒绝提交；watcher_gen 过期 -> 拒绝提交
            ok_recreated, _ = mgr._commit_auto_icon(
                container_name="app1", slug="nginx", native_slug="nginx",
                exclusive_image=False, data=png, source="auto-web",
                container_id="c1-old", image_id="sha256:img1",
            )
            self.assertFalse(ok_recreated)
            ok_stale_gen, _ = mgr._commit_auto_icon(
                container_name="app1", slug="nginx", native_slug="nginx",
                exclusive_image=False, data=png, source="auto-web",
                container_id="c1-new", image_id="sha256:img1",
                watcher_gen=int(getattr(dim_mod.DockerIconManager, "_auto_gen", 0)) + 99,
            )
            self.assertFalse(ok_stale_gen)

        # 3. 迁移共享镜像自动图标：原容器已有手动容器级图标时保留手动图标，同时必须清掉镜像级旧自动图标
        icons_dir = tmp / "icons"
        icons_dir.mkdir()
        (icons_dir / "nginx.png").write_bytes(png)
        entry = {
            "source": "auto-web",
            "name": "app1",
            "container": "app1",
            "sha256": hashlib.sha256(png).hexdigest(),
        }
        st2 = store_mod.Store(tmp / "state2.json", {"patches": {
            mgr.meta.id: {
                "enabled": True,
                "assignments": {"nginx": entry},
                "container_assignments": {"app1": {"source": "hd", "name": "manual-app1"}},
            },
        }})
        with patch.object(dim_mod._store, "STATE", st2), \
             patch.object(store_mod, "STATE", st2), \
             patch.object(mgr, "_icons_dir", return_value=icons_dir), \
             patch.object(mgr, "_restore_slugs", return_value={"ok": True}) as restore_mock, \
             patch.object(mgr, "_write_container_icon") as wc2_mock:
            migrated = mgr._migrate_exclusive_auto_to_container("nginx", entry, [c1, c2])
            self.assertTrue(migrated)
            wc2_mock.assert_not_called()
            restore_mock.assert_called_once_with(["nginx"], mark_skipped=False)

    def test_p2_probe_timeout_bad_url_host_mode_and_docker_archive_validation(self):
        # 1. _run_bounded_subprocess：子进程完全不读 stdin 且 sleep，大负载写入也必须在 timeout 内返回 None
        t0 = time.monotonic()
        out = probe._run_bounded_subprocess(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            b"X" * (2 * 1024 * 1024),
            timeout=0.25,
            max_stdout=1024,
        )
        elapsed = time.monotonic() - t0
        self.assertIsNone(out)
        self.assertLess(elapsed, 2.0)

        # 2. parse_html_icons：畸形 IPv6 URL 不应抛 ValueError，后续合法链接照常解析
        html = '<link rel="icon" href="http://[::1/"><link rel="icon" href="/favicon.png">'
        candidates, _manifests = probe.parse_html_icons(html, "http://127.0.0.1:8080/")
        self.assertEqual([c["url"] for c in candidates], ["http://127.0.0.1:8080/favicon.png"])

        # 3. host 网络模式不再盲探 127.0.0.1 上未验证的 ExposedPorts / ENV 端口
        host_container = ContainerInfo(id="host-c1", name="hostapp", image="my/app:1", state="running")
        host_docker = Mock()
        host_docker.inspect_container.return_value = {
            "HostConfig": {"NetworkMode": "host", "PortBindings": {}},
            "NetworkSettings": {"Ports": {}, "Networks": {}},
            "Config": {"ExposedPorts": {"8080/tcp": {}}, "Env": ["PORT=9090"]},
        }
        self.assertEqual(probe._discover_endpoints(host_container, docker=host_docker), [])

        # 4. read_container_file：请求路径为目录导致 tar 成员名为 subdir/icon.png 时必须拒绝
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            data = _make_valid_png()
            info = tarfile.TarInfo(name="subdir/icon.png")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        tar_bytes = buf.getvalue()

        class FakeResp:
            status = 200
            headers = {}

            def __init__(self, payload: bytes):
                self._bio = io.BytesIO(payload)

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

        class FakeConn:
            sock = None

            def request(self, *a, **kw):
                pass

            def getresponse(self):
                return FakeResp(tar_bytes)

            def close(self):
                pass

        client = docker_api.DockerClient()
        with patch.object(docker_api, "_UnixHTTPConnection", return_value=FakeConn()):
            self.assertIsNone(client.read_container_file("cid1", "/app/icon.png", max_bytes=1024 * 1024))

    def test_p2_icon_library_png_symlink_secure_download_and_concurrent_refresh(self):
        # 1. 无 IDAT 的 PNG 必须被 png_problem 拒绝，合法 PNG 返回空串
        self.assertTrue(bool(icon_library.png_problem(_make_png_without_idat())))
        self.assertEqual(icon_library.png_problem(_make_valid_png()), "")

        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-ilib-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        index_path = tmp / "bundled.json"
        index_path.write_text(json.dumps({
            "hd": ["nginx"],
            "selfhst": [],
            "dash": [],
            "sources": {
                "hd": {"label": "HD", "repo": "x/y", "ref": "main", "dir": "icons"},
                "selfhst": {"label": "Selfh.st", "repo": "selfhst/icons", "ref": "main", "dir": "png"},
                "dash": {"label": "Dash", "repo": "homarr-labs/dashboard-icons", "ref": "main", "dir": "png"},
            },
            "aliases": {},
        }), encoding="utf-8")
        overlay_path = tmp / "overlay.json"
        local_dir = tmp / "local"
        local_dir.mkdir()
        outside = tmp / "outside.png"
        outside.write_bytes(_make_valid_png())
        (local_dir / "real.png").write_bytes(_make_valid_png())
        (local_dir / "link.png").symlink_to(outside)

        lib = icon_library.IconLibrary(
            index_path=index_path,
            cache_dir=tmp / "cache",
            overlay_index_path=overlay_path,
            local_dir=local_dir,
        )
        # 2. local_names / local_path 拒绝符号链接
        self.assertEqual(lib.local_names(), ["real"])
        self.assertIsNone(lib.local_path("link"))
        self.assertIsNotNone(lib.local_path("real"))

        # 3. _fetch_selfhst_index_json 不污染 _opener_obj，后续 download 仍走 secure_download
        selfhst_payload = json.dumps([{"Reference": "alpha", "PNG": "Yes"}]).encode("utf-8")
        with patch.object(lib, "_fetch_index_bytes", return_value=selfhst_payload):
            names = lib._fetch_selfhst_index_json("selfhst/icons", "main")
        self.assertEqual(names, ["alpha"])
        self.assertIsNone(lib._opener_obj)
        with patch.object(icon_library.secure_download, "download_image",
                          return_value=_make_valid_png()) as dl_mock:
            data = lib.download("hd", "nginx")
            self.assertIsNotNone(data)
            dl_mock.assert_called_once()

        # 4. 并发 refresh_index 合并各自增量，不互相覆盖
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def refresh_worker(target_repo: str, items: list[str]):
            local_lib = icon_library.IconLibrary(
                index_path=index_path,
                cache_dir=tmp / "cache",
                overlay_index_path=overlay_path,
                local_dir=local_dir,
            )

            def fake_fetch(repo: str, ref: str, directory: str):
                if repo == target_repo:
                    barrier.wait(timeout=3)
                    return items
                raise icon_library.IconLibraryError("skip")

            try:
                with patch.object(local_lib, "_fetch_remote_source_names", side_effect=fake_fetch):
                    local_lib.refresh_index()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=refresh_worker, args=("x/y", ["nginx", "redis"]))
        t2 = threading.Thread(target=refresh_worker, args=("homarr-labs/dashboard-icons", ["grafana"]))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(errors, [])
        saved = json.loads(overlay_path.read_text(encoding="utf-8"))
        self.assertIn("redis", saved["hd"])
        self.assertIn("grafana", saved["dash"])

    def test_p2_compose_yaml_parser_rollback_mount_meta_and_ui_per_tab_seq(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-cmp-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        # 1. YAML 解析忽略顶层 x-* 扩展块与 volumes 块，只提取 services 下真实服务的 image
        yml = tmp / "docker-compose.yml"
        yml.write_text(
            "x-common: &common\n"
            "  image: decoy/from-extension:latest\n"
            "services:\n"
            "  web:\n"
            "    <<: *common\n"
            "    image: real/nginx:1.27\n"
            "volumes:\n"
            "  data:\n"
            "    image: decoy/from-volumes:1\n",
            encoding="utf-8",
        )
        from patches._icons import web_map
        self.assertEqual(web_map.compose_yaml_images(tmp), ["real/nginx:1.27"])

        # 2. compose_icons._write_icon 在第二个目标写入失败时补偿回滚第一个目标且不污染 state
        patch_obj = ci_mod.ComposeIcons()
        st = store_mod.Store(tmp / "state.json", {"patches": {patch_obj.meta.id: {"enabled": True, "assignments": {}}}})
        icons_dir = tmp / "icons"
        static_target = tmp / "static" / "compose" / "proj.png"
        png = _make_valid_png()
        call_n = {"n": 0}
        real_write = ci_mod._backup.atomic_write

        def fail_second(p: Path, data: bytes, **kw):
            call_n["n"] += 1
            if call_n["n"] == 2:
                raise OSError("disk full")
            return real_write(p, data, **kw)

        with patch.object(ci_mod._store, "STATE", st), \
             patch.object(store_mod, "STATE", st), \
             patch.object(patch_obj, "_icons_dir", return_value=icons_dir), \
             patch.object(patch_obj, "_static_icon_path", return_value=static_target), \
             patch.object(ci_mod._backup, "atomic_write", side_effect=fail_second), \
             patch.object(ci_mod._docker_web, "sync_docker_web_mount", return_value={"ok": True}):
            with self.assertRaises(OSError):
                patch_obj._write_icon("proj", png, source="hd", name="nginx")
            self.assertFalse((icons_dir / "proj.png").exists(), "第一目标文件未被补偿回滚")
            self.assertFalse(static_target.exists())
            self.assertEqual(st.get("patches")[patch_obj.meta.id]["assignments"], {})

        # 3. sync_docker_web_mount 挂载失败时不持久化 meta.json
        static_dir = tmp / "dwm-static"
        static_dir.mkdir()
        meta_path = tmp / "dwm-data" / "meta.json"
        meta_path.parent.mkdir(parents=True)
        meta_path.write_text(json.dumps({"patch_sha": "old-sha", "app_version": "0.9.5"}),
                             encoding="utf-8")
        docker_html = tmp / "docker-web" / "index.html"
        docker_html.parent.mkdir(parents=True)
        docker_html.write_text("<html><head></head><body>docker</body></html>", encoding="utf-8")
        html_copy = tmp / "dwm-data" / "index.html"
        with patch.object(docker_web_mount, "STATIC_DIR", static_dir), \
             patch.object(docker_web_mount, "DOCKER_HTML", docker_html), \
             patch.object(docker_web_mount, "_meta_path", return_value=meta_path), \
             patch.object(docker_web_mount, "_html_copy_path", return_value=html_copy), \
             patch.object(docker_web_mount, "_build_map", return_value=({"images": {"nginx": "/x.png"}, "containers": {}, "compose": {}}, True)), \
             patch.object(docker_web_mount._bind_mount, "is_mounted", return_value=False), \
             patch.object(docker_web_mount._bind_mount, "bind_mount_ro", return_value=(False, "EPERM")):
            res = docker_web_mount.sync_docker_web_mount()
            self.assertFalse(res["ok"])
            after_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(after_meta["patch_sha"], "old-sha")

        # 4. 前端分标签独立序号防跨标签乱序回写
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _ui_loader as ui_loader
        html_src = ui_loader.load_ui_bundle()
        self.assertIn("loadSeqByTab = { images: 0, containers: 0, compose: 0, apps: 0 }", html_src)
        self.assertIn("if (seq !== loadSeqByTab[tab]) return;", html_src)


class BatchCMediaEmbyMusicAndJsTests(unittest.TestCase):
    """覆盖 P1-2 / P1-5 / P1-6 / P1-12 与 Emby / 音乐前端 P2。"""

    def test_p1_2_malformed_mdb_list_aborts_sync_and_keeps_baseline(self):
        client = media_mod.MediaClient("http://127.0.0.1:5666", "tok")
        for bad_payload in (
            {"data": [{}]},
            {"data": [{"guid": "g1", "title": ""}]},
            {"data": [{"guid": "g1", "title": "电影", "dir_list": "not-a-list"}]},
            {"data": [{"guid": "g1", "title": "电影", "dir_list": [123]}]},
        ):
            with patch.object(client, "mdb_list", return_value=media_mod.ApiResponse(True, 200, bad_payload)):
                with self.assertRaises(media_mod.MediaApiError):
                    client.mdb_libraries()

        # Emby virtual_folders 同样拒绝畸形条目
        emby = emby_mod.EmbyClient("http://127.0.0.1:8096", "tok")
        with patch.object(emby, "api", return_value=(True, [{}], "")):
            with self.assertRaises(emby_mod.EmbyFetchError):
                emby.virtual_folders()

        # 端到端验证：/mdb/list 返回 data:[{}] 时海报同步中止且保留原基线
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-mdb-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = store_mod.Store(tmp / "cfg.json", {"sync_enabled": True, "image_types": ["Primary"]})
        st = store_mod.Store(tmp / "state.json", {"patches": {
            "emby-poster-sync": {
                "enabled": True,
                "baseline_initialized": True,
                "emby_tags": {"m1": {"name": "Old", "tags": {"Primary": "t0"}, "type": "Movie"}},
            },
        }})
        sync_patch = eps_mod.EmbyPosterSync()
        movie = emby_mod.EmbyItem(id="m1", name="Movie1", item_type="Movie",
                                  path="/data/excluded/m1.mkv", image_tags={"Primary": "t1"})
        fake_emby = Mock()
        fake_emby.items.return_value = [movie]
        fake_emby.virtual_folders.return_value = [{"name": "Movies", "locations": ["/data/movies"]}]
        real_media = media_mod.MediaClient("http://127.0.0.1:5666", "tok")
        with patch.object(eps_mod._store, "CONFIG", cfg), \
             patch.object(eps_mod._store, "STATE", st), \
             patch.object(store_mod, "CONFIG", cfg), \
             patch.object(store_mod, "STATE", st), \
             patch.object(sync_patch, "_emby", return_value=fake_emby), \
             patch.object(sync_patch, "_media", return_value=real_media), \
             patch.object(real_media, "mdb_list", return_value=media_mod.ApiResponse(True, 200, {"data": [{}]})), \
             patch.object(sync_patch, "sync_item") as sync_mock:
            res = sync_patch._poll_once()
            self.assertFalse(res["ok"])
            sync_mock.assert_not_called()
            self.assertEqual(st.get("patches")["emby-poster-sync"]["emby_tags"]["m1"]["tags"]["Primary"], "t0")

    def test_p1_5_save_artist_cover_pre_download_snapshot_and_guid_validation(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-cas-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        db = tmp / "music.db"
        cover_root = tmp / "cover" / "artist"
        cover_root.mkdir(parents=True)
        conn = sqlite3.connect(str(db))
        conn.executescript("""
            CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT, cover_guid TEXT, updated_at TEXT);
            CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE track (id INTEGER PRIMARY KEY, album_id INTEGER, audio_file_id INTEGER);
            CREATE TABLE track_artist (track_id INTEGER, artist_id INTEGER, sort_index INTEGER);
            CREATE TABLE album_artist (album_id INTEGER, artist_id INTEGER);
        """)
        conn.execute("INSERT INTO artist VALUES (1, 'guid-A', 'ArtistA', 'old-A', '')")
        conn.commit()
        conn.close()

        patch_obj = mae_mod.MusicArtistEnhancer()

        def swap_during_download(_url):
            c2 = sqlite3.connect(str(db))
            c2.execute("UPDATE artist SET guid = 'guid-B', name = 'ArtistB' WHERE id = 1")
            c2.commit()
            c2.close()
            return VALID_JPEG, "image/jpeg"

        with patch.object(patch_obj, "_find_music_db", return_value=db), \
             patch.object(patch_obj, "_find_cover_root", return_value=cover_root), \
             patch.object(mae_mod, "download_image", side_effect=swap_during_download) as dl_mock:
            # 下载期间同 id 被换成 guid-B -> 必须拒绝写入
            with self.assertRaises(RuntimeError):
                patch_obj.save_artist_cover(artist_id=1, image_url="https://example.com/a.jpg", save_local=False)
            self.assertEqual(dl_mock.call_count, 1)
            c_check = sqlite3.connect(str(db))
            row = c_check.execute("SELECT guid, cover_guid FROM artist WHERE id = 1").fetchone()
            c_check.close()
            self.assertEqual(row, ("guid-B", "old-A"))
            self.assertEqual(list(cover_root.rglob("*")), [])

            # 调用方传入不匹配的 artist_guid -> 下载前即拒绝，绝不发起下载
            dl_mock.reset_mock()
            with self.assertRaises(ValueError):
                patch_obj.save_artist_cover(
                    artist_id=1, artist_guid="guid-A", image_url="https://example.com/a.jpg", save_local=False
                )
            dl_mock.assert_not_called()

    def test_p1_6_lyrics_final_commit_lock_and_old_cover_immediate_cleanup(self):
        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-p16-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        # --- 子测试 A：歌词刷新在 _backup 期间不锁 music.db，但在最终写分片提交窗口锁定 music.db ---
        db = tmp / "music.db"
        lyric_root = tmp / "lyric"
        lyric_root.mkdir()
        backup_dir = tmp / "lyric-backups"
        audio = tmp / "song.flac"
        audio.write_bytes(b"fLaC")
        lrc = tmp / "song.lrc"
        lrc.write_text("[00:01.00]new-line\n", encoding="utf-8")
        stored_guid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        shard = lyric_root / "lyric-0a.db"

        c_main = sqlite3.connect(str(db))
        c_main.executescript("""
            CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, audio_file_id INTEGER);
            CREATE TABLE lyric (
                id INTEGER PRIMARY KEY, guid TEXT, track_id INTEGER,
                source INTEGER, stored_guid TEXT, created_at DATETIME, updated_at DATETIME
            );
        """)
        c_main.execute("INSERT INTO audio_file VALUES (1, ?)", (str(audio),))
        c_main.execute("INSERT INTO track VALUES (10, 't-guid-10', 1)")
        c_main.execute("INSERT INTO lyric VALUES (100, 'l-guid-100', 10, 2, ?, '', '')", (stored_guid,))
        c_main.commit()
        c_main.close()

        c_shard = sqlite3.connect(str(shard))
        c_shard.execute("CREATE TABLE lyric_content (guid TEXT PRIMARY KEY, content BLOB, created_at DATETIME)")
        c_shard.execute("INSERT INTO lyric_content VALUES (?, ?, '')", (stored_guid, b"[00:00.00]old\n"))
        c_shard.commit()
        c_shard.close()

        store = mlr_mod.LocalLyricsStore(db, lyric_root, backup_dir)
        plan = store.inspect("t-guid-10", audio)
        self.assertEqual(len(plan["changes"]), 1, plan)

        backup_saw_unlocked = {"ok": False}
        write_saw_locked = {"ok": False}
        real_backup = store._backup
        real_write = store._write_content

        def probe_during_backup(p):
            probe_conn = sqlite3.connect(str(db), timeout=0.05, isolation_level=None)
            try:
                probe_conn.execute("BEGIN IMMEDIATE")
                probe_conn.execute("ROLLBACK")
                backup_saw_unlocked["ok"] = True
            finally:
                probe_conn.close()
            return real_backup(p)

        def probe_during_write(conn, change, before, after):
            probe_conn = sqlite3.connect(str(db), timeout=0.05, isolation_level=None)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    probe_conn.execute("BEGIN IMMEDIATE")
                write_saw_locked["ok"] = True
            finally:
                probe_conn.close()
            return real_write(conn, change, before, after)

        with patch.object(store, "_backup", side_effect=probe_during_backup), \
             patch.object(store, "_write_content", side_effect=probe_during_write):
            res = store.apply(plan)
        self.assertEqual(res["updated"], 1)
        self.assertTrue(backup_saw_unlocked["ok"], "备份 fsync 期间不应占用 music.db 写锁")
        self.assertTrue(write_saw_locked["ok"], "最终分片提交窗口必须持有 music.db BEGIN IMMEDIATE")

        # --- 子测试 B：旧封面清理在 unlink 时持有 music.db BEGIN IMMEDIATE ---
        c_main2 = sqlite3.connect(str(db), timeout=5.0, isolation_level=None)
        c_main2.execute("CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT, cover_guid TEXT)")
        cover_root = tmp / "covers"
        old_guid = "deadbeef1234567890abcdef12345678"
        old_file = cover_root / old_guid[:2] / old_guid
        old_file.parent.mkdir(parents=True)
        old_file.write_bytes(VALID_JPEG)
        unlink_saw_locked = {"ok": False}
        real_unlink = Path.unlink

        def checked_unlink(self_path: Path, *a, **kw):
            if self_path == old_file:
                probe_conn = sqlite3.connect(str(db), timeout=0.05, isolation_level=None)
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        probe_conn.execute("BEGIN IMMEDIATE")
                    unlink_saw_locked["ok"] = True
                finally:
                    probe_conn.close()
            return real_unlink(self_path, *a, **kw)

        try:
            with patch.object(Path, "unlink", autospec=True, side_effect=checked_unlink):
                removed = mae_mod.MusicArtistEnhancer._remove_unreferenced_covers(c_main2, cover_root, {old_guid})
        finally:
            c_main2.close()
        self.assertEqual(removed, [old_guid])
        self.assertTrue(unlink_saw_locked["ok"], "旧封面 unlink 期间必须持有 BEGIN IMMEDIATE")

    def test_p1_12_and_emby_p2_season_index_total_bool_cancel_and_partial_poll_pending(self):
        # 1. TotalRecordCount=True / 负数 / 字符串 -> 抛 EmbyFetchError
        emby_client = emby_mod.EmbyClient("http://127.0.0.1:8096", "tok")
        for bad_total in (True, False, -1, "10"):
            with patch.object(emby_client, "api", return_value=(True, {"Items": [], "TotalRecordCount": bad_total}, "")):
                with self.assertRaises(emby_mod.EmbyFetchError):
                    emby_client.items(strict=True)

        tmp = Path(tempfile.mkdtemp(prefix="fntools-v096-eps-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = store_mod.Store(tmp / "cfg.json", {"sync_enabled": True, "image_types": ["Primary", "Backdrop"]})
        st = store_mod.Store(tmp / "state.json", {"patches": {
            "emby-poster-sync": {
                "enabled": True,
                "baseline_initialized": True,
                "season_baseline_initialized": True,
                "season_tags": {"s-good": {"name": "剧集 第 2 季", "tag": "old"}},
                "emby_tags": {},
                "poll_pending": [],
                "poll_pending_kinds": {},
            },
        }})
        sync_patch = eps_mod.EmbyPosterSync()

        # 2. P1-12: IndexNumber=1.8 与 True 的季条目必须忽略，不写入第 1 季
        series = emby_mod.EmbyItem(id="ser1", name="剧集", item_type="Series", path="/media/s")
        bad_float = emby_mod.EmbyItem(id="s-float", name="异常季", item_type="Season", series_id="ser1",
                                      index_number=1.8, image_tags={"Primary": "t-bad1"})  # type: ignore[arg-type]
        bad_bool = emby_mod.EmbyItem(id="s-bool", name="布尔季", item_type="Season", series_id="ser1",
                                     index_number=True, image_tags={"Primary": "t-bad2"})  # type: ignore[arg-type]
        good_s2 = emby_mod.EmbyItem(id="s-good", name="第 2 季", item_type="Season", series_id="ser1",
                                    index_number=2, image_tags={"Primary": "t-new2"})
        fake_emby = Mock()
        fake_emby.items.return_value = [bad_float, bad_bool, good_s2]
        fake_media = Mock()
        synced_seasons: list[str] = []

        def fake_sync_season(season, target, name, **kw):
            synced_seasons.append(season.id)
            return "synced", ""

        result_box = {"synced": [], "errors": []}
        with patch.object(eps_mod._store, "STATE", st), \
             patch.object(store_mod, "STATE", st), \
             patch.object(sync_patch, "_fn_seasons_of", return_value={
                 1: [{"guid": "fn-s1", "season_number": 1}],
                 2: [{"guid": "fn-s2", "season_number": 2}],
             }), \
             patch.object(sync_patch, "_sync_season_poster", side_effect=fake_sync_season):
            sync_patch._poll_seasons([series], cfg=cfg.all(), emby=fake_emby, media=fake_media,
                                     previous={"s-good": {"name": "剧集 第 2 季", "tag": "old"}},
                                     result=result_box, entries=[{"guid": "fn-ser1"}],
                                     force=False, dry_run=False, stop=None)
        self.assertEqual(synced_seasons, ["s-good"])

        # 3. P2: 季海报下载期间取消，绝不继续上传且保留旧基线
        stop_ev = threading.Event()

        def cancel_on_download(*a, **kw):
            stop_ev.set()
            return VALID_JPEG, "image/jpeg"

        fake_emby.download_image.side_effect = cancel_on_download
        result_cancel = {"synced": [], "errors": []}
        with patch.object(eps_mod._store, "STATE", st), \
             patch.object(store_mod, "STATE", st), \
             patch.object(sync_patch, "_fn_seasons_of", return_value={2: [{"guid": "fn-s2", "season_number": 2}]}), \
             patch.object(sync_patch, "_write_image") as write_mock:
            sync_patch._poll_seasons([series], cfg=cfg.all(), emby=fake_emby, media=fake_media,
                                     previous={"s-good": {"name": "剧集 第 2 季", "tag": "old"}},
                                     result=result_cancel, entries=[{"guid": "fn-ser1"}],
                                     force=False, dry_run=False, stop=stop_ev)
            self.assertFalse(result_cancel.get("ok", True))
            write_mock.assert_not_called()
            self.assertEqual(st.get("patches")["emby-poster-sync"]["season_tags"]["s-good"]["tag"], "old")

        # 4. P2: poll_pending 按类型追踪，下次仅 Primary 变化时仍须重试待补的 Backdrop
        movie_v2 = emby_mod.EmbyItem(id="m1", name="Film", item_type="Movie", path="/media/m1.mkv",
                                     image_tags={"Primary": "p2"}, backdrop_tags=["b1"])
        st.set("patches", {"emby-poster-sync": {
            "enabled": True,
            "baseline_initialized": True,
            "emby_tags": {"m1": {"name": "Film", "tags": {"Primary": "p1", "Backdrop": "b1"}, "type": "Movie"}},
            "poll_pending": ["m1"],
            "poll_pending_kinds": {"m1": ["Backdrop"]},
        }})
        poll_emby = Mock()
        poll_emby.items.return_value = [movie_v2]
        poll_emby.virtual_folders.return_value = []
        poll_media = Mock()
        poll_media.mdb_libraries.return_value = []
        seen_todos: list[list[str]] = []

        def fake_sync_item(it, **kw):
            seen_todos.append(list(kw.get("image_types") or []))
            return {"synced": list(kw.get("image_types") or []), "errors": []}

        with patch.object(eps_mod._store, "CONFIG", cfg), \
             patch.object(eps_mod._store, "STATE", st), \
             patch.object(store_mod, "CONFIG", cfg), \
             patch.object(store_mod, "STATE", st), \
             patch.object(sync_patch, "_emby", return_value=poll_emby), \
             patch.object(sync_patch, "_media", return_value=poll_media), \
             patch.object(sync_patch, "fetch_media_entries", return_value=[{"guid": "fn-1"}]), \
             patch.object(sync_patch, "_poll_seasons"), \
             patch.object(sync_patch, "sync_item", side_effect=fake_sync_item):
            sync_patch._poll_once()
        self.assertEqual(seen_todos, [["Primary", "Backdrop"]])
        self.assertEqual(st.get("patches")["emby-poster-sync"]["poll_pending"], [])
        self.assertEqual(st.get("patches")["emby-poster-sync"]["poll_pending_kinds"], {})

    def test_p2_music_js_watermark_rejects_null_and_empty_string_and_sends_guid(self):
        js_path = Path(__file__).resolve().parents[1] / "app" / "ui" / "music_enhancer.js"
        js_src = js_path.read_text(encoding="utf-8")
        self.assertIn("artist_guid: artist.guid || ''", js_src)
        self.assertIn("const rawMark = mark?.data?.max_track_id;", js_src)
        self.assertIn("Number.isSafeInteger(rawMark) && rawMark >= 0", js_src)
        if shutil.which("node"):
            check = subprocess.run(
                ["node", "-e", (
                    "const accept = (v) => Number.isSafeInteger(v) && v >= 0;"
                    "for (const bad of [null, undefined, '', '0', false, true, [], {}, -1, 1.5, NaN]) {"
                    "  if (accept(bad)) { console.error('bad accepted:', bad); process.exit(1); }"
                    "}"
                    "if (!accept(0) || !accept(42)) process.exit(2);"
                )],
                capture_output=True, text=True,
            )
            self.assertEqual(check.returncode, 0, check.stderr)


if __name__ == "__main__":
    unittest.main()
