#!/usr/bin/env python3
"""Reply probing: which byte of a microcontroller reply ends up where in the firmware's own log.

For most Ask opcodes (0x02xx) the layout of the reply is not known and the emulator answers with a
placeholder.  This tool sets the reply of one or more opcodes to a pattern in which every byte has
a value of its own, resets the unit, collects what the firmware's applications logged in that boot
(DLT), and does the same again with other patterns.  A number in the log that shows, in every one
of these boots, the value the pattern had at one offset is where that byte is logged.  It is the
reply-side sibling of mcu/scan_events.py.

    RUN=run/<name> python3 mcu/probe_reply.py [--ops 0211,0290 | --placeholders] [--rounds N]
                       [--settle S] [--boot-timeout S] [--length N] [--values LO-HI] [--cap N] [--out DIR]
    python3 mcu/probe_reply.py --analyse DIR [--cap N]

    --ops A,B         the opcodes to probe (hex)
    --placeholders    all opcodes the emulator lists as answered by a placeholder right now (what
                      tools/mcuctl.sh placeholders prints); this is the default without --ops
    --rounds N        boots, one pattern each (default 3, at least 2)
    --settle S        seconds between the launcher's boot-complete and the collection (default 40)
    --boot-timeout S  how long boot-complete may take after the reset (default 180)
    --length N        length of the replies in bytes (default 64, the placeholder's)
    --values LO-HI    the byte values the patterns are made of (default 1-<length>)
    --cap N           a number that shows more than N different values in one boot is not looked at
                      (default 4)
    --out DIR         where the logs and the result go (default <run>/probe-<UTC time>/)
    --analyse DIR     no unit involved: analyse the rounds collected in DIR again
    RUN=<dir>         the run directory of the unit.  The repository's default run/ is refused: that
                      is the owner's unit, and every round resets it.

It runs as a normal user; tools/mcuctl.sh, tools/guest.sh and tools/pull.sh, which it calls, use
sudo themselves.  It needs a unit that is running in RUN and an emulator that knows "reset".

One round (numbered from 0):
    1. "reply <op> <pattern>" for every opcode.  One opcode: round 0 counts up from LO, round 1
       counts down from HI, later rounds are a shuffle seeded by the round number.  Several
       opcodes: every round is a shuffle seeded by opcode and round, so that no two opcodes carry
       the same pattern - a logged value could not be attributed to one of them otherwise.  The
       same arguments give the same patterns.  Where the range has enough values no value is
       used twice in a reply; a shuffle is drawn again (up to 200 times) until no byte has the
       value it had in the round before and, as far as that goes, in any earlier round.
    2. "reset", then wait until the emulator's trace shows the launcher's boot-complete (0191)
       of the new boot, then --settle seconds more.
    3. The unit converts the log files written in this boot (dlt-convert -a), keeps the lines that
       are not older than the boot and packs them; they arrive as <out>/round-<n>.txt.gz.
       <out>/round-<n>.json says which pattern each opcode had, how often it was asked in this
       boot (the emulator's trace) and when the boot began in the unit's time.
However the program ends (an error, Ctrl-C, SIGTERM, a closed terminal), the replies it set are
removed again with "unset"; a "!!" line says so if that fails.  A reply set by hand for a probed
opcode is gone then too.  The unit is left in its last probe boot: its applications have read a
pattern, so reset it before it is used for anything else.

The analysis (also on its own, with --analyse):
    A log line is taken as (application id, context id, text).  In the text, clock times
    (12:34:56 or 12:34:56.789) become "<time>", then every run of digits and every 0x… number is a
    field; the text with "#" for each field is the line's template.  Lines are grouped by
    application, context and template, and for every field the values of each round are kept (up
    to --cap, more than that and the field is dropped: a counter, a time stamp, an address).
    A field is looked at when its template occurs in every round, no round went over the cap, and
    it is not the same single value everywhere.
    For such a field every reading of every probed reply is tried: one byte at an offset (u8), two
    bytes as a 16-bit number (u16be, u16le), four as a 32-bit number (u32be, u32le).  A reading
    holds when the value it expects is among the field's values in EVERY round - and is not the
    same value in all of them: where the pattern did not change, a number that stayed what it
    was has followed nothing.  The offsets of a reply whose byte was the same in every round
    analysed are listed as "not tested" (a round that was left out, an odd number of values
    with two rounds, a range shorter than the reply).
    A line that carries a pattern as hex bytes - all of it, or its first 8 bytes at least, with or
    without separators or 0x - is reported as a consumer that logs the raw reply.
    The result is printed and written to <out>/result.json: per opcode the fields found, by offset,
    with the reading, the application and context id, the template with the field marked "<#>",
    and the values per round.  An opcode without any is listed with "no field found".  Two marks:
      ?   the field fits more than one reading, and is listed with each of them: one template may
          log several replies, or one of the fits is chance
      ~   a value expected in one round was also seen in a round that expected another one.  A
          number that takes a few values on its own (a state, a loop index) looks like that when
          the pattern happens to stay within them; a byte that is really shown only does so by
          coincidence.  Such a row is a hint, not a finding.

What it rests on, and what a row is worth:
    - The applications log what they parse.  A consumer that reads a byte and logs nothing is not
      seen: "no field found" does not say the reply is unused, and an offset without a row is not
      shown to be unused.
    - A value is attributed only when it follows the pattern in every round.  With two rounds a
      number that changes from boot to boot for a reason of its own can fit by chance; the result
      says how likely that is for the run at hand, and a third round makes it unlikely.  The more
      opcodes are probed at once, the more readings there are to fit by chance: what a run over
      all placeholders finds is best confirmed by probing that opcode alone.
    - A row gives the offset and the reading, checked against the running firmware by changing the
      byte.  That part is what docs/PLAN.md calls established once it has held in three rounds of
      a run that probed this opcode alone and is marked neither "?" nor "~".  Until then it is
      inferred: with two rounds, or with many opcodes in one run, a fit by chance is not rare
      enough (the result's "By chance" line gives the figure).  What the byte means is not checked
      by this at all: the words around the number are the firmware's, so a name taken from them
      is inferred.
    - Not found this way: bit fields and anything else that is computed from a byte before it is
      logged (a table index, a scaled or signed value, a state name); hex written without 0x; a
      byte whose consumer is not started in a boot without a car, or only acts on certain values;
      a number that one template logs for more replies or more often than --cap allows.
      A minus sign is not part of a number here.
    - The patterns are not valid replies.  An application may take another path with them than
      with real values, a boot may not complete at all (the round is then left out and reported),
      and probing many opcodes at once changes more of the boot than probing one.  Probing 0266
      (the clock) moves the times the collection goes by (inferred from mcu_emu.py, not tried).
    - The unit's clock is taken to run on across a reset: the lines of a boot are told from older
      ones by their time stamps.

The templates are the firmware's log text.  They are in <out>, which belongs under run/ and not
into the repository; this file and its tests carry none.

Exit status: 0; 2 when a round failed and the others were analysed; 1 when nothing was probed or
fewer than two rounds are there to analyse (what was collected stays in <out>), and for a refusal;
130 after Ctrl-C, 143 after SIGTERM, 129 after SIGHUP.
"""
import argparse
import gzip
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOLS = os.path.join(ROOT, "tools")
BUSYBOX = "/usr/src/vmkit/bin/busybox"      # in the unit
LOG_DIR = "/log_data/dltlog"                # in the unit: the firmware's log as files
BOOT_COMPLETE = "0191"                      # SetETCAppBootComplete, sent by the launcher
ROUNDS, SETTLE, BOOT_TIMEOUT, LENGTH = 3, 40.0, 180.0, 64
CAP = 4                                     # values kept per field and round
MAX_TEMPLATES = 200000                      # templates kept per round, so that memory stays bounded
ATTEMPTS = 200                              # shuffles tried for one pattern
DUMP_BYTES = 8                              # a raw dump is recognised by this many leading bytes
DUMP_LEAST = 4                              # replies shorter than this are not searched for as a dump
SAME_READING = 6                            # rows the table shows for one offset and reading
BIG = -1                                    # stands for every number that does not fit 32 bits
# the readings tried for a field: name, bytes, byte order
KINDS = (("u8", 1, "big"), ("u16be", 2, "big"), ("u16le", 2, "little"),
         ("u32be", 4, "big"), ("u32le", 4, "little"))
