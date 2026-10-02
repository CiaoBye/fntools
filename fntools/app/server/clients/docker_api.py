"""Docker 容器 / 镜像清单读取（只读）。

FnTools 以 root 常驻宿主机，直接读 Docker 的 unix socket 就够了，不需要
NaviCon 那样的 socket 代理容器。本模块**只做只读查询**，不调用任何写接口
（不 create / start / stop / rm），也不依赖 docker CLI。

fnOS 的 Docker 界面按「镜像 slug」构造图标地址 `/docker/images/<slug>.png`
（nginx: `location /docker/images { alias /usr/trim/var/dockermgr/resources/images; }`），
因此清单里一并算出 slug，供图标写入使用。
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import socket
from dataclasses import dataclass, field
from typing import Any

LOG = logging.getLogger("fntools.docker")

#: Docker daemon 的 unix socket（飞牛实测路径）
DEFAULT_DOCKER_SOCKET = "/var/run/docker.sock"
#: 单次请求超时：daemon 无响应时不要拖住面板
DOCKER_TIMEOUT = 8.0
#: 清单响应体积上限，防御异常大的 daemon 输出
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

_SLUG_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")


def image_slug(image: str) -> str:
    """把镜像名映射为 fnOS 原生图标文件名（不含扩展名）。

    规则与 NaviCon 真机验收结论一致：先去掉 digest 与 tag，再把 ``/`` 换成 ``_``。

        plexinc/pms-docker:latest   ->  plexinc_pms-docker
        postgres:16-alpine          ->  postgres
        ghcr.io/sagernet/sing-box:v1.9 -> ghcr.io_sagernet_sing-box

    镜像字段为 sha256 ID 或空时返回空串，由调用方回退到容器名。
    """
    if not image or not isinstance(image, str):
        return ""
    name = image.strip()
    if not name or name.startswith("sha256:"):
        return ""
    name = name.split("@", 1)[0]
    last_slash = name.rfind("/")
    last_colon = name.rfind(":")
    if last_colon > last_slash:
        name = name[:last_colon]
    if not name:
        return ""
    slug = name.replace("/", "_")
    slug = _SLUG_UNSAFE.sub("", slug)
    # 拒绝 "." / ".." 这类无法作为文件名的结果
    if not slug or slug in (".", ".."):
        return ""
    return slug


def safe_icon_stem(name: str) -> str:
    """把任意名称映射为安全的图标文件名主干（不含扩展名）。"""
    if not name or not isinstance(name, str):
        return ""
    stem = name.strip().rsplit("/", 1)[-1]
    if stem.lower().endswith(".png"):
        stem = stem[:-4]
    stem = _SLUG_UNSAFE.sub("", stem)
    if not stem or stem in (".", ".."):
        return ""
    return stem


class DockerUnavailable(RuntimeError):
    """Docker daemon 不可访问（socket 不存在、权限不足、未运行）。"""


class _UnixHTTPConnection(http.client.HTTPConnection):
    """把 http.client 接到 unix socket 上。"""

    def __init__(self, socket_path: str, timeout: float = DOCKER_TIMEOUT):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:  # type: ignore[override]
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


@dataclass
class ContainerInfo:
    """一个 Docker 容器的只读快照。"""

    id: str
    name: str
    image: str
    state: str = ""
    status: str = ""
    created: int = 0
    compose_project: str = ""
    compose_service: str = ""
    labels: dict[str, str] = field(default_factory=dict)

    @property
    def short_id(self) -> str:
        return self.id[:12]

    @property
    def slug(self) -> str:
        """fnOS 原生图标文件名主干（镜像 slug，缺失时回退容器名）。"""
        return image_slug(self.image) or safe_icon_stem(self.name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.short_id,
            "name": self.name,
            "image": self.image,
            "slug": self.slug,
            "state": self.state,
            "status": self.status,
            "created": self.created,
            "compose_project": self.compose_project,
            "compose_service": self.compose_service,
        }


class DockerClient:
    """极简 Docker API 客户端（只读）。"""

    def __init__(self, socket_path: str = DEFAULT_DOCKER_SOCKET,
                 timeout: float = DOCKER_TIMEOUT):
        self.socket_path = socket_path
        self.timeout = timeout

    # ---- 底层 ---------------------------------------------------------------
    def _get(self, path: str) -> Any:
        conn = _UnixHTTPConnection(self.socket_path, self.timeout)
        try:
            conn.request("GET", path, headers={"Host": "localhost",
                                               "Accept": "application/json"})
            resp = conn.getresponse()
            raw = resp.read(MAX_RESPONSE_BYTES)
            if resp.status == 404:
                raise DockerUnavailable(f"Docker API 不支持该端点：{path}")
            if resp.status >= 400:
                detail = raw[:200].decode("utf-8", "ignore")
                raise DockerUnavailable(
                    f"Docker API 返回 {resp.status}：{detail or path}")
            try:
                return json.loads(raw.decode("utf-8", "ignore"))
            except ValueError as exc:
                raise DockerUnavailable(f"Docker API 返回了非法 JSON：{exc}") from exc
        except (FileNotFoundError, ConnectionRefusedError, PermissionError) as exc:
            raise DockerUnavailable(
                f"无法连接 Docker socket（{self.socket_path}）：{exc}") from exc
        except (socket.timeout, TimeoutError) as exc:
            raise DockerUnavailable(f"Docker API 超时：{path}") from exc
        except OSError as exc:
            raise DockerUnavailable(f"Docker API 不可用：{exc}") from exc
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 关闭失败不应掩盖主流程结果
                pass

    # ---- 能力探测 -----------------------------------------------------------
    def ping(self) -> bool:
        try:
            self._get("/version")
            return True
        except DockerUnavailable as exc:
            LOG.debug("Docker ping 失败：%s", exc)
            return False

    # ---- 清单 ---------------------------------------------------------------
    def list_containers(self, *, all_containers: bool = True) -> list[ContainerInfo]:
        """列出容器（默认含已停止的）。"""
        query = "/containers/json?all=1" if all_containers else "/containers/json"
        raw = self._get(query)
        if not isinstance(raw, list):
            raise DockerUnavailable("Docker 容器清单格式异常")
        out: list[ContainerInfo] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            labels = item.get("Labels") or {}
            if not isinstance(labels, dict):
                labels = {}
            names = item.get("Names") or []
            name = ""
            if isinstance(names, list) and names:
                name = str(names[0]).lstrip("/")
            if not name:
                name = str(item.get("Id", ""))[:12]
            out.append(ContainerInfo(
                id=str(item.get("Id", "")),
                name=name,
                image=str(item.get("Image", "")),
                state=str(item.get("State", "")),
                status=str(item.get("Status", "")),
                created=int(item.get("Created") or 0),
                compose_project=str(labels.get("com.docker.compose.project", "")),
                compose_service=str(labels.get("com.docker.compose.service", "")),
                labels={str(k): str(v) for k, v in labels.items()},
            ))
        out.sort(key=lambda c: (c.compose_project.lower(), c.name.lower()))
        return out

    def list_images(self) -> list[dict[str, Any]]:
        """列出本地镜像（用于「本地镜像」视图与 slug 对照）。"""
        raw = self._get("/images/json")
        if not isinstance(raw, list):
            raise DockerUnavailable("Docker 镜像清单格式异常")
        out: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            tags = [str(t) for t in (item.get("RepoTags") or []) if t]
            primary = ""
            for tag in tags:
                if tag != "<none>:<none>":
                    primary = tag
                    break
            out.append({
                "id": str(item.get("Id", ""))[:12],
                "tags": tags,
                "primary_tag": primary,
                "slug": image_slug(primary),
                "size": int(item.get("Size") or 0),
            })
        out.sort(key=lambda i: i["primary_tag"].lower())
        return out
