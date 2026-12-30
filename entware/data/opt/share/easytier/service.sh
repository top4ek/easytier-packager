#!/bin/sh
# Shared service helpers for EasyTier on Entware.
# Sourced by the init script and opkg maintainer scripts.
# Never exits: callers decide what to do with the returned status.

ET_ROOT="${EASYTIER_ROOT:-}"
ET_ROOT="${ET_ROOT%/}"
ET_OPT="${ET_ROOT}/opt"
ET_CORE="${ET_OPT}/bin/easytier-core"
ET_CONFIG_DIR="${ET_OPT}/etc/easytier"
ET_CONFIG="${ET_CONFIG_DIR}/config.toml"
ET_ENABLED="${ET_CONFIG_DIR}/enabled"
ET_PIDFILE="${ET_OPT}/var/run/easytier.pid"
ET_LOGFILE="${ET_OPT}/var/log/easytier.log"
ET_UPGRADE_STATE="${ET_OPT}/var/run/easytier.upgrade-running"
ET_TUN="${EASYTIER_TUN:-/dev/net/tun}"
ET_STOP_TIMEOUT="${EASYTIER_STOP_TIMEOUT:-10}"
ET_STOP_POLL="${EASYTIER_STOP_POLL:-1}"

et_error() {
    printf 'easytier: %s\n' "$*" >&2
}

et_msg() {
    printf 'easytier: %s\n' "$*"
}

et_process_alive() {
    case "$1" in
        ''|0|1|*[!0-9]*) return 1 ;;
    esac
    kill -0 "$1" 2>/dev/null || return 1
    if [ -r "/proc/$1/stat" ]; then
        IFS= read -r et_stat_line < "/proc/$1/stat" || true
        et_stat_rest="${et_stat_line#*) }"
        case "$et_stat_rest" in
            Z*) return 1 ;;
        esac
    fi
    return 0
}

et_pid_matches_core() {
    [ -r "/proc/$1/cmdline" ] || return 1
    tr '\000' '\n' < "/proc/$1/cmdline" 2>/dev/null | grep -Fxq "$ET_CORE" 2>/dev/null
}

et_pid() {
    [ -f "$ET_PIDFILE" ] || return 1
    et_pid_value=$(sed -n '1p' "$ET_PIDFILE" 2>/dev/null)
    case "$et_pid_value" in
        ''|0|1|*[!0-9]*) return 1 ;;
    esac
    et_process_alive "$et_pid_value" || return 1
    et_pid_matches_core "$et_pid_value" || return 1
    printf '%s\n' "$et_pid_value"
}

et_is_running() {
    et_pid >/dev/null 2>&1
}

et_secure_config() {
    if [ -d "$ET_CONFIG_DIR" ]; then
        if ! chmod 700 "$ET_CONFIG_DIR" 2>/dev/null; then
            et_error "cannot secure config directory permissions: $ET_CONFIG_DIR"
            return 1
        fi
    fi
    if [ -f "$ET_CONFIG" ]; then
        if ! chmod 600 "$ET_CONFIG" 2>/dev/null; then
            et_error "cannot secure config permissions: $ET_CONFIG"
            return 1
        fi
    fi
    return 0
}

et_validate_config_file() {
    if [ ! -e "$ET_CONFIG" ]; then
        et_error "config not found: $ET_CONFIG"
        return 1
    fi
    if [ ! -f "$ET_CONFIG" ]; then
        et_error "config is not a regular file: $ET_CONFIG"
        return 1
    fi
    if [ ! -r "$ET_CONFIG" ]; then
        et_error "config is not readable: $ET_CONFIG"
        return 1
    fi
    if [ ! -s "$ET_CONFIG" ]; then
        et_error "config is empty: $ET_CONFIG"
        return 1
    fi
    return 0
}

et_validate_config() {
    et_validate_config_file || return 1
    if [ ! -x "$ET_CORE" ]; then
        et_error "core executable not found or not executable: $ET_CORE"
        return 1
    fi
    if ! "$ET_CORE" --check-config -c "$ET_CONFIG" >/dev/null 2>&1; then
        et_error "config validation failed: $ET_CONFIG"
        return 1
    fi
    return 0
}

et_validate_core() {
    if [ ! -x "$ET_CORE" ]; then
        et_error "core executable not found or not executable: $ET_CORE"
        return 1
    fi
    return 0
}

