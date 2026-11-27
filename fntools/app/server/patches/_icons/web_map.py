"""Docker Web 图标映射聚合与 Compose 镜像继承计算（补丁层协作者）。

将原属于 core/docker_web_mount.py 的 Docker API 读取、Compose YAML 解析与跨补丁映射聚合
上移至 patches/_icons/，彻底消除 core -> clients / patches 的分层倒置，
并通过 core.docker_web_mount.set_map_provider() 注入为挂载底座的映射提供者。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from clients.docker_api import DEFAULT_DOCKER_SOCKET, DockerClient, DockerUnavailable, image_slug
from core import docker_web_mount as _docker_web
from core import store as _store

_COMPOSE_FILENAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
_COMPOSE_IMAGE_RE = re.compile(r"""^\s*(?:-\s*)?image\s*:\s*(.+?)\s*$""")
_COMPOSE_ENV_DEFAULT_RE = re.compile(r"""\$\{[^}:]+:-([^}]*)\}""")
_MAX_COMPOSE_YAML_BYTES = 256 * 1024

norm_key = _docker_web.norm_key


def _images_dir() -> Path:
    mod = sys.modules.get("patches.docker_icon_manager")
    if mod is not None:
        cfg_dir = getattr(mod, "FNOS_ICONS_DIR", None)
        if isinstance(cfg_dir, Path) and cfg_dir != _docker_web._DEFAULT_IMAGES_DIR:
            return cfg_dir
    if _docker_web.STATIC_DIR != _docker_web._DEFAULT_STATIC_DIR:
        return _docker_web.STATIC_DIR.parent
    return _docker_web._DEFAULT_IMAGES_DIR


def list_containers(*, raise_on_error: bool = False) -> list[Any]:
    mod = sys.modules.get("patches.docker_icon_manager")
    sock = getattr(mod, "DOCKER_SOCKET", None) if mod is not None else None
    socket_path = str(sock) if sock is not None else DEFAULT_DOCKER_SOCKET
    try:
        return DockerClient(socket_path).list_containers()
    except DockerUnavailable:
        if raise_on_error:
            raise
        return []


_list_containers = list_containers


def list_compose_projects() -> list[dict[str, str]]:
    """读取飞牛 dockermgr.conf 里的 Compose 项目列表（含 folder，用于无容器项目的 yaml 继承）。"""
    mod = sys.modules.get("patches.compose_icons")
    conf = getattr(mod, "DOCKERMGR_CONF", None) if mod is not None else None
    conf_path = conf if isinstance(conf, Path) else Path("/usr/trim/etc/dockermgr.conf")
    try:
        raw = json.loads(conf_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    projects = raw.get("projects")
    if not isinstance(projects, list):
        return []
    out: list[dict[str, str]] = []
    for item in projects:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        if not raw_name:
            continue
        out.append({
            "name": raw_name.lower(),
            "raw_name": raw_name,
            "folder": str(item.get("folder") or "").strip(),
        })
    return out


def compose_yaml_images(folder: str | Path) -> list[str]:
    """从 Compose 项目目录的 compose yaml 中只读提取顶层 services 下的 `image:` 列表。"""
    folder_str = str(folder or "").strip()
    if not folder_str:
        return []
    base = Path(folder_str)
    try:
        if not base.is_dir():
            return []
    except OSError:
        return []

    yaml_path: Path | None = None
    for fname in _COMPOSE_FILENAMES:
        cand = base / fname
        try:
            if cand.is_file() and not cand.is_symlink() and cand.stat().st_size <= _MAX_COMPOSE_YAML_BYTES:
                yaml_path = cand
                break
        except OSError:
            continue
    if yaml_path is None:
        return []

    try:
        text = yaml_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    images: list[str] = []
    in_services = False
    svc_indent: int | None = None
    in_valid_service = False
    prop_indent: int | None = None
    key_re = re.compile(r"^([ \t]*)([A-Za-z0-9_.-]+)\s*:(.*)$")

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" in line[:len(line) - len(line.lstrip(" \t"))]:
            continue
        indent = len(line) - len(line.lstrip(" "))
        m_key = key_re.match(line)
        if indent == 0:
            if m_key:
                top_key = m_key.group(2)
                rest = m_key.group(3).strip()
                in_services = (top_key == "services" and (not rest or rest.startswith("#")))
            else:
                in_services = False
            svc_indent = None
            in_valid_service = False
            prop_indent = None
            continue
        if not in_services:
            continue
        if svc_indent is None or indent < svc_indent:
            svc_indent = indent
            in_valid_service = False
            prop_indent = None
        if indent == svc_indent:
            if m_key:
                svc_name = m_key.group(2)
                rest = m_key.group(3).strip()
                in_valid_service = (not svc_name.startswith("x-") and (not rest or rest.startswith("#")))
            else:
                in_valid_service = False
            prop_indent = None
            continue
        if not in_valid_service:
            continue
        if prop_indent is None or indent < prop_indent:
            prop_indent = indent
        if indent != prop_indent:
            continue
        m = _COMPOSE_IMAGE_RE.match(line)
        if not m:
            continue
        val = m.group(1).strip()
        if val and val[0] in ("'", '"') and val.endswith(val[0]) and len(val) >= 2:
            val = val[1:-1].strip()
        else:
            val = val.split(" #", 1)[0].strip().strip("'\"")
        val = _COMPOSE_ENV_DEFAULT_RE.sub(r"\1", val).strip()
        if not val or "$" in val:
            continue
        if val not in images:
            images.append(val)
    return images


_compose_yaml_images = compose_yaml_images


def resolve_compose_inherited(
    projects: list[dict[str, str]] | None = None,
    *,
    containers: list[Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """按 com.docker.compose.project 为未单独设图的 Compose 项目解析可继承的镜像图标。"""
    docker_state = _store.patch_state("docker-icon-manager")
    if not bool(docker_state.get("enabled")):
        return {}

    docker_assignments = docker_state.get("assignments")
    if not isinstance(docker_assignments, dict):
        docker_assignments = {}
    fallback_assignments = docker_state.get("fallback_image_assignments")
    if not isinstance(fallback_assignments, dict):
        fallback_assignments = {}

    images_dir = _images_dir()
    static_dir = _docker_web.STATIC_DIR
    public_prefix = _docker_web.PUBLIC_PREFIX
    if containers is None:
        containers = _list_containers()
    if projects is None:
        projects = list_compose_projects()
    if not containers and not projects:
        return {}

    fallback_by_key: dict[str, tuple[str, dict[str, Any]]] = {}
    for stem, entry in fallback_assignments.items():
        if not isinstance(entry, dict):
            continue
        if not (static_dir / "images" / f"{stem}.png").is_file():
            continue
        for key in (entry.get("keys") or []):
            nk = norm_key(str(key))
            if nk:
                fallback_by_key.setdefault(nk, (stem, entry))
        if entry.get("image"):
            fallback_by_key.setdefault(norm_key(str(entry["image"])), (stem, entry))

    by_project: dict[str, list[Any]] = {}
    proj_names: dict[str, str] = {}
    proj_folders: dict[str, str] = {}
    for c in containers:
        raw_proj = str(getattr(c, "compose_project", "") or "").strip()
        if not raw_proj:
            continue
        nk = norm_key(raw_proj)
        if nk:
            by_project.setdefault(nk, []).append(c)
            proj_names.setdefault(nk, raw_proj)

    if projects:
        for p in projects:
            raw_p = str(p.get("raw_name") or p.get("name") or "").strip()
            name_p = str(p.get("name") or "").strip()
            folder_p = str(p.get("folder") or "").strip()
            for k in (norm_key(raw_p), norm_key(name_p)):
                if k:
                    proj_names.setdefault(k, raw_p or name_p)
                    if folder_p:
                        proj_folders.setdefault(k, folder_p)

    def _icon_for_slug(slug: str, *, image: str = "", container: str = "") -> dict[str, Any] | None:
        if slug:
            entry = docker_assignments.get(slug)
            icon_file = images_dir / f"{slug}.png"
            if isinstance(entry, dict) and entry and icon_file.is_file():
                at = int(entry.get("at") or 0)
                return {
                    "slug": slug,
                    "url": f"/docker/images/{slug}.png?v={at}",
                    "source": str(entry.get("source") or "docker"),
                    "name": str(entry.get("name") or slug),
                    "at": at,
                    "image": image,
                    "container": container,
                    "assigned": True,
                    "fallback": False,
                }
            if icon_file.is_file():
                try:
                    mtime = int(icon_file.stat().st_mtime)
                except OSError:
                    mtime = 0
                return {
                    "slug": slug,
                    "url": f"/docker/images/{slug}.png?v={mtime}",
                    "source": "docker",
                    "name": slug,
                    "at": mtime,
                    "image": image,
                    "container": container,
                    "assigned": False,
                    "fallback": False,
                }
        img_key = norm_key(image)
        if img_key and img_key in fallback_by_key:
            stem, entry = fallback_by_key[img_key]
            at = int(entry.get("at") or 0)
            return {
                "slug": stem,
                "url": f"{public_prefix}/images/{stem}.png?v={at}",
                "source": "image-fallback",
                "name": str(entry.get("name") or stem),
                "at": at,
                "image": image,
                "container": container,
                "assigned": True,
                "fallback": True,
            }
        return None

    def _icon_for_container(c: Any) -> dict[str, Any] | None:
        return _icon_for_slug(
            str(getattr(c, "slug", "") or "").strip(),
            image=str(getattr(c, "image", "") or ""),
            container=str(getattr(c, "name", "") or ""),
        )

    resolved: dict[str, dict[str, Any]] = {}
    for nk, raw_proj in proj_names.items():
        cands = by_project.get(nk) or []
        ranked: list[tuple[tuple[int, int, int, int, str], dict[str, Any]]] = []
        for c in cands:
            info = _icon_for_container(c)
            if info is None:
                continue
            cname = norm_key(str(getattr(c, "name", "") or ""), container=True)
            svc = norm_key(str(getattr(c, "compose_service", "") or ""))
            name_exact = 0 if (cname == nk or svc == nk) else 1
            has_assigned = 0 if info["assigned"] else 1
            running = 0 if str(getattr(c, "state", "") or "").lower() == "running" else 1
            ranked.append(((0, name_exact, has_assigned, running, cname), {
                **info,
                "raw_project": raw_proj,
            }))
        if ranked:
            ranked.sort(key=lambda item: item[0])
            resolved[nk] = ranked[0][1]
            continue

        folder = proj_folders.get(nk, "")
        if folder:
            yaml_ranked: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
            for idx, img in enumerate(compose_yaml_images(folder)):
                slug = image_slug(img)
                info = _icon_for_slug(slug, image=img, container="")
                if info is None:
                    continue
                has_assigned = 0 if info["assigned"] else 1
                yaml_ranked.append(((has_assigned, idx, slug), {
                    **info,
                    "raw_project": raw_proj,
                }))
            if yaml_ranked:
                yaml_ranked.sort(key=lambda item: item[0])
                resolved[nk] = yaml_ranked[0][1]
    return resolved


def build_map() -> tuple[dict[str, dict[str, str]], bool]:
    """汇总 docker-icon-manager 与 compose-icons 的同源映射与是否需要挂载。"""
    static_dir = _docker_web.STATIC_DIR
    public_prefix = _docker_web.PUBLIC_PREFIX
    docker_state = _store.patch_state("docker-icon-manager")
    compose_state = _store.patch_state("compose-icons")
    docker_enabled = bool(docker_state.get("enabled"))
    compose_enabled = bool(compose_state.get("enabled"))

    images_map: dict[str, str] = {}
    containers_map: dict[str, str] = {}
    compose_map: dict[str, str] = {}

    if docker_enabled:
        fallback = docker_state.get("fallback_image_assignments") or {}
        if isinstance(fallback, dict):
            for stem, entry in fallback.items():
                if not isinstance(entry, dict):
                    continue
                if not (static_dir / "images" / f"{stem}.png").is_file():
                    continue
                url = f"{public_prefix}/images/{stem}.png?v={entry.get('at', 0)}"
                for key in (entry.get("keys") or []):
                    nk = norm_key(str(key))
                    if nk:
                        images_map[nk] = url
                if entry.get("image"):
                    images_map[norm_key(str(entry["image"]))] = url

        containers = docker_state.get("container_assignments") or {}
        if isinstance(containers, dict):
            for cname, entry in containers.items():
                if not isinstance(entry, dict):
                    continue
                stem = str(entry.get("stem") or "")
                if not stem or not (static_dir / "containers" / f"{stem}.png").is_file():
                    continue
                url = f"{public_prefix}/containers/{stem}.png?v={entry.get('at', 0)}"
                nk = norm_key(str(entry.get("container") or cname), container=True)
                if nk:
                    containers_map[nk] = url

    if compose_enabled:
        explicit_keys: set[str] = set()
        projects = compose_state.get("assignments") or {}
        if isinstance(projects, dict):
            for proj, entry in projects.items():
                if not isinstance(entry, dict):
                    continue
                stem = str(entry.get("project") or proj)
                if not stem or not (static_dir / "compose" / f"{stem}.png").is_file():
                    continue
                url = f"{public_prefix}/compose/{stem}.png?v={entry.get('at', 0)}"
                nk = norm_key(str(entry.get("raw_name") or proj))
                if nk:
                    compose_map[nk] = url
                    explicit_keys.add(nk)
                nk_proj = norm_key(stem)
                if nk_proj:
                    compose_map[nk_proj] = url
                    explicit_keys.add(nk_proj)

        try:
            containers_live = _list_containers(raise_on_error=True)
            inherited = resolve_compose_inherited(containers=containers_live)
            for nk, info in inherited.items():
                if nk in explicit_keys:
                    continue
                compose_map[nk] = info["url"]
        except DockerUnavailable:
            try:
                prev_map = json.loads((static_dir / "map.json").read_text(encoding="utf-8"))
                prev_compose = prev_map.get("compose") if isinstance(prev_map, dict) else None
                explicit_prefix = f"{public_prefix}/compose/"
                if isinstance(prev_compose, dict):
                    for nk, url in prev_compose.items():
                        if (nk not in explicit_keys
                                and isinstance(url, str) and url
                                and not url.startswith(explicit_prefix)):
                            compose_map[nk] = url
            except (OSError, ValueError):
                pass

    has_docker_web = docker_enabled and bool(
        (docker_state.get("container_assignments") or {})
        or (docker_state.get("fallback_image_assignments") or {})
    )
    needed = compose_enabled or has_docker_web
    return {
        "images": images_map,
        "containers": containers_map,
        "compose": compose_map,
    }, needed


_build_map = build_map

# 模块加载时向 core/docker_web_mount 注册默认映射构建器（依赖倒置，core 零向上依赖）
_docker_web.set_map_provider(build_map)
