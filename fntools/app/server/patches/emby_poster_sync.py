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

import re
import secrets
import threading
import time
import urllib.parse
from collections import Counter
from typing import Any

from clients.emby import EmbyClient, EmbyFetchError, EmbyItem, is_safe_emby_path_segment, parse_webhook
from clients.media import (MEDIA_UPLOAD_MAX_BYTES, MediaClient,
                           discover_local_token, is_loopback_base)
from core import env as _env
from core import log as _log
from core import store as _store
from core import workers
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._media_sync import diagnostics as _diag
from patches._media_sync import exceptions as _exc
from patches._media_sync import helpers as _sync_helpers
from patches._media_sync import matcher as _matcher
from patches._media_sync import scope as _scope
from patches._media_sync import writer as _writer
from patches._media_sync.exceptions import (EXCEPTION_CACHE_SECONDS,
                                            EXCEPTION_REASONS, SEASON_FIELDS)
from patches._media_sync.matcher import MEDIA_NOT_FOUND
from patches._media_sync.scope import (SYNC_ITEM_TYPES, LibraryScope,
                                       LibraryScopeError, build_library_scope,
                                       drop_list_duplicates)
from patches._media_sync.scope import is_strm as _is_strm
from patches._media_sync.scope import is_syncable as _is_syncable
from patches._media_sync.scope import path_parts as _path_parts
from patches._media_sync.scope import same_dir as _same_dir
from patches._media_sync.scope import tmdb_key as _tmdb_key
from patches._media_sync.scope import valid_season_number as _valid_season_number
from patches._media_sync.writer import (DETAIL_ALLOW, IMAGE_FIELD,
                                        IMAGE_FIELD_PLURAL,
                                        SEASON_CREDIT_ROLE_MAX)
from patches._media_sync.writer import image_suffix as _image_suffix

# 飞牛影视刮削/重建条目期间，写入会短暂返回「Item 不存在」「人物不存在」等错误。
# 出现失败时按此间隔（秒）提前重试，用完后交回常规轮询。
QUICK_RETRY_DELAYS = (120, 300, 900)

# 未配置 image_types 时的默认值（与 core.store 的默认配置一致），全模块只用这一处。
DEFAULT_IMAGE_TYPES = ("Primary", "Backdrop", "Logo")

# 飞牛影视编辑表单只有 posters / backdrops / logos 三个图片字段；
# Thumb、Banner 等类型写不进去，读取配置时直接过滤为 skipped，不进入重试。
SUPPORTED_IMAGE_TYPES = ("Primary", "Backdrop", "Logo")

# webhook 队列按条目去重；超出上限的事件交给定时轮询补齐。
WEBHOOK_QUEUE_LIMIT = 500

# 面板手动操作等待同步锁的时间（秒）；超时返回「正在同步」而不是一直挂起。
MANUAL_LOCK_TIMEOUT = 5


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
    """读取基线条目里已确认的各类型图片标记（兼容旧格式：整条 tags 一次提交）。"""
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


