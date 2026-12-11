#!/usr/bin/env python3
"""Draw-time diagnostics for the software share-surface path (Mesa 20.3.5) - logging only.

patch_share_surface_sw.py gets the navigation's map picture into a texture that the application
binds with glEGLImageTargetTexture2DOES every frame, and the application's window is still black
where the map belongs.  This patch records what the existing log cannot show: which texture object
the image went to, and what Mesa and llvmpipe actually do when the application draws with it.  It
changes no state that GL can observe.  The two things it does besides reading are named here: for a
draw it logs it wraps the draw in an occlusion query and maps the texture and the colour buffer
read-only, which makes llvmpipe finish the pending scene earlier than it would (same pixels, other
timing).

Applied after patch_llvmpipe_msaa2x.py and patch_share_surface_sw.py (the build takes patch_*.py in
name order).  Same switch and log file as the share-surface patch: `touch /tmp/vm-egl-debug` (a
process looks once), read /tmp/vm-egl.log.  Every line starts with "[pid] " and a record name:

  upload#N     drisw_create_image_from_name: the resource the buffer's pixels were uploaded into
  bind#N       glEGLImageTargetTexture2D of such an image: texture object, unit, context, the
               texture's state before the bind, and the counters of the draws since the last bind
  draw#N       a draw whose fragment program samples a unit that holds such a texture object
               (five lines; the first 60 per process, then every 500th)
  draw#N prog  once per program (the first four of the draw# records, the first two of the
               suspect# records): its fragment shader source; its uniform values
  suspect#N    the same five lines for a draw that samples an incomplete texture (Mesa substitutes
               opaque black) or a texture of the map's size that the image was not bound to
               (N counts all such draws; written are the first 30 in the share group the image
               was bound in and the first 10 in the process's other contexts, then every 500th
               of each)
  miss#N       a draw while the image's texture is bound on a unit the program does not sample
  texevent#N   glGenerateMipmap / glTexImage / delete on the image's texture
  clear#N      a colour clear after a draw#, before the next bind
  blit#N, rtt#N  glBlitFramebuffer; the image's texture attached to a framebuffer object
  glerror#N    every GL error of a process that imported a share surface (N counts all; written
               are the first 25 of each context, then every 500th)

Only textures that receive an image made by drisw_create_image_from_name are followed, so the
compositor (which binds an EGL image for every client buffer) logs nothing.

Usage: patch_zz_draw_log.py <mesa-source-dir>
"""
import sys
root = sys.argv[1]


MARK = "patch_zz_draw_log.py"       # every inserted block names this script
planned = []


def patch(path, edits):
    """Same rule as in patch_share_surface_sw.py - every anchor must be there exactly once - but
    nothing is written before all files have passed (see the end of this script)."""
    p = root + "/" + path
    s = open(p, encoding="utf-8").read()
    assert MARK not in s, "%s: this patch is already applied" % path
    for old, new in edits:
        assert s.count(old) == 1, "%s: anchor found %dx: %r" % (path, s.count(old), old[:60])
        s = s.replace(old, new)
    assert MARK in s, "%s: no marker in the inserted text" % path
    planned.append((path, p, s))


def after(anchor, text):
    return (anchor, anchor + text)


def before(anchor, text):
    return (anchor, text + anchor)


# --------------------------------------------------------------- core: the log, uploads, GL errors
# src/mesa/main/errors.c is in libmesa_common, which the state tracker and (in the megadriver)
# frontends/dri both link against, so the three places that log share one writer and one switch.
ERRORS_H = r'''
/* VM draw diagnostics (patch_zz_draw_log.py): /tmp/vm-egl.log, switch /tmp/vm-egl-debug */
extern int
_vm_dl_enabled(void);

extern void
_vm_dl_puts(const char *text);

extern void
_vm_dl_log(const char *fmtString, ...) PRINTFLIKE(1, 2);

extern int
_vm_dl_tick(unsigned *counter, unsigned first, unsigned every);

extern void
_vm_dl_note_upload(const void *resource, int width, int height);

extern unsigned
_vm_dl_upload_serial(const void *resource);

extern unsigned
_vm_dl_uploads(void);

extern unsigned
_vm_dl_gl_errors(void);

'''

ERRORS_C = r'''

/* ---------------------------------------------------------------------------------------------
 * VM draw diagnostics (patch_zz_draw_log.py).  `touch /tmp/vm-egl-debug` in the unit (a process
 * looks once), then read /tmp/vm-egl.log - the switch and the file of patch_share_surface_sw.py.
 */
#include <fcntl.h>
#include <string.h>
#include <unistd.h>
#include <sys/stat.h>

int
_vm_dl_enabled(void)
{
   static int enabled = -1;
   struct stat st;

   if (enabled < 0)
      enabled = stat("/tmp/vm-egl-debug", &st) == 0;
   return enabled;
}

/* Appends the text to the log, each of its lines with the "[pid] " prefix of the existing log.
 * A record of several lines goes out in one write() as long as it fits the buffer. */
void
_vm_dl_puts(const char *text)
{
   char out[4096];
   size_t used = 0;
   int fd;

   if (!_vm_dl_enabled() || !text)
      return;
   fd = open("/tmp/vm-egl.log", O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0666);
   if (fd < 0)
      return;
   while (*text) {
      size_t len = strcspn(text, "\n");
      int n;

      if (len > 1500)
         len = 1500;
      if (used && used + len + 32 > sizeof(out)) {
         if (write(fd, out, used) < 0)
            break;
         used = 0;
      }
      n = snprintf(out + used, sizeof(out) - used, "[%d] %.*s\n", (int) getpid(), (int) len, text);
      if (n > 0)
         used += (size_t) n;
      text += len;
      text += strcspn(text, "\n");      /* the rest of an over-long line is dropped */
      if (*text)
         text++;
   }
   if (used && write(fd, out, used) < 0)
      used = 0;
   close(fd);
}

void
_vm_dl_log(const char *fmtString, ...)
{
   char text[1536];
   va_list args;

   if (!_vm_dl_enabled())
      return;
   va_start(args, fmtString);
   vsnprintf(text, sizeof(text), fmtString, args);
   va_end(args);
   _vm_dl_puts(text);
}

/* Rate limiter: true for the first `first` calls and then for every `every`-th (0 = never again). */
int
_vm_dl_tick(unsigned *counter, unsigned first, unsigned every)
{
   const unsigned n = ++*counter;

   return n <= first || (every && n % every == 0);
}

/* The resources drisw_create_image_from_name() uploaded a share surface into: the last eight. */
static const void *vm_dl_upload_res[8];
static unsigned vm_dl_upload_no[8];
static unsigned vm_dl_upload_count;
static unsigned vm_dl_error_count;

void
_vm_dl_note_upload(const void *resource, int width, int height)
{
   unsigned n;

   if (!_vm_dl_enabled() || !resource)
      return;
   n = ++vm_dl_upload_count;
   vm_dl_upload_res[n % 8] = resource;
   vm_dl_upload_no[n % 8] = n;
   if (n <= 60 || n % 500 == 0)
      _vm_dl_log("upload#%u res=%p %dx%d\n", n, resource, width, height);
}

/* The number of the upload that went into this resource; 0 = not one of the last eight. */
unsigned
_vm_dl_upload_serial(const void *resource)
{
   unsigned i, serial = 0;

   for (i = 0; i < 8; i++)
      if (resource && vm_dl_upload_res[i] == resource && vm_dl_upload_no[i] > serial)
         serial = vm_dl_upload_no[i];
   return serial;
}

unsigned
_vm_dl_uploads(void)
{
   return vm_dl_upload_count;
}

unsigned
_vm_dl_gl_errors(void)
{
   return vm_dl_error_count;
}
/* --------------------------------------------------------------------------------------------- */
'''

