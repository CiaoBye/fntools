"""FnTools HTTP 服务：Web 面板 + REST API + Emby Webhook 接收端。

只依赖 Python 标准库，避免在 NAS 上引入额外运行时。
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from core import backup as _backup
from core import env
from core import log as _log
from core import patch as _patch
from core import store as _store

UI_DIR = env.UI_DIR   # 与 server 平级的 ui/ 目录
START_TS = time.time()

# 版本漂移状态：磁盘已装新版本但本进程仍是旧代码（详见 version_watch_loop）
_RESTART_STATE: dict[str, Any] = {"required": False, "disk_version": ""}
# 上一次自动重启前记录的 PID：用于判断「平台是否真的把我们重新拉起过」，
# 避免服务起不来时陷入无限自动重启。
_AUTO_RESTART_PID = 0
# 最近一次发出 restart 的时间：用于判断它是否真的把服务停掉了
_RESTART_ATTEMPT_TS = 0.0

# 允许从面板直接修改的配置项（白名单，避免任意写入）
CONFIG_WHITELIST = {
    "emby_url", "emby_token", "media_base", "media_host", "media_token",
    "image_types", "sync_mode", "max_width", "poll_interval",
    "webhook_token", "sync_enabled", "first_run_mode", "tmdb_token", "tmdb_proxy_url", "poster_proxy_url", "assets_dir",
    "filter_crew", "fanart_token", "fanart_proxy_url",
    "save_local_artist_jpg", "inject_web_button", "music_auto_fill_year",
    "icon_cache_dir", "icon_local_dir", "library_cover_interval",
}

SECRET_KEYS = {"emby_token", "media_token", "tmdb_token", "fanart_token", "webhook_token"}
ADMIN_TOKEN_FILE = env.DATA_ROOT / "admin_token"
SESSION_COOKIE = "fntools_session"
_ADMIN_TOKEN_LOCK = threading.Lock()


def _admin_auth_required() -> bool:
    return str(_store.CONFIG.get("require_admin_token", False)).strip().lower() in {"true", "1"}


def _admin_token() -> str:
    """Read or create the local admin credential; never expose it through HTTP."""
    with _ADMIN_TOKEN_LOCK:
        try:
            token = ADMIN_TOKEN_FILE.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            ADMIN_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            fresh = secrets.token_urlsafe(32)
            try:
                fd = os.open(ADMIN_TOKEN_FILE,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                token = ADMIN_TOKEN_FILE.read_text(encoding="ascii").strip()
            else:
                with os.fdopen(fd, "w", encoding="ascii") as output:
                    output.write(fresh + "\n")
                token = fresh
        if len(token) < 32:
            raise RuntimeError("管理员令牌无效，请检查本地 admin_token 文件")
        return token


def _safe_equal(a: str, b: str) -> bool:
    """常量时间比较；先编码成字节，避免非 ASCII 输入让 compare_digest 抛 TypeError（变成 500）。"""
    return hmac.compare_digest(str(a).encode("utf-8", "surrogateescape"),
                               str(b).encode("utf-8", "surrogateescape"))


def _session_value(token: str, issued_at: int | None = None) -> str:
    issued_at = int(time.time()) if issued_at is None else issued_at
    digest = hmac.new(token.encode("ascii"),
                      f"fntools-session-v1:{issued_at}".encode("ascii"),
                      hashlib.sha256).hexdigest()
    return f"{issued_at}.{digest}"


def _valid_session(token: str, value: str) -> bool:
    timestamp, sep, _ = value.partition(".")
    if not sep or len(timestamp) > 12 or not timestamp.isascii() or not timestamp.isdecimal():
        return False
    issued_at = int(timestamp)
    if not 0 <= time.time() - issued_at <= 86400:
        return False
    return _safe_equal(value, _session_value(token, issued_at))


#: fnOS 远程访问（FN Connect）使用的域名后缀；这些域名的解析不受第三方网页控制。
TRUSTED_HOST_SUFFIXES = (".fnos.net", ".fnnas.net")


def _trusted_host(host_header: str) -> bool:
    """免令牌模式下只接受可信主机名，防止 DNS 重绑定把外部网页变成「同源」。

    IP 字面量、localhost、本机主机名与 FN Connect 域名直接放行；
    自定义域名（如反向代理）可用 `fntools config --set allowed_hosts=a.example,b.example`。
    """
    if not host_header:
        return True
    try:
        host = urllib.parse.urlsplit("//" + host_header).hostname or ""
    except ValueError:
        return False
    host = host.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host == "localhost" or host.endswith(TRUSTED_HOST_SUFFIXES):
        return True
    local = socket.gethostname().lower()
    names = {local, local.split(".")[0], f"{local.split('.')[0]}.local"}
    extra = _store.CONFIG.get("allowed_hosts") or ""
    if isinstance(extra, str):
        extra = extra.split(",")
    elif not isinstance(extra, (list, tuple)):
        extra = []
    names.update(str(x).strip().rstrip(".").lower() for x in extra if str(x).strip())
    return host in names


def _is_private_base(base: str) -> bool:
    """影视登录只允许发往本机/内网 IP 字面量，避免账号密码被送到任意主机。"""
    try:
        host = urllib.parse.urlsplit(base if "//" in base else "//" + base).hostname or ""
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


def _int_arg(value: Any, default: int, lo: int = 1, hi: int = 5000) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * 8}{value[-4:]}"


def public_config() -> dict:
    cfg = _store.CONFIG.all()
    out = {}
    for k, v in cfg.items():
        if k in SECRET_KEYS and isinstance(v, str):
            out[k] = _mask(v)
            out[f"{k}_set"] = bool(v)
        else:
            out[k] = v
    return out


def patch_view(p: _patch.Patch) -> dict:
    if os.environ.get("FNTOOLS_TEST_MODE") == "1":
        # 生命周期测试只需确认注册成功；真实 check 可能探测 NAS 服务，
        # 甚至把发现的凭据写进测试实例的配置文件。
        return {"meta": p.meta.to_dict(),
                "status": _patch.PatchStatus(available=False,
                    message="生命周期测试模式，不检查现网服务").to_dict(),
                "state": {}}
    try:
        st = _patch.status_of(p)
    except Exception as exc:
        st = _patch.PatchStatus(available=False, message=f"检测失败：{exc}")
    state = _store.patch_state(p.meta.id)
    return {
        "meta": p.meta.to_dict(),
        "status": st.to_dict(),
        "state": state,
    }


def is_poster_search_enabled() -> bool:
    if _store.patch_state("poster-search-all-langs").get("enabled"):
        return True
    p = _patch.get("poster-search-all-langs")
    if p:
        try:
            return bool(_patch.status_of(p).enabled)
        except Exception:
            pass
    return False


def _film_browser_port() -> int:
    """影视网页使用自身端口；API 则常经 fnOS 的 5666 网关访问。"""
    for manifest in (Path("/var/apps/trim.media/manifest"),
                     Path("/usr/local/apps/@appcenter/trim.media/manifest")):
        try:
            for line in manifest.read_text(encoding="utf-8").splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip() == "service_port":
                    port = int(value.strip().strip("\"'`"))
                    if 1 <= port <= 65535:
                        return port
        except (OSError, ValueError):
            continue
    return 8005


class _BodyTooLarge(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    server_version = f"FnTools/{env.APP_VERSION}"
    protocol_version = "HTTP/1.1"
    #: 单次读写的超时（秒）。没有它，慢速或半开连接会永久占住一个线程；
    #: 读请求发生在鉴权之前，令牌模式也一样会受影响。
    timeout = 30

    CORS_ALLOWED_PATHS = {
        "/api/patch-custom/poster-search-all-langs/images",
        "/api/patch-custom/poster-search-all-langs/import",
        "/api/tmdb-preview",
        "/api/fn-preview",
        "/api/fanart-preview",
    }
    POSTER_IMAGES_PATHS = CORS_ALLOWED_PATHS
    COMPOSE_MAP_PATH = "/api/patch-custom/compose-icons/map"
    PUBLIC_API_PATHS = {"/api/health", "/api/auth/status", "/api/auth/session",
                        "/api/tmdb-preview", "/api/fn-preview", "/api/fanart-preview",
                        "/api/docker-icon", "/api/patch-custom/compose-icons/script.js"}

    @classmethod
    def _is_cors_allowed(cls, path: str) -> bool:
        if path == cls.COMPOSE_MAP_PATH:
            return True
        if path in cls.CORS_ALLOWED_PATHS:
            return True
        if path.startswith("/api/patch-custom/music-artist-enhancer/"):
            return True
        return False

    def _poster_origin(self, *, music: bool = False) -> str | None:
        """按功能限定同机来源；音乐管理只接受 fnOS 音乐网关。"""
        origin = self.headers.get("Origin", "")
        try:
            parsed = urllib.parse.urlsplit(origin)
            media = urllib.parse.urlsplit(_store.CONFIG.get("media_base") or
                                           "http://127.0.0.1:5666")
            request_host = urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname
            allowed_ports = {media.port or (443 if media.scheme == "https" else 80)}
            if not music:
                allowed_ports.add(_film_browser_port())
            if (parsed.scheme == media.scheme and parsed.hostname in
                    {media.hostname, request_host} and
                    (parsed.port or (443 if parsed.scheme == "https" else 80)) in
                    allowed_ports and
                    not parsed.username and not parsed.password and not parsed.path and
                    not parsed.query and not parsed.fragment):
                return origin
        except ValueError:
            pass
        return None

    def _cors_origin(self, path: str = "") -> str | None:
        """根据路径返回允许的跨域来源。"""
        if path == self.COMPOSE_MAP_PATH:
            # Only this authenticated, read-only map is shared across fnOS
            # ports. No icon assignment or other management API is included.
            origin = self.headers.get("Origin", "")
            try:
                parsed = urllib.parse.urlsplit(origin)
                requested = urllib.parse.urlsplit("//" + self.headers.get("Host", ""))
                if (parsed.scheme in {"http", "https"} and parsed.hostname and
                        parsed.hostname == requested.hostname and not parsed.username and
                        not parsed.password and not parsed.path and not parsed.query and
                        not parsed.fragment):
                    return origin
            except ValueError:
                pass
            return None
        return (self._poster_origin(
            music=path.startswith("/api/patch-custom/music-artist-enhancer/"))
            if self._is_cors_allowed(path) else None)

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        try:
            parsed = urllib.parse.urlsplit(origin)
            requested = urllib.parse.urlsplit("//" + host)
            return (parsed.scheme in {"http", "https"} and
                    parsed.hostname == requested.hostname and
                    parsed.port == requested.port and
                    not parsed.username and not parsed.password and
                    not parsed.path and not parsed.query and not parsed.fragment)
        except ValueError:
            return False

    def _auth_kind(self) -> str:
        token = _admin_token()
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and _safe_equal(auth[7:].strip(), token):
            return "bearer"
        cookie_header = self.headers.get("Cookie", "")
        for part in cookie_header.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name == SESSION_COOKIE and _valid_session(token, value):
                return "cookie"
        return ""

    def _authorize_api(self, method: str, path: str) -> bool:
        if path in self.PUBLIC_API_PATHS or path in {
                "/api/patch-custom/music-artist-enhancer/script.js",
                "/api/patch-custom/music-artist-enhancer/fnmusic_enhancer.js"}:
            return True
        token_required = _admin_auth_required()
        if not token_required and not _trusted_host(self.headers.get("Host", "")):
            self.json(403, {"error": "不受信任的访问主机名；如使用自定义域名，请在 NAS 终端执行 "
                                     "fntools config --set allowed_hosts=<域名>"})
            return False
        kind = self._auth_kind() if token_required else "local"
        if not kind:
            self.json(401, {"error": "需要管理员授权"})
            return False
        if method in {"POST", "DELETE"} and kind != "bearer":
            # 免令牌模式仍拒绝其他网页的写入。无 Origin 的本机脚本请求
            # 只有在免令牌模式下放行；令牌模式的会话写入必须附带来源。
            origin = self.headers.get("Origin", "")
            if (origin or token_required) and not (
                    self._same_origin() or self._cors_origin(path)):
                self.json(403, {"error": "不允许此来源执行写入"})
                return False
        return True

    def do_OPTIONS(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        origin = self._cors_origin(path)
        if not self._is_cors_allowed(path) or not origin:
            return self.json(403, {"error": "不允许此来源"})
        self._send(204, b"", extra={
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Requested-With",
            "Access-Control-Max-Age": "600",
        })

    # ---- 基础输出 -----------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # 默认不缓存（API 状态必须实时）；静态资源由 _static 通过 extra 覆盖为可校验缓存。
        # 这里必须先合并再发送，否则 extra 会追加出第二个 Cache-Control 头，
        # 客户端对重复头的取值不确定，静态与 API 的策略会互相打架。
        extra = dict(extra or {})
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
        path = urllib.parse.urlsplit(self.path).path
        if self._is_cors_allowed(path):
            origin = self._cors_origin(path)
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Credentials", "true")
                self.send_header("Vary", "Origin")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        # 304 按规范不携带响应体；写入会让客户端把它误解析成后续响应的一部分。
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def json(self, code: int, data: Any) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))

    def text(self, code: int, s: str, ctype: str = "text/plain; charset=utf-8") -> None:
        self._send(code, s.encode("utf-8"), ctype)

    MAX_BODY_BYTES = 1024 * 1024

    def read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        if length > self.MAX_BODY_BYTES:
            raise _BodyTooLarge()
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    #: 面板自身的高频轮询端点：成功时不写日志。
    #: 之前每个 /api/health 都记一行，300 行日志里 95% 是心跳，
    #: 真正有价值的补丁/升级事件被淹没 —— 用户反馈「日志看不出有效信息」。
    QUIET_PATHS = ("/api/health", "/api/logs", "/api/env", "/api/version")

    def log_message(self, fmt: str, *args) -> None:  # 收敛默认 stderr 噪音
        text = fmt % args
        text = re.sub(r"(/hook/emby/)[^ ?\"/]+", r"\1<redacted>", text)
        # 形如 `"GET /api/health HTTP/1.1" 200 -`
        if any(f'"{m} {p}' in text for p in self.QUIET_PATHS for m in ("GET", "POST")):
            if " 200 " in text or " 304 " in text:
                return                      # 成功的心跳不记；失败仍要留下
        _log.info(f"{self.address_string()} {text}", tag="http")

    # ---- 路由 ---------------------------------------------------------------
    def do_GET(self) -> None:
        self._route("GET")

    def do_HEAD(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_DELETE(self) -> None:
        self._route("DELETE")

    def _route(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = dict(urllib.parse.parse_qsl(parsed.query))
        try:
            if os.environ.get("FNTOOLS_TEST_MODE") == "1" and (
                    (path.startswith("/api/") and path not in {
                        "/api/health", "/api/patches", "/api/auth/status",
                        "/api/auth/session"}) or path.startswith("/hook/")):
                return self.json(403, {"error": "生命周期测试模式不执行此操作"})
            if (path in self.POSTER_IMAGES_PATHS and self.headers.get("Origin") and
                    not self._poster_origin()):
                return self.json(403, {"error": "不允许此来源"})
            if path.startswith("/api/"):
                if not self._authorize_api(method, path):
                    return
                self._api(method, path, query)
            elif path.startswith("/hook/"):
                self._hook(method, path)
            elif path in ("/", ""):
                self._static("index.html")
            else:
                self._static(path.lstrip("/"))
        except _BodyTooLarge:
            self.close_connection = True
            self.json(413, {"error": "请求体过大"})
        except Exception as exc:
            _log.error(f"处理 {method} {path} 异常：{exc}")
            import traceback
            _log.error(traceback.format_exc()[-1000:])
            self.json(500, {"error": "服务内部错误，详见应用日志"})

    # ---- REST API -----------------------------------------------------------
    def _api(self, method: str, path: str, query: dict) -> None:
        if path == "/api/auth/status" and method == "GET":
            required = _admin_auth_required()
            return self.json(200, {"required": required,
                                   "authenticated": not required or bool(self._auth_kind()),
                                   "token_file": str(ADMIN_TOKEN_FILE)})

        if path == "/api/auth/session" and method == "POST":
            auth = self.headers.get("Authorization", "")
            token = _admin_token()
            if not (auth.startswith("Bearer ") and
                    _safe_equal(auth[7:].strip(), token)):
                return self.json(401, {"error": "管理员令牌无效"})
            cookie = (f"{SESSION_COOKIE}={_session_value(token)}; Path=/api/; "
                      "HttpOnly; SameSite=Strict; Max-Age=86400")
            if isinstance(self.connection, ssl.SSLSocket):
                cookie += "; Secure"
            return self._send(200, b'{"ok":true}', extra={"Set-Cookie": cookie})

        if path == "/api/auth/logout" and method == "POST":
            return self._send(200, b'{"ok":true}', extra={"Set-Cookie":
                f"{SESSION_COOKIE}=; Path=/api/; HttpOnly; SameSite=Strict; Max-Age=0"})

        # 仅代理固定 TMDB CDN 的图片路径，不接受任意 URL。
        if path == "/api/tmdb-preview" and method == "GET":
            from clients.tmdb import TmdbClient, TmdbError
            if not is_poster_search_enabled():
                return self.json(409, {"error": "海报搜索补丁未启用"})
            try:
                client = TmdbClient("", proxy_url=_store.CONFIG.get("tmdb_proxy_url") or "")
                content = client.download(query.get("path", ""), size="w500")
            except (TmdbError, ValueError):
                return self.json(502, {"error": "TMDB 预览下载失败"})
            ctype = "image/png" if content.startswith(b"\x89PNG") else (
                "image/webp" if content.startswith(b"RIFF") else "image/jpeg")
            return self._send(200, content, ctype, extra={"Cache-Control": "private, max-age=3600"})

        if path == "/api/fn-preview" and method == "GET":
            from clients.fn_cloud import FnCloudClient, FnCloudError
            if not is_poster_search_enabled():
                return self.json(409, {"error": "海报搜索补丁未启用"})
            try:
                size = query.get("size")
                kwargs = {"size": size} if size else {}
                content = FnCloudClient().download(query.get("path", ""), **kwargs)
            except (FnCloudError, ValueError):
                return self.json(502, {"error": "飞牛原生海报预览下载失败"})
            ctype = "image/png" if content.startswith(b"\x89PNG") else (
                "image/webp" if content.startswith(b"RIFF") else "image/jpeg")
            return self._send(200, content, ctype, extra={"Cache-Control": "private, max-age=3600"})

        if path == "/api/fanart-preview" and method == "GET":
            from clients.fanart import FanartClient, FanartError
            if not is_poster_search_enabled():
                return self.json(409, {"error": "海报搜索补丁未启用"})
            try:
                proxy_url = _store.CONFIG.get("fanart_proxy_url") or _store.CONFIG.get("tmdb_proxy_url") or ""
                client = FanartClient("", proxy_url=proxy_url)
                content = client.download(query.get("path", ""), preview=True)
            except (FanartError, ValueError):
                return self.json(502, {"error": "Fanart 预览下载失败"})
            ctype = "image/png" if content.startswith(b"\x89PNG") else (
                "image/webp" if content.startswith(b"RIFF") else "image/jpeg")
            return self._send(200, content, ctype, extra={"Cache-Control": "private, max-age=3600"})

        # 图标缩略图：
        #   source=hd/dash -> 图标库（由本机按需下载并长期缓存，浏览器不必直连 GitHub）
        #   source=app     -> 飞牛系统应用当前图标（会随替换变化，不缓存）
        if path == "/api/docker-icon" and method == "GET":
            source = str(query.get("source") or "hd")
            name = str(query.get("name") or "")
            content = None
            for pid in ("docker-icon-manager", "fnos-app-icons", "compose-icons"):
                p = _patch.get(pid)
                if p is None or not hasattr(p, "icon_bytes"):
                    continue
                content = p.icon_bytes(source, name)
                if content:
                    break
            if not content:
                return self.json(404, {"error": "图标不存在或下载失败"})
            cache = "no-cache" if source == "app" else "private, max-age=86400"
            return self._send(200, content, "image/png", extra={"Cache-Control": cache})

        # GET /api/health
        if path == "/api/health" and method == "GET":
            need_restart, disk_version = env.version_drift()
            if need_restart:
                _RESTART_STATE.update(required=True, disk_version=disk_version)
            return self.json(200, {
                "ok": True,
                "uptime": int(time.time() - START_TS),
                "version": env.APP_VERSION,
                # 面板据此提示「已安装新版本，点此重启生效」
                "code_version": disk_version or env.APP_VERSION,
                "restart_required": bool(_RESTART_STATE["required"]),
            })

        # POST /api/restart：让服务进程退出，交由飞牛（或用户手动）重新拉起以加载新代码。
        # 只在确实检测到版本漂移时执行，避免误操作把正在使用的服务踢掉。
        if path == "/api/restart" and method == "POST":
            need_restart, disk_version = env.version_drift()
            if not need_restart:
                return self.json(409, {
                    "ok": False,
                    "error": f"无需重启：当前运行的已是磁盘上的版本 {env.APP_VERSION}",
                })
            _log.warn(f"收到重启请求，将以新版本 {disk_version} 重新启动", tag="version")

            def _exit_soon() -> None:
                time.sleep(0.6)      # 先把 HTTP 响应发出去再退出
                _log.info("服务退出以应用新版本，等待平台或用户重新启动", tag="version")
                os._exit(0)

            threading.Thread(target=_exit_soon, daemon=True, name="fntools-restart").start()
            return self.json(200, {
                "ok": True,
                "message": f"服务正在重启以加载 {disk_version}，约 5 秒后会自动恢复",
                "target_version": disk_version,
            })

        # GET /api/env
        if path == "/api/env" and method == "GET":
            return self.json(200, env.describe())

        # GET /api/version：版本检测的完整依据（读了哪些路径、读到什么）
        # 用于排查「升级后版本不更新」：读不到安装清单就不会触发自愈，
        # 而表面现象与「重启失败」一模一样，必须能看到卡在哪一步。
        if path == "/api/version" and method == "GET":
            detail = env.version_check_detail()
            probe = "；".join(f"{p} → {why}" for p, why in detail["candidates"])
            return self.json(200, {
                **detail,
                "probe": probe,
            })

        # GET /api/patches
        if path == "/api/patches" and method == "GET":
            return self.json(200, {"patches": [patch_view(p) for p in _patch.all_patches()]})

        # POST /api/patches/enable-recommended
        if path == "/api/patches/enable-recommended" and method == "POST":
            results = []
            for p in _patch.all_patches():
                if getattr(p.meta, "default_enabled", False):
                    try:
                        st = _patch.status_of(p)
                        if st.available and not st.enabled:
                            res = _patch.enable(p)
                            results.append({"id": p.meta.id, "name": p.meta.name, "ok": res.ok, "message": res.message})
                        elif st.enabled:
                            results.append({"id": p.meta.id, "name": p.meta.name, "ok": True, "message": "已处于启用状态"})
                    except Exception as exc:
                        results.append({"id": p.meta.id, "name": p.meta.name, "ok": False, "message": str(exc)})
            return self.json(200, {"ok": True, "results": results})

        if path.startswith("/api/patches/"):
            segs = path.split("/")           # ['', 'api', 'patches', '<id>', ...]
            pid = segs[3] if len(segs) > 3 else ""
            action = segs[4] if len(segs) > 4 else ""
            p = _patch.get(pid)
            if p is None:
                return self.json(404, {"error": f"补丁不存在：{pid}"})

            if not action and method == "GET":
                return self.json(200, patch_view(p))

            if action == "enable" and method == "POST":
                body = self.read_json()
                return self.json(200, _patch.enable(p, dry_run=bool(body.get("dry_run"))).to_dict())
            if action == "disable" and method == "POST":
                body = self.read_json()
                return self.json(200, _patch.disable(p, dry_run=bool(body.get("dry_run"))).to_dict())
            if action == "config" and method == "GET":
                cfg = _store.CONFIG.all()
                keys = set((p.meta.config_schema or {}).keys())
                return self.json(200, {k: _mask(v) if k in SECRET_KEYS and isinstance(v, str) else v
                                       for k, v in cfg.items() if k in keys})
            if action == "logs" and method == "GET":
                n = _int_arg(query.get("lines"), 100)
                return self.json(200, {"lines": _log.tail(env.APP_LOG, n)})
            return self.json(404, {"error": f"未知操作：{action}"})

        # 补丁自定义接口：POST/GET /api/patch-custom/<id>/<...>
        if path.startswith("/api/patch-custom/"):
            segs = path.split("/")
            pid = segs[3] if len(segs) > 3 else ""
            sub = "/" + "/".join(segs[4:]) if len(segs) > 4 else "/"
            p = _patch.get(pid)
            if p is None:
                return self.json(404, {"error": f"补丁不存在：{pid}"})
            body = self.read_json()
            if method == "GET" and query:
                body = {**query, **body}
            res = p.handle_request(method, sub, body)
            if res is None:
                return self.json(404, {"error": f"补丁 {pid} 未实现 {sub}"})
            code, data = res
            if isinstance(data, str):
                ctype = "application/javascript; charset=utf-8" if sub.endswith(".js") else "text/plain; charset=utf-8"
                return self.text(code, data, ctype=ctype)
            return self.json(code, {"ok": code < 400, "data": data} if code >= 400 else data)

        # GET/POST /api/config
        if path == "/api/config":
            if method == "GET":
                return self.json(200, public_config())
            if method == "POST":
                body = self.read_json()
                updates = {}
                for k, v in body.items():
                    if k not in CONFIG_WHITELIST:
                        continue
                    # 掩码值不覆盖真实密钥
                    if k in SECRET_KEYS and isinstance(v, str) and "*" in v:
                        continue
                    if k in ("filter_crew", "save_local_artist_jpg", "inject_web_button",
                             "music_auto_fill_year"):
                        v = v in (True, "true", "True", "1", 1)
                    updates[k] = v
                if updates:
                    _store.CONFIG.update(updates)
                    _log.audit("config.update", detail=",".join(updates.keys()))
                return self.json(200, {"ok": True, "config": public_config()})
            return self.json(405, {"error": "method not allowed"})

        # 备份
        if path == "/api/backups" and method == "GET":
            recs = []
            for r in _backup.list_records():
                recs.append({
                    "backup_id": r.backup_id, "patch_id": r.patch_id,
                    "created_at": r.created_at, "reason": r.reason,
                    "items": len(r.items), "applied": r.applied, "reverted": r.reverted,
                    "phase": r.phase,
                    "applied_at": r.applied_at, "reverted_at": r.reverted_at,
                })
            return self.json(200, {"backups": recs})

        if path.startswith("/api/backups/") and path.endswith("/rollback") and method == "POST":
            bid = path.split("/")[3]
            rec = _backup.find_record(bid)
            if rec is None:
                return self.json(404, {"error": "备份记录不存在"})
            mgr = _backup.BackupManager.__new__(_backup.BackupManager)
            mgr.record = rec
            mgr._counter = 0
            body = self.read_json()
            res = mgr.rollback(force=bool(body.get("force")))
            return self.json(200, {"ok": not (res["errors"] or res["skipped"]), **res})

        if ((path.startswith("/api/backups/") and method == "DELETE") or
                (path.startswith("/api/backups/") and path.endswith("/delete") and method == "POST")):
            bid = path.split("/")[3]
            ok = _backup.delete_record(bid)
            if not ok:
                return self.json(404, {"error": "备份记录不存在或删除失败"})
            return self.json(200, {"ok": True, "message": "备份记录已删除"})

        if path == "/api/backups/prune-reverted" and method == "POST":
            count = _backup.delete_reverted_records()
            return self.json(200, {"ok": True, "count": count, "message": f"已清理 {count} 条已回滚备份记录"})

        if path == "/api/rollback-all" and method == "POST":
            body = self.read_json()
            return self.json(200, _patch.rollback_everything(force=bool(body.get("force"))))

        # 日志
        if path == "/api/logs":
            which = query.get("type") or "app"
            n = _int_arg(query.get("lines"), 200)
            target = env.AUDIT_LOG if which == "audit" else env.APP_LOG
            return self.json(200, {"type": which, "lines": _log.tail(target, n)})

        # Emby 连通性测试
        if path == "/api/test/emby" and method == "POST":
            from clients.emby import EmbyClient
            body = self.read_json()
            cfg = _store.CONFIG.all()
            base = str(body.get("emby_url") or cfg.get("emby_url", "")).rstrip("/")
            configured_base = str(cfg.get("emby_url") or "").rstrip("/")
            supplied = str(body.get("emby_token") or "")
            use_saved = not supplied or "*" in supplied
            if use_saved and base != configured_base:
                return self.json(400, {"ok": False,
                                       "message": "测试其他 Emby 地址时必须提供新的 API Key"})
            token = str(cfg.get("emby_token") or "") if use_saved else supplied
            ok, msg = EmbyClient(base, token).test()
            return self.json(200, {"ok": ok, "message": msg})

        # 飞牛影视：用飞牛账号密码自动换取凭据
        if path == "/api/media/login" and method == "POST":
            from clients.media import MediaClient
            body = self.read_json()
            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            if not username or not password:
                return self.json(400, {"ok": False, "message": "请填写飞牛账号与密码"})
            cfg = _store.CONFIG.all()
            configured = str(cfg.get("media_base") or "http://127.0.0.1:5666")
            base = str(body.get("media_base") or configured)
            if base.rstrip("/") != configured.rstrip("/") and not _is_private_base(base):
                return self.json(400, {"ok": False,
                                       "message": "影视地址必须是本机或内网 IP，已拒绝发送账号密码"})
            client = MediaClient(base, "")
            resp = client.login(username, password)
            if not resp.ok or not client.token:
                msg = resp.error or "登录失败"
                if "Password Incorrect" in msg:
                    msg = "密码错误，请检查飞牛账号密码"
                elif "not found" in msg.lower():
                    msg = "账号不存在"
                _log.audit("media.login", result="fail", detail=f"user={username} {msg}")
                return self.json(200, {"ok": False, "message": msg})

            # 验证取到的凭据确实可用
            verify = MediaClient(base, client.token)
            tok_ok, tok_msg = verify.check_token()
            if not tok_ok:
                _log.audit("media.login", result="fail",
                           detail=f"user={username} token 校验失败：{tok_msg}")
                return self.json(200, {"ok": False,
                                       "message": f"已获取凭据但校验失败：{tok_msg}"})

            # 只保存 token，不保存密码
            _store.CONFIG.update({"media_base": base, "media_token": client.token})
            _log.audit("media.login", result="ok",
                       detail=f"user={username} token 长度={len(client.token)}")
            return self.json(200, {"ok": True, "message": "已自动获取并保存影视凭据",
                                   "token_preview": _mask(client.token)})

        # 清除影视凭据
        if path == "/api/media/logout" and method == "POST":
            _store.CONFIG.set("media_token", "")
            _log.audit("media.logout", detail="清除影视凭据")
            return self.json(200, {"ok": True, "message": "已清除影视凭据"})

        # 飞牛影视连通性测试
        if path == "/api/test/media" and method == "POST":
            from clients.media import MediaClient, discover_local_token
            from clients.fn_cloud import FnCloudClient
            body = self.read_json()
            cfg = _store.CONFIG.all()
            configured_base = str(cfg.get("media_base") or "http://127.0.0.1:5666").rstrip("/")
            base = str(body.get("media_base") or configured_base).rstrip("/")
            supplied = str(body.get("media_token") or "")
            use_saved = not supplied or "*" in supplied
            if use_saved and base != configured_base:
                # 已保存的凭据只发往已保存的地址，避免被转发到任意主机。
                return self.json(400, {"ok": False,
                                       "message": "测试其他影视地址时必须提供新的凭据"})
            token = str(cfg.get("media_token") or "") if use_saved else supplied
            if not token:
                detected = discover_local_token(base)
                if detected:
                    token = detected
                    _store.CONFIG.set("media_token", token)
            client = MediaClient(base, token)
            ver = client.version()
            if not ver.ok:
                return self.json(200, {"ok": False, "message": ver.error or "无法连接"})
            v = (ver.data or {}).get("data", {}).get("version", "")
            compat = FnCloudClient().check_compatibility()
            compat_desc = f"影视自检：{compat['message']}"
            if not token:
                return self.json(200, {"ok": True, "message": f"服务可达（版本 {v}），但未自动读取到 Token；{compat_desc}"})
            tok_ok, tok_msg = client.check_token()
            return self.json(200, {"ok": tok_ok,
                                   "message": f"版本 {v}；" + ("Token 有效（已自动获取）" if tok_ok
                                                               else f"Token 无效：{tok_msg}") + f"；{compat_desc}"})

        return self.json(404, {"error": f"未知接口：{path}"})

    # ---- Webhook ------------------------------------------------------------
    def _hook(self, method: str, path: str) -> None:
        if method != "POST":
            return self.json(405, {"error": "只接受 POST"})
        segs = path.split("/")
        # /hook/emby/<token>
        if len(segs) >= 4 and segs[2] == "emby":
            token = segs[3]
            expected = _store.CONFIG.get("webhook_token")
            if not expected or not _safe_equal(token, expected):
                _log.warn("webhook token 不匹配，已拒绝", tag="hook")
                return self.json(403, {"error": "token 无效"})
            payload = self.read_json()
            p = _patch.get("emby-poster-sync")
            if p is None:
                return self.json(404, {"error": "海报同步补丁未加载"})
            if (not _store.patch_state(p.meta.id).get("enabled") or
                    _store.CONFIG.get("sync_enabled") is False):
                return self.json(200, {"ok": False, "message": "海报同步补丁未启用，事件已忽略"})
            result = p.handle_webhook(payload)
            return self.json(200, result)
        return self.json(404, {"error": "未知 webhook 路径"})

    # ---- 静态资源 -----------------------------------------------------------
    def _static(self, rel: str) -> None:
        if ".." in rel:
            return self.text(400, "bad path")
        target = (UI_DIR / rel).resolve()
        try:
            target.relative_to(UI_DIR.resolve())
        except ValueError:
            return self.text(403, "forbidden")
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            return self.text(404, "not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        # 静态资源一律「必须回源校验」：应用升级后浏览器若继续沿用旧页面，
        # 桌面 iframe 会长时间停留在旧版本，用户看到的现象近似「启动白屏」。
        # 同时用 ETag 支持条件请求 —— 内容没变时只回 304 空响应，
        # 既保证每次都能发现新版本，又不会重复传输整个文件。
        file_stat = target.stat()
        etag = f'"{int(file_stat.st_mtime)}-{file_stat.st_size}"'
        if self.headers.get("If-None-Match") == etag:
            return self._send(304, b"", ctype, extra={
                "Cache-Control": "no-cache, must-revalidate",
                "ETag": etag,
            })
        self._send(200, target.read_bytes(), ctype, extra={
            "Cache-Control": "no-cache, must-revalidate",
            "ETag": etag,
        })


def make_server(port: int | None = None, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    # 注意：端口 0 表示「交给系统分配随机端口」，不能因为 0 是假值就回退到默认端口，
    # 否则测试会去抢占正在运行的实例端口（曾经踩过）。
    if port is None:
        port = env.PORT
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd


def version_watch_loop(interval: int = 10) -> None:
    """监视「装好了新版本、但服务还在跑旧代码」，并主动自愈。

    场景：飞牛装完新包不一定重启服务，于是进程继续加载旧代码 ——
    表现为「装完新版本，面板还是旧版本号，必须手动停用再启用」。

    轮询间隔取 10 秒：指纹只读 7 个源码文件（约 200KB），开销可以忽略，
    而间隔越长，「装完到生效」之间那段用户能看见的空窗就越长
    （面板会显示「需要重启服务」的提示）。

    判据用**代码内容指纹**而不是版本号：
    版本号依赖「找到安装清单」，而清单位置不固定（实测 @appcenter/fntools 下没有
    manifest），读不到就永不触发，现象却和「重启失败」一样，极难排查。
    指纹直接取自服务自己加载的那些文件，磁盘一变即知。

    自愈动作优先调 `cmd/main restart`（先停后起，会加载新代码）；
    找不到脚本时才退化为进程退出，交给平台重新拉起。
    防循环：同一 PID 只尝试一次，且跳过刚启动 20 秒内的进程。
    """
    global _AUTO_RESTART_PID, _RESTART_ATTEMPT_TS

    def _exit_soon() -> None:
        """退出当前进程：交给飞牛平台重新拉起，从而加载磁盘上的新代码。"""
        time.sleep(0.5)
        os._exit(0)

    baseline = env.code_fingerprint()
    while True:
        time.sleep(interval)
        try:
            current = env.code_fingerprint()

            # 代码未变：清理状态
            if not baseline or current == baseline:
                if _RESTART_STATE["required"]:
                    _RESTART_STATE.update(required=False, disk_version="")
                _AUTO_RESTART_PID = 0
                continue

            need_restart, disk_version = env.version_drift()
            disk_version = disk_version or env.code_version() or "(未知版本)"
            if not _RESTART_STATE["required"]:
                _RESTART_STATE.update(required=True, disk_version=disk_version)
                _log.warn(
                    f"检测到磁盘代码已更新（{baseline} → {current}），"
                    f"但本进程仍运行 {env.APP_VERSION}；需要重启以加载新代码",
                    tag="version")

            # 跳过刚启动的进程（避免与平台启动流程抢时序），
            # 且同一 PID 只走一轮自愈（服务起不来时不至于无限重启）。
            if time.time() - START_TS < 20:
                continue
            if _AUTO_RESTART_PID == os.getpid():
                # 已尝试过一轮：若刚发出 restart，给它时间（生效的话本进程会被停掉）；
                # 迟迟没停掉我们 → 降级为直接退出，交给平台重新拉起。
                if _RESTART_ATTEMPT_TS and time.time() - _RESTART_ATTEMPT_TS < 45:
                    continue
                _log.warn("restart 未使服务停止，改为本进程退出以待平台重新拉起", tag="version")
                threading.Thread(target=_exit_soon, daemon=True,
                                 name="fntools-auto-exit").start()
                _RESTART_ATTEMPT_TS = 0.0
                continue

            _AUTO_RESTART_PID = os.getpid()
            script = env.find_restart_script()
            if script is not None:
                _log.warn(f"主动重启服务以应用新代码：{script} restart", tag="version")
                try:
                    subprocess.Popen(
                        ["/bin/bash", str(script), "restart"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=True,
                        # TRIM_APPDEST 必须是**代码根**（…/fntools，其下含 server/），
                        # 而不是脚本所在目录：注册目录 /var/apps/<app> 下没有 server/，
                        # 传错会让 restart 只完成 stop、start 因「程序目录不存在」失败。
                        env={**os.environ,
                             "TRIM_APPDEST": str(env.CODE_ROOT),
                             "TRIM_PKGVAR": str(env.PKG_VAR or env.DATA_ROOT)},
                    )
                    _RESTART_ATTEMPT_TS = time.time()
                    continue
                except Exception as exc:
                    _log.error(f"调用 {script} 失败：{exc}", tag="version")

            _log.warn(f"本进程退出以应用新代码 {disk_version}（由平台重新拉起）", tag="version")
            threading.Thread(target=_exit_soon, daemon=True,
                             name="fntools-auto-exit").start()
        except Exception as exc:
            _log.error(f"版本监视异常：{exc}")


def health_loop(interval: int = 300) -> None:
    """定期校验已启用补丁是否仍然生效。

    必要性：注入型补丁改的是系统/应用的文件，飞牛或影视升级后可能被覆盖，
    此时状态表里仍写着"已启用"，用户会误以为补丁还在工作。
    这里发现不一致就标记 degraded 并注销事件。
    """
    while True:
        time.sleep(interval)
        for p in _patch.all_patches():
            try:
                state = _store.patch_state(p.meta.id)
                if not state.get("enabled"):
                    continue
                try:
                    st = _patch.status_of(p)
                except Exception as exc:
                    _log.error(f"健康检查 {p.meta.id} 异常：{exc}")
                    continue
                if st.enabled and st.healthy is not False:
                    if state.get("degraded"):
                        _store.set_patch_state(p.meta.id, degraded=False,
                                               degraded_reason="")
                    continue
                if not state.get("degraded"):
                    reason = st.message or "补丁似乎已失效（可能被系统或应用升级覆盖）"
                    _store.set_patch_state(p.meta.id, degraded=True,
                                           degraded_reason=reason,
                                           degraded_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                    _log.warn(f"补丁 {p.meta.id} 已失效：{reason}", tag="health")
                    _log.audit("patch.degraded", patch=p.meta.id, result="warn",
                               detail=reason)
            except Exception as exc:  # 单个补丁异常不影响其他补丁
                _log.error(f"健康检查 {p.meta.id} 失败：{exc}")


def serve(port: int | None = None) -> None:
    env.ensure_dirs()
    test_mode = os.environ.get("FNTOOLS_TEST_MODE") == "1"
    # 尝试自动从本地静默提取影视凭据（免前端配置）
    if not test_mode:
        try:
            from clients.media import MediaClient, discover_local_token
            m_base = _store.CONFIG.get("media_base", "http://127.0.0.1:5666")
            cur_tok = _store.CONFIG.get("media_token")
            client = MediaClient(m_base, cur_tok or "")
            tok_valid = client.check_token()[0] if cur_tok else False
            if not tok_valid:
                detected = discover_local_token(m_base)
                if detected:
                    _store.CONFIG.set("media_token", detected)
                    _log.info("已自动探测并载入本地飞牛影视凭据")
        except Exception as exc:
            _log.warn(f"自动探测飞牛影视凭据异常：{exc}")

    loaded = _patch.load_patches()
    _log.info(f"已加载补丁：{', '.join(loaded) or '无'}")
    # 首次启动自动应用推荐默认补丁（如影视前端 UI 增强）
    if not test_mode and not _store.STATE.get("initialized"):
        for p in _patch.all_patches():
            if getattr(p.meta, "default_enabled", False):
                try:
                    st = _patch.status_of(p)
                    if st.available and not st.enabled:
                        res = _patch.enable(p)
                        _log.info(f"首次启动默认应用补丁 {p.meta.id}：{res.message}")
                except Exception as exc:
                    _log.warn(f"首次启动应用补丁 {p.meta.id} 异常：{exc}")
        _store.STATE.set("initialized", True)
    # 恢复已启用补丁的常驻任务，并对物理已生效的注入补丁自动对齐状态及平滑升级
    if not test_mode:
        for p in _patch.all_patches():
            try:
                st = _patch.status_of(p)
                sp = _store.patch_state(p.meta.id)
                if st.enabled and not sp.get("enabled"):
                    _log.info(f"补丁 {p.meta.id} 物理已生效，自动同步状态为已启用")
                    _store.set_patch_state(p.meta.id, enabled=True, message=st.message)
                # 若补丁已开启（无论是在配置中开启还是物理已注入），但检测到处于 legacy 状态，自动平滑升级为最新注入
                if (st.enabled or sp.get("enabled")) and st.available and getattr(st, "details", {}).get("version") == "legacy":
                    _log.info(f"检测到补丁 {p.meta.id} 为历史版本注入，自动执行平滑升级重写...")
                    up_res = _patch.enable(p)
                    _log.info(f"补丁 {p.meta.id} 平滑升级结果：{up_res.message}")
                p.on_start(_patch.build_ctx(p, with_backup=False))
            except Exception as exc:
                _log.error(f"补丁 {p.meta.id} 启动同步失败：{exc}")
        # 补丁健康校验（发现被升级覆盖等情况）
        threading.Thread(target=health_loop, daemon=True, name="fntools-health").start()
        # 版本漂移监视：装好新版本但本进程仍是旧代码时自愈（详见函数注释）
        threading.Thread(target=version_watch_loop, daemon=True, name="fntools-version").start()
    host = "127.0.0.1" if test_mode else "0.0.0.0"
    httpd = make_server(port, host=host)
    _log.info(f"FnTools 服务已启动：http://{host}:{httpd.server_address[1]}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if not test_mode:
            for p in _patch.all_patches():
                try:
                    p.on_stop(_patch.build_ctx(p, with_backup=False))
                except Exception:
                    pass
        httpd.server_close()


if __name__ == "__main__":
    serve()
