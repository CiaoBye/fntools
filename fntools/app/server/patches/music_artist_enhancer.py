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
import stat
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
    """酷狗歌手搜索。

    注意：`mobilecdn` 接口的返回结构已经变化过 ——
      · 旧结构：`data = {"info": [{"imgurl": "...", "albumcount": n, ...}]}`
      · 新结构：`data = [{singername, singerid}, ...]`（数组，且不再返回头像字段）
    只按旧结构解析会让整个酷狗源静默返回 0 条（实测 6 位歌手全部为空）。
    这里同时兼容两种结构，并在缺少头像字段时用官方规则拼出头像地址。
    """
    results = []
    try:
        url = ("http://mobilecdn.kugou.com/api/v3/search/singer"
               f"?keyword={urllib.parse.quote(keyword)}&page=1&pagesize={limit}")
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
        with urllib.request.urlopen(req, timeout=6, context=SSL_CONTEXT) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            payload = data.get("data") or {}
            if isinstance(payload, dict):
                info_list = payload.get("info") or []
            elif isinstance(payload, list):
                info_list = payload
            else:
                info_list = []

            for item in info_list:
                if not isinstance(item, dict):
                    continue
                singer_id = str(item.get("singerid") or item.get("SingerId") or "")
                name = item.get("singername") or item.get("SingerName") or ""
                if not singer_id or not name:
                    continue
                # 新结构没有头像字段：按官方规则拼（该地址实测 HTTP 200）
                img = (item.get("imgurl") or "").replace("{size}", "480")
                if not img:
                    img = f"https://imge.kugou.com/soft/collection/{singer_id}.jpg"
                results.append({
                    "platform": "kugou",
                    "platform_name": "酷狗音乐",
                    "artist_id": singer_id,
                    "name": name,
                    "avatar_url": img,
                    "album_count": item.get("albumcount", 0),
                    "song_count": item.get("songcount", 0),
                    "desc": f"专辑: {item.get('albumcount', 0)} | 单曲: {item.get('songcount', 0)}",
                })
    except Exception as e:
        logger.debug(f"酷狗音乐搜图失败: {e}")
    if not results:
        logger.debug(f"酷狗音乐未返回结果（keyword={keyword}）")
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


def _normalize_artist_name(name: str) -> str:
    """归一化歌手名用于去重与匹配。

    实测各平台对同一位歌手的写法差异很大：
      「周杰伦」「周杰伦.」「周杰伦♚」「周杰伦jay」「G.E.M. 邓紫棋」
    只去空白与括号远远不够 —— 这些会各占一条结果，用户看到的就是满屏重复卡片。
    这里统一为：去括号补充 → 删掉非字母数字汉字字符（含装饰符号）→ 转小写。
    """
    text = re.sub(r"[（(【\[].*?[)）】\]]", "", (name or "").strip())
    # 保留中日韩汉字、拉丁字母、数字与下划线；其余（空格、点号、♚ 等）一律去掉
    text = re.sub(r"[^\w\u4e00-\u9fff]", "", text, flags=re.UNICODE)
    return text.lower()


def _relevance(item: dict, keyword: str) -> tuple:
    """排序键（越小越靠前）：优先与关键词精确/包含匹配，再按歌曲数。"""
    name = _normalize_artist_name(item.get("name", ""))
    kw = _normalize_artist_name(keyword)
    if name == kw:
        tier = 0
    elif name.startswith(kw) or kw.startswith(name):
        tier = 1
    elif kw and kw in name:
        tier = 2
    else:
        # 兜底：宽松包含（去空格后仍可能因中英混排差异而错过）
        tier = 3 if kw and kw in name.replace(" ", "") else 4
    songs = item.get("song_count") or 0
    try:
        songs = int(songs)
    except (TypeError, ValueError):
        songs = 0
    return (tier, -songs)


