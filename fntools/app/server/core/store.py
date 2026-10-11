"""配置与状态持久化（JSON 文件，原子写入）。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from . import env
from .locking import STATE as _LOCK



def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".fntools-state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


class Store:
    """带默认值合并的配置存储。"""

    def __init__(self, path: Path, defaults: dict | None = None):
        self.path = path
        self.defaults = defaults or {}

    def all(self) -> dict:
        with _LOCK:
            data = _load(self.path)
        merged = json.loads(json.dumps(self.defaults))
        merged.update(data)
        return merged

    def get(self, key: str, default: Any = None) -> Any:
        return self.all().get(key, default)

    def set(self, key: str, value: Any) -> dict:
        with _LOCK:
            data = _load(self.path)
            data[key] = value
            _save(self.path, data)
        return self.all()

    def update(self, values: dict) -> dict:
        with _LOCK:
            data = _load(self.path)
            data.update(values)
            _save(self.path, data)
        return self.all()

    def delete(self, key: str) -> dict:
        with _LOCK:
            data = _load(self.path)
            data.pop(key, None)
            _save(self.path, data)
        return self.all()


# 全局配置：面板与 CLI 的设置
CONFIG = Store(env.CONFIG_FILE, defaults={
    "emby_url": "http://192.168.1.100:8096",
    "emby_token": "",
    # 工具与影视同机运行，优先走回环地址（更快、不依赖局域网）
    "media_base": "http://127.0.0.1:5666",
    "media_host": "192.168.1.100",
    "webhook_token": "",
    "sync_enabled": True,
    "sync_images": ["Primary", "Backdrop", "Logo"],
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
    # 个人 NAS 默认直接使用面板；需要共享访问控制时可在本机配置中启用。
    "require_admin_token": False,
    # 免令牌模式下额外信任的访问域名（逗号分隔），IP 与本机主机名无需填写。
    "allowed_hosts": "",
    "log_level": "info",
})

# 运行状态：补丁启用情况等
STATE = Store(env.STATE_FILE, defaults={"patches": {}})


def patch_state(patch_id: str) -> dict:
    return STATE.get("patches", {}).get(patch_id, {})


def set_patch_state(patch_id: str, **kw) -> None:
    # 整个读-改-写必须共用一把锁，否则并发更新不同补丁时会丢状态。
    with _LOCK:
        data = _load(STATE.path)
        patches = data.setdefault("patches", {})
        cur = patches.setdefault(patch_id, {})
        cur.update(kw)
        _save(STATE.path, data)


def update_patch_mapping(patch_id: str, field: str, key: str, entry: Any) -> None:
    """Update one mapping entry without losing concurrent entries."""
    with _LOCK:
        data = _load(STATE.path)
        cur = data.setdefault("patches", {}).setdefault(patch_id, {})
        mapping = cur.setdefault(field, {})
        if entry is None:
            mapping.pop(key, None)
        else:
            mapping[key] = entry
        _save(STATE.path, data)
