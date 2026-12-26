"""补丁框架：接口定义、注册表与生命周期管理。"""
from __future__ import annotations

import importlib
import importlib.util
import os
import pkgutil
import shutil
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import backup as _backup, bind_mount as _bind_mount, env, log as _log, store as _store
from .exec import ExecResult, Runner
from .locking import operation_locked

RISK_ORDER = {"low": 0, "medium": 1, "high": 2}


@dataclass
class PatchMeta:
    id: str
    name: str
    desc: str = ""
    version: str = "1.0.0"
    reversible: bool = True
    requires_bins: list[str] = field(default_factory=list)
    requires_modules: list[str] = field(default_factory=list)
    requires_paths: list[str] = field(default_factory=list)
    needs_root: bool = False
    risk: str = "low"
    mode: str = "service"
    config_schema: dict = field(default_factory=dict)
    docs: str = ""
    default_enabled: bool = False
    file_recovery_required: bool = True
    group: str = ""
    hidden: bool = False

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "desc": self.desc, "version": self.version,
            "reversible": self.reversible, "needs_root": self.needs_root, "risk": self.risk,
            "mode": self.mode, "config_schema": self.config_schema, "docs": self.docs,
            "default_enabled": self.default_enabled, "group": self.group, "hidden": self.hidden,
            "requires_bins": self.requires_bins, "requires_modules": self.requires_modules, "requires_paths": self.requires_paths,
        }


@dataclass
class PatchStatus:
    available: bool = True
    enabled: bool = False
    healthy: bool | None = None
    message: str = ""
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"available": self.available, "enabled": self.enabled, "healthy": self.healthy, "message": self.message, "details": self.details}


@dataclass
class ApplyResult:
    ok: bool
    message: str = ""
    backup_id: str | None = None
    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "message": self.message, "backup_id": self.backup_id, "actions": self.actions, "warnings": self.warnings}


@dataclass
class PatchContext:
    dry_run: bool = False
    runner: Runner | None = None
    backup: _backup.BackupManager | None = None
    settings: dict = field(default_factory=dict)
    planned: list[str] = field(default_factory=list)
    force: bool = False
    background: bool = False

    def __post_init__(self) -> None:
        if self.runner is None: self.runner = Runner(dry_run=self.dry_run)
        if self.settings is None: self.settings = {}

    def run(self, cmd, **kw) -> ExecResult:
        assert self.runner is not None
        return self.runner.run(cmd, **kw)

    def write(self, path, content, *, mode: int | None = None) -> None:
        if self.dry_run:
            size = len(content.encode("utf-8") if isinstance(content, str) else content)
            self.planned.append(f"[dry-run] 写入 {path}（{size} 字节）")
            return
        assert self.backup is not None, "补丁未提供备份管理器"
        _backup.write_file_tracked(self.backup, path, content, mode=mode)

    def copy(self, src, dest, *, mode: int | None = None) -> None:
        if self.dry_run:
            self.planned.append(f"[dry-run] 复制 {src} → {dest}")
            return
        assert self.backup is not None, "补丁未提供备份管理器"
        _backup.copy_file_tracked(self.backup, src, dest, mode=mode)

    def track(self, path) -> Any:
        if self.dry_run:
            p = Path(path)
            self.planned.append(f"[dry-run] 登记 {p}")
            return _backup.BackupItem(path=str(p), kind="file", existed=p.exists() or p.is_symlink())
        assert self.backup is not None
        return self.backup.track(path)

    def note(self, key: str, value: Any) -> None:
        assert self.backup is not None
        self.backup.note(key, value)


