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
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _ui_loader as ui_loader
        self.assertTrue(ui_loader.HTML_PATH.is_file(), "index.html 应当存在")
        content = ui_loader.load_ui_bundle()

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

        # 5. 侧栏导航 + 一个功能一栏的列表，每栏保留功能开关
        self.assertIn('data-act="toggle"', content)
        self.assertIn('id="nav-groups"', content)
        self.assertIn("feature-list", content)
        self.assertNotIn("summary-bar", content, "旧的「系统功能扩展」汇总栏应已移除")

        # 6. 备份管理中包含单项删除与一键清理已回滚
        self.assertIn("btn-prune-reverted", content)
        self.assertIn("data-del-backup", content)

    def test_patch_groups_cover_every_patch(self):
        """功能页按分组展示：每个功能都要声明分组，面板的兜底表也要覆盖到。"""
        import re
        from core import patch as lifecycle
        lifecycle.load_patches()
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _ui_loader as ui_loader
        ui = ui_loader.load_ui_bundle()
        self.assertIn('id="nav-groups"', ui)
        declared = set(re.findall(r"\{ id: '(\w+)', icon:", ui))
        fallback = dict(re.findall(r"'([\w-]+)': '(media|music|docker)'", ui))
        for p in lifecycle.all_patches():
            if p.meta.hidden:          # 内部基础设施补丁不在面板出现
                continue
            self.assertIn(p.meta.group, declared, f"{p.meta.id} 未声明面板里存在的分组")
            self.assertEqual(fallback.get(p.meta.id), p.meta.group, f"{p.meta.id} 的面板兜底分组不一致")
            self.assertEqual(p.meta.to_dict()["group"], p.meta.group)

    def test_discover_local_token_safe_and_functional(self):
        from unittest.mock import patch
        from clients import media as media_mod
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_user.db"
            conn = sqlite3.connect(str(db_path))
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE user_session (id INT, token TEXT, created_at TEXT)")
            cursor.execute("INSERT INTO user_session VALUES (1, 'mock_valid_token_1234567890abcdef', '2026-09-17')")
            conn.commit()
            conn.close()
            patterns = [str(Path(tmpdir) / "*.db")]

            def check(client):
                return (client.token == "mock_valid_token_1234567890abcdef", "")

            # 搜索路径可注入：真正读到临时库并探测出 token
            media_mod._reset_discovery_state()
            with patch.object(MediaClient, "check_token", autospec=True, side_effect=check) as probe:
                token = discover_local_token("http://127.0.0.1:9999", patterns=patterns)
            self.assertEqual(token, "mock_valid_token_1234567890abcdef")
            self.assertEqual(probe.call_count, 1)

            # 候选都无效时返回 None
            media_mod._reset_discovery_state()
            with patch.object(MediaClient, "check_token", return_value=(False, "invalid")):
                self.assertIsNone(discover_local_token("http://127.0.0.1:9999", patterns=patterns))
            media_mod._reset_discovery_state()

    def test_emby_ensure_webhook_params(self):
        client = EmbyClient("http://127.0.0.1:8096", "dummy_token")
        ok, msg = client.ensure_webhook("http://127.0.0.1:18080/hook/emby/test")
        # Since 127.0.0.1:8096 is unreachable, should handle exception gracefully
        self.assertFalse(ok)
        self.assertTrue(len(msg) > 0)

    def test_server_backup_delete_routes_registered(self):
        routes_file = Path(__file__).resolve().parent.parent / "app" / "server" / "server_routes.py"
        self.assertTrue(routes_file.is_file(), "server_routes.py 应当存在")
        content = routes_file.read_text(encoding="utf-8")
        self.assertIn("/api/backups/prune-reverted", content)
        self.assertIn("_backup.delete_reverted_records()", content)
        self.assertIn("_backup.delete_record(bid)", content)


if __name__ == "__main__":
    unittest.main()
