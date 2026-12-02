"""强制 IPv4 的 urllib opener。

背景（真机实测，fnOS 1.2.0701）：部分 NAS 只有 IPv4 出口，但 DNS 返回的
AAAA 记录排在 A 记录前面，``getaddrinfo`` 就把 4 个 IPv6 地址放在最前。
urllib 会**按顺序逐个尝试**，每个不可达的 IPv6 都要等到超时，于是：

    curl -4 同一个 URL : 0.37s
    urllib 默认        : 45.4s

下载图标、抓取海报这类「很多小请求」的场景会被拖慢上百倍。
curl 之所以快，是因为它做了 happy-eyeballs（并发尝试并优先可达的地址族）。

这里只取 AF_INET 的解析结果，把耗时拉回正常水平；配置了出站代理时
不强制地址族（代理地址可能是内网或 IPv6）。
"""

from __future__ import annotations

import http.client
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

#: 单次 TCP 连接的超时：坏地址要快速淘汰，不能拖住整批下载
CONNECT_TIMEOUT = 4.0
BAD_ADDR_TTL = 300.0
MAX_BAD_ADDRS = 1024
#: 每个主机最近一次连接成功的地址
_GOOD_ADDR: dict[str, str] = {}
#: 连接失败过的地址 -> 过期单调时间戳（加锁并带 TTL，避免临时抖动永久拉黑）
_BAD_ADDRS: dict[str, float] = {}
_ADDR_LOCK = threading.Lock()


def _prune_bad_addrs(now: float) -> None:
    expired = [ip for ip, until in _BAD_ADDRS.items() if until <= now]
    for ip in expired:
        _BAD_ADDRS.pop(ip, None)
    if len(_BAD_ADDRS) >= MAX_BAD_ADDRS:
        oldest = min(_BAD_ADDRS, key=lambda k: _BAD_ADDRS[k])
        _BAD_ADDRS.pop(oldest, None)


class _IPv4Mixin:
    """把 connect 限制在 IPv4 地址上，并快速绕开连不通的地址。

    实测同一域名会解析出 4 个 GitHub IP，其中 185.199.110.133 完全不通：
    curl 用 happy-eyeballs 会挑到能用的那个（0.06s），而顺序尝试的实现会
    在这个坏地址上一直等到超时。因此这里做三件事：
      1. 连接超时压到 CONNECT_TIMEOUT（默认 4s），坏地址快速淘汰；
      2. 记住最近成功的地址，后续请求直接用它；
      3. 把连不上的地址短期拉黑，TTL 过期后自动恢复。
    连接成功后把 socket 超时恢复为请求超时，避免影响大图读取。
    """

    def connect(self) -> None:  # type: ignore[override]
        infos = socket.getaddrinfo(self.host, self.port,
                                   socket.AF_INET, socket.SOCK_STREAM)
        addrs = [info[4] for info in infos]
        if not addrs:
            raise OSError(f"域名没有 IPv4 地址：{self.host}")

        now = time.monotonic()
        with _ADDR_LOCK:
            _prune_bad_addrs(now)
            preferred = _GOOD_ADDR.get(self.host)
            bad = set(_BAD_ADDRS)
        if preferred:
            addrs.sort(key=lambda a: 0 if a[0] == preferred else 1)
        else:
            addrs.sort(key=lambda a: 1 if a[0] in bad else 0)

        raw_timeout = self.timeout if isinstance(self.timeout, (int, float)) else CONNECT_TIMEOUT
        connect_timeout = min(raw_timeout or CONNECT_TIMEOUT, CONNECT_TIMEOUT)
        candidates = [a for a in addrs
                      if a[0] == preferred or a[0] not in bad] or addrs
        last_error: OSError | None = None
        for addr in candidates:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(connect_timeout)
            try:
                sock.connect(addr)
            except OSError as exc:
                last_error = exc
                with _ADDR_LOCK:
                    _prune_bad_addrs(time.monotonic())
                    _BAD_ADDRS[addr[0]] = time.monotonic() + BAD_ADDR_TTL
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
        raise last_error or OSError(f"无法连接：{self.host}")

    def _wrap(self, sock):  # type: ignore[no-untyped-def]
        return sock