ERRORS_HOOK = r'''
   /* VM draw diagnostics: the GL errors of a process that imports share surfaces */
   if (_vm_dl_enabled() && _vm_dl_uploads()) {
      /* a line budget per context (the pointers are compared only), so that the errors of one
       * context of the process cannot use up the lines of another; the last entry is shared by
       * all contexts after the seventh */
      static struct { const void *ctx; unsigned lines; } vm_dl_err[8];
      unsigned vm_dl_i;
      char vm_dl_msg[200];
      va_list vm_dl_args;

      vm_dl_error_count++;
      for (vm_dl_i = 0; vm_dl_i < 7; vm_dl_i++) {
         if (vm_dl_err[vm_dl_i].ctx == (const void *) ctx)
            break;
         if (!vm_dl_err[vm_dl_i].ctx) {
            vm_dl_err[vm_dl_i].ctx = ctx;
            break;
         }
      }
      if (_vm_dl_tick(&vm_dl_err[vm_dl_i].lines, 25, 500)) {
         va_start(vm_dl_args, fmtString);
         vsnprintf(vm_dl_msg, sizeof(vm_dl_msg), fmtString, vm_dl_args);
         va_end(vm_dl_args);
         _vm_dl_log("glerror#%u ctx=%p 0x%x %s: %s\n", vm_dl_error_count, (void *) ctx,
                    (unsigned) error, _mesa_enum_to_string(error), vm_dl_msg);
      }
   }
'''

patch("src/mesa/main/errors.h", [
    before("extern void\n_mesa_error_no_memory(const char *caller);\n", ERRORS_H.lstrip("\n")),
])
patch("src/mesa/main/errors.c", [
    after("static FILE *LogFile = NULL;\n", ERRORS_C),
    after("   static GLuint error_msg_id = 0;\n\n   _mesa_debug_get_id(&error_msg_id);\n\n"
          "   do_output = should_output(ctx, error, fmtString);\n", ERRORS_HOOK),
])

# ------------------------------------------------------------------- the upload target in drisw.c
patch("src/gallium/frontends/dri/drisw.c", [
    before("static int vm_drm_fd = -1;\n",
           "/* VM draw diagnostics (patch_zz_draw_log.py), in src/mesa/main/errors.c */\n"
           "extern void _vm_dl_note_upload(const void *resource, int width, int height);\n\n"),
    after("            vm_upload_ctx->flush(vm_upload_ctx, NULL, 0);\n",
          "            _vm_dl_note_upload(tex, width, height);\n"),
])

# ------------------------------------------------------------------------ state tracker: the hooks
ST_H = r'''
/* VM draw diagnostics (patch_zz_draw_log.py); all of it is in st_cb_eglimage.c */
struct gl_context;
struct gl_framebuffer;
struct gl_renderbuffer_attachment;
struct gl_texture_object;
struct pipe_query;

extern unsigned
st_vm_dl_draw_begin(struct gl_context *ctx, struct pipe_query **query);

extern void
st_vm_dl_draw_end(struct gl_context *ctx, unsigned n, struct pipe_query *query,
                  unsigned mode, unsigned count, unsigned nr_prims, int indexed);

extern void
st_vm_dl_tex_event(struct gl_context *ctx, struct gl_texture_object *texObj,
                   const char *what, int level);

extern void
st_vm_dl_tex_deleted(struct gl_context *ctx, struct gl_texture_object *texObj);

extern void
st_vm_dl_clear(struct gl_context *ctx, unsigned mask);

extern void
st_vm_dl_blit(struct gl_context *ctx, const struct gl_framebuffer *readFB,
              const struct gl_framebuffer *drawFB,
              int srcX0, int srcY0, int srcX1, int srcY1,
              int dstX0, int dstY0, int dstX1, int dstY1, unsigned mask);

extern void
st_vm_dl_render_texture(struct gl_context *ctx, const struct gl_framebuffer *fb,
                        const struct gl_renderbuffer_attachment *att);

'''

