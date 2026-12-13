"""飞牛音乐专辑无分裂收口：历史发行日期回填、同名分裂专辑合并与空专辑清理。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from core import backup as _backup, log as _log
from patches._music.common import connect_ro, connect_rw

_YEAR_4_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_FULL_DATE_RE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}$")
_YEAR_MONTH_RE = re.compile(r"^\d{4}[-/.]\d{1,2}$")
_ONLY_YEAR_RE = re.compile(r"^\d{4}$")


def extract_release_date(tags: dict[str, Any]) -> str:
    """按飞牛原生 AlbumReleaseDateFromTags 优先级（RELEASETIME -> DATE -> YEAR）提取日期原字符串。"""
    low = {str(k).strip().lower(): str(v).strip() for k, v in (tags or {}).items() if v is not None and str(v).strip()}
    for key in ("releasetime", "date", "year", "releasedate", "originaldate", "originalyear"):
        val = low.get(key, "")
        if not val or val in {"0", "0000"}:
            continue
        if (m := _YEAR_4_RE.search(val)) and 1000 <= int(m.group(1)) <= 2099:
            return val
    return ""


def read_audio_release_date(path: str, *, runner: Callable[..., Any] = subprocess.run) -> str:
    try:
        entries = "format_tags=releasetime,date,year,releasedate,originaldate,originalyear:stream_tags=releasetime,date,year,releasedate,originaldate,originalyear"
        out = runner(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_entries", entries, path],
            capture_output=True, text=True, timeout=20,
        )
        if out.returncode:
            return ""
        payload = json.loads(out.stdout or "{}")
        merged: dict[str, str] = {}
        for ts in [(payload.get("format") or {}).get("tags") or {}] + [
            s.get("tags") or {} for s in payload.get("streams", []) if isinstance(s, dict) and s.get("tags")
        ]:
            for k, v in ts.items():
                if v is not None and str(v).strip():
                    merged.setdefault(str(k).lower(), str(v).strip())
        return extract_release_date(merged)
    except Exception:
        return ""


def _date_rank(value: str | None) -> tuple[int, int]:
    s = (value or "").strip()
    if not s:
        return (0, 0)
    if _FULL_DATE_RE.match(s):
        return (4, len(s))
    if _YEAR_MONTH_RE.match(s):
        return (3, len(s))
    if _ONLY_YEAR_RE.match(s):
        return (2, len(s))
    return (1, len(s))


def _cols(cur: sqlite3.Cursor, table: str) -> set[str]:
    return {r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()}


def _active_track_sql(tcols: set[str], alias: str = "t") -> str:
    parts = []
    if "is_audio_file_deleted" in tcols:
        parts.append(f"{alias}.is_audio_file_deleted = 0")
    if "is_admin_deleted" in tcols:
        parts.append(f"{alias}.is_admin_deleted = 0")
    return " AND ".join(parts) if parts else "1 = 1"


@contextmanager
def _write_transaction(db_path: Path):
    with closing(connect_rw(db_path, row_factory=sqlite3.Row)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn.cursor()
            conn.execute("COMMIT")
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")


def _load_album_snapshot(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    cur = conn.cursor()
    acols, tcols = _cols(cur, "album"), _cols(cur, "track")
    active_sql = _active_track_sql(tcols, "t")
    rel_expr = "a.release_date" if "release_date" in acols else "NULL"
    mode_expr = "a.metadata_mode" if "metadata_mode" in acols else "1"
    cov_expr = "a.cover_guid" if "cover_guid" in acols else "NULL"
    lib_expr = "COALESCE((SELECT group_concat(DISTINCT t.shared_library_id) FROM track t WHERE t.album_id = a.id), '')" if "shared_library_id" in tcols else "''"

    rows = cur.execute(f"""
        SELECT a.id, COALESCE(a.name, '') AS name, {mode_expr} AS metadata_mode,
               {rel_expr} AS release_date, {cov_expr} AS cover_guid,
               (SELECT COUNT(*) FROM track t WHERE t.album_id = a.id AND {active_sql}) AS active_tracks,
               (SELECT COUNT(*) FROM track t WHERE t.album_id = a.id) AS total_tracks,
               {lib_expr} AS lib_ids
        FROM album a ORDER BY a.id
    """).fetchall()

    aa_map: dict[int, list[int]] = {}
    aa_names: dict[int, list[str]] = {}
    for aid, arid, arname in cur.execute("""
        SELECT aa.album_id, aa.artist_id, COALESCE(ar.name, '')
        FROM album_artist aa LEFT JOIN artist ar ON ar.id = aa.artist_id
        ORDER BY aa.album_id, aa.artist_id
    """).fetchall():
        aa_map.setdefault(int(aid), []).append(int(arid))
        if arname:
            aa_names.setdefault(int(aid), []).append(str(arname))

    ta_fallback: dict[int, list[int]] = {}
    ta_names: dict[int, list[str]] = {}
    for aid, arid, arname in cur.execute(f"""
        SELECT DISTINCT t.album_id, ta.artist_id, COALESCE(ar.name, '')
        FROM track t JOIN track_artist ta ON ta.track_id = t.id
        LEFT JOIN artist ar ON ar.id = ta.artist_id
        WHERE t.album_id IS NOT NULL AND {active_sql}
        ORDER BY t.album_id, ta.artist_id
    """).fetchall():
        ta_fallback.setdefault(int(aid), []).append(int(arid))
        if arname and arname not in ta_names.setdefault(int(aid), []):
            ta_names[int(aid)].append(str(arname))

    albums: list[dict[str, Any]] = []
    for r in rows:
        aid = int(r["id"])
        aa_ids = tuple(sorted(set(aa_map.get(aid, ()))))
        ta_ids = tuple(sorted(set(ta_fallback.get(aid, ()))))
        libs = tuple(sorted(x for x in str(r["lib_ids"] or "").split(",") if x))
        albums.append({
            "id": aid, "name": str(r["name"] or ""), "metadata_mode": int(r["metadata_mode"]) if r["metadata_mode"] is not None else 1,
            "release_date": (str(r["release_date"]).strip() if r["release_date"] is not None else ""),
            "cover_guid": str(r["cover_guid"] or "").strip(),
            "active_tracks": int(r["active_tracks"] or 0), "total_tracks": int(r["total_tracks"] or 0),
            "aa_ids": aa_ids, "ta_ids": ta_ids, "libs": libs,
            "artist_names": aa_names.get(aid) or ta_names.get(aid) or [],
        })
    return albums, acols, tcols


def _find_duplicate_groups_and_zombies(albums: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    groups: dict[tuple, list[dict[str, Any]]] = {}
    zombies: list[dict[str, Any]] = []
    for alb in albums:
        if alb["total_tracks"] == 0:
            zombies.append({"id": alb["id"], "name": alb["name"], "release_date": alb["release_date"]})
            continue
        norm_name = alb["name"].strip().lower()
        if not norm_name:
            continue
        if alb["aa_ids"]:
            artist_key: tuple = ("aa", alb["aa_ids"])
        elif alb["ta_ids"]:
            artist_key = ("ta", alb["ta_ids"])
        else:
            continue
        key = (norm_name, alb["metadata_mode"], artist_key, alb["libs"])
        groups.setdefault(key, []).append(alb)

    dup_groups: list[dict[str, Any]] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda m: (1 if m["cover_guid"] else 0, m["active_tracks"], m["total_tracks"], -m["id"]), reverse=True)
        keep, drops = ordered[0], ordered[1:]
        best_date = keep["release_date"]
        best_rank = (_date_rank(best_date), 1 if best_date else 0, keep["active_tracks"])
        for m in drops:
            cand = m["release_date"]
            if not cand:
                continue
            cand_rank = (_date_rank(cand), 0, m["active_tracks"])
            if cand_rank > best_rank:
                best_date, best_rank = cand, cand_rank
        target_cover = keep["cover_guid"] or next((m["cover_guid"] for m in drops if m["cover_guid"]), "")
        dup_groups.append({
            "name": keep["name"], "metadata_mode": keep["metadata_mode"], "artist_names": keep["artist_names"],
            "keep": {"id": keep["id"], "name": keep["name"], "release_date": keep["release_date"],
                     "active_tracks": keep["active_tracks"], "total_tracks": keep["total_tracks"], "has_cover": bool(keep["cover_guid"])},
            "drops": [{"id": m["id"], "name": m["name"], "release_date": m["release_date"],
                       "active_tracks": m["active_tracks"], "total_tracks": m["total_tracks"], "has_cover": bool(m["cover_guid"])} for m in drops],
            "target_release_date": best_date, "target_cover_guid": target_cover,
            "moved_tracks": sum(m["total_tracks"] for m in drops),
        })
    dup_groups.sort(key=lambda g: (g["name"].lower(), g["keep"]["id"]))
    return dup_groups, zombies


def has_album_dedup_work(db_path: Path | None) -> bool:
    if not db_path or not db_path.is_file():
        return False
    try:
        with closing(connect_ro(db_path, timeout=5.0, row_factory=sqlite3.Row)) as conn:
            albums, _, _ = _load_album_snapshot(conn)
        dups, zombies = _find_duplicate_groups_and_zombies(albums)
        return bool(dups or zombies)
    except sqlite3.Error:
        return False


def plan_album_maintenance(db_path: Path | None, *, include_backfill: bool = True,
                           runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    started = time.time()
    if not db_path or not db_path.is_file():
        return {"error": "未找到飞牛音乐数据库"}
    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        albums, acols, tcols = _load_album_snapshot(conn)
        dups, zombies = _find_duplicate_groups_and_zombies(albums)
        drop_ids = {d["id"] for g in dups for d in g["drops"]}
        keep_will_have_date = {g["keep"]["id"] for g in dups if g["target_release_date"]}
        has_release_date = "release_date" in acols
        active_sql = _active_track_sql(tcols, "t")
        cand_albums = [
            a for a in albums
            if not a["release_date"] and a["active_tracks"] > 0
            and a["id"] not in drop_ids and a["id"] not in keep_will_have_date
        ] if has_release_date else []
        null_date_albums = len(cand_albums)
        backfill_candidates: list[dict[str, Any]] = []
        album_tracks: dict[int, list[str]] = {}
        if include_backfill and cand_albums:
            cand_ids = [a["id"] for a in cand_albums]
            for i in range(0, len(cand_ids), 400):
                chunk = cand_ids[i:i + 400]
                for aid, path in conn.execute(
                    f"SELECT t.album_id, af.path FROM track t JOIN audio_file af ON af.id = t.audio_file_id "
                    f"WHERE t.album_id IN ({','.join('?' for _ in chunk)}) AND {active_sql} AND af.path IS NOT NULL",
                    chunk,
                ).fetchall():
                    album_tracks.setdefault(int(aid), []).append(str(path))
            backfill_candidates = cand_albums

    backfill_items: list[dict[str, Any]] = []
    backfill_conflicts: list[dict[str, Any]] = []
    warnings: list[str] = []
    if not has_release_date:
        warnings.append("当前飞牛音乐数据库不含 album.release_date 列，已跳过发行日期回填")
    elif include_backfill and backfill_candidates:
        if runner is subprocess.run and not shutil.which("ffprobe"):
            warnings.append("未找到 ffprobe，跳过历史专辑发行日期扫描（合并同名专辑与清理空专辑仍可用）")
        else:
            unique_paths = list(dict.fromkeys(p for ps in album_tracks.values() for p in ps))
            with ThreadPoolExecutor(max_workers=8) as pool:
                path_dates = dict(zip(unique_paths, pool.map(lambda p: read_audio_release_date(p, runner=runner), unique_paths)))
            for alb in backfill_candidates:
                paths = album_tracks.get(alb["id"]) or []
                found_dates = sorted({d for p in paths if (d := path_dates.get(p, ""))})
                if len(found_dates) == 1:
                    backfill_items.append({
                        "id": alb["id"], "name": alb["name"], "artist_names": alb["artist_names"],
                        "release_date": found_dates[0], "track_count": len(paths),
                    })
                elif len(found_dates) > 1:
                    backfill_conflicts.append({
                        "id": alb["id"], "name": alb["name"], "dates": found_dates[:5],
                        "reason": f"同专辑曲目存在多个不同日期（{', '.join(found_dates[:4])}）",
                    })

    summary = {
        "total_albums": len(albums),
        "duplicate_groups": len(dups),
        "drop_albums": sum(len(g["drops"]) for g in dups),
        "moved_tracks": sum(g["moved_tracks"] for g in dups),
        "zombies": len(zombies),
        "null_date_albums": null_date_albums,
        "backfill_scanned": bool(include_backfill),
        "backfill_albums": len(backfill_items),
        "backfill_conflicts": len(backfill_conflicts),
        "elapsed_ms": int((time.time() - started) * 1000),
    }
    return {
        "has_release_date": has_release_date,
        "summary": summary,
        "warnings": warnings,
        "duplicate_groups": dups,
        "zombies": zombies,
        "backfill_items": backfill_items,
        "backfill_conflicts": backfill_conflicts,
    }


def rebuild_search_index(service: Any, token: str) -> tuple[bool, str]:
    if not service or not token:
        return False, "缺少飞牛音乐登录令牌，未自动重建搜索索引"
    ok, err = service._music_api("/search/index/rebuild", token, {})
    return (True, "") if ok else (False, str(err or "搜索索引重建失败"))


def apply_album_maintenance(db_path: Path | None, write_lock: Any, *, service: Any = None, token: str = "",
                            merge_duplicates: bool = True, clean_zombies: bool = True, backfill_dates: bool = False,
                            runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    plan = plan_album_maintenance(db_path, include_backfill=backfill_dates, runner=runner)
    if "error" in plan:
        return {"ok": False, "error": plan["error"]}
    dups = plan["duplicate_groups"] if merge_duplicates else []
    zombies = plan["zombies"] if clean_zombies else []
    backfills = plan["backfill_items"] if backfill_dates else []
    if not dups and not zombies and not backfills:
        return {"ok": True, "merged_groups": 0, "dropped_albums": 0, "moved_tracks": 0,
                "cleaned_zombies": 0, "backfilled_albums": 0, "index_rebuilt": False,
                "warnings": plan.get("warnings") or [], "message": "没有需要整理的重复专辑、空专辑或待回填日期"}

    merged_groups = dropped_albums = moved_tracks = cleaned_zombies = backfilled_albums = 0
    merge_log: list[dict[str, Any]] = []
    assert db_path is not None
    with _backup.OPERATIONS, write_lock, _write_transaction(db_path) as cur:
        acols, tcols = _cols(cur, "album"), _cols(cur, "track")
        has_rel, has_cov = "release_date" in acols, "cover_guid" in acols
        has_updated, has_total = "updated_at" in acols, "total_track" in acols
        t_has_updated = "updated_at" in tcols
        active_sql = _active_track_sql(tcols, "track")

        for g in dups:
            keep_id = int(g["keep"]["id"])
            keep_cols = f"{'release_date' if has_rel else 'NULL'} AS rd, {'cover_guid' if has_cov else 'NULL'} AS cg"
            keep_row = cur.execute(f"SELECT {keep_cols} FROM album WHERE id = ?", (keep_id,)).fetchone()
            if keep_row is None:
                continue
            live_drops = [int(d["id"]) for d in g["drops"] if cur.execute("SELECT 1 FROM album WHERE id = ?", (int(d["id"]),)).fetchone()]
            if not live_drops:
                continue
            ph = ",".join("?" for _ in live_drops)
            t_upd = ", updated_at = CURRENT_TIMESTAMP" if t_has_updated else ""
            rc = cur.execute(f"UPDATE track SET album_id = ?{t_upd} WHERE album_id IN ({ph})", (keep_id, *live_drops)).rowcount
            moved_tracks += max(0, int(rc or 0))
            sets, args = [], []
            live_rd = str(keep_row["rd"] or "").strip()
            live_cg = str(keep_row["cg"] or "").strip()
            if has_rel and g["target_release_date"] and _date_rank(g["target_release_date"]) > _date_rank(live_rd):
                sets.append("release_date = ?"); args.append(g["target_release_date"])
            if has_cov and g["target_cover_guid"] and not live_cg:
                sets.append("cover_guid = ?"); args.append(g["target_cover_guid"])
            if has_total:
                cnt = int(cur.execute(f"SELECT COUNT(*) FROM track WHERE album_id = ? AND {active_sql}", (keep_id,)).fetchone()[0])
                sets.append("total_track = ?"); args.append(cnt)
            if sets:
                if has_updated:
                    sets.append("updated_at = CURRENT_TIMESTAMP")
                cur.execute(f"UPDATE album SET {', '.join(sets)} WHERE id = ?", (*args, keep_id))
            cur.execute(f"DELETE FROM album_artist WHERE album_id IN ({ph})", live_drops)
            drc = cur.execute(f"DELETE FROM album WHERE id IN ({ph}) AND NOT EXISTS (SELECT 1 FROM track WHERE album_id = album.id)", live_drops).rowcount
            dropped_albums += max(0, int(drc or 0))
            merged_groups += 1
            merge_log.append({"keep_id": keep_id, "drop_ids": live_drops, "name": g["name"], "release_date": g["target_release_date"]})

        if zombies:
            zids = [int(z["id"]) for z in zombies]
            for i in range(0, len(zids), 400):
                chunk = zids[i:i + 400]
                ph = ",".join("?" for _ in chunk)
                cur.execute(f"DELETE FROM album_artist WHERE album_id IN ({ph}) AND NOT EXISTS (SELECT 1 FROM track WHERE album_id = album_artist.album_id)", chunk)
                zrc = cur.execute(f"DELETE FROM album WHERE id IN ({ph}) AND NOT EXISTS (SELECT 1 FROM track WHERE album_id = album.id)", chunk).rowcount
                cleaned_zombies += max(0, int(zrc or 0))

        if backfills and has_rel:
            upd_tail = ", updated_at = CURRENT_TIMESTAMP" if has_updated else ""
            for item in backfills:
                brc = cur.execute(
                    f"UPDATE album SET release_date = ?{upd_tail} WHERE id = ? AND (release_date IS NULL OR trim(release_date) = '')",
                    (item["release_date"], int(item["id"])),
                ).rowcount
                backfilled_albums += max(0, int(brc or 0))

    changed = bool(merged_groups or cleaned_zombies or backfilled_albums)
    warnings = list(plan.get("warnings") or [])
    index_rebuilt = False
    if changed and service is not None:
        index_rebuilt, idx_err = rebuild_search_index(service, token)
        if not index_rebuilt and idx_err:
            warnings.append(idx_err)

    if changed:
        _log.audit("music.album_maintenance", patch="music-metadata-sync",
                   detail=json.dumps({"merged_groups": merged_groups, "dropped_albums": dropped_albums, "moved_tracks": moved_tracks,
                                      "cleaned_zombies": cleaned_zombies, "backfilled_albums": backfilled_albums,
                                      "index_rebuilt": index_rebuilt, "merges": merge_log[:20]}, ensure_ascii=False))
        _log.info(f"专辑整理完成：合并 {merged_groups} 组重复专辑（移除 {dropped_albums} 张，迁移 {moved_tracks} 首曲目）、清理 {cleaned_zombies} 张空专辑、回填 {backfilled_albums} 张发行日期", tag="music")

    parts = []
    if merged_groups:
        parts.append(f"合并 {merged_groups} 组重复专辑（移除 {dropped_albums} 张）")
    if cleaned_zombies:
        parts.append(f"清理 {cleaned_zombies} 张空专辑")
    if backfilled_albums:
        parts.append(f"回填 {backfilled_albums} 张专辑日期")
    return {
        "ok": True, "merged_groups": merged_groups, "dropped_albums": dropped_albums, "moved_tracks": moved_tracks,
        "cleaned_zombies": cleaned_zombies, "backfilled_albums": backfilled_albums, "index_rebuilt": index_rebuilt,
        "warnings": warnings, "message": "，".join(parts) if parts else "无需改动",
    }
