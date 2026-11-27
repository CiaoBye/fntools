"""Emby 与飞牛影视媒体库目录作用域与榜单 .strm 过滤规则。"""
from __future__ import annotations

from typing import Any

from clients.emby import EmbyClient, EmbyItem
from clients.media import MediaClient
from core import log as _log

# 飞牛影视只有电影和剧集，没有合集；Emby 的 BoxSet 永远匹配不到目标，
# 不参与同步，避免每轮都被记为「未匹配」并反复重试。
SYNC_ITEM_TYPES = "Movie,Series"
_SYNC_TYPE_SET = frozenset(SYNC_ITEM_TYPES.split(","))


class LibraryScopeError(RuntimeError):
    """读取媒体库目录失败（不同于「读取成功但对应不上」）。"""


def path_parts(path: Any) -> tuple[str, ...]:
    return tuple(x for x in str(path or "").replace("\\", "/").split("/") if x)


def same_dir(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """两端看到的是不是同一个目录：末尾至少两级相同，或两个路径完全一致。

    只有一级相同（如 /Media 对 /vol1/x/Media）太宽泛，会把无关目录当成同一个库；
    这种情况交给调用方按库名对应。
    """
    common = 0
    for x, y in zip(reversed(a), reversed(b)):
        if x != y:
            break
        common += 1
    return common >= 2 or (common > 0 and common == len(a) == len(b))


class LibraryScope:
    """Emby 与飞牛影视「两边都有」的媒体库；只有落在这些库目录下的 Emby 条目才同步。"""

    def __init__(self, shared: list[dict], emby_only: list[str]):
        self.shared = shared          # [{name, fn_name, locations: [parts]}]
        self.emby_only = emby_only    # Emby 独有的媒体库名

    def contains(self, item: EmbyItem) -> bool:
        parts = path_parts(item.path)
        return any(parts[:len(loc)] == loc
                   for lib in self.shared for loc in lib["locations"])

    def summary(self) -> dict:
        return {"shared": [lib["name"] for lib in self.shared], "emby_only": self.emby_only}


def build_library_scope(emby_folders: list[dict], fn_libraries: list[dict]) -> LibraryScope | None:
    """按目录（末尾逐级相同）或库名对应两边媒体库。

    一个都对应不上时返回 None：多半是 Emby 不在本机、路径完全不同，
    此时调用方退回「按全部条目匹配」，不把同步整体关掉。
    """
    fn = [(lib.get("title", ""), [path_parts(d) for d in lib.get("dirs") or []])
          for lib in fn_libraries]
    shared, emby_only = [], []
    for folder in emby_folders:
        locations = [path_parts(x) for x in folder.get("locations") or []]
        locations = [loc for loc in locations if loc]
        match = next((name for name, dirs in fn
                      if any(same_dir(loc, d) for loc in locations for d in dirs)), None)
        if match is None:
            match = next((name for name, _ in fn if name and name == folder.get("name")), None)
        if match is not None and locations:
            shared.append({"name": folder.get("name", ""), "fn_name": match, "locations": locations})
        else:
            emby_only.append(folder.get("name", ""))
    return LibraryScope(shared, emby_only) if shared else None


def tmdb_key(item: EmbyItem) -> tuple[str, str] | None:
    tmdb = str((item.provider_ids or {}).get("Tmdb") or "").strip()
    return (item.item_type, tmdb) if tmdb else None


def is_strm(item: EmbyItem) -> bool:
    return (item.path or "").lower().endswith(".strm")


def is_syncable(item: EmbyItem) -> bool:
    """只同步飞牛影视能对应上的条目：电影/剧集，且不是 .strm。"""
    return item.item_type in _SYNC_TYPE_SET and not is_strm(item)


def drop_list_duplicates(items: list[EmbyItem]) -> tuple[list[EmbyItem], list[EmbyItem]]:
    """同一部片在多个 Emby 库出现时，丢弃 .strm 榜单条目，只保留真实媒体文件条目。"""
    real = {tmdb_key(i) for i in items if not is_strm(i) and tmdb_key(i)}
    kept, dropped = [], []
    for item in items:
        (dropped if is_strm(item) and tmdb_key(item) in real else kept).append(item)
    return kept, dropped


def valid_season_number(value: Any) -> int | None:
    """只接受非负整型季号，拒绝 bool / float / 字符串 / 负数，避免 int(1.8) 误落到第 1 季。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def resolve_library_scope(
    emby: EmbyClient,
    media: MediaClient,
    folders: list[dict] | None = None,
    *,
    log: Any = _log,
    log_tag: str = "emby-poster-sync",
) -> LibraryScope | None:
    """读取两边媒体库目录并对应；读取失败抛 LibraryScopeError 防止误同步榜单库。"""
    try:
        if folders is None:
            folders = emby.virtual_folders()
        libraries = media.mdb_libraries()
        if not isinstance(folders, list) or not isinstance(libraries, list):
            raise TypeError("媒体库列表格式异常")
        for f in folders:
            if not isinstance(f, dict):
                raise TypeError("Emby 媒体库条目格式异常")
            locs = f.get("locations")
            if locs is not None and (not isinstance(locs, list) or any(not isinstance(x, str) for x in locs)):
                raise TypeError("Emby 媒体库目录列表格式异常")
        for lib in libraries:
            if not isinstance(lib, dict):
                raise TypeError("飞牛媒体库条目格式异常")
            dirs = lib.get("dirs")
            if dirs is not None and (not isinstance(dirs, list) or any(not isinstance(x, str) for x in dirs)):
                raise TypeError("飞牛媒体库目录列表格式异常")
        scope = build_library_scope(folders, libraries)
    except Exception as exc:
        log.warn(f"读取媒体库目录失败，本轮不同步、保留基线，稍后重试：{exc}", tag=log_tag)
        raise LibraryScopeError(f"读取媒体库目录失败：{exc}") from None
    if scope is None:
        log.warn("未能对应 Emby 与飞牛影视的媒体库目录，按全部 Emby 条目匹配", tag=log_tag)
    return scope
