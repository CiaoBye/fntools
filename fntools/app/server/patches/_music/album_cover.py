"""飞牛音乐专辑本地封面扫描与安全导入（兼容大小写、跳过多专辑共享目录、属主同步与防死锁）。"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from typing import Any, Callable, Iterator

from clients import image_format
from core import fs as _fs, locking, log as _log
from patches._music.common import (
    SAFE_COVER_GUID, atomic_write_image, connect_ro, connect_rw, discover_cover_base_roots,
    ensure_dir_like_parent, is_reg_nofollow, remove_unreferenced_covers, unlink_reg_nofollow,
)

ALBUM_COVER_BASENAMES, ALBUM_COVER_EXTS = ("cover", "folder"), (".jpg", ".jpeg", ".png", ".webp")
_MAX_COVER_BYTES, _DIGEST_CACHE_MAX = 25 * 1024 * 1024, 4096
_SYS_PREFIXES = ("/vol", "/volume", "/usr/local/apps", "/var/apps")
_cache_lock, _import_lock = threading.Lock(), threading.Lock()
_digest_cache: dict[tuple[str, int, int], str] = {}


def discover_album_cover_roots(configured: str | Path | None = None) -> list[Path]:
    """探测多存储卷飞牛音乐专辑封面目录；若 cover/album 尚未创建但父目录 cover/ 存在也纳入候选。"""
    cands = [Path(configured)] if configured else []
    if not configured or any(str(configured).startswith(p) for p in _SYS_PREFIXES):
        cands.extend(base / "album" for base in discover_cover_base_roots())
    roots, seen = [], set()
    for p in cands:
        key = os.path.normpath(str(p))
        if key not in seen and (p.is_dir() or (not p.exists() and p.parent.is_dir())):
            seen.add(key); roots.append(p)
    return roots


def resolve_album_cover_root(service: Any) -> Path | None:
    """从服务的歌手封面目录推导同级 album 目录（父目录 cover/ 存在即可）。"""
    find = getattr(service, "_find_cover_root", None)
    artist_root = find() if callable(find) else None
    if not artist_root: return None
    cand = Path(artist_root).parent / "album"
    return cand if (cand.is_dir() or cand.parent.is_dir()) else None


def _find_existing_album_cover(cover_roots: list[Path], guid: str) -> Path | None:
    if not guid or not SAFE_COVER_GUID.fullmatch(guid): return None
    for root in cover_roots:
        cand = root / guid[:2] / guid
        try:
            if is_reg_nofollow(cand) and os.lstat(cand).st_size >= 24: return cand
        except OSError:
            continue
    return None


def _pick_local_album_cover(directory: str) -> Path | None:
    """不区分大小写查找目录内 cover.* / folder.* 封面文件，拒绝软链。"""
    best: tuple[int, int, str, Path] | None = None
    try:
        with os.scandir(directory) as it:
            for entry in it:
                stem, ext = os.path.splitext(entry.name)
                s_low, e_low = stem.lower(), ext.lower()
                if s_low not in ALBUM_COVER_BASENAMES or e_low not in ALBUM_COVER_EXTS: continue
                try:
                    if not stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode): continue
                except OSError: continue
                rank = (ALBUM_COVER_BASENAMES.index(s_low), ALBUM_COVER_EXTS.index(e_low), entry.name, Path(entry.path))
                if best is None or rank[:3] < best[:3]: best = rank
    except OSError:
        return None
    return best[3] if best else None


def _read_and_digest(path: Path) -> tuple[bytes | None, str]:
    """校验位图并读取字节与 MD5 前 16 位；复用 (path, size, mtime_ns) 缓存减少重复读盘。"""
    try: st = os.lstat(path)
    except OSError: return None, ""
    if not stat.S_ISREG(st.st_mode) or st.st_size < 24 or st.st_size > _MAX_COVER_BYTES: return None, ""
    key = (str(path), st.st_size, st.st_mtime_ns)
    with _cache_lock:
        if cached := _digest_cache.get(key): return None, cached
    data = _fs.read_regular_nofollow(path, max_bytes=_MAX_COVER_BYTES)
    if not data or not image_format.detect_raster_mime(data): return None, ""
    digest = hashlib.md5(data).hexdigest()[:16]
    with _cache_lock:
        if len(_digest_cache) >= _DIGEST_CACHE_MAX: _digest_cache.clear()
        _digest_cache[key] = digest
    return data, digest


def _load_album_dirs(db_path: Path) -> tuple[list[dict[str, Any]], set[str], bool]:
    with closing(connect_ro(db_path, timeout=10.0)) as conn:
        cur = conn.cursor()
        acols = {r[1] for r in cur.execute("PRAGMA table_info(album)").fetchall()}
        tcols = {r[1] for r in cur.execute("PRAGMA table_info(track)").fetchall()}
        active_sql = " AND ".join(f"t.{c} = 0" for c in ("is_audio_file_deleted", "is_admin_deleted") if c in tcols) or "1 = 1"
        rows = cur.execute(
            f"SELECT a.id, a.guid, a.name, a.cover_guid, af.path FROM album a "
            f"JOIN track t ON t.album_id = a.id JOIN audio_file af ON af.id = t.audio_file_id "
            f"WHERE {active_sql} AND af.path IS NOT NULL ORDER BY a.id, af.id"
        ).fetchall()
    albums: dict[int, dict[str, Any]] = {}
    dir_albums: dict[str, set[int]] = {}
    for aid, guid, name, cover_guid, path in rows:
        aid_i = int(aid)
        item = albums.setdefault(aid_i, {"id": aid_i, "guid": guid, "name": str(name or ""), "db_cover_guid": cover_guid, "dirs": []})
        if parent := os.path.dirname(str(path)):
            dir_albums.setdefault(parent, set()).add(aid_i)
            if parent not in item["dirs"]: item["dirs"].append(parent)
    return list(albums.values()), {d for d, aids in dir_albums.items() if len(aids) > 1}, ("updated_at" in acols)


@contextmanager
def _acquire_operations(can_write: Callable[[], bool] | None) -> Iterator[bool]:
    """前台阻塞获取 OPERATIONS；后台短轮询 try_acquire，避免与 disable/stop 互等。"""
    if can_write is None:
        with locking.OPERATIONS: yield True
        return
    deadline, acquired = time.monotonic() + 0.5, False
    while can_write():
        if locking.OPERATIONS.try_acquire(): acquired = True; break
        if time.monotonic() >= deadline: break
        time.sleep(0.05)
    if not acquired: yield False; return
    try: yield bool(can_write())
    finally: locking.OPERATIONS.release()


def _cleanup_uncommitted(entries: list[dict[str, Any]]) -> None:
    for e in entries:
        if e.get("created") and e.get("new_guid") != (e.get("db_cover_guid") or ""):
            unlink_reg_nofollow(e["dest"])


def scan_and_import_album_covers(
    db_path: Path | None, write_lock: Any, *, cover_root: str | Path | None = None,
    force: bool = False, can_write: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """扫描独占专辑目录内的 Cover.*/cover.*/folder.* 并安全导入 album.cover_guid。"""
    if not db_path or not Path(db_path).is_file(): return {"ok": False, "error": "未找到飞牛音乐数据库"}
    if write_lock is None: return {"ok": False, "error": "缺少音乐库写锁"}
    if not (cover_roots := discover_album_cover_roots(cover_root)): return {"ok": False, "error": "未找到飞牛音乐专辑封面目录"}
    if not _import_lock.acquire(blocking=False): return {"ok": False, "busy": True, "error": "专辑封面导入正在进行中，请稍候再试"}
    try: return _scan_and_import_locked(Path(db_path), write_lock, cover_roots, force=force, can_write=can_write)
    finally: _import_lock.release()


def _scan_and_import_locked(
    db_path: Path, write_lock: Any, cover_roots: list[Path], *, force: bool, can_write: Callable[[], bool] | None,
) -> dict[str, Any]:
    target_root = cover_roots[0]
    albums, shared_dirs, has_updated_at = _load_album_dirs(db_path)
    imported, up_to_date, skipped, shared_skipped = [], 0, 0, 0
    shared_samples, conflicts, cas_conflicts, errors, removed_old = [], [], [], [], []
    pending: list[dict[str, Any]] = []
    cancelled = False

    # 阶段 1：全部文件 I/O 在 SQLite 事务外完成，跳过多专辑共享目录并随时响应取消
    for alb in albums:
        if can_write is not None and not can_write(): cancelled = True; break
        own_dirs = [d for d in alb["dirs"] if d not in shared_dirs]
        if not own_dirs:
            if any(_pick_local_album_cover(d) for d in alb["dirs"]):
                shared_skipped += 1
                if len(shared_samples) < 20: shared_samples.append({"id": alb["id"], "name": alb["name"], "dir": alb["dirs"][0]})
            else: skipped += 1
            continue
        if not (cand_files := [pic for d in own_dirs if (pic := _pick_local_album_cover(d))]):
            skipped += 1; continue
        digests: dict[str, tuple[Path, bytes | None]] = {}
        for pic in cand_files:
            raw, dg = _read_and_digest(pic)
            if dg: digests.setdefault(dg, (pic, raw))
        if not digests:
            errors.append({"id": alb["id"], "name": alb["name"], "error": "本地封面无效或不可读"}); continue
        if len(digests) > 1:
            conflicts.append({"id": alb["id"], "name": alb["name"], "files": [str(p) for p, _ in digests.values()]}); continue
        short_md5, (pic_path, raw_bytes) = next(iter(digests.items()))
        new_guid = hashlib.md5(f"album:{alb['id']}:{short_md5}".encode("utf-8")).hexdigest()
        cur_guid = str(alb["db_cover_guid"] or "")
        if not force and cur_guid == new_guid and _find_existing_album_cover(cover_roots, cur_guid):
            up_to_date += 1; continue
        if raw_bytes is None:
            raw_bytes = _fs.read_regular_nofollow(pic_path, max_bytes=_MAX_COVER_BYTES)
            if not raw_bytes or not image_format.detect_raster_mime(raw_bytes):
                errors.append({"id": alb["id"], "name": alb["name"], "error": "重新读取本地封面失败"}); continue
        dest = target_root / new_guid[:2] / new_guid
        existed = dest.exists() or dest.is_symlink()
        try: atomic_write_image(ensure_dir_like_parent(dest.parent) / dest.name, raw_bytes)
        except OSError as exc:
            errors.append({"id": alb["id"], "name": alb["name"], "error": f"写入封面失败：{exc}"}); continue
        pending.append({
            "id": alb["id"], "guid": alb["guid"], "name": alb["name"], "new_guid": new_guid,
            "db_cover_guid": alb["db_cover_guid"], "file": str(pic_path), "dest": dest, "created": not existed,
        })

    if cancelled:
        _cleanup_uncommitted(pending); pending = []

    # 阶段 2：持锁 OPERATIONS -> music_write 分批极短 BEGIN IMMEDIATE 更新，并零引用清理旧封面
    set_sql = "cover_guid = ?, updated_at = CURRENT_TIMESTAMP" if has_updated_at else "cover_guid = ?"
    for start in range(0, len(pending), 50):
        batch = pending[start:start + 50]
        with _acquire_operations(can_write) as got_ops:
            if not got_ops:
                cancelled = True; _cleanup_uncommitted(pending[start:]); break
            with write_lock, closing(connect_rw(db_path, timeout=10.0)) as conn:
                if can_write is not None and not can_write():
                    cancelled = True; _cleanup_uncommitted(pending[start:]); break
                b_imp, b_rep, b_conf = [], set(), []
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for entry in batch:
                        cur = conn.execute(
                            f"UPDATE album SET {set_sql} WHERE id = ? AND guid IS ? AND cover_guid IS ?",
                            (entry["new_guid"], entry["id"], entry["guid"], entry["db_cover_guid"]),
                        )
                        if cur.rowcount == 1:
                            if (old := entry["db_cover_guid"] or "") and old != entry["new_guid"]: b_rep.add(old)
                            b_imp.append({"id": entry["id"], "name": entry["name"], "cover_guid": entry["new_guid"], "file": entry["file"]})
                        else:
                            b_rep.add(entry["new_guid"]); b_conf.append({"id": entry["id"], "name": entry["name"]})
                    conn.execute("COMMIT")
                except sqlite3.Error as exc:
                    if conn.in_transaction: conn.execute("ROLLBACK")
                    _cleanup_uncommitted(pending[start:])
                    return {"ok": False, "error": f"更新专辑封面数据库失败：{exc}"}
                imported.extend(b_imp); cas_conflicts.extend(b_conf)
                if b_rep:
                    removed_old.extend(remove_unreferenced_covers(conn, cover_roots, b_rep, required_table="album", include_thumbs=True))

    if imported:
        _log.info(f"专辑本地封面导入完成：更新 {len(imported)} 张，已是最新 {up_to_date} 张，跳过共享目录 {shared_skipped} 张", tag="music")
        _log.audit("music.album_cover_import", patch="music-artist-cover",
                   detail=f"imported={len(imported)} up_to_date={up_to_date} shared_skipped={shared_skipped} conflicts={len(conflicts) + len(cas_conflicts)}")
    return {
        "ok": True, "imported_count": len(imported), "up_to_date_count": up_to_date, "skipped_count": skipped,
        "shared_dir_skipped_count": shared_skipped, "shared_dirs": shared_samples,
        "conflict_count": len(conflicts) + len(cas_conflicts), "conflicts": conflicts[:50],
        "cas_conflicts": cas_conflicts[:50], "errors": errors[:50], "removed_old_covers": len(removed_old),
        "cancelled": cancelled, "imported": imported[:50],
    }
