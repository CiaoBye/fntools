"""图标编解码与隔离转码器（纯标准库 + 可选系统 librsvg / ffmpeg）。

从 container_icon_probe.py 拆出，专注纯图像格式解析与受限短命子进程转码：
  * 图片 MIME 嗅探（PNG / ICO / JPEG / WebP / SVG）与尺寸读取；
  * 纯标准库 RGBA PNG 编码、BMP DIB → PNG、ICO 选帧解包；
  * SVG XXE/外链消毒 + 隔离 librsvg-2/cairo 光栅化；
  * WebP/JPEG 尺寸校验 + ffmpeg 转 PNG；
  * 单 select 统一超时与输出字节预算的短命子进程运行器。
"""

from __future__ import annotations

import binascii
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import time
import zlib

from clients import image_format
from clients.icon_library import is_png, png_problem

MAX_ICON_BYTES = 5 * 1024 * 1024
MAX_SVG_BYTES = 512 * 1024
MAX_DECODE_DIMENSION = 2048
MAX_ICO_DECODE_ATTEMPTS = 8
SUBPROCESS_MEM_LIMIT_BYTES = 256 * 1024 * 1024

_SVG_EXTERNAL_HREF_RE = re.compile(
    rb"""\b(?:xlink:)?href\s*=\s*(?:"\s*(?:https?|file|ftp|//)[^"]*"|'\s*(?:https?|file|ftp|//)[^']*')""",
    re.IGNORECASE,
)
_SVG_EXTERNAL_CSS_URL_RE = re.compile(
    rb"""url\s*\(\s*['"]?\s*(?:https?|file|ftp|//)[^)]*\)""",
    re.IGNORECASE,
)
_SVG_CSS_IMPORT_RE = re.compile(rb"@import\b[^;}\r\n]*;?", re.IGNORECASE)
_SVG_XINCLUDE_RE = re.compile(rb"<\s*(?:[a-z0-9_-]+:)?include\b", re.IGNORECASE)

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


def _png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or not is_png(data):
        return 0, 0
    try:
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    except struct.error:
        return 0, 0