ST_C = r'''

/* ---------------------------------------------------------------------------------------------
 * VM draw diagnostics (patch_zz_draw_log.py): what happens when the application draws with the
 * texture a share image was bound to.  Logging only; see the patch script for the record names.
 */
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include "c11/threads.h"
#include "main/enums.h"
#include "main/fbobject.h"
#include "main/formats.h"
#include "main/macros.h"
#include "main/mtypes.h"
#include "compiler/nir_types.h"
#include "compiler/glsl/ir_uniform.h"
#include "pipe/p_context.h"
#include "pipe/p_defines.h"
#include "pipe/p_state.h"

#define VM_DL_TEX_MAX 16

/* A texture object that received a share image.  The pointers are compared, never followed. */
struct vm_dl_tex {
   const struct gl_texture_object *tex;
   const struct pipe_resource *res;   /* the image resource of its last bind */
   unsigned binds;                    /* how often an image was bound to it */
   unsigned bind_no;                  /* number of its last bind (bind#N) */
   unsigned upload_no;                /* number of the upload into that resource (upload#N) */
   unsigned width, height;
};

static struct vm_dl_tex vm_dl_table[VM_DL_TEX_MAX];
static unsigned vm_dl_ntex;           /* entries in use; 0 = nothing to look for in this process */
static mtx_t vm_dl_mutex = _MTX_INITIALIZER_NP;

/* Counters; all but `binds` start again at every bind.  The pointers are compared only. */
static struct {
   unsigned binds;                       /* share binds of this process */
   const struct gl_context *bind_ctx;    /* the context of the last bind */
   const struct gl_shared_state *bind_shared;
   const struct gl_context *draw_ctx;    /* the context of the last share draw since, or NULL */
   unsigned draws;          /* draws in the binding context */
   unsigned draws_other;    /* draws in the other contexts of the process */
   unsigned share;          /* draws that sample a unit holding a share texture */
   unsigned fallback;       /* ... and got Mesa's black fallback texture instead of it */
   unsigned suspect;        /* suspect# draws */
   unsigned miss;           /* miss# draws */
   unsigned after_share;    /* draws after the last share draw, in its context */
   unsigned clears_after;   /* colour clears after the last share draw, in its context */
   unsigned errors;         /* GL error count at the bind */
} vm_dl_frame;

struct vm_dl_buf {
   char s[8000];
   size_t len;
};

static void
vm_dl_add(struct vm_dl_buf *b, const char *fmt, ...) PRINTFLIKE(2, 3);

static void
vm_dl_add(struct vm_dl_buf *b, const char *fmt, ...)
{
   va_list ap;
   int n;

   if (b->len >= sizeof(b->s) - 1)
      return;
   va_start(ap, fmt);
   n = vsnprintf(b->s + b->len, sizeof(b->s) - b->len, fmt, ap);
   va_end(ap);
   if (n > 0)
      b->len = MIN2(b->len + (size_t) n, sizeof(b->s) - 1);
}

static bool
vm_dl_lookup(const struct gl_texture_object *tex, struct vm_dl_tex *out)
{
   bool found = false;
   unsigned i;

   if (!tex || !vm_dl_ntex)
      return false;
   /* called for every sampler of every draw: look without the lock first */
   for (i = 0; i < VM_DL_TEX_MAX; i++)
      if (vm_dl_table[i].tex == tex)
         break;
   if (i == VM_DL_TEX_MAX)
      return false;
   mtx_lock(&vm_dl_mutex);
   for (i = 0; i < VM_DL_TEX_MAX; i++) {
      if (vm_dl_table[i].tex == tex) {
         if (out)
            *out = vm_dl_table[i];
         found = true;
         break;
      }
   }
   mtx_unlock(&vm_dl_mutex);
   return found;
}

/* Is this the size of an image that was bound to one of the followed textures? */
static bool
vm_dl_share_size(unsigned width, unsigned height)
{
   bool found = false;
   unsigned i;

   mtx_lock(&vm_dl_mutex);
   for (i = 0; i < VM_DL_TEX_MAX; i++)
      if (vm_dl_table[i].tex && vm_dl_table[i].width == width && vm_dl_table[i].height == height)
         found = true;
   mtx_unlock(&vm_dl_mutex);
   return found;
}

/* GL enum as a name without the "GL_" */
static const char *
vm_dl_enum(unsigned e)
{
   const char *s = _mesa_enum_to_string(e);

   if (!s)
      return "?";
   return strncmp(s, "GL_", 3) == 0 ? s + 3 : s;
}

static const char *
vm_dl_factor(unsigned e)
{
   return e == GL_ZERO ? "ZERO" : e == GL_ONE ? "ONE" : vm_dl_enum(e);
}

static const char *
vm_dl_target_index(int index)
{
   static const char *other[] = { "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11",
                                  "12", "13", "14", "15" };

   if (index == TEXTURE_2D_INDEX)
      return "2D";
   if (index == TEXTURE_EXTERNAL_INDEX)
      return "EXTERNAL_OES";
   if (index < 0)
      return "none";
   return index < (int) ARRAY_SIZE(other) ? other[index] : "?";
}

static const char *
vm_dl_format(enum pipe_format format)
{
   return format == PIPE_FORMAT_NONE ? "none" : util_format_short_name(format);
}

static void
vm_dl_fb_name(const struct gl_framebuffer *fb, char *buf, size_t size)
{
   if (!fb)
      snprintf(buf, size, "none");
   else if (_mesa_is_winsys_fbo(fb))
      snprintf(buf, size, "window");
   else
      snprintf(buf, size, "FBO %u", fb->Name);
}

static void
vm_dl_scissor(const struct gl_context *ctx, char *buf, size_t size)
{
   if (ctx->Scissor.EnableFlags & 1)
      snprintf(buf, size, "%d,%d %dx%d", ctx->Scissor.ScissorArray[0].X,
               ctx->Scissor.ScissorArray[0].Y, ctx->Scissor.ScissorArray[0].Width,
               ctx->Scissor.ScissorArray[0].Height);
   else
      snprintf(buf, size, "off");
}

static void
vm_dl_colormask(const struct gl_context *ctx, char buf[5])
{
   const unsigned m = GET_COLORMASK(ctx->Color.ColorMask, 0);

   buf[0] = m & 1 ? 'R' : '-';
   buf[1] = m & 2 ? 'G' : '-';
   buf[2] = m & 4 ? 'B' : '-';
   buf[3] = m & 8 ? 'A' : '-';
   buf[4] = 0;
}

/* One sampler of the fragment program: where it points and what is there. */
struct vm_dl_slot {
   unsigned unit;                      /* texture image unit (the sampler uniform's value) */
   int target;                         /* gl_texture_index of the sampler's type, -1 = none */
   struct gl_texture_object *bound;    /* the texture bound on that unit for that target */
   struct gl_texture_object *used;     /* what Mesa samples: `bound`, or its fallback texture */
   struct gl_sampler_object *sampobj;  /* sampler object bound on the unit, or NULL */
   struct gl_texture_object *share;    /* a followed texture bound on that unit (any target) */
   int share_target;
   struct vm_dl_tex entry;             /* its table entry */
};

static void
vm_dl_slot_info(struct gl_context *ctx, const struct gl_program *prog, unsigned slot,
                struct vm_dl_slot *s)
{
   const struct gl_texture_unit *u;
   int t;

   memset(s, 0, sizeof(*s));
   s->target = s->share_target = -1;
   s->unit = prog->SamplerUnits[slot];
   if (s->unit >= ARRAY_SIZE(ctx->Texture.Unit))
      return;
   u = &ctx->Texture.Unit[s->unit];
   s->target = ffs(prog->TexturesUsed[s->unit]) - 1;
   if (s->target >= NUM_TEXTURE_TARGETS)
      s->target = -1;
   s->bound = s->target >= 0 ? u->CurrentTex[s->target] : NULL;
   s->used = u->_Current;
   s->sampobj = u->Sampler;
   if (vm_dl_lookup(s->bound, &s->entry)) {
      s->share = s->bound;
      s->share_target = s->target;
      return;
   }
   for (t = 0; t < NUM_TEXTURE_TARGETS; t++) {
      if (vm_dl_lookup(u->CurrentTex[t], &s->entry)) {
         s->share = u->CurrentTex[t];
         s->share_target = t;
         return;
      }
   }
}

/* The completeness test Mesa uses when it decides what a sampler gets (texstate.c,
 * update_single_program_texture), on the cached flags as they are - nothing is recomputed here. */
static bool
vm_dl_complete(const struct gl_context *ctx, const struct gl_texture_object *tex,
               const struct gl_sampler_object *sampobj)
{
   if (!tex || tex->BaseLevel < 0 || tex->BaseLevel >= MAX_TEXTURE_LEVELS)
      return false;
   /* without a base image a texture is not complete, and _mesa_is_texture_complete() may look
    * into that image */
   if (!tex->Image[0][tex->BaseLevel])
      return false;
   return _mesa_is_texture_complete(tex, sampobj ? sampobj : &tex->Sampler,
                                    ctx->Const.ForceIntegerTexNearest);
}

static const struct gl_texture_image *
vm_dl_base_image(const struct gl_texture_object *tex)
{
   if (!tex || tex->BaseLevel < 0 || tex->BaseLevel >= MAX_TEXTURE_LEVELS)
      return NULL;
   return tex->Image[0][tex->BaseLevel];
}

/* Reads a 2D resource of a 32-bit RGB format back through a read-only map: for the left, middle
 * and right third the percent of the sampled pixels (every 8th in x and y) that are not black,
 * alpha ignored, and the pixel at px,py.  For a multisampled llvmpipe resource this is sample 0. */
static bool
vm_dl_readback(struct pipe_context *pipe, struct pipe_resource *res, unsigned level,
               unsigned layer, unsigned w, unsigned h, unsigned pct[3],
               unsigned px, unsigned py, uint32_t *pixel)
{
   unsigned total[3] = { 0, 0, 0 }, lit[3] = { 0, 0, 0 }, x, y, i;
   struct pipe_transfer *xfer = NULL;
   const uint8_t *map;

   pct[0] = pct[1] = pct[2] = 0;
   *pixel = 0;
   if (!res || !w || !h || px >= w || py >= h || layer != 0 || level > res->last_level ||
       w > u_minify(res->width0, level) || h > u_minify(res->height0, level) ||
       (res->target != PIPE_TEXTURE_2D && res->target != PIPE_TEXTURE_RECT))
      return false;
   switch (res->format) {
   case PIPE_FORMAT_B8G8R8A8_UNORM:
   case PIPE_FORMAT_B8G8R8X8_UNORM:
   case PIPE_FORMAT_R8G8B8A8_UNORM:
   case PIPE_FORMAT_R8G8B8X8_UNORM:
   case PIPE_FORMAT_B8G8R8A8_SRGB:
   case PIPE_FORMAT_B8G8R8X8_SRGB:
   case PIPE_FORMAT_R8G8B8A8_SRGB:
   case PIPE_FORMAT_R8G8B8X8_SRGB:
      break;
   default:
      return false;
   }
   map = pipe_transfer_map(pipe, res, level, layer, PIPE_MAP_READ, 0, 0, w, h, &xfer);
   if (!map)
      return false;
   for (y = 0; y < h; y += 8) {
      const uint32_t *row = (const uint32_t *) (map + (size_t) y * xfer->stride);

      for (x = 0; x < w; x += 8) {
         i = x * 3 / w;
         total[i]++;
         if (row[x] & 0xffffff)
            lit[i]++;
      }
   }
   *pixel = ((const uint32_t *) (map + (size_t) py * xfer->stride))[px];
   pipe_transfer_unmap(pipe, xfer);
   for (i = 0; i < 3; i++)
      pct[i] = total[i] ? lit[i] * 100 / total[i] : 0;
   return true;
}

/* glEGLImageTargetTexture2D / TexStorage, called before the image is bound: remember the texture
 * object, log the bind and the counters of the draws since the previous one. */
static void
vm_dl_bind(struct gl_context *ctx, struct gl_texture_object *texObj, GLenum target,
           const struct st_egl_image *stimg)
{
   const struct st_texture_object *stObj = st_texture_object(texObj);
   const struct gl_texture_image *lvl1;
   struct vm_dl_tex *e = NULL;
   unsigned i, upload, n, binds, errors;
   char lvl1s[40];

   if (!_vm_dl_enabled() || !texObj || !stimg->texture)
      return;
   /* only images of the share-surface import; the compositor's client buffers are not followed */
   upload = _vm_dl_upload_serial(stimg->texture);
   if (!upload)
      return;

   mtx_lock(&vm_dl_mutex);
   for (i = 0; i < VM_DL_TEX_MAX; i++) {
      if (vm_dl_table[i].tex == texObj) {
         e = &vm_dl_table[i];
         break;
      }
   }
   if (!e) {
      /* a free entry, else the one whose last bind is the oldest */
      e = &vm_dl_table[0];
      for (i = 0; i < VM_DL_TEX_MAX; i++) {
         if (!vm_dl_table[i].tex) {
            e = &vm_dl_table[i];
            break;
         }
         if (vm_dl_table[i].bind_no < e->bind_no)
            e = &vm_dl_table[i];
      }
      if (!e->tex)
         vm_dl_ntex++;
      memset(e, 0, sizeof(*e));
      e->tex = texObj;
   }
   n = ++vm_dl_frame.binds;
   e->res = stimg->texture;
   e->binds++;
   e->bind_no = n;
   e->upload_no = upload;
   e->width = stimg->texture->width0;
   e->height = stimg->texture->height0;
   binds = e->binds;
   mtx_unlock(&vm_dl_mutex);

   errors = _vm_dl_gl_errors();
   if (n <= 60 || n % 500 == 0) {
      lvl1 = texObj->Image[0][1];
      if (lvl1)
         snprintf(lvl1s, sizeof(lvl1s), "%ux%u", lvl1->Width, lvl1->Height);
      else
         snprintf(lvl1s, sizeof(lvl1s), "none");
      _vm_dl_log("bind#%u ctx=%p share=%p tex=%p name=%u unit=%u target=%s | image res=%p %ux%u "
                 "%s (image format %s) upload#%u (the latest is #%u) | this texture: bind %u, before it "
                 "surface_based=%d min=%s mag=%s BaseLevel=%d MaxLevel=%d level1=%s\n"
                 "bind#%u since the previous bind: draws=%u in its context (+%u in other "
                 "contexts), with a share texture=%u (fallback=%u), suspect=%u, miss=%u, draws "
                 "after the last share draw=%u, clears after it=%u, GL errors=%u\n",
                 n, (void *) ctx, (void *) ctx->Shared, (void *) texObj, texObj->Name,
                 ctx->Texture.CurrentUnit, vm_dl_enum(target), (void *) stimg->texture,
                 stimg->texture->width0, stimg->texture->height0,
                 vm_dl_format(stimg->texture->format), vm_dl_format(stimg->format), upload,
                 _vm_dl_uploads(), binds, (int) stObj->surface_based, vm_dl_enum(texObj->Sampler.MinFilter),
                 vm_dl_enum(texObj->Sampler.MagFilter), texObj->BaseLevel, texObj->MaxLevel,
                 lvl1s,
                 n, vm_dl_frame.draws, vm_dl_frame.draws_other, vm_dl_frame.share,
                 vm_dl_frame.fallback, vm_dl_frame.suspect, vm_dl_frame.miss,
                 vm_dl_frame.after_share, vm_dl_frame.clears_after, errors - vm_dl_frame.errors);
   }
   vm_dl_frame.draws = vm_dl_frame.draws_other = 0;
   vm_dl_frame.share = vm_dl_frame.fallback = 0;
   vm_dl_frame.suspect = vm_dl_frame.miss = 0;
   vm_dl_frame.after_share = vm_dl_frame.clears_after = 0;
   vm_dl_frame.bind_ctx = ctx;
   vm_dl_frame.bind_shared = ctx->Shared;
   vm_dl_frame.draw_ctx = NULL;
   vm_dl_frame.errors = errors;
}

/* A sampler that does not point at a followed texture, but is worth a record all the same: Mesa
 * samples its black fallback texture instead of the bound one (the bound one is incomplete), or
 * the bound texture has the size of a share image (in the binding context's share group) - the
 * application may draw the map through another texture object than the one the image went to. */
static const char *
vm_dl_suspect_slot(const struct gl_context *ctx, const struct vm_dl_slot *s)
{
   const struct gl_texture_image *img = vm_dl_base_image(s->bound);

   if (s->share || !s->bound)
      return NULL;
   if (s->used != s->bound)
      return "NOT a followed texture; it is not what gets sampled";
   if (img && ctx->Shared == vm_dl_frame.bind_shared &&
       vm_dl_share_size(img->Width, img->Height))
      return "NOT a followed texture; it has the size of a share image";
   return NULL;
}

#define VM_DL_SUSPECT 0x80000000u   /* in the record number: a suspect# record, not a draw# one */

/* Called for every draw, after the state for it was validated and before it goes to the driver.
 * Returns the number of the record to write for it (0 = none) and, for such a draw, an occlusion
 * query that is running. */
unsigned
st_vm_dl_draw_begin(struct gl_context *ctx, struct pipe_query **query)
{
   static unsigned share_draws, suspect_draws, suspect_here, suspect_else, miss_lines;
   struct pipe_context *pipe = st_context(ctx)->pipe;
   const struct gl_program *prog;
   struct vm_dl_slot s;
   GLbitfield samplers;
   bool share = false, fallback = false, suspect = false;
   unsigned slot, u, t, n;
   char fbs[24];

   *query = NULL;
   if (!vm_dl_ntex)
      return 0;
   if (ctx == vm_dl_frame.bind_ctx)
      vm_dl_frame.draws++;
   else
      vm_dl_frame.draws_other++;
   if (ctx == vm_dl_frame.draw_ctx)
      vm_dl_frame.after_share++;
   prog = ctx->FragmentProgram._Current;
   if (!prog || !prog->SamplersUsed)
      return 0;

   for (slot = 0, samplers = prog->SamplersUsed; samplers; slot++, samplers >>= 1) {
      if (!(samplers & 1))
         continue;
      vm_dl_slot_info(ctx, prog, slot, &s);
      if (s.share) {
         share = true;
         if (s.used != s.share)
            fallback = true;
      } else if (vm_dl_suspect_slot(ctx, &s)) {
         suspect = true;
      }
   }

   if (share) {
      vm_dl_frame.share++;
      if (fallback)
         vm_dl_frame.fallback++;
      vm_dl_frame.draw_ctx = ctx;
      vm_dl_frame.after_share = 0;
      vm_dl_frame.clears_after = 0;
      if (!_vm_dl_tick(&share_draws, 60, 500))
         return 0;
      n = share_draws & ~VM_DL_SUSPECT;
      if (!n)
         return 0;
   } else if (suspect) {
      /* two budgets: the other contexts of the process (the map is rendered in this process
       * too) must not use up the records of the share group the image was bound in */
      const bool here = ctx->Shared == vm_dl_frame.bind_shared;

      vm_dl_frame.suspect++;
      n = ++suspect_draws & ~VM_DL_SUSPECT;
      if (!_vm_dl_tick(here ? &suspect_here : &suspect_else, here ? 30 : 10, 500) || !n)
         return 0;
      n |= VM_DL_SUSPECT;
   } else {
      /* a followed texture is bound in this context, on a unit this program does not sample? */
      for (u = 0; u < MIN2((unsigned) ctx->Texture.NumCurrentTexUsed,
                           (unsigned) ARRAY_SIZE(ctx->Texture.Unit)); u++) {
         for (t = 0; t < NUM_TEXTURE_TARGETS; t++) {
            struct gl_texture_object *tex = ctx->Texture.Unit[u].CurrentTex[t];
            struct vm_dl_buf b;

            if (!vm_dl_lookup(tex, NULL))
               continue;
            vm_dl_frame.miss++;
            if (!_vm_dl_tick(&miss_lines, 20, 500))
               return 0;
            b.len = 0;
            b.s[0] = 0;
            vm_dl_fb_name(ctx->DrawBuffer, fbs, sizeof(fbs));
            vm_dl_add(&b, "miss#%u (after bind#%u) ctx=%p prog=%u target=%s: share tex=%p "
                      "name=%u is bound on unit %u as %s, the fragment program samples",
                      miss_lines, vm_dl_frame.binds, (void *) ctx, prog->Id, fbs, (void *) tex,
                      tex->Name, u, vm_dl_target_index(t));
            for (slot = 0, samplers = prog->SamplersUsed; samplers && slot < 8;
                 slot++, samplers >>= 1) {
               if (!(samplers & 1))
                  continue;
               vm_dl_slot_info(ctx, prog, slot, &s);
               vm_dl_add(&b, " unit %u (%s, tex name %u)", s.unit, vm_dl_target_index(s.target),
                         s.bound ? s.bound->Name : 0);
            }
            vm_dl_add(&b, "\n");
            _vm_dl_puts(b.s);
            return 0;
         }
      }
      return 0;
   }

   /* this draw gets a record: count the samples it writes */
   if (pipe->create_query && pipe->begin_query && pipe->end_query &&
       pipe->get_query_result && pipe->destroy_query) {
      *query = pipe->create_query(pipe, PIPE_QUERY_OCCLUSION_COUNTER, 0);
      if (*query && !pipe->begin_query(pipe, *query)) {
         pipe->destroy_query(pipe, *query);
         *query = NULL;
      }
   }
   return n;
}

/* Once per program its fragment shader; its uniform values then and, for the draw# records, at
 * record 20 and 60.  The programs are remembered by pointer (compared only): GL names repeat
 * between the share groups of a process.  The draw# records have four entries of their own, so
 * that suspect# records of other contexts cannot use them up. */
static void
vm_dl_program(struct gl_context *ctx, struct vm_dl_buf *b, const char *tag, unsigned n,
              bool suspect)
{
   static const void *dumped[2][4];
   const void **seen = dumped[suspect ? 1 : 0];
   const unsigned max = suspect ? 2 : 4;
   const struct gl_shader_program *sp =
      ctx->_Shader ? ctx->_Shader->ReferencedPrograms[MESA_SHADER_FRAGMENT] : NULL;
   const struct gl_shader_program_data *d;
   bool source = false;
   unsigned i, c, shown = 0;
   size_t line;

   if (!sp)
      return;
   for (i = 0; i < max; i++) {
      if (seen[i] == (const void *) sp)
         break;
      if (!seen[i]) {
         seen[i] = sp;
         source = true;
         break;
      }
   }
   if (!source && (suspect || (n != 20 && n != 60)))
      return;

   for (i = 0; source && i < sp->NumShaders; i++) {
      const struct gl_shader *sh = sp->Shaders[i];
      unsigned lines = 0;
      const char *p;

      if (!sh || sh->Stage != MESA_SHADER_FRAGMENT || !sh->Source)
         continue;
      for (p = sh->Source; *p && lines < 45; ) {
         const size_t len = strcspn(p, "\n");

         if (strspn(p, " \t\r") < len) {
            vm_dl_add(b, "%s prog %u fs| %.*s\n", tag, sp->Name, (int) MIN2(len, 160), p);
            lines++;
         }
         p += len;
         if (*p)
            p++;
      }
      if (*p)
         vm_dl_add(b, "%s prog %u fs| ... (cut)\n", tag, sp->Name);
   }
   if (source && !sp->NumShaders)
      vm_dl_add(b, "%s prog %u: no shader attached any more, source not available\n", tag,
                sp->Name);
   if (b->len) {
      /* the source goes out on its own, so that it cannot crowd the uniforms out of the buffer */
      _vm_dl_puts(b->s);
      b->len = 0;
      b->s[0] = 0;
   }

   d = sp->data;
   line = b->len;
   vm_dl_add(b, "%s prog %u uniforms:", tag, sp->Name);
   for (i = 0; d && d->UniformStorage && i < d->NumUniformStorage && shown < 24; i++) {
      const struct gl_uniform_storage *u = &d->UniformStorage[i];
      const struct glsl_type *type;
      unsigned comps;

      if (u->hidden || u->builtin || u->is_shader_storage || u->block_index != -1 ||
          !u->storage || !u->type || !u->name)
         continue;
      if (b->len - line > 900) {
         /* the log writer cuts a line at 1500 characters: continue on a new one */
         vm_dl_add(b, "\n");
         line = b->len;
         vm_dl_add(b, "%s prog %u uniforms (continued):", tag, sp->Name);
      }
      shown++;
      type = glsl_without_array(u->type);
      vm_dl_add(b, " %s=", u->name);
      if (glsl_type_is_sampler(type)) {
         vm_dl_add(b, "unit %d", u->storage[0].i);
         continue;
      }
      comps = glsl_get_vector_elements(type) * glsl_get_matrix_columns(type);
      comps = CLAMP(comps, 1, 16);
      switch (glsl_get_base_type(type)) {
      case GLSL_TYPE_FLOAT:
         for (c = 0; c < comps; c++)
            vm_dl_add(b, "%s%g", c ? "," : "", u->storage[c].f);
         break;
      case GLSL_TYPE_INT:
      case GLSL_TYPE_UINT:
      case GLSL_TYPE_BOOL:
         for (c = 0; c < comps; c++)
            vm_dl_add(b, "%s%d", c ? "," : "", u->storage[c].i);
         break;
      default:
         vm_dl_add(b, "?");
         break;
      }
   }
   vm_dl_add(b, "\n");
}

/* After the draw went to the driver: write its draw# (or suspect#) record. */
void
st_vm_dl_draw_end(struct gl_context *ctx, unsigned n, struct pipe_query *query,
                  unsigned mode, unsigned count, unsigned nr_prims, int indexed)
{
   static const char *img_filter[] = { "nearest", "linear" };
   static const char *mip_filter[] = { "nearest", "linear", "none", "?" };
   static const char *wrap[] = { "repeat", "clamp", "clamp_to_edge", "clamp_to_border",
                                 "mirror_repeat", "mirror_clamp", "mirror_clamp_to_edge",
                                 "mirror_clamp_to_border" };
   static const char swz[] = "RGBA01_?";
   const bool suspect = (n & VM_DL_SUSPECT) != 0;
   struct st_context *st = st_context(ctx);
   struct pipe_context *pipe = st->pipe;
   const struct gl_program *prog = ctx->FragmentProgram._Current;
   const struct gl_framebuffer *fb = ctx->DrawBuffer;
   const struct gl_renderbuffer *rb = fb ? fb->_ColorDrawBuffers[0] : NULL;
   struct st_renderbuffer *strb = rb ? st_renderbuffer((struct gl_renderbuffer *) rb) : NULL;
   union pipe_query_result result;
   bool have_passed = false;
   struct vm_dl_buf b;
   struct vm_dl_slot s;
   GLbitfield samplers;
   unsigned slot, pct[3];
   uint32_t pixel;
   char tag[24], fbs[24], scs[48], cms[5], blend[160];

   n &= ~VM_DL_SUSPECT;
   snprintf(tag, sizeof(tag), suspect ? "suspect#%u" : "draw#%u", n);
   b.len = 0;
   b.s[0] = 0;

   /* finish the draw first: how many samples it wrote */
   memset(&result, 0, sizeof(result));
   if (query) {
      pipe->end_query(pipe, query);
      have_passed = pipe->get_query_result(pipe, query, true, &result);
      pipe->destroy_query(pipe, query);
   }
   if (!prog)
      return;

   for (slot = 0, samplers = prog->SamplersUsed; samplers; slot++, samplers >>= 1) {
      const struct gl_texture_object *tex;
      const struct st_texture_object *stObj;
      const struct gl_sampler_object *samp;
      const struct gl_texture_image *img, *lvl1;
      const struct st_texture_image *stImg;
      const struct pipe_sampler_view *view;
      const struct pipe_sampler_state *ps;
      char lvl1s[40], sampname[40], what[96];
      const char *usedtxt, *why;

      if (!(samplers & 1))
         continue;
      vm_dl_slot_info(ctx, prog, slot, &s);
      why = vm_dl_suspect_slot(ctx, &s);
      if (suspect ? !why : !s.share)
         continue;
      tex = suspect ? s.bound : s.share;
      stObj = st_texture_object((struct gl_texture_object *) tex);
      samp = s.sampobj ? s.sampobj : &tex->Sampler;
      img = vm_dl_base_image(tex);
      stImg = img ? st_texture_image_const(img) : NULL;
      lvl1 = tex->Image[0][1];
      view = slot < st->state.num_sampler_views[PIPE_SHADER_FRAGMENT] ?
         st->state.frag_sampler_views[slot] : NULL;
      ps = slot < st->state.num_frag_samplers ? &st->state.frag_samplers[slot] : NULL;

      if (suspect)
         snprintf(what, sizeof(what), "after bind#%u; %s", vm_dl_frame.binds, why);
      else
         snprintf(what, sizeof(what), "after bind#%u of this texture", s.entry.bind_no);
      vm_dl_add(&b, "%s (%s) ctx=%p share=%p api=%s version=%u npot=%d prog=%u slot=%u unit=%u "
                "sampler type=%s | tex=%p name=%u target=%s binds=%u BaseLevel=%d MaxLevel=%d "
                "_BaseComplete=%d _MipmapComplete=%d Immutable=%d\n",
                tag, what, (void *) ctx, (void *) ctx->Shared,
                ctx->API == API_OPENGLES2 ? "GLES2" : ctx->API == API_OPENGLES ? "GLES1" :
                ctx->API == API_OPENGL_CORE ? "GLcore" : "GLcompat", ctx->Version,
                (int) ctx->Extensions.ARB_texture_non_power_of_two, prog->Id, slot, s.unit,
                vm_dl_target_index(s.target), (void *) tex, tex->Name, vm_dl_enum(tex->Target),
                s.entry.binds, tex->BaseLevel, tex->MaxLevel, (int) tex->_BaseComplete,
                (int) tex->_MipmapComplete, (int) tex->Immutable);
      if (!suspect && s.share_target != s.target)
         vm_dl_add(&b, "%s NOTE the sampler on unit %u is of type %s, the share texture is "
                   "bound there as %s: this draw does not sample it (it samples tex=%p name=%u)\n",
                   tag, s.unit, vm_dl_target_index(s.target), vm_dl_target_index(s.share_target),
                   (void *) s.bound, s.bound ? s.bound->Name : 0);

      if (s.sampobj)
         snprintf(sampname, sizeof(sampname), "sampler object %u", s.sampobj->Name);
      else
         snprintf(sampname, sizeof(sampname), "the texture's own");
      if (lvl1)
         snprintf(lvl1s, sizeof(lvl1s), "%ux%u", lvl1->Width, lvl1->Height);
      else
         snprintf(lvl1s, sizeof(lvl1s), "none");
      if (s.used == tex)
         usedtxt = "this texture";
      else if (s.used && s.target >= 0 && s.used == ctx->Shared->FallbackTex[s.target])
         usedtxt = "NOT this texture: Mesa's opaque black FALLBACK texture";
      else if (s.used == s.bound)
         usedtxt = "NOT this texture: the one bound for the sampler's type";
      else
         usedtxt = "NOT this texture";
      vm_dl_add(&b, "%s sampler state (%s): min=%s mag=%s wrapS=%s wrapT=%s | complete=%d "
                "fallback=%d sampled=%p (%s) | level0=%ux%u internalformat=%s texformat=%s "
                "level1=%s",
                tag, sampname, vm_dl_enum(samp->MinFilter), vm_dl_enum(samp->MagFilter),
                vm_dl_enum(samp->WrapS), vm_dl_enum(samp->WrapT),
                (int) vm_dl_complete(ctx, tex, s.sampobj), (int) (s.used != tex),
                (void *) s.used, usedtxt, img ? img->Width : 0, img ? img->Height : 0,
                img ? vm_dl_enum(img->InternalFormat) : "-",
                img ? _mesa_get_format_name(img->TexFormat) : "-", lvl1s);
      if (ps)
         vm_dl_add(&b, " | to the driver: min=%s mip=%s mag=%s wrap=%s,%s lod=%g..%g\n",
                   img_filter[ps->min_img_filter & 1], mip_filter[ps->min_mip_filter & 3],
                   img_filter[ps->mag_img_filter & 1], wrap[ps->wrap_s & 7], wrap[ps->wrap_t & 7],
                   ps->min_lod, ps->max_lod);
      else
         vm_dl_add(&b, " | to the driver: no sampler state for this slot\n");

      vm_dl_add(&b, "%s st: pt=%p", tag, (void *) stObj->pt);
      if (stObj->pt)
         vm_dl_add(&b, " %s %ux%u last_level=%u", vm_dl_format(stObj->pt->format),
                   stObj->pt->width0, stObj->pt->height0, stObj->pt->last_level);
      vm_dl_add(&b, " surface_based=%d surface_format=%s level_override=%d | level0.pt=%p%s",
                (int) stObj->surface_based, vm_dl_format(stObj->surface_format),
                stObj->level_override, stImg ? (void *) stImg->pt : NULL,
                !stImg ? " (no base level image)" :
                stImg->pt == stObj->pt ? " (= pt)" : " (NOT pt)");
      if (view && view->texture) {
         /* u.tex is only valid for a view of a texture; a buffer view is described, not read */
         const bool is_tex = view->texture->target != PIPE_BUFFER;
         const unsigned first = is_tex ? view->u.tex.first_level : 0;
         const unsigned last = is_tex ? view->u.tex.last_level : 0;
         const unsigned vw = u_minify(view->texture->width0, MIN2(first, 30u));
         const unsigned vh = u_minify(view->texture->height0, MIN2(first, 30u));
         const unsigned serial = _vm_dl_upload_serial(view->texture);
         const bool got = is_tex &&
            vm_dl_readback(pipe, view->texture, first, view->u.tex.first_layer, vw, vh, pct,
                           vw / 2, vh / 2, &pixel);
         char ups[64];

         if (serial)
            snprintf(ups, sizeof(ups), "upload#%u (the latest is #%u)", serial, _vm_dl_uploads());
         else
            snprintf(ups, sizeof(ups), "not one of the last 8 uploads");
         vm_dl_add(&b, " | view to the driver: res=%p %s (resource is %s %ux%u last_level=%u) "
                   "levels=%u..%u swizzle=%c%c%c%c | that res is: %s%s",
                   (void *) view->texture, vm_dl_format(view->format),
                   vm_dl_format(view->texture->format), view->texture->width0,
                   view->texture->height0, view->texture->last_level, first, last,
                   swz[view->swizzle_r & 7], swz[view->swizzle_g & 7],
                   swz[view->swizzle_b & 7], swz[view->swizzle_a & 7],
                   suspect ? "" : view->texture == s.entry.res ?
                   "the image of this texture's last bind, " :
                   "NOT the image of this texture's last bind, ", ups);
         if (got)
            vm_dl_add(&b, " | its pixels: left/middle/right third %u/%u/%u%% not black, "
                      "pixel(%u,%u)=%08x\n", pct[0], pct[1], pct[2], vw / 2, vh / 2, pixel);
         else
            vm_dl_add(&b, " | its pixels: not read (format or target)\n");
      } else {
         vm_dl_add(&b, " | view to the driver: NONE for slot %u (%u views) - the driver samples "
                   "transparent black\n", slot,
                   st->state.num_sampler_views[PIPE_SHADER_FRAGMENT]);
      }
   }

   vm_dl_fb_name(fb, fbs, sizeof(fbs));
   vm_dl_scissor(ctx, scs, sizeof(scs));
   vm_dl_colormask(ctx, cms);
   if (ctx->Color.BlendEnabled & 1)
      snprintf(blend, sizeof(blend), "rgb %s,%s alpha %s,%s %s",
               vm_dl_factor(ctx->Color.Blend[0].SrcRGB), vm_dl_factor(ctx->Color.Blend[0].DstRGB),
               vm_dl_factor(ctx->Color.Blend[0].SrcA), vm_dl_factor(ctx->Color.Blend[0].DstA),
               vm_dl_enum(ctx->Color.Blend[0].EquationRGB));
   else
      snprintf(blend, sizeof(blend), "off");
   vm_dl_add(&b, "%s state: target=%s %ux%u samples=%u | viewport=%g,%g %gx%g | scissor=%s "
             "| blend=%s | colormask=%s | depth=%s stencil=%d cull=%d | prim=%s count=%u "
             "prims=%u indexed=%d\n",
             tag, fbs, fb ? fb->Width : 0, fb ? fb->Height : 0,
             strb && strb->texture ? strb->texture->nr_samples : 0,
             ctx->ViewportArray[0].X, ctx->ViewportArray[0].Y, ctx->ViewportArray[0].Width,
             ctx->ViewportArray[0].Height, scs, blend, cms,
             ctx->Depth.Test ? vm_dl_enum(ctx->Depth.Func) : "off", (int) ctx->Stencil.Enabled,
             (int) ctx->Polygon.CullFlag, _mesa_lookup_prim_by_nr(mode), count, nr_prims,
             indexed);

   vm_dl_add(&b, "%s result:", tag);
   if (have_passed)
      vm_dl_add(&b, " samples passed=%llu", (unsigned long long) result.u64);
   else
      vm_dl_add(&b, " samples passed=unknown (no occlusion query)");
   if (strb && strb->surface && strb->surface->texture &&
       vm_dl_readback(pipe, strb->surface->texture, strb->surface->u.tex.level,
                      strb->surface->u.tex.first_layer, strb->surface->width,
                      strb->surface->height, pct, strb->surface->width / 3,
                      strb->surface->height / 2, &pixel))
      vm_dl_add(&b, " | target after the draw: left/middle/right third %u/%u/%u%% not black, "
                "pixel(%u,%u)=%08x\n", pct[0], pct[1], pct[2],
                (unsigned) strb->surface->width / 3, (unsigned) strb->surface->height / 2, pixel);
   else
      vm_dl_add(&b, " | target after the draw: not read\n");
   _vm_dl_puts(b.s);

   b.len = 0;
   b.s[0] = 0;
   vm_dl_program(ctx, &b, tag, n, suspect);
   if (b.len)
      _vm_dl_puts(b.s);
}

/* glGenerateMipmap, a new image buffer, glTexImage on a followed texture */
void
st_vm_dl_tex_event(struct gl_context *ctx, struct gl_texture_object *texObj,
                   const char *what, int level)
{
   static unsigned lines;
   const struct st_texture_object *stObj;
   struct vm_dl_tex e;

   if (!vm_dl_lookup(texObj, &e) || !_vm_dl_tick(&lines, 40, 500))
      return;
   stObj = st_texture_object(texObj);
   _vm_dl_log("texevent#%u (after bind#%u of this texture) %s: ctx=%p tex=%p name=%u level=%d "
              "surface_based=%d pt=%p last_level=%d\n",
              lines, e.bind_no, what, (void *) ctx, (void *) texObj, texObj->Name, level,
              (int) stObj->surface_based, (void *) stObj->pt,
              stObj->pt ? (int) stObj->pt->last_level : -1);
}

void
st_vm_dl_tex_deleted(struct gl_context *ctx, struct gl_texture_object *texObj)
{
   static unsigned lines;
   unsigned i, binds = 0, bind_no = 0;
   bool found = false;

   if (!texObj || !vm_dl_ntex)
      return;
   mtx_lock(&vm_dl_mutex);
   for (i = 0; i < VM_DL_TEX_MAX; i++) {
      if (vm_dl_table[i].tex == texObj) {
         binds = vm_dl_table[i].binds;
         bind_no = vm_dl_table[i].bind_no;
         memset(&vm_dl_table[i], 0, sizeof(vm_dl_table[i]));
         vm_dl_ntex--;
         found = true;
         break;
      }
   }
   mtx_unlock(&vm_dl_mutex);
   if (found && _vm_dl_tick(&lines, 40, 500))
      _vm_dl_log("texevent: texture deleted (#%u): ctx=%p tex=%p name=%u, it had %u image "
                 "bind(s), the last was bind#%u\n",
                 lines, (void *) ctx, (void *) texObj, texObj->Name, binds, bind_no);
}

/* glClear of a colour buffer after a share draw and before the next bind */
void
st_vm_dl_clear(struct gl_context *ctx, unsigned mask)
{
   static unsigned lines;
   char fbs[24], scs[48], cms[5];

   if (!vm_dl_ntex || ctx != vm_dl_frame.draw_ctx || !(mask & BUFFER_BITS_COLOR))
      return;
   vm_dl_frame.clears_after++;
   if (!_vm_dl_tick(&lines, 20, 500))
      return;
   vm_dl_fb_name(ctx->DrawBuffer, fbs, sizeof(fbs));
   vm_dl_scissor(ctx, scs, sizeof(scs));
   vm_dl_colormask(ctx, cms);
   _vm_dl_log("clear#%u after a share draw (after bind#%u): ctx=%p target=%s buffers=0x%x "
              "colour=%g,%g,%g,%g scissor=%s colormask=%s\n",
              lines, vm_dl_frame.binds, (void *) ctx, fbs, mask, ctx->Color.ClearColor.f[0],
              ctx->Color.ClearColor.f[1], ctx->Color.ClearColor.f[2], ctx->Color.ClearColor.f[3],
              scs, cms);
}

/* glBlitFramebuffer: all that read a followed texture, and the first six others */
void
st_vm_dl_blit(struct gl_context *ctx, const struct gl_framebuffer *readFB,
              const struct gl_framebuffer *drawFB,
              int srcX0, int srcY0, int srcX1, int srcY1,
              int dstX0, int dstY0, int dstX1, int dstY1, unsigned mask)
{
   static unsigned share_lines, other_lines;
   const struct gl_renderbuffer *rb;
   const struct gl_texture_object *tex;
   char rfb[24], dfb[24];
   bool share;

   if (!vm_dl_ntex)
      return;
   rb = readFB ? readFB->_ColorReadBuffer : NULL;
   tex = rb && rb->TexImage ? rb->TexImage->TexObject : NULL;
   share = vm_dl_lookup(tex, NULL);
   if (share ? !_vm_dl_tick(&share_lines, 30, 500) : !_vm_dl_tick(&other_lines, 6, 0))
      return;
   vm_dl_fb_name(readFB, rfb, sizeof(rfb));
   vm_dl_fb_name(drawFB, dfb, sizeof(dfb));
   _vm_dl_log("blit#%u (after bind#%u) ctx=%p from %s %d,%d-%d,%d to %s %d,%d-%d,%d mask=0x%x; "
              "the source's colour attachment is %s (tex=%p)\n",
              share ? share_lines : other_lines, vm_dl_frame.binds, (void *) ctx, rfb, srcX0,
              srcY0, srcX1, srcY1, dfb, dstX0, dstY0, dstX1, dstY1, mask,
              share ? "a SHARE texture" : tex ? "another texture" : "not a texture",
              (void *) tex);
}

/* a followed texture becomes the attachment of a framebuffer object */
void
st_vm_dl_render_texture(struct gl_context *ctx, const struct gl_framebuffer *fb,
                        const struct gl_renderbuffer_attachment *att)
{
   static unsigned lines;
   char fbs[24];

   if (!att || !vm_dl_lookup(att->Texture, NULL) || !_vm_dl_tick(&lines, 20, 500))
      return;
   vm_dl_fb_name(fb, fbs, sizeof(fbs));
   _vm_dl_log("rtt#%u (after bind#%u) ctx=%p: share tex=%p name=%u level %u is an attachment of "
              "%s\n", lines, vm_dl_frame.binds, (void *) ctx, (void *) att->Texture,
              att->Texture->Name, att->TextureLevel, fbs);
}
/* --------------------------------------------------------------------------------------------- */
'''

