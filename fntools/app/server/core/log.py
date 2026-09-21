"""统一日志：应用日志 + 审计日志。

审计日志用于回答"这个工具到底对我的系统做了什么" —— 每一次写操作、
每一次补丁启停、每一次回滚都会留下可追溯的记录。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import threading
from pathlib import Path

from . import env

_LOCK = threading.Lock()


def _ts() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _append(path: Path, line: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError:
        # 日志失败绝不能影响主流程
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
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            data = fh.readlines()
        return [ln.rstrip("\n") for ln in data[-lines:]]
    except OSError:
        return []
