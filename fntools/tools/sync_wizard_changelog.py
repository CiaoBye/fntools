#!/usr/bin/env python3
"""以 CHANGELOG.md 为单源，自动同步安装/升级向导与 manifest changelog。"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = next((p for p in (ROOT / "CHANGELOG.md", ROOT.parent / "CHANGELOG.md") if p.is_file()), ROOT / "CHANGELOG.md")
WIZARD_DIR, MANIFEST, ENV_PY = ROOT / "wizard", ROOT / "manifest", ROOT / "app" / "server" / "core" / "env.py"
MANIFEST_CHANGELOG_RE = re.compile(r"^(changelog\s*=\s*`)(.*?)(`)\s*$", re.M | re.S)
MANIFEST_ENTRY_RE = re.compile(r"v(\d+\.\d+\.\d+)<br>")
MANIFEST_MAX_VERSIONS, MAX_CHARS = 20, 3500
TARGETS = {"install": ("本版功能与更新", 0), "upgrade": ("升级说明", 0)}
VERSION_RE = re.compile(r"^##\s*\[(\d+\.\d+\.\d+)\]\s*[—\-–]?\s*(.*)$")


def parse_changelog(limit: int) -> list[tuple[str, list[str]]]:
    if not CHANGELOG.is_file():
        raise SystemExit(f"✗ 找不到 CHANGELOG：{CHANGELOG}")
    versions: list[tuple[str, list[str]]] = []
    cur: tuple[str, list[str]] | None = None
    for raw in CHANGELOG.read_text(encoding="utf-8").splitlines():
        if m := VERSION_RE.match(raw.strip()):
            if cur: versions.append(cur)
            cur = (m.group(1), [])
            if len(versions) >= limit: break
            continue
        if cur is None or not (line := raw.strip()) or line.startswith("#") or (len(raw) - len(raw.lstrip())) >= 4:
            continue
        if line.startswith(("- ", "* ")):
            cur[1].append(line[2:].strip())
    if cur and (not versions or versions[-1][0] != cur[0]):
        versions.append(cur)
    return versions[:limit]


def strip_markdown(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text).strip()


def build_help_text(versions: list[tuple[str, list[str]]]) -> str:
    blocks = ["<br>".join([f"<b>v{v}</b>", *(f"• {t}" for it in items if (t := strip_markdown(it)))]) for v, items in versions]
    body, tail = "<br><br>".join(blocks), "本次升级保留已有配置、备份记录和补丁启用状态。"
    if len(body) + len(tail) + 4 > MAX_CHARS:
        body = body[:MAX_CHARS - len(tail) - 8].rstrip("；;，,、") + "…"
    return f"{body}<br><br>{tail}"


def _vkey(v: str) -> tuple[int, ...]: return tuple(int(x) for x in v.split("."))


def manifest_entry(v: str, items: list[str]) -> str:
    return "<br>".join([f"v{v}", *(f"• {t.replace('`', '')}" for it in items if (t := strip_markdown(it)))]) + "<br><br>"


def sync_manifest(check_only: bool, newest: str) -> list[str]:
    if not MANIFEST.is_file(): return ["manifest：文件不存在"]
    text, problems = MANIFEST.read_text(encoding="utf-8"), []
    if not (vm := re.search(r"^version\s*=\s*(\S+)", text, re.M)) or vm.group(1) != newest:
        problems.append(f"manifest：version={vm.group(1) if vm else '?'}，应为 CHANGELOG 最新版本 {newest}")
    if ENV_PY.is_file() and (not (am := re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', ENV_PY.read_text(encoding="utf-8"), re.M)) or am.group(1) != newest):
        problems.append(f"core/env.py：APP_VERSION={am.group(1) if am else '?'}，应为 {newest}")
    if not (m := MANIFEST_CHANGELOG_RE.search(text)):
        return problems + ["manifest：找不到 changelog 字段"]
    body = m.group(2)
    present = MANIFEST_ENTRY_RE.findall(body)
    top = present[0] if present else "0.0.0"
    missing = [(v, items) for v, items in parse_changelog(50) if _vkey(v) > _vkey(top)]
    if not missing: return problems
    if check_only: return problems + [f"manifest：changelog 缺少 {', '.join('v' + v for v, _ in missing)}"]
    body = "".join(manifest_entry(v, items) for v, items in missing) + body
    if len(starts := [x.start() for x in MANIFEST_ENTRY_RE.finditer(body)]) > MANIFEST_MAX_VERSIONS:
        body = body[:starts[MANIFEST_MAX_VERSIONS]]
    MANIFEST.write_text(text[:m.start(2)] + body + text[m.end(2):], encoding="utf-8")
    print(f"✓ 已补充 manifest changelog：{', '.join('v' + v for v, _ in missing)}")
    return problems


def sync(check_only: bool, limit: int) -> int:
    versions = parse_changelog(limit)
    if not versions: raise SystemExit("✗ CHANGELOG 中未解析到任何版本条目")
    help_text, newest, problems, changed = build_help_text(versions), versions[0][0], [], []
    for name, (title, idx) in TARGETS.items():
        path = WIZARD_DIR / name
        if not path.is_file(): problems.append(f"{name}：文件不存在"); continue
        data = json.loads(path.read_text(encoding="utf-8"))
        step = next((s for s in data if s.get("stepTitle") == title), None)
        if step is None or len(step.get("items", [])) <= idx:
            problems.append(f"{name}：找不到步骤「{title}」的第 {idx} 个条目"); continue
        if step["items"][idx].get("helpText") == help_text: continue
        if check_only: problems.append(f"{name}：更新说明与 CHANGELOG 不一致（最新版本 v{newest}）"); continue
        step["items"][idx]["helpText"] = help_text
        path.write_text(json.dumps(data, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
        changed.append(name)
    problems += sync_manifest(check_only, newest)
    if check_only:
        if problems:
            print("✗ 向导更新说明未与 CHANGELOG 同步：\n" + "\n".join(f"  · {p}" for p in problems) + "\n  修复：python3 tools/sync_wizard_changelog.py")
            return 1
        print(f"✓ 向导更新说明已同步（最新 v{newest}）"); return 0
    if problems:
        print("\n".join(f"! {p}" for p in problems)); return 1
    print(f"✓ 已同步向导更新说明：{', '.join(changed)}（最新 v{newest}）" if changed else f"✓ 向导更新说明已是最新（v{newest}）")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="同步 CHANGELOG 到安装/升级向导")
    p.add_argument("--check", action="store_true"); p.add_argument("-n", "--versions", type=int, default=3)
    a = p.parse_args()
    return sync(check_only=a.check, limit=a.versions)


if __name__ == "__main__":
    sys.exit(main())
