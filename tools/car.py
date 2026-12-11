#!/usr/bin/env python3
"""Play the car: keep the CAN messages the unit listens to on the bus, with values that can be
changed while it runs.

    tools/car.py signals                    the signals that can be set, and how well each is known
    tools/car.py run [--period SECONDS] [<scenario file>]
                                            send the messages in use every --period (default 1 s)
                                            until Ctrl-C; with a scenario, do what it says
    tools/car.py set <name>=<value>…        change values in the running car
    tools/car.py hold <id-hex>#<data-hex>   keep sending this frame as it is (a message without
                                            known signals); "hold <id>#" stops it
    tools/car.py show                       what the running car sends
    RUN=<dir> selects the unit (default run/).  The car needs the CAN bridge (./start.sh runs it).

A signal is a field of a message under "can" in mcu/protocol.json that has a "name": the bits it
occupies are the ones found with tools/canscan.py, its status says how well that is known.  A
message is sent once one of its signals has been set or it is held; its other bits are zero (or
the held frame's).  Values are the plain numbers in those bits, as the applications log them -
no scale, no unit.  That a real car sends these messages at these rates, or with these values,
is not claimed: the period is one for all, and only what was scanned is known.

A scenario is a text file, one step per line, done in order:
    set <name>=<value>…        hold <id>#<data>
    wait <seconds>
    mcu <command…>             a command for the emulated microcontroller (tools/mcuctl.sh),
                               e.g.  mcu send 8340 2f      (ignition on for the home application)
    key <name> [long]          a hardware key (tools/hwkey.sh)
    # a comment
After the last step the car keeps sending (--exit ends it there instead).

While it runs the car listens on <run>/car.sock (one line in, one line out: the set, hold and show
of the command line).  Exit status: 0; 1 for a wrong argument, an unknown signal, a value that
does not fit, or no bridge / no running car.
"""
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.dont_write_bytecode = True
sys.path[:0] = [HERE, os.path.join(ROOT, "mcu")]
import canbridge                    # noqa: E402
import protocol                     # noqa: E402

PERIOD = 1.0


class Refused(Exception):
    pass


# ---- signals -------------------------------------------------------------------------------------
class Signal:
    def __init__(self, can_id, field):
        self.can_id, self.name = can_id, field["name"]
        self.at, self.size = field["at"], field.get("size", 1)
        self.mask = int(field["mask"], 16) if "mask" in field else (1 << (8 * self.size)) - 1
        self.shift = (self.mask & -self.mask).bit_length() - 1
        self.top = self.mask >> self.shift
        self.what, self.status = field["what"], field["status"]

    def put(self, data, value):
        """data (8 bytes) with the signal's bits set to value."""
        if not 0 <= value <= self.top or (value << self.shift) & ~self.mask:
            raise Refused("%s=%d does not fit its bits (%s: 0 to %d)" % (self.name, value, self.where(), self.top))
        whole = int.from_bytes(data[self.at:self.at + self.size], "big")
        whole = (whole & ~self.mask) | (value << self.shift)
        return data[:self.at] + whole.to_bytes(self.size, "big") + data[self.at + self.size:]

    def where(self):
        last = self.at + self.size - 1
        return "byte %s & %0*x" % (self.at if last == self.at else "%d-%d" % (self.at, last), 2 * self.size, self.mask)


def signals(doc):
    """{name: Signal} for the named fields of the messages the car sends to the unit.  A name used
    by two messages, or a field outside the eight data bytes, is a problem of the file."""
    out = {}
    for can_id, item in sorted(doc.get("can", {}).items()):
        if item.get("direction") != "to the unit":
            continue
        for f in item.get("fields", []):
            if "name" not in f:
                continue
            s = Signal(int(can_id, 16), f)
            if s.name in out:
                raise ValueError("the signal name %s is used by two messages (%03x and %03x)" % (s.name, out[s.name].can_id, s.can_id))
            if s.at + s.size > 8:
                raise ValueError("signal %s lies outside the eight data bytes" % s.name)
            out[s.name] = s
    return out


