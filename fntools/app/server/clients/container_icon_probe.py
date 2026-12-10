"""自建 Docker 容器图标自动探测（只读，纯标准库，零外部依赖）。"""
from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import ipaddress
import json
import logging
import posixpath
import re
import ssl
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

from clients import icon_codec, secure_download
from clients.docker_api import ContainerInfo, DockerClient, DockerUnavailable
from clients.icon_codec import (
    MAX_DECODE_DIMENSION, MAX_ICO_DECODE_ATTEMPTS, MAX_ICON_BYTES, MAX_SVG_BYTES,
    SUBPROCESS_MEM_LIMIT_BYTES, _bmp_dib_to_png, _encode_rgba_png, _jpeg_dimensions,
    _png_chunk, _png_dimensions, _run_bounded_subprocess, _sanitize_svg,
    _webp_dimensions, detect_image_mime, ico_to_png, raster_to_png, svg_to_png,
)
from clients.icon_library import is_png, png_problem

LOG = logging.getLogger("fntools.iconprobe")

ICON_LABEL_KEYS = ("fntools.icon", "org.opencontainers.image.icon", "watchcow.icon", "net.unraid.docker.icon", "homepage.icon", "icon")
PORT_LABEL_KEYS = ("fntools.icon.port", "watchcow.service_port", "homepage.port")
ENV_PORT_KEYS = ("PORT", "HTTP_PORT", "WEB_PORT", "SERVER_PORT", "APP_PORT", "LISTEN_PORT")
NON_WEB_PORTS = {
    21, 22, 23, 25, 53, 110, 123, 137, 138, 139, 143, 389, 445, 465, 514, 587,
    636, 993, 995, 1433, 1521, 2049, 2181, 2375, 2376, 3306, 3389, 4222, 5432,
    5672, 6379, 6881, 9092, 11211, 27017, 27018, 27019, 51820,
}
PREFERRED_WEB_PORTS = {80, 443, 3000, 3001, 5000, 5173, 8000, 8080, 8081, 8096, 8443, 8585, 8888, 9000}

MAX_HTML_BYTES = 256 * 1024
MAX_MANIFEST_BYTES = 128 * 1024
MAX_HTML_BASE_LEN = MAX_HTML_URL_LEN = 2048
MAX_HTML_LINKS = 32
MAX_HTML_MANIFESTS = 8
MAX_HTML_TOTAL_URL_BYTES = 64 * 1024
MAX_REDIRECTS = 3
CONNECT_TIMEOUT, READ_TIMEOUT, DEFAULT_TIME_BUDGET = 2.0, 2.5, 6.0
_USER_AGENT = "FnTools/1.0 (local container icon probe)"
_SIZE_TOKEN_RE = re.compile(r"^(\d{1,5})[xX×](\d{1,5})$")
_DATA_URL_RE = re.compile(r"^data:([^;,]+)?((?:;[^;,=]+=[^;,]+)*)(;base64)?,(.*)$", re.DOTALL | re.IGNORECASE)
FS_STATIC_SUBDIRS = ("", "public", "static", "dist", "build", "web", "assets", "frontend/dist", "client/dist", "ui", "www", "wwwroot")
FS_ICON_FILENAMES = ("apple-touch-icon.png", "icon-512.png", "icon-192.png", "icon.png", "logo.png", "favicon.png", "favicon.ico", "favicon.svg", "icon.svg", "logo.svg")
FS_FALLBACK_ROOTS = ("/app", "/usr/share/nginx/html", "/var/www/html", "/srv/www")


@dataclass
class ProbeCandidate:
    source_url: str
    origin: str
    mime: str
    raw_data: bytes
    png_data: bytes | None = None
    width: int = 0
    height: int = 0
    score: int = 0
    sha256: str = ""

    def to_preview_dict(self) -> dict[str, Any]:
        payload = self.png_data or self.raw_data
        mime = "image/png" if self.png_data else self.mime
        b64 = base64.b64encode(payload).decode("ascii")
        return {
            "source_url": self.source_url, "origin": self.origin, "mime": mime,
            "ready_png": bool(self.png_data), "width": self.width, "height": self.height,
            "score": self.score, "data_url": f"data:{mime};base64,{b64}",
            "png_base64": base64.b64encode(self.png_data).decode("ascii") if self.png_data else "",
        }


