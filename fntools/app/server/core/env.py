"""FnTools 运行环境与路径解析。"""
from __future__ import annotations

import hashlib
import os
import stat as _stat
import tempfile
from pathlib import Path

APP_NAME = "fntools"
APP_VERSION = "0.10.11"
SERVER_PORT_DEFAULT = 18080
MUSIC_WEB_HTTP_PORT = 5666
MUSIC_WEB_HTTPS_PORT = 5667


def _env_path(name: str) -> Path | None:
    return Path(v) if (v := os.environ.get(name)) else None


def _is_under_tmp(path: Path) -> bool:
    s, tr = str(path), tempfile.gettempdir().rstrip("/")
    return s == "/tmp" or s.startswith("/tmp/") or bool(tr and (s == tr or s.startswith(tr + "/")))


def _ensure_safe_dir(cand: Path) -> bool:
    if os.geteuid() == 0 and _is_under_tmp(cand):
        if cand.is_symlink():
            return False
        if cand.exists():
            st = cand.lstat()
            if not _stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
                return False
            if (st.st_mode & 0o077) != 0:
                os.chmod(cand, 0o700)
                if (cand.lstat().st_mode & 0o077) != 0:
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
    for cand in candidates:
        if cand is not None:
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


APP_DEST = _env_path("TRIM_APPDEST") or Path(__file__).resolve().parent.parent
PKG_VAR, PKG_ETC, PKG_TMP = _env_path("TRIM_PKGVAR"), _env_path("TRIM_PKGETC"), _env_path("TRIM_PKGTMP")
IS_PACKAGE = PKG_VAR is not None
RUN_USER = os.environ.get("TRIM_RUN_USERNAME") or "unknown"
APP_ROOT = APP_DEST.parent
CODE_ROOT = Path(__file__).resolve().parent.parent.parent


def _probe_manifests() -> list[tuple[Path, str]]:
    seen: list[Path] = []
    add = lambda p: seen.append(p) if p not in seen else None
    node = Path(APP_DEST)
    for _ in range(3):
        add(node / "manifest"); add(node.parent / "manifest")
        if node.parent == node: break
        node = node.parent
    for prefix in ("/var/apps", "/usr/local/apps/@appcenter", "/usr/local/apps/@appdata"):
        add(Path(prefix) / APP_NAME / "manifest")
    node = Path(__file__).resolve().parent
    for _ in range(4):
        add(node / "manifest")
        if node.parent == node: break
        node = node.parent
    out: list[tuple[Path, str]] = []
    for path in seen:
        try:
            out.append((path, "" if path.is_file() else "不存在"))
        except PermissionError:
            out.append((path, "权限不足"))
        except OSError as exc:
            out.append((path, type(exc).__name__))
    return out


def _read_manifest_version(path: Path) -> str:
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() == "version":
                return v.strip().strip("`").split()[0] if v.strip() else ""
    except OSError:
        return ""
    return ""


def code_version() -> str:
    for cand, _ in _probe_manifests():
        try:
            if cand.is_file() and (found := _read_manifest_version(cand)):
                return found
        except OSError:
            continue
    return ""


def version_drift() -> tuple[bool, str]:
    found = code_version()
    return (bool(found and found != APP_VERSION), found)


def _discover_code_watch_files(server_dir: Path | None = None) -> tuple[str, ...]:
    root = server_dir or Path(__file__).resolve().parent.parent
    try:
        out = []
        for p in root.rglob("*.py"):
            rel = p.relative_to(root).parts
            if p.is_file() and not any(part == "__pycache__" or part.startswith(".") for part in rel):
                out.append("/".join(rel))
        return tuple(sorted(out))
    except OSError:
        return ()


CODE_WATCH_FILES: tuple[str, ...] = _discover_code_watch_files()
_FP_CACHE: dict[str, tuple[tuple[tuple[str, int, int, int], ...], str]] = {}


