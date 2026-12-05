import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/server'))
from clients.fn_cloud import FnCloudClient, FnCloudError, _credentials
from clients.http_ipv4 import NoRedirectHandler


class Response(io.BytesIO):
    def __init__(self, body, url=FnCloudClient.API, mime='application/json'):
        super().__init__(body)
        self.url = url
        self.headers = {'Content-Type': mime}

    def geturl(self):
        return self.url


class CloudTests(unittest.TestCase):
    def setUp(self):
        self.client = FnCloudClient('/unused')

    def test_language_request_preserves_raw_data_without_metadata_write(self):
        rows = {'posters': [{'file_path': '/native.webp', 'iso_639_1': 'en'}]}
        with patch.object(self.client, '_sign', return_value='test') as sign, patch.object(
                self.client, '_open', return_value=Response(json.dumps({'code': 0, 'data': rows}).encode())) as opened:
            self.assertEqual(self.client.images('movie', 'tm1054867', 'en'), rows)
            req = opened.call_args.args[0]
            self.assertEqual(req.full_url, FnCloudClient.API)
            self.assertEqual(req.method, 'POST')
            self.assertEqual(json.loads(req.data), {'category': 'movie', 'language': 'en', 'trimId': 'tm1054867'})
            sign.assert_called_once_with(req.data)

    def test_invalid_parameters_never_sign_or_fetch(self):
        with patch.object(self.client, '_sign') as sign:
            for args in [('person','tm1','en'),('movie','tt1','en'),('tv','tm1','en'),('movie','1/../../','en'),('movie','tm1','en&x=y'),('movie','tm1',None)]:
                with self.subTest(args=args), self.assertRaises(FnCloudError):
                    self.client.images(*args)
            sign.assert_not_called()

    def test_unknown_binary_rejected(self):
        with self.assertRaisesRegex(FnCloudError, '尚未适配'):
            _credentials(b'not an audited binary')

    def test_signing_binds_path_body_and_time(self):
        with patch.object(self.client, '_cached_credentials', return_value=('test-client','test-material')), patch('clients.fn_cloud.secrets.randbelow', return_value=1), patch('clients.fn_cloud.time.time_ns', return_value=1234000000):
            actual = self.client._sign(b'', '/t/p/original/a.webp')
        digest = hashlib.md5(b'').hexdigest()
        expected = hashlib.md5(f'test-material_/t/p/original/a.webp_100001_1234_{digest}_test-client'.encode()).hexdigest()
        self.assertEqual(actual, f'nonce=100001&timestamp=1234&sign={expected}')

    def test_redirects_and_environment_proxies_disabled(self):
        self.assertIsNone(NoRedirectHandler().redirect_request(None, None, None, None, None, None))
        with patch('clients.fn_cloud.urllib.request.build_opener') as builder:
            self.client._open(Mock())
            self.assertEqual(builder.call_args.args[0].proxies, {})
            self.assertIsInstance(builder.call_args.args[1], NoRedirectHandler)
            self.assertEqual(builder.return_value.open.call_args.kwargs['timeout'], 30)

    def test_cloud_errors_are_sanitized(self):
        body = io.BytesIO()
        errors = [ValueError('secret-material'), urllib.error.HTTPError('https://secret', 403, 'secret', {}, body)]
        with patch.object(self.client, '_sign', return_value='secret-auth'):
            for error in errors:
                with patch.object(self.client, '_open', side_effect=error), self.assertRaises(FnCloudError) as caught:
                    self.client.images('movie', 'tm1', 'en')
                self.assertNotIn('secret', str(caught.exception))
        self.assertTrue(body.closed)

    def test_invalid_cloud_response(self):
        with patch.object(self.client, '_sign', return_value='test'):
            for raw in [b'not-json', b'[]', b'{"code":0,"data":[]}', b'{"code":false,"data":{}}', b'{"code":1,"message":"secret"}', b'x' * (4*1024*1024+1)]:
                with patch.object(self.client, '_open', return_value=Response(raw)), self.assertRaises(FnCloudError):
                    self.client.images('tv', 'tt1', 'zh-CN')
            with patch.object(self.client, '_open', return_value=Response(b'{}','https://evil.test')), self.assertRaisesRegex(FnCloudError,'重定向'):
                self.client.images('tv','tt1','en')

    def test_download_signs_empty_body_and_validates_image(self):
        data = b'RIFF1234WEBPpayload'
        with patch.object(self.client, '_sign', return_value='test') as sign, patch.object(self.client, '_open', return_value=Response(data,'https://mediasvc.fnnas.com/t/p/original/a.webp','image/webp')):
            self.assertEqual(self.client.download('/a.webp'), data)
            sign.assert_called_once_with(b'', '/t/p/original/a.webp')

    def test_download_rejects_unsafe_paths(self):
        with patch.object(self.client, '_sign') as sign:
            for path in ['//evil/a.webp','/../a.webp','/a.webp?x=1','https://evil/a.webp','/a.svg',None]:
                with self.assertRaises(FnCloudError):
                    self.client.download(path)
            sign.assert_not_called()

    def test_download_rejects_json_spoofed_mime_empty_and_large(self):
        url = 'https://mediasvc.fnnas.com/t/p/original/a.webp'
        with patch.object(self.client, '_sign', return_value='test'):
            for body, mime in [(b'{"code":1}', 'image/webp'),(b'RIFF1234WEBPdata', 'application/json'),(b'', 'image/webp'),(b'x'*(25*1024*1024+1),'image/webp')]:
                with patch.object(self.client, '_open', return_value=Response(body,url,mime)), self.assertRaises(FnCloudError):
                    self.client.download('/a.webp')

    def test_download_allows_one_official_cdn_redirect_without_auth(self):
        url = 'https://media-static.fnnas.com/images_w/50/a.webp'
        redirect = urllib.error.HTTPError(FnCloudClient.API, 302, 'Found', {'Location': url}, io.BytesIO())
        data = b'RIFF1234WEBPpayload'
        with patch.object(self.client, '_sign', return_value='secret-auth'), patch.object(self.client, '_open', side_effect=[redirect, Response(data,url,'image/webp')]) as opened:
            self.assertEqual(self.client.download('/a.webp'), data)
            first, second = [entry.args[0] for entry in opened.call_args_list]
            self.assertEqual(first.get_header('Authx'), 'secret-auth')
            self.assertEqual(second.full_url, url)
            self.assertEqual(second.header_items(), [])

    def test_download_rejects_untrusted_cdn_redirects_before_request(self):
        invalid = ['https://media-static.fnnas.com.evil.test/images_w/50/a.webp',
                   'http://media-static.fnnas.com/images_w/50/a.webp',
                   'https://user@media-static.fnnas.com/images_w/50/a.webp',
                   'https://media-static.fnnas.com:444/images_w/50/a.webp',
                   'https://media-static.fnnas.com/images_w/50/a.webp?secret=1',
                   'https://media-static.fnnas.com/images_w/50/a.webp#x',
                   'https://media-static.fnnas.com/images_w/50/../a.webp',
                   'https://media-static.fnnas.com/images_w/50/%61.webp',
                   'https://media-static.fnnas.com/images_w/50/a.webp\n',
                   '/images_w/50/a.webp']
        with patch.object(self.client, '_sign', return_value='test'):
            for url in invalid:
                redirect = urllib.error.HTTPError(FnCloudClient.API,302,'Found',{'Location':url},io.BytesIO())
                with self.subTest(url=url), patch.object(self.client,'_open',side_effect=redirect) as opened, self.assertRaises(FnCloudError):
                    self.client.download('/a.webp')
                self.assertEqual(opened.call_count,1)

    def test_download_rejects_second_redirect(self):
        url = 'https://media-static.fnnas.com/images_w/50/a.webp'
        first_body, second_body = io.BytesIO(), io.BytesIO()
        first = urllib.error.HTTPError(FnCloudClient.API,302,'Found',{'Location':url},first_body)
        second = urllib.error.HTTPError(url,302,'Found',{'Location':url},second_body)
        with patch.object(self.client,'_sign',return_value='test'), patch.object(self.client,'_open',side_effect=[first,second]) as opened, self.assertRaises(FnCloudError):
            self.client.download('/a.webp')
        self.assertEqual(opened.call_count,2)
        self.assertTrue(first_body.closed)
        self.assertTrue(second_body.closed)

    def test_download_validates_final_cdn_url(self):
        url = 'https://media-static.fnnas.com/images_w/50/a.webp'
        first = urllib.error.HTTPError(FnCloudClient.API,302,'Found',{'Location':url},io.BytesIO())
        with patch.object(self.client,'_sign',return_value='test'), patch.object(self.client,'_open',side_effect=[first,Response(b'RIFF1234WEBPpayload','https://evil.test','image/webp')]), self.assertRaisesRegex(FnCloudError,'额外重定向'):
            self.client.download('/a.webp')

    def test_cdn_location_accepts_size_variants(self):
        for path in ['/images_w/original/a.webp', '/images_w/w500/a.webp', '/images_w/500/a.webp', '/t/p/original/a.webp']:
            url = f'https://media-static.fnnas.com{path}'
            self.assertEqual(FnCloudClient._cdn_location(url), url)

    def test_cdn_location_accepts_oss_image_process_queries(self):
        valid_queries = [
            'https://media-static.fnnas.com/images_w/75/a.webp?x-oss-process%3Dimage%2Fformat%2Cwebp',
            'https://media-static.fnnas.com/images_w/75/a.webp?x-oss-process%3Dimage%2Fresize%2Cm_fixed%2Cw_500%2Ch_0%2Climit_0%2Fformat%2Cwebp',
            'https://media-static.fnnas.com/images_w/75/a.webp?x-oss-process=image/format,webp',
        ]
        for url in valid_queries:
            self.assertEqual(FnCloudClient._cdn_location(url), url)

    def test_download_mime_flexibility_with_valid_magic_bytes(self):
        data = b'\xff\xd8\xff\xe0payload'
        for mime in ['image/jpeg', 'image/jpg', 'image/pjpeg', 'image/webp', 'application/octet-stream']:
            with patch.object(self.client, '_sign', return_value='test'), patch.object(
                    self.client, '_open', return_value=Response(data, 'https://mediasvc.fnnas.com/t/p/original/a.webp', mime)):
                self.assertEqual(self.client.download('/a.webp'), data)

    def test_candidate_binary_paths_fallback(self):
        with patch.object(Path, 'is_file', side_effect=lambda: False):
            client = FnCloudClient()
            self.assertEqual(client.binary_path, FnCloudClient.DEFAULT_BINARY_PATHS[0])

    def test_check_compatibility_missing_file(self):
        with patch.object(Path, 'is_file', return_value=False):
            client = FnCloudClient('/nonexistent/trim-media')
            res = client.check_compatibility()
            self.assertFalse(res['compatible'])
            self.assertEqual(res['status'], 'missing_binary')

    def test_check_compatibility_valid_mock_binary(self):
        import struct
        from clients.fn_cloud import _OFFICIAL_CLIENT_ID, _OFFICIAL_MATERIAL
        mock_elf = b'\x7fELF\x02\x01' + b'\x00'*12 + struct.pack('<H', 62) + b'\x00'*100
        mock_elf += b'%s_%s_%d_%d_%s_%s\x00' + b'nonce=%d&timestamp=%d&sign=%s\x00'
        mock_elf += _OFFICIAL_CLIENT_ID.encode() + b'\x00' + _OFFICIAL_MATERIAL.encode() + b'\x00'

        from types import SimpleNamespace
        from clients.fn_cloud import _clear_binary_cache
        _clear_binary_cache()
        self.addCleanup(_clear_binary_cache)
        with patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'open') as mock_open, \
                patch.object(Path, 'stat', return_value=SimpleNamespace(st_mtime_ns=1, st_size=len(mock_elf))):
            mock_open.return_value.__enter__.return_value.read.return_value = mock_elf
            client = FnCloudClient('/mock/trim-media')
            res = client.check_compatibility()
            self.assertTrue(res['compatible'])
            self.assertEqual(res['status'], 'self_adapted')

    def test_audited_sha256_recognized_in_compatibility(self):
        from clients.fn_cloud import AUDITED_SHA256S
        self.assertIn('0.8.41', AUDITED_SHA256S)
        self.assertIn('0.9.8', AUDITED_SHA256S)
        self.assertIn('0.9.9', AUDITED_SHA256S)
        self.assertEqual(AUDITED_SHA256S['0.9.8'], '534e3a46ea3b163ac308b3593a33555df22537ffb0ac9820baeedebcdbf18d1d')
        self.assertEqual(AUDITED_SHA256S['0.9.9'], '4fa41e5bec6d8d694ba2cfd718d5ac3717610ec9af62b54e5337a77f4f3f1001')

    def test_check_compatibility_reads_installed_manifest_version(self):
        from clients.fn_cloud import get_installed_media_version
        with patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'read_text', return_value='version="0.9.8"\nappname="trim.media"'):
            self.assertEqual(get_installed_media_version(), '0.9.8')


if __name__ == '__main__':
    unittest.main()
