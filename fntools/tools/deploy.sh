#!/usr/bin/env bash
# FnTools 一键构建 + 部署辅助脚本
#
# 做掉所有能自动化的环节：打包 → 校验 → 上传到 NAS → 给出安装/验证指引。
# 唯一无法自动化的是「应用中心点击安装」——飞牛的安装 API 需要登录态。
#
# 用法：
#   bash tools/deploy.sh              # 打包并上传
#   bash tools/deploy.sh --verify     # 额外验证 NAS 上的安装状态
#
# 环境变量：
#   FNTOOLS_SSH_HOST   SSH 别名（默认 fnos）
#   FNTOOLS_REMOTE_DIR NAS 上尚不存在的 /tmp 构建目录（默认自动创建）

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="${FNTOOLS_SSH_HOST:-fnos}"
REMOTE_DIR="${FNTOOLS_REMOTE_DIR:-}"
LOCAL_FPK="${ROOT}/../fntools.fpk"
VERIFY=0

for arg in "$@"; do
    case "$arg" in
        --verify) VERIFY=1 ;;
        *) echo "未知参数：$arg"; exit 2 ;;
    esac
done

# 每次使用新的临时目录，避免 --delete 清理已有文件，也避免旧源码混入安装包。
if [ -z "${REMOTE_DIR}" ]; then
    REMOTE_DIR="$(ssh "${HOST}" 'mktemp -d /tmp/fntools-build-XXXXXXXX')"
else
    case "${REMOTE_DIR}" in
        /tmp/*) ;;
        *) echo "构建目录必须位于 /tmp 下：${REMOTE_DIR}" >&2; exit 2 ;;
    esac
    case "${REMOTE_DIR}" in
        *..*|*[!a-zA-Z0-9_./-]*) echo "构建目录包含非法字符：${REMOTE_DIR}" >&2; exit 2 ;;
    esac
    if ! ssh "${HOST}" "test ! -e '${REMOTE_DIR}' && mkdir -p '${REMOTE_DIR}'"; then
        echo "构建目录已存在或无法创建：${REMOTE_DIR}" >&2
        exit 2
    fi
fi

# 构建目录只在本次部署内有效：无论成功失败都清理，避免在 NAS 的 /tmp 堆积。
cleanup_remote() { ssh "${HOST}" "rm -rf -- '${REMOTE_DIR}'" >/dev/null 2>&1 || true; }
trap cleanup_remote EXIT

GRN=$'\033[32m'; RED=$'\033[31m'; CYN=$'\033[36m'; BLD=$'\033[1m'; YLW=$'\033[33m'; RST=$'\033[0m'
step() { echo; echo "${CYN}── $1 ──${RST}"; }
ok()   { echo "  ${GRN}✓${RST} $1"; }
bad()  { echo "  ${RED}✗${RST} $1"; }
warn() { echo "  ${YLW}!${RST} $1"; }

VERSION="$(grep -E '^version' "${ROOT}/manifest" | head -1 | sed 's/.*=[[:space:]]*//')"
MAINTAINER="$(grep -E '^maintainer ' "${ROOT}/manifest" | head -1 | sed 's/.*=[[:space:]]*//')"

echo "${BLD}FnTools 部署${RST}"
echo "  版本 ${VERSION}    作者 ${MAINTAINER}"
echo "  远端 ${HOST}:${REMOTE_DIR}"

# ---- 1. 同步版本说明（CHANGELOG → 安装/升级向导）-----------------------------
step "同步版本说明到向导"
if out=$(python3 "${ROOT}/tools/sync_wizard_changelog.py" 2>&1); then
    ok "$(echo "$out" | tail -1)"
else
    bad "版本说明同步失败"
    echo "$out" | tail -10
    exit 1
fi
if out=$(python3 "${ROOT}/tools/sync_wizard_changelog.py" --check 2>&1); then
    ok "一致性校验通过"
else
    bad "向导与 CHANGELOG 不一致"
    echo "$out" | tail -10
    exit 1
fi

# ---- 2. 同步源码 ------------------------------------------------------------
step "同步源码到 NAS"
rsync -az \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' \
    -e ssh "${ROOT}/" "${HOST}:${REMOTE_DIR}/"
# CHANGELOG 在仓库根目录（fntools 的上一层），rsync 只同步了 fntools/ 的内容。
# 版本说明的同步与校验都要读它，缺了会让远程测试整批失败。
if [ -f "${ROOT}/../CHANGELOG.md" ]; then
    scp -q "${ROOT}/../CHANGELOG.md" "${HOST}:${REMOTE_DIR}/CHANGELOG.md"
fi
ok "已同步（含 CHANGELOG）"

