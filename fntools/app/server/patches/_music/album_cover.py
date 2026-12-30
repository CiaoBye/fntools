"""飞牛音乐专辑本地封面扫描与安全导入（兼容 Cover/cover/folder 大小写，内容哈希优先）。"""
from __future__ import annotations

from contextlib import closing
import glob
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
from typing import Any

from clients import image_format
from core import fs as _fs, locking, log as _log
from patches._music.common import connect_ro, connect_rw

ALBUM_COVER_BASENAMES = ("cover", "folder")
ALBUM_COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_MAX_COVER_BYTES = 25 * 1024 * 1024
_DIGEST_CACHE_MAX = 4096
_cache_lock = threading.Lock()
_digest_cache: dict[tuple[str, int, int], str] = {}


def discover_album_cover_roots(configured: str | Path | None = None) -> list[Path]:
    """探测多存储卷飞牛音乐专辑封面目录（不得硬编码 /vol1）。"""
    cands = [
        configured,
        *sorted(glob.glob("/vol*/@appmeta/trim.music/cover/album")),
        *sorted(glob.glob("/volume*/@appmeta/trim.music/cover/album")),
        "/usr/local/apps/@appdata/trim.music/cover/album",
        "/var/apps/trim.music/cover/album",
    ]
    roots, seen = [], set()
    for raw in cands:
        if not raw:
            continue
        p = Path(raw)
        key = str(p)
        if key not in seen and p.is_dir():
            seen.add(key)
            roots.append(p)
    return roots


def _find_existing_album_cover(cover_roots: list[Path], guid: str) -> Path | None:
    if not guid or len(guid) < 3 or "/" in guid or "\\" in guid or ".." in guid:
        return None
    for root in cover_roots:
        cand = root / guid[:2] / guid
        if cand.is_file() and not cand.is_symlink():
            return cand
    return None


def _pick_local_album_cover(directory: str) -> Path | None:
    """不区分大小写查找目录内 cover.* / folder.* 封面文件，拒绝软链。"""
    best: tuple[int, int, str, Path] | None = None
    try:
        with os.scandir(directory) as it:
            for entry in it:
                stem, ext = os.path.splitext(entry.name)
                s_low, e_low = stem.lower(), ext.lower()
                if s_low not in ALBUM_COVER_BASENAMES or e_low not in ALBUM_COVER_EXTS:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                rank = (ALBUM_COVER_BASENAMES.index(s_low), ALBUM_COVER_EXTS.index(e_low), entry.name, Path(entry.path))
                if best is None or rank[:3] < best[:3]:
                    best = rank
    except OSError:
        return None
    return best[3] if best else None


def _read_and_digest(path: Path) -> tuple[bytes | None, str]:
    """校验位图并读取字节与 MD5 前 16 位；复用 (path, size, mtime_ns) 缓存减少重复读盘。"""
    try:
        st = os.lstat(path)
    except OSError:
        return None, ""
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _MAX_COVER_BYTES:
        return None, ""
    key = (str(path), st.st_size, st.st_mtime_ns)
    with _cache_lock:
        cached = _digest_cache.get(key)
    if cached:
        return None, cached
    data = _fs.read_regular_nofollow(path, max_bytes=_MAX_COVER_BYTES)
    if not data or not image_format.detect_raster_mime(data):
        return None, ""
    digest = hashlib.md5(data).hexdigest()[:16]
    with _cache_lock:
        if len(_digest_cache) >= _DIGEST_CACHE_MAX:
            _digest_cache.clear()
        _digest_cache[key] = digest
    return data, digest


def _atomic_write_cover(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o755)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".fntools-acov-", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
        _fs.fsync_dir(target.parent)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_album_cover_root(service: Any) -> Path | None:
    """从服务的歌手封面目录推导同级 album 目录（仅作多卷探测首选 hint）。"""
    find = getattr(service, "_find_cover_root", None)
    if not callable(find):
        return None
    artist_root = find()
    if not artist_root:
        return None
    cand = Path(artist_root).parent / "album"
    return cand if cand.is_dir() else None


def _load_album_dirs(db_path: Path) -> tuple[list[dict[str, Any]], bool]:
    with closing(connect_ro(db_path, timeout=10.0)) as conn:
        cur = conn.cursor()
        acols = {r[1] for r in cur.execute("PRAGMA table_info(album)").fetchall()}
        tcols = {r[1] for r in cur.execute("PRAGMA table_info(track)").fetchall()}
        active_parts = []
        if "is_audio_file_deleted" in tcols:
            active_parts.append("t.is_audio_file_deleted = 0")
        if "is_admin_deleted" in tcols:
            active_parts.append("t.is_admin_deleted = 0")
        active_sql = " AND ".join(active_parts) if active_parts else "1 = 1"
        rows = cur.execute(
            f"""SELECT a.id, a.guid, a.name, a.cover_guid, af.path
                FROM album a
                JOIN track t ON t.album_id = a.id
                JOIN audio_file af ON af.id = t.audio_file_id
                WHERE {active_sql} AND af.path IS NOT NULL
                ORDER BY a.id, af.id"""
        ).fetchall()
    albums: dict[int, dict[str, Any]] = {}
    for aid, guid, name, cover_guid, path in rows:
        item = albums.setdefault(
            int(aid),
            {"id": int(aid), "guid": guid, "name": str(name or ""), "db_cover_guid": cover_guid, "dirs": []},
        )
        parent = os.path.dirname(str(path))
        if parent and parent not in item["dirs"]:
            item["dirs"].append(parent)
    return list(albums.values()), ("updated_at" in acols)


