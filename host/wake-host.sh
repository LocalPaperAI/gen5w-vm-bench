#!/usr/bin/env bash
# Send a Wake-on-LAN magic packet to wake a sleeping/powered-off Linux KVM host.
# Usage: WOL_MAC=00:11:22:33:44:55 ./host/wake-host.sh [MAC] [BROADCAST_IP]
set -euo pipefail

DIR="$(cd -- "$(dirname -- "$0")/.." && pwd)"
if [[ -f "$DIR/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "$DIR/.env"
    set +a
fi

MAC="${1:-${WOL_MAC:-}}"
BCAST="${2:-${WOL_BROADCAST:-255.255.255.255}}"

[[ -n "$MAC" ]] || {
    echo "Usage: WOL_MAC=aa:bb:cc:dd:ee:ff $0 [MAC] [BROADCAST_IP]" >&2
    exit 1
}

python3 - "$MAC" "$BCAST" <<'PY'
import socket, sys

mac_clean = sys.argv[1].replace(":", "").replace("-", "").strip()
if len(mac_clean) != 12:
    sys.exit(f"Invalid MAC address: {sys.argv[1]}")
pkt = b"\xff" * 6 + bytes.fromhex(mac_clean) * 16
bcast = sys.argv[2]

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
for port in (7, 9):
    s.sendto(pkt, (bcast, port))
s.close()
print(f"Sent Wake-on-LAN magic packet to {sys.argv[1]} via {bcast} (UDP 7 & 9)")
PY
