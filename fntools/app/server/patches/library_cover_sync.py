"""补丁：Emby 媒体库封面 → 飞牛影视媒体库封面。"""
from __future__ import annotations

import hashlib
import threading
import time
from collections import defaultdict
from typing import Any

from clients import image_format
from clients.emby import EmbyClient, shrink_to_limit
from clients.media import MEDIA_UPLOAD_MAX_BYTES, MediaApiError, MediaClient, is_loopback_base
from core import log as _log
from core import store as _store
from core import workers
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register
from patches._media_sync import helpers as _sync_helpers
from patches._media_sync.matcher import target_conflicts

MAX_COVER_BYTES = 10 * 1024 * 1024
COVER_WIDTH = 1920
MANUAL_LOCK_TIMEOUT = 5


class LibraryCoverSync(Patch):
    meta = PatchMeta(
        group="media", id="library-cover-sync", name="媒体库封面同步到飞牛影视",
        desc="把 Emby 媒体库封面按库名同步为飞牛影视的自定义封面，Emby 封面更新后自动同步。",
        version="0.2.0", mode="service", file_recovery_required=False, risk="low", needs_root=False,
        config_schema={
            "emby_url": {"type": "string", "title": "Emby 地址"},
            "emby_token": {"type": "string", "title": "Emby API Key", "secret": True},
            "library_cover_interval": {"type": "integer", "title": "检查间隔（秒，0=关闭）", "default": 600},
            "media_base": {"type": "string", "title": "飞牛影视地址", "default": "http://127.0.0.1:5666"},
            "media_token": {"type": "string", "title": "飞牛影视 Token", "secret": True},
        },
        docs="停用只停止同步，已设置的封面保留；「还原默认封面」可恢复飞牛自动拼图。",
    )

    def __init__(self):
        self._thread: threading.Thread | None = None
        self._stop_flag: threading.Event | None = None
        self._worker_lock = threading.RLock()
        self._stopping = False
        self._sync_lock = threading.RLock()

    def _cfg(self, ctx: PatchContext | None = None) -> dict:
        return _sync_helpers.merge_config(ctx)

    def _emby(self, cfg: dict) -> EmbyClient:
        return _sync_helpers.build_emby_client(cfg, timeout=60)

    def _media(self, cfg: dict, *, wait_discovery: bool = False, persist_token: bool = True) -> MediaClient:
        return _sync_helpers.build_media_client(cfg, discover=True, wait_discovery=wait_discovery, persist_token=persist_token)

    def build_plan(self, cfg: dict, media: MediaClient, emby: EmbyClient) -> dict:
        covers: dict[str, dict[str, dict]] = defaultdict(dict)
        for cover in emby.library_covers():
            covers[cover["name"]][cover["id"]] = cover
        libraries = media.mdb_libraries()
        conflicts = target_conflicts((lib["guid"], sid) for lib in libraries for sid in covers.get(lib["title"], {}))
        synced = _store.patch_state(self.meta.id).get("synced") or {}
        items, matched = [], set()
        for lib in libraries:
            sources = covers.get(lib["title"], {})
            cover = next(iter(sources.values()), None)
            item: dict[str, Any] = {"guid": lib["guid"], "title": lib["title"], "emby_id": "", "tag": ""}
            if sources:
                matched.add(lib["title"])
            if lib["guid"] in conflicts:
                item.update(action="skip", reason=conflicts[lib["guid"]], conflict=True)
            elif cover is None:
                item.update(action="skip", reason="Emby 中没有同名媒体库")
            elif not cover["tag"]:
                item.update(emby_id=cover["id"], action="skip", reason="Emby 该库没有封面")
            else:
                same = (synced.get(lib["guid"]) or {}).get("tag") == cover["tag"]
                item.update(emby_id=cover["id"], tag=cover["tag"], action="unchanged" if same else "upload",
                            reason="封面标记与上次同步一致" if same else "将下载 Emby 封面并设为自定义封面")
            items.append(item)
        return {"items": items, "unmatched_emby": sorted(n for n in covers if n not in matched)}

    def sync_once(self, *, force: bool = False, stop: threading.Event | None = None) -> dict:
        with self._sync_lock:
            if not workers.active(self.meta.id, stop):
                return {"ok": False, "message": "同步已取消", "synced": [], "errors": []}
            cfg = self._cfg()
            media = self._media(cfg) if stop is None else self._media(cfg, wait_discovery=True, persist_token=False)
            old_tok = str(cfg.get("media_token") or "").strip()
            if stop is not None and media.token and media.token != old_tok:
                with _store.STATE_LOCK:
                    if not workers.active(self.meta.id, stop) or not _store.commit_discovered_media_token(
                            _store.effective_media_base(cfg), media.token, expected_old_token=old_tok):
                        return {"ok": False, "message": "同步配置已变更", "synced": [], "errors": []}
            if not media.token:
                return {"ok": False, "message": "尚未获得飞牛影视凭据", "synced": [], "errors": []}
            emby = self._emby(cfg)
            plan = self.build_plan(cfg, media, emby)
            synced_titles, errors = [], [{"title": i["title"], "error": i["reason"]} for i in plan["items"] if i.get("conflict")]
            for item in plan["items"]:
                if not workers.active(self.meta.id, stop):
                    break
                if item["action"] != "upload" and not (force and item["action"] == "unchanged"):
                    continue
                try:
                    if self._push_one(media, emby, item, force=force, stop=stop):
                        synced_titles.append(item["title"])
                except Exception as exc:
                    errors.append({"title": item["title"], "error": str(exc)})
                    _log.warn(f"媒体库封面同步失败：{item['title']}：{exc}", tag=self.meta.id)
            workers.save_state(self.meta.id, stop, last_sync=time.strftime("%Y-%m-%d %H:%M:%S"),
                               last_result={"synced": synced_titles, "errors": errors, "libraries": len(plan["items"])})
            if synced_titles:
                _log.info(f"已同步 {len(synced_titles)} 个媒体库封面：{'、'.join(synced_titles)}", tag=self.meta.id)
            return {"ok": not errors and workers.active(self.meta.id, stop), "plan": plan["items"],
                    "synced": synced_titles, "errors": errors, "unmatched_emby": plan["unmatched_emby"]}

    def _push_one(self, media: MediaClient, emby: EmbyClient, item: dict, *, force: bool,
                  stop: threading.Event | None = None) -> bool:
        data, ctype, early = _sync_helpers.download_emby_image_raw(
            emby, item["emby_id"], "Primary", tag=item["tag"], max_width=COVER_WIDTH,
            max_bytes=MAX_COVER_BYTES, limit=MEDIA_UPLOAD_MAX_BYTES,
        )
        if not data:
            raise MediaApiError(f"下载 Emby 封面失败：{ctype}")
        if not early and len(data) > MAX_COVER_BYTES:
            raise MediaApiError("封面超过 10MB，已跳过")
        if not image_format.is_raster_image(data):
            raise MediaApiError("Emby 返回的不是 JPG / PNG / WebP 图片")
        digest = hashlib.sha256(data).hexdigest()
        prev = _store.patch_state(self.meta.id).get("synced", {}).get(item["guid"]) or {}
        if prev.get("sha256") == digest and not force:
            with _store.STATE_LOCK:
                if workers.active(self.meta.id, stop):
                    self._record(item, digest, prev.get("hash_path", ""))
            return False
        if not early:
            data, ctype = shrink_to_limit(emby, item["emby_id"], "Primary", data, ctype, tag=item["tag"],
                                          max_width=COVER_WIDTH, limit=MEDIA_UPLOAD_MAX_BYTES)
        if len(data) > MEDIA_UPLOAD_MAX_BYTES:
            raise MediaApiError(f"封面 {len(data) / 1_000_000:.1f}MB 超过飞牛影视 5MB 上传上限，Emby 转码后仍未达标")
        if not workers.active(self.meta.id, stop):
            return False
        uploaded = _sync_helpers.upload_image_bytes(media, data, image_type="poster", prefix="fntools-cover-", default_ext=".jpg")
        hash_path = str(((uploaded.data or {}).get("data") or {}).get("hash_path") or "") if uploaded.ok else ""
        if not hash_path:
            raise MediaApiError(f"上传失败：{uploaded.error or '未返回 hash_path'}")
        if not workers.active(self.meta.id, stop):
            return False
        saved = media.mdb_set_poster(item["guid"], custom=True, poster=hash_path)
        if not saved.ok:
            raise MediaApiError(f"设置封面失败：{saved.error or saved.status}")
        cur = (media.mdb_get_poster(item["guid"]).data or {}).get("data") or {}
        if cur.get("poster_type") != 1 or str(cur.get("poster") or "") != hash_path:
            raise MediaApiError("写入后读回不一致，未记录为已同步")
        with _store.STATE_LOCK:
            if workers.active(self.meta.id, stop):
                self._record(item, digest, hash_path)
        return True

    def _record(self, item: dict, digest: str, hash_path: str) -> None:
        _store.update_patch_mapping(self.meta.id, "synced", item["guid"], {
            "title": item["title"], "tag": item["tag"], "sha256": digest,
            "hash_path": hash_path, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        })

    def restore_default(self, guid: str = "") -> dict:
        with self._sync_lock:
            media = self._media(self._cfg())
            if not media.token:
                return {"ok": False, "restored": [], "errors": [{"guid": guid, "error": "尚未获得飞牛影视凭据"}]}
            synced = dict(_store.patch_state(self.meta.id).get("synced") or {})
            restored, errors = [], []
            for target in ([guid] if guid else list(synced)):
                try:
                    cur = (media.mdb_get_poster(target).data or {}).get("data") or {}
                    resp = media.mdb_set_poster(target, custom=False, poster=str(cur.get("poster") or ""))
                    if not resp.ok:
                        raise MediaApiError(resp.error or f"HTTP {resp.status}")
                    if ((media.mdb_get_poster(target).data or {}).get("data") or {}).get("poster_type") != 0:
                        raise MediaApiError("写入后读回仍不是默认封面")
                    _store.update_patch_mapping(self.meta.id, "synced", target, None)
                    restored.append(str((synced.get(target) or {}).get("title") or target))
                except Exception as exc:
                    errors.append({"guid": target, "error": str(exc)})
            return {"ok": not errors, "restored": restored, "errors": errors}

    def check(self, ctx: PatchContext) -> PatchStatus:
        state = _store.patch_state(self.meta.id)
        last, synced = state.get("last_result") or {}, state.get("synced") or {}
        short_ts = str(state.get("last_sync") or "")[5:16] if len(str(state.get("last_sync") or "")) >= 16 else str(state.get("last_sync") or "")
        msg = (f"{len(last['errors'])} 个媒体库同步失败，等待重试" if (state.get("enabled") and last.get("errors"))
               else f"已同步 {len(synced)} 个媒体库 · {short_ts}" if (state.get("enabled") and short_ts)
               else "等待首次同步" if state.get("enabled")
               else "未开启")
        return PatchStatus(available=True, enabled=bool(state.get("enabled")), healthy=not last.get("errors"),
                           message=msg, details={"synced": len(synced)})

    def apply(self, ctx: PatchContext) -> ApplyResult:
        cfg = self._cfg(ctx)
        if not str(cfg.get("emby_url") or "").strip() or not str(cfg.get("emby_token") or "").strip():
            return ApplyResult(ok=False, message="请先在「设置」中填写 Emby 地址与 API Key")
        if not ctx.dry_run:
            _store.set_patch_state(self.meta.id, stopping=False)
        if not ctx.dry_run:
            if not str(cfg.get("media_token") or "").strip() and not is_loopback_base(str(cfg.get("media_base") or "http://127.0.0.1:5666")):
                return ApplyResult(ok=False, message="尚未获得飞牛影视凭据，请先在「设置」中登录或填写 Token")
            _store.set_patch_state(self.meta.id, started_at=time.strftime("%Y-%m-%d %H:%M:%S"))
            return ApplyResult(ok=True, message="媒体库封面同步已启用", actions=["定时同步由常驻服务在后台执行"])
        media = self._media(cfg, wait_discovery=True, persist_token=False)
        if not media.token:
            return ApplyResult(ok=False, message="尚未获得飞牛影视凭据，请先在「设置」中登录或填写 Token")
        labels = {"upload": "将同步", "unchanged": "无变化", "skip": "跳过"}
        try:
            plan = self.build_plan(cfg, media, self._emby(cfg))
        except Exception as exc:
            return ApplyResult(ok=False, message=str(exc))
        actions = [f"{i['title']}：{labels[i['action']]}（{i['reason']}）" for i in plan["items"]] + ["（预演模式）以上仅为匹配计划，不会下载、上传或修改任何封面"]
        warnings = ["Emby 中这些库在飞牛里没有同名库：" + "、".join(plan["unmatched_emby"])] if plan["unmatched_emby"] else []
        return ApplyResult(ok=True, message="预演完成", actions=actions, warnings=warnings)

    def revert(self, ctx: PatchContext) -> ApplyResult:
        if ctx.dry_run:
            return ApplyResult(ok=True, message="（预演）停止媒体库封面同步")
        with self._worker_lock:
            self._stopping = True
        _store.set_patch_state(self.meta.id, stopping=True)
        try:
            if not self._stop_worker():
                return ApplyResult(ok=False, message="正在等待同步结束，尚未完成停用，请稍后重试")
            _store.set_patch_state(self.meta.id, enabled=False, stopping=False)
        finally:
            with self._worker_lock:
                self._stopping = False
        return ApplyResult(ok=True, message="媒体库封面同步已停用（已设置的封面保留，可用「还原默认封面」恢复）")

    def on_start(self, ctx: PatchContext) -> None:
        self.reconcile_worker(ctx)

    def reconcile_worker(self, ctx: PatchContext) -> None:
        st = _store.patch_state(self.meta.id)
        if workers.is_host() and st.get("enabled") and not st.get("stopping"):
            self._start_worker()
        elif self._stop_flag:
            self._stop_flag.set()

    def on_stop(self, ctx: PatchContext) -> None:
        self._stop_worker()

    def _start_worker(self) -> None:
        st = _store.patch_state(self.meta.id)
        if not workers.is_host() or not st.get("enabled") or st.get("stopping"):
            return
        with self._worker_lock:
            if self._stopping:
                return
            if self._thread and self._thread.is_alive():
                if not workers.active(self.meta.id, self._stop_flag):
                    self._stop_flag.set()
                return
            self._stop_flag = workers.Run(self.meta.id)
            self._thread = threading.Thread(target=self._loop, args=(self._stop_flag,), daemon=True, name="fntools-library-cover")
            self._thread.start()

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
        return True

    def _loop(self, stop: threading.Event) -> None:
        while workers.active(self.meta.id, stop):
            interval = int(_store.CONFIG.get("library_cover_interval") or 0)
            if interval <= 0:
                stop.wait(30)
                continue
            try:
                self.sync_once(stop=stop)
            except Exception as exc:
                _log.error(f"媒体库封面同步异常：{type(exc).__name__}: {exc}", tag=self.meta.id)
            stop.wait(interval)

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if method != "POST":
            return None
        if path == "/plan":
            cfg = self._cfg()
            try:
                return 200, {"ok": True, **self.build_plan(cfg, self._media(cfg, persist_token=False), self._emby(cfg))}
            except Exception as exc:
                return 200, {"ok": False, "message": str(exc)}
        if path in {"/sync", "/restore-default"}:
            if not self._sync_lock.acquire(timeout=MANUAL_LOCK_TIMEOUT):
                key = "synced" if path == "/sync" else "restored"
                return 409, {"ok": False, "message": "正在同步，请稍后再试", key: [], "errors": []}
            try:
                if path == "/sync":
                    return 200, self.sync_once(force=bool(body.get("force")))
                return 200, self.restore_default(str(body.get("guid") or ""))
            except Exception as exc:
                return 200, {"ok": False, "message": str(exc), "synced": [], "errors": []}
            finally:
                self._sync_lock.release()
        return None


register(LibraryCoverSync)
