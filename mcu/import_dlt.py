#!/usr/bin/env python3
"""Recover the microcontroller traffic from the firmware's own log.

The firmware's micom daemon logs every byte it writes to and reads from the microcontroller's
UART (DLT context "MMUS": "WRITE Data( n ) aa 02 01 …", "READ Data( n ) …").
In the VM these lines were compared with the emulator's trace for a whole boot: the written
frames are there one per line and complete, the read bytes are there in the pieces the daemon
read them in, also complete (docs/NOTES.md, "The firmware's log holds the complete wire
traffic").  So the log of a unit that ran in a car holds what that car's microcontroller
answered - boot info, ignition bits, CAN type and everything else the emulator has to guess -
without a tap on the wire.  This program reads such a log.

    mcu/import_dlt.py <file or directory>… [--out FILE] [--op OPCODE]… [--all]

    <file>       a DLT offline trace file (*.dlt, as in /log_data/dltlog of the unit) or the text
                 that "dlt-convert -a" prints for such files; a directory stands for the *.dlt
                 files in it, in the order of their names
    --out FILE   write the frames as JSON lines in the format of the emulator's trace
                 (mcu.trace.jsonl: t, boot, dir "rx" head unit -> micom / "tx", op, name, len, data)
    --op OPCODE  print every different payload seen for this opcode, in full (a reply is named by
                 its request: 0201 shows what was sent as 8201; an event by its own number)
    --all        list the requests and events too, not only the replies

Without --op it prints what was found: frames per direction, boots, and per reply opcode how
often it was seen, how many different payloads, and the most frequent one.

What it rests on.  Times are the unit's clock as the log has it.  A new boot is counted when the
log's uptime stamp falls back.  Bytes are put together to frames by the wire format (AA, opcode,
length, data, XOR of everything before); bytes that do not make a frame are skipped and counted -
a log that starts or ends inside a frame, or a file that is missing in between, gives some.
Nothing here is specific to the VM: the frames in a log are the frames on the wire, whoever sat
at the other end of it.

Exit status: 0; 1 when a file cannot be read or holds no micom traffic.
"""
import calendar
import collections
import json
import os
import re
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CONTEXT = "MMUS"                     # the micom daemon's DLT context
RE_DATA = re.compile(r"\b(WRITE|READ) Data\( *(\d+) *\)((?: [0-9a-fA-F]{2})*)")
RE_TEXT = re.compile(r"^\d+ (\d{4})/(\d\d)/(\d\d) (\d\d):(\d\d):(\d\d)\.(\d+) +(\d+) +\d+ +\S+ +(\S+) +(\S+) ")
DIRECTION = {"WRITE": "rx", "READ": "tx"}        # as the emulator's trace names them: rx = head unit -> micom


# ---- reading the log ---------------------------------------------------------------------------
def dlt_messages(data):
    """(time, uptime in 0.1 ms or None, application, context, text) for the verbose messages of a
    DLT storage file's bytes.  What is not a message followed by another one (or by the end of the
    file) is skipped to the next storage header."""
    pos, n = 0, len(data)
    while True:
        pos = data.find(b"DLT\x01", pos)
        if pos < 0 or pos + 20 > n:
            return
        secs, usecs = struct.unpack_from("<Ii", data, pos + 4)
        htyp = data[pos + 16]
        length = struct.unpack_from(">H", data, pos + 18)[0]
        start, end = pos + 16, pos + 16 + length
        # a message a reset cut off declares more than it has: its end then lies inside what follows
        if length < 4 or end > n or (end < n and data[end:end + 4] != b"DLT\x01"):
            pos += 4
            continue
        p = start + 4
        if htyp & 0x04:
            p += 4                                   # ECU id
        if htyp & 0x08:
            p += 4                                   # session id
        uptime = None
        if htyp & 0x10:
            if p + 4 > end:
                pos += 4
                continue
            uptime = struct.unpack_from(">I", data, p)[0]
            p += 4
        pos = end
        if not htyp & 0x01 or p + 10 > end:          # no extended header: no application, no arguments
            continue
        msin, noar = data[p], data[p + 1]
        apid = data[p + 2:p + 6].rstrip(b"\0").decode("latin-1")
        ctid = data[p + 6:p + 10].rstrip(b"\0").decode("latin-1")
        if not msin & 0x01:                          # not verbose: the payload is not self-describing
            continue
        text = arguments(data[p + 10:end], noar, ">" if htyp & 0x02 else "<")
        if text is not None:
            yield secs + usecs / 1e6, uptime, apid, ctid, text


