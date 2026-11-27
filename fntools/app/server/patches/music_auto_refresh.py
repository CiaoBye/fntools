"""Detect stable changes to existing music files without rescanning the library.

Only file signatures are persisted. Authentication remains with the caller and
all database writes use the existing authenticated metadata refresh service.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import time
from typing import Callable

from core import log as _log


#: 默认检测间隔：每轮要 stat 全库音频与歌词，30 秒一轮在大曲库上开销偏大
DEFAULT_INTERVAL = 300
#: 失败重试的退避上限与最大次数：永久失败（文件损坏、名称缺失等）不再无限重试
MAX_BACKOFF_SECONDS = 6 * 3600
MAX_ATTEMPTS = 8


class MusicFileWatcher:
    def __init__(self, service, state_path: Path, *, interval: float = DEFAULT_INTERVAL,
                 stable_seconds: float = 5, backoff_seconds: float = 60,
                 max_per_poll: int = 10, clock: Callable[[], float] = time.time,
                 interval_provider: Callable[[], float] | None = None,
                 max_backoff_seconds: float = MAX_BACKOFF_SECONDS,
                 max_attempts: int = MAX_ATTEMPTS):
        self.service = service
        self.state_path = Path(state_path)
        self.interval = max(0.01, float(interval))
        # 运行中读取配置的间隔（面板改了无需重启）；未提供时用固定的 interval
        self.interval_provider = interval_provider
        self.stable_seconds = max(0, float(stable_seconds))
        self.backoff_seconds = max(0, float(backoff_seconds))
        self.max_backoff_seconds = max(self.backoff_seconds, float(max_backoff_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.max_per_poll = max(1, min(20, int(max_per_poll)))
        self.clock = clock
        self._operation_lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._db = ""
        self._baseline: dict[str, dict] = {}
        self._pending: dict[str, dict] = {}
        self._needs_save = False
        self._last_logged_failure = ""
        # 多次失败后放弃自动处理的条目：{guid: {"snapshot", "failure", "attempts"}}。
        # 文件再次变化（快照不同）时才重新进入自动流程。
        self._gave_up: dict[str, dict] = {}
        # 元数据已刷新、但存在歌词 / 名称问题的条目：基线已推进，问题单独记录，不再重试
        self._issues: dict[str, dict] = {}
        # 每个条目最近一次写过 WARN 的原因：同一条目同一原因只在首次和放弃时写日志
        self._logged_reason: dict[str, str] = {}
        self._status = {"running": False, "baseline_count": 0, "pending": 0,
                        "last_result": None, "last_success": None, "last_failure": None,
                        "missing_files": 0, "error": "", "checked_at": None,
                        "interval": self.interval, "issues": [], "issues_count": 0,
                        "needs_attention": [], "needs_attention_count": 0}
        try:
            saved = json.loads(self.state_path.read_text(encoding="utf-8"))
            if saved.get("version") != 1 or not isinstance(saved.get("files"), dict):
                raise ValueError("监听基线格式不支持")
            self._db = str(saved.get("database") or "")
            for guid, snapshot in saved["files"].items():
                if not isinstance(snapshot, dict) or not isinstance(snapshot.get("sidecars"), dict):
                    raise ValueError("监听基线内容无效")
                if not isinstance(snapshot.get("path"), str) or not self._valid_signature(snapshot.get("audio")):
                    raise ValueError("监听基线内容无效")
                if any(not self._valid_signature(sig) for sig in snapshot["sidecars"].values()):
                    raise ValueError("监听基线内容无效")
            self._baseline = saved["files"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            self._update_status(error=f"读取监听基线失败，将重新建立只读基线：{exc}")
        self._update_status(baseline_count=len(self._baseline))

    @staticmethod
    def _valid_signature(value) -> bool:
        return isinstance(value, list) and len(value) == 5 and all(type(x) is int for x in value)

    @staticmethod
    def _signature(path: Path) -> list[int]:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise OSError("目标不是普通文件")
        return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]

    def _update_status(self, **values) -> None:
        with self._status_lock:
            self._status.update(values)

    def status(self) -> dict:
        with self._status_lock:
            return json.loads(json.dumps(self._status))

    def reset_baseline(self) -> None:
        """Explicit re-enabling establishes a new read-only starting point."""
        with self._operation_lock:
            self._baseline.clear()
            self._pending.clear()
            self._gave_up.clear()
            self._issues.clear()
            self._logged_reason.clear()
            self._needs_save = True
            self._persist()
            self._needs_save = False
            self._update_status(baseline_count=0, pending=0, last_result=None,
                                last_success=None, last_failure=None, missing_files=0,
                                error="", checked_at=None, issues=[], issues_count=0,
                                needs_attention=[], needs_attention_count=0)

    @staticmethod
    def _directory_sidecars(directory: Path) -> dict[str, dict[str, list[int]]]:
        result: dict[str, dict[str, list[int]]] = {}
        # Reading the directory once also detects ambiguous case variants.
        for entry in directory.iterdir():
            if entry.suffix.lower() not in (".lrc", ".txt"):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            result.setdefault(entry.stem.casefold(), {})[str(entry)] = [
                st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
            ]
        return result

    def _snapshot(self, path: str, sidecars: dict | None = None) -> dict:
        audio = Path(path)
        if sidecars is None:
            sidecars = self._directory_sidecars(audio.parent)
        return {"path": path, "audio": self._signature(audio),
                "sidecars": sidecars.get(audio.stem.casefold(), {})}

    def _persist(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.state_path.parent,
                                             prefix=".music-watch-", delete=False) as stream:
                temporary = Path(stream.name)
                os.chmod(temporary, 0o600)
                json.dump({"version": 1, "database": self._db, "files": self._baseline}, stream,
                          ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _successful(result: dict) -> bool:
        return (isinstance(result, dict) and not result.get("error") and
                result.get("refreshed") == 1 and not result.get("failed") and
                not result.get("lyric_issues") and not result.get("missing_names"))

    @staticmethod
    def _metadata_refreshed(result: dict) -> bool:
        """基本标签已经写入（可能伴随歌词 / 名称问题）。

        这类问题（标签里的歌手名在库里不存在、歌词分片缺失等）重试也不会自己好，
        继续按失败重试只会每轮重复调用官方接口、刷屏告警。"""
        if not isinstance(result, dict) or result.get("error") or result.get("failed"):
            return False
        done = result.get("metadata_refreshed", result.get("refreshed"))
        return done == 1

    def current_interval(self) -> float:
        if self.interval_provider is None:
            return self.interval
        try:
            return max(0.01, float(self.interval_provider()))
        except Exception:
            return self.interval

    def _warn_once(self, guid: str, reason: str, message: str) -> None:
        if self._logged_reason.get(guid) == reason:
            return
        self._logged_reason[guid] = reason
        _log.warn(message, tag="music-auto-refresh")

    GAVE_UP_MESSAGE = "多次自动刷新失败，已停止自动处理，请手动刷新"

    def _failure_entry(self, guid: str, pending: dict, failure: dict, now: float) -> dict:
        """记录失败并返回本轮结果里的条目；已放弃时标明需要手动处理。"""
        if self._record_failure(guid, pending, failure, now):
            return {**failure, "error": self.GAVE_UP_MESSAGE, "reason": failure["error"],
                    "attempts": pending.get("attempts")}
        return failure

    def _record_failure(self, guid: str, pending: dict, failure: dict, now: float) -> bool:
        """记一次失败并按指数退避安排重试；达到上限返回 True（已放弃）。"""
        pending["attempts"] = int(pending.get("attempts") or 0) + 1
        pending["failure"] = failure
        attempts = pending["attempts"]
        if attempts >= self.max_attempts:
            self._gave_up[guid] = {"snapshot": pending["snapshot"], "attempts": attempts,
                                   "failure": {**failure, "attempts": attempts}, "at": now}
            self._pending.pop(guid, None)
            self._logged_reason.pop(guid, None)
            self._warn_once(guid, "gave-up",
                            f"曲目 {guid} 自动刷新连续失败 {attempts} 次（{failure['error']}），"
                            "已停止自动处理，请在面板手动刷新")
            return True
        delay = min(self.backoff_seconds * (2 ** (attempts - 1)), self.max_backoff_seconds)
        pending["retry_at"] = now + delay
        self._warn_once(guid, failure["error"],
                        f"曲目 {guid} 自动刷新失败：{failure['error']}，"
                        f"将在 {int(delay)} 秒后重试（第 {attempts}/{self.max_attempts} 次）")
        return False

    def poll_once(self, token: str = "") -> dict:
        """Observe every file; update at most a small batch after stable changes."""
        with self._operation_lock:
            if self._stop.is_set():
                return self.status()
            now = self.clock()
            errors: list[dict] = []
            updated = []
            lyrics_updated = 0
            dirty = False
            attempts = 0
            checked = 0
            missing_files = 0
            try:
                db_path = self.service._find_music_db()
                if not db_path:
                    raise OSError("未找到飞牛音乐数据库")
                database = str(Path(db_path).resolve())
                with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)) as connection:
                    rows = connection.execute("""
                        SELECT t.guid, af.path FROM track t
                        JOIN audio_file af ON af.id = t.audio_file_id
                        WHERE t.is_cue = 0 ORDER BY t.id
                    """).fetchall()
                if database != self._db:
                    self._db, self._baseline, self._pending = database, {}, {}
                    dirty = True
                directories = {}
                current_guids = {str(row[0]) for row in rows if row[0] and row[1]}
                for guid in set(self._baseline) - current_guids:
                    del self._baseline[guid]
                    self._pending.pop(guid, None)
                    dirty = True
                for guid in (set(self._gave_up) | set(self._issues)) - current_guids:
                    self._gave_up.pop(guid, None)
                    self._issues.pop(guid, None)
                    self._logged_reason.pop(guid, None)
                for raw_guid, path in rows:
                    if self._stop.is_set():
                        break
                    if not raw_guid or not path:
                        continue
                    guid = str(raw_guid)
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
                        self._baseline[guid] = snapshot
                        dirty = True
                        continue
                    if snapshot == old:
                        self._pending.pop(guid, None)
                        self._gave_up.pop(guid, None)
                        continue
                    gave_up = self._gave_up.get(guid)
                    if gave_up is not None:
                        if gave_up["snapshot"] == snapshot:
                            continue          # 已放弃且文件没再变化：等待手动处理
                        # 文件又变了：视为新的变更，重新进入自动流程
                        self._gave_up.pop(guid, None)
                        self._logged_reason.pop(guid, None)
                    if set(old["sidecars"]) - set(snapshot["sidecars"]):
                        self._pending.pop(guid, None)
                        errors.append({"guid": guid, "error": "外置歌词已移除或改名，保留原歌词及基线"})
                        continue
                    pending = self._pending.get(guid)
                    if pending is None or pending["snapshot"] != snapshot:
                        self._pending[guid] = {"snapshot": snapshot, "since": now, "observations": 1,
                                               "retry_at": 0, "failure": None, "attempts": 0}
                        continue
                    pending["observations"] += 1
                    if (pending["observations"] < 2 or now - pending["since"] < self.stable_seconds
                            or now < pending["retry_at"] or attempts >= self.max_per_poll or not token):
                        continue
                    # A writer may have changed the file since this poll's initial stat.
                    try:
                        if self._snapshot(path) != snapshot:
                            self._pending.pop(guid, None)
                            continue
                        if self._stop.is_set():
                            break
                        attempts += 1
                        result = self.service.refresh_metadata([guid], token)
                        # Whitelist summaries so a service response never persists tokens.
                        detail = {key: result.get(key) for key in ("failed", "lyric_issues", "missing_names")
                                  if isinstance(result, dict) and result.get(key)}
                        partial = not self._successful(result) and self._metadata_refreshed(result)
                        if not self._successful(result) and not partial:
                            failure = {"guid": guid, "error": "刷新未全部成功", **detail}
                            errors.append(self._failure_entry(guid, pending, failure, now))
                            continue
                        if self._snapshot(path) != snapshot:
                            errors.append({"guid": guid, "error": "刷新期间文件继续变化，保留基线并重新检查"})
                            self._pending.pop(guid, None)
                            continue
                        self._baseline[guid] = snapshot
                        self._pending.pop(guid, None)
                        self._logged_reason.pop(guid, None)
                        dirty = True
                        updated.append(guid)
                        lyrics_updated += int(result.get("lyrics_updated") or 0)
                        if partial:
                            # 基本标签已刷新：推进基线，问题单独记下供面板展示，不再重试
                            issue = {"guid": guid, "error": "基本标签已刷新，存在未解决的歌词或名称问题",
                                     **detail, "at": now}
                            self._issues[guid] = issue
                            self._warn_once(guid, "issue:" + json.dumps(detail, ensure_ascii=False,
                                                                        sort_keys=True),
                                            f"曲目 {guid} 基本标签已刷新，但存在歌词或名称问题，"
                                            "需手动处理（不再自动重试）")
                        else:
                            self._issues.pop(guid, None)
                    except FileNotFoundError:
                        self._pending.pop(guid, None)
                        missing_files += 1
                    except Exception as exc:
                        # Service exceptions may contain request headers; only expose the type.
                        failure = {"guid": guid, "error": f"自动刷新失败：{type(exc).__name__}"}
                        errors.append(self._failure_entry(guid, pending, failure, now))
                self._needs_save = self._needs_save or dirty
                if self._needs_save:
                    self._persist()
                    self._needs_save = False
            except Exception as exc:
                errors.append({"error": f"自动检测失败：{type(exc).__name__}: {exc}"})
            result = {"checked": checked, "attempted": attempts, "refreshed": len(updated),
                      "lyrics_updated": lyrics_updated, "items": updated, "failed": errors[:25],
                      "failed_count": len(errors), "missing_files": missing_files}
            pending_failures = [p["failure"] for p in self._pending.values() if p.get("failure")]
            needs_attention = [g["failure"] for g in self._gave_up.values()]
            error = (errors[0]["error"] if errors else pending_failures[0]["error"] if pending_failures
                     else (f"{len(needs_attention)} 首曲目多次自动刷新失败，已停止自动处理，请手动刷新"
                           if needs_attention else "")
                     or ("等待飞牛音乐登录授权" if self._pending and not token else ""))
            issues = list(self._issues.values())
            self._update_status(baseline_count=len(self._baseline), pending=len(self._pending),
                                last_result=result, missing_files=missing_files, error=error, checked_at=now,
                                interval=self.current_interval(),
                                issues=issues[:25], issues_count=len(issues),
                                needs_attention=needs_attention[:25],
                                needs_attention_count=len(needs_attention))
            if updated:
                self._update_status(last_success={**result, "at": now})
                _log.info(f"检测到文件变化，自动刷新 {len(updated)} 首曲目、{lyrics_updated} 份歌词",
                          tag="music-auto-refresh")
            if errors:
                failure = {"at": now, "failed": errors[:25], "failed_count": len(errors)}
                self._update_status(last_failure=failure)
            # 刷新失败已在 _record_failure 里按条目去重写日志；这里只汇报其余问题
            # （读文件失败、歌词被移除、检测异常等），内容不变就不重复写。
            others = [e for e in errors if e.get("error") not in ("刷新未全部成功", self.GAVE_UP_MESSAGE)
                      and not str(e.get("error", "")).startswith("自动刷新失败：")]
            if others:
                key = json.dumps(others[:25], ensure_ascii=False, sort_keys=True)
                if key != self._last_logged_failure:
                    _log.warn(f"自动刷新遇到 {len(others)} 项问题：{others[0]['error']}",
                              tag="music-auto-refresh")
                    self._last_logged_failure = key
            elif not pending_failures:
                self._last_logged_failure = ""
            return self.status()

    def start(self, token_provider: Callable[[], str]) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._update_status(running=True)
            self._thread = threading.Thread(target=self._run, args=(token_provider,), daemon=True,
                                            name="fntools-music-files")
            self._thread.start()

    def _run(self, token_provider: Callable[[], str]) -> None:
        try:
            while not self._stop.is_set():
                try:
                    self.poll_once(token_provider() or "")
                except Exception as exc:
                    self._update_status(error=f"自动检测异常：{type(exc).__name__}")
                self._stop.wait(self.current_interval())
        finally:
            self._update_status(running=False)

    def stop(self) -> None:
        """Wait for the current track, then prevent every subsequent write."""
        with self._lifecycle_lock:
            self._stop.set()
            with self._operation_lock:
                pass
            if self._thread is not None and self._thread is not threading.current_thread():
                self._thread.join()
            self._thread = None
            self._update_status(running=False)
