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

CHUNK = 1 << 20


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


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

    @property
    def path(self) -> Path:
        return env.BACKUP_DIR / f"{self.backup_id}.json"

    def save(self) -> None:
        env.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def load(cls, path: Path) -> "BackupRecord":
        raw = json.loads(path.read_text(encoding="utf-8"))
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
        self.record.items.append(item)
        return item

    def track_all(self, paths: list[str | os.PathLike]) -> None:
        for p in paths:
            self.track(p)

    def note(self, key: str, value: Any) -> None:
        """记录补丁自定义信息（回滚时需要）。"""
        self.record.meta[key] = value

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
    def commit(self) -> BackupRecord:
        """记录所有被跟踪路径的"应用后"状态并落盘。"""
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
        self.record.applied = True
        self.record.applied_at = _now()
        self.record.save()
        _log.audit("backup.commit", patch=self.record.patch_id,
                   detail=f"backup_id={self.record.backup_id} items={len(self.record.items)}")
        return self.record

    def rollback(self, *, force: bool = False) -> dict[str, Any]:
        """按登记逆序还原所有路径。"""
        result = {"restored": [], "removed": [], "skipped": [], "errors": []}
        completed = set(self.record.rollback_completed)
        for index in range(len(self.record.items) - 1, -1, -1):
            if index in completed:
                continue
            item = self.record.items[index]
            p = Path(item.path)
            try:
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
                            result["skipped"].append({"path": str(p), "reason": drift})
                            continue
                        src = env.BACKUP_DIR / item.blob
                        p.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, p)
                        if item.mode:
                            os.chmod(p, int(item.mode, 8))
                        result["restored"].append(str(p))
                        completed.add(index)
                    else:
                        result["errors"].append({"path": str(p), "error": "文件备份内容缺失"})
            except OSError as exc:
                result["errors"].append({"path": str(p), "error": str(exc)})

        self.record.rollback_completed = sorted(completed)
        ok = not result["errors"] and not result["skipped"] and len(completed) == len(self.record.items)
        self.record.reverted = ok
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
    for f in sorted(env.BACKUP_DIR.glob("*.json"), reverse=True):
        try:
            out.append(BackupRecord.load(f))
        except (OSError, ValueError, TypeError):
            continue
    return out


def find_record(backup_id: str) -> BackupRecord | None:
    for rec in list_records():
        if rec.backup_id == backup_id:
            return rec
    return None


def rollback_all(force: bool = False) -> list[dict[str, Any]]:
    """一键回滚：按时间逆序还原所有尚未回滚的补丁。"""
    results = []
    for rec in list_records():
        if rec.reverted or not rec.applied:
            continue
        mgr = BackupManager.__new__(BackupManager)
        mgr.record = rec
        mgr._counter = 0
        res = mgr.rollback(force=force)
        res["backup_id"] = rec.backup_id
        res["patch_id"] = rec.patch_id
        results.append(res)
    return results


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
        return True
    except OSError as exc:
        _log.error(f"删除备份记录 {backup_id} 失败：{exc}")
        return False


def delete_reverted_records() -> int:
    """批量删除所有状态为已回滚的备份记录。"""
    removed = 0
    for rec in list_records():
        if rec.reverted:
            if delete_record(rec.backup_id):
                removed += 1
    return removed


def write_file_tracked(mgr: BackupManager, path: str | os.PathLike, content: str | bytes,
                       *, mode: int | None = None) -> None:
    """受管写文件：先备份，再原子替换写。"""
    p = Path(path)
    mgr.track(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8") if isinstance(content, str) else content
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".fntools-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if mode is not None:
            os.chmod(tmp_name, mode)
        elif p.exists():
            os.chmod(tmp_name, p.stat().st_mode & 0o7777)
        os.replace(tmp_name, p)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def copy_file_tracked(mgr: BackupManager, src: str | os.PathLike, dest: str | os.PathLike,
                      *, mode: int | None = None) -> None:
    """受管复制文件（用于图片、二进制等）。"""
    s, d = Path(src), Path(dest)
    mgr.track(d)
    d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(s, d)
    if mode is not None:
        os.chmod(d, mode)
