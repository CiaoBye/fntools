"""FnTools HTTP REST API 与 Webhook 路由处理模块。"""
from __future__ import annotations

import json
import re
import ssl
import threading
import time
import urllib.parse
from typing import Any

from core import backup as _backup, env, log as _log, patch as _patch, store as _store


def handle_auth_status(h: Any, query: dict, srv: Any) -> None:
    req = srv._admin_auth_required()
    h.json(200, {"required": req, "authenticated": not req or bool(h._auth_kind()), "token_file": str(srv.ADMIN_TOKEN_FILE)})


def handle_auth_session(h: Any, query: dict, srv: Any) -> None:
    if not h._browser_context_allowed("/api/auth/session"):
        return h.json(403, {"error": "不允许其他网页调用此接口"})
    bearer, token = srv._extract_bearer(h.headers), srv._admin_token()
    if not bearer or not srv._safe_equal(bearer, token):
        _log.audit("auth.login", result="fail", detail="管理员令牌无效")
        return h.json(401, {"error": "管理员令牌无效"})
    cookie = f"{srv.SESSION_COOKIE}={srv._session_value(token)}; Path=/api/; HttpOnly; SameSite=Strict; Max-Age=86400"
    if srv._is_secure_request(h):
        cookie += "; Secure"
    _log.audit("auth.login", detail="管理员令牌登录成功")
    h._send(200, b'{"ok":true}', extra={"Set-Cookie": cookie})


def handle_auth_logout(h: Any, query: dict, srv: Any) -> None:
    revoke_err = ""
    for part in h.headers.get("Cookie", "").split(";"):
        name, sep, val = part.strip().partition("=")
        if sep and name == srv.SESSION_COOKIE and val:
            try:
                if srv._valid_session_signature(srv._admin_token(), val):
                    srv._revoke_session(val)
                    _log.audit("auth.logout", detail="已撤销当前会话")
            except (RuntimeError, OSError) as exc:
                _log.warn(f"撤销会话失败：{exc}", tag="auth")
                revoke_err = str(exc)
    clear = f"{srv.SESSION_COOKIE}=; Path=/api/; HttpOnly; SameSite=Strict; Max-Age=0"
    if srv._is_secure_request(h):
        clear += "; Secure"
    if revoke_err:
        return h._send(500, json.dumps({"ok": False, "error": f"注销失败（服务端撤销会话异常）：{revoke_err}"}, ensure_ascii=False).encode("utf-8"), extra={"Set-Cookie": clear})
    h._send(200, b'{"ok":true}', extra={"Set-Cookie": clear})


def handle_poster_preview(h: Any, provider: str, query: dict, srv: Any) -> None:
    from clients import image_format
    if not srv.is_poster_search_enabled():
        return h.json(409, {"error": "海报搜索补丁未启用"})
    path_arg = query.get("path", "")
    try:
        if provider == "tmdb":
            from clients.tmdb import TmdbClient, TmdbError
            try: content = TmdbClient("", proxy_url=_store.CONFIG.get("tmdb_proxy_url") or "").download(path_arg, size="w500")
            except (TmdbError, ValueError): return h.json(502, {"error": "TMDB 预览下载失败"})
        elif provider == "fn":
            from clients.fn_cloud import FnCloudClient, FnCloudError
            try: content = FnCloudClient().download(path_arg, **({"size": query["size"]} if query.get("size") else {}))
            except (FnCloudError, ValueError): return h.json(502, {"error": "飞牛原生海报预览下载失败"})
        else:
            from clients.fanart import FanartClient, FanartError
            try:
                proxy = _store.CONFIG.get("fanart_proxy_url") or _store.CONFIG.get("tmdb_proxy_url") or ""
                content = FanartClient("", proxy_url=proxy).download(path_arg, preview=True)
            except (FanartError, ValueError): return h.json(502, {"error": "Fanart 预览下载失败"})
    except ValueError:
        return h.json(502, {"error": "海报预览下载失败"})
    h._send(200, content, image_format.guess_preview_content_type(content), extra={"Cache-Control": "private, max-age=3600"})


