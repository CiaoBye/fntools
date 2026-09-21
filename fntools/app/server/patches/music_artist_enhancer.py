"""飞牛音乐：歌手封面增强（支持本地 artist.jpg 关联导入、国内平台在线搜图与全端同步）。"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from core import store as _store
from core.patch import (
    ApplyResult,
    Patch,
    PatchContext,
    PatchMeta,
    PatchStatus,
    register,
)

logger = logging.getLogger("FnTools.MusicArtistEnhancer")

HTML_MARKER_START = "<!-- FnTools:music-enhancer:start -->"
HTML_MARKER_END = "<!-- FnTools:music-enhancer:end -->"


def make_inject_tag(port: int = 18080) -> str:
    js_code = (
        "!function(){try{"
        "var s=document.createElement('script');"
        f"s.src=location.protocol+'//'+location.hostname+':{port}/api/patch-custom/music-artist-enhancer/script.js?t='+Date.now();"
        "s.defer=true;"
        "document.head.appendChild(s);"
        "}catch(e){console.error('[FnMusicEnhancer] Loader error:',e);}}();"
    )
    return f"{HTML_MARKER_START}<script>{js_code}</script>{HTML_MARKER_END}"


SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML,"
        " like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

COVER_FILENAMES = ["artist.jpg", "artist.png", "artist.jpeg", "artist.webp", "folder.jpg", "cover.jpg"]


# ---------------------------------------------------------------------------
# 多源在线歌手检索（网易云 / QQ音乐 / 酷狗）
# ---------------------------------------------------------------------------

def search_kugou_artists(keyword: str, limit: int = 8) -> list[dict]:
    results = []
    try:
        url = f"http://mobilecdn.kugou.com/api/v3/search/singer?keyword={urllib.parse.quote(keyword)}&page=1&pagesize={limit}"
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
        with urllib.request.urlopen(req, timeout=6, context=SSL_CONTEXT) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            info_list = data.get("data", {}).get("info", [])
            for item in info_list:
                img = item.get("imgurl", "").replace("{size}", "480")
                if not img:
                    continue
                results.append({
                    "platform": "kugou",
                    "platform_name": "酷狗音乐",
                    "artist_id": str(item.get("singerid", "")),
                    "name": item.get("singername", ""),
                    "avatar_url": img,
                    "album_count": item.get("albumcount", 0),
                    "song_count": item.get("songcount", 0),
                    "desc": f"专辑: {item.get('albumcount', 0)} | 单曲: {item.get('songcount', 0)}",
                })
    except Exception as e:
        logger.debug(f"酷狗音乐搜图失败: {e}")
    return results


def search_netease_artists(keyword: str, limit: int = 8) -> list[dict]:
    results = []
    try:
        url = "https://music.163.com/api/cloudsearch/pc"
        data = urllib.parse.urlencode({
            "s": keyword,
            "type": "100",
            "offset": 0,
            "limit": limit,
        }).encode("utf-8")
        headers = dict(DEFAULT_HEADERS)
        headers.update({
            "Referer": "https://music.163.com/",
            "Content-Type": "application/x-www-form-urlencoded",
        })
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=6, context=SSL_CONTEXT) as resp:
            res_data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            artists = res_data.get("result", {}).get("artists", [])
            for a in artists:
                raw_pic = a.get("picUrl") or a.get("img1v1Url", "")
                if not raw_pic:
                    continue
                avatar = raw_pic if "?" in raw_pic else f"{raw_pic}?param=640y640"
                alias = " / ".join(a.get("alias", []))
                results.append({
                    "platform": "netease",
                    "platform_name": "网易云音乐",
                    "artist_id": str(a.get("id", "")),
                    "name": a.get("name", ""),
                    "alias": alias,
                    "avatar_url": avatar,
                    "album_count": a.get("albumSize", 0),
                    "song_count": a.get("musicSize", 0),
                    "desc": f"别名: {alias}" if alias else f"专辑: {a.get('albumSize', 0)}",
                })
    except Exception as e:
        logger.debug(f"网易云音乐搜图失败: {e}")
    return results


def search_qq_artists(keyword: str, limit: int = 8) -> list[dict]:
    results = []
    try:
        url = "https://u.y.qq.com/cgi-bin/musicu.fcg"
        payload = {
            "music.search.SearchCgiService": {
                "method": "DoSearchForQQMusicDesktop",
                "module": "music.search.SearchCgiService",
                "param": {
                    "query": keyword,
                    "num_per_page": limit,
                    "page_num": 1,
                    "search_type": 1,
                },
            }
        }
        req_data = json.dumps(payload).encode("utf-8")
        headers = dict(DEFAULT_HEADERS)
        headers.update({
            "Referer": "https://y.qq.com/",
            "Content-Type": "application/json",
        })
        req = urllib.request.Request(url, data=req_data, headers=headers)
        with urllib.request.urlopen(req, timeout=6, context=SSL_CONTEXT) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            service_data = data.get("music.search.SearchCgiService", {})
            singer_list = (
                service_data.get("data", {}).get("body", {}).get("singer", {}).get("list", [])
            )
            for s in singer_list:
                mid = s.get("singerMID", "")
                if not mid:
                    continue
                avatar = f"https://y.gtimg.cn/music/photo_new/T001R500x500M000{mid}.jpg"
                results.append({
                    "platform": "qq",
                    "platform_name": "QQ音乐",
                    "artist_id": mid,
                    "name": s.get("singerName", ""),
                    "avatar_url": avatar,
                    "song_count": s.get("songNum", 0),
                    "album_count": s.get("albumNum", 0),
                    "desc": f"单曲: {s.get('songNum', 0)} | 专辑: {s.get('albumNum', 0)}",
                })
    except Exception as e:
        logger.debug(f"QQ音乐搜图失败: {e}")
    return results


def search_all_sources(keyword: str, platform: str = "all", limit: int = 12) -> list[dict]:
    kw = (keyword or "").strip()
    if not kw:
        return []
    combined = []
    if platform in ("all", "netease"):
        combined.extend(search_netease_artists(kw, limit=limit))
    if platform in ("all", "qq"):
        combined.extend(search_qq_artists(kw, limit=limit))
    if platform in ("all", "kugou"):
        combined.extend(search_kugou_artists(kw, limit=limit))

    seen_urls = set()
    unique_list = []
    for item in combined:
        url = item.get("avatar_url")
        if url and url not in seen_urls:
            seen_urls.add(url)
            unique_list.append(item)
    return unique_list


def download_image(image_url: str, max_size_mb: int = 15) -> tuple[bytes, str]:
    headers = dict(DEFAULT_HEADERS)
    if "126.net" in image_url:
        headers["Referer"] = "https://music.163.com/"
    elif "gtimg.cn" in image_url or "qq.com" in image_url:
        headers["Referer"] = "https://y.qq.com/"
    elif "kugou.com" in image_url:
        headers["Referer"] = "http://www.kugou.com/"

    req = urllib.request.Request(image_url, headers=headers)
    with urllib.request.urlopen(req, timeout=12, context=SSL_CONTEXT) as resp:
        content_type = resp.headers.get("Content-Type", "image/jpeg")
        data = resp.read(max_size_mb * 1024 * 1024 + 1)
        if len(data) > max_size_mb * 1024 * 1024:
            raise ValueError("图片超出大小限制")
        return data, content_type


# ---------------------------------------------------------------------------
# 补丁主类
# ---------------------------------------------------------------------------

def is_valid_image_file(file_path: Path | str | None) -> bool:
    """核验是否为真实有效的图片文件（通过魔数识别 JPEG/PNG/WEBP/GIF，剔除损坏占位文件）。"""
    if not file_path:
        return False
    try:
        p = Path(file_path)
        if not p.is_file() or p.stat().st_size < 24:
            return False
        with open(p, "rb") as fp:
            head = fp.read(16)
        if head.startswith(b"\xff\xd8") or head.startswith(b"\x89PNG") or head.startswith(b"RIFF") or head.startswith(b"GIF8"):
            return True
        return False
    except Exception:
        return False


@register
class MusicArtistEnhancer(Patch):
    meta = PatchMeta(
        id="music-artist-enhancer",
        name="飞牛音乐歌手封面增强",
        desc="自动提取音乐目录下的 artist.jpg 批量点亮歌手封面；支持网易云/QQ/酷狗免密在线搜图与全端同步。",
        version="1.0.0",
        mode="inject",
        risk="low",
        needs_root=True,
        config_schema={
            "save_local_artist_jpg": {
                "type": "boolean",
                "title": "在线换图时同步保存到本地音乐目录",
                "default": True,
                "description": "在在线搜图保存封面时，自动在歌手文件夹写入 artist.jpg，永久归档媒体库",
            },
            "inject_web_button": {
                "type": "boolean",
                "title": "飞牛官方音乐网页端就地换图按钮",
                "default": True,
                "description": "在飞牛音乐 Web 端歌手详情页直接注入【📷 更换歌手封面】快捷按钮",
            },
        },
        docs=(
            "深度对接飞牛音乐底层数据库（music.db）与官方封面库（@appmeta/trim.music/cover/artist），"
            "无需劫持系统 Socket 代理，秒级实现 Web 端与手机 App 端全端同步展示。"
        ),
        default_enabled=True,
    )

    def _find_music_db(self, ctx: PatchContext | None = None) -> Path | None:
        if ctx and ctx.settings.get("db_path"):
            p = Path(ctx.settings["db_path"])
            if p.is_file():
                return p

        candidates = [
            Path("/usr/local/apps/@appdata/trim.music/db/music.db"),
            Path("/var/apps/trim.music/db/music.db"),
        ]
        for c in candidates:
            try:
                if c.is_file():
                    return c
            except Exception:
                pass

        for p in glob.glob("/vol*/@appdata/trim.music/db/music.db"):
            try:
                cand = Path(p)
                if cand.is_file():
                    return cand
            except Exception:
                pass
        return None

    def _find_cover_root(self, ctx: PatchContext | None = None) -> Path | None:
        if ctx and ctx.settings.get("cover_root"):
            p = Path(ctx.settings["cover_root"])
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
        if ctx and ctx.settings.get("web_html"):
            p = Path(ctx.settings["web_html"])
            if p.is_file():
                return p

        candidates = [
            Path("/usr/local/apps/@appcenter/trim.music/static/index.html"),
            Path("/var/apps/trim.music/static/index.html"),
        ]
        for c in candidates:
            try:
                if c.is_file():
                    return c
            except Exception:
                pass
        return None

    def check(self, ctx: PatchContext) -> PatchStatus:
        db_path = self._find_music_db(ctx)
        cover_root = self._find_cover_root(ctx)
        web_html = self._find_web_html(ctx)

        if not db_path:
            return PatchStatus(available=False, message="未检测到飞牛音乐数据库（请先安装飞牛音乐）")
        if not cover_root:
            return PatchStatus(available=False, message="未找到飞牛音乐官方封面目录")

        inject_web = bool(ctx.settings.get("inject_web_button", True))
        is_injected = False
        if web_html and web_html.is_file():
            try:
                content = web_html.read_text(encoding="utf-8")
                is_injected = HTML_MARKER_START in content
            except Exception:
                pass

        try:
            enabled = bool(_store.patch_state(self.meta.id).get("enabled", False))
        except Exception:
            enabled = False
        # 获取快速统计信息
        stats = self.get_artist_stats(db_path)
        total = stats.get("total", 0)
        has_cover = stats.get("has_cover", 0)
        has_local = stats.get("has_local", 0)

        msg = f"已就绪：全库共 {total} 位歌手，{has_cover} 位已有封面，可直接导入 {has_local} 位本地 artist.jpg"
        if enabled:
            msg = f"已启用：{msg}"
        else:
            msg = f"待启用：{msg}"

        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=True,
            message=msg,
            details={
                "db_path": str(db_path),
                "cover_root": str(cover_root),
                "web_html": str(web_html) if web_html else None,
                "is_injected": is_injected,
                "stats": stats,
            },
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        db_path = self._find_music_db(ctx)
        cover_root = self._find_cover_root(ctx)
        if not db_path or not cover_root:
            return ApplyResult(ok=False, message="飞牛音乐数据库或封面目录未定位，无法应用")

        inject_web = bool(ctx.settings.get("inject_web_button", True))
        actions = []

        # 1. 前端网页挂载（如果开启）
        web_html = self._find_web_html(ctx)
        if web_html and inject_web:
            text = web_html.read_text(encoding="utf-8")
            port = int(ctx.settings.get("port") or 18080)
            tag = make_inject_tag(port)
            if HTML_MARKER_START not in text:
                if "</body>" in text:
                    new_text = text.replace("</body>", f"{tag}</body>")
                    if not ctx.dry_run:
                        if ctx.backup:
                            ctx.track(web_html)
                        web_html.write_text(new_text, encoding="utf-8")
                    actions.append("已在飞牛音乐网页端挂载【更换歌手封面】按钮")
            else:
                pat = re.compile(rf"{re.escape(HTML_MARKER_START)}.*?{re.escape(HTML_MARKER_END)}", re.DOTALL)
                new_text = pat.sub(tag, text)
                if new_text != text and not ctx.dry_run:
                    if ctx.backup:
                        ctx.track(web_html)
                    web_html.write_text(new_text, encoding="utf-8")
                    actions.append("已更新飞牛音乐网页端挂载脚本")
                else:
                    actions.append("飞牛音乐网页端已处于挂载状态")

        return ApplyResult(
            ok=True,
            message="飞牛音乐歌手封面增强补丁已成功启用",
            actions=actions or ["配置已生效"],
        )

    def revert(self, ctx: PatchContext) -> ApplyResult:
        web_html = self._find_web_html(ctx)
        actions = []
        if web_html and web_html.is_file():
            text = web_html.read_text(encoding="utf-8")
            if HTML_MARKER_START in text:
                pat = re.compile(rf"{re.escape(HTML_MARKER_START)}.*?{re.escape(HTML_MARKER_END)}", re.DOTALL)
                clean, count = pat.subn("", text)
                if count > 0 and not ctx.dry_run:
                    web_html.write_text(clean, encoding="utf-8")
                actions.append("已清除飞牛音乐网页端挂载代码")
        return ApplyResult(ok=True, message="飞牛音乐歌手封面增强已成功停用", actions=actions)

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        db_path = self._find_music_db(ctx)
        cover_root = self._find_cover_root(ctx)
        if not db_path or not cover_root:
            return False, "数据库或封面目录缺失"
        return True, ""

    # -----------------------------------------------------------------------
    # 本地歌手目录与 artist.jpg 关联算法
    # -----------------------------------------------------------------------

    def get_artist_stats(self, db_path: Path | None = None) -> dict:
        db = db_path or self._find_music_db()
        if not db or not db.is_file():
            return {"total": 0, "has_cover": 0, "has_local": 0, "pending_import": 0, "missing": 0}

        try:
            with sqlite3.connect(str(db), timeout=5.0) as conn:
                artists_map = self._collect_artists_with_dirs(conn)
                total = len(artists_map)
                has_cover = sum(1 for a in artists_map.values() if a.get("cover_guid"))
                has_local = sum(1 for a in artists_map.values() if a.get("local_cover"))
                pending_import = sum(1 for a in artists_map.values() if a.get("local_cover") and not a.get("cover_guid"))
                return {
                    "total": total,
                    "has_cover": has_cover,
                    "has_local": has_local,
                    "pending_import": pending_import,
                    "missing": total - has_cover,
                }
        except Exception as e:
            logger.warning(f"获取歌手封面统计失败: {e}")
            return {"total": 0, "has_cover": 0, "has_local": 0, "pending_import": 0, "missing": 0}

    def _collect_artists_with_dirs(self, conn: sqlite3.Connection) -> dict[int, dict]:
        """关联 artist 表与 audio_file 表，探测每个歌手在磁盘上的媒体目录和本地封面文件。"""
        c = conn.cursor()
        c.execute("""
            SELECT a.id, a.guid, a.name, a.cover_guid, af.path
            FROM artist a
            LEFT JOIN track_artist ta ON a.id = ta.artist_id
            LEFT JOIN track t ON ta.track_id = t.id
            LEFT JOIN audio_file af ON t.audio_file_id = af.id
            WHERE af.path IS NOT NULL
            GROUP BY a.id
        """)
        rows = c.fetchall()
        artists: dict[int, dict] = {}
        for aid, guid, name, cover_guid, sample_path in rows:
            artists[aid] = {
                "id": aid,
                "guid": guid,
                "name": name,
                "cover_guid": cover_guid or "",
                "sample_path": sample_path or "",
                "artist_dir": "",
                "local_cover": "",
            }

        # 补充从 album_artist 关联但没有在 track_artist 出现的歌手
        c.execute("""
            SELECT a.id, a.guid, a.name, a.cover_guid, af.path
            FROM artist a
            LEFT JOIN album_artist aa ON a.id = aa.artist_id
            LEFT JOIN track t ON aa.album_id = t.album_id
            LEFT JOIN audio_file af ON t.audio_file_id = af.id
            WHERE af.path IS NOT NULL AND a.id NOT IN (%s)
            GROUP BY a.id
        """ % (",".join(str(i) for i in artists.keys()) if artists else "0"))
        for aid, guid, name, cover_guid, sample_path in c.fetchall():
            artists[aid] = {
                "id": aid,
                "guid": guid,
                "name": name,
                "cover_guid": cover_guid or "",
                "sample_path": sample_path or "",
                "artist_dir": "",
                "local_cover": "",
            }

        # 解析歌手目录与检测本地封面
        # 寻找封面文件与核验官方封面真实有效性
        cover_root = self._find_cover_root()
        for aid, item in artists.items():
            # 校验官方封面在磁盘上是否存在且非损坏（魔数与文件有效性）
            cg = item.get("cover_guid")
            if cg and cover_root:
                target_file = cover_root / cg[:2] / cg
                try:
                    if not is_valid_image_file(target_file):
                        item["cover_guid"] = ""
                except Exception:
                    item["cover_guid"] = ""

            sample_path = item.get("sample_path")
            if not sample_path:
                continue
            album_dir = os.path.dirname(sample_path)
            parent_dir = os.path.dirname(album_dir)
            artist_name = item.get("name", "").strip().lower()

            # 智能判断歌手目录层级：如果上一级目录名与歌手名接近，或者是上一级目录，作为首选
            candidate_dirs = []
            if os.path.basename(parent_dir).lower() == artist_name or artist_name in os.path.basename(parent_dir).lower():
                candidate_dirs.append(parent_dir)
            if os.path.basename(album_dir).lower() == artist_name:
                candidate_dirs.append(album_dir)
            candidate_dirs.extend([parent_dir, album_dir])

            # 去重候选目录
            seen_dirs = set()
            clean_dirs = []
            for d in candidate_dirs:
                if d and d not in seen_dirs and os.path.isdir(d):
                    seen_dirs.add(d)
                    clean_dirs.append(d)

            item["artist_dir"] = clean_dirs[0] if clean_dirs else parent_dir

            # 寻找封面文件（要求为真实合法图片格式，过滤损坏占位文件）
            for d in clean_dirs:
                for fn in COVER_FILENAMES:
                    p = os.path.join(d, fn)
                    try:
                        if is_valid_image_file(p):
                            item["local_cover"] = p
                            break
                    except Exception:
                        pass
                if item["local_cover"]:
                    break

        return artists

    def scan_and_import_local_covers(self) -> dict:
        """一键全量扫描并导入本地所有 artist.jpg。"""
        db_path = self._find_music_db()
        cover_root = self._find_cover_root()
        if not db_path or not cover_root:
            raise RuntimeError("无法定位飞牛音乐数据库或封面目录")

        with sqlite3.connect(str(db_path), timeout=10.0) as conn:
            artists_map = self._collect_artists_with_dirs(conn)
            cur = conn.cursor()
            imported = []
            skipped = []

            for aid, item in artists_map.items():
                local_cover = item.get("local_cover")
                if not local_cover or not is_valid_image_file(local_cover):
                    skipped.append(item["name"])
                    continue

                try:
                    # 读取图片并生成稳定的 cover_guid
                    with open(local_cover, "rb") as fp:
                        data = fp.read()
                    if not data or len(data) < 24:
                        continue

                    # 稳定 GUID 算法：结合歌手名与图片数据哈希
                    digest = hashlib.md5(f"{item['name']}:{hashlib.md5(data).hexdigest()[:16]}".encode("utf-8")).hexdigest()
                    cover_guid = digest

                    # 写入官方封面目录: cover/artist/<guid[:2]>/<guid>
                    target_dir = cover_root / cover_guid[:2]
                    target_dir.mkdir(parents=True, exist_ok=True)
                    target_file = target_dir / cover_guid
                    target_file.write_bytes(data)
                    target_file.chmod(0o644)

                    # 更新数据库
                    cur.execute(
                        "UPDATE artist SET cover_guid = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (cover_guid, aid),
                    )
                    imported.append({
                        "id": aid,
                        "name": item["name"],
                        "cover_guid": cover_guid,
                        "file": local_cover,
                    })
                except Exception as e:
                    logger.warning(f"导入歌手 {item['name']} 本地封面失败: {e}")

            conn.commit()

        return {
            "total_artists": len(artists_map),
            "imported_count": len(imported),
            "skipped_count": len(skipped),
            "imported": imported,
        }

    def save_artist_cover(
        self,
        artist_id: int | None = None,
        artist_name: str | None = None,
        image_bytes: bytes | None = None,
        image_url: str | None = None,
        save_local: bool = True,
    ) -> dict:
        """保存并同步单张歌手封面（来自在线搜图或本地上传）。"""
        db_path = self._find_music_db()
        cover_root = self._find_cover_root()
        if not db_path or not cover_root:
            raise RuntimeError("无法定位飞牛音乐数据库或封面目录")

        # 1. 准备图片数据
        if not image_bytes:
            if not image_url:
                raise ValueError("未提供图片数据或图片链接")
            image_bytes, _ = download_image(image_url)

        if not image_bytes:
            raise ValueError("图片数据为空")

        with sqlite3.connect(str(db_path), timeout=10.0) as conn:
            cur = conn.cursor()
            # 定位歌手
            if artist_id:
                cur.execute("SELECT id, guid, name, cover_guid FROM artist WHERE id = ?", (artist_id,))
            elif artist_name:
                cur.execute("SELECT id, guid, name, cover_guid FROM artist WHERE name = ? COLLATE NOCASE", (artist_name,))
            else:
                raise ValueError("必须指定歌手 ID 或名称")

            row = cur.fetchone()
            if not row:
                raise ValueError("未找到对应歌手条目")

            aid, guid, name, old_cover_guid = row

            # 生成新 cover_guid
            cover_guid = hashlib.md5(f"{name}:{int(time.time()*1000)}".encode("utf-8")).hexdigest()

            # 2. 写入官方封面存储库
            target_dir = cover_root / cover_guid[:2]
            target_dir.mkdir(parents=True, exist_ok=True)
            target_file = target_dir / cover_guid
            target_file.write_bytes(image_bytes)
            target_file.chmod(0o644)

            # 3. 更新数据库
            cur.execute(
                "UPDATE artist SET cover_guid = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (cover_guid, aid),
            )
            conn.commit()

            # 4. 可选：同步写回本地歌手文件夹 artist.jpg
            saved_local_path = None
            if save_local:
                artists_map = self._collect_artists_with_dirs(conn)
                art_info = artists_map.get(aid)
                if art_info and art_info.get("artist_dir"):
                    art_dir = Path(art_info["artist_dir"])
                    if art_dir.is_dir():
                        local_target = art_dir / "artist.jpg"
                        try:
                            if local_target.exists():
                                try:
                                    local_target.chmod(0o666)
                                except Exception:
                                    pass
                            local_target.write_bytes(image_bytes)
                            try:
                                local_target.chmod(0o666)
                            except Exception:
                                pass
                            saved_local_path = str(local_target)
                        except Exception as e:
                            logger.warning(f"写回本地 artist.jpg 失败: {e}")

        return {
            "ok": True,
            "id": aid,
            "name": name,
            "cover_guid": cover_guid,
            "saved_local_path": saved_local_path,
        }

    def get_album_artist_stats(self, db_path: Path | None = None) -> dict:
        """获取专辑艺术家与客串歌手的统计数据。"""
        if not db_path:
            db_path = self._find_music_db()
        if not db_path or not db_path.is_file():
            return {
                "total_artists": 0,
                "album_artists_count": 0,
                "guest_artists_count": 0,
                "has_backup": False,
                "guest_artists": [],
            }
        try:
            with sqlite3.connect(str(db_path), timeout=5.0) as conn:
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*) FROM artist")
                total = cur.fetchone()[0]

                # 检查是否存在备份表
                cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='_fntools_backup_track_artist'")
                has_backup = bool(cur.fetchone())

                # 具有专辑的艺术家（专辑艺术家）
                cur.execute("SELECT COUNT(DISTINCT artist_id) FROM album_artist")
                album_artists_count = cur.fetchone()[0]

                # 仅作为曲目合唱/客串，且无独立专辑的歌手
                cur.execute("""
                    SELECT a.id, a.name, COUNT(ta.track_id) as track_count
                    FROM artist a
                    LEFT JOIN track_artist ta ON a.id = ta.artist_id
                    WHERE a.id NOT IN (SELECT DISTINCT artist_id FROM album_artist)
                    GROUP BY a.id, a.name
                    ORDER BY track_count DESC, a.name ASC
                """)
                guest_rows = cur.fetchall()
                guest_artists = [{"id": r[0], "name": r[1], "track_count": r[2]} for r in guest_rows]

                return {
                    "total_artists": total,
                    "album_artists_count": album_artists_count,
                    "guest_artists_count": len(guest_artists),
                    "has_backup": has_backup,
                    "guest_artists": guest_artists,
                }
        except Exception as e:
            logger.warning(f"获取专辑艺术家统计异常: {e}")
            return {"total_artists": 0, "album_artists_count": 0, "guest_artists_count": 0, "has_backup": False, "guest_artists": [], "error": str(e)}

    def align_album_artists(self) -> dict:
        """曲目艺术家对齐为专辑艺术家（净化合唱客串歌手，精简全端歌手列表）。"""
        db_path = self._find_music_db()
        if not db_path:
            raise RuntimeError("未检测到飞牛音乐数据库")

        with sqlite3.connect(str(db_path), timeout=10.0) as conn:
            cur = conn.cursor()

            # 1. 自动修补缺少 album_artist 的全专同歌手专辑（如 伍佰 的《泪桥》）
            cur.execute("""
                SELECT a.id, MIN(ta.artist_id)
                FROM album a
                JOIN track t ON t.album_id = a.id
                JOIN track_artist ta ON ta.track_id = t.id
                WHERE a.id NOT IN (SELECT DISTINCT album_id FROM album_artist)
                GROUP BY a.id
                HAVING COUNT(DISTINCT ta.artist_id) = 1
            """)
            fill_rows = cur.fetchall()
            for aid, artist_id in fill_rows:
                cur.execute(
                    "INSERT OR IGNORE INTO album_artist (album_id, artist_id, artist_order) VALUES (?, ?, 0)",
                    (aid, artist_id),
                )

            # 2. 检查并建立备份表
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='_fntools_backup_track_artist'")
            if not cur.fetchone():
                cur.execute("CREATE TABLE _fntools_backup_track_artist AS SELECT * FROM track_artist")
                cur.execute("CREATE TABLE _fntools_backup_artist AS SELECT * FROM artist")

            # 3. 统计并执行曲目歌手对齐
            # 找到所有曲目歌手与专辑艺术家不一致的曲目
            cur.execute("""
                SELECT t.id, a.id
                FROM track t
                JOIN album a ON t.album_id = a.id
                WHERE EXISTS (SELECT 1 FROM album_artist aa WHERE aa.album_id = a.id)
                  AND (
                      EXISTS (
                          SELECT 1 FROM track_artist ta 
                          WHERE ta.track_id = t.id 
                            AND ta.artist_id NOT IN (SELECT aa.artist_id FROM album_artist aa WHERE aa.album_id = a.id)
                      )
                      OR (
                          (SELECT COUNT(*) FROM track_artist ta WHERE ta.track_id = t.id) != 
                          (SELECT COUNT(*) FROM album_artist aa WHERE aa.album_id = a.id)
                      )
                  )
            """)
            tracks_to_align = cur.fetchall()

            # 预查所有 album_id 对应的 album_artists: [(artist_id, artist_order), ...]
            cur.execute("SELECT album_id, artist_id, artist_order FROM album_artist ORDER BY album_id, artist_order ASC")
            album_artists_map: dict[int, list[tuple[int, int]]] = {}
            for aid, artist_id, order in cur.fetchall():
                album_artists_map.setdefault(aid, []).append((artist_id, order))

            aligned_count = 0
            for tid, aid in tracks_to_align:
                target_artists = album_artists_map.get(aid)
                if not target_artists:
                    continue
                # 删除当前曲目的原有多歌手记录
                cur.execute("DELETE FROM track_artist WHERE track_id = ?", (tid,))
                # 重新写入对应专辑的主艺术家
                for artist_id, order in target_artists:
                    cur.execute(
                        "INSERT OR IGNORE INTO track_artist (track_id, artist_id, artist_order) VALUES (?, ?, ?)",
                        (tid, artist_id, order),
                    )
                aligned_count += 1

            # 4. 清理游离无专辑且无曲目的客串歌手
            cur.execute("""
                SELECT id, name FROM artist
                WHERE id NOT IN (SELECT DISTINCT artist_id FROM album_artist)
                  AND id NOT IN (SELECT DISTINCT artist_id FROM track_artist)
            """)
            removed_artists = [{"id": r[0], "name": r[1]} for r in cur.fetchall()]

            if removed_artists:
                removed_ids = [r["id"] for r in removed_artists]
                placeholders = ",".join("?" * len(removed_ids))
                cur.execute(f"DELETE FROM artist WHERE id IN ({placeholders})", removed_ids)

            conn.commit()

            # 获取最新艺术家总数
            cur.execute("SELECT COUNT(*) FROM artist")
            total_artists_now = cur.fetchone()[0]

            return {
                "ok": True,
                "aligned_tracks_count": aligned_count,
                "removed_artists_count": len(removed_artists),
                "removed_artists": removed_artists,
                "total_artists_now": total_artists_now,
            }

    def revert_album_artists(self) -> dict:
        """从备份表恢复曲目原始歌手与全部歌手列表。"""
        db_path = self._find_music_db()
        if not db_path:
            raise RuntimeError("未检测到飞牛音乐数据库")

        with sqlite3.connect(str(db_path), timeout=10.0) as conn:
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='_fntools_backup_track_artist'")
            if not cur.fetchone():
                return {"ok": False, "error": "未发现曲目歌手备份表，无需或无法还原"}

            # 还原 artist 表
            cur.execute("DELETE FROM artist")
            cur.execute("INSERT INTO artist SELECT * FROM _fntools_backup_artist")

            # 还原 track_artist 表
            cur.execute("DELETE FROM track_artist")
            cur.execute("INSERT INTO track_artist SELECT * FROM _fntools_backup_track_artist")

            # 删除备份表
            cur.execute("DROP TABLE IF EXISTS _fntools_backup_artist")
            cur.execute("DROP TABLE IF EXISTS _fntools_backup_track_artist")

            conn.commit()

            cur.execute("SELECT COUNT(*) FROM artist")
            total_artists_now = cur.fetchone()[0]

            return {
                "ok": True,
                "message": "已成功还原原始曲目歌手关联与全部歌手列表",
                "total_artists_now": total_artists_now,
            }

    # -----------------------------------------------------------------------
    # REST API 处理器
    # -----------------------------------------------------------------------

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        # GET /script.js: 前端挂载 JS 脚本
        # 注意：这里刻意沿用内核 `_send` 的默认 `Cache-Control: no-store`，
        # 与此前「静态资源必须回源校验」的改动不冲突 —— 注入标签里的 URL
        # 本身每次都带 `?t=<Date.now()>` 防缓存参数，浏览器不会复用旧脚本。
        # 若将来把它改成可缓存策略，务必同时去掉那个时间戳参数的影响，
        # 否则可能重新引入「升级后前端仍跑旧脚本」的问题。
        if path in ("/script.js", "/fnmusic_enhancer.js") and method == "GET":
            candidate_paths = [
                Path(__file__).resolve().parents[2] / "ui" / "music_enhancer.js",
                Path(__file__).resolve().parents[1] / "ui" / "music_enhancer.js",
                Path("/usr/local/apps/@appcenter/fntools/ui/music_enhancer.js"),
            ]
            for p in candidate_paths:
                if p.is_file():
                    return 200, p.read_text(encoding="utf-8")
            return 200, "/* fnmusic enhancer script */"

        # GET /status: 统计状态
        if path == "/status" and method == "GET":
            db_path = self._find_music_db()
            stats = self.get_artist_stats(db_path)
            album_stats = self.get_album_artist_stats(db_path)
            return 200, {
                "ok": True,
                "stats": stats,
                "album_stats": album_stats,
            }

        # GET /align-status: 专辑艺术家对齐与客串歌手统计
        if path == "/align-status" and method == "GET":
            db_path = self._find_music_db()
            stats = self.get_album_artist_stats(db_path)
            return 200, {
                "ok": True,
                "data": stats,
            }

        # POST /align-album-artists: 执行曲目歌手对齐为专辑艺术家
        if path == "/align-album-artists" and method == "POST":
            try:
                res = self.align_album_artists()
                return 200, {"ok": True, "data": res}
            except Exception as e:
                return 500, {"error": str(e)}

        # POST /revert-album-artists: 从备份还原曲目原始歌手与歌手列表
        if path == "/revert-album-artists" and method == "POST":
            try:
                res = self.revert_album_artists()
                return 200, {"ok": True, "data": res}
            except Exception as e:
                return 500, {"error": str(e)}

        # GET /artists: 获取全库歌手列表
        if path == "/artists" and method == "GET":
            db_path = self._find_music_db()
            if not db_path:
                return 500, {"error": "未检测到飞牛音乐数据库"}
            with sqlite3.connect(str(db_path), timeout=5.0) as conn:
                artists_map = self._collect_artists_with_dirs(conn)
                kw = str(body.get("keyword") or body.get("search") or "").strip().lower()
                results = list(artists_map.values())
                if kw:
                    results = [a for a in results if kw in a["name"].lower()]
                results.sort(key=lambda x: x["name"].lower())
                return 200, {
                    "ok": True,
                    "total": len(results),
                    "artists": results,
                }

        # GET /search-online: 在线搜图（网易云/QQ/酷狗）
        if path == "/search-online" and method in ("GET", "POST"):
            kw = str(body.get("keyword") or "").strip()
            platform = str(body.get("platform") or "all").strip()
            if not kw:
                return 400, {"error": "缺少歌手关键词"}
            results = search_all_sources(kw, platform=platform, limit=12)
            return 200, {
                "ok": True,
                "keyword": kw,
                "total": len(results),
                "results": results,
            }

        # POST /scan-import-local: 一键扫描并导入所有本地 artist.jpg
        if path == "/scan-import-local" and method == "POST":
            try:
                res = self.scan_and_import_local_covers()
                return 200, {"ok": True, "data": res}
            except Exception as e:
                return 500, {"error": str(e)}

        # POST /save-cover: 保存单张歌手封面
        if path == "/save-cover" and method == "POST":
            aid = body.get("artist_id")
            aname = body.get("artist_name")
            image_url = body.get("image_url")
            image_b64 = body.get("image_base64")
            save_local = bool(body.get("save_local", True))

            image_bytes = None
            if image_b64:
                import base64
                if "," in image_b64:
                    image_b64 = image_b64.split(",", 1)[1]
                try:
                    image_bytes = base64.b64decode(image_b64)
                except Exception:
                    return 400, {"error": "Base64 图片数据无效"}

            try:
                res = self.save_artist_cover(
                    artist_id=int(aid) if aid else None,
                    artist_name=aname,
                    image_bytes=image_bytes,
                    image_url=image_url,
                    save_local=save_local,
                )
                return 200, {"ok": True, "data": res}
            except Exception as e:
                return 500, {"error": str(e)}

        return None


register(MusicArtistEnhancer)

