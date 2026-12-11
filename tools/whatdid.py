#!/usr/bin/env python3
"""What does this button do?  Watch the unit while one thing is done to it, and report what it
did that it does not do by itself: what it told and asked the microcontroller, which CAN frames it
sent, and which lines its applications logged.

    tools/whatdid.py [--before S] [--settle S] [--out DIR] -- <command…>
                                     the thing is a command, e.g.
                                       tools/whatdid.py -- tools/hwkey.sh setup
                                       tools/whatdid.py -- sudo python3 tools/touch.py tap 1700 200
    tools/whatdid.py [--before S] [--settle S] [--out DIR] --hand [SECONDS]
                                     the thing is done by hand in the unit's window: it says when to
                                     start and waits for Enter (or, with SECONDS, that long)
    tools/whatdid.py --analyse DIR
    RUN=<dir> selects the unit (default run/).

First the unit is left alone for --before seconds (default 10): whatever it logs and sends then
is its own chatter.  Then the thing is done, and --settle seconds (default 3) are given for the
reactions.  Reported is what came in that second stretch and not in the first:
  - frames between head unit and microcontroller (the emulator's trace), with their names; the
    CAN frames among them (0400) are shown as id and data,
  - log line kinds per application (a line with its numbers taken out), most frequent first.
The result (and the copied log, which is the firmware's text) goes to <run>/whatdid-<UTC time>/.

What it rests on: the applications log what they do; lines are told apart by the unit's uptime
stamp, matched to the host's clock within a few tenths of a second; something the unit does on
its own once a minute can fall into the watched stretch and look like a reaction - do it twice
when it matters.  A reply the emulator made up (source default_ask or echo) is marked: what the
unit does with made-up data says little.

Exit status: 0; 1 when the unit cannot be reached or the command line is wrong.
"""
import collections
import gzip
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.dont_write_bytecode = True
sys.path[:0] = [HERE, os.path.join(ROOT, "mcu")]
import canscan                      # noqa: E402  (the unit's clock, copying the log, line kinds)

BEFORE, SETTLE = 10.0, 3.0
PLACEHOLDER_SOURCES = ("default_ask", "echo")


def trace_records(path, t_from, t_to):
    """The frames of the emulator's trace between two host times."""
    out = []
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("dir") in ("rx", "tx") and isinstance(r.get("t"), (int, float)) \
                        and t_from <= r["t"] < t_to:
                    out.append(r)
    except OSError:
        pass
    return out


def frame_key(r):
    return r["dir"], r.get("op", ""), r.get("data", "")