class Patch:
    meta: PatchMeta = None  # type: ignore[assignment]

    def check(self, ctx: PatchContext) -> PatchStatus: return PatchStatus()
    def apply(self, ctx: PatchContext) -> ApplyResult: raise NotImplementedError
    def revert(self, ctx: PatchContext) -> ApplyResult: return ApplyResult(ok=True, message="无需回滚")
    def verify(self, ctx: PatchContext) -> tuple[bool, str]: return True, ""
    def residue_free(self, ctx: PatchContext) -> bool | None: return None
    def rollback_drift_filter(self, ctx: PatchContext) -> Callable[[_backup.BackupItem, Path], bool] | None:
        return (lambda item, path: True) if self.residue_free(ctx) is True else None
    def on_start(self, ctx: PatchContext) -> None: pass
    def on_stop(self, ctx: PatchContext) -> None: pass
    def on_rollback(self, ctx: PatchContext) -> None: pass
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None: return None

    def dep_status(self) -> tuple[bool, list[str]]:
        missing = (
            [f"命令 {n}" for n in self.meta.requires_bins if not shutil.which(n)]
            + [f"模块 {m}" for m in self.meta.requires_modules if importlib.util.find_spec(m) is None]
            + [f"路径 {p}" for p in self.meta.requires_paths if not Path(p).exists()]
        )
        return (not missing, missing)


_REGISTRY: dict[str, Patch] = {}


def register(cls: type[Patch]) -> type[Patch]:
    if cls.meta is None:
        raise ValueError(f"{cls.__name__} 缺少 meta")
    inst = cls()
    _REGISTRY[inst.meta.id] = inst
    return cls


def all_patches() -> list[Patch]:
    return sorted(_REGISTRY.values(), key=lambda p: (RISK_ORDER.get(p.meta.risk, 9), p.meta.id))


def get(patch_id: str) -> Patch | None:
    return _REGISTRY.get(patch_id)


def load_patches() -> list[str]:
    loaded: list[str] = []
    try:
        import patches as pkg  # type: ignore
        pkg_path = list(pkg.__path__)
    except ImportError:
        pkg_dir = Path(__file__).resolve().parent.parent / "patches"
        if not pkg_dir.is_dir():
            _log.warn(f"未找到补丁目录: {pkg_dir}")
            return loaded
        spec = importlib.util.spec_from_file_location("patches", pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)])
        if spec is None or spec.loader is None:
            return loaded
        mod = importlib.util.module_from_spec(spec)
        sys.modules["patches"] = mod
        spec.loader.exec_module(mod)
        pkg_path = [str(pkg_dir)]
    for _, name, _ in pkgutil.iter_modules(pkg_path):
        if name.startswith("_"):
            continue
        try:
            importlib.import_module(f"patches.{name}")
            loaded.append(name)
        except Exception as exc:
            _log.error(f"加载补丁 patches.{name} 失败: {exc}")
            _log.error(traceback.format_exc()[-800:])
    return loaded


def build_ctx(patch: Patch, *, dry_run: bool = False, with_backup: bool = True, force: bool = False, background: bool = False) -> PatchContext:
    mgr = _backup.BackupManager(patch.meta.id, reason=f"{'dry-run' if dry_run else 'apply'} {patch.meta.name}", meta={"dry_run": dry_run}) if with_backup else None
    return PatchContext(dry_run=dry_run, runner=Runner(dry_run=dry_run, patch=patch.meta.id), backup=mgr, settings=_store.CONFIG.all(), force=force, background=background)


def _finish_dry_run(ctx: PatchContext, result: ApplyResult, patch: Patch) -> None:
    for action in ctx.planned:
        if action not in result.actions:
            result.actions.append(action)
    mgr = ctx.backup
    if mgr is None or not mgr.record.items:
        return
    try:
        mgr.record.meta.pop("recovery_role", None)
        mgr.record.meta.pop("source_backup_id", None)
        mgr.capture_after()
        rb = mgr.rollback()
        if rb.get("skipped") or rb.get("errors"):
            result.warnings.append(f"预演期间补丁绕过框架写入了文件，自动还原未完成，已保留备份记录 {mgr.record.backup_id}")
            _log.warn(f"预演遗留写入未能完全还原：{rb}", tag=patch.meta.id)
            return
        if rb.get("restored") or rb.get("removed"):
            result.warnings.append("预演期间补丁绕过框架写入了文件，已按备份还原")
            _log.warn("预演期间补丁绕过框架写入了文件，已按备份还原", tag=patch.meta.id)
        _backup.delete_record(mgr.record.backup_id)
    except Exception as exc:
        result.warnings.append(f"清理预演备份记录失败：{exc}")
        _log.warn(f"清理预演备份记录失败：{exc}", tag=patch.meta.id)


