"""飞牛音乐：年度听歌总结（只读增量采集播放记录 + 沉浸式多风格年度报告）。"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from core import env as _env, log as _log, patch as _patch, store as _store, workers
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._music.year_review_report import build_year_review_report, discover_cover_base_roots, read_music_cover
from patches._music.year_review_store import YearReviewEventStore

YEAR_REVIEW_ID = "music-year-review"
_MIN_POLL_GAP = 25.0


def _music_loader() -> Any:
    return _patch.get("music-artist-enhancer")


def _find_music_db(ctx: PatchContext | None = None) -> Path | None:
    loader = _music_loader()
    return loader._find_music_db(ctx) if loader is not None else None


def _db_stamp(db_path: Path | None) -> tuple:
    loader = _music_loader()
    if loader is not None and hasattr(loader, "_db_stamp"):
        return loader._db_stamp(db_path)
    if not db_path:
        return ()
    out = []
    for p in (db_path, Path(f"{db_path}-wal")):
        try:
            st = p.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((0, 0))
    return tuple(out)


@register
class MusicYearReview(Patch):
    meta = PatchMeta(
        id=YEAR_REVIEW_ID, group="music", name="年度听歌总结",
        desc="只读监听播放记录增量并沉淀本地听歌日历，生成多风格 8 幕沉浸年度总结与 9:16 分享海报；不改动飞牛音乐数据库。",
        version="1.0.0", mode="service", risk="low", needs_root=True, default_enabled=True,
    )

    def __init__(self):
        self._lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._running = False
        self._stop_ev = threading.Event()
        self._last_stamp: tuple = ()
        self._last_poll: float | None = None
        self._store_instance: YearReviewEventStore | None = None

    @property
    def event_store(self) -> YearReviewEventStore:
        with self._store_lock:
            target = _env.DATA_ROOT / "music-year-review.db"
            if self._store_instance is None or self._store_instance.store_path != target:
                self._store_instance = YearReviewEventStore(target)
            return self._store_instance

    def _enabled(self) -> bool:
        return bool(_store.patch_state(self.meta.id).get("enabled"))

    def check(self, ctx: PatchContext) -> PatchStatus:
        db_path = _find_music_db(ctx)
        if not db_path:
            return PatchStatus(available=False, message="未检测到飞牛音乐数据库（请先安装飞牛音乐）")
        enabled = self._enabled()
        st = self.event_store.summary()
        if not enabled:
            msg = "未开启后台采集；随时可打开年度总结（支持示例预览与原生累计）"
        elif st["total_plays"] > 0:
            msg = f"后台只读采集中 · 已记录 {st['total_plays']} 次播放 / {st['active_days']} 天"
        else:
            msg = "后台只读采集中 · 已建立基线，等待新的听歌记录（随时可预览示例）"
        return PatchStatus(available=True, enabled=enabled, healthy=True if enabled else None, message=msg, details={"year_review": st})

    def apply(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将只读建立播放记录基线并开启后台增量采集")
        _store.set_patch_state(self.meta.id, stopping=False)
        self._stop_ev.clear()
        db_path = _find_music_db(ctx)
        if db_path:
            try:
                res = self.event_store.collect_once(db_path)
                with self._lock:
                    self._last_stamp = _db_stamp(db_path)
                    self._last_poll = time.monotonic()
                if res.get("baseline_init"):
                    return ApplyResult(ok=True, message="已开启年度听歌统计并建立播放基线（全程只读，不修改音乐数据库）")
            except Exception as exc:
                _log.warn(f"建立年度听歌基线失败：{exc}", tag="music")
                return ApplyResult(ok=True, message="已开启年度听歌统计，稍后将自动重试采集", warnings=[str(exc)])
        return ApplyResult(ok=True, message="已开启年度听歌统计")

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将停止后台播放增量采集，已记录的本地听歌数据保留")
        _store.set_patch_state(self.meta.id, stopping=True)
        self._stop_ev.set()
        _store.set_patch_state(self.meta.id, enabled=False, stopping=False)
        return ApplyResult(ok=True, message="已停止后台播放采集，本地已记录的年度统计数据保留")

    def on_start(self, ctx: PatchContext) -> None:
        self._stop_ev.clear()
        self.reconcile_worker(ctx)

    def on_stop(self, ctx: PatchContext) -> None:
        self._stop_ev.set()

    def _bg_collect(self, db_path: Path) -> None:
        try:
            if self._stop_ev.is_set() or not self._enabled():
                return
            res = self.event_store.collect_once(db_path)
            if res.get("added_plays"):
                _log.info(f"年度听歌采集：新增 {res['added_plays']} 次播放记录", tag="music")
        except Exception as exc:
            _log.warn(f"年度听歌后台采集异常：{exc}", tag="music")
        finally:
            with self._lock:
                self._running = False
                self._last_poll = time.monotonic()
                self._last_stamp = _db_stamp(db_path)

    def reconcile_worker(self, ctx: PatchContext) -> None:
        st = _store.patch_state(self.meta.id)
        if not workers.is_host() or not st.get("enabled") or st.get("stopping"):
            self._stop_ev.set()
            return
        self._stop_ev.clear()
        db_path = _find_music_db(ctx)
        if not db_path:
            return
        stamp, now = _db_stamp(db_path), time.monotonic()
        with self._lock:
            if self._running or (self._last_poll is not None and now - self._last_poll < _MIN_POLL_GAP):
                return
            same_stamp = bool(self._last_stamp and stamp == self._last_stamp)
        if same_stamp and self.event_store.summary().get("initialized"):
            with self._lock:
                if self._last_stamp == stamp and not self._running:
                    self._last_poll = max(self._last_poll, now) if self._last_poll is not None else now
            return
        with self._lock:
            cur_now = time.monotonic()
            if self._running or (self._last_poll is not None and cur_now - self._last_poll < _MIN_POLL_GAP):
                return
            self._running = True
        try:
            threading.Thread(target=self._bg_collect, args=(db_path,), daemon=True, name="fntools-music-year-review").start()
        except Exception:
            with self._lock:
                self._running = False
            raise

    def cover_bytes(self, kind: str, guid: str) -> tuple[bytes, str] | None:
        return read_music_cover(discover_cover_base_roots(), kind, guid)

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path == "/report" and method == "GET":
            b = body or {}
            try:
                year = int(b.get("year")) if b.get("year") else None
            except (TypeError, ValueError):
                year = None
            try:
                uid = int(b.get("user_id")) if b.get("user_id") else None
            except (TypeError, ValueError):
                uid = None
            scope = str(b.get("scope") or "year")
            force_sample = str(b.get("sample") or "").lower() in ("1", "true", "yes")
            data = build_year_review_report(_find_music_db(), self.event_store, year=year, scope=scope, user_id=uid, force_sample=force_sample)
            return 200, data
        if path == "/collect-now" and method == "POST":
            db_path = _find_music_db()
            if not db_path:
                return 200, {"ok": False, "error": "未检测到飞牛音乐数据库"}
            res = self.event_store.collect_once(db_path)
            with self._lock:
                self._last_stamp = _db_stamp(db_path)
                self._last_poll = time.monotonic()
            msg = ("已初始化播放基线" if res.get("baseline_init")
                   else f"采集完成：新增 {res.get('added_plays', 0)} 次播放" if res.get("added_plays")
                   else "当前暂无新的播放记录")
            return 200, {**res, "message": msg, "summary": self.event_store.summary()}
        if path == "/reset" and method == "POST":
            self.event_store.reset()
            with self._lock:
                self._last_stamp = ()
            _log.audit("music.year_review.reset", patch=self.meta.id, detail="清空本地年度听歌统计库")
            return 200, {"ok": True, "message": "已清空本地年度听歌统计数据（不影响飞牛音乐原库）"}
        return None
