#!/usr/bin/env python3
"""测试 UI 精简及后台静默认证/Webhook 能力。"""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "server"))
from clients.emby import EmbyClient
from clients.media import MediaClient, discover_local_token


class UiAndSilentAuthTests(unittest.TestCase):
    def test_ui_html_cleared_of_bloat(self):
        ui_file = Path(__file__).resolve().parent.parent / "app" / "ui" / "index.html"
        self.assertTrue(ui_file.is_file(), "index.html 应当存在")
        content = ui_file.read_text(encoding="utf-8")

        # 1. 飞牛凭据获取表单已彻底从前端移除
        self.assertNotIn("id=\"fn-user\"", content)
        self.assertNotIn("id=\"fn-pass\"", content)
        self.assertNotIn("id=\"fn-login\"", content)
        self.assertNotIn("id=\"fn-logout\"", content)
        self.assertNotIn("setting-fn-auth", content)

        # 2. Webhook 复制模块已彻底从前端移除
        self.assertNotIn("id=\"hook-url\"", content)
        self.assertNotIn("id=\"copy-hook\"", content)
        self.assertNotIn("Emby Webhook 实时触发地址", content)

        # 3. 多余的功能设置按钮已彻底从卡片移除
        self.assertNotIn("goto-setting", content)
        self.assertNotIn("⚙️ 功能设置", content)

        # 4. 冗余开发标签已从卡片中删除
        self.assertNotIn("需 root", content)
        self.assertNotIn("前端注入", content)
        self.assertNotIn("常驻服务", content)

        # 5. 保留了极简单功能开关与紧凑概要栏
        self.assertIn("data-act=\"toggle\"", content)
        self.assertIn("summary-bar", content)
        self.assertIn("stat-enabled", content)

        # 6. 备份管理中包含单项删除与一键清理已回滚
        self.assertIn("btn-prune-reverted", content)
        self.assertIn("data-del-backup", content)

    def test_discover_local_token_safe_and_functional(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_user.db"
            conn = sqlite3.connect(str(db_path))
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE user_session (id INT, token TEXT, created_at TEXT)")
            cursor.execute("INSERT INTO user_session VALUES (1, 'mock_valid_token_1234567890abcdef', '2026-09-17')")
            conn.commit()
            conn.close()

            # discover_local_token should run without error even if no tokens match base
            token = discover_local_token("http://127.0.0.1:9999")
            self.assertIsNone(token)

    def test_emby_ensure_webhook_params(self):
        client = EmbyClient("http://127.0.0.1:8096", "dummy_token")
        ok, msg = client.ensure_webhook("http://127.0.0.1:18080/hook/emby/test")
        # Since 127.0.0.1:8096 is unreachable, should handle exception gracefully
        self.assertFalse(ok)
        self.assertTrue(len(msg) > 0)

    def test_server_backup_delete_routes_registered(self):
        server_file = Path(__file__).resolve().parent.parent / "app" / "server" / "server.py"
        self.assertTrue(server_file.is_file(), "server.py 应当存在")
        content = server_file.read_text(encoding="utf-8")
        self.assertIn("/api/backups/prune-reverted", content)
        self.assertIn("_backup.delete_reverted_records()", content)
        self.assertIn("_backup.delete_record(bid)", content)


if __name__ == "__main__":
    unittest.main()
