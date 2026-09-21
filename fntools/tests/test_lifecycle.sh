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

# 轮询等待服务就绪：服务启动需要加载配置、注册补丁并初始化，
# 实测冷启动可达 5 秒（首次运行还要编译 .pyc）。此前写死 sleep 1，
# 会让紧随其后的 HTTP 断言偶发失败 —— 不是功能坏了，是等待不够。
# 参数：最长等待秒数（默认 30）。
wait_ready() {
    local limit="${1:-30}" i=0
    while [ "$i" -lt "$limit" ]; do
        if curl -sf -m 2 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
            return 0
        fi
        sleep 0.5
        i=$((i + 1))
    done
    return 1
}

# 轮询等待端口真正释放（stop 后连接应立即被拒绝）
wait_down() {
    local limit="${1:-20}" i=0
    while [ "$i" -lt "$limit" ]; do
        if ! curl -sf -m 2 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
            return 0
        fi
        sleep 0.5
        i=$((i + 1))
    done
    return 1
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
ck "服务在 30 秒内就绪" wait_ready 60
run_main status
ck "启动后 status 返回 0" test $? -eq 0
ck "HTTP 服务可响应" bash -c "curl -sf -m 5 http://127.0.0.1:${PORT}/api/health >/dev/null"
ck "健康检查返回 ok" bash -c "curl -s -m 5 http://127.0.0.1:${PORT}/api/health | grep -q '\"ok\": true'"
ck "补丁清单接口可用" bash -c "curl -s -m 10 http://127.0.0.1:${PORT}/api/patches | grep -q 'emby-poster-sync'"

# ---- 3. 幂等启动 ------------------------------------------------------------
section "重复启动（幂等）"
run_main start
ck "重复 start 仍返回 0" test $? -eq 0
ck "服务未被重复拉起" bash -c "curl -sf -m 5 http://127.0.0.1:${PORT}/api/health >/dev/null"

# ---- 4. 端口冲突保护 --------------------------------------------------------
section "端口冲突保护"
run_main stop >/dev/null 2>&1; wait_down 40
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
run_main start >/dev/null 2>&1
ck "重新启动后服务就绪" wait_ready 60
run_main stop
ck "stop 返回 0" test $? -eq 0
ck "端口已释放（连接被拒绝）" wait_down 40
run_main status
ck "停止后 status 返回 3" test $? -eq 3
ck "PID 文件已清理" test ! -f "${WORK}/var/app.pid"

# ---- 6. 日志 ---------------------------------------------------------------
section "生命周期日志"
ck "生成了生命周期日志" test -f "${WORK}/var/logs/lifecycle.log"
ck "日志记录了启动与停止" bash -c "grep -q '启动服务' '${WORK}/var/logs/lifecycle.log' && grep -q '已停止' '${WORK}/var/logs/lifecycle.log'"

# ---- 7. 重启（升级/安装回调依赖它来应用新代码）-------------------------------
section "重启服务"
run_main start >/dev/null 2>&1
ck "重启前服务就绪" wait_ready 60
OLD_PID="$(cat "${WORK}/var/app.pid" 2>/dev/null)"
run_main restart
ck "restart 返回 0" test $? -eq 0
ck "重启后服务就绪" wait_ready 60
NEW_PID="$(cat "${WORK}/var/app.pid" 2>/dev/null)"
ck "进程已更换（不是复用旧进程）" test -n "${NEW_PID}" -a "${NEW_PID}" != "${OLD_PID}"
ck "旧进程已退出" bash -c "! kill -0 ${OLD_PID} 2>/dev/null"
run_main stop >/dev/null 2>&1; wait_down 40

# ---- 结果 ------------------------------------------------------------------
echo
if [ "${FAIL}" -eq 0 ]; then
    echo "${BLD}结果：${GRN}${PASS} 通过${RST}"
    exit 0
fi
echo "${BLD}结果：${GRN}${PASS} 通过${RST}，${RED}${FAIL} 失败${RST}"
exit 1
