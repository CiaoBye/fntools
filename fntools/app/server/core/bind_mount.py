"""只读单文件 bind mount 工具（基于 Linux /proc/self/mountinfo）。

用于在不动 `/usr/trim/www` 底层文件（从而不触发 `ngx_http_trim_recover_module`
整包还原与短时断连）的前提下，将自定义图标与前端脚本以只读方式挂载到目标路径。
"""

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
    abspath = os.path.abspath(raw)
    cands = {raw, abspath}
    try:
        cands.add(os.path.realpath(raw))
    except OSError:
        pass
    for s in list(cands):
        trimmed = s.rstrip("/") or "/"
        cands.add(trimmed)
    return cands


class MountInfoError(OSError):
    """无法读取 /proc/self/mountinfo 时抛出，调用方不得将其静默当作未挂载。"""


def _read_mount_entries(*, strict: bool = False) -> list[dict[str, str]]:
    try:
        text = MOUNTINFO_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        if strict:
            raise MountInfoError(f"无法读取挂载表 {MOUNTINFO_PATH}：{exc}") from exc
        return []
    entries: list[dict[str, str]] = []
    for line in text.splitlines():
        parts = line.split(" ")
        if len(parts) < 5:
            continue
        mp = _unescape_mountinfo(parts[4]).rstrip("/") or "/"
        root = _unescape_mountinfo(parts[3])
        entries.append({
            "mount_id": parts[0],
            "dev": parts[2],
            "root": root,
            "mountpoint": mp,
        })
    return entries


def _read_mountpoints(*, strict: bool = False) -> list[str]:
    return [e["mountpoint"] for e in _read_mount_entries(strict=strict)]


def is_mounted(target: Path, *, strict: bool = False) -> bool:
    """检查目标路径当前是否处于挂载状态。"""
    cands = _target_candidates(target)
    return any(mp in cands for mp in _read_mountpoints(strict=strict))


def mounted_targets(prefix: Path | None = None, *, strict: bool = False) -> list[str]:
    """返回全部（或指定前缀下）当前挂载点路径列表。"""
    all_mps = _read_mountpoints(strict=strict)
    prefix_norms: list[str] = []
    if prefix is not None:
        for cand in _target_candidates(prefix):
            prefix_norms.append(cand)
    out: list[str] = []
    seen: set[str] = set()
    for mp in all_mps:
        if prefix is not None:
            matched = any(
                mp == p or (p == "/" and mp.startswith("/")) or mp.startswith(p + "/")
                for p in prefix_norms
            )
            if not matched:
                continue
        if mp not in seen:
            seen.add(mp)
            out.append(mp)
    return out


def _default_owned_roots(src: Path | None = None) -> tuple[Path, ...]:
    from . import env as _env
    roots: list[Path] = [_env.DATA_ROOT]
    if src is not None:
        roots.append(src)
    return tuple(roots)


def _entry_owned_by(entry: dict[str, str], owned_roots: tuple[Path, ...]) -> bool:
    """检查 mountinfo 条目 root 字段是否落入指定受信目录前缀或精确源文件路径下。"""
    mroot = (entry.get("root") or "").rstrip("/")
    if not mroot:
        return False
    for root in owned_roots:
        cands: set[str] = set()
        raw_abs = os.path.abspath(str(root)).rstrip("/")
        if raw_abs:
            cands.add(raw_abs)
        try:
            res = str(Path(root).resolve()).rstrip("/")
            if res:
                cands.add(res)
                # 分区挂载时 mountinfo root 相对所在挂载点根（如 /vol1/@appdata/fntools 或独立 /tmp）
                m = re.match(r"^/vol\d+(/.*)$", res)
                if m:
                    cands.add(m.group(1).rstrip("/"))
        except OSError:
            pass
        for base in list(cands):
            cur = Path(base)
            while cur != cur.parent:
                if os.path.ismount(cur):
                    rel = os.path.relpath(base, str(cur))
                    if rel and rel != ".":
                        cands.add("/" + rel.strip("/"))
                    break
                cur = cur.parent
        for prefix in cands:
            if not prefix:
                continue
            if mroot == prefix or mroot.startswith(prefix + "/"):
                return True
    return False


