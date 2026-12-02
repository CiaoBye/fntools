#!/usr/bin/env python3
"""自动刷新只复用有效管理员会话，启停与刷新审计契约。"""
import atexit
from contextlib import closing
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ['TRIM_PKGVAR'] = tempfile.mkdtemp(prefix='fntools-auto-auth-')
atexit.register(shutil.rmtree, os.environ['TRIM_PKGVAR'], ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/server'))
from core import log, store
from core.patch import PatchContext
from patches import music_features as mf
from patches.music_artist_enhancer import _serialized_music_write


class AutoRefreshAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'music.db'
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executescript('''CREATE TABLE user (id INTEGER,role TEXT,status TEXT);
                CREATE TABLE user_token (id INTEGER,user_id INTEGER,token TEXT,expired_at TEXT,updated_at TEXT);''')
            c.executemany('INSERT INTO user VALUES (?,?,?)', [(1,'admin','active'),(2,'user','active'),(3,'admin','disabled')])
        self.service = mf.MusicAutoRefresh()
        guard = patch.object(mf._music_service(), '_find_music_db', return_value=self.db)
        guard.start()
        self.addCleanup(guard.stop)

    def insert(self, uid, token, expiry='2999-01-01', updated='2026-09-30', ident=1):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute('INSERT INTO user_token VALUES (?,?,?,?,?)', (ident,uid,token,expiry,updated))

    def test_only_active_admin_unexpired_token_is_used(self):
        self.insert(2, 'user-token-1234567890', ident=1)
        self.insert(3, 'disabled-token-1234567890', ident=2)
        self.insert(1, 'expired-token-1234567890', expiry='2000-01-01', ident=3)
        self.assertEqual(self.service._token(), '')
        self.insert(1, 'valid-token-1234567890', ident=4)
        self.assertEqual(self.service._token(), 'valid-token-1234567890')
        self.assertNotIn('valid-token', store.CONFIG.path.read_text() if store.CONFIG.path.exists() else '')

    def test_newest_valid_session_and_header_validation(self):
        self.insert(1, 'older-token-1234567890', updated='2026-09-29', ident=1)
        self.insert(1, 'newer-token-1234567890', ident=2)
        self.insert(1, 'malformed-token\r\nCookie:evil', ident=3)
        self.assertEqual(self.service._token(), 'newer-token-1234567890')

    def test_unknown_auth_schema_fails_closed(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute('DROP TABLE user_token')
        self.assertEqual(self.service._token(), '')

    def test_default_off_and_lifecycle(self):
        self.assertFalse(self.service.meta.default_enabled)
        self.assertFalse(self.service.uses_web)
        self.service._watcher = Mock()
        with patch.object(mf, '_enabled', return_value=False):
            self.assertTrue(self.service.apply(PatchContext(dry_run=False)).ok)
        self.service.watcher.reset_baseline.assert_not_called()
        self.service.watcher.start.assert_not_called()
        self.assertTrue(self.service.revert(PatchContext(dry_run=False)).ok)
        self.service.watcher.stop.assert_called_once()

    def test_reapply_and_restart_keep_saved_baseline(self):
        self.service._watcher = Mock()
        with patch.object(mf, '_enabled', return_value=True), \
                patch.object(mf.workers, 'is_host', return_value=True):
            self.service.apply(PatchContext(dry_run=False))
            self.service.on_start(PatchContext(dry_run=False))
        self.service.watcher.reset_baseline.assert_not_called()
        self.service.watcher.start.assert_called_once()

    def test_dry_run_does_not_start_or_stop(self):
        self.service._watcher = Mock()
        self.service.apply(PatchContext(dry_run=True))
        self.service.revert(PatchContext(dry_run=True))
        self.service.watcher.assert_not_called()
        self.service.watcher.start.assert_not_called()
        self.service.watcher.stop.assert_not_called()

    def test_refresh_audit_does_not_contain_token_or_lyric_body(self):
        @_serialized_music_write
        def refresh_metadata(owner, guids, token):
            return {'refreshed':1,'lyrics_updated':2,'lyric_backups':['backup.json']}
        with patch.object(log, 'audit') as audit, patch.object(log, 'info') as info:
            refresh_metadata(None,['track-guid'], 'PRIVATE-TOKEN')
        self.assertNotIn('PRIVATE-TOKEN', str(audit.call_args))
        self.assertIn('backup.json', str(audit.call_args))
        self.assertIn('2', str(info.call_args))

    def test_exception_is_audited_without_exception_secrets(self):
        @_serialized_music_write
        def refresh_metadata(owner, guids, token):
            raise ValueError('PRIVATE-TOKEN')
        with patch.object(log, 'audit') as audit, patch.object(log, 'error') as error:
            with self.assertRaises(ValueError):
                refresh_metadata(None,['track-guid'],'PRIVATE-TOKEN')
        self.assertEqual(audit.call_args.kwargs['result'], 'error')
        self.assertNotIn('PRIVATE-TOKEN', str(audit.call_args))
        self.assertNotIn('PRIVATE-TOKEN', str(error.call_args))

if __name__ == '__main__':
    unittest.main()
