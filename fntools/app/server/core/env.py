"""FnTools 运行环境与路径解析。

本模块集中处理 fnOS 应用环境变量，保证在两种运行方式下都能正常工作：
  1. 作为 fnOS 应用运行（由 cmd/main 启动，环境变量由系统注入）
  2. 在开发机 / NAS 上直接以 CLI 方式运行（环境变量缺失，使用回退路径）
"""

from __future__ import annotations

import hashlib
import os
import stat as _stat
import tempfile
from pathlib import Path

APP_NAME = "fntools"
APP_VERSION = "0.10.1"
SERVER_PORT_DEFAULT = 18080
MUSIC_WEB_HTTP_PORT = 5666
MUSIC_WEB_HTTPS_PORT = 5667


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    if not value:
        return None
    return Path(value)


def _is_under_tmp(path: Path) -> bool:
    s = str(path)
    tmp_root = tempfile.gettempdir().rstrip("/")
    return s == "/tmp" or s.startswith("/tmp/") or (tmp_root and (s == tmp_root or s.startswith(tmp_root + "/")))


def _ensure_safe_dir(cand: Path) -> bool:
    """以 root 运行且目标位于 /tmp 等世界可写目录时，拒绝软链、非 root 属主或非 0700 目录。"""
    is_root = os.geteuid() == 0
    under_tmp = _is_under_tmp(cand)
    if is_root and under_tmp:
        if cand.is_symlink():
            return False
        if cand.exists():
            st = cand.lstat()
            if not _stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
                return False
            if (st.st_mode & 0o077) != 0:
                os.chmod(cand, 0o700)
                st = cand.lstat()
                if (st.st_mode & 0o077) != 0:
                    return False
        else:
            cand.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = cand.lstat()
            if cand.is_symlink() or not _stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
                return False
            os.chmod(cand, 0o700)
        return os.access(cand, os.W_OK)
    cand.mkdir(parents=True, exist_ok=True)
    return os.access(cand, os.W_OK)


def _first_writable(candidates: list[Path | None], fallback: Path) -> Path:
    """返回第一个可写候选目录；都不行则返回 fallback（root 绝不回退到不安全的 /tmp 目录）。"""
    for cand in candidates:
        if cand is None:
            continue
        try:
            if _ensure_safe_dir(cand):
                return cand
        except OSError:
            continue
    if os.geteuid() == 0 and _is_under_tmp(fallback):
        try:
            if _ensure_safe_dir(fallback):
                return fallback
        except OSError:
            pass
        return Path(tempfile.mkdtemp(prefix="fntools-root-"))
    return fallback


# ---- fnOS 注入的标准路径 ----------------------------------------------------
# TRIM_APPDEST : target/     可执行文件（本应用为 app/server 的内容）
# TRIM_PKGVAR  : var/        运行时动态数据（升级时保留）
# TRIM_PKGETC  : etc/        静态配置
# TRIM_PKGTMP  : tmp/        临时文件
# TRIM_PKGHOME : home/       用户数据
APP_DEST = _env_path("TRIM_APPDEST") or Path(__file__).resolve().parent.parent
PKG_VAR = _env_path("TRIM_PKGVAR")
PKG_ETC = _env_path("TRIM_PKGETC")
PKG_TMP = _env_path("TRIM_PKGTMP")

# 运行方式判定：由 fnOS 启动时会注入 TRIM_PKGVAR
IS_PACKAGE = PKG_VAR is not None
RUN_USER = os.environ.get("TRIM_RUN_USERNAME") or "unknown"

# ---- 应用根与 UI 目录 --------------------------------------------------------
# 打包后的布局（fnOS 通过软链组织）：
#     target/server/   ← 本代码所在（APP_DEST）
#     target/ui/       ← 前端面板
# 即 UI 与 server **平级**，不是 server/ui。
APP_ROOT = APP_DEST.parent

#: 本进程代码的**实际**根目录（…/fntools，其下含 server/ 与 ui/）。
#: 不能用 TRIM_APPDEST 推导：平台在回调里给的可能是 /var/apps/<app>（应用注册目录），
#: 那里并没有 server/ —— 重启脚本拿到这个值就会「程序目录不存在」而启动失败，
#: 表面现象是「重启了但版本没变」。
CODE_ROOT = Path(__file__).resolve().parent.parent.parent


