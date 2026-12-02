"""三大图标补丁共用的基础能力（单一权威来源）。

收敛原先在 docker_icon_manager / compose_icons / fnos_app_icons 三处重复实现的：
  * 缓存目录、自备图标目录、在线覆盖索引路径解析与 IconLibrary 构造；
  * PNG 体积与结构统一校验；
  * base64 / URL / 跨目标复用（含 reuse_sha256 防漂移校验）/ 图标库条目解析；
  * 静态副本补偿同步与跨补丁「已用图标」聚合。
"""

from __future__ import annotations

import base64
import binascii
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from clients import secure_download
from clients.http_ipv4 import validate_http_proxy_url
from clients.icon_library import IconLibrary, IconLibraryError, png_problem
from core import backup as _backup
from core import env as _env
from core import patch as _patch
from core import store as _store
from core.fs import sha256_bytes

LIBRARY_INDEX = Path(__file__).resolve().parents[2] / "data" / "docker_icons.json"
MAX_ICON_BYTES = 5 * 1024 * 1024
DEFAULT_SOURCE = "hd"


def cache_dir() -> Path:
    """图标缓存目录：可在「设置」里改；留空则用数据目录下的 icon-cache。"""
    configured = str(_store.CONFIG.get("icon_cache_dir") or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_absolute():
            return candidate
    return Path(_env.DATA_ROOT) / "icon-cache"


def local_dir() -> Path:
    """用户自行下载图标的目录：把 `<图标名>.png` 放进去即可被直接使用。"""
    configured = str(_store.CONFIG.get("icon_local_dir") or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_absolute():
            return candidate
    return Path(_env.DATA_ROOT) / "icons-local"


def overlay_index_path() -> Path:
    """在线自动刷新后的图标库覆盖索引路径（存于数据目录，不触碰只读包文件）。"""
    return Path(_env.DATA_ROOT) / "icon-index-overlay.json"


def outbound_proxy_url(proxy_url: str | None = None) -> str:
    raw = _store.CONFIG.get("tmdb_proxy_url") if proxy_url is None else proxy_url
    try:
        proxy = validate_http_proxy_url(str(raw or ""))
        if (proxy.lower().startswith("http://") and urlsplit(proxy).port != 0
                and not any(c.isspace() or ord(c) < 32 or c in "\x7f@\\" for c in proxy)):
            return proxy
    except ValueError:
        pass
    return ""


def build_library(
    *,
    cache: Path | None = None,
    local: Path | None = None,
    overlay: Path | None = None,
    index_path: Path | None = None,
    proxy_url: str | None = None,
) -> IconLibrary:
    return IconLibrary(
        cache if cache is not None else cache_dir(),
        index_path if index_path is not None else LIBRARY_INDEX,
        proxy_url=outbound_proxy_url(proxy_url),
        local_dir=local if local is not None else local_dir(),
        overlay_index_path=overlay if overlay is not None else overlay_index_path(),
    )


def validate_png_icon(data: bytes, *, max_bytes: int = MAX_ICON_BYTES) -> None:
    """统一校验图标大小上限与 PNG 结构完整性；不合格抛 ValueError。"""
    if len(data) > max_bytes:
        raise ValueError("图标不能超过 5 MB")
    problem = png_problem(data)
    if problem:
        raise ValueError(f"图标内容不合格：{problem}")


def read_existing_icon_bytes(reuse_source: str, reuse_name: str) -> bytes | None:
    """从本机已保存的图标中按 source/name 安全读取 PNG 字节（跨目标一键复用）。"""
    src = str(reuse_source or "").strip()
    name = str(reuse_name or "").strip()
    if src not in {"docker", "container", "image-fallback", "compose", "app"} or not name:
        return None
    pid = {"compose": "compose-icons", "app": "fnos-app-icons"}.get(src, "docker-icon-manager")
    p = _patch.get(pid)
    if p is None or not hasattr(p, "icon_bytes"):
        return None
    return p.icon_bytes(src, name)


def resolve_icon_payload(
    body: dict,
    *,
    library_fn: Callable[[], IconLibrary],
    fallback_name: str = "",
) -> tuple[bytes, str, str]:
    """解析图标写入请求体：支持 base64 上传 / https 直链 / 跨目标本地复用（带 sha256 校验）/ 图标库条目。"""
    source = str(body.get("source") or "").strip()
    name = str(body.get("name") or body.get("filename") or "").strip()
    b64_raw = body.get("data_base64") or body.get("image_base64")
    if b64_raw:
        raw = str(b64_raw)
        if raw.startswith("data:"):
            _, _, raw = raw.partition(",")
        try:
            data = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("图标 base64 无法解码") from exc
        return data, source or "upload", name or fallback_name
    if body.get("url"):
        data = secure_download.download_image(str(body["url"]), proxy_url=outbound_proxy_url())
        return data, source or "url", name or Path(str(body["url"])).name or fallback_name
    if body.get("reuse_source") and body.get("reuse_name"):
        reused = read_existing_icon_bytes(str(body["reuse_source"]), str(body["reuse_name"]))
        if not reused:
            raise ValueError("未找到可复用的本地图标")
        want_sha = str(body.get("reuse_sha256") or "").strip().lower()
        if want_sha and sha256_bytes(reused).lower() != want_sha:
            raise ValueError("可复用图标内容已变更，请刷新列表后重试")
        return reused, source or "reuse", name or str(body["reuse_name"]) or fallback_name
    if source and name:
        data = library_fn().read_cached_bytes(source, name)
        if data is None:
            raise IconLibraryError(f"无法读取图标：{source}/{name}")
        return data, source, name
    raise ValueError("请提供图标库条目、上传内容或图片直链")


def sync_static_copy(stored: Path, static: Path) -> None:
    """若持久化副本存在而静态副本缺失，原子补齐静态副本。"""
    if stored.is_file() and not static.is_file():
        try:
            static.parent.mkdir(parents=True, exist_ok=True)
            _backup.atomic_write(static, stored.read_bytes(), mode=0o644)
        except OSError:
            pass


def collect_used_icons(docker_mgr: Any) -> list[dict[str, Any]]:
    """汇总全部已使用的自定义图标（按内容去重），供工作台跨目标零下载一键复用。"""
    seen: dict[str, dict[str, Any]] = {}

    def _add(reuse_source: str, reuse_name: str, entry: dict[str, Any], target_label: str) -> None:
        if not isinstance(entry, dict) or not entry or not reuse_name:
            return
        sha = str(entry.get("sha256") or "")
        src = str(entry.get("source") or "")
        name = str(entry.get("name") or reuse_name)
        at = int(entry.get("at") or 0)
        key = sha or f"{reuse_source}:{reuse_name}"
        existing = seen.get(key)
        if existing:
            if target_label and target_label not in existing["used_in"]:
                existing["used_in"].append(target_label)
            if at > existing["at"]:
                existing["at"] = at
            return
        seen[key] = {
            "reuse_source": reuse_source,
            "reuse_name": reuse_name,
            "source": src,
            "name": name,
            "label": name or target_label or reuse_name,
            "sha256": sha,
            "at": at,
            "used_in": [target_label] if target_label else [],
        }

    for slug, entry in docker_mgr._assignments().items():
        if (docker_mgr._icons_dir() / f"{slug}.png").is_file() or docker_mgr._stored_path(slug).is_file():
            _add("docker", slug, entry, str(entry.get("container") or slug) if isinstance(entry, dict) else slug)
    for stem, entry in docker_mgr._fallback_assignments().items():
        if docker_mgr._fallback_static_path(stem).is_file() or docker_mgr._fallback_stored_path(stem).is_file():
            _add("image-fallback", stem, entry, str(entry.get("image") or stem) if isinstance(entry, dict) else stem)
    for cname, entry in docker_mgr._container_assignments().items():
        stem = str(entry.get("stem") or "") if isinstance(entry, dict) else ""
        if stem and (docker_mgr._container_static_path(stem).is_file() or docker_mgr._container_stored_path(stem).is_file()):
            _add("container", stem, entry, cname)

    compose_assigns = _store.patch_state("compose-icons").get("assignments") or {}
    if isinstance(compose_assigns, dict):
        compose_dir = Path(_env.DATA_ROOT) / "compose-icons"
        for proj, entry in compose_assigns.items():
            stem = str(entry.get("project") or proj) if isinstance(entry, dict) else proj
            if (compose_dir / f"{stem}.png").is_file():
                _add("compose", stem, entry, str(entry.get("raw_name") or proj) if isinstance(entry, dict) else proj)

    app_assigns = _store.patch_state("fnos-app-icons").get("assignments") or {}
    if isinstance(app_assigns, dict):
        app_dir = Path(_env.DATA_ROOT) / "app-icons"
        for appid, entry in app_assigns.items():
            if (app_dir / f"{appid}.png").is_file():
                _add("app", appid, entry, appid)

    items = sorted(seen.values(), key=lambda x: (-x["at"], x["label"].lower()))
    return items[:32]