et_validate_tun() {
    if [ ! -e "$ET_TUN" ]; then
        et_error "TUN device not found: $ET_TUN (is the tun module loaded?)"
        return 1
    fi
    if [ ! -c "$ET_TUN" ]; then
        et_error "TUN device is not a character device: $ET_TUN"
        return 1
    fi
    if [ ! -r "$ET_TUN" ] || [ ! -w "$ET_TUN" ]; then
        et_error "TUN device is not readable/writable: $ET_TUN"
        return 1
    fi
    return 0
}

et_validate() {
    et_secure_config || return 1
    et_validate_core || return 1
    et_validate_config || return 1
    et_validate_tun || return 1
    return 0
}

et_enable() {
    et_validate_config_file || return 1
    et_secure_config || return 1
    mkdir -p "$ET_CONFIG_DIR" || {
        et_error "cannot create config directory: $ET_CONFIG_DIR"
        return 1
    }
    if ! ( umask 077; printf 'enabled\n' > "$ET_ENABLED" ); then
        et_error "cannot write enablement marker: $ET_ENABLED"
        return 1
    fi
    et_msg "enabled"
    return 0
}

et_disable() {
    if et_is_running; then
        et_stop || return 1
    fi
    rm -f "$ET_ENABLED"
    et_msg "disabled"
    return 0
}

et_start() {
    if [ ! -f "$ET_ENABLED" ]; then
        et_error "not enabled (run S99easytier enable first)"
        return 1
    fi
    et_validate || return 1
    if et_is_running; then
        et_pid_value=$(et_pid)
        et_msg "already running (pid $et_pid_value)"
        return 0
    fi
    if ! ( umask 077; mkdir -p "$(dirname "$ET_PIDFILE")" "$(dirname "$ET_LOGFILE")" ); then
        et_error "cannot create runtime directories"
        return 1
    fi
    if ! ( umask 077; : >> "$ET_LOGFILE" ); then
        et_error "cannot open log file: $ET_LOGFILE"
        return 1
    fi
    if ! chmod 600 "$ET_LOGFILE" 2>/dev/null; then
        et_error "cannot secure log file permissions: $ET_LOGFILE"
        return 1
    fi
    rm -f "$ET_PIDFILE"
    "$ET_CORE" --config-file "$ET_CONFIG" </dev/null >>"$ET_LOGFILE" 2>&1 &
    et_new_pid=$!
    if ! ( umask 077; printf '%s\n' "$et_new_pid" > "$ET_PIDFILE" ); then
        et_error "cannot write pid file: $ET_PIDFILE"
        kill -TERM "$et_new_pid" 2>/dev/null || true
        return 1
    fi
    if ! et_process_alive "$et_new_pid"; then
        rm -f "$ET_PIDFILE"
        et_error "failed to start easytier-core"
        return 1
    fi
    et_msg "started (pid $et_new_pid)"
    return 0
}

et_stop() {
    if ! et_pid_value=$(et_pid); then
        rm -f "$ET_PIDFILE"
        et_msg "stopped"
        return 0
    fi
    kill -TERM "$et_pid_value" 2>/dev/null || true
    et_start_time=$(date +%s)
    while et_process_alive "$et_pid_value"; do
        et_now=$(date +%s)
        if [ $((et_now - et_start_time)) -ge "$ET_STOP_TIMEOUT" ]; then
            kill -KILL "$et_pid_value" 2>/dev/null || true
            break
        fi
        sleep "$ET_STOP_POLL"
    done
    et_tries=0
    while et_process_alive "$et_pid_value" && [ "$et_tries" -lt 5 ]; do
        sleep "$ET_STOP_POLL"
        et_tries=$((et_tries + 1))
    done
    if et_process_alive "$et_pid_value"; then
        et_error "failed to stop process $et_pid_value"
        return 1
    fi
    rm -f "$ET_PIDFILE"
    et_msg "stopped"
    return 0
}

et_status() {
    if et_pid_value=$(et_pid); then
        printf 'easytier: running (pid %s)\n' "$et_pid_value"
        return 0
    fi
    printf 'easytier: stopped\n'
    return 3
}

et_restart() {
    if [ ! -f "$ET_ENABLED" ]; then
        et_error "not enabled (run S99easytier enable first)"
        return 1
    fi
    et_validate || return 1
    if et_is_running; then
        et_stop || return 1
    fi
    et_start
}

et_init_main() {
    et_action="${1:-status}"
    case "$et_action" in
        start) et_start ;;
        stop) et_stop ;;
        restart) et_restart ;;
        status) et_status ;;
        enable) et_enable ;;
        disable) et_disable ;;
        validate) et_validate ;;
        *)
            et_error "usage: S99easytier {start|stop|restart|status|enable|disable|validate}"
            return 2
            ;;
    esac
}