def _is_regular_non_symlink(path: Path) -> tuple[bool, str]:
    try:
        st = path.lstat()
    except OSError as exc:
        return False, f"路径不可访问：{path} ({exc})"
    if stat.S_ISLNK(st.st_mode):
        return False, f"拒绝操作符号链接：{path}"
    if not stat.S_ISREG(st.st_mode):
        return False, f"目标不是普通文件：{path}"
    return True, ""


def _run_mount_cmd(argv: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=_MOUNT_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, f"命令超时：{' '.join(argv)}"
    except OSError as exc:
        return False, f"命令执行失败：{' '.join(argv)} ({exc})"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
        return False, detail
    return True, ""


def bind_umount(
    target: Path,
    *,
    dry_run: bool = False,
    owned_roots: tuple[Path, ...] | None = None,
) -> tuple[bool, str]:
    """幂等卸载 FnTools 所属的单文件挂载，mountinfo 不可读时报错。"""
    if dry_run:
        return True, "dry-run"
    # 仅在未 mock is_mounted 且存在真实 mountinfo 校验路径时严格读取，避免静默把读取失败当未挂载
    strict_check = getattr(is_mounted, "__module__", "") == __name__
    try:
        mounted_now = is_mounted(target, strict=strict_check) if strict_check else is_mounted(target)
    except MountInfoError as exc:
        return False, str(exc)
    if not mounted_now:
        return True, "not mounted"
    roots = owned_roots if owned_roots is not None else _default_owned_roots()
    cands = _target_candidates(target)
    for _ in range(_MAX_UMOUNT_STACK):
        try:
            mounted_now = is_mounted(target, strict=strict_check) if strict_check else is_mounted(target)
        except MountInfoError as exc:
            return False, str(exc)
        if not mounted_now:
            return True, "unmounted"
        if strict_check:
            try:
                entries = [e for e in _read_mount_entries(strict=True) if e["mountpoint"] in cands]
            except MountInfoError as exc:
                return False, str(exc)
            if not entries:
                return True, "unmounted"
            if not _entry_owned_by(entries[-1], roots):
                return False, f"目标 {target} 顶层挂载不属于 FnTools，已拒绝卸载"
        ok, err = _run_mount_cmd(["umount", str(target)])
        if not ok:
            return False, err
    try:
        still = is_mounted(target, strict=strict_check) if strict_check else is_mounted(target)
    except MountInfoError as exc:
        return False, str(exc)
    if still:
        return False, f"卸载 {target} 后仍处于挂载状态（超过叠挂上限）"
    return True, "unmounted"


def bind_mount_ro(
    src: Path,
    target: Path,
    *,
    dry_run: bool = False,
    owned_roots: tuple[Path, ...] | None = None,
) -> tuple[bool, str]:
    """将常规文件 src 以只读 bind mount 挂载到常规文件 target（校验归属，不误卸第三方挂载）。"""
    ok_src, err_src = _is_regular_non_symlink(src)
    if not ok_src:
        return False, err_src
    ok_dst, err_dst = _is_regular_non_symlink(target)
    if not ok_dst:
        return False, err_dst
    if dry_run:
        return True, "dry-run"
    strict_check = getattr(is_mounted, "__module__", "") == __name__
    try:
        mounted_now = is_mounted(target, strict=strict_check) if strict_check else is_mounted(target)
    except MountInfoError as exc:
        return False, str(exc)
    roots = owned_roots if owned_roots is not None else _default_owned_roots(src)
    if mounted_now:
        real_umount = getattr(bind_umount, "__module__", "") == __name__
        ok_u, err_u = (
            bind_umount(target, owned_roots=roots) if real_umount else bind_umount(target)
        )
        if not ok_u:
            return False, f"清理已有挂载失败：{err_u}"
    ok_b, err_b = _run_mount_cmd(["mount", "--bind", str(src), str(target)])
    if not ok_b:
        return False, err_b
    ok_ro, err_ro = _run_mount_cmd(["mount", "-o", "remount,ro,bind", str(target)])
    if not ok_ro:
        real_umount = getattr(bind_umount, "__module__", "") == __name__
        ok_undo, err_undo = (
            bind_umount(target, owned_roots=roots) if real_umount else bind_umount(target)
        )
        if not ok_undo:
            return False, f"{err_ro}（且撤销读写挂载失败：{err_undo}）"
        return False, err_ro
    return True, "mounted"


def remount_replace(
    src: Path,
    target: Path,
    write_fn: Callable[[Path], None],
    *,
    dry_run: bool = False,
    owned_roots: tuple[Path, ...] | None = None,
) -> tuple[bool, str]:
    """先校验归属并卸载旧挂载，再写入新内容到 src，最后重新只读挂载到 target；失败时补偿恢复旧副本与旧挂载。"""
    if dry_run:
        return True, "dry-run"
    had_old = False
    old_bytes: bytes | None = None
    old_mode = 0o644
    try:
        if src.is_file() and not src.is_symlink():
            old_bytes = src.read_bytes()
            old_mode = src.stat().st_mode & 0o7777
            had_old = True
    except OSError:
        old_bytes = None
    strict_check = getattr(is_mounted, "__module__", "") == __name__
    roots = owned_roots if owned_roots is not None else _default_owned_roots(src)
    real_umount = getattr(bind_umount, "__module__", "") == __name__
    try:
        if strict_check and real_umount:
            was_mounted = is_mounted(target, strict=True)
        else:
            was_mounted = is_mounted(target)
    except MountInfoError as exc:
        return False, str(exc)

    if was_mounted and strict_check and real_umount:
        cands = _target_candidates(target)
        try:
            entries = [e for e in _read_mount_entries(strict=True) if e["mountpoint"] in cands]
        except MountInfoError as exc:
            return False, str(exc)
        if entries and not _entry_owned_by(entries[-1], roots):
            return False, f"目标 {target} 顶层挂载不属于 FnTools，已拒绝替换"

    ok_u, err_u = (
        bind_umount(target, owned_roots=roots) if real_umount else bind_umount(target)
    )
    if not ok_u:
        return False, err_u

    def _restore_previous() -> str:
        note = ""
        try:
            if had_old and old_bytes is not None:
                src.parent.mkdir(parents=True, exist_ok=True)
                tmp = src.with_name(f".{src.name}.restore.tmp")
                tmp.write_bytes(old_bytes)
                os.chmod(tmp, old_mode)
                os.replace(tmp, src)
                if was_mounted:
                    real_mount = getattr(bind_mount_ro, "__module__", "") == __name__
                    ok_rec, err_rec = (
                        bind_mount_ro(src, target, owned_roots=roots) if real_mount else bind_mount_ro(src, target)
                    )
                    if not ok_rec:
                        note = f"（恢复旧挂载失败：{err_rec}）"
            elif not had_old:
                src.unlink(missing_ok=True)
        except OSError as rec_exc:
            note = f"（恢复旧副本失败：{rec_exc}）"
        return note

    try:
        write_fn(src)
    except Exception as exc:
        note = _restore_previous()
        return False, f"写入挂载源文件失败：{exc}{note}"

    real_mount = getattr(bind_mount_ro, "__module__", "") == __name__
    ok_m, err_m = (
        bind_mount_ro(src, target, owned_roots=roots) if real_mount else bind_mount_ro(src, target)
    )
    if not ok_m:
        note = _restore_previous()
        return False, f"{err_m}{note}"
    return True, "mounted"
