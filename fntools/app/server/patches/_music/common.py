"""飞牛音乐子系统公共原语：SQLite 连接、封面目录/原子写盘/清理、文件签名与外置歌词扫描。"""
from __future__ import annotations

import glob
import os
import re
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import Any

from core import fs as _fs, log as _log

SIDE_EXTS = (".lrc", ".txt")
SAFE_COVER_GUID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def setting_enabled(value: Any) -> bool:
    return value in (True, 1, "true", "True", "1", "yes")


def is_reg_nofollow(path: Path) -> bool:
    try: return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError: return False


def unlink_reg_nofollow(path: Path) -> bool:
    if not is_reg_nofollow(path): return False
    try: path.unlink(); return True
    except OSError: return False


def discover_cover_base_roots() -> list[Path]:
    """探测多存储卷飞牛音乐封面根目录（含 album/track/artist 子目录，禁止硬编码 /vol1）。"""
    cands = [
        *sorted(glob.glob("/vol*/@appmeta/trim.music/cover")),
        *sorted(glob.glob("/volume*/@appmeta/trim.music/cover")),
        "/usr/local/apps/@appdata/trim.music/cover",
        "/var/apps/trim.music/cover",
    ]
    roots, seen = [], set()
    for raw in cands:
        p, key = Path(raw), os.path.normpath(raw)
        if key not in seen and p.is_dir():
            seen.add(key)
            roots.append(p)
    return roots


def ensure_dir_like_parent(directory: Path) -> Path:
    if not directory.is_dir():
        owner = _fs.owner_for(directory)
        missing = []
        cur = directory
        while not cur.exists() and cur != cur.parent:
            missing.append(cur)
            cur = cur.parent
        directory.mkdir(parents=True, exist_ok=True)
        for d in reversed(missing):
            _fs.apply_owner(d, owner)
            try: os.chmod(d, 0o755)
            except OSError: pass
    return directory


def atomic_write_image(target: Path, data: bytes, mode: int = 0o644) -> None:
    tmp_path, owner = None, _fs.owner_for(target)
    try:
        with tempfile.NamedTemporaryFile(prefix=f".{target.name}.fntools-", dir=target.parent, delete=False) as fp:
            tmp_path = Path(fp.name)
            fp.write(data); fp.flush(); os.fsync(fp.fileno())
        _fs.apply_owner(tmp_path, owner)
        tmp_path.chmod(mode)
        os.replace(tmp_path, target)
        tmp_path = None
        _fs.fsync_dir(target.parent)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def remove_unreferenced_covers(conn: sqlite3.Connection, cover_root: Path | list[Path], guids,
                               *, required_table: str = "artist", include_thumbs: bool = False) -> list[str]:
    roots = [cover_root] if isinstance(cover_root, Path) else [Path(r) for r in (cover_root or ()) if r]
    clean = {str(g) for g in (guids or ()) if g and SAFE_COVER_GUID.fullmatch(str(g))}
    if not clean or not roots:
        return []
    try:
        ref_tables = [t for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                      if "cover_guid" in {r[1] for r in conn.execute(f'PRAGMA table_info("{t.replace(chr(34), chr(34) * 2)}")').fetchall()}]
    except sqlite3.Error as exc:
        _log.warn(f"无法读取封面引用表结构，跳过清理：{exc}", tag="music")
        return []
    if required_table not in ref_tables:
        return []
    removed: list[str] = []
    for guid in sorted(clean):
        targets = [c for root in roots if (c := root / guid[:2] / guid) and is_reg_nofollow(c)]
        if not targets:
            continue
        started_tx, is_referenced = False, True
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
                started_tx = True
            is_referenced = any(conn.execute(f'SELECT 1 FROM "{t.replace(chr(34), chr(34) * 2)}" WHERE cover_guid = ? LIMIT 1', (guid,)).fetchone() for t in ref_tables)
        except sqlite3.Error as exc:
            _log.warn(f"无法在写锁下确认旧封面引用，跳过清理：{exc}", tag="music")
            return removed
        finally:
            if started_tx and conn.in_transaction:
                try: conn.execute("ROLLBACK")
                except sqlite3.Error: pass
        if not is_referenced and any(unlink_reg_nofollow(t) for t in targets):
            removed.append(guid)
            if include_thumbs:
                for root in roots:
                    bucket = root / guid[:2]
                    if bucket.is_dir():
                        for thumb in bucket.glob(f"{guid}_w*.jpg"):
                            unlink_reg_nofollow(thumb)
    return removed


def _connect(db_path: Path | str, mode: str, *, timeout: float = 10.0,
             row_factory: Any = None, isolation_level: Any = "") -> sqlite3.Connection:
    kw: dict[str, Any] = {"uri": True, "timeout": timeout}
    if isolation_level != "":
        kw["isolation_level"] = isolation_level
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode={mode}", **kw)
    if row_factory is not None:
        conn.row_factory = row_factory
    return conn


def connect_ro(db_path: Path | str, *, timeout: float = 10.0, row_factory: Any = None) -> sqlite3.Connection:
    return _connect(db_path, "ro", timeout=timeout, row_factory=row_factory)


def connect_rw(db_path: Path | str, *, timeout: float = 10.0, row_factory: Any = None) -> sqlite3.Connection:
    return _connect(db_path, "rw", timeout=timeout, row_factory=row_factory, isolation_level=None)


def valid_signature(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 5 and all(type(x) is int for x in value)


def stat_signature(st: Any, *, error_cls: type[Exception] = OSError, error_msg: str = "目标不是普通文件") -> list[int]:
    if not stat.S_ISREG(st.st_mode):
        raise error_cls(error_msg)
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def file_signature(path: Path | str, *, error_cls: type[Exception] = OSError, error_msg: str = "目标不是普通文件") -> list[int]:
    return stat_signature(Path(path).stat(), error_cls=error_cls, error_msg=error_msg)


def directory_sidecars(directory: Path) -> dict[str, dict[str, list[int]]]:
    result: dict[str, dict[str, list[int]]] = {}
    for entry in directory.iterdir():
        if entry.suffix.lower() not in SIDE_EXTS:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode):
            result.setdefault(entry.stem.casefold(), {})[str(entry)] = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    return result


def track_sidecar_paths(audio: Path) -> list[Path]:
    stem_cf = audio.stem.casefold()
    return [p for p in audio.parent.iterdir() if p.suffix.casefold() in SIDE_EXTS and p.stem.casefold() == stem_cf and p.is_file()]
