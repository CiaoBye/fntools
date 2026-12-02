"""安全下载外部图标（SSRF 防护）。

移植自 NaviCon 的 secureIconDownload 策略，按 FnTools 的纯标准库风格重写：
  * 只允许 https（http 需显式放行）；
  * DNS **全部**解析结果都必须是公网地址，实际连接固定为本次校验的 IP；
  * 每跳重定向都重新解析与校验，跳数受限；
  * 流式累计大小上限 + PNG 魔数校验。

本模块只负责「取回并校验字节」，落盘由调用方（补丁）通过备份事务完成。
"""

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
from urllib.parse import urlparse, urljoin

from clients import http_ipv4, image_format

LOG = logging.getLogger("fntools.download")

MAX_ICON_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
DOWNLOAD_TIMEOUT = 15.0
_PNG_MAGIC = image_format.PNG_MAGIC
_USER_AGENT = "FnTools/1.0 (icon fetcher)"
_DNS_SLOTS = threading.BoundedSemaphore(4)
_NAT64_NETS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)


class DownloadError(RuntimeError):
    pass


def _check_public_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
                     host: str, raw: str) -> None:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            _check_public_ip(addr.ipv4_mapped, host, raw)
            return
        if (addr.sixtofour is not None or addr.teredo is not None
                or addr.is_site_local or any(addr in net for net in _NAT64_NETS)):
            raise DownloadError(f"目标地址不是公网地址，已拒绝：{host} -> {raw}")
    if (addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_reserved or addr.is_unspecified or addr.is_multicast
            or not addr.is_global):
        raise DownloadError(f"目标地址不是公网地址，已拒绝：{host} -> {raw}")


def _seconds_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DownloadError("下载超时")
    return remaining


def _public_addresses(host: str, port: int, *, deadline: float) -> list:
    """只解析一次：所有结果必须是公网地址，返回后用于实际连接。"""
    # 系统 getaddrinfo 无法从调用方取消。限制仍在解析的线程数量，超时后不排队。
    result: Future[list] = Future()
    resolve = socket.getaddrinfo
    slots = _DNS_SLOTS

    def lookup() -> None:
        try:
            result.set_result(resolve(host, port, type=socket.SOCK_STREAM,
                                      proto=socket.IPPROTO_TCP))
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
    # IPv4 优先，保留同一次已校验解析里的 IPv6 作为兜底。
    return sorted(infos, key=lambda info: info[0] != socket.AF_INET)


def _validate(url: str, *, allow_http: bool, deadline: float,
              allowed_hosts: set[str] | frozenset[str] | None = None) -> tuple[str, str, list]:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise DownloadError("直链地址或端口无效") from exc
    if parsed.scheme not in ("https", "http"):
        raise DownloadError("只支持 https 直链（http 需在设置里显式放行）")
    if parsed.scheme == "http" and not allow_http:
        raise DownloadError("出于安全考虑只接受 https 直链")
    host = (parsed.hostname or "").lower()
    if not host:
        raise DownloadError("直链缺少主机名")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise DownloadError(f"目标主机不在允许列表中：{host}")
    if parsed.username or parsed.password:
        raise DownloadError("图片直链不能包含账号密码")
    if port is not None and port not in (80, 443):
        raise DownloadError("只允许 80 / 443 端口")
    if (parsed.scheme == "http" and port == 443) or (parsed.scheme == "https" and port == 80):
        raise DownloadError("协议与端口不匹配")
    addresses = _public_addresses(host, port or (443 if parsed.scheme == "https" else 80),
                                  deadline=deadline)
    return url, host, addresses


def download_image(url: str, *, allow_http: bool = False,
                   proxy_url: str = "",
                   timeout: float | None = None,
                   deadline: float | None = None,
                   allowed_hosts: set[str] | frozenset[str] | None = None,
                   require_png: bool = True,
                   allowed_mimes: set[str] | frozenset[str] | None = None,
                   max_bytes: int | None = None,
                   user_agent: str = _USER_AGENT,
                   accept: str = "image/png,image/*",
                   headers_for_host: Callable[[str], dict[str, str]] | None = None) -> bytes:
    """下载并校验一张图片（默认 PNG），返回字节。失败抛 DownloadError。"""
    current = (url or "").strip()
    limit = MAX_ICON_BYTES if max_bytes is None else max_bytes
    base_timeout = DOWNLOAD_TIMEOUT if timeout is None else max(0.2, float(timeout))
    eff_deadline = deadline if deadline is not None else (time.monotonic() + base_timeout * (MAX_REDIRECTS + 1))

    for _hop in range(MAX_REDIRECTS + 1):
        _seconds_left(eff_deadline)
        current, host, addresses = _validate(current, allow_http=allow_http,
                                             allowed_hosts=allowed_hosts, deadline=eff_deadline)
        headers = {"User-Agent": user_agent, "Accept": accept}
        if headers_for_host is not None:
            headers.update(headers_for_host(host))
        req = urllib.request.Request(current, headers=headers)
        try:
            opener = http_ipv4.build_pinned_opener(
                host, addresses, proxy_url, extra_handlers=[http_ipv4.NoRedirectHandler()])
            hop_timeout = min(base_timeout, _seconds_left(eff_deadline))
            with opener.open(req, timeout=hop_timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                declared = resp.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > limit:
                    raise DownloadError("图片体积超过上限")
                raw_sock = getattr(getattr(resp, "fp", None), "raw", None)
                sock_obj = getattr(raw_sock, "_sock", None)
                chunks: list[bytes] = []
                total = 0
                while True:
                    rem_read = _seconds_left(eff_deadline)
                    if sock_obj is not None and hasattr(sock_obj, "settimeout"):
                        try:
                            sock_obj.settimeout(min(base_timeout, rem_read))
                        except OSError:
                            pass
                    chunk = resp.read(64 * 1024)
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
                    location = exc.headers.get("Location") if exc.headers else None
                    if not location:
                        raise DownloadError("重定向缺少目标地址") from exc
                    current = urljoin(current, location)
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
        if allowed_mimes is not None:
            detected = image_format.detect_raster_mime(data)
            if not detected or detected not in allowed_mimes:
                raise DownloadError("下载内容不是 JPEG / PNG / WEBP 图片，已拒绝")
        return data

    raise DownloadError("重定向次数过多，已放弃")


def download_raster_image(
    url: str,
    *,
    max_bytes: int,
    allow_http: bool = True,
    proxy_url: str = "",
    timeout: float = 12.0,
    headers_for_host: Callable[[str], dict[str, str]] | None = None,
) -> tuple[bytes, str]:
    """下载并校验位图（JPEG / PNG / WebP），返回 (字节, MIME)。"""
    data = download_image(
        url,
        allow_http=allow_http,
        proxy_url=proxy_url,
        timeout=timeout,
        require_png=False,
        allowed_mimes=image_format.RASTER_MIMES,
        max_bytes=max_bytes,
        accept="image/jpeg,image/png,image/webp,image/*;q=0.8",
        headers_for_host=headers_for_host,
    )
    return data, image_format.detect_raster_mime(data)
