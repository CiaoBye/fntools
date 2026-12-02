"""飞牛影视海报编辑表单构建、图片上传写入、读回校验与锁定管理。"""
from __future__ import annotations

import time
from typing import Any, Callable

from clients import image_format
from clients.emby import EmbyClient, shrink_to_limit
from clients.media import MEDIA_UPLOAD_MAX_BYTES, MediaClient
from core import log as _log
from core import store as _store
from patches._media_sync.helpers import upload_image_bytes
from patches._media_sync.matcher import entry_title

# 保存时要回传整个编辑表单；角色名过长的季会被影视拒绝。
SEASON_CREDIT_ROLE_MAX = 50

IMAGE_FIELD = {
    "Primary": "poster",
    "Backdrop": "backdrop",
    "Logo": "logo",
    "Thumb": "thumb",
    "Banner": "banner",
    "Art": "art",
    "Disc": "disc",
    "Box": "box",
}

IMAGE_FIELD_PLURAL = {
    "Primary": "posters",
    "Backdrop": "backdrops",
    "Logo": "logos",
    "Thumb": "thumbs",
}

DETAIL_ALLOW = {
    "item_guid", "is_official", "trim_id", "title", "overview", "rating",
    "content_rating", "credits", "genres", "production_countries",
    "air_date", "first_air_date", "last_air_date", "posters", "backdrops",
    "logos", "poster_list", "poster_type", "job_types_opts", "content_rating_opts",
    "title_locked", "overview_locked", "rating_locked", "content_rating_locked",
    "credits_locked", "genres_locked", "production_countries_locked",
    "air_date_locked", "first_air_date_locked", "last_air_date_locked",
    "posters_locked", "backdrops_locked", "logos_locked",
}


def image_suffix(data: bytes) -> str:
    """按魔数决定上传文件后缀（飞牛按扩展名推断 Content-Type）。"""
    return image_format.raster_extension(data, default=".png")


def build_save_payload(guid: str, itype: str, hash_path: str,
                       detail_data: dict | None, *, role_limit: int = 0) -> dict[str, Any]:
    """保留真实编辑表单及锁定状态，只覆盖选定图片；role_limit 用于截断过长的角色名。"""
    if not isinstance(detail_data, dict) or not detail_data:
        raise ValueError("未取得现有编辑字段，拒绝保存")
    field = IMAGE_FIELD_PLURAL.get(itype)
    if field not in {"posters", "backdrops", "logos"}:
        raise ValueError(f"当前影视编辑接口不支持 {itype} 图片字段")
    payload = {k: v for k, v in detail_data.items() if k in DETAIL_ALLOW}
    payload["item_guid"] = guid
    payload[field] = hash_path
    payload[field + "_locked"] = True
    if role_limit and isinstance(payload.get("credits"), list):
        payload["credits"] = [
            {**c, "role": c["role"][:role_limit].rstrip()}
            if isinstance(c, dict) and isinstance(c.get("role"), str)
            and len(c["role"]) > role_limit else c
            for c in payload["credits"]]
    return payload


def same_image(actual: Any, expected: str) -> bool:
    if not isinstance(actual, str) or not actual or not expected:
        return False
    return actual.lstrip("/") == expected.lstrip("/")


def fit_upload_limit(
    emby: EmbyClient,
    item_id: str,
    itype: str,
    tag: str,
    data: bytes | None,
    ctype: str,
    *,
    max_width: int,
    label: str = "",
    log: Any = _log,
    log_tag: str = "emby-poster-sync",
) -> tuple[bytes, str]:
    """图片超过飞牛上传上限（或原图超过下载上限）时让 Emby 转码重取，并记录结果。"""
    fitted, kind = shrink_to_limit(emby, item_id, itype, data, ctype, tag=tag,
                                   max_width=max_width, limit=MEDIA_UPLOAD_MAX_BYTES)
    if not fitted:
        log.warn(f"{label} 的 {itype} 转码重取失败：{kind}", tag=log_tag)
    elif len(fitted) > MEDIA_UPLOAD_MAX_BYTES:
        log.warn(f"{label} 的 {itype} 转码后仍超过飞牛上传上限（{len(fitted)} 字节）",
                 tag=log_tag)
    elif fitted is not data:
        orig = f"原图 {len(data)} 字节" if data else "原图超过下载上限"
        log.info(f"{label} 的 {itype} {orig}超过飞牛上传上限，"
                 f"已转码（{len(fitted)} 字节，{kind}）", tag=log_tag)
    return fitted, kind


