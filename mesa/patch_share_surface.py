#!/usr/bin/env python3
"""Software GL (Mesa 20.3, llvmpipe): take part in the firmware's buffer sharing between clients.

What the firmware does.  The navigation app renders its map into hidden windows of its own and
shows them inside its main window.  The two are joined through the compositor ("ivi share", in
the vendor's ivi-controller.so): for every buffer a map window commits, the compositor makes a
global DRM buffer name

    bo   = gbm_bo_import(gbm, GBM_BO_IMPORT_WL_BUFFER, buffer->resource, GBM_BO_USE_SCANOUT)
    name = ioctl(gbm fd, DRM_IOCTL_GEM_FLINK, gbm_bo_get_handle(bo));  gbm_bo_destroy(bo)

and sends the name to the application, which imports the buffer by that name and draws it:

    img = eglCreateImageKHR(dpy, ctx, EGL_DRM_BUFFER_MESA, name, {width, height, stride, format})
    glEGLImageTargetTexture2DOES(GL_TEXTURE_2D, img); draw; eglDestroyImageKHR(img)

Why the software stack could not take part.  On the unit every window buffer is a DRM buffer of
the Intel GPU.  With software rendering window buffers are wl_shm memory: Weston drops its
reference to an shm buffer right after uploading it, so the share code finds no buffer and never
sends a name (the application logs "surfaceinfo name is null"), and nothing could name or import
such a buffer anyway.  And once the picture does arrive, core Mesa refuses to sample it (the
one-level rule below).  The map area stays black.  All calls involved end in the libraries of
this build, so the build makes software window buffers DRM buffers too:

  1. compositor EGL (egl_dri2.h)  EGL_WL_bind_wayland_display is also offered when the driver
     can import dma-bufs.  kms_swrast has no global names, which was the only test.  Weston then
     has its usual wl_drm global and treats client buffers as EGL buffers: kept referenced,
     importable by gbm_bo_import().  This is tied to the firmware's own switch for its buffer
     sharing, DRM=1 in the environment (scripts/run_vm.sh puts it there): without that switch
     the firmware's compositor exits as soon as a client attaches such a buffer, and the unit
     restarts in a loop.  Without the switch nothing of this patch comes into play - no wl_drm,
     so the clients stay with wl_shm (2.) and nothing is imported (3.) - and the map is black.
  2. client EGL (platform_wayland.c)  the software Wayland platform binds that wl_drm, allocates
     its window buffers as DRM dumb buffers on the device wl_drm announces and hands them over as
     prime buffers.  llvmpipe renders into the mapping exactly as it did into the shm mapping.
     Without wl_drm, without prime, or when anything fails, it falls back to wl_shm as before.
     The wl_drm object and the device are given back when the display is torn down.
  3. client EGL (drisw.c)  createImageFromName for the software driver, which is what
     EGL_DRM_BUFFER_MESA ends in: the named buffer is opened on /dev/dri/card0, mapped, and its
     pixels are copied into a texture that the image then owns.  The image is a snapshot, not
     the buffer itself; the application makes a new image for every frame, so that is enough.
     The texture is always opaque (BGRX): that is the configuration that was run and shows the
     map.  Any failure returns NULL, which eglCreateImageKHR reports as before.  The copy
     needs a context of its own, one per process: a lock keeps two threads from using it at
     once, and it is destroyed with its screen.
  4. the one-level rule (st_cb_eglimage.c, st_cb_texture.c, mtypes.h, texparam.c)  The
     navigation binds the image to a GL_TEXTURE_2D whose minification filter it never sets, so
     it stays at GL's default, a mipmap filter.  An image gives the texture one level.  By the
     GL rules such a texture is incomplete, and core Mesa samples its fallback texture in its
     place: one texel, opaque black, drawn over the whole map area.  The unit's own driver
     samples the single level there is, and the application relies on it.  So at
     glEGLImageTargetTexture2D the texture's GL_TEXTURE_MAX_LEVEL becomes its base level, which
     makes one level a complete texture for every filter.  The value the application had is
     remembered and put back when the texture stops being an image (glTexImage and
     glCompressedTexImage, the one place where the state tracker turns a surface-based texture
     back into a normal one), so that levels the application supplies later count again.  It is
     remembered rather than reset to GL's default of 1000 because the parameter survives both
     switches untouched, so the value before the bind is the application's own.  When the
     application sets GL_TEXTURE_MAX_LEVEL itself after the bind, its value stands and nothing
     is put back.  That is recorded in core Mesa's glTexParameter and not in the state tracker,
     because a call that sets the value already there is never passed on to the driver.

Not part of this patch: the compositor's share code uses its gbm device only when the variable
DRM is set in the compositor's environment.

Known limits, none of them something the firmware does.  The software driver is not told which
DRM device a name belongs to, so it opens /dev/dri/card0, the unit's only one.  glCopyTexImage,
glTexStorage and a glTexImage of size zero leave a texture image-backed in Mesa 20.3, so its
level stays held after them as well.  glPopAttrib counts as the application setting the level.

The patch touches no file of patch_llvmpipe_msaa2x.py and can be applied before or after it.

Usage: patch_share_surface.py <mesa-source-dir>
"""
import sys
root = sys.argv[1]

