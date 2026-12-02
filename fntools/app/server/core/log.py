"""统一日志：应用日志 + 审计日志。

审计日志用于回答"这个工具到底对我的系统做了什么" —— 每一次写操作、
每一次补丁启停、每一次回滚都会留下可追溯的记录。
"""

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
_MAX_LOG_BYTES = 5 * 1024 * 1024
_TAIL_BLOCK_BYTES = 8192
_append_warned = False


def _ts() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _append(path: Path, line: str) -> None:
    global _append_warned
    data = (line + "\n").encode("utf-8")
    with _LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # 服务与 CLI 共用日志，独立锁文件在轮转时保持同一 inode。
            with (path.parent / ".logs.lock").open("ab") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    size = path.stat().st_size
                except FileNotFoundError:
                    size = 0
                if size and size + len(data) > _MAX_LOG_BYTES:
                    path.replace(path.with_name(path.name + ".1"))
                with path.open("ab") as fh:
                    fh.write(data)
        except OSError as exc:
            if not _append_warned:
                _append_warned = True
                try:
                    print(f"FnTools 日志写入失败（{path.name}）：{exc}", file=sys.stderr)
                except OSError:
                    pass


def info(msg: str, *, tag: str = "core") -> None:
    _append(env.APP_LOG, f"[{_ts()}] [INFO] [{tag}] {msg}")


def warn(msg: str, *, tag: str = "core") -> None:
    _append(env.APP_LOG, f"[{_ts()}] [WARN] [{tag}] {msg}")


def error(msg: str, *, tag: str = "core") -> None:
    _append(env.APP_LOG, f"[{_ts()}] [ERROR] [{tag}] {msg}")


def audit(action: str, *, patch: str = "-", detail: str = "", result: str = "ok") -> None:
    """写入审计日志（JSON Lines，便于程序化读取）。"""
    record = {
        "ts": _ts(),
        "action": action,
        "patch": patch,
        "result": result,
        "detail": detail,
        "user": env.RUN_USER,
        "pid": os.getpid(),
    }
    _append(env.AUDIT_LOG, json.dumps(record, ensure_ascii=False))


def tail(path: Path, lines: int = 200) -> list[str]:
    """读取文件末尾若干行（供面板展示）。"""
    if lines <= 0:
        return []
    try:
        with path.open("rb") as fh:
            pos = fh.seek(0, os.SEEK_END)
            blocks = []
            remaining = lines
            next_starts_lf = False
            while pos and remaining > 0:
                size = min(pos, _TAIL_BLOCK_BYTES)
                pos -= size
                fh.seek(pos)
                block = fh.read(size)
                if not blocks and block.endswith((b"\r", b"\n")):
                    remaining += 1
                blocks.append(block)
                remaining -= block.count(b"\n") + block.count(b"\r") - block.count(b"\r\n")
                if next_starts_lf and block.endswith(b"\r"):
                    remaining += 1
                next_starts_lf = block.startswith(b"\n")
        if not blocks:
            return []
        data = b"".join(reversed(blocks)).replace(b"\r\n", b"\n").replace(b"\r", b"\n").removesuffix(b"\n")
        return [line.decode("utf-8", errors="replace") for line in data.rsplit(b"\n", lines)[-lines:]]
    except OSError:
        return []
