#!/bin/bash
# Fast non-root vmkit.img builder for rapid custom/ mod iteration (~1.5s, zero sudo).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD="$ROOT/build"
STAGE="$BUILD/vmkit-stage"

# Run custom/*/mod.py directly against build/rootfs-ro (no slow rootfs.tar.gz re-extraction)
rm -rf "$BUILD/mods"
mkdir -p "$BUILD/mods"
for m in "$ROOT"/custom/*/mod.py; do
    [ -f "$m" ] || continue
    name="$(basename "$(dirname "$m")")"
    echo "building mod: $name"
    python3 "$m" "$BUILD/rootfs-ro" "$BUILD/mods/$name"
done

# Refresh mods inside existing vmkit-stage (preserving mesa + vmkit/bin)
if [ ! -x "$STAGE/vmkit/bin/busybox" ]; then
    rm -rf "$STAGE"
    mkdir -p "$STAGE/vmkit/bin"
    cp -a "$BUILD/mesa-kit/mesa" "$STAGE/mesa"
    cp "$BUILD/busybox" "$STAGE/vmkit/bin/busybox"; chmod 755 "$STAGE/vmkit/bin/busybox"
    cp "$ROOT/guest/apply.sh" "$STAGE/vmkit/apply.sh"; chmod 755 "$STAGE/vmkit/apply.sh"
    cp "$BUILD"/guest-tools/* "$STAGE/vmkit/bin/"
fi
rm -rf "$STAGE/mods"
cp -a "$BUILD/mods" "$STAGE/mods"

kb=$(du -sk "$STAGE" | cut -f1)
tmp_img="$BUILD/vmkit.img.new"
rm -f "$tmp_img"
truncate -s $(( (kb * 13 / 10 / 1024) + 64 ))M "$tmp_img"
/usr/sbin/mkfs.ext4 -q -F -L vmkit -O "^metadata_csum,^orphan_file,^metadata_csum_seed,^64bit" -E root_owner=0:0 -d "$STAGE" "$tmp_img"
mv -f "$tmp_img" "$BUILD/vmkit.img"
echo "VMKIT_FAST_DONE vmkit.img=$(du -h "$BUILD/vmkit.img" | cut -f1)"
