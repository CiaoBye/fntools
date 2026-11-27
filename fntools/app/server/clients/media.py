"""飞牛影视（trim.media）客户端。

逆向得到的接口约定（见项目 docs/ 中的调研记录）：

* 请求签名（所有 /v/api/v1/* 接口）
      raw   = [SECRET, pathname, nonce, timestamp, md5(payload), api_key].join("_")
      sign  = md5(raw)
      authx = "nonce=<n>&timestamp=<t>&sign=<sign>"
  其中 api_key 实测传空字符串；payload 对 GET 是排序后的 query string（无参数则空串），
  对 POST 是 JSON.stringify(body)。
* 登录：password = sha256(明文密码)，POST /v/api/v2/user/loginByPassword
* 认证：后续请求带 Authorization: <token>

本模块只负责"说飞牛影视的语言"，不含任何业务判断。
"""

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

# 签名常量。
#
# 前端 bundle 里有两段参与签名的数据：
#   1) 字面量字符串          "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
#   2) 一段 XOR 混淆的字节数组，解出来是一个 UUID
# 实测（穷举验证）：只有「字面量作为固定段 + UUID 作为 apiKey」这一组合能被服务端接受，
# 其余组合一律返回 invalid sign。曾经误用空字符串作为 apiKey，导致所有需验签的
# 接口全部失败（而 /sys/version 恰好免验签，造成"签名没问题"的假象）。
SIGN_SECRET = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
_OBFUSCATED_KEY = bytes([
    152, 159, 234, 234, 236, 235, 154, 237, 132, 232, 235, 157, 155, 132, 153,
    158, 158, 237, 132, 154, 159, 232, 152, 132, 239, 154, 156, 156, 154, 155,
    157, 236, 157, 155, 154, 158,
])
SIGN_API_KEY = bytes(b ^ 169 for b in _OBFUSCATED_KEY).decode("utf-8")

API_BASE = "/v/api/v1"
API_BASE_V2 = "/v/api/v2"

# 前端对**每个**请求都会带这两个头（见 bundle 里的 qh/Jh 实现）。
# 实测：上传 / getFromCloud 这类接口会校验它们 ——
# 不带就一律返回含糊的 "Invalid Params"，非常难查。
CLIENT_HEADERS = {
    "X-Trim-Client": "web",
    "X-Trim-Client-Version": "629",
}


def md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _encode_query(params: dict[str, Any]) -> str:
    """按 key 排序并对空格用 %20（对齐前端 URLSearchParams 行为）。"""
    parts = []
    for key in sorted(params):
        val = params[key]
        if val is None:
            continue
        parts.append(f"{urllib.parse.quote_plus(str(key))}={urllib.parse.quote_plus(str(val))}")
    return "&".join(parts).replace("+", "%20")


@dataclass
class ApiResponse:
    ok: bool
    status: int
    data: Any
    raw: bytes = b""
    error: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "status": self.status, "data": self.data, "error": self.error}


# 飞牛影视拒收过大的图片，/image/temp/upload 只回 Invalid Params（影视日志为 request body too large）。
# 其前端限制 5MB；这里取十进制的 5MB，再大一点的图也转码，避免踩到服务端的确切边界。
MEDIA_UPLOAD_MAX_BYTES = 5_000_000


class MediaApiError(RuntimeError):
    pass


def normalize_base(base: str) -> str:
    """把用户填写的影视地址规范化为「只有 scheme://host:port」的形式。

    用户常直接从浏览器地址栏复制，会带上路径后缀，例如：
        http://192.168.1.100:5666/v
        http://192.168.1.100:5666/v/
        http://192.168.1.100:5666/v/api/v1
    这些都会导致拼接出 /v/v/api/v1 这类错误路径，这里统一剥掉。
    """
    b = (base or "").strip().rstrip("/")
    if not b:
        return b
    if not b.startswith(("http://", "https://")):
        b = "http://" + b
    for suffix in ("/v/api/v1", "/v/api", "/api/v1", "/api", "/v"):
        if b.endswith(suffix):
            b = b[: -len(suffix)].rstrip("/")
            break
    return b