# ---- the car -------------------------------------------------------------------------------------
class Car:
    def __init__(self, sigs, send, period=PERIOD, clock=time.time, tools=None, log=None):
        self.sigs, self.send, self.period, self.clock = sigs, send, period, clock
        self.tools = tools or run_tool
        self.log = log or (lambda m: print(time.strftime("%H:%M:%S ") + m, flush=True))
        self.values = {}                # signal name -> value, for the signals that were set
        self.held = {}                  # CAN id -> the frame's data as given
        self.next_send = 0.0
        self.steps, self.resume = [], 0.0

    def frames(self):
        """{CAN id: data} of the messages in use: held frames, with the set signals put in."""
        out = dict(self.held)
        for name, v in self.values.items():
            s = self.sigs[name]
            out[s.can_id] = s.put(out.get(s.can_id, bytes(8)).ljust(8, b"\0"), v)
        return out

    def command(self, line):
        """One command line; returns the answer ("ok", the listing, or "error: …")."""
        w = line.split()
        try:
            if not w:
                raise Refused("empty command")
            if w[0] == "set" and len(w) > 1:
                new = {}
                for a in w[1:]:
                    name, eq, v = a.partition("=")
                    if not eq or not re.fullmatch(r"\d+|0x[0-9a-fA-F]+", v):
                        raise Refused("not <name>=<number>: %s" % a)
                    if name not in self.sigs:
                        raise Refused("no signal %s (tools/car.py signals lists them)" % name)
                    self.sigs[name].put(bytes(8), int(v, 0))          # refuses a value that does not fit
                    new[name] = int(v, 0)
                self.values.update(new)
                self.next_send = 0.0                                 # a change goes out at once
                return "ok"
            if w[0] == "hold" and len(w) == 2:
                m = re.fullmatch(r"([0-9a-fA-F]{1,8})#((?:[0-9a-fA-F]{2}){0,8})", w[1])
                if not m or int(m.group(1), 16) > canbridge.CAN_EFF_MASK:
                    raise Refused("not <id-hex>#<data-hex>: %s" % w[1])
                can_id, data = int(m.group(1), 16), bytes.fromhex(m.group(2))
                if data:
                    self.held[can_id] = data
                else:
                    self.held.pop(can_id, None)
                    for name in [n for n in self.values if self.sigs[n].can_id == can_id]:
                        del self.values[name]
                self.next_send = 0.0
                return "ok"
            if w == ["show"]:
                rows = ["%03x#%s" % (i, d.hex()) + "".join(
                    "  %s=%d" % (n, v) for n, v in sorted(self.values.items()) if self.sigs[n].can_id == i)
                    for i, d in sorted(self.frames().items())]
                return "\n".join(rows) if rows else "(nothing is sent: no signal set, no frame held)"
            raise Refused("commands: set <name>=<value>…, hold <id>#<data>, show")
        except Refused as e:
            return "error: %s" % e

    def step(self, line):
        """One scenario step; returns the seconds to wait before the next one."""
        w = line.split()
        if w[0] == "wait" and len(w) == 2:
            return float(w[1])
        if w[0] in ("set", "hold"):
            answer = self.command(line)
            if answer != "ok":
                self.log("!! scenario: %s (%s)" % (answer, line))
            return 0.0
        if w[0] in ("mcu", "key") and len(w) > 1:
            st, out = self.tools("mcuctl.sh" if w[0] == "mcu" else "hwkey.sh", w[1:])
            if st != 0:
                self.log("!! scenario: %s ended with status %d (%s)" % (line, st, out.strip().split("\n")[-1][:80]))
            return 0.0
        self.log("!! scenario: not a step: %s" % line)
        return 0.0

    def tick(self):
        """Do what is due: scenario steps, then the frames.  Returns False when the scenario has
        just ended (the caller decides whether the car goes on)."""
        now = self.clock()
        ended = False
        while self.steps and now >= self.resume:
            line = self.steps.pop(0)
            self.log("scenario: %s" % line)
            self.resume = self.clock() + self.step(line)
            now = self.clock()
            ended = not self.steps
        if now >= self.next_send:
            self.next_send = now + self.period
            for can_id, data in sorted(self.frames().items()):
                self.send(canbridge.format_frame(can_id, data))
        return not ended


def scenario(lines):
    """The steps of a scenario file; ValueError names the first line that is not one."""
    out = []
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        w = line.split()
        ok = (w[0] == "wait" and len(w) == 2 and re.fullmatch(r"\d+(\.\d+)?", w[1])) \
            or (w[0] in ("set", "mcu", "key") and len(w) > 1) or (w[0] == "hold" and len(w) == 2)
        if not ok:
            raise ValueError("line %d is not a step: %s" % (n, line[:60]))
        out.append(line)
    return out


def send_all(sock, data, timeout=2.0):
    """sendall for a socket that is otherwise read without blocking."""
    end = time.time() + timeout
    while data:
        try:
            data = data[sock.send(data):]
        except (BlockingIOError, InterruptedError):
            if time.time() > end:
                raise OSError("the CAN bridge does not take frames")
            select.select([], [sock], [], 0.1)


def run_tool(name, args):
    p = subprocess.run([os.path.join(HERE, name)] + list(args), capture_output=True, text=True, errors="replace")
    return p.returncode, (p.stdout + p.stderr)


