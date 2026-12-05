"""审计修复回归：影视相关客户端（fn_cloud / tmdb / fanart / emby / media）与影视补丁的独立修复点。"""
import atexit
import io
import os
import stat
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/server"))
if "TRIM_PKGVAR" not in os.environ:
    # 只在本文件负责创建时才登记清理；不能先 mkdtemp 再 setdefault，否则目录会遗留
    os.environ["TRIM_PKGVAR"] = tempfile.mkdtemp(prefix="fntools-audit-media-")
    atexit.register(shutil.rmtree, os.environ["TRIM_PKGVAR"], ignore_errors=True)

from clients import fn_cloud, media as media_mod
from clients.emby import EmbyClient
from clients.fanart import FanartClient, FanartError
from clients.media import MediaClient, discover_local_token
from clients.tmdb import TmdbClient, TmdbError
from patches.hide_no_avatar_actors import (BH_ANCHOR, MARKER, RU_ANCHOR, UH_ANCHOR,
                                           HideNoAvatarActors, make_filter_code,
                                           prepare_hide_actors_transform,
                                           restore_hide_actors_injection)
from patches.poster_search_all_langs import PosterSearchAllLanguages
from core.patch import PatchContext


def _elf(*extra: bytes) -> bytes:
    data = b"\x7fELF\x02\x01" + b"\x00" * 12 + struct.pack("<H", 62) + b"\x00" * 100
    data += b"%s_%s_%d_%d_%s_%s\x00nonce=%d&timestamp=%d&sign=%s\x00"
    return data + b"\x00".join(extra)


class FnCloudCacheTests(unittest.TestCase):
    def setUp(self):
        fn_cloud._clear_binary_cache()
        self.addCleanup(fn_cloud._clear_binary_cache)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "trim-media"
        self.path.write_bytes(_elf(fn_cloud._OFFICIAL_CLIENT_ID.encode(),
                                   fn_cloud._OFFICIAL_MATERIAL.encode()))

    def test_binary_read_once_and_reread_after_change(self):
        client = fn_cloud.FnCloudClient(self.path)
        real_open = Path.open
        opened = []

        def counting_open(p, *a, **kw):
            # 只统计对影视程序本身的读取；Python 3.11 的 read_text/write_bytes 也经由 Path.open
            if p == self.path and "w" not in (a[0] if a else kw.get("mode", "r")):
                opened.append(p)
            return real_open(p, *a, **kw)

        with patch.object(Path, "open", counting_open):
            for _ in range(5):
                client._sign(b"{}")
            self.assertTrue(client.check_compatibility()["compatible"])
            self.assertEqual(len(opened), 1)
            # 文件被替换（大小/mtime 变化）后才重新读取
            self.path.write_bytes(_elf(b"901388AD-0000-0000-0000-000000000000",
                                       fn_cloud._OFFICIAL_MATERIAL.encode()))
            os.utime(self.path, ns=(time.time_ns(), time.time_ns() + 10_000_000))
            opened.clear()
            result = client.check_compatibility()
            self.assertEqual(len(opened), 1)
        self.assertFalse(result["compatible"])
        with self.assertRaises(fn_cloud.FnCloudError):
            client._sign(b"{}")

    def test_concurrent_requests_share_one_read(self):
        client = fn_cloud.FnCloudClient(self.path)
        reads = []
        real_open = Path.open

        def slow_open(p, *a, **kw):
            reads.append(p)
            time.sleep(0.05)
            return real_open(p, *a, **kw)

        with patch.object(Path, "open", slow_open):
            threads = [threading.Thread(target=client._sign, args=(b"",)) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(reads), 1)

    def test_changed_client_id_is_incompatible_not_first_uuid(self):
        binary = _elf(b"11111111-2222-3333-4444-555555555555",
                      b"AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
                      fn_cloud._OFFICIAL_MATERIAL.encode())
        ok, msg, creds = fn_cloud.check_binary_compatibility(binary)
        self.assertFalse(ok)
        self.assertIsNone(creds)
        self.assertIn("client id 已变更", msg)
        self.path.write_bytes(binary)
        res = fn_cloud.FnCloudClient(self.path).check_compatibility()
        self.assertFalse(res["compatible"])
        self.assertEqual(res["status"], "incompatible")
        self.assertIn("需要 FnTools 适配", res["message"])

    def test_oversized_binary_is_not_read(self):
        client = fn_cloud.FnCloudClient(self.path)
        with patch.object(Path, "stat", return_value=SimpleNamespace(
                st_mode=stat.S_IFREG | 0o755, st_mtime_ns=1, st_size=fn_cloud._MAX_BINARY + 1)), \
                patch.object(Path, "open", side_effect=AssertionError("不应读取")):
            res = client.check_compatibility()
        self.assertFalse(res["compatible"])