class MediaClient:
    """飞牛影视 API 客户端。

    base: 形如 http://127.0.0.1:5666（NAS 本机访问），或 http://<nas>:5666
          传入带 /v 等后缀的地址会被自动规范化。
    """

    def __init__(self, base: str = "http://127.0.0.1:5666", token: str = "", *, timeout: int = 30):
        self.base = normalize_base(base) or "http://127.0.0.1:5666"
        self.token = (token or "").strip()
        self.timeout = timeout

    # ---- 凭据形态识别 -------------------------------------------------------
    # 飞牛影视的会话凭据可能是三种形态，用户拿到哪种就填哪种：
    #   1) 纯 token（localStorage["Trim-MC-token"]）→ 放 Authorization 头
    #   2) cookie 串（形如 "a=1; b=2"）              → 放 Cookie 头
    #   3) 整行 Cookie 头文本（"Cookie: a=1; b=2"）  → 剥掉前缀后放 Cookie 头
    def credential_kind(self) -> str:
        if not self.token:
            return "none"
        raw = self.token
        if raw.lower().startswith("cookie:"):
            return "cookie"
        # 含 "=" 且以 key=value 形态分隔的，按 cookie 处理；
        # 纯 token 一般是十六进制/UUID，不含 "="
        if "=" in raw and (";" in raw or re.match(r"^[^=;]+=[^=;]+$", raw.strip())):
            return "cookie"
        return "token"

    def _auth_headers(self) -> dict[str, str]:
        kind = self.credential_kind()
        if kind == "none":
            return {}
        if kind == "cookie":
            raw = self.token
            if raw.lower().startswith("cookie:"):
                raw = raw.split(":", 1)[1]
            return {"Cookie": raw.strip()}
        return {"Authorization": self.token}

    # ---- 底层请求 -----------------------------------------------------------
    def _open_request(self, req: urllib.request.Request):
        if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
            return http_ipv4.open_same_origin(
                lambda r: urllib.request.urlopen(r, timeout=self.timeout),
                req,
                err_cls=MediaApiError,
                err_msg="飞牛影视请求被跨源重定向，已拒绝",
            )
        handlers: list[Any] = [http_ipv4.NoRedirectHandler()]
        if is_loopback_base(self.base):
            handlers.insert(0, urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        return http_ipv4.open_same_origin(
            lambda r: opener.open(r, timeout=self.timeout),
            req,
            err_cls=MediaApiError,
            err_msg="飞牛影视请求被跨源重定向，已拒绝",
        )

    def _sign_headers_raw(self, pathname: str, method: str,
                          raw: bytes) -> dict[str, str]:
        """用原始字节的 md5 作为 payload hash 计算签名（对照变体）。"""
        nonce = str(random.randint(100000, 999999))
        ts = str(int(time.time() * 1000))
        payload_hash = hashlib.md5(raw).hexdigest()
        raw_str = "_".join([SIGN_SECRET, pathname, nonce, ts, payload_hash,
                            SIGN_API_KEY])
        return {"authx": f"nonce={nonce}&timestamp={ts}&sign={md5_hex(raw_str)}"}

    def _sign_headers(self, pathname: str, method: str, payload_text: str) -> dict[str, str]:
        nonce = str(random.randint(100000, 999999))
        ts = str(int(time.time() * 1000))
        payload_hash = md5_hex(payload_text)
        raw = "_".join([SIGN_SECRET, pathname, nonce, ts, payload_hash, SIGN_API_KEY])
        sign = md5_hex(raw)
        return {"authx": f"nonce={nonce}&timestamp={ts}&sign={sign}"}

    def request(self, path: str, *, method: str = "GET", body: dict | None = None,
                query: dict | None = None, base: str = API_BASE,
                raw_body: bytes | None = None, content_type: str | None = None,
                extra_headers: dict | None = None,
                sign_raw_bytes: bool = False) -> ApiResponse:
        full_path = f"{base}{path}"
        query = query or {}
        if method.upper() == "GET":
            payload_text = _encode_query(query)
            url = f"{self.base}{full_path}"
            if payload_text:
                url += "?" + payload_text
            data = None
        else:
            payload_text = "" if body is None else json.dumps(body, separators=(",", ":"),
                                                              ensure_ascii=False)
            data = raw_body if raw_body is not None else payload_text.encode("utf-8")
            url = f"{self.base}{full_path}"

        # 签名用的 payload 串。
        # 关键：multipart 上传时**不能**用实际字节算签名 ——
        # 前端对 FormData 走的是 hash(String(FormData))，即固定的
        # "[object FormData]"。用实际字节会得到不同签名，
        # 服务端只回一个含糊的 "Invalid Params"（曾因此长期误判为参数问题）。
        is_multipart = bool(content_type and "multipart/form-data" in content_type)
        if is_multipart and sign_raw_bytes:
            # 变体：直接用实际字节的 md5 参与签名（用于区分"签名问题"与"参数问题"）
            sign_payload = None
        elif is_multipart:
            sign_payload = "[object FormData]"
        else:
            sign_payload = payload_text

        headers = {"Content-Type": content_type or "application/json"}
        headers.update(CLIENT_HEADERS)
        if sign_payload is None and raw_body is not None:
            headers.update(self._sign_headers_raw(full_path, method, raw_body))
        else:
            headers.update(self._sign_headers(full_path, method, sign_payload))
        headers.update(self._auth_headers())
        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with self._open_request(req) as resp:
                raw = resp.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    return ApiResponse(ok=False, status=resp.status, data=None,
                                       error="响应体超过 16 MB 上限")
                status = resp.status
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(1024 * 1024)
            finally:
                status = exc.code
                exc.close()
        except Exception as exc:  # 网络层错误
            return ApiResponse(ok=False, status=0, data=None, error=str(exc))

        data_out: Any = None
        if raw:
            try:
                data_out = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                data_out = None

        ok = status == 200 and not (isinstance(data_out, dict) and data_out.get("code") not in (0, None))
        err = ""
        if isinstance(data_out, dict) and data_out.get("code") not in (0, None):
            err = str(data_out.get("msg") or data_out.get("message") or "")
        elif status != 200:
            err = f"HTTP {status}"
        return ApiResponse(ok=ok, status=status, data=data_out, raw=raw, error=err)

    # ---- 认证 ---------------------------------------------------------------
    def login(self, username: str, password: str) -> ApiResponse:
        """用**飞牛系统账号密码**换取影视会话 token。

        接口契约（实测确认）：
          * 路径   POST /v/api/v2/user/loginByPassword
          * 用户名 明文
          * 密码   sha256(明文) 的十六进制
          * 成功   data.token
          * 失败   code=-15 "Password Incorrect"（说明该用户名存在）

        说明：影视与飞牛系统账号打通，所以用户不需要手动去浏览器里找 token。
        """
        if not username or not password:
            return ApiResponse(ok=False, status=0, data=None,
                               error="请提供飞牛账号与密码")
        body = {"username": username.strip(), "password": sha256_hex(password)}
        resp = self.request("/user/loginByPassword", method="POST", body=body,
                            base=API_BASE_V2)
        if resp.ok and isinstance(resp.data, dict):
            token = (resp.data.get("data") or {}).get("token")
            if token:
                self.token = token
            else:
                return ApiResponse(ok=False, status=resp.status, data=resp.data,
                                   error="登录成功但未返回 token")
        return resp

    def version(self) -> ApiResponse:
        return self.request("/sys/version")

    def server_info(self) -> ApiResponse:
        return self.request("/server/info")

    def sys_config(self) -> ApiResponse:
        return self.request("/sys/config")

    def user_info(self) -> ApiResponse:
        return self.request("/user/info")

    def check_token(self) -> tuple[bool, str]:
        """校验当前 token 是否可用。"""
        resp = self.user_info()
        if resp.ok:
            return True, ""
        return False, resp.error or "token 无效或已过期"

    # ---- 媒体库 / 条目 -------------------------------------------------------
    def libraries(self) -> ApiResponse:
        """读取影视媒体库条目。

        注意：`/mediadb/list` 这个接口**并不存在**（实测返回 Not Implemented），
        真实可用的是 `POST /item/list`，返回 {data: {list: [...], total: N}}。
        保留本方法名是为了向后兼容，内部已走正确接口。
        """
        return self.request("/item/list", method="POST", body={})

    def library_entries(self) -> list[dict]:
        """便捷方法：直接返回条目列表（已做结构兼容）。"""
        resp = self.libraries()
        if not resp.ok:
            return []
        data = (resp.data or {}).get("data")
        if isinstance(data, dict):
            for key in ("list", "items"):
                lst = data.get(key)
                if isinstance(lst, list):
                    return [e for e in lst if isinstance(e, dict)]
        if isinstance(data, list):
            return [e for e in data if isinstance(e, dict)]
        return []

    def item_list(self, **params) -> ApiResponse:
        return self.request("/item/list", method="POST", body=params)

    def seasons(self, guid: str) -> list[dict]:
        """剧集下的各季：[{guid, title, season_number, poster, ...}]。"""
        resp = self.request(f"/season/list/{guid}")
        if not resp.ok:
            raise MediaApiError(resp.error or "读取季列表失败")
        data = (resp.data or {}).get("data")
        if isinstance(data, dict):
            data = data.get("list")
        if not isinstance(data, list):
            raise MediaApiError("季列表格式异常")
        return [row for row in data if isinstance(row, dict)]

    def item_info(self, guid: str) -> ApiResponse:
        return self.request(f"/item/{guid}")

    def get_edit_detail(self, guid: str) -> ApiResponse:
        return self.request("/item/getEditDetail", method="POST", body={"item_guid": guid})

    # ---- 图片 ---------------------------------------------------------------
    def scrap_search(self, *, source: str = "Title", keyword: str = "",
                     lan: str = "", item_guid: str = "") -> ApiResponse:
        body: dict[str, Any] = {"source": source, "source_keyword": keyword, "lan": lan}
        if item_guid:
            body["item_guid"] = item_guid
        return self.request("/scrap/search", method="POST", body=body)

    def upload_image(self, file_path: str | os.PathLike,
                     item_guid: str = "", *, image_type: str = "poster") -> ApiResponse:
        """按影视前端契约上传 file + image_type，返回 hash_path。"""
        p = Path(file_path)
        data = p.read_bytes()
        boundary = "----FnTools" + uuid.uuid4().hex
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"

        def part(name: str, value: str) -> bytes:
            return (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                    f"{value}\r\n").encode("utf-8")

        body = bytearray()
        image_type = self._PHOTO_TYPE.get(image_type, image_type)
        if image_type not in {"poster", "backdrop", "logo", "thumb"}:
            raise ValueError(f"不支持的图片类型：{image_type}")
        body += part("image_type", image_type)
        safe_name = p.name.replace('"', "_").replace("\r", "").replace("\n", "")
        body += (f"--{boundary}\r\n"
                 f"Content-Disposition: form-data; name=\"file\"; filename=\"{safe_name}\"\r\n"
                 f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
        body += data
        body += f"\r\n--{boundary}--\r\n".encode("utf-8")

        return self.request("/image/temp/upload", method="POST", raw_body=bytes(body),
                            content_type=f"multipart/form-data; boundary={boundary}")

    # 图片类型：影视接口用**小写**字符串（前端枚举 {Poster:'poster', ...}）
    _PHOTO_TYPE = {
        "Primary": "poster",
        "Backdrop": "backdrop",
        "Logo": "logo",
        "Thumb": "thumb",
    }

    _CLOUD_PHOTO_TYPE = {
        "Primary": "posters",
        "poster": "posters",
        "posters": "posters",
        "Backdrop": "backdrops",
        "backdrop": "backdrops",
        "backdrops": "backdrops",
        "Logo": "logos",
        "logo": "logos",
        "logos": "logos",
        "Thumb": "thumbs",
        "thumb": "thumbs",
        "thumbs": "thumbs",
    }

    def image_from_cloud(self, *, guid: str, category: str = "movie",
                         photo_type: str = "posters") -> ApiResponse:
        """让影视自己去获取图片。

        参数格式**实测自前端源码**（不是猜的）：
            params: { category: <资源类型小写>, guid: <条目GUID>,
                      photo_type: <图片类型小写复数> }
        此前误传 item_guid/url 或单数 poster，服务端直接返回 Invalid Params。
        """
        body: dict[str, Any] = {
            "category": (category or "movie").lower(),
            "guid": guid,
            "photo_type": self._CLOUD_PHOTO_TYPE.get(photo_type, (photo_type or "posters").lower()),
        }
        return self.request("/image/temp/getFromCloud", method="POST", body=body)

    # ---- 媒体库封面（契约来自影视前端 JS：GET /mdb/list、POST /mdb/getPoster|setPoster）----
    def mdb_list(self) -> ApiResponse:
        return self.request("/mdb/list")

    def mdb_libraries(self) -> list[dict]:
        """返回 [{guid, title, dirs}]；兼容 data 为列表或 {list|items: [...]} 两种结构。

        严格区分「合法空列表」与「畸形响应」：缺少列表结构或条目非对象时抛 MediaApiError，
        避免上层把畸形响应误判为空库而放宽海报同步范围。
        """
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
            raw_guid = entry.get("guid")
            raw_title = entry.get("title") if entry.get("title") is not None else entry.get("name")
            if not isinstance(raw_guid, str) or not raw_guid.strip():
                raise MediaApiError("媒体库列表条目缺少有效 guid")
            if not isinstance(raw_title, str) or not raw_title.strip():
                raise MediaApiError("媒体库列表条目缺少有效 title")
            raw_dirs = entry.get("dir_list")
            if raw_dirs is None:
                dirs: list[str] = []
            elif isinstance(raw_dirs, list):
                dirs = []
                for d in raw_dirs:
                    if not isinstance(d, str) or not d.strip():
                        raise MediaApiError("媒体库列表 dir_list 包含无效目录")
                    dirs.append(d.strip())
            else:
                raise MediaApiError("媒体库列表 dir_list 字段格式异常")
            out.append({"guid": raw_guid.strip(), "title": raw_title.strip(), "dirs": dirs})
        return out

    def mdb_get_poster(self, guid: str) -> ApiResponse:
        return self.request("/mdb/getPoster", method="POST", body={"guid": guid})

    def mdb_set_poster(self, guid: str, *, custom: bool, poster: str = "") -> ApiResponse:
        """custom=True 使用自定义封面（poster 为上传返回的 hash_path）；False 恢复默认拼图。"""
        body = {"guid": guid, "poster_type": 1 if custom else 0, "poster": poster}
        return self.request("/mdb/setPoster", method="POST", body=body)

    def save_edit_detail(self, payload: dict) -> ApiResponse:
        return self.request("/item/saveEditDetail", method="POST", body=payload)

    def refresh_item(self, guid: str, **opts) -> ApiResponse:
        body = {"item_guid": guid}
        body.update(opts)
        return self.request("/item/refresh", method="POST", body=body)


def base_from_host(host: str, port: int = 5666) -> str:
    """NAS 上应用以 root 运行时，优先走本机；否则用配置的主机地址。"""
    if not host or host in ("127.0.0.1", "localhost"):
        return f"http://127.0.0.1:{port}"
    return f"http://{host}:{port}"


# ---- 本机凭据自动发现 ------------------------------------------------------
# 飞牛影视实际把会话存在哪张表、哪一列尚未实机确认，因此仍按表名/列名关键字匹配，
# 但严格收窄调用面：只对回环地址启用、候选总数 ≤5、探测短超时、失败后冷却。
DISCOVERY_PATTERNS = (
    "/vol*/@appdata/trim.media/**/*.db",
    "/vol*/@appdata/trim.media/**/*.sqlite*",
    "/usr/local/apps/@appcenter/trim.media/**/*.db",
    "/usr/local/apps/@appdata/trim.media/**/*.db",
    "/var/apps/trim.media/**/*.db",
    "/var/trim/**/*.db",
    "/etc/trim/**/*.db",
)
DISCOVERY_MAX_CANDIDATES = 5
DISCOVERY_PROBE_TIMEOUT = 5
DISCOVERY_COOLDOWN = 600  # 秒：探测失败后 10 分钟内不再重复整轮探测

_TABLE_KEYS = ("token", "session", "user", "auth", "account")
_COLUMN_KEYS = ("token", "session", "ticket", "key", "cookie")
_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9._~+/=:;\- ]{16,512}")

_discovery_lock = threading.Lock()
_discovery_state: dict[str, Any] = {"failed_at": {}, "found": {}, "running": False}


def is_loopback_base(base: str) -> bool:
    """影视地址是否指向本机回环（127.0.0.0/8、::1、localhost）。"""
    import ipaddress
    try:
        host = urllib.parse.urlsplit(normalize_base(base)).hostname or ""
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _reset_discovery_state() -> None:
    """测试辅助：清空冷却与缓存。"""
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
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [row[0] for row in cursor.fetchall() if isinstance(row[0], str)]
            # 表名含 token/session 的优先，其次才是 user/auth/account。
            tables = sorted((t for t in tables if any(k in t.lower() for k in _TABLE_KEYS)),
                            key=lambda t: not any(k in t.lower() for k in ("token", "session")))
            for t in tables:
                if len(out) >= limit:
                    break
                try:
                    quoted = '"' + t.replace('"', '""') + '"'
                    cursor.execute(f"PRAGMA table_info({quoted})")
                    cols = [row[1] for row in cursor.fetchall()
                            if isinstance(row[1], str) and any(k in row[1].lower() for k in _COLUMN_KEYS)]
                    if not cols:
                        continue
                    col_expr = ", ".join('"' + c.replace('"', '""') + '"' for c in cols)
                    cursor.execute(f"SELECT {col_expr} FROM {quoted} ORDER BY rowid DESC LIMIT 5")
                    for row in cursor.fetchall():
                        for val in row:
                            if not isinstance(val, str):
                                continue
                            val = val.strip()
                            if _TOKEN_SHAPE.fullmatch(val) and val not in out:
                                out.append(val)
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
    client = MediaClient(base, "", timeout=DISCOVERY_PROBE_TIMEOUT)
    found = None
    try:
        for candidate in _token_candidates(patterns, DISCOVERY_MAX_CANDIDATES):
            client.token = candidate
            try:
                if client.check_token()[0]:
                    found = candidate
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


def discover_local_token(base: str = "http://127.0.0.1:5666", *, patterns=None,
                         wait: bool = True, force: bool = False) -> str | None:
    """利用本机 root 权限从飞牛影视本地 SQLite 中探测有效 Token。

    * 只在影视地址为本机回环时启用，绝不把本机会话发往其他主机；
    * 最多试探 5 个候选值，每次 5 秒超时；
    * 探测失败后冷却 10 分钟（force=True 跳过冷却）；
    * wait=False 时不阻塞：立即返回上次探测到的结果，必要时在后台线程重新探测。
    patterns 可注入搜索路径（测试用）。
    """
    base = normalize_base(base) or "http://127.0.0.1:5666"
    if not is_loopback_base(base):
        return None
    patterns = tuple(DISCOVERY_PATTERNS if patterns is None else patterns)
    with _discovery_lock:
        cached = _discovery_state["found"].get(base)
        failed_at = _discovery_state["failed_at"].get(base)
        cooling = (not force and failed_at is not None
                   and time.monotonic() - failed_at < DISCOVERY_COOLDOWN)
        if _discovery_state["running"] or cooling:
            return cached
        _discovery_state["running"] = True
    if not wait:
        threading.Thread(target=_run_discovery, args=(base, patterns), daemon=True,
                         name="fntools-media-token-discovery").start()
        return cached
    try:
        return _run_discovery(base, patterns)
    except Exception:
        return None