def describe(r):
    """One frame as text; a 0400 frame as the CAN frame it carries."""
    op, data = r.get("op", "?"), r.get("data", "")
    arrow = "unit -> micom" if r["dir"] == "rx" else "micom -> unit"
    if r["dir"] == "rx" and op == "0400" and len(data) >= 6:
        b = bytes.fromhex(data)
        n = min(b[2], len(b) - 3)
        return "unit -> car    CAN %03x [%d] %s" % ((b[0] << 8) | b[1], n, b[3:3 + n].hex(" "))
    made_up = "  (made up: %s)" % r["src"] if r.get("src") in PLACEHOLDER_SOURCES else ""
    shown = " ".join(data[i:i + 2] for i in range(0, min(len(data), 48), 2)) + (" ..." if len(data) > 48 else "")
    return "%s  %s %-30s [%d] %s%s" % (arrow, op, (r.get("name") or "")[:30], len(data) // 2, shown, made_up)


def frame_kind(r):
    """What a frame is apart from its data: direction and opcode, for a CAN frame also its id."""
    return r["dir"], r.get("op", ""), r.get("data", "")[:4] if r.get("op") == "0400" else ""


def new_frames(quiet, action):
    """[(text, count)] of the frames of the action stretch that the quiet stretch did not have,
    in the order they first came.  A frame whose opcode (or CAN id) was there before with other
    data - a counter, a clock - is listed after the others and says so."""
    known = {frame_key(r) for r in quiet}
    known_kinds = {frame_kind(r) for r in quiet}
    new, changed = collections.OrderedDict(), collections.OrderedDict()
    for r in action:
        if frame_key(r) in known:
            continue
        if frame_kind(r) in known_kinds:
            text = describe(r) + "  (sent before too, with other data)"
            changed[text] = changed.get(text, 0) + 1
        else:
            text = describe(r)
            new[text] = new.get(text, 0) + 1
    return list(new.items()) + list(changed.items())


def new_kinds(lines, ticks_quiet, ticks_action):
    """{application: [(line kind, count)]} for the line kinds of the action stretch that the quiet
    stretch did not have.  The stretches are (from, to) in the log's uptime unit."""
    quiet, action = set(), collections.Counter()
    for line in lines:
        p = canscan.parse(line)
        if not p:
            continue
        ticks, apid, ctid, text = p
        key = (apid, ctid, canscan.probe_reply.template(text)[0])
        if ticks_quiet[0] <= ticks < ticks_quiet[1]:
            quiet.add(key)
        elif ticks_action[0] <= ticks < ticks_action[1]:
            action[key] += 1
    out = {}
    for (apid, ctid, kind), n in action.items():
        if (apid, ctid, kind) not in quiet:
            out.setdefault("%s %s" % (apid, ctid), []).append((kind, n))
    return {who: sorted(rows, key=lambda r: (-r[1], r[0])) for who, rows in sorted(out.items())}


def report(result, limit=12):
    out = ["watched: %.1f s alone, then %.1f s with: %s" % (result["before"], result["during"], result["what"])]
    if result["frames"]:
        out.append("frames that were not there before:")
        out += ["  %s%s" % (text, "  x%d" % n if n > 1 else "") for text, n in result["frames"][:60]]
        if len(result["frames"]) > 60:
            out.append("  (%d more: result.json)" % (len(result["frames"]) - 60))
    else:
        out.append("no frame between unit and microcontroller that was not there before")
    kinds = result["kinds"]
    if kinds:
        out.append("log line kinds that were not there before (%d in %d applications):" % (
            sum(len(v) for v in kinds.values()), len(kinds)))
        for who, rows in sorted(kinds.items(), key=lambda kv: -len(kv[1])):
            out.append("  %s  (%d)" % (who, len(rows)))
            out += ["      %s%s" % (canscan.cut(kind, 140), "  x%d" % n if n > 1 else "") for kind, n in rows[:limit]]
            if len(rows) > limit:
                out.append("      (%d more: result.json)" % (len(rows) - limit))
    else:
        out.append("no log line kind that was not there before")
    return out


def watch(run, what, act, before, settle, out, sleep=time.sleep, clock=time.time, tool=canscan.tool):
    """Leave the unit alone, do the thing (act()), let it settle, copy the log out.  Returns the
    result dict."""
    host0, up0, date0 = canscan.uptime(run, clock=clock, tool=tool)
    t_quiet = clock()
    sleep(before)
    t_act = clock()
    act()
    sleep(settle)
    t_end = clock()
    sleep(0.5)                                   # the log daemon writes a moment after the application
    remote = "/tmp/whatdid-%d.gz" % os.getpid()
    script = canscan.collect_script(date0, up0 - 20000, t_end - host0 + 5, remote)
    st, _ = tool(run, [os.path.join(HERE, "guest.sh"), "--timeout", "240", script], 240)
    if st != 0:
        raise canscan.Failed("the log could not be gathered in the unit (status %d)" % st)
    st, _ = tool(run, [os.path.join(HERE, "pull.sh"), remote, out], 300)
    tool(run, [os.path.join(HERE, "guest.sh"), "--timeout", "15", "rm -f %s" % remote])
    local = os.path.join(out, os.path.basename(remote))
    if st != 0 or not os.path.exists(local):
        raise canscan.Failed("the log could not be copied out of the unit (tools/pull.sh, status %d)" % st)
    os.replace(local, os.path.join(out, "log.txt.gz"))
    ticks = lambda t: up0 + int((t - host0) * 10000)        # noqa: E731
    meta = {"what": what, "before": round(t_act - t_quiet, 1), "during": round(t_end - t_act, 1),
            "host": [t_quiet, t_act, t_end], "ticks": [ticks(t_quiet), ticks(t_act), ticks(t_end)]}
    with open(os.path.join(out, "run.json"), "w") as f:
        json.dump(meta, f)
    return analyse(out, os.path.join(run, "mcu.trace.jsonl"))


def analyse(d, trace=None):
    with open(os.path.join(d, "run.json")) as f:
        meta = json.load(f)
    with gzip.open(os.path.join(d, "log.txt.gz"), "rt", errors="replace") as f:
        lines = f.read().split("\n")
    kept = os.path.join(d, "trace.jsonl")
    if trace is not None:                        # keep the stretch of the trace with the result
        with open(kept, "w") as f:
            for r in trace_records(trace, meta["host"][0], meta["host"][2] + 1):
                f.write(json.dumps(r) + "\n")
    tq, ta, te = meta["host"]
    kq, ka, ke = meta["ticks"]
    result = dict(meta, frames=new_frames(trace_records(kept, tq, ta), trace_records(kept, ta, te + 1)),
                  kinds=new_kinds(lines, (kq, ka - 3000), (ka - 3000, ke + 10000)))
    with open(os.path.join(d, "result.json"), "w") as f:
        json.dump(result, f, indent=1)
    return result


def main(argv, sleep=time.sleep, clock=time.time):
    args, before, settle, out, command, hand, analyse_dir = list(argv), BEFORE, SETTLE, None, None, None, None
    try:
        while args:
            a = args.pop(0)
            if a == "--":
                command, args = args, []
            elif a in ("--before", "--settle") and args:
                v = float(args.pop(0))
                if not 0 <= v <= 600:
                    raise ValueError(a)
                before, settle = (v, settle) if a == "--before" else (before, v)
            elif a == "--out" and args:
                out = args.pop(0)
            elif a == "--analyse" and args:
                analyse_dir = args.pop(0)
            elif a == "--hand":
                hand = float(args.pop(0)) if args and args[0].replace(".", "", 1).isdigit() else 0.0
            else:
                raise ValueError(a)
        if (command is not None) + (hand is not None) + (analyse_dir is not None) != 1 or command == []:
            raise ValueError("what to watch")
    except ValueError:
        sys.stderr.write(__doc__.split("\n\n")[1] + "\n(the head of tools/whatdid.py says more)\n")
        return 1
    try:
        if analyse_dir:
            result = analyse(analyse_dir)
            d = analyse_dir
        else:
            run = os.path.realpath(os.environ.get("RUN") or os.path.join(ROOT, "run"))
            if not os.path.exists(os.path.join(run, "sh.sock")):
                raise canscan.Failed("no unit is running in %s" % run)
            d = out or os.path.join(run, "whatdid-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
            os.makedirs(d, exist_ok=True)
            if command:
                what = " ".join(command)

                def act():
                    p = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                       env=dict(os.environ, RUN=run))
                    if p.returncode != 0:
                        sys.stderr.write("!! the command ended with status %d: %s\n" % (
                            p.returncode, (p.stderr or p.stdout).strip().split("\n")[-1][:120]))
            else:
                what = "what was done by hand"

                def act():
                    if hand:
                        sys.stderr.write(">> do it now: %.0f s\n" % hand)
                        sleep(hand)
                    else:
                        sys.stderr.write(">> do it now, then press Enter\n")
                        sys.stdin.readline()
            sys.stderr.write("leaving the unit alone for %.0f s\n" % before)
            result = watch(run, what, act, before, settle, d, sleep=sleep, clock=clock)
        print("\n".join(report(result)))
        print("written: %s" % os.path.join(d, "result.json"))
    except (canscan.Failed, OSError, KeyError, ValueError) as e:
        sys.stderr.write("!! %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