# every file gets a comment with this name; it is also how a second run is recognised
MARK = "patch_share_surface"
todo = []


def patch(path, edits):
    s = open(root + "/" + path, encoding="utf-8").read()
    if MARK in s:
        sys.exit("patch_share_surface: %s is already patched; nothing was changed" % path)
    for old, new in edits:
        n = s.count(old)
        assert n == 1, "%s: anchor found %dx, expected 1: %r" % (path, n, old[:60])
        s = s.replace(old, new)
    assert MARK in s, "%s: the inserted code does not name this patch" % path
    todo.append((path, s))


# ------------------------------------------------------------- 1. compositor: wl_drm for kms_swrast
patch("src/egl/drivers/dri2/egl_dri2.h", [(
    "#include <stdbool.h>\n#include <stdint.h>\n",
    "#include <stdbool.h>\n#include <stdint.h>\n#include <stdlib.h>   /* VM: getenv */\n"), (
    "   struct wl_drm            *wl_drm;\n",
    "   struct wl_drm            *wl_drm;\n"
    "   /* VM (mesa/patch_share_surface.py): the compositor's wl_drm as the software platform\n"
    "    * uses it for dumb window buffers, its DRM device and its capabilities (0 = none) */\n"
    "   struct wl_drm            *vm_wl_drm;\n"
    "   int                       vm_dumb_fd;\n"
    "   uint32_t                  vm_drm_caps;\n"), (
    "           disp->Extensions.WL_bind_wayland_display =\n"
    "               (capabilities & __DRI_IMAGE_CAP_GLOBAL_NAMES) != 0;\n",
    "           /* VM (mesa/patch_share_surface.py): kms_swrast has no global names, but\n"
    "            * the prime buffers of the software clients need dma-buf import only.\n"
    "            * Only with the firmware's own switch for its buffer sharing (DRM=1 in\n"
    "            * the environment): without it its compositor exits on such a buffer. */\n"
    "           disp->Extensions.WL_bind_wayland_display =\n"
    "               (capabilities & __DRI_IMAGE_CAP_GLOBAL_NAMES) != 0 ||\n"
    "               (dri2_dpy->image->createImageFromFds != NULL &&\n"
    "                getenv(\"DRM\") != NULL && getenv(\"DRM\")[0] != '\\0' &&\n"
    "                getenv(\"DRM\")[0] != '0');\n")])

