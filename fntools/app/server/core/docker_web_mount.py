"""Docker Web 三页统一图标挂载基座（本地镜像兜底 + 容器独立图标 + Compose 项目）。

机制（fnOS 1.2.1102 实机验证）：
  * fnOS `ngx_http_trim_recover_module` 使用纯 inotify 监听 `/usr/trim/www`；
  * 对 `/usr/trim/www/apps/docker/index.html` 使用单文件只读 `mount --bind`，
    不修改底层磁盘文件，零 inotify 触发、零恢复风暴、零前端断连；
  * 将 `patch.js`、`map.json` 与定制 PNG 放到
    `/usr/trim/var/dockermgr/resources/images/fntools-docker/`，
    由 nginx `/docker/images/` 同源静态下发，无跨端口/HTTPS/CORS 问题。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from clients.docker_api import DEFAULT_DOCKER_SOCKET, DockerClient, DockerUnavailable, image_slug
from . import backup as _backup
from . import bind_mount as _bind_mount
from . import env as _env
from . import store as _store
from .locking import operation_locked

LOG = logging.getLogger("fntools.dockerweb")

DOCKER_HTML = Path("/usr/trim/www/apps/docker/index.html")
_DEFAULT_IMAGES_DIR = Path("/usr/trim/var/dockermgr/resources/images")
_DEFAULT_STATIC_DIR = _DEFAULT_IMAGES_DIR / "fntools-docker"
STATIC_DIR = _DEFAULT_STATIC_DIR
PUBLIC_PREFIX = "/docker/images/fntools-docker"
DATA_SUBDIR = "docker-web"

MARKER_START = "<!-- fntools-docker-web:start -->"
MARKER_END = "<!-- fntools-docker-web:end -->"


def _data_dir() -> Path:
    return Path(_env.DATA_ROOT) / DATA_SUBDIR


def _html_copy_path() -> Path:
    return _data_dir() / "index.html"


def _meta_path() -> Path:
    return _data_dir() / "meta.json"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def norm_key(name: str, *, container: bool = False) -> str:
    value = str(name or "").strip()
    if container:
        value = value.lstrip("/")
    return value.lower()


def _load_meta() -> dict[str, Any]:
    path = _meta_path()
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def _save_meta(meta: dict[str, Any]) -> None:
    _data_dir().mkdir(parents=True, exist_ok=True)
    _backup.atomic_write(str(_meta_path()), json.dumps(meta, ensure_ascii=False).encode("utf-8"),
                         mode=0o644)


def strip_marker(text: str) -> str:
    start = text.find(MARKER_START)
    if start < 0:
        return text
    end = text.find(MARKER_END, start)
    if end < 0:
        return text[:start]
    return text[:start] + text[end + len(MARKER_END):]


def build_injected_html(source_html: str, patch_sha: str) -> str:
    cleaned = strip_marker(source_html)
    tag = (f'{MARKER_START}<script defer src="{PUBLIC_PREFIX}/patch.js?v={patch_sha[:8]}">'
           f'</script>{MARKER_END}')
    if "</head>" in cleaned:
        return cleaned.replace("</head>", f"{tag}</head>", 1)
    return cleaned + tag


CLIENT_PATCH_JS = r"""(function () {
  var PREFIX = '/docker/images/fntools-docker';
  var MAP_URL = PREFIX + '/map.json';
  var mapData = { images: {}, containers: {}, compose: {} };
  var lastPath = '';
  var rafId = 0;

  function norm(s) {
    return String(s || '').trim().toLowerCase();
  }

  function normContainer(s) {
    return String(s || '').trim().replace(/^\/+/, '').toLowerCase();
  }

  function findWrapper(img) {
    var node = img && img.parentElement;
    for (var depth = 0; depth < 3 && node; depth++) {
      var cls = typeof node.className === 'string' ? node.className : '';
      if (node.nextElementSibling && (cls.indexOf('relative') >= 0 || cls.indexOf('42px') >= 0)) {
        return node;
      }
      node = node.parentElement;
    }
    node = img && img.parentElement;
    for (var d = 0; d < 3 && node; d++) {
      if (node.nextElementSibling) return node;
      node = node.parentElement;
    }
    return null;
  }

  function firstLeafText(node) {
    if (!node) return '';
    var children = node.children;
    if (!children || !children.length) {
      var t = String(node.textContent || '').trim();
      return t ? t.split(/\r?\n/)[0].trim() : '';
    }
    for (var i = 0; i < children.length; i++) {
      var hit = firstLeafText(children[i]);
      if (hit) return hit;
    }
    return '';
  }

  function extractName(wrapper) {
    var sib = wrapper ? wrapper.nextElementSibling : null;
    if (!sib) return '';
    if (sib.getAttribute) {
      var ownTitle = sib.getAttribute('title');
      if (ownTitle) return ownTitle.trim();
    }
    if (sib.querySelector) {
      var titled = sib.querySelector('[title]');
      if (titled && titled.getAttribute) {
        var title = titled.getAttribute('title');
        if (title) return title.trim();
      }
    }
    return firstLeafText(sib);
  }

  function resolveTarget(img, origSrc, pathname) {
    var wrapper = findWrapper(img);
    if (!wrapper) return '';
    var name = extractName(wrapper);
    if (!name) return '';

    // Rule 1: Compose 列表卡片 yT 与详情弹窗 RT（原图含 project-）
    if (origSrc.indexOf('project-') >= 0) {
      return mapData.compose[norm(name)] || '';
    }

    // Rule 2: 容器独立图标（容器页 Wk / 容器详情 / Compose 详情内容器子列表 NT）
    var inImagePage = pathname.indexOf('/image') >= 0;
    var isContainerContext = !inImagePage && (
      pathname.indexOf('/container') >= 0 ||
      origSrc.indexOf('default-icon-') >= 0 ||
      origSrc.indexOf('container-icon-') >= 0 ||
      pathname.indexOf('/compose') >= 0
    );
    if (isContainerContext) {
      return mapData.containers[normContainer(name)] || '';
    }

    // Rule 3: 本地镜像兜底（无原生 slug / 未命中默认图）
    if (inImagePage) {
      return mapData.images[norm(name)] || '';
    }
    return '';
  }

  function apply() {
    rafId = 0;
    var root = document.body || document.documentElement;
    if (!root || !root.querySelectorAll) return;
    var pathname = (typeof location !== 'undefined' && location && location.pathname) || '';
    var imgs = root.querySelectorAll('img');
    for (var i = 0; i < imgs.length; i++) {
      var img = imgs[i];
      var curSrc = img.getAttribute('src') || '';
      if (!img.dataset) img.dataset = {};
      var applied = img.getAttribute('data-fntools-applied') || '';
      var rowName = extractName(img) || '';
      var rowKey = pathname + '|' + rowName;
      var prevRowKey = img.dataset.fntoolsRowKey || '';
      if (prevRowKey && prevRowKey !== rowKey) {
        // SPA 节点复用给了不同条目：丢弃旧条目的原图缓存，避免无自定义图时错恢复成上一个条目的原图
        delete img.dataset.fntoolsOrigSrc;
        if (curSrc.indexOf(PREFIX + '/') !== 0) {
          img.removeAttribute('data-fntools-applied');
          applied = '';
        }
      }
      img.dataset.fntoolsRowKey = rowKey;
      if (curSrc !== applied && curSrc.indexOf(PREFIX + '/') !== 0) {
        if (!img.dataset.fntoolsOrigSrc || !applied) {
          img.dataset.fntoolsOrigSrc = curSrc;
        }
      }
      var origSrc = img.dataset.fntoolsOrigSrc || curSrc;
      var targetUrl = resolveTarget(img, origSrc, pathname);
      if (targetUrl) {
        if (curSrc !== targetUrl || applied !== targetUrl) {
          img.setAttribute('src', targetUrl);
          img.setAttribute('data-fntools-applied', targetUrl);
        }
      } else if (applied) {
        if (img.dataset.fntoolsOrigSrc) {
          img.setAttribute('src', img.dataset.fntoolsOrigSrc);
        }
        img.removeAttribute('data-fntools-applied');
      }
    }
  }

  function scheduleApply() {
    if (rafId) return;
    if (typeof requestAnimationFrame === 'function') {
      rafId = requestAnimationFrame(apply);
    } else if (typeof setTimeout === 'function') {
      rafId = setTimeout(apply, 16);
    } else {
      apply();
    }
  }

  var mapSeq = 0;
  function loadMap() {
    if (typeof fetch !== 'function') return Promise.resolve();
    var seq = ++mapSeq;
    return fetch(MAP_URL + '?t=' + Date.now(), { cache: 'no-store' })
      .then(function (r) { return r && r.ok ? r.json() : null; })
      .then(function (d) {
        if (seq !== mapSeq || !d || typeof d !== 'object') return;
        mapData = {
          images: d.images && typeof d.images === 'object' ? d.images : {},
          containers: d.containers && typeof d.containers === 'object' ? d.containers : {},
          compose: d.compose && typeof d.compose === 'object' ? d.compose : {}
        };
        apply();
      })
      .catch(function () {});
  }

  function watchNavigation() {
    var cur = (typeof location !== 'undefined' && location && location.pathname) || '';
    if (cur !== lastPath) {
      lastPath = cur;
      loadMap();
    }
  }

  function boot() {
    lastPath = (typeof location !== 'undefined' && location && location.pathname) || '';
    loadMap();
    var target = document.body || document.documentElement;
    if (target && typeof MutationObserver === 'function') {
      try {
        new MutationObserver(function () {
          watchNavigation();
          scheduleApply();
        }).observe(target, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ['src']
        });
      } catch (e) { /* ignore */ }
    }
    if (typeof document !== 'undefined' && document && document.addEventListener) {
      document.addEventListener('visibilitychange', function () {
        if (!document.hidden) loadMap();
      });
    }
    if (typeof window !== 'undefined' && window && window.addEventListener) {
      window.addEventListener('popstate', watchNavigation);
      window.addEventListener('hashchange', watchNavigation);
    }
    if (typeof setInterval === 'function') {
      setInterval(loadMap, 15000);
    }
  }

  if (typeof document !== 'undefined' && document && document.readyState === 'loading' && document.addEventListener) {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
"""


def is_mounted() -> bool:
    return _bind_mount.is_mounted(DOCKER_HTML)


def _images_dir() -> Path:
    mod = sys.modules.get("patches.docker_icon_manager")
    if mod is not None:
        cfg_dir = getattr(mod, "FNOS_ICONS_DIR", None)
        if isinstance(cfg_dir, Path) and cfg_dir != _DEFAULT_IMAGES_DIR:
            return cfg_dir
    if STATIC_DIR != _DEFAULT_STATIC_DIR:
        return STATIC_DIR.parent
    return _DEFAULT_IMAGES_DIR


def _list_containers(*, raise_on_error: bool = False) -> list[Any]:
    mod = sys.modules.get("patches.docker_icon_manager")
    sock = getattr(mod, "DOCKER_SOCKET", None) if mod is not None else None
    socket_path = str(sock) if sock is not None else DEFAULT_DOCKER_SOCKET
    try:
        return DockerClient(socket_path).list_containers()
    except DockerUnavailable:
        if raise_on_error:
            raise
        return []


_COMPOSE_FILENAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
_COMPOSE_IMAGE_RE = re.compile(r"""^\s*(?:-\s*)?image\s*:\s*(.+?)\s*$""")
_COMPOSE_ENV_DEFAULT_RE = re.compile(r"""\$\{[^}:]+:-([^}]*)\}""")
_MAX_COMPOSE_YAML_BYTES = 256 * 1024


def _list_compose_projects() -> list[dict[str, str]]:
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


def _compose_yaml_images(folder: str) -> list[str]:
    """从 Compose 项目目录的 compose yaml 中只读提取 `image:` 列表（纯正则，无第三方 yaml 依赖）。"""
    folder = str(folder or "").strip()
    if not folder:
        return []
    base = Path(folder)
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
                # 仅进入标准块级 services: 段；忽略 x-* 扩展及流式/未知顶层结构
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
        # 去掉行尾注释（在引号外）
        if val and val[0] in ("'", '"') and val.endswith(val[0]) and len(val) >= 2:
            val = val[1:-1].strip()
        else:
            val = val.split(" #", 1)[0].strip().strip("'\"")
        # 展开 ${VAR:-default} 默认值，保留剩余未展开变量则跳过
        val = _COMPOSE_ENV_DEFAULT_RE.sub(r"\1", val).strip()
        if not val or "$" in val:
            continue
        if val not in images:
            images.append(val)
    return images


def read_existing_icon_bytes(reuse_source: str, reuse_name: str) -> bytes | None:
    """从本机已保存的图标中按 source/name 安全读取 PNG 字节（跨目标一键复用）。"""
    src = str(reuse_source or "").strip()
    name = str(reuse_name or "").strip()
    if src not in {"docker", "container", "image-fallback", "compose", "app"} or not name:
        return None
    from . import patch as _patch
    pid = {"compose": "compose-icons", "app": "fnos-app-icons"}.get(src, "docker-icon-manager")
    p = _patch.get(pid)
    if p is None or not hasattr(p, "icon_bytes"):
        return None
    return p.icon_bytes(src, name)


def resolve_compose_inherited(
    projects: list[dict[str, str]] | None = None,
    *,
    containers: list[Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """按 com.docker.compose.project 为未单独设图的 Compose 项目解析可继承的镜像图标。

    仅在 docker-icon-manager 启用时生效；优先复用已分配的镜像图标（`/docker/images/<slug>.png`），
    其次复用本地已有镜像图标与无 slug 镜像兜底图。
    """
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
    if containers is None:
        containers = _list_containers()
    if projects is None:
        projects = _list_compose_projects()
    if not containers and not projects:
        return {}

    # 预构建无 slug 兜底镜像按 image/key 的反查表
    fallback_by_key: dict[str, tuple[str, dict[str, Any]]] = {}
    for stem, entry in fallback_assignments.items():
        if not isinstance(entry, dict):
            continue
        if not (STATIC_DIR / "images" / f"{stem}.png").is_file():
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
                "url": f"{PUBLIC_PREFIX}/images/{stem}.png?v={at}",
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

        # 无运行/已创建容器时，读项目目录 docker-compose.yml 的 image 字段继承已有镜像图标
        folder = proj_folders.get(nk, "")
        if folder:
            yaml_ranked: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
            for idx, img in enumerate(_compose_yaml_images(folder)):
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


def _build_map() -> tuple[dict[str, dict[str, str]], bool]:
    """汇总 docker-icon-manager 与 compose-icons 的同源映射与是否需要挂载。"""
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
                if not (STATIC_DIR / "images" / f"{stem}.png").is_file():
                    continue
                url = f"{PUBLIC_PREFIX}/images/{stem}.png?v={entry.get('at', 0)}"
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
                if not stem or not (STATIC_DIR / "containers" / f"{stem}.png").is_file():
                    continue
                url = f"{PUBLIC_PREFIX}/containers/{stem}.png?v={entry.get('at', 0)}"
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
                if not stem or not (STATIC_DIR / "compose" / f"{stem}.png").is_file():
                    continue
                url = f"{PUBLIC_PREFIX}/compose/{stem}.png?v={entry.get('at', 0)}"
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
            # Docker daemon 暂不可用时仅保留上一次已发布的「继承」映射（排除显式 compose 图标），避免误复活已删图标
            try:
                prev_map = json.loads((STATIC_DIR / "map.json").read_text(encoding="utf-8"))
                prev_compose = prev_map.get("compose") if isinstance(prev_map, dict) else None
                explicit_prefix = f"{PUBLIC_PREFIX}/compose/"
                if isinstance(prev_compose, dict):
                    for nk, url in prev_compose.items():
                        if (nk not in explicit_keys
                                and isinstance(url, str) and url
                                and not url.startswith(explicit_prefix)):
                            compose_map[nk] = url
            except (OSError, ValueError):
                pass

    has_docker_web = docker_enabled and bool(
        (docker_state.get("container_assignments") or {}) or
        (docker_state.get("fallback_image_assignments") or {})
    )
    needed = compose_enabled or has_docker_web
    return {
        "images": images_map,
        "containers": containers_map,
        "compose": compose_map,
    }, needed


@operation_locked
def sync_docker_web_mount(*, dry_run: bool = False) -> dict[str, Any]:
    """按当前启用状态与映射需求同步 STATIC_DIR、map.json 与 DOCKER_HTML 只读挂载。"""
    mapping, needed = _build_map()
    mounted = _bind_mount.is_mounted(DOCKER_HTML)

    if not needed:
        if dry_run:
            return {"ok": True, "needed": False, "mounted": mounted, "dry_run": True}
        ok, msg = _bind_mount.bind_umount(DOCKER_HTML, dry_run=False)
        if not ok:
            return {"ok": False, "needed": False, "mounted": _bind_mount.is_mounted(DOCKER_HTML), "message": msg}
        shutil.rmtree(STATIC_DIR, ignore_errors=True)
        shutil.rmtree(_data_dir(), ignore_errors=True)
        return {"ok": True, "needed": False, "mounted": False, "message": "已解除挂载"}

    if not DOCKER_HTML.is_file():
        return {"ok": False, "needed": True, "mounted": mounted, "message": "未找到飞牛 Docker 页面入口文件"}

    if dry_run:
        return {"ok": True, "needed": True, "mounted": mounted, "dry_run": True}

    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    patch_bytes = CLIENT_PATCH_JS.encode("utf-8")
    patch_sha = _sha256(patch_bytes)
    _backup.atomic_write(str(STATIC_DIR / "patch.js"), patch_bytes, mode=0o644)
    map_bytes = json.dumps(mapping, ensure_ascii=False).encode("utf-8")
    _backup.atomic_write(str(STATIC_DIR / "map.json"), map_bytes, mode=0o644)

    meta = _load_meta()
    html_copy = _html_copy_path()
    pending_meta: dict[str, Any] = {}

    def write_html_copy(dest: Path) -> None:
        raw_html = DOCKER_HTML.read_text(encoding="utf-8")
        src_sha = _sha256(raw_html.encode("utf-8"))
        injected = build_injected_html(raw_html, patch_sha)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _backup.atomic_write(str(dest), injected.encode("utf-8"), mode=0o644)
        pending_meta.clear()
        pending_meta.update({
            "patch_sha": patch_sha,
            "source_sha256": src_sha,
            "app_version": getattr(_env, "APP_VERSION", ""),
            "updated_at": int(time.time()),
        })

    if not mounted:
        write_html_copy(html_copy)
        ok, msg = _bind_mount.bind_mount_ro(html_copy, DOCKER_HTML)
        if not ok:
            return {"ok": False, "needed": True, "mounted": False, "message": msg}
        if pending_meta:
            _save_meta(pending_meta)
        return {"ok": True, "needed": True, "mounted": True, "message": "已挂载"}

    # 已挂载：当 patch.js 哈希、本地副本缺失或应用版本变更时重新同步底层 HTML（防升级留用旧页）
    if (meta.get("patch_sha") != patch_sha
            or not html_copy.is_file()
            or meta.get("app_version") != getattr(_env, "APP_VERSION", "")):
        ok, msg = _bind_mount.remount_replace(html_copy, DOCKER_HTML, write_html_copy)
        if not ok:
            return {"ok": False, "needed": True, "mounted": _bind_mount.is_mounted(DOCKER_HTML), "message": msg}
        if pending_meta:
            _save_meta(pending_meta)
    return {"ok": True, "needed": True, "mounted": True, "message": "已同步"}


@operation_locked
def refresh_on_start() -> dict[str, Any]:
    """服务启动（如 NAS 重启后）自动检查并恢复只读挂载，不跨版本复用旧 HTML。"""
    _, needed = _build_map()
    if not needed:
        return {"ok": True, "needed": False, "mounted": is_mounted()}
    if not is_mounted():
        return sync_docker_web_mount(dry_run=False)
    # 若已处于挂载态，确保 patch.js 与 map.json 存在并更新
    return sync_docker_web_mount(dry_run=False)
