"""系统应用图标：基于单文件只读 mount --bind 替换飞牛桌面内置系统应用图标。

真机确认（fnOS 1.2.1102）：
  * 内置系统应用图标位于 `/usr/trim/www/static/app/icons/<appid>/icon.png`（23 个）；
  * `ngx_http_trim_recover_module` 仅通过纯 inotify 监听 `/usr/trim/www`，
    而 Linux `mount --bind` + `remount,ro,bind` 修改内核挂载表且不触发底层 inotify 事件，
    可实现零写入 `/usr/trim/www`、零恢复风暴、零前端断连；
  * 自定义图标本体保存在 `DATA_ROOT/app-icons/<appid>.png`，停用或还原时 `umount` 即可
    立即恢复底层未动过的官方图标；NAS 重启后 `on_start()` 自动恢复只读挂载。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import time
from pathlib import Path
from typing import Any

from clients import secure_download
from clients.icon_library import IconLibrary, IconLibraryError, is_png, png_problem
from core import backup as _backup
from core import bind_mount as _bind_mount
from core import docker_web_mount as _docker_web
from core import env as _env
from core import store as _store
from core.locking import operation_locked
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

LOG = logging.getLogger("fntools.appicons")

PATCH_ID = "fnos-app-icons"

#: 飞牛应用的图标目录（<appid>/icon.png）
FNOS_APP_ICONS_DIR = Path("/usr/trim/www/static/app/icons")
#: 内置图标索引（与容器图标共用）
LIBRARY_INDEX = Path(__file__).resolve().parent.parent / "data" / "docker_icons.json"
MAX_ICON_BYTES = 5 * 1024 * 1024
DEFAULT_SOURCE = "hd"
#: 自愈检查间隔（秒）：www 被系统重建后最多等这么久自动写回
WATCH_INTERVAL = 120.0
#: 不参与替换的文件（macOS 元数据 / 目录级图标）
SKIP_NAMES = {"icon.png", "._icon.png"}

#: 应用中文名（面板显示用；未收录的按 appid 原样显示）
APP_TITLES = {
    "trim.account": "账号",
    "trim.ai": "AI 助手",
    "trim.app-center": "应用中心",
    "trim.backup-and-sync": "备份与同步",
    "trim_core": "系统核心",
    "trim.docker": "Docker",
    "trim.download-center": "下载中心",
    "trim.download-center.manager": "下载中心 · 管理器",
    "trim.download-center.setting": "下载中心 · 设置",
    "trim.file-manager": "文件管理",
    "trim.file-manager.administrators": "文件管理 · 管理员",
    "trim.file-manager.setting": "文件管理 · 设置",
    "trim.file-manager.trash": "回收站",
    "trim.file-preview": "文件预览",
    "trim.log-center": "日志中心",
    "trim.media": "影视",
    "trim.photos": "相册",
    "trim.resource-manager": "资源监控",
    "trim.setting": "系统设置",
    "trim.text-editor": "文本编辑器",
    "trim.virtual-machine": "虚拟机",
    "trim.vm": "虚拟机 · 管理",
    "trim.vm.vnc": "虚拟机 · VNC",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_appid(appid: str) -> str:
    """应用 id 只允许字母数字与点/下划线/连字符，且不得含路径成分。

    以 "." 开头的一律拒绝："." 本身会指向图标根目录（写到根下的 icon.png），
    "._xxx" 是 macOS 元数据目录。
    """
    value = (appid or "").strip()
    if not value or len(value) > 64 or value.startswith("."):
        return ""
    if "/" in value or "\\" in value or ".." in value:
        return ""
    if not all(c.isalnum() or c in "._-" for c in value):
        return ""
    return value


@register
class FnosAppIcons(Patch):
    meta = PatchMeta(
        id=PATCH_ID,
        group="docker",
        name="系统应用图标",
        desc="替换飞牛桌面内置系统应用图标，只读挂载生效。",
        version="1.1.0",
        mode="inject",
        risk="low",
        needs_root=True,
        default_enabled=False,
        file_recovery_required=False,
        requires_paths=[str(FNOS_APP_ICONS_DIR)],
        docs="只读挂载生效，飞牛系统大版本升级前建议先关闭。",
    )

    # ---- 内部工具 -----------------------------------------------------------
    def _cache_dir(self) -> Path:
        configured = str(_store.CONFIG.get("icon_cache_dir") or "").strip()
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_absolute():
                return candidate
        return Path(_env.DATA_ROOT) / "icon-cache"

    @staticmethod
    def _local_dir() -> Path:
        """用户自行下载图标的目录（与容器图标功能共用）。"""
        configured = str(_store.CONFIG.get("icon_local_dir") or "").strip()
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_absolute():
                return candidate
        return Path(_env.DATA_ROOT) / "icons-local"

    def _library(self) -> IconLibrary:
        return IconLibrary(self._cache_dir(), LIBRARY_INDEX,
                           proxy_url=str(_store.CONFIG.get("poster_proxy_url") or ""),
                           local_dir=self._local_dir(),
                           overlay_index_path=Path(_env.DATA_ROOT) / "icon-index-overlay.json")

    def _target(self, appid: str) -> Path:
        return FNOS_APP_ICONS_DIR / appid / "icon.png"

    @staticmethod
    def _store_dir() -> Path:
        """图标副本目录：www 被系统重建后据此自动恢复。"""
        return Path(_env.DATA_ROOT) / "app-icons"

    def _stored_path(self, appid: str) -> Path:
        return self._store_dir() / f"{appid}.png"

    def on_start(self, ctx: PatchContext) -> None:
        if self._enabled():
            self.restore_missing()

    @operation_locked
    def _reapply_apps(self, appids: list[str]) -> dict[str, Any]:
        """为已配置但未处于只读挂载状态的应用图标恢复 mount --bind。"""
        assignments = self._assignments()
        results: list[dict[str, Any]] = []
        done = 0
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
                expected_sha = str(entry.get("sha256") or "")
                if expected_sha and _sha256(data) != expected_sha:
                    results.append({"app": safe, "status": "failed", "message": "图标副本摘要与记录不一致，请重新选择图标"})
                    continue
                ok, err = _bind_mount.bind_mount_ro(stored, target)
                if not ok:
                    results.append({"app": safe, "status": "failed", "message": f"只读挂载失败：{err}"})
                    continue
                self._save_assignment(safe, {
                    **entry,
                    "mounted": True,
                    "recovered_at": int(time.time()),
                })
                results.append({"app": safe, "status": "reapplied", "message": "已恢复挂载"})
                done += 1
            except (OSError, ValueError) as exc:
                LOG.warning("恢复应用图标挂载失败 %s：%s", safe, exc)
                results.append({"app": safe, "status": "failed", "message": str(exc)})
        return {"results": results, "reapplied": done}

    @operation_locked
    def restore_missing(self) -> int:
        """把所有未挂载的自定义图标恢复只读挂载，返回恢复数量。"""
        res = self._reapply_apps(list(self._assignments().keys()))
        return int(res.get("reapplied") or 0)

    def _app_ids(self) -> list[str]:
        """扫描应用目录：只看含 icon.png 的子目录。"""
        try:
            entries = sorted(FNOS_APP_ICONS_DIR.iterdir())
        except OSError:
            return []
        out: list[str] = []
        for entry in entries:
            if not entry.is_dir() or entry.name in SKIP_NAMES or entry.name.startswith("._"):
                continue
            if (entry / "icon.png").is_file() and _safe_appid(entry.name):
                out.append(entry.name)
        return out

    @staticmethod
    def _assignments() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("assignments")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_assignment(appid: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "assignments", appid, entry)

    def _state_of(self, appid: str) -> dict[str, Any]:
        """返回该应用图标的当前状态（含只读挂载状态）。"""
        target = self._target(appid)
        entry = self._assignments().get(appid) or {}
        exists = target.is_file()
        mounted = _bind_mount.is_mounted(target)
        assigned = bool(entry)
        # 已配置但未挂载（如重启后尚未恢复挂载）标记为 overridden 以便一键恢复挂载
        overridden = assigned and not mounted
        current = ""
        if mounted and self._stored_path(appid).is_file():
            current = str(entry.get("sha256") or "")
        elif exists:
            try:
                current = _sha256(target.read_bytes())
            except OSError:
                current = ""
        return {
            "assigned": assigned,
            "mounted": mounted,
            "overridden": overridden,
            "exists": exists,
            "sha256": current,
            "at": entry.get("at", 0),
            "source": entry.get("source", ""),
            "name": entry.get("name", ""),
            "path": str(target),
        }

    # ---- 生命周期 -----------------------------------------------------------
    def check(self, ctx: PatchContext) -> PatchStatus:
        if not FNOS_APP_ICONS_DIR.is_dir():
            return PatchStatus(available=False, message="未找到飞牛应用图标目录")
        apps = self._app_ids()
        if not apps:
            return PatchStatus(available=False, message="图标目录下没有可替换的应用")
        assignments = self._assignments()
        mounted_count = sum(1 for a in assignments if _bind_mount.is_mounted(self._target(a)))
        overridden = [a for a in assignments if self._state_of(a)["overridden"]]
        enabled = self._enabled()
        message = f"{len(apps)} 个应用，已换 {len(assignments)}"
        if enabled and overridden:
            message = f"{len(overridden)} 个图标未挂载，可点「恢复挂载」"
        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=None if not enabled else (len(overridden) == 0),
            message=message,
            details={"apps": len(apps), "assigned": len(assignments),
                     "mounted_count": mounted_count,
                     "overridden": len(overridden),
                     "mount_mode": "bind_ro",
                     "support_level": "supported"},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        apps = self._app_ids()
        if not apps:
            return ApplyResult(ok=False, message="未找到可替换的应用图标")
        if ctx.dry_run:
            return ApplyResult(ok=True, message=f"预演：可开启（{len(apps)} 个内置应用）",
                               actions=[f"识别到 {len(apps)} 个应用", "将开启系统应用图标只读挂载"])
        _store.set_patch_state(PATCH_ID, enabled=True)
        restored = self.restore_missing()
        msg = f"系统应用图标已开启（{len(apps)} 个应用" + (f"，已恢复挂载 {restored} 个" if restored else "") + "）"
        return ApplyResult(ok=True, message=msg, actions=[f"识别到 {len(apps)} 个应用"])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        assignments = list(self._assignments().keys())
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将解除所有图标挂载并恢复官方原图（副本保留）",
                               actions=[f"将解除 {len(assignments)} 个图标只读挂载"])
        errors: list[str] = []
        for appid in assignments:
            ok, err = _bind_mount.bind_umount(self._target(appid))
            if not ok:
                errors.append(f"{appid}: {err}")
        if errors:
            return ApplyResult(ok=False, message="部分图标卸载失败：" + "; ".join(errors))
        _store.set_patch_state(PATCH_ID, enabled=False)
        return ApplyResult(
            ok=True,
            message=(f"已关闭并解除挂载，原系统图标已立即恢复（{len(assignments)} 个自定义副本保留）"
                     if assignments else "已关闭入口"),
        )

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        if not FNOS_APP_ICONS_DIR.is_dir():
            return False, "未找到飞牛应用图标目录"
        apps = self._app_ids()
        if not apps:
            return False, "没有可替换的应用图标"
        probe_dir = self._target(apps[0]).parent
        if not os.access(probe_dir, os.R_OK):
            return False, f"图标目录不可读：{probe_dir}"
        return True, ""

    @operation_locked
    def on_rollback(self, ctx: PatchContext) -> None:
        """回滚时按受影响范围卸载只读挂载并清理副本与状态映射；卸载失败时保留对应记录。"""
        if ctx.backup is not None:
            rec = ctx.backup.record
            paths = {item.path for item in rec.items}
            # 非本补丁主恢复点的旧单条回滚仅按路径匹配对应 appid，避免误清其他应用图标
            cur_bid = _store.patch_state(PATCH_ID).get("backup_id")
            if rec.items or (cur_bid and rec.backup_id != cur_bid):
                for appid in list(self._assignments()):
                    if str(self._target(appid)) in paths:
                        ok, _err = _bind_mount.bind_umount(self._target(appid))
                        if ok:
                            self._drop_stored(appid)
                            self._save_assignment(appid, None)
                return
        for appid in list(self._assignments()):
            ok, _err = _bind_mount.bind_umount(self._target(appid))
            if ok:
                self._drop_stored(appid)
                self._save_assignment(appid, None)

    # ---- 写入 / 还原 --------------------------------------------------------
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
        if len(data) > MAX_ICON_BYTES:
            raise ValueError("图标不能超过 5 MB")
        problem = png_problem(data)
        if problem:
            raise ValueError(f"图标内容不合格：{problem}")

        stored = self._stored_path(safe)
        digest = _sha256(data)

        def write_stored(dest: Path) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _backup.atomic_write(str(dest), data, mode=0o644)

        ok, err = _bind_mount.remount_replace(stored, target, write_stored)
        if not ok:
            raise OSError(f"只读挂载应用图标失败：{err}")

        entry = {
            "app": safe,
            "source": source,
            "name": name,
            "sha256": digest,
            "at": int(time.time()),
            "mounted": True,
        }
        self._save_assignment(safe, entry)
        return entry

    @operation_locked
    def _restore_apps(self, appids: list[str]) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        done: list[str] = []
        for appid in appids:
            entry = self._assignments().get(appid)
            if not entry:
                results.append({"app": appid, "status": "skipped", "message": "没有该图标的记录"})
                continue
            if not _safe_appid(appid) or self._target(appid).is_symlink():
                results.append({"app": appid, "status": "skipped", "message": "目标路径不安全，未修改"})
                continue
            ok, err = _bind_mount.bind_umount(self._target(appid))
            if not ok:
                results.append({"app": appid, "status": "failed", "message": f"解除挂载失败：{err}"})
                continue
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
        """放弃记录：解除挂载（若有）、删除副本与状态记录，不动底层原图标文件。"""
        entry = self._assignments().get(appid)
        if not entry:
            return {"app": appid, "status": "skipped", "message": "没有该图标的记录"}
        ok_u, err_u = _bind_mount.bind_umount(self._target(appid))
        if not ok_u:
            return {"app": appid, "status": "failed", "retired_backups": [],
                    "message": f"解除挂载失败，保留原记录：{err_u}"}
        self._save_assignment(appid, None)
        self._drop_stored(appid)
        return {"app": appid, "status": "forgotten", "retired_backups": [],
                "message": "已放弃记录，原系统图标保持不变"}

    # ---- HTTP 接口 ----------------------------------------------------------
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        route = (path or "/").split("?")[0].rstrip("/") or "/"
        try:
            if route == "/status" and method == "GET":
                return self._api_status()
            if route == "/apps" and method == "GET":
                return self._api_apps()
            if route == "/assign" and method == "POST":
                return self._api_assign(body)
            if route == "/reapply" and method == "POST":
                return self._api_reapply(body)
            if route == "/restore" and method == "POST":
                return self._api_restore(body)
            if route == "/forget" and method == "POST":
                return self._api_forget(body)
            return None
        except PermissionError as exc:
            return 409, {"error": str(exc)}
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except IconLibraryError as exc:
            return 502, {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 面板需要看到失败原因
            LOG.exception("系统应用图标接口失败：%s", route)
            return 500, {"error": f"操作失败：{exc}"}

    def _api_status(self) -> tuple[int, Any]:
        apps = self._app_ids()
        lib = self._library()
        return 200, {
            "icons_dir": str(FNOS_APP_ICONS_DIR),
            "apps": len(apps),
            "assigned": len(self._assignments()),
            "library_total": len(lib.names(DEFAULT_SOURCE)),
            "cached": sum(1 for _ in self._cache_dir().glob(f"{DEFAULT_SOURCE}__*.png"))
            if self._cache_dir().is_dir() else 0,
        }

    def _api_apps(self) -> tuple[int, Any]:
        out = []
        for appid in self._app_ids():
            out.append({
                "id": appid,
                "title": APP_TITLES.get(appid, appid),
                **self._state_of(appid),
            })
        return 200, {"apps": out, "total": len(out)}

    def _resolve(self, body: dict) -> tuple[bytes, str, str]:
        source = str(body.get("source") or "").strip()
        name = str(body.get("name") or body.get("filename") or "").strip()
        b64_raw = body.get("data_base64") or body.get("image_base64")
        if b64_raw:
            raw = str(b64_raw)
            if raw.startswith("data:"):
                _, _, raw = raw.partition(",")
            try:
                return base64.b64decode(raw, validate=True), source or "upload", name
            except (binascii.Error, ValueError) as exc:
                raise ValueError("图标 base64 无法解码") from exc
        if body.get("url"):
            proxy = str(_store.CONFIG.get("poster_proxy_url") or "")
            return (secure_download.download_image(str(body["url"]), proxy_url=proxy),
                    source or "url", name or Path(str(body["url"])).name)
        if body.get("reuse_source") and body.get("reuse_name"):
            reused = _docker_web.read_existing_icon_bytes(
                str(body["reuse_source"]), str(body["reuse_name"]))
            if not reused:
                raise ValueError("未找到可复用的本地图标")
            return reused, source or "reuse", name or str(body["reuse_name"])
        if source and name:
            lib = self._library()
            return lib.ensure_cached(source, name).read_bytes(), source, name
        raise ValueError("请提供图标库条目、上传内容或图片直链")

    @staticmethod
    def _enabled() -> bool:
        return bool(_store.patch_state(PATCH_ID).get("enabled"))

    def _api_assign(self, body: dict) -> tuple[int, Any]:
        # 写 /usr/trim/www 会触发飞牛 www 重建（客户端断连），所以本补丁默认关闭；
        # 后端必须自己把关，不能只靠面板按钮隐藏。
        if not self._enabled():
            return 409, {"error": "「系统应用图标」功能未开启，请先开启后再替换"}
        appid = _safe_appid(str(body.get("app") or ""))
        if not appid:
            raise ValueError("请指定要替换的应用")
        if appid not in self._app_ids():
            raise ValueError(f"不是可替换的飞牛应用：{appid}")
        data, source, name = self._resolve(body)
        entry = self._write_icon(appid, data, source=source or "library",
                                 name=name or appid, require_enabled=True)
        return 200, {
            "ok": True,
            "app": appid,
            "title": APP_TITLES.get(appid, appid),
            "sha256": entry["sha256"],
            "message": "已替换，刷新飞牛桌面或应用中心即可看到",
        }

    def _api_reapply(self, body: dict) -> tuple[int, Any]:
        if not self._enabled():
            return 409, {"error": "「系统应用图标」功能未开启，请先开启后再重新应用"}
        raw_app = str(body.get("app") or "").strip()
        if raw_app:
            appid = _safe_appid(raw_app)
            if not appid:
                raise ValueError("请指定有效的应用 id")
            return 200, self._reapply_apps([appid])
        if "all" in body and not body.get("all"):
            raise ValueError("请指定要重新应用的应用，或显式传入 all")
        apps = [a for a in self._assignments() if self._state_of(a)["overridden"]]
        if not apps:
            return 200, {"results": [], "reapplied": 0}
        return 200, self._reapply_apps(apps)

    def _api_forget(self, body: dict) -> tuple[int, Any]:
        # 放弃记录不写 www，停用状态下也允许；只支持逐个操作
        appid = _safe_appid(str(body.get("app") or ""))
        if not appid:
            raise ValueError("请指定要放弃记录的应用")
        return 200, self._forget_app(appid)

    def _api_restore(self, body: dict) -> tuple[int, Any]:
        # 还原允许在停用状态下进行：停用后用户仍需要清掉残留的自定义图标，
        # 走的是正常的恢复点回滚（带漂移检测，不覆盖外部改动）。
        appid = _safe_appid(str(body.get("app") or ""))
        if appid:
            return 200, self._restore_apps([appid])
        if not body.get("all"):
            raise ValueError("请指定应用，或显式传入 all")
        apps = list(self._assignments().keys())
        if not apps:
            return 200, {"results": [], "restored": 0}
        return 200, self._restore_apps(apps)

    # ---- 缩略图（供 server.py 的 /api/docker-icon?source=app） ----------------
    def icon_bytes(self, source: str, name: str) -> bytes | None:
        if source != "app":
            return None
        appid = _safe_appid(name)
        if not appid or appid not in self._app_ids():
            return None
        if appid in self._assignments():
            stored = self._stored_path(appid)
            try:
                if stored.is_file():
                    return stored.read_bytes()
            except OSError as exc:
                LOG.info("应用图标副本不可读 %s：%s", appid, exc)
        target = self._target(appid)
        try:
            if target.is_file():
                return target.read_bytes()
        except OSError as exc:
            LOG.info("应用图标不可读 %s：%s", appid, exc)
        return None
