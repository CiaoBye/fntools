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
import io
import json
import logging
import re
import select
import socket
import tarfile
import threading
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterator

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

    未实机验证的两种情形（本机没有对应镜像，飞牛实际规则未知，暂不改动）：
      * 带端口的私有仓库 ``reg:5000/a/b:tag`` 目前得到 ``reg5000_a_b``（冒号被丢弃）；
      * 镜像字段为 ``sha256:...`` 时回退到容器名（见 ContainerInfo.slug）。
    若将来拿到飞牛在这两种情形下实际请求的 ``/docker/images/<slug>.png``，再据此修正。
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


class _EventSocketReader(io.RawIOBase):
    """在 HTTP 分块解码层下轮询，空闲时保留缓冲的部分响应。"""

    def __init__(self, stop: threading.Event, poll_timeout: float):
        super().__init__()
        self._stop = stop
        self._poll_timeout_ms = max(1, int(poll_timeout * 1000))
        self._poller = select.poll()
        self._source: socket.SocketIO | None = None
        self.streaming = False

    def response(self, sock: socket.socket, *args, **kwargs) -> http.client.HTTPResponse:
        self._source = sock.makefile("rb", buffering=0)
        self._poller.register(self._source, select.POLLIN)
        return http.client.HTTPResponse(self, *args, **kwargs)

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        source = self._source
        assert source is not None
        if not self.streaming:
            return source.readinto(buffer)
        while not self._stop.is_set():
            if self._poller.poll(self._poll_timeout_ms) and not self._stop.is_set():
                return source.readinto(buffer)
        return 0

    def close(self) -> None:
        try:
            if self._source is not None:
                self._source.close()
        finally:
            super().close()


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
    ports: list[dict[str, Any]] = field(default_factory=list)
    network_mode: str = ""
    container_ips: list[str] = field(default_factory=list)
    image_id: str = ""

    @property
    def short_id(self) -> str:
        return self.id[:12]

    @property
    def slug(self) -> str:
        """fnOS 原生图标文件名主干（镜像 slug，缺失时回退容器名）。

        回退容器名这一步未实机验证（见 image_slug 的说明）。
        """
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
            "ports": self.ports,
            "network_mode": self.network_mode,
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
            raw_ports = item.get("Ports") or []
            ports: list[dict[str, Any]] = []
            if isinstance(raw_ports, list):
                for p in raw_ports:
                    if not isinstance(p, dict):
                        continue
                    ptype = str(p.get("Type") or "tcp").lower()
                    if ptype != "tcp":
                        continue
                    priv = int(p.get("PrivatePort") or 0)
                    pub = int(p.get("PublicPort") or 0)
                    if priv <= 0 and pub <= 0:
                        continue
                    ports.append({
                        "ip": str(p.get("IP") or ""),
                        "private_port": priv,
                        "public_port": pub,
                        "type": ptype,
                    })
            host_cfg = item.get("HostConfig") or {}
            network_mode = str(host_cfg.get("NetworkMode") or "") if isinstance(host_cfg, dict) else ""
            net_settings = item.get("NetworkSettings") or {}
            networks = net_settings.get("Networks") if isinstance(net_settings, dict) else None
            container_ips: list[str] = []
            if isinstance(networks, dict):
                for net in networks.values():
                    if isinstance(net, dict):
                        ip = str(net.get("IPAddress") or "").strip()
                        if ip and ip not in container_ips:
                            container_ips.append(ip)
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
                ports=ports,
                network_mode=network_mode,
                container_ips=container_ips,
                image_id=str(item.get("ImageID", "")),
            ))
        out.sort(key=lambda c: (c.compose_project.lower(), c.name.lower()))
        return out

    def inspect_container(self, container_id: str) -> dict[str, Any]:
        """只读获取单个容器详情（用于 host 网络模式解析暴露端口等）。"""
        cid = urllib.parse.quote(str(container_id or "").strip(), safe="")
        if not cid:
            raise DockerUnavailable("缺少容器 ID")
        raw = self._get(f"/containers/{cid}/json")
        if not isinstance(raw, dict):
            raise DockerUnavailable("Docker 容器详情格式异常")
        return raw

    def read_container_file(
        self,
        container_id: str,
        file_path: str,
        *,
        max_bytes: int = 5 * 1024 * 1024,
        timeout: float | None = None,
    ) -> bytes | None:
        """只读读取容器内单个常规文件（拒绝目录/软链，严格遵守剩余超时与字节上限）。"""
        import base64 as _b64
        import posixpath as _posixpath
        import time as _time

        cid = urllib.parse.quote(str(container_id or "").strip(), safe="")
        clean_path = str(file_path or "").strip()
        if not cid or not clean_path.startswith("/") or clean_path.endswith("/") or "\x00" in clean_path:
            return None
        expected_base = _posixpath.basename(clean_path)
        if not expected_base or expected_base in {".", ".."}:
            return None
        eff_timeout = max(0.1, float(self.timeout if timeout is None else min(self.timeout, timeout)))
        deadline = _time.monotonic() + eff_timeout
        query = urllib.parse.urlencode({"path": clean_path})
        conn = _UnixHTTPConnection(self.socket_path, eff_timeout)
        try:
            conn.request("GET", f"/containers/{cid}/archive?{query}",
                         headers={"Host": "localhost"})
            resp = conn.getresponse()
            if resp.status != 200:
                return None
            # 优先核对 Docker 返回的目标路径 stat 头：目录/符号链接直接拒绝
            stat_hdr = resp.getheader("X-Docker-Container-Path-Stat") if hasattr(resp, "getheader") else None
            if stat_hdr:
                try:
                    pstat = json.loads(_b64.b64decode(stat_hdr).decode("utf-8", "ignore"))
                    if isinstance(pstat, dict):
                        mode_val = int(pstat.get("mode") or 0)
                        # Go os.FileMode: ModeDir=1<<31, ModeSymlink=1<<27; POSIX: S_IFDIR=0o040000, S_IFLNK=0o120000
                        if (mode_val & (1 << 31)) or (mode_val & (1 << 27)) or ((mode_val & 0o170000) in (0o040000, 0o120000)):
                            return None
                        if isinstance(pstat.get("size"), int) and pstat["size"] > max_bytes:
                            return None
                except Exception:  # noqa: BLE001
                    pass
            # tar 头 + 文件体 + 尾部补零，放宽一点封装开销
            limit = max_bytes + 64 * 1024
            chunks: list[bytes] = []
            total = 0
            while True:
                rem = deadline - _time.monotonic()
                if rem <= 0:
                    return None
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(rem)
                    except OSError:
                        pass
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    return None
                chunks.append(chunk)
            raw_tar = b"".join(chunks)
        except (OSError, TimeoutError):
            return None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:*") as tf:
                members = tf.getmembers()
                # 单个普通文件的 archive 必须恰好只含唯一一个同名常规文件成员，绝不把目录首个子文件当目标
                if len(members) != 1:
                    return None
                member = members[0]
                if not member.isfile():
                    return None
                mname = str(member.name or "").lstrip("./")
                if "/" in mname or mname != expected_base:
                    return None
                if member.size <= 0 or member.size > max_bytes:
                    return None
                extracted = tf.extractfile(member)
                if extracted is None:
                    return None
                data = extracted.read(max_bytes + 1)
                return data if len(data) <= max_bytes else None
        except (tarfile.TarError, OSError, EOFError):
            return None

    def iter_container_start_events(
        self,
        stop_event: threading.Event,
        *,
        read_timeout: float = 10.0,
    ) -> Iterator[dict[str, Any]]:
        """监听 Docker 容器启动事件流（只读长连接，支持 stop_event 中断）。"""
        filters = json.dumps({"type": ["container"], "event": ["start"]})
        query = urllib.parse.urlencode({"filters": filters})
        conn = _UnixHTTPConnection(self.socket_path, timeout=read_timeout)
        reader = _EventSocketReader(stop_event, min(1.0, read_timeout))
        conn.response_class = reader.response
        try:
            if stop_event.is_set():
                return
            conn.request("GET", f"/events?{query}", headers={"Host": "localhost"})
            resp = conn.getresponse()
            if resp.status != 200:
                raise DockerUnavailable(f"Docker events 返回 {resp.status}")
            reader.streaming = True
            buf = b""
            while not stop_event.is_set():
                chunk = resp.read1(4096)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > 1024 * 1024:
                    buf = buf[-65536:]
                while b"\n" in buf:
                    if stop_event.is_set():
                        return
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line.decode("utf-8", "ignore"))
                    except ValueError:
                        continue
                    if isinstance(evt, dict):
                        yield evt
        except (FileNotFoundError, ConnectionRefusedError, PermissionError) as exc:
            raise DockerUnavailable(f"无法连接 Docker events：{exc}") from exc
        except (OSError, http.client.HTTPException) as exc:
            if not stop_event.is_set():
                raise DockerUnavailable(f"Docker events 连接断开：{exc}") from exc
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            reader.close()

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
            valid_tags = [t for t in tags if t != "<none>:<none>"]
            primary = valid_tags[0] if valid_tags else ""
            slugs: list[str] = []
            for tag in valid_tags:
                s = image_slug(tag)
                if s and s not in slugs:
                    slugs.append(s)
            out.append({
                "id": str(item.get("Id", ""))[:12],
                "tags": tags,
                "primary_tag": primary,
                "slug": image_slug(primary),
                "slugs": slugs,
                "size": int(item.get("Size") or 0),
            })
        out.sort(key=lambda i: i["primary_tag"].lower())
        return out