def _probe_manifests() -> list[tuple[Path, str]]:
    """按优先级探测所有可能位置的 manifest，返回 (路径, 未命中的原因)。

    真实环境的布局比预期分散（实测）：
      · `/usr/local/apps/@appcenter/fntools/` 只有 server、ui、config、www，**没有 manifest**；
      · 真正带 manifest 的是 `/var/apps/fntools/`（安装清单与 cmd 都在这里）；
      · 但不同安装方式下也可能就在应用根目录。
    因此不能只查固定几个路径，要从 APP_DEST 向上逐层找「manifest 与 fntools 目录同级」
    的各种形态，否则读不到版本 → 自愈永远不触发，表面现象却是「升级后版本不更新」。
    """
    probes: list[tuple[Path, str]] = []

    def add(path: Path) -> None:
        if path not in [p for p, _ in probes]:
            probes.append((path, ""))

    # 1) 应用根与其兄弟目录（覆盖 @appcenter/fntools 与 /var/apps/fntools 两种）
    node = Path(APP_DEST)
    for _ in range(3):
        add(node / "manifest")
        add(node.parent / "manifest")
        if node.parent == node:
            break
        node = node.parent

    # 2) 已知的绝对位置
    for prefix in ("/var/apps", "/usr/local/apps/@appcenter", "/usr/local/apps/@appdata"):
        add(Path(prefix) / APP_NAME / "manifest")

    # 3) 代码目录向上兜底（开发环境）
    here = Path(__file__).resolve()
    node = here.parent
    for _ in range(4):
        add(node / "manifest")
        if node.parent == node:
            break
        node = node.parent

    out: list[tuple[Path, str]] = []
    for path, _ in probes:
        try:
            if path.is_file():
                out.append((path, ""))
            else:
                out.append((path, "不存在"))
        except PermissionError:
            out.append((path, "权限不足"))
        except OSError as exc:
            out.append((path, f"{type(exc).__name__}"))
    return out


def code_version() -> str:
    """读取**当前安装包**声明的版本（磁盘上的 manifest）。

    与 `APP_VERSION`（本进程加载的代码版本）对比即可判断「装好了新版本，
    但服务还跑着旧代码」—— 飞牛的应用中心会自行拉起服务，可能与升级回调
    互相覆盖，所以不能只依赖回调里的重启，必须能自查。
    """
    for candidate, _ in _probe_manifests():
        try:
            if candidate.is_file():
                found = _read_manifest_version(candidate)
                if found:
                    return found
        except OSError:
            continue
    return ""


def _read_manifest_version(path: Path) -> str:
    """从 manifest 文本里取 version = x.y.z（fnOS 格式为 key = value）。"""
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == "version":
                return value.strip().strip("`").split()[0] if value.strip() else ""
    except OSError:
        return ""
    return ""


def version_drift() -> tuple[bool, str]:
    """返回 (是否需要重启, 磁盘版本)。未安装或无法读取时视为无需重启。"""
    found = code_version()
    if not found or found == APP_VERSION:
        return False, found
    return True, found


def _discover_code_watch_files(server_dir: Path | None = None) -> tuple[str, ...]:
    """动态枚举 server/ 下参与版本漂移判定的全部 Python 源码文件（单一事实来源）。"""
    root = server_dir or Path(__file__).resolve().parent.parent
    files: list[str] = []
    try:
        for path in root.rglob("*.py"):
            rel_parts = path.relative_to(root).parts
            if any(part == "__pycache__" or part.startswith(".") for part in rel_parts):
                continue
            if path.is_file():
                files.append("/".join(rel_parts))
    except OSError:
        return ()
    files.sort()
    return tuple(files)


#: 参与「代码是否已更新」判定的文件（相对 server 目录，自动覆盖新增与拆分模块）
CODE_WATCH_FILES: tuple[str, ...] = _discover_code_watch_files()


_FP_CACHE: dict[str, tuple[tuple[tuple[str, int, int, int], ...], str]] = {}


