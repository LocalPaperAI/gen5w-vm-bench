#!/usr/src/vmkit/bin/busybox sh
# vmkit/apply.sh — applies the VM deviations to the (read-only, unmodified) firmware root.
# Runs inside the initramfs, before switch_root; $1 = mounted firmware root.
#
# Every deviation is a bind mount, so the complete list is visible at runtime in
# /proc/self/mountinfo and nothing on the firmware root partition is changed.
#
#  1. Graphics userspace.  The firmware ships Intel-only GL (i965 on Apollo Lake).  The VM has a
#     virtio-gpu, so the GL/GBM/DRM/Wayland libraries are replaced by a software Mesa
#     (llvmpipe via kms_swrast) kept on the vmkit disk under /usr/src/mesa.
#  2. Weston backend.  The firmware's weston.ini selects ias-backend.so (Intel Automotive
#     Solutions, i915-only).  The firmware's own drm-backend.so is bound in its place.
R=$1
BB=/usr/src/vmkit/bin/busybox
K=/usr/src/mesa/lib                                # Mesa llvmpipe kit (scripts/build_mesa.sh)
log() { echo "vmkit: $*" > /dev/kmsg; }
inroot() { chroot "$R" $BB "$@"; }

DONE=" "
n_bind=0
for f in "$R"$K/*.so*; do
  n=${f##*/}
  src=$(inroot readlink -f "$K/$n" 2>/dev/null) || continue
  [ -f "$R$src" ] || continue                      # dangling dev symlink in the kit
  for d in /usr/lib /lib; do
    [ -e "$R$d/$n" ] || [ -L "$R$d/$n" ] || continue
    dst=$(inroot readlink -f "$d/$n" 2>/dev/null) || continue
    [ -f "$R$dst" ] || continue
    case "$DONE" in *" $dst "*) continue;; esac
    mount --bind "$R$src" "$R$dst" && { DONE="$DONE$dst "; n_bind=$((n_bind+1)); log "bind $src -> $dst"; }
  done
done
log "graphics userspace: $n_bind library files bound from $K"

W=/usr/lib/weston
if [ -f "$R$W/ias-backend.so" ] && [ -f "$R$W/drm-backend.so" ]; then
  mount --bind "$R$W/drm-backend.so" "$R$W/ias-backend.so" && log "bind $W/drm-backend.so -> $W/ias-backend.so"
fi

#  3. Vehicle CAN.  The unit receives the car's M-CAN on the SocketCAN interface "can0" (read by
#     the firmware's CANService).  Here it is a virtual CAN interface; frames are put on it with
#     tools/can.sh (vmkit/bin/vmcan).  What the unit sends still goes through the microcontroller.
if inroot ip link add dev can0 type vcan 2>/dev/null && inroot ip link set can0 up; then log "can0: virtual CAN interface"
else log "can0: could not be created"; fi

#  4. Optional mods (custom/ in the repository folder, enabled with MODS="name …" at start -> vm.mods=name,…).
#     Each file under /usr/src/mods/<name>/root/ is bound over the firmware file of the same path.
MODS=
for a in $(cat /proc/cmdline 2>/dev/null); do case "$a" in vm.mods=*) MODS=${a#vm.mods=} ;; esac; done
for m in $(echo "$MODS" | tr ',' ' '); do
  D="$R/usr/src/mods/$m/root"
  [ -d "$D" ] || { log "mod $m: not on the vmkit disk"; continue; }
  for f in $(cd "$D" && find . -type f); do
    f=${f#.}
    if [ -f "$R$f" ]; then mount --bind "$D$f" "$R$f" && log "mod $m: bind $f"
    else log "mod $m: $f does not exist in the firmware, skipped"; fi
  done
done
