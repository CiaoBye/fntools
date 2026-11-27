"""多源在线歌手封面检索（网易云 / QQ 音乐 / 酷狗）、归一化去重与派生账号过滤。"""
from __future__ import annotations

import json
import logging
import re
import ssl
import urllib.parse
import urllib.request
from typing import Callable

logger = logging.getLogger("FnTools.MusicArtistEnhancer")

SSL_CONTEXT = ssl.create_default_context()

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML,"
        " like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_DERIVED_CN_WORDS = (
    "战队", "粉丝", "音乐", "电台", "合集", "歌单",
    "账号", "搬运", "翻唱", "伴奏", "现场",
    "官方", "工作室", "频道", "大全", "精选",
    "主播", "微博", "台", "馆", "站", "君",
)


def search_kugou_artists(keyword: str, limit: int = 8) -> list[dict]:
    """酷狗歌手搜索，同时兼容新旧两种 mobilecdn 返回结构。"""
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


def normalize_artist_name(name: str) -> str:
    """归一化歌手名用于去重与匹配：去括号补充 → 去装饰符号 → 转小写。"""
    text = re.sub(r"[（(【\[].*?[)）】\]]", "", (name or "").strip())
    text = re.sub(r"[^\w\u4e00-\u9fff]", "", text, flags=re.UNICODE)
    return text.lower()


def relevance(item: dict, keyword: str) -> tuple:
    """排序键（越小越靠前）：优先与关键词精确/包含匹配，再按歌曲数。"""
    name = normalize_artist_name(item.get("name", ""))
    kw = normalize_artist_name(keyword)
    if name == kw:
        tier = 0
    elif name.startswith(kw) or kw.startswith(name):
        tier = 1
    elif kw and kw in name:
        tier = 2
    else:
        tier = 3 if kw and kw in name.replace(" ", "") else 4
    songs = item.get("song_count") or 0
    try:
        songs = int(songs)
    except (TypeError, ValueError):
        songs = 0
    return (tier, -songs)


def is_derived_account(name: str, keyword: str) -> bool:
    """判断是否为「关键词 + 平台化后缀」的派生账号。"""
    norm = normalize_artist_name(name)
    kw = normalize_artist_name(keyword)
    if not norm or not kw or norm == kw or not norm.startswith(kw):
        return False
    suffix = norm[len(kw):]
    if not suffix:
        return False
    if re.search(r"[\u4e00-\u9fff]", suffix):
        return any(w in suffix for w in _DERIVED_CN_WORDS)
    return not re.search(r"[a-z]", suffix)


def filter_derived(items: list[dict], keyword: str, min_core: int = 1) -> list[dict]:
    """剪掉派生账号：仅当正主数量达到 min_core 时把派生项挪到尾部。"""
    core = [it for it in items if not is_derived_account(it.get("name", ""), keyword)]
    if len(core) < min_core:
        return items
    derived = [it for it in items if is_derived_account(it.get("name", ""), keyword)]
    return core + derived


def search_all_sources(
    keyword: str,
    platform: str = "all",
    limit: int = 12,
    max_results: int = 0,
    *,
    searchers: dict[str, Callable[[str, int], list[dict]]] | None = None,
) -> list[dict]:
    """聚合多平台搜图结果：按歌手名去重、相关性排序、派生账号后置。"""
    kw = (keyword or "").strip()
    if not kw:
        return []
    fns = searchers or {
        "netease": search_netease_artists,
        "qq": search_qq_artists,
        "kugou": search_kugou_artists,
    }
    combined = []
    for name in ("netease", "qq", "kugou"):
        if platform in ("all", name) and name in fns:
            combined.extend(fns[name](kw, limit=limit))

    best_by_name: dict[str, dict] = {}
    ordered: list[dict] = []
    seen_urls = set()
    for item in combined:
        url = item.get("avatar_url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        name_key = normalize_artist_name(item.get("name", ""))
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

    ordered = sorted(ordered, key=lambda it: relevance(it, kw))
    ordered = filter_derived(ordered, kw)
    if max_results and platform == "all" and len(ordered) > max_results:
        ordered = ordered[:max_results]
    return ordered
