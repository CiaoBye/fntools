"""安全下载外部图标与位图（SSRF 防护、DNS 固定 IP、逐跳校验）。"""
from __future__ import annotations

import http.client
import ipaddress
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, TimeoutError as FutureTimeout
from typing import Callable
from urllib.parse import urljoin, urlparse

from clients import http_ipv4, image_format

LOG = logging.getLogger("fntools.download")
MAX_ICON_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
DOWNLOAD_TIMEOUT = 15.0
_PNG_MAGIC = image_format.PNG_MAGIC
_USER_AGENT = "FnTools/1.0 (icon fetcher)"
_DNS_SLOTS = threading.BoundedSemaphore(4)
_NAT64_NETS = (ipaddress.IPv6Network("64:ff9b::/96"), ipaddress.IPv6Network("64:ff9b:1::/48"))


class DownloadError(RuntimeError):
    pass


def _check_public_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str, raw: str) -> None:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            _check_public_ip(addr.ipv4_mapped, host, raw)
            return
        if addr.sixtofour is not None or addr.teredo is not None or addr.is_site_local or any(addr in n for n in _NAT64_NETS):
            raise DownloadError(f"目标地址不是公网地址，已拒绝：{host} -> {raw}")
    if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_unspecified or addr.is_multicast or not addr.is_global:
        raise DownloadError(f"目标地址不是公网地址，已拒绝：{host} -> {raw}")


def _seconds_left(deadline: float) -> float:
    if (rem := deadline - time.monotonic()) <= 0:
        raise DownloadError("下载超时")
    return rem


