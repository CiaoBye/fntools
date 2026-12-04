"""Reentrant process/thread locks with runtime hierarchy enforcement.

Global lock order (enforced at runtime via LockOrderError):
  OPERATIONS (rank 10) -> music_write (rank 20) -> STATE (rank 30)
"""

from __future__ import annotations

import fcntl
import functools
import os
import threading

from . import env

RANK_OPERATIONS = 10
RANK_MUSIC_WRITE = 20
RANK_STATE = 30

_held_local = threading.local()


class LockOrderError(RuntimeError):
    """Raised when a thread attempts to acquire locks against the global hierarchy."""


def _thread_held() -> list[tuple[object, str, int]]:
    held = getattr(_held_local, "locks", None)
    if held is None:
        held = []
        _held_local.locks = held
    return held


def _check_order(lock_obj: object, name: str, rank: int | None) -> bool:
    """Validate lock order before acquiring. Returns True if already held by this thread."""
    held = _thread_held()
    if any(obj is lock_obj for obj, _, _ in held):
        return True
    if rank is not None:
        violators = [f"{n}(rank={r})" for _, n, r in held if r >= rank]
        if violators:
            raise LockOrderError(
                f"锁顺序违规：当前线程已持有 {', '.join(violators)}，禁止再获取 {name}(rank={rank})"
            )
    return False


def _push_held(lock_obj: object, name: str, rank: int | None) -> None:
    if rank is not None:
        _thread_held().append((lock_obj, name, rank))


def _pop_held(lock_obj: object, rank: int | None) -> None:
    if rank is None:
        return
    held = _thread_held()
    for i in range(len(held) - 1, -1, -1):
        if held[i][0] is lock_obj:
            held.pop(i)
            return


class OrderedRLock:
    """Reentrant thread lock participating in the global lock hierarchy."""

    def __init__(self, name: str, *, rank: int):
        self.name = name
        self.rank = rank
        self._lock = threading.RLock()
        self._depths = threading.local()

    def _get_depth(self) -> int:
        return getattr(self._depths, "n", 0)

    def _set_depth(self, n: int) -> None:
        self._depths.n = n

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        reentrant = _check_order(self, self.name, self.rank)
        acquired = self._lock.acquire(blocking, timeout) if timeout != -1 else self._lock.acquire(blocking)
        if not acquired:
            return False
        depth = self._get_depth()
        if depth == 0 and not reentrant:
            _push_held(self, self.name, self.rank)
        self._set_depth(depth + 1)
        return True

    def release(self) -> None:
        depth = self._get_depth()
        if depth <= 0:
            self._lock.release()
            return
        new_depth = depth - 1
        self._set_depth(new_depth)
        try:
            if new_depth == 0:
                _pop_held(self, self.rank)
        finally:
            self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class FileLock:
    def __init__(self, name: str, *, rank: int | None = None):
        self.name = name
        self.rank = rank
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._fd = None

    def __enter__(self):
        reentrant = _check_order(self, self.name, self.rank)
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
            if self._depth == 1 and not reentrant:
                _push_held(self, self.name, self.rank)
            return self
        except BaseException:
            self._thread_lock.release()
            raise

    def __exit__(self, *exc):
        try:
            self._depth -= 1
            if self._depth == 0:
                _pop_held(self, self.rank)
                fd, self._fd = self._fd, None
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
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
