#!/usr/bin/env python3
"""llvmpipe (Mesa 20.3): also offer 2x multisampling.

Upstream llvmpipe implements exactly 4x MSAA.  The firmware's navigation app selects its EGL config
with EGL_BUFFER_SIZE == 32, EGL_DEPTH_SIZE == 24, EGL_STENCIL_SIZE == 8 and EGL_SAMPLES == 2
(AppNavi ExSLEglFunction::initialize, 0x31fc1cb..0x31fc1ed) - a mode the unit's Intel GPU has.
The rasteriser is generic over the sample count; only the sample-position tables and the
"is this count supported" test are specific to 4, so 2x is added next to them.

Usage: patch_llvmpipe_msaa2x.py <mesa-source-dir>
"""
import sys
d = sys.argv[1] + "/src/gallium/drivers/llvmpipe/"

def patch(name, old, new, count=1):
    p = d + name; s = open(p, encoding="utf-8").read()
    assert s.count(old) == count, "%s: anchor found %dx, expected %d" % (name, s.count(old), count)
    open(p, "w", encoding="utf-8").write(s.replace(old, new)); print("patched", name)

patch("lp_rast.c",
      "                                       { 0.625, 0.875 } };\n",
      "                                       { 0.625, 0.875 } };\n\n"
      "const float lp_sample_pos_2x[2][2] = { { 0.75, 0.75 },\n"
      "                                       { 0.25, 0.25 } };\n")
patch("lp_rast.h",
      "extern const float lp_sample_pos_4x[4][2];\n",
      "extern const float lp_sample_pos_4x[4][2];\nextern const float lp_sample_pos_2x[2][2];\n")
patch("lp_screen.c",
      "   if (sample_count != 0 && sample_count != 1 && sample_count != 4)\n",
      "   if (sample_count != 0 && sample_count != 1 && sample_count != 2 && sample_count != 4)\n")
patch("lp_scene.c",
      "   if (scene->fb_max_samples == 4) {\n      for (unsigned i = 0; i < 4; i++) {\n"
      "         scene->fixed_sample_pos[i][0] = util_iround(lp_sample_pos_4x[i][0] * FIXED_ONE);\n"
      "         scene->fixed_sample_pos[i][1] = util_iround(lp_sample_pos_4x[i][1] * FIXED_ONE);\n      }\n   }\n",
      "   if (scene->fb_max_samples == 4 || scene->fb_max_samples == 2) {\n"
      "      const float (*pos)[2] = scene->fb_max_samples == 4 ? lp_sample_pos_4x : lp_sample_pos_2x;\n"
      "      for (unsigned i = 0; i < scene->fb_max_samples; i++) {\n"
      "         scene->fixed_sample_pos[i][0] = util_iround(pos[i][0] * FIXED_ONE);\n"
      "         scene->fixed_sample_pos[i][1] = util_iround(pos[i][1] * FIXED_ONE);\n      }\n   }\n")
patch("lp_state_fs.c",
      "      if (key->multisample && key->coverage_samples == 4) {\n         LLVMValueRef sample_pos_arr[8];\n"
      "         for (unsigned i = 0; i < 4; i++) {\n"
      "            sample_pos_arr[i * 2] = LLVMConstReal(flt_type, lp_sample_pos_4x[i][0]);\n"
      "            sample_pos_arr[i * 2 + 1] = LLVMConstReal(flt_type, lp_sample_pos_4x[i][1]);\n         }\n"
      "         sample_pos_array = LLVMConstArray(LLVMFloatTypeInContext(gallivm->context), sample_pos_arr, 8);\n",
      "      if (key->multisample && (key->coverage_samples == 4 || key->coverage_samples == 2)) {\n"
      "         const float (*pos)[2] = key->coverage_samples == 4 ? lp_sample_pos_4x : lp_sample_pos_2x;\n"
      "         LLVMValueRef sample_pos_arr[8];\n"
      "         for (unsigned i = 0; i < key->coverage_samples; i++) {\n"
      "            sample_pos_arr[i * 2] = LLVMConstReal(flt_type, pos[i][0]);\n"
      "            sample_pos_arr[i * 2 + 1] = LLVMConstReal(flt_type, pos[i][1]);\n         }\n"
      "         sample_pos_array = LLVMConstArray(LLVMFloatTypeInContext(gallivm->context), sample_pos_arr,\n"
      "                                           key->coverage_samples * 2);\n")
patch("lp_surface.c",
      "   switch (sample_count) {\n   case 4:\n",
      "   switch (sample_count) {\n   case 2:\n      out_value[0] = lp_sample_pos_2x[sample_index][0];\n"
      "      out_value[1] = lp_sample_pos_2x[sample_index][1];\n      break;\n   case 4:\n")
