"""Docker 容器 / 镜像清单读取（只读）。"""
from __future__ import annotations

import base64
import http.client
import io
import json
import logging
import posixpath
import re
import select
import socket
import tarfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterator

LOG = logging.getLogger("fntools.docker")
DEFAULT_DOCKER_SOCKET = "/var/run/docker.sock"
DOCKER_TIMEOUT = 8.0
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_SLUG_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")


def image_slug(image: str) -> str:
    if not image or not isinstance(image, str):
        return ""
    name = image.strip()
    if not name or name.startswith("sha256:"):
        return ""
    name = name.split("@", 1)[0]
    if (lc := name.rfind(":")) > name.rfind("/"):
        name = name[:lc]
    slug = _SLUG_UNSAFE.sub("", name.replace("/", "_")) if name else ""
    return slug if slug and slug not in (".", "..") else ""


def safe_icon_stem(name: str) -> str:
    if not name or not isinstance(name, str):
        return ""
    stem = name.strip().rsplit("/", 1)[-1]
    if stem.lower().endswith(".png"):
        stem = stem[:-4]
    stem = _SLUG_UNSAFE.sub("", stem)
    return stem if stem and stem not in (".", "..") else ""


class DockerUnavailable(RuntimeError):
    pass


class _UnixHTTPConnection(http.client.HTTPConnection):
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
    def __init__(self, stop: threading.Event, poll_timeout: float):
        super().__init__()
        self._stop, self._poll_timeout_ms = stop, max(1, int(poll_timeout * 1000))
        self._poller, self._source, self.streaming = select.poll(), None, False

    def response(self, sock: socket.socket, *args, **kwargs) -> http.client.HTTPResponse:
        self._source = sock.makefile("rb", buffering=0)
        self._poller.register(self._source, select.POLLIN)
        return http.client.HTTPResponse(self, *args, **kwargs)

    def makefile(self, mode: str) -> io.BufferedReader: return io.BufferedReader(self)
    def readable(self) -> bool: return True

    def readinto(self, buffer) -> int:
        assert self._source is not None
        if not self.streaming:
            return self._source.readinto(buffer)
        while not self._stop.is_set():
            if self._poller.poll(self._poll_timeout_ms) and not self._stop.is_set():
                return self._source.readinto(buffer)
        return 0

    def close(self) -> None:
        try:
            if self._source is not None:
                self._source.close()
        finally:
            super().close()


@dataclass
class ContainerInfo:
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
    def short_id(self) -> str: return self.id[:12]

    @property
    def slug(self) -> str: return image_slug(self.image) or safe_icon_stem(self.name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.short_id, "name": self.name, "image": self.image, "slug": self.slug,
            "state": self.state, "status": self.status, "created": self.created,
            "compose_project": self.compose_project, "compose_service": self.compose_service,
            "ports": self.ports, "network_mode": self.network_mode,
        }