def write_image(
    media: MediaClient,
    target: dict,
    itype: str,
    data: bytes,
    *,
    role_limit: int = 0,
    build_payload_fn: Callable[..., dict[str, Any]] = build_save_payload,
    same_image_fn: Callable[[Any, str], bool] = same_image,
    on_locked: Callable[[str, str, dict], None] | None = None,
    can_write: Callable[[], bool] | None = None,
) -> dict:
    """上传 Emby 实际图片并保存，读回确认后才返回成功。"""
    guid = target.get("guid") or target.get("item_guid") or ""
    if not guid:
        return {"ok": False, "stage": "detail", "error": "目标条目缺少 guid"}
    field = IMAGE_FIELD_PLURAL.get(itype)
    if field not in {"posters", "backdrops", "logos"}:
        return {"ok": False, "stage": "detail",
                "error": f"当前影视编辑接口不支持 {itype}，请从同步图片类型中移除"}
    if not data:
        return {"ok": False, "stage": "upload", "error": "没有可上传的图片"}
    if len(data) > MEDIA_UPLOAD_MAX_BYTES:
        return {"ok": False, "stage": "upload",
                "error": f"图片 {len(data) / 1_000_000:.1f}MB 超过飞牛影视 5MB 上传上限，"
                         f"Emby 转码后仍未达标"}
    try:
        if can_write is not None and not can_write():
            return {"ok": False, "stage": "cancelled", "error": "同步已取消"}
        uploaded = upload_image_bytes(media, data, item_guid=guid, image_type=itype,
                                      prefix="fntools-poster-", default_ext=".png")
        up = uploaded.data.get("data") if isinstance(uploaded.data, dict) else None
        hash_path = up.get("hash_path") if isinstance(up, dict) else None
        if not uploaded.ok or not isinstance(hash_path, str) or not hash_path:
            return {"ok": False, "stage": "upload",
                    "error": uploaded.error or "上传未返回 hash_path"}
        detail = media.get_edit_detail(guid)
        src = detail.data.get("data") if isinstance(detail.data, dict) else None
        if not detail.ok or not isinstance(src, dict) or not src:
            return {"ok": False, "stage": "detail",
                    "error": f"读取编辑字段失败：{detail.error or '空数据'}"}
        if not isinstance(src.get("title"), str) or field not in src:
            return {"ok": False, "stage": "detail", "error": "编辑详情缺少原始表单字段，拒绝写入"}
        if src.get("item_guid") and src["item_guid"] != guid:
            return {"ok": False, "stage": "detail", "error": "编辑详情与目标条目不一致"}
        payload = build_payload_fn(guid, itype, hash_path, src, role_limit=role_limit)
        lock_field = field + "_locked"
        added_lock = src.get(lock_field) is False and payload.get(lock_field) is True
        if can_write is not None and not can_write():
            return {"ok": False, "stage": "cancelled", "error": "同步已取消"}
        saved = media.save_edit_detail(payload)
        if not saved.ok:
            return {"ok": False, "stage": "save", "error": saved.error or "保存失败"}
        after = media.get_edit_detail(guid)
        current = after.data.get("data") if isinstance(after.data, dict) else None
        if not after.ok or not isinstance(current, dict):
            return {"ok": False, "stage": "verify", "error": "保存后无法读取编辑字段"}
        if current.get("item_guid") and current["item_guid"] != guid:
            return {"ok": False, "stage": "verify", "error": "保存后编辑详情与目标条目不一致"}
        if on_locked is not None and added_lock and current.get(lock_field) is True:
            try:
                on_locked(guid, field, target)
            except Exception as exc:
                return {"ok": False, "stage": "lock_record", "error": f"记录锁定条目失败：{exc}"}
        if not same_image_fn(current.get(field), hash_path):
            return {"ok": False, "stage": "verify",
                    "error": f"保存后 {field} 未指向上传图片"}
        return {"ok": True, "hash_path": hash_path, "field": field, "verified": True}
    except Exception as exc:
        return {"ok": False, "stage": "sync", "error": str(exc)}


