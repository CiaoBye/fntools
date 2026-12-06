"""位图魔数识别、MIME 与扩展名映射（FnTools 唯一权威实现）。"""
from __future__ import annotations

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
RASTER_MIMES: frozenset[str] = frozenset({"image/jpeg", "image/png", "image/webp"})
_MIME_EXT = {"image/png": ("png", ".png"), "image/webp": ("webp", ".webp"), "image/jpeg": ("jpg", ".jpg")}


def detect_raster_mime(data: bytes | None) -> str:
    if not data:
        return ""
    if data.startswith(JPEG_MAGIC):
        return "image/jpeg"
    if data.startswith(PNG_MAGIC):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def is_raster_image(data: bytes | None) -> bool:
    return bool(detect_raster_mime(data))


def guess_preview_content_type(data: bytes) -> str:
    return detect_raster_mime(data) or "image/jpeg"


def raster_kind(data: bytes, content_type: str = "") -> tuple[str, str]:
    if mime := detect_raster_mime(data):
        return _MIME_EXT[mime][0], mime
    ct = (content_type or "").lower()
    return ("png", "image/png") if "png" in ct else (("webp", "image/webp") if "webp" in ct else ("jpg", "image/jpeg"))


def raster_extension(data: bytes, content_type: str = "", *, default: str = ".jpg") -> str:
    if mime := detect_raster_mime(data):
        return _MIME_EXT[mime][1]
    if ct := (content_type or "").lower():
        if "png" in ct: return ".png"
        if "webp" in ct: return ".webp"
        if "jpeg" in ct or "jpg" in ct: return ".jpg"
    return default
