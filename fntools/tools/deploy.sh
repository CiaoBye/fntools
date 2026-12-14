#!/usr/bin/env bash
# FnTools 一键构建与部署脚本（--verify / --install / --release）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="${FNTOOLS_SSH_HOST:-fnos}"
REMOTE_DIR="${FNTOOLS_REMOTE_DIR:-}"
STAGE_DIR=""
LOCAL_FPK="${ROOT}/../fntools.fpk"
VERIFY=0; INSTALL=0; RELEASE=0

for arg in "$@"; do
    case "$arg" in
        --verify) VERIFY=1 ;;
        --install) INSTALL=1; VERIFY=1 ;;
        --release) RELEASE=1 ;;
        *) echo "未知参数：$arg（支持 --verify / --install / --release）"; exit 2 ;;
    esac
done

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
    ssh "${HOST}" "test ! -L /tmp && mkdir -m 700 '${REMOTE_DIR}'" || { echo "构建目录已存在或无法原子创建：${REMOTE_DIR}" >&2; exit 2; }
fi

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
echo "${BLD}FnTools 部署 v${VERSION}${RST} → ${HOST}:${REMOTE_DIR}"

step "同步版本说明到向导"
out=$(python3 "${ROOT}/tools/sync_wizard_changelog.py" 2>&1) && ok "$(echo "$out" | tail -1)" || { bad "同步失败"; echo "$out" | tail -10; exit 1; }
python3 "${ROOT}/tools/sync_wizard_changelog.py" --check >/dev/null && ok "一致性校验通过" || { bad "向导与 CHANGELOG 不一致"; exit 1; }

step "同步源码到 NAS"
rsync -az --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' -e ssh "${ROOT}/" "${HOST}:${REMOTE_DIR}/"
[ -f "${ROOT}/../CHANGELOG.md" ] && scp -q "${ROOT}/../CHANGELOG.md" "${HOST}:${REMOTE_DIR}/CHANGELOG.md"
ok "已同步"

step "在 NAS 上运行测试"
run_test() {
    local name="$1" cmd="$2" out n
    if out=$(ssh "$HOST" "tdir=\$(mktemp -d /tmp/fntools-test-XXXXXXXX); trap 'rm -rf -- \"\$tdir\"' EXIT; cd '${REMOTE_DIR}' && export PYTHONDONTWRITEBYTECODE=1 TRIM_PKGVAR=\"\$tdir\" && ${cmd} 2>&1"); then
        n=$(echo "$out" | grep -oE '[0-9]+ 通过' | tail -1 | grep -oE '^[0-9]+' || echo "?")
        [ "$n" = "?" ] && n=$(echo "$out" | grep -oE 'Ran [0-9]+ test' | grep -oE '[0-9]+' || echo "?")
        ok "${name}：${n} 项通过"
    else
        bad "${name} 失败"; echo "$out" | tail -20; exit 1
    fi
}
run_test "内核、备份与事务" "python3 tests/test_core_backup_store.py"
run_test "HTTP 服务、鉴权与前端" "python3 tests/test_server_http_auth.py"
run_test "图标工作台与安全下载" "python3 tests/test_icons_suite.py"
run_test "媒体同步与影视补丁" "python3 tests/test_media_sync_suite.py"
run_test "海报多源客户端" "python3 tests/test_poster_sources_suite.py"
run_test "飞牛音乐套件" "python3 tests/test_music_suite.py"
run_test "向导与生命周期契约" "python3 tests/test_lifecycle_wizard_suite.py"
run_test "生命周期 Shell" "bash tests/test_lifecycle.sh"
run_test "形式化不变量验证" "python3 tests/test_invariants_formal.py"
run_test "历史缺陷属性测试" "python3 tests/test_bug_properties.py"
run_test "架构防回归守卫" "python3 tests/test_architecture_guards.py"
if ssh "$HOST" "command -v node >/dev/null 2>&1"; then
    ssh "$HOST" "cd '${REMOTE_DIR}' && node tests/docker_web_patch_check.cjs" >/dev/null && ok "Node 校验 docker_web_patch_check.cjs" || { bad "Node 校验失败"; exit 1; }
else
    warn "NAS 未安装 node，跳过 .cjs 前端脚本校验"
fi

step "打包 .fpk"
if ssh "$HOST" 'out="$(fnpack cert status 2>&1)" && ! printf "%s" "$out" | grep -Eqi "not configured|missing"'; then
    ssh "$HOST" "cd '${REMOTE_DIR}' && fnpack build"
elif ssh "$HOST" 'fnpack build --help 2>&1 | grep -q -- "--nosign"'; then
    warn "使用 fnpack build --nosign"; ssh "$HOST" "cd '${REMOTE_DIR}' && fnpack build --nosign"
else
    ssh "$HOST" "cd '${REMOTE_DIR}' && fnpack build"
