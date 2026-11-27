"""飞牛音乐：歌手封面增强（支持本地 artist.jpg 关联导入、国内平台在线搜图与全端同步）。"""

from __future__ import annotations

import base64
from contextlib import closing
from functools import wraps
import glob
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from clients import http_ipv4
from clients import image_format
from clients import secure_download as _secure_download
from core import backup as _backup
from core import env as _env
from core import fs as _fs
from core import log as _log
from core import store as _store
from core.backup import BackupManager
from core.patch import (
    ApplyResult,
    Patch,
    PatchContext,
    PatchMeta,
    PatchStatus,
    register,
)
from patches._music import album_align as _album_align
from patches._music import common as _music_common
from patches._music import diagnostics as _diagnostics
from patches._music import metadata_sync as _metadata_sync
from patches._music import online_search as _online_search
from patches._music.common import setting_enabled as _setting_enabled
from patches._music.online_search import (
    DEFAULT_HEADERS,
    SSL_CONTEXT,
    filter_derived as _filter_derived,
    is_derived_account as _is_derived_account,
    normalize_artist_name as _normalize_artist_name,
    relevance as _relevance,
    search_kugou_artists,
    search_netease_artists,
    search_qq_artists,
)
from .music_lyrics_refresh import LocalLyricsStore, LyricsRefreshError

logger = logging.getLogger("FnTools.MusicArtistEnhancer")
_music_write_lock = threading.RLock()

# 重量级只读扫描（全库 stat + 每请求 8 路 ffprobe）的全局互斥与短时缓存
_heavy_scan_lock = threading.Lock()
_scan_cache_lock = threading.Lock()
_scan_cache: dict[tuple, tuple[float, tuple, int, dict]] = {}
_scan_generation = 0
SCAN_CACHE_TTL = 60.0
SCAN_BUSY_MESSAGE = "已有曲库扫描正在进行，请稍候再试"


def _invalidate_scan_cache() -> None:
    global _scan_generation
    with _scan_cache_lock:
        _scan_generation += 1
        _scan_cache.clear()


def _serialized_music_write(fn):
    """手动、后台刷新和补年份共用写入锁；审计不包含登录凭据或歌词正文。"""
    @wraps(fn)
    def run(self, guids, token):
        with _music_write_lock:
            try:
                result = fn(self, guids, token)
            except Exception as exc:
                _log.audit("music." + fn.__name__, patch="music-metadata-sync",
                           detail=f"requested={len(guids)}, exception={type(exc).__name__}",
                           result="error")
                _log.error(f"{fn.__name__}：刷新异常 {type(exc).__name__}", tag="music")
                raise
            finally:
                _invalidate_scan_cache()
            problems = bool(result.get("error") or result.get("failed") or
                            result.get("lyric_issues") or result.get("missing_names"))
            detail = json.dumps({
                "requested": len(guids), "guids": guids[:20],
                "metadata_refreshed": result.get("metadata_refreshed", result.get("refreshed", 0)),
                "lyrics_updated": result.get("lyrics_updated", 0),
                "failed": result.get("failed", []),
                "lyric_issues": result.get("lyric_issues", []),
                "missing_names": result.get("missing_names", []),
                "lyric_backups": result.get("lyric_backups", []),
                "error": result.get("error", ""),
            }, ensure_ascii=False)
            _log.audit("music." + fn.__name__, patch="music-metadata-sync",
                       detail=detail, result="partial" if problems else "ok")
            _log.info(f"{fn.__name__}：请求 {len(guids)} 首，基本标签 "
                      f"{result.get('metadata_refreshed', result.get('refreshed', 0))} 首，"
                      f"歌词 {result.get('lyrics_updated', 0)} 份，"
                      f"{'存在未完成项' if problems else '完成'}", tag="music")
            return result
    return run


HTML_MARKER_START = "<!-- FnTools:music-enhancer:start -->"
HTML_MARKER_END = "<!-- FnTools:music-enhancer:end -->"


def make_inject_tag(port: int = 18080, https_port: int = 0) -> str:
    """生成注入飞牛音乐 index.html 的加载器标签。"""
    path = "/api/patch-custom/music-artist-enhancer/script.js?t="
    https_port = int(https_port or 0)
    https_src = (f"'https://'+location.hostname+':{https_port}{path}'+Date.now()"
                 if https_port else "''")
    js_code = (
        "!function(){try{"
        "var h=location.protocol==='https:';"
        f"var u=h?{https_src}:'http://'+location.hostname+':{int(port)}{path}'+Date.now();"
        "if(!u){console.warn('[FnTools] 当前通过 HTTPS 访问飞牛音乐，FnTools 面板仅提供 HTTP（端口 "
        f"{int(port)}），浏览器会拦截混合内容：换封面按钮与扫描后补年份在此页面不可用。"
        "请改用 http://<NAS 地址>:5666 访问飞牛音乐。');return;}"
        "var s=document.createElement('script');"
        "s.src=u;"
        "s.defer=true;"
        "s.onerror=function(){console.warn('[FnTools] 无法加载 FnTools 音乐增强脚本（'+u.split('?')[0]+'），"
        "请确认 FnTools 正在运行且该端口可从当前浏览器访问；飞牛音乐本身不受影响。');};"
        "document.head.appendChild(s);"
        "}catch(e){console.error('[FnMusicEnhancer] Loader error:',e);}}();"
    )
    return f"{HTML_MARKER_START}<script>{js_code}</script>{HTML_MARKER_END}"


_owner_for = _fs.owner_for
_apply_owner = _fs.apply_owner


def _ensure_dir_like_parent(directory: Path) -> Path:
    """创建封面子目录；新建的目录继承上级目录属主。"""
    if not directory.is_dir():
        owner = _owner_for(directory)
        directory.mkdir(parents=True, exist_ok=True)
        _apply_owner(directory, owner)
    return directory


