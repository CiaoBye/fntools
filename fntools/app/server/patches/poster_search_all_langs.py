"""飞牛影视海报弹窗：支持飞牛中英文、TMDB 与 Fanart 三大来源。"""
from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path
from typing import Any

from clients import image_format
from clients.fanart import FanartClient, FanartError
from clients.fn_cloud import FnCloudClient, FnCloudError
from clients.media import MEDIA_UPLOAD_MAX_BYTES, MediaClient
from clients.tmdb import TmdbClient, TmdbError
from core import env as _env
from core import js_bundle
from core import store as _store
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, build_ctx, register
from patches._media_sync.helpers import upload_image_bytes

MARKER, LEGACY_MARKER = "Object.assign({},b,{lan:x})", 'lan:""'
OLD_IMAGE_MARKER = "/*FnTools:poster-images:v2*/"
PREVIOUS_IMAGE_MARKER = "/*FnTools:poster-images:v3*/"
V4_IMAGE_MARKER = "/*FnTools:poster-images:v4*/"
V5_IMAGE_MARKER = "/*FnTools:poster-images:v5*/"
V6_IMAGE_MARKER = "/*FnTools:poster-images:v6*/"
IMAGE_MARKER = "/*FnTools:poster-images:v7*/"
IMPORT_MARKER = "/*FnTools:poster-import:v2*/"
PREVIEW_MARKER = "fntools_preview"
_OLD_MARKERS = (OLD_IMAGE_MARKER, PREVIOUS_IMAGE_MARKER, V4_IMAGE_MARKER, V5_IMAGE_MARKER, V6_IMAGE_MARKER)
IMAGE_ROUTE = "/api/patch-custom/poster-search-all-langs/images"
IMPORT_ROUTE = "/api/patch-custom/poster-search-all-langs/import"
MEDIA_ASSETS_DEFAULT = js_bundle.MEDIA_ASSETS_DEFAULT

SEGMENTED_CSS = (
    ".fntools-poster-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px;width:100%;flex-wrap:wrap}"
    ".fntools-poster-title *{margin:0!important;font-size:14px!important;line-height:20px!important;color:var(--semi-color-text-1,rgba(255,255,255,0.8))!important}"
    ".fntools-segmented{display:inline-flex;align-items:center;padding:2px;border-radius:8px;background-color:var(--semi-color-fill-0,rgba(255,255,255,0.06));border:1px solid var(--semi-color-border,rgba(255,255,255,0.12));box-shadow:inset 0 1px 2px rgba(0,0,0,0.06);user-select:none;margin-left:auto}"
    ".fntools-seg-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;height:28px;padding:0 14px;font-size:12px;font-weight:500;border-radius:6px;border:none;background:transparent;color:var(--semi-color-text-2,rgba(255,255,255,0.65));cursor:pointer;transition:all .18s cubic-bezier(.4,0,.2,1);outline:none;white-space:nowrap}"
    ".fntools-seg-btn:not(.active):hover{color:var(--semi-color-text-0,#fff)!important;background-color:var(--semi-color-fill-1,rgba(255,255,255,0.09))!important}"
    ".fntools-seg-btn.active{color:#fff!important;font-weight:600!important;background-color:var(--semi-color-primary,#0064ff)!important;box-shadow:0 1px 4px rgba(0,100,255,.35),0 1px 2px rgba(0,0,0,.18)!important;cursor:default!important}"
)


def make_multilang_call(api: str, arg: str) -> str:
    return (
        "(async()=>{let S=String.fromCharCode;let L=[S(122,104,45,67,78),S(101,110),S(106,97),S(107,111)];"
        f"let b={arg};let p=L.map(x=>{api}(Object.assign({{}},b,{{lan:x}})).then(z=>Array.isArray(z&&z.data)?z.data:[]).catch(()=>[]));"
        "return {data:(await Promise.all(p)).flat()};})()"
    )


def restore_legacy_injections(text: str) -> tuple[str, int]:
    ident = r"[A-Za-z_$][\w$]*"
    tpl = re.escape(make_multilang_call("FNT_API", "FNT_ARG")).replace("FNT_API", rf"(?P<api>{ident}(?:\.{ident})*)").replace("FNT_ARG", rf"(?P<arg>{ident})")
    body, count = re.subn(tpl, lambda m: f"{m['api']}({m['arg']})", text)
    if MARKER in body:
        raise ValueError("存在无法安全识别的旧版注入，请从已核验的原始备份恢复")
    return body, count


