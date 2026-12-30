"""配置与状态持久化（JSON 文件，原子写入与值校验）。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import env, fs as _fs
from .locking import STATE as _LOCK

STATE_LOCK = _LOCK


class StoreReadError(RuntimeError):
    pass


def _backup_path(path: Path) -> Path: return path.with_name(path.name + ".bak")


def _load(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise StoreReadError(f"读取 {path} 失败：{exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise StoreReadError(f"{path} 内容已损坏：{exc}") from exc
    if not isinstance(data, dict):
        raise StoreReadError(f"{path} 内容不是 JSON 对象")
    return data


def save_json_atomic(path: Path, data: dict, *, keep_backup: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if keep_backup and path.is_file():
        fd, tmp_bak = tempfile.mkstemp(dir=path.parent, prefix=".fntools-bak-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as out, path.open("rb") as src:
                out.write(src.read()); out.flush(); os.fsync(out.fileno())
            os.chmod(tmp_bak, path.stat().st_mode & 0o7777)
            os.replace(tmp_bak, _backup_path(path))
        finally:
            try: os.unlink(tmp_bak)
            except FileNotFoundError: pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".fntools-state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.flush(); os.fsync(out.fileno()); os.fchmod(out.fileno(), 0o600)
        os.replace(tmp, path)
        _fs.fsync_dir(path.parent)
    finally:
        try: os.unlink(tmp)
        except FileNotFoundError: pass


def parse_auth_toggle(value: Any) -> bool | None:
    if isinstance(value, bool): return value
    if isinstance(value, int) and value in (0, 1): return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "1"}: return True
        if norm in {"false", "0"}: return False
    return None


def auth_sentinel_path(config_path: Path) -> Path: return config_path.with_name(".auth_required")


def sync_auth_sentinel_file(config_path: Path, explicit_value: Any) -> None:
    if (parsed := parse_auth_toggle(explicit_value)) is None:
        return
    sentinel = auth_sentinel_path(config_path)
    if parsed:
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        if sentinel.is_symlink():
            sentinel.unlink()
        fd = os.open(sentinel, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            os.fchmod(out.fileno(), 0o600); out.write("1\n"); out.flush(); os.fsync(out.fileno())
    else:
        sentinel.unlink(missing_ok=True)
    _fs.fsync_dir(sentinel.parent)


def _fast_copy(obj: Any) -> Any:
    if isinstance(obj, dict): return {k: _fast_copy(v) for k, v in obj.items()}
    if isinstance(obj, list): return [_fast_copy(v) for v in obj]
    return obj


class Store:
    def __init__(self, path: Path, defaults: dict | None = None):
        self.path, self.defaults, self.read_error, self._reported = path, defaults or {}, "", ""
        self._cache_key: tuple[str, int, int, int, int, int] | None = None
        self._cache_data: dict | None = None

    def _stat_key(self) -> tuple[str, int, int, int, int, int] | None:
        try:
            st = os.stat(self.path)
            return (str(self.path), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        except OSError:
            return None

    def _read_cached_raw(self) -> dict | None:
        sk = self._stat_key()
        return self._cache_data if (sk is not None and sk == self._cache_key and self._cache_data is not None and not self.read_error) else None

    def _read_for_view(self) -> dict:
        try:
            if (hit := self._read_cached_raw()) is not None:
                return hit
            data = _load(self.path)
            self.read_error = ""
            sk2 = self._stat_key()
            self._cache_key, self._cache_data = sk2, (data if sk2 is not None else None)
            return data
        except StoreReadError as exc:
            self._cache_key = self._cache_data = None
            self.read_error = str(exc)
            try: fallback = _load(_backup_path(self.path))
            except StoreReadError: fallback = {}
            if self._reported != self.read_error:
                self._reported = self.read_error
                try:
                    from . import log as _log
                    _log.error(f"{exc}；已暂用{'备份 .bak' if fallback else '默认值'}，并拒绝覆盖原文件，请检查磁盘或手动修复", tag="store")
                except Exception: pass
            return fallback

    def _load_for_write(self) -> dict:
        data = _load(self.path)
        self.read_error = ""
        return data

    def _save(self, data: dict) -> None:
        parsed_auth = parse_auth_toggle(data.get("require_admin_token")) if (self.path.name == "config.json" and "require_admin_token" in data) else None
        if parsed_auth is True:
            sync_auth_sentinel_file(self.path, True)
        save_json_atomic(self.path, data, keep_backup=True)
        if parsed_auth is False:
            sync_auth_sentinel_file(self.path, False)
        sk = self._stat_key()
        self._cache_key, self._cache_data = sk, (_fast_copy(data) if sk is not None else None)

    def all(self) -> dict:
        if (data := self._read_cached_raw()) is None:
            with _LOCK:
                data = self._read_for_view()
        merged = _fast_copy(self.defaults)
        merged.update(_fast_copy(data))
        return merged

    def get(self, key: str, default: Any = None) -> Any:
        if "all" in self.__dict__:
            return self.all().get(key, default)
        if (data := self._read_cached_raw()) is None:
            with _LOCK:
                data = self._read_for_view()
        for src in (data, self.defaults):
            if key in src:
                v = src[key]
                return v if isinstance(v, (str, int, float, bool, type(None))) else _fast_copy(v)
        return default

    def set(self, key: str, value: Any) -> dict:
        with _LOCK:
            data = self._load_for_write(); data[key] = value; self._save(data)
        return self.all()

    def update(self, values: dict) -> dict:
        with _LOCK:
            data = self._load_for_write(); data.update(values); self._save(data)
        return self.all()

    def delete(self, key: str) -> dict:
        with _LOCK:
            data = self._load_for_write(); data.pop(key, None); self._save(data)
        return self.all()

    def mutate(self, updater: Any) -> dict:
        with _LOCK:
            data = self._load_for_write()
            merged = _fast_copy(self.defaults); merged.update(_fast_copy(data))
            if updater(merged, data) is not False:
                self._save(data)
            out = _fast_copy(self.defaults); out.update(_fast_copy(data))
            return out


CONFIG = Store(env.CONFIG_FILE, defaults={
    "emby_url": "http://192.168.1.100:8096", "emby_token": "",
    "media_base": "http://127.0.0.1:5666", "webhook_token": "",
    "sync_enabled": True, "poll_interval": 60,
    "image_types": ["Primary", "Backdrop", "Logo"], "sync_mode": "upload",
    "max_width": 2000, "first_run_mode": "baseline",
    "save_local_artist_jpg": True, "inject_web_button": True, "music_auto_fill_year": True, "sync_local_album_covers": False, "fold_combo_album_artists": False,
    "icon_cache_dir": "", "library_cover_interval": 600, "icon_local_dir": "",
    "docker_auto_detect_icons": True, "icon_index_auto_update": True,
    "auto_check_updates": True, "auto_install_updates": False, "update_proxy_url": "",
    "require_admin_token": True, "allowed_hosts": "", "log_level": "info",
})
STATE = Store(env.STATE_FILE, defaults={"patches": {}})


def patch_state(patch_id: str) -> dict:
    if "all" in STATE.__dict__:
        return STATE.all().get("patches", {}).get(patch_id, {})
    if (data := STATE._read_cached_raw()) is None:
        with _LOCK:
            data = STATE._read_for_view()
    for src in (data.get("patches"), STATE.defaults.get("patches")):
        if isinstance(src, dict) and patch_id in src:
            return dict(src[patch_id]) if isinstance(src[patch_id], dict) else {}
    return {}


def set_patch_state(patch_id: str, **kw) -> None:
    with _LOCK:
        data = STATE._load_for_write()
        data.setdefault("patches", {}).setdefault(patch_id, {}).update(kw)
        STATE._save(data)


def update_patch_mapping(patch_id: str, field: str, key: str, entry: Any) -> None:
    with _LOCK:
        data = STATE._load_for_write()
        mapping = data.setdefault("patches", {}).setdefault(patch_id, {}).setdefault(field, {})
        if entry is None: mapping.pop(key, None)
        else: mapping[key] = entry
        STATE._save(data)


def stored_auth_required() -> bool:
    try:
        data = _load(CONFIG.path)
    except StoreReadError:
        return True
    if "require_admin_token" in data:
        return parse_auth_toggle(data["require_admin_token"]) is not False
    return auth_sentinel_path(CONFIG.path).exists() or parse_auth_toggle(CONFIG.defaults.get("require_admin_token", True)) is not False


def _normalized_service_base(value: Any) -> str:
    base = str(value or "").strip()
    try:
        parts = urlsplit(base)
    except ValueError:
        return base
    return parts._replace(netloc=parts.netloc.lower(), path=parts.path.rstrip("/")).geturl() if (parts.netloc and "@" not in parts.netloc) else base


def effective_media_base(cfg: dict) -> str:
    return _normalized_service_base(str(cfg.get("media_base") or "").strip() or "http://127.0.0.1:5666")


def commit_discovered_media_token(probed_base: str, detected: str, *, expected_old_token: str = "") -> bool:
    token, target_base, expected = str(detected or "").strip(), _normalized_service_base(probed_base), str(expected_old_token or "").strip()
    if not token or not target_base:
        return False
    committed = False

    def _updater(merged: dict, raw_data: dict) -> bool:
        nonlocal committed
        if effective_media_base(merged) != target_base or str(merged.get("media_token") or "").strip() != expected:
            return False
        raw_data["media_token"] = token
        committed = True
        return True

    CONFIG.mutate(_updater)
    return committed


class ConfigValueError(ValueError):
    pass


CONFIG_WHITELIST: frozenset[str] = frozenset({
    "emby_url", "emby_token", "media_base", "media_token", "image_types", "sync_mode", "max_width", "poll_interval",
    "webhook_token", "sync_enabled", "first_run_mode", "tmdb_token", "tmdb_proxy_url", "poster_proxy_url", "assets_dir",
    "filter_crew", "fanart_token", "fanart_proxy_url", "save_local_artist_jpg", "inject_web_button", "music_auto_fill_year", "sync_local_album_covers", "fold_combo_album_artists",
    "icon_cache_dir", "icon_local_dir", "library_cover_interval", "music_auto_refresh_interval",
    "docker_auto_detect_icons", "icon_index_auto_update",
    "auto_check_updates", "auto_install_updates", "update_proxy_url",
})
SECRET_KEYS: frozenset[str] = frozenset({"emby_token", "media_token", "tmdb_token", "fanart_token", "webhook_token"})
ADDRESS_CREDENTIALS: dict[str, str] = {"emby_url": "emby_token", "media_base": "media_token"}


def mask_secret(value: str) -> str:
    if not value: return ""
    return "*" * len(value) if len(value) <= 8 else f"{value[:4]}{'*' * 8}{value[-4:]}"


def public_config(cfg: dict | None = None) -> dict:
    source, allowed, out = (CONFIG.all() if cfg is None else cfg), set(CONFIG.defaults) | CONFIG_WHITELIST | SECRET_KEYS, {}
    for k, v in source.items():
        if k not in allowed:
            continue
        if k in SECRET_KEYS and isinstance(v, str):
            out[k], out[f"{k}_set"] = mask_secret(v), bool(v)
        else:
            out[k] = v
    return out


def clear_credentials_for_new_address(updates: dict[str, Any], *, current_cfg: dict | None = None) -> list[str]:
    cfg, cleared = (current_cfg if current_cfg is not None else CONFIG.all()), []
    for addr_key, secret_key in ADDRESS_CREDENTIALS.items():
        if addr_key in updates and secret_key not in updates and cfg.get(secret_key) and _normalized_service_base(updates[addr_key]) != _normalized_service_base(cfg.get(addr_key)):
            updates[secret_key] = ""
            cleared.append(secret_key)
    return cleared


def update_config(values: dict[str, Any]) -> list[str]:
    if not values:
        return []
    updates, cleared = dict(values), []

    def apply(current: dict, raw: dict) -> None:
        cleared.extend(clear_credentials_for_new_address(updates, current_cfg=current))
        raw.update(updates)

    CONFIG.mutate(apply)
    return cleared


_IMAGE_TYPES = ("Primary", "Backdrop", "Logo", "Thumb", "Banner", "Art", "Disc", "Box")
_URL_KEYS = {"emby_url", "media_base", "tmdb_proxy_url", "fanart_proxy_url", "poster_proxy_url", "update_proxy_url"}
_PROXY_KEYS = {"tmdb_proxy_url", "fanart_proxy_url", "update_proxy_url"}
_PATH_KEYS = {"assets_dir", "icon_cache_dir", "icon_local_dir"}
_BOOL_KEYS = {k for k, v in CONFIG.defaults.items() if isinstance(v, bool)} | {"filter_crew"}
_INT_RANGES = {"poll_interval": (0, 86400), "max_width": (0, 10000), "library_cover_interval": (0, 7 * 86400), "music_auto_refresh_interval": (30, 86400)}
_ENUMS = {"sync_mode": ("upload",), "first_run_mode": ("baseline", "sync"), "log_level": ("debug", "info", "warn", "error")}
_LIST_ITEMS = {"image_types": _IMAGE_TYPES}
_TEXT_MAX, _TRUE, _FALSE = 4096, {"true", "1", "yes", "on"}, {"false", "0", "no", "off"}


def _plain_text(key: str, value: Any) -> str:
    if not isinstance(value, str): raise ConfigValueError(f"{key} 必须是字符串")
    if len(value) > _TEXT_MAX: raise ConfigValueError(f"{key} 过长")
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in value): raise ConfigValueError(f"{key} 不能包含换行或控制字符")
    return value


def coerce_config_value(key: str, value: Any) -> Any:
    if key in _BOOL_KEYS:
        if isinstance(value, bool): return value
        if isinstance(value, int) and value in (0, 1): return bool(value)
        if isinstance(value, str) and (low := value.strip().lower()) in _TRUE | _FALSE: return low in _TRUE
        raise ConfigValueError(f"{key} 必须是布尔值（true/false）")
    if key in _INT_RANGES:
        lo, hi = _INT_RANGES[key]
        num: int | None = None
        if not isinstance(value, bool):
            if isinstance(value, int): num = value
            elif isinstance(value, float) and value.is_integer(): num = int(value)
            elif isinstance(value, str) and (s := value.strip()) and (d := s[1:] if s.startswith("-") else s).isascii() and d.isdecimal():
                num = int(s)
        if num is None: raise ConfigValueError(f"{key} 必须是整数")
        if not lo <= num <= hi: raise ConfigValueError(f"{key} 必须在 {lo}–{hi} 之间")
        return num
    if key in _LIST_ITEMS:
        allowed = _LIST_ITEMS[key]
        if isinstance(value, str): value = [x.strip() for x in value.split(",") if x.strip()]
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ConfigValueError(f"{key} 必须是字符串列表")
        out: list[str] = []
        for item in value:
            if item not in allowed: raise ConfigValueError(f"{key} 含不支持的取值 {item!r}（可选：{', '.join(allowed)}）")
            if item not in out: out.append(item)
        return out
    if key in _ENUMS:
        text = _plain_text(key, value).strip().lower()
        if text not in _ENUMS[key]: raise ConfigValueError(f"{key} 只能是 {' / '.join(_ENUMS[key])}")
        return text
    if key in _URL_KEYS:
        if not (text := _plain_text(key, value).strip()): return ""
        try:
            p = urlsplit(text); _ = p.port
        except ValueError as exc:
            raise ConfigValueError(f"{key} 不是有效地址：{exc}") from None
        if p.scheme not in {"http", "https"} or not p.hostname: raise ConfigValueError(f"{key} 必须是 http:// 或 https:// 地址")
        if p.fragment or " " in text: raise ConfigValueError(f"{key} 不能包含空格或 # 片段")
        if key not in _PROXY_KEYS and (p.username or p.password): raise ConfigValueError(f"{key} 不能包含账号密码")
        if key in _PROXY_KEYS and (p.query or p.path not in {"", "/"} or p.port == 0): raise ConfigValueError(f"{key} 只能是「协议://[账号:密码@]主机:端口」形式的代理地址")
        return text
    if key in _PATH_KEYS:
        if not (text := _plain_text(key, value).strip()): return ""
        if not os.path.isabs(text) or ".." in Path(text).parts: raise ConfigValueError(f"{key} 必须是不含 .. 的绝对路径")
        return text
    if key == "allowed_hosts":
        text = _plain_text(key, ",".join(str(x) for x in value) if isinstance(value, list) else value).strip()
        for host in (h.strip() for h in text.split(",")):
            if host and not all(c.isalnum() or c in ".-_" for c in host):
                raise ConfigValueError(f"allowed_hosts 含非法主机名 {host!r}")
        return text
    if key in CONFIG.defaults or key in SECRET_KEYS:
        if isinstance(CONFIG.defaults.get(key, ""), str):
            return _plain_text(key, value).strip()
    return value
