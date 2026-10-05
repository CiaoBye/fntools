"""系统应用图标：替换飞牛桌面 / 应用中心里各应用的图标。

真机确认（fnOS 1.2.0701）：
  * 应用图标位于 `/usr/trim/www/static/app/icons/<appid>/icon.png`，
    当前设备有 23 个应用（trim.docker、trim.media、trim.photos、trim.file-manager …）；
  * 这些文件是**系统安装时展开的 live 资源**（mtime = 系统安装时间），
    而 `/usr/trim/share/.restore/www.zip` 更早，是安装包自带的归档；
    平时不会从归档重建，因此改 live 文件即可持久生效；
  * 若将来系统升级重建了 live 资源，本功能会在面板上提示「图标已被系统覆盖，请重新应用」，
    而不是静默失效。

与「Docker 容器图标」共用同一个图标库与下载缓存，但写入目标不同，
因此拆成独立补丁，两者可分别启停。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from clients import secure_download
from clients.icon_library import IconLibrary, IconLibraryError, is_png
from core import backup as _backup
from core import env as _env
from core import store as _store
from core import icon_recovery as _icon_recovery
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
    """应用 id 只允许字母数字与点/下划线/连字符，且不得含路径成分。"""
    value = (appid or "").strip()
    if not value or len(value) > 64:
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
        desc="替换飞牛桌面与应用中心里各应用的图标（Docker、影视、相册、文件管理…），"
             "写入前自动备份原图标，可单个或一键还原。",
        version="1.0.0",
        mode="inject",
        risk="medium",
        needs_root=True,
        # 当前 fnOS 对 /usr/trim/www 有秒级还原保护，写进去也会被还原，
        # 因此默认关闭，避免用户误开后反复触发 www 重建。
        default_enabled=False,
        requires_paths=[str(FNOS_APP_ICONS_DIR)],
        docs="写入 /usr/trim/www/static/app/icons/<appid>/icon.png；"
             "注意该目录会被飞牛从 www.zip 在约 10 秒内还原，当前系统版本下无法持久生效。",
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
                           local_dir=self._local_dir())

    def _target(self, appid: str) -> Path:
        return FNOS_APP_ICONS_DIR / appid / "icon.png"

    @staticmethod
    def _store_dir() -> Path:
        """图标副本目录：www 被系统重建后据此自动恢复。"""
        return Path(_env.DATA_ROOT) / "app-icons"

    def _stored_path(self, appid: str) -> Path:
        return self._store_dir() / f"{appid}.png"

    # ---- 关于自愈：已停用 ----------------------------------------------------
    # 实测（fnOS 1.2.0701）：往 /usr/trim/www/ 写文件后，飞牛会在 **10 秒内**
    # 从 /usr/trim/share/.restore/www.zip 还原，并且每次改动都触发一次 www 重建
    # （前端与飞牛桌面客户端在重建瞬间会「连接已断开」）。
    # 所以「反复写回」不是自愈而是拉锯：既无效又伤客户端。
    # restore_missing() 保留为显式工具（例如将来配合「写 www.zip 归档」的方案使用），
    # 但不再由守护线程自动调用。
    def on_start(self, ctx: PatchContext) -> None:
        return

    @operation_locked
    def restore_missing(self) -> int:
        """把被系统重置的图标按副本写回，返回恢复数量。"""
        count = 0
        for appid, entry in list(self._assignments().items()):
            stored = self._stored_path(appid)
            if not stored.is_file():
                continue
            target = self._target(appid)
            try:
                current = _sha256(target.read_bytes()) if target.is_file() else ""
            except OSError:
                current = ""
            if current == entry.get("sha256"):
                continue
            try:
                data = stored.read_bytes()
                if not is_png(data):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                updated = self._write_icon(appid, data, source=str(entry.get("source") or ""),
                                           name=str(entry.get("name") or ""))
                self._save_assignment(appid, {**updated, "recovered_at": int(time.time())})
                count += 1
            except OSError as exc:
                LOG.warning("恢复应用图标失败 %s：%s", appid, exc)
        return count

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
        """返回该应用图标的当前状态（含「被系统覆盖」检测）。"""
        target = self._target(appid)
        entry = self._assignments().get(appid) or {}
        exists = target.is_file()
        current = ""
        if exists:
            try:
                current = _sha256(target.read_bytes())
            except OSError:
                current = ""
        # 内容不符、或文件已被系统重建抹掉，都算「被系统重置」
        overridden = bool(entry) and current != entry.get("sha256")
        return {
            "assigned": bool(entry),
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
        overridden = [a for a in assignments if self._state_of(a)["overridden"]]
        enabled = bool(_store.patch_state(PATCH_ID).get("enabled"))
        message = f"{len(apps)} 个应用，已换 {len(assignments)} 个"
        if overridden:
            message = f"有 {len(overridden)} 个图标已被系统覆盖，请重新应用"
        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=None if not enabled or not overridden else False,
            message=message,
            details={"apps": len(apps), "assigned": len(assignments),
                     "overridden": len(overridden)},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        apps = self._app_ids()
        if not apps:
            return ApplyResult(ok=False, message="未找到可替换的应用图标")
        _store.set_patch_state(PATCH_ID, enabled=True)
        return ApplyResult(ok=True, message=f"系统应用图标已开启（{len(apps)} 个应用）",
                           actions=[f"识别到 {len(apps)} 个应用"])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        _store.set_patch_state(PATCH_ID, enabled=False)
        assigned = len(self._assignments())
        return ApplyResult(
            ok=True,
            message=(f"已关闭入口；{assigned} 个自定义图标予以保留，如需还原请在面板里执行"
                     if assigned else "已关闭入口"),
        )

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        apps = self._app_ids()
        if not apps:
            return False, "没有可替换的应用图标"
        probe_dir = self._target(apps[0]).parent
        try:
            probe = probe_dir / ".fntools-write-probe"
            probe.write_bytes(b"")
            probe.unlink(missing_ok=True)
        except OSError as exc:
            return False, f"图标目录不可写：{exc}"
        return True, ""

    # ---- 写入 / 还原 --------------------------------------------------------
    @operation_locked
    def _write_icon(self, appid: str, data: bytes, *, source: str, name: str) -> dict[str, Any]:
        safe = _safe_appid(appid)
        if not safe:
            raise ValueError("非法的应用 id")
        target = self._target(safe)
        if not target.parent.is_dir():
            raise ValueError(f"应用目录不存在：{safe}")
        if target.is_symlink():
            raise ValueError("目标图标是符号链接，已拒绝覆盖")
        if not is_png(data):
            raise ValueError("图标内容不是 PNG 图片")
        if len(data) > MAX_ICON_BYTES:
            raise ValueError("图标不能超过 5 MB")
        previous = self._assignments().get(safe) or {}

        mgr = _backup.BackupManager(PATCH_ID, reason=f"替换系统应用图标：{safe}")
        mgr.track(target)
        digest = _sha256(data)
        try:
            mode = (target.stat().st_mode & 0o777) if target.exists() else 0o644
            _backup.atomic_write(str(target), data, mode=mode)
            if _sha256(target.read_bytes()) != digest:
                raise RuntimeError("写入后校验不一致")
            mgr.commit()
        except BaseException:
            try:
                mgr.rollback(force=True)
            except Exception:  # noqa: BLE001
                LOG.exception("系统应用图标写入失败后回滚也失败：%s", target)
            raise

        recovery = _icon_recovery.finish_write(PATCH_ID, target, previous, mgr)

        # 另外留一份副本：/usr/trim/www 会被飞牛从 www.zip 整体重建，
        # 届时官方图标会覆盖我们的改动，靠这份副本自动写回。
        try:
            store_dir = self._store_dir()
            store_dir.mkdir(parents=True, exist_ok=True)
            _backup.atomic_write(str(self._stored_path(safe)), data, mode=0o644)
        except OSError as exc:
            LOG.warning("保存应用图标副本失败 %s：%s", safe, exc)

        entry = {
            "app": safe,
            "source": source,
            "name": name,
            "sha256": digest,
            "at": int(time.time()),
            "backup_id": recovery.backup_id,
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
            record = _icon_recovery.normalize(PATCH_ID, self._target(appid), entry)
            if record is None:
                results.append({"app": appid, "status": "skipped", "message": "找不到恢复点"})
                continue
            if record.backup_id != entry.get("backup_id"):
                self._save_assignment(appid, {**entry, "backup_id": record.backup_id})
            mgr = _backup.BackupManager.__new__(_backup.BackupManager)
            mgr.record = record
            mgr._counter = 0
            res = mgr.rollback(force=False)
            if res.get("errors"):
                results.append({"app": appid, "status": "failed",
                                "message": "; ".join(str(e) for e in res["errors"])})
                continue
            if res.get("skipped"):
                results.append({"app": appid, "status": "skipped",
                                "message": "文件已被外部修改，未覆盖"})
                continue
            results.append({"app": appid, "status": "restored", "message": "已还原"})
            done.append(appid)
        for appid in done:
            self._save_assignment(appid, None)
            try:
                self._stored_path(appid).unlink(missing_ok=True)
            except OSError:
                pass
        return {"results": results, "restored": len(done)}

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
            if route == "/restore" and method == "POST":
                return self._api_restore(body)
            return None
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
        name = str(body.get("name") or "").strip()
        if body.get("image_base64"):
            raw = str(body["image_base64"])
            if raw.startswith("data:"):
                _, _, raw = raw.partition(",")
            try:
                return base64.b64decode(raw, validate=True), source or "upload", name
            except (binascii.Error, ValueError) as exc:
                raise ValueError("图标 base64 无法解码") from exc
        if body.get("url"):
            proxy = str(_store.CONFIG.get("poster_proxy_url") or "")
            return (secure_download.download_image(str(body["url"]), proxy_url=proxy),
                    source or "url", name)
        if source and name:
            lib = self._library()
            return lib.ensure_cached(source, name).read_bytes(), source, name
        raise ValueError("请提供图标库条目、上传内容或图片直链")

    def _api_assign(self, body: dict) -> tuple[int, Any]:
        appid = _safe_appid(str(body.get("app") or ""))
        if not appid:
            raise ValueError("请指定要替换的应用")
        data, source, name = self._resolve(body)
        entry = self._write_icon(appid, data, source=source or "library",
                                 name=name or appid)
        return 200, {
            "ok": True,
            "app": appid,
            "title": APP_TITLES.get(appid, appid),
            "sha256": entry["sha256"],
            "message": "已替换，刷新飞牛桌面或应用中心即可看到",
        }

    def _api_restore(self, body: dict) -> tuple[int, Any]:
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
        if not appid:
            return None
        target = self._target(appid)
        try:
            if target.is_file():
                return target.read_bytes()
        except OSError as exc:
            LOG.info("应用图标不可读 %s：%s", appid, exc)
        return None
