# Architecture & Internals

This document explains how `gen5w-vm-bench` connects a macOS/Linux workstation and AI coding agents to a headless Linux x86-64 KVM host running the underlying Gen5W_L VM created by **[CloudPapi](https://github.com/CloudPapi)** (**[CloudPapi/ioniq5-gen5w_l-vm](https://github.com/CloudPapi/ioniq5-gen5w_l-vm)**).

---

## 1. End-to-End Component Map

```mermaid
flowchart TB
  subgraph WS["Workstation (macOS / Linux)"]
    VNCClient["client/vm_display_sdl.c<br/>SDL3 Metal RFB 3.8 + HW Bar + PNG SHOT"]
    MCPClient["AI IDE / Agent<br/>(Antigravity · Claude · Cursor · Codex)"]
    MCPServer["mcp/gen5w_mcp_server.py<br/>Zero-dep stdio JSON-RPC 2.0"]
  end

  subgraph NET["SSH Layer (Encrypted, Key-Only)"]
    SSHMux["ControlMaster Socket<br/>/tmp/gen5w-mcp-mux-&lt;uid&gt; (persist 180s)"]
    SSHTun["SSH Local Port Forwards<br/>127.0.0.1:15900 → 127.0.0.1:5900<br/>127.0.0.1:8765 → 127.0.0.1:8765"]
  end

  subgraph HOST["Linux x86-64 KVM Host"]
    CTL["/usr/local/sbin/gen5w-vm-ctl<br/>(root:root 0755, /etc/gen5w-vm-ctl.conf)"]
    HELPER["tools/mcp_helper.py<br/>(Persistent QMP + /dev/shm + rootfs tools)"]
    PANEL["tools/panel.py<br/>(HTTP API on 127.0.0.1:8765)"]
    ROOTFS["build/rootfs-ro/ + firmware/new_gui/"]

    subgraph RUN["run/ Runtime Sockets (chown VM_USER, mode 0660)"]
      QMP["qmp.sock (QEMU Monitor)"]
      SH["sh.sock (VirtIO-Serial Guest Shell)"]
      MCU["mcu-ctl.sock (Virtual MICOM/MCU)"]
      CAN["canbus.sock (Virtual SocketCAN)"]
      DEV["dev.img (O_DIRECT Exchange Disk)"]
    end

    subgraph GUEST["QEMU / KVM — Hyundai Gen5W_L Guest (x86-64)"]
      KERN["Linux Kernel + Enforcing Smack (optUNECE=1)"]
      WESTON["Weston / IVI Compositor (1920×720)"]
      HMI["Qt 5.4 HMI Stack<br/>AppLauncher · AppHomeScreen · AppSetup · ..."]
      VMSHD["vmsh guest agent (Smack: Privileged)"]
    end
  end

  MCPClient <--> MCPServer
  MCPServer <--> SSHMux
  VNCClient <--> SSHTun
  SSHMux <--> HELPER
  SSHMux -.->|"sudo -n"| CTL
  SSHTun <--> PANEL
  SSHTun <-->|"VNC 127.0.0.1:5900"| WESTON
  HELPER <--> QMP
  HELPER <--> SH
  HELPER <--> MCU
  HELPER <--> CAN
  HELPER <--> DEV
  HELPER -.-> ROOTFS
  PANEL <--> QMP
  PANEL <--> MCU
  QMP <--> WESTON
  SH <--> VMSHD
  DEV <--> VMSHD
  VMSHD <--> KERN
  KERN <--> HMI
```

---

## 2. Why Two Display Paths Exist (VNC vs QMP `/dev/shm`)

Interactive human viewing and AI agent automation have opposite latency/bandwidth profiles, so the bench deliberately uses two specialized paths:

| Path | Consumer | Protocol | Typical Speed | Best For |
|---|---|---|---|---|
| **QEMU VNC (`127.0.0.1:5900`)** | `client/vm_display_sdl.c` (human) | RFB 3.8 (`Zlib` + `CopyRect` + `Raw`) over SSH tunnel (`Compression=no`, AES-GCM) | **30–60 FPS** incremental rects | Smooth manual navigation, dragging Home pages, visual polish, pressing HW keys & `SHOT` |
| **QMP `screendump` → `/dev/shm`** | `host/mcp_helper.py` (AI agents) | Persistent Unix-socket QMP JSON → PPM in RAM `/dev/shm/gen5w_mcp/` → Pillow JPEG/PNG + optional grid/crop → base64 over SSH ControlMaster | **~160 ms** round-trip | Inline MCP screenshots, automated UI regressions, coordinate discovery (`grid=true`), widget zoom (`crop`) |

### Why SSH `Compression=no` for VNC?
QEMU's VNC server already compresses framebuffer rectangles with RFB `Zlib` encoding. Turning off SSH compression avoids double-compressing pixel data and cuts frame latency noticeably on both LAN and Tailscale links.

---

## 3. Runtime Sockets & Non-Root Privilege Design

By default in upstream `ioniq5-gen5w_l-vm`, QEMU runs under `sudo` (required for `compose_emmc.sh` device-mapper / loop-device setup), leaving `run/*.sock` and `run/dev.img` owned by `root:root`. That forces every `tools/*.sh` command to invoke `sudo` — which fails in non-interactive SSH sessions (`sudo: a password is required`).

`gen5w-vm-bench` fixes this cleanly without opening security holes:

1. **Single privileged entrypoint:** `/usr/local/sbin/gen5w-vm-ctl` (root-owned `0755`) is the *only* binary granted `NOPASSWD` in `/etc/sudoers.d/gen5w-vm-ctl`.
2. **Root-owned configuration:** `VM_USER` and `VM_ROOT` are loaded from `/etc/gen5w-vm-ctl.conf` (`root:root 0644`), preventing environment-variable injection.
3. **Strict CLI validation:** every option (`--unece`, `--profile`, `--mods`, `--vnc`) is regex-validated before invoking `start.sh`.
4. **Scoped socket handoff (`fix_perms`):** right after QEMU creates `run/qmp.sock`, `run/sh.sock`, `run/mcu-ctl.sock`, `run/canbus.sock`, and `run/dev.img`, `gen5w-vm-ctl` `chown`s them to `$VM_USER:$VM_USER` with mode `0660`.
5. **Rootless tool execution (`patches/upstream-bench.patch`):** `tools/{guest,push,pull,mcuctl,checkpoint}.sh` check `[ -r "$sock" ] && [ -w "$sock" ]` and skip `sudo` automatically whenever the calling user owns the socket/disk.

---

## 4. How Guest Execution & File Transfer Work

### Guest shell (`vm_exec` → `tools/guest.sh` → `vmsh.py`)
- QEMU exposes a VirtIO-serial channel (`run/sh.sock`) connected to the guest's `vmsh` observer shell running under Smack label `Privileged`.
- `vmsh.py` streams commands and exit codes cleanly without needing networking or an SSH daemon inside the head unit.
- **Hard trap #1:** `/dev/kmsg` never sends EOF, so `cat /dev/kmsg` locks `sh.sock` until reboot. `gen5w_mcp_server.py` blocks `/dev/kmsg` client-side (use `dmesg` or `vm_logs(source="dmesg")`).
- **Hard trap #2:** `LayerManagerControl get scene` triggers a Weston crash in the OEM compositor. `gen5w_mcp_server.py` blocks it client-side.

### Fast host ↔ guest file transfer (`vm_push` / `vm_pull`)
- QEMU attaches `run/dev.img` as a secondary VirtIO block device (`serial=devx`) with `cache=none` (`O_DIRECT`).
- `tools/push.sh` packs local files into a tar archive, writes directly to `run/dev.img`, drops guest block cache inside the VM, and unpacks into the target guest directory.
- **Automatic Smack floor labeling:** Under enforcing Smack (`optUNECE=1`), files pushed from the host inherit a label that confined Qt/HMI apps (`AppHomeScreen`, `AppSetup`) cannot read. `vm_push` automatically runs `chsmack -a _` on every pushed path (and optionally executes `post_exec`) so apps can load pushed QML/images/binaries immediately with zero Smack denials.

---

## 5. Touch Input & Coordinate Mapping

- QEMU emulates a `virtio-tablet-pci` absolute pointer device (`0..32767` on both X and Y axes).
- `mcp_helper.py` reads the active `SCREEN_W` × `SCREEN_H` (default `1920×720`) from `config/unit.conf` and maps pixel `(x, y)` linearly onto QMP `input-send-event` `abs` coordinates (`int(x * 32767 / (w - 1))`).
- `vm_sequence` opens **one** persistent `QMPClient` Unix socket for the entire step array (`tap`, `swipe`, `hwkey`, `qcode`, `wait`, `shot`, `exec`), avoiding repeated SSH and QMP handshakes.
- In `client/vm_display_sdl.c`, mouse clicks and drags on the Metal viewport map directly to RFB `PointerEvent` messages in real time, while bottom bar clicks post asynchronously to `panel.py` (`/api/key`, `/api/mcu`) on a background thread so VNC rendering never stalls.

---

## 6. Offline Rootfs & ELF Analysis

When `ioniq5-gen5w_l-vm` extracts your firmware, it leaves a read-only mirror at `build/rootfs-ro/` (plus optional `firmware/new_gui/`). The four `rootfs_*` MCP tools operate directly on those host directories via `host/mcp_helper.py`:

- **Work even when QEMU is stopped** (zero boot wait for static reverse-engineering).
- **`rootfs_read`** cross-references `/etc/smack-relabel-ro.sh` inside `rootfs-ro` to show the exact Smack label assigned to any firmware file on a real car.
- **`rootfs_binary_info`** combines `file`, `sha256sum`, `readelf -d` (`NEEDED`/`SONAME`/`RPATH`), filtered `nm -D` / `readelf --dyn-syms`, and regex-filtered `strings` in a single fast call.

---

## 7. Virtual MCU, CAN Bus & Checkpoints

- **MCU (`vm_mcu` → `run/mcu-ctl.sock`):** controls simulated vehicle power state (`ignition_on`, `ignition_off`, `reset`), queries `user_mode` / language / boot flags, and inspects MICOM wire counters.
- **CAN (`vm_can` → `tools/can.sh` → `run/canbus.sock`):** injects raw CAN frames or named signals onto the guest's virtual `can0` interface and dumps live TX/RX traffic (e.g. testing ambient light `0x4AD`/`0x05F`, EV SoC `0x2FC`, regen power `0x253`/`0x2D8`, or blind-spot warnings `0x1BB`).
- **Checkpoints (`vm_checkpoint` → `tools/checkpoint.sh`):** uses QEMU `savevm`/`loadvm` via QMP to snapshot and restore full RAM + CPU + device + overlay disk state in seconds.
