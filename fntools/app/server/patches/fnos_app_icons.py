"""系统应用图标：基于单文件只读 mount --bind 替换飞牛桌面内置系统应用图标。"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from clients import secure_download
from clients.icon_library import IconLibrary, IconLibraryError, is_png, png_problem, read_validated_png
from core import backup as _backup
from core import bind_mount as _bind_mount
from core import env as _env
from core import store as _store
from core.fs import sha256_bytes as _sha256
from core.locking import operation_locked
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._icons import common as _icon_common

LOG = logging.getLogger("fntools.appicons")
PATCH_ID = "fnos-app-icons"
FNOS_APP_ICONS_DIR = Path("/usr/trim/www/static/app/icons")
LIBRARY_INDEX = _icon_common.LIBRARY_INDEX
MAX_ICON_BYTES = _icon_common.MAX_ICON_BYTES
DEFAULT_SOURCE = _icon_common.DEFAULT_SOURCE
WATCH_INTERVAL = 120.0
SKIP_NAMES = {"icon.png", "._icon.png"}

APP_TITLES = {
    "trim.account": "账号", "trim.ai": "AI 助手", "trim.app-center": "应用中心",
    "trim.backup-and-sync": "备份与同步", "trim_core": "系统核心", "trim.docker": "Docker",
    "trim.download-center": "下载中心", "trim.download-center.manager": "下载中心 · 管理器",
    "trim.download-center.setting": "下载中心 · 设置", "trim.file-manager": "文件管理",
    "trim.file-manager.administrators": "文件管理 · 管理员", "trim.file-manager.setting": "文件管理 · 设置",
    "trim.file-manager.trash": "回收站", "trim.file-preview": "文件预览",
    "trim.log-center": "日志中心", "trim.media": "影视", "trim.photos": "相册",
    "trim.resource-manager": "资源监控", "trim.setting": "系统设置",
    "trim.text-editor": "文本编辑器", "trim.virtual-machine": "虚拟机",
    "trim.vm": "虚拟机 · 管理", "trim.vm.vnc": "虚拟机 · VNC",
}


def _safe_appid(appid: str) -> str:
    value = (appid or "").strip()
    if not value or len(value) > 64 or value.startswith(".") or "/" in value or "\\" in value or ".." in value:
        return ""
    return value if all(c.isalnum() or c in "._-" for c in value) else ""


@register
class FnosAppIcons(Patch):
    meta = PatchMeta(
        id=PATCH_ID, group="docker", name="系统应用图标",
        desc="替换飞牛桌面内置系统应用图标，只读挂载生效。",
        version="1.1.0", mode="inject", risk="low", needs_root=True,
        default_enabled=False, file_recovery_required=False,
        requires_paths=[str(FNOS_APP_ICONS_DIR)],
        docs="只读挂载生效，飞牛系统大版本升级前建议先关闭。",
    )

    _cache_dir = staticmethod(_icon_common.cache_dir)
    _local_dir = staticmethod(_icon_common.local_dir)

    def _library(self) -> IconLibrary:
        return _icon_common.build_library(cache=self._cache_dir(), local=self._local_dir(), index_path=LIBRARY_INDEX)

    def _target(self, appid: str) -> Path:
        return FNOS_APP_ICONS_DIR / appid / "icon.png"

    @staticmethod
    def _store_dir() -> Path:
        return Path(_env.DATA_ROOT) / "app-icons"

    def _stored_path(self, appid: str) -> Path:
        return self._store_dir() / f"{appid}.png"

    @staticmethod
    def _assignments() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("assignments")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_assignment(appid: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "assignments", appid, entry)

    @staticmethod
    def _enabled() -> bool:
        return bool(_store.patch_state(PATCH_ID).get("enabled"))

    def on_start(self, ctx: PatchContext) -> None:
        if self._enabled():
            self.restore_missing()

    @operation_locked
    def _reapply_apps(self, appids: list[str]) -> dict[str, Any]:
        assignments, results, done = self._assignments(), [], 0
        for appid in appids:
            safe = _safe_appid(appid)
            if not safe or safe != appid:
                results.append({"app": appid, "status": "failed", "message": "非法的应用 id"})
                continue
            entry = assignments.get(safe)
            if not isinstance(entry, dict) or not entry:
                results.append({"app": safe, "status": "skipped", "message": "没有该图标的记录"})
                continue
            target = self._target(safe)
            if _bind_mount.is_mounted(target):
                results.append({"app": safe, "status": "skipped", "message": "图标已挂载，无需重新应用"})
                continue
            stored = self._stored_path(safe)
            if not stored.is_file():
                results.append({"app": safe, "status": "failed", "message": "没有可用的图标副本，请重新选择图标"})
                continue
            try:
                data = stored.read_bytes()
                if not is_png(data):
                    results.append({"app": safe, "status": "failed", "message": "图标副本损坏，请重新选择图标"})
                    continue
                if (exp := str(entry.get("sha256") or "")) and _sha256(data) != exp:
                    results.append({"app": safe, "status": "failed", "message": "图标副本摘要与记录不一致，请重新选择图标"})
                    continue
                ok, err = _bind_mount.bind_mount_ro(stored, target)
                if not ok:
                    results.append({"app": safe, "status": "failed", "message": f"只读挂载失败：{err}"})
                    continue
                self._save_assignment(safe, {**entry, "mounted": True, "recovered_at": int(time.time())})
                results.append({"app": safe, "status": "reapplied", "message": "已恢复挂载"})
                done += 1
            except (OSError, ValueError) as exc:
                LOG.warning("恢复应用图标挂载失败 %s：%s", safe, exc)
                results.append({"app": safe, "status": "failed", "message": str(exc)})
        return {"results": results, "reapplied": done}

    @operation_locked
    def restore_missing(self) -> int:
        return int(self._reapply_apps(list(self._assignments().keys())).get("reapplied") or 0)

    def _app_ids(self) -> list[str]:
        try:
            entries = sorted(FNOS_APP_ICONS_DIR.iterdir())
        except OSError:
            return []
        return [e.name for e in entries if e.is_dir() and e.name not in SKIP_NAMES and not e.name.startswith("._")
                and (e / "icon.png").is_file() and _safe_appid(e.name)]

    def _state_of(self, appid: str) -> dict[str, Any]:
        target, entry = self._target(appid), self._assignments().get(appid) or {}
        exists, mounted, assigned = target.is_file(), _bind_mount.is_mounted(target), bool(entry)
        current = ""
        if mounted and self._stored_path(appid).is_file():
            current = str(entry.get("sha256") or "")
        elif exists:
            try:
                current = _sha256(target.read_bytes())
            except OSError:
                pass
        return {"assigned": assigned, "mounted": mounted, "overridden": assigned and not mounted,
                "exists": exists, "sha256": current, "at": entry.get("at", 0),
                "source": entry.get("source", ""), "name": entry.get("name", ""), "path": str(target)}

    def check(self, ctx: PatchContext) -> PatchStatus:
        if not FNOS_APP_ICONS_DIR.is_dir():
            return PatchStatus(available=False, message="未找到飞牛应用图标目录")
        if not (apps := self._app_ids()):
            return PatchStatus(available=False, message="图标目录下没有可替换的应用")
        assignments, enabled = self._assignments(), self._enabled()
        mounted_count = sum(1 for a in assignments if _bind_mount.is_mounted(self._target(a)))
        overridden = [a for a in assignments if self._state_of(a)["overridden"]]
        app_set = set(apps)
        active_assigned = sum(1 for a in assignments if a in app_set)
        msg = f"{len(overridden)} 个图标未挂载，可恢复挂载" if (enabled and overridden) else f"{len(apps)} 个应用 · 已替换 {active_assigned}"
        return PatchStatus(
            available=True, enabled=enabled, healthy=None if not enabled else (len(overridden) == 0), message=msg,
            details={"apps": len(apps), "assigned": len(assignments), "mounted_count": mounted_count,
                     "overridden": len(overridden), "mount_mode": "bind_ro", "support_level": "supported"},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        if not (apps := self._app_ids()):
            return ApplyResult(ok=False, message="未找到可替换的应用图标")
        if ctx.dry_run:
            return ApplyResult(ok=True, message=f"预演：可开启（{len(apps)} 个内置应用）",
                               actions=[f"识别到 {len(apps)} 个应用", "将开启系统应用图标只读挂载"])
        _store.set_patch_state(PATCH_ID, enabled=True)
        restored = self.restore_missing()
        return ApplyResult(ok=True, message=f"系统应用图标已开启（{len(apps)} 个应用" + (f"，已恢复挂载 {restored} 个" if restored else "") + "）",
                           actions=[f"识别到 {len(apps)} 个应用"])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        assignments = list(self._assignments().keys())
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将解除所有图标挂载并恢复官方原图（副本保留）",
                               actions=[f"将解除 {len(assignments)} 个图标只读挂载"])
        errors = [f"{a}: {err}" for a in assignments for ok, err in [_bind_mount.bind_umount(self._target(a))] if not ok]
        if errors:
            return ApplyResult(ok=False, message="部分图标卸载失败：" + "; ".join(errors))
        _store.set_patch_state(PATCH_ID, enabled=False)
        return ApplyResult(ok=True, message=(f"已关闭并解除挂载，原系统图标已立即恢复（{len(assignments)} 个自定义副本保留）" if assignments else "已关闭入口"))

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        if not FNOS_APP_ICONS_DIR.is_dir():
            return False, "未找到飞牛应用图标目录"
        if not (apps := self._app_ids()):
            return False, "没有可替换的应用图标"
        probe_dir = self._target(apps[0]).parent
        return (True, "") if os.access(probe_dir, os.R_OK) else (False, f"图标目录不可读：{probe_dir}")

    @operation_locked
    def on_rollback(self, ctx: PatchContext) -> None:
        filter_paths: set[str] | None = None
        if ctx.backup is not None:
            rec = ctx.backup.record
            cur_bid = _store.patch_state(PATCH_ID).get("backup_id")
            if rec.items or (cur_bid and rec.backup_id != cur_bid):
                filter_paths = {item.path for item in rec.items}
        for appid in list(self._assignments()):
            if filter_paths is not None and str(self._target(appid)) not in filter_paths:
                continue
            if _bind_mount.bind_umount(self._target(appid))[0]:
                self._drop_stored(appid)
                self._save_assignment(appid, None)

    @operation_locked
    def _write_icon(self, appid: str, data: bytes, *, source: str, name: str,
                    require_enabled: bool = False) -> dict[str, Any]:
        if require_enabled and not self._enabled():
            raise PermissionError("「系统应用图标」功能未开启，请先开启后再替换")
        safe = _safe_appid(appid)
        if not safe:
            raise ValueError("非法的应用 id")
        target = self._target(safe)
        if not target.parent.is_dir():
            raise ValueError(f"应用目录不存在：{safe}")
        if target.parent.is_symlink() or target.is_symlink():
            raise ValueError("目标图标是符号链接，已拒绝覆盖")
        _icon_common.validate_png_icon(data, max_bytes=MAX_ICON_BYTES)

        def write_stored(dest: Path) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _backup.atomic_write(str(dest), data, mode=0o644)

        ok, err = _bind_mount.remount_replace(self._stored_path(safe), target, write_stored)
        if not ok:
            raise OSError(f"只读挂载应用图标失败：{err}")
        entry = {"app": safe, "source": source, "name": name, "sha256": _sha256(data), "at": int(time.time()), "mounted": True}
        self._save_assignment(safe, entry)
        return entry

    @operation_locked
    def _restore_apps(self, appids: list[str]) -> dict[str, Any]:
        results, done = [], []
        for appid in appids:
            if not self._assignments().get(appid):
                results.append({"app": appid, "status": "skipped", "message": "没有该图标的记录"})
            elif not _safe_appid(appid) or self._target(appid).is_symlink():
                results.append({"app": appid, "status": "skipped", "message": "目标路径不安全，未修改"})
            else:
                ok, err = _bind_mount.bind_umount(self._target(appid))
                if not ok:
                    results.append({"app": appid, "status": "failed", "message": f"解除挂载失败：{err}"})
                else:
                    results.append({"app": appid, "status": "restored", "message": "已还原为官方图标"})
                    done.append(appid)
        for appid in done:
            self._save_assignment(appid, None)
            self._drop_stored(appid)
        return {"results": results, "restored": len(done)}

    def _drop_stored(self, appid: str) -> None:
        try:
            self._stored_path(appid).unlink(missing_ok=True)
        except OSError:
            pass

    @operation_locked
    def _forget_app(self, appid: str) -> dict[str, Any]:
        if not self._assignments().get(appid):
            return {"app": appid, "status": "skipped", "message": "没有该图标的记录"}
        ok_u, err_u = _bind_mount.bind_umount(self._target(appid))
        if not ok_u:
            return {"app": appid, "status": "failed", "retired_backups": [], "message": f"解除挂载失败，保留原记录：{err_u}"}
        self._save_assignment(appid, None)
        self._drop_stored(appid)
        return {"app": appid, "status": "forgotten", "retired_backups": [], "message": "已放弃记录，原系统图标保持不变"}

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        route = (path or "/").split("?")[0].rstrip("/") or "/"
        routes = {
            ("GET", "/status"): self._api_status, ("GET", "/apps"): self._api_apps,
            ("POST", "/assign"): lambda: self._api_assign(body), ("POST", "/reapply"): lambda: self._api_reapply(body),
            ("POST", "/restore"): lambda: self._api_restore(body), ("POST", "/forget"): lambda: self._api_forget(body),
        }
        handler = routes.get((method, route))
        if handler is None:
            return None
        try:
            return handler()
        except PermissionError as exc:
            return 409, {"error": str(exc)}
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except IconLibraryError as exc:
            return 502, {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("系统应用图标接口失败：%s", route)
            return 500, {"error": f"操作失败：{exc}"}

    def _api_status(self) -> tuple[int, Any]:
        cdir = self._cache_dir()
        return 200, {
            "icons_dir": str(FNOS_APP_ICONS_DIR), "apps": len(self._app_ids()),
            "assigned": len(self._assignments()), "library_total": len(self._library().names(DEFAULT_SOURCE)),
            "cached": sum(1 for _ in cdir.glob(f"{DEFAULT_SOURCE}__*.png")) if cdir.is_dir() else 0,
        }

    def _api_apps(self) -> tuple[int, Any]:
        out = [{"id": a, "title": APP_TITLES.get(a, a), **self._state_of(a)} for a in self._app_ids()]
        return 200, {"apps": out, "total": len(out)}

    def _resolve(self, body: dict) -> tuple[bytes, str, str]:
        return _icon_common.resolve_icon_payload(body, library_fn=self._library)

    def _api_assign(self, body: dict) -> tuple[int, Any]:
        if not self._enabled():
            return 409, {"error": "「系统应用图标」功能未开启，请先开启后再替换"}
        appid = _safe_appid(str(body.get("app") or ""))
        if not appid:
            raise ValueError("请指定要替换的应用")
        if appid not in self._app_ids():
            raise ValueError(f"不是可替换的飞牛应用：{appid}")
        data, source, name = self._resolve(body)
        entry = self._write_icon(appid, data, source=source or "library", name=name or appid, require_enabled=True)
        return 200, {"ok": True, "app": appid, "title": APP_TITLES.get(appid, appid),
                     "sha256": entry["sha256"], "message": "已替换，刷新飞牛桌面或应用中心即可看到"}

    def _api_reapply(self, body: dict) -> tuple[int, Any]:
        if not self._enabled():
            return 409, {"error": "「系统应用图标」功能未开启，请先开启后再重新应用"}
        if raw_app := str(body.get("app") or "").strip():
            appid = _safe_appid(raw_app)
            if not appid:
                raise ValueError("请指定有效的应用 id")
            return 200, self._reapply_apps([appid])
        if "all" in body and not body.get("all"):
            raise ValueError("请指定要重新应用的应用，或显式传入 all")
        apps = [a for a in self._assignments() if self._state_of(a)["overridden"]]
        return 200, self._reapply_apps(apps) if apps else {"results": [], "reapplied": 0}

    def _api_forget(self, body: dict) -> tuple[int, Any]:
        appid = _safe_appid(str(body.get("app") or ""))
        if not appid:
            raise ValueError("请指定要放弃记录的应用")
        return 200, self._forget_app(appid)

    def _api_restore(self, body: dict) -> tuple[int, Any]:
        if appid := _safe_appid(str(body.get("app") or "")):
            return 200, self._restore_apps([appid])
        if not body.get("all"):
            raise ValueError("请指定应用，或显式传入 all")
        apps = list(self._assignments().keys())
        return 200, self._restore_apps(apps) if apps else {"results": [], "restored": 0}

    def icon_bytes(self, source: str, name: str) -> bytes | None:
        if source != "app":
            return None
        appid = _safe_appid(name)
        if not appid or appid not in self._app_ids():
            return None
        if appid in self._assignments():
            if (data := read_validated_png(self._stored_path(appid), roots=[self._store_dir()])) is not None:
                return data
        return read_validated_png(self._target(appid), roots=[FNOS_APP_ICONS_DIR])
