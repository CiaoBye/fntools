"""飞牛音乐专辑艺术家净化（合唱归并）与逐行可逆还原。"""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from core import backup as _backup
from patches._music.common import connect_ro, connect_rw

logger = logging.getLogger("FnTools.MusicArtistEnhancer")


def align_journal_status(db_path: Path | None) -> tuple[bool, bool]:
    if not db_path:
        return False, False
    with closing(connect_ro(db_path, timeout=5.0)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist')")}
    return "_fntools_align_journal" in names, "_fntools_backup_track_artist" in names


def get_album_artist_stats(db_path: Path | None) -> dict:
    empty = {"total_artists": 0, "album_artists_count": 0, "guest_artists_count": 0, "has_backup": False, "guest_artists": []}
    if not db_path or not db_path.is_file():
        return empty
    try:
        with closing(connect_ro(db_path, timeout=5.0)) as conn:
            cur = conn.cursor()
            total = cur.execute("SELECT COUNT(*) FROM artist").fetchone()[0]
            has_backup = bool(cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist') LIMIT 1").fetchone())
            album_cnt = cur.execute("SELECT COUNT(DISTINCT artist_id) FROM album_artist").fetchone()[0]
            guests = [{"id": r[0], "name": r[1], "track_count": r[2]} for r in cur.execute("""
                SELECT a.id, a.name, COUNT(ta.track_id) as track_count FROM artist a
                LEFT JOIN track_artist ta ON a.id = ta.artist_id
                WHERE a.id NOT IN (SELECT DISTINCT artist_id FROM album_artist)
                GROUP BY a.id, a.name ORDER BY track_count DESC, a.name ASC""").fetchall()]
            return {"total_artists": total, "album_artists_count": album_cnt, "guest_artists_count": len(guests), "has_backup": has_backup, "guest_artists": guests}
    except Exception as e:
        logger.warning(f"获取专辑艺术家统计异常: {e}")
        return {**empty, "error": str(e)}


def db_rows(cur: sqlite3.Cursor, table: str, where: str = "", args: tuple = ()) -> list[dict]:
    cur.execute(f"SELECT * FROM {table} {where} ORDER BY rowid", args)
    return [dict(row) for row in cur.fetchall()]


def insert_db_row(cur: sqlite3.Cursor, table: str, row: dict) -> None:
    names = list(row)
    quoted = ", ".join('"' + n.replace('"', '""') + '"' for n in names)
    cur.execute(f"INSERT INTO {table} ({quoted}) VALUES ({', '.join('?' for _ in names)})", tuple(row[n] for n in names))


def record_journal(cur: sqlite3.Cursor, kind: str, key: str, before: Any, after: Any) -> None:
    cur.execute("INSERT INTO _fntools_align_journal (kind, row_key, before_json, after_json) VALUES (?, ?, ?, ?)",
                (kind, key, json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False)))


def row_identity(row: dict) -> dict:
    return {"id": row["id"], "guid": row["guid"]} if row.get("guid") else dict(row)


def require_identity(cur: sqlite3.Cursor, table: str, identity: dict) -> None:
    rows = db_rows(cur, table, "WHERE id = ?", (identity["id"],))
    if len(rows) != 1 or any(rows[0].get(k) != v for k, v in identity.items()):
        raise ValueError(f"{table} 记录身份已变化，保留待还原记录")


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


def align_album_artists(db_path: Path | None, write_lock: Any) -> dict:
    if not db_path:
        raise RuntimeError("未检测到飞牛音乐数据库")
    with _backup.OPERATIONS, write_lock, _write_transaction(db_path) as cur:
        if cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name = '_fntools_align_journal' LIMIT 1").fetchone():
            return {"ok": False, "error": "已有待还原的歌手对齐记录，请先还原后再对齐"}
        cur.execute("CREATE TABLE _fntools_align_journal (kind TEXT NOT NULL, row_key TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL, PRIMARY KEY (kind, row_key))")
        for aid, artist_id in cur.execute("""
            SELECT a.id, MIN(ta.artist_id) FROM album a JOIN track t ON t.album_id = a.id
            JOIN track_artist ta ON ta.track_id = t.id WHERE a.id NOT IN (SELECT DISTINCT album_id FROM album_artist)
            GROUP BY a.id HAVING COUNT(DISTINCT ta.artist_id) = 1""").fetchall():
            track_ids = [r[0] for r in cur.execute("SELECT id FROM track WHERE album_id = ? ORDER BY id", (aid,)).fetchall()]
            cur.execute("INSERT OR IGNORE INTO album_artist (album_id, artist_id, artist_order) VALUES (?, ?, 0)", (aid, artist_id))
            if cur.rowcount:
                added = db_rows(cur, "album_artist", "WHERE album_id = ? AND artist_id = ?", (aid, artist_id))[0]
                record_journal(cur, "album_artist", f"{aid}:{artist_id}", {
                    "track_ids": track_ids, "album_identity": row_identity(db_rows(cur, "album", "WHERE id = ?", (aid,))[0]),
                    "artist_identity": row_identity(db_rows(cur, "artist", "WHERE id = ?", (artist_id,))[0]),
                    "track_identities": [row_identity(r) for r in db_rows(cur, "track", "WHERE album_id = ?", (aid,))],
                }, added)

        tracks_to_align = cur.execute("""
            SELECT t.id, a.id FROM track t JOIN album a ON t.album_id = a.id
            WHERE EXISTS (SELECT 1 FROM album_artist aa WHERE aa.album_id = a.id) AND (
                EXISTS (SELECT 1 FROM track_artist ta WHERE ta.track_id = t.id AND ta.artist_id NOT IN (SELECT aa.artist_id FROM album_artist aa WHERE aa.album_id = a.id))
                OR (SELECT COUNT(*) FROM track_artist ta WHERE ta.track_id = t.id) != (SELECT COUNT(*) FROM album_artist aa WHERE aa.album_id = a.id)
            )""").fetchall()
        album_artists_map: dict[int, list[tuple[int, int]]] = {}
        for aid, artist_id, order in cur.execute("SELECT album_id, artist_id, artist_order FROM album_artist ORDER BY album_id, artist_order").fetchall():
            album_artists_map.setdefault(aid, []).append((artist_id, order))

        ta_cols = cur.execute("PRAGMA table_info(track_artist)").fetchall()
        required_ta = {"track_id", "artist_id", "artist_order"}
        if not required_ta.issubset({r[1] for r in ta_cols}):
            raise RuntimeError("track_artist 表缺少必要列，已中止净化以防破坏曲目关联")
        if extra := [r[1] for r in ta_cols if r[1] not in required_ta and int(r[3] or 0) == 1 and r[4] is None and int(r[5] or 0) == 0]:
            raise RuntimeError(f"track_artist 表存在未兼容的必填列（{', '.join(extra)}），已中止净化")

        aligned_count, detached_ids = 0, set()
        for tid, aid in tracks_to_align:
            if not (target_artists := album_artists_map.get(aid)):
                continue
            before = db_rows(cur, "track_artist", "WHERE track_id = ?", (tid,))
            identities = {str(x): row_identity(db_rows(cur, "artist", "WHERE id = ?", (x,))[0])
                          for x in sorted({r["artist_id"] for r in before} | {x for x, _ in target_artists})}
            track_identity = row_identity(db_rows(cur, "track", "WHERE id = ?", (tid,))[0])
            detached_ids.update(r["artist_id"] for r in before)
            cur.execute("DELETE FROM track_artist WHERE track_id = ?", (tid,))
            seen_pairs, expected_pairs = set(), []
            for artist_id, order in target_artists:
                if artist_id not in seen_pairs:
                    seen_pairs.add(artist_id)
                    expected_pairs.append((artist_id, order))
                    cur.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (?, ?, ?)", (tid, artist_id, order))
            after = db_rows(cur, "track_artist", "WHERE track_id = ?", (tid,))
            if [(r["artist_id"], r["artist_order"]) for r in sorted(after, key=lambda r: (r["artist_order"], r["artist_id"]))] != sorted(expected_pairs, key=lambda p: (p[1], p[0])):
                raise RuntimeError(f"曲目 {tid} 关联写入校验失败，已整笔回滚以防删空关联")
            record_journal(cur, "track_artist", str(tid), {"rows": before, "track_identity": track_identity, "artist_identities": identities}, after)
            aligned_count += 1

        removed_artists = []
        for artist_id in sorted(detached_ids):
            if row := cur.execute("SELECT id, name FROM artist WHERE id = ? AND id NOT IN (SELECT artist_id FROM album_artist) AND id NOT IN (SELECT artist_id FROM track_artist)", (artist_id,)).fetchone():
                removed_artists.append({"id": row[0], "name": row[1]})
        for item in removed_artists:
            record_journal(cur, "artist", str(item["id"]), db_rows(cur, "artist", "WHERE id = ?", (item["id"],))[0], None)
            cur.execute("DELETE FROM artist WHERE id = ?", (item["id"],))
        if cur.execute("SELECT COUNT(*) FROM _fntools_align_journal").fetchone()[0] == 0:
            cur.execute("DROP TABLE _fntools_align_journal")
        return {"ok": True, "aligned_tracks_count": aligned_count, "removed_artists_count": len(removed_artists),
                "removed_artists": removed_artists, "total_artists_now": cur.execute("SELECT COUNT(*) FROM artist").fetchone()[0]}


def revert_album_artists(db_path: Path | None, write_lock: Any) -> dict:
    if not db_path:
        raise RuntimeError("未检测到飞牛音乐数据库")
    with _backup.OPERATIONS, write_lock, _write_transaction(db_path) as cur:
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist')").fetchall()}
        if "_fntools_align_journal" not in tables:
            return {"ok": False, "error": "检测到旧版全表快照。它无法区分对齐后新增的数据，已拒绝自动覆盖；请先备份 music.db 并人工核对。"
                    if "_fntools_backup_track_artist" in tables else "未发现待还原的歌手对齐记录"}
        entries = [(r["kind"], r["row_key"], json.loads(r["before_json"]), json.loads(r["after_json"]))
                   for r in cur.execute("SELECT kind, row_key, before_json, after_json FROM _fntools_align_journal").fetchall()]
        restored, skipped, unresolved = 0, [], set()
        orig_artists = {int(k): row_identity(b) for kind, k, b, _ in entries if kind == "artist"}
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
                            aid = row["artist_id"]
                            if aid in unresolved:
                                raise ValueError("关联歌手还原尚未完成")
                            if identity := (artist_identities.get(str(aid)) or orig_artists.get(aid)):
                                require_identity(cur, "artist", identity)
                        if not cur.execute("SELECT 1 FROM track WHERE id = ?", (int(key),)).fetchone():
                            raise ValueError("曲目已被删除")
                        current = db_rows(cur, "track_artist", "WHERE track_id = ?", (int(key),))
                        if current == after:
                            cur.execute("DELETE FROM track_artist WHERE track_id = ?", (int(key),))
                            for row in before:
                                insert_db_row(cur, "track_artist", row)
                        elif current != before:
                            raise ValueError("曲目歌手关联在对齐后又被修改")
                    else:
                        album_id, artist_id = (int(p) for p in key.split(":"))
                        current = db_rows(cur, "album_artist", "WHERE album_id = ? AND artist_id = ?", (album_id, artist_id))
                        if current == [after]:
                            if "album_identity" in before:
                                require_identity(cur, "album", before["album_identity"])
                                require_identity(cur, "artist", before["artist_identity"])
                                for identity in before["track_identities"]:
                                    require_identity(cur, "track", identity)
                            track_ids = [r[0] for r in cur.execute("SELECT id FROM track WHERE album_id = ? ORDER BY id", (album_id,)).fetchall()]
                            if track_ids != before["track_ids"]:
                                raise ValueError("专辑在对齐后新增或删除了曲目")
                            if track_ids and cur.execute(f"SELECT 1 FROM _fntools_align_journal WHERE kind = 'track_artist' AND row_key IN ({','.join('?' for _ in track_ids)}) LIMIT 1", tuple(str(t) for t in track_ids)).fetchone():
                                raise ValueError("关联曲目的歌手还原尚未完成")
                            cur.execute("DELETE FROM album_artist WHERE album_id = ? AND artist_id = ?", (album_id, artist_id))
                        elif current:
                            raise ValueError("专辑艺术家关联在对齐后又被修改")
                    cur.execute("DELETE FROM _fntools_align_journal WHERE kind = ? AND row_key = ?", (kind, key))
                    cur.execute("RELEASE SAVEPOINT fntools_revert_row")
                    restored += 1
                except (ValueError, sqlite3.Error) as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT fntools_revert_row")
                    cur.execute("RELEASE SAVEPOINT fntools_revert_row")
                    if kind == "artist":
                        unresolved.add(int(key))
                    skipped.append({"kind": kind, "id": key, "reason": str(exc)})
        pending = cur.execute("SELECT COUNT(*) FROM _fntools_align_journal").fetchone()[0]
        if pending == 0:
            cur.execute("DROP TABLE _fntools_align_journal")
        return {"ok": pending == 0, "message": "歌手对齐已还原" if pending == 0 else "部分条目有后续改动，已保留待还原记录",
                "restored_count": restored, "pending_count": pending, "skipped": skipped,
                "total_artists_now": cur.execute("SELECT COUNT(*) FROM artist").fetchone()[0]}