def _public_addresses(host: str, port: int, *, deadline: float) -> list:
    result: Future[list] = Future()
    resolve, slots = socket.getaddrinfo, _DNS_SLOTS

    def lookup() -> None:
        try:
            result.set_result(resolve(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
        except Exception as exc:
            result.set_exception(exc)
        finally:
            slots.release()

    if not slots.acquire(timeout=_seconds_left(deadline)):
        raise DownloadError("下载超时：等待域名解析")
    try:
        _seconds_left(deadline)
        threading.Thread(target=lookup, name="icon-download-dns", daemon=True).start()
    except DownloadError:
        slots.release()
        raise
    except (OSError, RuntimeError) as exc:
        slots.release()
        raise DownloadError(f"无法启动域名解析：{host}") from exc
    try:
        infos = result.result(timeout=_seconds_left(deadline))
    except FutureTimeout as exc:
        raise DownloadError(f"下载超时：解析域名 {host}") from exc
    except OSError as exc:
        raise DownloadError(f"域名解析失败：{host}") from exc
    if not infos:
        raise DownloadError(f"域名无解析结果：{host}")
    for info in infos:
        raw = info[4][0]
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise DownloadError(f"解析到非法地址：{raw}") from exc
        _check_public_ip(addr, host, raw)
    return sorted(infos, key=lambda info: info[0] != socket.AF_INET)


def _validate(url: str, *, allow_http: bool, deadline: float, allowed_hosts: set[str] | frozenset[str] | None = None) -> tuple[str, str, list]:
    try:
        p = urlparse(url)
        port = p.port
    except ValueError as exc:
        raise DownloadError("直链地址或端口无效") from exc
    if p.scheme not in ("https", "http"):
        raise DownloadError("只支持 https 直链（http 需在设置里显式放行）")
    if p.scheme == "http" and not allow_http:
        raise DownloadError("出于安全考虑只接受 https 直链")
    host = (p.hostname or "").lower()
    if not host:
        raise DownloadError("直链缺少主机名")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise DownloadError(f"目标主机不在允许列表中：{host}")
    if p.username or p.password:
        raise DownloadError("图片直链不能包含账号密码")
    if port is not None and port not in (80, 443):
        raise DownloadError("只允许 80 / 443 端口")
    if (p.scheme == "http" and port == 443) or (p.scheme == "https" and port == 80):
        raise DownloadError("协议与端口不匹配")
    return url, host, _public_addresses(host, port or (443 if p.scheme == "https" else 80), deadline=deadline)


def download_image(url: str, *, allow_http: bool = False, proxy_url: str = "", timeout: float | None = None,
                   deadline: float | None = None, allowed_hosts: set[str] | frozenset[str] | None = None,
                   require_png: bool = True, allowed_mimes: set[str] | frozenset[str] | None = None,
                   max_bytes: int | None = None, user_agent: str = _USER_AGENT, accept: str = "image/png,image/*",
                   headers_for_host: Callable[[str], dict[str, str]] | None = None) -> bytes:
    current = (url or "").strip()
    limit = MAX_ICON_BYTES if max_bytes is None else max_bytes
    base_t = DOWNLOAD_TIMEOUT if timeout is None else max(0.2, float(timeout))
    eff_deadline = deadline if deadline is not None else (time.monotonic() + base_t * (MAX_REDIRECTS + 1))

    for _ in range(MAX_REDIRECTS + 1):
        _seconds_left(eff_deadline)
        current, host, addresses = _validate(current, allow_http=allow_http, allowed_hosts=allowed_hosts, deadline=eff_deadline)
        headers = {"User-Agent": user_agent, "Accept": accept, **(headers_for_host(host) if headers_for_host else {})}
        try:
            opener = http_ipv4.build_pinned_opener(host, addresses, proxy_url, extra_handlers=[http_ipv4.NoRedirectHandler()])
            with opener.open(urllib.request.Request(current, headers=headers), timeout=min(base_t, _seconds_left(eff_deadline))) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                declared = resp.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > limit:
                    raise DownloadError("图片体积超过上限")
                sock_obj = (getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
                            or getattr(getattr(getattr(getattr(resp, "raw", None), "_fp", None), "fp", None), "raw", None))
                if sock_obj is not None and hasattr(sock_obj, "_sock"):
                    sock_obj = sock_obj._sock
                chunks, total = [], 0
                while True:
                    rem = _seconds_left(eff_deadline)
                    if sock_obj is not None and hasattr(sock_obj, "settimeout"):
                        try: sock_obj.settimeout(max(0.05, min(base_t, rem)))
                        except OSError: pass
                    chunk = resp.read(16 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise DownloadError("图片体积超过上限")
                    chunks.append(chunk)
                    _seconds_left(eff_deadline)
                data = b"".join(chunks)
                if require_png and ctype and "image" not in ctype:
                    raise DownloadError(f"返回内容不是图片（Content-Type: {ctype}）")
        except DownloadError:
            raise
        except urllib.error.HTTPError as exc:
            try:
                if exc.code in (301, 302, 303, 307, 308):
                    if not (loc := exc.headers.get("Location") if exc.headers else None):
                        raise DownloadError("重定向缺少目标地址") from exc
                    current = urljoin(current, loc)
                    continue
                raise DownloadError(f"下载失败：HTTP {exc.code}") from exc
            finally:
                exc.close()
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            raise DownloadError(f"下载失败：{exc}") from exc

        if not data:
            raise DownloadError("下载内容为空")
        if require_png and data[:8] != _PNG_MAGIC:
            raise DownloadError("下载内容不是 PNG 图片（仅支持 PNG）")
        if allowed_mimes is not None and (image_format.detect_raster_mime(data) not in allowed_mimes):
            raise DownloadError("下载内容不是 JPEG / PNG / WEBP 图片，已拒绝")
        return data
    raise DownloadError("重定向次数过多，已放弃")


def download_raster_image(url: str, *, max_bytes: int, allow_http: bool = True, proxy_url: str = "",
                          timeout: float = 12.0, headers_for_host: Callable[[str], dict[str, str]] | None = None) -> tuple[bytes, str]:
    data = download_image(url, allow_http=allow_http, proxy_url=proxy_url, timeout=timeout, require_png=False,
                          allowed_mimes=image_format.RASTER_MIMES, max_bytes=max_bytes,
                          accept="image/jpeg,image/png,image/webp,image/*;q=0.8", headers_for_host=headers_for_host)
    return data, image_format.detect_raster_mime(data)
