#!/bin/bash
# Build the VM kernel: mainline Linux $KERNEL_VERSION (the vendor kernel only runs on the unit's
# Apollo Lake board) plus the small additions in kernel/:
#   micom_params.c / lge_board_params.c  the /sys/module/{micom,lge_board}/parameters files the firmware reads
#   patch_smack_bringup_switch.py        the vendor's Smack "permissive" switch
#   patch_virtio_mmcblk_name.py          a virtio disk registered under the eMMC name mmcblk0
#   patch_virtio_touchscreen.py          QEMU's tablet presented as a touchscreen
#   patch_virtio_gpu_panel.py            one fixed display mode, like the unit's panel
# Output: build/bzImage        (docker, ~8 min)
set -euo pipefail
source "$(dirname "$0")/common.sh"; need docker
"$ROOT/scripts/fetch_sources.sh" kernel    # download (if not cached) and verify the tarball, on the host
sudo docker run --rm -v "$BUILD":/out -v "$ROOT/kernel":/src:ro -v "$ROOT/config":/conf:ro -e V="$KERNEL_VERSION" debian:12 bash -euc '
  export DEBIAN_FRONTEND=noninteractive
  apt-get update >/dev/null
  apt-get install -y --no-install-recommends build-essential bc bison flex libssl-dev libelf-dev wget xz-utils \
     ca-certificates kmod cpio python3-minimal >/dev/null
  cd /tmp
  T=/out/src-cache/linux-$V.tar.xz
  ( cd /out/src-cache && grep "  linux-$V.tar.xz\$" /conf/sources.sha256 | sha256sum -c - )   # nothing is downloaded here
  tar xf $T; cd linux-$V
  cp /src/micom_params.c drivers/misc/micom.c;         echo "obj-y += micom.o"     >> drivers/misc/Makefile
  cp /src/lge_board_params.c drivers/misc/lge_board.c; echo "obj-y += lge_board.o" >> drivers/misc/Makefile
  for p in /src/patch_*.py; do python3 $p .; done
  make defconfig >/dev/null
  ./scripts/config \
    --enable DRM --enable DRM_KMS_HELPER --enable DRM_FBDEV_EMULATION --enable DRM_GEM_SHMEM_HELPER \
    --enable VIRTIO --enable VIRTIO_PCI --enable VIRTIO_MMIO --enable VIRTIO_BLK --enable VIRTIO_NET \
    --enable VIRTIO_GPU --enable DRM_VIRTIO_GPU --enable VIRTIO_INPUT --enable VIRTIO_CONSOLE \
    --enable EXT4_FS --enable EXT4_USE_FOR_EXT2 --enable EXT4_FS_POSIX_ACL --enable EXT4_FS_SECURITY \
    --enable TMPFS --enable TMPFS_POSIX_ACL --enable TMPFS_XATTR --enable DEVTMPFS --enable DEVTMPFS_MOUNT \
    --enable FB --enable FRAMEBUFFER_CONSOLE --enable VT \
    --enable SECURITY --enable SECURITY_SMACK --disable SECURITY_SELINUX --enable DEFAULT_SECURITY_SMACK \
    --enable SOFTLOCKUP_DETECTOR --enable HARDLOCKUP_DETECTOR --enable PRINTK_TIME \
    --enable INOTIFY_USER --enable SIGNALFD --enable EVENTFD --enable TIMERFD --enable EPOLL --enable FHANDLE \
    --enable INPUT_EVDEV --enable INPUT_UINPUT --enable BLK_DEV_INITRD --enable RD_GZIP \
    --enable CGROUPS --enable CGROUP_SCHED --enable CGROUP_FREEZER --enable CGROUP_DEVICE --enable CGROUP_CPUACCT \
    --enable AUTOFS_FS --enable AUTOFS4_FS --enable ZSMALLOC --enable ZRAM --enable CRYPTO_LZO \
    --enable MMC --enable MMC_BLOCK --enable MMC_SDHCI --enable MMC_SDHCI_PCI \
    --enable SERIAL_8250 --enable SERIAL_8250_CONSOLE --enable SERIAL_8250_PCI --enable DM_CRYPT --enable BLK_DEV_DM \
    --enable CAN --enable CAN_RAW --enable CAN_BCM --enable CAN_GW --enable CAN_VCAN --enable CAN_DEV --enable NET \
    --enable OVERLAY_FS --enable SQUASHFS --enable FUSE_FS --enable BLK_DEV_LOOP --enable TUN \
    --enable SOUND --enable SND --enable SND_DUMMY --enable SND_ALOOP --enable SND_HRTIMER \
    --set-str LSM "landlock,lockdown,yama,integrity,smack,bpf" \
    --set-val SERIAL_8250_NR_UARTS 8 --set-val SERIAL_8250_RUNTIME_UARTS 8
  make olddefconfig >/dev/null
  grep -E "CONFIG_(SECURITY_SMACK|DRM_VIRTIO_GPU|VIRTIO_BLK|VIRTIO_INPUT|SERIAL_8250_RUNTIME_UARTS|ZRAM|AUTOFS_FS|CGROUPS|BLK_DEV_INITRD)=" .config > /out/kernel.config-summary
  make -j"$(nproc)" bzImage > /out/kernel-build.log 2>&1 || { tail -30 /out/kernel-build.log; exit 1; }
  cp arch/x86/boot/bzImage /out/bzImage.new && mv /out/bzImage.new /out/bzImage
  echo "KERNEL_DONE $(stat -c%s /out/bzImage) bytes"
'
sudo chown "$(id -u):$(id -g)" "$BUILD/bzImage" "$BUILD"/kernel* 2>/dev/null || true