def status_of(patch: Patch, *, background: bool = False) -> PatchStatus:
    ok, missing = patch.dep_status()
    if not ok:
        return PatchStatus(available=False, message="缺少依赖：" + "、".join(missing), details={"missing": missing})
    try:
        return patch.check(build_ctx(patch, with_backup=False, background=background))
    except Exception as exc:
        _log.error(f"补丁 {patch.meta.id} check 失败: {exc}")
        return PatchStatus(available=True, enabled=False, healthy=False, message=f"检测异常：{exc}")


def _same_chain(prev: _backup.BackupItem, cur: _backup.BackupItem) -> bool:
    return bool((prev.after_sha256 and cur.sha256 == prev.after_sha256)
                or (prev.kind == "symlink" and prev.after_target is not None and cur.target == prev.after_target)
                or (prev.kind == "dir" and prev.after_dir_digest and cur.existed))


def _untouched_still_live(prev: _backup.BackupItem) -> bool:
    p = Path(prev.path)
    try:
        if prev.kind == "symlink": return p.is_symlink() and prev.after_target is not None and os.readlink(p) == prev.after_target
        if prev.kind == "dir": return p.is_dir() and not p.is_symlink()
        if not p.is_file() or p.is_symlink(): return False
        return _backup.sha256_file(p) == prev.after_sha256 if prev.after_sha256 else not prev.existed
    except OSError:
        return False


