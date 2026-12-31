"""Compose 项目图标：基于同源静态资产 + Docker 页面只读 mount --bind 替换项目图标。"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from clients import secure_download
from clients.icon_library import IconLibrary, IconLibraryError, png_problem, read_validated_png
from core import backup as _backup
from core import docker_web_mount as _docker_web
from core import env as _env
from core import store as _store
from core.fs import sha256_bytes as _sha256
from core.locking import operation_locked
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._icons import common as _icon_common
from patches._icons import web_map as _web_map

LOG = logging.getLogger("fntools.composeicons")
PATCH_ID = "compose-icons"
FNOS_DOCKER_INDEX = Path("/usr/trim/www/apps/docker/index.html")
DOCKERMGR_CONF = Path("/usr/trim/etc/dockermgr.conf")
LIBRARY_INDEX = _icon_common.LIBRARY_INDEX
MAX_ICON_BYTES = _icon_common.MAX_ICON_BYTES
DEFAULT_SOURCE = _icon_common.DEFAULT_SOURCE
CLIENT_SCRIPT = _docker_web.CLIENT_PATCH_JS


def safe_project(name: str) -> str:
    value = (name or "").strip().lower()
    if not value or len(value) > 64 or "/" in value or "\\" in value or ".." in value:
        return ""
    cleaned = "".join(c for c in value if c.isalnum() or c in "._-")
    return "" if not cleaned or cleaned in (".", "..") else cleaned


@register
class ComposeIcons(Patch):
    meta = PatchMeta(
        id=PATCH_ID, group="docker", name="Compose 项目图标",
        desc="自动继承对应镜像图标，也可按项目单独覆盖。",
        version="1.1.0", mode="inject", risk="low", needs_root=True,
        default_enabled=False, file_recovery_required=False,
        requires_paths=[str(FNOS_DOCKER_INDEX)],
        docs="只读挂载生效，飞牛系统大版本升级前建议先关闭。",
    )

    _cache_dir = staticmethod(_icon_common.cache_dir)
    _local_dir = staticmethod(_icon_common.local_dir)

    def _sync_static_copies(self) -> None:
        for proj, entry in self._assignments().items():
            if isinstance(entry, dict):
                stem = str(entry.get("project") or proj)
                _icon_common.sync_static_copy(self._icon_path(stem), self._static_icon_path(stem))

    def on_start(self, ctx: PatchContext) -> None:
        if self._enabled():
            self._sync_static_copies()
            _docker_web.refresh_on_start(_web_map.build_map)

    @staticmethod
    def _icons_dir() -> Path:
        return Path(_env.DATA_ROOT) / "compose-icons"

    def _icon_path(self, project: str) -> Path:
        return self._icons_dir() / f"{project}.png"

    @staticmethod
    def _static_icon_path(project: str) -> Path:
        return _docker_web.STATIC_DIR / "compose" / f"{project}.png"

    def _library(self) -> IconLibrary:
        return _icon_common.build_library(cache=self._cache_dir(), local=self._local_dir(), index_path=LIBRARY_INDEX)

    @staticmethod
    def _project_config_path() -> Path:
        return DOCKERMGR_CONF

    def _projects(self) -> list[dict[str, str]]:
        try:
            projects = json.loads(self._project_config_path().read_text(encoding="utf-8")).get("projects")
        except (OSError, ValueError, AttributeError) as exc:
            LOG.info("读取 dockermgr 配置失败：%s", exc)
            return []
        if not isinstance(projects, list):
            return []
        out = []
        for item in projects:
            if isinstance(item, dict) and (name := safe_project(raw := str(item.get("name") or "").strip())):
                out.append({"name": name, "raw_name": raw, "folder": str(item.get("folder") or ""), "source": str(item.get("source") or "")})
        out.sort(key=lambda p: p["name"])
        return out

    @staticmethod
    def _assignments() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("assignments")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_assignment(project: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "assignments", project, entry)

    @staticmethod
    def _enabled() -> bool:
        return bool(_store.patch_state(PATCH_ID).get("enabled"))

    def _mounted(self) -> bool:
        return _docker_web.is_mounted()

    def check(self, ctx: PatchContext) -> PatchStatus:
        html_path = _docker_web.DOCKER_HTML if _docker_web.DOCKER_HTML.is_file() else FNOS_DOCKER_INDEX
        if not html_path.is_file():
            return PatchStatus(available=False, message="未找到飞牛 Docker 页面入口文件")
        projects, mounted, enabled, assignments = self._projects(), self._mounted(), self._enabled(), self._assignments()
        inherited_map = _web_map.resolve_compose_inherited(projects)
        inherited = sum(
            1 for p in projects if p["name"] not in assignments
            and (_docker_web.norm_key(p.get("raw_name") or p["name"]) in inherited_map or _docker_web.norm_key(p["name"]) in inherited_map)
        )
        proj_names = {p["name"] for p in projects}
        active_assigned = sum(1 for n in assignments if n in proj_names)
        parts = [f"{len(projects)} 个项目"]
        if active_assigned:
            parts.append(f"独立 {active_assigned}")
        if inherited:
            parts.append(f"继承 {inherited}")
        msg = "只读挂载未生效，请恢复挂载" if (enabled and not mounted) else " · ".join(parts)
        return PatchStatus(
            available=True, enabled=enabled, healthy=None if not enabled else mounted, message=msg,
            details={"projects": len(projects), "assigned": len(assignments), "inherited": inherited,
                     "mounted": mounted, "injected": mounted,
                     "unassigned": sum(1 for p in projects if p["name"] not in assignments),
                     "mount_mode": "bind_ro", "support_level": "supported"},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        if not _docker_web.DOCKER_HTML.is_file():
            return ApplyResult(ok=False, message="未找到飞牛 Docker 页面入口文件")
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将通过只读挂载启用 Compose 项目图标",
                               actions=[f"将只读挂载 {_docker_web.DOCKER_HTML}"])
        self._sync_static_copies()
        _store.set_patch_state(PATCH_ID, enabled=True)
        res = _docker_web.sync_docker_web_mount(map_provider=_web_map.build_map)
        if not res.get("ok"):
            _store.set_patch_state(PATCH_ID, enabled=False)
            return ApplyResult(ok=False, message=f"挂载失败：{res.get('message') or '未知错误'}")
        return ApplyResult(ok=True, message="已通过只读挂载启用 Compose 项目图标（零改写系统原文件）",
                           actions=[f"已同步并只读挂载 {_docker_web.DOCKER_HTML}"])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将解除 Compose 页面挂载，已设置的图标保留",
                               actions=["将解除 Docker 页面只读挂载（若镜像/容器图标也不需要）"])
        _store.set_patch_state(PATCH_ID, enabled=False)
        sync_res = _docker_web.sync_docker_web_mount(map_provider=_web_map.build_map)
        if isinstance(sync_res, dict) and sync_res.get("ok") is False:
            _store.set_patch_state(PATCH_ID, enabled=True)
            return ApplyResult(ok=False, message=f"解除 Docker 页面挂载失败：{sync_res.get('message', '未知错误')}")
        return ApplyResult(ok=True, message="已解除 Compose 项目图标挂载；已设置的项目图标保留")

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        return (True, "") if self._mounted() else (False, "Docker 页面尚未建立只读挂载")

    def residue_free(self, ctx: PatchContext) -> bool | None:
        return True

    @operation_locked
    def on_rollback(self, ctx: PatchContext) -> None:
        if ctx.backup is not None:
            rec = ctx.backup.record
            paths = {item.path for item in rec.items}
            cur_bid = _store.patch_state(PATCH_ID).get("backup_id")
            if rec.items or (cur_bid and rec.backup_id != cur_bid):
                touched = False
                for project in list(self._assignments()):
                    if str(self._icon_path(project)) in paths or str(self._static_icon_path(project)) in paths:
                        self._static_icon_path(project).unlink(missing_ok=True)
                        self._save_assignment(project, None)
                        touched = True
                if touched or str(_docker_web.DOCKER_HTML) in paths:
                    _docker_web.sync_docker_web_mount(map_provider=_web_map.build_map)
                return
        for project in list(self._assignments()):
            self._static_icon_path(project).unlink(missing_ok=True)
            self._save_assignment(project, None)
        _docker_web.sync_docker_web_mount(map_provider=_web_map.build_map)

    @staticmethod
    def _sync_mount_required(*, required: bool = True) -> None:
        sync_res = _docker_web.sync_docker_web_mount(map_provider=_web_map.build_map)
        if isinstance(sync_res, dict) and sync_res.get("ok") is False:
            raise OSError(f"同步 Docker 页面挂载失败：{sync_res.get('message', '未知错误')}")

    @operation_locked
    def _write_icon(self, project: str, data: bytes, *, source: str, name: str, raw_name: str = "") -> dict[str, Any]:
        safe = safe_project(project)
        if not safe:
            raise ValueError("非法的项目名")
        _icon_common.validate_png_icon(data, max_bytes=MAX_ICON_BYTES)
        target, static_target = self._icon_path(safe), self._static_icon_path(safe)
        target.parent.mkdir(parents=True, exist_ok=True)
        static_target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or static_target.is_symlink():
            raise ValueError("目标图标为符号链接，已拒绝覆盖")
        entry = {"project": safe, "raw_name": raw_name or project, "source": source,
                 "name": name, "sha256": _sha256(data), "at": int(time.time())}
        _icon_common.write_mounted_icon(
            target, static_target, data,
            lambda state: self._save_assignment(safe, state), self._sync_mount_required,
            self._assignments().get(safe), entry,
        )
        return entry

    def _resolve(self, body: dict) -> tuple[bytes, str, str]:
        return _icon_common.resolve_icon_payload(body, library_fn=self._library)

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        route = (path or "/").split("?")[0].rstrip("/") or "/"
        try:
            if method == "POST" and route in {"/assign", "/from-url", "/restore"} and not self._enabled():
                return 409, {"error": "「Compose 项目图标」功能未开启，请先开启后再操作"}
            routes = {
                ("GET", "/status"): self._api_status, ("GET", "/projects"): self._api_projects,
                ("GET", "/map"): self._api_map, ("GET", "/script.js"): lambda: (200, CLIENT_SCRIPT),
                ("POST", "/assign"): lambda: self._api_assign(body), ("POST", "/from-url"): lambda: self._api_from_url(body),
                ("POST", "/restore"): lambda: self._api_restore(body), ("POST", "/forget"): lambda: self._api_forget(body),
            }
            handler = routes.get((method, route))
            return handler() if handler else None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except IconLibraryError as exc:
            return 502, {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Compose 图标接口失败：%s", route)
            return 500, {"error": f"操作失败：{exc}"}

    def _api_status(self) -> tuple[int, Any]:
        mounted = self._mounted()
        return 200, {"index_file": str(_docker_web.DOCKER_HTML), "config_file": str(DOCKERMGR_CONF),
                     "mounted": mounted, "injected": mounted, "projects": len(self._projects()),
                     "assigned": len(self._assignments()), "icons_dir": str(self._icons_dir())}

    def _api_projects(self) -> tuple[int, Any]:
        assignments, proj_list = self._assignments(), self._projects()
        inherited_map = _web_map.resolve_compose_inherited(proj_list)
        out = []
        for project in proj_list:
            name, raw_name = project["name"], project.get("raw_name") or project["name"]
            entry = assignments.get(name) or {}
            inh = inherited_map.get(_docker_web.norm_key(raw_name)) or inherited_map.get(_docker_web.norm_key(name))
            out.append({**project, "icon": {
                "assigned": bool(entry), "source": entry.get("source", ""), "name": entry.get("name", ""),
                "at": entry.get("at", 0), "exists": self._icon_path(name).exists(),
                "inherited": bool(not entry and inh), "inherited_slug": inh["slug"] if inh else "",
                "inherited_image": inh["image"] if inh else "", "inherited_container": inh["container"] if inh else "",
                "inherited_at": inh["at"] if inh else 0, "inherited_url": inh["url"] if inh else "",
                "inherited_fallback": bool(inh.get("fallback")) if inh else False,
                "inherited_source": inh["source"] if inh else "", "inherited_name": inh["name"] if inh else "",
            }})
        mounted = self._mounted()
        return 200, {"projects": out, "total": len(out), "mounted": mounted, "injected": mounted}

    def _api_map(self) -> tuple[int, Any]:
        assignments = self._assignments()
        mapping = {p["name"]: f"/api/docker-icon?source=compose&name={p['name']}&v={assignments[p['name']].get('at', 0)}"
                   for p in self._projects() if p["name"] in assignments and self._icon_path(p["name"]).exists()}
        return 200, {"projects": mapping, "count": len(mapping)}

    def _api_assign(self, body: dict) -> tuple[int, Any]:
        raw_input = str(body.get("project") or "").strip()
        project = safe_project(raw_input)
        if not project:
            raise ValueError("请指定要替换的项目")
        projects = {p["name"]: p for p in self._projects()}
        if project not in projects:
            raise ValueError(f"没有这个 Compose 项目：{project}")
        data, source, name = self._resolve(body)
        entry = self._write_icon(project, data, source=source or "library", name=name or project,
                                 raw_name=projects[project].get("raw_name") or raw_input)
        return 200, {"ok": True, "project": project, "sha256": entry["sha256"],
                     "message": "已替换，刷新飞牛 Docker 页面即可看到（无需硬刷）"}

    def _api_from_url(self, body: dict) -> tuple[int, Any]:
        if not body.get("url"):
            raise ValueError("缺少图片直链")
        return self._api_assign(body)

    @operation_locked
    def _api_restore(self, body: dict) -> tuple[int, Any]:
        project = safe_project(str(body.get("project") or ""))
        names = [project] if project else (list(self._assignments()) if body.get("all") else [])
        if not names:
            raise ValueError("请指定项目，或显式传入 all")
        results, snapshots = [], []
        for name in names:
            entry = self._assignments().get(name)
            if not entry:
                results.append({"project": name, "status": "skipped", "message": "没有记录"})
                continue
            try:
                target, static_target = self._icon_path(name), self._static_icon_path(name)
                if safe_project(name) != name or target.is_symlink() or static_target.is_symlink():
                    results.append({"project": name, "status": "skipped", "message": "目标路径不安全，未删除"})
                    continue
                if target.exists() and _sha256(target.read_bytes()) != entry.get("sha256"):
                    results.append({"project": name, "status": "skipped", "message": "文件已被外部修改，未删除"})
                    continue
                snapshots.append((name, dict(entry), target.read_bytes() if target.is_file() else None, static_target.read_bytes() if static_target.is_file() else None))
                target.unlink(missing_ok=True)
                static_target.unlink(missing_ok=True)
                self._save_assignment(name, None)
                results.append({"project": name, "status": "removed", "message": "已还原"})
            except OSError as exc:
                results.append({"project": name, "status": "failed", "message": str(exc)})
        if snapshots:
            sync_res = _docker_web.sync_docker_web_mount(map_provider=_web_map.build_map)
            if isinstance(sync_res, dict) and sync_res.get("ok") is False:
                for name, prev_entry, prev_t, prev_s in snapshots:
                    if prev_t is not None:
                        _backup.atomic_write(self._icon_path(name), prev_t, mode=0o644)
                    if prev_s is not None:
                        _backup.atomic_write(self._static_icon_path(name), prev_s, mode=0o644)
                    self._save_assignment(name, prev_entry)
                return 500, {"error": f"同步 Docker 页面映射失败：{sync_res.get('message', '未知错误')}"}
        return 200, {"results": results, "restored": sum(1 for r in results if r["status"] == "removed")}

    @operation_locked
    def _api_forget(self, body: dict) -> tuple[int, Any]:
        project = safe_project(str(body.get("project") or ""))
        if not project:
            raise ValueError("请指定要放弃记录的项目")
        prev_entry = self._assignments().get(project)
        if not prev_entry:
            return 200, {"project": project, "status": "skipped", "message": "没有该项目的记录"}
        static_target = self._static_icon_path(project)
        prev_s = static_target.read_bytes() if static_target.is_file() else None
        static_target.unlink(missing_ok=True)
        self._save_assignment(project, None)
        sync_res = _docker_web.sync_docker_web_mount(map_provider=_web_map.build_map)
        if isinstance(sync_res, dict) and sync_res.get("ok") is False:
            if prev_s is not None:
                _backup.atomic_write(static_target, prev_s, mode=0o644)
            self._save_assignment(project, prev_entry)
            return 500, {"error": f"同步 Docker 页面映射失败：{sync_res.get('message', '未知错误')}"}
        return 200, {"project": project, "status": "forgotten", "message": "已放弃记录"}

    def icon_bytes(self, source: str, name: str) -> bytes | None:
        if source != "compose" or not (project := safe_project(name)):
            return None
        return read_validated_png(self._icon_path(project), roots=[self._icons_dir()])
