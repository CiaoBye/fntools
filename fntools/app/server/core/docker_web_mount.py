"""Docker Web 三页统一图标挂载基座（本地镜像兜底 + 容器独立图标 + Compose 项目）。"""
from __future__ import annotations

import json
import logging
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from . import backup as _backup, bind_mount as _bind_mount, env as _env
from .fs import sha256_bytes as _sha256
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


def _data_dir() -> Path: return Path(_env.DATA_ROOT) / DATA_SUBDIR
def _html_copy_path() -> Path: return _data_dir() / "index.html"
def _meta_path() -> Path: return _data_dir() / "meta.json"


def norm_key(name: str, *, container: bool = False) -> str:
    val = str(name or "").strip()
    return (val.lstrip("/") if container else val).lower()


def _load_meta() -> dict[str, Any]:
    try:
        if (p := _meta_path()).is_file() and isinstance(raw := json.loads(p.read_text(encoding="utf-8")), dict):
            return raw
    except (OSError, ValueError):
        pass
    return {}


def _save_meta(meta: dict[str, Any]) -> None:
    _data_dir().mkdir(parents=True, exist_ok=True)
    _backup.atomic_write(str(_meta_path()), json.dumps(meta, ensure_ascii=False).encode("utf-8"), mode=0o644)


def strip_marker(text: str) -> str:
    if (s := text.find(MARKER_START)) < 0: return text
    return text[:s] if (e := text.find(MARKER_END, s)) < 0 else text[:s] + text[e + len(MARKER_END):]


def build_injected_html(source_html: str, patch_sha: str) -> str:
    cleaned = strip_marker(source_html)
    tag = f'{MARKER_START}<script defer src="{PUBLIC_PREFIX}/patch.js?v={patch_sha[:8]}"></script>{MARKER_END}'
    return cleaned.replace("</head>", f"{tag}</head>", 1) if "</head>" in cleaned else cleaned + tag


CLIENT_PATCH_JS = r"""(function () {
  var PREFIX = '/docker/images/fntools-docker', MAP_URL = PREFIX + '/map.json';
  var mapData = { images: {}, containers: {}, compose: {} }, lastPath = '', rafId = 0, mapSeq = 0;
  var norm = function (s) { return String(s || '').trim().toLowerCase(); };
  var normContainer = function (s) { return String(s || '').trim().replace(/^\/+/, '').toLowerCase(); };

  function findWrapper(img) {
    for (var pass = 0; pass < 2; pass++) {
      var node = img && img.parentElement;
      for (var d = 0; d < 3 && node; d++, node = node.parentElement) {
        var cls = typeof node.className === 'string' ? node.className : '';
        if (node.nextElementSibling && (pass || cls.indexOf('relative') >= 0 || cls.indexOf('42px') >= 0)) return node;
      }
    }
    return null;
  }

  function firstLeafText(node) {
    if (!node) return '';
    var ch = node.children;
    if (!ch || !ch.length) {
      var t = String(node.textContent || '').trim();
      return t ? t.split(/\r?\n/)[0].trim() : '';
    }
    for (var i = 0; i < ch.length; i++) {
      var hit = firstLeafText(ch[i]);
      if (hit) return hit;
    }
    return '';
  }

  function extractName(wrapper) {
    var sib = wrapper ? wrapper.nextElementSibling : null;
    if (!sib) return '';
    var t = sib.getAttribute && sib.getAttribute('title');
    if (t) return t.trim();
    var titled = sib.querySelector && sib.querySelector('[title]');
    if (titled && titled.getAttribute && (t = titled.getAttribute('title'))) return t.trim();
    return firstLeafText(sib);
  }

  function resolveTarget(img, origSrc, pathname) {
    var wrapper = findWrapper(img);
    var name = wrapper ? extractName(wrapper) : '';
    if (!name) return '';
    if (origSrc.indexOf('project-') >= 0) return mapData.compose[norm(name)] || '';
    var inImg = pathname.indexOf('/image') >= 0;
    if (!inImg && (pathname.indexOf('/container') >= 0 || origSrc.indexOf('default-icon-') >= 0 ||
        origSrc.indexOf('container-icon-') >= 0 || pathname.indexOf('/compose') >= 0)) {
      return mapData.containers[normContainer(name)] || '';
    }
    return inImg ? (mapData.images[norm(name)] || '') : '';
  }

  function apply() {
    rafId = 0;
    var root = document.body || document.documentElement;
    if (!root || !root.querySelectorAll) return;
    var pathname = (typeof location !== 'undefined' && location && location.pathname) || '';
    var imgs = root.querySelectorAll('img');
    for (var i = 0; i < imgs.length; i++) {
      var img = imgs[i], curSrc = img.getAttribute('src') || '';
      if (!img.dataset) img.dataset = {};
      var applied = img.getAttribute('data-fntools-applied') || '';
      var rowKey = pathname + '|' + (extractName(img) || '');
      if (img.dataset.fntoolsRowKey && img.dataset.fntoolsRowKey !== rowKey) {
        delete img.dataset.fntoolsOrigSrc;
        if (curSrc.indexOf(PREFIX + '/') !== 0) { img.removeAttribute('data-fntools-applied'); applied = ''; }
      }
      img.dataset.fntoolsRowKey = rowKey;
      if (curSrc !== applied && curSrc.indexOf(PREFIX + '/') !== 0 && (!img.dataset.fntoolsOrigSrc || !applied)) {
        img.dataset.fntoolsOrigSrc = curSrc;
      }
      var targetUrl = resolveTarget(img, img.dataset.fntoolsOrigSrc || curSrc, pathname);
      if (targetUrl) {
        if (curSrc !== targetUrl || applied !== targetUrl) {
          img.setAttribute('src', targetUrl);
          img.setAttribute('data-fntools-applied', targetUrl);
        }
      } else if (applied) {
        if (img.dataset.fntoolsOrigSrc) img.setAttribute('src', img.dataset.fntoolsOrigSrc);
        img.removeAttribute('data-fntools-applied');
      }
    }
  }

  function scheduleApply() {
    if (rafId) return;
    if (typeof requestAnimationFrame === 'function') rafId = requestAnimationFrame(apply);
    else if (typeof setTimeout === 'function') rafId = setTimeout(apply, 16);
    else apply();
  }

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
      }).catch(function () {});
  }

  function watchNav() {
    var cur = (typeof location !== 'undefined' && location && location.pathname) || '';
    if (cur !== lastPath) { lastPath = cur; loadMap(); }
  }

  function boot() {
    lastPath = (typeof location !== 'undefined' && location && location.pathname) || '';
    loadMap();
    var target = document.body || document.documentElement;
    if (target && typeof MutationObserver === 'function') {
      try {
        new MutationObserver(function () { watchNav(); scheduleApply(); }).observe(
          target, { childList: true, subtree: true, attributes: true, attributeFilter: ['src'] }
        );
      } catch (e) {}
    }
    if (typeof document !== 'undefined' && document && document.addEventListener) {
      document.addEventListener('visibilitychange', function () { if (!document.hidden) loadMap(); });
    }
    if (typeof window !== 'undefined' && window && window.addEventListener) {
      window.addEventListener('popstate', watchNav);
      window.addEventListener('hashchange', watchNav);
    }
    if (typeof setInterval === 'function') setInterval(loadMap, 15000);
  }

  if (typeof document !== 'undefined' && document && document.readyState === 'loading' && document.addEventListener) {
    document.addEventListener('DOMContentLoaded', boot);
  } else { boot(); }
})();
"""


