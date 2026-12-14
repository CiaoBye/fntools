"""强制 IPv4、固定校验 IP 与防跨源重定向的 urllib 工具集。"""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

CONNECT_TIMEOUT = 4.0
BAD_ADDR_TTL = 300.0
MAX_BAD_ADDRS = 1024
_GOOD_ADDR: dict[str, str] = {}
_BAD_ADDRS: dict[str, float] = {}
_ADDR_LOCK = threading.Lock()


def _prune_bad_addrs(now: float) -> None:
    for ip in [ip for ip, until in _BAD_ADDRS.items() if until <= now]:
        _BAD_ADDRS.pop(ip, None)
    if len(_BAD_ADDRS) >= MAX_BAD_ADDRS:
        _BAD_ADDRS.pop(min(_BAD_ADDRS, key=lambda k: _BAD_ADDRS[k]), None)


class _IPv4Mixin:
    def connect(self) -> None:  # type: ignore[override]
        addrs = [info[4] for info in socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM)]
        if not addrs:
            raise OSError(f"域名没有 IPv4 地址：{self.host}")
        with _ADDR_LOCK:
            _prune_bad_addrs(time.monotonic())
            preferred, bad = _GOOD_ADDR.get(self.host), set(_BAD_ADDRS)
        addrs.sort(key=(lambda a: 0 if a[0] == preferred else 1) if preferred else (lambda a: 1 if a[0] in bad else 0))
        raw_t = self.timeout if isinstance(self.timeout, (int, float)) else CONNECT_TIMEOUT
        conn_t = min(raw_t or CONNECT_TIMEOUT, CONNECT_TIMEOUT)
        last_err: OSError | None = None
        for addr in ([a for a in addrs if a[0] == preferred or a[0] not in bad] or addrs):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(conn_t)
            try:
                sock.connect(addr)
            except OSError as exc:
                last_err = exc
                with _ADDR_LOCK:
                    now = time.monotonic()
                    _prune_bad_addrs(now)
                    _BAD_ADDRS[addr[0]] = now + BAD_ADDR_TTL
                    if _GOOD_ADDR.get(self.host) == addr[0]:
                        _GOOD_ADDR.pop(self.host, None)
                sock.close()
                continue
            with _ADDR_LOCK:
                _GOOD_ADDR[self.host] = addr[0]
                _BAD_ADDRS.pop(addr[0], None)
            try:
                if isinstance(self.timeout, (int, float)) or self.timeout is None:
                    sock.settimeout(self.timeout)
            except OSError:
                pass
            try:
                self.sock = self._wrap(sock)
            except BaseException:
                sock.close()
                raise
            return
        raise last_err or OSError(f"无法连接：{self.host}")

    def _wrap(self, sock): return sock


class _IPv4HTTPConnection(_IPv4Mixin, http.client.HTTPConnection):
    pass


class _IPv4HTTPSConnection(_IPv4Mixin, http.client.HTTPSConnection):
    def _wrap(self, sock): return self._context.wrap_socket(sock, server_hostname=self.host)


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req): return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


class _IPv4HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req): return self.do_open(_IPv4HTTPConnection, req)


def build_opener(proxy_url: str = "", extra_handlers: list | None = None):
    handlers: list[object] = (
        [urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})]
        if proxy_url else [urllib.request.ProxyHandler({}), _IPv4HTTPSHandler(), _IPv4HTTPHandler()]
    )
    if extra_handlers:
        handlers.extend(extra_handlers)
    return urllib.request.build_opener(*handlers)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, *, target_host, addresses, proxied=False, **kwargs):
        super().__init__(host, **kwargs)
        self._target_host, self._addresses, self._proxied = target_host, addresses, proxied

    def connect(self):
        if self._proxied:
            return super().connect()
        last_err = None
        raw_t = self.timeout if isinstance(self.timeout, (int, float)) else CONNECT_TIMEOUT
        for family, socktype, proto, _, address in self._addresses:
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(min(raw_t or CONNECT_TIMEOUT, CONNECT_TIMEOUT))
                sock.connect(address)
                if isinstance(self.timeout, (int, float)) or self.timeout is None:
                    sock.settimeout(self.timeout)
            except OSError as exc:
                last_err = exc
                sock.close()
                continue
            self.sock = sock
            return
        raise last_err or OSError("没有可连接的已校验地址")


