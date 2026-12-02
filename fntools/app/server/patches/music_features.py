"""飞牛音乐的三个独立功能：歌手封面 / 曲目信息同步 / 歌手列表净化。

三者共用 MusicArtistEnhancer 的数据库、封面库与元数据能力（接口地址不变），
各自拥有开关与状态：

* 歌手封面、曲目信息同步需要飞牛音乐网页里的脚本（相机按钮、扫描后补年份）。
  网页入口文件只由内部补丁 music-artist-enhancer 写入；这两个功能启停时调用
  sync_web_loader() 决定它是否挂载 —— 任一需要就挂，都不需要就卸，
  不会出现两个补丁写同一文件、回滚互相覆盖的问题。
* 歌手列表净化直接改 music.db：开关打开即执行净化，关闭即按逐行记录还原；
  状态以数据库中是否存在净化记录为准。
"""

from __future__ import annotations

from contextlib import closing
import sqlite3
import threading
import re
from pathlib import Path
from typing import Any

from core import log as _log
from core import patch as _patch
from core import store as _store
from core import workers
from core import env as _env
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._music import album_align as _album_align
from patches._music import common as _music_common

from .music_artist_enhancer import MusicArtistEnhancer, _setting_enabled
from .music_auto_refresh import DEFAULT_INTERVAL as _AUTO_REFRESH_DEFAULT_INTERVAL, MusicFileWatcher

LOADER_ID = "music-artist-enhancer"
COVER_ID = "music-artist-cover"
METADATA_ID = "music-metadata-sync"
ALIGN_ID = "music-artist-align"
AUTO_REFRESH_ID = "music-auto-refresh"

#: 自动刷新检测间隔的配置键（秒），通过补丁 config_schema 声明
AUTO_REFRESH_INTERVAL_KEY = "music_auto_refresh_interval"
_AUTO_REFRESH_MIN_INTERVAL = 30
_AUTO_REFRESH_MAX_INTERVAL = 24 * 3600


def _music_service() -> MusicArtistEnhancer:
    service = _patch.get(LOADER_ID)
    if not isinstance(service, MusicArtistEnhancer):
        raise RuntimeError("未找到已注册的音乐网页加载器")
    return service


def auto_refresh_interval() -> int:
    """读取检测间隔：缺省 / 非法值回到默认 300 秒，并限制在 30 秒 ~ 24 小时。"""
    try:
        value = int(float(_store.CONFIG.get(AUTO_REFRESH_INTERVAL_KEY) or 0))
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        return _AUTO_REFRESH_DEFAULT_INTERVAL
    return max(_AUTO_REFRESH_MIN_INTERVAL, min(_AUTO_REFRESH_MAX_INTERVAL, value))


def _align_journal(db_path: Path | None) -> tuple[bool, bool]:
    """(是否有可还原的逐行净化记录, 是否残留旧版全表快照)。"""
    return _album_align.align_journal_status(db_path)


def _enabled(pid: str) -> bool:
    return bool(_store.patch_state(pid).get("enabled"))


def loader_needed(overrides: dict[str, bool] | None = None) -> bool:
    """网页脚本是否需要挂载：开启了带网页按钮的歌手封面，或开启了曲目信息同步。"""
    overrides = overrides or {}
    cover = overrides.get(COVER_ID, _enabled(COVER_ID)) and _setting_enabled(
        _store.CONFIG.get("inject_web_button", True))
    metadata = overrides.get(METADATA_ID, _enabled(METADATA_ID))
    return bool(cover or metadata)