class _IPv4HTTPConnection(_IPv4Mixin, http.client.HTTPConnection):
    pass


class _IPv4HTTPSConnection(_IPv4Mixin, http.client.HTTPSConnection):
    def _wrap(self, sock):  # type: ignore[no-untyped-def]
        return self._context.wrap_socket(sock, server_hostname=self.host)


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):  # type: ignore[no-untyped-def]
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


class _IPv4HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):  # type: ignore[no-untyped-def]
        return self.do_open(_IPv4HTTPConnection, req)


def build_opener(proxy_url: str = "", extra_handlers: list | None = None):
    """构造 opener：无代理时强制 IPv4，有代理时交给代理处理。"""
    handlers: list[object] = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler(
            {"http": proxy_url, "https": proxy_url}))
    else:
        # 显式传空字典：忽略环境里的 http_proxy，避免走到不通的代理
        handlers.append(urllib.request.ProxyHandler({}))
        handlers.append(_IPv4HTTPSHandler())
        handlers.append(_IPv4HTTPHandler())
    if extra_handlers:
        handlers.extend(extra_handlers)
    return urllib.request.build_opener(*handlers)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """安全下载专用：目标只连接调用方已经校验的数字地址。"""

    def __init__(self, host, *, target_host, addresses, proxied=False, **kwargs):
        super().__init__(host, **kwargs)
        self._target_host = target_host
        self._addresses = addresses
        self._proxied = proxied

    def connect(self):
        if self._proxied:
            # 代理由本机管理员配置，可以在内网；这里只解析代理，绝不解析目标。
            return super().connect()
        last_error = None
        raw_timeout = self.timeout if isinstance(self.timeout, (int, float)) else CONNECT_TIMEOUT
        for family, socktype, proto, _, address in self._addresses:
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(min(raw_timeout or CONNECT_TIMEOUT, CONNECT_TIMEOUT))
                sock.connect(address)
                if isinstance(self.timeout, (int, float)) or self.timeout is None:
                    sock.settimeout(self.timeout)
            except OSError as exc:
                last_error = exc
                sock.close()
                continue
            self.sock = sock
            return
        raise last_error or OSError("没有可连接的已校验地址")


class _PinnedHTTPSConnection(_PinnedHTTPConnection):
    default_port = 443

    def __init__(self, host, *, context=None, **kwargs):
        super().__init__(host, **kwargs)
        self._context = context or ssl.create_default_context()

    def set_tunnel(self, host, port=None, headers=None):
        # urllib 仍以原始域名发起隧道；在交给代理之前固定为已校验 IP。
        address = self._addresses[0][4]
        ip = f"[{address[0]}]" if ":" in address[0] else address[0]
        super().set_tunnel(ip, address[1], headers=headers)

    def connect(self):
        super().connect()
        try:
            # CONNECT 使用 IP，但 SNI / 证书校验必须继续针对原始域名。
            self.sock = self._context.wrap_socket(
                self.sock, server_hostname=self._target_host)
        except BaseException:
            self.close()
            raise


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, target_host, addresses):
        super().__init__()
        self._target_host = target_host
        self._addresses = addresses

    def http_open(self, req):
        proxied = req.has_proxy()
        if proxied:
            # 转发代理不能拿域名重新解析；absolute URI 使用数字 IP，Host 不变。
            parsed = urlsplit(req.full_url)
            address = self._addresses[0][4]
            host = f"[{address[0]}]" if ":" in address[0] else address[0]
            req.selector = parsed._replace(netloc=f"{host}:{address[1]}").geturl()

        def connection(host, **kwargs):
            return _PinnedHTTPConnection(
                host, target_host=self._target_host, addresses=self._addresses,
                proxied=proxied, **kwargs)

        return self.do_open(connection, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, target_host, addresses):
        super().__init__(context=ssl.create_default_context())
        self._target_host = target_host
        self._addresses = addresses

    def https_open(self, req):
        def connection(host, **kwargs):
            return _PinnedHTTPSConnection(
                host, target_host=self._target_host, addresses=self._addresses,
                proxied=bool(req._tunnel_host), **kwargs)

        return self.do_open(connection, req, context=self._context)


