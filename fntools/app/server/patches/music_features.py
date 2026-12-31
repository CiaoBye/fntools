"""飞牛音乐的四个独立功能：歌手封面 / 曲目信息同步 / 自动刷新 / 歌手列表净化。"""
from __future__ import annotations

from contextlib import closing
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from core import env as _env
from core import log as _log
from core import patch as _patch
from core import store as _store
from core import workers
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._music import album_align as _album_align, album_cover as _album_cover, common as _music_common

from .music_artist_enhancer import MusicArtistEnhancer, _music_write_lock, _setting_enabled
from .music_auto_refresh import DEFAULT_INTERVAL as _AUTO_REFRESH_DEFAULT_INTERVAL, MusicFileWatcher

LOADER_ID, COVER_ID, METADATA_ID, ALIGN_ID, AUTO_REFRESH_ID = (
    "music-artist-enhancer", "music-artist-cover", "music-metadata-sync", "music-artist-align", "music-auto-refresh"
)
AUTO_REFRESH_INTERVAL_KEY = "music_auto_refresh_interval"
_AUTO_REFRESH_MIN_INTERVAL, _AUTO_REFRESH_MAX_INTERVAL = 30, 24 * 3600


def _admin_music_token() -> str:
    if not (db := _music_service()._find_music_db()):
        return ""
    try:
        with closing(_music_common.connect_ro(db, timeout=5.0)) as conn:
            rows = conn.execute("SELECT ut.token FROM user_token ut JOIN user u ON u.id=ut.user_id WHERE u.role='admin' AND u.status='active' AND julianday(ut.expired_at)>julianday('now') ORDER BY ut.updated_at DESC, ut.id DESC LIMIT 5").fetchall()
        return next((t for (t,) in rows if isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9._~-]{16,512}", t)), "")
    except sqlite3.Error:
        return ""


def _music_service() -> MusicArtistEnhancer:
    service = _patch.get(LOADER_ID)
    if not isinstance(service, MusicArtistEnhancer):
        raise RuntimeError("未找到已注册的音乐网页加载器")
    return service


def auto_refresh_interval() -> int:
    try:
        value = int(float(_store.CONFIG.get(AUTO_REFRESH_INTERVAL_KEY) or 0))
    except (TypeError, ValueError):
        value = 0
    return _AUTO_REFRESH_DEFAULT_INTERVAL if value <= 0 else max(_AUTO_REFRESH_MIN_INTERVAL, min(_AUTO_REFRESH_MAX_INTERVAL, value))


_align_journal = _album_align.align_journal_status


def _enabled(pid: str) -> bool:
    return bool(_store.patch_state(pid).get("enabled"))


def loader_needed(overrides: dict[str, bool] | None = None) -> bool:
    ov = overrides or {}
    cover = ov.get(COVER_ID, _enabled(COVER_ID)) and _setting_enabled(_store.CONFIG.get("inject_web_button", True))
    return bool(cover or ov.get(METADATA_ID, _enabled(METADATA_ID)))


def sync_web_loader(overrides: dict[str, bool] | None = None, *, dry_run: bool = False) -> ApplyResult:
    loader = _patch.get(LOADER_ID)
    if loader is None:
        return ApplyResult(ok=False, message="网页脚本同步失败：未找到音乐网页加载器")
    need, active = loader_needed(overrides), _enabled(LOADER_ID)
    try:
        if need:
            injected = bool(_patch.status_of(loader).details.get("is_injected"))
            if active and injected:
                return ApplyResult(ok=True)
            res = _patch.enable(loader, dry_run=dry_run)
        elif active:
            res = _patch.disable(loader, dry_run=dry_run)
        else:
            return ApplyResult(ok=True)
    except Exception as exc:
        _log.error(f"同步飞牛音乐网页脚本失败：{exc}", tag="music")
        return ApplyResult(ok=False, message=f"网页脚本同步失败：{exc}")
    if not res.ok:
        res.message = f"网页脚本同步失败：{res.message}"
    return res


def migrate_from_single_patch() -> None:
    if _store.STATE.get("music_split_migrated"):
        return
    if _store.patch_state(LOADER_ID).get("enabled"):
        _store.set_patch_state(COVER_ID, enabled=True, message="由「飞牛音乐增强」迁移")
        if _setting_enabled(_store.CONFIG.get("music_auto_fill_year", True)):
            _store.set_patch_state(METADATA_ID, enabled=True, message="由「飞牛音乐增强」迁移")
    _store.STATE.set("music_split_migrated", True)


class _MusicFeature(Patch):
    uses_web = False

    def _unavailable(self, ctx: PatchContext) -> PatchStatus | None:
        return None if _music_service()._find_music_db(ctx) else PatchStatus(available=False, message="未检测到飞牛音乐数据库（请先安装飞牛音乐）")

    def _sync(self, ctx: PatchContext, enabled: bool, result: ApplyResult) -> ApplyResult:
        if self.uses_web and (enabled or not ctx.dry_run):
            synced = sync_web_loader({self.meta.id: enabled}, dry_run=ctx.dry_run)
            result.actions.extend(synced.actions)
            result.warnings.extend(synced.warnings)
            if synced.message:
                result.actions.append(synced.message)
            if not synced.ok:
                result.ok, result.message = False, synced.message
        return result

    def _web_state(self, ctx: PatchContext) -> bool:
        return bool(_music_service()._web_injected(ctx)[1])


@register
class MusicArtistCover(_MusicFeature):
    meta = PatchMeta(id=COVER_ID, group="music", name="歌手封面", desc="导入目录里的 artist.* 或在线搜图，并支持导入独占专辑目录的 Cover.*/cover.*/folder.*（不区分大小写）。",
                     version="1.0.0", mode="inject", risk="low", needs_root=True, default_enabled=True)
    uses_web = True

    def check(self, ctx: PatchContext) -> PatchStatus:
        if missing := self._unavailable(ctx):
            return missing
        service = _music_service()
        if not service._find_cover_root(ctx):
            return PatchStatus(available=False, message="未找到飞牛音乐官方封面目录")
        enabled, web_on, injected = _enabled(self.meta.id), _setting_enabled(ctx.settings.get("inject_web_button", True)), self._web_state(ctx)
        stats = service.get_artist_stats(service._find_music_db(ctx), include_local=not ctx.background)
        web_missing = enabled and web_on and not injected
        return PatchStatus(
            available=True, enabled=enabled, healthy=None if not enabled else not web_missing,
            message=("网页换封面按钮未挂载，请关闭后重新开启" if web_missing else f"{stats.get('total', 0)} 位歌手 · {stats.get('has_cover', 0)} 位已有封面"),
            details={"stats": stats, "inject_web_button": web_on, "is_injected": injected},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        return self._sync(ctx, True, ApplyResult(ok=True, message="歌手封面已开启"))

    def revert(self, ctx: PatchContext) -> ApplyResult:
        return self._sync(ctx, False, ApplyResult(ok=True, message="歌手封面已关闭，已换好的封面保留"))

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path == "/scan-import-album-covers" and method == "POST":
            svc = _music_service()
            res = _album_cover.scan_and_import_album_covers(
                svc._find_music_db(), _music_write_lock,
                cover_root=_album_cover.resolve_album_cover_root(svc),
                force=bool((body or {}).get("force")),
            )
            out: dict[str, Any] = {"ok": bool(res.get("ok")), "data": res}
            if res.get("busy"):
                out["busy"] = True
            if res.get("error"):
                out["error"] = res["error"]
            return 200, out
        return None


@register
class MusicMetadataSync(_MusicFeature):
    meta = PatchMeta(id=METADATA_ID, group="music", name="曲目信息同步", desc="扫描后自动用歌曲内嵌的 YEAR / DATE 标签补齐空缺年份，也可手动检测差异。",
                     version="1.0.0", mode="inject", risk="low", needs_root=True, default_enabled=True)
    uses_web = True

    def check(self, ctx: PatchContext) -> PatchStatus:
        if missing := self._unavailable(ctx):
            return missing
        enabled, injected = _enabled(self.meta.id), self._web_state(ctx)
        return PatchStatus(
            available=True, enabled=enabled, healthy=None if not enabled else injected,
            message=("网页脚本未挂载，请关闭后重新开启" if enabled and not injected else
                     "扫描后自动补齐空缺年份" if enabled else "未开启 · 可手动检测与补齐"),
            details={"is_injected": injected},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        return self._sync(ctx, True, ApplyResult(ok=True, message="已开启扫描后自动补齐年份"))

    def revert(self, ctx: PatchContext) -> ApplyResult:
        return self._sync(ctx, False, ApplyResult(ok=True, message="已关闭扫描后自动补齐年份"))

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        svc = _music_service()
        if path == "/album-maintenance/plan" and method in ("GET", "POST"):
            inc = str((body or {}).get("include_backfill", "1")).lower() not in ("0", "false", "no")
            res = svc._run_heavy_scan(None, lambda: svc.plan_album_maintenance(include_backfill=inc))
            if res is None:
                return 200, {"ok": False, "busy": True, "error": "已有曲库扫描正在进行，请稍候再试"}
            return 200, {"ok": "error" not in res, "data": res, **({"error": res["error"]} if "error" in res else {})}
        if path == "/album-maintenance/apply" and method == "POST":
            b = body or {}
            token = str(b.get("token") or "").strip() or _admin_music_token()
            res = svc.apply_album_maintenance(
                token=token,
                merge_duplicates=b.get("merge_duplicates", True) not in (False, "false", "0", 0),
                clean_zombies=b.get("clean_zombies", True) not in (False, "false", "0", 0),
                backfill_dates=b.get("backfill_dates", False) in (True, "true", "1", 1),
            )
            return 200, {"ok": bool(res.get("ok")), "data": res, **({"error": res["error"]} if res.get("error") else {})}
        return None


@register
class MusicAutoRefresh(_MusicFeature):
    meta = PatchMeta(
        id=AUTO_REFRESH_ID, group="music", name="自动刷新元数据",
        desc="定时（默认每 5 分钟）检测音频和同名歌词的变化，稳定后自动刷新标签与歌词；首次开启只建立基线。",
        mode="service", risk="medium", needs_root=True, requires_bins=["ffprobe"], default_enabled=False,
        config_schema={AUTO_REFRESH_INTERVAL_KEY: {"type": "integer", "title": "检测间隔（秒，30 ~ 86400）", "default": _AUTO_REFRESH_DEFAULT_INTERVAL}},
    )

    def __init__(self):
        self._watcher = None
        self._watcher_lock = threading.Lock()

    @property
    def watcher(self) -> MusicFileWatcher:
        with self._watcher_lock:
            if self._watcher is None:
                self._watcher = MusicFileWatcher(_music_service(), _env.DATA_ROOT / "music-auto-refresh.json",
                                                 interval_provider=auto_refresh_interval, patch_id=self.meta.id,
                                                 write_lock=_music_write_lock)
            return self._watcher

    def _token(self) -> str:
        return _admin_music_token()

    def check(self, ctx: PatchContext) -> PatchStatus:
        if missing := self._unavailable(ctx):
            return missing
        enabled, status = _enabled(self.meta.id), self.watcher.status()
        result, error, ready = status.get("last_success") or {}, status.get("error") or "", (bool(self._token()) if enabled else True)
        msg = "未开启"
        if enabled:
            iv = auto_refresh_interval()
            iv_txt = f"{iv // 60} 分钟" if (iv >= 60 and iv % 60 == 0) else f"{iv} 秒"
            msg = "等待飞牛音乐管理员登录" if not ready else f"每 {iv_txt}检测 · {status.get('baseline_count', 0)} 首基线"
            if error:
                msg += "；" + str(error)
            if status.get("issues_count"):
                msg += f"；{status['issues_count']} 首需手动处理"
            if result.get("refreshed"):
                msg += f"；最近刷新 {result['refreshed']} 首"
            if status.get("missing_files"):
                msg += f"；跳过 {status['missing_files']} 首缺失文件"
        return PatchStatus(available=True, enabled=enabled, healthy=(ready and not error and status.get("running", False)) if enabled else None,
                           message=msg, details={"auto_refresh": status})

    def apply(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：建立文件基线，随后自动刷新新的变更")
        _store.set_patch_state(self.meta.id, stopping=False)
        return ApplyResult(ok=True, message="已开启文件变更自动刷新", warnings=[] if self._token() else ["等待飞牛音乐管理员登录"])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if not ctx.dry_run:
            _store.set_patch_state(self.meta.id, stopping=True)
            if not self.watcher.stop():
                return ApplyResult(ok=False, message="正在等待自动刷新任务结束，尚未完成停用，请稍后重试")
            _store.set_patch_state(self.meta.id, enabled=False, stopping=False)
        return ApplyResult(ok=True, message="已停止自动刷新；已刷新的内容保留，歌词备份保留")

    def on_start(self, ctx: PatchContext) -> None:
        self.reconcile_worker(ctx)

    def reconcile_worker(self, ctx: PatchContext) -> None:
        st = _store.patch_state(self.meta.id)
        if workers.is_host() and st.get("enabled") and not st.get("stopping"):
            self.watcher.start(self._token)
        else:
            self.watcher.signal_stop()

    def on_stop(self, ctx: PatchContext) -> None:
        self.watcher.stop()


@register
class MusicArtistAlign(_MusicFeature):
    _NOOP_MESSAGE = "没有需要净化的合唱曲目、客串歌手或待归并合体歌手，歌手列表保持不变"
    _SETTLE_SECONDS = 10.0
    _MIN_RUN_GAP = 15.0
    meta = PatchMeta(id=ALIGN_ID, group="music", name="歌手列表净化",
                     desc="合唱曲目归入专辑艺术家，移除无独立专辑的客串歌手（可选同时归并合体专辑艺术家），新入库自动持续保持净化；关闭即还原。",
                     version="1.1.0", mode="inject", risk="medium", needs_root=True, default_enabled=False)

    def __init__(self):
        self._bg_lock = threading.Lock()
        self._bg_running = False
        self._stop_ev = threading.Event()
        self._last_stamp: tuple = ()
        self._dirty_since = 0.0
        self._last_run = 0.0

    def check(self, ctx: PatchContext) -> PatchStatus:
        if missing := self._unavailable(ctx):
            return missing
        service = _music_service()
        db_path = service._find_music_db(ctx)
        stats = service.get_album_artist_stats(db_path)
        try:
            aligned, legacy = _align_journal(db_path)
        except sqlite3.Error as exc:
            return PatchStatus(available=True, enabled=_enabled(self.meta.id), healthy=False, message=f"无法读取歌手净化记录：{exc}")
        enabled = bool(aligned or _enabled(self.meta.id))
        fold_on = bool(stats.get("fold_combo_enabled"))
        album, guests, pending_tracks, combos = (
            stats.get("album_artists_count", 0), stats.get("guest_artists_count", 0),
            stats.get("pending_tracks_count", 0), stats.get("combo_artists_count", 0),
        )
        pending_combos = combos if fold_on else 0
        if enabled:
            if guests or pending_tracks or pending_combos:
                parts = ([f"{pending_combos} 位合体待归并"] if pending_combos else [])
                if guests:
                    parts.append(f"{guests} 位客串待净化")
                elif pending_tracks:
                    parts.append(f"{pending_tracks} 首待对齐")
                msg = f"{album} 位专辑艺术家 · {'、'.join(parts)}"
            else:
                msg = f"{album} 位专辑艺术家 · 已净化"
        else:
            extra = ([f"{guests} 位客串待净化"] if guests else []) + ([f"{combos} 位合体可归并"] if combos else [])
            msg = f"{album} 位专辑艺术家" + (f" · {'、'.join(extra)}" if extra else "")
        if legacy and not aligned:
            msg += "；存在旧版快照"
        return PatchStatus(available=True, enabled=enabled, healthy=True if enabled else None, message=msg,
                           details={"align": {**stats, "has_journal": aligned, "legacy_snapshot": legacy}})

    def _bg_can_write(self) -> bool:
        st = _store.patch_state(self.meta.id)
        return not self._stop_ev.is_set() and workers.is_host() and bool(st.get("enabled")) and not st.get("stopping")

    def apply(self, ctx: PatchContext) -> ApplyResult:
        fold_on = _music_service().fold_combo_enabled()
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将把合唱曲目" + ("及合体专辑艺术家" if fold_on else "") + "归入专辑艺术家并持续保持净化")
        _store.set_patch_state(self.meta.id, stopping=False)
        self._stop_ev.clear()
        res: dict[str, Any] = _music_service().align_album_artists(fold_combo=fold_on)
        if not res.get("ok"):
            return ApplyResult(ok=False, message=str(res.get("error") or "净化未完成"))
        with self._bg_lock:
            self._last_stamp = _music_service()._db_stamp(_music_service()._find_music_db(ctx))
            self._dirty_since = 0.0
            self._last_run = time.monotonic()
        a, r, f, total_now = (
            res.get("aligned_tracks_count", 0), res.get("removed_artists_count", 0),
            res.get("folded_albums_count", 0), res.get("total_artists_now", 0),
        )
        if not a and not r and not f:
            return ApplyResult(ok=True, message=f"已开启歌手列表净化，当前 {total_now} 位专辑艺术家无需调整，后续新入库将自动保持净化")
        fold_txt = f"归并 {f} 张合体歌手专辑，" if f else ""
        return ApplyResult(ok=True, message=f"已{fold_txt}对齐 {a} 首合唱曲目，清理 {r} 位{'客串/合体' if f else '客串'}歌手，当前 {total_now} 位专辑艺术家")

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将按逐行记录还原歌手关联")
        _store.set_patch_state(self.meta.id, stopping=True)
        self._stop_ev.set()
        try:
            db_path = _music_service()._find_music_db(ctx)
            has_journal, has_legacy = _align_journal(db_path)
            if not has_journal and not (has_legacy and not ctx.force):
                _store.set_patch_state(self.meta.id, enabled=False, stopping=False)
                return ApplyResult(ok=True, message="已关闭歌手列表净化")
            res: dict[str, Any] = _music_service().revert_album_artists(force=bool(ctx.force))
        except sqlite3.Error as exc:
            _store.set_patch_state(self.meta.id, stopping=False)
            return ApplyResult(ok=False, message=f"歌手净化记录还原失败：{exc}")
        if res.get("ok") is False:
            _store.set_patch_state(self.meta.id, stopping=False)
            pending = res.get("pending_count")
            reasons = "；".join(dict.fromkeys(str(item.get("reason") or "") for item in (res.get("skipped") or [])[:3] if item.get("reason")))
            base = str(res.get("error") or res.get("message") or (f"{pending} 项仍待处理" if pending else "还原未完成，请检查冲突条目"))
            return ApplyResult(ok=False, message=f"{base}（{reasons}）" if reasons and reasons not in base else base)
        _store.set_patch_state(self.meta.id, enabled=False, stopping=False)
        return ApplyResult(ok=True, message=str(res.get("message") or "已还原净化前的歌手关联"))

    def on_start(self, ctx: PatchContext) -> None:
        self._stop_ev.clear()
        self.reconcile_worker(ctx)

    def on_stop(self, ctx: PatchContext) -> None:
        self._stop_ev.set()

    def _run_background_align(self) -> None:
        try:
            if not self._bg_can_write():
                return
            svc = _music_service()
            db_path, fold_on = svc._find_music_db(), svc.fold_combo_enabled()
            if not db_path or not _album_align.needs_align(db_path, fold_combo=fold_on):
                return
            res = svc.align_album_artists(can_write=self._bg_can_write, fold_combo=fold_on)
            a, r, f = res.get("aligned_tracks_count", 0), res.get("removed_artists_count", 0), res.get("folded_albums_count", 0)
            if res.get("ok") and (a or r or f):
                fold_txt = f"归并 {f} 张专辑、" if f else ""
                _log.info(f"检测到曲库变更，自动增量{fold_txt}净化 {a} 首曲目、清理 {r} 位{'客串/合体' if f else '客串'}歌手", tag="music")
        except Exception as exc:
            _log.warn(f"后台自动净化歌手列表失败：{exc}", tag="music")
        finally:
            with self._bg_lock:
                self._bg_running = False
                self._last_run = time.monotonic()
                if db := _music_service()._find_music_db():
                    self._last_stamp = _music_service()._db_stamp(db)
                self._dirty_since = 0.0

    def reconcile_worker(self, ctx: PatchContext) -> None:
        st = _store.patch_state(self.meta.id)
        if not workers.is_host() or not st.get("enabled") or st.get("stopping"):
            self._stop_ev.set()
            return
        self._stop_ev.clear()
        svc = _music_service()
        db_path = svc._find_music_db(ctx)
        if not db_path:
            return
        stamp, now, fold_on = svc._db_stamp(db_path), time.monotonic(), svc.fold_combo_enabled()
        with self._bg_lock:
            if self._bg_running:
                return
            if not self._last_stamp:
                self._last_stamp = stamp
                if _album_align.needs_align(db_path, fold_combo=fold_on):
                    self._dirty_since = now - self._SETTLE_SECONDS
                else:
                    return
            elif stamp != self._last_stamp:
                self._last_stamp = stamp
                self._dirty_since = now
                return
            if not self._dirty_since or now - self._dirty_since < self._SETTLE_SECONDS or now - self._last_run < self._MIN_RUN_GAP:
                return
            self._bg_running = True
            self._dirty_since = 0.0
        threading.Thread(target=self._run_background_align, daemon=True, name="fntools-music-align").start()

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path == "/combo-preview" and method in ("GET", "POST"):
            svc = _music_service()
            stats = svc.get_album_artist_stats()
            items = stats.get("combo_artists") or []
            return 200, {"ok": True, "enabled": svc.fold_combo_enabled(), "patch_enabled": _enabled(self.meta.id),
                         "total": len(items), "items": items}
        if path == "/align-now" and method == "POST":
            res = _music_service().align_album_artists()
            if not res.get("ok"):
                return 200, {"ok": False, "error": str(res.get("error") or "增量净化未完成"), "data": res}
            with self._bg_lock:
                self._last_run = time.monotonic()
                if db := _music_service()._find_music_db():
                    self._last_stamp = _music_service()._db_stamp(db)
                self._dirty_since = 0.0
            a, r, f, total = (
                res.get("aligned_tracks_count", 0), res.get("removed_artists_count", 0),
                res.get("folded_albums_count", 0), res.get("total_artists_now", 0),
            )
            fold_txt = f"归并 {f} 张合体歌手专辑，" if f else ""
            msg = (f"增量净化完成：{fold_txt}对齐 {a} 首曲目，清理 {r} 位{'客串/合体' if f else '客串'}歌手，当前 {total} 位专辑艺术家"
                   if (a or r or f) else f"歌手列表已是最新净化状态（{total} 位专辑艺术家）")
            return 200, {"ok": True, "message": msg, "data": res}
        return None
