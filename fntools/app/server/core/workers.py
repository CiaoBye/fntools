"""Process ownership and persisted cancellation for the server's background workers."""
from __future__ import annotations

import os
import threading
import time

from . import store

_host = False


def set_host(enabled: bool) -> None:
    global _host
    _host = enabled


def is_host() -> bool:
    return _host and os.environ.get("FNTOOLS_DEFER_SYNC") != "1"


class Run(threading.Event):
    def __init__(self, patch_id: str):
        super().__init__()
        self.patch_id = patch_id
        st = store.patch_state(patch_id)
        self.generation, self.activation = st.get("worker_generation"), st.get("worker_activation")

    def matches(self, patch_id: str) -> bool:
        st = store.patch_state(patch_id)
        return bool(patch_id == self.patch_id and not store.STATE.read_error and st.get("enabled") and st.get("worker_generation") == self.generation)

    def wait(self, timeout: float | None = None) -> bool:
        deadline = time.monotonic() + timeout if timeout is not None else None
        while active(self.patch_id, self):
            rem = deadline - time.monotonic() if deadline is not None else 2.0
            if rem <= 0:
                return False
            if super().wait(min(2.0, rem)):
                break
        return True


def active(patch_id: str, stop: threading.Event | None) -> bool:
    if stop is None: return True
    if not isinstance(stop, Run): return not stop.is_set()
    return not stop.is_set() and is_host() and stop.matches(patch_id)


def save_state(patch_id: str, stop: threading.Event | None, **updates) -> None:
    with store.STATE_LOCK:
        if not isinstance(stop, Run) or active(patch_id, stop):
            store.set_patch_state(patch_id, **updates)
