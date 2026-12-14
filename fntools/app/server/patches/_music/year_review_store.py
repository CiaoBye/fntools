"""飞牛音乐年度听歌总结：自有 SQLite 播放事件库与只读增量采集器。

严禁修改官方 music.db；所有基线与逐次播放事件均保存在 FnTools 数据目录（0600 权限）。
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import os
import sqlite3
from pathlib import Path
from typing import Any

from patches._music.common import connect_ro

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS baseline (
    user_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL,
    play_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, track_id)
);
CREATE TABLE IF NOT EXISTS play_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL,
    track_guid TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    artist_name TEXT NOT NULL DEFAULT '',
    album_id INTEGER NOT NULL DEFAULT 0,
    album_name TEXT NOT NULL DEFAULT '',
    album_cover_guid TEXT NOT NULL DEFAULT '',
    track_cover_guid TEXT NOT NULL DEFAULT '',
    genre_name TEXT NOT NULL DEFAULT '',
    release_year INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    delta INTEGER NOT NULL DEFAULT 1,
    played_at TEXT NOT NULL,
    precision TEXT NOT NULL DEFAULT 'exact',
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_play_event_user_time ON play_event (user_id, played_at);
CREATE INDEX IF NOT EXISTS idx_play_event_time ON play_event (played_at);
CREATE TABLE IF NOT EXISTS collector_meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""


def parse_music_ts(raw: str | None) -> datetime | None:
    """解析飞牛音乐时间戳（兼容 +08:00 纳秒 ISO 与无时区 UTC）并换算为本机时区。"""
    text = str(raw or "").strip()
    if not text:
        return None
    norm = text.replace("T", " ")
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    # 截断超过 6 位的小数秒（Go 默认 9 位纳秒，Python 3.11 fromisoformat 支持到微秒）
    dot = norm.find(".")
    if dot != -1:
        end = dot + 1
        while end < len(norm) and norm[end].isdigit():
            end += 1
        frac = norm[dot + 1:end][:6]
        norm = norm[:dot] + ("." + frac if frac else "") + norm[end:]
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(norm[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(local_tz)


def format_local_ts(dt: datetime | None = None) -> str:
    cur = dt or datetime.now().astimezone()
    return cur.replace(microsecond=0).isoformat(sep=" ")


def _open_store(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_SCHEMA_SQL)
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    except sqlite3.Error:
        return set()


def _read_play_history_snapshot(music_db: Path) -> tuple[bool, list[dict[str, Any]]]:
    """只读扫描飞牛音乐 play_history 及曲目元数据快照。"""
    with closing(connect_ro(music_db, timeout=5.0)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "play_history" not in tables or "track" not in tables:
            return False, []
        t_cols = _table_columns(conn, "track")
        a_cols = _table_columns(conn, "album") if "album" in tables else set()
        dur_expr = "COALESCE(t.duration_ms, 0)" if "duration_ms" in t_cols else ("COALESCE(t.duration, 0) * 1000" if "duration" in t_cols else "0")
        yr_expr = "COALESCE(t.year, 0)" if "year" in t_cols else ("COALESCE(t.release_year, 0)" if "release_year" in t_cols else "0")
        t_cov_expr = "COALESCE(t.cover_guid, '')" if "cover_guid" in t_cols else "''"
        a_cov_expr = "COALESCE(al.cover_guid, '')" if "cover_guid" in a_cols else "''"
        a_rel_expr = "COALESCE(al.release_date, '')" if "release_date" in a_cols else "''"
        has_ta = "track_artist" in tables and "artist" in tables
        has_tg = "track_genre" in tables and "genre" in tables
        artist_sql = (
            "COALESCE((SELECT ar.name FROM track_artist ta JOIN artist ar ON ar.id=ta.artist_id "
            "WHERE ta.track_id=t.id ORDER BY ta.artist_order ASC, ta.id ASC LIMIT 1), '')"
        ) if has_ta else "''"
        genre_sql = (
            "COALESCE((SELECT g.name FROM track_genre tg JOIN genre g ON g.id=tg.genre_id "
            "WHERE tg.track_id=t.id ORDER BY tg.id ASC LIMIT 1), '')"
        ) if has_tg else "''"
        album_join = "LEFT JOIN album al ON al.id = t.album_id" if "album" in tables else ""
        album_name = "COALESCE(al.name, '')" if "album" in tables else "''"
        album_id = "COALESCE(t.album_id, 0)" if "album_id" in t_cols else "0"
        sql = f"""
            SELECT ph.user_id, ph.track_id, COALESCE(ph.play_count, 0) AS play_count,
                   COALESCE(ph.created_at, '') AS created_at, COALESCE(ph.updated_at, '') AS updated_at,
                   COALESCE(t.guid, '') AS track_guid, COALESCE(t.title, '') AS title,
                   {artist_sql} AS artist_name, {album_id} AS album_id, {album_name} AS album_name,
                   {a_cov_expr} AS album_cover_guid, {t_cov_expr} AS track_cover_guid,
                   {genre_sql} AS genre_name, {yr_expr} AS release_year, {a_rel_expr} AS release_date,
                   {dur_expr} AS duration_ms
            FROM play_history ph
            LEFT JOIN track t ON t.id = ph.track_id
            {album_join}
        """
        rows = []
        for r in conn.execute(sql).fetchall():
            yr = int(r[13] or 0)
            if yr <= 0 and isinstance(r[14], str) and len(r[14]) >= 4 and r[14][:4].isdigit():
                yr = int(r[14][:4])
            rows.append({
                "user_id": int(r[0]), "track_id": int(r[1]), "play_count": int(r[2] or 0),
                "created_at": str(r[3] or ""), "updated_at": str(r[4] or ""),
                "track_guid": str(r[5] or ""), "title": str(r[6] or ""),
                "artist_name": str(r[7] or ""), "album_id": int(r[8] or 0),
                "album_name": str(r[9] or ""), "album_cover_guid": str(r[10] or ""),
                "track_cover_guid": str(r[11] or ""), "genre_name": str(r[12] or ""),
                "release_year": yr, "duration_ms": int(r[15] or 0),
            })
        return True, rows


class YearReviewEventStore:
    """管理 FnTools 自有播放事件库，提供基线建立、增量采集、统计摘要与重置。"""

    def __init__(self, store_path: Path):
        self.store_path = Path(store_path)

    def _meta(self, conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT v FROM collector_meta WHERE k = ?", (key,)).fetchone()
        return str(row[0]) if row else default

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute("INSERT INTO collector_meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (key, str(value)))

    def collect_once(self, music_db: Path, *, now: datetime | None = None) -> dict[str, Any]:
        """对官方 music.db 执行一次只读增量采集。首次运行仅建立基线，不把旧存量伪造为今天播放。"""
        ok, snapshot = _read_play_history_snapshot(music_db)
        if not ok:
            return {"ok": False, "error": "未找到 play_history 表", "added_events": 0, "added_plays": 0}
        now_dt = now or datetime.now().astimezone()
        now_str = format_local_ts(now_dt)
        added_events = 0
        added_plays = 0
        resets = 0
        with closing(_open_store(self.store_path)) as conn:
            initialized = self._meta(conn, "initialized") == "1"
            existing = {
                (int(r["user_id"]), int(r["track_id"])): (int(r["play_count"]), str(r["updated_at"]))
                for r in conn.execute("SELECT user_id, track_id, play_count, updated_at FROM baseline").fetchall()
            }
            if not initialized:
                for row in snapshot:
                    conn.execute(
                        "INSERT OR REPLACE INTO baseline(user_id, track_id, play_count, updated_at, first_seen_at) VALUES(?,?,?,?,?)",
                        (row["user_id"], row["track_id"], row["play_count"], row["updated_at"], now_str),
                    )
                self._set_meta(conn, "initialized", "1")
                self._set_meta(conn, "initialized_at", now_str)
                self._set_meta(conn, "last_collected_at", now_str)
                conn.commit()
                return {"ok": True, "baseline_init": True, "baseline_rows": len(snapshot), "added_events": 0, "added_plays": 0, "resets": 0}

            seen_keys: set[tuple[int, int]] = set()
            for row in snapshot:
                key = (row["user_id"], row["track_id"])
                seen_keys.add(key)
                cur_cnt = max(0, row["play_count"])
                prev = existing.get(key)
                if prev is None:
                    prev_cnt, prev_upd = 0, ""
                else:
                    prev_cnt, prev_upd = prev
                delta = cur_cnt - prev_cnt
                if delta > 0:
                    parsed_upd = parse_music_ts(row["updated_at"])
                    ts_str = format_local_ts(parsed_upd) if parsed_upd else now_str
                    upd_changed = bool(row["updated_at"]) and row["updated_at"] != prev_upd
                    if delta == 1:
                        prec = "exact" if (parsed_upd and (upd_changed or prev is None)) else "window"
                        self._insert_event(conn, row, 1, ts_str, prec, now_str)
                        added_events += 1
                    else:
                        # 多出播放拆为：最新 1 次落在 updated_at（exact），其余 delta-1 归为 window
                        self._insert_event(conn, row, 1, ts_str, "exact" if parsed_upd else "window", now_str)
                        self._insert_event(conn, row, delta - 1, now_str, "window", now_str)
                        added_events += 2
                    added_plays += delta
                    conn.execute(
                        "INSERT INTO baseline(user_id, track_id, play_count, updated_at, first_seen_at) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(user_id, track_id) DO UPDATE SET play_count=excluded.play_count, updated_at=excluded.updated_at",
                        (row["user_id"], row["track_id"], cur_cnt, row["updated_at"], now_str),
                    )
                elif delta < 0:
                    resets += 1
                    conn.execute(
                        "UPDATE baseline SET play_count = ?, updated_at = ? WHERE user_id = ? AND track_id = ?",
                        (cur_cnt, row["updated_at"], row["user_id"], row["track_id"]),
                    )
                elif prev is None and cur_cnt == 0:
                    conn.execute(
                        "INSERT OR IGNORE INTO baseline(user_id, track_id, play_count, updated_at, first_seen_at) VALUES(?,?,?,?,?)",
                        (row["user_id"], row["track_id"], 0, row["updated_at"], now_str),
                    )

            # 已从 play_history 删除的条目同步清理基线，防后续重播 delta 计算错误
            removed = set(existing) - seen_keys
            if removed:
                resets += len(removed)
                conn.executemany("DELETE FROM baseline WHERE user_id = ? AND track_id = ?", list(removed))

            if resets:
                prev_r = int(self._meta(conn, "reset_count", "0") or 0)
                self._set_meta(conn, "reset_count", str(prev_r + resets))
            self._set_meta(conn, "last_collected_at", now_str)
            conn.commit()
        return {"ok": True, "baseline_init": False, "added_events": added_events, "added_plays": added_plays, "resets": resets}

    @staticmethod
    def _insert_event(conn: sqlite3.Connection, row: dict[str, Any], delta: int, played_at: str, precision: str, observed_at: str) -> None:
        conn.execute(
            """INSERT INTO play_event(
                user_id, track_id, track_guid, title, artist_name, album_id, album_name,
                album_cover_guid, track_cover_guid, genre_name, release_year, duration_ms,
                delta, played_at, precision, observed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                row["user_id"], row["track_id"], row["track_guid"], row["title"], row["artist_name"],
                row["album_id"], row["album_name"], row["album_cover_guid"], row["track_cover_guid"],
                row["genre_name"], row["release_year"], row["duration_ms"], delta, played_at, precision, observed_at,
            ),
        )

    def summary(self) -> dict[str, Any]:
        if not self.store_path.is_file():
            return {"initialized": False, "initialized_at": "", "last_collected_at": "", "event_count": 0, "total_plays": 0, "active_days": 0, "reset_count": 0}
        with closing(_open_store(self.store_path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(delta), 0), COUNT(DISTINCT substr(played_at, 1, 10)) FROM play_event"
            ).fetchone()
            return {
                "initialized": self._meta(conn, "initialized") == "1",
                "initialized_at": self._meta(conn, "initialized_at"),
                "last_collected_at": self._meta(conn, "last_collected_at"),
                "event_count": int(row[0] or 0),
                "total_plays": int(row[1] or 0),
                "active_days": int(row[2] or 0),
                "reset_count": int(self._meta(conn, "reset_count", "0") or 0),
            }

    def query_events(self, *, user_id: int | None = None, start_ts: str = "", end_ts: str = "") -> list[dict[str, Any]]:
        if not self.store_path.is_file():
            return []
        clauses, params = [], []
        if user_id is not None and user_id > 0:
            clauses.append("user_id = ?")
            params.append(int(user_id))
        if start_ts:
            clauses.append("played_at >= ?")
            params.append(start_ts)
        if end_ts:
            clauses.append("played_at < ?")
            params.append(end_ts)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with closing(_open_store(self.store_path)) as conn:
            rows = conn.execute(f"SELECT * FROM play_event {where} ORDER BY played_at ASC, id ASC", params).fetchall()
            return [dict(r) for r in rows]

    def available_years(self, *, user_id: int | None = None) -> list[int]:
        if not self.store_path.is_file():
            return []
        where, params = ("WHERE user_id = ?", [int(user_id)]) if (user_id is not None and user_id > 0) else ("", [])
        with closing(_open_store(self.store_path)) as conn:
            rows = conn.execute(f"SELECT DISTINCT CAST(substr(played_at, 1, 4) AS INTEGER) FROM play_event {where} ORDER BY 1 DESC", params).fetchall()
            return [int(r[0]) for r in rows if r[0] and int(r[0]) >= 2000]

    def reset(self) -> None:
        if not self.store_path.is_file():
            return
        with closing(_open_store(self.store_path)) as conn:
            conn.execute("DELETE FROM play_event")
            conn.execute("DELETE FROM baseline")
            conn.execute("DELETE FROM collector_meta")
            conn.commit()
