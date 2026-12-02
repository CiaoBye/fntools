"""海报同步只读异常清单扫描、缓存分页与定向失败重试。"""
from __future__ import annotations

import re
import time
from collections import Counter
from typing import Any, Callable

from clients.emby import EmbyItem
from core import log as _log
from core import store as _store
from patches._media_sync.matcher import MEDIA_NOT_FOUND, entry_title
from patches._media_sync.scope import (SYNC_ITEM_TYPES, drop_list_duplicates,
                                       is_strm, path_parts)

EXCEPTION_CACHE_SECONDS = 45
EXCEPTION_REASONS = (
    "sync_failed", "season_failed", "scan_failed", "ambiguous", "unmatched",
    "outside_library", "duplicate", "strm", "no_image",
)
SEASON_FIELDS = "ImageTags,SeriesId,SeriesName,ParentId,IndexNumber"


def diagnostic_library(path: str, locations: list[tuple]) -> str:
    parts = path_parts(path)
    matches = [(len(prefix), name) for prefix, name in locations if parts[:len(prefix)] == prefix]
    depth = max((length for length, _ in matches), default=0)
    names = {name for length, name in matches if length == depth}
    return next(iter(names)) if len(names) == 1 else "未识别媒体库"


def exception_text(value: Any, cfg: dict) -> str:
    text = re.sub(r"(?i)([?&]api_key=)[^&\s]+", r"\1<已隐藏>", str(value or ""))
    for key in ("emby_token", "media_token", "webhook_token"):
        token = cfg.get(key)
        if token:
            text = text.replace(str(token), "<已隐藏>")
    return text[:600]


def recent_item_failures(state: dict) -> dict:
    result = state.get("last_result") or {}
    failures = {str(row["id"]): row for row in result.get("errors") or []
                if row.get("id") and row.get("error") != MEDIA_NOT_FOUND}
    failures.update(state.get("recent_item_errors") or {})
    return failures


def retry_kinds(
    item: EmbyItem,
    failure: dict,
    cfg: dict,
    state: dict,
    *,
    image_types_fn: Callable[[dict], tuple[list[str], list[str]]],
    baseline_tags_fn: Callable[[Any, Any], dict[str, str]],
) -> list[str]:
    kinds = [kind for kind in image_types_fn(cfg)[0] if item.has_image(kind)]
    reported = failure.get("images")
    if isinstance(reported, list):
        return [kind for kind in kinds if kind in reported]
    prefixes = {part.split(":", 1)[0].strip() for part in str(failure.get("error") or "").split(";")}
    from_error = [kind for kind in kinds if kind in prefixes]
    if from_error:
        return from_error
    tags = baseline_tags_fn((state.get("emby_tags") or {}).get(item.id), kinds)
    return [kind for kind in kinds if kind not in tags or tags[kind] != item.tag_of(kind)]


