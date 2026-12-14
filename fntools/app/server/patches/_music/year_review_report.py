"""飞牛音乐年度听歌总结：纯音乐报告聚合、曲库真封面示例预览与同源封面读取。"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
import glob
import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Any

from clients import image_format
from core import fs as _fs
from patches._music.common import connect_ro
from patches._music.year_review_store import YearReviewEventStore, parse_music_ts

_SAFE_GUID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_COVER_KINDS = ("album", "track", "artist")
_COVER_SUFFIXES = ("_w600.jpg", "", "_w400.jpg", "_w300.jpg", "_w160.jpg", ".jpg", ".png", ".webp")
_MAX_COVER_BYTES = 8 * 1024 * 1024


def discover_cover_base_roots() -> list[Path]:
    """探测多存储卷飞牛音乐封面根目录（含 album/track/artist 子目录）。"""
    cands = [
        *sorted(glob.glob("/vol*/@appmeta/trim.music/cover")),
        *sorted(glob.glob("/volume*/@appmeta/trim.music/cover")),
        "/usr/local/apps/@appdata/trim.music/cover",
        "/var/apps/trim.music/cover",
    ]
    roots, seen = [], set()
    for raw in cands:
        p = Path(raw)
        if str(p) not in seen and p.is_dir():
            seen.add(str(p))
            roots.append(p)
    return roots


def _iter_cover_candidates(cover_roots: list[Path], kind: str, guid: str) -> list[Path]:
    if kind not in _COVER_KINDS or not _SAFE_GUID.fullmatch(guid or ""):
        return []
    sub, out = guid[:2], []
    for base in cover_roots:
        kind_root = (base / kind).resolve()
        if not kind_root.is_dir():
            continue
        for suf in _COVER_SUFFIXES:
            cand = (kind_root / sub / f"{guid}{suf}").resolve()
            try:
                cand.relative_to(kind_root)
            except ValueError:
                continue
            out.append(cand)
    return out


def _has_cover_file(cover_roots: list[Path], kind: str, guid: str) -> bool:
    return any(p.is_file() and not p.is_symlink() for p in _iter_cover_candidates(cover_roots, kind, guid))


def read_music_cover(cover_roots: list[Path], kind: str, guid: str) -> tuple[bytes, str] | None:
    """安全只读返回本地专辑/曲目/歌手封面字节及 MIME（同源代理防 Canvas 跨域污染）。"""
    for cand in _iter_cover_candidates(cover_roots, kind, guid):
        data = _fs.read_regular_nofollow(cand, max_bytes=_MAX_COVER_BYTES)
        if data:
            mime = image_format.detect_raster_mime(data)
            if mime:
                return data, mime
    return None


def _artist_cover_map(music_db: Path | None, names: list[str], cover_roots: list[Path] | None = None) -> dict[str, str]:
    """从飞牛音乐 artist 表读取真实歌手头像 URL，并核验磁盘文件存在。"""
    clean = list(dict.fromkeys(n for n in names if n))
    if not music_db or not clean:
        return {}
    roots = discover_cover_base_roots() if cover_roots is None else cover_roots
    out: dict[str, str] = {}
    try:
        with closing(connect_ro(music_db, timeout=5.0)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "artist" not in tables:
                return {}
            cols = {r[1] for r in conn.execute('PRAGMA table_info("artist")').fetchall()}
            if "cover_guid" not in cols:
                return {}
            qs = ",".join("?" for _ in clean)
            rows = conn.execute(
                f"SELECT name, cover_guid FROM artist WHERE name IN ({qs}) AND LENGTH(COALESCE(cover_guid, '')) > 4",
                clean,
            ).fetchall()
            for name, cg in rows:
                nm, g = str(name or ""), str(cg or "").strip()
                if nm and nm not in out and _SAFE_GUID.fullmatch(g):
                    if not roots or _has_cover_file(roots, "artist", g):
                        out[nm] = f"/api/music-cover?kind=artist&guid={g}"
    except sqlite3.Error:
        return {}
    return out


def _cover_url(album_guid: str = "", track_guid: str = "", artist_guid: str = "") -> str:
    if _SAFE_GUID.fullmatch(album_guid or ""):
        return f"/api/music-cover?kind=album&guid={album_guid}"
    if _SAFE_GUID.fullmatch(track_guid or ""):
        return f"/api/music-cover?kind=track&guid={track_guid}"
    if _SAFE_GUID.fullmatch(artist_guid or ""):
        return f"/api/music-cover?kind=artist&guid={artist_guid}"
    return ""


def _longest_streak(day_strs: set[str]) -> tuple[int, str]:
    parsed = sorted({date.fromisoformat(d) for d in day_strs if len(d) == 10})
    if not parsed:
        return 0, ""
    best_len, best_s, best_e = 1, parsed[0], parsed[0]
    cur_len, cur_s = 1, parsed[0]
    for idx in range(1, len(parsed)):
        if parsed[idx] == parsed[idx - 1] + timedelta(days=1):
            cur_len += 1
        else:
            cur_len, cur_s = 1, parsed[idx]
        if cur_len > best_len:
            best_len, best_s, best_e = cur_len, cur_s, parsed[idx]
    return best_len, f"{best_s.month} 月 {best_s.day} 日 – {best_e.month} 月 {best_e.day} 日"


def _persona_from_stats(top_genres: list[dict[str, Any]], peak_hour_start: int, top_album_share: float, year: int, uid: int) -> tuple[str, str, list[str]]:
    main_genre = top_genres[0]["name"] if top_genres else "音乐"
    is_night = peak_hour_start >= 21 or peak_hour_start <= 3
    if top_album_share >= 0.12:
        name = "整张专辑主义者"
        desc = "你不爱跳着切歌，喜欢顺着原版曲序，把一整张唱片完整听完。"
    elif is_night:
        name = "深夜独行听众"
        desc = "夜色落下来时，耳机才真正接管你的世界，音乐是你最安静的陪伴。"
    else:
        name = "日常漫游收藏家"
        desc = "从清晨到黄昏，你用一张张唱片为平凡日子打上专属背景音。"
    kw_pool = [
        f"#{main_genre}偏爱",
        "#深夜听歌" if is_night else "#白日漫游",
        "#整专循环" if top_album_share >= 0.1 else "#单曲心动",
    ]
    return name, desc, kw_pool


def _list_users(music_db: Path) -> list[dict[str, Any]]:
    with closing(connect_ro(music_db, timeout=5.0)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "user" not in tables:
            return []
        rows = conn.execute("SELECT id, name, role FROM user WHERE COALESCE(status, '') != 'deleted' ORDER BY id ASC").fetchall()
        return [{"id": int(r[0]), "name": str(r[1] or f"用户 {r[0]}"), "role": str(r[2] or "")} for r in rows]


def _pick_real_library_albums(music_db: Path, limit: int = 8) -> list[dict[str, Any]]:
    """从真实曲库挑出带封面的代表专辑与曲目，用于空播放态/示例预览，确保展示真实唱片美学。"""
    with closing(connect_ro(music_db, timeout=5.0)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not {"album", "track"}.issubset(tables):
            return []
        has_ar = {"album_artist", "artist"}.issubset(tables)
        has_gn = {"track_genre", "genre"}.issubset(tables)
        ar_join = "LEFT JOIN album_artist aa ON aa.album_id=al.id AND aa.artist_order=0 LEFT JOIN artist ar ON ar.id=aa.artist_id" if has_ar else ""
        ar_col = "COALESCE(ar.name, '未知歌手')" if has_ar else "'未知歌手'"
        gn_col = "COALESCE((SELECT g.name FROM track_genre tg JOIN genre g ON g.id=tg.genre_id WHERE tg.track_id=t.id LIMIT 1), '')" if has_gn else "''"
        t_cols = {r[1] for r in conn.execute('PRAGMA table_info("track")').fetchall()}
        dur_col = "COALESCE(t.duration_ms, 240000)" if "duration_ms" in t_cols else "240000"
        t_cov = "COALESCE(t.cover_guid, '')" if "cover_guid" in t_cols else "''"
        rows = conn.execute(
            f"""SELECT al.id, al.name, {ar_col}, COALESCE(al.release_date, ''), COALESCE(al.cover_guid, ''),
                       t.title, {dur_col}, {t_cov}, {gn_col}, COUNT(t.id) AS tc
                FROM (SELECT id, name, release_date, cover_guid FROM album WHERE LENGTH(COALESCE(cover_guid, '')) > 4 ORDER BY id ASC LIMIT 200) al
                {ar_join}
                JOIN track t ON t.album_id = al.id
                GROUP BY al.id"""
        ).fetchall()

        def _studio_score(r: Any) -> tuple[int, int, int]:
            nm, tr, tc = str(r[1] or ""), str(r[5] or ""), int(r[9] or 0)
            is_live = any(k in nm.lower() for k in ("live", "concert", "演唱会", "音乐会", "selection", "collection"))
            is_clean_len = 1 <= len(nm) <= 24 and 1 <= len(tr) <= 22
            studio_cnt = 6 <= tc <= 18
            return (0 if not is_live else 1, 0 if studio_cnt else 1, 0 if is_clean_len else 1)

        picks, seen_artists = [], set()
        for r in sorted(rows, key=_studio_score):
            artist = str(r[2] or "未知歌手")
            if artist in seen_artists and len(picks) < limit:
                continue
            seen_artists.add(artist)
            rel = str(r[3] or "")
            picks.append({
                "album_id": int(r[0]), "album": str(r[1] or "未命名专辑"), "artist": artist,
                "year": rel[:4] if len(rel) >= 4 and rel[:4].isdigit() else "",
                "cover_url": _cover_url(str(r[4] or ""), str(r[7] or "")),
                "track": str(r[5] or str(r[1] or "未知曲目")),
                "duration_ms": int(r[6] or 240000), "genre": str(r[8] or "摇滚"),
            })
            if len(picks) >= limit:
                break
        return picks


def _build_sample_report(music_db: Path | None, *, year: int, user_name: str, users: list[dict[str, Any]], scope: str) -> dict[str, Any]:
    """用真实曲库专辑与真封面生成示例预览报告（零硬件参数，明确标记 is_sample=True）。"""
    real = _pick_real_library_albums(music_db, limit=6) if music_db else []
    fallback = [
        {"album": "冀西南林路行", "artist": "万能青年旅店", "year": "2020", "cover_url": "", "track": "采石", "duration_ms": 420000, "genre": "摇滚"},
        {"album": "The Dark Side of the Moon", "artist": "Pink Floyd", "year": "1973", "cover_url": "", "track": "Time", "duration_ms": 413000, "genre": "前卫摇滚"},
        {"album": "OK Computer", "artist": "Radiohead", "year": "1997", "cover_url": "", "track": "Paranoid Android", "duration_ms": 383000, "genre": "另类摇滚"},
        {"album": "丑奴儿", "artist": "草东没有派对", "year": "2016", "cover_url": "", "track": "山海", "duration_ms": 252000, "genre": "独立摇滚"},
        {"album": "叶惠美", "artist": "周杰伦", "year": "2003", "cover_url": "", "track": "晴天", "duration_ms": 269000, "genre": "流行"},
    ]
    items = (real + fallback)[:5]
    a_plays = [846, 612, 534, 468, 395]
    a_hours = [72.4, 48.2, 41.6, 33.1, 31.8]
    alb_plays = [384, 310, 268, 214, 182]
    tr_plays = [142, 118, 104, 96, 89]
    ar_avatars = _artist_cover_map(music_db, [items[i]["artist"] for i in range(5)])
    top_artists = [
        {"rank": i + 1, "name": items[i]["artist"], "plays": a_plays[i], "hours": a_hours[i],
         "top_track": items[i]["track"], "cover_url": ar_avatars.get(items[i]["artist"]) or items[i]["cover_url"]}
        for i in range(5)
    ]
    top_albums = [
        {"rank": i + 1, "name": items[i]["album"], "artist": items[i]["artist"], "year": items[i]["year"],
         "plays": alb_plays[i], "cover_url": items[i]["cover_url"]}
        for i in range(5)
    ]
    top_tracks = [
        {"rank": i + 1, "title": items[i]["track"], "artist": items[i]["artist"], "album": items[i]["album"],
         "plays": tr_plays[i], "hours": round(tr_plays[i] * items[i]["duration_ms"] / 3600000, 1),
         "duration_sec": max(60, items[i]["duration_ms"] // 1000), "cover_url": items[i]["cover_url"]}
        for i in range(5)
    ]
    genres_raw = [x["genre"] for x in items if x.get("genre")]
    g_names = list(dict.fromkeys([*genres_raw, "摇滚", "民谣", "前卫摇滚", "另类", "流行"]))[:5]
    g_pcts = [34, 21, 18, 14, 13]
    top_genres = [{"name": g_names[i], "pct": g_pcts[i]} for i in range(5)]
    four_grid = [
        {"tag": "年度专辑", "title": top_albums[0]["name"], "sub": f"{top_albums[0]['artist']} · {top_albums[0]['plays']} 次", "cover_url": top_albums[0]["cover_url"]},
        {"tag": "单曲循环", "title": top_tracks[1]["title"], "sub": f"{top_tracks[1]['artist']} · {top_tracks[1]['plays']} 次", "cover_url": top_tracks[1]["cover_url"]},
        {"tag": "百听不厌", "title": top_albums[2]["name"], "sub": f"{top_albums[2]['artist']} · {top_albums[2]['plays']} 次", "cover_url": top_albums[2]["cover_url"]},
        {"tag": "深夜 02:47", "title": top_tracks[3]["title"], "sub": f"{top_tracks[3]['artist']} · 11 月 14 日", "cover_url": top_tracks[3]["cover_url"]},
    ]
    return {
        "ok": True, "is_sample": True, "data_level": "L0", "scope": scope, "year": year,
        "user_name": user_name, "users": users, "available_years": [year],
        "summary": {
            "total_minutes": 25710, "total_hours": 428.5, "total_plays": 6142,
            "active_days": 312, "unique_tracks": 1486, "unique_artists": 64, "unique_albums": 198,
            "longest_streak": 47, "streak_range": "9 月 12 日 – 10 月 28 日",
            "peak_day": "10 月 18 日", "peak_day_plays": 64,
            "peak_hour_range": "22:00 – 01:00", "peak_hour_pct": 38,
            "latest_night": {"date": "11 月 14 日", "time": "02:47", "track": top_tracks[2]["title"],
                             "artist": top_tracks[2]["artist"], "cover_url": top_tracks[2]["cover_url"]},
            "persona": "整张专辑主义者",
            "persona_desc": "你不爱跳着切歌，喜欢顺着原版曲序，把一整张唱片完整听完。",
            "keywords": [f"#{g_names[0]}偏爱", "#深夜听歌", "#整专循环"],
        },
        "top_artists": top_artists, "top_albums": top_albums, "top_tracks": top_tracks,
        "top_genres": top_genres, "four_grid": four_grid,
        "coverage": {"exact_plays": 6142, "total_plays": 6142, "note": "当前为示例预览数据（已自动加载你曲库里的真实专辑与封面）"},
    }


def _native_play_history_rows(music_db: Path, *, user_id: int | None) -> list[dict[str, Any]]:
    with closing(connect_ro(music_db, timeout=5.0)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not {"play_history", "track"}.issubset(tables):
            return []
        t_cols = {r[1] for r in conn.execute('PRAGMA table_info("track")').fetchall()}
        dur_expr = "COALESCE(t.duration_ms, 210000)" if "duration_ms" in t_cols else "210000"
        t_cov = "COALESCE(t.cover_guid, '')" if "cover_guid" in t_cols else "''"
        has_al = "album" in tables
        has_ar = {"track_artist", "artist"}.issubset(tables)
        has_gn = {"track_genre", "genre"}.issubset(tables)
        ar_sql = "COALESCE((SELECT ar.name FROM track_artist ta JOIN artist ar ON ar.id=ta.artist_id WHERE ta.track_id=t.id ORDER BY ta.artist_order ASC LIMIT 1), '未知歌手')" if has_ar else "'未知歌手'"
        gn_sql = "COALESCE((SELECT g.name FROM track_genre tg JOIN genre g ON g.id=tg.genre_id WHERE tg.track_id=t.id LIMIT 1), '')" if has_gn else "''"
        where, params = ("WHERE ph.user_id = ?", [int(user_id)]) if (user_id and user_id > 0) else ("", [])
        sql = f"""
            SELECT ph.user_id, ph.track_id, COALESCE(ph.play_count, 0), COALESCE(ph.created_at, ''), COALESCE(ph.updated_at, ''),
                   COALESCE(t.title, '未知曲目'), {ar_sql},
                   {'COALESCE(al.id, 0)' if has_al else '0'}, {"COALESCE(al.name, '')" if has_al else "''"},
                   {"COALESCE(al.cover_guid, '')" if has_al else "''"}, {t_cov},
                   {"COALESCE(al.release_date, '')" if has_al else "''"}, {gn_sql}, {dur_expr}
            FROM play_history ph
            JOIN track t ON t.id = ph.track_id
            {'LEFT JOIN album al ON al.id = t.album_id' if has_al else ''}
            {where}
        """
        out = []
        for r in conn.execute(sql, params).fetchall():
            cnt = int(r[2] or 0)
            if cnt <= 0:
                continue
            rel = str(r[11] or "")
            out.append({
                "user_id": int(r[0]), "track_id": int(r[1]), "delta": cnt,
                "played_at": str(r[4] or r[3] or ""), "precision": "native",
                "title": str(r[5] or "未知曲目"), "artist_name": str(r[6] or "未知歌手"),
                "album_id": int(r[7] or 0), "album_name": str(r[8] or "单曲"),
                "album_cover_guid": str(r[9] or ""), "track_cover_guid": str(r[10] or ""),
                "release_year": int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else 0,
                "genre_name": str(r[12] or ""), "duration_ms": int(r[13] or 210000),
            })
        return out


def build_year_review_report(
    music_db: Path | None,
    event_store: YearReviewEventStore,
    *,
    year: int | None = None,
    scope: str = "year",
    user_id: int | None = None,
    force_sample: bool = False,
) -> dict[str, Any]:
    """构建年度听歌总结报告（优先 L2 精确事件流水 -> 降级 L1 原生累计 -> 空数据返回 L0 示例预览）。"""
    now = datetime.now().astimezone()
    target_year = int(year or now.year)
    scope = scope if scope in ("year", "rolling12", "all") else "year"
    users = _list_users(music_db) if music_db else []
    sel_uid = int(user_id) if (user_id and int(user_id) > 0) else (users[0]["id"] if len(users) == 1 else 0)
    default_name = "全部用户" if len(users) > 1 else (users[0]["name"] if users else "我")
    user_name = next((u["name"] for u in users if u["id"] == sel_uid), default_name)

    if force_sample or not music_db:
        return _build_sample_report(music_db, year=target_year, user_name=user_name, users=users, scope=scope)

    start_ts, end_ts = "", ""
    if scope == "year":
        start_ts, end_ts = f"{target_year:04d}-01-01 00:00:00", f"{target_year + 1:04d}-01-01 00:00:00"
    elif scope == "rolling12":
        start_ts = (now - timedelta(days=365)).replace(microsecond=0).isoformat(sep=" ")

    events = event_store.query_events(user_id=sel_uid or None, start_ts=start_ts, end_ts=end_ts)
    all_ev_counts: Counter[tuple[int, int]] = Counter()
    for ev in event_store.query_events(user_id=sel_uid or None):
        all_ev_counts[(int(ev.get("user_id") or 0), int(ev.get("track_id") or 0))] += max(1, int(ev.get("delta") or 1))
    records: list[dict[str, Any]] = list(events)
    cutoff_12m = now - timedelta(days=365)
    for nr in _native_play_history_rows(music_db, user_id=sel_uid or None):
        rem = int(nr.get("delta") or 0) - all_ev_counts[(int(nr["user_id"]), int(nr["track_id"]))]
        if rem <= 0:
            continue
        if scope != "all":
            dt = parse_music_ts(nr.get("played_at"))
            if scope == "year" and ((dt is not None and dt.year != target_year) or (dt is None and target_year != now.year)):
                continue
            if scope == "rolling12" and dt is not None and dt < cutoff_12m:
                continue
        records.append({**nr, "delta": rem})
    data_level = "L2" if events else "L1"
    if not records:
        return _build_sample_report(music_db, year=target_year, user_name=user_name, users=users, scope=scope)

    total_plays = 0
    total_ms = 0
    artist_plays: Counter[str] = Counter()
    artist_ms: defaultdict[str, int] = defaultdict(int)
    artist_cover: dict[str, str] = {}
    artist_top_track: dict[str, Counter[str]] = defaultdict(Counter)
    album_plays: Counter[tuple[str, str]] = Counter()
    album_meta: dict[tuple[str, str], dict[str, Any]] = {}
    track_plays: Counter[tuple[str, str, str]] = Counter()
    track_meta: dict[tuple[str, str, str], dict[str, Any]] = {}
    genre_plays: Counter[str] = Counter()
    hour_counts: Counter[int] = Counter()
    day_counts: Counter[str] = Counter()
    exact_plays = 0
    latest_night: tuple[int, dict[str, Any]] | None = None

    for rec in records:
        d = max(1, int(rec.get("delta") or 1))
        dur = max(0, int(rec.get("duration_ms") or 0))
        title = str(rec.get("title") or "未知曲目")
        artist = str(rec.get("artist_name") or "未知歌手")
        album = str(rec.get("album_name") or title)
        cov = _cover_url(str(rec.get("album_cover_guid") or ""), str(rec.get("track_cover_guid") or ""))
        yr = str(rec.get("release_year") or "") if int(rec.get("release_year") or 0) > 0 else ""

        total_plays += d
        total_ms += d * dur
        artist_plays[artist] += d
        artist_ms[artist] += d * dur
        artist_top_track[artist][title] += d
        if cov and artist not in artist_cover:
            artist_cover[artist] = cov

        ak = (album, artist)
        album_plays[ak] += d
        if ak not in album_meta or (cov and not album_meta[ak]["cover_url"]):
            album_meta[ak] = {"name": album, "artist": artist, "year": yr, "cover_url": cov}

        tk = (title, artist, album)
        track_plays[tk] += d
        if tk not in track_meta or (cov and not track_meta[tk]["cover_url"]):
            track_meta[tk] = {"title": title, "artist": artist, "album": album, "duration_ms": dur, "cover_url": cov}

        if g := str(rec.get("genre_name") or "").strip():
            genre_plays[g] += d

        if rec.get("precision") == "exact":
            exact_plays += d
            dt = parse_music_ts(rec.get("played_at"))
            if dt is not None:
                hour_counts[dt.hour] += d
                day_counts[dt.date().isoformat()] += d
                # 深夜 00:00–04:59 最晚排序分数
                if dt.hour < 5:
                    score = dt.hour * 60 + dt.minute
                    if latest_night is None or score > latest_night[0]:
                        latest_night = (score, {
                            "date": f"{dt.month} 月 {dt.day} 日", "time": f"{dt.hour:02d}:{dt.minute:02d}",
                            "track": title, "artist": artist, "cover_url": cov,
                        })

    top_ar_pairs = artist_plays.most_common(5)
    ar_avatars = _artist_cover_map(music_db, [ar for ar, _ in top_ar_pairs])
    top_artists = [
        {"rank": i + 1, "name": ar, "plays": cnt, "hours": round(artist_ms[ar] / 3600000, 1),
         "top_track": artist_top_track[ar].most_common(1)[0][0] if artist_top_track[ar] else "",
         "cover_url": ar_avatars.get(ar) or artist_cover.get(ar, "")}
        for i, (ar, cnt) in enumerate(top_ar_pairs)
    ]
    top_albums = [
        {"rank": i + 1, **album_meta[ak], "plays": cnt}
        for i, (ak, cnt) in enumerate(album_plays.most_common(5))
    ]
    top_tracks = [
        {"rank": i + 1, "title": track_meta[tk]["title"], "artist": track_meta[tk]["artist"], "album": track_meta[tk]["album"],
         "plays": cnt, "hours": round(cnt * track_meta[tk]["duration_ms"] / 3600000, 1),
         "duration_sec": max(30, track_meta[tk]["duration_ms"] // 1000), "cover_url": track_meta[tk]["cover_url"]}
        for i, (tk, cnt) in enumerate(track_plays.most_common(5))
    ]
    g_total = sum(genre_plays.values()) or 1
    top_genres = [{"name": g, "pct": max(1, round(c * 100 / g_total))} for g, c in genre_plays.most_common(5)]

    # 3 小时滑动窗口求最常听歌时段
    peak_start, peak_cnt = 22, 0
    if hour_counts:
        for h0 in range(24):
            w_sum = sum(hour_counts[(h0 + k) % 24] for k in range(3))
            if w_sum > peak_cnt:
                peak_start, peak_cnt = h0, w_sum
    peak_pct = round(peak_cnt * 100 / max(1, exact_plays)) if exact_plays else 0
    streak_len, streak_range = _longest_streak(set(day_counts))
    peak_day_str, peak_day_plays = ("", 0)
    if day_counts:
        pd_iso, peak_day_plays = day_counts.most_common(1)[0]
        pd_obj = date.fromisoformat(pd_iso)
        peak_day_str = f"{pd_obj.month} 月 {pd_obj.day} 日"

    top_alb_share = (top_albums[0]["plays"] / max(1, total_plays)) if top_albums else 0.0
    persona, persona_desc, keywords = _persona_from_stats(top_genres, peak_start, top_alb_share, target_year, sel_uid)

    t0 = top_tracks[0] if top_tracks else {"title": "暂无", "artist": "", "plays": 0, "cover_url": ""}
    a0 = top_albums[0] if top_albums else {"name": "暂无", "artist": "", "plays": 0, "cover_url": ""}
    a1 = top_albums[1] if len(top_albums) > 1 else a0
    night = latest_night[1] if latest_night else {"date": peak_day_str or "本年度", "time": f"{peak_start:02d}:00", "track": t0["title"], "artist": t0["artist"], "cover_url": t0["cover_url"]}
    four_grid = [
        {"tag": "年度专辑", "title": a0["name"], "sub": f"{a0['artist']} · {a0['plays']} 次", "cover_url": a0["cover_url"]},
        {"tag": "单曲循环", "title": t0["title"], "sub": f"{t0['artist']} · {t0['plays']} 次", "cover_url": t0["cover_url"]},
        {"tag": "百听不厌", "title": a1["name"], "sub": f"{a1['artist']} · {a1['plays']} 次", "cover_url": a1["cover_url"]},
        {"tag": f"深夜 {night['time']}" if latest_night else "高光曲目", "title": night["track"], "sub": f"{night['artist']} · {night['date']}", "cover_url": night["cover_url"]},
    ]
    years = sorted(set(event_store.available_years(user_id=sel_uid or None)) | {now.year}, reverse=True)
    note = ("已合并飞牛音乐历史累计与后台只读精确采集记录" if data_level == "L2"
            else "当前展示飞牛音乐原生累计听歌数据；保持后台采集开启后，将自动补充精确听歌时段与连续陪伴日历")
    return {
        "ok": True, "is_sample": False, "data_level": data_level, "scope": scope, "year": target_year,
        "user_name": user_name, "users": users, "available_years": years,
        "summary": {
            "total_minutes": max(1, round(total_ms / 60000)),
            "total_hours": round(total_ms / 3600000, 1),
            "total_plays": total_plays,
            "active_days": len(day_counts) if data_level == "L2" else 0,
            "unique_tracks": len(track_plays), "unique_artists": len(artist_plays), "unique_albums": len(album_plays),
            "longest_streak": streak_len, "streak_range": streak_range,
            "peak_day": peak_day_str, "peak_day_plays": peak_day_plays,
            "peak_hour_range": f"{peak_start:02d}:00 – {(peak_start + 3) % 24:02d}:00" if exact_plays else "",
            "peak_hour_pct": peak_pct, "latest_night": night,
            "persona": persona, "persona_desc": persona_desc, "keywords": keywords,
        },
        "top_artists": top_artists, "top_albums": top_albums, "top_tracks": top_tracks,
        "top_genres": top_genres, "four_grid": four_grid,
        "coverage": {"exact_plays": exact_plays, "total_plays": total_plays, "note": note},
    }