def record_locked_target(patch_id: str, guid: str, field: str, target: dict,
                         *, log: Any = _log) -> None:
    """记下 FnTools 写入并锁定过哪个条目的哪个图片字段（供「解除锁定」使用）。"""
    try:
        with _store.STATE_LOCK:
            entry = (_store.patch_state(patch_id).get("locked_targets") or {}).get(guid) or {}
            fields = (entry.get("fields") or []) if entry.get("verified_transition") is True else []
            _store.update_patch_mapping(patch_id, "locked_targets", guid, {
                "name": entry_title(target), "fields": sorted(set(fields) | {field}),
                "verified_transition": True, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception as exc:
        log.warn(f"记录锁定条目失败：{exc}", tag=patch_id)
        raise


def unlock_locked(patch_id: str, media_factory: Callable[[dict], MediaClient], *,
                  guid: str = "", dry_run: bool = True, log: Any = _log) -> dict:
    """经官方 saveEditDetail 把 FnTools 同步时加的 *_locked 置为 false。"""
    st = _store.patch_state(patch_id)
    # 旧版记录也包含用户原有的锁，无法从中确定归属。
    records = {g: r for g, r in (st.get("locked_targets") or {}).items()
               if isinstance(r, dict) and r.get("verified_transition") is True}
    if guid:
        if guid not in records:
            return {"ok": False, "error": "该条目缺少可验证的 FnTools 加锁记录"}
        records = {guid: records[guid]}
    plan = [{"guid": g, "name": (r or {}).get("name", ""),
             "fields": [f for f in (r or {}).get("fields") or []
                        if f in {"posters", "backdrops", "logos"}]}
            for g, r in records.items()]
    if dry_run:
        return {"ok": True, "dry_run": True, "count": len(plan), "items": plan}
    if not plan:
        return {"ok": True, "unlocked": [], "errors": []}
    media = media_factory(_store.CONFIG.all())
    unlocked: list[dict] = []
    errors: list[dict] = []
    for row in plan:
        g = row["guid"]
        try:
            detail = media.get_edit_detail(g)
            src = detail.data.get("data") if isinstance(detail.data, dict) else None
            if not detail.ok or not isinstance(src, dict) or not isinstance(src.get("title"), str):
                raise RuntimeError(f"读取编辑字段失败：{detail.error or '空数据'}")
            if src.get("item_guid") and src["item_guid"] != g:
                raise RuntimeError("编辑详情与目标条目不一致")
            locked = [f for f in row["fields"] if src.get(f + "_locked") is True]
            if locked:
                payload = {k: v for k, v in src.items() if k in DETAIL_ALLOW}
                payload["item_guid"] = g
                for f in locked:
                    payload[f + "_locked"] = False
                saved = media.save_edit_detail(payload)
                if not saved.ok:
                    raise RuntimeError(saved.error or "保存失败")
                after = media.get_edit_detail(g)
                current = after.data.get("data") if isinstance(after.data, dict) else None
                if not after.ok or not isinstance(current, dict) or any(
                        current.get(f + "_locked") is True for f in locked):
                    raise RuntimeError("保存后读回仍为锁定")
            _store.update_patch_mapping(patch_id, "locked_targets", g, None)
            unlocked.append({"guid": g, "name": row["name"], "fields": locked})
        except Exception as exc:
            errors.append({"guid": g, "name": row["name"], "error": str(exc)})
    if unlocked:
        log.audit("poster.sync.unlock", patch=patch_id,
                  detail=f"解除 {len(unlocked)} 个条目的 FnTools 图片锁定")
    return {"ok": not errors, "unlocked": unlocked, "errors": errors}
