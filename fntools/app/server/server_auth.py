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
import ssl
import stat
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from core import env, fs as _fs, log as _log, store as _store

SESSION_COOKIE, SESSION_TTL = "fntools_session", 86400
TRUSTED_HOST_SUFFIXES = (".fnos.net", ".fnnas.net")


def auth_policy_sentinel() -> Path: return _store.auth_sentinel_path(_store.CONFIG.path)
def data_root_drifted() -> bool: return bool(getattr(env, "DATA_ROOT_DRIFTED", False))
def admin_auth_required() -> bool: return data_root_drifted() or _store.stored_auth_required()


def read_or_create_admin_token(token_file: Path, lock: threading.Lock) -> str:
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
                with os.fdopen(fd, "w", encoding="ascii") as out:
                    os.fchmod(out.fileno(), 0o600); out.write(fresh + "\n"); out.flush(); os.fsync(out.fileno())
                _fs.fsync_dir(token_file.parent)
                return fresh
        with os.fdopen(fd, "r", encoding="ascii") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError("管理员令牌文件类型异常，请检查本地 admin_token 文件")
            if (st.st_mode & 0o777) != 0o600:
                os.fchmod(fh.fileno(), 0o600)
            token = fh.read().strip()
        if len(token) < 32 or not token.isascii() or any(ch.isspace() or ord(ch) < 0x21 or ord(ch) == 0x7f for ch in token):
            raise RuntimeError("管理员令牌无效，请检查本地 admin_token 文件")
        return token


def ensure_auth_artifacts(token_file: Path, lock: threading.Lock) -> None:
    with _store.STATE_LOCK:
        req = admin_auth_required()
        if req != auth_policy_sentinel().exists():
            _store.sync_auth_sentinel_file(_store.CONFIG.path, req)
        if req:
            read_or_create_admin_token(token_file, lock)


def safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a).encode("utf-8", "surrogateescape"), str(b).encode("utf-8", "surrogateescape"))


def _signed_session(token: str, payload: str, *, version: int) -> str:
    return f"{payload}.{hmac.new(token.encode('ascii'), f'fntools-session-v{version}:{payload}'.encode('ascii'), hashlib.sha256).hexdigest()}"


def session_value(token: str, issued_at: int | None = None) -> str:
    return _signed_session(token, f"{int(time.time()) if issued_at is None else issued_at}.{secrets.token_hex(8)}", version=2)


def session_key(value: str) -> str: return hashlib.sha256(value.encode("ascii", "replace")).hexdigest()


