"""飞牛音乐：歌手封面增强（支持本地 artist.jpg 关联导入、国内平台在线搜图与全端同步）。"""

from __future__ import annotations

from contextlib import closing
import glob
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import ssl
import subprocess
import tempfile
import threading
import time
from functools import wraps
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from clients import http_ipv4
from clients import secure_download as _secure_download
from core import store as _store
from core import backup as _backup
from core.backup import BackupManager
from core import env as _env
from core import log as _log
from .music_lyrics_refresh import LocalLyricsStore, LyricsRefreshError
from core.patch import (
    ApplyResult,
    Patch,
    PatchContext,
    PatchMeta,
    PatchStatus,
    register,
)

logger = logging.getLogger("FnTools.MusicArtistEnhancer")
_music_write_lock = threading.RLock()

# 重量级只读扫描（全库 stat + 每请求 8 路 ffprobe）的全局互斥与短时缓存：
# 连点或多个页面同时触发时，同一时间只跑一个，其余请求直接返回「扫描进行中」，
# 不会叠出几十个 ffprobe 进程把 NAS 压垮。
_heavy_scan_lock = threading.Lock()
_scan_cache_lock = threading.Lock()
_scan_cache: dict[tuple, tuple[float, tuple, int, dict]] = {}
#: 每次写入（刷新元数据 / 补年份）都递增，使缓存的扫描结果立即失效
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
                # 写入后曲库已变化：缓存的差异 / 空年份扫描结果作废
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
    """生成注入飞牛音乐 index.html 的加载器标签。

    FnTools 面板只提供 HTTP（默认 18080）。通过 HTTPS / FN Connect 打开飞牛音乐时：
      · 拼 https://<host>:18080 会因为面板不提供 TLS 而失败；
      · 改用 http:// 又会被浏览器当作混合内容拦截。
    因此 https 页面只在配置了面板 HTTPS 端口（例如自行反代）时才加载，否则不发请求、
    在 console 给出明确提示；脚本加载失败（onerror）同样只打印提示，不影响音乐页本身。
    脚本里的 API 地址由 document.currentScript.src 推导，跟随实际加载来源。
    """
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


SSL_CONTEXT = ssl.create_default_context()


def _setting_enabled(value: Any) -> bool:
    """兼容 CLI 写入的字符串布尔值，同时避免把 ``"false"`` 当成 True。"""
    return value in (True, 1, "true", "True", "1", "yes")


def _owner_for(target: Path) -> tuple[int, int] | None:
    """替换已有文件时沿用它的属主；新建文件时继承父目录的属主。

    服务以 root 运行：不处理的话，写回的 artist.jpg / 新封面都会变成 root 所有，
    媒体目录的原属主（SMB/其它应用账号）之后就改不动、删不掉这个文件了。
    """
    try:
        st = os.lstat(target)
        if stat.S_ISREG(st.st_mode):
            return st.st_uid, st.st_gid
    except FileNotFoundError:
        pass
    except OSError:
        return None
    try:
        st = os.stat(target.parent)
        return st.st_uid, st.st_gid
    except OSError:
        return None


def _apply_owner(path: Path, owner: tuple[int, int] | None) -> None:
    if owner is None or not hasattr(os, "chown"):
        return
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        st = os.lstat(path)
        if (st.st_uid, st.st_gid) != owner:
            os.chown(path, owner[0], owner[1])
    except PermissionError:
        if is_root:
            raise
        # 非 root 运行（测试 / 开发机）无权改属主：保持当前属主，不影响写入本身
        logger.debug(f"无法还原 {path.name} 的属主，保持当前属主")
    except OSError as exc:
        if is_root:
            raise
        logger.debug(f"还原 {path.name} 的属主失败：{exc}")


def _fsync_dir(directory: Path) -> None:
    try:
        dfd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def _ensure_dir_like_parent(directory: Path) -> Path:
    """创建封面子目录；新建的目录继承上级目录属主（与飞牛自己创建的保持一致）。"""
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
        # 先改属主再设权限：chown 可能清掉特殊权限位，顺序反过来会丢失 mode
        _apply_owner(tmp_path, owner)
        tmp_path.chmod(mode)
        os.replace(tmp_path, target)
        tmp_path = None
        _fsync_dir(target.parent)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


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


#: 歌手封面只接受这三种格式（飞牛音乐封面库与各端都能直接显示）
_IMAGE_MAGIC_TYPES = ("image/jpeg", "image/png", "image/webp")
_IMAGE_MAX_REDIRECTS = 3


def detect_image_type(data: bytes | None) -> str:
    """按魔数识别 JPEG / PNG / WEBP，返回 MIME；不是这三种返回空串。

    不信任响应头的 Content-Type：远端或用户上传的数据只要魔数不对就拒绝写盘，
    避免把 HTML 错误页、脚本或任意文件当成封面写进封面库 / 媒体目录。
    """
    if not data or len(data) < 12:
        return ""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def download_image(image_url: str, max_size_mb: int = 15) -> tuple[bytes, str]:
    """安全下载在线搜图结果（SSRF 防护）。

    image_url 来自网页请求体，不能直接交给 urlopen：
      · 只允许 http / https（file://、ftp:// 等一律拒绝 —— 否则可读本机任意文件）；
      · 酷狗等搜图源仍返回 http 头像，因此保留 http；
      · 复用 clients.secure_download 的校验：DNS 全部结果必须是公网地址、
        只允许 80/443 端口、不带账号密码，实际连接固定为本次校验的 IP（防 DNS 重绑定）；
      · 每跳重定向重新校验，跳数受限；流式累计大小上限；
      · 最后按魔数校验 JPEG / PNG / WEBP（secure_download 只认 PNG，所以下载循环在这里实现）。
    不做主机白名单：各平台 CDN 域名经常变化，过严会让搜图静默失效，公网校验 + 魔数已足够。
    """
    limit = max(1, int(max_size_mb)) * 1024 * 1024
    current = (image_url or "").strip()
    for _hop in range(_IMAGE_MAX_REDIRECTS + 1):
        scheme = urllib.parse.urlsplit(current).scheme.lower()
        if scheme not in ("http", "https"):
            raise ValueError("图片链接只支持 http / https")
        try:
            current, host, addresses = _secure_download._validate(current, allow_http=True)
        except _secure_download.DownloadError as exc:
            raise ValueError(str(exc)) from exc

        headers = dict(DEFAULT_HEADERS)
        headers["Accept"] = "image/jpeg,image/png,image/webp,image/*;q=0.8"
        if host.endswith("126.net") or host.endswith("163.com"):
            headers["Referer"] = "https://music.163.com/"
        elif host.endswith("gtimg.cn") or host.endswith("qq.com"):
            headers["Referer"] = "https://y.qq.com/"
        elif host.endswith("kugou.com"):
            headers["Referer"] = "http://www.kugou.com/"
        req = urllib.request.Request(current, headers=headers)
        try:
            opener = http_ipv4.build_pinned_opener(
                host, addresses, "", extra_handlers=[_secure_download._NoRedirect()])
            with opener.open(req, timeout=12) as resp:
                declared = resp.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > limit:
                    raise ValueError("图片超出大小限制")
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise ValueError("图片超出大小限制")
                    chunks.append(chunk)
                data = b"".join(chunks)
        except urllib.error.HTTPError as exc:
            try:
                if exc.code in (301, 302, 303, 307, 308):
                    location = exc.headers.get("Location") if exc.headers else None
                    if not location:
                        raise ValueError("图片重定向缺少目标地址") from exc
                    current = urllib.parse.urljoin(current, location)
                    continue
                raise ValueError(f"图片下载失败：HTTP {exc.code}") from exc
            finally:
                exc.close()
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise ValueError(f"图片下载失败：{type(exc).__name__}") from exc

        content_type = detect_image_type(data)
        if not content_type:
            raise ValueError("下载内容不是 JPEG / PNG / WEBP 图片，已拒绝")
        return data, content_type
    raise ValueError("图片重定向次数过多，已放弃")


# ---------------------------------------------------------------------------
# 补丁主类
# ---------------------------------------------------------------------------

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
        if head.startswith(b"\xff\xd8") or head.startswith(b"\x89PNG") or head.startswith(b"RIFF") or head.startswith(b"GIF8"):
            return True
        return False
    except Exception:
        return False


