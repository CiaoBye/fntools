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


class MusicFileWatcher:
    def __init__(self, service, state_path: Path, *, interval: float = 30,
                 stable_seconds: float = 5, backoff_seconds: float = 60,
                 max_per_poll: int = 10, clock: Callable[[], float] = time.time):
        self.service = service
        self.state_path = Path(state_path)
        self.interval = max(0.01, float(interval))
        self.stable_seconds = max(0, float(stable_seconds))
        self.backoff_seconds = max(0, float(backoff_seconds))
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
        self._status = {"running": False, "baseline_count": 0, "pending": 0,
                        "last_result": None, "last_success": None, "last_failure": None,
                        "missing_files": 0, "error": "", "checked_at": None}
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
            self._needs_save = True
            self._persist()
            self._needs_save = False
            self._update_status(baseline_count=0, pending=0, last_result=None,
                                last_success=None, last_failure=None, missing_files=0,
                                error="", checked_at=None)

    @staticmethod
    def _directory_sidecars(directory: Path) -> dict[str, dict[str, list[int]]]:
        result: dict[str, dict[str, list[int]]] = {}
        # Reading the directory once also detects ambiguous case variants.
        for entry in directory.iterdir():
            if entry.suffix.lower() in (".lrc", ".txt") and entry.is_file():
                result.setdefault(entry.stem.casefold(), {})[str(entry)] = MusicFileWatcher._signature(entry)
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
                        continue
                    if set(old["sidecars"]) - set(snapshot["sidecars"]):
                        self._pending.pop(guid, None)
                        errors.append({"guid": guid, "error": "外置歌词已移除或改名，保留原歌词及基线"})
                        continue
                    pending = self._pending.get(guid)
                    if pending is None or pending["snapshot"] != snapshot:
                        self._pending[guid] = {"snapshot": snapshot, "since": now, "observations": 1,
                                               "retry_at": 0, "failure": None}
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
                        if not self._successful(result):
                            # Whitelist summaries so a service response never persists tokens.
                            detail = {key: result.get(key) for key in ("failed", "lyric_issues", "missing_names")
                                      if isinstance(result, dict) and result.get(key)}
                            failure = {"guid": guid, "error": "刷新未全部成功", **detail}
                            errors.append(failure)
                            pending["failure"] = failure
                            pending["retry_at"] = now + self.backoff_seconds
                            continue
                        if self._snapshot(path) != snapshot:
                            errors.append({"guid": guid, "error": "刷新期间文件继续变化，保留基线并重新检查"})
                            self._pending.pop(guid, None)
                            continue
                        self._baseline[guid] = snapshot
                        self._pending.pop(guid, None)
                        dirty = True
                        updated.append(guid)
                        lyrics_updated += int(result.get("lyrics_updated") or 0)
                    except FileNotFoundError:
                        self._pending.pop(guid, None)
                        missing_files += 1
                    except Exception as exc:
                        pending["retry_at"] = now + self.backoff_seconds
                        # Service exceptions may contain request headers; only expose the type.
                        failure = {"guid": guid, "error": f"自动刷新失败：{type(exc).__name__}"}
                        pending["failure"] = failure
                        errors.append(failure)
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
            error = (errors[0]["error"] if errors else pending_failures[0]["error"] if pending_failures
                     else "等待飞牛音乐登录授权" if self._pending and not token else "")
            self._update_status(baseline_count=len(self._baseline), pending=len(self._pending),
                                last_result=result, missing_files=missing_files, error=error, checked_at=now)
            if updated:
                self._update_status(last_success={**result, "at": now})
                _log.info(f"检测到文件变化，自动刷新 {len(updated)} 首曲目、{lyrics_updated} 份歌词",
                          tag="music-auto-refresh")
            if errors:
                failure = {"at": now, "failed": errors[:25], "failed_count": len(errors)}
                self._update_status(last_failure=failure)
                key = json.dumps(errors[:25], ensure_ascii=False, sort_keys=True)
                if key != self._last_logged_failure or attempts:
                    _log.warn(f"自动刷新遇到 {len(errors)} 项问题：{errors[0]['error']}",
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
                self._stop.wait(self.interval)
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
