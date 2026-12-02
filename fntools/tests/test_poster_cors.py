import atexit
import shutil
import os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app/server'))
os.environ['TRIM_PKGVAR']=tempfile.mkdtemp(prefix='fntools-cors-')
atexit.register(shutil.rmtree, os.environ['TRIM_PKGVAR'], ignore_errors=True)
from server import Handler,public_config
from core import store
class CorsTests(unittest.TestCase):
 def test_only_media_origins_are_allowed(self):
  store.CONFIG.set('media_base','http://127.0.0.1:5666')
  handler=Handler.__new__(Handler)
  for origin,expected in [('http://192.168.1.100:5666',True),('http://127.0.0.1:5666',True),('http://192.168.1.100:8005',True),('http://evil.test:5666',False),('http://evil.test:8005',False),('http://192.168.1.100:9999',False),('https://192.168.1.100:5666',False),('null',False),('http://user@192.168.1.100:5666',False)]:
   handler.headers={'Host':'192.168.1.100:18080','Origin':origin}
   self.assertEqual(bool(handler._poster_origin()),expected,origin)
 def test_music_gateway_origin_is_independent_of_film_address(self):
  handler=Handler.__new__(Handler)
  path='/api/patch-custom/music-artist-enhancer/save-cover'
  cases={
   'http://nas.test:5666':True,
   'https://nas.test:5667':True,
   'https://nas.test:5666':False,
   'https://nas.test:9443':False,
   'https://other.test:5667':False,
   'http://user@nas.test:5666':False,
   'http://nas.test:5666/music/':False,
  }
  for media in ('http://127.0.0.1:5666','https://other.test:9443','http://[broken'):
   with patch.object(store.CONFIG,'get',return_value=media) as config_get:
    for origin,expected in cases.items():
     with self.subTest(media=media,origin=origin):
      handler.headers={'Host':'nas.test:18080','Origin':origin}
      self.assertEqual(handler._cors_origin(path),origin if expected else None)
    config_get.assert_not_called()
 def test_tmdb_credential_is_masked(self):
  store.CONFIG.set('tmdb_token','secret-token-for-testing')
  result=public_config()
  self.assertNotEqual(result['tmdb_token'],'secret-token-for-testing')
  self.assertTrue(result['tmdb_token_set'])
 def test_fanart_credential_is_masked(self):
  store.CONFIG.set('fanart_token','secret-fanart-token-1234')
  result=public_config()
  self.assertNotEqual(result['fanart_token'],'secret-fanart-token-1234')
  self.assertTrue(result['fanart_token_set'])
 def test_preview_uses_nas_proxy_and_fixed_size(self):
  store.set_patch_state('poster-search-all-langs',enabled=True)
  store.CONFIG.set('tmdb_proxy_url','http://nas:1080')
  handler=Handler.__new__(Handler); handler._send=Mock();handler.json=Mock()
  with patch('clients.tmdb.TmdbClient') as client:
   client.return_value.download.return_value=b'\xff\xd8jpeg'
   handler._api('GET','/api/tmdb-preview',{'path':'/a.jpg'})
   client.assert_called_once_with('',proxy_url='http://nas:1080')
   client.return_value.download.assert_called_once_with('/a.jpg',size='w500')
  self.assertEqual(handler._send.call_args.args[:3],(200,b'\xff\xd8jpeg','image/jpeg'))
 def test_preview_disabled_does_not_fetch(self):
  store.set_patch_state('poster-search-all-langs',enabled=False)
  handler=Handler.__new__(Handler);handler.json=Mock()
  with patch('clients.tmdb.TmdbClient') as client:
   handler._api('GET','/api/tmdb-preview',{'path':'/a.jpg'})
   client.assert_not_called()
  self.assertEqual(handler.json.call_args.args[0],409)
 def test_fn_preview_uses_fn_cloud_client(self):
  store.set_patch_state('poster-search-all-langs',enabled=True)
  handler=Handler.__new__(Handler);handler._send=Mock();handler.json=Mock()
  with patch('clients.fn_cloud.FnCloudClient') as client:
   client.return_value.download.return_value=b'RIFFxxxxWEBPfake'
   handler._api('GET','/api/fn-preview',{'path':'/a.webp'})
   client.return_value.download.assert_called_once_with('/a.webp')
  self.assertEqual(handler._send.call_args.args[:3],(200,b'RIFFxxxxWEBPfake','image/webp'))
 def test_fn_preview_disabled_or_error(self):
  store.set_patch_state('poster-search-all-langs',enabled=False)
  handler=Handler.__new__(Handler);handler.json=Mock()
  with patch('clients.fn_cloud.FnCloudClient') as client:
   handler._api('GET','/api/fn-preview',{'path':'/a.webp'})
   client.assert_not_called()
  self.assertEqual(handler.json.call_args.args[0],409)
  store.set_patch_state('poster-search-all-langs',enabled=True)
  from clients.fn_cloud import FnCloudError
  with patch('clients.fn_cloud.FnCloudClient') as client:
   client.return_value.download.side_effect=FnCloudError('boom')
   handler._api('GET','/api/fn-preview',{'path':'/a.webp'})
  self.assertEqual(handler.json.call_args.args[0],502)
  self.assertEqual(handler.json.call_args.args[1],{'error':'飞牛原生海报预览下载失败'})
 def test_fanart_preview_uses_fanart_client(self):
  store.set_patch_state('poster-search-all-langs',enabled=True)
  store.CONFIG.set('fanart_proxy_url','http://nas:1080')
  handler=Handler.__new__(Handler);handler._send=Mock();handler.json=Mock()
  with patch('clients.fanart.FanartClient') as client:
   client.return_value.download.return_value=b'\x89PNG\r\n\x1a\nfake'
   handler._api('GET','/api/fanart-preview',{'path':'/fanart/movies/120/movieposter/a.png'})
   client.assert_called_once_with('',proxy_url='http://nas:1080')
   client.return_value.download.assert_called_once_with('/fanart/movies/120/movieposter/a.png',preview=True)
  self.assertEqual(handler._send.call_args.args[:3],(200,b'\x89PNG\r\n\x1a\nfake','image/png'))
 def test_fanart_preview_disabled_or_error(self):
  store.set_patch_state('poster-search-all-langs',enabled=False)
  handler=Handler.__new__(Handler);handler.json=Mock()
  with patch('clients.fanart.FanartClient') as client:
   handler._api('GET','/api/fanart-preview',{'path':'/fanart/a.jpg'})
   client.assert_not_called()
  self.assertEqual(handler.json.call_args.args[0],409)
  store.set_patch_state('poster-search-all-langs',enabled=True)
  from clients.fanart import FanartError
  with patch('clients.fanart.FanartClient') as client:
   client.return_value.download.side_effect=FanartError('boom')
   handler._api('GET','/api/fanart-preview',{'path':'/fanart/a.jpg'})
  self.assertEqual(handler.json.call_args.args[0],502)
  self.assertEqual(handler.json.call_args.args[1],{'error':'Fanart 预览下载失败'})
 def test_enable_recommended_endpoint(self):
  handler=Handler.__new__(Handler);handler.json=Mock()
  with patch('core.patch.all_patches') as mock_all, patch('core.patch.status_of') as mock_status, patch('core.patch.enable') as mock_enable:
   mock_p1=Mock(); mock_p1.meta.id='p1'; mock_p1.meta.name='P1'; mock_p1.meta.default_enabled=True
   mock_p2=Mock(); mock_p2.meta.id='p2'; mock_p2.meta.name='P2'; mock_p2.meta.default_enabled=False
   mock_all.return_value=[mock_p1,mock_p2]
   mock_status.return_value=Mock(available=True,enabled=False)
   mock_enable.return_value=Mock(ok=True,message='成功启用')
   handler._api('POST','/api/patches/enable-recommended',{})
   self.assertEqual(handler.json.call_args.args[0],200)
   data=handler.json.call_args.args[1]
   self.assertTrue(data['ok'])
   self.assertEqual(len(data['results']),1)
   self.assertEqual(data['results'][0]['id'],'p1')
   mock_enable.assert_called_once_with(mock_p1)
 def test_preview_cors_allowed_for_valid_origin(self):
  store.CONFIG.set('media_base','http://127.0.0.1:5666')
  handler=Handler.__new__(Handler)
  handler.headers={'Host':'192.168.1.100:18080','Origin':'http://192.168.1.100:5666'}
  handler.path='/api/fanart-preview'
  handler.command='GET'
  handler.send_response=Mock()
  handler.send_header=Mock()
  handler.end_headers=Mock()
  handler.wfile=Mock()
  handler._send(200,b'fake','image/jpeg')
  headers=dict(call.args for call in handler.send_header.call_args_list)
  self.assertEqual(headers.get('Access-Control-Allow-Origin'),'http://192.168.1.100:5666')
  self.assertEqual(headers.get('Access-Control-Allow-Credentials'),'true')
if __name__=='__main__':unittest.main()
