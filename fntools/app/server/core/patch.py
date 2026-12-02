"""补丁框架：接口定义、注册表与生命周期管理。

新增一个痛点只需要在 patches/ 下加一个包：

    @register
    class MyPatch(Patch):
        meta = PatchMeta(id="my-patch", name="我的补丁", ...)
        def check(self, ctx): ...
        def apply(self, ctx): ...
        def revert(self, ctx): ...

内核会自动处理：依赖探测 → 备份 → 应用 → 验证 → 记录状态 → 提供回滚。
补丁作者不需要重复实现安全逻辑。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import pkgutil
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import backup as _backup
from . import bind_mount as _bind_mount
from . import env
from . import log as _log
from . import store as _store
from .exec import ExecResult, Runner
from .locking import operation_locked

# ---- 元数据 -----------------------------------------------------------------
RISK_ORDER = {"low": 0, "medium": 1, "high": 2}


@dataclass
class PatchMeta:
    id: str
    name: str
    desc: str = ""
    version: str = "1.0.0"
    # 是否可以关闭（注入型补丁关掉意味着回滚；常驻型关掉只是停用）
    reversible: bool = True
    # 需要的可执行文件 / python 模块，缺一不可用
    requires_bins: list[str] = field(default_factory=list)
    requires_modules: list[str] = field(default_factory=list)
    # 需要的系统路径（如 socket）
    requires_paths: list[str] = field(default_factory=list)
    # 是否需要 root
    needs_root: bool = False
    risk: str = "low"          # low | medium | high
    # 执行模式：service = 常驻（启停服务/定时任务），inject = 注入（改文件）
    mode: str = "service"      # service | inject
    # 面板配置表单（JSON Schema 的 properties 子集）
    config_schema: dict = field(default_factory=dict)
    docs: str = ""
    default_enabled: bool = False
    # 纯远端同步服务停用只停止任务，不要求本地文件恢复点。
    # 默认严格；即便声明 False，存在的实际文件快照仍照常还原。
    file_recovery_required: bool = True
    # 面板分组：media（影视）| music（音乐）；新增其他应用的功能时加新分组即可
    group: str = ""
    # 内部基础设施补丁：不在面板列出，由其他功能按需启停（如音乐网页加载器）
    hidden: bool = False

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "desc": self.desc, "version": self.version,
            "reversible": self.reversible, "needs_root": self.needs_root, "risk": self.risk,
            "mode": self.mode, "config_schema": self.config_schema, "docs": self.docs,
            "default_enabled": self.default_enabled, "group": self.group,
            "hidden": self.hidden,
            "requires_bins": self.requires_bins, "requires_modules": self.requires_modules,
            "requires_paths": self.requires_paths,
        }


@dataclass
class PatchStatus:
    available: bool = True          # 依赖是否满足
    enabled: bool = False           # 是否处于已应用/启用状态
    healthy: bool | None = None     # 运行时健康（None = 不适用）
    message: str = ""
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "available": self.available, "enabled": self.enabled, "healthy": self.healthy,
            "message": self.message, "details": self.details,
        }


@dataclass
class ApplyResult:
    ok: bool
    message: str = ""
    backup_id: str | None = None
    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "message": self.message, "backup_id": self.backup_id,
            "actions": self.actions, "warnings": self.warnings,
        }


@dataclass
class PatchContext:
    """传给补丁方法的执行上下文。"""
    dry_run: bool = False
    runner: Runner | None = None
    backup: _backup.BackupManager | None = None
    settings: dict = field(default_factory=dict)
    #: dry-run 时记录「本应执行」的文件动作，由框架汇总进 ApplyResult.actions
    planned: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.runner is None:
            self.runner = Runner(dry_run=self.dry_run)
        if self.settings is None:
            self.settings = {}

    # 便捷代理
    def run(self, cmd, **kw) -> ExecResult:
        assert self.runner is not None
        return self.runner.run(cmd, **kw)

    # 预演由框架强制：dry_run 时 write/copy/track 只记录动作，不登记备份、不写盘。
    # 补丁即使忘了判断 ctx.dry_run，经 ctx 的写入也不会真正改动系统文件。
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
            return _backup.BackupItem(path=str(p), kind="file",
                                      existed=p.exists() or p.is_symlink())
        assert self.backup is not None
        return self.backup.track(path)

    def note(self, key: str, value: Any) -> None:
        assert self.backup is not None
        self.backup.note(key, value)


# ---- 补丁基类 ---------------------------------------------------------------
class Patch:
    meta: PatchMeta = None  # type: ignore[assignment]

    # --- 生命周期：子类按需覆盖 -------------------------------------------------
    def check(self, ctx: PatchContext) -> PatchStatus:
        """只读探测：依赖是否满足、当前是否已启用/健康。"""
        return PatchStatus()

    def apply(self, ctx: PatchContext) -> ApplyResult:
        """应用补丁。写操作必须走 ctx.write / ctx.copy / ctx.track。"""
        raise NotImplementedError

    def revert(self, ctx: PatchContext) -> ApplyResult:
        """回滚补丁。若在 apply 阶段已登记备份，默认由内核完成文件级回滚。"""
        return ApplyResult(ok=True, message="无需回滚")

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        """应用后校验是否真的生效。"""
        return True, ""

    def residue_free(self, ctx: PatchContext) -> bool | None:
        """revert 之后本补丁是否已在目标文件中不留任何痕迹。

        返回 True 时，文件级回滚遇到「其他补丁仍在同一文件中的改动」会保留现状，
        而不是报告漂移；None 表示无法判断，继续按严格的文件级回滚处理。
        """
        return None

    def rollback_drift_filter(self, ctx: PatchContext) -> Callable[[_backup.BackupItem, Path], bool] | None:
        """可保留已精确清理的漂移文件；默认沿用补丁级残留检查。"""
        return (lambda item, path: True) if self.residue_free(ctx) is True else None

    def on_start(self, ctx: PatchContext) -> None:
        """服务启动时调用（常驻型补丁在这里注册定时任务/监听器）。"""

    def on_stop(self, ctx: PatchContext) -> None:
        """服务停止时调用。"""

    def on_rollback(self, ctx: PatchContext) -> None:
        """备份被回滚或全部还原时调用，用于清理补丁残留状态（如 assignments）。"""

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        """处理补丁自定义的 HTTP 请求；返回 None 表示不处理。"""
        return None

    # --- 工具 -----------------------------------------------------------------
    def dep_status(self) -> tuple[bool, list[str]]:
        """检查依赖，返回 (是否满足, 缺失列表)。"""
        import shutil
        missing: list[str] = []
        for name in self.meta.requires_bins:
            if not shutil.which(name):
                missing.append(f"命令 {name}")
        for mod in self.meta.requires_modules:
            if importlib.util.find_spec(mod) is None:
                missing.append(f"模块 {mod}")
        for p in self.meta.requires_paths:
            if not Path(p).exists():
                missing.append(f"路径 {p}")
        return (not missing, missing)


# ---- 注册表 -----------------------------------------------------------------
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


# ---- 生命周期执行 -----------------------------------------------------------
def load_patches() -> list[str]:
    """导入 patches 包下的所有补丁模块，触发注册。"""
    loaded: list[str] = []
    try:
        import patches as pkg  # type: ignore
        pkg_path = list(pkg.__path__)
    except ImportError:
        # 兼容直接执行脚本的场景
        here = Path(__file__).resolve().parent.parent
        pkg_dir = here / "patches"
        if not pkg_dir.is_dir():
            _log.warn(f"未找到补丁目录: {pkg_dir}")
            return loaded
        spec = importlib.util.spec_from_file_location(
            "patches", pkg_dir / "__init__.py",
            submodule_search_locations=[str(pkg_dir)])
        if spec is None or spec.loader is None:
            return loaded
        module = importlib.util.module_from_spec(spec)
        sys.modules["patches"] = module
        spec.loader.exec_module(module)
        pkg_path = [str(pkg_dir)]

    for _, name, is_pkg in pkgutil.iter_modules(pkg_path):
        if name.startswith("_"):
            continue
        full = f"patches.{name}"
        try:
            importlib.import_module(full)
            loaded.append(name)
        except Exception as exc:  # 单个补丁坏掉不应拖垮整个工具
            _log.error(f"加载补丁 {full} 失败: {exc}")
            _log.error(traceback.format_exc()[-800:])
    return loaded


def build_ctx(patch: Patch, *, dry_run: bool = False, with_backup: bool = True) -> PatchContext:
    settings = _store.CONFIG.all()
    mgr = _backup.BackupManager(
        patch.meta.id,
        reason=f"{'dry-run' if dry_run else 'apply'} {patch.meta.name}",
        meta={"dry_run": dry_run},
    ) if with_backup else None
    return PatchContext(
        dry_run=dry_run,
        runner=Runner(dry_run=dry_run, patch=patch.meta.id),
        backup=mgr,
        settings=settings,
    )


def _finish_dry_run(ctx: PatchContext, result: ApplyResult, patch: Patch) -> None:
    """预演收尾：汇总计划动作，并清掉绕过 ctx 直接登记产生的备份记录。

    记录里若真有被改动的文件（补丁绕过 ctx 写盘），先按记录还原再删除；
    还原不完整时保留记录，避免丢失唯一的恢复依据。
    """
    for action in ctx.planned:
        if action not in result.actions:
            result.actions.append(action)
    mgr = ctx.backup
    if mgr is None or not mgr.record.items:
        return
    try:
        # 停用预演的记录带有 recovery_role=revert：直接 rollback 会转去还原
        # 原始启用记录，这里只撤销本次预演自身登记的条目。
        mgr.record.meta.pop("recovery_role", None)
        mgr.record.meta.pop("source_backup_id", None)
        mgr.capture_after()
        rb = mgr.rollback()
        if rb.get("skipped") or rb.get("errors"):
            result.warnings.append(
                f"预演期间补丁绕过框架写入了文件，自动还原未完成，"
                f"已保留备份记录 {mgr.record.backup_id}")
            _log.warn(f"预演遗留写入未能完全还原：{rb}", tag=patch.meta.id)
            return
        if rb.get("restored") or rb.get("removed"):
            result.warnings.append("预演期间补丁绕过框架写入了文件，已按备份还原")
            _log.warn("预演期间补丁绕过框架写入了文件，已按备份还原", tag=patch.meta.id)
        _backup.delete_record(mgr.record.backup_id)
    except Exception as exc:
        result.warnings.append(f"清理预演备份记录失败：{exc}")
        _log.warn(f"清理预演备份记录失败：{exc}", tag=patch.meta.id)


def status_of(patch: Patch) -> PatchStatus:
    ok, missing = patch.dep_status()
    if not ok:
        return PatchStatus(available=False, message="缺少依赖：" + "、".join(missing),
                           details={"missing": missing})
    try:
        st = patch.check(build_ctx(patch, with_backup=False))
    except Exception as exc:
        _log.error(f"补丁 {patch.meta.id} check 失败: {exc}")
        return PatchStatus(available=True, enabled=False, healthy=False,
                           message=f"检测异常：{exc}")
    return st


@operation_locked
def enable(patch: Patch, *, dry_run: bool = False) -> ApplyResult:
    """应用补丁：备份 → 应用 → 校验 → 提交；失败恢复本次文件改动。"""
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
                result.ok = False
                result.message = (result.message + " " if result.message else "") + \
                                 f"校验未通过：{vmsg}"
        except Exception as exc:
            result.ok = False
            result.message = f"校验异常：{exc}"

    if result.ok and ctx.backup and ctx.backup.record.items and not dry_run:
        try:
            rec = ctx.backup.commit()
            result.backup_id = rec.backup_id
        except Exception as exc:
            result.ok = False
            result.message = f"备份提交失败：{exc}"

    # 同一版资源重写时保留首次恢复点；若应用升级已换掉被注入文件，
    # 旧恢复点属于旧版官方资源，必须改用本次新资源的备份，避免回滚跨版本覆盖。
    if not dry_run and previous.get("backup_id"):
        old_id = previous["backup_id"]
        old = _backup.find_record(old_id)
        if (old is None and not patch.meta.file_recovery_required and result.ok and
                not ctx.backup.record.items):
            # Old releases could leave a service-only backup ID whose empty
            # record has since been removed. It is not a file recovery point.
            result.backup_id = None
            result.warnings.append("已清除旧版本无效的服务恢复记录")
        elif not result.ok or not result.backup_id:
            result.backup_id = old_id
        elif old and old.applied and not old.reverted and old.items and ctx.backup.record.items:
            # 逐路径决定延续旧基线或采用新官方基线：
            #   - 重叠路径若仍在旧注入链上（cur.sha256 == prev.after_sha256），保留首次基线并更新 after_*；
            #   - 重叠路径若被系统/应用部分升级替换（如仅 index.html 升级、静态配置未变），该路径采用新官方基线，
            #     其余仍在链上的路径与未改动旧路径仍完整保留首次基线，避免停用后复活旧配置。
            #   - 若全部重叠路径均已升级且无残留未改动文件（如整体升级或换文件名），不合并，采用新记录并退役旧记录。
            old_items = {item.path: item for item in old.items}
            new_items = {item.path: item for item in ctx.backup.record.items}
            overlap = old_items.keys() & new_items.keys()

            def _same_chain(prev: _backup.BackupItem, cur: _backup.BackupItem) -> bool:
                return bool(
                    (prev.after_sha256 and cur.sha256 == prev.after_sha256)
                    or (prev.kind == "symlink" and prev.after_target is not None and cur.target == prev.after_target)
                    or (prev.kind == "dir" and prev.after_dir_digest and cur.existed)
                )

            def _untouched_still_live(prev: _backup.BackupItem) -> bool:
                p = Path(prev.path)
                try:
                    if prev.kind == "symlink":
                        return p.is_symlink() and prev.after_target is not None and os.readlink(p) == prev.after_target
                    if prev.kind == "dir":
                        return p.is_dir() and not p.is_symlink()
                    if not p.is_file() or p.is_symlink():
                        return False
                    if prev.after_sha256:
                        return _backup._content_digest(p) == prev.after_sha256
                    return not prev.existed
                except OSError:
                    return False

            has_chain_overlap = any(_same_chain(old_items[p], new_items[p]) for p in overlap)
            live_old_only = [item for item in old.items if item.path not in new_items and _untouched_still_live(item)]

            if has_chain_overlap:
                merged_items: list[_backup.BackupItem] = []
                seen_paths: set[str] = set()
                for item in old.items:
                    path = item.path
                    seen_paths.add(path)
                    if path not in new_items:
                        if _untouched_still_live(item):
                            merged_items.append(item)
                        continue
                    fresh = new_items[path]
                    if _same_chain(item, fresh):
                        item.after_sha256 = fresh.after_sha256
                        item.after_size = fresh.after_size
                        item.after_mtime = fresh.after_mtime
                        item.after_target = fresh.after_target
                        item.after_dir_digest = fresh.after_dir_digest
                        merged_items.append(item)
                    else:
                        # 该单文件已被外部升级替换：采用新官方基线，保留其余路径原始基线
                        merged_items.append(fresh)
                for fresh in ctx.backup.record.items:
                    if fresh.path not in seen_paths:
                        merged_items.append(fresh)
                        seen_paths.add(fresh.path)
                old.items = merged_items
                old.phase = "committed"
                old.rollback_completed = []
                old.meta["folded_apply_id"] = ctx.backup.record.backup_id
                old.save()
                _backup.delete_record(ctx.backup.record.backup_id)
                result.backup_id = old_id
            elif overlap and live_old_only:
                # 所有重叠路径均被外部升级，但补丁此前新增/改动的其他附属文件仍在磁盘上：
                # 将这些仍存活的附属文件首次基线并入新恢复点，避免退役旧记录后停用漏删或残留。
                ctx.backup.record.items = list(live_old_only) + list(ctx.backup.record.items)
                ctx.backup.record.save()

    rollback_ok = True
    if not result.ok and not dry_run and ctx.backup and ctx.backup.record.items:
        try:
            ctx.backup.capture_after()
            rb = ctx.backup.rollback(force=True)
            if rb.get("errors") or rb.get("skipped"):
                rollback_ok = False
                result.backup_id = ctx.backup.record.backup_id
                result.message += "；自动回滚未完成"
                result.warnings.append(f"回滚详情：{rb}")
            else:
                # 失败事务已撤销，继续保留本次操作前的恢复点。
                result.backup_id = previous.get("backup_id")
                result.message += "；已自动回滚本次文件改动"
                result.warnings.append("发生自动回滚")
                _log.warn(f"已自动回滚 {len(rb['restored'])} 项", tag=patch.meta.id)
        except Exception as exc:
            rollback_ok = False
            result.backup_id = ctx.backup.record.backup_id
            result.message += f"；自动回滚失败：{exc}"
            _log.error(result.message, tag=patch.meta.id)

    if dry_run:
        _finish_dry_run(ctx, result, patch)
    else:
        state_updates: dict[str, Any] = {
            "enabled": result.ok or (bool(previous.get("enabled")) and rollback_ok),
            "last_apply": time.strftime("%Y-%m-%d %H:%M:%S"),
            "backup_id": result.backup_id,
            "rollback_pending": not rollback_ok,
            "message": result.message,
        }
        if result.ok:
            state_updates.update(degraded=False, degraded_reason="", degraded_at="")
            if callable(getattr(patch, "reconcile_worker", None)):
                generation = time.time_ns()
                state_updates["worker_generation"] = generation
                if not previous.get("enabled"):
                    state_updates["worker_activation"] = generation
        _store.set_patch_state(patch.meta.id, **state_updates)
        if result.ok and result.backup_id:
            try:
                _backup.retire_superseded(patch.meta.id, result.backup_id)
            except Exception as exc:
                _log.warn(f"整理旧备份记录失败：{exc}", tag=patch.meta.id)

    _log.audit("patch.enable.done", patch=patch.meta.id,
               result="ok" if result.ok else "fail",
               detail=f"{result.message} ({time.time() - t0:.2f}s)")
    return result


@operation_locked
def disable(patch: Patch, *, dry_run: bool = False, force: bool = False) -> ApplyResult:
    """停用补丁：常驻型仅停止；注入型执行回滚。"""
    t0 = time.time()
    if not dry_run:
        _backup.reconcile_superseded(patch.meta.id)
    st = _store.patch_state(patch.meta.id)
    ctx = build_ctx(patch, dry_run=dry_run, with_backup=True)
    ctx.backup.note("recovery_role", "revert")
    ctx.backup.note("source_backup_id", st.get("backup_id"))
    _log.audit("patch.disable.start", patch=patch.meta.id, detail=f"dry_run={dry_run}")
    result = ApplyResult(ok=True)
    try:
        result = patch.revert(ctx) or ApplyResult(ok=True)
    except Exception as exc:
        _log.error(f"补丁 {patch.meta.id} 回滚失败: {exc}")
        result = ApplyResult(ok=False, message=f"回滚失败：{exc}")
    revert_ok = result.ok

    # Successful precise removal is the desired state, not another applied
    # patch to undo during rollback-all. Keep its crash intent only on failure.
    if result.ok and not dry_run and ctx.backup and ctx.backup.record.items:
        ctx.backup.record.reverted = True
        ctx.backup.record.phase = "reverted"
        ctx.backup.record.reverted_at = time.strftime("%Y-%m-%d %H:%M:%S")
        ctx.backup.record.save()

    # 若补丁在 apply 中登记过备份，则同时执行文件级回滚
    backup_id = st.get("backup_id")
    rolled_back: dict | None = None
    rollback_pending = not revert_ok
    if backup_id and not dry_run:
        rec = _backup.find_record(backup_id)
        if rec is None:
            if not patch.meta.file_recovery_required and not ctx.backup.record.items:
                result.warnings.append("旧服务恢复记录不存在；本服务停用无需还原本地文件")
                if revert_ok:
                    _store.set_patch_state(patch.meta.id, backup_id=None)
            else:
                rollback_pending = True
                result.ok = False
                result.message += "；备份记录不存在，无法确认文件已恢复"
        elif not rec.reverted:
            mgr = _backup.BackupManager.for_record(rec)
            retain_if = None
            if result.ok and not dry_run:
                try:
                    retain_if = patch.rollback_drift_filter(ctx)
                except Exception:
                    pass
            rolled_back = mgr.rollback(force=force, retain_if=retain_if)
            if (ctx.backup.record.items and
                    not (rolled_back["skipped"] or rolled_back["errors"])):
                ctx.backup.record.reverted = True
                ctx.backup.record.phase = "reverted"
                ctx.backup.record.reverted_at = time.strftime("%Y-%m-%d %H:%M:%S")
                ctx.backup.record.save()
            if rolled_back["skipped"] or rolled_back["errors"]:
                rollback_pending = True
                result.ok = False
                result.message += "；文件回滚未完成，可从备份记录重试或强制还原"

    if dry_run:
        _finish_dry_run(ctx, result, patch)
    else:
        disable_updates: dict[str, Any] = {
            "enabled": bool(st.get("enabled")) if not revert_ok else False,
            "last_disable": time.strftime("%Y-%m-%d %H:%M:%S"),
            "rollback_pending": rollback_pending,
            "message": result.message,
        }
        if revert_ok:
            disable_updates.update(degraded=False, degraded_reason="", degraded_at="")
        _store.set_patch_state(patch.meta.id, **disable_updates)
    detail = result.message
    if rolled_back:
        detail += (f" | 文件回滚 还原{len(rolled_back['restored'])} "
                   f"删除{len(rolled_back['removed'])} 跳过{len(rolled_back['skipped'])} "
                   f"错误{len(rolled_back['errors'])}")
        if rolled_back.get("retained"):
            detail += f" 保留其他补丁改动{len(rolled_back['retained'])}"
    _log.audit("patch.disable.done", patch=patch.meta.id,
               result="ok" if result.ok else "fail",
               detail=f"{detail} ({time.time() - t0:.2f}s)")
    if rolled_back:
        result.message = detail
    return result


def _invoke_on_rollback(patch_id: str, record: _backup.BackupRecord | None = None) -> None:
    p = get(patch_id)
    if p is None:
        return
    try:
        ctx = build_ctx(p, with_backup=False)
        if record is not None:
            ctx.backup = _backup.BackupManager.for_record(record)
        p.on_rollback(ctx)
    except Exception as exc:
        _log.warn(f"补丁 {patch_id} on_rollback 清理失败：{exc}", tag=patch_id)


def _sync_state_after_rollback(rec: _backup.BackupRecord, rolled_ids: set[str]) -> None:
    """回滚完全成功且记录对应补丁当前恢复点时，同步清理 state.json 并触发 on_rollback。"""
    rec_pid = getattr(rec, "patch_id", None)
    if not isinstance(rec_pid, str) or not rec_pid:
        return
    all_records = _backup.list_records()
    rec_ns = getattr(rec, "created_ns", 0) or 0
    rec_reason = str(getattr(rec, "reason", "") or "")
    has_newer_active = any(
        r.patch_id == rec_pid and r.backup_id not in rolled_ids
        and r.applied and not r.reverted and r.created_ns > rec_ns
        for r in all_records
    )
    patches_state = _store.STATE.get("patches", {}) or {}
    if not isinstance(patches_state, dict):
        return
    matched_pids: list[str] = []
    for pid, pstate in patches_state.items():
        if not isinstance(pstate, dict):
            continue
        cur_bid = pstate.get("backup_id")
        if cur_bid in rolled_ids:
            matched_pids.append(pid)
        elif (pid == rec_pid and pstate.get("enabled") and rec_reason.startswith("apply ")
              and not has_newer_active and (not cur_bid or cur_bid in rolled_ids)):
            matched_pids.append(pid)
    for pid in matched_pids:
        _store.set_patch_state(
            pid,
            enabled=False,
            backup_id=None,
            degraded=False,
            degraded_reason="",
            degraded_at="",
            rollback_pending=False,
        )
        _invoke_on_rollback(pid, rec)
    if rec_pid not in matched_pids and not (getattr(rec, "meta", None) or {}).get("state_handoff"):
        _invoke_on_rollback(rec_pid, rec)


@operation_locked
def rollback_backup(backup_id: str, *, force: bool = False) -> dict[str, Any] | None:
    """统一单条回滚入口：回滚文件并同步更新 state.json 与触发 on_rollback。"""
    before = _backup.find_record(backup_id)
    if before is None:
        return None
    _backup.reconcile_superseded(before.patch_id)
    before = _backup.find_record(backup_id) or before
    was_reverted = bool(before.reverted)
    res = _backup.rollback_record(backup_id, force=force)
    if res is None:
        return None
    if was_reverted:
        # 已回滚记录再次执行单条回滚不发生状态跃迁，禁止再次触发 on_rollback 误删后续新指派。
        return res
    complete = not (res.get("errors") or res.get("skipped"))
    rec = _backup.find_record(backup_id)
    if complete and rec is not None and isinstance(getattr(rec, "patch_id", None), str):
        rolled_ids = {backup_id}
        meta = getattr(rec, "meta", None)
        if isinstance(meta, dict):
            src_id = meta.get("source_backup_id")
            if isinstance(src_id, str) and src_id:
                rolled_ids.add(src_id)
        _sync_state_after_rollback(rec, rolled_ids)
    return res


@operation_locked
def rollback_everything(*, force: bool = False) -> dict:
    """停用所有已启用补丁并回滚剩余备份；面板「全部还原」与卸载共用。"""
    disabled = []
    rolled_back_pids: set[str] = set()
    for p in all_patches():
        try:
            state = _store.patch_state(p.meta.id)
            st = status_of(p)
            if state.get("enabled") or st.enabled:
                outcome = disable(p, force=force)
                disabled.append({"id": p.meta.id, **outcome.to_dict()})
                if outcome.ok:
                    rolled_back_pids.add(p.meta.id)
        except Exception as exc:
            _log.error(f"全部还原停用补丁 {p.meta.id} 失败：{exc}")
            disabled.append({"id": p.meta.id, "ok": False, "message": str(exc)})
    results = _backup.rollback_all(force=force)
    for r in results:
        if not (r.get("skipped") or r.get("errors")):
            bid = r.get("backup_id")
            rec = _backup.find_record(bid) if isinstance(bid, str) else None
            if rec is not None:
                _sync_state_after_rollback(rec, {bid})
            pid = r.get("patch_id")
            if isinstance(pid, str) and pid:
                rolled_back_pids.add(pid)
    for p in all_patches():
        _invoke_on_rollback(p.meta.id)
    # 极端兜底：即使 state.json 记录已关闭或映射为空，也清理 FnTools 托管单文件上的残余挂载
    mount_errors: list[dict[str, str]] = []
    strict_mounts = getattr(_bind_mount.mounted_targets, "__module__", "") == _bind_mount.__name__
    try:
        residual_mps = (
            _bind_mount.mounted_targets(Path("/usr/trim/www"), strict=True)
            if strict_mounts else _bind_mount.mounted_targets(Path("/usr/trim/www"))
        )
    except _bind_mount.MountInfoError as exc:
        residual_mps = []
        mount_errors.append({"path": "/proc/self/mountinfo", "error": str(exc)})
    real_umount = getattr(_bind_mount.bind_umount, "__module__", "") == _bind_mount.__name__
    for mp in residual_mps:
        if (mp == "/usr/trim/www/apps/docker/index.html"
                or (mp.startswith("/usr/trim/www/static/app/icons/") and mp.endswith("/icon.png"))):
            if real_umount:
                ok_u, err_u = _bind_mount.bind_umount(Path(mp), owned_roots=(env.DATA_ROOT,))
            else:
                ok_u, err_u = _bind_mount.bind_umount(Path(mp))
            if not ok_u:
                mount_errors.append({"path": mp, "error": err_u})
    if mount_errors:
        results.append({
            "backup_id": "bind-mounts",
            "patch_id": "bind-mount",
            "restored": [],
            "removed": [],
            "skipped": [],
            "retained": [],
            "errors": mount_errors,
        })
    complete = all(r.get("ok") for r in disabled) and all(
        not (r.get("skipped") or r.get("errors")) for r in results)
    return {"ok": complete, "disabled": disabled, "results": results}
