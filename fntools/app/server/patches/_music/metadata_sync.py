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
from core import env as _env
from patches._music.common import connect_ro, track_sidecar_paths
from patches.music_lyrics_refresh import LocalLyricsStore

MUSIC_API_BASE = "http://127.0.0.1:5666/music/api/v1"
MUSIC_API_TIMEOUT = 20
MUSIC_API_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MUSIC_WEB_HTTP_PORT = _env.MUSIC_WEB_HTTP_PORT
MUSIC_WEB_HTTPS_PORT = _env.MUSIC_WEB_HTTPS_PORT
MUSIC_COVER_PATH = "/music/api/v1/static/cover"


def extract_audio_year(tags: dict[str, str]) -> str:
    """只从歌曲自身的年份/日期标签提取年份，不用评论、版权或路径推断。"""
    def find_year(value: str) -> str:
        match = re.search(r"(?<!\d)(\d{4})(?:\d{4})?(?!\d)", str(value or ""))
        if not match:
            return ""
        year = int(match.group(1))
        return str(year) if 1000 <= year <= 2099 else ""

    normalized = {
        re.sub(r"[^a-z0-9]", "", str(key).lower()): str(value).strip()
        for key, value in tags.items()
    }
    for key in ("year", "releaseyear", "releasedate",
                "originalyear", "originaldate", "date",
                "recordingdate", "creationtime"):
        year = find_year(normalized.get(key, ""))
        if year:
            return year
    return ""


