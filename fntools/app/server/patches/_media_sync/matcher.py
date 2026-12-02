"""飞牛影视条目拉取、标识归一化、五层匹配策略与索引加速。"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Callable, Iterable

from clients.emby import EmbyItem
from clients.media import MediaClient
from core import log as _log

MEDIA_NOT_FOUND = "飞牛影视中未找到对应条目"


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
    match = re.fullmatch(r"(?:t[tm])?\s*(\d+)", str(trim_id or "").strip().lower())
    return match.group(1) if match else ""


def tmdb_matches_trim(tmdb: str, trim_id: str) -> bool:
    found = trim_tmdb(trim_id)
    return bool(found and tmdb) and found == str(tmdb).strip()


def entry_tmdb_ids(entry: dict) -> set[str]:
    found = trim_tmdb(entry.get("trim_id"))
    ids = {found} if found else set()
    blob = f"{entry.get('path') or ''} {entry_title(entry)}"
    ids.update(re.findall(r"(?i)(?<![\w])tmdbid=(\d+)(?!\d)", blob))
    return ids


def strip_title_year(title: str) -> str:
    return re.sub(r"\s*[\(（]\d{4}[\)）]\s*$", "", title).strip()


def directory_name(path: str) -> str:
    return norm_path(path).rsplit("/", 1)[-1]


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

    def kind(value: Any) -> str:
        val = str(value or "").lower()
        return {"movie": "movie", "series": "series", "tv": "series",
                "boxset": "collection", "collection": "collection",
                "season": "season", "episode": "episode"}.get(val, val)

    source_kind = kind(item.item_type)
    candidates = []
    identities = {}
    for entry in entries:
        target_kind = kind(entry.get("type") or entry.get("category"))
        if source_kind and target_kind and source_kind != target_kind:
            continue
        ids = entry_tmdb_ids(entry)
        target_imdb = str(entry.get("imdb_id") or "").strip().lower()
        if (tmdb and ids and ids != {tmdb}) or (imdb and target_imdb and target_imdb != imdb.lower()):
            continue
        candidates.append(entry)
        identities[id(entry)] = (ids, target_imdb)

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

    strong = [entry for entry in candidates if
              (tmdb and tmdb in identities[id(entry)][0]) or
              (imdb and imdb.lower() == identities[id(entry)][1])]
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
        def title_year(title: str) -> str:
            m = re.search(r"[\(（](\d{4})[\)）]\s*$", title)
            return m.group(1) if m else ""
        source_year = title_year(want)
        matches = [e for e in candidates if strip_title_year(entry_title(e)) == want_base
                   and not (source_year and title_year(entry_title(e)) and
                            source_year != title_year(entry_title(e)))]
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
    """把可能命中的条目预先分组，大库无需为每个来源重新遍历影视列表。"""
    index: dict[tuple[str, str], list[int]] = defaultdict(list)
    for pos, entry in enumerate(entries):
        title = entry_title(entry).strip()
        keys = [("tmdb", value) for value in entry_tmdb_ids(entry)]
        keys.extend((
            ("imdb", str(entry.get("imdb_id") or "").strip().lower()),
            ("title", title),
            ("base_title", strip_title_year(title)),
            ("directory", directory_name(entry.get("path"))),
        ))
        for k, value in keys:
            if value:
                index[k, value].append(pos)
    return index


def matching_candidates(item: EmbyItem, entries: list[dict], index: dict) -> list[dict]:
    title = item.name.strip()
    keys = (
        ("tmdb", str(item.provider_ids.get("Tmdb") or "").strip()),
        ("imdb", str(item.provider_ids.get("Imdb") or "").strip().lower()),
        ("title", title),
        ("base_title", strip_title_year(title)),
        ("directory", directory_name(item.path)),
    )
    positions = {pos for key in keys for pos in index.get(key, ())}
    return [entries[pos] for pos in sorted(positions)]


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