def code_fingerprint() -> str:
    server_dir = Path(__file__).resolve().parent.parent
    root_key = str(server_dir)
    dirs_stamp, rel_files = [], []
    try:
        for dp, dns, fns in os.walk(server_dir):
            dns[:] = sorted(d for d in dns if d != "__pycache__" and not d.startswith("."))
            st_d = os.stat(dp)
            rel_d = os.path.relpath(dp, server_dir)
            dirs_stamp.append((rel_d, st_d.st_ino, st_d.st_mtime_ns, len(fns)))
            for fn in sorted(fns):
                if fn.endswith(".py") and not fn.startswith("."):
                    rel_files.append(fn if rel_d == "." else f"{rel_d.replace(os.sep, '/')}/{fn}")
    except OSError:
        return ""
    if not rel_files:
        return ""
    rel_files.sort()
    stamps = list(dirs_stamp)
    for rel in rel_files:
        try:
            st = os.stat(server_dir / rel)
            stamps.append((rel, st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            continue
    key_tuple = tuple(stamps)
    if (hit := _FP_CACHE.get(root_key)) is not None and hit[0] == key_tuple:
        return hit[1]
    digest, found_any = hashlib.sha256(), False
    for rel in rel_files:
        p = server_dir / rel
        try:
            st = p.stat()
            digest.update(f"{rel}:{st.st_size}:{int(st.st_mtime)}".encode())
            digest.update(p.read_bytes())
            found_any = True
        except OSError:
            continue
    res = digest.hexdigest()[:16] if found_any else ""
    _FP_CACHE[root_key] = (key_tuple, res)
    return res


def find_restart_script() -> Path | None:
    cands = [CODE_ROOT / "cmd" / "main", Path("/var/apps") / APP_NAME / "cmd" / "main", APP_DEST.parent / "cmd" / "main", APP_DEST / "cmd" / "main"]
    if PKG_VAR:
        cands.append(PKG_VAR.parent / "cmd" / "main")
    for p in cands:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def version_check_detail() -> dict:
    candidates = []
    for path, miss in _probe_manifests():
        if miss:
            candidates.append((str(path), miss))
        else:
            try: candidates.append((str(path), _read_manifest_version(path) or "存在但未解析出版本"))
            except PermissionError: candidates.append((str(path), "权限不足"))
            except OSError as exc: candidates.append((str(path), type(exc).__name__))
    need_restart, found_ver = version_drift()
    return {"running_version": APP_VERSION, "found_version": found_ver or "(未读到)", "restart_required": need_restart, "candidates": candidates}


UI_DIR = next((c for c in (APP_ROOT / "ui", APP_DEST / "ui") if c.is_dir()), APP_ROOT / "ui")
_DATA_FALLBACK = Path("/tmp/fntools-dev")


def _appdata_for_root(root_str: str) -> Path | None:
    if root_str.startswith("/usr/local/apps"):
        return Path("/usr/local/apps/@appdata") / APP_NAME
    if root_str.startswith("/vol") and len(parts := root_str.split("/")) > 1 and parts[1].startswith("vol"):
        return Path("/") / parts[1] / "@appdata" / APP_NAME
    return None


def _installed_pkg_var() -> Path | None:
    cands: list[Path] = []
    if p := _appdata_for_root(str(Path(__file__).resolve().parent.parent.parent)):
        cands.append(p)
        if p.is_dir():
            return p
    link = Path("/var/apps") / APP_NAME
    if link.is_symlink():
        try:
            if p := _appdata_for_root(str(link.resolve())):
                cands.append(p)
        except OSError:
            pass
    return next((c for c in cands if c.is_dir()), cands[0] if cands else None)


_INST_VAR = _installed_pkg_var()
EXPECTED_DATA_ROOT = PKG_VAR or _INST_VAR or (Path("/vol1/@appdata") / APP_NAME)
DATA_ROOT = _first_writable(
    [PKG_VAR, _INST_VAR],
    _first_writable([Path("/vol1/@appdata") / APP_NAME, Path("/usr/local/apps/@appdata") / APP_NAME, Path("/tmp") / APP_NAME], _DATA_FALLBACK),
)
INSTALLED = PKG_VAR is not None or _INST_VAR is not None
DATA_ROOT_DRIFTED = bool(INSTALLED and DATA_ROOT != EXPECTED_DATA_ROOT)
try: DATA_READABLE = DATA_ROOT.is_dir() and os.access(DATA_ROOT, os.R_OK | os.W_OK)
except OSError: DATA_READABLE = False
try: DATA_DRIFT = EXPECTED_DATA_ROOT is not None and Path(str(EXPECTED_DATA_ROOT)) != Path(str(DATA_ROOT))
except (TypeError, ValueError): DATA_DRIFT = False

BACKUP_DIR, LOG_DIR = DATA_ROOT / "backups", DATA_ROOT / "logs"
CONFIG_FILE, STATE_FILE, PID_FILE = DATA_ROOT / "config.json", DATA_ROOT / "state.json", DATA_ROOT / "app.pid"
AUDIT_LOG, APP_LOG = LOG_DIR / "audit.log", LOG_DIR / "app.log"


def _parse_port(raw: str | None) -> int:
    try:
        return p if raw and 1 <= (p := int(raw)) <= 65535 else SERVER_PORT_DEFAULT
    except ValueError:
        return SERVER_PORT_DEFAULT


PORT = _parse_port(os.environ.get("TRIM_SERVICE_PORT"))


def ensure_dirs() -> None:
    if os.geteuid() == 0 and _is_under_tmp(DATA_ROOT) and not _ensure_safe_dir(DATA_ROOT):
        raise RuntimeError(f"拒绝使用不安全的临时数据目录：{DATA_ROOT}")
    for d in (DATA_ROOT, BACKUP_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)


def describe() -> dict:
    drift = version_check_detail()
    return {
        "app_name": APP_NAME, "app_version": APP_VERSION,
        "code_version": drift["found_version"], "restart_required": drift["restart_required"],
        "is_package": IS_PACKAGE, "installed": INSTALLED, "run_user": RUN_USER, "is_root": os.geteuid() == 0,
        "data_root": str(DATA_ROOT), "expected_data_root": str(EXPECTED_DATA_ROOT) if EXPECTED_DATA_ROOT else "",
        "data_readable": DATA_READABLE, "data_drift": DATA_DRIFT,
        "backup_dir": str(BACKUP_DIR), "log_dir": str(LOG_DIR), "app_dest": str(APP_DEST), "port": PORT,
    }