ORIGINAL_SOURCE = '(await B.image.getFromCloud(n)).data):{images:[]}'
ORIGINAL_PREVIEW = 'src:qE(d),loader:'
ORIGINAL_CONFIRM = 'm=z(()=>{if(p){Me.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})'
ORIGINAL_STATE = '[a,o]=(0,q.useState)(null),{loading:s,data:c,error:u,run:d}=nr(async e=>'
ORIGINAL_REFRESH = 'f=z(()=>{d(Tt(2,5)*100)})'
ORIGINAL_CONTENT = 'children:[h&&(0,J.jsx)(yV,{photoType:n.photo_type}),'

POSTER_VARIANTS = (
    {"source": ORIGINAL_SOURCE, "preview": ORIGINAL_PREVIEW, "confirm": ORIGINAL_CONFIRM,
     "state": ORIGINAL_STATE, "refresh": ORIGINAL_REFRESH, "content": ORIGINAL_CONTENT,
     "api": "B", "react": "q", "runner": "nr", "timer": "Tt", "jsx": "J", "title": "yV", "toast": "Me", "preview_fn": "qE", "cb": "z"},
    {"source": '(await R.image.getFromCloud(n)).data):{images:[]}', "preview": 'src:QE(d),loader:',
     "confirm": 'm=z(()=>{if(p){Ne.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})',
     "state": '[a,o]=(0,G.useState)(null),{loading:s,data:c,error:u,run:d}=gr(async e=>',
     "refresh": 'f=z(()=>{d(oee(2,5)*100)})', "content": 'children:[h&&(0,K.jsx)(SV,{photoType:n.photo_type}),',
     "api": "R", "react": "G", "runner": "gr", "timer": "oee", "jsx": "K", "title": "SV", "toast": "Ne", "preview_fn": "QE", "cb": "z"},
    {"source": '(await R.image.getFromCloud(n)).data):{images:[]}', "preview": 'src:JE(d),loader:',
     "confirm": 'm=F(()=>{if(p){Fe.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})',
     "state": '[a,o]=(0,W.useState)(null),{loading:s,data:c,error:u,run:d}=Er(async e=>',
     "refresh": 'f=F(()=>{d(fee(2,5)*100)})', "content": 'children:[h&&(0,G.jsx)(jV,{photoType:n.photo_type}),',
     "api": "R", "react": "W", "runner": "Er", "timer": "fee", "jsx": "G", "title": "jV", "toast": "Fe", "preview_fn": "JE", "cb": "F"},
    {"source": '(await L.image.getFromCloud(n)).data):{images:[]}', "preview": 'src:QE(d),loader:',
     "confirm": 'm=F(()=>{if(p){b.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})',
     "state": '[a,o]=(0,K.useState)(null),{loading:s,data:c,error:u,run:d}=er(async e=>',
     "refresh": 'f=F(()=>{d(uee(2,5)*100)})', "content": 'children:[h&&(0,q.jsx)(lH,{photoType:n.photo_type}),',
     "api": "L", "react": "K", "runner": "er", "timer": "uee", "jsx": "q", "title": "lH", "toast": "b", "preview_fn": "QE", "cb": "F"},
)


def _injected_variant(text: str) -> dict[str, str] | None:
    matched = [v for v in POSTER_VARIANTS if (f'{v["api"]}.image.getFromCloud(n)' in text
               and f'{v["preview_fn"]}(d),loader:' in text and f'(0,{v["react"]}.useState)(null)' in text
               and f'{v["timer"]}(2,5)*100' in text)]
    return matched[0] if len(matched) == 1 else None


