"""飞牛原生云图片查询：只读且独立指定语言，不修改媒体库或影片。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import secrets
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class FnCloudError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


AUDITED_SHA256S = {
    '0.8.41': 'a8b7acb736ba615ea150329a4c43bb5fa0ea40f9e476a8105a1ec65d62273ed0',
    '0.9.8': '534e3a46ea3b163ac308b3593a33555df22537ffb0ac9820baeedebcdbf18d1d',
}
_OFFICIAL_CLIENT_ID = '901388AD-0C68-4DFF-A5F7-5FCC77319B66'
_OFFICIAL_MATERIAL = 'Pn2u9sYpBC77RZtLcRxYoCm8DBQpuj'
_MAX_BINARY = 128 * 1024 * 1024
_MAX_RESPONSE = 4 * 1024 * 1024


def check_binary_compatibility(binary: bytes) -> tuple[bool, str, tuple[str, str] | None]:
    """检查影视 ELF 二进制兼容性并自适应提取云端签名凭据。"""
    if len(binary) < 64 or len(binary) > _MAX_BINARY:
        return False, '二进制大小异常', None
    # 检查 ELF 头部结构与 x86_64 架构
    if binary[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', binary, 18)[0] != 62:
        return False, '非有效的 64 位 x86_64 ELF 二进制文件', None
    # 检查签名必须的格式化模板
    if b'%s_%s_%d_%d_%s_%s' not in binary or b'nonce=%d&timestamp=%d&sign=%s' not in binary:
        return False, '缺少签名格式字符串', None

    # 只认已核验的官方签名凭据。新版若更换了 client id，二进制里的 UUID 很多，
    # 无法确认哪个才是签名用的那一个；误用会让签名全部失败却显示「兼容」，
    # 所以凭据不能确认时一律判为不兼容，等待 FnTools 适配。
    has_id = _OFFICIAL_CLIENT_ID.encode('ascii') in binary
    has_material = _OFFICIAL_MATERIAL.encode('ascii') in binary
    if has_id and has_material:
        return True, '签名凭据自检通过', (_OFFICIAL_CLIENT_ID, _OFFICIAL_MATERIAL)
    if has_material:
        return False, '签名 client id 已变更，无法确认新凭据，需要 FnTools 适配该影视版本', None
    if has_id:
        return False, '签名密钥材料已变更，无法确认新凭据，需要 FnTools 适配该影视版本', None
    return False, '未能在二进制中识别已核验的签名凭据，需要 FnTools 适配该影视版本', None


def _credentials(binary: bytes) -> tuple[str, str]:
    unsupported = '当前飞牛影视版本尚未适配原生多语言海报，请使用飞牛默认来源或 TMDB'
    ok, msg, creds = check_binary_compatibility(binary)
    if not ok or creds is None:
        raise FnCloudError(unsupported)
    return creds


# 解析结果按 (路径, mtime_ns, 大小) 缓存：影视程序 70MB+，不能每次签名都整读一遍。
# 加锁保证并发请求只读一次，其余请求等待后直接命中缓存。
_BINARY_CACHE: dict[str, dict] = {}
_BINARY_CACHE_MAX = 16
_BINARY_LOCK = threading.Lock()


def _binary_info(path: Path) -> dict:
    """读取并解析影视二进制（带缓存）：{sha256, ok, message, creds}；读取失败抛 OSError。"""
    with _BINARY_LOCK:
        st = path.stat()
        path_key = str(path)
        key = (path_key, st.st_mtime_ns, st.st_size)
        cached = _BINARY_CACHE.get(path_key)
        if cached is not None and cached['key'] == key:
            return cached
        if st.st_size > _MAX_BINARY:
            ok, msg, creds, sha = False, '二进制大小异常', None, None
        else:
            with path.open('rb') as source:
                binary = source.read(_MAX_BINARY + 1)
            sha = hashlib.sha256(binary).hexdigest()
            ok, msg, creds = check_binary_compatibility(binary)
            del binary
        entry = {'key': key, 'sha256': sha, 'ok': ok, 'message': msg, 'creds': creds}
        if path_key not in _BINARY_CACHE and len(_BINARY_CACHE) >= _BINARY_CACHE_MAX:
            _BINARY_CACHE.pop(next(iter(_BINARY_CACHE)))
        _BINARY_CACHE[path_key] = entry
        return entry


def _clear_binary_cache() -> None:
    with _BINARY_LOCK:
        _BINARY_CACHE.clear()


def get_installed_media_version() -> str | None:
    for p in (Path('/var/apps/trim.media/manifest'), Path('/usr/local/apps/@appcenter/trim.media/manifest')):
        try:
            if p.is_file():
                content = p.read_text(encoding='utf-8', errors='ignore')
                if isinstance(content, bytes):
                    content = content.decode('utf-8', errors='ignore')
                for line in content.splitlines():
                    line = line.strip()
                    if line.startswith('version=') or line.startswith('version ='):
                        return line.split('=', 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return None


class FnCloudClient:
    API = 'https://mediasvc.fnnas.com/meta/images'
    PATH = re.compile(r'/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)$', re.I)

    DEFAULT_BINARY_PATHS = (
        Path('/var/apps/trim.media/target/trim-media'),
        Path('/usr/local/apps/@appcenter/trim.media/target/trim-media'),
        Path('/usr/local/apps/@appcenter/trim.media/trim-media'),
        Path('/var/apps/trim.media/trim-media'),
    )

    def __init__(self, binary_path=None, *, timeout=30):
        if binary_path is not None:
            self.binary_path = Path(binary_path)
        else:
            self.binary_path = next((p for p in self.DEFAULT_BINARY_PATHS if p.is_file()), self.DEFAULT_BINARY_PATHS[0])
        if not isinstance(timeout, (int, float)) or not 0 < timeout <= 60:
            raise FnCloudError('无效的飞牛云请求超时')
        self.timeout = timeout

    def check_compatibility(self) -> dict:
        """自检当前影视二进制兼容性状态。"""
        installed_ver = get_installed_media_version()
        if not self.binary_path.is_file():
            return {
                'compatible': False,
                'message': f'未找到飞牛影视可执行文件（尝试路径: {self.binary_path}）',
                'status': 'missing_binary',
                'installed_version': installed_ver,
                'binary_path': str(self.binary_path),
            }
        try:
            info = _binary_info(self.binary_path)
        except OSError as exc:
            return {
                'compatible': False,
                'message': f'无法读取影视程序文件: {exc}',
                'status': 'read_error',
                'installed_version': installed_ver,
                'binary_path': str(self.binary_path),
            }
        sha = info['sha256']
        known_ver = next((v for v, h in AUDITED_SHA256S.items() if h == sha), None) if sha else None
        ok, msg = info['ok'], info['message']
        status = 'audited' if known_ver else ('self_adapted' if ok else 'incompatible')
        version_label = known_ver or installed_ver or '最新版'
        if ok:
            if known_ver:
                msg = f'已适配官方核验版本 {known_ver}'
            else:
                msg = f'已自检自适应新版本 {version_label}'
        else:
            msg = f'自检未通过：{msg}'
        return {
            'compatible': ok,
            'message': msg,
            'sha256': sha,
            'known_version': known_ver,
            'installed_version': installed_ver,
            'status': status,
            'binary_path': str(self.binary_path),
        }

    def _cached_credentials(self) -> tuple[str, str]:
        try:
            info = _binary_info(self.binary_path)
        except OSError:
            raise FnCloudError('无法读取本机飞牛影视程序，不能查询原生多语言海报') from None
        if not info['ok'] or info['creds'] is None:
            raise FnCloudError('当前飞牛影视版本尚未适配原生多语言海报，请使用飞牛默认来源或 TMDB')
        return info['creds']

    def _sign(self, body: bytes, path='/meta/images') -> str:
        client_id, material = self._cached_credentials()
        nonce = secrets.randbelow(900000) + 100000
        timestamp = time.time_ns() // 1000000
        digest = hashlib.md5(body).hexdigest()
        value = f'{material}_{path}_{nonce}_{timestamp}_{digest}_{client_id}'
        sign = hashlib.md5(value.encode()).hexdigest()
        return f'nonce={nonce}&timestamp={timestamp}&sign={sign}'

    def _open(self, request):
        # 原生直连，不继承系统代理，也不将签名转发到重定向地址。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        return opener.open(request, timeout=self.timeout)

    def images(self, category: str, trim_id: str, language: str) -> dict:
        if (category not in {'movie', 'tv'} or not isinstance(trim_id, str)
                or not re.fullmatch(r'(?:tm|tt)?[0-9]{1,20}', trim_id)
                or (trim_id.startswith('tm') and category != 'movie')
                or (trim_id.startswith('tt') and category != 'tv')):
            raise FnCloudError('无效的飞牛媒体类型或影片 ID')
        if not isinstance(language, str) or not re.fullmatch(r'[a-z]{2}(?:-[A-Z]{2})?', language):
            raise FnCloudError('无效的海报语言')
        body = json.dumps({'category': category, 'language': language, 'trimId': trim_id},
                          separators=(',', ':')).encode()
        auth = self._sign(body)
        request = urllib.request.Request(self.API, data=body, method='POST', headers={
            'Content-Type': 'application/json', 'Accept': 'application/json', 'authx': auth})
        try:
            with self._open(request) as response:
                if response.geturl() != self.API:
                    raise FnCloudError('飞牛云图片接口不允许重定向')
                raw = response.read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE:
                raise FnCloudError('飞牛云图片响应超过 4 MB')
            result = json.loads(raw)
        except FnCloudError:
            raise
        except urllib.error.HTTPError as exc:
            raise FnCloudError(f'飞牛云图片请求失败（HTTP {exc.code}）') from None
        except Exception:
            raise FnCloudError('飞牛云图片连接或响应解析失败') from None
        if (not isinstance(result, dict) or type(result.get('code')) is not int
                or result['code'] != 0 or not isinstance(result.get('data'), dict)):
            raise FnCloudError('飞牛云未返回有效图片数据')
        return result['data']

    @staticmethod
    def _cdn_location(location: str) -> str:
        try:
            parsed = urllib.parse.urlsplit(location)
            if (not location or any(ord(char) <= 32 for char in location)
                    or parsed.scheme != 'https' or parsed.hostname != 'media-static.fnnas.com'
                    or parsed.port not in {None, 443} or parsed.username is not None
                    or parsed.password is not None or parsed.fragment
                    or not re.fullmatch(r'/(?:images_w|t/p)/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)', parsed.path, re.I)):
                raise ValueError()
            if parsed.query and not re.fullmatch(r'x-oss-process(?:%3D|=)(?:image|style)(?:%2F|/)[A-Za-z0-9_,%/-]+', parsed.query, re.I):
                raise ValueError()
        except (ValueError, TypeError):
            raise FnCloudError('飞牛云图片重定向地址不受支持') from None
        return location

    def _open_image(self, request):
        try:
            return self._open(request), request.full_url
        except urllib.error.HTTPError as exc:
            if exc.code != 302:
                raise
            try:
                location = self._cdn_location(exc.headers.get('Location', ''))
            finally:
                exc.close()
        # 仅一次已验证的官方 CDN 跳转；绝不转发源站签名。
        cdn_request = urllib.request.Request(location, method='GET')
        return self._open(cdn_request), location

    def download(self, path: str, *, size: str = 'original') -> bytes:
        if (not isinstance(path, str)
                or not self.PATH.fullmatch(path)
                or size not in {'original', 'w500'}):
            raise FnCloudError('无效的飞牛云图片路径或尺寸')
        remote_path = f'/t/p/{size}{path}'
        url = 'https://mediasvc.fnnas.com' + remote_path
        request = urllib.request.Request(url, headers={'authx': self._sign(b'', remote_path)}, method='GET')
        try:
            response, expected_url = self._open_image(request)
            with response:
                if response.geturl() != expected_url:
                    raise FnCloudError('飞牛云图片下载不允许额外重定向')
                mime = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
                data = response.read(25 * 1024 * 1024 + 1)
            if not data or len(data) > 25 * 1024 * 1024:
                raise FnCloudError('飞牛云图片为空或超过 25 MB')
            is_valid_mime = not mime or mime in {
                'image/jpeg', 'image/jpg', 'image/pjpeg',
                'image/png', 'image/webp',
                'application/octet-stream', 'binary/octet-stream'
            } or mime.startswith('image/')
            is_jpeg = data.startswith(b'\xff\xd8\xff') and is_valid_mime
            is_png = data.startswith(b'\x89PNG\r\n\x1a\n') and is_valid_mime
            is_webp = data.startswith(b'RIFF') and data[8:12] == b'WEBP' and is_valid_mime
            if not (is_jpeg or is_png or is_webp):
                raise FnCloudError('飞牛云返回的内容不是有效图片')
            return data
        except FnCloudError:
            raise
        except urllib.error.HTTPError as exc:
            raise FnCloudError(f'飞牛云图片下载失败（HTTP {exc.code}）') from None
        except Exception:
            raise FnCloudError('飞牛云图片下载失败') from None
