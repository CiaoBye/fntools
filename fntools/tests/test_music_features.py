#!/usr/bin/env python3
"""音乐三个独立功能：网页脚本联动、开关语义、旧版迁移与全部还原。"""

import atexit
import os
import runpy
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from threading import RLock
from unittest.mock import patch

os.environ["TRIM_PKGVAR"] = tempfile.mkdtemp(prefix="fntools-music-features-")
atexit.register(shutil.rmtree, os.environ["TRIM_PKGVAR"], ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "server"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import patch as lifecycle  # noqa: E402
from core import store  # noqa: E402
from patches import music_features as mf  # noqa: E402
from patches.music_artist_enhancer import HTML_MARKER_START  # noqa: E402
import test_music_artist_enhancer as music_fixture  # noqa: E402


class MusicFeatureTests(unittest.TestCase):
    def setUp(self):
        # 复用已有测试里的模拟曲库、封面库与网页入口文件
        self.fixture = music_fixture.TestMusicArtistEnhancer("test_loader_health_follows_injection")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        lifecycle.load_patches()
        for path in (store.CONFIG.path, store.STATE.path):
            if path.exists():
                path.unlink()
        store.CONFIG.update({
            "db_path": str(self.fixture.db_path),
            "cover_root": str(self.fixture.cover_root),
            "web_html": str(self.fixture.html_path),
            # 影视补丁的资源目录也指向临时目录：本文件只测音乐功能，
            # 任何情况下都不能改到 NAS 上真实的飞牛影视前端文件（曾经踩过）。
            "assets_dir": str(Path(self.fixture.tmp_dir) / "no-media-assets"),
        })
        music_ids = {mf.LOADER_ID, mf.COVER_ID, mf.METADATA_ID, mf.ALIGN_ID}
        only_music = [p for p in lifecycle.all_patches() if p.meta.id in music_ids]
        from unittest.mock import patch as mock_patch
        from core import bind_mount as _bind_mount
        guard = mock_patch.object(lifecycle, "all_patches", return_value=only_music)
        guard.start()
        self.addCleanup(guard.stop)
        # 隔离宿主 /proc/self/mountinfo，防止测试中的 rollback_everything 触及 NAS 现网挂载
        fake_mountinfo = Path(self.fixture.tmp_dir) / "empty-mountinfo"
        fake_mountinfo.write_text("", encoding="utf-8")
        mi_guard = mock_patch.object(_bind_mount, "MOUNTINFO_PATH", fake_mountinfo)
        mi_guard.start()
        self.addCleanup(mi_guard.stop)
        umount_guard = mock_patch.object(_bind_mount, "bind_umount", return_value=(True, "mocked"))
        umount_guard.start()
        self.addCleanup(umount_guard.stop)
        self.cover = lifecycle.get(mf.COVER_ID)
        self.metadata = lifecycle.get(mf.METADATA_ID)
        self.align = lifecycle.get(mf.ALIGN_ID)

    def html(self) -> str:
        return self.fixture.html_path.read_text(encoding="utf-8")

    def settings(self) -> dict:
        return lifecycle.get(mf.LOADER_ID).handle_request("GET", "/settings", {})[1]["data"]

    def test_each_music_feature_is_its_own_visible_patch(self):
        loader = lifecycle.get(mf.LOADER_ID)
        self.assertTrue(loader.meta.hidden)
        self.assertFalse(loader.meta.default_enabled)
        for feature in (self.cover, self.metadata, self.align):
            self.assertEqual(feature.meta.group, "music")
            self.assertFalse(feature.meta.hidden)
        self.assertFalse(self.align.meta.default_enabled, "直接改数据库的净化不能被一键推荐开启")

    def test_web_loader_follows_features_that_need_it(self):
        self.assertTrue(lifecycle.enable(self.cover).ok)
        self.assertEqual(self.html().count(HTML_MARKER_START), 1)
        self.assertEqual(self.settings(), {"cover_button": True, "auto_fill_year": False})

        self.assertTrue(lifecycle.enable(self.metadata).ok)
        self.assertEqual(self.html().count(HTML_MARKER_START), 1, "第二个功能不应重复注入")

        self.assertTrue(lifecycle.disable(self.cover).ok)
        self.assertIn(HTML_MARKER_START, self.html(), "曲目信息同步仍需要网页脚本")
        self.assertEqual(self.settings(), {"cover_button": False, "auto_fill_year": True})

        self.assertTrue(lifecycle.disable(self.metadata).ok)
        self.assertNotIn(HTML_MARKER_START, self.html())
        self.assertIn("</body>", self.html())
        self.assertFalse(store.patch_state(mf.LOADER_ID).get("enabled"))

    def test_cover_without_web_button_does_not_touch_music_page(self):
        store.CONFIG.set("inject_web_button", False)
        self.assertTrue(lifecycle.enable(self.cover).ok)
        self.assertNotIn(HTML_MARKER_START, self.html())
        self.assertEqual(self.settings()["cover_button"], False)

    def test_loader_failure_does_not_enable_metadata_feature(self):
        self.fixture.html_path.write_text('<html><body>missing closing body', encoding='utf-8')
        result = lifecycle.enable(self.metadata)
        self.assertFalse(result.ok)
        self.assertIn("网页脚本同步失败", result.message)
        self.assertFalse(store.patch_state(mf.METADATA_ID).get("enabled"))
        self.assertFalse(store.patch_state(mf.LOADER_ID).get("enabled"))
        self.assertFalse(self.settings()["auto_fill_year"])
        self.assertNotIn(HTML_MARKER_START, self.html())

    def test_loader_exception_is_propagated_to_feature(self):
        from unittest.mock import patch as mock_patch
        with mock_patch.object(mf._patch, "status_of", side_effect=OSError("网页不可读")):
            result = self.cover.apply(lifecycle.build_ctx(self.cover))
        self.assertFalse(result.ok)
        self.assertIn("网页不可读", result.message)

    def test_loader_disable_failure_is_propagated(self):
        from unittest.mock import patch as mock_patch
        from core.patch import ApplyResult
        self.assertTrue(lifecycle.enable(self.metadata).ok)
        with mock_patch.object(mf._patch, "disable", return_value=ApplyResult(ok=False, message="文件还原失败")):
            result = self.metadata.revert(lifecycle.build_ctx(self.metadata))
        self.assertFalse(result.ok)
        self.assertIn("文件还原失败", result.message)

    def add_duet_track(self):
        with sqlite3.connect(str(self.fixture.db_path)) as conn:
            conn.execute("INSERT INTO artist (id, guid, name, cover_guid) VALUES (3, 'guid-3', '五条人', NULL)")
            conn.execute("INSERT INTO artist (id, guid, name, cover_guid) VALUES (4, 'guid-4', '左小祖咒', NULL)")
            conn.execute("INSERT INTO album (id, name) VALUES (303, '我爱邓丽君')")
            conn.execute("INSERT INTO album_artist (album_id, artist_id, artist_order) VALUES (303, 3, 0)")
            conn.execute("INSERT INTO track (id, album_id, audio_file_id, title) VALUES (203, 303, 101, '瞎子 疯子 骗子')")
            conn.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (203, 3, 0)")
            conn.execute("INSERT INTO track_artist (track_id, artist_id, artist_order) VALUES (203, 4, 1)")

    def test_align_with_nothing_to_do_says_so(self):
        res = lifecycle.enable(self.align)
        self.assertTrue(res.ok)
        self.assertIn("没有需要净化", res.message)
        self.assertFalse(lifecycle.status_of(self.align).enabled)

    def test_align_switch_aligns_and_reverts(self):
        self.add_duet_track()
        self.assertFalse(lifecycle.status_of(self.align).enabled)
        on = lifecycle.enable(self.align)
        self.assertTrue(on.ok, on.message)
        self.assertTrue(lifecycle.status_of(self.align).enabled)
        again = lifecycle.enable(self.align)
        self.assertTrue(again.ok)
        self.assertIn("已处于净化状态", again.message)
        off = lifecycle.disable(self.align)
        self.assertTrue(off.ok, off.message)
        self.assertFalse(lifecycle.status_of(self.align).enabled)

    def test_align_and_revert_do_not_create_a_missing_database(self):
        missing = Path(self.fixture.tmp_dir) / "missing #?.db"
        for operation in (mf._album_align.align_album_artists, mf._album_align.revert_album_artists):
            with self.subTest(operation=operation.__name__):
                with self.assertRaises(sqlite3.OperationalError):
                    operation(missing, RLock())
                self.assertFalse(missing.exists())

    def test_align_rolls_back_journal_on_write_failure(self):
        self.add_duet_track()
        with patch.object(mf._album_align, "record_journal", side_effect=sqlite3.OperationalError("write failed")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "write failed"):
                mf._album_align.align_album_artists(self.fixture.db_path, RLock())
        self.assertFalse(mf._align_journal(self.fixture.db_path)[0])
        with sqlite3.connect(str(self.fixture.db_path)) as conn:
            artists = conn.execute("SELECT artist_id FROM track_artist WHERE track_id = 203 ORDER BY artist_order")
            self.assertEqual(artists.fetchall(), [(3,), (4,)])

    def test_align_disable_lock_error_remains_pending_until_retry(self):
        self.add_duet_track()
        self.assertTrue(lifecycle.enable(self.align).ok)
        with patch.object(mf._album_align, "connect_ro", side_effect=sqlite3.OperationalError("database is locked")):
            off = lifecycle.disable(self.align)
        self.assertFalse(off.ok)
        self.assertIn("database is locked", off.message)
        state = store.patch_state(mf.ALIGN_ID)
        self.assertTrue(state["enabled"] and state["rollback_pending"])
        self.assertTrue(mf._align_journal(self.fixture.db_path)[0])

        retry = lifecycle.disable(self.align)
        self.assertTrue(retry.ok, retry.message)
        state = store.patch_state(mf.ALIGN_ID)
        self.assertFalse(state["enabled"] or state["rollback_pending"])
        self.assertFalse(mf._align_journal(self.fixture.db_path)[0])

    def test_corrupt_db_does_not_look_like_an_empty_align_journal(self):
        corrupt = Path(self.fixture.tmp_dir) / "corrupt.db"
        corrupt.write_bytes(b"invalid sqlite database" * 32)
        store.CONFIG.set("db_path", str(corrupt))
        store.set_patch_state(mf.ALIGN_ID, enabled=True)

        off = lifecycle.disable(self.align)

        self.assertFalse(off.ok)
        self.assertIn("净化记录还原失败", off.message)
        self.assertTrue(store.patch_state(mf.ALIGN_ID)["rollback_pending"])

    def test_rollback_everything_removes_script_and_reverts_align(self):
        self.add_duet_track()
        for feature in (self.cover, self.metadata, self.align):
            self.assertTrue(lifecycle.enable(feature).ok)
        outcome = lifecycle.rollback_everything()
        self.assertTrue(outcome["ok"], outcome)
        self.assertNotIn(HTML_MARKER_START, self.html())
        self.assertFalse(lifecycle.status_of(self.align).enabled)

    def test_import_does_not_migrate_or_construct_a_second_service(self):
        store.set_patch_state(mf.LOADER_ID, enabled=True)
        state_before = store.STATE.path.read_bytes()
        with patch.object(lifecycle, "register", side_effect=lambda cls: cls), \
             patch.object(mf.MusicArtistEnhancer, "__init__", side_effect=AssertionError("duplicate service")):
            runpy.run_path(mf.__file__, run_name="patches._music_features_import_test")
        self.assertEqual(store.STATE.path.read_bytes(), state_before)
        self.assertFalse(store.STATE.get("music_split_migrated"))

    def test_watcher_reads_data_root_when_first_used(self):
        refresh = mf.MusicAutoRefresh()
        root = Path(self.fixture.tmp_dir)
        with patch.object(mf._env, "DATA_ROOT", root):
            self.assertEqual(refresh.watcher.state_path, root / "music-auto-refresh.json")
            self.assertIs(refresh.watcher.service, lifecycle.get(mf.LOADER_ID))

    def test_startup_migrates_state_before_checking_patches(self):
        import server

        store.set_patch_state(mf.LOADER_ID, enabled=True)
        store.STATE.set("initialized", True)
        observed = []

        original_status = lifecycle.status_of

        def status_after_migration(patch_obj):
            observed.append(store.patch_state(mf.COVER_ID).get("enabled"))
            return original_status(patch_obj)

        with patch.object(server, "_ensure_auth_artifacts"), \
             patch.object(server._backup, "reconcile_superseded"), \
             patch.object(server, "report_interrupted_transactions"), \
             patch("clients.media.discover_local_token", return_value=None), \
             patch.object(server, "_data_root_drifted", return_value=False), \
             patch.object(lifecycle, "all_patches", return_value=[self.cover]), \
             patch.object(lifecycle, "status_of", side_effect=status_after_migration) as status:
            server._initialize(test_mode=False)
        status.assert_called_once_with(self.cover)
        self.assertEqual(observed, [True])

    def test_migration_from_single_music_patch(self):
        store.set_patch_state(mf.LOADER_ID, enabled=True)
        store.CONFIG.set("music_auto_fill_year", False)
        mf.migrate_from_single_patch()
        self.assertTrue(store.patch_state(mf.COVER_ID).get("enabled"))
        self.assertFalse(store.patch_state(mf.METADATA_ID).get("enabled"))
        # 只迁移一次：之后用户关掉的开关不会被再次打开
        store.set_patch_state(mf.COVER_ID, enabled=False)
        mf.migrate_from_single_patch()
        self.assertFalse(store.patch_state(mf.COVER_ID).get("enabled"))

    def test_migration_keeps_auto_year_on_by_default(self):
        store.set_patch_state(mf.LOADER_ID, enabled=True)
        mf.migrate_from_single_patch()
        self.assertTrue(store.patch_state(mf.METADATA_ID).get("enabled"))


if __name__ == "__main__":
    unittest.main()
