"""FnTools 测试公共夹具：临时数据环境、最小合法图片与 SQLite 构造器。"""
from __future__ import annotations

import os
import sqlite3
import struct
import sys
import tempfile
import threading
import zlib
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

TESTS_DIR = Path(__file__).resolve().parent
FNTOOLS_DIR = TESTS_DIR.parent
SERVER_DIR = FNTOOLS_DIR / "app" / "server"
UI_DIR = FNTOOLS_DIR / "app" / "ui"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


@contextmanager
def isolated_env(prefix: str = "fntools-test-") -> Iterator[Path]:
    """重定向 env/store/backup/server 的全部路径到独立临时目录并自动恢复。"""
    from core import backup, env, store
    import server as srv

    old_env = {k: getattr(env, k) for k in ("DATA_ROOT", "BACKUP_DIR", "LOG_DIR", "CONFIG_FILE", "STATE_FILE", "PID_FILE", "AUDIT_LOG", "APP_LOG", "DATA_ROOT_DRIFTED", "DATA_DRIFT")}
    old_store = (store.CONFIG.path, store.STATE.path, store.CONFIG.read_error, store.STATE.read_error)
    old_srv = (srv.ADMIN_TOKEN_FILE, srv.AUTH_POLICY_SENTINEL, srv.SESSION_REVOKE_FILE)
    with tempfile.TemporaryDirectory(prefix=prefix) as td:
        root = Path(td)
        env.DATA_ROOT = root
        env.BACKUP_DIR = root / "backups"
        env.LOG_DIR = root / "logs"
        env.CONFIG_FILE = root / "config.json"
        env.STATE_FILE = root / "state.json"
        env.PID_FILE = root / "app.pid"
        env.AUDIT_LOG = env.LOG_DIR / "audit.log"
        env.APP_LOG = env.LOG_DIR / "app.log"
        env.DATA_ROOT_DRIFTED = False
        env.DATA_DRIFT = False
        store.CONFIG.path = env.CONFIG_FILE
        store.STATE.path = env.STATE_FILE
        store.CONFIG.read_error = store.STATE.read_error = ""
        store.CONFIG._cache_key = store.STATE._cache_key = None
        store.CONFIG._cache_data = store.STATE._cache_data = None
        srv.ADMIN_TOKEN_FILE = root / "admin_token"
        srv.AUTH_POLICY_SENTINEL = root / ".auth_required"
        srv.SESSION_REVOKE_FILE = root / "revoked_sessions.json"
        backup._RECORD_CACHE.clear()
        env.ensure_dirs()
        try:
            yield root
        finally:
            for k, v in old_env.items():
                setattr(env, k, v)
            store.CONFIG.path, store.STATE.path, store.CONFIG.read_error, store.STATE.read_error = old_store
            store.CONFIG._cache_key = store.STATE._cache_key = None
            store.CONFIG._cache_data = store.STATE._cache_data = None
            srv.ADMIN_TOKEN_FILE, srv.AUTH_POLICY_SENTINEL, srv.SESSION_REVOKE_FILE = old_srv
            backup._RECORD_CACHE.clear()


def make_png(w: int = 8, h: int = 8, rgba: tuple[int, int, int, int] = (20, 120, 220, 255)) -> bytes:
    """构造结构完整、通过 png_problem() 校验的合法 RGBA PNG。"""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    row = b"\x00" + bytes(rgba) * w
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(row * h)) + chunk(b"IEND", b"")


def make_jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xc0\x00\x0b\x08\x00\x08\x00\x08\x01\x01\x11\x00\xff\xd9"


def make_bmp_ico(w: int = 16, h: int = 16, bpp: int = 32) -> bytes:
    """构造标准未压缩 32-bit BGRA BMP 内嵌 .ico。"""
    row = b"\x10\x20\x30\xff" * w
    xor_bytes = row * h
    and_stride = ((w + 31) // 32) * 4
    and_bytes = b"\x00" * (and_stride * h)
    bih = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, bpp, 0, len(xor_bytes), 0, 0, 0, 0)
    dib = bih + xor_bytes + and_bytes
    hdr = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", w % 256, h % 256, 0, 0, 1, bpp, len(dib), 22)
    return hdr + entry + dib


def make_music_db(db_path: Path) -> Path:
    """创建贴近飞牛音乐 1.1.19 结构的测试 SQLite 数据库。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE artist (id INTEGER PRIMARY KEY, guid TEXT, name TEXT, cover_guid TEXT, updated_at TEXT);
        CREATE TABLE album (id INTEGER PRIMARY KEY, guid TEXT, name TEXT, cover_guid TEXT, release_year INTEGER);
        CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT, duration INTEGER DEFAULT 180, bitrate INTEGER DEFAULT 320);
        CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT, album_id INTEGER, audio_file_id INTEGER, path TEXT, release_year INTEGER,
                            year INTEGER, cover_guid TEXT, lyric_id INTEGER, is_cue INTEGER DEFAULT 0, updated_at TEXT, created_at TEXT);
        CREATE TABLE genre (id INTEGER PRIMARY KEY, guid TEXT, name TEXT);
        CREATE TABLE track_artist (track_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0);
        CREATE TABLE album_artist (album_id INTEGER, artist_id INTEGER, artist_order INTEGER DEFAULT 0);
        CREATE TABLE cover (id INTEGER PRIMARY KEY, guid TEXT, path TEXT, hash TEXT, updated_at TEXT);
        CREATE TABLE lyric (id INTEGER PRIMARY KEY, guid TEXT, path TEXT, content TEXT, source TEXT, type INTEGER DEFAULT 0,
                            offset INTEGER DEFAULT 0, updated_at TEXT);
        CREATE TABLE user (id INTEGER PRIMARY KEY, username TEXT, role TEXT, status TEXT);
        CREATE TABLE user_token (id INTEGER PRIMARY KEY, user_id INTEGER, token TEXT, expired_at TEXT, updated_at TEXT);
    """)
    conn.commit()
    conn.close()
    return db_path


@contextmanager
def local_http_server(handler_cls: type[BaseHTTPRequestHandler]) -> Iterator[tuple[ThreadingHTTPServer, str]]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t.start()
    try:
        yield httpd, f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=2)
