#!/usr/bin/env python3
"""弹幕 → ASS 的最小原型（仅用于调研，不进仓库）。

输入：弹弹play comment 响应（{"comments":[{"p":"秒,模式,颜色,[来源]","m":"文本"}]}）
输出：ASS，滚动弹幕用 \\move 从右向左，顶部 / 底部弹幕居中停留。
"""
import json
import sys

W, H = 1920, 1080
FONT = "Noto Sans CJK SC"
SIZE = 44
LANE_H = SIZE + 8
SCROLL_SECONDS = 9.0          # 弹幕穿过屏幕宽度的时间
FIXED_SECONDS = 4.0
SCROLL_AREA = 0.62            # 滚动弹幕最多占画面高度的比例
GAP = 40                      # 同一行前后两条弹幕的最小间距（像素）
MAX_PER_SECOND = 8            # 密度上限：每秒最多发射条数，超出丢弃


def text_width(s: str) -> float:
    return sum(SIZE * (1.0 if ord(c) > 0x2E80 else 0.56) for c in s)


def ts(t: float) -> str:
    t = max(t, 0)
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def esc(s: str) -> str:
    return (s.replace("\\", "＼").replace("{", "｛").replace("}", "｝")
             .replace("\r", " ").replace("\n", " ").strip())


def color_tag(rgb: int) -> str:
    if rgb == 0xFFFFFF:
        return ""
    r, g, b = (rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255
    return f"\\c&H{b:02X}{g:02X}{r:02X}&"


def convert(payload: dict, start: float = 0, end: float = 1e9):
    items = []
    for c in payload.get("comments", []):
        p = str(c.get("p", "")).split(",")
        try:
            t = float(p[0]); mode = int(p[1]); rgb = int(p[2])
        except (ValueError, IndexError):
            continue
        text = esc(str(c.get("m", "")))
        if text and start <= t < end:
            items.append((t, mode, rgb, text))
    items.sort(key=lambda x: x[0])

    speed = W / SCROLL_SECONDS
    lanes = int(H * SCROLL_AREA // LANE_H)
    lane_free = [-1e9] * lanes                    # 滚动：该行下一条可以出发的最早时间
    top_free = [-1e9] * lanes
    bot_free = [-1e9] * lanes
    per_second: dict[int, int] = {}
    events, dropped = [], 0

    for t, mode, rgb, text in items:
        sec = int(t)
        if per_second.get(sec, 0) >= MAX_PER_SECOND:
            dropped += 1
            continue
        w = text_width(text)
        tag = color_tag(rgb)
        if mode in (4, 5):
            pool = bot_free if mode == 4 else top_free
            lane = next((i for i, f in enumerate(pool) if f <= t), None)
            if lane is None:
                dropped += 1
                continue
            pool[lane] = t + FIXED_SECONDS
            y = (H - 60 - lane * LANE_H) if mode == 4 else (10 + lane * LANE_H)
            an = 2 if mode == 4 else 8
            events.append((t, t + FIXED_SECONDS,
                           f"{{\\an{an}\\pos({W // 2},{y}){tag}}}{text}"))
        else:
            lane = next((i for i, f in enumerate(lane_free) if f <= t), None)
            if lane is None:
                dropped += 1
                continue
            lane_free[lane] = t + (w + GAP) / speed          # 尾部离开右边缘后下一条才能进
            dur = (W + w) / speed
            y = 10 + lane * LANE_H
            events.append((t, t + dur,
                           f"{{\\an7\\move({W},{y},{-w:.0f},{y}){tag}}}{text}"))
        per_second[sec] = per_second.get(sec, 0) + 1

    header = (
        "[Script Info]\nScriptType: v4.00+\nWrapStyle: 2\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {W}\nPlayResY: {H}\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
        "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Danmaku,{FONT},{SIZE},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,2,0,7,0,0,0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    body = "".join(f"Dialogue: 0,{ts(a)},{ts(b)},Danmaku,,0,0,0,,{txt}\n" for a, b, txt in events)
    return header + body, len(items), len(events), dropped


if __name__ == "__main__":
    src, out = sys.argv[1], sys.argv[2]
    lo = float(sys.argv[3]) if len(sys.argv) > 3 else 0
    hi = float(sys.argv[4]) if len(sys.argv) > 4 else 1e9
    ass, total, kept, dropped = convert(json.load(open(src, encoding="utf-8")), lo, hi)
    open(out, "w", encoding="utf-8").write(ass)
    print(f"输入 {total} 条，保留 {kept} 条，因密度/轨道丢弃 {dropped} 条，文件 {len(ass) // 1024} KB")