@operation_locked
def enable(patch: Patch, *, dry_run: bool = False) -> ApplyResult:
    t0 = time.time()
    ok, missing = patch.dep_status()
    if not ok:
        return ApplyResult(ok=False, message="缺少依赖：" + "、".join(missing))
    if not dry_run:
        _backup.reconcile_superseded(patch.meta.id)
    previous = _store.patch_state(patch.meta.id)
    ctx = build_ctx(patch, dry_run=dry_run, with_backup=True)
    if not dry_run:
        ctx.backup.note("state_handoff", True)
    _log.audit("patch.enable.start", patch=patch.meta.id, detail=f"dry_run={dry_run}")
    try:
        result = patch.apply(ctx) or ApplyResult(ok=True)
    except Exception as exc:
        _log.error(f"补丁 {patch.meta.id} 应用失败: {exc}")
        _log.error(traceback.format_exc()[-1200:])
        result = ApplyResult(ok=False, message=f"应用失败：{exc}")

    if result.ok and not dry_run:
        try:
            verified, vmsg = patch.verify(ctx)
            if not verified:
                result.ok, result.message = False, (result.message + " " if result.message else "") + f"校验未通过：{vmsg}"
        except Exception as exc:
            result.ok, result.message = False, f"校验异常：{exc}"

    if result.ok and ctx.backup and ctx.backup.record.items and not dry_run:
        try:
            result.backup_id = ctx.backup.commit().backup_id
        except Exception as exc:
            result.ok, result.message = False, f"备份提交失败：{exc}"

    if not dry_run and (old_id := previous.get("backup_id")):
        old = _backup.find_record(old_id)
        if old is None and not patch.meta.file_recovery_required and result.ok and not ctx.backup.record.items:
            result.backup_id = None
            result.warnings.append("已清除旧版本无效的服务恢复记录")
        elif not result.ok or not result.backup_id:
            result.backup_id = old_id
        elif old and old.applied and not old.reverted and old.items and ctx.backup.record.items:
            old_items, new_items = {it.path: it for it in old.items}, {it.path: it for it in ctx.backup.record.items}
            overlap = old_items.keys() & new_items.keys()
            live_old_only = [it for it in old.items if it.path not in new_items and _untouched_still_live(it)]
            if any(_same_chain(old_items[p], new_items[p]) for p in overlap):
                merged, seen = [], set()
                for it in old.items:
                    seen.add(it.path)
                    if it.path not in new_items:
                        if _untouched_still_live(it): merged.append(it)
                    elif _same_chain(it, fresh := new_items[it.path]):
                        it.after_sha256, it.after_size, it.after_mtime, it.after_target, it.after_dir_digest = (
                            fresh.after_sha256, fresh.after_size, fresh.after_mtime, fresh.after_target, fresh.after_dir_digest)
                        merged.append(it)
                    else:
                        merged.append(fresh)
                merged.extend(f for f in ctx.backup.record.items if f.path not in seen)
                old.items, old.phase, old.rollback_completed = merged, "committed", []
                old.meta["folded_apply_id"] = ctx.backup.record.backup_id
                old.save()
                _backup.delete_record(ctx.backup.record.backup_id)
                result.backup_id = old_id
            elif overlap and live_old_only:
                ctx.backup.record.items = live_old_only + list(ctx.backup.record.items)
                ctx.backup.record.save()

    rollback_ok = True
    if not result.ok and not dry_run and ctx.backup and ctx.backup.record.items:
        try:
            ctx.backup.capture_after()
            rb = ctx.backup.rollback(force=True)
            if rb.get("errors") or rb.get("skipped"):
                rollback_ok, result.backup_id = False, ctx.backup.record.backup_id
                result.message += "；自动回滚未完成"
                result.warnings.append(f"回滚详情：{rb}")
            else:
                result.backup_id = previous.get("backup_id")
                result.message += "；已自动回滚本次文件改动"
                result.warnings.append("发生自动回滚")
                _log.warn(f"已自动回滚 {len(rb['restored'])} 项", tag=patch.meta.id)
        except Exception as exc:
            rollback_ok, result.backup_id = False, ctx.backup.record.backup_id
            result.message += f"；自动回滚失败：{exc}"
            _log.error(result.message, tag=patch.meta.id)

    if dry_run:
        _finish_dry_run(ctx, result, patch)
    else:
        updates: dict[str, Any] = {
            "enabled": result.ok or (bool(previous.get("enabled")) and rollback_ok),
            "last_apply": time.strftime("%Y-%m-%d %H:%M:%S"),
            "backup_id": result.backup_id, "rollback_pending": not rollback_ok, "message": result.message,
        }
        if result.ok:
            updates.update(degraded=False, degraded_reason="", degraded_at="")
            if callable(getattr(patch, "reconcile_worker", None)):
                gen = time.time_ns()
                updates["worker_generation"] = gen
                if not previous.get("enabled"):
                    updates["worker_activation"] = gen
        _store.set_patch_state(patch.meta.id, **updates)
        if result.ok and result.backup_id:
            try: _backup.retire_superseded(patch.meta.id, result.backup_id)
            except Exception as exc: _log.warn(f"整理旧备份记录失败：{exc}", tag=patch.meta.id)

    _log.audit("patch.enable.done", patch=patch.meta.id, result="ok" if result.ok else "fail", detail=f"{result.message} ({time.time() - t0:.2f}s)")
    return result


