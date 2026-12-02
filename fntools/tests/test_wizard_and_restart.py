#!/usr/bin/env python3
"""安装/升级向导契约测试。

覆盖两类此前的真实缺陷：
  1. 向导更新说明长期停留在旧版本 —— 装完新版本，安装页面还在讲几个版本前的功能；
  2. 升级/安装回调不重启服务 —— 服务继续跑旧代码，用户必须手动停用再启用。

这里做静态与结构断言，防止再次漏同步（部署流程里另有 sync --check 门禁）。
"""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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


class ShellLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-lifecycle-contract-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "var"
        self.app = self.root / "app"
        self.commands = self.root / "bin"
        self.calls = self.root / "calls"
        self.version = self.root / "version"
        self.data.mkdir()
        self.commands.mkdir()
        server_bin = self.app / "server" / "bin"
        server_bin.mkdir(parents=True)
        (server_bin.parent / "server.py").touch()
        (server_bin / "fntools").write_text(
            "import os, sys\n"
            "with open(os.environ['TEST_CALLS'], 'a') as log:\n"
            "    log.write(sys.argv[1] + '\\n')\n"
            "sys.exit(int(os.environ.get('TEST_' + sys.argv[1].upper().replace('-', '_') + '_RC', '0')))\n"
        )
        self.version.write_text("1.0.0")
        self.stub("curl", 'printf \'{"version":"%s"}\\n\' "$(cat "$TEST_VERSION")"')
        main = self.app / "cmd" / "main"
        main.parent.mkdir()
        main.write_text('#!/bin/bash\nprintf "%s\\n" "$1" >> "$TEST_CALLS"\n'
                        '[ "${TEST_RESTART_RC:-0}" = 0 ] || exit "$TEST_RESTART_RC"\n'
                        'printf "%s" "${TEST_RESTART_VERSION:-$TRIM_APPVER}" > "$TEST_VERSION"\n')
        main.chmod(0o755)
        # 显式构造没有 flock 的 PATH，在 Linux 和 macOS 上都执行 fcntl 回退。
        for name in ("cat", "chmod", "cp", "date", "dirname", "find", "mkdir",
                     "mktemp", "mv", "rm", "sed", "tee"):
            (self.commands / name).symlink_to(shutil.which(name))
        (self.commands / "python3").symlink_to(sys.executable)
        (self.commands / "bash").symlink_to("/bin/bash")
        self.env = {**os.environ, "PATH": str(self.commands), "TRIM_APPDEST": str(self.app),
                    "TRIM_PKGVAR": str(self.data), "TRIM_APPVER": "2.0.0",
                    "TRIM_TEMP_LOGFILE": str(self.root / "error"),
                    "TEST_CALLS": str(self.calls), "TEST_VERSION": str(self.version)}

    def stub(self, name, commands):
        path = self.commands / name
        path.write_text(f"#!/bin/bash\n{commands}\n")
        path.chmod(0o755)

    def run_callback(self, name, **env):
        return subprocess.run(["/bin/bash", str(ROOT / "cmd" / name)],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=10)

    def test_main_and_generation_share_the_fcntl_lock(self):
        # 安装回调先建 logs 再读写安装代次；main 同样不得在持锁期间执行 stop。
        lock = self.data / ".lifecycle.lock"
        for name, args, log in (
            ("install_callback", [], "install.log"),
            ("main", ["stop"], "lifecycle.log"),
        ):
            with self.subTest(action=name), lock.open("a") as parent_lock:
                fcntl.flock(parent_lock, fcntl.LOCK_EX)
                with subprocess.Popen(["/bin/bash", str(ROOT / "cmd" / name), *args],
                                      env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                    try:
                        with self.assertRaises(subprocess.TimeoutExpired):
                            child.wait(0.2)
                        log_path = self.data / "logs" / log
                        self.assertFalse(log_path.exists() and log_path.stat().st_size)
                    finally:
                        fcntl.flock(parent_lock, fcntl.LOCK_UN)
                        _, error = child.communicate(timeout=10)
                    self.assertEqual(child.returncode, 0, error)
                    self.assertGreater(log_path.stat().st_size, 0)
        self.assertTrue((self.data / ".install_gen").read_text().strip())

    def test_native_flock_failure_aborts_callbacks_without_overwriting_generation(self):
        self.stub("flock", "exit 2")
        gen = self.data / ".install_gen"
        gen.write_text("old-generation\n")
        for callback in ("install_callback", "upgrade_callback"):
            with self.subTest(callback=callback):
                result = self.run_callback(callback)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("无法更新安装代次", result.stderr)
        self.assertEqual(gen.read_text(), "old-generation\n")
        self.assertFalse(self.calls.exists())
        main = subprocess.run(["/bin/bash", str(CMD_MAIN), "stop"], env=self.env,
                              capture_output=True, text=True, timeout=10)
        self.assertNotEqual(main.returncode, 0)
        self.assertIn("无法获取生命周期锁", (self.root / "error").read_text())

    def test_uninstall_jobs_fail_closed_when_lock_fails(self):
        self.stub("flock", "exit 2")
        for callback in ("uninstall_callback", "uninstall_init"):
            with self.subTest(callback=callback):
                result = self.run_callback(
                    callback, TRIM_APP_STATUS="UNINSTALL", FNTOOLS_UNINSTALL_FOREGROUND="1",
                    FNTOOLS_UNINSTALL_WAIT="0", FNTOOLS_UNINSTALL_DISAPPEAR_WAIT="0",
                    FNTOOLS_SKIP_HOST_CLEANUP="1", FNTOOLS_APP_MANIFEST=str(self.root / "missing"),
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("无法获取生命周期锁", (self.data / "logs" / "uninstall.log").read_text())
        self.assertFalse(self.calls.exists())
        self.assertEqual(list(self.data.glob(".uninstall-runner.*")), [])
        self.assertEqual(list(self.data.glob(".uninstall-fallback-*")), [])

    def test_upgrade_propagates_reapply_and_restart_failures(self):
        result = self.run_callback("upgrade_callback", TEST_REAPPLY_ALL_RC="1", TEST_RESTART_RC="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ["reapply-all", "restart", "status"])
        log = (self.data / "logs" / "upgrade.log").read_text()
        for error in ("部分补丁重新应用失败", "服务重启失败", "运行版本 1.0.0 与期望 2.0.0 不一致"):
            self.assertIn(error, log)
            self.assertIn(error, (self.root / "error").read_text())

    def test_upgrade_status_warning_keeps_success_and_skips_duplicate_restart(self):
        self.version.write_text("2.0.0")
        result = self.run_callback("upgrade_callback", TEST_STATUS_RC="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["reapply-all", "status"])
        log = (self.data / "logs" / "upgrade.log").read_text()
        self.assertIn("跳过重复重启", log)
        self.assertIn("状态巡检失败", log)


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