def scan_and_import_album_covers(
    db_path: Path | None,
    write_lock: Any,
    *,
    cover_root: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """扫描所有专辑目录内的 Cover.*/cover.*/folder.*，优先于内嵌封面导入 album.cover_guid。"""
    if not db_path or not Path(db_path).is_file():
        return {"ok": False, "error": "未找到飞牛音乐数据库"}
    if write_lock is None:
        return {"ok": False, "error": "缺少音乐库写锁"}
    cover_roots = discover_album_cover_roots(cover_root)
    if not cover_roots:
        return {"ok": False, "error": "未找到飞牛音乐专辑封面目录"}
    target_root = cover_roots[0]
    albums, has_updated_at = _load_album_dirs(Path(db_path))

    imported, up_to_date, skipped, conflicts, errors = [], 0, 0, [], []
    pending: list[dict[str, Any]] = []
    # 阶段 1：全部文件 I/O 在 SQLite 事务外完成
    for alb in albums:
        cand_files: list[Path] = []
        for d in alb["dirs"]:
            if pic := _pick_local_album_cover(d):
                cand_files.append(pic)
        if not cand_files:
            skipped += 1
            continue
        digests: dict[str, tuple[Path, bytes | None]] = {}
        for pic in cand_files:
            raw, dg = _read_and_digest(pic)
            if dg:
                digests.setdefault(dg, (pic, raw))
        if not digests:
            errors.append({"id": alb["id"], "name": alb["name"], "error": "本地封面无效或不可读"})
            continue
        if len(digests) > 1:
            conflicts.append({"id": alb["id"], "name": alb["name"], "files": [str(p) for p, _ in digests.values()]})
            continue
        short_md5, (pic_path, raw_bytes) = next(iter(digests.items()))
        new_guid = hashlib.md5(f"album:{alb['id']}:{short_md5}".encode("utf-8")).hexdigest()
        cur_guid = str(alb["db_cover_guid"] or "")
        if not force and cur_guid == new_guid and _find_existing_album_cover(cover_roots, cur_guid):
            up_to_date += 1
            continue
        if raw_bytes is None:
            raw_bytes = _fs.read_regular_nofollow(pic_path, max_bytes=_MAX_COVER_BYTES)
            if not raw_bytes or not image_format.detect_raster_mime(raw_bytes):
                errors.append({"id": alb["id"], "name": alb["name"], "error": "重新读取本地封面失败"})
                continue
        dest = target_root / new_guid[:2] / new_guid
        try:
            _atomic_write_cover(dest, raw_bytes)
        except OSError as exc:
            errors.append({"id": alb["id"], "name": alb["name"], "error": f"写入封面失败：{exc}"})
            continue
        pending.append({
            "id": alb["id"], "guid": alb["guid"], "name": alb["name"],
            "new_guid": new_guid, "db_cover_guid": alb["db_cover_guid"], "file": str(pic_path),
        })

    # 阶段 2：持锁 OPERATIONS -> music_write 在极短 BEGIN IMMEDIATE 窗口内 CAS 更新 album.cover_guid
    set_sql = "cover_guid = ?, updated_at = CURRENT_TIMESTAMP" if has_updated_at else "cover_guid = ?"
    if pending:
        with locking.OPERATIONS, write_lock:
            with closing(connect_rw(db_path, timeout=10.0)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for entry in pending:
                        cur = conn.execute(
                            f"UPDATE album SET {set_sql} "
                            "WHERE id = ? AND guid IS ? AND cover_guid IS ?",
                            (entry["new_guid"], entry["id"], entry["guid"], entry["db_cover_guid"]),
                        )
                        if cur.rowcount == 1:
                            imported.append({
                                "id": entry["id"], "name": entry["name"],
                                "cover_guid": entry["new_guid"], "file": entry["file"],
                            })
                        else:
                            up_to_date += 1
                    conn.execute("COMMIT")
                except sqlite3.Error as exc:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    return {"ok": False, "error": f"更新专辑封面数据库失败：{exc}"}
    if imported:
        _log.info(f"专辑本地封面导入完成：更新 {len(imported)} 张，已是最新 {up_to_date} 张", tag="music")
        _log.audit("music.album_cover_import", patch="music-artist-cover",
                   detail=f"imported={len(imported)} up_to_date={up_to_date} conflicts={len(conflicts)}")
    return {
        "ok": True,
        "imported_count": len(imported),
        "up_to_date_count": up_to_date,
        "skipped_count": skipped,
        "conflicts": conflicts,
        "errors": errors,
        "imported": imported[:50],
    }
