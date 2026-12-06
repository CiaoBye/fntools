"""FnTools HTTP 服务：Web 面板 + REST API + Emby Webhook 接收端。

只依赖 Python 标准库，避免在 NAS 上引入额外运行时。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import mimetypes
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from core import backup as _backup
from core import env
from core import log as _log
from core import patch as _patch
from core import store as _store
import server_auth as _auth
from server_lifecycle import FnToolsHTTPServer, health_loop, worker_loop
import server_routes as _routes

UI_DIR = env.UI_DIR
START_TS = time.time()

# 版本漂移状态：磁盘已装新版本但本进程仍是旧代码（详见 version_watch_loop）
_RESTART_STATE: dict[str, Any] = {"required": False, "disk_version": ""}
_AUTO_RESTART_PID = 0
_RESTART_ATTEMPT_TS = 0.0

# 配置白名单、敏感键与地址-凭据联动均以 core.store 为唯一权威来源
CONFIG_WHITELIST = _store.CONFIG_WHITELIST
SECRET_KEYS = _store.SECRET_KEYS
ADDRESS_CREDENTIALS = _store.ADDRESS_CREDENTIALS
ADMIN_TOKEN_FILE = env.DATA_ROOT / "admin_token"
AUTH_POLICY_SENTINEL = env.DATA_ROOT / ".auth_required"
SESSION_COOKIE = _auth.SESSION_COOKIE
SESSION_REVOKE_FILE = env.DATA_ROOT / "revoked_sessions.json"
SESSION_TTL = _auth.SESSION_TTL
TRUSTED_HOST_SUFFIXES = _auth.TRUSTED_HOST_SUFFIXES
_ADMIN_TOKEN_LOCK = threading.Lock()
_SESSION_LOCK = threading.Lock()

# ---- 鉴权与会话薄绑定（保持模块级属性可被测试按需打桩） --------------------
_auth_policy_sentinel = _auth.auth_policy_sentinel
_data_root_drifted = _auth.data_root_drifted
_admin_auth_required = _auth.admin_auth_required
_safe_equal = _auth.safe_equal
_extract_bearer = _auth.extract_bearer_token
_session_value = _auth.session_value
_session_key = _auth.session_key
_trusted_host = _auth.trusted_host
_is_private_base = _auth.is_private_base
_film_browser_port = _auth.film_browser_port
_mask = _store.mask_secret


def _admin_token() -> str:
    return _auth.read_or_create_admin_token(ADMIN_TOKEN_FILE, _ADMIN_TOKEN_LOCK)


def _ensure_auth_artifacts() -> None:
    _auth.ensure_auth_artifacts(ADMIN_TOKEN_FILE, _ADMIN_TOKEN_LOCK)


_MULTI_SLASH_RE = re.compile(r"/+")


def _normalize_request_target(raw: str) -> tuple[str, dict[str, str]]:
    """规范化请求路径与查询串，避免 //api/... 被 urlparse 误判为 netloc 绕过 /api/ 鉴权。"""
    s = (raw or "/").split("#", 1)[0]
    raw_path, sep, raw_query = s.partition("?")
    if raw_path.startswith(("http://", "https://")):
        raw_path = urllib.parse.urlsplit(raw_path).path
    if not raw_path.startswith("/"):
        raw_path = "/" + raw_path
    clean_path = (_MULTI_SLASH_RE.sub("/", raw_path) if "//" in raw_path else raw_path).rstrip("/") or "/"
    return clean_path, (dict(urllib.parse.parse_qsl(raw_query)) if sep and raw_query else {})


def _revoked_sessions(*, strict: bool = False) -> dict | None:
    return _auth.revoked_sessions(SESSION_REVOKE_FILE, strict=strict)


def _revoke_session(value: str) -> None:
    _auth.revoke_session(value, SESSION_REVOKE_FILE, _SESSION_LOCK, session_ttl=SESSION_TTL)


def _valid_session(token: str, value: str) -> bool:
    return _auth.valid_session(token, value, SESSION_REVOKE_FILE, session_ttl=SESSION_TTL)


def _as_bool(value: Any) -> bool:
    if isinstance(value, (bool, int, float)):
        return bool(value)
    return isinstance(value, str) and value.strip().lower() in {"true", "1", "yes", "on"}


