"""HTTP 排空及常驻 Worker 协调。"""

from __future__ import annotations

import socket
import threading
import time
from http.server import ThreadingHTTPServer

from core import log as _log
from core import patch as _patch
from core import store as _store


class FnToolsHTTPServer(ThreadingHTTPServer):
    """限制连接数，并让已开始处理的请求在停机时完成。"""

    daemon_threads = False
    block_on_close = False
    max_connections = 64
    drain_timeout = 10.0

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(self.max_connections)
        self._requests = threading.Condition()
        self._connections: set[socket.socket] = set()
        self._active: set[socket.socket] = set()
        self.stopping = False
        self.stop_event = threading.Event()
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            _log.warn(f"并发连接已达上限 {self.max_connections}，拒绝 {client_address[0]}", tag="http")
            self.shutdown_request(request)
            return
        with self._requests:
            self._connections.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release_connection(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release_connection(request)

    def _release_connection(self, request: socket.socket) -> None:
        with self._requests:
            self._connections.discard(request)
        self._slots.release()

    def begin_request(self, request: socket.socket) -> bool:
        with self._requests:
            if self.stopping:
                return False
            self._active.add(request)
            return True

    def end_request(self, request: socket.socket) -> None:
        with self._requests:
            self._active.remove(request)
            self._requests.notify_all()

    def service_actions(self) -> None:
        if self.stopping and not self.stop_event.is_set():
            self.stop_event.set()
            threading.Thread(target=self._drain, daemon=True, name="fntools-http-drain").start()

    def _drain(self) -> None:
        with self._requests:
            drained = self._requests.wait_for(lambda: not self._active, timeout=self.drain_timeout)
        if not drained:
            _log.warn("HTTP 排空超时，关闭监听端口，已进入处理的请求继续收尾", tag="http")
        self.shutdown()

    def server_close(self) -> None:
        self.stopping = True
        self.stop_event.set()
        with self._requests:
            for connection in self._connections - self._active:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()


def reconcile_workers(stop: threading.Event) -> None:
    """每轮读取最新的期望状态，并按需启停常驻 Worker。"""
    for p in _patch.all_patches():
        if stop.is_set():
            break
        reconcile = getattr(p, "reconcile_worker", None)
        if callable(reconcile):
            try:
                reconcile(_patch.build_ctx(p, with_backup=False))
            except Exception as exc:
                _log.error(f"补丁 {p.meta.id} Worker 协调失败：{exc}", tag="health")


def _check_enabled_patches(stop: threading.Event) -> None:
    for p in _patch.all_patches():
        if stop.is_set():
            break
        pid = p.meta.id
        try:
            if not _store.patch_state(pid).get("enabled"):
                continue
            status = _patch.status_of(p)
            with _store.STATE_LOCK:
                state = _store.patch_state(pid)
                if not state.get("enabled"):
                    continue
                if status.enabled and status.healthy is not False:
                    if state.get("degraded"):
                        _store.set_patch_state(pid, degraded=False, degraded_reason="")
                    continue
                if state.get("degraded"):
                    continue
                reason = status.message or "补丁似乎已失效（可能被系统或应用升级覆盖）"
                _store.set_patch_state(pid, degraded=True, degraded_reason=reason,
                                       degraded_at=time.strftime("%Y-%m-%d %H:%M:%S"))
            _log.warn(f"补丁 {pid} 已失效：{reason}", tag="health")
            _log.audit("patch.degraded", patch=pid, result="warn", detail=reason)
        except Exception as exc:
            _log.error(f"健康检查 {pid} 失败：{exc}")


def worker_loop(stop: threading.Event, interval: float = 2.0) -> None:
    while not stop.wait(interval):
        reconcile_workers(stop)


def health_loop(interval: int = 300, *, stop: threading.Event | None = None) -> None:
    stop = stop or threading.Event()
    while not stop.wait(interval):
        _check_enabled_patches(stop)
