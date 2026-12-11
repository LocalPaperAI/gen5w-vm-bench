# AI Agent Instructions — Hyundai Gen5W_L Live VM Test Bench (`gen5w-vm` MCP)

Copy/paste this snippet into your project's `AGENTS.md`, `CLAUDE.md`, or system prompt so any AI coding agent knows how to test, deploy, inspect, and reverse-engineer safely on the live Gen5W_L head-unit VM.

---

## Live Head-Unit Test Bench (`gen5w-vm` MCP)

You have access to a live **Hyundai/Kia Gen5W_L Linux head-unit QEMU/KVM VM** via the `gen5w-vm` MCP server (1920×720 touchscreen, enforcing Smack `optUNECE=1`, virtual MCU, virtual SocketCAN `can0`, offline rootfs mirror).

### Fast workflow guidelines
1. **Check VM health first:** call `vm_status` (or `vm_power(action="start", profile="car", unece=1, wait_ready=true)` if stopped).
2. **Batch multi-step UI interactions:** prefer `vm_sequence` over separate tap/wait/screenshot calls — it executes taps, swipes, hwkeys, guest commands, and inline PNG/JPEG screenshots in **one** QMP/SSH round-trip.
3. **Finding UI coordinates:** use `vm_screenshot(grid=true)` to overlay a 100 px cyan X/Y coordinate ruler directly on the 1920×720 framebuffer, or `crop=[x, y, w, h]` to zoom into widgets.
4. **Deploying files into the VM:** use `vm_push(local_paths=[...], guest_dir="/rw_data/...", post_exec="...")`. It transfers via the VirtIO exchange disk (`dev.img`) and automatically applies the Smack floor label (`_`) so unprivileged/labeled HMI apps (`AppHomeScreen`, `AppSetup`, etc.) can read them under enforcing Smack.
5. **Offline static analysis (works even while VM is stopped):** use `rootfs_find`, `rootfs_grep`, `rootfs_read` (includes firmware Smack labels from `/etc/smack-relabel-ro.sh`), and `rootfs_binary_info` (ELF dependencies, dynamic symbols, filtered strings).
6. **Checkpoints for fast rollback:** call `vm_checkpoint(action="save", tag="clean")` before risky experiments and `vm_checkpoint(action="load", tag="clean")` to restore RAM + disk state in seconds.
7. **Diagnostics:** use `vm_logs(source="smack")` after every deploy to confirm zero Smack audit denials; also supports `dmesg`, `systemd`, `dlt`, `mcu`, `serial`, `boothealth`, and `vm`.

### Hard guest guardrails (never break these)
- **NEVER run `cat /dev/kmsg`** inside the guest (blocks `vmsh` permanently — use `dmesg` or `vm_logs(source="dmesg")`).
- **NEVER run `LayerManagerControl get scene`** inside the guest (crashes Weston and reboots the head unit).
- **Never edit the read-only rootfs directly** for runtime mods: stage files in `/rw_data/` and use tmpfs bind-mounts (`/run/...`) so everything rolls back cleanly.
- **Keep Qt5 QML caching in mind:** after updating a `.qml` file on `/rw_data/`, restart the owning app (e.g. `kill -TERM $(pidof AppHomeScreen)`) once — note `AppLauncher` caps repeated rapid restarts, so batch edits before restarting.
- **Target ABI constraints:** the physical Gen5W_L SoC is x86-64 Intel Apollo Lake (Goldmont) with glibc `2.25` and **no AVX/AVX2**. Cross-compile native binaries with `-march=x86-64 -mno-avx -mno-avx2` and verify max `GLIBC <= 2.25`.
