// SPDX-License-Identifier: GPL-2.0
/*
 * micom_params.c - VM stand-in for the head unit's built-in "micom" kernel driver,
 * parameter side only.
 *
 * On the real unit the micom driver publishes the vehicle variant coding it gets from the
 * body microcontroller as module parameters under /sys/module/micom/parameters/. The stock
 * early init (/lib/systemd/esinit) and many applications read them. This file provides the
 * same sysfs names so the stock init runs unmodified. Values come from the kernel command
 * line (micom.car_type=38 ...), so nothing is hard-coded per vehicle here.
 *
 * The list is every parameter name referenced anywhere in the stock root filesystem.
 * Built in as drivers/misc/micom.o so KBUILD_MODNAME is "micom".
 */
#include <linux/init.h>
#include <linux/module.h>
#include <linux/moduleparam.h>

#define MICOM_PARAM(name, def) \
	static int name = def; \
	module_param(name, int, 0644)

MICOM_PARAM(spi_validation, 0);
MICOM_PARAM(car_type, 0);
MICOM_PARAM(oem_type, 0);
MICOM_PARAM(lcd_type, 0);
MICOM_PARAM(eco_type, 0);
MICOM_PARAM(country, 0);
MICOM_PARAM(navi_support, 0);
MICOM_PARAM(product_id, 0);
MICOM_PARAM(hw_version, 0);
MICOM_PARAM(pcb_version, 0);
MICOM_PARAM(boot_reason, 0);
MICOM_PARAM(camera_type, 0);
MICOM_PARAM(secure_console, 0);
MICOM_PARAM(iptable_debug, 0);
MICOM_PARAM(rear_support, 0);
MICOM_PARAM(vblank_timeout, 0);
MICOM_PARAM(cam_view_state, 0);
MICOM_PARAM(cam_contrast, 0);
MICOM_PARAM(cam_brightness, 0);
MICOM_PARAM(optModem, 0);
MICOM_PARAM(optMIC, 0);
MICOM_PARAM(optHWType, 0);
MICOM_PARAM(optNSport, 0);
MICOM_PARAM(optExtAmp, 0);
MICOM_PARAM(optAmpMakerID, 0);
MICOM_PARAM(optBodyType, 0);
MICOM_PARAM(optUNECE, 0);
MICOM_PARAM(optCanDBGen, 0);

static int __init micom_params_init(void)
{
	pr_info("micom: VM parameter provider (car_type=%d oem_type=%d eco_type=%d country=%d spi_validation=%d)\n",
		car_type, oem_type, eco_type, country, spi_validation);
	return 0;
}
device_initcall(micom_params_init);
