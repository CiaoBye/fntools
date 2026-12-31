"""飞牛原生云图片查询：只读且独立指定语言，不修改媒体库或影片。"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from clients import http_ipv4, image_format


class FnCloudError(RuntimeError):
    pass


AUDITED_SHA256S = {
    "0.8.41": "a8b7acb736ba615ea150329a4c43bb5fa0ea40f9e476a8105a1ec65d62273ed0",
    "0.9.8": "534e3a46ea3b163ac308b3593a33555df22537ffb0ac9820baeedebcdbf18d1d",
    "0.9.9": "4fa41e5bec6d8d694ba2cfd718d5ac3717610ec9af62b54e5337a77f4f3f1001",
    "0.10.0": "de0d31e66cc907f2cf96dca12c6c078d45525a257655af49a184d87cd32e5727",
}
_OFFICIAL_CLIENT_ID = "901388AD-0C68-4DFF-A5F7-5FCC77319B66"
_OFFICIAL_MATERIAL = "Pn2u9sYpBC77RZtLcRxYoCm8DBQpuj"
_MAX_BINARY = 128 * 1024 * 1024
_MAX_RESPONSE = 4 * 1024 * 1024
_BINARY_CACHE: dict[str, dict] = {}
_BINARY_CACHE_MAX = 16
_BINARY_LOCK = threading.Lock()


def check_binary_compatibility(binary: bytes) -> tuple[bool, str, tuple[str, str] | None]:
    if not 64 <= len(binary) <= _MAX_BINARY:
        return False, "二进制大小异常", None
    if binary[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", binary, 18)[0] != 62:
        return False, "非有效的 64 位 x86_64 ELF 二进制文件", None
    if b"%s_%s_%d_%d_%s_%s" not in binary or b"nonce=%d&timestamp=%d&sign=%s" not in binary:
        return False, "缺少签名格式字符串", None
    has_id, has_mat = _OFFICIAL_CLIENT_ID.encode("ascii") in binary, _OFFICIAL_MATERIAL.encode("ascii") in binary
    if has_id and has_mat:
        return True, "签名凭据自检通过", (_OFFICIAL_CLIENT_ID, _OFFICIAL_MATERIAL)
    if has_mat:
        return False, "签名 client id 已变更，无法确认新凭据，需要 FnTools 适配该影视版本", None
    if has_id:
        return False, "签名密钥材料已变更，无法确认新凭据，需要 FnTools 适配该影视版本", None
    return False, "未能在二进制中识别已核验的签名凭据，需要 FnTools 适配该影视版本", None


def _credentials(binary: bytes) -> tuple[str, str]:
    ok, _, creds = check_binary_compatibility(binary)
    if not ok or creds is None:
        raise FnCloudError("当前飞牛影视版本尚未适配原生多语言海报，请使用飞牛默认来源或 TMDB")
    return creds


def _binary_info(path: Path) -> dict:
    with _BINARY_LOCK:
        st, pk = path.stat(), str(path)
        key = (pk, st.st_mtime_ns, st.st_size)
        if (cached := _BINARY_CACHE.get(pk)) is not None and cached["key"] == key:
            return cached
        if st.st_size > _MAX_BINARY:
            ok, msg, creds, sha = False, "二进制大小异常", None, None
        else:
            with path.open("rb") as src:
                binary = src.read(_MAX_BINARY + 1)
            sha = hashlib.sha256(binary).hexdigest()
            ok, msg, creds = check_binary_compatibility(binary)
        entry = {"key": key, "sha256": sha, "ok": ok, "message": msg, "creds": creds}
        if pk not in _BINARY_CACHE and len(_BINARY_CACHE) >= _BINARY_CACHE_MAX:
            _BINARY_CACHE.pop(next(iter(_BINARY_CACHE)))
        _BINARY_CACHE[pk] = entry
        return entry


def _clear_binary_cache() -> None:
    with _BINARY_LOCK:
        _BINARY_CACHE.clear()


def get_installed_media_version() -> str | None:
    for p in (Path("/var/apps/trim.media/manifest"), Path("/usr/local/apps/@appcenter/trim.media/manifest")):
        try:
            if p.is_file():
                content = p.read_text(encoding="utf-8", errors="ignore")
                if isinstance(content, bytes):
                    content = content.decode("utf-8", errors="ignore")
                for line in content.splitlines():
                    if (s := line.strip()).startswith(("version=", "version =")):
                        return s.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return None


class FnCloudClient:
    API = "https://mediasvc.fnnas.com/meta/images"
    PATH = re.compile(r"/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)$", re.I)
    DEFAULT_BINARY_PATHS = (
        Path("/var/apps/trim.media/target/trim-media"), Path("/usr/local/apps/@appcenter/trim.media/target/trim-media"),
        Path("/usr/local/apps/@appcenter/trim.media/trim-media"), Path("/var/apps/trim.media/trim-media"),
    )

    def __init__(self, binary_path=None, *, timeout=30):
        self.binary_path = Path(binary_path) if binary_path is not None else next((p for p in self.DEFAULT_BINARY_PATHS if p.is_file()), self.DEFAULT_BINARY_PATHS[0])
        if not isinstance(timeout, (int, float)) or not 0 < timeout <= 60:
            raise FnCloudError("无效的飞牛云请求超时")
        self.timeout = timeout

    def check_compatibility(self) -> dict:
        ver = get_installed_media_version()
        if not self.binary_path.is_file():
            return {"compatible": False, "message": f"未找到飞牛影视可执行文件（尝试路径: {self.binary_path}）", "status": "missing_binary", "installed_version": ver, "binary_path": str(self.binary_path)}
        try:
            info = _binary_info(self.binary_path)
        except OSError as exc:
            return {"compatible": False, "message": f"无法读取影视程序文件: {exc}", "status": "read_error", "installed_version": ver, "binary_path": str(self.binary_path)}
        sha, ok = info["sha256"], info["ok"]
        known = next((v for v, h in AUDITED_SHA256S.items() if h == sha), None) if sha else None
        msg = (f"已适配官方核验版本 {known}" if known else f"已自检自适应新版本 {ver or '最新版'}") if ok else f"自检未通过：{info['message']}"
        return {
            "compatible": ok, "message": msg, "sha256": sha, "known_version": known,
            "installed_version": ver, "status": "audited" if known else ("self_adapted" if ok else "incompatible"),
            "binary_path": str(self.binary_path),
        }

    def _cached_credentials(self) -> tuple[str, str]:
        try:
            info = _binary_info(self.binary_path)
        except OSError:
            raise FnCloudError("无法读取本机飞牛影视程序，不能查询原生多语言海报") from None
        if not info["ok"] or info["creds"] is None:
            raise FnCloudError("当前飞牛影视版本尚未适配原生多语言海报，请使用飞牛默认来源或 TMDB")
        return info["creds"]

    def _sign(self, body: bytes, path="/meta/images") -> str:
        cid, mat = self._cached_credentials()
        nonce, ts = secrets.randbelow(900000) + 100000, time.time_ns() // 1000000
        sign = hashlib.md5(f"{mat}_{path}_{nonce}_{ts}_{hashlib.md5(body).hexdigest()}_{cid}".encode()).hexdigest()
        return f"nonce={nonce}&timestamp={ts}&sign={sign}"

    def _open(self, request):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), http_ipv4.NoRedirectHandler()).open(request, timeout=self.timeout)

    def images(self, category: str, trim_id: str, language: str) -> dict:
        if (category not in {"movie", "tv"} or not isinstance(trim_id, str)
                or not re.fullmatch(r"(?:tm|tt)?[0-9]{1,20}", trim_id)
                or (trim_id.startswith("tm") and category != "movie") or (trim_id.startswith("tt") and category != "tv")):
            raise FnCloudError("无效的飞牛媒体类型或影片 ID")
        if not isinstance(language, str) or not re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", language):
            raise FnCloudError("无效的海报语言")
        body = json.dumps({"category": category, "language": language, "trimId": trim_id}, separators=(",", ":")).encode()
        req = urllib.request.Request(self.API, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json", "authx": self._sign(body)})
        try:
            with self._open(req) as resp:
                if resp.geturl() != self.API:
                    raise FnCloudError("飞牛云图片接口不允许重定向")
                raw = resp.read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE:
                raise FnCloudError("飞牛云图片响应超过 4 MB")
            result = json.loads(raw)
        except FnCloudError:
            raise
        except urllib.error.HTTPError as exc:
            exc.close()
            raise FnCloudError(f"飞牛云图片请求失败（HTTP {exc.code}）") from None
        except Exception:
            raise FnCloudError("飞牛云图片连接或响应解析失败") from None
        if not isinstance(result, dict) or type(result.get("code")) is not int or result["code"] != 0 or not isinstance(result.get("data"), dict):
            raise FnCloudError("飞牛云未返回有效图片数据")
        return result["data"]

    @staticmethod
    def _cdn_location(location: str) -> str:
        try:
            p = urllib.parse.urlsplit(location)
            if (not location or any(ord(c) <= 32 for c in location) or p.scheme != "https" or p.hostname != "media-static.fnnas.com"
                    or p.port not in {None, 443} or p.username is not None or p.password is not None or p.fragment
                    or not re.fullmatch(r"/(?:images_w|t/p)/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)", p.path, re.I)):
                raise ValueError()
            if p.query and not re.fullmatch(r"x-oss-process(?:%3D|=)(?:image|style)(?:%2F|/)[A-Za-z0-9_,%/-]+", p.query, re.I):
                raise ValueError()
        except (ValueError, TypeError):
            raise FnCloudError("飞牛云图片重定向地址不受支持") from None
        return location

    def _open_image(self, request):
        try:
            return self._open(request), request.full_url
        except urllib.error.HTTPError as exc:
            try:
                if exc.code != 302:
                    raise FnCloudError(f"飞牛云图片下载失败（HTTP {exc.code}）") from None
                location = self._cdn_location(exc.headers.get("Location", ""))
            finally:
                exc.close()
        return self._open(urllib.request.Request(location, method="GET")), location

    def download(self, path: str, *, size: str = "original") -> bytes:
        if not isinstance(path, str) or not self.PATH.fullmatch(path) or size not in {"original", "w500"}:
            raise FnCloudError("无效的飞牛云图片路径或尺寸")
        rpath = f"/t/p/{size}{path}"
        req = urllib.request.Request("https://mediasvc.fnnas.com" + rpath, headers={"authx": self._sign(b"", rpath)}, method="GET")
        try:
            resp, expected = self._open_image(req)
            with resp:
                if resp.geturl() != expected:
                    raise FnCloudError("飞牛云图片下载不允许额外重定向")
                mime = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                data = resp.read(25 * 1024 * 1024 + 1)
            if not data or len(data) > 25 * 1024 * 1024:
                raise FnCloudError("飞牛云图片为空或超过 25 MB")
            ok_mime = not mime or mime.startswith("image/") or mime in {"application/octet-stream", "binary/octet-stream"}
            if not (ok_mime and image_format.is_raster_image(data)):
                raise FnCloudError("飞牛云返回的内容不是有效图片")
            return data
        except FnCloudError:
            raise
        except urllib.error.HTTPError as exc:
            exc.close()
            raise FnCloudError(f"飞牛云图片下载失败（HTTP {exc.code}）") from None
        except Exception:
            raise FnCloudError("飞牛云图片下载失败") from None