def handle_docker_icon(h: Any, query: dict, srv: Any) -> None:
    source, name = str(query.get("source") or "hd"), str(query.get("name") or "")
    p = _patch.get({"compose": "compose-icons", "app": "fnos-app-icons"}.get(source, "docker-icon-manager"))
    content = None
    if p is not None and hasattr(p, "icon_bytes"):
        anon_cache_only = srv._admin_auth_required() and not h._auth_kind()
        if anon_cache_only:
            try: content = p.icon_bytes(source, name, cache_only=True)
            except TypeError: content = p.icon_bytes(source, name)
        else:
            content = p.icon_bytes(source, name)
    if not content:
        return h.json(404, {"error": "图标不存在或下载失败"})
    no_cache = source in {"app", "compose", "docker", "upload", "url", "reuse", "container", "image-fallback", "local"} or source.startswith("auto-")
    h._send(200, content, "image/png", extra={"Cache-Control": "no-cache" if no_cache else "private, max-age=86400"})


def handle_music_cover(h: Any, query: dict, srv: Any) -> None:
    kind, guid = str(query.get("kind") or "album").strip(), str(query.get("guid") or "").strip()
    p = _patch.get("music-year-review")
    res = p.cover_bytes(kind, guid) if (p is not None and hasattr(p, "cover_bytes")) else None
    if not res:
        return h.json(404, {"error": "封面不存在"})
    content, mime = res
    h._send(200, content, mime, extra={"Cache-Control": "private, max-age=86400"})


def handle_health(h: Any, query: dict, srv: Any) -> None:
    need, disk = env.version_drift()
    if need:
        srv._RESTART_STATE.update(required=True, disk_version=disk)
    h.json(200, {"ok": True, "uptime": int(time.time() - srv.START_TS), "version": env.APP_VERSION,
                 "code_version": disk or env.APP_VERSION, "restart_required": bool(srv._RESTART_STATE["required"]),
                 "interrupted_backups": srv._INTERRUPTED["count"]})


def handle_restart(h: Any, query: dict, srv: Any) -> None:
    need, disk = env.version_drift()
    if not need:
        return h.json(409, {"ok": False, "error": f"无需重启：当前运行的已是磁盘上的版本 {env.APP_VERSION}"})
    _log.warn(f"收到重启请求，将以新版本 {disk} 重新启动", tag="version")
    threading.Thread(target=lambda: (time.sleep(0.6), _log.info("服务发送 SIGTERM 以优雅退出并应用新版本", tag="version"), srv._request_shutdown()),
                     daemon=True, name="fntools-restart").start()
    h.json(200, {"ok": True, "message": f"服务正在重启以加载 {disk}，在途请求结束后将自动恢复", "target_version": disk})


def handle_env(h: Any, query: dict, srv: Any) -> None: h.json(200, env.describe())


def handle_version(h: Any, query: dict, srv: Any) -> None:
    detail = env.version_check_detail()
    h.json(200, {**detail, "probe": "；".join(f"{p} → {why}" for p, why in detail["candidates"])})


def handle_update_status(h: Any, query: dict, srv: Any) -> None:
    import server_updater as _upd
    h.json(200, _upd.get_status())


def handle_update_check(h: Any, query: dict, srv: Any) -> None:
    import server_updater as _upd
    h.json(200, _upd.check_for_updates())


def handle_update_apply(h: Any, query: dict, srv: Any) -> None:
    import server_updater as _upd
    res = _upd.apply_update(trigger="manual")
    h.json(200 if res.get("ok") else 409, res)


def handle_patches_list(h: Any, query: dict, srv: Any) -> None:
    h.json(200, {"patches": [srv.patch_view(p) for p in _patch.all_patches()]})