patch("src/mesa/state_tracker/st_cb_eglimage.h", [
    before("extern void\nst_init_eglimage_functions(struct dd_function_table *functions);\n",
           ST_H.lstrip("\n")),
])

# The block goes in front of the share-surface patch's own logger; the bind is recorded where that
# patch logs "target texture: bound" (before st_bind_egl_image, so the state before it is seen).
patch("src/mesa/state_tracker/st_cb_eglimage.c", [
    before("\n#include <stdio.h>\n#include <unistd.h>\n#include <sys/stat.h>\nstatic void\n"
           "vm_st_log(const char *what,", ST_C),
    after("   vm_st_log(\"bound\", target, &stimg, native_supported);\n",
          "   vm_dl_bind(ctx, texObj, target, &stimg);\n"),
    before("   st_bind_egl_image(ctx, texObj, texImage, &stimg, true, native_supported);\n",
           "   vm_dl_bind(ctx, texObj, target, &stimg);\n"),
])

INC = "#include \"st_cb_eglimage.h\"   /* VM draw diagnostics (patch_zz_draw_log.py) */\n"

patch("src/mesa/state_tracker/st_draw.c", [
    after("#include \"st_draw.h\"\n", INC),
    before("   /* do actual drawing */\n   for (i = 0; i < nr_prims; i++) {\n"
           "      info.count = prims[i].count;\n",
           "   /* VM draw diagnostics (patch_zz_draw_log.py) */\n"
           "   struct pipe_query *vm_dl_query = NULL;\n"
           "   const unsigned vm_dl_n = st_vm_dl_draw_begin(ctx, &vm_dl_query);\n\n"),
    ("      cso_draw_vbo(st->cso_context, &info);\n   }\n}\n\nstatic void\nst_indirect_draw_vbo(",
     "      cso_draw_vbo(st->cso_context, &info);\n   }\n\n"
     "   if (vm_dl_n)\n"
     "      st_vm_dl_draw_end(ctx, vm_dl_n, vm_dl_query, nr_prims ? prims[0].mode : 0,\n"
     "                        nr_prims ? prims[0].count : 0, nr_prims, ib != NULL);\n"
     "}\n\nstatic void\nst_indirect_draw_vbo("),
])