class _PinnedHTTPSConnection(_PinnedHTTPConnection):
    default_port = 443

    def __init__(self, host, *, context=None, **kwargs):
        super().__init__(host, **kwargs)
        self._context = context or ssl.create_default_context()

    def set_tunnel(self, host, port=None, headers=None):
        addr = self._addresses[0][4]
        super().set_tunnel(f"[{addr[0]}]" if ":" in addr[0] else addr[0], addr[1], headers=headers)

    def connect(self):
        super().connect()
        try:
            self.sock = self._context.wrap_socket(self.sock, server_hostname=self._target_host)
        except BaseException:
            self.close()
            raise


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, target_host, addresses):
        super().__init__()
        self._target_host, self._addresses = target_host, addresses

    def http_open(self, req):
        proxied = req.has_proxy()
        if proxied:
            addr = self._addresses[0][4]
            host = f"[{addr[0]}]" if ":" in addr[0] else addr[0]
            req.selector = urlsplit(req.full_url)._replace(netloc=f"{host}:{addr[1]}").geturl()
        return self.do_open(lambda h, **kw: _PinnedHTTPConnection(h, target_host=self._target_host, addresses=self._addresses, proxied=proxied, **kw), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, target_host, addresses):
        super().__init__(context=ssl.create_default_context())
        self._target_host, self._addresses = target_host, addresses

    def https_open(self, req):
        return self.do_open(lambda h, **kw: _PinnedHTTPSConnection(h, target_host=self._target_host, addresses=self._addresses, proxied=bool(req._tunnel_host), **kw), req, context=self._context)


def build_pinned_opener(target_host: str, addresses: list, proxy_url: str = "", extra_handlers: list | None = None):
    if proxy_url:
        p = urlsplit(proxy_url)
        if p.scheme != "http" or not p.hostname or p.path not in ("", "/") or p.query or p.fragment:
            raise ValueError("安全图标下载的出站代理须为 HTTP 代理地址")
        if p.port == 0:
            raise ValueError("代理端口无效")
    handlers = [
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url} if proxy_url else {}),
        _PinnedHTTPHandler(target_host, addresses), _PinnedHTTPSHandler(target_host, addresses),
    ]
    if extra_handlers:
        handlers.extend(extra_handlers)
    return urllib.request.build_opener(*handlers)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): return None


