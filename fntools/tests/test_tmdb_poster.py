import atexit
import io
import json, os, sys, tempfile, unittest, subprocess, shutil
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app/server'))
os.environ['TRIM_PKGVAR']=tempfile.mkdtemp(prefix='fntools-tmdb-test-')
atexit.register(shutil.rmtree, os.environ['TRIM_PKGVAR'], ignore_errors=True)
from clients.tmdb import TmdbClient, TmdbError
from clients.media import ApiResponse
from patches.poster_search_all_langs import PosterSearchAllLanguages, prepare_image_transform, make_image_call
from core import store

class TmdbTests(unittest.TestCase):
    def test_request_uses_key_without_language_filter(self):
        response=Mock(); response.__enter__=Mock(return_value=response);response.__exit__=Mock()
        response.read.return_value=b'{"posters":[]}'
        with patch('urllib.request.urlopen',return_value=response) as request:
            TmdbClient('a'*32).images('movie','42')
            url=request.call_args.args[0].full_url
            self.assertIn('/movie/42/images?api_key=',url)
            self.assertNotIn('language',url)
    def test_token_and_errors_do_not_expose_credentials(self):
        with patch('urllib.request.urlopen',side_effect=RuntimeError('secret-private-token')) as request:
            with self.assertRaises(TmdbError) as caught:
                TmdbClient('secret-private-token').images('tv','42')
            self.assertNotIn('secret-private-token',str(caught.exception))
            self.assertEqual(request.call_args.args[0].get_header('Authorization'),'Bearer secret-private-token')
    def test_http_error_response_is_closed(self):
        body = io.BytesIO(b'error')
        error = HTTPError('https://api.themoviedb.org/3/movie/42/images', 403, 'Forbidden', {}, body)
        with patch('urllib.request.urlopen', side_effect=error), self.assertRaisesRegex(TmdbError, 'HTTP 403'):
            TmdbClient('a' * 32).images('movie', '42')
        self.assertTrue(body.closed)
    def test_cdn_rejects_arbitrary_urls_and_traversal(self):
        for path in ['https://evil.test/x.jpg','/../x.jpg','//evil.test/x.jpg','/x.jpg?secret=1']:
            with self.assertRaises(TmdbError): TmdbClient.image_url(path)
    def test_results_keep_all_languages_and_deduplicate(self):
        media=Mock();media.library_entries.return_value=[{'guid':'g','type':'Movie','trim_id':'tm42'}]
        tmdb=Mock();tmdb.images.return_value={'posters':[{'file_path':'/a.jpg','iso_639_1':'zh'}, {'file_path':'/b.jpg','iso_639_1':'en'}, {'file_path':'/c.jpg','iso_639_1':None},{'file_path':'/a.jpg'}]}
        tmdb.image_url.side_effect=TmdbClient.image_url
        with patch('patches.poster_search_all_langs.MediaClient',return_value=media),patch('patches.poster_search_all_langs.TmdbClient',return_value=tmdb) as cls:
            cls.PATH=TmdbClient.PATH
            data,_,_=PosterSearchAllLanguages()._images({'guid':'g','photo_type':'posters'})
        self.assertEqual([r['language'] for r in data['images']],['zh','en',None])
        tmdb.images.assert_called_once_with('movie','42')
        tmdb.download.assert_not_called();media.upload_image.assert_not_called()
    def test_proxy_used_for_api_and_image_download(self):
        response=Mock(); response.__enter__=Mock(return_value=response); response.__exit__=Mock()
        response.read.return_value=b'{"posters":[]}'
        opener=Mock(); opener.open.return_value=response
        with patch('urllib.request.build_opener',return_value=opener) as build:
            client=TmdbClient('a'*32,proxy_url='http://nas:1080')
            client.images('movie','42')
            self.assertEqual(build.call_args.args[0].proxies,{'http':'http://nas:1080','https':'http://nas:1080'})
            response.url='https://image.tmdb.org/t/p/original/a.jpg'
            response.headers={'Content-Type':'image/jpeg'}; response.read.return_value=b'\xff\xd8\xffjpeg'
            self.assertEqual(client.download('/a.jpg'),b'\xff\xd8\xffjpeg')
        self.assertEqual(opener.open.call_count,2)
        for proxy in ['socks5://nas:1080','http://user:pass@nas:1080','http://nas/path']:
            with self.assertRaises(TmdbError): TmdbClient('x',proxy_url=proxy)
    def test_real_media_id_prefixes(self):
        for kind, raw_id, expected in [('Movie','tm1054867','movie'),('TV','tt244601','tv'),('Movie','1054867','movie')]:
            with self.subTest(raw_id=raw_id):
                media=Mock(); media.library_entries.return_value=[{'guid':'g','type':kind,'trim_id':raw_id}]
                tmdb=Mock(); tmdb.images.return_value={'posters':[]}
                with patch('patches.poster_search_all_langs.MediaClient',return_value=media), patch('patches.poster_search_all_langs.TmdbClient',return_value=tmdb):
                    PosterSearchAllLanguages()._images({'guid':'g','photo_type':'posters'})
                tmdb.images.assert_called_once_with(expected,raw_id.removeprefix('tm').removeprefix('tt'))
    def test_import_only_selected_candidate(self):
        p=PosterSearchAllLanguages();store.set_patch_state(p.meta.id,enabled=True)
        media=Mock();media.upload_image.return_value=ApiResponse(ok=True,status=200,data={'data':{'hash_path':'img/new.jpg','filename':'new.jpg'}})
        tmdb=Mock();tmdb.download.return_value=b'\xff\xd8\xffjpeg-content'
        data={'images':[{'fntools_tmdb_path':'/a.jpg'},{'fntools_tmdb_path':'/b.jpg'}]}
        p._images=Mock(return_value=(data,media,tmdb))
        status,result=p.handle_request('POST','/import',{'path':'/b.jpg','photo_type':'posters'})
        self.assertEqual(status,200,result);tmdb.download.assert_called_once_with('/b.jpg');media.upload_image.assert_called_once()
        media.save_edit_detail.assert_not_called()
        status,_=p.handle_request('POST','/import',{'path':'/foreign.jpg','photo_type':'posters'})
        self.assertEqual(status,400)
    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_transform_real_fixture_is_valid_js_and_preserves_metadata(self):
        original=(Path(__file__).parent/'fixtures/media_poster.js').read_text()
        transformed,n=prepare_image_transform(original)
        self.assertEqual(n,6);self.assertIn('await B.scrap.search(a)',transformed)
        self.assertIn('B.image.getFromCloud(n)',transformed)
        result=subprocess.run(['node','--check'],input=transformed,text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        for fragment in ['src:qE(d),loader:','r(a),e()']:
            with self.assertRaises(ValueError):prepare_image_transform(original.replace(fragment,'CHANGED'))
    def test_native_patch_can_enable_without_tmdb_credentials(self):
        from types import SimpleNamespace
        fixture=Path(__file__).parent/'fixtures/media_poster.js'
        patcher=PosterSearchAllLanguages()
        ctx=SimpleNamespace(settings={},dry_run=True)
        with patch.object(patcher,'_candidates',return_value=[fixture]):
            self.assertTrue(patcher.check(ctx).available)
            self.assertTrue(patcher.apply(ctx).ok)

    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_previews_use_fntools_proxy_and_native_items_stay_unchanged(self):
        call=make_image_call('params',proxy_url='https://toolbox.example')
        script='''const params={guid:'g'};
        global.fetch=async()=>({ok:true,json:async()=>({ok:true,data:{images:[
          {filename:'a.jpg',fntools_tmdb_path:'/a.jpg',fntools_preview:'https://image.tmdb.org/a.jpg'},
          {filename:'native.jpg',hash_path:'native'}]}})});
        (async()=>{const result=await CALL;
        if(result.data.images[0].fntools_preview!=='https://toolbox.example/api/tmdb-preview?path=%2Fa.jpg')process.exit(2);
        if(result.data.images[1].fntools_preview!==undefined)process.exit(3)})();'''.replace('CALL',call)
        result=subprocess.run(['node','-e',script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_old_query_injection_requires_explicit_disable(self):
        original=(Path(__file__).parent/'fixtures/media_poster.js').read_text()
        with self.assertRaisesRegex(ValueError,'先停用'):
            prepare_image_transform(original+'/*FnTools:poster-images:v2*/')

    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_native_and_tmdb_sources_are_independent(self):
        transformed,_=prepare_image_transform((Path(__file__).parent/'fixtures/media_poster.js').read_text())
        service=transformed.split('run:d}=nr(',1)[1].split(',{onSuccess:',1)[0]
        script='''const n={guid:'g'}, location={protocol:'http:',hostname:'nas'}, Me={info(){},error(){}};
        let nativeCalls=0,tmdbCalls=0,failNative=false,failTmdb=true;
        const B={image:{getFromCloud:async()=>{nativeCalls++;if(failNative)throw Error('native');return {data:{images:[{filename:'native.jpg'}]}}}}};
        const Ze=async()=>{};
        global.fetch=async(url,opts)=>{
          const body=opts&&opts.body?JSON.parse(opts.body):{};
          if(body.source==='tmdb'){
            tmdbCalls++;
            if(failTmdb)throw Error('tmdb');
            return {ok:true,json:async()=>({ok:true,data:{images:[{filename:'tmdb.jpg'}]}})};
          }
          nativeCalls++;
          if(failNative)throw Error('native');
          return {ok:true,json:async()=>({ok:true,data:{images:[{filename:'native.jpg'}]}})};
        };
        const service=SERVICE;
        (async()=>{
          if((await service()).images[0].filename!=='native.jpg'||tmdbCalls!==0)throw Error('default source');
          try{await service(0,'tmdb');throw Error('expected failure')}catch(e){if(e.message!=='tmdb')throw e}
          if((await service(0,'native')).images[0].filename!=='native.jpg')throw Error('native blocked');
          failNative=true;failTmdb=false;
          if((await service(0,'tmdb')).images[0].filename!=='tmdb.jpg')throw Error('tmdb blocked');
          if(nativeCalls!==2||tmdbCalls!==2)throw Error('mixed requests');
        })().catch(e=>{console.error(e);process.exitCode=1});'''.replace('SERVICE',service)
        result=subprocess.run(['node','-e',script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('o(null);FNT_setSource(key);d(0,key)',transformed)
        self.assertIn('d(Tt(2,5)*100,FNT_source)',transformed)

    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_query_propagates_api_error(self):
        call=make_image_call('params')
        script='''const params={guid:'g'},location={protocol:'http:',hostname:'nas'};
        global.fetch=async()=>({ok:false,json:async()=>({ok:false,error:'denied'})});
        (async()=>{try{await CALL;process.exit(2)}catch(e){if(e.message!=='denied')process.exit(3)}})();'''.replace('CALL',call)
        result=subprocess.run(['node','-e',script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_native_selection_confirms_without_tmdb_import(self):
        transformed,_=prepare_image_transform((Path(__file__).parent/'fixtures/media_poster.js').read_text())
        expression=transformed.split('m=z(async()=>',1)[1].split('),h=',1)[0]
        script='''let selected=null,closed=false;const z=x=>x,p=false,Me={info(){},error(e){throw Error(e)}},i=x=>x,a={filename:'native.jpg',hash_path:'native'},o=x=>{},r=x=>selected=x,e=()=>closed=true;
        global.fetch=()=>{throw Error('native must not import')};
        const action=z(async()=>EXPR);(async()=>{await action();if(!closed||selected!==a)process.exit(2)})();'''.replace('EXPR',expression)
        result=subprocess.run(['node','-e',script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    @unittest.skipUnless(shutil.which("node"), "JavaScript 测试需开发机 Node.js")
    def test_selected_import_happens_before_original_confirm(self):
        transformed,_=prepare_image_transform((Path(__file__).parent/'fixtures/media_poster.js').read_text())
        expression=transformed.split('m=z(async()=>',1)[1].split('),h=',1)[0]
        script='''let selected=null,closed=false;const location={protocol:'http:',hostname:'nas'},z=x=>x,p=false,Me={info(){},error(e){throw Error(e)}},i=x=>x,a={fntools_tmdb_path:'/a.jpg'},o=x=>{},r=x=>selected=x,e=()=>closed=true,n={guid:'g',photo_type:'posters'};
        global.fetch=async()=>({ok:true,json:async()=>({ok:true,data:{filename:'local.jpg',hash_path:'img/local.jpg'}})});
        const action=z(async()=>EXPR);(async()=>{await action();if(!closed||selected.hash_path!=='img/local.jpg')process.exit(2)})();'''.replace('EXPR',expression)
        result=subprocess.run(['node','-e',script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
if __name__=='__main__':unittest.main()