WIDTH = {k: w for k, w, _ in KINDS}
ORDER = {k: o for k, _, o in KINDS}


class RoundFailed(Exception):
    """A round that gives no usable log; the text says why."""


class NotStarted(RoundFailed):
    """A round that failed before the unit was reset for it."""


class Usage(Exception):
    pass


def warn(msg):
    sys.stderr.write("!! %s\n" % msg)


def say(msg):
    print(msg, flush=True)


# ---- the patterns ------------------------------------------------------------------------------
def parse_ops(text):
    """"0211,290" -> ["0211", "0290"], sorted.  ValueError for what the emulator takes no reply for."""
    ops = set()
    for w in text.replace(",", " ").split():
        if not re.fullmatch(r"[0-9a-fA-F]{1,4}", w):
            raise ValueError("opcode is not 1-4 hex digits: %s" % w)
        op = int(w, 16)
        if op == 0x01AA or op & 0x8000:
            raise ValueError("%04x cannot be given a reply (01aa is the reset request, bit 15 marks "
                             "replies and events)" % op)
        ops.add("%04x" % op)
    if not ops:
        raise ValueError("no opcode named")
    return sorted(ops)


def parse_values(text):
    """"1-64" -> (1, 64): byte values, two different ones at least."""
    m = re.fullmatch(r"(\d{1,3})-(\d{1,3})", text.strip())
    if not m or not 0 <= int(m.group(1)) < int(m.group(2)) <= 255:
        raise ValueError("--values takes LO-HI with 0 <= LO < HI <= 255, not %s" % text)
    return int(m.group(1)), int(m.group(2))


def default_values(length):
    return 1, min(max(length, 2), 255)


def shuffled(values, seed):
    """The values in an order fixed by the seed.  Only random() is used: it is the one output of
    the generator that Python promises to keep the same from version to version."""
    v, r = list(values), random.Random(seed)
    for i in range(len(v) - 1, 0, -1):
        j = int(r.random() * (i + 1))
        v[i], v[j] = v[j], v[i]
    return v


def payloads_for(ops, rounds, length=LENGTH, lo=None, hi=None):
    """The patterns of a run: one {opcode: bytes} per round.  See the head of this file."""
    if lo is None or hi is None:
        lo, hi = default_values(length)
    ops = sorted(set(ops))
    n = hi - lo + 1
    distinct = n >= length                  # every byte of a reply can have a value of its own
    # what a shuffle draws from: the whole range, or each value as often as the others where the
    # range is shorter than the reply
    pool = list(range(lo, hi + 1)) if distinct else [lo + i % n for i in range(length)]
    out = []
    for rnd in range(rounds):
        cur = {}
        for op in ops:
            if len(ops) == 1 and rnd == 0:
                p = bytes(lo + i % n for i in range(length))
            elif len(ops) == 1 and rnd == 1:
                p = bytes(hi - i % n for i in range(length))
            else:
                earlier = [r[op] for r in out]
                best = None
                for attempt in range(ATTEMPTS):
                    seed = ((int(op, 16) + 1 if len(ops) > 1 else 0) << 32) | (rnd << 12) | attempt
                    p = bytes(shuffled(pool, seed)[:length])
                    # not another opcode's pattern; no byte with the value it had in the round
                    # before, then as few as can be with a value of any earlier round: a byte
                    # that does not change cannot be found (analyse() names those that are left)
                    same = [sum(a == b for a, b in zip(p, e)) for e in earlier]
                    score = (p in cur.values(), same[-1] if same else 0, sum(same))
                    if best is None or score < best[0]:
                        best = (score, p)
                    if score == (False, 0, 0):
                        break
                p = best[1]
            cur[op] = p
        out.append(cur)
    return out


# ---- log lines ---------------------------------------------------------------------------------
RE_DATE = re.compile(r"[0-9]{4}/[0-9]{2}/[0-9]{2}$")
# a clock time, a 0x… number, a run of digits - tried in this order at every place of the text
RE_TOKEN = re.compile(r"(?<![0-9:])[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?![0-9:])"
                      r"|0[xX][0-9A-Fa-f]+|[0-9]+")
RE_NOT_HEX = re.compile(r"[^0-9a-f]+")
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


