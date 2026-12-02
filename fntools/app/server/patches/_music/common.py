"""飞牛音乐子系统公共原语：SQLite 连接、文件签名与外置歌词 sidecar 扫描。"""
from __future__ import annotations

import sqlite3
import stat
from pathlib import Path
from typing import Any

SIDE_EXTS = (".lrc", ".txt")


def setting_enabled(value: Any) -> bool:
    """兼容 CLI 写入的字符串布尔值，同时避免把 ``"false"`` 当成 True。"""
    return value in (True, 1, "true", "True", "1", "yes")


def connect_ro(db_path: Path | str, *, timeout: float = 10.0,
               row_factory: Any = None) -> sqlite3.Connection:
    """以只读 URI 模式打开飞牛音乐数据库，绝不隐式创建空库。"""
    conn = sqlite3.connect(
        Path(db_path).resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=timeout,
    )
    if row_factory is not None:
        conn.row_factory = row_factory
    return conn


def connect_rw(db_path: Path | str, *, timeout: float = 10.0,
               row_factory: Any = None) -> sqlite3.Connection:
    """打开现有数据库，由调用方显式管理写入事务。"""
    conn = sqlite3.connect(
        Path(db_path).resolve().as_uri() + "?mode=rw",
        uri=True,
        timeout=timeout,
        isolation_level=None,
    )
    if row_factory is not None:
        conn.row_factory = row_factory
    return conn


def valid_signature(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 5 and all(type(x) is int for x in value)


def stat_signature(st: Any, *, error_cls: type[Exception] = OSError,
                   error_msg: str = "目标不是普通文件") -> list[int]:
    if not stat.S_ISREG(st.st_mode):
        raise error_cls(error_msg)
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def file_signature(path: Path | str, *, error_cls: type[Exception] = OSError,
                   error_msg: str = "目标不是普通文件") -> list[int]:
    return stat_signature(Path(path).stat(), error_cls=error_cls, error_msg=error_msg)


def directory_sidecars(directory: Path) -> dict[str, dict[str, list[int]]]:
    """扫描目录中全部非软链常规 .lrc / .txt 文件，按不区分大小写 stem 分组返回签名。"""
    result: dict[str, dict[str, list[int]]] = {}
    for entry in directory.iterdir():
        if entry.suffix.lower() not in SIDE_EXTS:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        result.setdefault(entry.stem.casefold(), {})[str(entry)] = [
            st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        ]
    return result


def track_sidecar_paths(audio: Path) -> list[Path]:
    """查找与指定音频文件同目录、同 stem（忽略大小写）的 .lrc / .txt 常规文件。"""
    stem_cf = audio.stem.casefold()
    return [
        p for p in audio.parent.iterdir()
        if p.suffix.casefold() in SIDE_EXTS
        and p.stem.casefold() == stem_cf
        and p.is_file()
    ]
