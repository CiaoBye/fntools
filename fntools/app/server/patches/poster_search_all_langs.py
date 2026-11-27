"""飞牛影视海报弹窗：支持飞牛中英文、TMDB 与 Fanart 三大来源。"""
from __future__ import annotations
import gzip
import json
import os
import re
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any
from clients.media import MEDIA_UPLOAD_MAX_BYTES, MediaClient
from clients.tmdb import TmdbClient, TmdbError
from clients.fn_cloud import FnCloudClient, FnCloudError
from clients.fanart import FanartClient, FanartError
from core import env as _env
from core import store as _store
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

MARKER = "Object.assign({},b,{lan:x})"  # 旧版误改刮削搜索的标记
LEGACY_MARKER = 'lan:""'
OLD_IMAGE_MARKER = "/*FnTools:poster-images:v2*/"
PREVIOUS_IMAGE_MARKER = "/*FnTools:poster-images:v3*/"
V4_IMAGE_MARKER = "/*FnTools:poster-images:v4*/"
V5_IMAGE_MARKER = "/*FnTools:poster-images:v5*/"
V6_IMAGE_MARKER = "/*FnTools:poster-images:v6*/"
IMAGE_MARKER = "/*FnTools:poster-images:v7*/"
IMPORT_MARKER = "/*FnTools:poster-import:v2*/"
PREVIEW_MARKER = "fntools_preview"
IMAGE_ROUTE = "/api/patch-custom/poster-search-all-langs/images"
IMPORT_ROUTE = "/api/patch-custom/poster-search-all-langs/import"
MEDIA_ASSETS_DEFAULT = "/usr/local/apps/@appcenter/trim.media/static/assets"

SEGMENTED_CSS = (
    ".fntools-poster-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px;width:100%;flex-wrap:wrap}"
    ".fntools-poster-title *{margin:0!important;font-size:14px!important;line-height:20px!important;color:var(--semi-color-text-1,rgba(255,255,255,0.8))!important}"
    ".fntools-segmented{display:inline-flex;align-items:center;padding:2px;border-radius:8px;background-color:var(--semi-color-fill-0,rgba(255,255,255,0.06));border:1px solid var(--semi-color-border,rgba(255,255,255,0.12));box-shadow:inset 0 1px 2px rgba(0,0,0,0.06);user-select:none;margin-left:auto}"
    ".fntools-seg-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;height:28px;padding:0 14px;font-size:12px;font-weight:500;border-radius:6px;border:none;background:transparent;color:var(--semi-color-text-2,rgba(255,255,255,0.65));cursor:pointer;transition:all .18s cubic-bezier(.4,0,.2,1);outline:none;white-space:nowrap}"
    ".fntools-seg-btn:not(.active):hover{color:var(--semi-color-text-0,#fff)!important;background-color:var(--semi-color-fill-1,rgba(255,255,255,0.09))!important}"
    ".fntools-seg-btn.active{color:#fff!important;font-weight:600!important;background-color:var(--semi-color-primary,#0064ff)!important;box-shadow:0 1px 4px rgba(0,100,255,.35),0 1px 2px rgba(0,0,0,.18)!important;cursor:default!important}"
)

def make_multilang_call(api: str, arg: str) -> str:
    """生成多语言合并查询调用。

    形如：
        await (async()=>{
          let S=String.fromCharCode;
          let L=[<zh-CN>,<en>,<ja>,<ko>];
          let p=L.map(x=>API({...ARG,lan:x})
                    .then(z=>Array.isArray(z&&z.data)?z.data:[]).catch(()=>[]));
          return {data:(await Promise.all(p)).flat()};
        })()
    语言代码用 fromCharCode 拼，避免在替换串里处理引号转义。
    """
    return (
        "(async()=>{"
        "let S=String.fromCharCode;"
        "let L=[S(122,104,45,67,78),S(101,110),S(106,97),S(107,111)];"
        f"let b={arg};"
        f"let p=L.map(x=>{api}(Object.assign({{}},b,{{lan:x}}))"
        ".then(z=>Array.isArray(z&&z.data)?z.data:[]).catch(()=>[]));"
        "return {data:(await Promise.all(p)).flat()};"
        "})()"
    )


def restore_legacy_injections(text: str) -> tuple[str, int]:
    """只逆转旧版本完整生成的 IIFE，不碰相似的业务代码。

    旧补丁实际改的是刮削条目搜索，早期宽正则还会污染其他 API。
    IIFE 保留了原 API 和参数变量，因此可无损恢复这些已知模板。
    未知变体必须报错，不能把不认识的注入误判为已修复。
    """
    identifier = r"[A-Za-z_$][\w$]*"
    template = re.escape(make_multilang_call("FNT_API", "FNT_ARG"))
    template = template.replace("FNT_API", rf"(?P<api>{identifier}(?:\.{identifier})*)")
    template = template.replace("FNT_ARG", rf"(?P<arg>{identifier})")
    body, count = re.subn(template, lambda m: f"{m['api']}({m['arg']})", text)
    if MARKER in body:
        raise ValueError("存在无法安全识别的旧版注入，请从已核验的原始备份恢复")
    return body, count