def is_mounted() -> bool: return _bind_mount.is_mounted(DOCKER_HTML)
def _build_map() -> tuple[dict[str, dict[str, str]], bool]: return {"images": {}, "containers": {}, "compose": {}}, False


@operation_locked
def sync_docker_web_mount(*, dry_run: bool = False, mapping: dict[str, dict[str, str]] | None = None,
                          needed: bool | None = None, map_provider: Callable[[], tuple[dict[str, dict[str, str]], bool]] | None = None) -> dict[str, Any]:
    if mapping is None or needed is None:
        mapping, needed = (map_provider or _build_map)()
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
    _backup.atomic_write(str(STATIC_DIR / "map.json"), json.dumps(mapping, ensure_ascii=False).encode("utf-8"), mode=0o644)

    meta, html_copy, pending_meta = _load_meta(), _html_copy_path(), {}

    def write_html_copy(dest: Path) -> None:
        raw_html = DOCKER_HTML.read_text(encoding="utf-8")
        dest.parent.mkdir(parents=True, exist_ok=True)
        _backup.atomic_write(str(dest), build_injected_html(raw_html, patch_sha).encode("utf-8"), mode=0o644)
        pending_meta.clear()
        pending_meta.update(patch_sha=patch_sha, source_sha256=_sha256(raw_html.encode("utf-8")),
                            app_version=getattr(_env, "APP_VERSION", ""), updated_at=int(time.time()))

    if not mounted:
        write_html_copy(html_copy)
        ok, msg = _bind_mount.bind_mount_ro(html_copy, DOCKER_HTML)
        if not ok:
            return {"ok": False, "needed": True, "mounted": False, "message": msg}
        if pending_meta: _save_meta(pending_meta)
        return {"ok": True, "needed": True, "mounted": True, "message": "已挂载"}
    if meta.get("patch_sha") != patch_sha or not html_copy.is_file() or meta.get("app_version") != getattr(_env, "APP_VERSION", ""):
        ok, msg = _bind_mount.remount_replace(html_copy, DOCKER_HTML, write_html_copy)
        if not ok:
            return {"ok": False, "needed": True, "mounted": _bind_mount.is_mounted(DOCKER_HTML), "message": msg}
        if pending_meta: _save_meta(pending_meta)
    return {"ok": True, "needed": True, "mounted": True, "message": "已同步"}


@operation_locked
def refresh_on_start(map_provider: Callable[[], tuple[dict[str, dict[str, str]], bool]] | None = None) -> dict[str, Any]:
    mapping, needed = (map_provider or _build_map)()
    return sync_docker_web_mount(mapping=mapping, needed=needed) if needed else {"ok": True, "needed": False, "mounted": is_mounted()}
