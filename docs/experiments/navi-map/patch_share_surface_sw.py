#!/usr/bin/env python3
"""Software implementation of DRM-buffer sharing between clients (Mesa 20.3, kms_swrast/swrast).

The firmware's navigation app draws its map with one EGL window and its screen with another, and
joins them through the compositor: the vendor's ivi-share module (ivi-controller.so) turns the
map surface's current buffer into a global DRM buffer name

    bo   = gbm_bo_import(gbm, GBM_BO_IMPORT_WL_BUFFER, buffer->resource, GBM_BO_USE_SCANOUT)
    name = ioctl(gbm fd, DRM_IOCTL_GEM_FLINK, gbm_bo_get_handle(bo));  gbm_bo_destroy(bo)

sends that name to the app, and the app textures from it

    img = eglCreateImageKHR(dpy, ctx, EGL_DRM_BUFFER_MESA, name, {width, height, stride, format})
    glEGLImageTargetTexture2DOES(GL_TEXTURE_2D, img); draw; eglDestroyImageKHR(img)

On the unit every client buffer is a DRM buffer of the Intel GPU.  With software rendering client
buffers are wl_shm memory, which breaks this twice: Weston drops its reference to shm buffers right
after uploading them (so ivi-share finds no buffer and never sends a name - the app logs
"surfaceinfo name is null" and its map stays black), and nothing can name or import them anyway.
All the calls involved land in the libraries this kit provides, so the kit makes software buffers
DRM buffers too:

  compositor EGL   EGL_WL_bind_wayland_display is offered for kms_swrast when the device can import
                   dma-bufs, so Weston gets its usual wl_drm global and treats client buffers as
                   EGL buffers (kept referenced, importable by gbm_bo_import()).
  client EGL       the software Wayland platform allocates its window buffers as DRM dumb buffers
                   and hands them over through wl_drm (prime) instead of wl_shm; it still renders
                   into them with llvmpipe exactly as before.
  client EGL       createImageFromName() for the software driver: opens the named buffer on the
                   DRM device, maps it and uploads its pixels into a texture-backed image (the app
                   re-creates the image every frame).

Usage: patch_share_surface_sw.py <mesa-source-dir>
"""
import sys
root = sys.argv[1]


def patch(path, edits):
    p = root + "/" + path
    s = open(p, encoding="utf-8").read()
    for old, new in edits:
        assert s.count(old) == 1, "%s: anchor found %dx: %r" % (path, s.count(old), old[:60])
        s = s.replace(old, new)
    open(p, "w", encoding="utf-8").write(s)
    print("patched", path)


# ------------------------------------------------------------------ compositor: wl_drm for kms_swrast
patch("src/egl/drivers/dri2/egl_dri2.h", [(
    "   struct wl_drm            *wl_drm;\n",
    "   struct wl_drm            *wl_drm;\n"
    "   /* VM: wl_drm used by the software platform for dumb window buffers (0 = none) */\n"
    "   struct wl_drm            *vm_wl_drm;\n"
    "   int                       vm_dumb_fd;\n"
    "   uint32_t                  vm_drm_caps;\n"), (
    "           disp->Extensions.WL_bind_wayland_display =\n"
    "               (capabilities & __DRI_IMAGE_CAP_GLOBAL_NAMES) != 0;\n",
    "           disp->Extensions.WL_bind_wayland_display =\n"
    "               (capabilities & __DRI_IMAGE_CAP_GLOBAL_NAMES) != 0 ||\n"
    "               dri2_dpy->image->createImageFromFds != NULL;   /* VM: prime is enough */\n")])

