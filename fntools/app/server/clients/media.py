"""飞牛影视（trim.media）客户端。"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import random
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clients import http_ipv4

SIGN_SECRET = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
_OBFUSCATED_KEY = bytes([
    152, 159, 234, 234, 236, 235, 154, 237, 132, 232, 235, 157, 155, 132, 153,
    158, 158, 237, 132, 154, 159, 232, 152, 132, 239, 154, 156, 156, 154, 155,
    157, 236, 157, 155, 154, 158,
])
SIGN_API_KEY = bytes(b ^ 169 for b in _OBFUSCATED_KEY).decode("utf-8")
API_BASE, API_BASE_V2 = "/v/api/v1", "/v/api/v2"
CLIENT_HEADERS = {"X-Trim-Client": "web", "X-Trim-Client-Version": "17914"}
MEDIA_UPLOAD_MAX_BYTES = 5_000_000


def md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _encode_query(params: dict[str, Any]) -> str:
    return "&".join(
        f"{urllib.parse.quote_plus(str(k))}={urllib.parse.quote_plus(str(params[k]))}"
        for k in sorted(params) if params[k] is not None
    ).replace("+", "%20")


@dataclass
class ApiResponse:
    ok: bool
    status: int
    data: Any
    raw: bytes = b""
    error: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "status": self.status, "data": self.data, "error": self.error}


class MediaApiError(RuntimeError):
    pass


def normalize_base(base: str) -> str:
    b = (base or "").strip().rstrip("/")
    if not b:
        return b
    if not b.startswith(("http://", "https://")):
        b = "http://" + b
    for suffix in ("/v/api/v1", "/v/api", "/api/v1", "/api", "/v"):
        if b.endswith(suffix):
            return b[:-len(suffix)].rstrip("/")
    return b


class MediaClient:
    _PHOTO_TYPE = {"Primary": "poster", "Backdrop": "backdrop", "Logo": "logo", "Thumb": "thumb"}
    _CLOUD_PHOTO_TYPE = {
        "Primary": "posters", "poster": "posters", "posters": "posters",
        "Backdrop": "backdrops", "backdrop": "backdrops", "backdrops": "backdrops",
        "Logo": "logos", "logo": "logos", "logos": "logos",
        "Thumb": "thumbs", "thumb": "thumbs", "thumbs": "thumbs",
    }

    def __init__(self, base: str = "http://127.0.0.1:5666", token: str = "", *, timeout: int = 30):
        self.base = normalize_base(base) or "http://127.0.0.1:5666"
        self.token = (token or "").strip()
        self.timeout = timeout

    def credential_kind(self) -> str:
        if not self.token:
            return "none"
        if self.token.lower().startswith("cookie:") or ("=" in self.token and (";" in self.token or re.match(r"^[^=;]+=[^=;]+$", self.token))):
            return "cookie"
        return "token"

    def _auth_headers(self) -> dict[str, str]:
        kind = self.credential_kind()
        if kind == "none":
            return {}
        if kind == "cookie":
            raw = self.token.split(":", 1)[1] if self.token.lower().startswith("cookie:") else self.token
            return {"Cookie": raw.strip()}
        return {"Authorization": self.token}

    def _open_request(self, req: urllib.request.Request):
        return http_ipv4.open_same_origin_request(
            req, timeout=self.timeout, loopback_no_proxy=is_loopback_base(self.base),
            err_cls=MediaApiError, err_msg="飞牛影视请求被跨源重定向，已拒绝",
        )

    @staticmethod
    def _build_authx(pathname: str, payload_hash: str) -> dict[str, str]:
        nonce, ts = str(random.randint(100000, 999999)), str(int(time.time() * 1000))
        sign = md5_hex("_".join([SIGN_SECRET, pathname, nonce, ts, payload_hash, SIGN_API_KEY]))
        return {"authx": f"nonce={nonce}&timestamp={ts}&sign={sign}"}

    def _sign_headers_raw(self, pathname: str, method: str, raw: bytes) -> dict[str, str]:
        return self._build_authx(pathname, hashlib.md5(raw).hexdigest())

    def _sign_headers(self, pathname: str, method: str, payload_text: str) -> dict[str, str]:
        return self._build_authx(pathname, md5_hex(payload_text))

    def request(self, path: str, *, method: str = "GET", body: dict | None = None, query: dict | None = None,
                base: str = API_BASE, raw_body: bytes | None = None, content_type: str | None = None,
                extra_headers: dict | None = None, sign_raw_bytes: bool = False) -> ApiResponse:
        full_path, query = f"{base}{path}", query or {}
        if method.upper() == "GET":
            payload_text = _encode_query(query)
            url, data = f"{self.base}{full_path}" + (f"?{payload_text}" if payload_text else ""), None
        else:
            payload_text = "" if body is None else json.dumps(body, separators=(",", ":"), ensure_ascii=False)
            url, data = f"{self.base}{full_path}", (raw_body if raw_body is not None else payload_text.encode("utf-8"))

        is_mp = bool(content_type and "multipart/form-data" in content_type)
        headers = {"Content-Type": content_type or "application/json", **CLIENT_HEADERS}
        if is_mp and sign_raw_bytes and raw_body is not None:
            headers.update(self._sign_headers_raw(full_path, method, raw_body))
        else:
            headers.update(self._sign_headers(full_path, method, "[object FormData]" if is_mp else payload_text))
        headers.update(self._auth_headers())
        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with self._open_request(req) as resp:
                raw = resp.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    return ApiResponse(ok=False, status=resp.status, data=None, error="响应体超过 16 MB 上限")
                status = resp.status
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(1024 * 1024)
            finally:
                status = exc.code
                exc.close()
        except Exception as exc:
            return ApiResponse(ok=False, status=0, data=None, error=str(exc))

        try:
            data_out = json.loads(raw.decode("utf-8"))
        except ValueError:
            return ApiResponse(ok=False, status=status, data=None, raw=raw, error="影视 API 未返回有效 JSON" if status == 200 else f"HTTP {status}")
        bad_code = isinstance(data_out, dict) and data_out.get("code") not in (0, None)
        err = str(data_out.get("msg") or data_out.get("message") or "") if bad_code else ("" if status == 200 else f"HTTP {status}")
        return ApiResponse(ok=status == 200 and not bad_code, status=status, data=data_out, raw=raw, error=err)

    def login(self, username: str, password: str) -> ApiResponse:
        if not username or not password:
            return ApiResponse(ok=False, status=0, data=None, error="请提供飞牛账号与密码")
        resp = self.request("/user/loginByPassword", method="POST",
                            body={"username": username.strip(), "password": sha256_hex(password)}, base=API_BASE_V2)
        if resp.ok and isinstance(resp.data, dict):
            token = (resp.data.get("data") or {}).get("token")
            if token:
                self.token = token
            else:
                return ApiResponse(ok=False, status=resp.status, data=resp.data, error="登录成功但未返回 token")
        return resp

    def version(self) -> ApiResponse: return self.request("/sys/version")
    def server_info(self) -> ApiResponse: return self.request("/server/info")
    def sys_config(self) -> ApiResponse: return self.request("/sys/config")
    def user_info(self) -> ApiResponse: return self.request("/user/info")
    def libraries(self) -> ApiResponse: return self.request("/item/list", method="POST", body={})
    def item_list(self, **params) -> ApiResponse: return self.request("/item/list", method="POST", body=params)
    def item_info(self, guid: str) -> ApiResponse: return self.request(f"/item/{guid}")
    def get_edit_detail(self, guid: str) -> ApiResponse: return self.request("/item/getEditDetail", method="POST", body={"item_guid": guid})
    def mdb_list(self) -> ApiResponse: return self.request("/mdb/list")
    def mdb_get_poster(self, guid: str) -> ApiResponse: return self.request("/mdb/getPoster", method="POST", body={"guid": guid})
    def save_edit_detail(self, payload: dict) -> ApiResponse: return self.request("/item/saveEditDetail", method="POST", body=payload)
    def refresh_item(self, guid: str, **opts) -> ApiResponse: return self.request("/item/refresh", method="POST", body={"item_guid": guid, **opts})

    def check_token(self) -> tuple[bool, str]:
        resp = self.user_info()
        return (True, "") if resp.ok and isinstance(resp.data, dict) and isinstance(resp.data.get("data"), dict) else (False, resp.error or "token 无效或已过期")

    def library_entries(self) -> list[dict]:
        resp = self.libraries()
        if not resp.ok:
            return []
        data = (resp.data or {}).get("data")
        if isinstance(data, dict):
            data = next((data[k] for k in ("list", "items") if isinstance(data.get(k), list)), [])
        return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []

    def seasons(self, guid: str) -> list[dict]:
        resp = self.request(f"/season/list/{guid}")
        if not resp.ok:
            raise MediaApiError(resp.error or "读取季列表失败")
        data = (resp.data or {}).get("data")
        if isinstance(data, dict):
            data = data.get("list")
        if not isinstance(data, list):
            raise MediaApiError("季列表格式异常")
        return [row for row in data if isinstance(row, dict)]

    def scrap_search(self, *, source: str = "Title", keyword: str = "", lan: str = "", item_guid: str = "") -> ApiResponse:
        body: dict[str, Any] = {"source": source, "source_keyword": keyword, "lan": lan}
        if item_guid:
            body["item_guid"] = item_guid
        return self.request("/scrap/search", method="POST", body=body)

    def upload_image(self, file_path: str | os.PathLike, item_guid: str = "", *, image_type: str = "poster") -> ApiResponse:
        p = Path(file_path)
        image_type = self._PHOTO_TYPE.get(image_type, image_type)
        if image_type not in {"poster", "backdrop", "logo", "thumb"}:
            raise ValueError(f"不支持的图片类型：{image_type}")
        boundary = "----FnTools" + uuid.uuid4().hex
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        safe_name = p.name.replace('"', "_").replace("\r", "").replace("\n", "")
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image_type"\r\n\r\n{image_type}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
                f'Content-Type: {ctype}\r\n\r\n').encode("utf-8") + p.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
        return self.request("/image/temp/upload", method="POST", raw_body=body, content_type=f"multipart/form-data; boundary={boundary}")

    def image_from_cloud(self, *, guid: str, category: str = "movie", photo_type: str = "posters") -> ApiResponse:
        return self.request("/image/temp/getFromCloud", method="POST", body={
            "category": (category or "movie").lower(), "guid": guid,
            "photo_type": self._CLOUD_PHOTO_TYPE.get(photo_type, (photo_type or "posters").lower()),
        })

    def mdb_libraries(self) -> list[dict]:
        resp = self.mdb_list()
        if not resp.ok:
            raise MediaApiError(resp.error or "读取媒体库列表失败")
        if not isinstance(resp.data, dict) or "data" not in resp.data:
            raise MediaApiError("媒体库列表响应缺少 data 字段")
        data = resp.data.get("data")
        if isinstance(data, dict):
            if "list" in data:
                data = data["list"]
            elif "items" in data:
                data = data["items"]
            else:
                raise MediaApiError("媒体库列表响应格式异常（缺少 list/items 字段）")
        if not isinstance(data, list):
            raise MediaApiError("媒体库列表响应格式异常（不是列表）")
        out = []
        for entry in data:
            if not isinstance(entry, dict):
                raise MediaApiError("媒体库列表包含非对象条目")
            guid, title = entry.get("guid"), entry.get("title") if entry.get("title") is not None else entry.get("name")
            if not isinstance(guid, str) or not guid.strip():
                raise MediaApiError("媒体库列表条目缺少有效 guid")
            if not isinstance(title, str) or not title.strip():
                raise MediaApiError("媒体库列表条目缺少有效 title")
            raw_dirs = entry.get("dir_list")
            if raw_dirs is None:
                dirs: list[str] = []
            elif isinstance(raw_dirs, list):
                if any(not isinstance(d, str) or not d.strip() for d in raw_dirs):
                    raise MediaApiError("媒体库列表 dir_list 包含无效目录")
                dirs = [d.strip() for d in raw_dirs]
            else:
                raise MediaApiError("媒体库列表 dir_list 字段格式异常")
            out.append({"guid": guid.strip(), "title": title.strip(), "dirs": dirs})
        return out

    def mdb_set_poster(self, guid: str, *, custom: bool, poster: str = "") -> ApiResponse:
        return self.request("/mdb/setPoster", method="POST", body={"guid": guid, "poster_type": 1 if custom else 0, "poster": poster})


DISCOVERY_PATTERNS = (
    "/vol*/@appdata/trim.media/**/*.db", "/vol*/@appdata/trim.media/**/*.sqlite*",
    "/usr/local/apps/@appcenter/trim.media/**/*.db", "/usr/local/apps/@appdata/trim.media/**/*.db",
    "/var/apps/trim.media/**/*.db", "/var/trim/**/*.db", "/etc/trim/**/*.db",
)
DISCOVERY_MAX_CANDIDATES, DISCOVERY_PROBE_TIMEOUT, DISCOVERY_COOLDOWN = 5, 5, 600
_TABLE_KEYS, _COLUMN_KEYS = ("token", "session", "user", "auth", "account"), ("token", "session", "ticket", "key", "cookie")
_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9._~+/=:;\- ]{16,512}")
_discovery_lock = threading.Lock()
_discovery_state: dict[str, Any] = {"failed_at": {}, "found": {}, "running": False}


def is_loopback_base(base: str) -> bool:
    return http_ipv4.is_loopback_url(normalize_base(base))


def _reset_discovery_state() -> None:
    with _discovery_lock:
        _discovery_state.update(failed_at={}, found={}, running=False)


def _token_candidates(patterns, limit: int) -> list[str]:
    import glob
    import sqlite3
    db_files: list[str] = []
    for pat in patterns:
        try:
            db_files.extend(glob.glob(pat, recursive=True))
        except Exception:
            pass
    out: list[str] = []
    for db_path in dict.fromkeys(db_files):
        if len(out) >= limit:
            break
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
        except Exception:
            continue
        try:
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = sorted((r[0] for r in cur.fetchall() if isinstance(r[0], str) and any(k in r[0].lower() for k in _TABLE_KEYS)),
                            key=lambda t: not any(k in t.lower() for k in ("token", "session")))
            for t in tables:
                if len(out) >= limit:
                    break
                try:
                    quoted = '"' + t.replace('"', '""') + '"'
                    cur.execute(f"PRAGMA table_info({quoted})")
                    cols = [r[1] for r in cur.fetchall() if isinstance(r[1], str) and any(k in r[1].lower() for k in _COLUMN_KEYS)]
                    if not cols:
                        continue
                    col_sql = ", ".join('"' + c.replace('"', '""') + '"' for c in cols)
                    cur.execute(f"SELECT {col_sql} FROM {quoted} ORDER BY rowid DESC LIMIT 5")
                    for row in cur.fetchall():
                        for val in row:
                            if isinstance(val, str) and _TOKEN_SHAPE.fullmatch(v := val.strip()) and v not in out:
                                out.append(v)
                                if len(out) >= limit:
                                    break
                        if len(out) >= limit:
                            break
                except Exception:
                    continue
        except Exception:
            pass
        finally:
            conn.close()
    return out[:limit]


def _run_discovery(base: str, patterns) -> str | None:
    client, found = MediaClient(base, "", timeout=DISCOVERY_PROBE_TIMEOUT), None
    try:
        for cand in _token_candidates(patterns, DISCOVERY_MAX_CANDIDATES):
            client.token = cand
            try:
                if client.check_token()[0]:
                    found = cand
                    break
            except Exception:
                continue
    finally:
        with _discovery_lock:
            _discovery_state["running"] = False
            if found:
                _discovery_state["found"][base] = found
                _discovery_state["failed_at"].pop(base, None)
            else:
                _discovery_state["found"].pop(base, None)
                _discovery_state["failed_at"][base] = time.monotonic()
    return found


def discover_local_token(base: str = "http://127.0.0.1:5666", *, patterns=None, wait: bool = True, force: bool = False) -> str | None:
    base = normalize_base(base) or "http://127.0.0.1:5666"
    if not is_loopback_base(base):
        return None
    patterns = tuple(DISCOVERY_PATTERNS if patterns is None else patterns)
    with _discovery_lock:
        cached, failed_at = _discovery_state["found"].get(base), _discovery_state["failed_at"].get(base)
        if _discovery_state["running"] or (not force and failed_at is not None and time.monotonic() - failed_at < DISCOVERY_COOLDOWN):
            return cached
        _discovery_state["running"] = True
    if not wait:
        threading.Thread(target=_run_discovery, args=(base, patterns), daemon=True, name="fntools-media-token-discovery").start()
        return cached
    try:
        return _run_discovery(base, patterns)
    except Exception:
        return None
