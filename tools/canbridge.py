#!/usr/bin/env python3
"""The host end of the unit's CAN interface: a bus that several programs can sit on.

In the unit a relay (vmcan bridge, started by the initramfs) connects the CAN interface can0 with
a VM-only serial port, which QEMU offers as the socket <run>/can.sock.  That socket takes one
client.  This program is that client and offers the frames on <run>/canbus.sock to as many
programs as want them, for as long as the unit runs - no observer shell involved, no time limit.

    sudo python3 tools/canbridge.py serve [--run DIR] [--vcan IFACE]     (started by ./start.sh)
    tools/canbridge.py status            is the bridge up, has the unit's relay answered
    tools/canbridge.py send <id-hex> <data-hex> [count [interval-ms]]
    tools/canbridge.py dump [seconds]    frames on the bus for that long (default 5; 0 = until Ctrl-C)
    tools/canbridge.py play <file>       send a recording: lines "<seconds> <id>#<data>", the time
                                         counted from the start; "-" reads standard input
    RUN=<dir> selects the run directory for the four client commands (default run/).
    tools/can.sh send / dump use the bus when it is there.

The bus socket speaks lines, one frame each, in both directions: <id-hex>#<data-hex>
(25d#0000000000800000; up to 8 data bytes; ids above 7ff are extended ids).  A frame a client
sends goes to the unit and to every other client; a frame from the unit goes to every client.
A line "?" is answered with one status line; a line that is not a frame with "error: …".
What the unit itself sends to the car does not come this way: it goes through the
microcontroller (run/mcu.log, opcode 0400).  Frames arrive here only from programs that write to
can0 inside the unit.

--vcan IFACE additionally joins a SocketCAN interface of the host (for can-utils and other
programs that speak SocketCAN): frames from it go to the unit and the clients, and the other way
round.  The interface must exist (sudo ip link add dev i5can type vcan; sudo ip link set i5can up);
this program does not create or remove one.

The socket belongs to the user who started the unit (SUDO_UID), so the client commands need no
sudo.  A unit whose kit disk has no relay yet (built before 2026-11-17) leaves the "?" unanswered:
status then says so, and tools/can.sh goes through the observer shell as before.

Exit status of the client commands: 0; 1 when there is no bus, a frame is not accepted, or
(status) the unit's relay has not answered.
"""
import errno
import os
import re
import select
import socket
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RE_FRAME = re.compile(r"([0-9a-fA-F]{1,8})#((?:[0-9a-fA-F]{2}){0,8})")
CAN_EFF_FLAG, CAN_EFF_MASK, CAN_SFF_MASK = 0x80000000, 0x1FFFFFFF, 0x7FF
CAN_FRAME = "=IB3x8s"                    # struct can_frame: id, dlc, padding, data


def parse_frame(line):
    """(id, data) for "<id-hex>#<data-hex>", None for anything else."""
    m = RE_FRAME.fullmatch(line.strip())
    if not m or int(m.group(1), 16) > CAN_EFF_MASK:
        return None
    return int(m.group(1), 16), bytes.fromhex(m.group(2))


def format_frame(can_id, data):
    return "%03x#%s" % (can_id, bytes(data).hex())


def run_dir():
    return os.environ.get("RUN") or os.path.join(os.path.dirname(HERE), "run")


class Lines:
    """A non-blocking socket read line by line; lines longer than a frame can be are dropped."""
    def __init__(self, sock):
        self.sock, self.buf = sock, b""

    def read(self):
        """The complete lines that have arrived; None when the other side is gone."""
        try:
            d = self.sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return []
        except OSError:
            return None
        if not d:
            return None
        self.buf += d
        *lines, self.buf = self.buf.replace(b"\r", b"\n").split(b"\n")
        if len(self.buf) > 256:
            self.buf = b""
        return [l.decode("ascii", "replace").strip() for l in lines if l.strip() and len(l) <= 64]

    def write(self, text):
        """False when it could not be written (the receiver does not read, or is gone)."""
        try:
            self.sock.send((text + "\n").encode())
            return True
        except OSError:
            return False