patch("src/mesa/state_tracker/st_cb_texture.c", [
    after("#include \"state_tracker/st_cb_texture.h\"\n",
          "#include \"state_tracker/st_cb_eglimage.h\"   /* VM draw diagnostics (patch_zz_draw_log.py) */\n"),
    before("   pipe_resource_reference(&stObj->pt, NULL);\n"
           "   st_delete_texture_sampler_views(st, stObj);\n"
           "   simple_mtx_destroy(&stObj->validate_mutex);\n",
           "   st_vm_dl_tex_deleted(ctx, texObj);\n"),
    after("   DBG(\"%s\\n\", __func__);\n\n   assert(!stImage->pt); /* xxx this might be wrong */\n",
          "   if (texImage->Level <= 1)\n"
          "      st_vm_dl_tex_event(ctx, texImage->TexObject,\n"
          "                         \"image buffer allocated (glTexImage, or a mipmap level)\",\n"
          "                         texImage->Level);\n"),
    after("   /* switch to \"normal\" */\n   if (stObj->surface_based) {\n"
          "      const GLenum target = texObj->Target;\n"
          "      const GLuint level = texImage->Level;\n      mesa_format texFormat;\n\n",
          "      st_vm_dl_tex_event(ctx, texObj,\n"
          "                         \"glTexImage on the image's texture, it stops being surface_based\",\n"
          "                         level);\n"),
])

