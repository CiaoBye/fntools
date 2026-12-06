"""飞牛影视条目拉取、标识归一化、五层匹配策略与索引加速。"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Callable, Iterable

from clients.emby import EmbyItem
from clients.media import MediaClient
from core import log as _log

MEDIA_NOT_FOUND = "飞牛影视中未找到对应条目"
_TRIM_TMDB_RE = re.compile(r"(?:t[tm])?\s*(\d+)")
_TMDB_PATH_RE = re.compile(r"(?i)(?<![\w])tmdbid=(\d+)(?!\d)")
_STRIP_YEAR_RE = re.compile(r"\s*[\(（]\d{4}[\)）]\s*$")
_TITLE_YEAR_RE = re.compile(r"[\(（](\d{4})[\)）]\s*$")
_KIND_MAP = {
    "movie": "movie", "series": "series", "tv": "series",
    "boxset": "collection", "collection": "collection",
    "season": "season", "episode": "episode",
}


def iter_entries(libs: list) -> list[dict]:
    """把各种可能的媒体库结构摊平成条目列表。"""
    out: list[dict] = []
    for lib in libs:
        if not isinstance(lib, dict):
            continue
        entries = lib.get("items") or lib.get("medias") or lib.get("list") or []
        if isinstance(entries, list):
            out.extend(e for e in entries if isinstance(e, dict))
    return out


def fetch_media_entries(media: MediaClient) -> list[dict]:
    """读取飞牛影视完整条目列表（支持分页聚合与总数完整性校验）。"""
    resp = media.libraries()
    if not resp.ok:
        raise RuntimeError(f"读取影视条目失败：{resp.error or '接口错误'}")
    data = (resp.data or {}).get("data")
    if isinstance(data, dict):
        entries = data.get("list", data.get("items"))
        total = data.get("total")
    else:
        entries, total = data, None
    if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
        raise RuntimeError("影视条目列表格式异常")
    if isinstance(total, int) and total > len(entries) and entries and callable(getattr(media, "item_list", None)):
        page_size = len(entries)
        seen_guids = {str(e.get("guid") or e.get("item_guid") or "") for e in entries} - {""}
        combined = list(entries)
        for page in range(2, 202):
            if len(combined) >= total:
                break
            more = media.item_list(page=page, page_size=page_size)
            if not getattr(more, "ok", False) or not isinstance(getattr(more, "data", None), dict):
                break
            mdata = more.data.get("data")
            batch = mdata.get("list", mdata.get("items")) if isinstance(mdata, dict) else mdata
            if not isinstance(batch, list) or not batch or any(not isinstance(e, dict) for e in batch):
                break
            added = 0
            for row in batch:
                g = str(row.get("guid") or row.get("item_guid") or "")
                if g:
                    if g in seen_guids:
                        continue
                    seen_guids.add(g)
                combined.append(row)
                added += 1
            if added == 0:
                break
        entries = combined
    if isinstance(total, int) and total > len(entries):
        raise RuntimeError(f"影视条目只返回 {len(entries)}/{total} 条，拒绝按不完整列表匹配")
    return entries


def norm_path(path: str) -> str:
    return (path or "").replace("\\", "/").rstrip("/")


def entry_title(entry: dict) -> str:
    return str(entry.get("title") or entry.get("name") or entry.get("tv_title") or "")


def trim_tmdb(trim_id: Any) -> str:
    """从影视的 trim_id 取出 Tmdb ID（支持 tm21058 / tt81502 / 纯数字）。"""
    if not trim_id:
        return ""
    s = str(trim_id).strip().lower()
    if not s:
        return ""
    if s.isascii() and s.isdecimal():
        return s
    if len(s) > 2 and s[0] == "t" and s[1] in ("m", "t") and s[2:].isascii() and s[2:].isdecimal():
        return s[2:]
    match = _TRIM_TMDB_RE.fullmatch(s)
    return match.group(1) if match else ""


def tmdb_matches_trim(tmdb: str, trim_id: str) -> bool:
    found = trim_tmdb(trim_id)
    return bool(found and tmdb) and found == str(tmdb).strip()


def entry_tmdb_ids(entry: dict) -> set[str]:
    found = trim_tmdb(entry.get("trim_id"))
    ids = {found} if found else set()
    p = entry.get("path") or ""
    t = entry_title(entry)
    if "tmdbid=" in str(p).lower() or "tmdbid=" in t.lower():
        ids.update(_TMDB_PATH_RE.findall(f"{p} {t}"))
    return ids


def strip_title_year(title: str) -> str:
    if not title:
        return ""
    s = title.rstrip()
    if not s.endswith((")", "）")):
        return title.strip()
    return _STRIP_YEAR_RE.sub("", title).strip()


def _title_year(title: str) -> str:
    if not title or not title.rstrip().endswith((")", "）")):
        return ""
    m = _TITLE_YEAR_RE.search(title)
    return m.group(1) if m else ""


def directory_name(path: str) -> str:
    return norm_path(path).rsplit("/", 1)[-1]


def _kind(value: Any) -> str:
    val = str(value or "").lower()
    return _KIND_MAP.get(val, val)


def match_media_item(
    item: EmbyItem,
    media: MediaClient,
    entries: list[dict] | None = None,
    *,
    fetch_entries: Callable[[MediaClient], list[dict]] = fetch_media_entries,
    log_nonmatches: bool = True,
    log: Any = _log,
    log_tag: str = "emby-poster-sync",
) -> tuple[dict | None, str]:
    """在飞牛影视中定位同一条目，返回 (条目, 未匹配原因)。

    匹配策略按可靠性递减：
      1. 影视 trim_id / 路径 tmdbid 对应 Emby Tmdb ID
      2. 影视 imdb_id 对应 Emby Imdb ID
      3. 标题完全相同
      4. 去掉年份括号后标题相同（年份不一致则排除）
      5. 条目路径末段目录名相同
    任一层命中多个条目时拒绝写入。
    """
    not_found = MEDIA_NOT_FOUND
    if entries is None:
        entries = fetch_entries(media)
    if not entries:
        return None, not_found

    tmdb = str(item.provider_ids.get("Tmdb") or "").strip()
    imdb = str(item.provider_ids.get("Imdb") or "").strip()
    imdb_low = imdb.lower()
    source_kind = _kind(item.item_type)

    candidates = []
    strong = []
    for entry in entries:
        target_kind = _kind(entry.get("type") or entry.get("category"))
        if source_kind and target_kind and source_kind != target_kind:
            continue
        ids = entry_tmdb_ids(entry)
        target_imdb = str(entry.get("imdb_id") or "").strip().lower()
        if (tmdb and ids and ids != {tmdb}) or (imdb_low and target_imdb and target_imdb != imdb_low):
            continue
        candidates.append(entry)
        if (tmdb and tmdb in ids) or (imdb_low and imdb_low == target_imdb):
            strong.append(entry)

    def unique(matches: list[dict], basis: str) -> tuple[dict | None, str]:
        if len(matches) == 1:
            return matches[0], ""
        where = "、".join(f"{entry_title(e)}（{e.get('ancestor_name') or '未知媒体库'}）"
                         for e in matches[:5])
        reason = (f"飞牛影视有 {len(matches)} 个条目{basis}：{where}，"
                  f"可能存在识别错误，已跳过以免写错")
        if log_nonmatches:
            log.info(f"{item.name} 匹配到多个影视条目：{reason}", tag=log_tag)
        return None, reason

    if strong:
        basis = f"同为 tmdb={tmdb}" if tmdb else f"同为 imdb={imdb}"
        return unique(strong, basis)

    want = (item.name or "").strip()
    if not want:
        return None, not_found

    exact = [e for e in candidates if entry_title(e).strip() == want]
    if exact:
        return unique(exact, "同名")

    want_base = strip_title_year(want)
    if want_base:
        source_year = _title_year(want)
        matches = [e for e in candidates if strip_title_year(entry_title(e)) == want_base
                   and not (source_year and _title_year(entry_title(e)) and
                            source_year != _title_year(entry_title(e)))]
        if matches:
            return unique(matches, "标题相同")

    want_dir = directory_name(item.path)
    if want_dir:
        matches = [e for e in candidates if directory_name(e.get("path")) == want_dir]
        if matches:
            return unique(matches, "目录名相同")

    if log_nonmatches:
        log.info(f"影视中未匹配到条目：{item.name}"
                 f"（tmdb={tmdb or '-'}，影视条目 {len(entries)} 个）", tag=log_tag)
    return None, not_found


def build_matching_index(entries: list[dict]) -> dict:
    """把可能命中的条目预先分组并缓存条目元数据，大库无需为每个来源反复正则解析。"""
    index: dict[Any, Any] = defaultdict(list)
    meta: list[tuple[str, frozenset[str], str, str, str, str, str]] = []
    for pos, entry in enumerate(entries):
        title = entry_title(entry).strip()
        tk = _kind(entry.get("type") or entry.get("category"))
        tids = frozenset(entry_tmdb_ids(entry))
        imdb = str(entry.get("imdb_id") or "").strip().lower()
        bt = strip_title_year(title) if title else ""
        yr = _title_year(title) if title else ""
        dn = directory_name(entry.get("path"))
        meta.append((tk, tids, imdb, title, bt, yr, dn))
        for value in tids:
            if value:
                index["tmdb", value].append(pos)
        if imdb:
            index["imdb", imdb].append(pos)
        if title:
            index["title", title].append(pos)
            if bt:
                index["base_title", bt].append(pos)
        if dn:
            index["directory", dn].append(pos)
    index["_meta"] = meta
    return index


def matching_candidates(item: EmbyItem, entries: list[dict], index: dict) -> list[dict]:
    """按匹配优先级分层召回：高优先级命中时避免拖入同名目录的大桶。"""
    tmdb = str(item.provider_ids.get("Tmdb") or "").strip()
    imdb = str(item.provider_ids.get("Imdb") or "").strip().lower()
    title = (item.name or "").strip()
    tiers: list[tuple[tuple[str, str], ...]] = [
        tuple(k for k in (("tmdb", tmdb), ("imdb", imdb)) if k[1]),
        (("title", title),) if title else (),
        (("base_title", strip_title_year(title)),) if title else (),
        (("directory", directory_name(item.path)),) if item.path else (),
    ]
    meta = index.get("_meta")
    seen: set[int] = set()
    ordered: list[int] = []
    source_kind = _kind(item.item_type)
    for tier in tiers:
        tier_hit = False
        for key in tier:
            for pos in index.get(key, ()):
                if pos not in seen:
                    seen.add(pos)
                    ordered.append(pos)
                if meta is not None and pos < len(meta):
                    tk, e_ids, e_imdb = meta[pos][0], meta[pos][1], meta[pos][2]
                else:
                    e = entries[pos]
                    tk = _kind(e.get("type") or e.get("category"))
                    e_ids = entry_tmdb_ids(e)
                    e_imdb = str(e.get("imdb_id") or "").strip().lower()
                if source_kind and tk and source_kind != tk:
                    continue
                if (tmdb and e_ids and e_ids != {tmdb}) or (imdb and e_imdb and e_imdb != imdb):
                    continue
                tier_hit = True
        if tier_hit:
            break
    if len(ordered) > 1:
        ordered.sort()
    return [entries[pos] for pos in ordered]


def target_conflicts(mappings: Iterable[tuple[str, str]]) -> dict[str, str]:
    """按飞牛 GUID 找出映射到同一目标的不同 Emby ID。"""
    sources: dict[str, set[str]] = defaultdict(set)
    for guid, source_id in mappings:
        if guid and source_id:
            sources[guid].add(source_id)
    return {guid: f"映射冲突：多个 Emby 来源（{'、'.join(sorted(ids))}）对应同一飞牛目标 {guid}，已跳过"
            for guid, ids in sources.items() if len(ids) > 1}


def item_target_conflicts(
    items: list[EmbyItem], entries: list[dict],
    match: Callable[[EmbyItem, list[dict]], tuple[dict | None, str]],
) -> dict[str, tuple[str, str]]:
    if len(items) < 2:
        return {}
    index = build_matching_index(entries)
    mappings = []
    for item in items:
        target, _ = match(item, matching_candidates(item, entries, index))
        if target:
            mappings.append((str(target.get("guid") or target.get("item_guid") or ""), item.id))
    conflicts = target_conflicts(mappings)
    return {source: (guid, conflicts[guid]) for guid, source in mappings if guid in conflicts}
