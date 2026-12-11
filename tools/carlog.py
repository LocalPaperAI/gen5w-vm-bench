#!/usr/bin/env python3
"""What the logs of a real car say, and how to make the VM use it.

The firmware's micom daemon logs every byte it exchanges with the microcontroller, and the home
application logs the CAN frames it receives (mcu/import_dlt.py, docs/NOTES.md "From the car's
logs").  A log export of a unit that ran in a car (engineering mode: System Log Copy) therefore
holds that car's answers.  This program reads the dltlog directories of such exports.

    tools/carlog.py profile <dltlog dir>… [--name NAME]
        Write a local profile of the car: config/profiles/NAME.conf (CAN type, UNECE, display
        type, vehicle, country) and config/profiles/NAME.json (a real reply of the microcontroller
        for the requests it answered, the requests it never answers).  NAME defaults to "car".
        PROFILE=NAME ./start.sh then starts a unit that is told what this car's unit was told.
    tools/carlog.py power <dltlog dir>…
        The power and car status events boot by boot, with their names: what the microcontroller
        reports when the car is unlocked, switched on, driven, switched off.
    tools/carlog.py sessions <dltlog dir>…
        The boots in the log: when, how long, how many events and CAN frames.
    tools/carlog.py session <dltlog dir>… --boot N [--out DIR]
        Write one boot as a recording: DIR/events.jsonl (what the microcontroller sent on its
        own: seconds since the first one, opcode, payload) and DIR/can.log (the CAN frames the
        home application logged: "<seconds> <id>#<data>").  DIR defaults to build/carlog/boot-N.
    sudo tools/carlog.py play DIR [--speed X] [--from S] [--to S] [--skip OP,OP…] [--no-can]
        Play a recording into the running unit (RUN=<dir> selects it): the events through the
        emulator's control socket, the frames over the CAN bridge, at the times they came.

Everything written stays local: config/profiles/ and build/ are ignored by git.  A car's log holds
identifiers of the car and of its owner (the VIN in event 834c, serial numbers, positions, phone
data); profiles and recordings are for the machine they were made on, not for a repository.

What it rests on.  Replies are matched to requests by the opcode (reply = request | 0x8000); the
profile takes the payload seen most often - for the car information (029a) and the boot info
(0201) the one seen most often with the car switched on, and when the log has no such boot info
it makes one up from the most frequent one and says so; the clock (0266) is left out, the
emulator computes it.  An Ask request (02xx) counts as never answered when it was sent five
times or more and no reply to it is in the log.  Times inside a boot are the unit's uptime, not
its clock, which reads 1970 until it is set.  The CAN frames are those the home
application chose to log, not everything that was on the bus; frames the unit sent are not among
them (they are in the microcontroller traffic, opcode 0400).  A recording that runs into the
car being switched off plays that too: the unit is then asked to go to sleep.

Exit status: 0; 1 when the log holds no microcontroller traffic or a file cannot be used.
"""
import collections
import json
import os
import re
import socket
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.dont_write_bytecode = True
sys.path[:0] = [HERE, os.path.join(ROOT, "mcu")]
import bootinfo                     # noqa: E402  (the boot info's known positions)
import import_dlt                   # noqa: E402  (the log reader, the frame assembler)

# The types of the car status event 8390, as the launcher names them in its log (matched in the
# owner's car: each name against the event that came just before the line)
CAR_STATUS = {0x00: "ACC", 0x01: "IGN1", 0x02: "ALT", 0x03: "ILL", 0x05: "CamPower", 0x07: "AutoLight",
              0x0b: "ParkingBrake", 0x0c: "P-Position", 0x0f: "RearGear", 0x11: "DoorOpen", 0x14: "IGN3"}
# The bits of the power condition event 8340 that follow one of those states in every sample
POWER_BITS = {0x01: "ACC", 0x02: "IGN1", 0x20: "IGN3"}
POWER_OPS = ("8340", "8390", "8394", "8395", "839b", "014f")
RE_CAN = re.compile(r"CAN ID: 0x([0-9a-fA-F]+), Data length: (\d+), Data: ((?:[0-9a-fA-F]{2} ?)*)")
RE_UNECE = re.compile(rb" -un:(\d)\b")
DEFAULTS = {"CAN_TYPE": 0, "UNECE": 1, "MICOM_CAR_TYPE": 38, "MICOM_COUNTRY": 5, "MICOM_LCD_TYPE": 3}


class Failed(Exception):
    pass


