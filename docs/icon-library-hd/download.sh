#!/bin/bash
# 下载 HD-Icons 图标库到 FnTools 的本地图标目录（放进去即可被直接使用，无需改名）
# 用法：bash download.sh [目标目录]
set -u
DIR="${1:-/usr/local/apps/@appdata/fntools/icons-local}"
mkdir -p "$DIR" && cd "$DIR" || exit 1
URLS="$(cd "$(dirname "$0")" && pwd)/urls.txt"
echo "下载到 $DIR"
xargs -P 8 -n 1 curl -sfL -O --retry 2 --connect-timeout 8 < "$URLS" || true
echo "完成：$(ls -1 *.png 2>/dev/null | wc -l) 个 PNG"
