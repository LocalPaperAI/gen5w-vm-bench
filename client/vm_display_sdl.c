// Hardware-accelerated SDL3 (Metal) VNC viewer + high-contrast hardware key bar
// for the remote Hyundai IONIQ Gen5W QEMU VM test bench.
//
// Connects directly to QEMU's built-in VNC server (RFB 3.8, Zlib + CopyRect + Raw)
// for 30+ FPS incremental updates and instant real-time touch/drag events, and sends
// faceplate hardware keys / ignition / reset to tools/panel.py asynchronously.

#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>
#include <zlib.h>

#include <SDL3/SDL.h>

#define BAR_HEIGHT 64
#define MAX_ACTIONS 32

typedef struct {
    const char *label;
    const char *path;
    const char *body;
    SDL_Color bg;
    SDL_Color bg_hover;
    SDL_Color border;
    int extra_gap_before;
    SDL_FRect rect;
} BarButton;

static BarButton g_buttons[] = {
    {"HOME",    "/api/key", "{\"name\":\"home\"}",          {44, 58, 88, 255},  {68, 90, 134, 255},  {118, 146, 200, 255}, 0,  {0}},
    {"MAP",     "/api/key", "{\"name\":\"map\"}",           {44, 58, 88, 255},  {68, 90, 134, 255},  {118, 146, 200, 255}, 0,  {0}},
    {"NAV",     "/api/key", "{\"name\":\"nav\"}",           {44, 58, 88, 255},  {68, 90, 134, 255},  {118, 146, 200, 255}, 0,  {0}},
    {"RADIO",   "/api/key", "{\"name\":\"radio\"}",         {44, 58, 88, 255},  {68, 90, 134, 255},  {118, 146, 200, 255}, 0,  {0}},
    {"MEDIA",   "/api/key", "{\"name\":\"media\"}",         {44, 58, 88, 255},  {68, 90, 134, 255},  {118, 146, 200, 255}, 0,  {0}},
    {"SETUP",   "/api/key", "{\"name\":\"setup\"}",         {44, 58, 88, 255},  {68, 90, 134, 255},  {118, 146, 200, 255}, 0,  {0}},
    {"<<",      "/api/key", "{\"name\":\"seek_prev\"}",     {44, 58, 88, 255},  {68, 90, 134, 255},  {118, 146, 200, 255}, 0,  {0}},
    {">>",      "/api/key", "{\"name\":\"seek_next\"}",     {44, 58, 88, 255},  {68, 90, 134, 255},  {118, 146, 200, 255}, 0,  {0}},
    {"IGN ON",  "/api/mcu", "{\"action\":\"ignition_on\"}", {24, 114, 68, 255}, {36, 146, 90, 255},  {82, 214, 142, 255},  16, {0}},
    {"IGN OFF", "/api/mcu", "{\"action\":\"ignition_off\"}",{136, 78, 18, 255}, {168, 98, 26, 255},  {235, 160, 68, 255},  0,  {0}},
    {"RESET",   "/api/mcu", "{\"action\":\"reset\"}",       {156, 34, 46, 255}, {192, 46, 62, 255},  {244, 102, 116, 255}, 0,  {0}},
    {"SHOT",    "__SHOT__", "",                             {20, 96, 124, 255}, {32, 128, 164, 255}, {84, 206, 245, 255},  16, {0}},
};
static const int NUM_BUTTONS = (int)(sizeof(g_buttons) / sizeof(g_buttons[0]));

typedef struct {
    char path[64];
    char body[128];
    char label[32];
} ActionItem;

typedef struct {
    // Config
    char vnc_host[64];
    int vnc_port;
    char panel_host[64];
    int panel_port;

    // Lifecycle
    volatile bool quit;
    uint32_t wake_event;

    // Framebuffer shared between VNC thread and UI thread
    pthread_mutex_t fb_mu;
    uint32_t *fb_pixels;
    int fb_w;
    int fb_h;
    bool fb_dirty;
    bool fb_resized;
    bool vnc_connected;
    uint64_t frame_count;
    char status_msg[128];

    // VNC socket write lock for live PointerEvent
    pthread_mutex_t send_mu;
    int vnc_fd;

    // Action queue for panel.py hardware keys / MCU
    pthread_mutex_t act_mu;
    pthread_cond_t act_cv;
    ActionItem act_q[MAX_ACTIONS];
    int act_head;
    int act_tail;
    int act_count;
    char last_action[96];
    double last_action_until;
    double flash_until;
} AppState;

static double now_sec(void);
static void push_wake(AppState *st);

// ---- Minimal zero-dep PNG writer using zlib (for instant local screenshots) ----
static void png_put_be32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);
    p[3] = (uint8_t)(v & 0xff);
}

static bool png_write_chunk(FILE *fp, const char type[4], const uint8_t *data, uint32_t len) {
    uint8_t hdr[8], crc_be[4];
    png_put_be32(hdr, len);
    memcpy(hdr + 4, type, 4);
    uLong c = crc32(0L, Z_NULL, 0);
    c = crc32(c, (const Bytef *)type, 4);
    if (len > 0) c = crc32(c, data, len);
    png_put_be32(crc_be, (uint32_t)c);
    if (fwrite(hdr, 1, 8, fp) != 8) return false;
    if (len > 0 && fwrite(data, 1, len, fp) != len) return false;
    return fwrite(crc_be, 1, 4, fp) == 4;
}

