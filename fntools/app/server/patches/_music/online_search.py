"""多源在线歌手封面检索（网易云 / QQ 音乐 / 酷狗）、归一化去重与派生账号过滤。"""
from __future__ import annotations

import json
import logging
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from clients.http_ipv4 import NoRedirectHandler, read_json_limited

logger = logging.getLogger("FnTools.MusicArtistEnhancer")
SSL_CONTEXT = ssl.create_default_context()
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_DERIVED_CN_WORDS = ("战队", "粉丝", "音乐", "电台", "合集", "歌单", "账号", "搬运", "翻唱", "伴奏", "现场",
                     "官方", "工作室", "频道", "大全", "精选", "主播", "微博", "台", "馆", "站", "君")
_BRACKET_RE = re.compile(r"[（(【\[].*?[)）】\]]")
_NON_WORD_RE = re.compile(r"[^\w\u4e00-\u9fff]", re.UNICODE)


def _search_json(request: urllib.request.Request) -> dict:
    opener = urllib.request.build_opener(NoRedirectHandler(), urllib.request.HTTPSHandler(context=SSL_CONTEXT))
    try:
        with opener.open(request, timeout=6) as resp:
            return read_json_limited(resp, MAX_RESPONSE_BYTES, err_cls=ValueError, oversize_msg="歌手检索响应超过大小限制")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise


def search_kugou_artists(keyword: str, limit: int = 8) -> list[dict]:
    results = []
    try:
        url = f"http://mobilecdn.kugou.com/api/v3/search/singer?keyword={urllib.parse.quote(keyword)}&page=1&pagesize={limit}"
        payload = _search_json(urllib.request.Request(url, headers=DEFAULT_HEADERS)).get("data") or {}
        info_list = payload.get("info") or [] if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        for item in info_list:
            if not isinstance(item, dict):
                continue
            sid, name = str(item.get("singerid") or item.get("SingerId") or ""), item.get("singername") or item.get("SingerName") or ""
            if not sid or not name:
                continue
            img = (item.get("imgurl") or "").replace("{size}", "480") or f"https://imge.kugou.com/soft/collection/{sid}.jpg"
            results.append({"platform": "kugou", "platform_name": "酷狗音乐", "artist_id": sid, "name": name, "avatar_url": img,
                            "album_count": item.get("albumcount", 0), "song_count": item.get("songcount", 0),
                            "desc": f"专辑: {item.get('albumcount', 0)} | 单曲: {item.get('songcount', 0)}"})
    except Exception as e:
        logger.debug(f"酷狗音乐搜图失败: {e}")
    return results


def search_netease_artists(keyword: str, limit: int = 8) -> list[dict]:
    results = []
    try:
        data = urllib.parse.urlencode({"s": keyword, "type": "100", "offset": 0, "limit": limit}).encode("utf-8")
        headers = {**DEFAULT_HEADERS, "Referer": "https://music.163.com/", "Content-Type": "application/x-www-form-urlencoded"}
        artists = _search_json(urllib.request.Request("https://music.163.com/api/cloudsearch/pc", data=data, headers=headers)).get("result", {}).get("artists", [])
        for a in artists:
            if not (raw_pic := (a.get("picUrl") or a.get("img1v1Url", ""))):
                continue
            alias = " / ".join(a.get("alias", []))
            results.append({"platform": "netease", "platform_name": "网易云音乐", "artist_id": str(a.get("id", "")),
                            "name": a.get("name", ""), "alias": alias,
                            "avatar_url": raw_pic if "?" in raw_pic else f"{raw_pic}?param=640y640",
                            "album_count": a.get("albumSize", 0), "song_count": a.get("musicSize", 0),
                            "desc": f"别名: {alias}" if alias else f"专辑: {a.get('albumSize', 0)}"})
    except Exception as e:
        logger.debug(f"网易云音乐搜图失败: {e}")
    return results


