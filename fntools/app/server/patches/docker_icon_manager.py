"""Docker 图标：给飞牛 Docker 界面里的容器换自定义图标。

背景（真机验证结论，fnOS 1.2.0701）：
  * 飞牛 Docker 界面按「镜像 slug」请求容器图标 `/docker/images/<slug>.png`；
  * nginx 的 `location /docker/images` 通过 alias 指向
    `/usr/trim/var/dockermgr/resources/images/`；
  * 因此**只要把 PNG 写到那个目录**，刷新 Docker 页面即可看到新图标，
    不需要重启任何服务、不改数据库、不碰 www 资源。

本补丁因此只做三件事：读容器清单、把选中的 PNG 原子写进图标目录、记录恢复点
以便随时还原。图标本体不随安装包分发（包里只有名称索引），选中时按需下载并
缓存到数据目录。

注意：图标是**用户数据**，不是补丁注入物。关闭本功能不会删除已设置的图标；
还原请在面板里显式执行「还原」。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from clients import secure_download
from clients.docker_api import DockerClient, DockerUnavailable, safe_icon_stem
from clients.icon_library import IconLibrary, IconLibraryError, is_png
from core import backup as _backup
from core import env as _env
from core import store as _store
from core import icon_recovery as _icon_recovery
from core.locking import operation_locked
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

LOG = logging.getLogger("fntools.dockericons")

PATCH_ID = "docker-icon-manager"

#: fnOS 原生容器图标目录（nginx `/docker/images` 的 alias 目标）
FNOS_ICONS_DIR = Path("/usr/trim/var/dockermgr/resources/images")
#: Docker daemon socket
DOCKER_SOCKET = Path("/var/run/docker.sock")
#: 内置图标索引
LIBRARY_INDEX = Path(__file__).resolve().parent.parent / "data" / "docker_icons.json"
#: 单张图标体积上限
MAX_ICON_BYTES = 5 * 1024 * 1024
#: 容器清单缓存时长（秒），避免面板每次刷新都打 Docker API
LIST_CACHE_TTL = 5.0
#: 默认图标源：HD-Icons（中文社区常用，尺寸统一、风格整齐）
DEFAULT_SOURCE = "hd"
#: 批量下载图标库时的并发数：太高会被图源限流，太低又太慢
CACHE_WORKERS = 6

#: 批量下载进度（进程内状态：面板刷新即可看到，不写状态文件避免频繁落盘）
_CACHE_JOB: dict[str, Any] = {
    "running": False, "source": DEFAULT_SOURCE, "total": 0, "done": 0, "failed": 0,
    "cached": 0, "started": 0.0, "finished": 0.0, "message": "",
}
_CACHE_LOCK = threading.Lock()


def _cache_snapshot() -> dict[str, Any]:
    with _CACHE_LOCK:
        return dict(_CACHE_JOB)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _probe_writable(path: Path) -> bool:
    """判断目标是否可写：目录链可能尚不存在，回退到最近的已存在祖先。"""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return probe.is_dir() and os.access(probe, os.W_OK)
    except OSError:
        return False


def _atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    """同目录临时文件 + os.replace 原子落盘。"""
    _backup.atomic_write(str(path), data, mode=mode)


@register
class DockerIconManager(Patch):
    meta = PatchMeta(
        id=PATCH_ID,
        group="docker",
        name="镜像图标",
        desc="按本地镜像换图标（图标是镜像级的，使用该镜像的容器会一起生效）："
             "内置高清图标库、支持上传与直链，写入前自动留恢复点，可随时还原。",
        version="1.0.0",
        mode="inject",
        risk="low",
        needs_root=True,
        default_enabled=True,
        requires_paths=[str(DOCKER_SOCKET)],
        docs="图标写入 /usr/trim/var/dockermgr/resources/images/<镜像slug>.png，"
             "这正是飞牛 Docker 界面 /docker/images/ 的 alias 目标。",
    )

    def __init__(self) -> None:
        self._list_cache: tuple[float, list] | None = None

    # ---- 内部工具 -----------------------------------------------------------
    @staticmethod
    def _icons_dir() -> Path:
        return FNOS_ICONS_DIR

    @staticmethod
    def _cache_dir() -> Path:
        """图标缓存目录：可在「设置」里改；留空则用数据目录下的 icon-cache。"""
        configured = str(_store.CONFIG.get("icon_cache_dir") or "").strip()
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_absolute():
                return candidate
        return Path(_env.DATA_ROOT) / "icon-cache"

    @staticmethod
    def _local_dir() -> Path:
        """用户自行下载图标的目录：把 `<图标名>.png` 放进去即可被直接使用。"""
        configured = str(_store.CONFIG.get("icon_local_dir") or "").strip()
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_absolute():
                return candidate
        return Path(_env.DATA_ROOT) / "icons-local"

    def _local_count(self) -> int:
        try:
            local_dir = self._local_dir()
            if not local_dir.is_dir():
                return 0
            return sum(1 for f in local_dir.glob("*.png") if f.is_file())
        except OSError:
            return 0

    def _cached_count(self, source: str = "") -> int:
        try:
            cache_dir = self._cache_dir()
            if not cache_dir.is_dir():
                return 0
            if source:
                return sum(1 for _ in cache_dir.glob(f"{source}__*.png"))
            return sum(1 for _ in cache_dir.glob("*.png"))
        except OSError:
            return 0

    def _library(self, ctx: PatchContext | None = None) -> IconLibrary:
        proxy = ""
        if ctx is not None:
            proxy = str(ctx.settings.get("poster_proxy_url")
                        or _store.CONFIG.get("poster_proxy_url") or "")
        return IconLibrary(self._cache_dir(), LIBRARY_INDEX, proxy_url=proxy,
                           local_dir=self._local_dir())

    @staticmethod
    def _docker() -> DockerClient:
        return DockerClient(str(DOCKER_SOCKET))

    def _containers(self, *, refresh: bool = False) -> list:
        now = time.time()
        if not refresh and self._list_cache and now - self._list_cache[0] < LIST_CACHE_TTL:
            return self._list_cache[1]
        items = self._docker().list_containers()
        self._list_cache = (now, items)
        return items

    @staticmethod
    def _assignments() -> dict[str, Any]:
        data = _store.patch_state(PATCH_ID).get("assignments")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _save_assignment(slug: str, entry: dict[str, Any] | None) -> None:
        _store.update_patch_mapping(PATCH_ID, "assignments", slug, entry)

    # ---- 生命周期 -----------------------------------------------------------
    def check(self, ctx: PatchContext) -> PatchStatus:
        if not DOCKER_SOCKET.exists():
            return PatchStatus(available=False, message="未找到 Docker socket，本机可能没有安装 Docker")
        icons_dir = self._icons_dir()
        try:
            # 图标是镜像级的：本地镜像数 >= 容器数，看镜像就够
            images = [i for i in self._docker().list_images() if i.get("slug")]
            containers = self._containers()
        except DockerUnavailable as exc:
            return PatchStatus(available=False, message=f"Docker 服务不可用：{exc}")
        assignments = self._assignments()
        cached = 0
        try:
            cache_dir = self._cache_dir()
            if cache_dir.is_dir():
                cached = sum(1 for _ in cache_dir.glob("*.png"))
        except OSError:
            cached = 0
        writable = _probe_writable(icons_dir)
        note = "" if writable else "图标目录不可写，请检查权限"
        return PatchStatus(
            available=True,
            enabled=bool(_store.patch_state(PATCH_ID).get("enabled")),
            healthy=None if writable else False,
            message=note or (f"{len(images)} 个本地镜像（{len(containers)} 个容器），"
                             f"已自定义 {len(assignments)} 个图标"),
            details={
                "images": len(images),
                "containers": len(containers),
                "assigned": len(assignments),
                "cached_icons": cached,
                "icons_dir": str(icons_dir),
                "icons_dir_exists": icons_dir.exists(),
                "writable": writable,
            },
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        actions: list[str] = []
        warnings: list[str] = []
        icons_dir = self._icons_dir()
        try:
            if not icons_dir.exists():
                icons_dir.mkdir(parents=True, exist_ok=True)
                actions.append(f"创建图标目录 {icons_dir}")
            else:
                actions.append(f"图标目录已存在 {icons_dir}")
        except OSError as exc:
            return ApplyResult(ok=False, message=f"无法创建图标目录：{exc}")
        try:
            self._cache_dir().mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            warnings.append(f"图标缓存目录不可写：{exc}")
        try:
            containers = self._containers(refresh=True)
            actions.append(f"已识别 {len(containers)} 个容器")
        except DockerUnavailable as exc:
            warnings.append(f"暂时读不到容器清单：{exc}")
        _store.set_patch_state(PATCH_ID, enabled=True)
        return ApplyResult(ok=True, message="Docker 图标功能已开启", actions=actions,
                           warnings=warnings)

    def revert(self, ctx: PatchContext) -> ApplyResult:
        # 图标属于用户数据：关闭功能只停用入口，不动已经换好的图标。
        _store.set_patch_state(PATCH_ID, enabled=False)
        assigned = len(self._assignments())
        return ApplyResult(
            ok=True,
            message=(f"已关闭入口；{assigned} 个自定义图标予以保留，"
                     "如需还原请在面板里执行「还原」" if assigned else "已关闭入口"),
        )

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        icons_dir = self._icons_dir()
        if not icons_dir.exists():
            return False, "图标目录不存在"
        try:
            probe = icons_dir / ".fntools-write-probe"
            probe.write_bytes(b"")
            probe.unlink(missing_ok=True)
        except OSError as exc:
            return False, f"图标目录不可写：{exc}"
        return True, ""

    # ---- 写入 ---------------------------------------------------------------
    @operation_locked
    def _write_icon(self, slug: str, data: bytes, *, container: str,
                    source: str, name: str) -> dict[str, Any]:
        """把图标原子写入 fnOS 图标目录，并留下可还原的恢复点。"""
        if not is_png(data):
            raise ValueError("图标内容不是 PNG 图片")
        if len(data) > MAX_ICON_BYTES:
            raise ValueError("图标不能超过 5 MB")
        raw = str(slug or "")
        # 明确拒绝任何路径成分：镜像 slug 永远不含分隔符，出现即视为异常输入。
        if not raw or "/" in raw or "\\" in raw or ".." in raw:
            raise ValueError("图标文件名不合法")
        stem = safe_icon_stem(raw)
        if not stem:
            raise ValueError("无法为该容器推导出合法的图标文件名")

        icons_dir = self._icons_dir()
        icons_dir.mkdir(parents=True, exist_ok=True)
        target = icons_dir / f"{stem}.png"
        if target.is_symlink():
            raise ValueError("目标图标文件是符号链接，出于安全考虑已拒绝覆盖")
        existed_before = target.exists()
        previous = self._assignments().get(stem) or {}

        mgr = _backup.BackupManager(PATCH_ID, reason=f"设置 Docker 图标：{container} -> {stem}.png")
        mgr.track(target)
        digest = _sha256(data)
        try:
            old_mode = (target.stat().st_mode & 0o777) if existed_before else 0o644
            _atomic_write(target, data, mode=old_mode)
            written = target.read_bytes()
            if _sha256(written) != digest:
                raise RuntimeError("写入后校验不一致")
            mgr.commit()
        except BaseException:
            try:
                mgr.rollback(force=True)
            except Exception:  # noqa: BLE001 - 回滚失败不应掩盖原始错误
                LOG.exception("图标写入失败后回滚也失败：%s", target)
            raise

        recovery = _icon_recovery.finish_write(PATCH_ID, target, previous, mgr)

        entry = {
            "container": container,
            "source": source,
            "name": name,
            "file": target.name,
            "sha256": digest,
            "at": int(time.time()),
            "existed_before": recovery.items[0].existed,
            "backup_id": recovery.backup_id,
        }
        self._save_assignment(stem, entry)
        return entry

    @operation_locked
    def _restore_slugs(self, slugs: list[str]) -> dict[str, Any]:
        """按记录还原指定 slug；漂移的文件默认跳过（不覆盖外部改动）。"""
        assignments = self._assignments()
        results: list[dict[str, Any]] = []
        done: list[str] = []
        for slug in slugs:
            entry = assignments.get(slug)
            if not entry:
                results.append({"slug": slug, "status": "skipped", "message": "没有该图标的记录"})
                continue
            stem = safe_icon_stem(slug)
            if not stem or stem != slug or entry.get("file", f"{slug}.png") != f"{slug}.png":
                results.append({"slug": slug, "status": "failed", "message": "图标记录路径不合法"})
                continue
            target = self._icons_dir() / f"{slug}.png"
            if target.is_symlink():
                results.append({"slug": slug, "status": "skipped", "message": "目标为符号链接，未修改"})
                continue
            record = _icon_recovery.normalize(PATCH_ID, target, entry)
            if record is not None:
                if record.backup_id != entry.get("backup_id"):
                    entry = {**entry, "backup_id": record.backup_id,
                             "existed_before": record.items[0].existed}
                    self._save_assignment(slug, entry)
                mgr = _backup.BackupManager.__new__(_backup.BackupManager)
                mgr.record = record
                mgr._counter = 0
                res = mgr.rollback(force=False)
                skipped = res.get("skipped") or []
                errors = res.get("errors") or []
                if errors:
                    results.append({"slug": slug, "status": "failed",
                                    "message": "; ".join(str(e) for e in errors)})
                    continue
                if skipped:
                    results.append({"slug": slug, "status": "skipped",
                                    "message": "文件已被外部修改，未覆盖"})
                    continue
                results.append({"slug": slug, "status": "restored", "message": "已还原"})
                done.append(slug)
                continue
            # A missing backup must never turn an originally existing icon
            # into a disposable file. Legacy entries without this flag are unsafe.
            if entry.get("existed_before") is not False:
                results.append({"slug": slug, "status": "skipped",
                                "message": "原图恢复点缺失，已保留当前图标"})
                continue
            # 明确属于新增：仅在内容仍是当初写入的那份时才删除
            try:
                if target.exists():
                    if _sha256(target.read_bytes()) == entry.get("sha256"):
                        target.unlink()
                        results.append({"slug": slug, "status": "removed",
                                        "message": "已删除自定义图标"})
                        done.append(slug)
                    else:
                        results.append({"slug": slug, "status": "skipped",
                                        "message": "文件已被外部修改，未删除"})
                else:
                    results.append({"slug": slug, "status": "missing",
                                    "message": "文件已不存在"})
                    done.append(slug)
            except OSError as exc:
                results.append({"slug": slug, "status": "failed", "message": str(exc)})
        for slug in done:
            self._save_assignment(slug, None)
        return {"results": results, "restored": len(done)}

    # ---- HTTP 接口 ----------------------------------------------------------
    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        route = (path or "/").split("?")[0].rstrip("/") or "/"
        try:
            if route == "/status" and method == "GET":
                return self._api_status()
            if route == "/containers" and method == "GET":
                return self._api_containers(str(body.get("filter") or ""))
            if route == "/images" and method == "GET":
                return self._api_images(str(body.get("filter") or ""))
            if route == "/library" and method == "GET":
                return self._api_library(body)
            if route == "/cache-status" and method == "GET":
                return 200, self.cache_status()
            if route == "/cache-all" and method == "POST":
                return 200, self.start_cache_all(str(body.get("source") or DEFAULT_SOURCE))
            if route == "/assign" and method == "POST":
                return self._api_assign(body)
            if route == "/upload" and method == "POST":
                return self._api_upload(body)
            if route == "/from-url" and method == "POST":
                return self._api_from_url(body)
            if route == "/auto-plan" and method == "POST":
                return self._api_auto_plan(body)
            if route == "/restore" and method == "POST":
                return self._api_restore(body)
            return None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except IconLibraryError as exc:
            return 502, {"error": str(exc)}
        except DockerUnavailable as exc:
            return 503, {"error": f"Docker 不可用：{exc}"}
        except Exception as exc:  # noqa: BLE001 - 面板需要看到失败原因
            LOG.exception("Docker 图标接口失败：%s", route)
            return 500, {"error": f"操作失败：{exc}"}

    def _api_status(self) -> tuple[int, Any]:
        icons_dir = self._icons_dir()
        writable = _probe_writable(icons_dir)
        lib = self._library()
        assignments = self._assignments()
        cached = 0
        try:
            cache_dir = self._cache_dir()
            cached = sum(1 for _ in cache_dir.glob("*.png")) if cache_dir.is_dir() else 0
        except OSError:
            cached = 0
        return 200, {
            "icons_dir": str(icons_dir),
            "icons_dir_exists": icons_dir.exists(),
            "writable": writable,
            "docker_socket": str(DOCKER_SOCKET),
            "docker_available": DOCKER_SOCKET.exists(),
            "icon_url_prefix": "/docker/images/",
            "assigned": len(assignments),
            "cached_icons": cached,
            "library": {
                "dash": len(lib.names("dash")),
                "hd": len(lib.names("hd")),
                "aliases": len(lib.index().get("aliases") or {}),
            },
        }

    def _api_containers(self, flt: str = "") -> tuple[int, Any]:
        containers = self._containers(refresh=True)
        assignments = self._assignments()
        # 同一镜像 slug 会被多个容器共享 -> 换图标会一起生效，必须提示
        by_slug: dict[str, list[str]] = {}
        for c in containers:
            if c.slug:
                by_slug.setdefault(c.slug, []).append(c.name)
        out = []
        needle = flt.strip().lower()
        for c in containers:
            if needle and needle not in c.name.lower() and needle not in c.image.lower():
                continue
            entry = assignments.get(c.slug) or {}
            target = self._icons_dir() / f"{c.slug}.png" if c.slug else None
            out.append({
                **c.to_dict(),
                "icon": {
                    "assigned": bool(entry),
                    "source": entry.get("source", ""),
                    "name": entry.get("name", ""),
                    "file": entry.get("file", ""),
                    "at": entry.get("at", 0),
                    "exists": bool(target and target.exists()),
                    # 文件在、但不是本工具写入的（手动放进来的、或更早版本留下的）：
                    # 面板如实显示为「外部」，避免显示成「默认」但图标其实是自定义的。
                    "external": bool(target and target.exists() and not entry),
                },
                "shared_with": [n for n in by_slug.get(c.slug, []) if n != c.name],
            })
        return 200, {
            "containers": out,
            "total": len(containers),
            "assigned": len(assignments),
        }

    def _api_images(self, flt: str = "") -> tuple[int, Any]:
        """本地镜像清单。

        图标按「镜像 slug」存放，容器与本地镜像共用同一个文件，所以这里给出的
        就是容器视图里同一个对象；区别在于**没有容器在跑的镜像也能设置图标**
        （用户常给「备好了但还没启动」的镜像先配好图）。
        """
        images = self._docker().list_images()
        assignments = self._assignments()
        containers = self._containers()
        used_by: dict[str, list[str]] = {}
        for c in containers:
            if c.slug:
                used_by.setdefault(c.slug, []).append(c.name)
        icons_dir = self._icons_dir()
        needle = flt.strip().lower()
        out: list[dict[str, Any]] = []
        skipped = 0
        for img in images:
            slug = img.get("slug") or ""
            if not slug:
                # 悬空镜像（<none>:<none>）没有可用的文件名，跳过但计数
                skipped += 1
                continue
            tag = img.get("primary_tag") or (img.get("tags") or [""])[0]
            if needle and needle not in tag.lower() and needle not in slug.lower():
                continue
            entry = assignments.get(slug) or {}
            target = icons_dir / f"{slug}.png"
            out.append({
                "id": img.get("id", ""),
                "slug": slug,
                "tag": tag,
                "tags": img.get("tags") or [],
                "size": img.get("size", 0),
                "used_by": used_by.get(slug, []),
                "icon": {
                    "assigned": bool(entry),
                    "source": entry.get("source", ""),
                    "name": entry.get("name", ""),
                    "file": entry.get("file", ""),
                    "at": entry.get("at", 0),
                    "exists": target.exists(),
                    "external": bool(target.exists() and not entry),
                },
            })
        out.sort(key=lambda i: (i["tag"] or "").lower())
        return 200, {
            "images": out,
            "total": len(out),
            "skipped": skipped,
            "assigned": len(assignments),
        }

    def _api_library(self, body: dict) -> tuple[int, Any]:
        lib = self._library()
        result = lib.search(
            query=str(body.get("q") or ""),
            source=str(body.get("source") or DEFAULT_SOURCE),
            page=int(body.get("page") or 1),
            limit=int(body.get("limit") or 60),
        )
        # 顺带回报缓存情况，面板据此显示「已缓存 x/y」与下载入口
        result["cache"] = {
            "cached": self._cached_count(DEFAULT_SOURCE),
            "total": len(lib.names(DEFAULT_SOURCE)),
            "dir": str(self._cache_dir()),
        }
        return 200, result

    def _resolve_payload(self, body: dict) -> tuple[bytes, str, str, str]:
        """从请求体取出 (图标字节, 容器名, slug, 图标名)。

        三种来源：图标库（source+name）、上传（image_base64）、直链（url）。
        """
        container = str(body.get("container") or "").strip()
        slug = safe_icon_stem(str(body.get("slug") or ""))
        source = str(body.get("source") or "").strip()
        name = str(body.get("name") or "").strip()

        if not slug:
            # 允许只给容器名，由服务端推导 slug
            matched = next((c for c in self._containers() if c.name == container), None)
            if matched is None:
                raise ValueError("请指定容器或图标文件名")
            slug = matched.slug
            container = container or matched.name
        if not slug:
            raise ValueError("该容器无法推导出图标文件名")
        if not container:
            container = slug

        if body.get("image_base64"):
            raw = str(body["image_base64"])
            if raw.startswith("data:"):
                _, _, raw = raw.partition(",")
            try:
                data = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("图标 base64 无法解码") from exc
            return data, container, slug, name or container
        if body.get("url"):
            proxy = str(_store.CONFIG.get("poster_proxy_url") or "")
            data = secure_download.download_image(str(body["url"]), proxy_url=proxy)
            return data, container, slug, name or Path(str(body["url"])).name
        if source and name:
            lib = self._library()
            data = lib.ensure_cached(source, name).read_bytes()
            return data, container, slug, name
        raise ValueError("请提供图标库条目、上传内容或图片直链")

    def _api_assign(self, body: dict) -> tuple[int, Any]:
        data, container, slug, name = self._resolve_payload(body)
        entry = self._write_icon(slug, data, container=container,
                                 source=str(body.get("source") or "upload"), name=name)
        shared = [c.name for c in self._containers() if c.slug == slug and c.name != container]
        return 200, {
            "ok": True,
            "slug": slug,
            "file": entry["file"],
            "sha256": entry["sha256"],
            "container": container,
            "shared_with": shared,
            "message": (f"已应用，{len(shared)} 个共享同一镜像的容器会一起变化"
                        if shared else "已应用，刷新飞牛 Docker 页面即可看到"),
        }

    def _api_upload(self, body: dict) -> tuple[int, Any]:
        if not body.get("image_base64"):
            raise ValueError("缺少上传内容")
        return self._api_assign(body)

    def _api_from_url(self, body: dict) -> tuple[int, Any]:
        if not body.get("url"):
            raise ValueError("缺少图片直链")
        return self._api_assign(body)

    def _api_auto_plan(self, body: dict) -> tuple[int, Any]:
        """为还没有自定义图标的**镜像**生成匹配计划（不写盘）。

        按镜像而不是按容器：图标文件本来就是镜像级的，一个镜像可能对应多个容器，
        按容器算会得到重复条目，按镜像算正好一个镜像一次。
        """
        lib = self._library()
        images = self._docker().list_images()
        assignments = self._assignments()
        only_missing = bool(body.get("only_missing", True))
        plan: list[dict[str, Any]] = []
        for img in images:
            slug = img.get("slug") or ""
            if not slug or (only_missing and slug in assignments):
                continue
            tag = img.get("primary_tag") or ""
            repo = tag.split(":")[0] if tag else slug
            short = repo.split("/")[-1]
            match = lib.auto_match([h for h in (short, slug, repo) if h],
                                   source=DEFAULT_SOURCE)
            plan.append({
                "slug": slug,
                "image": tag or slug,
                "match": ({"source": match[0], "name": match[1],
                           "label": lib.label_of(match[0], match[1])} if match else None),
            })
        return 200, {"plan": plan, "matched": sum(1 for p in plan if p["match"])}

    def _api_restore(self, body: dict) -> tuple[int, Any]:
        slug = safe_icon_stem(str(body.get("slug") or ""))
        if slug:
            return 200, self._restore_slugs([slug])
        if not body.get("all"):
            raise ValueError("请指定要还原的图标，或显式传入 all")
        slugs = list(self._assignments().keys())
        if not slugs:
            return 200, {"results": [], "restored": 0}
        return 200, self._restore_slugs(slugs)

    # ---- 缩略图（供 server.py 的图片端点调用） --------------------------------
    def icon_bytes(self, source: str, name: str) -> bytes | None:
        """返回图标字节（本地缓存优先，未命中则下载并缓存）。

        浏览器端直连 GitHub 在国内并不可靠，因此预览统一走本机代理：
        只有 NAS 需要外网，之后长期命中本地缓存。
        """
        src = source if source in self._library().sources() else DEFAULT_SOURCE
        try:
            return self._library().ensure_cached(src, name).read_bytes()
        except (IconLibraryError, OSError) as exc:
            LOG.info("缩略图不可用 %s/%s：%s", src, name, exc)
            return None

    # ---- 图标库本地化 --------------------------------------------------------
    def cache_status(self) -> dict[str, Any]:
        """批量下载进度 + 各源缓存情况。"""
        lib = self._library()
        job = _cache_snapshot()
        totals = {src: len(lib.names(src)) for src in lib.sources()}
        cached = {src: self._cached_count(src) for src in lib.sources()}
        local_count = self._local_count()
        job.update({
            "library": totals,
            "cached_by_source": cached,
            "cached_total": sum(cached.values()) + local_count,
            "local_count": local_count,
            "local_dir": str(self._local_dir()),
            "cache_dir": str(self._cache_dir()),
            "default_source": DEFAULT_SOURCE,
        })
        elapsed = 0.0
        if job["running"] and job["started"]:
            elapsed = time.time() - job["started"]
        elif job["finished"] and job["started"]:
            elapsed = job["finished"] - job["started"]
        job["elapsed"] = round(elapsed, 1)
        return job

    def start_cache_all(self, source: str = DEFAULT_SOURCE) -> dict[str, Any]:
        """把整个图标库下载到本地（后台线程，可重复调用；已在跑则直接返回进度）。"""
        src = source if source in self._library().sources() else DEFAULT_SOURCE
        # 注意：_CACHE_LOCK 是普通锁，持锁期间**不能**调用 cache_status()
        # （它内部会再取同一把锁），否则重复点击会把这一个请求线程永久卡死。
        with _CACHE_LOCK:
            already_running = bool(_CACHE_JOB["running"])
            if not already_running:
                total = len(self._library().names(src))
                _CACHE_JOB.update({
                    "running": True, "source": src, "total": total, "done": 0,
                    "failed": 0, "started": time.time(), "finished": 0.0, "message": "",
                })
        if already_running:
            return self.cache_status()
        threading.Thread(target=self._cache_worker, args=(src,), daemon=True).start()
        return self.cache_status()

    def _cache_worker(self, source: str) -> None:
        """并发拉取；已缓存的直接跳过，因此可以随时中断再点一次继续。"""
        lib = self._library()
        names = lib.names(source)

        def fetch(name: str) -> bool:
            try:
                # 用户自己放进去的图标也算「已有」，不重复下载
                if lib.local_path(name) or lib.cache_path(source, name).exists():
                    return True
                lib.ensure_cached(source, name)
                return True
            except (IconLibraryError, OSError, ValueError) as exc:
                LOG.debug("图标缓存失败 %s/%s：%s", source, name, exc)
                return False

        try:
            with ThreadPoolExecutor(max_workers=CACHE_WORKERS) as pool:
                for ok in pool.map(fetch, names):
                    with _CACHE_LOCK:
                        _CACHE_JOB["done"] += 1
                        if not ok:
                            _CACHE_JOB["failed"] += 1
        except Exception as exc:  # noqa: BLE001 - 后台任务不能把异常抛给请求线程
            LOG.exception("图标库批量下载失败")
            with _CACHE_LOCK:
                _CACHE_JOB["message"] = f"下载中断：{exc}"
        finally:
            with _CACHE_LOCK:
                _CACHE_JOB["running"] = False
                _CACHE_JOB["finished"] = time.time()
                if not _CACHE_JOB["message"]:
                    failed = _CACHE_JOB["failed"]
                    _CACHE_JOB["message"] = (
                        f"完成：{_CACHE_JOB['done'] - failed} 个可用"
                        + (f"，{failed} 个失败" if failed else ""))
