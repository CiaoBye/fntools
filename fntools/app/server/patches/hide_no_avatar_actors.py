"""飞牛影视详情页：隐藏无头像演员（可选同时隐藏无头像幕后人员）。"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core import js_bundle
from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

MARKER = "/*FnTools:hide-no-avatar-actors:v2*/"
BH_ANCHOR = "BH=({parentClassName:e,routeType:t,persons:n=[],titleVisible:r=!0})=>{let{t:i}=l(),"
UH_ANCHOR = "UH=({parentClassName:e,routeType:t,persons:n=[],titleVisible:r=!0})=>{let{t:i}=l(),"
RU_ANCHOR = "rU=({parentClassName:e,routeType:t,persons:n=[],titleVisible:r=!0})=>{let{t:i}=l(),"
FU_ANCHOR = "FU=({parentClassName:e,routeType:t,persons:n=[],titleVisible:r=!0})=>{let{t:i}=l(),"
ACTOR_ANCHORS = ((BH_ANCHOR, "q"), (UH_ANCHOR, "G"), (RU_ANCHOR, "W"), (FU_ANCHOR, "K"))
MEDIA_ASSETS_DEFAULT = js_bundle.MEDIA_ASSETS_DEFAULT
_LEGACY_INJECTION = re.compile(
    r";/\*FnTools:hide-no-avatar-actors:[^*]+\*/n=\(0,(?:q|G|W|K)\.useMemo\)\(\(\)=>\{let c=(?:true|false);return\(n\|\|\[\]\)\.filter\(p=>\{.*?\}\)\},\[n\]\);let ",
    re.DOTALL,
)


def make_filter_code(filter_crew: bool, react: str = "q") -> str:
    fc = "true" if filter_crew else "false"
    return (
        f";{MARKER}n=(0,{react}.useMemo)(()=>{{let c={fc};return(n||[]).filter(p=>"
        '{let s=String(p?.profilePath||p?.profile_path||"").trim();'
        'let f=s.includes("13aMSYBX")||s.includes("Aqon0a2");let h=Boolean(s&&!f);'
        'let d=(p?.job==="Director"||p?.job==="导演"||(typeof ln!=="undefined"&&p?.job===ln?.Director)||(typeof ze!=="undefined"&&p?.job===ze?.Director)||(typeof N!=="undefined"&&p?.job===N?.Director)||String(p?.job||"").toLowerCase()==="director");'
        "return h||(!c&&d)})},[n]);let "
    )


def restore_hide_actors_injection(text: str) -> tuple[str, int]:
    clean, count = text, 0
    for react in sorted({r for _, r in ACTOR_ANCHORS}):
        for fc in (False, True):
            code = make_filter_code(fc, react)
            if code in clean:
                count += clean.count(code)
                clean = clean.replace(code, ",")
    clean, legacy = _LEGACY_INJECTION.subn(",", clean)
    return clean, count + legacy


def has_injection_residue(text: str) -> bool:
    return MARKER in text or "hide-no-avatar-actors" in text


def restored_cleanly(text: str) -> bool:
    return not has_injection_residue(text) and sum(text.count(anchor) == 1 for anchor, _ in ACTOR_ANCHORS) == 1


def prepare_hide_actors_transform(text: str, *, filter_crew: bool = False) -> tuple[str, int]:
    clean, _ = restore_hide_actors_injection(text)
    if has_injection_residue(clean):
        raise ValueError("旧的注入代码无法精确识别，拒绝叠加修改；请先在影视中重新安装前端或手动恢复")
    matches = [(a, r) for a, r in ACTOR_ANCHORS if clean.count(a) == 1]
    if len(matches) != 1:
        raise ValueError("影视详情页演职人员组件结构发生变化，拒绝不精确的替换")
    anchor, react = matches[0]
    return clean.replace(anchor, anchor[:-1] + make_filter_code(filter_crew, react)), 1


class HideNoAvatarActors(Patch):
    meta = PatchMeta(
        group="media", id="hide-no-avatar-actors", name="隐藏无头像演员",
        desc="隐藏详情页中没有头像的演员（无头像导演默认保留），可选同时隐藏无头像幕后人员。",
        version="1.0.1", mode="inject", risk="low", needs_root=True, default_enabled=True,
        config_schema={
            "filter_crew": {"type": "boolean", "title": "同时隐藏无头像幕后人员", "default": False,
                            "description": "默认关闭（隐藏无头像演员与编剧等，仅保留无头像导演）；开启后所有无头像演职人员均隐藏（含导演）"},
            "assets_dir": {"type": "string", "title": "影视前端资源目录", "default": MEDIA_ASSETS_DEFAULT},
        },
        docs="修改影视详情页演职人员前端渲染逻辑，不影响条目元数据或数据库，支持一键还原与配置即时切换。",
    )

    def _assets_dir(self, ctx: PatchContext) -> Path:
        return js_bundle.assets_dir(ctx, MEDIA_ASSETS_DEFAULT)

    def _read_text(self, path: Path) -> str:
        return js_bundle.read_bundle_text(path)

    def _candidates(self, ctx: PatchContext) -> list[Path]:
        return js_bundle.find_bundle_candidates(
            self._assets_dir(ctx), lambda body: any(a in body for a, _ in ACTOR_ANCHORS) or MARKER in body, reader=self._read_text,
        )

    def check(self, ctx: PatchContext) -> PatchStatus:
        files = self._candidates(ctx)
        if len(files) != 1:
            return PatchStatus(available=False, message="无法唯一定位影视演职人员组件前端资源")
        body = self._read_text(files[0])
        enabled, filter_crew = MARKER in body, bool(ctx.settings.get("filter_crew", False))
        mode = "同时隐藏无头像幕后人员" if "let c=true" in body else "隐藏无头像演职人员（保留无头像导演）"
        return PatchStatus(available=True, enabled=enabled, healthy=enabled,
                           message=f"已生效：{mode}；刷新影视页面生效" if enabled else "待启用；启用后将隐藏无头像演员",
                           details={"files": [f.name for f in files], "filter_crew": filter_crew})

    def apply(self, ctx: PatchContext) -> ApplyResult:
        files = self._candidates(ctx)
        if len(files) != 1:
            return ApplyResult(ok=False, message="无法唯一定位影视前端资源，未改动文件")
        path, text, filter_crew = files[0], self._read_text(files[0]), bool(ctx.settings.get("filter_crew", False))
        try:
            changed, _ = prepare_hide_actors_transform(text, filter_crew=filter_crew)
        except ValueError as exc:
            return ApplyResult(ok=False, message=str(exc))
        if text == changed:
            return ApplyResult(ok=True, message="已处于目标配置状态，无需重复写入")
        if not ctx.dry_run:
            js_bundle.write_bundle_text(ctx, path, changed)
        mode = "同时隐藏无头像幕后人员" if filter_crew else "隐藏无头像演职人员（保留无头像导演）"
        return ApplyResult(ok=True, message=f"已成功应用「隐藏无头像演员」（{mode}）" if not ctx.dry_run else "预演完成",
                           actions=[f"{path.name}：精确更新演职人员渲染组件（{mode}）"])

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        files = self._candidates(ctx)
        if len(files) != 1:
            return False, "无法唯一定位目标文件"
        valid = self._read_text(files[0]).count(MARKER) == 1
        return valid, "" if valid else "补丁标记缺失或多次注入"

    def revert(self, ctx: PatchContext) -> ApplyResult:
        files = self._candidates(ctx)
        if len(files) == 1 and has_injection_residue(text := self._read_text(files[0])):
            cleaned, count = restore_hide_actors_injection(text)
            if not count or not restored_cleanly(cleaned):
                return ApplyResult(ok=False, message=f"{files[0].name} 中的注入代码无法精确识别，已拒绝写入以免损坏前端；可在应用中心重新安装飞牛影视恢复原版文件")
            if not ctx.dry_run:
                js_bundle.write_bundle_text(ctx, files[0], cleaned)
            return ApplyResult(ok=True, message="已清除详情页演职人员过滤逻辑，恢复原版显示")
        return ApplyResult(ok=True, message="无需额外恢复")

    def residue_free(self, ctx: PatchContext) -> bool | None:
        files = self._candidates(ctx)
        return None if len(files) != 1 else not has_injection_residue(self._read_text(files[0]))

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path != "/test-filter" or method != "POST":
            return None
        persons = body.get("persons", [])
        if not isinstance(persons, list):
            return 400, {"error": "persons 必须是列表"}
        filter_crew, filtered = bool(body.get("filter_crew", False)), []
        for p in persons:
            if not isinstance(p, dict):
                continue
            profile = str(p.get("profilePath") or p.get("profile_path") or "").strip()
            has_avatar = bool(profile) and "13aMSYBX" not in profile and "Aqon0a2" not in profile
            is_director = str(p.get("job") or "").strip().lower() in {"director", "导演"} or p.get("job") in {"Director", "导演"}
            if has_avatar or (not filter_crew and is_director):
                filtered.append(p)
        return 200, {"ok": True, "filter_crew": filter_crew, "total": len(persons),
                     "kept": len(filtered), "filtered": len(persons) - len(filtered), "result": filtered}


register(HideNoAvatarActors)
