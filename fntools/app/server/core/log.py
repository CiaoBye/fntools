"""统一日志：应用日志 + 审计日志。"""
from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import sys
import threading
from pathlib import Path

from . import env

_LOCK = threading.Lock()
_MAX_LOG_BYTES, _TAIL_BLOCK_BYTES, _append_warned = 5 * 1024 * 1024, 8192, False


def _ts() -> str: return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _append(path: Path, line: str) -> None:
    global _append_warned
    data = (line + "\n").encode("utf-8")
    with _LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with (path.parent / ".logs.lock").open("ab") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try: size = path.stat().st_size
                except FileNotFoundError: size = 0
                if size and size + len(data) > _MAX_LOG_BYTES:
                    path.replace(path.with_name(path.name + ".1"))
                with path.open("ab") as fh:
                    fh.write(data)
        except OSError as exc:
            if not _append_warned:
                _append_warned = True
                try: print(f"FnTools 日志写入失败（{path.name}）：{exc}", file=sys.stderr)
                except OSError: pass


def info(msg: str, *, tag: str = "core") -> None: _append(env.APP_LOG, f"[{_ts()}] [INFO] [{tag}] {msg}")
def warn(msg: str, *, tag: str = "core") -> None: _append(env.APP_LOG, f"[{_ts()}] [WARN] [{tag}] {msg}")
def error(msg: str, *, tag: str = "core") -> None: _append(env.APP_LOG, f"[{_ts()}] [ERROR] [{tag}] {msg}")


def audit(action: str, *, patch: str = "-", detail: str = "", result: str = "ok") -> None:
    _append(env.AUDIT_LOG, json.dumps({"ts": _ts(), "action": action, "patch": patch, "result": result,
                                       "detail": detail, "user": env.RUN_USER, "pid": os.getpid()}, ensure_ascii=False))


def tail(path: Path, lines: int = 200) -> list[str]:
    if lines <= 0:
        return []
    try:
        with path.open("rb") as fh:
            pos, blocks, remaining, next_lf = fh.seek(0, os.SEEK_END), [], lines, False
            while pos and remaining > 0:
                size = min(pos, _TAIL_BLOCK_BYTES)
                pos -= size; fh.seek(pos)
                block = fh.read(size)
                if not blocks and block.endswith((b"\r", b"\n")): remaining += 1
                blocks.append(block)
                remaining -= block.count(b"\n") + block.count(b"\r") - block.count(b"\r\n")
                if next_lf and block.endswith(b"\r"): remaining += 1
                next_lf = block.startswith(b"\n")
        if not blocks:
            return []
        data = b"".join(reversed(blocks)).replace(b"\r\n", b"\n").replace(b"\r", b"\n").removesuffix(b"\n")
        return [ln.decode("utf-8", errors="replace") for ln in data.rsplit(b"\n", lines)[-lines:]]
    except OSError:
        return []
