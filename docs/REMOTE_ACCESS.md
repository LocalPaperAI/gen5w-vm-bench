# Remote Access & Native Metal VNC Viewer

All remote access to the test bench runs exclusively over **key-authenticated SSH** — the KVM host never exposes VNC (`5900`) or `panel.py` (`8765`) on the LAN.

---

## 1. Passwordless SSH Keys & ControlMaster

Both the MCP server and the native VNC viewer use `BatchMode=yes` (non-interactive SSH), so set up Ed25519 key authentication once from your Mac/client:

```bash
ssh-keygen -t ed25519 -C "gen5w-bench"   # skip if you already have ~/.ssh/id_ed25519
ssh-copy-id vmuser@192.168.1.50
```

Verify passwordless non-interactive login:

```bash
ssh -o BatchMode=yes vmuser@192.168.1.50 'echo ok'
```

Optional `~/.ssh/config` entry for quick manual shells:

```sshconfig
Host gen5w-host
    HostName 192.168.1.50
    User vmuser
    Port 22
    IdentityFile ~/.ssh/id_ed25519
    ControlMaster auto
    ControlPath /tmp/ssh-mux-%r@%h:%p
    ControlPersist 180
    ServerAliveInterval 30
```

> **Note:** `mcp/gen5w_mcp_server.py` maintains its own dedicated ControlMaster socket (`/tmp/gen5w-mcp-mux-<uid>`, `ControlPersist=180`, `Compression=no`) automatically — you do not need `~/.ssh/config` for the MCP server to multiplex.

---

## 2. Native macOS SDL3 (Metal) VNC Viewer

Why use `client/vm_display_sdl.c` instead of opening `panel.py` in a browser?
- `panel.py` in a browser polls PNG snapshots over HTTP (~2–5 FPS) and feels sluggish for swiping or dragging QML lists.
- `vm_display_sdl.c` connects directly to QEMU's built-in **RFB 3.8 VNC server** (`Zlib` + `CopyRect` + `Raw` encodings, `TCP_NODELAY`) and renders onto a hardware-accelerated **Metal** texture (`SDL3`), giving smooth **30+ FPS** incremental updates and instant real-time touch drag — paired with a clean high-contrast hardware-key dock along the bottom!

### Prerequisites (macOS)

```bash
brew install sdl3 pkg-config
```

*(Also compiles cleanly on Linux with `libsdl3-dev`, `zlib1g-dev`, and `pkg-config`; on Linux the `SHOT` button saves PNGs to `$VM_SHOT_DIR` or `~/Desktop` and gracefully skips macOS `osascript` clipboard copy.)*

### Launch

```bash
cd gen5w-vm-bench
cp .env.example .env
# Edit .env and set VM_BENCH_HOST=vmuser@<your-kvm-host-ip>
./client/vm_display.sh
```

Or pass the host directly on the command line:

```bash
./client/vm_display.sh vmuser@192.168.1.50
```

What `vm_display.sh` does automatically:
1. Compiles `client/vm_display_sdl.c` → `client/build/vm_display_sdl` (only recompiles if the C source changed).
2. Checks whether local ports `15900` (VNC) and `8765` (`panel.py`) are already forwarded; opens an optimized SSH tunnel (`Compression=no`, AES-GCM / ChaCha20) for any missing ports and tears it down cleanly on exit.
3. Launches the native Metal window (`127.0.0.1:15900` for display + touch, `127.0.0.1:8765` for hardware keys & MCU controls).

### Controls, Hardware Bar & Shortcuts

| Action | Mouse / Bar Button | Keyboard Shortcut |
|---|---|---|
| Touch tap / swipe / drag | Click & drag anywhere on the 1920×720 display | — |
| Home | `HOME` | `H` or `Esc` |
| Map | `MAP` | `M` |
| Navigation | `NAV` | `N` |
| Radio | `RADIO` | `R` |
| Media | `MEDIA` | `E` |
| Setup / Settings | `SETUP` | `S` |
| Seek Prev / Next | `<<` / `>>` | — |
| Ignition On / Off | `IGN ON` / `IGN OFF` | — |
| Warm MCU Reset | `RESET` | — |
| **Save PNG + Copy to Clipboard** | **`SHOT`** | **`P`** |

Customize screenshot destination via `VM_SHOT_DIR`:

```bash
VM_SHOT_DIR=~/Pictures/gen5w ./client/vm_display.sh
```

### Fallback Viewer (`client/vm_display.py`)

If you don't want to install SDL3, you can run the lightweight Python/Tkinter fallback over an SSH forward of port `8765`:

```bash
ssh -N -L 8765:127.0.0.1:8765 vmuser@192.168.1.50 &
python3 client/vm_display.py
```

*(Requires `python3 -m pip install pillow` and Tk support.)*

---

## 3. Access Outside Your LAN (Tailscale / WireGuard)

Because every tool (`gen5w_mcp_server.py`, `vm_display.sh`, `ssh`) connects via a single SSH address (`GEN5W_VM_HOST` / `VM_BENCH_HOST`), working away from home requires zero port forwarding on your router:

1. Install **Tailscale** (or WireGuard) on both your Linux KVM host and your laptop.
2. Point your config at the host's Tailscale IP or MagicDNS name:
   ```env
   GEN5W_VM_HOST=vmuser@gen5w-host.tailnet-name.ts.net
   VM_BENCH_HOST=vmuser@gen5w-host.tailnet-name.ts.net
   ```
3. Both the 18-tool MCP server and the 30+ FPS Metal VNC viewer work identically from anywhere.

---

## 4. Waking a Sleeping KVM Host (Wake-on-LAN)

On the same LAN, wake the Linux box before starting the VM:

```bash
WOL_MAC=00:11:22:33:44:55 ./host/wake-host.sh
# Wait ~15-30s for Linux to boot, then start the VM:
ssh vmuser@192.168.1.50 'sudo -n /usr/local/sbin/gen5w-vm-ctl start --profile car --unece 1'
```

---

## 5. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `VNC auth failed` or blank screen in Metal viewer | VNC not enabled when QEMU started, or local port `15900` already occupied | Restart via `sudo -n /usr/local/sbin/gen5w-vm-ctl restart` (passes `VNC=127.0.0.1:0`), or set `VM_VNC_PORT=15901` |
| `sudo: a password is required` over SSH | Host sudoers rule missing or `tools/*.sh` unpatched | Re-run `./host/install-host.sh ~/ioniq5-gen5w_l-vm` on the KVM host |
| `Permission denied` on `run/qmp.sock` or `run/dev.img` | VM was started manually with raw `sudo ./start.sh` instead of `gen5w-vm-ctl` | Run `sudo -n /usr/local/sbin/gen5w-vm-ctl fix-perms` |
| Home Screen missing icons / broken theme | `/navi` partition not built | Copy `new_gui/` to `firmware/new_gui/` and run `./scripts/build_navi.sh` |
| `pkg-config: sdl3 not found` on macOS | Homebrew SDL3 not installed or `PKG_CONFIG_PATH` not exported | `brew install sdl3 pkg-config` |
