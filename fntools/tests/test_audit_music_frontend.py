"""审计回归（2026-10-25）：飞牛音乐注入脚本、加载器标签与面板歌手头像。

静态检查脚本结构；涉及地址推导的函数用 node 在模拟的 location 下实际执行
（未安装 node 时跳过这部分）。按钮挂载位置由 tests/verify_artist_btn_mount.cjs 在真实浏览器里验证。
"""
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "server"))

from patches.music_artist_enhancer import make_inject_tag  # noqa: E402

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import _ui_loader as _ui_loader  # noqa: E402

JS = (ROOT / "app" / "ui" / "music_enhancer.js").read_text(encoding="utf-8")
HTML = _ui_loader.load_ui_bundle()
NODE = shutil.which("node")


def _function_source(text: str, name: str) -> str:
    start = text.index(f"function {name}(")
    depth = 0
    for i in range(text.index("{", start), len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i + 1]
    raise AssertionError(f"未找到函数 {name}")


def _run_node(script: str) -> str:
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=20)
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return out.stdout.strip()


class InjectedScriptTests(unittest.TestCase):
    def test_api_base_follows_current_script_origin(self):
        self.assertIn("document.currentScript", JS)
        self.assertNotRegex(JS, r"const API_BASE = `\$\{location\.protocol\}//\$\{location\.hostname\}:\$\{FNTOOLS_PORT\}")

    @unittest.skipUnless(NODE, "需要 node")
    def test_api_origin_derivation_in_node(self):
        block = JS[JS.index("const FNTOOLS_PORT = 18080;"):JS.index("const API_BASE =")]
        block += "const API_BASE = `${API_ORIGIN}${API_PATH}`;"
        cases = [
            ("https://nas.example:18443/api/patch-custom/music-artist-enhancer/script.js?t=1",
             "https://nas.example:18443/api/patch-custom/music-artist-enhancer"),
            ("", "http://10.0.0.2:18080/api/patch-custom/music-artist-enhancer"),
            ("http://evil.example/other.js", "http://10.0.0.2:18080/api/patch-custom/music-artist-enhancer"),
        ]
        for src, expected in cases:
            with self.subTest(src=src):
                script = (
                    "const location={protocol:'http:',hostname:'10.0.0.2',href:'http://10.0.0.2:5666/music/'};"
                    f"const document={{currentScript:{json.dumps({'src': src}) if src else 'null'}}};"
                    + block + "console.log(API_BASE);")
                self.assertEqual(_run_node(script), expected)

    def test_switch_and_route_checked_before_page_scan(self):
        body = _function_source(JS, "mountWebButtons")
        gate = body.index("WEB_FEATURES.cover_button && onArtistsPath")
        first_scan = body.index("scanDetailMarks()")
        self.assertLess(gate, first_scan, "必须先判断开关和路由再扫描页面")
        # 不再对整页元素取 textContent 判断详情页
        self.assertNotIn("Array.from(document.querySelectorAll('div, span, p'))", body)
        self.assertNotIn("Array.from(document.querySelectorAll('button, div, span'))", body)

    def test_detail_detection_reads_direct_text_nodes(self):
        self.assertIn("createTreeWalker(document.body, NodeFilter.SHOW_TEXT)", JS)
        self.assertIn("node.nodeType === 3", _function_source(JS, "ownText"))

    def test_frame_guard_throttles_when_idle(self):
        body = _function_source(JS, "mountWebButtons")
        self.assertIn("_hotUntil", body)
        self.assertIn("_idleTick", body)

    def test_cross_origin_api_paths_are_known(self):
        # 主会话据此核对 CORS 白名单；新增跨源接口时须同步更新服务端放行列表
        paths = set(re.findall(r"\$\{API_BASE\}/([a-z-]+)", JS))
        self.assertEqual(paths, {
            "align-album-artists", "artists", "ingest-watermark", "missing-years",
            "refresh-missing-years", "revert-album-artists", "save-cover",
            "scan-import-local", "search-online", "settings", "status",
        })

    def test_busy_scan_is_retried(self):
        body = _function_source(JS, "repairEmptyYears")
        self.assertIn("scanData.busy", body)