@operation_locked
def disable(patch: Patch, *, dry_run: bool = False, force: bool = False) -> ApplyResult:
    t0 = time.time()
    if not dry_run:
        _backup.reconcile_superseded(patch.meta.id)
    st = _store.patch_state(patch.meta.id)
    ctx = build_ctx(patch, dry_run=dry_run, with_backup=True, force=force)
    ctx.backup.note("recovery_role", "revert")
    ctx.backup.note("source_backup_id", st.get("backup_id"))
    _log.audit("patch.disable.start", patch=patch.meta.id, detail=f"dry_run={dry_run}")
    try:
        result = patch.revert(ctx) or ApplyResult(ok=True)
    except Exception as exc:
        _log.error(f"补丁 {patch.meta.id} 回滚失败: {exc}")
        result = ApplyResult(ok=False, message=f"回滚失败：{exc}")
    revert_ok = result.ok

    def _mark_ctx_reverted() -> None:
        ctx.backup.record.reverted, ctx.backup.record.phase, ctx.backup.record.reverted_at = True, "reverted", time.strftime("%Y-%m-%d %H:%M:%S")
        ctx.backup.record.save()

    if result.ok and not dry_run and ctx.backup and ctx.backup.record.items:
        _mark_ctx_reverted()

    backup_id, rolled_back, rollback_pending = st.get("backup_id"), None, not revert_ok
    if backup_id and not dry_run:
        rec = _backup.find_record(backup_id)
        if rec is None:
            if not patch.meta.file_recovery_required and not ctx.backup.record.items:
                result.warnings.append("旧服务恢复记录不存在；本服务停用无需还原本地文件")
                if revert_ok:
                    _store.set_patch_state(patch.meta.id, backup_id=None)
            else:
                rollback_pending, result.ok = True, False
                result.message += "；备份记录不存在，无法确认文件已恢复"
        elif not rec.reverted:
            retain_if = None
            if result.ok:
                try: retain_if = patch.rollback_drift_filter(ctx)
                except Exception: pass
            rolled_back = _backup.BackupManager.for_record(rec).rollback(force=force, retain_if=retain_if)
            if ctx.backup.record.items and not (rolled_back["skipped"] or rolled_back["errors"]):
                _mark_ctx_reverted()
            if rolled_back["skipped"] or rolled_back["errors"]:
                rollback_pending, result.ok = True, False
                result.message += "；文件回滚未完成，可从备份记录重试或强制还原"

    if dry_run:
        _finish_dry_run(ctx, result, patch)
    else:
        upd: dict[str, Any] = {
            "enabled": bool(st.get("enabled")) if not revert_ok else False,
            "last_disable": time.strftime("%Y-%m-%d %H:%M:%S"), "rollback_pending": rollback_pending, "message": result.message,
        }
        if revert_ok:
            upd.update(degraded=False, degraded_reason="", degraded_at="")
            if not rollback_pending:
                upd["backup_id"] = None
        _store.set_patch_state(patch.meta.id, **upd)
    detail = result.message
    if rolled_back:
        detail += f" | 文件回滚 还原{len(rolled_back['restored'])} 删除{len(rolled_back['removed'])} 跳过{len(rolled_back['skipped'])} 错误{len(rolled_back['errors'])}"
        if rolled_back.get("retained"):
            detail += f" 保留其他补丁改动{len(rolled_back['retained'])}"
        result.message = detail
    _log.audit("patch.disable.done", patch=patch.meta.id, result="ok" if result.ok else "fail", detail=f"{detail} ({time.time() - t0:.2f}s)")
    return result


def _invoke_on_rollback(patch_id: str, record: _backup.BackupRecord | None = None) -> None:
    if (p := get(patch_id)) is None:
        return
    try:
        ctx = build_ctx(p, with_backup=False)
        if record is not None:
            ctx.backup = _backup.BackupManager.for_record(record)
        p.on_rollback(ctx)
    except Exception as exc:
        _log.warn(f"补丁 {patch_id} on_rollback 清理失败：{exc}", tag=patch_id)


def _sync_state_after_rollback(rec: _backup.BackupRecord, rolled_ids: set[str]) -> None:
    rec_pid = getattr(rec, "patch_id", None)
    if not isinstance(rec_pid, str) or not rec_pid:
        return
    rec_ns, rec_reason = getattr(rec, "created_ns", 0) or 0, str(getattr(rec, "reason", "") or "")
    has_newer = any(r.patch_id == rec_pid and r.backup_id not in rolled_ids and r.applied and not r.reverted and r.created_ns > rec_ns
                    for r in _backup.list_records())
    patches_state = _store.STATE.get("patches", {}) or {}
    if not isinstance(patches_state, dict):
        return
    matched = [
        pid for pid, ps in patches_state.items() if isinstance(ps, dict) and (
            ps.get("backup_id") in rolled_ids
            or (pid == rec_pid and ps.get("enabled") and rec_reason.startswith("apply ") and not has_newer and (not ps.get("backup_id") or ps.get("backup_id") in rolled_ids))
        )
    ]
    for pid in matched:
        _store.set_patch_state(pid, enabled=False, backup_id=None, degraded=False, degraded_reason="", degraded_at="", rollback_pending=False)
        _invoke_on_rollback(pid, rec)
    if rec_pid not in matched and not (getattr(rec, "meta", None) or {}).get("state_handoff"):
        _invoke_on_rollback(rec_pid, rec)


