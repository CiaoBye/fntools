#!/usr/bin/env python3
"""向导同步、版本一致性、重启顺序与生命周期锁隔离测试。"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WIZARD, CMD_MAIN = ROOT / "wizard", ROOT / "cmd" / "main"
UPGRADE_CB, INSTALL_CB = ROOT / "cmd" / "upgrade_callback", ROOT / "cmd" / "install_callback"

sys.path.insert(0, str(ROOT / "tools"))
from sync_wizard_changelog import build_help_text, parse_changelog  # noqa: E402


class WizardAndVersionTests(unittest.TestCase):
    def test_wizard_matches_changelog_and_manifest_version(self):
        install = json.loads((WIZARD / "install").read_text(encoding="utf-8"))
        upgrade = json.loads((WIZARD / "upgrade").read_text(encoding="utf-8"))
        versions = parse_changelog(3)
        expected = build_help_text(versions)
        for name, data, title in (("install", install, "本版功能与更新"), ("upgrade", upgrade, "升级说明")):
            step = next((s for s in data if s.get("stepTitle") == title), None)
            self.assertIsNotNone(step, name)
            self.assertEqual(step["items"][0]["helpText"], expected)
            self.assertIn(f"v{versions[0][0]}", step["items"][0]["helpText"])
        env_ver = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', (ROOT / "app/server/core/env.py").read_text(), re.M)
        mf_ver = re.search(r"^version\s*=\s*(\S+)", (ROOT / "manifest").read_text(), re.M)
        self.assertEqual(env_ver.group(1), mf_ver.group(1))

    def test_restart_stops_before_start_and_callbacks_restart(self):
        main_txt = CMD_MAIN.read_text(encoding="utf-8")
        block = main_txt[main_txt.find("restart)"):]
        calls = [l.strip() for l in block[:block.find(";;")].splitlines() if l.strip() and not l.strip().startswith("#")]
        self.assertLess(calls.index("stop_process"), calls.index("start_process"))
        self.assertIn("restart", UPGRADE_CB.read_text(encoding="utf-8"))
        self.assertIn("api/health", UPGRADE_CB.read_text(encoding="utf-8"))
        self.assertIn("restart", INSTALL_CB.read_text(encoding="utf-8"))


class ShellLifecycleContractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fntools-lc-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data, self.app, self.cmds = self.root / "var", self.root / "app", self.root / "bin"
        self.calls, self.ver = self.root / "calls", self.root / "ver"
        self.data.mkdir(); self.cmds.mkdir()
        sbin = self.app / "server" / "bin"; sbin.mkdir(parents=True)
        (sbin.parent / "server.py").touch()
        (sbin / "fntools").write_text(
            "import os, sys\nopen(os.environ['TEST_CALLS'], 'a').write(sys.argv[1] + '\\n')\n"
            "sys.exit(int(os.environ.get('TEST_' + sys.argv[1].upper().replace('-', '_') + '_RC', '0')))\n"
        )
        self.ver.write_text("1.0.0")
        self._stub("curl", 'printf \'{"version":"%s"}\\n\' "$(cat "$TEST_VERSION")"')
        m = self.app / "cmd" / "main"; m.parent.mkdir()
        m.write_text('#!/bin/bash\nprintf "%s\\n" "$1" >> "$TEST_CALLS"\n[ "${TEST_RESTART_RC:-0}" = 0 ] || exit "$TEST_RESTART_RC"\nprintf "%s" "${TEST_RESTART_VERSION:-$TRIM_APPVER}" > "$TEST_VERSION"\n')
        m.chmod(0o755)
        for n in ("cat", "chmod", "cp", "date", "dirname", "find", "mkdir", "mktemp", "mv", "rm", "sed", "tee"):
            (self.cmds / n).symlink_to(shutil.which(n))
        (self.cmds / "python3").symlink_to(sys.executable)
        (self.cmds / "bash").symlink_to("/bin/bash")
        self.env = {**os.environ, "PATH": str(self.cmds), "TRIM_APPDEST": str(self.app), "TRIM_PKGVAR": str(self.data),
                    "TRIM_APPVER": "2.0.0", "TRIM_TEMP_LOGFILE": str(self.root / "err"),
                    "TEST_CALLS": str(self.calls), "TEST_VERSION": str(self.ver)}

    def _stub(self, name: str, body: str) -> None:
        p = self.cmds / name; p.write_text(f"#!/bin/bash\n{body}\n"); p.chmod(0o755)

    def _run(self, cb: str, **extra):
        return subprocess.run(["/bin/bash", str(ROOT / "cmd" / cb)], env={**self.env, **extra}, capture_output=True, text=True, timeout=10)

    def test_lock_sharing_and_flock_fail_closed(self):
        lock = self.data / ".lifecycle.lock"
        with lock.open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            with subprocess.Popen(["/bin/bash", str(INSTALL_CB)], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        child.wait(0.15)
                finally:
                    fcntl.flock(fh, fcntl.LOCK_UN)
                    _, err = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, err)
        self._stub("flock", "exit 2")
        for cb in ("install_callback", "upgrade_callback"):
            self.assertNotEqual(self._run(cb).returncode, 0)
        res = self._run("uninstall_init", TRIM_APP_STATUS="UNINSTALL", FNTOOLS_UNINSTALL_FOREGROUND="1",
                        FNTOOLS_UNINSTALL_WAIT="0", FNTOOLS_UNINSTALL_DISAPPEAR_WAIT="0",
                        FNTOOLS_SKIP_HOST_CLEANUP="1", FNTOOLS_APP_MANIFEST=str(self.root / "missing"))
        self.assertNotEqual(res.returncode, 0)

    def test_upgrade_failure_propagation_and_skip_duplicate_restart(self):
        r = self._run("upgrade_callback", TEST_REAPPLY_ALL_RC="1", TEST_RESTART_RC="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ["reapply-all", "restart", "status"])
        self.calls.unlink(); self.ver.write_text("2.0.0")
        r2 = self._run("upgrade_callback", TEST_STATUS_RC="1")
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ["reapply-all", "status"])

    def test_lifecycle_test_mode_isolates_live_patches(self):
        sys.path.insert(0, str(ROOT / "app" / "server"))
        import server as srv
        from core import patch as _patch
        class Dummy(_patch.Patch):
            meta = _patch.PatchMeta(id="dummy-iso", name="Dummy")
            def check(self, ctx): raise AssertionError("should not probe live service")
        with mock.patch.dict(os.environ, {"FNTOOLS_TEST_MODE": "1"}):
            view = srv.patch_view(Dummy())
            self.assertFalse(view["status"]["available"])


if __name__ == "__main__":
    unittest.main()
