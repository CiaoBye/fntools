"""Emby 客户端。

职责：
* 查询媒体项（含图片版本标记 ImageTags —— 这是"海报是否变了"的可靠依据）
* 下载指定类型、指定尺寸的图片
* 解析 Emby Webhooks 插件推送的事件

Emby 的图片 URL 形如：
    {base}/Items/{id}/Images/{Type}?maxWidth=2000&tag={tag}
带 tag 可以精确命中某个版本，避免拿到旧缓存。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

IMAGE_TYPES = ("Primary", "Backdrop", "Logo", "Thumb", "Banner", "Art", "Disc", "Box")

# Emby Webhooks 插件可能推送的事件名（不同版本大小写不一）
EVENT_ALIASES = {
    "item.updated": "ItemUpdated",
    "itemupdated": "ItemUpdated",
    "library.new": "ItemAdded",
    "item.added": "ItemAdded",
    "itemadded": "ItemAdded",
}


class EmbyFetchError(RuntimeError):
    """An Emby library request failed; callers must retain their old baseline."""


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
            id=str(raw.get("Id", "")),
            name=raw.get("Name", "") or "",
            item_type=raw.get("Type", "") or "",
            path=raw.get("Path", "") or "",
            image_tags=raw.get("ImageTags") or {},
            backdrop_tags=raw.get("BackdropImageTags") or [],
            provider_ids=raw.get("ProviderIds") or {},
            series_id=str(raw.get("SeriesId", "") or ""),
            series_name=raw.get("SeriesName", "") or "",
            parent_id=str(raw.get("ParentId", "") or ""),
            index_number=raw.get("IndexNumber"),
            parent_index_number=raw.get("ParentIndexNumber"),
        )

    def has_image(self, image_type: str = "Primary") -> bool:
        if image_type == "Backdrop":
            return bool(self.backdrop_tags)
        return bool(self.image_tags.get(image_type))

    def tag_of(self, image_type: str = "Primary") -> str:
        if image_type == "Backdrop":
            return self.backdrop_tags[0] if self.backdrop_tags else ""
        return self.image_tags.get(image_type, "")

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "type": self.item_type, "path": self.path,
            "image_tags": self.image_tags, "backdrop_tags": self.backdrop_tags,
            "providers": self.provider_ids, "series_id": self.series_id,
            "series_name": self.series_name, "parent_id": self.parent_id,
            "index_number": self.index_number,
            "parent_index_number": self.parent_index_number,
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
        """该事件涉及哪些图片类型（用于决定同步范围）。"""
        if self.item_type in ("Movie", "Series", "BoxSet", "Season"):
            return ["Primary", "Backdrop", "Logo", "Thumb", "Banner", "Art", "Disc"]
        return ["Primary", "Backdrop", "Thumb"]


def parse_webhook(payload: dict) -> WebhookEvent | None:
    """解析 Emby Webhooks 推送体，兼容几种常见结构。"""
    if not isinstance(payload, dict):
        return None

    event = str(payload.get("Event") or payload.get("event")
                or payload.get("NotificationType") or payload.get("type") or "")
    normalized = EVENT_ALIASES.get(event.lower(), event)

    item = payload.get("Item") or payload.get("item") or {}
    if not isinstance(item, dict):
        item = {}

    item_id = str(item.get("Id") or payload.get("ItemId") or payload.get("item_id") or "")
    item_type = str(item.get("Type") or payload.get("ItemType") or payload.get("type") or "")
    name = str(item.get("Name") or payload.get("Name") or "")
    path = str(item.get("Path") or payload.get("Path") or "")

    if not item_id and not event:
        return None
    return WebhookEvent(event=normalized, item_id=item_id, item_type=item_type,
                        name=name, path=path, raw=payload)


class EmbyClient:
    #: 连通性探测的超时。刻意远小于 `timeout`：
    #: 补丁的 `check()` 会在**服务启动路径**上同步执行，若 Emby 离线或地址不可达，
    #: 30 秒的连接超时会让服务整整 30 秒不监听端口 ——
    #: 前端 iframe 表现为打不开或白屏，用户以为应用坏了。
    #: 探测只回答「能不能连上」，3 秒足够；真正同步图片仍走完整的 `timeout`。
    PROBE_TIMEOUT = 3

    def __init__(self, base: str, token: str = "", *, timeout: int = 30,
                 user_id: str = "", probe_timeout: int | None = None):
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.probe_timeout = self.PROBE_TIMEOUT if probe_timeout is None else probe_timeout
        self.user_id = user_id

    # ---- 基础请求 -----------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/json"}
        if self.token:
            h["X-Emby-Token"] = self.token
        return h

    def api(self, path: str, params: dict | None = None,
            timeout: float | None = None) -> tuple[bool, Any, str]:
        q = dict(params or {})
        if self.token:
            q["api_key"] = self.token
        url = f"{self.base}{path}"
        if q:
            url += "?" + urllib.parse.urlencode(q)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout if timeout is None else timeout) as resp:
                return True, json.loads(resp.read().decode("utf-8")), ""
        except urllib.error.HTTPError as exc:
            return False, None, f"HTTP {exc.code}"
        except Exception as exc:
            return False, None, str(exc)

    # ---- 查询 ---------------------------------------------------------------
    def system_info(self) -> tuple[bool, dict, str]:
        return self.api("/System/Info")

    def server_name(self) -> str:
        ok, data, _ = self.api("/System/Info/Public")
        if ok and isinstance(data, dict):
            return data.get("ServerName", "")
        return ""

    def item(self, item_id: str, *, fields: str = "Path,ImageTags,ProviderIds,SeriesId,"
                                                  "SeriesName,ParentId,IndexNumber,"
                                                  "ParentIndexNumber,BackdropImageTags") -> EmbyItem | None:
        ok, data, _ = self.api(f"/Users/{self.user_id}/Items/{item_id}" if self.user_id
                               else f"/Items/{item_id}", {"Fields": fields})
        if not ok or not isinstance(data, dict):
            ok, data, _ = self.api(f"/Items/{item_id}", {"Fields": fields})
        if ok and isinstance(data, dict):
            return EmbyItem.from_api(data)
        # 部分 Emby 实例允许列表查询，却对单条 /Items/<id> 返回 404。
        # Webhook 和单条同步仍需按 ID 定位，沿用轮询已验证可用的完整列表。
        try:
            return next((item for item in self.items(
                item_types="Movie,Series,BoxSet", limit=2000,
                fields=fields, strict=True)
                if item.id == str(item_id)), None)
        except EmbyFetchError:
            pass
        return None

    def items(self, *, recursive: bool = True, item_types: str = "",
              limit: int = 500, fields: str = "Path,ImageTags,ProviderIds",
              strict: bool = False) -> list[EmbyItem]:
        params: dict[str, Any] = {"Recursive": str(recursive).lower(), "Limit": limit,
                                  "Fields": fields}
        if item_types:
            params["IncludeItemTypes"] = item_types
        collected: list[EmbyItem] = []
        seen_ids: set[str] = set()
        total: int | None = None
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
            if isinstance(reported, int):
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
            if total is None and len(batch) < limit:
                return collected
        raise EmbyFetchError("Emby 媒体列表分页过多，已保留原同步基线")

    def virtual_folders(self) -> list[dict]:
        """媒体库（虚拟文件夹）及其目录：[{name, locations}]。"""
        ok, folders, err = self.api("/Library/VirtualFolders")
        if not ok or not isinstance(folders, list):
            raise EmbyFetchError(f"读取 Emby 媒体库失败：{err or '响应格式异常'}")
        return [{"name": str(f.get("Name") or ""),
                 "locations": [str(x) for x in (f.get("Locations") or []) if x]}
                for f in folders if isinstance(f, dict) and f.get("Name")]

    def library_covers(self) -> list[dict]:
        """媒体库（虚拟文件夹）及其 Primary 封面标记：[{name, id, tag}]；tag 为空表示无封面。"""
        ok, folders, err = self.api("/Library/VirtualFolders")
        if not ok or not isinstance(folders, list):
            raise EmbyFetchError(f"读取 Emby 媒体库失败：{err or '响应格式异常'}")
        libs = [{"name": str(f.get("Name") or ""), "id": str(f.get("ItemId") or "")}
                for f in folders if isinstance(f, dict) and f.get("Name") and f.get("ItemId")]
        if not libs:
            return []
        ok, data, err = self.api("/Items", {"Ids": ",".join(x["id"] for x in libs),
                                            "Fields": "ImageTags"})
        if not ok or not isinstance(data, dict) or not isinstance(data.get("Items"), list):
            raise EmbyFetchError(f"读取 Emby 媒体库封面失败：{err or '响应格式异常'}")
        tags = {str(i.get("Id")): str((i.get("ImageTags") or {}).get("Primary") or "")
                for i in data["Items"] if isinstance(i, dict)}
        for lib in libs:
            lib["tag"] = tags.get(lib["id"], "")
        return libs

    def image_url(self, item_id: str, image_type: str = "Primary", *,
                  tag: str = "", max_width: int = 2000, quality: int = 90) -> str:
        q: dict[str, Any] = {"maxWidth": max_width, "quality": quality}
        if tag:
            q["tag"] = tag
        if self.token:
            q["api_key"] = self.token
        return f"{self.base}/Items/{item_id}/Images/{image_type}?" + urllib.parse.urlencode(q)

    def download_image(self, item_id: str, image_type: str = "Primary", *,
                       tag: str = "", max_width: int = 2000,
                       quality: int = 90) -> tuple[bytes | None, str]:
        url = self.image_url(item_id, image_type, tag=tag, max_width=max_width, quality=quality)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read(), resp.headers.get("Content-Type", "")
        except Exception as exc:
            return None, str(exc)

    def test(self) -> tuple[bool, str]:
        """连通性探测：使用短超时，避免拖慢服务启动与补丁状态检查。"""
        ok, data, err = self.api("/System/Info", timeout=self.probe_timeout)
        if not ok:
            return False, err or "连接失败"
        name = (data or {}).get("ServerName", "")
        ver = (data or {}).get("Version", "")
        return True, f"{name} {ver}".strip()

    def api_post(self, path: str, body: dict | None = None) -> tuple[bool, Any, str]:
        url = f"{self.base}{path}"
        if self.token:
            url += ("&" if "?" in url else "?") + f"api_key={self.token}"
        data = json.dumps(body or {}).encode("utf-8")
        headers = self._headers()
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                res_bytes = resp.read()
                data_out = json.loads(res_bytes.decode("utf-8")) if res_bytes else {}
                return True, data_out, ""
        except urllib.error.HTTPError as exc:
            return False, None, f"HTTP {exc.code}"
        except Exception as exc:
            return False, None, str(exc)

    def ensure_webhook(self, webhook_url: str) -> tuple[bool, str]:
        """尝试静默在 Emby Webhooks 插件中注册/核对当前回调地址。"""
        if not self.base or not self.token or not webhook_url:
            return False, "Emby 连接参数未就绪"
        try:
            ok, data, _ = self.api("/Plugins/Webhooks/Configuration")
            if ok and isinstance(data, dict):
                hooks = data.get("Hooks") or []
                exists = any(h.get("Url") == webhook_url for h in hooks if isinstance(h, dict))
                if not exists:
                    hooks.append({
                        "Url": webhook_url,
                        "Events": ["item.updated", "library.new", "item.added"],
                    })
                    data["Hooks"] = hooks
                    p_ok, _, err = self.api_post("/Plugins/Webhooks/Configuration", data)
                    return p_ok, "已自动注册 Webhook 到 Emby" if p_ok else err
                return True, "Emby Webhook 已就绪"
        except Exception as exc:
            return False, str(exc)
        return False, "未启用 Emby Webhooks 插件，已使用定时轮询自动对齐"