def _int_arg(value: Any, default: int, lo: int = 1, hi: int = 5000) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def public_config() -> dict:
    return _store.public_config()


def patch_view(p: _patch.Patch) -> dict:
    if os.environ.get("FNTOOLS_TEST_MODE") == "1":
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


_UI_VER_CACHE: dict[str, tuple[int, int, tuple[str, ...], tuple[tuple[int, int], ...], str]] = {}


def _ui_asset_version() -> str:
    """计算 app/ui/assets 静态资源指纹（按目录与子文件 stat 缓存）。"""
    key = str(UI_DIR / "assets")
    try:
        dst = os.stat(key)
    except OSError:
        return env.APP_VERSION
    hit = _UI_VER_CACHE.get(key)
    if hit is not None and hit[0] == dst.st_ino and hit[1] == dst.st_mtime_ns:
        names, old_stamps, ver = hit[2], hit[3], hit[4]
        try:
            stamps = tuple(((s := os.stat(f"{key}/{n}")).st_mtime_ns, s.st_size) for n in names)
            if stamps == old_stamps:
                return ver
        except OSError:
            names, stamps = (), ()
    else:
        names, stamps = (), ()
    if not names:
        try:
            entries = sorted((e.name, e.stat()) for e in os.scandir(key) if e.is_file())
        except OSError:
            return env.APP_VERSION
        names = tuple(n for n, _ in entries)
        stamps = tuple((s.st_mtime_ns, s.st_size) for _, s in entries)
    h = hashlib.sha256()
    for n, (mt, sz) in zip(names, stamps):
        h.update(f"{n}:{mt}:{sz}\n".encode("utf-8"))
    ver = h.hexdigest()[:12]
    _UI_VER_CACHE[key] = (dst.st_ino, dst.st_mtime_ns, names, stamps, ver)
    return ver


_IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
_GZIP_MIN_BYTES = 1024
_GZIP_CACHE: dict[str, bytes] = {}
_GZIP_LOCK = threading.Lock()
_GZIP_CACHE_LIMIT = 64


def _compressible(ctype: str) -> bool:
    base = ctype.split(";", 1)[0].strip()
    return base.startswith("text/") or base in (
        "application/javascript", "application/json", "image/svg+xml")


def _gzip_cached(etag: str, payload: bytes) -> bytes:
    """按 ETag（含 mtime、大小、指纹）缓存压缩结果，同一资源只压缩一次。"""
    with _GZIP_LOCK:
        hit = _GZIP_CACHE.get(etag)
        if hit is not None:
            return hit
    comp = gzip.compress(payload, compresslevel=6, mtime=0)
    with _GZIP_LOCK:
        if len(_GZIP_CACHE) >= _GZIP_CACHE_LIMIT:
            _GZIP_CACHE.clear()
        _GZIP_CACHE[etag] = comp
    return comp


class _BodyTooLarge(Exception):
    pass


class _InvalidJSON(Exception):
    pass


class _RequestDeadlines:
    """为「读取请求头 + 请求体」设置整体截止时间，防慢速连接耗尽线程。"""

    def __init__(self, interval: float = 0.5):
        self.interval = interval
        self._lock = threading.Lock()
        self._items: dict[int, tuple[float, Any]] = {}
        self._thread: threading.Thread | None = None

    def arm(self, sock: Any, seconds: float) -> None:
        with self._lock:
            self._items[id(sock)] = (time.monotonic() + seconds, sock)
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, daemon=True,
                                                name="fntools-request-deadline")
                self._thread.start()

    def disarm(self, sock: Any) -> None:
        with self._lock:
            self._items.pop(id(sock), None)

    def _loop(self) -> None:
        while True:
            time.sleep(self.interval)
            now = time.monotonic()
            with self._lock:
                expired = [k for k, (deadline, _) in self._items.items() if deadline <= now]
                socks = [self._items.pop(k)[1] for k in expired]
            for sock in socks:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


_DEADLINES = _RequestDeadlines()

PREVIEW_CONCURRENCY = 4
_PREVIEW_SLOTS = threading.BoundedSemaphore(PREVIEW_CONCURRENCY)