def handle_patches_enable_recommended(h: Any, query: dict, srv: Any) -> None:
    results = []
    for p in _patch.all_patches():
        if getattr(p.meta, "default_enabled", False):
            try:
                st = _patch.status_of(p)
                if st.available and not st.enabled:
                    res = _patch.enable(p)
                    results.append({"id": p.meta.id, "name": p.meta.name, "ok": res.ok, "message": res.message})
                elif st.enabled:
                    results.append({"id": p.meta.id, "name": p.meta.name, "ok": True, "message": "已处于启用状态"})
            except Exception as exc:
                results.append({"id": p.meta.id, "name": p.meta.name, "ok": False, "message": str(exc)})
    h.json(200, {"ok": True, "results": results})


def handle_patch_action(h: Any, method: str, path: str, query: dict, srv: Any) -> None:
    segs = path.split("/")
    pid, action = (segs[3] if len(segs) > 3 else ""), (segs[4] if len(segs) > 4 else "")
    if (p := _patch.get(pid)) is None:
        return h.json(404, {"error": f"补丁不存在：{pid}"})
    if not action and method == "GET": return h.json(200, srv.patch_view(p))
    if action == "enable" and method == "POST": return h.json(200, _patch.enable(p, dry_run=srv._as_bool(h.read_json().get("dry_run"))).to_dict())
    if action == "disable" and method == "POST":
        body = h.read_json()
        return h.json(200, _patch.disable(p, dry_run=srv._as_bool(body.get("dry_run")), force=srv._as_bool(body.get("force"))).to_dict())
    if action == "config" and method == "GET":
        keys = set((p.meta.config_schema or {}).keys())
        return h.json(200, {k: srv._mask(v) if k in srv.SECRET_KEYS and isinstance(v, str) else v for k, v in _store.CONFIG.all().items() if k in keys})
    if action == "logs" and method == "GET":
        return h.json(200, {"lines": _log.tail(env.APP_LOG, srv._int_arg(query.get("lines"), 100, lo=0))})
    h.json(404, {"error": f"未知操作：{action}"})


def handle_patch_custom(h: Any, method: str, path: str, query: dict, srv: Any) -> None:
    segs = path.split("/")
    pid, sub = (segs[3] if len(segs) > 3 else ""), ("/" + "/".join(segs[4:]) if len(segs) > 4 else "/")
    if (p := _patch.get(pid)) is None:
        return h.json(404, {"error": f"补丁不存在：{pid}"})
    body = h.read_json()
    if method == "GET" and query:
        body = {**query, **body}
    if (res := p.handle_request(method, sub, body)) is None:
        return h.json(404, {"error": f"补丁 {pid} 未实现 {sub}"})
    code, data = res
    if isinstance(data, str):
        return h.text(code, data, ctype="application/javascript; charset=utf-8" if sub.endswith(".js") else "text/plain; charset=utf-8")
    h.json(code, {"ok": code < 400, "data": data} if code >= 400 else data)


def handle_config(h: Any, method: str, query: dict, srv: Any) -> None:
    if method == "GET": return h.json(200, srv.public_config())
    if method != "POST": return h.json(405, {"error": "method not allowed"})
    body, updates, ignored, invalid = h.read_json(), {}, [], {}
    for k, v in body.items():
        if k == "clear_keys": continue
        if k not in srv.CONFIG_WHITELIST: ignored.append(str(k)[:64]); continue
        if k in srv.SECRET_KEYS and isinstance(v, str) and "*" in v: continue
        try: updates[k] = _store.coerce_config_value(k, v)
        except _store.ConfigValueError as exc: invalid[k] = str(exc)
    if isinstance(ck_list := body.get("clear_keys"), list):
        for ck in ck_list:
            if isinstance(ck, str) and ck in srv.SECRET_KEYS and ck in srv.CONFIG_WHITELIST and ck not in updates:
                updates[ck] = ""
    if invalid:
        return h.json(400, {"ok": False, "invalid": invalid, "error": "；".join(invalid.values())})
    cleared = _store.update_config(updates)
    if updates: _log.audit("config.update", detail=",".join([*updates, *cleared]))
    if cleared: _log.audit("config.credential_cleared", result="warn", detail="地址已变更：" + ",".join(cleared))
    h.json(200, {"ok": True, "config": srv.public_config(), "ignored": ignored, "cleared": cleared})