class DockerClient:
    def __init__(self, socket_path: str = DEFAULT_DOCKER_SOCKET, timeout: float = DOCKER_TIMEOUT):
        self.socket_path, self.timeout = socket_path, timeout

    def _get(self, path: str) -> Any:
        conn = _UnixHTTPConnection(self.socket_path, self.timeout)
        try:
            conn.request("GET", path, headers={"Host": "localhost", "Accept": "application/json"})
            resp = conn.getresponse()
            raw = resp.read(MAX_RESPONSE_BYTES)
            if resp.status == 404:
                raise DockerUnavailable(f"Docker API 不支持该端点：{path}")
            if resp.status >= 400:
                raise DockerUnavailable(f"Docker API 返回 {resp.status}：{raw[:200].decode('utf-8', 'ignore') or path}")
            try:
                return json.loads(raw.decode("utf-8", "ignore"))
            except ValueError as exc:
                raise DockerUnavailable(f"Docker API 返回了非法 JSON：{exc}") from exc
        except (FileNotFoundError, ConnectionRefusedError, PermissionError) as exc:
            raise DockerUnavailable(f"无法连接 Docker socket（{self.socket_path}）：{exc}") from exc
        except (socket.timeout, TimeoutError) as exc:
            raise DockerUnavailable(f"Docker API 超时：{path}") from exc
        except OSError as exc:
            raise DockerUnavailable(f"Docker API 不可用：{exc}") from exc
        finally:
            try: conn.close()
            except Exception: pass

    def ping(self) -> bool:
        try:
            self._get("/version")
            return True
        except DockerUnavailable as exc:
            LOG.debug("Docker ping 失败：%s", exc)
            return False

    def list_containers(self, *, all_containers: bool = True) -> list[ContainerInfo]:
        raw = self._get("/containers/json?all=1" if all_containers else "/containers/json")
        if not isinstance(raw, list):
            raise DockerUnavailable("Docker 容器清单格式异常")
        out: list[ContainerInfo] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            labels = item.get("Labels") if isinstance(item.get("Labels"), dict) else {}
            names = item.get("Names")
            name = (str(names[0]).lstrip("/") if isinstance(names, list) and names else "") or str(item.get("Id", ""))[:12]
            ports: list[dict[str, Any]] = []
            for p in (item.get("Ports") or []):
                if not isinstance(p, dict) or str(p.get("Type") or "tcp").lower() != "tcp":
                    continue
                priv, pub = int(p.get("PrivatePort") or 0), int(p.get("PublicPort") or 0)
                if priv > 0 or pub > 0:
                    ports.append({"ip": str(p.get("IP") or ""), "private_port": priv, "public_port": pub, "type": "tcp"})
            hcfg = item.get("HostConfig")
            nets = (item.get("NetworkSettings") or {}).get("Networks") if isinstance(item.get("NetworkSettings"), dict) else None
            c_ips = list(dict.fromkeys(
                ip for net in (nets.values() if isinstance(nets, dict) else ())
                if isinstance(net, dict) and (ip := str(net.get("IPAddress") or "").strip())
            ))
            out.append(ContainerInfo(
                id=str(item.get("Id", "")), name=name, image=str(item.get("Image", "")),
                state=str(item.get("State", "")), status=str(item.get("Status", "")), created=int(item.get("Created") or 0),
                compose_project=str(labels.get("com.docker.compose.project", "")),
                compose_service=str(labels.get("com.docker.compose.service", "")),
                labels={str(k): str(v) for k, v in labels.items()}, ports=ports,
                network_mode=str(hcfg.get("NetworkMode") or "") if isinstance(hcfg, dict) else "",
                container_ips=c_ips, image_id=str(item.get("ImageID", "")),
            ))
        out.sort(key=lambda c: (c.compose_project.lower(), c.name.lower()))
        return out

    def inspect_container(self, container_id: str) -> dict[str, Any]:
        cid = urllib.parse.quote(str(container_id or "").strip(), safe="")
        if not cid:
            raise DockerUnavailable("缺少容器 ID")
        raw = self._get(f"/containers/{cid}/json")
        if not isinstance(raw, dict):
            raise DockerUnavailable("Docker 容器详情格式异常")
        return raw

    def read_container_file(self, container_id: str, file_path: str, *, max_bytes: int = 5 * 1024 * 1024, timeout: float | None = None) -> bytes | None:
        cid, clean = urllib.parse.quote(str(container_id or "").strip(), safe=""), str(file_path or "").strip()
        if not cid or not clean.startswith("/") or clean.endswith("/") or "\x00" in clean:
            return None
        base = posixpath.basename(clean)
        if not base or base in {".", ".."}:
            return None
        eff_timeout = max(0.1, float(self.timeout if timeout is None else min(self.timeout, timeout)))
        deadline = time.monotonic() + eff_timeout
        conn = _UnixHTTPConnection(self.socket_path, eff_timeout)
        try:
            conn.request("GET", f"/containers/{cid}/archive?{urllib.parse.urlencode({'path': clean})}", headers={"Host": "localhost"})
            resp = conn.getresponse()
            if resp.status != 200:
                return None
            stat_hdr = resp.getheader("X-Docker-Container-Path-Stat") if hasattr(resp, "getheader") else None
            if stat_hdr:
                try:
                    pstat = json.loads(base64.b64decode(stat_hdr).decode("utf-8", "ignore"))
                    if isinstance(pstat, dict):
                        mv = int(pstat.get("mode") or 0)
                        if (mv & (1 << 31)) or (mv & (1 << 27)) or ((mv & 0o170000) in (0o040000, 0o120000)):
                            return None
                        if isinstance(pstat.get("size"), int) and pstat["size"] > max_bytes:
                            return None
                except Exception:
                    pass
            limit, chunks, total = max_bytes + 64 * 1024, [], 0
            while True:
                if (rem := deadline - time.monotonic()) <= 0:
                    return None
                if conn.sock is not None:
                    try: conn.sock.settimeout(rem)
                    except OSError: pass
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
            try: conn.close()
            except Exception: pass
        try:
            with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:*") as tf:
                members = tf.getmembers()
                if len(members) != 1 or not (m := members[0]).isfile():
                    return None
                mname = str(m.name or "").lstrip("./")
                if "/" in mname or mname != base or not 0 < m.size <= max_bytes:
                    return None
                extracted = tf.extractfile(m)
                if extracted is None:
                    return None
                data = extracted.read(max_bytes + 1)
                return data if len(data) <= max_bytes else None
        except (tarfile.TarError, OSError, EOFError):
            return None

    def iter_container_start_events(self, stop_event: threading.Event, *, read_timeout: float = 10.0) -> Iterator[dict[str, Any]]:
        query = urllib.parse.urlencode({"filters": json.dumps({"type": ["container"], "event": ["start"]})})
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
            reader.streaming, buf = True, b""
            while not stop_event.is_set() and (chunk := resp.read1(4096)):
                buf = (buf + chunk)[-65536:] if len(buf) + len(chunk) > 1024 * 1024 else buf + chunk
                while b"\n" in buf:
                    if stop_event.is_set():
                        return
                    line, buf = buf.split(b"\n", 1)
                    if line := line.strip():
                        try:
                            if isinstance(evt := json.loads(line.decode("utf-8", "ignore")), dict):
                                yield evt
                        except ValueError:
                            continue
        except (FileNotFoundError, ConnectionRefusedError, PermissionError) as exc:
            raise DockerUnavailable(f"无法连接 Docker events：{exc}") from exc
        except (OSError, http.client.HTTPException) as exc:
            if not stop_event.is_set():
                raise DockerUnavailable(f"Docker events 连接断开：{exc}") from exc
        finally:
            try: conn.close()
            except Exception: pass
            reader.close()

    def list_images(self) -> list[dict[str, Any]]:
        raw = self._get("/images/json")
        if not isinstance(raw, list):
            raise DockerUnavailable("Docker 镜像清单格式异常")
        out = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            tags = [str(t) for t in (item.get("RepoTags") or []) if t]
            valid = [t for t in tags if t != "<none>:<none>"]
            primary = valid[0] if valid else ""
            out.append({
                "id": str(item.get("Id", ""))[:12], "tags": tags, "primary_tag": primary,
                "slug": image_slug(primary), "slugs": list(dict.fromkeys(s for t in valid if (s := image_slug(t)))),
                "size": int(item.get("Size") or 0),
            })
        out.sort(key=lambda i: i["primary_tag"].lower())
        return out
