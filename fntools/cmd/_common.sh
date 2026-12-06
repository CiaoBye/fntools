#!/bin/bash
# FnTools 生命周期脚本公共函数库（由 cmd/main 及各回调脚本 source 引入）。

fntools_guard_tmp_data_dir() {
    local d="$1"
    [ "${d}" = "/tmp/fntools-dev" ] || return 0
    [ -L "${d}" ] && return 1
    if [ "$(id -u)" = "0" ]; then
        if [ -e "${d}" ]; then
            [ -d "${d}" ] && [ "$(stat -c '%u' "${d}" 2>/dev/null || stat -f '%u' "${d}" 2>/dev/null)" = "0" ] || return 1
            chmod 700 "${d}" 2>/dev/null || true
        else
            (umask 077 && mkdir -p "${d}") 2>/dev/null || return 1
        fi
    fi
}

fntools_append_lifecycle_log() {
    local d="$1" msg="$2" ld="$1/logs" lf="$1/logs/lifecycle.log"
    if [ "${d}" = "/tmp/fntools-dev" ] && [ "$(id -u)" = "0" ]; then
        [ -L "${d}" ] && return 0
        if [ -e "${d}" ]; then
            [ -d "${d}" ] && [ "$(stat -c '%u' "${d}" 2>/dev/null || stat -f '%u' "${d}" 2>/dev/null)" = "0" ] || return 0
        fi
    fi
    [ -d "${ld}" ] && [ ! -L "${ld}" ] && [ ! -L "${lf}" ] && echo "$(date '+%Y-%m-%d %H:%M:%S') - ${msg}" >> "${lf}" 2>/dev/null
    return 0
}

fntools_resolve_server_dir() {
    local app="$1" dest="$2" c
    for c in "${dest}/server" "${dest}/target/server" "/usr/local/apps/@appcenter/${app}/server" "/var/apps/${app}/target/server" "/var/apps/${app}/server"; do
        [ -d "${c}" ] && { printf "%s" "${c}"; return 0; }
    done
    return 1
}

fntools_resolve_main_script() {
    local app="$1" dest="$2" c
    for c in "${dest}/cmd/main" "/var/apps/${app}/cmd/main" "/usr/local/apps/@appcenter/${app}/cmd/main"; do
        [ -x "${c}" ] && { printf "%s" "${c}"; return 0; }
    done
    return 1
}

fntools_lock_fd() {
    if command -v flock >/dev/null 2>&1; then flock -x "$1"
    else python3 -c 'import fcntl, sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX)' "$1"; fi
}

fntools_with_lifecycle_lock() (
    local lf="$1"; shift
    { exec 9>>"${lf}" && fntools_lock_fd 9; } || { echo "！无法获取生命周期锁：${lf}" >&2; return 1; }
    "$@"
)

fntools_write_install_gen() {
    local gf="$1" tf
    [ ! -d "${gf}" ] || return 1
    tf="$(mktemp "${gf}.XXXXXX")" || return 1
    if printf '%s-%s-%s\n' "$(date '+%s')" "$$" "${RANDOM:-0}" > "${tf}" && mv -f "${tf}" "${gf}"; then return 0; fi
    rm -f "${tf}"; return 1
}

fntools_bump_install_gen() {
    local d="$1" lf="$2"
    if ! fntools_with_lifecycle_lock "${d}/.lifecycle.lock" fntools_write_install_gen "${d}/.install_gen" >>"${lf}" 2>&1; then
        echo "！无法更新安装代次，已中止回调" | tee -a "${lf}" >&2; return 1
    fi
    rm -f "${d}/.uninstall_rollback_done" 2>/dev/null || true
}