# The micom daemon logs every byte it writes and reads (docs/NOTES.md, "The firmware's log holds
# the complete wire traffic").  Those lines contain every reply, patterns included, and say nothing
# about who uses it.
WIRE_CONTEXT, WIRE_LINES = "MMUS", ("READ Data(", "WRITE Data(")


def parse_line(line):
    """(application id, context id, text) of a line as dlt-convert -a prints it:
        <index> <date> <time> <ticks> <counter> <ECU> <APID> <CTID> <type> <subtype> <mode> <nargs> [<text>]
    None for anything else, such as the further lines of a message with a line break in it."""
    w = line.split(None, 12)
    if len(w) < 8 or not w[0].isdigit() or not RE_DATE.match(w[1]) or not w[3].isdigit():
        return None
    text = w[12].strip() if len(w) > 12 else ""
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return w[6], w[7], text


def literal(s):
    """Text between two fields as it stands in a template: a "#" of the text itself is written "\\#"."""
    if "#" in s or "\\" in s:
        s = s.replace("\\", "\\\\").replace("#", "\\#")
    return s


def template(text):
    """(template, [value of each field]) of a line's text.  Fields are the runs of digits and the
    0x… numbers; a number above 32 bits has the value BIG (no reading can show it)."""
    out, values, last = [], [], 0
    for m in RE_TOKEN.finditer(text):
        tok = m.group()
        out.append(literal(text[last:m.start()]))
        last = m.end()
        if ":" in tok:
            out.append("<time>")
            continue
        out.append("#")
        if tok[:2] in ("0x", "0X"):
            v = int(tok, 16) if len(tok) <= 18 else BIG
        else:
            v = int(tok) if len(tok) <= 18 else BIG
        values.append(v if v <= 0xFFFFFFFF else BIG)
    out.append(literal(text[last:]))
    return "".join(out), values


def mark_field(tpl, n):
    """The template with its n-th field (from 0) written "<#>", for the table."""
    out, i, k = [], 0, 0
    while i < len(tpl):
        c = tpl[i]
        if c == "\\":                           # an escaped character of the text, not a field
            out.append(tpl[i:i + 2])
            i += 2
            continue
        if c == "#":
            c = "<#>" if k == n else "#"
            k += 1
        out.append(c)
        i += 1
    return "".join(out)


def squeeze(text):
    """The hex digits of the text in a row, lower case, without the 0x of 0x… numbers."""
    return RE_NOT_HEX.sub("", text.lower().replace("0x", ""))


def find_dump(text, payload_hex, least=2 * DUMP_BYTES):
    """Where the text shows a reply as hex bytes: (start, end, bytes shown), or None.  payload_hex
    is the reply as lower-case hex digits; its first `least` digits have to be there, separated by
    anything that is not a hex digit (and 0x in front of a byte does not count)."""
    digits, pos, first, i, prefix = [], [], {}, 0, None
    while i < len(text):                        # squeeze(), with the place of every digit
        c = text[i]
        if c == "0" and text[i + 1:i + 2] in ("x", "X"):
            prefix = i
            i += 2
            continue
        if c in HEX_DIGITS:
            if prefix is not None:              # where a byte written 0x… begins
                first[len(digits)] = prefix
            digits.append(c.lower())
            pos.append(i)
        prefix = None
        i += 1
    sq = "".join(digits)
    k = sq.find(payload_hex[:least])
    if k < 0:
        return None
    m = min(least, len(payload_hex))
    while m < len(payload_hex) and k + m < len(sq) and sq[k + m] == payload_hex[m]:
        m += 1
    m -= m % 2                                  # whole bytes
    return first.get(k, pos[k]), pos[k + m - 1] + 1, m // 2


class Scan:
    """What one round's log gives.
    fields: {(application id, context id, template): [values of each field]} - a set, or None for
            a field that showed more than `cap` values
    dumps:  {(opcode, application id, context id, template with "<reply>" for the bytes): bytes shown}
    lines:  log lines read;  dropped: lines left out because the limit of templates was reached"""

    def __init__(self):
        self.fields, self.dumps, self.lines, self.dropped = {}, {}, 0, 0


