"""Docker 图标：给飞牛 Docker 界面里的容器换自定义图标。"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from clients import container_icon_probe as _probe
from clients import secure_download
from clients.docker_api import DockerClient, DockerUnavailable, image_slug, safe_icon_stem
from clients.icon_library import IconLibrary, IconLibraryError, png_problem, read_validated_png
from core import backup as _backup
from core import docker_web_mount as _docker_web
from core import env as _env
from core import icon_recovery as _icon_recovery
from core import store as _store
from core import workers
from core.fs import sha256_bytes as _sha256
from core.locking import operation_locked
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._icons import auto_detect as _auto_detect
from patches._icons import common as _icon_common
from patches._icons import web_map as _web_map  # noqa: F401 - 注册 docker_web_mount 映射提供者

LOG = logging.getLogger("fntools.dockericons")
PATCH_ID = "docker-icon-manager"
FNOS_ICONS_DIR = Path("/usr/trim/var/dockermgr/resources/images")
DOCKER_SOCKET = Path("/var/run/docker.sock")
LIBRARY_INDEX = _icon_common.LIBRARY_INDEX
MAX_ICON_BYTES = _icon_common.MAX_ICON_BYTES
LIST_CACHE_TTL = 5.0
DEFAULT_SOURCE = _icon_common.DEFAULT_SOURCE
CACHE_WORKERS = _auto_detect.CACHE_WORKERS
AUTO_PROBE_COOLDOWN = _auto_detect.AUTO_PROBE_COOLDOWN
AUTO_STARTUP_DELAY = _auto_detect.AUTO_STARTUP_DELAY
AUTO_EVENT_DELAY = _auto_detect.AUTO_EVENT_DELAY
INDEX_REFRESH_INTERVAL = _auto_detect.INDEX_REFRESH_INTERVAL

_CACHE_JOB: dict[str, Any] = {
    "running": False, "source": DEFAULT_SOURCE, "total": 0, "done": 0, "failed": 0,
    "cached": 0, "started": 0.0, "finished": 0.0, "message": "",
}
_CACHE_LOCK = threading.Lock()
_write_mounted_icon = _icon_common.write_mounted_icon


def _cache_snapshot() -> dict[str, Any]:
    with _CACHE_LOCK:
        return dict(_CACHE_JOB)


def _probe_writable(path: Path) -> bool:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return probe.is_dir() and os.access(probe, os.W_OK)
    except OSError:
        return False


def _atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    _backup.atomic_write(str(path), data, mode=mode)


@register
class DockerIconManager(Patch):
    meta = PatchMeta(
        id=PATCH_ID, group="docker", name="镜像与容器图标",
        desc="为本地镜像设图（容器与 Compose 自动复用），也支持单容器独立覆盖。",
        version="1.1.0", mode="inject", risk="low", needs_root=True,
        default_enabled=True, file_recovery_required=False,
        requires_paths=[str(DOCKER_SOCKET)],
        docs="镜像图标写入 dockermgr 目录；容器独立图标与兜底图通过只读挂载生效。",
    )

    _auto_thread: threading.Thread | None = None
    _auto_stop: threading.Event | None = None
    _auto_lock = threading.RLock()
    _probe_cooldown: dict[tuple[str, str], float] = {}

    def __init__(self) -> None:
        self._list_cache: tuple[float, list] | None = None
        self._list_lock = threading.Lock()
        self._lib_cache: tuple[tuple[str, str, str, str], IconLibrary] | None = None
        self._lib_lock = threading.Lock()

    _cache_dir = staticmethod(_icon_common.cache_dir)
    _local_dir = staticmethod(_icon_common.local_dir)
    _overlay_index_path = staticmethod(_icon_common.overlay_index_path)
    _container_image_key = staticmethod(_auto_detect.container_image_key)

    @staticmethod
    def _icons_dir() -> Path:
        return FNOS_ICONS_DIR

    @staticmethod
    def _docker() -> DockerClient:
        return DockerClient(str(DOCKER_SOCKET))

    @staticmethod
    def _store_dir() -> Path:
        return Path(_env.DATA_ROOT) / "docker-icons"

    def _stored_path(self, slug: str) -> Path:
        return self._store_dir() / f"{slug}.png"

    @staticmethod
    def _container_store_dir() -> Path:
        return Path(_env.DATA_ROOT) / "docker-container-icons"

    def _container_stored_path(self, stem: str) -> Path:
        return self._container_store_dir() / f"{stem}.png"

    @staticmethod
    def _container_static_path(stem: str) -> Path:
        return _docker_web.STATIC_DIR / "containers" / f"{stem}.png"

    @staticmethod
    def _fallback_store_dir() -> Path:
        return Path(_env.DATA_ROOT) / "docker-fallback-icons"

    def _fallback_stored_path(self, stem: str) -> Path:
        return self._fallback_store_dir() / f"{stem}.png"

    @staticmethod
    def _fallback_static_path(stem: str) -> Path:
        return _docker_web.STATIC_DIR / "images" / f"{stem}.png"

    @staticmethod
    def _state_dict(field: str) -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get(field)
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _enabled() -> bool:
        return bool(_store.patch_state(PATCH_ID).get("enabled"))

    @staticmethod
    def _auto_detect_enabled() -> bool:
        val = _store.CONFIG.get("docker_auto_detect_icons", True)
        return True if val is None else bool(val)

    @staticmethod
    def _index_auto_update_enabled() -> bool:
        val = _store.CONFIG.get("icon_index_auto_update", True)
        return True if val is None else bool(val)

    @classmethod
    def _auto_skipped_slugs(cls) -> dict[str, Any]:
        return cls._state_dict("auto_skipped_slugs")

    @staticmethod
    def _mark_auto_skipped_slug(slug: str, skipped: bool) -> None:
        _store.update_patch_mapping(PATCH_ID, "auto_skipped_slugs", slug, int(time.time()) if skipped else None)

    @classmethod
    def _auto_skipped_containers(cls) -> dict[str, Any]:
        return cls._state_dict("auto_skipped_containers")

    @staticmethod
    def _mark_auto_skipped_container(container: str, skipped: bool) -> None:
        _store.update_patch_mapping(PATCH_ID, "auto_skipped_containers", container, int(time.time()) if skipped else None)

    @classmethod
    def _assignments(cls) -> dict[str, Any]:
        return cls._state_dict("assignments")

    @staticmethod
    def _save_assignment(slug: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "assignments", slug, entry)

    @classmethod
    def _container_assignments(cls) -> dict[str, Any]:
        return cls._state_dict("container_assignments")

    @staticmethod
    def _save_container_assignment(name: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "container_assignments", name, entry)

    @classmethod
    def _fallback_assignments(cls) -> dict[str, Any]:
        return cls._state_dict("fallback_image_assignments")

    @staticmethod
    def _save_fallback_assignment(stem: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "fallback_image_assignments", stem, entry)

    def _local_count(self) -> int:
        try:
            d = self._local_dir()
            return sum(1 for f in d.glob("*.png") if f.is_file()) if d.is_dir() else 0
        except OSError:
            return 0

    def _cached_count(self, source: str = "") -> int:
        try:
            d = self._cache_dir()
            return sum(1 for _ in d.glob(f"{source}__*.png" if source else "*.png")) if d.is_dir() else 0
        except OSError:
            return 0

    def _library(self, ctx: PatchContext | None = None) -> IconLibrary:
        proxy = _icon_common.outbound_proxy_url(ctx.settings.get("tmdb_proxy_url") if ctx else None)
        cache_dir, local_dir, overlay = self._cache_dir(), self._local_dir(), self._overlay_index_path()
        key = (str(cache_dir), str(local_dir), str(overlay), proxy)
        with self._lib_lock:
            if self._lib_cache and self._lib_cache[0] == key:
                return self._lib_cache[1]
            lib = IconLibrary(cache_dir, LIBRARY_INDEX, proxy_url=proxy, local_dir=local_dir, overlay_index_path=overlay)
            self._lib_cache = (key, lib)
            return lib

    def _known_slugs(self) -> set[str]:
        slugs: set[str] = set()
        for img in self._docker().list_images():
            if img.get("slug"):
                slugs.add(str(img["slug"]))
            slugs.update(str(s) for s in (img.get("slugs") or []) if s)
        slugs.update(c.slug for c in self._containers(refresh=True))
        slugs.discard("")
        return slugs

    def _icon_state(self, slug: str, entry: dict[str, Any]) -> dict[str, Any]:
        target = self._icons_dir() / f"{slug}.png" if slug else None
        exists = bool(target and target.exists())
        overridden = False
        if entry and target is not None:
            try:
                current = _sha256(target.read_bytes()) if target.is_file() else ""
            except OSError:
                current = ""
            overridden = current != entry.get("sha256")
        return {"assigned": bool(entry), "overridden": overridden, "source": entry.get("source", ""),
                "name": entry.get("name", ""), "file": entry.get("file", ""), "at": entry.get("at", 0),
                "exists": exists, "external": bool(exists and not entry)}

    def _containers(self, *, refresh: bool = False) -> list:
        now = time.time()
        if not refresh:
            with self._list_lock:
                if self._list_cache and now - self._list_cache[0] < LIST_CACHE_TTL:
                    return list(self._list_cache[1])
        items = self._docker().list_containers()
        with self._list_lock:
            self._list_cache = (now, items)
        return items

    def _sync_static_copies(self) -> None:
        for entry in self._container_assignments().values():
            if isinstance(entry, dict) and (stem := str(entry.get("stem") or "")):
                _icon_common.sync_static_copy(self._container_stored_path(stem), self._container_static_path(stem))
        for stem, entry in self._fallback_assignments().items():
            if isinstance(entry, dict):
                _icon_common.sync_static_copy(self._fallback_stored_path(stem), self._fallback_static_path(stem))

    def _known_fallback_images(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for img in self._docker().list_images():
            if str(img.get("slug") or "") or any(img.get("slugs") or []):
                continue
            raw_id = str(img.get("id") or "").replace(":", "_")
            if not (stem := safe_icon_stem(f"img_{raw_id}") if raw_id else ""):
                continue
            tag = img.get("primary_tag") or (img.get("tags") or [""])[0] or img.get("id") or "<none>:<none>"
            out[stem] = {"stem": stem, "image": tag, "keys": [k for k in {tag, str(img.get("id") or ""), "<none>", "<none>:<none>"} if k], "id": img.get("id", "")}
        return out

    def check(self, ctx: PatchContext) -> PatchStatus:
        if not DOCKER_SOCKET.exists():
            return PatchStatus(available=False, message="未找到 Docker socket，本机可能没有安装 Docker")
        icons_dir = self._icons_dir()
        try:
            images = [i for i in self._docker().list_images() if i.get("slug")]
            containers = self._containers()
        except DockerUnavailable as exc:
            return PatchStatus(available=False, message=f"Docker 服务不可用：{exc}")
        assignments, container_assignments = self._assignments(), self._container_assignments()
        overridden = [s for s, e in assignments.items() if self._icon_state(s, e if isinstance(e, dict) else {})["overridden"]]
        writable, enabled = _probe_writable(icons_dir), self._enabled()
        note = "" if writable else "图标目录不可写，请检查权限"
        if writable and overridden:
            note = f"{len(overridden)} 个图标已被系统覆盖，可重新应用"
        cur_slugs = {i["slug"] for i in images}
        cur_cnames = {c.name for c in containers if getattr(c, "name", "")}
        active_assigned = sum(1 for s in assignments if s in cur_slugs)
        active_c = sum(1 for c in container_assignments if c in cur_cnames)
        summary = f"{len(images)} 个镜像（已换 {active_assigned}）· {len(containers)} 个容器"
        if active_c:
            summary += f"（独立 {active_c}）"
        return PatchStatus(
            available=True, enabled=enabled, healthy=None if writable else False, message=note or summary,
            details={"images": len(images), "containers": len(containers), "assigned": len(assignments),
                     "container_customized_count": len(container_assignments), "fallback_assigned": len(self._fallback_assignments()),
                     "docker_web_mounted": _docker_web.is_mounted(), "overridden": len(overridden),
                     "cached_icons": self._cached_count(), "icons_dir": str(icons_dir),
                     "icons_dir_exists": icons_dir.exists(), "writable": writable,
                     "auto_detect_enabled": self._auto_detect_enabled(), "support_level": "supported"},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        actions, warnings, icons_dir = [], [], self._icons_dir()
        if ctx.dry_run:
            actions.append(f"图标目录已存在 {icons_dir}" if icons_dir.exists() else f"将创建图标目录 {icons_dir}")
            actions.append("将开启 Docker 图标功能入口")
            return ApplyResult(ok=True, message="预演：Docker 图标功能可开启", actions=actions)
        try:
            if not icons_dir.exists():
                icons_dir.mkdir(parents=True, exist_ok=True)
                actions.append(f"创建图标目录 {icons_dir}")
            else:
                actions.append(f"图标目录已存在 {icons_dir}")
        except OSError as exc:
            return ApplyResult(ok=False, message=f"无法创建图标目录：{exc}")
        try:
            self._cache_dir().mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            warnings.append(f"图标缓存目录不可写：{exc}")
        try:
            actions.append(f"已识别 {len(self._containers(refresh=True))} 个容器")
        except DockerUnavailable as exc:
            warnings.append(f"暂时读不到容器清单：{exc}")
        self._sync_static_copies()
        if warning := self._sync_web_mount(docker_enabled=True):
            warnings.append(warning)
        return ApplyResult(ok=True, message="Docker 镜像与容器图标功能已开启", actions=actions, warnings=warnings)

    def revert(self, ctx: PatchContext) -> ApplyResult:
        assigned = len(self._assignments()) + len(self._container_assignments())
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将关闭入口，已设置的图标保留",
                               actions=["将关闭 Docker 镜像与容器图标功能入口"])
        _store.set_patch_state(PATCH_ID, enabled=False)
        self._stop_auto_watcher(join=False)
        warning = self._sync_web_mount()
        return ApplyResult(
            ok=True,
            message=(f"已关闭入口；{assigned} 个自定义图标予以保留，如需还原请在面板里执行「还原」" if assigned else "已关闭入口"),
            warnings=[warning] if warning else [],
        )

    @staticmethod
    def _sync_web_mount(*, required: bool = False, startup: bool = False, docker_enabled: bool | None = None) -> str:
        if docker_enabled is not None:
            mapping, needed = _web_map.build_map(docker_enabled=docker_enabled)
            result = _docker_web.sync_docker_web_mount(mapping=mapping, needed=needed)
        else:
            result = (_docker_web.refresh_on_start if startup else _docker_web.sync_docker_web_mount)(map_provider=_web_map.build_map)
        if isinstance(result, dict) and result.get("ok") is False:
            msg = f"同步 Docker 页面挂载失败：{result.get('message', '未知错误')}"
            if required:
                raise OSError(msg)
            LOG.warning("%s", msg)
            return msg
        return ""

    def on_start(self, ctx: PatchContext) -> None:
        if workers.is_host() and self._enabled():
            self._sync_static_copies()
            self._sync_web_mount(startup=True)
        self.reconcile_worker(ctx)

    def reconcile_worker(self, ctx: PatchContext) -> None:
        if workers.is_host() and self._enabled() and self._auto_detect_enabled():
            self._start_auto_watcher()
        elif stop := DockerIconManager._auto_stop:
            stop.set()

    def on_stop(self, ctx: PatchContext) -> None:
        self._stop_auto_watcher()

    def _start_auto_watcher(self) -> None:
        if not workers.is_host() or not self._enabled() or not DOCKER_SOCKET.exists():
            return
        cls = DockerIconManager
        with cls._auto_lock:
            cur_stop = getattr(cls, "_auto_stop", None)
            if cls._auto_thread and cls._auto_thread.is_alive():
                if cur_stop is not None and not workers.active(PATCH_ID, cur_stop):
                    cur_stop.set()
                return
            gen = int(getattr(cls, "_auto_gen", 0)) + 1
            cls._auto_gen = gen
            cls._auto_stop = stop = workers.Run(PATCH_ID)
            t = threading.Thread(target=self._auto_watch_loop, args=(stop, gen), daemon=True, name="fntools-docker-icon-watch")
            cls._auto_thread = t
            t.start()

    def _stop_auto_watcher(self, *, join: bool = True) -> None:
        cls = DockerIconManager
        with cls._auto_lock:
            stop, thread = cls._auto_stop, cls._auto_thread
            if stop is not None:
                stop.set()
            cls._auto_gen = int(getattr(cls, "_auto_gen", 0)) + 1
        if join and thread and thread is not threading.current_thread():
            thread.join(timeout=3.0)

    def _maybe_auto_refresh_index(self) -> None:
        _auto_detect.maybe_auto_refresh_index(self, PATCH_ID)

    def _auto_watch_loop(self, stop: threading.Event, gen: int = 0) -> None:
        _auto_detect.auto_watch_loop(self, PATCH_ID, stop, gen)

    @operation_locked
    def _migrate_exclusive_auto_to_container(self, slug: str, entry: dict[str, Any], containers: list[Any], **kwargs) -> bool:
        return _auto_detect.migrate_exclusive_auto_to_container(self, slug, entry, containers, **kwargs)

    @operation_locked
    def _commit_auto_icon(self, **kwargs) -> tuple[bool, str]:
        return _auto_detect.commit_auto_icon(self, cls=DockerIconManager, **kwargs)

    def _auto_detect_container(self, c: Any, **kwargs) -> dict[str, Any]:
        return _auto_detect.auto_detect_container(self, DockerIconManager, c, **kwargs)

    def auto_detect_once(self, **kwargs) -> dict[str, Any]:
        return _auto_detect.auto_detect_once(self, DockerIconManager, **kwargs)

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        icons_dir = self._icons_dir()
        if not icons_dir.exists():
            return False, "图标目录不存在"
        try:
            probe = icons_dir / ".fntools-write-probe"
            probe.write_bytes(b"")
            probe.unlink(missing_ok=True)
        except OSError as exc:
            return False, f"图标目录不可写：{exc}"
        return True, ""

    @operation_locked
    def on_rollback(self, ctx: PatchContext) -> None:
        if ctx.backup is not None and ctx.backup.record.items:
            bid, paths, changed = ctx.backup.record.backup_id, {item.path for item in ctx.backup.record.items}, False
            for slug, entry in list(self._assignments().items()):
                if not isinstance(entry, dict):
                    continue
                entry_bid = entry.get("backup_id")
                if entry_bid == bid or (not entry_bid and str(self._icons_dir() / f"{slug}.png") in paths):
                    self._save_assignment(slug, None)
                    self._drop_stored(slug)
                    self._mark_auto_skipped_slug(slug, True)
                    changed = True
            if changed:
                self._sync_web_mount()
            return
        for slug, entry in list(self._assignments().items()):
            bid = entry.get("backup_id") if isinstance(entry, dict) else None
            rec = _backup.find_record(bid) if bid else None
            if rec is None or rec.reverted:
                self._save_assignment(slug, None)
                self._drop_stored(slug)
        for cname, entry in list(self._container_assignments().items()):
            if stem := (entry.get("stem") if isinstance(entry, dict) else ""):
                self._container_stored_path(stem).unlink(missing_ok=True)
                self._container_static_path(stem).unlink(missing_ok=True)
            self._save_container_assignment(cname, None)
        for stem in list(self._fallback_assignments()):
            self._fallback_stored_path(stem).unlink(missing_ok=True)
            self._fallback_static_path(stem).unlink(missing_ok=True)
            self._save_fallback_assignment(stem, None)
        self._sync_web_mount()

    @operation_locked
    def _write_icon(self, slug: str, data: bytes, *, container: str, source: str, name: str) -> dict[str, Any]:
        _icon_common.validate_png_icon(data, max_bytes=MAX_ICON_BYTES)
        raw = str(slug or "")
        if not raw or "/" in raw or "\\" in raw or ".." in raw:
            raise ValueError("图标文件名不合法")
        if not (stem := safe_icon_stem(raw)):
            raise ValueError("无法为该容器推导出合法的图标文件名")
        icons_dir = self._icons_dir()
        icons_dir.mkdir(parents=True, exist_ok=True)
        target = icons_dir / f"{stem}.png"
        if target.is_symlink():
            raise ValueError("目标图标文件是符号链接，出于安全考虑已拒绝覆盖")
        existed_before, previous = target.exists(), self._assignments().get(stem) or {}
        mgr = _backup.BackupManager(PATCH_ID, reason=f"设置 Docker 图标：{container} -> {stem}.png")
        mgr.track(target)
        digest = _sha256(data)
        try:
            _atomic_write(target, data, mode=(target.stat().st_mode & 0o777) if existed_before else 0o644)
            if _sha256(target.read_bytes()) != digest:
                raise RuntimeError("写入后校验不一致")
            mgr.commit()
        except BaseException:
            try:
                mgr.rollback(force=True)
            except Exception:  # noqa: BLE001
                LOG.exception("图标写入失败后回滚也失败：%s", target)
            raise
        recovery = _icon_recovery.finish_write(PATCH_ID, target, previous, mgr)
        try:
            self._store_dir().mkdir(parents=True, exist_ok=True)
            _atomic_write(self._stored_path(stem), data, mode=0o644)
        except OSError as exc:
            LOG.warning("保存容器图标副本失败 %s：%s", stem, exc)
        entry = {"container": container, "source": source, "name": name, "file": target.name, "sha256": digest,
                 "at": int(time.time()), "existed_before": recovery.items[0].existed, "backup_id": recovery.backup_id}
        self._save_assignment(stem, entry)
        if not str(source or "").startswith("auto-"):
            self._mark_auto_skipped_slug(stem, False)
        if _store.patch_state("compose-icons").get("enabled"):
            self._sync_web_mount()
        return entry

    @operation_locked
    def _restore_slugs(self, slugs: list[str], *, mark_skipped: bool = True) -> dict[str, Any]:
        assignments, results, done = self._assignments(), [], []
        for slug in slugs:
            entry = assignments.get(slug)
            if not entry:
                results.append({"slug": slug, "status": "skipped", "message": "没有该图标的记录"})
                continue
            if safe_icon_stem(slug) != slug or entry.get("file", f"{slug}.png") != f"{slug}.png":
                results.append({"slug": slug, "status": "failed", "message": "图标记录路径不合法"})
                continue
            target = self._icons_dir() / f"{slug}.png"
            if target.is_symlink():
                results.append({"slug": slug, "status": "skipped", "message": "目标为符号链接，未修改"})
                continue
            if (record := _icon_recovery.normalize(PATCH_ID, target, entry)) is not None:
                if record.backup_id != entry.get("backup_id"):
                    entry = {**entry, "backup_id": record.backup_id, "existed_before": record.items[0].existed}
                    self._save_assignment(slug, entry)
                res = _backup.BackupManager.for_record(record).rollback(force=False)
                if res.get("errors"):
                    results.append({"slug": slug, "status": "failed", "message": "; ".join(str(e) for e in res["errors"])})
                elif res.get("skipped"):
                    results.append({"slug": slug, "status": "skipped", "message": "文件已被外部修改，未覆盖"})
                else:
                    results.append({"slug": slug, "status": "restored", "message": "已还原"})
                    done.append(slug)
                continue
            if entry.get("existed_before") is not False:
                results.append({"slug": slug, "status": "skipped", "message": "原图恢复点缺失，已保留当前图标"})
                continue
            try:
                if not target.exists():
                    results.append({"slug": slug, "status": "missing", "message": "文件已不存在"})
                    done.append(slug)
                elif _sha256(target.read_bytes()) == entry.get("sha256"):
                    target.unlink()
                    results.append({"slug": slug, "status": "removed", "message": "已删除自定义图标"})
                    done.append(slug)
                else:
                    results.append({"slug": slug, "status": "skipped", "message": "文件已被外部修改，未删除"})
            except OSError as exc:
                results.append({"slug": slug, "status": "failed", "message": str(exc)})
        for slug in done:
            prev_entry = assignments.get(slug)
            if mark_skipped:
                self._mark_auto_skipped_slug(slug, True)
                if isinstance(prev_entry, dict) and prev_entry.get("container"):
                    self._mark_auto_skipped_container(str(prev_entry["container"]), True)
            self._save_assignment(slug, None)
            self._drop_stored(slug)
        if done and _store.patch_state("compose-icons").get("enabled"):
            self._sync_web_mount()
        return {"results": results, "restored": len(done)}

    def _drop_stored(self, slug: str) -> None:
        try:
            self._stored_path(slug).unlink(missing_ok=True)
        except OSError:
            pass

    def _stored_data(self, slug: str, entry: dict[str, Any]) -> bytes | None:
        data = read_validated_png(self._stored_path(slug), max_bytes=MAX_ICON_BYTES)
        if data is not None and _sha256(data) == entry.get("sha256"):
            return data
        source, name, lib = str(entry.get("source") or ""), str(entry.get("name") or ""), self._library()
        if source in lib.sources() and name:
            try:
                return lib.read_cached_bytes(source, name)
            except (IconLibraryError, OSError) as exc:
                LOG.info("重新应用时取图标失败 %s/%s：%s", source, name, exc)
        return None

    @operation_locked
    def _reapply_slugs(self, slugs: list[str]) -> dict[str, Any]:
        assignments, known, results, done = self._assignments(), self._known_slugs(), [], 0
        for slug in slugs:
            entry = assignments.get(slug)
            if not isinstance(entry, dict) or not entry:
                results.append({"slug": slug, "status": "skipped", "message": "没有该图标的记录"})
            elif not self._icon_state(slug, entry)["overridden"]:
                results.append({"slug": slug, "status": "skipped", "message": "图标未被覆盖，无需重新应用"})
            elif slug not in known:
                results.append({"slug": slug, "status": "failed", "message": "本机已没有使用该文件名的镜像或容器"})
            elif (data := self._stored_data(slug, entry)) is None:
                results.append({"slug": slug, "status": "failed", "message": "没有可用的图标副本，请重新选择图标"})
            else:
                try:
                    self._write_icon(slug, data, container=str(entry.get("container") or slug),
                                     source=str(entry.get("source") or "upload"), name=str(entry.get("name") or slug))
                    results.append({"slug": slug, "status": "reapplied", "message": "已重新应用"})
                    done += 1
                except (ValueError, OSError, RuntimeError) as exc:
                    results.append({"slug": slug, "status": "failed", "message": str(exc)})
        return {"results": results, "reapplied": done}

    @operation_locked
    def _forget_slug(self, slug: str) -> dict[str, Any]:
        entry = self._assignments().get(slug)
        if not entry:
            return {"slug": slug, "status": "skipped", "message": "没有该图标的记录"}
        retired = _icon_recovery.discard(PATCH_ID, self._icons_dir() / f"{slug}.png", entry if isinstance(entry, dict) else {})
        self._save_assignment(slug, None)
        self._drop_stored(slug)
        if _store.patch_state("compose-icons").get("enabled"):
            self._sync_web_mount()
        return {"slug": slug, "status": "forgotten", "retired_backups": retired, "message": "已放弃记录，当前图标文件保持不变"}

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        route = (path or "/").split("?")[0].rstrip("/") or "/"
        try:
            if (method == "POST" and route in {
                "/assign", "/upload", "/from-url", "/reapply", "/restore", "/cache-all",
                "/container-assign", "/container-upload", "/container-from-url", "/container-restore", "/auto-detect",
            } and not self._enabled()):
                return 409, {"error": "「镜像与容器图标」功能未开启，请先开启后再操作"}
            routes = {
                ("GET", "/status"): self._api_status,
                ("GET", "/containers"): lambda: self._api_containers(str(body.get("filter") or "")),
                ("GET", "/images"): lambda: self._api_images(str(body.get("filter") or "")),
                ("GET", "/library"): lambda: self._api_library(body),
                ("GET", "/recommend"): lambda: self._api_recommend(body),
                ("GET", "/used-icons"): self._api_used_icons,
                ("GET", "/cache-status"): lambda: (200, self.cache_status()),
                ("POST", "/cache-all"): lambda: (200, self.start_cache_all(str(body.get("source") or DEFAULT_SOURCE))),
                ("POST", "/assign"): lambda: self._api_assign(body),
                ("POST", "/upload"): lambda: self._api_upload(body),
                ("POST", "/from-url"): lambda: self._api_from_url(body),
                ("POST", "/container-assign"): lambda: self._api_container_assign(body),
                ("POST", "/container-upload"): lambda: self._api_container_upload(body),
                ("POST", "/container-from-url"): lambda: self._api_container_from_url(body),
                ("POST", "/container-restore"): lambda: self._api_container_restore(body),
                ("POST", "/probe"): lambda: self._api_probe(body),
                ("POST", "/auto-detect"): lambda: self._api_auto_detect(body),
                ("POST", "/refresh-index"): self._api_refresh_index,
                ("POST", "/auto-plan"): lambda: self._api_auto_plan(body),
                ("POST", "/restore"): lambda: self._api_restore(body),
                ("POST", "/reapply"): lambda: self._api_reapply(body),
                ("POST", "/forget"): lambda: self._api_forget(body),
            }
            handler = routes.get((method, route))
            return handler() if handler else None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except IconLibraryError as exc:
            return 502, {"error": str(exc)}
        except DockerUnavailable as exc:
            return 503, {"error": f"Docker 不可用：{exc}"}
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Docker 图标接口失败：%s", route)
            return 500, {"error": f"操作失败：{exc}"}

    def _api_status(self) -> tuple[int, Any]:
        icons_dir, lib = self._icons_dir(), self._library()
        return 200, {
            "icons_dir": str(icons_dir), "icons_dir_exists": icons_dir.exists(),
            "writable": _probe_writable(icons_dir), "docker_socket": str(DOCKER_SOCKET),
            "docker_available": DOCKER_SOCKET.exists(), "icon_url_prefix": "/docker/images/",
            "assigned": len(self._assignments()), "cached_icons": self._cached_count(),
            "auto_detect_enabled": self._auto_detect_enabled(),
            "auto_watcher_running": bool(DockerIconManager._auto_thread and DockerIconManager._auto_thread.is_alive()),
            "index_auto_update": self._index_auto_update_enabled(), "index_updated_at": lib.index_updated_at(),
            "library": {s: len(lib.names(s)) for s in ("dash", "hd", "selfhst", "local")} | {"aliases": len(lib.index().get("aliases") or {})},
        }

    def _api_containers(self, flt: str = "") -> tuple[int, Any]:
        containers, assignments, container_assignments = self._containers(refresh=True), self._assignments(), self._container_assignments()
        needle, out, customized_total = flt.strip().lower(), [], 0
        for c in containers:
            c_entry = container_assignments.get(c.name)
            custom = isinstance(c_entry, dict) and bool(c_entry)
            customized_total += int(custom)
            if needle and needle not in c.name.lower() and needle not in c.image.lower():
                continue
            img_entry = assignments.get(c.slug)
            img_state = self._icon_state(c.slug, img_entry if isinstance(img_entry, dict) else {})
            out.append({
                "id": c.short_id, "name": c.name, "image": c.image, "slug": c.slug, "state": c.state,
                "status": c.status, "custom": custom,
                "icon": ({k: c_entry.get(k, 0 if k == "at" else "") for k in ("source", "name", "stem", "at")} if custom else None),
                "image_icon": ({k: img_entry.get(k, 0 if k == "at" else "") for k in ("source", "name", "at")} if isinstance(img_entry, dict) and img_entry else None),
                "image_external": bool(img_state.get("external")),
            })
        return 200, {"containers": out, "total": len(containers), "customized": customized_total}

    def _fallback_icon_state(self, stem: str, entry: dict[str, Any]) -> dict[str, Any]:
        exists = bool(entry) and (self._fallback_static_path(stem).is_file() or self._fallback_stored_path(stem).is_file())
        return {"assigned": bool(entry), "overridden": False, "source": entry.get("source", ""),
                "name": entry.get("name", ""), "file": f"{stem}.png" if entry else "",
                "at": entry.get("at", 0), "exists": exists, "external": False, "fallback": True, "stem": stem}

    def _api_images(self, flt: str = "") -> tuple[int, Any]:
        images = self._docker().list_images()
        assignments, fallback_assignments, container_assignments = self._assignments(), self._fallback_assignments(), self._container_assignments()
        containers = self._containers()
        used_by: dict[str, list[str]] = {}
        for c in containers:
            if c.slug:
                used_by.setdefault(c.slug, []).append(c.name)
        needle, out, skipped = flt.strip().lower(), [], 0
        for img in images:
            all_slugs = [str(s) for s in (img.get("slugs") or []) if s]
            if (ps := str(img.get("slug") or "")) and ps not in all_slugs:
                all_slugs.insert(0, ps)
            if not all_slugs:
                raw_id = str(img.get("id") or "").replace(":", "_")
                if not (stem := safe_icon_stem(f"img_{raw_id}") if raw_id else ""):
                    skipped += 1
                    continue
                tag = img.get("primary_tag") or (img.get("tags") or [""])[0] or img.get("id") or "<none>:<none>"
                if needle and needle not in tag.lower() and needle not in stem.lower():
                    continue
                entry = fallback_assignments.get(stem) or {}
                out.append({"id": img.get("id", ""), "slug": stem, "slugs": [], "fallback": True, "tag": tag,
                            "tags": img.get("tags") or [], "size": img.get("size", 0), "used_by": [],
                            "icon": self._fallback_icon_state(stem, entry if isinstance(entry, dict) else {})})
                continue
            slug = next((s for s in all_slugs if s in assignments), "") or next((s for s in all_slugs if used_by.get(s)), "") or all_slugs[0]
            img_used_by = list(dict.fromkeys(cn for s in all_slugs for cn in used_by.get(s, [])))
            tag = img.get("primary_tag") or (img.get("tags") or [""])[0]
            if needle and needle not in tag.lower() and not any(needle in s.lower() for s in all_slugs):
                continue
            out.append({"id": img.get("id", ""), "slug": slug, "slugs": all_slugs, "fallback": False, "tag": tag,
                        "tags": img.get("tags") or [], "size": img.get("size", 0), "used_by": img_used_by,
                        "icon": self._icon_state(slug, assignments.get(slug) or {})})
        out.sort(key=lambda i: (i["tag"] or "").lower())
        return 200, {"images": out, "total": len(out), "skipped": skipped,
                     "assigned": len(assignments) + len(fallback_assignments),
                     "containers_count": len(containers), "container_customized_count": len(container_assignments)}

    def _api_library(self, body: dict) -> tuple[int, Any]:
        lib = self._library()
        result = lib.search(query=str(body.get("q") or ""), source=str(body.get("source") or DEFAULT_SOURCE),
                            page=int(body.get("page") or 1), limit=int(body.get("limit") or 60))
        result["cache"] = {"cached": self._cached_count(DEFAULT_SOURCE), "total": len(lib.names(DEFAULT_SOURCE)), "dir": str(self._cache_dir())}
        return 200, result

    def _api_recommend(self, body: dict) -> tuple[int, Any]:
        hints = [h.strip() for h in str(body.get("q") or "").strip().replace("|", ",").replace("\n", ",").split(",") if h.strip()]
        try:
            limit = int(body.get("limit") or 6)
        except (TypeError, ValueError):
            limit = 6
        return 200, {"items": self._library().recommend(hints, source=str(body.get("source") or DEFAULT_SOURCE), limit=limit) if hints else []}

    def _api_used_icons(self) -> tuple[int, Any]:
        return 200, {"items": _icon_common.collect_used_icons(self)}

    def _decode_image_bytes(self, body: dict, *, fallback_name: str = "") -> tuple[bytes, str, str]:
        return _icon_common.resolve_icon_payload(body, library_fn=self._library, fallback_name=fallback_name)

    def _resolve_payload(self, body: dict) -> tuple[bytes, str, str, str, dict[str, Any] | None]:
        container, slug = str(body.get("container") or "").strip(), safe_icon_stem(str(body.get("slug") or ""))
        if not slug:
            matched = next((c for c in self._containers() if c.name == container), None)
            if matched is None:
                raise ValueError("请指定容器或图标文件名")
            slug, container = matched.slug, container or matched.name
        if not slug:
            raise ValueError("该容器无法推导出图标文件名")
        try:
            known = self._known_slugs()
        except DockerUnavailable as exc:
            raise DockerUnavailable(f"无法读取镜像清单，已拒绝写入：{exc}") from exc
        fallback_meta = None if slug in known else self._known_fallback_images().get(slug)
        if slug not in known and fallback_meta is None:
            raise ValueError(f"本机没有使用该图标文件名的镜像或容器：{slug}")
        container = container or slug
        data, _src, resolved_name = self._decode_image_bytes(body, fallback_name=container)
        return data, container, slug, resolved_name, fallback_meta

    @operation_locked
    def _write_fallback_image(self, meta: dict[str, Any], data: bytes, *, source: str, name: str) -> dict[str, Any]:
        _icon_common.validate_png_icon(data, max_bytes=MAX_ICON_BYTES)
        stem = meta["stem"]
        entry = {"stem": stem, "image": meta.get("image", ""), "keys": meta.get("keys") or [],
                 "source": source, "name": name, "sha256": _sha256(data), "at": int(time.time())}
        _write_mounted_icon(self._fallback_stored_path(stem), self._fallback_static_path(stem), data,
                            lambda state: self._save_fallback_assignment(stem, state), self._sync_web_mount,
                            self._fallback_assignments().get(stem), entry)
        return entry

    def _api_assign(self, body: dict) -> tuple[int, Any]:
        data, container, slug, name, fallback_meta = self._resolve_payload(body)
        default_src = "url" if body.get("url") else ("reuse" if body.get("reuse_source") else "upload")
        src = str(body.get("source") or default_src)
        if fallback_meta is not None:
            if not self._enabled():
                return 409, {"error": "「镜像与容器图标」功能未开启，请先开启后再操作"}
            entry = self._write_fallback_image(fallback_meta, data, source=src, name=name)
            return 200, {"ok": True, "slug": slug, "fallback": True, "file": f"{slug}.png",
                         "sha256": entry["sha256"], "message": "已应用兜底图标（刷新飞牛 Docker 本地镜像页面即可生效）"}
        if src.startswith("auto-") or body.get("auto_commit"):
            ok_c, target_or_reason = self._commit_auto_icon(
                container_name=container, slug=slug, native_slug=slug, exclusive_image=bool(slug and not container),
                data=data, source=src, allow_skipped=bool(body.get("allow_skipped")),
                container_id=str(body.get("container_id") or ""), image_id=str(body.get("image_id") or ""),
            )
            if not ok_c:
                return 200, {"ok": False, "skipped": True, "slug": slug, "message": target_or_reason}
            if target_or_reason == "container":
                centry = self._container_assignments().get(container) or {"stem": safe_icon_stem(container), "sha256": _sha256(data)}
                return 200, {"ok": True, "target": "container", "container": container, "slug": slug,
                             "file": f"{centry['stem']}.png", "sha256": centry["sha256"],
                             "message": "镜像已被多个容器共享，已改为应用容器独立图标"}
            entry = self._assignments().get(slug) or {"file": f"{slug}.png", "sha256": _sha256(data)}
        else:
            if not self._enabled():
                return 409, {"error": "「镜像与容器图标」功能未开启，请先开启后再操作"}
            entry = self._write_icon(slug, data, container=container, source=src, name=name)
        shared = [c.name for c in self._containers() if c.slug == slug and c.name != container]
        return 200, {
            "ok": True, "slug": slug, "file": entry["file"], "sha256": entry["sha256"],
            "container": container, "shared_with": shared,
            "message": ((f"已应用，{len(shared)} 个共享同一镜像的容器会一起变化。" if shared else "已应用。")
                        + "如飞牛 Docker 页面未变化，请强制刷新（Ctrl+F5）或等待约 1 小时浏览器缓存过期"),
        }

    def _api_upload(self, body: dict) -> tuple[int, Any]:
        if not (body.get("image_base64") or body.get("data_base64")):
            raise ValueError("缺少上传内容")
        return self._api_assign(body)

    def _api_from_url(self, body: dict) -> tuple[int, Any]:
        if not body.get("url"):
            raise ValueError("缺少图片直链")
        return self._api_assign(body)

    @operation_locked
    def _write_container_icon(self, container: str, data: bytes, *, source: str, name: str) -> dict[str, Any]:
        _icon_common.validate_png_icon(data, max_bytes=MAX_ICON_BYTES)
        stem = safe_icon_stem(container)
        if not stem or "/" in container or "\\" in container or ".." in container:
            raise ValueError("容器名不合法")
        entry = {"container": container, "stem": stem, "source": source, "name": name,
                 "sha256": _sha256(data), "at": int(time.time())}
        _write_mounted_icon(self._container_stored_path(stem), self._container_static_path(stem), data,
                            lambda state: self._save_container_assignment(container, state), self._sync_web_mount,
                            self._container_assignments().get(container), entry)
        if not str(source or "").startswith("auto-"):
            self._mark_auto_skipped_container(container, False)
        return entry

    def _resolve_container_name(self, body: dict) -> str:
        cname = str(body.get("container") or "").strip().lstrip("/")
        if not cname:
            raise ValueError("请指定容器名称")
        if cname not in {c.name for c in self._containers(refresh=True)}:
            raise ValueError(f"本机没有该容器：{cname}")
        return cname

    def _api_container_assign(self, body: dict) -> tuple[int, Any]:
        cname = self._resolve_container_name(body)
        data, src, icon_name = self._decode_image_bytes(body, fallback_name=cname)
        if src.startswith("auto-") or body.get("auto_commit"):
            matched = next((c for c in self._containers() if c.name == cname), None)
            ok_c, reason = self._commit_auto_icon(
                container_name=cname, slug=matched.slug if matched else "",
                native_slug=image_slug(matched.image) if matched else "", exclusive_image=False,
                data=data, source=src, allow_skipped=bool(body.get("allow_skipped")),
                container_id=str(body.get("container_id") or (matched.id if matched else "")),
                image_id=str(body.get("image_id") or (self._container_image_key(matched) if matched else "")),
                prefer_container=True,
            )
            if not ok_c:
                return 200, {"ok": False, "skipped": True, "container": cname, "message": reason}
            entry = self._container_assignments().get(cname) or {"stem": safe_icon_stem(cname), "sha256": _sha256(data)}
        else:
            if not self._enabled():
                return 409, {"error": "「镜像与容器图标」功能未开启，请先开启后再操作"}
            entry = self._write_container_icon(cname, data, source=src, name=icon_name)
        return 200, {"ok": True, "container": cname, "stem": entry["stem"], "sha256": entry["sha256"],
                     "message": "已设置容器独立图标（仅作用于该容器，不影响同镜像其他容器）"}

    def _api_container_upload(self, body: dict) -> tuple[int, Any]:
        if not (body.get("data_base64") or body.get("image_base64")):
            raise ValueError("缺少上传内容")
        return self._api_container_assign(body)

    def _api_container_from_url(self, body: dict) -> tuple[int, Any]:
        if not body.get("url"):
            raise ValueError("缺少图片直链")
        return self._api_container_assign(body)

    @operation_locked
    def _api_container_restore(self, body: dict) -> tuple[int, Any]:
        cname, assignments = str(body.get("container") or "").strip().lstrip("/"), self._container_assignments()
        names = [cname] if cname else (list(assignments) if body.get("all") else [])
        if not names:
            raise ValueError("请指定要恢复的容器，或显式传入 all")
        results, done = [], 0
        for name in names:
            entry = assignments.get(name)
            if not isinstance(entry, dict) or not entry:
                results.append({"container": name, "status": "skipped", "message": "该容器未设置独立图标"})
                continue
            if stem := str(entry.get("stem") or safe_icon_stem(name)):
                self._container_stored_path(stem).unlink(missing_ok=True)
                self._container_static_path(stem).unlink(missing_ok=True)
            self._mark_auto_skipped_container(name, True)
            self._save_container_assignment(name, None)
            results.append({"container": name, "status": "restored", "message": "已恢复继承镜像图标"})
            done += 1
        self._sync_web_mount()
        return 200, {"results": results, "restored": done}

    def _api_probe(self, body: dict) -> tuple[int, Any]:
        cname = str(body.get("container") or "").strip().lstrip("/")
        slug = safe_icon_stem(str(body.get("slug") or ""))
        project = str(body.get("compose_project") or body.get("project") or "").strip().lower()
        if not (cname or slug or project):
            raise ValueError("请指定要探测的容器、镜像或 Compose 项目")
        docker, containers = self._docker(), self._containers(refresh=True)
        matched = ([c for c in containers if c.name == cname] if cname
                   else [c for c in containers if c.slug == slug] if slug
                   else [c for c in containers if (c.compose_project or "").strip().lower() == project])
        matched.sort(key=lambda c: (0 if (c.state or "").lower() == "running" else 1, 0 if c.ports else 1, c.name.lower()))
        if not matched:
            return 200, {"candidates": [], "container": "", "message": "未找到关联的容器"}
        proxy, all_cands, seen_sha, used_container = _icon_common.outbound_proxy_url(), [], set(), matched[0].name
        for c in matched[:3]:
            found = _probe.probe_container_icons(c, docker, proxy_url=proxy, png_only=False, max_candidates=6)
            if found and not all_cands:
                used_container = c.name
            for cand in found:
                if cand.sha256 not in seen_sha:
                    seen_sha.add(cand.sha256)
                    all_cands.append(cand)
            if len(all_cands) >= 6:
                break
        all_cands.sort(key=lambda x: x.score, reverse=True)
        previews = [c.to_preview_dict() for c in all_cands[:6]]
        return 200, {"container": used_container, "candidates": previews, "count": len(previews),
                     "message": f"从 {used_container} 探测到 {len(previews)} 个图标" if previews else "未探测到可用的网页图标或 LABEL 图标"}

    def _api_auto_detect(self, body: dict) -> tuple[int, Any]:
        return 200, self.auto_detect_once(
            force=bool(body.get("force", True)), allow_skipped=bool(body.get("allow_skipped", False)),
            include_convertible=bool(body.get("include_convertible", False)),
        )

    def _api_refresh_index(self) -> tuple[int, Any]:
        res = self._library().refresh_index(self._overlay_index_path())
        _store.set_patch_state(PATCH_ID, index_last_checked=int(time.time()))
        return 200, res

    def _api_auto_plan(self, body: dict) -> tuple[int, Any]:
        lib, images, assignments = self._library(), self._docker().list_images(), self._assignments()
        only_missing = bool(body.get("only_missing", True))
        sources_order = [s for s in (DEFAULT_SOURCE, "selfhst", "dash") if s in lib.sources()]
        plan = []
        for img in images:
            all_slugs = [str(s) for s in (img.get("slugs") or []) if s]
            slug = img.get("slug") or (all_slugs[0] if all_slugs else "")
            if not slug or (only_missing and any(s in assignments for s in (all_slugs or [slug]))):
                continue
            tag = img.get("primary_tag") or ""
            repo = tag.split(":")[0] if tag else slug
            hints = [h for h in (repo.split("/")[-1], slug, repo) if h]
            match = next((m for src in sources_order if (m := lib.auto_match(hints, source=src)) is not None), None)
            plan.append({"slug": slug, "image": tag or slug,
                         "match": ({"source": match[0], "name": match[1], "label": lib.label_of(match[0], match[1])} if match else None)})
        return 200, {"plan": plan, "matched": sum(1 for p in plan if p["match"])}

    @operation_locked
    def _api_restore(self, body: dict) -> tuple[int, Any]:
        if slug := safe_icon_stem(str(body.get("slug") or "")):
            if slug in self._fallback_assignments() and slug not in self._assignments():
                self._fallback_stored_path(slug).unlink(missing_ok=True)
                self._fallback_static_path(slug).unlink(missing_ok=True)
                self._save_fallback_assignment(slug, None)
                self._mark_auto_skipped_slug(slug, True)
                self._sync_web_mount()
                return 200, {"results": [{"slug": slug, "status": "removed", "message": "已还原"}], "restored": 1}
            return 200, self._restore_slugs([slug])
        if not body.get("all"):
            raise ValueError("请指定要还原的图标，或显式传入 all")
        slugs, fb_slugs = list(self._assignments().keys()), list(self._fallback_assignments().keys())
        res = self._restore_slugs(slugs) if slugs else {"results": [], "restored": 0}
        if fb_slugs:
            for fb in fb_slugs:
                self._fallback_stored_path(fb).unlink(missing_ok=True)
                self._fallback_static_path(fb).unlink(missing_ok=True)
                self._save_fallback_assignment(fb, None)
                res["results"].append({"slug": fb, "status": "removed", "message": "已还原"})
                res["restored"] += 1
            self._sync_web_mount()
        return 200, res

    def _api_reapply(self, body: dict) -> tuple[int, Any]:
        if slug := safe_icon_stem(str(body.get("slug") or "")):
            return 200, self._reapply_slugs([slug])
        if not body.get("all"):
            raise ValueError("请指定要重新应用的图标，或显式传入 all")
        slugs = [s for s, e in self._assignments().items() if isinstance(e, dict) and self._icon_state(s, e)["overridden"]]
        return 200, self._reapply_slugs(slugs) if slugs else {"results": [], "reapplied": 0}

    def _api_forget(self, body: dict) -> tuple[int, Any]:
        raw = str(body.get("slug") or "")
        slug = safe_icon_stem(raw)
        if not slug or slug != raw.strip():
            raise ValueError("请指定要放弃记录的图标")
        return 200, self._forget_slug(slug)

    def icon_bytes(self, source: str, name: str, *, cache_only: bool = False) -> bytes | None:
        if source in ("docker", "upload", "url", "reuse", "container", "image-fallback") or str(source or "").startswith("auto-"):
            raw = str(name or "").strip()
            if not raw or "/" in raw or "\\" in raw or ".." in raw or not (stem := safe_icon_stem(raw)):
                return None
            candidates = (
                ((self._container_static_path(stem), _docker_web.STATIC_DIR / "containers"), (self._container_stored_path(stem), self._container_store_dir()))
                if source == "container" else
                ((self._fallback_static_path(stem), _docker_web.STATIC_DIR / "images"), (self._fallback_stored_path(stem), self._fallback_store_dir()))
                if source == "image-fallback" else
                ((self._icons_dir() / f"{stem}.png", self._icons_dir()), (self._stored_path(stem), self._store_dir()))
            )
            for candidate, root in candidates:
                if data := read_validated_png(candidate, roots=[root], max_bytes=MAX_ICON_BYTES):
                    return data
            return None
        try:
            lib = self._library()
            if source != "local" and source not in lib.sources():
                return None
            return lib.read_cached_bytes(source, name, allow_download=not cache_only)
        except (IconLibraryError, OSError) as exc:
            LOG.info("缩略图不可用 %s/%s：%s", source, name, exc)
            return None

    def cache_status(self) -> dict[str, Any]:
        lib, job = self._library(), _cache_snapshot()
        totals = {src: len(lib.names(src)) for src in lib.sources()}
        cached = {src: self._cached_count(src) for src in lib.sources()}
        local_count = len(lib.names("local"))
        job.update({
            "library": totals, "cached_by_source": cached, "cached_total": sum(cached.values()) + local_count,
            "local_count": local_count, "local_dir": str(self._local_dir()), "cache_dir": str(self._cache_dir()),
            "default_source": DEFAULT_SOURCE, "index_updated_at": lib.index_updated_at(),
            "index_auto_update": self._index_auto_update_enabled(), "index_total": sum(totals.values()),
        })
        elapsed = (time.time() - job["started"]) if (job["running"] and job["started"]) else ((job["finished"] - job["started"]) if (job["finished"] and job["started"]) else 0.0)
        job["elapsed"] = round(elapsed, 1)
        return job

    @operation_locked
    def start_cache_all(self, source: str = DEFAULT_SOURCE) -> dict[str, Any]:
        stop = workers.Run(PATCH_ID)
        if not workers.active(PATCH_ID, stop):
            return self.cache_status()
        src = source if source in self._library().sources() else DEFAULT_SOURCE
        with _CACHE_LOCK:
            already_running = bool(_CACHE_JOB["running"])
            if not already_running:
                _CACHE_JOB.update({"running": True, "source": src, "total": len(self._library().names(src)),
                                   "done": 0, "failed": 0, "started": time.time(), "finished": 0.0, "message": ""})
        if not already_running:
            threading.Thread(target=self._cache_worker, args=(src, stop), daemon=True).start()
        return self.cache_status()

    def _cache_worker(self, source: str, stop: workers.Run) -> None:
        _auto_detect.run_cache_worker(self, source, stop, _CACHE_JOB, _CACHE_LOCK)