def code_fingerprint() -> str:
    """当前**磁盘上**代码内容的指纹（按目录与文件 stat 增量缓存）。"""
    server_dir = Path(__file__).resolve().parent.parent
    root_key = str(server_dir)
    # 先快速检查所有被监控目录和文件的 (rel, ino, size, mtime_ns)
    dirs_stamp: list[tuple[str, int, int, int]] = []
    rel_files: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(server_dir):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
            st_d = os.stat(dirpath)
            rel_d = os.path.relpath(dirpath, server_dir)
            dirs_stamp.append((rel_d, st_d.st_ino, st_d.st_mtime_ns, len(filenames)))
            for fn in sorted(filenames):
                if fn.endswith(".py") and not fn.startswith("."):
                    rel_files.append(fn if rel_d == "." else f"{rel_d.replace(os.sep, '/')}/{fn}")
    except OSError:
        return ""
    if not rel_files:
        return ""
    rel_files.sort()
    stamps: list[tuple[str, int, int, int]] = list(dirs_stamp)
    for rel in rel_files:
        try:
            st = os.stat(server_dir / rel)
            stamps.append((rel, st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            continue
    key_tuple = tuple(stamps)
    hit = _FP_CACHE.get(root_key)
    if hit is not None and hit[0] == key_tuple:
        return hit[1]

    digest = hashlib.sha256()
    found_any = False
    for rel in rel_files:
        path = server_dir / rel
        try:
            st = path.stat()
            digest.update(f"{rel}:{st.st_size}:{int(st.st_mtime)}".encode())
            digest.update(path.read_bytes())
            found_any = True
        except OSError:
            continue
    res = digest.hexdigest()[:16] if found_any else ""
    _FP_CACHE[root_key] = (key_tuple, res)
    return res


def find_restart_script() -> Path | None:
    """定位**当前实例**的生命周期脚本 cmd/main。

    顺序至关重要：必须优先使用「与本进程代码同属一个安装目录」的脚本。
    曾经把写死的 `/var/apps/<name>/cmd/main` 放在首位，结果在别的实例里
    自愈会去重启**生产环境**的那个服务，而自己毫无变化 ——
    现象就是「明明检测到更新、也执行了重启，但版本始终不更新」。

    实测的真实布局是两层，cmd/ 并不在代码目录里：
      /var/apps/<app>/            应用注册目录：cmd/ 与 manifest 在这里
      /var/apps/<app>/target ->   实际安装目录：server/ 与 ui/ 在这里
    所以「代码根下没有 cmd/」是常态而不是异常，`/var/apps/<app>/cmd/main`
    必须作为第二候选而不是兜底 —— 否则每次自愈都要多走两轮无效探测。
    """
    candidates = [
        CODE_ROOT / "cmd" / "main",           # 与本进程代码同一安装目录（理想布局）
        Path("/var/apps") / APP_NAME / "cmd" / "main",   # 实测布局：注册目录持有 cmd/
        APP_DEST.parent / "cmd" / "main",
        APP_DEST / "cmd" / "main",
    ]
    if PKG_VAR:
        candidates.append(PKG_VAR.parent / "cmd" / "main")

    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def version_check_detail() -> dict:
    """版本检测的完整依据：读到了什么、从哪里读的。

    必要性：这个检测依赖「找到安装清单」，而清单位置在真实环境里并不直观
    （`@appcenter/fntools` 下没有 manifest，真正的位置在 `/var/apps/fntools`）。
    读不到就永远不会触发自愈，表面现象却是「升级后版本不更新」，极难排查。
    把候选路径逐一列出，一眼就能看出卡在哪。
    """
    candidates: list[tuple[str, str]] = []
    for path, miss in _probe_manifests():
        if miss:
            candidates.append((str(path), miss))
            continue
        try:
            found = _read_manifest_version(path)
            candidates.append((str(path), found or "存在但未解析出版本"))
        except PermissionError:
            candidates.append((str(path), "权限不足"))
        except OSError as exc:
            candidates.append((str(path), f"{type(exc).__name__}"))

    found_version = code_version()
    need_restart, _ = version_drift()
    return {
        "running_version": APP_VERSION,
        "found_version": found_version or "(未读到)",
        "restart_required": need_restart,
        "candidates": candidates,
    }


def _resolve_ui_dir() -> Path:
    for cand in (APP_ROOT / "ui", APP_DEST / "ui"):
        if cand.is_dir():
            return cand
    return APP_ROOT / "ui"


UI_DIR = _resolve_ui_dir()

# ---- 可写数据根（备份 / 配置 / 日志 / 状态） --------------------------------
_DATA_FALLBACK = Path("/tmp/fntools-dev")


def _installed_pkg_var() -> Path | None:
    """从已安装的应用目录反推数据目录。

    背景：install_type=root 的应用装在系统分区，数据目录位于
    /usr/local/apps/@appdata/<app>；而普通应用在 /vol<x>/@appdata/<app>。
    直接运行 CLI（fntools doctor）时没有 TRIM_PKGVAR 环境变量，
    必须自己找到与已安装应用**同一个**数据目录，否则会出现
    "CLI 读不到面板配置、看不到备份"的诡异现象。

    判定优先级：
      1) 应用 target 目录（即本文件的上上级）的真实路径所属分区
      2) 已存在的数据目录
      3) /var/apps/<app> 是不是指向系统分区的软链
    """
    app_root = Path(__file__).resolve().parent.parent.parent   # .../fntools (target)
    root_str = str(app_root)

    candidates: list[Path] = []
    if root_str.startswith("/usr/local/apps"):
        candidates.append(Path("/usr/local/apps/@appdata") / APP_NAME)
    elif root_str.startswith("/vol"):
        # /vol1/@appcenter/fntools → /vol1/@appdata/fntools
        part = root_str.split("/")
        if len(part) > 1 and part[1].startswith("vol"):
            candidates.append(Path("/") / part[1] / "@appdata" / APP_NAME)

    # 已存在的数据目录优先（避免在错误位置新建）
    for cand in candidates:
        if cand.is_dir():
            return cand

    # 再看 /var/apps 软链
    link = Path("/var/apps") / APP_NAME
    if link.is_symlink():
        try:
            real = str(link.resolve())
            if real.startswith("/usr/local/apps"):
                candidates.append(Path("/usr/local/apps/@appdata") / APP_NAME)
            elif real.startswith("/vol"):
                part = real.split("/")
                if len(part) > 1:
                    candidates.append(Path("/") / part[1] / "@appdata" / APP_NAME)
        except OSError:
            pass

    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0] if candidates else None


# 应用期望使用的数据目录（不论当前进程能否访问）
EXPECTED_DATA_ROOT = (PKG_VAR or _installed_pkg_var()
                      or (Path("/vol1/@appdata") / APP_NAME))

DATA_ROOT = _first_writable(
    [
        PKG_VAR,                              # 应用标准数据目录（升级保留）
        _installed_pkg_var(),                 # 已安装应用的真实数据目录
    ],
    _first_writable(
        [
            Path("/vol1/@appdata") / APP_NAME,   # 回退：卷上的应用数据目录
            Path("/usr/local/apps/@appdata") / APP_NAME,
            Path("/tmp") / APP_NAME,             # 最后回退：临时目录
        ],
        _DATA_FALLBACK,
    ),
)

# 应用是否已安装到系统（用于 CLI 提示，不只是看环境变量）
INSTALLED = PKG_VAR is not None or _installed_pkg_var() is not None
# 进程启动时是否发生已安装应用的数据目录漂移（如包数据目录不可写回退到 /tmp）
DATA_ROOT_DRIFTED = bool(INSTALLED and DATA_ROOT != EXPECTED_DATA_ROOT)

# 当前进程是否真的能读写 DATA_ROOT。
# 典型场景：普通用户在命令行执行 fntools doctor，而 root 应用的数据目录
# 权限为 700 —— CLI 会静默落到另一个目录，看起来像"配置丢了"。
try:
    DATA_READABLE = DATA_ROOT.is_dir() and os.access(DATA_ROOT, os.R_OK | os.W_OK)
except OSError:
    DATA_READABLE = False

# 数据目录"跑偏"：期望位置与实际使用位置不一致
try:
    DATA_DRIFT = (EXPECTED_DATA_ROOT is not None
                  and Path(str(EXPECTED_DATA_ROOT)) != Path(str(DATA_ROOT)))
except (TypeError, ValueError):
    DATA_DRIFT = False

BACKUP_DIR = DATA_ROOT / "backups"
LOG_DIR = DATA_ROOT / "logs"
CONFIG_FILE = DATA_ROOT / "config.json"
STATE_FILE = DATA_ROOT / "state.json"
PID_FILE = DATA_ROOT / "app.pid"
AUDIT_LOG = LOG_DIR / "audit.log"
APP_LOG = LOG_DIR / "app.log"

def _parse_port(raw: str | None) -> int:
    if not raw:
        return SERVER_PORT_DEFAULT
    try:
        port = int(raw)
        return port if 1 <= port <= 65535 else SERVER_PORT_DEFAULT
    except ValueError:
        return SERVER_PORT_DEFAULT


PORT = _parse_port(os.environ.get("TRIM_SERVICE_PORT"))


def ensure_dirs() -> None:
    """创建运行所需目录（幂等）。"""
    if os.geteuid() == 0 and _is_under_tmp(DATA_ROOT):
        if not _ensure_safe_dir(DATA_ROOT):
            raise RuntimeError(f"拒绝使用不安全的临时数据目录：{DATA_ROOT}")
    for d in (DATA_ROOT, BACKUP_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)


def describe() -> dict:
    """返回环境摘要，供面板与排查使用。"""
    drift = version_check_detail()
    return {
        "app_name": APP_NAME,
        "app_version": APP_VERSION,
        # 磁盘上安装包的版本，以及是否需要重启才能生效
        "code_version": drift["found_version"],
        "restart_required": drift["restart_required"],
        "is_package": IS_PACKAGE,
        "installed": INSTALLED,
        "run_user": RUN_USER,
        "is_root": os.geteuid() == 0,
        "data_root": str(DATA_ROOT),
        "expected_data_root": str(EXPECTED_DATA_ROOT) if EXPECTED_DATA_ROOT else "",
        "data_readable": DATA_READABLE,
        "data_drift": DATA_DRIFT,
        "backup_dir": str(BACKUP_DIR),
        "log_dir": str(LOG_DIR),
        "app_dest": str(APP_DEST),
        "port": PORT,
    }
