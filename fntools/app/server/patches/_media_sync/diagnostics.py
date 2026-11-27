"""Emby 海报同步的诊断、自测、双端条目对照与接口探查。"""
from __future__ import annotations

import json
from typing import Any

from clients import image_format
from clients.emby import EmbyFetchError
from clients.media import MEDIA_UPLOAD_MAX_BYTES
from core import store as _store
from patches._media_sync.helpers import download_emby_image_raw
from patches._media_sync.matcher import entry_title, trim_tmdb
from patches._media_sync.scope import SYNC_ITEM_TYPES, LibraryScopeError, is_syncable
from patches._media_sync.writer import image_suffix


def selftest(sync: Any, *, tmdb: str = "", write: bool = False) -> dict:
    """跑一遍同步链路并逐步汇报，默认 dry-run。"""
    if write and not tmdb:
        return {"ok": False, "error": "真实写入自测必须指定条目（tmdb）", "steps": []}
    steps: list[dict] = []
    cfg = _store.CONFIG.all()

    def step(name: str, ok: bool, detail: Any = "") -> None:
        steps.append({"step": name, "ok": bool(ok),
                      "detail": (str(detail)[:400] if detail else "")})

    emby = sync._emby(cfg)
    media = sync._media(cfg)

    ok, msg = emby.test()
    step("emby_connect", ok, msg)
    if not ok:
        return {"ok": False, "dry_run": not write, "steps": steps}

    tok_ok, tok_msg = media.check_token()
    step("media_token", tok_ok, tok_msg or "有效")
    if not tok_ok:
        return {"ok": False, "dry_run": not write, "steps": steps}

    entries = sync.fetch_media_entries(media)
    step("fetch_entries", bool(entries), f"{len(entries)} 个条目")
    if not entries:
        return {"ok": False, "dry_run": not write, "steps": steps}

    try:
        emby_items = sync._in_scope(emby.items(item_types=SYNC_ITEM_TYPES, limit=500, strict=True),
                                    emby, media)
    except (LibraryScopeError, EmbyFetchError) as exc:
        step("library_scope", False, exc)
        return {"ok": False, "dry_run": not write, "steps": steps}
    step("emby_items", bool(emby_items), f"{len(emby_items)} 个条目")
    target_item = None
    if tmdb:
        target_item = next((i for i in emby_items
                            if str(i.provider_ids.get("Tmdb") or "") == tmdb), None)
    if target_item is None and emby_items and not write:
        target_item = next((i for i in emby_items if i.has_image("Primary")),
                           emby_items[0])
    if target_item is None:
        step("pick_item", False, "没有可用条目")
        return {"ok": False, "dry_run": not write, "steps": steps}
    step("pick_item", True, f"{target_item.name} (tmdb={target_item.provider_ids.get('Tmdb')})")

    media_entry = sync._find_media_item(target_item, media, entries=entries)
    step("match_entry", bool(media_entry),
         entry_title(media_entry) if media_entry else "未匹配到影视条目")
    if not media_entry:
        return {"ok": False, "dry_run": not write, "steps": steps}
    guid = str(media_entry.get("guid") or "")

    tag = target_item.tag_of("Primary")
    max_width = int(cfg.get("max_width") or 2000)
    data, ctype, _ = download_emby_image_raw(
        emby, target_item.id, "Primary",
        tag=tag, max_width=max_width, fit_fn=sync._fit_upload_limit,
        label=target_item.name,
    )
    step("download_image", bool(data), f"{len(data) if data else 0} 字节 ctype={ctype}")
    if not data:
        return {"ok": False, "dry_run": not write, "steps": steps}
    raster = image_format.is_raster_image(data)
    step("image_format", raster, image_suffix(data) if raster else "非 JPG/PNG/WebP")
    if not raster:
        return {"ok": False, "dry_run": not write, "steps": steps}
    data, ctype = sync._fit_upload_limit(
        emby, target_item.id, "Primary", tag, data, ctype,
        max_width=max_width, label=target_item.name)
    if len(data) > MEDIA_UPLOAD_MAX_BYTES:
        step("upload_size_limit", False,
             f"图片 {len(data) / 1_000_000:.1f}MB 超过飞牛影视 5MB 上传上限，Emby 转码后仍未达标")
        return {"ok": False, "dry_run": not write, "steps": steps}

    if not write:
        detail = media.get_edit_detail(guid) if guid else None
        src = detail.data.get("data") if detail is not None and isinstance(detail.data, dict) else None
        readable = bool(detail is not None and detail.ok and isinstance(src, dict)
                        and isinstance(src.get("title"), str) and "posters" in src)
        step("read_edit_detail", readable,
             "编辑表单可读取（未上传、未保存）" if readable
             else f"读取编辑字段失败：{(detail.error if detail is not None else '') or '缺少 guid 或字段'}")
        return {"ok": readable, "dry_run": True, "guid": guid, "steps": steps}

    result = sync._write_image(media, media_entry, "Primary", data, cfg)
    step(result.get("stage") or "sync_and_verify", result.get("ok", False), result)
    if result.get("ok"):
        sync._commit_item_tags(target_item, {"synced": ["Primary"]}, ["Primary"])
    return {"ok": bool(result.get("ok")), "dry_run": False, "guid": guid, "steps": steps,
            "result": result}


