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
from typing import Any, Iterable

from . import backup as _backup
from . import env
from . import log as _log
from . import store as _store
from .exec import ExecResult, Runner
from .locking import operation_locked

def defer_initial_sync() -> bool:
    """升级回调（`fntools reapply-all`）里重新启用补丁时，不在回调中同步等待首轮同步。

    回调是短命的 CLI 进程且会阻塞应用中心的安装进度，真正的首轮同步
    由随后重启的服务在 on_start / 工作线程里完成。
    """
    return os.environ.get("FNTOOLS_DEFER_SYNC") == "1"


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

    def __post_init__(self) -> None:
        if self.runner is None:
            self.runner = Runner(dry_run=self.dry_run)
        if self.settings is None:
            self.settings = {}

    # 便捷代理
    def run(self, cmd, **kw) -> ExecResult:
        assert self.runner is not None
        return self.runner.run(cmd, **kw)

    def write(self, path, content, *, mode: int | None = None) -> None:
        assert self.backup is not None, "补丁未提供备份管理器"
        _backup.write_file_tracked(self.backup, path, content, mode=mode)

    def copy(self, src, dest, *, mode: int | None = None) -> None:
        assert self.backup is not None, "补丁未提供备份管理器"
        _backup.copy_file_tracked(self.backup, src, dest, mode=mode)

    def track(self, path) -> Any:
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

    def on_start(self, ctx: PatchContext) -> None:
        """服务启动时调用（常驻型补丁在这里注册定时任务/监听器）。"""

    def on_stop(self, ctx: PatchContext) -> None:
        """服务停止时调用。"""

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

    previous = _store.patch_state(patch.meta.id)
    ctx = build_ctx(patch, dry_run=dry_run, with_backup=True)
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
        elif old and old.applied and not old.reverted:
            old_items = {item.path: item for item in old.items}
            new_items = {item.path: item for item in ctx.backup.record.items}
            if (old_items.keys() == new_items.keys() and
                    all(new_items[path].sha256 == item.after_sha256
                        for path, item in old_items.items())):
                # 本次只是在旧恢复点之上重写注入：把「应用后」状态合并进旧记录，
                # 并丢弃本次记录（它的原文只是上一版注入），避免留下孤儿记录。
                for path, item in old_items.items():
                    fresh = new_items[path]
                    item.after_sha256 = fresh.after_sha256
                    item.after_size = fresh.after_size
                    item.after_mtime = fresh.after_mtime
                old.save()
                _backup.delete_record(ctx.backup.record.backup_id)
                result.backup_id = old_id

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

    if result.ok and not dry_run and result.backup_id:
        try:
            _backup.retire_superseded(patch.meta.id, result.backup_id)
        except Exception as exc:
            _log.warn(f"整理旧备份记录失败：{exc}", tag=patch.meta.id)

    if not dry_run:
        _store.set_patch_state(patch.meta.id,
                               enabled=result.ok or (bool(previous.get("enabled")) and rollback_ok),
                               last_apply=time.strftime("%Y-%m-%d %H:%M:%S"),
                               backup_id=result.backup_id,
                               rollback_pending=not rollback_ok,
                               message=result.message)

    _log.audit("patch.enable.done", patch=patch.meta.id,
               result="ok" if result.ok else "fail",
               detail=f"{result.message} ({time.time() - t0:.2f}s)")
    return result


@operation_locked
def disable(patch: Patch, *, dry_run: bool = False, force: bool = False) -> ApplyResult:
    """停用补丁：常驻型仅停止；注入型执行回滚。"""
    t0 = time.time()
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
    rollback_pending = False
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
            mgr = _backup.BackupManager.__new__(_backup.BackupManager)
            mgr.record = rec
            mgr._counter = 0
            retain_if = None
            if result.ok and not dry_run:
                try:
                    clean = patch.residue_free(ctx) is True
                except Exception:
                    clean = False
                if clean:
                    # 本补丁已精确移除自身注入；同一文件里剩下的是其他补丁的改动，
                    # 整文件还原会把它们一起抹掉，因此保留现状。
                    retain_if = lambda item, path: True  # noqa: E731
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

    if not dry_run:
        _store.set_patch_state(patch.meta.id,
                               enabled=bool(st.get("enabled")) if not revert_ok else False,
                               last_disable=time.strftime("%Y-%m-%d %H:%M:%S"),
                               rollback_pending=rollback_pending,
                               message=result.message)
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


@operation_locked
def rollback_everything(*, force: bool = False) -> dict:
    """停用所有已启用补丁并回滚剩余备份；面板「全部还原」与卸载共用。"""
    disabled = []
    for p in all_patches():
        try:
            state = _store.patch_state(p.meta.id)
            st = status_of(p)
            if state.get("enabled") or st.enabled:
                outcome = disable(p, force=force)
                disabled.append({"id": p.meta.id, **outcome.to_dict()})
        except Exception as exc:
            _log.error(f"全部还原停用补丁 {p.meta.id} 失败：{exc}")
            disabled.append({"id": p.meta.id, "ok": False, "message": str(exc)})
    results = _backup.rollback_all(force=force)
    complete = all(r.get("ok") for r in disabled) and all(
        not (r.get("skipped") or r.get("errors")) for r in results)
    return {"ok": complete, "disabled": disabled, "results": results}