def read(paths, can=False):
    """(records, CAN frames): the microcontroller frames of the logs as mcu/import_dlt.py gives them,
    each with "up", the unit's uptime in seconds when it was logged, and - when asked for - the
    frames the home application logged as (uptime, boot, id, data hex).  The uptime is the time
    to go by inside a boot: the unit's clock reads 1970 until it is set and can be set back."""
    files = import_dlt.expand(paths)
    if not files:
        raise Failed("no .dlt file in %s" % " ".join(paths))
    asm = {"rx": import_dlt.Assembler(), "tx": import_dlt.Assembler()}
    recs, frames, boot, last, up = [], [], 1, None, 0.0
    for f in files:
        for t, uptime, apid, ctid, text in import_dlt.messages(f):
            if uptime is not None:              # the boot count of import_dlt.chunks
                if last is not None and uptime + 100000 < last:
                    boot += 1
                    for a in asm.values():
                        a.flush()
                last, up = uptime, uptime / 10000.0
            if ctid == import_dlt.CONTEXT:
                m = import_dlt.RE_DATA.search(text)
                data = bytes.fromhex(m.group(3).replace(" ", "")) if m else b""
                if data:
                    direction = import_dlt.DIRECTION[m.group(1)]
                    for op, payload in asm[direction].feed(data):
                        recs.append({"t": round(t, 6), "up": up, "boot": boot, "dir": direction, "op": "%04x" % op,
                                     "len": len(payload), "data": payload.hex()})
            elif can and apid == "APPH" and "debugCANFrame" in text:
                c = RE_CAN.search(text)
                data = c.group(3).replace(" ", "").lower() if c else ""
                if c and int(c.group(2)) * 2 == len(data) <= 16:        # as logged, and a frame the bus can carry
                    frames.append((up, boot, int(c.group(1), 16), data))
    if not recs:
        raise Failed("no microcontroller traffic in %d file%s" % (len(files), "" if len(files) == 1 else "s"))
    return recs, frames


def replies_of(recs):
    """({request opcode: Counter of reply payloads}, [requests never answered])."""
    asked = collections.Counter(r["op"] for r in recs if r["dir"] == "rx")
    got = collections.defaultdict(collections.Counter)
    for r in recs:
        if r["dir"] == "tx":
            q = "%04x" % (int(r["op"], 16) & 0x7FFF)
            if q in asked and int(r["op"], 16) & 0x8000:
                got[q][r["data"]] += 1
    never = sorted(op for op, n in asked.items() if n >= 5 and op not in got and op.startswith("02"))
    return got, never


def events_of(recs):
    """The frames the microcontroller sent on its own (no request with that number in the log)."""
    asked = {r["op"] for r in recs if r["dir"] == "rx"}
    return [r for r in recs if r["dir"] == "tx" and "%04x" % (int(r["op"], 16) & 0x7FFF) not in asked]


def spaced(hexdata):
    return " ".join(hexdata[i:i + 2] for i in range(0, len(hexdata), 2))


# ---- profile -----------------------------------------------------------------------------------
def unece_of(paths):
    """What the applications were started with (-un:N), from the bytes of the log; None: not found."""
    seen = collections.Counter()
    for f in import_dlt.expand(paths):
        with open(f, "rb") as fh:
            seen.update(RE_UNECE.findall(fh.read()))
        if sum(seen.values()) >= 3:             # the applications are started with it once per boot
            break
    return int(seen.most_common(1)[0][0]) if seen else None