def _response(url, body=b"\xff\xd8\xffimg", ctype="image/jpeg"):
    resp = Mock()
    resp.__enter__ = Mock(return_value=resp)
    resp.__exit__ = Mock(return_value=False)
    resp.url = url
    resp.headers = {"Content-Type": ctype}
    resp.read.return_value = body
    return resp


def _redirect(url, location):
    return urllib.error.HTTPError(url, 302, "Found", {"Location": location}, io.BytesIO())


class RedirectValidationTests(unittest.TestCase):
    def test_tmdb_rejects_foreign_redirect_before_requesting_it(self):
        opener = Mock()
        opener.open.side_effect = [_redirect("https://image.tmdb.org/t/p/original/a.jpg",
                                             "https://evil.test/a.jpg")]
        with patch("urllib.request.build_opener", return_value=opener) as build:
            with self.assertRaisesRegex(TmdbError, "非 TMDB"):
                TmdbClient("k").download("/a.jpg")
        from clients.http_ipv4 import NoRedirectHandler
        self.assertEqual(opener.open.call_count, 1)
        self.assertTrue(any(isinstance(h, NoRedirectHandler) for h in build.call_args.args))

    def test_tmdb_follows_same_host_redirect_up_to_three_hops(self):
        base = "https://image.tmdb.org/t/p/original/"
        opener = Mock()
        opener.open.side_effect = [_redirect(base + "a.jpg", "/t/p/original/b.jpg"),
                                   _response(base + "b.jpg")]
        with patch("urllib.request.build_opener", return_value=opener):
            self.assertEqual(TmdbClient("k").download("/a.jpg"), b"\xff\xd8\xffimg")
        self.assertEqual(opener.open.call_args_list[1].args[0].full_url, base + "b.jpg")
        opener = Mock()
        opener.open.side_effect = [_redirect(base + "a.jpg", base + "a.jpg") for _ in range(4)]
        with patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaisesRegex(TmdbError, "次数过多"):
                TmdbClient("k").download("/a.jpg")
        self.assertEqual(opener.open.call_count, 4)

    def test_fanart_rejects_http_downgrade_redirect(self):
        opener = Mock()
        opener.open.side_effect = [_redirect("https://assets.fanart.tv/fanart/a.jpg",
                                             "http://assets.fanart.tv/fanart/a.jpg")]
        with patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaisesRegex(FanartError, "非 Fanart"):
                FanartClient("k").download("/fanart/movies/1/movieposter/a.jpg")
        self.assertEqual(opener.open.call_count, 1)

    def test_fanart_same_host_redirect_is_followed(self):
        url = "https://assets.fanart.tv/fanart/movies/1/movieposter/b.jpg"
        opener = Mock()
        opener.open.side_effect = [_redirect("https://assets.fanart.tv/fanart/movies/1/movieposter/a.jpg", url),
                                   _response(url)]
        with patch("urllib.request.build_opener", return_value=opener):
            self.assertEqual(FanartClient("k").download("/fanart/movies/1/movieposter/a.jpg"),
                             b"\xff\xd8\xffimg")


class _Stream:
    def __init__(self, body: bytes, ctype="image/jpeg", length=None):
        self.buf = io.BytesIO(body)
        self.headers = {"Content-Type": ctype}
        if length is not None:
            self.headers["Content-Length"] = str(length)
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        self.reads += 1
        return self.buf.read(n)


