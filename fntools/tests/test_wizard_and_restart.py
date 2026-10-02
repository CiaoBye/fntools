#!/usr/bin/env python3
"""安装/升级向导契约测试。

覆盖两类此前的真实缺陷：
  1. 向导更新说明长期停留在旧版本 —— 装完新版本，安装页面还在讲几个版本前的功能；
  2. 升级/安装回调不重启服务 —— 服务继续跑旧代码，用户必须手动停用再启用。

这里做静态与结构断言，防止再次漏同步（部署流程里另有 sync --check 门禁）。
"""

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WIZARD = ROOT / "wizard"
CMD_MAIN = ROOT / "cmd" / "main"
UPGRADE_CB = ROOT / "cmd" / "upgrade_callback"
INSTALL_CB = ROOT / "cmd" / "install_callback"

sys.path.insert(0, str(ROOT / "tools"))
from sync_wizard_changelog import (  # noqa: E402
    CHANGELOG,
    build_help_text,
    parse_changelog,
)


def changelog_versions(limit: int = 3):
    return parse_changelog(limit)


class WizardContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.install = json.loads((WIZARD / "install").read_text(encoding="utf-8"))
        cls.upgrade = json.loads((WIZARD / "upgrade").read_text(encoding="utf-8"))

    def _step(self, data, title):
        step = next((s for s in data if s.get("stepTitle") == title), None)
        self.assertIsNotNone(step, f"缺少步骤「{title}」")
        return step

    def test_wizard_files_are_valid_json(self):
        self.assertTrue(isinstance(self.install, list) and self.install)
        self.assertTrue(isinstance(self.upgrade, list) and self.upgrade)

    def test_install_wizard_mentions_newest_version(self):
        versions = changelog_versions()
        newest = versions[0][0]
        text = self._step(self.install, "本版功能与更新")["items"][0]["helpText"]
        self.assertIn(f"v{newest}", text,
                      f"安装向导未提到最新版本 v{newest}（更新说明漏同步）")

    def test_upgrade_wizard_mentions_newest_version(self):
        versions = changelog_versions()
        newest = versions[0][0]
        text = self._step(self.upgrade, "升级说明")["items"][0]["helpText"]
        self.assertIn(f"v{newest}", text,
                      f"升级向导未提到最新版本 v{newest}（更新说明漏同步）")

    def test_wizard_text_matches_changelog_exactly(self):
        """向导文案必须与由 CHANGELOG 生成的文本一致，避免手工改动后漂移。"""
        expected = build_help_text(changelog_versions())
        for name, data, title in (
            ("install", self.install, "本版功能与更新"),
            ("upgrade", self.upgrade, "升级说明"),
        ):
            with self.subTest(wizard=name):
                actual = self._step(data, title)["items"][0]["helpText"]
                self.assertEqual(actual, expected,
                                 f"{name} 向导文案与 CHANGELOG 不一致，"
                                 f"请运行 python3 tools/sync_wizard_changelog.py")

    def test_upgrade_wizard_covers_recent_versions(self):
        versions = changelog_versions()
        text = self._step(self.upgrade, "升级说明")["items"][0]["helpText"]
        for version, _ in versions[:2]:
            with self.subTest(version=version):
                self.assertIn(f"v{version}", text)

    def test_upgrade_wizard_states_restart_behavior(self):
        """向导说明应与实际回调行为一致，不展示无人读取的选择项。"""
        step = self._step(self.upgrade, "升级后建议")
        self.assertFalse(any(i.get("field") == "wizard_after_upgrade" for i in step["items"]))
        self.assertIn("自动重启", " ".join(i.get("helpText", "") for i in step["items"]))

    def test_install_wizard_does_not_offer_ignored_autostart_choice(self):
        step = self._step(self.install, "预设行为")
        self.assertFalse(any(i.get("field") == "wizard_autostart_patches" for i in step["items"]))
        self.assertIn("恢复此前已启用", " ".join(i.get("helpText", "") for i in step["items"]))


class UpgradeRestartTests(unittest.TestCase):
    """回调必须真正重启服务，而不是只重新写补丁文件。"""

    @classmethod
    def setUpClass(cls):
        cls.main = CMD_MAIN.read_text(encoding="utf-8")
        cls.upgrade = UPGRADE_CB.read_text(encoding="utf-8")
        cls.install = INSTALL_CB.read_text(encoding="utf-8")

    def test_main_supports_restart(self):
        self.assertIn("restart)", self.main, "cmd/main 未实现 restart 动作")
        self.assertIn("stop_process", self.main)
        self.assertIn("start_process", self.main)

    def test_restart_stops_before_start(self):
        """必须先 stop 再 start —— start 遇到「已在运行」会直接跳过，等于没重启。"""
        block = self.main[self.main.find("restart)"):]
        block = block[: block.find(";;")]
        # 只看真实调用行：注释里也会出现这两个函数名，直接 find 会误判
        calls = [line.strip() for line in block.splitlines()
                 if line.strip() and not line.strip().startswith("#")]
        self.assertIn("stop_process", calls, "restart 未调用 stop_process")
        self.assertIn("start_process", calls, "restart 未调用 start_process")
        self.assertLess(calls.index("stop_process"), calls.index("start_process"),
                        "restart 未先停止旧进程")

    def test_upgrade_callback_restarts_service(self):
        self.assertIn("restart", self.upgrade,
                      "升级回调未重启服务：装完新版本仍需手动停用再启用")

    def test_upgrade_callback_verifies_running_version(self):
        self.assertIn("api/health", self.upgrade, "升级回调未校验运行版本")
        self.assertIn("TRIM_APPVER", self.upgrade, "未与期望版本比对")

    def test_install_callback_restarts_service(self):
        self.assertIn("restart", self.install,
                      "安装回调未重启服务：覆盖安装时会继续跑旧代码")


class VersionConsistencyTests(unittest.TestCase):
    """服务常量与安装清单必须同步，避免升级后自愈线程无限重启。"""

    def test_running_version_matches_manifest(self):
        env_source = (ROOT / "app" / "server" / "core" / "env.py").read_text(
            encoding="utf-8"
        )
        manifest = (ROOT / "manifest").read_text(encoding="utf-8")
        code_match = re.search(r'^APP_VERSION\s*=\s*["\']([^"\']+)', env_source, re.M)
        manifest_match = re.search(r"^version\s*=\s*([^\s]+)", manifest, re.M)
        self.assertIsNotNone(code_match, "未找到服务 APP_VERSION 常量")
        self.assertIsNotNone(manifest_match, "未找到 manifest version")
        self.assertEqual(code_match.group(1), manifest_match.group(1),
                         "服务版本与安装清单不一致会触发重复自愈重启")


if __name__ == "__main__":
    unittest.main(verbosity=2)