def arguments(payload, count, endian):
    """The arguments of a verbose message as dlt-convert -a prints them (joined by spaces; raw
    data as hex bytes); None when the payload does not parse."""
    out, p = [], 0
    try:
        for _ in range(count):
            info = struct.unpack_from(endian + "I", payload, p)[0]
            p += 4
            size = {1: 1, 2: 2, 3: 4, 4: 8, 5: 16}.get(info & 0x0F, 0)
            if info & 0x800:                         # a name (and unit) precede the value
                return None
            if info & 0x200 or info & 0x400:         # string / raw data: 16-bit length, then the bytes
                n = struct.unpack_from(endian + "H", payload, p)[0]
                p += 2
                raw = payload[p:p + n]
                if len(raw) != n:
                    return None
                p += n
                out.append(raw.rstrip(b"\0").decode("latin-1") if info & 0x200 else " ".join("%02x" % b for b in raw))
            elif info & 0x10:
                out.append(str(payload[p])); p += 1
            elif info & (0x20 | 0x40) and size in (1, 2, 4, 8):
                fmt = {1: "b", 2: "h", 4: "i", 8: "q"}[size]
                out.append(str(struct.unpack_from(endian + (fmt if info & 0x20 else fmt.upper()), payload, p)[0]))
                p += size
            elif info & 0x80 and size in (4, 8):
                out.append(str(struct.unpack_from(endian + ("f" if size == 4 else "d"), payload, p)[0]))
                p += size
            else:
                return None
    except (struct.error, IndexError):
        return None
    return " ".join(out)


def text_messages(lines):
    """The same tuples from the lines dlt-convert -a prints."""
    for line in lines:
        m = RE_TEXT.match(line)
        if not m:
            continue
        y, mo, d, h, mi, s, frac, ticks, apid, ctid = m.groups()
        t = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(s))) + float("0." + frac)
        yield t, int(ticks), apid, ctid, line[m.end():]


def messages(path):
    with open(path, "rb") as f:
        data = f.read()
    if data.startswith(b"DLT\x01") or b"DLT\x01" in data[:4096]:
        return dlt_messages(data)
    return text_messages(data.decode("utf-8", "replace").splitlines())


def chunks(msgs):
    """(time, boot, direction, bytes) for the micom daemon's WRITE/READ lines.  boot counts from 1
    and goes up when the uptime stamp falls back by more than ten seconds."""
    boot, last = 1, None
    for t, uptime, _apid, ctid, text in msgs:
        if uptime is not None:
            if last is not None and uptime + 100000 < last:
                boot += 1
            last = uptime
        if ctid != CONTEXT:
            continue
        m = RE_DATA.search(text)
        if not m:
            continue
        data = bytes.fromhex(m.group(3).replace(" ", ""))
        if data:
            yield t, boot, DIRECTION[m.group(1)], data


# ---- frames ------------------------------------------------------------------------------------
class Assembler:
    """Puts the bytes of one direction together to frames (AA op_hi op_lo len data xor)."""
    def __init__(self):
        self.buf = bytearray()
        self.skipped = 0

    def feed(self, data):
        """The complete frames now in the buffer, as (opcode, payload)."""
        self.buf += data
        out = []
        while True:
            i = self.buf.find(0xAA)
            if i < 0:
                self.skipped += len(self.buf)
                self.buf.clear()
                break
            if i:
                self.skipped += i
                del self.buf[:i]
            if len(self.buf) < 4 or len(self.buf) < self.buf[3] + 5:
                break                                # the rest of the frame is in a later piece
            n = self.buf[3] + 5
            x = 0
            for b in self.buf[:n - 1]:
                x ^= b
            if x != self.buf[n - 1]:
                self.skipped += 1                    # not a frame start: try from the next byte
                del self.buf[:1]
                continue
            out.append(((self.buf[1] << 8) | self.buf[2], bytes(self.buf[4:n - 1])))
            del self.buf[:n]
        return out

    def flush(self):
        """A boot ends: what is left cannot be completed any more."""
        self.skipped += len(self.buf)
        self.buf.clear()


def frames(chunk_iter):
    """(records, bytes skipped per direction): one record per frame, in the trace's format."""
    asm = {"rx": Assembler(), "tx": Assembler()}
    out, boot_now = [], None
    for t, boot, direction, data in chunk_iter:
        if boot != boot_now:
            for a in asm.values():
                a.flush()
            boot_now = boot
        for op, payload in asm[direction].feed(data):
            out.append({"t": round(t, 6), "boot": boot, "dir": direction, "op": "%04x" % op,
                        "len": len(payload), "data": payload.hex()})
    for a in asm.values():
        a.flush()
    return out, {d: a.skipped for d, a in asm.items()}


def names():
    out = {}
    for f in ("opcodes.json", "events.json"):
        try:
            with open(os.path.join(HERE, f)) as fh:
                out.update({k.lower(): v for k, v in json.load(fh).items() if isinstance(v, str)})
        except (OSError, ValueError):
            pass
    return out