def read_audio_tags(path: str, *, runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    """用 ffprobe 读取音频文件的常用标签；读不到时返回空字典（不抛异常）。"""
    try:
        before = LocalLyricsStore.file_signature(Path(path))
        out = runner(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=20,
        )
        if out.returncode or before != LocalLyricsStore.file_signature(Path(path)):
            return {}
        payload = json.loads(out.stdout or "{}")
        tag_sets = [(payload.get("format") or {}).get("tags") or {}]
        tag_sets.extend(s.get("tags") or {} for s in payload.get("streams", [])
                        if s.get("codec_type") == "audio")
    except Exception:
        return {}
    low: dict[str, str] = {}
    for tag_set in tag_sets:
        for key, value in tag_set.items():
            low.setdefault(str(key).lower(), str(value).strip())

    def pick(*names: str) -> str:
        for n in names:
            if low.get(n):
                return low[n]
        return ""

    lyric_values = list(dict.fromkeys(
        str(value).strip() for tag_set in tag_sets for raw_key, value in tag_set.items()
        if str(value).strip() and (
            (key := str(raw_key).lower()).startswith("lyrics-") or
            re.sub(r"[^a-z0-9]", "", key) in
            ("lyrics", "unsyncedlyrics", "syncedlyrics")
        )
    ))
    return {
        "title": pick("title"),
        "artist": pick("artist", "album_artist"),
        "album": pick("album"),
        "genre": pick("genre"),
        "year": extract_audio_year(low),
        "lyrics": lyric_values[0] if len(lyric_values) == 1 else (None if lyric_values else ""),
        "_lyrics_issue": "内嵌歌词有多份不同内容，无法确定更新来源，已保留原值" if len(lyric_values) > 1 else "",
        "_audio_signature": before,
    }


def read_audio_year(path: str, *, runner: Callable[..., Any] = subprocess.run) -> str:
    """只读取音频文件的时间字段，避免年份修复依赖其他标签。"""
    time_fields = (
        "year,releaseyear,originalyear,releasedate,originaldate,"
        "date,recordingdate,creationtime"
    )
    try:
        out = runner(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_entries", f"format_tags={time_fields}", path],
            capture_output=True, text=True, timeout=20,
        )
        tags = (json.loads(out.stdout or "{}").get("format") or {}).get("tags") or {}
        return extract_audio_year(tags)
    except Exception:
        return ""


def year_is_missing(value: Any) -> bool:
    return value is None or str(value).strip() in ("", "0")


def same_names(db_value: str, file_value: str) -> bool:
    def norm(text: str) -> list[str]:
        parts = re.split(r"\s*/\s*", (text or "").strip())
        return sorted(p.strip().lower() for p in parts if p.strip())
    return norm(db_value) == norm(file_value)


def split_names(value: str) -> list[str]:
    return [p.strip() for p in re.split(r"\s*/\s*", value or "") if p.strip()]


def local_lyrics_store(db_path: Path) -> LocalLyricsStore | None:
    roots = [Path("/var/apps/trim.music/meta/lyric-sqlite")]
    for parent in db_path.resolve().parents:
        if parent.name == "@appdata":
            roots.append(parent.parent / "@appmeta/trim.music/lyric-sqlite")
            break
    for root in roots:
        if root.is_dir():
            return LocalLyricsStore(db_path, root, _env.BACKUP_DIR / "music-lyrics")
    return None


def music_api(path: str, token: str, body: dict | None = None, *,
              api_base: str = MUSIC_API_BASE,
              timeout: int = MUSIC_API_TIMEOUT) -> tuple[bool, Any]:
    """带用户令牌调用飞牛音乐自己的 API。返回 (是否成功, 数据或错误说明)。"""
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
    out: dict[str, str] = {}
    for name, guid in rows:
        key = (name or "").strip().lower()
        if key and guid:
            out[key] = guid
    return out


def get_track_ingest_watermark(service: Any) -> dict:
    db_path = service._find_music_db()
    if not db_path:
        return {"error": "未找到飞牛音乐数据库"}
    with closing(connect_ro(db_path, timeout=10.0)) as conn:
        row = conn.execute("SELECT COALESCE(MAX(CAST(id AS INTEGER)), 0) FROM track").fetchone()
    return {"max_track_id": int(row[0] or 0)}


def scan_missing_years(service: Any, after_id: int | None = None) -> dict:
    started = time.time()
    db_path = service._find_music_db()
    if not db_path:
        return {"error": "未找到飞牛音乐数据库"}

    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        query = """
            SELECT t.guid, t.title, t.year, af.path
            FROM track t JOIN audio_file af ON af.id = t.audio_file_id
            WHERE (t.year IS NULL OR t.year = 0 OR trim(CAST(t.year AS TEXT)) = '')
        """
        params: tuple[Any, ...] = ()
        if after_id is not None:
            query += " AND CAST(t.id AS INTEGER) > ?"
            params = (int(after_id),)
        query += " ORDER BY t.title"
        rows = conn.execute(query, params).fetchall()

    years: list[str] = [""] * len(rows)
    if rows:
        with ThreadPoolExecutor(max_workers=8) as pool:
            years = list(pool.map(service._read_audio_year, [r["path"] for r in rows]))

    items = []
    for row, year in zip(rows, years):
        if year and row["guid"]:
            items.append({"guid": row["guid"], "title": row["title"], "year": year})
    return {
        "checked": len(rows),
        "with_time_year": len(items),
        "without_time_year": len(rows) - len(items),
        "elapsed_ms": int((time.time() - started) * 1000),
        "items": items,
    }


def scan_metadata_drift(service: Any, full: bool = False, limit: int = 0) -> dict:
    db_path = service._find_music_db()
    if not db_path:
        return {"error": "未找到飞牛音乐数据库"}
    if not shutil.which("ffprobe"):
        return {"error": "未找到 ffprobe，无法读取音频文件的内嵌标签（飞牛音乐自带的 ffmpeg 目录或系统 PATH 中需有它）"}

    started = time.time()
    lyrics_store = service._local_lyrics_store(db_path)
    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        rows = conn.execute(
            """
            SELECT t.id AS track_id, t.guid, t.title, COALESCE(t.year, '') AS year,
                   strftime('%s', t.updated_at) AS updated_ts,
                   af.path AS path, af.size AS size,
                   COALESCE(a.name, '') AS album_name,
                   COALESCE((SELECT group_concat(ar.name, ' / ')
                             FROM track_artist ta
                             JOIN artist ar ON ar.id = ta.artist_id
                             WHERE ta.track_id = t.id), '') AS artist_names,
                   COALESCE((SELECT group_concat(g.name, ' / ')
                             FROM track_genre tg
                             JOIN genre g ON g.id = tg.genre_id
                             WHERE tg.track_id = t.id), '') AS genre_names
            FROM track t
            JOIN audio_file af ON af.id = t.audio_file_id
            LEFT JOIN album a ON a.id = t.album_id
            WHERE t.is_cue = 0
            """
        ).fetchall()

    candidates: list[dict] = []
    skipped = 0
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
            latest_mtime = st.st_mtime
            try:
                for sidecar in track_sidecar_paths(Path(path)):
                    latest_mtime = max(latest_mtime, sidecar.stat().st_mtime)
            except OSError:
                latest_mtime = float("inf")
            if db_ts and latest_mtime < db_ts - 1:
                skipped += 1
                continue
        candidates.append({
            "track_id": r["track_id"],
            "guid": r["guid"],
            "path": path,
            "title": r["title"],
            "album": r["album_name"],
            "artists": r["artist_names"],
            "genres": r["genre_names"],
            "year": r["year"],
        })

    if limit and len(candidates) > limit:
        candidates = candidates[:limit]

    tags_map: dict[str, dict[str, Any]] = {}
    if candidates:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for item, tags in zip(candidates, pool.map(service._read_audio_tags,
                                                       [c["path"] for c in candidates])):
                tags_map[item["path"]] = tags

    items = []
    unreadable = 0
    lyric_issues = []
    for c in candidates:
        tags = tags_map.get(c["path"]) or {}
        if not tags:
            unreadable += 1
            continue
        diffs = []
        file_title = tags.get("title", "")
        if file_title and file_title.strip() != (c["title"] or "").strip():
            diffs.append({"field": "标题", "db": c["title"], "file": file_title})
        if not same_names(c["artists"], tags.get("artist", "")):
            if tags.get("artist") or c["artists"]:
                diffs.append({"field": "艺术家", "db": c["artists"], "file": tags.get("artist", "")})
        file_album = tags.get("album", "")
        if file_album and file_album.strip() != (c["album"] or "").strip():
            diffs.append({"field": "专辑", "db": c["album"], "file": file_album})
        if not same_names(c["genres"], tags.get("genre", "")):
            if tags.get("genre") or c["genres"]:
                diffs.append({"field": "风格", "db": c["genres"], "file": tags.get("genre", "")})
        file_year = str(tags.get("year", "") or "").strip()
        db_year = str(c["year"] or "").strip()
        if file_year and file_year != db_year:
            diffs.append({"field": "年份", "db": db_year, "file": file_year})
        if lyrics_store is not None and "lyrics" in tags:
            plan = lyrics_store.inspect(c["guid"], c["path"], tags["lyrics"],
                                        audio_signature=tags.get("_audio_signature"))
            if tags.get("_lyrics_issue"):
                plan["issues"].append(tags["_lyrics_issue"])
            for issue in plan["issues"]:
                lyric_issues.append({"guid": c["guid"], "title": c["title"], "error": issue})
            for change in plan["changes"]:
                diffs.append({"field": change["field"], "db": change["db"], "file": change["file"]})
        if diffs:
            items.append({
                "track_id": c["track_id"],
                "guid": c["guid"],
                "path": c["path"],
                "title": c["title"],
                "diffs": diffs,
            })

    return {
        "full": bool(full),
        "scanned": len(rows),
        "checked": len(candidates),
        "skipped": skipped,
        "unreadable": unreadable,
        "lyrics_available": lyrics_store is not None,
        "lyric_issues": lyric_issues,
        "drifted": len(items),
        "elapsed_ms": int((time.time() - started) * 1000),
        "items": items,
    }


def refresh_metadata(service: Any, guids: list[str], token: str,
                     *, can_write: Callable[[], bool] | None = None) -> dict:
    if can_write is not None and not can_write():
        return {"error": "自动刷新已取消"}
    if not guids:
        return {"error": "未指定要刷新的曲目"}
    if not token:
        return {"error": "缺少音乐访问令牌，请先在浏览器里登录飞牛音乐后再试"}

    db_path = service._find_music_db()
    if not db_path:
        return {"error": "未找到飞牛音乐数据库"}

    unique_guids = list(dict.fromkeys(guids))
    rows: list[sqlite3.Row] = []
    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        for start in range(0, len(unique_guids), 500):
            chunk = unique_guids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(conn.execute(
                f"""
                SELECT t.guid, t.title, t.cover_guid, t.is_cue, af.path
                FROM track t JOIN audio_file af ON af.id = t.audio_file_id
                WHERE t.guid IN ({placeholders})
                """,  # noqa: S608
                chunk,
            ).fetchall())

    artist_map = service._name_guid_map("artist")
    genre_map = service._name_guid_map("genre")
    lyrics_store = service._local_lyrics_store(db_path)

    refreshed, failed, missing_names = [], [], set()
    metadata_refreshed = 0
    lyrics_updated = 0
    lyric_issues, lyric_backups = [], []
    for row in rows:
        guid, path = row["guid"], row["path"]
        if row["is_cue"]:
            failed.append({"guid": guid, "title": row["title"], "error": "CUE 子曲目暂不支持按整文件刷新"})
            continue
        tags = service._read_audio_tags(path)
        if not tags:
            failed.append({"guid": guid, "title": row["title"], "error": "读不出文件标签"})
            continue

        ok, current = service._music_api(f"/track/metadata?guid={urllib.parse.quote(guid)}", token)
        if not ok:
            failed.append({"guid": guid, "title": row["title"], "error": f"读取现状失败：{current}"})
            continue
        cur_track = current.get("track") if isinstance(current, dict) else None
        if not isinstance(cur_track, dict) or cur_track.get("guid") != guid:
            failed.append({"guid": guid, "title": row["title"],
                           "error": "读取曲目现状失败（响应为空），已跳过以免覆盖字段"})
            continue

        def merge_guids(file_names, guid_map, current_items):
            resolved, missing = [], []
            for name in file_names:
                hit = guid_map.get(name.lower())
                if hit and hit not in resolved:
                    resolved.append(hit)
                elif not hit:
                    missing.append(name)
            if file_names and not missing:
                return resolved, missing
            merged = list(resolved)
            for item in current_items or []:
                g = item.get("guid")
                if g and g not in merged:
                    merged.append(g)
            return merged, missing

        artist_guids, artist_missing = merge_guids(
            split_names(tags.get("artist", "")), artist_map, cur_track.get("artists"))
        genre_guids, genre_missing = merge_guids(
            split_names(tags.get("genre", "")), genre_map, cur_track.get("genres"))
        missing_names.update(artist_missing)
        missing_names.update(genre_missing)

        file_year = tags.get("year")
        try:
            year = int(file_year) if file_year else cur_track.get("year")
        except (TypeError, ValueError):
            year = cur_track.get("year")

        body = {
            "guid": guid,
            "title": tags.get("title") or row["title"],
            "album": tags.get("album") or cur_track.get("album") or None,
            "artistGUIDs": artist_guids,
            "genreGUIDs": genre_guids,
            "coverGUID": row["cover_guid"],
            "coverId": cur_track.get("coverId") or None,
            "discNo": cur_track.get("discNo"),
            "trackNo": cur_track.get("trackNo"),
            "year": year,
        }
        lyric_plan = None
        if lyrics_store is not None and "lyrics" in tags:
            lyric_plan = lyrics_store.inspect(guid, path, tags["lyrics"],
                                              audio_signature=tags.get("_audio_signature"))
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
                result = lyrics_store.apply(lyric_plan)
                lyrics_updated += result["updated"]
                issues.extend(result["issues"])
                if result.get("backup"):
                    lyric_backups.append(result["backup"])
            elif "lyrics" in tags:
                issues.append("未找到歌词分片目录，基本标签已刷新，歌词未检查或更新")
            if issues:
                lyric_issues.append({"guid": guid, "title": body["title"], "errors": issues})
            else:
                refreshed.append({"guid": guid, "title": body["title"]})
        else:
            failed.append({"guid": guid, "title": row["title"], "error": str(err)})

    return {
        "requested": len(guids),
        "found": len(rows),
        "refreshed": len(refreshed),
        "metadata_refreshed": metadata_refreshed,
        "lyrics_updated": lyrics_updated,
        "lyric_issues": lyric_issues,
        "lyric_backups": lyric_backups,
        "failed": failed,
        "missing_names": sorted(missing_names),
        "items": refreshed,
    }


def refresh_missing_years(service: Any, guids: list[str], token: str) -> dict:
    guids = list(dict.fromkeys(str(g).strip() for g in guids if str(g).strip()))
    if not guids:
        return {"error": "未指定要补全年份的曲目"}
    if not token:
        return {"error": "缺少音乐访问令牌，请先在浏览器里登录飞牛音乐后再试"}

    db_path = service._find_music_db()
    if not db_path:
        return {"error": "未找到飞牛音乐数据库"}

    rows: list[sqlite3.Row] = []
    with closing(connect_ro(db_path, timeout=10.0, row_factory=sqlite3.Row)) as conn:
        for start in range(0, len(guids), 500):
            chunk = guids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(conn.execute(
                f"""
                SELECT t.guid, t.title, af.path
                FROM track t JOIN audio_file af ON af.id = t.audio_file_id
                WHERE t.guid IN ({placeholders})
                  AND (t.year IS NULL OR t.year = 0 OR trim(CAST(t.year AS TEXT)) = '')
                """,  # noqa: S608
                chunk,
            ).fetchall())

    with_time, without_time = [], 0
    if rows:
        with ThreadPoolExecutor(max_workers=8) as pool:
            years = pool.map(service._read_audio_year, [row["path"] for row in rows])
            for row, year in zip(rows, years):
                if year:
                    with_time.append((row, int(year)))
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
            return "failed", {"guid": guid, "title": row["title"],
                               "error": "读取曲目现状失败，已跳过以免覆盖字段"}
        if not year_is_missing(cur_track.get("year")):
            return "already_set", None

        def current_guids(key: str) -> list[str]:
            values = cur_track.get(key) or []
            return [str(v["guid"]) for v in values if isinstance(v, dict) and v.get("guid")]

        try:
            with closing(connect_ro(db_path)) as conn:
                current_row = conn.execute("SELECT cover_guid FROM track WHERE guid = ?", (guid,)).fetchone()
        except sqlite3.Error as exc:
            return "failed", {"guid": guid, "title": row["title"], "error": f"读取最新封面失败：{exc}"}
        if current_row is None:
            return "failed", {"guid": guid, "title": row["title"], "error": "曲目已从数据库移除"}

        body = {
            "guid": guid,
            "title": cur_track.get("title") or row["title"],
            "album": cur_track.get("album") or None,
            "artistGUIDs": current_guids("artists"),
            "genreGUIDs": current_guids("genres"),
            "coverGUID": current_row[0],
            "coverId": cur_track.get("coverId") or None,
            "discNo": cur_track.get("discNo"),
            "trackNo": cur_track.get("trackNo"),
            "year": year,
        }
        ok, err = service._music_api("/track/metadata", token, body)
        if ok:
            return "refreshed", {"guid": guid, "year": year}
        return "failed", {"guid": guid, "title": row["title"], "error": str(err)}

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

    return {
        "requested": len(guids),
        "found": len(rows),
        "with_time_year": len(with_time),
        "without_time_year": without_time,
        "already_set": already_set,
        "refreshed": len(refreshed),
        "failed_count": len(failed),
        "failed": failed[:50],
        "items": refreshed[:50],
    }
