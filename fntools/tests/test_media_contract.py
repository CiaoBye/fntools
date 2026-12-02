"""飞牛影视前端上传及编辑契约回归；无需 NAS 或网络端口。"""
import shutil
import atexit
import copy
import os
import sys
import tempfile
import unittest
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from unittest.mock import MagicMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/server'))
if 'TRIM_PKGVAR' not in os.environ:
    os.environ['TRIM_PKGVAR'] = tempfile.mkdtemp(prefix='fntools-contract-')
    atexit.register(shutil.rmtree, os.environ['TRIM_PKGVAR'], ignore_errors=True)
from clients.media import ApiResponse, MediaClient
from patches.emby_poster_sync import EmbyPosterSync

# 来自影视前端 vW 编辑 schema；混合锁定状态用于检验未编辑字段保留。
DETAIL = {
    'item_guid': 'g1', 'title': '电影', 'title_locked': True,
    'overview': '已有简介', 'overview_locked': False,
    'genres': [18, 35], 'genres_locked': True,
    'credits': [{'job': 'Actor', 'name': '演员', 'order': 0,
                 'person_guid': 'p1', 'profile_path': '', 'role': '主角'}],
    'credits_locked': True, 'rating': 8.5, 'rating_locked': False,
    'production_countries': ['CN'], 'production_countries_locked': True,
    'air_date': '2024-01-01', 'air_date_locked': True,
    'posters': 'img/old.jpg', 'posters_locked': False,
    'backdrops': 'img/backdrop.jpg', 'backdrops_locked': True,
    'logos': 'img/logo.png', 'logos_locked': False,
}


def response(data=None, ok=True):
    return ApiResponse(ok=ok, status=200, data={'code': 0 if ok else -1, 'data': data})


