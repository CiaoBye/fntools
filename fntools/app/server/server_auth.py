"""FnTools HTTP 鉴权、会话签名与撤销、可信主机及 CORS / 来源策略。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import stat
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from core import env
from core import fs as _fs
from core import log as _log
from core import store as _store

SESSION_COOKIE = "fntools_session"
SESSION_TTL = 86400

#: fnOS 远程访问（FN Connect）使用的域名后缀。
#: 一旦在 allowed_hosts 里登记了具体的 *.fnos.net / *.fnnas.net 域名，
#: 就只信任登记的这些，不再信任整个后缀。
TRUSTED_HOST_SUFFIXES = (".fnos.net", ".fnnas.net")


def auth_policy_sentinel() -> Path:
    return _store.auth_sentinel_path(_store.CONFIG.path)


def data_root_drifted() -> bool:
    return bool(getattr(env, "DATA_ROOT_DRIFTED", False))


def admin_auth_required() -> bool:
    return data_root_drifted() or _store.stored_auth_required()


def read_or_create_admin_token(token_file: Path, lock: threading.Lock) -> str:
    """读取或原子创建本地管理员令牌（强制 0600 且拒绝软链）；绝不通过 HTTP 暴露。"""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    with lock:
        try:
            fd = os.open(token_file, os.O_RDONLY | nofollow)
        except FileNotFoundError:
            token_file.parent.mkdir(parents=True, exist_ok=True)
            fresh = secrets.token_urlsafe(32)
            try:
                fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
            except FileExistsError:
                fd = os.open(token_file, os.O_RDONLY | nofollow)
            else:
                with os.fdopen(fd, "w", encoding="ascii") as output:
                    os.fchmod(output.fileno(), 0o600)
                    output.write(fresh + "\n")
                    output.flush()
                    os.fsync(output.fileno())
                _fs.fsync_dir(token_file.parent)
                return fresh
        with os.fdopen(fd, "r", encoding="ascii") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError("管理员令牌文件类型异常，请检查本地 admin_token 文件")
            if (st.st_mode & 0o777) != 0o600:
                os.fchmod(handle.fileno(), 0o600)
            token = handle.read().strip()
        if len(token) < 32 or not token.isascii() or any(ch.isspace() or ord(ch) < 0x21 or ord(ch) == 0x7f for ch in token):
            raise RuntimeError("管理员令牌无效，请检查本地 admin_token 文件")
        return token


def ensure_auth_artifacts(token_file: Path, lock: threading.Lock) -> None:
    """启动时在配置写锁内核对并同步鉴权哨兵。"""
    with _store.STATE_LOCK:
        required = admin_auth_required()
        if required != auth_policy_sentinel().exists():
            _store.sync_auth_sentinel_file(_store.CONFIG.path, required)
        if required:
            read_or_create_admin_token(token_file, lock)


def safe_equal(a: str, b: str) -> bool:
    """常量时间比较；先编码成字节，避免非 ASCII 输入触发 compare_digest TypeError。"""
    return hmac.compare_digest(
        str(a).encode("utf-8", "surrogateescape"),
        str(b).encode("utf-8", "surrogateescape"),
    )


def _signed_session(token: str, payload: str, *, version: int) -> str:
    signature = hmac.new(
        token.encode("ascii"),
        f"fntools-session-v{version}:{payload}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}.{signature}"


def session_value(token: str, issued_at: int | None = None) -> str:
    issued_at = int(time.time()) if issued_at is None else issued_at
    return _signed_session(token, f"{issued_at}.{secrets.token_hex(8)}", version=2)


def session_key(value: str) -> str:
    return hashlib.sha256(value.encode("ascii", "replace")).hexdigest()


def revoked_sessions(revoke_file: Path, *, strict: bool = False) -> dict | None:
    """读取会话撤销表：不存在视为合法空表；损坏或不可读返回 None（strict=True 时抛错）。"""
    try:
        data = json.loads(revoke_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        _log.warn(f"读取会话撤销表失败：{exc}", tag="auth")
        if strict:
            raise RuntimeError(f"会话撤销表损坏或不可读：{exc}") from exc
        return None
    if not isinstance(data, dict):
        _log.warn("会话撤销表格式异常（非 JSON 对象）", tag="auth")
        if strict:
            raise RuntimeError("会话撤销表格式异常")
        return None
    return data


def revoke_session(value: str, revoke_file: Path, lock: threading.Lock, *,
                   session_ttl: int = SESSION_TTL) -> None:
    """注销：把该会话写入撤销表，顺带清理已自然过期的条目。"""
    timestamp = value.partition(".")[0]
    issued_at = int(timestamp) if timestamp.isascii() and timestamp.isdecimal() else int(time.time())
    now = time.time()
    with lock:
        existing = revoked_sessions(revoke_file, strict=True)
        assert existing is not None
        data = {k: v for k, v in existing.items()
                if isinstance(v, (int, float)) and now - v <= session_ttl}
        data[session_key(value)] = issued_at
        _store.save_json_atomic(revoke_file, data)


def valid_session(token: str, value: str, revoke_file: Path, *,
                  session_ttl: int = SESSION_TTL) -> bool:
    timestamp, sep, suffix = value.partition(".")
    if not sep or len(timestamp) > 12 or not timestamp.isascii() or not timestamp.isdecimal():
        return False
    issued_at = int(timestamp)
    if not 0 <= time.time() - issued_at <= session_ttl:
        return False
    nonce, version_sep, _ = suffix.partition(".")
    if version_sep and not re.fullmatch(r"[0-9a-f]{16}", nonce):
        return False
    payload = f"{issued_at}.{nonce}" if version_sep else str(issued_at)
    if not safe_equal(value, _signed_session(token, payload, version=2 if version_sep else 1)):
        return False
    revoked = revoked_sessions(revoke_file, strict=False)
    if revoked is None:
        return False
    return session_key(value) not in revoked


def trusted_host(host_header: str) -> bool:
    """免令牌模式下只接受可信主机名，防止 DNS 重绑定把外部网页变成同源。"""
    if not host_header:
        return False
    try:
        parsed = urllib.parse.urlsplit("//" + host_header)
        if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            return False
        host = parsed.hostname or ""
    except ValueError:
        return False
    host = host.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host == "localhost":
        return True
    local = socket.gethostname().lower()
    names = {local, local.split(".")[0], f"{local.split('.')[0]}.local"}
    extra = _store.CONFIG.get("allowed_hosts") or ""
    if isinstance(extra, str):
        extra = extra.split(",")
    elif not isinstance(extra, (list, tuple)):
        extra = []
    configured = {str(x).strip().rstrip(".").lower() for x in extra if str(x).strip()}
    names.update(configured)
    if host.endswith(TRUSTED_HOST_SUFFIXES):
        pinned = {n for n in configured if n.endswith(TRUSTED_HOST_SUFFIXES)}
        return host in pinned if pinned else True
    return host in names


def is_private_base(base: str) -> bool:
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
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not addr.is_unspecified and (addr.is_private or addr.is_loopback or addr.is_link_local)


def film_browser_port() -> int:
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


def poster_origin(headers: Any, *, music: bool = False,
                  film_port_fn: Callable[[], int] = film_browser_port) -> str | None:
    """按功能限定同机来源；音乐管理只接受 fnOS 音乐网关。"""
    origin = headers.get("Origin", "")
    try:
        parsed = urllib.parse.urlsplit(origin)
        requested = urllib.parse.urlsplit("//" + headers.get("Host", ""))
        if music:
            ports = {"http": env.MUSIC_WEB_HTTP_PORT, "https": env.MUSIC_WEB_HTTPS_PORT}
            matches_gateway = parsed.scheme in ports and parsed.port == ports[parsed.scheme]
            allowed_hosts = {requested.hostname}
        else:
            media = urllib.parse.urlsplit(_store.CONFIG.get("media_base") or "http://127.0.0.1:5666")
            allowed_ports = {media.port or (443 if media.scheme == "https" else 80), film_port_fn()}
            matches_gateway = (parsed.scheme == media.scheme
                               and (parsed.port or (443 if parsed.scheme == "https" else 80)) in allowed_ports)
            allowed_hosts = {media.hostname, requested.hostname}
        if (matches_gateway and bool(parsed.hostname)
                and not requested.username and not requested.password
                and parsed.hostname in allowed_hosts
                and not parsed.username and not parsed.password and not parsed.path
                and not parsed.query and not parsed.fragment):
            return origin
    except ValueError:
        pass
    return None


def cors_origin(headers: Any, path: str, *, compose_map_path: str,
                is_cors_allowed_fn: Callable[[str], bool],
                poster_origin_fn: Callable[..., str | None]) -> str | None:
    """根据路径返回允许的跨域来源。"""
    if path == compose_map_path:
        origin = headers.get("Origin", "")
        try:
            parsed = urllib.parse.urlsplit(origin)
            requested = urllib.parse.urlsplit("//" + headers.get("Host", ""))
            if (parsed.scheme in {"http", "https"} and parsed.hostname
                    and not requested.username and not requested.password
                    and parsed.hostname == requested.hostname and not parsed.username
                    and not parsed.password and not parsed.path and not parsed.query
                    and not parsed.fragment):
                return origin
        except ValueError:
            pass
        return None
    return (poster_origin_fn(music=path.startswith("/api/patch-custom/music-artist-enhancer/"))
            if is_cors_allowed_fn(path) else None)


def same_origin(headers: Any) -> bool:
    origin = headers.get("Origin", "")
    host = headers.get("Host", "")
    try:
        parsed = urllib.parse.urlsplit(origin)
        requested = urllib.parse.urlsplit("//" + host)
        return (bool(host)
                and parsed.scheme in {"http", "https"}
                and bool(parsed.hostname)
                and parsed.hostname == requested.hostname
                and parsed.port == requested.port
                and not parsed.username and not parsed.password
                and not requested.username and not requested.password
                and not parsed.path and not parsed.query and not parsed.fragment)
    except ValueError:
        return False


def extract_bearer_token(headers: Any) -> str:
    auth = str(headers.get("Authorization", "") or "")
    scheme, sep, rest = auth.strip().partition(" ")
    if sep and scheme.lower() == "bearer":
        return rest.strip()
    return ""


def auth_kind(headers: Any, *, admin_token_fn: Callable[[], str],
              valid_session_fn: Callable[[str, str], bool],
              session_cookie: str = SESSION_COOKIE) -> str:
    token = admin_token_fn()
    bearer = extract_bearer_token(headers)
    if bearer and safe_equal(bearer, token):
        return "bearer"
    cookie_header = headers.get("Cookie", "")
    for part in cookie_header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name == session_cookie and valid_session_fn(token, value):
            return "cookie"
    return ""


def browser_context_allowed(headers: Any, path: str, *,
                            same_origin_fn: Callable[[], bool],
                            cors_origin_fn: Callable[[str], str | None]) -> bool:
    """浏览器来源校验：同源、白名单跨源，或非浏览器客户端（无 Origin、无 Sec-Fetch-Site）。"""
    origin = headers.get("Origin", "")
    site = str(headers.get("Sec-Fetch-Site", "") or "").strip().lower()
    if origin and not (same_origin_fn() or cors_origin_fn(path)):
        return False
    if site and site not in {"same-origin", "none"}:
        return bool(origin and cors_origin_fn(path))
    return True
