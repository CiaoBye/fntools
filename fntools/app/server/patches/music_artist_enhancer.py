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
from typing import Any, Callable

from clients import http_ipv4, image_format, secure_download as _secure_download
from core import backup as _backup, env as _env, fs as _fs, locking as _locking, log as _log, store as _store
from core.backup import BackupManager
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._music import (
    album_align as _album_align, album_dedup as _album_dedup, common as _music_common, diagnostics as _diagnostics,
    metadata_sync as _metadata_sync, online_search as _online_search,
)
from patches._music.common import setting_enabled as _setting_enabled
from patches._music.online_search import (
    DEFAULT_HEADERS, SSL_CONTEXT, filter_derived as _filter_derived, is_derived_account as _is_derived_account,
    normalize_artist_name as _normalize_artist_name, relevance as _relevance,
    search_kugou_artists, search_netease_artists, search_qq_artists,
)
from .music_lyrics_refresh import LocalLyricsStore, LyricsRefreshError

logger = logging.getLogger("FnTools.MusicArtistEnhancer")
_music_write_lock = _locking.OrderedRLock("music_write", rank=_locking.RANK_MUSIC_WRITE)
_heavy_scan_lock, _scan_cache_lock = threading.Lock(), threading.Lock()
_scan_cache: dict[tuple, tuple[float, tuple, int, dict]] = {}
_scan_generation = 0
SCAN_CACHE_TTL = 60.0
SCAN_BUSY_MESSAGE = "已有曲库扫描正在进行，请稍候再试"
HTML_MARKER_START, HTML_MARKER_END = "<!-- FnTools:music-enhancer:start -->", "<!-- FnTools:music-enhancer:end -->"
_owner_for, _apply_owner = _fs.owner_for, _fs.apply_owner
COVER_FILENAMES = ["artist.jpg", "artist.png", "artist.jpeg", "artist.webp", "folder.jpg", "cover.jpg"]
_IMAGE_MAGIC_TYPES = ("image/jpeg", "image/png", "image/webp")


def _invalidate_scan_cache() -> None:
    global _scan_generation
    with _scan_cache_lock:
        _scan_generation += 1
        _scan_cache.clear()


def _serialized_music_write(fn):
    @wraps(fn)
    def run(self, guids, token, **kwargs):
        with _music_write_lock:
            try:
                result = fn(self, guids, token, **kwargs)
            except Exception as exc:
                _log.audit("music." + fn.__name__, patch="music-metadata-sync",
                           detail=f"requested={len(guids)}, exception={type(exc).__name__}", result="error")
                _log.error(f"{fn.__name__}：刷新异常 {type(exc).__name__}", tag="music")
                raise
            finally:
                _invalidate_scan_cache()
            problems = bool(result.get("error") or result.get("failed") or result.get("lyric_issues") or result.get("missing_names"))
            detail = json.dumps({
                "requested": len(guids), "guids": guids[:20],
                "metadata_refreshed": result.get("metadata_refreshed", result.get("refreshed", 0)),
                "lyrics_updated": result.get("lyrics_updated", 0), "failed": result.get("failed", []),
                "lyric_issues": result.get("lyric_issues", []), "missing_names": result.get("missing_names", []),
                "lyric_backups": result.get("lyric_backups", []), "error": result.get("error", ""),
            }, ensure_ascii=False)
            _log.audit("music." + fn.__name__, patch="music-metadata-sync", detail=detail, result="partial" if problems else "ok")
            _log.info(f"{fn.__name__}：请求 {len(guids)} 首，基本标签 {result.get('metadata_refreshed', result.get('refreshed', 0))} 首，歌词 {result.get('lyrics_updated', 0)} 份，{'存在未完成项' if problems else '完成'}", tag="music")
            return result
    return run


def _is_reg_nofollow(path: Path) -> bool:
    try: return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError: return False


def _unlink_reg_nofollow(path: Path) -> bool:
    if not _is_reg_nofollow(path): return False
    try: path.unlink(); return True
    except OSError: return False


def make_inject_tag(port: int = 18080, https_port: int = 0) -> str:
    path, https_port = "/api/patch-custom/music-artist-enhancer/script.js?t=", int(https_port or 0)
    https_src = f"'https://'+location.hostname+':{https_port}{path}'+Date.now()" if https_port else "''"
    js_code = (
        "!function(){try{var h=location.protocol==='https:';"
        f"var u=h?{https_src}:'http://'+location.hostname+':{int(port)}{path}'+Date.now();"
        f"if(!u){{console.warn('[FnTools] 当前通过 HTTPS 访问飞牛音乐，FnTools 面板仅提供 HTTP（端口 {int(port)}），浏览器会拦截混合内容：换封面按钮与扫描后补年份在此页面不可用。请改用 http://<NAS 地址>:5666 访问飞牛音乐。');return;}}"
        "var s=document.createElement('script');s.src=u;s.defer=true;"
        "s.onerror=function(){console.warn('[FnTools] 无法加载 FnTools 音乐增强脚本（'+u.split('?')[0]+'），请确认 FnTools 正在运行且该端口可从当前浏览器访问；飞牛音乐本身不受影响。');};"
        "document.head.appendChild(s);}catch(e){console.error('[FnMusicEnhancer] Loader error:',e);}}();"
    )
    return f"{HTML_MARKER_START}<script>{js_code}</script>{HTML_MARKER_END}"