def profile(paths, name, out_dir=None):
    out_dir = out_dir or os.path.join(ROOT, "config", "profiles")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise Failed("a profile name is letters, digits, - and _")
    recs, _ = read(paths)
    got, never = replies_of(recs)
    replies = {op: c.most_common(1)[0][0] for op, c in sorted(got.items())}
    lines = []
    # The car information and the boot info as they are with the car switched on (ACC): that is
    # the state the VM's unit is in.  The boot info of a boot without ACC (the unit woken by a door
    # or for charging) says so in its power status, and the unit then keeps its screen dark.
    for op, at in (("029a", 0), ("0201", 13)):
        on = [(n, d) for d, n in got.get(op, {}).items() if len(d) > 2 * at and int(d[2 * at:2 * at + 2], 16) & 0x80]
        if on:
            replies[op] = max(on)[1]
        elif op == "0201" and op in replies and len(replies[op]) >= 30:     # made up from what is known, and said so
            b = bytearray(bytes.fromhex(replies[op]))
            b[1] = 0x03
            if "029a" in replies and int(replies["029a"][:2], 16) & 0x80:
                b[13:15] = bytes.fromhex(replies["029a"][:4])
            replies[op] = b.hex()
            lines.append("!! no boot info from a boot with the car switched on in this log: the profile has the "
                         "most frequent one with the power status set to 03 (and the car states of 029a)")
        elif op in replies:
            lines.append("!! no %s from a time with the car switched on in this log" % op)
    conf = {}
    boot = replies.get("0201")
    if boot:
        try:
            value = {row[0]: row[1] for row in bootinfo.decode(bytes.fromhex(boot))[0]}
        except ValueError as e:                 # not the 35 bytes this firmware's boot info has
            value = {}
            lines.append("!! the boot info in the log is not one this program can read (%s): CAN type and variant "
                         "stay as they are" % e)
        conf = {"CAN_TYPE": value.get("can_type"), "MICOM_CAR_TYPE": value.get("vehicle"),
                "MICOM_COUNTRY": value.get("country"), "MICOM_LCD_TYPE": value.get("display_type")}
    else:
        lines.append("no boot info (0201) in the log: CAN type and variant stay as they are")
    conf["UNECE"] = unece_of(paths)
    conf = {k: v for k, v in conf.items() if v is not None}
    os.makedirs(out_dir, exist_ok=True)
    replies.pop("0266", None)                   # the clock: the emulator computes it
    car = {"_comment": "The replies of one car's microcontroller, read from its log by tools/carlog.py "
                       "profile. Local: it holds values of that car. replies: request opcode -> the "
                       "payload seen most often; for the car information (029a) and the boot info (0201) "
                       "one from a time with the car switched on, and a boot info made up in two places "
                       "when the log has none such (the program says so). The clock (0266) is left out. "
                       "unanswered: Ask requests the microcontroller never answers.",
           "replies": {op: spaced(d) for op, d in replies.items()},
           "unanswered": never}
    with open(os.path.join(out_dir, name + ".json"), "w") as f:
        json.dump(car, f, indent=1)
        f.write("\n")
    with open(os.path.join(out_dir, name + ".conf"), "w") as f:
        f.write("# Unit profile written by tools/carlog.py profile: what the unit of one car was told.\n"
                "# PROFILE=%s ./start.sh uses it; a value given on the command line still wins.\n" % name)
        for k, v in conf.items():
            f.write("%s=${%s:-%d}\n" % (k, k, v))
        f.write('MCU_CAR="${MCU_CAR-$ROOT/config/profiles/%s.json}"\n' % name)
    lines.append("%d boots, %d frames; %d requests with a real reply, %d never answered (%s)" % (
        len({r["boot"] for r in recs}), len(recs), len(replies), len(never), " ".join(never) or "-"))
    for k, v in conf.items():
        lines.append("%-15s %-4d %s" % (k, v, "" if DEFAULTS.get(k) == v else "(default: %s)" % DEFAULTS.get(k)))
    lines.append("written: %s.conf and %s.json in %s" % (name, name, out_dir))
    lines.append("use:     PROFILE=%s ./start.sh   (with UNECE changed this is another unit state)" % name)
    return lines


# ---- power -------------------------------------------------------------------------------------
def power_text(rec):
    op, d = rec["op"], bytes.fromhex(rec["data"])
    if op == "8340" and d:
        known = [n for bit, n in POWER_BITS.items() if d[0] & bit]
        rest = d[0] & ~sum(POWER_BITS)
        return "power condition %02x  %s%s" % (d[0], " ".join(known) or "off", "  +%02x" % rest if rest else "")
    if op == "8390" and len(d) == 2:
        return "car status      %s = %d" % (CAR_STATUS.get(d[0], "type %02x" % d[0]), d[1])
    if op == "014f":
        return "the unit asks for the power condition"
    return {"8394": "sleep request", "839b": "CAN sleep", "8395": "power key %s" % rec["data"]}.get(op, op)


def power(paths):
    recs, _ = read(paths)
    first, clock = {}, {}                       # per boot: its first uptime, its first time by a set clock
    for r in recs:
        first.setdefault(r["boot"], r["up"])
        if r["t"] > 1e9:
            clock.setdefault(r["boot"], r["t"])
    out, boot, last = [], None, None
    for r in recs:
        if r["op"] not in POWER_OPS or (r["dir"] == "rx") != (r["op"] == "014f"):
            continue
        if r["boot"] != boot:
            boot, last = r["boot"], None
            when = clock.get(boot)
            out.append("boot %d  (%s)" % (boot, time.strftime("%Y-%m-%d %H:%M", time.gmtime(when)) if when else "no time"))
        text = power_text(r)
        if text == last:                        # the same line again says nothing new
            continue
        last = text
        out.append("  %8.1f  %s" % (r["up"] - first[boot], text))
    return out