# ---- 3. 跑测试 --------------------------------------------------------------
step "在 NAS 上运行测试"
run_test() {
    local name="$1" cmd="$2"
    local out
    if out=$(ssh "$HOST" "cd '${REMOTE_DIR}' && export PYTHONDONTWRITEBYTECODE=1 && ${cmd} 2>&1"); then
        local n
        n=$(echo "$out" | grep -oE '[0-9]+ 通过' | tail -1 | grep -oE '^[0-9]+' || echo "?")
        if [ "$n" = "?" ]; then
            n=$(echo "$out" | grep -oE 'Ran [0-9]+ test' | grep -oE '[0-9]+' || echo "?")
        fi
        ok "${name}：${n} 项通过"
    else
        bad "${name} 失败"
        echo "$out" | tail -20
        exit 1
    fi
}
run_test "内核自测"   "python3 tests/test_core.py"
run_test "链路自测"   "python3 tests/test_poster_sync.py"
run_test "生命周期"   "bash tests/test_lifecycle.sh"
run_test "补丁事务"   "python3 tests/test_patch_transaction.py"
run_test "回滚安全"   "python3 tests/test_recovery_safety.py"
run_test "审计恢复回归" "python3 tests/test_audit_recovery.py"
run_test "生命周期隔离" "python3 tests/test_lifecycle_isolation.py"
run_test "接口安全"   "python3 tests/test_server_security.py"
run_test "会话鉴权"   "python3 tests/test_server_auth_http.py"
run_test "同步重试"   "python3 tests/test_sync_retry.py"
run_test "海报匹配与停用" "python3 tests/test_poster_safety.py"
run_test "影视契约"   "python3 tests/test_media_contract.py"
run_test "TMDB 图片"  "python3 tests/test_tmdb_poster.py"
run_test "Fanart 图片" "python3 tests/test_fanart_poster.py"
run_test "原生海报"   "python3 tests/test_native_poster_route.py"
run_test "原生云端"   "python3 tests/test_fn_cloud.py"
run_test "旧注入恢复" "python3 tests/test_poster_search.py"
run_test "跨源与脱敏" "python3 tests/test_poster_cors.py"
run_test "无头像演员" "python3 tests/test_hide_no_avatar_actors.py"
run_test "音乐封面增强" "python3 tests/test_music_artist_enhancer.py"
run_test "元数据差异"   "python3 tests/test_music_metadata_drift.py"
run_test "歌词安全刷新" "python3 tests/test_music_lyrics_refresh.py"
run_test "歌词刷新集成" "python3 tests/test_music_lyrics_integration.py"
run_test "自动刷新元数据" "python3 tests/test_music_auto_refresh.py"
run_test "自动刷新认证与日志" "python3 tests/test_music_auto_refresh_auth.py"
run_test "音乐功能拆分" "python3 tests/test_music_features.py"
run_test "UI与静默认证" "python3 tests/test_ui_and_silent_auth.py"
run_test "启动兜底与缓存" "python3 tests/test_ui_boot_and_cache.py"
run_test "探测超时" "python3 tests/test_emby_probe_timeout.py"
run_test "向导与重启" "python3 tests/test_wizard_and_restart.py"
run_test "Docker 图标" "python3 tests/test_docker_icons.py"
run_test "应用图标" "python3 tests/test_app_icons.py"
run_test "Compose 图标" "python3 tests/test_compose_icons.py"
run_test "图标恢复与并发" "python3 tests/test_icon_recovery.py"
run_test "Compose 来源与鉴权" "python3 tests/test_compose_origin.py"
run_test "下载连接安全" "python3 tests/test_secure_download.py"
run_test "接口加固" "python3 tests/test_server_hardening.py"
run_test "媒体库封面同步" "python3 tests/test_library_cover_sync.py"

# ---- 4. 打包 ---------------------------------------------------------------
step "打包 .fpk"
ssh "$HOST" "cd '${REMOTE_DIR}' && fnpack build"
# 校验包内不含缓存文件
PYCACHE_COUNT=$(ssh "$HOST" "cd '${REMOTE_DIR}' && tar xzOf fntools.fpk app.tgz | tar tz | grep -c pycache || true")
if [ "${PYCACHE_COUNT}" != "0" ]; then
    bad "包内混入了 ${PYCACHE_COUNT} 个 __pycache__"
    exit 1
fi
ok "打包完成，包内容干净"

# ---- 5. 下载到本地 ---------------------------------------------------------
step "下载到本地"
scp -q "${HOST}:${REMOTE_DIR}/fntools.fpk" "${LOCAL_FPK}"
SIZE=$(wc -c < "${LOCAL_FPK}" | tr -d ' ')
ok "$(basename "${LOCAL_FPK}")  ${SIZE} 字节"

# ---- 6. 可选的安装状态验证 --------------------------------------------------
if [ "${VERIFY}" -eq 1 ]; then
    step "验证 NAS 上的安装状态"
    INSTALLED_VER=$(ssh "$HOST" "grep -E '^version' /var/apps/fntools/manifest 2>/dev/null | sed 's/.*=[[:space:]]*//'" || echo "")
    if [ -z "${INSTALLED_VER}" ]; then
        warn "应用未安装"
    elif [ "${INSTALLED_VER}" = "${VERSION}" ]; then
        ok "已安装版本 ${INSTALLED_VER}（与本包一致）"
    else
        warn "已安装 ${INSTALLED_VER}，本包是 ${VERSION} —— 需要安装升级"
    fi
    if curl -sf -m 5 "http://$(ssh "$HOST" 'hostname -I | awk "{print \$1}"'):18080/api/health" >/dev/null 2>&1; then
        ok "服务在运行"
    else
        warn "服务未响应"
    fi
fi

# ---- 7. 指引 ---------------------------------------------------------------
step "下一步"
cat <<EOF
  1. 打开飞牛【应用中心】→ 左下角「手动安装」
  2. 选择文件：${LOCAL_FPK}
  3. 安装/升级完成后运行自检：
        ssh ${HOST} 'fntools doctor'

  提示：飞牛的安装接口需要登录态，这一步无法脚本化。
        其余环节（打包/校验/上传/测试）本脚本已全部代劳。
EOF
echo
