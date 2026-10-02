"""安全下载外部图标（SSRF 防护）。

移植自 NaviCon 的 secureIconDownload 策略，按 FnTools 的纯标准库风格重写：
  * 只允许 https（http 需显式放行）；
  * DNS **全部**解析结果都必须是公网地址，拒绝环回/私网/链路本地/保留段；
  * 每跳重定向都重新解析与校验，跳数受限；
  * 流式累计大小上限 + PNG 魔数校验。

本模块只负责「取回并校验字节」，落盘由调用方（补丁）通过备份事务完成。
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse, urljoin

from clients import http_ipv4

LOG = logging.getLogger("fntools.download")

MAX_ICON_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
DOWNLOAD_TIMEOUT = 15.0
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_USER_AGENT = "FnTools/1.0 (icon fetcher)"


class DownloadError(RuntimeError):
    pass


def _public_ip(host: str) -> bool:
    """host 的所有解析结果都必须是公网地址。"""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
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
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_reserved or addr.is_unspecified):
            raise DownloadError(f"目标地址不是公网地址，已拒绝：{host} -> {raw}")
        # IPv6 额外排除唯一本地地址
        if isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local:
            raise DownloadError(f"目标地址不是公网地址，已拒绝：{host} -> {raw}")
    return True


def _validate(url: str, *, allow_http: bool) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http"):
        raise DownloadError("只支持 https 直链（http 需在设置里显式放行）")
    if parsed.scheme == "http" and not allow_http:
        raise DownloadError("出于安全考虑只接受 https 直链")
    host = parsed.hostname or ""
    if not host:
        raise DownloadError("直链缺少主机名")
    if parsed.port and parsed.port not in (80, 443):
        raise DownloadError("只允许 80 / 443 端口")
    _public_ip(host)
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def download_image(url: str, *, allow_http: bool = False,
                   proxy_url: str = "") -> bytes:
    """下载并校验一张 PNG，返回字节。失败抛 DownloadError。"""
    current = _validate((url or "").strip(), allow_http=allow_http)
    # 无代理时强制 IPv4，并把重定向交给我们自己逐跳校验
    opener = http_ipv4.build_opener(proxy_url, extra_handlers=[_NoRedirect()])

    for _hop in range(MAX_REDIRECTS + 1):
        req = urllib.request.Request(current, headers={
            "User-Agent": _USER_AGENT, "Accept": "image/png,image/*"})
        try:
            with opener.open(req, timeout=DOWNLOAD_TIMEOUT) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                declared = resp.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > MAX_ICON_BYTES:
                    raise DownloadError("图片体积超过 5 MB 上限")
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_ICON_BYTES:
                        raise DownloadError("图片体积超过 5 MB 上限")
                    chunks.append(chunk)
                data = b"".join(chunks)
                if ctype and "image" not in ctype:
                    raise DownloadError(f"返回内容不是图片（Content-Type: {ctype}）")
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("Location") if exc.headers else None
                if not location:
                    raise DownloadError("重定向缺少目标地址") from exc
                current = _validate(urljoin(current, location), allow_http=allow_http)
                continue
            raise DownloadError(f"下载失败：HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise DownloadError(f"下载失败：{exc}") from exc

        if not data:
            raise DownloadError("下载内容为空")
        if data[:8] != _PNG_MAGIC:
            raise DownloadError("下载内容不是 PNG 图片（仅支持 PNG）")
        return data

    raise DownloadError("重定向次数过多，已放弃")
