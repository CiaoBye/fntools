"""Docker 图标库：内置索引 + 按需下载 + 本地缓存。"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import struct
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
MAX_ICON_BYTES = 5 * 1024 * 1024
MAX_ICON_DIMENSION = 2048
DOWNLOAD_TIMEOUT = 20.0
NEGATIVE_CACHE_TTL = 600.0
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$")
_NORM = re.compile(r"[^a-z0-9]+")
_HD_SUFFIX = re.compile(r"-\d+$")
_HINT_SPLIT = re.compile(r"[/:\s._-]+")
_STOP_HINTS = frozenset({
    "latest", "beta", "alpha", "stable", "edge", "local", "dev", "main", "master",
    "ghcr", "io", "lscr", "linuxserver", "library", "trim", "app", "apps",
    "server", "container", "v1", "v2", "v3", "v4",
})
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_ALLOWED_ICON_CDN_HOSTS = frozenset({
    "raw.githubusercontent.com", "cdn.jsdelivr.net", "fastly.jsdelivr.net", "gcore.jsdelivr.net",
    "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com",
})
_ALLOWED_INDEX_API_HOSTS = frozenset({"api.github.com", "data.jsdelivr.com"})

_INDEX_CACHE: dict[str, tuple[tuple[Any, ...], dict[str, Any], dict[str, frozenset], dict[str, Any]]] = {}
_INDEX_LOCK = threading.Lock()
_FAILED: dict[tuple[str, str], float] = {}
_FAILED_LOCK = threading.Lock()
_VALID_PNG_CACHE: dict[Path, tuple[int, ...]] = {}
_VALID_PNG_LOCK = threading.Lock()
_MAX_VALID_PNG_CACHE = 8192


def _stat_stamp(st: os.stat_result) -> tuple[int, ...]:
    return (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)


def _is_cached_valid_png(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_ICON_BYTES:
        return False
    stamp = _stat_stamp(st)
    with _VALID_PNG_LOCK:
        if _VALID_PNG_CACHE.get(path) == stamp:
            return True
    if read_validated_png(path) is None:
        return False
    try:
        if _stat_stamp(path.lstat()) != stamp:
            return False
    except OSError:
        return False
    with _VALID_PNG_LOCK:
        if len(_VALID_PNG_CACHE) >= _MAX_VALID_PNG_CACHE:
            _VALID_PNG_CACHE.clear()
        _VALID_PNG_CACHE[path] = stamp
    return True


def normalize(text: str) -> str:
    return _NORM.sub("", (text or "").lower())


def png_problem(data: bytes, *, max_dimension: int = MAX_ICON_DIMENSION) -> str:
    if not isinstance(data, (bytes, bytearray)) or len(data) < 8 or data[:8] != _PNG_MAGIC:
        return "不是 PNG 图片"
    view, pos, first, saw_idat = memoryview(data), 8, True, False
    while True:
        if pos + 12 > len(data):
            return "PNG 文件不完整（缺少 IEND）"
        length = struct.unpack(">I", view[pos:pos + 4])[0]
        ctype = bytes(view[pos + 4:pos + 8])
        end = pos + 12 + length
        if length > 0x7FFFFFFF or end > len(data) or not ctype.isalpha():
            return "PNG 数据块损坏"
        if zlib.crc32(view[pos + 4:pos + 8 + length]) & 0xFFFFFFFF != struct.unpack(">I", view[pos + 8 + length:end])[0]:
            return "PNG 数据块校验失败"
        if first:
            if ctype != b"IHDR" or length != 13:
                return "PNG 缺少 IHDR"
            w, h = struct.unpack(">II", view[pos + 8:pos + 16])
            if not w or not h:
                return "PNG 宽高非法"
            if w > max_dimension or h > max_dimension:
                return f"图片尺寸 {w}x{h} 超过上限 {max_dimension}x{max_dimension}"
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
    return not png_problem(data)


def read_validated_png(path: Path, *, roots: Iterable[Path] | None = None, max_bytes: int = MAX_ICON_BYTES) -> bytes | None:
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
        rp = p.parent.resolve()
    except (OSError, RuntimeError):
        return None
    if not any(rp == rr or rr in rp.parents for rr in resolved_roots):
        return None
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= max_bytes:
            return None
        lst = os.lstat(p)
        if (lst.st_ino, lst.st_dev) != (st.st_ino, st.st_dev):
            return None
        real = p.resolve()
        if not any(real.parent == rr or rr in real.parents for rr in resolved_roots):
            return None
        chunks, total = [], 0
        while chunk := os.read(fd, 65536):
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
    return data if data and is_png(data) else None


def _read_index_file(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IconLibraryError(f"图标索引不可读：{exc}") from exc
    if not isinstance(raw, dict):
        raise IconLibraryError("图标索引格式异常")
    return raw


def _index_entry(path: Path, overlay_path: Path | None = None) -> tuple[dict[str, Any], dict[str, frozenset], dict[str, Any]]:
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
            pass
    key, stamp = f"{path}|{overlay_path or ''}", (st.st_mtime_ns, st.st_size, ov_stamp)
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
                for sk in base_sources:
                    ov_list = ov.get(sk)
                    if isinstance(ov_list, list) and ov_list:
                        base_list = base.get(sk) if isinstance(base.get(sk), list) else []
                        valid_ov = [n for n in ov_list if isinstance(n, str) and safe_icon_name(n)]
                        if valid_ov:
                            merged[sk] = sorted(set(base_list) | set(valid_ov))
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
        if len(_FAILED) > 4096:
            for k in [k for k, v in _FAILED.items() if v <= now]:
                _FAILED.pop(k, None)
        _FAILED[(source, name)] = now + NEGATIVE_CACHE_TTL


def safe_icon_name(name: str) -> str:
    name = (name or "").strip()
    return name if _SAFE_NAME.match(name) and "/" not in name and "\\" not in name and ".." not in name else ""


class IconLibraryError(RuntimeError):
    pass


class IconLibrary:
    def __init__(self, cache_dir: Path, index_path: Path, proxy_url: str = "", user_agent: str = "FnTools/1.0",
                 local_dir: Path | None = None, overlay_index_path: Path | None = None):
        self.cache_dir, self.index_path = Path(cache_dir), Path(index_path)
        self.overlay_index_path = Path(overlay_index_path) if overlay_index_path else None
        self.proxy_url, self.user_agent = (proxy_url or "").strip(), user_agent
        self.local_dir = Path(local_dir) if local_dir else None
        self._opener_obj: Any = None

    def _local_candidates(self, name: str) -> Iterable[Path]:
        if self.local_dir is not None and (safe := safe_icon_name(name)):
            for prefix in ("", "hd__", "dash__", "selfhst__"):
                yield self.local_dir / f"{prefix}{safe}.png"

    def _read_local_icon(self, name: str) -> tuple[Path, bytes] | None:
        if self.local_dir is not None:
            for cand in self._local_candidates(name):
                if (data := read_validated_png(cand, roots=[self.local_dir])) is not None:
                    return cand, data
        return None

    def local_path(self, name: str, *, validate: bool = True) -> Path | None:
        if validate:
            local = self._read_local_icon(name)
            return local[0] if local is not None else None
        for cand in self._local_candidates(name):
            try:
                st = cand.lstat()
                if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= MAX_ICON_BYTES:
                    return cand
            except OSError:
                continue
        return None

    def local_names(self) -> list[str]:
        if self.local_dir is None:
            return []
        try:
            if not self.local_dir.is_dir() or self.local_dir.is_symlink():
                return []
            root, entries = self.local_dir.resolve(), list(self.local_dir.iterdir())
        except OSError:
            return []
        found: set[str] = set()
        for entry in entries:
            try:
                lst = os.lstat(entry)
                if not stat.S_ISREG(lst.st_mode) or entry.suffix.lower() != ".png" or not 0 < lst.st_size <= MAX_ICON_BYTES:
                    continue
                real = entry.resolve()
                if real.parent != root and root not in real.parents:
                    continue
                stem = entry.stem
                for pref in ("hd__", "dash__", "selfhst__"):
                    if stem.startswith(pref):
                        stem = stem[len(pref):]
                        break
                if safe := safe_icon_name(stem):
                    found.add(safe)
            except OSError:
                continue
        return sorted(found, key=str.lower)

    def index(self) -> dict[str, Any]:
        return _index_entry(self.index_path, self.overlay_index_path)[0]

    def index_updated_at(self) -> int:
        val = self.index().get("updated_at")
        return int(val) if isinstance(val, (int, float)) else 0

    def has_name(self, source: str, name: str) -> bool:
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
                known = sets[source] = frozenset(n for n in data if isinstance(n, str)) if isinstance(data, list) else frozenset()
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
        if isinstance(v := aliases.get(name), str):
            return v
        base = _HD_SUFFIX.sub("", name)
        return v if base != name and isinstance(v := aliases.get(base), str) else ""

    def label_of(self, source: str, name: str) -> str:
        alias = self.alias_of(name)
        if not alias:
            return name
        aliases = self.index().get("aliases")
        m = _HD_SUFFIX.search(name)
        return f"{alias} #{m.group(0)[1:]}" if m and (not isinstance(aliases, dict) or name not in aliases) else alias

    def _compiled_source(self, source: str) -> dict[str, Any]:
        index, _sets, compiled = _index_entry(self.index_path, self.overlay_index_path)
        with _INDEX_LOCK:
            if (hit := compiled.get(source)) is not None:
                return hit
        data = index.get(source)
        names = [n for n in data if isinstance(n, str)] if isinstance(data, list) else []
        aliases = index.get("aliases") if isinstance(index.get("aliases"), dict) else {}
        built = _icon_index.build_compiled_source(source, names, aliases)
        with _INDEX_LOCK:
            return compiled.setdefault(source, built)

    def _is_cached_fast(self, src: str, name: str, *, has_local: bool, has_cache_dir: bool, known_sources: set[str]) -> bool:
        if src == "local" or (has_local and self.local_path(name, validate=False) is not None):
            return True
        return has_cache_dir and os.path.exists(f"{self.cache_dir}/{src if src in known_sources else 'dash'}__{name}.png")

    def search(self, query: str = "", source: str = "all", page: int = 1, limit: int = 60) -> dict[str, Any]:
        limit, page = max(1, min(int(limit or 60), 200)), max(1, int(page or 1))
        q = (query or "").strip()
        q_low, q_norm = q.lower(), normalize(q)
        matched: list[tuple[str, str, str, bool]] = []
        src_dict = self.sources()
        known_sources = set(src_dict)
        for src in (list(src_dict) if source in ("", "all") else [source]):
            if src == "local":
                for name in self.local_names():
                    label = self.label_of(src, name)
                    if not q or (q_norm and (q_norm in normalize(name) or q_norm in normalize(label))) or q_low in label.lower():
                        matched.append((src, name, label, bool(self.alias_of(name))))
            else:
                matched.extend(_icon_index.query_compiled_rows(self._compiled_source(src), q_low, q_norm))
        total, start = len(matched), (page - 1) * limit
        has_local, has_cache = self.local_dir is not None, self.cache_dir.is_dir()
        items = [{"source": s, "name": n, "label": lbl, "has_alias": ha,
                  "cached": self._is_cached_fast(s, n, has_local=has_local, has_cache_dir=has_cache, known_sources=known_sources)}
                 for s, n, lbl, ha in matched[start:start + limit]]
        return {"items": items, "total": total, "page": page, "pages": max(1, (total + limit - 1) // limit), "limit": limit}

    def _use_secure_index_transport(self) -> bool:
        return type(self)._opener is IconLibrary._opener and "_opener" not in self.__dict__ and self._opener_obj is None

    def _fetch_index_bytes(self, url: str, *, allowed_hosts: set[str] | frozenset[str]) -> bytes:
        if self._use_secure_index_transport():
            return secure_download.download_image(
                url, proxy_url=self.proxy_url, timeout=DOWNLOAD_TIMEOUT, allowed_hosts=allowed_hosts,
                require_png=False, max_bytes=8 * 1024 * 1024, user_agent=self.user_agent, accept="application/json")
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent, "Accept": "application/json"})
        with self._opener().open(req, timeout=DOWNLOAD_TIMEOUT) as resp:
            return resp.read(8 * 1024 * 1024)

    def _fetch_selfhst_index_json(self, repo: str, ref: str) -> list[str]:
        allowed = _ALLOWED_ICON_CDN_HOSTS | _ALLOWED_INDEX_API_HOSTS
        for url in (f"https://cdn.jsdelivr.net/gh/{repo}@{ref}/index.json", f"https://raw.githubusercontent.com/{repo}/{ref}/index.json"):
            try:
                parsed = json.loads(self._fetch_index_bytes(url, allowed_hosts=allowed).decode("utf-8", "ignore"))
            except (urllib.error.URLError, OSError, ValueError, secure_download.DownloadError):
                continue
            if not isinstance(parsed, list):
                continue
            names: set[str] = set()
            for item in parsed:
                if not isinstance(item, dict) or str(item.get("PNG") or "").lower() != "yes":
                    continue
                if not (rn := safe_icon_name(str(item.get("Reference") or ""))):
                    continue
                names.add(rn)
                for key, suffix in (("Light", "-light"), ("Dark", "-dark")):
                    if str(item.get(key) or "").lower() == "yes" and (sn := safe_icon_name(f"{rn}{suffix}")):
                        names.add(sn)
            if names:
                return sorted(names)
        return []

    def _fetch_remote_source_names(self, repo: str, ref: str, directory: str) -> list[str]:
        if repo.lower() == "selfhst/icons" and (fast := self._fetch_selfhst_index_json(repo, ref)):
            return fast
        prefix = directory.strip("/") + "/" if directory.strip("/") else ""
        last_err = ""
        for kind, url, list_key, path_key in (
            ("jsdelivr", f"https://data.jsdelivr.com/v1/packages/gh/{repo}@{ref}?structure=flat", "files", "name"),
            ("github", f"https://api.github.com/repos/{repo}/git/trees/{ref}?recursive=1", "tree", "path"),
        ):
            try:
                parsed = json.loads(self._fetch_index_bytes(url, allowed_hosts=_ALLOWED_INDEX_API_HOSTS).decode("utf-8", "ignore"))
            except (urllib.error.URLError, OSError, ValueError, secure_download.DownloadError) as exc:
                last_err = f"{kind}: {exc}"
                continue
            rows = parsed.get(list_key) if isinstance(parsed, dict) else None
            if not isinstance(rows, list):
                last_err = f"{kind}: 响应 {list_key} 字段格式异常"
                continue
            names: set[str] = set()
            for item in rows:
                if not isinstance(item, dict) or (kind == "github" and item.get("type") != "blob"):
                    continue
                p = str(item.get(path_key) or "").lstrip("/")
                if p.startswith(prefix):
                    rel = p[len(prefix):]
                    if "/" not in rel and rel.lower().endswith(".png") and (safe := safe_icon_name(rel[:-4])):
                        names.add(safe)
            if names:
                return sorted(names)
            last_err = f"{kind}: 未解析到有效图标列表"
        raise IconLibraryError(last_err or f"无法拉取 {repo} 图标索引")

    def refresh_index(self, target_path: Path | None = None, *, can_write: Callable[[], bool] | None = None) -> dict[str, Any]:
        dest = Path(target_path) if target_path is not None else self.overlay_index_path
        if dest is None:
            raise IconLibraryError("未配置索引热更新保存路径")
        sources, fetched, errors = self.sources(), {}, {}
        for src, cfg in sources.items():
            if can_write is not None and not can_write():
                raise IconLibraryError("索引更新已取消")
            repo = str(cfg.get("repo") or "").strip()
            if not repo:
                continue
            try:
                fetched[src] = self._fetch_remote_source_names(repo, str(cfg.get("ref") or "main").strip(), str(cfg.get("dir") or "").strip())
            except IconLibraryError as exc:
                errors[src] = str(exc)
        if not fetched:
            raise IconLibraryError("所有图标源均拉取失败：" + "; ".join(f"{k}: {v}" for k, v in errors.items()))

        with (OPERATIONS if can_write is not None else nullcontext()), _INDEX_LOCK:
            existing: dict[str, Any] = {}
            try:
                if dest.is_file() and not dest.is_symlink():
                    existing = _read_index_file(dest)
            except IconLibraryError:
                pass
            base_index = _read_index_file(self.index_path)
            new_overlay: dict[str, Any] = {"version": 2, "updated_at": int(time.time())}
            summary, total_added = {}, 0
            for src in sources:
                base_set = {safe_icon_name(str(n)) for n in (base_index.get(src) if isinstance(base_index.get(src), list) else [])} - {""}
                disk_set = {safe_icon_name(str(n)) for n in (existing.get(src) if isinstance(existing.get(src), list) else [])} - {""}
                before = base_set | disk_set
                if src in fetched:
                    merged_set = before | set(fetched[src])
                    added = len(merged_set) - len(before)
                    new_overlay[src] = sorted(merged_set)
                    summary[src] = {"total": len(merged_set), "fetched": len(fetched[src]), "added": added}
                    total_added += added
                else:
                    if disk_set:
                        new_overlay[src] = sorted(disk_set)
                    summary[src] = {"total": len(before), "added": 0, "error": errors.get(src, "")}
            payload = json.dumps(new_overlay, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if can_write is not None and not can_write():
                raise IconLibraryError("索引更新已取消")
            atomic_write(dest, payload, mode=0o644)
            self.overlay_index_path = dest
        return {"ok": True, "updated_at": new_overlay["updated_at"], "sources": summary, "total_added": total_added, "errors": errors}

    def cache_path(self, source: str, name: str) -> Path:
        if not (safe := safe_icon_name(name)):
            raise IconLibraryError(f"非法图标名：{name!r}")
        return self.cache_dir / f"{source if source in self.sources() else 'dash'}__{safe}.png"

    def url_candidates(self, source: str, name: str) -> list[str]:
        if not (safe := safe_icon_name(name)):
            raise IconLibraryError(f"非法图标名：{name!r}")
        if not self.has_name(source, safe):
            raise IconLibraryError(f"图标库中没有该图标：{source}/{safe}")
        cfg = self.sources().get(source) or {}
        repo = str(cfg.get("repo") or "")
        if not repo:
            raise IconLibraryError("图标源未配置")
        ref, directory = str(cfg.get("ref") or "main"), str(cfg.get("dir") or "")
        rel = f"{directory}/{safe}.png" if directory else f"{safe}.png"
        return [f"https://raw.githubusercontent.com/{repo}/{ref}/{rel}", f"https://cdn.jsdelivr.net/gh/{repo}@{ref}/{rel}"]

    def _opener(self):
        if self._opener_obj is None:
            self._opener_obj = http_ipv4.build_opener(self.proxy_url, extra_handlers=[http_ipv4.NoRedirectHandler()])
        return self._opener_obj

    def _open(self, url: str):
        return self._opener().open(urllib.request.Request(url, headers={"User-Agent": self.user_agent, "Accept": "image/png,image/*"}), timeout=DOWNLOAD_TIMEOUT)

    def download(self, source: str, name: str) -> bytes:
        urls = self.url_candidates(source, name)
        if _recently_failed(source, name):
            raise IconLibraryError(f"图标 {name} 最近下载失败，请稍后再试")
        use_secure = (type(self)._open is _DEFAULT_ICON_OPEN and "_open" not in self.__dict__
                      and type(self)._opener is IconLibrary._opener and "_opener" not in self.__dict__)
        last_error = ""
        for url in urls:
            try:
                if use_secure:
                    data = secure_download.download_image(
                        url, proxy_url=self.proxy_url, timeout=DOWNLOAD_TIMEOUT, allowed_hosts=_ALLOWED_ICON_CDN_HOSTS,
                        require_png=True, max_bytes=MAX_ICON_BYTES, user_agent=self.user_agent)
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
            if problem := png_problem(data):
                last_error = f"下载内容不合格：{problem}"
                continue
            return data
        _mark_failed(source, name)
        raise IconLibraryError(f"图标 {name} 下载失败：{last_error or '未知错误'}")

    def read_cached_bytes(self, source: str, name: str, *, allow_download: bool = True) -> bytes | None:
        if source != "local" and not self.has_name(source, name):
            if allow_download:
                raise IconLibraryError(f"图标库中没有该图标：{source}/{name}")
            return None
        if (local := self._read_local_icon(name)) is not None:
            return local[1]
        if source == "local":
            if allow_download:
                raise IconLibraryError(f"本地自备目录中没有合格的 PNG 图标：{name}")
            return None
        target = self.cache_path(source, name)
        data = read_validated_png(target, roots=[self.cache_dir])
        return data if (data is not None or not allow_download) else self._download_to_cache(source, name, target)

    def ensure_cached(self, source: str, name: str, *, can_write: Callable[[], bool] | None = None) -> Path:
        if source == "local":
            if (local := self.local_path(name, validate=True)) is None:
                raise IconLibraryError(f"本地自备目录中没有合格的 PNG 图标：{name}")
            return local
        if not self.has_name(source, name):
            raise IconLibraryError(f"图标库中没有该图标：{source}/{name}")
        if (local := self.local_path(name)) is not None:
            return local
        target = self.cache_path(source, name)
        try:
            if target.is_file() and not target.is_symlink() and target.stat().st_size > 0:
                if _is_cached_valid_png(target):
                    return target
                if can_write is None:
                    LOG.info("缓存图标损坏，重新下载：%s", target)
                    target.unlink(missing_ok=True)
        except OSError as exc:
            LOG.debug("读取缓存图标失败 %s：%s", target, exc)
        self._download_to_cache(source, name, target, can_write=can_write)
        return target

    def _download_to_cache(self, source: str, name: str, target: Path, *, can_write: Callable[[], bool] | None = None) -> bytes:
        if can_write is not None and not can_write():
            raise IconLibraryError("缓存任务已取消")
        data = self.download(source, name)
        with OPERATIONS if can_write is not None else nullcontext():
            if can_write is not None and not can_write():
                raise IconLibraryError("缓存任务已取消")
            atomic_write(target, data, mode=0o644)
        return data

    def auto_match(self, hints: Iterable[str], *, source: str = "dash") -> tuple[str, str] | None:
        cands = [c for h in hints if h and len(c := normalize(h)) >= 2]
        if not cands:
            return None
        comp = _icon_index.build_compiled_source(source, self.local_names(), {}) if source == "local" else self._compiled_source(source)
        return _icon_index.match_compiled(comp, cands, source)

    def recommend(self, hints: Iterable[str], *, source: str = "hd", limit: int = 6) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 6), 20))
        primary, tokens, fallback_tokens, chinese = [], [], [], []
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
                if any(ord(ch) > 127 for ch in part) and len(part) >= 2 and (pl := part.lower()) not in chinese:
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
        cand_iter = ([(n, normalize(_HD_SUFFIX.sub("", n)), (lbl := self.label_of(source, n)), lbl.lower()) for n in self.local_names()]
                     if source == "local" else _icon_index.recommend_candidates(self._compiled_source(source), all_norms, chinese))
        scored = []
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
                if ch_q in label_low and (best_key is None or (k := (2, 0, -len(ch_q), len(base_norm), name)) < best_key):
                    best_key = (2, 0, -len(ch_q), len(base_norm), name)
            if best_key is not None:
                scored.append((best_key, name, label))
        scored.sort(key=lambda item: item[0])
        has_local, has_cache, known = self.local_dir is not None, self.cache_dir.is_dir(), set(self.sources())
        return [{"source": source, "name": n, "label": lbl,
                 "cached": self._is_cached_fast(source, n, has_local=has_local, has_cache_dir=has_cache, known_sources=known)}
                for _, n, lbl in scored[:limit]]


_DEFAULT_ICON_OPEN = IconLibrary._open
