"""飞牛音乐环境体检与目录布局探测。"""
from __future__ import annotations

from contextlib import closing
import os
import platform
import stat
from pathlib import Path
from typing import Any

from patches._music.common import connect_ro


def scan_media_layout() -> dict[str, list[str]]:
    """只读一层，列出可能承载音乐数据的目录结构。"""
    layout: dict[str, list[str]] = {}
    for root in ("/vol1", "/vol2", "/volume1",
                 "/usr/local/apps", "/var/apps", "/home",
                 "/usr/local/apps/@appdata", "/usr/local/apps/@appcenter"):
        try:
            if not os.path.isdir(root):
                continue
            entries = []
            for name in sorted(os.listdir(root)):
                low = name.lower()
                if "music" in low or "trim" in low or low.startswith("@app"):
                    entries.append(name)
            layout[root] = entries[:25]
        except PermissionError:
            layout[root] = ["（权限不足，无法列出）"]
        except OSError:
            continue
    return layout


def probe_path(path: str) -> tuple[bool, str]:
    """探测路径可用性，区分「不存在」与「存在但没权限」。"""
    try:
        st = os.stat(path)
        return (stat.S_ISREG(st.st_mode), "" if stat.S_ISREG(st.st_mode) else "不是普通文件")
    except PermissionError:
        return False, "权限不足"
    except FileNotFoundError:
        return False, "不存在"
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def diagnose(service: Any, ctx: Any = None, *, html_marker_start: str) -> dict:
    """环境体检：检查路径、权限、数据库结构、封面库与前端资源。"""
    report: dict[str, Any] = {"checks": [], "conclusion": "", "fingerprint": {}}

    def add(name: str, ok: bool | None, detail: str, hint: str = "", level: str = "error") -> None:
        row: dict[str, Any] = {"name": name, "ok": ok, "detail": detail}
        if hint:
            row["hint"] = hint
        if ok is False:
            row["level"] = level
        report["checks"].append(row)

    report["fingerprint"] = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "is_root": os.geteuid() == 0 if hasattr(os, "geteuid") else None,
        "cwd": os.getcwd(),
    }
    for candidate in ("/etc/os-release", "/etc/fnos-release", "/proc/version"):
        try:
            p = Path(candidate)
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="ignore")[:300]
                report["fingerprint"][p.name] = text.strip().splitlines()[0][:120]
                break
        except Exception:
            continue

    if hasattr(os, "geteuid"):
        is_root = os.geteuid() == 0
        add("以 root 运行", is_root,
            "当前 uid=%d" % os.geteuid(),
            "补丁需要写系统数据库与封面库，必须以 root 运行（manifest 已声明 run-as root）")

    db_path = service._find_music_db(ctx)
    report["fingerprint"]["db_path"] = str(db_path) if db_path else None
    if db_path:
        add("找到 music.db", True, str(db_path))
    else:
        probe_lines = []
        blocked = []
        for cand in service.DB_CANDIDATES:
            _usable, why = probe_path(cand)
            probe_lines.append(f"{cand} → {why or '可用'}")
            if why == "权限不足":
                blocked.append(cand)
        add("找到 music.db", False,
            "；".join(probe_lines),
            ("这些路径因权限不足无法访问：非 root 运行时看不到音乐数据库，"
             "请以 root 运行或通过应用中心启动（manifest 已声明 run-as root）"
             if blocked else
             "若虚拟飞牛把音乐数据装在别处，请把实际路径告知以便加入候选"))

    layout = scan_media_layout()
    report["fingerprint"]["layout"] = layout
    if layout:
        add("目录结构（定位实际路径用）", None,
            "；".join(f"{root} → {', '.join(entries)}" if entries else f"{root} → （无可读子目录）"
                      for root, entries in layout.items()))

    if db_path:
        add("music.db 可读", os.access(str(db_path), os.R_OK), str(db_path))
        try:
            with closing(connect_ro(db_path, timeout=5.0)) as conn:
                tables = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                need = {"artist", "album", "track", "track_artist"}
                missing = sorted(need - tables)
                add("数据库表结构完整", not missing,
                    f"缺失：{missing}" if missing else f"含 {len(tables)} 张表，关键表齐备",
                    "虚拟飞牛若版本不同，表名可能变化；请提供上面列出的实际表名")

                report["fingerprint"]["all_tables"] = sorted(tables)
                report["fingerprint"]["table_columns"] = {}
                for tname in sorted(tables):
                    if any(k in tname.lower() for k in
                           ("lyric", "track", "album", "artist", "audio", "tag", "meta")):
                        try:
                            quoted = tname.replace('"', '""')
                            cols = sorted(r[1] for r in conn.execute(f'PRAGMA table_info("{quoted}")'))
                            report["fingerprint"]["table_columns"][tname] = cols
                        except Exception:
                            continue
                add("已列出全部表与关键字段", None,
                    f"表：{', '.join(sorted(tables))}",
                    "其中歌词相关表见 fingerprint.table_columns")
                for table, col in (("artist", "cover_guid"), ("artist", "name")):
                    if table in tables:
                        quoted = table.replace('"', '""')
                        cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{quoted}")')}
                        report["fingerprint"][f"{table}.columns"] = sorted(cols)
                        add(f"{table}.{col} 字段存在", col in cols,
                            f"{table} 字段：{sorted(cols)}",
                            "字段缺失说明数据库版本不匹配，需要适配")
        except Exception as exc:
            add("数据库可查询", False, f"{type(exc).__name__}: {exc}")
    else:
        add("数据库可查询", None, "跳过（未找到数据库）")

    cover_root = service._find_cover_root(ctx)
    report["fingerprint"]["cover_root"] = str(cover_root) if cover_root else None
    add("找到官方封面库", bool(cover_root),
        str(cover_root) if cover_root else "所有候选路径都不存在",
        "已尝试 /vol*/@appmeta/trim.music/cover/artist、"
        "/volume*/@appmeta/... 、/usr/local/apps/@appdata/... —— "
        "虚拟飞牛的多存储卷命名可能不同")
    if cover_root:
        add("封面库可写", os.access(str(cover_root), os.W_OK), str(cover_root),
            "无法写入时「应用封面」会失败")
        try:
            layers = [d.name for d in cover_root.iterdir() if d.is_dir()]
            report["fingerprint"]["cover_layers"] = len(layers)
            add("封面库有内容", len(layers) > 0, f"{len(layers)} 个子目录", level="warning")
        except Exception as exc:
            add("封面库可列举", False, f"{type(exc).__name__}: {exc}")

    web_html = service._find_web_html(ctx)
    report["fingerprint"]["web_html"] = str(web_html) if web_html else None
    add("找到音乐前端 index.html", bool(web_html),
        str(web_html) if web_html else "所有候选路径都不存在",
        "找不到就无法注入按钮；虚拟飞牛的音乐应用安装位置可能不同")
    if web_html:
        add("音乐前端可写", os.access(str(web_html), os.W_OK), str(web_html),
            "无法写入时补丁无法注入【歌手管理】按钮")
        try:
            text = web_html.read_text(encoding="utf-8")
            injected = html_marker_start in text
            add("补丁已注入前端", injected,
                "已注入" if injected else "未注入（补丁可能处于停用状态）",
                level="warning")
        except Exception as exc:
            add("前端可读取", False, f"{type(exc).__name__}: {exc}")

    try:
        if db_path:
            with closing(connect_ro(db_path, timeout=5.0)) as conn:
                row = conn.execute("SELECT af.path FROM audio_file af LIMIT 1").fetchone()
                if row and row[0]:
                    sample = Path(row[0])
                    report["fingerprint"]["sample_audio"] = str(sample)
                    add("音频文件可访问", sample.exists(), str(sample),
                        "媒体目录未挂载或路径变化时，导入本地封面会全部跳过")
                else:
                    add("媒体库有音频记录", False, "audio_file 表为空",
                        "虚拟飞牛若未挂载媒体库，本地封面导入无从进行", level="warning")
    except Exception as exc:
        add("媒体库探测", False, f"{type(exc).__name__}: {exc}")

    if cover_root:
        try:
            probe = cover_root / ".fntools-write-probe"
            probe.write_bytes(b"probe")
            probe.unlink()
            add("封面库实际可写", True, "已成功写入并删除探针文件")
        except Exception as exc:
            add("封面库实际可写", False, f"{type(exc).__name__}: {exc}",
                "只读挂载或权限不足；这是「用不了」的最常见原因")

    failures = [c for c in report["checks"] if c.get("ok") is False]
    blockers = [c for c in failures if c.get("level") != "warning"]
    if not failures:
        report["conclusion"] = "环境自检通过：路径、权限、数据库结构均正常。"
    elif not blockers:
        report["conclusion"] = "环境基本可用，但存在告警项：" + "；".join(c["name"] for c in failures)
    else:
        report["conclusion"] = "环境存在阻断项：" + "；".join(
            c["name"] for c in blockers) + "。请把本报告完整提供以便修复。"
    report["ok"] = not blockers
    return report
