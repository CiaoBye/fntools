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

import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from clients import http_ipv4

IMAGE_TYPES = ("Primary", "Backdrop", "Logo", "Thumb", "Banner", "Art", "Disc", "Box")

# 单张图片下载上限：Emby 海报/背景按 maxWidth 缩放后通常只有几百 KB，25 MB 足够宽松。
MAX_IMAGE_BYTES = 25 * 1024 * 1024
_MAX_JSON_BYTES = 32 * 1024 * 1024
_READ_CHUNK = 256 * 1024
OVERSIZE_RETRY_QUALITIES = (90, 75, 60)


def _is_loopback_url(url: str) -> bool:
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _sanitize_error(value: Any, token: str = "") -> str:
    text = re.sub(r"(?i)([?&]api_key=)[^&\s]+", r"\1<已隐藏>", str(value or ""))
    if token:
        text = text.replace(token, "<已隐藏>")
        quoted = urllib.parse.quote(token, safe="")
        if quoted:
            text = text.replace(quoted, "<已隐藏>")
    return text


def is_raster_image(data: bytes) -> bool:
    """飞牛影视只接受位图；Emby 上偶有 SVG 等矢量 Logo，上传会得到 Internal Error。"""
    return (data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n") or
            (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))


def is_oversize_error(msg: str) -> bool:
    text = str(msg or "")
    return "图片超过" in text and ("MB" in text or "上限" in text)


