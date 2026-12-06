"""配置与状态持久化（JSON 文件，原子写入）。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import env
from . import fs as _fs
from .locking import STATE as _LOCK

STATE_LOCK = _LOCK


class StoreReadError(RuntimeError):
    """配置/状态文件存在但读不出或解析失败。

    必须与「文件不存在」区分：把损坏或 EIO 当成空配置写回，会一次抹掉
    令牌、补丁状态与 initialized 标记（默认补丁随后会被重新自动启用）。
    """


def _backup_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def _load(path: Path) -> dict:
    """读取 JSON 对象。文件不存在返回 {}；读失败或内容损坏抛 StoreReadError。"""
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
    """原子写入 JSON 对象。keep_backup=True 时先把旧文件复制为 <name>.bak（最近一次可读版本）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if keep_backup and path.is_file():
        bak = _backup_path(path)
        fd, tmp_bak = tempfile.mkstemp(dir=path.parent, prefix=".fntools-bak-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as out, path.open("rb") as src:
                out.write(src.read())
                out.flush()
                os.fsync(out.fileno())
            os.chmod(tmp_bak, path.stat().st_mode & 0o7777)
            os.replace(tmp_bak, bak)
        finally:
            try:
                os.unlink(tmp_bak)
            except FileNotFoundError:
                pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".fntools-state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
            os.fchmod(out.fileno(), 0o600)
        os.replace(tmp, path)
        _fs.fsync_dir(path.parent)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def parse_auth_toggle(value: Any) -> bool | None:
    """严格解析 require_admin_token：合法 True/False 返回对应布尔值，畸形值返回 None。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "1"}:
            return True
        if norm in {"false", "0"}:
            return False
    return None


def auth_sentinel_path(config_path: Path) -> Path:
    return config_path.with_name(".auth_required")


def sync_auth_sentinel_file(config_path: Path, explicit_value: Any) -> None:
    """在 config.json 写入路径可靠同步 .auth_required 哨兵（开启前落盘，仅显式合法关闭时移除）。"""
    parsed = parse_auth_toggle(explicit_value)
    if parsed is None:
        return
    sentinel = auth_sentinel_path(config_path)
    if parsed:
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        if sentinel.is_symlink():
            sentinel.unlink()
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(sentinel, flags, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write("1\n")
            out.flush()
            os.fsync(out.fileno())
    else:
        sentinel.unlink(missing_ok=True)
    _fs.fsync_dir(sentinel.parent)


def _fast_copy(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _fast_copy(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fast_copy(v) for v in obj]
    return obj


class Store:
    """带默认值合并的配置存储。

    读失败时不当作空配置：读取接口退回最近一次的 .bak（再不行才用默认值）
    并记录 read_error；任何写入都会重新严格读取，读不出就拒绝覆盖原文件。
    """

    def __init__(self, path: Path, defaults: dict | None = None):
        self.path = path
        self.defaults = defaults or {}
        self.read_error = ""
        self._reported = ""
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
        if sk is not None and sk == self._cache_key and self._cache_data is not None and not self.read_error:
            return self._cache_data
        return None

    def _read_for_view(self) -> dict:
        try:
            sk = self._stat_key()
            if sk is not None and sk == self._cache_key and self._cache_data is not None and not self.read_error:
                return self._cache_data
            data = _load(self.path)
            self.read_error = ""
            sk2 = self._stat_key()
            self._cache_key = sk2
            self._cache_data = data if sk2 is not None else None
            return data
        except StoreReadError as exc:
            self._cache_key = None
            self._cache_data = None
            self.read_error = str(exc)
            fallback: dict = {}
            try:
                fallback = _load(_backup_path(self.path))
            except StoreReadError:
                pass
            if self._reported != self.read_error:
                self._reported = self.read_error
                try:
                    from . import log as _log
                    _log.error(f"{exc}；已暂用{'备份 .bak' if fallback else '默认值'}，"
                               "并拒绝覆盖原文件，请检查磁盘或手动修复", tag="store")
                except Exception:
                    pass
            return fallback

    def _load_for_write(self) -> dict:
        data = _load(self.path)       # 读失败直接抛出：拒绝用残缺数据覆盖
        self.read_error = ""
        return data

    def _save(self, data: dict) -> None:
        has_auth = self.path.name == "config.json" and "require_admin_token" in data
        parsed_auth = parse_auth_toggle(data.get("require_admin_token")) if has_auth else None
        # 开启令牌模式时先持久化哨兵，避免 config.json 随后丢失或首次请求前崩溃导致回退免令牌
        if parsed_auth is True:
            sync_auth_sentinel_file(self.path, True)
        save_json_atomic(self.path, data, keep_backup=True)
        if parsed_auth is False:
            sync_auth_sentinel_file(self.path, False)
        sk = self._stat_key()
        self._cache_key = sk
        self._cache_data = _fast_copy(data) if sk is not None else None

    def all(self) -> dict:
        data = self._read_cached_raw()
        if data is None:
            with _LOCK:
                data = self._read_for_view()
        merged = _fast_copy(self.defaults)
        merged.update(_fast_copy(data))
        return merged

    def get(self, key: str, default: Any = None) -> Any:
        if "all" in self.__dict__:
            return self.all().get(key, default)
        data = self._read_cached_raw()
        if data is None:
            with _LOCK:
                data = self._read_for_view()
        if key in data:
            v = data[key]
            return v if isinstance(v, (str, int, float, bool, type(None))) else _fast_copy(v)
        if key in self.defaults:
            v = self.defaults[key]
            return v if isinstance(v, (str, int, float, bool, type(None))) else _fast_copy(v)
        return default

    def set(self, key: str, value: Any) -> dict:
        with _LOCK:
            data = self._load_for_write()
            data[key] = value
            self._save(data)
        return self.all()

    def update(self, values: dict) -> dict:
        with _LOCK:
            data = self._load_for_write()
            data.update(values)
            self._save(data)
        return self.all()

    def delete(self, key: str) -> dict:
        with _LOCK:
            data = self._load_for_write()
            data.pop(key, None)
            self._save(data)
        return self.all()

    def mutate(self, updater: Any) -> dict:
        """在同一锁内原子完成读-改-写：updater(merged_view, raw_data) 返回 False 表示跳过保存。"""
        with _LOCK:
            data = self._load_for_write()
            merged = _fast_copy(self.defaults)
            merged.update(_fast_copy(data))
            should_save = updater(merged, data)
            if should_save is not False:
                self._save(data)
            out = _fast_copy(self.defaults)
            out.update(_fast_copy(data))
            return out


# 全局配置：面板与 CLI 的设置
CONFIG = Store(env.CONFIG_FILE, defaults={
    "emby_url": "http://192.168.1.100:8096",
    "emby_token": "",
    # 工具与影视同机运行，优先走回环地址（更快、不依赖局域网）
    "media_base": "http://127.0.0.1:5666",
    "webhook_token": "",
    "sync_enabled": True,
    # 轮询是同步的「主力」：不配 Webhook 也能自动同步。
    # 默认 60 秒；设为 0 可关闭（仅靠 Webhook 触发）。
    "poll_interval": 60,
    "image_types": ["Primary", "Backdrop", "Logo"],
    "sync_mode": "upload",
    "max_width": 2000,
    "first_run_mode": "baseline",
    "save_local_artist_jpg": True,
    "inject_web_button": True,
    # 飞牛音乐扫描完成后，自动从歌曲内嵌时间标签补齐新入库曲目的空缺年份
    "music_auto_fill_year": True,
    # Docker 图标库的本地缓存目录；留空则用数据目录下的 icon-cache。
    # 下载过一次后，面板里的图标全部命中本地，不再逐张联网。
    "icon_cache_dir": "",
    # 媒体库封面同步：检查间隔（秒，0 为关闭）
    "library_cover_interval": 600,
    # 自行下载的图标目录：把「图标名.png」放进去即可被直接使用（无需改名）。
    # 适合用下载工具批量抓图标库的场景；留空则用数据目录下的 icons-local。
    "icon_local_dir": "",
    # 自动识别自建 Docker 容器图标（LABEL 声明优先 + 本机 Web 端口 favicon 抓取兜底）
    "docker_auto_detect_icons": True,
    # 定期自动在线更新图标库索引（HD-Icons / Selfh.st / Dashboard Icons），无需升级应用即可获取新图标
    "icon_index_auto_update": True,
    # 默认启用管理员令牌鉴权（fail-closed）；仅在明确设为 false 时允许可信主机免密访问。
    "require_admin_token": True,
    # 免令牌模式下额外信任的访问域名（逗号分隔），IP 与本机主机名无需填写。
    "allowed_hosts": "",
    "log_level": "info",
})

# 运行状态：补丁启用情况等
STATE = Store(env.STATE_FILE, defaults={"patches": {}})


def patch_state(patch_id: str) -> dict:
    if "all" in STATE.__dict__:
        return STATE.all().get("patches", {}).get(patch_id, {})
    data = STATE._read_cached_raw()
    if data is None:
        with _LOCK:
            data = STATE._read_for_view()
    patches = data.get("patches")
    if isinstance(patches, dict) and patch_id in patches:
        entry = patches[patch_id]
        return dict(entry) if isinstance(entry, dict) else {}
    def_patches = STATE.defaults.get("patches")
    if isinstance(def_patches, dict) and patch_id in def_patches:
        entry = def_patches[patch_id]
        return dict(entry) if isinstance(entry, dict) else {}
    return {}


def set_patch_state(patch_id: str, **kw) -> None:
    # 整个读-改-写必须共用一把锁，否则并发更新不同补丁时会丢状态。
    with _LOCK:
        data = STATE._load_for_write()
        patches = data.setdefault("patches", {})
        cur = patches.setdefault(patch_id, {})
        cur.update(kw)
        STATE._save(data)


def update_patch_mapping(patch_id: str, field: str, key: str, entry: Any) -> None:
    """Update one mapping entry without losing concurrent entries."""
    with _LOCK:
        data = STATE._load_for_write()
        cur = data.setdefault("patches", {}).setdefault(patch_id, {})
        mapping = cur.setdefault(field, {})
        if entry is None:
            mapping.pop(key, None)
        else:
            mapping[key] = entry
        STATE._save(data)


def stored_auth_required() -> bool:
    """只读当前鉴权策略，配置不可读时要求令牌。"""
    try:
        data = _load(CONFIG.path)
    except StoreReadError:
        return True
    if "require_admin_token" in data:
        return parse_auth_toggle(data["require_admin_token"]) is not False
    return (auth_sentinel_path(CONFIG.path).exists()
            or parse_auth_toggle(CONFIG.defaults.get("require_admin_token", True)) is not False)


def _normalized_service_base(value: Any) -> str:
    base = str(value or "").strip()
    try:
        parts = urlsplit(base)
    except ValueError:
        return base
    if not parts.netloc or "@" in parts.netloc:
        return base
    return parts._replace(netloc=parts.netloc.lower(), path=parts.path.rstrip("/")).geturl()


def effective_media_base(cfg: dict) -> str:
    """归一化当前配置中实际生效的飞牛影视基地址（仅以 media_base 为准）。"""
    base = str(cfg.get("media_base") or "").strip() or "http://127.0.0.1:5666"
    return _normalized_service_base(base)


def commit_discovered_media_token(
    probed_base: str,
    detected: str,
    *,
    expected_old_token: str = "",
) -> bool:
    """原子提交自动发现的影视凭据：仅在有效地址与探测前旧凭据均未变化时落盘。"""
    token = str(detected or "").strip()
    target_base = _normalized_service_base(probed_base)
    expected = str(expected_old_token or "").strip()
    if not token or not target_base:
        return False
    committed = False

    def _updater(merged: dict, raw_data: dict) -> bool:
        nonlocal committed
        if effective_media_base(merged) != target_base:
            return False
        current = str(merged.get("media_token") or "").strip()
        if current != expected:
            return False
        raw_data["media_token"] = token
        committed = True
        return True

    CONFIG.mutate(_updater)
    return committed


# ---- 配置策略与值校验（面板 /api/config 与 CLI 共用的唯一权威来源）-------------
class ConfigValueError(ValueError):
    pass


#: 允许从面板直接修改的配置项白名单
CONFIG_WHITELIST: frozenset[str] = frozenset({
    "emby_url", "emby_token", "media_base", "media_token",
    "image_types", "sync_mode", "max_width", "poll_interval",
    "webhook_token", "sync_enabled", "first_run_mode", "tmdb_token",
    "tmdb_proxy_url", "poster_proxy_url", "assets_dir",
    "filter_crew", "fanart_token", "fanart_proxy_url",
    "save_local_artist_jpg", "inject_web_button", "music_auto_fill_year",
    "icon_cache_dir", "icon_local_dir", "library_cover_interval",
    "music_auto_refresh_interval", "docker_auto_detect_icons",
    "icon_index_auto_update",
})

#: 含凭据/令牌的敏感键（对外展示统一脱敏）
SECRET_KEYS: frozenset[str] = frozenset({
    "emby_token", "media_token", "tmdb_token", "fanart_token",
    "webhook_token",
})

#: 地址类配置 → 会随请求发往该地址的凭据；修改地址而未同次提供新凭据时自动清空旧凭据
ADDRESS_CREDENTIALS: dict[str, str] = {
    "emby_url": "emby_token",
    "media_base": "media_token",
}


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * 8}{value[-4:]}"


def public_config(cfg: dict | None = None) -> dict:
    source = CONFIG.all() if cfg is None else cfg
    allowed = set(CONFIG.defaults) | CONFIG_WHITELIST | SECRET_KEYS
    out: dict[str, Any] = {}
    for k, v in source.items():
        if k not in allowed:
            continue
        if k in SECRET_KEYS and isinstance(v, str):
            out[k] = mask_secret(v)
            out[f"{k}_set"] = bool(v)
        else:
            out[k] = v
    return out


def clear_credentials_for_new_address(
    updates: dict[str, Any], *, current_cfg: dict | None = None
) -> list[str]:
    """地址变了而同一请求没有给新凭据：清空旧凭据（就地写入 updates），返回被清的键。"""
    cfg = current_cfg if current_cfg is not None else CONFIG.all()

    cleared: list[str] = []
    for addr_key, secret_key in ADDRESS_CREDENTIALS.items():
        if addr_key not in updates:
            continue
        if _normalized_service_base(updates[addr_key]) == _normalized_service_base(cfg.get(addr_key)):
            continue
        if secret_key in updates:
            continue
        if cfg.get(secret_key):
            updates[secret_key] = ""
            cleared.append(secret_key)
    return cleared


def update_config(values: dict[str, Any]) -> list[str]:
    """在 STATE_LOCK 内用当前配置判断凭据是否应清空，并一次写入。"""
    if not values:
        return []
    updates = dict(values)
    cleared: list[str] = []

    def apply(current: dict, raw: dict) -> None:
        cleared.extend(clear_credentials_for_new_address(updates, current_cfg=current))
        raw.update(updates)

    CONFIG.mutate(apply)
    return cleared


#: 与 clients/emby.py 的 IMAGE_TYPES 保持一致（core 不反向依赖 clients）
_IMAGE_TYPES = ("Primary", "Backdrop", "Logo", "Thumb", "Banner", "Art", "Disc", "Box")
_URL_KEYS = {"emby_url", "media_base", "tmdb_proxy_url", "fanart_proxy_url",
             "poster_proxy_url"}
#: 出站代理只接受「协议://主机:端口」，与 TmdbClient/FanartClient 的约束一致
_PROXY_KEYS = {"tmdb_proxy_url", "fanart_proxy_url"}
_PATH_KEYS = {"assets_dir", "icon_cache_dir", "icon_local_dir"}
_BOOL_KEYS = {k for k, v in CONFIG.defaults.items() if isinstance(v, bool)} | {"filter_crew"}
_INT_RANGES = {
    "poll_interval": (0, 86400),
    "max_width": (0, 10000),
    "library_cover_interval": (0, 7 * 86400),
    "music_auto_refresh_interval": (30, 86400),
}
_ENUMS = {
    "sync_mode": ("upload",),
    "first_run_mode": ("baseline", "sync"),
    "log_level": ("debug", "info", "warn", "error"),
}
_LIST_ITEMS = {"image_types": _IMAGE_TYPES}
_TEXT_MAX = 4096
_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


def _plain_text(key: str, value: Any) -> str:
    if not isinstance(value, str):
        raise ConfigValueError(f"{key} 必须是字符串")
    if len(value) > _TEXT_MAX:
        raise ConfigValueError(f"{key} 过长")
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in value):
        raise ConfigValueError(f"{key} 不能包含换行或控制字符")
    return value


def coerce_config_value(key: str, value: Any) -> Any:
    """按默认配置的类型校验并转换配置值；字符串输入（CLI）会转换为 bool/int/list。

    未知键原样返回（是否接受由调用方决定），非法值抛 ConfigValueError。
    """
    if key in _BOOL_KEYS:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
            return value.strip().lower() in _TRUE
        raise ConfigValueError(f"{key} 必须是布尔值（true/false）")

    if key in _INT_RANGES:
        lo, hi = _INT_RANGES[key]
        number: int | None = None
        if isinstance(value, bool):
            number = None
        elif isinstance(value, int):
            number = value
        elif isinstance(value, float) and value.is_integer():
            number = int(value)
        elif isinstance(value, str):
            s = value.strip()
            if s and (s[1:] if s.startswith("-") else s).isascii() and (s[1:] if s.startswith("-") else s).isdecimal():
                number = int(s)
        if number is None:
            raise ConfigValueError(f"{key} 必须是整数")
        if not lo <= number <= hi:
            raise ConfigValueError(f"{key} 必须在 {lo}–{hi} 之间")
        return number

    if key in _LIST_ITEMS:
        allowed = _LIST_ITEMS[key]
        if isinstance(value, str):
            value = [x.strip() for x in value.split(",") if x.strip()]
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ConfigValueError(f"{key} 必须是字符串列表")
        out: list[str] = []
        for item in value:
            if item not in allowed:
                raise ConfigValueError(f"{key} 含不支持的取值 {item!r}（可选：{', '.join(allowed)}）")
            if item not in out:
                out.append(item)
        return out

    if key in _ENUMS:
        text = _plain_text(key, value).strip().lower()
        if text not in _ENUMS[key]:
            raise ConfigValueError(f"{key} 只能是 {' / '.join(_ENUMS[key])}")
        return text

    if key in _URL_KEYS:
        text = _plain_text(key, value).strip()
        if not text:
            return ""
        try:
            parsed = urlsplit(text)
            parsed.port  # noqa: B018 —— 触发非法端口的 ValueError
        except ValueError as exc:
            raise ConfigValueError(f"{key} 不是有效地址：{exc}") from None
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ConfigValueError(f"{key} 必须是 http:// 或 https:// 地址")
        if parsed.username or parsed.password or parsed.fragment or " " in text:
            raise ConfigValueError(f"{key} 不能包含账号密码、空格或 # 片段")
        if key in _PROXY_KEYS and (parsed.query or parsed.path not in {"", "/"}):
            raise ConfigValueError(f"{key} 只能是「协议://主机:端口」形式的代理地址")
        return text

    if key in _PATH_KEYS:
        text = _plain_text(key, value).strip()
        if not text:
            return ""
        if not os.path.isabs(text) or ".." in Path(text).parts:
            raise ConfigValueError(f"{key} 必须是不含 .. 的绝对路径")
        return text

    if key == "allowed_hosts":
        if isinstance(value, list):
            value = ",".join(str(x) for x in value)
        text = _plain_text(key, value).strip()
        for host in (h.strip() for h in text.split(",")):
            if host and not all(c.isalnum() or c in ".-_" for c in host):
                raise ConfigValueError(f"allowed_hosts 含非法主机名 {host!r}")
        return text

    if key in CONFIG.defaults or key in SECRET_KEYS or key in {"webhook_token"}:
        default = CONFIG.defaults.get(key, "")
        if isinstance(default, str):
            return _plain_text(key, value).strip()
    return value
