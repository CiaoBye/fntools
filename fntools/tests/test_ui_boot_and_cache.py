#!/usr/bin/env python3
"""前端脚本契约 + Web 面板启动兜底 + 静态缓存策略测试套件。

覆盖两类改动：
1. `app/ui/music_enhancer.js`（v1.3.0）：歌手详情页换封面按钮改为 icon-only，
   且仅在歌手详情页路由注入 —— 这两点是「专辑页误注入」「按钮样式错乱」的修复。
2. `app/ui/index.html` + `app/server/server.py`：服务未就绪时的可见启动态与自动重试，
   以及静态资源 no-cache + ETag（API 必须继续 no-store）。

这些断言是文本/HTTP 级契约检查：不做 JS 语义求值，
但能锁死「有人改回去」或「升级后旧脚本被复用」这两类回归。
"""

import re
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "server"))
sys.path.insert(0, str(ROOT / "app" / "server" / "patches"))

UI_DIR = ROOT / "app" / "ui"
SCRIPT_PATH = UI_DIR / "music_enhancer.js"
HTML_PATH = UI_DIR / "index.html"


class TestMusicEnhancerScript(unittest.TestCase):
    """注入脚本 `music_enhancer.js` 的静态契约。"""

    @classmethod
    def setUpClass(cls):
        cls.script = SCRIPT_PATH.read_text(encoding="utf-8")
        cls.html = HTML_PATH.read_text(encoding="utf-8")

    def test_script_exists_and_is_non_trivial(self):
        self.assertTrue(SCRIPT_PATH.is_file())
        self.assertGreater(len(self.script), 20000, "注入脚本内容异常偏小，可能被截断")

    def test_version_is_declared_and_matches_log_banner(self):
        """@version 必须存在，且与激活横幅一致（避免升级后日志仍报旧版本）。"""
        match = re.search(r"^// @version\s+([\d.]+)", self.script, re.MULTILINE)
        self.assertIsNotNone(match, "缺少 @version 声明")
        version = match.group(1)
        self.assertGreaterEqual(
            tuple(int(x) for x in version.split(".")), (1, 3, 0),
            "icon-only 按钮与路由闸门属 v1.3.0 能力，@version 不应低于该版本",
        )
        self.assertIn(f"脚本已激活 (v{version})", self.script,
                      "激活横幅的版本号与 @version 不一致")

    def test_artist_detail_route_gate(self):
        """必须存在歌手详情页路由闸门：/artists + artistId 查询参数。"""
        self.assertIn("isArtistDetail", self.script)
        self.assertRegex(
            self.script, r"location\.pathname\s*===?\s*'/artists'",
            "缺少 /artists 路径判断",
        )
        self.assertRegex(
            self.script, r"pathname\.endsWith\('/artists'\)",
            "缺少 /artists 结尾路径判断（兼容子路径部署）",
        )
        self.assertRegex(
            self.script, r"URLSearchParams\(location\.search\)\.has\('artistId'\)",
            "缺少 artistId 查询参数判断 —— 这会导致专辑页（同样有「播放全部」）被误注入",
        )

    def test_play_all_lookup_is_guarded_by_route_gate(self):
        """「播放全部」检索必须包在路由闸门内，不能无条件执行。"""
        gate = self.script.find("isArtistDetail")
        self.assertGreater(gate, -1)
        guarded = self.script.find("if (isArtistDetail)", gate)
        self.assertGreater(guarded, -1, "isArtistDetail 未被用作注入条件")
        play_all = self.script.find("播放全部", guarded)
        self.assertGreater(play_all, -1, "路由闸门之后未见「播放全部」检索")

    def test_detail_button_is_icon_only(self):
        """详情页按钮必须是 icon-only 圆形按钮，且尺寸/底色/配色对齐官方图标。

        官方值取自真实页面 computed style（Playwright 实测）：
        44×44、border-radius 44px、background rgba(255,255,255,.08) 常驻圆底、
        color #fff。此前做成「透明底 + 75% 白、悬停才出底色」，
        与并排的官方排序/筛选按钮相比明显"飘"在外面，用户反馈为"不融合"。
        """
        self.assertIn("fn-enh-detail-icon-btn", self.script)
        self.assertNotIn(
            "fn-enh-detail-btn'", self.script,
            "仍在使用旧胶囊按钮类，样式会与官方图标按钮不一致",
        )
        # icon-only 规格：正方形 + 圆形 + 无内边距
        icon_rule = re.search(
            r"\.fn-enh-detail-icon-btn\s*\{(.*?)\}", self.script, re.DOTALL
        )
        self.assertIsNotNone(icon_rule, "缺少 .fn-enh-detail-icon-btn 样式定义")
        rule = icon_rule.group(1)
        self.assertRegex(rule, r"width:\s*44px")
        self.assertRegex(rule, r"height:\s*44px")
        self.assertRegex(rule, r"border-radius:\s*44px")
        self.assertRegex(rule, r"padding:\s*0")
        self.assertRegex(rule, r"background:\s*rgba\(255,\s*255,\s*255,\s*0\.08\)",
                         "缺少与官方一致的常驻圆底")
        self.assertRegex(rule, r"color:\s*#ffffff", "图标颜色未对齐官方的纯白")

    def test_detail_button_has_no_visible_text_label(self):
        """按钮不应再渲染「更换歌手封面」文字，只保留 tooltip / aria-label。"""
        self.assertNotIn("<span>更换歌手封面</span>", self.script,
                         "按钮仍带可见文字，会破坏行内图标栏布局")
        self.assertRegex(
            self.script, r"setAttribute\('title',\s*'更换歌手封面'\)",
            "缺少 title tooltip",
        )
        self.assertRegex(
            self.script, r"setAttribute\('aria-label',\s*'更换歌手封面'\)",
            "缺少 aria-label，icon-only 按钮将无可访问名称",
        )

    def test_artist_manage_palette_button_is_removed(self):
        """移除调色盘管理入口，并清理旧脚本遗留的 DOM 节点。"""
        self.assertEqual(self.script.count("fn-mm-artists-icon-btn"), 1)
        self.assertIn("if (staleManageBtn) staleManageBtn.remove();", self.script)
        self.assertNotIn("fn-artist-manage-icon-btn", self.script)