ORIGINAL_SOURCE = '(await B.image.getFromCloud(n)).data):{images:[]}'
ORIGINAL_PREVIEW = 'src:qE(d),loader:'
ORIGINAL_CONFIRM = 'm=z(()=>{if(p){Me.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})'
ORIGINAL_STATE = '[a,o]=(0,q.useState)(null),{loading:s,data:c,error:u,run:d}=nr(async e=>'
ORIGINAL_REFRESH = 'f=z(()=>{d(Tt(2,5)*100)})'
ORIGINAL_CONTENT = 'children:[h&&(0,J.jsx)(yV,{photoType:n.photo_type}),'

# 影视 0.9.8-1 重新压缩了同一个海报组件。逐项核对六个唯一锚点，
# 不按变量名做宽松正则，以免将刮削或其他图片弹窗误改。
POSTER_VARIANTS = (
    {"source": ORIGINAL_SOURCE, "preview": ORIGINAL_PREVIEW,
     "confirm": ORIGINAL_CONFIRM, "state": ORIGINAL_STATE,
     "refresh": ORIGINAL_REFRESH, "content": ORIGINAL_CONTENT,
     "api": "B", "react": "q", "runner": "nr", "timer": "Tt",
     "jsx": "J", "title": "yV", "toast": "Me", "preview_fn": "qE"},
    {"source": '(await R.image.getFromCloud(n)).data):{images:[]}',
     "preview": 'src:QE(d),loader:',
     "confirm": 'm=z(()=>{if(p){Ne.info(i(`modals.searchImage.selectRequired`));return}r(a),e()})',
     "state": '[a,o]=(0,G.useState)(null),{loading:s,data:c,error:u,run:d}=gr(async e=>',
     "refresh": 'f=z(()=>{d(oee(2,5)*100)})',
     "content": 'children:[h&&(0,K.jsx)(SV,{photoType:n.photo_type}),',
     "api": "R", "react": "G", "runner": "gr", "timer": "oee",
     "jsx": "K", "title": "SV", "toast": "Ne", "preview_fn": "QE"},
)


def _injected_variant(text: str) -> dict[str, str] | None:
    """从仍保留在回退分支中的官方 API 确认注入资源版本。"""
    matched = [v for v in POSTER_VARIANTS
               if f'{v["api"]}.image.getFromCloud(n)' in text]
    return matched[0] if len(matched) == 1 else None


def restore_poster_search_injections(text: str) -> tuple[str, int]:
    """精确逆转所有版本（v2/v3/v4/v5/v6/v7）的海报弹窗注入，恢复为官方原生结构。"""
    clean = text
    count = 0
    variant = _injected_variant(text)
    if (IMAGE_MARKER in text or IMPORT_MARKER in text) and not variant:
        raise ValueError("无法确认影视海报注入所基于的官方版本，拒绝不完整还原")

    # 1. 预览地址替换还原
    for current in POSTER_VARIANTS:
        preview = f'src:n.fntools_preview||{current["preview_fn"]}(d),loader:'
        if preview in clean:
            clean = clean.replace(preview, current["preview"])
            count += 1

    # 2. 刷新回调还原
    for current in POSTER_VARIANTS:
        refresh = f'f=z(()=>{{o(null);d({current["timer"]}(2,5)*100,FNT_source)}})'
        if refresh in clean:
            clean = clean.replace(refresh, current["refresh"])
            count += 1

    # 3. 状态与参数定义还原
    for current in POSTER_VARIANTS:
        state = (f'[a,o]=(0,{current["react"]}.useState)(null),'
                 f'[FNT_source,FNT_setSource]=(0,{current["react"]}.useState)("native"),'
                 f'{{loading:s,data:c,error:u,run:d}}={current["runner"]}(async(e,FNT_requested="native")=>')
        if state in clean:
            clean = clean.replace(state, current["state"])
            count += 1

    # 4. 数据获取三源/双源切换逻辑还原为原生云端调用
    p_start = clean.find('(await (FNT_requested===')
    if p_start != -1:
        p_end = clean.find('.data):{images:[]}', p_start)
        if p_end != -1:
            end_idx = p_end + len('.data):{images:[]}')
            if not variant:
                raise ValueError("无法确认影视海报原生查询接口，拒绝不完整还原")
            clean = clean[:p_start] + variant["source"] + clean[end_idx:]
            count += 1

    # 5. 来源切换组件容器还原（兼容历史版本 v4/v5/v6 与 v7 分段胶囊选择器）
    legacy_button_pat = r'children:\[\(0,J\.jsxs\)\("div",\{className:"flex gap-2 mb-4",children:\[.*?\]\.map\(.*?key\)\)\}\),h&&\(0,J\.jsx\)\(yV,\{photoType:n\.photo_type\}\),'
    clean, n_legacy = re.subn(legacy_button_pat, ORIGINAL_CONTENT, clean, flags=re.DOTALL)
    count += n_legacy
    for current in POSTER_VARIANTS:
        v7_bar_pat = (rf'children:\[\(0,{current["jsx"]}\.jsxs\)\("div",'
                      r'\{className:"fntools-poster-bar",children:\[.*?\)\)\}\)\]\}\),')
        clean, n_v7 = re.subn(v7_bar_pat, current["content"], clean, flags=re.DOTALL)
        count += n_v7

    # 6. 确认选中图片导入回调还原
    confirm_pat = r'm=z\(async\(\)=>\{/\*FnTools:poster-import:[^*]+\*/.*?r\(selected\),e\(\)\}\)'
    clean, n = re.subn(confirm_pat,
                       variant["confirm"] if variant else ORIGINAL_CONFIRM,
                       clean, flags=re.DOTALL)
    count += n

    # 7. 同时逆转早期误改的刮削搜索注入
    clean, n_legacy = restore_legacy_injections(clean)
    count += n_legacy

    if any(marker in clean for marker in (IMAGE_MARKER, IMPORT_MARKER)):
        raise ValueError("影视海报注入还原不完整，拒绝写入")

    return clean, count