# ---- sessions ----------------------------------------------------------------------------------
def boots(recs, frames):
    rows = []
    for b in sorted({r["boot"] for r in recs}):
        mine = [r for r in recs if r["boot"] == b]
        clock = [r["t"] for r in mine if r["t"] > 1e9]          # before the clock is set it reads 1970
        ev = events_of(mine)
        rows.append({"boot": b, "start": clock[0] if clock else None, "seconds": mine[-1]["up"] - mine[0]["up"],
                     "events": len(ev), "can": sum(1 for f in frames if f[1] == b),
                     "driven": any(r["op"] == "8393" and r["data"] not in ("000000", "") for r in ev)})
    return rows


def sessions(paths):
    recs, frames = read(paths, can=True)
    out = ["boot  start (the unit's clock)  minutes  events  CAN frames"]
    for r in boots(recs, frames):
        out.append("%4d  %-22s %8.1f %7d %11d%s" % (
            r["boot"], time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r["start"])) if r["start"] else "-",
            r["seconds"] / 60, r["events"], r["can"], "   speed above 0" if r["driven"] else ""))
    return out


def session(paths, boot, out_dir):
    recs, frames = read(paths, can=True)
    if boot not in {r["boot"] for r in recs}:
        raise Failed("no boot %d in the log (tools/carlog.py sessions lists them)" % boot)
    ev = [r for r in events_of(recs) if r["boot"] == boot]
    if not ev:
        raise Failed("in boot %d the microcontroller sent nothing on its own: nothing to record" % boot)
    up0 = ev[0]["up"]                           # times by the uptime: the clock may be unset, or set back
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "events.jsonl"), "w") as f:
        for r in ev:
            f.write(json.dumps({"t": round(r["up"] - up0, 3), "op": r["op"], "data": r["data"]}) + "\n")
    mine = [(up - up0, i, d) for up, b, i, d in frames if b == boot and up >= up0]
    with open(os.path.join(out_dir, "can.log"), "w") as f:
        f.write("# frames the home application logged in boot %d; tools/carlog.py play, tools/canbridge.py play\n" % boot)
        for t, i, d in mine:
            f.write("%.3f %03x#%s\n" % (t, i, d))
    return ["boot %d: %d events, %d CAN frames, %.1f minutes -> %s" % (
        boot, len(ev), len(mine), (ev[-1]["up"] - up0) / 60, out_dir),
        "play:   sudo RUN=<dir> tools/carlog.py play %s" % out_dir]


# ---- play --------------------------------------------------------------------------------------
def recording(d):
    """[(seconds, "mcu" | "can", text)] of a recording directory, in the order of the times."""
    items = []
    try:
        with open(os.path.join(d, "events.jsonl")) as f:
            for line in f:
                r = json.loads(line)
                items.append((float(r["t"]), "mcu", "%s %s" % (r["op"], r["data"])))
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Failed("%s: no usable events.jsonl (%s)" % (d, e))
    try:
        with open(os.path.join(d, "can.log")) as f:
            for n, line in enumerate(f, 1):
                w = line.split()
                if not w or line.startswith("#"):
                    continue
                if len(w) != 2 or not re.fullmatch(r"[0-9a-fA-F]{1,8}#(?:[0-9a-fA-F]{2}){0,8}", w[1]):
                    raise Failed("%s/can.log, line %d: not \"<seconds> <id>#<data>\"" % (d, n))
                try:
                    items.append((float(w[0]), "can", w[1]))
                except ValueError:
                    raise Failed("%s/can.log, line %d: not \"<seconds> <id>#<data>\"" % (d, n))
    except OSError:
        pass                                    # a recording without CAN frames
    return sorted(items, key=lambda x: x[0])


def ctl(path, command):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(5)
    try:
        s.connect(path)
        s.sendall(command.encode())
        s.shutdown(socket.SHUT_WR)
        out = b""
        while d := s.recv(65536):
            out += d
        return out.decode(errors="replace").strip()
    finally:
        s.close()