def _ensure_dir_like_parent(directory: Path) -> Path:
    if not directory.is_dir():
        owner = _owner_for(directory)
        directory.mkdir(parents=True, exist_ok=True)
        _apply_owner(directory, owner)
    return directory


def _atomic_write_image(target: Path, data: bytes, mode: int = 0o644) -> None:
    tmp_path, owner = None, _owner_for(target)
    try:
        with tempfile.NamedTemporaryFile(prefix=f".{target.name}.fntools-", dir=target.parent, delete=False) as fp:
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


def search_all_sources(keyword: str, platform: str = "all", limit: int = 12, max_results: int = 0) -> list[dict]:
    return _online_search.search_all_sources(
        keyword, platform=platform, limit=limit, max_results=max_results,
        searchers={"netease": search_netease_artists, "qq": search_qq_artists, "kugou": search_kugou_artists},
    )


def detect_image_type(data: bytes | None) -> str:
    return image_format.detect_raster_mime(data)


def _music_image_headers(host: str) -> dict[str, str]:
    headers = dict(DEFAULT_HEADERS)
    if host.endswith(("126.net", "163.com")):
        headers["Referer"] = "https://music.163.com/"
    elif host.endswith(("gtimg.cn", "qq.com")):
        headers["Referer"] = "https://y.qq.com/"
    elif host.endswith("kugou.com"):
        headers["Referer"] = "http://www.kugou.com/"
    return headers


def download_image(image_url: str, max_size_mb: int = 15) -> tuple[bytes, str]:
    try:
        return _secure_download.download_raster_image(
            image_url, max_bytes=max(1, int(max_size_mb)) * 1024 * 1024, allow_http=True, timeout=12.0, headers_for_host=_music_image_headers,
        )
    except _secure_download.DownloadError as exc:
        raise ValueError(str(exc)) from exc


def is_valid_image_file(file_path: Path | str | None) -> bool:
    if not file_path:
        return False
    try:
        p = Path(file_path)
        lst = os.lstat(p)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or lst.st_size < 24:
            return False
        def _open_img(path, flags):
            base = flags | os.O_NOFOLLOW | os.O_NONBLOCK
            try: return os.open(path, base | getattr(os, "O_NOATIME", 0))
            except PermissionError: return os.open(path, base)
        with open(p, "rb", opener=_open_img) as fp:
            fst = os.fstat(fp.fileno())
            if not stat.S_ISREG(fst.st_mode) or fst.st_size < 24:
                return False
            head = fp.read(16)
        return head.startswith((b"\xff\xd8", b"\x89PNG", b"GIF8")) or (head.startswith(b"RIFF") and head[8:12] == b"WEBP")
    except Exception:
        return False


