#!/usr/bin/env bash
# One-command Linux KVM host setup for gen5w-vm-bench.
# Installs /usr/local/sbin/gen5w-vm-ctl, root-owned /etc/gen5w-vm-ctl.conf, and
# validated least-privilege /etc/sudoers.d/gen5w-vm-ctl for passwordless VM lifecycle control.
#
# Usage:
#   ./host/install-host.sh [/path/to/gen5w-vm-bench]
set -euo pipefail

BENCH_DIR="$(cd -- "$(dirname -- "$0")/.." && pwd)"
VM_ROOT="${1:-$BENCH_DIR}"
VM_USER="${SUDO_USER:-$USER}"

[[ -d "$VM_ROOT/tools" && -x "$VM_ROOT/start.sh" ]] || {
    echo "ERROR: $VM_ROOT does not look like a gen5w-vm-bench checkout (missing tools/ or start.sh)." >&2
    exit 1
}

echo "[1/3] Checking KVM + Python dependencies..."
if [[ ! -e /dev/kvm ]]; then
    echo "WARNING: /dev/kvm not found — enable Intel VT-x / AMD-V in BIOS for fast emulation!" >&2
fi
python3 -c "import PIL" 2>/dev/null || {
    echo "NOTE: Pillow (python3-pil) is recommended for fast JPEG/grid screenshots (sudo apt install python3-pil)." >&2
}

echo "[2/3] Installing /usr/local/sbin/gen5w-vm-ctl and /etc/gen5w-vm-ctl.conf (requires sudo)..."
sudo install -o root -g root -m 0755 "$BENCH_DIR/host/gen5w-vm-ctl.sh" /usr/local/sbin/gen5w-vm-ctl
printf 'VM_USER="%s"\nVM_ROOT="%s"\n' "$VM_USER" "$VM_ROOT" | \
    sudo tee /etc/gen5w-vm-ctl.conf >/dev/null
sudo chown root:root /etc/gen5w-vm-ctl.conf
sudo chmod 0644 /etc/gen5w-vm-ctl.conf

echo "[3/3] Installing least-privilege /etc/sudoers.d/gen5w-vm-ctl..."
TMP_SUDO="$(mktemp)"
trap 'rm -f "$TMP_SUDO"' EXIT
printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/gen5w-vm-ctl\n' "$VM_USER" > "$TMP_SUDO"
sudo visudo -cf "$TMP_SUDO"
sudo install -o root -g root -m 0440 "$TMP_SUDO" /etc/sudoers.d/gen5w-vm-ctl

echo ""
echo "Host setup complete!"
echo "  1. Place your car's firmware in $VM_ROOT/firmware/ (rootfs.tar.gz + new_gui/)"
echo "  2. Run: cd \"$VM_ROOT\" && ./scripts/check_firmware.sh && make"
echo "  3. Start headless VM: sudo -n /usr/local/sbin/gen5w-vm-ctl start --unece 1"
echo "  4. Check status:      cd \"$VM_ROOT\" && python3 tools/mcp_helper.py status"
