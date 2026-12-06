#!/usr/bin/env bash
# FnTools 一键构建 + 部署辅助脚本
#
# 自动化流程：同步向导日志 → 上传源码 → NAS 全量测试 → 打包并校验干净 → 下载 .fpk
# 可选 `--install` 自动通过 NAS 官方 `appcenter-cli install-local` 原地安装/升级并核验健康。
#
# 用法：
#   bash tools/deploy.sh              # 打包并下载到本地
#   bash tools/deploy.sh --verify     # 额外验证 NAS 上的安装版本与运行状态
#   bash tools/deploy.sh --install    # 打包后自动在 NAS 上通过 appcenter-cli 原地安装/升级并验证
#   bash tools/deploy.sh --release    # 打包后通过 gh release 上传 fntools.fpk 到 GitHub Releases（可与 --install 组合）
#
# 环境变量：
#   FNTOOLS_SSH_HOST   SSH 别名（默认 fnos）
#   FNTOOLS_REMOTE_DIR NAS 上尚不存在的 /tmp 构建目录（默认自动创建）

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="${FNTOOLS_SSH_HOST:-fnos}"
REMOTE_DIR="${FNTOOLS_REMOTE_DIR:-}"
STAGE_DIR=""
LOCAL_FPK="${ROOT}/../fntools.fpk"
VERIFY=0
INSTALL=0
RELEASE=0

for arg in "$@"; do
    case "$arg" in
        --verify) VERIFY=1 ;;
        --install) INSTALL=1; VERIFY=1 ;;
        --release) RELEASE=1 ;;
        *) echo "未知参数：$arg（支持 --verify / --install / --release）"; exit 2 ;;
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
        /tmp/*/*|*..*|*[!a-zA-Z0-9_./-]*) echo "构建目录必须是 /tmp 下的直接安全子目录：${REMOTE_DIR}" >&2; exit 2 ;;
    esac
    if ! ssh "${HOST}" "test ! -L /tmp && mkdir -m 700 '${REMOTE_DIR}'"; then
        echo "构建目录已存在或无法原子创建：${REMOTE_DIR}" >&2
        exit 2
    fi
fi

# 构建与安装临时目录只在本次部署内有效：无论成功失败都清理，避免在 NAS 的 /tmp 堆积。
cleanup_remote() {
    [ -n "${REMOTE_DIR}" ] && ssh "${HOST}" "rm -rf -- '${REMOTE_DIR}'" >/dev/null 2>&1 || true
    [ -n "${STAGE_DIR}" ] && ssh "${HOST}" "rm -rf -- '${STAGE_DIR}'" >/dev/null 2>&1 || true
}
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
    # 为每个远端测试套件注入独立临时 TRIM_PKGVAR，防止回落创建或污染 /vol1/@appdata/fntools
    if out=$(ssh "$HOST" "tdir=\$(mktemp -d /tmp/fntools-test-XXXXXXXX); trap 'rm -rf -- \"\$tdir\"' EXIT; cd '${REMOTE_DIR}' && export PYTHONDONTWRITEBYTECODE=1 TRIM_PKGVAR=\"\$tdir\" && ${cmd} 2>&1"); then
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
run_test "容器图标探测" "python3 tests/test_container_icon_probe.py"
run_test "应用图标" "python3 tests/test_app_icons.py"
run_test "Compose 图标" "python3 tests/test_compose_icons.py"
run_test "图标恢复与并发" "python3 tests/test_icon_recovery.py"
run_test "Compose 来源与鉴权" "python3 tests/test_compose_origin.py"
run_test "下载连接安全" "python3 tests/test_secure_download.py"
run_test "接口加固" "python3 tests/test_server_hardening.py"
run_test "媒体库封面同步" "python3 tests/test_library_cover_sync.py"
run_test "回滚预演" "python3 tests/test_backup_preview.py"
run_test "海报异常清单" "python3 tests/test_poster_exceptions.py"
run_test "服务端核心审计" "python3 tests/test_audit_server_core.py"
run_test "服务端 HTTP 审计" "python3 tests/test_audit_server_http.py"
run_test "图标加固审计" "python3 tests/test_audit_icons_hardening.py"
run_test "媒体客户端审计" "python3 tests/test_audit_media_clients.py"
run_test "海报同步审计" "python3 tests/test_audit_media_poster_sync.py"
run_test "音乐自动刷新审计" "python3 tests/test_audit_music_auto_refresh.py"
run_test "音乐增强审计" "python3 tests/test_audit_music_enhancer.py"
run_test "音乐前端审计" "python3 tests/test_audit_music_frontend.py"
run_test "只读挂载模块" "python3 tests/test_bind_mount.py"
run_test "P0/P1 后端回归" "python3 tests/test_p0_p1_backend.py"
run_test "P0/P1 图标回归" "python3 tests/test_p0_p1_icons.py"
run_test "P0/P1 媒体回归" "python3 tests/test_p0_p1_media.py"
run_test "P0/P1 前端回归" "python3 tests/test_p0_p1_ui.py"
run_test "v0.9.5 审计专项回归" "python3 tests/test_audit_v095_fixes.py"
run_test "v0.9.6 二审专项回归" "python3 tests/test_audit_v096_fixes.py"
run_test "形式化不变量验证" "python3 tests/test_invariants_formal.py"
run_test "历史缺陷属性测试" "python3 tests/test_bug_properties.py"
run_test "架构防回归守卫" "python3 tests/test_architecture_guards.py"
if ssh "$HOST" "command -v node >/dev/null 2>&1"; then
    for cjs in tests/docker_web_patch_check.cjs; do
        if out=$(ssh "$HOST" "cd '${REMOTE_DIR}' && node '${cjs}' 2>&1"); then
            ok "Node 校验 ${cjs##*/}"
        else
            bad "Node 校验 ${cjs##*/} 失败"
            echo "$out" | tail -20
            exit 1
        fi
    done
