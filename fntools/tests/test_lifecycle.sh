#!/bin/bash
# FnTools 应用生命周期自测
#
# 验证 cmd/main 的 start / stop / status 行为，以及端口冲突保护。
# 这是"应用装上后能不能正常启停"的保证 —— 单元测试覆盖不到 shell 层。
#
# 用法：bash tests/test_lifecycle.sh

set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/fntools-lifecycle-XXXXXX")"
PORT="${FNTOOLS_TEST_PORT:-18099}"
PASS=0
FAIL=0

GRN=$'\033[32m'; RED=$'\033[31m'; CYN=$'\033[36m'; BLD=$'\033[1m'; RST=$'\033[0m'

ck() {
    local name="$1"; shift
    if "$@"; then
        PASS=$((PASS + 1)); echo "  ${GRN}✓${RST} ${name}"
    else
        FAIL=$((FAIL + 1)); echo "  ${RED}✗${RST} ${name}"
    fi
}

section() { echo; echo "${CYN}── $1 ──${RST}"; }

run_main() {
    TRIM_APPDEST="${WORK}/target" \
    TRIM_PKGVAR="${WORK}/var" \
    TRIM_SERVICE_PORT="${PORT}" \
    TRIM_TEMP_LOGFILE="${WORK}/err.txt" \
    bash "${ROOT}/cmd/main" "$1" >/dev/null 2>&1
}

cleanup() {
    run_main stop >/dev/null 2>&1 || true
    if [ -n "${BLOCKER:-}" ]; then kill "${BLOCKER}" 2>/dev/null || true; fi
    rm -rf "${WORK}"
}
trap cleanup EXIT

# ---- 准备仿真环境 -----------------------------------------------------------
mkdir -p "${WORK}/var" "${WORK}/target"
cp -r "${ROOT}/app/server" "${WORK}/target/server"


echo "${BLD}FnTools 生命周期自测${RST}"
echo "端口 ${PORT}，工作目录 ${WORK}"

# ---- 1. 未运行时的 status ---------------------------------------------------
section "初始状态"
run_main status
ck "未运行时 status 返回 3" test $? -eq 3

# ---- 2. 正常启动 ------------------------------------------------------------
section "启动"
run_main start
ck "start 返回 0" test $? -eq 0
sleep 1
run_main status
ck "启动后 status 返回 0" test $? -eq 0
ck "HTTP 服务可响应" bash -c "curl -sf -m 5 http://127.0.0.1:${PORT}/api/health >/dev/null"
ck "健康检查返回 ok" bash -c "curl -s -m 5 http://127.0.0.1:${PORT}/api/health | grep -q '\"ok\": true'"
ck "补丁清单接口可用" bash -c "curl -s -m 5 http://127.0.0.1:${PORT}/api/patches | grep -q 'emby-poster-sync'"

# ---- 3. 幂等启动 ------------------------------------------------------------
section "重复启动（幂等）"
run_main start
ck "重复 start 仍返回 0" test $? -eq 0
ck "服务未被重复拉起" bash -c "curl -sf -m 5 http://127.0.0.1:${PORT}/api/health >/dev/null"

# ---- 4. 端口冲突保护 --------------------------------------------------------
section "端口冲突保护"
run_main stop >/dev/null 2>&1; sleep 1
python3 -m http.server "${PORT}" --bind 127.0.0.1 >/dev/null 2>&1 &
BLOCKER=$!
sleep 1.5
run_main start
ck "端口被占用时 start 返回 1" test $? -eq 1
ck "错误信息写入系统日志文件" bash -c "grep -q '已被占用' '${WORK}/err.txt'"
kill "${BLOCKER}" 2>/dev/null; wait "${BLOCKER}" 2>/dev/null
BLOCKER=""
sleep 1

# ---- 5. 停止 ---------------------------------------------------------------
section "停止"
run_main start >/dev/null 2>&1; sleep 1
run_main stop
ck "stop 返回 0" test $? -eq 0
run_main status
ck "停止后 status 返回 3" test $? -eq 3
ck "端口已释放" bash -c "! curl -sf -m 3 http://127.0.0.1:${PORT}/api/health >/dev/null 2>&1"
ck "PID 文件已清理" test ! -f "${WORK}/var/app.pid"

# ---- 6. 日志 ---------------------------------------------------------------
section "生命周期日志"
ck "生成了生命周期日志" test -f "${WORK}/var/logs/lifecycle.log"
ck "日志记录了启动与停止" bash -c "grep -q '启动服务' '${WORK}/var/logs/lifecycle.log' && grep -q '已停止' '${WORK}/var/logs/lifecycle.log'"

# ---- 结果 ------------------------------------------------------------------
echo
if [ "${FAIL}" -eq 0 ]; then
    echo "${BLD}结果：${GRN}${PASS} 通过${RST}"
    exit 0
fi
echo "${BLD}结果：${GRN}${PASS} 通过${RST}，${RED}${FAIL} 失败${RST}"
exit 1