class MediaContractTests(unittest.TestCase):
    def setUp(self):
        self.patch = EmbyPosterSync()
        self.media = Mock(spec=MediaClient)
        self.media.get_edit_detail.side_effect = [response(copy.deepcopy(DETAIL)),
            response({**DETAIL, 'posters': 'img/temp/new.jpg'})]
        self.media.upload_image.return_value = response({'hash_path': 'img/temp/new.jpg'})
        self.media.save_edit_detail.return_value = response({})

    def write(self, **cfg):
        return self.patch._write_image(self.media, {'guid': 'g1'}, 'Primary',
                                       b'\xff\xd8EMBY-IMAGE', cfg)

    def test_request_rejects_empty_or_non_json_http_200(self):
        client = MediaClient('http://localhost', 'token')
        client._open_request = MagicMock()
        upstream = client._open_request.return_value.__enter__.return_value
        upstream.status = 200
        for payload in (b'', b'  ', b'<html>Login</html>', b'{"code":', b'\xff'):
            with self.subTest(payload=payload):
                upstream.read.return_value = payload
                result = client.version()
                self.assertFalse(result.ok)
                self.assertEqual(result.status, 200)
                self.assertIsNone(result.data)
                self.assertEqual(result.raw, payload)
                self.assertIn('JSON', result.error)

    def test_request_preserves_valid_json_and_api_errors(self):
        client = MediaClient('http://localhost', 'token')
        client._open_request = MagicMock()
        upstream = client._open_request.return_value.__enter__.return_value
        upstream.status = 200
        upstream.read.return_value = b'{"code":0,"data":{"name":"tester"}}'
        self.assertEqual(client.check_token(), (True, ''))
        upstream.read.return_value = b'{"code":12,"msg":"invalid token"}'
        self.assertEqual(client.check_token(), (False, 'invalid token'))
        for payload in (b'null', b'[]', b'{"code":0}'):
            with self.subTest(payload=payload):
                upstream.read.return_value = payload
                self.assertTrue(client.version().ok)
                self.assertFalse(client.check_token()[0])
        upstream.status = 503
        upstream.read.return_value = b'<html>Maintenance</html>'
        self.assertEqual(client.version().error, 'HTTP 503')

    def test_incomplete_or_failed_media_list_is_not_treated_as_unmatched(self):
        self.media.libraries.return_value = response({'total': 2, 'list': [
            {'guid': 'g1', 'title': '电影'}]})
        with self.assertRaisesRegex(RuntimeError, '只返回 1/2'):
            self.patch.fetch_media_entries(self.media)
        self.media.libraries.return_value = ApiResponse(
            ok=False, status=503, data={}, error='服务不可用')
        with self.assertRaisesRegex(RuntimeError, '服务不可用'):
            self.patch.fetch_media_entries(self.media)

    def test_upload_multipart_contains_type_and_original_file(self):
        client = MediaClient('http://localhost', 'token')
        client.request = Mock(return_value=response({'hash_path': 'h'}))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'poster.jpg'
            path.write_bytes(b'\xff\xd8EMBY-IMAGE')
            for kind, expected in [('Primary', 'poster'), ('Backdrop', 'backdrop'), ('Logo', 'logo')]:
                client.upload_image(path, item_guid='g1', image_type=kind)
                args, kwargs = client.request.call_args
                self.assertEqual(args[0], '/image/temp/upload')
                message = BytesParser(policy=default).parsebytes(
                    ('Content-Type: ' + kwargs['content_type'] + '\r\n\r\n').encode() + kwargs['raw_body'])
                fields = {part.get_param('name', header='content-disposition'): part
                          for part in message.iter_parts()}
                self.assertEqual(set(fields), {'file', 'image_type'})
                self.assertEqual(fields['image_type'].get_content(), expected)
                self.assertEqual(fields['file'].get_payload(decode=True), path.read_bytes())

    def test_detail_failure_prevents_saving(self):
        for detail in [response(None, False), response({}), response(None), response({'unexpected': 'partial'})]:
            with self.subTest(detail=detail):
                self.media.reset_mock()
                self.media.get_edit_detail.side_effect = None
                self.media.get_edit_detail.return_value = detail
                result = self.write()
                self.assertFalse(result['ok'])
                self.assertEqual(result['stage'], 'detail')
                self.assertEqual([call[0] for call in self.media.method_calls],
                                 ['upload_image', 'get_edit_detail'])
                self.media.save_edit_detail.assert_not_called()

    def test_success_response_without_changed_image_is_failure(self):
        self.media.get_edit_detail.side_effect = [response(DETAIL), response(DETAIL)]
        result = self.write()
        self.assertFalse(result['ok'])
        self.assertEqual(result['stage'], 'verify')
        self.media.save_edit_detail.assert_called_once()

    def test_same_filename_in_other_directory_is_not_verified(self):
        self.media.get_edit_detail.side_effect = [response(DETAIL), response({**DETAIL, 'posters': 'unrelated/new.jpg'})]
        result = self.write()
        self.assertFalse(result['ok'])
        self.assertEqual(result['stage'], 'verify')

    def test_failed_readback_is_failure(self):
        self.media.get_edit_detail.side_effect = [response(DETAIL), response(None, False)]
        result = self.write()
        self.assertFalse(result['ok'])
        self.assertEqual(result['stage'], 'verify')

    def test_metadata_and_other_image_locks_survive(self):
        original = copy.deepcopy(DETAIL)
        result = self.write()
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['verified'])
        payload = self.media.save_edit_detail.call_args.args[0]
        self.assertEqual(payload, {**DETAIL, 'posters': 'img/temp/new.jpg', 'posters_locked': True})
        self.assertEqual(DETAIL, original)
        self.assertNotIn('poster', payload)
        self.assertEqual([call[0] for call in self.media.method_calls],
                         ['upload_image', 'get_edit_detail', 'save_edit_detail', 'get_edit_detail'])

    def test_legacy_cloud_mode_still_uploads_emby_bytes(self):
        captured = []
        def upload(path, **kwargs):
            captured.append((path.read_bytes(), kwargs))
            return response({'hash_path': 'img/temp/new.jpg'})
        self.media.upload_image.side_effect = upload
        result = self.write(sync_mode='cloud')
        self.assertTrue(result['ok'], result)
        self.assertEqual(captured, [(b'\xff\xd8EMBY-IMAGE', {'item_guid': 'g1', 'image_type': 'Primary'})])
        self.media.image_from_cloud.assert_not_called()


    def test_cloud_query_uses_plural_photo_type(self):
        """getFromCloud 必须传复数 photo_type —— 单数会被服务端拒绝为 Invalid Params。

        与上传接口相反：上传走单数 `poster`（前端枚举 {Poster:'poster'}），
        云端查询走复数 `posters`。两者混用是历史上反复踩的坑，这里分别锁死。
        """
        client = MediaClient('http://localhost', 'token')
        client.request = Mock(return_value=response({'images': []}))
        for kind, expected in [('Primary', 'posters'), ('Backdrop', 'backdrops'),
                               ('Logo', 'logos'), ('Thumb', 'thumbs')]:
            with self.subTest(kind=kind):
                client.image_from_cloud(guid='g1', category='Movie', photo_type=kind)
                args, kwargs = client.request.call_args
                self.assertEqual(args[0], '/image/temp/getFromCloud')
                self.assertEqual(kwargs['body']['photo_type'], expected)
                self.assertEqual(kwargs['body']['category'], 'movie')

    def test_cloud_query_normalizes_singular_and_default(self):
        """兼容单数入参：调用方写 poster 也要转成 posters，不能原样发出去。"""
        client = MediaClient('http://localhost', 'token')
        client.request = Mock(return_value=response({'images': []}))
        for given, expected in [('poster', 'posters'), ('backdrop', 'backdrops'),
                                ('posters', 'posters'), ('', 'posters')]:
            with self.subTest(given=given):
                client.image_from_cloud(guid='g1', photo_type=given)
                _, kwargs = client.request.call_args
                self.assertEqual(kwargs['body']['photo_type'], expected)

    def test_cloud_query_default_photo_type_is_plural(self):
        """不传 photo_type 时的默认值必须是复数。"""
        client = MediaClient('http://localhost', 'token')
        client.request = Mock(return_value=response({'images': []}))
        client.image_from_cloud(guid='g1')
        _, kwargs = client.request.call_args
        self.assertEqual(kwargs['body']['photo_type'], 'posters')

    def test_upload_photo_type_stays_singular(self):
        """上传接口必须保持单数，不能被云端查询的复数规则污染。"""
        client = MediaClient('http://localhost', 'token')
        client.request = Mock(return_value=response({'hash_path': 'h'}))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'poster.jpg'
            path.write_bytes(b'\xff\xd8X')
            client.upload_image(path, item_guid='g1', image_type='Primary')
            _, kwargs = client.request.call_args
            message = BytesParser(policy=default).parsebytes(
                ('Content-Type: ' + kwargs['content_type'] + '\r\n\r\n').encode() + kwargs['raw_body'])
            fields = {part.get_param('name', header='content-disposition'): part
                      for part in message.iter_parts()}
            self.assertEqual(fields['image_type'].get_content(), 'poster')


if __name__ == '__main__':
    unittest.main()
