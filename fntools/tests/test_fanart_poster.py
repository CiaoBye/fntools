import atexit
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
os.environ["TRIM_PKGVAR"] = tempfile.mkdtemp(prefix="fntools-fanart-test-")
atexit.register(shutil.rmtree, os.environ["TRIM_PKGVAR"], ignore_errors=True)

from clients.fanart import FanartClient, FanartError
from clients.media import ApiResponse
from patches.poster_search_all_langs import (
    PosterSearchAllLanguages,
    prepare_image_transform,
    make_image_call,
)
from core import store


class FanartTests(unittest.TestCase):
    def test_missing_api_key_raises_friendly_error(self):
        client = FanartClient("")
        with self.assertRaisesRegex(FanartError, "请先在工具箱配置 Fanart API Key"):
            client.images("movie", "120")

    def test_movie_request_uses_tmdb_or_imdb_id(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"name":"Test","movieposter":[]}'

        with patch("urllib.request.urlopen", return_value=response) as req:
            client = FanartClient("fake-fanart-key")
            client.images("movie", "120")
            url = req.call_args.args[0].full_url
            self.assertIn("/movies/120?api_key=fake-fanart-key", url)
            self.assertEqual(req.call_args.args[0].get_header("Api-key"), "fake-fanart-key")

        # IMDb ID takes priority if present for movies
        with patch("urllib.request.urlopen", return_value=response) as req:
            client = FanartClient("fake-fanart-key")
            client.images("movie", "120", imdb_id="tt0120737")
            url = req.call_args.args[0].full_url
            self.assertIn("/movies/tt0120737?api_key=fake-fanart-key", url)

    def test_tv_request_uses_tvdb_or_item_id(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"name":"Test TV","tvposter":[]}'

        with patch("urllib.request.urlopen", return_value=response) as req:
            client = FanartClient("fake-fanart-key")
            client.images("tv", "999", tvdb_id="12345")
            url = req.call_args.args[0].full_url
            self.assertIn("/tv/12345?api_key=fake-fanart-key", url)

    def test_invalid_provider_ids_never_become_request_paths(self):
        client = FanartClient("fake-fanart-key")
        with patch.object(client, "_open") as send:
            for category, item_id, kwargs in (
                    ("movie", "../123", {}),
                    ("movie", "123/456", {}),
                    ("movie", "123?client_key=abc", {}),
                    ("movie", "123", {"imdb_id": "tt123#456"}),
                    ("tv", "123%2F456", {}),
                    ("tv", "999", {"tvdb_id": "123\\456"}),
                    ("tv", "999", {"imdb_id": "tt123.."})):
                with self.subTest(category=category, item_id=item_id, kwargs=kwargs):
                    with self.assertRaisesRegex(FanartError, "无效的 Fanart 媒体 ID"):
                        client.images(category, item_id, **kwargs)
        send.assert_not_called()

    def test_404_returns_empty_dict(self):
        body = io.BytesIO()
        err = HTTPError("https://webservice.fanart.tv/v3/movies/1", 404, "Not Found", {}, body)
        with patch("urllib.request.urlopen", side_effect=err):
            client = FanartClient("fake-fanart-key")
            res = client.images("movie", "1")
            self.assertEqual(res, {})
        self.assertTrue(body.closed)

    def test_preview_and_original_http_errors_are_both_closed(self):
        path = "/fanart/movies/120/movieposter/example.jpg"
        preview_body, original_body = io.BytesIO(), io.BytesIO()
        missing = HTTPError(FanartClient.preview_url(path), 404, "Not Found", {}, preview_body)
        denied = HTTPError(FanartClient.image_url(path), 403, "Forbidden", {}, original_body)
        client = FanartClient("fake-fanart-key")
        with patch.object(client, "_open_image", side_effect=[missing, denied]) as open_image:
            with self.assertRaises(FanartError):
                client.download(path, preview=True)
        self.assertEqual(open_image.call_count, 2)
        self.assertTrue(preview_body.closed)
        self.assertTrue(original_body.closed)

    def test_token_and_errors_do_not_expose_credentials(self):
        with patch("urllib.request.urlopen", side_effect=RuntimeError("secret-private-key-leak")):
            with self.assertRaises(FanartError) as caught:
                FanartClient("secret-private-key-leak").images("movie", "120")
            self.assertNotIn("secret-private-key-leak", str(caught.exception))

    def test_cdn_rejects_arbitrary_urls_and_traversal(self):
        for path in [
            "https://evil.test/x.jpg",
            "/../x.jpg",
            "//evil.test/x.jpg",
            "/fanart/../evil.jpg",
            "/fanart/movies/120/movieposter/x.jpg?secret=1",
            "not-a-path",
        ]:
            with self.assertRaises(FanartError):
                FanartClient.image_url(path)

    def test_image_url_and_preview_url_transformation(self):
        full = "/fanart/movies/120/movieposter/example.jpg"
        self.assertEqual(
            FanartClient.image_url(full, preview=False),
            "https://assets.fanart.tv/fanart/movies/120/movieposter/example.jpg",
        )
        self.assertEqual(
            FanartClient.preview_url(full),
            "https://assets.fanart.tv/preview/movies/120/movieposter/example.jpg",
        )

    def test_proxy_used_for_api_and_download(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"movieposter":[]}'
        opener = Mock()
        opener.open.return_value = response

        with patch("urllib.request.build_opener", return_value=opener) as build:
            client = FanartClient("key", proxy_url="http://nas:1080")
            client.images("movie", "120")
            self.assertEqual(
                build.call_args.args[0].proxies,
                {"http": "http://nas:1080", "https": "http://nas:1080"},
            )
            response.url = "https://assets.fanart.tv/fanart/movies/120/movieposter/a.jpg"
            response.headers = {"Content-Type": "image/jpeg"}
            response.read.return_value = b"\xff\xd8\xffjpeg"
            self.assertEqual(client.download("/fanart/movies/120/movieposter/a.jpg"), b"\xff\xd8\xffjpeg")

    def test_download_rejects_redirect_to_foreign_host(self):
        import io
        import urllib.error
        # 重定向不再自动跟随：先校验 Location 主机，外部地址根本不会被请求。
        redirect = urllib.error.HTTPError(
            "https://assets.fanart.tv/fanart/movies/120/movieposter/a.jpg", 302, "Found",
            {"Location": "https://evil.example.com/a.jpg"}, io.BytesIO())
        opener = Mock()
        opener.open.side_effect = redirect
        with patch("urllib.request.build_opener", return_value=opener):
            client = FanartClient("key")
            with self.assertRaisesRegex(FanartError, "非 Fanart 地址"):
                client.download("/fanart/movies/120/movieposter/a.jpg")
        self.assertEqual(opener.open.call_count, 1)
        # 最终地址仍做纵深校验
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.url = "https://evil.example.com/a.jpg"
        opener = Mock()
        opener.open.return_value = response
        with patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaisesRegex(FanartError, "非 Fanart 地址"):
                FanartClient("key").download("/fanart/movies/120/movieposter/a.jpg")

    def test_results_map_movie_and_tv_artwork_types(self):
        media = Mock()
        media.library_entries.return_value = [{"guid": "gm", "type": "Movie", "trim_id": "tm120"}]

        fanart = Mock()
        fanart.images.return_value = {
            "movieposter": [
                {"url": "https://assets.fanart.tv/fanart/movies/120/movieposter/p1.jpg", "lang": "zh"},
                {"url": "https://assets.fanart.tv/fanart/movies/120/movieposter/p2.jpg", "lang": "00"},
                {"url": "https://assets.fanart.tv/fanart/movies/120/movieposter/p1.jpg", "lang": "zh"},  # dup
            ],
            "moviebackground": [
                {"url": "https://assets.fanart.tv/fanart/movies/120/moviebackground/b1.jpg", "lang": "en"}
            ],
            "hdmovielogo": [
                {"url": "https://assets.fanart.tv/fanart/movies/120/hdmovielogo/l1.png", "lang": "en"}
            ],
        }
        fanart.preview_url.side_effect = FanartClient.preview_url

        store.CONFIG.set("fanart_token", "test-token")
        with patch("patches.poster_search_all_langs.MediaClient", return_value=media), \
             patch("patches.poster_search_all_langs.FanartClient", return_value=fanart) as cls:
            cls.PATH = FanartClient.PATH
            p = PosterSearchAllLanguages()

            # Posters
            data_posters, _, _ = p._images({"guid": "gm", "photo_type": "posters", "source": "fanart"})
            self.assertEqual(len(data_posters["images"]), 2)
            self.assertEqual(data_posters["images"][0]["language"], "zh")
            self.assertIsNone(data_posters["images"][1]["language"])
            self.assertEqual(data_posters["images"][0]["fntools_fanart_path"], "/fanart/movies/120/movieposter/p1.jpg")

            # Backdrops
            data_backdrops, _, _ = p._images({"guid": "gm", "photo_type": "backdrops", "source": "fanart"})
            self.assertEqual(len(data_backdrops["images"]), 1)
            self.assertEqual(data_backdrops["images"][0]["fntools_fanart_path"], "/fanart/movies/120/moviebackground/b1.jpg")

            # Logos
            data_logos, _, _ = p._images({"guid": "gm", "photo_type": "logos", "source": "fanart"})
            self.assertEqual(len(data_logos["images"]), 1)
            self.assertEqual(data_logos["images"][0]["fntools_fanart_path"], "/fanart/movies/120/hdmovielogo/l1.png")

    def test_tv_show_resolves_tvdb_id_from_tmdb_external_ids(self):
        media = Mock()
        media.library_entries.return_value = [{"guid": "gtv", "type": "TV", "trim_id": "tt244601"}]

        fanart = Mock()
        fanart.images.return_value = {
            "tvposter": [{"url": "https://assets.fanart.tv/fanart/tv/12345/tvposter/show.jpg", "lang": "en"}]
        }
        fanart.preview_url.side_effect = FanartClient.preview_url

        tmdb = Mock()
        tmdb.external_ids.return_value = {"tvdb_id": 12345, "imdb_id": "tt98765"}

        store.CONFIG.set("fanart_token", "test-token")
        store.CONFIG.set("tmdb_token", "test-tmdb-token")
        with patch("patches.poster_search_all_langs.MediaClient", return_value=media), \
             patch("patches.poster_search_all_langs.FanartClient", return_value=fanart) as fanart_cls, \
             patch("patches.poster_search_all_langs.TmdbClient", return_value=tmdb):
            fanart_cls.PATH = FanartClient.PATH
            p = PosterSearchAllLanguages()
            data, _, _ = p._images({"guid": "gtv", "photo_type": "posters", "source": "fanart"})

            tmdb.external_ids.assert_called_once_with("tv", "244601")
            fanart.images.assert_called_once_with("tv", "244601", tvdb_id="12345", imdb_id="tt98765")
            self.assertEqual(data["images"][0]["fntools_fanart_path"], "/fanart/tv/12345/tvposter/show.jpg")

    def test_import_only_selected_fanart_candidate(self):
        p = PosterSearchAllLanguages()
        store.set_patch_state(p.meta.id, enabled=True)
        media = Mock()
        media.upload_image.return_value = ApiResponse(
            ok=True, status=200, data={"data": {"hash_path": "img/fanart.jpg", "filename": "fanart.jpg"}}
        )
        fanart = Mock()
        fanart.download.return_value = b"\xff\xd8\xff\xe0jpeg-image-bytes"
        data = {"images": [{"fntools_fanart_path": "/fanart/movies/120/movieposter/b.jpg"}]}
        p._images = Mock(return_value=(data, media, fanart))

        status, result = p.handle_request(
            "POST",
            "/import",
            {"path": "/fanart/movies/120/movieposter/b.jpg", "photo_type": "posters", "source": "fanart"},
        )
        self.assertEqual(status, 200, result)
        fanart.download.assert_called_once_with("/fanart/movies/120/movieposter/b.jpg")
        media.upload_image.assert_called_once()
        self.assertEqual(media.upload_image.call_args.kwargs["image_type"], "poster")

        # Foreign path rejected
        status, _ = p.handle_request(
            "POST",
            "/import",
            {"path": "/fanart/movies/120/movieposter/foreign.jpg", "photo_type": "posters", "source": "fanart"},
        )
        self.assertEqual(status, 400)

    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_three_sources_switching_and_error_handling_in_js(self):
        transformed, n = prepare_image_transform((Path(__file__).parent / "fixtures/media_poster.js").read_text())
        self.assertEqual(n, 6)

        # Ensure all 3 buttons are generated
        self.assertIn('"飞牛"', transformed)
        self.assertIn('"TMDB"', transformed)
        self.assertIn('"Fanart"', transformed)

        service = transformed.split("run:d}=nr(", 1)[1].split(",{onSuccess:", 1)[0]
        script = """
        const n = { guid: 'g' }, location = { protocol: 'http:', hostname: 'nas' }, Me = { info(){}, error(){} };
        let nativeCalls = 0, tmdbCalls = 0, fanartCalls = 0;
        let failFanart = true;
        const B = { image: { getFromCloud: async () => { nativeCalls++; return { data: { images: [{ filename: 'native.jpg' }] } }; } } };
        const Ze = async () => {};
        global.fetch = async (url, opts) => {
            const body = opts && opts.body ? JSON.parse(opts.body) : {};
            if (body.source === 'tmdb') {
                tmdbCalls++;
                return { ok: true, json: async () => ({ ok: true, data: { images: [{ filename: 'tmdb.jpg' }] } }) };
            }
            if (body.source === 'fanart') {
                fanartCalls++;
                if (failFanart) throw Error('fanart failed');
                return { ok: true, json: async () => ({ ok: true, data: { images: [{ filename: 'fanart.jpg' }] } }) };
            }
            nativeCalls++;
            return { ok: true, json: async () => ({ ok: true, data: { images: [{ filename: 'native.jpg' }] } }) };
        };

        const service = SERVICE;
        (async () => {
            // 1. Default is native
            const defRes = await service();
            if (defRes.images[0].filename !== 'native.jpg' || tmdbCalls !== 0 || fanartCalls !== 0) {
                throw Error('default should be native');
            }

            // 2. TMDB source
            const tmdbRes = await service(0, 'tmdb');
            if (tmdbRes.images[0].filename !== 'tmdb.jpg' || tmdbCalls !== 1) {
                throw Error('tmdb failed');
            }

            // 3. Fanart failure propagates independently
            try {
                await service(0, 'fanart');
                throw Error('expected fanart failure');
            } catch (err) {
                if (err.message !== 'fanart failed') throw err;
            }

            // 4. Native still works after fanart error
            const natRes = await service(0, 'native');
            if (natRes.images[0].filename !== 'native.jpg') {
                throw Error('native after fanart failed');
            }

            // 5. Fanart recovery
            failFanart = false;
            const fanRes = await service(0, 'fanart');
            if (fanRes.images[0].filename !== 'fanart.jpg') {
                throw Error('fanart recovery failed');
            }
        })().catch(err => {
            console.error(err);
            process.exit(1);
        });
        """.replace("SERVICE", service)

        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_fanart_preview_proxy_transformation(self):
        call = make_image_call("params", proxy_url="https://toolbox.example")
        script = """
        const params = { guid: 'g' };
        global.fetch = async () => ({
            ok: true,
            json: async () => ({
                ok: true,
                data: {
                    images: [
                        { filename: 'fanart.jpg', fntools_fanart_path: '/fanart/movies/120/movieposter/a.jpg' },
                        { filename: 'tmdb.jpg', fntools_tmdb_path: '/tmdb.jpg' },
                        { filename: 'native.jpg', hash_path: 'native' }
                    ]
                }
            })
        });
        (async () => {
            const result = await CALL;
            const imgs = result.data.images;
            if (imgs[0].fntools_preview !== 'https://toolbox.example/api/fanart-preview?path=%2Ffanart%2Fmovies%2F120%2Fmovieposter%2Fa.jpg') {
                process.exit(2);
            }
            if (imgs[1].fntools_preview !== 'https://toolbox.example/api/tmdb-preview?path=%2Ftmdb.jpg') {
                process.exit(3);
            }
            if (imgs[2].fntools_preview !== undefined) {
                process.exit(4);
            }
        })().catch(e => { console.error(e); process.exit(1); });
        """.replace("CALL", call)
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_fanart_selection_imports_before_confirm(self):
        transformed, _ = prepare_image_transform((Path(__file__).parent / "fixtures/media_poster.js").read_text())
        expression = transformed.split("m=z(async()=>", 1)[1].split("),h=", 1)[0]
        script = """
        let selected = null, closed = false, importPayload = null;
        const location = { protocol: 'http:', hostname: 'nas' }, z = x => x, p = false, Me = { info(){}, error(e){ throw Error(e); } }, i = x => x;
        const a = { filename: 'fanart.jpg', fntools_fanart_path: '/fanart/movies/120/movieposter/f.jpg' };
        const o = x => {}, r = x => selected = x, e = () => closed = true, n = { guid: 'g', photo_type: 'posters' };
        global.fetch = async (url, opts) => {
            importPayload = JSON.parse(opts.body);
            return { ok: true, json: async () => ({ ok: true, data: { filename: 'imported.jpg', hash_path: 'img/imported.jpg' } }) };
        };
        const action = z(async () => EXPR);
        (async () => {
            await action();
            if (!closed) process.exit(2);
            if (!importPayload || importPayload.source !== 'fanart' || importPayload.path !== '/fanart/movies/120/movieposter/f.jpg') {
                process.exit(3);
            }
            if (!selected || selected.hash_path !== 'img/imported.jpg') {
                process.exit(4);
            }
        })().catch(e => { console.error(e); process.exit(1); });
        """.replace("EXPR", expression)
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_path_regex_supports_dots_and_plus_and_spaces(self):
        valid = [
            "/fanart/movies/120/movieposter/iron-man-2.0-123.jpg",
            "/fanart/movies/120/movieposter/mr.-robot.png",
            "/preview/movies/120/movieposter/iron-man-2.0-123.jpg",
            "/bigpreview/movies/120/movieposter/iron-man-2.0-123.jpg",
            "/fanart/tv/12345/tvposter/show.s01.e01.jpg",
            "/fanart/movies/120/hdmovielogo/logo+special.png",
        ]
        for p in valid:
            self.assertTrue(bool(FanartClient.PATH.fullmatch(p)), f"Should be valid: {p}")
            self.assertTrue(FanartClient.image_url(p).startswith("https://assets.fanart.tv/"))

        invalid = [
            "/fanart/../evil.jpg",
            "/fanart/movies/../120/movieposter/x.jpg",
            "/../x.jpg",
            "//evil.com/x.jpg",
            "/fanart/movies/120/movieposter/x.jpg?foo=bar",
        ]
        for p in invalid:
            self.assertFalse(bool(FanartClient.PATH.fullmatch(p)), f"Should be invalid: {p}")

    def test_image_url_converts_preview_to_fanart_when_downloading(self):
        self.assertEqual(
            FanartClient.image_url("/preview/movies/120/movieposter/a.jpg", preview=False),
            "https://assets.fanart.tv/fanart/movies/120/movieposter/a.jpg",
        )
        self.assertEqual(
            FanartClient.image_url("/bigpreview/movies/120/movieposter/a.jpg", preview=False),
            "https://assets.fanart.tv/fanart/movies/120/movieposter/a.jpg",
        )

    def test_tv_show_reads_tvdb_id_from_item_info_when_missing_in_library_entries(self):
        media = Mock()
        media.library_entries.return_value = [{"guid": "gtv-light", "type": "TV", "trim_id": "tt999"}]
        media.item_info.return_value = ApiResponse(
            ok=True, status=200, data={"data": {"guid": "gtv-light", "tvdb_id": 54321, "imdb_id": "tt12345"}}
        )

        fanart = Mock()
        fanart.images.return_value = {
            "tvposter": [{"url": "https://assets.fanart.tv/fanart/tv/54321/tvposter/show.jpg", "lang": "en"}]
        }
        fanart.preview_url.side_effect = FanartClient.preview_url

        store.CONFIG.set("fanart_token", "test-token")
        store.CONFIG.set("tmdb_token", "")
        with patch("patches.poster_search_all_langs.MediaClient", return_value=media), \
             patch("patches.poster_search_all_langs.FanartClient", return_value=fanart) as fanart_cls:
            fanart_cls.PATH = FanartClient.PATH
            p = PosterSearchAllLanguages()
            data, _, _ = p._images({"guid": "gtv-light", "photo_type": "posters", "source": "fanart"})

            media.item_info.assert_called_once_with("gtv-light")
            fanart.images.assert_called_once_with("tv", "999", tvdb_id="54321", imdb_id="tt12345")
            self.assertEqual(data["images"][0]["fntools_fanart_path"], "/fanart/tv/54321/tvposter/show.jpg")

    def test_tv_show_missing_tvdb_and_no_tmdb_token_raises_friendly_error(self):
        media = Mock()
        media.library_entries.return_value = [{"guid": "gtv-none", "type": "TV", "trim_id": "tt999"}]
        media.item_info.return_value = ApiResponse(ok=True, status=200, data={"data": {"guid": "gtv-none"}})

        store.CONFIG.set("fanart_token", "test-token")
        store.CONFIG.set("tmdb_token", "")
        with patch("patches.poster_search_all_langs.MediaClient", return_value=media):
            p = PosterSearchAllLanguages()
            with self.assertRaisesRegex(ValueError, "Fanart 剧集海报需 TVDB ID"):
                p._images({"guid": "gtv-none", "photo_type": "posters", "source": "fanart"})


if __name__ == "__main__":
    unittest.main()