class EmbyDownloadLimitTests(unittest.TestCase):
    def test_stream_aborts_over_limit_and_checks_content_type(self):
        client = EmbyClient("http://emby", "t")
        big = _Stream(b"\xff\xd8\xff" + b"0" * 5000)
        with patch("urllib.request.urlopen", return_value=big):
            data, why = client.download_image("1", max_bytes=1000)
        self.assertIsNone(data)
        self.assertIn("超过", why)
        self.assertLess(big.buf.tell(), 2000)
        with patch("urllib.request.urlopen", return_value=_Stream(b"{}", "application/json")):
            data, why = client.download_image("1")
        self.assertIsNone(data)
        self.assertIn("不是图片", why)
        with patch("urllib.request.urlopen", return_value=_Stream(b"x", length=10 ** 9)):
            self.assertIsNone(client.download_image("1")[0])
        with patch("urllib.request.urlopen", return_value=_Stream(b"\xff\xd8\xffok", "image/jpeg; q=1")):
            self.assertEqual(client.download_image("1"), (b"\xff\xd8\xffok", "image/jpeg; q=1"))

    def test_library_cover_passes_10mb_cap_to_download(self):
        from patches import library_cover_sync as lcs
        emby = Mock()
        emby.download_image.return_value = (None, "图片超过 10MB，已跳过")
        with self.assertRaisesRegex(Exception, "10MB"):
            lcs.LibraryCoverSync()._push_one(Mock(), emby, {"emby_id": "1", "tag": "t", "guid": "g",
                                                            "title": "x"}, force=False)
        self.assertEqual(emby.download_image.call_args.kwargs["max_bytes"], lcs.MAX_COVER_BYTES)


class EnsureWebhookTests(unittest.TestCase):
    def test_stale_urls_for_same_token_are_removed(self):
        client = EmbyClient("http://emby", "t")
        config = {"Hooks": [
            {"Url": "http://10.0.0.5:18080/hook/emby/tok", "Events": ["item.updated"]},
            {"Url": "http://other.example/hook", "Events": []},
            {"Url": "http://10.0.0.5:18080/hook/emby/othertok", "Events": []}]}
        with patch.object(client, "api", return_value=(True, config, "")), \
                patch.object(client, "api_post", return_value=(True, {}, "")) as post:
            ok, msg = client.ensure_webhook("http://192.168.1.2:18080/hook/emby/tok")
        self.assertTrue(ok)
        urls = [h["Url"] for h in post.call_args.args[1]["Hooks"]]
        self.assertEqual(urls, ["http://other.example/hook", "http://10.0.0.5:18080/hook/emby/othertok",
                                "http://192.168.1.2:18080/hook/emby/tok"])
        self.assertIn("移除 1 个旧地址", msg)

    def test_already_registered_does_not_post(self):
        client = EmbyClient("http://emby", "t")
        config = {"Hooks": [{"Url": "http://h:18080/hook/emby/tok"}]}
        with patch.object(client, "api", return_value=(True, config, "")), \
                patch.object(client, "api_post") as post:
            self.assertEqual(client.ensure_webhook("http://h:18080/hook/emby/tok"),
                             (True, "Emby Webhook 已就绪"))
        post.assert_not_called()