def restore_poster_search_injections(text: str) -> tuple[str, int]:
    clean, count, variant = text, 0, _injected_variant(text)
    if (IMAGE_MARKER in text or IMPORT_MARKER in text) and not variant:
        raise ValueError("无法确认影视海报注入所基于的官方版本，拒绝不完整还原")
    for cur in POSTER_VARIANTS:
        cb = cur.get("cb", "z")
        for inj, orig in (
            (f'src:n.fntools_preview||{cur["preview_fn"]}(d),loader:', cur["preview"]),
            (f'f={cb}(()=>{{o(null);d({cur["timer"]}(2,5)*100,FNT_source)}})', cur["refresh"]),
            (f'[a,o]=(0,{cur["react"]}.useState)(null),[FNT_source,FNT_setSource]=(0,{cur["react"]}.useState)("native"),'
             f'{{loading:s,data:c,error:u,run:d}}={cur["runner"]}(async(e,FNT_requested="native")=>', cur["state"]),
        ):
            if inj in clean:
                clean, count = clean.replace(inj, orig), count + 1
    if (p_start := clean.find('(await (FNT_requested===')) != -1 and (p_end := clean.find('.data):{images:[]}', p_start)) != -1:
        if not variant:
            raise ValueError("无法确认影视海报原生查询接口，拒绝不完整还原")
        clean, count = clean[:p_start] + variant["source"] + clean[p_end + len('.data):{images:[]}'):], count + 1
    clean, n_leg = re.subn(r'children:\[\(0,J\.jsxs\)\("div",\{className:"flex gap-2 mb-4",children:\[.*?\]\.map\(.*?key\)\)\}\),h&&\(0,J\.jsx\)\(yV,\{photoType:n\.photo_type\}\),', ORIGINAL_CONTENT, clean, flags=re.DOTALL)
    count += n_leg
    for cur in ([variant] if variant else POSTER_VARIANTS):
        clean, n_v7 = re.subn(rf'children:\[\(0,{cur["jsx"]}\.jsxs\)\("div",{{className:"fntools-poster-bar",children:\[.*?\)\)\}}\)\]\}}\),', cur["content"], clean, flags=re.DOTALL)
        count += n_v7
    clean, n = re.subn(r'm=(?:z|F)\(async\(\)=>\{/\*FnTools:poster-import:[^*]+\*/.*?r\(selected\),e\(\)\}\)', variant["confirm"] if variant else ORIGINAL_CONFIRM, clean, flags=re.DOTALL)
    clean, n_legacy = restore_legacy_injections(clean)
    if any(m in clean for m in (IMAGE_MARKER, IMPORT_MARKER)):
        raise ValueError("影视海报注入还原不完整，拒绝写入")
    return clean, count + n + n_legacy


def _proxy_base(proxy_url: str = "", port: int = 18080) -> str:
    if not 1 <= int(port) <= 65535:
        raise ValueError("工具箱端口无效")
    if proxy_url:
        p = urllib.parse.urlsplit(proxy_url)
        if p.scheme not in {"http", "https"} or not p.hostname or p.username or p.password or p.query or p.fragment:
            raise ValueError("工具箱代理地址必须是无凭据的 HTTP(S) 地址")
        return json.dumps(proxy_url.rstrip("/"))
    return f'(location.protocol+"//"+location.hostname+":{int(port)}")'


def _fetch_call(route: str, body: str, *, proxy_url: str = "", port: int = 18080) -> str:
    base = _proxy_base(proxy_url, port)
    return ("(async()=>{let c=new AbortController,t=setTimeout(()=>c.abort(),90000);"
            f'try{{let r=await fetch({base}+{json.dumps(route)},{{method:"POST",credentials:"include",headers:{{"Content-Type":"application/json"}},body:JSON.stringify({body}),signal:c.signal}});'
            'let j=await r.json();if(!r.ok||!j.ok)throw Error(j.error||j.data?.error||"图片请求失败");return j;}finally{clearTimeout(t)}})()')


def make_image_call(arg: str, *, proxy_url: str = "", port: int = 18080) -> str:
    base = _proxy_base(proxy_url, port)
    return ("(async()=>{" + IMAGE_MARKER + f"let j=await {_fetch_call(IMAGE_ROUTE, arg, proxy_url=proxy_url, port=port)};"
            'if(!j.data||!Array.isArray(j.data.images))throw Error("图片响应格式异常");'
            f'j.data.images=j.data.images.map(x=>x.fntools_cloud_path?Object.assign({{}},x,{{fntools_preview:{base}+"/api/fn-preview?path="+encodeURIComponent(x.fntools_cloud_path)}}):x.fntools_tmdb_path?Object.assign({{}},x,{{fntools_preview:{base}+"/api/tmdb-preview?path="+encodeURIComponent(x.fntools_tmdb_path)}}):x.fntools_fanart_path?Object.assign({{}},x,{{fntools_preview:{base}+"/api/fanart-preview?path="+encodeURIComponent(x.fntools_fanart_path)}}):x);'
            'return {data:j.data}})()')