def build_pinned_opener(target_host: str, addresses: list, proxy_url: str = "",
                        extra_handlers: list | None = None):
    """构造每跳独立的安全 opener，固定目标 IP，同时保留原始 Host 和 TLS 身份。

    只支持 HTTP 转发/CONNECT 代理；HTTPS/SOCKS 代理需要另外实现安全传输，
    不交给默认 urllib handler 重新解析目标。普通 build_opener 不受此限制影响。
    """
    if proxy_url:
        parsed = urlsplit(proxy_url)
        if (parsed.scheme != "http" or not parsed.hostname or
                parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("安全图标下载的出站代理须为 HTTP 代理地址")
        if parsed.port == 0:
            raise ValueError("代理端口无效")
    handlers = [
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}
                                    if proxy_url else {}),
        _PinnedHTTPHandler(target_host, addresses),
        _PinnedHTTPSHandler(target_host, addresses),
    ]
    if extra_handlers:
        handlers.extend(extra_handlers)
    return urllib.request.build_opener(*handlers)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止 urllib 自动跟随 3xx 重定向，防止认证头或凭据随跨源重定向泄露。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def is_loopback_url(url: str) -> bool:
    """URL 是否指向本机回环（localhost / 127.0.0.0/8 / ::1）。"""
    import ipaddress
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_http_proxy_url(proxy_url: str, *, err_cls: type[Exception] = ValueError,
                            err_msg: str = "出站代理须为不含账号密码的 HTTP(S) 地址") -> str:
    """校验并清理出站 HTTP(S) 正向代理地址。"""
    cleaned = (proxy_url or "").strip()
    if not cleaned:
        return ""
    try:
        parsed = urlsplit(cleaned)
        parsed.port  # noqa: B018
    except ValueError:
        raise err_cls(err_msg) from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"}):
        raise err_cls(err_msg)
    return cleaned


def sanitize_error_text(value: object, *secrets: str) -> str:
    """脱敏异常或日志文本中的 api_key 参数与显式凭据（含 URL 编码形态）。"""
    import re
    text = re.sub(r"(?i)([?&]api_key=)[^&\s]+", r"\1<已隐藏>", str(value or ""))
    for secret in secrets:
        if not secret:
            continue
        text = text.replace(secret, "<已隐藏>")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted:
            text = text.replace(quoted, "<已隐藏>")
    return text


def open_with_no_redirect(request: urllib.request.Request, *, timeout: float,
                          proxy_url: str = "", loopback_no_proxy: bool = False):
    """使用禁止自动重定向的 opener 发起单跳请求（兼容测试对 build_opener 的 patch）。"""
    handlers: list[object] = [NoRedirectHandler()]
    if proxy_url:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        return urllib.request.build_opener(*handlers).open(request, timeout=timeout)
    if loopback_no_proxy:
        handlers.insert(0, urllib.request.ProxyHandler({}))
        return urllib.request.build_opener(*handlers).open(request, timeout=timeout)
    if getattr(urllib.request.build_opener, "__module__", "") == "urllib.request":
        return build_opener(extra_handlers=[NoRedirectHandler()]).open(request, timeout=timeout)
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


