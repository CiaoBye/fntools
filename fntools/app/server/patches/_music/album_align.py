"""飞牛音乐专辑艺术家净化（合唱归并）与逐行可逆还原。"""
from __future__ import annotations

from contextlib import closing
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from core import backup as _backup
from patches._music.common import connect_ro

logger = logging.getLogger("FnTools.MusicArtistEnhancer")


def align_journal_status(db_path: Path | None) -> tuple[bool, bool]:
    """返回 (是否有可还原的逐行净化记录, 是否残留旧版全表快照)。"""
    if not db_path:
        return False, False
    try:
        with closing(connect_ro(db_path, timeout=5.0)) as conn:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('_fntools_align_journal', '_fntools_backup_track_artist')")}
    except sqlite3.Error:
        return False, False
    return "_fntools_align_journal" in names, "_fntools_backup_track_artist" in names


def get_album_artist_stats(db_path: Path | None) -> dict:
    """获取专辑艺术家与客串歌手的统计数据。"""
    if not db_path or not db_path.is_file():
        return {
            "total_artists": 0,
            "album_artists_count": 0,
            "guest_artists_count": 0,
            "has_backup": False,
            "guest_artists": [],
        }
    try:
        with closing(connect_ro(db_path, timeout=5.0)) as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM artist")
            total = cur.fetchone()[0]

            cur.execute("""SELECT name FROM sqlite_master WHERE type='table'
                           AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist')
                           LIMIT 1""")
            has_backup = bool(cur.fetchone())

            cur.execute("SELECT COUNT(DISTINCT artist_id) FROM album_artist")
            album_artists_count = cur.fetchone()[0]

            cur.execute("""
                SELECT a.id, a.name, COUNT(ta.track_id) as track_count
                FROM artist a
                LEFT JOIN track_artist ta ON a.id = ta.artist_id
                WHERE a.id NOT IN (SELECT DISTINCT artist_id FROM album_artist)
                GROUP BY a.id, a.name
                ORDER BY track_count DESC, a.name ASC
            """)
            guest_artists = [{"id": r[0], "name": r[1], "track_count": r[2]} for r in cur.fetchall()]

            return {
                "total_artists": total,
                "album_artists_count": album_artists_count,
                "guest_artists_count": len(guest_artists),
                "has_backup": has_backup,
                "guest_artists": guest_artists,
            }
    except Exception as e:
        logger.warning(f"获取专辑艺术家统计异常: {e}")
        return {
            "total_artists": 0,
            "album_artists_count": 0,
            "guest_artists_count": 0,
            "has_backup": False,
            "guest_artists": [],
            "error": str(e),
        }


def db_rows(cur: sqlite3.Cursor, table: str, where: str = "", args: tuple = ()) -> list[dict]:
    cur.execute(f"SELECT * FROM {table} {where} ORDER BY rowid", args)
    return [dict(row) for row in cur.fetchall()]


def insert_db_row(cur: sqlite3.Cursor, table: str, row: dict) -> None:
    names = list(row)
    quoted = ", ".join('"' + name.replace('"', '""') + '"' for name in names)
    placeholders = ", ".join("?" for _ in names)
    cur.execute(f"INSERT INTO {table} ({quoted}) VALUES ({placeholders})",
                tuple(row[name] for name in names))


def record_journal(cur: sqlite3.Cursor, kind: str, key: str, before: Any, after: Any) -> None:
    cur.execute(
        "INSERT INTO _fntools_align_journal (kind, row_key, before_json, after_json)"
        " VALUES (?, ?, ?, ?)",
        (kind, key, json.dumps(before, ensure_ascii=False),
         json.dumps(after, ensure_ascii=False)),
    )


def row_identity(row: dict) -> dict:
    if row.get("guid"):
        return {"id": row["id"], "guid": row["guid"]}
    return dict(row)


def require_identity(cur: sqlite3.Cursor, table: str, identity: dict) -> None:
    rows = db_rows(cur, table, "WHERE id = ?", (identity["id"],))
    if len(rows) != 1 or any(rows[0].get(k) != v for k, v in identity.items()):
        raise ValueError(f"{table} 记录身份已变化，保留待还原记录")


