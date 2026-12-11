#!/bin/bash
# Prepare the navigation partition (/navi, mmcblk0p14).  Optional: without it the unit boots with an
# empty /navi (no navigation app, no GUI theme resources).
#
# Inputs (firmware/README.md):  firmware/navi.img  or  firmware/navi/   and   firmware/new_gui/
# The base image is not modified; these changes go into a copy-on-write snapshot (build/navi-stock.cow):
#   1. /Bin/AppNavi is the genuine executable (an image prepared for the earlier research VM carries it
#      as AppNavi.bin behind a wrapper; AppNavi.sign belongs to the genuine file).
#   2. /navi/Bin -> ../Bin   AppLauncher's table starts /navi/navi/Bin/AppNavi
#      (LOCFILE:/update/activeNaviPath::DEFAULT:/navi/navi::CAND1:/navi/navi_1::CAND2:/navi/navi_2),
#      ApplicationManager opens /navi/Bin/AppNavi; the link makes both firmware paths resolve.
#   3. /system/system/new_gui = the GUI resource set.  AppLauncher::makeSystemLink links
#      /navi/system/system/new_gui to /tmp/new_gui, which /app/share/images/new_gui points at.
#   4. root:root ownership.
#   5. the Smack label the firmware's list gives the navigation executable.
set -euo pipefail
source "$(dirname "$0")/common.sh"; need mkfs.ext4
M=/mnt/i5-navi-stock
"$ROOT/scripts/compose_emmc.sh" down >/dev/null 2>&1 || true

if [ -f "$FW/navi.img" ]; then
  real "$FW/navi.img" > "$BUILD/navi.base"
elif [ -d "$FW/navi" ]; then
  echo ">> building the navigation base image from firmware/navi/ …"
  kb=$(sudo du -sk "$(real "$FW/navi")" | cut -f1); mib=$(( kb / 1024 * 115 / 100 + 6144 ))   # room for the GUI set
  rm -f "$BUILD/navi-base.img"; truncate -s ${mib}M "$BUILD/navi-base.img"
  sudo mkfs.ext4 -q -F -L NAVI -E root_owner=0:0 -d "$(real "$FW/navi")" "$BUILD/navi-base.img"
  sudo chown "$(id -u):$(id -g)" "$BUILD/navi-base.img"
  echo "$BUILD/navi-base.img" > "$BUILD/navi.base"
elif [ -d "$FW/new_gui" ]; then
  echo ">> building /navi theme-only image from firmware/new_gui/ …"
  kb=$(sudo du -sk "$(real "$FW/new_gui")" | cut -f1); mib=$(( kb / 1024 * 115 / 100 + 256 ))
  STAGE="$BUILD/navi-gui-stage"; rm -rf "$STAGE"; mkdir -p "$STAGE/system/system/new_gui"
  cp -a "$(real "$FW/new_gui")/." "$STAGE/system/system/new_gui/"
  rm -f "$BUILD/navi-base.img"; truncate -s ${mib}M "$BUILD/navi-base.img"
  sudo mkfs.ext4 -q -F -L NAVI -E root_owner=0:0 -d "$STAGE" "$BUILD/navi-base.img"
  rm -rf "$STAGE"
  sudo chown "$(id -u):$(id -g)" "$BUILD/navi-base.img"
  echo "$BUILD/navi-base.img" > "$BUILD/navi.base"
  rm -f "$BUILD/navi-stock.cow"
  "$ROOT/scripts/compose_emmc.sh" up navi >/dev/null
  "$ROOT/scripts/compose_emmc.sh" down >/dev/null
  echo "NAVI_DONE (new_gui only) base=$(cat "$BUILD/navi.base")"
  exit 0
else
  rm -f "$BUILD/navi.base"; echo "no firmware/navi.img or firmware/navi/ - skipping (empty /navi)"; exit 0
fi
rm -f "$BUILD/navi-stock.cow"
"$ROOT/scripts/compose_emmc.sh" up navi >/dev/null
sudo mkdir -p $M; sudo mount /dev/mapper/i5-navi-stock $M
trap 'sudo umount $M 2>/dev/null || true' EXIT

[ -d $M/Bin ] || die "navigation image has no /Bin directory (see firmware/README.md for the expected layout)"
if [ -f $M/Bin/AppNavi.bin ]; then
  echo "restoring genuine AppNavi ($(sudo stat -c%s $M/Bin/AppNavi.bin) bytes) over the wrapper"
  sudo mv -f $M/Bin/AppNavi.bin $M/Bin/AppNavi
fi
sudo head -c 4 $M/Bin/AppNavi | grep -q ELF || die "/Bin/AppNavi is not an ELF executable"
sudo mkdir -p $M/navi; [ -e $M/navi/Bin ] || sudo ln -s ../Bin $M/navi/Bin
sudo chown -R 0:0 $M/Bin $M/navi
if [ ! -d $M/system/system/new_gui ]; then
  if [ -d "$FW/new_gui" ]; then
    G="$(real "$FW/new_gui")"
    echo "copying GUI resources ($(du -sh "$G" | cut -f1)) to /navi/system/system/new_gui …"
    sudo mkdir -p $M/system/system/new_gui; sudo cp -a "$G/." $M/system/system/new_gui/; sudo chown -R 0:0 $M/system
  else
    echo "!! firmware/new_gui/ not provided - the UI will miss its theme images"
  fi
fi
# Smack label of the navigation executable, from the firmware root's own list (scripts/smack_labels.py)
if [ -f "$FW/rootfs.tar.gz" ]; then
  [ -s "$BUILD/smack-relabel-ro.sh" ] || tar xzf "$(real "$FW/rootfs.tar.gz")" -O ./etc/smack-relabel-ro.sh > "$BUILD/smack-relabel-ro.sh" 2>/dev/null || true
  [ -s "$BUILD/smack-relabel-ro.sh" ] && sudo python3 "$ROOT/scripts/smack_labels.py" --navi $M --list "$BUILD/smack-relabel-ro.sh"
fi
sync
echo "AppNavi: $(sudo stat -c '%s bytes' $M/navi/Bin/AppNavi)   /navi: $(sudo ls $M | tr '\n' ' ')"
sudo umount $M; trap - EXIT
"$ROOT/scripts/compose_emmc.sh" down >/dev/null
echo "NAVI_DONE base=$(cat "$BUILD/navi.base") cow=$(du -h "$BUILD/navi-stock.cow" | cut -f1)"
