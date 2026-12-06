"""Emby 客户端：媒体项查询、图片下载与 Webhook 解析。"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from clients import http_ipv4, image_format

IMAGE_TYPES = ("Primary", "Backdrop", "Logo", "Thumb", "Banner", "Art", "Disc", "Box")
MAX_IMAGE_BYTES = 25 * 1024 * 1024
_MAX_JSON_BYTES = 32 * 1024 * 1024
_READ_CHUNK = 256 * 1024
OVERSIZE_RETRY_QUALITIES = (90, 75, 60)

_is_loopback_url = http_ipv4.is_loopback_url
_sanitize_error = http_ipv4.sanitize_error_text
is_raster_image = image_format.is_raster_image

EVENT_ALIASES = {
    "item.updated": "ItemUpdated", "itemupdated": "ItemUpdated",
    "library.new": "ItemAdded", "item.added": "ItemAdded", "itemadded": "ItemAdded",
}


def is_safe_emby_path_segment(value: str | int) -> bool:
    if isinstance(value, bool):
        return False
    seg = str(value) if isinstance(value, (str, int)) else ""
    return seg not in {".", ".."} and bool(re.fullmatch(r"[A-Za-z0-9_.~-]+", seg))


def is_oversize_error(msg: str) -> bool:
    text = str(msg or "")
    return "图片超过" in text and ("MB" in text or "上限" in text)


def shrink_to_limit(emby: Any, item_id: str, image_type: str, data: bytes | None, ctype: str, *,
                    tag: str, max_width: int, limit: int, max_bytes: int | None = None) -> tuple[bytes, str]:
    if data is not None and len(data) <= limit:
        return data, ctype
    fmt, best, best_type = ("webp" if image_type == "Logo" else "jpg"), data or b"", ctype
    extra = {"max_bytes": max_bytes} if max_bytes is not None else {}
    for quality in OVERSIZE_RETRY_QUALITIES:
        smaller, kind = emby.download_image(item_id, image_type, tag=tag, max_width=max_width, quality=quality, fmt=fmt, **extra)
        if not smaller or not is_raster_image(smaller):
            continue
        if not best or len(smaller) < len(best):
            best, best_type = smaller, kind
        if len(best) <= limit:
            break
    return best, best_type


class EmbyFetchError(RuntimeError):
    pass


@dataclass
class EmbyItem:
    id: str
    name: str = ""
    item_type: str = ""
    path: str = ""
    image_tags: dict[str, str] = field(default_factory=dict)
    backdrop_tags: list[str] = field(default_factory=list)
    provider_ids: dict[str, str] = field(default_factory=dict)
    series_id: str = ""
    series_name: str = ""
    parent_id: str = ""
    index_number: int | None = None
    parent_index_number: int | None = None

    @classmethod
    def from_api(cls, raw: dict) -> "EmbyItem":
        return cls(
            id=str(raw.get("Id", "")), name=raw.get("Name", "") or "", item_type=raw.get("Type", "") or "",
            path=raw.get("Path", "") or "", image_tags=raw.get("ImageTags") or {},
            backdrop_tags=raw.get("BackdropImageTags") or [], provider_ids=raw.get("ProviderIds") or {},
            series_id=str(raw.get("SeriesId", "") or ""), series_name=raw.get("SeriesName", "") or "",
            parent_id=str(raw.get("ParentId", "") or ""), index_number=raw.get("IndexNumber"),
            parent_index_number=raw.get("ParentIndexNumber"),
        )

    def has_image(self, image_type: str = "Primary") -> bool:
        return bool(self.backdrop_tags if image_type == "Backdrop" else self.image_tags.get(image_type))

    def tag_of(self, image_type: str = "Primary") -> str:
        return (self.backdrop_tags[0] if self.backdrop_tags else "") if image_type == "Backdrop" else self.image_tags.get(image_type, "")

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "type": self.item_type, "path": self.path,
            "image_tags": self.image_tags, "backdrop_tags": self.backdrop_tags,
            "providers": self.provider_ids, "series_id": self.series_id,
            "series_name": self.series_name, "parent_id": self.parent_id,
            "index_number": self.index_number, "parent_index_number": self.parent_index_number,
        }


@dataclass
class WebhookEvent:
    event: str
    item_id: str = ""
    item_type: str = ""
    name: str = ""
    path: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def affected_types(self) -> list[str]:
        if self.item_type in ("Movie", "Series", "BoxSet", "Season"):
            return ["Primary", "Backdrop", "Logo", "Thumb", "Banner", "Art", "Disc"]
        return ["Primary", "Backdrop", "Thumb"]


def parse_webhook(payload: dict) -> WebhookEvent | None:
    if not isinstance(payload, dict):
        return None
    event = str(payload.get("Event") or payload.get("event") or payload.get("NotificationType") or payload.get("type") or "")
    item = payload.get("Item") or payload.get("item")
    item = item if isinstance(item, dict) else {}
    item_id = str(item.get("Id") or payload.get("ItemId") or payload.get("item_id") or "")
    if not item_id and not event:
        return None
    return WebhookEvent(
        event=EVENT_ALIASES.get(event.lower(), event), item_id=item_id,
        item_type=str(item.get("Type") or payload.get("ItemType") or payload.get("type") or ""),
        name=str(item.get("Name") or payload.get("Name") or ""),
        path=str(item.get("Path") or payload.get("Path") or ""), raw=payload,
    )


class EmbyClient:
    PROBE_TIMEOUT = 3

    def __init__(self, base: str, token: str = "", *, timeout: int = 30, user_id: str = "", probe_timeout: int | None = None):
        self.base, self.token, self.timeout, self.user_id = base.rstrip("/"), token, timeout, user_id
        self.probe_timeout = self.PROBE_TIMEOUT if probe_timeout is None else probe_timeout

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json", **({"X-Emby-Token": self.token} if self.token else {})}

    def _open(self, req: urllib.request.Request, *, timeout: float | None = None):
        return http_ipv4.open_same_origin_request(
            req, timeout=self.timeout if timeout is None else timeout,
            loopback_no_proxy=_is_loopback_url(self.base), err_cls=EmbyFetchError, err_msg="Emby 请求被跨源重定向，已拒绝",
        )

    def api(self, path: str, params: dict | None = None, timeout: float | None = None) -> tuple[bool, Any, str]:
        q = {**(params or {}), **({"api_key": self.token} if self.token else {})}
        url = f"{self.base}{path}" + (f"?{urllib.parse.urlencode(q)}" if q else "")
        try:
            with self._open(urllib.request.Request(url, headers=self._headers()), timeout=timeout) as resp:
                raw = resp.read(_MAX_JSON_BYTES + 1)
                if len(raw) > _MAX_JSON_BYTES:
                    return False, None, "Emby 响应体超过上限"
                return True, json.loads(raw.decode("utf-8")), ""
        except urllib.error.HTTPError as exc:
            exc.close()
            return False, None, f"HTTP {exc.code}"
        except Exception as exc:
            return False, None, _sanitize_error(exc, self.token)

    def system_info(self) -> tuple[bool, dict, str]: return self.api("/System/Info")

    def server_name(self) -> str:
        ok, data, _ = self.api("/System/Info/Public")
        return data.get("ServerName", "") if ok and isinstance(data, dict) else ""

    def item(self, item_id: str, *, fields: str = "Path,ImageTags,ProviderIds,SeriesId,SeriesName,ParentId,IndexNumber,ParentIndexNumber,BackdropImageTags") -> EmbyItem | None:
        if not is_safe_emby_path_segment(item_id) or (self.user_id and not is_safe_emby_path_segment(self.user_id)):
            return None
        path, params = f"/Items/{item_id}", {"Fields": fields}
        ok, data, _ = self.api(f"/Users/{self.user_id}{path}" if self.user_id else path, params)
        if not ok or not isinstance(data, dict):
            ok, data, _ = self.api(path, params)
        if ok and isinstance(data, dict):
            return EmbyItem.from_api(data)
        try:
            return next((it for it in self.items(item_types="Movie,Series,BoxSet", limit=2000, fields=fields, strict=True) if it.id == str(item_id)), None)
        except EmbyFetchError:
            return None

    def items(self, *, recursive: bool = True, item_types: str = "", limit: int = 500,
              fields: str = "Path,ImageTags,ProviderIds", strict: bool = False) -> list[EmbyItem]:
        params: dict[str, Any] = {"Recursive": str(recursive).lower(), "Limit": limit, "Fields": fields}
        if item_types:
            params["IncludeItemTypes"] = item_types
        collected, seen_ids, total = [], set(), None
        for _ in range(1000 if strict else 1):
            if strict:
                params["StartIndex"] = len(collected)
            ok, data, _ = self.api("/Items", params)
            if not (ok and isinstance(data, dict) and isinstance(data.get("Items"), list)):
                if strict:
                    raise EmbyFetchError("Emby 媒体列表请求失败或响应格式异常")
                return []
            batch = data["Items"]
            if not strict:
                return [EmbyItem.from_api(x) for x in batch if isinstance(x, dict)]
            if any(not isinstance(x, dict) or not x.get("Id") for x in batch):
                raise EmbyFetchError("Emby 媒体列表中包含无效条目")
            reported = data.get("TotalRecordCount")
            if reported is not None:
                if isinstance(reported, bool) or not isinstance(reported, int) or reported < 0:
                    raise EmbyFetchError("Emby 媒体总数格式异常，已保留原同步基线")
                if total is not None and reported != total:
                    raise EmbyFetchError("Emby 媒体库在扫描期间发生变化，已保留原同步基线")
                total = reported
            if not batch:
                if total is not None and len(collected) < total:
                    raise EmbyFetchError("Emby 媒体列表未完整返回，已保留原同步基线")
                return collected
            for raw in batch:
                item = EmbyItem.from_api(raw)
                if item.id in seen_ids:
                    raise EmbyFetchError("Emby 分页返回了重复条目，已保留原同步基线")
                seen_ids.add(item.id)
                collected.append(item)
            if total is not None and len(collected) >= total:
                if len(collected) > total:
                    raise EmbyFetchError("Emby 媒体总数与返回条目不一致")
                return collected
        raise EmbyFetchError("Emby 媒体列表分页过多，已保留原同步基线")

    def virtual_folders(self) -> list[dict]:
        ok, folders, err = self.api("/Library/VirtualFolders")
        if not ok or not isinstance(folders, list):
            raise EmbyFetchError(f"读取 Emby 媒体库失败：{err or '响应格式异常'}")
        out = []
        for f in folders:
            if not isinstance(f, dict):
                raise EmbyFetchError("Emby 媒体库列表包含非对象条目")
            if not isinstance(raw_name := f.get("Name"), str) or not raw_name.strip():
                raise EmbyFetchError("Emby 媒体库列表条目缺少有效 Name")
            raw_locs = f.get("Locations")
            if raw_locs is None:
                locs: list[str] = []
            elif isinstance(raw_locs, list):
                if any(not isinstance(x, str) or not x.strip() for x in raw_locs):
                    raise EmbyFetchError("Emby 媒体库 Locations 包含无效路径")
                locs = list(raw_locs)
            else:
                raise EmbyFetchError("Emby 媒体库 Locations 字段格式异常")
            out.append({"name": raw_name.strip(), "locations": locs})
        return out

    def library_covers(self) -> list[dict]:
        ok, folders, err = self.api("/Library/VirtualFolders")
        if not ok or not isinstance(folders, list):
            raise EmbyFetchError(f"读取 Emby 媒体库失败：{err or '响应格式异常'}")
        libs = [{"name": str(f["Name"]), "id": str(f["ItemId"])} for f in folders if isinstance(f, dict) and f.get("Name") and f.get("ItemId")]
        if not libs:
            return []
        ok, data, err = self.api("/Items", {"Ids": ",".join(x["id"] for x in libs), "Fields": "ImageTags"})
        if not ok or not isinstance(data, dict) or not isinstance(data.get("Items"), list):
            raise EmbyFetchError(f"读取 Emby 媒体库封面失败：{err or '响应格式异常'}")
        tags = {str(i.get("Id")): str((i.get("ImageTags") or {}).get("Primary") or "") for i in data["Items"] if isinstance(i, dict)}
        for lib in libs:
            lib["tag"] = tags.get(lib["id"], "")
        return libs

    def image_url(self, item_id: str, image_type: str = "Primary", *, tag: str = "", max_width: int = 2000, quality: int = 90, fmt: str = "") -> str:
        if not is_safe_emby_path_segment(item_id) or not is_safe_emby_path_segment(image_type):
            raise ValueError("无效的 Emby 条目 ID 或图片类型")
        q: dict[str, Any] = {"maxWidth": max_width, "quality": quality}
        if tag: q["tag"] = tag
        if fmt: q["format"] = fmt
        if self.token: q["api_key"] = self.token
        return f"{self.base}/Items/{item_id}/Images/{image_type}?{urllib.parse.urlencode(q)}"

    def download_image(self, item_id: str, image_type: str = "Primary", *, tag: str = "", max_width: int = 2000,
                       quality: int = 90, max_bytes: int = MAX_IMAGE_BYTES, fmt: str = "") -> tuple[bytes | None, str]:
        try:
            url = self.image_url(item_id, image_type, tag=tag, max_width=max_width, quality=quality, fmt=fmt)
            with self._open(urllib.request.Request(url, headers=self._headers())) as resp:
                ctype = resp.headers.get("Content-Type", "") or ""
                if not ctype.split(";", 1)[0].strip().lower().startswith("image/"):
                    return None, f"Emby 返回的不是图片（{ctype or '未知类型'}）"
                length = resp.headers.get("Content-Length")
                if length and str(length).isdigit() and int(length) > max_bytes:
                    return None, f"图片超过 {max_bytes // (1024 * 1024)}MB，已跳过"
                chunks, total = [], 0
                while chunk := resp.read(min(_READ_CHUNK, max_bytes + 1 - total)):
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > max_bytes:
                        return None, f"图片超过 {max_bytes // (1024 * 1024)}MB，已跳过"
                return b"".join(chunks), ctype
        except Exception as exc:
            return None, _sanitize_error(exc, self.token)

    def test(self) -> tuple[bool, str]:
        ok, data, err = self.api("/System/Info", timeout=self.probe_timeout)
        if not ok:
            return False, err or "连接失败"
        return True, f"{(data or {}).get('ServerName', '')} {(data or {}).get('Version', '')}".strip()

    def api_post(self, path: str, body: dict | None = None) -> tuple[bool, Any, str]:
        url = f"{self.base}{path}"
        if self.token:
            url += ("&" if "?" in url else "?") + "api_key=" + urllib.parse.quote(self.token, safe="")
        headers = {**self._headers(), "Content-Type": "application/json"}
        req = urllib.request.Request(url, data=json.dumps(body or {}).encode("utf-8"), headers=headers, method="POST")
        try:
            with self._open(req) as resp:
                raw = resp.read(_MAX_JSON_BYTES + 1)
                if len(raw) > _MAX_JSON_BYTES:
                    return False, None, "Emby 响应体超过上限"
                return True, json.loads(raw.decode("utf-8")) if raw else {}, ""
        except urllib.error.HTTPError as exc:
            exc.close()
            return False, None, f"HTTP {exc.code}"
        except Exception as exc:
            return False, None, _sanitize_error(exc, self.token)

    @staticmethod
    def _hook_token_suffix(webhook_url: str) -> str:
        path, marker = urllib.parse.urlsplit(webhook_url).path, "/hook/emby/"
        if marker not in path:
            return ""
        tok = path.split(marker, 1)[1].strip("/")
        return f"{marker}{tok}" if tok else ""

    def ensure_webhook(self, webhook_url: str, *, can_write: Callable[[], bool] | None = None) -> tuple[bool, str]:
        if not self.base or not self.token or not webhook_url:
            return False, "Emby 连接参数未就绪"
        try:
            ok, data, _ = self.api("/Plugins/Webhooks/Configuration")
            if ok and isinstance(data, dict):
                hooks = data.get("Hooks") or []
                if not isinstance(hooks, list):
                    return False, "Emby Webhooks 插件配置结构无法识别，已使用定时轮询自动对齐"
                suffix = self._hook_token_suffix(webhook_url)
                kept = [h for h in hooks if not (isinstance(h, dict) and suffix and (u := str(h.get("Url") or "")) != webhook_url and urllib.parse.urlsplit(u).path.rstrip("/") == suffix)]
                removed = len(hooks) - len(kept)
                exists = any(isinstance(h, dict) and h.get("Url") == webhook_url for h in kept)
                if not exists:
                    kept.append({"Url": webhook_url, "Events": ["item.updated", "library.new", "item.added"]})
                if removed or not exists:
                    if can_write is not None and not can_write():
                        return False, "Webhook 注册已取消"
                    data["Hooks"] = kept
                    p_ok, _, err = self.api_post("/Plugins/Webhooks/Configuration", data)
                    if not p_ok:
                        return False, err
                    note = f"（已移除 {removed} 个旧地址）" if removed else ""
                    return True, ("已自动注册 Webhook 到 Emby" if not exists else "Emby Webhook 已就绪") + note
                return True, "Emby Webhook 已就绪"
        except Exception as exc:
            return False, str(exc)
        return False, "未启用 Emby Webhooks 插件，已使用定时轮询自动对齐"
