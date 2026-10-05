"""备份与回滚引擎 —— FnTools 的安全底座。

设计要点：
* 所有写操作先登记意图（path/kind/index），补丁结束时统一 commit。
* 文件按 sha256 去重存放，避免同一文件反复备份撑爆磁盘。
* 回滚按登记逆序执行：新增的文件删除（带漂移检测），修改/删除的文件还原。
* 每个补丁的备份记录是独立 JSON，可单独回滚，支持"一键全部回滚"。

任何补丁都不应绕过本模块直接写系统文件 —— 这是"可恢复"承诺的实现位置。
"""

from __future__ import annotations

import datetime as _dt
import gzip
import hashlib
import json
import os
import shutil
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import env
from . import log as _log
from .locking import OPERATIONS, operation_locked
from .store import _save

CHUNK = 1 << 20


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _content_digest(path: Path) -> str | None:
    """按解压后的内容取摘要：gzip 资源重新压缩后字节不同，但内容可能完全一致。"""
    try:
        raw = path.read_bytes()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return hashlib.sha256(raw).hexdigest()
    except (OSError, EOFError, gzip.BadGzipFile):
        return None


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _mode_str(path: Path) -> str:
    return oct(path.stat().st_mode & 0o7777)


@dataclass
class BackupItem:
    path: str
    kind: str                      # file | dir | symlink
    existed: bool                  # 备份时是否存在
    blob: str | None = None        # 相对 BACKUP_DIR 的内容路径
    mode: str | None = None
    target: str | None = None      # symlink 指向
    size: int | None = None
    sha256: str | None = None
    # 补丁应用之后的信息，用于回滚前的漂移检测
    after_sha256: str | None = None
    after_size: int | None = None
    after_mtime: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BackupRecord:
    backup_id: str
    patch_id: str
    created_at: str
    reason: str
    items: list[BackupItem] = field(default_factory=list)
    applied: bool = False
    applied_at: str | None = None
    reverted: bool = False
    reverted_at: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    # 部分回滚时记录已经完成的条目，重试只处理尚未恢复的路径。
    rollback_completed: list[int] = field(default_factory=list)
    phase: str = "pending"
    created_ns: int = 0

    @property
    def path(self) -> Path:
        return env.BACKUP_DIR / f"{self.backup_id}.json"

    def save(self) -> None:
        env.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        _save(self.path, self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def load(cls, path: Path) -> "BackupRecord":
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw.setdefault("phase", "committed" if raw.get("applied") else "pending")
        if not raw.get("created_ns"):
            # Freeze legacy fallback when this record is next saved, so a
            # partial rollback cannot reorder it on subsequent attempts.
            try:
                seconds = _dt.datetime.strptime(raw["created_at"], "%Y-%m-%d %H:%M:%S").timestamp()
                raw["created_ns"] = int(seconds * 1_000_000_000) + path.stat().st_mtime_ns % 1_000_000_000
            except (KeyError, ValueError):
                raw["created_ns"] = path.stat().st_mtime_ns
        items = [BackupItem(**it) for it in raw.pop("items", [])]
        return cls(items=items, **raw)


class BackupError(RuntimeError):
    pass


class BackupManager:
    """为单个补丁管理一次备份事务。"""

    def __init__(self, patch_id: str, reason: str = "", *, meta: dict | None = None):
        env.ensure_dirs()
        self.record = BackupRecord(
            backup_id=f"{time.strftime('%Y%m%d-%H%M%S')}-{patch_id}-{uuid.uuid4().hex[:6]}",
            patch_id=patch_id,
            created_at=_now(),
            reason=reason,
            meta=meta or {},
        )
        self._counter = 0

    # ---- 登记 ---------------------------------------------------------------
    @operation_locked
    def track(self, path: str | os.PathLike) -> BackupItem:
        """登记一个即将被修改/删除/新增的路径，并立即快照其当前状态。"""
        p = Path(path)
        self._counter += 1
        item = BackupItem(path=str(p), kind="file", existed=False)
        try:
            if p.is_symlink():
                item.kind = "symlink"
                item.existed = True
                item.target = os.readlink(p)
            elif p.is_dir():
                item.kind = "dir"
                item.existed = True
                item.blob = self._snapshot_dir(p)
            elif p.exists():
                st = p.stat()
                item.kind = "file"
                item.existed = True
                item.mode = _mode_str(p)
                item.size = st.st_size
                item.sha256 = sha256_file(p)
                item.blob = self._store_blob(p, item.sha256)
            else:
                item.kind = "file"
                item.existed = False
        except OSError as exc:
            raise BackupError(f"无法备份 {p}: {exc}") from exc
        with OPERATIONS:
            if not self.record.items:
                # Allocate at the first tracked write, inside the transaction
                # lock. The value stays ordered even if the wall clock moves.
                previous = max((r.created_ns for r in list_records()), default=0)
                self.record.created_ns = max(time.time_ns(), previous + 1)
            self.record.items.append(item)
            # The recovery intent must exist before the caller can change the target.
            self.record.save()
        return item

    def track_all(self, paths: list[str | os.PathLike]) -> None:
        for p in paths:
            self.track(p)

    def note(self, key: str, value: Any) -> None:
        """记录补丁自定义信息（回滚时需要）。"""
        self.record.meta[key] = value
        if self.record.items:
            self.record.save()

    # ---- 内容存储 -----------------------------------------------------------
    def _store_blob(self, src: Path, digest: str) -> str:
        """按内容哈希去重存储文件内容。"""
        shard = env.BACKUP_DIR / "blobs" / digest[:2]
        shard.mkdir(parents=True, exist_ok=True)
        dest = shard / digest
        if not dest.exists():
            tmp = dest.with_suffix(".tmp")
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
        return str(dest.relative_to(env.BACKUP_DIR))

    def _snapshot_dir(self, src: Path) -> str:
        """整目录快照（用于目录级替换场景）。"""
        dest = env.BACKUP_DIR / "trees" / self.record.backup_id / f"{self._counter:03d}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(src, dest, symlinks=True)
        return str(dest.relative_to(env.BACKUP_DIR))

    # ---- 提交 / 回滚 --------------------------------------------------------
    @operation_locked
    def capture_after(self) -> None:
        """Persist the current write result, including failed uncommitted operations."""
        for item in self.record.items:
            p = Path(item.path)
            try:
                if p.exists() and not p.is_dir() and not p.is_symlink():
                    st = p.stat()
                    item.after_sha256 = sha256_file(p)
                    item.after_size = st.st_size
                    item.after_mtime = st.st_mtime
                elif p.exists() and p.is_dir():
                    item.after_size = -1
            except OSError:
                pass
        self.record.save()

    @operation_locked
    def commit(self) -> BackupRecord:
        """记录所有被跟踪路径的"应用后"状态并落盘。"""
        self.capture_after()
        self.record.applied = True
        self.record.phase = "committed"
        self.record.applied_at = _now()
        self.record.save()
        _log.audit("backup.commit", patch=self.record.patch_id,
                   detail=f"backup_id={self.record.backup_id} items={len(self.record.items)}")
        return self.record

    @operation_locked
    def rollback(self, *, force: bool = False,
                 retain_if: Any = None) -> dict[str, Any]:
        """按登记逆序还原所有路径。

        retain_if(item, path) 返回 True 时，发生漂移的文件保持现状并视为已完成：
        用于补丁已精确移除自身改动、文件中仍保留其他补丁改动的场景。
        """
        result = {"restored": [], "removed": [], "skipped": [], "errors": [],
                  "retained": []}
        if self.record.path.exists():
            self.record = BackupRecord.load(self.record.path)
        if self.record.reverted:
            return result
        # A interrupted disable must continue restoring the original apply
        # record; undoing its cleanup snapshot would reinstall the patch.
        if self.record.meta.get("recovery_role") == "revert":
            source = find_record(self.record.meta.get("source_backup_id"))
            if source is None or source.backup_id == self.record.backup_id:
                result["errors"].append({"path": "", "error":
                    "停用事务缺少原始恢复点，请重试停用对应补丁"})
                return result
            if not source.reverted:
                manager = BackupManager.__new__(BackupManager)
                manager.record, manager._counter = source, 0
                result = manager.rollback(force=force, retain_if=retain_if)
            if not (result["errors"] or result["skipped"]):
                self.record.reverted = True
                self.record.phase = "reverted"
                self.record.reverted_at = _now()
                self.record.save()
            return result
        completed = set(self.record.rollback_completed)
        self.record.phase = "rollback-pending"
        self.record.save()
        for index in range(len(self.record.items) - 1, -1, -1):
            if index in completed:
                continue
            item = self.record.items[index]
            p = Path(item.path)
            try:
                if not force and not self.record.applied and not item.after_sha256:
                    unchanged = (not item.existed and not p.exists() and not p.is_symlink())
                    if item.kind == "file" and item.sha256 and p.is_file() and not p.is_symlink():
                        unchanged = sha256_file(p) == item.sha256
                    if unchanged:
                        completed.add(index)
                        continue
                    result["skipped"].append({"path": str(p), "reason":
                        "未提交事务缺少写入后校验，无法确认后续改动；核对后可使用 force 还原"})
                    continue
                if not item.existed:
                    # 原来是新增的 → 删除（漂移检测：用户后来改过就保留）
                    if p.exists() or p.is_symlink():
                        drift = self._drifted(item, p)
                        if drift and not force:
                            result["skipped"].append({"path": str(p), "reason": drift})
                            continue
                        if p.is_dir() and not p.is_symlink():
                            shutil.rmtree(p)
                        else:
                            p.unlink()
                        result["removed"].append(str(p))
                    completed.add(index)
                    continue

                # 原本存在 → 还原内容
                if item.kind == "symlink":
                    if p.is_symlink() or p.exists():
                        if p.is_dir() and not p.is_symlink():
                            shutil.rmtree(p)
                        else:
                            p.unlink()
                    os.symlink(item.target, p)
                    result["restored"].append(str(p))
                    completed.add(index)
                elif item.kind == "dir":
                    if item.blob:
                        src = env.BACKUP_DIR / item.blob
                        if p.exists():
                            shutil.rmtree(p)
                        shutil.copytree(src, p, symlinks=True)
                        result["restored"].append(str(p))
                        completed.add(index)
                    else:
                        result["errors"].append({"path": str(p), "error": "目录备份内容缺失"})
                else:
                    if item.blob:
                        # 漂移检测：文件在补丁应用之后又被改过（例如系统/应用升级
                        # 覆盖了前端资源），此时用旧备份还原会把新版本冲掉。
                        drift = self._drifted_restore(item, p)
                        if drift and not force:
                            if retain_if is not None and retain_if(item, p):
                                result["retained"].append(str(p))
                                completed.add(index)
                                continue
                            result["skipped"].append({"path": str(p), "reason": drift})
                            continue
                        src = env.BACKUP_DIR / item.blob
                        atomic_write(p, src.read_bytes(),
                                     mode=int(item.mode, 8) if item.mode else None)
                        result["restored"].append(str(p))
                        completed.add(index)
                    else:
                        result["errors"].append({"path": str(p), "error": "文件备份内容缺失"})
            except OSError as exc:
                result["errors"].append({"path": str(p), "error": str(exc)})

        self.record.rollback_completed = sorted(completed)
        ok = not result["errors"] and not result["skipped"] and len(completed) == len(self.record.items)
        self.record.reverted = ok
        self.record.phase = "reverted" if ok else "rollback-pending"
        self.record.reverted_at = _now() if ok else None
        self.record.save()
        _log.audit("backup.rollback", patch=self.record.patch_id,
                   result="ok" if ok else "partial",
                   detail=f"backup_id={self.record.backup_id} restored={len(result['restored'])} "
                          f"removed={len(result['removed'])} skipped={len(result['skipped'])} "
                          f"errors={len(result['errors'])}")
        return result

    def _drifted(self, item: BackupItem, p: Path) -> str | None:
        """检测"补丁新增的文件"在应用后是否被外部改动过（避免误删）。"""
        try:
            if p.is_dir():
                return None
            if item.after_sha256 and p.is_file():
                if sha256_file(p) != item.after_sha256:
                    return "文件在补丁应用后被外部修改，已保留（如需强制回滚请使用 force）"
        except OSError:
            return None
        return None

    def _drifted_restore(self, item: BackupItem, p: Path) -> str | None:
        """还原前的漂移检测。

        比较"补丁应用后记录的哈希"与"文件当前哈希"：
        * 相同  → 文件仍是补丁改过的内容，安全还原
        * 不同  → 文件被外部改过（系统/应用升级覆盖、或被其他工具修改），
                  用旧备份还原会把这些改动冲掉，因此默认跳过。
        * 当前文件已不存在 → 直接还原（补回文件）
        """
        try:
            if not p.exists():
                return None
            if p.is_dir() or not p.is_file():
                return None
            # 某些注入补丁会先精确移除自己的标记；文件已是备份原文时
            # 直接将它视为可恢复，避免把已完成的清理误判为外部漂移。
            if item.sha256 and sha256_file(p) == item.sha256:
                return None
            # 内容与备份原文一致、仅压缩字节不同，还原原始字节是安全的。
            if item.blob:
                original = _content_digest(env.BACKUP_DIR / item.blob)
                if original and original == _content_digest(p):
                    return None
            if not item.after_sha256:
                # 没有应用后记录（旧备份）→ 无法判断，保持原有行为
                return None
            if sha256_file(p) != item.after_sha256:
                return ("文件在补丁应用后被外部修改（可能是系统或应用升级），"
                        "还原会覆盖较新内容，已跳过。确认要还原请使用 force")
        except OSError:
            return None
        return None


# ---- 全局查询 / 批量操作 ----------------------------------------------------
def list_records() -> list[BackupRecord]:
    env.ensure_dirs()
    out: list[BackupRecord] = []
    for f in env.BACKUP_DIR.glob("*.json"):
        try:
            out.append(BackupRecord.load(f))
        except (OSError, ValueError, TypeError):
            continue
    # Legacy records lack nanoseconds. Their original timestamp plus mtime is
    # preferable to random UUID order for records created within the same second.
    def order(rec):
        if rec.created_ns:
            return rec.created_ns
        try:
            seconds = _dt.datetime.strptime(rec.created_at, "%Y-%m-%d %H:%M:%S").timestamp()
            return int(seconds * 1_000_000_000) + rec.path.stat().st_mtime_ns % 1_000_000_000
        except (ValueError, OSError):
            return 0
    return sorted(out, key=order, reverse=True)


def find_record(backup_id: str) -> BackupRecord | None:
    for rec in list_records():
        if rec.backup_id == backup_id:
            return rec
    return None


@operation_locked
def rollback_all(force: bool = False) -> list[dict[str, Any]]:
    """一键回滚：按时间逆序还原所有尚未回滚的补丁。"""
    results = []
    for rec in list_records():
        # A cleanup intent may have completed its source earlier in this loop.
        rec = find_record(rec.backup_id) or rec
        if rec.reverted:
            continue
        mgr = BackupManager.__new__(BackupManager)
        mgr.record = rec
        mgr._counter = 0
        res = mgr.rollback(force=force)
        res["backup_id"] = rec.backup_id
        res["patch_id"] = rec.patch_id
        results.append(res)
    return results


@operation_locked
def retire_superseded(patch_id: str, keep_id: str | None) -> int:
    """把同一补丁中已被 keep_id 取代的未回滚记录标记为已退役。

    重新应用补丁时，状态只引用当前恢复点；旧记录的「原文」是中间注入状态
    或已被应用升级换掉的旧资源，保留为未回滚会让一键回滚/卸载误还原旧文件。
    """
    if not keep_id or find_record(keep_id) is None:
        return 0
    count = 0
    for rec in list_records():
        # 只处理补丁启用事务产生的记录；封面更换等功能性操作的恢复点各自独立。
        if (rec.patch_id != patch_id or rec.backup_id == keep_id or
                rec.reverted or not rec.applied or
                not str(rec.reason or "").startswith("apply ")):
            continue
        rec.reverted = True
        rec.reverted_at = _now()
        rec.meta["superseded_by"] = keep_id
        rec.save()
        count += 1
        _log.audit("backup.retire", patch=patch_id,
                   detail=f"backup_id={rec.backup_id} superseded_by={keep_id}")
    return count


@operation_locked
def gc_blobs() -> int:
    """删除不再被任何备份记录引用的内容块。"""
    blob_root = env.BACKUP_DIR / "blobs"
    if not blob_root.is_dir():
        return 0
    referenced = {item.blob for rec in list_records() for item in rec.items
                  if item.blob and item.kind == "file"}
    removed = 0
    for blob in blob_root.glob("*/*"):
        rel = str(blob.relative_to(env.BACKUP_DIR))
        if rel in referenced or not blob.is_file():
            continue
        # 刚写入、尚未提交记录的块属于进行中的事务，暂不回收。
        try:
            if time.time() - blob.stat().st_mtime < 3600:
                continue
            blob.unlink()
            removed += 1
        except OSError:
            continue
    return removed


@operation_locked
def prune(keep_days: int = 30) -> int:
    """清理过期备份。"""
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for rec in list_records():
        if not rec.reverted:
            continue
        try:
            if rec.path.stat().st_mtime < cutoff:
                if delete_record(rec.backup_id):
                    removed += 1
        except OSError:
            continue
    return removed


@operation_locked
def delete_record(backup_id: str) -> bool:
    """删除指定的备份记录及其相关目录快照。"""
    rec = find_record(backup_id)
    if rec is None:
        return False
    try:
        tree_dir = env.BACKUP_DIR / "trees" / rec.backup_id
        if tree_dir.exists():
            shutil.rmtree(tree_dir, ignore_errors=True)
        if rec.path.exists():
            rec.path.unlink()
        _log.audit("backup.delete", patch=rec.patch_id, detail=f"backup_id={backup_id}")
        gc_blobs()
        return True
    except OSError as exc:
        _log.error(f"删除备份记录 {backup_id} 失败：{exc}")
        return False


@operation_locked
def delete_reverted_records() -> int:
    """批量删除所有状态为已回滚的备份记录。"""
    removed = 0
    for rec in list_records():
        if rec.reverted:
            if delete_record(rec.backup_id):
                removed += 1
    return removed


def _copy_xattrs(src: Path, dest: str) -> None:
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


def atomic_write(path: str | os.PathLike, content: str | bytes,
                 *, mode: int | None = None) -> None:
    """原子替换写文件，并保留原文件的权限、属主与 ACL。"""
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
            st = p.stat()
            if hasattr(os, "chown"):
                try:
                    os.chown(tmp_name, st.st_uid, st.st_gid)
                except OSError:
                    pass
            _copy_xattrs(p, tmp_name)
            os.chmod(tmp_name, mode if mode is not None else st.st_mode & 0o7777)
        elif mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, p)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@operation_locked
def write_file_tracked(mgr: BackupManager, path: str | os.PathLike, content: str | bytes,
                       *, mode: int | None = None) -> None:
    """受管写文件：先备份，再原子替换写。"""
    mgr.track(Path(path))
    atomic_write(path, content, mode=mode)
    mgr.capture_after()


@operation_locked
def copy_file_tracked(mgr: BackupManager, src: str | os.PathLike, dest: str | os.PathLike,
                      *, mode: int | None = None) -> None:
    """受管复制文件（用于图片、二进制等）。"""
    s, d = Path(src), Path(dest)
    mgr.track(d)
    d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(s, d)
    if mode is not None:
        os.chmod(d, mode)
    mgr.capture_after()