def prepare_image_transform(text: str, *, proxy_url: str = "", port: int = 18080) -> tuple[str, int]:
    clean, _ = restore_poster_search_injections(text)
    if any(m in clean for m in _OLD_MARKERS):
        raise ValueError("检测到旧版海报替换补丁，请先停用旧补丁恢复飞牛自带海报，再启用新版")
    if IMAGE_MARKER in clean:
        raise ValueError("已有新版补丁，请先停用再修改代理配置")
    variants = [v for v in POSTER_VARIANTS if all(clean.count(v[k]) == 1 for k in ("source", "preview", "confirm", "state", "refresh", "content"))]
    if len(variants) != 1:
        raise ValueError("影视海报弹窗结构发生变化，拒绝不精确的替换")
    v = variants[0]
    cb, jsx, title = v.get("cb", "z"), v["jsx"], v["title"]
    result = clean.replace(v["state"], f'[a,o]=(0,{v["react"]}.useState)(null),[FNT_source,FNT_setSource]=(0,{v["react"]}.useState)("native"),{{loading:s,data:c,error:u,run:d}}={v["runner"]}(async(e,FNT_requested="native")=>')
    native_call = ("(async()=>{try{return await " + make_image_call('Object.assign({},n,{source:"native"})', proxy_url=proxy_url, port=port).replace(IMAGE_MARKER, "")
                   + f';}}catch(err){{(typeof {v["toast"]}!=="undefined"&&{v["toast"]}.info)&&{v["toast"]}.info("中英文海报获取失败，已回退到飞牛默认结果");return {v["api"]}.image.getFromCloud(n)}}}})()')
    tmdb_call = make_image_call('Object.assign({},n,{source:"tmdb"})', proxy_url=proxy_url, port=port)
    fanart_call = make_image_call('Object.assign({},n,{source:"fanart"})', proxy_url=proxy_url, port=port).replace(IMAGE_MARKER, "")
    result = result.replace(v["source"], f'(await (FNT_requested==="tmdb"?{tmdb_call}:(FNT_requested==="fanart"?{fanart_call}:{native_call}))).data):{{images:[]}}')
    result = result.replace(v["refresh"], f'f={cb}(()=>{{o(null);d({v["timer"]}(2,5)*100,FNT_source)}})')
    bar = (f'(0,{jsx}.jsxs)("div",{{className:"fntools-poster-bar",children:['
           f'(0,{jsx}.jsx)("style",{{children:{json.dumps(SEGMENTED_CSS)}}}),'
           f'(0,{jsx}.jsx)("div",{{className:"fntools-poster-title",children:(0,{jsx}.jsx)({title},{{photoType:n.photo_type}})}}),'
           f'(0,{jsx}.jsx)("div",{{className:"fntools-segmented",role:"tablist","aria-label":"海报来源",children:'
           '[ ["native","飞牛"], ["tmdb","TMDB"], ["fanart","Fanart"] ].map(([key,label])=>'
           f'(0,{jsx}.jsx)("button",{{type:"button",role:"tab",disabled:FNT_source===key,"aria-selected":FNT_source===key,'
           'className:"fntools-seg-btn"+(FNT_source===key?" active":""),'
           'style:FNT_source===key?{backgroundColor:"var(--semi-color-primary, #0064ff)",color:"#ffffff",fontWeight:600,cursor:"default"}:'
           '{backgroundColor:"transparent",color:"var(--semi-color-text-2, rgba(255, 255, 255, 0.65))",cursor:"pointer"},'
           'onClick:()=>{o(null);FNT_setSource(key);d(0,key)},children:label},key))})]})')
    result = result.replace(v["content"], 'children:[' + bar + ',').replace(v["preview"], f'src:n.fntools_preview||{v["preview_fn"]}(d),loader:')
    upload = _fetch_call(IMPORT_ROUTE, 'Object.assign({},n,{path:a.fntools_cloud_path||a.fntools_tmdb_path||a.fntools_fanart_path,source:a.fntools_cloud_path?"native":(a.fntools_fanart_path?"fanart":"tmdb")})', proxy_url=proxy_url, port=port)
    confirm = (f'm={cb}(async()=>{{' + IMPORT_MARKER
               + f'if(p){{(typeof {v["toast"]}!=="undefined"&&{v["toast"]}.info)&&{v["toast"]}.info(i(`modals.searchImage.selectRequired`));return}}'
               + f'let selected=a;if(a.fntools_tmdb_path||a.fntools_cloud_path||a.fntools_fanart_path){{o(null);try{{let j=await {upload};'
               + 'if(!j.data?.hash_path||!j.data?.filename)throw Error("图片上传响应无效");selected=j.data;}catch(err){o(a);'
               + f'(typeof {v["toast"]}!=="undefined"&&{v["toast"]}.error?{v["toast"]}.error:console.error)(err.message||"图片导入失败");return}}}}r(selected),e()}})')
    return result.replace(v["confirm"], confirm), 6


