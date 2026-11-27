"""Refresh existing local lyrics without recreating tracks or lyric identities.

Journals are JSON compatible; plans also expose raw values for internal callers.
Only source 1/2 content is changed; absent,
empty, ambiguous or unsupported sources are reported and kept intact.
"""
from __future__ import annotations

import base64
import codecs
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import uuid

MAX_CONTENT_BYTES = 1024 * 1024
_GUID = re.compile(r"[0-9a-f]{32}\Z")
_VERSION = 1


class LyricsRefreshError(ValueError):
    pass


def _value(value):
    if isinstance(value, bytes):
        return {"type": "blob", "base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, str):
        return {"type": "text", "base64": base64.b64encode(value.encode("utf-8")).decode("ascii")}
    raise LyricsRefreshError("歌词存储类型未知，保留原值")


def _unvalue(value):
    raw = base64.b64decode(value["base64"], validate=True)
    if len(raw) > MAX_CONTENT_BYTES:
        raise LyricsRefreshError("歌词超过 1 MiB")
    if value["type"] == "blob":
        return raw
    if value["type"] == "text":
        return raw.decode("utf-8", errors="strict")
    raise LyricsRefreshError("歌词备份类型未知")


def _decode(value):
    if isinstance(value, str):
        text = value.lstrip("\ufeff")
    elif isinstance(value, bytes):
        if len(value) > MAX_CONTENT_BYTES:
            raise LyricsRefreshError("歌词超过 1 MiB")
        if value.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            text = value.decode("utf-16", errors="strict")
        else:
            text = value.decode("utf-8-sig", errors="strict")
    else:
        raise LyricsRefreshError("歌词内容类型不支持")
    raw = text.strip().encode("utf-8", errors="strict")
    if len(raw) > MAX_CONTENT_BYTES:
        raise LyricsRefreshError("歌词超过 1 MiB")
    if not raw:
        raise LyricsRefreshError("歌词为空，暂不支持删除，保留原歌词")
    return raw


def _stat_signature(info):
    if not stat.S_ISREG(info.st_mode):
        raise LyricsRefreshError("歌词或音频路径不是文件")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _signature(path):
    return _stat_signature(Path(path).stat())


class LocalLyricsStore:
    def __init__(self, db_path, lyric_root, backup_dir):
        self.db_path = Path(db_path).resolve()
        self.lyric_root = Path(lyric_root).resolve()
        self.backup_dir = Path(backup_dir).resolve()

    file_signature = staticmethod(_signature)

    @staticmethod
    def _connect(path, readonly=False):
        # mode=rw is intentional: never silently create a missing official DB.
        mode = "ro" if readonly else "rw"
        conn = sqlite3.connect(Path(path).as_uri() + "?mode=" + mode,
                               uri=True, timeout=10, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=10000")
            return conn
        except Exception:
            conn.close()
            raise

    @staticmethod
    def _schema(conn, table, columns, optional=None):
        info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        actual = {r["name"]: (r["type"].upper(), r["pk"]) for r in info}
        # 新版飞牛音乐会追加列（如 1.1.19 的 lyric.path）；只接受已知的可选列，
        # 其余任何差异仍视为不兼容。
        for name, spec in (optional or {}).items():
            if actual.get(name) == spec:
                del actual[name]
        if actual != columns:
            raise LyricsRefreshError(f"{table} 表结构不兼容，未写入")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                        (table,)).fetchone():
            raise LyricsRefreshError(f"{table} 存在未知触发器，未写入")

    @classmethod
    def _main_schema(cls, conn):
        cls._schema(conn, "lyric", {
            "id": ("INTEGER", 1), "guid": ("TEXT", 0), "track_id": ("INTEGER", 0),
            "source": ("INTEGER", 0), "stored_guid": ("TEXT", 0),
            "created_at": ("DATETIME", 0), "updated_at": ("DATETIME", 0),
        }, optional={"path": ("TEXT", 0)})
        columns = {r["name"]: r["type"].upper() for r in conn.execute('PRAGMA table_info("track")')}
        if columns.get("id") != "INTEGER" or columns.get("guid") != "TEXT" or columns.get("audio_file_id") != "INTEGER":
            raise LyricsRefreshError("track 表结构不兼容")
        audio_columns = {r["name"]: r["type"].upper() for r in conn.execute('PRAGMA table_info("audio_file")')}
        if audio_columns.get("id") != "INTEGER" or audio_columns.get("path") != "TEXT":
            raise LyricsRefreshError("audio_file 表结构不兼容")
        return columns

    def _shard(self, stored_guid):
        if not isinstance(stored_guid, str) or not _GUID.fullmatch(stored_guid):
            raise LyricsRefreshError("歌词 stored_guid 不兼容")
        return self.lyric_root / f"lyric-{int(stored_guid[0], 16):02x}.db"

    def _shard_schema(self, conn):
        self._schema(conn, "lyric_content", {
            "guid": ("TEXT", 1), "content": ("BLOB", 0), "created_at": ("DATETIME", 0),
        })

    @staticmethod
    def _sidecar_paths(audio):
        return [p for p in audio.parent.iterdir()
                if p.suffix.casefold() in (".lrc", ".txt")
                and p.stem.casefold() == audio.stem.casefold() and p.is_file()]

    @classmethod
    def _sidecars(cls, audio):
        return sorted(str(p.parent.resolve() / p.name) for p in cls._sidecar_paths(audio))

    @classmethod
    def _import_candidate(cls, audio_path):
        if not isinstance(audio_path, str) or not Path(audio_path).is_absolute():
            raise LyricsRefreshError("曲目没有有效的音频路径")
        audio = Path(audio_path)
        audio_sig = _signature(audio)
        paths = cls._sidecar_paths(audio)
        if not any(p.suffix.casefold() == ".lrc" for p in paths):
            return None
        if len(paths) != 1:
            raise LyricsRefreshError("同名 LRC/TXT 不唯一")
        sidecar = paths[0]
        if sidecar.is_symlink():
            raise LyricsRefreshError("同名 LRC 是符号链接")

        # Open the regular file itself and avoid blocking if it is replaced with a FIFO.
        with open(sidecar, "rb", opener=lambda path, flags: os.open(
                path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            lyric_sig = _stat_signature(os.fstat(stream.fileno()))
            _decode(stream.read(MAX_CONTENT_BYTES + 1))
            if (lyric_sig != _stat_signature(sidecar.lstat()) or
                    audio_sig != _signature(audio)):
                raise LyricsRefreshError("读取期间歌词或音频文件发生变化")
        return str(sidecar)

    @classmethod
    def list_import_candidates(cls, db_path, *, cursor, limit):
        """Read a bounded page of existing tracks with no indexed lyrics from any source."""
        conn = cls._connect(Path(db_path).resolve(), readonly=True)
        try:
            conn.execute("BEGIN")
            if not {"title", "is_cue"}.issubset(cls._main_schema(conn)):
                raise LyricsRefreshError("track 表缺少识别普通曲目所需的字段")
            rows = conn.execute("""
                SELECT t.id, t.guid, t.title, af.path AS audio_path
                FROM track t
                LEFT JOIN audio_file af ON af.id=t.audio_file_id
                LEFT JOIN lyric l ON l.track_id=t.id
                WHERE t.id>? AND t.is_cue=0 AND l.track_id IS NULL
                ORDER BY t.id LIMIT ?
            """, (cursor, limit + 1)).fetchall()
        finally:
            conn.close()

        page = rows[:limit]
        items, issues = [], []
        for row in page:
            track = {key: row[key] for key in ("guid", "title", "audio_path")}
            try:
                lyric_path = cls._import_candidate(track["audio_path"])
            except UnicodeError:
                issues.append({**track, "reason": "LRC 编码无法识别"})
            except (OSError, ValueError) as exc:
                issues.append({**track, "reason": str(exc)})
            else:
                if lyric_path is not None:
                    items.append({**track, "lyric_path": lyric_path})
        return {"checked": len(page), "items": items, "issues": issues,
                "next_cursor": page[-1]["id"] if len(rows) > limit else None}

    def _identity(self, conn, change):
        columns = {r["name"] for r in conn.execute('PRAGMA table_info("track")')}
        if "is_cue" in columns:
            cue = conn.execute("SELECT is_cue FROM track WHERE id=?", (change["track_id"],)).fetchone()
            if cue and cue["is_cue"]:
                raise LyricsRefreshError("CUE 子曲目暂不支持按整文件刷新")
        rows = conn.execute("SELECT id,guid,track_id,source,stored_guid FROM lyric WHERE id=?",
                            (change["id"],)).fetchall()
        expected = {k: change[k] for k in ("id", "guid", "track_id", "source", "stored_guid")}
        if len(rows) != 1 or dict(rows[0]) != expected or change["source"] not in (1, 2):
            raise LyricsRefreshError("歌词记录身份已变化，未覆盖")
        if "path" in {r["name"] for r in conn.execute('PRAGMA table_info("lyric")')}:
            # 飞牛音乐 1.1.19 起记录外置歌词的文件路径；有值时必须就是要写入的那份文件。
            path = conn.execute("SELECT path FROM lyric WHERE id=?", (change["id"],)).fetchone()["path"]
            sidecar = change.get("sidecar_path")
            if path and change["source"] == 2 and (
                    not sidecar or os.path.realpath(path) != os.path.realpath(sidecar)):
                raise LyricsRefreshError("外置歌词记录指向的文件与同名 LRC/TXT 不一致，未覆盖")
        tracks = conn.execute("SELECT id FROM track WHERE guid=?", (change["track_guid"],)).fetchall()
        if len(tracks) != 1 or tracks[0]["id"] != change["track_id"]:
            raise LyricsRefreshError("曲目身份已变化，未覆盖")
        paths = conn.execute("SELECT af.path FROM track t JOIN audio_file af ON af.id=t.audio_file_id WHERE t.id=?",
                             (change["track_id"],)).fetchall()
        if len(paths) != 1 or paths[0]["path"] != change["audio_path"]:
            raise LyricsRefreshError("曲目音频关联已变化，未覆盖")
        if conn.execute("SELECT count(*) FROM lyric WHERE track_id=? AND source=?",
                        (change["track_id"], change["source"])).fetchone()[0] != 1:
            raise LyricsRefreshError("同一来源有多个歌词记录，未覆盖")
        if conn.execute("SELECT count(*) FROM lyric WHERE stored_guid=?",
                        (change["stored_guid"],)).fetchone()[0] != 1:
            raise LyricsRefreshError("歌词存储被多个记录共用，未覆盖")
        self._shard(change["stored_guid"])

    def inspect(self, track_guid, audio_path, embedded_lyrics=None, audio_signature=None):
        """Read-only plan: changes contain identities, typed old/new values and stats."""
        plan = {"version": _VERSION, "db_path": str(self.db_path),
                "lyric_root": str(self.lyric_root), "track_guid": track_guid,
                "audio_path": str(Path(audio_path).absolute()), "changes": [], "issues": []}
        issues = plan["issues"]
        main = None
        try:
            audio = Path(plan["audio_path"])
            plan["audio_signature"] = list(audio_signature) if audio_signature is not None else _signature(audio)
            if plan["audio_signature"] != _signature(audio):
                raise LyricsRefreshError("音频文件在标签读取后已变化，请重新检测")
            plan["sidecars"] = self._sidecars(audio)
            main = self._connect(self.db_path, readonly=True)
            main.execute("BEGIN")
            self._main_schema(main)
            tracks = main.execute("SELECT id FROM track WHERE guid=?", (track_guid,)).fetchall()
            if len(tracks) != 1:
                raise LyricsRefreshError("曲目不存在或身份不唯一")
            track_id = tracks[0]["id"]
            rows = [dict(r) for r in main.execute(
                "SELECT id,guid,track_id,source,stored_guid FROM lyric WHERE track_id=? AND source IN (1,2)",
                (track_id,))]
            for source in (1, 2):
                source_rows = [r for r in rows if r["source"] == source]
                label = "内嵌歌词" if source == 1 else "外置歌词"
                try:
                    if len(source_rows) > 1:
                        raise LyricsRefreshError("同一来源有多个歌词记录，未覆盖")
                    sidecar = None
                    if source == 1:
                        if embedded_lyrics is None or embedded_lyrics == "" or embedded_lyrics == b"":
                            if source_rows:
                                raise LyricsRefreshError("未读取到歌词，保留原歌词")
                            continue
                        new = _decode(embedded_lyrics)
                    else:
                        paths = plan["sidecars"]
                        if not paths:
                            if source_rows:
                                raise LyricsRefreshError("未找到同名 LRC/TXT，保留原歌词")
                            continue
                        if len(paths) != 1:
                            raise LyricsRefreshError("同名 LRC/TXT 不唯一，未覆盖")
                        sidecar = paths[0]
                        sidecar_path = Path(sidecar)
                        if sidecar_path.is_symlink():
                            raise LyricsRefreshError("同名 LRC/TXT 是符号链接，未覆盖")
                        sig = _stat_signature(sidecar_path.lstat())
                        with open(sidecar_path, "rb", opener=lambda path, flags: os.open(
                                path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
                            if sig != _stat_signature(os.fstat(stream.fileno())):
                                raise LyricsRefreshError("读取期间文件发生变化")
                            new = _decode(stream.read(MAX_CONTENT_BYTES + 1))
                        if sig != _stat_signature(sidecar_path.lstat()):
                            raise LyricsRefreshError("读取期间文件发生变化")
                    if not source_rows:
                        raise LyricsRefreshError("存在新歌词但没有对应来源记录，暂不支持新增")
                    change = dict(source_rows[0], track_guid=track_guid, audio_path=plan["audio_path"])
                    if sidecar:
                        change["sidecar_path"] = sidecar
                    self._identity(main, change)
                    shard = self._connect(self._shard(change["stored_guid"]), readonly=True)
                    try:
                        self._shard_schema(shard)
                        stored = shard.execute("SELECT content FROM lyric_content WHERE guid=?",
                                               (change["stored_guid"],)).fetchone()
                        if stored is None:
                            raise LyricsRefreshError("歌词内容记录缺失，未写入")
                        old = stored["content"]
                        old_encoded = _value(old)
                        _unvalue(old_encoded)
                    finally:
                        shard.close()
                    old_bytes = old if isinstance(old, bytes) else old.encode("utf-8")
                    if old_bytes == new:
                        continue
                    change.update(old=old_encoded, new=_value(new),
                                  old_bytes=len(old_bytes), new_bytes=len(new),
                                  old_content=old, new_content=new, field=label,
                                  db=f"{len(old_bytes)} 字节", file=f"{len(new)} 字节")
                    if sidecar:
                        change.update(sidecar_path=sidecar, sidecar_signature=sig)
                    plan["changes"].append(change)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    issues.append(f"{label}：{exc}")
            if plan["audio_signature"] != _signature(audio):
                raise LyricsRefreshError("读取期间音频文件发生变化")
        except (OSError, ValueError, sqlite3.Error) as exc:
            plan["changes"] = []
            issues.append(str(exc))
        finally:
            if main is not None:
                main.close()
        return plan

    def _check_plan(self, plan, check_files):
        if (plan.get("version") != _VERSION or plan.get("db_path") != str(self.db_path)
                or plan.get("lyric_root") != str(self.lyric_root)):
            raise LyricsRefreshError("歌词计划或备份与当前数据库不匹配")
        ids = set()
        guids = set()
        for change in plan["changes"]:
            if change["id"] in ids or change["stored_guid"] in guids:
                raise LyricsRefreshError("歌词计划存在重复记录")
            ids.add(change["id"])
            guids.add(change["stored_guid"])
            _unvalue(change["old"])
            _unvalue(change["new"])
        if check_files:
            audio = Path(plan["audio_path"])
            if _signature(audio) != plan["audio_signature"] or self._sidecars(audio) != plan["sidecars"]:
                raise LyricsRefreshError("音频或外置歌词文件已变化，请重新检测")
            for change in plan["changes"]:
                if "sidecar_path" in change and _signature(change["sidecar_path"]) != change["sidecar_signature"]:
                    raise LyricsRefreshError("外置歌词文件已变化，请重新检测")

    def _backup(self, plan):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        path = self.backup_dir / f"music-lyrics-{uuid.uuid4().hex}.json"
        journal = dict(plan, changes=[{k: v for k, v in c.items()
                                           if k not in ("old_content", "new_content")}
                                      for c in plan["changes"]])
        data = json.dumps(journal, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            dir_fd = os.open(self.backup_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            # An incomplete journal is never accepted as a successful backup.
            path.unlink(missing_ok=True)
            raise
        return str(path)

    @staticmethod
    def _write_content(conn, change, before, after):
        old, new = _unvalue(change[before]), _unvalue(change[after])
        cur = conn.execute("UPDATE lyric_content SET content=? WHERE guid=? AND typeof(content)=? AND content=?",
                           (new, change["stored_guid"], change[before]["type"], old))
        if cur.rowcount != 1:
            raise LyricsRefreshError("歌词内容被其他操作修改，未覆盖")

    def _run(self, plan, restoring=False):
        result = {"updated": 0, "issues": list(plan.get("issues", [])), "backup": None}
        main = None
        shards = {}
        committed = []
        pending = []
        before, after = ("new", "old") if restoring else ("old", "new")
        try:
            self._check_plan(plan, check_files=not restoring)
            if not plan["changes"]:
                return result
            # 1. 无写锁下先只读预检主库与各歌词分片，避免在备份 fsync 或等待分片锁期间占住 music.db 写锁
            main = self._connect(self.db_path, readonly=True)
            self._main_schema(main)
            shard_paths: list[Path] = []
            for change in plan["changes"]:
                self._identity(main, change)
                path = self._shard(change["stored_guid"])
                if path not in shards:
                    shards[path] = self._connect(path)
                    shard_paths.append(path)
                self._shard_schema(shards[path])
                stored = shards[path].execute("SELECT content FROM lyric_content WHERE guid=?",
                                              (change["stored_guid"],)).fetchone()
                if stored is None:
                    raise LyricsRefreshError("歌词内容记录缺失，未覆盖")
                current = _value(stored["content"])
                if restoring and current == change["old"]:
                    continue
                if current != change[before]:
                    raise LyricsRefreshError("歌词内容已变化，请重新检测；未覆盖")
            main.close()
            main = None
            # 2. 在零数据库事务锁下完成备份落盘与文件复验
            if not restoring:
                # Backup must reach durable storage before the first content write.
                result["backup"] = self._backup(plan)
                self._check_plan(plan, check_files=True)
            # 3. 先按稳定顺序锁定歌词分片并复验内容；随后仅在最终「主库身份复验 + 分片提交」
            #    这一极短窗口内对 music.db 持 BEGIN IMMEDIATE，彻底消除备份 fsync 阻塞与提交窗口竞态。
            for path in sorted(shard_paths):
                conn = shards[path]
                conn.execute("BEGIN IMMEDIATE")
                self._shard_schema(conn)
            for change in plan["changes"]:
                path = self._shard(change["stored_guid"])
                stored = shards[path].execute("SELECT content FROM lyric_content WHERE guid=?",
                                              (change["stored_guid"],)).fetchone()
                if stored is None:
                    raise LyricsRefreshError("歌词内容记录缺失，未覆盖")
                current = _value(stored["content"])
                if restoring and current == change["old"]:
                    continue  # Journal can include uncommitted/already restored rows.
                if current != change[before]:
                    raise LyricsRefreshError("歌词内容已变化，请重新检测；未覆盖")
                pending.append(change)
            if pending:
                main = self._connect(self.db_path)
                main.execute("BEGIN IMMEDIATE")
                self._main_schema(main)
                for change in pending:
                    self._identity(main, change)
            for path in sorted(shard_paths):
                conn = shards[path]
                group = [c for c in pending if self._shard(c["stored_guid"]) == path]
                for change in group:
                    self._write_content(conn, change, before, after)
                conn.commit()
                committed.extend(group)
            if main is not None:
                if main.in_transaction:
                    main.execute("ROLLBACK")
                main.close()
                main = None
            result["updated"] = len(committed)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            result["issues"].append(f"歌词{'回滚' if restoring else '刷新'}失败：{exc}")
            for conn in shards.values():
                if conn.in_transaction:
                    conn.rollback()
            if main is not None and main.in_transaction:
                try:
                    main.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            recovered = True
            for change in reversed(committed):
                conn = shards[self._shard(change["stored_guid"])]
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    self._write_content(conn, change, after, before)
                    conn.commit()
                except (ValueError, sqlite3.Error) as rollback_exc:
                    conn.rollback()
                    recovered = False
                    result["updated"] += 1
                    result["issues"].append(f"歌词 {change['id']} 补偿失败：{rollback_exc}")
            if committed:
                result["recovered"] = recovered
                result["issues"].append("已恢复本次已写入的歌词" if recovered else "部分歌词未能恢复，请查看逐行备份")
        finally:
            for conn in shards.values():
                conn.close()
            if main is not None:
                if main.in_transaction:
                    try:
                        main.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                main.close()
        return result

    def apply(self, plan):
        """Return updated row count, issues and durable JSON backup path (if written)."""
        return self._run(plan)

    def restore(self, backup):
        """Restore only when both row identities and current new values still match."""
        try:
            with open(backup, "r", encoding="utf-8") as stream:
                plan = json.load(stream)
            result = self._run(plan, restoring=True)
            result["backup"] = str(backup)
            return result
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {"updated": 0, "issues": [f"歌词备份读取失败：{exc}"], "backup": str(backup)}
