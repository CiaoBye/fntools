"""TMDB 官方只读图片接口；密钥只在服务端使用。"""
from __future__ import annotations
import json
import re
import urllib.error
import urllib.parse
import urllib.request


class TmdbError(RuntimeError):
    pass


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
            opener = urllib.request.build_opener(urllib.request.ProxyHandler(
                {'http': self.proxy_url, 'https': self.proxy_url}))
            return opener.open(request, timeout=self.timeout)
        return urllib.request.urlopen(request, timeout=self.timeout)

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
                data = json.load(response)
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
                data = json.load(response)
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
            with self._open(url) as response:
                if urllib.parse.urlsplit(response.url).hostname != 'image.tmdb.org':
                    raise TmdbError('图片被重定向至非 TMDB 地址')
                if not response.headers.get('Content-Type', '').startswith('image/'):
                    raise TmdbError('TMDB 返回的内容不是图片')
                data = response.read(25 * 1024 * 1024 + 1)
            if not data or len(data) > 25 * 1024 * 1024:
                raise TmdbError('图片为空或超过 25 MB')
            return data
        except TmdbError:
            raise
        except Exception:
            raise TmdbError('下载 TMDB 图片失败') from None
