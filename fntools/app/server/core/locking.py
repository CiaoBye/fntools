"""Reentrant process/thread locks with runtime hierarchy enforcement (OPERATIONS -> music_write -> STATE)."""
from __future__ import annotations

import fcntl
import functools
import os
import threading

from . import env

RANK_OPERATIONS, RANK_MUSIC_WRITE, RANK_STATE = 10, 20, 30
_held_local = threading.local()


class LockOrderError(RuntimeError):
    pass


def _thread_held() -> list[tuple[object, str, int]]:
    if (held := getattr(_held_local, "locks", None)) is None:
        held = _held_local.locks = []
    return held


def _check_order(lock_obj: object, name: str, rank: int | None) -> bool:
    held = _thread_held()
    if any(obj is lock_obj for obj, _, _ in held):
        return True
    if rank is not None and (violators := [f"{n}(rank={r})" for _, n, r in held if r >= rank]):
        raise LockOrderError(f"锁顺序违规：当前线程已持有 {', '.join(violators)}，禁止再获取 {name}(rank={rank})")
    return False


def _push_held(lock_obj: object, name: str, rank: int | None) -> None:
    if rank is not None:
        _thread_held().append((lock_obj, name, rank))


def _pop_held(lock_obj: object, rank: int | None) -> None:
    if rank is not None:
        held = _thread_held()
        for i in range(len(held) - 1, -1, -1):
            if held[i][0] is lock_obj:
                held.pop(i)
                return


class OrderedRLock:
    def __init__(self, name: str, *, rank: int):
        self.name, self.rank, self._lock, self._depths = name, rank, threading.RLock(), threading.local()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        reentrant = _check_order(self, self.name, self.rank)
        if not (self._lock.acquire(blocking, timeout) if timeout != -1 else self._lock.acquire(blocking)):
            return False
        depth = getattr(self._depths, "n", 0)
        if depth == 0 and not reentrant:
            _push_held(self, self.name, self.rank)
        self._depths.n = depth + 1
        return True

    def release(self) -> None:
        depth = getattr(self._depths, "n", 0)
        if depth <= 0:
            self._lock.release()
            return
        self._depths.n = depth - 1
        try:
            if self._depths.n == 0:
                _pop_held(self, self.rank)
        finally:
            self._lock.release()

    def __enter__(self): self.acquire(); return self
    def __exit__(self, *exc): self.release()


class FileLock:
    def __init__(self, name: str, *, rank: int | None = None):
        self.name, self.rank, self._thread_lock, self._depth, self._fd = name, rank, threading.RLock(), 0, None

    def _acquire(self, *, blocking: bool = True) -> bool:
        reentrant = _check_order(self, self.name, self.rank)
        if not self._thread_lock.acquire(blocking=blocking):
            return False
        try:
            if self._depth == 0:
                env.DATA_ROOT.mkdir(parents=True, exist_ok=True)
                fd = os.open(env.DATA_ROOT / self.name, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                except BlockingIOError:
                    os.close(fd)
                    self._thread_lock.release()
                    return False
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            self._depth += 1
            if self._depth == 1 and not reentrant:
                _push_held(self, self.name, self.rank)
            return True
        except BaseException:
            self._thread_lock.release()
            raise

    def try_acquire(self) -> bool: return self._acquire(blocking=False)
    def release(self) -> None: self.__exit__(None, None, None)
    def __enter__(self): self._acquire(blocking=True); return self

    def __exit__(self, *exc):
        try:
            self._depth -= 1
            if self._depth == 0:
                _pop_held(self, self.rank)
                fd, self._fd = self._fd, None
                try: fcntl.flock(fd, fcntl.LOCK_UN)
                finally: os.close(fd)
        finally:
            self._thread_lock.release()

    def is_busy(self) -> bool:
        if not self._thread_lock.acquire(blocking=False):
            return True
        try:
            if self._depth > 0:
                return True
            env.DATA_ROOT.mkdir(parents=True, exist_ok=True)
            fd = os.open(env.DATA_ROOT / self.name, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
            finally:
                os.close(fd)
        finally:
            self._thread_lock.release()


OPERATIONS = FileLock("operations.lock", rank=RANK_OPERATIONS)
STATE = FileLock("state.lock", rank=RANK_STATE)


def operation_locked(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        with OPERATIONS:
            return fn(*args, **kwargs)
    return wrapped