fi
FORBIDDEN_RE='(^|/)(__pycache__|tests|tools|\.pytest_cache|\.git|\.claude)(/|$)|(^|/)admin_token$|(^|/)(config|state)\.json$|\.pyc$|\.DS_Store$'
PKG_LIST=$(ssh "$HOST" "cd '${REMOTE_DIR}' && tar tzf fntools.fpk && echo '--- app.tgz ---' && tar xzOf fntools.fpk app.tgz | tar tz")
printf '%s\n' "${PKG_LIST}" | grep -q '^--- app.tgz ---$' || { bad "缺少 app.tgz"; exit 1; }
BAD=$(printf '%s\n' "${PKG_LIST}" | sed 's#^\./##' | grep -E "${FORBIDDEN_RE}" || true)
[ -z "${BAD}" ] || { bad "包内混入非法文件：${BAD}"; exit 1; }
ok "打包干净"

step "下载到本地"
scp -q "${HOST}:${REMOTE_DIR}/fntools.fpk" "${LOCAL_FPK}"
ok "$(basename "${LOCAL_FPK}")  $(wc -c < "${LOCAL_FPK}" | tr -d ' ') 字节"

if [ "${INSTALL}" -eq 1 ]; then
    step "自动安装/升级"
    ssh "${HOST}" "command -v appcenter-cli >/dev/null 2>&1" || { bad "缺少 appcenter-cli"; exit 1; }
    STAGE_DIR="$(ssh "${HOST}" 'mktemp -d /tmp/fntools-install-XXXXXXXX')"
    ssh "${HOST}" "tar xzf '${REMOTE_DIR}/fntools.fpk' -C '${STAGE_DIR}' && mkdir -p '${STAGE_DIR}/app' && tar xzf '${STAGE_DIR}/app.tgz' -C '${STAGE_DIR}/app' && rm -f '${STAGE_DIR}/app.tgz'"
    ssh "${HOST}" "cd '${STAGE_DIR}' && appcenter-cli install-local -d '${STAGE_DIR}' -a yes"
    ok "appcenter-cli install-local 完成"
fi

if [ "${VERIFY}" -eq 1 ]; then
    step "验证安装状态"
    HEALTH_JSON=""
    for _ in $(seq 1 $([ "${INSTALL}" -eq 1 ] && echo 20 || echo 1)); do
        HEALTH_JSON="$(ssh "${HOST}" "curl -sf -m 3 http://127.0.0.1:18080/api/health 2>/dev/null" || true)"
        printf '%s' "${HEALTH_JSON}" | grep -q "\"version\"[[:space:]]*:[[:space:]]*\"${VERSION}\"" && break
        [ "${INSTALL}" -eq 1 ] && sleep 1
    done
    RUNNING_VER="$(printf '%s' "${HEALTH_JSON}" | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
    if [ "${RUNNING_VER}" = "${VERSION}" ]; then ok "运行正常 (v${RUNNING_VER})"
    else warn "运行版本 ${RUNNING_VER:-未响应} (期望 ${VERSION})"; [ "${INSTALL}" -eq 1 ] && exit 1; fi
fi

if [ "${RELEASE}" -eq 1 ]; then
    step "发布 GitHub Release"
    command -v gh >/dev/null 2>&1 || { bad "缺少 gh CLI"; exit 1; }
    TAG="v${VERSION}"; NOTES="$(mktemp /tmp/fntools-release-notes-XXXXXXXX.md)"; SHA_FILE="${LOCAL_FPK}.sha256"
    python3 -c 'import hashlib,os,sys; h=hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest(); open(sys.argv[2],"w").write(f"{h}  {os.path.basename(sys.argv[1])}\n")' "${LOCAL_FPK}" "${SHA_FILE}"
    python3 -c 'import re,sys; t=open(sys.argv[1]).read(); m=re.search(rf"^## \[{re.escape(sys.argv[2])}\][^\n]*\n(.*?)(?=^## \[|\Z)",t,re.M|re.S); open(sys.argv[3],"w").write((m.group(1).strip() if m else f"FnTools {sys.argv[2]}")+"\n")' "${ROOT}/../CHANGELOG.md" "${VERSION}" "${NOTES}"
    if gh release view "${TAG}" >/dev/null 2>&1; then
        gh release upload "${TAG}" "${LOCAL_FPK}" "${SHA_FILE}" --clobber
        gh release edit "${TAG}" --title "FnTools ${TAG}" --notes-file "${NOTES}" >/dev/null
    else
        gh release create "${TAG}" "${LOCAL_FPK}" "${SHA_FILE}" --title "FnTools ${TAG}" --notes-file "${NOTES}"
    fi
    rm -f "${NOTES}" "${SHA_FILE}"; ok "已发布 ${TAG}（含 SHA-256 校验文件）"
fi
