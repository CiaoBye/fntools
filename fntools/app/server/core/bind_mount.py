"""只读单文件 bind mount 工具（基于 Linux /proc/self/mountinfo）。"""
from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Callable

MOUNTINFO_PATH = Path("/proc/self/mountinfo")
_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
_MAX_UMOUNT_STACK = 5
_MOUNT_TIMEOUT = 15


def _unescape_mountinfo(raw: str) -> str:
    return _OCTAL_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), raw)


def _target_candidates(target: Path) -> set[str]:
    raw = str(target)
    cands = {raw, os.path.abspath(raw)}
    try: cands.add(os.path.realpath(raw))
    except OSError: pass
    return cands | {(s.rstrip("/") or "/") for s in cands}


class MountInfoError(OSError):
    pass


def _read_mount_entries(*, strict: bool = False) -> list[dict[str, str]]:
    try:
        text = MOUNTINFO_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        if strict:
            raise MountInfoError(f"无法读取挂载表 {MOUNTINFO_PATH}：{exc}") from exc
        return []
    entries = []
    for line in text.splitlines():
        if len(parts := line.split(" ")) >= 5:
            entries.append({"mount_id": parts[0], "dev": parts[2], "root": _unescape_mountinfo(parts[3]), "mountpoint": _unescape_mountinfo(parts[4]).rstrip("/") or "/"})
    return entries


def _read_mountpoints(*, strict: bool = False) -> list[str]:
    return [e["mountpoint"] for e in _read_mount_entries(strict=strict)]


def is_mounted(target: Path, *, strict: bool = False) -> bool:
    cands = _target_candidates(target)
    return any(mp in cands for mp in _read_mountpoints(strict=strict))


def mounted_targets(prefix: Path | None = None, *, strict: bool = False) -> list[str]:
    norms = list(_target_candidates(prefix)) if prefix is not None else []
    out, seen = [], set()
    for mp in _read_mountpoints(strict=strict):
        if prefix is not None and not any(mp == p or (p == "/" and mp.startswith("/")) or mp.startswith(p + "/") for p in norms):
            continue
        if mp not in seen:
            seen.add(mp); out.append(mp)
    return out


def _default_owned_roots(src: Path | None = None) -> tuple[Path, ...]:
    from . import env as _env
    return (_env.DATA_ROOT, src) if src is not None else (_env.DATA_ROOT,)


def _entry_owned_by(entry: dict[str, str], owned_roots: tuple[Path, ...]) -> bool:
    if not (mroot := (entry.get("root") or "").rstrip("/")):
        return False
    for root in owned_roots:
        cands: set[str] = set()
        if raw_abs := os.path.abspath(str(root)).rstrip("/"):
            cands.add(raw_abs)
        try:
            if res := str(Path(root).resolve()).rstrip("/"):
                cands.add(res)
                if m := re.match(r"^/vol\d+(/.*)$", res):
                    cands.add(m.group(1).rstrip("/"))
        except OSError:
            pass
        for base in list(cands):
            cur = Path(base)
            while cur != cur.parent:
                if os.path.ismount(cur):
                    if (rel := os.path.relpath(base, str(cur))) and rel != ".":
                        cands.add("/" + rel.strip("/"))
                    break
                cur = cur.parent
        if any(p and (mroot == p or mroot.startswith(p + "/")) for p in cands):
            return True
    return False


def _is_regular_non_symlink(path: Path) -> tuple[bool, str]:
    try:
        st = path.lstat()
    except OSError as exc:
        return False, f"路径不可访问：{path} ({exc})"
    if stat.S_ISLNK(st.st_mode): return False, f"拒绝操作符号链接：{path}"
    if not stat.S_ISREG(st.st_mode): return False, f"目标不是普通文件：{path}"
    return True, ""


