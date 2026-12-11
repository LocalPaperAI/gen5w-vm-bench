#!/usr/bin/env python3
"""Give the virtio-gpu output one fixed native mode, like the unit's display panel.

The head unit drives a fixed 1920x720 panel.  QEMU's virtio-gpu instead advertises whatever size
the host window currently has as the preferred mode (a new window starts at 640x480), and the
firmware's Weston takes the preferred mode - so in a QEMU window the UI came up on a 640x480
output and the screen stayed black.  With  virtio_gpu.panel_width=W virtio_gpu.panel_height=H
the connector reports exactly that one mode, whatever the host window does (and the driver's
"preferred mode must match the host's size" check lets it through).

Usage: patch_virtio_gpu_panel.py <kernel-source-dir>
"""
import sys
p = sys.argv[1] + "/drivers/gpu/drm/virtio/virtgpu_display.c"
s = open(p).read()

a = "static int virtio_gpu_conn_get_modes(struct drm_connector *connector)\n"
assert s.count(a) == 1, "get_modes not found"
decl = ("/* VM: fixed panel mode (virtio_gpu.panel_width / panel_height), 0 = follow the host */\n"
        "static int virtio_gpu_panel_width;\nstatic int virtio_gpu_panel_height;\n"
        "module_param_named(panel_width, virtio_gpu_panel_width, int, 0444);\n"
        "module_param_named(panel_height, virtio_gpu_panel_height, int, 0444);\n\n")
s = s.replace(a, decl + a, 1)

b = "\tint count, width, height;\n\n\tif (output->edid) {\n"
assert s.count(b) == 1, "get_modes body not found"
fixed = ("\tint count, width, height;\n\n"
         "\tif (virtio_gpu_panel_width > 0 && virtio_gpu_panel_height > 0) {\n"
         "\t\tmode = drm_cvt_mode(connector->dev, virtio_gpu_panel_width,\n"
         "\t\t\t\t    virtio_gpu_panel_height, 60, false, false, false);\n"
         "\t\tif (mode) {\n"
         "\t\t\tmode->type |= DRM_MODE_TYPE_PREFERRED;\n"
         "\t\t\tdrm_mode_probed_add(connector, mode);\n"
         "\t\t\treturn 1;\n"
         "\t\t}\n"
         "\t}\n\n"
         "\tif (output->edid) {\n")
s = s.replace(b, fixed, 1)
# The driver deletes a preferred mode that does not match the size the host currently reports
# (in a QEMU window: the window's size).  The fixed panel mode must survive that check, or the
# connector ends up with no mode at all, the firmware's compositor exits and the unit resets.
c = ("\tif (!(mode->type & DRM_MODE_TYPE_PREFERRED))\n\t\treturn MODE_OK;\n")
assert s.count(c) == 1, "mode_valid check not found"
keep = ("\tif (virtio_gpu_panel_width > 0 && virtio_gpu_panel_height > 0 &&\n"
        "\t    mode->hdisplay == (virtio_gpu_panel_width & ~7) &&\n"   # drm_cvt_mode() rounds the width down to a multiple of 8
        "\t    mode->vdisplay == virtio_gpu_panel_height)\n"
        "\t\treturn MODE_OK;\n")
s = s.replace(c, keep + c, 1)
# mode_valid is defined after get_modes in this file, so the parameters are declared before both
assert s.index("static int virtio_gpu_panel_width;") < s.index("virtio_gpu_conn_mode_valid(struct drm_connector")

if "#include <linux/moduleparam.h>" not in s:
    i = s.index("#include")
    s = s[:i] + "#include <linux/moduleparam.h>\n" + s[i:]
open(p, "w").write(s); print("patched drivers/gpu/drm/virtio/virtgpu_display.c")