def handle_backups(h: Any, method: str, path: str, srv: Any) -> bool:
    if path == "/api/backups" and method == "GET":
        records, corrupt = _backup.scan_records()
        owners = _backup.active_backup_owners(records)
        items = [{
            "backup_id": r.backup_id, "patch_id": r.patch_id, "created_at": r.created_at, "reason": r.reason,
            "items": len(r.items), "applied": r.applied, "reverted": r.reverted, "phase": r.phase,
            "applied_at": r.applied_at, "reverted_at": r.reverted_at, "in_use_by": _backup.record_owner(r, owners),
        } for r in records]
        items.extend({
            "backup_id": c["backup_id"], "patch_id": "", "created_at": "", "reason": c["error"],
            "items": 0, "applied": False, "reverted": False, "phase": "corrupt",
            "applied_at": None, "reverted_at": None, "in_use_by": None,
        } for c in corrupt)
        h.json(200, {"backups": items})
        return True
    if path == "/api/backups/prune-reverted" and method == "POST":
        count = _backup.delete_reverted_records()
        h.json(200, {"ok": True, "count": count, "message": f"已清理 {count} 条已回滚备份记录"}); return True
    if m := re.fullmatch(r"/api/backups/([^/]+)/preview", path):
        if method != "GET": h.json(405, {"error": "method not allowed"}); return True
        res = _backup.preview_rollback(urllib.parse.unquote(m[1]))
        h.json(404, {"error": "备份记录不存在"}) if res is None else h.json(200, res); return True
    if (m := re.fullmatch(r"/api/backups/([^/]+)/rollback", path)) and method == "POST":
        res = _patch.rollback_backup(urllib.parse.unquote(m[1]), force=srv._as_bool(h.read_json().get("force")))
        h.json(404, {"error": "备份记录不存在"}) if res is None else h.json(200, {"ok": not (res["errors"] or res["skipped"]), **res}); return True
    if m := (re.fullmatch(r"/api/backups/([^/]+)", path) if method == "DELETE" else (re.fullmatch(r"/api/backups/([^/]+)/delete", path) if method == "POST" else None)):
        bid = urllib.parse.unquote(m[1])
        body = h.read_json() if method == "POST" else {}
        force = srv._as_bool(body.get("force"))
        with _backup.OPERATIONS:
            owner = _backup.in_use_by(bid)
            if owner == "state-unreadable":
                h.json(409, {"ok": False, "error": "状态文件损坏或不可读，拒绝删除备份记录"}); return True
            if owner and not force:
                h.json(409, {"ok": False, "in_use_by": owner, "can_force": True,
                             "error": f"该备份是补丁 {owner} 当前生效的恢复点，停用补丁或回滚后才能删除（如需放弃快照可强制删除）"}); return True
            ok = _backup.delete_record(bid, force=bool(force and owner))
        h.json(200, {"ok": True, "message": "备份记录已强制删除" if (force and owner) else "备份记录已删除"}) if ok else h.json(404, {"error": "备份记录不存在或删除失败"}); return True
    return False


def handle_rollback_all(h: Any, query: dict, srv: Any) -> None:
    h.json(200, _patch.rollback_everything(force=srv._as_bool(h.read_json().get("force"))))


def handle_logs(h: Any, query: dict, srv: Any) -> None:
    which = query.get("type") or "app"
    h.json(200, {"type": which, "lines": _log.tail(env.AUDIT_LOG if which == "audit" else env.APP_LOG, srv._int_arg(query.get("lines"), 200, lo=0))})