def _run_mount_cmd(argv: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=_MOUNT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"命令超时：{' '.join(argv)}"
    except OSError as exc:
        return False, f"命令执行失败：{' '.join(argv)} ({exc})"
    return (True, "") if proc.returncode == 0 else (False, (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip())


def _is_mounted_auto(target: Path, strict: bool) -> bool:
    return is_mounted(target, strict=strict) if strict else is_mounted(target)


def _call_umount(target: Path, roots: tuple[Path, ...]) -> tuple[bool, str]:
    return bind_umount(target, owned_roots=roots) if getattr(bind_umount, "__module__", "") == __name__ else bind_umount(target)


def _call_mount_ro(src: Path, target: Path, roots: tuple[Path, ...]) -> tuple[bool, str]:
    return bind_mount_ro(src, target, owned_roots=roots) if getattr(bind_mount_ro, "__module__", "") == __name__ else bind_mount_ro(src, target)


def bind_umount(target: Path, *, dry_run: bool = False, owned_roots: tuple[Path, ...] | None = None) -> tuple[bool, str]:
    if dry_run:
        return True, "dry-run"
    strict = getattr(is_mounted, "__module__", "") == __name__
    try:
        if not _is_mounted_auto(target, strict):
            return True, "not mounted"
    except MountInfoError as exc:
        return False, str(exc)
    roots, cands = (owned_roots if owned_roots is not None else _default_owned_roots()), _target_candidates(target)
    for _ in range(_MAX_UMOUNT_STACK):
        try:
            if not _is_mounted_auto(target, strict):
                return True, "unmounted"
            if strict:
                entries = [e for e in _read_mount_entries(strict=True) if e["mountpoint"] in cands]
                if not entries:
                    return True, "unmounted"
                if not _entry_owned_by(entries[-1], roots):
                    return False, f"目标 {target} 顶层挂载不属于 FnTools，已拒绝卸载"
        except MountInfoError as exc:
            return False, str(exc)
        ok, err = _run_mount_cmd(["umount", str(target)])
        if not ok:
            return False, err
    try:
        if _is_mounted_auto(target, strict):
            return False, f"卸载 {target} 后仍处于挂载状态（超过叠挂上限）"
    except MountInfoError as exc:
        return False, str(exc)
    return True, "unmounted"


def bind_mount_ro(src: Path, target: Path, *, dry_run: bool = False, owned_roots: tuple[Path, ...] | None = None) -> tuple[bool, str]:
    for p in (src, target):
        ok_f, err_f = _is_regular_non_symlink(p)
        if not ok_f:
            return False, err_f
    if dry_run:
        return True, "dry-run"
    strict = getattr(is_mounted, "__module__", "") == __name__
    try:
        mounted_now = _is_mounted_auto(target, strict)
    except MountInfoError as exc:
        return False, str(exc)
    roots = owned_roots if owned_roots is not None else _default_owned_roots(src)
    if mounted_now:
        ok_u, err_u = _call_umount(target, roots)
        if not ok_u:
            return False, f"清理已有挂载失败：{err_u}"
    ok_b, err_b = _run_mount_cmd(["mount", "--bind", str(src), str(target)])
    if not ok_b:
        return False, err_b
    ok_ro, err_ro = _run_mount_cmd(["mount", "-o", "remount,ro,bind", str(target)])
    if not ok_ro:
        ok_undo, err_undo = _call_umount(target, roots)
        return False, (f"{err_ro}（且撤销读写挂载失败：{err_undo}）" if not ok_undo else err_ro)
    return True, "mounted"


def remount_replace(src: Path, target: Path, write_fn: Callable[[Path], None], *, dry_run: bool = False,
                    owned_roots: tuple[Path, ...] | None = None) -> tuple[bool, str]:
    if dry_run:
        return True, "dry-run"
    had_old, old_bytes, old_mode = False, None, 0o644
    try:
        if src.is_file() and not src.is_symlink():
            old_bytes, old_mode, had_old = src.read_bytes(), src.stat().st_mode & 0o7777, True
    except OSError:
        pass
    strict = getattr(is_mounted, "__module__", "") == __name__
    real_umount = getattr(bind_umount, "__module__", "") == __name__
    roots = owned_roots if owned_roots is not None else _default_owned_roots(src)
    try:
        was_mounted = _is_mounted_auto(target, strict and real_umount)
        if was_mounted and strict and real_umount:
            cands = _target_candidates(target)
            entries = [e for e in _read_mount_entries(strict=True) if e["mountpoint"] in cands]
            if entries and not _entry_owned_by(entries[-1], roots):
                return False, f"目标 {target} 顶层挂载不属于 FnTools，已拒绝替换"
    except MountInfoError as exc:
        return False, str(exc)
    if was_mounted and not had_old:
        try:
            if target.is_file() and not target.is_symlink():
                old_bytes, old_mode, had_old = target.read_bytes(), target.stat().st_mode & 0o7777, True
        except OSError:
            pass
        if not had_old:
            return False, f"目标 {target} 已有挂载但无法备份当前副本，已拒绝卸载替换"
    ok_u, err_u = _call_umount(target, roots)
    if not ok_u:
        return False, err_u

    def _restore() -> str:
        try:
            if had_old and old_bytes is not None:
                src.parent.mkdir(parents=True, exist_ok=True)
                tmp = src.with_name(f".{src.name}.restore.tmp")
                tmp.write_bytes(old_bytes); os.chmod(tmp, old_mode); os.replace(tmp, src)
                if was_mounted:
                    ok_r, err_r = _call_mount_ro(src, target, roots)
                    if not ok_r:
                        return f"（恢复旧挂载失败：{err_r}）"
            elif not had_old:
                src.unlink(missing_ok=True)
        except OSError as exc:
            return f"（恢复旧副本失败：{exc}）"
        return ""

    try:
        write_fn(src)
    except Exception as exc:
        return False, f"写入挂载源文件失败：{exc}{_restore()}"
    ok_m, err_m = _call_mount_ro(src, target, roots)
    return (True, "mounted") if ok_m else (False, f"{err_m}{_restore()}")
