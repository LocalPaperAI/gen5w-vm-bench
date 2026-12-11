#!/usr/bin/env python3
"""Find out what the firmware does with a CAN message: send it with one bit set at a time and read
what the applications log.

    tools/canscan.py bits <id-hex> [--base <16 hex digits>] [--slot SECONDS] [--frames N] [--passes N] [--out DIR]
    tools/canscan.py who [<id-hex>…] [--slot SECONDS] [--out DIR]
    tools/canscan.py --analyse DIR
    RUN=<dir> selects the unit (default run/); it needs the CAN bridge (./start.sh runs it).

bits   One slot of time per frame: the base frame (all zeros unless --base), then the base with
       each of the 64 bits flipped in turn - and that twice (--passes), the second time in the
       opposite order, so that what the unit does on its own every minute or so does not meet
       the same bit both times: a line counts for a bit only when it came in every pass.  A slot
       is 1 s (--slot), its frame is sent three times 100 ms apart (--frames).  For 15 s before
       and 3 s after nothing is sent: that shows what the unit logs by itself.  Then the log of
       that stretch is copied out of the unit and every line is put into its slot.  Reported:
         - who logs the frame as it arrived (the applications' raw frame lines),
         - line kinds that appear when the message first appears, and with every frame,
         - line kinds that appear only with some bits, or with all but some,
         - numbers in a line that change with the bit, bit by bit.
       A line kind is a log line with its numbers taken out.  Kinds that also appear while
       nothing is sent are the unit's own chatter and are left out, as are kinds that come at
       regular intervals whatever is sent.  About two and a half minutes per id.
who    One slot per id (all ids the firmware filters for when none is named: tools/can.sh ids),
       each with the frame 01 02 03 04 05 06 07 08: which applications log it, and how many line
       kinds came with it (one pass only: that count includes what the unit did by itself in
       that second).  It shows where a bit scan is worth its time.

What it rests on.  The applications log what they receive and what they do with it; one that
does not is not seen.  Lines are put into slots by the unit's uptime stamp in each log line; where
the slot's frame is logged as it arrived, that line marks the slot's start exactly, otherwise the
start is estimated from the host's clock (a few tenths of a second off: reactions slower than
the slot, or right at its edge, land in the next one).  A reaction that needs another message
first - the home application drops EV messages while it has not been told that the ignition is
on (tools/mcuctl.sh send 8340 2f) - shows as that refusal, in every slot.  Values are
reported as logged: a scale or an offset the application applies is part of what is seen.
Nothing here says what a real car sends.

The result (result.json and the copied log, which is the firmware's text) is written to
<run>/canscan-<UTC time>/ unless --out names another place; it stays out of the repository.

Exit status: 0; 1 when there is no bridge or no unit, or nothing could be collected.
"""
import bisect
import gzip
import json
import os
import random
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.dont_write_bytecode = True
sys.path[:0] = [HERE, os.path.join(ROOT, "mcu")]
import canbridge                    # noqa: E402  (the bus client)
import probe_reply                  # noqa: E402  (line kinds: its template())

SLOT, FRAMES, GAP, PASSES = 1.0, 3, 0.1, 2
QUIET_BEFORE, QUIET_AFTER = 15.0, 3.0      # seconds without a frame before and after
PATTERN = bytes(range(1, 9))        # the frame of "who"
BUSYBOX = "/usr/src/vmkit/bin/busybox"
RE_LINE = re.compile(r"^\d+ (\d{4}/\d\d/\d\d \d\d:\d\d:\d\d)\.\d+ +(\d+) +\d+ +\S+ +(\S+) +(\S+) ")
RE_NOT_HEX = re.compile(r"[^0-9a-f]")


class Failed(Exception):
    pass


