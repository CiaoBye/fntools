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
from pathlib import Path
from typing import Any

from clients.emby import EmbyClient, EmbyFetchError, EmbyItem, parse_webhook
from clients.media import MediaClient, base_from_host, discover_local_token
from core import log as _log
from core import store as _store
from core.patch import (ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus,
                        defer_initial_sync, register)


# 飞牛影视只有电影和剧集，没有合集；Emby 的 BoxSet 永远匹配不到目标，
# 不参与同步，避免每轮都被记为「未匹配」并反复重试。
SYNC_ITEM_TYPES = "Movie,Series"

# 飞牛影视刮削/重建条目期间，写入会短暂返回「Item 不存在」「人物不存在」等错误。
# 出现失败时按此间隔（秒）提前重试，用完后交回常规轮询。
QUICK_RETRY_DELAYS = (120, 300, 900)

MEDIA_NOT_FOUND = "飞牛影视中未找到对应条目"


def _is_syncable(item: EmbyItem) -> bool:
    """只同步飞牛影视能对应上的条目：电影/剧集，且不是 .strm。

    .strm 只出现在榜单类库（如「电影100」），飞牛影视没有建这些库；
    与真实库重复的会把角标海报带过去，只有 .strm 的说明本地文件还在下载，都不应同步。
    """
    return item.item_type in SYNC_ITEM_TYPES.split(",") and not _is_strm(item)


def _path_parts(path: Any) -> tuple[str, ...]:
    return tuple(x for x in str(path or "").replace("\\", "/").split("/") if x)