# ------------------------------------------------------------- 2. client: dumb buffers over wl_drm
WL_HELPER = r'''/* VM (mesa/patch_share_surface.py): window buffers of the software platform as DRM dumb
 * buffers handed over through wl_drm.  The compositor keeps its reference to such a buffer and
 * can give it a DRM name, neither of which it does for wl_shm memory. */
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

/* EGL_FALSE = not possible here; the caller then allocates wl_shm memory as before */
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

   /* the renderer writes rows of exactly `stride` bytes, so the buffer must have that pitch */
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
   return EGL_TRUE;
}

'''
patch("src/egl/drivers/dri2/platform_wayland.c", [
    ("static EGLBoolean\ndri2_wl_swrast_allocate_buffer(struct dri2_egl_surface *dri2_surf,\n",
     WL_HELPER + "static EGLBoolean\ndri2_wl_swrast_allocate_buffer(struct dri2_egl_surface *dri2_surf,\n"),
    ("   stride = dri2_wl_swrast_get_stride_for_format(format, w);\n   size_map = h * stride;\n\n"
     "   /* Create a shareable buffer */\n",
     "   stride = dri2_wl_swrast_get_stride_for_format(format, w);\n   size_map = h * stride;\n\n"
     "   /* VM (mesa/patch_share_surface.py): a buffer the compositor can name, where possible */\n"
     "   if (vm_swrast_allocate_dumb(dri2_dpy, dri2_surf, format, w, h, stride, data, size, buffer))\n"
     "      return EGL_TRUE;\n\n"
     "   /* Create a shareable buffer */\n"),
    ("      wl_shm_add_listener(dri2_dpy->wl_shm, &shm_listener, dri2_dpy);\n   }\n}\n\n"
     "static const struct wl_registry_listener registry_listener_swrast = {\n",
     "      wl_shm_add_listener(dri2_dpy->wl_shm, &shm_listener, dri2_dpy);\n"
     "   } else if (strcmp(interface, \"wl_drm\") == 0 && version >= 2 && !dri2_dpy->vm_wl_drm) {\n"
     "      /* VM (mesa/patch_share_surface.py): version 2 is the one with prime buffers */\n"
     "      dri2_dpy->vm_wl_drm =\n"
     "         wl_registry_bind(registry, name, &wl_drm_interface, 2);\n"
     "      wl_drm_add_listener(dri2_dpy->vm_wl_drm, &vm_drm_listener, dri2_dpy);\n"
     "   }\n}\n\n"
     "static const struct wl_registry_listener registry_listener_swrast = {\n"),
    ("void\ndri2_teardown_wayland(struct dri2_egl_display *dri2_dpy)\n{\n"
     "   if (dri2_dpy->wl_drm)\n      wl_drm_destroy(dri2_dpy->wl_drm);\n",
     "void\ndri2_teardown_wayland(struct dri2_egl_display *dri2_dpy)\n{\n"
     "   if (dri2_dpy->wl_drm)\n      wl_drm_destroy(dri2_dpy->wl_drm);\n"
     "   /* VM (mesa/patch_share_surface.py): what the software platform bound and opened; the\n"
     "    * proxy has to go before the event queue it is on */\n"
     "   if (dri2_dpy->vm_wl_drm)\n      wl_drm_destroy(dri2_dpy->vm_wl_drm);\n"
     "   if (dri2_dpy->vm_dumb_fd > 0)\n      close(dri2_dpy->vm_dumb_fd);\n"),
])

# ------------------------------------------------------------- 3. client: an image from a DRM name
DRISW_HELPER = r'''/* VM (mesa/patch_share_surface.py): EGL_DRM_BUFFER_MESA for software rendering.  There is no
 * GPU buffer to wrap, so the named DRM dumb buffer is read once and its pixels are uploaded
 * into a texture that the image owns: a snapshot of the buffer. */
#include <fcntl.h>
#include <sys/mman.h>
#include <xf86drm.h>

static int vm_drm_fd = -1;
/* createImageFromName is given a screen and no context: the upload has one of its own.  It and
 * the device belong to the process, and images may be made on any thread: vm_mutex guards both */
static struct pipe_context *vm_upload_ctx;
static struct pipe_screen *vm_upload_screen;
static mtx_t vm_mutex = _MTX_INITIALIZER_NP;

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
   mtx_lock(&vm_mutex);
   /* a software screen has no DRM device of its own and is not told the compositor's: the
    * unit has one card.  Opened once and kept for the life of the process. */
   if (vm_drm_fd < 0)
      vm_drm_fd = open("/dev/dri/card0", O_RDWR | O_CLOEXEC);
   if (vm_drm_fd < 0) {
      mtx_unlock(&vm_mutex);
      return NULL;
   }

   memset(&open_arg, 0, sizeof(open_arg));
   open_arg.name = name;
   if (drmIoctl(vm_drm_fd, DRM_IOCTL_GEM_OPEN, &open_arg)) {
      mtx_unlock(&vm_mutex);
      return NULL;
   }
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
      /* opaque whatever `format` says: the configuration that was run and shows the map */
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
         } else {
            pipe_resource_reference(&tex, NULL);
         }
      }
   }
   /* the pixels are in the texture (or the import failed): the buffer itself is not kept */
   if (map != MAP_FAILED)
      munmap(map, open_arg.size);
   memset(&close_arg, 0, sizeof(close_arg));
   close_arg.handle = open_arg.handle;
   drmIoctl(vm_drm_fd, DRM_IOCTL_GEM_CLOSE, &close_arg);
   mtx_unlock(&vm_mutex);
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

/* the upload context must not outlive the screen it was made on */
static void
drisw_destroy_screen(__DRIscreen *sPriv)
{
   mtx_lock(&vm_mutex);
   if (vm_upload_ctx && vm_upload_screen == dri_screen(sPriv)->base.screen) {
      vm_upload_ctx->destroy(vm_upload_ctx);
      vm_upload_ctx = NULL;
      vm_upload_screen = NULL;
   }
   mtx_unlock(&vm_mutex);
   dri_destroy_screen(sPriv);
}

'''
patch("src/gallium/frontends/dri/drisw.c", [
    ("static __DRIimageExtension driSWImageExtension = {\n    .base = { __DRI_IMAGE, 6 },\n\n",
     DRISW_HELPER + "static __DRIimageExtension driSWImageExtension = {\n    .base = { __DRI_IMAGE, 6 },\n\n"
     "    .createImageFromName = drisw_create_image_from_name,\n"),
    ("   .DestroyScreen = dri_destroy_screen,\n",
     "   .DestroyScreen = drisw_destroy_screen,\n"),
])

