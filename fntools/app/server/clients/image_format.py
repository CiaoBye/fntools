"""位图魔数识别、MIME 与扩展名映射（FnTools 唯一权威实现）。

消除分散在 clients/、patches/ 与 server.py 中的 8 处重复魔数判断。
所有外部/上传图片均以字节魔数为准，不信任 HTTP Content-Type 或文件名扩展名。
"""

from __future__ import annotations

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
RASTER_MIMES: frozenset[str] = frozenset({"image/jpeg", "image/png", "image/webp"})


def detect_raster_mime(data: bytes | None) -> str:
    """按魔数识别 JPEG / PNG / WebP，返回标准 MIME；不匹配返回空串。"""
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
    """是否为受支持的位图（JPEG / PNG / WebP）。"""
    return bool(detect_raster_mime(data))


def guess_preview_content_type(data: bytes) -> str:
    """为图片预览响应确定 Content-Type（默认回退 image/jpeg）。"""
    return detect_raster_mime(data) or "image/jpeg"


def raster_kind(data: bytes, content_type: str = "") -> tuple[str, str]:
    """返回 (无点扩展名, MIME)，优先依据字节魔数，其次参考 Content-Type。"""
    mime = detect_raster_mime(data)
    if mime == "image/png":
        return "png", "image/png"
    if mime == "image/webp":
        return "webp", "image/webp"
    if mime == "image/jpeg":
        return "jpg", "image/jpeg"
    ct = (content_type or "").lower()
    if "png" in ct:
        return "png", "image/png"
    if "webp" in ct:
        return "webp", "image/webp"
    return "jpg", "image/jpeg"


def raster_extension(data: bytes, content_type: str = "", *, default: str = ".jpg") -> str:
    """返回带点扩展名（.png / .webp / .jpg）；按魔数优先，未命中时返回 default。"""
    mime = detect_raster_mime(data)
    if mime == "image/png":
        return ".png"
    if mime == "image/webp":
        return ".webp"
    if mime == "image/jpeg":
        return ".jpg"
    if content_type:
        ct = content_type.lower()
        if "png" in ct:
            return ".png"
        if "webp" in ct:
            return ".webp"
        if "jpeg" in ct or "jpg" in ct:
            return ".jpg"
    return default
