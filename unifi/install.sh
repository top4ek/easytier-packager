#!/bin/sh
# Offline installer for EasyTier on UniFi OS (UDM SE / arm64).
#
# Commands: install, upgrade, uninstall, repair, enable, disable,
#           start, stop, restart, status.
set -eu

ROOT=${EASYTIER_ROOT:-}
if [ -n "$ROOT" ]; then
    ROOT=${ROOT%/}
fi

if [ -z "$ROOT" ] && [ "$(id -u)" -ne 0 ]; then
    printf 'easytier: error: must be run as root\n' >&2
    exit 1
fi

PROG=$0
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DATA_DIR="${ROOT}/data/easytier"
BIN_DIR="${DATA_DIR}/bin"
CONFIG_FILE="${DATA_DIR}/config.toml"
EXAMPLE_FILE="${DATA_DIR}/config.toml.example"
PERSIST_UNIT="${DATA_DIR}/easytier.service"
STATE_DIR="${DATA_DIR}/state"
ENABLED_MARKER="${STATE_DIR}/enabled"
SYSTEMD_DIR="${ROOT}/etc/systemd/system"
UNIT_FILE="${SYSTEMD_DIR}/easytier.service"
TUN_DEVICE="${ROOT}/dev/net/tun"
SERVICE=easytier.service

BACKUP_DIR=""
WAS_ACTIVE=false

log() {
    printf 'easytier: %s\n' "$*"
}

die() {
    printf 'easytier: error: %s\n' "$*" >&2
    exit 1
}

require_systemctl() {
    command -v systemctl >/dev/null 2>&1 || die "systemctl is required"
}

service_active() {
    systemctl is-active --quiet "$SERVICE" >/dev/null 2>&1
}

remembered_enabled() {
    [ -f "$ENABLED_MARKER" ] && [ "$(cat "$ENABLED_MARKER" 2>/dev/null || true)" = "enabled" ]
}

service_enabled() {
    if remembered_enabled; then
        return 0
    fi
    systemctl is-enabled "$SERVICE" >/dev/null 2>&1
}

write_enabled_state() {
    mkdir -p "$STATE_DIR"
    tmp="${ENABLED_MARKER}.tmp.$$"
    printf '%s\n' "$1" > "$tmp"
    mv -f "$tmp" "$ENABLED_MARKER"
}

require_archive() {
    for rel in bin/easytier-core bin/easytier-cli easytier.service config.toml.example; do
        [ -f "$SCRIPT_DIR/$rel" ] || die "incomplete package: missing $rel"
    done
}

require_installed() {
    [ -x "$BIN_DIR/easytier-core" ] || die "not installed: $BIN_DIR/easytier-core is missing"
    [ -f "$UNIT_FILE" ] || die "not installed: $UNIT_FILE is missing; run repair or install"
}

validate_core() {
    if [ ! -x "$BIN_DIR/easytier-core" ]; then
        printf 'easytier: error: executable not found: %s\n' "$BIN_DIR/easytier-core" >&2
        return 1
    fi
    return 0
}

validate_config() {
    if [ ! -e "$CONFIG_FILE" ]; then
        printf 'easytier: error: configuration file not found: %s\n' "$CONFIG_FILE" >&2
        return 1
    fi
    if [ ! -f "$CONFIG_FILE" ]; then
        printf 'easytier: error: configuration is not a regular file: %s\n' "$CONFIG_FILE" >&2
        return 1
    fi
    if [ ! -r "$CONFIG_FILE" ]; then
        printf 'easytier: error: configuration file is not readable: %s\n' "$CONFIG_FILE" >&2
        return 1
    fi
    if [ ! -s "$CONFIG_FILE" ]; then
        printf 'easytier: error: configuration file is empty: %s\n' "$CONFIG_FILE" >&2
        return 1
    fi
    return 0
}

validate_tun() {
    if [ ! -e "$TUN_DEVICE" ]; then
        printf 'easytier: error: TUN device not found: %s\n' "$TUN_DEVICE" >&2
        return 1
    fi
    if [ ! -c "$TUN_DEVICE" ]; then
        printf 'easytier: error: TUN device is not a character device: %s\n' "$TUN_DEVICE" >&2
        return 1
    fi
    if [ ! -r "$TUN_DEVICE" ] || [ ! -w "$TUN_DEVICE" ]; then
        printf 'easytier: error: TUN device is not readable/writable: %s\n' "$TUN_DEVICE" >&2
        return 1
    fi
    return 0
}

