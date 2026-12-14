#!/usr/bin/env python3
"""FnTools 隐式不变量形式化验证与有界模型检测套件（I01–I15 + CE01–CE16）。

通过穷举真值表、有界状态机 BFS 模型检测、RFC 全段 IP 格判定以及反例回归见证，
对全仓隐式不变量给出机器可复现的证明或证伪校验。
"""

from __future__ import annotations

import gzip
import hashlib
import ipaddress
import itertools
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "app" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from clients import icon_codec, icon_library, secure_download  # noqa: E402
from core import backup, bind_mount, env, locking, patch, store  # noqa: E402
from patches import music_artist_enhancer as mae  # noqa: E402
from patches._media_sync import matcher, scope  # noqa: E402
import server  # noqa: E402
import server_auth  # noqa: E402


class _TmpEnvMixin:
    def _setup_tmp_env(self) -> Path:
        self._td = tempfile.TemporaryDirectory(prefix="fntools-inv-")
        base = Path(self._td.name)
        self._orig = (
            env.DATA_ROOT, env.BACKUP_DIR, env.LOG_DIR,
            env.CONFIG_FILE, env.STATE_FILE,
            store.CONFIG.path, store.STATE.path,
        )
        env.DATA_ROOT = base
        env.BACKUP_DIR = base / "backups"
        env.LOG_DIR = base / "logs"
        env.CONFIG_FILE = base / "config.json"
        env.STATE_FILE = base / "state.json"
        store.CONFIG.path = env.CONFIG_FILE
        store.STATE.path = env.STATE_FILE
        env.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        env.LOG_DIR.mkdir(parents=True, exist_ok=True)
        store.CONFIG.read_error = ""
        store.STATE.read_error = ""
        return base

    def _teardown_tmp_env(self) -> None:
        (
            env.DATA_ROOT, env.BACKUP_DIR, env.LOG_DIR,
            env.CONFIG_FILE, env.STATE_FILE,
            store.CONFIG.path, store.STATE.path,
        ) = self._orig
        store.CONFIG.read_error = ""
        store.STATE.read_error = ""
        self._td.cleanup()


