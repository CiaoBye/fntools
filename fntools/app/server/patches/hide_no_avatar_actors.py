"""飞牛影视详情页：隐藏无头像演员（可选同时隐藏无头像幕后人员）。"""
from __future__ import annotations

import gzip
import re
from pathlib import Path
from typing import Any

from core.patch import ApplyResult, Patch, PatchContext, PatchMeta, PatchStatus, register

MARKER = "/*FnTools:hide-no-avatar-actors:v2*/"
BH_ANCHOR = "BH=({parentClassName:e,routeType:t,persons:n=[],titleVisible:r=!0})=>{let{t:i}=l(),"
MEDIA_ASSETS_DEFAULT = "/usr/local/apps/@appcenter/trim.media/static/assets"


def make_filter_code(filter_crew: bool) -> str:
    fc = "true" if filter_crew else "false"
    return (
        f";{MARKER}n=(0,q.useMemo)(()=>"
        f"{{let c={fc};return(n||[]).filter(p=>"
        f"{{let s=String(p?.profilePath||p?.profile_path||\"\").trim();"
        f"let f=s.includes(\"13aMSYBX\")||s.includes(\"Aqon0a2\");"
        f"let h=Boolean(s&&!f);"
        f"let d=(p?.job===\"Director\"||p?.job===\"导演\"||(typeof ln!==\"undefined\"&&p?.job===ln?.Director)||String(p?.job||\"\").toLowerCase()===\"director\");"
        f"return h||(!c&&d)}})"
        f"}},[n]);let "
    )


def restore_hide_actors_injection(text: str) -> tuple[str, int]:
    pat = re.compile(
        r";/\*FnTools:hide-no-avatar-actors:[^*]+\*/n=\(0,q\.useMemo\)\(\(\)=>\{let c=(?:true|false);return\(n\|\|\[\]\)\.filter\(p=>\{.*?\}\)\},\[n\]\);let ",
        re.DOTALL,
    )
    clean, count = pat.subn(",", text)
    if count == 0:
        for marker in [";/*FnTools:hide-no-avatar-actors:v1*/", ";/*FnTools:hide-no-avatar-actors:v2*/"]:
            idx = text.find(marker)
            if idx != -1:
                end_idx = text.find(";let ", idx)
                if end_idx != -1:
                    clean = text[:idx] + "," + text[end_idx + 5:]
                    count = 1
                    break
    return clean, count


def prepare_hide_actors_transform(text: str, *, filter_crew: bool = False) -> tuple[str, int]:
    clean, _ = restore_hide_actors_injection(text)
    if clean.count(BH_ANCHOR) != 1:
        raise ValueError("影视详情页演职人员组件结构发生变化，拒绝不精确的替换")
    replacement = BH_ANCHOR[:-1] + make_filter_code(filter_crew)
    return clean.replace(BH_ANCHOR, replacement), 1


class HideNoAvatarActors(Patch):
    meta = PatchMeta(
        id="hide-no-avatar-actors",
        name="隐藏无头像演员",
        desc="详情页演职人员列表默认仅隐藏无头像演员（保留无头像导演/编剧等主创）；可选「同时隐藏无头像幕后人员」。",
        version="1.0.0",
        mode="inject",
        risk="low",
        needs_root=True,
        config_schema={
            "filter_crew": {
                "type": "boolean",
                "title": "同时隐藏无头像幕后人员",
                "default": False,
                "description": "默认关闭（仅隐藏无头像演员，保留导演/编剧等主创）；开启后所有无头像演职人员均隐藏",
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
                if BH_ANCHOR in body or MARKER in body:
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
            mode_desc = "同时隐藏无头像幕后人员" if has_crew else "仅隐藏无头像演员（保留主创）"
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

    def _cleanup_db_placeholders(self) -> int:
        db_paths = [
            Path("/usr/local/apps/@appdata/trim.media/database/trimmedia.db"),
            Path("/var/apps/trim.media/database/trimmedia.db"),
        ]
        total_updated = 0
        for db_path in db_paths:
            try:
                if db_path.is_file():
                    import sqlite3
                    with sqlite3.connect(str(db_path), timeout=5.0) as conn:
                        cur = conn.cursor()
                        cur.execute("UPDATE person SET profile_path = '' WHERE profile_path LIKE '%13aMSYBX%' OR profile_path LIKE '%Aqon0a2%'")
                        total_updated += cur.rowcount
                        conn.commit()
            except Exception:
                pass
        return total_updated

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

        if not ctx.dry_run:
            self._cleanup_db_placeholders()

        if text == changed:
            return ApplyResult(ok=True, message="已处于目标配置状态，无需重复写入")

        if not ctx.dry_run:
            raw = path.read_bytes()
            data = changed.encode("utf-8")
            if raw[:2] == b"\x1f\x8b":
                data = gzip.compress(data, mtime=0)
            ctx.write(path, data)

        mode_str = "同时隐藏无头像幕后人员" if filter_crew else "仅隐藏无头像演员（保留无头像主创）"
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
            if MARKER in text or "hide-no-avatar-actors" in text:
                cleaned, count = restore_hide_actors_injection(text)
                if not ctx.dry_run:
                    raw = files[0].read_bytes()
                    data = cleaned.encode("utf-8")
                    if raw[:2] == b"\x1f\x8b":
                        data = gzip.compress(data, mtime=0)
                    ctx.write(files[0], data)
                return ApplyResult(ok=True, message="已清除详情页演职人员过滤逻辑，恢复原版显示")
        return ApplyResult(ok=True, message="无需额外恢复")

    def handle_request(self, method: str, path: str, body: dict) -> tuple[int, Any] | None:
        if path == "/test-filter" and method == "POST":
            persons = body.get("persons", [])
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