class Bridge:
    def __init__(self, run, vcan=None, log=None):
        self.run, self.vcan_name = run, vcan
        self.log = log or (lambda m: print(time.strftime("%H:%M:%S ") + m, flush=True))
        self.unit_path = os.path.join(run, "can.sock")
        self.bus_path = os.path.join(run, "canbus.sock")
        self.unit = None                 # Lines on the unit's socket
        self.answered = False            # the unit's relay has answered a "?"
        self.clients = {}                # socket -> Lines
        self.listener = self.vcan = None
        self.next_try = 0.0
        self.counts = {"to_unit": 0, "from_unit": 0}

    # -- the three sides ------------------------------------------------------------------------
    def listen(self):
        try:
            os.unlink(self.bus_path)
        except FileNotFoundError:
            pass
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.bus_path)
        uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
        if os.geteuid() == 0 and uid and gid and uid.isdigit() and gid.isdigit():
            os.chown(self.bus_path, int(uid), int(gid))
        os.chmod(self.bus_path, 0o660)
        self.listener.listen(16)
        self.listener.setblocking(False)
        if self.vcan_name:
            self.vcan = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
            self.vcan.bind((self.vcan_name,))
            self.vcan.setblocking(False)
            self.log("joined the host's CAN interface %s" % self.vcan_name)

    def connect_unit(self, now):
        if self.unit is not None or now < self.next_try:
            return
        self.next_try = now + 1.0
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(self.unit_path)
        except OSError:
            s.close()
            return
        s.setblocking(False)
        self.unit, self.answered = Lines(s), False
        self.unit.write("?")
        self.log("connected to the unit's CAN port")

    def drop_unit(self):
        if self.unit is not None:
            self.unit.sock.close()
            self.unit, self.answered = None, False
            self.log("the unit's CAN port is gone")

    def status(self):
        return "ok unit=%s relay=%s clients=%d to_unit=%d from_unit=%d" % (
            "connected" if self.unit else "waiting", "answered" if self.answered else "silent",
            len(self.clients), self.counts["to_unit"], self.counts["from_unit"])

    # -- frames ---------------------------------------------------------------------------------
    def to_clients(self, text, but=None):
        for s, c in list(self.clients.items()):
            if s is not but and not c.write(text):
                self.drop_client(s)             # a client that does not read does not hold up the bus

    def to_vcan(self, can_id, data):
        if self.vcan is None:
            return
        try:
            self.vcan.send(struct.pack(CAN_FRAME, can_id | (CAN_EFF_FLAG if can_id > CAN_SFF_MASK else 0),
                                       len(data), data.ljust(8, b"\0")))
        except OSError:
            pass

    def from_unit(self, line):
        if line.startswith("ok"):
            if not self.answered:
                self.log("the unit's relay answers (%s)" % line)
            self.answered = True
            return
        f = parse_frame(line)
        if f:
            self.counts["from_unit"] += 1
            self.to_clients(format_frame(*f))
            self.to_vcan(*f)

    def from_client(self, sock, line):
        c = self.clients[sock]
        if line == "?":
            c.write(self.status())
            return
        f = parse_frame(line)
        if not f:
            c.write("error: not a frame (<id-hex>#<data-hex>): %s" % line[:40])
            return
        self.inject(f, but=sock)
        self.to_vcan(*f)

    def inject(self, f, but=None):
        text = format_frame(*f)
        if self.unit is not None and self.unit.write(text):
            self.counts["to_unit"] += 1
        self.to_clients(text, but=but)

    def drop_client(self, sock):
        self.clients.pop(sock, None)
        sock.close()

    # -- the loop -------------------------------------------------------------------------------
    def step(self, timeout=0.5):
        now = time.time()
        self.connect_unit(now)
        if self.unit is not None and not self.answered and now >= self.next_try:
            self.next_try = now + 1.0
            self.unit.write("?")                # the relay starts a few seconds after the port exists
        rd = [self.listener] + list(self.clients) + ([self.unit.sock] if self.unit else []) + ([self.vcan] if self.vcan else [])
        try:
            ready, _, _ = select.select(rd, [], [], timeout)
        except InterruptedError:
            return
        for s in ready:
            if s is self.listener:
                try:
                    c, _ = s.accept()
                except OSError:
                    continue
                c.setblocking(False)
                self.clients[c] = Lines(c)
            elif self.unit is not None and s is self.unit.sock:
                lines = self.unit.read()
                if lines is None:
                    self.drop_unit()
                else:
                    for l in lines:
                        self.from_unit(l)
            elif s is self.vcan:
                try:
                    can_id, dlc, data = struct.unpack(CAN_FRAME, s.recv(16))
                except (OSError, struct.error):
                    continue
                self.inject((can_id & CAN_EFF_MASK, data[:min(dlc, 8)]))
            elif s in self.clients:
                lines = self.clients[s].read()
                if lines is None:
                    self.drop_client(s)
                else:
                    for l in lines:
                        if s in self.clients:
                            self.from_client(s, l)

    def serve(self):
        self.listen()
        self.log("bus on %s" % self.bus_path)
        try:
            while True:
                self.step()
        finally:
            self.close()

    def close(self):
        for s in list(self.clients):
            self.drop_client(s)
        self.drop_unit()
        for s in (self.listener, self.vcan):
            if s is not None:
                s.close()
        try:
            os.unlink(self.bus_path)
        except OSError:
            pass


# ---- client commands ---------------------------------------------------------------------------
class NoBus(Exception):
    pass


