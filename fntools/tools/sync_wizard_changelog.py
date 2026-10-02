#!/usr/bin/env python3
"""把 CHANGELOG 同步到安装/升级向导的更新说明。

背景：版本说明散落在四处（CHANGELOG、manifest changelog、wizard/install、
wizard/upgrade），每次发版靠手工同步，漏掉其中一处就会出现
「装完新版本，安装页面还在讲三个版本前的功能」——实际漏过。

这里把 CHANGELOG.md 作为唯一事实来源，自动生成两个向导文件里的
「更新说明」文本，把缺失的版本补进 manifest 的 changelog（应用中心展示），
并校验 manifest 与服务端版本常量一致；在 deploy 流程里自动执行。

用法：
    python3 tools/sync_wizard_changelog.py            # 写入（默认最近 3 个版本）
    python3 tools/sync_wizard_changelog.py --check     # 只校验是否已同步（CI/部署门禁）
    python3 tools/sync_wizard_changelog.py -n 4        # 指定保留版本数
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _find_changelog() -> Path:
    """定位 CHANGELOG.md。

    本地仓库里它在项目根（`fntools/` 的上一层），而 deploy 同步到 NAS 的
    构建目录是 `fntools/` 的内容 —— 两种布局都要能找到，否则远程测试会因
    「找不到 CHANGELOG」整批失败。
    """
    for candidate in (ROOT / "CHANGELOG.md", ROOT.parent / "CHANGELOG.md"):
        if candidate.is_file():
            return candidate
    return ROOT / "CHANGELOG.md"


CHANGELOG = _find_changelog()
WIZARD_DIR = ROOT / "wizard"
MANIFEST = ROOT / "manifest"
ENV_PY = ROOT / "app" / "server" / "core" / "env.py"
MANIFEST_CHANGELOG_RE = re.compile(r"^(changelog\s*=\s*`)(.*?)(`)\s*$", re.M | re.S)
MANIFEST_ENTRY_RE = re.compile(r"v(\d+\.\d+\.\d+)<br>")
MANIFEST_MAX_VERSIONS = 20

#: 向导里承载「更新说明」的位置：文件 → (步骤标题, 条目下标)
TARGETS = {
    "install": ("本版功能与更新", 0),
    "upgrade": ("升级说明", 0),
}

VERSION_RE = re.compile(r"^##\s*\[(\d+\.\d+\.\d+)\]\s*[—\-–]?\s*(.*)$")
MAX_CHARS = 3500        # 飞牛向导弹窗的可读上限，超出会截断并提示


def parse_changelog(limit: int) -> list[tuple[str, list[str]]]:
    """返回 [(版本号, [条目文本, ...]), ...]，按文件中出现的顺序。"""
    if not CHANGELOG.is_file():
        raise SystemExit(f"✗ 找不到 CHANGELOG：{CHANGELOG}")

    versions: list[tuple[str, list[str]]] = []
    current: tuple[str, list[str]] | None = None
    for raw in CHANGELOG.read_text(encoding="utf-8").splitlines():
        match = VERSION_RE.match(raw.strip())
        if match:
            if current:
                versions.append(current)
            current = (match.group(1), [])
            if len(versions) >= limit:
                break
            continue
        if current is None:
            continue
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # 只取一、二级条目：三级及其以上是细节展开，弹窗里读起来太碎
        leading = len(raw) - len(raw.lstrip())
        if leading >= 4:
            continue
        if line.startswith(("- ", "* ")):
            current[1].append(line[2:].strip())

    if current and (not versions or versions[-1][0] != current[0]):
        versions.append(current)
    return versions[:limit]


def strip_markdown(text: str) -> str:
    """去掉 Markdown 装饰，保留可读中文。"""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return text.strip()


def build_help_text(versions: list[tuple[str, list[str]]]) -> str:
    blocks = []
    for version, items in versions:
        lines = [f"<b>v{version}</b>"]
        for item in items:
            text = strip_markdown(item)
            if not text:
                continue
            # 条目本身可能以「标题：」开头，保留原文，仅统一前缀符号
            lines.append(f"• {text}")
        blocks.append("<br>".join(lines))

    body = "<br><br>".join(blocks)
    tail = "本次升级保留已有配置、备份记录和补丁启用状态。"
    if len(body) + len(tail) + 4 > MAX_CHARS:
        body = body[: MAX_CHARS - len(tail) - 8].rstrip("；;，,、") + "…"
    return f"{body}<br><br>{tail}"


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in version.split("."))


def manifest_entry(version: str, items: list[str]) -> str:
    lines = [f"v{version}"]
    lines += [f"• {strip_markdown(item).replace('`', '')}" for item in items
              if strip_markdown(item)]
    return "<br>".join(lines) + "<br><br>"


def sync_manifest(check_only: bool, newest: str) -> list[str]:
    """返回问题列表；写模式下把 CHANGELOG 中更新的版本补进 manifest changelog。"""
    problems: list[str] = []
    if not MANIFEST.is_file():
        return ["manifest：文件不存在"]
    text = MANIFEST.read_text(encoding="utf-8")
    version = re.search(r"^version\s*=\s*(\S+)", text, re.M)
    if not version or version.group(1) != newest:
        problems.append(f"manifest：version={version.group(1) if version else '?'}，"
                        f"应为 CHANGELOG 最新版本 {newest}")
    if ENV_PY.is_file():
        app_version = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', ENV_PY.read_text(encoding="utf-8"), re.M)
        if not app_version or app_version.group(1) != newest:
            problems.append(f"core/env.py：APP_VERSION={app_version.group(1) if app_version else '?'}，"
                            f"应为 {newest}（不一致会让自愈线程反复重启）")

    match = MANIFEST_CHANGELOG_RE.search(text)
    if not match:
        return problems + ["manifest：找不到 changelog 字段"]
    body = match.group(2)
    present = MANIFEST_ENTRY_RE.findall(body)
    top = present[0] if present else "0.0.0"
    missing = [(v, items) for v, items in parse_changelog(50)
               if _version_key(v) > _version_key(top)]
    if not missing:
        return problems
    if check_only:
        return problems + [f"manifest：changelog 缺少 {', '.join('v' + v for v, _ in missing)}"]

    body = "".join(manifest_entry(v, items) for v, items in missing) + body
    starts = [m.start() for m in MANIFEST_ENTRY_RE.finditer(body)]
    if len(starts) > MANIFEST_MAX_VERSIONS:
        body = body[:starts[MANIFEST_MAX_VERSIONS]]
    text = text[:match.start(2)] + body + text[match.end(2):]
    MANIFEST.write_text(text, encoding="utf-8")
    print(f"✓ 已补充 manifest changelog：{', '.join('v' + v for v, _ in missing)}")
    return problems


def sync(check_only: bool, limit: int) -> int:
    versions = parse_changelog(limit)
    if not versions:
        raise SystemExit("✗ CHANGELOG 中未解析到任何版本条目")
    help_text = build_help_text(versions)
    newest = versions[0][0]

    problems: list[str] = []
    changed: list[str] = []

    for name, (step_title, index) in TARGETS.items():
        path = WIZARD_DIR / name
        if not path.is_file():
            problems.append(f"{name}：文件不存在")
            continue
        data = json.loads(path.read_text(encoding="utf-8"))

        step = next((s for s in data if s.get("stepTitle") == step_title), None)
        if step is None or len(step.get("items", [])) <= index:
            problems.append(f"{name}：找不到步骤「{step_title}」的第 {index} 个条目")
            continue

        item = step["items"][index]
        if item.get("helpText") == help_text:
            continue
        if check_only:
            problems.append(f"{name}：更新说明与 CHANGELOG 不一致（最新版本 v{newest}）")
            continue

        item["helpText"] = help_text
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=4) + "\n", encoding="utf-8"
        )
        changed.append(name)

    problems += sync_manifest(check_only, newest)

    if check_only:
        if problems:
            print("✗ 向导更新说明未与 CHANGELOG 同步：")
            for p in problems:
                print(f"  · {p}")
            print("  修复：python3 tools/sync_wizard_changelog.py")
            return 1
        print(f"✓ 向导更新说明已同步（最新 v{newest}）")
        return 0

    if problems:
        for p in problems:
            print(f"! {p}")
        return 1
    if changed:
        print(f"✓ 已同步向导更新说明：{', '.join(changed)}（最新 v{newest}）")
    else:
        print(f"✓ 向导更新说明已是最新（v{newest}）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="同步 CHANGELOG 到安装/升级向导")
    parser.add_argument("--check", action="store_true", help="只校验，不写入")
    parser.add_argument("-n", "--versions", type=int, default=3, help="保留最近几个版本（默认 3）")
    args = parser.parse_args()
    return sync(check_only=args.check, limit=args.versions)


if __name__ == "__main__":
    sys.exit(main())