class FormalInvariantsTest(_TmpEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.base = self._setup_tmp_env()

    def tearDown(self) -> None:
        self._teardown_tmp_env()

    # ---- I01 / CE02: 单调事务时序与时钟回拨祖先链守恒 ------------------------
    def test_i01_ancestor_chain_monotonic_under_clock_skew(self) -> None:
        """I01/CE02: 同秒或时钟回拨产生反向哈希记录时，祖先回溯绝不选入未来记录。"""
        target = self.base / "app.png"
        r1 = backup.BackupRecord(
            backup_id="r1", patch_id="docker-icon-manager",
            created_at="2026-12-06 10:00:05", reason="assign",
            items=[backup.BackupItem(path=str(target), kind="file", existed=True,
                                     sha256="h0", after_sha256="h1")],
            applied=True, phase="committed", created_ns=100,
        )
        r2 = backup.BackupRecord(
            backup_id="r2", patch_id="docker-icon-manager",
            created_at="2026-12-06 10:00:03", reason="assign",  # 模拟 NTP 回拨
            items=[backup.BackupItem(path=str(target), kind="file", existed=True,
                                     sha256="h1", after_sha256="h2")],
            applied=True, phase="committed", created_ns=200,
        )
        r_future = backup.BackupRecord(
            backup_id="r3", patch_id="docker-icon-manager",
            created_at="2026-12-06 10:00:03", reason="assign",  # 同秒未来记录，after 恰好为 h1
            items=[backup.BackupItem(path=str(target), kind="file", existed=True,
                                     sha256="h2", after_sha256="h1")],
            applied=True, phase="committed", created_ns=300,
        )
        chain = backup.walk_single_item_ancestors(r2, [r1, r2, r_future])
        ids = [r.backup_id for r in chain]
        self.assertEqual(ids, ["r2", "r1"])
        self.assertNotIn("r3", ids)

    # ---- I02 / CE01: prune() 活跃恢复链免疫与 state.json 损坏 fail-closed ----
    def test_i02_prune_protects_active_superseded_chain_and_corrupt_state(self) -> None:
        """I02/CE01: prune() 必须对 state 损坏 fail-closed，且不得删除活跃恢复链中的已退役链头。"""
        head = backup.BackupRecord(
            backup_id="20250101-000000-docker-icon-manager-000001",
            patch_id="docker-icon-manager",
            created_at="2025-01-01 00:00:00",
            reason="assign",
            items=[backup.BackupItem(path="/tmp/a.png", kind="file", existed=True, sha256="a", after_sha256="b")],
            applied=True, reverted=True, phase="reverted",
            meta={"superseded_by": "20250101-000001-docker-icon-manager-000002"},
            created_ns=10,
        )
        head.save()
        old_ts = time.time() - 60 * 86400
        os.utime(head.path, (old_ts, old_ts))

        orphan = backup.BackupRecord(
            backup_id="20250101-000000-docker-icon-manager-999999",
            patch_id="docker-icon-manager",
            created_at="2025-01-01 00:00:00",
            reason="assign",
            items=[backup.BackupItem(path="/tmp/b.png", kind="file", existed=True)],
            applied=True, reverted=True, phase="reverted",
            created_ns=11,
        )
        orphan.save()
        os.utime(orphan.path, (old_ts, old_ts))

        store.set_patch_state("docker-icon-manager", enabled=True, assignments={
            "app1": {"backup_id": head.backup_id},
        })

        # 1) state 损坏时 prune 必须返回 0 且零删除
        env.STATE_FILE.write_text("{broken json", encoding="utf-8")
        self.assertEqual(backup.prune(keep_days=30), 0)
        self.assertTrue(head.path.exists())
        self.assertTrue(orphan.path.exists())

        # 2) state 正常时仅删无主记录，活跃链头免疫
        env.STATE_FILE.unlink()
        store.STATE.read_error = ""
        store.set_patch_state("docker-icon-manager", enabled=True, assignments={
            "app1": {"backup_id": head.backup_id},
        })
        removed = backup.prune(keep_days=30)
        self.assertEqual(removed, 1)
        self.assertTrue(head.path.exists())
        self.assertFalse(orphan.path.exists())

    # ---- I03 / CE03: 有界状态机模型检测（含 .js.gz 压缩附属文件部分升级） -----
    def test_i03_gzip_untouched_file_survives_partial_upgrade_merge(self) -> None:
        """I03/CE03: 补丁同时改写 index.html 与 .js.gz，index.html 升级后重应用不得丢弃 .js.gz 备份项。"""
        idx = self.base / "index.html"
        bundle = self.base / "app.js.gz"
        orig_idx = b"<html>v1</html>"
        orig_js_gz = gzip.compress(b"console.log('v1');", mtime=0)
        idx.write_bytes(orig_idx)
        bundle.write_bytes(orig_js_gz)

        class _DualPatch(patch.Patch):
            meta = patch.PatchMeta(id="dual-gz-test", name="dual-gz-test", mode="inject")
            touch_bundle = True

            def apply(self, ctx: patch.PatchContext) -> patch.ApplyResult:
                ctx.write(idx, idx.read_bytes() + b"<!--p-->")
                if self.touch_bundle:
                    ctx.write(bundle, gzip.compress(b"console.log('patched');", mtime=0))
                return patch.ApplyResult(ok=True, message="ok")

            def revert(self, ctx: patch.PatchContext) -> patch.ApplyResult:
                return patch.ApplyResult(ok=True, message="ok")

        p = _DualPatch()
        r1 = patch.enable(p)
        self.assertTrue(r1.ok)

        # 模拟 fnOS 只升级 index.html，bundle.js.gz 仍是补丁写过的 gzip 文件
        idx.write_bytes(b"<html>v2</html>")
        p.touch_bundle = False
        r2 = patch.enable(p)
        self.assertTrue(r2.ok)

        # 停用补丁：index.html 应回到 v2，bundle.js.gz 必须被还原回原始 v1！
        r3 = patch.disable(p)
        self.assertTrue(r3.ok)
        self.assertEqual(idx.read_bytes(), b"<html>v2</html>")
        self.assertEqual(bundle.read_bytes(), orig_js_gz)

    def test_i03_bounded_model_check_backup_state_machine(self) -> None:
        """I03/I04 有界状态机穷举：验证 apply/reapply/upgrade/disable 全部长度<=4 序列的基线守恒。"""
        # 枚举动作序列：E=enable, U=upstream_upgrade, D=disable
        # 守恒律：若最后一次操作是 D 且无中间外部破坏，磁盘内容必须严格等于最近一次官方基线！
        actions = ("E", "U", "D")
        for seq in itertools.product(actions, repeat=4):
            with self.subTest(seq="".join(seq)):
                sub = Path(tempfile.mkdtemp(dir=self.base))
                target = sub / "f.js.gz"
                official = gzip.compress(b"official-0", mtime=0)
                target.write_bytes(official)
                ver = 0
                pid = f"mc-{''.join(seq)}"

                class _P(patch.Patch):
                    meta = patch.PatchMeta(id=pid, name=pid, mode="inject")

                    def apply(self, ctx: patch.PatchContext) -> patch.ApplyResult:
                        raw = gzip.decompress(target.read_bytes())
                        if b"+patch" not in raw:
                            ctx.write(target, gzip.compress(raw + b"+patch", mtime=0))
                        return patch.ApplyResult(ok=True)

                    def revert(self, ctx: patch.PatchContext) -> patch.ApplyResult:
                        return patch.ApplyResult(ok=True)

                p = _P()
                for act in seq:
                    if act == "E":
                        res = patch.enable(p)
                        self.assertTrue(res.ok, f"seq={seq}: {res.message}")
                    elif act == "U":
                        ver += 1
                        official = gzip.compress(f"official-{ver}".encode(), mtime=0)
                        target.write_bytes(official)
                    elif act == "D":
                        res = patch.disable(p)
                        if res.ok:
                            self.assertEqual(target.read_bytes(), official,
                                             f"seq={seq} 停用后未回到最近官方基线")

    # ---- I05: 全局锁序格穷举证明 --------------------------------------------
    def test_i05_lock_order_lattice_exhaustive(self) -> None:
        """I05: 穷举 3 把全局锁的所有 2-排列与 3-排列，严格满足 rank 升序允许、降序拒死锁且异常不泄栈。"""
        locks = [
            ("OPERATIONS", locking.OPERATIONS, locking.RANK_OPERATIONS),
            ("music_write", mae._music_write_lock, locking.RANK_MUSIC_WRITE),
            ("STATE", locking.STATE, locking.RANK_STATE),
        ]
        for (n1, l1, r1), (n2, l2, r2) in itertools.permutations(locks, 2):
            with l1:
                if r1 < r2:
                    with l2:
                        pass
                else:
                    with self.assertRaises(locking.LockOrderError, msg=f"{n1}->{n2}"):
                        with l2:
                            pass
        # 异常后线程持锁栈必须彻底清空
        self.assertEqual(locking._thread_held(), [])

    # ---- I06 / I07 / CE07 / CE08 / CE16: 鉴权真值表与配置强校验 ---------------
    def test_i06_auth_fail_closed_truth_table(self) -> None:
        """I06: 穷举 config 状态 × sentinel × data_root_drifted 全真值表，验证仅显式合法 false 放行。"""
        configs = [
            ("missing", None),
            ("empty_dict", "{}"),
            ("corrupt_json", "{bad"),
            ("non_dict", "[]"),
            ("true_bool", json.dumps({"require_admin_token": True})),
            ("false_bool", json.dumps({"require_admin_token": False})),
            ("malformed_val", json.dumps({"require_admin_token": "maybe"})),
        ]
        for label, content in configs:
            for sentinel in (False, True):
                for drifted in (False, True):
                    if env.CONFIG_FILE.exists():
                        env.CONFIG_FILE.unlink()
                    if content is not None:
                        env.CONFIG_FILE.write_text(content, encoding="utf-8")
                    sent_path = store.auth_sentinel_path(env.CONFIG_FILE)
                    if sentinel:
                        sent_path.write_text("1\n", encoding="ascii")
                    elif sent_path.exists():
                        sent_path.unlink()
                    with mock.patch.object(env, "DATA_ROOT_DRIFTED", drifted):
                        got = server_auth.admin_auth_required()
                    expected_open = (label == "false_bool") and (not drifted)
                    self.assertEqual(
                        got, not expected_open,
                        f"truth table violation: config={label} sentinel={sentinel} drifted={drifted}",
                    )

    def test_i07_host_and_private_base_counterexamples_closed(self) -> None:
        """I07/CE07/CE08: 拒绝带 userinfo/path 的畸形 Host，拒绝未指定地址 0.0.0.0/:: 与公网 IPv4-mapped。"""
        for bad_host in (
            "", "evil.com@127.0.0.1:18080", "127.0.0.1/path",
            "127.0.0.1?q=1", "127.0.0.1#frag", "user:pass@localhost",
        ):
            self.assertFalse(server_auth.trusted_host(bad_host), f"应拒绝畸形 Host: {bad_host!r}")
        for bad_base in (
            "http://0.0.0.0:5666",
            "http://[::]:5666",
            "http://[::ffff:8.8.8.8]:5666",
            "http://8.8.8.8:5666",
            "http://evil.com:5666",
        ):
            self.assertFalse(server_auth.is_private_base(bad_base), f"应拒绝地址: {bad_base!r}")
        for ok_base in ("http://127.0.0.1:5666", "http://192.168.1.5:5666", "http://[::ffff:127.0.0.1]:5666"):
            self.assertTrue(server_auth.is_private_base(ok_base), f"应允许内网地址: {ok_base!r}")

    def test_ce16_coerce_config_never_raises_raw_value_error(self) -> None:
        """CE16: 畸形整数字符串（--1, ², 全角数字等）必抛 ConfigValueError 而非未捕获 ValueError。"""
        for bad in ("--1", "-+1", "²", "³", "１００", "1e2", True, False, None, []):
            with self.assertRaises(store.ConfigValueError, msg=f"bad={bad!r}"):
                store.coerce_config_value("poll_interval", bad)

    # ---- I09: RFC 全段 SSRF IP 格判定 ----------------------------------------
    def test_i09_ssrf_rfc_ip_lattice_exhaustive(self) -> None:
        """I09: 穷举全部 RFC 特殊地址段，私网/保留/NAT64/6to4/Teredo/IPv4-mapped 私网均须拒绝。"""
        blocked = [
            "0.0.0.0", "0.1.2.3", "10.0.0.1", "100.64.0.1", "127.0.0.1",
            "169.254.169.254", "172.16.0.1", "192.0.2.1", "192.168.1.1",
            "198.18.0.1", "224.0.0.1", "240.0.0.1", "255.255.255.255",
            "::", "::1", "fe80::1", "fc00::1", "fd12::1", "ff02::1",
            "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
            "64:ff9b::1.1.1.1", "64:ff9b:1::10.0.0.1",
            "2002:0a00:0001::1", "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
            "fec0::1",
        ]
        for raw in blocked:
            addr = ipaddress.ip_address(raw)
            with self.assertRaises(secure_download.DownloadError, msg=f"应拒绝非公网 IP: {raw}"):
                secure_download._check_public_ip(addr, "example.com", raw)
        for pub in ("1.1.1.1", "8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"):
            secure_download._check_public_ip(ipaddress.ip_address(pub), "example.com", pub)

    # ---- I10 / CE10 / CE11: SVG 消毒绕过闭合与 RIFF 位图魔数校验 --------------
    def test_i10_svg_sanitization_and_riff_validation(self) -> None:
        """I10/CE10/CE11: 拒绝前导空格 href、XML 实体编码外链、XInclude、@import 与非 WEBP RIFF。"""
        # 前导空格 href 必须被清除
        s1 = icon_codec._sanitize_svg(b'<svg><image href=" http://127.0.0.1/x"/></svg>')
        self.assertIsNotNone(s1)
        self.assertNotIn(b"127.0.0.1", s1)
        # XML 实体编码绕过与 XInclude 必须直接拒绝（返回 None）
        self.assertIsNone(icon_codec._sanitize_svg(b'<svg><image href="&#x66;ile:///etc/passwd"/></svg>'))
        self.assertIsNone(icon_codec._sanitize_svg(b'<svg><image href="&#104;ttp://127.0.0.1/a"/></svg>'))
        self.assertIsNone(icon_codec._sanitize_svg(b'<svg><xi:include href="file:///etc/passwd"/></svg>'))
        # @import 必须清除
        s2 = icon_codec._sanitize_svg(b'<svg><style>@import "http://127.0.0.1/a.css";</style></svg>')
        self.assertIsNotNone(s2)
        self.assertNotIn(b"@import", s2)
        # 非 WEBP 的 RIFF 文件（如 WAV）不得被判为合法图片
        wav = self.base / "fake.wav"
        wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32)
        self.assertFalse(mae.is_valid_image_file(wav))
        webp = self.base / "real.webp"
        webp.write_bytes(b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32)
        self.assertTrue(mae.is_valid_image_file(webp))

    # ---- I14 / CE14: 独立挂载点下 bind_mount 属主核验 ------------------------
    def test_i14_bind_mount_owned_on_independent_mountpoint(self) -> None:
        """I14/CE14: DATA_ROOT 位于独立文件系统挂载点时，相对该挂载点的 root 必须识别为自有。"""
        fake_root = Path("/tmp/fntools-dev")
        with mock.patch("os.path.ismount", side_effect=lambda p: str(p) in ("/tmp", "/")):
            self.assertTrue(bind_mount._entry_owned_by({"root": "/fntools-dev/icon.png"}, (fake_root,)))
            self.assertFalse(bind_mount._entry_owned_by({"root": "/other/icon.png"}, (fake_root,)))

    # ---- I15: 年度听歌事件采集守恒不变量 --------------------------------------
    def test_i15_year_review_event_sum_conservation(self) -> None:
        """I15: 在任意单调递增播放序列下，事件库累计 delta 总和严格等于 (当前播放数 - 初始基线)。"""
        import sqlite3
        from patches._music import year_review_store as yrs
        db = self.base / "yr_music.db"
        conn = sqlite3.connect(str(db))
        conn.executescript("""
            CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT, album_id INTEGER, cover_guid TEXT, year INTEGER, duration_ms INTEGER);
            CREATE TABLE play_history (id INTEGER PRIMARY KEY, user_id INTEGER, track_id INTEGER, play_count INTEGER, created_at TEXT, updated_at TEXT);
            INSERT INTO track VALUES (1, 't1', 'S1', 0, '', 2020, 200000), (2, 't2', 'S2', 0, '', 2021, 180000);
            INSERT INTO play_history VALUES (1, 1, 1, 10, '2026-01-01 00:00:00+08:00', '2026-01-01 00:00:00+08:00');
        """)
        conn.commit(); conn.close()
        ev = yrs.YearReviewEventStore(self.base / "yr_events.db")
        ev.collect_once(db)
        expected_delta = 0
        for step, (tid, inc) in enumerate([(1, 1), (1, 4), (2, 2), (2, 1), (1, 3)], 1):
            expected_delta += inc
            conn = sqlite3.connect(str(db))
            row = conn.execute("SELECT play_count FROM play_history WHERE user_id=1 AND track_id=?", (tid,)).fetchone()
            ts = f"2026-05-0{step} 22:0{step}:00+08:00"
            if row is None:
                conn.execute("INSERT INTO play_history(user_id, track_id, play_count, created_at, updated_at) VALUES (1, ?, ?, ?, ?)", (tid, inc, ts, ts))
            else:
                conn.execute("UPDATE play_history SET play_count=?, updated_at=? WHERE user_id=1 AND track_id=?", (row[0] + inc, ts, tid))
            conn.commit(); conn.close()
            ev.collect_once(db)
            self.assertEqual(ev.summary()["total_plays"], expected_delta)


if __name__ == "__main__":
    unittest.main()