validate_runtime() {
    validate_core || return 1
    validate_config || return 1
    if ! "$BIN_DIR/easytier-core" --check-config -c "$CONFIG_FILE" >/dev/null 2>&1; then
        printf 'easytier: error: configuration check failed for %s\n' "$CONFIG_FILE" >&2
        return 1
    fi
    validate_tun || return 1
    return 0
}

df_cp() {
    tmp="$2.tmp.$$"
    if ! cp "$1" "$tmp" || ! chmod "$3" "$tmp" || ! mv -f "$tmp" "$2"; then
        rm -f "$tmp"
        return 1
    fi
}

backup_one() {
    if [ -f "$1" ]; then
        cp -p "$1" "$2"
        : > "$2.existed"
    else
        rm -f "$2.existed"
    fi
}

restore_one() {
    if [ -f "$2.existed" ]; then
        cp -p "$2" "$1"
    else
        rm -f "$1"
    fi
}

backup_existing() {
    BACKUP_DIR=$(mktemp -d "${DATA_DIR}/.backup.XXXXXX") || die "cannot create rollback backup"
    backup_one "$BIN_DIR/easytier-core" "$BACKUP_DIR/core"
    backup_one "$BIN_DIR/easytier-cli" "$BACKUP_DIR/cli"
    backup_one "$UNIT_FILE" "$BACKUP_DIR/unit"
    backup_one "$PERSIST_UNIT" "$BACKUP_DIR/persist_unit"
    backup_one "$EXAMPLE_FILE" "$BACKUP_DIR/example"
    backup_one "$ENABLED_MARKER" "$BACKUP_DIR/enabled"
}

rollback() {
    if [ -n "$BACKUP_DIR" ] && [ -d "$BACKUP_DIR" ]; then
        restore_one "$BIN_DIR/easytier-core" "$BACKUP_DIR/core"
        restore_one "$BIN_DIR/easytier-cli" "$BACKUP_DIR/cli"
        restore_one "$UNIT_FILE" "$BACKUP_DIR/unit"
        restore_one "$PERSIST_UNIT" "$BACKUP_DIR/persist_unit"
        restore_one "$ENABLED_MARKER" "$BACKUP_DIR/enabled"
        restore_one "$EXAMPLE_FILE" "$BACKUP_DIR/example"
        rm -rf "$BACKUP_DIR"
        BACKUP_DIR=""
    else
        rm -f "$BIN_DIR/easytier-core" "$BIN_DIR/easytier-cli" "$UNIT_FILE" "$PERSIST_UNIT"
    fi
    systemctl daemon-reload >/dev/null 2>&1 || true
    if [ "$WAS_ACTIVE" = "true" ]; then
        systemctl restart "$SERVICE" >/dev/null 2>&1 || systemctl start "$SERVICE" >/dev/null 2>&1 || true
    fi
}

do_install() {
    mode=$1
    require_systemctl
    require_archive

    if [ "$mode" = "upgrade" ]; then
        if [ ! -x "$BIN_DIR/easytier-core" ] && [ ! -f "$PERSIST_UNIT" ]; then
            die "not installed; run install first"
        fi
    fi

    WAS_ACTIVE=false
    if service_active; then
        WAS_ACTIVE=true
    fi

    mkdir -p "$BIN_DIR" "$STATE_DIR" "$SYSTEMD_DIR"
    backup_existing
    trap 'rollback' EXIT

    df_cp "$SCRIPT_DIR/bin/easytier-core" "$BIN_DIR/easytier-core" 755
    df_cp "$SCRIPT_DIR/bin/easytier-cli" "$BIN_DIR/easytier-cli" 755
    df_cp "$SCRIPT_DIR/config.toml.example" "$DATA_DIR/config.toml.example" 644
    df_cp "$SCRIPT_DIR/easytier.service" "$UNIT_FILE" 644
    df_cp "$SCRIPT_DIR/easytier.service" "$PERSIST_UNIT" 644

    if ! systemctl daemon-reload; then
        trap - EXIT
        rollback
        die "systemctl daemon-reload failed; rollback complete"
    fi

    if service_enabled; then
        write_enabled_state enabled
    else
        write_enabled_state disabled
    fi

    if [ "$WAS_ACTIVE" = "true" ]; then
        if ! validate_runtime; then
            trap - EXIT
            rollback
            die "new installation failed validation; rollback complete"
        fi
        if ! systemctl restart "$SERVICE"; then
            trap - EXIT
            rollback
            die "failed to restart $SERVICE; rollback complete"
        fi
    fi

    trap - EXIT
    if [ -n "$BACKUP_DIR" ] && [ -d "$BACKUP_DIR" ]; then
        rm -rf "$BACKUP_DIR"
        BACKUP_DIR=""
    fi

    if [ "$mode" = "upgrade" ]; then
        log "upgraded EasyTier in $DATA_DIR"
    else
        log "installed EasyTier in $DATA_DIR"
    fi
    log "example configuration: $EXAMPLE_FILE"
    log "copy it to $CONFIG_FILE, edit it, then run: $SCRIPT_DIR/install.sh enable"
}

