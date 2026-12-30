"""Detect stable changes to existing music files without rescanning the library."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time
from typing import Any, Callable

from core import fs as _fs
from core import log as _log
from core import store as _store
from core import workers
from patches._music import (
    album_align as _album_align, album_cover as _album_cover, album_dedup as _album_dedup,
    common as _music_common, metadata_sync as _metadata_sync,
)

DEFAULT_INTERVAL = 300
MAX_BACKOFF_SECONDS = 6 * 3600
MAX_ATTEMPTS = 8
STOP_TIMEOUT = 5.0
INSPECT_CHUNK = 32
INSPECT_WORKERS = 8
INSPECT_BUDGET_SECONDS = 3.0


class MusicFileWatcher:
    GAVE_UP_MESSAGE = "多次自动刷新失败，已停止自动处理，请手动刷新"

    def __init__(self, service, state_path: Path, *, interval: float = DEFAULT_INTERVAL,
                 stable_seconds: float = 5, backoff_seconds: float = 60, max_per_poll: int = 10,
                 clock: Callable[[], float] = time.time, interval_provider: Callable[[], float] | None = None,
                 max_backoff_seconds: float = MAX_BACKOFF_SECONDS, max_attempts: int = MAX_ATTEMPTS,
                 patch_id: str = "", write_lock: Any = None):
        self.service, self.state_path, self.interval_provider, self.patch_id = service, Path(state_path), interval_provider, patch_id
        self.write_lock = write_lock
        self.interval = max(0.01, float(interval))
        self.stable_seconds, self.backoff_seconds = max(0, float(stable_seconds)), max(0, float(backoff_seconds))
        self.max_backoff_seconds = max(self.backoff_seconds, float(max_backoff_seconds))
        self.max_attempts, self.max_per_poll, self.clock = max(1, int(max_attempts)), max(1, min(20, int(max_per_poll))), clock
        self._operation_lock, self._lifecycle_lock, self._status_lock = threading.RLock(), threading.Lock(), threading.Lock()
        self._stop, self._thread, self._generation, self._db = threading.Event(), None, None, ""
        self._baseline: dict[str, dict] = {}
        self._pending: dict[str, dict] = {}
        self._gave_up: dict[str, dict] = {}
        self._issues: dict[str, dict] = {}
        self._logged_reason: dict[str, str] = {}
        self._needs_save, self._last_logged_failure = False, ""
        self._last_housekeep_stamp: tuple = ()
        self._status = {"running": False, "baseline_count": 0, "pending": 0, "last_result": None, "last_success": None,
                        "last_failure": None, "missing_files": 0, "error": "", "checked_at": None, "interval": self.interval,
                        "issues": [], "issues_count": 0, "needs_attention": [], "needs_attention_count": 0}
        try:
            saved = json.loads(self.state_path.read_text(encoding="utf-8"))
            if saved.get("version") != 1 or not isinstance(saved.get("files"), dict):
                raise ValueError("监听基线格式不支持")
            self._db = str(saved.get("database") or "")
            for snap in saved["files"].values():
                if (not isinstance(snap, dict) or not isinstance(snap.get("sidecars"), dict)
                        or not isinstance(snap.get("path"), str) or not self._valid_signature(snap.get("audio"))
                        or any(not self._valid_signature(s) for s in snap["sidecars"].values())):
                    raise ValueError("监听基线内容无效")
            self._baseline, self._generation = saved["files"], saved.get("worker_activation")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            self._update_status(error=f"读取监听基线失败，将重新建立只读基线：{exc}")
        self._update_status(baseline_count=len(self._baseline))

    _valid_signature = staticmethod(_music_common.valid_signature)
    _signature = staticmethod(_music_common.file_signature)
    _directory_sidecars = staticmethod(_music_common.directory_sidecars)

    def _update_status(self, **values) -> None:
        with self._status_lock:
            self._status.update(values)

    def status(self) -> dict:
        with self._status_lock:
            return json.loads(json.dumps(self._status))

    def reset_baseline(self, generation: int | None = None) -> None:
        with self._operation_lock:
            for d in (self._baseline, self._pending, self._gave_up, self._issues, self._logged_reason):
                d.clear()
            self._generation, self._needs_save = generation, True
            self._persist()
            self._needs_save = False
            self._update_status(baseline_count=0, pending=0, last_result=None, last_success=None, last_failure=None,
                                missing_files=0, error="", checked_at=None, issues=[], issues_count=0,
                                needs_attention=[], needs_attention_count=0)

    def _snapshot(self, path: str, sidecars: dict | None = None) -> dict:
        audio = Path(path)
        sidecars = self._directory_sidecars(audio.parent) if sidecars is None else sidecars
        return {"path": path, "audio": self._signature(audio), "sidecars": sidecars.get(audio.stem.casefold(), {})}

    def _persist(self) -> None:
        payload = json.dumps({"version": 1, "database": self._db, "files": self._baseline, "worker_activation": self._generation}, ensure_ascii=False)
        _fs.atomic_write(self.state_path, payload, mode=0o600, fsync_parent=True)

    @staticmethod
    def _successful(result: dict) -> bool:
        return (isinstance(result, dict) and not result.get("error") and result.get("refreshed") == 1
                and not result.get("failed") and not result.get("lyric_issues") and not result.get("missing_names"))

    @staticmethod
    def _metadata_refreshed(result: dict) -> bool:
        return isinstance(result, dict) and not result.get("error") and not result.get("failed") and result.get("metadata_refreshed", result.get("refreshed")) == 1

    def current_interval(self) -> float:
        if self.interval_provider is None:
            return self.interval
        try:
            return max(0.01, float(self.interval_provider()))
        except Exception:
            return self.interval

    def _warn_once(self, guid: str, reason: str, message: str) -> None:
        if self._logged_reason.get(guid) != reason:
            self._logged_reason[guid] = reason
            _log.warn(message, tag="music-auto-refresh")

    def _failure_entry(self, guid: str, pending: dict, failure: dict, now: float) -> dict:
        if self._record_failure(guid, pending, failure, now):
            return {**failure, "error": self.GAVE_UP_MESSAGE, "reason": failure["error"], "attempts": pending.get("attempts")}
        return failure

    def _record_failure(self, guid: str, pending: dict, failure: dict, now: float) -> bool:
        attempts = pending["attempts"] = int(pending.get("attempts") or 0) + 1
        pending["failure"] = failure
        if attempts >= self.max_attempts:
            self._gave_up[guid] = {"snapshot": pending["snapshot"], "attempts": attempts, "failure": {**failure, "attempts": attempts}, "at": now}
            self._pending.pop(guid, None)
            self._logged_reason.pop(guid, None)
            self._warn_once(guid, "gave-up", f"曲目 {guid} 自动刷新连续失败 {attempts} 次（{failure['error']}），已停止自动处理，请在面板手动刷新")
            return True
        delay = min(self.backoff_seconds * (2 ** (attempts - 1)), self.max_backoff_seconds)
        pending["retry_at"] = now + delay
        self._warn_once(guid, failure["error"], f"曲目 {guid} 自动刷新失败：{failure['error']}，将在 {int(delay)} 秒后重试（第 {attempts}/{self.max_attempts} 次）")
        return False

    @staticmethod
    def _has_tracked_sidecar_loss(old_sidecars: dict[str, Any], removed: set[str], db_sidecar_paths: set[str]) -> bool:
        if not removed or not db_sidecar_paths:
            return False
        return any(
            isinstance(sig := old_sidecars.get(path), list) and len(sig) >= 3 and int(sig[2] or 0) > 0
            for path in removed
        )

    def _read_tags_batch(self, paths: list[str]) -> dict[str, dict[str, Any]]:
        if not paths:
            return {}
        if len(paths) == 1:
            return {paths[0]: self.service._read_audio_tags(paths[0]) or {}}
        with ThreadPoolExecutor(max_workers=min(INSPECT_WORKERS, len(paths))) as pool:
            return {p: (t or {}) for p, t in zip(paths, pool.map(self.service._read_audio_tags, paths))}

    def _inspect_ready_tracks(self, ready: list[tuple[str, dict[str, Any], dict, Path, dict]], db_path: Path,
                              db_snap: dict[str, Any], token: str, errors: list[dict]) -> tuple[list[tuple[str, dict[str, Any], dict, dict]], int, bool]:
        lyrics_store = self.service._local_lyrics_store(db_path) if ready else None
        align_on = bool(_store.patch_state("music-artist-align").get("enabled")) if ready else False
        to_refresh: list[tuple[str, dict[str, Any], dict, dict]] = []
        missing_files, dirty, inspect_start = 0, False, time.monotonic()
        for offset in range(0, len(ready), INSPECT_CHUNK):
            if not self._active() or (offset > 0 and time.monotonic() - inspect_start >= INSPECT_BUDGET_SECONDS):
                break
            chunk = ready[offset:offset + INSPECT_CHUNK]
            tags_by_path = self._read_tags_batch([it[1]["path"] for it in chunk])
            for guid, row, snapshot, _dir, pending in chunk:
                if not self._active():
                    break
                path = row["path"]
                try:
                    if self._snapshot(path) != snapshot:
                        self._pending.pop(guid, None)
                        continue
                except FileNotFoundError:
                    self._pending.pop(guid, None)
                    missing_files += 1
                    continue
                except OSError as exc:
                    self._pending.pop(guid, None)
                    errors.append({"guid": guid, "error": f"读取文件失败，保留基线：{exc}"})
                    continue
                tags = tags_by_path.get(path) or {}
                if tags:
                    diffs, _ = _metadata_sync.track_drift_diffs(
                        row, tags, lyrics_store, align_on=align_on,
                        known_artists=db_snap["known_artists"], known_genres=db_snap["known_genres"],
                        ignore_pinned_artist=True,
                    )
                    if not diffs:
                        cur_year = row.get("year")
                        self._baseline[guid], dirty = {**snapshot, **({"year": int(cur_year)} if not _metadata_sync.year_is_missing(cur_year) else {})}, True
                        self._pending.pop(guid, None)
                        self._logged_reason.pop(guid, None)
                        self._issues.pop(guid, None)
                        continue
                if token and len(to_refresh) < self.max_per_poll:
                    to_refresh.append((guid, row, snapshot, pending))
        return to_refresh, missing_files, dirty

    def _refresh_batch(self, batch: list[tuple[str, dict[str, Any], dict, dict]], token: str, now: float,
                       errors: list[dict], updated: list[str]) -> tuple[int, int, bool]:
        missing_files, lyrics_updated, dirty = 0, 0, False
        try:
            result = self.service.refresh_metadata(
                [it[0] for it in batch], token,
                **({"can_write": self._active} if self.patch_id else {}),
            )
        except Exception as exc:
            err_msg = f"自动刷新失败：{type(exc).__name__}"
            for guid, _row, _snap, pending in batch:
                errors.append(self._failure_entry(guid, pending, {"guid": guid, "error": err_msg}, now))
            return missing_files, lyrics_updated, dirty
        if not self._active():
            return missing_files, lyrics_updated, dirty
        if not isinstance(result, dict) or result.get("error"):
            err_msg = str((result or {}).get("error") or "刷新未全部成功") if isinstance(result, dict) else "刷新未全部成功"
            for guid, _row, _snap, pending in batch:
                errors.append(self._failure_entry(guid, pending, {"guid": guid, "error": err_msg}, now))
            return missing_files, lyrics_updated, dirty
        failed_map = {f.get("guid"): f for f in (result.get("failed") or []) if isinstance(f, dict) and f.get("guid")}
        lyric_issue_map = {li.get("guid"): li for li in (result.get("lyric_issues") or []) if isinstance(li, dict) and li.get("guid")}
        missing_by_guid = result.get("missing_by_guid") if isinstance(result.get("missing_by_guid"), dict) else {}
        refreshed_guids = {it.get("guid") for it in (result.get("items") or []) if isinstance(it, dict) and it.get("guid")}
        if len(batch) == 1 and self._successful(result):
            refreshed_guids.add(batch[0][0])
        lyrics_updated += int(result.get("lyrics_updated") or 0)
        for guid, row, snapshot, pending in batch:
            path = row["path"]
            miss_names = missing_by_guid.get(guid) or (result.get("missing_names") if len(batch) == 1 else None) or []
            li = lyric_issue_map.get(guid)
            if guid in failed_map:
                errors.append(self._failure_entry(guid, pending, {"guid": guid, "error": str(failed_map[guid].get("error") or "刷新未全部成功")}, now))
                continue
            if guid not in refreshed_guids and li is None and not (len(batch) == 1 and self._metadata_refreshed(result)):
                errors.append(self._failure_entry(guid, pending, {"guid": guid, "error": "刷新未全部成功"}, now))
                continue
            try:
                changed_during = self._snapshot(path) != snapshot
            except FileNotFoundError:
                self._pending.pop(guid, None)
                missing_files += 1
                continue
            except OSError:
                changed_during = True
            if changed_during:
                errors.append({"guid": guid, "error": "刷新期间文件继续变化，保留基线并重新检查"})
                self._pending.pop(guid, None)
                continue
            self._baseline[guid], dirty = snapshot, True
            self._pending.pop(guid, None)
            self._logged_reason.pop(guid, None)
            updated.append(guid)
            detail = {k: v for k, v in (("lyric_issues", [li] if li else None), ("missing_names", miss_names or None)) if v}
            if detail:
                self._issues[guid] = {"guid": guid, "error": "基本标签已刷新，存在未解决的歌词或名称问题", **detail, "at": now}
                self._warn_once(guid, "issue:" + json.dumps(detail, ensure_ascii=False, sort_keys=True),
                                f"曲目 {guid} 基本标签已刷新，但存在歌词或名称问题，需手动处理（不再自动重试）")
            else:
                self._issues.pop(guid, None)
        return missing_files, lyrics_updated, dirty

    def poll_once(self, token: str = "") -> dict:
        with self._operation_lock:
            if not self._active():
                return self.status()
            if isinstance(self._stop, workers.Run) and self._stop.activation != self._generation:
                self.reset_baseline(self._stop.activation)
            now, errors, updated, lyrics_updated, dirty, attempts, checked, missing_files = self.clock(), [], [], 0, False, 0, 0, 0
            year_repair_guids: list[str] = []
            db_path = None
            try:
                if not (db_path := self.service._find_music_db()):
                    raise OSError("未找到飞牛音乐数据库")
                database = str(Path(db_path).resolve())
                db_snap = _metadata_sync.load_tracks_snapshot(db_path)
                tracks = db_snap["tracks"]
                if database != self._db:
                    self._db, self._baseline, self._pending, dirty = database, {}, {}, True
                directories, current_guids = {}, {t["guid"] for t in tracks if t["guid"] and t["path"]}
                for g in set(self._baseline) - current_guids:
                    del self._baseline[g]
                    self._pending.pop(g, None)
                    dirty = True
                for g in (set(self._gave_up) | set(self._issues)) - current_guids:
                    self._gave_up.pop(g, None)
                    self._issues.pop(g, None)
                    self._logged_reason.pop(g, None)

                unsettled_dirs: set[Path] = set()
                candidates: list[tuple[str, dict[str, Any], dict, Path, dict]] = []
                for row in tracks:
                    if not self._active():
                        break
                    guid, path, cur_year = row["guid"], row["path"], row.get("year")
                    if not guid or not path:
                        continue
                    checked += 1
                    try:
                        directory = Path(path).parent
                        if directory not in directories:
                            try:
                                directories[directory] = self._directory_sidecars(directory)
                            except OSError as exc:
                                directories[directory] = exc
                        if isinstance(directories[directory], OSError):
                            raise directories[directory]
                        snapshot = self._snapshot(path, directories[directory])
                    except FileNotFoundError:
                        self._pending.pop(guid, None)
                        missing_files += 1
                        continue
                    except OSError as exc:
                        self._pending.pop(guid, None)
                        errors.append({"guid": guid, "error": f"读取文件失败，保留基线：{exc}"})
                        continue
                    old = self._baseline.get(guid)
                    if old is None:
                        self._baseline[guid], dirty = {**snapshot, **({"year": int(cur_year)} if not _metadata_sync.year_is_missing(cur_year) else {})}, True
                        continue
                    old_year = old.get("year")
                    old_cmp = {"path": old["path"], "audio": old["audio"], "sidecars": old["sidecars"]}
                    if snapshot == old_cmp:
                        self._pending.pop(guid, None)
                        self._gave_up.pop(guid, None)
                        if not _metadata_sync.year_is_missing(cur_year) and old_year != int(cur_year):
                            old["year"], dirty = int(cur_year), True
                        elif old_year and _metadata_sync.year_is_missing(cur_year) and len(year_repair_guids) < 20:
                            year_repair_guids.append(guid)
                        continue
                    if (gave_up := self._gave_up.get(guid)) is not None:
                        if gave_up["snapshot"] == snapshot:
                            continue
                        self._gave_up.pop(guid, None)
                        self._logged_reason.pop(guid, None)
                    removed_sc = set(old["sidecars"]) - set(snapshot["sidecars"])
                    if self._has_tracked_sidecar_loss(old["sidecars"], removed_sc, row.get("db_sidecar_paths") or set()):
                        self._pending.pop(guid, None)
                        errors.append({"guid": guid, "error": "外置歌词已移除或改名，保留原歌词及基线"})
                        continue
                    pending = self._pending.get(guid)
                    if pending is None or pending["snapshot"] != snapshot:
                        self._pending[guid] = {"snapshot": snapshot, "since": now, "observations": 1, "retry_at": 0, "failure": None, "attempts": 0}
                        unsettled_dirs.add(directory)
                        continue
                    pending["observations"] += 1
                    if pending["observations"] < 2 or now - pending["since"] < self.stable_seconds or now < pending["retry_at"]:
                        continue
                    candidates.append((guid, row, snapshot, directory, pending))

                ready = [item for item in candidates if item[3] not in unsettled_dirs]
                to_refresh, m_inc, d_inc = self._inspect_ready_tracks(ready, db_path, db_snap, token, errors)
                missing_files += m_inc
                dirty = dirty or d_inc

                batch: list[tuple[str, dict[str, Any], dict, dict]] = []
                for guid, row, snapshot, pending in to_refresh:
                    try:
                        if self._snapshot(row["path"]) != snapshot:
                            self._pending.pop(guid, None)
                            continue
                    except FileNotFoundError:
                        self._pending.pop(guid, None)
                        missing_files += 1
                        continue
                    except OSError as exc:
                        self._pending.pop(guid, None)
                        errors.append({"guid": guid, "error": f"读取文件失败，保留基线：{exc}"})
                        continue
                    batch.append((guid, row, snapshot, pending))

                if batch and token and self._active():
                    attempts = len(batch)
                    m_inc, l_inc, d_inc = self._refresh_batch(batch, token, now, errors, updated)
                    missing_files += m_inc
                    lyrics_updated += l_inc
                    dirty = dirty or d_inc
                if year_repair_guids and token and self._active():
                    yr_res = self.service.refresh_missing_years(year_repair_guids, token)
                    if isinstance(yr_res, dict) and yr_res.get("refreshed"):
                        _log.info(f"兜底补回被原生重扫清空的年份：{yr_res['refreshed']} 首", tag="music-auto-refresh")
                self._needs_save = self._needs_save or dirty
                if self._needs_save and self._active():
                    self._persist()
                    self._needs_save = False
                if db_path is not None and self._active():
                    cur_stamp = self.service._db_stamp(db_path) if hasattr(self.service, "_db_stamp") else ()
                    if updated or year_repair_guids or cur_stamp != self._last_housekeep_stamp:
                        self._post_poll_housekeep(db_path, token)
                        self._last_housekeep_stamp = self.service._db_stamp(db_path) if hasattr(self.service, "_db_stamp") else cur_stamp
                    self._sync_album_covers(db_path)
            except Exception as exc:
                errors.append({"error": f"自动检测失败：{type(exc).__name__}: {exc}"})

            res = {"checked": checked, "attempted": attempts, "refreshed": len(updated), "lyrics_updated": lyrics_updated,
                   "items": updated, "failed": errors[:25], "failed_count": len(errors), "missing_files": missing_files}
            pending_failures = [p["failure"] for p in self._pending.values() if p.get("failure")]
            needs_attention = [g["failure"] for g in self._gave_up.values()]
            error = (errors[0]["error"] if errors else pending_failures[0]["error"] if pending_failures
                     else (f"{len(needs_attention)} 首曲目多次自动刷新失败，已停止自动处理，请手动刷新" if needs_attention else "")
                     or ("等待飞牛音乐登录授权" if self._pending and not token else ""))
            issues = list(self._issues.values())
            self._update_status(baseline_count=len(self._baseline), pending=len(self._pending), last_result=res,
                                missing_files=missing_files, error=error, checked_at=now, interval=self.current_interval(),
                                issues=issues[:25], issues_count=len(issues), needs_attention=needs_attention[:25], needs_attention_count=len(needs_attention))
            if updated:
                self._update_status(last_success={**res, "at": now})
                _log.info(f"检测到文件变化，自动刷新 {len(updated)} 首曲目、{lyrics_updated} 份歌词", tag="music-auto-refresh")
            if errors:
                self._update_status(last_failure={"at": now, "failed": errors[:25], "failed_count": len(errors)})
            others = [e for e in errors if e.get("error") not in ("刷新未全部成功", self.GAVE_UP_MESSAGE) and not str(e.get("error", "")).startswith("自动刷新失败：")]
            if others:
                key = json.dumps(others[:25], ensure_ascii=False, sort_keys=True)
                if key != self._last_logged_failure:
                    _log.warn(f"自动刷新遇到 {len(others)} 项问题：{others[0]['error']}", tag="music-auto-refresh")
                    self._last_logged_failure = key
            elif not pending_failures:
                self._last_logged_failure = ""
            return self.status()

    def _sync_album_covers(self, db_path: Path) -> None:
        if self.write_lock is None or not self._active():
            return
        can_write = lambda: (
            self._active()
            and bool((st := _store.patch_state("music-artist-cover")).get("enabled"))
            and not st.get("stopping")
            and _music_common.setting_enabled(_store.CONFIG.get("sync_local_album_covers", False))
        )
        if not can_write():
            return
        try:
            _album_cover.scan_and_import_album_covers(
                db_path, self.write_lock,
                cover_root=_album_cover.resolve_album_cover_root(self.service),
                can_write=can_write,
            )
        except Exception as exc:
            _log.warn(f"自动同步专辑本地封面失败：{exc}", tag="music-auto-refresh")

    def _post_poll_housekeep(self, db_path: Path, token: str) -> None:
        try:
            if self._active() and _album_dedup.has_album_dedup_work(db_path):
                self.service.apply_album_maintenance(token=token, merge_duplicates=True, clean_zombies=True, backfill_dates=False)
        except Exception as exc:
            _log.warn(f"自动刷新后专辑整理失败：{exc}", tag="music-auto-refresh")
        try:
            align_live = lambda: self._active() and bool((st := _store.patch_state("music-artist-align")).get("enabled")) and not st.get("stopping")
            fold_on = bool(getattr(self.service, "fold_combo_enabled", lambda: False)())
            if align_live() and _album_align.needs_align(db_path, fold_combo=fold_on):
                res = self.service.align_album_artists(can_write=align_live, fold_combo=fold_on)
                a, r, f = res.get("aligned_tracks_count", 0), res.get("removed_artists_count", 0), res.get("folded_albums_count", 0)
                if res.get("ok") and (a or r or f):
                    fold_txt = f"归并 {f} 张专辑 / " if f else ""
                    _log.info(f"自动刷新后增量净化歌手：{fold_txt}{a} 首曲目 / {r} 位{'客串/合体' if f else '客串'}歌手", tag="music-auto-refresh")
        except Exception as exc:
            _log.warn(f"自动刷新后增量净化失败：{exc}", tag="music-auto-refresh")

    def _active(self) -> bool:
        return (workers.is_host() and workers.active(self.patch_id, self._stop)) if self.patch_id else not self._stop.is_set()

    def start(self, token_provider: Callable[[], str]) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                if not self._active():
                    self._stop.set()
                return
            if self.patch_id and not workers.is_host():
                return
            self._stop = workers.Run(self.patch_id) if self.patch_id else threading.Event()
            self._update_status(running=True)
            self._thread = threading.Thread(target=self._run, args=(token_provider,), daemon=True, name="fntools-music-files")
            self._thread.start()

    def _run(self, token_provider: Callable[[], str]) -> None:
        try:
            while self._active():
                try:
                    self.poll_once(token_provider() or "")
                except Exception as exc:
                    self._update_status(error=f"自动检测异常：{type(exc).__name__}")
                self._stop.wait(self.current_interval())
        finally:
            self._update_status(running=False)

    def signal_stop(self) -> None:
        self._stop.set()

    def stop(self) -> bool:
        with self._lifecycle_lock:
            self._stop.set()
            thread = self._thread
        if thread is None:
            if self._operation_lock.acquire(timeout=STOP_TIMEOUT):
                self._operation_lock.release()
                return True
            return False
        if thread is not threading.current_thread():
            thread.join(timeout=STOP_TIMEOUT)
        alive = thread.is_alive()
        with self._lifecycle_lock:
            if self._thread is thread and not alive:
                self._thread = None
        return not alive
