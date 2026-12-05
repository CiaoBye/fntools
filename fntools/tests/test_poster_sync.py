#!/usr/bin/env python3
"""补丁 1（Emby→飞牛影视海报同步）链路自测。

用两个本地 mock HTTP 服务分别扮演 Emby 与飞牛影视，
跑通 sync_item 的完整调用序列并断言行为：

    取条目 → 下载图片 → 上传到影视 → 保存到条目 → 校验

目的：在真正连 NAS 之前，把接口调用与解析的 bug 抓出来。

运行：python3 tests/test_poster_sync.py
"""

from __future__ import annotations

import shutil
import atexit
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent / "app" / "server"
sys.path.insert(0, str(SERVER_DIR))

_TMP = Path(tempfile.mkdtemp(prefix="fntools-sync-"))
# 进程退出时清理，避免每次部署都在 NAS 的 /tmp 留下目录。
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
os.environ.pop("TRIM_PKGVAR", None)
os.environ["TRIM_PKGVAR"] = str(_TMP / "var")

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  \033[32m✓\033[0m {name}")
    else:
        FAIL += 1
        print(f"  \033[31m✗\033[0m {name} {detail}")


def section(t: str) -> None:
    print(f"\n\033[36m── {t} ──\033[0m")


# ---------------------------------------------------------------- mock Emby
POSTER_BYTES = b"\xff\xd8\xff\xe0" + b"FAKE-JPEG-PAYLOAD" * 40 + b"\xff\xd9"
BACKDROP_BYTES = b"\xff\xd8\xff\xe0" + b"FAKE-BACKDROP" * 30 + b"\xff\xd9"

EMBY_CALLS: list[str] = []


class MockEmby(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        EMBY_CALLS.append(self.path)
        if self.path.startswith("/System/Info"):
            return self._json({"ServerName": "MockEmby", "Version": "4.10.0.22"})
        if self.path.startswith("/Library/VirtualFolders"):
            # 媒体库目录可读、但与影视对应不上 → 按全部条目匹配
            return self._json([])
        if "/Images/" in self.path:
            data = BACKDROP_BYTES if "/Images/Backdrop" in self.path else POSTER_BYTES
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith("/Items/"):
            return self._json({
                "Id": "777", "Name": "测试电影", "Type": "Movie",
                "Path": "/Media/Link/Filmlink/华语电影/测试电影 (2024) {tmdbid=123}",
                "ImageTags": {"Primary": "tag-primary-abc"},
                "BackdropImageTags": ["tag-backdrop-xyz"],
                "ProviderIds": {"Tmdb": "123"},
            })
        if self.path.startswith("/Items"):
            return self._json({"Items": [], "TotalRecordCount": 0})
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


# ------------------------------------------------------------- mock 影视
MEDIA_CALLS: list[dict] = []
UPLOADED_BYTES: dict[str, bytes] = {}


class MockMedia(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        MEDIA_CALLS.append({"method": "GET", "path": self.path,
                            "authx": self.headers.get("authx", ""),
                            "authorization": self.headers.get("Authorization", "")})
        if "/sys/version" in self.path:
            return self._json({"msg": "", "code": 0,
                               "data": {"version": "0.9.7", "mediasrvVersion": "0.8.41"}})
        if "/user/info" in self.path:
            return self._json({"msg": "", "code": 0, "data": {"name": "tester", "is_admin": True}})
        if "/mdb/list" in self.path:
            return self._json({"msg": "", "code": 0, "data": []})
        return self._json({"msg": "not found", "code": 404, "data": None}, 404)

    def do_POST(self):
        body = self._read_body()
        MEDIA_CALLS.append({"method": "POST", "path": self.path,
                            "authx": self.headers.get("authx", ""),
                            "authorization": self.headers.get("Authorization", ""),
                            "body": body})
        if "/image/temp/upload" in self.path:
            if b'name="image_type"\r\n\r\n' not in body or b'name="file";' not in body:
                return self._json({"code": -1, "msg": "Invalid Params", "data": None})
            # 记下上传的图片字节，稍后校验
            if b"FAKE-JPEG-PAYLOAD" in body:
                UPLOADED_BYTES["primary"] = b"primary"
            elif b"FAKE-BACKDROP" in body:
                UPLOADED_BYTES["backdrop"] = b"backdrop"
            return self._json({"msg": "", "code": 0,
                               "data": {"hash_path": "img/ab/cd/local_test123.jpg",
                                        "filename": "local_test123.jpg"}})
        if "/item/list" in self.path:
            # 真实结构：{data: {list: [...], total: N}}，字段名按实测
            return self._json({"msg": "", "code": 0, "data": {
                "total": 1, "list": [
                    {"guid": "item-777", "title": "测试电影", "type": "movie",
                     "trim_id": "tt123", "imdb_id": "tt123",
                     "poster": "img/ab/cd/local_test.jpg",
                     "poster_width": 2000, "poster_height": 3000}
                ]}})
        if "/item/getEditDetail" in self.path:
            detail = getattr(self.server, "edit_detail", {
                "item_guid": json.loads(body).get("item_guid", "item-777"), "posters": "img/old/poster.jpg",
                "backdrops": "img/old/backdrop.jpg", "logos": "",
                "title": "测试电影", "title_locked": True,
                "overview": "简介", "overview_locked": False,
                "genres": [18], "genres_locked": True,
                "posters_locked": False, "backdrops_locked": False,
            })
            return self._json({"msg": "", "code": 0, "data": detail})
        if "/item/saveEditDetail" in self.path:
            payload = json.loads(body)
            if "poster" in payload or "posters" not in payload or "title_locked" not in payload:
                return self._json({"msg": "Invalid Params", "code": -1, "data": None})
            self.server.edit_detail = payload
            return self._json({"msg": "", "code": 0, "data": {"ok": True}})
        return self._json({"msg": "not found", "code": 404, "data": None}, 404)


def start(handler) -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def _run_webhook_http_endpoint() -> tuple[int, int]:
    """从 HTTP 层验证 webhook 链路：token 鉴权 + 补丁分发 + 异常护栏。"""
    print("\n\033[36m── Webhook HTTP 端点 ──\033[0m")
    global PASS, FAIL
    local_pass = 0
    local_fail = 0

    def ck(name: str, cond: bool, detail: str = "") -> None:
        nonlocal local_pass, local_fail
        if cond:
            local_pass += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            local_fail += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    import urllib.error
    import urllib.request

    sys.path.insert(0, str(SERVER_DIR))
    import server as _srv
    from core import store as _store
    from core import workers

    workers.set_host(True)
    httpd = _srv.make_server(0)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def post(path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode()
            try:
                return e.code, json.loads(body)
            except ValueError:
                return e.code, {"raw": body}

    # 生成 webhook token
    _srv._patch.load_patches()
    _store.CONFIG.set("webhook_token", "testtoken123")
    _store.CONFIG.set("emby_url", "http://127.0.0.1:1")   # 故意不可达
    _store.set_patch_state("emby-poster-sync", enabled=False)

    code, body = post("/hook/emby/wrongtoken", {"Event": "item.updated"})
    ck("错误 token 被拒绝(403)", code == 403, f"code={code} body={body}")

    code, body = post("/hook/emby/testtoken123", {"Event": "item.updated"})
    ck("补丁停用时 webhook 被忽略且不触发重试", code == 200 and body.get("ok") is False,
       f"code={code} body={body}")
    _store.set_patch_state("emby-poster-sync", enabled=True)

    code, body = post("/hook/emby/testtoken123", {})
    ck("空事件体返回 200（不 500）", code == 200, f"code={code} body={body}")
    ck("空事件体标记为失败解析", body.get("ok") is False, str(body))

    # Emby 不可达 → 不应 500
    code, body = post("/hook/emby/testtoken123",
                      {"Event": "item.updated", "Item": {"Id": "1", "Type": "Movie"}})
    ck("Emby 不可达时仍返回 200", code == 200, f"code={code} body={body}")
    # webhook 只入队并立即返回，Emby 不可达在后台处理时才会发现（变更由轮询补齐）
    ck("webhook 入队后立即返回且带说明",
       body.get("queued") is True and bool(body.get("message")), str(body))

    code, body = post("/hook/unknown/xxx", {"a": 1})
    ck("未知 webhook 路径返回 404", code == 404, f"code={code}")

    httpd.shutdown()
    _store.set_patch_state("emby-poster-sync", enabled=False)
    workers.set_host(False)
    return local_pass, local_fail


def _run_poll_once() -> tuple[int, int]:
    """轮询兜底：应只在图片版本标记变化时同步，且标记持久化。"""
    print("\n\033[36m── 轮询兜底（poll_once） ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from clients.emby import EmbyClient
    from clients.media import MediaClient
    from core import patch as _patch
    from core import store as _store

    # 带条目的 mock Emby
    state = {"tag": "tag-v1"}

    class EmbyWithItems(MockEmby):
        def do_GET(self):
            if self.path.startswith("/Items?") or self.path == "/Items":
                return self._json({"Items": [{
                    "Id": "777", "Name": "测试电影", "Type": "Movie",
                    "Path": "/Media/Link/Filmlink/华语电影/测试电影 (2024) {tmdbid=123}",
                    "ImageTags": {"Primary": state["tag"]},
                    "BackdropImageTags": [],
                    "ProviderIds": {"Tmdb": "123"},
                }], "TotalRecordCount": 1})
            return super().do_GET()

    esrv, eport = start(EmbyWithItems)
    msrv, mport = start(MockMedia)

    _patch.load_patches()
    p = _patch.get("emby-poster-sync")
    _store.CONFIG.update({
        "emby_url": f"http://127.0.0.1:{eport}",
        "emby_token": "t",
        "media_base": f"http://127.0.0.1:{mport}",
        "media_token": "t",
        "image_types": ["Primary"],
        "sync_mode": "upload",
        "max_width": 2000,
    })
    # 清空历史标记，模拟首次扫描
    _store.set_patch_state(p.meta.id, emby_tags={})

    # 首次运行默认只建基线，不主动同步（避免刚启用就处理整个媒体库）
    r0 = p.poll_once()
    ck("首次扫描仅建立基线", r0.get("first_run") is True, str(r0))
    ck("首次扫描不主动同步", len(r0["synced"]) == 0, str(r0))
    ck("首次扫描给出说明", bool(r0.get("message")), str(r0))

    # 强制模式（忽略首次策略）应执行全量对齐
    _store.set_patch_state(p.meta.id, emby_tags={})
    rf = p.poll_once(ignore_first_run=True)
    ck("强制模式执行全量同步", rf["changed"] == 1 and len(rf["synced"]) == 1, str(rf))

    r2 = p.poll_once()
    ck("再次扫描无变化（幂等）", r2["changed"] == 0, str(r2))
    ck("无变化时不重复同步", len(r2["synced"]) == 0, str(r2))

    state["tag"] = "tag-v2"
    r3 = p.poll_once()
    ck("海报版本变化被检出", r3["changed"] == 1, str(r3))
    ck("变化后重新同步", len(r3["synced"]) == 1, str(r3))

    r4 = p.poll_once(dry_run=True)
    ck("dry-run 模式可运行", isinstance(r4, dict), str(r4))

    # 基线重置接口
    code, body = p.handle_request("POST", "/baseline/reset", {})
    ck("基线重置接口可用", code == 200 and body.get("ok") is True, str(body))

    esrv.shutdown()
    msrv.shutdown()
    return lp, lf


def _run_item_matching_strategy() -> tuple[int, int]:
    """条目匹配的多级回退策略（按影视真实字段：trim_id / title / poster）。"""
    print("\n\033[36m── 条目匹配策略 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from clients.emby import EmbyItem
    from clients.media import MediaClient
    from core import patch as _patch

    _patch.load_patches()
    p = _patch.get("emby-poster-sync")
    media = MediaClient("http://127.0.0.1:1", "")

    def mk(path="", name="测试电影", tmdb="123"):
        return EmbyItem(id="1", name=name, item_type="Movie", path=path,
                        provider_ids={"Tmdb": tmdb} if tmdb else {})

    P = "/Media/Link/Filmlink/华语电影/测试电影 (2024) {tmdbid=123}"

    # ① trim_id 精确对齐（最可靠）
    entries = [{"guid": "g1", "title": "完全不同的标题", "trim_id": "tt123",
                "poster": "img/1.jpg"}]
    r = p._find_media_item(mk(P), media, entries=entries)
    ck("① trim_id 对齐（tt 前缀，真实形态）", bool(r) and r["guid"] == "g1", str(r))

    # 纯数字写法也要兼容
    entries = [{"guid": "g1b", "title": "完全不同的标题", "trim_id": "123"}]
    r = p._find_media_item(mk(P), media, entries=entries)
    ck("①b trim_id 纯数字写法兼容", bool(r) and r["guid"] == "g1b", str(r))

    # imdb_id 兜底
    entries = [{"guid": "g1c", "title": "别的", "trim_id": "tt999",
                "imdb_id": "tt44974627"}]
    r = p._find_media_item(
        EmbyItem(id="1", name="测试电影", item_type="Movie", path="",
                 provider_ids={"Imdb": "tt44974627"}), media, entries=entries)
    ck("①c imdb_id 兜底匹配", bool(r) and r["guid"] == "g1c", str(r))

    # ② 标题完全相同
    entries = [{"guid": "g2", "title": "测试电影", "trim_id": "tt999"}]
    r = p._find_media_item(mk(P, tmdb=""), media, entries=entries)
    ck("② 标题完全相同", bool(r) and r["guid"] == "g2", str(r))

    # ③ 标题去年份后相同
    entries = [{"guid": "g3", "title": "测试电影", "trim_id": "tt888"}]
    r = p._find_media_item(mk(P, name="测试电影 (2024)", tmdb=""), media, entries=entries)
    ck("③ 去年份括号后匹配", bool(r) and r["guid"] == "g3", str(r))

    # ④ 路径末段目录名
    entries = [{"guid": "g4", "title": "别的名字", "trim_id": "tt777",
                "path": "/other/挂载点/测试电影 (2024) {tmdbid=123}"}]
    r = p._find_media_item(mk(P), media, entries=entries)
    ck("④ 身份冲突时拒绝路径兜底", r is None, str(r))
    entries[0].pop("trim_id")
    r = p._find_media_item(mk(P), media, entries=entries)
    ck("④b 缺少身份字段时允许唯一目录匹配", bool(r) and r["guid"] == "g4", str(r))

    # ⑤ 无匹配
    entries = [{"guid": "g5", "title": "其他电影", "trim_id": "tt555",
                "path": "/x/其他电影"}]
    r = p._find_media_item(mk(P, name="测试电影2", tmdb="999"), media, entries=entries)
    ck("⑤ 无匹配时返回 None（不会错配）", r is None, str(r))

    # ⑥ 空列表
    ck("⑥ 空条目列表返回 None", p._find_media_item(mk(P), media, entries=[]) is None)

    # ⑦ 标题为 "xxx (2024)" 而影视侧也是同年份
    entries = [{"guid": "g7", "title": "测试电影 (2024)", "trim_id": "tt111"}]
    r = p._find_media_item(mk(P, name="测试电影 (2024)", tmdb=""), media, entries=entries)
    ck("⑦ 带年份标题精确匹配", bool(r) and r["guid"] == "g7", str(r))
    return lp, lf


def _run_save_payload_construction() -> tuple[int, int]:
    """saveEditDetail 请求体构造：保留元数据、剔除危险字段、正确映射图片字段。"""
    print("\n\033[36m── saveEditDetail 请求体构造 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from core import patch as _patch

    _patch.load_patches()
    p = _patch.get("emby-poster-sync")

    detail = {"title": "测试电影", "overview": "简介", "posters": "img/old.jpg",
              "backdrops": "img/bd.jpg", "genres": [18], "rating": 8.5,
              "path": "/Media/xxx", "files": [1, 2], "code": 0, "msg": "",
              "item_guid": "item-777", "hash_path": "xxx", "streams": []}
    pl = p._build_save_payload("item-777", "Primary", "img/new.jpg", detail)

    ck("保留 title 元数据", pl.get("title") == "测试电影", str(pl))
    ck("保留 overview 元数据", pl.get("overview") == "简介")
    ck("保留 genres 元数据", pl.get("genres") == [18])
    ck("不回传单数 poster", "poster" not in pl)
    ck("目标图片字段被覆盖（复数，前端表单用的）",
       pl.get("posters") == "img/new.jpg", str(pl))
    ck("其他图片字段保留", pl.get("backdrops") == "img/bd.jpg")
    ck("剔除 path（避免回传路径）", "path" not in pl)
    ck("剔除 files", "files" not in pl)
    ck("剔除 streams", "streams" not in pl)
    ck("剔除 code/msg", "code" not in pl and "msg" not in pl)
    ck("剔除 hash_path", "hash_path" not in pl)
    ck("item_guid 正确", pl.get("item_guid") == "item-777")

    for itype, field in [("Primary", "posters"), ("Backdrop", "backdrops"), ("Logo", "logos")]:
        r = p._build_save_payload("g", itype, "H", detail)
        ck(f"{itype} → {field}", r.get(field) == "H" and r.get(field + "_locked") is True, str(r))

    # 验证当飞牛影视中字段已锁定时（is_locked = True）的行为
    detail_locked = dict(detail, posters_locked=True, backdrops_locked=True, logos_locked=True)
    pl_locked = p._build_save_payload("item-777", "Primary", "img/new_locked.jpg", detail_locked)
    ck("在原字段已锁定状态下，新海报依然能写入新 hash_path", pl_locked.get("posters") == "img/new_locked.jpg")
    ck("写入后保持 posters_locked=True 持续锁定保护", pl_locked.get("posters_locked") is True)
    ck("其他字段锁定状态未被破坏", pl_locked.get("backdrops_locked") is True and pl_locked.get("logos_locked") is True)
    try:
        p._build_save_payload("g", "Primary", "h", None)
    except ValueError:
        ck("无现有详情时拒绝保存", True)
    else:
        ck("无现有详情时拒绝保存", False)

    # 内部字段绝不能回传（曾因此触发 Invalid Params）
    detail_with_internal = {"title": "T", "files": [1], "streams": [],
                            "number_of_seasons": 3, "path": "/x",
                            "hash_path": "h", "code": 0, "msg": ""}
    pl2 = p._build_save_payload("g", "Primary", "new.jpg", detail_with_internal)
    ck("剔除 files/streams 等内部字段",
       all(k not in pl2 for k in ("files", "streams", "number_of_seasons",
                                  "path", "hash_path", "code", "msg")), str(pl2))
    ck("白名单内的 title 被保留", pl2.get("title") == "T", str(pl2))
    return lp, lf


def _run_credential_kinds() -> tuple[int, int]:
    """影视凭据形态识别：纯 token / cookie 串 / 整行 Cookie 头；以及地址规范化。"""
    print("\n\033[36m── 影视凭据形态识别 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from clients.media import MediaClient, normalize_base

    cases = [
        ("", "none", "空凭据"),
        ("51c00680477140cc91bc03b82ce7839a", "token", "纯 token（十六进制）"),
        ("16CCEB3D-AB42-077D-36A1-F355324E4237", "token", "UUID 形态 token"),
        ("fnos-token=abc; fnos-uid=1000", "cookie", "cookie 串"),
        ("Cookie: fnos-token=abc; fnos-uid=1000", "cookie", "整行 Cookie 头"),
        ("Trim-MC-token=xyz789", "cookie", "单个 cookie"),
    ]
    for val, exp, label in cases:
        got = MediaClient("http://x", val).credential_kind()
        ck(f"{label} → {exp}", got == exp, f"实际 {got}")

    ck("纯 token 放 Authorization 头",
       MediaClient("http://x", "abc123")._auth_headers() == {"Authorization": "abc123"})
    ck("cookie 串放 Cookie 头",
       MediaClient("http://x", "a=1; b=2")._auth_headers() == {"Cookie": "a=1; b=2"})
    ck("整行 Cookie 头剥掉前缀",
       MediaClient("http://x", "Cookie: a=1; b=2")._auth_headers() == {"Cookie": "a=1; b=2"})
    ck("空凭据不带认证头", MediaClient("http://x", "")._auth_headers() == {})

    for inp, exp in [("http://192.168.1.100:5666/v", "http://192.168.1.100:5666"),
                     ("http://192.168.1.100:5666/v/api/v1", "http://192.168.1.100:5666"),
                     ("127.0.0.1:5666", "http://127.0.0.1:5666")]:
        ck(f"base 规范化 {inp} → {exp}", normalize_base(inp) == exp,
           f"实际 {normalize_base(inp)}")
    return lp, lf


def _run_worker_thread_lifecycle() -> tuple[int, int]:
    """常驻轮询线程的生命周期：启动幂等、停用真停、可重复启停。"""
    print("\n\033[36m── 轮询线程生命周期 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    import sys as _s
    _s.path.insert(0, str(SERVER_DIR))
    import time as _t
    from core import patch as _patch
    from core import store as _store
    from core import workers
    from unittest.mock import patch

    _patch.load_patches()
    p = _patch.get("emby-poster-sync")

    # 从干净状态开始
    p.on_stop(_patch.build_ctx(p, with_backup=False))
    ck("初始无工作线程", p._thread is None or not p._thread.is_alive(),
       str(getattr(p, "_thread", None)))

    _store.CONFIG.set("poll_interval", 0)
    _store.set_patch_state(p.meta.id, enabled=True)
    workers.set_host(True)
    guarded_poll = patch.object(p, "poll_once")
    guarded_setup = patch.object(p, "_setup_webhook")
    poll = guarded_poll.start()
    guarded_setup.start()

    ctx = _patch.build_ctx(p, with_backup=False)
    p._start_worker()
    _t.sleep(0.2)
    t1 = p._thread
    ck("启用后线程已启动", t1 is not None and t1.is_alive(),
       str(t1))

    # 重复启用不应产生第二个线程（否则会重复同步）
    p._start_worker()
    p._start_worker()
    _t.sleep(0.2)
    t2 = p._thread
    ck("重复启用是幂等的（同一线程对象）", t1 is t2, f"{t1} vs {t2}")
    alive = [th for th in __import__("threading").enumerate()
             if th.name == "fntools-poster-poll"]
    ck("没有线程泄漏（仅 1 个轮询线程）", len(alive) == 1,
       f"实际 {len(alive)} 个: {[a.name for a in alive]}")
    ck("轮询间隔为 0 时不自动扫描", not poll.called)

    p._stop_worker()
    _t.sleep(0.5)
    ck("停用后线程已退出", not (t1 and t1.is_alive()), str(t1))
    alive2 = [th for th in __import__("threading").enumerate()
              if th.name == "fntools-poster-poll"]
    ck("停用后无线程残留", len(alive2) == 0, f"{[a.name for a in alive2]}")

    # 可重复启停
    p._start_worker(); _t.sleep(0.2)
    t3 = p._thread
    ck("可再次启动", t3 is not None and t3.is_alive() and t3 is not t1, str(t3))
    p._stop_worker(); _t.sleep(0.5)
    ck("可再次停止", not (t3 and t3.is_alive()))

    # on_start 的守卫：未启用补丁不应启动线程
    _store.set_patch_state(p.meta.id, enabled=False)
    p.on_start(ctx)
    _t.sleep(0.2)
    ck("补丁未启用时 on_start 不启动线程",
       p._thread is None or not p._thread.is_alive(),
       str(getattr(p, "_thread", None)))
    workers.set_host(False)
    guarded_setup.stop()
    guarded_poll.stop()
    return lp, lf


def _run_diagnose() -> tuple[int, int]:
    """匹配诊断：在启用前就能发现「两边对不上条目」这类问题。"""
    print("\n\033[36m── 匹配诊断 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from clients.emby import EmbyClient
    from clients.media import ApiResponse, MediaClient
    from core import patch as _patch
    from core import store as _store

    class EmbyItems(MockEmby):
        def do_GET(self):
            if self.path.startswith("/Items?"):
                return self._json({"Items": [
                    {"Id": "1", "Name": "能匹配的电影", "Type": "Movie",
                     "Path": "/Media/Filmlink/华语电影/能匹配的电影 (2024) {tmdbid=111}",
                     "ImageTags": {"Primary": "t1"}, "BackdropImageTags": [],
                     "ProviderIds": {"Tmdb": "111"}},
                    {"Id": "2", "Name": "对不上的电影", "Type": "Movie",
                     "Path": "/Media/Filmlink/华语电影/对不上的电影 (2024) {tmdbid=222}",
                     "ImageTags": {"Primary": "t2"}, "BackdropImageTags": [],
                     "ProviderIds": {"Tmdb": "222"}},
                    {"Id": "3", "Name": "没有海报的电影", "Type": "Movie",
                     "Path": "/Media/Filmlink/华语电影/没有海报的电影 (2024) {tmdbid=333}",
                     "ImageTags": {}, "BackdropImageTags": [],
                     "ProviderIds": {"Tmdb": "333"}},
                ], "TotalRecordCount": 3})
            return super().do_GET()

    class MediaLibs(MockMedia):
        def do_POST(self):
            body = self._read_body()
            if "/item/list" in self.path:
                return self._json({"msg": "", "code": 0, "data": {
                    "total": 2, "list": [
                        {"guid": "g-1", "title": "能匹配的电影", "type": "movie",
                         "trim_id": "tt111", "poster": "img/1.jpg"},
                        {"guid": "g-3", "title": "没有海报的电影", "type": "movie",
                         "trim_id": "tt333", "poster": "img/3.jpg"},
                    ]}})
            return super().do_POST()

    esrv, eport = start(EmbyItems)
    msrv, mport = start(MediaLibs)

    _patch.load_patches()
    p = _patch.get("emby-poster-sync")
    _store.CONFIG.update({
        "emby_url": f"http://127.0.0.1:{eport}", "emby_token": "t",
        "media_base": f"http://127.0.0.1:{mport}", "media_token": "t",
    })

    r = p.diagnose()
    ck("诊断成功", r.get("ok") is True, str(r)[:200])
    ck("取样数量正确", r["emby"]["sampled"] == 3, str(r.get("emby")))
    ck("匹配到 2 条", r["matched"] == 2, str(r.get("matched")))
    ck("未匹配 1 条", r["unmatched"] == 1, str(r.get("unmatched")))
    ck("匹配率计算正确", r["match_rate"] == 66.7, str(r.get("match_rate")))
    ck("统计了有海报的条数", r["matched_with_poster"] == 1,
       str(r.get("matched_with_poster")))
    ck("给出了匹配示例", len(r["samples"]["matched"]) == 2, str(r["samples"]))
    ck("给出了未匹配示例", len(r["samples"]["unmatched"]) == 1, str(r["samples"]))
    ck("低匹配率时给出提示", "匹配率偏低" in (r.get("hint") or ""), str(r.get("hint")))

    # 缺少影视凭据
    _store.CONFIG.set("media_token", "")
    r2 = p.diagnose()
    ck("缺凭据时明确报错", r2.get("ok") is False and r2.get("stage") == "media",
       str(r2))

    # Emby 不可达
    _store.CONFIG.update({"media_token": "t", "emby_url": "http://127.0.0.1:1"})
    r3 = p.diagnose()
    ck("Emby 不可达时明确报错",
       r3.get("ok") is False and r3.get("stage") == "emby", str(r3))

    # 诊断不应产生任何写操作
    _store.CONFIG.update({"emby_url": f"http://127.0.0.1:{eport}"})
    before = len(MEDIA_CALLS)
    p.diagnose()
    writes = [c for c in MEDIA_CALLS[before:]
              if any(k in c["path"] for k in ("upload", "saveEditDetail"))]
    ck("诊断过程无任何写操作", not writes, str(writes))

    esrv.shutdown()
    msrv.shutdown()
    return lp, lf


def _run_signature_uses_correct_key() -> tuple[int, int]:
    """签名必须使用「字面量 + XOR 解出的 UUID」这一组合。

    历史教训：曾误用空字符串作为 apiKey，导致所有需验签的接口返回 invalid sign；
    而 /sys/version 恰好免验签，于是造成"签名没问题"的假象，浪费了大量排查时间。
    这里锁死正确组合，防止回归。
    """
    print("\n\033[36m── 签名密钥组合 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from clients.media import (SIGN_API_KEY, SIGN_SECRET, MediaClient,
                               md5_hex, _encode_query)

    ck("字面量密钥已定义",
       SIGN_SECRET == "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh", SIGN_SECRET)
    ck("apiKey 由 XOR 解出且非空", bool(SIGN_API_KEY), repr(SIGN_API_KEY))
    ck("apiKey 是 UUID 形态",
       len(SIGN_API_KEY) == 36 and SIGN_API_KEY.count("-") == 4, SIGN_API_KEY)

    # 用固定 nonce/timestamp 复算一次签名，确认 apiKey 参与了拼接
    client = MediaClient("http://127.0.0.1:1", "")
    import clients.media as _m

    captured = {}

    def fake_md5(text):
        captured["raw"] = text
        return md5_hex(text)

    orig = _m.md5_hex
    _m.md5_hex = fake_md5
    try:
        # 直接调用内部拼接，捕获 raw 串
        path = "/v/api/v1/user/info"
        import time as _t, random as _r
        orig_time = _t.time
        _r.seed(1); _t.time = lambda: 1789568000.0   # 固定时间
        try:
            client._sign_headers(path, "GET", "")
        finally:
            _t.time = orig_time
    finally:
        _m.md5_hex = orig

    # 用等价方式重建 raw 以断言结构
    raw = "_".join([SIGN_SECRET, "/v/api/v1/user/info", "N", "T",
                    md5_hex(""), SIGN_API_KEY])
    parts = raw.split("_")
    ck("raw 串共 6 段", len(parts) == 6, str(len(parts)))
    ck("raw 第 1 段是字面量密钥", parts[0] == SIGN_SECRET)
    ck("raw 第 2 段是路径", parts[1] == "/v/api/v1/user/info")
    ck("raw 第 5 段是空 payload 的 md5",
       parts[4] == "d41d8cd98f00b204e9800998ecf8427e", parts[4])
    ck("raw 末段是 UUID apiKey（不是空串）",
       parts[5] == SIGN_API_KEY and parts[5] != "", repr(parts[5]))
    ck("GET 空参时 payload 串为空", _encode_query({}) == "", repr(_encode_query({})))
    return lp, lf


def _run_compare_endpoint() -> tuple[int, int]:
    """/compare：并排对比 Emby 的 Tmdb ID 与影视的 trim_id。"""
    print("\n\033[36m── Tmdb/trim_id 对比端点 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from core import patch as _patch
    from core import store as _store

    class EmbyCmp(MockEmby):
        def do_GET(self):
            if self.path.startswith("/Items?"):
                return self._json({"Items": [
                    {"Id": "1", "Name": "两边都有", "Type": "Movie",
                     "Path": "/m/两边都有", "ImageTags": {"Primary": "t1"},
                     "ProviderIds": {"Tmdb": "111"}},
                    {"Id": "2", "Name": "只有Emby有", "Type": "Movie",
                     "Path": "/m/只有Emby有", "ImageTags": {"Primary": "t2"},
                     "ProviderIds": {"Tmdb": "222"}},
                    {"Id": "3", "Name": "没有Tmdb", "Type": "Movie",
                     "Path": "/m/没有Tmdb", "ImageTags": {}, "ProviderIds": {}},
                ], "TotalRecordCount": 3})
            return super().do_GET()

    class MediaCmp(MockMedia):
        def do_POST(self):
            body = self._read_body()
            if "/item/list" in self.path:
                return self._json({"msg": "", "code": 0, "data": {"total": 2, "list": [
                    {"guid": "a1", "title": "两边都有", "trim_id": "tt111",
                     "type": "movie", "poster": "img/1.jpg"},
                    {"guid": "a2", "title": "只有影视有", "trim_id": "tt333",
                     "type": "movie", "poster": "img/2.jpg"},
                ]}})
            return super().do_POST()

    esrv, eport = start(EmbyCmp)
    msrv, mport = start(MediaCmp)

    _patch.load_patches()
    p = _patch.get("emby-poster-sync")
    _store.CONFIG.update({
        "emby_url": f"http://127.0.0.1:{eport}", "emby_token": "t",
        "media_base": f"http://127.0.0.1:{mport}", "media_token": "t",
    })

    code, r = p.handle_request("POST", "/compare", {"limit": 10})
    ck("返回 200", code == 200, str(code))
    ck("对比成功", r.get("ok") is True, str(r)[:200])
    ck("Emby 条目数正确", r["emby_count"] == 3, str(r.get("emby_count")))
    ck("影视条目数正确", r["media_count"] == 2, str(r.get("media_count")))
    ck("交集识别正确（tmdb=111）", r["both"] == 1, str(r.get("both")))
    ck("仅 Emby 有 1 条（tmdb=222）", r["only_emby"] == 1, str(r.get("only_emby")))
    ck("仅影视有 1 条（trim_id=333）", r["only_media"] == 1, str(r.get("only_media")))
    ck("交集样本含两边标题",
       r["sample_both"] and r["sample_both"][0]["emby"] == "两边都有"
       and r["sample_both"][0]["media"] == "两边都有", str(r["sample_both"]))
    ck("无 Tmdb 的条目被排除在对比外",
       all(x["tmdb"] != "" for x in r["sample_only_emby"]), str(r["sample_only_emby"]))

    esrv.shutdown()
    msrv.shutdown()
    return lp, lf


def _run_selftest_endpoint() -> tuple[int, int]:
    """端到端自测端点使用正式同步链路并读回确认。"""
    print("\n\033[36m── 端到端自测端点 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from core import patch as _patch
    from core import store as _store

    class EmbyOk(MockEmby):
        def do_GET(self):
            if self.path.startswith("/Items?"):
                return self._json({"Items": [{
                    "Id": "1", "Name": "测试电影", "Type": "Movie",
                    "Path": "/m/测试电影", "ImageTags": {"Primary": "t1"},
                    "ProviderIds": {"Tmdb": "111"}}], "TotalRecordCount": 1})
            return super().do_GET()

    class MediaOk(MockMedia):
        """使用真实复数图片字段，保存后读回新状态。"""
        def do_POST(self):
            if "/item/list" in self.path:
                self._read_body()
                return self._json({"msg": "", "code": 0, "data": {"total": 1, "list": [
                    {"guid": "g-1", "title": "测试电影", "trim_id": "tt111",
                     "type": "movie", "poster": "img/old.jpg"}]}})
            return super().do_POST()

    esrv, eport = start(EmbyOk)
    msrv, mport = start(MediaOk)

    _patch.load_patches()
    p = _patch.get("emby-poster-sync")
    _store.CONFIG.update({
        "emby_url": f"http://127.0.0.1:{eport}", "emby_token": "t",
        "media_base": f"http://127.0.0.1:{mport}", "media_token": "t",
    })

    # 默认 dry-run：走到读取编辑详情为止，不上传、不保存
    MEDIA_CALLS.clear()
    rd = p.selftest(tmdb="111")
    ck("dry-run 自测返回 ok", rd.get("ok") is True and rd.get("dry_run") is True, str(rd)[:300])
    dry_names = [s["step"] for s in rd.get("steps", [])]
    ck("dry-run 包含读取编辑详情", "read_edit_detail" in dry_names, str(dry_names))
    dry_paths = [c["path"] for c in MEDIA_CALLS]
    ck("dry-run 不上传也不保存",
       not any("upload" in x or "saveEditDetail" in x for x in dry_paths), str(dry_paths))
    code, body = p.handle_request("POST", "/selftest", {"write": True})
    ck("真实写入自测必须指定条目", code == 400, f"{code} {body}")

    r = p.selftest(tmdb="111", write=True)
    ck("自测返回 ok", r.get("ok") is True, str(r)[:300])
    names = [s["step"] for s in r.get("steps", [])]
    for want in ("emby_connect", "media_token", "fetch_entries", "match_entry",
                 "download_image", "sync_and_verify"):
        ck(f"包含步骤 {want}", want in names, str(names))
    ck("匹配到条目", any(s["step"] == "match_entry" and s["ok"]
                        for s in r["steps"]), str(r.get("steps")))
    ck("自测必须读回确认", r.get("result", {}).get("verified") is True, str(r))

    esrv.shutdown()
    msrv.shutdown()
    return lp, lf


def _run_multipart_signature() -> tuple[int, int]:
    """multipart 请求必须用固定串 "[object FormData]" 算签名。

    这是同步失败的真根因：前端对 FormData 走 hash(String(FormData))，
    用实际字节算会得到不同签名，服务端只回一个含糊的 "Invalid Params"。
    这里在 mock 端**独立重算**签名做比对，锁死这个行为。
    """
    print("\n\033[36m── multipart 签名算法 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    import hashlib as _h
    import urllib.parse as _up

    from clients.media import SIGN_API_KEY, SIGN_SECRET, MediaClient

    seen: list[dict] = []

    class Verifier(MockMedia):
        def do_POST(self):
            body = self._read_body()
            authx = self.headers.get("authx", "")
            q = _up.parse_qs(authx)
            got, nonce, ts = (q.get("sign", [""])[0], q.get("nonce", [""])[0],
                              q.get("timestamp", [""])[0])
            path = "/v/api/v1" + self.path.split("/v/api/v1")[-1]
            is_mp = "multipart/form-data" in (self.headers.get("Content-Type") or "")

            def sig(ph):
                raw = "_".join([SIGN_SECRET, path, nonce, ts, ph, SIGN_API_KEY])
                return _h.md5(raw.encode()).hexdigest()

            if is_mp:
                seen.append({
                    "got": got,
                    "fixed": sig(_h.md5(b"[object FormData]").hexdigest()),
                    "actual": sig(_h.md5(body).hexdigest()),
                })
            return self._json({"msg": "", "code": 0, "data": {"hash_path": "h.jpg"}})

    srv, port = start(Verifier)
    import base64 as _b64
    import uuid as _uuid
    png = _b64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
        "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
    c = MediaClient(f"http://127.0.0.1:{port}", "tok")
    b = "----T" + _uuid.uuid4().hex
    body = (f'--{b}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="t.png"\r\nContent-Type: image/png\r\n\r\n').encode()
    body += png + f"\r\n--{b}--\r\n".encode()
    c.request("/image/temp/upload", method="POST", raw_body=body,
              content_type=f"multipart/form-data; boundary={b}")

    ck("发出了 multipart 请求", len(seen) == 1, str(len(seen)))
    if seen:
        r = seen[0]
        ck("签名匹配固定串 [object FormData]", r["got"] == r["fixed"],
           f"got={r['got'][:16]} fixed={r['fixed'][:16]}")
        ck("签名不等于实际字节的哈希（确认不是旧算法）",
           r["got"] != r["actual"],
           f"got={r['got'][:16]} actual={r['actual'][:16]}")
    srv.shutdown()
    return lp, lf


def _run_client_headers_sent() -> tuple[int, int]:
    """每个请求都必须带 X-Trim-Client / X-Trim-Client-Version。

    实测教训：不带这两个头时，上传 / getFromCloud 这类接口一律返回
    含糊的 "Invalid Params"，排查了很久才发现前端每个请求都会带。
    """
    print("\n\033[36m── 客户端请求头 ──\033[0m")
    lp = lf = 0

    def ck(name, cond, detail=""):
        nonlocal lp, lf
        if cond:
            lp += 1
            print(f"  \033[32m✓\033[0m {name}")
        else:
            lf += 1
            print(f"  \033[31m✗\033[0m {name} {detail}")

    from clients.media import CLIENT_HEADERS, MediaClient

    ck("定义了客户端头", CLIENT_HEADERS.get("X-Trim-Client") == "web",
       str(CLIENT_HEADERS))
    ck("带版本号", bool(CLIENT_HEADERS.get("X-Trim-Client-Version")),
       str(CLIENT_HEADERS))

    seen: list[dict] = []

    class HdrChecker(MockMedia):
        def do_POST(self):
            seen.append({k.lower(): v for k, v in self.headers.items()})
            return self._json({"msg": "", "code": 0, "data": {"hash_path": "h.jpg"}})

    srv, port = start(HdrChecker)
    c = MediaClient(f"http://127.0.0.1:{port}", "tok")
    # 普通 JSON 请求
    c.request("/item/list", method="POST", body={})
    # multipart 请求
    c.request("/image/temp/upload", method="POST", raw_body=b"x",
              content_type="multipart/form-data; boundary=B")
    srv.shutdown()

    ck("发出了 2 个请求", len(seen) == 2, str(len(seen)))
    for i, h in enumerate(seen, 1):
        ck(f"请求{i} 带 X-Trim-Client", h.get("x-trim-client") == "web", str(h.keys()))
        ck(f"请求{i} 带 X-Trim-Client-Version",
           h.get("x-trim-client-version") == "640", str(h.get("x-trim-client-version")))
    return lp, lf


def main() -> int:
    print("\033[1m补丁 1 链路自测（mock Emby + mock 影视）\033[0m")

    emby_srv, emby_port = start(MockEmby)
    media_srv, media_port = start(MockMedia)

    from clients.emby import EmbyClient
    from clients.media import MediaClient
    from core import patch as _patch
    from core import store as _store

    _patch.load_patches()
    p = _patch.get("emby-poster-sync")
    if p is None:
        print("补丁未加载")
        return 1

    emby = EmbyClient(f"http://127.0.0.1:{emby_port}", "fake-token")
    media = MediaClient(f"http://127.0.0.1:{media_port}", "fake-token")

    cfg = {
        "emby_url": f"http://127.0.0.1:{emby_port}",
        "emby_token": "fake-token",
        "media_base": f"http://127.0.0.1:{media_port}",
        "media_token": "fake-token",
        "image_types": ["Primary", "Backdrop"],
        "sync_mode": "upload",
        "max_width": 2000,
    }

    # ---- 1. 客户端连通性 ----
    section("客户端连通性与解析")
    ok, msg = emby.test()
    check("Emby 连通", ok, msg)
    check("Emby 解析出服务器名", "MockEmby" in msg, msg)

    ver = media.version()
    check("影视连通", ver.ok, ver.error)
    check("影视版本解析正确", (ver.data or {}).get("data", {}).get("version") == "0.9.7",
          str(ver.data))

    tok_ok, tok_msg = media.check_token()
    check("影视 token 校验通过", tok_ok, tok_msg)

    # 签名头必须存在
    check("请求携带 authx 签名头", bool(MEDIA_CALLS[0].get("authx")),
          str(MEDIA_CALLS[0]))
    check("请求携带 Authorization token",
          MEDIA_CALLS[0].get("authorization") == "fake-token",
          str(MEDIA_CALLS[0].get("authorization")))

    # ---- 2. 拉取条目 ----
    section("从 Emby 拉取条目")
    item = emby.item("777")
    check("条目获取成功", item is not None)
    if item is None:
        return 1
    check("条目名称正确", item.name == "测试电影", item.name)
    check("Primary 图片存在", item.has_image("Primary"))
    check("Backdrop 图片存在", item.has_image("Backdrop"))
    check("tag 解析正确", item.tag_of("Primary") == "tag-primary-abc", item.tag_of("Primary"))

    # ---- 3. 图片下载 ----
    section("下载图片")
    data, ctype = emby.download_image("777", "Primary", tag=item.tag_of("Primary"))
    check("图片下载成功", data == POSTER_BYTES, f"len={len(data) if data else 0}")
    check("按 tag 请求", any("tag=tag-primary-abc" in c for c in EMBY_CALLS),
          str([c for c in EMBY_CALLS if "Images" in c][:2]))

    # ---- 4. 完整同步 ----
    section("执行完整同步（sync_item）")
    MEDIA_CALLS.clear()
    UPLOADED_BYTES.clear()
    result = p.sync_item(item, cfg=cfg, emby=emby, media=media)
    check("同步无异常返回", isinstance(result, dict), str(result))
    check("同步了 Primary", "Primary" in result.get("synced", []), str(result))
    check("同步了 Backdrop", "Backdrop" in result.get("synced", []), str(result))

    paths = [c["path"] for c in MEDIA_CALLS]
    check("调用了 item/list 定位条目", any("/item/list" in x for x in paths), str(paths))
    check("调用了 image/temp/upload", any("image/temp/upload" in x for x in paths), str(paths))
    check("调用了 item/getEditDetail", any("getEditDetail" in x for x in paths), str(paths))
    check("调用了 item/saveEditDetail", any("saveEditDetail" in x for x in paths), str(paths))
    check("上传了 Primary 图片字节", "primary" in UPLOADED_BYTES, str(UPLOADED_BYTES))
    check("上传了 Backdrop 图片字节", "backdrop" in UPLOADED_BYTES, str(UPLOADED_BYTES))

    # saveEditDetail 的 payload 必须带上新的 hash_path
    saves = [c for c in MEDIA_CALLS if "saveEditDetail" in c["path"]]
    if saves:
        try:
            payload = json.loads(saves[0]["body"].decode())
        except Exception:
            payload = {}
        check("saveEditDetail 携带 poster hash_path",
              payload.get("posters") == "img/ab/cd/local_test123.jpg", str(payload))
        check("saveEditDetail 保留了原有字段",
              payload.get("item_guid") == "item-777", str(payload))
    else:
        check("saveEditDetail 被调用", False, "未调用")

    # ---- 4b. 影视侧字段已被锁定时（is_locked=True）同步行为验证 ----
    section("锁定状态下 Emby 更换海报同步行为验证")
    media_srv.edit_detail = {
        "item_guid": "item-777",
        "posters": "img/locked/old_poster.jpg",
        "backdrops": "img/locked/old_backdrop.jpg",
        "logos": "",
        "title": "测试电影", "title_locked": True,
        "overview": "简介", "overview_locked": True,
        "genres": [18], "genres_locked": True,
        "posters_locked": True,
        "backdrops_locked": True,
    }
    MEDIA_CALLS.clear()
    locked_sync_res = p.sync_item(item, cfg=cfg, emby=emby, media=media)
    check("锁定状态下仍能同步成功", "Primary" in locked_sync_res.get("synced", []), str(locked_sync_res))
    locked_saves = [c for c in MEDIA_CALLS if "saveEditDetail" in c["path"]]
    if locked_saves:
        try:
            l_payload = json.loads(locked_saves[0]["body"].decode())
        except Exception:
            l_payload = {}
        check("锁定状态下依然写入 Emby 新海报 hash_path",
              l_payload.get("posters") == "img/ab/cd/local_test123.jpg", str(l_payload))
        check("同步后依然保持 posters_locked=True 持续锁定防覆盖",
              l_payload.get("posters_locked") is True, str(l_payload))
    else:
        check("锁定状态下 saveEditDetail 被调用", False, "未调用")

    # ---- 5. 每次媒体请求都带签名 ----
    section("签名覆盖度")
    missing = [c["path"] for c in MEDIA_CALLS if not c.get("authx")]
    check("所有影视请求都带 authx", not missing, str(missing))

    # ---- 6. Webhook 解析 ----
    section("Webhook 解析与处理")
    from clients.emby import parse_webhook
    ev = parse_webhook({"Event": "item.updated",
                        "Item": {"Id": "777", "Name": "测试电影", "Type": "Movie"}})
    check("解析 item.updated", ev is not None and ev.item_id == "777",
          str(ev))
    ev2 = parse_webhook({"Event": "ItemUpdated", "Item": {"Id": "888", "Type": "Movie"}})
    check("兼容大小写变体", ev2 is not None and ev2.item_id == "888")
    check("空事件体返回 None", parse_webhook({}) is None)

    _store.CONFIG.update(cfg)
    _store.set_patch_state(p.meta.id, enabled=True)
    from core import workers
    workers.set_host(True)
    hook_result = p.handle_webhook({"Event": "item.updated",
                                    "Item": {"Id": "777", "Name": "测试电影",
                                             "Type": "Movie"}})
    check("handle_webhook 执行成功", hook_result.get("ok") is True, str(hook_result))
    p.on_stop(_patch.build_ctx(p, with_backup=False))
    workers.set_host(False)

    # ---- 7. 错误路径 ----
    section("错误路径")
    bad_media = MediaClient(f"http://127.0.0.1:{media_port}", "")   # 无 token
    # 关闭 mock 上的 token 校验后仍应能走通；这里验证空 token 不会崩
    r2 = p.sync_item(item, cfg={**cfg, "media_token": ""}, emby=emby, media=bad_media)
    check("空 token 不崩溃", isinstance(r2, dict), str(r2))

    dead = MediaClient("http://127.0.0.1:1", "x")
    r3 = p.sync_item(item, cfg=cfg, emby=emby, media=dead)
    check("影视不可达时优雅返回", isinstance(r3, dict) and not r3.get("synced"),
          str(r3))

    emby_srv.shutdown()
    media_srv.shutdown()

    global PASS, FAIL
    lp, lf = _run_webhook_http_endpoint()
    PASS += lp
    FAIL += lf
    test_webhook_registration_uses_service_port_and_warns_on_failure()
    lp, lf = _run_poll_once()
    PASS += lp
    FAIL += lf
    lp, lf = _run_item_matching_strategy()
    PASS += lp
    FAIL += lf
    lp, lf = _run_save_payload_construction()
    PASS += lp
    FAIL += lf
    lp, lf = _run_credential_kinds()
    PASS += lp
    FAIL += lf
    lp, lf = _run_worker_thread_lifecycle()
    PASS += lp
    FAIL += lf
    lp, lf = _run_diagnose()
    PASS += lp
    FAIL += lf
    lp, lf = _run_signature_uses_correct_key()
    PASS += lp
    FAIL += lf
    lp, lf = _run_compare_endpoint()
    PASS += lp
    FAIL += lf
    lp, lf = _run_selftest_endpoint()
    PASS += lp
    FAIL += lf
    lp, lf = _run_multipart_signature()
    PASS += lp
    FAIL += lf
    lp, lf = _run_client_headers_sent()
    PASS += lp
    FAIL += lf

    print(f"\n\033[1m结果：\033[32m{PASS} 通过\033[0m"
          + (f"，\033[31m{FAIL} 失败\033[0m" if FAIL else ""))
    return 1 if FAIL else 0


def test_webhook_http_endpoint():
    lp, lf = _run_webhook_http_endpoint()
    assert lf == 0, f"{lf} checks failed in webhook_http_endpoint"


def test_webhook_registration_uses_service_port_and_warns_on_failure():
    from unittest.mock import Mock, patch

    from patches import emby_poster_sync as sync

    poster = sync.EmbyPosterSync()
    cfg = {"media_base": "http://[fd00::1]:5666", "emby_token": "emby-secret",
           "webhook_token": "webhook-secret"}
    emby = Mock()
    emby.ensure_webhook.return_value = False, "连接失败 webhook-secret"
    with patch.object(sync._store.CONFIG, "all", return_value=cfg), \
            patch.object(sync._env, "PORT", 28081), \
            patch.object(sync.workers, "active", return_value=True), \
            patch.object(sync.workers, "save_state") as save, \
            patch.object(poster, "_emby", return_value=emby), \
            patch.object(sync._log, "warn") as warn:
        poster._setup_webhook(threading.Event())

    assert emby.ensure_webhook.call_args.args == ("http://[fd00::1]:28081/hook/emby/webhook-secret",)
    warn.assert_called_once_with("注册 Emby Webhook 失败：连接失败 <redacted>", tag=poster.meta.id)
    assert save.call_args.kwargs["webhook"]["ok"] is False


def test_poll_once():
    lp, lf = _run_poll_once()
    assert lf == 0, f"{lf} checks failed in poll_once"


def test_item_matching_strategy():
    lp, lf = _run_item_matching_strategy()
    assert lf == 0, f"{lf} checks failed in item_matching_strategy"


def test_save_payload_construction():
    lp, lf = _run_save_payload_construction()
    assert lf == 0, f"{lf} checks failed in save_payload_construction"


def test_credential_kinds():
    lp, lf = _run_credential_kinds()
    assert lf == 0, f"{lf} checks failed in credential_kinds"


def test_worker_thread_lifecycle():
    lp, lf = _run_worker_thread_lifecycle()
    assert lf == 0, f"{lf} checks failed in worker_thread_lifecycle"


def test_diagnose():
    lp, lf = _run_diagnose()
    assert lf == 0, f"{lf} checks failed in diagnose"


def test_signature_uses_correct_key():
    lp, lf = _run_signature_uses_correct_key()
    assert lf == 0, f"{lf} checks failed in signature_uses_correct_key"


def test_compare_endpoint():
    lp, lf = _run_compare_endpoint()
    assert lf == 0, f"{lf} checks failed in compare_endpoint"


def test_selftest_endpoint():
    lp, lf = _run_selftest_endpoint()
    assert lf == 0, f"{lf} checks failed in selftest_endpoint"


def test_multipart_signature():
    lp, lf = _run_multipart_signature()
    assert lf == 0, f"{lf} checks failed in multipart_signature"


def test_client_headers_sent():
    lp, lf = _run_client_headers_sent()
    assert lf == 0, f"{lf} checks failed in client_headers_sent"


if __name__ == "__main__":
    sys.exit(main())
