#!/usr/bin/env python3
"""Let one virtio-blk disk carry the firmware's eMMC device name (mmcblk0).

The firmware hard-codes /dev/mmcblk0pN (kernel command line, fstab_emmc, eMMC check scripts).
QEMU's emulated SD/eMMC host reads at ~1.5 MB/s in this VM, about 100x slower than the unit's
eMMC, which stretches the launcher's per-app verification from well under a second to 10-80 s and
trips its start-up deadlines.  virtio-blk has realistic throughput; this patch only changes the
*name* the selected disk registers under:  virtio_blk.mmc_index=<n>  ->  disk n is "mmcblk0"
(partitions mmcblk0p1…).

Usage: patch_virtio_mmcblk_name.py <kernel-source-dir>
"""
import re, sys
p = f"{sys.argv[1]}/drivers/block/virtio_blk.c"
s = open(p).read()
a = "\tvirtblk_name_format(\"vd\", index, vblk->disk->disk_name, DISK_NAME_LEN);\n"
assert a in s, "name-format call not found"
s = s.replace(a, a + "\tif (index == virtblk_mmc_index)\n\t\tstrscpy(vblk->disk->disk_name, \"mmcblk0\", DISK_NAME_LEN);\n", 1)
m = re.search(r"\nstatic int virtblk_probe\(struct virtio_device \*vdev\)\n", s)
assert m, "virtblk_probe not found"
decl = ("\n/* VM: index of the virtio disk that is presented under the eMMC name \"mmcblk0\" */\n"
        "static int virtblk_mmc_index = -1;\nmodule_param_named(mmc_index, virtblk_mmc_index, int, 0444);\n")
s = s[:m.start()] + decl + s[m.start():]
open(p, "w").write(s); print("patched drivers/block/virtio_blk.c")
