#!/bin/bash
# Boot the head-unit firmware in QEMU through its OWN init:
#   kernel -> initramfs (mount root, bind-mount the VM deviations) -> /lib/systemd/esinit
#   -> the firmware's systemd and units (real micom daemon on /dev/ttyS1, AppLauncher, …)
#
#   ttyS0  Bluetooth HCI UART (vbtd)        run/bt.sock
#   ttyS1  microcontroller UART             run/micom.sock     <- mcu/mcu_emu.py
#   ttyS2  the firmware's serial console    run/console.sock
#   ttyS3  GPS receiver (/dev/ttyGPS)       run/gps.sock       <- tools/gps_feed.py
#   ttyS4  VM-only observer shell           run/sh.sock        <- tools/vmsh.py
#   ttyS5  VM-only kernel log               run/serial.log
#   ttyS6  VM-only CAN relay (can0)         run/can.sock       <- tools/canbridge.py
#
# Normally started through ./start.sh.  Environment:
#   HEADLESS=1     no window (use tools/shot.py, tools/touch.py)
#   FRESH=1        factory-fresh unit: discard this variant's eMMC state (its run/*.qcow2) and MCU memory
#   STALE_STATE=1  start although the eMMC state was created on another base image than build/ has now
#                  (this once; the refusal says how to accept the image for good)
#   UNECE=0        the non-UNECE variant (config/unit.conf): Smack permissive, plain data partitions
#   NAVI=0         boot with an empty /navi even if a navigation image was prepared
#   MAP_SHARE=0    leave DRM=1 out of the firmware's environment: the compositor then shares no
#                  buffers and the navigation's map stays black (how it was before the GL kit could
#                  take part in the sharing; to tell a problem of the sharing from another one)
#   STORAGE=emmc   QEMU's sdhci + eMMC model instead of virtio-blk (the real bus, but ~1.5 MB/s)
#   NOREBOOT=1     exit instead of rebooting when the firmware resets the unit
#   NET=user       give the unit a network card on QEMU's user-mode network, restricted: no route to
#                  the host or beyond.  Default: no network card at all.
#   MODS="a b"     enable customizations from custom/ (see custom/README.md)
#   KERNEL=file    boot another kernel image than build/bzImage (STALE_KERNEL=1 skips the age check)
#   VMKIT=file     another kit disk than build/vmkit.img;  GPU=gl  the virtio GPU with 3D (experiments)
#   GTK_OPTS=...   extra options for the window, e.g. GTK_OPTS=zoom-to-fit=on (scale the unit's
#                  1920x720 picture into a resizable window) or GTK_OPTS=scale=0.5
#   VM_EXTRA=...   extra kernel command line, e.g. ignore_loglevel
#   DRYRUN=1       print the state decisions and the QEMU command line, start and change nothing
{ # Read to the closing brace before anything runs: this file may be replaced (an editor, git) while
  # the unit runs, and a shell that reads on in a changed file runs whatever stands at its old place.
set -u
source "$(dirname "$0")/common.sh"; need qemu-system-x86_64 qemu-img
for f in bzImage initramfs.gz vmkit.img emmc.img; do [ -f "$BUILD/$f" ] || die "build/$f missing - run 'make' first"; done
DRY=0; [ "${DRYRUN:-0}" = 1 ] && DRY=1
# Without a network option QEMU adds a card on its user-mode network: a NAT route from the firmware
# to the host and beyond.  Nothing in the VM needs one, so there is none unless asked for.
case "${NET:-}" in
  "")   NIC=none ;;
  user) NIC=user,restrict=on ;;
  *)    die "NET=$NET is not known: NET=user for a restricted user network, unset for no network card" ;;
esac
# A kernel older than its patches is the classic way to chase a bug that is already fixed.
KERNEL="${KERNEL:-$BUILD/bzImage}"
for f in "$ROOT"/kernel/*; do
  [ "$f" -nt "$KERNEL" ] && [ "${STALE_KERNEL:-0}" != 1 ] && \
    die "${KERNEL#$ROOT/} is older than kernel/${f##*/} - run 'make kernel' (or STALE_KERNEL=1 to start anyway)"
done

# eMMC backing: with the navigation partition spliced in (device-mapper, no copy) or the plain image
# (the UNECE variant encrypts its data partitions, so it gets a state file of its own).  Which
# overlay, whether it still fits its base and whether it is a new one: unit_state in common.sh,
# shared with start.sh, which needs the answer before it starts the emulator.
unit_state
echo "eMMC: $BASE (+ $(basename "$OVL"))   kernel: ${KERNEL#$ROOT/} ($(date -r "$KERNEL" '+%F %H:%M'))"
# Started alone, the emulator is started by hand, and without --state it keeps another memory file
# (run/mcu_state.json) than this unit's.
[ "${NOEXEC:-0}" = 1 ] || echo "MCU:  sudo python3 mcu/mcu_emu.py --run $RUN --state $MCU_STATE"
[ $DRY = 1 ] || sudo rm -f "$RUN"/{micom,console,gps,bt,sh,qmp}.sock

