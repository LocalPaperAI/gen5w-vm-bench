// SPDX-License-Identifier: GPL-2.0
/*
 * VM stand-in for the head unit's "lge_board" kernel module.
 *
 * The stock rw-partition check (/etc/fsck_rw_partitions_v2.sh) writes 999 to
 * /sys/module/lge_board/parameters/lge_mnt_st, mounts a partition, and reads
 * the value back; the vendor kernel sets it to -1 when the ext4 mount failed
 * on a bad primary superblock.  In the VM the mount result is already visible
 * to the script through mount's exit status, so the value is simply kept.
 */
#include <linux/init.h>
#include <linux/module.h>
#include <linux/moduleparam.h>

static int lge_mnt_st;
module_param(lge_mnt_st, int, 0644);

static int __init lge_board_params_init(void)
{
	pr_info("lge_board: VM parameter provider\n");
	return 0;
}
device_initcall(lge_board_params_init);