def revoked_sessions(revoke_file: Path, *, strict: bool = False) -> dict | None:
    try:
        data = json.loads(revoke_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        _log.warn(f"读取会话撤销表失败：{exc}", tag="auth")
        if strict: raise RuntimeError(f"会话撤销表损坏或不可读：{exc}") from exc
        return None
    if not isinstance(data, dict):
        _log.warn("会话撤销表格式异常（非 JSON 对象）", tag="auth")
        if strict: raise RuntimeError("会话撤销表格式异常")
        return None
    return data


def revoke_session(value: str, revoke_file: Path, lock: threading.Lock, *, session_ttl: int = SESSION_TTL) -> None:
    ts = value.partition(".")[0]
    issued_at, now = (int(ts) if ts.isascii() and ts.isdecimal() else int(time.time())), time.time()
    with lock:
        existing = revoked_sessions(revoke_file, strict=True)
        assert existing is not None
        data = {k: v for k, v in existing.items() if isinstance(v, (int, float)) and now - v <= session_ttl}
        data[session_key(value)] = issued_at
        _store.save_json_atomic(revoke_file, data)


def valid_session_signature(token: str, value: str, *, session_ttl: int = SESSION_TTL) -> bool:
    ts, sep, suffix = value.partition(".")
    if not sep or len(ts) > 12 or not ts.isascii() or not ts.isdecimal() or not 0 <= time.time() - (issued_at := int(ts)) <= session_ttl:
        return False
    nonce, vsep, _ = suffix.partition(".")
    if vsep and not re.fullmatch(r"[0-9a-f]{16}", nonce):
        return False
    payload = f"{issued_at}.{nonce}" if vsep else str(issued_at)
    return safe_equal(value, _signed_session(token, payload, version=2 if vsep else 1))


def valid_session(token: str, value: str, revoke_file: Path, *, session_ttl: int = SESSION_TTL) -> bool:
    if not valid_session_signature(token, value, session_ttl=session_ttl):
        return False
    return (revoked := revoked_sessions(revoke_file, strict=False)) is not None and session_key(value) not in revoked


def is_secure_request(handler: Any) -> bool:
    if isinstance(getattr(handler, "connection", None), ssl.SSLSocket):
        return True
    proto = str((getattr(handler, "headers", None) or {}).get("X-Forwarded-Proto", "") or "").split(",", 1)[0].strip().lower()
    if proto != "https":
        return False
    client = getattr(handler, "client_address", None)
    host = client[0] if isinstance(client, tuple) and client else ""
    try:
        addr = ipaddress.ip_address(str(host))
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return addr.is_loopback or addr.is_private
    except ValueError:
        return False


def trusted_host(host_header: str) -> bool:
    if not host_header:
        return False
    try:
        p = urllib.parse.urlsplit("//" + host_header)
        if p.username or p.password or p.path or p.query or p.fragment or not p.hostname:
            return False
    except ValueError:
        return False
    host = p.hostname.rstrip(".").lower()
    try:
        ipaddress.ip_address(host); return True
    except ValueError:
        pass
    if host == "localhost":
        return True
    local = socket.gethostname().lower()
    names = {local, local.split(".")[0], f"{local.split('.')[0]}.local"}
    extra = _store.CONFIG.get("allowed_hosts") or ""
    extra = extra.split(",") if isinstance(extra, str) else (extra if isinstance(extra, (list, tuple)) else [])
    configured = {str(x).strip().rstrip(".").lower() for x in extra if str(x).strip()}
    names.update(configured)
    if host.endswith(TRUSTED_HOST_SUFFIXES):
        pinned = {n for n in configured if n.endswith(TRUSTED_HOST_SUFFIXES)}
        return host in pinned if pinned else True
    return host in names


def is_private_base(base: str) -> bool:
    try: host = urllib.parse.urlsplit(base if "//" in base else "//" + base).hostname or ""
    except ValueError: return False
    if host == "localhost": return True
    try: addr = ipaddress.ip_address(host)
    except ValueError: return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not addr.is_unspecified and (addr.is_private or addr.is_loopback or addr.is_link_local)


def film_browser_port() -> int:
    for mf in (Path("/var/apps/trim.media/manifest"), Path("/usr/local/apps/@appcenter/trim.media/manifest")):
        try:
            for line in mf.read_text(encoding="utf-8").splitlines():
                k, sep, v = line.partition("=")
                if sep and k.strip() == "service_port" and 1 <= (port := int(v.strip().strip("\"'`"))) <= 65535:
                    return port
        except (OSError, ValueError):
            continue
    return 8005


def _clean_origin(parsed: urllib.parse.SplitResult, req: urllib.parse.SplitResult) -> bool:
    return bool(parsed.hostname and not parsed.username and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment and not req.username and not req.password)


def poster_origin(headers: Any, *, music: bool = False, film_port_fn: Callable[[], int] = film_browser_port) -> str | None:
    origin = headers.get("Origin", "")
    try:
        p, req = urllib.parse.urlsplit(origin), urllib.parse.urlsplit("//" + headers.get("Host", ""))
        if music:
            ports = {"http": env.MUSIC_WEB_HTTP_PORT, "https": env.MUSIC_WEB_HTTPS_PORT}
            ok_gw, hosts = (p.scheme in ports and p.port == ports[p.scheme]), {req.hostname}
        else:
            media = urllib.parse.urlsplit(_store.CONFIG.get("media_base") or "http://127.0.0.1:5666")
            allowed_ports = {media.port or (443 if media.scheme == "https" else 80), film_port_fn()}
            ok_gw, hosts = (p.scheme == media.scheme and (p.port or (443 if p.scheme == "https" else 80)) in allowed_ports), {media.hostname, req.hostname}
        if ok_gw and _clean_origin(p, req) and p.hostname in hosts:
            return origin
    except ValueError:
        pass
    return None


def cors_origin(headers: Any, path: str, *, compose_map_path: str, is_cors_allowed_fn: Callable[[str], bool],
                poster_origin_fn: Callable[..., str | None]) -> str | None:
    if path == compose_map_path:
        origin = headers.get("Origin", "")
        try:
            p, req = urllib.parse.urlsplit(origin), urllib.parse.urlsplit("//" + headers.get("Host", ""))
            if p.scheme in {"http", "https"} and _clean_origin(p, req) and p.hostname == req.hostname:
                return origin
        except ValueError:
            pass
        return None
    return poster_origin_fn(music=path.startswith("/api/patch-custom/music-artist-enhancer/")) if is_cors_allowed_fn(path) else None


def same_origin(headers: Any) -> bool:
    origin, host = headers.get("Origin", ""), headers.get("Host", "")
    try:
        p, req = urllib.parse.urlsplit(origin), urllib.parse.urlsplit("//" + host)
        return bool(host) and p.scheme in {"http", "https"} and _clean_origin(p, req) and p.hostname == req.hostname and p.port == req.port
    except ValueError:
        return False


def extract_bearer_token(headers: Any) -> str:
    scheme, sep, rest = str(headers.get("Authorization", "") or "").strip().partition(" ")
    return rest.strip() if sep and scheme.lower() == "bearer" else ""


def auth_kind(headers: Any, *, admin_token_fn: Callable[[], str], valid_session_fn: Callable[[str, str], bool], session_cookie: str = SESSION_COOKIE) -> str:
    token = admin_token_fn()
    if (bearer := extract_bearer_token(headers)) and safe_equal(bearer, token):
        return "bearer"
    for part in headers.get("Cookie", "").split(";"):
        name, sep, val = part.strip().partition("=")
        if sep and name == session_cookie and valid_session_fn(token, val):
            return "cookie"
    return ""


def browser_context_allowed(headers: Any, path: str, *, same_origin_fn: Callable[[], bool], cors_origin_fn: Callable[[str], str | None]) -> bool:
    origin, site = headers.get("Origin", ""), str(headers.get("Sec-Fetch-Site", "") or "").strip().lower()
    if origin and not (same_origin_fn() or cors_origin_fn(path)):
        return False
    return bool(origin and cors_origin_fn(path)) if (site and site not in {"same-origin", "none"}) else True