def scan(lines, payloads=None, cap=CAP, keep=None, limit=MAX_TEMPLATES):
    """Read one round's log as a stream.  payloads: {opcode: bytes} of the round, searched for as
    raw dumps.  keep: only templates that are in it are taken (those of the round before: a
    template that is missing in one round is of no use in the others)."""
    s = Scan()
    fields = s.fields
    needles = [(op, p.hex()) for op, p in sorted((payloads or {}).items()) if len(p) >= DUMP_LEAST]
    least = 2 * min([DUMP_BYTES] + [len(h) // 2 for _, h in needles])
    for line in lines:
        rec = parse_line(line)
        if rec is None:
            continue
        s.lines += 1
        apid, ctid, text = rec
        if ctid == WIRE_CONTEXT and text.startswith(WIRE_LINES):
            continue                    # the micom daemon's own record of the bytes on the wire: no consumer
        if needles and len(text) >= least:
            sq = squeeze(text)
            for op, full in needles:
                at = find_dump(text, full) if full[:2 * DUMP_BYTES] in sq else None
                if at:
                    key = (op, apid, ctid, template(text[:at[0]] + "<reply>" + text[at[1]:])[0])
                    s.dumps[key] = max(at[2], s.dumps.get(key, 0))
        tpl, values = template(text)
        if not values:
            continue
        key = (apid, ctid, tpl)
        sets = fields.get(key)
        if sets is None:
            if keep is not None and key not in keep:
                continue
            if len(fields) >= limit:
                s.dropped += 1
                continue
            sets = fields[key] = [set() for _ in values]
        for i, v in enumerate(values):
            have = sets[i]
            if have is not None and v not in have:
                if len(have) >= cap:
                    sets[i] = None
                else:
                    have.add(v)
    return s


# ---- the analysis ------------------------------------------------------------------------------
def candidates(rounds_fields):
    """The fields worth a look, from the `fields` of every round's scan: (key, position, [set of
    values per round]).  The template is in every round, no round went over the cap, and the field
    is not one and the same value everywhere."""
    out = []
    first, rest = rounds_fields[0], rounds_fields[1:]
    for key in sorted(first):
        if not all(key in f for f in rest):
            continue
        for pos in range(len(first[key])):
            sets = [f[key][pos] for f in rounds_fields]
            if any(v is None for v in sets):
                continue
            if all(len(v) == 1 for v in sets) and len(set().union(*sets)) == 1:
                continue
            out.append((key, pos, sets))
    return out


def expected(payload, kind, offset):
    """The number a reading shows for a reply."""
    return int.from_bytes(payload[offset:offset + WIDTH[kind]], ORDER[kind])


def index_values(payloads):
    """{number: [(opcode, kind, offset)]}: every reading of one round's replies, by what it shows."""
    index = {}
    for op in sorted(payloads):
        p = payloads[op]
        for kind, width, order in KINDS:
            for i in range(len(p) - width + 1):
                index.setdefault(int.from_bytes(p[i:i + width], order), []).append((op, kind, i))
    return index


def hypotheses(sets, payloads, index=None):
    """The readings (opcode, kind, offset) a field fits.  sets: its values per round; payloads:
    {opcode: bytes} per round, in the same order; index: index_values() of the first round.  The
    first round's values pick the readings, the other rounds have to confirm each of them.  A
    reading that expects the same value in every round is none: the bytes did not change, so a
    number that is what it always is would pass for one that follows them."""
    if index is None:
        index = index_values(payloads[0])
    found = []
    for v in sorted(sets[0]):
        for op, kind, off in index.get(v, ()):
            exp = [expected(payloads[r][op], kind, off) for r in range(1, len(sets))]
            if all(e in sets[r] for r, e in enumerate(exp, 1)) and any(e != v for e in exp):
                found.append((op, kind, off))
    return sorted(found, key=lambda h: (h[0], h[2], WIDTH[h[1]], h[1]))


def unchanged(payloads, op):
    """The offsets of an opcode's reply at which the byte was the same in every round: a number
    that shows such a byte cannot be told from one that never changes."""
    first = payloads[0][op]
    return [i for i in range(len(first)) if all(p[op][i:i + 1] == first[i:i + 1] for p in payloads[1:])]


def follows(sets, exp):
    """False when a value expected in one round (exp) was also seen in a round that expected another
    one: the field may take these values on its own.  sets: the field's values per round."""
    return not any(e in sets[s] for e in exp for s, other in enumerate(exp) if other != e)


def chance(n_ops, length, n_values, rounds):
    """How many of the numbers that change from boot to boot on their own, stay within the
    pattern's values and show one value per boot it takes for one to fit a single-byte reading
    by accident (None: more likely than not for each of them)."""
    e = n_ops * length / float(n_values ** rounds)
    return int(round(1 / e)) if e < 0.5 else None


def analyse(rounds, cap=CAP, limit=MAX_TEMPLATES):
    """The result of a run, ready for JSON.  rounds, two at least and in order:
        {"round": number, "payloads": {opcode: bytes}, "lines": the log lines (any iterable),
         "asked": {opcode: count} or nothing}
    Every list of the result that is "per round" follows result["rounds"]."""
    scans, keep = [], None
    for r in rounds:
        s = scan(r["lines"], r["payloads"], cap, keep, limit)
        scans.append(s)
        keep = s.fields
    payloads = [r["payloads"] for r in rounds]
    numbers = [r["round"] for r in rounds]
    ops = sorted(payloads[0])
    index = index_values(payloads[0])
    per_op = {op: {"asked": [(r.get("asked") or {}).get(op) for r in rounds], "fields": [], "raw": [],
                   "untested": unchanged(payloads, op)} for op in ops}
    cands = candidates([s.fields for s in scans])
    for key, pos, sets in cands:
        hyps = hypotheses(sets, payloads, index)
        for h in hyps:
            op, kind, off = h
            exp = [expected(p[op], kind, off) for p in payloads]
            per_op[op]["fields"].append({
                "offset": off, "kind": kind, "apid": key[0], "ctid": key[1], "template": key[2], "field": pos,
                "values": [sorted(v) for v in sets], "expected": exp,
                "ambiguous": len(hyps) > 1, "weak": not follows(sets, exp),
                "also": ["%s %s @%d" % x for x in hyps if x != h]})
    dumps = {}
    for n, s in zip(numbers, scans):
        for key, shown in s.dumps.items():
            d = dumps.setdefault(key, {"apid": key[1], "ctid": key[2], "template": key[3],
                                       "rounds": [], "bytes": 0})
            d["rounds"].append(n)
            d["bytes"] = max(d["bytes"], shown)
    for key in sorted(dumps):
        per_op[key[0]]["raw"].append(dumps[key])
    for o in per_op.values():
        o["fields"].sort(key=lambda f: (f["offset"], WIDTH[f["kind"]], f["kind"], f["weak"], f["apid"], f["ctid"],
                                        f["template"], f["field"]))
    length = max(len(p) for p in payloads[0].values())
    n_values = len(set().union(*[set(p) for r in payloads for p in r.values()]))
    return {"rounds": numbers, "cap": cap, "length": length, "byte_values": n_values,
            "lines": [s.lines for s in scans], "templates": [len(s.fields) for s in scans],
            "templates_dropped": [s.dropped for s in scans], "candidates": len(cands),
            "chance_one_in": chance(len(ops), length, n_values, len(rounds)),
            "payloads": [{op: p[op].hex() for op in ops} for p in payloads], "opcodes": per_op}


def load_names(path=os.path.join(HERE, "opcodes.json")):
    try:
        with open(path) as f:
            return {k.lower(): v for k, v in json.load(f).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def per_round(values):
    return " / ".join("-" if v is None else str(v) for v in values)


def table(result, names=None):
    """The lines of the report."""
    names = load_names() if names is None else names
    n = len(result["rounds"])
    out = ["reply probe: %d opcode%s, %d rounds (%s), %d bytes per reply" % (
        len(result["opcodes"]), "" if len(result["opcodes"]) == 1 else "s", n,
        ", ".join(str(r) for r in result["rounds"]), result["length"]),
        "log lines per round: %s; templates with numbers in all of them: %d; fields looked at: %d" % (
            per_round(result["lines"]), result["templates"][-1], result["candidates"])]
    for op in sorted(result["opcodes"]):
        o = result["opcodes"][op]
        out.append("")
        out.append(("%s %s" % (op, names.get(op, ""))).rstrip() + "   asked per round: " + per_round(o["asked"]))
        if not o["fields"]:
            none = "    no field found"
            if all(a == 0 for a in o["asked"]):
                none += " (the firmware did not ask for it in these boots)"
            out.append(none)
        else:
            rows, shown, more = [("offset", "reads", "APID", "CTID", "values per round", "template")], [None], {}
            for f in o["fields"]:
                at = (f["offset"], f["kind"])               # the rows of one reading follow each other
                more[at] = more.get(at, 0) + 1
                if more[at] > SAME_READING:
                    continue
                marks = (" ?" if f["ambiguous"] else "") + (" ~" if f.get("weak") else "")
                rows.append((str(f["offset"]), f["kind"] + marks, f["apid"], f["ctid"],
                             per_round([",".join(str(x) for x in v) for v in f["values"]]),
                             mark_field(f["template"], f["field"])))
                shown.append(f)
            w = [max(len(r[i]) for r in rows) for i in range(5)]
            for i, (r, f) in enumerate(zip(rows, shown)):
                out.append(("    %*s  %-*s  %-*s  %-*s  %-*s  %s" % (
                    w[0], r[0], w[1], r[1], w[2], r[2], w[3], r[3], w[4], r[4], r[5])).rstrip())
                if f and f["also"]:
                    out.append("    %*s  ? also fits: %s" % (w[0], "", ", ".join(f["also"])))
                at = (f["offset"], f["kind"]) if f else None
                if f and more[at] > SAME_READING and (i + 1 == len(shown) or (
                        shown[i + 1]["offset"], shown[i + 1]["kind"]) != at):
                    out.append("    %*s  (%d more for %s at %d: result.json has them)" % (
                        w[0], "", more[at] - SAME_READING, f["kind"], f["offset"]))
        for d in o["raw"]:
            out.append("    raw reply, %d bytes, logged by %s %s in round %s: %s" % (
                d["bytes"], d["apid"], d["ctid"], ", ".join(str(r) for r in d["rounds"]), d["template"]))
        if o.get("untested"):
            out.append("    not tested: offset %s (the same value in every round analysed)" % ", ".join(
                str(i) for i in o["untested"]))
    out.append("")
    out.append("A row rests on %d rounds: the number showed the pattern's value in every one of them." % n)
    if n == 2:
        out.append("With 2 rounds a number that changes between boots for a reason of its own can fit by chance:")
        out.append("a third round makes that unlikely.")
    one_in = result.get("chance_one_in")
    out.append("By chance: of the numbers that show one value per boot, change from boot to boot on their own")
    out.append("and stay within the pattern's values, " + (
        "more than every second one fits a single byte." if one_in is None
        else "about one in %d fits a single byte." % one_in))
    fields = [f for o in result["opcodes"].values() for f in o["fields"]]
    if any(f["ambiguous"] for f in fields):
        out.append("?  the number fits more than one reading: one template that logs several of them, or chance.")
    if any(f.get("weak") for f in fields):
        out.append("~  a value expected in one round was also seen in another one: a number that takes these")
        out.append("   values on its own looks the same.  A hint, not a finding.")
    if any(result.get("templates_dropped") or []):
        out.append("!! more than %d templates in a round: lines were left out (%s per round)" % (
            MAX_TEMPLATES, per_round(result["templates_dropped"])))
    out.append("Not shown: what a byte means, and that a byte without a row is unused (the head of")
    out.append("mcu/probe_reply.py says what the method does not find).")
    return out


# ---- collected rounds --------------------------------------------------------------------------
def log_lines(path):
    """The lines of a collected log, as a stream."""
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            yield line


def count_lines(path):
    """How many log lines (with a header) a collected log holds."""
    return sum(1 for line in log_lines(path) if parse_line(line) is not None)


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def load_rounds(d):
    """The rounds collected in the directory d, by number: {"round", "payloads", "asked", "log"}.
    A round is there when its round-<n>.json and the log it names are.  ValueError when the rounds
    are not of one run."""
    rounds = []
    for name in os.listdir(d):
        m = re.fullmatch(r"round-([0-9]+)\.json", name)
        if not m:
            continue
        try:
            with open(os.path.join(d, name)) as f:
                j = json.load(f)
            payloads = {op: bytes.fromhex(v["payload"]) for op, v in j["ops"].items()}
            asked = {op: v.get("asked") for op, v in j["ops"].items()}
            log = os.path.join(d, os.path.basename(j.get("log") or "round-%s.txt.gz" % m.group(1)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            warn("%s is not usable (%s): the round is left out" % (os.path.join(d, name), e))
            continue
        if not payloads or not os.path.isfile(log):
            warn("%s: no log of this round (%s): the round is left out" % (os.path.join(d, name), log))
            continue
        rounds.append({"round": int(m.group(1)), "payloads": payloads, "asked": asked, "log": log})
    rounds.sort(key=lambda r: r["round"])

    def shape(r):
        return {op: len(p) for op, p in r["payloads"].items()}
    for r in rounds[1:]:
        if shape(r) != shape(rounds[0]):
            raise ValueError("round %d and round %d are not of one run (other opcodes or lengths)" % (
                rounds[0]["round"], r["round"]))
    return rounds


def analyse_dir(d, cap=CAP):
    """Analyse the rounds in d, print the table, write d/result.json.  The result, or None with a
    "!!" line when there is nothing to analyse."""
    try:
        rounds = load_rounds(d)
    except (OSError, ValueError) as e:
        warn(str(e))
        return None
    if len(rounds) < 2:
        warn("%s holds %d usable round%s: two at least are needed" % (
            d, len(rounds), "" if len(rounds) == 1 else "s"))
        return None
    try:
        result = analyse([dict(r, lines=log_lines(r["log"])) for r in rounds], cap)
    except (OSError, EOFError, zlib.error) as e:
        warn("a log in %s cannot be read: %s" % (d, e))
        return None
    print("\n".join(table(result)))
    path = os.path.join(d, "result.json")
    try:
        write_json(path, result)
    except OSError as e:
        warn("the result is NOT written: %s" % e)
        return None
    print("written: %s" % path)
    return result


# ---- the unit ----------------------------------------------------------------------------------
class Unit:
    """The running unit and its emulator, through the repository's tools (they use sudo themselves).
    The tests put a stand-in in its place; `runner` is subprocess.run or something like it."""

    def __init__(self, run, runner=None):
        self.run, self.runner = run, runner or subprocess.run
        self.trace = os.path.join(run, "mcu.trace.jsonl")
        self.env = dict(os.environ, RUN=run)

    def tool(self, argv, timeout):
        """(exit status, stdout, stderr); 126 when the tool could not be run or took too long."""
        try:
            p = self.runner(argv, capture_output=True, text=True, errors="replace", env=self.env,
                            timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return 126, "", str(e)
        return p.returncode, p.stdout or "", p.stderr or ""

    def mcu(self, *words):
        """One command to the emulator (tools/mcuctl.sh): (True, its answer) or (False, why not)."""
        st, out, err = self.tool([os.path.join(TOOLS, "mcuctl.sh")] + [str(w) for w in words], 60)
        if st != 0:
            return False, (err.strip().split("\n")[-1] or out.strip() or "mcuctl.sh ended with status %d" % st)
        return True, out.strip()

    def guest(self, script, timeout=40):
        """A shell command in the unit (tools/guest.sh): (exit status, output)."""
        st, out, _ = self.tool([os.path.join(TOOLS, "guest.sh"), "--timeout", str(int(timeout)), script],
                               timeout + 120)
        return st, out

    def pull(self, path, dst):
        """A file out of the unit into the host directory dst (tools/pull.sh): (True, "") or
        (False, why not)."""
        st, out, err = self.tool([os.path.join(TOOLS, "pull.sh"), path, dst], 600)
        if st != 0:
            return False, (err.strip().split("\n")[-1] or "pull.sh ended with status %d" % st)
        return True, ""


def q(s):
    return "'" + s.replace("'", "'\\''") + "'"


# Lines with a header whose date and time are not before b (the boot's start, in the same form)
AWK_BOOT = r'''$2 ~ /^[0-9][0-9][0-9][0-9]\/[0-9][0-9]\/[0-9][0-9]$/ && ($2 " " $3) >= b'''


def collect_script(remote, busybox=BUSYBOX, log_dir=LOG_DIR):
    """What runs in the unit: the log files changed in this boot as text, the lines of this boot,
    packed into the file `remote`.  Prints "@uptime", "@bootlocal" (the boot's start in the unit's
    time, as the log writes it) and "@end"."""
    return "\n".join([
        "B=%s; out=%s" % (q(busybox), q(remote)),
        'now=$("$B" date +%s); up=$("$B" cut -d. -f1 /proc/uptime); boot=$((now - up))',
        'b=$("$B" date -d @$boot "+%Y/%m/%d %H:%M:%S")',
        'echo "@uptime $up"; echo "@bootlocal $b"',
        'cd %s 2>/dev/null || { echo "@nolog"; exit 3; }' % q(log_dir),
        # one file per call: the converter ends at a file a reset cut off and leaves out the rest
        # (tools/boothealth.py does the same) - and every round here begins with a reset
        '"$B" find . -name "*.dlt" -mmin -$((up / 60 + 2)) | "$B" sort |'
        ' while read -r f; do dlt-convert -a "$f" 2>/dev/null; done |'
        ' "$B" awk -v b="$b" %s | "$B" gzip -c > "$out" || exit 4' % q(AWK_BOOT),
        'echo "@end"',
    ])


def sections(text):
    """{name: rest of the line} of the "@name …" lines in the unit's answer."""
    out = {}
    for line in text.replace("\r", "").split("\n"):
        if line.startswith("@"):
            name, _, rest = line[1:].partition(" ")
            out[name] = rest.strip()
    return out


def collect_log(unit, dst):
    """The log lines of the unit's running boot into the file dst (gzip).  Returns (the boot's
    start in the unit's time, the unit's uptime in seconds).  Raises RoundFailed."""
    remote = "/tmp/probe-reply-%d-%s" % (os.getpid(), os.path.basename(dst))
    tmp = None
    try:
        st, text = unit.guest(collect_script(remote), 300)
        s = sections(text)
        if st != 0 or "end" not in s or not s.get("uptime", "").isdigit() or not s.get("bootlocal"):
            raise RoundFailed("the log could not be collected in the unit (observer shell status %d%s)" % (
                st, ", no %s there" % LOG_DIR if "nolog" in s else ""))
        tmp = tempfile.mkdtemp(prefix="pull-", dir=os.path.dirname(dst))
        ok, why = unit.pull(remote, tmp)
        got = os.path.join(tmp, os.path.basename(remote))
        if not ok or not os.path.isfile(got):
            raise RoundFailed("the log could not be copied out of the unit (%s)" % (why or "no file arrived"))
        os.replace(got, dst)
        return s["bootlocal"], int(s["uptime"])
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        try:
            st = unit.guest("rm -f " + q(remote), 20)[0]
        except Exception as e:
            st = str(e)
        if st != 0:
            warn("%s may be left in the unit (rm: %s)" % (remote, st))


# ---- the emulator's trace ----------------------------------------------------------------------
def trace_size(path):
    try:
        with open(path, "rb") as f:             # opened, not only looked at: it is read later
            return f.seek(0, os.SEEK_END)
    except OSError as e:
        raise NotStarted("the emulator's trace cannot be read (%s)" % e)


def read_trace(path, offset=0):
    """The records of the emulator's trace from the byte offset on.  A last line that is not
    written to its end yet is left for the next call."""
    out = []
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and isinstance(r.get("t"), (int, float)):
                    out.append(r)
    except OSError:
        pass
    return out


def boot_progress(records, t_reset):
    """(began, complete, problem) from the records written since the reset was asked for: the time
    of the last "reset-done" mark, the time of the first boot-complete after it, and what makes the
    round unusable (the unit or the emulator went away).  Without a mark - an emulator that does
    not write one for this reset - a boot-complete later than t_reset counts."""
    began = complete = problem = None
    for r in records:
        if r.get("dir") == "mark":
            name = r.get("name")
            if name == "reset-done":
                began, complete = r["t"], None
            elif name in ("disconnected", "connected"):
                problem = "the unit was stopped or started anew (the emulator's connection to it changed)"
            elif name == "emulator-start":
                problem = "the emulator was started anew: the replies set for this round are gone"
        elif (r.get("dir") == "rx" and r.get("op") == BOOT_COMPLETE and complete is None
              and (began is not None or r["t"] > t_reset)):
            complete = r["t"]
    return began, complete, problem


def asked_counts(records, ops):
    """How often each opcode was asked in the boot the records end with."""
    n = dict.fromkeys(ops, 0)
    for r in records:
        if r.get("dir") == "mark" and r.get("name") == "reset-done":
            n = dict.fromkeys(ops, 0)
        elif r.get("dir") == "rx" and r.get("op") in n:
            n[r["op"]] += 1
    return n


# ---- the rounds --------------------------------------------------------------------------------
def log_full(unit):
    """A remark for a round without log lines when the unit's log partition has no room left: the
    firmware then logs nothing, and every boot under this program adds to the log."""
    st, out = unit.guest('"%s" df -k %s | "%s" tail -n 1' % (BUSYBOX, LOG_DIR, BUSYBOX), 20)
    w = out.split()
    if st == 0 and len(w) >= 4 and w[-3] == "0" and w[-2].endswith("%"):
        return " - the unit's log partition is full, so the firmware logs nothing (tools/logcap.sh makes room)"
    return ""


def run_round(unit, rnd, payloads, out, settle, boot_timeout, touched, sleep=time.sleep, clock=time.time,
              poll=1.0):
    """One boot with the payloads as replies; its log and round-<rnd>.json into the directory out.
    Every opcode a reply is set for is added to `touched` first.  Raises RoundFailed; NotStarted
    when the unit was not reset."""
    ops = sorted(payloads)
    for op in ops:
        if op not in touched:
            touched.append(op)
        ok, why = unit.mcu("reply", op, payloads[op].hex())
        if not ok:
            raise NotStarted("reply %s: %s" % (op, why))
    start, t_reset = trace_size(unit.trace), clock()
    ok, why = unit.mcu("reset")
    if not ok:
        raise NotStarted("reset: %s" % why)
    say("round %d: %d repl%s set, unit reset" % (rnd, len(ops), "y" if len(ops) == 1 else "ies"))
    while True:
        began, complete, problem = boot_progress(read_trace(unit.trace, start), t_reset)
        if problem:
            raise RoundFailed(problem)
        if complete is not None:
            break
        if clock() - t_reset >= boot_timeout:
            raise RoundFailed("no boot-complete (%s) within %d s of the reset" % (
                BOOT_COMPLETE, boot_timeout))
        sleep(poll)
    took = complete - (t_reset if began is None else began)
    say("round %d: boot-complete after %.1f s, collecting in %d s" % (rnd, took, settle))
    sleep(settle)
    records = read_trace(unit.trace, start)
    again, _, problem = boot_progress(records, t_reset)
    if problem:
        raise RoundFailed(problem)
    if again != began:
        raise RoundFailed("the unit was reset again after boot-complete")
    log = os.path.join(out, "round-%d.txt.gz" % rnd)
    t_collect = clock()
    try:
        boot_start, uptime = collect_log(unit, log)
        if uptime < t_collect - complete:
            raise RoundFailed("the unit restarted on its own after boot-complete (it is up for %d s)"
                              % uptime)
        try:
            lines = count_lines(log)
        except (OSError, EOFError, zlib.error) as e:
            raise RoundFailed("the collected log cannot be read (%s)" % e)
        if not lines:
            raise RoundFailed("no log line of this boot was collected" + log_full(unit))
        asked = asked_counts(records, ops)
        write_json(os.path.join(out, "round-%d.json" % rnd), {
            "round": rnd, "log": os.path.basename(log), "lines": lines, "boot_start": boot_start,
            "boot_complete_s": round(took, 1), "settle_s": settle,
            "ops": {op: {"payload": payloads[op].hex(), "asked": asked[op]} for op in ops}})
    except BaseException:
        try:                                    # a log without its round-<n>.json is of no use
            os.unlink(log)
        except OSError:
            pass
        raise
    say("round %d: %d log lines of the boot that began %s (unit time); asked: %s" % (
        rnd, lines, boot_start, ", ".join("%s %d" % (op, asked[op]) for op in ops)))


def remove_overrides(unit, touched):
    """"unset" for every opcode a reply was set for.  True when all of them are gone."""
    left = []
    for op in touched:
        try:
            ok, why = unit.mcu("unset", op)
        except Exception as e:
            ok, why = False, str(e)
        if not ok:
            left.append((op, why))
    for op, why in left:                        # after the last unset: the terminal may be gone
        warn("the reply set for %s could NOT be removed (%s): RUN=%s tools/mcuctl.sh unset %s does it" % (
            op, why, unit.run, op))
    return not left


def probe(unit, plan, out, settle, boot_timeout, sleep=time.sleep, clock=time.time):
    """The rounds of a run (plan: payloads_for()).  Returns ({round: why it failed}, how often the
    unit was reset).  The replies that were set are removed again however this ends."""
    touched, failed, resets = [], {}, 0
    try:
        for rnd, payloads in enumerate(plan):
            try:
                run_round(unit, rnd, payloads, out, settle, boot_timeout, touched, sleep, clock)
            except RoundFailed as e:
                failed[rnd] = str(e)
                warn("round %d is left out: %s" % (rnd, e))
                if isinstance(e, NotStarted):
                    continue
            resets += 1
    finally:
        if touched and remove_overrides(unit, touched):
            say("the replies set for the probe are removed again")
    return failed, resets


# ---- the program -------------------------------------------------------------------------------
class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Usage(message)


def placeholder_ops(answer):
    """The opcodes in the emulator's answer to "placeholders" that can be given a reply."""
    ops = []
    for line in answer.splitlines():
        w = line.split()
        if (len(w) >= 3 and re.fullmatch(r"[0-9a-f]{4}", w[0])
                and any(x.startswith(("default_ask=", "echo=")) for x in w[1:])):
            try:
                ops += parse_ops(w[0])
            except ValueError:
                pass
    return sorted(set(ops))


def arguments(argv):
    ap = Parser(prog="probe_reply.py", description=__doc__.split("\n\n")[0],
                epilog="The head of mcu/probe_reply.py says how it works and what it rests on.")
    ap.add_argument("--ops", metavar="A,B", action="append", help="the opcodes to probe (hex)")
    ap.add_argument("--placeholders", action="store_true",
                    help="all opcodes the emulator lists as placeholders (the default without --ops)")
    ap.add_argument("--rounds", type=int, default=ROUNDS, metavar="N",
                    help="boots (default %d, at least 2)" % ROUNDS)
    ap.add_argument("--settle", type=float, default=SETTLE, metavar="S",
                    help="seconds between boot-complete and the collection (default %d)" % SETTLE)
    ap.add_argument("--boot-timeout", type=float, default=BOOT_TIMEOUT, metavar="S",
                    help="how long boot-complete may take (default %d)" % BOOT_TIMEOUT)
    ap.add_argument("--length", type=int, default=LENGTH, metavar="N",
                    help="reply length in bytes (default %d)" % LENGTH)
    ap.add_argument("--values", metavar="LO-HI", help="byte values used (default 1-<length>)")
    ap.add_argument("--cap", type=int, default=CAP, metavar="N",
                    help="values a number may show in one boot (default %d)" % CAP)
    ap.add_argument("--out", metavar="DIR", help="where logs and result go (default <run>/probe-<UTC time>/)")
    ap.add_argument("--analyse", metavar="DIR", help="analyse the rounds collected in DIR again, without a unit")
    a = ap.parse_args(argv)
    try:
        a.ops = parse_ops(" ".join(a.ops)) if a.ops else []
        a.lo, a.hi = parse_values(a.values) if a.values else default_values(a.length)
    except ValueError as e:
        raise Usage(str(e))
    if a.analyse and (a.ops or a.placeholders or a.out):
        raise Usage("--analyse takes opcodes and logs from the rounds in DIR: no --ops, --placeholders "
                    "or --out with it")
    if a.rounds < 2:
        raise Usage("--rounds: two at least (one boot shows a value, not that it follows the reply)")
    if not 1 <= a.length <= 255:
        raise Usage("--length: 1 to 255 (the length field of a frame is one byte)")
    if a.cap < 1 or a.settle < 0 or a.boot_timeout <= 0:
        raise Usage("--cap is 1 at least, --settle 0 at least, --boot-timeout more than 0")
    return a


def in_repository(path, root=None):
    """True for a path inside the repository, run/ and build/ aside (git does not look into those)."""
    root = os.path.realpath(ROOT) if root is None else root
    path = path + os.sep
    return path.startswith(root + os.sep) and not path.startswith(
        (os.path.join(root, "run") + os.sep, os.path.join(root, "build") + os.sep))


def terminated(signum, _frame):
    raise SystemExit(128 + signum)              # like Ctrl-C: the replies are removed on the way out


def main(argv=None, sleep=time.sleep, clock=time.time):
    try:
        a = arguments(sys.argv[1:] if argv is None else argv)
    except Usage as e:
        warn(str(e))
        sys.stderr.write(__doc__.split("\n\n")[2]
                         + "\n(more with --help and in the head of mcu/probe_reply.py)\n")
        return 1
    if a.analyse:
        return 0 if analyse_dir(a.analyse, a.cap) else 1
    default = os.path.realpath(os.path.join(ROOT, "run"))
    run = os.path.realpath(os.environ.get("RUN") or default)
    if run == default:
        warn("%s is the repository's default run directory, the owner's unit: a probe resets it once per "
             "round.  Use RUN=<dir> with a unit of its own (RUN=<dir> ./start.sh starts one)." % run)
        return 1
    if not os.path.exists(os.path.join(run, "sh.sock")):
        warn("no unit is running in %s (no sh.sock)" % run)
        return 1
    unit = Unit(run)
    ok, answer = unit.mcu("state")
    if not ok:
        warn("the emulator of %s does not answer (%s)" % (run, answer))
        return 1
    try:
        connected = json.loads(answer)["connected"]
    except (ValueError, KeyError, TypeError):
        warn("the emulator's answer to \"state\" is not understood: %s" % answer[:200])
        return 1
    if not connected:
        warn("the emulator of %s has no unit connected" % run)
        return 1
    ops = list(a.ops)
    if a.placeholders or not ops:
        ok, answer = unit.mcu("placeholders")
        if not ok:
            warn("the emulator does not list its placeholders (%s)" % answer)
            return 1
        listed = placeholder_ops(answer)
        if not listed and not ops:
            warn("the emulator lists no placeholder answers yet (the unit has to have asked): "
                 "name opcodes with --ops")
            return 1
        ops = sorted(set(ops + listed))
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(clock()))
    out = os.path.realpath(a.out or os.path.join(run, "probe-" + stamp))
    if in_repository(out):
        warn("%s is inside the repository: the logs and the result carry the firmware's log text, "
             "keep them out of it" % out)
    try:
        os.makedirs(out, exist_ok=True)
        old = [n for n in os.listdir(out) if re.fullmatch(r"round-[0-9]+\.(json|txt\.gz)", n)]
    except OSError as e:
        warn("%s cannot be used for the results (%s): --out DIR puts them elsewhere" % (out, e))
        return 1
    if old:
        warn("%s holds the rounds of an earlier run: --analyse reads them again, a new run needs "
             "another --out" % out)
        return 1
    plan = payloads_for(ops, a.rounds, a.length, a.lo, a.hi)
    say("probing %d opcode%s (%s) in %d rounds: %d bytes per reply, values %d-%d; results in %s" % (
        len(ops), "" if len(ops) == 1 else "s", " ".join(ops), a.rounds, a.length, a.lo, a.hi, out))
    back = "RUN=%s tools/mcuctl.sh reset boots it with the emulator's own replies" % run
    old = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(sig) != signal.SIG_IGN:     # nohup: a closed terminal is to be ignored
                old[sig] = signal.signal(sig, terminated)
    except ValueError:                          # not in the main thread
        pass
    try:
        failed, resets = probe(unit, plan, out, a.settle, a.boot_timeout, sleep, clock)
    except KeyboardInterrupt:
        warn("interrupted; what was collected is in %s (--analyse reads it when two rounds are complete).  "
             "If a round had begun, the unit is in a probe boot: %s" % (out, back))
        return 130
    finally:
        for sig, handler in old.items():
            if handler is not None:
                signal.signal(sig, handler)
    if resets:
        say("the unit is left in its last probe boot, with a pattern read by its applications: " + back)
    if len(failed) == len(plan):
        warn("no round gave a log: nothing to analyse")
        return 1
    say("")
    if analyse_dir(out, a.cap) is None:
        return 1
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
