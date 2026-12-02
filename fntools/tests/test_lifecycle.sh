#!/bin/bash
# FnTools 应用生命周期自测
#
# 验证 cmd/main 的 start / stop / status 行为，以及端口冲突保护。
# 这是"应用装上后能不能正常启停"的保证 —— 单元测试覆盖不到 shell 层。
#
# 用法：bash tests/test_lifecycle.sh

set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -n "${FNTOOLS_TEST_PORT:-}" ]; then
    PORT="${FNTOOLS_TEST_PORT}"
else
    if ! PORT="$(python3 - <<'PY'
import socket
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    print(sock.getsockname()[1])
PY
)"; then
        echo "无法分配本地测试端口" >&2
        exit 2
    fi
fi
case "$PORT" in
    ''|*[!0-9]*) echo "测试端口无效：$PORT" >&2; exit 2 ;;
esac
WORK="$(mktemp -d "${TMPDIR:-/tmp}/fntools-lifecycle-XXXXXX")"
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
    FNTOOLS_TEST_MODE=1 \
    TRIM_APPDEST="${WORK}/target" \
    TRIM_PKGVAR="${WORK}/var" \
    TRIM_SERVICE_PORT="${PORT}" \
    TRIM_TEMP_LOGFILE="${WORK}/err.txt" \
    bash "${ROOT}/cmd/main" "$1" >/dev/null 2>&1
}

set_auth_required() {
    TRIM_PKGVAR="${WORK}/var" python3 "${WORK}/target/server/bin/fntools" \
        config --set "require_admin_token=$1" >/dev/null
}

cleanup() {
    run_main stop >/dev/null 2>&1 || true
    if [ -n "${BLOCKER:-}" ]; then kill "${BLOCKER}" 2>/dev/null || true; fi
    if [ -n "${UNRELATED:-}" ]; then kill "${UNRELATED}" 2>/dev/null || true; fi
    rm -rf "${WORK}"
}
trap cleanup EXIT

# 测试端口若已被占用，立刻退出；绝不接管或停止该端口上的现有服务。
if python3 - "$PORT" <<'PY'
import socket, sys
with socket.socket() as sock:
    sys.exit(0 if sock.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
PY
then
    echo "测试端口 ${PORT} 已被占用，请指定其他 FNTOOLS_TEST_PORT" >&2
    exit 2
fi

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
ck "默认模式拒绝匿名读取补丁清单(401)" bash -c "test \"$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:${PORT}/api/patches)\" = 401"
ck "默认模式自动生成 0600 权限 admin_token" python3 -c "import os, stat; st = os.lstat('${WORK}/var/admin_token'); assert stat.S_ISREG(st.st_mode) and (st.st_mode & 0o777) == 0o600"
TOKEN="$(cat "${WORK}/var/admin_token")"
ck "持令牌可读取补丁清单" bash -c "curl -sf -m 10 -H 'Authorization: Bearer ${TOKEN}' http://127.0.0.1:${PORT}/api/patches | grep -q 'emby-poster-sync'"
set_auth_required false
ck "显式关闭令牌后恢复直接访问" bash -c "curl -sf -m 10 http://127.0.0.1:${PORT}/api/patches | grep -q 'emby-poster-sync'"
ck "显式关闭令牌后移除 .auth_required" test ! -e "${WORK}/var/.auth_required"
set_auth_required true
ck "重新开启令牌后再次拒绝匿名请求(401)" bash -c "test \"$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:${PORT}/api/patches)\" = 401"
ck "重新开启令牌后同步 0600 权限 .auth_required" python3 -c "import os, stat; st = os.lstat('${WORK}/var/.auth_required'); assert stat.S_ISREG(st.st_mode) and (st.st_mode & 0o777) == 0o600"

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
# stop 发送 SIGTERM：服务应走正常退出路径（执行 on_stop / finally 清理），而不是被直接杀死
ck "SIGTERM 触发正常退出流程" bash -c "grep -q '收到 SIGTERM' '${WORK}/var/logs/app.log'"

# 错误的 pidfile 不得让测试/生命周期脚本杀掉无关进程。
sleep 30 &
UNRELATED=$!
printf '%s' "$UNRELATED" > "${WORK}/var/app.pid"
run_main status
ck "其他进程 PID 不会被认作 FnTools" test $? -eq 3
run_main stop
ck "停止时保留其他进程" kill -0 "$UNRELATED"
kill "$UNRELATED" 2>/dev/null || true
UNRELATED=""

# ---- 6. 日志 ---------------------------------------------------------------
section "生命周期日志"
ck "生成了生命周期日志" test -f "${WORK}/var/logs/lifecycle.log"
ck "日志记录了启动与停止" bash -c "grep -q '启动服务' '${WORK}/var/logs/lifecycle.log' && grep -q '已停止' '${WORK}/var/logs/lifecycle.log'"

# ---- 7. 重启（升级/安装回调依赖它来应用新代码）-------------------------------
section "重启服务"
run_main start >/dev/null 2>&1
ck "重启前服务就绪" wait_ready 60
OLD_PID="$(cat "${WORK}/var/app.pid" 2>/dev/null)"
run_main restart &
FIRST_RESTART=$!
run_main restart &
SECOND_RESTART=$!
wait "$FIRST_RESTART"
ck "第一个并发 restart 返回 0" test $? -eq 0
wait "$SECOND_RESTART"
ck "第二个并发 restart 返回 0" test $? -eq 0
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
