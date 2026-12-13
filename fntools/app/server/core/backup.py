"""备份与回滚引擎 —— FnTools 的安全底座。"""
from __future__ import annotations

import copy as _copy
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

from . import env, fs as _fs, log as _log
from .fs import CHUNK, fsync_dir as _fsync_dir, sha256_file
from .locking import OPERATIONS, operation_locked
from .store import save_json_atomic as _save


def _content_digest(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
        return hashlib.sha256(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).hexdigest()
    except (OSError, EOFError, gzip.BadGzipFile):
        return None


def _now() -> str: return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _blob_digest(path: Path) -> str | None:
    try: return sha256_file(path)
    except OSError: return None


@dataclass
class BackupItem:
    path: str
    kind: str
    existed: bool
    blob: str | None = None
    mode: str | None = None
    target: str | None = None
    size: int | None = None
    sha256: str | None = None
    after_sha256: str | None = None
    after_size: int | None = None
    after_mtime: float | None = None
    after_target: str | None = None
    after_dir_digest: str | None = None
    uid: int | None = None
    gid: int | None = None

    def to_dict(self) -> dict[str, Any]: return asdict(self)


def _dir_manifest_digest(root: Path) -> str:
    if not root.is_dir() or root.is_symlink():
        return ""
    h = hashlib.sha256()
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns.sort(); fns.sort()
        h.update(f"D:{os.path.relpath(dp, root)}\n".encode("utf-8", "surrogateescape"))
        for name in list(dns):
            p = Path(dp) / name
            if p.is_symlink():
                dns.remove(name)
                h.update(f"L:{os.path.relpath(p, root)}->{os.readlink(p)}\n".encode("utf-8", "surrogateescape"))
        for name in fns:
            p = Path(dp) / name
            rel = os.path.relpath(p, root)
            entry = (f"L:{rel}->{os.readlink(p)}\n" if p.is_symlink()
                     else f"F:{rel}:{sha256_file(p)}\n" if p.is_file() else f"O:{rel}\n")
            h.update(entry.encode("utf-8", "surrogateescape"))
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
    rollback_completed: list[int] = field(default_factory=list)
    phase: str = "pending"
    created_ns: int = 0

    @property
    def path(self) -> Path: return env.BACKUP_DIR / f"{self.backup_id}.json"

    def save(self) -> None:
        env.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        _save(self.path, self.to_dict())

    def to_dict(self) -> dict[str, Any]: return asdict(self)

    @classmethod
    def load(cls, path: Path) -> "BackupRecord":
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("备份记录必须为 JSON 对象")
        raw.setdefault("phase", "committed" if raw.get("applied") else "pending")
        if not raw.get("created_ns"):
            try:
                sec = _dt.datetime.strptime(raw["created_at"], "%Y-%m-%d %H:%M:%S").timestamp()
                raw["created_ns"] = int(sec * 1_000_000_000) + path.stat().st_mtime_ns % 1_000_000_000
            except (KeyError, ValueError):
                raw["created_ns"] = path.stat().st_mtime_ns
        known = set(BackupItem.__dataclass_fields__)
        items = [BackupItem(**{k: v for k, v in it.items() if k in known}) for it in raw.pop("items", [])]
        rec_known = set(cls.__dataclass_fields__) - {"items"}
        return cls(items=items, **{k: v for k, v in raw.items() if k in rec_known})


class BackupError(RuntimeError):
    pass


class BackupManager:
    def __init__(self, patch_id: str, reason: str = "", *, meta: dict | None = None):
        env.ensure_dirs()
        self.record = BackupRecord(
            backup_id=f"{time.strftime('%Y%m%d-%H%M%S')}-{patch_id}-{uuid.uuid4().hex[:6]}",
            patch_id=patch_id, created_at=_now(), reason=reason, meta=meta or {},
        )
        self._counter = 0

    @classmethod
    def for_record(cls, record: BackupRecord) -> "BackupManager":
        mgr = cls.__new__(cls)
        mgr.record = record
        items = getattr(record, "items", None)
        mgr._counter = len(items) if isinstance(items, (list, tuple)) else 0
        return mgr

    @operation_locked
    def track(self, path: str | os.PathLike) -> BackupItem:
        p = Path(path)
        self._counter += 1
        item = BackupItem(path=str(p), kind="file", existed=False)
        try:
            if p.is_symlink():
                item.kind, item.existed, item.target = "symlink", True, os.readlink(p)
            elif p.is_dir():
                item.kind, item.existed, item.blob = "dir", True, self._snapshot_dir(p)
            elif p.exists():
                item.kind, item.existed = "file", True
                item.sha256, item.blob, item.size, item.mode, item.uid, item.gid = self._snapshot_file(p)
        except OSError as exc:
            raise BackupError(f"无法备份 {p}: {exc}") from exc
        with OPERATIONS:
            if not self.record.items:
                prev = max((r.created_ns for r in list_records()), default=0)
                self.record.created_ns = max(time.time_ns(), prev + 1)
            self.record.items.append(item)
            self.record.save()
        return item

    def track_all(self, paths: list[str | os.PathLike]) -> None:
        for p in paths:
            self.track(p)

    def note(self, key: str, value: Any) -> None:
        self.record.meta[key] = value
        if self.record.items:
            self.record.save()

    def _snapshot_file(self, src: Path) -> tuple[str, str, int, str, int, int]:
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
                        h.update(chunk); out.write(chunk); size += len(chunk)
                    out.flush(); os.fsync(out.fileno())
                rel = self._store_blob(Path(tmp_name), h.hexdigest())
            finally:
                try: os.unlink(tmp_name)
                except FileNotFoundError: pass
        return h.hexdigest(), rel, size, oct(st.st_mode & 0o7777), st.st_uid, st.st_gid

    def _store_blob(self, tmp: Path, digest: str) -> str:
        shard = env.BACKUP_DIR / "blobs" / digest[:2]
        shard.mkdir(parents=True, exist_ok=True)
        dest = shard / digest
        if not dest.exists() or _blob_digest(dest) != digest:
            os.replace(tmp, dest)
            _fsync_dir(shard)
        return str(dest.relative_to(env.BACKUP_DIR))

    def _snapshot_dir(self, src: Path) -> str:
        dest = env.BACKUP_DIR / "trees" / self.record.backup_id / f"{self._counter:03d}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(src, dest, symlinks=True)
        return str(dest.relative_to(env.BACKUP_DIR))

    @operation_locked
    def capture_after(self) -> None:
        for item in self.record.items:
            p = Path(item.path)
            try:
                if p.is_symlink():
                    item.after_target = os.readlink(p)
                elif p.exists() and p.is_dir():
                    item.after_size, item.after_dir_digest = -1, _dir_manifest_digest(p)
                elif p.exists() and p.is_file():
                    st = p.stat()
                    item.after_sha256, item.after_size, item.after_mtime = sha256_file(p), st.st_size, st.st_mtime
            except OSError as exc:
                _log.warn(f"记录写入后校验指纹失败（{p}）：{exc}", tag="backup")
        self.record.save()

    @operation_locked
    def commit(self) -> BackupRecord:
        self.capture_after()
        self.record.applied, self.record.phase, self.record.applied_at = True, "committed", _now()
        self.record.save()
        _log.audit("backup.commit", patch=self.record.patch_id, detail=f"backup_id={self.record.backup_id} items={len(self.record.items)}")
        return self.record

    @operation_locked
    def rollback(self, *, force: bool = False, retain_if: Any = None, by_id: dict[str, BackupRecord] | None = None,
                 finalize_reverted: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {"restored": [], "removed": [], "skipped": [], "errors": [], "retained": []}
        records, error = self._rollback_chain(by_id)
        if error:
            result["errors"].append({"path": "", "error": error})
            return result
        target = records[-1]
        if not target.reverted:
            self._rollback_items(target, result, force=force, retain_if=retain_if, finalize_reverted=finalize_reverted)
        if not (result["errors"] or result["skipped"]):
            for rec in reversed(records[:-1]):
                if finalize_reverted:
                    rec.reverted, rec.phase, rec.reverted_at = True, "reverted", _now()
                else:
                    rec.reverted, rec.phase, rec.reverted_at = False, "rollback-handoff", None
                rec.save()
        return result

    def _rollback_chain(self, by_id: dict[str, BackupRecord] | None = None) -> tuple[list[BackupRecord], str]:
        if by_id is None and self.record.path.exists():
            self.record = BackupRecord.load(self.record.path)
        records, visited = [self.record], {self.record.backup_id}
        while not records[-1].reverted and records[-1].meta.get("recovery_role") == "revert":
            src_id = records[-1].meta.get("source_backup_id")
            if not isinstance(src_id, str) or not src_id:
                return records, "停用事务缺少原始恢复点，请重试停用对应补丁"
            if src_id in visited:
                return records, "停用事务的原始恢复点引用形成循环，请检查备份记录"
            if by_id is None:
                by_id = {r.backup_id: r for r in list_records()}
            source = by_id.get(src_id)
            if source is None:
                return records, "停用事务缺少原始恢复点，请重试停用对应补丁"
            records.append(source)
            visited.add(source.backup_id)
        return records, ""

    def _rollback_items(self, record: BackupRecord, result: dict[str, Any], *, force: bool, retain_if: Any,
                        finalize_reverted: bool = True) -> None:
        completed = set(record.rollback_completed)
        record.phase = "rollback-pending"
        record.save()
        for idx in range(len(record.items) - 1, -1, -1):
            if idx in completed:
                continue
            item = record.items[idx]
            action, reason = self._rollback_item(record, item, force=force, retain_if=retain_if)
            if action == "skip":
                result["skipped"].append({"path": item.path, "reason": reason})
            elif action == "error":
                result["errors"].append({"path": item.path, "error": reason})
            else:
                completed.add(idx)
                if b := {"restore": "restored", "remove": "removed", "retain": "retained"}.get(action):
                    result[b].append(item.path)
        record.rollback_completed = sorted(completed)
        ok = not result["errors"] and not result["skipped"] and len(completed) == len(record.items)
        if ok and finalize_reverted:
            record.reverted, record.phase, record.reverted_at = True, "reverted", _now()
        elif ok:
            record.reverted, record.phase, record.reverted_at = False, "rollback-handoff", None
        else:
            record.reverted, record.phase, record.reverted_at = False, "rollback-pending", None
        record.save()
        _log.audit("backup.rollback", patch=record.patch_id, result="ok" if ok else "partial",
                   detail=f"backup_id={record.backup_id} restored={len(result['restored'])} removed={len(result['removed'])} skipped={len(result['skipped'])} errors={len(result['errors'])}")

    def _rollback_item(self, record: BackupRecord, item: BackupItem, *, preview: bool = False, force: bool = False, retain_if: Any = None) -> tuple[str, str]:
        p = Path(item.path)
        try:
            if not force and not record.applied and not item.after_sha256:
                if not item.existed and not p.exists() and not p.is_symlink():
                    return "unchanged", "新增路径尚不存在"
                if item.kind == "file" and item.sha256 and p.is_file() and not p.is_symlink() and sha256_file(p) == item.sha256:
                    return "unchanged", "文件仍为备份时的内容"
                return "skip", "未提交事务缺少写入后校验，无法确认后续改动；核对后可使用 force 还原"
            if not item.existed:
                if not p.exists() and not p.is_symlink():
                    return "unchanged", "新增路径已不存在"
                if not force and (drift := self._drifted(item, p)):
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
                        if item.after_target is not None and os.readlink(p) != item.after_target:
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
                        try: tmp_link.unlink()
                        except OSError: pass
                        raise
                return "restore", ""
            if item.kind == "dir":
                src_dir = env.BACKUP_DIR / item.blob if item.blob else None
                if src_dir is None or not src_dir.is_dir():
                    return "error", "目录备份内容缺失"
                if p.is_symlink() or (p.exists() and not p.is_dir()):
                    return ("error", "原目录路径已被其他文件占用") if force else ("skip", "原目录路径已被其他文件或符号链接占用，已跳过（如需强制回滚请使用 force）")
                if not force and p.is_dir() and item.after_dir_digest and _dir_manifest_digest(p) != item.after_dir_digest:
                    return "skip", "目录在补丁应用后被外部修改，已跳过（如需强制回滚请使用 force）"
                if not preview:
                    parent = p.parent
                    parent.mkdir(parents=True, exist_ok=True)
                    stage = parent / f".{p.name}.fntools-restore-{uuid.uuid4().hex[:8]}"
                    old_stage = parent / f".{p.name}.fntools-old-{uuid.uuid4().hex[:8]}"
                    moved = False
                    try:
                        shutil.copytree(src_dir, stage, symlinks=True)
                        if p.exists():
                            os.replace(p, old_stage); moved = True
                        os.replace(stage, p); _fsync_dir(parent)
                    except BaseException:
                        if stage.exists(): shutil.rmtree(stage, ignore_errors=True)
                        if moved and old_stage.exists() and not p.exists():
                            try: os.replace(old_stage, p)
                            except OSError: pass
                        raise
                    if moved and old_stage.exists():
                        shutil.rmtree(old_stage, ignore_errors=True)
                return "restore", ""
            if not item.blob:
                return "error", "文件备份内容缺失"
            if not force and (drift := self._drifted_restore(item, p)):
                return ("retain", "") if (retain_if is not None and retain_if(item, p)) else ("skip", drift)
            src = env.BACKUP_DIR / item.blob
            if not src.is_file():
                return "error", "文件备份内容缺失或不可读"
            if p.is_dir() and not p.is_symlink():
                return "error", "原文件路径已被目录占用"
            if preview:
                digest, data = sha256_file(src), b""
            else:
                data = src.read_bytes()
                digest = hashlib.sha256(data).hexdigest() if item.sha256 else ""
            if item.sha256 and digest != item.sha256:
                return "error", "备份内容校验失败（sha256 不匹配），已拒绝还原该项"
            if not force and item.sha256 and p.is_file() and not p.is_symlink() and sha256_file(p) == item.sha256:
                if not preview:
                    st = p.stat()
                    if item.mode and (st.st_mode & 0o7777) != (wm := int(item.mode, 8)):
                        os.chmod(p, wm)
                    if item.uid is not None and item.gid is not None and (st.st_uid, st.st_gid) != (item.uid, item.gid):
                        _restore_owner(p, item)
                return "unchanged", "文件内容已与原备份一致"
            if not preview:
                _fs.atomic_write(p, data, mode=int(item.mode, 8) if item.mode else None, fsync_parent=True)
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
        _fsync_dir(path.parent)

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
                items.append({"path": item.path, "action": action, **({"reason": reason} if reason else {})})
        res = {"ok": all(i["action"] not in {"skip", "error"} for i in items),
               "backup_id": self.record.backup_id, "phase": self.record.phase, "items": items}
        if len(records) > 1:
            res["source_backup_id"] = target.backup_id
        return res

    def _drifted(self, item: BackupItem, p: Path) -> str | None:
        try:
            if p.is_symlink():
                return "新增路径已被替换为符号链接，已保留（如需强制回滚请使用 force）"
            if p.is_dir():
                return "新增路径已被目录占用，已保留（如需强制回滚请使用 force）"
            if p.is_file():
                if not item.after_sha256:
                    return "新增文件缺少写入后校验指纹，无法确认是否被外部替换，已保留（如需强制回滚请使用 force）"
                if sha256_file(p) != item.after_sha256:
                    return "文件在补丁应用后被外部修改，已保留（如需强制回滚请使用 force）"
        except OSError:
            return "无法读取当前文件以验证写入后状态，已保留（如需强制回滚请使用 force）"
        return None

    def _drifted_restore(self, item: BackupItem, p: Path) -> str | None:
        try:
            if p.is_symlink():
                return "原文件路径已被符号链接占用，还原会覆盖链接，已跳过。确认要还原请使用 force"
            if not p.exists() or p.is_dir() or not p.is_file():
                return None
            cur_sha = sha256_file(p)
            if (item.sha256 and cur_sha == item.sha256) or (item.blob and (orig := _content_digest(env.BACKUP_DIR / item.blob)) and orig == _content_digest(p)):
                return None
            if not item.after_sha256:
                return "文件缺少写入后校验指纹，无法确认是否被外部修改，已跳过。确认要还原请使用 force"
            if cur_sha != item.after_sha256:
                return "文件在补丁应用后被外部修改（可能是系统或应用升级），还原会覆盖较新内容，已跳过。确认要还原请使用 force"
        except OSError:
            return "无法读取当前文件以验证写入后状态，已跳过。确认要还原请使用 force"
        return None


_RECORD_CACHE: dict[str, tuple[tuple[int, int, int, int], BackupRecord | None, dict[str, str] | None]] = {}


def _clone_record(rec: BackupRecord) -> BackupRecord:
    c = _copy.copy(rec)
    c.items = [_copy.copy(it) for it in rec.items]
    c.meta = dict(rec.meta)
    c.rollback_completed = list(rec.rollback_completed)
    return c


def scan_records() -> tuple[list[BackupRecord], list[dict[str, str]]]:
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
        if (hit := _RECORD_CACHE.get(fpath)) is not None and hit[0] == stamp:
            if hit[1] is not None: out.append(_clone_record(hit[1]))
            elif hit[2] is not None: corrupt.append(dict(hit[2]))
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


def list_records() -> list[BackupRecord]: return scan_records()[0]


def find_record(backup_id: str) -> BackupRecord | None:
    if not backup_id or backup_id in {".", ".."} or backup_id.startswith(".") or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
        return None
    p = env.BACKUP_DIR / f"{backup_id}.json"
    fpath = str(p)
    try:
        st = os.stat(fpath)
        stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if (hit := _RECORD_CACHE.get(fpath)) is not None and hit[0] == stamp:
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
    rec = find_record(backup_id)
    return BackupManager.for_record(rec)._preview_rollback() if rec is not None else None


@operation_locked
def rollback_record(backup_id: str, *, force: bool = False, finalize_reverted: bool = True) -> dict[str, Any] | None:
    rec = find_record(backup_id)
    return BackupManager.for_record(rec).rollback(force=force, finalize_reverted=finalize_reverted) if rec is not None else None


@operation_locked
def mark_rollback_reverted(backup_id: str) -> bool:
    rec = find_record(backup_id)
    if rec is None:
        return False
    records, err = BackupManager.for_record(rec)._rollback_chain()
    if err:
        return False
    now = _now()
    for item_rec in reversed(records):
        if not item_rec.reverted:
            item_rec.reverted, item_rec.phase, item_rec.reverted_at = True, "reverted", now
            item_rec.save()
    return True


@operation_locked
def rollback_all(force: bool = False, *, finalize_reverted: bool = True) -> list[dict[str, Any]]:
    records, corrupt = scan_records()
    by_id = {r.backup_id: r for r in records}
    reconcile_superseded(by_id=by_id)
    results = []
    for rec in records:
        if not rec.reverted:
            res = BackupManager.for_record(rec).rollback(force=force, by_id=by_id, finalize_reverted=finalize_reverted)
            res.update(backup_id=rec.backup_id, patch_id=rec.patch_id)
            results.append(res)
    for bad in corrupt:
        results.append({"backup_id": bad["backup_id"], "patch_id": "", "restored": [], "removed": [], "skipped": [], "retained": [],
                        "errors": [{"path": bad["path"], "error": bad["error"]}]})
    return results


@operation_locked
def retire_superseded(patch_id: str, keep_id: str | None, *, by_id: dict[str, BackupRecord] | None = None) -> int:
    if not keep_id:
        return 0
    if by_id is None:
        by_id = {r.backup_id: r for r in list_records()}
    keep = by_id.get(keep_id)
    if (not keep or keep.patch_id != patch_id or keep.reverted or not keep.items
            or not keep.applied or keep.phase != "committed" or not str(keep.reason or "").startswith("apply ")):
        return 0
    count = 0
    for rec in by_id.values():
        if (rec.patch_id != patch_id or rec.backup_id == keep_id or rec.reverted or not rec.applied or rec.phase != "committed"
                or not str(rec.reason or "").startswith("apply ") or rec.meta.get("recovery_role") == "revert"
                or (rec.created_ns >= keep.created_ns and rec.backup_id != keep.meta.get("folded_apply_id"))):
            continue
        rec.reverted, rec.phase, rec.reverted_at = True, "reverted", _now()
        rec.meta["superseded_by"] = keep_id
        rec.save()
        count += 1
        _log.audit("backup.retire", patch=patch_id, detail=f"backup_id={rec.backup_id} superseded_by={keep_id}")
    return count


@operation_locked
def reconcile_superseded(patch_id: str | None = None, *, by_id: dict[str, BackupRecord] | None = None) -> None:
    from . import store as _store_mod
    patches = {patch_id: _store_mod.patch_state(patch_id)} if patch_id is not None else _store_mod.STATE.get("patches", {})
    if _store_mod.STATE.read_error or not isinstance(patches, dict):
        return
    for pid, state in patches.items():
        if isinstance(bid := (state.get("backup_id") if isinstance(state, dict) else None), str) and bid:
            if patch_id is not None and by_id is None:
                retire_superseded(pid, bid)
                return
            if by_id is None:
                by_id = {r.backup_id: r for r in list_records()}
            retire_superseded(pid, bid, by_id=by_id)


@operation_locked
def gc_blobs(scan: tuple[list[BackupRecord], list[dict[str, str]]] | None = None) -> int:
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
        if str(blob.relative_to(env.BACKUP_DIR)) not in referenced and blob.is_file():
            try:
                if now - blob.stat().st_mtime >= 3600:
                    blob.unlink(); removed += 1
            except OSError:
                continue
    return removed


@operation_locked
def prune(keep_days: int = 30) -> int:
    if _state_read_error():
        return 0
    cutoff = time.time() - keep_days * 86400
    records, corrupt = scan_records()
    owners = active_backup_owners(records)
    return _delete_records(records, corrupt, [
        r for r in records if r.reverted and not _record_owner(r, owners) and r.path.exists() and r.path.stat().st_mtime < cutoff
    ])


def walk_single_item_ancestors(head: BackupRecord, all_records: list[BackupRecord], *, exclude_id: str | None = None,
                               include_ties: bool = False, _bucket_index: dict[tuple[str, str, str], list[BackupRecord]] | None = None) -> list[BackupRecord]:
    if len(head.items) != 1 or not hasattr(head.items[0], "path"):
        return [head]
    target_key = os.path.normpath(str(head.items[0].path))
    if _bucket_index is None:
        _bucket_index = {}
        for r in all_records:
            if r.patch_id == head.patch_id and r.applied and not r.reverted and r.backup_id != exclude_id and len(r.items) == 1:
                if ah := getattr(r.items[0], "after_sha256", None):
                    _bucket_index.setdefault((r.patch_id, os.path.normpath(str(r.items[0].path)), ah), []).append(r)
    result, visited, cur = [head], {head.backup_id}, head
    while getattr(cur.items[0], "existed", False) and getattr(cur.items[0], "sha256", None):
        cur_ns = getattr(cur, "created_ns", 0) or 0
        cands = [
            r for r in _bucket_index.get((head.patch_id, target_key, cur.items[0].sha256), ())
            if r.backup_id not in visited and r.backup_id != exclude_id
            and ((getattr(r, "created_ns", 0) < cur_ns) if (cur_ns and getattr(r, "created_ns", 0)) else (r.created_at <= cur.created_at))
        ]
        if not cands:
            break
        chosen = max(cands, key=lambda r: getattr(r, "created_ns", 0))
        for cand in (cands if include_ties else [chosen]):
            if cand.backup_id not in visited:
                result.append(cand); visited.add(cand.backup_id)
        cur = chosen
    return result


def active_backup_owners(all_records: list[BackupRecord] | None = None) -> dict[str, str]:
    from . import store as _store_mod
    owners: dict[str, str] = {}
    if all_records is None:
        all_records = list_records()
    by_id = {r.backup_id: r for r in all_records}
    bucket_index: dict[tuple[str, str, str], list[BackupRecord]] = {}
    for r in all_records:
        if r.applied and not r.reverted and len(r.items) == 1 and (ah := getattr(r.items[0], "after_sha256", None)):
            bucket_index.setdefault((r.patch_id, os.path.normpath(str(r.items[0].path)), ah), []).append(r)

    def _mark_chain(start_id: str, pid: str) -> None:
        cur_id: str | None = start_id
        seen: set[str] = set()
        head: BackupRecord | None = None
        while cur_id and cur_id not in seen:
            seen.add(cur_id)
            owners.setdefault(cur_id, pid)
            if (rec := by_id.get(cur_id)) is None:
                break
            meta = getattr(rec, "meta", None)
            if isinstance(meta, dict) and isinstance(src_id := meta.get("source_backup_id"), str) and src_id:
                owners.setdefault(src_id, pid)
            if rec.reverted:
                cur_id = sup if (isinstance(meta, dict) and isinstance(sup := meta.get("superseded_by"), str) and sup) else None
                continue
            head = rec
            break
        if head is not None:
            for anc in walk_single_item_ancestors(head, all_records, include_ties=True, _bucket_index=bucket_index):
                owners.setdefault(anc.backup_id, pid)

    patches = _store_mod.STATE.get("patches", {}) or {}
    if isinstance(patches, dict):
        for pid, state in patches.items():
            if not isinstance(state, dict): continue
            active_patch = bool(state.get("enabled") or state.get("rollback_pending"))
            if active_patch and isinstance(bid := state.get("backup_id"), str) and bid: _mark_chain(bid, pid)
            for entry in (state.get("assignments") or {}).values() if isinstance(state.get("assignments"), dict) else ():
                if isinstance(entry, dict) and isinstance(ebid := entry.get("backup_id"), str) and ebid:
                    if active_patch or ((tr := by_id.get(ebid)) is not None and not tr.reverted): _mark_chain(ebid, pid)
    for rec in all_records:
        if not rec.reverted and rec.phase == "rollback-handoff":
            owners.setdefault(rec.backup_id, rec.patch_id)
            if isinstance(rec.meta, dict) and isinstance(src_id := rec.meta.get("source_backup_id"), str) and src_id: _mark_chain(src_id, rec.patch_id)
    return owners


def _state_read_error() -> str:
    from . import store as _store_mod
    _store_mod.STATE.all()
    return str(_store_mod.STATE.read_error or "")


def record_owner(rec: BackupRecord, owners: dict[str, str]) -> str | None:
    sup = rec.meta.get("superseded_by") if isinstance(rec.meta, dict) else None
    return owners.get(rec.backup_id) if (not rec.reverted or (isinstance(sup, str) and sup)) else None


def in_use_by(backup_id: str) -> str | None:
    if (rec := find_record(backup_id)) is None: return None
    return "state-unreadable" if _state_read_error() else record_owner(rec, active_backup_owners())


_record_owner = record_owner


def _is_interrupted(rec: BackupRecord, patches: Any, by_id: dict[str, BackupRecord]) -> bool:
    if rec.reverted or not rec.items: return False
    if rec.phase in {"pending", "rollback-pending", "rollback-handoff"}: return True
    state = patches.get(rec.patch_id) if isinstance(patches, dict) else None
    bid = state.get("backup_id") if isinstance(state, dict) else None
    cur = by_id.get(bid) if isinstance(bid, str) else None
    return bool((getattr(rec, "meta", None) or {}).get("state_handoff") and (
        not cur or cur.patch_id != rec.patch_id or (rec.created_ns > cur.created_ns and rec.backup_id != cur.meta.get("folded_apply_id"))))


@operation_locked
def interrupted_records() -> list[BackupRecord]:
    from . import store as _store_mod
    patches, records = _store_mod.STATE.get("patches", {}), {r.backup_id: r for r in list_records()}
    return [r for r in records.values() if _is_interrupted(r, patches, records)]


def _detach_backup_refs(backup_id: str) -> None:
    from . import store as _store_mod
    if _state_read_error(): return
    with _store_mod.STATE_LOCK:
        patches = _store_mod.STATE.get("patches", {})
        if not isinstance(patches, dict): return
        changed = False
        for state in patches.values():
            if not isinstance(state, dict): continue
            if state.get("backup_id") == backup_id:
                state["backup_id"] = None; changed = True
                if not state.get("enabled"): state["rollback_pending"] = False
            for entry in (state.get("assignments") or {}).values() if isinstance(state.get("assignments"), dict) else ():
                if isinstance(entry, dict) and entry.get("backup_id") == backup_id: entry["backup_id"] = None; changed = True
        if changed: _store_mod.STATE.set("patches", patches)


@operation_locked
def delete_record(backup_id: str, *, force: bool = False) -> bool:
    if not backup_id or backup_id in {".", ".."} or backup_id.startswith(".") or "/" in backup_id or "\\" in backup_id or ".." in backup_id: return False
    records, corrupt = scan_records()
    rec = next((r for r in records if r.backup_id == backup_id), None)
    if rec is None:
        bad = next((c for c in corrupt if c.get("backup_id") == backup_id), None)
        if not bad: return False
        p = Path(bad["path"])
        try:
            if p.parent.resolve() != env.BACKUP_DIR.resolve() or p.is_symlink(): return False
            shutil.rmtree(env.BACKUP_DIR / "trees" / backup_id, ignore_errors=True)
            p.unlink(missing_ok=True); _RECORD_CACHE.pop(str(p), None)
            _log.audit("backup.delete", patch="corrupt", detail=f"backup_id={backup_id}"); return True
        except OSError as exc:
            _log.error(f"删除损坏备份记录 {backup_id} 失败：{exc}"); return False
    if not _delete_records(records, corrupt, [rec]): return False
    if force:
        _detach_backup_refs(backup_id)
        _log.audit("backup.force_delete", patch=rec.patch_id, detail=f"backup_id={backup_id}")
    return True


def _delete_records(records: list[BackupRecord], corrupt: list[dict[str, str]], candidates: list[BackupRecord]) -> int:
    removed = {r.backup_id for r in candidates if _delete_record_files(r)}
    if removed: gc_blobs(([r for r in records if r.backup_id not in removed], corrupt))
    return len(removed)


def _delete_record_files(rec: BackupRecord) -> bool:
    try:
        shutil.rmtree(env.BACKUP_DIR / "trees" / rec.backup_id, ignore_errors=True)
        rec.path.unlink(); _RECORD_CACHE.pop(str(rec.path), None)
        _log.audit("backup.delete", patch=rec.patch_id, detail=f"backup_id={rec.backup_id}")
        return True
    except OSError as exc:
        _log.error(f"删除备份记录 {rec.backup_id} 失败：{exc}"); return False


@operation_locked
def delete_reverted_records() -> int:
    if _state_read_error():
        _log.warn("状态文件损坏或不可读，拒绝批量清理已回滚备份记录", tag="backup")
        return 0
    records, corrupt = scan_records()
    owners = active_backup_owners(records)
    return _delete_records(records, corrupt, [r for r in records if r.reverted and not _record_owner(r, owners)])


def _restore_owner(path: Path, item: BackupItem) -> None:
    if item.uid is not None and item.gid is not None and hasattr(os, "chown"):
        try: os.chown(path, item.uid, item.gid, follow_symlinks=False)
        except (OSError, NotImplementedError): pass


def atomic_write(path: str | os.PathLike, content: str | bytes, *, mode: int | None = None) -> None:
    _fs.atomic_write(path, content, mode=mode)


@operation_locked
def write_file_tracked(mgr: BackupManager, path: str | os.PathLike, content: str | bytes, *, mode: int | None = None) -> None:
    mgr.track(Path(path))
    atomic_write(path, content, mode=mode)
    mgr.capture_after()


@operation_locked
def copy_file_tracked(mgr: BackupManager, src: str | os.PathLike, dest: str | os.PathLike, *, mode: int | None = None) -> None:
    s, d = Path(src), Path(dest)
    mgr.track(d)
    d.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(d.parent), prefix=".fntools-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as dst_fh, s.open("rb") as src_fh:
            while chunk := src_fh.read(CHUNK):
                dst_fh.write(chunk)
            dst_fh.flush(); os.fsync(dst_fh.fileno())
        if d.exists() and not d.is_symlink():
            _fs.preserve_file_meta(d, tmp, mode=mode)
        else:
            os.chmod(tmp, mode if mode is not None else s.stat().st_mode & 0o7777)
        os.replace(tmp, d)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise
    mgr.capture_after()
