"""FnTools GitHub Releases 自动检查与安全原地升级。"""
from __future__ import annotations

import hmac
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from clients import http_ipv4, secure_download
from core import env, fs as _fs, locking, log as _log, store as _store

GITHUB_REPO = "CiaoBye/fntools"
RELEASE_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
ALLOWED_UPDATE_HOSTS = frozenset({
    "api.github.com", "github.com",
    "objects.githubusercontent.com", "release-assets.githubusercontent.com", "codeload.github.com",
})
CHECK_INTERVAL_SEC = 12 * 3600
ERROR_RETRY_INTERVAL_SEC = 3600
MAX_API_BYTES = 512 * 1024
MAX_FPK_BYTES = 24 * 1024 * 1024
INSTALL_STALE_SEC = 300

_LOCK = threading.Lock()
_APPLY_LOCK = threading.Lock()
_APPLYING = False
_VER_RE = re.compile(r"^\s*v?(\d+(?:\.\d+)*)")
_SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")


def _state_file() -> Path: return env.DATA_ROOT / "update-state.json"
def _upgrade_log() -> Path: return env.LOG_DIR / "upgrade.log"


def parse_version(raw: str) -> tuple[int, ...]:
    m = _VER_RE.match(str(raw or "").strip())
    return tuple(int(p) for p in m.group(1).split(".")) if m else ()


def is_newer_version(candidate: str, current: str | None = None) -> bool:
    cur = parse_version(env.APP_VERSION if current is None else current)
    cand = parse_version(candidate)
    if not cand or not cur:
        return False
    n = max(len(cur), len(cand))
    return cand + (0,) * (n - len(cand)) > cur + (0,) * (n - len(cur))


def can_self_update() -> tuple[bool, str]:
    if os.geteuid() != 0:
        return False, "当前非 root 运行环境，请从 GitHub Releases 手动下载安装"
    if not shutil.which("appcenter-cli"):
        return False, "未找到 appcenter-cli，请在飞牛应用中心手动安装"
    return True, ""


def _proxy_url() -> str:
    cfg = _store.CONFIG.all()
    return str(cfg.get("update_proxy_url") or cfg.get("tmdb_proxy_url") or "").strip()


def _load_state() -> dict[str, Any]:
    try:
        raw = _state_file().read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(patch: dict[str, Any]) -> dict[str, Any]:
    with _LOCK:
        cur = _load_state()
        cur.update(patch)
        try:
            _store.save_json_atomic(_state_file(), cur)
        except OSError as exc:
            _log.warn(f"保存更新状态失败：{exc}", tag="update")
        return cur


def _fetch_bytes(url: str, *, max_bytes: int, timeout: float = 15.0, accept: str = "*/*") -> bytes:
    return secure_download.download_image(
        url, allow_http=False, proxy_url=_proxy_url(), timeout=timeout,
        allowed_hosts=ALLOWED_UPDATE_HOSTS, require_png=False, allowed_mimes=None,
        max_bytes=max_bytes, user_agent=f"FnTools/{env.APP_VERSION}", accept=accept,
    )


