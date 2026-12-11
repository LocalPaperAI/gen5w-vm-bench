#!/bin/bash
# Build the two VM-side artefacts:
#   build/vmkit.img      ext4 disk the initramfs mounts read-only on the firmware's (empty) /usr/src:
#                        /usr/src/mesa   software GL (scripts/build_mesa.sh)
#                        /usr/src/vmkit  busybox + apply.sh (the bind-mount list) + guest/tools
#                        /usr/src/mods   optional mods (scripts/build_mods.sh)
#   build/initramfs.gz   static busybox + guest/init-initramfs.sh as /init
# Nothing here is written into the firmware's partitions.
set -euo pipefail
source "$(dirname "$0")/common.sh"; need docker mkfs.ext4 cpio gzip
[ -d "$BUILD/mesa-kit/mesa/lib/dri" ] || die "GL kit missing - run scripts/build_mesa.sh first"
if [ ! -x "$BUILD/busybox" ]; then          # static busybox from Debian (not kept in the repository)
  sudo docker run --rm -v "$BUILD":/out -e OWNER="$(id -u):$(id -g)" debian:12 bash -ec '
    apt-get update >/dev/null; apt-get install -y --no-install-recommends busybox-static >/dev/null
    cp /bin/busybox /out/busybox; chown $OWNER /out/busybox'
fi
# small tools for the observer shell (guest/tools/*.c), built static
if [ ! -f "$BUILD/guest-tools.stamp" ] || [ -n "$(find "$ROOT/guest/tools" -name '*.c' -newer "$BUILD/guest-tools.stamp")" ]; then
  mkdir -p "$BUILD/guest-tools"
  sudo docker run --rm -v "$BUILD/guest-tools":/out -v "$ROOT/guest/tools":/src:ro -e OWNER="$(id -u):$(id -g)" debian:12 bash -ec '
    apt-get update >/dev/null; apt-get install -y --no-install-recommends gcc libc6-dev linux-libc-dev >/dev/null
    for f in /src/*.c; do gcc -static -O2 -Wall -o /out/$(basename $f .c) $f; done; chown -R $OWNER /out'
  touch "$BUILD/guest-tools.stamp"
fi
applets="$("$BUILD/busybox" --list)"
for a in switch_root chroot setsid readlink mount sh; do grep -qx "$a" <<<"$applets" || die "busybox lacks $a"; done

STAGE="$BUILD/vmkit-stage"; rm -rf "$STAGE"; mkdir -p "$STAGE/vmkit/bin"
cp -a "$BUILD/mesa-kit/mesa" "$STAGE/mesa"
cp "$BUILD/busybox" "$STAGE/vmkit/bin/busybox"; chmod 755 "$STAGE/vmkit/bin/busybox"
cp "$ROOT/guest/apply.sh" "$STAGE/vmkit/apply.sh"; chmod 755 "$STAGE/vmkit/apply.sh"
cp "$BUILD"/guest-tools/* "$STAGE/vmkit/bin/"
[ -d "$BUILD/mods" ] && cp -a "$BUILD/mods" "$STAGE/mods"      # optional mods (scripts/build_mods.sh)
( cd "$STAGE" && find . -type f -exec sha256sum {} + | sort -k2 ) > "$BUILD/vmkit.manifest"
kb=$(du -sk "$STAGE" | cut -f1); rm -f "$BUILD/vmkit.img"; truncate -s $(( (kb * 13 / 10 / 1024) + 64 ))M "$BUILD/vmkit.img"
sudo mkfs.ext4 -q -F -L vmkit -O "^metadata_csum,^orphan_file,^metadata_csum_seed,^64bit" -E root_owner=0:0 -d "$STAGE" "$BUILD/vmkit.img"
sudo chown "$(id -u):$(id -g)" "$BUILD/vmkit.img"

I="$BUILD/initramfs-stage"; rm -rf "$I"; mkdir -p "$I"/{bin,dev,proc,sys,newroot}
cp "$BUILD/busybox" "$I/bin/busybox"; chmod 755 "$I/bin/busybox"
cp "$ROOT/guest/init-initramfs.sh" "$I/init"; chmod 755 "$I/init"
( cd "$I" && find . | cpio -o -H newc --quiet --owner=0:0 | gzip -9 ) > "$BUILD/initramfs.gz"
echo "VMKIT_DONE vmkit.img=$(du -h "$BUILD/vmkit.img" | cut -f1) initramfs=$(stat -c%s "$BUILD/initramfs.gz") bytes"