def _is_derived_account(name: str, keyword: str) -> bool:
    """判断是否为「关键词 + 平台化后缀」的派生账号。

    例如「周杰伦战队」「周杰伦个人主播」是翻唱号/粉丝号，不是歌手本人；
    而「安溥 anpu」「6501乐队」是正常的别名/乐队名，必须保留。
    因此判据偏保守：只认中文运营词后缀与纯符号后缀，宁可漏判也不误伤。
    仅在存在正主时才过滤，且被过滤项会移到列表尾部而非删除。
    """
    norm = _normalize_artist_name(name)
    kw = _normalize_artist_name(keyword)
    if not norm or not kw or norm == kw:
        return False
    if not norm.startswith(kw):
        return False
    suffix = norm[len(kw):]
    if not suffix:
        return False
    if re.search(r"[\u4e00-\u9fff]", suffix):
        return any(w in suffix for w in ("战队", "粉丝", "音乐", "电台", "合集", "歌单",
                                         "账号", "搬运", "翻唱", "伴奏", "现场",
                                         "官方", "工作室", "频道", "大全", "精选",
                                         "主播", "微博", "台", "馆", "站", "君"))
    # 纯符号/数字后缀（如「周杰伦.」「周杰伦123」）也属派生账号；
    # 含字母的后缀（如「安溥anpu」）视为别名，保留。
    return not re.search(r"[a-z]", suffix)


def _filter_derived(items: list[dict], keyword: str, min_core: int = 1) -> list[dict]:
    """剪掉派生账号：仅当保留下来的正主数量达到 min_core 时才剪枝。"""
    core = [it for it in items if not _is_derived_account(it.get("name", ""), keyword)]
    if len(core) < min_core:
        return items
    derived = [it for it in items if _is_derived_account(it.get("name", ""), keyword)]
    return core + derived     # 派生项挪到尾部，既清爽又不丢数据


