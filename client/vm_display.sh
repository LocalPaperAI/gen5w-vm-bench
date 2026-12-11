#!/usr/bin/env bash
# Native macOS SDL3 (Metal) high-FPS VNC viewer + high-contrast hardware key bar
# for a remote Gen5W VM test bench.
#
# Usage:
#   VM_BENCH_HOST=vmuser@192.168.1.50 ./client/vm_display.sh
#   ./client/vm_display.sh vmuser@192.168.1.50
#   (or set VM_BENCH_HOST in ./.env)
set -euo pipefail

DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(cd -- "$DIR/.." && pwd)"

if [[ -f "$REPO_ROOT/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "$REPO_ROOT/.env"
    set +a
fi

HOST="${1:-${VM_BENCH_HOST:-${GEN5W_VM_HOST:-}}}"
if [[ -z "$HOST" ]]; then
    echo "ERROR: Set VM_BENCH_HOST (or pass user@host as \$1, or copy .env.example to .env)." >&2
    echo "Example: $0 vmuser@192.168.1.50" >&2
    exit 1
fi

SSH_PORT="${VM_SSH_PORT:-${GEN5W_VM_PORT:-22}}"
VNC_LOCAL_PORT="${VM_VNC_PORT:-15900}"
VNC_REMOTE_PORT="${VM_VNC_REMOTE_PORT:-5900}"
PANEL_PORT="${VM_PANEL_PORT:-8765}"
BIN="$DIR/build/vm_display_sdl"
SRC="$DIR/vm_display_sdl.c"

mkdir -p "$DIR/build"
if [[ ! -x "$BIN" || "$SRC" -nt "$BIN" ]]; then
    echo ">> compiling native SDL3 (Metal) viewer…" >&2
    command -v pkg-config >/dev/null 2>&1 || { echo "ERROR: pkg-config not found (brew install pkg-config sdl3)" >&2; exit 1; }
    pkg-config --exists sdl3 || { echo "ERROR: sdl3 not found (brew install sdl3)" >&2; exit 1; }
    # shellcheck disable=SC2046
    cc -std=c11 -O2 -Wall -Wextra -Wno-unused-parameter \
        "$SRC" $(pkg-config --cflags --libs sdl3) -lz -lpthread -o "$BIN"
fi

# Forward any missing ports (local 15900 -> remote VNC 5900, panel 8765 -> 8765)
FWD=()
nc -z 127.0.0.1 "$VNC_LOCAL_PORT" >/dev/null 2>&1 || FWD+=(-L "${VNC_LOCAL_PORT}:127.0.0.1:${VNC_REMOTE_PORT}")
nc -z 127.0.0.1 "$PANEL_PORT"     >/dev/null 2>&1 || FWD+=(-L "${PANEL_PORT}:127.0.0.1:${PANEL_PORT}")

TUNNEL_PID=""
if (( ${#FWD[@]} > 0 )); then
    ssh -p "$SSH_PORT" -o BatchMode=yes -o ExitOnForwardFailure=yes -o Compression=no \
        -o Ciphers=aes128-gcm@openssh.com,aes128-ctr,chacha20-poly1305@openssh.com \
        -N "${FWD[@]}" "$HOST" &
    TUNNEL_PID=$!
    trap '[ -n "$TUNNEL_PID" ] && kill "$TUNNEL_PID" 2>/dev/null || true' EXIT
    for _ in $(seq 1 30); do
        nc -z 127.0.0.1 "$VNC_LOCAL_PORT" >/dev/null 2>&1 && break
        sleep 0.15
    done
fi

exec "$BIN" 127.0.0.1 "$VNC_LOCAL_PORT" 127.0.0.1 "$PANEL_PORT"