def sync_web_loader(overrides: dict[str, bool] | None = None, *, dry_run: bool = False) -> ApplyResult:
    """按当前开关挂载或移除网页脚本，并向调用功能传播依赖失败。"""
    loader = _patch.get(LOADER_ID)
    if loader is None:
        return ApplyResult(ok=False, message="网页脚本同步失败：未找到音乐网页加载器")
    need = loader_needed(overrides)
    active = _enabled(LOADER_ID)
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
    """0.3.51 起音乐功能拆成三个补丁：把旧的「飞牛音乐增强」开关迁移过来（只做一次）。"""
    if _store.STATE.get("music_split_migrated"):
        return
    old = _store.patch_state(LOADER_ID)
    if old.get("enabled"):
        _store.set_patch_state(COVER_ID, enabled=True, message="由「飞牛音乐增强」迁移")
        if _setting_enabled(_store.CONFIG.get("music_auto_fill_year", True)):
            _store.set_patch_state(METADATA_ID, enabled=True, message="由「飞牛音乐增强」迁移")
    _store.STATE.set("music_split_migrated", True)


class _MusicFeature(Patch):
    """音乐功能的公共部分：环境探测与网页脚本联动。"""

    uses_web = False

    def _unavailable(self, ctx: PatchContext) -> PatchStatus | None:
        if not _music_service()._find_music_db(ctx):
            return PatchStatus(available=False, message="未检测到飞牛音乐数据库（请先安装飞牛音乐）")
        return None

    def _sync(self, ctx: PatchContext, enabled: bool, result: ApplyResult) -> ApplyResult:
        if self.uses_web and (enabled or not ctx.dry_run):
            synced = sync_web_loader({self.meta.id: enabled}, dry_run=ctx.dry_run)
            result.actions.extend(synced.actions)
            result.warnings.extend(synced.warnings)
            if synced.message:
                result.actions.append(synced.message)
            if not synced.ok:
                result.ok = False
                result.message = synced.message
        return result

    def _web_state(self, ctx: PatchContext) -> bool:
        return bool(_music_service()._web_injected(ctx)[1])


@register
class MusicArtistCover(_MusicFeature):
    meta = PatchMeta(
        id=COVER_ID,
        group="music",
        name="歌手封面",
        desc="导入目录里的 artist.jpg 或在线搜图，为歌手换封面。",
        version="1.0.0",
        mode="inject",
        risk="low",
        needs_root=True,
        default_enabled=True,
    )
    uses_web = True

    def check(self, ctx: PatchContext) -> PatchStatus:
        missing = self._unavailable(ctx)
        if missing:
            return missing
        service = _music_service()
        if not service._find_cover_root(ctx):
            return PatchStatus(available=False, message="未找到飞牛音乐官方封面目录")
        enabled = _enabled(self.meta.id)
        web_on = _setting_enabled(ctx.settings.get("inject_web_button", True))
        injected = self._web_state(ctx)
        stats = service.get_artist_stats(service._find_music_db(ctx))
        web_missing = enabled and web_on and not injected
        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=None if not enabled else not web_missing,
            message=("网页换封面按钮未挂载，可能被飞牛音乐升级覆盖，请关闭后重新开启" if web_missing
                     else f"{stats.get('total', 0)} 位歌手，{stats.get('has_cover', 0)} 位已有封面"),
            details={"stats": stats, "inject_web_button": web_on, "is_injected": injected},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        return self._sync(ctx, True, ApplyResult(ok=True, message="歌手封面已开启"))

    def revert(self, ctx: PatchContext) -> ApplyResult:
        return self._sync(ctx, False, ApplyResult(ok=True, message="歌手封面已关闭，已换好的封面保留"))


@register
class MusicMetadataSync(_MusicFeature):
    meta = PatchMeta(
        id=METADATA_ID,
        group="music",
        name="曲目信息同步",
        desc="扫描后自动用歌曲内嵌的 YEAR / DATE 标签补齐空缺年份，也可手动检测差异。",
        version="1.0.0",
        mode="inject",
        risk="low",
        needs_root=True,
        default_enabled=True,
    )
    uses_web = True

    def check(self, ctx: PatchContext) -> PatchStatus:
        missing = self._unavailable(ctx)
        if missing:
            return missing
        enabled = _enabled(self.meta.id)
        injected = self._web_state(ctx)
        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=None if not enabled else injected,
            message=("网页脚本未挂载，扫描后无法自动补年份，请关闭后重新开启" if enabled and not injected
                     else "扫描后自动补齐空缺年份" if enabled else "扫描后不自动补年份，可手动检测与补齐"),
            details={"is_injected": injected},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        return self._sync(ctx, True, ApplyResult(ok=True, message="已开启扫描后自动补齐年份"))

    def revert(self, ctx: PatchContext) -> ApplyResult:
        return self._sync(ctx, False, ApplyResult(ok=True, message="已关闭扫描后自动补齐年份"))


