"""补丁：Emby → 飞牛影视 海报同步。

背景（调研结论）
----------------
飞牛影视入库时会把媒体文件夹里的图片**拷贝**到自己的图片库
（`/vol1/@appmeta/trim.media/img/<xx>/<yy>/local_<uuid4>.jpg`），
索引里保存的是那份副本。因此之后在媒体文件夹里替换海报文件，
飞牛影视不会回头重读 —— 这正是"改了海报不生效"的原因。

本补丁的解法：以 Emby 为源，把 Emby 当前的图片推回飞牛影视的索引。

触发方式
--------
1. Emby Webhooks 插件 → POST /hook/emby/<token>（实时，推荐）
2. 定时轮询 Emby 的图片版本标记（兜底，防漏事件）

安全性
------
* 停用会停止后续同步，已同步的远端图片不会自动恢复
* 轮询只在保存并读回确认后提交图片版本，失败保留重试
* 支持 dry-run 预览将要同步的条目
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from clients.emby import (EmbyClient, EmbyFetchError, EmbyItem,
                          is_oversize_error, is_raster_image as _is_raster_image,
                          parse_webhook, shrink_to_limit)
from clients.media import (MEDIA_UPLOAD_MAX_BYTES, MediaClient, base_from_host,
                           discover_local_token, is_loopback_base)
from core import log as _log
from core import store as _store
from core.patch import (ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus,
                        defer_initial_sync, register)


# 飞牛影视只有电影和剧集，没有合集；Emby 的 BoxSet 永远匹配不到目标，
# 不参与同步，避免每轮都被记为「未匹配」并反复重试。
SYNC_ITEM_TYPES = "Movie,Series"
SEASON_FIELDS = "ImageTags,SeriesId,SeriesName,ParentId,IndexNumber"
# 保存时要回传整个编辑表单；角色名过长的季会被影视拒绝（Invalid Params，实测 108 字符失败、51 字符正常）。
SEASON_CREDIT_ROLE_MAX = 50

# 飞牛影视刮削/重建条目期间，写入会短暂返回「Item 不存在」「人物不存在」等错误。
# 出现失败时按此间隔（秒）提前重试，用完后交回常规轮询。
QUICK_RETRY_DELAYS = (120, 300, 900)

MEDIA_NOT_FOUND = "飞牛影视中未找到对应条目"

# 未配置 image_types 时的默认值（与 core.store 的默认配置一致），全模块只用这一处。
DEFAULT_IMAGE_TYPES = ("Primary", "Backdrop", "Logo")

# 飞牛影视编辑表单只有 posters / backdrops / logos 三个图片字段；
# Thumb、Banner 等类型写不进去，读取配置时直接过滤为 skipped，不进入重试。
SUPPORTED_IMAGE_TYPES = ("Primary", "Backdrop", "Logo")

# webhook 队列按条目去重；超出上限的事件交给定时轮询补齐。
WEBHOOK_QUEUE_LIMIT = 500

# 面板手动操作等待同步锁的时间（秒）；超时返回「正在同步」而不是一直挂起。
MANUAL_LOCK_TIMEOUT = 5
EXCEPTION_CACHE_SECONDS = 45
EXCEPTION_REASONS = (
    "sync_failed", "season_failed", "scan_failed", "ambiguous", "unmatched",
    "outside_library", "duplicate", "strm", "no_image",
)


def image_types_of(cfg: dict) -> tuple[list[str], list[str]]:
    """从配置取出要同步的图片类型：(飞牛支持的类型, 不支持而跳过的类型)。"""
    raw = cfg.get("image_types") if isinstance(cfg, dict) else None
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.split(",")]
    if not isinstance(raw, (list, tuple)) or not raw:
        raw = list(DEFAULT_IMAGE_TYPES)
    supported: list[str] = []
    unsupported: list[str] = []
    for kind in raw:
        if not isinstance(kind, str) or not kind:
            continue
        target = supported if kind in SUPPORTED_IMAGE_TYPES else unsupported
        if kind not in target:
            target.append(kind)
    return supported, unsupported


def _baseline_tags(entry: Any, kinds) -> dict[str, str]:
    """读取基线条目里已确认的各类型图片标记（兼容旧格式：整条 tags 一次提交）。

    旧版基线同样是 {"tags": {类型: 标记}}，只是整条一起提交；按类型读取即可直接沿用，
    不支持的类型（旧版可能记录过 Thumb 等）在这里被丢弃。
    """
    tags = entry.get("tags") if isinstance(entry, dict) else None
    if not isinstance(tags, dict):
        return {}
    return {k: str(tags[k] or "") for k in kinds if k in tags}


def _completed_types(item: EmbyItem, result: dict, kinds) -> set[str]:
    """sync_item 结果里已完成的图片类型：已同步、已跳过，或 Emby 侧本就没有该图。"""
    if not isinstance(result, dict) or result.get("unmatched"):
        return set()
    done = {str(kind).removesuffix("(dry-run)") for kind in result.get("synced") or []}
    done |= {str(kind) for kind in result.get("skipped") or []}
    return {kind for kind in kinds if kind in done or not item.has_image(kind)}


def _image_suffix(data: bytes) -> str:
    """按魔数决定上传文件后缀（飞牛按扩展名推断 Content-Type）。"""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".png"


def _describe_failures(failures: list, limit: int = 3) -> str:
    """把失败条目压成一行（条目名：原因），让状态卡片直接说明是哪一部、为什么。"""
    parts = []
    for failure in failures[:limit]:
        if isinstance(failure, dict):
            name = str(failure.get("name") or "").strip()
            error = str(failure.get("error") or "未知错误")[:80]
            parts.append(f"{name}：{error}" if name else error)
        else:
            parts.append(str(failure)[:80])
    more = f" 等 {len(failures)} 项" if len(failures) > limit else ""
    return "；".join(parts) + more


class LibraryScopeError(RuntimeError):
    """读取媒体库目录失败（不同于「读取成功但对应不上」）。"""


def _is_syncable(item: EmbyItem) -> bool:
    """只同步飞牛影视能对应上的条目：电影/剧集，且不是 .strm。

    .strm 只出现在榜单类库（如「电影100」），飞牛影视没有建这些库；
    与真实库重复的会把角标海报带过去，只有 .strm 的说明本地文件还在下载，都不应同步。
    """
    return item.item_type in SYNC_ITEM_TYPES.split(",") and not _is_strm(item)


def _path_parts(path: Any) -> tuple[str, ...]:
    return tuple(x for x in str(path or "").replace("\\", "/").split("/") if x)


def _same_dir(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """两端看到的是不是同一个目录：末尾至少两级相同，或两个路径完全一致。

    只有一级相同（如 /Media 对 /vol1/x/Media）太宽泛，会把无关目录当成同一个库；
    这种情况交给调用方按库名对应。

    Emby 常跑在容器里（/Media/...）或别的机器上（D:\\Media\\...、\\\\nas\\share\\...），
    飞牛影视看到的是宿主机路径（/vol2/1000/Media/...），所以只比较末尾几级。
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
        parts = _path_parts(item.path)
        return any(parts[:len(loc)] == loc
                   for lib in self.shared for loc in lib["locations"])

    def summary(self) -> dict:
        return {"shared": [lib["name"] for lib in self.shared], "emby_only": self.emby_only}


def build_library_scope(emby_folders: list[dict], fn_libraries: list[dict]) -> LibraryScope | None:
    """按目录（末尾逐级相同）或库名对应两边媒体库。

    一个都对应不上时返回 None：多半是 Emby 不在本机、路径完全不同，
    此时调用方退回「按全部条目匹配」，不把同步整体关掉。
    """
    fn = [(lib.get("title", ""), [_path_parts(d) for d in lib.get("dirs") or []])
          for lib in fn_libraries]
    shared, emby_only = [], []
    for folder in emby_folders:
        locations = [_path_parts(x) for x in folder.get("locations") or []]
        locations = [loc for loc in locations if loc]
        match = next((name for name, dirs in fn
                      if any(_same_dir(loc, d) for loc in locations for d in dirs)), None)
        if match is None:
            match = next((name for name, _ in fn if name and name == folder.get("name")), None)
        if match is not None and locations:
            shared.append({"name": folder.get("name", ""), "fn_name": match, "locations": locations})
        else:
            emby_only.append(folder.get("name", ""))
    return LibraryScope(shared, emby_only) if shared else None


def _tmdb_key(item: EmbyItem) -> tuple[str, str] | None:
    tmdb = str((item.provider_ids or {}).get("Tmdb") or "").strip()
    return (item.item_type, tmdb) if tmdb else None


def _is_strm(item: EmbyItem) -> bool:
    return (item.path or "").lower().endswith(".strm")


def drop_list_duplicates(items: list[EmbyItem]) -> tuple[list[EmbyItem], list[EmbyItem]]:
    """同一部片在多个 Emby 库出现时，丢弃 .strm 榜单条目，只保留真实媒体文件条目。

    榜单类库（如「电影100」）的海报常被加上排名、规格等角标；它们与真实库条目 TMDB 相同，
    若也同步，会把角标海报覆盖到飞牛里的真实条目上。榜单里独有的片子（没有真实库副本）照常同步。
    """
    real = {_tmdb_key(i) for i in items if not _is_strm(i) and _tmdb_key(i)}
    kept, dropped = [], []
    for item in items:
        (dropped if _is_strm(item) and _tmdb_key(item) in real else kept).append(item)
    return kept, dropped