# ------------------------------------------------------------------ client: dumb buffers over wl_drm
WL_HELPER = r'''

/* VM diagnostics: `touch /tmp/vm-egl-debug` in the unit, then read /tmp/vm-egl.log */
#include <stdarg.h>
#include <stdio.h>
#include <sys/stat.h>
static void
vm_egl_debug(const char *fmt, ...)
{
   static int enabled = -1;
   static unsigned count;
   struct stat st;
   va_list ap;
   FILE *f;

   if (enabled < 0)
      enabled = stat("/tmp/vm-egl-debug", &st) == 0;
   if (!enabled || (++count > 40 && count % 200))
      return;
   f = fopen("/tmp/vm-egl.log", "a");
   if (!f)
      return;
   fprintf(f, "[%d] ", (int) getpid());
   va_start(ap, fmt);
   vfprintf(f, fmt, ap);
   va_end(ap);
   fclose(f);
}

static unsigned
vm_egl_sample(const void *pixels, size_t bytes)
{
   const uint32_t *p = pixels;
   size_t i, n = bytes / 4;
   unsigned nonblack = 0, total = 0;

   for (i = 0; i < n; i += 997, total++)
      if (p[i] & 0xffffff)
         nonblack++;
   return total ? nonblack * 100 / total : 0;
}
/* VM: window buffers of the software platform as DRM dumb buffers handed over through wl_drm
 * (see mesa/patch_share_surface_sw.py in the VM repository). */
static void
vm_drm_handle_device(void *data, struct wl_drm *drm, const char *device)
{
   struct dri2_egl_display *dri2_dpy = data;

   if (dri2_dpy->vm_dumb_fd <= 0)
      dri2_dpy->vm_dumb_fd = loader_open_device(device);
}

static void
vm_drm_handle_format(void *data, struct wl_drm *drm, uint32_t format)
{
}

static void
vm_drm_handle_authenticated(void *data, struct wl_drm *drm)
{
}

static void
vm_drm_handle_capabilities(void *data, struct wl_drm *drm, uint32_t value)
{
   struct dri2_egl_display *dri2_dpy = data;

   dri2_dpy->vm_drm_caps = value;
}

static const struct wl_drm_listener vm_drm_listener = {
   .device = vm_drm_handle_device,
   .format = vm_drm_handle_format,
   .authenticated = vm_drm_handle_authenticated,
   .capabilities = vm_drm_handle_capabilities,
};

static EGLBoolean
vm_swrast_allocate_dumb(struct dri2_egl_display *dri2_dpy, struct dri2_egl_surface *dri2_surf,
                        int format, int w, int h, int stride,
                        void **data, int *size, struct wl_buffer **buffer)
{
   struct drm_mode_create_dumb create_arg;
   struct drm_mode_map_dumb map_arg;
   struct drm_mode_destroy_dumb destroy_arg;
   uint32_t fourcc;
   void *map = MAP_FAILED;
   int prime_fd = -1;

   int vm_dumb_fd = dri2_dpy->vm_dumb_fd;

   if (!dri2_dpy->vm_wl_drm || vm_dumb_fd <= 0 ||
       !(dri2_dpy->vm_drm_caps & WL_DRM_CAPABILITY_PRIME))
      return EGL_FALSE;
   if (format == WL_SHM_FORMAT_ARGB8888)
      fourcc = WL_DRM_FORMAT_ARGB8888;
   else if (format == WL_SHM_FORMAT_XRGB8888)
      fourcc = WL_DRM_FORMAT_XRGB8888;
   else
      return EGL_FALSE;

   memset(&create_arg, 0, sizeof(create_arg));
   create_arg.bpp = 32;
   create_arg.width = w;
   create_arg.height = h;
   if (drmIoctl(vm_dumb_fd, DRM_IOCTL_MODE_CREATE_DUMB, &create_arg))
      return EGL_FALSE;

   memset(&map_arg, 0, sizeof(map_arg));
   map_arg.handle = create_arg.handle;
   if ((int) create_arg.pitch == stride &&
       drmIoctl(vm_dumb_fd, DRM_IOCTL_MODE_MAP_DUMB, &map_arg) == 0)
      map = mmap(NULL, create_arg.size, PROT_READ | PROT_WRITE, MAP_SHARED,
                 vm_dumb_fd, map_arg.offset);
   if (map != MAP_FAILED)
      drmPrimeHandleToFD(vm_dumb_fd, create_arg.handle, DRM_CLOEXEC, &prime_fd);

   /* the mapping (and the compositor, once it has imported the buffer) keeps the object alive */
   memset(&destroy_arg, 0, sizeof(destroy_arg));
   destroy_arg.handle = create_arg.handle;
   drmIoctl(vm_dumb_fd, DRM_IOCTL_MODE_DESTROY_DUMB, &destroy_arg);

   if (prime_fd < 0) {
      if (map != MAP_FAILED)
         munmap(map, create_arg.size);
      return EGL_FALSE;
   }
   *buffer = wl_drm_create_prime_buffer(dri2_dpy->vm_wl_drm, prime_fd, w, h, fourcc,
                                        0, stride, 0, 0, 0, 0);
   close(prime_fd);
   if (!*buffer) {
      munmap(map, create_arg.size);
      return EGL_FALSE;
   }
   wl_proxy_set_queue((struct wl_proxy *) *buffer, dri2_surf->wl_queue);
   *data = map;
   *size = create_arg.size;
   vm_egl_debug("window buffer %dx%d as dumb/wl_drm buffer\n", w, h);
   return EGL_TRUE;
}

'''
patch("src/egl/drivers/dri2/platform_wayland.c", [
    ("static EGLBoolean\ndri2_wl_swrast_allocate_buffer(struct dri2_egl_surface *dri2_surf,\n",
     WL_HELPER + "static EGLBoolean\ndri2_wl_swrast_allocate_buffer(struct dri2_egl_surface *dri2_surf,\n"),
    ("   stride = dri2_wl_swrast_get_stride_for_format(format, w);\n   size_map = h * stride;\n\n"
     "   /* Create a shareable buffer */\n",
     "   stride = dri2_wl_swrast_get_stride_for_format(format, w);\n   size_map = h * stride;\n\n"
     "   if (vm_swrast_allocate_dumb(dri2_dpy, dri2_surf, format, w, h, stride, data, size, buffer))\n"
     "      return EGL_TRUE;\n\n"
     "   /* Create a shareable buffer */\n"),
    ("   dri2_surf->current = dri2_surf->back;\n   dri2_surf->back = NULL;\n\n   wl_surface_attach(",
     "   dri2_surf->current = dri2_surf->back;\n   dri2_surf->back = NULL;\n"
     "   {  /* experiment 2026-11-17: which window, and where its picture is */\n"
     "      const uint32_t *px = dri2_surf->current->data;\n"
     "      int W = dri2_surf->base.Width, H = dri2_surf->base.Height, x, y;\n"
     "      unsigned l = 0, ln = 0, r = 0, rn = 0;\n"
     "      for (y = 0; y < H; y += 16)\n"
     "         for (x = 0; x < W; x += 16) {\n"
     "            if (x < W * 2 / 3) { l++; if (px[y * W + x] & 0xffffff) ln++; }\n"
     "            else { r++; if (px[y * W + x] & 0xffffff) rn++; }\n"
     "         }\n"
     "      vm_egl_debug(\"commit %p %dx%d: left two thirds %u%% not black, right third %u%%\\n\", (void *) dri2_surf,\n"
     "                   W, H, l ? ln * 100 / l : 0, r ? rn * 100 / r : 0);\n"
     "   }\n\n   wl_surface_attach("),
    ("      wl_shm_add_listener(dri2_dpy->wl_shm, &shm_listener, dri2_dpy);\n   }\n}\n\n"
     "static const struct wl_registry_listener registry_listener_swrast = {\n",
     "      wl_shm_add_listener(dri2_dpy->wl_shm, &shm_listener, dri2_dpy);\n"
     "   } else if (strcmp(interface, \"wl_drm\") == 0 && version >= 2 && !dri2_dpy->vm_wl_drm) {\n"
     "      dri2_dpy->vm_wl_drm =\n"
     "         wl_registry_bind(registry, name, &wl_drm_interface, 2);\n"
     "      wl_drm_add_listener(dri2_dpy->vm_wl_drm, &vm_drm_listener, dri2_dpy);\n"
     "   }\n}\n\n"
     "static const struct wl_registry_listener registry_listener_swrast = {\n"),
])