def diagnose(sync: Any, limit: int = 30) -> dict:
    """检查 Emby 的条目能否在飞牛影视里找到对应项。"""
    cfg = _store.CONFIG.all()
    emby = sync._emby(cfg)
    media = sync._media(cfg)

    emby_ok, emby_msg = emby.test()
    if not emby_ok:
        return {"ok": False, "stage": "emby", "error": f"Emby 不可达：{emby_msg}"}

    if not cfg.get("media_token"):
        return {"ok": False, "stage": "media",
                "error": "未配置飞牛影视凭据，请先在面板「配置」页获取"}

    tok_ok, tok_msg = media.check_token()
    if not tok_ok:
        return {"ok": False, "stage": "media", "error": f"飞牛影视凭据无效：{tok_msg}"}

    try:
        scope = sync._library_scope(emby, media)
    except LibraryScopeError as exc:
        return {"ok": False, "stage": "libraries", "error": str(exc)}
    items = [i for i in emby.items(item_types=SYNC_ITEM_TYPES, limit=2000, strict=True)
             if is_syncable(i) and (scope is None or scope.contains(i))]
    if not items:
        return {"ok": False, "stage": "emby",
                "error": "Emby 中没有查到影片/剧集（检查媒体库路径与权限）"}

    entries = sync.fetch_media_entries(media)
    if not entries:
        return {"ok": False, "stage": "media",
                "error": "影视媒体库为空（是否还没扫描过媒体库？）"}

    sample = items[: max(1, min(limit, 200))]
    matched: list[dict] = []
    unmatched: list[dict] = []
    for it in sample:
        target, reason = sync._match_media_item(it, media, entries=entries)
        if target:
            matched.append({"name": it.name, "type": it.item_type,
                            "has_poster": it.has_image("Primary"),
                            "target": entry_title(target)})
        else:
            unmatched.append({"name": it.name, "type": it.item_type,
                              "tmdb": it.provider_ids.get("Tmdb", ""),
                              "path": it.path, "reason": reason})

    total = len(sample)
    rate = round(len(matched) / total * 100, 1) if total else 0.0
    with_poster = sum(1 for m in matched if m["has_poster"])
    return {
        "ok": True,
        "emby": {"server": emby_msg, "items_total": len(items), "sampled": total},
        "media": {"entries": len(entries)},
        "libraries": scope.summary() if scope else None,
        "matched": len(matched),
        "unmatched": len(unmatched),
        "match_rate": rate,
        "matched_with_poster": with_poster,
        "samples": {"matched": matched[:8], "unmatched": unmatched[:8]},
        "hint": ("看起来不错，可以启用同步了" if rate >= 80 else
                 "匹配率偏低。若两边媒体库路径不同，可尝试在补丁设置里把"
                 "「同步图片类型」先设成 Primary，并核对两边媒体库路径是否一致"),
    }