def is_loopback_url(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_http_proxy_url(proxy_url: str, *, err_cls: type[Exception] = ValueError, err_msg: str = "出站代理须为有效的 HTTP(S) 代理地址") -> str:
    cleaned = (proxy_url or "").strip()
    if not cleaned:
        return ""
    try:
        p = urlsplit(cleaned)
        port = p.port
    except ValueError:
        raise err_cls(err_msg) from None
    if p.scheme not in {"http", "https"} or not p.hostname or port == 0 or " " in cleaned or p.query or p.fragment or p.path not in {"", "/"}:
        raise err_cls(err_msg)
    return cleaned


def sanitize_error_text(value: object, *secrets: str) -> str:
    text = re.sub(r"(?i)([?&]api_key=)[^&\s]+", r"\1<已隐藏>", str(value or ""))
    text = re.sub(r"(https?://)[^/@\s]+:[^/@\s]*@", r"\1<已隐藏>@", text)
    for s in secrets:
        if s:
            text = text.replace(s, "<已隐藏>").replace(urllib.parse.quote(s, safe=""), "<已隐藏>")
    return text


def open_with_no_redirect(request: urllib.request.Request, *, timeout: float, proxy_url: str = "", loopback_no_proxy: bool = False):
    handlers: list[object] = [NoRedirectHandler()]
    if proxy_url:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    elif loopback_no_proxy:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    elif getattr(urllib.request.build_opener, "__module__", "") == "urllib.request":
        return build_opener(extra_handlers=[NoRedirectHandler()]).open(request, timeout=timeout)
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


def _origin_of(url: str) -> tuple[str, str, int] | None:
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return None
    scheme, host = (p.scheme or "").lower(), (p.hostname or "").lower()
    if scheme not in {"http", "https"} or not host or p.username is not None or p.password is not None:
        return None
    return scheme, host, (port if port is not None else (443 if scheme == "https" else 80))


def open_same_origin(open_fn, req: urllib.request.Request, *, max_redirects: int = 3, err_cls: type[Exception] = RuntimeError, err_msg: str = "拒绝跨源重定向"):
    base_origin, method, cur = _origin_of(req.full_url), (req.get_method() or "GET").upper(), req
    for _ in range(max_redirects + 1):
        try:
            return open_fn(cur)
        except urllib.error.HTTPError as exc:
            if exc.code not in {301, 302, 303, 307, 308}:
                raise
            try:
                loc = exc.headers.get("Location", "") if exc.headers else ""
            finally:
                exc.close()
            if not loc:
                raise err_cls(f"{err_msg}（缺少 Location）") from None
            next_url = urllib.parse.urljoin(cur.full_url, loc.strip())
            if base_origin is None or _origin_of(next_url) != base_origin:
                raise err_cls(err_msg) from None
            if method not in {"GET", "HEAD"}:
                raise err_cls(f"{err_msg}（非只读请求禁止重定向）") from None
            cur = urllib.request.Request(next_url, headers=dict(cur.header_items()), method=method)
    raise err_cls(f"{err_msg}（重定向次数过多）")


def open_same_origin_request(request: urllib.request.Request, *, timeout: float, proxy_url: str = "", loopback_no_proxy: bool = False,
                             use_ipv4: bool = False, err_cls: type[Exception] = RuntimeError, err_msg: str = "拒绝跨源重定向"):
    if proxy_url:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}), NoRedirectHandler())
        fn = lambda r: opener.open(r, timeout=timeout)
    elif getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
        fn = lambda r: urllib.request.urlopen(r, timeout=timeout)
    elif use_ipv4:
        fn = lambda r: open_with_no_redirect(r, timeout=timeout)
    else:
        handlers = ([urllib.request.ProxyHandler({})] if loopback_no_proxy else []) + [NoRedirectHandler()]
        opener = urllib.request.build_opener(*handlers)
        fn = lambda r: opener.open(r, timeout=timeout)
    return open_same_origin(fn, request, err_cls=err_cls, err_msg=err_msg)


def open_https_host_redirects(url: str, *, allowed_host: str, open_fn, max_redirects: int = 3, err_cls: type[Exception] = RuntimeError,
                              foreign_msg: str = "图片被重定向至非允许地址", missing_loc_msg: str = "图片重定向缺少目标地址", too_many_msg: str = "图片重定向次数过多"):
    current = url
    for _ in range(max_redirects + 1):
        try:
            p = urlsplit(current)
            port = p.port
        except ValueError:
            raise err_cls(foreign_msg) from None
        if p.scheme != "https" or p.hostname != allowed_host or port not in {None, 443} or p.username is not None or p.password is not None:
            raise err_cls(foreign_msg)
        try:
            return open_fn(urllib.request.Request(current, method="GET"))
        except urllib.error.HTTPError as exc:
            if exc.code not in {301, 302, 303, 307, 308}:
                raise
            try:
                loc = exc.headers.get("Location", "") if exc.headers else ""
            finally:
                exc.close()
            if not loc:
                raise err_cls(missing_loc_msg) from None
            current = urllib.parse.urljoin(current, loc)
    raise err_cls(too_many_msg)


def read_json_limited(response, max_bytes: int, *, err_cls: type[Exception], oversize_msg: str):
    raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise err_cls(oversize_msg)
    return json.loads(raw)


__all__ = [
    "build_opener", "build_pinned_opener", "NoRedirectHandler", "is_loopback_url",
    "validate_http_proxy_url", "sanitize_error_text", "open_with_no_redirect",
    "open_same_origin", "open_same_origin_request", "open_https_host_redirects", "read_json_limited",
]
