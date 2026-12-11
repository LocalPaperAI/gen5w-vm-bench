#!/bin/busybox sh
# initramfs /init for the stock-init IONIQ 5 head-unit VM.
#
# Purpose: do what the vendor boot chain does before userland (mount the root named on the
# kernel command line, provide /dev), apply the VM deviations as bind mounts (vmkit), then hand
# over to the init named on the kernel command line — the firmware's own /lib/systemd/esinit.
BB=/bin/busybox
$BB mount -t proc proc /proc
$BB mount -t sysfs sysfs /sys
$BB mount -t devtmpfs devtmpfs /dev
say() { echo "vm-initramfs: $*" > /dev/kmsg; }

ROOTDEV=; INIT=/sbin/init; VMKIT=; DBG=; CAN=
for a in $($BB cat /proc/cmdline); do
  case "$a" in
    root=*)        ROOTDEV=${a#root=} ;;
    init=*)        INIT=${a#init=} ;;
    vm.kit=*)      VMKIT=${a#vm.kit=} ;;
    vm.debugtty=*) DBG=${a#vm.debugtty=} ;;
    vm.cantty=*)   CAN=${a#vm.cantty=} ;;
  esac
done

i=0; while [ ! -b "$ROOTDEV" ] && [ $i -lt 100 ]; do $BB sleep 0.1; i=$((i+1)); done
[ -b "$ROOTDEV" ] || { say "root device $ROOTDEV did not appear"; exec $BB sh; }
$BB mkdir -p /newroot
$BB mount -t ext4 -o ro "$ROOTDEV" /newroot || { say "cannot mount $ROOTDEV"; exec $BB sh; }
say "firmware root $ROOTDEV mounted read-only"

if [ -n "$VMKIT" ]; then
  i=0; while [ ! -b "$VMKIT" ] && [ $i -lt 50 ]; do $BB sleep 0.1; i=$((i+1)); done
  if $BB mount -t ext4 -o ro "$VMKIT" /newroot/usr/src; then
    say "vmkit $VMKIT mounted on /usr/src"
    $BB sh /newroot/usr/src/vmkit/apply.sh /newroot
  else
    say "vmkit $VMKIT NOT mounted - booting without VM deviations"
  fi
fi

# devtmpfs is a single instance; mounting it again gives the firmware root the same /dev
# (the vendor kernel does this itself: CONFIG_DEVTMPFS_MOUNT).
$BB mount -t devtmpfs devtmpfs /newroot/dev
# VM-only observer shell on an extra serial port (not one of the firmware's ttyS0-3).
# It runs under the Smack label "Privileged": the firmware restricts the capability to override
# Smack to that label (onlycap), and on a UNECE unit Smack is enforcing, so a root shell with the
# default label could neither read the logs nor signal the applications.
if [ -n "$DBG" ] && [ -c "/dev/$DBG" ] && [ -x /newroot/usr/src/vmkit/bin/busybox ]; then
  ( echo -n Privileged > /proc/self/attr/current 2>/dev/null
    exec $BB chroot /newroot /usr/src/vmkit/bin/busybox setsid /usr/src/vmkit/bin/busybox sh -c \
    "export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/app/bin:/usr/src/vmkit/bin PAGER=cat SYSTEMD_PAGER=cat; cd /; while :; do /usr/src/vmkit/bin/busybox sh </dev/$DBG >/dev/$DBG 2>&1; /usr/src/vmkit/bin/busybox sleep 1; done" ) </dev/null >/dev/null 2>&1 &
  say "observer shell on $DBG"
fi
# VM-only relay between the unit's CAN interface (can0, created by apply.sh) and another extra
# serial port; the host end is tools/canbridge.py.  Same label as the observer shell, whose
# "vmcan send" it replaces: frames must reach the sockets of the firmware's labelled applications.
if [ -n "$CAN" ] && [ -c "/dev/$CAN" ] && [ -x /newroot/usr/src/vmkit/bin/vmcan ]; then
  ( echo -n Privileged > /proc/self/attr/current 2>/dev/null
    exec $BB chroot /newroot /usr/src/vmkit/bin/busybox setsid /usr/src/vmkit/bin/busybox sh -c \
    "cd /; while :; do /usr/src/vmkit/bin/vmcan bridge /dev/$CAN; /usr/src/vmkit/bin/busybox sleep 2; done" ) </dev/null >/dev/null 2>&1 &
  say "CAN bridge on $CAN"
fi
say "switch_root -> $INIT"
$BB umount /proc /sys
$BB umount -l /dev
exec $BB switch_root /newroot "$INIT"
