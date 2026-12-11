#!/usr/bin/env bash
# One-command Linux KVM host setup for gen5w-vm-bench.
# Applies the upstream non-root socket + VNC + new_gui patch to CloudPapi/ioniq5-gen5w_l-vm,
# installs tools/mcp_helper.py, and configures /usr/local/sbin/gen5w-vm-ctl + least-privilege sudoers.
#
# Usage:
#   ./host/install-host.sh [/path/to/ioniq5-gen5w_l-vm]
set -euo pipefail

BENCH_DIR="$(cd -- "$(dirname -- "$0")/.." && pwd)"
VM_ROOT="${1:-$HOME/ioniq5-gen5w_l-vm}"
VM_USER="${SUDO_USER:-$USER}"

[[ -d "$VM_ROOT/tools" && -x "$VM_ROOT/start.sh" ]] || {
    echo "ERROR: $VM_ROOT does not look like a CloudPapi/ioniq5-gen5w_l-vm checkout." >&2
    echo "Clone it first: git clone https://github.com/CloudPapi/ioniq5-gen5w_l-vm \"$VM_ROOT\"" >&2
    exit 1
}

echo "[1/5] Checking KVM + Python dependencies..."
if [[ ! -e /dev/kvm ]]; then
    echo "WARNING: /dev/kvm not found — enable Intel VT-x / AMD-V in BIOS for fast emulation!" >&2
fi
python3 -c "import PIL" 2>/dev/null || {
    echo "NOTE: Pillow (python3-pil) is recommended for fast JPEG/grid screenshots (sudo apt install python3-pil)." >&2
}

echo "[2/5] Applying upstream-bench.patch (VNC, rootless sockets, new_gui-only /navi)..."
if git -C "$VM_ROOT" apply --check "$BENCH_DIR/patches/upstream-bench.patch" 2>/dev/null; then
    git -C "$VM_ROOT" apply "$BENCH_DIR/patches/upstream-bench.patch"
    echo "      Patch applied cleanly."
elif git -C "$VM_ROOT" apply --reverse --check "$BENCH_DIR/patches/upstream-bench.patch" 2>/dev/null; then
    echo "      Patch already applied (skipping)."
else
    echo "WARNING: upstream-bench.patch did not apply cleanly (upstream may have changed)." >&2
    echo "         Inspect patches/upstream-bench.patch and apply manually if needed." >&2
fi

echo "[3/5] Installing tools/mcp_helper.py..."
install -m 0755 "$BENCH_DIR/host/mcp_helper.py" "$VM_ROOT/tools/mcp_helper.py"

echo "[4/5] Installing /usr/local/sbin/gen5w-vm-ctl and /etc/gen5w-vm-ctl.conf (requires sudo)..."
sudo install -o root -g root -m 0755 "$BENCH_DIR/host/gen5w-vm-ctl.sh" /usr/local/sbin/gen5w-vm-ctl
printf 'VM_USER="%s"\nVM_ROOT="%s"\n' "$VM_USER" "$VM_ROOT" | \
    sudo tee /etc/gen5w-vm-ctl.conf >/dev/null
sudo chown root:root /etc/gen5w-vm-ctl.conf
sudo chmod 0644 /etc/gen5w-vm-ctl.conf

echo "[5/5] Installing least-privilege /etc/sudoers.d/gen5w-vm-ctl..."
TMP_SUDO="$(mktemp)"
trap 'rm -f "$TMP_SUDO"' EXIT
printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/gen5w-vm-ctl\n' "$VM_USER" > "$TMP_SUDO"
sudo visudo -cf "$TMP_SUDO"
sudo install -o root -g root -m 0440 "$TMP_SUDO" /etc/sudoers.d/gen5w-vm-ctl

echo ""
echo "Host setup complete!"
echo "  Test lifecycle controller:  sudo -n /usr/local/sbin/gen5w-vm-ctl start --profile car --unece 1"
echo "  Check MCP helper status:    cd \"$VM_ROOT\" && python3 tools/mcp_helper.py status"