def align_album_artists(db_path: Path | None, write_lock: Any) -> dict:
    """只记录并改动本次涉及的行，之后新增的媒体库数据不属于还原范围。"""
    if not db_path:
        raise RuntimeError("未检测到飞牛音乐数据库")

    with _backup.OPERATIONS, write_lock, closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        conn.execute("BEGIN IMMEDIATE")
        cur.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                       AND name = '_fntools_align_journal' LIMIT 1""")
        if cur.fetchone():
            return {"ok": False, "error": "已有待还原的歌手对齐记录，请先还原后再对齐"}

        cur.execute("""CREATE TABLE _fntools_align_journal (
                       kind TEXT NOT NULL, row_key TEXT NOT NULL,
                       before_json TEXT NOT NULL, after_json TEXT NOT NULL,
                       PRIMARY KEY (kind, row_key))""")

        cur.execute("""
            SELECT a.id, MIN(ta.artist_id)
            FROM album a
            JOIN track t ON t.album_id = a.id
            JOIN track_artist ta ON ta.track_id = t.id
            WHERE a.id NOT IN (SELECT DISTINCT album_id FROM album_artist)
            GROUP BY a.id
            HAVING COUNT(DISTINCT ta.artist_id) = 1
        """)
        fill_rows = [(r[0], r[1]) for r in cur.fetchall()]
        for aid, artist_id in fill_rows:
            cur.execute("SELECT id FROM track WHERE album_id = ? ORDER BY id", (aid,))
            track_ids = [r[0] for r in cur.fetchall()]
            cur.execute(
                "INSERT OR IGNORE INTO album_artist (album_id, artist_id, artist_order) VALUES (?, ?, 0)",
                (aid, artist_id),
            )
            if cur.rowcount:
                added = db_rows(cur, "album_artist",
                                "WHERE album_id = ? AND artist_id = ?",
                                (aid, artist_id))[0]
                record_journal(cur, "album_artist", f"{aid}:{artist_id}",
                               {"track_ids": track_ids,
                                "album_identity": row_identity(
                                    db_rows(cur, "album", "WHERE id = ?", (aid,))[0]),
                                "artist_identity": row_identity(
                                    db_rows(cur, "artist", "WHERE id = ?", (artist_id,))[0]),
                                "track_identities": [row_identity(row) for row in
                                    db_rows(cur, "track", "WHERE album_id = ?", (aid,))]}, added)

        cur.execute("""
            SELECT t.id, a.id
            FROM track t
            JOIN album a ON t.album_id = a.id
            WHERE EXISTS (SELECT 1 FROM album_artist aa WHERE aa.album_id = a.id)
              AND (
                  EXISTS (
                      SELECT 1 FROM track_artist ta
                      WHERE ta.track_id = t.id
                        AND ta.artist_id NOT IN
                            (SELECT aa.artist_id FROM album_artist aa WHERE aa.album_id = a.id)
                  )
                  OR (
                      (SELECT COUNT(*) FROM track_artist ta WHERE ta.track_id = t.id) !=
                      (SELECT COUNT(*) FROM album_artist aa WHERE aa.album_id = a.id)
                  )
              )
        """)
        tracks_to_align = [(r[0], r[1]) for r in cur.fetchall()]
        cur.execute("SELECT album_id, artist_id, artist_order FROM album_artist ORDER BY album_id, artist_order")
        album_artists_map: dict[int, list[tuple[int, int]]] = {}
        for aid, artist_id, order in cur.fetchall():
            album_artists_map.setdefault(aid, []).append((artist_id, order))

        ta_cols = cur.execute("PRAGMA table_info(track_artist)").fetchall()
        ta_names = {row[1] for row in ta_cols}
        required_ta = {"track_id", "artist_id", "artist_order"}
        if not required_ta.issubset(ta_names):
            raise RuntimeError("track_artist 表缺少必要列，已中止净化以防破坏曲目关联")
        extra_required = [
            row[1] for row in ta_cols
            if row[1] not in required_ta and int(row[3] or 0) == 1
            and row[4] is None and int(row[5] or 0) == 0
        ]
        if extra_required:
            raise RuntimeError(
                f"track_artist 表存在未兼容的必填列（{', '.join(extra_required)}），已中止净化"
            )

        aligned_count = 0
        detached_artist_ids: set[int] = set()
        for tid, aid in tracks_to_align:
            target_artists = album_artists_map.get(aid)
            if not target_artists:
                continue
            before = db_rows(cur, "track_artist", "WHERE track_id = ?", (tid,))
            artist_ids = {row["artist_id"] for row in before} | {artist_id for artist_id, _order in target_artists}
            identities = {str(artist_id): row_identity(
                db_rows(cur, "artist", "WHERE id = ?", (artist_id,))[0])
                for artist_id in sorted(artist_ids)}
            track_identity = row_identity(
                db_rows(cur, "track", "WHERE id = ?", (tid,))[0])
            detached_artist_ids.update(row["artist_id"] for row in before)
            cur.execute("DELETE FROM track_artist WHERE track_id = ?", (tid,))
            seen_pairs: set[int] = set()
            expected_pairs: list[tuple[int, int]] = []
            for artist_id, order in target_artists:
                if artist_id in seen_pairs:
                    continue
                seen_pairs.add(artist_id)
                expected_pairs.append((artist_id, order))
                cur.execute(
                    "INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (?, ?, ?)",
                    (tid, artist_id, order),
                )
            after = db_rows(cur, "track_artist", "WHERE track_id = ?", (tid,))
            actual_pairs = [(row["artist_id"], row["artist_order"]) for row in
                            sorted(after, key=lambda r: (r["artist_order"], r["artist_id"]))]
            expected_sorted = sorted(expected_pairs, key=lambda pair: (pair[1], pair[0]))
            if actual_pairs != expected_sorted:
                raise RuntimeError(f"曲目 {tid} 关联写入校验失败，已整笔回滚以防删空关联")
            record_journal(cur, "track_artist", str(tid),
                           {"rows": before, "track_identity": track_identity,
                            "artist_identities": identities}, after)
            aligned_count += 1

        removed_artists = []
        for artist_id in sorted(detached_artist_ids):
            cur.execute("""SELECT id, name FROM artist WHERE id = ?
                           AND id NOT IN (SELECT artist_id FROM album_artist)
                           AND id NOT IN (SELECT artist_id FROM track_artist)""",
                        (artist_id,))
            row = cur.fetchone()
            if row:
                removed_artists.append({"id": row[0], "name": row[1]})
        for item in removed_artists:
            aid = item["id"]
            before = db_rows(cur, "artist", "WHERE id = ?", (aid,))[0]
            record_journal(cur, "artist", str(aid), before, None)
            cur.execute("DELETE FROM artist WHERE id = ?", (aid,))

        cur.execute("SELECT COUNT(*) FROM _fntools_align_journal")
        if cur.fetchone()[0] == 0:
            cur.execute("DROP TABLE _fntools_align_journal")
        conn.commit()
        cur.execute("SELECT COUNT(*) FROM artist")
        return {
            "ok": True,
            "aligned_tracks_count": aligned_count,
            "removed_artists_count": len(removed_artists),
            "removed_artists": removed_artists,
            "total_artists_now": cur.fetchone()[0],
        }


def revert_album_artists(db_path: Path | None, write_lock: Any) -> dict:
    """仅撤销本次对齐记录的行；外部改动冲突时保留日志供人工处理。"""
    if not db_path:
        raise RuntimeError("未检测到飞牛音乐数据库")

    with _backup.OPERATIONS, write_lock, closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("""SELECT name FROM sqlite_master WHERE type='table'
                       AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist')""")
        tables = {r[0] for r in cur.fetchall()}
        if "_fntools_align_journal" not in tables:
            if "_fntools_backup_track_artist" in tables:
                return {
                    "ok": False,
                    "error": "检测到旧版全表快照。它无法区分对齐后新增的数据，已拒绝自动覆盖；请先备份 music.db 并人工核对。",
                }
            return {"ok": False, "error": "未发现待还原的歌手对齐记录"}

        conn.execute("BEGIN IMMEDIATE")
        cur.execute("SELECT kind, row_key, before_json, after_json FROM _fntools_align_journal")
        entries = [(r["kind"], r["row_key"], json.loads(r["before_json"]),
                    json.loads(r["after_json"])) for r in cur.fetchall()]
        restored = 0
        skipped: list[dict[str, str]] = []
        unresolved_artists: set[int] = set()
        original_artists = {int(key): row_identity(before)
                            for kind, key, before, _after in entries if kind == "artist"}
        for kind in ("artist", "track_artist", "album_artist"):
            for entry_kind, key, before, after in entries:
                if entry_kind != kind:
                    continue
                cur.execute("SAVEPOINT fntools_revert_row")
                try:
                    if kind == "artist":
                        current = db_rows(cur, "artist", "WHERE id = ?", (int(key),))
                        if not current:
                            insert_db_row(cur, "artist", before)
                        elif current != [before]:
                            raise ValueError("歌手 ID 已由其他数据占用")
                    elif kind == "track_artist":
                        if isinstance(before, dict):
                            require_identity(cur, "track", before["track_identity"])
                            artist_identities = before["artist_identities"]
                            for identity in artist_identities.values():
                                require_identity(cur, "artist", identity)
                            before = before["rows"]
                        else:
                            artist_identities = {}
                        for row in before:
                            artist_id = row["artist_id"]
                            if artist_id in unresolved_artists:
                                raise ValueError("关联歌手还原尚未完成")
                            identity = artist_identities.get(str(artist_id)) or original_artists.get(artist_id)
                            if identity:
                                require_identity(cur, "artist", identity)
                        cur.execute("SELECT 1 FROM track WHERE id = ?", (int(key),))
                        if not cur.fetchone():
                            raise ValueError("曲目已被删除")
                        current = db_rows(cur, "track_artist", "WHERE track_id = ?", (int(key),))
                        if current == after:
                            cur.execute("DELETE FROM track_artist WHERE track_id = ?", (int(key),))
                            for row in before:
                                insert_db_row(cur, "track_artist", row)
                        elif current != before:
                            raise ValueError("曲目歌手关联在对齐后又被修改")
                    else:
                        album_id, artist_id = (int(part) for part in key.split(":"))
                        current = db_rows(cur, "album_artist",
                                          "WHERE album_id = ? AND artist_id = ?",
                                          (album_id, artist_id))
                        if current == [after]:
                            if "album_identity" in before:
                                require_identity(cur, "album", before["album_identity"])
                                require_identity(cur, "artist", before["artist_identity"])
                                for identity in before["track_identities"]:
                                    require_identity(cur, "track", identity)
                            cur.execute("SELECT id FROM track WHERE album_id = ? ORDER BY id",
                                        (album_id,))
                            track_ids = [r[0] for r in cur.fetchall()]
                            if track_ids != before["track_ids"]:
                                raise ValueError("专辑在对齐后新增或删除了曲目")
                            if track_ids:
                                placeholders = ",".join("?" for _ in track_ids)
                                cur.execute(
                                    "SELECT 1 FROM _fntools_align_journal "
                                    "WHERE kind = 'track_artist' AND row_key IN ("
                                    + placeholders + ") LIMIT 1",
                                    tuple(str(tid) for tid in track_ids),
                                )
                                if cur.fetchone():
                                    raise ValueError("关联曲目的歌手还原尚未完成")
                            cur.execute("DELETE FROM album_artist WHERE album_id = ? AND artist_id = ?",
                                        (album_id, artist_id))
                        elif current:
                            raise ValueError("专辑艺术家关联在对齐后又被修改")

                    cur.execute("DELETE FROM _fntools_align_journal WHERE kind = ? AND row_key = ?",
                                (kind, key))
                    cur.execute("RELEASE SAVEPOINT fntools_revert_row")
                    restored += 1
                except (ValueError, sqlite3.Error) as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT fntools_revert_row")
                    cur.execute("RELEASE SAVEPOINT fntools_revert_row")
                    if kind == "artist":
                        unresolved_artists.add(int(key))
                    skipped.append({"kind": kind, "id": key, "reason": str(exc)})

        cur.execute("SELECT COUNT(*) FROM _fntools_align_journal")
        pending = cur.fetchone()[0]
        if pending == 0:
            cur.execute("DROP TABLE _fntools_align_journal")
        conn.commit()
        cur.execute("SELECT COUNT(*) FROM artist")
        return {
            "ok": pending == 0,
            "message": "歌手对齐已还原" if pending == 0 else "部分条目有后续改动，已保留待还原记录",
            "restored_count": restored,
            "pending_count": pending,
            "skipped": skipped,
            "total_artists_now": cur.fetchone()[0],
        }