else
    warn "NAS 未安装 node，跳过 .cjs 前端脚本校验"
fi

# ---- 4. 打包 ---------------------------------------------------------------
step "打包 .fpk"
if ssh "$HOST" 'out="$(fnpack cert status 2>&1)" && ! printf "%s" "$out" | grep -Eqi "not configured|missing"'; then
    ssh "$HOST" "cd '${REMOTE_DIR}' && fnpack build"
elif ssh "$HOST" 'fnpack build --help 2>&1 | grep -q -- "--nosign"'; then
    warn "NAS 未配置开发者证书，使用 fnpack build --nosign 构建未签名包"
    ssh "$HOST" "cd '${REMOTE_DIR}' && fnpack build --nosign"
else
    ssh "$HOST" "cd '${REMOTE_DIR}' && fnpack build"
fi
# 校验包内不含缓存、测试、开发工具与本机凭据：
# 同时检查 fpk 外层清单与 app.tgz 内层清单，任何一处混入都拒绝发布。
FORBIDDEN_RE='(^|/)(__pycache__|tests|tools|\.pytest_cache|\.git|\.claude)(/|$)|(^|/)admin_token$|(^|/)(config|state)\.json$|\.pyc$|\.DS_Store$'
PKG_LIST=$(ssh "$HOST" "cd '${REMOTE_DIR}' && tar tzf fntools.fpk && echo '--- app.tgz ---' && tar xzOf fntools.fpk app.tgz | tar tz") || {
    bad "无法读取安装包清单"
    exit 1
}
if ! printf '%s\n' "${PKG_LIST}" | grep -q '^--- app.tgz ---$'; then
    bad "安装包中缺少 app.tgz"
    exit 1
fi
BAD_ENTRIES=$(printf '%s\n' "${PKG_LIST}" | sed 's#^\./##' | grep -E "${FORBIDDEN_RE}" || true)
if [ -n "${BAD_ENTRIES}" ]; then
    bad "包内混入了不应发布的文件："
    printf '%s\n' "${BAD_ENTRIES}" | head -20 | sed 's/^/      /'
    exit 1
fi
ok "打包完成，包内容干净（无缓存 / 测试 / 工具 / 令牌）"

# ---- 5. 下载到本地 ---------------------------------------------------------
step "下载到本地"
scp -q "${HOST}:${REMOTE_DIR}/fntools.fpk" "${LOCAL_FPK}"
SIZE=$(wc -c < "${LOCAL_FPK}" | tr -d ' ')
ok "$(basename "${LOCAL_FPK}")  ${SIZE} 字节"

# ---- 6. 可选的自动安装/升级（appcenter-cli install-local）-------------------
if [ "${INSTALL}" -eq 1 ]; then
    step "通过 appcenter-cli 在 NAS 上自动安装/升级"
    if ! ssh "${HOST}" "command -v appcenter-cli >/dev/null 2>&1"; then
        bad "NAS 未找到 appcenter-cli，无法自动安装（请改用应用中心手动安装 ${LOCAL_FPK}）"
        exit 1
    fi
    # 直接从刚通过干净校验的 fntools.fpk 解出纯净应用目录，确保与安装包逐字节一致
    STAGE_DIR="$(ssh "${HOST}" 'mktemp -d /tmp/fntools-install-XXXXXXXX')"
    ssh "${HOST}" "tar xzf '${REMOTE_DIR}/fntools.fpk' -C '${STAGE_DIR}' && mkdir -p '${STAGE_DIR}/app' && tar xzf '${STAGE_DIR}/app.tgz' -C '${STAGE_DIR}/app' && rm -f '${STAGE_DIR}/app.tgz'"
    ssh "${HOST}" "cd '${STAGE_DIR}' && appcenter-cli install-local -d '${STAGE_DIR}' -a yes"
    ok "appcenter-cli install-local 执行完成"
fi

