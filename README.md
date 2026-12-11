<div align="center">

# gen5w-vm-bench

**Headless Linux KVM host layer, 18-tool AI MCP server, and hardware-accelerated macOS SDL3 Metal VNC viewer for Hyundai / Kia Gen5W_L head-unit emulation**

[![Platform](https://img.shields.io/badge/host-Linux%20x86__64%20KVM-0969da?style=flat-square)](docs/HOST_SETUP.md)
[![Client](https://img.shields.io/badge/viewer-macOS%20SDL3%20Metal%20VNC-6f42c1?style=flat-square)](docs/REMOTE_ACCESS.md)
[![MCP](https://img.shields.io/badge/MCP-18%20tools%20%7C%20~160ms%20shots-2ea44f?style=flat-square)](docs/MCP_SETUP.md)
[![Upstream](https://img.shields.io/badge/built%20for-CloudPapi%2Fioniq5--gen5w__l--vm-informational?style=flat-square)](https://github.com/CloudPapi/ioniq5-gen5w_l-vm)
[![License](https://img.shields.io/badge/license-GPL--3.0--or--later-blue?style=flat-square)](LICENSE)

*Turn an x86-64 Linux mini-PC / homelab server into a zero-friction, agent-drivable Hyundai / Kia Gen5W_L head-unit test bench — accessible from macOS/Linux at 30+ FPS over SSH with full touchscreen, hardware keys, CAN/MCU control, and live AI agent tooling.*

[How It Works](#how-it-works) · [Quick Start](#quick-start) · [MCP Tool Catalog](#mcp-tool-catalog-18-tools) · [Native Metal VNC Viewer](#native-sdl3-metal-vnc-viewer) · [Docs](#documentation) · [Security Model](#security--privacy-model)

</div>

---

> [!IMPORTANT]
> **Built on [CloudPapi](https://github.com/CloudPapi)'s underlying Gen5W_L VM ([CloudPapi/ioniq5-gen5w_l-vm](https://github.com/CloudPapi/ioniq5-gen5w_l-vm)).**
> Full credit for the underlying Hyundai/Kia Gen5W_L QEMU/KVM emulator, patched kernel, Mesa software GL/Wayland stack, virtual microcontroller (`mcu_emu.py`), `vmsh.py`, CAN bridge, and `panel.py` goes to **[CloudPapi](https://github.com/CloudPapi)**.
>
> **No OEM firmware, eMMC images, or upstream emulator files are included in this repository.** `gen5w-vm-bench` only adds the headless remote-host wrapper, 18-tool MCP server, and native SDL3 Metal VNC viewer on top of CloudPapi's VM. You must supply your own legally obtained Gen5W_L firmware dump on your Linux KVM host.

---

## Why This Exists

Running a Gen5W_L head-unit VM directly on Apple Silicon (or any non-x86 laptop) is painfully slow without x86-64 KVM, while running it headlessly on a remote x86-64 Linux server via a browser canvas introduces lag, manual `sudo` password prompts, and friction for both humans and AI coding agents.

`gen5w-vm-bench` solves all four problems in one lightweight, zero-bloat stack:

1. **Non-root remote orchestration ([host/gen5w-vm-ctl.sh](host/gen5w-vm-ctl.sh) + [patches/upstream-bench.patch](patches/upstream-bench.patch))** — locks privileged VM lifecycle (`start`, `stop`, `restart`) behind one root-owned `/usr/local/sbin/gen5w-vm-ctl` binary with least-privilege `sudoers`, enables QEMU VNC on loopback (`127.0.0.1:5900`), and chowns runtime sockets (`660`) so `guest.sh`, `push.sh`, `pull.sh`, `mcuctl.sh`, and `checkpoint.sh` run passwordlessly over non-interactive SSH.
2. **Native hardware-accelerated SDL3 Metal VNC viewer ([client/vm_display_sdl.c](client/vm_display_sdl.c) + [client/vm_display.sh](client/vm_display.sh))** — pure C11 RFB 3.8 client (`Zlib` + `CopyRect` + `Raw`) over an automatic SSH tunnel. Delivers smooth 30+ FPS incremental updates at 1920×720, crisp aspect-locked touch & swipe mapping, a high-contrast faceplate hardware-key bar (`HOME`, `MAP`, `NAV`, `RADIO`, `MEDIA`, `SETUP`, `<<`, `>>`, `IGN ON`, `IGN OFF`, `RESET`), and a one-click **`SHOT`** button (saves PNG + copies straight to the macOS clipboard for instant `Cmd+V`).
3. **18-tool zero-dependency MCP server ([mcp/gen5w_mcp_server.py](mcp/gen5w_mcp_server.py) + [host/mcp_helper.py](host/mcp_helper.py))** — lets AI agents (Antigravity, Claude Code, Cursor, Codex CLI) boot/reboot the VM, capture `~160 ms` inline screenshots with optional pixel coordinate grids & crops, batch multi-step UI tests in one round-trip (`vm_sequence`), push/pull files with automatic Smack floor labeling (`_`), inject virtual CAN/MCU events, save/restore QEMU checkpoints, and statically inspect the offline rootfs & ELF binaries even while the VM is stopped.
4. **Theme-only `/navi` builder patch** — adds `firmware/new_gui/` support to `scripts/build_navi.sh` so Home Screen icons and themes load cleanly even without staging a full 20+ GB `/navi` map image.

---

## How It Works

```mermaid
flowchart LR
  subgraph Dev["Developer Machine (macOS / Linux)"]
    agent["AI Agent / IDE<br/>(Antigravity · Claude · Cursor)"]
    mcp["gen5w_mcp_server.py<br/>(stdio JSON-RPC MCP)"]
    sdl["vm_display_sdl (C11 / SDL3 Metal)<br/>30+ FPS VNC · HW Keys · SHOT"]
  end

  subgraph SSH["Encrypted SSH Transport"]
    mux["Persistent SSH ControlMaster<br/>(zero handshake overhead)"]
    tun["SSH Port Forwards<br/>:15900 → :5900 (VNC)<br/>:8765 → :8765 (panel.py)"]
  end

  subgraph Host["Remote Linux x86-64 KVM Host"]
    ctl["/usr/local/sbin/gen5w-vm-ctl<br/>(root-owned, single sudoers entry)"]
    helper["tools/mcp_helper.py<br/>(persistent QMP + /dev/shm)"]
    panel["tools/panel.py<br/>(HTTP :8765 API)"]
    rootfs["build/rootfs-ro/ & firmware/new_gui/<br/>(offline read-only analysis)"]
    subgraph QEMU["QEMU / KVM (Gen5W_L x86-64 Guest)"]
      qmp["qmp.sock<br/>(screendump · touch · checkpoints)"]
      vnc["VNC 127.0.0.1:5900<br/>(RFB 3.8 Zlib/CopyRect)"]
      vmsh["sh.sock (vmsh.py)<br/>(Smack Privileged guest shell)"]
      devx["dev.img (O_DIRECT virtio)<br/>(fast push / pull disk)"]
      mcu["mcu-ctl.sock & canbus.sock<br/>(virtual MCU + SocketCAN can0)"]
    end
  end

  agent <-->|"MCP stdio"| mcp
  mcp <--> mux
  sdl <--> tun
  mux <--> helper
  mux -.->|"sudo -n"| ctl
  tun <--> vnc
  tun <--> panel
  helper <--> qmp
  helper <--> vmsh
  helper <--> devx
  helper <--> mcu
  helper -.->|"works offline"| rootfs
  panel <--> qmp
  panel <--> mcu
  ctl --> QEMU
```

For the full socket-by-socket breakdown, Smack enforcement details, and `/dev/shm` screenshot pipeline, see **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

---

## Quick Start

### 1. Create the Linux x86-64 KVM VM & extract your firmware

Follow **[docs/HOST_SETUP.md](docs/HOST_SETUP.md)** for the full step-by-step walkthrough (BIOS VT-x/AMD-V, Docker/QEMU/KVM packages, extracting `firmware/rootfs.tar.gz` + `firmware/new_gui/`, running `make` to build the kernel/Mesa/17-partition eMMC, unpacking `build/rootfs-ro/` for offline MCP analysis, and first-boot User Mode setup):

```bash
# On the Linux x86-64 KVM host:
git clone https://github.com/CloudPapi/ioniq5-gen5w_l-vm.git ~/ioniq5-gen5w_l-vm
git clone https://github.com/LocalPaperAI/gen5w-vm-bench.git ~/gen5w-vm-bench
cd ~/gen5w-vm-bench && ./host/install-host.sh ~/ioniq5-gen5w_l-vm

# Stage your firmware/rootfs.tar.gz (+ firmware/new_gui/ for icons & themes), then:
cd ~/ioniq5-gen5w_l-vm
./scripts/check_firmware.sh
make

# Unpack read-only rootfs mirror for offline MCP analysis (works even while VM is stopped):
mkdir -p build/rootfs-ro
tar -xzf firmware/rootfs.tar.gz -C build/rootfs-ro --no-same-owner --no-same-permissions
chmod -R u+rX build/rootfs-ro

# Boot the VM headlessly with enforcing Smack & loopback VNC:
sudo -n /usr/local/sbin/gen5w-vm-ctl start --profile car --unece 1
```

### 2. Launch the native macOS Metal VNC viewer

Prerequisite: passwordless SSH key access (`ssh-copy-id vmuser@<host>`) + Homebrew SDL3:

```bash
brew install sdl3 pkg-config
git clone https://github.com/LocalPaperAI/gen5w-vm-bench.git
cd gen5w-vm-bench
cp .env.example .env   # edit VM_BENCH_HOST=vmuser@<your-kvm-host-ip>
./client/vm_display.sh
```

`vm_display.sh` compiles `client/vm_display_sdl.c` automatically on first run, opens the SSH port forwards (`15900 → 5900` and `8765 → 8765`), and launches the Metal-accelerated 1920×720 touchscreen window.

### 3. Connect the `gen5w-vm` MCP server to your AI IDE / CLI

Zero Python packages required on your Mac/client (pure stdlib `python3` + system `ssh`/`scp`):

```json
{
  "mcpServers": {
    "gen5w-vm": {
      "command": "/opt/homebrew/bin/python3",
      "args": ["/ABSOLUTE/PATH/TO/gen5w-vm-bench/mcp/gen5w_mcp_server.py"],
      "env": {
        "GEN5W_VM_HOST": "vmuser@192.168.1.50",
        "GEN5W_VM_DIR": "~/ioniq5-gen5w_l-vm",
        "GEN5W_VM_PORT": "22"
      }
    }
  }
}
```

See **[docs/MCP_SETUP.md](docs/MCP_SETUP.md)** for Antigravity, Claude Code, Cursor, Codex CLI configs, and **[examples/agent-instructions.md](examples/agent-instructions.md)** for a copy-paste prompt to onboard any agent.

---

## Native SDL3 Metal VNC Viewer

Built specifically as a responsive desktop replacement for sluggish browser canvases:

- **Direct RFB 3.8 protocol** over QEMU's loopback VNC server (`Zlib` + `CopyRect` + `Raw` encodings, `TCP_NODELAY`, async non-blocking HTTP action worker for `panel.py`).
- **Native 1920×720 touchscreen mapping**: click/drag directly on the head-unit display with smooth real-time pointer tracking for Home Screen page swipes and list scrolling.
- **High-contrast faceplate hardware-key bar**: `HOME`, `MAP`, `NAV`, `RADIO`, `MEDIA`, `SETUP`, `<<`, `>>`, `IGN ON`, `IGN OFF`, `RESET`, and **`SHOT`**.
- **Instant local screenshots (`SHOT` button or `P` key)**: zero-dependency `zlib` PNG encoder writes `gen5w_YYYYMMDD_HHMMSS.png` to `$VM_SHOT_DIR` (default `~/Desktop`) and copies the PNG straight to the macOS clipboard via `osascript` so you can `Cmd+V` into chat, issues, or docs immediately.
- **Keyboard shortcuts**: `H`/`Esc` (Home), `M` (Map), `N` (Nav), `R` (Radio), `E` (Media), `S` (Setup), `P` (Screenshot).

---

## MCP Tool Catalog (18 Tools)

| Category | Tool | Purpose |
|---|---|---|
| **Lifecycle & Health** | `vm_power` | `start` / `stop` / `restart` the remote KVM VM (`profile`, `fresh`, `unece`, `navi`, `mods`, `wait_ready`, optional boot `screenshot`) |
| | `vm_status` | Host QEMU/panel/MCU PIDs, socket permissions, MCU state (`user_mode`, `ignition`, `boot`), optional guest procs & Smack denials |
| | `vm_logs` | Filtered diagnostics from `smack`, `dmesg`, `systemd`, `dlt`, `mcu`, `serial`, `boothealth`, or `vm` |
| | `vm_checkpoint` | Live QEMU snapshot `save` / `load` / `list` / `delete` (RAM + devices + disk) for instant rollback |
| **Visual & Touch UI** | `vm_screenshot` | Live 1920×720 inline image (~160 ms via `/dev/shm` + SSH mux) with optional `grid=true` coordinate ruler & `crop=[x,y,w,h]` |
| | `vm_tap` | Tap `(x, y)` in 1920×720 pixels, optional `hold_ms`, `wait_ms`, and inline updated screenshot |
| | `vm_swipe` | Drag/swipe `(x1, y1) → (x2, y2)` across touchscreen with `duration_ms` & optional inline screenshot |
| | `vm_hwkey` | Press faceplate hardware keys (`home`, `map`, `nav`, `radio`, `media`, `setup`, `seek_prev`, `seek_next`, etc.) |
| | `vm_sequence` | Execute multi-step workflows (`tap`, `swipe`, `hwkey`, `qcode`, `wait`, `shot`, `exec`) in **one** QMP/SSH round-trip |
| **Guest OS & Files** | `vm_exec` | Run shell commands inside the guest (`vmsh.py` Smack Privileged observer shell) with built-in hang/crash guardrails |
| | `vm_push` | Push local files/dirs into the running guest via `dev.img`, auto-applying Smack floor label `_` + optional `post_exec` |
| | `vm_pull` | Pull guest files/dirs to local disk or directly inline as text |
| **Vehicle Hardware** | `vm_mcu` | Control/query the emulated MCU (`ignition_on`, `ignition_off`, `reset`, `state`, `stats`, `placeholders`, `raw`) |
| | `vm_can` | Read/inject virtual SocketCAN frames (`signals`, `set`, `send`, `dump`, `ids`) |
| **Offline Rootfs Analysis** | `rootfs_find` | Search files/symlinks in extracted `rootfs-ro` or `new_gui` (works even while VM is stopped) |
| | `rootfs_grep` | Fast regex/literal grep across QML, JS, systemd units, scripts, and D-Bus configs |
| | `rootfs_read` | Read firmware files with line numbers, SHA-256, permissions, and firmware Smack label from `/etc/smack-relabel-ro.sh` |
| | `rootfs_binary_info` | Inspect any ELF binary / `.so` (`file`, SHA-256, Smack label, `NEEDED`/`SONAME`/`RPATH`, filtered dynamic symbols & strings) |

---

## Documentation

- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — Deep dive into QEMU/KVM sockets, `vmsh.py`, `dev.img` `O_DIRECT` exchange, Smack `optUNECE=1`, `/dev/shm` screenshots, and RFB 3.8 Metal rendering.
- **[docs/HOST_SETUP.md](docs/HOST_SETUP.md)** — Step-by-step Linux x86-64 KVM host setup, BIOS VT-x/AMD-V, `firmware/new_gui/` icons/themes fix, locked-down sudoers, Wake-on-LAN, and optional boot-speed mods.
- **[docs/REMOTE_ACCESS.md](docs/REMOTE_ACCESS.md)** — SSH key setup, ControlMaster multiplexing, LAN & Tailscale/WireGuard remote access, Wake-on-LAN, and using the native macOS SDL3 Metal VNC client.
- **[docs/MCP_SETUP.md](docs/MCP_SETUP.md)** — Registering `gen5w-vm` across Antigravity, Claude Code, Cursor, and Codex CLI, full 18-tool reference, agent workflows, and guest safety guardrails.
- **[examples/agent-instructions.md](examples/agent-instructions.md)** — Drop-in prompt snippet for `AGENTS.md` / `CLAUDE.md`.

---

## Security & Privacy Model

- **Loopback-only VM services:** QEMU VNC (`127.0.0.1:5900`) and `panel.py` (`127.0.0.1:8765`) bind strictly to `127.0.0.1` on the KVM host — never exposed to the LAN without an authenticated SSH tunnel.
- **Zero blanket `NOPASSWD: ALL`:** `/etc/sudoers.d/gen5w-vm-ctl` authorizes ONLY `/usr/local/sbin/gen5w-vm-ctl`, which reads its `VM_USER` and `VM_ROOT` exclusively from root-owned `/etc/gen5w-vm-ctl.conf` and validates every CLI argument with strict regexes.
- **Built-in guest crash guardrails:** `gen5w_mcp_server.py` automatically rejects commands containing `/dev/kmsg` (permanently blocks `vmsh`) or `LayerManagerControl get scene` (crashes Weston and reboots the unit).
- **Zero credentials in git:** all hostnames, IPs, ports, and Wake-on-LAN MACs live strictly in environment variables or gitignored `.env`.

---

## Credits & Ecosystem

- **Underlying VM by [CloudPapi](https://github.com/CloudPapi) — [CloudPapi/ioniq5-gen5w_l-vm](https://github.com/CloudPapi/ioniq5-gen5w_l-vm):** Massive credit to **[CloudPapi](https://github.com/CloudPapi)** for creating and reverse-engineering the entire underlying Gen5W_L QEMU/KVM emulator, kernel patches, Mesa `llvmpipe` + Weston buffer-sharing stack, MCU emulator (`mcu_emu.py`), CAN bridge, `vmsh.py`, `push.sh`/`pull.sh`, and `panel.py`. None of this remote bench or MCP tooling would exist without their work.
- **[LocalPaperAI/SBRIGATI](https://github.com/LocalPaperAI/SBRIGATI):** Optional boot-acceleration mod tested on this bench (`--mods fastboot`).
- **[LocalPaperAI/luce](https://github.com/LocalPaperAI/luce):** Reactive dual-zone ambient lighting mod + native QtQuick touchscreen app developed & visually verified using this MCP bench.

## License

Licensed under the **GNU General Public License v3.0 or later** ([LICENSE](LICENSE)).
