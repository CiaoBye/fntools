"""Docker 图标库：内置索引 + 按需下载 + 本地缓存。

设计取舍（参考 fndesk 的做法，而不是 NaviCon）：**图片本体不随包分发**，
包里只有一份几十 KB 的名称索引；选中图标时再按模板下载，落到数据目录长期
缓存，之后离线可用。这样 fpk 体积几乎不增长，同时图标库规模能到六千多个。

索引来源：
  hd      -> xushier/HD-Icons             （圆角高清图标，适合手动挑选）
  dash    -> homarr-labs/dashboard-icons  （命名规范，适合自动匹配）
  selfhst -> selfhst/icons                （超全自托管图标库，8000+ 图标）
  local   -> 用户自备目录 icon_local_dir  （放入本地 PNG 即可直接浏览与选用）
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable, Iterable

from clients import _icon_index, http_ipv4, secure_download
from core.fs import atomic_write, read_regular_nofollow
from core.locking import OPERATIONS

LOG = logging.getLogger("fntools.icons")

#: 单个图标体积上限（与写入侧一致）
MAX_ICON_BYTES = 5 * 1024 * 1024
#: 图标宽高上限：图标用途不需要更大，同时挡住「小文件、巨大画布」的解压炸弹
MAX_ICON_DIMENSION = 2048
#: 下载超时
DOWNLOAD_TIMEOUT = 20.0
#: 下载失败后的负缓存时长（秒）：期间同名图标不再联网重试
NEGATIVE_CACHE_TTL = 600.0
#: 缓存文件名允许的字符集（防目录穿越）
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$")
#: 归一化：只保留字母数字，用于自动匹配
_NORM = re.compile(r"[^a-z0-9]+")
_HD_SUFFIX = re.compile(r"-\d+$")
_HINT_SPLIT = re.compile(r"[/:\s._-]+")
_STOP_HINTS = frozenset({
    "latest", "beta", "alpha", "stable", "edge", "local", "dev", "main", "master",
    "ghcr", "io", "lscr", "linuxserver", "library", "trim", "app", "apps",
    "server", "container", "v1", "v2", "v3", "v4",
})

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
#: 内置图标库允许下载的官方 CDN 主机白名单（逐跳重定向校验）
_ALLOWED_ICON_CDN_HOSTS = frozenset({
    "raw.githubusercontent.com",
    "cdn.jsdelivr.net",
    "fastly.jsdelivr.net",
    "gcore.jsdelivr.net",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
_ALLOWED_INDEX_API_HOSTS = frozenset({
    "api.github.com",
    "data.jsdelivr.com",
})

#: 索引按文件 mtime/size 做进程级缓存：同时挂接预编译检索结构
_INDEX_CACHE: dict[str, tuple[tuple[Any, ...], dict[str, Any], dict[str, frozenset], dict[str, Any]]] = {}
_INDEX_LOCK = threading.Lock()
#: 下载失败的负缓存：(源, 图标名) -> 截止时间戳
_FAILED: dict[tuple[str, str], float] = {}
_FAILED_LOCK = threading.Lock()
#: 已通过 PNG 完整性校验的缓存文件指纹，仅供返回路径时使用
_VALID_PNG_CACHE: dict[Path, tuple[int, ...]] = {}
_VALID_PNG_LOCK = threading.Lock()
_MAX_VALID_PNG_CACHE = 8192


def _is_cached_valid_png(path: Path) -> bool:
    """指纹匹配时免重复校验；调用方如果需要字节，仍需通过单 fd 读取。"""
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_ICON_BYTES:
        return False
    stamp = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
    with _VALID_PNG_LOCK:
        if _VALID_PNG_CACHE.get(path) == stamp:
            return True
    if read_validated_png(path) is None:
        return False
    try:
        after = path.lstat()
        if (after.st_dev, after.st_ino, after.st_ctime_ns, after.st_mtime_ns, after.st_size) != stamp:
            return False
    except OSError:
        return False
    with _VALID_PNG_LOCK:
        if len(_VALID_PNG_CACHE) >= _MAX_VALID_PNG_CACHE:
            _VALID_PNG_CACHE.clear()
        _VALID_PNG_CACHE[path] = stamp
    return True


def normalize(text: str) -> str:
    """归一化用于匹配：小写、去掉所有非字母数字字符。"""
    return _NORM.sub("", (text or "").lower())


def png_problem(data: bytes, *, max_dimension: int = MAX_ICON_DIMENSION) -> str:
    """校验 PNG 结构完整性，合格返回空串，否则返回原因（供提示用）。

    只看文件头不够：截断文件、伪造头的任意数据、以及几十 KB 却声明上万像素
    画布的解压炸弹都能混过去。这里逐块走一遍：首块必须是 IHDR 且宽高在上限内，
    每块 CRC 正确，最后一块必须是 IEND 且恰好到文件末尾。
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 8 or data[:8] != _PNG_MAGIC:
        return "不是 PNG 图片"
    view = memoryview(data)
    pos = 8
    first = True
    saw_idat = False
    while True:
        if pos + 12 > len(data):
            return "PNG 文件不完整（缺少 IEND）"
        length = struct.unpack(">I", view[pos:pos + 4])[0]
        ctype = bytes(view[pos + 4:pos + 8])
        end = pos + 12 + length
        if length > 0x7FFFFFFF or end > len(data) or not ctype.isalpha():
            return "PNG 数据块损坏"
        if zlib.crc32(view[pos + 4:pos + 8 + length]) & 0xFFFFFFFF != \
                struct.unpack(">I", view[pos + 8 + length:end])[0]:
            return "PNG 数据块校验失败"
        if first:
            if ctype != b"IHDR" or length != 13:
                return "PNG 缺少 IHDR"
            # IHDR 数据紧跟在文件偏移 16 处：宽、高各 4 字节
            width, height = struct.unpack(">II", view[pos + 8:pos + 16])
            if not width or not height:
                return "PNG 宽高非法"
            if width > max_dimension or height > max_dimension:
                return f"图片尺寸 {width}x{height} 超过上限 {max_dimension}x{max_dimension}"
            first = False
        elif ctype == b"IHDR":
            return "PNG 包含重复 IHDR 块"
        elif ctype == b"IDAT":
            saw_idat = True
        elif ctype == b"IEND":
            if length != 0:
                return "PNG IEND 块长度非法"
            if not saw_idat:
                return "PNG 缺少图像数据（IDAT）"
            return "" if end == len(data) else "PNG 在 IEND 之后还有多余数据"
        pos = end


