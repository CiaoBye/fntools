#!/usr/bin/env python3
"""架构防回归守卫（Enforceable Architecture）。

通过 AST 与文件系统静态检查把已确立的架构规范转化为机器可执行约束：
  1. 分层单向依赖（core -> 无向上依赖；clients -> 不依赖 patches/server；patches -> 不依赖 server）
  2. 服务端模块零内部循环依赖（含顶层与函数内惰性导入）
  3. 唯一权威实现（禁止重复 _NoRedirect / _fsync_dir / _sha256 / _read_regular_nofollow /
     BackupManager.__new__ / SECRET_KEYS / CONFIG_WHITELIST / 私有符号越界引用 / 僵尸键 sync_images）
  4. 补丁内部包约定（patches/ 下子包均须以下划线开头，不污染自动发现注册表）
  5. 生命周期脚本共享 cmd/_common.sh 且全部通过 bash -n 语法检查
  6. 单文件行数棘轮（防止巨石模块回潮；新增模块默认不超过 650 行）
  7. 前端静态资产完整性、?v=__ASSET_V__ 版本占位、#boot-mask 防白屏与 JS 语法检查
  8. core.env.CODE_WATCH_FILES 全量覆盖 server/**/*.py
  9. tests/test_*.py 全部登记在 tools/deploy.sh
 10. 服务端零未授权第三方依赖（仅标准库 + requests）
 11. 全局锁序运行时强制（OPERATIONS -> music_write -> STATE）
 12. 外部注入脚本单文件自包含（零 import/export/require）与仓库文档链接有效
 13. 禁止在全局锁或同步锁临界区内执行外部图片下载（防慢外网阻塞锁）
 14. server_routes 禁止在已有 list_records() 时无参重复调用 active_backup_owners()
 15. 模块总行数棘轮（按 server / ui / cmd / tests 四大区域封顶，防止代码整体回涨）
 16. 禁止按版本号或审计批次新建测试文件（如 test_audit_* / test_v096_* / test_p0_p1_*）
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "app" / "server"
UI_DIR = ROOT / "app" / "ui"
ASSETS_DIR = UI_DIR / "assets"
CMD_DIR = ROOT / "cmd"
TESTS_DIR = ROOT / "tests"
DEPLOY_SH = ROOT / "tools" / "deploy.sh"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


# 单文件行数棘轮上限（新增或常规模块默认 <= 650 行；存量较大模块按精简后基线封顶，只许减不许增）
DEFAULT_SERVER_PY_LIMIT = 650
SERVER_PY_CEILINGS: dict[str, int] = {
    "patches/docker_icon_manager.py": 1150,
    "patches/emby_poster_sync.py": 1100,
    "patches/music_artist_enhancer.py": 920,
    "core/backup.py": 880,
    "clients/icon_library.py": 750,
}

DEFAULT_UI_ASSET_LIMIT = 650
UI_ASSET_CEILINGS: dict[str, int] = {
    "assets/icon-workbench.js": 850,
}

# 模块总行数棘轮上限（防止拆碎文件规避单文件限制、整体体积悄然回涨）
MODULE_TOTAL_LINE_LIMITS: dict[str, int] = {
    "app/server": 19600,
    "app/ui": 5800,
    "cmd": 700,
    "tests": 4400,
}

# 禁止按版本号、审计轮次或优先级批次新建测试文件（测试须按领域套件 / 属性测试 / 形式化不变量归位）
FORBIDDEN_TEST_FILE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^test_audit(?:_|$)"), "审计批次命名（请合并进对应领域套件、test_bug_properties.py 或 test_invariants_formal.py）"),
    (re.compile(r"^test_p\d+(?:_p\d+)*(?:_|$)"), "优先级批次命名（请合并进对应领域套件）"),
    (re.compile(r"^test_(?:.*_)?v\d+(?:[._]\d+)*(?:_|$)"), "版本号批次命名（请合并进对应领域套件或 test_bug_properties.py）"),
    (re.compile(r"^test_(?:.*_)?(?:fix|fixes|bugfix|hotfix|regression)(?:_|$)"), "临时修补批次命名（请沉淀为领域用例或属性测试）"),
)


def _iter_server_py() -> list[tuple[str, Path]]:
    items: list[tuple[str, Path]] = []
    for path in sorted(SERVER_DIR.rglob("*.py")):
        rel_parts = path.relative_to(SERVER_DIR).parts
        if any(p == "__pycache__" or p.startswith(".") for p in rel_parts):
            continue
        items.append(("/".join(rel_parts), path))
    return items


def _leaf_modules() -> dict[str, Path]:
    out: dict[str, Path] = {}
    for rel, path in _iter_server_py():
        if path.name == "__init__.py":
            continue
        mod = ".".join(Path(rel).with_suffix("").parts)
        out[mod] = path
    return out


def _resolve_import_target(cur_mod: str, is_init: bool, level: int, module: str | None) -> str:
    if level == 0:
        return module or ""
    pkg = cur_mod if is_init else ".".join(cur_mod.split(".")[:-1])
    parts = pkg.split(".") if pkg else []
    up = level - 1
    if up > len(parts):
        return ""
    base = parts[:len(parts) - up] if up else parts
    if module:
        base = base + module.split(".")
    return ".".join(base)


def _match_leaf(target: str, leaves: dict[str, Path]) -> str | None:
    if not target:
        return None
    if target in leaves:
        return target
    parts = target.split(".")
    for i in range(len(parts) - 1, 0, -1):
        cand = ".".join(parts[:i])
        if cand in leaves:
            return cand
    return None


def _tarjan_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    idx = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    cycles: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal idx
        index[v] = low[v] = idx
        idx += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph.get(v, ())):
            if w not in index:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                cycles.append(sorted(comp))

    for node in sorted(graph):
        if node not in index:
            strongconnect(node)
    return cycles


def _is_server_entry_module(target: str) -> bool:
    root = target.split(".", 1)[0]
    return root == "server" or root.startswith("server_")


def _is_server_entry_rel(rel: str) -> bool:
    return "/" not in rel and (rel == "server.py" or rel.startswith("server_"))


class ArchitectureGuardsTest(unittest.TestCase):
    def test_layer_boundaries_no_upward_imports(self) -> None:
        """禁止向下层反向依赖：core 不得依赖 clients/patches/server；clients 不得依赖 patches/server；patches 不得依赖 server*。"""
        violations: list[str] = []
        for rel, path in _iter_server_py():
            is_init = path.name == "__init__.py"
            mod = ".".join(Path(rel).parts[:-1]) if is_init else ".".join(Path(rel).with_suffix("").parts)
            layer = rel.split("/")[0]
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))

            for node in ast.walk(tree):
                targets: list[str] = []
                if isinstance(node, ast.Import):
                    targets = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = _resolve_import_target(mod, is_init, node.level, node.module)
                    if base:
                        targets.append(base)
                    for alias in node.names:
                        if alias.name != "*":
                            targets.append(f"{base}.{alias.name}" if base else alias.name)

                for target in targets:
                    if layer == "core":
                        # 仅允许 core/patch.py 插件加载器执行 `import patches`（不得导入具体补丁模块）
                        if rel == "core/patch.py" and target == "patches":
                            continue
                        if target == "clients" or target.startswith("clients.") \
                                or target == "patches" or target.startswith("patches.") \
                                or _is_server_entry_module(target):
                            violations.append(
                                f"{rel}:{node.lineno} 违规向上导入 `{target}`"
                                "（core 层必须零向上依赖，请通过依赖注入回调或上移业务至 patches/_<domain>/ 解决）"
                            )
                    elif layer == "clients":
                        if target == "patches" or target.startswith("patches.") \
                                or _is_server_entry_module(target):
                            violations.append(
                                f"{rel}:{node.lineno} 违规向上导入 `{target}`"
                                "（clients 层不得依赖 patches 或 server*）"
                            )
                    elif layer == "patches":
                        if _is_server_entry_module(target):
                            violations.append(
                                f"{rel}:{node.lineno} 违规向上导入 `{target}`"
                                "（patches 层不得反向导入 server* 入口层）"
                            )

                # 禁止 core 反射绕过分层，禁止补丁在运行时通过 sys.modules.get 查找其他补丁
                if layer in ("core", "patches") and isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Attribute) and func.attr == "get":
                        val = func.value
                        if isinstance(val, ast.Attribute) and val.attr == "modules" \
                                and isinstance(val.value, ast.Name) and val.value.id == "sys":
                            if node.args and isinstance(node.args[0], ast.Constant) \
                                    and isinstance(node.args[0].value, str):
                                probed = node.args[0].value
                                forbidden = ("patches", "clients", "server") if layer == "core" else ("patches",)
                                if probed.startswith(forbidden):
                                    violations.append(
                                        f"{rel}:{node.lineno} 禁止通过 sys.modules.get({probed!r}) 反射查找模块"
                                    )
                    if layer == "core" and isinstance(func, ast.Attribute) and func.attr == "import_module" \
                            and rel != "core/patch.py":
                        if node.args and isinstance(node.args[0], ast.Constant) \
                                and isinstance(node.args[0].value, str) \
                                and node.args[0].value.startswith(("patches", "clients", "server")):
                            violations.append(
                                f"{rel}:{node.lineno} 禁止通过 import_module({node.args[0].value!r}) 动态导入上层模块"
                            )
                if layer == "core" and isinstance(node, ast.Subscript):
                    val = node.value
                    if isinstance(val, ast.Attribute) and val.attr == "modules" \
                            and isinstance(val.value, ast.Name) and val.value.id == "sys":
                        sl = node.slice
                        if isinstance(sl, ast.Constant) and isinstance(sl.value, str) \
                                and sl.value.startswith(("patches", "clients", "server")):
                            if not (rel == "core/patch.py" and sl.value == "patches"):
                                violations.append(
                                    f"{rel}:{node.lineno} 禁止通过 sys.modules[{sl.value!r}] 反射窥探上层模块"
                                )

        self.assertEqual(violations, [], "\n".join(violations))

    def test_no_internal_circular_dependencies(self) -> None:
        """服务端所有叶模块间（含函数内惰性导入）不得存在任何循环依赖。"""
        leaves = _leaf_modules()
        graph: dict[str, set[str]] = {m: set() for m in leaves}
        for mod, path in leaves.items():
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        target = _match_leaf(alias.name, leaves)
                        if target and target != mod:
                            graph[mod].add(target)
                elif isinstance(node, ast.ImportFrom):
                    base = _resolve_import_target(mod, False, node.level, node.module)
                    t1 = _match_leaf(base, leaves)
                    if t1 and t1 != mod:
                        graph[mod].add(t1)
                    for alias in node.names:
                        if alias.name != "*":
                            cand = f"{base}.{alias.name}" if base else alias.name
                            t2 = _match_leaf(cand, leaves)
                            if t2 and t2 != mod:
                                graph[mod].add(t2)
        cycles = _tarjan_cycles(graph)
        self.assertEqual(cycles, [], f"检测到服务端模块循环依赖（请提取公共下层模块或用依赖注入断开）: {cycles}")

    def test_canonical_implementations_no_duplicates(self) -> None:
        """禁止重新引入已归一消除的重复实现、私有符号越界引用与已下线配置键。"""
        violations: list[str] = []
        forbidden_fs_defs = {
            "_fsync_dir", "_sha256", "_sha256_bytes", "_sha256_file", "_read_regular_nofollow",
        }
        forbidden_store_privates = {
            "_LOCK", "_save", "_parse_auth_toggle", "_sync_auth_sentinel_file",
        }
        forbidden_dl_privates = {"_validate", "_NoRedirect"}

        for rel, path in _iter_server_py():
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, str(path))

            for retired, desc in (
                ("sync_images", "僵尸配置键 sync_images"),
                ("media_host", "已下线遗留配置键 media_host（请统一使用 media_base）"),
                ("danmaku_url", "已下线配置键 danmaku_url"),
                ("/upload-test", "已彻底下线路由 /upload-test"),
            ):
                if f'"{retired}"' in text or f"'{retired}'" in text:
                    violations.append(f"{rel} 出现{desc}")

            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name == "_NoRedirect":
                    violations.append(
                        f"{rel}:{node.lineno} 禁止重复定义 class _NoRedirect（请复用 clients.http_ipv4.NoRedirectHandler）"
                    )
                if isinstance(node, ast.FunctionDef) and rel != "core/fs.py":
                    if node.name in forbidden_fs_defs:
                        violations.append(
                            f"{rel}:{node.lineno} 禁止重复定义 {node.name}（请复用 core.fs 权威实现）"
                        )
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    val = node.value
                    for tgt in targets:
                        if isinstance(tgt, ast.Name) and val is not None:
                            if tgt.id in ("SECRET_KEYS", "CONFIG_WHITELIST") and rel != "core/store.py":
                                if isinstance(val, (ast.Set, ast.Tuple, ast.List, ast.Dict)):
                                    violations.append(
                                        f"{rel}:{node.lineno} 禁止重复硬编码 {tgt.id}（请从 core.store 导入单一权威定义）"
                                    )
                            if tgt.id == "PREVIEW_API_PATHS" and rel == "server.py":
                                violations.append(
                                    f"{rel}:{node.lineno} 禁止在 server.py 重复定义 PREVIEW_API_PATHS（请复用 server_routes.PREVIEW_PATHS）"
                                )
                if isinstance(node, ast.ImportFrom):
                    mod_name = node.module or ""
                    imported_names = {a.name for a in node.names}
                    if _is_server_entry_rel(rel) \
                            and mod_name in ("core.store", "store"):
                        bad = sorted(imported_names & forbidden_store_privates)
                        if bad:
                            violations.append(
                                f"{rel}:{node.lineno} 禁止从 core.store 导入私有符号 {bad}（请使用公开 API）"
                            )
                    if rel.startswith("patches/") and mod_name in ("clients.secure_download", "secure_download"):
                        bad = sorted(imported_names & forbidden_dl_privates)
                        if bad:
                            violations.append(
                                f"{rel}:{node.lineno} 禁止从 clients.secure_download 导入私有符号 {bad}"
                            )
                if isinstance(node, ast.Attribute):
                    if node.attr == "__new__" and rel != "core/backup.py":
                        if isinstance(node.value, ast.Name) and node.value.id == "BackupManager" \
                                or (isinstance(node.value, ast.Attribute) and node.value.attr == "BackupManager"):
                            violations.append(
                                f"{rel}:{node.lineno} 禁止使用 BackupManager.__new__（请改用 BackupManager.for_record(record)）"
                            )
                    if _is_server_entry_rel(rel):
                        if node.attr in forbidden_store_privates and isinstance(node.value, ast.Name) \
                                and node.value.id in ("store", "_store"):
                            violations.append(
                                f"{rel}:{node.lineno} 禁止访问 core.store 私有符号 `{node.attr}`（请使用公开 API）"
                            )
                    if rel.startswith("patches/"):
                        if node.attr in forbidden_dl_privates and isinstance(node.value, ast.Name) \
                                and "download" in node.value.id:
                            violations.append(
                                f"{rel}:{node.lineno} 禁止访问 secure_download 私有符号 `{node.attr}`"
                            )

        self.assertEqual(violations, [], "\n".join(violations))

    def test_patch_discovery_excludes_internal_packages(self) -> None:
        """patches/ 下的内部协作者子包必须以 `_` 开头，避免被 core.patch.load_patches 误注册。"""
        bad = [
            p.name
            for p in sorted((SERVER_DIR / "patches").iterdir())
            if p.is_dir() and p.name != "__pycache__" and not p.name.startswith("_")
        ]
        self.assertEqual(bad, [], f"patches/ 下发现非下划线前缀子目录（请命名为 _<domain>/）: {bad}")

    def test_lifecycle_scripts_use_shared_common_and_syntax(self) -> None:
        """cmd/ 全部生命周期脚本必须复用 _common.sh、消除重复探测循环，且全部通过 bash -n。"""
        common = CMD_DIR / "_common.sh"
        self.assertTrue(common.is_file(), "缺少共享生命周期脚本 cmd/_common.sh")
        scripts = sorted(
            p for p in CMD_DIR.iterdir()
            if p.is_file() and p.name != "_common.sh" and not p.name.startswith(".")
        )
        self.assertGreaterEqual(len(scripts), 9, "cmd/ 生命周期脚本数量异常偏少")
        for path in scripts:
            text = path.read_text(encoding="utf-8")
            self.assertIn("_common.sh", text, f"cmd/{path.name} 未引入共享库 cmd/_common.sh")
            self.assertNotIn("for cand in", text, f"cmd/{path.name} 仍含重复的 SERVER_DIR 候选探测循环，请改用 fntools_resolve_server_dir")
        for path in [common, *scripts]:
            proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"bash -n {path.name} 失败:\n{proc.stderr}")

    def test_module_line_count_ratchet(self) -> None:
        """单文件行数棘轮：防止巨型文件回潮（新增服务端模块默认 <= 650 行，存量模块只许减不许增）。"""
        violations: list[str] = []
        existing_server = {rel for rel, _ in _iter_server_py()}
        for stale in sorted(set(SERVER_PY_CEILINGS) - existing_server):
            violations.append(f"SERVER_PY_CEILINGS 存在已删除文件 `{stale}`，请移除过时豁免")

        for rel, path in _iter_server_py():
            lines = len(path.read_text(encoding="utf-8").splitlines())
            limit = SERVER_PY_CEILINGS.get(rel, DEFAULT_SERVER_PY_LIMIT)
            if lines > limit:
                violations.append(
                    f"app/server/{rel} 达 {lines} 行，超过棘轮上限 {limit} 行（请拆分职责而非继续堆积）"
                )

        index_lines = len((UI_DIR / "index.html").read_text(encoding="utf-8").splitlines())
        if index_lines > 450:
            violations.append(f"app/ui/index.html 达 {index_lines} 行，超过薄入口上限 450 行")

        for path in sorted([*ASSETS_DIR.iterdir(), *(UI_DIR / "year-review").iterdir()]):
            if not path.is_file() or path.suffix not in (".css", ".js"):
                continue
            rel = path.relative_to(UI_DIR).as_posix()
            lines = len(path.read_text(encoding="utf-8").splitlines())
            limit = UI_ASSET_CEILINGS.get(rel, DEFAULT_UI_ASSET_LIMIT)
            if lines > limit:
                violations.append(
                    f"app/ui/{rel} 达 {lines} 行，超过棘轮上限 {limit} 行（请按视图/领域继续拆分）"
                )

        for name, limit in (("music_enhancer.js", 1100),):
            lines = len((UI_DIR / name).read_text(encoding="utf-8").splitlines())
            if lines > limit:
                violations.append(f"app/ui/{name} 达 {lines} 行，超过棘轮上限 {limit} 行")

        self.assertEqual(violations, [], "\n".join(violations))

    def test_module_total_line_count_ratchet(self) -> None:
        """模块总行数棘轮：对 app/server、app/ui、cmd、tests 分别设定总行数上限，防止拆文件绕过单文件上限导致体积回涨。"""
        totals = {
            "app/server": sum(len(p.read_text(encoding="utf-8").splitlines()) for _, p in _iter_server_py()),
            "app/ui": sum(
                len(p.read_text(encoding="utf-8").splitlines())
                for p in sorted(UI_DIR.rglob("*"))
                if p.is_file() and p.suffix in (".html", ".css", ".js")
            ),
            "cmd": sum(
                len(p.read_text(encoding="utf-8").splitlines())
                for p in sorted(CMD_DIR.iterdir())
                if p.is_file() and not p.name.startswith(".")
            ),
            "tests": sum(
                len(p.read_text(encoding="utf-8").splitlines())
                for p in sorted(TESTS_DIR.glob("*.py"))
            ),
        }
        violations = [
            f"{mod} 总行数达 {totals[mod]} 行，超过模块总行数棘轮上限 {limit} 行（请先复用或精简旧代码再新增）"
            for mod, limit in MODULE_TOTAL_LINE_LIMITS.items()
            if totals[mod] > limit
        ]
        self.assertEqual(violations, [], "\n".join(violations))

    def test_no_version_or_audit_batch_test_files(self) -> None:
        """禁止按版本号、审计轮次或优先级批次新建测试文件，防止测试目录重复堆砌夹具与回归文件。"""
        violations: list[str] = []
        for path in sorted(TESTS_DIR.glob("test_*.py")):
            stem = path.stem.lower()
            for pat, reason in FORBIDDEN_TEST_FILE_PATTERNS:
                if pat.search(stem):
                    violations.append(f"tests/{path.name} 触发禁止规则：{reason}")
                    break
        self.assertEqual(violations, [], "\n".join(violations))

    def test_python311_fstring_compat(self) -> None:
        """NAS 运行 Python 3.11，禁止在 f-string 表达式内使用反斜杠（PEP 701 仅 3.12+ 支持）。"""
        violations: list[str] = []
        targets = [p for base in (SERVER_DIR, TESTS_DIR, ROOT / "tools") for p in sorted(base.rglob("*.py")) if "__pycache__" not in p.parts]
        cli_bin = SERVER_DIR / "bin" / "fntools"
        if cli_bin.is_file():
            targets.append(cli_bin)
        for path in targets:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    for val in node.values:
                        if isinstance(val, ast.FormattedValue):
                            seg = ast.get_source_segment(src, val.value)
                            if seg and "\\" in seg:
                                violations.append(f"{path.relative_to(ROOT)}:{val.lineno} f-string 表达式含反斜杠（Python 3.11 不兼容）")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_ui_assets_integrity_and_js_syntax(self) -> None:
        """校验 index.html 资产引用完整、均带 ?v=__ASSET_V__、保留防白屏内联样式、无孤儿资产且 JS 语法正确。"""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        boot_idx = html.find("#boot-mask")
        first_link_idx = html.find('<link rel="stylesheet"')
        self.assertGreater(boot_idx, 0, "index.html 缺少关键内联 #boot-mask 防白屏样式")
        self.assertGreater(first_link_idx, boot_idx, "#boot-mask 内联样式必须位于外部 CSS <link> 之前")

        refs = re.findall(r'(?:href|src)="(/assets/[^"]+)"', html)
        self.assertGreaterEqual(len(refs), 10, "index.html 静态资产引用数量异常偏少")

        referenced_names: set[str] = set()
        for ref in refs:
            self.assertTrue(
                ref.endswith("?v=__ASSET_V__"),
                f"静态资产引用 `{ref}` 缺少 `?v=__ASSET_V__` 缓存版本占位符",
            )
            rel = ref.split("?", 1)[0].lstrip("/")
            target = UI_DIR / rel
            self.assertTrue(target.is_file(), f"index.html 引用了不存在的资产文件: {rel}")
            referenced_names.add(target.name)

        actual_assets = {
            p.name for p in ASSETS_DIR.iterdir()
            if p.is_file() and p.suffix in (".css", ".js")
        }
        orphans = sorted(actual_assets - referenced_names)
        self.assertEqual(orphans, [], f"app/ui/assets/ 存在未被 index.html 引用的孤儿文件: {orphans}")

        node = shutil.which("node")
        if node:
            js_files = sorted([*ASSETS_DIR.glob("*.js"), *(UI_DIR / "year-review").glob("*.js"), UI_DIR / "music_enhancer.js"])
            for js in js_files:
                proc = subprocess.run([node, "--check", str(js)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"node --check {js.relative_to(UI_DIR)} 失败:\n{proc.stderr}")

    def test_ui_inline_styles_only_shrink(self) -> None:
        """静态样式一律写进 CSS 类；index.html 与各脚本禁止新增内联 style，图标工作台的存量棘轮只减不增。"""
        pattern = re.compile(r'style="|\.style\.|cssText')
        ceilings = {"index.html": 0, "assets/icon-workbench.js": 0}
        targets = [UI_DIR / "index.html", UI_DIR / "year-review" / "index.html", *sorted(ASSETS_DIR.glob("*.js")), *sorted((UI_DIR / "year-review").glob("*.js"))]
        violations = []
        for path in targets:
            rel = path.relative_to(UI_DIR).as_posix()
            count = len(pattern.findall(path.read_text(encoding="utf-8")))
            if count > ceilings.get(rel, 0):
                violations.append(f"app/ui/{rel} 内联样式 {count} 处，超过上限 {ceilings.get(rel, 0)}（请改用 CSS 类）")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_code_watch_files_covers_all_server_modules(self) -> None:
        """core.env.CODE_WATCH_FILES 必须动态覆盖 server/ 下全部 Python 模块，避免 NAS 升级自愈漏检。"""
        from core import env as _env
        expected = {rel for rel, _ in _iter_server_py()}
        actual = set(_env.CODE_WATCH_FILES)
        missing = sorted(expected - actual)
        self.assertEqual(missing, [], f"CODE_WATCH_FILES 漏掉服务端模块: {missing}")

    def test_all_python_tests_registered_in_deploy_sh(self) -> None:
        """tests/ 下每个 test_*.py 都必须作为可执行 run_test 登记在 tools/deploy.sh，避免部署门禁漏跑测试。"""
        deploy_text = DEPLOY_SH.read_text(encoding="utf-8")
        missing = [
            p.name
            for p in sorted(TESTS_DIR.glob("test_*.py"))
            if not re.search(rf'^\s*run_test\s+.*tests/{re.escape(p.name)}\b', deploy_text, re.M)
        ]
        self.assertEqual(missing, [], f"以下测试套件未以 run_test 登记在 tools/deploy.sh: {missing}")

    def test_sync_patches_use_instance_worker_state(self) -> None:
        """EmbyPosterSync / LibraryCoverSync 后台线程与队列状态必须为实例级，禁止退回类级共享可变状态（PD-06）。"""
        from patches.emby_poster_sync import EmbyPosterSync
        from patches.library_cover_sync import LibraryCoverSync

        for attr in ("_thread", "_stop_flag", "_startup_timer", "_worker_lock",
                     "_webhook_lock", "_webhook_queue", "_webhook_queue_lock",
                     "_webhook_thread", "_retry_at", "_retry_count"):
            self.assertFalse(hasattr(EmbyPosterSync, attr),
                             f"EmbyPosterSync 不应再持有类级可变状态 {attr}，请放在 __init__ 实例中")
        for attr in ("_thread", "_stop_flag", "_worker_lock", "_sync_lock"):
            self.assertFalse(hasattr(LibraryCoverSync, attr),
                             f"LibraryCoverSync 不应再持有类级可变状态 {attr}，请放在 __init__ 实例中")
        a, b = EmbyPosterSync(), EmbyPosterSync()
        self.assertIsNot(a._webhook_queue, b._webhook_queue)
        self.assertIsNot(a._worker_lock, b._worker_lock)

    def test_no_unauthorized_third_party_imports(self) -> None:
        """后端运行时仅允许 Python 标准库、requests 及本仓内部模块，禁止引入未授权第三方依赖。"""
        local_roots = {"core", "clients", "patches"}
        for p in SERVER_DIR.iterdir():
            if p.is_file() and p.suffix == ".py":
                local_roots.add(p.stem)
        allowed = set(sys.stdlib_module_names) | {"requests"} | local_roots
        violations: list[str] = []
        for rel, path in _iter_server_py():
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        if top not in allowed:
                            violations.append(f"{rel}:{node.lineno} 禁止引入未授权第三方依赖 `{alias.name}`")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    if top not in allowed:
                        violations.append(f"{rel}:{node.lineno} 禁止引入未授权第三方依赖 `{node.module}`")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_lock_order_hierarchy_enforced(self) -> None:
        """全局锁序 OPERATIONS -> _music_write_lock -> STATE 必须由运行时强制校验，防止 ABBA 死锁。"""
        from core import locking
        from patches import music_artist_enhancer as mae

        # 合法顺序 + 可重入嵌套
        with locking.OPERATIONS:
            with locking.OPERATIONS:
                with mae._music_write_lock:
                    with mae._music_write_lock:
                        with locking.STATE:
                            with locking.STATE:
                                pass

        # 反向获取均须立即抛出 LockOrderError
        with locking.STATE:
            with self.assertRaises(locking.LockOrderError):
                with locking.OPERATIONS:
                    pass
            with self.assertRaises(locking.LockOrderError):
                with mae._music_write_lock:
                    pass

        with mae._music_write_lock:
            with self.assertRaises(locking.LockOrderError):
                with locking.OPERATIONS:
                    pass

    def test_injected_scripts_self_contained(self) -> None:
        """外部注入脚本（music_enhancer.js）必须保持单文件自包含、零外部模块依赖。"""
        mod_re = re.compile(r"^\s*(?:import\s+.+\s+from\s+|export\s+(?:default|const|let|var|function|class)\b)", re.M)
        req_re = re.compile(r"\brequire\s*\(")
        violations: list[str] = []
        for name in ("music_enhancer.js",):
            text = (UI_DIR / name).read_text(encoding="utf-8")
            if mod_re.search(text):
                violations.append(f"app/ui/{name} 包含 ES 模块 import/export 语法（外部注入脚本必须自包含）")
            if req_re.search(text):
                violations.append(f"app/ui/{name} 包含 CommonJS require() 调用（外部注入脚本必须自包含）")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_repo_packaging_and_readme_links_clean(self) -> None:
        """校验 Git 仓库态不追踪二进制 fntools.fpk，且 README.md 相对路径链接全部指向现存文件。"""
        repo_root = ROOT.parent
        readme = repo_root / "README.md"
        if readme.is_file():
            text = readme.read_text(encoding="utf-8")
            broken: list[str] = []
            for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                rel_path = target.split("#", 1)[0].strip()
                if rel_path and not (repo_root / rel_path).exists():
                    broken.append(target)
            self.assertEqual(broken, [], f"README.md 存在失效相对链接: {broken}")

        if (repo_root / ".git").exists():
            gitignore = repo_root / ".gitignore"
            self.assertTrue(gitignore.is_file() and "fntools.fpk" in gitignore.read_text(encoding="utf-8"),
                            ".gitignore 必须忽略二进制发布产物 fntools.fpk")
            git = shutil.which("git")
            if git:
                proc = subprocess.run(
                    [git, "ls-files", "fntools.fpk"],
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.stdout.strip(), "", "fntools.fpk 不应由 Git 追踪（改由 GitHub Releases 分发）")

    def test_no_external_download_under_locks(self) -> None:
        """禁止在全局锁或补丁同步锁的 with 块内调用 secure_download 外部下载，避免慢外网阻塞锁或引发状态码混淆。"""
        lock_names = {
            "OPERATIONS", "STATE", "STATE_LOCK",
            "_music_write_lock", "_webhook_lock", "_worker_lock", "_sync_lock",
        }
        download_funcs = {"download_image", "download_raster_image"}
        violations: list[str] = []

        def _is_guarded_lock(expr: ast.AST) -> str | None:
            if isinstance(expr, ast.Name) and expr.id in lock_names:
                return expr.id
            if isinstance(expr, ast.Attribute) and expr.attr in lock_names:
                return expr.attr
            if isinstance(expr, ast.IfExp):
                return _is_guarded_lock(expr.body) or _is_guarded_lock(expr.orelse)
            return None

        for rel, path in _iter_server_py():
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.With):
                    continue
                held = [n for item in node.items if (n := _is_guarded_lock(item.context_expr))]
                if not held:
                    continue
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        fn = sub.func
                        name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                        if name in download_funcs:
                            violations.append(
                                f"{rel}:{sub.lineno} 禁止在锁 {held} 临界区内调用外部下载 `{name}`（请先在锁外完成下载与校验）"
                            )

        self.assertEqual(violations, [], "\n".join(violations))

    def test_server_routes_no_redundant_backup_scan(self) -> None:
        """server_routes.py 同一函数中若已调用 list_records()，调用 active_backup_owners() 时必须复用该列表避免二次扫盘。"""
        path = SERVER_DIR / "server_routes.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        violations: list[str] = []
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
            has_list = any(
                (isinstance(c.func, ast.Attribute) and c.func.attr == "list_records")
                or (isinstance(c.func, ast.Name) and c.func.id == "list_records")
                for c in calls
            )
            if not has_list:
                continue
            for c in calls:
                is_owners = (
                    (isinstance(c.func, ast.Attribute) and c.func.attr == "active_backup_owners")
                    or (isinstance(c.func, ast.Name) and c.func.id == "active_backup_owners")
                )
                if is_owners and not c.args and not c.keywords:
                    violations.append(
                        f"server_routes.py:{c.lineno} 函数 `{fn.name}` 已调用 list_records()，应传入 records 避免重复扫盘"
                    )
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
