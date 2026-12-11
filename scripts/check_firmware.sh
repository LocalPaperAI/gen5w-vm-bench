#!/bin/bash
# Check that the firmware inputs are in place (firmware/README.md) and the host has what is needed.
set -uo pipefail
source "$(dirname "$0")/common.sh"
ok=1
need docker qemu-system-x86_64 qemu-img sgdisk mkfs.ext4 losetup dmsetup cpio python3 sudo
if [ -f "$FW/rootfs.tar.gz" ]; then echo "firmware/rootfs.tar.gz   $(du -hL "$FW/rootfs.tar.gz" | cut -f1)"
else echo "!! firmware/rootfs.tar.gz missing (required)"; ok=0; fi
if   [ -f "$FW/navi.img" ]; then echo "firmware/navi.img        $(du -hL --apparent-size "$FW/navi.img" | cut -f1)"
elif [ -d "$FW/navi" ];     then echo "firmware/navi/           directory"
else echo "-- no navigation partition (firmware/navi.img or firmware/navi/): the unit boots with an empty /navi"; fi
if [ -d "$FW/new_gui" ]; then echo "firmware/new_gui/        $(ls "$FW/new_gui/" | tr '\n' ' ')"
else echo "-- no firmware/new_gui/: the UI will miss its theme images"; fi
[ -r /dev/kvm ] || sudo -n test -r /dev/kvm 2>/dev/null || { echo "!! no KVM (/dev/kvm)"; ok=0; }
[ $ok = 1 ] || exit 1
