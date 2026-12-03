#!/usr/bin/env python3
"""v0.8.0 P0+P1 前端修复与图标页 UX 改造回归测试。"""

import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import _ui_loader as ui_loader  # noqa: E402

HTML_PATH = ui_loader.HTML_PATH


class TestUiP0P1Fixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw_html = ui_loader.load_ui_html()
        cls.html = ui_loader.load_ui_bundle()
        cls.script = ui_loader.load_ui_script_bundle()

    def _run_node(self, js_code: str) -> str:
        res = subprocess.run(
            ["node", "-e", js_code],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return res.stdout.strip()

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行前端脚本校验")
    def test_inline_script_parses_cleanly(self):
        scripts = ui_loader.list_ui_script_paths()
        self.assertGreaterEqual(len(scripts), 5, "index.html 应按模块化顺序引用资产脚本")
        paths_js = "[" + ",".join(repr(str(p)) for p in scripts) + "]"
        out = self._run_node(
            "const fs=require('fs'),vm=require('vm');"
            f"const paths={paths_js};"
            "let combined='';"
            "for(const p of paths){const s=fs.readFileSync(p,'utf8');new vm.Script(s,{filename:p});combined+=s+'\\n';}"
            "new vm.Script(combined,{filename:'bundle.js'});"
            "console.log('OK');"
        )
        self.assertEqual(out, "OK")

    def test_h6_toast_z_index_above_drawers_and_modals(self):
        toast_rule = re.search(r"\.toast\s*\{(.*?)\}", self.html, re.S)
        self.assertIsNotNone(toast_rule)
        z_match = re.search(r"z-index:\s*(\d+)", toast_rule.group(1))
        self.assertIsNotNone(z_match)
        self.assertGreater(int(z_match.group(1)), 99999)

    def test_h7_secret_fields_never_backfill_mask(self):
        self.assertIn("SECRET_FIELDS", self.script)
        self.assertIn("'danmaku_url'", self.script)
        self.assertIn("function syncSecretInput", self.script)
        self.assertIn('data-clear-secret="emby_token"', self.html)
        self.assertIn('data-clear-secret="tmdb_token"', self.html)
        self.assertIn('data-clear-secret="fanart_token"', self.html)
        self.assertIn("未登录访客亦可读", self.script)
        sync_fn = re.search(r"function syncSecretInput\(el\)\s*\{([\s\S]*?)\n\}", self.script)
        self.assertIsNotNone(sync_fn)
        self.assertIn("el.value = ''", sync_fn.group(1))
        self.assertIn("CONFIG[k + '_set']", sync_fn.group(1))

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行前端脚本校验")
    def test_h8_docker_upload_and_url_icons_route_to_docker_source(self):
        fn_match = re.search(r"const dockerIconUrl = ([\s\S]*?\n\};)", self.script)
        self.assertIsNotNone(fn_match)
        js = (
            f"const dockerIconUrl = {fn_match.group(1)}\n"
            "console.log(JSON.stringify(["
            "dockerIconUrl('upload','my.png','emby-latest','123'),"
            "dockerIconUrl('url','https://x/a.png','nginx','456'),"
            "dockerIconUrl('hd','emby')"
            "]));"
        )
        urls = self._run_node(js)
        self.assertIn("/api/docker-icon?source=docker&name=emby-latest&v=123", urls)
        self.assertIn("/api/docker-icon?source=docker&name=nginx&v=456", urls)
        self.assertIn("/api/docker-icon?source=hd&name=emby", urls)

    def test_h9_save_config_checks_res_ok_and_scopes_reapply(self):
        self.assertIn("CONFIG_PATCH_DEPS", self.script)
        save_block = self.script[
            self.script.find("$('#save-config').onclick") : self.script.find("$('#rollback-all').onclick")
        ]
        self.assertIn("affectedIds.has(p.meta.id)", save_block)
        self.assertIn("if (!res.ok)", save_block)
        self.assertIn("failures.push", save_block)
        self.assertNotIn("compose-icons", save_block)

    def test_h10_async_patch_actions_have_catch_blocks(self):
        for act in ("dry-run", "diagnose", "poll-force", "libcover-restore"):
            pos = self.script.find(f"act === '{act}'")
            self.assertGreater(pos, -1, f"missing handler for {act}")
            snippet = self.script[pos : pos + 1400]
            self.assertIn("catch (err)", snippet, f"{act} missing catch handler")

    def test_p1_icon_page_ux_and_guardrails(self):
        # 能力驱动分组仍保留对后端 support_level 的兼容支持，三项图标均设 needsEnabled 且方案 A 升级后取消实验性降级
        self.assertIn("const isExperimentalPatch", self.script)
        self.assertIn("p.status?.details?.support_level", self.script)
        feature_ui_src = self.script[self.script.find("const FEATURE_UI = {") :]
        for pid in ("docker-icon-manager", "fnos-app-icons", "compose-icons"):
            block_start = feature_ui_src.find(f"'{pid}':")
            block = feature_ui_src[block_start : block_start + 1200]
            self.assertIn("needsEnabled: true", block, f"{pid} missing needsEnabled")
        for pid in ("fnos-app-icons", "compose-icons"):
            block_start = feature_ui_src.find(f"'{pid}':")
            block_end = feature_ui_src.find("\n    '", block_start + 1)
            block = feature_ui_src[block_start:block_end]
            self.assertNotIn("confirmToggle:", block, f"{pid} should not require experimental confirmToggle")
            self.assertNotIn("experimental: true", block, f"{pid} should be promoted out of experimental")
            self.assertIn("只读挂载", block, f"{pid} note should mention mount --bind")

        # 折叠行内不再直接渲染大块 .feature-callout 警告，改为收进 featureDetail
        row_fn = re.search(r"function featureRow\(p\) \{([\s\S]*?)\n\}", self.script)
        detail_fn = re.search(r"function featureDetail\(p, ui, usable\) \{([\s\S]*?)\n\}", self.script)
        self.assertNotIn("feature-callout", row_fn.group(1))
        self.assertIn("feature-callout", detail_fn.group(1))

        # 修正 L4015 错乱文案，并接入 /restore 与 /reapply
        self.assertNotIn("请保持上一个功能处于", self.script)
        self.assertIn("/restore", self.script)
        self.assertIn("${APPICON_PATCH}/reapply", self.script)
        self.assertIn("${COMPOSE_PATCH}/restore", self.script)
        self.assertIn("${DOCKER_PATCH}/restore", self.script)

        # 不再使用 Date.now() 破坏缩略图缓存
        self.assertNotIn("Date.now()", self.script)

    def test_scheme_a_icon_promotion_and_container_tabs(self):
        # 1) docker-icon-manager 保持标题「镜像与容器图标」，主按钮文案极简为「管理图标」
        feature_ui_src = self.script[self.script.find("const FEATURE_UI = {") :]
        docker_start = feature_ui_src.find("'docker-icon-manager':")
        docker_end = feature_ui_src.find("\n  'fnos-app-icons':", docker_start + 1)
        docker_block = feature_ui_src[docker_start:docker_end]
        self.assertIn("title: '镜像与容器图标'", docker_block)
        self.assertIn("label: '管理图标'", docker_block)
        self.assertIn("container_customized_count", self.script)

        # 2) fnos-app-icons / compose-icons 不再有旧实验性警告与常驻说明横条
        self.assertNotIn("10 秒内还原", self.script)
        self.assertNotIn("确认继续开启实验性功能", self.script)
        self.assertNotIn("采用只读挂载替换内置系统应用图标", self.script)

        # 3) 图标页直接升级为嵌入式极简留白双栏工作台（镜像 | 容器 | Compose | 系统应用 + 来源切换 + 状态筛选 + 多选批量）
        for needle in (
            'id="tab-icons"',
            "view-icons",
            "data-wb-tab=",
            "data-wb-src=",
            "wb-filter-pop",
            "wb-batch-float",
            "wb-settings-btn",
            "wb-toggle-dangling",
            "wb-lib-url",
            "wb-lib-url-apply",
        ):
            self.assertIn(needle, self.html, f"missing embedded icon workbench markup: {needle}")
        for needle in (
            "async function openIconWorkbench",
            "function renderIconsPage",
            "openSettingsDrawer",
            "['images', 'containers', 'compose', 'apps']",
            "/containers",
            "/container-assign",
            "/container-upload",
            "/container-from-url",
            "/container-restore",
            "/recommend",
            "/used-icons",
            "reuse_source",
            "data-check-key=",
            "/from-url",
            "mounted ?? res.injected",
            "恢复挂载",
            "dockerIconUrl('container'",
            "image-fallback",
            "inherited_slug",
        ):
            self.assertIn(needle, self.script, f"missing unified icon workbench contract: {needle}")

        # 4) 无原生 slug 的兜底镜像通过 upload/url/docker/reuse 设置图标时缩略图走 image-fallback + ic.stem
        thumb_fn = re.search(r"const imageIconThumb = [\s\S]*?const itemThumbUrl = [\s\S]*?\n  \};", self.script)
        self.assertIsNotNone(thumb_fn, "missing imageIconThumb / itemThumbUrl helper")
        thumb_src = thumb_fn.group(0)
        self.assertIn("ic.fallback", thumb_src)
        self.assertIn("it.fallback", thumb_src)
        self.assertIn("useFallback ? 'image-fallback'", thumb_src)
        self.assertIn("ic.stem || slug || ic.name", thumb_src)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行前端脚本校验")
    def test_p1_highlight_log_does_not_color_plain_numbers(self):
        fn_match = re.search(r"function highlightLog\(text\) \{([\s\S]*?)\n\}", self.script)
        self.assertIsNotNone(fn_match)
        js = (
            "const esc = (s) => String(s ?? '').replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));"
            f"function highlightLog(text) {{{fn_match.group(1)}}}"
            "console.log(JSON.stringify(["
            "highlightLog(esc('已检查 200 个条目')),"
            "highlightLog(esc('127.0.0.1 \"GET / HTTP/1.1\" 200 -')),"
            "highlightLog(esc('127.0.0.1 \"POST /api/x HTTP/1.1\" 500 -'))"
            "]));"
        )
        out = self._run_node(js)
        self.assertNotIn('<b class="log-hl ok">200</b> 个条目', out)
        self.assertIn('&quot; <b class=\\"log-hl ok\\">200</b>', out)
        self.assertIn('&quot; <b class=\\"log-hl err\\">500</b>', out)

    def test_p1_accessibility_and_responsive_fixes(self):
        # 浅色模式对比度调整、未定义 CSS 变量清理、窄屏不隐藏主操作按钮、表格横向滚动
        self.assertIn("--fg3: #64687a;", self.html)
        self.assertNotIn("var(--text)", self.html)
        self.assertNotIn("var(--primary", self.html)
        self.assertNotIn(".feature-head .btn { display: none; }", self.html)
        self.assertRegex(self.html, r'<div class="[^"]*\btable-wrap\b[^"]*">')
        self.assertIn("setupDrawerModal", self.script)
        self.assertIn("visibilitychange", self.script)
        self.assertIn("document.hidden", self.script)

    def test_p1_dialogs_and_overview_guards(self):
        # 海报异常扫描期间禁用 select
        exc_fn = self.script[self.script.find("function showPosterExceptions()") : self.script.find("function showLyricsImportCandidates()")]
        self.assertIn("library.disabled = reason.disabled = prev.disabled = next.disabled = refresh.disabled = true", exc_fn)
        # 歌词待导入累积渲染与完成态按钮文案
        lyr_fn = self.script[self.script.find("function showLyricsImportCandidates()") : self.script.find("function showVideoNfo()")]
        self.assertIn("allEntries.push", lyr_fn)
        self.assertIn("已全部检查", lyr_fn)
        # 备份预演支持 force 选项
        bp_fn = self.script[self.script.find("function showBackupPreview(id)") : self.script.find("const POSTER_EXCEPTION_LABELS")]
        self.assertIn("data-force", bp_fn)
        self.assertIn("force: forceInput.checked", bp_fn)
        # 总览未配置 Emby 时不误报离线
        ov_fn = self.script[self.script.find("function renderOverview()") : self.script.find("const VALID_TABS")]
        self.assertIn("CONFIG.emby_token_set", ov_fn)


if __name__ == "__main__":
    unittest.main(verbosity=2)