@register
class MusicArtistEnhancer(Patch):
    """飞牛音乐网页加载器 + 音乐功能的共享实现（内部补丁，面板不直接展示）。

    音乐功能已拆成「歌手封面 / 曲目信息同步 / 歌手列表净化」三个独立补丁
    （见 patches/music_features.py）。本类只负责一件会改文件的事：
    在飞牛音乐 index.html 注入加载器脚本。它是该文件**唯一**的写入方，
    由需要网页脚本的功能按需启停（sync_web_loader），避免多个补丁写同一文件、
    回滚互相覆盖。其余数据库 / 封面 / 元数据能力作为共享服务，
    接口地址保持 /api/patch-custom/music-artist-enhancer/* 不变。
    """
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
        # 未传上下文时同样读取配置里的覆盖路径：共享服务（写库、写封面）与
        # 补丁检查必须指向同一个文件，否则测试或自定义路径会落到系统默认库上。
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
        # 未传上下文时同样读取配置里的覆盖路径：共享服务（写库、写封面）与
        # 补丁检查必须指向同一个文件，否则测试或自定义路径会落到系统默认库上。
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
        # 未传上下文时同样读取配置里的覆盖路径：共享服务（写库、写封面）与
        # 补丁检查必须指向同一个文件，否则测试或自定义路径会落到系统默认库上。
        override = (ctx.settings if ctx else _store.CONFIG.all()).get("web_html")
        if override:
            p = Path(override)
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

    _MARKER_BLOCK = re.compile(
        rf"{re.escape(HTML_MARKER_START)}.*?{re.escape(HTML_MARKER_END)}", re.DOTALL
    )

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
        """受管写入音乐网页入口：有备份管理器时登记备份，并始终原子替换。"""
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

    # -----------------------------------------------------------------------
    # 本地歌手目录与 artist.jpg 关联算法
    # -----------------------------------------------------------------------

    @staticmethod
    def _connect_ro(db_path: Path, *, timeout: float = 10.0) -> sqlite3.Connection:
        return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro",
                               uri=True, timeout=timeout)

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

    @staticmethod
    def _match_artist_dir(name: str, paths: list[str]) -> str:
        """在歌手的曲目路径里找「目录名 == 歌手名」的目录（规范化后精确相等）。

        只认两种布局：<歌手>/<专辑>/<曲目> 与 <歌手>/<曲目>。
        以前是「目录名包含歌手名，或者干脆退回上一级目录」—— 客串曲目、合辑、
        「A & B」这类多歌手目录都会被当成该歌手的目录，导入时读到别人的 artist.jpg，
        在线换图时还会把 artist.jpg 写进别人的文件夹。现在匹配不到就返回空串，
        调用方据此跳过本地导入与写回。
        """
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
        """关联 artist 表与 audio_file 表，探测每个歌手在磁盘上的媒体目录和本地封面文件。"""
        c = conn.cursor()
        artists: dict[int, dict] = {}
        paths_by_artist: dict[int, list[str]] = {}

        def collect(rows) -> None:
            for aid, guid, name, cover_guid, path in rows:
                item = artists.get(aid)
                if item is None:
                    item = artists[aid] = {
                        "id": aid,
                        "guid": guid,
                        "name": name,
                        "cover_guid": cover_guid or "",
                        "db_cover_guid": cover_guid,
                        "sample_path": path or "",
                        "artist_dir": "",
                        "local_cover": "",
                    }
                if path:
                    paths_by_artist.setdefault(aid, []).append(path)

        # 取歌手的全部曲目路径而不是任意一条样本：样本恰好是客串曲目时，
        # 只看它会错过歌手自己的目录（或误认成别人的目录）。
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

        # 补充从 album_artist 关联的歌手（含没有在 track_artist 出现的），
        # 其专辑曲目路径同样作为目录匹配的候选。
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

            # 歌手名为空时无从判断目录归属，直接跳过（不导入、不写回）
            if not (item.get("name") or "").strip():
                continue
            artist_dir = self._match_artist_dir(item["name"], paths_by_artist.get(aid, []))
            item["artist_dir"] = artist_dir
            if not artist_dir:
                continue

            # 寻找封面文件（要求为真实合法图片格式，过滤损坏占位文件）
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
        """扫描并导入本地 artist.jpg。

        增量语义（解决「第三方工具改了封面，这里不动」的问题）：
          · 默认：仅当本地 artist.jpg 比封面库中的现有封面**更新**时才重新导入，
            既能同步外部改动，又不会每次把全库重导一遍；
          · `force=True`：忽略时间戳，全部重新导入 —— 供「强制刷新」按钮使用
            （应对时间戳没变但内容被替换、或上次导入中断等情况）。
        """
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

        conn = self._connect_ro(db_path, timeout=10.0)
        try:
            artists_map = self._collect_artists_with_dirs(conn)
        finally:
            conn.close()
        expected_guid = str(artist_guid).strip() if artist_guid is not None and str(artist_guid).strip() else None
        if artist_id is not None:
            if artist_id not in artists_map:
                raise ValueError(f"歌手 ID {artist_id} 不存在")
            if expected_guid is not None and artists_map[artist_id].get("guid") != expected_guid:
                raise ValueError("歌手身份已变化，请刷新列表后重试")
            artists_map = {artist_id: artists_map[artist_id]}
        imported = []
        skipped = []
        up_to_date = []
        pending: list[dict] = []

        # 第一阶段：在任何写事务之外读本地图片、原子写入封面库文件。
        # 以前整库导入把全部文件 IO 包在一个写事务里，数千位歌手时会长时间锁住
        # music.db，飞牛音乐自己的写入因此超时。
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
                # 读取图片并生成稳定的 cover_guid（拒绝符号链接与 FIFO）
                data = _read_regular_nofollow(local_cover, max_bytes=25 * 1024 * 1024)
                if not data or len(data) < 24:
                    continue

                # 稳定 GUID 算法：结合歌手名与图片数据哈希
                digest = hashlib.md5(f"{item['name']}:{hashlib.md5(data).hexdigest()[:16]}".encode("utf-8")).hexdigest()
                cover_guid = digest

                # 写入官方封面目录: cover/artist/<guid[:2]>/<guid>（原子替换，不留半截文件）
                target_dir = _ensure_dir_like_parent(cover_root / cover_guid[:2])
                _atomic_write_image(target_dir / cover_guid, data)
                pending.append({
                    "id": aid,
                    "guid": item.get("guid"),
                    "name": item["name"],
                    "cover_guid": cover_guid,
                    "db_cover_guid": item.get("db_cover_guid"),
                    "file": local_cover,
                })
            except Exception as e:
                logger.warning(f"导入歌手 {item['name']} 本地封面失败: {e}")

        # 第二阶段：短事务分批 CAS 更新数据库（每批 50 条提交一次），
        # 严格校验 id + guid + 预读 cover_guid 恰好命中 1 行，避免并发替换/删行误挂到其他歌手。
        replaced: set[str] = set()
        conflicts: list[dict] = []
        if pending:
            conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
            try:
                for start in range(0, len(pending), 50):
                    batch = pending[start:start + 50]
                    batch_imported: list[dict] = []
                    batch_replaced: set[str] = set()
                    batch_conflicts: list[dict] = []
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
                                    "id": entry["id"],
                                    "name": entry["name"],
                                    "cover_guid": entry["cover_guid"],
                                    "file": entry["file"],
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
                        # 这一批没写进库：刚写的封面文件若没有其他引用就一并清掉
                        replaced.update(e2["cover_guid"] for e2 in batch)
                removed = self._remove_unreferenced_covers(conn, cover_root, replaced)
            finally:
                conn.close()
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

    _SAFE_COVER_GUID = re.compile(r"[A-Za-z0-9_-]{8,128}")

    @classmethod
    def _remove_unreferenced_covers(cls, conn: sqlite3.Connection, cover_root: Path,
                                    guids) -> list[str]:
        """删除换图后不再被任何记录引用的旧封面文件，返回已删除的 GUID。

        以前每换一次图就在封面库多留一个文件，只增不减。这里只删同时满足下列条件的文件：
          · GUID 是安全的文件名（不含路径分隔符等，防目录穿越）；
          · 库里所有带 cover_guid 列的表都没有再引用它；
          · 磁盘上是 cover_root/<前两位>/<GUID> 的普通文件（不跟随符号链接）。
        任何一步无法确认（如读表结构失败）就整体跳过，宁可多留文件也不误删。
        本地 artist.jpg 的恢复点由 core/backup 管理，不在这里清理。
        """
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
            # 逐个封面在极短的 BEGIN IMMEDIATE 事务内完成「全表零引用复验 + unlink」，
            # 阻止其他连接在引用检查与删文件之间写入对该 cover_guid 的新引用。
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
        """保存并同步单张歌手封面（来自在线搜图或本地上传）。"""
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

        # 0. 在网络下载前先读取目标歌手身份快照（id + guid + cover_guid），
        #    避免下载耗时期间同一 id 被替换为其他歌手后误将旧图挂到新歌手。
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

        # 1. 准备图片数据（锁外执行网络下载，不阻塞全局操作锁）
        if not image_bytes:
            image_bytes, _ = download_image(image_url)

        if not image_bytes:
            raise ValueError("图片数据为空")
        # 写封面库 / 媒体目录之前统一按魔数校验（在线下载与 base64 上传都走这里）
        if not detect_image_type(image_bytes):
            raise ValueError("图片不是 JPEG / PNG / WEBP 格式，已拒绝写入")

        save_local = bool(save_local) and _setting_enabled(
            _store.CONFIG.get("save_local_artist_jpg", True))

        # 统一全局锁顺序：OPERATIONS -> _music_write_lock（下载图片已在锁外完成），
        # 避免与补丁启停（先持 OPERATIONS 再取 _music_write_lock）发生 ABBA 死锁。
        with _backup.OPERATIONS, _music_write_lock, closing(sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)) as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, guid, name, cover_guid FROM artist WHERE id = ?", (snap_id,))
            row = cur.fetchone()
            if not row:
                raise RuntimeError("歌手记录已发生变化或被删除，已取消本次封面写入")

            aid, guid, name, old_cover_guid = row
            if guid != snap_guid or old_cover_guid != snap_cover_guid:
                raise RuntimeError("歌手记录在封面准备期间已发生变化，已取消本次封面写入")

            # 生成新 cover_guid
            cover_guid = hashlib.md5(
                f"{name}:{time.time_ns()}:{os.urandom(8).hex()}".encode("utf-8")
            ).hexdigest()
            target_dir = _ensure_dir_like_parent(cover_root / cover_guid[:2])
            target_file = target_dir / cover_guid

            # 写本地媒体文件前先留恢复点。原文件权限只会收紧，不临时 chmod 0666。
            # 只写回「目录名与歌手名一致」的歌手目录（见 _match_artist_dir）：
            # 客串歌手、多歌手合集目录匹配不到，直接跳过，不会写进别人的文件夹。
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

            # 新封面已生效：旧封面文件若不再被任何记录引用就删掉，避免封面库只增不减
            removed_old = []
            if old_cover_guid and old_cover_guid != cover_guid:
                removed_old = self._remove_unreferenced_covers(conn, cover_root, {old_cover_guid})

        return {
            "ok": True,
            "id": aid,
            "name": name,
            "cover_guid": cover_guid,
            "saved_local_path": saved_local_path,
            "local_backup_id": local_backup.record.backup_id if local_backup else None,
            "removed_old_cover": bool(removed_old),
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
            with closing(self._connect_ro(db_path, timeout=5.0)) as conn:
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*) FROM artist")
                total = cur.fetchone()[0]

                # 新版逐行变更日志与旧版全表快照都表示有待还原的操作。
                cur.execute("""SELECT name FROM sqlite_master WHERE type='table'
                               AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist')
                               LIMIT 1""")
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

    @staticmethod
    def _db_rows(cur: sqlite3.Cursor, table: str, where: str = "",
                 args: tuple = ()) -> list[dict]:
        # table/where 仅由本类中的常量调用，不接受请求参数。
        cur.execute(f"SELECT * FROM {table} {where} ORDER BY rowid", args)
        return [dict(row) for row in cur.fetchall()]

    @staticmethod
    def _insert_db_row(cur: sqlite3.Cursor, table: str, row: dict) -> None:
        names = list(row)
        quoted = ", ".join('"' + name.replace('"', '""') + '"' for name in names)
        placeholders = ", ".join("?" for _ in names)
        cur.execute(f"INSERT INTO {table} ({quoted}) VALUES ({placeholders})",
                    tuple(row[name] for name in names))

    @staticmethod
    def _journal(cur: sqlite3.Cursor, kind: str, key: str,
                 before: Any, after: Any) -> None:
        cur.execute(
            "INSERT INTO _fntools_align_journal (kind, row_key, before_json, after_json)"
            " VALUES (?, ?, ?, ?)",
            (kind, key, json.dumps(before, ensure_ascii=False),
             json.dumps(after, ensure_ascii=False)),
        )

    @staticmethod
    def _row_identity(row: dict) -> dict:
        # 官方库的 GUID 不随元数据编辑变化；旧结构没有 GUID 时保守核对整行。
        if row.get("guid"):
            return {"id": row["id"], "guid": row["guid"]}
        return dict(row)

    def _require_identity(self, cur: sqlite3.Cursor, table: str, identity: dict) -> None:
        rows = self._db_rows(cur, table, "WHERE id = ?", (identity["id"],))
        if len(rows) != 1 or any(rows[0].get(k) != v for k, v in identity.items()):
            raise ValueError(f"{table} 记录身份已变化，保留待还原记录")

    def align_album_artists(self) -> dict:
        """只记录并改动本次涉及的行，之后新增的媒体库数据不属于还原范围。"""
        db_path = self._find_music_db()
        if not db_path:
            raise RuntimeError("未检测到飞牛音乐数据库")

        with _backup.OPERATIONS, _music_write_lock, closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            conn.execute("BEGIN IMMEDIATE")
            # 旧版全表快照无法安全自动还原，但可以保留为历史备份；本次改动
            # 使用新的逐行 journal 单独记录。只有尚未处理的新版 journal 才阻止重跑。
            cur.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                           AND name = '_fntools_align_journal' LIMIT 1""")
            if cur.fetchone():
                return {"ok": False, "error": "已有待还原的歌手对齐记录，请先还原后再对齐"}

            cur.execute("""CREATE TABLE _fntools_align_journal (
                           kind TEXT NOT NULL, row_key TEXT NOT NULL,
                           before_json TEXT NOT NULL, after_json TEXT NOT NULL,
                           PRIMARY KEY (kind, row_key))""")

            # 先记录本次补齐的专辑艺术家。旧实现把补齐操作放在备份之前，
            # 导致还原时无法识别这些新增行。
            cur.execute("""
                SELECT a.id, MIN(ta.artist_id)
                FROM album a
                JOIN track t ON t.album_id = a.id
                JOIN track_artist ta ON ta.track_id = t.id
                WHERE a.id NOT IN (SELECT DISTINCT album_id FROM album_artist)
                GROUP BY a.id
                HAVING COUNT(DISTINCT ta.artist_id) = 1
            """)
            fill_rows = [(r[0], r[1]) for r in cur.fetchall()]
            for aid, artist_id in fill_rows:
                cur.execute("SELECT id FROM track WHERE album_id = ? ORDER BY id", (aid,))
                track_ids = [r[0] for r in cur.fetchall()]
                cur.execute(
                    "INSERT OR IGNORE INTO album_artist (album_id, artist_id, artist_order) VALUES (?, ?, 0)",
                    (aid, artist_id),
                )
                if cur.rowcount:
                    added = self._db_rows(cur, "album_artist",
                                          "WHERE album_id = ? AND artist_id = ?",
                                          (aid, artist_id))[0]
                    self._journal(cur, "album_artist", f"{aid}:{artist_id}",
                                  {"track_ids": track_ids,
                                   "album_identity": self._row_identity(
                                       self._db_rows(cur, "album", "WHERE id = ?", (aid,))[0]),
                                   "artist_identity": self._row_identity(
                                       self._db_rows(cur, "artist", "WHERE id = ?", (artist_id,))[0]),
                                   "track_identities": [self._row_identity(row) for row in
                                       self._db_rows(cur, "track", "WHERE album_id = ?", (aid,))]}, added)

            cur.execute("""
                SELECT t.id, a.id
                FROM track t
                JOIN album a ON t.album_id = a.id
                WHERE EXISTS (SELECT 1 FROM album_artist aa WHERE aa.album_id = a.id)
                  AND (
                      EXISTS (
                          SELECT 1 FROM track_artist ta
                          WHERE ta.track_id = t.id
                            AND ta.artist_id NOT IN
                                (SELECT aa.artist_id FROM album_artist aa WHERE aa.album_id = a.id)
                      )
                      OR (
                          (SELECT COUNT(*) FROM track_artist ta WHERE ta.track_id = t.id) !=
                          (SELECT COUNT(*) FROM album_artist aa WHERE aa.album_id = a.id)
                      )
                  )
            """)
            tracks_to_align = [(r[0], r[1]) for r in cur.fetchall()]
            cur.execute("SELECT album_id, artist_id, artist_order FROM album_artist ORDER BY album_id, artist_order")
            album_artists_map: dict[int, list[tuple[int, int]]] = {}
            for aid, artist_id, order in cur.fetchall():
                album_artists_map.setdefault(aid, []).append((artist_id, order))

            # 写前校验 track_artist 表结构：新增无默认值 NOT NULL 非主键列时拒绝写入，防删空关联
            ta_cols = cur.execute("PRAGMA table_info(track_artist)").fetchall()
            ta_names = {row[1] for row in ta_cols}
            required_ta = {"track_id", "artist_id", "artist_order"}
            if not required_ta.issubset(ta_names):
                raise RuntimeError("track_artist 表缺少必要列，已中止净化以防破坏曲目关联")
            extra_required = [
                row[1] for row in ta_cols
                if row[1] not in required_ta and int(row[3] or 0) == 1
                and row[4] is None and int(row[5] or 0) == 0
            ]
            if extra_required:
                raise RuntimeError(
                    f"track_artist 表存在未兼容的必填列（{', '.join(extra_required)}），已中止净化"
                )

            aligned_count = 0
            detached_artist_ids: set[int] = set()
            for tid, aid in tracks_to_align:
                target_artists = album_artists_map.get(aid)
                if not target_artists:
                    continue
                before = self._db_rows(cur, "track_artist", "WHERE track_id = ?", (tid,))
                artist_ids = {row["artist_id"] for row in before} | {artist_id for artist_id, _order in target_artists}
                identities = {str(artist_id): self._row_identity(
                    self._db_rows(cur, "artist", "WHERE id = ?", (artist_id,))[0])
                    for artist_id in sorted(artist_ids)}
                track_identity = self._row_identity(
                    self._db_rows(cur, "track", "WHERE id = ?", (tid,))[0])
                detached_artist_ids.update(row["artist_id"] for row in before)
                cur.execute("DELETE FROM track_artist WHERE track_id = ?", (tid,))
                seen_pairs: set[int] = set()
                expected_pairs: list[tuple[int, int]] = []
                for artist_id, order in target_artists:
                    if artist_id in seen_pairs:
                        continue
                    seen_pairs.add(artist_id)
                    expected_pairs.append((artist_id, order))
                    cur.execute(
                        "INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (?, ?, ?)",
                        (tid, artist_id, order),
                    )
                after = self._db_rows(cur, "track_artist", "WHERE track_id = ?", (tid,))
                actual_pairs = [(row["artist_id"], row["artist_order"]) for row in
                                sorted(after, key=lambda r: (r["artist_order"], r["artist_id"]))]
                expected_sorted = sorted(expected_pairs, key=lambda pair: (pair[1], pair[0]))
                if actual_pairs != expected_sorted:
                    raise RuntimeError(f"曲目 {tid} 关联写入校验失败，已整笔回滚以防删空关联")
                self._journal(cur, "track_artist", str(tid),
                              {"rows": before, "track_identity": track_identity,
                               "artist_identities": identities}, after)
                aligned_count += 1

            # 只清理本次对齐真正移走关联的歌手，保留原本就在库中但
            # 尚未关联曲目的歌手（可能是扫描中的新数据）。
            removed_artists = []
            for artist_id in sorted(detached_artist_ids):
                cur.execute("""SELECT id, name FROM artist WHERE id = ?
                               AND id NOT IN (SELECT artist_id FROM album_artist)
                               AND id NOT IN (SELECT artist_id FROM track_artist)""",
                            (artist_id,))
                row = cur.fetchone()
                if row:
                    removed_artists.append({"id": row[0], "name": row[1]})
            for item in removed_artists:
                aid = item["id"]
                before = self._db_rows(cur, "artist", "WHERE id = ?", (aid,))[0]
                self._journal(cur, "artist", str(aid), before, None)
                cur.execute("DELETE FROM artist WHERE id = ?", (aid,))

            cur.execute("SELECT COUNT(*) FROM _fntools_align_journal")
            if cur.fetchone()[0] == 0:
                cur.execute("DROP TABLE _fntools_align_journal")
            conn.commit()
            cur.execute("SELECT COUNT(*) FROM artist")
            return {
                "ok": True,
                "aligned_tracks_count": aligned_count,
                "removed_artists_count": len(removed_artists),
                "removed_artists": removed_artists,
                "total_artists_now": cur.fetchone()[0],
            }

    def revert_album_artists(self) -> dict:
        """仅撤销本次对齐记录的行；外部改动冲突时保留日志供人工处理。"""
        db_path = self._find_music_db()
        if not db_path:
            raise RuntimeError("未检测到飞牛音乐数据库")

        with _backup.OPERATIONS, _music_write_lock, closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute("""SELECT name FROM sqlite_master WHERE type='table'
                           AND name IN ('_fntools_align_journal', '_fntools_backup_track_artist')""")
            tables = {r[0] for r in cur.fetchall()}
            if "_fntools_align_journal" not in tables:
                if "_fntools_backup_track_artist" in tables:
                    return {
                        "ok": False,
                        "error": "检测到旧版全表快照。它无法区分对齐后新增的数据，已拒绝自动覆盖；请先备份 music.db 并人工核对。",
                    }
                return {"ok": False, "error": "未发现待还原的歌手对齐记录"}

            conn.execute("BEGIN IMMEDIATE")
            cur.execute("SELECT kind, row_key, before_json, after_json FROM _fntools_align_journal")
            entries = [(r["kind"], r["row_key"], json.loads(r["before_json"]),
                        json.loads(r["after_json"])) for r in cur.fetchall()]
            restored = 0
            skipped: list[dict[str, str]] = []
            unresolved_artists: set[int] = set()
            original_artists = {int(key): self._row_identity(before)
                                for kind, key, before, _after in entries if kind == "artist"}
            # 先恢复可能被删的歌手，再恢复曲目关联，最后清理新补的专辑关联。
            for kind in ("artist", "track_artist", "album_artist"):
                for entry_kind, key, before, after in entries:
                    if entry_kind != kind:
                        continue
                    cur.execute("SAVEPOINT fntools_revert_row")
                    try:
                        if kind == "artist":
                            current = self._db_rows(cur, "artist", "WHERE id = ?", (int(key),))
                            if not current:
                                self._insert_db_row(cur, "artist", before)
                            elif current != [before]:
                                raise ValueError("歌手 ID 已由其他数据占用")
                        elif kind == "track_artist":
                            # 兼容旧版列表日志；新版额外核对主体和每位歌手的稳定身份。
                            if isinstance(before, dict):
                                self._require_identity(cur, "track", before["track_identity"])
                                artist_identities = before["artist_identities"]
                                for identity in artist_identities.values():
                                    self._require_identity(cur, "artist", identity)
                                before = before["rows"]
                            else:
                                artist_identities = {}
                            for row in before:
                                artist_id = row["artist_id"]
                                if artist_id in unresolved_artists:
                                    raise ValueError("关联歌手还原尚未完成")
                                identity = artist_identities.get(str(artist_id)) or original_artists.get(artist_id)
                                if identity:
                                    self._require_identity(cur, "artist", identity)
                            cur.execute("SELECT 1 FROM track WHERE id = ?", (int(key),))
                            if not cur.fetchone():
                                raise ValueError("曲目已被删除")
                            current = self._db_rows(cur, "track_artist",
                                                    "WHERE track_id = ?", (int(key),))
                            if current == after:
                                cur.execute("DELETE FROM track_artist WHERE track_id = ?", (int(key),))
                                for row in before:
                                    self._insert_db_row(cur, "track_artist", row)
                            elif current != before:
                                raise ValueError("曲目歌手关联在对齐后又被修改")
                        else:
                            album_id, artist_id = (int(part) for part in key.split(":"))
                            current = self._db_rows(cur, "album_artist",
                                                    "WHERE album_id = ? AND artist_id = ?",
                                                    (album_id, artist_id))
                            if current == [after]:
                                if "album_identity" in before:
                                    self._require_identity(cur, "album", before["album_identity"])
                                    self._require_identity(cur, "artist", before["artist_identity"])
                                    for identity in before["track_identities"]:
                                        self._require_identity(cur, "track", identity)
                                cur.execute("SELECT id FROM track WHERE album_id = ? ORDER BY id",
                                            (album_id,))
                                track_ids = [r[0] for r in cur.fetchall()]
                                if track_ids != before["track_ids"]:
                                    raise ValueError("专辑在对齐后新增或删除了曲目")
                                if track_ids:
                                    placeholders = ",".join("?" for _ in track_ids)
                                    cur.execute(
                                        "SELECT 1 FROM _fntools_align_journal "
                                        "WHERE kind = 'track_artist' AND row_key IN ("
                                        + placeholders + ") LIMIT 1",
                                        tuple(str(tid) for tid in track_ids),
                                    )
                                    if cur.fetchone():
                                        raise ValueError("关联曲目的歌手还原尚未完成")
                                cur.execute("DELETE FROM album_artist WHERE album_id = ? AND artist_id = ?",
                                            (album_id, artist_id))
                            elif current:
                                raise ValueError("专辑艺术家关联在对齐后又被修改")

                        cur.execute("DELETE FROM _fntools_align_journal WHERE kind = ? AND row_key = ?",
                                    (kind, key))
                        cur.execute("RELEASE SAVEPOINT fntools_revert_row")
                        restored += 1
                    except (ValueError, sqlite3.Error) as exc:
                        cur.execute("ROLLBACK TO SAVEPOINT fntools_revert_row")
                        cur.execute("RELEASE SAVEPOINT fntools_revert_row")
                        if kind == "artist":
                            unresolved_artists.add(int(key))
                        skipped.append({"kind": kind, "id": key, "reason": str(exc)})

            cur.execute("SELECT COUNT(*) FROM _fntools_align_journal")
            pending = cur.fetchone()[0]
            if pending == 0:
                cur.execute("DROP TABLE _fntools_align_journal")
            conn.commit()
            cur.execute("SELECT COUNT(*) FROM artist")
            return {
                "ok": pending == 0,
                "message": "歌手对齐已还原" if pending == 0 else "部分条目有后续改动，已保留待还原记录",
                "restored_count": restored,
                "pending_count": pending,
                "skipped": skipped,
                "total_artists_now": cur.fetchone()[0],
            }

    # -----------------------------------------------------------------------
    # REST API 处理器
    # -----------------------------------------------------------------------

    # ---- 元数据差异检测（只读）------------------------------------------------
    #
    # 为什么需要它：飞牛的「扫描音乐库」只做**文件系统 ↔ 数据库的增删对比** ——
    # 文件不在库就新建解析、文件消失就删记录，而**已入库的文件一律跳过重新解析**。
    # 因此用外部软件改完内嵌标签（歌手 / 风格 / 专辑…）后，无论点多少次扫描，
    # 界面都还是旧值。这是 NAS 上实测确认的行为，不是配置问题：
    #   · 把一个新文件放进库 → 扫描后正确入库，标签读对了；
    #   · 把它的标签改掉（连文件大小一起变）→ 再扫描，库里仍是旧值；
    #   · 删掉文件 → 再扫描，记录被正确清理。
    # 判据与 size / hash / mtime 都无关，只看「这个路径是否已经入过库」。
    #
    # 所以刷新元数据只能绕开扫描：先让差异可见（本方法），
    # 再由用户决定是否对选中的曲目执行刷新。本方法**只读**，不改任何数据。

    @staticmethod
    def _extract_audio_year(tags: dict[str, str]) -> str:
        """只从歌曲自身的年份/日期标签提取年份，不用评论、版权或路径推断。"""
        def find_year(value: str) -> str:
            # 兼容 2019、2019-03-01 与紧凑写法 20190301。
            match = re.search(r"(?<!\d)(\d{4})(?:\d{4})?(?!\d)", str(value or ""))
            if not match:
                return ""
            year = int(match.group(1))
            return str(year) if 1000 <= year <= 2099 else ""

        normalized = {
            re.sub(r"[^a-z0-9]", "", str(key).lower()): str(value).strip()
            for key, value in tags.items()
        }
        # 所有候选都必须是歌曲文件中的时间字段。YEAR 与飞牛首次入库读取的
        # 字段一致，必须最先采用；否则再版专辑的 ORIGINALYEAR 会与库内年份冲突。
        # 通用 DATE 是 FLAC/Vorbis 的标准时间字段，FN Music 漏读，本工具补读。
        for key in ("year", "releaseyear", "releasedate",
                    "originalyear", "originaldate", "date",
                    "recordingdate", "creationtime"):
            year = find_year(normalized.get(key, ""))
            if year:
                return year
        return ""

    def _read_audio_tags(self, path: str) -> dict[str, Any]:
        """用 ffprobe 读取音频文件的常用标签；读不到时返回空字典（不抛异常）。"""
        try:
            before = LocalLyricsStore.file_signature(Path(path))
            out = subprocess.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
                capture_output=True, text=True, timeout=20,
            )
            if out.returncode or before != LocalLyricsStore.file_signature(Path(path)):
                return {}
            payload = json.loads(out.stdout or "{}")
            tag_sets = [(payload.get("format") or {}).get("tags") or {}]
            tag_sets.extend(s.get("tags") or {} for s in payload.get("streams", [])
                            if s.get("codec_type") == "audio")
        except Exception:
            return {}
        low = {}
        for tag_set in tag_sets:
            for key, value in tag_set.items():
                low.setdefault(str(key).lower(), str(value).strip())

        def pick(*names: str) -> str:
            for n in names:
                if low.get(n):
                    return low[n]
            return ""

        # MP3 的 USLT 经 ffprobe 通常是 lyrics-eng，而非固定的 lyrics 键。
        # 多语言/描述歌词只有内容相同时才能合并，不能任意选择其中一份。
        lyric_values = list(dict.fromkeys(
            str(value).strip() for tag_set in tag_sets for raw_key, value in tag_set.items()
            if str(value).strip() and (
                (key := str(raw_key).lower()).startswith("lyrics-") or
                re.sub(r"[^a-z0-9]", "", key) in
                ("lyrics", "unsyncedlyrics", "syncedlyrics")
            )
        ))
        return {
            "title": pick("title"),
            "artist": pick("artist", "album_artist"),
            "album": pick("album"),
            "genre": pick("genre"),
            "year": self._extract_audio_year(low),
            "lyrics": lyric_values[0] if len(lyric_values) == 1 else (None if lyric_values else ""),
            "_lyrics_issue": "内嵌歌词有多份不同内容，无法确定更新来源，已保留原值" if len(lyric_values) > 1 else "",
            "_audio_signature": before,
        }

    def _local_lyrics_store(self, db_path: Path) -> LocalLyricsStore | None:
        """歌词与主库分开存放；只使用现有分片目录，不创建官方数据库。"""
        roots = [Path("/var/apps/trim.music/meta/lyric-sqlite")]
        # 同时覆盖安装于其他卷的标准布局。
        for parent in db_path.resolve().parents:
            if parent.name == "@appdata":
                roots.append(parent.parent / "@appmeta/trim.music/lyric-sqlite")
                break
        for root in roots:
            if root.is_dir():
                return LocalLyricsStore(db_path, root, _env.BACKUP_DIR / "music-lyrics")
        return None

    def scan_lyrics_import_candidates(self, cursor: int, limit: int) -> dict:
        db_path = self._find_music_db()
        if not db_path:
            return {"error": "未找到飞牛音乐数据库"}
        return LocalLyricsStore.list_import_candidates(db_path, cursor=cursor, limit=limit)

    def _read_audio_year(self, path: str) -> str:
        """只读取音频文件的时间字段，避免年份修复依赖其他标签。"""
        time_fields = (
            "year,releaseyear,originalyear,releasedate,originaldate,"
            "date,recordingdate,creationtime"
        )
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json",
                 "-show_entries", f"format_tags={time_fields}", path],
                capture_output=True, text=True, timeout=20,
            )
            tags = (json.loads(out.stdout or "{}").get("format") or {}).get("tags") or {}
            return self._extract_audio_year(tags)
        except Exception:
            return ""

    @staticmethod
    def _year_is_missing(value: Any) -> bool:
        return value is None or str(value).strip() in ("", "0")

    def get_track_ingest_watermark(self) -> dict:
        """返回当前最大曲目 ID，供网页扫描前记录新入库边界。"""
        db_path = self._find_music_db()
        if not db_path:
            return {"error": "未找到飞牛音乐数据库"}
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute("SELECT COALESCE(MAX(CAST(id AS INTEGER)), 0) FROM track").fetchone()
        finally:
            conn.close()
        return {"max_track_id": int(row[0] or 0)}

    def scan_missing_years(self, after_id: int | None = None) -> dict:
        """只读扫描曲库中年份为空、且歌曲时间字段能提供年份的曲目。"""
        started = time.time()
        db_path = self._find_music_db()
        if not db_path:
            return {"error": "未找到飞牛音乐数据库"}

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            query = """
                SELECT t.guid, t.title, t.year, af.path
                FROM track t JOIN audio_file af ON af.id = t.audio_file_id
                WHERE (t.year IS NULL OR t.year = 0 OR trim(CAST(t.year AS TEXT)) = '')
            """
            params: tuple[Any, ...] = ()
            if after_id is not None:
                query += " AND CAST(t.id AS INTEGER) > ?"
                params = (int(after_id),)
            query += " ORDER BY t.title"
            rows = conn.execute(query, params).fetchall()
        finally:
            conn.close()

        years: list[str] = [""] * len(rows)
        if rows:
            with ThreadPoolExecutor(max_workers=8) as pool:
                years = list(pool.map(self._read_audio_year, [r["path"] for r in rows]))

        items = []
        for row, year in zip(rows, years):
            if year and row["guid"]:
                items.append({"guid": row["guid"], "title": row["title"], "year": year})
        return {
            "checked": len(rows),
            "with_time_year": len(items),
            "without_time_year": len(rows) - len(items),
            "elapsed_ms": int((time.time() - started) * 1000),
            "items": items,
        }

    @staticmethod
    def _same_names(db_value: str, file_value: str) -> bool:
        """比对人名/风格这类多值字段。

        顺序不比：飞牛库里的 group_concat 不保证顺序，而库里艺术家顺序
        只影响展示，把它算成差异会大量误报。分隔符也统一按 `/` 处理。
        """
        def norm(text: str) -> list[str]:
            parts = re.split(r"\s*/\s*", (text or "").strip())
            return sorted(p.strip().lower() for p in parts if p.strip())

        return norm(db_value) == norm(file_value)

    def scan_metadata_drift(self, full: bool = False, limit: int = 0) -> dict:
        """对比「文件内嵌标签」与「数据库值」，列出差异。**只读，不改任何数据。**

        full=False（默认）检查音频或同名歌词文件比记录更新的曲目 ——
        外部软件改完标签或外置歌词后通常 mtime 更新，因此这一步只剩少量条目，
        秒级出结果；full=True 才全库逐个 ffprobe（4382 个文件要几分钟）。
        limit>0 时最多检查这么多个文件，便于先小范围试。
        """
        db_path = self._find_music_db()
        if not db_path:
            return {"error": "未找到飞牛音乐数据库"}
        # 先确认 ffprobe 可用：缺了它每个文件都会「读不出标签」，
        # 而下面会把读不出标签的静默跳过 —— 最终返回 drifted=0，
        # 前端显示「未发现差异 🎉」，把「工具缺失」伪装成「标签没问题」。
        if not shutil.which("ffprobe"):
            return {"error": "未找到 ffprobe，无法读取音频文件的内嵌标签（飞牛音乐自带的 ffmpeg 目录或系统 PATH 中需有它）"}

        started = time.time()
        lyrics_store = self._local_lyrics_store(db_path)
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT t.id AS track_id, t.guid, t.title, COALESCE(t.year, '') AS year,
                       strftime('%s', t.updated_at) AS updated_ts,
                       af.path AS path, af.size AS size,
                       COALESCE(a.name, '') AS album_name,
                       COALESCE((SELECT group_concat(ar.name, ' / ')
                                 FROM track_artist ta
                                 JOIN artist ar ON ar.id = ta.artist_id
                                 WHERE ta.track_id = t.id), '') AS artist_names,
                       COALESCE((SELECT group_concat(g.name, ' / ')
                                 FROM track_genre tg
                                 JOIN genre g ON g.id = tg.genre_id
                                 WHERE tg.track_id = t.id), '') AS genre_names
                FROM track t
                JOIN audio_file af ON af.id = t.audio_file_id
                LEFT JOIN album a ON a.id = t.album_id
                WHERE t.is_cue = 0
                """
            ).fetchall()
        finally:
            conn.close()

        # 先按 mtime 过滤（这一步只用 os.stat，很便宜），再决定要读哪些文件的标签。
        candidates: list[dict] = []
        skipped = 0
        for r in rows:
            path = r["path"]
            try:
                st = os.stat(path)
            except OSError:
                skipped += 1          # 文件已不在（外部删除），交给飞牛扫描清理
                continue
            if not full:
                try:
                    db_ts = int(r["updated_ts"] or 0)
                except (TypeError, ValueError):
                    db_ts = 0
                # 留 1 秒容差：文件 mtime 与库记录时间可能落在同一秒
                # （改完文件立刻扫描入库就会这样），用 <= 直接比会把它们
                # 误判成「未改动」而漏检。多查一两个文件没有代价。
                latest_mtime = st.st_mtime
                try:
                    audio = Path(path)
                    for sidecar in audio.parent.iterdir():
                        if (sidecar.suffix.lower() in (".lrc", ".txt")
                                and sidecar.stem.casefold() == audio.stem.casefold()
                                and sidecar.is_file()):
                            latest_mtime = max(latest_mtime, sidecar.stat().st_mtime)
                except OSError:
                    # 不确定歌词目录是否可读时进入检查，而不是按未变更跳过。
                    latest_mtime = float("inf")
                # updated_ts 截断到秒：文件在库记录前不足 1 秒内被改，
                # 仍可能晚于扫描器读取文件的时刻，所以按 db_ts - 1 比较。
                if db_ts and latest_mtime < db_ts - 1:
                    skipped += 1
                    continue
            candidates.append({
                "track_id": r["track_id"],
                "guid": r["guid"],
                "path": path,
                "title": r["title"],
                "album": r["album_name"],
                "artists": r["artist_names"],
                "genres": r["genre_names"],
                "year": r["year"],
            })

        if limit and len(candidates) > limit:
            candidates = candidates[:limit]

        # ffprobe 是进程调用，串行跑全库要几分钟；并发 8 路即可压到几十秒。
        tags_map: dict[str, dict[str, Any]] = {}
        if candidates:
            with ThreadPoolExecutor(max_workers=8) as pool:
                for item, tags in zip(candidates, pool.map(self._read_audio_tags,
                                                           [c["path"] for c in candidates])):
                    tags_map[item["path"]] = tags

        items = []
        unreadable = 0
        lyric_issues = []
        for c in candidates:
            tags = tags_map.get(c["path"]) or {}
            if not tags:
                # 读不出标签（格式不支持/权限/文件损坏）——不当成差异，
                # 但必须计数并在返回体里报出来，否则与「真的没差异」无法区分。
                unreadable += 1
                continue
            diffs = []
            file_title = tags.get("title", "")
            if file_title and file_title.strip() != (c["title"] or "").strip():
                diffs.append({"field": "标题", "db": c["title"], "file": file_title})
            if not self._same_names(c["artists"], tags.get("artist", "")):
                if tags.get("artist") or c["artists"]:
                    diffs.append({"field": "艺术家", "db": c["artists"], "file": tags.get("artist", "")})
            file_album = tags.get("album", "")
            if file_album and file_album.strip() != (c["album"] or "").strip():
                diffs.append({"field": "专辑", "db": c["album"], "file": file_album})
            if not self._same_names(c["genres"], tags.get("genre", "")):
                if tags.get("genre") or c["genres"]:
                    diffs.append({"field": "风格", "db": c["genres"], "file": tags.get("genre", "")})
            file_year = str(tags.get("year", "") or "").strip()
            db_year = str(c["year"] or "").strip()
            if file_year and file_year != db_year:
                diffs.append({"field": "年份", "db": db_year, "file": file_year})
            if lyrics_store is not None and "lyrics" in tags:
                plan = lyrics_store.inspect(c["guid"], c["path"], tags["lyrics"],
                                            audio_signature=tags.get("_audio_signature"))
                if tags.get("_lyrics_issue"):
                    plan["issues"].append(tags["_lyrics_issue"])
                for issue in plan["issues"]:
                    lyric_issues.append({"guid": c["guid"], "title": c["title"], "error": issue})
                for change in plan["changes"]:
                    diffs.append({"field": change["field"], "db": change["db"], "file": change["file"]})
            if diffs:
                items.append({
                    "track_id": c["track_id"],
                    "guid": c["guid"],
                    "path": c["path"],
                    "title": c["title"],
                    "diffs": diffs,
                })

        return {
            "full": bool(full),
            "scanned": len(rows),
            "checked": len(candidates),
            "skipped": skipped,
            "unreadable": unreadable,
            "lyrics_available": lyrics_store is not None,
            "lyric_issues": lyric_issues,
            "drifted": len(items),
            "elapsed_ms": int((time.time() - started) * 1000),
            "items": items,
        }

    # ---- 元数据刷新（基本标签走官方接口，本地歌词更新原有分片内容）-------------
    #
    # 为什么不直接改 music.db：
    # 「更新曲目元数据」在飞牛那边不只写 track 表 —— 还要维护专辑/艺术家/风格关联、
    # 失效服务端缓存。自己改库要复刻这一整套，漏掉任何一步都会让界面与新值不一致。
    # 走官方接口则这些副作用由飞牛自己处理；而且它更新的是**同一条 track 记录**，
    # 主键不变 —— 收藏（favorite_track）与播放历史（play_history）都挂在 track_id 上，
    # 因此天然不受影响。这也是飞牛自己「歌曲信息」编辑弹窗用的那条链路。
    #
    # 令牌处理：music-token 由前端从 cookie 读出后随请求带过来，只在内存中转发给
    # 127.0.0.1 的音乐服务，**不落盘、不写日志、不回显**。

    MUSIC_API_BASE = "http://127.0.0.1:5666/music/api/v1"
    MUSIC_API_TIMEOUT = 20
    #: 飞牛音乐网页与 fnOS 同端口；面板（18080）展示歌手头像时需要拼音乐服务的绝对地址
    MUSIC_WEB_HTTP_PORT = 5666
    MUSIC_WEB_HTTPS_PORT = 5667
    MUSIC_COVER_PATH = "/music/api/v1/static/cover"

    def music_web_info(self) -> dict:
        try:
            panel_port = int(_env.PORT)
        except (TypeError, ValueError, AttributeError):
            panel_port = 18080
        return {"http_port": self.MUSIC_WEB_HTTP_PORT, "https_port": self.MUSIC_WEB_HTTPS_PORT,
                "panel_port": panel_port, "cover_path": self.MUSIC_COVER_PATH}

    def _music_api(self, path: str, token: str,
                   body: dict | None = None) -> tuple[bool, Any]:
        """带用户令牌调用飞牛音乐自己的 API。返回 (是否成功, 数据或错误说明)。"""
        url = f"{self.MUSIC_API_BASE}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        # 令牌只在请求头里出现，任何日志都不记录它的值
        req.add_header("Cookie", f"music-token={token}")
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.MUSIC_API_TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", errors="ignore") or "{}"
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}"
        except Exception as exc:
            return False, f"{type(exc).__name__}"
        try:
            payload = json.loads(raw)
        except ValueError:
            return False, "响应不是合法 JSON（令牌可能已失效）"
        if payload.get("code") not in (0, None):
            return False, payload.get("msg") or f"code={payload.get('code')}"
        return True, payload.get("data")

    def _name_guid_map(self, table: str) -> dict[str, str]:
        """库里「名字 → GUID」的映射（小写归一）。只含已存在的条目。

        飞牛的更新接口按 GUID 关联艺术家/风格，而文件里只有名字；
        名字在库里不存在时**不自动创建** —— 与飞牛自己的行为一致
        （它的编辑弹窗也只能从已有条目里选），这类值会在结果里单独报出来。
        """
        db_path = self._find_music_db()
        if not db_path:
            return {}
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute(f"SELECT name, guid FROM {table}").fetchall()  # noqa: S608
        finally:
            conn.close()
        out: dict[str, str] = {}
        for name, guid in rows:
            key = (name or "").strip().lower()
            if key and guid:
                out[key] = guid
        return out

    @staticmethod
    def _split_names(value: str) -> list[str]:
        return [p.strip() for p in re.split(r"\s*/\s*", value or "") if p.strip()]

    @_serialized_music_write
    def refresh_metadata(self, guids: list[str], token: str) -> dict:
        """把指定曲目的元数据刷成「文件内嵌标签」的值。

        基本标签调用官方更新接口；已有本地歌词按存储契约更新内容并备份。
        不改变曲目、歌词记录的身份，封面与曲序原样回传。
        """
        if not guids:
            return {"error": "未指定要刷新的曲目"}
        if not token:
            return {"error": "缺少音乐访问令牌，请先在浏览器里登录飞牛音乐后再试"}

        db_path = self._find_music_db()
        if not db_path:
            return {"error": "未找到飞牛音乐数据库"}

        placeholders = ",".join("?" for _ in guids)
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                f"""
                SELECT t.guid, t.title, t.cover_guid, t.is_cue, af.path
                FROM track t JOIN audio_file af ON af.id = t.audio_file_id
                WHERE t.guid IN ({placeholders})
                """,  # noqa: S608
                guids,
            ).fetchall()
        finally:
            conn.close()

        artist_map = self._name_guid_map("artist")
        genre_map = self._name_guid_map("genre")
        lyrics_store = self._local_lyrics_store(db_path)

        refreshed, failed, missing_names = [], [], set()
        metadata_refreshed = 0
        lyrics_updated = 0
        lyric_issues, lyric_backups = [], []
        for row in rows:
            guid, path = row["guid"], row["path"]
            if row["is_cue"]:
                failed.append({"guid": guid, "title": row["title"], "error": "CUE 子曲目暂不支持按整文件刷新"})
                continue
            tags = self._read_audio_tags(path)
            if not tags:
                failed.append({"guid": guid, "title": row["title"], "error": "读不出文件标签"})
                continue

            # 取当前元数据：目的是拿到现有封面，原样回传，避免更新时把封面清掉
            ok, current = self._music_api(f"/track/metadata?guid={urllib.parse.quote(guid)}", token)
            if not ok:
                failed.append({"guid": guid, "title": row["title"], "error": f"读取现状失败：{current}"})
                continue
            cur_track = (current or {}).get("track") or {}
            # GET 没拿到曲目现状时必须跳过：下面的 coverId/discNo/trackNo/year
            # 全部取自它，空 dict 会让这些字段以 null 提交 —— 那等于清空封面与曲序，
            # 与「原样回传、绝不传空值」的承诺相反。
            if cur_track.get("guid") != guid:
                failed.append({"guid": guid, "title": row["title"],
                               "error": "读取曲目现状失败（响应为空），已跳过以免覆盖字段"})
                continue

            def merge_guids(file_names, guid_map, current_items):
                """标签能完整解析时替换旧关联；缺失名称时保留旧项防止误删。"""
                resolved, missing = [], []
                for name in file_names:
                    hit = guid_map.get(name.lower())
                    if hit and hit not in resolved:
                        resolved.append(hit)
                    else:
                        if not hit:
                            missing.append(name)
                if file_names and not missing:
                    return resolved, missing
                merged = list(resolved)
                for item in current_items or []:
                    g = item.get("guid")
                    if g and g not in merged:
                        merged.append(g)
                return merged, missing

            artist_guids, artist_missing = merge_guids(
                self._split_names(tags.get("artist", "")), artist_map, cur_track.get("artists"))
            genre_guids, genre_missing = merge_guids(
                self._split_names(tags.get("genre", "")), genre_map, cur_track.get("genres"))
            missing_names.update(artist_missing)
            missing_names.update(genre_missing)

            file_year = tags.get("year")
            try:
                year = int(file_year) if file_year else cur_track.get("year")
            except (TypeError, ValueError):
                year = cur_track.get("year")

            body = {
                "guid": guid,
                "title": tags.get("title") or row["title"],
                # 文件没有 album 标签时回传现有专辑：提交 None 会把曲目移出原专辑
                "album": tags.get("album") or cur_track.get("album") or None,
                # 标签缺失或不能完整解析时保留旧项；完整解析则精确替换
                "artistGUIDs": artist_guids,
                "genreGUIDs": genre_guids,
                # 封面必须传原值：更新接口的字段名是 coverGUID（大写），
                # 而 GET 响应里只有 coverId —— 只从响应取会把 coverGUID 传成 null，
                # 有清空封面的风险。coverGUID 因此从数据库原样读回。
                "coverGUID": row["cover_guid"],
                "coverId": cur_track.get("coverId") or None,
                "discNo": cur_track.get("discNo"),
                "trackNo": cur_track.get("trackNo"),
                "year": year,
            }
            # 在官方更新前固定读取快照；提交歌词前还会核对文件、行身份及原内容。
            lyric_plan = None
            if lyrics_store is not None and "lyrics" in tags:
                lyric_plan = lyrics_store.inspect(guid, path, tags["lyrics"],
                                                  audio_signature=tags.get("_audio_signature"))
                if tags.get("_lyrics_issue"):
                    lyric_plan["issues"].append(tags["_lyrics_issue"])
            ok, err = self._music_api("/track/metadata", token, body)
            if ok:
                metadata_refreshed += 1
                issues = []
                if lyric_plan is not None:
                    result = lyrics_store.apply(lyric_plan)
                    lyrics_updated += result["updated"]
                    issues.extend(result["issues"])
                    if result.get("backup"):
                        lyric_backups.append(result["backup"])
                elif "lyrics" in tags:
                    issues.append("未找到歌词分片目录，基本标签已刷新，歌词未检查或更新")
                if issues:
                    lyric_issues.append({"guid": guid, "title": body["title"], "errors": issues})
                else:
                    refreshed.append({"guid": guid, "title": body["title"]})
            else:
                failed.append({"guid": guid, "title": row["title"], "error": str(err)})

        return {
            "requested": len(guids),
            "found": len(rows),
            "refreshed": len(refreshed),
            "metadata_refreshed": metadata_refreshed,
            "lyrics_updated": lyrics_updated,
            "lyric_issues": lyric_issues,
            "lyric_backups": lyric_backups,
            "failed": failed,
            "missing_names": sorted(missing_names),
            "items": refreshed,
        }

    @_serialized_music_write
    def refresh_missing_years(self, guids: list[str], token: str) -> dict:
        """只补写空年份；年份只从歌曲自身的时间标签读取，其他曲目信息保持原样。"""
        guids = list(dict.fromkeys(str(g).strip() for g in guids if str(g).strip()))
        if not guids:
            return {"error": "未指定要补全年份的曲目"}
        if not token:
            return {"error": "缺少音乐访问令牌，请先在浏览器里登录飞牛音乐后再试"}

        db_path = self._find_music_db()
        if not db_path:
            return {"error": "未找到飞牛音乐数据库"}

        rows: list[sqlite3.Row] = []
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            # 分批查询，避免全库补齐时超过 SQLite 的绑定变量上限。
            for start in range(0, len(guids), 500):
                chunk = guids[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(conn.execute(
                    f"""
                    SELECT t.guid, t.title, t.year, t.cover_guid, af.path
                    FROM track t JOIN audio_file af ON af.id = t.audio_file_id
                    WHERE t.guid IN ({placeholders})
                      AND (t.year IS NULL OR t.year = 0 OR trim(CAST(t.year AS TEXT)) = '')
                    """,  # noqa: S608
                    chunk,
                ).fetchall())
        finally:
            conn.close()

        with_time, without_time = [], 0
        if rows:
            with ThreadPoolExecutor(max_workers=8) as pool:
                years = pool.map(self._read_audio_year, [row["path"] for row in rows])
                for row, year in zip(rows, years):
                    if year:
                        with_time.append((row, int(year)))
                    else:
                        without_time += 1

        def write_year(item: tuple[sqlite3.Row, int]) -> tuple[str, dict | None]:
            row, year = item
            guid = row["guid"]
            ok, current = self._music_api(
                f"/track/metadata?guid={urllib.parse.quote(guid)}", token)
            if not ok:
                return "failed", {"guid": guid, "title": row["title"],
                                   "error": f"读取现状失败：{current}"}
            cur_track = (current or {}).get("track") or {}
            if not cur_track.get("guid"):
                return "failed", {"guid": guid, "title": row["title"],
                                   "error": "读取曲目现状失败，已跳过以免覆盖字段"}
            # DB 读取后如果用户已填上年份，以新的值为准，不覆盖它。
            if not self._year_is_missing(cur_track.get("year")):
                return "already_set", None

            def current_guids(key: str) -> list[str]:
                values = cur_track.get(key) or []
                return [str(v["guid"]) for v in values
                        if isinstance(v, dict) and v.get("guid")]

            body = {
                "guid": guid,
                "title": cur_track.get("title") or row["title"],
                "album": cur_track.get("album") or None,
                "artistGUIDs": current_guids("artists"),
                "genreGUIDs": current_guids("genres"),
                "coverGUID": row["cover_guid"],
                "coverId": cur_track.get("coverId") or None,
                "discNo": cur_track.get("discNo"),
                "trackNo": cur_track.get("trackNo"),
                "year": year,
            }
            ok, err = self._music_api("/track/metadata", token, body)
            if ok:
                return "refreshed", {"guid": guid, "year": year}
            return "failed", {"guid": guid, "title": row["title"], "error": str(err)}

        refreshed, already_set, failed = [], 0, []
        # 少量并发避免全库数千首曲目串行等待，同时限制对飞牛服务的压力。
        if with_time:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for status, detail in pool.map(write_year, with_time):
                    if status == "refreshed":
                        refreshed.append(detail)
                    elif status == "already_set":
                        already_set += 1
                    elif detail:
                        failed.append(detail)

        return {
            "requested": len(guids),
            "found": len(rows),
            "with_time_year": len(with_time),
            "without_time_year": without_time,
            "already_set": already_set,
            "refreshed": len(refreshed),
            "failed_count": len(failed),
            "failed": failed[:50],
            "items": refreshed[:50],
        }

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
                with closing(self._connect_ro(db_path, timeout=5.0)) as conn:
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
                                quoted = tname.replace('"', '""')
                                cols = sorted(r[1] for r in
                                              conn.execute(f'PRAGMA table_info("{quoted}")'))
                                report["fingerprint"]["table_columns"][tname] = cols
                            except Exception:
                                continue
                    add("已列出全部表与关键字段", None,
                        f"表：{', '.join(sorted(tables))}",
                        "其中歌词相关表见 fingerprint.table_columns")
                    for table, col in (("artist", "cover_guid"), ("artist", "name")):
                        if table in tables:
                            quoted = table.replace('"', '""')
                            cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{quoted}")')}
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
                with closing(self._connect_ro(db_path, timeout=5.0)) as conn:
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

    @staticmethod
    def _db_stamp(db_path: Path | None) -> tuple:
        """music.db 及其 WAL 的修改时间：飞牛扫描入库后变化，用来判定缓存是否过期。"""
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
        """互斥执行重量级扫描；有缓存键时短时缓存。已有扫描在跑时返回 None。"""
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

        if path == "/lyrics-import-candidates" and method == "POST":
            cursor, limit = body.get("cursor", 0), body.get("limit", 100)
            if type(cursor) is not int or not 0 <= cursor <= 2**63 - 1:
                return 400, {"error": "cursor 必须是有效的曲目 ID"}
            if type(limit) is not int or not 1 <= limit <= 250:
                return 400, {"error": "limit 必须是 1 到 250 之间的整数"}
            try:
                result = self._run_heavy_scan(
                    None, lambda: self.scan_lyrics_import_candidates(cursor, limit))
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

        # GET /metadata-drift: 检测「文件内嵌标签」与「数据库值」的差异（只读）
        # 参数 full=1 全库检查（慢），limit=N 限制检查数量（先小范围试）
        if path.startswith("/metadata-drift") and method == "GET":
            # 参数从 **body** 取，不要从 path 里 partition("?")：
            # 服务端在分发前已经把 query 合并进 body（GET 时 {**query, **body}），
            # 而传到这里的是**剥离 query 后**的子路径 —— 从 path 取永远是空，
            # 结果「全量检查」按钮点了也只会跑增量（实测 full 恒为 False）。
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

        # GET /missing-years: 只检查曲库中年份为空的曲目和歌曲内嵌时间标签（只读）
        if path == "/missing-years" and method == "GET":
            after_id = (body or {}).get("after_id")
            try:
                after_id = int(after_id) if after_id not in (None, "") else None
            except (TypeError, ValueError):
                return 200, {"ok": False, "error": "after_id 必须是整数"}
            try:
                result = self._run_heavy_scan(("missing-years", after_id),
                                              lambda: self.scan_missing_years(after_id))
                if result is None:
                    return 200, {"ok": False, "busy": True, "error": SCAN_BUSY_MESSAGE}
                return 200, {"ok": "error" not in result, "data": result,
                             **({"error": result["error"]} if "error" in result else {})}
            except Exception as exc:
                logger.exception("缺失年份扫描失败")
                return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        # GET /ingest-watermark: 只读获取扫描前曲目 ID 上界；新入库完成后用于精准补年份。
        if path == "/ingest-watermark" and method == "GET":
            try:
                result = self.get_track_ingest_watermark()
                return 200, {"ok": "error" not in result, "data": result,
                             **({"error": result["error"]} if "error" in result else {})}
            except Exception as exc:
                logger.exception("入库边界读取失败")
                return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        # POST /refresh-missing-years: 仅把歌曲内嵌时间写入原本为空的年份字段
        # body: {"guids": [...], "token": "<music-token>"}
        if path == "/refresh-missing-years" and method == "POST":
            guids = list((body or {}).get("guids") or [])
            token = str((body or {}).get("token") or "").strip()
            try:
                result = self.refresh_missing_years(guids, token)
                return 200, {"ok": "error" not in result, "data": result,
                             **({"error": result["error"]} if "error" in result else {})}
            except Exception as exc:
                logger.exception("缺失年份刷新失败")
                return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        # POST /refresh-metadata: 把选中曲目的元数据刷成文件内嵌标签的值
        # body: {"guids": [...], "token": "<music-token>"}
        # 令牌只在内存中转发给 127.0.0.1 的音乐服务，不落盘、不写日志。
        if path == "/refresh-metadata" and method == "POST":
            guids = list((body or {}).get("guids") or [])
            token = str((body or {}).get("token") or "").strip()
            try:
                res = self.refresh_metadata(guids, token)
                return 200, {"ok": "error" not in res, "data": res,
                             **({"error": res["error"]} if "error" in res else {})}
            except Exception as exc:
                logger.exception("元数据刷新失败")
                return 200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        # GET /settings: 音乐网页脚本读取的开关（每次扫描结束时实时读取，改设置无需刷新音乐页）
        if path == "/settings" and method == "GET":
            def on(pid: str) -> bool:
                return bool(_store.patch_state(pid).get("enabled"))
            return 200, {"ok": True, "data": {
                "cover_button": on("music-artist-cover") and _setting_enabled(
                    _store.CONFIG.get("inject_web_button", True)),
                "auto_fill_year": on("music-metadata-sync"),
            }}

        # GET /status: 统计状态
        if path == "/status" and method == "GET":
            db_path = self._find_music_db()
            stats = self.get_artist_stats(db_path)
            album_stats = self.get_album_artist_stats(db_path)
            return 200, {
                "ok": True,
                "stats": stats,
                "album_stats": album_stats,
                "save_local_artist_jpg": _setting_enabled(
                    _store.CONFIG.get("save_local_artist_jpg", True)),
                "music_web": self.music_web_info(),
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
                response = {"ok": bool(res.get("ok")), "data": res}
                if not response["ok"] and res.get("error"):
                    response["error"] = str(res["error"])
                return 200, response
            except Exception as e:
                return 500, {"error": str(e)}

        # POST /revert-album-artists: 从备份还原曲目原始歌手与歌手列表
        if path == "/revert-album-artists" and method == "POST":
            try:
                res = self.revert_album_artists()
                return 200, {"ok": bool(res.get("ok")), "data": res}
            except Exception as e:
                return 500, {"error": str(e)}

        # GET /artists: 获取全库歌手列表
        if path == "/artists" and method == "GET":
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
                    "ok": True,
                    "total": len(results),
                    "artists": results,
                    "music_web": self.music_web_info(),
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

        # POST /scan-import-local: 默认全库；指定 artist_id 时只处理该歌手。
        # body 可选 {"force": true, "artist_guid": "..."} —— 忽略时间戳重导 / 校验歌手身份。
        if path == "/scan-import-local" and method == "POST":
            try:
                force = bool((body or {}).get("force"))
                raw_artist_id = (body or {}).get("artist_id")
                artist_id = int(raw_artist_id) if raw_artist_id is not None else None
                if artist_id is not None and artist_id <= 0:
                    raise ValueError("歌手 ID 必须为正整数")
                artist_guid = (body or {}).get("artist_guid")
                res = self.scan_and_import_local_covers(
                    force=force, artist_id=artist_id, artist_guid=artist_guid
                )
                return 200, {"ok": True, "data": res}
            except ValueError as e:
                return 400, {"error": str(e)}
            except Exception as e:
                return 500, {"error": str(e)}

        # POST /save-cover: 保存单张歌手封面
        if path == "/save-cover" and method == "POST":
            aid = body.get("artist_id")
            aname = body.get("artist_name")
            aguid = body.get("artist_guid")
            image_url = body.get("image_url")
            image_b64 = body.get("image_base64")
            save_local = bool(body.get("save_local", True))

            image_bytes = None
            if image_b64:
                import base64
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
                    artist_name=aname,
                    artist_guid=aguid,
                    image_bytes=image_bytes,
                    image_url=image_url,
                    save_local=save_local,
                )
                return 200, {"ok": True, "data": res}
            except ValueError as e:
                # 链接不安全、内容不是图片、歌手不存在等都属于请求问题
                return 400, {"error": str(e)}
            except Exception as e:
                return 500, {"error": str(e)}

        return None
