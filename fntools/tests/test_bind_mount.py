"""core/bind_mount.py 单元测试（不触发真实 mount/umount 系统调用）。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "app" / "server"
sys.path.insert(0, str(SERVER))

from core import bind_mount, docker_web_mount, env, patch as lifecycle
import server


class BindMountTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-bind-mount-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.mountinfo = self.root / "mountinfo"
        self.src = self.root / "src.png"
        self.src.write_bytes(b"\x89PNGdata")
        self.target = self.root / "target.png"
        self.target.write_bytes(b"\x89PNorig")

    def test_is_mounted_and_mounted_targets_parse_escapes(self):
        with patch.object(bind_mount, "MOUNTINFO_PATH", self.root / "missing"):
            self.assertFalse(bind_mount.is_mounted(self.target))
            self.assertEqual(bind_mount.mounted_targets(), [])

        spaced = self.root / "dir with space" / "my\ticon.png"
        spaced.parent.mkdir(parents=True)
        spaced.write_bytes(b"x")
        escaped_mp = str(spaced).replace("\\", "\\134").replace(" ", "\\040").replace("\t", "\\011")
        other_mp = "/usr/trim/www/apps/docker/index.html"
        self.mountinfo.write_text(
            f"101 1 8:1 /a {escaped_mp} ro,relatime - ext4 /dev/sda1 rw\n"
            f"102 1 8:1 /b {other_mp} ro,relatime - ext4 /dev/sda1 rw\n"
            f"103 1 8:1 /c /usr/trim/www/static/app/icons/trim.docker/icon.png ro - ext4 /dev/sda1 rw\n"
            "malformed line\n",
            encoding="utf-8",
        )
        with patch.object(bind_mount, "MOUNTINFO_PATH", self.mountinfo):
            self.assertTrue(bind_mount.is_mounted(spaced))
            self.assertFalse(bind_mount.is_mounted(self.target))
            self.assertEqual(
                bind_mount.mounted_targets(Path("/usr/trim/www")),
                [other_mp, "/usr/trim/www/static/app/icons/trim.docker/icon.png"],
            )
            self.assertEqual(len(bind_mount.mounted_targets()), 3)

    def test_bind_mount_ro_success_and_dry_run(self):
        with patch.object(bind_mount, "MOUNTINFO_PATH", self.mountinfo), \
             patch.object(bind_mount.subprocess, "run") as run_mock:
            self.mountinfo.write_text("", encoding="utf-8")
            ok, msg = bind_mount.bind_mount_ro(self.src, self.target, dry_run=True)
            self.assertTrue(ok)
            self.assertEqual(msg, "dry-run")
            run_mock.assert_not_called()

            run_mock.return_value = Mock(returncode=0, stdout="", stderr="")
            ok2, msg2 = bind_mount.bind_mount_ro(self.src, self.target)
            self.assertTrue(ok2, msg2)
            self.assertEqual(
                [c.args[0] for c in run_mock.call_args_list],
                [
                    ["mount", "--bind", str(self.src), str(self.target)],
                    ["mount", "-o", "remount,ro,bind", str(self.target)],
                ],
            )

    def test_bind_mount_ro_rejects_symlinks_and_missing(self):
        link = self.root / "link.png"
        link.symlink_to(self.src)
        ok, err = bind_mount.bind_mount_ro(link, self.target)
        self.assertFalse(ok)
        self.assertIn("符号链接", err)

        ok2, err2 = bind_mount.bind_mount_ro(self.src, link)
        self.assertFalse(ok2)
        self.assertIn("符号链接", err2)

        ok3, _ = bind_mount.bind_mount_ro(self.root / "nope.png", self.target)
        self.assertFalse(ok3)

    def test_bind_mount_ro_rolls_back_on_remount_failure(self):
        mounted_state = {"active": False}

        def fake_run(argv, **kwargs):
            if argv[:2] == ["mount", "--bind"]:
                mounted_state["active"] = True
                return Mock(returncode=0, stdout="", stderr="")
            if argv[:2] == ["mount", "-o"]:
                return Mock(returncode=1, stdout="", stderr="remount ro failed")
            if argv[0] == "umount":
                mounted_state["active"] = False
                return Mock(returncode=0, stdout="", stderr="")
            raise AssertionError(argv)

        with patch.object(bind_mount, "is_mounted", side_effect=lambda p: mounted_state["active"]), \
             patch.object(bind_mount.subprocess, "run", side_effect=fake_run) as run_mock:
            ok, err = bind_mount.bind_mount_ro(self.src, self.target)
        self.assertFalse(ok)
        self.assertIn("remount ro failed", err)
        self.assertFalse(mounted_state["active"])
        self.assertEqual(run_mock.call_args_list[-1].args[0], ["umount", str(self.target)])

    def test_bind_mount_ro_prevents_overmount_and_bind_umount_clears_stack(self):
        stack = {"count": 2}

        def fake_run(argv, **kwargs):
            if argv[0] == "umount":
                stack["count"] -= 1
                return Mock(returncode=0, stdout="", stderr="")
            if argv[:2] == ["mount", "--bind"]:
                stack["count"] += 1
                return Mock(returncode=0, stdout="", stderr="")
            if argv[:2] == ["mount", "-o"]:
                return Mock(returncode=0, stdout="", stderr="")
            raise AssertionError(argv)

        with patch.object(bind_mount, "is_mounted", side_effect=lambda p: stack["count"] > 0), \
             patch.object(bind_mount.subprocess, "run", side_effect=fake_run) as run_mock:
            ok, _ = bind_mount.bind_mount_ro(self.src, self.target)
            self.assertTrue(ok)
            self.assertEqual(stack["count"], 1)
            self.assertEqual(
                [c.args[0] for c in run_mock.call_args_list],
                [
                    ["umount", str(self.target)],
                    ["umount", str(self.target)],
                    ["mount", "--bind", str(self.src), str(self.target)],
                    ["mount", "-o", "remount,ro,bind", str(self.target)],
                ],
            )

        # bind_umount 未挂载时幂等，叠挂多于上限时报错
        with patch.object(bind_mount, "is_mounted", return_value=False), \
             patch.object(bind_mount.subprocess, "run") as run_mock2:
            ok_u, msg_u = bind_mount.bind_umount(self.target)
            self.assertTrue(ok_u)
            self.assertEqual(msg_u, "not mounted")
            run_mock2.assert_not_called()

        with patch.object(bind_mount, "is_mounted", return_value=True), \
             patch.object(bind_mount.subprocess, "run", return_value=Mock(returncode=0, stdout="", stderr="")):
            ok_over, err_over = bind_mount.bind_umount(self.target)
            self.assertFalse(ok_over)
            self.assertIn("叠挂", err_over)

    def test_remount_replace_order_and_failure_safety(self):
        events: list[str] = []

        def fake_umount(target, *, dry_run=False):
            events.append(f"umount:{target}")
            return True, "unmounted"

        def fake_write(src):
            events.append(f"write:{src}")
            src.write_bytes(b"\x89PNGnew")

        def fake_mount(src, target, *, dry_run=False):
            events.append(f"mount:{src}->{target}")
            return True, "mounted"

        with patch.object(bind_mount, "bind_umount", side_effect=fake_umount), \
             patch.object(bind_mount, "bind_mount_ro", side_effect=fake_mount):
            ok, _ = bind_mount.remount_replace(self.src, self.target, fake_write)
        self.assertTrue(ok)
        self.assertEqual(
            events,
            [f"umount:{self.target}", f"write:{self.src}", f"mount:{self.src}->{self.target}"],
        )

        # dry_run 不调任何写或子进程
        write_spy = Mock()
        with patch.object(bind_mount, "bind_umount", side_effect=AssertionError("dry_run")), \
             patch.object(bind_mount, "bind_mount_ro", side_effect=AssertionError("dry_run")):
            ok_d, msg_d = bind_mount.remount_replace(self.src, self.target, write_spy, dry_run=True)
        self.assertTrue(ok_d)
        self.assertEqual(msg_d, "dry-run")
        write_spy.assert_not_called()

        # umount 失败时绝不写 src
        write_spy2 = Mock()
        with patch.object(bind_mount, "bind_umount", return_value=(False, "busy")):
            ok_f, err_f = bind_mount.remount_replace(self.src, self.target, write_spy2)
        self.assertFalse(ok_f)
        self.assertEqual(err_f, "busy")
        write_spy2.assert_not_called()

    def test_bind_umount_defaults_to_data_root_and_stops_at_foreign_layer(self):
        foreign = f"101 1 8:1 /external/icon.png {self.target} ro - ext4 /dev/sda1 rw\n"
        owned = f"102 101 8:1 /@appdata/fntools/app-icons/icon.png {self.target} ro - ext4 /dev/sda1 rw\n"
        self.mountinfo.write_text(foreign + owned, encoding="utf-8")

        def unmount(argv):
            self.assertEqual(argv, ["umount", str(self.target)])
            self.mountinfo.write_text(foreign, encoding="utf-8")
            return True, ""

        with patch.object(bind_mount, "MOUNTINFO_PATH", self.mountinfo), \
             patch.object(env, "DATA_ROOT", Path("/vol1/@appdata/fntools")), \
             patch.object(bind_mount, "_run_mount_cmd", side_effect=unmount) as run:
            ok, error = bind_mount.bind_umount(self.target)
        self.assertFalse(ok)
        self.assertIn("不属于 FnTools", error)
        run.assert_called_once_with(["umount", str(self.target)])

    def test_bind_umount_allows_explicit_root_and_propagates_command_failure(self):
        self.mountinfo.write_text(
            f"101 1 8:1 {self.src} {self.target} ro - ext4 /dev/sda1 rw\n",
            encoding="utf-8",
        )
        with patch.object(bind_mount, "MOUNTINFO_PATH", self.mountinfo), \
             patch.object(env, "DATA_ROOT", self.root / "data"), \
             patch.object(bind_mount, "_run_mount_cmd", return_value=(False, "busy")) as run:
            self.assertFalse(bind_mount.bind_umount(self.target)[0])
            run.assert_not_called()
            self.assertEqual(bind_mount.bind_umount(self.target, owned_roots=(self.root,)), (False, "busy"))
            run.assert_called_once_with(["umount", str(self.target)])

    def test_docker_web_cleanup_keeps_files_on_foreign_mount(self):
        data = self.root / "data"
        static = self.root / "static"
        static.mkdir()
        self.mountinfo.write_text(
            f"101 1 8:1 /foreign/index.html {self.target} ro - ext4 /dev/sda1 rw\n",
            encoding="utf-8",
        )
        with patch.object(bind_mount, "MOUNTINFO_PATH", self.mountinfo), \
             patch.object(env, "DATA_ROOT", data), \
             patch.object(docker_web_mount, "DOCKER_HTML", self.target), \
             patch.object(docker_web_mount, "STATIC_DIR", static), \
             patch.object(bind_mount, "_run_mount_cmd") as run:
            source = docker_web_mount._html_copy_path()
            source.parent.mkdir(parents=True)
            source.write_text("FnTools copy", encoding="utf-8")
            result = docker_web_mount.sync_docker_web_mount(mapping={}, needed=False)
        self.assertFalse(result["ok"])
        self.assertTrue(result["mounted"])
        self.assertIn("不属于 FnTools", result["message"])
        self.assertTrue(static.is_dir())
        self.assertTrue(source.is_file())
        run.assert_not_called()

    def test_env_and_server_icon_sources_integration(self):
        self.assertIn("core/bind_mount.py", env.CODE_WATCH_FILES)
        self.assertIn("core/docker_web_mount.py", env.CODE_WATCH_FILES)
        for p in ("/api/patch-custom/docker-icon-manager/container-upload",
                  "/api/patch-custom/docker-icon-manager/container-assign"):
            self.assertIn(p, server.Handler.UPLOAD_PATHS)
            h_lim = server.Handler.__new__(server.Handler)
            self.assertEqual(h_lim._body_limit(p), server.Handler.UPLOAD_BODY_BYTES)
        for src_kind in ("container", "image-fallback"):
            mgr_patch = Mock(icon_bytes=Mock(return_value=b"\x89PNGok"))
            h = server.Handler.__new__(server.Handler)
            h.headers = {"Host": "nas.test:18080", "Origin": ""}
            h.path = "/api/docker-icon"
            h.json = Mock()
            h._send = Mock()
            with patch.object(server._patch, "get",
                              side_effect=lambda pid: mgr_patch if pid == "docker-icon-manager" else None), \
                 patch.object(h, "_auth_kind", return_value=""):
                h._api("GET", "/api/docker-icon", {"source": src_kind, "name": "item-1"})
            mgr_patch.icon_bytes.assert_called_once_with(src_kind, "item-1", cache_only=True)
            self.assertEqual(h._send.call_args.args[0], 200)
            self.assertEqual(h._send.call_args.kwargs["extra"]["Cache-Control"], "no-cache")

    def test_rollback_everything_sweeps_residual_mounts_even_when_disabled(self):
        residual = [
            "/usr/trim/www/apps/docker/index.html",
            "/usr/trim/www/static/app/icons/trim.docker/icon.png",
        ]
        disabled_patch = Mock()
        disabled_patch.meta.id = "disabled-patch"
        disabled_patch.meta.mode = "inject"
        disabled_patch.on_rollback = Mock()

        with tempfile.TemporaryDirectory(prefix="fntools-rb-sweep-") as tmp:
            state_path = Path(tmp) / "state.json"
            bak_dir = Path(tmp) / "backups"
            with patch.object(env, "BACKUP_DIR", bak_dir), \
                 patch.object(lifecycle._store.STATE, "path", state_path), \
                 patch.dict(lifecycle._REGISTRY, {"disabled-patch": disabled_patch}, clear=True), \
                 patch.object(lifecycle, "status_of", return_value=Mock(enabled=False)), \
                 patch.object(lifecycle._backup, "rollback_all", return_value=[]), \
                 patch.object(bind_mount, "mounted_targets", return_value=residual), \
                 patch.object(bind_mount, "bind_umount", return_value=(True, "unmounted")) as umount:
                out = lifecycle.rollback_everything()

        self.assertTrue(out["ok"])
        disabled_patch.on_rollback.assert_called_once()
        self.assertEqual(
            [c.args[0] for c in umount.call_args_list],
            [Path(p) for p in residual],
        )


if __name__ == "__main__":
    unittest.main()
