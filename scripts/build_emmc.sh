#!/bin/bash
# Build the unit's eMMC image with the partition numbers the firmware hard-codes
# (root=/dev/mmcblk0p3, /etc/fstab_emmc, /etc/fsck_rw_partitions_v2.sh):
#
#   p3   /            the firmware root, extracted UNMODIFIED from firmware/rootfs.tar.gz, then given
#                     the Smack labels of the firmware's own list (as its software update does)
#   p6   /vr   p15 /navi2   p17 /space          empty ext4 (read-only mounts)
#   p8   /log_data  p9 /update  p10 /voicememo  p12 /Data  p13 backup     blank ext4
#   p11  /rw_data     blank ext4 - the firmware's own /etc/fsck_rw_data_recovery.sh restores the
#                     factory /etc/mango-rwdata.tar.gz into it on first boot
#   p14  /navi        empty ext4, sized for the navigation image so compose_emmc.sh can splice it in
#   p1,p2,p4,p5,p7,p16  placeholders (boot / alternate slots, never mounted by userland)
#
# Nothing VM-specific is written into any partition.  Output: build/emmc.img (sparse)
set -euo pipefail
source "$(dirname "$0")/common.sh"; need sgdisk mkfs.ext4 losetup tar
SRC="$FW/rootfs.tar.gz"; OUT="$BUILD/emmc.img"
[ -f "$SRC" ] || die "missing $SRC (see firmware/README.md)"
"$ROOT/scripts/compose_emmc.sh" down >/dev/null 2>&1 || true
# Unit state files are copy-on-write layers over this image; they cannot be used with a new one.
if ls "$RUN"/emmc*overlay*.qcow2 >/dev/null 2>&1; then
  mkdir -p "$RUN/stale"; sudo mv "$RUN"/emmc*overlay*.qcow2 "$RUN/stale/"
  echo "!! the eMMC image is being rebuilt: existing unit state moved to run/stale/ (the next start is a factory-fresh unit)"
fi

NAVI_MIB=64
if [ -s "$BUILD/navi.base" ]; then b=$(stat -Lc%s "$(cat "$BUILD/navi.base")"); NAVI_MIB=$(( (b + 1048575) / 1048576 )); fi
# name:sizeMiB:fs
PARTS=( "boot_a:64:none" "boot_b:64:none" "rootfs:4096:ext4" "misc:16:none" "rootfs_alt:16:none"
        "vr:64:ext4" "rsv7:16:none" "log_data:512:ext4" "update:512:ext4" "voicememo:64:ext4"
        "rw_data:2048:ext4" "data:512:ext4" "backup:128:ext4" "navi:${NAVI_MIB}:ext4" "navi2:64:ext4"
        "rsv16:16:none" "space:256:ext4" )
total=64; for p in "${PARTS[@]}"; do IFS=: read -r _ mib _ <<<"$p"; total=$((total+mib)); done
gib=8; while [ $((gib*1024)) -lt $total ]; do gib=$((gib*2)); done     # power of two: QEMU's eMMC model needs it
rm -f "$OUT"; truncate -s ${gib}G "$OUT"
SG=(); for p in "${PARTS[@]}"; do IFS=: read -r name mib fs <<<"$p"; SG+=(-n "0:0:+${mib}M" -c "0:${name}" -t "0:8300"); done
sgdisk -a 2048 "${SG[@]}" "$OUT" >/dev/null

LOOP=$(sudo losetup -fP --show "$OUT"); trap 'sudo umount /mnt/i5-emmc 2>/dev/null || true; sudo losetup -d $LOOP 2>/dev/null || true' EXIT
sleep 1
# ext4 features limited to what the firmware's e2fsprogs (fsck/tune2fs at every boot) understands
MKFS=(-q -F -O "^metadata_csum,^orphan_file,^metadata_csum_seed,^64bit" -E lazy_itable_init=1,lazy_journal_init=1)
i=0; for p in "${PARTS[@]}"; do i=$((i+1)); IFS=: read -r name mib fs <<<"$p"
  [ "$fs" = ext4 ] && sudo mkfs.ext4 "${MKFS[@]}" -L "$name" "${LOOP}p${i}"; done
sudo mkdir -p /mnt/i5-emmc; sudo mount "${LOOP}p3" /mnt/i5-emmc
echo ">> extracting the firmware root into partition 3 (unmodified) …"
sudo tar xpzf "$(real "$SRC")" --numeric-owner -C /mnt/i5-emmc
sudo rmdir /mnt/i5-emmc/lost+found 2>/dev/null || true
# Smack labels as the unit's software update leaves them (the firmware's own list, scripts/smack_labels.py)
sudo python3 "$ROOT/scripts/smack_labels.py" --root /mnt/i5-emmc
[ -x /mnt/i5-emmc/lib/systemd/esinit ] || die "the tarball has no /lib/systemd/esinit - is this the unit's root filesystem?"
echo "   esinit sha256 $(sudo sha256sum /mnt/i5-emmc/lib/systemd/esinit | cut -c1-16)…  files: $(sudo find /mnt/i5-emmc -xdev | wc -l)"
sudo umount /mnt/i5-emmc; sudo losetup -d "$LOOP"; trap - EXIT
echo "EMMC_DONE ${gib} GiB virtual, $(du -h "$OUT" | cut -f1) used, /navi partition ${NAVI_MIB} MiB"
