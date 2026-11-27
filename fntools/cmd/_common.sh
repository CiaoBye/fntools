#!/bin/bash
# FnTools 生命周期脚本公共函数库（由 cmd/main 及各回调脚本 source 引入）。

# 以 root 运行且数据目录回退到 /tmp/fntools-dev 时，确认非软链、属主为 root 且权限为 0700。
# 返回 0 表示安全可继续，返回 1 表示不安全（调用方应直接 exit 0）。
fntools_guard_tmp_data_dir() {
    local data_dir="$1"
    [ "${data_dir}" = "/tmp/fntools-dev" ] || return 0
    [ -L "${data_dir}" ] && return 1
    if [ "$(id -u)" = "0" ]; then
        if [ -e "${data_dir}" ]; then
            [ -d "${data_dir}" ] || return 1
            [ "$(stat -c '%u' "${data_dir}" 2>/dev/null || stat -f '%u' "${data_dir}" 2>/dev/null)" = "0" ] || return 1
            chmod 700 "${data_dir}" 2>/dev/null || true
        else
            (umask 077 && mkdir -p "${data_dir}") 2>/dev/null || return 1
        fi
    fi
    return 0
}

# 安全追加一行生命周期日志：不主动创建 DATA_DIR（避免属主错配），
# 若回退到 /tmp/fntools-dev 且以 root 运行则拒绝软链与非 root 属主。
fntools_append_lifecycle_log() {
    local data_dir="$1"
    local message="$2"
    local log_dir="${data_dir}/logs"
    local log_file="${log_dir}/lifecycle.log"
    if [ "${data_dir}" = "/tmp/fntools-dev" ] && [ "$(id -u)" = "0" ]; then
        [ -L "${data_dir}" ] && return 0
        if [ -e "${data_dir}" ]; then
            [ -d "${data_dir}" ] || return 0
            [ "$(stat -c '%u' "${data_dir}" 2>/dev/null || stat -f '%u' "${data_dir}" 2>/dev/null)" = "0" ] || return 0
        fi
    fi
    if [ -d "${log_dir}" ] && [ ! -L "${log_dir}" ] && [ ! -L "${log_file}" ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - ${message}" >> "${log_file}" 2>/dev/null
    fi
    return 0
}

# 按 fnOS 两层安装布局探测真实代码目录 server/。找到则输出路径并返回 0，否则返回 1。
fntools_resolve_server_dir() {
    local app_name="$1"
    local app_dest="$2"
    local cand
    for cand in \
        "${app_dest}/server" \
        "${app_dest}/target/server" \
        "/usr/local/apps/@appcenter/${app_name}/server" \
        "/var/apps/${app_name}/target/server" \
        "/var/apps/${app_name}/server"; do
        if [ -d "${cand}" ]; then
            printf "%s" "${cand}"
            return 0
        fi
    done
    return 1
}

# 探测可执行的 cmd/main 生命周期脚本。找到则输出路径并返回 0，否则返回 1。
fntools_resolve_main_script() {
    local app_name="$1"
    local app_dest="$2"
    local cand
    for cand in \
        "${app_dest}/cmd/main" \
        "/var/apps/${app_name}/cmd/main" \
        "/usr/local/apps/@appcenter/${app_name}/cmd/main"; do
        if [ -x "${cand}" ]; then
            printf "%s" "${cand}"
            return 0
        fi
    done
    return 1
}

# 在生命周期锁内刷新安装代次，阻止可能仍在等待中的旧版延迟卸载助手误回滚。
fntools_bump_install_gen() {
    local data_dir="$1"
    local log_file="$2"
    local gen_file="${data_dir}/.install_gen"
    local lock_file="${data_dir}/.lifecycle.lock"
    if command -v flock >/dev/null 2>&1; then
        (
            if flock -x 9; then
                printf '%s-%s-%s\n' "$(date '+%s')" "$$" "${RANDOM:-0}" > "${gen_file}"
            else
                echo "！无法获取生命周期锁，跳过更新安装代次" >> "${log_file}" 2>&1
                exit 1
            fi
        ) 9>"${lock_file}" 2>/dev/null || true
    else
        printf '%s-%s-%s\n' "$(date '+%s')" "$$" "${RANDOM:-0}" > "${gen_file}" 2>/dev/null || true
    fi
}
