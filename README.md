<div align="center">

# gen5w-vm-bench

**All-in-one Hyundai / Kia Gen5W_L QEMU/KVM head-unit emulator, headless Linux host controller, 18-tool AI MCP server, and native SDL3 Metal VNC viewer**

[![Underlying VM](https://img.shields.io/badge/underlying%20VM-CloudPapi-informational?style=flat-square)](https://github.com/CloudPapi)
[![Platform](https://img.shields.io/badge/host-Linux%20x86__64%20KVM-0969da?style=flat-square)](docs/HOST_SETUP.md)
[![Client](https://img.shields.io/badge/viewer-macOS%20SDL3%20Metal%20VNC-6f42c1?style=flat-square)](docs/REMOTE_ACCESS.md)
[![MCP](https://img.shields.io/badge/MCP-18%20tools%20%7C%20~160ms%20shots-2ea44f?style=flat-square)](docs/MCP_SETUP.md)
[![License](https://img.shields.io/badge/license-GPL--3.0--or--later-blue?style=flat-square)](LICENSE)

*Run an unmodified Hyundai / Kia Gen5W_L (1920×720) infotainment head unit in QEMU/KVM — through its real `esinit`, systemd, enforcing Smack (`optUNECE=1`), Weston compositor, virtual MCU, and SocketCAN `can0` — and drive it remotely from macOS/Linux at 30+ FPS or directly via AI coding agents.*

<br />
<img src="docs/img/stock-init-home-usermode.png" alt="Hyundai Gen5W_L Home Screen running in QEMU/KVM" width="88%" />
<br />

[How It Works](#how-it-works) · [What You Supply From Your Car](#what-you-supply-from-your-car) · [Quick Start](#quick-start) · [MCP Tools (18)](#mcp-tool-catalog-18-tools) · [Metal VNC Viewer](#native-sdl3-metal-vnc-viewer) · [Docs](#documentation) · [Credits](#credits--ecosystem)

</div>

---

> [!IMPORTANT]
> **Underlying VM created by [CloudPapi](https://github.com/CloudPapi).**
> Full credit for the foundational Hyundai/Kia Gen5W_L QEMU/KVM emulator — kernel patches, Mesa 20.3 `llvmpipe` + Weston buffer-sharing stack, virtual microcontroller (`mcu/mcu_emu.py`), `vmsh.py`, virtual CAN bridge, 17-partition eMMC builder, unit tests, and reverse-engineering notes — goes to **[CloudPapi](https://github.com/CloudPapi)** (redistributed here with permission).
>
> **Zero OEM firmware or personal car data is included.** Everything needed to build and run the VM is in this repository **except** the firmware/profile files you extract from your own vehicle (`firmware/`, `config/profiles/`, `carlogs` — all strictly gitignored).

---

## What's Included

This repository bundles the complete emulator + remote test-bench stack into a single standalone checkout:

1. **Full Gen5W_L QEMU/KVM Emulator** *(by [CloudPapi](https://github.com/CloudPapi))*:
   - Patched Linux 6.1 kernel (`kernel/`), Mesa 20.3 software GL + 2× MSAA + Weston surface sharing (`mesa/`), `initramfs` + `vmcan` (`guest/`), microcontroller protocol emulator (`mcu/`), 17-partition GPT eMMC builder (`scripts/build_emmc.sh`), Smack labeler (`scripts/smack_labels.py`), live checkpointing, and a full Python test suite (`tests/`).
   - Boots the firmware's **unmodified** root partition read-only through its real `esinit`, systemd, enforcing Smack (`UNECE=1`), LUKS `/rw_data` + `/log_data`, and unpatched Qt 5.4 HMI apps.
2. **Headless Non-Root Host Layer & Theme-Only `/navi` Builder**:
   - Locked-down `/usr/local/sbin/gen5w-vm-ctl` ([host/gen5w-vm-ctl.sh](host/gen5w-vm-ctl.sh) + [host/install-host.sh](host/install-host.sh)) with single-binary `sudoers`, automatic loopback VNC (`127.0.0.1:5900`), `panel.py` (`127.0.0.1:8765`), and rootless `0660` socket handoff so `tools/{guest,push,pull,mcuctl,checkpoint}.sh` run passwordlessly over SSH.
   - Built-in `firmware/new_gui/` support in [scripts/build_navi.sh](scripts/build_navi.sh) so Home Screen icons & Day/Night themes work without a 20+ GB map image.
   - Fast ~1.5 s non-root `vmkit.img` mod builder ([scripts/build_fastboot_vmkit.sh](scripts/build_fastboot_vmkit.sh)) and reproducible boot-milestone benchmark harness ([tools/bench_boot.py](tools/bench_boot.py)).
3. **Native macOS SDL3 Metal VNC Viewer ([client/vm_display_sdl.c](client/vm_display_sdl.c) + [client/vm_display.sh](client/vm_display.sh))**:
   - Pure C11 RFB 3.8 client (`Zlib` + `CopyRect` + `Raw`) over an automatic SSH tunnel — 30+ FPS incremental updates at 1920×720, smooth touch drag/swipe, high-contrast faceplate hardware-key dock, and a one-click **`SHOT`** button (saves PNG + copies to macOS clipboard for instant `Cmd+V`).
4. **18-Tool Zero-Dependency AI MCP Server ([mcp/gen5w_mcp_server.py](mcp/gen5w_mcp_server.py) + [tools/mcp_helper.py](tools/mcp_helper.py))**:
   - Lets Antigravity, Claude Code, Cursor, or Codex CLI start/stop the VM, take `~160 ms` inline screenshots (with optional coordinate grid & crop), run multi-step `vm_sequence` tests in one round-trip, push/pull files with automatic Smack `_` labeling, inject CAN/MCU events, manage checkpoints, and inspect the offline rootfs & ELF binaries even while the VM is stopped.

---

## How It Works

```mermaid
flowchart LR
  subgraph Dev["Developer Machine (macOS / Linux)"]
    agent["AI Agent / IDE<br/>(Antigravity · Claude · Cursor)"]
    mcp["mcp/gen5w_mcp_server.py<br/>(stdio JSON-RPC MCP)"]
    sdl["client/vm_display_sdl (SDL3 Metal)<br/>30+ FPS VNC · HW Keys · SHOT"]
  end

  subgraph SSH["Encrypted SSH Transport"]
    mux["Persistent SSH ControlMaster<br/>(zero handshake overhead)"]
    tun["SSH Port Forwards<br/>:15900 → :5900 (VNC)<br/>:8765 → :8765 (panel.py)"]
  end

  subgraph Host["Remote Linux x86-64 KVM Host (gen5w-vm-bench)"]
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

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for the full socket-by-socket breakdown, and CloudPapi's **[docs/NOTES.md](docs/NOTES.md)** & **[docs/DIFFERENCES.md](docs/DIFFERENCES.md)** for deep firmware emulation notes.

---

## What You Supply From Your Car

Everything in these paths is gitignored so your car's OEM firmware and personal identifiers never enter version control (see **[firmware/README.md](firmware/README.md)** and **[docs/HOST_SETUP.md](docs/HOST_SETUP.md#3-extracting--staging-your-firmware-rootfstargz-new_gui-car-profile)** for extraction commands):

| Local Path (gitignored) | Required | What It Is |
|---|:---:|---|
| `firmware/rootfs.tar.gz` | **Yes** | Unmodified eMMC partition 3 (`/`) tarball with relative paths (`./lib/systemd/esinit`) and numeric owners |
| `firmware/new_gui/` | **Recommended** | OEM UI icon & theme assets from `/navi/system/system/new_gui/` (`eco3.0/`, `new2.0/`, `euradiodb/`, `ringtone/`) |
| `firmware/navi.img` or `firmware/navi/` | Optional | Full `/navi` partition image/folder (only needed if you want offline map tiles & `AppNavi`) |
| `config/profiles/car.conf` + `car.json` | Optional | Vehicle-specific profile generated from your own car's logs via `tools/carlog.py` (default emulates EU IONIQ 5) |

---

## Quick Start

### 1. Set up the Linux x86-64 KVM host & build the VM

Full step-by-step instructions (BIOS VT-x/AMD-V, packages, firmware extraction, first-boot User Mode, checkpoints): **[docs/HOST_SETUP.md](docs/HOST_SETUP.md)**.

```bash
# On your Linux x86-64 KVM host:
git clone https://github.com/LocalPaperAI/gen5w-vm-bench.git ~/gen5w-vm-bench
cd ~/gen5w-vm-bench

# Install /usr/local/sbin/gen5w-vm-ctl + least-privilege sudoers:
./host/install-host.sh

# Place your car's firmware/rootfs.tar.gz (+ firmware/new_gui/ for icons & themes), then verify & build:
./scripts/check_firmware.sh
make   # builds patched kernel, Mesa 20.3 kit, 17-partition emmc.img, and /navi image

# Unpack read-only rootfs mirror for offline MCP static analysis (works even while VM is stopped):
mkdir -p build/rootfs-ro
tar -xzf firmware/rootfs.tar.gz -C build/rootfs-ro --no-same-owner --no-same-permissions
chmod -R u+rX build/rootfs-ro

# Start the VM headlessly (enforcing Smack, loopback VNC on :5900, panel.py on :8765):
sudo -n /usr/local/sbin/gen5w-vm-ctl start --unece 1
# (Add `--profile car` if you generated config/profiles/car.conf for your vehicle)
```

### 2. Launch the native macOS Metal VNC viewer

```bash
brew install sdl3 pkg-config
git clone https://github.com/LocalPaperAI/gen5w-vm-bench.git
cd gen5w-vm-bench
cp .env.example .env   # set VM_BENCH_HOST=vmuser@<your-kvm-host-ip>
./client/vm_display.sh
```

`vm_display.sh` compiles `client/vm_display_sdl.c` automatically on first run, opens the SSH port forwards (`15900 → 5900` and `8765 → 8765`), and launches the Metal-accelerated 1920×720 touchscreen window.

### 3. Connect the `gen5w-vm` MCP server to your AI IDE / CLI

Zero Python packages required on your workstation (pure stdlib `python3` + `ssh`/`scp`):

```json
{
  "mcpServers": {
    "gen5w-vm": {
      "command": "/opt/homebrew/bin/python3",
      "args": ["/ABSOLUTE/PATH/TO/gen5w-vm-bench/mcp/gen5w_mcp_server.py"],
      "env": {
        "GEN5W_VM_HOST": "vmuser@192.168.1.50",
        "GEN5W_VM_DIR": "~/gen5w-vm-bench",
        "GEN5W_VM_PORT": "22"
      }
    }
  }
}
```

See **[docs/MCP_SETUP.md](docs/MCP_SETUP.md)** for Antigravity, Claude Code, Cursor, Codex CLI setup, and **[examples/agent-instructions.md](examples/agent-instructions.md)** for a copy-paste prompt for any agent.

---

## Native SDL3 Metal VNC Viewer

- **Direct RFB 3.8 protocol** over QEMU's loopback VNC (`Zlib` + `CopyRect` + `Raw`, `TCP_NODELAY`, async non-blocking HTTP worker for `panel.py`).
- **Native 1920×720 touch & drag** mapped directly onto QEMU's `virtio-tablet-pci` touchscreen.
- **High-contrast faceplate hardware-key bar:** `HOME`, `MAP`, `NAV`, `RADIO`, `MEDIA`, `SETUP`, `<<`, `>>`, `IGN ON`, `IGN OFF`, `RESET`, and **`SHOT`**.
- **Instant local screenshots (`SHOT` or `P`):** zero-dep `zlib` PNG writer saves `gen5w_YYYYMMDD_HHMMSS.png` to `$VM_SHOT_DIR` (default `~/Desktop`) and copies straight to the macOS clipboard for `Cmd+V`.
- **Keyboard shortcuts:** `H`/`Esc` (Home), `M` (Map), `N` (Nav), `R` (Radio), `E` (Media), `S` (Setup), `P` (Screenshot).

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

### Bench, Remote Access & MCP
- **[docs/HOST_SETUP.md](docs/HOST_SETUP.md)** — Full Linux KVM host setup, firmware/rootfs extraction, `make`, `build/rootfs-ro/`, first-boot User Mode, and Wake-on-LAN.
- **[docs/REMOTE_ACCESS.md](docs/REMOTE_ACCESS.md)** — SSH keys, ControlMaster multiplexing, LAN & Tailscale access, Wake-on-LAN, and the native macOS SDL3 Metal VNC viewer.
- **[docs/MCP_SETUP.md](docs/MCP_SETUP.md)** — Registering `gen5w-vm` in Antigravity, Claude Code, Cursor, and Codex CLI + full 18-tool reference.
- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — Deep dive into QEMU/KVM sockets, `vmsh.py`, `dev.img`, Smack `optUNECE=1`, `/dev/shm` screenshots, and RFB 3.8 Metal rendering.
- **[examples/agent-instructions.md](examples/agent-instructions.md)** — Copy-paste instructions for onboarding AI coding agents.

### Underlying VM Internals *(by [CloudPapi](https://github.com/CloudPapi))*
- **[firmware/README.md](firmware/README.md)** — Expected `firmware/` inputs (`rootfs.tar.gz`, `new_gui/`, `navi.img`).
- **[custom/README.md](custom/README.md)** — How to write non-destructive `custom/<mod>/mod.py` boot mods.
- **[docs/NOTES.md](docs/NOTES.md)** — Deep Gen5W_L bring-up, Smack, Mesa, MICOM, and CAN reverse-engineering notes.
- **[docs/DIFFERENCES.md](docs/DIFFERENCES.md)** — Exact differences between the VM and a physical head unit.
- **[docs/REAL-UNIT.md](docs/REAL-UNIT.md)** — Working with real car logs (`tools/carlog.py`) and hardware profiles.
- **[docs/PLAN.md](docs/PLAN.md)** — Emulation progress log and open work.

---

## Security & Privacy Model

- **Loopback-only VM services:** QEMU VNC (`127.0.0.1:5900`) and `panel.py` (`127.0.0.1:8765`) bind strictly to `127.0.0.1` — accessible only over key-authenticated SSH tunnels.
- **Zero blanket `NOPASSWD: ALL`:** `/etc/sudoers.d/gen5w-vm-ctl` authorizes ONLY `/usr/local/sbin/gen5w-vm-ctl`, which loads `VM_USER` and `VM_ROOT` strictly from root-owned `/etc/gen5w-vm-ctl.conf` and regex-validates every option.
- **Built-in guest crash guardrails:** `gen5w_mcp_server.py` rejects `/dev/kmsg` (permanently blocks `vmsh`) and `LayerManagerControl get scene` (crashes Weston and reboots the unit).
- **Zero car/personal data in git:** `firmware/*`, `config/profiles/`, `carlogs`, `build/`, `run/`, and `.env` are gitignored.

---

## Credits & Ecosystem

- **Underlying VM by [CloudPapi](https://github.com/CloudPapi):** Huge credit to **[CloudPapi](https://github.com/CloudPapi)** for creating and reverse-engineering the entire underlying Hyundai/Kia Gen5W_L QEMU/KVM emulator (`Makefile`, `start.sh`, `kernel/`, `mesa/`, `guest/`, `mcu/`, `scripts/`, `tools/`, `tests/`, and internal `docs/`). Redistributed here with permission alongside our remote host controller, 18-tool MCP server, and native SDL3 Metal VNC viewer.
- **[LocalPaperAI/SBRIGATI](https://github.com/LocalPaperAI/SBRIGATI):** Optional boot-acceleration mod tested on this bench (`--mods fastboot`).
- **[LocalPaperAI/luce](https://github.com/LocalPaperAI/luce):** Reactive dual-zone ambient lighting mod + native QtQuick touchscreen app developed & visually verified on this bench.

## License

Licensed under the **GNU General Public License v3.0 or later** ([LICENSE](LICENSE)).