class LoaderTagTests(unittest.TestCase):
    def test_http_page_loads_from_panel_port(self):
        tag = make_inject_tag(18080)
        self.assertIn("'http://'+location.hostname+':18080/api/patch-custom/music-artist-enhancer/script.js", tag)
        self.assertNotIn("location.protocol+'//'", tag)

    def test_https_page_without_panel_https_port_does_not_request_and_warns(self):
        tag = make_inject_tag(18080)
        self.assertNotIn("'https://'+location.hostname+':18080", tag)
        self.assertIn("console.warn", tag)
        self.assertIn("HTTPS", tag)

    def test_https_port_used_when_configured(self):
        tag = make_inject_tag(18080, 18443)
        self.assertIn("'https://'+location.hostname+':18443/api/patch-custom/music-artist-enhancer/script.js", tag)

    def test_load_failure_only_logs(self):
        self.assertIn("s.onerror=function(){console.warn(", make_inject_tag(18080))

    @unittest.skipUnless(NODE, "需要 node")
    def test_loader_behaviour_in_node(self):
        js = re.search(r"<script>(.*)</script>", make_inject_tag(18080, 0), re.S).group(1)
        harness = (
            "const appended=[];const warns=[];"
            "globalThis.console={warn:(m)=>warns.push(m),error:(m)=>warns.push(m)};"
            "globalThis.document={createElement:()=>({}),head:{appendChild:(s)=>appended.push(s)}};"
        )
        for proto, expect_load in (("http:", True), ("https:", False)):
            with self.subTest(proto=proto):
                script = (harness + f"globalThis.location={{protocol:'{proto}',hostname:'nas'}};"
                          + js + "console.log=undefined;process.stdout.write(JSON.stringify("
                          "{n:appended.length,src:appended[0]&&appended[0].src,w:warns.length}));")
                result = json.loads(_run_node(script))
                if expect_load:
                    self.assertEqual(result["n"], 1)
                    self.assertTrue(result["src"].startswith("http://nas:18080/api/patch-custom/"))
                    self.assertEqual(result["w"], 0)
                else:
                    self.assertEqual(result["n"], 0)
                    self.assertEqual(result["w"], 1)


class PanelTests(unittest.TestCase):
    def test_artist_avatar_uses_music_service_origin(self):
        self.assertNotIn('src="/music/api/v1/static/cover', HTML)
        self.assertGreaterEqual(HTML.count("musicArtistCoverUrl("), 3)

    @unittest.skipUnless(NODE, "需要 node")
    def test_music_web_origin_in_node(self):
        funcs = _function_source(HTML, "musicWebOrigin") + _function_source(HTML, "musicArtistCoverUrl")
        cases = [
            ("http:", "nas", "18080", None, "http://nas:5666/music/api/v1/static/cover?coverId=artist_ab"),
            ("https:", "nas", "18080", None, "https://nas:5667/music/api/v1/static/cover?coverId=artist_ab"),
            ("http:", "nas", "19000", {"panel_port": 19000, "http_port": 5666},
             "http://nas:5666/music/api/v1/static/cover?coverId=artist_ab"),
            # 面板被反代到其它端口：沿用当前地址
            ("https:", "nas.example", "", None,
             "https://nas.example/music/api/v1/static/cover?coverId=artist_ab"),
        ]
        for proto, host, port, web, expected in cases:
            with self.subTest(proto=proto, port=port):
                origin = f"{proto}//{host}" + (f":{port}" if port else "")
                script = (f"const location={{protocol:'{proto}',hostname:'{host}',port:'{port}',origin:'{origin}'}};"
                          f"let MUSIC_WEB={json.dumps(web)};" + funcs +
                          "console.log(musicArtistCoverUrl('ab'));")
                self.assertEqual(_run_node(script), expected)

    def test_app_icons_ops_require_enabled_patch(self):
        start = HTML.index("'fnos-app-icons': {\n    icon:")
        block = HTML[start:HTML.index("\n  },", start)]
        self.assertIn("needsEnabled: true", block)

    def test_auto_refresh_interval_setting_exposed(self):
        start = HTML.index("'music-auto-refresh': {")
        block = HTML[start:HTML.index("\n  },", start)]
        self.assertIn("music_auto_refresh_interval", block)
        self.assertNotIn("每 30 秒", block)


if __name__ == "__main__":
    unittest.main()