patch("src/mesa/state_tracker/st_gen_mipmap.c", [
    after("#include \"st_gen_mipmap.h\"\n", INC),
    before("   if (!pt)\n      return;\n\n   if (texObj->Immutable)\n      baseLevel += texObj->MinLevel;\n",
           "   st_vm_dl_tex_event(ctx, texObj, \"glGenerateMipmap\", texObj->BaseLevel);\n\n"),
])

patch("src/mesa/state_tracker/st_cb_clear.c", [
    after("#include \"st_cb_clear.h\"\n", INC),
    after("   /* This makes sure the pipe has the latest scissor, etc values */\n"
          "   st_validate_state(st, ST_PIPELINE_CLEAR);\n",
          "   st_vm_dl_clear(ctx, mask);\n"),
])

patch("src/mesa/state_tracker/st_cb_blit.c", [
    after("#include \"st_cb_blit.h\"\n", INC),
    before("   st_manager_validate_framebuffers(st);\n\n"
           "   /* Make sure bitmap rendering has landed in the framebuffers */\n",
           "   st_vm_dl_blit(ctx, readFB, drawFB, srcX0, srcY0, srcX1, srcY1,\n"
           "                 dstX0, dstY0, dstX1, dstY1, mask);\n"),
])

patch("src/mesa/state_tracker/st_cb_fbo.c", [
    after("#include \"st_cb_fbo.h\"\n", INC),
    after("   pt = get_teximage_resource(att->Texture,\n"
          "                              att->CubeMapFace,\n"
          "                              att->TextureLevel);\n   assert(pt);\n",
          "   st_vm_dl_render_texture(ctx, fb, att);\n"),
])

# All anchors were found: write.  (A tree without patch_share_surface_sw.py, or one that already has
# this patch, stopped above with nothing changed.)
for path, p, s in planned:
    open(p, "w", encoding="utf-8").write(s)
    print("patched", path)