def bus(run):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(os.path.join(run, "canbus.sock"))
    except OSError as e:
        s.close()
        hint = " (the socket belongs to another user: sudo)" if e.errno == errno.EACCES else ""
        raise NoBus("no CAN bus on %s: %s%s" % (os.path.join(run, "canbus.sock"), e.strerror or e, hint))
    return s


def ask(s, timeout=3.0):
    """The bridge's status line; None when it does not answer."""
    s.sendall(b"?\n")
    end = time.time() + timeout
    buf = b""
    try:
        while True:                              # frames of a busy bus may come before the answer
            *lines, buf = buf.split(b"\n")
            for line in lines:
                if line.startswith(b"ok "):
                    return line.decode("ascii", "replace").strip()
            left = end - time.time()
            if left <= 0:
                return None
            s.settimeout(left)
            d = s.recv(4096)
            if not d:
                return None
            buf += d
    except OSError:
        return None


def cmd_status(run, out=sys.stdout):
    with bus(run) as s:
        line = ask(s)
    if line is None:
        raise NoBus("the bridge does not answer")
    out.write(line + "\n")
    return 0 if "relay=answered" in line else 1


def cmd_send(run, frame, count=1, interval_ms=100, sleep=time.sleep):
    if parse_frame(frame) is None:
        raise ValueError("not a frame: %s" % frame)
    with bus(run) as s:
        for i in range(count):
            s.sendall((frame + "\n").encode())
            if i + 1 < count:
                sleep(interval_ms / 1000.0)
        ask(s)                                   # the frames before the question have been taken
    return 0


def cmd_dump(run, seconds=5.0, out=sys.stdout):
    with bus(run) as s:
        lines, end = Lines(s), (time.time() + seconds if seconds > 0 else None)
        s.setblocking(False)
        while end is None or time.time() < end:
            left = 1.0 if end is None else max(0.0, min(1.0, end - time.time()))
            if not select.select([s], [], [], left)[0]:
                continue
            got = lines.read()
            if got is None:
                return 1
            for l in got:
                f = parse_frame(l)
                if f:
                    out.write("%03x [%d]%s\n" % (f[0], len(f[1]), "".join(" %02x" % b for b in f[1])))
                    out.flush()
    return 0


def recording(lines):
    """[(seconds, frame text)] from lines "<seconds> <id>#<data>", in the order of their times;
    empty lines and lines that start with "#" are left out; ValueError names the first line that
    is neither."""
    out = []
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        w = line.split()
        try:
            t = float(w[0])
            ok = len(w) == 2 and t >= 0 and parse_frame(w[1]) is not None
        except ValueError:
            ok = False
        if not ok:
            raise ValueError("line %d is not \"<seconds> <id>#<data>\": %s" % (n, line[:60]))
        out.append((t, w[1]))
    return sorted(out, key=lambda x: x[0])


def cmd_play(run, lines, sleep=time.sleep, clock=time.time):
    frames = recording(lines)
    with bus(run) as s:
        start = clock()
        for t, frame in frames:
            wait = start + t - clock()
            if wait > 0:
                sleep(wait)
            s.sendall((frame + "\n").encode())
        ask(s)
    return 0


def main(argv):
    try:
        if argv[:1] == ["serve"]:
            run, vcan, args = None, None, argv[1:]
            while args:
                a = args.pop(0)
                if a == "--run" and args:
                    run = args.pop(0)
                elif a == "--vcan" and args:
                    vcan = args.pop(0)
                else:
                    raise ValueError("serve [--run DIR] [--vcan IFACE]")
            Bridge(os.path.realpath(run or run_dir()), vcan).serve()
            return 0
        run = os.path.realpath(run_dir())
        if argv == ["status"]:
            return cmd_status(run)
        if argv[:1] == ["send"] and 3 <= len(argv) <= 5 and all(a.isdigit() for a in argv[3:]):
            return cmd_send(run, "%s#%s" % (argv[1], argv[2]), *[int(a) for a in argv[3:]])
        if argv[:1] == ["dump"] and len(argv) <= 2 and (len(argv) == 1 or re.fullmatch(r"\d+(\.\d+)?", argv[1])):
            return cmd_dump(run, float(argv[1]) if len(argv) == 2 else 5.0)
        if argv[:1] == ["play"] and len(argv) == 2:
            if argv[1] == "-":
                return cmd_play(run, sys.stdin.readlines())
            with open(argv[1]) as f:
                return cmd_play(run, f.readlines())
        sys.stderr.write(__doc__.split("\n\n")[2] + "\n")
        return 1
    except KeyboardInterrupt:
        return 0 if argv[:1] in (["serve"], ["dump"]) else 130
    except (NoBus, ValueError, OSError) as e:
        sys.stderr.write("!! %s\n" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
