"""图标库预编译检索索引（O(1) 精确 + O(log N) 前缀 + 2/4-gram 倒排）。"""

from __future__ import annotations

import bisect
import re
from collections import defaultdict
from typing import Any

_NORM = re.compile(r"[^a-z0-9]+")
_HD_SUFFIX = re.compile(r"-\d+$")


def build_compiled_source(src: str, names: list[str], aliases: dict[str, Any]) -> dict[str, Any]:
    rows: list[tuple[str, str, str, str, str, str, bool, str]] = []
    norm_map: dict[str, str] = {}
    norm_order: dict[str, int] = {}
    base_map: dict[str, list[int]] = defaultdict(list)
    gram2_text: dict[str, list[int]] = defaultdict(list)
    first4_norm: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    gram4_norm: dict[str, list[int]] = defaultdict(list)
    first4_base: dict[str, list[int]] = defaultdict(list)
    gram4_base: dict[str, list[int]] = defaultdict(list)

    for idx, name in enumerate(names):
        base = _HD_SUFFIX.sub("", name)
        alias = aliases.get(name) if isinstance(aliases.get(name), str) else ""
        if not alias and base != name:
            bv = aliases.get(base)
            if isinstance(bv, str):
                alias = bv
        has_alias = bool(alias)
        if not alias:
            label = name
        elif base != name and name not in aliases:
            label = f"{alias} #{name[len(base) + 1:]}"
        else:
            label = alias
        nn = _NORM.sub("", name.lower())
        nl = _NORM.sub("", label.lower())
        ll = label.lower()
        bn = _NORM.sub("", base.lower())
        rows.append((src, name, label, nn, nl, ll, has_alias, bn))
        if nn not in norm_map:
            norm_map[nn] = name
            norm_order[nn] = idx
            if len(nn) >= 4:
                first4_norm[nn[:4]].append((idx, nn, name))
                seen4: set[str] = set()
                for i in range(len(nn) - 3):
                    g = nn[i:i + 4]
                    if g not in seen4:
                        seen4.add(g)
                        gram4_norm[g].append(idx)
        if bn:
            base_map[bn].append(idx)
            if len(bn) >= 4:
                first4_base[bn[:4]].append(idx)
                seen4b: set[str] = set()
                for i in range(len(bn) - 3):
                    g = bn[i:i + 4]
                    if g not in seen4b:
                        seen4b.add(g)
                        gram4_base[g].append(idx)
        seen2: set[str] = set()
        for s in (nn, nl, ll):
            for i in range(len(s) - 1):
                g = s[i:i + 2]
                if g not in seen2:
                    seen2.add(g)
                    gram2_text[g].append(idx)

    return {
        "rows": rows,
        "norm_map": norm_map,
        "norm_order": norm_order,
        "norm_keys_ge3": sorted(k for k in norm_map if len(k) >= 3),
        "first4_norm": first4_norm,
        "gram4_norm": gram4_norm,
        "base_map": base_map,
        "base_keys_ge3": sorted(k for k in base_map if len(k) >= 3),
        "first4_base": first4_base,
        "gram4_base": gram4_base,
        "gram2_text": gram2_text,
    }


def _min_gram2(gram2: dict[str, list[int]], text: str) -> list[int] | None:
    if len(text) < 2:
        return None
    best: list[int] | None = None
    for i in range(len(text) - 1):
        lst = gram2.get(text[i:i + 2])
        if not lst:
            return []
        if best is None or len(lst) < len(best):
            best = lst
    return best


def query_compiled_rows(comp: dict[str, Any], q_low: str, q_norm: str) -> list[tuple[str, str, str, bool]]:
    rows = comp["rows"]
    if not q_low:
        return [(r[0], r[1], r[2], r[6]) for r in rows]
    gram2 = comp["gram2_text"]
    b_norm = _min_gram2(gram2, q_norm)
    b_low = _min_gram2(gram2, q_low)
    if b_norm is not None and b_low is not None:
        cand_ids: list[int] | None = b_norm if b_norm is b_low else sorted(set(b_norm) | set(b_low))
    else:
        cand_ids = b_norm if b_norm is not None else b_low
    if cand_ids is None:
        return [
            (r[0], r[1], r[2], r[6]) for r in rows
            if (q_norm and (q_norm in r[3] or q_norm in r[4])) or q_low in r[5]
        ]
    out: list[tuple[str, str, str, bool]] = []
    for idx in cand_ids:
        r = rows[idx]
        if (q_norm and (q_norm in r[3] or q_norm in r[4])) or q_low in r[5]:
            out.append((r[0], r[1], r[2], r[6]))
    return out


