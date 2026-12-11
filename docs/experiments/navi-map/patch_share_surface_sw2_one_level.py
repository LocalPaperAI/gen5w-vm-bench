#!/usr/bin/env python3
"""Experiment (not part of the build): a texture that gets an EGL image has one level - say so.

The navigation binds the shared map image to a GL_TEXTURE_2D whose min filter it never sets: it
stays at the default GL_NEAREST_MIPMAP_LINEAR.  An image gives the texture level 0 only, so core
Mesa calls the texture incomplete and samples its fallback texture instead, which is opaque
black (the draw-time log of patch_zz_draw_log.py: complete=0 fallback=1).  On the unit's own GL
the same application shows the map, so that driver samples the one level there is.  This patch
does the same in the least invasive way: at the bind, the texture's MaxLevel becomes its
BaseLevel, which makes one level a complete texture for every filter.

Applied after patch_share_surface_sw.py and before patch_zz_draw_log.py:  python3 <this> <mesa tree>
"""
import sys

ANCHOR = "   stObj->level_override = stimg->level;\n"
ADDED = ANCHOR + """   /* VM experiment: an image is one level; with the default mipmap min filter the texture would
    * count as incomplete and Mesa's black fallback texture would be sampled in its place. */
   texObj->MaxLevel = texObj->BaseLevel;
"""


def main(root):
    path = root.rstrip("/") + "/src/mesa/state_tracker/st_cb_eglimage.c"
    with open(path) as f:
        s = f.read()
    if s.count(ANCHOR) != 1:
        sys.exit("patch_share_surface_sw2_one_level: anchor found %d times in %s" % (s.count(ANCHOR), path))
    with open(path, "w") as f:
        f.write(s.replace(ANCHOR, ADDED))
    print("patched", path)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".")
