"""自建 Docker 容器图标自动探测（只读，纯标准库，零外部依赖）。

探测优先级：
  1. 容器 LABEL 显式声明（fntools.icon / org.opencontainers.image.icon /
     watchcow.icon / net.unraid.docker.icon / homepage.icon / icon）：
     - 容器内绝对路径（如 `/app/public/icon.png`）：经 Docker archive API 只读读取；
     - 公网 `https://` 直链：经 secure_download 校验下载；
     - 站内相对路径（如 `/logo.png`）：拼接容器本机 Web 端口抓取。
  2. 容器本机 Web 端口自动探测（仅限 Docker API 返回的该容器真实映射/内网端口）：
     - 解析首页 HTML `<link rel="apple-touch-icon">` / `<link rel="icon">` /
       `<link rel="manifest">` 里的 icons、内联 `data:image/...` 与常见兜底路径；
     - 原生 PNG 直接可用；`.ico` 由纯标准库解包（内嵌 PNG 帧直取，BMP 帧转 RGBA PNG）；
     - SVG / WebP / JPEG 保留原始字节与 MIME，供前端 `<canvas>` 转换后一键应用。

安全边界：
  * 绝不接受用户输入任意内网 IP/端口；所有探测目标均由 Docker API 容器元数据推导；
  * 同机探测严格禁止跨主机/跨端口重定向（防止容器 302 探测宿主机其他内网服务）；
  * 单次 HTML/manifest 读取上限 256 KB、图标上限 5 MB、单次请求短超时与总时间预算。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import posixpath
import re
import shutil
import ssl
import struct
import subprocess
import sys
import time
import urllib.parse
import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

try:
    import resource as _resource
except ImportError:  # pragma: no cover - non-POSIX
    _resource = None  # type: ignore[assignment]

from clients import secure_download
from clients.docker_api import ContainerInfo, DockerClient, DockerUnavailable
from clients.icon_library import is_png, png_problem

LOG = logging.getLogger("fntools.iconprobe")

#: 支持的声明式图标 LABEL 键（按优先级）
ICON_LABEL_KEYS = (
    "fntools.icon",
    "org.opencontainers.image.icon",
    "watchcow.icon",
    "net.unraid.docker.icon",
    "homepage.icon",
    "icon",
)

#: 可选端口提示 LABEL 键
PORT_LABEL_KEYS = (
    "fntools.icon.port",
    "watchcow.service_port",
    "homepage.port",
)

#: host 网络模式下从环境变量推断 Web 端口时检查的键
ENV_PORT_KEYS = ("PORT", "HTTP_PORT", "WEB_PORT", "SERVER_PORT", "APP_PORT", "LISTEN_PORT")

#: 明确不是 Web 服务的常见端口（自动探测时跳过，节省时间并避免误连数据库等）
NON_WEB_PORTS = {
    21, 22, 23, 25, 53, 110, 123, 137, 138, 139, 143, 389, 445, 465, 514, 587,
    636, 993, 995, 1433, 1521, 2049, 2181, 2375, 2376, 3306, 3389, 4222, 5432,
    5672, 6379, 6881, 9092, 11211, 27017, 27018, 27019, 51820,
}

#: 常见 Web 端口偏好（排序靠前）
PREFERRED_WEB_PORTS = {80, 443, 3000, 3001, 5000, 5173, 8000, 8080, 8081, 8096, 8443, 8585, 8888, 9000}

MAX_HTML_BYTES = 256 * 1024
MAX_MANIFEST_BYTES = 128 * 1024
MAX_ICON_BYTES = 5 * 1024 * 1024
MAX_SVG_BYTES = 512 * 1024
MAX_DECODE_DIMENSION = 2048
MAX_HTML_BASE_LEN = 2048
MAX_HTML_URL_LEN = 2048
MAX_HTML_LINKS = 32
MAX_HTML_MANIFESTS = 8
MAX_HTML_TOTAL_URL_BYTES = 64 * 1024
MAX_ICO_DECODE_ATTEMPTS = 8
SUBPROCESS_MEM_LIMIT_BYTES = 256 * 1024 * 1024
MAX_REDIRECTS = 3
CONNECT_TIMEOUT = 2.0
READ_TIMEOUT = 2.5
DEFAULT_TIME_BUDGET = 6.0
_USER_AGENT = "FnTools/1.0 (local container icon probe)"

_SIZE_TOKEN_RE = re.compile(r"^(\d{1,5})[xX×](\d{1,5})$")
_DATA_URL_RE = re.compile(r"^data:([^;,]+)?((?:;[^;,=]+=[^;,]+)*)(;base64)?,(.*)$", re.DOTALL | re.IGNORECASE)
_SVG_EXTERNAL_HREF_RE = re.compile(
    rb"""\b(?:xlink:)?href\s*=\s*(?:"(?:https?|file|ftp|//)[^"]*"|'(?:https?|file|ftp|//)[^']*')""",
    re.IGNORECASE,
)
_SVG_EXTERNAL_CSS_URL_RE = re.compile(
    rb"""url\s*\(\s*['"]?\s*(?:https?|file|ftp|//)[^)]*\)""",
    re.IGNORECASE,
)

#: 容器文件系统兜底探测的静态子目录与图标文件名（按清晰度/概率排序）
FS_STATIC_SUBDIRS = (
    "",
    "public",
    "static",
    "dist",
    "build",
    "web",
    "assets",
    "frontend/dist",
    "client/dist",
    "ui",
    "www",
    "wwwroot",
)
FS_ICON_FILENAMES = (
    "apple-touch-icon.png",
    "icon-512.png",
    "icon-192.png",
    "icon.png",
    "logo.png",
    "favicon.png",
    "favicon.ico",
    "favicon.svg",
    "icon.svg",
    "logo.svg",
)
FS_FALLBACK_ROOTS = ("/app", "/usr/share/nginx/html", "/var/www/html", "/srv/www")