def _origin_of(url: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    eff_port = port if port is not None else (443 if scheme == "https" else 80)
    return scheme, host, eff_port


def open_same_origin(open_fn, req: urllib.request.Request, *,
                     max_redirects: int = 3,
                     err_cls: type[Exception] = RuntimeError,
                     err_msg: str = "拒绝跨源重定向"):
    """执行带凭据请求：仅允许严格同 (scheme, host, port) 的 GET/HEAD 重定向，其余一律拒绝。"""
    base_origin = _origin_of(req.full_url)
    method = (req.get_method() or "GET").upper()
    current_req = req
    for _ in range(max_redirects + 1):
        try:
            return open_fn(current_req)
        except urllib.error.HTTPError as exc:
            if exc.code not in {301, 302, 303, 307, 308}:
                raise
            try:
                location = exc.headers.get("Location", "") if exc.headers else ""
            finally:
                exc.close()
            if not location:
                raise err_cls(f"{err_msg}（缺少 Location）") from None
            next_url = urllib.parse.urljoin(current_req.full_url, location.strip())
            next_origin = _origin_of(next_url)
            if base_origin is None or next_origin != base_origin:
                raise err_cls(err_msg) from None
            if method not in {"GET", "HEAD"}:
                raise err_cls(f"{err_msg}（非只读请求禁止重定向）") from None
            headers = dict(current_req.header_items())
            current_req = urllib.request.Request(next_url, headers=headers, method=method)
    raise err_cls(f"{err_msg}（重定向次数过多）")


def open_same_origin_request(request: urllib.request.Request, *, timeout: float,
                             proxy_url: str = "", loopback_no_proxy: bool = False,
                             use_ipv4: bool = False,
                             err_cls: type[Exception] = RuntimeError,
                             err_msg: str = "拒绝跨源重定向"):
    """统一封装「代理/IPv4/loopback + 禁止跨源重定向」请求入口（兼容单测 patch urlopen）。"""
    if proxy_url:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}),
            NoRedirectHandler(),
        )
        return open_same_origin(
            lambda r: opener.open(r, timeout=timeout),
            request, err_cls=err_cls, err_msg=err_msg,
        )
    if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
        return open_same_origin(
            lambda r: urllib.request.urlopen(r, timeout=timeout),
            request, err_cls=err_cls, err_msg=err_msg,
        )
    if use_ipv4:
        return open_same_origin(
            lambda r: open_with_no_redirect(r, timeout=timeout),
            request, err_cls=err_cls, err_msg=err_msg,
        )
    handlers: list[object] = [NoRedirectHandler()]
    if loopback_no_proxy:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    return open_same_origin(
        lambda r: opener.open(r, timeout=timeout),
        request, err_cls=err_cls, err_msg=err_msg,
    )


def open_https_host_redirects(
    url: str,
    *,
    allowed_host: str,
    open_fn,
    max_redirects: int = 3,
    err_cls: type[Exception] = RuntimeError,
    foreign_msg: str = "图片被重定向至非允许地址",
    missing_loc_msg: str = "图片重定向缺少目标地址",
    too_many_msg: str = "图片重定向次数过多",
):
    """逐跳校验固定 HTTPS 主机（端口 443、无凭据）的 GET 下载跳转循环。"""
    current = url
    for _ in range(max_redirects + 1):
        try:
            parsed = urlsplit(current)
            port = parsed.port
        except ValueError:
            raise err_cls(foreign_msg) from None
        if (parsed.scheme != "https" or parsed.hostname != allowed_host
                or port not in {None, 443}
                or parsed.username is not None or parsed.password is not None):
            raise err_cls(foreign_msg)
        try:
            return open_fn(urllib.request.Request(current, method="GET"))
        except urllib.error.HTTPError as exc:
            if exc.code not in {301, 302, 303, 307, 308}:
                raise
            try:
                location = exc.headers.get("Location", "") if exc.headers else ""
            finally:
                exc.close()
            if not location:
                raise err_cls(missing_loc_msg) from None
            current = urllib.parse.urljoin(current, location)
    raise err_cls(too_many_msg)


def read_json_limited(response, max_bytes: int, *, err_cls: type[Exception], oversize_msg: str):
    """按字节上限读取并解析 JSON 响应。"""
    import json
    raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise err_cls(oversize_msg)
    return json.loads(raw)


__all__ = [
    "build_opener",
    "build_pinned_opener",
    "NoRedirectHandler",
    "is_loopback_url",
    "validate_http_proxy_url",
    "sanitize_error_text",
    "open_with_no_redirect",
    "open_same_origin",
    "open_same_origin_request",
    "open_https_host_redirects",
    "read_json_limited",
]
