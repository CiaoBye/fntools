#!/usr/bin/env python3
"""FnTools 可复现性能与代码规模基准套件。

用法：
  python3 fntools/tools/benchmark.py --out baseline.json
  python3 fntools/tools/benchmark.py --compare baseline.json
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
FNTOOLS_ROOT = REPO_ROOT / "fntools"
SERVER_DIR = FNTOOLS_ROOT / "app" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


def _time_op(fn: Callable[[], Any], *, warmup: int = 1, repeats: int = 5, inner: int = 1) -> dict[str, float]:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        for _ in range(inner):
            fn()
        dt = (time.perf_counter() - t0) / inner
        samples.append(dt * 1000.0)  # ms
    return {
        "median_ms": round(statistics.median(samples), 6),
        "min_ms": round(min(samples), 6),
        "max_ms": round(max(samples), 6),
    }


def _make_valid_png(w: int = 64, h: int = 64) -> bytes:
    raw = b"".join(b"\x00" + bytes([i % 256, (i * 3) % 256, 128, 255]) * w for i in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)

    def chunk(ct: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(ct + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + ct + body + struct.pack(">I", crc)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b"")


def _make_32bit_dib(w: int = 256, h: int = 256) -> bytes:
    hdr = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, w * h * 4, 0, 0, 0, 0)
    xor = bytes([10, 20, 30, 255]) * (w * h)
    and_stride = ((w + 31) // 32) * 4
    and_mask = b"\x00" * (and_stride * h)
    return hdr + xor + and_mask


def collect_codebase_metrics() -> dict[str, Any]:
    files = subprocess.check_output(["git", "ls-files"], cwd=REPO_ROOT, text=True).splitlines()
    lines_by_cat: dict[str, int] = collections.Counter()
    files_by_cat: dict[str, int] = collections.Counter()
    bytes_by_cat: dict[str, int] = collections.Counter()
    for rel in files:
        p = REPO_ROOT / rel
        if not p.is_file():
            continue
        data = p.read_bytes()
        if b"\x00" in data[:4096]:
            continue
        nlines = data.count(b"\n")
        parts = rel.split("/")
        if rel.startswith("fntools/app/server/"):
            cat = "server/" + (parts[3] if len(parts) > 4 else "root")
        elif rel.startswith("fntools/app/ui/"):
            cat = "ui"
        elif rel.startswith("fntools/tests/"):
            cat = "tests"
        elif rel.startswith("fntools/cmd/"):
            cat = "cmd"
        elif rel.startswith("fntools/tools/"):
            cat = "tools"
        elif rel.startswith("docs/"):
            cat = "docs"
        elif rel.startswith("scripts/"):
            cat = "scripts"
        else:
            cat = "other"
        lines_by_cat[cat] += nlines
        files_by_cat[cat] += 1
        bytes_by_cat[cat] += len(data)
    prod_cats = [k for k in lines_by_cat if k.startswith("server/") or k in ("ui", "cmd")]
    return {
        "total_lines": sum(lines_by_cat.values()),
        "total_files": sum(files_by_cat.values()),
        "total_bytes": sum(bytes_by_cat.values()),
        "prod_lines": sum(lines_by_cat[k] for k in prod_cats),
        "server_lines": sum(v for k, v in lines_by_cat.items() if k.startswith("server/")),
        "ui_lines": lines_by_cat.get("ui", 0),
        "tests_lines": lines_by_cat.get("tests", 0),
        "by_category": {
            k: {"files": files_by_cat[k], "lines": lines_by_cat[k], "bytes": bytes_by_cat[k]}
            for k in sorted(lines_by_cat)
        },
    }


def run_benchmarks() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fntools-bench-") as td:
        td_path = Path(td)
        os.environ["TRIM_PKGVAR"] = td

        from clients import icon_codec, icon_library
        from clients.emby import EmbyItem
        from core import backup, env, store
        from patches._media_sync import matcher
        import server

        # Prepare icon library
        index_path = SERVER_DIR / "data" / "docker_icons.json"
        lib = icon_library.IconLibrary(td_path / "icon-cache", index_path)
        _ = lib.index()  # prime disk load once

        containers_hints = [
            ["emby", "emby/embyserver:latest"],
            ["jellyfin", "lscr.io/linuxserver/jellyfin:latest"],
            ["qbittorrent", "linuxserver/qbittorrent:latest"],
            ["immich-server", "ghcr.io/immich-app/immich-server:release"],
            ["homeassistant", "ghcr.io/home-assistant/home-assistant:stable"],
            ["portainer-ce", "portainer/portainer-ce:latest"],
            ["nginx-proxy-manager", "jc21/nginx-proxy-manager:latest"],
            ["moviepilot-v2", "jxxghp/moviepilot-v2:latest"],
            ["my-custom-app-xyz", "local/my-custom-app-xyz:dev"],
            ["redis-cache", "redis:7-alpine"],
            ["postgres-db", "postgres:16"],
            ["grafana-mon", "grafana/grafana:latest"],
            ["vaultwarden", "vaultwarden/server:latest"],
            ["alist-web", "xhofe/alist:latest"],
            ["adguardhome", "adguard/adguardhome:latest"],
            ["syncthing", "linuxserver/syncthing:latest"],
            ["aria2-pro", "p3terx/aria2-pro:latest"],
            ["transmission", "linuxserver/transmission:latest"],
            ["navidrome", "deluan/navidrome:latest"],
            ["uptime-kuma", "louislam/uptime-kuma:1"],
        ]

        # Prepare media matching dataset (300 Emby items vs 1000 fnOS entries)
        fn_entries = []
        for i in range(1000):
            fn_entries.append({
                "guid": f"fn-{i:04d}",
                "title": f"Movie Title {i} ({2000 + (i % 25)})",
                "type": "Movie" if i % 3 else "TV",
                "trim_id": f"tm{10000 + i}" if i % 4 else "",
                "imdb_id": f"tt{7000000 + i}" if i % 5 == 0 else "",
                "path": f"/vol1/media/Movies/Movie_Dir_{i}/movie.mkv",
                "ancestor_name": "电影",
            })
        emby_items = []
        for i in range(0, 900, 3):
            pids = {}
            if i % 4:
                pids["Tmdb"] = str(10000 + i)
            elif i % 5 == 0:
                pids["Imdb"] = f"tt{7000000 + i}"
            emby_items.append(EmbyItem(
                id=f"emby-{i:04d}",
                name=f"Movie Title {i}" if i % 2 else f"Movie Title {i} ({2000 + (i % 25)})",
                item_type="Movie" if i % 3 else "Series",
                path=f"/media/Movies/Movie_Dir_{i}/movie.mkv",
                provider_ids=pids,
                image_tags={"Primary": f"tag-{i}"},
            ))

        # Prepare 200 backup records on disk + 80 icon assignments
        env.BACKUP_DIR = td_path / "backups"
        env.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        store.STATE.path = td_path / "state.json"
        store.CONFIG.path = td_path / "config.json"
        store.CONFIG.update({"poll_interval": 60, "require_admin_token": True})

        records_ids = []
        assignments = {}
        for i in range(200):
            bid = f"20261206-120000-docker-icon-manager-{i:06x}"
            rec = backup.BackupRecord(
                backup_id=bid,
                patch_id="docker-icon-manager",
                created_at="2026-12-06 12:00:00",
                reason="assign icon",
                items=[backup.BackupItem(
                    path=f"/usr/trim/var/dockermgr/resources/images/app{i % 80}.png",
                    kind="file",
                    existed=True,
                    sha256=f"{i:064x}",
                    after_sha256=f"{i + 1000:064x}",
                )],
                applied=True,
                phase="committed",
                created_ns=1_700_000_000_000_000_000 + i,
            )
            rec.save()
            records_ids.append(bid)
            if i >= 120:
                assignments[f"app{i % 80}"] = {"backup_id": bid}
        store.set_patch_state("docker-icon-manager", enabled=True, assignments=assignments)
        target_bid = records_ids[150]
        cached_records = backup.list_records()

        dib_256 = _make_32bit_dib(256, 256)
        valid_pngs = [_make_valid_png(64, 64) for _ in range(10)]

        results: dict[str, Any] = {}
        results["icon_search_all"] = _time_op(lambda: lib.search("emby", source="all"), warmup=1, repeats=5)
        results["icon_search_cn"] = _time_op(lambda: lib.search("下载", source="all"), warmup=1, repeats=5)
        results["icon_auto_match_exact"] = _time_op(
            lambda: lib.auto_match(["jellyfin", "linuxserver/jellyfin:latest"], source="selfhst"),
            warmup=1, repeats=5, inner=5,
        )
        results["icon_auto_match_prefix"] = _time_op(
            lambda: lib.auto_match(["qbittorrent-nox", "linuxserver/qbittorrent-nox"], source="dash"),
            warmup=1, repeats=5, inner=5,
        )
        results["icon_auto_match_batch20"] = _time_op(
            lambda: [lib.auto_match(h, source="selfhst") for h in containers_hints],
            warmup=1, repeats=3,
        )
        results["icon_recommend_hd"] = _time_op(
            lambda: lib.recommend(["plex-media-server", "影音"], source="hd", limit=6),
            warmup=1, repeats=5,
        )
        results["media_matcher_300x1000"] = _time_op(
            lambda: matcher.item_target_conflicts(
                emby_items, fn_entries,
                lambda it, cands: matcher.match_media_item(it, None, cands, log_nonmatches=False),
            ),
            warmup=1, repeats=5,
        )
        results["media_match_direct_50x1000"] = _time_op(
            lambda: [matcher.match_media_item(it, None, fn_entries, log_nonmatches=False) for it in emby_items[:50]],
            warmup=1, repeats=3,
        )
        results["backup_find_record_200"] = _time_op(
            lambda: backup.find_record(target_bid),
            warmup=1, repeats=5, inner=3,
        )
        results["backup_scan_records_200"] = _time_op(
            lambda: backup.scan_records(),
            warmup=1, repeats=5,
        )
        results["backup_active_owners_200"] = _time_op(
            lambda: backup.active_backup_owners(cached_records),
            warmup=1, repeats=5,
        )
        results["store_config_get_100"] = _time_op(
            lambda: [store.CONFIG.get("poll_interval") for _ in range(100)],
            warmup=1, repeats=5,
        )
        results["store_patch_state_100"] = _time_op(
            lambda: [store.patch_state("docker-icon-manager") for _ in range(100)],
            warmup=1, repeats=5,
        )
        results["env_code_fingerprint"] = _time_op(
            lambda: env.code_fingerprint(),
            warmup=1, repeats=5,
        )
        results["ico_bmp_to_png_256"] = _time_op(
            lambda: icon_codec._bmp_dib_to_png(dib_256, 256, 256),
            warmup=1, repeats=5,
        )
        results["png_validate_50"] = _time_op(
            lambda: [icon_library.png_problem(valid_pngs[i % 10]) for i in range(50)],
            warmup=1, repeats=5,
        )
        results["server_ui_asset_version_100"] = _time_op(
            lambda: [server._ui_asset_version() for _ in range(100)],
            warmup=1, repeats=5,
        )
        results["server_normalize_target_2000"] = _time_op(
            lambda: [server._normalize_request_target("//api/patches/emby-poster-sync?dry_run=1") for _ in range(2000)],
            warmup=1, repeats=5,
        )
        return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, help="Save JSON snapshot to path")
    ap.add_argument("--compare", type=Path, help="Compare current run against baseline JSON")
    args = ap.parse_args()

    commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, text=True).strip()
    branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO_ROOT, text=True).strip()
    snap = {
        "commit": commit,
        "branch": branch,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "codebase": collect_codebase_metrics(),
        "benchmarks": run_benchmarks(),
    }

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.compare:
        base = json.loads(args.compare.read_text(encoding="utf-8"))
        print(f"=== Codebase Comparison ({base['commit']} -> {commit}) ===")
        for k in ("total_lines", "prod_lines", "server_lines", "ui_lines", "tests_lines"):
            b, c = base["codebase"][k], snap["codebase"][k]
            pct = ((c - b) / b * 100.0) if b else 0.0
            print(f"  {k:14s}: {b:6d} -> {c:6d} ({pct:+.1f}%)")
        print("\n=== Performance Comparison (median ms) ===")
        speedups = []
        for name, cur in snap["benchmarks"].items():
            b = base["benchmarks"].get(name)
            if not b:
                continue
            b_ms, c_ms = b["median_ms"], cur["median_ms"]
            sp = (b_ms / c_ms) if c_ms > 0 else float("inf")
            speedups.append(sp)
            print(f"  {name:30s}: {b_ms:10.4f} ms -> {c_ms:10.4f} ms  ({sp:7.1f}x)")
        if speedups:
            geo = 1.0
            for s in speedups:
                geo *= s
            geo = geo ** (1.0 / len(speedups))
            print(f"\n  Geometric mean speedup: {geo:.2f}x | Max speedup: {max(speedups):.1f}x")
    else:
        print(f"=== FnTools Baseline ({branch} @ {commit}) ===")
        cb = snap["codebase"]
        print(f"Codebase: total={cb['total_lines']}L ({cb['total_files']} files) | "
              f"prod={cb['prod_lines']}L (server={cb['server_lines']}L, ui={cb['ui_lines']}L) | "
              f"tests={cb['tests_lines']}L")
        print("\nBenchmarks (median ms):")
        for name, res in snap["benchmarks"].items():
            print(f"  {name:30s}: {res['median_ms']:10.4f} ms  (min={res['min_ms']:.4f}, max={res['max_ms']:.4f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