def play(d, run, speed=1.0, start=0.0, end=None, skip=(), can=True, sleep=time.sleep, clock=time.time,
         send_mcu=None, send_can=None, report=None):
    items = [x for x in recording(d) if x[0] >= start and (end is None or x[0] <= end)
             and not (x[1] == "mcu" and x[2][:4] in skip) and (can or x[1] != "can")]
    if not items:
        raise Failed("nothing to play in %s between these times" % d)
    bus = None
    if send_mcu is None:
        ctl_path = os.path.join(run, "mcu-ctl.sock")

        def send_mcu(text):
            try:
                answer = ctl(ctl_path, "send " + text)
            except PermissionError:
                raise Failed("%s belongs to root: sudo tools/carlog.py play ..." % ctl_path)
            except OSError as e:
                raise Failed("the emulator's control socket does not answer (%s): is the unit still running?" % e)
            if answer != "ok":
                raise Failed("the emulator answered: %s" % answer)
    if send_can is None and any(x[1] == "can" for x in items):
        import canbridge
        try:
            bus = canbridge.bus(run)
        except canbridge.NoBus as e:
            raise Failed(str(e))

        def send_can(text):
            try:                                # the bus passes on what others send: read it away, or the
                while bus.recv(65536, socket.MSG_DONTWAIT):     # bridge drops a client that does not read
                    pass
            except (BlockingIOError, InterruptedError):
                pass
            bus.sendall((text + "\n").encode())
    sent = collections.Counter()
    t_first, began, told = items[0][0], clock(), clock()
    try:
        for t, kind, text in items:
            wait = began + (t - t_first) / speed - clock()
            if wait > 0:
                sleep(wait)
            (send_mcu if kind == "mcu" else send_can)(text)
            sent[kind] += 1
            if report and clock() - told >= 30:
                told = clock()
                report("%.0f s of the recording played: %d events, %d CAN frames" % (t - t_first, sent["mcu"], sent["can"]))
    except OSError as e:
        raise Failed("the unit is gone (%s) after %d events and %d CAN frames" % (e, sent["mcu"], sent["can"]))
    finally:
        if bus is not None:
            bus.close()
    return ["played %.0f s: %d events, %d CAN frames" % (items[-1][0] - t_first, sent["mcu"], sent["can"])]


# ---- the program -------------------------------------------------------------------------------
def main(argv):
    args = list(argv)
    cmd = args.pop(0) if args else None
    opts, paths = {}, []
    takes = {"--name": str, "--boot": int, "--out": str, "--speed": float, "--from": float, "--to": float, "--skip": str}
    try:
        while args:
            a = args.pop(0)
            if a in takes and args:
                opts[a] = takes[a](args.pop(0))
            elif a == "--no-can":
                opts[a] = True
            elif a.startswith("-"):
                raise ValueError(a)
            else:
                paths.append(a)
        allowed = {"profile": {"--name"}, "power": set(), "sessions": set(), "session": {"--boot", "--out"},
                   "play": {"--speed", "--from", "--to", "--skip", "--no-can"}}
        if cmd not in allowed or not paths or set(opts) - allowed[cmd]:
            raise ValueError("command")
        if cmd == "session" and "--boot" not in opts or cmd == "play" and len(paths) != 1:
            raise ValueError("arguments")
        if opts.get("--speed", 1.0) <= 0:
            raise ValueError("--speed")
    except ValueError:
        sys.stderr.write(__doc__.split("\n\n")[2] + "\n(the head of tools/carlog.py says more)\n")
        return 1
    try:
        if cmd == "profile":
            out = profile(paths, opts.get("--name", "car"))
        elif cmd == "power":
            out = power(paths)
        elif cmd == "sessions":
            out = sessions(paths)
        elif cmd == "session":
            out = session(paths, opts["--boot"], opts.get("--out") or os.path.join(ROOT, "build", "carlog", "boot-%d" % opts["--boot"]))
        else:
            run = os.path.realpath(os.environ.get("RUN") or os.path.join(ROOT, "run"))
            if not os.path.exists(os.path.join(run, "mcu-ctl.sock")):
                raise Failed("no unit is running in %s" % run)
            out = play(paths[0], run, speed=opts.get("--speed", 1.0), start=opts.get("--from", 0.0), end=opts.get("--to"),
                       skip=tuple(x.strip().lower() for x in opts.get("--skip", "").split(",") if x.strip()),
                       can=not opts.get("--no-can"), report=lambda text: sys.stderr.write(text + "\n"))
    except (Failed, OSError) as e:
        sys.stderr.write("!! %s\n" % e)
        return 1
    except KeyboardInterrupt:
        return 1
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