def compare_items(sync: Any, body: dict) -> dict:
    """并排对比：Emby 的 Tmdb ID ↔ 影视的 trim_id。"""
    cfg = _store.CONFIG.all()
    emby = sync._emby(cfg)
    media = sync._media(cfg)
    limit = int(body.get("limit") or 15)

    try:
        emby_items = sync._in_scope(emby.items(item_types=SYNC_ITEM_TYPES, limit=500, strict=True),
                                    emby, media)
    except (LibraryScopeError, EmbyFetchError) as exc:
        return {"ok": False, "error": str(exc)}
    entries = sync.fetch_media_entries(media)
    if not emby_items:
        return {"ok": False, "error": "Emby 未返回条目"}
    if not entries:
        return {"ok": False, "error": "影视未返回条目（item/list 为空）"}

    emby_tmdb = {str(i.provider_ids.get("Tmdb") or ""): i
                 for i in emby_items if i.provider_ids.get("Tmdb")}
    media_tmdb: dict[str, dict] = {}
    for e in entries:
        digits = trim_tmdb(e.get("trim_id"))
        if digits:
            media_tmdb[digits] = e

    both = sorted(set(emby_tmdb) & set(media_tmdb) - {""})
    only_emby = sorted(set(emby_tmdb) - set(media_tmdb) - {""})
    only_media = sorted(set(media_tmdb) - set(emby_tmdb) - {""})

    return {
        "ok": True,
        "emby_count": len(emby_items),
        "media_count": len(entries),
        "emby_with_tmdb": len(emby_tmdb),
        "media_with_trim_id": len(media_tmdb),
        "both": len(both),
        "only_emby": len(only_emby),
        "only_media": len(only_media),
        "sample_both": [
            {"tmdb": t, "emby": emby_tmdb[t].name,
             "emby_id": emby_tmdb[t].id,
             "has_poster": emby_tmdb[t].has_image("Primary"),
             "media_guid": media_tmdb[t].get("guid", ""),
             "media": entry_title(media_tmdb[t])}
            for t in both[:limit]
        ],
        "sample_only_emby": [
            {"tmdb": t, "emby": emby_tmdb[t].name} for t in only_emby[:limit]
        ],
        "sample_only_media": [
            {"trim_id": t, "media": entry_title(media_tmdb[t])}
            for t in only_media[:limit]
        ],
        "media_sample_raw": [
            {"guid": e.get("guid"), "title": entry_title(e),
             "trim_id": e.get("trim_id"), "type": e.get("type")}
            for e in entries[:limit]
        ],
    }


def probe_media_api(sync: Any) -> dict[str, Any]:
    """探查飞牛影视真实 API 返回结构。"""
    cfg = _store.CONFIG.all()
    media = sync._media(cfg)
    out: dict[str, Any] = {}
    for label, call in (
        ("item/list", lambda: media.libraries()),
        ("tag/list", lambda: media.request("/tag/list")),
    ):
        try:
            r = call()
            body_data = r.data
            preview = None
            if isinstance(body_data, dict):
                preview = {k: (v if not isinstance(v, (list, dict))
                               else f"<{type(v).__name__} len={len(v)}>")
                           for k, v in list(body_data.items())[:8]}
            out[label] = {"ok": r.ok, "status": r.status, "error": r.error,
                          "top_keys": list(body_data.keys()) if isinstance(body_data, dict) else None,
                          "preview": preview}
            if isinstance(body_data, dict):
                data = body_data.get("data")
                if isinstance(data, list) and data:
                    out[label]["sample_item_keys"] = (
                        list(data[0].keys()) if isinstance(data[0], dict) else None)
                    out[label]["sample_item"] = json.dumps(data[0], ensure_ascii=False)[:600]
                elif isinstance(data, dict):
                    out[label]["data_keys"] = list(data.keys())[:12]
                    lst = data.get("list")
                    if isinstance(lst, list) and lst:
                        out[label]["list_len"] = len(lst)
                        out[label]["list_item_keys"] = (
                            list(lst[0].keys()) if isinstance(lst[0], dict) else None)
                        out[label]["first_item"] = json.dumps(lst[0], ensure_ascii=False)[:2400]
                    first = next((v for v in data.values() if isinstance(v, list) and v), None)
                    if first and not isinstance(first[0], dict):
                        out[label]["nested_list_len"] = len(first)
        except Exception as exc:
            out[label] = {"error": str(exc)}
    return out
