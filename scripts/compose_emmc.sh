#!/bin/bash
# Compose the unit's eMMC as one block device, without copying the (tens of GB) navigation partition:
#
#   /dev/mapper/i5-navi-stock = navi base image (read-only origin) + build/navi-stock.cow (dm-snapshot)
#   /dev/mapper/i5-emmc       = build/emmc.img with partition 14 replaced by i5-navi-stock (dm-linear)
#
# The navi base image is never written: build_navi.sh's layout changes live in the COW file, the
# unit's own writes in its qcow2 overlay (run/).   Usage: compose_emmc.sh up [navi] | down | status
set -euo pipefail
source "$(dirname "$0")/common.sh"; need losetup dmsetup sgdisk blockdev
EMMC="$BUILD/emmc.img"; COW="$BUILD/navi-stock.cow"; COW_GIB=10
NAVI=""; [ -s "$BUILD/navi.base" ] && NAVI="$(cat "$BUILD/navi.base")"

loop_of() { sudo losetup -j "$(real "$1")" | head -1 | cut -d: -f1; }
ensure_loop() { local l; l=$(loop_of "$1"); [ -n "$l" ] || l=$(sudo losetup -f --show $2 "$(real "$1")"); echo "$l"; }

up_navi() {
  [ -e /dev/mapper/i5-navi-stock ] && return 0
  [ -n "$NAVI" ] && [ -f "$NAVI" ] || die "no navigation base image (run scripts/build_navi.sh)"
  [ -f "$COW" ] || truncate -s ${COW_GIB}G "$COW"
  local lo lc n; lo=$(ensure_loop "$NAVI" -r); lc=$(ensure_loop "$COW" ""); n=$(sudo blockdev --getsz "$lo")
  sudo dmsetup create i5-navi-stock --table "0 $n snapshot $lo $lc P 256"
}
up_emmc() {
  [ -e /dev/mapper/i5-emmc ] && return 0
  up_navi
  local le start psz total nsz table
  le=$(ensure_loop "$EMMC" -r)
  start=$(sgdisk -i 14 "$EMMC" | awk '/First sector/{print $3}'); psz=$(sgdisk -i 14 "$EMMC" | awk '/Partition size/{print $3}')
  total=$(sudo blockdev --getsz "$le"); nsz=$(sudo blockdev --getsz /dev/mapper/i5-navi-stock)
  [ "$nsz" -le "$psz" ] || die "partition 14 ($psz sectors) is smaller than the navi image ($nsz) - rebuild build/emmc.img"
  table="0 $start linear $le 0
$start $nsz linear /dev/mapper/i5-navi-stock 0"
  [ "$nsz" -lt "$psz" ] && table="$table
$((start+nsz)) $((psz-nsz)) zero"
  table="$table
$((start+psz)) $((total-start-psz)) linear $le $((start+psz))"
  sudo dmsetup create i5-emmc --readonly --table "$table"
}
case "${1:-status}" in
  up)   if [ "${2:-emmc}" = navi ]; then up_navi; else up_emmc; fi; sudo dmsetup status 2>/dev/null | grep -E "^i5-" || true ;;
  down) for d in i5-emmc i5-navi-stock; do [ -e /dev/mapper/$d ] && sudo dmsetup remove $d; done
        for f in "$EMMC" "$NAVI" "$COW"; do [ -n "$f" ] && [ -e "$f" ] && { l=$(loop_of "$f"); [ -n "$l" ] && sudo losetup -d "$l"; }; done
        echo "composition removed" ;;
  status) sudo dmsetup status 2>/dev/null | grep -E "^i5-" || echo "not composed" ;;
  *) die "usage: $0 up [navi] | down | status" ;;
esac
