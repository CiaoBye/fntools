"""底层安全文件原语（FnTools 单一权威实现）。

集中提供原子写盘、目录 fsync、无软链跟随读取、内容哈希与属主/扩展属性保留，
供 core/store、core/backup、clients 及各补丁统一复用，消除重复实现与语义分叉。
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from pathlib import Path

from . import log as _log

CHUNK = 1 << 20


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def fsync_dir(path: Path) -> None:
    """尽力同步父目录元数据，确保原子 rename 落盘可见。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def copy_xattrs(src: Path, dest: str | os.PathLike) -> None:
    """尽力复制扩展属性（含 POSIX ACL），原子替换后保持原文件的访问控制。"""
    if not hasattr(os, "listxattr"):
        return
    try:
        names = os.listxattr(src)
    except OSError:
        return
    for name in names:
        try:
            os.setxattr(dest, name, os.getxattr(src, name))
        except OSError:
            continue


def owner_for(path: Path) -> tuple[int, int] | None:
    """替换已有普通文件时沿用其属主，新建时沿现存祖先目录读取属主 (uid, gid)。"""
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode):
            return st.st_uid, st.st_gid
    except FileNotFoundError:
        pass
    except OSError:
        return None
    cur = path.parent
    for _ in range(6):
        try:
            st = cur.stat()
            return st.st_uid, st.st_gid
        except OSError:
            if cur.parent == cur:
                break
            cur = cur.parent
    return None


def apply_owner(path: Path, owner: tuple[int, int] | None, *, strict_root: bool = True) -> None:
    """按给定 (uid, gid) 设置属主；root 模式下默认严格失败，非 root 忽略权限不足。"""
    if owner is None or not hasattr(os, "chown"):
        return
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return
        if (st.st_uid, st.st_gid) != owner:
            os.chown(path, owner[0], owner[1])
    except OSError:
        if strict_root and is_root:
            raise


def preserve_file_meta(src: Path, dest: str | os.PathLike, *, mode: int | None = None) -> None:
    """将现有普通文件 src 的属主、扩展属性与权限复制到临时目标 dest。"""
    st = src.stat()
    if hasattr(os, "chown"):
        try:
            os.chown(dest, st.st_uid, st.st_gid)
        except OSError as exc:
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                _log.warn(f"无法保留文件属主（{src}）：{exc}", tag="fs")
    copy_xattrs(src, dest)
    os.chmod(dest, mode if mode is not None else st.st_mode & 0o7777)


def atomic_write(path: str | os.PathLike, content: str | bytes,
                 *, mode: int | None = None, fsync_parent: bool = False) -> None:
    """原子替换写文件，保留原文件的权限、属主与 ACL。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8") if isinstance(content, str) else content
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".fntools-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if p.exists() and not p.is_symlink():
            preserve_file_meta(p, tmp_name, mode=mode)
        elif mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, p)
        if fsync_parent:
            fsync_dir(p.parent)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_regular_nofollow(path: Path, *, max_bytes: int | None = None) -> bytes | None:
    """单 fd 无跟随读取普通文件，拒绝软链、FIFO/设备与超限文件。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            if max_bytes is not None:
                if st.st_size > max_bytes:
                    return None
                data = fh.read(max_bytes + 1)
                return None if len(data) > max_bytes else data
            return fh.read()
    except OSError:
        return None
