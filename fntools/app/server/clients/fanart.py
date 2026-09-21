"""Fanart.tv 官方只读图片接口；密钥只在服务端使用。"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request


class FanartError(RuntimeError):
    pass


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
        self.proxy_url = proxy_url.strip()
        if self.proxy_url:
            parsed = urllib.parse.urlsplit(self.proxy_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path not in {"", "/"}
            ):
                raise FanartError("Fanart 出站代理须为不含账号密码的 HTTP(S) 地址")

    def _open(self, request):
        if self.proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(
                    {"http": self.proxy_url, "https": self.proxy_url}
                )
            )
            return opener.open(request, timeout=self.timeout)
        return urllib.request.urlopen(request, timeout=self.timeout)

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
            endpoint = f"{self.API}/movies/{target_id}"
        else:
            target_id = (
                str(tvdb_id).strip()
                or (str(imdb_id).strip() if imdb_id and imdb_id.startswith("tt") else "")
                or str(item_id).strip()
            )
            if not target_id:
                raise FanartError("缺少有效的剧集 ID（TVDB 或 TMDB ID）")
            endpoint = f"{self.API}/tv/{target_id}"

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
                data = json.load(response)
        except urllib.error.HTTPError as exc:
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
            with self._open(target_url) as response:
                resp_url = response.url
                parsed = urllib.parse.urlsplit(resp_url)
                if parsed.hostname != "assets.fanart.tv":
                    raise FanartError("图片被重定向至非 Fanart 地址")
                ctype = response.headers.get("Content-Type", "").lower()
                data = response.read(25 * 1024 * 1024 + 1)
                return ctype, data

        try:
            try:
                ctype, data = _do_fetch(url)
            except urllib.error.HTTPError as err:
                # 若缩略图不存在（个别新图片无 preview），尝试原图兜底
                if preview and err.code == 404:
                    fallback_url = self.image_url(path, preview=False)
                    ctype, data = _do_fetch(fallback_url)
                else:
                    raise
        except FanartError:
            raise
        except Exception:
            raise FanartError("下载 Fanart 图片失败") from None

        if not data or len(data) > 25 * 1024 * 1024:
            raise FanartError("Fanart 图片为空或超过 25 MB")

        is_valid_magic = (
            data.startswith(b"\xff\xd8\xff")  # JPEG
            or data.startswith(b"\x89PNG\r\n\x1a\n")  # PNG
            or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")  # WEBP
        )
        if not (ctype.startswith("image/") or is_valid_magic):
            raise FanartError("Fanart 返回的内容不是有效图片")

        return data
