"""Reentrant process/thread locks. Acquire operations before state, never the reverse."""

from __future__ import annotations

import fcntl
import functools
import os
import threading

from . import env


class FileLock:
    def __init__(self, name: str):
        self.name = name
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._fd = None

    def __enter__(self):
        self._thread_lock.acquire()
        try:
            if self._depth == 0:
                env.DATA_ROOT.mkdir(parents=True, exist_ok=True)
                fd = os.open(env.DATA_ROOT / self.name, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            self._depth += 1
            return self
        except BaseException:
            self._thread_lock.release()
            raise

    def __exit__(self, *exc):
        try:
            self._depth -= 1
            if self._depth == 0:
                fd, self._fd = self._fd, None
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        finally:
            self._thread_lock.release()


OPERATIONS = FileLock("operations.lock")
STATE = FileLock("state.lock")


def operation_locked(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        with OPERATIONS:
            return fn(*args, **kwargs)
    return wrapped
