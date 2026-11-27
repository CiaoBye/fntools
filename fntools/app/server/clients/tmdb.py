"""TMDB 官方只读图片接口；密钥只在服务端使用。"""
from __future__ import annotations
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from clients import http_ipv4


class TmdbError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不自动跟随重定向：由调用方逐跳校验主机后再请求。"""
    def redirect_request(self, *args, **kwargs):
        return None


_MAX_IMAGE = 25 * 1024 * 1024
_MAX_JSON = 16 * 1024 * 1024
_MAX_REDIRECTS = 3
_IMAGE_HOST = 'image.tmdb.org'


class TmdbClient:
    API = 'https://api.themoviedb.org/3'
    CDN = 'https://image.tmdb.org/t/p/'
    PATH = re.compile(r'/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)$', re.I)

    def __init__(self, credential: str, *, timeout: int = 30, proxy_url: str = ''):
        self.credential = (credential or '').strip()
        self.timeout = timeout
        self.proxy_url = proxy_url.strip()
        if self.proxy_url:
            parsed = urllib.parse.urlsplit(self.proxy_url)
            if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path not in {'', '/'}):
                raise TmdbError('TMDB 出站代理须为不含账号密码的 HTTP(S) 地址')

    def _open(self, request):
        if self.proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(
                    {'http': self.proxy_url, 'https': self.proxy_url}),
                _NoRedirect(),
            )
            return http_ipv4.open_same_origin(
                lambda r: opener.open(r, timeout=self.timeout),
                request,
                err_cls=TmdbError,
                err_msg='TMDB API 请求被跨源重定向，已拒绝',
            )
        if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
            return http_ipv4.open_same_origin(
                lambda r: urllib.request.urlopen(r, timeout=self.timeout),
                request,
                err_cls=TmdbError,
                err_msg='TMDB API 请求被跨源重定向，已拒绝',
            )
        return http_ipv4.open_same_origin(
            lambda r: self._open_no_redirect(r),
            request,
            err_cls=TmdbError,
            err_msg='TMDB API 请求被跨源重定向，已拒绝',
        )

    def _open_no_redirect(self, request):
        handlers = [_NoRedirect()]
        if self.proxy_url:
            handlers.insert(0, urllib.request.ProxyHandler(
                {'http': self.proxy_url, 'https': self.proxy_url}))
        elif getattr(urllib.request.build_opener, "__module__", "") == "urllib.request":
            return http_ipv4.build_opener(extra_handlers=[_NoRedirect()]).open(
                request, timeout=self.timeout)
        return urllib.request.build_opener(*handlers).open(request, timeout=self.timeout)

    @staticmethod
    def _check_image_url(url: str) -> str:
        try:
            parsed = urllib.parse.urlsplit(url)
            port = parsed.port
        except ValueError:
            raise TmdbError('图片被重定向至非 TMDB 地址') from None
        if (parsed.scheme != 'https' or parsed.hostname != _IMAGE_HOST or port not in {None, 443}
                or parsed.username is not None or parsed.password is not None):
            raise TmdbError('图片被重定向至非 TMDB 地址')
        return url

    def _open_image(self, url: str):
        """逐跳校验主机（仅 https://image.tmdb.org），最多跟随 3 次重定向。"""
        for _ in range(_MAX_REDIRECTS + 1):
            self._check_image_url(url)
            try:
                return self._open_no_redirect(urllib.request.Request(url, method='GET'))
            except urllib.error.HTTPError as exc:
                if exc.code not in {301, 302, 303, 307, 308}:
                    raise
                try:
                    location = exc.headers.get('Location', '') if exc.headers else ''
                finally:
                    exc.close()
                if not location:
                    raise TmdbError('TMDB 图片重定向缺少目标地址') from None
                url = urllib.parse.urljoin(url, location)
        raise TmdbError('TMDB 图片重定向次数过多')

    def images(self, category: str, tmdb_id: str) -> dict:
        if category not in {'movie', 'tv', 'collection', 'person'} or not str(tmdb_id).isdigit():
            raise TmdbError('不支持的媒体类型或无效 TMDB ID')
        if not self.credential:
            raise TmdbError('请先配置 TMDB API Key 或 Read Access Token')
        url = f'{self.API}/{category}/{tmdb_id}/images'
        headers = {'Accept': 'application/json'}
        if re.fullmatch(r'[0-9a-fA-F]{32}', self.credential):
            url += '?' + urllib.parse.urlencode({'api_key': self.credential})
        else:
            headers['Authorization'] = 'Bearer ' + self.credential.removeprefix('Bearer ').strip()
        # 不传 language：官方接口返回所有语言，不受影视界面语言限制。
        try:
            with self._open(urllib.request.Request(url, headers=headers)) as response:
                raw = response.read(_MAX_JSON + 1)
                if len(raw) > _MAX_JSON:
                    raise TmdbError('TMDB 响应超过大小上限')
                data = json.loads(raw)
        except TmdbError:
            raise
        except urllib.error.HTTPError as exc:
            raise TmdbError(f'TMDB 请求失败（HTTP {exc.code}）') from None
        except Exception:
            # 网络异常可能带含 api_key 的 URL，不能将原异常暴露给日志/前端。
            raise TmdbError('TMDB 连接或响应解析失败') from None
        if not isinstance(data, dict) or data.get('success') is False:
            raise TmdbError('TMDB 未返回有效图片数据')
        return data

    def external_ids(self, category: str, tmdb_id: str) -> dict:
        if category not in {'movie', 'tv'} or not str(tmdb_id).isdigit():
            raise TmdbError('不支持的媒体类型或无效 TMDB ID')
        if not self.credential:
            return {}
        url = f'{self.API}/{category}/{tmdb_id}/external_ids'
        headers = {'Accept': 'application/json'}
        if re.fullmatch(r'[0-9a-fA-F]{32}', self.credential):
            url += '?' + urllib.parse.urlencode({'api_key': self.credential})
        else:
            headers['Authorization'] = 'Bearer ' + self.credential.removeprefix('Bearer ').strip()
        try:
            with self._open(urllib.request.Request(url, headers=headers)) as response:
                raw = response.read(_MAX_JSON + 1)
                if len(raw) > _MAX_JSON:
                    return {}
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}


    @classmethod
    def image_url(cls, path: str, size: str = 'w500') -> str:
        if not isinstance(path, str) or not cls.PATH.fullmatch(path):
            raise TmdbError('无效的 TMDB 图片路径')
        if size not in {'w500', 'original'}:
            raise TmdbError('无效的图片尺寸')
        return cls.CDN + size + path

    def download(self, path: str, *, size: str = 'original') -> bytes:
        url = self.image_url(path, size)
        try:
            with self._open_image(url) as response:
                final = getattr(response, 'url', None) or url
                if urllib.parse.urlsplit(final).hostname != _IMAGE_HOST:
                    raise TmdbError('图片被重定向至非 TMDB 地址')
                if not response.headers.get('Content-Type', '').startswith('image/'):
                    raise TmdbError('TMDB 返回的内容不是图片')
                data = response.read(_MAX_IMAGE + 1)
            if not data or len(data) > _MAX_IMAGE:
                raise TmdbError('图片为空或超过 25 MB')
            is_valid_magic = (
                data.startswith(b'\xff\xd8\xff')
                or data.startswith(b'\x89PNG\r\n\x1a\n')
                or (data.startswith(b'RIFF') and data[8:12] == b'WEBP')
            )
            if not is_valid_magic:
                raise TmdbError('TMDB 返回的内容不是有效位图')
            return data
        except TmdbError:
            raise
        except Exception:
            raise TmdbError('下载 TMDB 图片失败') from None