def scan_exceptions(sync: Any, cfg: dict, *, image_types_fn: Callable[[dict], tuple[list[str], list[str]]]) -> dict:
    emby, media = sync._emby(cfg), sync._media(cfg)
    if not cfg.get("media_token"):
        raise RuntimeError("未配置飞牛影视凭据，请先验证飞牛影视连接")
    media_ok, media_message = media.check_token()
    if not media_ok:
        raise RuntimeError(f"飞牛影视凭据无效：{media_message}")
    folders = emby.virtual_folders()
    scope = sync._library_scope(emby, media, folders)
    entries = sync.fetch_media_entries(media)
    inventory = emby.items(item_types=f"{SYNC_ITEM_TYPES},Season", limit=2000,
                           fields=f"Path,ProviderIds,BackdropImageTags,{SEASON_FIELDS}", strict=True)
    items = {item.id: item for item in inventory if item.item_type in SYNC_ITEM_TYPES.split(",")}
    seasons = {item.id: item.series_id for item in inventory if item.item_type == "Season"}
    _, duplicates = drop_list_duplicates(list(items.values()))
    duplicate_ids = {item.id for item in duplicates}
    locations = [(prefix, folder["name"]) for folder in folders
                 for path in folder.get("locations") or [] if (prefix := path_parts(path))]
    libraries = {folder["name"] for folder in folders}
    kinds, _ = image_types_fn(cfg)
    index = sync._matching_index(entries)
    rows = {}
    for item_id, item in items.items():
        row = {"id": item_id, "name": item.name, "type": item.item_type,
               "library": diagnostic_library(item.path, locations),
               "reason": "", "detail": "", "target": "", "target_guid": "", "retryable": False}
        if item_id in duplicate_ids:
            row.update(reason="duplicate", detail="榜单 STRM 与本地条目使用同一 TMDB ID，跳过榜单图片")
        elif is_strm(item):
            row.update(reason="strm", detail="跳过没有本地媒体副本的 STRM 条目")
        elif scope is not None and not scope.contains(item):
            row.update(reason="outside_library", detail="位于两边未对应的媒体库目录")
        elif not any(item.has_image(kind) for kind in kinds):
            row.update(reason="no_image", detail="Emby 侧没有已配置类型的图片")
        else:
            candidates = sync._matching_candidates(item, entries, index)
            target, reason = sync._match_media_item(item, media, entries=candidates, log_nonmatches=False)
            if target is None:
                row.update(reason="unmatched" if reason == MEDIA_NOT_FOUND else "ambiguous", detail=reason)
            else:
                row.update(target=entry_title(target),
                           target_guid=str(target.get("guid") or target.get("item_guid") or ""))
                if not row["target_guid"]:
                    row.update(reason="unmatched", detail="对应的飞牛影视条目没有可用的 ID")
        rows[item_id] = row
        libraries.add(row["library"])
    return {"items": items, "seasons": seasons, "rows": rows, "libraries": sorted(libraries),
            "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def exception_failures(sync: Any, snapshot: dict, state: dict, cfg: dict) -> list[dict]:
    result = state.get("last_result") or {}
    last_errors = (state.get("last_scan_errors") or []) + (result.get("errors") or [])
    rows = [{"id": "", "name": "同步扫描", "type": "", "library": "", "reason": "scan_failed",
             "detail": detail, "target": "", "target_guid": "", "retryable": False}
            for detail in dict.fromkeys(sync._exception_text(error.get("error"), cfg)
                                        for error in last_errors if not error.get("id"))]
    season_sources = {**snapshot["seasons"], **(result.get("season_failure_sources") or {})}
    for item_id, error in recent_item_failures(state).items():
        item = snapshot["items"].get(item_id)
        series_id = season_sources.get(item_id)
        is_season = series_id is not None or item_id in (state.get("season_tags") or {})
        row = snapshot["rows"].get(series_id if is_season else item_id, {})
        guid = "" if is_season else row.get("target_guid", "")
        recorded_guid = error.get("target_guid", "")
        can_retry = (not is_season and not error.get("conflict") and item is not None and bool(guid)
                     and (not recorded_guid or guid == recorded_guid)
                     and bool(state.get("enabled")) and cfg.get("sync_enabled") is not False
                     and bool(sync._retry_kinds(item, error, cfg, state)))
        rows.append({"id": item_id, "name": error.get("name") or row.get("name") or item_id,
                     "type": "Season" if is_season else row.get("type", error.get("type", "")),
                     "library": row.get("library", ""), "reason": "season_failed" if is_season else "sync_failed",
                     "detail": sync._exception_text(error.get("error"), cfg),
                     "target": "" if is_season else row.get("target", ""),
                     "target_guid": guid, "retryable": can_retry})
    return rows


def list_exceptions(sync: Any, body: dict, *, cache_seconds: int = EXCEPTION_CACHE_SECONDS) -> tuple[int, dict]:
    page, page_size = body.get("page", 1), body.get("page_size", 25)
    library, reason = body.get("library", ""), body.get("reason", "")
    if (type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 100
            or not isinstance(library, str) or not isinstance(reason, str)
            or (reason and reason not in EXCEPTION_REASONS)):
        return 400, {"ok": False, "error": "无效的分页或筛选条件"}
    if not sync._exception_scan_lock.acquire(blocking=False):
        return 200, {"ok": False, "busy": True, "error": "异常清单正在扫描，请稍后刷新"}
    cfg, warning = {}, ""
    try:
        cfg = _store.CONFIG.all()
        cache_key = tuple(cfg.get(key) for key in (
            "emby_url", "emby_token", "media_base", "media_token", "image_types"))
        now = time.monotonic()
        cached = sync._exception_cache
        if body.get("refresh") is True or cached is None or cached[0] != cache_key or cached[1] <= now:
            try:
                snapshot = sync._scan_exceptions(cfg)
                sync._exception_cache = (cache_key, time.monotonic() + cache_seconds, snapshot)
            except (RuntimeError, ValueError) as exc:
                warning = sync._exception_text(exc, cfg)
                if cached and cached[0] == cache_key:
                    snapshot = cached[2]
                    sync._exception_cache = (cache_key, 0, snapshot)
                else:
                    snapshot = {"items": {}, "seasons": {}, "rows": {}, "libraries": [], "scanned_at": ""}
        else:
            snapshot = cached[2]
    finally:
        sync._exception_scan_lock.release()
    state = _store.patch_state(sync.meta.id)
    rows = [row for row in snapshot["rows"].values() if row["reason"]]
    rows.extend(sync._exception_failures(snapshot, state, cfg))
    if warning:
        if not rows and not snapshot["scanned_at"]:
            return 200, {"ok": False, "error": warning}
        rows = [{**row, "retryable": False} for row in rows]
    rows = [row for row in rows if not library or row["library"] == library]
    counts = Counter(row["reason"] for row in rows)
    rows = [row for row in rows if not reason or row["reason"] == reason]
    priority = {name: pos for pos, name in enumerate(EXCEPTION_REASONS)}
    rows.sort(key=lambda row: (priority[row["reason"]], row["name"].casefold(), row["id"]))
    page = min(page, max(1, (len(rows) + page_size - 1) // page_size))
    start = (page - 1) * page_size
    return 200, {"ok": True, "rows": rows[start:start + page_size], "total": len(rows),
                 "page": page, "page_size": page_size, "libraries": snapshot["libraries"],
                 "counts": dict(counts), "checked": len(snapshot["items"]),
                 "scanned_at": snapshot["scanned_at"], "warning": warning}


def retry_exception(
    sync: Any,
    body: dict,
    *,
    lock_timeout: float,
    completed_types_fn: Callable[[EmbyItem, dict, list[str]], set[str]],
    log: Any = _log,
) -> tuple[int, dict]:
    item_id, target_guid = body.get("id"), body.get("target_guid")
    if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
           for value in (item_id, target_guid)):
        return 400, {"ok": False, "error": "无效的条目或目标 ID"}
    if not sync._webhook_lock.acquire(timeout=lock_timeout):
        return 409, {"ok": False, "error": "正在同步，请稍后再试"}
    cfg = {}
    try:
        cfg = _store.CONFIG.all()
        state = _store.patch_state(sync.meta.id)
        failure = recent_item_failures(state).get(item_id)
        if not state.get("enabled") or cfg.get("sync_enabled") is False:
            return 409, {"ok": False, "error": "请先启用海报同步"}
        if not failure or (failure.get("target_guid") or target_guid) != target_guid:
            return 409, {"ok": False, "error": "失败记录或目标已变化，请重新查看异常清单"}
        if failure.get("conflict"):
            return 409, {"ok": False, "error": "目标映射冲突，请在解决冲突后重新扫描"}
        emby, media = sync._emby(cfg), sync._media(cfg)
        item = emby.item(item_id)
        if item is None or item.id != item_id or not sync._in_scope([item], emby, media):
            return 409, {"ok": False, "error": "Emby 条目已不在允许同步的范围"}
        entries = sync.fetch_media_entries(media)
        target, _ = sync._match_media_item(item, media, entries=entries)
        current_guid = (target or {}).get("guid") or (target or {}).get("item_guid")
        if str(current_guid or "") != target_guid:
            return 409, {"ok": False, "error": "飞牛影视对应条目已变化，请重新查看异常清单"}
        kinds = sync._retry_kinds(item, failure, cfg, state)
        if not kinds:
            return 409, {"ok": False, "error": "失败图片类型已变化，或无法确认可重试的类型"}
        result = sync.sync_item(item, cfg=cfg, emby=emby, media=media, entries=entries,
                                image_types=kinds)
        sync._commit_item_tags(item, result, kinds)
        sync._record_item_outcome(item, result, kinds)
        sync._exception_cache = None
        ok = set(kinds) <= completed_types_fn(item, result, kinds) and not result.get("errors")
        log.audit("poster.sync.retry", patch=sync.meta.id, result="ok" if ok else "failed",
                  detail=f"Emby {item_id} → 飞牛 {target_guid}")
        return 200, {"ok": ok, "synced": result.get("synced") or [],
                     "errors": [sync._exception_text(error, cfg) for error in result.get("errors") or []],
                     "message": sync._exception_text(result.get("message"), cfg)}
    except (RuntimeError, ValueError) as exc:
        return 503, {"ok": False, "error": sync._exception_text(exc, cfg)}
    finally:
        sync._webhook_lock.release()