# ------------------------------------------------------------- 4. the one-level rule
patch("src/mesa/main/mtypes.h", [(
    "   GLint MaxLevel;           /**< max mipmap level (max=1000), OpenGL 1.2 */\n",
    "   GLint MaxLevel;           /**< max mipmap level (max=1000), OpenGL 1.2 */\n"
    "   /* VM (mesa/patch_share_surface.py): while an EGL image is bound, MaxLevel is held at\n"
    "    * BaseLevel and VmMaxLevelApp is the value to put back.  Kept here and not in the state\n"
    "    * tracker's object because glTexParameter has to end the hold, see texparam.c. */\n"
    "   GLboolean VmMaxLevelHeld;\n"
    "   GLint VmMaxLevelApp;\n")])

patch("src/mesa/main/texparam.c", [(
    "   case GL_TEXTURE_MAX_LEVEL:\n"
    "      if (texObj->MaxLevel == params[0])\n"
    "         return GL_FALSE;\n",
    "   case GL_TEXTURE_MAX_LEVEL:\n"
    "      if (texObj->MaxLevel == params[0]) {\n"
    "         /* VM (mesa/patch_share_surface.py): the application asks for the value an image\n"
    "          * bind left here.  It is the application's own from now on, and the driver is\n"
    "          * not told about a call that changes nothing, so it is noted here. */\n"
    "         texObj->VmMaxLevelHeld = GL_FALSE;\n"
    "         return GL_FALSE;\n"
    "      }\n"), (
    "      incomplete(ctx, texObj);\n\n"
    "      /** From ARB_texture_storage:\n",
    "      incomplete(ctx, texObj);\n"
    "      /* VM (mesa/patch_share_surface.py): the application's own value, not to be replaced\n"
    "       * by the one from before an image bind */\n"
    "      texObj->VmMaxLevelHeld = GL_FALSE;\n\n"
    "      /** From ARB_texture_storage:\n")])

patch("src/mesa/state_tracker/st_cb_eglimage.c", [(
    "   stObj->level_override = stimg->level;\n",
    "   stObj->level_override = stimg->level;\n"
    "   /* VM (mesa/patch_share_surface.py): an image is one level.  With GL's default mipmap min\n"
    "    * filter, which the navigation leaves in place, the texture would count as incomplete and\n"
    "    * Mesa's opaque black fallback texture would be sampled in its place; the unit's own\n"
    "    * driver samples the one level.  The application's value goes back in prep_teximage(). */\n"
    "   if (!texObj->VmMaxLevelHeld) {\n"
    "      texObj->VmMaxLevelApp = texObj->MaxLevel;\n"
    "      texObj->VmMaxLevelHeld = GL_TRUE;\n"
    "   }\n"
    "   texObj->MaxLevel = texObj->BaseLevel;\n")])

patch("src/mesa/state_tracker/st_cb_texture.c", [(
    "      stObj->layer_override = -1;\n"
    "      stObj->level_override = -1;\n"
    "      pipe_resource_reference(&stObj->pt, NULL);\n",
    "      stObj->layer_override = -1;\n"
    "      stObj->level_override = -1;\n"
    "      pipe_resource_reference(&stObj->pt, NULL);\n"
    "      /* VM (mesa/patch_share_surface.py): no longer an image, so no longer one level - the\n"
    "       * levels the application supplies from here on must count again */\n"
    "      if (texObj->VmMaxLevelHeld) {\n"
    "         texObj->MaxLevel = texObj->VmMaxLevelApp;\n"
    "         texObj->VmMaxLevelHeld = GL_FALSE;\n"
    "      }\n")])

# every anchor was found and nothing was patched before: only now is anything written
for path, s in todo:
    open(root + "/" + path, "w", encoding="utf-8").write(s)
    print("patched", path)