# ------------------------------------------------------------------------- swrast EGL images
DRISW_HELPER = r'''

/* VM diagnostics: `touch /tmp/vm-egl-debug` in the unit, then read /tmp/vm-egl.log */
#include <stdarg.h>
#include <stdio.h>
#include <unistd.h>
#include <sys/stat.h>
static void
vm_egl_debug(const char *fmt, ...)
{
   static int enabled = -1;
   static unsigned count;
   struct stat st;
   va_list ap;
   FILE *f;

   if (enabled < 0)
      enabled = stat("/tmp/vm-egl-debug", &st) == 0;
   if (!enabled || (++count > 40 && count % 200))
      return;
   f = fopen("/tmp/vm-egl.log", "a");
   if (!f)
      return;
   fprintf(f, "[%d] ", (int) getpid());
   va_start(ap, fmt);
   vfprintf(f, fmt, ap);
   va_end(ap);
   fclose(f);
}

static unsigned
vm_egl_sample(const void *pixels, size_t bytes)
{
   const uint32_t *p = pixels;
   size_t i, n = bytes / 4;
   unsigned nonblack = 0, total = 0;

   for (i = 0; i < n; i += 997, total++)
      if (p[i] & 0xffffff)
         nonblack++;
   return total ? nonblack * 100 / total : 0;
}
/* VM: EGL_DRM_BUFFER_MESA for software rendering (see mesa/patch_share_surface_sw.py in the VM
 * repository): the named DRM dumb buffer is read and uploaded into a texture-backed image. */
#include <fcntl.h>
#include <sys/mman.h>
#include <xf86drm.h>

static int vm_drm_fd = -1;
static struct pipe_context *vm_upload_ctx;
static struct pipe_screen *vm_upload_screen;

static __DRIimage *
drisw_create_image_from_name(__DRIscreen *_screen, int width, int height, int format,
                             int name, int pitch, void *loaderPrivate)
{
   struct dri_screen *screen = dri_screen(_screen);
   struct pipe_screen *pscreen = screen->base.screen;
   struct drm_gem_open open_arg;
   struct drm_gem_close close_arg;
   struct drm_mode_map_dumb map_arg;
   struct pipe_resource templ, *tex = NULL;
   struct pipe_box box;
   __DRIimage *img;
   void *map = MAP_FAILED;
   size_t row;

   if (width <= 0 || height <= 0 ||
       (format != __DRI_IMAGE_FORMAT_ARGB8888 && format != __DRI_IMAGE_FORMAT_XRGB8888))
      return NULL;
   if (vm_drm_fd < 0)
      vm_drm_fd = open("/dev/dri/card0", O_RDWR | O_CLOEXEC);
   if (vm_drm_fd < 0)
      return NULL;

   memset(&open_arg, 0, sizeof(open_arg));
   open_arg.name = name;
   if (drmIoctl(vm_drm_fd, DRM_IOCTL_GEM_OPEN, &open_arg))
      return NULL;
   memset(&map_arg, 0, sizeof(map_arg));
   map_arg.handle = open_arg.handle;
   if (drmIoctl(vm_drm_fd, DRM_IOCTL_MODE_MAP_DUMB, &map_arg) == 0)
      map = mmap(NULL, open_arg.size, PROT_READ, MAP_SHARED, vm_drm_fd, map_arg.offset);

   /* EGL_MESA_drm_image gives the stride in pixels; accept bytes as well */
   row = (size_t) pitch * 4;
   if (pitch < width || row * (size_t) height > open_arg.size)
      row = pitch;

   if (map != MAP_FAILED && row >= (size_t) width * 4 && row * (size_t) height <= open_arg.size) {
      memset(&templ, 0, sizeof(templ));
      templ.target = PIPE_TEXTURE_2D;
      /* experiment 2026-11-17: always opaque - the map window's alpha bytes are not meant to be used */
      templ.format = PIPE_FORMAT_BGRX8888_UNORM;
      templ.width0 = width;
      templ.height0 = height;
      templ.depth0 = 1;
      templ.array_size = 1;
      templ.bind = PIPE_BIND_SAMPLER_VIEW;
      tex = pscreen->resource_create(pscreen, &templ);
      if (tex) {
         if (vm_upload_ctx && vm_upload_screen != pscreen) {
            vm_upload_ctx->destroy(vm_upload_ctx);
            vm_upload_ctx = NULL;
         }
         if (!vm_upload_ctx) {
            vm_upload_ctx = pscreen->context_create(pscreen, NULL, 0);
            vm_upload_screen = pscreen;
         }
         if (vm_upload_ctx) {
            u_box_2d(0, 0, width, height, &box);
            vm_upload_ctx->texture_subdata(vm_upload_ctx, tex, 0, PIPE_MAP_WRITE, &box, map, row, 0);
            vm_upload_ctx->flush(vm_upload_ctx, NULL, 0);
            {  /* experiment 2026-11-17: is the picture in the texture? */
               struct pipe_transfer *xfer = NULL;
               void *rb = pipe_transfer_map(vm_upload_ctx, tex, 0, 0, PIPE_MAP_READ, 0, 0, width, height, &xfer);
               if (rb) {
                  vm_egl_debug("texture after upload %dx%d: %u%% of sampled pixels not black, stride %u\n", width, height,
                               vm_egl_sample(rb, (size_t) xfer->stride * height), (unsigned) xfer->stride);
                  pipe_transfer_unmap(vm_upload_ctx, xfer);
               } else
                  vm_egl_debug("texture after upload: could not be read back\n");
            }
         } else {
            pipe_resource_reference(&tex, NULL);
         }
      }
   }
   vm_egl_debug("image from name %d: %dx%d pitch %d, buffer %llu bytes, %s, %u%% of sampled pixels not black, format %x, alpha byte of the middle pixel %u\n",
                name, width, height, pitch, (unsigned long long) open_arg.size,
                tex ? "imported" : "FAILED",
                map != MAP_FAILED ? vm_egl_sample(map, (size_t) row * height) : 0, format,
                map != MAP_FAILED ? (unsigned) (((const uint32_t *) map)[(row / 4) * (height / 2) + width / 2] >> 24) : 0);
   if (map != MAP_FAILED)
      munmap(map, open_arg.size);
   memset(&close_arg, 0, sizeof(close_arg));
   close_arg.handle = open_arg.handle;
   drmIoctl(vm_drm_fd, DRM_IOCTL_GEM_CLOSE, &close_arg);
   if (!tex)
      return NULL;

   img = CALLOC_STRUCT(__DRIimageRec);
   if (!img) {
      pipe_resource_reference(&tex, NULL);
      return NULL;
   }
   img->texture = tex;
   img->dri_format = format;
   img->dri_components = __DRI_IMAGE_COMPONENTS_RGBA;
   img->loader_private = loaderPrivate;
   return img;
}

'''
patch("src/gallium/frontends/dri/drisw.c", [
    ("static __DRIimageExtension driSWImageExtension = {\n    .base = { __DRI_IMAGE, 6 },\n\n",
     DRISW_HELPER + "static __DRIimageExtension driSWImageExtension = {\n    .base = { __DRI_IMAGE, 6 },\n\n"
     "    .createImageFromName = drisw_create_image_from_name,\n"),
])