def _atomic_write_image(target: Path, data: bytes, mode: int = 0o644) -> None:
    """在目标目录写临时文件后原子替换，不临时放宽现有文件权限，并保留原属主。"""
    tmp_path: Path | None = None
    owner = _owner_for(target)
    try:
        with tempfile.NamedTemporaryFile(prefix=f".{target.name}.fntools-", dir=target.parent,
                                         delete=False) as fp:
            tmp_path = Path(fp.name)
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
        _apply_owner(tmp_path, owner)
        tmp_path.chmod(mode)
        os.replace(tmp_path, target)
        tmp_path = None
        _fs.fsync_dir(target.parent)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


COVER_FILENAMES = ["artist.jpg", "artist.png", "artist.jpeg", "artist.webp", "folder.jpg", "cover.jpg"]
_IMAGE_MAGIC_TYPES = ("image/jpeg", "image/png", "image/webp")


def search_all_sources(keyword: str, platform: str = "all", limit: int = 12,
                       max_results: int = 0) -> list[dict]:
    """聚合多平台搜图结果（经模块级搜索函数引用，保持测试打桩兼容）。"""
    return _online_search.search_all_sources(
        keyword, platform=platform, limit=limit, max_results=max_results,
        searchers={
            "netease": search_netease_artists,
            "qq": search_qq_artists,
            "kugou": search_kugou_artists,
        },
    )


def detect_image_type(data: bytes | None) -> str:
    """按魔数识别 JPEG / PNG / WEBP，返回 MIME；不是这三种返回空串。"""
    return image_format.detect_raster_mime(data)


def _music_image_headers(host: str) -> dict[str, str]:
    headers = dict(DEFAULT_HEADERS)
    if host.endswith("126.net") or host.endswith("163.com"):
        headers["Referer"] = "https://music.163.com/"
    elif host.endswith("gtimg.cn") or host.endswith("qq.com"):
        headers["Referer"] = "https://y.qq.com/"
    elif host.endswith("kugou.com"):
        headers["Referer"] = "http://www.kugou.com/"
    return headers


def download_image(image_url: str, max_size_mb: int = 15) -> tuple[bytes, str]:
    """安全下载在线搜图结果（统一复用 clients.secure_download SSRF 防护链路）。"""
    limit = max(1, int(max_size_mb)) * 1024 * 1024
    try:
        return _secure_download.download_raster_image(
            image_url,
            max_bytes=limit,
            allow_http=True,
            timeout=12.0,
            headers_for_host=_music_image_headers,
        )
    except _secure_download.DownloadError as exc:
        raise ValueError(str(exc)) from exc


