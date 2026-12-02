"""Docker 容器图标后台自动发现 Watcher、拓扑条件提交与批量缓存任务。

从 patches/docker_icon_manager.py 拆出，使 DockerIconManager 专注补丁生命周期、
核心图标写入/还原与 HTTP 路由分发。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from clients import container_icon_probe as _probe
from clients.docker_api import DockerClient, DockerUnavailable, image_slug
from clients.icon_library import IconLibraryError
from core import store as _store
from core import workers
from core.fs import read_regular_nofollow, sha256_bytes as _sha256
from core.locking import OPERATIONS
from patches._icons import common as _icon_common

LOG = logging.getLogger("fntools.dockericons")

CACHE_WORKERS = 6
AUTO_PROBE_COOLDOWN = 600.0
AUTO_PROBE_COOLDOWN_LIMIT = 4096
_PROBE_COOLDOWN_LOCK = threading.Lock()
AUTO_STARTUP_DELAY = 5.0
AUTO_EVENT_DELAY = 3.0
AUTO_STABLE_STREAM = 30.0
INDEX_REFRESH_INTERVAL = 7 * 86400


def container_image_key(c: Any) -> str:
    """用于共享镜像计数的真实镜像身份（优先真实 ImageID，避免 sha256 回退容器名误判独占）。"""
    img_id = str(getattr(c, "image_id", "") or "").strip()
    if img_id:
        return img_id
    img = str(getattr(c, "image", "") or "").strip()
    if img:
        return img
    return f"container:{getattr(c, 'name', '')}"


def _watch_active(mgr: Any, patch_id: str, stop: threading.Event | None) -> bool:
    return workers.active(patch_id, stop) and (
        not isinstance(stop, workers.Run) or mgr._auto_detect_enabled()
    )


def _detection_active(mgr: Any, cls: type, stop: threading.Event | None,
                      watcher_gen: int | None, require_auto_setting: bool = False) -> bool:
    return (
        _watch_active(mgr, mgr.meta.id, stop) and mgr._enabled()
        and (watcher_gen is None or watcher_gen == getattr(cls, "_auto_gen", 0))
        and (not require_auto_setting or mgr._auto_detect_enabled())
    )


def maybe_auto_refresh_index(mgr: Any, patch_id: str, stop: threading.Event | None = None,
                             *, watcher_gen: int | None = None) -> None:
    """若启用自动更新且超过刷新周期，静默同步一次上游图标库索引。"""
    def can_write() -> bool:
        return (_detection_active(mgr, type(mgr), stop, watcher_gen)
                and mgr._index_auto_update_enabled())

    def save_checked(checked: int) -> None:
        with OPERATIONS:
            if can_write():
                workers.save_state(patch_id, stop, index_last_checked=checked)

    if not can_write():
        return
    last = int(_store.patch_state(patch_id).get("index_last_checked") or 0)
    now = int(time.time())
    if last and (now - last) < INDEX_REFRESH_INTERVAL:
        return
    try:
        res = mgr._library().refresh_index(
            mgr._overlay_index_path(), can_write=can_write)
        save_checked(now)
        LOG.info("自动更新图标库索引完成：新增 %d 个图标", int(res.get("total_added") or 0))
    except Exception as exc:  # noqa: BLE001
        save_checked(now - INDEX_REFRESH_INTERVAL + 6 * 3600)
        LOG.debug("自动更新图标库索引跳过：%s", exc)


def auto_watch_loop(mgr: Any, patch_id: str, stop: threading.Event, gen: int = 0) -> None:
    if stop.wait(AUTO_STARTUP_DELAY):
        return

    def active() -> bool:
        return _detection_active(mgr, type(mgr), stop, gen, require_auto_setting=True)

    def sync_mount() -> None:
        with OPERATIONS:
            if active() and _store.patch_state("compose-icons").get("enabled"):
                mgr._sync_web_mount()

    backoff = 5.0
    while active():
        maybe_auto_refresh_index(mgr, patch_id, stop, watcher_gen=gen)
        if not active():
            break
        try:
            res = mgr.auto_detect_once(stop=stop, require_auto_setting=True, watcher_gen=gen)
            if res.get("applied"):
                LOG.info("自动识别自建容器图标（启动/重连补扫）：已应用 %d 个", res["applied"])
            sync_mount()
        except Exception as exc:  # noqa: BLE001
            LOG.debug("启动/重连自动识别容器图标失败：%s", exc)
        if not active():
            break
        started = time.monotonic()
        try:
            for evt in mgr._docker().iter_container_start_events(stop, read_timeout=10.0):
                if not active():
                    break
                cid = str(evt.get("id") or (evt.get("Actor") or {}).get("ID") or "").strip()
                if not cid:
                    continue
                backoff = 5.0
                if stop.wait(AUTO_EVENT_DELAY):
                    break
                try:
                    res = mgr.auto_detect_once(
                        container_ids={cid, cid[:12]}, force=True, stop=stop,
                        require_auto_setting=True, watcher_gen=gen,
                    )
                    if res.get("applied"):
                        LOG.info("新启动容器图标自动识别成功：%s",
                                 ", ".join(i.get("container", "") for i in res.get("items") or [] if i.get("status") == "applied"))
                    else:
                        sync_mount()
                except Exception as exc:  # noqa: BLE001
                    LOG.debug("容器启动事件探测图标失败 (%s)：%s", cid[:12], exc)
            reason: str | Exception = "连接已关闭"
        except Exception as exc:  # noqa: BLE001
            reason = exc
        if not active():
            break
        if time.monotonic() - started >= AUTO_STABLE_STREAM:
            backoff = 5.0
        LOG.debug("Docker 事件流已断开，%.0fs 后重试：%s", backoff, reason)
        if stop.wait(backoff):
            break
        backoff = min(backoff * 2.0, 30.0)


def migrate_exclusive_auto_to_container(
    mgr: Any,
    slug: str,
    entry: dict[str, Any],
    containers: list[Any],
    *,
    stop: threading.Event | None = None,
    watcher_gen: int | None = None,
    require_auto_setting: bool = False,
) -> bool:
    """当原本独占镜像自动识别落盘的图标新增了同镜像容器时，迁回原容器独立图标并撤掉镜像级自动图，防串图。"""
    def active() -> bool:
        return _detection_active(mgr, type(mgr), stop, watcher_gen, require_auto_setting)

    if not active() or mgr._assignments().get(slug) != entry:
        return False
    orig_cname = str(entry.get("container") or "").strip()
    if not orig_cname or not str(entry.get("source") or "").startswith("auto-"):
        return False
    target = mgr._icons_dir() / f"{slug}.png"
    raw = read_regular_nofollow(target, max_bytes=_icon_common.MAX_ICON_BYTES)
    if raw is None or _sha256(raw) != entry.get("sha256"):
        return False
    if orig_cname in {c.name for c in containers} and orig_cname not in mgr._container_assignments():
        if not active():
            return False
        mgr._write_container_icon(
            orig_cname,
            raw,
            source=str(entry.get("source") or "auto-migrated"),
            name=str(entry.get("name") or orig_cname),
        )
    if not active():
        return False
    mgr._restore_slugs([slug], mark_skipped=False)
    return True


def commit_auto_icon(
    mgr: Any,
    *,
    cls: type,
    container_name: str,
    slug: str,
    native_slug: str,
    exclusive_image: bool,
    data: bytes,
    source: str,
    allow_skipped: bool = False,
    require_auto_setting: bool = False,
    container_id: str = "",
    image_id: str = "",
    watcher_gen: int | None = None,
    prefer_container: bool = False,
    stop: threading.Event | None = None,
) -> tuple[bool, str]:
    """在操作锁内复核开关、代次、最新容器拓扑、已有图标与主动还原标记后条件提交。"""
    if not mgr._enabled() or not _watch_active(mgr, mgr.meta.id, stop):
        return False, "功能已停用"
    if require_auto_setting and not mgr._auto_detect_enabled():
        return False, "自动识别开关已关闭"
    if watcher_gen is not None and watcher_gen != int(getattr(cls, "_auto_gen", 0)):
        return False, "后台自动识别任务已过期"

    eff_native_slug = native_slug
    eff_exclusive = exclusive_image and not prefer_container
    live_containers: list[Any] | None = None
    try:
        live_containers = mgr._containers(refresh=True)
    except DockerUnavailable:
        live_containers = None

    if live_containers is not None and (live_containers or container_id or image_id):
        matched = None
        if container_id:
            matched = next(
                (c for c in live_containers
                 if c.id == container_id and (not container_name or c.name == container_name)),
                None,
            )
            if matched is None:
                return False, "容器已重建或不存在，放弃过时的自动识别结果"
        elif container_name:
            matched = next((c for c in live_containers if c.name == container_name), None)
            if matched is None and live_containers:
                return False, "目标容器不存在，放弃自动识别结果"
        if matched is not None:
            live_ikey = container_image_key(matched)
            if image_id and live_ikey != image_id and str(getattr(matched, "image_id", "") or "") != image_id:
                return False, "容器镜像已变化，放弃过时的自动识别结果"
            eff_native_slug = image_slug(matched.image)
            live_slug_counts: dict[str, int] = {}
            live_image_counts: dict[str, int] = {}
            for c in live_containers:
                ns = image_slug(c.image)
                if ns:
                    live_slug_counts[ns] = live_slug_counts.get(ns, 0) + 1
                ik = container_image_key(c)
                live_image_counts[ik] = live_image_counts.get(ik, 0) + 1
            eff_exclusive = (
                not prefer_container
                and bool(eff_native_slug)
                and live_slug_counts.get(eff_native_slug, 0) == 1
                and live_image_counts.get(live_ikey, 0) == 1
            )

    assignments = mgr._assignments()
    container_assignments = mgr._container_assignments()
    skipped_slugs = mgr._auto_skipped_slugs()
    skipped_containers = mgr._auto_skipped_containers()
    if not allow_skipped:
        if (eff_native_slug and eff_native_slug in skipped_slugs) or (container_name in skipped_containers):
            return False, "已主动还原，跳过自动识别"
    if eff_exclusive:
        if not eff_native_slug:
            return False, "无原生镜像文件名"
        if eff_native_slug in assignments or (mgr._icons_dir() / f"{eff_native_slug}.png").is_file():
            return False, "目标已有图标"
        if not _detection_active(mgr, cls, stop, watcher_gen, require_auto_setting):
            return False, "自动识别任务已停止"
        mgr._write_icon(eff_native_slug, data, container=container_name, source=source, name=container_name)
        return True, "image"
    if container_name in container_assignments:
        return False, "已有容器独立图标"
    if not _detection_active(mgr, cls, stop, watcher_gen, require_auto_setting):
        return False, "自动识别任务已停止"
    mgr._write_container_icon(container_name, data, source=source, name=container_name)
    return True, "container"


def auto_detect_container(
    mgr: Any,
    cls: type,
    c: Any,
    *,
    slug_counts: dict[str, int],
    image_counts: dict[str, int],
    docker: DockerClient,
    assignments: dict[str, Any],
    container_assignments: dict[str, Any],
    skipped_slugs: dict[str, Any],
    skipped_containers: dict[str, Any],
    force: bool = False,
    allow_skipped: bool = False,
    include_convertible: bool = False,
    require_auto_setting: bool = False,
    watcher_gen: int | None = None,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """对单个容器尝试自动探测并应用图标（绝不覆盖已有图标、外部图标或主动还原目标）。"""
    has_label = any(str(c.labels.get(k) or "").strip() for k in _probe.ICON_LABEL_KEYS)
    if (c.state or "").lower() != "running" and not has_label:
        return {"container": c.name, "slug": c.slug, "status": "skipped", "reason": "容器未运行"}

    native_slug = image_slug(c.image)
    slug = str(c.slug or "")
    img_key = container_image_key(c)
    exclusive_image = bool(
        native_slug
        and slug_counts.get(native_slug, 0) == 1
        and image_counts.get(img_key, 0) == 1
    )

    if not allow_skipped and ((native_slug and native_slug in skipped_slugs) or c.name in skipped_containers):
        return {"container": c.name, "slug": slug, "status": "skipped", "reason": "已主动还原，跳过自动识别"}

    if exclusive_image:
        if native_slug in assignments:
            return {"container": c.name, "slug": native_slug, "status": "skipped", "reason": "已有自定义图标"}
        if (mgr._icons_dir() / f"{native_slug}.png").is_file():
            return {"container": c.name, "slug": native_slug, "status": "skipped", "reason": "已有系统/外部图标"}
    else:
        if c.name in container_assignments:
            return {"container": c.name, "slug": slug, "status": "skipped", "reason": "已有容器独立图标"}
        if native_slug and not has_label and (
            native_slug in assignments or (mgr._icons_dir() / f"{native_slug}.png").is_file()
        ):
            return {"container": c.name, "slug": native_slug, "status": "skipped", "reason": "共享镜像已有图标"}

    ckey = (str(c.id), str(c.image))
    now = time.monotonic()
    if not force:
        with _PROBE_COOLDOWN_LOCK:
            last_fail = cls._probe_cooldown.get(ckey)
        if last_fail is not None and now - last_fail < AUTO_PROBE_COOLDOWN:
            return {"container": c.name, "slug": slug, "status": "skipped", "reason": "近期探测未命中（冷却中）"}

    if not _watch_active(mgr, mgr.meta.id, stop):
        return {"container": c.name, "slug": slug, "status": "skipped", "reason": "功能已停用"}
    cands = _probe.probe_container_icons(
        c,
        docker,
        proxy_url=_icon_common.outbound_proxy_url(),
        png_only=not include_convertible,
        max_candidates=3,
    )
    cand = next((x for x in cands if x.png_data), None)
    if cand is None or not cand.png_data:
        with _PROBE_COOLDOWN_LOCK:
            cooldown = cls._probe_cooldown
            cooldown.pop(ckey, None)
            if len(cooldown) >= AUTO_PROBE_COOLDOWN_LIMIT:
                del cooldown[next(iter(cooldown))]
            cooldown[ckey] = time.monotonic()
        if include_convertible and cands:
            best_other = cands[0]
            return {
                "container": c.name,
                "container_id": c.id,
                "image_id": img_key,
                "slug": native_slug if exclusive_image else slug,
                "target": "image" if exclusive_image else "container",
                "status": "needs_convert",
                "origin": best_other.origin,
                "mime": best_other.mime,
                "source_url": best_other.source_url,
                "data_url": best_other.to_preview_dict()["data_url"],
            }
        return {"container": c.name, "slug": slug, "status": "miss", "reason": "未探测到可用的 PNG/ICO 图标"}

    with _PROBE_COOLDOWN_LOCK:
        cls._probe_cooldown.pop(ckey, None)
    src_tag = f"auto-{cand.origin}"
    try:
        ok_commit, target_kind = mgr._commit_auto_icon(
            container_name=c.name,
            slug=slug,
            native_slug=native_slug,
            exclusive_image=exclusive_image,
            data=cand.png_data,
            source=src_tag,
            allow_skipped=allow_skipped,
            require_auto_setting=require_auto_setting,
            container_id=str(c.id or ""),
            image_id=img_key,
            watcher_gen=watcher_gen, stop=stop,
        )
        if not ok_commit:
            return {"container": c.name, "slug": slug, "status": "skipped", "reason": target_kind}
        if target_kind == "image":
            assignments[native_slug] = {"source": src_tag, "container": c.name}
        else:
            container_assignments[c.name] = {"source": src_tag}
        return {
            "container": c.name,
            "slug": native_slug if target_kind == "image" else slug,
            "target": target_kind,
            "origin": cand.origin,
            "source_url": cand.source_url,
            "status": "applied",
        }
    except (ValueError, OSError, RuntimeError) as exc:
        LOG.warning("自动写入容器图标失败 %s：%s", c.name, exc)
        return {"container": c.name, "slug": slug, "status": "failed", "reason": str(exc)}


def auto_detect_once(
    mgr: Any,
    cls: type,
    *,
    container_ids: set[str] | None = None,
    force: bool = False,
    allow_skipped: bool = False,
    include_convertible: bool = False,
    stop: threading.Event | None = None,
    require_auto_setting: bool = False,
    watcher_gen: int | None = None,
) -> dict[str, Any]:
    """扫描本机容器，为尚未设图的自建容器自动识别并应用图标。"""
    def active() -> bool:
        return _detection_active(mgr, cls, stop, watcher_gen, require_auto_setting)

    if not active():
        return {"checked": 0, "applied": 0, "skipped": 0, "missed": 0, "items": [], "convertible": []}
    docker = mgr._docker()
    containers = mgr._containers(refresh=True)
    slug_counts: dict[str, int] = {}
    image_counts: dict[str, int] = {}
    for c in containers:
        nslug = image_slug(c.image)
        if nslug:
            slug_counts[nslug] = slug_counts.get(nslug, 0) + 1
        ikey = container_image_key(c)
        image_counts[ikey] = image_counts.get(ikey, 0) + 1

    cur_assignments = dict(mgr._assignments())
    for nslug, cnt in slug_counts.items():
        if not active():
            break
        if cnt > 1 and nslug in cur_assignments:
            entry = cur_assignments[nslug]
            if isinstance(entry, dict) and str(entry.get("source") or "").startswith("auto-"):
                try:
                    mgr._migrate_exclusive_auto_to_container(
                        nslug, entry, containers, stop=stop, watcher_gen=watcher_gen,
                        require_auto_setting=require_auto_setting,
                    )
                except Exception as exc:  # noqa: BLE001
                    LOG.debug("迁移共享镜像自动图标失败 %s：%s", nslug, exc)

    assignments = dict(mgr._assignments())
    container_assignments = dict(mgr._container_assignments())
    skipped_slugs = mgr._auto_skipped_slugs()
    skipped_containers = mgr._auto_skipped_containers()

    items: list[dict[str, Any]] = []
    convertible: list[dict[str, Any]] = []
    convertible_bytes = 0
    max_convertible_bytes = 6 * 1024 * 1024
    max_convertible_items = 10
    checked = 0
    applied = 0
    for c in containers:
        if not active():
            break
        if container_ids is not None and c.id not in container_ids and c.short_id not in container_ids:
            continue
        checked += 1
        res = mgr._auto_detect_container(
            c,
            slug_counts=slug_counts,
            image_counts=image_counts,
            docker=docker,
            assignments=assignments,
            container_assignments=container_assignments,
            skipped_slugs=skipped_slugs,
            skipped_containers=skipped_containers,
            force=force,
            allow_skipped=allow_skipped,
            include_convertible=include_convertible,
            require_auto_setting=require_auto_setting,
            watcher_gen=watcher_gen, stop=stop,
        )
        if res.get("status") == "needs_convert":
            durl = str(res.get("data_url") or "")
            if len(convertible) < max_convertible_items and convertible_bytes + len(durl) <= max_convertible_bytes:
                convertible.append(res)
                convertible_bytes += len(durl)
            items.append({k: v for k, v in res.items() if k != "data_url"})
        else:
            items.append(res)
        if res.get("status") == "applied":
            applied += 1
    return {
        "checked": checked,
        "applied": applied,
        "skipped": sum(1 for i in items if i.get("status") == "skipped"),
        "missed": sum(1 for i in items if i.get("status") == "miss"),
        "convertible": convertible,
        "items": items,
    }


def run_cache_worker(mgr: Any, source: str, stop: workers.Run,
                     cache_job: dict[str, Any], cache_lock: threading.Lock) -> None:
    """并发拉取图标库到本地缓存；已缓存的直接跳过。"""
    def active() -> bool:
        return workers.active(mgr.meta.id, stop)

    def fetch(name: str) -> bool | None:
        if not active():
            return None
        try:
            if lib.local_path(name) or lib.cache_path(source, name).exists():
                return True
            lib.ensure_cached(source, name, can_write=active)
            return True
        except (IconLibraryError, OSError, ValueError) as exc:
            if not active():
                return None
            LOG.debug("图标缓存失败 %s/%s：%s", source, name, exc)
            return False

    try:
        lib = mgr._library()
        names = lib.names(source)
        with ThreadPoolExecutor(max_workers=CACHE_WORKERS) as pool:
            for offset in range(0, len(names), CACHE_WORKERS):
                if not active():
                    break
                for ok in pool.map(fetch, names[offset:offset + CACHE_WORKERS]):
                    if ok is not None:
                        with cache_lock:
                            cache_job["done"] += 1
                            if not ok:
                                cache_job["failed"] += 1
    except Exception as exc:  # noqa: BLE001
        LOG.exception("图标库批量下载失败")
        with cache_lock:
            cache_job["message"] = f"下载中断：{exc}"
    finally:
        cancelled = not active()
        with cache_lock:
            cache_job["running"] = False
            cache_job["finished"] = time.time()
            if not cache_job["message"] and cancelled:
                cache_job["message"] = "下载已停止"
            elif not cache_job["message"]:
                failed = cache_job["failed"]
                cache_job["message"] = (
                    f"完成：{cache_job['done'] - failed} 个可用"
                    + (f"，{failed} 个失败" if failed else "")
                )
