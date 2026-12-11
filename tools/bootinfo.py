#!/usr/bin/env python3
"""The microcontroller's boot info (reply to 0201 AskSysBootinfo, 35 bytes of variant coding):
show what the known positions hold, change them, and compare them with config/unit.conf.

    tools/bootinfo.py                          decode the boot info the emulator is shipped with
    tools/bootinfo.py decode <hex bytes…>      decode another one
    tools/bootinfo.py set <name>=<value>… [--base <hex bytes…>]
                                               print the boot info with these fields changed
    tools/bootinfo.py check                    do the shipped boot info and the kernel parameters
                                               in config/unit.conf describe the same unit?

A changed boot info is tried in a running unit with
    tools/mcuctl.sh reply 0201 $(tools/bootinfo.py set country=5 language=10)
(then reset the unit: the launcher asks once per boot); "tools/mcuctl.sh unset 0201" ends it.
Such an override is sent as it is: the emulator's own handling of the language and of CAN_TYPE
does not apply to it.

The positions were found by answering 0201 with patterns in which every byte differs and reading
what the launcher passed to the applications (docs/NOTES.md, "Boot info (0201): positions
checked").  "established" means the value followed the byte in two different patterns;
"inferred" that it was seen in one, or read from the firmware without being changed.  The bytes
no field covers are shown as they are; what they mean is not known.

Exit status: 0; 1 for a wrong argument, a value that does not fit its field, or (check) a
difference.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LENGTH = 35

# name, first byte, bytes, mask (None: whole bytes), shift applied to the masked value, status, what
FIELDS = (
    ("booting_type",   0, 1, None, 0, "established", "booting type in the home application's log"),
    ("power_status",   1, 1, None, 0, "established", "power status: 02 = the unit boots with a dark screen (a boot without ACC), 03 or 00 = screen on"),
    ("buyer",          2, 1, 0x07, 0, "established", "-by: of the applications; bit 3 is not part of it, the upper end is inferred"),
    ("eco",            2, 1, 0x78, 0, "established", "-et:, passed on as the masked value (0x08 is 8); bits 3 and 5 were set here, bit 7 is not part of it"),
    ("vehicle",        3, 1, None, 0, "established", "-vv: vehicle variant (38 = IONIQ 5)"),
    ("country",        4, 1, None, 0, "established", "-cv:"),
    ("system_variant", 5, 4, None, 0, "established", "-sv:, 32 bits big-endian"),
    ("language_9",     9, 1, None, 0, "inferred",    "set to the language by the emulator (earlier VM's values); no reader seen"),
    ("display_type",  12, 1, None, 0, "established", "-dt:"),
    ("car_states",    13, 2, None, 0, "inferred",    "the car's states at boot, as bytes 0-1 of the reply to 029a"),
    ("language",      26, 1, None, 0, "established", "-l:"),
    ("ecall",         27, 1, None, 0, "inferred",    "eCall status in the clock application's log (one pattern)"),
    ("time_format",   29, 1, None, 0, "established", "time format in the home and clock applications' log"),
    ("can_type",      32, 1, 0xC0, 6, "established", "vehicle network generation: 0 CAN 2, 1 CAN 3 low, 2 CAN 3 high, 3 extended"),
    ("product_number", 34, 1, None, 0, "established", "-pi:"),
)
NAMES = tuple(f[0] for f in FIELDS)
# kernel parameter (micom.<name> in config/unit.conf) -> the boot info field that must agree with it
UNIT_CONF = (("car_type", "vehicle"), ("country", "country"), ("lcd_type", "display_type"))


def parse_hex(words):
    """The bytes of "00 01 0a" / "00010a" / several such arguments; ValueError when it is not hex."""
    s = "".join(words).replace(" ", "")
    if not s or len(s) % 2 or not re.fullmatch(r"[0-9a-fA-F]+", s):
        raise ValueError("not hex bytes: %s" % " ".join(words))
    return bytes.fromhex(s)


def shipped(root=ROOT):
    """The boot info the emulator answers with: mcu/protocol.json when it has one, else mcu/rules.json."""
    for name, path in (("protocol.json", ("requests", "0201", "reply")), ("rules.json", ("replies", "0201"))):
        try:
            with open(os.path.join(root, "mcu", name)) as f:
                j = json.load(f)
            for k in path:
                j = j[k]
            return parse_hex([j])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    raise ValueError("no boot info found in mcu/protocol.json or mcu/rules.json")


def get(data, field):
    _, at, size, mask, shift, _, _ = field
    v = int.from_bytes(data[at:at + size], "big")
    return v if mask is None else (v & mask) >> shift


def limit(field):
    """The largest value the field can hold, and the step between values it can hold."""
    _, _, size, mask, shift, _, _ = field
    if mask is None:
        return (1 << (8 * size)) - 1, 1
    low = mask & -mask                       # the lowest bit of the mask
    return mask >> shift, max(1, low >> shift)


def decode(data):
    """[(name, value, status, what)] for the known positions, and [(offset, byte)] for the rest."""
    if len(data) != LENGTH:
        raise ValueError("a boot info has %d bytes, not %d" % (LENGTH, len(data)))
    covered = set()
    for _, at, size, _, _, _, _ in FIELDS:
        covered.update(range(at, at + size))
    return ([(f[0], get(data, f), f[5], f[6]) for f in FIELDS],
            [(i, data[i]) for i in range(LENGTH) if i not in covered])


def encode(data, values):
    """data with the fields in values ({name: int}) changed; ValueError for an unknown name or a
    value the field cannot hold."""
    if len(data) != LENGTH:
        raise ValueError("a boot info has %d bytes, not %d" % (LENGTH, len(data)))
    out = bytearray(data)
    for name, v in values.items():
        if name not in NAMES:
            raise ValueError("no field %s (fields: %s)" % (name, " ".join(NAMES)))
        f = FIELDS[NAMES.index(name)]
        _, at, size, mask, shift, _, _ = f
        top, step = limit(f)
        if not 0 <= v <= top or v % step:
            raise ValueError("%s=%d does not fit: 0 to %d%s" % (name, v, top, " in steps of %d" % step if step > 1 else ""))
        if mask is None:
            out[at:at + size] = v.to_bytes(size, "big")
        else:
            out[at] = (out[at] & ~mask & 0xFF) | ((v << shift) & mask)
    return bytes(out)


def unit_conf(path):
    """{name: int} of the micom.<name>=<number> kernel parameters in config/unit.conf's MICOM_PARAMS."""
    with open(path) as f:
        for line in f:
            if line.startswith("MICOM_PARAMS="):
                return {m.group(1): int(m.group(2)) for m in re.finditer(r"micom\.(\w+)=(?:\$\{\w+:-)?(\d+)", line)}     # a number, or ${NAME:-number}: the default
    raise ValueError("no MICOM_PARAMS line in %s" % path)