def name_of(op, table):
    """The name of an opcode; a reply (bit 15 set, no name of its own) gets its request's."""
    if op in table:
        return table[op]
    return table.get("%04x" % (int(op, 16) & 0x7FFF), "")


def kind(rec, table):
    """"request", "reply" or "event"."""
    if rec["dir"] == "rx":
        return "request"
    return "event" if rec["op"] in table else "reply"


# ---- the program -------------------------------------------------------------------------------
def expand(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += [os.path.join(p, f) for f in sorted(os.listdir(p)) if f.endswith(".dlt")]
        else:
            out.append(p)
    return out


def all_chunks(files):
    """The chunks of all files as one log: the boot count runs on across the files."""
    def msgs():
        for f in files:
            yield from messages(f)
    return chunks(msgs())


def summary(recs, skipped, table, everything=False):
    lines = []
    boots = sorted({r["boot"] for r in recs})
    per = collections.Counter(r["dir"] for r in recs)
    lines.append("%d frames head unit -> micom, %d micom -> head unit, in %d boot%s; bytes skipped: %d / %d" % (
        per["rx"], per["tx"], len(boots), "" if len(boots) == 1 else "s", skipped["rx"], skipped["tx"]))
    if recs:
        lines.append("from %s to %s (the unit's clock)" % tuple(
            time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r["t"])) for r in (recs[0], recs[-1])))
    groups = collections.OrderedDict()
    for r in recs:
        k = kind(r, table)
        if k == "reply" or everything:
            groups.setdefault((k, r["op"]), collections.Counter())[r["data"]] += 1
    for want in ("reply", "request", "event"):
        rows = sorted((k for k in groups if k[0] == want), key=lambda k: k[1])
        if not rows:
            continue
        lines.append("")
        lines.append({"reply": "replies (named by their request)", "request": "requests", "event": "events"}[want]
                     + ": opcode, name, times seen, different payloads, the most frequent payload")
        for k in rows:
            c = groups[k]
            data, _ = c.most_common(1)[0]
            shown = " ".join(data[i:i + 2] for i in range(0, min(len(data), 48), 2)) + (" …" if len(data) > 48 else "")
            op = "%04x" % (int(k[1], 16) & 0x7FFF) if want == "reply" else k[1]
            lines.append("  %s %-34s %6d %4d  [%d] %s" % (op, name_of(k[1], table)[:34], sum(c.values()), len(c),
                                                        len(data) // 2, shown))
    return lines


def payloads(recs, op, table):
    """Every different payload of the opcode (replies are found under their request's number)."""
    want = {op, "%04x" % (int(op, 16) | 0x8000)}
    lines = []
    for direction, label in (("rx", "head unit -> micom"), ("tx", "micom -> head unit")):
        c = collections.Counter(r["data"] for r in recs if r["dir"] == direction
                                and r["op"] in ({op} if direction == "rx" else want))
        for data, n in c.most_common():
            lines.append("%s %s %s  x%d  [%d] %s" % (op, name_of(op, table), label, n, len(data) // 2,
                                                   " ".join(data[i:i + 2] for i in range(0, len(data), 2))))
    return lines or ["%s: not in this log" % op]


def main(argv):
    paths, out, ops, everything = [], None, [], False
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--out" and args:
            out = args.pop(0)
        elif a == "--op" and args and re.fullmatch(r"[0-9a-fA-F]{4}", args[0]):
            ops.append(args.pop(0).lower())
        elif a == "--all":
            everything = True
        elif a.startswith("-"):
            paths = []
            break
        else:
            paths.append(a)
    if not paths:
        sys.stderr.write(__doc__.split("\n\n")[2] + "\n(the head of mcu/import_dlt.py says more)\n")
        return 1
    try:
        files = expand(paths)
        recs, skipped = frames(all_chunks(files))
    except OSError as e:
        sys.stderr.write("!! %s\n" % e)
        return 1
    if not recs:
        sys.stderr.write("!! no micom traffic (context %s, WRITE/READ Data lines) in %d file%s\n" % (
            CONTEXT, len(files), "" if len(files) == 1 else "s"))
        return 1
    table = names()
    if out:
        try:
            with open(out, "w") as f:
                for r in recs:
                    f.write(json.dumps(dict(r, name=name_of(r["op"], table))) + "\n")
        except OSError as e:
            sys.stderr.write("!! %s\n" % e)
            return 1
    if ops:
        for op in ops:
            print("\n".join(payloads(recs, op, table)))
    else:
        print("\n".join(summary(recs, skipped, table, everything)))
    if out:
        print("-> %s (%d frames)" % (out, len(recs)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