# ------------------------------------------------------------------ experiment 2026-11-17: how the image is used
ST_LOG = r"""
#include <stdio.h>
#include <unistd.h>
#include <sys/stat.h>
static void
vm_st_log(const char *what, GLenum target, const struct st_egl_image *stimg, bool native)
{
   static int enabled = -1;
   static unsigned count;
   struct stat st;
   FILE *f;

   if (enabled < 0)
      enabled = stat("/tmp/vm-egl-debug", &st) == 0;
   if (!enabled || (++count > 30 && count % 200))
      return;
   f = fopen("/tmp/vm-egl.log", "a");
   if (!f)
      return;
   if (stimg)
      fprintf(f, "[%d] target texture: %s, target 0x%x, image format %d, %ux%u, native %d\n", (int) getpid(), what,
              target, (int) stimg->format, stimg->texture ? stimg->texture->width0 : 0,
              stimg->texture ? stimg->texture->height0 : 0, (int) native);
   else
      fprintf(f, "[%d] target texture: %s, target 0x%x\n", (int) getpid(), what, target);
   fclose(f);
}

static void
st_egl_image_target_texture_2d("""
patch("src/mesa/state_tracker/st_cb_eglimage.c", [
    ("\nstatic void\nst_egl_image_target_texture_2d(", ST_LOG),
    ("                         &native_supported))\n      return;\n\n   st_bind_egl_image(ctx, texObj, texImage, &stimg,\n                     target != GL_TEXTURE_EXTERNAL_OES,",
     "                         &native_supported)) {\n"
     "      vm_st_log(\"REFUSED\", target, NULL, false);\n      return;\n   }\n   vm_st_log(\"bound\", target, &stimg, native_supported);\n\n"
     "   st_bind_egl_image(ctx, texObj, texImage, &stimg,\n                     target != GL_TEXTURE_EXTERNAL_OES,"),
])
