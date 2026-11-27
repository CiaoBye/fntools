"""飞牛影视详情页：隐藏无头像演员（可选同时隐藏无头像幕后人员）。"""
from __future__ import annotations

import gzip
import re
from pathlib import Path
from typing import Any

from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

MARKER = "/*FnTools:hide-no-avatar-actors:v2*/"
BH_ANCHOR = "BH=({parentClassName:e,routeType:t,persons:n=[],titleVisible:r=!0})=>{let{t:i}=l(),"
UH_ANCHOR = "UH=({parentClassName:e,routeType:t,persons:n=[],titleVisible:r=!0})=>{let{t:i}=l(),"
ACTOR_ANCHORS = ((BH_ANCHOR, "q"), (UH_ANCHOR, "G"))
MEDIA_ASSETS_DEFAULT = "/usr/local/apps/@appcenter/trim.media/static/assets"


def make_filter_code(filter_crew: bool, react: str = "q") -> str:
    fc = "true" if filter_crew else "false"
    return (
        f";{MARKER}n=(0,{react}.useMemo)(()=>"
        f"{{let c={fc};return(n||[]).filter(p=>"
        f"{{let s=String(p?.profilePath||p?.profile_path||\"\").trim();"
        f"let f=s.includes(\"13aMSYBX\")||s.includes(\"Aqon0a2\");"
        f"let h=Boolean(s&&!f);"
        f"let d=(p?.job===\"Director\"||p?.job===\"导演\"||(typeof ln!==\"undefined\"&&p?.job===ln?.Director)||String(p?.job||\"\").toLowerCase()===\"director\");"
        f"return h||(!c&&d)}})"
        f"}},[n]);let "
    )


_LEGACY_INJECTION = re.compile(
    r";/\*FnTools:hide-no-avatar-actors:[^*]+\*/n=\(0,(?:q|G)\.useMemo\)\(\(\)=>\{let c=(?:true|false);return\(n\|\|\[\]\)\.filter\(p=>\{.*?\}\)\},\[n\]\);let ",
    re.DOTALL,
)


def restore_hide_actors_injection(text: str) -> tuple[str, int]:
    """精确移除注入代码，还原为原始的逗号分隔。

    先按当前版本生成的完整注入串逐字匹配；再用带完整起止结构的正则兼容旧版注入。
    不做「截到下一个 ;let 」之类的模糊兜底：注入代码内部本身就有 `;let f=`，
    模糊截断会切坏前端 JS。匹配不上时返回 count=0，由调用方拒绝写入。
    """
    clean, count = text, 0
    for react in sorted({react for _, react in ACTOR_ANCHORS}):
        for filter_crew in (False, True):
            code = make_filter_code(filter_crew, react)
            if code in clean:
                count += clean.count(code)
                clean = clean.replace(code, ",")
    clean, legacy = _LEGACY_INJECTION.subn(",", clean)
    return clean, count + legacy


def has_injection_residue(text: str) -> bool:
    return MARKER in text or "hide-no-avatar-actors" in text


def restored_cleanly(text: str) -> bool:
    """还原结果必须不含注入残留，且原始锚点恰好恢复一处。"""
    if has_injection_residue(text):
        return False
    return sum(text.count(anchor) == 1 for anchor, _ in ACTOR_ANCHORS) == 1


def prepare_hide_actors_transform(text: str, *, filter_crew: bool = False) -> tuple[str, int]:
    clean, _ = restore_hide_actors_injection(text)
    if has_injection_residue(clean):
        raise ValueError("旧的注入代码无法精确识别，拒绝叠加修改；请先在影视中重新安装前端或手动恢复")
    matches = [(anchor, react) for anchor, react in ACTOR_ANCHORS
               if clean.count(anchor) == 1]
    if len(matches) != 1:
        raise ValueError("影视详情页演职人员组件结构发生变化，拒绝不精确的替换")
    anchor, react = matches[0]
    replacement = anchor[:-1] + make_filter_code(filter_crew, react)
    return clean.replace(anchor, replacement), 1


