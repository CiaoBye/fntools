"""飞牛音乐子系统公共原语：SQLite 连接、文件签名与外置歌词 sidecar 扫描。"""
from __future__ import annotations

import sqlite3
import stat
from pathlib import Path
from typing import Any

SIDE_EXTS = (".lrc", ".txt")


def setting_enabled(value: Any) -> bool:
    return value in (True, 1, "true", "True", "1", "yes")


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
