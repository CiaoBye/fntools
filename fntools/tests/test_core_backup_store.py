#!/usr/bin/env python3
"""核心底座综合测试：Backup/Rollback、Patch 事务、Store/Config、BindMount、IconRecovery 与 Locking。"""
from __future__ import annotations

import json
import os
import stat
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _helpers as H  # noqa: E402

from core import backup, bind_mount, env, exec as cexec, fs, icon_recovery, js_bundle, locking, log, patch, store  # noqa: E402


class CoreBackupStoreTests(unittest.TestCase):
    def test_backup_modify_create_delete_and_drift_protection(self):
        with H.isolated_env() as root:
            existing = root / "target.txt"
            existing.write_text("v0", encoding="utf-8")
            os.chmod(existing, 0o640)
            added = root / "added.txt"

            mgr = backup.BackupManager("p1", "apply p1")
            backup.write_file_tracked(mgr, existing, "v1")
            backup.write_file_tracked(mgr, added, "new")
            rec = mgr.commit()
            self.assertEqual(existing.read_text(), "v1")
            self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o640)

            # 外部漂移保护：非 force 跳过，force 还原
            existing.write_text("external-upgrade", encoding="utf-8")
            prev = backup.preview_rollback(rec.backup_id)
            self.assertFalse(prev["ok"])
            self.assertTrue(any(i["action"] == "skip" for i in prev["items"]))
            rb = backup.rollback_record(rec.backup_id, force=False)
            self.assertEqual(len(rb["skipped"]), 1)
            self.assertEqual(existing.read_text(), "external-upgrade")
            self.assertFalse(added.exists())

            rb_force = backup.rollback_record(rec.backup_id, force=True)
            self.assertEqual(rb_force["errors"], [])
            self.assertEqual(rb_force["skipped"], [])
            self.assertEqual(existing.read_text(), "v0")
            self.assertTrue(backup.find_record(rec.backup_id).reverted)

    def test_dir_and_symlink_backup_rollback_and_gc(self):
        with H.isolated_env() as root:
            d = root / "tree"
            d.mkdir()
            (d / "a.txt").write_text("orig", encoding="utf-8")
            lnk = root / "link"
            os.symlink("destA", lnk)

            mgr = backup.BackupManager("pdir", "apply pdir")
            mgr.track(d); mgr.track(lnk)
            (d / "a.txt").write_text("patched", encoding="utf-8")
            lnk.unlink(); os.symlink("destB", lnk)
            rec = mgr.commit()

            # 目录外部漂移阻止非 force 回滚
            (d / "extra.txt").write_text("ext", encoding="utf-8")
            rb = backup.rollback_record(rec.backup_id, force=False)
            self.assertTrue(rb["skipped"])
            self.assertEqual(os.readlink(lnk), "destA")
            # force 完整还原
            rb2 = backup.rollback_record(rec.backup_id, force=True)
            self.assertEqual(rb2["errors"], [])
            self.assertEqual((d / "a.txt").read_text(), "orig")
            self.assertFalse((d / "extra.txt").exists())

            # 删除记录与 blob GC
            self.assertTrue(backup.delete_record(rec.backup_id))
            self.assertIsNone(backup.find_record(rec.backup_id))

    def test_corrupt_record_fails_closed_on_gc_and_rollback_all(self):
        with H.isolated_env() as root:
            bad = env.BACKUP_DIR / "corrupt.json"
            bad.write_text("{broken", encoding="utf-8")
            recs, corrupt = backup.scan_records()
            self.assertEqual(len(corrupt), 1)
            res = backup.rollback_all()
            self.assertTrue(any(r["errors"] for r in res))
            self.assertEqual(backup.gc_blobs(), 0)

    def test_patch_enable_dry_run_verify_fail_and_reapply_fold(self):
        with H.isolated_env() as root:
            target = root / "file.txt"
            target.write_text("orig", encoding="utf-8")

            class DemoPatch(patch.Patch):
                meta = patch.PatchMeta(id="demo-tx", name="Demo", mode="inject")
                fail_verify = False
                ver = "v1"
                def apply(self, ctx):
                    ctx.write(target, f"patched-{self.ver}")
                    return patch.ApplyResult(ok=True, message="ok")
                def verify(self, ctx):
                    return (False, "bad") if self.fail_verify else (True, "")

            p = DemoPatch()
            # dry-run 不改文件不留备份
            dr = patch.enable(p, dry_run=True)
            self.assertTrue(dr.ok)
            self.assertEqual(target.read_text(), "orig")
            self.assertEqual(backup.list_records(), [])

            # verify 失败自动回滚
            p.fail_verify = True
            r_fail = patch.enable(p)
            self.assertFalse(r_fail.ok)
            self.assertEqual(target.read_text(), "orig")

            # 正常启用 → 连续重应用保留首次基线
            p.fail_verify = False
            r1 = patch.enable(p)
            self.assertTrue(r1.ok)
            p.ver = "v2"
            r2 = patch.enable(p)
            self.assertTrue(r2.ok)
            self.assertEqual(r2.backup_id, r1.backup_id)

            # 停用还原回 orig
            rd = patch.disable(p)
            self.assertTrue(rd.ok)
            self.assertEqual(target.read_text(), "orig")

    def test_store_atomic_corrupt_bak_fallback_and_config_coercion(self):
        with H.isolated_env() as root:
            store.CONFIG.set("poll_interval", 120)
            store.CONFIG.set("emby_url", "http://192.168.1.2:8096")
            store.CONFIG.set("emby_token", "secret1234567890")
            # 修改地址未传新凭据时自动清空旧凭据
            cleared = store.update_config({"emby_url": "http://192.168.1.9:8096"})
            self.assertEqual(cleared, ["emby_token"])
            self.assertEqual(store.CONFIG.get("emby_token"), "")

            # 损坏 config.json 时回退 .bak 且拒绝覆盖写入
            env.CONFIG_FILE.write_text("{corrupt", encoding="utf-8")
            store.CONFIG._cache_key = None
            view = store.CONFIG.all()
            self.assertTrue(store.CONFIG.read_error)
            self.assertEqual(view["poll_interval"], 120)
            with self.assertRaises(store.StoreReadError):
                store.CONFIG.set("poll_interval", 99)

            # 校验类型与边界
            self.assertIs(store.coerce_config_value("sync_enabled", "false"), False)
            self.assertEqual(store.coerce_config_value("poll_interval", "300"), 300)
            self.assertEqual(store.coerce_config_value("image_types", "Primary,Logo,Primary"), ["Primary", "Logo"])
            with self.assertRaises(store.ConfigValueError):
                store.coerce_config_value("poll_interval", -1)
            with self.assertRaises(store.ConfigValueError):
                store.coerce_config_value("emby_url", "ftp://bad")
            with self.assertRaises(store.ConfigValueError):
                store.coerce_config_value("assets_dir", "../etc")
            with self.assertRaises(store.ConfigValueError):
                store.coerce_config_value("tmdb_proxy_url", "http://127.0.0.1:7890/path?x=1")
            self.assertEqual(store.coerce_config_value("update_proxy_url", "http://u:p@127.0.0.1:7890"), "http://u:p@127.0.0.1:7890")
            with self.assertRaises(store.ConfigValueError):
                store.coerce_config_value("emby_url", "http://u:p@127.0.0.1:8096")

    def test_icon_recovery_chain_and_upgrade_reset(self):
        with H.isolated_env() as root:
            icon = root / "app.png"
            icon.write_bytes(H.make_png(4, 4, (1, 2, 3, 255)))
            m1 = backup.BackupManager("docker-icon-manager", "icon1")
            backup.write_file_tracked(m1, icon, H.make_png(4, 4, (10, 20, 30, 255)))
            r1 = m1.commit()
            prev = {"backup_id": r1.backup_id}

            m2 = backup.BackupManager("docker-icon-manager", "icon2")
            backup.write_file_tracked(m2, icon, H.make_png(4, 4, (40, 50, 60, 255)))
            m2.commit()
            kept = icon_recovery.finish_write("docker-icon-manager", icon, prev, m2)
            self.assertEqual(kept.backup_id, r1.backup_id)

            # 外部升级替换后，新写入以新官方图为恢复点
            icon.write_bytes(H.make_png(4, 4, (99, 99, 99, 255)))
            m3 = backup.BackupManager("docker-icon-manager", "icon3")
            backup.write_file_tracked(m3, icon, H.make_png(4, 4, (77, 77, 77, 255)))
            m3.commit()
            kept3 = icon_recovery.finish_write("docker-icon-manager", icon, {"backup_id": kept.backup_id}, m3)
            self.assertEqual(kept3.backup_id, m3.record.backup_id)

    def test_bind_mount_ownership_strict_and_remount_compensation(self):
        with H.isolated_env() as root:
            src, dst = root / "src.png", root / "dst.png"
            src.write_bytes(b"v1"); dst.write_bytes(b"orig")
            mi = root / "mountinfo"
            mi.write_text(f"1 2 0:1 {src} {dst} ro - ext4 /dev/sda rw\n", encoding="utf-8")
            with mock.patch.object(bind_mount, "MOUNTINFO_PATH", mi):
                self.assertTrue(bind_mount.is_mounted(dst, strict=True))
                self.assertIn(str(dst), bind_mount.mounted_targets(root, strict=True))
                # 非 FnTools 挂载拒绝卸载
                mi.write_text(f"1 2 0:1 /other/file {dst} ro - ext4 /dev/sda rw\n", encoding="utf-8")
                ok, msg = bind_mount.bind_umount(dst, owned_roots=(root,))
                self.assertFalse(ok); self.assertIn("不属于 FnTools", msg)
            # mountinfo 不可读时 strict 抛 MountInfoError
            with mock.patch.object(bind_mount, "MOUNTINFO_PATH", root / "missing"):
                with self.assertRaises(bind_mount.MountInfoError):
                    bind_mount.is_mounted(dst, strict=True)
            # remount_replace 写入失败自动恢复旧字节
            with mock.patch.object(bind_mount, "is_mounted", return_value=True), \
                 mock.patch.object(bind_mount, "bind_umount", return_value=(True, "ok")), \
                 mock.patch.object(bind_mount, "bind_mount_ro", return_value=(True, "mounted")):
                ok, _ = bind_mount.remount_replace(src, dst, lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
                self.assertFalse(ok)
                self.assertEqual(src.read_bytes(), b"v1")

    def test_fs_log_runner_js_bundle_and_lock_order(self):
        with H.isolated_env() as root:
            # symlink 拒绝读取
            real = root / "a.txt"; real.write_text("hi")
            lnk = root / "l.txt"; os.symlink(real, lnk)
            self.assertIsNone(fs.read_regular_nofollow(lnk))
            self.assertEqual(fs.read_regular_nofollow(real), b"hi")
            # js_bundle gzip 透明读写
            import gzip
            gz = root / "app.js"; gz.write_bytes(gzip.compress(b"console.log(1);"))
            self.assertEqual(js_bundle.read_bundle_text(gz), "console.log(1);")
            self.assertEqual(js_bundle.encode_bundle_like(gz, "x")[:2], b"\x1f\x8b")
            # Runner dry-run 与异常命令
            r = cexec.Runner(dry_run=True)
            self.assertTrue(r.run(["echo", "ok"]).dry_run)
            self.assertEqual(cexec.Runner().run("echo 'unterminated").rc, 2)
            # log tail
            for i in range(15):
                log.info(f"line-{i}")
            self.assertEqual(len(log.tail(env.APP_LOG, 5)), 5)
            # 锁序校验
            with locking.STATE:
                with self.assertRaises(locking.LockOrderError):
                    with locking.OPERATIONS:
                        pass

    def test_rollback_handoff_recovery_and_unknown_fingerprint_fail_closed(self):
        with H.isolated_env() as root:
            # H1: 文件已回滚进入 rollback-handoff 后，重启对账可幂等完成状态交接
            target = root / "app.conf"
            target.write_text("orig", encoding="utf-8")
            mgr = backup.BackupManager("p-handoff", "apply p-handoff")
            mgr.track(target)
            target.write_text("patched", encoding="utf-8")
            rec = mgr.commit()
            store.set_patch_state("p-handoff", enabled=True, backup_id=rec.backup_id)

            rb = backup.rollback_record(rec.backup_id, finalize_reverted=False)
            self.assertEqual(rb["restored"], [str(target)])
            mid = backup.find_record(rec.backup_id)
            self.assertFalse(mid.reverted)
            self.assertEqual(mid.phase, "rollback-handoff")
            self.assertIn(rec.backup_id, [r.backup_id for r in backup.interrupted_records()])

            from core import patch as _patch_mod
            self.assertEqual(_patch_mod.reconcile_rollback_handoffs(), 1)
            done = backup.find_record(rec.backup_id)
            self.assertTrue(done.reverted)
            self.assertEqual(done.phase, "reverted")
            self.assertFalse(store.patch_state("p-handoff").get("enabled"))

            # H2: 写后指纹缺失时，非 force 回滚不得覆盖或删除目标文件
            f_mod = root / "mod.conf"
            f_mod.write_text("v1", encoding="utf-8")
            f_new = root / "new.conf"
            mgr2 = backup.BackupManager("p-nofp", "apply p-nofp")
            mgr2.track(f_mod); mgr2.track(f_new)
            f_mod.write_text("v2", encoding="utf-8"); f_new.write_text("added", encoding="utf-8")
            rec2 = mgr2.commit()
            raw = json.loads(rec2.path.read_text(encoding="utf-8"))
            for it in raw["items"]:
                it["after_sha256"] = None
            rec2.path.write_text(json.dumps(raw), encoding="utf-8")

            rb_safe = backup.rollback_record(rec2.backup_id, force=False)
            self.assertEqual(len(rb_safe["skipped"]), 2)
            self.assertEqual(f_mod.read_text(encoding="utf-8"), "v2")
            self.assertTrue(f_new.exists())
            rb_force = backup.rollback_record(rec2.backup_id, force=True)
            self.assertEqual(rb_force["errors"], [])
            self.assertEqual(f_mod.read_text(encoding="utf-8"), "v1")
            self.assertFalse(f_new.exists())

            # M7: 已挂载但 src 与 target 均无法备份旧内容时拒绝卸载
            from core import bind_mount
            missing_src, missing_tgt = root / "missing.src", root / "missing.tgt"
            with mock.patch.object(bind_mount, "_is_mounted_auto", return_value=True), \
                 mock.patch.object(bind_mount, "_read_mount_entries", return_value=[]), \
                 mock.patch.object(bind_mount, "_call_umount") as m_umount:
                ok_r, msg_r = bind_mount.remount_replace(missing_src, missing_tgt, lambda p: p.write_bytes(b"new"))
                self.assertFalse(ok_r)
                self.assertIn("无法备份", msg_r)
                m_umount.assert_not_called()

    def test_backup_delete_unlocks_disabled_pending_corrupt_and_force_detaches(self):
        with H.isolated_env() as root:
            # 1) 补丁停用后清空 backup_id，原备份可直接删除且不再被 in_use_by 锁死
            f = root / "cfg.txt"; f.write_text("v0", encoding="utf-8")
            class _P(patch.Patch):
                meta = patch.PatchMeta(id="p-del", name="PDel", mode="inject")
                def apply(self, ctx):
                    ctx.write(f, "v1")
                    return patch.ApplyResult(ok=True, message="ok")
            p = _P()
            r_en = patch.enable(p)
            self.assertTrue(r_en.ok and r_en.backup_id)
            self.assertEqual(backup.in_use_by(r_en.backup_id), "p-del")
            self.assertTrue(patch.disable(p).ok)
            self.assertIsNone(store.patch_state("p-del").get("backup_id"))
            self.assertIsNone(backup.in_use_by(r_en.backup_id))
            self.assertTrue(backup.delete_record(r_en.backup_id))

            # 2) 未关联活跃补丁的 pending / rollback-pending 中断记录不再永久锁死删除
            f2 = root / "pend.txt"; f2.write_text("a", encoding="utf-8")
            mgr = backup.BackupManager("p-pend", "apply p-pend")
            mgr.track(f2)
            self.assertEqual(mgr.record.phase, "pending")
            self.assertIsNone(backup.in_use_by(mgr.record.backup_id))
            self.assertTrue(backup.delete_record(mgr.record.backup_id))

            # 3) 活跃恢复点 force=True 删除会同步清理 state.backup_id 与 assignments 引用
            f3 = root / "live.txt"; f3.write_text("x", encoding="utf-8")
            m3 = backup.BackupManager("docker-icon-manager", "icon")
            backup.write_file_tracked(m3, f3, "y")
            rec3 = m3.commit()
            store.set_patch_state("docker-icon-manager", enabled=True, backup_id=rec3.backup_id,
                                  assignments={"nginx": {"backup_id": rec3.backup_id, "file": "nginx.png"}})
            self.assertEqual(backup.in_use_by(rec3.backup_id), "docker-icon-manager")
            self.assertTrue(backup.delete_record(rec3.backup_id, force=True))
            self.assertIsNone(backup.find_record(rec3.backup_id))
            st3 = store.patch_state("docker-icon-manager")
            self.assertIsNone(st3.get("backup_id"))
            self.assertIsNone(st3["assignments"]["nginx"]["backup_id"])

            # 4) 损坏的备份 .json 文件也可被 delete_record 安全删除，但拒绝 "." 等点号路径防误删 trees/
            bad = env.BACKUP_DIR / "broken-rec.json"
            bad.write_text("{corrupt", encoding="utf-8")
            self.assertTrue(backup.delete_record("broken-rec"))
            self.assertFalse(bad.exists())
            tree_guard = env.BACKUP_DIR / "trees" / "keep-me"
            tree_guard.mkdir(parents=True)
            (env.BACKUP_DIR / "..json").write_text("{bad", encoding="utf-8")
            self.assertFalse(backup.delete_record("."))
            self.assertTrue(tree_guard.is_dir())


if __name__ == "__main__":
    unittest.main()