def handle_test_emby(h: Any, query: dict, srv: Any) -> None:
    from clients.emby import EmbyClient
    body, cfg = h.read_json(), _store.CONFIG.all()
    base, cfg_base, supplied = str(body.get("emby_url") or cfg.get("emby_url", "")).rstrip("/"), str(cfg.get("emby_url") or "").rstrip("/"), str(body.get("emby_token") or "")
    use_saved = not supplied or "*" in supplied
    if use_saved and base != cfg_base:
        return h.json(400, {"ok": False, "message": "测试其他 Emby 地址时必须提供新的 API Key"})
    ok, msg = EmbyClient(base, str(cfg.get("emby_token") or "") if use_saved else supplied).test()
    h.json(200, {"ok": ok, "message": msg})


def handle_media_login(h: Any, query: dict, srv: Any) -> None:
    from clients.media import MediaClient
    body = h.read_json()
    user, pwd = str(body.get("username") or "").strip(), str(body.get("password") or "")
    if not user or not pwd:
        return h.json(400, {"ok": False, "message": "请填写飞牛账号与密码"})
    configured = str(_store.CONFIG.all().get("media_base") or "http://127.0.0.1:5666")
    try: base = _store.coerce_config_value("media_base", str(body.get("media_base") or configured)) or configured
    except _store.ConfigValueError: base = ""
    if not base or not srv._is_private_base(base):
        return h.json(400, {"ok": False, "message": "影视地址必须是本机或内网 IP，已拒绝发送账号密码"})
    client = MediaClient(base, "")
    resp = client.login(user, pwd)
    if not resp.ok or not client.token:
        msg = resp.error or "登录失败"
        msg = "密码错误，请检查飞牛账号密码" if "Password Incorrect" in msg else ("账号不存在" if "not found" in msg.lower() else msg)
        _log.audit("media.login", result="fail", detail=f"user={user} {msg}")
        return h.json(200, {"ok": False, "message": msg})
    tok_ok, tok_msg = MediaClient(base, client.token).check_token()
    if not tok_ok:
        _log.audit("media.login", result="fail", detail=f"user={user} token 校验失败：{tok_msg}")
        return h.json(200, {"ok": False, "message": f"已获取凭据但校验失败：{tok_msg}"})
    _store.CONFIG.update({"media_base": base, "media_token": client.token})
    _log.audit("media.login", result="ok", detail=f"user={user} token 长度={len(client.token)}")
    h.json(200, {"ok": True, "message": "已自动获取并保存影视凭据", "token_preview": srv._mask(client.token)})


def handle_media_logout(h: Any, query: dict, srv: Any) -> None:
    _store.CONFIG.set("media_token", "")
    _log.audit("media.logout", detail="清除影视凭据")
    h.json(200, {"ok": True, "message": "已清除影视凭据"})


def handle_test_media(h: Any, query: dict, srv: Any) -> None:
    from clients.fn_cloud import FnCloudClient
    from clients.media import MediaClient, discover_local_token
    body, cfg = h.read_json(), _store.CONFIG.all()
    cfg_base = str(cfg.get("media_base") or "http://127.0.0.1:5666").rstrip("/")
    base, supplied = str(body.get("media_base") or cfg_base).rstrip("/"), str(body.get("media_token") or "")
    use_saved = not supplied or "*" in supplied
    if use_saved and base != cfg_base:
        return h.json(400, {"ok": False, "message": "测试其他影视地址时必须提供新的凭据"})
    token = str(cfg.get("media_token") or "") if use_saved else supplied
    if not token and (det := discover_local_token(base)):
        token = det
        if base.lower() == cfg_base.lower():
            _store.commit_discovered_media_token(base, token, expected_old_token="")
    client = MediaClient(base, token)
    ver = client.version()
    if not ver.ok:
        return h.json(200, {"ok": False, "message": ver.error or "无法连接"})
    v, compat_desc = (ver.data or {}).get("data", {}).get("version", ""), f"影视自检：{FnCloudClient().check_compatibility()['message']}"
    if not token:
        return h.json(200, {"ok": True, "message": f"服务可达（版本 {v}），但未自动读取到 Token；{compat_desc}"})
    tok_ok, tok_msg = client.check_token()
    h.json(200, {"ok": tok_ok, "message": f"版本 {v}；" + ("Token 有效（已自动获取）" if tok_ok else f"Token 无效：{tok_msg}") + f"；{compat_desc}"})