def _same_dir(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """两端看到的是不是同一个目录：末尾逐级相同，且相同部分覆盖较短一方或至少两级。

    Emby 常跑在容器里（/Media/...）或别的机器上（D:\\Media\\...、\\\\nas\\share\\...），
    飞牛影视看到的是宿主机路径（/vol2/1000/Media/...），所以只比较末尾几级。
    """
    common = 0
    for x, y in zip(reversed(a), reversed(b)):
        if x != y:
            break
        common += 1
    return common > 0 and (common == min(len(a), len(b)) or common >= 2)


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


def _is_raster_image(data: bytes) -> bool:
    """飞牛影视只接受位图；Emby 上偶有 SVG 等矢量 Logo，上传会得到 Internal Error。"""
    return (data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n") or
            (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))


class EmbyPosterSync(Patch):
    _webhook_lock = threading.RLock()
    meta = PatchMeta(
        group="media",
        id="emby-poster-sync",
        name="Emby 海报同步到飞牛影视",
        desc="Emby 的海报、背景图变更后自动同步到飞牛影视，支持 Webhook 与定时扫描。",
        version="0.1.0",
        mode="service",
        file_recovery_required=False,
        risk="medium",
        needs_root=False,
        reversible=True,
        requires_modules=["requests"],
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
                            "default": ["Primary", "Backdrop", "Logo"]},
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

    def _library_scope(self, emby: EmbyClient, media: MediaClient) -> LibraryScope | None:
        """读取两边媒体库目录并对应；读不到或对应不上时返回 None（按全部条目匹配）。"""
        try:
            scope = build_library_scope(emby.virtual_folders(), media.mdb_libraries())
        except Exception as exc:
            _log.warn(f"读取媒体库目录失败，本次按全部 Emby 条目匹配：{exc}", tag=self.meta.id)
            return None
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
        if not cfg.get("media_token"):
            detected = discover_local_token(media.base)
            if detected:
                _store.CONFIG.set("media_token", detected)
                cfg["media_token"] = detected
                media.token = detected

        if cfg.get("media_token"):
            media_ok, media_msg = media.check_token()
            if not media_ok:
                detected = discover_local_token(media.base)
                if detected and detected != cfg.get("media_token"):
                    _store.CONFIG.set("media_token", detected)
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
            previous_errors = last_result.get("errors") or []
            missing = lambda e: isinstance(e, dict) and e.get("error") == MEDIA_NOT_FOUND
            failures = [e for e in previous_errors if not missing(e)]
            unmatched_items = last_result.get("unmatched") or []
            ambiguous = [u for u in unmatched_items if isinstance(u, dict) and u.get("ambiguous")]
            unmatched = len(unmatched_items) - len(ambiguous) + sum(
                missing(e) for e in previous_errors)
            if failures:
                details["sync_errors"] = failures
                retry_at = EmbyPosterSync._retry_at
                if retry_at and int(cfg.get("poll_interval") or 0) > 0:
                    minutes = max(1, round((retry_at - time.monotonic()) / 60))
                    messages.append(f"最近同步有 {len(failures)} 个条目失败，约 {minutes} 分钟后自动重试")
                else:
                    messages.append(f"最近同步有 {len(failures)} 个条目失败，等待重试")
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
                _store.CONFIG.set("media_token", detected)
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

            # 尝试静默在 Emby 端注册 Webhook
            try:
                host = cfg.get("media_host") or "127.0.0.1"
                hook_url = f"http://{host}:18080/hook/emby/{token}"
                emby_client = self._emby(cfg)
                hook_ok, hook_msg = emby_client.ensure_webhook(hook_url)
                if hook_ok:
                    actions.append(f"Emby Webhook：{hook_msg}")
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
        with self._webhook_lock:
            _store.set_patch_state(self.meta.id, enabled=False)
        return ApplyResult(ok=True, message="海报同步已停用（已同步的远端图片不会自动恢复）")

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
                self._schedule_retry(len(result.get("errors") or []))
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
        compare_seen = {} if force else seen

        try:
            items = emby.items(item_types=SYNC_ITEM_TYPES, limit=2000,
                               strict=True)
        except EmbyFetchError as exc:
            _log.warn(f"Emby 扫描失败，保留原同步基线：{exc}", tag=self.meta.id)
            return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                    "errors": [{"error": str(exc)}], "message": "Emby 扫描失败，已保留原基线"}
        scope = self._library_scope(emby, media)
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
        if not items and (seen or st.get("poll_pending")):
            _log.warn("Emby 意外返回空媒体库，保留原同步基线", tag=self.meta.id)
            return {"ok": False, "checked": 0, "changed": 0, "synced": [],
                    "errors": [{"error": "Emby 意外返回空媒体库"}],
                    "message": "Emby 返回空库，已保留原基线"}
        changed: list[EmbyItem] = []
        new_seen: dict[str, dict] = {}
        for it in items:
            key = it.id
            tags = {t: it.tag_of(t) for t in (cfg.get("image_types")
                                              or ["Primary", "Backdrop"])}
            new_seen[key] = {"name": it.name, "tags": tags, "type": it.item_type}
            if compare_seen.get(key, {}).get("tags") != tags:
                changed.append(it)

        result: dict[str, Any] = {"checked": len(items), "changed": len(changed),
                                  "synced": [], "unmatched": [], "errors": [],
                                  "list_duplicates_skipped": len(shadows),
                                  "strm_only_skipped": len(strm_only),
                                  "outside_library_skipped": len(outside),
                                  "libraries": scope.summary() if scope else None}

        # 首次运行策略：避免"刚启用就把整个媒体库处理一遍"。
        #   baseline（默认）= 只记录当前基线，不主动同步
        #   sync           = 首次即全量对齐
        # ignore_first_run=True 时跳过该策略（供"强制扫描"使用）
        if not compare_seen and not repair and not st.get("poll_pending") and not (ignore_first_run or force):
            mode = (cfg.get("first_run_mode") or "baseline").lower()
            result["first_run"] = True
            result["first_run_mode"] = mode
            if mode != "sync":
                if not dry_run:
                    _store.set_patch_state(
                        self.meta.id, emby_tags=new_seen, poll_pending=[],
                        last_poll=time.strftime("%Y-%m-%d %H:%M:%S"),
                        first_run_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                result["message"] = (f"首次运行已建立基线（{len(new_seen)} 个条目），"
                                     f"未主动同步。之后的变更会正常同步；"
                                     f"如需立即全量对齐，请点「立即扫描」并选择强制模式。")
                _log.info(result["message"], tag=self.meta.id)
                return result
            result["message"] = "首次运行按配置执行全量对齐"

        if not changed:
            if not dry_run:
                _store.set_patch_state(self.meta.id, emby_tags=new_seen, shadow_repaired=True,
                                       poll_pending=[], last_result=result)
            result["message"] = "无变化"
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

        # 扫描到的版本不等于已成功写入的版本。未处理/失败项必须保留
        # 原基线，否则之后的轮询会把失败图片误判成「无变化」。
        committed_seen = {key: value for key, value in seen.items()
                          if key in new_seen and key not in repair}
        changed_ids = {it.id for it in changed}
        committed_seen.update({key: value for key, value in new_seen.items()
                               if key not in changed_ids})
        pending: list[str] = []
        for it in changed:
            if stop is not None and stop.is_set():
                result["ok"] = False
                result["message"] = "同步已取消，未完成条目保留重试"
                pending.extend(x.id for x in changed if x.id not in committed_seen)
                break
            try:
                kwargs = {"stop": stop} if stop is not None else {}
                r = self.sync_item(it, cfg=cfg, emby=emby, media=media,
                                   entries=media_entries, dry_run=dry_run, **kwargs)
                if r.get("synced"):
                    result["synced"].append({"id": it.id, "name": it.name,
                                             "images": r["synced"]})
                if r.get("unmatched"):
                    pending.append(it.id)
                    entry = {"id": it.id, "name": it.name}
                    if r.get("ambiguous"):
                        entry.update(ambiguous=True, reason=r.get("message", ""))
                    result["unmatched"].append(entry)
                    continue
                expected = {kind for kind in (cfg.get("image_types") or ["Primary"])
                            if it.has_image(kind)}
                completed = {str(kind).removesuffix("(dry-run)")
                             for kind in r.get("synced", [])} | set(r.get("skipped", []))
                if r.get("errors") or not expected.issubset(completed):
                    pending.append(it.id)
                    detail = r.get("errors") or [r.get("message") or "图片未全部同步"]
                    result["errors"].append({"id": it.id, "name": it.name,
                                             "error": "; ".join(map(str, detail))})
                else:
                    committed_seen[it.id] = new_seen[it.id]
            except Exception as exc:
                pending.append(it.id)
                _log.error(f"同步 {it.name}({it.id}) 失败：{exc}", tag=self.meta.id)
                result["errors"].append({"id": it.id, "name": it.name, "error": str(exc)})

        if not dry_run:
            _store.set_patch_state(self.meta.id, emby_tags=committed_seen,
                                   shadow_repaired=True, poll_pending=pending,
                                   last_poll=time.strftime("%Y-%m-%d %H:%M:%S"),
                                   last_result=result)
        return result

    def handle_webhook(self, payload: dict) -> dict:
        """处理 Emby Webhook 推送。

        Webhook 是外部回调，任何异常都必须被吞掉并转成结果对象 ——
        否则 Emby 会看到 5xx，还可能触发它的重试风暴。
        """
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
        if not self._in_scope([item], emby, media):
            return {"ok": True, "message": f"{item.name} 不在飞牛影视也有的媒体库中，已忽略"}

        r = self.sync_item(item, cfg=cfg, emby=emby, media=media)
        _log.audit("poster.sync.webhook", patch=self.meta.id,
                   result="ok" if r.get("synced") else "skip",
                   detail=f"{item.name} synced={r.get('synced')}")
        return {"ok": bool(r.get("synced")) and not r.get("errors"),
                "item": item.name, "detail": r}

    def sync_item(self, item: EmbyItem, *, cfg: dict, emby: EmbyClient,
                  media: MediaClient, entries: list[dict] | None = None,
                  dry_run: bool = False, stop: threading.Event | None = None) -> dict:
        """把单个条目的图片从 Emby 同步到飞牛影视。"""
        if not _is_syncable(item):
            return {"synced": [], "message": ".strm 或飞牛影视不支持的类型，已忽略"}
        if not any(item.has_image(kind) for kind in (cfg.get("image_types") or ["Primary"])):
            return {"synced": [], "message": "Emby 侧无图片"}

        try:
            target, reason = self._match_media_item(item, media, entries=entries)
        except Exception as exc:
            return {"synced": [], "errors": [f"读取飞牛影视媒体库失败：{exc}"]}
        if target is None:
            return {"synced": [], "unmatched": True, "ambiguous": reason != MEDIA_NOT_FOUND,
                    "message": reason}

        image_types = cfg.get("image_types") or ["Primary"]
        synced: list[str] = []
        skipped: list[str] = []
        errors: list[str] = []

        for itype in image_types:
            if stop is not None and stop.is_set():
                errors.append("同步已取消")
                break
            if not item.has_image(itype):
                continue
            tag = item.tag_of(itype)
            if not tag:
                continue
            try:
                data, ctype = emby.download_image(
                    item.id, itype, tag=tag,
                    max_width=int(cfg.get("max_width") or 2000))
                if not data:
                    _log.warn(f"{item.name} 的 {itype} 下载失败：{ctype}", tag=self.meta.id)
                    errors.append(f"{itype}: 下载失败")
                    continue

                if not _is_raster_image(data):
                    # 不是错误：飞牛不支持该格式，重试也不会成功，记为已处理以免反复重试。
                    skipped.append(itype)
                    _log.info(f"{item.name} 的 {itype} 是 {ctype or '未知格式'}（非 JPG/PNG/WebP），"
                              f"飞牛影视不支持，已跳过", tag=self.meta.id)
                    continue

                if dry_run:
                    synced.append(f"{itype}(dry-run)")
                    continue

                if stop is not None and stop.is_set():
                    errors.append("同步已取消，未上传或保存图片")
                    break

                source_url = emby.image_url(item.id, itype, tag=tag,
                                            max_width=int(cfg.get("max_width") or 2000))
                resp = self._write_image(media, target, itype, data, cfg,
                                         source_url=source_url)
                if resp.get("ok"):
                    synced.append(itype)
                    _log.info(f"{item.name} 的 {itype} 已同步", tag=self.meta.id)
                else:
                    _log.warn(f"{item.name} 的 {itype} 同步失败：{resp.get('error')}",
                              tag=self.meta.id)
                    errors.append(f"{itype}: {resp.get('error')}")
            except Exception as exc:
                # 单张图片失败不应中断其余图片
                _log.error(f"{item.name} 的 {itype} 处理异常：{exc}", tag=self.meta.id)
                errors.append(f"{itype}: {exc}")

        out = {"synced": synced, "target": target.get("name", "")}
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

    def _find_media_item(self, item: EmbyItem, media: MediaClient,
                         entries: list[dict] | None = None) -> dict | None:
        return self._match_media_item(item, media, entries=entries)[0]

    def _match_media_item(self, item: EmbyItem, media: MediaClient,
                          entries: list[dict] | None = None) -> tuple[dict | None, str]:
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
            trim_tmdb = self._trim_tmdb(entry.get("trim_id"))
            ids = {trim_tmdb} if trim_tmdb else set()
            blob = f"{entry.get('path') or ''} {self._entry_title(entry)}"
            ids.update(re.findall(r"(?i)(?<![\w])tmdbid=(\d+)(?!\d)", blob))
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
        def strip_year(s: str) -> str:
            return re.sub(r"\s*[\(（]\d{4}[\)）]\s*$", "", s).strip()

        want_base = strip_year(want)
        if want_base:
            def title_year(title):
                match = re.search(r"[\(（](\d{4})[\)）]\s*$", title)
                return match.group(1) if match else ""
            source_year = title_year(want)
            matches = [e for e in candidates if strip_year(self._entry_title(e)) == want_base
                       and not (source_year and title_year(self._entry_title(e)) and
                                source_year != title_year(self._entry_title(e)))]
            if matches:
                return unique(matches, "标题相同")

        # 5) 路径末段目录名
        want_dir = self._norm(item.path).rsplit("/", 1)[-1] if item.path else ""
        if want_dir:
            matches = [e for e in candidates if
                       self._norm(e.get("path")).rsplit("/", 1)[-1] == want_dir]
            if matches:
                return unique(matches, "目录名相同")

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
                            detail_data: dict | None) -> dict[str, Any]:
        """保留真实编辑表单及锁定状态，只覆盖选定图片。"""
        if not isinstance(detail_data, dict) or not detail_data:
            raise ValueError("未取得现有编辑字段，拒绝保存")
        field = self.IMAGE_FIELD_PLURAL.get(itype)
        if field not in {"posters", "backdrops", "logos"}:
            raise ValueError(f"当前影视编辑接口不支持 {itype} 图片字段")
        payload = {k: v for k, v in detail_data.items() if k in self.DETAIL_ALLOW}
        payload["item_guid"] = guid
        payload[field] = hash_path
        payload[field + "_locked"] = True
        return payload

    @staticmethod
    def _same_image(actual: Any, expected: str) -> bool:
        # 未确认服务器路径改写规则前，不能仅凭同名文件误判成功。
        if not isinstance(actual, str) or not actual or not expected:
            return False
        return actual.lstrip("/") == expected.lstrip("/")

    def _write_image(self, media: MediaClient, target: dict, itype: str,
                     data: bytes, cfg: dict, *, source_url: str = "") -> dict:
        """上传 Emby 实际图片并保存，读回确认后才返回成功。"""
        guid = target.get("guid") or target.get("item_guid") or ""
        if not guid:
            return {"ok": False, "stage": "detail", "error": "目标条目缺少 guid"}
        field = self.IMAGE_FIELD_PLURAL.get(itype)
        if field not in {"posters", "backdrops", "logos"}:
            return {"ok": False, "stage": "detail",
                    "error": f"当前影视编辑接口不支持 {itype}，请从同步图片类型中移除"}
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
            suffix = ".jpg" if data[:2] == b"\xff\xd8" else ".png"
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
            payload = self._build_save_payload(guid, itype, hash_path, src)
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
            return {"ok": True, "hash_path": hash_path, "field": field, "verified": True}
        except Exception as exc:
            return {"ok": False, "stage": "sync", "error": str(exc)}

    def _payload_variants(self, guid: str, itype: str, hash_path: str,
                          detail_data: dict | None):
        # 保留诊断调用兼容性，只提交已确认的表单契约。
        yield "影视编辑表单", self._build_save_payload(guid, itype, hash_path, detail_data)

    # ---- 端到端自测 ----------------------------------------------------------
    def selftest(self, *, tmdb: str = "") -> dict:
        """完整跑一遍同步链路，逐步汇报，用于自动化验证。

        步骤：Emby 连接 → 影视连接 → 取条目 → 匹配 → 下载图片 →
              上传 → 保存编辑表单 → 读回复核。
        """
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
            return {"ok": False, "steps": steps}

        tok_ok, tok_msg = media.check_token()
        step("media_token", tok_ok, tok_msg or "有效")
        if not tok_ok:
            return {"ok": False, "steps": steps}

        entries = self.fetch_media_entries(media)
        step("fetch_entries", bool(entries), f"{len(entries)} 个条目")
        if not entries:
            return {"ok": False, "steps": steps}

        # 选目标条目
        emby_items = self._in_scope(emby.items(item_types=SYNC_ITEM_TYPES, limit=500), emby, media)
        step("emby_items", bool(emby_items), f"{len(emby_items)} 个条目")
        target_item = None
        if tmdb:
            target_item = next((i for i in emby_items
                                if str(i.provider_ids.get("Tmdb") or "") == tmdb), None)
        if target_item is None and emby_items:
            # 优先挑有海报的
            target_item = next((i for i in emby_items if i.has_image("Primary")),
                               emby_items[0])
        if target_item is None:
            step("pick_item", False, "没有可用条目")
            return {"ok": False, "steps": steps}
        step("pick_item", True, f"{target_item.name} (tmdb={target_item.provider_ids.get('Tmdb')})")

        media_entry = self._find_media_item(target_item, media, entries=entries)
        step("match_entry", bool(media_entry),
             self._entry_title(media_entry) if media_entry else "未匹配到影视条目")
        if not media_entry:
            return {"ok": False, "steps": steps}
        guid = str(media_entry.get("guid") or "")

        # 下载图片
        tag = target_item.tag_of("Primary")
        data, ctype = emby.download_image(target_item.id, "Primary", tag=tag,
                                          max_width=int(cfg.get("max_width") or 2000))
        step("download_image", bool(data), f"{len(data) if data else 0} 字节 ctype={ctype}")
        if not data:
            return {"ok": False, "steps": steps}

        result = self._write_image(media, media_entry, "Primary", data, cfg)
        step(result.get("stage") or "sync_and_verify", result.get("ok", False), result)
        return {"ok": bool(result.get("ok")), "guid": guid, "steps": steps,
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

        scope = self._library_scope(emby, media)
        items = [i for i in emby.items(item_types=SYNC_ITEM_TYPES, limit=2000)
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

    # ---- 轻量 HTTP 接口（给面板用） ------------------------------------------
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path == "/compare" and method == "POST":
            # 并排对比：Emby 的 Tmdb ID ↔ 影视的 trim_id，一眼看出能否匹配
            cfg = _store.CONFIG.all()
            emby = self._emby(cfg)
            media = self._media(cfg)
            limit = int(body.get("limit") or 15)

            emby_items = self._in_scope(emby.items(item_types=SYNC_ITEM_TYPES, limit=500), emby, media)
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
            # 供自动化验证使用（外部只需一次 HTTP 调用，无需暴露任何凭据）。
            return 200, self.selftest(tmdb=str(body.get("tmdb") or ""))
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
            if force and not dry:
                _log.audit("poster.sync.force-scan", patch=self.meta.id,
                           detail="全量扫描，成功后才更新基线")
            return 200, self.poll_once(dry_run=dry, ignore_first_run=force,
                                       force=force)
        if path == "/baseline/reset" and method == "POST":
            _store.set_patch_state(self.meta.id, emby_tags={}, poll_pending=[])
            return 200, {"ok": True, "message": "基线已重置，下次扫描将重新识别所有条目"}
        if path == "/sync-item" and method == "POST":
            cfg = _store.CONFIG.all()
            emby = self._emby(cfg)
            item_id = str(body.get("item_id") or "").strip()
            tmdb = str(body.get("tmdb") or "").strip()

            item = None
            if item_id:
                item = emby.item(item_id)
            elif tmdb:
                # 按 Tmdb ID 找：先拿两边共有媒体库里的条目再筛
                for cand in self._in_scope(emby.items(item_types=SYNC_ITEM_TYPES, limit=2000),
                                           emby, self._media(cfg)):
                    if str(cand.provider_ids.get("Tmdb") or "") == tmdb:
                        item = cand
                        break
            if item is None:
                return 404, {"error": f"Emby 中未找到条目（item_id={item_id} tmdb={tmdb}）"}
            return 200, self.sync_item(item, cfg=cfg, emby=emby,
                                       media=self._media(cfg),
                                       dry_run=bool(body.get("dry_run")))
        return None


register(EmbyPosterSync)