@register
class MusicAutoRefresh(_MusicFeature):
    meta = PatchMeta(
        id=AUTO_REFRESH_ID, group="music", name="自动刷新元数据",
        desc="定时（默认每 5 分钟）检测音频和同名歌词的变化，稳定后自动刷新标签与歌词；首次开启只建立基线。",
        mode="service", risk="medium", needs_root=True, requires_bins=["ffprobe"],
        default_enabled=False,
        config_schema={
            AUTO_REFRESH_INTERVAL_KEY: {"type": "integer", "title": "检测间隔（秒，30 ~ 86400）",
                                        "default": _AUTO_REFRESH_DEFAULT_INTERVAL},
        },
    )

    def __init__(self):
        self._watcher = None
        self._watcher_lock = threading.Lock()

    @property
    def watcher(self) -> MusicFileWatcher:
        with self._watcher_lock:
            if self._watcher is None:
                self._watcher = MusicFileWatcher(
                    _music_service(), _env.DATA_ROOT / "music-auto-refresh.json",
                    interval_provider=auto_refresh_interval, patch_id=self.meta.id,
                )
            return self._watcher

    def _token(self) -> str:
        """仅复用音乐已有的本地管理员会话，不创建、复制或记录凭据。"""
        db = _music_service()._find_music_db()
        if not db:
            return ""
        try:
            with closing(_music_common.connect_ro(db, timeout=5.0)) as conn:
                rows = conn.execute(
                    "SELECT ut.token FROM user_token ut JOIN user u ON u.id=ut.user_id "
                    "WHERE u.role='admin' AND u.status='active' "
                    "AND julianday(ut.expired_at)>julianday('now') "
                    "ORDER BY ut.updated_at DESC, ut.id DESC LIMIT 5").fetchall()
            return next((token for (token,) in rows if isinstance(token, str) and
                         re.fullmatch(r"[A-Za-z0-9._~-]{16,512}", token)), "")
        except sqlite3.Error:
            return ""

    def check(self, ctx: PatchContext) -> PatchStatus:
        missing = self._unavailable(ctx)
        if missing:
            return missing
        enabled = _enabled(self.meta.id)
        status = self.watcher.status()
        result = status.get("last_success") or {}
        error = status.get("error") or ""
        ready = bool(self._token()) if enabled else True
        message = "未开启；开启后自动处理新的文件变更"
        if enabled:
            message = ("等待飞牛音乐管理员登录，会话可用后继续" if not ready else
                       f"每 {auto_refresh_interval()} 秒检测；已建立 {status.get('baseline_count', 0)} 首基线")
            if error:
                message += "；" + str(error)
            if status.get("issues_count"):
                message += f"；{status['issues_count']} 首已刷新但歌词/名称需手动处理"
            if result.get("refreshed"):
                message += f"；最近刷新 {result['refreshed']} 首 / {result.get('lyrics_updated', 0)} 份歌词"
            if status.get("missing_files"):
                message += f"；{status['missing_files']} 首文件缺失已跳过"
        return PatchStatus(available=True, enabled=enabled,
                           healthy=(ready and not error and status.get("running", False)) if enabled else None,
                           message=message, details={"auto_refresh": status})

    def apply(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：建立文件基线，随后自动刷新新的变更")
        # 由常驻线程按新代次重建基线，避免把停用期间的编辑当成自动刷新授权。
        return ApplyResult(ok=True, message="已开启文件变更自动刷新",
                           warnings=[] if self._token() else ["等待飞牛音乐管理员登录"])

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if not ctx.dry_run:
            _store.set_patch_state(self.meta.id, enabled=False)
            self.watcher.stop()
        return ApplyResult(ok=True, message="已停止自动刷新；已刷新的内容保留，歌词备份保留")

    def on_start(self, ctx: PatchContext) -> None:
        self.reconcile_worker(ctx)

    def reconcile_worker(self, ctx: PatchContext) -> None:
        if workers.is_host() and _enabled(self.meta.id):
            self.watcher.start(self._token)
        else:
            self.watcher.signal_stop()

    def on_stop(self, ctx: PatchContext) -> None:
        self.watcher.stop()


@register
class MusicArtistAlign(_MusicFeature):
    _NOOP_MESSAGE = "没有需要净化的合唱曲目或客串歌手，歌手列表保持不变"
    meta = PatchMeta(
        id=ALIGN_ID,
        group="music",
        name="歌手列表净化",
        desc="合唱曲目归入专辑艺术家，移除无独立专辑的客串歌手；关闭即还原。",
        version="1.0.0",
        mode="inject",
        risk="medium",
        needs_root=True,
        default_enabled=False,
    )

    def check(self, ctx: PatchContext) -> PatchStatus:
        missing = self._unavailable(ctx)
        if missing:
            return missing
        service = _music_service()
        db_path = service._find_music_db(ctx)
        stats = service.get_album_artist_stats(db_path)
        try:
            aligned, legacy = _align_journal(db_path)
        except sqlite3.Error as exc:
            return PatchStatus(available=True, enabled=_enabled(self.meta.id),
                               healthy=False, message=f"无法读取歌手净化记录：{exc}")
        if not aligned:
            st = _store.patch_state(self.meta.id)
            if st.get("enabled") and st.get("message") == self._NOOP_MESSAGE:
                _store.set_patch_state(self.meta.id, enabled=False, degraded=False, degraded_reason="")
        album, guests = stats.get("album_artists_count", 0), stats.get("guest_artists_count", 0)
        message = (f"已净化：{album} 位专辑艺术家，关闭开关即可还原" if aligned
                   else f"{album} 位专辑艺术家，{guests} 位客串歌手")
        if legacy and not aligned:
            message += "；存在旧版全表快照（无法自动还原，已保留）"
        return PatchStatus(
            available=True,
            enabled=aligned,
            healthy=True if aligned else None,
            message=message,
            details={"align": {**stats, "has_journal": aligned, "legacy_snapshot": legacy}},
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将把合唱曲目归入专辑艺术家")
        if _align_journal(_music_service()._find_music_db(ctx))[0]:
            return ApplyResult(ok=True, message="歌手列表已处于净化状态")
        res: dict[str, Any] = _music_service().align_album_artists()
        if not res.get("ok"):
            return ApplyResult(ok=False, message=str(res.get("error") or "净化未完成"))
        if not res.get("aligned_tracks_count") and not res.get("removed_artists_count"):
            # 没有任何改动时不会留下净化记录，开关会保持关闭 —— 明确告诉用户原因
            return ApplyResult(ok=True, message=self._NOOP_MESSAGE)
        return ApplyResult(
            ok=True,
            message=(f"已对齐 {res.get('aligned_tracks_count', 0)} 首合唱曲目，清理 "
                     f"{res.get('removed_artists_count', 0)} 位客串歌手，当前 "
                     f"{res.get('total_artists_now', 0)} 位专辑艺术家"))

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="预演：将按逐行记录还原歌手关联")
        try:
            aligned, _ = _align_journal(_music_service()._find_music_db(ctx))
            if not aligned:
                return ApplyResult(ok=True, message="没有待还原的净化记录")
            res: dict[str, Any] = _music_service().revert_album_artists()
        except sqlite3.Error as exc:
            return ApplyResult(ok=False, message=f"歌手净化记录还原失败：{exc}")
        if res.get("ok") is False:
            pending = res.get("pending_count")
            return ApplyResult(ok=False, message=str(
                res.get("error") or res.get("message") or
                (f"{pending} 项仍待处理" if pending else "还原未完成，请检查冲突条目")))
        return ApplyResult(ok=True, message="已还原净化前的歌手关联")
