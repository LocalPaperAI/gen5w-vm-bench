# Linux KVM Host Setup, VM Creation & Rootfs Extraction

This guide walks through the **entire** server-side workflow from a bare x86-64 Linux machine to a running, agent-ready Hyundai / Kia Gen5W_L head-unit VM:

1. [Hardware, BIOS VT-x/AMD-V & Host Packages](#1-hardware-bios-vt-xamd-v--host-packages)
2. [Cloning Upstream `ioniq5-gen5w_l-vm` & Installing `gen5w-vm-bench`](#2-cloning-upstream-ioniq5-gen5w_l-vm--installing-gen5w-vm-bench)
3. [Extracting & Staging Your Firmware (`rootfs.tar.gz`, `new_gui/`, Car Profile)](#3-extracting--staging-your-firmware-rootfstargz-new_gui-car-profile)
4. [Building the VM Images (`make`: Kernel, Mesa, 17-Partition eMMC, `/navi`)](#4-building-the-vm-images-make-kernel-mesa-17-partition-emmc-navi)
5. [Unpacking `build/rootfs-ro/` for Offline MCP Static Analysis](#5-unpacking-buildrootfs-ro-for-offline-mcp-static-analysis)
6. [First Boot, User Mode, `UNECE=1` & Clean Checkpoints](#6-first-boot-user-mode-unece1--clean-checkpoints)
7. [Lifecycle Commands, Custom Mods & Wake-on-LAN](#7-lifecycle-commands-custom-mods--wake-on-lan)

---

## 1. Hardware, BIOS VT-x/AMD-V & Host Packages

### Minimum Requirements
- **CPU:** x86-64 with hardware virtualization (**Intel VT-x** or **AMD-V**). Without `/dev/kvm`, QEMU falls back to software TCG emulation (~10–20× slower, which triggers HMI boot watchdogs).
- **RAM:** 8 GB minimum (16 GB recommended — QEMU uses 4 GB + `/dev/shm` screenshot buffer + Docker during image builds).
- **Disk:** 20–40 GB free SSD space for builds + overlays (add ~25 GB only if you also stage a full offline map `navi.img`).
- **OS:** Ubuntu 22.04 / 24.04 LTS, Debian 12+, or similar x86-64 Linux with systemd.

### Enable KVM in BIOS/UEFI

Check if KVM is already active:

```bash
ls -la /dev/kvm
grep -E -c '(vmx|svm)' /proc/cpuinfo
```

If `/dev/kvm` is missing while `vmx`/`svm` is non-zero, virtualization is disabled in BIOS/UEFI:
1. Reboot directly into firmware setup:
   ```bash
   sudo systemctl reboot --firmware-setup
   ```
2. Enable **Intel Virtualization Technology (VT-x)** / **Intel VMX** (or **SVM Mode** on AMD) — typically under *Advanced → CPU Configuration* or *Security → Virtualization*.
3. Save & reboot, then confirm `/dev/kvm` exists.

### Install Required Host Packages (Ubuntu / Debian)

```bash
sudo apt update
sudo apt install -y \
  docker.io \
  qemu-system-x86 qemu-utils \
  gdisk e2fsprogs dmsetup cpio squashfs-tools \
  python3 python3-pil \
  binutils file curl git openssh-server ethtool
```

Add your user to the `kvm` and `docker` groups (so `make` and QEMU can access both cleanly):

```bash
sudo usermod -aG kvm,docker "$USER"
# Log out and back in (or run `newgrp docker`) before running `make`
```

What each group of tools is used for:
- `docker.io`: builds the patched Linux kernel (`bzImage`) and Mesa 20.3 `llvmpipe` + 2× MSAA software GL stack (`vmkit.img`) reproducibly in containers.
- `qemu-system-x86`, `qemu-utils`: runs the x86-64 Gen5W_L guest and manages QCOW2 overlays & checkpoints.
- `gdisk` (`sgdisk`), `e2fsprogs` (`mkfs.ext4`), `dmsetup`, `cpio`: builds the 17-partition GPT `emmc.img` and copy-on-write `/navi` snapshots.
- `python3-pil`: powers fast JPEG/PNG conversion, coordinate grid overlays, and crops in `host/mcp_helper.py` and `tools/shot.py`.
- `binutils` (`readelf`, `nm`, `strings`) + `file`: powers `rootfs_binary_info` offline ELF analysis.

---

## 2. Cloning Upstream `ioniq5-gen5w_l-vm` & Installing `gen5w-vm-bench`

Clone the underlying Gen5W_L VM by **[CloudPapi](https://github.com/CloudPapi)** (`CloudPapi/ioniq5-gen5w_l-vm`) alongside `gen5w-vm-bench` on your Linux KVM host, and apply the bench host layer **before** running `make` (so `scripts/build_navi.sh` already has our lightweight `firmware/new_gui/` builder):

```bash
git clone https://github.com/CloudPapi/ioniq5-gen5w_l-vm.git ~/ioniq5-gen5w_l-vm
git clone https://github.com/LocalPaperAI/gen5w-vm-bench.git ~/gen5w-vm-bench

cd ~/gen5w-vm-bench
./host/install-host.sh ~/ioniq5-gen5w_l-vm
```

What `host/install-host.sh` installs:
1. Applies [patches/upstream-bench.patch](../patches/upstream-bench.patch) to `~/ioniq5-gen5w_l-vm`:
   - Adds `VNC=127.0.0.1:0` loopback VNC support to `scripts/run_vm.sh`.
   - Adds `firmware/new_gui/` theme-only `/navi` image building to `scripts/build_navi.sh`.
   - Updates `tools/{guest,push,pull,mcuctl,checkpoint}.sh` to skip `sudo` automatically when the invoking user has `rw` access to `run/*.sock` and `run/dev.img`.
2. Installs `host/mcp_helper.py` → `~/ioniq5-gen5w_l-vm/tools/mcp_helper.py`.
3. Installs `host/gen5w-vm-ctl.sh` → `/usr/local/sbin/gen5w-vm-ctl` (`root:root 0755`) and writes root-owned `/etc/gen5w-vm-ctl.conf` (`0644`).
4. Validates with `visudo -cf` and installs least-privilege `/etc/sudoers.d/gen5w-vm-ctl` (`0440`):
   ```sudoers
   <VM_USER> ALL=(root) NOPASSWD: /usr/local/sbin/gen5w-vm-ctl
   ```

---

## 3. Extracting & Staging Your Firmware (`rootfs.tar.gz`, `new_gui/`, Car Profile)

> [!NOTE]
> Neither `ioniq5-gen5w_l-vm` nor `gen5w-vm-bench` distributes OEM firmware. You must extract these files from your own head unit or your own vehicle's update package.

Place (or symlink) your extracted firmware inputs inside `~/ioniq5-gen5w_l-vm/firmware/`:

| Path | Required | Contents |
|---|:---:|---|
| `firmware/rootfs.tar.gz` | **Yes** | Unmodified eMMC partition 3 (`/`) tarball with relative paths (`./lib/systemd/esinit`, `./app/bin/...`) and numeric owners |
| `firmware/new_gui/` | **Recommended** | OEM UI icon & Day/Night theme resources from `/navi/system/system/new_gui/` (`eco3.0/`, `new2.0/`, `euradiodb/`, `ringtone/`) |
| `firmware/navi.img` or `firmware/navi/` | Optional | Full `/navi` ext4 partition image (or directory) containing `Bin/AppNavi`, `Data/Nation/...`, etc. Only needed if you want offline map rendering |

### Creating `firmware/rootfs.tar.gz`

#### Method A — Direct backup from your own rooted head unit (cleanest)
If you have SSH/USB root access to your own Gen5W_L unit:

```bash
# On the head unit (writing to a mounted USB drive or streaming over SSH):
tar --numeric-owner --one-file-system -czf - -C / . \
  > /media/usb/rootfs.tar.gz

# Or directly from your Linux KVM host over SSH:
ssh root@<head-unit-ip> 'tar --numeric-owner --one-file-system -czf - -C / .' \
  > ~/ioniq5-gen5w_l-vm/firmware/rootfs.tar.gz
```

And pull the lightweight `new_gui/` UI asset tree from `/navi`:

```bash
scp -r root@<head-unit-ip>:/navi/system/system/new_gui \
  ~/ioniq5-gen5w_l-vm/firmware/new_gui
```

#### Method B — Packing from an extracted rootfs partition image (`rootfs.img` / `.ext4`)
If you extracted partition 3 (`rootfs.img`) from an eMMC backup or firmware update image on your Linux host:

```bash
sudo mkdir -p /mnt/gen5w-rootfs
sudo mount -o ro,loop /path/to/rootfs.img /mnt/gen5w-rootfs

# Verify esinit is present at the root before packing:
ls -l /mnt/gen5w-rootfs/lib/systemd/esinit

# Pack with relative paths (.) and numeric owners preserved:
sudo tar --numeric-owner -czpf ~/ioniq5-gen5w_l-vm/firmware/rootfs.tar.gz -C /mnt/gen5w-rootfs .
sudo umount /mnt/gen5w-rootfs
sudo chown "$USER:$USER" ~/ioniq5-gen5w_l-vm/firmware/rootfs.tar.gz
```

*(If your extracted rootfs is a SquashFS image, extract it with `sudo unsquashfs -d /tmp/fw-root /path/to/rootfs.sqsh` and run `sudo tar --numeric-owner -czpf ... -C /tmp/fw-root .`.)*

### Why `firmware/new_gui/` Fixes Missing Icons & Themes

Without `/navi/system/system/new_gui/`, the head unit still boots, but Home Screen icons, fonts, and theme backgrounds appear blank or broken. Rather than staging a 20+ GB full navigation map image, our patched `scripts/build_navi.sh` detects `firmware/new_gui/` automatically and builds a compact ext4 `/navi` partition (`build/navi-base.img`) containing `/system/system/new_gui/` — giving you 100% crisp OEM icons and Day/Night themes in a fraction of the disk space.

### Optional: Creating Your Exact Vehicle Profile (`PROFILE=car`)

By default, upstream emulates a Hyundai IONIQ 5 (`car_type=49`). If you own another Gen5W_L vehicle (such as a Hyundai **IONIQ 6**, `car_type=55`), upstream's `tools/carlog.py` can generate `config/profiles/car.conf` and `config/profiles/car.json` from your unit's hardware info / boot log so `PROFILE=car` reports your car's exact variant coding (`car_type`, `CAN_TYPE`, `SCREEN_W`/`SCREEN_H`, `MICOM_PARAMS`):

```bash
cd ~/ioniq5-gen5w_l-vm
# Follow tools/carlog.py --help to generate config/profiles/car.conf + car.json
python3 tools/carlog.py --help
```

### Verify All Host & Firmware Inputs

```bash
cd ~/ioniq5-gen5w_l-vm
./scripts/check_firmware.sh
```

Every required check (`docker`, `qemu-system-x86_64`, `sgdisk`, `dmsetup`, `/dev/kvm`, `firmware/rootfs.tar.gz`, `firmware/new_gui/`) should report OK.

---

## 4. Building the VM Images (`make`: Kernel, Mesa, 17-Partition eMMC, `/navi`)

Run the full upstream build once on the Linux KVM host:

```bash
cd ~/ioniq5-gen5w_l-vm
make
```

What `make` builds under `~/ioniq5-gen5w_l-vm/build/` (takes ~15–20 minutes on the first run; cached afterward):

| Output | Script | What It Does |
|---|---|---|
| `build/src-cache/` | `scripts/fetch_sources.sh` | Downloads & SHA-256 checks kernel, Mesa 20.3, Wayland, libdrm tarballs against `config/sources.sha256` |
| `build/bzImage` | `scripts/build_kernel.sh` | Compiles the VM kernel in Docker with VirtIO-as-`mmcblk0`, VirtIO touchscreen, fixed `1920x720` display mode, and `SND_DUMMY`/`SND_ALOOP` |
| `build/vmkit.img` + `build/initramfs.gz` | `scripts/build_mesa.sh`, `scripts/build_vmkit.sh` | Compiles Mesa 20.3 `llvmpipe` + 2× MSAA + Weston surface-sharing stack, plus `vmsh`/`vmcan` guest observer tools |
| `build/navi-base.img` | `scripts/build_navi.sh` | Packs `firmware/new_gui/` (or full `firmware/navi.img` / `firmware/navi/`) into a copy-on-write `/navi` ext4 image |
| `build/emmc.img` | `scripts/build_emmc.sh` | Creates the sparse 17-partition GPT eMMC layout (`p3` unmodified rootfs + firmware Smack labels via `smack_labels.py`, blank `p11` `/rw_data`, `p14` `/navi`) |

> **Important:** The firmware root partition (`p3`) is extracted completely **unmodified** (plus the firmware's own `/etc/smack-relabel-ro.sh` Smack xattrs). Every VM adaptation (Mesa GL, `drm-backend.so`, `vmsh`, `can0`) is applied via logged bind-mounts from `vmkit.img` in `initramfs` — zero firmware binaries are patched.

---

## 5. Unpacking `build/rootfs-ro/` for Offline MCP Static Analysis

The four offline static-analysis MCP tools (`rootfs_find`, `rootfs_grep`, `rootfs_read`, `rootfs_binary_info`) read from `~/ioniq5-gen5w_l-vm/build/rootfs-ro/` directly on the Linux host — letting AI agents search QML, systemd units, Smack relabel rules, and ELF binaries **even while the VM is stopped**.

Unpack `firmware/rootfs.tar.gz` once into `build/rootfs-ro/` without root-only ownership so `host/mcp_helper.py` can read every file without `sudo`:

```bash
mkdir -p ~/ioniq5-gen5w_l-vm/build/rootfs-ro
tar -xzf ~/ioniq5-gen5w_l-vm/firmware/rootfs.tar.gz \
    -C ~/ioniq5-gen5w_l-vm/build/rootfs-ro \
    --no-same-owner --no-same-permissions
chmod -R u+rX ~/ioniq5-gen5w_l-vm/build/rootfs-ro
```

Verify `mcp_helper.py` sees both trees cleanly:

```bash
cd ~/ioniq5-gen5w_l-vm
python3 tools/mcp_helper.py status
# Look for: "rootfs_ro_ready": true, "new_gui_ready": true
```

---

## 6. First Boot, User Mode, `UNECE=1` & Clean Checkpoints

Start the VM headlessly via the locked-down lifecycle controller:

```bash
sudo -n /usr/local/sbin/gen5w-vm-ctl start --profile car --unece 1
```

Wait ~35–50 seconds for first-boot initialization:
- Under `UNECE=1` (default, recommended for realistic mod testing), Smack runs in **enforcing** mode and the firmware encrypts `/rw_data` and `/log_data` with LUKS on first boot, restoring factory defaults from `/etc/mango-rwdata.tar.gz`.
- Under `UNECE=0`, Smack switches to permissive and `/rw_data` stays plain ext4. Each mode keeps its own separate QCOW2 overlay (`run/emmc-*overlay-unece.qcow2` vs `run/emmc-*overlay.qcow2`) and MCU state file.

### Switching Out of Factory Mode
A brand-new overlay boots in **Factory Mode** showing *"Switch to User Mode"* (*"Passa a modo utente"*):
1. Connect with `./client/vm_display.sh` (see [docs/REMOTE_ACCESS.md](REMOTE_ACCESS.md)) or use `vm_screenshot(grid=true)` + `vm_tap` via MCP.
2. Tap **Switch to User Mode** → the unit reboots into the Driver 1 / Language welcome screen.
3. Choose your language & confirm Driver 1 → the Home Screen renders.
4. Immediately save a clean live checkpoint so you can roll back in ~2 seconds anytime:
   ```bash
   cd ~/ioniq5-gen5w_l-vm
   ./tools/checkpoint.sh save clean_home
   ```

Verify non-root guest shell access works without `sudo`:

```bash
cd ~/ioniq5-gen5w_l-vm
./tools/guest.sh 'uname -a; uptime; ls /rw_data'
```

---

## 7. Lifecycle Commands, Custom Mods & Wake-on-LAN

### Lifecycle Reference (`/usr/local/sbin/gen5w-vm-ctl`)

```bash
# Start (idempotent; starts QEMU VNC on 127.0.0.1:5900, panel.py on :8765, and fixes socket perms)
sudo -n /usr/local/sbin/gen5w-vm-ctl start --profile car --unece 1

# Start with optional custom/ mods (e.g. LocalPaperAI/SBRIGATI fastboot)
sudo -n /usr/local/sbin/gen5w-vm-ctl start --profile car --unece 1 --mods fastboot

# Factory-fresh reset (recreates overlay + clean MCU memory)
sudo -n /usr/local/sbin/gen5w-vm-ctl restart --fresh --profile car --unece 1

# Clean stop (QEMU + MCU + GPS + CAN bridge + compose_emmc down)
sudo -n /usr/local/sbin/gen5w-vm-ctl stop

# Re-apply non-root ownership (660) on run/*.sock and run/dev.img
sudo -n /usr/local/sbin/gen5w-vm-ctl fix-perms
```

### Optional: Testing Custom Boot Mods (`custom/`)
Any mod placed under `~/ioniq5-gen5w_l-vm/custom/<name>/` (such as [LocalPaperAI/SBRIGATI](https://github.com/LocalPaperAI/SBRIGATI) `fastboot`) is built via `./scripts/build_mods.sh` + `./scripts/build_vmkit.sh` and toggled cleanly per boot with `--mods <name>` (or `vm_power(action="restart", mods="<name>")`) without modifying `emmc.img`.

### Optional: Wake-on-LAN (WOL)
To wake a powered-off or sleeping Linux KVM host from your laptop on the same LAN:
1. Enable **Wake-on-LAN / PME** in BIOS/UEFI.
2. Enable magic-packet wake on your Ethernet NIC:
   ```bash
   ip -br link
   sudo ethtool -s <eth-iface> wol g
   # Persist with NetworkManager:
   nmcli connection modify "<conn-name>" 802-3-ethernet.wake-on-lan magic
   ```
3. Set `WOL_MAC=aa:bb:cc:dd:ee:ff` in your workstation's gitignored `.env` and wake anytime with `./host/wake-host.sh`.
