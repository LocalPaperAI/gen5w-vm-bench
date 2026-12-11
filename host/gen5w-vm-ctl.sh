#!/usr/bin/env bash
# Locked-down VM lifecycle controller installed at /usr/local/sbin/gen5w-vm-ctl (root:root 0755).
# Reads its target user and VM directory from root-owned /etc/gen5w-vm-ctl.conf so a non-root
# caller granted NOPASSWD access to ONLY this binary cannot redirect paths via environment variables.
set -euo pipefail

CONF="/etc/gen5w-vm-ctl.conf"
VM_USER=""
VM_ROOT=""
if [[ -r "$CONF" ]]; then
    # shellcheck disable=SC1090
    source "$CONF"
fi
VM_USER="${VM_USER:-${SUDO_USER:-}}"
VM_ROOT="${VM_ROOT:-/home/${VM_USER}/ioniq5-gen5w_l-vm}"

[[ -n "$VM_USER" && -d "$VM_ROOT" ]] || {
    echo "!! Configure VM_USER and VM_ROOT in $CONF (run host/install-host.sh)" >&2
    exit 1
}

RUN="$VM_ROOT/run"
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

die() { echo "!! $*" >&2; exit 1; }

qemu_pid() {
    pgrep -f "qemu-system-x86_64 .*${RUN}/qmp\.sock" | head -n1 || true
}

panel_pid() {
    pgrep -f "python3 tools/panel\.py" | head -n1 || true
}

fix_perms() {
    shopt -s nullglob
    local files=("$RUN"/*.sock "$RUN/dev.img")
    shopt -u nullglob
    if (( ${#files[@]} > 0 )); then
        chown "$VM_USER:$VM_USER" "${files[@]}" 2>/dev/null || true
        chmod 660 "${files[@]}" 2>/dev/null || true
    fi
}

ensure_panel() {
    local pp
    pp="$(panel_pid)"
    if [[ -z "$pp" ]]; then
        cd "$VM_ROOT"
        setsid python3 tools/panel.py > "$RUN/panel.log" 2>&1 </dev/null &
        sleep 1
        pp="$(panel_pid)"
    fi
    echo "$pp"
}

do_stop() {
    local qp
    qp="$(qemu_pid)"
    if [[ -n "$qp" ]]; then
        kill "$qp" 2>/dev/null || true
        for _ in $(seq 1 25); do
            kill -0 "$qp" 2>/dev/null || break
            sleep 0.2
        done
        kill -9 "$qp" 2>/dev/null || true
    fi
    # Stop helpers belonging to this RUN directory
    pkill -f "mcu/mcu_emu\.py.*--run ${RUN}( |$)" 2>/dev/null || true
    pkill -f "tools/gps_feed\.py.*--run ${RUN}( |$)" 2>/dev/null || true
    pkill -f "tools/canbridge\.py serve.*--run ${RUN}( |$)" 2>/dev/null || true
    sleep 0.5
    "$VM_ROOT/scripts/compose_emmc.sh" down >/dev/null 2>&1 || true
    echo '{"ok":true,"action":"stop","running":false}'
}

do_start() {
    local fresh=0 unece="" navi=1 profile="car" mods="" vnc="127.0.0.1:0"
    while (( $# > 0 )); do
        case "$1" in
            --fresh)     fresh=1; shift ;;
            --no-navi)   navi=0; shift ;;
            --unece)     [[ "${2:-}" =~ ^[01]$ ]] || die "invalid --unece"; unece="$2"; shift 2 ;;
            --profile)   [[ "${2:-}" =~ ^[A-Za-z0-9._-]*$ ]] || die "invalid --profile"; profile="$2"; shift 2 ;;
            --mods)      [[ "${2:-}" =~ ^[A-Za-z0-9._\ -]*$ ]] || die "invalid --mods"; mods="$2"; shift 2 ;;
            --vnc)       [[ "${2:-}" =~ ^127\.0\.0\.1:[0-9]+$ ]] || die "invalid --vnc"; vnc="$2"; shift 2 ;;
            *)           die "unknown start option: $1" ;;
        esac
    done

    mkdir -p "$RUN"
    chown "$VM_USER:$VM_USER" "$RUN" 2>/dev/null || true

    local qp pp
    qp="$(qemu_pid)"
    if [[ -n "$qp" ]]; then
        fix_perms
        pp="$(ensure_panel)"
        printf '{"ok":true,"action":"start","already_running":true,"qemu_pid":%s,"panel_pid":%s}\n' "${qp:-null}" "${pp:-null}"
        return 0
    fi

    cd "$VM_ROOT"
    local env_args=(HEADLESS=1 "VNC=$vnc" "NAVI=$navi" "FRESH=$fresh")
    [[ -n "$profile" ]] && env_args+=("PROFILE=$profile")
    [[ -n "$unece" ]]   && env_args+=("UNECE=$unece")
    [[ -n "$mods" ]]    && env_args+=("MODS=$mods")

    setsid env "${env_args[@]}" "$VM_ROOT/start.sh" > "$RUN/vm-bench.log" 2>&1 </dev/null &

    # Wait for QEMU + core runtime sockets to come up
    local ready=0
    for _ in $(seq 1 60); do
        qp="$(qemu_pid)"
        if [[ -n "$qp" && -S "$RUN/qmp.sock" && -S "$RUN/sh.sock" && -S "$RUN/mcu-ctl.sock" && -f "$RUN/dev.img" ]]; then
            ready=1
            break
        fi
        sleep 0.25
    done
    sleep 0.5
    fix_perms
    pp="$(ensure_panel)"
    qp="$(qemu_pid)"

    if [[ -z "$qp" ]]; then
        local tail_log
        tail_log="$(tail -n 20 "$RUN/vm-bench.log" 2>/dev/null || true)"
        die "QEMU failed to start. vm-bench.log:\n$tail_log"
    fi
    printf '{"ok":true,"action":"start","already_running":false,"sockets_ready":%s,"qemu_pid":%s,"panel_pid":%s}\n' \
        "$([ "$ready" = 1 ] && echo true || echo false)" "${qp:-null}" "${pp:-null}"
}

cmd="${1:-}"
shift || true
case "$cmd" in
    start)       do_start "$@" ;;
    stop)        do_stop ;;
    restart)     do_stop >/dev/null; do_start "$@" ;;
    fix-perms)   fix_perms; echo '{"ok":true,"action":"fix-perms"}' ;;
    panel-stop)  pkill -f "python3 tools/panel\.py" 2>/dev/null || true; echo '{"ok":true,"action":"panel-stop"}' ;;
    panel-start) pp="$(ensure_panel)"; printf '{"ok":true,"action":"panel-start","panel_pid":%s}\n' "${pp:-null}" ;;
    *)           die "usage: $0 start|stop|restart|fix-perms|panel-start|panel-stop [opts]" ;;
esac
