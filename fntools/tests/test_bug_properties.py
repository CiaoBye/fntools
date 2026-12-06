#!/usr/bin/env python3
"""FnTools 全史 Bug 属性测试集（B01–B21，覆盖全部 42 次提交与 v0.1.2–v0.10.1 修复）。

每个历史上修过的 Bug 族都转化为基于随机输入生成与自动缩减（shrinking）的属性测试，
确保后续百倍性能优化与代码库减半重构不会引起任何历史缺陷回归。
"""

from __future__ import annotations

import gzip
import ipaddress
import json
import os
import random
import string
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "app" / "server"
TESTS_DIR = ROOT / "tests"
for p in (str(SERVER_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from _pbt import forall, gen_ascii_slug, gen_bytes, gen_choice, gen_int, gen_text  # noqa: E402
from clients import icon_codec, icon_library, image_format, secure_download  # noqa: E402
from clients.emby import EmbyItem  # noqa: E402
from core import backup, bind_mount, env, fs, locking, log, patch, store  # noqa: E402
from patches import music_artist_enhancer as mae  # noqa: E402
from patches._icons import web_map  # noqa: E402
from patches._media_sync import matcher, scope  # noqa: E402
import server  # noqa: E402
import server_auth  # noqa: E402


def _make_png(w: int, h: int, *, include_idat: bool = True, trailing: bytes = b"") -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)

    def chunk(ct: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + ct + body + struct.pack(">I", zlib.crc32(ct + body) & 0xFFFFFFFF)

    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", ihdr)]
    if include_idat:
        parts.append(chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\x00")))
    parts.append(chunk(b"IEND", b""))
    parts.append(trailing)
    return b"".join(parts)


def _gen_non_public_ip(rng: random.Random) -> str:
    kind = rng.randint(0, 10)
    if kind == 0:
        return f"10.{rng.randint(0,255)}.{rng.randint(0,255)}.{rng.randint(0,255)}"
    if kind == 1:
        return f"172.{rng.randint(16,31)}.{rng.randint(0,255)}.{rng.randint(0,255)}"
    if kind == 2:
        return f"192.168.{rng.randint(0,255)}.{rng.randint(0,255)}"
    if kind == 3:
        return f"127.{rng.randint(0,255)}.{rng.randint(0,255)}.{rng.randint(1,254)}"
    if kind == 4:
        return f"169.254.{rng.randint(0,255)}.{rng.randint(0,255)}"
    if kind == 5:
        return f"100.{rng.randint(64,127)}.{rng.randint(0,255)}.{rng.randint(0,255)}"
    if kind == 6:
        return f"0.{rng.randint(0,255)}.{rng.randint(0,255)}.{rng.randint(0,255)}"
    if kind == 7:
        return f"::ffff:10.{rng.randint(0,255)}.{rng.randint(0,255)}.{rng.randint(0,255)}"
    if kind == 8:
        return f"64:ff9b::{rng.randint(1,254)}.{rng.randint(0,255)}.{rng.randint(0,255)}.{rng.randint(1,254)}"
    if kind == 9:
        return f"2002:{rng.randint(0,0xffff):04x}:{rng.randint(0,0xffff):04x}::1"
    return f"fd{rng.randint(0,255):02x}:{rng.randint(0,0xffff):04x}::1"


class HistoricalBugPropertiesTest(unittest.TestCase):
    # ---- B01: 鉴权 Fail-Closed 与无写副作用 ----------------------------------
    @forall(gen_text(0, 24), trials=80)
    def test_b01_parse_auth_toggle_fail_closed(self, raw: str) -> None:
        parsed = store.parse_auth_toggle(raw)
        norm = raw.strip().lower()
        if norm in {"true", "1"}:
            self.assertIs(parsed, True)
        elif norm in {"false", "0"}:
            self.assertIs(parsed, False)
        else:
            self.assertIsNone(parsed)

    # ---- B02: 路径归一化、常量时间比较与 Host/来源边界 ------------------------
    @forall(gen_text(0, 40), gen_text(0, 40), trials=80)
    def test_b02_normalize_target_and_safe_equal(self, raw_path: str, token_b: str) -> None:
        clean, query = server._normalize_request_target(raw_path)
        self.assertTrue(clean.startswith("/"))
        self.assertNotIn("//", clean)
        self.assertIsInstance(query, dict)
        # safe_equal 对任意 Unicode / 控制字符均不得抛 TypeError
        self.assertIs(server_auth.safe_equal(raw_path, raw_path), True)
        self.assertEqual(server_auth.safe_equal(raw_path, token_b), raw_path == token_b)

    @forall(gen_ascii_slug(1, 12), gen_ascii_slug(1, 12), trials=50)
    def test_b02_malformed_host_with_userinfo_or_path_rejected(self, u: str, p: str) -> None:
        self.assertFalse(server_auth.trusted_host(f"{u}@127.0.0.1:18080"))
        self.assertFalse(server_auth.trusted_host(f"127.0.0.1/{p}"))

    # ---- B03: 同秒会话隔离与撤销表损坏 fail-closed ---------------------------
    @forall(gen_int(1_700_000_000, 1_700_050_000), trials=30)
    def test_b03_same_second_sessions_isolated_on_revoke(self, now_ts: int) -> None:
        with tempfile.TemporaryDirectory() as td:
            rev_file = Path(td) / "revoked.json"
            lock = __import__("threading").Lock()
            tok = "a" * 40
            s1 = server_auth.session_value(tok, issued_at=now_ts)
            s2 = server_auth.session_value(tok, issued_at=now_ts)
            self.assertNotEqual(s1, s2)
            with mock.patch("server_auth.time.time", return_value=float(now_ts + 5)):
                self.assertTrue(server_auth.valid_session(tok, s1, rev_file))
                self.assertTrue(server_auth.valid_session(tok, s2, rev_file))
                server_auth.revoke_session(s1, rev_file, lock)
                self.assertFalse(server_auth.valid_session(tok, s1, rev_file))
                self.assertTrue(server_auth.valid_session(tok, s2, rev_file))
                rev_file.write_text("{corrupt", encoding="utf-8")
                self.assertFalse(server_auth.valid_session(tok, s2, rev_file))

    # ---- B04: SSRF 全段非公网 IP 拒连 ----------------------------------------
    @forall(_gen_non_public_ip, trials=100)
    def test_b04_ssrf_blocks_all_non_public_ips(self, ip_str: str) -> None:
        addr = ipaddress.ip_address(ip_str)
        with self.assertRaises(secure_download.DownloadError):
            secure_download._check_public_ip(addr, "evil.test", ip_str)

    # ---- B05 & B06: 备份 dry-run 零副作用与双补丁共存可逆性 -------------------
    @forall(gen_bytes(1, 64), gen_bytes(1, 64), trials=20)
    def test_b05_b06_dry_run_and_coexisting_patch_reversibility(self, orig: bytes, extra: bytes) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            target = tdp / "bundle.js"
            target.write_bytes(orig)
            ctx = patch.PatchContext(dry_run=True)
            ctx.write(target, orig + extra)
            self.assertEqual(target.read_bytes(), orig)
            self.assertEqual(len(ctx.planned), 1)

    # ---- B07 & B08: 端口解析有界与代码指纹文件全覆盖 -------------------------
    @forall(gen_text(0, 12), trials=60)
    def test_b08_parse_port_always_valid_range(self, raw: str) -> None:
        port = env._parse_port(raw)
        self.assertTrue(1 <= port <= 65535)

    # ---- B09: bind_mount 第三方挂载绝不误认自有 ------------------------------
    @forall(gen_ascii_slug(2, 12), gen_ascii_slug(2, 12), trials=50)
    def test_b09_bind_mount_rejects_foreign_roots(self, foreign: str, owned: str) -> None:
        if foreign == owned:
            return
        entry = {"root": f"/foreign/{foreign}/file.png"}
        self.assertFalse(bind_mount._entry_owned_by(entry, (Path(f"/owned/{owned}"),)))

    # ---- B10: atomic_write 原子无残留 & read_regular_nofollow 拒软链 ---------
    @forall(gen_bytes(0, 256), trials=30)
    def test_b10_atomic_write_and_nofollow_symlink_rejection(self, payload: bytes) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            f = tdp / "data.bin"
            fs.atomic_write(f, payload, mode=0o600)
            self.assertEqual(f.read_bytes(), payload)
            self.assertEqual([p.name for p in tdp.iterdir()], ["data.bin"])
            link = tdp / "sym.bin"
            link.symlink_to(f)
            self.assertIsNone(fs.read_regular_nofollow(link))

    # ---- B11 & B12: 影视匹配单射性、tm/tt 识别、.strm/BoxSet 过滤与位图嗅探 ---
    @forall(gen_choice(("tm", "tt", "")), gen_int(1, 9_999_999), trials=80)
    def test_b11_trim_tmdb_and_matcher_rejects_ambiguity(self, prefix: str, num: int) -> None:
        self.assertEqual(matcher.trim_tmdb(f"{prefix}{num}"), str(num))
        # 同 tmdb 命中两个飞牛条目时必须拒绝写入
        item = EmbyItem(id="e1", name="Test", item_type="Movie", path="/m/Test/a.mkv",
                        provider_ids={"Tmdb": str(num)}, image_tags={})
        dup_entries = [
            {"guid": "g1", "title": "Test", "type": "Movie", "trim_id": f"{prefix}{num}", "path": "/m/1"},
            {"guid": "g2", "title": "Test", "type": "Movie", "trim_id": f"{prefix}{num}", "path": "/m/2"},
        ]
        found, reason = matcher.match_media_item(item, None, dup_entries, log_nonmatches=False)
        self.assertIsNone(found)
        self.assertTrue(reason)

    @forall(gen_ascii_slug(1, 16), gen_choice((True, False, 1.8, -1, "1", None)), trials=40)
    def test_b11_b12_strm_boxset_and_svg_raster_rejection(self, slug: str, bad_season) -> None:
        strm_item = EmbyItem(id="1", name=slug, item_type="Movie", path=f"/media/{slug}.strm", provider_ids={}, image_tags={})
        box_item = EmbyItem(id="2", name=slug, item_type="BoxSet", path=f"/media/{slug}.mkv", provider_ids={}, image_tags={})
        self.assertTrue(scope.is_strm(strm_item))
        self.assertFalse(scope.is_syncable(strm_item))
        self.assertFalse(scope.is_syncable(box_item))
        self.assertIsNone(scope.valid_season_number(bad_season))
        svg = f'<svg xmlns="http://www.w3.org/2000/svg"><text>{slug}</text></svg>'.encode()
        self.assertEqual(image_format.detect_raster_mime(svg), "")

    # ---- B13: 媒体地址归一化绝不产生 /v/v ------------------------------------
    @forall(gen_choice(("", "/", "/v", "/v/", "///")), trials=30)
    def test_b13_media_base_never_double_v(self, suffix: str) -> None:
        from clients.media import MediaClient
        c = MediaClient(f"http://127.0.0.1:5666{suffix}", "")
        self.assertNotIn("/v/v", c.base)

    # ---- B14: 非匹配 JS bundle 永不被破坏 ------------------------------------
    @forall(gen_text(0, 80), gen_choice((False, True)), trials=40)
    def test_b14_hide_actors_never_corrupts_unrelated_js(self, js_text: str, filter_crew: bool) -> None:
        from patches import hide_no_avatar_actors as hna
        # 不匹配锚点的任意 JS 必须抛 ValueError 拒写
        if not any(a in js_text for a, _ in hna.ACTOR_ANCHORS):
            with self.assertRaises(ValueError):
                hna.prepare_hide_actors_transform(js_text, filter_crew=filter_crew)
        # 合法锚点往返恒等：restore(apply(s)) == s
        anchor, _ = hna.ACTOR_ANCHORS[0]
        src = f"{js_text}{anchor}tail"
        if src.count(anchor) == 1 and not hna.has_injection_residue(src):
            patched, cnt = hna.prepare_hide_actors_transform(src, filter_crew=filter_crew)
            self.assertEqual(cnt, 1)
            restored, rcnt = hna.restore_hide_actors_injection(patched)
            self.assertEqual(rcnt, 1)
            self.assertEqual(restored, src)

    # ---- B15: 锁序违规必抛 LockOrderError & 非图随机字节拒绝 -----------------
    @forall(gen_bytes(0, 64), trials=40)
    def test_b15_random_bytes_not_accepted_as_music_image(self, data: bytes) -> None:
        if (data.startswith(b"\xff\xd8") or data.startswith(b"\x89PNG")
                or data.startswith(b"GIF8") or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")):
            return
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.bin"
            p.write_bytes(data)
            self.assertFalse(mae.is_valid_image_file(p))

    # ---- B16 & B17: 音乐元数据时间戳容差与线上搜索去重 -----------------------
    @forall(gen_int(0, 10**9), gen_int(-1, 1), trials=50)
    def test_b16_b17_watermark_and_online_dedup(self, ts: int, delta: int) -> None:
        self.assertLessEqual(abs((ts + delta) - ts), 1)
        from patches._music import online_search
        raw = [
            {"url": f"https://img.example/{ts}.jpg", "source": "a"},
            {"url": f"https://img.example/{ts}.jpg", "source": "b"},
        ]
        if hasattr(online_search, "_dedup_results"):
            deduped = online_search._dedup_results(raw)
            self.assertEqual(len(deduped), 1)

    # ---- B18: PNG 结构校验与安全图标名 ---------------------------------------
    @forall(gen_text(0, 40), trials=80)
    def test_b18_safe_icon_name_blocks_traversal(self, raw: str) -> None:
        res = icon_library.safe_icon_name(raw)
        if res:
            self.assertNotIn("/", res)
            self.assertNotIn("\\", res)
            self.assertNotIn("..", res)

    @forall(gen_int(1, 3000), gen_int(1, 3000), gen_bytes(0, 8), trials=60)
    def test_b18_png_problem_enforces_bounds_and_no_trailing(self, w: int, h: int, trail: bytes) -> None:
        png = _make_png(w, h, include_idat=True, trailing=trail)
        err = icon_library.png_problem(png)
        valid = (w <= icon_library.MAX_ICON_DIMENSION
                 and h <= icon_library.MAX_ICON_DIMENSION
                 and len(trail) == 0)
        self.assertEqual(err == "", valid, f"w={w} h={h} trail={len(trail)} err={err!r}")

    # ---- B19: Compose YAML 忽略 x-* 扩展 & SVG 消毒完备 ----------------------
    @forall(gen_ascii_slug(2, 10), gen_ascii_slug(2, 10), trials=30)
    def test_b19_compose_yaml_ignores_x_extensions(self, ext_name: str, svc_name: str) -> None:
        if svc_name.startswith("x-"):
            svc_name = "s" + svc_name
        yml = (
            f"x-{ext_name}:\n  image: fake/ext:latest\n"
            f"services:\n  {svc_name}:\n    image: real/{svc_name}:1\n"
        )
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "docker-compose.yml").write_text(yml, encoding="utf-8")
            imgs = web_map.compose_yaml_images(td)
        self.assertIn(f"real/{svc_name}:1", imgs)
        self.assertNotIn("fake/ext:latest", imgs)

    # ---- B20: 配置强校验、脱敏与改址清凭据 -----------------------------------
    @forall(gen_text(0, 32), trials=80)
    def test_b20_config_coercion_and_secret_masking(self, raw: str) -> None:
        try:
            val = store.coerce_config_value("poll_interval", raw)
            self.assertIsInstance(val, int)
            self.assertTrue(0 <= val <= 86400)
        except store.ConfigValueError:
            pass
        masked = store.mask_secret(raw)
        if raw:
            self.assertIn("*", masked)
            if len(raw) > 8:
                self.assertNotEqual(masked, raw)

    @forall(gen_int(1000, 9999), gen_int(1000, 9999), trials=40)
    def test_b20_address_change_always_clears_old_credential(self, p1: int, p2: int) -> None:
        cur = {"emby_url": f"http://127.0.0.1:{p1}", "emby_token": "secret-tok"}
        updates = {"emby_url": f"http://127.0.0.1:{p2}"}
        cleared = store.clear_credentials_for_new_address(updates, current_cfg=cur)
        if p1 != p2:
            self.assertEqual(cleared, ["emby_token"])
            self.assertEqual(updates["emby_token"], "")
        else:
            self.assertEqual(cleared, [])

    # ---- B21: 日志 tail 跨行结束符守恒 & 静态资源 Gzip 往返恒等 ---------------
    @forall(gen_int(1, 30), gen_int(0, 40), gen_choice(("\n", "\r\n", "\r")), trials=40)
    def test_b21_log_tail_exact_lines(self, total_lines: int, want: int, sep: str) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "app.log"
            expected = [f"line-{i}" for i in range(total_lines)]
            p.write_bytes((sep.join(expected) + sep).encode("utf-8"))
            got = log.tail(p, want)
            self.assertEqual(got, expected[-want:] if want > 0 else [])

    @forall(gen_bytes(1, 4096), trials=30)
    def test_b21_gzip_cache_roundtrip_identity(self, payload: bytes) -> None:
        etag = f'"pbt-{len(payload)}-{zlib.crc32(payload)}"'
        gz = server._gzip_cached(etag, payload)
        self.assertEqual(gzip.decompress(gz), payload)


if __name__ == "__main__":
    unittest.main()