def apply_transform(text: str) -> tuple[str, int, list[str]]:
    new, count = prepare_image_transform(text)
    return new, count, ["海报弹窗三源切换（飞牛 / TMDB / Fanart）、预览与选中导入"]


def count_injections(body: str) -> int:
    return body.count(IMAGE_MARKER)


def is_polluted(body: str) -> bool:
    return body.count(MARKER) > 1


class PosterSearchAllLanguages(Patch):
    meta = PatchMeta(
        group="media", id="poster-search-all-langs", name="海报搜索（飞牛 / TMDB / Fanart）",
        desc="合并中英文原生海报，并可切换 TMDB、Fanart 高清海报来源。",
        version="0.4.2", mode="inject", risk="medium", needs_root=True, default_enabled=True,
        config_schema={
            "tmdb_token": {"type": "string", "title": "TMDB API Key / Read Access Token", "secret": True},
            "fanart_token": {"type": "string", "title": "Fanart API Key（Project API Key）", "secret": True, "description": "前往 fanart.tv 免费申请的 API Key"},
            "tmdb_proxy_url": {"type": "string", "title": "TMDB 出站 HTTP 代理（可选）", "description": "NAS 无法直连 TMDB 时使用，留空表示直连"},
            "fanart_proxy_url": {"type": "string", "title": "Fanart 出站 HTTP 代理（可选）", "description": "留空时默认使用 TMDB 出站代理配置或直连"},
            "poster_proxy_url": {"type": "string", "title": "工具箱代理地址（可留空）", "description": "默认同一 NAS 的 18080 端口；HTTPS 页面须填写可访问的 HTTPS 工具箱地址"},
            "assets_dir": {"type": "string", "title": "影视前端资源目录", "default": MEDIA_ASSETS_DEFAULT},
        },
        docs="Images provided by TMDB and Fanart.tv. This product uses the TMDB and Fanart.tv APIs but is not endorsed or certified by them.",
    )

    def _assets_dir(self, ctx: PatchContext) -> Path:
        return js_bundle.assets_dir(ctx, MEDIA_ASSETS_DEFAULT)

    def _read_text(self, path: Path) -> str:
        return js_bundle.read_bundle_text(path)

    def _candidates(self, ctx: PatchContext) -> list[Path]:
        return js_bundle.find_bundle_candidates(self._assets_dir(ctx), lambda body: "modals.searchImage.selectRequired" in body, reader=self._read_text)

    def check(self, ctx: PatchContext) -> PatchStatus:
        files = self._candidates(ctx)
        if len(files) != 1:
            return PatchStatus(available=False, message="无法唯一定位受支持的影视海报弹窗")
        body = self._read_text(files[0])
        has_current = all(m in body for m in (IMAGE_MARKER, IMPORT_MARKER, PREVIEW_MARKER))
        has_old = any(m in body for m in _OLD_MARKERS)
        enabled = has_current or has_old
        if not enabled and len([v for v in POSTER_VARIANTS if all(body.count(v[k]) == 1 for k in ("source", "preview", "confirm", "state", "refresh", "content"))]) != 1:
            return PatchStatus(available=False, message="影视海报弹窗结构已更新，当前版本暂不支持")
        cloud_compat = FnCloudClient().check_compatibility()
        if not enabled:
            msg = "未开启"
        elif has_current:
            active_srcs = ["飞牛原生"]
            missing_keys = []
            for label, key in (("TMDB", "tmdb_token"), ("Fanart", "fanart_token")):
                (active_srcs if ctx.settings.get(key) else missing_keys).append(label)
            msg = " · ".join(active_srcs) + (f"（未配 {' / '.join(missing_keys)}）" if missing_keys else "")
        else:
            msg = "检测到旧版海报补丁，可平滑升级为三源切换"
        if MARKER in body:
            msg += "；启用后将清理旧版残留"
        if enabled and not cloud_compat.get("compatible"):
            msg += f"；{cloud_compat.get('message', '原生云端自检未通过')}"
        return PatchStatus(available=True, enabled=enabled, healthy=True if enabled else None, message=msg,
                           details={"files": [f.name for f in files], "cloud_compat": cloud_compat,
                                    "version": "v7" if has_current else ("legacy" if has_old else "none")})

    def apply(self, ctx: PatchContext) -> ApplyResult:
        files = self._candidates(ctx)
        if len(files) != 1:
            return ApplyResult(ok=False, message="无法唯一定位影视海报弹窗，未改动文件")
        path, text = files[0], self._read_text(files[0])
        try:
            port = int(ctx.settings.get("port") or getattr(_env, "PORT", 18080) or 18080)
        except (TypeError, ValueError):
            port = 18080
        try:
            changed, _ = prepare_image_transform(text, proxy_url=ctx.settings.get("poster_proxy_url") or "", port=port)
        except ValueError as exc:
            return ApplyResult(ok=False, message=str(exc))
        if text == changed:
            return ApplyResult(ok=True, message="已处于目标海报搜索配置状态，无需重复写入")
        if not ctx.dry_run:
            js_bundle.write_bundle_text(ctx, path, changed)
        return ApplyResult(ok=True, message="海报弹窗已启用飞牛 / TMDB / Fanart 三源切换" if not ctx.dry_run else "预演完成",
                           actions=[f"{path.name}：精确更新海报搜索组件（支持飞牛 / TMDB / Fanart 三源）"])

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        files = self._candidates(ctx)
        if len(files) != 1:
            return False, "无法唯一定位目标文件"
        text = self._read_text(files[0])
        valid = all(text.count(m) == 1 for m in (IMAGE_MARKER, IMPORT_MARKER)) and MARKER not in text and not any(m in text for m in _OLD_MARKERS)
        return valid, "" if valid else "补丁标记缺失或旧注入仍残留"

    def revert(self, ctx: PatchContext) -> ApplyResult:
        files = self._candidates(ctx)
        if len(files) == 1:
            cleaned, count = restore_poster_search_injections(self._read_text(files[0]))
            if count > 0:
                if not ctx.dry_run:
                    js_bundle.write_bundle_text(ctx, files[0], cleaned)
                return ApplyResult(ok=True, message="已清除海报弹窗多源注入，恢复飞牛自带海报")
        return ApplyResult(ok=True, message="无需额外恢复")

    def residue_free(self, ctx: PatchContext) -> bool | None:
        files = self._candidates(ctx)
        return None if len(files) != 1 else not any(m in self._read_text(files[0]) for m in (MARKER, IMAGE_MARKER, IMPORT_MARKER, PREVIEW_MARKER, *_OLD_MARKERS))

    def _images(self, body: dict) -> tuple[dict, MediaClient, Any]:
        cfg = _store.CONFIG.all()
        media = MediaClient(cfg.get("media_base") or "http://127.0.0.1:5666", cfg.get("media_token") or "")
        guid = str(body.get("guid") or "")
        photo_type = {"poster": "posters", "posters": "posters", "primary": "posters", "backdrop": "backdrops",
                      "backdrops": "backdrops", "logo": "logos", "logos": "logos", "profile": "profiles", "profiles": "profiles"}.get(str(body.get("photo_type") or "").strip().lower())
        if not guid or not photo_type:
            raise ValueError("缺少有效条目或不支持的图片类型")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", guid):
            raise ValueError("无效的条目 guid")
        resp = media.item_info(guid)
        inner = resp.data.get("data") if (resp.ok and isinstance(resp.data, dict)) else None
        target = inner if isinstance(inner, dict) else (resp.data if (resp.ok and isinstance(resp.data, dict)) else {})
        source, categories, tvdb_fields = body.get("source", "tmdb"), {"movie", "tv", "collection", "person"}, ("tvdb_id", "thetvdb_id", "tvdb")

        def identity(item: dict) -> tuple[str, re.Match[str] | None]:
            cat = str(item.get("type") or item.get("category") or "").lower()
            cat = {"series": "tv", "boxset": "collection"}.get(cat, cat)
            return cat, re.fullmatch(r"(?:tm|tt)?([0-9]+)", str(item.get("tmdb_id") or item.get("trim_id") or "").strip())

        category, match = identity(target)
        needs_ext = (source == "fanart" and category == "tv" and not any(target.get(f) for f in tvdb_fields)
                     and not str(target.get("imdb_id") or "").strip().startswith("tt"))
        if category not in categories or not match or needs_ext:
            entry = next((i for i in media.library_entries() if str(i.get("guid")) == guid), {})
            l_cat, l_match = identity(entry)
            if category not in categories and l_cat:
                category = l_cat
            match, target = match or l_match, {**entry, **{k: v for k, v in target.items() if v}}
        if not target:
            raise ValueError("在影视中找不到目标条目")
        category = category or identity({"category": body.get("category")})[0]
        if category not in categories:
            raise ValueError("当前支持电影、剧集、合集的海报搜索")
        if not match:
            raise ValueError("条目缺少可确认的 TMDB ID，请先完成刮削")

        if source == "native":
            if category not in {"movie", "tv"}:
                raise ValueError("飞牛中英文海报当前支持电影和剧集")
            cloud, trim_id, rows, errs = FnCloudClient(), ("tm" if category == "movie" else "tt") + match[1], [], []
            for lang in ("zh-CN", "en"):
                try:
                    cands = cloud.images(category, trim_id, lang).get(photo_type, [])
                    if isinstance(cands, list):
                        for item in cands:
                            p = (item.get("file_path") or item.get("path") or item.get("filename")) if isinstance(item, dict) else (item if isinstance(item, str) else None)
                            l = (item.get("iso_639_1") or item.get("language")) if isinstance(item, dict) else None
                            if isinstance(p, str) and p:
                                rows.append((p if p.startswith("/") else "/" + p, l if isinstance(l, str) and l else lang))
                except Exception as err:
                    errs.append(err)
            if not rows and errs:
                raise errs[0]
            images, seen = [], set()
            for path, lang in rows:
                if isinstance(path, str) and cloud.PATH.fullmatch(path) and path not in seen:
                    seen.add(path)
                    images.append({"filename": path.rsplit("/", 1)[-1], "hash_path": "fntools:cloud:" + path,
                                   "fntools_cloud_path": path, "language": lang})
            return {"images": images}, media, cloud

        if source == "fanart":
            if category not in {"movie", "tv"}:
                raise ValueError("Fanart 海报当前仅支持电影和剧集")
            if not (fanart_token := (cfg.get("fanart_token") or "").strip()):
                raise ValueError("请先在工具箱配置 Fanart API Key（可前往 fanart.tv 免费申请）")
            fanart = FanartClient(fanart_token, proxy_url=cfg.get("fanart_proxy_url") or cfg.get("tmdb_proxy_url") or "")
            imdb_id, tvdb_id, tmdb_id = str(target.get("imdb_id") or "").strip(), next((str(target[f]).strip() for f in tvdb_fields if target.get(f)), ""), match[1]
            if category == "tv" and not tvdb_id and cfg.get("tmdb_token"):
                try:
                    ext = TmdbClient(cfg.get("tmdb_token") or "", proxy_url=cfg.get("tmdb_proxy_url") or "").external_ids("tv", tmdb_id)
                    if ext.get("tvdb_id"):
                        tvdb_id = str(ext["tvdb_id"])
                    if not imdb_id and ext.get("imdb_id"):
                        imdb_id = str(ext["imdb_id"])
                except Exception:
                    pass
            if category == "tv" and not tvdb_id and not imdb_id.startswith("tt"):
                raise ValueError("Fanart 剧集海报需 TVDB ID，请在设置中配置 TMDB API Key 以便自动关联" if not cfg.get("tmdb_token")
                                 else "未能从 TMDB 查到该剧集对应的 TVDB 标识，暂无法查询 Fanart 剧集海报")
            response = fanart.images(category, tmdb_id, tvdb_id=tvdb_id, imdb_id=imdb_id)
            type_keys = {("movie", "posters"): ["movieposter"], ("movie", "backdrops"): ["moviebackground"],
                         ("movie", "logos"): ["hdmovielogo", "movielogo"], ("tv", "posters"): ["tvposter", "seasonposter"],
                         ("tv", "backdrops"): ["showbackground"], ("tv", "logos"): ["hdtvlogo", "clearlogo"]}
            images, seen = [], set()
            for k in type_keys.get((category, photo_type), []):
                for item in (response.get(k) if isinstance(response.get(k), list) else []):
                    if not isinstance(item, dict) or not isinstance(url := (item.get("url") or item.get("file_path")), str):
                        continue
                    pp = urllib.parse.urlsplit(url).path
                    pp = pp if pp.startswith("/") else "/" + pp
                    if FanartClient.PATH.fullmatch(pp) and pp not in seen:
                        seen.add(pp)
                        lang = item.get("lang")
                        images.append({"filename": pp.rsplit("/", 1)[-1], "hash_path": "fntools:fanart:" + pp,
                                       "fntools_fanart_path": pp, "fntools_preview": fanart.preview_url(pp),
                                       "language": None if (not lang or lang == "00") else lang,
                                       "likes": item.get("likes"), "width": item.get("width"), "height": item.get("height")})
            return {"images": images}, media, fanart

        if source != "tmdb":
            raise ValueError("不支持的图片来源")
        tmdb = TmdbClient(cfg.get("tmdb_token") or "", proxy_url=cfg.get("tmdb_proxy_url") or "")
        rows = tmdb.images(category, match[1]).get(photo_type, [])
        if not isinstance(rows, list):
            raise ValueError("TMDB 图片列表格式异常")
        images, seen = [], set()
        for row in rows:
            if isinstance(row, dict) and isinstance(p := row.get("file_path"), str) and TmdbClient.PATH.fullmatch(p) and p not in seen:
                seen.add(p)
                images.append({"filename": p.rsplit("/", 1)[-1], "hash_path": "fntools:tmdb:" + p,
                               "fntools_tmdb_path": p, "fntools_preview": tmdb.image_url(p),
                               "language": row.get("iso_639_1"), "width": row.get("width"), "height": row.get("height")})
        return {"images": images}, media, tmdb

    def _is_enabled(self, ctx: PatchContext) -> bool:
        if _store.patch_state(self.meta.id).get("enabled"):
            return True
        try:
            return bool(self.check(ctx).enabled)
        except Exception:
            return False

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path not in {"/images", "/import"}:
            return None
        if method != "POST":
            return 405, {"error": "仅支持 POST"}
        if not self._is_enabled(build_ctx(self, with_backup=False)):
            return 409, {"error": "海报搜索补丁未启用"}
        try:
            data, media, client = self._images(body)
            if path == "/images":
                return 200, {"ok": True, "data": data}
            wanted = body.get("path")
            if not any((r.get("fntools_cloud_path") or r.get("fntools_tmdb_path") or r.get("fntools_fanart_path")) == wanted for r in data["images"]):
                raise ValueError("选中图片不属于当前条目的候选结果")
            image = client.download(wanted)
            if len(image) > MEDIA_UPLOAD_MAX_BYTES:
                raise ValueError(f"图片体积 {len(image) / 1_000_000:.1f} MB 超过飞牛影视 5 MB 上传上限，请选择其他尺寸较小的图片")
            if not image_format.detect_raster_mime(image):
                raise ValueError("下载的内容不是有效 JPEG / PNG / WebP 图片，已拒绝导入")
            kind = {"posters": "poster", "poster": "poster", "primary": "poster", "backdrops": "backdrop",
                    "backdrop": "backdrop", "logos": "logo", "logo": "logo", "profiles": "poster", "profile": "poster"
                    }.get(str(body.get("photo_type") or "posters").lower(), "poster")
            result = upload_image_bytes(media, image, image_type=kind, prefix="fntools-poster-")
            uploaded = result.data.get("data") if isinstance(result.data, dict) else None
            if not result.ok or not isinstance(uploaded, dict) or not uploaded.get("hash_path") or not uploaded.get("filename"):
                raise ValueError("上传选中图片至影视失败：" + (result.error or "响应缺少图片标识"))
            return 200, {"ok": True, "data": {"hash_path": uploaded["hash_path"], "filename": uploaded["filename"]}}
        except (ValueError, TmdbError, FnCloudError, FanartError) as exc:
            return 400, {"error": str(exc)}
        except Exception:
            return 502, {"error": "海报查询或导入失败，请检查影视与图片来源连接"}


register(PosterSearchAllLanguages)
