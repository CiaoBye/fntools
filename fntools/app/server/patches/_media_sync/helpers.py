"""影视补丁共享配置、客户端构建、图片下载与上传原语。"""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from clients import image_format
from clients.emby import EmbyClient, is_oversize_error, shrink_to_limit
from clients.media import (MEDIA_UPLOAD_MAX_BYTES, MediaClient, base_from_host,
                           discover_local_token)
from core import store as _store

if TYPE_CHECKING:
    from core.patch import PatchContext


def merge_config(ctx: PatchContext | None = None) -> dict:
    cfg = dict(ctx.settings) if ctx else {}
    cfg.update(_store.CONFIG.all())
    return cfg


def build_emby_client(cfg: dict, *, timeout: int = 30) -> EmbyClient:
    return EmbyClient(
        str(cfg.get("emby_url") or "").strip(),
        str(cfg.get("emby_token") or "").strip(),
        timeout=timeout,
    )


def build_media_client(cfg: dict, *, discover: bool = False,
                       wait_discovery: bool = False,
                       persist_token: bool = True) -> MediaClient:
    base = str(cfg.get("media_base") or "").strip()
    if not base:
        base = base_from_host(cfg.get("media_host", "") or "127.0.0.1")
    old_tok = str(cfg.get("media_token") or "").strip()
    client = MediaClient(base, old_tok)
    if discover and (not client.token or not client.check_token()[0]):
        detected = discover_local_token(client.base, wait=wait_discovery)
        if detected and detected != client.token:
            if not persist_token or _store.commit_discovered_media_token(
                client.base, detected, expected_old_token=old_tok
            ):
                client.token = detected
    return client


def upload_image_bytes(media: MediaClient, data: bytes, *,
                       item_guid: str = "", image_type: str = "poster",
                       prefix: str = "fntools-poster-",
                       default_ext: str = ".png") -> Any:
    """按图片魔数落地临时文件并调用飞牛影视上传接口，确保退出时清理临时文件。"""
    suffix = image_format.raster_extension(data, default=default_ext)
    fd, tmp_name = tempfile.mkstemp(suffix=suffix, prefix=prefix)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
        if item_guid:
            return media.upload_image(Path(tmp_name), item_guid=item_guid, image_type=image_type)
        return media.upload_image(Path(tmp_name), image_type=image_type)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def download_emby_image_raw(
    emby: EmbyClient,
    item_id: str,
    image_type: str,
    *,
    tag: str = "",
    max_width: int = 2000,
    max_bytes: int | None = None,
    limit: int = MEDIA_UPLOAD_MAX_BYTES,
    fit_fn: Callable[..., tuple[bytes, str]] | None = None,
    label: str = "",
    stop: threading.Event | None = None,
) -> tuple[bytes, str, bool]:
    """下载 Emby 原图；若超过下载上限则立即触发 Emby 服务端转码重取。

    返回 (data, ctype, transcoded_early)。
    """
    dl_kwargs: dict[str, Any] = {"tag": tag, "max_width": max_width}
    if max_bytes is not None:
        dl_kwargs["max_bytes"] = max_bytes
    data, ctype = emby.download_image(item_id, image_type, **dl_kwargs)
    if stop is not None and stop.is_set():
        return b"", "cancelled", False
    transcoded_early = False
    if not data and is_oversize_error(ctype):
        if fit_fn is not None:
            data, ctype = fit_fn(emby, item_id, image_type, tag, None, ctype,
                                 max_width=max_width, label=label)
        else:
            shrink_kwargs: dict[str, Any] = {
                "tag": tag, "max_width": max_width, "limit": limit,
            }
            if max_bytes is not None:
                shrink_kwargs["max_bytes"] = max_bytes
            data, ctype = shrink_to_limit(emby, item_id, image_type, None, ctype, **shrink_kwargs)
        transcoded_early = True
        if stop is not None and stop.is_set():
            return b"", "cancelled", transcoded_early
    return data, ctype, transcoded_early


def fetch_emby_raster_image(
    emby: EmbyClient,
    item_id: str,
    image_type: str,
    *,
    tag: str = "",
    max_width: int = 2000,
    limit: int = MEDIA_UPLOAD_MAX_BYTES,
    fit_fn: Callable[..., tuple[bytes, str]] | None = None,
    label: str = "",
    stop: threading.Event | None = None,
) -> tuple[str, bytes, str]:
    """下载、校格式并压到飞牛 5MB 上传上限以内。

    返回 (status, data, detail)，status 取值：
      ok | cancelled | download_failed | unsupported_format | too_large
    """
    if stop is not None and stop.is_set():
        return "cancelled", b"", "同步已取消"
    data, ctype, _ = download_emby_image_raw(
        emby, item_id, image_type,
        tag=tag, max_width=max_width, limit=limit,
        fit_fn=fit_fn, label=label, stop=stop,
    )
    if stop is not None and stop.is_set():
        return "cancelled", b"", "同步已取消"
    if not data:
        return "download_failed", b"", ctype
    if not image_format.is_raster_image(data):
        return "unsupported_format", b"", ctype
    if fit_fn is not None:
        data, ctype = fit_fn(emby, item_id, image_type, tag, data, ctype,
                             max_width=max_width, label=label)
    else:
        data, ctype = shrink_to_limit(emby, item_id, image_type, data, ctype,
                                      tag=tag, max_width=max_width, limit=limit)
    if stop is not None and stop.is_set():
        return "cancelled", b"", "同步已取消"
    if len(data) > limit:
        return "too_large", data, (
            f"图片 {len(data) / 1_000_000:.1f}MB 超过飞牛影视 5MB 上传上限，Emby 转码后仍未达标"
        )
    return "ok", data, ctype