def detect_image_mime(data: bytes, content_type: str = "", url: str = "") -> str:
    """按魔数优先嗅探图片 MIME（支持 PNG / ICO / JPEG / WebP / SVG），无法识别返回空串。"""
    if not data:
        return ""
    if is_png(data):
        return "image/png"
    if len(data) >= 4 and data[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    raster = image_format.detect_raster_mime(data)
    if raster and raster != "image/png":
        return raster
    # SVG：去掉 BOM 与前导空白后检查 <svg
    if len(data) <= MAX_SVG_BYTES:
        head = data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
            return "image/svg+xml"
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype == "image/svg+xml" and b"<svg" in data[:2048].lower() and len(data) <= MAX_SVG_BYTES:
        return "image/svg+xml"
    return ""


def _png_chunk(chunk_type: bytes, body: bytes) -> bytes:
    crc = binascii.crc32(chunk_type + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + chunk_type + body + struct.pack(">I", crc)


def _encode_rgba_png(width: int, height: int, rgba: bytes | bytearray) -> bytes:
    """把 RGBA 像素缓冲（行优先，上到下）编码为标准 PNG。"""
    stride = width * 4
    if len(rgba) != stride * height:
        raise ValueError("RGBA 缓冲大小与尺寸不匹配")
    row_len = stride + 1
    raw_rows = bytearray(row_len * height)
    mv = memoryview(rgba)
    for y in range(height):
        raw_rows[y * row_len + 1:(y + 1) * row_len] = mv[y * stride:(y + 1) * stride]
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw_rows, level=1)
    return (
        image_format.PNG_MAGIC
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
    if bpp == 32:
        row_bytes = width * 4
        for y in range(height):
            src_row = y if top_down else (height - 1 - y)
            s = src_row * xor_stride
            d = y * row_bytes
            chunk = xor_data[s:s + row_bytes]
            rgba[d:d + row_bytes:4] = chunk[2::4]
            rgba[d + 1:d + row_bytes:4] = chunk[1::4]
            rgba[d + 2:d + row_bytes:4] = chunk[0::4]
            alpha_slice = chunk[3::4]
            rgba[d + 3:d + row_bytes:4] = alpha_slice
            if not has_nonzero_alpha and any(alpha_slice):
                has_nonzero_alpha = True
    elif bpp == 24:
        row_bytes = width * 4
        src_bytes = width * 3
        for y in range(height):
            src_row = y if top_down else (height - 1 - y)
            s = src_row * xor_stride
            d = y * row_bytes
            chunk = xor_data[s:s + src_bytes]
            rgba[d:d + row_bytes:4] = chunk[2::3]
            rgba[d + 1:d + row_bytes:4] = chunk[1::3]
            rgba[d + 2:d + row_bytes:4] = chunk[0::3]
            if not has_and:
                rgba[d + 3:d + row_bytes:4] = b"\xff" * width
            else:
                for x in range(width):
                    rgba[d + x * 4 + 3] = 0 if _and_transparent(src_row, x) else 255
    else:
        mask = (1 << bpp) - 1
        ppb = 8 // bpp
        for y in range(height):
            src_row = y if top_down else (height - 1 - y)
            row_base = src_row * xor_stride
            dst_base = y * width * 4
            for x in range(width):
                byte = xor_data[row_base + (x // ppb)]
                shift = 8 - bpp * ((x % ppb) + 1)
                idx = (byte >> shift) & mask
                r, g, b = palette[idx] if idx < len(palette) else (0, 0, 0)
                a = 0 if _and_transparent(src_row, x) else 255
                d = dst_base + x * 4
                rgba[d], rgba[d + 1], rgba[d + 2], rgba[d + 3] = r, g, b, a

    if bpp == 32 and not has_nonzero_alpha:
        if not has_and:
            rgba[3::4] = b"\xff" * (width * height)
        else:
            for y in range(height):
                src_row = y if top_down else (height - 1 - y)
                dst_base = y * width * 4
                for x in range(width):
                    rgba[dst_base + x * 4 + 3] = 0 if _and_transparent(src_row, x) else 255

    return _encode_rgba_png(width, height, rgba)


def ico_to_png(data: bytes) -> bytes | None:
    """从 Windows .ico 中提取或转换出最高清晰度的合法 PNG 字节。"""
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
        embedded_png = 1 if (size >= 8 and data[offset:offset + 8] == image_format.PNG_MAGIC) else 0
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


_LIMITED_EXEC_SCRIPT = """
import os, resource, signal, sys

for kind, limit in (
    (resource.RLIMIT_CPU, 6),
    (resource.RLIMIT_AS, int(sys.argv[1])),
    (resource.RLIMIT_FSIZE, int(sys.argv[2])),
):
    _, hard = resource.getrlimit(kind)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    resource.setrlimit(kind, (limit, limit))
for name in ("SIGPIPE", "SIGXCPU", "SIGXFSZ"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
os.execvp(sys.argv[3], sys.argv[3:])
"""


def _run_bounded_subprocess(
    argv: list[str],
    input_bytes: bytes,
    *,
    timeout: float = 5.0,
    max_stdout: int = MAX_ICON_BYTES,
) -> bytes | None:
    """在统一截止时间与有限 stdout 字节预算下运行短命解码子进程。"""
    deadline = time.monotonic() + max(0.05, float(timeout))
    if sys.platform.startswith("linux"):
        argv = [sys.executable, "-I", "-S", "-c", _LIMITED_EXEC_SCRIPT,
                str(SUBPROCESS_MEM_LIMIT_BYTES), str(MAX_ICON_BYTES), *argv]
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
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
    """拒绝含 DOCTYPE/ENTITY/XInclude 的 SVG（防 XXE），并剥离外部 URL/文件引用（含实体编码绕过）。"""
    if not svg_data or len(svg_data) > MAX_SVG_BYTES:
        return None
    low = svg_data.lower()
    if b"<!entity" in low or b"<!doctype" in low or _SVG_XINCLUDE_RE.search(svg_data):
        return None
    import html as _html
    decoded_probe = _html.unescape(svg_data.decode("utf-8", errors="ignore")).encode("utf-8", errors="ignore")
    if _SVG_XINCLUDE_RE.search(decoded_probe):
        return None
    cleaned = _SVG_EXTERNAL_HREF_RE.sub(b"", svg_data)
    cleaned = _SVG_EXTERNAL_CSS_URL_RE.sub(b"none", cleaned)
    cleaned = _SVG_CSS_IMPORT_RE.sub(b"", cleaned)
    # 若存在通过 XML 字符实体混淆的外部 href / url / @import，直接拒绝
    cleaned_probe = _html.unescape(cleaned.decode("utf-8", errors="ignore")).encode("utf-8", errors="ignore")
    if (_SVG_EXTERNAL_HREF_RE.search(cleaned_probe)
            or _SVG_EXTERNAL_CSS_URL_RE.search(cleaned_probe)
            or _SVG_CSS_IMPORT_RE.search(cleaned_probe)):
        return None
    return cleaned


def svg_to_png(svg_data: bytes, *, size: int = 256, timeout: float = 5.0) -> bytes | None:
    """在隔离短命子进程中利用系统原生 librsvg-2 + libcairo 将 SVG 渲染为 RGBA PNG。"""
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