# Storage model.  virtio (default): the eMMC image is a virtio-blk disk the VM kernel names mmcblk0.
KIT=(-drive if=none,id=kit,format=raw,readonly=on,file="${VMKIT:-$BUILD/vmkit.img}" -device virtio-blk-pci,drive=kit)
# Exchange disk: tools/push.sh writes a tar archive into it, the observer shell reads it (serial "devx").
[ -f "$RUN/dev.img" ] || [ $DRY = 1 ] || truncate -s 64M "$RUN/dev.img"
KIT+=(-drive if=none,id=devx,format=raw,cache=none,file="$RUN/dev.img" -device virtio-blk-pci,drive=devx,serial=devx)
EMMC=(-drive if=none,id=emmc0,format=qcow2,cache=unsafe,file="$OVL")
if [ "${STORAGE:-virtio}" = emmc ]; then
  DISKS=(-device sdhci-pci,id=sdhci0 "${EMMC[@]}" -device emmc,drive=emmc0 "${KIT[@]}"); KITDEV=/dev/vda; STO=""
else
  DISKS=("${EMMC[@]}" -device virtio-blk-pci,drive=emmc0 "${KIT[@]}"); KITDEV=/dev/vdb; STO="virtio_blk.mmc_index=0"
fi
MODARG=""; [ -n "${MODS:-}" ] && MODARG="vm.mods=$(echo $MODS | tr ' ' ',')"
# DRM=1 is not a kernel parameter: the kernel hands what it does not know to init as environment,
# and the firmware's compositor takes its buffer sharing (wl_drm, "ivi share") from that switch.
# The navigation shows its map through it (mesa/patch_share_surface.py, docs/NOTES.md).
SHARE="DRM=1"; [ "${MAP_SHARE:-1}" = 0 ] && SHARE=""
VM="$MODARG $SHARE console=ttyS5,115200 printk.devkmsg=on security=smack virtio_input.touchscreen=1 virtio_gpu.panel_width=$SCREEN_W virtio_gpu.panel_height=$SCREEN_H $STO vm.kit=$KITDEV vm.debugtty=ttyS4 vm.cantty=ttyS6 ${VM_EXTRA:-}"

SUDO=""
python3 -c "import os;os.close(os.open('/dev/kvm',os.O_RDWR))" 2>/dev/null || SUDO="sudo"
[ "$BASE" = /dev/mapper/i5-emmc ] && SUDO="sudo"            # the composed device is root-only
# Window: the guest has one fixed panel mode, so the window follows the guest (1:1) instead of
# QEMU's default of scaling the guest into whatever size the window has; the pointer stays visible
# (the guest only knows touches and draws no cursor).  GTK_OPTS adds or overrides options.
DISP="gtk,zoom-to-fit=off,show-cursor=on${GTK_OPTS:+,$GTK_OPTS}"; [ "${HEADLESS:-0}" = 1 ] && DISP=none
VNC_ARGS=(); [ -n "${VNC:-}" ] && VNC_ARGS=(-vnc "$VNC")
# GPU=gl (experiment, docs/NOTES.md "A GPU-backed display"): the virtio GPU with 3D, drawn by the
# host's GL.  It needs a window (the host has no render node for a display without one) and a kit
# disk whose GL stack has the virtio driver (VMKIT=).
VGA=virtio-vga
if [ "${GPU:-}" = gl ]; then
  [ "${HEADLESS:-0}" != 1 ] || die "GPU=gl needs a window: not with HEADLESS=1"
  VGA=virtio-vga-gl; DISP="gtk,gl=on,zoom-to-fit=off,show-cursor=on${GTK_OPTS:+,$GTK_OPTS}"
elif [ -n "${GPU:-}" ]; then die "GPU=$GPU is not known (gl, or nothing)"; fi

EXEC=exec; [ "${NOEXEC:-0}" = 1 ] && EXEC=""
# DRYRUN: the command line as it would be run, one shell-quoted line
show() { local a s=""; for a; do [[ $a =~ ^[A-Za-z0-9_./:=,@%+-]+$ ]] || a="${a@Q}"; s+="$a "; done; echo "${s% }"; }
[ $DRY = 1 ] && EXEC=show
NOREB=""; on "${NOREBOOT:-}" && NOREB=-no-reboot
$EXEC $SUDO qemu-system-x86_64 \
  -machine q35 -accel kvm -cpu host -m "$VM_MEM" -smp "$VM_SMP" \
  -kernel "$KERNEL" -initrd "$BUILD/initramfs.gz" \
  -append "$STOCK_CMDLINE $MICOM_PARAMS $VM" \
  "${DISKS[@]}" \
  -device "$VGA",xres="$SCREEN_W",yres="$SCREEN_H" \
  -device virtio-tablet-pci \
  -display "$DISP" \
  "${VNC_ARGS[@]}" \
  -serial unix:"$RUN/bt.sock",server=on,wait=off \
  -serial unix:"$RUN/micom.sock",server=on,wait=off \
  -serial unix:"$RUN/console.sock",server=on,wait=off \
  -serial unix:"$RUN/gps.sock",server=on,wait=off \
  -chardev socket,id=dbg,path="$RUN/sh.sock",server=on,wait=off -device pci-serial,chardev=dbg \
  -chardev file,id=klog,path="$RUN/serial.log" -device pci-serial,chardev=klog \
  -chardev socket,id=can,path="$RUN/can.sock",server=on,wait=off -device pci-serial,chardev=can \
  -qmp unix:"$RUN/qmp.sock",server=on,wait=off \
  -nic "$NIC" \
  $NOREB
exit
}