_RSVG_SUBPROCESS_SCRIPT = r"""
import ctypes, sys

class RsvgRectangle(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double), ("width", ctypes.c_double), ("height", ctypes.c_double)]

size = max(16, min(int(sys.argv[1]), 1024))
svg = sys.stdin.buffer.read()
if not svg:
    sys.exit(2)

rsvg = ctypes.CDLL("librsvg-2.so.2")
cairo = ctypes.CDLL("libcairo.so.2")
gobj = ctypes.CDLL("libgobject-2.0.so.0")

rsvg.rsvg_handle_new_from_data.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p]
rsvg.rsvg_handle_new_from_data.restype = ctypes.c_void_p
rsvg.rsvg_handle_render_document.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(RsvgRectangle), ctypes.c_void_p]
rsvg.rsvg_handle_render_document.restype = ctypes.c_int

cairo.cairo_image_surface_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
cairo.cairo_image_surface_create.restype = ctypes.c_void_p
cairo.cairo_create.argtypes = [ctypes.c_void_p]
cairo.cairo_create.restype = ctypes.c_void_p
cairo.cairo_destroy.argtypes = [ctypes.c_void_p]
cairo.cairo_surface_destroy.argtypes = [ctypes.c_void_p]
gobj.g_object_unref.argtypes = [ctypes.c_void_p]

WRITE_FUNC = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint)
cairo.cairo_surface_write_to_png_stream.argtypes = [ctypes.c_void_p, WRITE_FUNC, ctypes.c_void_p]
cairo.cairo_surface_write_to_png_stream.restype = ctypes.c_int

err = ctypes.c_void_p()
handle = rsvg.rsvg_handle_new_from_data(svg, len(svg), ctypes.byref(err))
if not handle:
    sys.exit(3)
try:
    rsvg.rsvg_handle_set_base_uri.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    rsvg.rsvg_handle_set_base_uri.restype = None
    rsvg.rsvg_handle_set_base_uri(handle, b"memory://inline.svg")
except Exception:
    pass
surf = cairo.cairo_image_surface_create(0, size, size)
cr = cairo.cairo_create(surf)
vp = RsvgRectangle(0.0, 0.0, float(size), float(size))
ok = rsvg.rsvg_handle_render_document(handle, cr, ctypes.byref(vp), ctypes.byref(err))
chunks = []
def _cb(_closure, data_ptr, length):
    chunks.append(ctypes.string_at(data_ptr, length))
    return 0
c_cb = WRITE_FUNC(_cb)
st = cairo.cairo_surface_write_to_png_stream(surf, c_cb, None) if ok else 1
cairo.cairo_destroy(cr)
cairo.cairo_surface_destroy(surf)
gobj.g_object_unref(handle)
if not ok or st != 0:
    sys.exit(4)
sys.stdout.buffer.write(b"".join(chunks))
"""


@dataclass
class ProbeCandidate:
    """一次容器图标探测命中的候选条目。"""

    source_url: str
    origin: str          # label / apple-touch-icon / manifest / icon / fallback
    mime: str            # image/png / image/x-icon / image/svg+xml / image/webp / image/jpeg
    raw_data: bytes
    png_data: bytes | None = None
    width: int = 0
    height: int = 0
    score: int = 0
    sha256: str = ""

    def to_preview_dict(self) -> dict[str, Any]:
        """返回给前端面板预览（含 data_url；若已有 PNG 则标记 ready_png=True）。"""
        payload = self.png_data if self.png_data else self.raw_data
        mime = "image/png" if self.png_data else self.mime
        b64 = base64.b64encode(payload).decode("ascii")
        return {
            "source_url": self.source_url,
            "origin": self.origin,
            "mime": mime,
            "ready_png": bool(self.png_data),
            "width": self.width,
            "height": self.height,
            "score": self.score,
            "data_url": f"data:{mime};base64,{b64}",
            "png_base64": base64.b64encode(self.png_data).decode("ascii") if self.png_data else "",
        }


# ---- 图片格式嗅探 & 纯标准库 ICO -> PNG -------------------------------------

def _png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or not is_png(data):
        return 0, 0
    try:
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    except struct.error:
        return 0, 0