def check(data, conf):
    """(lines to print, number of differences) of the comparison with the kernel parameters."""
    lines, bad = [], 0
    for param, name in UNIT_CONF:
        v = get(data, FIELDS[NAMES.index(name)])
        if param not in conf:
            lines.append("?   micom.%s is not set in config/unit.conf; boot info %s = %d" % (param, name, v))
        elif conf[param] == v:
            lines.append("ok  micom.%s = %d = boot info %s" % (param, v, name))
        else:
            bad += 1
            lines.append("!!  micom.%s = %d, but boot info %s = %d" % (param, conf[param], name, v))
    rest = [p for p in sorted(conf) if p not in dict(UNIT_CONF)]
    if rest:
        lines.append("not compared (no established counterpart in the boot info): " +
                     " ".join("micom.%s=%d" % (p, conf[p]) for p in rest))
    return lines, bad


def show(data):
    fields, rest = decode(data)
    out = [" ".join("%02x" % b for b in data)]
    for name, v, status, what in fields:
        f = FIELDS[NAMES.index(name)]
        where = "byte %d" % f[1] if f[2] == 1 else "bytes %d-%d" % (f[1], f[1] + f[2] - 1)
        if f[3] is not None:
            where += " & 0x%02x" % f[3]
        out.append("%-15s %-12s %-16s %-11s %s" % (name, v, where, status, what))
    out.append("not covered: " + " ".join("%d=%02x" % (i, b) for i, b in rest if b) +
               " (the other %d bytes are 00)" % sum(1 for _, b in rest if not b))
    return out


def main(argv):
    try:
        if not argv:
            print("\n".join(show(shipped())))
        elif argv[0] == "decode" and len(argv) > 1:
            print("\n".join(show(parse_hex(argv[1:]))))
        elif argv[0] == "set" and len(argv) > 1:
            args, base = argv[1:], None
            if "--base" in args:
                i = args.index("--base")
                args, base = args[:i], parse_hex(args[i + 1:])
            values = {}
            for a in args:
                name, eq, v = a.partition("=")
                if not eq or not re.fullmatch(r"\d+|0x[0-9a-fA-F]+", v):
                    raise ValueError("not <name>=<number>: %s" % a)
                values[name] = int(v, 0)
            if not values:
                raise ValueError("nothing to set")
            print(" ".join("%02x" % b for b in encode(base if base is not None else shipped(), values)))
        elif argv == ["check"]:
            lines, bad = check(shipped(), unit_conf(os.path.join(ROOT, "config", "unit.conf")))
            print("\n".join(lines))
            return 1 if bad else 0
        else:
            sys.stderr.write(__doc__.split("\n\n")[1] + "\n")
            return 1
    except (ValueError, OSError) as e:
        sys.stderr.write("!! %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
