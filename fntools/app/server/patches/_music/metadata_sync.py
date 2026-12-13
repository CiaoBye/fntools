"""飞牛音乐元数据差异扫描、缺少年份扫描与官方接口刷新。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from clients.http_ipv4 import is_loopback_url, open_with_no_redirect
from core import env as _env, store as _store
from patches._music.common import connect_ro, track_sidecar_paths
from patches.music_lyrics_refresh import LocalLyricsStore

MUSIC_API_BASE = "http://127.0.0.1:5666/music/api/v1"
MUSIC_API_TIMEOUT = 20
MUSIC_API_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MUSIC_WEB_HTTP_PORT = _env.MUSIC_WEB_HTTP_PORT
MUSIC_WEB_HTTPS_PORT = _env.MUSIC_WEB_HTTPS_PORT
MUSIC_COVER_PATH = "/music/api/v1/static/cover"
_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?:\d{4})?(?!\d)")
_ALNUM_RE = re.compile(r"[^a-z0-9]")
_SPLIT_RE = re.compile(r"\s*(?:[;；]|/)\s*")


def extract_audio_year(tags: dict[str, str]) -> str:
    norm = {_ALNUM_RE.sub("", str(k).lower()): str(v).strip() for k, v in tags.items()}
    for key in ("year", "releaseyear", "releasedate", "originalyear", "originaldate", "date", "recordingdate", "creationtime"):
        if (m := _YEAR_RE.search(norm.get(key, ""))) and 1000 <= (y := int(m.group(1))) <= 2099:
            return str(y)
    return ""


def read_audio_tags(path: str, *, runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    try:
        before = LocalLyricsStore.file_signature(Path(path))
        out = runner(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
                     capture_output=True, text=True, timeout=20)
        if out.returncode or before != LocalLyricsStore.file_signature(Path(path)):
            return {}
        payload = json.loads(out.stdout or "{}")
        tag_sets = [(payload.get("format") or {}).get("tags") or {}] + [
            s.get("tags") or {} for s in payload.get("streams", []) if s.get("codec_type") == "audio"
        ]
    except Exception:
        return {}
    low: dict[str, str] = {}
    for ts in tag_sets:
        for k, v in ts.items():
            low.setdefault(str(k).lower(), str(v).strip())
    lyric_vals = list(dict.fromkeys(
        str(v).strip() for ts in tag_sets for rk, v in ts.items()
        if str(v).strip() and ((k := str(rk).lower()).startswith("lyrics-") or _ALNUM_RE.sub("", k) in ("lyrics", "unsyncedlyrics", "syncedlyrics"))
    ))
    return {
        "title": low.get("title", ""),
        "artist": low.get("artist") or low.get("album_artist") or low.get("albumartist") or low.get("album artist", ""),
        "album": low.get("album", ""), "genre": low.get("genre", ""), "year": extract_audio_year(low),
        "lyrics": lyric_vals[0] if len(lyric_vals) == 1 else (None if lyric_vals else ""),
        "_lyrics_issue": "内嵌歌词有多份不同内容，无法确定更新来源，已保留原值" if len(lyric_vals) > 1 else "",
        "_audio_signature": before,
    }


def read_audio_year(path: str, *, runner: Callable[..., Any] = subprocess.run) -> str:
    try:
        out = runner(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_entries",
                      "format_tags=year,releaseyear,originalyear,releasedate,originaldate,date,recordingdate,creationtime", path],
                     capture_output=True, text=True, timeout=20)
        return extract_audio_year((json.loads(out.stdout or "{}").get("format") or {}).get("tags") or {})
    except Exception:
        return ""


def year_is_missing(value: Any) -> bool:
    return value is None or str(value).strip() in ("", "0")


def _track_album_name(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("name")
    return value.strip() or None if isinstance(value, str) else None


def split_names(value: str) -> list[str]:
    return [p.strip() for p in _SPLIT_RE.split(value or "") if p.strip()]


def resolve_names(value: str, known_names: Any = None) -> list[str]:
    cleaned = (value or "").strip()
    if not cleaned:
        return []
    if known_names and cleaned.lower() in known_names:
        return [cleaned]
    return split_names(cleaned)


def _norm_name_set(value: Any, known_names: Any = None) -> set[str]:
    if isinstance(value, (list, tuple, set)):
        return {str(x).strip().lower() for x in value if str(x).strip()}
    return {p.lower() for p in resolve_names(str(value or ""), known_names)}


def same_names(db_value: Any, file_value: str, *, known_names: Any = None) -> bool:
    db_set = _norm_name_set(db_value)
    raw_file = (file_value or "").strip()
    if len(db_set) == 1 and raw_file and raw_file.lower() in db_set:
        return True
    return db_set == _norm_name_set(raw_file, known_names)


def local_lyrics_store(db_path: Path) -> LocalLyricsStore | None:
    roots = [Path("/var/apps/trim.music/meta/lyric-sqlite")]
    for parent in db_path.resolve().parents:
        if parent.name == "@appdata":
            roots.append(parent.parent / "@appmeta/trim.music/lyric-sqlite")
            break
    return next((LocalLyricsStore(db_path, r, _env.BACKUP_DIR / "music-lyrics") for r in roots if r.is_dir()), None)


def music_api(path: str, token: str, body: dict | None = None, *,
              api_base: str = MUSIC_API_BASE, timeout: int = MUSIC_API_TIMEOUT) -> tuple[bool, Any]:
    url = f"{api_base}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Cookie", f"music-token={token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with open_with_no_redirect(req, timeout=timeout, loopback_no_proxy=is_loopback_url(url)) as resp:
            raw = resp.read(MUSIC_API_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}"
    if len(raw) > MUSIC_API_MAX_RESPONSE_BYTES:
        return False, "音乐接口响应超过大小限制"
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return False, "响应不是合法 JSON（令牌可能已失效）"
    if not isinstance(payload, dict):
        return False, "音乐接口响应格式异常"
    if payload.get("code") not in (0, None):
        return False, payload.get("msg") or f"code={payload.get('code')}"
    return True, payload.get("data")


def name_guid_map(db_path: Path | None, table: str) -> dict[str, str]:
    if not db_path:
        return {}
    with closing(connect_ro(db_path, timeout=10.0)) as conn:
        rows = conn.execute(f"SELECT name, guid FROM {table}").fetchall()  # noqa: S608
    return {k: g for n, g in rows if (k := (n or "").strip().lower()) and g}


def get_track_ingest_watermark(service: Any) -> dict:
    if not (db_path := service._find_music_db()):
        return {"error": "未找到飞牛音乐数据库"}
    with closing(connect_ro(db_path, timeout=10.0)) as conn:
        row = conn.execute("SELECT COALESCE(MAX(CAST(id AS INTEGER)), 0) FROM track").fetchone()
    return {"max_track_id": int(row[0] or 0)}


def scan_missing_years(service: Any, after_id: int | None = None) -> dict:
    started = time.time()
    if not (db_path := service._find_music_db()):
        return {"error": "未找到飞牛音乐数据库"}
    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        q = ("SELECT t.guid, t.title, t.year, af.path FROM track t JOIN audio_file af ON af.id = t.audio_file_id "
             "WHERE (t.year IS NULL OR t.year = 0 OR trim(CAST(t.year AS TEXT)) = '')")
        params: tuple[Any, ...] = (int(after_id),) if after_id is not None else ()
        if after_id is not None:
            q += " AND CAST(t.id AS INTEGER) > ?"
        rows = conn.execute(q + " ORDER BY t.title", params).fetchall()
    years = list(ThreadPoolExecutor(max_workers=8).map(service._read_audio_year, [r["path"] for r in rows])) if rows else []
    items = [{"guid": r["guid"], "title": r["title"], "year": y} for r, y in zip(rows, years) if y and r["guid"]]
    return {"checked": len(rows), "with_time_year": len(items), "without_time_year": len(rows) - len(items),
            "elapsed_ms": int((time.time() - started) * 1000), "items": items}


def _align_active() -> bool:
    return bool(_store.patch_state("music-artist-align").get("enabled"))


def _album_artist_guids(db_path: Path, track_guids: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    with closing(connect_ro(db_path, timeout=10.0)) as conn:
        for i in range(0, len(track_guids), 400):
            chunk = track_guids[i:i + 400]
            for tg, ag in conn.execute(
                f"SELECT t.guid, ar.guid FROM track t JOIN album_artist aa ON aa.album_id = t.album_id "
                f"JOIN artist ar ON ar.id = aa.artist_id WHERE t.guid IN ({','.join('?' for _ in chunk)}) "
                f"ORDER BY t.id, aa.artist_order, ar.id", chunk,
            ).fetchall():
                if tg and ag and ag not in out.setdefault(str(tg), []):
                    out[str(tg)].append(str(ag))
    return out


def _track_col_set(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(track)").fetchall()}


def active_track_where(tcols: set[str], alias: str = "t") -> str:
    parts = [f"{alias}.is_cue = 0"]
    if "is_audio_file_deleted" in tcols:
        parts.append(f"COALESCE({alias}.is_audio_file_deleted, 0) = 0")
    if "is_admin_deleted" in tcols:
        parts.append(f"COALESCE({alias}.is_admin_deleted, 0) = 0")
    return " AND ".join(parts)


def load_tracks_snapshot(db_path: Path) -> dict[str, Any]:
    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        tcols = _track_col_set(conn)
        year_col = "COALESCE(t.year, '') AS year" if "year" in tcols else "'' AS year"
        upd_col = "strftime('%s', t.updated_at) AS updated_ts" if "updated_at" in tcols else "0 AS updated_ts"
        has_album_tbl = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='album'").fetchone())
        alb_join = "LEFT JOIN album a ON a.id = t.album_id" if has_album_tbl else ""
        alb_col = "COALESCE(a.name, '') AS album_name" if has_album_tbl else "'' AS album_name"
        rows = conn.execute(
            f"SELECT t.id AS track_id, t.guid, t.title, t.album_id, {year_col}, {upd_col}, "
            f"af.path AS path, {alb_col} "
            f"FROM track t JOIN audio_file af ON af.id = t.audio_file_id {alb_join} "
            f"WHERE {active_track_where(tcols, 't')} ORDER BY t.id"
        ).fetchall()
        ta_map: dict[int, list[str]] = {}
        aa_map: dict[int, list[str]] = {}
        tg_map: dict[int, list[str]] = {}
        known_artists: set[str] = set()
        known_genres: set[str] = set()
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if {"artist", "track_artist"}.issubset(tables):
            known_artists = {str(r[0]).strip().lower() for r in conn.execute("SELECT name FROM artist").fetchall() if str(r[0] or "").strip()}
            for tid, name in conn.execute("SELECT ta.track_id, ar.name FROM track_artist ta JOIN artist ar ON ar.id = ta.artist_id ORDER BY ta.track_id, ta.artist_order, ar.id").fetchall():
                if name and name not in ta_map.setdefault(int(tid), []):
                    ta_map[int(tid)].append(str(name))
        if {"artist", "album_artist"}.issubset(tables):
            for aid, name in conn.execute("SELECT aa.album_id, ar.name FROM album_artist aa JOIN artist ar ON ar.id = aa.artist_id ORDER BY aa.album_id, aa.artist_order, ar.id").fetchall():
                if name and name not in aa_map.setdefault(int(aid), []):
                    aa_map[int(aid)].append(str(name))
        if {"genre", "track_genre"}.issubset(tables):
            known_genres = {str(r[0]).strip().lower() for r in conn.execute("SELECT name FROM genre").fetchall() if str(r[0] or "").strip()}
            for tid, name in conn.execute("SELECT tg.track_id, g.name FROM track_genre tg JOIN genre g ON g.id = tg.genre_id ORDER BY tg.track_id, g.id").fetchall():
                if name and name not in tg_map.setdefault(int(tid), []):
                    tg_map[int(tid)].append(str(name))
        sidecar_tracks: dict[int, set[str]] = {}
        if "lyric" in tables:
            lcols = {r[1] for r in conn.execute("PRAGMA table_info(lyric)").fetchall()}
            if "track_id" in lcols and "source" in lcols:
                pexpr = "COALESCE(path, '')" if "path" in lcols else "''"
                for tid, lpath in conn.execute(f"SELECT track_id, {pexpr} FROM lyric WHERE source = 2").fetchall():
                    sidecar_tracks.setdefault(int(tid), set()).add(str(lpath or ""))
    tracks: list[dict[str, Any]] = []
    for r in rows:
        tid = int(r["track_id"])
        aid = r["album_id"]
        artists = ta_map.get(tid, [])
        album_artists = aa_map.get(int(aid), []) if aid is not None else []
        genres = tg_map.get(tid, [])
        tracks.append({
            "track_id": tid, "guid": str(r["guid"] or ""), "path": str(r["path"] or ""),
            "title": str(r["title"] or ""), "album": str(r["album_name"] or ""),
            "year": r["year"], "updated_ts": r["updated_ts"],
            "artists_list": artists, "artists": " / ".join(artists),
            "album_artists_list": album_artists, "album_artists": " / ".join(album_artists),
            "genres_list": genres, "genres": " / ".join(genres),
            "db_sidecar_paths": sidecar_tracks.get(tid, set()),
        })
    return {"tracks": tracks, "known_artists": known_artists, "known_genres": known_genres}


def track_drift_diffs(item: dict[str, Any], tags: dict[str, Any], lyrics_store: LocalLyricsStore | None, *,
                      align_on: bool, known_artists: set[str] | None = None,
                      known_genres: set[str] | None = None,
                      ignore_pinned_artist: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    diffs: list[dict[str, Any]] = []
    lyric_issues: list[dict[str, Any]] = []
    if (ft := tags.get("title", "")) and ft.strip() != (item.get("title") or "").strip():
        diffs.append({"field": "标题", "db": item.get("title") or "", "file": ft})
    artists_list = item.get("artists_list") if "artists_list" in item else item.get("artists", "")
    aa_list = item.get("album_artists_list") if "album_artists_list" in item else item.get("album_artists", "")
    skip_artist = bool(align_on and aa_list and (ignore_pinned_artist or same_names(artists_list, item.get("album_artists", ""), known_names=known_artists)))
    if not skip_artist:
        if not same_names(artists_list, tags.get("artist", ""), known_names=known_artists) and (tags.get("artist") or artists_list):
            diffs.append({"field": "艺术家", "db": item.get("artists", ""), "file": tags.get("artist", "")})
    if (fa := tags.get("album", "")) and fa.strip() != (item.get("album") or "").strip():
        diffs.append({"field": "专辑", "db": item.get("album") or "", "file": fa})
    genres_list = item.get("genres_list") if "genres_list" in item else item.get("genres", "")
    if not same_names(genres_list, tags.get("genre", ""), known_names=known_genres) and (tags.get("genre") or genres_list):
        diffs.append({"field": "风格", "db": item.get("genres", ""), "file": tags.get("genre", "")})
    if (fy := str(tags.get("year", "") or "").strip()) and fy != str(item.get("year") or "").strip():
        diffs.append({"field": "年份", "db": str(item.get("year") or "").strip(), "file": fy})
    if lyrics_store is not None and "lyrics" in tags:
        plan = lyrics_store.inspect(item["guid"], item["path"], tags["lyrics"], audio_signature=tags.get("_audio_signature"))
        if tags.get("_lyrics_issue"):
            plan["issues"].append(tags["_lyrics_issue"])
        lyric_issues.extend({"guid": item["guid"], "title": item.get("title") or "", "error": i} for i in plan["issues"])
        diffs.extend({"field": ch["field"], "db": ch["db"], "file": ch["file"]} for ch in plan["changes"])
    return diffs, lyric_issues


def scan_metadata_drift(service: Any, full: bool = False, limit: int = 0) -> dict:
    if not (db_path := service._find_music_db()):
        return {"error": "未找到飞牛音乐数据库"}
    if not shutil.which("ffprobe"):
        return {"error": "未找到 ffprobe，无法读取音频文件的内嵌标签（飞牛音乐自带的 ffmpeg 目录或系统 PATH 中需有它）"}
    started, lyrics_store, align_on = time.time(), service._local_lyrics_store(db_path), _align_active()
    snap = load_tracks_snapshot(db_path)
    rows = snap["tracks"]

    candidates, skipped = [], 0
    for r in rows:
        path = r["path"]
        try:
            st = os.stat(path)
        except OSError:
            skipped += 1
            continue
        if not full:
            try:
                db_ts = int(r["updated_ts"] or 0)
            except (TypeError, ValueError):
                db_ts = 0
            latest = st.st_mtime
            try:
                for sc in track_sidecar_paths(Path(path)):
                    latest = max(latest, sc.stat().st_mtime)
            except OSError:
                latest = float("inf")
            if db_ts and latest < db_ts - 1:
                skipped += 1
                continue
        candidates.append(r)
    if limit and len(candidates) > limit:
        candidates = candidates[:limit]
    tags_map = {}
    if candidates:
        with ThreadPoolExecutor(max_workers=8) as pool:
            tags_map = {c["path"]: t for c, t in zip(candidates, pool.map(service._read_audio_tags, [c["path"] for c in candidates]))}

    items, unreadable, lyric_issues = [], 0, []
    for c in candidates:
        if not (tags := tags_map.get(c["path"]) or {}):
            unreadable += 1
            continue
        diffs, l_issues = track_drift_diffs(
            c, tags, lyrics_store, align_on=align_on,
            known_artists=snap["known_artists"], known_genres=snap["known_genres"],
        )
        lyric_issues.extend(l_issues)
        if diffs:
            items.append({"track_id": c["track_id"], "guid": c["guid"], "path": c["path"], "title": c["title"], "diffs": diffs})
    return {"full": bool(full), "scanned": len(rows), "checked": len(candidates), "skipped": skipped,
            "unreadable": unreadable, "lyrics_available": lyrics_store is not None, "lyric_issues": lyric_issues,
            "drifted": len(items), "elapsed_ms": int((time.time() - started) * 1000), "items": items}


def refresh_metadata(service: Any, guids: list[str], token: str, *, can_write: Callable[[], bool] | None = None) -> dict:
    if can_write is not None and not can_write():
        return {"error": "自动刷新已取消"}
    if not guids:
        return {"error": "未指定要刷新的曲目"}
    if not token:
        return {"error": "缺少音乐访问令牌，请先在浏览器里登录飞牛音乐后再试"}
    if not (db_path := service._find_music_db()):
        return {"error": "未找到飞牛音乐数据库"}

    unique_guids, rows = list(dict.fromkeys(guids)), []
    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        for i in range(0, len(unique_guids), 500):
            chunk = unique_guids[i:i + 500]
            rows.extend(conn.execute(
                f"SELECT t.guid, t.title, t.cover_guid, t.is_cue, af.path FROM track t JOIN audio_file af ON af.id = t.audio_file_id WHERE t.guid IN ({','.join('?' for _ in chunk)})",  # noqa: S608
                chunk,
            ).fetchall())

    artist_map, genre_map, lyrics_store = service._name_guid_map("artist"), service._name_guid_map("genre"), service._local_lyrics_store(db_path)
    align_guids = _album_artist_guids(db_path, [str(r["guid"]) for r in rows]) if _align_active() and rows else {}
    refreshed, failed, missing_names, lyric_issues, lyric_backups = [], [], set(), [], []
    missing_by_guid: dict[str, list[str]] = {}
    metadata_refreshed = lyrics_updated = 0

    def merge_guids(raw_names: str, guid_map: dict[str, str], cur_items: Any):
        resolved, missing = [], []
        for n in resolve_names(raw_names, guid_map):
            if (hit := guid_map.get(n.lower())):
                if hit not in resolved:
                    resolved.append(hit)
            else:
                missing.append(n)
        if raw_names.strip() and not missing:
            return resolved, missing
        return list(dict.fromkeys([*resolved, *(item.get("guid") for item in (cur_items or []) if isinstance(item, dict) and item.get("guid"))])), missing

    for row in rows:
        guid, path = row["guid"], row["path"]
        if row["is_cue"]:
            failed.append({"guid": guid, "title": row["title"], "error": "CUE 子曲目暂不支持按整文件刷新"})
            continue
        if not (tags := service._read_audio_tags(path)):
            failed.append({"guid": guid, "title": row["title"], "error": "读不出文件标签"})
            continue
        ok, current = service._music_api(f"/track/metadata?guid={urllib.parse.quote(guid)}", token)
        if not ok:
            failed.append({"guid": guid, "title": row["title"], "error": f"读取现状失败：{current}"})
            continue
        cur_track = current.get("track") if isinstance(current, dict) else None
        if not isinstance(cur_track, dict) or cur_track.get("guid") != guid:
            failed.append({"guid": guid, "title": row["title"], "error": "读取曲目现状失败（响应为空），已跳过以免覆盖字段"})
            continue
        if pinned_artists := align_guids.get(guid):
            artist_guids, a_miss = pinned_artists, []
        else:
            artist_guids, a_miss = merge_guids(tags.get("artist", ""), artist_map, cur_track.get("artists"))
        genre_guids, g_miss = merge_guids(tags.get("genre", ""), genre_map, cur_track.get("genres"))
        missing_names.update(a_miss, g_miss)
        if a_miss or g_miss:
            missing_by_guid[guid] = sorted(set(a_miss) | set(g_miss))
        try:
            year = int(tags["year"]) if tags.get("year") else cur_track.get("year")
        except (TypeError, ValueError):
            year = cur_track.get("year")
        latest_cover_guid = cur_track.get("coverGUID") or cur_track.get("coverGuid") or cur_track.get("cover_guid")
        body = {"guid": guid, "title": tags.get("title") or cur_track.get("title") or row["title"], "album": _track_album_name(tags.get("album")) or _track_album_name(cur_track.get("album")),
                "artistGUIDs": artist_guids, "genreGUIDs": genre_guids, "coverGUID": latest_cover_guid if latest_cover_guid is not None else row["cover_guid"],
                "coverId": cur_track.get("coverId") or None, "discNo": cur_track.get("discNo"), "trackNo": cur_track.get("trackNo"), "year": year}
        lyric_plan = None
        if lyrics_store is not None and "lyrics" in tags:
            lyric_plan = lyrics_store.inspect(guid, path, tags["lyrics"], audio_signature=tags.get("_audio_signature"))
            if tags.get("_lyrics_issue"):
                lyric_plan["issues"].append(tags["_lyrics_issue"])
        if can_write is not None and not can_write():
            return {"error": "自动刷新已取消"}
        ok, err = service._music_api("/track/metadata", token, body)
        if ok:
            metadata_refreshed += 1
            issues = []
            if lyric_plan is not None:
                if can_write is not None and not can_write():
                    return {"error": "自动刷新已取消", "metadata_refreshed": metadata_refreshed}
                res = lyrics_store.apply(lyric_plan)
                lyrics_updated += res["updated"]
                issues.extend(res["issues"])
                if res.get("backup"):
                    lyric_backups.append(res["backup"])
            elif "lyrics" in tags:
                issues.append("未找到歌词分片目录，基本标签已刷新，歌词未检查或更新")
            if issues:
                lyric_issues.append({"guid": guid, "title": body["title"], "errors": issues})
            else:
                refreshed.append({"guid": guid, "title": body["title"]})
        else:
            failed.append({"guid": guid, "title": row["title"], "error": str(err)})
    return {"requested": len(guids), "found": len(rows), "refreshed": len(refreshed), "metadata_refreshed": metadata_refreshed,
            "lyrics_updated": lyrics_updated, "lyric_issues": lyric_issues, "lyric_backups": lyric_backups,
            "failed": failed, "missing_names": sorted(missing_names), "missing_by_guid": missing_by_guid, "items": refreshed}


def refresh_missing_years(service: Any, guids: list[str], token: str) -> dict:
    guids = list(dict.fromkeys(str(g).strip() for g in guids if str(g).strip()))
    if not guids:
        return {"error": "未指定要补全年份的曲目"}
    if not token:
        return {"error": "缺少音乐访问令牌，请先在浏览器里登录飞牛音乐后再试"}
    if not (db_path := service._find_music_db()):
        return {"error": "未找到飞牛音乐数据库"}

    rows = []
    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        for i in range(0, len(guids), 500):
            chunk = guids[i:i + 500]
            rows.extend(conn.execute(
                f"SELECT t.guid, t.title, af.path FROM track t JOIN audio_file af ON af.id = t.audio_file_id WHERE t.guid IN ({','.join('?' for _ in chunk)}) AND (t.year IS NULL OR t.year = 0 OR trim(CAST(t.year AS TEXT)) = '')",  # noqa: S608
                chunk,
            ).fetchall())

    with_time, without_time = [], 0
    if rows:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for row, y in zip(rows, pool.map(service._read_audio_year, [r["path"] for r in rows])):
                if y:
                    with_time.append((row, int(y)))
                else:
                    without_time += 1

    def write_year(item: tuple[sqlite3.Row, int]) -> tuple[str, dict | None]:
        row, year = item
        guid = row["guid"]
        ok, current = service._music_api(f"/track/metadata?guid={urllib.parse.quote(guid)}", token)
        if not ok:
            return "failed", {"guid": guid, "title": row["title"], "error": f"读取现状失败：{current}"}
        cur_track = current.get("track") if isinstance(current, dict) else None
        if not isinstance(cur_track, dict) or cur_track.get("guid") != guid:
            return "failed", {"guid": guid, "title": row["title"], "error": "读取曲目现状失败，已跳过以免覆盖字段"}
        if not year_is_missing(cur_track.get("year")):
            return "already_set", None
        try:
            with closing(connect_ro(db_path)) as conn:
                cur_row = conn.execute("SELECT cover_guid FROM track WHERE guid = ?", (guid,)).fetchone()
        except sqlite3.Error as exc:
            return "failed", {"guid": guid, "title": row["title"], "error": f"读取最新封面失败：{exc}"}
        if cur_row is None:
            return "failed", {"guid": guid, "title": row["title"], "error": "曲目已从数据库移除"}
        glist = lambda k: [str(v["guid"]) for v in (cur_track.get(k) or []) if isinstance(v, dict) and v.get("guid")]
        body = {"guid": guid, "title": cur_track.get("title") or row["title"], "album": _track_album_name(cur_track.get("album")),
                "artistGUIDs": glist("artists"), "genreGUIDs": glist("genres"), "coverGUID": cur_row[0],
                "coverId": cur_track.get("coverId") or None, "discNo": cur_track.get("discNo"), "trackNo": cur_track.get("trackNo"), "year": year}
        ok, err = service._music_api("/track/metadata", token, body)
        return ("refreshed", {"guid": guid, "year": year}) if ok else ("failed", {"guid": guid, "title": row["title"], "error": str(err)})

    refreshed, already_set, failed = [], 0, []
    if with_time:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for status, detail in pool.map(write_year, with_time):
                if status == "refreshed":
                    refreshed.append(detail)
                elif status == "already_set":
                    already_set += 1
                elif detail:
                    failed.append(detail)
    return {"requested": len(guids), "found": len(rows), "with_time_year": len(with_time), "without_time_year": without_time,
            "already_set": already_set, "refreshed": len(refreshed), "failed_count": len(failed), "failed": failed[:50], "items": refreshed[:50]}