# ---- the plan ------------------------------------------------------------------------------------
def bit_name(k):
    """Bit k of the 64 (0 = the top bit of byte 0) as "byte 3 & 80"."""
    return "byte %d & %02x" % (k // 8, 0x80 >> (k % 8))


def flip(base, k):
    b = bytearray(base)
    b[k // 8] ^= 0x80 >> (k % 8)
    return bytes(b)


def quiet_slots(seconds, slot):
    return [("quiet", None, b"")] * max(1, int(-(-seconds // slot)))


def plan_bits(can_id, base, slot=SLOT, passes=PASSES):
    """[(label, id or None, data)]: quiet slots, the base frame once as the message appearing, then
    per pass the base frame (the reference) and the 64 single bits, then quiet slots.  The passes
    go through the bits in different orders - up, down, then shuffled - so that something the unit
    does on its own every so often does not meet the same bit twice."""
    plan = quiet_slots(QUIET_BEFORE, slot) + [("first", can_id, bytes(base))]
    for p in range(passes):
        order = list(range(64))
        if p == 1:
            order.reverse()
        elif p > 1:
            random.Random(p).shuffle(order)
        plan += [("base", can_id, bytes(base))] + [(bit_name(k), can_id, flip(base, k)) for k in order]
    return plan + quiet_slots(QUIET_AFTER, slot)


def plan_who(ids, slot=SLOT):
    return quiet_slots(QUIET_BEFORE, slot) + [("%03x" % i, i, PATTERN) for i in ids] + quiet_slots(QUIET_AFTER, slot)


# ---- the log -------------------------------------------------------------------------------------
def parse(line):
    """(uptime in 0.1 ms, application, context, text) of a line as dlt-convert -a prints it; None
    for anything else."""
    m = RE_LINE.match(line)
    if not m:
        return None
    rest = line[m.end():]
    i = rest.find("[")
    text = rest[i + 1:].rstrip() if i >= 0 else ""
    if text.endswith("]"):
        text = text[:-1]
    return int(m.group(2)), m.group(3), m.group(4), text


def has_frame(text, data):
    """Does the line show these data bytes (hex, with or without spaces and 0x)?  Not asked for
    data shorter than three bytes: too easily there by chance."""
    return len(data) >= 3 and data.hex() in RE_NOT_HEX.sub("", text.lower().replace("0x", ""))


def place(lines, plan, starts, width):
    """Sort the parsed lines into slots.  starts: uptime (0.1 ms) at which each slot's first frame
    was sent, as estimated; width: a slot's length in the same unit.  A slot whose frame is logged
    as it arrived starts at the first such line instead, and the estimate of the slots after it
    moves by the same amount.  Returns (per slot the list of (application, context, text),
    how many slots were placed by their frame's own line)."""
    recs = sorted((p for p in (parse(l) for l in lines) if p), key=lambda r: r[0])
    ticks = [r[0] for r in recs]
    shift, exact, placed = 0, 0, []
    for i, (label, can_id, data) in enumerate(plan):
        est = starts[i] + shift
        if can_id is not None:
            lo, hi = bisect.bisect_left(ticks, est - width / 2), bisect.bisect_left(ticks, est + width / 2)
            seen = [r[0] for r in recs[lo:hi] if has_frame(r[3], data)]
            if seen:
                shift += seen[0] - est
                est = seen[0]
                exact += 1
        placed.append(est)
    slots = [[] for _ in plan]
    for ticks, apid, ctid, text in recs:
        for i in range(len(plan) - 1, -1, -1):
            if placed[i] - 0.02 * width <= ticks:
                if ticks < placed[i] + width:
                    slots[i].append((apid, ctid, text))
                break
    return slots, exact


def kinds(slot):
    """{(application, context, line kind): set of value tuples} of one slot's lines."""
    out = {}
    for apid, ctid, text in slot:
        tpl, values = probe_reply.template(text)
        out.setdefault((apid, ctid, tpl), set()).add(tuple(values))
    return out


def analyse(plan, slots):
    """What the slots show, as a dict (see table() for how it reads).  A frame that was sent in
    several slots (one per pass) counts as showing a line kind only when every one of them has it."""
    per = [kinds(s) for s in slots]
    sent = [i for i, p in enumerate(plan) if p[1] is not None]
    noise = set()
    for i, p in enumerate(plan):
        if p[1] is None:
            noise.update(per[i])
    labels, of_label = [], {}
    for i in sent:
        if plan[i][0] not in of_label:
            labels.append(plan[i][0])
        of_label.setdefault(plan[i][0], []).append(i)
    raw, raw_kinds, react = {}, set(), {}
    for label in labels:
        for i in of_label[label]:
            for apid, ctid, text in slots[i]:
                if has_frame(text, plan[i][2]):
                    raw.setdefault("%s %s" % (apid, ctid), set()).add(label)
                    raw_kinds.add((apid, ctid, probe_reply.template(text)[0]))
        common = set(per[of_label[label][0]])
        for i in of_label[label][1:]:
            common &= set(per[i])
        for key in common - noise:
            values = set()
            for i in of_label[label]:
                values |= per[i][key]
            react.setdefault(key, {})[label] = values
    bits = [l for l in labels if l not in ("first", "base")]
    always, partial, varying, first, regular = [], [], [], [], []
    for key in sorted(react):
        if key in raw_kinds:
            continue
        by_label = react[key]
        who = "%s %s" % key[:2]
        present = [l for l in labels if l in by_label]
        with_bits = [l for l in bits if l in by_label]
        if not with_bits:
            first.append({"who": who, "kind": key[2]})          # with the first frames only: the message appearing
        elif len(present) < len(labels):
            at = [labels.index(l) for l in present]
            gaps = {b - a for a, b in zip(at, at[1:])}
            if len(at) >= 3 and min(gaps) > 1 and max(gaps) - min(gaps) <= 1:
                regular.append({"who": who, "kind": key[2], "every": min(gaps)})   # a timer of the unit's own
                continue
            absent = [l for l in labels if l not in by_label]
            partial.append({"who": who, "kind": key[2],
                            "only_with": present if len(present) <= len(absent) else None,
                            "not_with": absent if len(absent) < len(present) else None})
        else:
            ref = by_label["base"] if "base" in by_label else by_label[labels[0]]
            # a frame changed the line when it shows values the base frame did not; fewer values
            # than the base's are no change (the base slot saw the unit in two states)
            changed = {l: sorted(v) for l, v in by_label.items() if v - ref and l != "first"}
            if not changed:
                always.append({"who": who, "kind": key[2]})
            else:
                varying.append({"who": who, "kind": key[2], "base": sorted(ref), "with": changed})
    return {"slots": len(plan), "sent": labels, "passes": max(len(v) for v in of_label.values()), "raw": {k: sorted(v, key=labels.index) for k, v in sorted(raw.items())},
            "always": always, "partial": partial, "varying": varying, "first": first, "regular": regular,
            "noise_kinds": len(noise), "lines": sum(len(s) for s in slots)}


def differing(base, now):
    """The positions at which two sets of value tuples differ, as "n: a -> b" texts (for one tuple
    each; otherwise the sets as they are)."""
    if len(base) == 1 and len(now) == 1 and len(base[0]) == len(now[0]):
        return ", ".join("number %d: %d -> %d" % (i + 1, a, b) for i, (a, b) in enumerate(zip(base[0], now[0])) if a != b)
    return "%s -> %s" % (" | ".join(" ".join(map(str, t)) for t in base), " | ".join(" ".join(map(str, t)) for t in now))


def cut(text, n=150):
    return text if len(text) <= n else text[:n - 1] + "…"


def table(head, result, limit=40):
    out = [head, "%d log lines in %d slots; %d line kinds are the unit's own chatter and left out" % (
        result["lines"], result["slots"], result["noise_kinds"])]
    n = len(result["sent"])
    if result["raw"]:
        out.append("logged as it arrived by:")
        for who, labels in result["raw"].items():
            out.append("  %s  (%s)" % (who, "every frame" if len(labels) == n else "%d of %d frames" % (len(labels), n)))
    else:
        out.append("no application logged a frame as it arrived")
    for title, rows in (("when the message first appears:", result["first"]), ("with every frame:", result["always"])):
        if rows:
            out.append(title)
            out += ["  %s  %s" % (r["who"], cut(r["kind"])) for r in rows[:limit]]
            if len(rows) > limit:
                out.append("  (%d more: result.json)" % (len(rows) - limit))
    if result["partial"]:
        out.append("only with some frames:")
        for r in result["partial"][:limit]:
            which = ("only with " + ", ".join(r["only_with"])) if r["only_with"] is not None else ("not with " + ", ".join(r["not_with"]))
            out.append("  %s  %s" % (r["who"], cut(r["kind"])))
            out.append("      " + cut(which, 200))
        if len(result["partial"]) > limit:
            out.append("  (%d more: result.json)" % (len(result["partial"]) - limit))
    if result["varying"]:
        out.append("numbers that change with the frame:")
        for r in result["varying"][:limit]:
            out.append("  %s  %s" % (r["who"], cut(r["kind"])))
            rows = [l for l in result["sent"] if l in r["with"]]
            for label in rows[:16]:
                out.append("      %-14s %s" % (label, cut(differing(r["base"], r["with"][label]), 120)))
            if len(rows) > 16:
                out.append("      (%d more frames: result.json)" % (len(rows) - 16))
        if len(result["varying"]) > limit:
            out.append("  (%d more: result.json)" % (len(result["varying"]) - limit))
    if result["regular"]:
        out.append("%d line kinds came at regular intervals, whatever was sent (a timer of the unit's own; result.json)"
                   % len(result["regular"]))
    if not (result["always"] or result["partial"] or result["varying"] or result["first"]):
        out.append("no line kind reacted")
    return out


def who_table(plan, slots, limit=400):
    """One row per id of a "who" run: who logged it, how many line kinds reacted."""
    per = [kinds(s) for s in slots]
    noise = set()
    for i, p in enumerate(plan):
        if p[1] is None:
            noise.update(per[i])
    rows = []
    for i, (label, can_id, data) in enumerate(plan):
        if can_id is None:
            continue
        raw = sorted({"%s %s" % (a, c) for a, c, t in slots[i] if has_frame(t, data)})
        raw_kinds = {(a, c, probe_reply.template(t)[0]) for a, c, t in slots[i] if has_frame(t, data)}
        react = [k for k in per[i] if k not in noise and k not in raw_kinds]
        rows.append({"id": label, "raw": raw, "reacting": len(react), "who": sorted({"%s %s" % k[:2] for k in react})})
    out = ["id   logged as it arrived by / line kinds that reacted (and whose)"]
    for r in rows[:limit]:
        out.append("%s  %-28s %3d  %s" % (r["id"], ", ".join(r["raw"]) or "-", r["reacting"], ", ".join(r["who"])))
    return rows, out


# ---- the unit ------------------------------------------------------------------------------------
def tool(run, argv, timeout=120):
    env = dict(os.environ, RUN=run)
    p = subprocess.run(argv, capture_output=True, text=True, errors="replace", env=env, timeout=timeout + 30)
    return p.returncode, p.stdout.replace("\r", "")


def uptime(run, tries=3, clock=time.time, tool=tool):
    """(host time, the unit's uptime in 0.1 ms at that time, the unit's date and time as text),
    from the fastest of a few questions; half the round trip is how wrong it can be."""
    best = None
    for _ in range(tries):
        a = clock()
        st, out = tool(run, [os.path.join(HERE, "guest.sh"), "--timeout", "15",
                             'cat /proc/uptime; date "+%Y/%m/%d %H:%M:%S"'])
        b = clock()
        w = out.split("\n")
        try:
            up = float(w[0].split()[0])
        except (IndexError, ValueError):
            continue
        if st == 0 and (best is None or b - a < best[3]) and len(w) > 1 and re.fullmatch(r"\d{4}/\d\d/\d\d \d\d:\d\d:\d\d", w[1].strip()):
            best = ((a + b) / 2, int(up * 10000), w[1].strip(), b - a)
    if best is None:
        raise Failed("the unit does not answer (tools/guest.sh)")
    return best[:3]


def collect_script(since_date, since_ticks, seconds, remote, busybox=BUSYBOX, log_dir="/log_data/dltlog"):
    """The command that gathers the lines since then into a gzip file in the unit.  One file per
    call of the converter: it ends at a file a reset cut off."""
    q = probe_reply.q
    return "; ".join([
        "B=%s" % q(busybox), "cd %s || exit 3" % q(log_dir),
        'for f in $("$B" ls | "$B" grep "\\.dlt$" | "$B" tail -n %d); do dlt-convert -a "$f" 2>/dev/null; done'
        ' | "$B" awk -v d=%s -v t=%d \'$4 ~ /^[0-9]+$/ && ($2 " " $3) >= d && $4 + 0 >= t\' | "$B" gzip -c > %s'
        % (int(seconds / 8) + 5, q(since_date), since_ticks, q(remote)),
        '"$B" stat -c %%s %s' % q(remote)])


def run_plan(run, plan, slot, frames, out, sleep=time.sleep, clock=time.time, tool=tool, bus=canbridge.bus):
    """Send the plan, copy the log of that stretch out.  Returns (lines, estimated slot starts in
    0.1 ms of the unit's uptime)."""
    host0, up0, date0 = uptime(run, clock=clock, tool=tool)
    try:
        s = bus(run)
    except canbridge.NoBus as e:
        raise Failed(str(e))
    with s:
        status = canbridge.ask(s)
        if status is None or "relay=answered" not in status:
            raise Failed("the CAN bridge has no answer from the unit's relay (%s)" % (status or "no status"))
        t0 = clock() + 0.3
        starts = []
        for i, (label, can_id, data) in enumerate(plan):
            at = t0 + i * slot
            wait = at - clock()
            if wait > 0:
                sleep(wait)
            starts.append(up0 + int((clock() - host0) * 10000))
            if can_id is None:
                continue
            line = (canbridge.format_frame(can_id, data) + "\n").encode()
            for k in range(frames):
                s.sendall(line)
                if k + 1 < frames:
                    sleep(GAP)
        wait = t0 + len(plan) * slot + 1.0 - clock()
        if wait > 0:
            sleep(wait)
    remote = "/tmp/canscan-%d.gz" % os.getpid()
    script = collect_script(date0, up0 - 20000, len(plan) * slot + 5, remote)
    st, text = tool(run, [os.path.join(HERE, "guest.sh"), "--timeout", "240", script], 240)
    if st != 0:
        raise Failed("the log could not be gathered in the unit (status %d)" % st)
    st, text = tool(run, [os.path.join(HERE, "pull.sh"), remote, out], 300)
    tool(run, [os.path.join(HERE, "guest.sh"), "--timeout", "15", "rm -f %s" % remote])
    local = os.path.join(out, os.path.basename(remote))
    if st != 0 or not os.path.exists(local):
        raise Failed("the log could not be copied out of the unit (tools/pull.sh, status %d)" % st)
    final = os.path.join(out, "log.txt.gz")
    os.replace(local, final)
    with gzip.open(final, "rt", errors="replace") as f:
        return f.read().split("\n"), starts


def listened_ids(run, tool=tool):
    st, out = tool(run, [os.path.join(HERE, "can.sh"), "ids"])
    ids = set()
    for line in out.split("\n"):
        m = re.match(r"\d+ ids?: (.*)", line)
        if m:
            ids.update(int(x, 16) for x in m.group(1).split())
    if st != 0 or not ids:
        raise Failed("the ids the firmware listens to could not be listed (tools/can.sh ids)")
    return sorted(ids)


def report(d, meta, plan, lines, starts, out=None):
    out = out or sys.stdout
    slots, exact = place(lines, plan, starts, int(meta["slot"] * 10000))
    sent = sum(1 for p in plan if p[1] is not None)
    how = ("%d of %d slots placed by the frame's own log line, the others by the host's clock" % (exact, sent)
           if exact else "no frame was logged as it arrived: slots placed by the host's clock (a few tenths of a second off)")
    if meta["mode"] == "bits":
        result = analyse(plan, slots)
        head = "CAN id %s, base %s: %d slots with a frame, %.1f s each, the frame %d times per slot, %d pass%s over the bits\n%s" % (
            meta["id"], meta["base"], sent, meta["slot"], meta["frames"], result["passes"],
            "" if result["passes"] == 1 else "es", how)
        text = table(head, result)
    else:
        rows, text = who_table(plan, slots)
        result = {"ids": rows}
        text = ["%d ids, one frame %s each, %.1f s per id\n%s" % (sent, PATTERN.hex(" "), meta["slot"], how)] + text
    result["placed_by_frame"] = exact
    with open(os.path.join(d, "result.json"), "w") as f:
        json.dump({"meta": meta, "result": result}, f, indent=1)
    out.write("\n".join(text) + "\nwritten: %s\n" % os.path.join(d, "result.json"))


def load(d):
    with open(os.path.join(d, "run.json")) as f:
        j = json.load(f)
    plan = [(l, i, bytes.fromhex(x)) for l, i, x in j["plan"]]
    with gzip.open(os.path.join(d, "log.txt.gz"), "rt", errors="replace") as f:
        lines = f.read().split("\n")
    return j["meta"], plan, lines, j["starts"]


def main(argv, sleep=time.sleep, clock=time.time):
    args, opt = list(argv), {"slot": SLOT, "frames": FRAMES, "passes": PASSES, "base": "00" * 8, "out": None}
    words = []
    try:
        while args:
            a = args.pop(0)
            if a in ("--slot", "--frames", "--passes", "--base", "--out", "--analyse") and args:
                opt[a[2:]] = args.pop(0)
            elif a.startswith("-"):
                raise ValueError(a)
            else:
                words.append(a)
        opt["slot"], opt["frames"], opt["passes"] = float(opt["slot"]), int(opt["frames"]), int(opt["passes"])
        base = bytes.fromhex(opt["base"])
        if "analyse" in opt:
            if words:
                raise ValueError("--analyse takes a directory only")
        elif not words or words[0] not in ("bits", "who") or (words[0] == "bits" and len(words) != 2) \
                or len(base) != 8 or not 0.3 <= opt["slot"] <= 60 or not 1 <= opt["frames"] <= 20 \
                or not 1 <= opt["passes"] <= 5 or opt["frames"] * GAP > opt["slot"]:
            raise ValueError("arguments")
        ids = [int(w, 16) for w in words[1:]]
        if any(i > canbridge.CAN_EFF_MASK for i in ids):
            raise ValueError("id")
    except ValueError:
        sys.stderr.write(__doc__.split("\n\n")[1] + "\n(the head of tools/canscan.py says what the two do)\n")
        return 1
    try:
        if "analyse" in opt:
            d = opt["analyse"]
            meta, plan, lines, starts = load(d)
        else:
            run = os.path.realpath(os.environ.get("RUN") or os.path.join(ROOT, "run"))
            if not os.path.exists(os.path.join(run, "sh.sock")):
                raise Failed("no unit is running in %s" % run)
            if words[0] == "bits":
                plan = plan_bits(ids[0], base, opt["slot"], opt["passes"])
                meta = {"mode": "bits", "id": "%03x" % ids[0], "base": base.hex()}
            else:
                plan = plan_who(ids or listened_ids(run), opt["slot"])
                meta = {"mode": "who"}
            meta.update(slot=opt["slot"], frames=opt["frames"], passes=opt["passes"] if words[0] == "bits" else 1)
            d = opt["out"] or os.path.join(run, "canscan-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
            os.makedirs(d, exist_ok=True)
            sys.stderr.write("%d slots of %.1f s: about %d s, then the log is copied out\n" % (
                len(plan), opt["slot"], len(plan) * opt["slot"] + 3))
            lines, starts = run_plan(run, plan, opt["slot"], opt["frames"], d, sleep=sleep, clock=clock)
            with open(os.path.join(d, "run.json"), "w") as f:
                json.dump({"meta": meta, "plan": [(l, i, x.hex()) for l, i, x in plan], "starts": starts}, f)
        report(d, meta, plan, lines, starts)
    except (Failed, OSError, KeyError, ValueError) as e:
        sys.stderr.write("!! %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