static bool save_xrgb_png(const char *path, const uint32_t *pixels, int w, int h) {
    size_t stride = 1 + (size_t)w * 3;
    size_t raw_len = stride * (size_t)h;
    uint8_t *raw = (uint8_t *)malloc(raw_len);
    if (!raw) return false;
    for (int y = 0; y < h; y++) {
        uint8_t *dst = raw + (size_t)y * stride;
        dst[0] = 0; // PNG filter type 0 (None)
        const uint32_t *src = pixels + (size_t)y * (size_t)w;
        uint8_t *out = dst + 1;
        for (int x = 0; x < w; x++) {
            uint32_t px = src[x];
            out[0] = (uint8_t)((px >> 16) & 0xff);
            out[1] = (uint8_t)((px >> 8) & 0xff);
            out[2] = (uint8_t)(px & 0xff);
            out += 3;
        }
    }
    uLongf zlen = compressBound((uLong)raw_len);
    uint8_t *zbuf = (uint8_t *)malloc(zlen);
    if (!zbuf) { free(raw); return false; }
    int zr = compress2(zbuf, &zlen, raw, (uLong)raw_len, 3);
    free(raw);
    if (zr != Z_OK) { free(zbuf); return false; }

    FILE *fp = fopen(path, "wb");
    if (!fp) { free(zbuf); return false; }
    static const uint8_t sig[8] = {0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a};
    uint8_t ihdr[13];
    png_put_be32(ihdr + 0, (uint32_t)w);
    png_put_be32(ihdr + 4, (uint32_t)h);
    ihdr[8] = 8; ihdr[9] = 2; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;

    bool ok = (fwrite(sig, 1, 8, fp) == 8) &&
              png_write_chunk(fp, "IHDR", ihdr, 13) &&
              png_write_chunk(fp, "IDAT", zbuf, (uint32_t)zlen) &&
              png_write_chunk(fp, "IEND", NULL, 0);
    fclose(fp);
    free(zbuf);
    return ok;
}

typedef struct {
    AppState *st;
    uint32_t *pixels;
    int w;
    int h;
} ShotJob;

static void *shot_worker_fn(void *arg) {
    ShotJob *job = (ShotJob *)arg;
    const char *dir = getenv("VM_SHOT_DIR");
    const char *home = getenv("HOME");
    char out_dir[512];
    if (dir && dir[0]) {
        snprintf(out_dir, sizeof(out_dir), "%s", dir);
    } else if (home && home[0]) {
        snprintf(out_dir, sizeof(out_dir), "%s/Desktop", home);
    } else {
        snprintf(out_dir, sizeof(out_dir), "/tmp");
    }
    time_t now_t = time(NULL);
    struct tm tm_now;
    localtime_r(&now_t, &tm_now);
    char fname[64];
    strftime(fname, sizeof(fname), "gen5w_%Y%m%d_%H%M%S.png", &tm_now);
    char full_path[600];
    snprintf(full_path, sizeof(full_path), "%s/%s", out_dir, fname);

    bool ok = save_xrgb_png(full_path, job->pixels, job->w, job->h);
    free(job->pixels);

    if (ok) {
        fprintf(stderr, "screenshot saved: %s\n", full_path);
        // Also copy PNG directly to macOS clipboard so Cmd+V works immediately
        char cmd[1024];
        snprintf(cmd, sizeof(cmd),
                 "osascript -e 'set the clipboard to (read (POSIX file \"%s\") as «class PNGf»)' >/dev/null 2>&1",
                 full_path);
        int crc = system(cmd);
        pthread_mutex_lock(&job->st->act_mu);
        snprintf(job->st->last_action, sizeof(job->st->last_action),
                 crc == 0 ? "SAVED %s + CLIP" : "SAVED %s", fname);
        job->st->last_action_until = now_sec() + 3.5;
        pthread_mutex_unlock(&job->st->act_mu);
    } else {
        pthread_mutex_lock(&job->st->act_mu);
        snprintf(job->st->last_action, sizeof(job->st->last_action), "SHOT FAILED");
        job->st->last_action_until = now_sec() + 3.0;
        pthread_mutex_unlock(&job->st->act_mu);
    }
    push_wake(job->st);
    free(job);
    return NULL;
}

static void trigger_screenshot(AppState *st) {
    pthread_mutex_lock(&st->fb_mu);
    if (!st->fb_pixels || st->fb_w <= 0 || st->fb_h <= 0) {
        pthread_mutex_unlock(&st->fb_mu);
        pthread_mutex_lock(&st->act_mu);
        snprintf(st->last_action, sizeof(st->last_action), "NO FRAME YET");
        st->last_action_until = now_sec() + 2.0;
        pthread_mutex_unlock(&st->act_mu);
        push_wake(st);
        return;
    }
    size_t nbytes = (size_t)st->fb_w * (size_t)st->fb_h * sizeof(uint32_t);
    uint32_t *copy = (uint32_t *)malloc(nbytes);
    int w = st->fb_w, h = st->fb_h;
    if (copy) memcpy(copy, st->fb_pixels, nbytes);
    pthread_mutex_unlock(&st->fb_mu);
    if (!copy) return;

    st->flash_until = now_sec() + 0.14;
    ShotJob *job = (ShotJob *)malloc(sizeof(ShotJob));
    job->st = st; job->pixels = copy; job->w = w; job->h = h;
    pthread_t th;
    if (pthread_create(&th, NULL, shot_worker_fn, job) == 0) {
        pthread_detach(th);
    } else {
        free(copy);
        free(job);
    }
}

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static void push_wake(AppState *st) {
    if (st->wake_event != 0) {
        SDL_Event ev;
        SDL_zero(ev);
        ev.type = st->wake_event;
        SDL_PushEvent(&ev);
    }
}

static bool recv_exact(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < len) {
        ssize_t n = recv(fd, p + got, len - got, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        got += (size_t)n;
    }
    return true;
}

static bool send_exact(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = send(fd, p + sent, len - sent, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        sent += (size_t)n;
    }
    return true;
}

