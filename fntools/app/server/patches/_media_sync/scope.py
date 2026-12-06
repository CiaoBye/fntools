"""Emby 与飞牛影视媒体库目录作用域与榜单 .strm 过滤规则。"""
from __future__ import annotations

from typing import Any

from clients.emby import EmbyClient, EmbyItem
from clients.media import MediaClient
from core import log as _log

SYNC_ITEM_TYPES = "Movie,Series"
_SYNC_TYPE_SET = frozenset(SYNC_ITEM_TYPES.split(","))


class LibraryScopeError(RuntimeError):
    """读取媒体库目录失败。"""


def path_parts(path: Any) -> tuple[str, ...]:
    return tuple(x for x in str(path or "").replace("\\", "/").split("/") if x)


def same_dir(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    common = 0
    for x, y in zip(reversed(a), reversed(b)):
        if x != y:
            break
        common += 1
    return common >= 2 or (common > 0 and common == len(a) == len(b))


class LibraryScope:
    def __init__(self, shared: list[dict], emby_only: list[str]):
        self.shared = shared
        self.emby_only = emby_only

    def contains(self, item: EmbyItem) -> bool:
        parts = path_parts(item.path)
        return any(parts[:len(loc)] == loc for lib in self.shared for loc in lib["locations"])

    def summary(self) -> dict:
        return {"shared": [lib["name"] for lib in self.shared], "emby_only": self.emby_only}


def build_library_scope(emby_folders: list[dict], fn_libraries: list[dict]) -> LibraryScope | None:
    fn = [(lib.get("title", ""), [path_parts(d) for d in lib.get("dirs") or []]) for lib in fn_libraries]
    shared, emby_only = [], []
    for folder in emby_folders:
        locations = [loc for x in (folder.get("locations") or []) if (loc := path_parts(x))]
        match = (next((name for name, dirs in fn if any(same_dir(loc, d) for loc in locations for d in dirs)), None)
                 or next((name for name, _ in fn if name and name == folder.get("name")), None))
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
    return item.item_type in _SYNC_TYPE_SET and not is_strm(item)


def drop_list_duplicates(items: list[EmbyItem]) -> tuple[list[EmbyItem], list[EmbyItem]]:
    real = {k for i in items if not is_strm(i) and (k := tmdb_key(i))}
    kept, dropped = [], []
    for item in items:
        (dropped if is_strm(item) and tmdb_key(item) in real else kept).append(item)
    return kept, dropped


def valid_season_number(value: Any) -> int | None:
    return None if isinstance(value, bool) or not isinstance(value, int) or value < 0 else value


def resolve_library_scope(
    emby: EmbyClient, media: MediaClient, folders: list[dict] | None = None,
    *, log: Any = _log, log_tag: str = "emby-poster-sync",
) -> LibraryScope | None:
    try:
        folders = emby.virtual_folders() if folders is None else folders
        libraries = media.mdb_libraries()
        if not isinstance(folders, list) or not isinstance(libraries, list):
            raise TypeError("媒体库列表格式异常")
        for items_list, key, label in ((folders, "locations", "Emby"), (libraries, "dirs", "飞牛")):
            for entry in items_list:
                if not isinstance(entry, dict):
                    raise TypeError(f"{label} 媒体库条目格式异常")
                vals = entry.get(key)
                if vals is not None and (not isinstance(vals, list) or any(not isinstance(x, str) for x in vals)):
                    raise TypeError(f"{label} 媒体库目录列表格式异常")
        scope = build_library_scope(folders, libraries)
    except Exception as exc:
        log.warn(f"读取媒体库目录失败，本轮不同步、保留基线，稍后重试：{exc}", tag=log_tag)
        raise LibraryScopeError(f"读取媒体库目录失败：{exc}") from None
    if scope is None:
        log.warn("未能对应 Emby 与飞牛影视的媒体库目录，按全部 Emby 条目匹配", tag=log_tag)
    return scope