def shrink_to_limit(emby: Any, item_id: str, image_type: str, data: bytes | None, ctype: str, *,
                    tag: str, max_width: int, limit: int,
                    max_bytes: int | None = None) -> tuple[bytes, str]:
    """图片超过 limit（或初次下载触发限流 data=None）时让 Emby 转码重取（分辨率不变）。"""
    if data is not None and len(data) <= limit:
        return data, ctype
    fmt = "webp" if image_type == "Logo" else "jpg"   # Logo 需要保留透明通道，不能转 JPG
    best: bytes = data or b""
    best_type: str = ctype
    extra = {"max_bytes": max_bytes} if max_bytes is not None else {}
    for quality in OVERSIZE_RETRY_QUALITIES:
        smaller, kind = emby.download_image(item_id, image_type, tag=tag, max_width=max_width,
                                            quality=quality, fmt=fmt, **extra)
        if not smaller or not is_raster_image(smaller):
            continue
        if not best or len(smaller) < len(best):
            best, best_type = smaller, kind
        if len(best) <= limit:
            break
    return best, best_type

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

    def _open(self, req: urllib.request.Request, *, timeout: float | None = None):
        effective = self.timeout if timeout is None else timeout
        if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
            return http_ipv4.open_same_origin(
                lambda r: urllib.request.urlopen(r, timeout=effective),
                req,
                err_cls=EmbyFetchError,
                err_msg="Emby 请求被跨源重定向，已拒绝",
            )
        handlers: list[Any] = [http_ipv4.NoRedirectHandler()]
        if _is_loopback_url(self.base):
            handlers.insert(0, urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        return http_ipv4.open_same_origin(
            lambda r: opener.open(r, timeout=effective),
            req,
            err_cls=EmbyFetchError,
            err_msg="Emby 请求被跨源重定向，已拒绝",
        )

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
            with self._open(req, timeout=timeout) as resp:
                raw = resp.read(_MAX_JSON_BYTES + 1)
                if len(raw) > _MAX_JSON_BYTES:
                    return False, None, "Emby 响应体超过上限"
                return True, json.loads(raw.decode("utf-8")), ""
        except urllib.error.HTTPError as exc:
            return False, None, f"HTTP {exc.code}"
        except Exception as exc:
            return False, None, _sanitize_error(exc, self.token)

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
            # total 缺失时不能仅因单页短于 limit 就判定末页（上游服务端可能有更小的页长上限）；
            # 继续按 StartIndex 翻页直至收到空页（已由 seen_ids 与最大页数保护防死循环）。
        raise EmbyFetchError("Emby 媒体列表分页过多，已保留原同步基线")

    def virtual_folders(self) -> list[dict]:
        """媒体库（虚拟文件夹）及其目录：[{name, locations}]。"""
        ok, folders, err = self.api("/Library/VirtualFolders")
        if not ok or not isinstance(folders, list):
            raise EmbyFetchError(f"读取 Emby 媒体库失败：{err or '响应格式异常'}")
        out = []
        for f in folders:
            if not isinstance(f, dict):
                raise EmbyFetchError("Emby 媒体库列表包含非对象条目")
            raw_name = f.get("Name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise EmbyFetchError("Emby 媒体库列表条目缺少有效 Name")
            raw_locs = f.get("Locations")
            if raw_locs is None:
                locs: list[str] = []
            elif isinstance(raw_locs, list):
                locs = []
                for x in raw_locs:
                    if not isinstance(x, str) or not x.strip():
                        raise EmbyFetchError("Emby 媒体库 Locations 包含无效路径")
                    locs.append(x)
            else:
                raise EmbyFetchError("Emby 媒体库 Locations 字段格式异常")
            out.append({"name": raw_name.strip(), "locations": locs})
        return out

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
                  tag: str = "", max_width: int = 2000, quality: int = 90,
                  fmt: str = "") -> str:
        q: dict[str, Any] = {"maxWidth": max_width, "quality": quality}
        if tag:
            q["tag"] = tag
        if fmt:
            q["format"] = fmt
        if self.token:
            q["api_key"] = self.token
        return f"{self.base}/Items/{item_id}/Images/{image_type}?" + urllib.parse.urlencode(q)

    def download_image(self, item_id: str, image_type: str = "Primary", *,
                       tag: str = "", max_width: int = 2000,
                       quality: int = 90,
                       max_bytes: int = MAX_IMAGE_BYTES,
                       fmt: str = "") -> tuple[bytes | None, str]:
        """下载图片；失败时返回 (None, 原因)。fmt 指定时由 Emby 转码（jpg/webp）。

        流式读取并在超过 max_bytes 时立即中止，避免异常响应把整个文件读进内存；
        Content-Type 必须是 image/*（SVG 等是否可用由调用方按魔数再判断）。
        """
        url = self.image_url(item_id, image_type, tag=tag, max_width=max_width,
                             quality=quality, fmt=fmt)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with self._open(req) as resp:
                ctype = resp.headers.get("Content-Type", "") or ""
                if not ctype.split(";", 1)[0].strip().lower().startswith("image/"):
                    return None, f"Emby 返回的不是图片（{ctype or '未知类型'}）"
                length = resp.headers.get("Content-Length")
                if length and str(length).isdigit() and int(length) > max_bytes:
                    return None, f"图片超过 {max_bytes // (1024 * 1024)}MB，已跳过"
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(min(_READ_CHUNK, max_bytes + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > max_bytes:
                        return None, f"图片超过 {max_bytes // (1024 * 1024)}MB，已跳过"
                return b"".join(chunks), ctype
        except Exception as exc:
            return None, _sanitize_error(exc, self.token)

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
            url += ("&" if "?" in url else "?") + "api_key=" + urllib.parse.quote(self.token, safe="")
        data = json.dumps(body or {}).encode("utf-8")
        headers = self._headers()
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with self._open(req) as resp:
                res_bytes = resp.read(_MAX_JSON_BYTES + 1)
                if len(res_bytes) > _MAX_JSON_BYTES:
                    return False, None, "Emby 响应体超过上限"
                data_out = json.loads(res_bytes.decode("utf-8")) if res_bytes else {}
                return True, data_out, ""
        except urllib.error.HTTPError as exc:
            return False, None, f"HTTP {exc.code}"
        except Exception as exc:
            return False, None, _sanitize_error(exc, self.token)

    @staticmethod
    def _hook_token_suffix(webhook_url: str) -> str:
        """取回调地址里的 /hook/emby/<token> 部分，用来识别 FnTools 自己注册过的旧地址。"""
        path = urllib.parse.urlsplit(webhook_url).path
        marker = "/hook/emby/"
        if marker not in path:
            return ""
        token = path.split(marker, 1)[1].strip("/")
        return f"{marker}{token}" if token else ""

    def ensure_webhook(self, webhook_url: str) -> tuple[bool, str]:
        """尝试静默在 Emby Webhooks 插件中注册/核对当前回调地址。

        同一 webhook token 的旧地址（例如改过 NAS 地址或端口后遗留的）会先移除，
        避免 Emby 继续往失效地址推送。插件配置结构沿用 {Hooks: [{Url, Events}]}
        的兼容读取方式；不同插件版本未逐一实机验证。
        """
        if not self.base or not self.token or not webhook_url:
            return False, "Emby 连接参数未就绪"
        try:
            ok, data, _ = self.api("/Plugins/Webhooks/Configuration")
            if ok and isinstance(data, dict):
                hooks = data.get("Hooks") or []
                if not isinstance(hooks, list):
                    return False, "Emby Webhooks 插件配置结构无法识别，已使用定时轮询自动对齐"
                suffix = self._hook_token_suffix(webhook_url)

                def stale(h) -> bool:
                    url = str(h.get("Url") or "") if isinstance(h, dict) else ""
                    if not suffix or url == webhook_url:
                        return False
                    return urllib.parse.urlsplit(url).path.rstrip("/") == suffix
                kept = [h for h in hooks if not stale(h)]
                removed = len(hooks) - len(kept)
                exists = any(isinstance(h, dict) and h.get("Url") == webhook_url for h in kept)
                if not exists:
                    kept.append({
                        "Url": webhook_url,
                        "Events": ["item.updated", "library.new", "item.added"],
                    })
                if removed or not exists:
                    data["Hooks"] = kept
                    p_ok, _, err = self.api_post("/Plugins/Webhooks/Configuration", data)
                    if not p_ok:
                        return False, err
                    note = f"（已移除 {removed} 个旧地址）" if removed else ""
                    return True, ("已自动注册 Webhook 到 Emby" if not exists
                                  else "Emby Webhook 已就绪") + note
                return True, "Emby Webhook 已就绪"
        except Exception as exc:
            return False, str(exc)
        return False, "未启用 Emby Webhooks 插件，已使用定时轮询自动对齐"