@register
class MusicArtistEnhancer(Patch):
    meta = PatchMeta(group="music", id="music-artist-enhancer", name="飞牛音乐网页入口",
                     desc="在飞牛音乐网页挂载工具箱脚本，由音乐功能按需启停。", version="2.0.0",
                     mode="inject", risk="low", needs_root=True, hidden=True, default_enabled=False)
    DB_CANDIDATES = ("/usr/local/apps/@appdata/trim.music/db/music.db", "/var/apps/trim.music/db/music.db",
                     "/vol1/@appdata/trim.music/db/music.db", "/vol2/@appdata/trim.music/db/music.db")
    MUSIC_API_BASE = _metadata_sync.MUSIC_API_BASE
    MUSIC_API_TIMEOUT = _metadata_sync.MUSIC_API_TIMEOUT
    MUSIC_WEB_HTTP_PORT = _metadata_sync.MUSIC_WEB_HTTP_PORT
    MUSIC_WEB_HTTPS_PORT = _metadata_sync.MUSIC_WEB_HTTPS_PORT
    MUSIC_COVER_PATH = _metadata_sync.MUSIC_COVER_PATH
    _MARKER_BLOCK = re.compile(rf"{re.escape(HTML_MARKER_START)}.*?{re.escape(HTML_MARKER_END)}", re.DOTALL)
    _SAFE_COVER_GUID = re.compile(r"[A-Za-z0-9_-]{8,128}")

    _scan_media_layout = staticmethod(_diagnostics.scan_media_layout)
    _probe_path = staticmethod(_diagnostics.probe_path)
    _connect_ro = staticmethod(_music_common.connect_ro)
    _db_rows = staticmethod(_album_align.db_rows)
    _insert_db_row = staticmethod(_album_align.insert_db_row)
    _journal = staticmethod(_album_align.record_journal)
    _row_identity = staticmethod(_album_align.row_identity)
    _require_identity = staticmethod(_album_align.require_identity)
    _extract_audio_year = staticmethod(_metadata_sync.extract_audio_year)
    _year_is_missing = staticmethod(_metadata_sync.year_is_missing)
    _same_names = staticmethod(_metadata_sync.same_names)
    _split_names = staticmethod(_metadata_sync.split_names)

    @staticmethod
    def _first_existing(candidates, *, is_dir: bool = False) -> Path | None:
        for c in candidates:
            if not c:
                continue
            try:
                p = Path(c)
                if p.is_dir() if is_dir else p.is_file():
                    return p
            except Exception:
                pass
        return None

    def _find_music_db(self, ctx: PatchContext | None = None) -> Path | None:
        cfg = ctx.settings if ctx else _store.CONFIG.all()
        try:
            vols = sorted(glob.glob("/vol*/@appdata/trim.music/db/music.db"))
        except OSError:
            vols = []
        return self._first_existing([cfg.get("db_path"), *self.DB_CANDIDATES, *vols])

    def _find_cover_root(self, ctx: PatchContext | None = None) -> Path | None:
        cfg = ctx.settings if ctx else _store.CONFIG.all()
        return self._first_existing([
            cfg.get("cover_root"), *sorted(glob.glob("/vol*/@appmeta/trim.music/cover/artist")),
            *sorted(glob.glob("/volume*/@appmeta/trim.music/cover/artist")),
            "/usr/local/apps/@appdata/trim.music/cover/artist", "/var/apps/trim.music/cover/artist",
        ], is_dir=True)

    def _all_cover_roots(self, ctx: PatchContext | None = None) -> list[Path]:
        cfg = ctx.settings if ctx else _store.CONFIG.all()
        candidates = [
            self._find_cover_root(ctx), cfg.get("cover_root"),
            *sorted(glob.glob("/vol*/@appmeta/trim.music/cover/artist")),
            *sorted(glob.glob("/volume*/@appmeta/trim.music/cover/artist")),
            "/usr/local/apps/@appdata/trim.music/cover/artist", "/var/apps/trim.music/cover/artist",
        ]
        roots, seen = [], set()
        for cand in candidates:
            if not cand:
                continue
            p, key = Path(cand), os.path.normpath(str(cand))
            if key not in seen and p.is_dir():
                seen.add(key)
                roots.append(p)
        return roots

    @staticmethod
    def _find_existing_cover(cover_roots: list[Path], guid: str) -> Path | None:
        if not guid or len(guid) < 2:
            return None
        for root in cover_roots:
            cand = root / guid[:2] / guid
            try:
                if is_valid_image_file(cand):
                    return cand
            except Exception:
                continue
        return None

    def _find_web_html(self, ctx: PatchContext | None = None) -> Path | None:
        cfg = ctx.settings if ctx else _store.CONFIG.all()
        return self._first_existing([
            cfg.get("web_html"), "/usr/local/apps/@appcenter/trim.music/static/index.html",
            "/var/apps/trim.music/static/index.html",
        ])

    @classmethod
    def _has_valid_marker(cls, text: str) -> bool:
        m = cls._MARKER_BLOCK.findall(text)
        return len(m) == 1 and text.count(HTML_MARKER_START) == 1 and text.count(HTML_MARKER_END) == 1 and "<script" in m[0]

    def _web_injected(self, ctx: PatchContext | None = None) -> tuple[Path | None, bool]:
        web_html = self._find_web_html(ctx)
        if not web_html or not web_html.is_file():
            return web_html, False
        try:
            return web_html, self._has_valid_marker(web_html.read_text(encoding="utf-8"))
        except OSError:
            return web_html, False

    def check(self, ctx: PatchContext) -> PatchStatus:
        if not (db_path := self._find_music_db(ctx)):
            return PatchStatus(available=False, message="未检测到飞牛音乐数据库（请先安装飞牛音乐）")
        web_html, injected = self._web_injected(ctx)
        if not web_html:
            return PatchStatus(available=False, message="未找到飞牛音乐网页入口文件")
        try:
            enabled = bool(_store.patch_state(self.meta.id).get("enabled", False))
        except Exception:
            enabled = False
        msg = ("网页脚本未挂载，可能被飞牛音乐升级覆盖，将在重新应用时恢复" if (enabled and not injected)
               else "网页脚本已挂载" if injected else "网页脚本未挂载")
        return PatchStatus(available=True, enabled=enabled, healthy=None if not enabled else injected, message=msg,
                           details={"db_path": str(db_path), "web_html": str(web_html), "is_injected": injected})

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
            if not (text.count(HTML_MARKER_START) == 1 and text.count(HTML_MARKER_END) == 1 and self._MARKER_BLOCK.search(text)):
                return ApplyResult(ok=False, message="飞牛音乐网页脚本标记残缺或重复，拒绝改动")
            new_text = self._MARKER_BLOCK.sub(lambda _m: tag, text)
            if new_text == text:
                return ApplyResult(ok=True, message="飞牛音乐网页脚本已处于挂载状态")
            action = "已更新飞牛音乐网页脚本"
        elif "</body>" in text:
            new_text, action = text.replace("</body>", f"{tag}</body>", 1), "已在飞牛音乐网页端挂载工具箱脚本"
        else:
            return ApplyResult(ok=False, message="飞牛音乐网页结构异常（缺少 </body>），拒绝改动")
        if not ctx.dry_run:
            self._write_web_html(ctx, web_html, new_text)
        return ApplyResult(ok=True, message=action, actions=[action])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        web_html, actions = self._find_web_html(ctx), []
        if web_html and web_html.is_file() and (HTML_MARKER_START in (text := web_html.read_text(encoding="utf-8")) or HTML_MARKER_END in text):
            clean, count = self._MARKER_BLOCK.subn("", text)
            if count == 0 or HTML_MARKER_START in clean or HTML_MARKER_END in clean:
                return ApplyResult(ok=False, message="飞牛音乐网页脚本标记残缺，无法安全移除")
            if not ctx.dry_run:
                _backup.atomic_write(web_html, clean)
            actions.append("已移除飞牛音乐网页脚本")
        return ApplyResult(ok=True, message="飞牛音乐网页脚本已移除", actions=actions)

    @staticmethod
    def _write_web_html(ctx: PatchContext, web_html: Path, text: str) -> None:
        ctx.write(web_html, text) if ctx.backup else _backup.atomic_write(web_html, text)

    def residue_free(self, ctx: PatchContext) -> bool | None:
        web_html = self._find_web_html(ctx)
        if not web_html or not web_html.is_file():
            return None
        text = web_html.read_text(encoding="utf-8")
        return HTML_MARKER_START not in text and HTML_MARKER_END not in text

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        return (True, "") if self._web_injected(ctx)[1] else (False, "网页脚本未写入飞牛音乐入口文件")

    def get_artist_stats(self, db_path: Path | None = None, *, include_local: bool = True) -> dict:
        empty = {"total": 0, "has_cover": 0, "has_local": 0, "pending_import": 0, "missing": 0}
        if not (db := db_path or self._find_music_db()) or not db.is_file():
            return empty
        try:
            with closing(self._connect_ro(db, timeout=5.0)) as conn:
                vals = list(self._collect_artists_with_dirs(conn, include_local=include_local).values())
            total = len(vals)
            has_cover = sum(1 for a in vals if a.get("cover_guid"))
            has_local = sum(1 for a in vals if a.get("local_cover"))
            return {"total": total, "has_cover": has_cover, "has_local": has_local,
                    "pending_import": sum(1 for a in vals if a.get("local_cover") and not a.get("cover_guid")), "missing": total - has_cover}
        except Exception as e:
            logger.warning(f"获取歌手封面统计失败: {e}")
            return empty

    @staticmethod
    def _match_artist_dir(name: str, paths: list[str]) -> str:
        if not (key := _normalize_artist_name(name)):
            return ""
        seen = set()
        for path in paths:
            album_dir = os.path.dirname(path)
            for d in (os.path.dirname(album_dir), album_dir):
                if not d or d in seen:
                    continue
                seen.add(d)
                if _normalize_artist_name(os.path.basename(d)) == key:
                    try:
                        if os.path.isdir(d):
                            return d
                    except OSError:
                        pass
        return ""

    def _collect_artists_with_dirs(self, conn: sqlite3.Connection, *, include_local: bool = True) -> dict[int, dict]:
        c, artists, paths_by_artist = conn.cursor(), {}, {}
        for sql in (
            "SELECT a.id, a.guid, a.name, a.cover_guid, af.path FROM artist a JOIN track_artist ta ON a.id = ta.artist_id JOIN track t ON ta.track_id = t.id JOIN audio_file af ON t.audio_file_id = af.id WHERE af.path IS NOT NULL ORDER BY a.id, af.id",
            "SELECT a.id, a.guid, a.name, a.cover_guid, af.path FROM artist a JOIN album_artist aa ON a.id = aa.artist_id JOIN track t ON aa.album_id = t.album_id JOIN audio_file af ON t.audio_file_id = af.id WHERE af.path IS NOT NULL ORDER BY a.id, af.id",
        ):
            for aid, guid, name, cover_guid, path in c.execute(sql).fetchall():
                if aid not in artists:
                    artists[aid] = {"id": aid, "guid": guid, "name": name, "cover_guid": cover_guid or "",
                                    "db_cover_guid": cover_guid, "sample_path": path or "", "artist_dir": "", "local_cover": ""}
                if path:
                    paths_by_artist.setdefault(aid, []).append(path)
        cover_roots = self._all_cover_roots()
        for aid, item in artists.items():
            if (cg := item.get("cover_guid")) and cover_roots and not self._find_existing_cover(cover_roots, cg):
                item["cover_guid"] = ""
            if not include_local or not (item.get("name") or "").strip():
                continue
            item["artist_dir"] = artist_dir = self._match_artist_dir(item["name"], paths_by_artist.get(aid, []))
            if artist_dir:
                for fn in COVER_FILENAMES:
                    p = os.path.join(artist_dir, fn)
                    try:
                        if is_valid_image_file(p):
                            item["local_cover"] = p
                            break
                    except Exception:
                        pass
        return artists

    def scan_and_import_local_covers(self, force: bool = False, artist_id: int | None = None, artist_guid: str | None = None) -> dict:
        with _music_write_lock:
            return self._scan_and_import_local_covers_locked(force=force, artist_id=artist_id, artist_guid=artist_guid)

    def _scan_and_import_local_covers_locked(self, force: bool = False, artist_id: int | None = None, artist_guid: str | None = None) -> dict:
        db_path, cover_roots = self._find_music_db(), self._all_cover_roots()
        cover_root = cover_roots[0] if cover_roots else None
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
            if (existing := item.get("cover_guid") or "") and not force:
                try:
                    stored = self._find_existing_cover(cover_roots, existing)
                    if stored is not None and os.path.getmtime(stored) >= os.path.getmtime(local_cover):
                        up_to_date.append(item["name"])
                        continue
                except OSError:
                    pass
            try:
                data = _fs.read_regular_nofollow(Path(local_cover), max_bytes=25 * 1024 * 1024)
                if not data or len(data) < 24:
                    continue
                cover_guid = hashlib.md5(f"{item['name']}:{hashlib.md5(data).hexdigest()[:16]}".encode("utf-8")).hexdigest()
                _atomic_write_image(_ensure_dir_like_parent(cover_root / cover_guid[:2]) / cover_guid, data)
                pending.append({"id": aid, "guid": item.get("guid"), "name": item["name"], "cover_guid": cover_guid,
                                "db_cover_guid": item.get("db_cover_guid"), "file": local_cover})
            except Exception as e:
                logger.warning(f"导入歌手 {item['name']} 本地封面失败: {e}")

        replaced, conflicts, removed = set(), [], []
        if pending:
            with closing(sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)) as conn:
                for start in range(0, len(pending), 50):
                    batch, b_imp, b_rep, b_conf = pending[start:start + 50], [], set(), []
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        for entry in batch:
                            cur = conn.execute("UPDATE artist SET cover_guid = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND guid IS ? AND cover_guid IS ?",
                                               (entry["cover_guid"], entry["id"], entry["guid"], entry["db_cover_guid"]))
                            if cur.rowcount == 1:
                                if (old := entry["db_cover_guid"] or "") and old != entry["cover_guid"]:
                                    b_rep.add(old)
                                b_imp.append({k: entry[k] for k in ("id", "name", "cover_guid", "file")})
                            else:
                                logger.warning(f"批量导入跳过已并发变更或被删除的歌手：{entry['name']} (id={entry['id']})")
                                b_rep.add(entry["cover_guid"])
                                b_conf.append({"id": entry["id"], "name": entry["name"]})
                        conn.execute("COMMIT")
                        imported.extend(b_imp)
                        replaced.update(b_rep)
                        conflicts.extend(b_conf)
                    except sqlite3.Error as e:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        logger.warning(f"批量写入歌手封面失败（{len(batch)} 位）: {e}")
                        replaced.update(e2["cover_guid"] for e2 in batch)
                removed = self._remove_unreferenced_covers(conn, cover_roots, replaced)
        return {"total_artists": len(artists_map), "imported_count": len(imported), "skipped_count": len(skipped),
                "up_to_date_count": len(up_to_date), "conflict_count": len(conflicts), "force": bool(force),
                "imported": imported, "removed_old_covers": len(removed)}

    @classmethod
    def _remove_unreferenced_covers(cls, conn: sqlite3.Connection, cover_root: Path | list[Path], guids) -> list[str]:
        roots = [cover_root] if isinstance(cover_root, Path) else [Path(r) for r in (cover_root or ()) if r]
        guids = {g for g in (guids or ()) if g and cls._SAFE_COVER_GUID.fullmatch(str(g))}
        if not guids or not roots:
            return []
        try:
            ref_tables = [t for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                          if "cover_guid" in {r[1] for r in conn.execute(f'PRAGMA table_info("{t.replace(chr(34), chr(34) * 2)}")').fetchall()}]
        except sqlite3.Error as exc:
            logger.warning(f"无法读取封面引用表结构，跳过清理：{exc}")
            return []
        if "artist" not in ref_tables:
            return []
        removed: list[str] = []
        for guid in sorted(guids):
            targets = [c for root in roots if (c := root / guid[:2] / guid) and _is_reg_nofollow(c)]
            if not targets:
                continue
            started_tx, is_referenced = False, True
            try:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                    started_tx = True
                is_referenced = any(conn.execute(f'SELECT 1 FROM "{t.replace(chr(34), chr(34) * 2)}" WHERE cover_guid = ? LIMIT 1', (guid,)).fetchone() for t in ref_tables)
            except sqlite3.Error as exc:
                logger.warning(f"无法在写锁下确认旧封面引用，跳过清理：{exc}")
                return removed
            finally:
                if started_tx and conn.in_transaction:
                    try: conn.execute("ROLLBACK")
                    except sqlite3.Error: pass
            if not is_referenced and any(_unlink_reg_nofollow(t) for t in targets):
                removed.append(guid)
        return removed

    def save_artist_cover(self, artist_id: int | None = None, artist_name: str | None = None, artist_guid: str | None = None,
                          image_bytes: bytes | None = None, image_url: str | None = None, save_local: bool = True) -> dict:
        db_path, cover_roots = self._find_music_db(), self._all_cover_roots()
        cover_root = cover_roots[0] if cover_roots else None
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
            pre_row = pre_conn.execute(
                "SELECT id, guid, name, cover_guid FROM artist WHERE id = ?" if artist_id
                else "SELECT id, guid, name, cover_guid FROM artist WHERE name = ? COLLATE NOCASE",
                (artist_id if artist_id else artist_name,),
            ).fetchone()
        if not pre_row:
            raise ValueError("未找到对应歌手条目")
        snap_id, snap_guid, _snap_name, snap_cover_guid = pre_row
        if expected_guid is not None and snap_guid != expected_guid:
            raise ValueError("歌手身份已变化，请刷新列表后重试")
        if not image_bytes:
            image_bytes, _ = download_image(image_url)
        if not image_bytes:
            raise ValueError("图片数据为空")
        if not detect_image_type(image_bytes):
            raise ValueError("图片不是 JPEG / PNG / WEBP 格式，已拒绝写入")
        save_local = bool(save_local) and _setting_enabled(_store.CONFIG.get("save_local_artist_jpg", True))

        with _backup.OPERATIONS, _music_write_lock, closing(sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)) as conn:
            row = conn.execute("SELECT id, guid, name, cover_guid FROM artist WHERE id = ?", (snap_id,)).fetchone()
            if not row:
                raise RuntimeError("歌手记录已发生变化或被删除，已取消本次封面写入")
            aid, guid, name, old_cover_guid = row
            if guid != snap_guid or old_cover_guid != snap_cover_guid:
                raise RuntimeError("歌手记录在封面准备期间已发生变化，已取消本次封面写入")
            cover_guid = hashlib.md5(f"{name}:{time.time_ns()}:{os.urandom(8).hex()}".encode("utf-8")).hexdigest()
            target_file = _ensure_dir_like_parent(cover_root / cover_guid[:2]) / cover_guid
            local_target = local_backup = saved_local_path = None
            if save_local and (art_info := self._collect_artists_with_dirs(conn).get(aid)) and art_info.get("artist_dir"):
                if (art_dir := Path(art_info["artist_dir"])).is_dir():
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
                if conn.execute("UPDATE artist SET cover_guid = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND guid IS ? AND cover_guid IS ?",
                                (cover_guid, aid, guid, old_cover_guid)).rowcount != 1:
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
            removed_old = self._remove_unreferenced_covers(conn, cover_roots, {old_cover_guid}) if (old_cover_guid and old_cover_guid != cover_guid) else []
        return {"ok": True, "id": aid, "name": name, "cover_guid": cover_guid, "saved_local_path": saved_local_path,
                "local_backup_id": local_backup.record.backup_id if local_backup else None, "removed_old_cover": bool(removed_old)}

    def get_album_artist_stats(self, db_path: Path | None = None) -> dict: return _album_align.get_album_artist_stats(db_path or self._find_music_db())
    def align_album_artists(self, *, can_write: Any = None) -> dict: return _album_align.align_album_artists(self._find_music_db(), _music_write_lock, can_write=can_write)
    def revert_album_artists(self, *, force: bool = False) -> dict: return _album_align.revert_album_artists(self._find_music_db(), _music_write_lock, force=force)
    def plan_album_maintenance(self, *, include_backfill: bool = True) -> dict: return _album_dedup.plan_album_maintenance(self._find_music_db(), include_backfill=include_backfill)
    def apply_album_maintenance(self, **kw) -> dict: return _album_dedup.apply_album_maintenance(self._find_music_db(), _music_write_lock, service=self, **kw)

    def _read_audio_tags(self, path: str) -> dict[str, Any]:
        return _metadata_sync.read_audio_tags(path, runner=subprocess.run)

    def _read_audio_year(self, path: str) -> str:
        return _metadata_sync.read_audio_year(path, runner=subprocess.run)

    def _local_lyrics_store(self, db_path: Path) -> LocalLyricsStore | None:
        return _metadata_sync.local_lyrics_store(db_path)

    def scan_lyrics_import_candidates(self, cursor: int, limit: int) -> dict:
        if not (db_path := self._find_music_db()):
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
        return {"http_port": self.MUSIC_WEB_HTTP_PORT, "https_port": self.MUSIC_WEB_HTTPS_PORT,
                "panel_port": panel_port, "cover_path": self.MUSIC_COVER_PATH}

    def _music_api(self, path: str, token: str, body: dict | None = None) -> tuple[bool, Any]:
        return _metadata_sync.music_api(path, token, body, api_base=self.MUSIC_API_BASE, timeout=self.MUSIC_API_TIMEOUT)

    def _name_guid_map(self, table: str) -> dict[str, str]:
        return _metadata_sync.name_guid_map(self._find_music_db(), table)

    @_serialized_music_write
    def refresh_metadata(self, guids: list[str], token: str, *, can_write: Callable[[], bool] | None = None) -> dict:
        return _metadata_sync.refresh_metadata(self, guids, token, can_write=can_write)

    @_serialized_music_write
    def refresh_missing_years(self, guids: list[str], token: str) -> dict:
        return _metadata_sync.refresh_missing_years(self, guids, token)

    def diagnose(self, ctx: PatchContext | None = None) -> dict:
        return _diagnostics.diagnose(self, ctx, html_marker_start=HTML_MARKER_START)

    @staticmethod
    def _db_stamp(db_path: Path | None) -> tuple:
        if not db_path:
            return ()
        stamp = []
        for s in ("", "-wal"):
            try:
                st = os.stat(f"{db_path}{s}")
                stamp.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamp.append(None)
        return tuple(stamp)

    def _run_heavy_scan(self, key: tuple | None, scan) -> dict | None:
        if key is not None:
            stamp, now = self._db_stamp(self._find_music_db()), time.monotonic()
            with _scan_cache_lock:
                hit = _scan_cache.get(key)
                if hit and now - hit[0] < SCAN_CACHE_TTL and hit[1] == stamp and hit[2] == _scan_generation:
                    return {**hit[3], "cached": True}
                gen = _scan_generation
        if not _heavy_scan_lock.acquire(blocking=False):
            return None
        try:
            result = scan()
        finally:
            _heavy_scan_lock.release()
        if key is not None and isinstance(result, dict) and "error" not in result:
            with _scan_cache_lock:
                if gen == _scan_generation:
                    now_ts = time.monotonic()
                    for k in [k for k, v in _scan_cache.items() if now_ts - v[0] >= SCAN_CACHE_TTL or v[2] != _scan_generation]:
                        _scan_cache.pop(k, None)
                    while len(_scan_cache) >= 16:
                        _scan_cache.pop(min(_scan_cache, key=lambda k: _scan_cache[k][0]), None)
                    _scan_cache[key] = (now_ts, stamp, gen, result)
        return result

    def _api_diagnose(self, body: dict) -> tuple[int, Any]:
        try:
            return 200, {"ok": True, "data": self.diagnose(None)}
        except Exception as exc:
            logger.exception("音乐诊断失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_script_js(self, body: dict) -> tuple[int, Any]:
        for p in (Path(__file__).resolve().parents[2] / "ui" / "music_enhancer.js",
                  Path(__file__).resolve().parents[1] / "ui" / "music_enhancer.js",
                  Path("/usr/local/apps/@appcenter/fntools/ui/music_enhancer.js")):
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
        return (503, result) if "error" in result else (200, {"ok": True, **result})

    def _api_metadata_drift(self, body: dict) -> tuple[int, Any]:
        full = str((body or {}).get("full", "0")).lower() not in ("0", "", "false", "none")
        raw_limit = (body or {}).get("limit")
        if isinstance(raw_limit, bool):
            return 400, {"error": "limit 必须是整数"}
        try:
            limit = int(raw_limit or 0)
        except (TypeError, ValueError):
            limit = 0
        try:
            data = self._run_heavy_scan(("metadata-drift", full, limit), lambda: self.scan_metadata_drift(full=full, limit=limit))
            return (200, {"ok": False, "busy": True, "error": SCAN_BUSY_MESSAGE}) if data is None else (200, {"ok": True, "data": data})
        except Exception as exc:
            logger.exception("元数据差异检测失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_missing_years(self, body: dict) -> tuple[int, Any]:
        after_id = (body or {}).get("after_id")
        if isinstance(after_id, bool):
            return 400, {"error": "after_id 必须是整数"}
        try:
            after_id = int(after_id) if after_id not in (None, "") else None
        except (TypeError, ValueError):
            return 200, {"ok": False, "error": "after_id 必须是整数"}
        try:
            res = self._run_heavy_scan(("missing-years", after_id), lambda: self.scan_missing_years(after_id))
            if res is None:
                return 200, {"ok": False, "busy": True, "error": SCAN_BUSY_MESSAGE}
            return 200, {"ok": "error" not in res, "data": res, **({"error": res["error"]} if "error" in res else {})}
        except Exception as exc:
            logger.exception("缺失年份扫描失败")
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_wrap(self, fn, err_label: str) -> tuple[int, Any]:
        try:
            res = fn()
            return 200, {"ok": "error" not in res, "data": res, **({"error": res["error"]} if "error" in res else {})}
        except Exception as exc:
            logger.exception(err_label)
            return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _api_ingest_watermark(self, body: dict) -> tuple[int, Any]:
        return self._api_wrap(self.get_track_ingest_watermark, "入库边界读取失败")

    @staticmethod
    def _parse_guid_list(body: dict) -> tuple[list[str] | None, str]:
        raw = (body or {}).get("guids")
        if not isinstance(raw, list):
            return None, "guids 必须是非空字符串数组"
        if len(raw) > 2000:
            return None, "单次最多刷新 2000 个曲目"
        out = [item.strip() for item in raw if isinstance(item, str) and item.strip()]
        if len(out) != len(raw):
            return None, "guids 数组元素必须是非空字符串"
        return (out, "") if out else (None, "未指定要刷新的曲目")

    def _api_refresh_missing_years(self, body: dict) -> tuple[int, Any]:
        guids, err = self._parse_guid_list(body)
        if err:
            return 200, {"ok": False, "error": err}
        return self._api_wrap(lambda: self.refresh_missing_years(guids, str((body or {}).get("token") or "").strip()), "缺失年份刷新失败")

    def _api_refresh_metadata(self, body: dict) -> tuple[int, Any]:
        guids, err = self._parse_guid_list(body)
        if err:
            return 200, {"ok": False, "error": err}
        return self._api_wrap(lambda: self.refresh_metadata(guids, str((body or {}).get("token") or "").strip()), "元数据刷新失败")

    def _api_settings(self, body: dict) -> tuple[int, Any]:
        return 200, {"ok": True, "data": {
            "cover_button": bool(_store.patch_state("music-artist-cover").get("enabled")) and _setting_enabled(_store.CONFIG.get("inject_web_button", True)),
            "auto_fill_year": bool(_store.patch_state("music-metadata-sync").get("enabled")),
            "artist_align": bool(_store.patch_state("music-artist-align").get("enabled")),
        }}

    def _api_status(self, body: dict) -> tuple[int, Any]:
        db_path = self._find_music_db()
        return 200, {"ok": True, "stats": self.get_artist_stats(db_path), "album_stats": self.get_album_artist_stats(db_path),
                     "save_local_artist_jpg": _setting_enabled(_store.CONFIG.get("save_local_artist_jpg", True)), "music_web": self.music_web_info()}

    def _api_align_status(self, body: dict) -> tuple[int, Any]:
        return 200, {"ok": True, "data": self.get_album_artist_stats(self._find_music_db())}

    def _api_align_album_artists(self, body: dict) -> tuple[int, Any]:
        try:
            res = self.align_album_artists()
            resp = {"ok": bool(res.get("ok")), "data": res}
            if not resp["ok"] and res.get("error"):
                resp["error"] = str(res["error"])
            return 200, resp
        except Exception as e:
            return 500, {"error": str(e)}

    def _api_revert_album_artists(self, body: dict) -> tuple[int, Any]:
        try:
            res = self.revert_album_artists(force=bool((body or {}).get("force")))
            return 200, {"ok": bool(res.get("ok")), "data": res}
        except Exception as e:
            return 500, {"error": str(e)}

    def _api_artists(self, body: dict) -> tuple[int, Any]:
        if not (db_path := self._find_music_db()):
            return 500, {"error": "未检测到飞牛音乐数据库"}
        with closing(self._connect_ro(db_path, timeout=5.0)) as conn:
            results = list(self._collect_artists_with_dirs(conn).values())
        if kw := str(body.get("keyword") or body.get("search") or "").strip().lower():
            results = [a for a in results if kw in a["name"].lower()]
        results.sort(key=lambda x: x["name"].lower())
        return 200, {"ok": True, "total": len(results), "artists": results, "music_web": self.music_web_info()}

    def _api_search_online(self, body: dict) -> tuple[int, Any]:
        kw, platform = str(body.get("keyword") or "").strip(), str(body.get("platform") or "all").strip()
        if not kw:
            return 400, {"error": "缺少歌手关键词"}
        results = search_all_sources(kw, platform=platform, limit=12, max_results=8 if platform == "all" else 0)
        return 200, {"ok": True, "keyword": kw, "total": len(results), "results": results}

    def _api_scan_import_local(self, body: dict) -> tuple[int, Any]:
        try:
            raw_aid = (body or {}).get("artist_id")
            if isinstance(raw_aid, bool):
                raise ValueError("歌手 ID 必须为正整数")
            artist_id = int(raw_aid) if raw_aid is not None else None
            if artist_id is not None and artist_id <= 0:
                raise ValueError("歌手 ID 必须为正整数")
            return 200, {"ok": True, "data": self.scan_and_import_local_covers(
                force=bool((body or {}).get("force")), artist_id=artist_id, artist_guid=(body or {}).get("artist_guid"))}
        except ValueError as e:
            return 400, {"error": str(e)}
        except Exception as e:
            return 500, {"error": str(e)}

    def _api_save_cover(self, body: dict) -> tuple[int, Any]:
        aid = body.get("artist_id")
        if isinstance(aid, bool):
            return 400, {"error": "歌手 ID 必须为正整数"}
        image_bytes = None
        if image_b64 := body.get("image_base64"):
            if "," in image_b64:
                image_b64 = image_b64.split(",", 1)[1]
            try:
                image_bytes = base64.b64decode(image_b64, validate=True)
            except Exception:
                return 400, {"error": "Base64 图片数据无效"}
            if not detect_image_type(image_bytes):
                return 400, {"error": "图片不是 JPEG / PNG / WEBP 格式"}
        try:
            return 200, {"ok": True, "data": self.save_artist_cover(
                artist_id=int(aid) if aid else None, artist_name=body.get("artist_name"), artist_guid=body.get("artist_guid"),
                image_bytes=image_bytes, image_url=body.get("image_url"), save_local=bool(body.get("save_local", True)))}
        except ValueError as e:
            return 400, {"error": str(e)}
        except Exception as e:
            return 500, {"error": str(e)}

    _ROUTE_TABLE: dict[tuple[str, str], str] = {
        ("GET", "/diagnose"): "_api_diagnose", ("GET", "/script.js"): "_api_script_js",
        ("GET", "/fnmusic_enhancer.js"): "_api_script_js", ("POST", "/lyrics-import-candidates"): "_api_lyrics_import_candidates",
        ("GET", "/missing-years"): "_api_missing_years", ("GET", "/ingest-watermark"): "_api_ingest_watermark",
        ("POST", "/refresh-missing-years"): "_api_refresh_missing_years", ("POST", "/refresh-metadata"): "_api_refresh_metadata",
        ("GET", "/settings"): "_api_settings", ("GET", "/status"): "_api_status", ("GET", "/align-status"): "_api_align_status",
        ("POST", "/align-album-artists"): "_api_align_album_artists", ("POST", "/revert-album-artists"): "_api_revert_album_artists",
        ("GET", "/artists"): "_api_artists", ("GET", "/search-online"): "_api_search_online",
        ("POST", "/search-online"): "_api_search_online", ("POST", "/scan-import-local"): "_api_scan_import_local",
        ("POST", "/save-cover"): "_api_save_cover",
    }

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if method == "GET" and path.startswith("/metadata-drift"):
            return self._api_metadata_drift(body)
        if handler_name := self._ROUTE_TABLE.get((method, path)):
            return getattr(self, handler_name)(body)
        return None