def match_compiled(comp: dict[str, Any], cands: list[str], source: str) -> tuple[str, str] | None:
    norm_map = comp["norm_map"]
    for c in cands:
        hit = norm_map.get(c)
        if hit is not None:
            return source, hit
    norm_order = comp["norm_order"]
    keys_ge3 = comp["norm_keys_ge3"]
    best_prefix: tuple[int, int, str] | None = None
    for c in cands:
        clen = len(c)
        for L in range(3, clen + 1):
            pref = c[:L]
            raw = norm_map.get(pref)
            if raw is not None:
                ck = (L, -norm_order[pref], raw)
                if best_prefix is None or ck[0] > best_prefix[0] or (ck[0] == best_prefix[0] and ck[1] > best_prefix[1]):
                    best_prefix = ck
        pos = bisect.bisect_left(keys_ge3, c)
        best_ord: int | None = None
        best_raw = ""
        while pos < len(keys_ge3) and keys_ge3[pos].startswith(c):
            k = keys_ge3[pos]
            o = norm_order[k]
            if best_ord is None or o < best_ord:
                best_ord, best_raw = o, norm_map[k]
            pos += 1
        if best_ord is not None:
            if best_prefix is None or clen > best_prefix[0] or (clen == best_prefix[0] and -best_ord > best_prefix[1]):
                best_prefix = (clen, -best_ord, best_raw)
    if best_prefix is not None:
        return source, best_prefix[2]
    rows = comp["rows"]
    first4 = comp["first4_norm"]
    gram4 = comp["gram4_norm"]
    for c in cands:
        hit_idx: int | None = None
        hit_raw = ""
        if len(c) >= 4:
            for i in range(len(c) - 3):
                for idx, nn, raw in first4.get(c[i:i + 4], ()):
                    if nn in c and (hit_idx is None or idx < hit_idx):
                        hit_idx, hit_raw = idx, raw
            post = gram4.get(c[:4])
            if post and len(c) > 4:
                post2 = gram4.get(c[-4:])
                post = None if not post2 else (post2 if len(post2) < len(post) else post)
            if post:
                for idx in post:
                    if hit_idx is not None and idx >= hit_idx:
                        break
                    if c in rows[idx][3]:
                        hit_idx, hit_raw = idx, rows[idx][1]
                        break
        else:
            for idx, r in enumerate(rows):
                if len(r[3]) >= 4 and c in r[3]:
                    hit_idx, hit_raw = idx, r[1]
                    break
        if hit_idx is not None:
            return source, hit_raw
    return None


def recommend_candidates(
    comp: dict[str, Any],
    all_norms: list[tuple[str, int]],
    chinese: list[str],
) -> list[tuple[str, str, str, str]]:
    rows = comp["rows"]
    base_map = comp["base_map"]
    bkeys = comp["base_keys_ge3"]
    first4_b = comp["first4_base"]
    gram4_b = comp["gram4_base"]
    gram2 = comp["gram2_text"]
    cand_indices: set[int] = set()
    for h, _ in all_norms:
        if h in base_map:
            cand_indices.update(base_map[h])
        if len(h) >= 3:
            for L in range(3, len(h) + 1):
                lst = base_map.get(h[:L])
                if lst:
                    cand_indices.update(lst)
            pos = bisect.bisect_left(bkeys, h)
            while pos < len(bkeys) and bkeys[pos].startswith(h):
                cand_indices.update(base_map[bkeys[pos]])
                pos += 1
        if len(h) >= 4:
            for i in range(len(h) - 3):
                lst = first4_b.get(h[i:i + 4])
                if lst:
                    cand_indices.update(lst)
            p1 = gram4_b.get(h[:4])
            if p1:
                p2 = gram4_b.get(h[-4:]) if len(h) > 4 else p1
                if p2:
                    cand_indices.update(p1 if len(p1) <= len(p2) else p2)
    for ch_q in chinese:
        bl = _min_gram2(gram2, ch_q)
        if bl:
            cand_indices.update(bl)
    return [(rows[i][1], rows[i][7], rows[i][2], rows[i][5]) for i in cand_indices]
