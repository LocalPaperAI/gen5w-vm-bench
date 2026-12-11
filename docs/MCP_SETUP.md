# MCP Setup & 18-Tool Reference

`mcp/gen5w_mcp_server.py` is a **zero-dependency Python 3 stdio MCP server** (JSON-RPC 2.0, MCP protocol `2024-11-05`) that gives AI coding agents full visual, interactive, kernel, CAN/MCU, and offline-rootfs control over your remote Gen5W_L VM.

---

## 1. Environment Variables

| Variable | Required | Default | Description |
|---|:---:|---|---|
| `GEN5W_VM_HOST` | **Yes** | *(none)* | SSH target for the Linux KVM host (e.g. `vmuser@192.168.1.50`) |
| `GEN5W_VM_DIR` | No | `~/ioniq5-gen5w_l-vm` | Path to the `ioniq5-gen5w_l-vm` checkout on the KVM host |
| `GEN5W_VM_PORT` | No | `22` | SSH port on the KVM host |

---

## 2. Client Registration

### Antigravity / Gemini CLI (`~/.gemini/config/mcp_config.json`)

```json
{
  "mcpServers": {
    "gen5w-vm": {
      "command": "/opt/homebrew/bin/python3",
      "args": [
        "/ABSOLUTE/PATH/TO/gen5w-vm-bench/mcp/gen5w_mcp_server.py"
      ],
      "env": {
        "GEN5W_VM_HOST": "vmuser@192.168.1.50",
        "GEN5W_VM_DIR": "~/ioniq5-gen5w_l-vm",
        "GEN5W_VM_PORT": "22"
      }
    }
  }
}
```

### Claude Code CLI

```bash
claude mcp add --scope user \
  -e GEN5W_VM_HOST="vmuser@192.168.1.50" \
  -e GEN5W_VM_DIR="~/ioniq5-gen5w_l-vm" \
  gen5w-vm -- python3 /ABSOLUTE/PATH/TO/gen5w-vm-bench/mcp/gen5w_mcp_server.py
```

### Claude Desktop (`~/Library/Application Support/Claude/claude_desktop_config.json`) / Cursor (`.cursor/mcp.json`)

Use the exact same `"mcpServers"` JSON block shown for Antigravity above.

### Quick Smoke Test (Terminal)

Verify the server responds to JSON-RPC `initialize` + `tools/list` locally:

```bash
GEN5W_VM_HOST=vmuser@192.168.1.50 python3 mcp/gen5w_mcp_server.py <<'EOF'
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
EOF
```

---

## 3. Complete 18-Tool Reference

### Lifecycle, Health & Logs

#### `vm_power`
Start, stop, or restart the remote KVM VM via `/usr/local/sbin/gen5w-vm-ctl`.
- **Required:** `action` (`"start"` | `"stop"` | `"restart"`)
- **Optional:**
  - `profile` (string, default `"car"` — car profile in `config/profiles/`, `""` for default IONIQ 5)
  - `fresh` (bool, default `false` — clean overlay + MCU memory)
  - `unece` (`0` | `1` — override enforcing Smack/LUKS mode)
  - `navi` (bool, default `true` — mount `/navi` theme partition)
  - `mods` (string — space-separated `custom/` mod names, e.g. `"fastboot"`)
  - `wait_ready` (bool, default `true` — poll until `vmsh` responds and screen is non-black)
  - `wait_timeout` (int, default `50`)
  - `screenshot` (bool, default `false` — return inline image once booted)

#### `vm_status`
Returns JSON health report: QEMU/panel/MCU PIDs, socket accessibility, `rootfs-ro` and `new_gui` readiness, live MCU state (`user_mode`, `language`, `ignition`, `boot`), and optional guest diagnostics (`include_guest=true`, `proc_filter`, `smack_tail`).

#### `vm_logs`
Fetch filtered logs without touching `/dev/kmsg`:
- `source`: `"smack"` | `"dmesg"` | `"systemd"` | `"dlt"` | `"mcu"` | `"serial"` | `"boothealth"` | `"vm"`
- Optional: `grep` (case-insensitive regex), `unit` (for `systemd`), `tail` (default `60`)

#### `vm_checkpoint`
Live QEMU snapshots (`savevm` / `loadvm`) preserving RAM, CPU, devices, and overlay disk:
- `action`: `"save"` | `"load"` | `"list"` | `"delete"`
- `tag`: checkpoint label (e.g. `"clean_home"`)

---

### Visual Inspection & Touch Automation

#### `vm_screenshot`
Captures the live 1920×720 screen (~160 ms via QMP `screendump` → `/dev/shm` → persistent SSH mux) and returns the image directly inline as MCP image content.
- `grid` (bool): overlay a cyan/white X/Y pixel coordinate ruler to read exact tap coordinates
- `grid_step` (int, default `100`): ruler spacing in pixels
- `crop` (`[x, y, w, h]`): crop into a specific widget/panel at full native resolution
- `format`: `"jpeg"` (default, fast) or `"png"` (lossless, great for final docs/screenshots)
- `quality` (int), `max_width` (int)