def search_qq_artists(keyword: str, limit: int = 8) -> list[dict]:
    results = []
    try:
        payload = {"music.search.SearchCgiService": {"method": "DoSearchForQQMusicDesktop", "module": "music.search.SearchCgiService",
                   "param": {"query": keyword, "num_per_page": limit, "page_num": 1, "search_type": 1}}}
        headers = {**DEFAULT_HEADERS, "Referer": "https://y.qq.com/", "Content-Type": "application/json"}
        data = _search_json(urllib.request.Request("https://u.y.qq.com/cgi-bin/musicu.fcg", data=json.dumps(payload).encode("utf-8"), headers=headers))
        for s in data.get("music.search.SearchCgiService", {}).get("data", {}).get("body", {}).get("singer", {}).get("list", []):
            if not (mid := s.get("singerMID", "")):
                continue
            results.append({"platform": "qq", "platform_name": "QQ音乐", "artist_id": mid, "name": s.get("singerName", ""),
                            "avatar_url": f"https://y.gtimg.cn/music/photo_new/T001R500x500M000{mid}.jpg",
                            "song_count": s.get("songNum", 0), "album_count": s.get("albumNum", 0),
                            "desc": f"单曲: {s.get('songNum', 0)} | 专辑: {s.get('albumNum', 0)}"})
    except Exception as e:
        logger.debug(f"QQ音乐搜图失败: {e}")
    return results


def normalize_artist_name(name: str) -> str:
    return _NON_WORD_RE.sub("", _BRACKET_RE.sub("", (name or "").strip())).lower()


def relevance(item: dict, keyword: str) -> tuple:
    name, kw = normalize_artist_name(item.get("name", "")), normalize_artist_name(keyword)
    tier = (0 if name == kw else 1 if (name.startswith(kw) or kw.startswith(name)) else
            2 if (kw and kw in name) else 3 if (kw and kw in name.replace(" ", "")) else 4)
    try:
        songs = int(item.get("song_count") or 0)
    except (TypeError, ValueError):
        songs = 0
    return (tier, -songs)


def is_derived_account(name: str, keyword: str) -> bool:
    norm, kw = normalize_artist_name(name), normalize_artist_name(keyword)
    if not norm or not kw or norm == kw or not norm.startswith(kw) or not (suffix := norm[len(kw):]):
        return False
    return any(w in suffix for w in _DERIVED_CN_WORDS) if re.search(r"[\u4e00-\u9fff]", suffix) else not re.search(r"[a-z]", suffix)


def filter_derived(items: list[dict], keyword: str, min_core: int = 1) -> list[dict]:
    core = [it for it in items if not is_derived_account(it.get("name", ""), keyword)]
    return items if len(core) < min_core else core + [it for it in items if is_derived_account(it.get("name", ""), keyword)]


def search_all_sources(keyword: str, platform: str = "all", limit: int = 12, max_results: int = 0,
                       *, searchers: dict[str, Callable[[str, int], list[dict]]] | None = None) -> list[dict]:
    if not (kw := (keyword or "").strip()):
        return []
    fns = searchers or {"netease": search_netease_artists, "qq": search_qq_artists, "kugou": search_kugou_artists}
    combined = [item for name in ("netease", "qq", "kugou") if platform in ("all", name) and name in fns for item in fns[name](kw, limit=limit)]
    best_by_name, ordered, seen_urls = {}, [], set()
    for item in combined:
        if not (url := item.get("avatar_url")) or url in seen_urls:
            continue
        seen_urls.add(url)
        if not (nk := normalize_artist_name(item.get("name", ""))):
            ordered.append(item)
            continue
        if nk not in best_by_name:
            best_by_name[nk] = item
            ordered.append(item)
            continue
        cur = best_by_name[nk]
        try:
            if int(item.get("song_count") or 0) > int(cur.get("song_count") or 0):
                ordered[ordered.index(cur)] = best_by_name[nk] = item
        except (ValueError, TypeError):
            pass
    ordered = filter_derived(sorted(ordered, key=lambda it: relevance(it, kw)), kw)
    return ordered[:max_results] if max_results and platform == "all" and len(ordered) > max_results else ordered
