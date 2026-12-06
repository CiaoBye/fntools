"""三大图标补丁共用的基础能力（单一权威来源）。"""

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
from core.fs import read_regular_nofollow, sha256_bytes

LIBRARY_INDEX = Path(__file__).resolve().parents[2] / "data" / "docker_icons.json"
MAX_ICON_BYTES = 5 * 1024 * 1024
DEFAULT_SOURCE = "hd"


def _cfg_dir(key: str, default_name: str) -> Path:
    configured = str(_store.CONFIG.get(key) or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_absolute():
            return candidate
    return Path(_env.DATA_ROOT) / default_name


def cache_dir() -> Path:
    return _cfg_dir("icon_cache_dir", "icon-cache")


def local_dir() -> Path:
    return _cfg_dir("icon_local_dir", "icons-local")


def overlay_index_path() -> Path:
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


def build_library(*, cache: Path | None = None, local: Path | None = None,
                  overlay: Path | None = None, index_path: Path | None = None,
                  proxy_url: str | None = None) -> IconLibrary:
    return IconLibrary(
        cache if cache is not None else cache_dir(),
        index_path if index_path is not None else LIBRARY_INDEX,
        proxy_url=outbound_proxy_url(proxy_url),
        local_dir=local if local is not None else local_dir(),
        overlay_index_path=overlay if overlay is not None else overlay_index_path(),
    )


def validate_png_icon(data: bytes, *, max_bytes: int = MAX_ICON_BYTES) -> None:
    if len(data) > max_bytes:
        raise ValueError("图标不能超过 5 MB")
    if problem := png_problem(data):
        raise ValueError(f"图标内容不合格：{problem}")


def write_mounted_icon(
    stored: Path, static: Path, data: bytes,
    save: Callable[[dict[str, Any] | None], None], sync: Callable[..., Any],
    previous: dict[str, Any] | None, entry: dict[str, Any],
) -> None:
    paths = (stored, static)
    snapshots: list[bytes | None] = []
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
            _backup.atomic_write(str(path), data, mode=0o644)
            written += 1
        save(entry)
        sync(required=True)
    except Exception:
        try:
            for path, snapshot in zip(paths[:written], snapshots):
                if snapshot is None:
                    path.unlink(missing_ok=True)
                else:
                    _backup.atomic_write(str(path), snapshot, mode=0o644)
        finally:
            if written == len(paths):
                save(previous)
        raise


def read_existing_icon_bytes(reuse_source: str, reuse_name: str) -> bytes | None:
    src, name = str(reuse_source or "").strip(), str(reuse_name or "").strip()
    if src not in {"docker", "container", "image-fallback", "compose", "app"} or not name:
        return None
    p = _patch.get({"compose": "compose-icons", "app": "fnos-app-icons"}.get(src, "docker-icon-manager"))
    return p.icon_bytes(src, name) if p is not None and hasattr(p, "icon_bytes") else None


def resolve_icon_payload(body: dict, *, library_fn: Callable[[], IconLibrary],
                         fallback_name: str = "") -> tuple[bytes, str, str]:
    source = str(body.get("source") or "").strip()
    name = str(body.get("name") or body.get("filename") or "").strip()
    if b64_raw := (body.get("data_base64") or body.get("image_base64")):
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
    if stored.is_file() and not static.is_file():
        try:
            static.parent.mkdir(parents=True, exist_ok=True)
            _backup.atomic_write(static, stored.read_bytes(), mode=0o644)
        except OSError:
            pass


def collect_used_icons(docker_mgr: Any) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}

    def _add(reuse_source: str, reuse_name: str, entry: dict[str, Any], target_label: str) -> None:
        if not isinstance(entry, dict) or not entry or not reuse_name:
            return
        sha, src, name, at = str(entry.get("sha256") or ""), str(entry.get("source") or ""), str(entry.get("name") or reuse_name), int(entry.get("at") or 0)
        key = sha or f"{reuse_source}:{reuse_name}"
        if existing := seen.get(key):
            if target_label and target_label not in existing["used_in"]:
                existing["used_in"].append(target_label)
            existing["at"] = max(existing["at"], at)
            return
        seen[key] = {
            "reuse_source": reuse_source, "reuse_name": reuse_name, "source": src,
            "name": name, "label": name or target_label or reuse_name,
            "sha256": sha, "at": at, "used_in": [target_label] if target_label else [],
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
    for pid, subdir, rsrc, stem_key, label_key in (
        ("compose-icons", "compose-icons", "compose", "project", "raw_name"),
        ("fnos-app-icons", "app-icons", "app", "", ""),
    ):
        assigns = _store.patch_state(pid).get("assignments") or {}
        if isinstance(assigns, dict):
            base_dir = Path(_env.DATA_ROOT) / subdir
            for k, entry in assigns.items():
                stem = str(entry.get(stem_key) or k) if (stem_key and isinstance(entry, dict)) else k
                label = str(entry.get(label_key) or k) if (label_key and isinstance(entry, dict)) else k
                if (base_dir / f"{stem}.png").is_file():
                    _add(rsrc, stem, entry, label)
    return sorted(seen.values(), key=lambda x: (-x["at"], x["label"].lower()))[:32]