class _HeadIconParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base_href = ""
        self.icon_links: list[dict[str, str]] = []
        self.manifest_hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t == "base" and not self.base_href and (bv := amap.get("href", "")) and len(bv) <= MAX_HTML_BASE_LEN:
            self.base_href = bv
            return
        if t != "link":
            return
        rels, href = set(amap.get("rel", "").lower().split()[:8]), amap.get("href", "")
        if not href or not rels:
            return
        is_data = href.lower().startswith("data:")
        if (not is_data and len(href) > MAX_HTML_URL_LEN) or (is_data and len(href) > MAX_ICON_BYTES * 2):
            return
        if "manifest" in rels:
            if not is_data and len(self.manifest_hrefs) < MAX_HTML_MANIFESTS and href not in self.manifest_hrefs:
                self.manifest_hrefs.append(href)
            return
        if rels & {"apple-touch-icon", "apple-touch-icon-precomposed", "icon", "fluid-icon"} and len(self.icon_links) < MAX_HTML_LINKS:
            origin = "apple-touch-icon" if (rels & {"apple-touch-icon", "apple-touch-icon-precomposed"}) else "icon"
            self.icon_links.append({"href": href, "origin": origin, "sizes": amap.get("sizes", "")[:256], "type": amap.get("type", "")[:128]})


def parse_html_icons(html_text: str, page_url: str) -> tuple[list[dict[str, Any]], list[str]]:
    parser = _HeadIconParser()
    try:
        parser.feed(html_text[:MAX_HTML_BYTES])
        parser.close()
    except Exception:  # noqa: BLE001
        pass
    base = page_url
    if parser.base_href and len(parser.base_href) <= MAX_HTML_BASE_LEN:
        try:
            jb = urllib.parse.urljoin(page_url, parser.base_href)
            if len(jb) <= MAX_HTML_BASE_LEN:
                urllib.parse.urlsplit(jb)
                base = jb
        except ValueError:
            pass
    icons, manifests, total_bytes = [], [], 0
    for item in parser.icon_links:
        href = item["href"]
        if href.lower().startswith("data:"):
            resolved = href
        else:
            try:
                resolved = urllib.parse.urljoin(base, href)
                urllib.parse.urlsplit(resolved)
            except ValueError:
                continue
            if len(resolved) > MAX_HTML_URL_LEN:
                continue
            total_bytes += len(resolved)
            if total_bytes > MAX_HTML_TOTAL_URL_BYTES:
                break
        icons.append({"url": resolved, "origin": item["origin"], "sizes": item["sizes"], "type": item["type"]})
    for m in parser.manifest_hrefs:
        if m.lower().startswith("data:"):
            continue
        try:
            rm = urllib.parse.urljoin(base, m)
            urllib.parse.urlsplit(rm)
            if len(rm) <= MAX_HTML_URL_LEN:
                manifests.append(rm)
        except ValueError:
            continue
    return icons, manifests


def _parse_sizes_hint(sizes: str) -> int:
    s = (sizes or "")[:256].strip()
    if not s:
        return 0
    if s.lower() == "any":
        return 256
    best = 0
    for tok in s.split()[:16]:
        if m := _SIZE_TOKEN_RE.match(tok):
            best = max(best, min(int(m.group(1)), int(m.group(2))))
    return best


def _decode_data_url(url: str) -> tuple[bytes, str] | None:
    m = _DATA_URL_RE.match(url.strip())
    if not m or len(body := m.group(4) or "") > MAX_ICON_BYTES * 2:
        return None
    try:
        raw = base64.b64decode(urllib.parse.unquote(body), validate=False) if m.group(3) else urllib.parse.unquote_to_bytes(body)
    except (binascii.Error, ValueError):
        return None
    return (raw, (m.group(1) or "").strip().lower()) if 0 < len(raw) <= MAX_ICON_BYTES else None


