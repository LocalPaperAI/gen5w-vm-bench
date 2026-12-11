#!/usr/bin/env python3
"""Present QEMU's absolute pointer (virtio-tablet) to the guest as a single-touch touchscreen.

The head unit's only pointing device is its touch panel, and the firmware's HMI acts on touch
events.  QEMU's tablet is an absolute *mouse* (BTN_LEFT), which libinput/Weston classify as a
pointer.  With  virtio_input.touchscreen=1  the VM kernel registers such a device with BTN_TOUCH
and INPUT_PROP_DIRECT instead of mouse buttons, and reports left-button presses as touch contact;
udev then tags it ID_INPUT_TOUCHSCREEN and the unmodified Weston/Qt stack receives touch events.

Usage: patch_virtio_touchscreen.py <kernel-source-dir>
"""
import re, sys
p = f"{sys.argv[1]}/drivers/virtio/virtio_input.c"
s = open(p).read()

a = "struct virtio_input {\n"
assert a in s
s = s.replace(a, a + "\tbool                       touch;\n", 1)

m = re.search(r"input_event\(vi->idev,\s*le16_to_cpu\(event->type\),\s*le16_to_cpu\(event->code\),\s*le32_to_cpu\(event->value\)\);", s)
assert m, "event forwarding not found"
s = s[:m.start()] + "virtinput_report(vi, le16_to_cpu(event->type), le16_to_cpu(event->code), le32_to_cpu(event->value));" + s[m.end():]

m = re.search(r"\nstatic void virtinput_recv_events\(struct virtqueue \*vq\)\n", s)
assert m
helper = '''
/* VM: absolute pointer presented as a touchscreen (virtio_input.touchscreen=1) */
static bool virtinput_touchscreen;
module_param_named(touchscreen, virtinput_touchscreen, bool, 0444);

static void virtinput_report(struct virtio_input *vi, u16 type, u16 code, s32 value)
{
	if (vi->touch && type == EV_KEY) {
		if (code != BTN_LEFT)
			return;
		code = BTN_TOUCH;
	}
	if (vi->touch && type == EV_REL)
		return;
	input_event(vi->idev, type, code, value);
}
'''
s = s[:m.start()] + helper + s[m.start():]

a = "\terr = input_register_device(vi->idev);\n"
assert s.count(a) == 1, "register call not unique"
setup = '''\tif (virtinput_touchscreen && test_bit(EV_ABS, vi->idev->evbit) &&
	    test_bit(ABS_X, vi->idev->absbit) && test_bit(BTN_LEFT, vi->idev->keybit)) {
		vi->touch = true;
		bitmap_zero(vi->idev->keybit, KEY_CNT);
		__set_bit(BTN_TOUCH, vi->idev->keybit);
		__clear_bit(EV_REL, vi->idev->evbit);
		bitmap_zero(vi->idev->relbit, REL_CNT);
		__set_bit(INPUT_PROP_DIRECT, vi->idev->propbit);
		dev_info(&vdev->dev, "presented as a touchscreen\\n");
	}
'''
s = s.replace(a, setup + a, 1)
open(p, "w").write(s); print("patched drivers/virtio/virtio_input.c")
