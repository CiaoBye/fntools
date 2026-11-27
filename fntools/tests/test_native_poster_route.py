import sys,unittest
from pathlib import Path
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app/server'))
from clients.fn_cloud import FnCloudClient
from clients.media import ApiResponse
from patches.poster_search_all_langs import PosterSearchAllLanguages,prepare_image_transform
from core import store

class NativePosterRouteTests(unittest.TestCase):
    def test_english_query_preserves_metadata_and_does_not_need_tmdb(self):
        media=Mock();media.library_entries.return_value=[{'guid':'g','trim_id':'tm42','type':'Movie','lan':'zh-CN','title':'中文'}]
        cloud=Mock();cloud.PATH=FnCloudClient.PATH
        cloud.images.return_value={'posters':['/a.webp','/a.webp','https://bad/a.webp','/b.webp']}
        with patch('patches.poster_search_all_langs.MediaClient',return_value=media),patch('patches.poster_search_all_langs.FnCloudClient',return_value=cloud),patch('patches.poster_search_all_langs.TmdbClient') as tmdb:
            data,_,_=PosterSearchAllLanguages()._images({'guid':'g','photo_type':'posters','source':'native'})
        self.assertEqual([call.args for call in cloud.images.call_args_list],[('movie','tm42','zh-CN'),('movie','tm42','en')])
        self.assertEqual([x['fntools_cloud_path'] for x in data['images']],['/a.webp','/b.webp'])
        tmdb.assert_not_called();media.save_edit_detail.assert_not_called();media.refresh_item.assert_not_called()
    def test_only_selected_native_image_is_imported_without_saving_movie(self):
        p=PosterSearchAllLanguages();media=Mock();cloud=Mock()
        cloud.download.return_value=b'RIFF\x10\x00\x00\x00WEBPVP8 fake'
        media.upload_image.return_value=ApiResponse(True,200,{'data':{'hash_path':'/new.webp','filename':'new.webp'}})
        p._images=Mock(return_value=({'images':[{'fntools_cloud_path':'/a.webp'}]},media,cloud))
        with patch.object(store,'patch_state',return_value={'enabled':True}):
            status,_=p.handle_request('POST','/import',{'source':'native','path':'/a.webp','photo_type':'posters'})
            self.assertEqual(status,200)
            status,_=p.handle_request('POST','/import',{'source':'native','path':'/other.webp','photo_type':'posters'})
            self.assertEqual(status,400)
        cloud.download.assert_called_once_with('/a.webp');media.save_edit_detail.assert_not_called()
    def test_v3_must_restore_before_new_injection(self):
        fixture=(Path(__file__).parent/'fixtures/media_poster.js').read_text()
        with self.assertRaisesRegex(ValueError,'先停用'):
            prepare_image_transform(fixture+'/*FnTools:poster-images:v3*/')
        transformed,_=prepare_image_transform(fixture)
        self.assertIn('飞牛',transformed)
        self.assertIn('TMDB',transformed)
        self.assertIn('Fanart',transformed)
        self.assertNotIn('飞牛英文海报',transformed)
        self.assertIn('/api/fn-preview',transformed)
        self.assertIn('/api/fanart-preview',transformed)

    def test_trim_id_derivation_from_tmdb_id(self):
        cloud=Mock();cloud.PATH=FnCloudClient.PATH
        cloud.images.return_value={'posters':['/p.webp']}
        media=Mock()
        media.library_entries.return_value=[
            {'guid':'g1','tmdb_id':'1054867','type':'Movie'},
            {'guid':'g2','trim_id':'244601','type':'TV'},
        ]
        with patch('patches.poster_search_all_langs.MediaClient',return_value=media),patch('patches.poster_search_all_langs.FnCloudClient',return_value=cloud):
            PosterSearchAllLanguages()._images({'guid':'g1','photo_type':'posters','source':'native'})
            self.assertEqual(cloud.images.call_args_list[0].args, ('movie','tm1054867','zh-CN'))
            cloud.images.reset_mock()
            PosterSearchAllLanguages()._images({'guid':'g2','photo_type':'posters','source':'native'})
            self.assertEqual(cloud.images.call_args_list[0].args, ('tv','tt244601','zh-CN'))

    def test_language_resilience_when_one_language_fails(self):
        from clients.fn_cloud import FnCloudError
        media=Mock();media.library_entries.return_value=[{'guid':'g','trim_id':'tm42','type':'Movie'}]
        cloud=Mock();cloud.PATH=FnCloudClient.PATH
        def mock_images(cat, tid, lan):
            if lan == 'en':
                raise FnCloudError('en timeout')
            return {'posters': ['/cn_only.webp']}
        cloud.images.side_effect = mock_images
        with patch('patches.poster_search_all_langs.MediaClient',return_value=media),patch('patches.poster_search_all_langs.FnCloudClient',return_value=cloud):
            data,_,_=PosterSearchAllLanguages()._images({'guid':'g','photo_type':'posters','source':'native'})
        self.assertEqual([x['fntools_cloud_path'] for x in data['images']], ['/cn_only.webp'])

        cloud.images.side_effect = FnCloudError('both failed')
        with patch('patches.poster_search_all_langs.MediaClient',return_value=media),patch('patches.poster_search_all_langs.FnCloudClient',return_value=cloud):
            with self.assertRaises(FnCloudError):
                PosterSearchAllLanguages()._images({'guid':'g','photo_type':'posters','source':'native'})

    def test_photo_type_variants_in_import(self):
        p=PosterSearchAllLanguages();media=Mock();cloud=Mock()
        cloud.download.return_value=b'RIFF\x10\x00\x00\x00WEBPVP8 data'
        media.upload_image.return_value=ApiResponse(True,200,{'data':{'hash_path':'/h.webp','filename':'h.webp'}})
        p._images=Mock(return_value=({'images':[{'fntools_cloud_path':'/b.webp'}]},media,cloud))
        with patch.object(store,'patch_state',return_value={'enabled':True}):
            p.handle_request('POST','/import',{'source':'native','path':'/b.webp','photo_type':'backdrop'})
            self.assertEqual(media.upload_image.call_args.kwargs['image_type'], 'backdrop')
            p.handle_request('POST','/import',{'source':'native','path':'/b.webp','photo_type':'backdrops'})
            self.assertEqual(media.upload_image.call_args.kwargs['image_type'], 'backdrop')

    def test_unmocked_images_accepts_singular_and_aliases(self):
        cloud=Mock(); cloud.PATH=FnCloudClient.PATH
        cloud.images.return_value={'posters':['/p.webp'],'backdrops':['/b.webp'],'logos':['/l.webp']}
        media=Mock(); media.library_entries.return_value=[{'guid':'g','tmdb_id':'100','type':'Movie'}]
        p=PosterSearchAllLanguages()
        with patch('patches.poster_search_all_langs.MediaClient',return_value=media), patch('patches.poster_search_all_langs.FnCloudClient',return_value=cloud):
            d1,_,_=p._images({'guid':'g','photo_type':'poster','source':'native'})
            self.assertEqual(len(d1['images']),1)
            d2,_,_=p._images({'guid':'g','photo_type':'Primary','source':'native'})
            self.assertEqual(len(d2['images']),1)
            d3,_,_=p._images({'guid':'g','photo_type':'backdrop','source':'native'})
            self.assertEqual(len(d3['images']),1)
            d4,_,_=p._images({'guid':'g','photo_type':'logo','source':'native'})
            self.assertEqual(len(d4['images']),1)

    def test_dict_candidate_format_and_missing_leading_slash(self):
        cloud=Mock(); cloud.PATH=FnCloudClient.PATH
        cloud.images.return_value={'posters':[{'file_path':'/dict1.webp','iso_639_1':'zh-CN'},{'path':'dict2.webp','language':'en'}]}
        media=Mock(); media.library_entries.return_value=[{'guid':'g','tmdb_id':'100','type':'Movie'}]
        with patch('patches.poster_search_all_langs.MediaClient',return_value=media), patch('patches.poster_search_all_langs.FnCloudClient',return_value=cloud):
            data,_,_=PosterSearchAllLanguages()._images({'guid':'g','photo_type':'posters','source':'native'})
        paths=[x['fntools_cloud_path'] for x in data['images']]
        self.assertEqual(paths,['/dict1.webp','/dict2.webp'])

    def test_item_info_fallback_when_guid_not_in_library_entries(self):
        cloud=Mock(); cloud.PATH=FnCloudClient.PATH
        cloud.images.return_value={'posters':['/fallback.webp']}
        media=Mock()
        media.library_entries.return_value=[{'guid':'other','type':'Movie'}]
        media.item_info.return_value=ApiResponse(True,200,{'data':{'guid':'g-target','tmdb_id':'200','type':'Movie'}})
        with patch('patches.poster_search_all_langs.MediaClient',return_value=media), patch('patches.poster_search_all_langs.FnCloudClient',return_value=cloud):
            data,_,_=PosterSearchAllLanguages()._images({'guid':'g-target','photo_type':'posters','source':'native'})
        self.assertEqual([x['fntools_cloud_path'] for x in data['images']],['/fallback.webp'])

    def test_js_native_fetch_failure_falls_back_to_get_from_cloud(self):
        import shutil, subprocess
        if not shutil.which("node"):
            return
        transformed,_=prepare_image_transform((Path(__file__).parent/'fixtures/media_poster.js').read_text())
        service=transformed.split('run:d}=nr(',1)[1].split(',{onSuccess:',1)[0]
        script='''const n={guid:'g'}, location={protocol:'http:',hostname:'nas'}, Me={info(msg){infoCalls.push(msg)}};
        let infoCalls=[], getFromCloudCalls=0;
        const B={image:{getFromCloud:async()=>{getFromCloudCalls++;return {data:{images:[{filename:'fallback.jpg'}]}}}}};
        const Ze=async()=>{};
        global.fetch=async()=>{throw Error('network down')};
        const service=SERVICE;
        (async()=>{
          const result = await service();
          if(result.images[0].filename!=='fallback.jpg')process.exit(2);
          if(getFromCloudCalls!==1)process.exit(3);
          if(infoCalls.length!==1||!infoCalls[0].includes('回退'))process.exit(4);
        })().catch(e=>{console.error(e);process.exitCode=1});'''.replace('SERVICE',service)
        result=subprocess.run(['node','-e',script],capture_output=True,text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_js_native_cloud_selection_imports_before_confirm(self):
        import shutil, subprocess
        if not shutil.which("node"):
            return
        transformed,_=prepare_image_transform((Path(__file__).parent/'fixtures/media_poster.js').read_text())
        expression=transformed.split('m=z(async()=>',1)[1].split('),h=',1)[0]
        script='''let selected=null, closed=false, importPayload=null;
        const location={protocol:'http:',hostname:'nas'}, z=x=>x, p=false, Me={info(){},error(e){throw Error(e)}}, i=x=>x;
        const a={filename:'cloud.webp',hash_path:'fntools:cloud:/cloud.webp',fntools_cloud_path:'/cloud.webp'};
        const o=x=>{}, r=x=>selected=x, e=()=>closed=true, n={guid:'g',photo_type:'posters'};
        global.fetch=async(url,opts)=>{
          importPayload=JSON.parse(opts.body);
          return {ok:true,json:async()=>({ok:true,data:{filename:'imported.webp',hash_path:'img/temp/imported.webp'}})};
        };
        const action=z(async()=>EXPR);
        (async()=>{
          await action();
          if(!closed)process.exit(2);
          if(!importPayload||importPayload.source!=='native'||importPayload.path!=='/cloud.webp')process.exit(3);
          if(!selected||selected.hash_path!=='img/temp/imported.webp')process.exit(4);
        })().catch(e=>{console.error(e);process.exitCode=1});'''.replace('EXPR',expression)
        result=subprocess.run(['node','-e',script],capture_output=True,text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

if __name__=='__main__':unittest.main()