def _read_regular_nofollow(file_path: Path | str, max_bytes: int | None = None) -> bytes:
    """只读取非符号链接的普通文件，并避免打开 FIFO 阻塞。"""
    p = Path(file_path)
    lst = os.lstat(p)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise OSError("目标不是普通文件")
    with open(p, "rb", opener=lambda path, flags: os.open(
            path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as fp:
        fst = os.fstat(fp.fileno())
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            raise OSError("读取期间文件发生变化")
        if max_bytes is not None:
            data = fp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("图片文件过大")
            return data
        return fp.read()


def is_valid_image_file(file_path: Path | str | None) -> bool:
    """核验是否为真实有效的图片文件（拒绝符号链接与 FIFO，通过魔数识别 JPEG/PNG/WEBP/GIF）。"""
    if not file_path:
        return False
    try:
        p = Path(file_path)
        lst = os.lstat(p)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or lst.st_size < 24:
            return False
        with open(p, "rb", opener=lambda path, flags: os.open(
                path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as fp:
            fst = os.fstat(fp.fileno())
            if not stat.S_ISREG(fst.st_mode) or fst.st_size < 24:
                return False
            head = fp.read(16)
        return (head.startswith(b"\xff\xd8") or head.startswith(b"\x89PNG")
                or head.startswith(b"RIFF") or head.startswith(b"GIF8"))
    except Exception:
        return False


@register
class MusicArtistEnhancer(Patch):
    """飞牛音乐网页加载器 + 音乐功能的共享服务（内部补丁，面板不直接展示）。"""

    meta = PatchMeta(
        group="music",
        id="music-artist-enhancer",
        name="飞牛音乐网页入口",
        desc="在飞牛音乐网页挂载工具箱脚本，由音乐功能按需启停。",
        version="2.0.0",
        mode="inject",
        risk="low",
        needs_root=True,
        hidden=True,
        default_enabled=False,
    )

    DB_CANDIDATES = (
        "/usr/local/apps/@appdata/trim.music/db/music.db",
        "/var/apps/trim.music/db/music.db",
        "/vol1/@appdata/trim.music/db/music.db",
        "/vol2/@appdata/trim.music/db/music.db",
    )

    MUSIC_API_BASE = _metadata_sync.MUSIC_API_BASE
    MUSIC_API_TIMEOUT = _metadata_sync.MUSIC_API_TIMEOUT
    MUSIC_WEB_HTTP_PORT = _metadata_sync.MUSIC_WEB_HTTP_PORT
    MUSIC_WEB_HTTPS_PORT = _metadata_sync.MUSIC_WEB_HTTPS_PORT
    MUSIC_COVER_PATH = _metadata_sync.MUSIC_COVER_PATH

    _MARKER_BLOCK = re.compile(
        rf"{re.escape(HTML_MARKER_START)}.*?{re.escape(HTML_MARKER_END)}", re.DOTALL
    )
    _SAFE_COVER_GUID = re.compile(r"[A-Za-z0-9_-]{8,128}")

    # ---- 环境探测与网页注入生命周期 -----------------------------------------
    def _scan_media_layout(self) -> dict[str, list[str]]:
        return _diagnostics.scan_media_layout()

    def _probe_path(self, path: str) -> tuple[bool, str]:
        return _diagnostics.probe_path(path)

    def _find_music_db(self, ctx: PatchContext | None = None) -> Path | None:
        override = (ctx.settings if ctx else _store.CONFIG.all()).get("db_path")
        if override:
            p = Path(override)
            try:
                if p.is_file():
                    return p
            except OSError:
                pass
        for c in self.DB_CANDIDATES:
            try:
                if Path(c).is_file():
                    return Path(c)
            except OSError:
                pass
        try:
            volumes = sorted(glob.glob("/vol*/@appdata/trim.music/db/music.db"))
        except OSError:
            volumes = []
        for p in volumes:
            try:
                cand = Path(p)
                if cand.is_file():
                    return cand
            except OSError:
                pass
        return None

    def _find_cover_root(self, ctx: PatchContext | None = None) -> Path | None:
        override = (ctx.settings if ctx else _store.CONFIG.all()).get("cover_root")
        if override:
            p = Path(override)
            if p.is_dir():
                return p
        candidates = []
        candidates.extend(glob.glob("/vol*/@appmeta/trim.music/cover/artist"))
        candidates.extend(glob.glob("/volume*/@appmeta/trim.music/cover/artist"))
        candidates.extend([
            "/usr/local/apps/@appdata/trim.music/cover/artist",
            "/var/apps/trim.music/cover/artist",
        ])
        for c in candidates:
            try:
                p = Path(c)
                if p.is_dir():
                    return p
            except Exception:
                pass
        return None

    def _find_web_html(self, ctx: PatchContext | None = None) -> Path | None:
        override = (ctx.settings if ctx else _store.CONFIG.all()).get("web_html")
        if override:
            p = Path(override)
            if p.is_file():
                return p
        for c in (
            Path("/usr/local/apps/@appcenter/trim.music/static/index.html"),
            Path("/var/apps/trim.music/static/index.html"),
        ):
            try:
                if c.is_file():
                    return c
            except Exception:
                pass
        return None

    @classmethod
    def _has_valid_marker(cls, text: str) -> bool:
        matches = cls._MARKER_BLOCK.findall(text)
        return (len(matches) == 1
                and text.count(HTML_MARKER_START) == 1
                and text.count(HTML_MARKER_END) == 1
                and "<script" in matches[0])

    def _web_injected(self, ctx: PatchContext | None = None) -> tuple[Path | None, bool]:
        web_html = self._find_web_html(ctx)
        if not web_html or not web_html.is_file():
            return web_html, False
        try:
            return web_html, self._has_valid_marker(web_html.read_text(encoding="utf-8"))
        except OSError:
            return web_html, False

    def check(self, ctx: PatchContext) -> PatchStatus:
        db_path = self._find_music_db(ctx)
        if not db_path:
            return PatchStatus(available=False, message="未检测到飞牛音乐数据库（请先安装飞牛音乐）")
        web_html, injected = self._web_injected(ctx)
        if not web_html:
            return PatchStatus(available=False, message="未找到飞牛音乐网页入口文件")
        try:
            enabled = bool(_store.patch_state(self.meta.id).get("enabled", False))
        except Exception:
            enabled = False
        missing = enabled and not injected
        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=None if not enabled else injected,
            message=("网页脚本未挂载，可能被飞牛音乐升级覆盖，将在重新应用时恢复" if missing
                     else "网页脚本已挂载" if injected else "网页脚本未挂载"),
            details={"db_path": str(db_path), "web_html": str(web_html), "is_injected": injected},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        web_html = self._find_web_html(ctx)
        if not web_html or not web_html.is_file():
            return ApplyResult(ok=False, message="未找到飞牛音乐网页入口文件，无法挂载")
        text = web_html.read_text(encoding="utf-8")
        try:
            https_port = int(ctx.settings.get("panel_https_port") or 0)
        except (TypeError, ValueError):
            https_port = 0
        tag = make_inject_tag(int(ctx.settings.get("port") or 18080), https_port)
        if HTML_MARKER_START in text or HTML_MARKER_END in text:
            if not (text.count(HTML_MARKER_START) == 1 and text.count(HTML_MARKER_END) == 1
                    and self._MARKER_BLOCK.search(text)):
                return ApplyResult(ok=False, message="飞牛音乐网页脚本标记残缺或重复，拒绝改动")
            new_text = self._MARKER_BLOCK.sub(lambda _m: tag, text)
            if new_text == text:
                return ApplyResult(ok=True, message="飞牛音乐网页脚本已处于挂载状态")
            action = "已更新飞牛音乐网页脚本"
        elif "</body>" in text:
            new_text = text.replace("</body>", f"{tag}</body>", 1)
            action = "已在飞牛音乐网页端挂载工具箱脚本"
        else:
            return ApplyResult(ok=False, message="飞牛音乐网页结构异常（缺少 </body>），拒绝改动")
        if not ctx.dry_run:
            self._write_web_html(ctx, web_html, new_text)
        return ApplyResult(ok=True, message=action, actions=[action])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        web_html = self._find_web_html(ctx)
        actions = []
        if web_html and web_html.is_file():
            text = web_html.read_text(encoding="utf-8")
            if HTML_MARKER_START in text or HTML_MARKER_END in text:
                clean, count = self._MARKER_BLOCK.subn("", text)
                if count == 0 or HTML_MARKER_START in clean or HTML_MARKER_END in clean:
                    return ApplyResult(ok=False, message="飞牛音乐网页脚本标记残缺，无法安全移除")
                if not ctx.dry_run:
                    _backup.atomic_write(web_html, clean)
                actions.append("已移除飞牛音乐网页脚本")
        return ApplyResult(ok=True, message="飞牛音乐网页脚本已移除", actions=actions)

    @staticmethod
    def _write_web_html(ctx: PatchContext, web_html: Path, text: str) -> None:
        if ctx.backup:
            ctx.write(web_html, text)
        else:
            _backup.atomic_write(web_html, text)

    def residue_free(self, ctx: PatchContext) -> bool | None:
        web_html = self._find_web_html(ctx)
        if not web_html or not web_html.is_file():
            return None
        text = web_html.read_text(encoding="utf-8")
        return HTML_MARKER_START not in text and HTML_MARKER_END not in text

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        _web_html, injected = self._web_injected(ctx)
        return (True, "") if injected else (False, "网页脚本未写入飞牛音乐入口文件")

    # ---- 歌手封面关联、导入与保存 -------------------------------------------
    @staticmethod
    def _connect_ro(db_path: Path, *, timeout: float = 10.0) -> sqlite3.Connection:
        return _music_common.connect_ro(db_path, timeout=timeout)

    def get_artist_stats(self, db_path: Path | None = None) -> dict:
        db = db_path or self._find_music_db()
        if not db or not db.is_file():
            return {"total": 0, "has_cover": 0, "has_local": 0, "pending_import": 0, "missing": 0}
        try:
            with closing(self._connect_ro(db, timeout=5.0)) as conn:
                artists_map = self._collect_artists_with_dirs(conn)
                total = len(artists_map)
                has_cover = sum(1 for a in artists_map.values() if a.get("cover_guid"))
                has_local = sum(1 for a in artists_map.values() if a.get("local_cover"))
                pending_import = sum(
                    1 for a in artists_map.values()
                    if a.get("local_cover") and not a.get("cover_guid")
                )
                return {
                    "total": total, "has_cover": has_cover, "has_local": has_local,
                    "pending_import": pending_import, "missing": total - has_cover,
                }
        except Exception as e:
            logger.warning(f"获取歌手封面统计失败: {e}")
            return {"total": 0, "has_cover": 0, "has_local": 0, "pending_import": 0, "missing": 0}

    @staticmethod
    def _match_artist_dir(name: str, paths: list[str]) -> str:
        key = _normalize_artist_name(name)
        if not key:
            return ""
        seen: set[str] = set()
        for path in paths:
            album_dir = os.path.dirname(path)
            for d in (os.path.dirname(album_dir), album_dir):
                if not d or d in seen:
                    continue
                seen.add(d)
                if _normalize_artist_name(os.path.basename(d)) != key:
                    continue
                try:
                    if os.path.isdir(d):
                        return d
                except OSError:
                    continue
        return ""

    def _collect_artists_with_dirs(self, conn: sqlite3.Connection) -> dict[int, dict]:
        c = conn.cursor()
        artists: dict[int, dict] = {}
        paths_by_artist: dict[int, list[str]] = {}

        def collect(rows) -> None:
            for aid, guid, name, cover_guid, path in rows:
                item = artists.get(aid)
                if item is None:
                    item = artists[aid] = {
                        "id": aid, "guid": guid, "name": name,
                        "cover_guid": cover_guid or "", "db_cover_guid": cover_guid,
                        "sample_path": path or "", "artist_dir": "", "local_cover": "",
                    }
                if path:
                    paths_by_artist.setdefault(aid, []).append(path)

        c.execute("""
            SELECT a.id, a.guid, a.name, a.cover_guid, af.path
            FROM artist a
            JOIN track_artist ta ON a.id = ta.artist_id
            JOIN track t ON ta.track_id = t.id
            JOIN audio_file af ON t.audio_file_id = af.id
            WHERE af.path IS NOT NULL
            ORDER BY a.id, af.id
        """)
        collect(c.fetchall())
        c.execute("""
            SELECT a.id, a.guid, a.name, a.cover_guid, af.path
            FROM artist a
            JOIN album_artist aa ON a.id = aa.artist_id
            JOIN track t ON aa.album_id = t.album_id
            JOIN audio_file af ON t.audio_file_id = af.id
            WHERE af.path IS NOT NULL
            ORDER BY a.id, af.id
        """)
        collect(c.fetchall())

        cover_root = self._find_cover_root()
        for aid, item in artists.items():
            cg = item.get("cover_guid")
            if cg and cover_root:
                target_file = cover_root / cg[:2] / cg
                try:
                    if not is_valid_image_file(target_file):
                        item["cover_guid"] = ""
                except Exception:
                    item["cover_guid"] = ""
            if not (item.get("name") or "").strip():
                continue
            artist_dir = self._match_artist_dir(item["name"], paths_by_artist.get(aid, []))
            item["artist_dir"] = artist_dir
            if not artist_dir:
                continue
            for fn in COVER_FILENAMES:
                p = os.path.join(artist_dir, fn)
                try:
                    if is_valid_image_file(p):
                        item["local_cover"] = p
                        break
                except Exception:
                    pass
        return artists

    def scan_and_import_local_covers(self, force: bool = False, artist_id: int | None = None,
                                     artist_guid: str | None = None) -> dict:
        with _music_write_lock:
            return self._scan_and_import_local_covers_locked(
                force=force, artist_id=artist_id, artist_guid=artist_guid
            )

    def _scan_and_import_local_covers_locked(self, force: bool = False, artist_id: int | None = None,
                                             artist_guid: str | None = None) -> dict:
        db_path = self._find_music_db()
        cover_root = self._find_cover_root()
        if not db_path or not cover_root:
            raise RuntimeError("无法定位飞牛音乐数据库或封面目录")

        with closing(self._connect_ro(db_path, timeout=10.0)) as conn:
            artists_map = self._collect_artists_with_dirs(conn)
        expected_guid = str(artist_guid).strip() if artist_guid is not None and str(artist_guid).strip() else None
        if artist_id is not None:
            if artist_id not in artists_map:
                raise ValueError(f"歌手 ID {artist_id} 不存在")
            if expected_guid is not None and artists_map[artist_id].get("guid") != expected_guid:
                raise ValueError("歌手身份已变化，请刷新列表后重试")
            artists_map = {artist_id: artists_map[artist_id]}

        imported, skipped, up_to_date, pending = [], [], [], []
        for aid, item in artists_map.items():
            local_cover = item.get("local_cover")
            if not local_cover or not is_valid_image_file(local_cover):
                skipped.append(item["name"])
                continue
            existing = item.get("cover_guid") or ""
            if existing and not force:
                stored = cover_root / existing[:2] / existing
                try:
                    if stored.is_file() and os.path.getmtime(stored) >= os.path.getmtime(local_cover):
                        up_to_date.append(item["name"])
                        continue
                except OSError:
                    pass
            try:
                data = _read_regular_nofollow(local_cover, max_bytes=25 * 1024 * 1024)
                if not data or len(data) < 24:
                    continue
                cover_guid = hashlib.md5(
                    f"{item['name']}:{hashlib.md5(data).hexdigest()[:16]}".encode("utf-8")
                ).hexdigest()
                target_dir = _ensure_dir_like_parent(cover_root / cover_guid[:2])
                _atomic_write_image(target_dir / cover_guid, data)
                pending.append({
                    "id": aid, "guid": item.get("guid"), "name": item["name"],
                    "cover_guid": cover_guid, "db_cover_guid": item.get("db_cover_guid"),
                    "file": local_cover,
                })
            except Exception as e:
                logger.warning(f"导入歌手 {item['name']} 本地封面失败: {e}")

        replaced: set[str] = set()
        conflicts: list[dict] = []
        if pending:
            with closing(sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)) as conn:
                for start in range(0, len(pending), 50):
                    batch = pending[start:start + 50]
                    batch_imported, batch_replaced, batch_conflicts = [], set(), []
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        for entry in batch:
                            cur = conn.execute(
                                "UPDATE artist SET cover_guid = ?, updated_at = CURRENT_TIMESTAMP "
                                "WHERE id = ? AND guid IS ? AND cover_guid IS ?",
                                (entry["cover_guid"], entry["id"], entry["guid"], entry["db_cover_guid"]),
                            )
                            if cur.rowcount == 1:
                                old = entry["db_cover_guid"] or ""
                                if old and old != entry["cover_guid"]:
                                    batch_replaced.add(old)
                                batch_imported.append({
                                    "id": entry["id"], "name": entry["name"],
                                    "cover_guid": entry["cover_guid"], "file": entry["file"],
                                })
                            else:
                                logger.warning(
                                    f"批量导入跳过已并发变更或被删除的歌手：{entry['name']} (id={entry['id']})"
                                )
                                batch_replaced.add(entry["cover_guid"])
                                batch_conflicts.append({"id": entry["id"], "name": entry["name"]})
                        conn.execute("COMMIT")
                        imported.extend(batch_imported)
                        replaced.update(batch_replaced)
                        conflicts.extend(batch_conflicts)
                    except sqlite3.Error as e:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        logger.warning(f"批量写入歌手封面失败（{len(batch)} 位）: {e}")
                        replaced.update(e2["cover_guid"] for e2 in batch)
                removed = self._remove_unreferenced_covers(conn, cover_root, replaced)
        else:
            removed = []

        return {
            "total_artists": len(artists_map),
            "imported_count": len(imported),
            "skipped_count": len(skipped),
            "up_to_date_count": len(up_to_date),
            "conflict_count": len(conflicts),
            "force": bool(force),
            "imported": imported,
            "removed_old_covers": len(removed),
        }

    @classmethod
    def _remove_unreferenced_covers(cls, conn: sqlite3.Connection, cover_root: Path,
                                    guids) -> list[str]:
        guids = {g for g in (guids or ()) if g and cls._SAFE_COVER_GUID.fullmatch(str(g))}
        if not guids:
            return []
        removed = []
        for guid in sorted(guids):
            target = cover_root / guid[:2] / guid
            try:
                st = os.lstat(target)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            started_tx = False
            try:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                    started_tx = True
                tables = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                ref_tables = []
                for table in tables:
                    cols = {r[1] for r in conn.execute(
                        f'PRAGMA table_info("{table.replace(chr(34), chr(34) * 2)}")').fetchall()}
                    if "cover_guid" in cols:
                        ref_tables.append(table)
                if "artist" not in ref_tables:
                    return removed
                referenced = any(conn.execute(
                    f'SELECT 1 FROM "{t.replace(chr(34), chr(34) * 2)}" WHERE cover_guid = ? LIMIT 1',
                    (guid,)).fetchone() for t in ref_tables)
                if referenced:
                    continue
                try:
                    st2 = os.lstat(target)
                except OSError:
                    continue
                if not stat.S_ISREG(st2.st_mode):
                    continue
                try:
                    target.unlink()
                    removed.append(guid)
                except OSError as exc:
                    logger.debug(f"删除旧封面 {guid} 失败：{exc}")
            except sqlite3.Error as exc:
                logger.warning(f"无法在写锁下确认旧封面引用，跳过清理：{exc}")
                return removed
            finally:
                if started_tx and conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
        return removed

    def save_artist_cover(
        self,
        artist_id: int | None = None,
        artist_name: str | None = None,
        artist_guid: str | None = None,
        image_bytes: bytes | None = None,
        image_url: str | None = None,
        save_local: bool = True,
    ) -> dict:
        db_path = self._find_music_db()
        cover_root = self._find_cover_root()
        if not db_path or not cover_root:
            raise RuntimeError("无法定位飞牛音乐数据库或封面目录")
        if not image_bytes and not image_url:
            raise ValueError("未提供图片数据或图片链接")
        if image_bytes and not detect_image_type(image_bytes):
            raise ValueError("图片不是 JPEG / PNG / WEBP 格式，已拒绝写入")
        if not artist_id and not artist_name:
            raise ValueError("必须指定歌手 ID 或名称")

        expected_guid = str(artist_guid).strip() if artist_guid is not None and str(artist_guid).strip() else None

        with closing(self._connect_ro(db_path, timeout=10.0)) as pre_conn:
            pre_cur = pre_conn.cursor()
            if artist_id:
                pre_cur.execute("SELECT id, guid, name, cover_guid FROM artist WHERE id = ?", (artist_id,))
            else:
                pre_cur.execute("SELECT id, guid, name, cover_guid FROM artist WHERE name = ? COLLATE NOCASE", (artist_name,))
            pre_row = pre_cur.fetchone()
        if not pre_row:
            raise ValueError("未找到对应歌手条目")
        snap_id, snap_guid, snap_name, snap_cover_guid = pre_row
        if expected_guid is not None and snap_guid != expected_guid:
            raise ValueError("歌手身份已变化，请刷新列表后重试")

        if not image_bytes:
            image_bytes, _ = download_image(image_url)
        if not image_bytes:
            raise ValueError("图片数据为空")
        if not detect_image_type(image_bytes):
            raise ValueError("图片不是 JPEG / PNG / WEBP 格式，已拒绝写入")

        save_local = bool(save_local) and _setting_enabled(
            _store.CONFIG.get("save_local_artist_jpg", True))

        with _backup.OPERATIONS, _music_write_lock, closing(sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)) as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, guid, name, cover_guid FROM artist WHERE id = ?", (snap_id,))
            row = cur.fetchone()
            if not row:
                raise RuntimeError("歌手记录已发生变化或被删除，已取消本次封面写入")
            aid, guid, name, old_cover_guid = row
            if guid != snap_guid or old_cover_guid != snap_cover_guid:
                raise RuntimeError("歌手记录在封面准备期间已发生变化，已取消本次封面写入")

            cover_guid = hashlib.md5(
                f"{name}:{time.time_ns()}:{os.urandom(8).hex()}".encode("utf-8")
            ).hexdigest()
            target_dir = _ensure_dir_like_parent(cover_root / cover_guid[:2])
            target_file = target_dir / cover_guid

            local_target = None
            local_backup = None
            saved_local_path = None
            if save_local:
                artists_map = self._collect_artists_with_dirs(conn)
                art_info = artists_map.get(aid)
                if art_info and art_info.get("artist_dir"):
                    art_dir = Path(art_info["artist_dir"])
                    if art_dir.is_dir():
                        if art_dir.is_symlink():
                            raise ValueError("歌手目录是符号链接，已拒绝写入")
                        local_target = art_dir / "artist.jpg"
                        if local_target.is_symlink():
                            raise ValueError("artist.jpg 是符号链接，已拒绝覆盖")
                        local_backup = BackupManager(self.meta.id, reason=f"在线更换歌手封面：{name}")
                        local_backup.track(local_target)

            try:
                _atomic_write_image(target_file, image_bytes)
                if local_target is not None:
                    try:
                        lst = os.lstat(local_target)
                        if stat.S_ISLNK(lst.st_mode):
                            raise ValueError("artist.jpg 是符号链接，已拒绝覆盖")
                        old_mode = stat.S_IMODE(lst.st_mode)
                    except FileNotFoundError:
                        old_mode = 0o644
                    _atomic_write_image(local_target, image_bytes, old_mode & 0o644)
                    saved_local_path = str(local_target)
                    local_backup.commit()

                conn.execute("BEGIN IMMEDIATE")
                upd = conn.execute(
                    "UPDATE artist SET cover_guid = ?, updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND guid IS ? AND cover_guid IS ?",
                    (cover_guid, aid, guid, old_cover_guid),
                )
                if upd.rowcount != 1:
                    raise RuntimeError("歌手记录已发生变化或被删除，已回滚本次封面写入")
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                if local_backup is not None:
                    try:
                        local_backup.rollback(force=True)
                    except Exception:
                        logger.exception("本地 artist.jpg 写入失败后回滚也失败")
                target_file.unlink(missing_ok=True)
                raise

            removed_old = []
            if old_cover_guid and old_cover_guid != cover_guid:
                removed_old = self._remove_unreferenced_covers(conn, cover_root, {old_cover_guid})

        return {
            "ok": True, "id": aid, "name": name, "cover_guid": cover_guid,
            "saved_local_path": saved_local_path,
            "local_backup_id": local_backup.record.backup_id if local_backup else None,
            "removed_old_cover": bool(removed_old),
        }

    # ---- 专辑艺术家对齐、元数据同步与诊断委托 -------------------------------
    def get_album_artist_stats(self, db_path: Path | None = None) -> dict:
        return _album_align.get_album_artist_stats(db_path or self._find_music_db())

    _db_rows = staticmethod(_album_align.db_rows)
    _insert_db_row = staticmethod(_album_align.insert_db_row)
    _journal = staticmethod(_album_align.record_journal)
    _row_identity = staticmethod(_album_align.row_identity)

    def _require_identity(self, cur: sqlite3.Cursor, table: str, identity: dict) -> None:
        _album_align.require_identity(cur, table, identity)

    def align_album_artists(self) -> dict:
        return _album_align.align_album_artists(self._find_music_db(), _music_write_lock)

    def revert_album_artists(self) -> dict:
        return _album_align.revert_album_artists(self._find_music_db(), _music_write_lock)

    _extract_audio_year = staticmethod(_metadata_sync.extract_audio_year)
    _year_is_missing = staticmethod(_metadata_sync.year_is_missing)
    _same_names = staticmethod(_metadata_sync.same_names)
    _split_names = staticmethod(_metadata_sync.split_names)

    def _read_audio_tags(self, path: str) -> dict[str, Any]:
        return _metadata_sync.read_audio_tags(path, runner=subprocess.run)

    def _read_audio_year(self, path: str) -> str:
        return _metadata_sync.read_audio_year(path, runner=subprocess.run)

    def _local_lyrics_store(self, db_path: Path) -> LocalLyricsStore | None:
        return _metadata_sync.local_lyrics_store(db_path)

    def scan_lyrics_import_candidates(self, cursor: int, limit: int) -> dict:
        db_path = self._find_music_db()
        if not db_path:
            return {"error": "未找到飞牛音乐数据库"}
        return LocalLyricsStore.list_import_candidates(db_path, cursor=cursor, limit=limit)

    def get_track_ingest_watermark(self) -> dict:
        return _metadata_sync.get_track_ingest_watermark(self)

    def scan_missing_years(self, after_id: int | None = None) -> dict:
        return _metadata_sync.scan_missing_years(self, after_id=after_id)

    def scan_metadata_drift(self, full: bool = False, limit: int = 0) -> dict:
        return _metadata_sync.scan_metadata_drift(self, full=full, limit=limit)

    def music_web_info(self) -> dict:
        try:
            panel_port = int(_env.PORT)
        except (TypeError, ValueError, AttributeError):
            panel_port = 18080
        return {
            "http_port": self.MUSIC_WEB_HTTP_PORT,
            "https_port": self.MUSIC_WEB_HTTPS_PORT,
            "panel_port": panel_port,
            "cover_path": self.MUSIC_COVER_PATH,
        }

    def _music_api(self, path: str, token: str, body: dict | None = None) -> tuple[bool, Any]:
        return _metadata_sync.music_api(
            path, token, body, api_base=self.MUSIC_API_BASE, timeout=self.MUSIC_API_TIMEOUT,
        )

    def _name_guid_map(self, table: str) -> dict[str, str]:
        return _metadata_sync.name_guid_map(self._find_music_db(), table)

    @_serialized_music_write
    def refresh_metadata(self, guids: list[str], token: str) -> dict:
        return _metadata_sync.refresh_metadata(self, guids, token)

    @_serialized_music_write
    def refresh_missing_years(self, guids: list[str], token: str) -> dict:
        return _metadata_sync.refresh_missing_years(self, guids, token)

    def diagnose(self, ctx: PatchContext | None = None) -> dict:
        return _diagnostics.diagnose(self, ctx, html_marker_start=HTML_MARKER_START)

    # ---- 重量级扫描互斥缓存 -------------------------------------------------
    @staticmethod
    def _db_stamp(db_path: Path | None) -> tuple:
        if not db_path:
            return ()
        stamp = []
        for suffix in ("", "-wal"):
            try:
                st = os.stat(f"{db_path}{suffix}")
                stamp.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamp.append(None)
        return tuple(stamp)

    def _run_heavy_scan(self, key: tuple | None, scan) -> dict | None:
        if key is not None:
            stamp = self._db_stamp(self._find_music_db())
            now = time.monotonic()
            with _scan_cache_lock:
                hit = _scan_cache.get(key)
                if (hit and now - hit[0] < SCAN_CACHE_TTL and hit[1] == stamp
                        and hit[2] == _scan_generation):
                    return {**hit[3], "cached": True}
                generation = _scan_generation
        if not _heavy_scan_lock.acquire(blocking=False):
            return None
        try:
            result = scan()
        finally:
            _heavy_scan_lock.release()
        if key is not None and isinstance(result, dict) and "error" not in result:
            with _scan_cache_lock:
                if generation == _scan_generation:
                    _scan_cache[key] = (time.monotonic(), stamp, generation, result)
        return result

    # ---- REST API 路由分发 --------------------------------------------------
    def _api_diagnose(self, body: dict) -> tuple[int, Any]:
        try:
            return 200, {"ok": True, "data": self.diagnose(None)}
        except Exception as exc:
            logger.exception("音乐诊断失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_script_js(self, body: dict) -> tuple[int, Any]:
        for p in (
            Path(__file__).resolve().parents[2] / "ui" / "music_enhancer.js",
            Path(__file__).resolve().parents[1] / "ui" / "music_enhancer.js",
            Path("/usr/local/apps/@appcenter/fntools/ui/music_enhancer.js"),
        ):
            if p.is_file():
                return 200, p.read_text(encoding="utf-8")
        return 200, "/* fnmusic enhancer script */"

    def _api_lyrics_import_candidates(self, body: dict) -> tuple[int, Any]:
        cursor, limit = body.get("cursor", 0), body.get("limit", 100)
        if type(cursor) is not int or not 0 <= cursor <= 2**63 - 1:
            return 400, {"error": "cursor 必须是有效的曲目 ID"}
        if type(limit) is not int or not 1 <= limit <= 250:
            return 400, {"error": "limit 必须是 1 到 250 之间的整数"}
        try:
            result = self._run_heavy_scan(None, lambda: self.scan_lyrics_import_candidates(cursor, limit))
        except LyricsRefreshError as exc:
            return 422, {"error": str(exc).removesuffix("，未写入")}
        except (sqlite3.Error, OSError):
            logger.exception("本地歌词待导入检测失败")
            return 503, {"error": "无法读取飞牛音乐数据库，请稍后再试或运行环境体检"}
        if result is None:
            return 409, {"error": SCAN_BUSY_MESSAGE}
        if "error" in result:
            return 503, result
        return 200, {"ok": True, **result}

    def _api_metadata_drift(self, body: dict) -> tuple[int, Any]:
        full = str((body or {}).get("full", "0")).lower() not in ("0", "", "false", "none")
        try:
            limit = int((body or {}).get("limit") or 0)
        except (TypeError, ValueError):
            limit = 0
        try:
            data = self._run_heavy_scan(
                ("metadata-drift", full, limit),
                lambda: self.scan_metadata_drift(full=full, limit=limit))
            if data is None:
                return 200, {"ok": False, "busy": True, "error": SCAN_BUSY_MESSAGE}
            return 200, {"ok": True, "data": data}
        except Exception as exc:
            logger.exception("元数据差异检测失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_missing_years(self, body: dict) -> tuple[int, Any]:
        after_id = (body or {}).get("after_id")
        try:
            after_id = int(after_id) if after_id not in (None, "") else None
        except (TypeError, ValueError):
            return 200, {"ok": False, "error": "after_id 必须是整数"}
        try:
            result = self._run_heavy_scan(
                ("missing-years", after_id), lambda: self.scan_missing_years(after_id))
            if result is None:
                return 200, {"ok": False, "busy": True, "error": SCAN_BUSY_MESSAGE}
            return 200, {"ok": "error" not in result, "data": result,
                         **({"error": result["error"]} if "error" in result else {})}
        except Exception as exc:
            logger.exception("缺失年份扫描失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_ingest_watermark(self, body: dict) -> tuple[int, Any]:
        try:
            result = self.get_track_ingest_watermark()
            return 200, {"ok": "error" not in result, "data": result,
                         **({"error": result["error"]} if "error" in result else {})}
        except Exception as exc:
            logger.exception("入库边界读取失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_refresh_missing_years(self, body: dict) -> tuple[int, Any]:
        guids = list((body or {}).get("guids") or [])
        token = str((body or {}).get("token") or "").strip()
        try:
            result = self.refresh_missing_years(guids, token)
            return 200, {"ok": "error" not in result, "data": result,
                         **({"error": result["error"]} if "error" in result else {})}
        except Exception as exc:
            logger.exception("缺失年份刷新失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_refresh_metadata(self, body: dict) -> tuple[int, Any]:
        guids = list((body or {}).get("guids") or [])
        token = str((body or {}).get("token") or "").strip()
        try:
            res = self.refresh_metadata(guids, token)
            return 200, {"ok": "error" not in res, "data": res,
                         **({"error": res["error"]} if "error" in res else {})}
        except Exception as exc:
            logger.exception("元数据刷新失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_settings(self, body: dict) -> tuple[int, Any]:
        return 200, {"ok": True, "data": {
            "cover_button": bool(_store.patch_state("music-artist-cover").get("enabled")) and _setting_enabled(
                _store.CONFIG.get("inject_web_button", True)),
            "auto_fill_year": bool(_store.patch_state("music-metadata-sync").get("enabled")),
        }}

    def _api_status(self, body: dict) -> tuple[int, Any]:
        db_path = self._find_music_db()
        return 200, {
            "ok": True,
            "stats": self.get_artist_stats(db_path),
            "album_stats": self.get_album_artist_stats(db_path),
            "save_local_artist_jpg": _setting_enabled(_store.CONFIG.get("save_local_artist_jpg", True)),
            "music_web": self.music_web_info(),
        }

    def _api_align_status(self, body: dict) -> tuple[int, Any]:
        return 200, {"ok": True, "data": self.get_album_artist_stats(self._find_music_db())}

    def _api_align_album_artists(self, body: dict) -> tuple[int, Any]:
        try:
            res = self.align_album_artists()
            response = {"ok": bool(res.get("ok")), "data": res}
            if not response["ok"] and res.get("error"):
                response["error"] = str(res["error"])
            return 200, response
        except Exception as e:
            return 500, {"error": str(e)}

    def _api_revert_album_artists(self, body: dict) -> tuple[int, Any]:
        try:
            res = self.revert_album_artists()
            return 200, {"ok": bool(res.get("ok")), "data": res}
        except Exception as e:
            return 500, {"error": str(e)}

    def _api_artists(self, body: dict) -> tuple[int, Any]:
        db_path = self._find_music_db()
        if not db_path:
            return 500, {"error": "未检测到飞牛音乐数据库"}
        with closing(self._connect_ro(db_path, timeout=5.0)) as conn:
            artists_map = self._collect_artists_with_dirs(conn)
            kw = str(body.get("keyword") or body.get("search") or "").strip().lower()
            results = list(artists_map.values())
            if kw:
                results = [a for a in results if kw in a["name"].lower()]
            results.sort(key=lambda x: x["name"].lower())
            return 200, {
                "ok": True, "total": len(results),
                "artists": results, "music_web": self.music_web_info(),
            }

    def _api_search_online(self, body: dict) -> tuple[int, Any]:
        kw = str(body.get("keyword") or "").strip()
        platform = str(body.get("platform") or "all").strip()
        if not kw:
            return 400, {"error": "缺少歌手关键词"}
        results = search_all_sources(kw, platform=platform, limit=12,
                                     max_results=8 if platform == "all" else 0)
        return 200, {"ok": True, "keyword": kw, "total": len(results), "results": results}

    def _api_scan_import_local(self, body: dict) -> tuple[int, Any]:
        try:
            force = bool((body or {}).get("force"))
            raw_artist_id = (body or {}).get("artist_id")
            artist_id = int(raw_artist_id) if raw_artist_id is not None else None
            if artist_id is not None and artist_id <= 0:
                raise ValueError("歌手 ID 必须为正整数")
            res = self.scan_and_import_local_covers(
                force=force, artist_id=artist_id, artist_guid=(body or {}).get("artist_guid")
            )
            return 200, {"ok": True, "data": res}
        except ValueError as e:
            return 400, {"error": str(e)}
        except Exception as e:
            return 500, {"error": str(e)}

    def _api_save_cover(self, body: dict) -> tuple[int, Any]:
        aid = body.get("artist_id")
        aname = body.get("artist_name")
        aguid = body.get("artist_guid")
        image_url = body.get("image_url")
        image_b64 = body.get("image_base64")
        save_local = bool(body.get("save_local", True))

        image_bytes = None
        if image_b64:
            if "," in image_b64:
                image_b64 = image_b64.split(",", 1)[1]
            try:
                image_bytes = base64.b64decode(image_b64, validate=True)
            except Exception:
                return 400, {"error": "Base64 图片数据无效"}
            if not detect_image_type(image_bytes):
                return 400, {"error": "图片不是 JPEG / PNG / WEBP 格式"}
        try:
            res = self.save_artist_cover(
                artist_id=int(aid) if aid else None,
                artist_name=aname, artist_guid=aguid,
                image_bytes=image_bytes, image_url=image_url, save_local=save_local,
            )
            return 200, {"ok": True, "data": res}
        except ValueError as e:
            return 400, {"error": str(e)}
        except Exception as e:
            return 500, {"error": str(e)}

    _ROUTE_TABLE: dict[tuple[str, str], str] = {
        ("GET", "/diagnose"): "_api_diagnose",
        ("GET", "/script.js"): "_api_script_js",
        ("GET", "/fnmusic_enhancer.js"): "_api_script_js",
        ("POST", "/lyrics-import-candidates"): "_api_lyrics_import_candidates",
        ("GET", "/missing-years"): "_api_missing_years",
        ("GET", "/ingest-watermark"): "_api_ingest_watermark",
        ("POST", "/refresh-missing-years"): "_api_refresh_missing_years",
        ("POST", "/refresh-metadata"): "_api_refresh_metadata",
        ("GET", "/settings"): "_api_settings",
        ("GET", "/status"): "_api_status",
        ("GET", "/align-status"): "_api_align_status",
        ("POST", "/align-album-artists"): "_api_align_album_artists",
        ("POST", "/revert-album-artists"): "_api_revert_album_artists",
        ("GET", "/artists"): "_api_artists",
        ("GET", "/search-online"): "_api_search_online",
        ("POST", "/search-online"): "_api_search_online",
        ("POST", "/scan-import-local"): "_api_scan_import_local",
        ("POST", "/save-cover"): "_api_save_cover",
    }

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if method == "GET" and path.startswith("/metadata-drift"):
            return self._api_metadata_drift(body)
        handler_name = self._ROUTE_TABLE.get((method, path))
        if handler_name is None:
            return None
        return getattr(self, handler_name)(body)
