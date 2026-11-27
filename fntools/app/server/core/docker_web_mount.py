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

import json
import logging
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from . import backup as _backup
from . import bind_mount as _bind_mount
from . import env as _env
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

#: 依赖倒置回调：由补丁层（patches._icons.web_map）注册，保持 core 零向上依赖
_MAP_PROVIDER: Callable[[], tuple[dict[str, dict[str, str]], bool]] | None = None


def set_map_provider(
    provider: Callable[[], tuple[dict[str, dict[str, str]], bool]] | None
) -> None:
    global _MAP_PROVIDER
    _MAP_PROVIDER = provider


def _data_dir() -> Path:
    return Path(_env.DATA_ROOT) / DATA_SUBDIR


def _html_copy_path() -> Path:
    return _data_dir() / "index.html"


def _meta_path() -> Path:
    return _data_dir() / "meta.json"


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


def _build_map() -> tuple[dict[str, dict[str, str]], bool]:
    """调用补丁层注册的映射提供者；未注册时安全返回空映射且无需挂载。"""
    if _MAP_PROVIDER is None:
        return {"images": {}, "containers": {}, "compose": {}}, False
    return _MAP_PROVIDER()


@operation_locked
def sync_docker_web_mount(
    *,
    dry_run: bool = False,
    mapping: dict[str, dict[str, str]] | None = None,
    needed: bool | None = None,
) -> dict[str, Any]:
    """按当前启用状态与映射需求同步 STATIC_DIR、map.json 与 DOCKER_HTML 只读挂载。"""
    if mapping is None or needed is None:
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
