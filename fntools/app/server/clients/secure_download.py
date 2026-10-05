"""安全下载外部图标（SSRF 防护）。

移植自 NaviCon 的 secureIconDownload 策略，按 FnTools 的纯标准库风格重写：
  * 只允许 https（http 需显式放行）；
  * DNS **全部**解析结果都必须是公网地址，实际连接固定为本次校验的 IP；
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


def _public_addresses(host: str, port: int) -> list:
    """只解析一次：所有结果必须是公网地址，返回后用于实际连接。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                   proto=socket.IPPROTO_TCP)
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
        if not addr.is_global or addr.is_multicast:
            raise DownloadError(f"目标地址不是公网地址，已拒绝：{host} -> {raw}")
        # IPv6 额外排除唯一本地地址
        if isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local:
            raise DownloadError(f"目标地址不是公网地址，已拒绝：{host} -> {raw}")
    # IPv4 优先，保留同一次已校验解析里的 IPv6 作为兜底。
    return sorted(infos, key=lambda info: info[0] != socket.AF_INET)


def _validate(url: str, *, allow_http: bool) -> tuple[str, str, list]:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise DownloadError("直链地址或端口无效") from exc
    if parsed.scheme not in ("https", "http"):
        raise DownloadError("只支持 https 直链（http 需在设置里显式放行）")
    if parsed.scheme == "http" and not allow_http:
        raise DownloadError("出于安全考虑只接受 https 直链")
    host = parsed.hostname or ""
    if not host:
        raise DownloadError("直链缺少主机名")
    if parsed.username or parsed.password:
        raise DownloadError("图片直链不能包含账号密码")
    if port is not None and port not in (80, 443):
        raise DownloadError("只允许 80 / 443 端口")
    addresses = _public_addresses(host, port or (443 if parsed.scheme == "https" else 80))
    return url, host, addresses


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def download_image(url: str, *, allow_http: bool = False,
                   proxy_url: str = "") -> bytes:
    """下载并校验一张 PNG，返回字节。失败抛 DownloadError。"""
    current = (url or "").strip()

    for _hop in range(MAX_REDIRECTS + 1):
        current, host, addresses = _validate(current, allow_http=allow_http)
        req = urllib.request.Request(current, headers={
            "User-Agent": _USER_AGENT, "Accept": "image/png,image/*"})
        try:
            opener = http_ipv4.build_pinned_opener(
                host, addresses, proxy_url, extra_handlers=[_NoRedirect()])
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
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise DownloadError(f"下载失败：{exc}") from exc

        if not data:
            raise DownloadError("下载内容为空")
        if data[:8] != _PNG_MAGIC:
            raise DownloadError("下载内容不是 PNG 图片（仅支持 PNG）")
        return data

    raise DownloadError("重定向次数过多，已放弃")
