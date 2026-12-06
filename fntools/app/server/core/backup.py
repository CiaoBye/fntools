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
import stat
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
import copy as _copy

from . import env
from . import fs as _fs
from . import log as _log
from .fs import CHUNK, fsync_dir as _fsync_dir, sha256_file
from .locking import OPERATIONS, operation_locked
from .store import save_json_atomic as _save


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


def _blob_digest(path: Path) -> str | None:
    try:
        return sha256_file(path)
    except OSError:
        return None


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
    after_target: str | None = None
    after_dir_digest: str | None = None
    # 备份时原文件的属主；还原需要新建文件时恢复（旧记录没有该字段，保持 None）
    uid: int | None = None
    gid: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _dir_manifest_digest(root: Path) -> str:
    """计算目录树的结构与内容摘要，用于目录回滚前的外部漂移检测。"""
    if not root.is_dir() or root.is_symlink():
        return ""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        h.update(f"D:{os.path.relpath(dirpath, root)}\n".encode("utf-8", "surrogateescape"))
        for name in list(dirnames):
            p = Path(dirpath) / name
            if p.is_symlink():
                dirnames.remove(name)
                h.update(f"L:{os.path.relpath(p, root)}->{os.readlink(p)}\n".encode("utf-8", "surrogateescape"))
        for name in filenames:
            p = Path(dirpath) / name
            rel = os.path.relpath(p, root)
            if p.is_symlink():
                h.update(f"L:{rel}->{os.readlink(p)}\n".encode("utf-8", "surrogateescape"))
            elif p.is_file():
                h.update(f"F:{rel}:{sha256_file(p)}\n".encode("utf-8", "surrogateescape"))
            else:
                h.update(f"O:{rel}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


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
        return asdict(self)

    @classmethod
    def load(cls, path: Path) -> "BackupRecord":
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("备份记录必须为 JSON 对象")
        raw.setdefault("phase", "committed" if raw.get("applied") else "pending")
        if not raw.get("created_ns"):
            # Freeze legacy fallback when this record is next saved, so a
            # partial rollback cannot reorder it on subsequent attempts.
            try:
                seconds = _dt.datetime.strptime(raw["created_at"], "%Y-%m-%d %H:%M:%S").timestamp()
                raw["created_ns"] = int(seconds * 1_000_000_000) + path.stat().st_mtime_ns % 1_000_000_000
            except (KeyError, ValueError):
                raw["created_ns"] = path.stat().st_mtime_ns
        known = set(BackupItem.__dataclass_fields__)
        items = [BackupItem(**{k: v for k, v in it.items() if k in known})
                 for it in raw.pop("items", [])]
        rec_known = set(cls.__dataclass_fields__) - {"items"}
        filtered = {k: v for k, v in raw.items() if k in rec_known}
        return cls(items=items, **filtered)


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

    @classmethod
    def for_record(cls, record: BackupRecord) -> "BackupManager":
        """基于已有备份记录构造管理器（避免绕过构造函数的 __new__ 写法）。"""
        mgr = cls.__new__(cls)
        mgr.record = record
        items = getattr(record, "items", None)
        mgr._counter = len(items) if isinstance(items, (list, tuple)) else 0
        return mgr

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
                item.kind = "file"
                item.existed = True
                (item.sha256, item.blob, item.size, item.mode,
                 item.uid, item.gid) = self._snapshot_file(p)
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
    def _snapshot_file(self, src: Path) -> tuple[str, str, int, str, int, int]:
        """单 fd 边读边算哈希并按内容去重存盘（防 TOCTOU）。"""
        blob_root = env.BACKUP_DIR / "blobs"
        blob_root.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(src, flags), "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise BackupError(f"拒绝备份非常规文件（如 FIFO/设备）：{src}")
            tmp_fd, tmp_name = tempfile.mkstemp(dir=str(blob_root), prefix=".incoming-", suffix=".tmp")
            h, size = hashlib.sha256(), 0
            try:
                with os.fdopen(tmp_fd, "wb") as out:
                    while chunk := fh.read(CHUNK):
                        h.update(chunk)
                        out.write(chunk)
                        size += len(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                rel = self._store_blob(Path(tmp_name), h.hexdigest())
            finally:
                try:
                    os.unlink(tmp_name)
                except FileNotFoundError:
                    pass
        return h.hexdigest(), rel, size, oct(st.st_mode & 0o7777), st.st_uid, st.st_gid

    def _store_blob(self, tmp: Path, digest: str) -> str:
        """把已 fsync 的临时文件按内容哈希去重落盘（rename 前已落盘，断电不留半截块）。"""
        shard = env.BACKUP_DIR / "blobs" / digest[:2]
        shard.mkdir(parents=True, exist_ok=True)
        dest = shard / digest
        if not dest.exists() or _blob_digest(dest) != digest:
            os.replace(tmp, dest)
            _fsync_dir(shard)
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
                if p.is_symlink():
                    item.after_target = os.readlink(p)
                elif p.exists() and p.is_dir():
                    item.after_size = -1
                    item.after_dir_digest = _dir_manifest_digest(p)
                elif p.exists() and p.is_file():
                    st = p.stat()
                    item.after_sha256 = sha256_file(p)
                    item.after_size = st.st_size
                    item.after_mtime = st.st_mtime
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
    def rollback(self, *, force: bool = False, retain_if: Any = None,
                 by_id: dict[str, BackupRecord] | None = None) -> dict[str, Any]:
        """按登记逆序还原所有路径。

        retain_if(item, path) 返回 True 时，发生漂移的文件保持现状并视为已完成：
        用于补丁已精确移除自身改动、文件中仍保留其他补丁改动的场景。
        """
        result = {"restored": [], "removed": [], "skipped": [], "errors": [],
                  "retained": []}
        records, error = self._rollback_chain(by_id)
        if error:
            result["errors"].append({"path": "", "error": error})
            return result
        target = records[-1]
        if not target.reverted:
            self._rollback_items(target, result, force=force, retain_if=retain_if)
        if not (result["errors"] or result["skipped"]):
            for record in reversed(records[:-1]):
                record.reverted = True
                record.phase = "reverted"
                record.reverted_at = _now()
                record.save()
        return result

    def _rollback_chain(self, by_id: dict[str, BackupRecord] | None = None) -> tuple[list[BackupRecord], str]:
        if by_id is None and self.record.path.exists():
            self.record = BackupRecord.load(self.record.path)
        # 停用事务须继续恢复「启用」的原始快照，否则会把已停用的补丁装回来。
        records = [self.record]
        visited = {self.record.backup_id}
        while not records[-1].reverted and records[-1].meta.get("recovery_role") == "revert":
            source_id = records[-1].meta.get("source_backup_id")
            if not isinstance(source_id, str) or not source_id:
                return records, "停用事务缺少原始恢复点，请重试停用对应补丁"
            if source_id in visited:
                return records, "停用事务的原始恢复点引用形成循环，请检查备份记录"
            if by_id is None:
                by_id = {rec.backup_id: rec for rec in list_records()}
            source = by_id.get(source_id)
            if source is None:
                return records, "停用事务缺少原始恢复点，请重试停用对应补丁"
            records.append(source)
            visited.add(source.backup_id)
        return records, ""

    def _rollback_items(self, record: BackupRecord, result: dict[str, Any], *,
                        force: bool, retain_if: Any) -> None:
        completed = set(record.rollback_completed)
        record.phase = "rollback-pending"
        record.save()
        for index in range(len(record.items) - 1, -1, -1):
            if index in completed:
                continue
            item = record.items[index]
            action, reason = self._rollback_item(record, item, force=force, retain_if=retain_if)
            if action == "skip":
                result["skipped"].append({"path": item.path, "reason": reason})
                continue
            if action == "error":
                result["errors"].append({"path": item.path, "error": reason})
                continue
            completed.add(index)
            bucket = {"restore": "restored", "remove": "removed", "retain": "retained"}.get(action)
            if bucket:
                result[bucket].append(item.path)

        record.rollback_completed = sorted(completed)
        ok = not result["errors"] and not result["skipped"] and len(completed) == len(record.items)
        record.reverted = ok
        record.phase = "reverted" if ok else "rollback-pending"
        record.reverted_at = _now() if ok else None
        record.save()
        _log.audit("backup.rollback", patch=record.patch_id,
                   result="ok" if ok else "partial",
                   detail=f"backup_id={record.backup_id} restored={len(result['restored'])} "
                          f"removed={len(result['removed'])} skipped={len(result['skipped'])} "
                          f"errors={len(result['errors'])}")

    def _rollback_item(self, record: BackupRecord, item: BackupItem, *,
                       preview: bool = False, force: bool = False,
                       retain_if: Any = None) -> tuple[str, str]:
        p = Path(item.path)
        try:
            if not force and not record.applied and not item.after_sha256:
                if not item.existed and not p.exists() and not p.is_symlink():
                    return "unchanged", "新增路径尚不存在"
                if (item.kind == "file" and item.sha256 and p.is_file() and not p.is_symlink()
                        and sha256_file(p) == item.sha256):
                    return "unchanged", "文件仍为备份时的内容"
                return "skip", "未提交事务缺少写入后校验，无法确认后续改动；核对后可使用 force 还原"

            if not item.existed:
                if not p.exists() and not p.is_symlink():
                    return "unchanged", "新增路径已不存在"
                drift = self._drifted(item, p)
                if drift and not force:
                    return "skip", drift
                if not preview:
                    self._remove_path(p)
                return "remove", ""

            if item.kind == "symlink":
                if item.target is None:
                    return "error", "符号链接备份缺少目标"
                if not force and p.is_symlink() and os.readlink(p) == item.target:
                    return "unchanged", "符号链接已与原备份一致"
                if not force and (p.is_symlink() or p.exists()):
                    if p.is_symlink():
                        cur_target = os.readlink(p)
                        if item.after_target is not None and cur_target != item.after_target:
                            return "skip", "符号链接在补丁应用后被外部修改，已跳过（如需强制回滚请使用 force）"
                    else:
                        return "skip", "原符号链接路径已被其他文件或目录占用，已跳过（如需强制回滚请使用 force）"
                if not preview:
                    if p.is_dir() and not p.is_symlink():
                        shutil.rmtree(p)
                    tmp_link = p.with_name(f".{p.name}.fntools-lnk-{uuid.uuid4().hex[:8]}")
                    try:
                        os.symlink(item.target, tmp_link)
                        os.replace(tmp_link, p)
                        _fsync_dir(p.parent)
                    except BaseException:
                        try:
                            tmp_link.unlink()
                        except OSError:
                            pass
                        raise
                return "restore", ""

            if item.kind == "dir":
                src_dir = env.BACKUP_DIR / item.blob if item.blob else None
                if src_dir is None or not src_dir.is_dir():
                    return "error", "目录备份内容缺失"
                if p.is_symlink() or (p.exists() and not p.is_dir()):
                    if not force:
                        return "skip", "原目录路径已被其他文件或符号链接占用，已跳过（如需强制回滚请使用 force）"
                    return "error", "原目录路径已被其他文件占用"
                if not force and p.is_dir() and item.after_dir_digest:
                    if _dir_manifest_digest(p) != item.after_dir_digest:
                        return "skip", "目录在补丁应用后被外部修改，已跳过（如需强制回滚请使用 force）"
                if not preview:
                    parent = p.parent
                    parent.mkdir(parents=True, exist_ok=True)
                    stage = parent / f".{p.name}.fntools-restore-{uuid.uuid4().hex[:8]}"
                    old_stage = parent / f".{p.name}.fntools-old-{uuid.uuid4().hex[:8]}"
                    moved_old = False
                    try:
                        shutil.copytree(src_dir, stage, symlinks=True)
                        if p.exists():
                            os.replace(p, old_stage)
                            moved_old = True
                        os.replace(stage, p)
                        _fsync_dir(parent)
                    except BaseException:
                        if stage.exists():
                            shutil.rmtree(stage, ignore_errors=True)
                        if moved_old and old_stage.exists() and not p.exists():
                            try:
                                os.replace(old_stage, p)
                            except OSError:
                                pass
                        raise
                    if moved_old and old_stage.exists():
                        shutil.rmtree(old_stage, ignore_errors=True)
                return "restore", ""

            if not item.blob:
                return "error", "文件备份内容缺失"
            drift = self._drifted_restore(item, p)
            if drift and not force:
                if retain_if is not None and retain_if(item, p):
                    return "retain", ""
                return "skip", drift
            src = env.BACKUP_DIR / item.blob
            if not src.is_file():
                return "error", "文件备份内容缺失或不可读"
            if p.is_dir() and not p.is_symlink():
                return "error", "原文件路径已被目录占用"
            if preview:
                digest = sha256_file(src)
            else:
                data = src.read_bytes()
                digest = hashlib.sha256(data).hexdigest() if item.sha256 else ""
            if item.sha256 and digest != item.sha256:
                return "error", "备份内容校验失败（sha256 不匹配），已拒绝还原该项"
            # 内容已与原备份完全一致（如已被系统恢复进程还原），跳过原子写入避免重复触发重建
            if (not force and item.sha256 and p.is_file() and not p.is_symlink()
                    and sha256_file(p) == item.sha256):
                if not preview:
                    st = p.stat()
                    if item.mode:
                        want_mode = int(item.mode, 8)
                        if (st.st_mode & 0o7777) != want_mode:
                            os.chmod(p, want_mode)
                    if (item.uid is not None and item.gid is not None
                            and (st.st_uid, st.st_gid) != (item.uid, item.gid)):
                        _restore_owner(p, item)
                return "unchanged", "文件内容已与原备份一致"
            if not preview:
                atomic_write(p, data, mode=int(item.mode, 8) if item.mode else None)
                _restore_owner(p, item)
            return "restore", ""
        except OSError as exc:
            return "error", str(exc)

    @staticmethod
    def _remove_path(path: Path) -> None:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()

    def _preview_rollback(self) -> dict[str, Any]:
        records, error = self._rollback_chain()
        target, items = records[-1], []
        if error:
            items.append({"path": "", "action": "error", "reason": error})
        else:
            completed = set(target.rollback_completed)
            for idx in range(len(target.items) - 1, -1, -1):
                item = target.items[idx]
                action, reason = (("unchanged", "此条目已处理") if (target.reverted or idx in completed)
                                  else self._rollback_item(target, item, preview=True))
                row = {"path": item.path, "action": action}
                if reason:
                    row["reason"] = reason
                items.append(row)
        result = {"ok": all(i["action"] not in {"skip", "error"} for i in items),
                  "backup_id": self.record.backup_id, "phase": self.record.phase, "items": items}
        if len(records) > 1:
            result["source_backup_id"] = target.backup_id
        return result

    def _drifted(self, item: BackupItem, p: Path) -> str | None:
        """检测"补丁新增的文件"在应用后是否被外部改动过（避免误删）。"""
        try:
            if p.is_symlink():
                return "新增路径已被替换为符号链接，已保留（如需强制回滚请使用 force）"
            if p.is_dir():
                return "新增路径已被目录占用，已保留（如需强制回滚请使用 force）"
            if item.after_sha256 and p.is_file():
                if sha256_file(p) != item.after_sha256:
                    return "文件在补丁应用后被外部修改，已保留（如需强制回滚请使用 force）"
        except OSError:
            return None
        return None

    def _drifted_restore(self, item: BackupItem, p: Path) -> str | None:
        """还原前的漂移检测：比较当前哈希与补丁应用后哈希，被外部覆盖则跳过。"""
        try:
            if p.is_symlink():
                return "原文件路径已被符号链接占用，还原会覆盖链接，已跳过。确认要还原请使用 force"
            if not p.exists() or p.is_dir() or not p.is_file():
                return None
            cur_sha = sha256_file(p)
            if item.sha256 and cur_sha == item.sha256:
                return None
            if item.blob:
                original = _content_digest(env.BACKUP_DIR / item.blob)
                if original and original == _content_digest(p):
                    return None
            if item.after_sha256 and cur_sha != item.after_sha256:
                return ("文件在补丁应用后被外部修改（可能是系统或应用升级），"
                        "还原会覆盖较新内容，已跳过。确认要还原请使用 force")
        except OSError:
            return None
        return None


# ---- 全局查询 / 批量操作 ----------------------------------------------------
_RECORD_CACHE: dict[str, tuple[tuple[int, int, int, int], BackupRecord | None, dict[str, str] | None]] = {}


def _clone_record(rec: BackupRecord) -> BackupRecord:
    cloned = _copy.copy(rec)
    cloned.items = [_copy.copy(it) for it in rec.items]
    cloned.meta = dict(rec.meta)
    cloned.rollback_completed = list(rec.rollback_completed)
    return cloned


def scan_records() -> tuple[list[BackupRecord], list[dict[str, str]]]:
    """扫描备份目录，返回 (有效记录列表, 不可读/损坏记录错误列表)。"""
    try:
        entries = sorted((e for e in os.scandir(env.BACKUP_DIR) if e.name.endswith(".json") and e.is_file()), key=lambda e: e.name)
    except OSError:
        return [], []
    out, corrupt = [], []
    for entry in entries:
        fpath, stem = entry.path, entry.name[:-5]
        try:
            st = entry.stat()
            stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError as exc:
            corrupt.append({"path": fpath, "backup_id": stem, "error": f"备份记录损坏或不可读：{exc}"})
            continue
        hit = _RECORD_CACHE.get(fpath)
        if hit is not None and hit[0] == stamp:
            if hit[1] is not None:
                out.append(_clone_record(hit[1]))
            elif hit[2] is not None:
                corrupt.append(dict(hit[2]))
            continue
        try:
            rec = BackupRecord.load(Path(fpath))
            if rec.backup_id != stem:
                raise ValueError("备份 ID 与文件名不符")
            if len(_RECORD_CACHE) > 4096:
                _RECORD_CACHE.clear()
            _RECORD_CACHE[fpath] = (stamp, rec, None)
            out.append(_clone_record(rec))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            err = {"path": fpath, "backup_id": stem, "error": f"备份记录损坏或不可读：{exc}"}
            _RECORD_CACHE[fpath] = (stamp, None, err)
            corrupt.append(dict(err))
    out.sort(key=lambda rec: rec.created_ns, reverse=True)
    return out, corrupt


def list_records() -> list[BackupRecord]:
    return scan_records()[0]


def find_record(backup_id: str) -> BackupRecord | None:
    if not backup_id or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
        return None
    p = env.BACKUP_DIR / f"{backup_id}.json"
    fpath = str(p)
    try:
        st = os.stat(fpath)
        stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    hit = _RECORD_CACHE.get(fpath)
    if hit is not None and hit[0] == stamp:
        return _clone_record(hit[1]) if hit[1] is not None else None
    try:
        rec = BackupRecord.load(p)
        if rec.backup_id != backup_id:
            return None
        _RECORD_CACHE[fpath] = (stamp, rec, None)
        return _clone_record(rec)
    except (OSError, ValueError, TypeError, AttributeError):
        return None


@operation_locked
def preview_rollback(backup_id: str) -> dict[str, Any] | None:
    """沿用默认（非强制）回滚规则检查记录、当前文件及恢复点，不改动备份或文件。"""
    record = find_record(backup_id)
    if record is None:
        return None
    return BackupManager.for_record(record)._preview_rollback()


@operation_locked
def rollback_record(backup_id: str, *, force: bool = False) -> dict[str, Any] | None:
    """在操作锁内读取并还原记录，避免并发删除后从过时的内存记录恢复。"""
    record = find_record(backup_id)
    if record is None:
        return None
    return BackupManager.for_record(record).rollback(force=force)


@operation_locked
def rollback_all(force: bool = False) -> list[dict[str, Any]]:
    """一键回滚：按时间逆序还原所有尚未回滚的补丁，并显式暴露不可读的坏记录。"""
    records, corrupt = scan_records()
    by_id = {rec.backup_id: rec for rec in records}
    reconcile_superseded(by_id=by_id)
    results = []
    for rec in records:
        if rec.reverted:
            continue
        res = BackupManager.for_record(rec).rollback(force=force, by_id=by_id)
        res.update(backup_id=rec.backup_id, patch_id=rec.patch_id)
        results.append(res)
    for bad in corrupt:
        results.append({
            "backup_id": bad["backup_id"], "patch_id": "",
            "restored": [], "removed": [], "skipped": [], "retained": [],
            "errors": [{"path": bad["path"], "error": bad["error"]}],
        })
    return results


@operation_locked
def retire_superseded(patch_id: str, keep_id: str | None, *,
                      by_id: dict[str, BackupRecord] | None = None) -> int:
    """把同一补丁中已被 keep_id 取代的未回滚记录标记为已退役。

    重新应用补丁时，状态只引用当前恢复点；旧记录的「原文」是中间注入状态
    或已被应用升级换掉的旧资源，保留为未回滚会让一键回滚/卸载误还原旧文件。
    """
    if not keep_id:
        return 0
    if by_id is None:
        by_id = {rec.backup_id: rec for rec in list_records()}
    keep = by_id.get(keep_id)
    if (not keep or keep.patch_id != patch_id or keep.reverted or not keep.items
            or not keep.applied or keep.phase != "committed" or not str(keep.reason or "").startswith("apply ")):
        return 0
    count = 0
    for rec in by_id.values():
        # 只处理补丁启用事务产生的记录；封面更换等功能性操作的恢复点各自独立。
        if (rec.patch_id != patch_id or rec.backup_id == keep_id or rec.reverted
                or not rec.applied or rec.phase != "committed"
                or not str(rec.reason or "").startswith("apply ")
                or rec.meta.get("recovery_role") == "revert"
                or (rec.created_ns >= keep.created_ns and rec.backup_id != keep.meta.get("folded_apply_id"))):
            continue
        rec.reverted = True
        rec.phase = "reverted"
        rec.reverted_at = _now()
        rec.meta["superseded_by"] = keep_id
        rec.save()
        count += 1
        _log.audit("backup.retire", patch=patch_id,
                   detail=f"backup_id={rec.backup_id} superseded_by={keep_id}")
    return count


@operation_locked
def reconcile_superseded(patch_id: str | None = None, *, by_id: dict[str, BackupRecord] | None = None) -> None:
    """以已落盘的补丁恢复点为准，完成中断后尚未执行的旧记录退役。"""
    from . import store as _store_mod

    patches = ({patch_id: _store_mod.patch_state(patch_id)} if patch_id is not None
               else _store_mod.STATE.get("patches", {}))
    if _store_mod.STATE.read_error or not isinstance(patches, dict):
        return
    for pid, state in patches.items():
        bid = state.get("backup_id") if isinstance(state, dict) else None
        if isinstance(bid, str) and bid:
            if patch_id is not None and by_id is None:
                retire_superseded(pid, bid)
                return
            if by_id is None:
                by_id = {rec.backup_id: rec for rec in list_records()}
            retire_superseded(pid, bid, by_id=by_id)


@operation_locked
def gc_blobs(scan: tuple[list[BackupRecord], list[dict[str, str]]] | None = None) -> int:
    """删除不再被任何备份记录引用的内容块。"""
    blob_root = env.BACKUP_DIR / "blobs"
    if not blob_root.is_dir():
        return 0
    records, corrupt = scan_records() if scan is None else scan
    if corrupt:
        _log.warn(f"已中止本次 blob 回收以防误删：{corrupt[0]['error']}", tag="backup")
        return 0
    referenced = {it.blob for r in records for it in r.items if it.blob and it.kind == "file"}
    removed, now = 0, time.time()
    for blob in blob_root.glob("*/*"):
        if str(blob.relative_to(env.BACKUP_DIR)) in referenced or not blob.is_file():
            continue
        try:
            if now - blob.stat().st_mtime >= 3600:
                blob.unlink()
                removed += 1
        except OSError:
            continue
    return removed


@operation_locked
def prune(keep_days: int = 30) -> int:
    """清理过期备份（状态损坏 fail-closed 且保护活跃恢复链）。"""
    if _state_read_error():
        return 0
    cutoff = time.time() - keep_days * 86400
    records, corrupt = scan_records()
    owners = active_backup_owners(records)
    candidates = [
        rec for rec in records
        if rec.reverted and not _record_owner(rec, owners) and rec.path.exists() and rec.path.stat().st_mtime < cutoff
    ]
    return _delete_records(records, corrupt, candidates)


def walk_single_item_ancestors(
    head: BackupRecord,
    all_records: list[BackupRecord],
    *,
    exclude_id: str | None = None,
    include_ties: bool = False,
    _bucket_index: dict[tuple[str, str, str], list[BackupRecord]] | None = None,
) -> list[BackupRecord]:
    """从单个目标文件的活跃恢复点出发，按 before/after sha256 链回溯其全部旧版连续祖先记录。"""
    if len(head.items) != 1 or not hasattr(head.items[0], "path"):
        return [head]
    target_key = os.path.normpath(str(head.items[0].path))
    if _bucket_index is None:
        _bucket_index = {}
        for r in all_records:
            if (r.patch_id == head.patch_id and r.applied and not r.reverted
                    and r.backup_id != exclude_id and len(r.items) == 1):
                it = r.items[0]
                after_h = getattr(it, "after_sha256", None)
                if after_h:
                    k = (r.patch_id, os.path.normpath(str(it.path)), after_h)
                    _bucket_index.setdefault(k, []).append(r)
    result = [head]
    visited = {head.backup_id}
    cur = head
    while getattr(cur.items[0], "existed", False) and getattr(cur.items[0], "sha256", None):
        cur_ns = getattr(cur, "created_ns", 0) or 0
        bucket = _bucket_index.get((head.patch_id, target_key, cur.items[0].sha256), ())
        cands = [
            r for r in bucket
            if r.backup_id not in visited and r.backup_id != exclude_id
            and ((getattr(r, "created_ns", 0) < cur_ns) if (cur_ns and getattr(r, "created_ns", 0))
                 else (r.created_at <= cur.created_at))
        ]
        if not cands:
            break
        chosen = max(cands, key=lambda r: getattr(r, "created_ns", 0))
        if include_ties:
            for cand in cands:
                if cand.backup_id not in visited:
                    result.append(cand)
                    visited.add(cand.backup_id)
        else:
            result.append(chosen)
            visited.add(chosen.backup_id)
        cur = chosen
    return result


def active_backup_owners(all_records: list[BackupRecord] | None = None) -> dict[str, str]:
    """汇总所有当前仍在使用的恢复点 ID -> 所属补丁 ID（列表展示与删除校验共用）。"""
    from . import store as _store_mod

    owners: dict[str, str] = {}
    if all_records is None:
        all_records = list_records()
    by_id = {rec.backup_id: rec for rec in all_records}
    bucket_index: dict[tuple[str, str, str], list[BackupRecord]] = {}
    for r in all_records:
        if r.applied and not r.reverted and len(r.items) == 1:
            it = r.items[0]
            after_h = getattr(it, "after_sha256", None)
            if after_h:
                bucket_index.setdefault((r.patch_id, os.path.normpath(str(it.path)), after_h), []).append(r)

    def _mark_chain(start_id: str, pid: str) -> None:
        cur_id: str | None = start_id
        seen_ids: set[str] = set()
        head: BackupRecord | None = None
        while cur_id and cur_id not in seen_ids:
            seen_ids.add(cur_id)
            owners.setdefault(cur_id, pid)
            rec = by_id.get(cur_id)
            if rec is None:
                break
            meta = getattr(rec, "meta", None)
            src_id = meta.get("source_backup_id") if isinstance(meta, dict) else None
            if isinstance(src_id, str) and src_id:
                owners.setdefault(src_id, pid)
            if rec.reverted:
                sup = meta.get("superseded_by") if isinstance(meta, dict) else None
                cur_id = sup if isinstance(sup, str) and sup else None
                continue
            head = rec
            break
        if head is not None:
            for ancestor in walk_single_item_ancestors(head, all_records, include_ties=True, _bucket_index=bucket_index):
                owners.setdefault(ancestor.backup_id, pid)

    patches = _store_mod.STATE.get("patches", {}) or {}
    if isinstance(patches, dict):
        for pid, state in patches.items():
            if not isinstance(state, dict):
                continue
            bid = state.get("backup_id")
            if isinstance(bid, str) and bid:
                _mark_chain(bid, pid)
            assignments = state.get("assignments")
            if isinstance(assignments, dict):
                for entry in assignments.values():
                    if not isinstance(entry, dict):
                        continue
                    ebid = entry.get("backup_id")
                    if isinstance(ebid, str) and ebid:
                        _mark_chain(ebid, pid)
    for rec in all_records:
        if rec.reverted:
            continue
        if _is_interrupted(rec, patches, by_id):
            owners.setdefault(rec.backup_id, rec.patch_id)
            src_id = rec.meta.get("source_backup_id") if isinstance(rec.meta, dict) else None
            if isinstance(src_id, str) and src_id:
                _mark_chain(src_id, rec.patch_id)
    return owners


def _state_read_error() -> str:
    from . import store as _store_mod
    _store_mod.STATE.all()
    return str(_store_mod.STATE.read_error or "")


def in_use_by(backup_id: str) -> str | None:
    """返回仍以该记录为当前恢复点的补丁 ID；状态文件损坏时拒绝判定为无主。"""
    rec = find_record(backup_id)
    if rec is None:
        return None
    return "state-unreadable" if _state_read_error() else _record_owner(rec, active_backup_owners())


def _record_owner(rec: BackupRecord, owners: dict[str, str]) -> str | None:
    sup = rec.meta.get("superseded_by") if isinstance(rec.meta, dict) else None
    return owners.get(rec.backup_id) if (not rec.reverted or (isinstance(sup, str) and sup)) else None


def _is_interrupted(rec: BackupRecord, patches: Any, by_id: dict[str, BackupRecord]) -> bool:
    if rec.reverted or not rec.items:
        return False
    if rec.phase in {"pending", "rollback-pending"}:
        return True
    state = patches.get(rec.patch_id) if isinstance(patches, dict) else None
    bid = state.get("backup_id") if isinstance(state, dict) else None
    current = by_id.get(bid) if isinstance(bid, str) else None
    return bool((getattr(rec, "meta", None) or {}).get("state_handoff") and (not current or current.patch_id != rec.patch_id
                or (rec.created_ns > current.created_ns and rec.backup_id != current.meta.get("folded_apply_id"))))


@operation_locked
def interrupted_records() -> list[BackupRecord]:
    """列出待回滚、未提交或已提交但尚未交接到状态文件的事务。"""
    from . import store as _store_mod

    patches = _store_mod.STATE.get("patches", {})
    records = {r.backup_id: r for r in list_records()}
    return [rec for rec in records.values() if _is_interrupted(rec, patches, records)]


@operation_locked
def delete_record(backup_id: str) -> bool:
    """删除指定的备份记录及其相关目录快照。"""
    records, corrupt = scan_records()
    rec = next((r for r in records if r.backup_id == backup_id), None)
    return bool(rec and _delete_records(records, corrupt, [rec]))


def _delete_records(records: list[BackupRecord], corrupt: list[dict[str, str]],
                    candidates: list[BackupRecord]) -> int:
    removed = {rec.backup_id for rec in candidates if _delete_record_files(rec)}
    if removed:
        gc_blobs(([rec for rec in records if rec.backup_id not in removed], corrupt))
    return len(removed)


def _delete_record_files(rec: BackupRecord) -> bool:
    try:
        shutil.rmtree(env.BACKUP_DIR / "trees" / rec.backup_id, ignore_errors=True)
        rec.path.unlink()
        _log.audit("backup.delete", patch=rec.patch_id, detail=f"backup_id={rec.backup_id}")
        return True
    except OSError as exc:
        _log.error(f"删除备份记录 {rec.backup_id} 失败：{exc}")
        return False


@operation_locked
def delete_reverted_records() -> int:
    """批量删除所有状态为已回滚且未被活跃恢复链引用的备份记录。"""
    if _state_read_error():
        _log.warn("状态文件损坏或不可读，拒绝批量清理已回滚备份记录", tag="backup")
        return 0
    records, corrupt = scan_records()
    owners = active_backup_owners(records)
    return _delete_records(records, corrupt, [r for r in records if r.reverted and not _record_owner(r, owners)])


def _restore_owner(path: Path, item: BackupItem) -> None:
    if item.uid is None or item.gid is None or not hasattr(os, "chown"):
        return
    try:
        os.chown(path, item.uid, item.gid, follow_symlinks=False)
    except (OSError, NotImplementedError):
        pass


def atomic_write(path: str | os.PathLike, content: str | bytes, *, mode: int | None = None) -> None:
    _fs.atomic_write(path, content, mode=mode)


@operation_locked
def write_file_tracked(mgr: BackupManager, path: str | os.PathLike, content: str | bytes,
                       *, mode: int | None = None) -> None:
    mgr.track(Path(path))
    atomic_write(path, content, mode=mode)
    mgr.capture_after()


@operation_locked
def copy_file_tracked(mgr: BackupManager, src: str | os.PathLike, dest: str | os.PathLike,
                      *, mode: int | None = None) -> None:
    s, d = Path(src), Path(dest)
    mgr.track(d)
    d.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(d.parent), prefix=".fntools-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as dst_fh, s.open("rb") as src_fh:
            while chunk := src_fh.read(CHUNK):
                dst_fh.write(chunk)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        if d.exists() and not d.is_symlink():
            _fs.preserve_file_meta(d, tmp_name, mode=mode)
        else:
            os.chmod(tmp_name, mode if mode is not None else s.stat().st_mode & 0o7777)
        os.replace(tmp_name, d)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    mgr.capture_after()
