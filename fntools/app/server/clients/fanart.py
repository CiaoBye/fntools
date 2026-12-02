"""Fanart.tv 官方只读图片接口；密钥只在服务端使用。"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from clients import http_ipv4, image_format


class FanartError(RuntimeError):
    pass


_MAX_IMAGE = 25 * 1024 * 1024
_MAX_JSON = 16 * 1024 * 1024
_MAX_REDIRECTS = 3
_ASSETS_HOST = "assets.fanart.tv"


class FanartClient:
    API = "https://webservice.fanart.tv/v3"
    ASSETS_CDN = "https://assets.fanart.tv"
    # 允许 /fanart/... 或 /preview/... 或 /bigpreview/... 的标准图片格式路径，防路径穿越
    PATH = re.compile(
        r"^/(?:fanart|preview|bigpreview)(?:/(?!\.\.(?:/|$))[A-Za-z0-9_.~%+-]+)+\.(?:jpg|jpeg|png|webp)$",
        re.I,
    )

    def __init__(
        self,
        api_key: str = "",
        *,
        client_key: str = "",
        timeout: int = 30,
        proxy_url: str = "",
    ):
        self.api_key = (api_key or "").strip()
        self.client_key = (client_key or "").strip()
        self.timeout = timeout
        self.proxy_url = http_ipv4.validate_http_proxy_url(
            proxy_url,
            err_cls=FanartError,
            err_msg="Fanart 出站代理须为不含账号密码的 HTTP(S) 地址",
        )

    def _open(self, request):
        return http_ipv4.open_same_origin_request(
            request,
            timeout=self.timeout,
            proxy_url=self.proxy_url,
            use_ipv4=True,
            err_cls=FanartError,
            err_msg="Fanart API 请求被跨源重定向，已拒绝",
        )

    def _open_no_redirect(self, request):
        return http_ipv4.open_with_no_redirect(
            request, timeout=self.timeout, proxy_url=self.proxy_url
        )

    def _open_image(self, url: str):
        """逐跳校验主机（仅 https://assets.fanart.tv），最多跟随 3 次重定向。"""
        return http_ipv4.open_https_host_redirects(
            url,
            allowed_host=_ASSETS_HOST,
            open_fn=self._open_no_redirect,
            max_redirects=_MAX_REDIRECTS,
            err_cls=FanartError,
            foreign_msg="图片被重定向至非 Fanart 地址",
            missing_loc_msg="Fanart 图片重定向缺少目标地址",
            too_many_msg="Fanart 图片重定向次数过多",
        )

    def images(
        self,
        category: str,
        item_id: str,
        *,
        tvdb_id: str = "",
        imdb_id: str = "",
    ) -> dict:
        category = category.lower()
        if category not in {"movie", "tv"}:
            raise FanartError("不支持的媒体类型（Fanart 仅支持电影和剧集）")
        if not self.api_key:
            raise FanartError("请先在工具箱配置 Fanart API Key（可前往 fanart.tv 免费申请）")

        # 电影优先支持 TMDB ID / IMDb ID；剧集优先支持 TVDB ID / TMDB ID
        if category == "movie":
            target_id = str(item_id).strip()
            if imdb_id and imdb_id.startswith("tt"):
                target_id = imdb_id.strip()
            if not target_id:
                raise FanartError("缺少有效的电影 ID")
        else:
            target_id = (
                str(tvdb_id).strip()
                or (str(imdb_id).strip() if imdb_id and imdb_id.startswith("tt") else "")
                or str(item_id).strip()
            )
            if not target_id:
                raise FanartError("缺少有效的剧集 ID（TVDB 或 TMDB ID）")

        if not re.fullmatch(r"(?:tt)?[0-9]+", target_id):
            raise FanartError("无效的 Fanart 媒体 ID")
        resource = "movies" if category == "movie" else "tv"
        endpoint = f"{self.API}/{resource}/{target_id}"

        headers = {
            "Accept": "application/json",
            "api-key": self.api_key,
        }
        params = {"api_key": self.api_key}
        if self.client_key:
            headers["client-key"] = self.client_key
            params["client_key"] = self.client_key

        url = endpoint + "?" + urllib.parse.urlencode(params)

        try:
            with self._open(urllib.request.Request(url, headers=headers)) as response:
                data = http_ipv4.read_json_limited(
                    response, _MAX_JSON, err_cls=FanartError, oversize_msg="Fanart 响应超过大小上限"
                )
        except FanartError:
            raise
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                # 404 说明 Fanart 暂无该影片的图片，返回空结果
                return {}
            if exc.code in {401, 403}:
                raise FanartError(f"Fanart API Key 无效或未授权（HTTP {exc.code}）") from None
            raise FanartError(f"Fanart 请求失败（HTTP {exc.code}）") from None
        except Exception:
            # 异常可能带含 api_key 的 URL，绝不将原异常暴露给前端或日志
            raise FanartError("Fanart 连接或响应解析失败") from None

        if not isinstance(data, dict):
            raise FanartError("Fanart 未返回有效图片数据")
        return data

    @classmethod
    def image_url(cls, path: str, *, preview: bool = False) -> str:
        if not isinstance(path, str) or not cls.PATH.fullmatch(path):
            raise FanartError("无效的 Fanart 图片路径")
        clean_path = path
        if preview and clean_path.startswith("/fanart/"):
            clean_path = clean_path.replace("/fanart/", "/preview/", 1)
        elif not preview and (clean_path.startswith("/preview/") or clean_path.startswith("/bigpreview/")):
            clean_path = re.sub(r"^/(?:preview|bigpreview)/", "/fanart/", clean_path, count=1)
        return cls.ASSETS_CDN + clean_path

    @classmethod
    def preview_url(cls, path: str) -> str:
        return cls.image_url(path, preview=True)

    def download(self, path: str, *, preview: bool = False) -> bytes:
        url = self.image_url(path, preview=preview)

        def _do_fetch(target_url: str) -> tuple[str, bytes]:
            with self._open_image(target_url) as response:
                resp_url = getattr(response, "url", None) or target_url
                parsed = urllib.parse.urlsplit(resp_url)
                if parsed.hostname != _ASSETS_HOST:
                    raise FanartError("图片被重定向至非 Fanart 地址")
                ctype = response.headers.get("Content-Type", "").lower()
                data = response.read(_MAX_IMAGE + 1)
                return ctype, data

        try:
            try:
                ctype, data = _do_fetch(url)
            except urllib.error.HTTPError as exc:
                exc.close()
                # 若缩略图不存在（个别新图片无 preview），尝试原图兜底
                if preview and exc.code == 404:
                    fallback_url = self.image_url(path, preview=False)
                    ctype, data = _do_fetch(fallback_url)
                else:
                    raise FanartError("下载 Fanart 图片失败") from None
        except FanartError:
            raise
        except urllib.error.HTTPError as exc:
            exc.close()
            raise FanartError("下载 Fanart 图片失败") from None
        except Exception:
            raise FanartError("下载 Fanart 图片失败") from None

        if not data or len(data) > _MAX_IMAGE:
            raise FanartError("Fanart 图片为空或超过 25 MB")

        if not image_format.is_raster_image(data):
            raise FanartError("Fanart 返回的内容不是有效图片")

        return data
