/* vmcan - put frames on / read frames from the unit's CAN interface (observer-shell tool).
 *
 *   vmcan send <id-hex> <data-hex> [count [interval-ms]]    e.g.  vmcan send 25d 0000000000800000
 *   vmcan dump [seconds]                                    print frames seen on the interface
 *   vmcan bridge <tty>                                      relay between the interface and a serial port
 *
 * bridge is started by the initramfs on a VM-only serial port (vm.cantty=); the host end of that
 * port is tools/canbridge.py.  One frame per line in both directions, "<id-hex>#<data-hex>"
 * (25d#0000000000800000).  A line "?" is answered with "ok <interface>".  Lines that are not a
 * frame are ignored; a frame that cannot be written to the port right now is dropped, so a host
 * that does not read cannot hold up the interface.
 *
 * The firmware's CANService reads the vehicle's M-CAN from the SocketCAN interface "can0".  In the
 * VM that is a virtual CAN interface (created by guest/apply.sh), and this tool plays the car.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <time.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <termios.h>
#include <net/if.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <linux/can.h>
#include <linux/can/raw.h>

/* "<id-hex>#<data-hex>" -> frame; 0 when the line is not one */
static int parse_frame(const char *line, struct can_frame *f)
{
    const char *hash = strchr(line, '#'), *p;
    char *end;
    unsigned long id;
    int n, i;

    if (!hash || hash == line || hash - line > 8) return 0;
    id = strtoul(line, &end, 16);
    if (end != hash || id > CAN_EFF_MASK) return 0;
    n = strlen(hash + 1);
    if (n % 2 || n > 16) return 0;
    for (p = hash + 1; *p; p++)
        if (!strchr("0123456789abcdefABCDEF", *p)) return 0;
    memset(f, 0, sizeof *f);
    f->can_id = id > CAN_SFF_MASK ? id | CAN_EFF_FLAG : id;
    f->can_dlc = n / 2;
    for (i = 0; i < n / 2; i++) { unsigned v; sscanf(hash + 1 + 2 * i, "%2x", &v); f->data[i] = v; }
    return 1;
}

static int bridge(int s, const char *ifname, const char *dev)
{
    struct pollfd p[2];
    struct termios tio;
    struct can_frame f;
    char line[64], buf[256], out[64];
    int t, n = 0, skip = 0, r, i, len;

    t = open(dev, O_RDWR | O_NOCTTY | O_NONBLOCK);
    if (t < 0) { perror(dev); return 1; }
    if (tcgetattr(t, &tio) == 0) { cfmakeraw(&tio); tio.c_cflag |= CLOCAL | CREAD; tcsetattr(t, TCSANOW, &tio); }
    p[0].fd = t; p[0].events = POLLIN;
    p[1].fd = s; p[1].events = POLLIN;
    for (;;) {
        if (poll(p, 2, -1) < 0) { if (errno == EINTR) continue; perror("poll"); return 1; }
        if (p[0].revents & (POLLERR | POLLNVAL)) return 1;
        if (p[0].revents & POLLIN) {
            r = read(t, buf, sizeof buf);
            for (i = 0; i < r; i++) {
                if (buf[i] == '\n' || buf[i] == '\r') {
                    line[n] = 0;
                    if (skip || !n) ;                                   /* too long, or empty */
                    else if (!strcmp(line, "?")) { len = snprintf(out, sizeof out, "ok %s\n", ifname); if (write(t, out, len) < 0) {} }
                    else if (parse_frame(line, &f)) { if (write(s, &f, sizeof f) < 0) {} }
                    n = 0; skip = 0;
                } else if (n < (int)sizeof line - 1) line[n++] = buf[i];
                else skip = 1;
            }
        }
        if (p[1].revents & POLLIN) {
            if (read(s, &f, sizeof f) != sizeof f) continue;
            len = snprintf(out, sizeof out, "%03x#", f.can_id & CAN_EFF_MASK);
            for (i = 0; i < f.can_dlc && i < 8; i++) len += snprintf(out + len, sizeof out - len, "%02x", f.data[i]);
            out[len++] = '\n';
            if (write(t, out, len) < 0) {}                              /* the port is full: dropped */
        }
    }
}

int main(int argc, char **argv)
{
    const char *ifname = getenv("VMCAN_IF") ? getenv("VMCAN_IF") : "can0";
    struct sockaddr_can addr = { .can_family = AF_CAN };
    struct ifreq ifr;
    struct can_frame f;
    int s, i, n;

    if (argc < 2 || (strcmp(argv[1], "send") && strcmp(argv[1], "dump") && strcmp(argv[1], "bridge"))
        || (!strcmp(argv[1], "send") && argc < 4) || (!strcmp(argv[1], "bridge") && argc != 3)) {
        fprintf(stderr, "usage: vmcan send <id-hex> <data-hex> [count [interval-ms]] | vmcan dump [seconds] | vmcan bridge <tty>\n");
        return 2;
    }
    s = socket(PF_CAN, SOCK_RAW, CAN_RAW);
    if (s < 0) { perror("socket"); return 1; }
    memset(&ifr, 0, sizeof ifr);
    strncpy(ifr.ifr_name, ifname, IFNAMSIZ - 1);
    if (ioctl(s, SIOCGIFINDEX, &ifr) < 0) { perror(ifname); return 1; }
    addr.can_ifindex = ifr.ifr_ifindex;
    if (bind(s, (struct sockaddr *)&addr, sizeof addr) < 0) { perror("bind"); return 1; }

    if (!strcmp(argv[1], "bridge")) return bridge(s, ifname, argv[2]);
    if (!strcmp(argv[1], "send")) {
        int count = argc > 4 ? atoi(argv[4]) : 1, ms = argc > 5 ? atoi(argv[5]) : 100;
        memset(&f, 0, sizeof f);
        f.can_id = strtoul(argv[2], NULL, 16);
        if (f.can_id > CAN_SFF_MASK) f.can_id |= CAN_EFF_FLAG;
        n = strlen(argv[3]) / 2;
        if (n > 8) n = 8;
        f.can_dlc = n;
        for (i = 0; i < n; i++) { unsigned v; sscanf(argv[3] + 2 * i, "%2x", &v); f.data[i] = v; }
        for (i = 0; i < count; i++) {
            if (write(s, &f, sizeof f) != sizeof f) { perror("write"); return 1; }
            if (i + 1 < count) usleep(ms * 1000);
        }
        return 0;
    }
    {
        int secs = argc > 2 ? atoi(argv[2]) : 5;
        time_t end = time(NULL) + secs;
        struct timeval tv = { 1, 0 };
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        while (time(NULL) < end) {
            if (read(s, &f, sizeof f) != sizeof f) continue;
            printf("%03x [%d]", f.can_id & CAN_EFF_MASK, f.can_dlc);
            for (i = 0; i < f.can_dlc; i++) printf(" %02x", f.data[i]);
            printf("\n");
        }
    }
    return 0;
}