#### `vm_tap`
Tap `(x, y)` in 1920×720 coordinates (`hold_ms`, `wait_ms`, optional inline `screenshot`, `grid`, `format`, `crop`).

#### `vm_swipe`
Smooth pointer drag from `(x1, y1)` to `(x2, y2)` (`duration_ms`, `wait_ms`, optional inline `screenshot`). Example: swipe Home grid left via `(1500, 400) → (300, 400)`.

#### `vm_hwkey`
Press physical faceplate/console hardware keys: `home`, `map`, `nav`, `radio`, `media`, `setup`, `seek_prev`, `seek_next`, etc. (`long=true` for long-press, optional inline `screenshot`).

#### `vm_sequence` *(Recommended for multi-step UI tests)*
Runs an arbitrary list of steps in **one** SSH + **one** persistent QMP session:

```json
{
  "steps": [
    {"op": "hwkey", "name": "home"},
    {"op": "wait", "ms": 800},
    {"op": "swipe", "x1": 1600, "y1": 420, "x2": 250, "y2": 420, "steps": 8},
    {"op": "wait", "ms": 700},
    {"op": "tap", "x": 1110, "y": 240},
    {"op": "wait", "ms": 1200},
    {"op": "shot", "format": "png"},
    {"op": "exec", "cmd": "pidof luced AppHomeScreen"}
  ]
}
```

Supported ops: `tap`, `swipe`, `hwkey` (`name`, optional `long`), `qcode`, `wait` (`ms`), `shot` (`format`, `grid`, `crop`), `exec` (`cmd`).

---

### Guest Shell & File Transfer

#### `vm_exec`
Runs any shell command inside the running Gen5W guest via `tools/guest.sh` (`vmsh.py`, Smack label `Privileged`).
- **Automatically blocked guardrails:**
  - `/dev/kmsg` (hangs `vmsh` permanently)
  - `LayerManagerControl get scene` (crashes Weston & reboots the unit)

#### `vm_push`
Copies local workstation files/directories straight into `guest_dir` inside the running VM (Mac → host `/tmp` via muxed `scp` → guest via `dev.img` `O_DIRECT` exchange disk):
- Automatically runs `chsmack -a _` on every pushed file so confined Qt/HMI apps can read them under enforcing Smack.
- Supports optional `post_exec` shell command inside the guest in the same call (e.g. `chmod 644 ... && kill -TERM $(pidof AppHomeScreen)`).

#### `vm_pull`
Pulls files/directories from inside the running guest to `local_dir` on your workstation or returns small text files directly inline (`inline_text=true`).

---

### Vehicle MCU & Virtual CAN Bus

#### `vm_mcu`
- `action`: `"ignition_on"` | `"ignition_off"` | `"reset"` | `"state"` | `"stats"` | `"placeholders"` | `"raw"` (`raw` string for custom `mcuctl.sh` commands).

#### `vm_can`
- `action`: `"signals"` | `"set"` (`signal`, `value`) | `"send"` (`can_id`, `data`) | `"dump"` (`seconds`) | `"ids"`.

---

### Offline Rootfs & ELF Analysis *(Works Even While VM Is Stopped)*

#### `rootfs_find`
Search files, directories, and symlinks inside `build/rootfs-ro` (`tree="rootfs"`) or `firmware/new_gui` (`tree="new_gui"`). Supports `subpath`, `pattern` glob, `file_type` (`f`/`d`/`l`), `max_results`.

#### `rootfs_grep`
Fast regex or literal (`fixed_string=true`) grep across QML, JS, systemd units, shell scripts, and D-Bus configs (`subpath`, `glob`, `ignore_case`, `context_lines`, `max_matches`).

#### `rootfs_read`
Reads line ranges (`start_line`..`end_line`) of any firmware file along with its SHA-256, mode/permissions, symlink target, and exact firmware Smack label looked up from `/etc/smack-relabel-ro.sh`.

#### `rootfs_binary_info`
Analyzes any ELF executable or shared library in `build/rootfs-ro`:
- `file` type, SHA-256, firmware Smack label
- Dynamic dependencies (`NEEDED`, `SONAME`, `RPATH`)
- Regex-filtered dynamic symbols (`symbol_filter`)
- Regex-filtered printable strings (`strings_grep`, `min_str_len`, `max_lines`)

---

## 4. Teaching Other AI Agents to Use Your Bench

Paste **[examples/agent-instructions.md](../examples/agent-instructions.md)** into your project's `AGENTS.md` or `CLAUDE.md` so every agent automatically follows fast batched `vm_sequence` workflows, respects the guest safety guardrails, and checks `vm_logs(source="smack")` after every deploy.