class TestPanelBootGuard(unittest.TestCase):
    """Web 面板（index.html + assets/*）的启动兜底契约。"""

    @classmethod
    def setUpClass(cls):
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _ui_loader as ui_loader
        cls.raw_html = ui_loader.load_ui_html()
        cls.html = ui_loader.load_ui_bundle()

    def test_boot_mask_markup_exists(self):
        self.assertIn('id="boot-mask"', self.raw_html, "缺少启动遮罩：服务未就绪时会退回白屏")
        self.assertIn('id="boot-retry"', self.raw_html, "缺少手动重试按钮")

    def test_boot_mask_is_visible_before_script_runs(self):
        """遮罩必须是静态标记（而非 JS 生成），否则脚本失败时仍然是白屏。"""
        mask_pos = self.raw_html.find('id="boot-mask"')
        script_pos = self.raw_html.find("<script")
        self.assertGreater(mask_pos, -1)
        self.assertGreater(script_pos, -1)
        self.assertLess(mask_pos, script_pos, "遮罩出现在脚本之后，无法兜住脚本失败")
        self.assertIn("boot-spin", self.raw_html, "缺少加载动画")

    def test_api_helper_throws_on_http_error(self):
        """api() 必须在非 2xx 时抛错，否则初始化会静默中止（历史白屏的直接成因）。"""
        self.assertRegex(self.html, r"if\s*\(!res\.ok\)", "api() 未检查 res.ok")
        self.assertRegex(self.html, r"err\.status\s*=\s*res\.status")
        self.assertRegex(self.html, r"throw\s+err")

    def test_boot_wraps_init_in_try_catch(self):
        self.assertIn("async function boot()", self.html)
        boot_body = self.html[self.html.find("async function boot()"):]
        self.assertRegex(boot_body, r"try\s*\{", "init 缺少 try 保护")
        self.assertRegex(boot_body, r"catch\s*\(err\)", "init 缺少 catch 兜底")
        self.assertRegex(boot_body, r"loadPatches\(", "启动流程未加载补丁列表")
        self.assertIn("loadEnv()", boot_body, "启动流程未加载环境信息")

    def test_auto_retry_is_bounded_and_triggered(self):
        self.assertIn("BOOT_MAX_ATTEMPTS", self.html)
        self.assertRegex(
            self.html, r"bootTimer\s*=\s*setTimeout\(boot,",
            "缺少自动重试定时器",
        )
        self.assertRegex(
            self.html, r"if\s*\(retrying\)\s*bootTimer\s*=\s*setTimeout",
            "重试次数耗尽后仍在重试，会无限打服务",
        )

    def test_boot_is_actually_invoked(self):
        """定义 boot() 却不调用，遮罩会永久挡住界面。"""
        # 注意：assertRegex 的第三个位置参数是 msg 而非 flags，
        # 直接用 re.search 传 MULTILINE，避免标志被当作失败消息。
        self.assertIsNotNone(
            re.search(r"^\s*boot\(\);\s*$", self.html, re.MULTILINE),
            "脚本末尾未调用 boot()，启动遮罩将无法被收起",
        )

    def test_mask_is_dismissed_on_success(self):
        self.assertIn("hideBootMask()", self.html)
        self.assertIn("is-hidden", self.html)

    def test_confirm_dialog_replaces_native_confirm(self):
        """面板内不应再用原生 confirm：样式割裂，且打开时背景不做处理。"""
        self.assertIn("function askConfirm", self.html, "缺少应用内确认弹窗")
        # 先剥掉注释再检查：注释里也会出现 confirm() 字样，直接正则匹配会误报
        # （实测被自己的中文注释绊到过）。只关心真正的调用。
        import re as _re
        code = _re.sub(r"/\*[\s\S]*?\*/", "", self.html)     # 块注释
        code = _re.sub(r"(?m)^\s*//.*$", "", code)              # 整行行注释
        calls = _re.findall(r"(?<![\w$.])confirm\s*\(", code)
        self.assertEqual(calls, [], f"仍有原生 confirm 调用：{len(calls)} 处")
        self.assertIn("backdrop-filter", self.html, "确认弹窗缺少背景模糊降噪")
        for cls in ("confirm-mask", "confirm-panel", "cf-desc", "cf-actions"):
            with self.subTest(cls=cls):
                self.assertIn(cls, self.html, f"弹窗结构缺少 {cls}")

    def test_log_view_is_structured_not_plain_text(self):
        """日志必须结构化渲染：级别色码 + 可筛选，否则一屏同色小字看不出重点。"""
        self.assertIn("function renderLogs", self.html, "缺少日志渲染函数")
        self.assertIn("function highlightLog", self.html, "缺少日志关键词高亮")
        for cls in ("log-row", "log-time", "log-lv", "log-msg", "log-chip"):
            with self.subTest(cls=cls):
                self.assertIn(cls, self.html, f"日志视图缺少 {cls}")
        # 级别筛选交互
        self.assertIn("dataset.filter", self.html, "日志级别筛选未生效")
        # 不应再直接以纯文本填充
        self.assertNotIn("$('#log-view').textContent", self.html,
                         "日志仍在用纯文本填充，结构化渲染未启用")

    def test_heartbeat_requests_not_logged(self):
        """面板心跳（health 等）成功时不应写日志，否则有效信息被淹没。"""
        server_src = (ROOT / "app" / "server" / "server.py").read_text(encoding="utf-8")
        self.assertIn("QUIET_PATHS", server_src, "未过滤高频轮询日志")
        for path in ("/api/health", "/api/logs", "/api/env", "/api/version"):
            with self.subTest(path=path):
                self.assertIn(path, server_src)

    def test_env_moved_out_of_main_nav(self):
        """运行环境是排障信息，不该出现在面板里 —— 明细交给 `fntools doctor`。

        演进：0.3.25 把它从主导航降级为首页折叠区；0.3.27 按用户反馈彻底移除，
        面板只取 `/api/env` 的版本号渲染左上角徽标，且不再显示运行身份（root）。
        """
        self.assertNotIn('data-tab="env"', self.html, "导航里仍有「环境」入口")
        self.assertNotIn('id="tab-env"', self.html, "独立环境页仍存在")
        self.assertNotIn("env-fold", self.html, "环境折叠区仍占用首页版面")
        self.assertNotIn("env-view", self.html, "环境明细容器仍存在")
        self.assertIn("$('#ver').textContent = 'v' + env.app_version;", self.html,
                      "左上角未渲染版本号")
        self.assertNotIn("· root", self.html, "版本徽标仍附带运行身份")

    def test_feature_row_has_semantic_state(self):
        """每个功能栏输出状态语义：已开启 / 未开启 / 异常 / 环境不支持，异常与不支持有明确标注。"""
        self.assertIn('data-state="${state}"', self.html, "功能栏未输出状态语义")
        rule = re.search(r"function rowState\(p\) \{(.*?)\n\}", self.html, re.S)
        self.assertIsNotNone(rule, "缺少功能状态判定")
        for state in ("on", "off", "error", "unsupported"):
            with self.subTest(state=state):
                self.assertIn(f"'{state}'", rule.group(1))
        self.assertIn('.feature-row[data-state="on"]', self.html)
        self.assertIn('.feature-row[data-state="error"]', self.html)
        self.assertIn("需处理", self.html)
        self.assertIn("环境不支持", self.html)
        self.assertIn("if (patchInactive(p)) return 'error';", rule.group(1))
        self.assertIn("已开启但未生效", self.html)

    def test_version_drift_banner_and_restart(self):
        """装好新版本但服务仍是旧代码时，面板必须能提示并提供重启入口。

        否则表现为「应用中心显示新版本，面板还是旧版本号，必须停用再启用」。
        """
        self.assertIn("startVersionWatch", self.html, "缺少版本漂移监视")
        self.assertIn("/api/restart", self.html, "缺少一键重启入口")
        self.assertIn("version-banner", self.html, "缺少版本提示条")
        self.assertRegex(self.html, r"health\.restart_required",
                         "未读取服务端返回的 restart_required 状态")
        self.assertIsNotNone(
            re.search(r"^\s*startVersionWatch\(\);\s*$", self.html, re.MULTILINE),
            "监视函数未被调用，提示永远不会出现",
        )

    def test_version_banner_polls_periodically(self):
        """提示不能只查一次：服务自愈重启后状态会变化，需要轮询。"""
        self.assertRegex(self.html, r"setInterval\(poll,\s*\d+\)")