static uint16_t be16(const uint8_t *p) { return (uint16_t)((p[0] << 8) | p[1]); }
static uint32_t be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static int tcp_connect(const char *host, int port, int timeout_sec) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;

    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    int rcv = 4 * 1024 * 1024;
    setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &rcv, sizeof(rcv));
    struct timeval tv = {.tv_sec = timeout_sec, .tv_usec = 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    if (inet_pton(AF_INET, host, &addr.sin_addr) != 1) {
        close(fd);
        return -1;
    }
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

static bool vnc_send_fbur(AppState *st, int fd, uint8_t inc, uint16_t w, uint16_t h) {
    uint8_t msg[10] = {
        3, inc,
        0, 0, 0, 0,
        (uint8_t)(w >> 8), (uint8_t)(w & 0xff),
        (uint8_t)(h >> 8), (uint8_t)(h & 0xff)
    };
    pthread_mutex_lock(&st->send_mu);
    bool ok = send_exact(fd, msg, sizeof(msg));
    pthread_mutex_unlock(&st->send_mu);
    return ok;
}

static void vnc_send_pointer(AppState *st, uint8_t mask, int x, int y) {
    pthread_mutex_lock(&st->send_mu);
    int fd = st->vnc_fd;
    if (fd >= 0) {
        if (x < 0) x = 0;
        if (y < 0) y = 0;
        if (x > 65535) x = 65535;
        if (y > 65535) y = 65535;
        uint8_t msg[6] = {
            5, mask,
            (uint8_t)(x >> 8), (uint8_t)(x & 0xff),
            (uint8_t)(y >> 8), (uint8_t)(y & 0xff)
        };
        (void)send_exact(fd, msg, sizeof(msg));
    }
    pthread_mutex_unlock(&st->send_mu);
}

static void set_status(AppState *st, const char *msg) {
    pthread_mutex_lock(&st->fb_mu);
    snprintf(st->status_msg, sizeof(st->status_msg), "%s", msg);
    pthread_mutex_unlock(&st->fb_mu);
    push_wake(st);
}

static void *vnc_thread_fn(void *arg) {
    AppState *st = (AppState *)arg;
    uint8_t *z_in = NULL;
    size_t z_in_cap = 0;
    uint8_t *rect_buf = NULL;
    size_t rect_cap = 0;

    while (!st->quit) {
        set_status(st, "Connecting to QEMU VNC...");
        int fd = tcp_connect(st->vnc_host, st->vnc_port, 5);
        if (fd < 0) {
            usleep(400000);
            continue;
        }
        // Clear read timeout once connected so idle screen doesn't disconnect
        struct timeval no_tv = {.tv_sec = 0, .tv_usec = 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &no_tv, sizeof(no_tv));

        // 1. RFB ProtocolVersion handshake
        char ver[13] = {0};
        if (!recv_exact(fd, ver, 12) || strncmp(ver, "RFB ", 4) != 0) {
            close(fd);
            usleep(400000);
            continue;
        }
        if (!send_exact(fd, "RFB 003.008\n", 12)) {
            close(fd);
            continue;
        }

        // 2. Security handshake (expect None = 1)
        uint8_t nsec = 0;
        if (!recv_exact(fd, &nsec, 1) || nsec == 0) {
            close(fd);
            usleep(400000);
            continue;
        }
        uint8_t stypes[256];
        if (!recv_exact(fd, stypes, nsec)) {
            close(fd);
            continue;
        }
        bool has_none = false;
        for (int i = 0; i < nsec; i++) {
            if (stypes[i] == 1) has_none = true;
        }
        uint8_t chosen = 1;
        uint8_t sec_res[4];
        if (!has_none || !send_exact(fd, &chosen, 1) || !recv_exact(fd, sec_res, 4) || be32(sec_res) != 0) {
            close(fd);
            set_status(st, "VNC auth failed");
            usleep(500000);
            continue;
        }

        // 3. ClientInit (shared = 1) + ServerInit
        uint8_t shared = 1;
        uint8_t sinit[24];
        if (!send_exact(fd, &shared, 1) || !recv_exact(fd, sinit, 24)) {
            close(fd);
            continue;
        }
        uint16_t w = be16(sinit + 0);
        uint16_t h = be16(sinit + 2);
        uint32_t name_len = be32(sinit + 20);
        if (name_len > 0) {
            uint8_t skip[256];
            uint32_t rem = name_len;
            while (rem > 0) {
                size_t chunk = rem > sizeof(skip) ? sizeof(skip) : rem;
                if (!recv_exact(fd, skip, chunk)) break;
                rem -= (uint32_t)chunk;
            }
        }
        if (w == 0 || h == 0) {
            close(fd);
            continue;
        }

        // 4. SetPixelFormat: 32bpp little-endian XRGB8888 (B=0, G=8, R=16)
        uint8_t pf[20] = {
            0, 0, 0, 0,
            32, 24, 0, 1,
            0, 255, 0, 255, 0, 255,
            16, 8, 0,
            0, 0, 0
        };
        // 5. SetEncodings: CopyRect(1), Zlib(6), Raw(0), DesktopSize(-223)
        int32_t encs[4] = {1, 6, 0, -223};
        uint8_t setenc[4 + 16];
        setenc[0] = 2; setenc[1] = 0; setenc[2] = 0; setenc[3] = 4;
        for (int i = 0; i < 4; i++) {
            uint32_t v = htonl((uint32_t)encs[i]);
            memcpy(setenc + 4 + i * 4, &v, 4);
        }
        if (!send_exact(fd, pf, sizeof(pf)) || !send_exact(fd, setenc, sizeof(setenc))) {
            close(fd);
            continue;
        }

        // Allocate framebuffer
        pthread_mutex_lock(&st->fb_mu);
        if (st->fb_w != w || st->fb_h != h || st->fb_pixels == NULL) {
            free(st->fb_pixels);
            st->fb_pixels = (uint32_t *)calloc((size_t)w * (size_t)h, sizeof(uint32_t));
            st->fb_w = w;
            st->fb_h = h;
            st->fb_resized = true;
        }
        st->vnc_connected = true;
        snprintf(st->status_msg, sizeof(st->status_msg), "VNC %dx%d", w, h);
        pthread_mutex_unlock(&st->fb_mu);

        pthread_mutex_lock(&st->send_mu);
        st->vnc_fd = fd;
        pthread_mutex_unlock(&st->send_mu);
        push_wake(st);

        z_stream zs;
        memset(&zs, 0, sizeof(zs));
        if (inflateInit(&zs) != Z_OK) {
            close(fd);
            continue;
        }

        // Initial full-frame request
        bool ok = vnc_send_fbur(st, fd, 0, w, h);

        while (ok && !st->quit) {
            uint8_t msg_type = 0;
            if (!recv_exact(fd, &msg_type, 1)) { ok = false; break; }

            if (msg_type == 0) { // FramebufferUpdate
                uint8_t hdr[3];
                if (!recv_exact(fd, hdr, 3)) { ok = false; break; }
                uint16_t nrects = be16(hdr + 1);
                bool need_full = false;
                bool drew_any = false;

                for (uint16_t r = 0; r < nrects && ok; r++) {
                    uint8_t rh[12];
                    if (!recv_exact(fd, rh, 12)) { ok = false; break; }
                    uint16_t rx = be16(rh + 0);
                    uint16_t ry = be16(rh + 2);
                    uint16_t rw = be16(rh + 4);
                    uint16_t rh_h = be16(rh + 6);
                    int32_t enc = (int32_t)be32(rh + 8);

                    if (enc == -223) { // DesktopSize pseudo-encoding
                        if (rw > 0 && rh_h > 0) {
                            w = rw;
                            h = rh_h;
                            pthread_mutex_lock(&st->fb_mu);
                            free(st->fb_pixels);
                            st->fb_pixels = (uint32_t *)calloc((size_t)w * (size_t)h, sizeof(uint32_t));
                            st->fb_w = w;
                            st->fb_h = h;
                            st->fb_resized = true;
                            snprintf(st->status_msg, sizeof(st->status_msg), "VNC %dx%d", w, h);
                            pthread_mutex_unlock(&st->fb_mu);
                            need_full = true;
                        }
                    } else if (enc == 0) { // Raw
                        size_t need = (size_t)rw * (size_t)rh_h * 4;
                        if (need > rect_cap) {
                            rect_cap = need;
                            rect_buf = (uint8_t *)realloc(rect_buf, rect_cap);
                        }
                        if (!recv_exact(fd, rect_buf, need)) { ok = false; break; }
                        pthread_mutex_lock(&st->fb_mu);
                        if (st->fb_pixels && rx + rw <= st->fb_w && ry + rh_h <= st->fb_h) {
                            for (uint16_t row = 0; row < rh_h; row++) {
                                memcpy(st->fb_pixels + (size_t)(ry + row) * (size_t)st->fb_w + rx,
                                       rect_buf + (size_t)row * (size_t)rw * 4,
                                       (size_t)rw * 4);
                            }
                            drew_any = true;
                        }
                        pthread_mutex_unlock(&st->fb_mu);
                    } else if (enc == 1) { // CopyRect
                        uint8_t src[4];
                        if (!recv_exact(fd, src, 4)) { ok = false; break; }
                        uint16_t sx = be16(src + 0);
                        uint16_t sy = be16(src + 2);
                        pthread_mutex_lock(&st->fb_mu);
                        if (st->fb_pixels && rx + rw <= st->fb_w && ry + rh_h <= st->fb_h &&
                            sx + rw <= st->fb_w && sy + rh_h <= st->fb_h) {
                            if (ry > sy) {
                                for (int row = rh_h - 1; row >= 0; row--) {
                                    memmove(st->fb_pixels + (size_t)(ry + row) * (size_t)st->fb_w + rx,
                                            st->fb_pixels + (size_t)(sy + row) * (size_t)st->fb_w + sx,
                                            (size_t)rw * 4);
                                }
                            } else {
                                for (int row = 0; row < rh_h; row++) {
                                    memmove(st->fb_pixels + (size_t)(ry + row) * (size_t)st->fb_w + rx,
                                            st->fb_pixels + (size_t)(sy + row) * (size_t)st->fb_w + sx,
                                            (size_t)rw * 4);
                                }
                            }
                            drew_any = true;
                        }
                        pthread_mutex_unlock(&st->fb_mu);
                    } else if (enc == 6) { // Zlib
                        uint8_t zlh[4];
                        if (!recv_exact(fd, zlh, 4)) { ok = false; break; }
                        uint32_t zlen = be32(zlh);
                        if (zlen > z_in_cap) {
                            z_in_cap = zlen;
                            z_in = (uint8_t *)realloc(z_in, z_in_cap);
                        }
                        if (!recv_exact(fd, z_in, zlen)) { ok = false; break; }
                        size_t need = (size_t)rw * (size_t)rh_h * 4;
                        if (need > rect_cap) {
                            rect_cap = need;
                            rect_buf = (uint8_t *)realloc(rect_buf, rect_cap);
                        }
                        zs.next_in = z_in;
                        zs.avail_in = zlen;
                        zs.next_out = rect_buf;
                        zs.avail_out = (uInt)need;
                        int zret = inflate(&zs, Z_SYNC_FLUSH);
                        if (zret != Z_OK && zret != Z_STREAM_END) {
                            ok = false;
                            break;
                        }
                        pthread_mutex_lock(&st->fb_mu);
                        if (st->fb_pixels && rx + rw <= st->fb_w && ry + rh_h <= st->fb_h) {
                            for (uint16_t row = 0; row < rh_h; row++) {
                                memcpy(st->fb_pixels + (size_t)(ry + row) * (size_t)st->fb_w + rx,
                                       rect_buf + (size_t)row * (size_t)rw * 4,
                                       (size_t)rw * 4);
                            }
                            drew_any = true;
                        }
                        pthread_mutex_unlock(&st->fb_mu);
                    } else {
                        ok = false;
                        break;
                    }
                }

                if (ok) {
                    if (drew_any) {
                        pthread_mutex_lock(&st->fb_mu);
                        st->fb_dirty = true;
                        st->frame_count++;
                        pthread_mutex_unlock(&st->fb_mu);
                        push_wake(st);
                    }
                    // Immediately pipeline next incremental request for max FPS
                    ok = vnc_send_fbur(st, fd, need_full ? 0 : 1, w, h);
                }
            } else if (msg_type == 1) { // SetColourMapEntries
                uint8_t hdr[5];
                if (!recv_exact(fd, hdr, 5)) { ok = false; break; }
                uint16_t n = be16(hdr + 3);
                uint8_t skip[6];
                for (uint16_t i = 0; i < n; i++) {
                    if (!recv_exact(fd, skip, 6)) { ok = false; break; }
                }
            } else if (msg_type == 2) { // Bell
                // nothing to read
            } else if (msg_type == 3) { // ServerCutText
                uint8_t hdr[7];
                if (!recv_exact(fd, hdr, 7)) { ok = false; break; }
                uint32_t len = be32(hdr + 3);
                uint8_t skip[256];
                while (len > 0) {
                    size_t chunk = len > sizeof(skip) ? sizeof(skip) : len;
                    if (!recv_exact(fd, skip, chunk)) { ok = false; break; }
                    len -= (uint32_t)chunk;
                }
            } else {
                ok = false;
                break;
            }
        }

        inflateEnd(&zs);
        pthread_mutex_lock(&st->send_mu);
        st->vnc_fd = -1;
        pthread_mutex_unlock(&st->send_mu);
        close(fd);

        pthread_mutex_lock(&st->fb_mu);
        st->vnc_connected = false;
        snprintf(st->status_msg, sizeof(st->status_msg), "Reconnecting VNC...");
        pthread_mutex_unlock(&st->fb_mu);
        push_wake(st);
        if (!st->quit) usleep(400000);
    }

    free(z_in);
    free(rect_buf);
    return NULL;
}

// ---- Lightweight HTTP client for panel.py hardware keys / MCU actions ----
static bool panel_fetch_token(const char *host, int port, char *token_out, size_t cap) {
    int fd = tcp_connect(host, port, 4);
    if (fd < 0) return false;
    char req[256];
    int n = snprintf(req, sizeof(req),
                     "GET / HTTP/1.1\r\nHost: %s:%d\r\nConnection: close\r\n\r\n", host, port);
    if (!send_exact(fd, req, (size_t)n)) { close(fd); return false; }

    size_t buf_cap = 131072, got = 0;
    char *buf = (char *)malloc(buf_cap);
    if (!buf) { close(fd); return false; }
    while (got + 1 < buf_cap) {
        ssize_t r = recv(fd, buf + got, buf_cap - 1 - got, 0);
        if (r <= 0) break;
        got += (size_t)r;
    }
    buf[got] = '\0';
    close(fd);

    bool ok = false;
    const char *p = strstr(buf, "\"token\"");
    if (p) {
        p = strchr(p + 7, ':');
        if (p) p = strchr(p, '"');
        if (p) {
            p++;
            const char *q = strchr(p, '"');
            if (q && (size_t)(q - p) < cap) {
                memcpy(token_out, p, (size_t)(q - p));
                token_out[q - p] = '\0';
                ok = true;
            }
        }
    }
    free(buf);
    return ok;
}

static int panel_post(const char *host, int port, const char *token, const char *path, const char *body) {
    int fd = tcp_connect(host, port, 10);
    if (fd < 0) return -1;
    char req[1024];
    size_t blen = strlen(body);
    int n = snprintf(req, sizeof(req),
                     "POST %s HTTP/1.1\r\n"
                     "Host: %s:%d\r\n"
                     "Content-Type: application/json\r\n"
                     "X-Panel-Token: %s\r\n"
                     "Content-Length: %zu\r\n"
                     "Connection: close\r\n\r\n%s",
                     path, host, port, token, blen, body);
    if (!send_exact(fd, req, (size_t)n)) { close(fd); return -1; }
    char resp[512] = {0};
    ssize_t r = recv(fd, resp, sizeof(resp) - 1, 0);
    close(fd);
    if (r <= 0) return -1;
    int code = 0;
    sscanf(resp, "HTTP/%*s %d", &code);
    return code;
}

static void enqueue_action(AppState *st, const char *path, const char *body, const char *label) {
    pthread_mutex_lock(&st->act_mu);
    if (st->act_count < MAX_ACTIONS) {
        ActionItem *it = &st->act_q[st->act_tail];
        snprintf(it->path, sizeof(it->path), "%s", path);
        snprintf(it->body, sizeof(it->body), "%s", body);
        snprintf(it->label, sizeof(it->label), "%s", label);
        st->act_tail = (st->act_tail + 1) % MAX_ACTIONS;
        st->act_count++;
        pthread_cond_signal(&st->act_cv);
    }
    snprintf(st->last_action, sizeof(st->last_action), "%s...", label);
    st->last_action_until = now_sec() + 2.5;
    pthread_mutex_unlock(&st->act_mu);
    push_wake(st);
}

static void *action_thread_fn(void *arg) {
    AppState *st = (AppState *)arg;
    char token[128] = {0};

    while (!st->quit) {
        pthread_mutex_lock(&st->act_mu);
        while (st->act_count == 0 && !st->quit) {
            pthread_cond_wait(&st->act_cv, &st->act_mu);
        }
        if (st->quit) {
            pthread_mutex_unlock(&st->act_mu);
            break;
        }
        ActionItem it = st->act_q[st->act_head];
        st->act_head = (st->act_head + 1) % MAX_ACTIONS;
        st->act_count--;
        pthread_mutex_unlock(&st->act_mu);

        if (token[0] == '\0') {
            panel_fetch_token(st->panel_host, st->panel_port, token, sizeof(token));
        }
        int code = panel_post(st->panel_host, st->panel_port, token, it.path, it.body);
        if (code == 403) {
            token[0] = '\0';
            if (panel_fetch_token(st->panel_host, st->panel_port, token, sizeof(token))) {
                code = panel_post(st->panel_host, st->panel_port, token, it.path, it.body);
            }
        }
        pthread_mutex_lock(&st->act_mu);
        if (code == 200) {
            snprintf(st->last_action, sizeof(st->last_action), "%s OK", it.label);
        } else {
            snprintf(st->last_action, sizeof(st->last_action), "%s ERR(%d)", it.label, code);
        }
        st->last_action_until = now_sec() + 2.0;
        pthread_mutex_unlock(&st->act_mu);
        push_wake(st);
    }
    return NULL;
}

// ---- UI layout and crisp Retina rendering helpers ----
static void layout_buttons(float win_w, float win_h) {
    float y = win_h - BAR_HEIGHT + 10.0f;
    float h = (float)(BAR_HEIGHT - 20);
    float x = 14.0f;
    float gap = 8.0f;
    // Scale button width gracefully if window is narrow
    float total_chars = 0.0f;
    for (int i = 0; i < NUM_BUTTONS; i++) total_chars += (float)strlen(g_buttons[i].label);
    float char_px = 13.0f;
    float pad_x = 22.0f;
    float est_w = total_chars * char_px + NUM_BUTTONS * (pad_x + gap) + 210.0f;
    float shrink = (win_w < est_w && win_w > 400.0f) ? (win_w / est_w) : 1.0f;

    for (int i = 0; i < NUM_BUTTONS; i++) {
        x += (float)g_buttons[i].extra_gap_before * shrink;
        float bw = ((float)strlen(g_buttons[i].label) * char_px + pad_x) * shrink;
        if (bw < 42.0f * shrink) bw = 42.0f * shrink;
        g_buttons[i].rect = (SDL_FRect){x, y, bw, h};
        x += bw + gap * shrink;
    }
}

static void draw_debug_text_scaled(SDL_Renderer *ren, float dpi, float scale, float lx, float ly,
                                   SDL_Color col, const char *text) {
    float s = dpi * scale;
    SDL_SetRenderScale(ren, s, s);
    SDL_SetRenderDrawColor(ren, col.r, col.g, col.b, col.a);
    float sx = lx / scale;
    float sy = ly / scale;
    // Crisp bold-weight double pass (0.35 logical px offset)
    SDL_RenderDebugText(ren, sx, sy, text);
    SDL_RenderDebugText(ren, sx + 0.35f, sy, text);
    SDL_SetRenderScale(ren, dpi, dpi);
}

static void draw_rect_border(SDL_Renderer *ren, SDL_FRect r, float thickness, SDL_Color col) {
    SDL_SetRenderDrawColor(ren, col.r, col.g, col.b, col.a);
    SDL_FRect top = {r.x, r.y, r.w, thickness};
    SDL_FRect bot = {r.x, r.y + r.h - thickness, r.w, thickness};
    SDL_FRect lft = {r.x, r.y, thickness, r.h};
    SDL_FRect rgt = {r.x + r.w - thickness, r.y, thickness, r.h};
    SDL_RenderFillRect(ren, &top);
    SDL_RenderFillRect(ren, &bot);
    SDL_RenderFillRect(ren, &lft);
    SDL_RenderFillRect(ren, &rgt);
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);

    AppState st;
    memset(&st, 0, sizeof(st));
    snprintf(st.vnc_host, sizeof(st.vnc_host), "%s", argc > 1 ? argv[1] : "127.0.0.1");
    st.vnc_port = argc > 2 ? atoi(argv[2]) : 5900;
    snprintf(st.panel_host, sizeof(st.panel_host), "%s", argc > 3 ? argv[3] : "127.0.0.1");
    st.panel_port = argc > 4 ? atoi(argv[4]) : 8765;
    st.vnc_fd = -1;
    pthread_mutex_init(&st.fb_mu, NULL);
    pthread_mutex_init(&st.send_mu, NULL);
    pthread_mutex_init(&st.act_mu, NULL);
    pthread_cond_init(&st.act_cv, NULL);

    SDL_SetHint(SDL_HINT_RENDER_VSYNC, "1");
    if (!SDL_Init(SDL_INIT_VIDEO)) {
        fprintf(stderr, "SDL_Init failed: %s\n", SDL_GetError());
        return 1;
    }
    st.wake_event = SDL_RegisterEvents(1);

    // Choose initial 8:3 display size + bottom bar fitting neatly on screen
    int init_w = 1360;
    SDL_DisplayID disp = SDL_GetPrimaryDisplay();
    SDL_Rect usable;
    if (disp && SDL_GetDisplayUsableBounds(disp, &usable)) {
        int max_w = usable.w - 60;
        int max_h = usable.h - BAR_HEIGHT - 80;
        int fit_w = max_h * 8 / 3;
        if (max_w < init_w) init_w = max_w;
        if (fit_w < init_w) init_w = fit_w;
        if (init_w < 800) init_w = 800;
    }
    int init_h = init_w * 3 / 8 + BAR_HEIGHT;

    SDL_Window *win = SDL_CreateWindow(
        "IONIQ Gen5W — VM Test Bench (Metal VNC)",
        init_w, init_h,
        SDL_WINDOW_RESIZABLE | SDL_WINDOW_HIGH_PIXEL_DENSITY
    );
    if (!win) {
        fprintf(stderr, "SDL_CreateWindow failed: %s\n", SDL_GetError());
        SDL_Quit();
        return 1;
    }
    SDL_Renderer *ren = SDL_CreateRenderer(win, NULL);
    if (!ren) {
        fprintf(stderr, "SDL_CreateRenderer failed: %s\n", SDL_GetError());
        SDL_DestroyWindow(win);
        SDL_Quit();
        return 1;
    }

    pthread_t vnc_th, act_th;
    pthread_create(&vnc_th, NULL, vnc_thread_fn, &st);
    pthread_create(&act_th, NULL, action_thread_fn, &st);

    SDL_Texture *tex = NULL;
    int tex_w = 0, tex_h = 0;

    int hover_btn = -1;
    int pressed_btn = -1;
    bool touch_down = false;
    double last_motion_send = 0.0;
    SDL_FRect view_rect = {0, 0, (float)init_w, (float)(init_h - BAR_HEIGHT)};

    double fps_t0 = now_sec();
    uint64_t fps_frames0 = 0;
    double fps = 0.0;

    while (!st.quit) {
        SDL_Event ev;
        if (SDL_WaitEventTimeout(&ev, 16)) {
            do {
                if (ev.type == SDL_EVENT_QUIT) {
                    st.quit = true;
                } else if (ev.type == SDL_EVENT_KEY_DOWN && !ev.key.repeat) {
                    switch (ev.key.key) {
                        case SDLK_H: case SDLK_ESCAPE:
                            enqueue_action(&st, "/api/key", "{\"name\":\"home\"}", "HOME"); break;
                        case SDLK_M:
                            enqueue_action(&st, "/api/key", "{\"name\":\"map\"}", "MAP"); break;
                        case SDLK_N:
                            enqueue_action(&st, "/api/key", "{\"name\":\"nav\"}", "NAV"); break;
                        case SDLK_R:
                            enqueue_action(&st, "/api/key", "{\"name\":\"radio\"}", "RADIO"); break;
                        case SDLK_E:
                            enqueue_action(&st, "/api/key", "{\"name\":\"media\"}", "MEDIA"); break;
                        case SDLK_S:
                            enqueue_action(&st, "/api/key", "{\"name\":\"setup\"}", "SETUP"); break;
                        case SDLK_P:
                            trigger_screenshot(&st); break;
                        default: break;
                    }
                } else if (ev.type == SDL_EVENT_MOUSE_MOTION) {
                    float mx = ev.motion.x, my = ev.motion.y;
                    hover_btn = -1;
                    for (int i = 0; i < NUM_BUTTONS; i++) {
                        SDL_FRect r = g_buttons[i].rect;
                        if (mx >= r.x && mx <= r.x + r.w && my >= r.y && my <= r.y + r.h) {
                            hover_btn = i;
                            break;
                        }
                    }
                    if (touch_down && tex_w > 0 && tex_h > 0 && view_rect.w > 0 && view_rect.h > 0) {
                        double t = now_sec();
                        if (t - last_motion_send >= 0.008) {
                            int ux = (int)((mx - view_rect.x) * tex_w / view_rect.w);
                            int uy = (int)((my - view_rect.y) * tex_h / view_rect.h);
                            if (ux < 0) ux = 0;
                            if (ux >= tex_w) ux = tex_w - 1;
                            if (uy < 0) uy = 0;
                            if (uy >= tex_h) uy = tex_h - 1;
                            vnc_send_pointer(&st, 1, ux, uy);
                            last_motion_send = t;
                        }
                    }
                } else if (ev.type == SDL_EVENT_MOUSE_BUTTON_DOWN && ev.button.button == SDL_BUTTON_LEFT) {
                    float mx = ev.button.x, my = ev.button.y;
                    pressed_btn = -1;
                    for (int i = 0; i < NUM_BUTTONS; i++) {
                        SDL_FRect r = g_buttons[i].rect;
                        if (mx >= r.x && mx <= r.x + r.w && my >= r.y && my <= r.y + r.h) {
                            pressed_btn = i;
                            break;
                        }
                    }
                    if (pressed_btn < 0 && tex_w > 0 && tex_h > 0 &&
                        mx >= view_rect.x && mx <= view_rect.x + view_rect.w &&
                        my >= view_rect.y && my <= view_rect.y + view_rect.h) {
                        int ux = (int)((mx - view_rect.x) * tex_w / view_rect.w);
                        int uy = (int)((my - view_rect.y) * tex_h / view_rect.h);
                        touch_down = true;
                        last_motion_send = now_sec();
                        vnc_send_pointer(&st, 1, ux, uy);
                    }
                } else if (ev.type == SDL_EVENT_MOUSE_BUTTON_UP && ev.button.button == SDL_BUTTON_LEFT) {
                    float mx = ev.button.x, my = ev.button.y;
                    if (pressed_btn >= 0) {
                        SDL_FRect r = g_buttons[pressed_btn].rect;
                        if (mx >= r.x && mx <= r.x + r.w && my >= r.y && my <= r.y + r.h) {
                            if (strcmp(g_buttons[pressed_btn].path, "__SHOT__") == 0) {
                                trigger_screenshot(&st);
                            } else {
                                enqueue_action(&st, g_buttons[pressed_btn].path,
                                               g_buttons[pressed_btn].body,
                                               g_buttons[pressed_btn].label);
                            }
                        }
                        pressed_btn = -1;
                    }
                    if (touch_down && tex_w > 0 && tex_h > 0 && view_rect.w > 0 && view_rect.h > 0) {
                        int ux = (int)((mx - view_rect.x) * tex_w / view_rect.w);
                        int uy = (int)((my - view_rect.y) * tex_h / view_rect.h);
                        if (ux < 0) ux = 0;
                        if (ux >= tex_w) ux = tex_w - 1;
                        if (uy < 0) uy = 0;
                        if (uy >= tex_h) uy = tex_h - 1;
                        vnc_send_pointer(&st, 0, ux, uy);
                        touch_down = false;
                    }
                }
            } while (SDL_PollEvent(&ev));
        }

        // Upload dirty framebuffer to Metal GPU texture
        bool connected = false;
        char status_copy[128] = {0};
        uint64_t fc = 0;
        pthread_mutex_lock(&st.fb_mu);
        connected = st.vnc_connected;
        snprintf(status_copy, sizeof(status_copy), "%s", st.status_msg);
        fc = st.frame_count;
        if (st.fb_pixels && st.fb_w > 0 && st.fb_h > 0) {
            if (!tex || st.fb_resized || tex_w != st.fb_w || tex_h != st.fb_h) {
                if (tex) SDL_DestroyTexture(tex);
                tex = SDL_CreateTexture(ren, SDL_PIXELFORMAT_XRGB8888,
                                        SDL_TEXTUREACCESS_STREAMING, st.fb_w, st.fb_h);
                if (tex) SDL_SetTextureScaleMode(tex, SDL_SCALEMODE_LINEAR);
                tex_w = st.fb_w;
                tex_h = st.fb_h;
                st.fb_resized = false;
                st.fb_dirty = true;
            }
            if (tex && st.fb_dirty) {
                SDL_UpdateTexture(tex, NULL, st.fb_pixels, st.fb_w * 4);
                st.fb_dirty = false;
            }
        }
        pthread_mutex_unlock(&st.fb_mu);

        double now = now_sec();
        if (now - fps_t0 >= 1.0) {
            fps = (double)(fc - fps_frames0) / (now - fps_t0);
            fps_frames0 = fc;
            fps_t0 = now;
        }

        int win_w = 0, win_h = 0, out_w = 0, out_h = 0;
        SDL_GetWindowSize(win, &win_w, &win_h);
        SDL_GetRenderOutputSize(ren, &out_w, &out_h);
        float dpi = (win_w > 0 && out_w > 0) ? ((float)out_w / (float)win_w) : 1.0f;
        SDL_SetRenderScale(ren, dpi, dpi);

        // Background
        SDL_SetRenderDrawColor(ren, 0, 0, 0, 255);
        SDL_RenderClear(ren);

        // Fit display area above bottom bar keeping aspect ratio
        float avail_w = (float)win_w;
        float avail_h = (float)(win_h > BAR_HEIGHT ? win_h - BAR_HEIGHT : 1);
        float asp_w = tex_w > 0 ? (float)tex_w : 1920.0f;
        float asp_h = tex_h > 0 ? (float)tex_h : 720.0f;
        float vw, vh;
        if (avail_w * asp_h > avail_h * asp_w) {
            vh = avail_h;
            vw = avail_h * asp_w / asp_h;
        } else {
            vw = avail_w;
            vh = avail_w * asp_h / asp_w;
        }
        view_rect = (SDL_FRect){(avail_w - vw) * 0.5f, (avail_h - vh) * 0.5f, vw, vh};

        if (tex) {
            SDL_RenderTexture(ren, tex, NULL, &view_rect);
            if (now < st.flash_until) {
                SDL_SetRenderDrawBlendMode(ren, SDL_BLENDMODE_BLEND);
                SDL_SetRenderDrawColor(ren, 255, 255, 255, 110);
                SDL_RenderFillRect(ren, &view_rect);
                SDL_SetRenderDrawBlendMode(ren, SDL_BLENDMODE_NONE);
            }
        } else {
            draw_debug_text_scaled(ren, dpi, 2.0f, 30.0f, avail_h * 0.5f - 10.0f,
                                   (SDL_Color){220, 228, 244, 255}, status_copy);
        }

        // Bottom hardware-key bar (high-contrast dark panel)
        SDL_FRect bar_bg = {0.0f, (float)(win_h - BAR_HEIGHT), (float)win_w, (float)BAR_HEIGHT};
        SDL_SetRenderDrawColor(ren, 16, 20, 30, 255);
        SDL_RenderFillRect(ren, &bar_bg);
        SDL_FRect bar_div = {0.0f, (float)(win_h - BAR_HEIGHT), (float)win_w, 2.0f};
        SDL_SetRenderDrawColor(ren, 64, 80, 114, 255);
        SDL_RenderFillRect(ren, &bar_div);

        layout_buttons((float)win_w, (float)win_h);
        for (int i = 0; i < NUM_BUTTONS; i++) {
            BarButton *b = &g_buttons[i];
            SDL_Color fill = (i == pressed_btn)
                ? (SDL_Color){(Uint8)(b->border.r), (Uint8)(b->border.g), (Uint8)(b->border.b), 255}
                : (i == hover_btn ? b->bg_hover : b->bg);
            SDL_SetRenderDrawColor(ren, fill.r, fill.g, fill.b, fill.a);
            SDL_RenderFillRect(ren, &b->rect);
            draw_rect_border(ren, b->rect, 2.0f, b->border);

            float tscale = 1.6f;
            float tw = (float)strlen(b->label) * 8.0f * tscale;
            float th = 8.0f * tscale;
            float tx = b->rect.x + (b->rect.w - tw) * 0.5f;
            float ty = b->rect.y + (b->rect.h - th) * 0.5f;
            draw_debug_text_scaled(ren, dpi, tscale, tx, ty, (SDL_Color){255, 255, 255, 255}, b->label);
        }

        // Right-aligned live FPS + action badge
        char right_txt[160];
        pthread_mutex_lock(&st.act_mu);
        bool show_act = (now < st.last_action_until && st.last_action[0] != '\0');
        char act_copy[96];
        snprintf(act_copy, sizeof(act_copy), "%s", show_act ? st.last_action : "");
        pthread_mutex_unlock(&st.act_mu);

        if (connected) {
            if (act_copy[0]) {
                snprintf(right_txt, sizeof(right_txt), "%s  |  %.1f FPS", act_copy, fps);
            } else {
                snprintf(right_txt, sizeof(right_txt), "%.1f FPS  (VNC)", fps);
            }
        } else {
            snprintf(right_txt, sizeof(right_txt), "%s", status_copy);
        }
        float rscale = 1.35f;
        float rtw = (float)strlen(right_txt) * 8.0f * rscale;
        float rx = (float)win_w - rtw - 16.0f;
        float ry = (float)(win_h - BAR_HEIGHT) + ((float)BAR_HEIGHT - 8.0f * rscale) * 0.5f;
        float last_btn_end = g_buttons[NUM_BUTTONS - 1].rect.x + g_buttons[NUM_BUTTONS - 1].rect.w + 12.0f;
        if (rx > last_btn_end) {
            SDL_Color rcol = connected ? (SDL_Color){142, 232, 178, 255} : (SDL_Color){245, 192, 108, 255};
            draw_debug_text_scaled(ren, dpi, rscale, rx, ry, rcol, right_txt);
        }

        SDL_RenderPresent(ren);
    }

    // Shutdown cleanly
    pthread_mutex_lock(&st.send_mu);
    if (st.vnc_fd >= 0) shutdown(st.vnc_fd, SHUT_RDWR);
    pthread_mutex_unlock(&st.send_mu);
    pthread_mutex_lock(&st.act_mu);
    pthread_cond_broadcast(&st.act_cv);
    pthread_mutex_unlock(&st.act_mu);

    pthread_join(vnc_th, NULL);
    pthread_join(act_th, NULL);

    if (tex) SDL_DestroyTexture(tex);
    free(st.fb_pixels);
    SDL_DestroyRenderer(ren);
    SDL_DestroyWindow(win);
    SDL_Quit();
    return 0;
}
