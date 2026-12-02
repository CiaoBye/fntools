"""TMDB 官方只读图片接口；密钥只在服务端使用。"""
from __future__ import annotations
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from clients import http_ipv4, image_format


class TmdbError(RuntimeError):
    pass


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
        self.proxy_url = http_ipv4.validate_http_proxy_url(
            proxy_url,
            err_cls=TmdbError,
            err_msg='TMDB 出站代理须为不含账号密码的 HTTP(S) 地址',
        )

    def _open(self, request):
        return http_ipv4.open_same_origin_request(
            request,
            timeout=self.timeout,
            proxy_url=self.proxy_url,
            use_ipv4=True,
            err_cls=TmdbError,
            err_msg='TMDB API 请求被跨源重定向，已拒绝',
        )

    def _open_no_redirect(self, request):
        return http_ipv4.open_with_no_redirect(
            request, timeout=self.timeout, proxy_url=self.proxy_url
        )

    def _open_image(self, url: str):
        """逐跳校验主机（仅 https://image.tmdb.org），最多跟随 3 次重定向。"""
        return http_ipv4.open_https_host_redirects(
            url,
            allowed_host=_IMAGE_HOST,
            open_fn=self._open_no_redirect,
            max_redirects=_MAX_REDIRECTS,
            err_cls=TmdbError,
            foreign_msg='图片被重定向至非 TMDB 地址',
            missing_loc_msg='TMDB 图片重定向缺少目标地址',
            too_many_msg='TMDB 图片重定向次数过多',
        )

    def _auth_request(self, endpoint: str) -> urllib.request.Request:
        headers = {'Accept': 'application/json'}
        url = endpoint
        if re.fullmatch(r'[0-9a-fA-F]{32}', self.credential):
            url += '?' + urllib.parse.urlencode({'api_key': self.credential})
        else:
            headers['Authorization'] = 'Bearer ' + self.credential.removeprefix('Bearer ').strip()
        return urllib.request.Request(url, headers=headers)

    def images(self, category: str, tmdb_id: str) -> dict:
        if category not in {'movie', 'tv', 'collection', 'person'} or not str(tmdb_id).isdigit():
            raise TmdbError('不支持的媒体类型或无效 TMDB ID')
        if not self.credential:
            raise TmdbError('请先配置 TMDB API Key 或 Read Access Token')
        req = self._auth_request(f'{self.API}/{category}/{tmdb_id}/images')
        # 不传 language：官方接口返回所有语言，不受影视界面语言限制。
        try:
            with self._open(req) as response:
                data = http_ipv4.read_json_limited(
                    response, _MAX_JSON, err_cls=TmdbError, oversize_msg='TMDB 响应超过大小上限'
                )
        except TmdbError:
            raise
        except urllib.error.HTTPError as exc:
            exc.close()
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
        req = self._auth_request(f'{self.API}/{category}/{tmdb_id}/external_ids')
        try:
            with self._open(req) as response:
                data = http_ipv4.read_json_limited(
                    response, _MAX_JSON, err_cls=TmdbError, oversize_msg='TMDB 响应超过大小上限'
                )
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
            if not image_format.is_raster_image(data):
                raise TmdbError('TMDB 返回的内容不是有效位图')
            return data
        except TmdbError:
            raise
        except Exception:
            raise TmdbError('下载 TMDB 图片失败') from None