def _valid_season_number(value: Any) -> int | None:
    """只接受非负整型季号，拒绝 bool / float / 字符串 / 负数，避免 int(1.8) 误落到第 1 季。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


class EmbyPosterSync(Patch):
    _webhook_lock = threading.RLock()
    meta = PatchMeta(
        group="media",
        id="emby-poster-sync",
        name="Emby 海报同步到飞牛影视",
        desc="Emby 的海报（含各季海报）、背景图变更后自动同步到飞牛影视，支持 Webhook 与定时扫描。",
        version="0.1.0",
        mode="service",
        file_recovery_required=False,
        risk="medium",
        needs_root=False,
        reversible=True,
        config_schema={
            "emby_url": {"type": "string", "title": "Emby 地址",
                         "default": "http://192.168.1.100:8096"},
            "emby_token": {"type": "string", "title": "Emby API Key",
                           "description": "Emby 后台 → 高级 → API 密钥", "secret": True},
            "media_base": {"type": "string", "title": "飞牛影视地址",
                           "default": "http://127.0.0.1:5666"},
            "media_token": {"type": "string", "title": "飞牛影视 Token",
                            "description": "登录飞牛影视后从浏览器 Local Storage 获取",
                            "secret": True},
            "image_types": {"type": "array", "title": "同步的图片类型",
                            "items": {"type": "string"},
                            "default": list(DEFAULT_IMAGE_TYPES)},
            "sync_mode": {"type": "string", "title": "同步方式",
                          "enum": ["upload"], "default": "upload",
                          "description": "下载 Emby 当前图片并上传到影视"},
            "max_width": {"type": "integer", "title": "图片最大宽度", "default": 2000},
            "poll_interval": {"type": "integer", "title": "轮询间隔（秒，0=关闭）",
                              "default": 300},
            "first_run_mode": {"type": "string", "title": "首次运行策略",
                               "enum": ["baseline", "sync"], "default": "baseline",
                               "description": "baseline=只建立基线不主动同步（推荐）；"
                                              "sync=首次即全量对齐"},
        },
        docs="Emby 侧需安装 Webhooks 插件，地址填 http://<NAS_IP>:18080/hook/emby/<token>",
    )

    # ---- 内部工具 -----------------------------------------------------------
    def __init__(self):
        self._exception_scan_lock = threading.Lock()
        self._exception_cache = None

    def _cfg(self, ctx: PatchContext) -> dict:
        cfg = dict(ctx.settings)
        cfg.update(_store.CONFIG.all())
        return cfg

    def _emby(self, cfg: dict) -> EmbyClient:
        return EmbyClient(cfg.get("emby_url", "").strip(),
                          cfg.get("emby_token", "").strip())

    def _media(self, cfg: dict) -> MediaClient:
        base = (cfg.get("media_base") or "").strip()
        if not base:
            base = base_from_host(cfg.get("media_host", "") or "127.0.0.1")
        return MediaClient(base, cfg.get("media_token", "").strip())

    def _library_scope(self, emby: EmbyClient, media: MediaClient,
                       folders: list[dict] | None = None) -> LibraryScope | None:
        """读取两边媒体库目录并对应。

        * 读取失败（接口异常、格式不对）→ 抛 LibraryScopeError，调用方中止本轮并保留基线；
          绝不能退回全部条目，否则榜单库的角标海报会被写进真实条目；
        * 读取成功但一个都对应不上 → 返回 None，按全部条目匹配（Emby 不在本机等情况）。
        """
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
            _log.warn(f"读取媒体库目录失败，本轮不同步、保留基线，稍后重试：{exc}", tag=self.meta.id)
            raise LibraryScopeError(f"读取媒体库目录失败：{exc}") from None
        if scope is None:
            _log.warn("未能对应 Emby 与飞牛影视的媒体库目录，按全部 Emby 条目匹配",
                      tag=self.meta.id)
        return scope

    def _in_scope(self, items: list[EmbyItem], emby: EmbyClient,
                  media: MediaClient) -> list[EmbyItem]:
        scope = self._library_scope(emby, media)
        return [i for i in items if _is_syncable(i) and (scope is None or scope.contains(i))]

    # ---- 状态检查 -----------------------------------------------------------
    def check(self, ctx: PatchContext) -> PatchStatus:
        cfg = self._cfg(ctx)
        st = _store.patch_state(self.meta.id)
        enabled = bool(st.get("enabled"))
        details: dict[str, Any] = {}
        messages: list[str] = []
        failures: list[dict] = []

        emby_ok, emby_msg = self._emby(cfg).test()
        details["emby"] = {"ok": emby_ok, "message": emby_msg}
        if not emby_ok:
            messages.append(f"Emby 不可用：{emby_msg}")

        media = self._media(cfg)
        # 状态检查在服务启动与面板刷新路径上：凭据探测只取上次结果，必要时在后台重新探测。
        old_tok = str(cfg.get("media_token") or "").strip()
        if not old_tok:
            detected = discover_local_token(media.base, wait=False)
            if detected:
                if _store.commit_discovered_media_token(media.base, detected, expected_old_token=""):
                    cfg["media_token"] = detected
                    media.token = detected

        if cfg.get("media_token"):
            media_ok, media_msg = media.check_token()
            if not media_ok:
                prev_tok = str(cfg.get("media_token") or "").strip()
                detected = discover_local_token(media.base, wait=False)
                if detected and detected != prev_tok:
                    if _store.commit_discovered_media_token(media.base, detected, expected_old_token=prev_tok):
                        cfg["media_token"] = detected
                        media.token = detected
                        media_ok, media_msg = media.check_token()
        else:
            media_ok, media_msg = False, "正在等待自动读取影视凭据"
        details["media"] = {"ok": media_ok, "message": media_msg}
        if not media_ok:
            messages.append(f"飞牛影视不可用：{media_msg}")

        if enabled:
            stats = st.get("stats") or {}
            details["stats"] = stats
            last_result = st.get("last_result") or {}
            # 旧版把「影视库里不存在」也记作失败；它不代表已匹配影片的写入失败。
            previous_errors = [*(last_result.get("errors") or []),
                               *(st.get("recent_item_errors") or {}).values(),
                               *(st.get("last_scan_errors") or [])]
            missing = lambda e: isinstance(e, dict) and e.get("error") == MEDIA_NOT_FOUND
            failures = [e for e in previous_errors if not missing(e)]
            unmatched_items = last_result.get("unmatched") or []
            ambiguous = [u for u in unmatched_items if isinstance(u, dict) and u.get("ambiguous")]
            unmatched = len(unmatched_items) - len(ambiguous) + sum(
                missing(e) for e in previous_errors)
            if failures:
                details["sync_errors"] = failures
                summary = _describe_failures(failures)
                retry_at = EmbyPosterSync._retry_at
                if retry_at and int(cfg.get("poll_interval") or 0) > 0:
                    minutes = max(1, round((retry_at - time.monotonic()) / 60))
                    messages.append(f"最近同步有 {len(failures)} 个条目失败（{summary}），约 {minutes} 分钟后自动重试")
                else:
                    messages.append(f"最近同步有 {len(failures)} 个条目失败（{summary}），等待重试")
            if ambiguous:
                details["ambiguous"] = ambiguous
                names = "、".join(str(u.get("name")) for u in ambiguous[:3])
                messages.append(f"{len(ambiguous)} 个条目在飞牛影视中对应多个条目（{names}），"
                                f"可能识别错误，请在飞牛影视中修正匹配")
            if unmatched:
                details["unmatched_count"] = unmatched
                messages.append(f"{unmatched} 个 Emby 条目不在飞牛影视库中，已跳过")
            if int(cfg.get("poll_interval") or 0) <= 0:
                messages.append("定时轮询已关闭，仅手动扫描或 Webhook 可触发同步")
            webhook = st.get("webhook") or {}
            if isinstance(webhook, dict) and webhook:
                details["webhook"] = webhook
                if webhook.get("warning"):
                    messages.append(str(webhook["warning"]))
            _, unsupported = image_types_of(cfg)
            if unsupported:
                messages.append(f"飞牛影视不支持 {'、'.join(unsupported)} 图片，已跳过")

        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=emby_ok and media_ok and not failures,
            message="；".join(messages) if messages else "就绪",
            details=details,
        )

    # ---- 应用 / 回滚 ---------------------------------------------------------
    def apply(self, ctx: PatchContext) -> ApplyResult:
        cfg = self._cfg(ctx)
        actions: list[str] = []
        warnings: list[str] = []

        emby_ok, emby_msg = self._emby(cfg).test()
        if not emby_ok:
            return ApplyResult(ok=False, message=f"Emby 连接失败：{emby_msg}")
        actions.append(f"Emby 连接正常（{emby_msg}）")

        media = self._media(cfg)
        if not cfg.get("media_token"):
            detected = discover_local_token(media.base)
            if detected:
                if ctx.dry_run or _store.commit_discovered_media_token(media.base, detected, expected_old_token=""):
                    cfg["media_token"] = detected
                    media.token = detected

        if cfg.get("media_token"):
            media_ok, media_msg = media.check_token()
            if not media_ok:
                warnings.append(f"飞牛影视凭据暂不可用：{media_msg}")
            else:
                actions.append("飞牛影视凭据已就绪")
        else:
            warnings.append("尚未自动获取到飞牛影视凭据，将在后台继续尝试")

        if not ctx.dry_run:
            # 记录 webhook token（供 Emby 回调使用）
            token = cfg.get("webhook_token") or _store.CONFIG.get("webhook_token")
            if not token:
                token = secrets.token_urlsafe(24)
                _store.CONFIG.set("webhook_token", token)

            # 尝试静默在 Emby 端注册 Webhook（会移除同一 token 的旧地址）
            try:
                host = cfg.get("media_host") or "127.0.0.1"
                hook_url = f"http://{host}:18080/hook/emby/{token}"
                emby_client = self._emby(cfg)
                hook_ok, hook_msg = emby_client.ensure_webhook(hook_url)
                webhook_state = {"ok": bool(hook_ok), "message": hook_msg, "host": host}
                if hook_ok:
                    actions.append(f"Emby Webhook：{hook_msg}")
                    if (is_loopback_base(f"http://{host}")
                            and not is_loopback_base(cfg.get("emby_url") or "")):
                        # Emby 不在本机时，它访问 127.0.0.1 访问的是它自己，回调永远到不了 FnTools。
                        webhook_state["warning"] = (
                            f"Webhook 回调地址使用 {host}，而 Emby 不在本机，Emby 可能无法访问该地址；"
                            "请在设置中把「NAS 地址」改为 Emby 可访问的局域网 IP，否则只能依靠定时轮询")
                        warnings.append(webhook_state["warning"])
                _store.set_patch_state(self.meta.id, webhook=webhook_state)
            except Exception:
                pass

            _store.set_patch_state(self.meta.id, started_at=time.strftime("%Y-%m-%d %H:%M:%S"))

            # 启用时立刻建基线/复查一次，避免"启用后毫无动静、要等一个轮询周期"。
            # 升级回调里不做：整库扫描可能耗时数分钟并卡住安装进度，
            # 服务重启后由 on_start 的启动复查完成。
            if defer_initial_sync():
                actions.append("首轮扫描推迟到服务启动后在后台进行")
            elif cfg.get("media_token"):
                try:
                    first = self.poll_once()
                    if first.get("first_run"):
                        actions.append(f"已建立基线（{first['checked']} 个条目），"
                                       f"之后的变更会自动同步")
                    elif first.get("changed"):
                        actions.append(f"立即复查：{first['changed']} 个条目有变化，"
                                       f"已同步 {len(first['synced'])} 个")
                    else:
                        actions.append(f"立即复查：{first['checked']} 个条目，无变化")
                except Exception as exc:
                    warnings.append(f"建立基线失败（不影响后续同步）：{exc}")
            else:
                warnings.append("跳过首次扫描：尚未配置影视凭据")

            self._start_worker()
            actions.append("定时轮询已启动")
        else:
            actions.append("（预演模式）不会真正写回图片")

        return ApplyResult(ok=True, message="海报同步已启用", actions=actions,
                           warnings=warnings)

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="（预演）停止海报同步")
        # Cancel before waiting on the shared sync lock, so a long poll can
        # stop between downloads/writes instead of finishing the whole library.
        if not self._stop_worker():
            return ApplyResult(ok=False, message="正在等待同步请求结束，尚未完成停用，请稍后重试")
        self._clear_webhook_queue()
        with self._webhook_lock:
            _store.set_patch_state(self.meta.id, enabled=False)
        return ApplyResult(ok=True, message="海报同步已停用（已同步的远端图片不会自动恢复；"
                                            "FnTools 加的海报锁定可在补丁接口 /unlock-locked 解除）")

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        """应用后校验。

        注意：**不能**在这里检查 `enabled` 状态 —— 那个状态是 enable() 在
        verify 通过之后才写入的，检查它会造成死锁（永远校验失败）。
        这里只校验"本补丁运行所需的前置条件是否就绪"。
        """
        token = _store.CONFIG.get("webhook_token")
        if not token:
            return False, "webhook token 未生成"
        # 轮询线程是否起来了（这才是本补丁的实际运行状态）
        cls = EmbyPosterSync
        if not (cls._thread and cls._thread.is_alive()):
            return False, "同步线程未启动"
        return True, ""

    def on_start(self, ctx: PatchContext) -> None:
        if _store.patch_state(self.meta.id).get("enabled"):
            self._start_worker()
            # 服务重启后立刻复查一次（补丁运行期间可能发生变更），
            # 让用户不必等满一个轮询周期才看到效果。
            timer = threading.Timer(5.0, self._initial_scan, args=(self._stop_flag,))
            timer.daemon = True
            EmbyPosterSync._startup_timer = timer
            timer.start()

    def on_stop(self, ctx: PatchContext) -> None:
        self._stop_worker()

    def _initial_scan(self, stop: threading.Event | None = None) -> None:
        try:
            if stop is not None and stop.is_set():
                return
            cfg = _store.CONFIG.all()
            if not cfg.get("emby_token"):
                return
            result = self.poll_once(stop=stop)
            if result.get("changed"):
                _log.info(f"启动复查：检查 {result['checked']}，"
                          f"变化 {result['changed']}，已同步 {len(result['synced'])}",
                          tag=self.meta.id)
        except Exception as exc:
            _log.warn(f"启动复查失败：{exc}", tag=self.meta.id)

    # ---- 工作线程（轮询兜底） ------------------------------------------------
    _thread: threading.Thread | None = None
    _stop_flag: threading.Event | None = None
    _startup_timer: threading.Timer | None = None
    _worker_lock = threading.RLock()
    _retry_at: float = 0.0
    _retry_count: int = 0

    def _start_worker(self) -> None:
        cls = EmbyPosterSync
        with cls._worker_lock:
            if cls._thread and cls._thread.is_alive():
                if cls._stop_flag and cls._stop_flag.is_set():
                    raise RuntimeError("上次同步线程尚未退出，请稍后重试启用")
                return
            cls._stop_flag = threading.Event()
            cls._thread = threading.Thread(target=self._poll_loop,
                                           args=(cls._stop_flag,), daemon=True,
                                           name="fntools-poster-poll")
            cls._thread.start()
        _log.info("海报同步轮询线程已启动", tag=self.meta.id)

    def _stop_worker(self) -> bool:
        cls = EmbyPosterSync
        with cls._worker_lock:
            if cls._startup_timer:
                cls._startup_timer.cancel()
                cls._startup_timer = None
            if cls._stop_flag:
                cls._stop_flag.set()
            thread = cls._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=10)
        with cls._worker_lock:
            if thread and thread.is_alive():
                return False
            if cls._thread is thread:
                cls._thread = None
        _log.info("海报同步轮询线程已停止", tag=self.meta.id)
        return True

    def _poll_loop(self, stop: threading.Event) -> None:
        cls = EmbyPosterSync
        next_regular = 0.0
        while not stop.is_set():
            cfg = _store.CONFIG.all()
            interval = int(cfg.get("poll_interval") or 0)
            if interval <= 0:
                stop.wait(30)
                continue
            now = time.monotonic()
            due = min(next_regular, cls._retry_at or next_regular)
            if now < due:
                # 分段等待：期间可能有手动扫描安排了提前重试，或间隔被修改。
                stop.wait(min(due - now, 30))
                continue
            if now >= next_regular:
                next_regular = now + interval
            with cls._worker_lock:
                cls._retry_at = 0.0
            try:
                self.poll_once(stop=stop)
            except Exception as exc:
                _log.error(f"轮询异常：{exc}", tag=self.meta.id)

    # ---- 核心业务 -----------------------------------------------------------
    def poll_once(self, *, dry_run: bool = False, ignore_first_run: bool = False,
                  force: bool = False, stop: threading.Event | None = None) -> dict:
        with self._webhook_lock:
            if stop is not None and stop.is_set():
                return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                        "errors": [], "message": "同步已取消"}
            result = self._poll_once(dry_run=dry_run, ignore_first_run=ignore_first_run,
                                     force=force, stop=stop)
            if not dry_run and not (stop is not None and stop.is_set()):
                errors = result.get("errors") or []
                if result.get("ok") is False and errors:
                    scan_errors = [row for row in errors if not row.get("id")]
                    if scan_errors:
                        _store.set_patch_state(self.meta.id, last_scan_errors=scan_errors)
                elif _store.patch_state(self.meta.id).get("last_scan_errors"):
                    _store.set_patch_state(self.meta.id, last_scan_errors=[])
                self._schedule_retry(len(errors))
            return result

    def _schedule_retry(self, failed: int) -> None:
        """失败后按 QUICK_RETRY_DELAYS 提前安排重试；成功一次即重置。"""
        cls = EmbyPosterSync
        with cls._worker_lock:
            if not failed:
                cls._retry_count, cls._retry_at = 0, 0.0
                return
            if cls._retry_count >= len(QUICK_RETRY_DELAYS):
                cls._retry_at = 0.0   # 连续失败：交回常规轮询，避免频繁打扰
                return
            delay = QUICK_RETRY_DELAYS[cls._retry_count]
            cls._retry_count += 1
            cls._retry_at = time.monotonic() + delay
            attempt = cls._retry_count
        _log.info(f"{failed} 个条目同步失败，{delay // 60} 分钟后自动重试"
                  f"（第 {attempt}/{len(QUICK_RETRY_DELAYS)} 次）", tag=self.meta.id)

    def _poll_once(self, *, dry_run: bool = False, ignore_first_run: bool = False,
                   force: bool = False, stop: threading.Event | None = None) -> dict:
        """扫描 Emby 的图片版本标记，与上次记录对比，变化则同步。

        ignore_first_run=True 时不做"首次只建基线"的抑制（供强制扫描使用）。
        """
        cfg = _store.CONFIG.all()
        if cfg.get("sync_enabled") is False and not dry_run:
            return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                    "errors": [], "message": "海报同步配置已关闭"}
        emby = self._emby(cfg)
        media = self._media(cfg)
        st = _store.patch_state(self.meta.id)
        seen: dict[str, dict] = st.get("emby_tags") or {}
        pending_prev = [str(x) for x in (st.get("poll_pending") or []) if x]
        pending_set = set(pending_prev)
        raw_pk = st.get("poll_pending_kinds")
        pending_kinds_prev: dict[str, list[str]] = {}
        if isinstance(raw_pk, dict):
            for k, vals in raw_pk.items():
                if isinstance(vals, list):
                    clean = [t for t in vals if t in SUPPORTED_IMAGE_TYPES]
                    if clean:
                        pending_kinds_prev[str(k)] = list(dict.fromkeys(clean))
        baseline_initialized = bool(st.get("baseline_initialized") or seen or pending_prev)
        compare_seen = {} if force else seen

        try:
            items = emby.items(item_types=SYNC_ITEM_TYPES, limit=2000,
                               strict=True)
        except EmbyFetchError as exc:
            _log.warn(f"Emby 扫描失败，保留原同步基线：{exc}", tag=self.meta.id)
            return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                    "errors": [{"error": str(exc)}], "message": "Emby 扫描失败，已保留原基线"}
        try:
            scope = self._library_scope(emby, media)
        except LibraryScopeError as exc:
            # 读不到库目录时无法判断哪些条目属于两边共有的库，本轮整体中止、保留基线。
            return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                    "errors": [{"error": str(exc)}],
                    "message": "读取媒体库目录失败，本轮未同步，已保留原基线"}
        kinds, unsupported = image_types_of(cfg)
        if unsupported:
            _log.info(f"飞牛影视不支持 {'、'.join(unsupported)} 图片，已跳过这些类型", tag=self.meta.id)
        items = [it for it in items if it.item_type in SYNC_ITEM_TYPES.split(",")]
        items, shadows = drop_list_duplicates(items)
        strm_only = [it for it in items if _is_strm(it)]
        items = [it for it in items if not _is_strm(it)]
        outside: list[EmbyItem] = []
        if scope is not None:
            outside = [it for it in items if not scope.contains(it)]
            items = [it for it in items if scope.contains(it)]
            if scope.emby_only:
                _log.info(f"只同步两边都有的 {len(scope.shared)} 个媒体库；跳过 Emby 独有媒体库："
                          f"{'、'.join(scope.emby_only)}（{len(outside)} 个条目）", tag=self.meta.id)
        repair: set[str] = set()
        if shadows or strm_only:
            _log.info(f"已忽略 {len(shadows) + len(strm_only)} 个 .strm 榜单条目"
                      f"（{len(shadows)} 个与真实库重复，{len(strm_only)} 个尚无本地文件）",
                      tag=self.meta.id)
        if shadows:
            if not st.get("shadow_repaired"):
                # 旧版本曾把榜单条目的角标海报推到飞牛里的真实条目上；
                # 首次扫描时让这些真实条目重新同步一次干净的海报（失败的会留在重试队列）。
                shadow_keys = {_tmdb_key(i) for i in shadows}
                repair = {i.id for i in items if _tmdb_key(i) in shadow_keys}
                compare_seen = {k: v for k, v in compare_seen.items() if k not in repair}
        if not items and (seen or pending_prev):
            _log.warn("Emby 意外返回空媒体库，保留原同步基线", tag=self.meta.id)
            return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                    "errors": [{"error": "Emby 意外返回空媒体库"}],
                    "message": "Emby 返回空库，已保留原基线"}
        changed: list[EmbyItem] = []
        changed_kinds: dict[str, list[str]] = {}
        new_seen: dict[str, dict] = {}
        for it in items:
            key = it.id
            tags = {t: it.tag_of(t) for t in kinds}
            new_seen[key] = {"name": it.name, "tags": tags, "type": it.item_type}
            # 按图片类型比较：只有标记变化（或尚未确认过，或上次留在 poll_pending）的类型才需要同步。
            old = _baseline_tags(compare_seen.get(key), kinds)
            diff = [t for t in kinds if old.get(t, "") != tags[t]]
            if key in pending_set:
                stored_pending = [t for t in pending_kinds_prev.get(key, []) if t in kinds]
                if stored_pending:
                    rem_kinds = stored_pending
                else:
                    # 兼容旧状态（仅有 poll_pending 列表无分类型记录）：并入当前有图类型，避免另一类型变更时丢掉待重试项。
                    rem_kinds = [t for t in kinds if tags[t]] or list(kinds)
                for k in rem_kinds:
                    if k not in diff:
                        diff.append(k)
            if diff:
                changed.append(it)
                changed_kinds[key] = diff

        result: dict[str, Any] = {"checked": len(items), "changed": len(changed),
                                  "synced": [], "unmatched": [], "errors": [],
                                  "list_duplicates_skipped": len(shadows),
                                  "strm_only_skipped": len(strm_only),
                                  "outside_library_skipped": len(outside),
                                  "libraries": scope.summary() if scope else None}
        if unsupported:
            result["skipped_image_types"] = unsupported

        # 首次运行策略：避免"刚启用就把整个媒体库处理一遍"。
        #   baseline（默认）= 只记录当前基线，不主动同步
        #   sync           = 首次即全量对齐
        # ignore_first_run=True 时跳过该策略（供"强制扫描"使用）
        if not baseline_initialized and not repair and not (ignore_first_run or force):
            mode = (cfg.get("first_run_mode") or "baseline").lower()
            result["first_run"] = True
            result["first_run_mode"] = mode
            if mode != "sync":
                if not dry_run:
                    _store.set_patch_state(
                        self.meta.id, emby_tags=new_seen, baseline_initialized=True,
                        poll_pending=[], poll_pending_kinds={},
                        last_poll=time.strftime("%Y-%m-%d %H:%M:%S"),
                        first_run_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                # 同轮建立季海报基线，消除首次运行后第 1~2 轮之间的季海报漏同步窗口
                if any(it.item_type == "Series" for it in items):
                    self._poll_seasons(items, cfg=cfg, emby=emby, media=media,
                                       previous=st.get("season_tags"), result=result,
                                       entries=None, force=False, dry_run=dry_run, stop=stop)
                result["message"] = (f"首次运行已建立基线（{len(new_seen)} 个条目），"
                                     f"未主动同步。之后的变更会正常同步；"
                                     f"如需立即全量对齐，请点「立即扫描」并选择强制模式。")
                _log.info(result["message"], tag=self.meta.id)
                return result
            result["message"] = "首次运行按配置执行全量对齐"

        if not changed:
            self._poll_seasons(items, cfg=cfg, emby=emby, media=media, previous=st.get("season_tags"),
                               result=result, entries=None, force=force, dry_run=dry_run, stop=stop)
            if not dry_run:
                _store.set_patch_state(self.meta.id, emby_tags=new_seen,
                                       baseline_initialized=True, shadow_repaired=True,
                                       poll_pending=[], poll_pending_kinds={}, last_result=result)
            seasons = result.get("seasons_changed") or 0
            result["message"] = f"电影与剧集无变化，{seasons} 个季海报有变更" if seasons else "无变化"
            return result

        try:
            media_entries = self.fetch_media_entries(media)
            if not media_entries:
                raise RuntimeError("飞牛影视媒体库为空")
        except Exception as exc:
            # 列表接口故障与真正的「条目未入库」不同，不能把所有条目误报为未匹配。
            return {"ok": False, "checked": len(items), "changed": len(changed),
                    "synced": [], "unmatched": [], "errors": [{"error": str(exc)}],
                    "message": "读取飞牛影视媒体库失败，已保留同步基线"}

        # 扫描到的版本不等于已成功写入的版本。基线按图片类型逐项提交：
        # 成功（或确认跳过）的类型记下新标记，失败的类型保留原标记，下轮只重试失败的类型，
        # 不会把已成功的图片反复上传（每次上传都会在飞牛图片库留下一份文件）。
        committed_seen = {key: value for key, value in seen.items()
                          if key in new_seen and key not in repair}
        changed_ids = {it.id for it in changed}
        committed_seen.update({key: value for key, value in new_seen.items()
                               if key not in changed_ids})
        pending: list[str] = []
        pending_kinds: dict[str, list[str]] = {}
        processed: set[str] = set()

        def mark_pending(item_id: str, missing_kinds: list[str]) -> None:
            if item_id not in pending:
                pending.append(item_id)
            prev = pending_kinds.get(item_id, [])
            merged = list(dict.fromkeys([*prev, *(k for k in missing_kinds if k in SUPPORTED_IMAGE_TYPES)]))
            if merged:
                pending_kinds[item_id] = merged

        def commit(it: EmbyItem, done: set[str]) -> None:
            tags = _baseline_tags(compare_seen.get(it.id), kinds)
            for kind in kinds:
                if kind in done or kind not in changed_kinds.get(it.id, kinds):
                    tags[kind] = new_seen[it.id]["tags"][kind]
            if tags or it.id in committed_seen:
                committed_seen[it.id] = {**new_seen[it.id], "tags": tags}

        for it in changed:
            if stop is not None and stop.is_set():
                result["ok"] = False
                result["message"] = "同步已取消，未完成条目保留重试"
                for x in changed:
                    if x.id not in processed:
                        mark_pending(x.id, changed_kinds[x.id])
                break
            todo = changed_kinds[it.id]
            processed.add(it.id)
            try:
                kwargs = {"stop": stop} if stop is not None else {}
                r = self.sync_item(it, cfg=cfg, emby=emby, media=media,
                                   entries=media_entries, dry_run=dry_run,
                                   image_types=todo, **kwargs)
                if r.get("synced"):
                    result["synced"].append({"id": it.id, "name": it.name,
                                             "images": r["synced"]})
                if r.get("unmatched"):
                    mark_pending(it.id, todo)
                    entry = {"id": it.id, "name": it.name}
                    if r.get("ambiguous"):
                        entry.update(ambiguous=True, reason=r.get("message", ""))
                    result["unmatched"].append(entry)
                    continue
                done = _completed_types(it, r, todo)
                commit(it, done)
                if r.get("errors") or not set(todo) <= done:
                    missing = [kind for kind in todo if kind not in done] or list(todo)
                    mark_pending(it.id, missing)
                    detail = r.get("errors") or [r.get("message") or "图片未全部同步"]
                    result["errors"].append({
                        "id": it.id, "name": it.name, "type": it.item_type,
                        "error": "; ".join(map(str, detail)),
                        "images": missing,
                        "target_guid": r.get("target_guid", ""),
                    })
            except Exception as exc:
                mark_pending(it.id, todo)
                _log.error(f"同步 {it.name}({it.id}) 失败：{exc}", tag=self.meta.id)
                result["errors"].append({"id": it.id, "name": it.name, "type": it.item_type,
                                         "error": str(exc), "images": todo})

        self._poll_seasons(items, cfg=cfg, emby=emby, media=media, previous=st.get("season_tags"),
                           result=result, entries=media_entries, force=force, dry_run=dry_run,
                           stop=stop)
        if not dry_run:
            _store.set_patch_state(self.meta.id, emby_tags=committed_seen,
                                   baseline_initialized=True,
                                   shadow_repaired=True, poll_pending=list(dict.fromkeys(pending)),
                                   poll_pending_kinds=pending_kinds,
                                   recent_item_errors={key: row for key, row in
                                                       (st.get("recent_item_errors") or {}).items()
                                                       if key not in processed},
                                   last_poll=time.strftime("%Y-%m-%d %H:%M:%S"),
                                   last_result=result)
            self._exception_cache = None
        return result

    # ---- 季海报：基线独立于电影/剧集（season_tags），只同步 Primary ------------------
    def _poll_seasons(self, series_items: list[EmbyItem], *, cfg: dict, emby: EmbyClient,
                      media: MediaClient, previous: dict | None, result: dict,
                      entries: list[dict] | None, force: bool, dry_run: bool,
                      stop: threading.Event | None) -> None:
        """比较各季的海报标记并同步变化的季，结果并入 result；失败的季不提交标记，下轮重试。"""
        if "Primary" not in image_types_of(cfg)[0]:
            return
        try:
            scanned = emby.items(item_types="Season", limit=2000, fields=SEASON_FIELDS, strict=True)
        except EmbyFetchError as exc:
            _log.warn(f"读取 Emby 季信息失败，保留季海报基线：{exc}", tag=self.meta.id)
            result["errors"].append({"error": f"读取 Emby 季信息失败：{exc}"})
            return
        series = {it.id: it for it in series_items if it.item_type == "Series"}
        seasons: list[EmbyItem] = []
        invalid_season_ids: set[str] = set()
        for s in scanned:
            if s.item_type != "Season" or s.series_id not in series:
                continue
            if _valid_season_number(s.index_number) is None:
                invalid_season_ids.add(s.id)
                continue
            seasons.append(s)
        if invalid_season_ids:
            _log.warn(f"忽略 {len(invalid_season_ids)} 个季号格式异常的 Emby 季条目", tag=self.meta.id)
        if not seasons and previous:
            _log.warn("Emby 未返回任何有效季，保留季海报基线", tag=self.meta.id)
            return
        # 检测 Emby 同剧集重复季号（多版本/重复目录）：跳过以免互相覆盖同一飞牛季
        source_counts = Counter((s.series_id, s.index_number) for s in seasons)
        duplicate_source_keys = {k for k, cnt in source_counts.items() if cnt > 1}
        if duplicate_source_keys:
            _log.warn(f"Emby 存在 {len(duplicate_source_keys)} 组重复季号，已跳过以免互相覆盖",
                      tag=self.meta.id)
        current = {s.id: {"name": f"{series[s.series_id].name} {s.name}".strip(),
                          "tag": s.tag_of("Primary")} for s in seasons}
        result["seasons_checked"] = len(current)

        # 升级后或重置基线后第一次扫描同样遵循首次运行策略，不把所有季一次性处理一遍。
        st_season = _store.patch_state(self.meta.id)
        season_init = st_season.get("season_baseline_initialized")
        is_season_first_run = (previous is None) or (season_init is False and not previous)
        if is_season_first_run and not force and (cfg.get("first_run_mode") or "baseline").lower() != "sync":
            if not dry_run:
                _store.set_patch_state(self.meta.id, season_tags=current,
                                       season_baseline_initialized=True,
                                       season_retry_repaired=True)
            result["season_first_run"] = True
            _log.info(f"季海报已建立基线（{len(current)} 季），未主动同步；"
                      f"之后的变更会自动同步，需要立即对齐请点「全量重新同步」", tag=self.meta.id)
            return

        baseline = previous or {}
        missed = self._seasons_missed_by_forced_sync(current, baseline)
        compare = {} if force else {k: v for k, v in baseline.items() if k not in missed}
        changed = [s for s in seasons if current[s.id]["tag"]
                   and (compare.get(s.id) or {}).get("tag") != current[s.id]["tag"]]
        changed_ids = {s.id for s in changed}
        # 取比较用的基线：全量同步失败的季不留旧标记，否则下一轮会被当成没有变化、不再重试。
        committed = {k: v for k, v in compare.items() if k in changed_ids}
        committed.update({k: v for k, v in baseline.items() if k in invalid_season_ids})
        committed.update({k: v for k, v in current.items() if k not in changed_ids})
        result["seasons_changed"] = len(changed)
        unmatched = 0
        try:
            if changed and not entries:
                entries = self.fetch_media_entries(media)
                if not entries:
                    raise RuntimeError("飞牛影视媒体库为空")
        except Exception as exc:
            result["errors"].append({"error": f"读取飞牛影视媒体库失败：{exc}"})
            changed = []
        fn_seasons: dict[str, dict[int, list[dict]] | None] = {}
        season_failures = {}
        for season in changed:
            if stop is not None and stop.is_set():
                result["ok"] = False
                result["message"] = "同步已取消，未完成条目保留重试"
                break
            if (season.series_id, season.index_number) in duplicate_source_keys:
                unmatched += 1
                continue
            name = current[season.id]["name"]
            try:
                if season.series_id not in fn_seasons:
                    fn_seasons[season.series_id] = self._fn_seasons_of(
                        series[season.series_id], media, entries or [])
                rows = (fn_seasons[season.series_id] or {}).get(season.index_number, [])
                if len(rows) != 1:
                    # 飞牛还没有这一季（如未刮削的特别篇）：不算失败，不提交标记，入库后自然补上。
                    unmatched += 1
                    continue
                target = {"guid": str(rows[0].get("guid") or ""), "title": name}
                kwargs = {"stop": stop} if stop is not None else {}
                status, error = self._sync_season_poster(season, target, name, cfg=cfg, emby=emby,
                                                         media=media, dry_run=dry_run, **kwargs)
                if status == "cancelled":
                    result["ok"] = False
                    result["message"] = "同步已取消，未完成条目保留重试"
                    break
                if status == "error":
                    result["errors"].append({"id": season.id, "name": name,
                                             "error": f"Primary: {error}"})
                    season_failures[season.id] = season.series_id
                    continue
                committed[season.id] = current[season.id]
                if status == "synced":
                    label = "Primary(dry-run)" if dry_run else "Primary"
                    result["synced"].append({"id": season.id, "name": name, "images": [label]})
            except Exception as exc:
                _log.error(f"同步 {name}({season.id}) 失败：{exc}", tag=self.meta.id)
                result["errors"].append({"id": season.id, "name": name, "error": str(exc)})
                season_failures[season.id] = season.series_id
        if season_failures:
            result["season_failure_sources"] = season_failures
        if unmatched:
            result["seasons_unmatched"] = unmatched
        if not dry_run:
            _store.set_patch_state(self.meta.id, season_tags=committed,
                                   season_baseline_initialized=True,
                                   season_retry_repaired=True)

    def _seasons_missed_by_forced_sync(self, current: dict, baseline: dict) -> set[str]:
        """找出被 0.7.8 全量同步误记为已同步的季（写入失败却保留了标记），升级后重试一次。

        判据是没有 FnTools 写入记录；只在大多数季都有记录（确实跑过全量同步）时才处理，
        否则「只建基线」的季也会被当成漏同步，违背首次运行策略。
        """
        st = _store.patch_state(self.meta.id)
        if st.get("season_retry_repaired") or not baseline:
            return set()
        written = {str(x.get("name")) for x in (st.get("locked_targets") or {}).values()
                   if isinstance(x, dict)}
        missed = {k for k in baseline if k in current and current[k]["name"] not in written}
        return missed if len(missed) * 2 < len(current) else set()

    def _fn_seasons_of(self, series: EmbyItem, media: MediaClient,
                       entries: list[dict]) -> dict[int, list[dict]] | None:
        """飞牛里同一部剧的各季，按季号分组；剧集本身对应不上时返回 None。"""
        target, _ = self._match_media_item(series, media, entries=entries)
        if target is None:
            return None
        grouped: dict[int, list[dict]] = {}
        for row in media.seasons(str(target.get("guid") or target.get("item_guid") or "")):
            number = row.get("season_number")
            if isinstance(number, int) and not isinstance(number, bool) and row.get("guid"):
                grouped.setdefault(number, []).append(row)
        return grouped

    def _sync_season_poster(self, season: EmbyItem, target: dict, name: str, *, cfg: dict,
                            emby: EmbyClient, media: MediaClient,
                            dry_run: bool,
                            stop: threading.Event | None = None) -> tuple[str, str]:
        """返回 (synced | skipped | cancelled | error, 错误信息)。"""
        if stop is not None and stop.is_set():
            return "cancelled", "同步已取消"
        tag = season.tag_of("Primary")
        max_width = int(cfg.get("max_width") or 2000)
        data, ctype = emby.download_image(season.id, "Primary", tag=tag, max_width=max_width)
        if stop is not None and stop.is_set():
            return "cancelled", "同步已取消"
        if not data and is_oversize_error(ctype):
            data, ctype = self._fit_upload_limit(emby, season.id, "Primary", tag, None, ctype,
                                                 max_width=max_width, label=name)
            if stop is not None and stop.is_set():
                return "cancelled", "同步已取消"
        if not data:
            _log.warn(f"{name} 的海报下载失败：{ctype}", tag=self.meta.id)
            return "error", "下载失败"
        if not _is_raster_image(data):
            _log.info(f"{name} 的海报是 {ctype or '未知格式'}，飞牛影视不支持，已跳过", tag=self.meta.id)
            return "skipped", ""
        data, ctype = self._fit_upload_limit(emby, season.id, "Primary", tag, data, ctype,
                                             max_width=max_width, label=name)
        if stop is not None and stop.is_set():
            return "cancelled", "同步已取消"
        if len(data) > MEDIA_UPLOAD_MAX_BYTES:
            return "error", (f"图片 {len(data) / 1_000_000:.1f}MB 超过飞牛影视 5MB 上传上限，"
                             f"Emby 转码后仍未达标")
        if dry_run:
            return "synced", ""
        if stop is not None and stop.is_set():
            return "cancelled", "同步已取消"
        resp = self._write_image(media, target, "Primary", data, cfg,
                                 role_limit=SEASON_CREDIT_ROLE_MAX)
        if resp.get("ok"):
            _log.info(f"{name} 的海报已同步", tag=self.meta.id)
            return "synced", ""
        _log.warn(f"{name} 的海报同步失败：{resp.get('error')}", tag=self.meta.id)
        return "error", str(resp.get("error"))

    def _commit_item_tags(self, item: EmbyItem, result: dict, kinds: list[str]) -> None:
        """webhook / 手动同步成功后，把已完成类型的图片标记写入基线（调用方须持有同步锁）。

        基线尚未建立时不写：否则下一轮轮询会以为基线已存在，把整库都当成变化。
        若首轮全量同步全部失败导致 emby_tags 仍为空但 baseline_initialized/poll_pending 已就位，
        单条重试成功后应正常写入基线并移出 poll_pending。
        """
        done = _completed_types(item, result, kinds)
        if not done:
            return
        st = _store.patch_state(self.meta.id)
        seen = st.get("emby_tags") or {}
        pending = st.get("poll_pending") or []
        if not seen and not st.get("baseline_initialized") and not pending:
            return
        tags = _baseline_tags(seen.get(item.id), SUPPORTED_IMAGE_TYPES)
        for kind in done:
            tags[kind] = item.tag_of(kind)
        _store.update_patch_mapping(self.meta.id, "emby_tags", item.id,
                                    {"name": item.name, "tags": tags, "type": item.item_type})
        pending_kinds = dict(st.get("poll_pending_kinds") or {})
        if item.id in pending or item.id in pending_kinds:
            if item.id in pending_kinds and isinstance(pending_kinds.get(item.id), list):
                rem = [k for k in pending_kinds[item.id] if k not in done]
            else:
                rem = [k for k in kinds if k not in done]
            if rem:
                pending_kinds[item.id] = rem
                new_pending = pending if item.id in pending else [*pending, item.id]
            else:
                pending_kinds.pop(item.id, None)
                new_pending = [x for x in pending if x != item.id]
            _store.set_patch_state(self.meta.id,
                                   poll_pending=new_pending,
                                   poll_pending_kinds=pending_kinds)
        self._exception_cache = None

    def _record_item_outcome(self, item: EmbyItem, result: dict, kinds: list[str]) -> None:
        """手动同步与 webhook 不覆盖整轮结果，只更新自己处理的失败条目。"""
        state = _store.patch_state(self.meta.id)
        last_result = state.get("last_result") or {}
        previous_errors = last_result.get("errors") or []
        errors = [row for row in previous_errors if row.get("id") != item.id]
        recent = dict(state.get("recent_item_errors") or {})
        failed = result.get("errors") or []
        if failed:
            done = _completed_types(item, result, kinds)
            recent[item.id] = {
                "id": item.id, "name": item.name, "type": item.item_type,
                "error": "; ".join(map(str, failed)), "target_guid": result.get("target_guid", ""),
                "images": [kind for kind in kinds if kind not in done],
            }
        else:
            recent.pop(item.id, None)
        if errors != previous_errors or recent != (state.get("recent_item_errors") or {}):
            _store.set_patch_state(self.meta.id, recent_item_errors=recent,
                                   last_result={**last_result, "errors": errors})

    # ---- Webhook：入队后立即返回，由后台线程串行处理 -------------------------
    _webhook_queue: dict[str, dict] = {}      # Emby 条目 ID → 最近一次事件体（按条目去重）
    _webhook_queue_lock = threading.Lock()
    _webhook_thread: threading.Thread | None = None

    def handle_webhook(self, payload: dict) -> dict:
        """处理 Emby Webhook 推送：校验后入队并立即返回，不在 HTTP 线程里等待同步。

        同步与轮询共用 _webhook_lock，轮询进行中时事件在后台排队，不会阻塞 Emby 的回调请求。
        Webhook 是外部回调，任何异常都必须被吞掉并转成结果对象 ——
        否则 Emby 会看到 5xx，还可能触发它的重试风暴。
        """
        try:
            if (not _store.patch_state(self.meta.id).get("enabled") or
                    _store.CONFIG.get("sync_enabled") is False):
                return {"ok": False, "message": "海报同步补丁未启用"}
            ev = parse_webhook(payload)
            if ev is None:
                return {"ok": False, "message": "无法解析的事件体"}
            if not ev.item_id:
                return {"ok": True, "message": "事件无条目 ID，已忽略"}
            if not self._enqueue_webhook(ev.item_id, payload):
                return {"ok": False, "message": "待处理事件过多，本次变更将由定时轮询补齐"}
            return {"ok": True, "queued": True, "item_id": ev.item_id,
                    "message": "已加入后台同步队列"}
        except Exception as exc:
            _log.error(f"处理 webhook 异常：{exc}", tag=self.meta.id)
            return {"ok": False, "message": f"处理异常：{exc}"}

    def _enqueue_webhook(self, item_id: str, payload: dict) -> bool:
        cls = EmbyPosterSync
        with cls._webhook_queue_lock:
            if item_id not in cls._webhook_queue and len(cls._webhook_queue) >= WEBHOOK_QUEUE_LIMIT:
                return False
            cls._webhook_queue[item_id] = payload
            if cls._webhook_thread is None or not cls._webhook_thread.is_alive():
                cls._webhook_thread = threading.Thread(
                    target=self._drain_webhooks, daemon=True, name="fntools-poster-webhook")
                cls._webhook_thread.start()
        return True

    def _drain_webhooks(self) -> None:
        """后台线程：逐个处理排队的 webhook 事件，队列空了即退出。"""
        cls = EmbyPosterSync
        while True:
            with cls._webhook_queue_lock:
                if not cls._webhook_queue:
                    if cls._webhook_thread is threading.current_thread():
                        cls._webhook_thread = None
                    return
                item_id = next(iter(cls._webhook_queue))
                payload = cls._webhook_queue.pop(item_id)
            try:
                result = self._process_webhook(payload)
            except Exception as exc:
                result = {"ok": False, "message": str(exc)}
            if not result.get("ok"):
                _log.warn(f"webhook 条目 {item_id} 未同步：{result.get('message') or result}",
                          tag=self.meta.id)

    def _clear_webhook_queue(self) -> None:
        with EmbyPosterSync._webhook_queue_lock:
            EmbyPosterSync._webhook_queue.clear()

    def _process_webhook(self, payload: dict) -> dict:
        with self._webhook_lock:
            if (not _store.patch_state(self.meta.id).get("enabled") or
                    _store.CONFIG.get("sync_enabled") is False):
                return {"ok": False, "message": "海报同步补丁未启用"}
            try:
                return self._handle_webhook_inner(payload)
            except Exception as exc:
                _log.error(f"处理 webhook 异常：{exc}", tag=self.meta.id)
                import traceback
                _log.error(traceback.format_exc()[-800:], tag=self.meta.id)
                return {"ok": False, "message": f"处理异常：{exc}"}

    def _handle_webhook_inner(self, payload: dict) -> dict:
        """同步处理单个 webhook 事件（调用方须持有 _webhook_lock）。"""
        ev = parse_webhook(payload)
        if ev is None:
            return {"ok": False, "message": "无法解析的事件体"}
        cfg = _store.CONFIG.all()
        _log.info(f"收到 webhook: event={ev.event} item={ev.item_id} ({ev.name})",
                  tag=self.meta.id)
        if not ev.item_id:
            return {"ok": True, "message": "事件无条目 ID，已忽略"}

        emby = self._emby(cfg)
        media = self._media(cfg)
        item = emby.item(ev.item_id)
        if item is None:
            return {"ok": False, "message": f"Emby 中查不到条目 {ev.item_id}"}
        if not _is_syncable(item):
            return {"ok": True, "message": f"{item.name} 是 .strm 或飞牛影视不支持的类型，已忽略"}
        try:
            in_scope = self._in_scope([item], emby, media)
        except LibraryScopeError as exc:
            # 无法判断条目是否属于共有媒体库：不处理，基线未变，之后由轮询重试。
            return {"ok": False, "message": f"{exc}，本次不同步，稍后由轮询重试"}
        if not in_scope:
            return {"ok": True, "message": f"{item.name} 不在飞牛影视也有的媒体库中，已忽略"}

        kinds, _ = image_types_of(cfg)
        r = self.sync_item(item, cfg=cfg, emby=emby, media=media)
        self._commit_item_tags(item, r, kinds)
        self._record_item_outcome(item, r, kinds)
        _log.audit("poster.sync.webhook", patch=self.meta.id,
                   result="ok" if r.get("synced") else "skip",
                   detail=f"{item.name} synced={r.get('synced')}")
        return {"ok": bool(r.get("synced")) and not r.get("errors"),
                "item": item.name, "detail": r}

    def sync_item(self, item: EmbyItem, *, cfg: dict, emby: EmbyClient,
                  media: MediaClient, entries: list[dict] | None = None,
                  dry_run: bool = False, stop: threading.Event | None = None,
                  image_types: list[str] | None = None) -> dict:
        """把单个条目的图片从 Emby 同步到飞牛影视。

        image_types 为空时按配置；轮询只传入标记有变化（或上次失败）的类型。
        飞牛不支持的类型（Thumb、Banner 等）直接记为 skipped，不会进入重试。
        """
        if not _is_syncable(item):
            return {"synced": [], "message": ".strm 或飞牛影视不支持的类型，已忽略"}
        configured, unsupported = image_types_of(cfg)
        if image_types is not None:
            unsupported = [k for k in image_types if k not in SUPPORTED_IMAGE_TYPES]
            configured = [k for k in image_types if k in SUPPORTED_IMAGE_TYPES]
        if not any(item.has_image(kind) for kind in configured):
            out: dict[str, Any] = {"synced": [], "message": "Emby 侧无图片"}
            if unsupported:
                out["skipped"] = list(unsupported)
            return out

        try:
            target, reason = self._match_media_item(item, media, entries=entries)
        except Exception as exc:
            return {"synced": [], "errors": [f"读取飞牛影视媒体库失败：{exc}"]}
        if target is None:
            return {"synced": [], "unmatched": True, "ambiguous": reason != MEDIA_NOT_FOUND,
                    "message": reason}

        synced: list[str] = []
        skipped: list[str] = list(unsupported)
        errors: list[str] = []

        for itype in configured:
            if stop is not None and stop.is_set():
                errors.append("同步已取消")
                break
            if not item.has_image(itype):
                continue
            tag = item.tag_of(itype)
            if not tag:
                continue
            try:
                max_width = int(cfg.get("max_width") or 2000)
                data, ctype = emby.download_image(
                    item.id, itype, tag=tag, max_width=max_width)
                if not data and is_oversize_error(ctype):
                    data, ctype = self._fit_upload_limit(
                        emby, item.id, itype, tag, None, ctype,
                        max_width=max_width, label=item.name)
                if not data:
                    _log.warn(f"{item.name} 的 {itype} 下载失败：{self._exception_text(ctype, cfg)}",
                              tag=self.meta.id)
                    errors.append(f"{itype}: 下载失败")
                    continue

                if not _is_raster_image(data):
                    # 不是错误：飞牛不支持该格式，重试也不会成功，记为已处理以免反复重试。
                    skipped.append(itype)
                    _log.info(f"{item.name} 的 {itype} 是 {ctype or '未知格式'}（非 JPG/PNG/WebP），"
                              f"飞牛影视不支持，已跳过", tag=self.meta.id)
                    continue

                data, ctype = self._fit_upload_limit(
                    emby, item.id, itype, tag, data, ctype,
                    max_width=max_width, label=item.name)
                if len(data) > MEDIA_UPLOAD_MAX_BYTES:
                    msg = (f"图片 {len(data) / 1_000_000:.1f}MB 超过飞牛影视 5MB 上传上限，"
                           f"Emby 转码后仍未达标")
                    _log.warn(f"{item.name} 的 {itype} 同步失败：{msg}", tag=self.meta.id)
                    errors.append(f"{itype}: {msg}")
                    continue

                if dry_run:
                    synced.append(f"{itype}(dry-run)")
                    continue

                if stop is not None and stop.is_set():
                    errors.append("同步已取消，未上传或保存图片")
                    break

                resp = self._write_image(media, target, itype, data, cfg,
                                         role_limit=SEASON_CREDIT_ROLE_MAX)
                if resp.get("ok"):
                    synced.append(itype)
                    _log.info(f"{item.name} 的 {itype} 已同步", tag=self.meta.id)
                else:
                    _log.warn(f"{item.name} 的 {itype} 同步失败：{resp.get('error')}",
                              tag=self.meta.id)
                    errors.append(f"{itype}: {resp.get('error')}")
            except Exception as exc:
                # 单张图片失败不应中断其余图片
                msg = self._exception_text(exc, cfg)
                _log.error(f"{item.name} 的 {itype} 处理异常：{msg}", tag=self.meta.id)
                errors.append(f"{itype}: {msg}")

        out = {"synced": synced, "target": target.get("name", ""),
               "target_guid": str(target.get("guid") or target.get("item_guid") or "")}
        if skipped:
            out["skipped"] = skipped
        if errors:
            out["errors"] = errors
        return out

    @staticmethod
    def _iter_entries(libs: list) -> list[dict]:
        """把各种可能的媒体库结构摊平成条目列表。"""
        out: list[dict] = []
        for lib in libs:
            if not isinstance(lib, dict):
                continue
            entries = lib.get("items") or lib.get("medias") or lib.get("list") or []
            if isinstance(entries, list):
                out.extend(e for e in entries if isinstance(e, dict))
        return out

    def fetch_media_entries(self, media: MediaClient) -> list[dict]:
        """读取飞牛影视的条目列表。

        实测结论（用 /probe 端点确认）：
          * `/mediadb/list` —— 该接口**不存在**
          * `/item/list`    —— 真实可用，返回 {data: {list: [...], total: N}}
        条目字段包含：guid / title / type / trim_id / poster / poster_width 等。
        """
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

    @staticmethod
    def _norm(path: str) -> str:
        return (path or "").replace("\\", "/").rstrip("/")

    @staticmethod
    def _entry_title(entry: dict) -> str:
        return str(entry.get("title") or entry.get("name") or entry.get("tv_title") or "")

    @staticmethod
    def _trim_tmdb(trim_id: Any) -> str:
        """从影视的 trim_id 取出 Tmdb ID。

        实测：电影形如 `tm21058`，剧集形如 `tt81502`，都是「前缀 + tmdbid」，
        不是 IMDb ID（真正的 IMDb ID 在 `imdb_id` 字段里）。也兼容纯数字写法。
        """
        match = re.fullmatch(r"(?:t[tm])?\s*(\d+)", str(trim_id or "").strip().lower())
        return match.group(1) if match else ""

    @classmethod
    def _tmdb_matches_trim(cls, tmdb: str, trim_id: str) -> bool:
        """判断影视的 trim_id 是否对应某个 Tmdb ID。"""
        found = cls._trim_tmdb(trim_id)
        return bool(found and tmdb) and found == str(tmdb).strip()

    @classmethod
    def _entry_tmdb_ids(cls, entry: dict) -> set[str]:
        trim_tmdb = cls._trim_tmdb(entry.get("trim_id"))
        ids = {trim_tmdb} if trim_tmdb else set()
        blob = f"{entry.get('path') or ''} {cls._entry_title(entry)}"
        ids.update(re.findall(r"(?i)(?<![\w])tmdbid=(\d+)(?!\d)", blob))
        return ids

    @staticmethod
    def _strip_title_year(title: str) -> str:
        return re.sub(r"\s*[\(（]\d{4}[\)）]\s*$", "", title).strip()

    @classmethod
    def _directory_name(cls, path: str) -> str:
        return cls._norm(path).rsplit("/", 1)[-1]

    def _find_media_item(self, item: EmbyItem, media: MediaClient,
                         entries: list[dict] | None = None) -> dict | None:
        return self._match_media_item(item, media, entries=entries)[0]

    def _match_media_item(self, item: EmbyItem, media: MediaClient,
                          entries: list[dict] | None = None, *,
                          log_nonmatches: bool = True) -> tuple[dict | None, str]:
        """在飞牛影视中定位同一条目，返回 (条目, 未匹配原因)。

        匹配策略按可靠性递减：
          1. 影视 trim_id 对应 Emby 的 Tmdb ID（`tm<tmdbid>` / `tt<tmdbid>` 形态）
          2. 影视 imdb_id 对应 Emby 的 Imdb ID
          3. 标题完全相同
          4. 去掉年份括号后标题相同（容忍 "xxx (2024)" vs "xxx"）
          5. 条目路径末段目录名相同
        任一层命中多个条目时拒绝写入（避免写错片子），并在原因里列出冲突条目。
        """
        not_found = MEDIA_NOT_FOUND
        if entries is None:
            entries = self.fetch_media_entries(media)
        if not entries:
            return None, not_found

        tmdb = str(item.provider_ids.get("Tmdb") or "").strip()
        imdb = str(item.provider_ids.get("Imdb") or "").strip()

        def kind(value):
            value = str(value or "").lower()
            return {"movie": "movie", "series": "series", "tv": "series",
                    "boxset": "collection", "collection": "collection",
                    "season": "season", "episode": "episode"}.get(value, value)

        source_kind = kind(item.item_type)
        candidates = []
        identities = {}
        for entry in entries:
            target_kind = kind(entry.get("type") or entry.get("category"))
            if source_kind and target_kind and source_kind != target_kind:
                continue
            ids = self._entry_tmdb_ids(entry)
            target_imdb = str(entry.get("imdb_id") or "").strip().lower()
            if (tmdb and ids and ids != {tmdb}) or (imdb and target_imdb and target_imdb != imdb.lower()):
                continue
            candidates.append(entry)
            identities[id(entry)] = (ids, target_imdb)

        def unique(matches, basis):
            if len(matches) == 1:
                return matches[0], ""
            where = "、".join(f"{self._entry_title(e)}（{e.get('ancestor_name') or '未知媒体库'}）"
                             for e in matches[:5])
            reason = (f"飞牛影视有 {len(matches)} 个条目{basis}：{where}，"
                      f"可能存在识别错误，已跳过以免写错")
            if log_nonmatches:
                _log.info(f"{item.name} 匹配到多个影视条目：{reason}", tag=self.meta.id)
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

        exact = [e for e in candidates if self._entry_title(e).strip() == want]
        if exact:
            return unique(exact, "同名")

        # 4) 去掉年份括号后再比
        want_base = self._strip_title_year(want)
        if want_base:
            def title_year(title):
                match = re.search(r"[\(（](\d{4})[\)）]\s*$", title)
                return match.group(1) if match else ""
            source_year = title_year(want)
            matches = [e for e in candidates if self._strip_title_year(self._entry_title(e)) == want_base
                       and not (source_year and title_year(self._entry_title(e)) and
                                source_year != title_year(self._entry_title(e)))]
            if matches:
                return unique(matches, "标题相同")

        # 5) 路径末段目录名
        want_dir = self._directory_name(item.path)
        if want_dir:
            matches = [e for e in candidates if
                       self._directory_name(e.get("path")) == want_dir]
            if matches:
                return unique(matches, "目录名相同")

        if log_nonmatches:
            _log.info(f"影视中未匹配到条目：{item.name}"
                      f"（tmdb={tmdb or '-'}，影视条目 {len(entries)} 个）", tag=self.meta.id)
        return None, not_found

    # 图片类型 → 影视 saveEditDetail 的字段名。
    # 依据前端枚举：{Poster:'poster', Backdrop:'backdrop', Logo:'logo', Thumb:'thumb'}
    IMAGE_FIELD = {
        "Primary": "poster",
        "Backdrop": "backdrop",
        "Logo": "logo",
        "Thumb": "thumb",
        "Banner": "banner",
        "Art": "art",
        "Disc": "disc",
        "Box": "box",
    }

    # 图片字段的复数别名 —— 前端表单实际用的是复数形式
    IMAGE_FIELD_PLURAL = {
        "Primary": "posters",
        "Backdrop": "backdrops",
        "Logo": "logos",
        "Thumb": "thumbs",
    }

    # 对齐当前影视编辑表单（vW schema），不回传路径、流信息等内部字段。
    DETAIL_ALLOW = {
        "item_guid", "is_official", "trim_id", "title", "overview", "rating",
        "content_rating", "credits", "genres", "production_countries",
        "air_date", "first_air_date", "last_air_date", "posters", "backdrops",
        "logos", "poster_list", "poster_type", "job_types_opts", "content_rating_opts",
        "title_locked", "overview_locked", "rating_locked", "content_rating_locked",
        "credits_locked", "genres_locked", "production_countries_locked",
        "air_date_locked", "first_air_date_locked", "last_air_date_locked",
        "posters_locked", "backdrops_locked", "logos_locked",
    }

    def _build_save_payload(self, guid: str, itype: str, hash_path: str,
                            detail_data: dict | None, *, role_limit: int = 0) -> dict[str, Any]:
        """保留真实编辑表单及锁定状态，只覆盖选定图片；role_limit 用于截断过长的角色名。"""
        if not isinstance(detail_data, dict) or not detail_data:
            raise ValueError("未取得现有编辑字段，拒绝保存")
        field = self.IMAGE_FIELD_PLURAL.get(itype)
        if field not in {"posters", "backdrops", "logos"}:
            raise ValueError(f"当前影视编辑接口不支持 {itype} 图片字段")
        payload = {k: v for k, v in detail_data.items() if k in self.DETAIL_ALLOW}
        payload["item_guid"] = guid
        payload[field] = hash_path
        payload[field + "_locked"] = True
        if role_limit and isinstance(payload.get("credits"), list):
            payload["credits"] = [
                {**c, "role": c["role"][:role_limit].rstrip()}
                if isinstance(c, dict) and isinstance(c.get("role"), str)
                and len(c["role"]) > role_limit else c
                for c in payload["credits"]]
        return payload

    @staticmethod
    def _same_image(actual: Any, expected: str) -> bool:
        # 未确认服务器路径改写规则前，不能仅凭同名文件误判成功。
        if not isinstance(actual, str) or not actual or not expected:
            return False
        return actual.lstrip("/") == expected.lstrip("/")

    def _fit_upload_limit(self, emby: EmbyClient, item_id: str, itype: str, tag: str,
                          data: bytes | None, ctype: str, *, max_width: int,
                          label: str = "") -> tuple[bytes, str]:
        """图片超过飞牛上传上限（或原图超过下载上限）时让 Emby 转码重取，并记录结果。"""
        fitted, kind = shrink_to_limit(emby, item_id, itype, data, ctype, tag=tag,
                                       max_width=max_width, limit=MEDIA_UPLOAD_MAX_BYTES)
        if not fitted:
            _log.warn(f"{label} 的 {itype} 转码重取失败：{kind}", tag=self.meta.id)
        elif len(fitted) > MEDIA_UPLOAD_MAX_BYTES:
            _log.warn(f"{label} 的 {itype} 转码后仍超过飞牛上传上限（{len(fitted)} 字节）",
                      tag=self.meta.id)
        elif fitted is not data:
            orig = f"原图 {len(data)} 字节" if data else "原图超过下载上限"
            _log.info(f"{label} 的 {itype} {orig}超过飞牛上传上限，"
                      f"已转码（{len(fitted)} 字节，{kind}）", tag=self.meta.id)
        return fitted, kind

    def _write_image(self, media: MediaClient, target: dict, itype: str,
                     data: bytes, cfg: dict, *, role_limit: int = 0) -> dict:
        """上传 Emby 实际图片并保存，读回确认后才返回成功。"""
        guid = target.get("guid") or target.get("item_guid") or ""
        if not guid:
            return {"ok": False, "stage": "detail", "error": "目标条目缺少 guid"}
        field = self.IMAGE_FIELD_PLURAL.get(itype)
        if field not in {"posters", "backdrops", "logos"}:
            return {"ok": False, "stage": "detail",
                    "error": f"当前影视编辑接口不支持 {itype}，请从同步图片类型中移除"}
        if len(data) > MEDIA_UPLOAD_MAX_BYTES:
            return {"ok": False, "stage": "upload",
                    "error": f"图片 {len(data) / 1_000_000:.1f}MB 超过飞牛影视 5MB 上传上限，"
                             f"Emby 转码后仍未达标"}
        try:
            detail = media.get_edit_detail(guid)
            src = detail.data.get("data") if isinstance(detail.data, dict) else None
            if not detail.ok or not isinstance(src, dict) or not src:
                return {"ok": False, "stage": "detail",
                        "error": f"读取编辑字段失败：{detail.error or '空数据'}"}
            if not isinstance(src.get("title"), str) or field not in src:
                return {"ok": False, "stage": "detail", "error": "编辑详情缺少原始表单字段，拒绝写入"}
            if src.get("item_guid") and src["item_guid"] != guid:
                return {"ok": False, "stage": "detail", "error": "编辑详情与目标条目不一致"}
            # cloud 接口从飞牛云取图，并非从 Emby 取图。旧配置统一走上传。
            # 后缀按魔数选择：飞牛按扩展名推断类型，WebP 不能冒充 .png。
            suffix = _image_suffix(data)
            fd, tmp_name = tempfile.mkstemp(suffix=suffix, prefix="fntools-poster-")
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            try:
                uploaded = media.upload_image(Path(tmp_name), item_guid=guid,
                                              image_type=itype)
            finally:
                Path(tmp_name).unlink(missing_ok=True)
            up = uploaded.data.get("data") if isinstance(uploaded.data, dict) else None
            hash_path = up.get("hash_path") if isinstance(up, dict) else None
            if not uploaded.ok or not isinstance(hash_path, str) or not hash_path:
                return {"ok": False, "stage": "upload",
                        "error": uploaded.error or "上传未返回 hash_path"}
            payload = self._build_save_payload(guid, itype, hash_path, src, role_limit=role_limit)
            saved = media.save_edit_detail(payload)
            if not saved.ok:
                return {"ok": False, "stage": "save", "error": saved.error or "保存失败"}
            after = media.get_edit_detail(guid)
            current = after.data.get("data") if isinstance(after.data, dict) else None
            if not after.ok or not isinstance(current, dict):
                return {"ok": False, "stage": "verify", "error": "保存后无法读取编辑字段"}
            if not self._same_image(current.get(field), hash_path):
                return {"ok": False, "stage": "verify",
                        "error": f"保存后 {field} 未指向上传图片"}
            self._record_locked_target(guid, field, target)
            return {"ok": True, "hash_path": hash_path, "field": field, "verified": True}
        except Exception as exc:
            return {"ok": False, "stage": "sync", "error": str(exc)}

    # ---- FnTools 加的锁定：记录与解除 ------------------------------------------
    def _record_locked_target(self, guid: str, field: str, target: dict) -> None:
        """记下 FnTools 写入并锁定过哪个条目的哪个图片字段（供「解除锁定」使用）。"""
        try:
            entry = dict((_store.patch_state(self.meta.id).get("locked_targets") or {}).get(guid) or {})
            fields = sorted(set(entry.get("fields") or []) | {field})
            _store.update_patch_mapping(self.meta.id, "locked_targets", guid, {
                "name": self._entry_title(target) if isinstance(target, dict) else "",
                "fields": fields, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        except Exception as exc:
            _log.warn(f"记录锁定条目失败：{exc}", tag=self.meta.id)

    def unlock_locked(self, *, guid: str = "", dry_run: bool = True) -> dict:
        """经官方 saveEditDetail 把 FnTools 同步时加的 *_locked 置为 false。

        只处理 FnTools 记录过的条目与字段（本功能上线前同步的条目没有记录，不会被处理）；
        保留编辑表单其余字段与锁定状态不变，保存后读回确认。图片本身不变。
        """
        st = _store.patch_state(self.meta.id)
        records = dict(st.get("locked_targets") or {})
        if guid:
            if guid not in records:
                return {"ok": False, "error": "该条目没有 FnTools 同步记录，未做修改"}
            records = {guid: records[guid]}
        plan = [{"guid": g, "name": (r or {}).get("name", ""),
                 "fields": [f for f in (r or {}).get("fields") or []
                            if f in {"posters", "backdrops", "logos"}]}
                for g, r in records.items()]
        if dry_run:
            return {"ok": True, "dry_run": True, "count": len(plan), "items": plan}
        media = self._media(_store.CONFIG.all())
        unlocked: list[dict] = []
        errors: list[dict] = []
        for row in plan:
            g = row["guid"]
            try:
                detail = media.get_edit_detail(g)
                src = detail.data.get("data") if isinstance(detail.data, dict) else None
                if not detail.ok or not isinstance(src, dict) or not isinstance(src.get("title"), str):
                    raise RuntimeError(f"读取编辑字段失败：{detail.error or '空数据'}")
                if src.get("item_guid") and src["item_guid"] != g:
                    raise RuntimeError("编辑详情与目标条目不一致")
                locked = [f for f in row["fields"] if src.get(f + "_locked") is True]
                if locked:
                    payload = {k: v for k, v in src.items() if k in self.DETAIL_ALLOW}
                    payload["item_guid"] = g
                    for f in locked:
                        payload[f + "_locked"] = False
                    saved = media.save_edit_detail(payload)
                    if not saved.ok:
                        raise RuntimeError(saved.error or "保存失败")
                    after = media.get_edit_detail(g)
                    current = after.data.get("data") if isinstance(after.data, dict) else None
                    if not after.ok or not isinstance(current, dict) or any(
                            current.get(f + "_locked") is True for f in locked):
                        raise RuntimeError("保存后读回仍为锁定")
                _store.update_patch_mapping(self.meta.id, "locked_targets", g, None)
                unlocked.append({"guid": g, "name": row["name"], "fields": locked})
            except Exception as exc:
                errors.append({"guid": g, "name": row["name"], "error": str(exc)})
        if unlocked:
            _log.audit("poster.sync.unlock", patch=self.meta.id,
                       detail=f"解除 {len(unlocked)} 个条目的 FnTools 图片锁定")
        return {"ok": not errors, "unlocked": unlocked, "errors": errors}

    def _payload_variants(self, guid: str, itype: str, hash_path: str,
                          detail_data: dict | None):
        # 保留诊断调用兼容性，只提交已确认的表单契约。
        yield "影视编辑表单", self._build_save_payload(guid, itype, hash_path, detail_data)

    # ---- 端到端自测 ----------------------------------------------------------
    def selftest(self, *, tmdb: str = "", write: bool = False) -> dict:
        """跑一遍同步链路，逐步汇报，用于自动化验证。

        默认 dry-run：Emby 连接 → 影视连接 → 取条目 → 匹配 → 下载图片 → 格式识别 →
        读取编辑详情，不上传、不保存，也不会锁定任何条目。
        write=True 且指定 tmdb 时才真正上传、保存编辑表单并读回复核（会锁定该条目海报）。
        """
        if write and not tmdb:
            return {"ok": False, "error": "真实写入自测必须指定条目（tmdb）", "steps": []}
        steps: list[dict] = []
        cfg = _store.CONFIG.all()

        def step(name: str, ok: bool, detail: Any = "") -> None:
            steps.append({"step": name, "ok": bool(ok),
                          "detail": (str(detail)[:400] if detail else "")})

        emby = self._emby(cfg)
        media = self._media(cfg)

        ok, msg = emby.test()
        step("emby_connect", ok, msg)
        if not ok:
            return {"ok": False, "dry_run": not write, "steps": steps}

        tok_ok, tok_msg = media.check_token()
        step("media_token", tok_ok, tok_msg or "有效")
        if not tok_ok:
            return {"ok": False, "dry_run": not write, "steps": steps}

        entries = self.fetch_media_entries(media)
        step("fetch_entries", bool(entries), f"{len(entries)} 个条目")
        if not entries:
            return {"ok": False, "dry_run": not write, "steps": steps}

        # 选目标条目
        try:
            emby_items = self._in_scope(emby.items(item_types=SYNC_ITEM_TYPES, limit=500, strict=True),
                                        emby, media)
        except (LibraryScopeError, EmbyFetchError) as exc:
            step("library_scope", False, exc)
            return {"ok": False, "dry_run": not write, "steps": steps}
        step("emby_items", bool(emby_items), f"{len(emby_items)} 个条目")
        target_item = None
        if tmdb:
            target_item = next((i for i in emby_items
                                if str(i.provider_ids.get("Tmdb") or "") == tmdb), None)
        if target_item is None and emby_items and not write:
            # 优先挑有海报的
            target_item = next((i for i in emby_items if i.has_image("Primary")),
                               emby_items[0])
        if target_item is None:
            step("pick_item", False, "没有可用条目")
            return {"ok": False, "dry_run": not write, "steps": steps}
        step("pick_item", True, f"{target_item.name} (tmdb={target_item.provider_ids.get('Tmdb')})")

        media_entry = self._find_media_item(target_item, media, entries=entries)
        step("match_entry", bool(media_entry),
             self._entry_title(media_entry) if media_entry else "未匹配到影视条目")
        if not media_entry:
            return {"ok": False, "dry_run": not write, "steps": steps}
        guid = str(media_entry.get("guid") or "")

        # 下载图片
        tag = target_item.tag_of("Primary")
        max_width = int(cfg.get("max_width") or 2000)
        data, ctype = emby.download_image(target_item.id, "Primary", tag=tag,
                                          max_width=max_width)
        if not data and is_oversize_error(ctype):
            data, ctype = self._fit_upload_limit(
                emby, target_item.id, "Primary", tag, None, ctype,
                max_width=max_width, label=target_item.name)
        step("download_image", bool(data), f"{len(data) if data else 0} 字节 ctype={ctype}")
        if not data:
            return {"ok": False, "dry_run": not write, "steps": steps}
        raster = _is_raster_image(data)
        step("image_format", raster, _image_suffix(data) if raster else "非 JPG/PNG/WebP")
        if not raster:
            return {"ok": False, "dry_run": not write, "steps": steps}
        data, ctype = self._fit_upload_limit(
            emby, target_item.id, "Primary", tag, data, ctype,
            max_width=max_width, label=target_item.name)
        if len(data) > MEDIA_UPLOAD_MAX_BYTES:
            step("upload_size_limit", False,
                 f"图片 {len(data) / 1_000_000:.1f}MB 超过飞牛影视 5MB 上传上限，Emby 转码后仍未达标")
            return {"ok": False, "dry_run": not write, "steps": steps}

        if not write:
            detail = media.get_edit_detail(guid) if guid else None
            src = detail.data.get("data") if detail is not None and isinstance(detail.data, dict) else None
            readable = bool(detail is not None and detail.ok and isinstance(src, dict)
                            and isinstance(src.get("title"), str) and "posters" in src)
            step("read_edit_detail", readable,
                 "编辑表单可读取（未上传、未保存）" if readable
                 else f"读取编辑字段失败：{(detail.error if detail is not None else '') or '缺少 guid 或字段'}")
            return {"ok": readable, "dry_run": True, "guid": guid, "steps": steps}

        result = self._write_image(media, media_entry, "Primary", data, cfg)
        step(result.get("stage") or "sync_and_verify", result.get("ok", False), result)
        if result.get("ok"):
            self._commit_item_tags(target_item, {"synced": ["Primary"]}, ["Primary"])
        return {"ok": bool(result.get("ok")), "dry_run": False, "guid": guid, "steps": steps,
                "result": result}

    # ---- 匹配诊断（给面板用） ------------------------------------------------
    def diagnose(self, limit: int = 30) -> dict:
        """检查 Emby 的条目能否在飞牛影视里找到对应项。

        「同步了却没效果」最常见的原因就是两边对不上条目（路径/命名差异），
        这个方法让用户在启用前就能看到匹配情况，而不是等同步静默失败。
        """
        cfg = _store.CONFIG.all()
        emby = self._emby(cfg)
        media = self._media(cfg)

        emby_ok, emby_msg = emby.test()
        if not emby_ok:
            return {"ok": False, "stage": "emby",
                    "error": f"Emby 不可达：{emby_msg}"}

        if not cfg.get("media_token"):
            return {"ok": False, "stage": "media",
                    "error": "未配置飞牛影视凭据，请先在面板「配置」页获取"}

        tok_ok, tok_msg = media.check_token()
        if not tok_ok:
            return {"ok": False, "stage": "media",
                    "error": f"飞牛影视凭据无效：{tok_msg}"}

        try:
            scope = self._library_scope(emby, media)
        except LibraryScopeError as exc:
            return {"ok": False, "stage": "libraries", "error": str(exc)}
        items = [i for i in emby.items(item_types=SYNC_ITEM_TYPES, limit=2000, strict=True)
                 if _is_syncable(i) and (scope is None or scope.contains(i))]
        if not items:
            return {"ok": False, "stage": "emby",
                    "error": "Emby 中没有查到影片/剧集（检查媒体库路径与权限）"}

        # 影视侧条目（一次性拉取，避免逐个请求）
        entries = self.fetch_media_entries(media)
        if not entries:
            return {"ok": False, "stage": "media",
                    "error": "影视媒体库为空（是否还没扫描过媒体库？）"}

        # 逐条尝试匹配（只统计，不产生任何写操作）
        sample = items[: max(1, min(limit, 200))]
        matched: list[dict] = []
        unmatched: list[dict] = []
        for it in sample:
            target, reason = self._match_media_item(it, media, entries=entries)
            if target:
                matched.append({"name": it.name, "type": it.item_type,
                                "has_poster": it.has_image("Primary"),
                                "target": self._entry_title(target)})
            else:
                unmatched.append({"name": it.name, "type": it.item_type,
                                  "tmdb": it.provider_ids.get("Tmdb", ""),
                                  "path": it.path, "reason": reason})

        total = len(sample)
        rate = round(len(matched) / total * 100, 1) if total else 0.0
        with_poster = sum(1 for m in matched if m["has_poster"])
        return {
            "ok": True,
            "emby": {"server": emby_msg, "items_total": len(items),
                     "sampled": total},
            "media": {"entries": len(entries)},
            "libraries": scope.summary() if scope else None,
            "matched": len(matched),
            "unmatched": len(unmatched),
            "match_rate": rate,
            "matched_with_poster": with_poster,
            "samples": {"matched": matched[:8], "unmatched": unmatched[:8]},
            "hint": ("看起来不错，可以启用同步了" if rate >= 80 else
                     "匹配率偏低。若两边媒体库路径不同，可尝试在补丁设置里把"
                     "「同步图片类型」先设成 Primary，并核对两边媒体库路径是否一致"),
        }

    # ---- 只读异常清单 ---------------------------------------------------------
    def _matching_index(self, entries: list[dict]) -> dict:
        """把可能命中的条目预先分组，大库无需为每个来源重新遍历影视列表。"""
        index = defaultdict(list)
        for pos, entry in enumerate(entries):
            title = self._entry_title(entry).strip()
            keys = [("tmdb", value) for value in self._entry_tmdb_ids(entry)]
            keys.extend((
                ("imdb", str(entry.get("imdb_id") or "").strip().lower()),
                ("title", title),
                ("base_title", self._strip_title_year(title)),
                ("directory", self._directory_name(entry.get("path"))),
            ))
            for kind, value in keys:
                if value:
                    index[kind, value].append(pos)
        return index

    def _matching_candidates(self, item: EmbyItem, entries: list[dict], index: dict) -> list[dict]:
        title = item.name.strip()
        keys = (
            ("tmdb", str(item.provider_ids.get("Tmdb") or "").strip()),
            ("imdb", str(item.provider_ids.get("Imdb") or "").strip().lower()),
            ("title", title),
            ("base_title", self._strip_title_year(title)),
            ("directory", self._directory_name(item.path)),
        )
        positions = {pos for key in keys for pos in index.get(key, ())}
        return [entries[pos] for pos in sorted(positions)]

    @staticmethod
    def _diagnostic_library(path: str, locations: list[tuple]) -> str:
        parts = _path_parts(path)
        matches = [(len(prefix), name) for prefix, name in locations if parts[:len(prefix)] == prefix]
        depth = max((length for length, _ in matches), default=0)
        names = {name for length, name in matches if length == depth}
        return next(iter(names)) if len(names) == 1 else "未识别媒体库"

    def _scan_exceptions(self, cfg: dict) -> dict:
        emby, media = self._emby(cfg), self._media(cfg)
        if not cfg.get("media_token"):
            raise RuntimeError("未配置飞牛影视凭据，请先验证飞牛影视连接")
        media_ok, media_message = media.check_token()
        if not media_ok:
            raise RuntimeError(f"飞牛影视凭据无效：{media_message}")
        folders = emby.virtual_folders()
        scope = self._library_scope(emby, media, folders)
        entries = self.fetch_media_entries(media)
        inventory = emby.items(item_types=f"{SYNC_ITEM_TYPES},Season", limit=2000,
                               fields=f"Path,ProviderIds,BackdropImageTags,{SEASON_FIELDS}", strict=True)
        items = {item.id: item for item in inventory if item.item_type in SYNC_ITEM_TYPES.split(",")}
        seasons = {item.id: item.series_id for item in inventory if item.item_type == "Season"}
        _, duplicates = drop_list_duplicates(list(items.values()))
        duplicate_ids = {item.id for item in duplicates}
        locations = [(prefix, folder["name"]) for folder in folders
                     for path in folder.get("locations") or [] if (prefix := _path_parts(path))]
        libraries = {folder["name"] for folder in folders}
        kinds, _ = image_types_of(cfg)
        index = self._matching_index(entries)
        rows = {}
        for item_id, item in items.items():
            row = {"id": item_id, "name": item.name, "type": item.item_type,
                   "library": self._diagnostic_library(item.path, locations),
                   "reason": "", "detail": "", "target": "", "target_guid": "", "retryable": False}
            if item_id in duplicate_ids:
                row.update(reason="duplicate", detail="榜单 STRM 与本地条目使用同一 TMDB ID，跳过榜单图片")
            elif _is_strm(item):
                row.update(reason="strm", detail="跳过没有本地媒体副本的 STRM 条目")
            elif scope is not None and not scope.contains(item):
                row.update(reason="outside_library", detail="位于两边未对应的媒体库目录")
            elif not any(item.has_image(kind) for kind in kinds):
                row.update(reason="no_image", detail="Emby 侧没有已配置类型的图片")
            else:
                candidates = self._matching_candidates(item, entries, index)
                target, reason = self._match_media_item(item, media, entries=candidates, log_nonmatches=False)
                if target is None:
                    row.update(reason="unmatched" if reason == MEDIA_NOT_FOUND else "ambiguous", detail=reason)
                else:
                    row.update(target=self._entry_title(target),
                               target_guid=str(target.get("guid") or target.get("item_guid") or ""))
                    if not row["target_guid"]:
                        row.update(reason="unmatched", detail="对应的飞牛影视条目没有可用的 ID")
            rows[item_id] = row
            libraries.add(row["library"])
        return {"items": items, "seasons": seasons, "rows": rows, "libraries": sorted(libraries),
                "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S")}

    @staticmethod
    def _exception_text(value, cfg: dict) -> str:
        text = re.sub(r"(?i)([?&]api_key=)[^&\s]+", r"\1<已隐藏>", str(value or ""))
        for key in ("emby_token", "media_token", "webhook_token"):
            token = cfg.get(key)
            if token:
                text = text.replace(str(token), "<已隐藏>")
        return text[:600]

    @staticmethod
    def _recent_item_failures(state: dict) -> dict:
        result = state.get("last_result") or {}
        failures = {str(row["id"]): row for row in result.get("errors") or []
                    if row.get("id") and row.get("error") != MEDIA_NOT_FOUND}
        failures.update(state.get("recent_item_errors") or {})
        return failures

    @staticmethod
    def _retry_kinds(item: EmbyItem, failure: dict, cfg: dict, state: dict) -> list[str]:
        kinds = [kind for kind in image_types_of(cfg)[0] if item.has_image(kind)]
        reported = failure.get("images")
        if isinstance(reported, list):
            return [kind for kind in kinds if kind in reported]
        # 0.7.9 的失败记录未结构化保存图片类型，优先读取错误前缀，再比对基线。
        prefixes = {part.split(":", 1)[0].strip() for part in str(failure.get("error") or "").split(";")}
        from_error = [kind for kind in kinds if kind in prefixes]
        if from_error:
            return from_error
        tags = _baseline_tags((state.get("emby_tags") or {}).get(item.id), kinds)
        return [kind for kind in kinds if kind not in tags or tags[kind] != item.tag_of(kind)]

    def _exception_failures(self, snapshot: dict, state: dict, cfg: dict) -> list[dict]:
        result = state.get("last_result") or {}
        last_errors = (state.get("last_scan_errors") or []) + (result.get("errors") or [])
        rows = [{"id": "", "name": "同步扫描", "type": "", "library": "", "reason": "scan_failed",
                 "detail": detail, "target": "", "target_guid": "", "retryable": False}
                for detail in dict.fromkeys(self._exception_text(error.get("error"), cfg)
                                            for error in last_errors if not error.get("id"))]
        season_sources = {**snapshot["seasons"], **(result.get("season_failure_sources") or {})}
        for item_id, error in self._recent_item_failures(state).items():
            item = snapshot["items"].get(item_id)
            series_id = season_sources.get(item_id)
            is_season = series_id is not None or item_id in (state.get("season_tags") or {})
            row = snapshot["rows"].get(series_id if is_season else item_id, {})
            guid = "" if is_season else row.get("target_guid", "")
            recorded_guid = error.get("target_guid", "")
            can_retry = (not is_season and item is not None and bool(guid)
                         and (not recorded_guid or guid == recorded_guid)
                         and bool(state.get("enabled")) and cfg.get("sync_enabled") is not False
                         and bool(self._retry_kinds(item, error, cfg, state)))
            rows.append({"id": item_id, "name": error.get("name") or row.get("name") or item_id,
                         "type": "Season" if is_season else row.get("type", error.get("type", "")),
                         "library": row.get("library", ""), "reason": "season_failed" if is_season else "sync_failed",
                         "detail": self._exception_text(error.get("error"), cfg),
                         "target": "" if is_season else row.get("target", ""),
                         "target_guid": guid, "retryable": can_retry})
        return rows

    def _list_exceptions(self, body: dict) -> tuple[int, dict]:
        page, page_size = body.get("page", 1), body.get("page_size", 25)
        library, reason = body.get("library", ""), body.get("reason", "")
        if (type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 100
                or not isinstance(library, str) or not isinstance(reason, str)
                or (reason and reason not in EXCEPTION_REASONS)):
            return 400, {"ok": False, "error": "无效的分页或筛选条件"}
        if not self._exception_scan_lock.acquire(blocking=False):
            return 200, {"ok": False, "busy": True, "error": "异常清单正在扫描，请稍后刷新"}
        cfg, warning = {}, ""
        try:
            cfg = _store.CONFIG.all()
            cache_key = tuple(cfg.get(key) for key in (
                "emby_url", "emby_token", "media_base", "media_host", "media_token", "image_types"))
            now = time.monotonic()
            cached = self._exception_cache
            if body.get("refresh") is True or cached is None or cached[0] != cache_key or cached[1] <= now:
                try:
                    snapshot = self._scan_exceptions(cfg)
                    self._exception_cache = (cache_key, time.monotonic() + EXCEPTION_CACHE_SECONDS, snapshot)
                except (RuntimeError, ValueError) as exc:
                    warning = self._exception_text(exc, cfg)
                    if cached and cached[0] == cache_key:
                        snapshot = cached[2]
                        self._exception_cache = (cache_key, 0, snapshot)
                    else:
                        snapshot = {"items": {}, "seasons": {}, "rows": {}, "libraries": [], "scanned_at": ""}
            else:
                snapshot = cached[2]
        finally:
            self._exception_scan_lock.release()
        state = _store.patch_state(self.meta.id)
        rows = [row for row in snapshot["rows"].values() if row["reason"]]
        rows.extend(self._exception_failures(snapshot, state, cfg))
        if warning:
            if not rows and not snapshot["scanned_at"]:
                return 200, {"ok": False, "error": warning}
            rows = [{**row, "retryable": False} for row in rows]
        rows = [row for row in rows if not library or row["library"] == library]
        counts = Counter(row["reason"] for row in rows)
        rows = [row for row in rows if not reason or row["reason"] == reason]
        priority = {name: pos for pos, name in enumerate(EXCEPTION_REASONS)}
        rows.sort(key=lambda row: (priority[row["reason"]], row["name"].casefold(), row["id"]))
        page = min(page, max(1, (len(rows) + page_size - 1) // page_size))
        start = (page - 1) * page_size
        return 200, {"ok": True, "rows": rows[start:start + page_size], "total": len(rows),
                     "page": page, "page_size": page_size, "libraries": snapshot["libraries"],
                     "counts": dict(counts), "checked": len(snapshot["items"]),
                     "scanned_at": snapshot["scanned_at"], "warning": warning}

    def _retry_exception(self, body: dict) -> tuple[int, dict]:
        item_id, target_guid = body.get("id"), body.get("target_guid")
        if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
               for value in (item_id, target_guid)):
            return 400, {"ok": False, "error": "无效的条目或目标 ID"}
        if not self._webhook_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
            return 409, {"ok": False, "error": "正在同步，请稍后再试"}
        cfg = {}
        try:
            cfg = _store.CONFIG.all()
            state = _store.patch_state(self.meta.id)
            failure = self._recent_item_failures(state).get(item_id)
            if not state.get("enabled") or cfg.get("sync_enabled") is False:
                return 409, {"ok": False, "error": "请先启用海报同步"}
            if not failure or (failure.get("target_guid") or target_guid) != target_guid:
                return 409, {"ok": False, "error": "失败记录或目标已变化，请重新查看异常清单"}
            emby, media = self._emby(cfg), self._media(cfg)
            item = emby.item(item_id)
            if item is None or item.id != item_id or not self._in_scope([item], emby, media):
                return 409, {"ok": False, "error": "Emby 条目已不在允许同步的范围"}
            entries = self.fetch_media_entries(media)
            target, _ = self._match_media_item(item, media, entries=entries)
            current_guid = (target or {}).get("guid") or (target or {}).get("item_guid")
            if str(current_guid or "") != target_guid:
                return 409, {"ok": False, "error": "飞牛影视对应条目已变化，请重新查看异常清单"}
            kinds = self._retry_kinds(item, failure, cfg, state)
            if not kinds:
                return 409, {"ok": False, "error": "失败图片类型已变化，或无法确认可重试的类型"}
            result = self.sync_item(item, cfg=cfg, emby=emby, media=media, entries=entries,
                                    image_types=kinds)
            self._commit_item_tags(item, result, kinds)
            self._record_item_outcome(item, result, kinds)
            self._exception_cache = None
            ok = set(kinds) <= _completed_types(item, result, kinds) and not result.get("errors")
            _log.audit("poster.sync.retry", patch=self.meta.id, result="ok" if ok else "failed",
                       detail=f"Emby {item_id} → 飞牛 {target_guid}")
            return 200, {"ok": ok, "synced": result.get("synced") or [],
                         "errors": [self._exception_text(error, cfg) for error in result.get("errors") or []],
                         "message": self._exception_text(result.get("message"), cfg)}
        except (RuntimeError, ValueError) as exc:
            return 503, {"ok": False, "error": self._exception_text(exc, cfg)}
        finally:
            self._webhook_lock.release()

    # ---- 轻量 HTTP 接口（给面板用） ------------------------------------------
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path == "/exceptions" and method == "POST":
            return self._list_exceptions(body)
        if path == "/retry-exception" and method == "POST":
            return self._retry_exception(body)
        if path == "/compare" and method == "POST":
            # 并排对比：Emby 的 Tmdb ID ↔ 影视的 trim_id，一眼看出能否匹配
            cfg = _store.CONFIG.all()
            emby = self._emby(cfg)
            media = self._media(cfg)
            limit = int(body.get("limit") or 15)

            try:
                emby_items = self._in_scope(emby.items(item_types=SYNC_ITEM_TYPES, limit=500, strict=True),
                                            emby, media)
            except (LibraryScopeError, EmbyFetchError) as exc:
                return 200, {"ok": False, "error": str(exc)}
            entries = self.fetch_media_entries(media)
            if not emby_items:
                return 200, {"ok": False, "error": "Emby 未返回条目"}
            if not entries:
                return 200, {"ok": False, "error": "影视未返回条目（item/list 为空）"}

            emby_tmdb = {str(i.provider_ids.get("Tmdb") or ""): i
                         for i in emby_items if i.provider_ids.get("Tmdb")}
            # 影视侧 trim_id 是 "tm<tmdbid>" / "tt<tmdbid>" 形态，规整为裸数字后比对
            media_tmdb: dict[str, dict] = {}
            for e in entries:
                digits = self._trim_tmdb(e.get("trim_id"))
                if digits:
                    media_tmdb[digits] = e

            both = sorted(set(emby_tmdb) & set(media_tmdb) - {""})
            only_emby = sorted(set(emby_tmdb) - set(media_tmdb) - {""})
            only_media = sorted(set(media_tmdb) - set(emby_tmdb) - {""})

            return 200, {
                "ok": True,
                "emby_count": len(emby_items),
                "media_count": len(entries),
                "emby_with_tmdb": len(emby_tmdb),
                "media_with_trim_id": len(media_tmdb),
                "both": len(both),
                "only_emby": len(only_emby),
                "only_media": len(only_media),
                "sample_both": [
                    {"tmdb": t, "emby": emby_tmdb[t].name,
                     "emby_id": emby_tmdb[t].id,
                     "has_poster": emby_tmdb[t].has_image("Primary"),
                     "media_guid": media_tmdb[t].get("guid", ""),
                     "media": self._entry_title(media_tmdb[t])}
                    for t in both[:limit]
                ],
                "sample_only_emby": [
                    {"tmdb": t, "emby": emby_tmdb[t].name} for t in only_emby[:limit]
                ],
                "sample_only_media": [
                    {"trim_id": t, "media": self._entry_title(media_tmdb[t])}
                    for t in only_media[:limit]
                ],
                "media_sample_raw": [
                    {"guid": e.get("guid"), "title": self._entry_title(e),
                     "trim_id": e.get("trim_id"), "type": e.get("type")}
                    for e in entries[:limit]
                ],
            }
        if path == "/selftest" and method == "POST":
            # 端到端自测：服务端自己有凭据，可以完整跑一遍并逐步汇报。
            # 默认 dry-run（不上传不保存）；显式 write=true 且指定 tmdb 才真正写入并锁定该条目。
            write = body.get("write") in (True, "true", "True", "1", 1)
            tmdb = str(body.get("tmdb") or "").strip()
            if not write:
                return 200, self.selftest(tmdb=tmdb)
            if not tmdb:
                return 400, {"error": "真实写入自测必须指定条目（tmdb）"}
            if not self._webhook_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
                return 409, {"error": "正在同步，请稍后再试"}
            try:
                return 200, self.selftest(tmdb=tmdb, write=True)
            finally:
                self._webhook_lock.release()
        if path in {"/save-test", "/upload-test"} and method == "POST":
            return 410, {"ok": False,
                         "error": "参数试探接口已停用，请用 /selftest 验证真实同步链路"}
        if path == "/probe" and method == "POST":
            # 探查真实 API 返回结构，便于排查"读不到媒体库"这类问题
            cfg = _store.CONFIG.all()
            media = self._media(cfg)
            out: dict[str, Any] = {}
            for label, call in (
                ("item/list", lambda: media.libraries()),
                ("tag/list", lambda: media.request("/tag/list")),
            ):
                try:
                    r = call()
                    body_data = r.data
                    preview = None
                    if isinstance(body_data, dict):
                        preview = {k: (v if not isinstance(v, (list, dict))
                                       else f"<{type(v).__name__} len="
                                            f"{len(v)}>")
                                   for k, v in list(body_data.items())[:8]}
                    out[label] = {"ok": r.ok, "status": r.status, "error": r.error,
                                  "top_keys": list(body_data.keys())
                                  if isinstance(body_data, dict) else None,
                                  "preview": preview}
                    # 附带一小段样本，帮助判断层级
                    if isinstance(body_data, dict):
                        data = body_data.get("data")
                        if isinstance(data, list) and data:
                            out[label]["sample_item_keys"] = (
                                list(data[0].keys()) if isinstance(data[0], dict) else None)
                            out[label]["sample_item"] = json.dumps(
                                data[0], ensure_ascii=False)[:600]
                        elif isinstance(data, dict):
                            out[label]["data_keys"] = list(data.keys())[:12]
                            # 影视的条目列表在 data.list（分页结构）
                            lst = data.get("list")
                            if isinstance(lst, list) and lst:
                                out[label]["list_len"] = len(lst)
                                out[label]["list_item_keys"] = (
                                    list(lst[0].keys()) if isinstance(lst[0], dict) else None)
                                out[label]["first_item"] = json.dumps(
                                    lst[0], ensure_ascii=False)[:2400]
                            first = next((v for v in data.values()
                                          if isinstance(v, list) and v), None)
                            if first and not isinstance(first[0], dict):
                                out[label]["nested_list_len"] = len(first)
                except Exception as exc:
                    out[label] = {"error": str(exc)}
            return 200, out
        if path == "/diagnose" and method == "POST":
            try:
                return 200, self.diagnose(limit=int(body.get("limit") or 30))
            except Exception as exc:
                _log.error(f"匹配诊断异常：{exc}", tag=self.meta.id)
                return 200, {"ok": False, "stage": "diagnose", "error": str(exc)}
        if path == "/poll" and method == "POST":
            dry = bool(body.get("dry_run"))
            force = bool(body.get("force"))
            if not self._webhook_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
                return 409, {"ok": False, "error": "正在同步，请稍后再试"}
            try:
                if force and not dry:
                    _log.audit("poster.sync.force-scan", patch=self.meta.id,
                               detail="全量扫描，成功后才更新基线")
                return 200, self.poll_once(dry_run=dry, ignore_first_run=force,
                                           force=force)
            finally:
                self._webhook_lock.release()
        if path == "/baseline/reset" and method == "POST":
            if not self._webhook_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
                return 409, {"error": "正在同步，请稍后再试"}
            try:
                _store.set_patch_state(
                    self.meta.id, emby_tags={}, season_tags={},
                    baseline_initialized=False, season_baseline_initialized=False,
                    season_retry_repaired=False, poll_pending=[], poll_pending_kinds={},
                    recent_item_errors={}, last_scan_errors=[], last_result={})
                self._exception_cache = None
            finally:
                self._webhook_lock.release()
            return 200, {"ok": True, "message": "基线已重置，下次扫描将重新识别所有条目"}
        if path == "/unlock-locked" and method == "POST":
            # 解除 FnTools 同步时加的图片锁定（只针对记录过的条目）；默认只预览。
            dry = body.get("dry_run") not in (False, "false", "False", "0", 0)
            guid = str(body.get("guid") or "").strip()
            if guid and not re.fullmatch(r"[A-Za-z0-9-]{1,128}", guid):
                return 400, {"error": "无效的条目 guid"}
            if dry:
                return 200, self.unlock_locked(guid=guid, dry_run=True)
            if not self._webhook_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
                return 409, {"error": "正在同步，请稍后再试"}
            try:
                return 200, self.unlock_locked(guid=guid, dry_run=False)
            finally:
                self._webhook_lock.release()
        if path == "/sync-item" and method == "POST":
            # 与轮询 / webhook 共用同步锁，避免并发写同一条目。
            if not self._webhook_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
                return 409, {"error": "正在同步，请稍后再试"}
            try:
                return self._sync_item_request(body)
            finally:
                self._webhook_lock.release()
        return None

    def _sync_item_request(self, body: dict) -> tuple[int, Any]:
        cfg = _store.CONFIG.all()
        emby = self._emby(cfg)
        media = self._media(cfg)
        item_id = str(body.get("item_id") or "").strip()
        tmdb = str(body.get("tmdb") or "").strip()
        dry_run = bool(body.get("dry_run"))

        item = None
        try:
            if item_id:
                item = emby.item(item_id)
                if item is not None and _is_syncable(item) and not self._in_scope([item], emby, media):
                    return 200, {"synced": [], "message": f"{item.name} 不在飞牛影视也有的媒体库中，已忽略"}
            elif tmdb:
                # 按 Tmdb ID 找：先拿两边共有媒体库里的条目再筛
                for cand in self._in_scope(emby.items(item_types=SYNC_ITEM_TYPES, limit=2000, strict=True),
                                           emby, media):
                    if str(cand.provider_ids.get("Tmdb") or "") == tmdb:
                        item = cand
                        break
        except LibraryScopeError as exc:
            return 503, {"error": f"{exc}，请稍后重试"}
        if item is None:
            return 404, {"error": f"Emby 中未找到条目（item_id={item_id} tmdb={tmdb}）"}
        result = self.sync_item(item, cfg=cfg, emby=emby, media=media, dry_run=dry_run)
        if not dry_run:
            kinds, _ = image_types_of(cfg)
            self._commit_item_tags(item, result, kinds)
            self._record_item_outcome(item, result, kinds)
        return 200, result


register(EmbyPosterSync)
