#!/usr/bin/env python3
"""海报搜索修复回归测试，包含实际 JavaScript 执行。"""

from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))

from patches.poster_search_all_langs import (
    IMAGE_MARKER,
    IMPORT_MARKER,
    OLD_IMAGE_MARKER,
    PREVIOUS_IMAGE_MARKER,
    V4_IMAGE_MARKER,
    V5_IMAGE_MARKER,
    V6_IMAGE_MARKER,
    PosterSearchAllLanguages,
    POSTER_VARIANTS,
    make_multilang_call,
    prepare_image_transform,
    restore_legacy_injections,
    restore_poster_search_injections,
)
from patches.hide_no_avatar_actors import (
    BH_ANCHOR,
    MARKER as ACTOR_MARKER,
    prepare_hide_actors_transform,
    restore_hide_actors_injection,
)
from core.patch import PatchContext
from clients.media import ApiResponse
from unittest.mock import Mock, patch
import tempfile


class LegacyRecoveryTests(unittest.TestCase):
    def test_metadata_search_is_restored_without_changing_language(self):
        original = (
            "async function zK(){let a={source:n,source_keyword:t,lan:e||i};"
            "return r&&(a.item_guid=r),(await B.scrap.search(a)).data}"
        )
        polluted = original.replace("B.scrap.search(a)", make_multilang_call("B.scrap.search", "a"))
        restored, count = restore_legacy_injections(polluted)
        self.assertEqual(count, 1)
        self.assertEqual(restored, original)

    def test_broad_legacy_pollution_is_recovered_exactly(self):
        calls = [("B.scrap.search", "a"), ("B.image.upload", "d"),
                 ("B.fileViewAdminApi.list", "n"), ("B.mdb.scan", "p")]
        original = ";".join(f"await {api}({arg})" for api, arg in calls)
        polluted = ";".join(f"await {make_multilang_call(api, arg)}" for api, arg in calls)
        restored, count = restore_legacy_injections(polluted)
        self.assertEqual(count, 4)
        self.assertEqual(restored, original)

    def test_unknown_injection_fails_closed(self):
        polluted = make_multilang_call("B.image.upload", "a").replace("Promise.all(p)", "Promise.all(q)")
        with self.assertRaisesRegex(ValueError, "无法安全识别"):
            restore_legacy_injections(polluted)

    def test_unmodified_file_is_untouched(self):
        original = "let a={lan:1};await B.image.getFromCloud(a)"
        self.assertEqual(restore_legacy_injections(original), (original, 0))


class PosterSearchRestoreAndUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = (Path(__file__).parent / "fixtures/media_poster.js").read_text(encoding="utf-8")
        self.patch = PosterSearchAllLanguages()

    def test_roundtrip_restore_clean_fixture(self):
        transformed, count = prepare_image_transform(self.fixture)
        self.assertEqual(count, 6)
        self.assertIn(IMAGE_MARKER, transformed)
        self.assertIn(IMPORT_MARKER, transformed)
        self.assertIn("fntools-poster-bar", transformed)
        self.assertIn("fntools-segmented", transformed)

        restored, rcount = restore_poster_search_injections(transformed)
        self.assertEqual(rcount, 6)
        self.assertEqual(restored, self.fixture)

    def test_film_098_1_and_099_anchor_variants_roundtrip(self):
        old, v0981, v099 = POSTER_VARIANTS
        for current in (v0981, v099):
            with self.subTest(react=current["react"], cb=current["cb"]):
                fixture = self.fixture
                for key in ("source", "preview", "confirm", "state", "refresh", "content"):
                    self.assertEqual(fixture.count(old[key]), 1)
                    fixture = fixture.replace(old[key], current[key])
                transformed, count = prepare_image_transform(fixture)
                self.assertEqual(count, 6)
                self.assertIn(f'{current["api"]}.image.getFromCloud(n)', transformed)
                self.assertIn(f'(0,{current["jsx"]}.jsx)', transformed)
                self.assertIn(f'm={current["cb"]}(async()=>', transformed)
                self.assertIn(f'f={current["cb"]}(()=>{{o(null);', transformed)
                restored, restored_count = restore_poster_search_injections(transformed)
                self.assertEqual(restored_count, 6)
                self.assertEqual(restored, fixture)

    def test_seamless_upgrade_from_v4_injection(self):
        v4_text = self.fixture.replace(
            '[a,o]=(0,q.useState)(null),{loading:s,data:c,error:u,run:d}=nr(async e=>',
            '[a,o]=(0,q.useState)(null),[FNT_source,FNT_setSource]=(0,q.useState)("native"),{loading:s,data:c,error:u,run:d}=nr(async(e,FNT_requested="native")=>'
        ).replace(
            '(await B.image.getFromCloud(n)).data):{images:[]}',
            '(await (FNT_requested==="tmdb"?(async()=>{/*FnTools:poster-images:v4*/return {data:{images:[]}}})():(async()=>{return B.image.getFromCloud(n)})())).data):{images:[]}'
        ).replace(
            'f=z(()=>{d(Tt(2,5)*100)})',
            'f=z(()=>{o(null);d(Tt(2,5)*100,FNT_source)})'
        ).replace(
            'children:[h&&(0,J.jsx)(yV,',
            'children:[(0,J.jsxs)("div",{className:"flex gap-2 mb-4",children:[ ["native","飞牛"],["tmdb","TMDB"] ].map(([key,label])=>(0,J.jsx)("button",{},key))}),h&&(0,J.jsx)(yV,'
        ).replace(
            'src:qE(d),loader:',
            'src:n.fntools_preview||qE(d),loader:'
        ).replace(
            'm=z(()=>{if(p){Me.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})',
            'm=z(async()=>{/*FnTools:poster-import:v2*/r(selected),e()})'
        )
        self.assertIn(V4_IMAGE_MARKER, v4_text)

        # In-place upgrade must succeed without errors
        upgraded, n = prepare_image_transform(v4_text)
        self.assertEqual(n, 6)
        self.assertIn(IMAGE_MARKER, upgraded)
        self.assertNotIn(V4_IMAGE_MARKER, upgraded)
        self.assertIn('"Fanart"', upgraded)
        self.assertIn('fntools-poster-bar', upgraded)
        self.assertIn('fntools-segmented', upgraded)
        self.assertIn('[ ["native","飞牛"], ["tmdb","TMDB"], ["fanart","Fanart"] ]', upgraded)
        self.assertIn('var(--semi-color-primary, #0064ff)', upgraded)
        self.assertIn('#ffffff', upgraded)

    def test_upgrade_from_real_host_v4_injection(self):
        """测试从宿主机实际存在的 v4 注入（含旧版长按钮名称与 disabled:opacity-60 样式）无损平滑升级。"""
        host_v4_button = (
            '(0,J.jsxs)("div",{className:"flex gap-2 mb-4",children:'
            '[ ["native","飞牛原生海报"],["tmdb","TMDB 所有语言"] ].map(([key,label])=>'
            '(0,J.jsx)("button",{type:"button",disabled:FNT_source===key,'
            '"aria-pressed":FNT_source===key,className:"rounded px-3 py-2 border disabled:opacity-60",'
            'onClick:()=>{o(null);FNT_setSource(key);d(0,key)},children:label},key))})'
        )
        host_v4_text = self.fixture.replace(
            '[a,o]=(0,q.useState)(null),{loading:s,data:c,error:u,run:d}=nr(async e=>',
            '[a,o]=(0,q.useState)(null),[FNT_source,FNT_setSource]=(0,q.useState)("native"),{loading:s,data:c,error:u,run:d}=nr(async(e,FNT_requested="native")=>'
        ).replace(
            '(await B.image.getFromCloud(n)).data):{images:[]}',
            '(await (FNT_requested==="tmdb"?(async()=>{/*FnTools:poster-images:v4*/return {data:{images:[]}}})():(async()=>{return B.image.getFromCloud(n)})())).data):{images:[]}'
        ).replace(
            'f=z(()=>{d(Tt(2,5)*100)})',
            'f=z(()=>{o(null);d(Tt(2,5)*100,FNT_source)})'
        ).replace(
            'children:[h&&(0,J.jsx)(yV,',
            'children:[' + host_v4_button + ',h&&(0,J.jsx)(yV,'
        ).replace(
            'src:qE(d),loader:',
            'src:n.fntools_preview||qE(d),loader:'
        ).replace(
            'm=z(()=>{if(p){Me.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})',
            'm=z(async()=>{/*FnTools:poster-import:v2*/r(selected),e()})'
        )
        self.assertIn("飞牛原生海报", host_v4_text)
        self.assertIn("TMDB 所有语言", host_v4_text)
        self.assertNotIn("Fanart", host_v4_text)

        # 验证原地平滑升级
        upgraded, n = prepare_image_transform(host_v4_text)
        self.assertEqual(n, 6)
        self.assertNotIn("飞牛原生海报", upgraded)
        self.assertNotIn("TMDB 所有语言", upgraded)
        self.assertIn('fntools-poster-bar', upgraded)
        self.assertIn('fntools-segmented', upgraded)
        self.assertIn('[ ["native","飞牛"], ["tmdb","TMDB"], ["fanart","Fanart"] ]', upgraded)
        self.assertIn('var(--semi-color-primary, #0064ff)', upgraded)
        self.assertIn('#ffffff', upgraded)
        self.assertIn(IMAGE_MARKER, upgraded)

        # 验证升级后再恢复能回到纯净原生结构
        restored, rcount = restore_poster_search_injections(upgraded)
        self.assertEqual(rcount, 6)
        self.assertEqual(restored, self.fixture)

    def test_seamless_upgrade_from_v5_injection(self):
        """测试从宿主机既有的 v5 注入（带旧版类名样式、无行内颜色样式）平滑升级到新版 v7。"""
        host_v5_button = (
            '(0,J.jsxs)("div",{className:"flex gap-2 mb-4",children:'
            '[ ["native","飞牛"],["tmdb","TMDB"],["fanart","Fanart"] ].map(([key,label])=>'
            '(0,J.jsx)("button",{type:"button",disabled:FNT_source===key,'
            '"aria-pressed":FNT_source===key,className:"rounded px-3 py-1.5 text-sm font-medium border transition-colors "+'
            '(FNT_source===key?"border-blue-500 bg-blue-500/15 text-blue-400 cursor-default":"border-[var(--semi-color-border)] text-[var(--semi-color-text-1)] hover:border-blue-400 cursor-pointer"),'
            'onClick:()=>{o(null);FNT_setSource(key);d(0,key)},children:label},key))})'
        )
        v5_text = self.fixture.replace(
            '[a,o]=(0,q.useState)(null),{loading:s,data:c,error:u,run:d}=nr(async e=>',
            '[a,o]=(0,q.useState)(null),[FNT_source,FNT_setSource]=(0,q.useState)("native"),{loading:s,data:c,error:u,run:d}=nr(async(e,FNT_requested="native")=>'
        ).replace(
            '(await B.image.getFromCloud(n)).data):{images:[]}',
            '(await (FNT_requested==="tmdb"?(async()=>{/*FnTools:poster-images:v5*/return {data:{images:[]}}})():(async()=>{return B.image.getFromCloud(n)})())).data):{images:[]}'
        ).replace(
            'f=z(()=>{d(Tt(2,5)*100)})',
            'f=z(()=>{o(null);d(Tt(2,5)*100,FNT_source)})'
        ).replace(
            'children:[h&&(0,J.jsx)(yV,',
            'children:[' + host_v5_button + ',h&&(0,J.jsx)(yV,'
        ).replace(
            'src:qE(d),loader:',
            'src:n.fntools_preview||qE(d),loader:'
        ).replace(
            'm=z(()=>{if(p){Me.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})',
            'm=z(async()=>{/*FnTools:poster-import:v2*/r(selected),e()})'
        )
        self.assertIn(V5_IMAGE_MARKER, v5_text)
        self.assertNotIn("var(--semi-color-primary", v5_text)

        # 验证平滑升级至 v7
        upgraded, n = prepare_image_transform(v5_text)
        self.assertEqual(n, 6)
        self.assertIn(IMAGE_MARKER, upgraded)
        self.assertNotIn(V5_IMAGE_MARKER, upgraded)
        self.assertIn('fntools-poster-bar', upgraded)
        self.assertIn('fntools-segmented', upgraded)
        self.assertIn('[ ["native","飞牛"], ["tmdb","TMDB"], ["fanart","Fanart"] ]', upgraded)
        self.assertIn('var(--semi-color-primary, #0064ff)', upgraded)
        self.assertIn('#ffffff', upgraded)

        # 验证还原
        restored, rcount = restore_poster_search_injections(upgraded)
        self.assertEqual(rcount, 6)
        self.assertEqual(restored, self.fixture)

    def test_seamless_upgrade_from_v6_injection(self):
        """测试从宿主机既有的 v6 粗糙按钮注入平滑升级到 v7 分段胶囊选择器。"""
        host_v6_button = (
            '(0,J.jsxs)("div",{className:"flex gap-2 mb-4",children:'
            '[ ["native","飞牛"], ["tmdb","TMDB"], ["fanart","Fanart"] ].map(([key,label])=>'
            '(0,J.jsx)("button",{type:"button",disabled:FNT_source===key,'
            '"aria-pressed":FNT_source===key,'
            'className:"rounded-md px-3.5 py-1.5 text-sm transition-all border font-medium "+'
            '(FNT_source===key?"cursor-default shadow-sm":"cursor-pointer hover:opacity-85"),'
            'style:FNT_source===key?{backgroundColor:"var(--semi-color-primary, #0064ff)",borderColor:"var(--semi-color-primary, #0064ff)",color:"#ffffff",fontWeight:600,opacity:1}:'
            '{backgroundColor:"var(--semi-color-fill-0, rgba(255, 255, 255, 0.06))",borderColor:"var(--semi-color-border, rgba(255, 255, 255, 0.15))",color:"var(--semi-color-text-1, rgba(255, 255, 255, 0.8))",opacity:1},'
            'onClick:()=>{o(null);FNT_setSource(key);d(0,key)},children:label},key))})'
        )
        v6_text = self.fixture.replace(
            '[a,o]=(0,q.useState)(null),{loading:s,data:c,error:u,run:d}=nr(async e=>',
            '[a,o]=(0,q.useState)(null),[FNT_source,FNT_setSource]=(0,q.useState)("native"),{loading:s,data:c,error:u,run:d}=nr(async(e,FNT_requested="native")=>'
        ).replace(
            '(await B.image.getFromCloud(n)).data):{images:[]}',
            '(await (FNT_requested==="tmdb"?(async()=>{/*FnTools:poster-images:v6*/return {data:{images:[]}}})():(async()=>{return B.image.getFromCloud(n)})())).data):{images:[]}'
        ).replace(
            'f=z(()=>{d(Tt(2,5)*100)})',
            'f=z(()=>{o(null);d(Tt(2,5)*100,FNT_source)})'
        ).replace(
            'children:[h&&(0,J.jsx)(yV,',
            'children:[' + host_v6_button + ',h&&(0,J.jsx)(yV,'
        ).replace(
            'src:qE(d),loader:',
            'src:n.fntools_preview||qE(d),loader:'
        ).replace(
            'm=z(()=>{if(p){Me.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})',
            'm=z(async()=>{/*FnTools:poster-import:v2*/r(selected),e()})'
        )
        self.assertIn(V6_IMAGE_MARKER, v6_text)

        # 验证平滑升级至 v7
        upgraded, n = prepare_image_transform(v6_text)
        self.assertEqual(n, 6)
        self.assertIn(IMAGE_MARKER, upgraded)
        self.assertNotIn(V6_IMAGE_MARKER, upgraded)
        self.assertIn('fntools-poster-bar', upgraded)
        self.assertIn('fntools-segmented', upgraded)
        self.assertIn('fntools-seg-btn', upgraded)
        self.assertIn('[ ["native","飞牛"], ["tmdb","TMDB"], ["fanart","Fanart"] ]', upgraded)
        self.assertIn('var(--semi-color-primary, #0064ff)', upgraded)
        self.assertIn('#ffffff', upgraded)

        # 验证还原
        restored, rcount = restore_poster_search_injections(upgraded)
        self.assertEqual(rcount, 6)
        self.assertEqual(restored, self.fixture)

    def test_idempotent_reapply_and_proxy_update(self):
        v5_default, _ = prepare_image_transform(self.fixture)
        self.assertIn('18080', v5_default)

        # Re-apply with custom proxy URL
        v5_proxy, _ = prepare_image_transform(v5_default, proxy_url="https://toolbox.example:8443")
        self.assertIn("https://toolbox.example:8443", v5_proxy)
        self.assertNotIn("18080", v5_proxy)

    def test_coexistence_with_hide_actors_on_same_file(self):
        bh_line = BH_ANCHOR + "a=u();return n.length?(0,J.jsx)('div',{}):null};\n"
        combined = bh_line + self.fixture

        # 1. Apply hide-no-avatar-actors
        with_actors, n_act = prepare_hide_actors_transform(combined, filter_crew=True)
        self.assertEqual(n_act, 1)
        self.assertIn(ACTOR_MARKER, with_actors)

        # 2. Apply poster-search-all-langs
        with_both, n_post = prepare_image_transform(with_actors)
        self.assertEqual(n_post, 6)
        self.assertIn(ACTOR_MARKER, with_both)
        self.assertIn(IMAGE_MARKER, with_both)

        # 3. Revert poster-search-all-langs in-place
        without_poster, n_post_rev = restore_poster_search_injections(with_both)
        self.assertEqual(n_post_rev, 6)
        self.assertIn(ACTOR_MARKER, without_poster)
        self.assertNotIn(IMAGE_MARKER, without_poster)

        # 4. Revert hide-no-avatar-actors
        clean_again, n_act_rev = restore_hide_actors_injection(without_poster)
        self.assertEqual(n_act_rev, 1)
        self.assertEqual(clean_again, combined)

    def test_lifecycle_check_and_status_no_false_red_dot(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir) / "test_bundle.js"
            tmppath.write_text(self.fixture, encoding="utf-8")
            ctx = PatchContext(
                dry_run=False,
                settings={"assets_dir": tmpdir, "tmdb_token": "tmdb-key", "fanart_token": "fanart-key"},
            )

            # 1. Check unpatched
            st_unpatched = self.patch.check(ctx)
            self.assertTrue(st_unpatched.available)
            self.assertFalse(st_unpatched.enabled)
            self.assertIsNone(st_unpatched.healthy)
            self.assertTrue(st_unpatched.message.startswith("待启用"))

            # 2. Real apply
            def fake_write(path, data, mode=None):
                path.write_bytes(data)
            ctx.write = fake_write
            res = self.patch.apply(ctx)
            self.assertTrue(res.ok)

            # Check after apply -> Must be available, enabled, healthy (GREEN DOT!)
            st_patched = self.patch.check(ctx)
            self.assertTrue(st_patched.available)
            self.assertTrue(st_patched.enabled)
            self.assertTrue(st_patched.healthy)
            self.assertIn("默认飞牛自带海报", st_patched.message)
            self.assertNotIn("需配置 API Key", st_patched.message)

            # 3. Revert -> File restored in place, status back to unpatched
            rev_res = self.patch.revert(ctx)
            self.assertTrue(rev_res.ok)
            self.assertEqual(tmppath.read_text(encoding="utf-8"), self.fixture)

            st_reverted = self.patch.check(ctx)
            self.assertTrue(st_reverted.available)
            self.assertFalse(st_reverted.enabled)
            self.assertIsNone(st_reverted.healthy)

    def test_desync_state_auto_reconciled_and_unblocked(self):
        from server import is_poster_search_enabled
        from core import store as _store

        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir) / "test_bundle.js"
            v4_text = self.fixture.replace(
                '(await B.image.getFromCloud(n)).data):{images:[]}',
                '(await (FNT_requested==="tmdb"?(async()=>{/*FnTools:poster-images:v4*/return {data:{images:[]}}})():(async()=>{return B.image.getFromCloud(n)})())).data):{images:[]}'
            )
            tmppath.write_text(v4_text, encoding="utf-8")
            ctx = PatchContext(dry_run=False, settings={"assets_dir": tmpdir})

            # Mock store.patch_state returning enabled=False (the exact bug state after 0.3.11 failed disable)
            with patch.object(_store, "patch_state", return_value={"enabled": False, "backup_id": "mock_backup"}):
                with patch.object(self.patch, "_candidates", return_value=[tmppath]):
                    # Check status acknowledges physical injection
                    st = self.patch.check(ctx)
                    self.assertTrue(st.available)
                    self.assertTrue(st.enabled)
                    self.assertTrue(st.healthy)

                    # When store says False, inspect the bundle with the caller's settings.
                    with patch.object(self.patch, "check", wraps=self.patch.check) as check:
                        self.assertTrue(self.patch._is_enabled(ctx))
                    check.assert_called_once_with(ctx)

                    # is_poster_search_enabled must return True
                    with patch("server._patch.get", return_value=self.patch):
                        self.assertTrue(is_poster_search_enabled())

                    # Revert must succeed in removing v4 injection
                    def fake_write(path, data, mode=None):
                        path.write_bytes(data)
                    ctx.write = fake_write
                    res = self.patch.revert(ctx)
                    self.assertTrue(res.ok)
                    self.assertNotIn(V4_IMAGE_MARKER, tmppath.read_text(encoding="utf-8"))

    def test_check_reports_unavailable_when_structure_does_not_match_any_variant(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir) / "test_bundle.js"
            tmppath.write_text("export function modal(){return null}\n", encoding="utf-8")
            ctx = PatchContext(dry_run=False, settings={"assets_dir": tmpdir})
            st = self.patch.check(ctx)
            self.assertFalse(st.available)
            self.assertFalse(st.enabled)
            self.assertIn("无法唯一定位", st.message)

    def test_images_uses_library_only_if_item_details_need_completion(self):
        body = {"guid": "g", "photo_type": "poster"}
        for item_data, needs_library in (
            ({"type": "movie", "tmdb_id": "42"}, False),
            ({"type": "movie"}, True),
        ):
            with self.subTest(needs_library=needs_library):
                media = Mock()
                media.item_info.return_value = ApiResponse(True, 200, {"data": item_data})
                media.library_entries.return_value = [{"guid": "g", "type": "movie", "trim_id": "tm42"}]
                tmdb = Mock()
                tmdb.images.return_value = {"posters": []}
                with patch("patches.poster_search_all_langs.MediaClient", return_value=media), \
                        patch("patches.poster_search_all_langs.TmdbClient", return_value=tmdb):
                    data, _, _ = self.patch._images(body)
                self.assertEqual(data, {"images": []})
                media.item_info.assert_called_once_with("g")
                self.assertEqual(media.library_entries.call_count, int(needs_library))
                tmdb.images.assert_called_once_with("movie", "42")

    def test_cmd_reapply_all_executes_on_enabled_patches(self):
        from importlib.machinery import SourceFileLoader
        import importlib.util
        import argparse
        cli_path = Path(__file__).resolve().parents[1] / "app/server/bin/fntools"
        loader = SourceFileLoader("fntools_cli", str(cli_path))
        spec = importlib.util.spec_from_loader("fntools_cli", loader)
        fntools_cli = importlib.util.module_from_spec(spec)
        loader.exec_module(fntools_cli)
        cmd_reapply_all = fntools_cli.cmd_reapply_all

        mock_patch = Mock()
        mock_patch.meta.id = "poster-search-all-langs"
        mock_patch.meta.name = "海报搜索"
        with patch("core.patch.all_patches", return_value=[mock_patch]), \
             patch("core.patch.status_of", return_value=Mock(enabled=True)), \
             patch("core.store.patch_state", return_value={"enabled": True}), \
             patch("core.patch.enable", return_value=Mock(ok=True, message="已启用", actions=[], warnings=[])) as mock_enable:
            ret = cmd_reapply_all(argparse.Namespace(dry_run=False))
            self.assertEqual(ret, 0)
            mock_enable.assert_called_once_with(mock_patch, dry_run=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