def _is_allowed_container_host(host: str) -> bool:
    if host in ("127.0.0.1", "localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return bool(addr.is_private or addr.is_loopback) and not addr.is_unspecified
    except ValueError:
        return False


def _http_fetch_local(
    url: str, *, allowed_host: str, allowed_port: int, max_bytes: int,
    accept: str = "*/*", timeout: float = READ_TIMEOUT, deadline: float | None = None,
) -> tuple[int, str, str, bytes] | None:
    current = url
    eff_deadline = deadline if deadline is not None else (time.monotonic() + max(timeout, READ_TIMEOUT) * (MAX_REDIRECTS + 1))
    for _ in range(MAX_REDIRECTS + 1):
        rem = eff_deadline - time.monotonic()
        if rem <= 0:
            return None
        parsed = urllib.parse.urlsplit(current)
        scheme, host = parsed.scheme.lower(), parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        if scheme not in ("http", "https") or host != allowed_host or port != allowed_port or not _is_allowed_container_host(host):
            return None
        path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        conn: http.client.HTTPConnection | None = None
        try:
            st = max(0.15, min(CONNECT_TIMEOUT, timeout, rem))
            conn = (http.client.HTTPSConnection(host, port, timeout=st, context=ssl._create_unverified_context())
                    if scheme == "https" else http.client.HTTPConnection(host, port, timeout=st))
            conn.request("GET", path, headers={
                "Host": f"{host}:{port}", "User-Agent": _USER_AGENT,
                "Accept": accept, "Accept-Encoding": "identity", "Connection": "close",
            })
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                if not loc:
                    return None
                current = urllib.parse.urljoin(current, loc.strip())
                continue
            declared = resp.getheader("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                return None
            chunks, total = [], 0
            resp_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
            while True:
                rem_read = eff_deadline - time.monotonic()
                if rem_read <= 0:
                    return None
                sock_obj = conn.sock or resp_sock
                if sock_obj is not None:
                    try:
                        sock_obj.settimeout(max(0.05, min(timeout, rem_read)))
                    except OSError:
                        pass
                chunk = resp.read(16384)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            if eff_deadline - time.monotonic() <= 0:
                return None
            return resp.status, current, resp.getheader("Content-Type") or "", b"".join(chunks)
        except OSError:
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
    return None


def _score_candidate(origin: str, mime: str, ready_png: bool, w: int, h: int) -> int:
    origin_score = {"label": 500, "apple-touch-icon": 320, "manifest": 300, "icon": 240, "container-fs": 220, "fallback": 140}.get(origin, 100)
    if ready_png:
        fmt_score = {"image/png": 130, "image/x-icon": 115, "image/svg+xml": 105}.get(mime, 100)
    else:
        fmt_score = 80 if mime == "image/svg+xml" else 50
    dim = min(w, h) if (w and h) else max(w, h)
    size_score = (100 if 128 <= dim <= 512 else 75 if 64 <= dim < 128 else 65 if dim > 512
                  else 45 if 32 <= dim < 64 else 20 if dim > 0 else (55 if mime == "image/svg+xml" else 30))
    return origin_score + fmt_score + size_score


def _build_candidate(raw: bytes, *, source_url: str, origin: str, content_type: str = "", size_hint: int = 0) -> ProbeCandidate | None:
    if not raw or len(raw) > MAX_ICON_BYTES:
        return None
    mime = detect_image_mime(raw, content_type=content_type, url=source_url)
    if not mime:
        return None
    png_data: bytes | None = None
    w = h = size_hint
    if mime == "image/png":
        if png_problem(raw):
            return None
        png_data = raw
    elif mime == "image/x-icon":
        png_data = ico_to_png(raw)
    elif mime == "image/svg+xml":
        png_data = svg_to_png(raw, size=256)
    elif mime in ("image/webp", "image/jpeg"):
        png_data = raster_to_png(raw)
    if png_data is not None:
        w, h = _png_dimensions(png_data)
    return ProbeCandidate(
        source_url=source_url, origin=origin, mime=mime, raw_data=raw, png_data=png_data,
        width=w, height=h, score=_score_candidate(origin, mime, bool(png_data), w, h),
        sha256=hashlib.sha256(png_data or raw).hexdigest(),
    )


def _discover_endpoints(container: ContainerInfo, docker: DockerClient | None = None) -> list[tuple[str, int]]:
    endpoints: list[tuple[int, str, int]] = []
    seen: set[tuple[str, int]] = set()
    pref_label = {int(v) for k in PORT_LABEL_KEYS if (v := str(container.labels.get(k) or "").strip()).isdigit()
                  and 0 < int(v) <= 65535 and int(v) not in NON_WEB_PORTS}

    def _add(priority: int, host: str, port: int) -> None:
        if not (0 < port <= 65535) or port in NON_WEB_PORTS or not _is_allowed_container_host(host) or (host, port) in seen:
            return
        seen.add((host, port))
        pref = 0 if (port in pref_label or port in PREFERRED_WEB_PORTS) else 1
        endpoints.append(((0 if port in pref_label else priority) * 10 + pref, host, port))

    for p in container.ports:
        if str(p.get("type") or "tcp").strip().lower() != "tcp" or (pub := int(p.get("public_port") or 0)) <= 0:
            continue
        bind_ip = str(p.get("ip") or "").strip()
        target = "127.0.0.1" if bind_ip in ("", "0.0.0.0", "::", "127.0.0.1", "::1") else (bind_ip if _is_allowed_container_host(bind_ip) else "")
        if target:
            _add(1, target, pub)

    if not endpoints and container.container_ips:
        for ip in container.container_ips:
            if _is_allowed_container_host(ip):
                for p in container.ports:
                    if str(p.get("type") or "tcp").strip().lower() == "tcp" and (priv := int(p.get("private_port") or 0)) > 0:
                        _add(3, ip, priv)

    endpoints.sort(key=lambda item: (item[0], item[2]))
    return [(host, port) for _, host, port in endpoints[:4]]


def _probe_label_icon(container: ContainerInfo, docker: DockerClient | None, *, proxy_url: str = "", deadline: float | None = None) -> tuple[ProbeCandidate | None, str]:
    raw_val, matched_key = next(((v, k) for k in ICON_LABEL_KEYS if (v := str(container.labels.get(k) or "").strip())), ("", ""))
    if not raw_val:
        return None, ""
    if raw_val.lower().startswith("data:"):
        dec = _decode_data_url(raw_val)
        return (_build_candidate(dec[0], source_url=f"label:{matched_key}", origin="label", content_type=dec[1]) if dec else None), ""
    if raw_val.lower().startswith("https://"):
        try:
            data = secure_download.download_image(raw_val, proxy_url=proxy_url, deadline=deadline)
            return _build_candidate(data, source_url=raw_val, origin="label", content_type="image/png"), ""
        except secure_download.DownloadError as exc:
            LOG.debug("LABEL 图标下载失败 %s (%s): %s", container.name, raw_val, exc)
            return None, ""
    if raw_val.startswith(("file://", "/")):
        fpath = raw_val[7:] if raw_val.startswith("file://") else raw_val
        if docker is not None and (data := docker.read_container_file(container.id, fpath, max_bytes=MAX_ICON_BYTES)):
            if cand := _build_candidate(data, source_url=f"container:{fpath}", origin="label"):
                return cand, ""
        return (None, raw_val) if raw_val.startswith("/") and not raw_val.startswith("//") else (None, "")
    if not raw_val.lower().startswith("http://") and "://" not in raw_val:
        return None, "/" + raw_val.lstrip("/")
    return None, ""


def _probe_single_endpoint(host: str, port: int, *, label_rel_path: str, deadline: float, max_candidates: int) -> list[ProbeCandidate]:
    schemes = ("https", "http") if port in (443, 8443) else ("http", "https")
    page_url = html_text = active_scheme = ""
    for scheme in schemes:
        if time.monotonic() >= deadline:
            break
        res = _http_fetch_local(f"{scheme}://{host}:{port}/", allowed_host=host, allowed_port=port,
                                max_bytes=MAX_HTML_BYTES, accept="text/html,application/xhtml+xml,*/*;q=0.8", deadline=deadline)
        if res is None or (scheme == "http" and res[0] == 400 and b"https" in res[3][:512].lower()):
            continue
        _, page_url, ctype, body = res
        active_scheme = urllib.parse.urlsplit(page_url).scheme or scheme
        if "html" in ctype.lower() or b"<html" in body[:1024].lower() or b"<link" in body[:4096].lower():
            html_text = body.decode("utf-8", "ignore")
        break
    if not active_scheme:
        return []

    base_root = f"{active_scheme}://{host}:{port}/"
    link_specs: list[dict[str, Any]] = []
    if label_rel_path:
        link_specs.append({"url": urllib.parse.urljoin(base_root, label_rel_path), "origin": "label", "sizes": "", "type": ""})
    manifests: list[str] = []
    if html_text and page_url:
        parsed_links, manifests = parse_html_icons(html_text, page_url)
        link_specs.extend(parsed_links)

    for m_url in manifests[:2]:
        if time.monotonic() >= deadline:
            break
        m_res = _http_fetch_local(m_url, allowed_host=host, allowed_port=port, max_bytes=MAX_MANIFEST_BYTES,
                                  accept="application/manifest+json,application/json,*/*;q=0.5", deadline=deadline)
        if not m_res or m_res[0] != 200:
            continue
        try:
            manifest = json.loads(m_res[3].decode("utf-8", "ignore"))
        except ValueError:
            continue
        for ic in (manifest.get("icons") if isinstance(manifest, dict) and isinstance(manifest.get("icons"), list) else [])[:10]:
            if isinstance(ic, dict) and (src := str(ic.get("src") or "").strip()):
                link_specs.append({
                    "url": src if src.lower().startswith("data:") else urllib.parse.urljoin(m_res[1], src),
                    "origin": "manifest", "sizes": str(ic.get("sizes") or ""), "type": str(ic.get("type") or ""),
                })
    for fb in ("/apple-touch-icon.png", "/favicon.png", "/favicon.ico"):
        link_specs.append({"url": urllib.parse.urljoin(base_root, fb), "origin": "fallback", "sizes": "", "type": ""})

    def _order(s: dict[str, Any]) -> tuple[int, int, int]:
        u, t = s["url"].lower(), (s.get("type") or "").lower()
        return ({"label": 0, "apple-touch-icon": 1, "manifest": 2, "icon": 3, "fallback": 4}.get(s["origin"], 5),
                0 if ("png" in t or u.endswith(".png")) else (1 if ("icon" in t or u.endswith(".ico")) else 2),
                -_parse_sizes_hint(s.get("sizes") or ""))

    link_specs.sort(key=_order)
    seen_urls: set[str] = set()
    seen_sha: set[str] = set()
    found: list[ProbeCandidate] = []
    for spec in link_specs:
        if time.monotonic() >= deadline or len(found) >= max_candidates:
            break
        u = spec["url"]
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        hint = _parse_sizes_hint(spec.get("sizes") or "")
        if u.lower().startswith("data:"):
            dec = _decode_data_url(u)
            cand = _build_candidate(dec[0], source_url="inline:data-url", origin=spec["origin"], content_type=dec[1], size_hint=hint) if dec else None
        else:
            res = _http_fetch_local(u, allowed_host=host, allowed_port=port, max_bytes=MAX_ICON_BYTES,
                                    accept="image/png,image/x-icon,image/svg+xml,image/webp,image/*;q=0.8", deadline=deadline)
            cand = _build_candidate(res[3], source_url=res[1], origin=spec["origin"], content_type=res[2], size_hint=hint) if (res and res[0] == 200) else None
        if cand is None or cand.sha256 in seen_sha:
            continue
        seen_sha.add(cand.sha256)
        found.append(cand)
        if cand.png_data and cand.origin in ("label", "apple-touch-icon", "manifest") and min(cand.width, cand.height) >= 64 and len(found) >= 2:
            break
    found.sort(key=lambda c: c.score, reverse=True)
    return found


def _safe_container_join(base_dir: str, rel: str) -> str:
    clean_base = posixpath.normpath(base_dir)
    if not clean_base.startswith("/") or clean_base == "/":
        return ""
    clean_rel = urllib.parse.urlsplit(rel).path.lstrip("/")
    if not clean_rel:
        return ""
    joined = posixpath.normpath(posixpath.join(clean_base, clean_rel))
    return joined if joined != clean_base and joined.startswith(clean_base.rstrip("/") + "/") else ""


def _probe_container_fs(container: ContainerInfo, docker: DockerClient | None, *, label_rel_path: str = "", deadline: float, max_candidates: int = 6) -> list[ProbeCandidate]:
    if docker is None or time.monotonic() >= deadline:
        return []
    roots: list[str] = []
    try:
        info = docker.inspect_container(container.id)
        cfg = info.get("Config") if isinstance(info, dict) else {}
        wd = str(cfg.get("WorkingDir") or "").strip() if isinstance(cfg, dict) else ""
        if wd.startswith("/") and wd != "/":
            roots.append(posixpath.normpath(wd))
    except DockerUnavailable:
        pass
    roots.extend(r for r in FS_FALLBACK_ROOTS if r not in roots)
    dirs: list[str] = list(dict.fromkeys(
        d for r in roots for sub in FS_STATIC_SUBDIRS
        if (d := posixpath.normpath(posixpath.join(r, sub)) if sub else r).startswith("/") and d != "/"
    ))

    found: list[ProbeCandidate] = []
    seen_sha: set[str] = set()
    tried: set[str] = set()

    def _read_bounded(path: str, limit: int) -> bytes | None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        if getattr(docker.read_container_file, "__func__", None) is DockerClient.read_container_file:
            return docker.read_container_file(container.id, path, max_bytes=limit, timeout=rem)
        return docker.read_container_file(container.id, path, max_bytes=limit)

    def _try_file(path: str, origin: str, size_hint: int = 0) -> ProbeCandidate | None:
        if not path or path in tried or time.monotonic() >= deadline:
            return None
        tried.add(path)
        if not (raw := _read_bounded(path, MAX_ICON_BYTES)):
            return None
        cand = _build_candidate(raw, source_url=f"container:{path}", origin=origin, size_hint=size_hint)
        if cand is None or cand.sha256 in seen_sha:
            return None
        seen_sha.add(cand.sha256)
        found.append(cand)
        return cand

    if label_rel_path:
        for d in dirs:
            if time.monotonic() >= deadline or len(found) >= max_candidates:
                break
            if (p := _safe_container_join(d, label_rel_path)) and _try_file(p, "label"):
                return found

    for d in dirs:
        if time.monotonic() >= deadline or len(found) >= max_candidates:
            break
        idx_path = posixpath.join(d, "index.html")
        if idx_path not in tried:
            tried.add(idx_path)
            if idx_raw := _read_bounded(idx_path, MAX_HTML_BYTES):
                for item in parse_html_icons(idx_raw.decode("utf-8", "ignore"), "http://container.local/")[0]:
                    if time.monotonic() >= deadline or len(found) >= max_candidates:
                        break
                    u, hint = item["url"], _parse_sizes_hint(item.get("sizes") or "")
                    if u.lower().startswith("data:"):
                        if dec := _decode_data_url(u):
                            cand = _build_candidate(dec[0], source_url=f"container:{idx_path}#inline", origin=item["origin"], content_type=dec[1], size_hint=hint)
                            if cand and cand.sha256 not in seen_sha:
                                seen_sha.add(cand.sha256)
                                found.append(cand)
                    else:
                        try:
                            fp = _safe_container_join(d, urllib.parse.urlsplit(u).path)
                        except ValueError:
                            continue
                        if fp:
                            _try_file(fp, "container-fs", size_hint=hint)
                if any(c.png_data for c in found):
                    break
        for fname in FS_ICON_FILENAMES:
            if time.monotonic() >= deadline or len(found) >= max_candidates:
                break
            if (cand := _try_file(posixpath.join(d, fname), "container-fs")) and cand.png_data:
                break
        if any(c.png_data for c in found):
            break
    found.sort(key=lambda c: c.score, reverse=True)
    return found


def probe_container_icons(
    container: ContainerInfo, docker: DockerClient | None = None, *,
    proxy_url: str = "", png_only: bool = False, max_candidates: int = 6, time_budget: float = DEFAULT_TIME_BUDGET,
) -> list[ProbeCandidate]:
    deadline = time.monotonic() + max(1.0, time_budget)
    results: list[ProbeCandidate] = []
    seen_sha: set[str] = set()

    def _merge(items: list[ProbeCandidate]) -> None:
        for c in items:
            if c.sha256 not in seen_sha:
                seen_sha.add(c.sha256)
                results.append(c)

    label_cand, label_rel = _probe_label_icon(container, docker, proxy_url=proxy_url, deadline=deadline)
    if label_cand is not None:
        _merge([label_cand])
        if label_cand.png_data and png_only:
            return results

    if (container.state or "").lower() == "running":
        for host, port in _discover_endpoints(container, docker):
            if time.monotonic() >= deadline:
                break
            found = _probe_single_endpoint(host, port, label_rel_path=label_rel, deadline=deadline, max_candidates=max_candidates)
            _merge(found)
            if any(c.png_data for c in found) or (not png_only and found):
                break

    if not results or (png_only and not any(c.png_data for c in results)):
        _merge(_probe_container_fs(container, docker, label_rel_path=label_rel, deadline=deadline, max_candidates=max_candidates))
    if png_only:
        results = [c for c in results if c.png_data is not None]
    results.sort(key=lambda c: c.score, reverse=True)
    return results[:max_candidates]


def probe_best_png(container: ContainerInfo, docker: DockerClient | None = None, *, proxy_url: str = "", time_budget: float = DEFAULT_TIME_BUDGET) -> ProbeCandidate | None:
    cands = probe_container_icons(container, docker, proxy_url=proxy_url, png_only=True, max_candidates=3, time_budget=time_budget)
    return cands[0] if cands else None