class EmbyPosterSync(Patch):
    IMAGE_FIELD = IMAGE_FIELD
    IMAGE_FIELD_PLURAL = IMAGE_FIELD_PLURAL
    DETAIL_ALLOW = DETAIL_ALLOW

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
        docs="Emby 侧需安装 Webhooks 插件，地址填 http://<NAS_IP>:<FnTools端口>/hook/emby/<token>",
    )

    # ---- 内部工具与领域委托 --------------------------------------------------
    def __init__(self):
        self._webhook_lock = threading.RLock()
        self._worker_lock = threading.RLock()
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._stop_flag: threading.Event | None = None
        self._retry_at: float = 0.0
        self._retry_count: int = 0
        self._webhook_queue: dict[str, dict] = {}
        self._webhook_queue_lock = threading.Lock()
        self._webhook_thread: threading.Thread | None = None
        self._webhook_stop: workers.Run | None = None
        self._exception_scan_lock = threading.Lock()
        self._exception_cache = None

    def _cfg(self, ctx: PatchContext) -> dict:
        return _sync_helpers.merge_config(ctx)

    def _emby(self, cfg: dict) -> EmbyClient:
        return _sync_helpers.build_emby_client(cfg)

    def _media(self, cfg: dict) -> MediaClient:
        return _sync_helpers.build_media_client(cfg)

    def _library_scope(self, emby: EmbyClient, media: MediaClient,
                       folders: list[dict] | None = None) -> LibraryScope | None:
        return _scope.resolve_library_scope(emby, media, folders, log=_log, log_tag=self.meta.id)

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
        old_tok = str(cfg.get("media_token") or "").strip()
        if not old_tok and workers.is_host():
            detected = discover_local_token(media.base, wait=False)
            if detected:
                if _store.commit_discovered_media_token(media.base, detected, expected_old_token=""):
                    cfg["media_token"] = detected
                    media.token = detected

        if cfg.get("media_token"):
            media_ok, media_msg = media.check_token()
            if not media_ok and workers.is_host():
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
                retry_at = self._retry_at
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
        if ctx.dry_run:
            ok, message = self._emby(cfg).test()
            if not ok:
                return ApplyResult(ok=False, message=f"Emby 连接失败：{message}")
            return ApplyResult(ok=True, message="预演：Emby 连接正常，不会真正写回图片")
        if not str(cfg.get("emby_url") or "").strip() or not str(cfg.get("emby_token") or "").strip():
            return ApplyResult(ok=False, message="请先在「设置」中填写 Emby 地址与 API Key")
        if not (_store.CONFIG.get("webhook_token") or cfg.get("webhook_token")):
            _store.CONFIG.set("webhook_token", secrets.token_urlsafe(24))
        _store.set_patch_state(self.meta.id, started_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        return ApplyResult(ok=True, message="海报同步已启用",
                           actions=["定时扫描由常驻服务在后台执行"])

    def _setup_webhook(self, stop: threading.Event) -> None:
        cfg = _store.CONFIG.all()
        token = cfg.get("webhook_token")
        if not token or not cfg.get("emby_token"):
            return
        host = urllib.parse.urlsplit(_store.effective_media_base(cfg)).hostname or "127.0.0.1"
        netloc = f"[{host}]" if ":" in host else host
        if not workers.active(self.meta.id, stop):
            return
        ok, message = self._emby(cfg).ensure_webhook(
            f"http://{netloc}:{_env.PORT}/hook/emby/{token}",
            can_write=lambda: workers.active(self.meta.id, stop),
        )
        if not ok and workers.active(self.meta.id, stop):
            message = message.replace(str(token), "<redacted>").replace(str(cfg["emby_token"]), "<redacted>")
            _log.warn(f"注册 Emby Webhook 失败：{message}", tag=self.meta.id)
        state = {"ok": bool(ok), "message": message, "host": host}
        if ok and is_loopback_base(f"http://{netloc}") and not is_loopback_base(cfg.get("emby_url") or ""):
            state["warning"] = (
                f"Webhook 回调地址使用 {host}，而 Emby 不在本机，Emby 可能无法访问该地址；"
                "请在设置中把「飞牛影视地址」改为 Emby 可访问的局域网 IP，否则只能依靠定时轮询")
        workers.save_state(self.meta.id, stop, webhook=state)

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="（预演）停止海报同步")
        with self._worker_lock:
            self._stopping = True
        try:
            self._clear_webhook_queue()
            if not self._stop_worker():
                return ApplyResult(ok=False, message="正在等待同步请求结束，尚未完成停用，请稍后重试")
            _store.set_patch_state(self.meta.id, enabled=False)
        finally:
            with self._worker_lock:
                self._stopping = False
        return ApplyResult(ok=True, message="海报同步已停用（已同步的远端图片不会自动恢复；"
                                            "FnTools 加的海报锁定可在补丁接口 /unlock-locked 解除）")

    def on_start(self, ctx: PatchContext) -> None:
        self.reconcile_worker(ctx)

    def reconcile_worker(self, ctx: PatchContext) -> None:
        if workers.is_host() and _store.patch_state(self.meta.id).get("enabled"):
            self._start_worker()
        else:
            if self._stop_flag:
                self._stop_flag.set()
            self._clear_webhook_queue()

    def on_stop(self, ctx: PatchContext) -> None:
        self._clear_webhook_queue()
        self._stop_worker()
        thread = self._webhook_thread
        if thread and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=5)

    def _start_worker(self) -> None:
        if not workers.is_host() or not _store.patch_state(self.meta.id).get("enabled"):
            return
        with self._worker_lock:
            if self._stopping:
                return
            if self._thread and self._thread.is_alive():
                if not workers.active(self.meta.id, self._stop_flag):
                    self._stop_flag.set()
                return
            self._stop_flag = workers.Run(self.meta.id)
            self._thread = threading.Thread(target=self._poll_loop,
                                            args=(self._stop_flag,), daemon=True,
                                            name="fntools-poster-poll")
            self._thread.start()
        _log.info("海报同步轮询线程已启动", tag=self.meta.id)

    def _stop_worker(self) -> bool:
        with self._worker_lock:
            if self._stop_flag:
                self._stop_flag.set()
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=10)
        with self._worker_lock:
            if thread and thread.is_alive():
                return False
            if self._thread is thread:
                self._thread = None
        _log.info("海报同步轮询线程已停止", tag=self.meta.id)
        return True

    def _poll_loop(self, stop: threading.Event) -> None:
        if not workers.active(self.meta.id, stop):
            return
        next_regular = 0.0
        try:
            self._setup_webhook(stop)
        except Exception as exc:
            _log.warn(f"注册 Emby Webhook 失败：{exc}", tag=self.meta.id)
        try:
            self._discover_missing_token(_store.CONFIG.all(), stop)
        except Exception as exc:
            _log.warn(f"自动读取影视凭据失败：{exc}", tag=self.meta.id)
        while workers.active(self.meta.id, stop):
            cfg = _store.CONFIG.all()
            interval = int(cfg.get("poll_interval") or 0)
            if interval <= 0:
                stop.wait(30)
                continue
            now = time.monotonic()
            due = min(next_regular, self._retry_at or next_regular)
            if now < due:
                stop.wait(min(due - now, 30))
                continue
            if now >= next_regular:
                next_regular = now + interval
            with self._worker_lock:
                self._retry_at = 0.0
            try:
                self._discover_missing_token(cfg, stop)
                self.poll_once(stop=stop)
            except Exception as exc:
                _log.error(f"轮询异常：{exc}", tag=self.meta.id)

    def _discover_missing_token(self, cfg: dict, stop: threading.Event) -> None:
        if cfg.get("media_token") or not workers.active(self.meta.id, stop):
            return
        base = _store.effective_media_base(cfg)
        token = discover_local_token(base)
        if token:
            with _store.STATE_LOCK:
                if workers.active(self.meta.id, stop):
                    _store.commit_discovered_media_token(base, token, expected_old_token="")

    # ---- 核心业务 -----------------------------------------------------------
    def poll_once(self, *, dry_run: bool = False, ignore_first_run: bool = False,
                  force: bool = False, stop: threading.Event | None = None) -> dict:
        with self._webhook_lock:
            if not workers.active(self.meta.id, stop):
                return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                        "errors": [], "message": "同步已取消"}
            result = self._poll_once(dry_run=dry_run, ignore_first_run=ignore_first_run,
                                     force=force, stop=stop)
            if not dry_run and workers.active(self.meta.id, stop):
                errors = result.get("errors") or []
                if result.get("ok") is False and errors:
                    scan_errors = [row for row in errors if not row.get("id")]
                    if scan_errors:
                        workers.save_state(self.meta.id, stop, last_scan_errors=scan_errors)
                elif _store.patch_state(self.meta.id).get("last_scan_errors"):
                    workers.save_state(self.meta.id, stop, last_scan_errors=[])
                self._schedule_retry(len(errors))
            return result

    def _schedule_retry(self, failed: int) -> None:
        """失败后按 QUICK_RETRY_DELAYS 提前安排重试；成功一次即重置。"""
        with self._worker_lock:
            if not failed:
                self._retry_count, self._retry_at = 0, 0.0
                return
            if self._retry_count >= len(QUICK_RETRY_DELAYS):
                self._retry_at = 0.0
                return
            delay = QUICK_RETRY_DELAYS[self._retry_count]
            self._retry_count += 1
            self._retry_at = time.monotonic() + delay
            attempt = self._retry_count
        _log.info(f"{failed} 个条目同步失败，{delay // 60} 分钟后自动重试"
                  f"（第 {attempt}/{len(QUICK_RETRY_DELAYS)} 次）", tag=self.meta.id)

    def _poll_once(self, *, dry_run: bool = False, ignore_first_run: bool = False,
                   force: bool = False, stop: threading.Event | None = None) -> dict:
        """扫描 Emby 的图片版本标记，与上次记录对比，变化则同步。"""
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
            items = emby.items(item_types=SYNC_ITEM_TYPES, limit=2000, strict=True)
        except EmbyFetchError as exc:
            _log.warn(f"Emby 扫描失败，保留原同步基线：{exc}", tag=self.meta.id)
            return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                    "errors": [{"error": str(exc)}], "message": "Emby 扫描失败，已保留原基线"}
        try:
            scope = self._library_scope(emby, media)
        except LibraryScopeError as exc:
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
        if shadows and not st.get("shadow_repaired"):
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
            old = _baseline_tags(compare_seen.get(key), kinds)
            diff = [t for t in kinds if old.get(t, "") != tags[t]]
            if key in pending_set:
                stored_pending = [t for t in pending_kinds_prev.get(key, []) if t in kinds]
                rem_kinds = stored_pending or ([t for t in kinds if tags[t]] or list(kinds))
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

        if not baseline_initialized and not repair and not (ignore_first_run or force):
            mode = (cfg.get("first_run_mode") or "baseline").lower()
            result["first_run"] = True
            result["first_run_mode"] = mode
            if mode != "sync":
                if not dry_run:
                    workers.save_state(
                        self.meta.id, stop, emby_tags=new_seen, baseline_initialized=True,
                        poll_pending=[], poll_pending_kinds={},
                        last_poll=time.strftime("%Y-%m-%d %H:%M:%S"),
                        first_run_at=time.strftime("%Y-%m-%d %H:%M:%S"))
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
                workers.save_state(self.meta.id, stop, emby_tags=new_seen,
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
            return {"ok": False, "checked": len(items), "changed": len(changed),
                    "synced": [], "unmatched": [], "errors": [{"error": str(exc)}],
                    "message": "读取飞牛影视媒体库失败，已保留同步基线"}

        conflicts = _matcher.item_target_conflicts(
            items, media_entries, lambda item, candidates: self._match_media_item(
                item, media, entries=candidates, log_nonmatches=False))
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
            if not workers.active(self.meta.id, stop):
                result["ok"] = False
                result["message"] = "同步已取消，未完成条目保留重试"
                for x in changed:
                    if x.id not in processed:
                        mark_pending(x.id, changed_kinds[x.id])
                break
            todo = changed_kinds[it.id]
            processed.add(it.id)
            if it.id in conflicts:
                guid, reason = conflicts[it.id]
                mark_pending(it.id, todo)
                result["errors"].append({"id": it.id, "name": it.name, "type": it.item_type,
                                         "error": reason, "images": todo, "target_guid": guid,
                                         "conflict": True})
                continue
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
            workers.save_state(self.meta.id, stop, emby_tags=committed_seen,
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
        if not workers.active(self.meta.id, stop):
            result.update(ok=False, message="同步已取消，未完成条目保留重试")
            return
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
        source_counts = Counter((s.series_id, s.index_number) for s in seasons)
        duplicate_source_keys = {k for k, cnt in source_counts.items() if cnt > 1}
        if duplicate_source_keys:
            _log.warn(f"Emby 存在 {len(duplicate_source_keys)} 组重复季号，已跳过以免互相覆盖",
                      tag=self.meta.id)
        current = {s.id: {"name": f"{series[s.series_id].name} {s.name}".strip(),
                          "tag": s.tag_of("Primary")} for s in seasons}
        result["seasons_checked"] = len(current)

        st_season = _store.patch_state(self.meta.id)
        season_init = st_season.get("season_baseline_initialized")
        is_season_first_run = (previous is None) or (season_init is False and not previous)
        if is_season_first_run and not force and (cfg.get("first_run_mode") or "baseline").lower() != "sync":
            if not dry_run:
                workers.save_state(self.meta.id, stop, season_tags=current,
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
        fn_seasons, lookup_errors = {}, {}
        if changed:
            index = self._matching_index(entries or [])
            season_cache: dict[str, dict[int, list[dict]] | Exception] = {}
            for series_id in dict.fromkeys(s.series_id for s in seasons):
                if not workers.active(self.meta.id, stop):
                    break
                parent = series[series_id]
                try:
                    candidates = self._matching_candidates(parent, entries or [], index)
                    fn_seasons[series_id] = self._fn_seasons_of(
                        parent, media, candidates, cache=season_cache) or {}
                except Exception as exc:
                    lookup_errors[series_id] = str(exc)
        season_rows = {s.id: fn_seasons.get(s.series_id, {}).get(s.index_number, []) for s in seasons}
        conflicts = _matcher.target_conflicts((str(rows[0]["guid"]), s.id) for s in seasons
                                              if len(rows := season_rows[s.id]) == 1)
        season_failures = {}
        for season in changed:
            if not workers.active(self.meta.id, stop):
                result["ok"] = False
                result["message"] = "同步已取消，未完成条目保留重试"
                break
            name = current[season.id]["name"]
            try:
                if season.series_id in lookup_errors:
                    raise RuntimeError(lookup_errors[season.series_id])
                rows = season_rows[season.id]
                guid = str(rows[0]["guid"]) if len(rows) == 1 else ""
                if guid in conflicts:
                    unmatched += 1
                    result["errors"].append({"id": season.id, "name": name,
                                             "error": conflicts[guid], "target_guid": guid})
                    season_failures[season.id] = season.series_id
                    continue
                if not guid or (season.series_id, season.index_number) in duplicate_source_keys:
                    unmatched += 1
                    continue
                target = {"guid": guid, "title": name}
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
            workers.save_state(self.meta.id, stop, season_tags=committed,
                                   season_baseline_initialized=True,
                                   season_retry_repaired=True)

    def _seasons_missed_by_forced_sync(self, current: dict, baseline: dict) -> set[str]:
        st = _store.patch_state(self.meta.id)
        if st.get("season_retry_repaired") or not baseline:
            return set()
        written = {str(x.get("name")) for x in (st.get("locked_targets") or {}).values()
                   if isinstance(x, dict)}
        missed = {k for k in baseline if k in current and current[k]["name"] not in written}
        return missed if len(missed) * 2 < len(current) else set()

    def _fn_seasons_of(self, series: EmbyItem, media: MediaClient,
                       entries: list[dict], *,
                       cache: dict[str, dict[int, list[dict]] | Exception]) -> dict[int, list[dict]] | None:
        target, _ = self._match_media_item(series, media, entries=entries)
        guid = str((target or {}).get("guid") or (target or {}).get("item_guid") or "")
        if not guid:
            return None
        if guid in cache:
            cached = cache[guid]
            if isinstance(cached, Exception):
                raise cached
            return cached
        try:
            seasons = media.seasons(guid)
        except Exception as exc:
            cache[guid] = exc
            raise
        grouped: dict[int, list[dict]] = {}
        for row in seasons:
            number = row.get("season_number")
            if isinstance(number, int) and not isinstance(number, bool) and row.get("guid"):
                grouped.setdefault(number, []).append(row)
        cache[guid] = grouped
        return grouped

    def _sync_season_poster(self, season: EmbyItem, target: dict, name: str, *, cfg: dict,
                            emby: EmbyClient, media: MediaClient,
                            dry_run: bool,
                            stop: threading.Event | None = None) -> tuple[str, str]:
        """返回 (synced | skipped | cancelled | error, 错误信息)。"""
        max_width = int(cfg.get("max_width") or 2000)
        status, data, detail = _sync_helpers.fetch_emby_raster_image(
            emby, season.id, "Primary",
            tag=season.tag_of("Primary"), max_width=max_width,
            fit_fn=self._fit_upload_limit, label=name, stop=stop,
        )
        if status == "cancelled":
            return "cancelled", "同步已取消"
        if status == "download_failed":
            _log.warn(f"{name} 的海报下载失败：{detail}", tag=self.meta.id)
            return "error", "下载失败"
        if status == "unsupported_format":
            _log.info(f"{name} 的海报是 {detail or '未知格式'}，飞牛影视不支持，已跳过", tag=self.meta.id)
            return "skipped", ""
        if status == "too_large":
            return "error", detail
        if dry_run:
            return "synced", ""
        if not workers.active(self.meta.id, stop):
            return "cancelled", "同步已取消"
        kwargs = {"stop": stop} if stop is not None else {}
        resp = self._write_image(media, target, "Primary", data, cfg,
                                 role_limit=SEASON_CREDIT_ROLE_MAX, **kwargs)
        if resp.get("ok"):
            _log.info(f"{name} 的海报已同步", tag=self.meta.id)
            return "synced", ""
        _log.warn(f"{name} 的海报同步失败：{resp.get('error')}", tag=self.meta.id)
        return "error", str(resp.get("error"))

    def _commit_item_tags(self, item: EmbyItem, result: dict, kinds: list[str]) -> None:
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
    def handle_webhook(self, payload: dict) -> dict:
        try:
            if (not workers.is_host() or not _store.patch_state(self.meta.id).get("enabled")
                    or _store.CONFIG.get("sync_enabled") is False):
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
        with self._webhook_queue_lock:
            if self._stopping or not workers.is_host():
                return False
            thread = self._webhook_thread
            if thread and thread.is_alive() and not workers.active(self.meta.id, self._webhook_stop):
                return False
            if item_id not in self._webhook_queue and len(self._webhook_queue) >= WEBHOOK_QUEUE_LIMIT:
                return False
            self._webhook_queue[item_id] = payload
            if thread is None or not thread.is_alive():
                self._webhook_stop = workers.Run(self.meta.id)
                self._webhook_thread = threading.Thread(
                    target=self._drain_webhooks, args=(self._webhook_stop,),
                    daemon=True, name="fntools-poster-webhook")
                self._webhook_thread.start()
        return True

    def _drain_webhooks(self, stop: workers.Run) -> None:
        while True:
            with self._webhook_queue_lock:
                if not workers.active(self.meta.id, stop):
                    self._webhook_queue.clear()
                if not self._webhook_queue:
                    if self._webhook_thread is threading.current_thread():
                        self._webhook_thread = None
                    return
                item_id = next(iter(self._webhook_queue))
                payload = self._webhook_queue.pop(item_id)
            try:
                result = self._process_webhook(payload, stop)
            except Exception as exc:
                result = {"ok": False, "message": str(exc)}
            if not result.get("ok"):
                _log.warn(f"webhook 条目 {item_id} 未同步：{result.get('message') or result}",
                          tag=self.meta.id)

    def _clear_webhook_queue(self) -> None:
        with self._webhook_queue_lock:
            if self._webhook_stop:
                self._webhook_stop.set()
            self._webhook_queue.clear()

    def _process_webhook(self, payload: dict, stop: workers.Run) -> dict:
        with self._webhook_lock:
            if not workers.active(self.meta.id, stop) or _store.CONFIG.get("sync_enabled") is False:
                return {"ok": False, "message": "海报同步补丁未启用"}
            try:
                return self._handle_webhook_inner(payload, stop=stop)
            except Exception as exc:
                _log.error(f"处理 webhook 异常：{exc}", tag=self.meta.id)
                import traceback
                _log.error(traceback.format_exc()[-800:], tag=self.meta.id)
                return {"ok": False, "message": f"处理异常：{exc}"}

    def _handle_webhook_inner(self, payload: dict, *, stop: threading.Event | None = None) -> dict:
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
            return {"ok": False, "message": f"{exc}，本次不同步，稍后由轮询重试"}
        if not in_scope:
            return {"ok": True, "message": f"{item.name} 不在飞牛影视也有的媒体库中，已忽略"}

        kinds, _ = image_types_of(cfg)
        kwargs = {"stop": stop} if stop is not None else {}
        r = self.sync_item(item, cfg=cfg, emby=emby, media=media, **kwargs)
        with _store.STATE_LOCK:
            if workers.active(self.meta.id, stop):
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
        """把单个条目的图片从 Emby 同步到飞牛影视。"""
        if not workers.active(self.meta.id, stop):
            return {"synced": [], "errors": ["同步已取消"]}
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
        max_width = int(cfg.get("max_width") or 2000)

        for itype in configured:
            if not workers.active(self.meta.id, stop):
                errors.append("同步已取消")
                break
            if not item.has_image(itype):
                continue
            tag = item.tag_of(itype)
            if not tag:
                continue
            try:
                status, data, detail = _sync_helpers.fetch_emby_raster_image(
                    emby, item.id, itype,
                    tag=tag, max_width=max_width,
                    fit_fn=self._fit_upload_limit, label=item.name, stop=stop,
                )
                if status == "cancelled":
                    errors.append("同步已取消")
                    break
                if status == "download_failed":
                    _log.warn(f"{item.name} 的 {itype} 下载失败：{self._exception_text(detail, cfg)}",
                              tag=self.meta.id)
                    errors.append(f"{itype}: 下载失败")
                    continue
                if status == "unsupported_format":
                    skipped.append(itype)
                    _log.info(f"{item.name} 的 {itype} 是 {detail or '未知格式'}（非 JPG/PNG/WebP），"
                              f"飞牛影视不支持，已跳过", tag=self.meta.id)
                    continue
                if status == "too_large":
                    _log.warn(f"{item.name} 的 {itype} 同步失败：{detail}", tag=self.meta.id)
                    errors.append(f"{itype}: {detail}")
                    continue
                if dry_run:
                    synced.append(f"{itype}(dry-run)")
                    continue
                if not workers.active(self.meta.id, stop):
                    errors.append("同步已取消，未上传或保存图片")
                    break

                kwargs = {"stop": stop} if stop is not None else {}
                resp = self._write_image(media, target, itype, data, cfg,
                                         role_limit=SEASON_CREDIT_ROLE_MAX, **kwargs)
                if resp.get("ok"):
                    synced.append(itype)
                    _log.info(f"{item.name} 的 {itype} 已同步", tag=self.meta.id)
                else:
                    _log.warn(f"{item.name} 的 {itype} 同步失败：{resp.get('error')}",
                              tag=self.meta.id)
                    errors.append(f"{itype}: {resp.get('error')}")
            except Exception as exc:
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

    # ---- 匹配、写入、异常清单与诊断委托 --------------------------------------
    @staticmethod
    def _iter_entries(libs: list) -> list[dict]:
        return _matcher.iter_entries(libs)

    def fetch_media_entries(self, media: MediaClient) -> list[dict]:
        return _matcher.fetch_media_entries(media)

    @staticmethod
    def _norm(path: str) -> str:
        return _matcher.norm_path(path)

    @staticmethod
    def _entry_title(entry: dict) -> str:
        return _matcher.entry_title(entry)

    @staticmethod
    def _trim_tmdb(trim_id: Any) -> str:
        return _matcher.trim_tmdb(trim_id)

    @classmethod
    def _tmdb_matches_trim(cls, tmdb: str, trim_id: str) -> bool:
        return _matcher.tmdb_matches_trim(tmdb, trim_id)

    @classmethod
    def _entry_tmdb_ids(cls, entry: dict) -> set[str]:
        return _matcher.entry_tmdb_ids(entry)

    @staticmethod
    def _strip_title_year(title: str) -> str:
        return _matcher.strip_title_year(title)

    @classmethod
    def _directory_name(cls, path: str) -> str:
        return _matcher.directory_name(path)

    def _find_media_item(self, item: EmbyItem, media: MediaClient,
                         entries: list[dict] | None = None) -> dict | None:
        return self._match_media_item(item, media, entries=entries)[0]

    def _match_media_item(self, item: EmbyItem, media: MediaClient,
                          entries: list[dict] | None = None, *,
                          log_nonmatches: bool = True) -> tuple[dict | None, str]:
        return _matcher.match_media_item(
            item, media, entries=entries,
            fetch_entries=self.fetch_media_entries,
            log_nonmatches=log_nonmatches,
            log=_log, log_tag=self.meta.id,
        )

    def _build_save_payload(self, guid: str, itype: str, hash_path: str,
                            detail_data: dict | None, *, role_limit: int = 0) -> dict[str, Any]:
        return _writer.build_save_payload(guid, itype, hash_path, detail_data, role_limit=role_limit)

    @staticmethod
    def _same_image(actual: Any, expected: str) -> bool:
        return _writer.same_image(actual, expected)

    def _fit_upload_limit(self, emby: EmbyClient, item_id: str, itype: str, tag: str,
                          data: bytes | None, ctype: str, *, max_width: int,
                          label: str = "") -> tuple[bytes, str]:
        return _writer.fit_upload_limit(
            emby, item_id, itype, tag, data, ctype,
            max_width=max_width, label=label, log=_log, log_tag=self.meta.id,
        )

    def _write_image(self, media: MediaClient, target: dict, itype: str,
                     data: bytes, cfg: dict, *, role_limit: int = 0,
                     stop: threading.Event | None = None) -> dict:
        return _writer.write_image(
            media, target, itype, data,
            role_limit=role_limit,
            build_payload_fn=self._build_save_payload,
            same_image_fn=self._same_image,
            on_locked=self._record_locked_target,
            can_write=lambda: workers.active(self.meta.id, stop),
        )

    def _record_locked_target(self, guid: str, field: str, target: dict) -> None:
        _writer.record_locked_target(self.meta.id, guid, field, target, log=_log)

    def unlock_locked(self, *, guid: str = "", dry_run: bool = True) -> dict:
        return _writer.unlock_locked(self.meta.id, self._media, guid=guid, dry_run=dry_run, log=_log)

    def _payload_variants(self, guid: str, itype: str, hash_path: str,
                          detail_data: dict | None):
        yield "影视编辑表单", self._build_save_payload(guid, itype, hash_path, detail_data)

    def selftest(self, *, tmdb: str = "", write: bool = False) -> dict:
        return _diag.selftest(self, tmdb=tmdb, write=write)

    def diagnose(self, limit: int = 30) -> dict:
        return _diag.diagnose(self, limit=limit)

    def _matching_index(self, entries: list[dict]) -> dict:
        return _matcher.build_matching_index(entries)

    def _matching_candidates(self, item: EmbyItem, entries: list[dict], index: dict) -> list[dict]:
        return _matcher.matching_candidates(item, entries, index)

    @staticmethod
    def _diagnostic_library(path: str, locations: list[tuple]) -> str:
        return _exc.diagnostic_library(path, locations)

    def _scan_exceptions(self, cfg: dict) -> dict:
        return _exc.scan_exceptions(self, cfg, image_types_fn=image_types_of)

    @staticmethod
    def _exception_text(value, cfg: dict) -> str:
        return _exc.exception_text(value, cfg)

    @staticmethod
    def _recent_item_failures(state: dict) -> dict:
        return _exc.recent_item_failures(state)

    @staticmethod
    def _retry_kinds(item: EmbyItem, failure: dict, cfg: dict, state: dict) -> list[str]:
        return _exc.retry_kinds(
            item, failure, cfg, state,
            image_types_fn=image_types_of, baseline_tags_fn=_baseline_tags,
        )

    def _exception_failures(self, snapshot: dict, state: dict, cfg: dict) -> list[dict]:
        return _exc.exception_failures(self, snapshot, state, cfg)

    def _list_exceptions(self, body: dict) -> tuple[int, dict]:
        return _exc.list_exceptions(self, body, cache_seconds=EXCEPTION_CACHE_SECONDS)

    def _retry_exception(self, body: dict) -> tuple[int, dict]:
        return _exc.retry_exception(
            self, body, lock_timeout=MANUAL_LOCK_TIMEOUT,
            completed_types_fn=_completed_types, log=_log,
        )

    # ---- 轻量 HTTP 接口（给面板用） ------------------------------------------
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if method != "POST":
            return None
        if path == "/exceptions":
            return self._list_exceptions(body)
        if path == "/retry-exception":
            return self._retry_exception(body)
        if path == "/compare":
            return 200, _diag.compare_items(self, body)
        if path == "/selftest":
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
        if path == "/save-test":
            return 410, {"ok": False,
                         "error": "参数试探接口已停用，请用 /selftest 验证真实同步链路"}
        if path == "/probe":
            return 200, _diag.probe_media_api(self)
        if path == "/diagnose":
            try:
                return 200, self.diagnose(limit=int(body.get("limit") or 30))
            except Exception as exc:
                _log.error(f"匹配诊断异常：{exc}", tag=self.meta.id)
                return 200, {"ok": False, "stage": "diagnose", "error": str(exc)}
        if path == "/poll":
            dry = bool(body.get("dry_run"))
            force = bool(body.get("force"))
            if not self._webhook_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
                return 409, {"ok": False, "error": "正在同步，请稍后再试"}
            try:
                if force and not dry:
                    _log.audit("poster.sync.force-scan", patch=self.meta.id,
                               detail="全量扫描，成功后才更新基线")
                return 200, self.poll_once(dry_run=dry, ignore_first_run=force, force=force)
            finally:
                self._webhook_lock.release()
        if path == "/baseline/reset":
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
        if path == "/unlock-locked":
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
        if path == "/sync-item":
            if not self._webhook_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
                return 409, {"error": "正在同步，请稍后再试"}
            try:
                return self._sync_item_request(body)
            finally:
                self._webhook_lock.release()
        return None

    def _sync_item_request(self, body: dict) -> tuple[int, Any]:
        item_id = str(body.get("item_id") or "").strip()
        if item_id and not is_safe_emby_path_segment(item_id):
            return 400, {"error": "无效的 Emby 条目 ID"}
        cfg = _store.CONFIG.all()
        emby = self._emby(cfg)
        media = self._media(cfg)
        tmdb = str(body.get("tmdb") or "").strip()
        dry_run = bool(body.get("dry_run"))

        item = None
        try:
            if item_id:
                item = emby.item(item_id)
                if item is not None and _is_syncable(item) and not self._in_scope([item], emby, media):
                    return 200, {"synced": [], "message": f"{item.name} 不在飞牛影视也有的媒体库中，已忽略"}
            elif tmdb:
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