# ---- 7. 可选的安装状态验证 --------------------------------------------------
if [ "${VERIFY}" -eq 1 ]; then
    step "验证 NAS 上的安装状态"
    if [ "${INSTALL}" -eq 1 ]; then
        # 等待新进程拉起并上报目标版本
        for _ in $(seq 1 20); do
            HEALTH_JSON="$(ssh "${HOST}" "curl -sf -m 3 http://127.0.0.1:18080/api/health 2>/dev/null" || true)"
            if printf '%s' "${HEALTH_JSON}" | grep -q "\"version\"[[:space:]]*:[[:space:]]*\"${VERSION}\""; then
                break
            fi
            sleep 1
        done
    else
        HEALTH_JSON="$(ssh "${HOST}" "curl -sf -m 5 http://127.0.0.1:18080/api/health 2>/dev/null" || true)"
    fi
    INSTALLED_VER="$(ssh "${HOST}" "grep -E '^version' /var/apps/fntools/manifest 2>/dev/null | sed 's/.*=[[:space:]]*//'" || echo "")"
    if [ -z "${INSTALLED_VER}" ]; then
        warn "应用未安装"
    elif [ "${INSTALLED_VER}" = "${VERSION}" ]; then
        ok "已安装版本 ${INSTALLED_VER}（与本包一致）"
    else
        warn "已安装 ${INSTALLED_VER}，本包是 ${VERSION} —— 需要安装升级"
        [ "${INSTALL}" -eq 1 ] && exit 1
    fi
    if [ -n "${HEALTH_JSON}" ]; then
        RUNNING_VER="$(printf '%s' "${HEALTH_JSON}" | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
        if [ "${RUNNING_VER}" = "${VERSION}" ]; then
            ok "服务运行正常（运行版本 ${RUNNING_VER}）"
        else
            warn "服务已响应但运行版本为 ${RUNNING_VER:-未知}（期望 ${VERSION}）"
            [ "${INSTALL}" -eq 1 ] && exit 1
        fi
    else
        warn "服务未响应 /api/health"
        [ "${INSTALL}" -eq 1 ] && exit 1
    fi
fi

# ---- 7.5 可选的发布到 GitHub Releases ---------------------------------------
if [ "${RELEASE}" -eq 1 ]; then
    step "发布 fntools.fpk 到 GitHub Releases"
    if ! command -v gh >/dev/null 2>&1; then
        bad "未安装 GitHub CLI (gh)，无法自动发布 Release"
        exit 1
    fi
    TAG="v${VERSION}"
    NOTES_FILE="$(mktemp /tmp/fntools-release-notes-XXXXXXXX.md)"
    python3 - "${ROOT}/../CHANGELOG.md" "${VERSION}" "${NOTES_FILE}" <<'PY'
import re, sys
changelog_path, ver, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
text = open(changelog_path, encoding="utf-8").read()
pat = re.compile(rf"^## \[{re.escape(ver)}\][^\n]*\n(.*?)(?=^## \[|\Z)", re.M | re.S)
m = pat.search(text)
body = m.group(1).strip() if m else f"FnTools {ver} 发布安装包。"
with open(out_path, "w", encoding="utf-8") as f:
    f.write(body + "\n")
PY
    if gh release view "${TAG}" >/dev/null 2>&1; then
        gh release upload "${TAG}" "${LOCAL_FPK}" --clobber
        gh release edit "${TAG}" --title "FnTools ${TAG}" --notes-file "${NOTES_FILE}" >/dev/null
        ok "已更新现有 Release ${TAG} 并覆盖上传 fntools.fpk"
    else
        gh release create "${TAG}" "${LOCAL_FPK}" --title "FnTools ${TAG}" --notes-file "${NOTES_FILE}"
        ok "已创建 Release ${TAG} 并上传 fntools.fpk"
    fi
    rm -f "${NOTES_FILE}"
fi

# ---- 8. 指引 ---------------------------------------------------------------
step "下一步"
if [ "${INSTALL}" -eq 1 ]; then
    cat <<EOF
  已完成 v${VERSION} 自动安装与健康校验，如需进一步核查补丁状态可执行：
        ssh ${HOST} 'python3 /usr/local/apps/@appcenter/fntools/server/bin/fntools doctor'
EOF
else
    cat <<EOF
  方式 A（推荐，自动升级安装）：
        bash tools/deploy.sh --install

  方式 B（飞牛网页手动安装）：
    1. 打开飞牛【应用中心】→ 左下角「手动安装」
    2. 选择文件：${LOCAL_FPK}
    3. 安装/升级完成后运行自检：
          ssh ${HOST} 'python3 /usr/local/apps/@appcenter/fntools/server/bin/fntools doctor'
EOF
fi
if [ "${RELEASE}" -eq 0 ]; then
    cat <<EOF

  如需发布安装包到 GitHub Releases（不进入 Git 历史）：
        bash tools/deploy.sh --release
EOF
fi
echo