def _complete_rollback_handoff(rec: _backup.BackupRecord) -> None:
    rolled_ids = {rec.backup_id}
    if isinstance(meta := getattr(rec, "meta", None), dict) and isinstance(src_id := meta.get("source_backup_id"), str) and src_id:
        rolled_ids.add(src_id)
    _sync_state_after_rollback(rec, rolled_ids)
    _backup.mark_rollback_reverted(rec.backup_id)


@operation_locked
def reconcile_rollback_handoffs() -> int:
    count = 0
    for rec in _backup.list_records():
        if not rec.reverted and rec.phase == "rollback-handoff" and isinstance(getattr(rec, "patch_id", None), str):
            _complete_rollback_handoff(rec)
            count += 1
    return count


@operation_locked
def rollback_backup(backup_id: str, *, force: bool = False) -> dict[str, Any] | None:
    if (before := _backup.find_record(backup_id)) is None:
        return None
    _backup.reconcile_superseded(before.patch_id)
    before = _backup.find_record(backup_id) or before
    was_reverted = bool(before.reverted)
    res = _backup.rollback_record(backup_id, force=force, finalize_reverted=False)
    if res is None or was_reverted:
        return res
    if not (res.get("errors") or res.get("skipped")) and (rec := _backup.find_record(backup_id)) is not None and isinstance(getattr(rec, "patch_id", None), str):
        _complete_rollback_handoff(rec)
    return res


@operation_locked
def rollback_everything(*, force: bool = False) -> dict:
    disabled: list[dict[str, Any]] = []
    for p in all_patches():
        try:
            if _store.patch_state(p.meta.id).get("enabled") or status_of(p).enabled:
                disabled.append({"id": p.meta.id, **disable(p, force=force).to_dict()})
        except Exception as exc:
            _log.error(f"全部还原停用补丁 {p.meta.id} 失败：{exc}")
            disabled.append({"id": p.meta.id, "ok": False, "message": str(exc)})
    results = _backup.rollback_all(force=force, finalize_reverted=False)
    for r in results:
        if not (r.get("skipped") or r.get("errors")) and isinstance(bid := r.get("backup_id"), str) and (rec := _backup.find_record(bid)) is not None:
            _complete_rollback_handoff(rec)
    for p in all_patches():
        _invoke_on_rollback(p.meta.id)

    mount_errors: list[dict[str, str]] = []
    strict_m = getattr(_bind_mount.mounted_targets, "__module__", "") == _bind_mount.__name__
    try:
        residual = _bind_mount.mounted_targets(Path("/usr/trim/www"), strict=True) if strict_m else _bind_mount.mounted_targets(Path("/usr/trim/www"))
    except _bind_mount.MountInfoError as exc:
        residual, mount_errors = [], [{"path": "/proc/self/mountinfo", "error": str(exc)}]
    real_umount = getattr(_bind_mount.bind_umount, "__module__", "") == _bind_mount.__name__
    for mp in residual:
        if mp == "/usr/trim/www/apps/docker/index.html" or (mp.startswith("/usr/trim/www/static/app/icons/") and mp.endswith("/icon.png")):
            ok_u, err_u = _bind_mount.bind_umount(Path(mp), owned_roots=(env.DATA_ROOT,)) if real_umount else _bind_mount.bind_umount(Path(mp))
            if not ok_u:
                mount_errors.append({"path": mp, "error": err_u})
    if mount_errors:
        results.append({"backup_id": "bind-mounts", "patch_id": "bind-mount", "restored": [], "removed": [], "skipped": [], "retained": [], "errors": mount_errors})
    complete = all(r.get("ok") for r in disabled) and all(not (r.get("skipped") or r.get("errors")) for r in results)
    return {"ok": complete, "disabled": disabled, "results": results}