class HideNoAvatarActors(Patch):
    meta = PatchMeta(
        group="media",
        id="hide-no-avatar-actors",
        name="隐藏无头像演员",
        desc="隐藏详情页中没有头像的演员（无头像导演默认保留），可选同时隐藏无头像幕后人员。",
        version="1.0.1",
        mode="inject",
        risk="low",
        needs_root=True,
        config_schema={
            "filter_crew": {
                "type": "boolean",
                "title": "同时隐藏无头像幕后人员",
                "default": False,
                "description": "默认关闭（隐藏无头像演员与编剧等，仅保留无头像导演）；开启后所有无头像演职人员均隐藏（含导演）",
            },
            "assets_dir": {
                "type": "string",
                "title": "影视前端资源目录",
                "default": MEDIA_ASSETS_DEFAULT,
            },
        },
        docs="修改影视详情页演职人员前端渲染逻辑，不影响条目元数据或数据库，支持一键还原与配置即时切换。",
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
        candidates = []
        for p in sorted(directory.glob("*.js")):
            try:
                body = self._read_text(p)
                if any(anchor in body for anchor, _ in ACTOR_ANCHORS) or MARKER in body:
                    candidates.append(p)
            except Exception:
                continue
        return candidates

    def check(self, ctx: PatchContext) -> PatchStatus:
        files = self._candidates(ctx)
        if len(files) != 1:
            return PatchStatus(available=False, message="无法唯一定位影视演职人员组件前端资源")
        body = self._read_text(files[0])
        enabled = MARKER in body
        filter_crew = bool(ctx.settings.get("filter_crew", False))
        if enabled:
            has_crew = "let c=true" in body
            mode_desc = "同时隐藏无头像幕后人员" if has_crew else "隐藏无头像演职人员（保留无头像导演）"
            message = f"已生效：{mode_desc}；刷新影视页面生效"
        else:
            message = "待启用；启用后将隐藏无头像演员"
        return PatchStatus(
            available=True,
            enabled=enabled,
            healthy=enabled,
            message=message,
            details={
                "files": [f.name for f in files],
                "filter_crew": filter_crew,
            },
        )

    def apply(self, ctx: PatchContext) -> ApplyResult:
        files = self._candidates(ctx)
        if len(files) != 1:
            return ApplyResult(ok=False, message="无法唯一定位影视前端资源，未改动文件")
        path = files[0]
        text = self._read_text(path)
        filter_crew = bool(ctx.settings.get("filter_crew", False))

        try:
            changed, count = prepare_hide_actors_transform(text, filter_crew=filter_crew)
        except ValueError as exc:
            return ApplyResult(ok=False, message=str(exc))

        if text == changed:
            return ApplyResult(ok=True, message="已处于目标配置状态，无需重复写入")

        if not ctx.dry_run:
            raw = path.read_bytes()
            data = changed.encode("utf-8")
            if raw[:2] == b"\x1f\x8b":
                data = gzip.compress(data, mtime=0)
            ctx.write(path, data)

        mode_str = "同时隐藏无头像幕后人员" if filter_crew else "隐藏无头像演职人员（保留无头像导演）"
        return ApplyResult(
            ok=True,
            message=f"已成功应用「隐藏无头像演员」（{mode_str}）" if not ctx.dry_run else "预演完成",
            actions=[f"{path.name}：精确更新演职人员渲染组件（{mode_str}）"],
        )

    def verify(self, ctx: PatchContext) -> tuple[bool, str]:
        files = self._candidates(ctx)
        if len(files) != 1:
            return False, "无法唯一定位目标文件"
        text = self._read_text(files[0])
        valid = text.count(MARKER) == 1
        return valid, "" if valid else "补丁标记缺失或多次注入"

    def revert(self, ctx: PatchContext) -> ApplyResult:
        files = self._candidates(ctx)
        if len(files) == 1:
            text = self._read_text(files[0])
            if has_injection_residue(text):
                cleaned, count = restore_hide_actors_injection(text)
                if not count or not restored_cleanly(cleaned):
                    # 无法精确还原时绝不写回半截 JS，交给用户处理（重新安装影视前端即可恢复）。
                    return ApplyResult(ok=False, message=(
                        f"{files[0].name} 中的注入代码无法精确识别，已拒绝写入以免损坏前端；"
                        "可在应用中心重新安装飞牛影视恢复原版文件"))
                if not ctx.dry_run:
                    raw = files[0].read_bytes()
                    data = cleaned.encode("utf-8")
                    if raw[:2] == b"\x1f\x8b":
                        data = gzip.compress(data, mtime=0)
                    ctx.write(files[0], data)
                return ApplyResult(ok=True, message="已清除详情页演职人员过滤逻辑，恢复原版显示")
        return ApplyResult(ok=True, message="无需额外恢复")

    def residue_free(self, ctx: PatchContext) -> bool | None:
        files = self._candidates(ctx)
        if len(files) != 1:
            return None
        text = self._read_text(files[0])
        return not has_injection_residue(text)

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path == "/test-filter" and method == "POST":
            persons = body.get("persons", [])
            if not isinstance(persons, list):
                return 400, {"error": "persons 必须是列表"}
            filter_crew = bool(body.get("filter_crew", False))
            filtered = []
            for p in persons:
                if not isinstance(p, dict):
                    continue
                profile = str(p.get("profilePath") or p.get("profile_path") or "").strip()
                is_placeholder = "13aMSYBX" in profile or "Aqon0a2" in profile
                has_avatar = bool(profile) and not is_placeholder
                job = str(p.get("job") or "").strip().lower()
                is_director = (
                    job in {"director", "导演"}
                    or p.get("job") == "Director"
                    or p.get("job") == "导演"
                )
                if has_avatar:
                    filtered.append(p)
                elif not filter_crew and is_director:
                    filtered.append(p)
            return 200, {
                "ok": True,
                "filter_crew": filter_crew,
                "total": len(persons),
                "kept": len(filtered),
                "filtered": len(persons) - len(filtered),
                "result": filtered,
            }
        return None


register(HideNoAvatarActors)
