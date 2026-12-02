"""补丁：飞牛影视网页端弹幕（御坂弹幕服务 misaka_danmu_server）。

飞牛影视本身没有弹幕。本补丁让影视网页自己加载一个弹幕脚本：

  * 脚本 fntools-danmaku.js 与御坂地址配置 fntools-danmaku.json 写入影视的静态目录
    （/v/static/…），index.html 里挂一个同源的 <script> 标签；
  * 因为是同源静态文件，HTTP、HTTPS、反向代理、FN Connect、App 内嵌网页都能加载，
    不依赖 FnTools 面板端口，也不依赖飞牛的统一网关登录态；
  * 脚本在浏览器里用页面自己的登录 token 读取条目信息，直连御坂 match / 取弹幕。

代价（务必告知用户）：御坂地址含 API token，写在静态配置里，能访问影视网页的人都能读到。
建议在御坂里为它单独建一个有每日调用上限的 token；HTTPS 页面要求御坂地址也是 HTTPS。

启用 / 停用走备份框架：新增的文件停用时删除，index.html 精确移除标签。
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from clients.http_ipv4 import NoRedirectHandler
from core import backup as _backup
from core import store as _store
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

HTML_MARKER_START = "<!-- FnTools:danmaku:start -->"
HTML_MARKER_END = "<!-- FnTools:danmaku:end -->"
URL_KEY = "danmaku_url"

#: 影视静态目录里的位置：static/index.html 同级的 static/ 对应网页路径 /v/static/
STATIC_SUBDIR = "static"
SCRIPT_NAME = "fntools-danmaku.js"
CONFIG_NAME = "fntools-danmaku.json"
SCRIPT_WEB_PATH = f"/v/static/{SCRIPT_NAME}"

HTTP_TIMEOUT = 15
MAX_STATUS_BYTES = 1024 * 1024
WEB_HTML_CANDIDATES = (
    "/usr/local/apps/@appcenter/trim.media/static/index.html",
    "/var/apps/trim.media/target/static/index.html",
)

_MARKER_BLOCK = re.compile(
    rf"{re.escape(HTML_MARKER_START)}.*?{re.escape(HTML_MARKER_END)}", re.DOTALL)


class DanmakuError(RuntimeError):
    pass


def misaka_base(cfg: dict) -> str:
    """校验并规范化御坂地址（含 token 的 /api/v1/<token> 前缀）。"""
    raw = str(cfg.get(URL_KEY) or "").strip().rstrip("/")
    if not raw:
        raise DanmakuError("尚未配置御坂弹幕地址")
    parsed = urllib.parse.urlsplit(raw)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise DanmakuError("御坂弹幕地址须为 http(s)://主机[:端口]/api/v1/<token> 形式")
    return raw


def misaka_status(cfg: dict | None = None) -> dict:
    """从 NAS 侧测试御坂连接（面板「测试御坂连接」）。浏览器侧是否可达取决于访问者的网络。"""
    cfg = cfg if cfg is not None else _store.CONFIG.all()
    try:
        base = misaka_base(cfg)
    except DanmakuError as exc:
        return {"configured": False, "reachable": False, "message": str(exc)}
    req = urllib.request.Request(f"{base}/api/v2/version", headers={
        "Accept": "application/json", "User-Agent": "FnTools-Danmaku"})
    try:
        opener = urllib.request.build_opener(NoRedirectHandler())
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            payload = resp.read(MAX_STATUS_BYTES + 1)
        if len(payload) > MAX_STATUS_BYTES:
            return {"configured": True, "reachable": False, "message": "御坂响应超过大小限制"}
        res = json.loads(payload.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        exc.close()
        return {"configured": True, "reachable": False, "message": f"御坂返回 HTTP {exc.code}"}
    except (ValueError, UnicodeDecodeError):
        return {"configured": True, "reachable": False,
                "message": "御坂返回的不是有效 JSON（地址或 token 是否正确？）"}
    except Exception as exc:
        return {"configured": True, "reachable": False,
                "message": f"无法连接御坂：{type(exc).__name__}"}
    if not isinstance(res, dict) or not res.get("success"):
        return {"configured": True, "reachable": False,
                "message": "御坂拒绝了请求（token 无效或已停用？）"}
    https = base.startswith("https://")
    return {"configured": True, "reachable": True, "https": https,
            "server": str(res.get("serverName") or ""), "version": str(res.get("version") or ""),
            "message": "御坂连接正常" if https else "御坂连接正常（但地址是 HTTP：HTTPS 页面无法使用）"}


def script_source() -> str:
    """弹幕脚本源码（随应用安装的 ui/danmaku_overlay.js）。"""
    here = Path(__file__).resolve()
    for p in (here.parents[2] / "ui" / "danmaku_overlay.js",
              here.parents[1] / "ui" / "danmaku_overlay.js",
              Path("/usr/local/apps/@appcenter/fntools/ui/danmaku_overlay.js")):
        if p.is_file():
            return p.read_text(encoding="utf-8")
    raise DanmakuError("找不到弹幕脚本 danmaku_overlay.js（安装包不完整？）")


def make_inject_tag(script_text: str) -> str:
    """同源 <script> 标签；用脚本内容的短哈希做缓存参数，脚本更新后浏览器自动取新版。"""
    version = hashlib.sha256(script_text.encode("utf-8")).hexdigest()[:10]
    return (f'{HTML_MARKER_START}<script src="{SCRIPT_WEB_PATH}?v={version}" defer></script>'
            f"{HTML_MARKER_END}")


def config_json(cfg: dict) -> str:
    return json.dumps({"base": misaka_base(cfg)}, ensure_ascii=False) + "\n"


def _file_location(path: Path) -> Path:
    return path.parent.resolve() / path.name


# ---- 补丁 -------------------------------------------------------------------
@register
class DanmakuPatch(Patch):
    meta = PatchMeta(
        group="media",
        id="danmaku",
        name="影视弹幕",
        desc="在飞牛影视网页播放页显示弹幕（御坂弹幕服务，弹弹play 兼容）。",
        version="0.2.0",
        mode="inject",
        risk="low",
        needs_root=True,
        default_enabled=False,
        config_schema={
            URL_KEY: {"type": "string", "title": "御坂弹幕地址（含 token）", "secret": True,
                      "placeholder": "https://主机/api/v1/<token>"},
        },
        docs=("需要自行部署 misaka_danmu_server 并在其管理页创建 API token。脚本与御坂地址写入影视静态目录，"
              "由浏览器直连御坂：任何能访问影视网页的人（含未登录访客）均可读取 /v/static/fntools-danmaku.json 中的御坂地址和 token，"
              "建议为它单独建一个有每日调用上限的 token；HTTPS 页面要求御坂地址也是 HTTPS。修改地址后点「应用地址」。"
              "弹幕库里没有的剧集匹配不到，需先在御坂中导入。按 D 键开关弹幕；停用即还原影视入口并删除这两个文件。"),
    )

    # -- 文件定位 ---------------------------------------------------------------
    def _find_web_html(self, ctx: PatchContext | None = None) -> Path | None:
        settings = ctx.settings if ctx else _store.CONFIG.all()
        override = settings.get("media_web_html")
        if override:
            p = Path(override)
            if p.is_file():
                return p
        for c in WEB_HTML_CANDIDATES:
            try:
                if Path(c).is_file():
                    return Path(c)
            except OSError:
                pass
        return None

    def _files(self, ctx: PatchContext | None = None) -> tuple[Path, Path, Path] | None:
        html = self._find_web_html(ctx)
        if not html:
            return None
        static = html.parent / STATIC_SUBDIR
        return html, static / SCRIPT_NAME, static / CONFIG_NAME

    @staticmethod
    def _read(path: Path) -> str:
        return path.read_text(encoding="utf-8")

    @staticmethod
    def _has_valid_marker(text: str) -> bool:
        matches = _MARKER_BLOCK.findall(text)
        return (len(matches) == 1
                and text.count(HTML_MARKER_START) == 1
                and text.count(HTML_MARKER_END) == 1
                and SCRIPT_WEB_PATH in matches[0])

    def _state(self, ctx: PatchContext | None = None) -> dict:
        """当前安装情况：标签 / 脚本 / 配置各自是否就位，配置是否与设置一致。"""
        files = self._files(ctx)
        if not files:
            return {"found": False}
        html, js, cfg_file = files
        settings = ctx.settings if ctx else _store.CONFIG.all()
        try:
            tagged = self._has_valid_marker(self._read(html))
        except (OSError, UnicodeDecodeError):
            tagged = False
        try:
            wanted = config_json(settings)
        except DanmakuError:
            wanted = None
        try:
            cfg_current = cfg_file.is_file() and wanted is not None and self._read(cfg_file) == wanted
        except (OSError, UnicodeDecodeError):
            cfg_current = False
        try:
            js_current = js.is_file() and self._read(js) == script_source()
        except (OSError, UnicodeDecodeError, DanmakuError):
            js_current = False
        return {"found": True, "html": html, "tagged": tagged, "script": js.is_file(),
                "script_current": js_current, "config": cfg_file.is_file(),
                "config_current": cfg_current, "configured": wanted is not None}

    # -- 生命周期 ---------------------------------------------------------------
    def check(self, ctx: PatchContext) -> PatchStatus:
        st = self._state(ctx)
        if not st["found"]:
            return PatchStatus(available=False, message="未找到飞牛影视网页入口文件（请先安装飞牛影视）")
        enabled = bool(_store.patch_state(self.meta.id).get("enabled", False))
        complete = st["tagged"] and st["script"] and st["config"]
        if enabled and not st["tagged"]:
            message = "网页脚本未挂载，可能被飞牛影视升级覆盖，重新启用即可恢复"
        elif enabled and not st["configured"]:
            message = "已挂载，但尚未配置御坂弹幕地址"
        elif enabled and not st["config_current"]:
            message = "御坂地址已修改但尚未应用，请点「应用地址」"
        elif enabled and not st["script_current"]:
            message = "弹幕脚本不是最新版本，重新启用即可更新"
        elif enabled:
            message = "已生效；刷新飞牛影视页面"
        else:
            message = "待启用；启用前请先填写御坂弹幕地址"
        healthy = (complete and st["configured"] and st["config_current"]
                   and st["script_current"]) if enabled else None
        return PatchStatus(
            available=True, enabled=enabled, healthy=healthy, message=message,
            details={"web_html": str(st["html"]), "is_injected": st["tagged"],
                     "configured": st["configured"], "config_current": st["config_current"]},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        files = self._files(ctx)
        if not files:
            return ApplyResult(ok=False, message="未找到飞牛影视网页入口文件，无法挂载")
        html, js, cfg_file = files
        try:
            cfg_text = config_json(ctx.settings)
        except DanmakuError as exc:
            return ApplyResult(ok=False, message=str(exc))
        try:
            script_text = script_source()
            text = self._read(html)
        except (OSError, UnicodeDecodeError, DanmakuError) as exc:
            return ApplyResult(ok=False, message=f"无法读取所需文件：{exc}")
        tag = make_inject_tag(script_text)
        if HTML_MARKER_START in text or HTML_MARKER_END in text:
            if not (text.count(HTML_MARKER_START) == 1 and text.count(HTML_MARKER_END) == 1
                    and _MARKER_BLOCK.search(text)):
                return ApplyResult(ok=False, message="影视网页弹幕注入标记残缺或重复，拒绝改动")
            new_text = _MARKER_BLOCK.sub(lambda _m: tag, text)
        elif "</body>" in text:
            new_text = text.replace("</body>", f"{tag}</body>", 1)
        else:
            return ApplyResult(ok=False, message="影视网页结构异常（缺少 </body>），拒绝改动")
        targets = ((js, script_text, "弹幕脚本"), (cfg_file, cfg_text, "御坂地址配置"),
                   (html, new_text, "影视入口标签"))

        def unchanged(path: Path, content: str) -> bool:
            try:
                return path.is_file() and self._read(path) == content
            except (OSError, UnicodeDecodeError):
                return False

        actions: list[str] = []
        for path, content, what in targets:
            if not unchanged(path, content):
                ctx.write(path, content)
                actions.append(f"已写入{what}：{path.name}")
        message = "已在飞牛影视网页端挂载弹幕脚本" if actions else "影视弹幕已处于最新状态"
        warnings = []
        if misaka_base(ctx.settings).startswith("http://"):
            warnings.append("御坂地址是 HTTP：通过 HTTPS 访问影视时浏览器会拦截，需要 HTTPS 地址")
        return ApplyResult(ok=True, message=message, actions=actions, warnings=warnings)

    def revert(self, ctx: PatchContext) -> ApplyResult:
        files = self._files(ctx)
        actions: list[str] = []
        if files:
            html, js, cfg_file = files
            if html.is_file():
                try:
                    text = self._read(html)
                    if HTML_MARKER_START in text or HTML_MARKER_END in text:
                        clean, count = _MARKER_BLOCK.subn("", text)
                        if count == 0 or HTML_MARKER_START in clean or HTML_MARKER_END in clean:
                            return ApplyResult(ok=False, message="影视网页弹幕注入标记残缺，无法安全移除")
                        if not ctx.dry_run:
                            _backup.atomic_write(html, clean)
                        actions.append("已移除影视入口标签")
                except (OSError, UnicodeDecodeError) as exc:
                    return ApplyResult(ok=False, message=f"无法还原影视入口文件：{exc}")
            actions.extend(self._remove_untracked_static(ctx, js, cfg_file))
        return ApplyResult(ok=True, message="影视弹幕已移除", actions=actions)

    def _remove_untracked_static(self, ctx: PatchContext, js: Path, cfg_file: Path) -> list[str]:
        source_id = ctx.backup.record.meta.get("source_backup_id") if ctx.backup else None
        source = _backup.find_record(source_id) if source_id else None
        if source_id and (source is None or source.patch_id != self.meta.id
                          or source.meta.get("recovery_role") == "revert"):
            return []
        # 已还原的记录仍能证明文件有原始基线；重试停用时也应保留该路径。
        covered = {_file_location(Path(item.path)) for item in source.items} if source else set()
        actions: list[str] = []
        for path, expected in ((js, script_source), (cfg_file, lambda: config_json(ctx.settings))):
            if path.is_symlink() or not path.is_file() or _file_location(path) in covered:
                continue
            try:
                digest = hashlib.sha256(expected().encode("utf-8")).hexdigest()
            except DanmakuError:
                continue
            if _backup.sha256_file(path) == digest:
                if not ctx.dry_run:
                    path.unlink()
                actions.append(f"已删除 {path.name}")
        return actions

    def rollback_drift_filter(self, ctx: PatchContext) -> Callable[[_backup.BackupItem, Path], bool] | None:
        files = self._files(ctx)
        if not files:
            return None
        html = files[0]
        text = self._read(html)
        if HTML_MARKER_START in text or HTML_MARKER_END in text:
            return None
        location = _file_location(html)
        return lambda item, path: _file_location(path) == location

    def residue_free(self, ctx: PatchContext) -> bool | None:
        files = self._files(ctx)
        if not files:
            return None
        html, js, cfg_file = files
        try:
            text = self._read(html)
            return (HTML_MARKER_START not in text and HTML_MARKER_END not in text
                    and not js.exists() and not cfg_file.exists())
        except (OSError, UnicodeDecodeError):
            return None

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        st = self._state(ctx)
        if not st.get("found"):
            return False, "未找到影视入口文件"
        if not (st["tagged"] and st["script"] and st["config"]):
            return False, "弹幕脚本、地址配置或入口标签未完整写入"
        return True, ""

    # -- HTTP ------------------------------------------------------------------
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if method == "GET" and path == "/status":
            return 200, misaka_status()
        return None
