"""Compose 项目图标：注入前端脚本，给飞牛 Docker 界面的项目卡片换图标。

为什么必须注入（真机确认）：
  * 项目卡片在前端是 `src: (i?.icon) || 默认项目图`，也就是**飞牛本来就支持项目图标字段**；
  * 但这个字段由 dockermgr 下发，它的存储位置（疑似挂在 SAC 快捷方式服务上）
    从外部写不进去，所以只能在前端把图标换掉。
  * 这里采用 fndesk 式的轻量做法：往 `/usr/trim/www/apps/docker/index.html`（仅 3 KB）
    注入一个 loader，由它加载本补丁提供的脚本，在页面里按项目名替换卡片图标。
    **不碰 42 MB 的 webpack bundle，也不碰 68 MB 的 www.zip**（NaviCon 为此写了 1841 行）。

代价与兜底：飞牛系统升级若覆盖了 index.html，注入会消失——面板据此提示
「未注入，请重新应用」，而不是静默失效。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from clients import secure_download
from clients.icon_library import IconLibrary, IconLibraryError, is_png
from core import backup as _backup
from core import env as _env
from core import store as _store
from core.locking import operation_locked
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

LOG = logging.getLogger("fntools.composeicons")

PATCH_ID = "compose-icons"
#: 页面被系统重建后，最多等这么久自动补回注入
WATCH_INTERVAL = 90.0
#: 飞牛 Docker 页面的入口文件（很小，注入一个 loader 即可）
FNOS_DOCKER_INDEX = Path("/usr/trim/www/apps/docker/index.html")
#: Compose 项目清单（飞牛自己维护，界面显示的就是它）
DOCKERMGR_CONF = Path("/usr/trim/etc/dockermgr.conf")
#: 与容器图标共用的图标索引
LIBRARY_INDEX = Path(__file__).resolve().parent.parent / "data" / "docker_icons.json"

MARKER_START = "<!-- fntools-compose-icons:start -->"
MARKER_END = "<!-- fntools-compose-icons:end -->"
MAX_ICON_BYTES = 5 * 1024 * 1024
DEFAULT_SOURCE = "hd"
#: 面板默认端口（loader 里用 location.hostname 动态拼，不写死 IP）
DEFAULT_PORT = 18080


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_project(name: str) -> str:
    """项目名 -> 安全的文件名主干。"""
    value = (name or "").strip().lower()
    if not value or len(value) > 64:
        return ""
    if "/" in value or "\\" in value or ".." in value:
        return ""
    cleaned = "".join(c for c in value if c.isalnum() or c in "._-")
    return "" if not cleaned or cleaned in (".", "..") else cleaned


def build_loader_tag(port: int = DEFAULT_PORT) -> str:
    """注入到 index.html 的 loader：动态取当前主机名，避免写死 IP。"""
    js = (
        "!function(){try{"
        "var s=document.createElement('script');"
        f"s.src=location.protocol+'//'+location.hostname+':{port}"
        "/api/patch-custom/compose-icons/script.js?t='+Date.now();"
        "s.defer=true;document.head.appendChild(s);"
        "}catch(e){console.error('[FnTools compose icons]',e);}}();"
    )
    return f"{MARKER_START}<script>{js}</script>{MARKER_END}"


def strip_marker(text: str) -> str:
    """精确移除本补丁注入的片段（保留文件里其他改动）。"""
    start = text.find(MARKER_START)
    if start < 0:
        return text
    end = text.find(MARKER_END, start)
    if end < 0:
        return text[:start]
    return text[:start] + text[end + len(MARKER_END):]


def _inject_text(text: str, port: int = DEFAULT_PORT) -> str:
    """把 loader 插到 ``</head>`` 前。

    标记块必须自包含（不额外插入换行），否则 revert 后文件与原文不完全一致。
    """
    cleaned = strip_marker(text)
    if "</head>" in cleaned:
        return cleaned.replace("</head>", f"{build_loader_tag(port)}</head>", 1)
    return cleaned + build_loader_tag(port)


#: 注入到 Docker 页面里的运行时代码：按项目名把卡片默认图标换成自定义图标。
CLIENT_SCRIPT = r"""
(function () {
  // Scripts execute in the Docker document, not in their own URL's origin.
  var script = document.currentScript;
  if (!script || !script.src) return;
  var BASE = new URL(script.src).origin;
  var API = BASE + '/api/patch-custom/compose-icons';
  var mapping = {};
  var norm = function (s) { return (s || '').toLowerCase().replace(/[^a-z0-9]/g, ''); };
  var keys = [];

  function apply() {
    if (!keys.length) return;
    var imgs = document.querySelectorAll('img[src*="project-"], img[data-fntools-compose]');
    for (var i = 0; i < imgs.length; i++) {
      var img = imgs[i];
      var node = img.parentElement, hit = '';
      // 从卡片容器往上找 4 层，用文本匹配项目名
      for (var depth = 0; depth < 4 && node && !hit; depth++) {
        var text = norm(node.textContent);
        for (var k = 0; k < keys.length; k++) {
          if (text.indexOf(norm(keys[k])) >= 0) { hit = keys[k]; break; }
        }
        node = node.parentElement;
      }
      if (!hit) continue;
      var url = new URL(mapping[hit], BASE).href;
      if (img.getAttribute('src') !== url) {
        img.setAttribute('src', url);
        img.setAttribute('data-fntools-compose', '1');
      }
    }
  }

  function loadMap() {
    return fetch(API + '/map', { credentials: 'include' })
      .then(function (r) {
        if (r.status === 401) console.warn('[FnTools Compose] 请先登录工具箱后刷新 Docker 页面');
        return r.ok ? r.json() : null;
      })
      .then(function (d) {
        if (d && d.projects) { mapping = d.projects; keys = Object.keys(mapping); }
      })
      .catch(function () {});
  }

  function boot() {
    loadMap().then(function () {
      apply();
      // Docker 页面是 SPA：切换视图会重建 DOM，所以持续观察
      try {
        new MutationObserver(function () { apply(); })
          .observe(document.body, { childList: true, subtree: true });
      } catch (e) { /* 老浏览器忽略 */ }
      setInterval(apply, 3000);
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
"""


@register
class ComposeIcons(Patch):
    meta = PatchMeta(
        id=PATCH_ID,
        group="docker",
        name="Compose 项目图标",
        desc="给飞牛 Docker 界面的 Compose 项目卡片换图标：往页面注入一个小脚本完成替换，"
             "不改动 Docker 配置、不碰 webpack bundle 与 www.zip。",
        version="1.0.0",
        mode="inject",
        risk="medium",
        needs_root=True,
        default_enabled=False,
        requires_paths=[str(FNOS_DOCKER_INDEX)],
        docs="注入 /usr/trim/www/apps/docker/index.html；"
             "该目录会被飞牛从 www.zip 重建，补丁自带守护线程自动补回。",
    )

    def __init__(self) -> None:
        self._watch_started = False

    # ---- 关于自愈：已停用 ----------------------------------------------------
    # 实测（fnOS 1.2.0701）：往 /usr/trim/www/ 写文件后，飞牛会在 **10 秒内**
    # 从 /usr/trim/share/.restore/www.zip 把它还原（index.html 的 SHA-256 回到原值），
    # 并且每次改动都会触发一次 www 重建——前端（含飞牛桌面客户端）在重建瞬间
    # 会出现「连接已断开」。
    #
    # 因此**不能**用「反复重写」来自愈：那会让系统陷入「写→还原→再写」的循环，
    # 既无效又伤客户端。这里保留 _reinject() 作为显式工具（未来若改用
    # 「写 www.zip 归档」的方案，由归档端负责持久化），但不再自动调用。
    def on_start(self, ctx: PatchContext) -> None:
        return

    def _reinject(self) -> bool:
        """把 loader 写回页面（不走补丁事务：此时页面已被系统重置为官方版本）。"""
        try:
            text = FNOS_DOCKER_INDEX.read_text(encoding="utf-8")
        except OSError as exc:
            LOG.info("重新注入时读不到页面：%s", exc)
            return False
        if MARKER_START in text:
            return True
        _backup.atomic_write(str(FNOS_DOCKER_INDEX), _inject_text(text))
        return True

    # ---- 内部工具 -----------------------------------------------------------
    @staticmethod
    def _icons_dir() -> Path:
        return Path(_env.DATA_ROOT) / "compose-icons"

    def _icon_path(self, project: str) -> Path:
        return self._icons_dir() / f"{project}.png"

    @staticmethod
    def _cache_dir() -> Path:
        configured = str(_store.CONFIG.get("icon_cache_dir") or "").strip()
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_absolute():
                return candidate
        return Path(_env.DATA_ROOT) / "icon-cache"

    @staticmethod
    def _local_dir() -> Path:
        configured = str(_store.CONFIG.get("icon_local_dir") or "").strip()
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_absolute():
                return candidate
        return Path(_env.DATA_ROOT) / "icons-local"

    def _library(self) -> IconLibrary:
        return IconLibrary(self._cache_dir(), LIBRARY_INDEX,
                           proxy_url=str(_store.CONFIG.get("poster_proxy_url") or ""),
                           local_dir=self._local_dir())

    def _projects(self) -> list[dict[str, str]]:
        """读取飞牛的 Compose 项目清单（界面显示的就是这份）。"""
        try:
            raw = json.loads(DOCKERMGR_CONF.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            LOG.info("读取 dockermgr 配置失败：%s", exc)
            return []
        projects = raw.get("projects")
        if not isinstance(projects, list):
            return []
        out: list[dict[str, str]] = []
        for item in projects:
            if not isinstance(item, dict):
                continue
            name = safe_project(str(item.get("name") or ""))
            if not name:
                continue
            out.append({"name": name, "folder": str(item.get("folder") or ""),
                        "source": str(item.get("source") or "")})
        out.sort(key=lambda p: p["name"])
        return out

    @staticmethod
    def _assignments() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("assignments")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_assignment(project: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "assignments", project, entry)

    def _injected(self) -> bool:
        try:
            return MARKER_START in FNOS_DOCKER_INDEX.read_text(encoding="utf-8")
        except OSError:
            return False

    # ---- 生命周期 -----------------------------------------------------------
    def check(self, ctx: PatchContext) -> PatchStatus:
        if not FNOS_DOCKER_INDEX.is_file():
            return PatchStatus(available=False, message="未找到飞牛 Docker 页面入口文件")
        projects = self._projects()
        injected = self._injected()
        enabled = bool(_store.patch_state(PATCH_ID).get("enabled"))
        assigned = len(self._assignments())
        missing = [p["name"] for p in projects if p["name"] not in self._assignments()]
        message = f"{len(projects)} 个项目"
        if assigned:
            message += f"，已换 {assigned} 个"
        if enabled and not injected:
            message = ("注入已被飞牛还原：该系统版本对 /usr/trim/www 有秒级保护"
                       "（约 10 秒内从 www.zip 还原），当前无法生效")
        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=None if not enabled else injected,
            message=message,
            details={"projects": len(projects), "assigned": assigned,
                     "injected": injected, "unassigned": len(missing)},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        try:
            text = FNOS_DOCKER_INDEX.read_text(encoding="utf-8")
        except OSError as exc:
            return ApplyResult(ok=False, message=f"无法读取 Docker 页面：{exc}")
        if MARKER_START in text:
            _store.set_patch_state(PATCH_ID, enabled=True)
            return ApplyResult(ok=True, message="页面脚本已在位", actions=["无需重复注入"])
        port = int(ctx.settings.get("port") or DEFAULT_PORT)
        ctx.write(FNOS_DOCKER_INDEX, _inject_text(text, port))
        _store.set_patch_state(PATCH_ID, enabled=True)
        return ApplyResult(
            ok=True, message="已写入注入（注意：飞牛会在约 10 秒内还原 www，届时需改用归档方案）",
            actions=[f"写入 {FNOS_DOCKER_INDEX}"],
            warnings=["该系统版本对 /usr/trim/www 有秒级还原保护，注入无法持久生效"])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        try:
            text = FNOS_DOCKER_INDEX.read_text(encoding="utf-8")
        except OSError as exc:
            return ApplyResult(ok=False, message=f"无法读取 Docker 页面：{exc}")
        if MARKER_START not in text:
            _store.set_patch_state(PATCH_ID, enabled=False)
            return ApplyResult(ok=True, message="页面脚本本就不在，已关闭")
        ctx.write(FNOS_DOCKER_INDEX, strip_marker(text))
        _store.set_patch_state(PATCH_ID, enabled=False)
        return ApplyResult(ok=True, message="已移除页面脚本；已设置的项目图标保留")

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        return (True, "") if self._injected() else (False, "页面里没有找到注入标记")

    def residue_free(self, ctx: PatchContext) -> bool | None:
        # 用标记精确移除自身，不会影响同一文件里的其他改动
        return True

    # ---- 图标写入 -----------------------------------------------------------
    @operation_locked
    def _write_icon(self, project: str, data: bytes, *, source: str, name: str) -> dict[str, Any]:
        safe = safe_project(project)
        if not safe:
            raise ValueError("非法的项目名")
        if not is_png(data):
            raise ValueError("图标内容不是 PNG 图片")
        if len(data) > MAX_ICON_BYTES:
            raise ValueError("图标不能超过 5 MB")
        icons_dir = self._icons_dir()
        icons_dir.mkdir(parents=True, exist_ok=True)
        target = self._icon_path(safe)
        if target.is_symlink():
            raise ValueError("目标图标为符号链接，已拒绝覆盖")
        _backup.atomic_write(target, data, mode=0o644)
        entry = {"project": safe, "source": source, "name": name,
                 "sha256": _sha256(data), "at": int(time.time())}
        self._save_assignment(safe, entry)
        return entry

    def _resolve(self, body: dict) -> tuple[bytes, str, str]:
        source = str(body.get("source") or "").strip()
        name = str(body.get("name") or "").strip()
        if body.get("image_base64"):
            raw = str(body["image_base64"])
            if raw.startswith("data:"):
                _, _, raw = raw.partition(",")
            try:
                return base64.b64decode(raw, validate=True), source or "upload", name
            except (binascii.Error, ValueError) as exc:
                raise ValueError("图标 base64 无法解码") from exc
        if body.get("url"):
            proxy = str(_store.CONFIG.get("poster_proxy_url") or "")
            return (secure_download.download_image(str(body["url"]), proxy_url=proxy),
                    source or "url", name)
        if source and name:
            return self._library().ensure_cached(source, name).read_bytes(), source, name
        raise ValueError("请提供图标库条目、上传内容或图片直链")

    # ---- HTTP 接口 ----------------------------------------------------------
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        route = (path or "/").split("?")[0].rstrip("/") or "/"
        try:
            if route == "/status" and method == "GET":
                return self._api_status()
            if route == "/projects" and method == "GET":
                return self._api_projects()
            if route == "/map" and method == "GET":
                return self._api_map()
            if route == "/assign" and method == "POST":
                return self._api_assign(body)
            if route == "/restore" and method == "POST":
                return self._api_restore(body)
            if route == "/script.js" and method == "GET":
                return 200, CLIENT_SCRIPT
            return None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except IconLibraryError as exc:
            return 502, {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 面板需要看到失败原因
            LOG.exception("Compose 图标接口失败：%s", route)
            return 500, {"error": f"操作失败：{exc}"}

    def _api_status(self) -> tuple[int, Any]:
        projects = self._projects()
        return 200, {
            "index_file": str(FNOS_DOCKER_INDEX),
            "config_file": str(DOCKERMGR_CONF),
            "injected": self._injected(),
            "projects": len(projects),
            "assigned": len(self._assignments()),
            "icons_dir": str(self._icons_dir()),
        }

    def _api_projects(self) -> tuple[int, Any]:
        assignments = self._assignments()
        out = []
        for project in self._projects():
            name = project["name"]
            entry = assignments.get(name) or {}
            target = self._icon_path(name)
            out.append({
                **project,
                "icon": {
                    "assigned": bool(entry),
                    "source": entry.get("source", ""),
                    "name": entry.get("name", ""),
                    "at": entry.get("at", 0),
                    "exists": target.exists(),
                },
            })
        return 200, {"projects": out, "total": len(out),
                     "injected": self._injected()}

    def _api_map(self) -> tuple[int, Any]:
        """给注入脚本用的「项目名 -> 图标地址」映射（未被替换的项目不下发）。"""
        assignments = self._assignments()
        mapping: dict[str, str] = {}
        for project in self._projects():
            name = project["name"]
            if name in assignments and self._icon_path(name).exists():
                mapping[name] = (f"/api/docker-icon?source=compose&name={name}"
                                 f"&v={assignments[name].get('at', 0)}")
        return 200, {"projects": mapping, "count": len(mapping)}

    def _api_assign(self, body: dict) -> tuple[int, Any]:
        project = safe_project(str(body.get("project") or ""))
        if not project:
            raise ValueError("请指定要替换的项目")
        known = {p["name"] for p in self._projects()}
        if project not in known:
            raise ValueError(f"没有这个 Compose 项目：{project}")
        data, source, name = self._resolve(body)
        entry = self._write_icon(project, data, source=source or "library",
                                 name=name or project)
        return 200, {
            "ok": True,
            "project": project,
            "sha256": entry["sha256"],
            "message": "已替换，刷新飞牛 Docker 页面即可看到（项目卡片会自动更新）",
        }

    @operation_locked
    def _api_restore(self, body: dict) -> tuple[int, Any]:
        project = safe_project(str(body.get("project") or ""))
        names = [project] if project else (list(self._assignments()) if body.get("all") else [])
        if not names:
            raise ValueError("请指定项目，或显式传入 all")
        results = []
        for name in names:
            entry = self._assignments().get(name)
            if not entry:
                results.append({"project": name, "status": "skipped", "message": "没有记录"})
                continue
            try:
                if safe_project(name) != name:
                    results.append({"project": name, "status": "skipped", "message": "目标路径不安全，未删除"})
                    continue
                target = self._icon_path(name)
                if target.is_symlink():
                    results.append({"project": name, "status": "skipped", "message": "目标路径不安全，未删除"})
                    continue
                if target.exists() and _sha256(target.read_bytes()) != entry.get("sha256"):
                    results.append({"project": name, "status": "skipped", "message": "文件已被外部修改，未删除"})
                    continue
                target.unlink(missing_ok=True)
                self._save_assignment(name, None)
                results.append({"project": name, "status": "removed", "message": "已还原"})
            except OSError as exc:
                results.append({"project": name, "status": "failed", "message": str(exc)})
        return 200, {"results": results,
                     "restored": sum(1 for r in results if r["status"] == "removed")}

    # ---- 缩略图（供 server.py 的 /api/docker-icon?source=compose） ------------
    def icon_bytes(self, source: str, name: str) -> bytes | None:
        if source != "compose":
            return None
        project = safe_project(name)
        if not project:
            return None
        try:
            target = self._icon_path(project)
            if target.is_file():
                return target.read_bytes()
        except OSError as exc:
            LOG.info("Compose 图标不可读 %s：%s", project, exc)
        return None