class Handler(BaseHTTPRequestHandler):
    server_version = f"FnTools/{env.APP_VERSION}"
    protocol_version = "HTTP/1.1"
    timeout = 30
    REQUEST_DEADLINE = 60

    CORS_ALLOWED_PATHS = {
        "/api/patch-custom/poster-search-all-langs/images",
        "/api/patch-custom/poster-search-all-langs/import",
        "/api/tmdb-preview",
        "/api/fn-preview",
        "/api/fanart-preview",
    }
    POSTER_IMAGES_PATHS = CORS_ALLOWED_PATHS
    COMPOSE_MAP_PATH = "/api/patch-custom/compose-icons/map"
    PUBLIC_GET_API_PATHS = {
        "/api/health", "/api/auth/status",
        "/api/tmdb-preview", "/api/fn-preview", "/api/fanart-preview",
        "/api/docker-icon", "/api/patch-custom/compose-icons/script.js",
        "/api/patch-custom/music-artist-enhancer/script.js",
        "/api/patch-custom/music-artist-enhancer/fnmusic_enhancer.js",
    }
    PUBLIC_API_PATHS = PUBLIC_GET_API_PATHS | {"/api/auth/session"}
    PREVIEW_PATHS = {"/api/tmdb-preview", "/api/fn-preview", "/api/fanart-preview", "/api/docker-icon"}
    MUSIC_PREFIX = "/api/patch-custom/music-artist-enhancer/"
    MUSIC_CORS_SUBPATHS = {
        "artists", "status", "search-online", "settings", "missing-years",
        "ingest-watermark", "save-cover", "scan-import-local", "align-album-artists",
        "revert-album-artists", "refresh-missing-years",
        "script.js", "fnmusic_enhancer.js",
    }

    MAX_BODY_BYTES = 1024 * 1024
    UPLOAD_BODY_BYTES = 8 * 1024 * 1024
    UPLOAD_PATHS = {
        "/api/patch-custom/docker-icon-manager/upload",
        "/api/patch-custom/docker-icon-manager/assign",
        "/api/patch-custom/docker-icon-manager/container-upload",
        "/api/patch-custom/docker-icon-manager/container-assign",
        "/api/patch-custom/docker-icon-manager/reapply",
        "/api/patch-custom/docker-icon-manager/forget",
        "/api/patch-custom/fnos-app-icons/forget",
        "/api/patch-custom/fnos-app-icons/assign",
        "/api/patch-custom/compose-icons/assign",
        "/api/patch-custom/music-artist-enhancer/save-cover",
    }
    QUIET_PATHS = ("/api/health", "/api/logs", "/api/env", "/api/version")

    @classmethod
    def _is_cors_allowed(cls, path: str) -> bool:
        if path == cls.COMPOSE_MAP_PATH:
            return True
        if path in cls.CORS_ALLOWED_PATHS:
            return True
        if path.startswith(cls.MUSIC_PREFIX):
            return path[len(cls.MUSIC_PREFIX):] in cls.MUSIC_CORS_SUBPATHS
        return False

    def _poster_origin(self, *, music: bool = False) -> str | None:
        return _auth.poster_origin(self.headers, music=music, film_port_fn=_film_browser_port)

    def _cors_origin(self, path: str = "") -> str | None:
        return _auth.cors_origin(
            self.headers, path,
            compose_map_path=self.COMPOSE_MAP_PATH,
            is_cors_allowed_fn=self._is_cors_allowed,
            poster_origin_fn=self._poster_origin,
        )

    def _same_origin(self) -> bool:
        return _auth.same_origin(self.headers)

    def _auth_kind(self) -> str:
        return _auth.auth_kind(
            self.headers,
            admin_token_fn=_admin_token,
            valid_session_fn=_valid_session,
            session_cookie=SESSION_COOKIE,
        )

    def _browser_context_allowed(self, path: str) -> bool:
        return _auth.browser_context_allowed(
            self.headers, path,
            same_origin_fn=self._same_origin,
            cors_origin_fn=self._cors_origin,
        )

    def _authorize_api(self, method: str, path: str) -> bool:
        if path in self.PREVIEW_PATHS and method == "GET":
            site = str(self.headers.get("Sec-Fetch-Site", "") or "").strip().lower()
            origin = self.headers.get("Origin", "")
            if origin and not (self._same_origin() or self._cors_origin(path)):
                self.json(403, {"error": "不允许此来源调用此接口"})
                return False
            if site == "cross-site" and not (
                    origin and (self._same_origin() or self._cors_origin(path))):
                self.json(403, {"error": "不允许跨站调用此接口"})
                return False
            return True
        if method == "GET" and path in self.PUBLIC_GET_API_PATHS:
            return True
        if method == "POST" and path == "/api/auth/session":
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
        if kind != "bearer" and not self._browser_context_allowed(path):
            self.json(403, {"error": "不允许其他网页调用此接口"})
            return False
        if method in {"POST", "DELETE"} and kind != "bearer":
            origin = self.headers.get("Origin", "")
            if (origin or token_required) and not (
                    self._same_origin() or self._cors_origin(path)):
                self.json(403, {"error": "不允许此来源执行写入"})
                return False
        return True

    def do_OPTIONS(self) -> None:
        self._route("OPTIONS")

    def _options(self, path: str) -> None:
        origin = self._cors_origin(path)
        if not self._is_cors_allowed(path) or not origin:
            return self.json(403, {"error": "不允许此来源"})
        self._send(204, b"", extra={
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Requested-With",
            "Access-Control-Max-Age": "600",
        })

    # ---- 基础输出与请求体分帧 -----------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        extra = dict(extra or {})
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
        path, _ = _normalize_request_target(self.path)
        if self._is_cors_allowed(path):
            origin = self._cors_origin(path)
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Credentials", "true")
                self.send_header("Vary", "Origin")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def json(self, code: int, data: Any) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))

    def text(self, code: int, s: str, ctype: str = "text/plain; charset=utf-8") -> None:
        self._send(code, s.encode("utf-8"), ctype)

    def _body_limit(self, path: str | None = None) -> int:
        if path is None:
            path = urllib.parse.urlsplit(getattr(self, "path", "") or "").path.rstrip("/")
        return self.UPLOAD_BODY_BYTES if path in self.UPLOAD_PATHS else self.MAX_BODY_BYTES

    def _header_values(self, name: str) -> list[str]:
        if getattr(self, "headers", None) is None:
            return []
        get_all = getattr(self.headers, "get_all", None)
        if callable(get_all):
            return [str(v) for v in (get_all(name) or [])]
        value = self.headers.get(name)
        return [str(value)] if value is not None else []

    def _prepare_body(self, path: str) -> bool:
        self._body: bytes | None = None
        self._body_length = 0
        if self._header_values("Transfer-Encoding"):
            self.close_connection = True
            self.json(411, {"error": "不支持分块传输，请提供 Content-Length"})
            return False
        values = {v.strip() for v in self._header_values("Content-Length")}
        if values:
            raw = values.pop() if len(values) == 1 else ""
            if not raw or not raw.isascii() or not raw.isdecimal() or len(raw) > 12:
                self.close_connection = True
                self.json(400, {"error": "Content-Length 无效"})
                return False
            length = int(raw)
            if length > self._body_limit(path):
                self.close_connection = True
                self.json(413, {"error": "请求体过大"})
                return False
            self._body_length = length
        if not self._body_length:
            self._body = b""
        return True

    def _read_body(self) -> bytes:
        if not hasattr(self, "_body_length"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > self._body_limit():
                raise _BodyTooLarge()
            self._body_length = max(0, length)
            self._body = None if self._body_length else b""
        if self._body is None:
            try:
                data = self.rfile.read(self._body_length)
            finally:
                connection = getattr(self, "connection", None)
                if connection is not None:
                    _DEADLINES.disarm(connection)
            if len(data) < self._body_length:
                self.close_connection = True
            self._body = data
        return self._body

    def read_json(self) -> dict:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise _InvalidJSON("请求体不是有效的 JSON") from exc
        if not isinstance(data, dict):
            raise _InvalidJSON("请求体必须是 JSON 对象")
        return data

    def log_message(self, fmt: str, *args) -> None:
        text = fmt % args
        text = re.sub(r"(/hook/emby/)[^ ?\"/]+", r"\1<redacted>", text)
        if any(f'"{m} {p}' in text for p in self.QUIET_PATHS for m in ("GET", "POST")):
            if " 200 " in text or " 304 " in text:
                return
        _log.info(f"{self.address_string()} {text}", tag="http")

    # ---- 请求分发 -----------------------------------------------------------
    def do_GET(self) -> None:
        self._route("GET")

    def do_HEAD(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_DELETE(self) -> None:
        self._route("DELETE")

    def handle_one_request(self) -> None:
        connection = getattr(self, "connection", None)
        if connection is not None:
            _DEADLINES.arm(connection, self.REQUEST_DEADLINE)
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True
        finally:
            if connection is not None:
                _DEADLINES.disarm(connection)

    def _route(self, method: str) -> None:
        httpd = getattr(self, "server", None)
        managed = isinstance(httpd, FnToolsHTTPServer)
        if managed and httpd.stopping:
            return self._reject_during_shutdown()
        path, query = _normalize_request_target(self.path)
        if not self._prepare_body(path):
            return
        if self._body is None:
            body = self._read_body()
            if len(body) < self._body_length:
                self.close_connection = True
                return
        else:
            connection = getattr(self, "connection", None)
            if connection is not None:
                _DEADLINES.disarm(connection)
        if not managed:
            return self._dispatch(method, path, query)
        if not httpd.begin_request(self.connection):
            return self._reject_during_shutdown()
        try:
            self._dispatch(method, path, query)
        finally:
            if httpd.stopping:
                self.close_connection = True
            httpd.end_request(self.connection)

    def _reject_during_shutdown(self) -> None:
        self.close_connection = True
        self._send(503, b'{"error":"Service is shutting down"}', extra={"Connection": "close"})

    def _dispatch(self, method: str, path: str, query: dict) -> None:
        try:
            if method == "OPTIONS":
                return self._options(path)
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
                self._static(path.lstrip("/"), query)
        except _BodyTooLarge:
            self.close_connection = True
            self.json(413, {"error": "请求体过大"})
        except _InvalidJSON as exc:
            self.json(400, {"error": str(exc)})
        except Exception as exc:
            _log.error(f"处理 {method} {path} 异常：{exc}")
            import traceback
            _log.error(traceback.format_exc()[-1000:])
            self.json(500, {"error": "服务内部错误，详见应用日志"})

    def _api(self, method: str, path: str, query: dict) -> None:
        if path in self.PREVIEW_PATHS and method == "GET":
            if not _PREVIEW_SLOTS.acquire(blocking=False):
                return self.json(429, {"error": "预览请求过多，请稍后重试"})
            try:
                return self._api_inner(method, path, query)
            finally:
                _PREVIEW_SLOTS.release()
        return self._api_inner(method, path, query)

    def _api_inner(self, method: str, path: str, query: dict) -> None:
        _routes.dispatch_api(self, method, path, query, sys.modules[__name__])

    def _hook(self, method: str, path: str) -> None:
        _routes.handle_webhook(self, method, path, sys.modules[__name__])

    # ---- 静态资源 -----------------------------------------------------------
    def _static(self, rel: str, query: dict | None = None) -> None:
        if ".." in rel or rel.strip("/") == "config":
            return self.text(404 if rel.strip("/") == "config" else 400,
                             "not found" if rel.strip("/") == "config" else "bad path")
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
        file_stat = target.stat()
        ui_ver = _ui_asset_version() if (target.name == "index.html" or (rel.startswith("assets/") and query and "v" in query)) else ""
        asset_v = ui_ver if target.name == "index.html" else ""
        gzip_ok = _compressible(ctype) and file_stat.st_size >= _GZIP_MIN_BYTES and \
            "gzip" in (self.headers.get("Accept-Encoding") or "")
        etag = f'"{int(file_stat.st_mtime)}-{file_stat.st_size}{("-" + asset_v) if asset_v else ""}{"-gz" if gzip_ok else ""}"'
        immutable = rel.startswith("assets/") and bool(query) and query.get("v") == ui_ver
        cache_control = _IMMUTABLE_CACHE if immutable else "no-cache, must-revalidate"
        extra = {"Cache-Control": cache_control, "ETag": etag, "Vary": "Accept-Encoding"}
        if self.headers.get("If-None-Match") == etag:
            return self._send(304, b"", ctype, extra=extra)
        payload = target.read_bytes()
        if asset_v and b"__ASSET_V__" in payload:
            payload = payload.replace(b"__ASSET_V__", asset_v.encode("ascii"))
        if gzip_ok:
            payload = _gzip_cached(etag, payload)
            extra["Content-Encoding"] = "gzip"
        self._send(200, payload, ctype, extra=extra)


def make_server(port: int | None = None, host: str = "0.0.0.0") -> FnToolsHTTPServer:
    return FnToolsHTTPServer((host, env.PORT if port is None else port), Handler)


_INTERRUPTED: dict[str, Any] = {"count": 0, "ids": []}


def report_interrupted_transactions() -> list:
    """启动时检查上次进程中断遗留的未完成备份事务。"""
    try:
        records = _backup.interrupted_records()
    except Exception as exc:
        _log.error(f"检查未完成备份事务失败：{exc}")
        return []
    _INTERRUPTED.update(count=len(records), ids=[r.backup_id for r in records])
    for rec in records:
        _log.warn(f"发现未完成的备份事务 {rec.backup_id}（补丁 {rec.patch_id}，"
                  f"阶段 {rec.phase}，{len(rec.items)} 项）：上次操作可能被中断，"
                  "请在「备份」页核对后回滚或重新启用该补丁", tag="backup")
        _log.audit("backup.interrupted", patch=rec.patch_id, result="warn",
                   detail=f"backup_id={rec.backup_id} phase={rec.phase}")
    return records


def _request_shutdown() -> None:
    try:
        os.kill(os.getpid(), signal.SIGTERM)
    except OSError as exc:
        _log.error(f"请求服务停机失败：{exc}", tag="version")


def version_watch_loop(interval: int = 10, *, stop: threading.Event | None = None) -> None:
    """监视「装好了新版本、但服务还在跑旧代码」，并主动自愈。"""
    global _AUTO_RESTART_PID, _RESTART_ATTEMPT_TS

    stop = stop or threading.Event()
    baseline = env.code_fingerprint()
    while not stop.wait(interval):
        try:
            current = env.code_fingerprint()
            if not baseline or current == baseline:
                if _RESTART_STATE["required"]:
                    _RESTART_STATE.update(required=False, disk_version="")
                _AUTO_RESTART_PID = 0
                continue

            _need_restart, disk_version = env.version_drift()
            disk_version = disk_version or env.code_version() or "(未知版本)"
            if not _RESTART_STATE["required"]:
                _RESTART_STATE.update(required=True, disk_version=disk_version)
                _log.warn(
                    f"检测到磁盘代码已更新（{baseline} → {current}），"
                    f"但本进程仍运行 {env.APP_VERSION}；需要重启以加载新代码",
                    tag="version")

            if time.time() - START_TS < 20:
                continue
            if _AUTO_RESTART_PID == os.getpid():
                if _RESTART_ATTEMPT_TS and time.time() - _RESTART_ATTEMPT_TS < 45:
                    continue
                _log.warn("restart 未使服务停止，改为本进程退出以待平台重新拉起", tag="version")
                _request_shutdown()
                _RESTART_ATTEMPT_TS = 0.0
                continue

            _AUTO_RESTART_PID = os.getpid()
            script = env.find_restart_script()
            if script is not None:
                _log.warn(f"主动重启服务以应用新代码：{script} restart", tag="version")
                try:
                    restart = subprocess.Popen(
                        ["/bin/bash", str(script), "restart"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=True,
                        env={**os.environ,
                             "TRIM_APPDEST": str(env.CODE_ROOT),
                             "TRIM_PKGVAR": str(env.PKG_VAR or env.DATA_ROOT)},
                    )
                    threading.Thread(target=restart.wait, daemon=True, name="fntools-restart-reaper").start()
                    _RESTART_ATTEMPT_TS = time.time()
                    continue
                except Exception as exc:
                    _log.error(f"调用 {script} 失败：{exc}", tag="version")

            _log.warn(f"本进程退出以应用新代码 {disk_version}（由平台重新拉起）", tag="version")
            _request_shutdown()
        except Exception as exc:
            _log.error(f"版本监视异常：{exc}")


def _initialize(test_mode: bool) -> None:
    if not test_mode:
        _ensure_auth_artifacts()
        try:
            _backup.reconcile_superseded()
        except Exception as exc:
            _log.error(f"补完恢复点交接失败：{exc}", tag="backup")
        report_interrupted_transactions()
        try:
            from clients.media import MediaClient, discover_local_token
            cfg = _store.CONFIG.all()
            m_base = cfg.get("media_base", "http://127.0.0.1:5666")
            cur_tok = cfg.get("media_token")
            client = MediaClient(m_base, cur_tok or "")
            tok_valid = client.check_token()[0] if cur_tok else False
            if not tok_valid:
                detected = discover_local_token(m_base)
                if detected and _store.commit_discovered_media_token(
                    m_base, detected, expected_old_token=cur_tok or ""
                ):
                    _log.info("已自动探测并载入本地飞牛影视凭据")
        except Exception as exc:
            _log.warn(f"自动探测飞牛影视凭据异常：{exc}")

    loaded = _patch.load_patches()
    _log.info(f"已加载补丁：{', '.join(loaded) or '无'}")
    initialized = True if test_mode else _store.STATE.get("initialized")
    startup_safe = test_mode or not (_store.STATE.read_error or _store.CONFIG.read_error or _data_root_drifted())
    if not test_mode and startup_safe and _patch.get("music-artist-enhancer") is not None:
        try:
            from patches.music_features import migrate_from_single_patch
            migrate_from_single_patch()
        except Exception as exc:
            _log.warn(f"迁移飞牛音乐功能开关失败：{exc}", tag="music")
    if not test_mode and not startup_safe:
        _log.error(
            f"状态/配置不可读或数据目录漂移，跳过首次启动默认补丁："
            f"state={_store.STATE.read_error or 'ok'} config={_store.CONFIG.read_error or 'ok'} "
            f"data_root={env.DATA_ROOT} expected={env.EXPECTED_DATA_ROOT}"
        )
    elif not test_mode and not initialized:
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
    if not test_mode:
        for p in _patch.all_patches():
            try:
                st = _patch.status_of(p)
                sp = _store.patch_state(p.meta.id)
                desired = sp.get("enabled", st.enabled)
                if st.enabled and "enabled" not in sp:
                    _log.info(f"补丁 {p.meta.id} 物理已生效，自动同步状态为已启用")
                    _store.set_patch_state(p.meta.id, enabled=True, message=st.message)
                if desired and st.available and getattr(st, "details", {}).get("version") == "legacy":
                    _log.info(f"检测到补丁 {p.meta.id} 为历史版本注入，自动执行平滑升级重写...")
                    up_res = _patch.enable(p)
                    _log.info(f"补丁 {p.meta.id} 平滑升级结果：{up_res.message}")
                p.on_start(_patch.build_ctx(p, with_backup=False))
            except Exception as exc:
                _log.error(f"补丁 {p.meta.id} 启动同步失败：{exc}")


def serve(port: int | None = None) -> None:
    from core import workers

    test_mode = os.environ.get("FNTOOLS_TEST_MODE") == "1"
    host = "127.0.0.1" if test_mode else "0.0.0.0"
    httpd = make_server(port, host=host)
    handlers = {}
    stop_signal = None
    configured_port = env.PORT
    env.PORT = httpd.server_address[1]

    def request_stop(signum, _frame):
        nonlocal stop_signal
        stop_signal = signal.Signals(signum)
        httpd.stopping = True

    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                handlers[signum] = signal.signal(signum, request_stop)
        env.ensure_dirs()
        workers.set_host(not test_mode)
        _initialize(test_mode)
        if not httpd.stopping:
            if not test_mode:
                for name, target in (("workers", worker_loop), ("health", health_loop),
                                     ("version", version_watch_loop)):
                    threading.Thread(target=target, kwargs={"stop": httpd.stop_event}, daemon=True,
                                     name=f"fntools-{name}").start()
            _log.info(f"FnTools 服务已启动：http://{host}:{httpd.server_address[1]}")
            httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if stop_signal is not None:
            _log.info(f"收到 {stop_signal.name}，正在停止服务")
        httpd.server_close()
        workers.set_host(False)
        if not test_mode:
            for p in _patch.all_patches():
                try:
                    p.on_stop(_patch.build_ctx(p, with_backup=False))
                except Exception:
                    pass
        env.PORT = configured_port
        for signum, previous in handlers.items():
            signal.signal(signum, previous)


if __name__ == "__main__":
    serve()