do_start() {
    require_systemctl
    require_installed
    if ! service_enabled; then
        die "not enabled; run install.sh enable first"
    fi
    validate_runtime || die "cannot start $SERVICE"
    systemctl start "$SERVICE" || die "failed to start $SERVICE"
    log "started $SERVICE"
}

do_stop() {
    require_systemctl
    systemctl stop "$SERVICE" || die "failed to stop $SERVICE"
    log "stopped $SERVICE"
}

do_restart() {
    require_systemctl
    require_installed
    if ! service_enabled; then
        die "not enabled; run install.sh enable first"
    fi
    validate_runtime || die "cannot restart $SERVICE"
    systemctl restart "$SERVICE" || die "failed to restart $SERVICE"
    log "restarted $SERVICE"
}

do_status() {
    require_systemctl
    systemctl status "$SERVICE"
}

do_enable() {
    require_systemctl
    require_installed
    validate_config || die "cannot enable $SERVICE"
    systemctl enable "$SERVICE" || die "failed to enable $SERVICE"
    write_enabled_state enabled
    log "enabled $SERVICE at boot"
}

do_disable() {
    require_systemctl
    if service_active; then
        do_stop
    fi
    systemctl disable "$SERVICE" || die "failed to disable $SERVICE"
    write_enabled_state disabled
    log "disabled $SERVICE at boot"
}

do_repair() {
    require_systemctl
    [ -x "$BIN_DIR/easytier-core" ] || die "not installed: $BIN_DIR/easytier-core is missing"
    [ -f "$CONFIG_FILE" ] || die "not installed: $CONFIG_FILE is missing"

    mkdir -p "$SYSTEMD_DIR"
    if [ -f "$PERSIST_UNIT" ]; then
        unit_source=$PERSIST_UNIT
    elif [ -f "$SCRIPT_DIR/easytier.service" ]; then
        df_cp "$SCRIPT_DIR/easytier.service" "$PERSIST_UNIT" 644
        unit_source=$PERSIST_UNIT
    else
        die "cannot repair: persistent service unit is missing"
    fi

    df_cp "$unit_source" "$UNIT_FILE" 644
    systemctl daemon-reload || die "systemctl daemon-reload failed"

    if remembered_enabled || service_enabled; then
        systemctl enable "$SERVICE" || die "failed to restore boot enablement for $SERVICE"
        write_enabled_state enabled
        log "restored $UNIT_FILE and boot enablement"
    else
        write_enabled_state disabled
        log "restored $UNIT_FILE"
    fi
    [ -e "$TUN_DEVICE" ] || log "warning: TUN device $TUN_DEVICE is not available yet"
}

do_uninstall() {
    require_systemctl
    if service_active; then
        do_stop
    fi
    if service_enabled; then
        systemctl disable "$SERVICE" || die "failed to disable $SERVICE"
    fi
    rm -f "$UNIT_FILE" "$PERSIST_UNIT"
    rm -f "$BIN_DIR/easytier-core" "$BIN_DIR/easytier-cli" "$ENABLED_MARKER" "$EXAMPLE_FILE"
    rmdir --ignore-fail-on-non-empty "$BIN_DIR" "$STATE_DIR" 2>/dev/null || true
    systemctl daemon-reload || die "systemctl daemon-reload failed"
    log "uninstalled EasyTier; kept $CONFIG_FILE and other data in $DATA_DIR"
}

command=${1:-install}
case "$command" in
    install) do_install install ;;
    upgrade) do_install upgrade ;;
    uninstall) do_uninstall ;;
    repair) do_repair ;;
    enable) do_enable ;;
    disable) do_disable ;;
    start) do_start ;;
    stop) do_stop ;;
    restart) do_restart ;;
    status) do_status ;;
    -h|--help|help)
        printf 'Usage: %s {install|upgrade|uninstall|repair|enable|disable|start|stop|restart|status}\n' "$PROG"
        ;;
    *)
        die "unknown command: $command"
        ;;
esac