def parse_release_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
        raise ValueError("未找到可用的正式 Release")
    tag = str(payload.get("tag_name") or "").strip()
    version = tag.lstrip("vV")
    if not parse_version(version):
        raise ValueError(f"Release 版本号无效：{tag or '(空)'}")
    fpk_url, fpk_size, fpk_digest, sha_url = "", 0, "", ""
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        dl = str(asset.get("browser_download_url") or "").strip()
        if not dl:
            continue
        if name == "fntools.fpk" or (not fpk_url and name.endswith(".fpk")):
            fpk_url, fpk_size = dl, int(asset.get("size") or 0)
            dig = str(asset.get("digest") or "").strip()
            if dig.lower().startswith("sha256:") and _SHA256_RE.fullmatch(dig.split(":", 1)[1].strip()):
                fpk_digest = dig.split(":", 1)[1].strip().lower()
        elif name in ("fntools.fpk.sha256", "SHA256SUMS", "sha256sums.txt"):
            sha_url = dl
    notes = str(payload.get("body") or "").strip()
    if len(notes) > 4000:
        notes = notes[:4000] + "\n…"
    return {
        "latest_version": version, "tag_name": tag,
        "release_url": str(payload.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/latest"),
        "published_at": str(payload.get("published_at") or ""),
        "release_notes": notes, "asset_url": fpk_url, "asset_size": fpk_size,
        "asset_digest": fpk_digest, "sha256_url": sha_url,
    }


def parse_sha256_text(text: str, filename: str = "fntools.fpk") -> str:
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    for ln in lines:
        if filename in ln and (m := _SHA256_RE.search(ln)):
            return m.group(1).lower()
    if len(lines) == 1 and (m := _SHA256_RE.search(lines[0])):
        return m.group(1).lower()
    return ""


def _parse_manifest_kv(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep and (key := k.strip()):
            out[key] = v.strip().strip("`")
    return out


def _safe_extract_tar_bytes(raw: bytes, dest: Path) -> None:
    dest_real = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
        for member in tf.getmembers():
            raw_name = member.name
            if raw_name in ("", ".", "./"):
                continue
            if member.islnk() or member.issym() or member.isdev() or member.isfifo():
                raise ValueError(f"安装包包含不允许的特殊文件：{raw_name}")
            parts = Path(raw_name).parts
            if raw_name.startswith("/") or Path(raw_name).is_absolute() or ".." in parts:
                raise ValueError(f"安装包包含越界路径：{raw_name}")
            name = raw_name
            while name.startswith("./"):
                name = name[2:]
            if not name:
                continue
            target = (dest_real / name).resolve()
            try:
                target.relative_to(dest_real)
            except ValueError as exc:
                raise ValueError(f"安装包路径逃逸：{member.name}") from exc
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise ValueError(f"无法读取包内文件：{member.name}")
                with src, target.open("wb") as out:
                    shutil.copyfileobj(src, out, 65536)
                os.chmod(target, (member.mode & 0o755) or 0o644)


def verify_and_stage_fpk(fpk_bytes: bytes, expected_sha256: str, expected_version: str) -> Path:
    if not expected_sha256 or not _SHA256_RE.fullmatch(expected_sha256):
        raise ValueError("缺少有效的 SHA-256 校验值，已拒绝安装")
    actual = _fs.sha256_bytes(fpk_bytes).lower()
    if not hmac.compare_digest(actual, expected_sha256.lower()):
        raise ValueError(f"安装包 SHA-256 校验失败（期望 {expected_sha256[:12]}…，实际 {actual[:12]}…）")
    stage = Path(tempfile.mkdtemp(prefix="fntools-upgrade-", dir="/tmp"))
    os.chmod(stage, 0o700)
    try:
        _safe_extract_tar_bytes(fpk_bytes, stage)
        manifest_path, app_tgz = stage / "manifest", stage / "app.tgz"
        if not manifest_path.is_file() or not app_tgz.is_file():
            raise ValueError("安装包结构不完整（缺少 manifest 或 app.tgz）")
        kv = _parse_manifest_kv(manifest_path.read_text(encoding="utf-8", errors="ignore"))
        if kv.get("appname") != env.APP_NAME:
            raise ValueError(f"安装包 appname 不匹配：{kv.get('appname') or '(空)'}")
        pkg_ver = kv.get("version", "").split()[0] if kv.get("version") else ""
        if pkg_ver != expected_version:
            raise ValueError(f"安装包版本与 Release 不一致：包内 {pkg_ver or '(空)'} ≠ {expected_version}")
        app_dir = stage / "app"
        app_dir.mkdir(mode=0o755, exist_ok=True)
        _safe_extract_tar_bytes(app_tgz.read_bytes(), app_dir)
        app_tgz.unlink()
        return stage
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _spawn_installer(stage: Path, target_version: str) -> None:
    script = stage / ".run-upgrade.sh"
    script.write_text(
        "#!/bin/bash\nset -u\n"
        'STAGE="$1"; STATE="$2"; VER="$3"; LOG="$4"\n'
        "sleep 1\n"
        'mkdir -p "$(dirname "$LOG")" 2>/dev/null || true\n'
        'echo "$(date \'+%Y-%m-%d %H:%M:%S\') [upgrade] 开始安装 FnTools v${VER}" >> "$LOG"\n'
        'cd "$STAGE" && appcenter-cli install-local -d "$STAGE" -a yes >> "$LOG" 2>&1\n'
        "RC=$?\n"
        'echo "$(date \'+%Y-%m-%d %H:%M:%S\') [upgrade] appcenter-cli 退出码: ${RC}" >> "$LOG"\n'
        'rm -rf -- "$STAGE"\n'
        'if [ "$RC" -ne 0 ]; then\n'
        '  python3 - "$STATE" "$VER" "$RC" <<\'PY\'\n'
        "import json, os, sys, time\n"
        "p, ver, rc = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "try: d = json.load(open(p, encoding='utf-8'))\n"
        "except Exception: d = {}\n"
        "d.update(phase='error', message='', error=f'安装失败（appcenter-cli 退出码 {rc}），详见 upgrade.log', failed_version=ver, updated_at=time.strftime('%Y-%m-%d %H:%M:%S'))\n"
        "tmp = p + '.tmp'\n"
        "with open(tmp, 'w', encoding='utf-8') as f: json.dump(d, f, ensure_ascii=False, indent=2)\n"
        "os.chmod(tmp, 0o600); os.replace(tmp, p)\n"
        "PY\nfi\nexit \"$RC\"\n",
        encoding="utf-8",
    )
    os.chmod(script, stat.S_IRWXU)
    args = ["/bin/bash", str(script), str(stage), str(_state_file()), target_version, str(_upgrade_log())]
    if sys_run := shutil.which("systemd-run"):
        unit = f"fntools-self-upgrade-{int(time.time())}"
        res = subprocess.run([sys_run, "--quiet", "--collect", f"--unit={unit}", *args],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15)
        if res.returncode == 0:
            return
        _log.warn(f"systemd-run 启动失败，回退 setsid：{(res.stderr or b'').decode('utf-8', 'ignore').strip()}", tag="update")
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def _is_repo_state(st: dict[str, Any]) -> bool:
    return st.get("repo") == GITHUB_REPO


def get_status() -> dict[str, Any]:
    st = _load_state()
    cur = env.APP_VERSION
    phase = str(st.get("phase") or "idle")
    target = str(st.get("target_version") or "")
    started_ts = float(st.get("apply_started_ts") or 0.0)
    if phase == "installing" and target and not is_newer_version(target, cur):
        st = _save_state({"repo": GITHUB_REPO, "phase": "idle", "message": f"已升级至 v{cur}", "error": "", "target_version": "", "last_upgraded_version": cur})
        phase = "idle"
    elif phase in ("downloading", "installing") and not _APPLYING and started_ts and (time.time() - started_ts) > INSTALL_STALE_SEC:
        st = _save_state({"phase": "error", "error": "上次升级超时未完成，可重试或查看 upgrade.log"})
        phase = "error"
    same_repo = _is_repo_state(st)
    latest = str(st.get("latest_version") or "") if same_repo else ""
    can_up, why_no = can_self_update()
    cfg = _store.CONFIG.all()
    has_up = bool(latest and is_newer_version(latest, cur))
    is_ahead = bool(latest and is_newer_version(cur, latest))
    raw_msg = str(st.get("message") or "") if (same_repo or phase != "idle") else ""
    if phase == "idle" and raw_msg.startswith("已升级至 v"):
        last_up = str(st.get("last_upgraded_version") or "")
        if (last_up and last_up != cur) or raw_msg != f"已升级至 v{cur}":
            raw_msg = ""
    return {
        "ok": True, "repo": GITHUB_REPO, "current_version": cur, "latest_version": latest,
        "has_update": has_up, "is_ahead": is_ahead,
        "tag_name": str(st.get("tag_name") or "") if same_repo else "",
        "published_at": str(st.get("published_at") or "") if same_repo else "",
        "release_url": (str(st.get("release_url") or "") if same_repo else "") or f"https://github.com/{GITHUB_REPO}/releases/latest",
        "release_notes": str(st.get("release_notes") or "") if same_repo else "",
        "asset_size": int(st.get("asset_size") or 0) if same_repo else 0,
        "has_asset": bool(same_repo and st.get("asset_url")),
        "checked_at": str(st.get("checked_at") or "") if same_repo else "",
        "phase": phase, "target_version": str(st.get("target_version") or "") if (same_repo or phase in ("downloading", "installing")) else "",
        "message": raw_msg,
        "error": str(st.get("error") or "") if (same_repo or phase == "error") else "",
        "can_self_update": can_up, "self_update_reason": why_no,
        "auto_check_updates": bool(cfg.get("auto_check_updates", True)),
        "auto_install_updates": bool(cfg.get("auto_install_updates", False)),
    }


def check_for_updates(*, silent: bool = False) -> dict[str, Any]:
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        raw = _fetch_bytes(RELEASE_API_URL, max_bytes=MAX_API_BYTES, timeout=15.0, accept="application/vnd.github+json")
        info = parse_release_payload(json.loads(raw.decode("utf-8")))
    except Exception as exc:
        err_txt = http_ipv4.sanitize_error_text(exc)
        is_404 = "HTTP 404" in err_txt
        msg = f"仓库 {GITHUB_REPO} 尚未发布正式 Release" if is_404 else f"检查更新失败：{err_txt}"
        if not silent:
            _log.warn(msg, tag="update")
        now_ts = time.time()
        st_cur = _load_state()
        same_repo = _is_repo_state(st_cur)
        fail_count = (int(st_cur.get("check_fail_count") or 0) + 1) if same_repo else 1
        retry_delay = CHECK_INTERVAL_SEC if is_404 else min(ERROR_RETRY_INTERVAL_SEC * (2 ** min(fail_count - 1, 4)), CHECK_INTERVAL_SEC)
        patch: dict[str, Any] = {
            "repo": GITHUB_REPO, "checked_at": now_str, "error": msg,
            "check_fail_count": fail_count, "retry_after_ts": now_ts + retry_delay,
        }
        if not same_repo:
            patch.update({"latest_version": "", "tag_name": "", "published_at": "", "release_url": "",
                          "release_notes": "", "asset_url": "", "asset_size": 0, "asset_digest": "",
                          "sha256_url": "", "checked_ts": 0.0})
        _save_state(patch)
        return {**get_status(), "ok": False, "error": msg}
    patch = {**info, "repo": GITHUB_REPO, "checked_at": now_str, "checked_ts": time.time(),
             "error": "", "check_fail_count": 0, "retry_after_ts": 0.0}
    if _load_state().get("phase") == "error":
        patch["phase"] = "idle"
    _save_state(patch)
    st = get_status()
    if st["has_update"]:
        _log.info(f"发现新版本 v{st['latest_version']}（当前 v{env.APP_VERSION}）", tag="update")
    return st


def _resolve_sha256(info: dict[str, Any]) -> str:
    if sha_url := str(info.get("sha256_url") or ""):
        txt = _fetch_bytes(sha_url, max_bytes=8192, timeout=15.0, accept="text/plain,*/*").decode("utf-8", "ignore")
        if parsed := parse_sha256_text(txt):
            return parsed
    return str(info.get("asset_digest") or "").strip().lower()


def _run_apply_worker(info: dict[str, Any], trigger: str) -> None:
    global _APPLYING
    target = str(info["latest_version"])
    try:
        _save_state({"phase": "downloading", "target_version": target, "message": f"正在下载 FnTools v{target} 并校验 SHA-256…", "error": "", "apply_started_ts": time.time()})
        expected_sha = _resolve_sha256(info)
        if not expected_sha:
            raise ValueError("该 Release 缺少 SHA-256 校验信息，已拒绝自动安装")
        fpk_bytes = _fetch_bytes(str(info["asset_url"]), max_bytes=MAX_FPK_BYTES, timeout=60.0, accept="application/octet-stream,*/*")
        _save_state({"message": f"下载完成（{len(fpk_bytes) // 1024} KB），正在校验与解包…"})
        stage = verify_and_stage_fpk(fpk_bytes, expected_sha, target)
        _save_state({"phase": "installing", "message": f"校验通过，正在安装 v{target} 并重启服务…", "apply_started_ts": time.time()})
        _log.info(f"触发自更新（{trigger}）：v{env.APP_VERSION} → v{target}", tag="update")
        _log.audit("app.update", result="ok", detail=f"trigger={trigger} from={env.APP_VERSION} to={target}")
        _spawn_installer(stage, target)
    except Exception as exc:
        safe_err = http_ipv4.sanitize_error_text(exc)
        msg = f"升级 v{target} 失败：{safe_err}"
        _log.error(msg, tag="update")
        _log.audit("app.update", result="error", detail=f"trigger={trigger} to={target} err={safe_err}")
        _save_state({"phase": "error", "message": "", "error": msg, "failed_version": target})
    finally:
        with _APPLY_LOCK:
            _APPLYING = False


def apply_update(*, trigger: str = "manual") -> dict[str, Any]:
    global _APPLYING
    can_up, why_no = can_self_update()
    if not can_up:
        return {**get_status(), "ok": False, "error": why_no}
    if locking.OPERATIONS.is_busy():
        return {**get_status(), "ok": False, "error": "当前有补丁操作正在执行，请稍后再升级"}
    with _APPLY_LOCK:
        if _APPLYING:
            return {**get_status(), "ok": False, "error": "升级任务已在运行中"}
        st = _load_state()
        if not _is_repo_state(st):
            return {**get_status(), "ok": False, "error": "更新源已变更，请先检查更新"}
        latest = str(st.get("latest_version") or "")
        if not latest or not is_newer_version(latest):
            return {**get_status(), "ok": False, "error": "当前已是最新版本，请先检查更新"}
        if not st.get("asset_url"):
            return {**get_status(), "ok": False, "error": "该版本未附带 fntools.fpk 安装包"}
        _APPLYING = True
    _save_state({"phase": "downloading", "target_version": latest, "message": f"准备下载 FnTools v{latest}…", "error": "", "apply_started_ts": time.time()})
    threading.Thread(target=_run_apply_worker, args=(dict(st), trigger), daemon=True, name="fntools-self-update").start()
    return get_status()


def update_loop(stop: threading.Event | None = None, *, initial_delay: float = 60.0, wake_interval: float = 1800.0) -> None:
    stop = stop or threading.Event()
    if stop.wait(initial_delay):
        return
    while not stop.is_set():
        try:
            cfg = _store.CONFIG.all()
            if cfg.get("auto_check_updates", True):
                st = _load_state()
                same_repo, now_ts = _is_repo_state(st), time.time()
                retry_after = float(st.get("retry_after_ts") or 0.0) if same_repo else 0.0
                stale = (not same_repo) or (now_ts - float(st.get("checked_ts") or 0.0) >= CHECK_INTERVAL_SEC)
                if stale and now_ts >= retry_after:
                    res = check_for_updates(silent=True)
                    if res.get("ok") and res.get("has_update") and cfg.get("auto_install_updates", False):
                        latest = str(res.get("latest_version") or "")
                        if latest and latest != str(_load_state().get("failed_version") or "") and can_self_update()[0]:
                            apply_update(trigger="auto")
        except Exception as exc:
            _log.warn(f"后台检查更新异常：{exc}", tag="update")
        if stop.wait(wake_interval):
            break
