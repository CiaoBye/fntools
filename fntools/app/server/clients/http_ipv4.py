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
import urllib.request

#: 单次 TCP 连接的超时：坏地址要快速淘汰，不能拖住整批下载
CONNECT_TIMEOUT = 4.0
#: 每个主机最近一次连接成功的地址
_GOOD_ADDR: dict[str, str] = {}
#: 连接失败过的地址（本进程内不再优先尝试）
_BAD_ADDRS: set[str] = set()
_ADDR_LOCK = threading.Lock()


class _IPv4Mixin:
    """把 connect 限制在 IPv4 地址上，并快速绕开连不通的地址。

    实测同一域名会解析出 4 个 GitHub IP，其中 185.199.110.133 完全不通：
    curl 用 happy-eyeballs 会挑到能用的那个（0.06s），而顺序尝试的实现会
    在这个坏地址上一直等到超时。因此这里做三件事：
      1. 连接超时压到 CONNECT_TIMEOUT（默认 4s），坏地址快速淘汰；
      2. 记住最近成功的地址，后续请求直接用它；
      3. 把连不上的地址拉黑，本次进程内不再重试。
    连接成功后把 socket 超时恢复为请求超时，避免影响大图读取。
    """

    def connect(self) -> None:  # type: ignore[override]
        infos = socket.getaddrinfo(self.host, self.port,
                                   socket.AF_INET, socket.SOCK_STREAM)
        addrs = [info[4] for info in infos]
        if not addrs:
            raise OSError(f"域名没有 IPv4 地址：{self.host}")

        preferred = _GOOD_ADDR.get(self.host)
        if preferred:
            addrs.sort(key=lambda a: 0 if a[0] == preferred else 1)
        else:
            addrs.sort(key=lambda a: 1 if a[0] in _BAD_ADDRS else 0)

        connect_timeout = min(self.timeout or CONNECT_TIMEOUT, CONNECT_TIMEOUT)
        candidates = [a for a in addrs
                      if a[0] == preferred or a[0] not in _BAD_ADDRS] or addrs
        last_error: OSError | None = None
        for addr in candidates:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(connect_timeout)
            try:
                sock.connect(addr)
            except OSError as exc:
                last_error = exc
                _BAD_ADDRS.add(addr[0])
                with _ADDR_LOCK:
                    if _GOOD_ADDR.get(self.host) == addr[0]:
                        _GOOD_ADDR.pop(self.host, None)
                sock.close()
                continue
            with _ADDR_LOCK:
                _GOOD_ADDR[self.host] = addr[0]
            try:
                sock.settimeout(self.timeout)
            except OSError:
                pass
            self.sock = self._wrap(sock)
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


__all__ = ["build_opener"]