def _proxy_base(proxy_url: str = "", port: int = 18080) -> str:
    from urllib.parse import urlsplit
    if not 1 <= int(port) <= 65535:
        raise ValueError("工具箱端口无效")
    if proxy_url:
        parsed = urlsplit(proxy_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or
                parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("工具箱代理地址必须是无凭据的 HTTP(S) 地址")
        return json.dumps(proxy_url.rstrip("/"))
    return f'(location.protocol+"//"+location.hostname+":{int(port)}")'


def _fetch_call(route: str, body: str, *, proxy_url: str = "", port: int = 18080) -> str:
    base = _proxy_base(proxy_url, port)
    return ("(async()=>{let c=new AbortController,t=setTimeout(()=>c.abort(),90000);"
            f"try{{let r=await fetch({base}+{json.dumps(route)},"
            '{method:"POST",credentials:"include",headers:{"Content-Type":"application/json"},'
            f"body:JSON.stringify({body}),signal:c.signal}});let j=await r.json();"
            'if(!r.ok||!j.ok)throw Error(j.error||j.data?.error||"图片请求失败");return j;'
            '}finally{clearTimeout(t)}})()')


def make_image_call(arg: str, *, proxy_url: str = "", port: int = 18080) -> str:
    request = _fetch_call(IMAGE_ROUTE, arg, proxy_url=proxy_url, port=port)
    return ("(async()=>{" + IMAGE_MARKER + f"let j=await {request};"
            'if(!j.data||!Array.isArray(j.data.images))throw Error("图片响应格式异常");'
            f'j.data.images=j.data.images.map(x=>x.fntools_cloud_path?Object.assign({{}},x,{{fntools_preview:{_proxy_base(proxy_url, port)}+"/api/fn-preview?path="+encodeURIComponent(x.fntools_cloud_path)}}):x.fntools_tmdb_path?Object.assign({{}},x,{{fntools_preview:{_proxy_base(proxy_url, port)}+"/api/tmdb-preview?path="+encodeURIComponent(x.fntools_tmdb_path)}}):x.fntools_fanart_path?Object.assign({{}},x,{{fntools_preview:{_proxy_base(proxy_url, port)}+"/api/fanart-preview?path="+encodeURIComponent(x.fntools_fanart_path)}}):x);'
            'return {data:j.data}})()')


def prepare_image_transform(text: str, *, proxy_url: str = "", port: int = 18080) -> tuple[str, int]:
    """支持干净文件或从历史版本（v2/v3/v4/v5/v6）无损平滑升级；任一锚点变化时拒绝改文件。"""
    clean, _ = restore_poster_search_injections(text)
    if any(m in clean for m in (OLD_IMAGE_MARKER, PREVIOUS_IMAGE_MARKER, V4_IMAGE_MARKER, V5_IMAGE_MARKER, V6_IMAGE_MARKER)):
        raise ValueError("检测到旧版海报替换补丁，请先停用旧补丁恢复飞牛自带海报，再启用新版")
    if IMAGE_MARKER in clean:
        raise ValueError("已有新版补丁，请先停用再修改代理配置")

    variants = [v for v in POSTER_VARIANTS if all(clean.count(v[k]) == 1
                for k in ("source", "preview", "confirm", "state", "refresh", "content"))]
    if len(variants) != 1:
        raise ValueError("影视海报弹窗结构发生变化，拒绝不精确的替换")
    variant = variants[0]
    result = clean.replace(variant["state"],
        f'[a,o]=(0,{variant["react"]}.useState)(null),[FNT_source,FNT_setSource]=(0,{variant["react"]}.useState)("native"),'
        f'{{loading:s,data:c,error:u,run:d}}={variant["runner"]}(async(e,FNT_requested="native")=>')
    native_call = ("(async()=>{try{return await " + make_image_call('Object.assign({},n,{source:"native"})', proxy_url=proxy_url, port=port) +
                   f';}}catch(err){{(typeof {variant["toast"]}!=="undefined"&&{variant["toast"]}.info)&&{variant["toast"]}.info("中英文海报获取失败，已回退到飞牛默认结果");return {variant["api"]}.image.getFromCloud(n)}}}})()')
    # The query marker occurs once per bundle.
    native_call = native_call.replace(IMAGE_MARKER, "")
    tmdb_call = make_image_call('Object.assign({},n,{source:"tmdb"})', proxy_url=proxy_url, port=port)
    fanart_call = make_image_call('Object.assign({},n,{source:"fanart"})', proxy_url=proxy_url, port=port).replace(IMAGE_MARKER, "")
    result = result.replace(variant["source"], '(await (FNT_requested==="tmdb"?' + tmdb_call + ':(FNT_requested==="fanart"?' + fanart_call + ':' + native_call + '))).data):{images:[]}')
    result = result.replace(variant["refresh"], f'f=z(()=>{{o(null);d({variant["timer"]}(2,5)*100,FNT_source)}})')
    jsx, title = variant["jsx"], variant["title"]
    bar = (f'(0,{jsx}.jsxs)("div",{{className:"fntools-poster-bar",children:['
           f'(0,{jsx}.jsx)("style",{{children:{json.dumps(SEGMENTED_CSS)}}}),'
           f'(0,{jsx}.jsx)("div",{{className:"fntools-poster-title",children:(0,{jsx}.jsx)({title},{{photoType:n.photo_type}})}}),'
           f'(0,{jsx}.jsx)("div",{{className:"fntools-segmented",role:"tablist","aria-label":"海报来源",children:'
           '[ ["native","飞牛"], ["tmdb","TMDB"], ["fanart","Fanart"] ].map(([key,label])=>'
           f'(0,{jsx}.jsx)("button",{{type:"button",role:"tab",disabled:FNT_source===key,'
           '"aria-selected":FNT_source===key,'
           'className:"fntools-seg-btn"+(FNT_source===key?" active":""),'
           'style:FNT_source===key?{backgroundColor:"var(--semi-color-primary, #0064ff)",color:"#ffffff",fontWeight:600,cursor:"default"}:'
           '{backgroundColor:"transparent",color:"var(--semi-color-text-2, rgba(255, 255, 255, 0.65))",cursor:"pointer"},'
           'onClick:()=>{o(null);FNT_setSource(key);d(0,key)},children:label},key))})'
           ']})')
    result = result.replace(variant["content"], 'children:[' + bar + ',')
    result = result.replace(variant["preview"], f'src:n.fntools_preview||{variant["preview_fn"]}(d),loader:')
    upload = _fetch_call(IMPORT_ROUTE,
                         'Object.assign({},n,{path:a.fntools_cloud_path||a.fntools_tmdb_path||a.fntools_fanart_path,'
                         'source:a.fntools_cloud_path?"native":(a.fntools_fanart_path?"fanart":"tmdb")})',
                         proxy_url=proxy_url, port=port)
    replacement = ('m=z(async()=>{' + IMPORT_MARKER +
                   f'if(p){{(typeof {variant["toast"]}!=="undefined"&&{variant["toast"]}.info)&&{variant["toast"]}.info(i(`modals.searchImage.selectRequired`));return}}'
                   'let selected=a;if(a.fntools_tmdb_path||a.fntools_cloud_path||a.fntools_fanart_path){o(null);try{'
                   f'let j=await {upload};'
                   'if(!j.data?.hash_path||!j.data?.filename)throw Error("图片上传响应无效");'
                   f'selected=j.data;}}catch(err){{o(a);(typeof {variant["toast"]}!=="undefined"&&{variant["toast"]}.error?{variant["toast"]}.error:console.error)(err.message||"图片导入失败");return}}}}'
                   'r(selected),e()})')
    return result.replace(variant["confirm"], replacement), 6


def apply_transform(text: str) -> tuple[str, int, list[str]]:
    new, count = prepare_image_transform(text)
    return new, count, ["海报弹窗三源切换（飞牛 / TMDB / Fanart）、预览与选中导入"]


def count_injections(body: str) -> int:
    return body.count(IMAGE_MARKER)


def is_polluted(body: str) -> bool:
    return body.count(MARKER) > 1


class PosterSearchAllLanguages(Patch):
    meta = PatchMeta(
        group="media",
        id="poster-search-all-langs", name="海报搜索（飞牛 / TMDB / Fanart）",
        desc="合并中英文原生海报，并可切换 TMDB、Fanart 高清海报来源。",
        version="0.4.2", mode="inject", risk="medium", needs_root=True,
        config_schema={
            "tmdb_token": {"type": "string", "title": "TMDB API Key / Read Access Token", "secret": True},
            "fanart_token": {"type": "string", "title": "Fanart API Key（Project API Key）", "secret": True,
                             "description": "前往 fanart.tv 免费申请的 API Key"},
            "tmdb_proxy_url": {"type": "string", "title": "TMDB 出站 HTTP 代理（可选）",
                               "description": "NAS 无法直连 TMDB 时使用，留空表示直连"},
            "fanart_proxy_url": {"type": "string", "title": "Fanart 出站 HTTP 代理（可选）",
                                 "description": "留空时默认使用 TMDB 出站代理配置或直连"},
            "poster_proxy_url": {"type": "string", "title": "工具箱代理地址（可留空）",
                                 "description": "默认同一 NAS 的 18080 端口；HTTPS 页面须填写可访问的 HTTPS 工具箱地址"},
            "assets_dir": {"type": "string", "title": "影视前端资源目录", "default": MEDIA_ASSETS_DEFAULT},
        },
        docs="Images provided by TMDB and Fanart.tv. This product uses the TMDB and Fanart.tv APIs but is not endorsed or certified by them.",
        default_enabled=True,
    )

    def _assets_dir(self, ctx: PatchContext) -> Path:
        return Path(ctx.settings.get("assets_dir") or MEDIA_ASSETS_DEFAULT)

    def _read_text(self, path: Path) -> str:
        raw = path.read_bytes()
        return (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).decode("utf-8")

    def _candidates(self, ctx: PatchContext) -> list[Path]:
        directory = self._assets_dir(ctx)
        if not directory.is_dir():
            return []
        matched: list[Path] = []
        for p in sorted(directory.glob("*.js")):
            try:
                if "modals.searchImage.selectRequired" in self._read_text(p):
                    matched.append(p)
            except (OSError, UnicodeDecodeError, gzip.BadGzipFile, EOFError):
                continue
        return matched

    def check(self, ctx: PatchContext) -> PatchStatus:
        files = self._candidates(ctx)
        if len(files) != 1:
            return PatchStatus(available=False, message="无法唯一定位受支持的影视海报弹窗")
        body = self._read_text(files[0])
        has_current = all(m in body for m in (IMAGE_MARKER, IMPORT_MARKER, PREVIEW_MARKER))
        has_old = any(m in body for m in (OLD_IMAGE_MARKER, PREVIOUS_IMAGE_MARKER, V4_IMAGE_MARKER, V5_IMAGE_MARKER, V6_IMAGE_MARKER))
        enabled = has_current or has_old
        configured_tmdb = bool(ctx.settings.get("tmdb_token"))
        configured_fanart = bool(ctx.settings.get("fanart_token"))
        cloud_compat = FnCloudClient().check_compatibility()

        if not enabled:
            message = "待启用"
        elif has_current:
            message = "默认飞牛自带海报，可切换 TMDB 与 Fanart 来源；若页面未更新请刷新影视页面（Ctrl+F5 或 Cmd+Shift+R）"
        else:
            message = "检测到历史版本海报补丁，已就绪平滑升级为三源切换（含 Fanart）"

        if MARKER in body:
            message += "；检测到旧版刮削注入残留，启用新版将精确清理"
        if not configured_tmdb:
            message += "；TMDB 需配置 API Key"
        if not configured_fanart:
            message += "；Fanart 需配置 API Key"
        if not cloud_compat.get("compatible"):
            message += f"；注意：{cloud_compat.get('message', '原生云端自检未通过')}"

        return PatchStatus(available=True, enabled=enabled,
                           healthy=True if enabled else None,
                           message=message,
                           details={"files": [f.name for f in files], "cloud_compat": cloud_compat,
                                    "version": "v7" if has_current else ("legacy" if has_old else "none")})

    def apply(self, ctx: PatchContext) -> ApplyResult:
        files = self._candidates(ctx)
        if len(files) != 1:
            return ApplyResult(ok=False, message="无法唯一定位影视海报弹窗，未改动文件")
        path = files[0]
        text = self._read_text(path)
        try:
            port = int(ctx.settings.get("port") or getattr(_env, "PORT", 18080) or 18080)
        except (TypeError, ValueError):
            port = 18080
        try:
            changed, count = prepare_image_transform(text,
                proxy_url=ctx.settings.get("poster_proxy_url") or "",
                port=port)
        except ValueError as exc:
            return ApplyResult(ok=False, message=str(exc))
        if text == changed:
            return ApplyResult(ok=True, message="已处于目标海报搜索配置状态，无需重复写入")
        if not ctx.dry_run:
            raw = path.read_bytes()
            data = changed.encode("utf-8")
            if raw[:2] == b"\x1f\x8b":
                data = gzip.compress(data, mtime=0)
            ctx.write(path, data)
        return ApplyResult(ok=True, message="海报弹窗已启用飞牛 / TMDB / Fanart 三源切换" if not ctx.dry_run else "预演完成",
                           actions=[f"{path.name}：精确更新海报搜索组件（支持飞牛 / TMDB / Fanart 三源）"])

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        files = self._candidates(ctx)
        if len(files) != 1:
            return False, "无法唯一定位目标文件"
        text = self._read_text(files[0])
        valid = (all(text.count(m) == 1 for m in (IMAGE_MARKER, IMPORT_MARKER))
                 and MARKER not in text
                 and not any(m in text for m in (OLD_IMAGE_MARKER, PREVIOUS_IMAGE_MARKER, V4_IMAGE_MARKER, V5_IMAGE_MARKER, V6_IMAGE_MARKER)))
        return valid, "" if valid else "补丁标记缺失或旧注入仍残留"

    def revert(self, ctx: PatchContext) -> ApplyResult:
        files = self._candidates(ctx)
        if len(files) == 1:
            path = files[0]
            text = self._read_text(path)
            cleaned, count = restore_poster_search_injections(text)
            if count > 0:
                if not ctx.dry_run:
                    raw = path.read_bytes()
                    data = cleaned.encode("utf-8")
                    if raw[:2] == b"\x1f\x8b":
                        data = gzip.compress(data, mtime=0)
                    ctx.write(path, data)
                return ApplyResult(ok=True, message="已清除海报弹窗多源注入，恢复飞牛自带海报")
        return ApplyResult(ok=True, message="无需额外恢复")

    def residue_free(self, ctx: PatchContext) -> bool | None:
        files = self._candidates(ctx)
        if len(files) != 1:
            return None
        text = self._read_text(files[0])
        return not any(m in text for m in (
            MARKER, IMAGE_MARKER, IMPORT_MARKER, PREVIEW_MARKER, OLD_IMAGE_MARKER,
            PREVIOUS_IMAGE_MARKER, V4_IMAGE_MARKER, V5_IMAGE_MARKER, V6_IMAGE_MARKER))

    def _images(self, body: dict) -> tuple[dict, MediaClient, Any]:
        cfg = _store.CONFIG.all()
        media = MediaClient(cfg.get("media_base") or "http://127.0.0.1:5666", cfg.get("media_token") or "")
        guid = str(body.get("guid") or "")
        raw_photo_type = str(body.get("photo_type") or "").strip()
        photo_type_map = {
            "poster": "posters", "posters": "posters", "primary": "posters",
            "backdrop": "backdrops", "backdrops": "backdrops",
            "logo": "logos", "logos": "logos",
            "profile": "profiles", "profiles": "profiles",
        }
        photo_type = photo_type_map.get(raw_photo_type.lower())
        if not guid or not photo_type:
            raise ValueError("缺少有效条目或不支持的图片类型")
        # guid 会拼进 /item/{guid} 路径，只接受影视条目 guid 的字符集，防止路径注入。
        if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", guid):
            raise ValueError("无效的条目 guid")
        target = None
        entries = media.library_entries()
        if entries:
            target = next((item for item in entries if str(item.get("guid")) == guid), None)
        if not target:
            resp = media.item_info(guid)
            if resp.ok and isinstance(resp.data, dict):
                inner = resp.data.get("data")
                target = inner if isinstance(inner, dict) else resp.data
        if not target:
            raise ValueError("在影视中找不到目标条目")
        category = str(target.get("type") or target.get("category") or body.get("category") or "").lower()
        category = {"series": "tv", "boxset": "collection"}.get(category, category)
        if category not in {"movie", "tv", "collection", "person"}:
            raise ValueError("当前支持电影、剧集、合集的海报搜索")
        raw_id = str(target.get("tmdb_id") or target.get("trim_id") or "")
        match = re.fullmatch(r"(?:tm|tt)?([0-9]+)", raw_id.strip())
        if not match:
            raise ValueError("条目缺少可确认的 TMDB ID，请先完成刮削")

        if body.get("source") == "native":
            if category not in {"movie", "tv"}:
                raise ValueError("飞牛中英文海报当前支持电影和剧集")
            cloud = FnCloudClient()
            trim_id = ("tm" if category == "movie" else "tt") + match[1]
            rows = []
            cloud_errors = []
            for language in ("zh-CN", "en"):
                try:
                    response = cloud.images(category, trim_id, language)
                    candidates = response.get(photo_type, [])
                    if isinstance(candidates, list):
                        for item in candidates:
                            p = None
                            lang = language
                            if isinstance(item, dict):
                                p = item.get("file_path") or item.get("path") or item.get("filename")
                                l = item.get("iso_639_1") or item.get("language")
                                if isinstance(l, str) and l:
                                    lang = l
                            elif isinstance(item, str):
                                p = item
                            if isinstance(p, str) and p:
                                if not p.startswith("/"):
                                    p = "/" + p
                                rows.append((p, lang))
                except Exception as err:
                    cloud_errors.append(err)
            if not rows and cloud_errors:
                raise cloud_errors[0]
            images, seen = [], set()
            for path, language in rows:
                if not isinstance(path, str) or not cloud.PATH.fullmatch(path) or path in seen:
                    continue
                seen.add(path)
                images.append({"filename": path.rsplit("/", 1)[-1],
                               "hash_path": "fntools:cloud:" + path,
                               "fntools_cloud_path": path, "language": language})
            return {"images": images}, media, cloud

        if body.get("source") == "fanart":
            if category not in {"movie", "tv"}:
                raise ValueError("Fanart 海报当前仅支持电影和剧集")
            fanart_token = (cfg.get("fanart_token") or "").strip()
            if not fanart_token:
                raise ValueError("请先在工具箱配置 Fanart API Key（可前往 fanart.tv 免费申请）")
            proxy_url = cfg.get("fanart_proxy_url") or cfg.get("tmdb_proxy_url") or ""
            fanart = FanartClient(fanart_token, proxy_url=proxy_url)

            imdb_id = str(target.get("imdb_id") or "").strip()
            tvdb_id = str(target.get("tvdb_id") or target.get("thetvdb_id") or target.get("tvdb") or "").strip()
            tmdb_id = match[1]

            if category == "tv" and not tvdb_id:
                try:
                    info_resp = media.item_info(guid)
                    if info_resp.ok and isinstance(info_resp.data, dict):
                        inner = info_resp.data.get("data")
                        detail = inner if isinstance(inner, dict) else info_resp.data
                        if isinstance(detail, dict):
                            tvdb_id = str(detail.get("tvdb_id") or detail.get("thetvdb_id") or detail.get("tvdb") or "").strip()
                            if not imdb_id and detail.get("imdb_id"):
                                imdb_id = str(detail.get("imdb_id")).strip()
                except Exception:
                    pass

            if category == "tv" and not tvdb_id and cfg.get("tmdb_token"):
                try:
                    tmdb = TmdbClient(cfg.get("tmdb_token") or "", proxy_url=cfg.get("tmdb_proxy_url") or "")
                    ext = tmdb.external_ids("tv", tmdb_id)
                    found_tvdb = ext.get("tvdb_id")
                    if found_tvdb:
                        tvdb_id = str(found_tvdb)
                    if not imdb_id and ext.get("imdb_id"):
                        imdb_id = str(ext.get("imdb_id"))
                except Exception:
                    pass

            if category == "tv" and not tvdb_id and not (imdb_id and imdb_id.startswith("tt")):
                if not cfg.get("tmdb_token"):
                    raise ValueError("Fanart 剧集海报需 TVDB ID，请在设置中配置 TMDB API Key 以便自动关联")
                raise ValueError("未能从 TMDB 查到该剧集对应的 TVDB 标识，暂无法查询 Fanart 剧集海报")

            response = fanart.images(category, tmdb_id, tvdb_id=tvdb_id, imdb_id=imdb_id)
            type_keys = {
                ("movie", "posters"): ["movieposter"],
                ("movie", "backdrops"): ["moviebackground"],
                ("movie", "logos"): ["hdmovielogo", "movielogo"],
                ("tv", "posters"): ["tvposter", "seasonposter"],
                ("tv", "backdrops"): ["showbackground"],
                ("tv", "logos"): ["hdtvlogo", "clearlogo"],
            }
            keys = type_keys.get((category, photo_type), [])
            images = []
            seen = set()
            for k in keys:
                candidates = response.get(k, [])
                if not isinstance(candidates, list):
                    continue
                for item in candidates:
                    if not isinstance(item, dict):
                        continue
                    url = item.get("url") or item.get("file_path")
                    if not isinstance(url, str):
                        continue
                    parsed_path = urllib.parse.urlsplit(url).path
                    if not parsed_path.startswith("/"):
                        parsed_path = "/" + parsed_path
                    if not FanartClient.PATH.fullmatch(parsed_path) or parsed_path in seen:
                        continue
                    seen.add(parsed_path)
                    lang = item.get("lang")
                    lang_val = None if (not lang or lang == "00") else lang
                    images.append({
                        "filename": parsed_path.rsplit("/", 1)[-1],
                        "hash_path": "fntools:fanart:" + parsed_path,
                        "fntools_fanart_path": parsed_path,
                        "fntools_preview": fanart.preview_url(parsed_path),
                        "language": lang_val,
                        "likes": item.get("likes"),
                        "width": item.get("width"),
                        "height": item.get("height"),
                    })
            return {"images": images}, media, fanart

        if body.get("source", "tmdb") != "tmdb":
            raise ValueError("不支持的图片来源")

        tmdb = TmdbClient(cfg.get("tmdb_token") or "", proxy_url=cfg.get("tmdb_proxy_url") or "")
        response = tmdb.images(category, match[1])
        rows = response.get(photo_type, [])
        if not isinstance(rows, list):
            raise ValueError("TMDB 图片列表格式异常")
        images = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            path = row.get("file_path")
            if not isinstance(path, str) or not TmdbClient.PATH.fullmatch(path) or path in seen:
                continue
            seen.add(path)
            images.append({"filename": path.rsplit("/", 1)[-1], "hash_path": "fntools:tmdb:" + path,
                           "fntools_tmdb_path": path, "fntools_preview": tmdb.image_url(path),
                           "language": row.get("iso_639_1"), "width": row.get("width"), "height": row.get("height")})
        return {"images": images}, media, tmdb


    def _is_enabled(self) -> bool:
        if _store.patch_state(self.meta.id).get("enabled"):
            return True
        try:
            return bool(self.check(PatchContext()).enabled)
        except Exception:
            return False

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path not in {"/images", "/import"}:
            return None
        if method != "POST":
            return 405, {"error": "仅支持 POST"}
        if not self._is_enabled():
            return 409, {"error": "海报搜索补丁未启用"}
        try:
            data, media, client = self._images(body)
            if path == "/images":
                return 200, {"ok": True, "data": data}
            wanted = body.get("path")
            if not any((row.get("fntools_cloud_path") or row.get("fntools_tmdb_path") or row.get("fntools_fanart_path")) == wanted for row in data["images"]):
                raise ValueError("选中图片不属于当前条目的候选结果")
            image = client.download(wanted)
            if len(image) > MEDIA_UPLOAD_MAX_BYTES:
                raise ValueError(
                    f"图片体积 {len(image) / 1_000_000:.1f} MB 超过飞牛影视 5 MB 上传上限，"
                    "请选择其他尺寸较小的图片"
                )
            if image.startswith(b"\xff\xd8\xff"):
                suffix = ".jpg"
            elif image.startswith(b"\x89PNG\r\n\x1a\n"):
                suffix = ".png"
            elif image.startswith(b"RIFF") and image[8:12] == b"WEBP":
                suffix = ".webp"
            else:
                raise ValueError("下载的内容不是有效 JPEG / PNG / WebP 图片，已拒绝导入")
            fd, name = tempfile.mkstemp(suffix=suffix, prefix="fntools-poster-")
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(image)
                raw_type = str(body.get("photo_type") or "posters").lower()
                kind_map = {
                    "posters": "poster", "poster": "poster", "primary": "poster",
                    "backdrops": "backdrop", "backdrop": "backdrop",
                    "logos": "logo", "logo": "logo",
                    "profiles": "poster", "profile": "poster",
                }
                kind = kind_map.get(raw_type, "poster")
                result = media.upload_image(name, image_type=kind)
            finally:
                Path(name).unlink(missing_ok=True)
            uploaded = result.data.get("data") if isinstance(result.data, dict) else None
            if not result.ok or not isinstance(uploaded, dict) or not uploaded.get("hash_path") or not uploaded.get("filename"):
                raise ValueError("上传选中图片至影视失败：" + (result.error or "响应缺少图片标识"))
            return 200, {"ok": True, "data": {"hash_path": uploaded["hash_path"], "filename": uploaded["filename"]}}
        except (ValueError, TmdbError, FnCloudError, FanartError) as exc:
            return 400, {"error": str(exc)}
        except Exception:
            return 502, {"error": "海报查询或导入失败，请检查影视与图片来源连接"}


register(PosterSearchAllLanguages)