class DiscoverTokenTests(unittest.TestCase):
    def setUp(self):
        media_mod._reset_discovery_state()
        self.addCleanup(media_mod._reset_discovery_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        conn = sqlite3.connect(str(Path(self.tmp.name) / "a.db"))
        conn.execute("CREATE TABLE auth_token (id INT, token TEXT)")
        conn.executemany("INSERT INTO auth_token VALUES (?, ?)",
                         [(n, f"candidate-token-{n:04d}-abcdef") for n in range(20)])
        conn.commit()
        conn.close()
        self.patterns = [str(Path(self.tmp.name) / "*.db")]

    def test_non_loopback_base_never_reads_or_probes(self):
        with patch.object(media_mod, "_token_candidates", side_effect=AssertionError("不应读取")), \
                patch.object(MediaClient, "check_token", side_effect=AssertionError("不应探测")):
            for base in ("http://192.168.1.10:5666", "http://evil.example:5666", "http://0.0.0.0:5666"):
                self.assertIsNone(discover_local_token(base, patterns=self.patterns))

    def test_discovery_does_not_cache_candidates_from_non_api_responses(self):
        base = "http://127.0.0.1:5666"
        responses = [_response(base, body, "text/html") for body in (
            b"<html>Login</html>", b"", b'{"code":0}', b"<html>Maintenance</html>", b"\xff")]
        for response in responses:
            response.status = 200
        with patch.object(MediaClient, "_open_request", side_effect=responses) as send:
            self.assertIsNone(discover_local_token(base, patterns=self.patterns))
            self.assertEqual(send.call_count, media_mod.DISCOVERY_MAX_CANDIDATES)
            self.assertNotIn(base, media_mod._discovery_state["found"])

    def test_candidates_limited_short_timeout_and_cooldown(self):
        timeouts = []

        def probe(client):
            timeouts.append(client.timeout)
            return False, "invalid"

        with patch.object(MediaClient, "check_token", autospec=True, side_effect=probe):
            self.assertIsNone(discover_local_token("http://127.0.0.1:5666", patterns=self.patterns))
            self.assertEqual(len(timeouts), media_mod.DISCOVERY_MAX_CANDIDATES)
            self.assertTrue(all(t == media_mod.DISCOVERY_PROBE_TIMEOUT for t in timeouts))
            # 冷却期内不再探测
            self.assertIsNone(discover_local_token("http://127.0.0.1:5666/v", patterns=self.patterns))
            self.assertIsNone(discover_local_token("http://127.0.0.1:5666", patterns=self.patterns))
            self.assertEqual(len(timeouts), 5)
            with patch.object(media_mod.time, "monotonic",
                              return_value=time.monotonic() + media_mod.DISCOVERY_COOLDOWN + 1):
                discover_local_token("http://127.0.0.1:5666", patterns=self.patterns)
            self.assertEqual(len(timeouts), 10)

    def test_non_blocking_mode_returns_immediately_and_caches_result(self):
        release = threading.Event()

        def probe(client):
            release.wait(2)
            return client.token == "candidate-token-0019-abcdef", ""

        with patch.object(MediaClient, "check_token", autospec=True, side_effect=probe):
            started = time.monotonic()
            self.assertIsNone(discover_local_token("http://127.0.0.1:5666", patterns=self.patterns,
                                                   wait=False))
            self.assertLess(time.monotonic() - started, 0.5)
            release.set()
            for _ in range(100):
                if not media_mod._discovery_state["running"]:
                    break
                time.sleep(0.02)
            self.assertEqual(discover_local_token("http://127.0.0.1:5666", patterns=self.patterns,
                                                  wait=False), "candidate-token-0019-abcdef")


class EmbyPathTests(unittest.TestCase):
    def test_item_rejects_invalid_identifiers_before_any_request(self):
        for identifier in ("../Items", ".", "..", "a/b", "a\\b", "a%2fb", "a?b", "a#b", "a\nb"):
            with self.subTest(identifier=identifier):
                client = EmbyClient("http://emby", "t", user_id="user-id")
                with patch.object(client, "api") as api:
                    self.assertIsNone(client.item(identifier))
                    client.user_id = identifier
                    self.assertIsNone(client.item("123"))
                api.assert_not_called()

    def test_valid_item_and_user_paths_keep_existing_fallback(self):
        client = EmbyClient("http://emby", "t", user_id="user-id")
        with patch.object(client, "api", side_effect=[
                (False, None, "HTTP 404"), (True, {"Id": "item-1"}, "")]) as api:
            self.assertEqual(client.item("item-1").id, "item-1")
        self.assertEqual([call.args[0] for call in api.call_args_list],
                         ["/Users/user-id/Items/item-1", "/Items/item-1"])

    def test_image_urls_validate_both_segments_and_keep_query_encoding(self):
        client = EmbyClient("http://emby", "tok&x=1")
        url = urllib.parse.urlsplit(client.image_url("item-1", "BoxRear", tag="a/b&c"))
        self.assertEqual(url.path, "/Items/item-1/Images/BoxRear")
        self.assertEqual(urllib.parse.parse_qs(url.query)["tag"], ["a/b&c"])
        self.assertEqual(urllib.parse.parse_qs(url.query)["api_key"], ["tok&x=1"])
        with patch.object(client, "_open") as send:
            for item_id, kind in (("a/b", "Primary"), ("123", "../Primary"),
                                  ("..", "Primary"), ("123", "Primary?x=1"),
                                  (True, "Primary"), ("123", False)):
                with self.subTest(item_id=item_id, kind=kind):
                    with self.assertRaises(ValueError):
                        client.image_url(item_id, kind)
                    data, error = client.download_image(item_id, kind)
                    self.assertIsNone(data)
                    self.assertIn("无效", error)
        send.assert_not_called()


class PosterSearchGuidTests(unittest.TestCase):
    def test_invalid_guid_is_rejected_before_any_request(self):
        p = PosterSearchAllLanguages()
        with patch.object(p, "_is_enabled", return_value=True), \
                patch("patches.poster_search_all_langs.MediaClient") as media:
            for guid in ("../sys/config", "a/b", "g?x=1", "g%2F..", "g#", "g g"):
                code, body = p.handle_request("POST", "/images", {"guid": guid, "photo_type": "posters"})
                self.assertEqual(code, 400, guid)
                self.assertIn("guid", body["error"])
            media.return_value.item_info.assert_not_called()
            media.return_value.library_entries.assert_not_called()


FIXTURE = (BH_ANCHOR + "a=u(),o=(0,q.useMemo)(()=>1,[a]);return n.length?1:null};\n")


class HideActorsRestoreTests(unittest.TestCase):
    def test_tampered_injection_is_not_cut_at_first_let(self):
        transformed, _ = prepare_hide_actors_transform(FIXTURE)
        tampered = transformed.replace("},[n]);let ", "},[n,c]);let ")
        clean, count = restore_hide_actors_injection(tampered)
        # 旧兜底会从标记截到第一个 ";let "（注入代码内部的 ;let f=），切坏 JS
        self.assertEqual(count, 0)
        self.assertEqual(clean, tampered)
        with self.assertRaises(ValueError):
            prepare_hide_actors_transform(tampered)

    def test_revert_refuses_to_write_unrestorable_file(self):
        transformed, _ = prepare_hide_actors_transform(FIXTURE)
        tampered = transformed.replace("},[n]);let ", "},[n,c]);let ")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "bundle.js"
            target.write_text(tampered, encoding="utf-8")
            ctx = PatchContext(dry_run=False, settings={"assets_dir": tmp})
            ctx.write = Mock()
            result = HideNoAvatarActors().revert(ctx)
            self.assertFalse(result.ok)
            self.assertIn("拒绝写入", result.message)
            ctx.write.assert_not_called()
            self.assertEqual(target.read_text(encoding="utf-8"), tampered)

    def test_exact_restore_for_every_generated_variant(self):
        for crew in (False, True):
            for react, anchor in (("q", BH_ANCHOR), ("G", UH_ANCHOR), ("W", RU_ANCHOR)):
                text = FIXTURE.replace(BH_ANCHOR, anchor)
                injected = text.replace(anchor, anchor[:-1] + make_filter_code(crew, react))
                self.assertEqual(restore_hide_actors_injection(injected), (text, 1))

    def test_description_matches_director_only_behaviour(self):
        meta = HideNoAvatarActors.meta
        self.assertNotIn("编剧等主创", meta.desc)
        self.assertIn("导演", meta.desc)
        self.assertNotIn("保留导演/编剧", meta.config_schema["filter_crew"]["description"])


if __name__ == "__main__":
    unittest.main()