def is_png(data: bytes) -> bool:
    """结构完整、尺寸合规的 PNG 才算合格（写入与返回前统一用它）。"""
    return not png_problem(data)


def read_validated_png(
    path: Path,
    *,
    roots: Iterable[Path] | None = None,
    max_bytes: int = MAX_ICON_BYTES,
) -> bytes | None:
    """单次 fd 打开并校验 PNG 字节，消除先路径校验再 read_bytes 的 TOCTOU 竞态。"""
    p = Path(path)
    if roots is None:
        data = read_regular_nofollow(p, max_bytes=max_bytes)
        return data if data and is_png(data) else None
    resolved_roots: list[Path] = []
    for r in roots:
        try:
            resolved_roots.append(Path(r).resolve())
        except (OSError, RuntimeError):
            continue
    if not resolved_roots:
        return None
    try:
        real_parent = p.parent.resolve()
    except (OSError, RuntimeError):
        return None
    if not any(real_parent == rr or rr in real_parent.parents for rr in resolved_roots):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(p, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size <= 0 or st.st_size > max_bytes:
            return None
        lst = os.lstat(p)
        if (lst.st_ino, lst.st_dev) != (st.st_ino, st.st_dev):
            return None
        real = p.resolve()
        if not any(real.parent == rr or rr in real.parents for rr in resolved_roots):
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        data = b"".join(chunks)
    except (OSError, RuntimeError):
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if not data or not is_png(data):
        return None
    return data


def _read_index_file(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IconLibraryError(f"图标索引不可读：{exc}") from exc
    if not isinstance(raw, dict):
        raise IconLibraryError("图标索引格式异常")
    return raw


def _index_entry(
    path: Path,
    overlay_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, frozenset], dict[str, Any]]:
    """读取（必要时重新解析并合并热更新覆盖层）索引，按 mtime + size 缓存。线程安全。"""
    try:
        st = path.stat()
    except OSError as exc:
        raise IconLibraryError(f"图标索引不可读：{exc}") from exc

    ov_stamp: tuple[int, int] | None = None
    if overlay_path is not None:
        try:
            if overlay_path.is_file() and not overlay_path.is_symlink():
                ost = overlay_path.stat()
                ov_stamp = (ost.st_mtime_ns, ost.st_size)
        except OSError:
            ov_stamp = None

    key = f"{path}|{overlay_path or ''}"
    stamp = (st.st_mtime_ns, st.st_size, ov_stamp)
    with _INDEX_LOCK:
        cached = _INDEX_CACHE.get(key)
        if cached and cached[0] == stamp:
            return cached[1], cached[2], cached[3]

        base = _read_index_file(path)
        merged = dict(base)
        if overlay_path is not None and ov_stamp is not None:
            try:
                ov = _read_index_file(overlay_path)
            except IconLibraryError:
                ov = {}
            base_sources = base.get("sources") if isinstance(base.get("sources"), dict) else {}
            if isinstance(ov, dict):
                for src_key in base_sources:
                    ov_list = ov.get(src_key)
                    if isinstance(ov_list, list) and ov_list:
                        base_list = base.get(src_key) if isinstance(base.get(src_key), list) else []
                        valid_ov = [n for n in ov_list if isinstance(n, str) and safe_icon_name(n)]
                        if valid_ov:
                            merged[src_key] = sorted(set(base_list) | set(valid_ov))
                if isinstance(ov.get("updated_at"), (int, float)):
                    merged["updated_at"] = int(ov["updated_at"])

        sets: dict[str, frozenset] = {}
        compiled: dict[str, Any] = {}
        _INDEX_CACHE[key] = (stamp, merged, sets, compiled)
        return merged, sets, compiled


def _recently_failed(source: str, name: str) -> bool:
    now = time.time()
    with _FAILED_LOCK:
        until = _FAILED.get((source, name))
        if until is None:
            return False
        if until <= now:
            _FAILED.pop((source, name), None)
            return False
        return True


def _mark_failed(source: str, name: str) -> None:
    with _FAILED_LOCK:
        now = time.time()
        # 顺手清理过期项，避免长期运行时无限增长
        if len(_FAILED) > 4096:
            for k in [k for k, v in _FAILED.items() if v <= now]:
                _FAILED.pop(k, None)
        _FAILED[(source, name)] = now + NEGATIVE_CACHE_TTL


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
                 local_dir: Path | None = None,
                 overlay_index_path: Path | None = None):
        self.cache_dir = Path(cache_dir)
        self.index_path = Path(index_path)
        self.overlay_index_path = Path(overlay_index_path) if overlay_index_path else None
        self.proxy_url = (proxy_url or "").strip()
        self.user_agent = user_agent
        #: 用户自己放图标的目录：文件按「图标名.png」放进去即可，无需改名
        self.local_dir = Path(local_dir) if local_dir else None
        self._opener_obj: Any = None

    # ---- 本地目录（用户自行下载的图标） --------------------------------------
    def _local_candidates(self, name: str) -> Iterable[Path]:
        safe = safe_icon_name(name)
        if self.local_dir is not None and safe:
            for prefix in ("", "hd__", "dash__", "selfhst__"):
                yield self.local_dir / f"{prefix}{safe}.png"

    def _read_local_icon(self, name: str) -> tuple[Path, bytes] | None:
        if self.local_dir is not None:
            for candidate in self._local_candidates(name):
                data = read_validated_png(candidate, roots=[self.local_dir])
                if data is not None:
                    return candidate, data
        return None

    def local_path(self, name: str, *, validate: bool = True) -> Path | None:
        """查找本地图标路径；validate=False 仅供展示缓存状态。"""
        if validate:
            local = self._read_local_icon(name)
            return local[0] if local is not None else None
        for candidate in self._local_candidates(name):
            try:
                st = candidate.lstat()
                if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= MAX_ICON_BYTES:
                    return candidate
            except OSError:
                continue
        return None

    def local_names(self) -> list[str]:
        """列出本地自备目录中所有安全可读的非软链常规 PNG 图标名（与单 fd 读取规则一致）。"""
        if self.local_dir is None:
            return []
        try:
            if not self.local_dir.is_dir() or self.local_dir.is_symlink():
                return []
            root = self.local_dir.resolve()
            entries = list(self.local_dir.iterdir())
        except OSError:
            return []
        found: set[str] = set()
        for entry in entries:
            try:
                lst = os.lstat(entry)
                if not stat.S_ISREG(lst.st_mode) or entry.suffix.lower() != ".png":
                    continue
                real = entry.resolve()
                if real.parent != root and root not in real.parents:
                    continue
                size = lst.st_size
                if size <= 0 or size > MAX_ICON_BYTES:
                    continue
                stem = entry.stem
                for pref in ("hd__", "dash__", "selfhst__"):
                    if stem.startswith(pref):
                        stem = stem[len(pref):]
                        break
                safe = safe_icon_name(stem)
                if safe:
                    found.add(safe)
            except OSError:
                continue
        return sorted(found, key=str.lower)

    # ---- 索引 ---------------------------------------------------------------
    def index(self) -> dict[str, Any]:
        # 进程级缓存（见 _index_entry）：只 stat 一次文件，未变化就不重新解析
        return _index_entry(self.index_path, self.overlay_index_path)[0]

    def index_updated_at(self) -> int:
        val = self.index().get("updated_at")
        return int(val) if isinstance(val, (int, float)) else 0

    def has_name(self, source: str, name: str) -> bool:
        """该名字是否确实在该图标源的索引里（只有索引内的名字才允许联网下载）。"""
        if not safe_icon_name(name):
            return False
        if source == "local":
            return self.local_path(name, validate=False) is not None
        index, sets, _ = _index_entry(self.index_path, self.overlay_index_path)
        src = index.get("sources")
        if not isinstance(src, dict) or source not in src:
            return False
        with _INDEX_LOCK:
            known = sets.get(source)
            if known is None:
                data = index.get(source)
                known = sets[source] = frozenset(
                    n for n in data if isinstance(n, str)) if isinstance(data, list) else frozenset()
        return name in known

    def sources(self) -> dict[str, dict[str, str]]:
        src = self.index().get("sources")
        return src if isinstance(src, dict) else {}

    def names(self, source: str = "dash") -> list[str]:
        if source == "local":
            return self.local_names()
        data = self.index().get(source)
        return [n for n in data if isinstance(n, str)] if isinstance(data, list) else []

    def alias_of(self, name: str) -> str:
        aliases = self.index().get("aliases")
        if not isinstance(aliases, dict):
            return ""
        value = aliases.get(name)
        if isinstance(value, str):
            return value
        base = _HD_SUFFIX.sub("", name)
        if base != name:
            value = aliases.get(base)
            if isinstance(value, str):
                return value
        return ""

    def label_of(self, source: str, name: str) -> str:
        alias = self.alias_of(name)
        if not alias:
            return name
        aliases = self.index().get("aliases")
        m = _HD_SUFFIX.search(name)
        if m and (not isinstance(aliases, dict) or name not in aliases):
            return f"{alias} #{m.group(0)[1:]}"
        return alias

    def _compiled_source(self, source: str) -> dict[str, Any]:
        index, _sets, compiled = _index_entry(self.index_path, self.overlay_index_path)
        with _INDEX_LOCK:
            hit = compiled.get(source)
            if hit is not None:
                return hit
        data = index.get(source)
        names = [n for n in data if isinstance(n, str)] if isinstance(data, list) else []
        aliases = index.get("aliases") if isinstance(index.get("aliases"), dict) else {}
        built = _icon_index.build_compiled_source(source, names, aliases)
        with _INDEX_LOCK:
            compiled.setdefault(source, built)
            return compiled[source]

    def _is_cached_fast(self, src: str, name: str, *, has_local: bool, has_cache_dir: bool,
                        known_sources: set[str]) -> bool:
        if src == "local":
            return True
        if has_local and self.local_path(name, validate=False) is not None:
            return True
        if not has_cache_dir:
            return False
        s = src if src in known_sources else "dash"
        return os.path.exists(f"{self.cache_dir}/{s}__{name}.png")

    # ---- 搜索 ---------------------------------------------------------------
    def search(self, query: str = "", source: str = "all",
               page: int = 1, limit: int = 60) -> dict[str, Any]:
        """分页搜索。query 支持中文别名（如「下载」「相册」）。"""
        limit = max(1, min(int(limit or 60), 200))
        page = max(1, int(page or 1))
        q = (query or "").strip()
        q_low = q.lower()
        q_norm = normalize(q)

        matched: list[tuple[str, str, str, bool]] = []
        src_dict = self.sources()
        known_sources = set(src_dict.keys())
        wanted = list(src_dict.keys()) if source in ("", "all") else [source]
        for src in wanted:
            if src == "local":
                for name in self.local_names():
                    label = self.label_of(src, name)
                    if not q or (q_norm and (q_norm in normalize(name) or q_norm in normalize(label))) or q_low in label.lower():
                        matched.append((src, name, label, bool(self.alias_of(name))))
            else:
                matched.extend(_icon_index.query_compiled_rows(self._compiled_source(src), q_low, q_norm))

        total = len(matched)
        start = (page - 1) * limit
        has_local = self.local_dir is not None
        has_cache_dir = self.cache_dir.is_dir()
        items = [{
            "source": src,
            "name": name,
            "label": label,
            "has_alias": has_alias,
            "cached": self._is_cached_fast(src, name, has_local=has_local,
                                           has_cache_dir=has_cache_dir, known_sources=known_sources),
        } for src, name, label, has_alias in matched[start:start + limit]]
        return {
            "items": items,
            "total": total,
            "page": page,
            "pages": max(1, (total + limit - 1) // limit),
            "limit": limit,
        }

    # ---- 在线刷新上游图标索引 ------------------------------------------------
    def _use_secure_index_transport(self) -> bool:
        return type(self)._opener is IconLibrary._opener and "_opener" not in self.__dict__ and self._opener_obj is None

    def _fetch_index_bytes(self, url: str, *, allowed_hosts: set[str]) -> bytes:
        if self._use_secure_index_transport():
            return secure_download.download_image(
                url,
                proxy_url=self.proxy_url,
                timeout=DOWNLOAD_TIMEOUT,
                allowed_hosts=allowed_hosts,
                require_png=False,
                max_bytes=8 * 1024 * 1024,
                user_agent=self.user_agent,
                accept="application/json",
            )
        req = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        })
        with self._opener().open(req, timeout=DOWNLOAD_TIMEOUT) as resp:
            return resp.read(8 * 1024 * 1024)

    def _fetch_selfhst_index_json(self, repo: str, ref: str) -> list[str]:
        """selfhst/icons 文件数超过 jsDelivr tree 上限，优先通过官方 index.json 拉全量（复用安全传输）。"""
        urls = (
            f"https://cdn.jsdelivr.net/gh/{repo}@{ref}/index.json",
            f"https://raw.githubusercontent.com/{repo}/{ref}/index.json",
        )
        allowed = _ALLOWED_ICON_CDN_HOSTS | _ALLOWED_INDEX_API_HOSTS
        for url in urls:
            try:
                raw = self._fetch_index_bytes(url, allowed_hosts=allowed)
                parsed = json.loads(raw.decode("utf-8", "ignore"))
            except (urllib.error.URLError, OSError, ValueError, secure_download.DownloadError):
                continue
            if not isinstance(parsed, list):
                continue
            names: set[str] = set()
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                if str(item.get("PNG") or "").lower() != "yes":
                    continue
                ref_name = safe_icon_name(str(item.get("Reference") or ""))
                if not ref_name:
                    continue
                names.add(ref_name)
                if str(item.get("Light") or "").lower() == "yes":
                    ln = safe_icon_name(f"{ref_name}-light")
                    if ln:
                        names.add(ln)
                if str(item.get("Dark") or "").lower() == "yes":
                    dn = safe_icon_name(f"{ref_name}-dark")
                    if dn:
                        names.add(dn)
            if names:
                return sorted(names)
        return []

    def _fetch_remote_source_names(self, repo: str, ref: str, directory: str) -> list[str]:
        """拉取某源的 PNG 列表：selfhst 优先走 index.json，其余走 GitHub Trees / jsDelivr。"""
        if repo.lower() == "selfhst/icons":
            fast = self._fetch_selfhst_index_json(repo, ref)
            if fast:
                return fast
        prefix = directory.strip("/") + "/" if directory.strip("/") else ""
        candidates = [
            ("jsdelivr", f"https://data.jsdelivr.com/v1/packages/gh/{repo}@{ref}?structure=flat"),
            ("github", f"https://api.github.com/repos/{repo}/git/trees/{ref}?recursive=1"),
        ]
        last_err = ""
        for kind, url in candidates:
            try:
                raw = self._fetch_index_bytes(url, allowed_hosts=_ALLOWED_INDEX_API_HOSTS)
                parsed = json.loads(raw.decode("utf-8", "ignore"))
            except (urllib.error.URLError, OSError, ValueError, secure_download.DownloadError) as exc:
                last_err = f"{kind}: {exc}"
                continue
            names: set[str] = set()
            if kind == "github" and isinstance(parsed, dict):
                tree = parsed.get("tree")
                if not isinstance(tree, list):
                    last_err = f"{kind}: 响应 tree 字段格式异常"
                    continue
                for item in tree:
                    if not isinstance(item, dict) or item.get("type") != "blob":
                        continue
                    p = str(item.get("path") or "").lstrip("/")
                    if not p.startswith(prefix):
                        continue
                    rel = p[len(prefix):]
                    if "/" in rel or not rel.lower().endswith(".png"):
                        continue
                    safe = safe_icon_name(rel[:-4])
                    if safe:
                        names.add(safe)
            elif kind == "jsdelivr" and isinstance(parsed, dict):
                files = parsed.get("files")
                if not isinstance(files, list):
                    last_err = f"{kind}: 响应 files 字段格式异常"
                    continue
                for item in files:
                    if not isinstance(item, dict):
                        continue
                    p = str(item.get("name") or "").lstrip("/")
                    if not p.startswith(prefix):
                        continue
                    rel = p[len(prefix):]
                    if "/" in rel or not rel.lower().endswith(".png"):
                        continue
                    safe = safe_icon_name(rel[:-4])
                    if safe:
                        names.add(safe)
            if names:
                return sorted(names)
            last_err = f"{kind}: 未解析到有效图标列表"
        raise IconLibraryError(last_err or f"无法拉取 {repo} 图标索引")

    def refresh_index(self, target_path: Path | None = None, *,
                      can_write: Callable[[], bool] | None = None) -> dict[str, Any]:
        """在线拉取各图标源最新清单并在锁内重读合并后原子写入覆盖索引，避免并发刷新互相覆盖。"""
        dest = Path(target_path) if target_path is not None else self.overlay_index_path
        if dest is None:
            raise IconLibraryError("未配置索引热更新保存路径")
        sources = self.sources()
        fetched_by_src: dict[str, list[str]] = {}
        errors: dict[str, str] = {}

        for src, cfg in sources.items():
            if can_write is not None and not can_write():
                raise IconLibraryError("索引更新已取消")
            repo = str(cfg.get("repo") or "").strip()
            ref = str(cfg.get("ref") or "main").strip()
            directory = str(cfg.get("dir") or "").strip()
            if not repo:
                continue
            try:
                fetched_by_src[src] = self._fetch_remote_source_names(repo, ref, directory)
            except IconLibraryError as exc:
                errors[src] = str(exc)

        if not fetched_by_src:
            raise IconLibraryError("所有图标源均拉取失败：" + "; ".join(f"{k}: {v}" for k, v in errors.items()))

        with (OPERATIONS if can_write is not None else nullcontext()), _INDEX_LOCK:
            existing_overlay: dict[str, Any] = {}
            try:
                if dest.is_file() and not dest.is_symlink():
                    existing_overlay = _read_index_file(dest)
            except IconLibraryError:
                existing_overlay = {}

            base_index = _read_index_file(self.index_path)
            new_overlay: dict[str, Any] = {
                "version": 2,
                "updated_at": int(time.time()),
            }
            summary: dict[str, Any] = {}
            total_added = 0
            for src in sources:
                base_names = {
                    safe_icon_name(str(n))
                    for n in (base_index.get(src) if isinstance(base_index.get(src), list) else [])
                } - {""}
                disk_overlay_names = {
                    safe_icon_name(str(n))
                    for n in (existing_overlay.get(src) if isinstance(existing_overlay.get(src), list) else [])
                } - {""}
                before_set = base_names | disk_overlay_names
                if src in fetched_by_src:
                    merged_set = before_set | set(fetched_by_src[src])
                    added = len(merged_set) - len(before_set)
                    new_overlay[src] = sorted(merged_set)
                    summary[src] = {"total": len(merged_set), "fetched": len(fetched_by_src[src]), "added": added}
                    total_added += added
                else:
                    if disk_overlay_names:
                        new_overlay[src] = sorted(disk_overlay_names)
                    summary[src] = {"total": len(before_set), "added": 0, "error": errors.get(src, "")}

            payload = json.dumps(new_overlay, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if can_write is not None and not can_write():
                raise IconLibraryError("索引更新已取消")
            atomic_write(dest, payload, mode=0o644)

            self.overlay_index_path = dest
        return {
            "ok": True,
            "updated_at": new_overlay["updated_at"],
            "sources": summary,
            "total_added": total_added,
            "errors": errors,
        }

    # ---- 路径与下载 ---------------------------------------------------------
    def cache_path(self, source: str, name: str) -> Path:
        safe = safe_icon_name(name)
        if not safe:
            raise IconLibraryError(f"非法图标名：{name!r}")
        src = source if source in self.sources() else "dash"
        return self.cache_dir / f"{src}__{safe}.png"

    def url_candidates(self, source: str, name: str) -> list[str]:
        """返回该图标的下载地址候选（直连优先，CDN 兜底）。

        只给索引里确有的名字拼地址：否则匿名请求 /api/docker-icon 就能让 NAS
        对任意名字发起外网请求并把结果落盘。
        """
        safe = safe_icon_name(name)
        if not safe:
            raise IconLibraryError(f"非法图标名：{name!r}")
        if not self.has_name(source, safe):
            raise IconLibraryError(f"图标库中没有该图标：{source}/{safe}")
        cfg = self.sources().get(source) or {}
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
        """复用一个 opener：无代理时强制 IPv4 且禁自动重定向。"""
        if self._opener_obj is None:
            self._opener_obj = http_ipv4.build_opener(
                self.proxy_url, extra_handlers=[http_ipv4.NoRedirectHandler()])
        return self._opener_obj

    def _open(self, url: str):
        req = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent, "Accept": "image/png,image/*"})
        return self._opener().open(req, timeout=DOWNLOAD_TIMEOUT)

    def download(self, source: str, name: str) -> bytes:
        """下载图标原始字节（逐个候选源尝试）。

        失败后进入负缓存：NEGATIVE_CACHE_TTL 内同名图标直接报错，不再联网
        （每个候选 20 秒超时，反复触发会拖住请求线程）。
        """
        urls = self.url_candidates(source, name)
        if _recently_failed(source, name):
            raise IconLibraryError(f"图标 {name} 最近下载失败，请稍后再试")
        use_secure = (
            type(self)._open is _DEFAULT_ICON_OPEN
            and "_open" not in self.__dict__
            and type(self)._opener is IconLibrary._opener
            and "_opener" not in self.__dict__
        )
        last_error = ""
        for url in urls:
            try:
                if use_secure:
                    data = secure_download.download_image(
                        url,
                        proxy_url=self.proxy_url,
                        timeout=DOWNLOAD_TIMEOUT,
                        allowed_hosts=_ALLOWED_ICON_CDN_HOSTS,
                        require_png=True,
                        max_bytes=MAX_ICON_BYTES,
                        user_agent=self.user_agent,
                    )
                else:
                    with self._open(url) as resp:
                        declared = resp.headers.get("Content-Length")
                        if declared and declared.isdigit() and int(declared) > MAX_ICON_BYTES:
                            last_error = f"图标体积超过上限（{declared} 字节）"
                            continue
                        data = resp.read(MAX_ICON_BYTES + 1)
            except (urllib.error.URLError, OSError, ValueError, secure_download.DownloadError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                LOG.debug("图标下载失败 %s：%s", url, exc)
                continue
            if len(data) > MAX_ICON_BYTES:
                last_error = "图标体积超过上限"
                continue
            problem = png_problem(data)
            if problem:
                last_error = f"下载内容不合格：{problem}"
                continue
            return data
        _mark_failed(source, name)
        raise IconLibraryError(f"图标 {name} 下载失败：{last_error or '未知错误'}")

    def read_cached_bytes(
        self,
        source: str,
        name: str,
        *,
        allow_download: bool = True,
    ) -> bytes | None:
        """以单次 fd 打开校验后直接返回 PNG 字节；allow_download=False 时绝不发起外网下载。"""
        if source != "local" and not self.has_name(source, name):
            if allow_download:
                raise IconLibraryError(f"图标库中没有该图标：{source}/{name}")
            return None
        local = self._read_local_icon(name)
        if local is not None:
            return local[1]
        if source == "local":
            if allow_download:
                raise IconLibraryError(f"本地自备目录中没有合格的 PNG 图标：{name}")
            return None
        target = self.cache_path(source, name)
        data = read_validated_png(target, roots=[self.cache_dir])
        if data is not None or not allow_download:
            return data
        return self._download_to_cache(source, name, target)

    def ensure_cached(self, source: str, name: str, *,
                      can_write: Callable[[], bool] | None = None) -> Path:
        """确保图标可用并返回其路径。

        优先级：用户自建的本地目录（原文件名即可）> 已下载的缓存 > 联网下载。
        三者都只认索引里的名字（或 local 源的本地安全文件），且返回前都保证是合格的 PNG。
        """
        if source == "local":
            local = self.local_path(name, validate=True)
            if local is None:
                raise IconLibraryError(f"本地自备目录中没有合格的 PNG 图标：{name}")
            return local
        if not self.has_name(source, name):
            raise IconLibraryError(f"图标库中没有该图标：{source}/{name}")
        local = self.local_path(name)
        if local is not None:
            return local
        target = self.cache_path(source, name)
        try:
            if target.is_file() and not target.is_symlink() and target.stat().st_size > 0:
                if _is_cached_valid_png(target):
                    return target
                if can_write is None:
                    # 缓存目录归本工具所有：坏文件直接删掉重新下载
                    LOG.info("缓存图标损坏，重新下载：%s", target)
                    target.unlink(missing_ok=True)
        except OSError as exc:
            LOG.debug("读取缓存图标失败 %s：%s", target, exc)
        self._download_to_cache(source, name, target, can_write=can_write)
        return target

    def _download_to_cache(self, source: str, name: str, target: Path, *,
                           can_write: Callable[[], bool] | None = None) -> bytes:
        if can_write is not None and not can_write():
            raise IconLibraryError("缓存任务已取消")
        data = self.download(source, name)
        with OPERATIONS if can_write is not None else nullcontext():
            if can_write is not None and not can_write():
                raise IconLibraryError("缓存任务已取消")
            atomic_write(target, data, mode=0o644)
        return data

    # ---- 自动匹配 -----------------------------------------------------------
    def auto_match(self, hints: Iterable[str], *, source: str = "dash"
                   ) -> tuple[str, str] | None:
        """按容器名 / 镜像名猜测图标，返回 (source, name)。"""
        cands = [c for h in hints if h and len(c := normalize(h)) >= 2]
        if not cands:
            return None
        if source == "local":
            comp = _icon_index.build_compiled_source(source, self.local_names(), {})
            return _icon_index.match_compiled(comp, cands, source)
        return _icon_index.match_compiled(self._compiled_source(source), cands, source)

    def recommend(self, hints: Iterable[str], *, source: str = "hd",
                  limit: int = 6) -> list[dict[str, Any]]:
        """按名称/标签返回最多 limit 个最相近的图标，供「推荐匹配」快捷条使用。"""
        limit = max(1, min(int(limit or 6), 20))
        primary: list[str] = []
        tokens: list[str] = []
        fallback_tokens: list[str] = []
        chinese: list[str] = []

        for raw in hints:
            text = str(raw or "").strip()
            if not text:
                continue
            low = text.lower()
            if any(ord(ch) > 127 for ch in text) and len(text) >= 2 and low not in chinese:
                chinese.append(low)
            whole = normalize(text)
            if len(whole) >= 2 and whole not in primary:
                primary.append(whole)
            for part in _HINT_SPLIT.split(text):
                if any(ord(ch) > 127 for ch in part) and len(part) >= 2:
                    pl = part.lower()
                    if pl not in chinese:
                        chinese.append(pl)
                pn = normalize(part)
                if len(pn) < 2:
                    continue
                if pn in _STOP_HINTS:
                    if pn not in fallback_tokens:
                        fallback_tokens.append(pn)
                elif pn not in tokens and pn not in primary:
                    tokens.append(pn)

        if not primary and not tokens and fallback_tokens:
            tokens = fallback_tokens
        if not primary and not tokens and not chinese:
            return []

        all_norms = [(h, 0) for h in primary] + [(h, 1) for h in tokens]
        scored: list[tuple[tuple[int, int, int, int, str], str, str]] = []
        if source == "local":
            cand_iter = [
                (name, normalize(_HD_SUFFIX.sub("", name)), (lbl := self.label_of(source, name)), lbl.lower())
                for name in self.local_names()
            ]
        else:
            cand_iter = _icon_index.recommend_candidates(self._compiled_source(source), all_norms, chinese)

        for name, base_norm, label, label_low in cand_iter:
            best_key: tuple[int, int, int, int, str] | None = None
            for h, is_tok in all_norms:
                key: tuple[int, int, int, int, str] | None = None
                if base_norm and base_norm == h:
                    key = (0, is_tok, -len(h), len(base_norm), name)
                elif len(base_norm) >= 3 and len(h) >= 3 and (base_norm.startswith(h) or h.startswith(base_norm)):
                    key = (1, is_tok, -min(len(base_norm), len(h)), len(base_norm), name)
                elif len(base_norm) >= 4 and len(h) >= 4 and (h in base_norm or base_norm in h):
                    key = (2, is_tok, -min(len(base_norm), len(h)), len(base_norm), name)
                if key is not None and (best_key is None or key < best_key):
                    best_key = key
            for ch_q in chinese:
                if ch_q in label_low:
                    key = (2, 0, -len(ch_q), len(base_norm), name)
                    if best_key is None or key < best_key:
                        best_key = key
            if best_key is not None:
                scored.append((best_key, name, label))

        scored.sort(key=lambda item: item[0])
        has_local = self.local_dir is not None
        has_cache_dir = self.cache_dir.is_dir()
        known_sources = set(self.sources().keys())
        return [{
            "source": source,
            "name": name,
            "label": label,
            "cached": self._is_cached_fast(source, name, has_local=has_local,
                                           has_cache_dir=has_cache_dir, known_sources=known_sources),
        } for _, name, label in scored[:limit]]


_DEFAULT_ICON_OPEN = IconLibrary._open