def serve(run, car, exit_at_end=False, sleep=time.sleep, idle=None):
    """The running car: frames on the bus, commands on <run>/car.sock, until Ctrl-C.  idle() is
    called on every pass (the caller empties its end of the bus there).  Refused when a car
    already answers on the socket: two cars would both send."""
    path = os.path.join(run, "car.sock")
    if os.path.exists(path):
        try:
            ask_car(run, "show")
        except Refused:
            os.unlink(path)                      # left behind by a car that was killed
        else:
            raise Refused("a car is already running for %s (tools/car.py show)" % run)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    mine = os.stat(path).st_ino
    listener.listen(4)
    try:
        while True:
            if not car.tick() and exit_at_end:
                return
            if idle:
                idle()
            ready, _, _ = select.select([listener], [], [], 0.05)
            if ready:
                c, _ = listener.accept()
                with c:
                    c.settimeout(2.0)
                    try:
                        line = c.makefile("r").readline().strip()
                        c.sendall((car.command(line) + "\n").encode())
                    except OSError:
                        pass
    finally:
        listener.close()
        try:
            if os.stat(path).st_ino == mine:     # not a socket another car has put there since
                os.unlink(path)
        except OSError:
            pass


def ask_car(run, line):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(5.0)
        s.connect(os.path.join(run, "car.sock"))
        s.sendall((line + "\n").encode())
        buf = b""
        while True:
            d = s.recv(65536)
            if not d:
                break
            buf += d
    except OSError as e:
        raise Refused("no running car on %s (%s); start one with tools/car.py run" % (os.path.join(run, "car.sock"), e.strerror or e))
    finally:
        s.close()
    return buf.decode(errors="replace").rstrip("\n")


def main(argv):
    run = os.path.realpath(os.environ.get("RUN") or os.path.join(ROOT, "run"))
    try:
        sigs = signals(protocol.load())
        if argv == ["signals"]:
            if not sigs:
                print("(no message under \"can\" in mcu/protocol.json has a named field)")
            for s in sorted(sigs.values(), key=lambda s: (s.can_id, s.at, -s.mask)):
                print("%-22s %03x  %-18s 0-%-5d %-11s %s" % (s.name, s.can_id, s.where(), s.top, s.status, s.what))
            return 0
        if argv[:1] == ["run"]:
            args, period, steps, exit_at_end = argv[1:], PERIOD, [], False
            while args:
                a = args.pop(0)
                if a == "--period" and args and re.fullmatch(r"\d+(\.\d+)?", args[0]) and float(args[0]) >= 0.01:
                    period = float(args.pop(0))
                elif a == "--exit":
                    exit_at_end = True
                elif not a.startswith("-") and not steps:
                    with open(a) as f:
                        steps = scenario(f.readlines())
                else:
                    raise Refused("run [--period SECONDS] [--exit] [<scenario file>]")
            try:
                bus = canbridge.bus(run)
            except canbridge.NoBus as e:
                raise Refused(str(e))
            with bus:
                status = canbridge.ask(bus)
                if status is None or "relay=answered" not in status:
                    raise Refused("the CAN bridge has no answer from the unit's relay (%s)" % (status or "no status"))
                # ended by Ctrl-C, and as well by a plain kill or when started in the background
                # (where the shell leaves SIGINT ignored)
                signal.signal(signal.SIGINT, signal.default_int_handler)
                signal.signal(signal.SIGTERM, signal.default_int_handler)
                car = Car(sigs, lambda text: bus.sendall((text + "\n").encode()), period)
                car.steps = steps
                print("the car runs: %d signals known, period %.2f s; tools/car.py set … / show; Ctrl-C ends it" % (len(sigs), period), flush=True)
                bus.setblocking(False)

                def drain():                     # what the bus sends us is not needed, but it must be taken:
                    try:                         # the bridge drops a client that does not read
                        while bus.recv(65536):
                            pass
                    except (BlockingIOError, InterruptedError):
                        pass
                car.send = lambda text: send_all(bus, (text + "\n").encode())
                try:
                    serve(run, car, exit_at_end, idle=drain)
                except KeyboardInterrupt:
                    pass
            return 0
        if argv and argv[0] in ("set", "hold", "show"):
            answer = ask_car(run, " ".join(argv))
            if answer.startswith("error:"):
                raise Refused(answer[len("error: "):])
            if answer != "ok":
                print(answer)
            return 0
        sys.stderr.write(__doc__.split("\n\n")[1] + "\n(the head of tools/car.py says more)\n")
        return 1
    except (Refused, ValueError, OSError) as e:
        sys.stderr.write("!! %s\n" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