def search_all_sources(keyword: str, platform: str = "all", limit: int = 12,
                       max_results: int = 0) -> list[dict]:
    """聚合多平台搜图结果。

    做三件此前缺失的事：
      1. 按**歌手名**去重（原先只按图片 URL 去重，同一位歌手在不同平台重复出现）；
      2. 按与关键词的相关性排序（QQ/酷狗会返回「周杰伦战队」这类翻唱号，
         原先按平台顺序原样展示，真正要找的歌手可能被挤到后面）；
      3. 过滤派生账号，但只把它们移到尾部 —— 既不干扰主结果，也不丢数据。
    """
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

    # 同名去重：保留歌曲数最多的那条（更有可能是正主）
    best_by_name: dict[str, dict] = {}
    ordered: list[dict] = []
    seen_urls = set()
    for item in combined:
        url = item.get("avatar_url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        name_key = _normalize_artist_name(item.get("name", ""))
        if not name_key:
            ordered.append(item)
            continue
        if name_key not in best_by_name:
            best_by_name[name_key] = item
            ordered.append(item)
            continue
        current = best_by_name[name_key]
        try:
            if int(item.get("song_count") or 0) > int(current.get("song_count") or 0):
                ordered[ordered.index(current)] = item
                best_by_name[name_key] = item
        except (ValueError, TypeError):
            pass

    # 顺序很重要：先排序、再剪派生账号。
    # 反过来会被排序把派生项拉回前排 —— 「周杰伦战队」的前缀匹配得分比「张悬」高。
    ordered = sorted(ordered, key=lambda it: _relevance(it, kw))
    ordered = _filter_derived(ordered, kw)

    # 精选数量：聚合多平台时结果会膨胀（实测「周杰伦」27 条、「Camel」34 条），
    # 用户真正需要的只是几张高质量候选。超出的部分截断，但不删除数据来源
    # —— 只影响展示，避免调用方拿到一屏无用的周边账号。
    # 仅当跨平台聚合时才截断；指定单平台时保留该平台的全部结果（用户主动筛选了来源）。
    if max_results and platform == "all" and len(ordered) > max_results:
        ordered = ordered[:max_results]
    return ordered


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

    #: 数据库候选路径（诊断与查找共用，避免两处各写一份而易漂移）
    DB_CANDIDATES = (
        "/usr/local/apps/@appdata/trim.music/db/music.db",
        "/var/apps/trim.music/db/music.db",
        "/vol1/@appdata/trim.music/db/music.db",
        "/vol2/@appdata/trim.music/db/music.db",
    )

    def _scan_media_layout(self) -> dict[str, list[str]]:
        """只读一层，列出可能承载音乐数据的目录结构。

        用途：候选路径全落空时（虚拟机、非标准安装），光说「找不到」无法定位差异；
        列出真实存在的 music/trim 相关目录，就能直接看出该把哪个路径加入候选。
        刻意不递归、不遍历整盘，避免在 NAS 上造成 IO 压力。
        """
        layout: dict[str, list[str]] = {}
        for root in ("/vol1", "/vol2", "/volume1",
                     "/usr/local/apps", "/var/apps", "/home",
                     "/usr/local/apps/@appdata", "/usr/local/apps/@appcenter"):
            try:
                if not os.path.isdir(root):
                    continue
                entries = []
                for name in sorted(os.listdir(root)):
                    low = name.lower()
                    if "music" in low or "trim" in low or low.startswith("@app"):
                        entries.append(name)
                layout[root] = entries[:25]
            except PermissionError:
                layout[root] = ["（权限不足，无法列出）"]
            except OSError:
                continue
        return layout

    def _probe_path(self, path: str) -> tuple[bool, str]:
        """探测路径可用性，区分「不存在」与「存在但没权限」。

        这个区分很关键：非 root 运行时 `stat` 会直接抛 PermissionError，
        若一律当成「不存在」，诊断就会把「权限问题」误报成「版本/路径不匹配」，
        把排查引到完全错误的方向（实测踩到过）。

        注意必须用 `os.stat` 而不是 `os.path.isfile` ——
        后者内部把 PermissionError 吞掉并返回 False，区分不出来。
        """
        try:
            st = os.stat(path)
            return (stat.S_ISREG(st.st_mode), "" if stat.S_ISREG(st.st_mode) else "不是普通文件")
        except PermissionError:
            return False, "权限不足"
        except FileNotFoundError:
            return False, "不存在"
        except OSError as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def _find_music_db(self, ctx: PatchContext | None = None) -> Path | None:
        if ctx and ctx.settings.get("db_path"):
            p = Path(ctx.settings["db_path"])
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

    def scan_and_import_local_covers(self, force: bool = False) -> dict:
        """扫描并导入本地 artist.jpg。

        增量语义（解决「第三方工具改了封面，这里不动」的问题）：
          · 默认：仅当本地 artist.jpg 比封面库中的现有封面**更新**时才重新导入，
            既能同步外部改动，又不会每次把全库重导一遍；
          · `force=True`：忽略时间戳，全部重新导入 —— 供「强制刷新」按钮使用
            （应对时间戳没变但内容被替换、或上次导入中断等情况）。
        """
        db_path = self._find_music_db()
        cover_root = self._find_cover_root()
        if not db_path or not cover_root:
            raise RuntimeError("无法定位飞牛音乐数据库或封面目录")

        with sqlite3.connect(str(db_path), timeout=10.0) as conn:
            artists_map = self._collect_artists_with_dirs(conn)
            cur = conn.cursor()
            imported = []
            skipped = []
            up_to_date = []

            for aid, item in artists_map.items():
                local_cover = item.get("local_cover")
                if not local_cover or not is_valid_image_file(local_cover):
                    skipped.append(item["name"])
                    continue

                # 增量判断：封面库里的现有封面是否已经比本地文件新
                existing = item.get("cover_guid") or ""
                if existing and not force:
                    stored = cover_root / existing[:2] / existing
                    try:
                        if (stored.is_file() and
                                os.path.getmtime(stored) >= os.path.getmtime(local_cover)):
                            up_to_date.append(item["name"])
                            continue
                    except OSError:
                        pass    # 取不到时间戳就走正常导入流程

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
            "up_to_date_count": len(up_to_date),
            "force": bool(force),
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

    def diagnose(self, ctx: PatchContext | None = None) -> dict:
        """环境体检：一次性回答「为什么这台机器上用不了」。

        重点覆盖差异环境（虚拟飞牛 / 非标准安装 / 非 root）里最容易失效的假设：
        路径位置、可写权限、数据库结构、前端资源位置、封面库位置。
        返回结构化结果，可读也可贴给人看。
        """
        report: dict[str, Any] = {"checks": [], "conclusion": "", "fingerprint": {}}

        def add(name: str, ok: bool | None, detail: str, hint: str = "",
                level: str = "error") -> None:
            row = {"name": name, "ok": ok, "detail": detail}
            if hint:
                row["hint"] = hint
            if ok is False:
                row["level"] = level
            report["checks"].append(row)

        # ---- 1. 运行环境 ----
        import platform
        report["fingerprint"] = {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
            "is_root": os.geteuid() == 0 if hasattr(os, "geteuid") else None,
            "cwd": os.getcwd(),
        }
        # 内核版本：虚拟飞牛常与真实机不同，用于判断是否同一套目录布局
        for candidate in ("/etc/os-release", "/etc/fnos-release", "/proc/version"):
            try:
                p = Path(candidate)
                if p.is_file():
                    text = p.read_text(encoding="utf-8", errors="ignore")[:300]
                    report["fingerprint"][p.name] = text.strip().splitlines()[0][:120]
                    break
            except Exception:
                continue

        if hasattr(os, "geteuid"):
            is_root = os.geteuid() == 0
            add("以 root 运行", is_root,
                "当前 uid=%d" % os.geteuid(),
                "补丁需要写系统数据库与封面库，必须以 root 运行（manifest 已声明 run-as root）")

        # ---- 2. 关键路径 ----
        db_path = self._find_music_db(ctx)
        report["fingerprint"]["db_path"] = str(db_path) if db_path else None
        if db_path:
            add("找到 music.db", True, str(db_path))
        else:
            # 逐条探测并区分「不存在 / 权限不足」，否则会把权限问题误判成路径不匹配
            probe_lines = []
            blocked = []
            for cand in self.DB_CANDIDATES:
                usable, why = self._probe_path(cand)
                probe_lines.append(f"{cand} → {why or '可用'}")
                if why == "权限不足":
                    blocked.append(cand)
            add("找到 music.db", False,
                "；".join(probe_lines),
                ("这些路径因权限不足无法访问：非 root 运行时看不到音乐数据库，"
                 "请以 root 运行或通过应用中心启动（manifest 已声明 run-as root）"
                 if blocked else
                 "若虚拟飞牛把音乐数据装在别处，请把实际路径告知以便加入候选"))

        # ---- 2b. 实际目录结构 ----
        # 候选路径全落空时，光说「找不到」无法定位差异（虚拟机/非标准安装的布局不同）。
        # 这里只读一层、限定名字含 music/trim 的目录，既轻量又能直接看出真实布局。
        layout = self._scan_media_layout()
        report["fingerprint"]["layout"] = layout
        if layout:
            add("目录结构（定位实际路径用）", None,
                "；".join(f"{root} → {', '.join(entries)}" if entries else f"{root} → （无可读子目录）"
                          for root, entries in layout.items()))

        if db_path:
            add("music.db 可读", os.access(str(db_path), os.R_OK), str(db_path))
            # 数据库结构：虚拟飞牛的版本可能表结构不同
            try:
                with sqlite3.connect(str(db_path)) as conn:
                    tables = {r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    need = {"artist", "album", "track", "track_artist"}
                    missing = sorted(need - tables)
                    add("数据库表结构完整", not missing,
                        f"缺失：{missing}" if missing else f"含 {len(tables)} 张表，关键表齐备",
                        "虚拟飞牛若版本不同，表名可能变化；请提供上面列出的实际表名")

                    # 完整表清单与关键表字段：用于判断「歌词存哪张表」，
                    # 是设计增量同步（歌词/内嵌元数据）的前置信息。
                    report["fingerprint"]["all_tables"] = sorted(tables)
                    report["fingerprint"]["table_columns"] = {}
                    for tname in sorted(tables):
                        if any(k in tname.lower() for k in
                               ("lyric", "track", "album", "artist", "audio", "tag", "meta")):
                            try:
                                cols = sorted(r[1] for r in
                                              conn.execute(f"PRAGMA table_info({tname})"))
                                report["fingerprint"]["table_columns"][tname] = cols
                            except Exception:
                                continue
                    add("已列出全部表与关键字段", None,
                        f"表：{', '.join(sorted(tables))}",
                        "其中歌词相关表见 fingerprint.table_columns")
                    for table, col in (("artist", "cover_guid"), ("artist", "name")):
                        if table in tables:
                            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                            report["fingerprint"][f"{table}.columns"] = sorted(cols)
                            add(f"{table}.{col} 字段存在", col in cols,
                                f"{table} 字段：{sorted(cols)}",
                                "字段缺失说明数据库版本不匹配，需要适配")
            except Exception as exc:
                add("数据库可查询", False, f"{type(exc).__name__}: {exc}")
        else:
            add("数据库可查询", None, "跳过（未找到数据库）")

        cover_root = self._find_cover_root(ctx)
        report["fingerprint"]["cover_root"] = str(cover_root) if cover_root else None
        add("找到官方封面库", bool(cover_root),
            str(cover_root) if cover_root else "所有候选路径都不存在",
            "已尝试 /vol*/@appmeta/trim.music/cover/artist、"
            "/volume*/@appmeta/... 、/usr/local/apps/@appdata/... —— "
            "虚拟飞牛的多存储卷命名可能不同")
        if cover_root:
            add("封面库可写", os.access(str(cover_root), os.W_OK), str(cover_root),
                "无法写入时「应用封面」会失败")
            try:
                layers = [d.name for d in cover_root.iterdir() if d.is_dir()]
                report["fingerprint"]["cover_layers"] = len(layers)
                add("封面库有内容", len(layers) > 0,
                    f"{len(layers)} 个子目录", level="warning")
            except Exception as exc:
                add("封面库可列举", False, f"{type(exc).__name__}: {exc}")

        web_html = self._find_web_html(ctx)
        report["fingerprint"]["web_html"] = str(web_html) if web_html else None
        add("找到音乐前端 index.html", bool(web_html),
            str(web_html) if web_html else "所有候选路径都不存在",
            "找不到就无法注入按钮；虚拟飞牛的音乐应用安装位置可能不同")
        if web_html:
            add("音乐前端可写", os.access(str(web_html), os.W_OK), str(web_html),
                "无法写入时补丁无法注入【歌手管理】按钮")
            try:
                text = web_html.read_text(encoding="utf-8")
                injected = HTML_MARKER_START in text
                add("补丁已注入前端", injected,
                    "已注入" if injected else "未注入（补丁可能处于停用状态）",
                    level="warning")
            except Exception as exc:
                add("前端可读取", False, f"{type(exc).__name__}: {exc}")

        # ---- 3. 媒体目录（本地 artist.jpg 来源）----
        try:
            if db_path:
                with sqlite3.connect(str(db_path)) as conn:
                    row = conn.execute(
                        "SELECT af.path FROM audio_file af LIMIT 1").fetchone()
                    if row and row[0]:
                        sample = Path(row[0])
                        report["fingerprint"]["sample_audio"] = str(sample)
                        add("音频文件可访问", sample.exists(), str(sample),
                            "媒体目录未挂载或路径变化时，导入本地封面会全部跳过")
                    else:
                        add("媒体库有音频记录", False, "audio_file 表为空",
                            "虚拟飞牛若未挂载媒体库，本地封面导入无从进行", level="warning")
        except Exception as exc:
            add("媒体库探测", False, f"{type(exc).__name__}: {exc}")

        # ---- 4. 封面库实际写入探测 ----
        if cover_root:
            try:
                probe = cover_root / ".fntools-write-probe"
                probe.write_bytes(b"probe")
                probe.unlink()
                add("封面库实际可写", True, "已成功写入并删除探针文件")
            except Exception as exc:
                add("封面库实际可写", False, f"{type(exc).__name__}: {exc}",
                    "只读挂载或权限不足；这是「用不了」的最常见原因")

        failures = [c for c in report["checks"] if c.get("ok") is False]
        blockers = [c for c in failures if c.get("level") != "warning"]
        if not failures:
            report["conclusion"] = "环境自检通过：路径、权限、数据库结构均正常。"
        elif not blockers:
            report["conclusion"] = "环境基本可用，但存在告警项：" + "；".join(
                c["name"] for c in failures)
        else:
            report["conclusion"] = "环境存在阻断项：" + "；".join(
                c["name"] for c in blockers) + "。请把本报告完整提供以便修复。"
        report["ok"] = not blockers
        return report

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        # GET /diagnose: 环境体检（虚拟飞牛等异常环境用来自助定位问题）
        if path == "/diagnose" and method == "GET":
            try:
                return 200, {"ok": True, "data": self.diagnose(None)}
            except Exception as exc:
                logger.exception("音乐诊断失败")
                return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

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
            # 聚合多平台时精选 8 条：实测「周杰伦」聚合出 27 条、「Camel」34 条，
            # 一屏塞满周边账号反而找不到正主。指定单平台时不截断（用户已主动筛选来源）。
            results = search_all_sources(kw, platform=platform, limit=12,
                                         max_results=8 if platform == "all" else 0)
            return 200, {
                "ok": True,
                "keyword": kw,
                "total": len(results),
                "results": results,
            }

        # POST /scan-import-local: 一键扫描并导入所有本地 artist.jpg
        # body 可选 {"force": true} —— 忽略时间戳全量重导（强制刷新）
        if path == "/scan-import-local" and method == "POST":
            try:
                force = bool((body or {}).get("force"))
                res = self.scan_and_import_local_covers(force=force)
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

