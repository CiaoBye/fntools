"""飞牛前端 JS 资源文件读写与候选定位公共原语（透明支持 gzip）。"""
from __future__ import annotations

import gzip
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from core.patch import PatchContext

MEDIA_ASSETS_DEFAULT = "/usr/local/apps/@appcenter/trim.media/static/assets"
GZIP_MAGIC = b"\x1f\x8b"


def assets_dir(ctx: PatchContext, default: str = MEDIA_ASSETS_DEFAULT) -> Path:
    return Path(ctx.settings.get("assets_dir") or default)


def read_bundle_text(path: Path) -> str:
    raw = path.read_bytes()
    return (gzip.decompress(raw) if raw[:2] == GZIP_MAGIC else raw).decode("utf-8")


def encode_bundle_like(path: Path, text: str) -> bytes:
    raw = path.read_bytes()
    data = text.encode("utf-8")
    if raw[:2] == GZIP_MAGIC:
        data = gzip.compress(data, mtime=0)
    return data


def write_bundle_text(ctx: PatchContext, path: Path, text: str) -> None:
    ctx.write(path, encode_bundle_like(path, text))


def find_bundle_candidates(directory: Path, predicate: Callable[[str], bool],
                           *, reader: Callable[[Path], str] = read_bundle_text) -> list[Path]:
    if not directory.is_dir():
        return []
    matched: list[Path] = []
    for path in sorted(directory.glob("*.js")):
        try:
            if predicate(reader(path)):
                matched.append(path)
        except (OSError, UnicodeDecodeError, gzip.BadGzipFile, EOFError):
            continue
    return matched
