#!/usr/bin/env bash
# 从内置 docker_icons.json 动态批量下载 HD-Icons 到自备图标目录
set -euo pipefail
OUT="${1:-./icons-local}"
INDEX="$(cd "$(dirname "$0")/../.." && pwd)/fntools/app/server/data/docker_icons.json"
mkdir -p "$OUT"
python3 - "$INDEX" "$OUT" <<'PY'
import json, sys, urllib.request
from pathlib import Path
idx = json.loads(Path(sys.argv[1]).read_text("utf-8"))
cfg = idx["sources"]["hd"]
base = f"https://cdn.jsdelivr.net/gh/{cfg['repo']}@{cfg['ref']}/{cfg['dir']}"
out = Path(sys.argv[2])
for name in idx.get("hd", []):
    dst = out / f"{name}.png"
    if not dst.exists():
        try:
            urllib.request.urlretrieve(f"{base}/{name}.png", dst)
        except Exception:
            pass
PY
