"""Docker 图标：给飞牛 Docker 界面里的容器换自定义图标。

背景（真机验证结论，fnOS 1.2.0701）：
  * 飞牛 Docker 界面按「镜像 slug」请求容器图标 `/docker/images/<slug>.png`；
  * nginx 的 `location /docker/images` 通过 alias 指向
    `/usr/trim/var/dockermgr/resources/images/`；
  * 因此**只要把 PNG 写到那个目录**，刷新 Docker 页面即可看到新图标，
    不需要重启任何服务、不改数据库、不碰 www 资源。

本补丁因此只做三件事：读容器清单、把选中的 PNG 原子写进图标目录、记录恢复点
以便随时还原。图标本体不随安装包分发（包里只有名称索引），选中时按需下载并
缓存到数据目录。

注意：图标是**用户数据**，不是补丁注入物。关闭本功能不会删除已设置的图标；
还原请在面板里显式执行「还原」。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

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
from core.fs import read_regular_nofollow, sha256_bytes as _sha256
from core.locking import operation_locked
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._icons import auto_detect as _auto_detect
from patches._icons import common as _icon_common
from patches._icons import web_map as _web_map  # noqa: F401 - 注册 docker_web_mount 映射提供者

LOG = logging.getLogger("fntools.dockericons")

PATCH_ID = "docker-icon-manager"

#: fnOS 原生容器图标目录（nginx `/docker/images` 的 alias 目标）
FNOS_ICONS_DIR = Path("/usr/trim/var/dockermgr/resources/images")
#: Docker daemon socket
DOCKER_SOCKET = Path("/var/run/docker.sock")
#: 内置图标索引
LIBRARY_INDEX = _icon_common.LIBRARY_INDEX
#: 单张图标体积上限
MAX_ICON_BYTES = _icon_common.MAX_ICON_BYTES
#: 容器清单缓存时长（秒），避免面板每次刷新都打 Docker API
LIST_CACHE_TTL = 5.0
#: 默认图标源：HD-Icons（中文社区常用，尺寸统一、风格整齐）
DEFAULT_SOURCE = _icon_common.DEFAULT_SOURCE
#: 批量下载图标库时的并发数
CACHE_WORKERS = _auto_detect.CACHE_WORKERS
#: 自动探测失败后的冷却时长（秒）
AUTO_PROBE_COOLDOWN = _auto_detect.AUTO_PROBE_COOLDOWN
#: 服务启动后延迟执行首次自动扫描（秒）
AUTO_STARTUP_DELAY = _auto_detect.AUTO_STARTUP_DELAY
#: 容器 start 事件触发后的等待时间（秒）
AUTO_EVENT_DELAY = _auto_detect.AUTO_EVENT_DELAY
#: 图标库索引自动在线更新周期（秒，默认 7 天）
INDEX_REFRESH_INTERVAL = _auto_detect.INDEX_REFRESH_INTERVAL

#: 批量下载进度（进程内状态：面板刷新即可看到，不写状态文件避免频繁落盘）
_CACHE_JOB: dict[str, Any] = {
    "running": False, "source": DEFAULT_SOURCE, "total": 0, "done": 0, "failed": 0,
    "cached": 0, "started": 0.0, "finished": 0.0, "message": "",
}
_CACHE_LOCK = threading.Lock()


def _cache_snapshot() -> dict[str, Any]:
    with _CACHE_LOCK:
        return dict(_CACHE_JOB)


def _probe_writable(path: Path) -> bool:
    """判断目标是否可写：目录链可能尚不存在，回退到最近的已存在祖先。"""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return probe.is_dir() and os.access(probe, os.W_OK)
    except OSError:
        return False


def _atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    """同目录临时文件 + os.replace 原子落盘。"""
    _backup.atomic_write(str(path), data, mode=mode)


def _write_mounted_icon(stored: Path, static: Path, data: bytes,
                        save: Callable[[dict[str, Any] | None], None], sync: Callable[..., str],
                        previous: dict[str, Any] | None, entry: dict[str, Any]) -> None:
    paths = stored, static
    snapshots = []
    for path in paths:
        snapshot = read_regular_nofollow(path, max_bytes=MAX_ICON_BYTES)
        if snapshot is None:
            try:
                path.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("现有图标无法安全备份，已拒绝覆盖")
        snapshots.append(snapshot)
    written = 0
    try:
        for path in paths:
            _atomic_write(path, data, mode=0o644)
            written += 1
        save(entry)
        sync(required=True)
    except Exception:
        try:
            for path, snapshot in zip(paths[:written], snapshots):
                if snapshot is None:
                    path.unlink(missing_ok=True)
                else:
                    _atomic_write(path, snapshot, mode=0o644)
        finally:
            if written == len(paths):
                save(previous)
        raise


@register
class DockerIconManager(Patch):
    meta = PatchMeta(
        id=PATCH_ID,
        group="docker",
        name="镜像与容器图标",
        desc="为本地镜像设图（容器与 Compose 自动复用），也支持单容器独立覆盖。",
        version="1.1.0",
        mode="inject",
        risk="low",
        needs_root=True,
        default_enabled=True,
        file_recovery_required=False,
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

    # ---- 内部工具 -----------------------------------------------------------
    @staticmethod
    def _icons_dir() -> Path:
        return FNOS_ICONS_DIR

    @staticmethod
    def _cache_dir() -> Path:
        return _icon_common.cache_dir()

    @staticmethod
    def _local_dir() -> Path:
        return _icon_common.local_dir()

    def _local_count(self) -> int:
        try:
            local_dir = self._local_dir()
            if not local_dir.is_dir():
                return 0
            return sum(1 for f in local_dir.glob("*.png") if f.is_file())
        except OSError:
            return 0

    def _cached_count(self, source: str = "") -> int:
        try:
            cache_dir = self._cache_dir()
            if not cache_dir.is_dir():
                return 0
            if source:
                return sum(1 for _ in cache_dir.glob(f"{source}__*.png"))
            return sum(1 for _ in cache_dir.glob("*.png"))
        except OSError:
            return 0

    @staticmethod
    def _overlay_index_path() -> Path:
        return _icon_common.overlay_index_path()

    def _library(self, ctx: PatchContext | None = None) -> IconLibrary:
        proxy = _icon_common.outbound_proxy_url(ctx.settings.get("tmdb_proxy_url") if ctx else None)
        cache_dir = self._cache_dir()
        local_dir = self._local_dir()
        overlay = self._overlay_index_path()
        key = (str(cache_dir), str(local_dir), str(overlay), proxy)
        with self._lib_lock:
            if self._lib_cache and self._lib_cache[0] == key:
                return self._lib_cache[1]
            lib = IconLibrary(
                cache_dir,
                LIBRARY_INDEX,
                proxy_url=proxy,
                local_dir=local_dir,
                overlay_index_path=overlay,
            )
            self._lib_cache = (key, lib)
            return lib

    @staticmethod
    def _docker() -> DockerClient:
        return DockerClient(str(DOCKER_SOCKET))

    @staticmethod
    def _store_dir() -> Path:
        """已写入图标的副本：系统升级覆盖后「重新应用」据此写回。"""
        return Path(_env.DATA_ROOT) / "docker-icons"

    def _stored_path(self, slug: str) -> Path:
        return self._store_dir() / f"{slug}.png"

    def _known_slugs(self) -> set[str]:
        """当前本机镜像 / 容器对应的全部 slug（只允许给这些文件名写图标）。

        Docker 不可用时抛 DockerUnavailable：无法确认文件名是否真实存在，
        宁可拒绝写入，也不往系统图标目录里落任意文件名。
        """
        slugs: set[str] = set()
        for img in self._docker().list_images():
            if img.get("slug"):
                slugs.add(str(img["slug"]))
            for s in (img.get("slugs") or []):
                if s:
                    slugs.add(str(s))
        slugs.update(c.slug for c in self._containers(refresh=True))
        slugs.discard("")
        return slugs

    def _icon_state(self, slug: str, entry: dict[str, Any]) -> dict[str, Any]:
        """面板用的图标状态；含「已被系统覆盖」检测（比对写入时记录的 sha256）。"""
        target = self._icons_dir() / f"{slug}.png" if slug else None
        exists = bool(target and target.exists())
        overridden = False
        if entry and target is not None:
            try:
                current = _sha256(target.read_bytes()) if target.is_file() else ""
            except OSError:
                current = ""
            # 内容不符、或文件被删掉，都算被覆盖（系统升级 / 外部改动）
            overridden = current != entry.get("sha256")
        return {
            "assigned": bool(entry),
            "overridden": overridden,
            "source": entry.get("source", ""),
            "name": entry.get("name", ""),
            "file": entry.get("file", ""),
            "at": entry.get("at", 0),
            "exists": exists,
            # 文件在、但不是本工具写入的（手动放进来的、或更早版本留下的）：
            # 面板如实显示为「外部」，避免显示成「默认」但图标其实是自定义的。
            "external": bool(exists and not entry),
        }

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

    @staticmethod
    def _auto_skipped_slugs() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("auto_skipped_slugs")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _mark_auto_skipped_slug(slug: str, skipped: bool) -> None:
        _store.update_patch_mapping(
            PATCH_ID, "auto_skipped_slugs", slug, int(time.time()) if skipped else None
        )

    @staticmethod
    def _auto_skipped_containers() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("auto_skipped_containers")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _mark_auto_skipped_container(container: str, skipped: bool) -> None:
        _store.update_patch_mapping(
            PATCH_ID, "auto_skipped_containers", container, int(time.time()) if skipped else None
        )

    @staticmethod
    def _assignments() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("assignments")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_assignment(slug: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "assignments", slug, entry)

    @staticmethod
    def _container_assignments() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("container_assignments")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_container_assignment(name: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "container_assignments", name, entry)

    @staticmethod
    def _fallback_assignments() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("fallback_image_assignments")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_fallback_assignment(stem: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "fallback_image_assignments", stem, entry)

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

    def _sync_static_copies(self) -> None:
        """确保 container_assignments / fallback_image_assignments 的 PNG 存在 STATIC_DIR。"""
        for _, entry in self._container_assignments().items():
            if not isinstance(entry, dict):
                continue
            stem = str(entry.get("stem") or "")
            if stem:
                _icon_common.sync_static_copy(
                    self._container_stored_path(stem), self._container_static_path(stem)
                )
        for stem, entry in self._fallback_assignments().items():
            if isinstance(entry, dict):
                _icon_common.sync_static_copy(
                    self._fallback_stored_path(stem), self._fallback_static_path(stem)
                )

    def _known_fallback_images(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for img in self._docker().list_images():
            all_slugs = [str(s) for s in (img.get("slugs") or []) if s]
            primary_slug = str(img.get("slug") or "")
            if primary_slug or all_slugs:
                continue
            raw_id = str(img.get("id") or "").replace(":", "_")
            stem = safe_icon_stem(f"img_{raw_id}") if raw_id else ""
            if not stem:
                continue
            tag = img.get("primary_tag") or (img.get("tags") or [""])[0] or img.get("id") or "<none>:<none>"
            keys = [k for k in {tag, str(img.get("id") or ""), "<none>", "<none>:<none>"} if k]
            out[stem] = {"stem": stem, "image": tag, "keys": keys, "id": img.get("id", "")}
        return out

    # ---- 生命周期 -----------------------------------------------------------
    def check(self, ctx: PatchContext) -> PatchStatus:
        if not DOCKER_SOCKET.exists():
            return PatchStatus(available=False, message="未找到 Docker socket，本机可能没有安装 Docker")
        icons_dir = self._icons_dir()
        try:
            # 图标是镜像级的：本地镜像数 >= 容器数，看镜像就够
            images = [i for i in self._docker().list_images() if i.get("slug")]
            containers = self._containers()
        except DockerUnavailable as exc:
            return PatchStatus(available=False, message=f"Docker 服务不可用：{exc}")
        assignments = self._assignments()
        container_assignments = self._container_assignments()
        overridden = [s for s, e in assignments.items()
                      if self._icon_state(s, e if isinstance(e, dict) else {})["overridden"]]
        cached = 0
        try:
            cache_dir = self._cache_dir()
            if cache_dir.is_dir():
                cached = sum(1 for _ in cache_dir.glob("*.png"))
        except OSError:
            cached = 0
        writable = _probe_writable(icons_dir)
        enabled = bool(_store.patch_state(PATCH_ID).get("enabled"))
        web_mounted = _docker_web.is_mounted()
        note = "" if writable else "图标目录不可写，请检查权限"
        if writable and overridden:
            note = f"有 {len(overridden)} 个图标已被系统覆盖，可在面板里「重新应用」"
        summary = f"{len(images)} 个镜像 · {len(containers)} 个容器，已换 {len(assignments)}"
        if container_assignments:
            summary += f" · 容器独立 {len(container_assignments)}"
        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=None if writable else False,
            message=note or summary,
            details={
                "images": len(images),
                "containers": len(containers),
                "assigned": len(assignments),
                "container_customized_count": len(container_assignments),
                "fallback_assigned": len(self._fallback_assignments()),
                "docker_web_mounted": web_mounted,
                "overridden": len(overridden),
                "cached_icons": cached,
                "icons_dir": str(icons_dir),
                "icons_dir_exists": icons_dir.exists(),
                "writable": writable,
                "auto_detect_enabled": self._auto_detect_enabled(),
                "support_level": "supported",
            },
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        actions: list[str] = []
        warnings: list[str] = []
        icons_dir = self._icons_dir()
        if ctx.dry_run:
            # 预演：只描述将执行的动作，不建目录、不改状态
            actions.append(f"图标目录已存在 {icons_dir}" if icons_dir.exists()
                           else f"将创建图标目录 {icons_dir}")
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
            containers = self._containers(refresh=True)
            actions.append(f"已识别 {len(containers)} 个容器")
        except DockerUnavailable as exc:
            warnings.append(f"暂时读不到容器清单：{exc}")
        self._sync_static_copies()
        if warning := self._sync_web_mount(docker_enabled=True):
            warnings.append(warning)
        return ApplyResult(ok=True, message="Docker 镜像与容器图标功能已开启", actions=actions,
                           warnings=warnings)

    def revert(self, ctx: PatchContext) -> ApplyResult:
        # 图标属于用户数据：关闭功能只停用入口，不动已经换好的镜像图标，
        # 同时同步更新 Docker Web 只读挂载状态。
        assigned = len(self._assignments()) + len(self._container_assignments())
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将关闭入口，已设置的图标保留",
                               actions=["将关闭 Docker 镜像与容器图标功能入口"])
        _store.set_patch_state(PATCH_ID, enabled=False)
        self._stop_auto_watcher(join=False)
        warning = self._sync_web_mount()
        return ApplyResult(
            ok=True,
            message=(f"已关闭入口；{assigned} 个自定义图标予以保留，"
                     "如需还原请在面板里执行「还原」" if assigned else "已关闭入口"),
            warnings=[warning] if warning else [],
        )

    @staticmethod
    def _sync_web_mount(*, required: bool = False, startup: bool = False,
                        docker_enabled: bool | None = None) -> str:
        if docker_enabled is not None:
            mapping, needed = _web_map.build_map(docker_enabled=docker_enabled)
            result = _docker_web.sync_docker_web_mount(mapping=mapping, needed=needed)
        else:
            sync = _docker_web.refresh_on_start if startup else _docker_web.sync_docker_web_mount
            result = sync(map_provider=_web_map.build_map)
        if isinstance(result, dict) and result.get("ok") is False:
            message = f"同步 Docker 页面挂载失败：{result.get('message', '未知错误')}"
            if required:
                raise OSError(message)
            LOG.warning("%s", message)
            return message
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

    # ---- 自建容器图标自动发现（委托 patches._icons.auto_detect） --------------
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
            stop = workers.Run(PATCH_ID)
            cls._auto_stop = stop
            t = threading.Thread(
                target=self._auto_watch_loop,
                args=(stop, gen),
                daemon=True,
                name="fntools-docker-icon-watch",
            )
            cls._auto_thread = t
            t.start()

    def _stop_auto_watcher(self, *, join: bool = True) -> None:
        cls = DockerIconManager
        with cls._auto_lock:
            stop = cls._auto_stop
            thread = cls._auto_thread
            if stop is not None:
                stop.set()
            cls._auto_gen = int(getattr(cls, "_auto_gen", 0)) + 1
        if join and thread and thread is not threading.current_thread():
            thread.join(timeout=3.0)

    def _maybe_auto_refresh_index(self) -> None:
        _auto_detect.maybe_auto_refresh_index(self, PATCH_ID)

    def _auto_watch_loop(self, stop: threading.Event, gen: int = 0) -> None:
        _auto_detect.auto_watch_loop(self, PATCH_ID, stop, gen)

    @staticmethod
    def _container_image_key(c: Any) -> str:
        return _auto_detect.container_image_key(c)

    @operation_locked
    def _migrate_exclusive_auto_to_container(
        self, slug: str, entry: dict[str, Any], containers: list[Any], **kwargs,
    ) -> bool:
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
        """备份回滚完成后同步清理 state.json 的映射记录，并刷新 Compose 同源映射。"""
        if ctx.backup is not None and ctx.backup.record.items:
            bid = ctx.backup.record.backup_id
            paths = {item.path for item in ctx.backup.record.items}
            changed = False
            for slug, entry in list(self._assignments().items()):
                if not isinstance(entry, dict):
                    continue
                target = str(self._icons_dir() / f"{slug}.png")
                entry_bid = entry.get("backup_id")
                matched = (entry_bid == bid) or (not entry_bid and target in paths)
                if matched:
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
            stem = entry.get("stem") if isinstance(entry, dict) else ""
            if stem:
                self._container_stored_path(stem).unlink(missing_ok=True)
                self._container_static_path(stem).unlink(missing_ok=True)
            self._save_container_assignment(cname, None)
        for stem in list(self._fallback_assignments()):
            self._fallback_stored_path(stem).unlink(missing_ok=True)
            self._fallback_static_path(stem).unlink(missing_ok=True)
            self._save_fallback_assignment(stem, None)
        self._sync_web_mount()

    # ---- 写入 ---------------------------------------------------------------
    @operation_locked
    def _write_icon(self, slug: str, data: bytes, *, container: str,
                    source: str, name: str) -> dict[str, Any]:
        """把图标原子写入 fnOS 图标目录，并留下可还原的恢复点。"""
        _icon_common.validate_png_icon(data, max_bytes=MAX_ICON_BYTES)
        raw = str(slug or "")
        # 明确拒绝任何路径成分：镜像 slug 永远不含分隔符，出现即视为异常输入。
        if not raw or "/" in raw or "\\" in raw or ".." in raw:
            raise ValueError("图标文件名不合法")
        stem = safe_icon_stem(raw)
        if not stem:
            raise ValueError("无法为该容器推导出合法的图标文件名")

        icons_dir = self._icons_dir()
        icons_dir.mkdir(parents=True, exist_ok=True)
        target = icons_dir / f"{stem}.png"
        if target.is_symlink():
            raise ValueError("目标图标文件是符号链接，出于安全考虑已拒绝覆盖")
        existed_before = target.exists()
        previous = self._assignments().get(stem) or {}

        mgr = _backup.BackupManager(PATCH_ID, reason=f"设置 Docker 图标：{container} -> {stem}.png")
        mgr.track(target)
        digest = _sha256(data)
        try:
            old_mode = (target.stat().st_mode & 0o777) if existed_before else 0o644
            _atomic_write(target, data, mode=old_mode)
            written = target.read_bytes()
            if _sha256(written) != digest:
                raise RuntimeError("写入后校验不一致")
            mgr.commit()
        except BaseException:
            try:
                mgr.rollback(force=True)
            except Exception:  # noqa: BLE001 - 回滚失败不应掩盖原始错误
                LOG.exception("图标写入失败后回滚也失败：%s", target)
            raise

        recovery = _icon_recovery.finish_write(PATCH_ID, target, previous, mgr)

        # 留一份副本：系统升级覆盖图标后，「重新应用」不必用户再选一遍
        try:
            self._store_dir().mkdir(parents=True, exist_ok=True)
            _atomic_write(self._stored_path(stem), data, mode=0o644)
        except OSError as exc:
            LOG.warning("保存容器图标副本失败 %s：%s", stem, exc)

        entry = {
            "container": container,
            "source": source,
            "name": name,
            "file": target.name,
            "sha256": digest,
            "at": int(time.time()),
            "existed_before": recovery.items[0].existed,
            "backup_id": recovery.backup_id,
        }
        self._save_assignment(stem, entry)
        if not str(source or "").startswith("auto-"):
            self._mark_auto_skipped_slug(stem, False)
        if _store.patch_state("compose-icons").get("enabled"):
            self._sync_web_mount()
        return entry

    @operation_locked
    def _restore_slugs(self, slugs: list[str], *, mark_skipped: bool = True) -> dict[str, Any]:
        """按记录还原指定 slug；漂移的文件默认跳过（不覆盖外部改动）。"""
        assignments = self._assignments()
        results: list[dict[str, Any]] = []
        done: list[str] = []
        for slug in slugs:
            entry = assignments.get(slug)
            if not entry:
                results.append({"slug": slug, "status": "skipped", "message": "没有该图标的记录"})
                continue
            stem = safe_icon_stem(slug)
            if not stem or stem != slug or entry.get("file", f"{slug}.png") != f"{slug}.png":
                results.append({"slug": slug, "status": "failed", "message": "图标记录路径不合法"})
                continue
            target = self._icons_dir() / f"{slug}.png"
            if target.is_symlink():
                results.append({"slug": slug, "status": "skipped", "message": "目标为符号链接，未修改"})
                continue
            record = _icon_recovery.normalize(PATCH_ID, target, entry)
            if record is not None:
                if record.backup_id != entry.get("backup_id"):
                    entry = {**entry, "backup_id": record.backup_id,
                             "existed_before": record.items[0].existed}
                    self._save_assignment(slug, entry)
                mgr = _backup.BackupManager.for_record(record)
                res = mgr.rollback(force=False)
                skipped = res.get("skipped") or []
                errors = res.get("errors") or []
                if errors:
                    results.append({"slug": slug, "status": "failed",
                                    "message": "; ".join(str(e) for e in errors)})
                    continue
                if skipped:
                    results.append({"slug": slug, "status": "skipped",
                                    "message": "文件已被外部修改，未覆盖"})
                    continue
                results.append({"slug": slug, "status": "restored", "message": "已还原"})
                done.append(slug)
                continue
            # A missing backup must never turn an originally existing icon
            # into a disposable file. Legacy entries without this flag are unsafe.
            if entry.get("existed_before") is not False:
                results.append({"slug": slug, "status": "skipped",
                                "message": "原图恢复点缺失，已保留当前图标"})
                continue
            # 明确属于新增：仅在内容仍是当初写入的那份时才删除
            try:
                if target.exists():
                    if _sha256(target.read_bytes()) == entry.get("sha256"):
                        target.unlink()
                        results.append({"slug": slug, "status": "removed",
                                        "message": "已删除自定义图标"})
                        done.append(slug)
                    else:
                        results.append({"slug": slug, "status": "skipped",
                                        "message": "文件已被外部修改，未删除"})
                else:
                    results.append({"slug": slug, "status": "missing",
                                    "message": "文件已不存在"})
                    done.append(slug)
            except OSError as exc:
                results.append({"slug": slug, "status": "failed", "message": str(exc)})
        for slug in done:
            prev_entry = assignments.get(slug)
            if mark_skipped:
                # 只要用户主动还原，无论原图来源是否为 auto-*，均记录跳过，避免下轮自动写回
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
        """取回当初写入的图标：优先本地副本（须与记录 sha256 一致），其次图标库。"""
        data = read_validated_png(self._stored_path(slug), max_bytes=MAX_ICON_BYTES)
        if data is not None and _sha256(data) == entry.get("sha256"):
            return data
        source, name = str(entry.get("source") or ""), str(entry.get("name") or "")
        lib = self._library()
        if source in lib.sources() and name:
            try:
                return lib.read_cached_bytes(source, name)
            except (IconLibraryError, OSError) as exc:
                LOG.info("重新应用时取图标失败 %s/%s：%s", source, name, exc)
                return None
        return None

    @operation_locked
    def _reapply_slugs(self, slugs: list[str]) -> dict[str, Any]:
        """把被系统覆盖（或被删掉）的自定义图标按记录重新写回。"""
        assignments = self._assignments()
        known = self._known_slugs()
        results: list[dict[str, Any]] = []
        done = 0
        for slug in slugs:
            entry = assignments.get(slug)
            if not isinstance(entry, dict) or not entry:
                results.append({"slug": slug, "status": "skipped", "message": "没有该图标的记录"})
                continue
            if not self._icon_state(slug, entry)["overridden"]:
                results.append({"slug": slug, "status": "skipped", "message": "图标未被覆盖，无需重新应用"})
                continue
            if slug not in known:
                results.append({"slug": slug, "status": "failed",
                                "message": "本机已没有使用该文件名的镜像或容器"})
                continue
            data = self._stored_data(slug, entry)
            if data is None:
                results.append({"slug": slug, "status": "failed",
                                "message": "没有可用的图标副本，请重新选择图标"})
                continue
            try:
                self._write_icon(slug, data, container=str(entry.get("container") or slug),
                                 source=str(entry.get("source") or "upload"),
                                 name=str(entry.get("name") or slug))
            except (ValueError, OSError, RuntimeError) as exc:
                results.append({"slug": slug, "status": "failed", "message": str(exc)})
                continue
            results.append({"slug": slug, "status": "reapplied", "message": "已重新应用"})
            done += 1
        return {"results": results, "reapplied": done}

    @operation_locked
    def _forget_slug(self, slug: str) -> dict[str, Any]:
        """放弃记录：只删 FnTools 的记录与恢复点登记，不改动图标文件本身。"""
        entry = self._assignments().get(slug)
        if not entry:
            return {"slug": slug, "status": "skipped", "message": "没有该图标的记录"}
        target = self._icons_dir() / f"{slug}.png"
        retired = _icon_recovery.discard(PATCH_ID, target, entry if isinstance(entry, dict) else {})
        self._save_assignment(slug, None)
        self._drop_stored(slug)
        if _store.patch_state("compose-icons").get("enabled"):
            self._sync_web_mount()
        return {"slug": slug, "status": "forgotten", "retired_backups": retired,
                "message": "已放弃记录，当前图标文件保持不变"}

    # ---- HTTP 接口 ----------------------------------------------------------
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        route = (path or "/").split("?")[0].rstrip("/") or "/"
        try:
            if (method == "POST" and
                    route in {"/assign", "/upload", "/from-url", "/reapply", "/restore", "/cache-all",
                              "/container-assign", "/container-upload", "/container-from-url", "/container-restore",
                              "/auto-detect"} and
                    not self._enabled()):
                return 409, {"error": "「镜像与容器图标」功能未开启，请先开启后再操作"}
            if route == "/status" and method == "GET":
                return self._api_status()
            if route == "/containers" and method == "GET":
                return self._api_containers(str(body.get("filter") or ""))
            if route == "/images" and method == "GET":
                return self._api_images(str(body.get("filter") or ""))
            if route == "/library" and method == "GET":
                return self._api_library(body)
            if route == "/recommend" and method == "GET":
                return self._api_recommend(body)
            if route == "/used-icons" and method == "GET":
                return self._api_used_icons()
            if route == "/cache-status" and method == "GET":
                return 200, self.cache_status()
            if route == "/cache-all" and method == "POST":
                return 200, self.start_cache_all(str(body.get("source") or DEFAULT_SOURCE))
            if route == "/assign" and method == "POST":
                return self._api_assign(body)
            if route == "/upload" and method == "POST":
                return self._api_upload(body)
            if route == "/from-url" and method == "POST":
                return self._api_from_url(body)
            if route == "/container-assign" and method == "POST":
                return self._api_container_assign(body)
            if route == "/container-upload" and method == "POST":
                return self._api_container_upload(body)
            if route == "/container-from-url" and method == "POST":
                return self._api_container_from_url(body)
            if route == "/container-restore" and method == "POST":
                return self._api_container_restore(body)
            if route == "/probe" and method == "POST":
                return self._api_probe(body)
            if route == "/auto-detect" and method == "POST":
                return self._api_auto_detect(body)
            if route == "/refresh-index" and method == "POST":
                return self._api_refresh_index()
            if route == "/auto-plan" and method == "POST":
                return self._api_auto_plan(body)
            if route == "/restore" and method == "POST":
                return self._api_restore(body)
            if route == "/reapply" and method == "POST":
                return self._api_reapply(body)
            if route == "/forget" and method == "POST":
                return self._api_forget(body)
            return None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except IconLibraryError as exc:
            return 502, {"error": str(exc)}
        except DockerUnavailable as exc:
            return 503, {"error": f"Docker 不可用：{exc}"}
        except Exception as exc:  # noqa: BLE001 - 面板需要看到失败原因
            LOG.exception("Docker 图标接口失败：%s", route)
            return 500, {"error": f"操作失败：{exc}"}

    def _api_status(self) -> tuple[int, Any]:
        icons_dir = self._icons_dir()
        writable = _probe_writable(icons_dir)
        lib = self._library()
        assignments = self._assignments()
        cached = 0
        try:
            cache_dir = self._cache_dir()
            cached = sum(1 for _ in cache_dir.glob("*.png")) if cache_dir.is_dir() else 0
        except OSError:
            cached = 0
        return 200, {
            "icons_dir": str(icons_dir),
            "icons_dir_exists": icons_dir.exists(),
            "writable": writable,
            "docker_socket": str(DOCKER_SOCKET),
            "docker_available": DOCKER_SOCKET.exists(),
            "icon_url_prefix": "/docker/images/",
            "assigned": len(assignments),
            "cached_icons": cached,
            "auto_detect_enabled": self._auto_detect_enabled(),
            "auto_watcher_running": bool(DockerIconManager._auto_thread and DockerIconManager._auto_thread.is_alive()),
            "index_auto_update": self._index_auto_update_enabled(),
            "index_updated_at": lib.index_updated_at(),
            "library": {
                "dash": len(lib.names("dash")),
                "hd": len(lib.names("hd")),
                "selfhst": len(lib.names("selfhst")),
                "local": len(lib.names("local")),
                "aliases": len(lib.index().get("aliases") or {}),
            },
        }

    def _api_containers(self, flt: str = "") -> tuple[int, Any]:
        containers = self._containers(refresh=True)
        assignments = self._assignments()
        container_assignments = self._container_assignments()
        out = []
        needle = flt.strip().lower()
        customized_total = 0
        for c in containers:
            c_entry = container_assignments.get(c.name)
            custom = isinstance(c_entry, dict) and bool(c_entry)
            if custom:
                customized_total += 1
            if needle and needle not in c.name.lower() and needle not in c.image.lower():
                continue
            img_entry = assignments.get(c.slug)
            img_state = self._icon_state(c.slug, img_entry if isinstance(img_entry, dict) else {})
            out.append({
                "id": c.short_id,
                "name": c.name,
                "image": c.image,
                "slug": c.slug,
                "state": c.state,
                "status": c.status,
                "custom": custom,
                "icon": ({
                    "source": c_entry.get("source", ""),
                    "name": c_entry.get("name", ""),
                    "stem": c_entry.get("stem", ""),
                    "at": c_entry.get("at", 0),
                } if custom else None),
                "image_icon": ({
                    "source": img_entry.get("source", ""),
                    "name": img_entry.get("name", ""),
                    "at": img_entry.get("at", 0),
                } if isinstance(img_entry, dict) and img_entry else None),
                "image_external": bool(img_state.get("external")),
            })
        return 200, {
            "containers": out,
            "total": len(containers),
            "customized": customized_total,
        }

    def _fallback_icon_state(self, stem: str, entry: dict[str, Any]) -> dict[str, Any]:
        static = self._fallback_static_path(stem)
        stored = self._fallback_stored_path(stem)
        exists = bool(entry) and (static.is_file() or stored.is_file())
        return {
            "assigned": bool(entry),
            "overridden": False,
            "source": entry.get("source", ""),
            "name": entry.get("name", ""),
            "file": f"{stem}.png" if entry else "",
            "at": entry.get("at", 0),
            "exists": exists,
            "external": False,
            "fallback": True,
            "stem": stem,
        }

    def _api_images(self, flt: str = "") -> tuple[int, Any]:
        """本地镜像清单（含无原生 slug 镜像的兜底条目）。"""
        images = self._docker().list_images()
        assignments = self._assignments()
        fallback_assignments = self._fallback_assignments()
        container_assignments = self._container_assignments()
        containers = self._containers()
        used_by: dict[str, list[str]] = {}
        for c in containers:
            if c.slug:
                used_by.setdefault(c.slug, []).append(c.name)
        needle = flt.strip().lower()
        out: list[dict[str, Any]] = []
        skipped = 0
        for img in images:
            all_slugs = [str(s) for s in (img.get("slugs") or []) if s]
            primary_slug = str(img.get("slug") or "")
            if primary_slug and primary_slug not in all_slugs:
                all_slugs.insert(0, primary_slug)
            if not all_slugs:
                raw_id = str(img.get("id") or "").replace(":", "_")
                stem = safe_icon_stem(f"img_{raw_id}") if raw_id else ""
                if not stem:
                    skipped += 1
                    continue
                tag = img.get("primary_tag") or (img.get("tags") or [""])[0] or img.get("id") or "<none>:<none>"
                if needle and needle not in tag.lower() and needle not in stem.lower():
                    continue
                entry = fallback_assignments.get(stem) or {}
                out.append({
                    "id": img.get("id", ""),
                    "slug": stem,
                    "slugs": [],
                    "fallback": True,
                    "tag": tag,
                    "tags": img.get("tags") or [],
                    "size": img.get("size", 0),
                    "used_by": [],
                    "icon": self._fallback_icon_state(stem, entry if isinstance(entry, dict) else {}),
                })
                continue
            # 多 tag 镜像优先选择已分配图标或被现有容器引用的 slug，避免视图错位
            slug = next((s for s in all_slugs if s in assignments), "") or \
                next((s for s in all_slugs if used_by.get(s)), "") or all_slugs[0]
            img_used_by: list[str] = []
            for s in all_slugs:
                for cname in used_by.get(s, []):
                    if cname not in img_used_by:
                        img_used_by.append(cname)
            tag = img.get("primary_tag") or (img.get("tags") or [""])[0]
            if needle and needle not in tag.lower() and not any(needle in s.lower() for s in all_slugs):
                continue
            entry = assignments.get(slug) or {}
            out.append({
                "id": img.get("id", ""),
                "slug": slug,
                "slugs": all_slugs,
                "fallback": False,
                "tag": tag,
                "tags": img.get("tags") or [],
                "size": img.get("size", 0),
                "used_by": img_used_by,
                "icon": self._icon_state(slug, entry),
            })
        out.sort(key=lambda i: (i["tag"] or "").lower())
        return 200, {
            "images": out,
            "total": len(out),
            "skipped": skipped,
            "assigned": len(assignments) + len(fallback_assignments),
            "containers_count": len(containers),
            "container_customized_count": len(container_assignments),
        }

    def _api_library(self, body: dict) -> tuple[int, Any]:
        lib = self._library()
        result = lib.search(
            query=str(body.get("q") or ""),
            source=str(body.get("source") or DEFAULT_SOURCE),
            page=int(body.get("page") or 1),
            limit=int(body.get("limit") or 60),
        )
        # 顺带回报缓存情况，面板据此显示「已缓存 x/y」与下载入口
        result["cache"] = {
            "cached": self._cached_count(DEFAULT_SOURCE),
            "total": len(lib.names(DEFAULT_SOURCE)),
            "dir": str(self._cache_dir()),
        }
        return 200, result

    def _api_recommend(self, body: dict) -> tuple[int, Any]:
        raw_q = str(body.get("q") or "").strip()
        hints = [h.strip() for h in raw_q.replace("|", ",").replace("\n", ",").split(",") if h.strip()]
        source = str(body.get("source") or DEFAULT_SOURCE)
        try:
            limit = int(body.get("limit") or 6)
        except (TypeError, ValueError):
            limit = 6
        items = self._library().recommend(hints, source=source, limit=limit) if hints else []
        return 200, {"items": items}

    def _api_used_icons(self) -> tuple[int, Any]:
        """汇总镜像、容器、Compose 与系统应用当前已用的自定义图标（按 sha256 去重）。"""
        return 200, {"items": _icon_common.collect_used_icons(self)}

    def _decode_image_bytes(self, body: dict, *, fallback_name: str = "") -> tuple[bytes, str, str]:
        return _icon_common.resolve_icon_payload(body, library_fn=self._library, fallback_name=fallback_name)

    def _resolve_payload(self, body: dict) -> tuple[bytes, str, str, str, dict[str, Any] | None]:
        """从请求体取出 (图标字节, 容器名, slug, 图标名, fallback_meta)。"""
        container = str(body.get("container") or "").strip()
        slug = safe_icon_stem(str(body.get("slug") or ""))

        if not slug:
            # 允许只给容器名，由服务端推导 slug
            matched = next((c for c in self._containers() if c.name == container), None)
            if matched is None:
                raise ValueError("请指定容器或图标文件名")
            slug = matched.slug
            container = container or matched.name
        if not slug:
            raise ValueError("该容器无法推导出图标文件名")
        try:
            known = self._known_slugs()
        except DockerUnavailable as exc:
            raise DockerUnavailable(f"无法读取镜像清单，已拒绝写入：{exc}") from exc
        fallback_meta: dict[str, Any] | None = None
        if slug not in known:
            fallbacks = self._known_fallback_images()
            fallback_meta = fallbacks.get(slug)
            if fallback_meta is None:
                raise ValueError(f"本机没有使用该图标文件名的镜像或容器：{slug}")
        if not container:
            container = slug

        data, resolved_source, resolved_name = self._decode_image_bytes(body, fallback_name=container)
        return data, container, slug, resolved_name, fallback_meta

    @operation_locked
    def _write_fallback_image(self, meta: dict[str, Any], data: bytes, *, source: str, name: str) -> dict[str, Any]:
        _icon_common.validate_png_icon(data, max_bytes=MAX_ICON_BYTES)
        stem = meta["stem"]
        entry = {
            "stem": stem,
            "image": meta.get("image", ""),
            "keys": meta.get("keys") or [],
            "source": source,
            "name": name,
            "sha256": _sha256(data),
            "at": int(time.time()),
        }
        _write_mounted_icon(
            self._fallback_stored_path(stem), self._fallback_static_path(stem), data,
            lambda state: self._save_fallback_assignment(stem, state), self._sync_web_mount,
            self._fallback_assignments().get(stem), entry,
        )
        return entry

    def _api_assign(self, body: dict) -> tuple[int, Any]:
        data, container, slug, name, fallback_meta = self._resolve_payload(body)
        default_source = (
            "url" if body.get("url")
            else ("reuse" if body.get("reuse_source") else "upload")
        )
        src = str(body.get("source") or default_source)
        if fallback_meta is not None:
            if not self._enabled():
                return 409, {"error": "「镜像与容器图标」功能未开启，请先开启后再操作"}
            entry = self._write_fallback_image(fallback_meta, data, source=src, name=name)
            return 200, {
                "ok": True,
                "slug": slug,
                "fallback": True,
                "file": f"{slug}.png",
                "sha256": entry["sha256"],
                "message": "已应用兜底图标（刷新飞牛 Docker 本地镜像页面即可生效）",
            }
        # 前端自动识别转换回传（source 以 auto- 开头）走锁内条件提交，并在锁内按最新拓扑决定写镜像级还是容器级
        if src.startswith("auto-") or body.get("auto_commit"):
            ok_c, target_or_reason = self._commit_auto_icon(
                container_name=container,
                slug=slug,
                native_slug=slug,
                exclusive_image=bool(slug and not container),
                data=data,
                source=src,
                allow_skipped=bool(body.get("allow_skipped")),
                container_id=str(body.get("container_id") or ""),
                image_id=str(body.get("image_id") or ""),
            )
            if not ok_c:
                return 200, {"ok": False, "skipped": True, "slug": slug, "message": target_or_reason}
            if target_or_reason == "container":
                centry = self._container_assignments().get(container) or {"stem": safe_icon_stem(container), "sha256": _sha256(data)}
                return 200, {
                    "ok": True,
                    "target": "container",
                    "container": container,
                    "slug": slug,
                    "file": f"{centry['stem']}.png",
                    "sha256": centry["sha256"],
                    "message": "镜像已被多个容器共享，已改为应用容器独立图标",
                }
            entry = self._assignments().get(slug) or {"file": f"{slug}.png", "sha256": _sha256(data)}
        else:
            if not self._enabled():
                return 409, {"error": "「镜像与容器图标」功能未开启，请先开启后再操作"}
            entry = self._write_icon(slug, data, container=container, source=src, name=name)
        shared = [c.name for c in self._containers() if c.slug == slug and c.name != container]
        return 200, {
            "ok": True,
            "slug": slug,
            "file": entry["file"],
            "sha256": entry["sha256"],
            "container": container,
            "shared_with": shared,
            "message": ((f"已应用，{len(shared)} 个共享同一镜像的容器会一起变化。"
                         if shared else "已应用。")
                        + "如飞牛 Docker 页面未变化，请强制刷新（Ctrl+F5）"
                          "或等待约 1 小时浏览器缓存过期"),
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
        entry = {
            "container": container,
            "stem": stem,
            "source": source,
            "name": name,
            "sha256": _sha256(data),
            "at": int(time.time()),
        }
        _write_mounted_icon(
            self._container_stored_path(stem), self._container_static_path(stem), data,
            lambda state: self._save_container_assignment(container, state), self._sync_web_mount,
            self._container_assignments().get(container), entry,
        )
        if not str(source or "").startswith("auto-"):
            self._mark_auto_skipped_container(container, False)
        return entry

    def _resolve_container_name(self, body: dict) -> str:
        cname = str(body.get("container") or "").strip().lstrip("/")
        if not cname:
            raise ValueError("请指定容器名称")
        known = {c.name for c in self._containers(refresh=True)}
        if cname not in known:
            raise ValueError(f"本机没有该容器：{cname}")
        return cname

    def _api_container_assign(self, body: dict) -> tuple[int, Any]:
        cname = self._resolve_container_name(body)
        data, src, icon_name = self._decode_image_bytes(body, fallback_name=cname)
        if src.startswith("auto-") or body.get("auto_commit"):
            matched = next((c for c in self._containers() if c.name == cname), None)
            nslug = image_slug(matched.image) if matched else ""
            ok_c, reason = self._commit_auto_icon(
                container_name=cname,
                slug=matched.slug if matched else "",
                native_slug=nslug,
                exclusive_image=False,
                data=data,
                source=src,
                allow_skipped=bool(body.get("allow_skipped")),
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
        return 200, {
            "ok": True,
            "container": cname,
            "stem": entry["stem"],
            "sha256": entry["sha256"],
            "message": "已设置容器独立图标（仅作用于该容器，不影响同镜像其他容器）",
        }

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
        cname = str(body.get("container") or "").strip().lstrip("/")
        assignments = self._container_assignments()
        names = [cname] if cname else (list(assignments) if body.get("all") else [])
        if not names:
            raise ValueError("请指定要恢复的容器，或显式传入 all")
        results: list[dict[str, Any]] = []
        done = 0
        for name in names:
            entry = assignments.get(name)
            if not isinstance(entry, dict) or not entry:
                results.append({"container": name, "status": "skipped", "message": "该容器未设置独立图标"})
                continue
            stem = str(entry.get("stem") or safe_icon_stem(name))
            if stem:
                self._container_stored_path(stem).unlink(missing_ok=True)
                self._container_static_path(stem).unlink(missing_ok=True)
            # 主动还原统一标记跳过（不再限制仅 auto-* 来源），防止下轮自动写回
            self._mark_auto_skipped_container(name, True)
            self._save_container_assignment(name, None)
            results.append({"container": name, "status": "restored", "message": "已恢复继承镜像图标"})
            done += 1
        self._sync_web_mount()
        return 200, {"results": results, "restored": done}

    def _api_probe(self, body: dict) -> tuple[int, Any]:
        """实时探测单个目标（容器 / 镜像 / Compose 项目）的 LABEL 或网页图标候选。"""
        cname = str(body.get("container") or "").strip().lstrip("/")
        slug = safe_icon_stem(str(body.get("slug") or ""))
        project = str(body.get("compose_project") or body.get("project") or "").strip().lower()
        if not (cname or slug or project):
            raise ValueError("请指定要探测的容器、镜像或 Compose 项目")

        docker = self._docker()
        containers = self._containers(refresh=True)
        matched = []
        if cname:
            matched = [c for c in containers if c.name == cname]
        elif slug:
            matched = [c for c in containers if c.slug == slug]
        elif project:
            matched = [c for c in containers if (c.compose_project or "").strip().lower() == project]

        # 优先运行中且暴露端口的容器
        matched.sort(key=lambda c: (
            0 if (c.state or "").lower() == "running" else 1,
            0 if c.ports else 1,
            c.name.lower(),
        ))
        if not matched:
            return 200, {"candidates": [], "container": "", "message": "未找到关联的容器"}

        proxy = _icon_common.outbound_proxy_url()
        all_cands = []
        seen_sha: set[str] = set()
        used_container = matched[0].name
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
        return 200, {
            "container": used_container,
            "candidates": previews,
            "count": len(previews),
            "message": f"从 {used_container} 探测到 {len(previews)} 个图标" if previews else "未探测到可用的网页图标或 LABEL 图标",
        }

    def _api_auto_detect(self, body: dict) -> tuple[int, Any]:
        """手动立即扫描所有未设图容器，自动应用探测到的 PNG/ICO 图标；可选附带待前端转换的 SVG/WebP。"""
        force = bool(body.get("force", True))
        allow_skipped = bool(body.get("allow_skipped", False))
        include_convertible = bool(body.get("include_convertible", False))
        res = self.auto_detect_once(
            force=force,
            allow_skipped=allow_skipped,
            include_convertible=include_convertible,
        )
        return 200, res

    def _api_refresh_index(self) -> tuple[int, Any]:
        """立即在线同步上游图标库索引（HD-Icons / Selfh.st / Dashboard Icons）。"""
        res = self._library().refresh_index(self._overlay_index_path())
        _store.set_patch_state(PATCH_ID, index_last_checked=int(time.time()))
        return 200, res

    def _api_auto_plan(self, body: dict) -> tuple[int, Any]:
        """为还没有自定义图标的**镜像**生成匹配计划（不写盘）。

        按镜像而不是按容器：图标文件本来就是镜像级的，一个镜像可能对应多个容器，
        按容器算会得到重复条目，按镜像算正好一个镜像一次。
        多源兜底顺序：高清库（hd） -> Selfh.st（selfhst） -> 极简库（dash）。
        """
        lib = self._library()
        images = self._docker().list_images()
        assignments = self._assignments()
        only_missing = bool(body.get("only_missing", True))
        sources_order = [s for s in (DEFAULT_SOURCE, "selfhst", "dash") if s in lib.sources()]
        plan: list[dict[str, Any]] = []
        for img in images:
            all_slugs = [str(s) for s in (img.get("slugs") or []) if s]
            slug = img.get("slug") or (all_slugs[0] if all_slugs else "")
            if not slug or (only_missing and any(s in assignments for s in (all_slugs or [slug]))):
                continue
            tag = img.get("primary_tag") or ""
            repo = tag.split(":")[0] if tag else slug
            short = repo.split("/")[-1]
            hints = [h for h in (short, slug, repo) if h]
            match = None
            for src in sources_order:
                match = lib.auto_match(hints, source=src)
                if match is not None:
                    break
            plan.append({
                "slug": slug,
                "image": tag or slug,
                "match": ({"source": match[0], "name": match[1],
                           "label": lib.label_of(match[0], match[1])} if match else None),
            })
        return 200, {"plan": plan, "matched": sum(1 for p in plan if p["match"])}

    @operation_locked
    def _api_restore(self, body: dict) -> tuple[int, Any]:
        slug = safe_icon_stem(str(body.get("slug") or ""))
        if slug:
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
        slugs = list(self._assignments().keys())
        fb_slugs = list(self._fallback_assignments().keys())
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
        slug = safe_icon_stem(str(body.get("slug") or ""))
        if slug:
            return 200, self._reapply_slugs([slug])
        if not body.get("all"):
            raise ValueError("请指定要重新应用的图标，或显式传入 all")
        assignments = self._assignments()
        slugs = [s for s, e in assignments.items()
                 if isinstance(e, dict) and self._icon_state(s, e)["overridden"]]
        if not slugs:
            return 200, {"results": [], "reapplied": 0}
        return 200, self._reapply_slugs(slugs)

    def _api_forget(self, body: dict) -> tuple[int, Any]:
        # 放弃记录只支持逐个操作：批量放弃会一次丢掉所有恢复点，风险太大
        raw = str(body.get("slug") or "")
        slug = safe_icon_stem(raw)
        if not slug or slug != raw.strip():
            raise ValueError("请指定要放弃记录的图标")
        return 200, self._forget_slug(slug)

    # ---- 缩略图（供 server.py 的图片端点调用） --------------------------------
    def icon_bytes(self, source: str, name: str, *, cache_only: bool = False) -> bytes | None:
        """返回图标字节（本地缓存优先，未命中时仅在 cache_only=False 才联网下载并缓存）。

        浏览器端直连 GitHub 在国内并不可靠，因此预览统一走本机代理：
        只有 NAS 需要外网，之后长期命中本地缓存；令牌模式匿名访问强制 cache_only=True。
        """
        if (source in ("docker", "upload", "url", "reuse", "container", "image-fallback")
                or str(source or "").startswith("auto-")):
            raw = str(name or "").strip()
            if not raw or "/" in raw or "\\" in raw or ".." in raw:
                return None
            stem = safe_icon_stem(raw)
            if not stem:
                return None
            if source == "container":
                candidates = (
                    (self._container_static_path(stem), _docker_web.STATIC_DIR / "containers"),
                    (self._container_stored_path(stem), self._container_store_dir()),
                )
            elif source == "image-fallback":
                candidates = (
                    (self._fallback_static_path(stem), _docker_web.STATIC_DIR / "images"),
                    (self._fallback_stored_path(stem), self._fallback_store_dir()),
                )
            else:
                candidates = (
                    (self._icons_dir() / f"{stem}.png", self._icons_dir()),
                    (self._stored_path(stem), self._store_dir()),
                )
            for candidate, root in candidates:
                data = read_validated_png(candidate, roots=[root], max_bytes=MAX_ICON_BYTES)
                if data:
                    return data
            return None
        try:
            lib = self._library()
            # 只认图标库自己的源（hd/dash/selfhst/local）：compose / app 等由各自补丁处理，
            # 绝不改写成 hd 继续——否则会对同名图标联网下载并返回错图。
            if source != "local" and source not in lib.sources():
                return None
            return lib.read_cached_bytes(source, name, allow_download=not cache_only)
        except (IconLibraryError, OSError) as exc:
            LOG.info("缩略图不可用 %s/%s：%s", source, name, exc)
            return None

    # ---- 图标库本地化 --------------------------------------------------------
    def cache_status(self) -> dict[str, Any]:
        """批量下载进度 + 各源缓存情况。"""
        lib = self._library()
        job = _cache_snapshot()
        totals = {src: len(lib.names(src)) for src in lib.sources()}
        cached = {src: self._cached_count(src) for src in lib.sources()}
        local_count = len(lib.names("local"))
        job.update({
            "library": totals,
            "cached_by_source": cached,
            "cached_total": sum(cached.values()) + local_count,
            "local_count": local_count,
            "local_dir": str(self._local_dir()),
            "cache_dir": str(self._cache_dir()),
            "default_source": DEFAULT_SOURCE,
            "index_updated_at": lib.index_updated_at(),
            "index_auto_update": self._index_auto_update_enabled(),
            "index_total": sum(totals.values()),
        })
        elapsed = 0.0
        if job["running"] and job["started"]:
            elapsed = time.time() - job["started"]
        elif job["finished"] and job["started"]:
            elapsed = job["finished"] - job["started"]
        job["elapsed"] = round(elapsed, 1)
        return job

    @operation_locked
    def start_cache_all(self, source: str = DEFAULT_SOURCE) -> dict[str, Any]:
        """把整个图标库下载到本地（后台线程，可重复调用；已在跑则直接返回进度）。"""
        stop = workers.Run(PATCH_ID)
        if not workers.active(PATCH_ID, stop):
            return self.cache_status()
        src = source if source in self._library().sources() else DEFAULT_SOURCE
        # 注意：_CACHE_LOCK 是普通锁，持锁期间**不能**调用 cache_status()
        # （它内部会再取同一把锁），否则重复点击会把这一个请求线程永久卡死。
        with _CACHE_LOCK:
            already_running = bool(_CACHE_JOB["running"])
            if not already_running:
                total = len(self._library().names(src))
                _CACHE_JOB.update({
                    "running": True, "source": src, "total": total, "done": 0,
                    "failed": 0, "started": time.time(), "finished": 0.0, "message": "",
                })
        if already_running:
            return self.cache_status()
        threading.Thread(target=self._cache_worker, args=(src, stop), daemon=True).start()
        return self.cache_status()

    def _cache_worker(self, source: str, stop: workers.Run) -> None:
        """并发拉取；已缓存的直接跳过，因此可以随时中断再点一次继续。"""
        _auto_detect.run_cache_worker(self, source, stop, _CACHE_JOB, _CACHE_LOCK)