class TestStaticCachePolicy(unittest.TestCase):
    """静态资源与 API 的缓存策略必须是分开的。"""

    @classmethod
    def setUpClass(cls):
        import server as server_module
        cls.httpd = server_module.make_server(0)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _request(self, path, headers=None):
        request = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_index_html_is_revalidated_not_stored(self):
        status, headers, body = self._request("/")
        self.assertEqual(status, 200)
        cache = headers.get("Cache-Control", "")
        self.assertIn("no-cache", cache, "HTML 必须回源校验，否则升级后 iframe 停在旧页面")
        self.assertIn("ETag", headers, "缺少 ETag，无法用条件请求省流量")
        self.assertIn(b"boot-mask", body)
        self.assertNotIn(b"__ASSET_V__", body, "服务端应将 __ASSET_V__ 替换为真实静态资产指纹")

    def test_modular_ui_assets_are_served_with_cache_validation(self):
        for rel, expected_ct in (
            ("/assets/tokens.css", "text/css"),
            ("/assets/core.js", "javascript"),
            ("/assets/boot.js", "javascript"),
        ):
            with self.subTest(asset=rel):
                status, headers, body = self._request(rel)
                self.assertEqual(status, 200)
                self.assertIn(expected_ct, headers.get("Content-Type", ""))
                self.assertIn("no-cache", headers.get("Cache-Control", ""))
                self.assertIn("ETag", headers)
                self.assertGreater(len(body), 50)

    def test_conditional_request_returns_304_with_empty_body(self):
        _, headers, _ = self._request("/")
        etag = headers["ETag"]
        status, headers2, body = self._request("/", {"If-None-Match": etag})
        self.assertEqual(status, 304, "相同 ETag 应返回 304")
        self.assertEqual(body, b"", "304 不得携带响应体")
        self.assertEqual(headers2.get("ETag"), etag)

    def test_changed_content_invalidates_etag(self):
        """ETag 必须随文件内容变化，否则升级后浏览器永远拿不到新脚本。"""
        stats_a = SCRIPT_PATH.stat() if SCRIPT_PATH.exists() else None
        self.assertIsNotNone(stats_a)
        etag_a = f'"{int(stats_a.st_mtime)}-{stats_a.st_size}"'
        _, headers, _ = self._request("/music_enhancer.js")
        self.assertEqual(headers.get("ETag"), etag_a)

    def test_static_script_is_served_with_etag(self):
        status, headers, body = self._request("/music_enhancer.js")
        self.assertEqual(status, 200)
        self.assertIn("ETag", headers)
        self.assertIn("no-cache", headers.get("Cache-Control", ""))
        self.assertIn(b"@version", body)

    def test_versioned_asset_is_immutable_but_unversioned_is_revalidated(self):
        """带当前指纹的 /assets/*?v=… 永久缓存；指纹不符或缺失时必须回源校验。"""
        import server as server_module
        version = server_module._ui_asset_version()
        _, headers, _ = self._request(f"/assets/core.js?v={version}")
        self.assertIn("immutable", headers.get("Cache-Control", ""))
        for path in ("/assets/core.js", "/assets/core.js?v=stale"):
            with self.subTest(path=path):
                _, headers, _ = self._request(path)
                self.assertIn("no-cache", headers.get("Cache-Control", ""))
        _, headers, _ = self._request(f"/music_enhancer.js?v={version}")
        self.assertIn("no-cache", headers.get("Cache-Control", ""), "仅 /assets/ 下的资源可以永久缓存")

    def test_text_assets_are_gzipped_only_when_accepted(self):
        import gzip
        _, plain_headers, plain = self._request("/assets/views.js")
        self.assertNotIn("Content-Encoding", plain_headers)
        status, headers, body = self._request("/assets/views.js", {"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", headers.get("Vary", ""))
        self.assertEqual(gzip.decompress(body), plain)
        self.assertLess(len(body), len(plain) // 2)
        self.assertNotEqual(headers["ETag"], plain_headers["ETag"], "压缩与未压缩表示必须有不同 ETag")
        status, _, empty = self._request("/assets/views.js",
                                         {"Accept-Encoding": "gzip", "If-None-Match": headers["ETag"]})
        self.assertEqual((status, empty), (304, b""))

    def test_api_keeps_no_store(self):
        """API 状态必须实时：不能被缓存，否则开关状态显示过期。"""
        status, headers, _ = self._request("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")

    def test_api_sends_single_cache_control_header(self):
        """重复的 Cache-Control 头会让客户端取值不确定。"""
        request = urllib.request.Request(self.base + "/api/patches")
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc  # 鉴权后的 401 也必须只发送一个缓存头
        with response:
            raw = response.headers.get_all("Cache-Control") or []
        self.assertEqual(len(raw), 1, f"Cache-Control 头重复：{raw}")

    def test_static_sends_single_cache_control_header(self):
        request = urllib.request.Request(self.base + "/")
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.headers.get_all("Cache-Control") or []
        self.assertEqual(len(raw), 1, f"Cache-Control 头重复：{raw}")


class TestVersionDriftDetection(unittest.TestCase):
    """升级自愈：磁盘代码已换、进程仍跑旧代码时，服务必须能自己发现。

    判据用**代码内容指纹**而不是版本号 —— 版本号依赖「找到安装清单」，
    而清单位置不固定（实测 @appcenter/fntools 下没有 manifest），
    读不到就永不触发，现象却与「重启失败」完全一样。
    """

    def test_fingerprint_detects_code_change(self):
        """改动被监视的代码文件后，指纹必须变化。"""
        import importlib
        import shutil
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="fntools-fp-"))
        try:
            server_dir = tmp / "server"
            server_dir.mkdir(parents=True)
            shutil.copytree(ROOT / "app" / "server" / "core", server_dir / "core")
            shutil.copytree(ROOT / "app" / "server" / "patches", server_dir / "patches")
            (server_dir / "server.py").write_text("# original\n", encoding="utf-8")

            script = (
                "import sys\n"
                f"sys.path.insert(0, {str(server_dir)!r})\n"
                "from core import env\n"
                "print(env.code_fingerprint())\n"
            )
            import os
            import subprocess
            env_vars = dict(os.environ, TRIM_APPDEST=str(server_dir))

            def fingerprint() -> str:
                out = subprocess.run([sys.executable, "-c", script],
                                     capture_output=True, text=True, env=env_vars)
                return out.stdout.strip()

            before = fingerprint()
            self.assertTrue(before, "指纹不应为空（至少要能读到被监视文件）")

            # 模拟新版本：改动其中一个被监视文件
            (server_dir / "core" / "patch.py").write_text(
                (server_dir / "core" / "patch.py").read_text(encoding="utf-8") + "\n# v2\n",
                encoding="utf-8")
            after = fingerprint()
            self.assertNotEqual(before, after, "代码变了指纹却没变，自愈将无法触发")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fingerprint_stable_without_change(self):
        """代码未变时指纹必须稳定，否则会反复误触发重启。"""
        import os
        import shutil
        import subprocess
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="fntools-fp2-"))
        try:
            server_dir = tmp / "server"
            server_dir.mkdir(parents=True)
            shutil.copytree(ROOT / "app" / "server" / "core", server_dir / "core")
            (server_dir / "server.py").write_text("# x\n", encoding="utf-8")
            script = (
                "import sys\n"
                f"sys.path.insert(0, {str(server_dir)!r})\n"
                "from core import env\n"
                "print(env.code_fingerprint())\n"
            )
            env_vars = dict(os.environ, TRIM_APPDEST=str(server_dir))
            a = subprocess.run([sys.executable, "-c", script], capture_output=True,
                               text=True, env=env_vars).stdout.strip()
            b = subprocess.run([sys.executable, "-c", script], capture_output=True,
                               text=True, env=env_vars).stdout.strip()
            self.assertEqual(a, b, "代码未变时指纹必须一致")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_restart_prefers_cmd_main(self):
        """自愈优先调用 cmd/main restart；环境里应有该脚本可供定位。"""
        src = (ROOT / "app" / "server" / "core" / "env.py").read_text(encoding="utf-8")
        self.assertIn("def find_restart_script", src)
        server_src = (ROOT / "app" / "server" / "server.py").read_text(encoding="utf-8")
        self.assertIn("find_restart_script", server_src, "自愈未尝试调用 restart 脚本")
        self.assertIn("restart", server_src)
        # 降级也要发送 SIGTERM，继续走请求排空。
        self.assertIn("os.kill(os.getpid(), signal.SIGTERM)", server_src)
        self.assertNotIn("os._exit(", server_src)

    def test_restart_script_prefers_own_install_dir(self):
        """必须优先用「与本进程代码同目录」的 cmd/main。

        曾把写死的 /var/apps/<name>/cmd/main 放首位，导致在别的实例里自愈会去
        重启**生产环境**服务、自己毫无变化 —— 现象正是「检测到更新也重启了，
        但版本始终不更新」，极难排查。这里锁死优先级。
        """
        import os
        import shutil
        import subprocess
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="fntools-restart-"))
        try:
            app = tmp / "fntools"
            (app / "cmd").mkdir(parents=True)
            # 必须复制整个 server 目录：路径起点来自 __file__ 的真实位置，
            # 只复制 core/ 的话 __file__ 仍指向源码仓库，测不到目标逻辑。
            shutil.copytree(ROOT / "app" / "server", app / "server",
                            ignore=shutil.ignore_patterns("__pycache__"))
            own = app / "cmd" / "main"
            own.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
            own.chmod(0o755)

            script = (
                "import sys\n"
                f"sys.path.insert(0, {str(app / 'server')!r})\n"
                "from core import env\n"
                "print(env.find_restart_script())\n"
            )
            out = subprocess.run([sys.executable, "-c", script], capture_output=True,
                                 text=True, env=dict(os.environ, TRIM_APPDEST=str(app)))
            picked = out.stdout.strip()
            self.assertTrue(picked, f"未定位到 restart 脚本：{out.stderr[-300:]}")
            # 用 resolve() 比较：macOS 上 /var 是 /private/var 的软链，
            # 同一文件的字符串形式可能不同。
            self.assertEqual(Path(picked).resolve(), own.resolve(),
                             f"应优先用本实例的 cmd/main，实际选了 {picked}")
            self.assertNotIn("/var/apps", picked,
                             "选了写死的 /var/apps 路径，会去重启别的实例")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_watch_covers_core_files(self):
        """被监视的文件必须包含补丁与本文件，否则改了它们不会触发自愈。"""
        from core import env as core_env
        for name in ("server.py", "core/env.py", "core/fs.py", "patches/music_artist_enhancer.py"):
            with self.subTest(file=name):
                self.assertIn(name, core_env.CODE_WATCH_FILES, f"{name} 未被纳入代码指纹")


if __name__ == "__main__":
    unittest.main(verbosity=2)