def handle_webhook(h: Any, method: str, path: str, srv: Any) -> None:
    if method != "POST":
        return h.json(405, {"error": "只接受 POST"})
    segs = path.split("/")
    if len(segs) == 4 and segs[1] == "hook" and segs[2] == "emby":
        expected = _store.CONFIG.get("webhook_token")
        if not isinstance(expected, str) or not expected or not srv._safe_equal(segs[3], expected):
            _log.warn("webhook token 不匹配，已拒绝", tag="hook")
            return h.json(403, {"error": "token 无效"})
        payload = h.read_json()
        if (p := _patch.get("emby-poster-sync")) is None:
            return h.json(404, {"error": "海报同步补丁未加载"})
        if not _store.patch_state(p.meta.id).get("enabled") or _store.CONFIG.get("sync_enabled") is False:
            return h.json(200, {"ok": False, "message": "海报同步补丁未启用，事件已忽略"})
        return h.json(200, p.handle_webhook(payload))
    h.json(404, {"error": "未知 webhook 路径"})


_EXACT_ROUTES: dict[tuple[str, str], Any] = {
    ("GET", "/api/auth/status"): handle_auth_status, ("POST", "/api/auth/session"): handle_auth_session,
    ("POST", "/api/auth/logout"): handle_auth_logout, ("GET", "/api/docker-icon"): handle_docker_icon,
    ("GET", "/api/music-cover"): handle_music_cover,
    ("GET", "/api/health"): handle_health, ("POST", "/api/restart"): handle_restart,
    ("GET", "/api/env"): handle_env, ("GET", "/api/version"): handle_version,
    ("GET", "/api/update/status"): handle_update_status, ("POST", "/api/update/check"): handle_update_check,
    ("POST", "/api/update/apply"): handle_update_apply,
    ("GET", "/api/patches"): handle_patches_list, ("POST", "/api/patches/enable-recommended"): handle_patches_enable_recommended,
    ("POST", "/api/rollback-all"): handle_rollback_all, ("POST", "/api/test/emby"): handle_test_emby,
    ("POST", "/api/media/login"): handle_media_login, ("POST", "/api/media/logout"): handle_media_logout,
    ("POST", "/api/test/media"): handle_test_media,
}
_PREVIEW_PROVIDERS = {"/api/tmdb-preview": "tmdb", "/api/fn-preview": "fn", "/api/fanart-preview": "fanart"}


def dispatch_api(h: Any, method: str, path: str, query: dict, srv: Any) -> None:
    if method == "GET" and path in _PREVIEW_PROVIDERS: return handle_poster_preview(h, _PREVIEW_PROVIDERS[path], query, srv)
    if (fn := _EXACT_ROUTES.get((method, path))) is not None: return fn(h, query, srv)
    if path == "/api/config": return handle_config(h, method, query, srv)
    if path == "/api/logs": return handle_logs(h, query, srv)
    if path.startswith("/api/patches/"): return handle_patch_action(h, method, path, query, srv)
    if path.startswith("/api/patch-custom/"): return handle_patch_custom(h, method, path, query, srv)
    if (path == "/api/backups" or path.startswith("/api/backups/")) and handle_backups(h, method, path, srv): return
    h.json(404, {"error": f"未知接口：{path}"})