def detect_image_mime(data: bytes, content_type: str = "", url: str = "") -> str:
    """按魔数优先嗅探图片 MIME，无法识别返回空串。"""
    if not data:
        return ""
    if is_png(data):
        return "image/png"
    if len(data) >= 4 and data[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    # SVG：去掉 BOM 与前导空白后检查 <svg
    if len(data) <= MAX_SVG_BYTES:
        head = data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
            return "image/svg+xml"
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype in ("image/svg+xml",) and b"<svg" in data[:2048].lower() and len(data) <= MAX_SVG_BYTES:
        return "image/svg+xml"
    return ""


def _png_chunk(chunk_type: bytes, body: bytes) -> bytes:
    crc = binascii.crc32(chunk_type + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + chunk_type + body + struct.pack(">I", crc)


def _encode_rgba_png(width: int, height: int, rgba: bytes) -> bytes:
    """把 RGBA 像素缓冲（行优先，上到下）编码为标准 PNG。"""
    stride = width * 4
    if len(rgba) != stride * height:
        raise ValueError("RGBA 缓冲大小与尺寸不匹配")
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        start = y * stride
        raw_rows.extend(rgba[start:start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _bmp_dib_to_png(dib: bytes, fallback_w: int, fallback_h: int) -> bytes | None:
    """把 ICO 内嵌的未压缩 BMP DIB 帧（32/24/8/4/1-bit）转为标准 RGBA PNG。"""
    if len(dib) < 40:
        return None
    try:
        bi_size, bi_width, bi_height, _planes, bpp, compression = struct.unpack_from("<IiiHHI", dib, 0)
        clr_used = struct.unpack_from("<I", dib, 32)[0]
    except struct.error:
        return None
    if bi_size < 40 or compression != 0 or bpp not in (1, 4, 8, 24, 32):
        return None
    width = bi_width if bi_width > 0 else fallback_w
    # ICO DIB 的 biHeight 通常为实际高度的 2 倍（XOR + AND 掩码）
    top_down = bi_height < 0
    abs_h = abs(bi_height)
    if fallback_h > 0 and abs_h == fallback_h * 2:
        height = fallback_h
    elif abs_h >= 2 and abs_h % 2 == 0 and (fallback_h <= 0 or abs_h > fallback_h):
        height = abs_h // 2
    else:
        height = abs_h or fallback_h
    if width <= 0 or height <= 0 or width > 1024 or height > 1024:
        return None

    palette: list[tuple[int, int, int]] = []
    offset = bi_size
    if bpp <= 8:
        n_colors = clr_used if clr_used > 0 else (1 << bpp)
        if n_colors > 256 or offset + n_colors * 4 > len(dib):
            return None
        for i in range(n_colors):
            b, g, r, _ = struct.unpack_from("<BBBB", dib, offset + i * 4)
            palette.append((r, g, b))
        offset += n_colors * 4

    xor_stride = ((width * bpp + 31) // 32) * 4
    xor_size = xor_stride * height
    if offset + xor_size > len(dib):
        return None
    xor_data = dib[offset:offset + xor_size]

    and_offset = offset + xor_size
    and_stride = ((width + 31) // 32) * 4
    has_and = (and_offset + and_stride * height) <= len(dib)
    and_data = dib[and_offset:and_offset + and_stride * height] if has_and else b""

    def _and_transparent(row_idx: int, x: int) -> bool:
        if not has_and:
            return False
        byte = and_data[row_idx * and_stride + (x >> 3)]
        return bool((byte >> (7 - (x & 7))) & 1)

    rgba = bytearray(width * height * 4)
    has_nonzero_alpha = False
    for y in range(height):
        src_row = y if top_down else (height - 1 - y)
        row_base = src_row * xor_stride
        dst_base = y * width * 4
        if bpp == 32:
            for x in range(width):
                p = row_base + x * 4
                b, g, r, a = xor_data[p], xor_data[p + 1], xor_data[p + 2], xor_data[p + 3]
                if a:
                    has_nonzero_alpha = True
                d = dst_base + x * 4
                rgba[d], rgba[d + 1], rgba[d + 2], rgba[d + 3] = r, g, b, a
        elif bpp == 24:
            for x in range(width):
                p = row_base + x * 3
                b, g, r = xor_data[p], xor_data[p + 1], xor_data[p + 2]
                a = 0 if _and_transparent(src_row, x) else 255
                d = dst_base + x * 4
                rgba[d], rgba[d + 1], rgba[d + 2], rgba[d + 3] = r, g, b, a
        else:
            mask = (1 << bpp) - 1
            ppb = 8 // bpp
            for x in range(width):
                byte = xor_data[row_base + (x // ppb)]
                shift = 8 - bpp * ((x % ppb) + 1)
                idx = (byte >> shift) & mask
                r, g, b = palette[idx] if idx < len(palette) else (0, 0, 0)
                a = 0 if _and_transparent(src_row, x) else 255
                d = dst_base + x * 4
                rgba[d], rgba[d + 1], rgba[d + 2], rgba[d + 3] = r, g, b, a

    # 某些 32bpp ICO 所有 alpha 字节都是 0，此时回退用 AND 掩码决定透明度
    if bpp == 32 and not has_nonzero_alpha:
        for y in range(height):
            src_row = y if top_down else (height - 1 - y)
            dst_base = y * width * 4
            for x in range(width):
                rgba[dst_base + x * 4 + 3] = 0 if _and_transparent(src_row, x) else 255

    png = _encode_rgba_png(width, height, bytes(rgba))
    return png if not png_problem(png) else None


def ico_to_png(data: bytes) -> bytes | None:
    """从 Windows .ico 中提取或转换出最高清晰度的合法 PNG 字节。

    仅保存帧偏移元数据、按清晰度排序后逐帧按需切片转换，避免 64 帧重叠区间放大内存。
    """
    if len(data) < 6 or len(data) > MAX_ICON_BYTES:
        return None
    try:
        reserved, ico_type, count = struct.unpack_from("<HHH", data, 0)
    except struct.error:
        return None
    if reserved != 0 or ico_type != 1 or count <= 0 or count > 64:
        return None
    if len(data) < 6 + count * 16:
        return None

    entries: list[tuple[tuple[int, int, int], int, int, int, int, int]] = []
    seen_spans: set[tuple[int, int]] = set()
    for i in range(count):
        w_b, h_b, _cc, _res, _planes, bpp, size, offset = struct.unpack_from(
            "<BBBBHHII", data, 6 + i * 16
        )
        if size <= 0 or size > MAX_ICON_BYTES or offset < 6 + count * 16 or offset + size > len(data):
            continue
        span = (offset, size)
        if span in seen_spans:
            continue
        seen_spans.add(span)
        w = w_b or 256
        h = h_b or 256
        embedded_png = 1 if (size >= 8 and data[offset:offset + 8] == b"\x89PNG\r\n\x1a\n") else 0
        if embedded_png and size >= 24:
            try:
                pw, ph = struct.unpack_from(">II", data, offset + 16)
                if pw and ph:
                    w, h = int(pw), int(ph)
            except struct.error:
                pass
        if w > MAX_DECODE_DIMENSION or h > MAX_DECODE_DIMENSION:
            continue
        entries.append(((embedded_png, w * h, int(bpp)), offset, size, w, h, embedded_png))

    entries.sort(key=lambda item: item[0], reverse=True)
    for (_rank, offset, size, w, h, embedded_png) in entries[:MAX_ICO_DECODE_ATTEMPTS]:
        frame = data[offset:offset + size]
        if embedded_png:
            if not png_problem(frame):
                return frame
            continue
        converted = _bmp_dib_to_png(frame, w, h)
        if converted is not None:
            return converted
    return None


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """解析 JPEG SOF 帧头宽高，失败返回 (0, 0)。"""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return 0, 0
    pos = 2
    n = len(data)
    while pos + 4 <= n:
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack_from(">H", data, pos)[0]
        if seg_len < 2 or pos + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if seg_len >= 7:
                h, w = struct.unpack_from(">HH", data, pos + 3)
                return int(w), int(h)
            break
        pos += seg_len
    return 0, 0


def _webp_dimensions(data: bytes) -> tuple[int, int]:
    """解析 WebP (VP8 / VP8L / VP8X) 帧头宽高，失败返回 (0, 0)。"""
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return 0, 0
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        w = 1 + int.from_bytes(data[24:27], "little")
        h = 1 + int.from_bytes(data[27:30], "little")
        return w, h
    if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        raw_w, raw_h = struct.unpack_from("<HH", data, 26)
        return raw_w & 0x3FFF, raw_h & 0x3FFF
    if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = struct.unpack_from("<I", data, 21)[0]
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return w, h
    return 0, 0


def _subproc_rlimit() -> None:
    """为不可信图像解码子进程设置内存与 CPU 软硬上限（仅 POSIX）。"""
    if _resource is None:
        return
    try:
        _resource.setrlimit(_resource.RLIMIT_CPU, (6, 6))
    except (OSError, ValueError):
        pass
    if hasattr(_resource, "RLIMIT_AS"):
        try:
            _resource.setrlimit(_resource.RLIMIT_AS, (SUBPROCESS_MEM_LIMIT_BYTES, SUBPROCESS_MEM_LIMIT_BYTES))
        except (OSError, ValueError):
            pass


def _run_bounded_subprocess(
    argv: list[str],
    input_bytes: bytes,
    *,
    timeout: float = 5.0,
    max_stdout: int = MAX_ICON_BYTES,
) -> bytes | None:
    """在统一截止时间与有限 stdout 字节预算下运行短命解码子进程（stdin 写入与 stdout 读取共用限时）。"""
    import select

    deadline = time.monotonic() + max(0.05, float(timeout))
    preexec = _subproc_rlimit if sys.platform.startswith("linux") else None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            preexec_fn=preexec,
        )
    except OSError:
        return None
    try:
        assert proc.stdin is not None and proc.stdout is not None
        in_fd: int | None = proc.stdin.fileno()
        out_fd: int | None = proc.stdout.fileno()
        os.set_blocking(in_fd, False)
        os.set_blocking(out_fd, False)
        in_view = memoryview(input_bytes)
        in_offset = 0
        if not input_bytes:
            proc.stdin.close()
            in_fd = None
        chunks: list[bytes] = []
        total = 0
        while out_fd is not None or in_fd is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                proc.kill()
                proc.wait(timeout=1.0)
                return None
            rlist = [out_fd] if out_fd is not None else []
            wlist = [in_fd] if in_fd is not None else []
            ready_r, ready_w, _ = select.select(rlist, wlist, [], min(0.05, rem))
            if in_fd is not None and in_fd in ready_w:
                try:
                    written = os.write(in_fd, in_view[in_offset:in_offset + 32768])
                    if written > 0:
                        in_offset += written
                    if in_offset >= len(in_view):
                        proc.stdin.close()
                        in_fd = None
                except (BlockingIOError, InterruptedError):
                    pass
                except OSError:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                    in_fd = None
            if out_fd is not None and out_fd in ready_r:
                try:
                    chunk = os.read(out_fd, 32768)
                except (BlockingIOError, InterruptedError):
                    chunk = None
                except OSError:
                    chunk = b""
                if chunk == b"":
                    out_fd = None
                elif chunk:
                    total += len(chunk)
                    if total > max_stdout:
                        proc.kill()
                        proc.wait(timeout=1.0)
                        return None
                    chunks.append(chunk)
            if not ready_r and not ready_w and proc.poll() is not None:
                if in_fd is not None:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                    in_fd = None
                if out_fd is None:
                    break
        rem = max(0.05, deadline - time.monotonic())
        rc = proc.wait(timeout=rem)
        if rc != 0:
            return None
        return b"".join(chunks)
    except (OSError, subprocess.SubprocessError, ValueError):
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass
        return None
    finally:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _sanitize_svg(svg_data: bytes) -> bytes | None:
    """拒绝含 DOCTYPE/ENTITY 的 SVG（防 XXE），并剥离外部 URL/文件引用。"""
    if not svg_data or len(svg_data) > MAX_SVG_BYTES:
        return None
    low = svg_data.lower()
    if b"<!entity" in low or b"<!doctype" in low:
        return None
    cleaned = _SVG_EXTERNAL_HREF_RE.sub(b"", svg_data)
    cleaned = _SVG_EXTERNAL_CSS_URL_RE.sub(b"none", cleaned)
    return cleaned


def svg_to_png(svg_data: bytes, *, size: int = 256, timeout: float = 5.0) -> bytes | None:
    """在隔离短命子进程中利用系统原生 librsvg-2 + libcairo 将 SVG 渲染为 RGBA PNG。

    不落地临时文件；若当前宿主机未安装 librsvg/cairo 则安静返回 None（由前端 Canvas 兜底）。
    """
    cleaned = _sanitize_svg(svg_data)
    if cleaned is None:
        return None
    out = _run_bounded_subprocess(
        [sys.executable, "-c", _RSVG_SUBPROCESS_SCRIPT, str(int(size))],
        cleaned,
        timeout=timeout,
        max_stdout=MAX_ICON_BYTES,
    )
    if not out or len(out) > MAX_ICON_BYTES or png_problem(out):
        return None
    return out


def raster_to_png(data: bytes, *, timeout: float = 5.0) -> bytes | None:
    """利用系统 ffmpeg（若存在）将 WebP / JPEG 转为标准 PNG（解码前先限制像素尺寸）。"""
    if not data or len(data) > MAX_ICON_BYTES:
        return None
    w, h = _jpeg_dimensions(data) if data[:2] == b"\xff\xd8" else _webp_dimensions(data)
    if w <= 0 or h <= 0 or w > MAX_DECODE_DIMENSION or h > MAX_DECODE_DIMENSION:
        return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    out = _run_bounded_subprocess(
        [ffmpeg, "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
        data,
        timeout=timeout,
        max_stdout=MAX_ICON_BYTES,
    )
    if not out or len(out) > MAX_ICON_BYTES or png_problem(out):
        return None
    return out


# ---- HTML / Data URL / Manifest 解析 ----------------------------------------

class _HeadIconParser(HTMLParser):
    """提取页面里的 <base>, <link rel=*icon*>, <link rel=manifest>（有界收集防内存放大）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base_href: str = ""
        self.icon_links: list[dict[str, str]] = []
        self.manifest_hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t == "base" and not self.base_href and attr_map.get("href"):
            base_val = attr_map["href"]
            if len(base_val) <= MAX_HTML_BASE_LEN:
                self.base_href = base_val
            return
        if t != "link":
            return
        rel_tokens = set(attr_map.get("rel", "").lower().split()[:8])
        href = attr_map.get("href", "")
        if not href or not rel_tokens:
            return
        is_data = href.lower().startswith("data:")
        if not is_data and len(href) > MAX_HTML_URL_LEN:
            return
        if is_data and len(href) > MAX_ICON_BYTES * 2:
            return
        if "manifest" in rel_tokens:
            if not is_data and len(self.manifest_hrefs) < MAX_HTML_MANIFESTS and href not in self.manifest_hrefs:
                self.manifest_hrefs.append(href)
            return
        if rel_tokens & {"apple-touch-icon", "apple-touch-icon-precomposed", "icon", "fluid-icon"}:
            if len(self.icon_links) >= MAX_HTML_LINKS:
                return
            origin = "apple-touch-icon" if (rel_tokens & {"apple-touch-icon", "apple-touch-icon-precomposed"}) else "icon"
            self.icon_links.append({
                "href": href,
                "origin": origin,
                "sizes": attr_map.get("sizes", "")[:256],
                "type": attr_map.get("type", "")[:128],
            })


def parse_html_icons(html_text: str, page_url: str) -> tuple[list[dict[str, Any]], list[str]]:
    """从 HTML 解析 (图标链接候选列表, manifest URL 列表)，严格限制累计 URL 字节。"""
    parser = _HeadIconParser()
    try:
        parser.feed(html_text[:MAX_HTML_BYTES])
        parser.close()
    except Exception:  # noqa: BLE001
        pass
    base = page_url
    if parser.base_href and len(parser.base_href) <= MAX_HTML_BASE_LEN:
        try:
            joined_base = urllib.parse.urljoin(page_url, parser.base_href)
            if len(joined_base) <= MAX_HTML_BASE_LEN:
                urllib.parse.urlsplit(joined_base)
                base = joined_base
        except ValueError:
            pass
    icons: list[dict[str, Any]] = []
    total_url_bytes = 0
    for item in parser.icon_links:
        href = item["href"]
        if href.lower().startswith("data:"):
            resolved = href
        else:
            try:
                resolved = urllib.parse.urljoin(base, href)
                urllib.parse.urlsplit(resolved)
            except ValueError:
                continue
            if len(resolved) > MAX_HTML_URL_LEN:
                continue
            total_url_bytes += len(resolved)
            if total_url_bytes > MAX_HTML_TOTAL_URL_BYTES:
                break
        icons.append({
            "url": resolved,
            "origin": item["origin"],
            "sizes": item["sizes"],
            "type": item["type"],
        })
    manifests: list[str] = []
    for m in parser.manifest_hrefs:
        if m.lower().startswith("data:"):
            continue
        try:
            resolved_m = urllib.parse.urljoin(base, m)
            urllib.parse.urlsplit(resolved_m)
        except ValueError:
            continue
        if len(resolved_m) <= MAX_HTML_URL_LEN:
            manifests.append(resolved_m)
    return icons, manifests


def _parse_sizes_hint(sizes: str) -> int:
    if not sizes:
        return 0
    s = sizes[:256].strip()
    if s.lower() == "any":
        return 256
    best = 0
    for tok in s.split()[:16]:
        m = _SIZE_TOKEN_RE.match(tok)
        if not m:
            continue
        try:
            w, h = int(m.group(1)), int(m.group(2))
            best = max(best, min(w, h))
        except ValueError:
            continue
    return best


def _decode_data_url(url: str) -> tuple[bytes, str] | None:
    m = _DATA_URL_RE.match(url.strip())
    if not m:
        return None
    mime = (m.group(1) or "").strip().lower()
    is_b64 = bool(m.group(3))
    body = m.group(4) or ""
    if len(body) > MAX_ICON_BYTES * 2:
        return None
    try:
        if is_b64:
            raw = base64.b64decode(urllib.parse.unquote(body), validate=False)
        else:
            raw = urllib.parse.unquote_to_bytes(body)
    except (binascii.Error, ValueError):
        return None
    if not raw or len(raw) > MAX_ICON_BYTES:
        return None
    return raw, mime


# ---- 本机容器 HTTP 抓取（仅允许容器自身 host:port，防跨端口/跨主机重定向） ----

def _is_allowed_container_host(host: str) -> bool:
    if host in ("127.0.0.1", "localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback) and not addr.is_unspecified


def _http_fetch_local(
    url: str,
    *,
    allowed_host: str,
    allowed_port: int,
    max_bytes: int,
    accept: str = "*/*",
    timeout: float = READ_TIMEOUT,
    deadline: float | None = None,
) -> tuple[int, str, str, bytes] | None:
    """仅向指定本机容器 (allowed_host, allowed_port) 发起只读 GET。

    返回 (status, final_url, content_type, body)；拒绝跨主机或跨端口重定向。
    """
    current = url
    eff_deadline = deadline if deadline is not None else (time.monotonic() + max(timeout, READ_TIMEOUT) * (MAX_REDIRECTS + 1))
    for _ in range(MAX_REDIRECTS + 1):
        remaining = eff_deadline - time.monotonic()
        if remaining <= 0:
            return None
        parsed = urllib.parse.urlsplit(current)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        if scheme not in ("http", "https"):
            return None
        if host != allowed_host or port != allowed_port:
            return None
        if not _is_allowed_container_host(host):
            return None
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        conn: http.client.HTTPConnection | None = None
        try:
            step_timeout = max(0.15, min(CONNECT_TIMEOUT, timeout, remaining))
            if scheme == "https":
                ctx = ssl._create_unverified_context()
                conn = http.client.HTTPSConnection(host, port, timeout=step_timeout, context=ctx)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=step_timeout)
            conn.request("GET", path, headers={
                "Host": f"{host}:{port}",
                "User-Agent": _USER_AGENT,
                "Accept": accept,
                "Accept-Encoding": "identity",
                "Connection": "close",
            })
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                if not loc:
                    return None
                current = urllib.parse.urljoin(current, loc.strip())
                continue
            declared = resp.getheader("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                return None
            chunks: list[bytes] = []
            total = 0
            while True:
                rem_read = eff_deadline - time.monotonic()
                if rem_read <= 0:
                    return None
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(max(0.1, min(timeout, rem_read)))
                    except OSError:
                        pass
                chunk = resp.read(32768)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            ctype = resp.getheader("Content-Type") or ""
            return resp.status, current, ctype, b"".join(chunks)
        except OSError:
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
    return None


def _score_candidate(origin: str, mime: str, ready_png: bool, w: int, h: int) -> int:
    origin_score = {
        "label": 500,
        "apple-touch-icon": 320,
        "manifest": 300,
        "icon": 240,
        "container-fs": 220,
        "fallback": 140,
    }.get(origin, 100)
    if mime == "image/png" and ready_png:
        fmt_score = 130
    elif mime == "image/x-icon" and ready_png:
        fmt_score = 115
    elif mime == "image/svg+xml" and ready_png:
        fmt_score = 105
    elif ready_png:
        fmt_score = 100
    else:
        fmt_score = 80 if mime == "image/svg+xml" else 50
    dim = min(w, h) if (w and h) else max(w, h)
    if 128 <= dim <= 512:
        size_score = 100
    elif 64 <= dim < 128:
        size_score = 75
    elif dim > 512:
        size_score = 65
    elif 32 <= dim < 64:
        size_score = 45
    elif dim > 0:
        size_score = 20
    else:
        size_score = 55 if mime == "image/svg+xml" else 30
    return origin_score + fmt_score + size_score


def _build_candidate(
    raw: bytes,
    *,
    source_url: str,
    origin: str,
    content_type: str = "",
    size_hint: int = 0,
) -> ProbeCandidate | None:
    if not raw or len(raw) > MAX_ICON_BYTES:
        return None
    mime = detect_image_mime(raw, content_type=content_type, url=source_url)
    if not mime:
        return None
    png_data: bytes | None = None
    w = h = size_hint
    if mime == "image/png":
        if png_problem(raw):
            return None
        png_data = raw
        w, h = _png_dimensions(raw)
    elif mime == "image/x-icon":
        png_data = ico_to_png(raw)
        if png_data is not None:
            w, h = _png_dimensions(png_data)
    elif mime == "image/svg+xml":
        png_data = svg_to_png(raw, size=256)
        if png_data is not None:
            w, h = _png_dimensions(png_data)
    elif mime in ("image/webp", "image/jpeg"):
        png_data = raster_to_png(raw)
        if png_data is not None:
            w, h = _png_dimensions(png_data)
    digest = hashlib.sha256(png_data or raw).hexdigest()
    score = _score_candidate(origin, mime, bool(png_data), w, h)
    return ProbeCandidate(
        source_url=source_url,
        origin=origin,
        mime=mime,
        raw_data=raw,
        png_data=png_data,
        width=w,
        height=h,
        score=score,
        sha256=digest,
    )


def _discover_endpoints(
    container: ContainerInfo,
    docker: DockerClient | None = None,
) -> list[tuple[str, int]]:
    """按优先级推导容器可能暴露 Web 服务的本机 (host, port) 列表。

    安全约束：
      * 所有非 host 网络候选必须来自 Docker API 确认归属该容器的 TCP 端口映射或容器私网 IP；
      * 镜像/容器 PORT_LABEL_KEYS 仅用于提升已确认归属端口的优先级，不得凭空指向宿主机其他端口；
      * 所有自动探测端口统一经过 NON_WEB_PORTS 过滤，并保留 Docker 返回的绑定 IP。
    """
    endpoints: list[tuple[int, str, int]] = []
    seen: set[tuple[str, int]] = set()
    preferred_label_ports: set[int] = set()
    for key in PORT_LABEL_KEYS:
        val = str(container.labels.get(key) or "").strip()
        if val.isdigit():
            pnum = int(val)
            if 0 < pnum <= 65535 and pnum not in NON_WEB_PORTS:
                preferred_label_ports.add(pnum)

    def _add(priority: int, host: str, port: int) -> None:
        if port <= 0 or port > 65535:
            return
        if port in NON_WEB_PORTS:
            return
        if not _is_allowed_container_host(host):
            return
        key = (host, port)
        if key in seen:
            return
        seen.add(key)
        pref = 0 if (port in preferred_label_ports or port in PREFERRED_WEB_PORTS) else 1
        eff_priority = 0 if port in preferred_label_ports else priority
        endpoints.append((eff_priority * 10 + pref, host, port))

    # 1) Docker 宿主机 TCP 端口映射（尊重绑定 IP，仅通配/回环映射至 127.0.0.1）
    for p in container.ports:
        proto = str(p.get("type") or "tcp").strip().lower()
        if proto and proto != "tcp":
            continue
        pub = int(p.get("public_port") or 0)
        if pub <= 0:
            continue
        bind_ip = str(p.get("ip") or "").strip()
        if bind_ip in ("", "0.0.0.0", "::", "127.0.0.1", "::1"):
            target_host = "127.0.0.1"
        elif _is_allowed_container_host(bind_ip):
            target_host = bind_ip
        else:
            continue
        _add(1, target_host, pub)

    # 2) host 网络模式不自动凭 ExposedPorts / ENV_PORT 探测 127.0.0.1（无法证明宿主机监听归属该容器），
    # 交由 LABEL 声明与容器文件系统只读 archive 兜底处理。

    # 3) 桥接网络无宿主机映射时，尝试容器私网 IP + PrivatePort（仅 TCP）
    if not endpoints and container.container_ips:
        for ip in container.container_ips:
            if not _is_allowed_container_host(ip):
                continue
            for p in container.ports:
                proto = str(p.get("type") or "tcp").strip().lower()
                if proto and proto != "tcp":
                    continue
                priv = int(p.get("private_port") or 0)
                if priv > 0:
                    _add(3, ip, priv)

    endpoints.sort(key=lambda item: (item[0], item[2]))
    return [(host, port) for _, host, port in endpoints[:4]]


def _probe_label_icon(
    container: ContainerInfo,
    docker: DockerClient | None,
    *,
    proxy_url: str = "",
    deadline: float | None = None,
) -> tuple[ProbeCandidate | None, str]:
    """读取容器 LABEL 声明的图标；若为相对路径则返回 (None, rel_path) 交由本机 Web 阶段拼接。"""
    raw_val = ""
    matched_key = ""
    for key in ICON_LABEL_KEYS:
        val = str(container.labels.get(key) or "").strip()
        if val:
            raw_val = val
            matched_key = key
            break
    if not raw_val:
        return None, ""

    if raw_val.lower().startswith("data:"):
        decoded = _decode_data_url(raw_val)
        if decoded:
            cand = _build_candidate(decoded[0], source_url=f"label:{matched_key}",
                                    origin="label", content_type=decoded[1])
            return cand, ""
        return None, ""

    if raw_val.lower().startswith("https://"):
        try:
            data = secure_download.download_image(raw_val, proxy_url=proxy_url, deadline=deadline)
            cand = _build_candidate(data, source_url=raw_val, origin="label", content_type="image/png")
            return cand, ""
        except secure_download.DownloadError as exc:
            LOG.debug("LABEL 图标下载失败 %s (%s): %s", container.name, raw_val, exc)
            return None, ""

    if raw_val.startswith("file://") or raw_val.startswith("/"):
        file_path = raw_val[7:] if raw_val.startswith("file://") else raw_val
        if docker is not None:
            data = docker.read_container_file(container.id, file_path, max_bytes=MAX_ICON_BYTES)
            if data:
                cand = _build_candidate(data, source_url=f"container:{file_path}", origin="label")
                if cand is not None:
                    return cand, ""
        # 如果容器内路径没读到，且以 "/" 开头，还可能是 Web 站内相对路径（如 /logo.png）
        if raw_val.startswith("/") and not raw_val.startswith("//"):
            return None, raw_val
        return None, ""

    # 相对路径（如 assets/logo.png）交由 Web 端口拼接
    if not raw_val.lower().startswith("http://") and "://" not in raw_val:
        return None, "/" + raw_val.lstrip("/")
    return None, ""


def _probe_single_endpoint(
    host: str,
    port: int,
    *,
    label_rel_path: str,
    deadline: float,
    max_candidates: int,
) -> list[ProbeCandidate]:
    """探测单个本机容器端口，返回找到的图标候选列表。"""
    schemes = ("https", "http") if port in (443, 8443) else ("http", "https")
    page_url = ""
    html_text = ""
    active_scheme = ""

    for scheme in schemes:
        if time.monotonic() >= deadline:
            break
        base = f"{scheme}://{host}:{port}/"
        res = _http_fetch_local(
            base,
            allowed_host=host,
            allowed_port=port,
            max_bytes=MAX_HTML_BYTES,
            accept="text/html,application/xhtml+xml,*/*;q=0.8",
            deadline=deadline,
        )
        if res is None:
            continue
        status, final_url, ctype, body = res
        # HTTP 请求打到 HTTPS 端口（常见 Nginx 400），自动切到下一个协议重试
        if scheme == "http" and status == 400 and b"https" in body[:512].lower():
            continue
        active_scheme = urllib.parse.urlsplit(final_url).scheme or scheme
        page_url = final_url
        if "html" in ctype.lower() or b"<html" in body[:1024].lower() or b"<link" in body[:4096].lower():
            html_text = body.decode("utf-8", "ignore")
        break

    if not active_scheme:
        return []

    base_root = f"{active_scheme}://{host}:{port}/"
    link_specs: list[dict[str, Any]] = []
    if label_rel_path:
        link_specs.append({
            "url": urllib.parse.urljoin(base_root, label_rel_path),
            "origin": "label",
            "sizes": "",
            "type": "",
        })

    manifests: list[str] = []
    if html_text and page_url:
        parsed_links, manifests = parse_html_icons(html_text, page_url)
        link_specs.extend(parsed_links)

    # 读取 manifest.json（通常带有 192x192 / 512x512 高清 PNG）
    for m_url in manifests[:2]:
        if time.monotonic() >= deadline:
            break
        m_res = _http_fetch_local(
            m_url,
            allowed_host=host,
            allowed_port=port,
            max_bytes=MAX_MANIFEST_BYTES,
            accept="application/manifest+json,application/json,*/*;q=0.5",
            deadline=deadline,
        )
        if not m_res or m_res[0] != 200:
            continue
        try:
            manifest = json.loads(m_res[3].decode("utf-8", "ignore"))
        except ValueError:
            continue
        icons = manifest.get("icons") if isinstance(manifest, dict) else None
        if isinstance(icons, list):
            for ic in icons[:10]:
                if not isinstance(ic, dict) or not ic.get("src"):
                    continue
                src = str(ic["src"]).strip()
                resolved = src if src.lower().startswith("data:") else urllib.parse.urljoin(m_res[1], src)
                link_specs.append({
                    "url": resolved,
                    "origin": "manifest",
                    "sizes": str(ic.get("sizes") or ""),
                    "type": str(ic.get("type") or ""),
                })

    # 常见兜底路径
    for fb in ("/apple-touch-icon.png", "/favicon.png", "/favicon.ico"):
        link_specs.append({
            "url": urllib.parse.urljoin(base_root, fb),
            "origin": "fallback",
            "sizes": "",
            "type": "",
        })

    # 先按声明信息粗排序、去重 URL，优先抓高概率高清 PNG
    def _link_order(spec: dict[str, Any]) -> tuple[int, int, int]:
        orig_rank = {"label": 0, "apple-touch-icon": 1, "manifest": 2, "icon": 3, "fallback": 4}.get(spec["origin"], 5)
        u_low = spec["url"].lower()
        t_low = (spec.get("type") or "").lower()
        is_png_hint = 0 if ("png" in t_low or u_low.endswith(".png")) else (1 if ("icon" in t_low or u_low.endswith(".ico")) else 2)
        return (orig_rank, is_png_hint, -_parse_sizes_hint(spec.get("sizes") or ""))

    link_specs.sort(key=_link_order)

    seen_urls: set[str] = set()
    seen_sha: set[str] = set()
    found: list[ProbeCandidate] = []

    for spec in link_specs:
        if time.monotonic() >= deadline or len(found) >= max_candidates:
            break
        u = spec["url"]
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        size_hint = _parse_sizes_hint(spec.get("sizes") or "")

        if u.lower().startswith("data:"):
            decoded = _decode_data_url(u)
            if not decoded:
                continue
            cand = _build_candidate(decoded[0], source_url="inline:data-url",
                                    origin=spec["origin"], content_type=decoded[1],
                                    size_hint=size_hint)
        else:
            res = _http_fetch_local(
                u,
                allowed_host=host,
                allowed_port=port,
                max_bytes=MAX_ICON_BYTES,
                accept="image/png,image/x-icon,image/svg+xml,image/webp,image/*;q=0.8",
                deadline=deadline,
            )
            if not res or res[0] != 200:
                continue
            cand = _build_candidate(res[3], source_url=res[1],
                                    origin=spec["origin"], content_type=res[2],
                                    size_hint=size_hint)
        if cand is None or cand.sha256 in seen_sha:
            continue
        seen_sha.add(cand.sha256)
        found.append(cand)
        # 如果已经抓到高质量 PNG 且来自显式声明/apple-touch-icon/manifest，提前结束兜底探测
        if cand.png_data and cand.origin in ("label", "apple-touch-icon", "manifest") and min(cand.width, cand.height) >= 64:
            if len(found) >= 2:
                break

    found.sort(key=lambda c: c.score, reverse=True)
    return found


def _safe_container_join(base_dir: str, rel: str) -> str:
    """把静态引用路径安全拼接到容器内静态目录，防止 .. 越界。"""
    clean_base = posixpath.normpath(base_dir)
    if not clean_base.startswith("/") or clean_base == "/":
        return ""
    clean_rel = urllib.parse.urlsplit(rel).path.lstrip("/")
    if not clean_rel:
        return ""
    joined = posixpath.normpath(posixpath.join(clean_base, clean_rel))
    if joined == clean_base or not joined.startswith(clean_base.rstrip("/") + "/"):
        return ""
    return joined


def _probe_container_fs(
    container: ContainerInfo,
    docker: DockerClient | None,
    *,
    label_rel_path: str = "",
    deadline: float,
    max_candidates: int = 6,
) -> list[ProbeCandidate]:
    """当 Web 端口被鉴权（如 401 Basic Auth）或不可达时，通过只读 Docker archive API 读取容器内静态图标。"""
    if docker is None or time.monotonic() >= deadline:
        return []

    roots: list[str] = []
    try:
        info = docker.inspect_container(container.id)
        cfg = info.get("Config") if isinstance(info, dict) else {}
        wd = str(cfg.get("WorkingDir") or "").strip() if isinstance(cfg, dict) else ""
        if wd.startswith("/") and wd != "/":
            roots.append(posixpath.normpath(wd))
    except DockerUnavailable:
        pass

    for r in FS_FALLBACK_ROOTS:
        if r not in roots:
            roots.append(r)

    dirs: list[str] = []
    seen_dirs: set[str] = set()
    for root in roots:
        for sub in FS_STATIC_SUBDIRS:
            d = posixpath.normpath(posixpath.join(root, sub)) if sub else root
            if d.startswith("/") and d != "/" and d not in seen_dirs:
                seen_dirs.add(d)
                dirs.append(d)

    found: list[ProbeCandidate] = []
    seen_sha: set[str] = set()
    tried_files: set[str] = set()

    def _read_file_bounded(path: str, limit: int) -> bytes | None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        if getattr(docker.read_container_file, "__func__", None) is DockerClient.read_container_file:
            return docker.read_container_file(container.id, path, max_bytes=limit, timeout=rem)
        return docker.read_container_file(container.id, path, max_bytes=limit)

    def _try_file(path: str, origin: str, size_hint: int = 0) -> ProbeCandidate | None:
        if not path or path in tried_files or time.monotonic() >= deadline:
            return None
        tried_files.add(path)
        raw = _read_file_bounded(path, MAX_ICON_BYTES)
        if not raw:
            return None
        cand = _build_candidate(raw, source_url=f"container:{path}", origin=origin, size_hint=size_hint)
        if cand is None or cand.sha256 in seen_sha:
            return None
        seen_sha.add(cand.sha256)
        found.append(cand)
        return cand

    # 1) 若 LABEL 给了相对路径，先在各静态目录里试
    if label_rel_path:
        for d in dirs:
            if time.monotonic() >= deadline or len(found) >= max_candidates:
                break
            p = _safe_container_join(d, label_rel_path)
            if p and _try_file(p, "label"):
                return found

    # 2) 探测常见静态目录：先读 index.html 提取 <link rel=icon> / data-url，再试常见图标文件名
    for d in dirs:
        if time.monotonic() >= deadline or len(found) >= max_candidates:
            break
        idx_path = posixpath.join(d, "index.html")
        if idx_path not in tried_files:
            tried_files.add(idx_path)
            idx_raw = _read_file_bounded(idx_path, MAX_HTML_BYTES)
            if idx_raw:
                html_text = idx_raw.decode("utf-8", "ignore")
                links, _manifests = parse_html_icons(html_text, "http://container.local/")
                for item in links:
                    if time.monotonic() >= deadline or len(found) >= max_candidates:
                        break
                    u = item["url"]
                    hint = _parse_sizes_hint(item.get("sizes") or "")
                    if u.lower().startswith("data:"):
                        decoded = _decode_data_url(u)
                        if decoded:
                            cand = _build_candidate(
                                decoded[0],
                                source_url=f"container:{idx_path}#inline",
                                origin=item["origin"],
                                content_type=decoded[1],
                                size_hint=hint,
                            )
                            if cand and cand.sha256 not in seen_sha:
                                seen_sha.add(cand.sha256)
                                found.append(cand)
                    else:
                        try:
                            rel_path = urllib.parse.urlsplit(u).path
                        except ValueError:
                            continue
                        full_path = _safe_container_join(d, rel_path)
                        if full_path:
                            _try_file(full_path, "container-fs", size_hint=hint)
                if any(c.png_data for c in found):
                    break

        for fname in FS_ICON_FILENAMES:
            if time.monotonic() >= deadline or len(found) >= max_candidates:
                break
            cand = _try_file(posixpath.join(d, fname), "container-fs")
            if cand is not None and cand.png_data:
                break
        if any(c.png_data for c in found):
            break

    found.sort(key=lambda c: c.score, reverse=True)
    return found


def probe_container_icons(
    container: ContainerInfo,
    docker: DockerClient | None = None,
    *,
    proxy_url: str = "",
    png_only: bool = False,
    max_candidates: int = 6,
    time_budget: float = DEFAULT_TIME_BUDGET,
) -> list[ProbeCandidate]:
    """探测单个容器的可用图标候选列表（按质量降序）。"""
    deadline = time.monotonic() + max(1.0, time_budget)
    results: list[ProbeCandidate] = []
    seen_sha: set[str] = set()

    # 1) LABEL 显式声明（支持未运行容器通过 archive 读取容器内文件）
    label_cand, label_rel_path = _probe_label_icon(
        container, docker, proxy_url=proxy_url, deadline=deadline
    )
    if label_cand is not None:
        results.append(label_cand)
        seen_sha.add(label_cand.sha256)
        if label_cand.png_data and png_only:
            return results

    # 2) 运行中容器的本机 Web 端口探测
    if (container.state or "").lower() == "running":
        endpoints = _discover_endpoints(container, docker)
        for host, port in endpoints:
            if time.monotonic() >= deadline:
                break
            found = _probe_single_endpoint(
                host,
                port,
                label_rel_path=label_rel_path,
                deadline=deadline,
                max_candidates=max_candidates,
            )
            for cand in found:
                if cand.sha256 not in seen_sha:
                    seen_sha.add(cand.sha256)
                    results.append(cand)
            if any(c.png_data for c in found) or (not png_only and found):
                break

    # 3) 兜底：Web 端口开了鉴权（401/403）或未暴露端口时，通过只读 Docker archive API 读容器内静态图标
    if not results or (png_only and not any(c.png_data for c in results)):
        fs_found = _probe_container_fs(
            container,
            docker,
            label_rel_path=label_rel_path,
            deadline=deadline,
            max_candidates=max_candidates,
        )
        for cand in fs_found:
            if cand.sha256 not in seen_sha:
                seen_sha.add(cand.sha256)
                results.append(cand)

    if png_only:
        results = [c for c in results if c.png_data is not None]
    results.sort(key=lambda c: c.score, reverse=True)
    return results[:max_candidates]


def probe_best_png(
    container: ContainerInfo,
    docker: DockerClient | None = None,
    *,
    proxy_url: str = "",
    time_budget: float = DEFAULT_TIME_BUDGET,
) -> ProbeCandidate | None:
    """返回可直接写入飞牛图标目录的最佳 PNG 候选（含 ICO 自动转换）。"""
    cands = probe_container_icons(
        container,
        docker,
        proxy_url=proxy_url,
        png_only=True,
        max_candidates=3,
        time_budget=time_budget,
    )
    return cands[0] if cands else None
