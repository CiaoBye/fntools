"""飞牛音乐专辑艺术家净化（持续增量归并）与语义安全可逆还原。"""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from core import backup as _backup
from patches._music.common import connect_ro, connect_rw

logger = logging.getLogger("FnTools.MusicArtistEnhancer")
_EXPLICIT_COLLAB_RE = re.compile(r"(?:\s*[\(（\[])?\s*(?:(?<![A-Za-z0-9_])(?:feat|ft)\.(?=\s|[^.\s]|$)|(?<![A-Za-z0-9_])(?:featuring|feat|ft|with)(?![A-Za-z0-9_])(?=\s|$))", re.IGNORECASE)
_SYMBOL_SEP_RE = re.compile(r"\s*([,，、&＆×])\s*")
_LEADING_THE_RE = re.compile(r"^the\b", re.IGNORECASE)
_BAND_SUFFIX_RE = re.compile(r"^(?:the|his|her|their)\b|\b(?:band|orchestra|quartet|trio|choir|ensemble|group|project|collective|experience|crew|boys|girls|brothers|sisters|sons|singers|players|all[\s-]?stars)\b$", re.IGNORECASE)


def align_journal_status(db_path: Path | None) -> tuple[bool, bool]:
    if not db_path:
        return False, False
    with closing(connect_ro(db_path, timeout=5.0)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist')")}
    return "_fntools_align_journal" in names, "_fntools_backup_track_artist" in names


def _ta_pairs(rows: list[dict] | None) -> list[tuple[int, int]]:
    return sorted((int(r["artist_id"]), int(r.get("artist_order") or 0)) for r in (rows or ()) if "artist_id" in r)


def _aa_pairs(rows: list[dict] | None) -> list[tuple[int, int, int]]:
    return sorted((int(r["album_id"]), int(r["artist_id"]), int(r.get("artist_order") or 0)) for r in (rows or ()) if "album_id" in r and "artist_id" in r)


def _table_columns(cur: sqlite3.Cursor, table: str) -> dict[str, dict[str, Any]]:
    return {r[1]: {"type": str(r[2] or "").upper(), "notnull": int(r[3] or 0), "default": r[4], "pk": int(r[5] or 0)}
            for r in cur.execute(f"PRAGMA table_info({table})").fetchall()}


def _check_assoc_table_schema(cur: sqlite3.Cursor, table: str, id_col: str) -> None:
    cols = cur.execute(f"PRAGMA table_info({table})").fetchall()
    required = {id_col, "artist_id", "artist_order"}
    if not required.issubset({r[1] for r in cols}):
        raise RuntimeError(f"{table} 表缺少必要列，已中止净化以防破坏关联")
    if extra := [r[1] for r in cols if r[1] not in required and int(r[3] or 0) == 1 and r[4] is None and int(r[5] or 0) == 0]:
        raise RuntimeError(f"{table} 表存在未兼容的必填列（{', '.join(extra)}），已中止净化")


def _extract_combo_primary(raw: str, primary_by_name: dict[str, tuple[int, str]]) -> tuple[int, str] | None:
    if (m := _EXPLICIT_COLLAB_RE.search(raw)) and m.start() > 0 and raw[m.end():].strip(" )）】]"):
        head = raw[:m.start()].strip()
        if hit := primary_by_name.get(head.lower()): return hit
        raw = head
    tokens = _SYMBOL_SEP_RE.split(raw)
    if len(tokens) < 3: return None
    parts, seps = [tokens[i].strip() for i in range(0, len(tokens), 2)], [tokens[i] for i in range(1, len(tokens), 2)]
    if any(not p for p in parts) or (len(parts[0]) == 1 and parts[0].isascii()): return None
    if len(parts) == 2:
        sep, tail = seps[0], parts[1]
        if (sep in ("&", "＆") and _BAND_SUFFIX_RE.search(tail)) or (sep in (",", "，") and _LEADING_THE_RE.match(tail) and tail.lower() not in primary_by_name):
            return None
    return primary_by_name.get(parts[0].lower())


def _combo_artist_entries(cur: sqlite3.Cursor) -> list[dict[str, Any]]:
    rows = cur.execute("SELECT a.id, a.name, COUNT(DISTINCT aa.album_id) FROM artist a JOIN album_artist aa ON aa.artist_id = a.id JOIN album al ON al.id = aa.album_id GROUP BY a.id, a.name").fetchall()
    canonical: dict[str, tuple[int, int, str]] = {}
    for aid, name, cnt in rows:
        raw, key = (s := str(name or "").strip()), s.lower()
        if key and ((prev := canonical.get(key)) is None or (int(cnt), -int(aid)) > (prev[0], -prev[1])):
            canonical[key] = (int(cnt), int(aid), raw)
    primary_by_name = {k: (v[1], v[2]) for k, v in canonical.items()}
    entries = [{"id": int(aid), "name": raw, "target_id": target[0], "target_name": target[1], "album_count": int(cnt)}
               for aid, name, cnt in rows if (raw := str(name or "").strip()) and (target := _extract_combo_primary(raw, primary_by_name)) and target[0] != int(aid)]
    return sorted(entries, key=lambda e: (-e["album_count"], e["name"].lower(), e["id"]))


def _pending_tracks_count(cur: sqlite3.Cursor) -> int:
    return int(cur.execute("""
        SELECT COUNT(*) FROM track t JOIN album a ON t.album_id = a.id
        WHERE EXISTS (SELECT 1 FROM album_artist aa WHERE aa.album_id = a.id) AND (
            EXISTS (SELECT 1 FROM track_artist ta WHERE ta.track_id = t.id AND ta.artist_id NOT IN (SELECT aa.artist_id FROM album_artist aa WHERE aa.album_id = a.id))
            OR (SELECT COUNT(*) FROM track_artist ta WHERE ta.track_id = t.id) != (SELECT COUNT(*) FROM album_artist aa WHERE aa.album_id = a.id)
        )""").fetchone()[0])


def _inferable_single_artist_albums(cur: sqlite3.Cursor) -> int:
    return int(cur.execute("""
        SELECT COUNT(*) FROM (
            SELECT a.id FROM album a JOIN track t ON t.album_id = a.id
            JOIN track_artist ta ON ta.track_id = t.id
            WHERE a.id NOT IN (SELECT DISTINCT album_id FROM album_artist)
            GROUP BY a.id HAVING COUNT(DISTINCT ta.artist_id) = 1
        )""").fetchone()[0])


def needs_align(db_path: Path | None, *, fold_combo: bool = False) -> bool:
    if not db_path or not db_path.is_file(): return False
    try:
        with closing(connect_ro(db_path, timeout=5.0)) as conn:
            cur = conn.cursor()
            return _pending_tracks_count(cur) > 0 or _inferable_single_artist_albums(cur) > 0 or (bool(fold_combo) and bool(_combo_artist_entries(cur)))
    except sqlite3.Error:
        return False


def get_album_artist_stats(db_path: Path | None) -> dict:
    empty = {"total_artists": 0, "album_artists_count": 0, "guest_artists_count": 0,
             "combo_artists_count": 0, "combo_artists": [], "pending_tracks_count": 0, "has_backup": False, "guest_artists": []}
    if not db_path or not db_path.is_file():
        return empty
    try:
        with closing(connect_ro(db_path, timeout=5.0)) as conn:
            cur = conn.cursor()
            total = cur.execute("SELECT COUNT(*) FROM artist").fetchone()[0]
            has_backup = bool(cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist') LIMIT 1").fetchone())
            album_cnt = cur.execute("SELECT COUNT(DISTINCT artist_id) FROM album_artist").fetchone()[0]
            pending_tracks = _pending_tracks_count(cur)
            combos = _combo_artist_entries(cur)
            guests = [{"id": r[0], "name": r[1], "track_count": r[2]} for r in cur.execute("""
                SELECT a.id, a.name, COUNT(ta.track_id) as track_count FROM artist a
                LEFT JOIN track_artist ta ON a.id = ta.artist_id
                WHERE a.id NOT IN (SELECT DISTINCT artist_id FROM album_artist)
                GROUP BY a.id, a.name ORDER BY track_count DESC, a.name ASC""").fetchall()]
            return {"total_artists": total, "album_artists_count": album_cnt, "guest_artists_count": len(guests),
                    "combo_artists_count": len(combos), "combo_artists": combos,
                    "pending_tracks_count": pending_tracks, "has_backup": has_backup, "guest_artists": guests}
    except Exception as e:
        logger.warning(f"获取专辑艺术家统计异常: {e}")
        return {**empty, "error": str(e)}


def db_rows(cur: sqlite3.Cursor, table: str, where: str = "", args: tuple = ()) -> list[dict]:
    cur.execute(f"SELECT * FROM {table} {where} ORDER BY rowid", args)
    return [dict(row) for row in cur.fetchall()]


def insert_db_row(cur: sqlite3.Cursor, table: str, row: dict, *, omit_cols: set[str] | None = None) -> None:
    cols_info = _table_columns(cur, table)
    skip = set(omit_cols or ())
    names = [n for n in row if n in cols_info and n not in skip]
    quoted = ", ".join('"' + n.replace('"', '""') + '"' for n in names)
    cur.execute(f"INSERT INTO {table} ({quoted}) VALUES ({', '.join('?' for _ in names)})", tuple(row[n] for n in names))


def _insert_assoc_row(cur: sqlite3.Cursor, table: str, row: dict) -> None:
    cols = _table_columns(cur, table)
    omit = {c for c in ("created_at", "updated_at") if c in cols and cols[c]["default"] is not None}
    if "id" in cols and cols["id"]["pk"] == 1:
        omit.add("id")
    insert_db_row(cur, table, row, omit_cols=omit)


def record_journal(cur: sqlite3.Cursor, kind: str, key: str, before: Any, after: Any) -> None:
    existing = cur.execute("SELECT before_json FROM _fntools_align_journal WHERE kind = ? AND row_key = ?", (kind, key)).fetchone()
    if existing is None:
        cur.execute("INSERT INTO _fntools_align_journal (kind, row_key, before_json, after_json) VALUES (?, ?, ?, ?)",
                    (kind, key, json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False)))
        return
    merged_before = json.loads(existing[0])
    if kind in ("track_artist", "album_artist_fold") and isinstance(merged_before, dict) and isinstance(before, dict):
        identities = dict(merged_before.get("artist_identities") or {})
        for ak, av in (before.get("artist_identities") or {}).items():
            identities.setdefault(ak, av)
        merged_before["artist_identities"] = identities
    cur.execute("UPDATE _fntools_align_journal SET before_json = ?, after_json = ? WHERE kind = ? AND row_key = ?",
                (json.dumps(merged_before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), kind, key))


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


def align_album_artists(db_path: Path | None, write_lock: Any, *, incremental: bool = True,
                        can_write: Any = None, fold_combo: bool = False) -> dict:
    if not db_path:
        raise RuntimeError("未检测到飞牛音乐数据库")
    with _backup.OPERATIONS, write_lock:
        if can_write is not None and not can_write():
            return {"ok": False, "cancelled": True, "error": "歌手列表净化已停用"}
        with _write_transaction(db_path) as cur:
            return _align_album_artists_tx(cur, incremental=incremental, fold_combo=fold_combo)


def _fold_combo_album_artists(cur: sqlite3.Cursor, detached_ids: set[int]) -> int:
    fold_map = {e["id"]: e["target_id"] for e in _combo_artist_entries(cur)}
    if not fold_map: return 0
    _check_assoc_table_schema(cur, "album_artist", "album_id")
    placeholders = ",".join("?" for _ in fold_map)
    album_ids = [r[0] for r in cur.execute(f"SELECT DISTINCT aa.album_id FROM album_artist aa JOIN album al ON al.id = aa.album_id WHERE aa.artist_id IN ({placeholders}) ORDER BY aa.album_id", tuple(sorted(fold_map))).fetchall()]
    folded = 0
    for aid in album_ids:
        if not (album_rows := db_rows(cur, "album", "WHERE id = ?", (aid,))): continue
        before, merged, replaced_ids = db_rows(cur, "album_artist", "WHERE album_id = ?", (aid,)), {}, set()
        for row in before:
            orig_id, ord_val = int(row["artist_id"]), int(row.get("artist_order") or 0)
            tgt_id = fold_map.get(orig_id, orig_id)
            if tgt_id not in merged or ord_val < merged[tgt_id]: merged[tgt_id] = ord_val
            if tgt_id != orig_id: replaced_ids.add(orig_id)
        expected_pairs = sorted(merged.items(), key=lambda p: (p[1], p[0]))
        expected_sorted = sorted(expected_pairs)
        if _ta_pairs(before) == expected_sorted: continue
        artist_rows = {x: db_rows(cur, "artist", "WHERE id = ?", (x,)) for x in sorted({int(r["artist_id"]) for r in before} | {x for x, _ in expected_pairs})}
        if any(not v for v in artist_rows.values()):
            logger.warning(f"跳过含异常歌手引用的专辑 {aid} 合体折叠")
            continue
        identities = {str(x): row_identity(v[0]) for x, v in artist_rows.items()}
        detached_ids.update(replaced_ids)
        cur.execute("DELETE FROM album_artist WHERE album_id = ?", (aid,))
        for artist_id, order in expected_pairs:
            cur.execute("INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES (?, ?, ?)", (aid, artist_id, order))
        after = db_rows(cur, "album_artist", "WHERE album_id = ?", (aid,))
        if _ta_pairs(after) != expected_sorted:
            raise RuntimeError(f"专辑 {aid} 艺术家折叠写入校验失败，已整笔回滚")
        record_journal(cur, "album_artist_fold", str(aid), {"rows": before, "album_identity": row_identity(album_rows[0]), "artist_identities": identities}, after)
        folded += 1
    return folded


def _align_album_artists_tx(cur: sqlite3.Cursor, *, incremental: bool = True, fold_combo: bool = False) -> dict:
    had_journal = bool(cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name = '_fntools_align_journal' LIMIT 1").fetchone())
    if had_journal and not incremental:
        return {"ok": False, "error": "已有待还原的歌手对齐记录，请先还原后再对齐"}
    cur.execute("CREATE TABLE IF NOT EXISTS _fntools_align_journal (kind TEXT NOT NULL, row_key TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL, PRIMARY KEY (kind, row_key))")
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

    aligned_count, detached_ids = 0, set()
    folded_albums = _fold_combo_album_artists(cur, detached_ids) if fold_combo else 0

    tracks_to_align = cur.execute("""
        SELECT t.id, a.id FROM track t JOIN album a ON t.album_id = a.id
        WHERE EXISTS (SELECT 1 FROM album_artist aa WHERE aa.album_id = a.id) AND (
            EXISTS (SELECT 1 FROM track_artist ta WHERE ta.track_id = t.id AND ta.artist_id NOT IN (SELECT aa.artist_id FROM album_artist aa WHERE aa.album_id = a.id))
            OR (SELECT COUNT(*) FROM track_artist ta WHERE ta.track_id = t.id) != (SELECT COUNT(*) FROM album_artist aa WHERE aa.album_id = a.id)
        )""").fetchall()
    album_artists_map: dict[int, list[tuple[int, int]]] = {}
    for aid, artist_id, order in cur.execute("SELECT album_id, artist_id, artist_order FROM album_artist ORDER BY album_id, artist_order").fetchall():
        album_artists_map.setdefault(aid, []).append((artist_id, order))

    _check_assoc_table_schema(cur, "track_artist", "track_id")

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
    if not had_journal and cur.execute("SELECT COUNT(*) FROM _fntools_align_journal").fetchone()[0] == 0:
        cur.execute("DROP TABLE _fntools_align_journal")
    return {"ok": True, "incremental": had_journal, "aligned_tracks_count": aligned_count,
            "folded_albums_count": folded_albums,
            "removed_artists_count": len(removed_artists), "removed_artists": removed_artists,
            "total_artists_now": cur.execute("SELECT COUNT(*) FROM artist").fetchone()[0]}


def _artist_same_entity(current: dict, before: dict) -> bool:
    if before.get("guid"):
        return current.get("id") == before.get("id") and current.get("guid") == before.get("guid")
    return current.get("id") == before.get("id") and current.get("name") == before.get("name")


def _revert_assoc_rows(cur: sqlite3.Cursor, table: str, id_col: str, obj_id: int, before_rows: list[dict],
                       after_rows: list[dict], artist_identities: dict, orig_artists: dict,
                       unresolved: set[int], conflict_msg: str) -> None:
    current = db_rows(cur, table, f"WHERE {id_col} = ?", (obj_id,))
    cur_pairs, after_pairs, before_pairs = _ta_pairs(current), _ta_pairs(after_rows), _ta_pairs(before_rows)
    if cur_pairs == before_pairs:
        return
    if cur_pairs != after_pairs:
        raise ValueError(conflict_msg)
    for row in before_rows:
        aid = row["artist_id"]
        if aid in unresolved:
            raise ValueError("关联歌手还原尚未完成")
        if identity := (artist_identities.get(str(aid)) or orig_artists.get(aid)):
            require_identity(cur, "artist", identity)
        elif not cur.execute("SELECT 1 FROM artist WHERE id = ?", (aid,)).fetchone():
            raise ValueError(f"关联歌手 {aid} 已不存在")
    cur.execute(f"DELETE FROM {table} WHERE {id_col} = ?", (obj_id,))
    for row in before_rows:
        _insert_assoc_row(cur, table, row)


def revert_album_artists(db_path: Path | None, write_lock: Any, *, force: bool = False) -> dict:
    if not db_path:
        raise RuntimeError("未检测到飞牛音乐数据库")
    with _backup.OPERATIONS, write_lock, _write_transaction(db_path) as cur:
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist')").fetchall()}
        if "_fntools_align_journal" not in tables:
            if "_fntools_backup_track_artist" in tables and not force:
                return {"ok": False, "can_force": True, "error": "检测到旧版全表快照。它无法区分对齐后新增的数据，已拒绝自动覆盖；可备份 music.db 后强制关闭。"}
            return {"ok": True, "message": "没有待还原的净化记录", "restored_count": 0, "obsolete_count": 0,
                    "abandoned_count": 0, "pending_count": 0, "skipped": [],
                    "total_artists_now": cur.execute("SELECT COUNT(*) FROM artist").fetchone()[0]}
        entries = [(r["kind"], r["row_key"], json.loads(r["before_json"]), json.loads(r["after_json"]))
                   for r in cur.execute("SELECT kind, row_key, before_json, after_json FROM _fntools_align_journal").fetchall()]
        restored, obsolete, skipped, unresolved = 0, 0, [], set()
        orig_artists = {int(k): row_identity(b) for kind, k, b, _ in entries if kind == "artist"}
        for kind in ("artist", "track_artist", "album_artist_fold", "album_artist"):
            for entry_kind, key, before, after in entries:
                if entry_kind != kind:
                    continue
                cur.execute("SAVEPOINT fntools_revert_row")
                try:
                    if kind == "artist":
                        current = db_rows(cur, "artist", "WHERE id = ?", (int(key),))
                        if not current:
                            insert_db_row(cur, "artist", before)
                        elif not _artist_same_entity(current[0], before):
                            raise ValueError("歌手 ID 已由其他数据占用")
                    elif kind in ("track_artist", "album_artist_fold"):
                        is_track = kind == "track_artist"
                        obj_table, id_col = ("track", "track_id") if is_track else ("album", "album_id")
                        obj_id = int(key)
                        if not cur.execute(f"SELECT 1 FROM {obj_table} WHERE id = ?", (obj_id,)).fetchone():
                            obsolete += 1
                            cur.execute("DELETE FROM _fntools_align_journal WHERE kind = ? AND row_key = ?", (kind, key))
                            cur.execute("RELEASE SAVEPOINT fntools_revert_row")
                            continue
                        if isinstance(before, dict):
                            require_identity(cur, obj_table, before[f"{obj_table}_identity"])
                            artist_identities, before_rows = before.get("artist_identities") or {}, before["rows"]
                        else:
                            artist_identities, before_rows = {}, before
                        _revert_assoc_rows(
                            cur, "track_artist" if is_track else "album_artist", id_col, obj_id, before_rows, after,
                            artist_identities, orig_artists, unresolved,
                            "曲目歌手关联在对齐后又被修改" if is_track else "专辑艺术家关联在折叠后又被修改",
                        )
                    else:
                        album_id, artist_id = (int(p) for p in key.split(":"))
                        if not cur.execute("SELECT 1 FROM album WHERE id = ?", (album_id,)).fetchone():
                            obsolete += 1
                            cur.execute("DELETE FROM _fntools_align_journal WHERE kind = ? AND row_key = ?", (kind, key))
                            cur.execute("RELEASE SAVEPOINT fntools_revert_row")
                            continue
                        if cur.execute("SELECT 1 FROM _fntools_align_journal WHERE kind = 'album_artist_fold' AND row_key = ? LIMIT 1", (str(album_id),)).fetchone():
                            raise ValueError("关联专辑的合体歌手还原尚未完成")
                        current = db_rows(cur, "album_artist", "WHERE album_id = ? AND artist_id = ?", (album_id, artist_id))
                        if not current:
                            pass
                        elif _aa_pairs(current) == _aa_pairs([after]):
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
                        else:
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
        abandoned = 0
        if pending > 0 and force:
            abandoned = pending
            cur.execute("DROP TABLE _fntools_align_journal")
            pending = 0
        elif pending == 0:
            cur.execute("DROP TABLE _fntools_align_journal")
        msg = ("歌手对齐已还原" if pending == 0 and abandoned == 0
               else f"已还原 {restored} 项，并放弃 {abandoned} 项冲突记录（保留当前曲库状态）" if abandoned
               else f"有 {pending} 项在净化后被外部修改，已保留待还原记录")
        return {"ok": pending == 0, "can_force": pending > 0, "message": msg,
                "restored_count": restored, "obsolete_count": obsolete, "abandoned_count": abandoned,
                "pending_count": pending, "skipped": skipped[:25],
                "total_artists_now": cur.execute("SELECT COUNT(*) FROM artist").fetchone()[0]}
