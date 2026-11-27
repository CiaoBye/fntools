"""前端模块化静态资源测试加载助手。

index.html 拆分为 HTML 骨架 + assets/*.css + assets/*.js 后，
测试通过本模块按声明顺序读取 HTML 与关联资源，既能校验单文件语法与顺序，
又能对完整前端契约做回归断言。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI_DIR = ROOT / "app" / "ui"
HTML_PATH = UI_DIR / "index.html"

_CSS_LINK_RE = re.compile(r'<link\s+rel="stylesheet"\s+href="/([^"?]+)(?:\?[^"]*)?"\s*/?>')
_JS_SCRIPT_RE = re.compile(r'<script\b[^>]*\bsrc="/([^"?]+)(?:\?[^"]*)?"[^>]*></script>')


def load_ui_html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def list_ui_css_paths() -> list[Path]:
    html = load_ui_html()
    return [UI_DIR / rel for rel in _CSS_LINK_RE.findall(html)]


def list_ui_script_paths() -> list[Path]:
    html = load_ui_html()
    return [UI_DIR / rel for rel in _JS_SCRIPT_RE.findall(html)]


def load_ui_css() -> str:
    html = load_ui_html()
    inline = "\n".join(re.findall(r"<style>([\s\S]*?)</style>", html))
    linked = "\n".join(p.read_text(encoding="utf-8") for p in list_ui_css_paths())
    return inline + "\n" + linked


def load_ui_scripts() -> list[tuple[str, str]]:
    return [(p.relative_to(UI_DIR).as_posix(), p.read_text(encoding="utf-8"))
            for p in list_ui_script_paths()]


def load_ui_script_bundle() -> str:
    return "\n\n".join(code for _, code in load_ui_scripts())


def load_ui_bundle() -> str:
    return "\n".join([load_ui_html(), load_ui_css(), load_ui_script_bundle()])
