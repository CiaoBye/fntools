"""Docker 图标库：内置索引 + 按需下载 + 本地缓存。

设计取舍（参考 fndesk 的做法，而不是 NaviCon）：**图片本体不随包分发**，
包里只有一份几十 KB 的名称索引；选中图标时再按模板下载，落到数据目录长期
缓存，之后离线可用。这样 fpk 体积几乎不增长，同时图标库规模能到六千多个。

索引来源：
  dash -> walkxcode/dashboard-icons   （命名规范，用于按容器/镜像名自动匹配）
  hd   -> xushier/HD-Icons            （花式高清图标，供手动挑选）
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

from clients import http_ipv4

LOG = logging.getLogger("fntools.icons")

#: 单个图标体积上限（与写入侧一致）
MAX_ICON_BYTES = 5 * 1024 * 1024
#: 下载超时
DOWNLOAD_TIMEOUT = 20.0
#: 缓存文件名允许的字符集（防目录穿越）
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$")
#: 归一化：只保留字母数字，用于自动匹配
_NORM = re.compile(r"[^a-z0-9]+")

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def normalize(text: str) -> str:
    """归一化用于匹配：小写、去掉所有非字母数字字符。"""
    return _NORM.sub("", (text or "").lower())


def is_png(data: bytes) -> bool:
    return len(data) >= 8 and data[:8] == _PNG_MAGIC


def safe_icon_name(name: str) -> str:
    """校验图标名（来自索引或用户输入），拒绝任何路径成分。"""
    name = (name or "").strip()
    if not _SAFE_NAME.match(name) or "/" in name or "\\" in name or ".." in name:
        return ""
    return name


class IconLibraryError(RuntimeError):
    pass


class IconLibrary:
    """图标库索引与缓存。"""

    def __init__(self, cache_dir: Path, index_path: Path,
                 proxy_url: str = "", user_agent: str = "FnTools/1.0",
                 local_dir: Path | None = None):
        self.cache_dir = Path(cache_dir)
        self.index_path = Path(index_path)
        self.proxy_url = (proxy_url or "").strip()
        self.user_agent = user_agent
        #: 用户自己放图标的目录：文件按「图标名.png」放进去即可，无需改名
        self.local_dir = Path(local_dir) if local_dir else None
        self._index: dict[str, Any] | None = None
        self._opener_obj: Any = None

    # ---- 本地目录（用户自行下载的图标） --------------------------------------
    def local_path(self, name: str) -> Path | None:
        """在本地目录里找这个图标，支持原名与缓存命名两种写法。"""
        if self.local_dir is None:
            return None
        safe = safe_icon_name(name)
        if not safe:
            return None
        for candidate in (self.local_dir / f"{safe}.png",
                          self.local_dir / f"hd__{safe}.png",
                          self.local_dir / f"dash__{safe}.png"):
            try:
                if candidate.is_file() and candidate.stat().st_size > 0:
                    return candidate
            except OSError:
                continue
        return None

    # ---- 索引 ---------------------------------------------------------------
    def index(self) -> dict[str, Any]:
        if self._index is None:
            try:
                raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise IconLibraryError(f"图标索引不可读：{exc}") from exc
            if not isinstance(raw, dict):
                raise IconLibraryError("图标索引格式异常")
            self._index = raw
        return self._index

    def sources(self) -> dict[str, dict[str, str]]:
        src = self.index().get("sources")
        return src if isinstance(src, dict) else {}

    def names(self, source: str = "dash") -> list[str]:
        data = self.index().get(source)
        return [n for n in data if isinstance(n, str)] if isinstance(data, list) else []

    def alias_of(self, name: str) -> str:
        aliases = self.index().get("aliases")
        if isinstance(aliases, dict):
            value = aliases.get(name)
            if isinstance(value, str):
                return value
        return ""

    def label_of(self, source: str, name: str) -> str:
        alias = self.alias_of(name)
        return alias or name

    # ---- 搜索 ---------------------------------------------------------------
    def search(self, query: str = "", source: str = "all",
               page: int = 1, limit: int = 60) -> dict[str, Any]:
        """分页搜索。query 支持中文别名（如「下载」「相册」）。"""
        limit = max(1, min(int(limit or 60), 200))
        page = max(1, int(page or 1))
        q = (query or "").strip()
        q_norm = normalize(q)

        entries: list[tuple[str, str, str]] = []   # (source, name, label)
        wanted = ["dash", "hd"] if source in ("", "all") else [source]
        for src in wanted:
            for name in self.names(src):
                label = self.label_of(src, name)
                entries.append((src, name, label))

        if q:
            def hit(item: tuple[str, str, str]) -> bool:
                src, name, label = item
                if q_norm and (q_norm in normalize(name) or q_norm in normalize(label)):
                    return True
                return q.lower() in label.lower()
            entries = [e for e in entries if hit(e)]

        total = len(entries)
        start = (page - 1) * limit
        items = [{
            "source": src,
            "name": name,
            "label": label,
            "has_alias": bool(self.alias_of(name)),
            "cached": bool(self.local_path(name)) or self.cache_path(src, name).exists(),
        } for src, name, label in entries[start:start + limit]]
        return {
            "items": items,
            "total": total,
            "page": page,
            "pages": max(1, (total + limit - 1) // limit),
            "limit": limit,
        }

    # ---- 路径与下载 ---------------------------------------------------------
    def cache_path(self, source: str, name: str) -> Path:
        safe = safe_icon_name(name)
        if not safe:
            raise IconLibraryError(f"非法图标名：{name!r}")
        src = source if source in self.sources() else "dash"
        return self.cache_dir / f"{src}__{safe}.png"

    def url_candidates(self, source: str, name: str) -> list[str]:
        """返回该图标的下载地址候选（直连优先，CDN 兜底）。"""
        safe = safe_icon_name(name)
        if not safe:
            raise IconLibraryError(f"非法图标名：{name!r}")
        cfg = self.sources().get(source) or self.sources().get("dash") or {}
        repo = str(cfg.get("repo") or "")
        ref = str(cfg.get("ref") or "main")
        directory = str(cfg.get("dir") or "")
        if not repo:
            raise IconLibraryError("图标源未配置")
        rel = f"{directory}/{safe}.png" if directory else f"{safe}.png"
        return [
            f"https://raw.githubusercontent.com/{repo}/{ref}/{rel}",
            f"https://cdn.jsdelivr.net/gh/{repo}@{ref}/{rel}",
        ]

    def _opener(self):
        """复用一个 opener：无代理时强制 IPv4（见 clients/http_ipv4 的说明）。"""
        if self._opener_obj is None:
            self._opener_obj = http_ipv4.build_opener(self.proxy_url)
        return self._opener_obj

    def _open(self, url: str):
        req = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent, "Accept": "image/png,image/*"})
        return self._opener().open(req, timeout=DOWNLOAD_TIMEOUT)

    def download(self, source: str, name: str) -> bytes:
        """下载图标原始字节（逐个候选源尝试）。"""
        last_error = ""
        for url in self.url_candidates(source, name):
            try:
                with self._open(url) as resp:
                    declared = resp.headers.get("Content-Length")
                    if declared and declared.isdigit() and int(declared) > MAX_ICON_BYTES:
                        last_error = f"图标体积超过上限（{declared} 字节）"
                        continue
                    data = resp.read(MAX_ICON_BYTES + 1)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                LOG.debug("图标下载失败 %s：%s", url, exc)
                continue
            if len(data) > MAX_ICON_BYTES:
                last_error = "图标体积超过上限"
                continue
            if not is_png(data):
                last_error = "下载内容不是 PNG 图片"
                continue
            return data
        raise IconLibraryError(f"图标 {name} 下载失败：{last_error or '未知错误'}")

    def ensure_cached(self, source: str, name: str) -> Path:
        """确保图标可用并返回其路径。

        优先级：用户自建的本地目录（原文件名即可）> 已下载的缓存 > 联网下载。
        """
        local = self.local_path(name)
        if local is not None:
            return local
        target = self.cache_path(source, name)
        if target.exists() and target.stat().st_size > 0:
            return target
        data = self.download(source, name)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(self.cache_dir))
        try:
            with open(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
            Path(tmp).chmod(0o644)
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return target

    def save_uploaded(self, name: str, data: bytes) -> Path:
        """保存用户上传的图标到缓存目录。"""
        safe = safe_icon_name(name)
        if not safe:
            raise IconLibraryError("非法图标名")
        if not is_png(data):
            raise IconLibraryError("上传内容不是 PNG 图片")
        if len(data) > MAX_ICON_BYTES:
            raise IconLibraryError("图标不能超过 5 MB")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        target = self.cache_dir / f"user__{safe}.png"
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(self.cache_dir))
        try:
            with open(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
            Path(tmp).chmod(0o644)
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return target

    # ---- 自动匹配 -----------------------------------------------------------
    def auto_match(self, hints: Iterable[str], *, source: str = "dash"
                   ) -> tuple[str, str] | None:
        """按容器名 / 镜像名猜测图标，返回 (source, name)。

        匹配优先级：精确相等 -> 图标名是提示的前缀 -> 提示是图标名的前缀
        -> 互相包含（取长度最长者，失败则返回 None）。
        """
        cands = [normalize(h) for h in hints if h]
        cands = [c for c in cands if len(c) >= 2]
        if not cands:
            return None
        names = self.names(source)
        norm_map: dict[str, str] = {}
        for name in names:
            norm_map.setdefault(normalize(name), name)
        # 1) 精确
        for c in cands:
            if c in norm_map:
                return source, norm_map[c]
        # 2) 前缀（图标名以提示开头 / 提示以图标名开头）
        best: tuple[int, str] | None = None
        for c in cands:
            for norm_name, raw in norm_map.items():
                if len(norm_name) < 3:
                    continue
                if norm_name.startswith(c) or c.startswith(norm_name):
                    score = min(len(norm_name), len(c))
                    if best is None or score > best[0]:
                        best = (score, raw)
        if best:
            return source, best[1]
        # 3) 包含
        for c in cands:
            for norm_name, raw in norm_map.items():
                if len(norm_name) >= 4 and (norm_name in c or c in norm_name):
                    return source, raw
        return None
