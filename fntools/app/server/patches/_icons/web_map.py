"""Docker Web 图标映射聚合与 Compose 镜像继承计算（补丁层协作者）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from clients.docker_api import DEFAULT_DOCKER_SOCKET, DockerClient, DockerUnavailable, image_slug
from core import docker_web_mount as _docker_web
from core import patch as _patch
from core import store as _store

_COMPOSE_FILENAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
_COMPOSE_KEY_RE = re.compile(r"^([ \t]*)([A-Za-z0-9_.-]+)\s*:(.*)$")
_COMPOSE_IMAGE_RE = re.compile(r"^\s*(?:-\s*)?image\s*:\s*(.+?)\s*$")
_COMPOSE_ENV_DEFAULT_RE = re.compile(r"\$\{[^}:]+:-([^}]*)\}")
_MAX_COMPOSE_YAML_BYTES = 256 * 1024

norm_key = _docker_web.norm_key


def _images_dir() -> Path:
    manager = _patch.get("docker-icon-manager")
    if manager is not None and (icons_dir := manager._icons_dir()) != _docker_web._DEFAULT_IMAGES_DIR:
        return icons_dir
    if _docker_web.STATIC_DIR != _docker_web._DEFAULT_STATIC_DIR:
        return _docker_web.STATIC_DIR.parent
    return _docker_web._DEFAULT_IMAGES_DIR


def list_containers(*, raise_on_error: bool = False) -> list[Any]:
    manager = _patch.get("docker-icon-manager")
    docker = manager._docker() if manager is not None else DockerClient(DEFAULT_DOCKER_SOCKET)
    try:
        return docker.list_containers()
    except DockerUnavailable:
        if raise_on_error:
            raise
        return []


_list_containers = list_containers


def list_compose_projects() -> list[dict[str, str]]:
    compose = _patch.get("compose-icons")
    conf_path = compose._project_config_path() if compose is not None else Path("/usr/trim/etc/dockermgr.conf")
    try:
        projects = json.loads(conf_path.read_text(encoding="utf-8")).get("projects")
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(projects, list):
        return []
    out: list[dict[str, str]] = []
    for item in projects:
        if isinstance(item, dict) and (raw_name := str(item.get("name") or "").strip()):
            out.append({"name": raw_name.lower(), "raw_name": raw_name, "folder": str(item.get("folder") or "").strip()})
    return out


def compose_yaml_images(folder: str | Path) -> list[str]:
    folder_str = str(folder or "").strip()
    if not folder_str:
        return []
    base = Path(folder_str)
    try:
        if not base.is_dir():
            return []
    except OSError:
        return []
    yaml_path = None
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
    in_services = in_valid_service = False
    svc_indent = prop_indent = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" in line[:len(line) - len(line.lstrip(" \t"))]:
            continue
        indent = len(line) - len(line.lstrip(" "))
        m_key = _COMPOSE_KEY_RE.match(line)
        if indent == 0:
            in_services = bool(m_key and m_key.group(2) == "services" and (not m_key.group(3).strip() or m_key.group(3).strip().startswith("#")))
            svc_indent = prop_indent = None
            in_valid_service = False
            continue
        if not in_services:
            continue
        if svc_indent is None or indent < svc_indent:
            svc_indent, in_valid_service, prop_indent = indent, False, None
        if indent == svc_indent:
            in_valid_service = bool(m_key and not m_key.group(2).startswith("x-") and (not m_key.group(3).strip() or m_key.group(3).strip().startswith("#")))
            prop_indent = None
            continue
        if not in_valid_service:
            continue
        if prop_indent is None or indent < prop_indent:
            prop_indent = indent
        if indent != prop_indent or not (m := _COMPOSE_IMAGE_RE.match(line)):
            continue
        val = m.group(1).strip()
        if val and val[0] in ("'", '"') and val.endswith(val[0]) and len(val) >= 2:
            val = val[1:-1].strip()
        else:
            val = val.split(" #", 1)[0].strip().strip("'\"")
        val = _COMPOSE_ENV_DEFAULT_RE.sub(r"\1", val).strip()
        if val and "$" not in val and val not in images:
            images.append(val)
    return images


_compose_yaml_images = compose_yaml_images


def resolve_compose_inherited(
    projects: list[dict[str, str]] | None = None, *,
    containers: list[Any] | None = None, docker_state: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    if docker_state is None:
        docker_state = _store.patch_state("docker-icon-manager")
    if not bool(docker_state.get("enabled")):
        return {}
    docker_assignments = docker_state.get("assignments") if isinstance(docker_state.get("assignments"), dict) else {}
    fallback_assignments = docker_state.get("fallback_image_assignments") if isinstance(docker_state.get("fallback_image_assignments"), dict) else {}
    images_dir, static_dir, public_prefix = _images_dir(), _docker_web.STATIC_DIR, _docker_web.PUBLIC_PREFIX
    containers = _list_containers() if containers is None else containers
    projects = list_compose_projects() if projects is None else projects
    if not containers and not projects:
        return {}

    fallback_by_key: dict[str, tuple[str, dict[str, Any]]] = {}
    for stem, entry in fallback_assignments.items():
        if not isinstance(entry, dict) or not (static_dir / "images" / f"{stem}.png").is_file():
            continue
        for key in list(entry.get("keys") or []) + ([entry["image"]] if entry.get("image") else []):
            if nk := norm_key(str(key)):
                fallback_by_key.setdefault(nk, (stem, entry))

    by_project: dict[str, list[Any]] = {}
    proj_names: dict[str, str] = {}
    proj_folders: dict[str, str] = {}
    for c in containers:
        if raw_proj := str(getattr(c, "compose_project", "") or "").strip():
            if nk := norm_key(raw_proj):
                by_project.setdefault(nk, []).append(c)
                proj_names.setdefault(nk, raw_proj)
    for p in (projects or []):
        raw_p, name_p, folder_p = str(p.get("raw_name") or p.get("name") or "").strip(), str(p.get("name") or "").strip(), str(p.get("folder") or "").strip()
        for k in (norm_key(raw_p), norm_key(name_p)):
            if k:
                proj_names.setdefault(k, raw_p or name_p)
                if folder_p:
                    proj_folders.setdefault(k, folder_p)

    def _icon_for_slug(slug: str, *, image: str = "", container: str = "") -> dict[str, Any] | None:
        if slug:
            entry, icon_file = docker_assignments.get(slug), images_dir / f"{slug}.png"
            if isinstance(entry, dict) and entry and icon_file.is_file():
                at = int(entry.get("at") or 0)
                return {"slug": slug, "url": f"/docker/images/{slug}.png?v={at}", "source": str(entry.get("source") or "docker"),
                        "name": str(entry.get("name") or slug), "at": at, "image": image, "container": container, "assigned": True, "fallback": False}
            if icon_file.is_file():
                try:
                    mtime = int(icon_file.stat().st_mtime)
                except OSError:
                    mtime = 0
                return {"slug": slug, "url": f"/docker/images/{slug}.png?v={mtime}", "source": "docker",
                        "name": slug, "at": mtime, "image": image, "container": container, "assigned": False, "fallback": False}
        if (img_key := norm_key(image)) and img_key in fallback_by_key:
            stem, entry = fallback_by_key[img_key]
            at = int(entry.get("at") or 0)
            return {"slug": stem, "url": f"{public_prefix}/images/{stem}.png?v={at}", "source": "image-fallback",
                    "name": str(entry.get("name") or stem), "at": at, "image": image, "container": container, "assigned": True, "fallback": True}
        return None

    resolved: dict[str, dict[str, Any]] = {}
    for nk, raw_proj in proj_names.items():
        ranked: list[tuple[tuple, dict[str, Any]]] = []
        for c in (by_project.get(nk) or []):
            info = _icon_for_slug(str(getattr(c, "slug", "") or "").strip(), image=str(getattr(c, "image", "") or ""), container=str(getattr(c, "name", "") or ""))
            if info is None:
                continue
            cname = norm_key(str(getattr(c, "name", "") or ""), container=True)
            svc = norm_key(str(getattr(c, "compose_service", "") or ""))
            ranked.append(((0, 0 if (cname == nk or svc == nk) else 1, 0 if info["assigned"] else 1, 0 if str(getattr(c, "state", "") or "").lower() == "running" else 1, cname), {**info, "raw_project": raw_proj}))
        if ranked:
            ranked.sort(key=lambda item: item[0])
            resolved[nk] = ranked[0][1]
            continue
        if folder := proj_folders.get(nk, ""):
            yaml_ranked = [((0 if info["assigned"] else 1, idx, slug), {**info, "raw_project": raw_proj})
                           for idx, img in enumerate(compose_yaml_images(folder))
                           if (info := _icon_for_slug(slug := image_slug(img), image=img, container="")) is not None]
            if yaml_ranked:
                yaml_ranked.sort(key=lambda item: item[0])
                resolved[nk] = yaml_ranked[0][1]
    return resolved


def build_map(*, docker_enabled: bool | None = None) -> tuple[dict[str, dict[str, str]], bool]:
    static_dir, public_prefix = _docker_web.STATIC_DIR, _docker_web.PUBLIC_PREFIX
    docker_state = _store.patch_state("docker-icon-manager")
    compose_state = _store.patch_state("compose-icons")
    docker_enabled = bool(docker_state.get("enabled")) if docker_enabled is None else docker_enabled
    docker_state = {**docker_state, "enabled": docker_enabled}
    compose_enabled = bool(compose_state.get("enabled"))
    images_map: dict[str, str] = {}
    containers_map: dict[str, str] = {}
    compose_map: dict[str, str] = {}

    if docker_enabled:
        if isinstance(fallback := docker_state.get("fallback_image_assignments"), dict):
            for stem, entry in fallback.items():
                if isinstance(entry, dict) and (static_dir / "images" / f"{stem}.png").is_file():
                    url = f"{public_prefix}/images/{stem}.png?v={entry.get('at', 0)}"
                    for key in list(entry.get("keys") or []) + ([entry["image"]] if entry.get("image") else []):
                        if nk := norm_key(str(key)):
                            images_map[nk] = url
        if isinstance(containers := docker_state.get("container_assignments"), dict):
            for cname, entry in containers.items():
                if isinstance(entry, dict) and (stem := str(entry.get("stem") or "")) and (static_dir / "containers" / f"{stem}.png").is_file():
                    if nk := norm_key(str(entry.get("container") or cname), container=True):
                        containers_map[nk] = f"{public_prefix}/containers/{stem}.png?v={entry.get('at', 0)}"

    if compose_enabled:
        explicit_keys: set[str] = set()
        if isinstance(projects := compose_state.get("assignments"), dict):
            for proj, entry in projects.items():
                if not isinstance(entry, dict):
                    continue
                stem = str(entry.get("project") or proj)
                if not stem or not (static_dir / "compose" / f"{stem}.png").is_file():
                    continue
                url = f"{public_prefix}/compose/{stem}.png?v={entry.get('at', 0)}"
                for nk in (norm_key(str(entry.get("raw_name") or proj)), norm_key(stem)):
                    if nk:
                        compose_map[nk] = url
                        explicit_keys.add(nk)
        try:
            for nk, info in resolve_compose_inherited(containers=_list_containers(raise_on_error=True), docker_state=docker_state).items():
                if nk not in explicit_keys:
                    compose_map[nk] = info["url"]
        except DockerUnavailable:
            try:
                prev = json.loads((static_dir / "map.json").read_text(encoding="utf-8")).get("compose")
                explicit_prefix = f"{public_prefix}/compose/"
                if isinstance(prev, dict):
                    for nk, url in prev.items():
                        if nk not in explicit_keys and isinstance(url, str) and url and not url.startswith(explicit_prefix):
                            compose_map[nk] = url
            except (OSError, ValueError, AttributeError):
                pass

    has_docker_web = docker_enabled and bool((docker_state.get("container_assignments") or {}) or (docker_state.get("fallback_image_assignments") or {}))
    return {"images": images_map, "containers": containers_map, "compose": compose_map}, (compose_enabled or has_docker_web)
