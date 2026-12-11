#!/usr/bin/env python3
"""Boot health of a running unit: one screen of numbers from the firmware's own records.

    tools/boothealth.py [--window SECONDS] [--wait] [--save] [--json]

    --window N   the part of the boot that is counted: its first N seconds (default 120)
    --wait       when the unit is younger than the window, wait until it is not
    --save       store the numbers as the baseline of this unit (refused for a part of a window)
    --json       print the numbers as JSON instead of the table
    RUN=<dir>    the run directory (default run/)

Counted over the same window of every boot, so that two boots can be compared:

    boot-complete        seconds from the start of the boot to the launcher's 0191
                         (SetETCAppBootComplete), from the emulator's trace
    application restarts the launcher's deregistration records (/log_data/backtrace/
                         AppManager_info.txt, after its last start line), by application and signal
    [TIMEOUT] lines      registration deadlines the launcher reports in the firmware's log (DLT)
    micom timeouts       requests the micom daemon gave up on (connectioTimeOut in the DLT log)
    failed units         systemctl --failed (not limited to the window)
    Smack denials        /log_data/audit/audit.log, by subject, object and access
    placeholder replies  answers the emulator made up (sources default_ask and echo), and how
                         many different opcodes got one
    reset requests       01aa since the emulator started (not limited to the window; a reset
                         asked for with "tools/mcuctl.sh reset" is not one)
    crash records        files under /log_data/backtrace written in this boot, the launcher's two
                         running records aside (not limited to the window)
    firmware log lines   DLT lines stored in the window, and who wrote most of them
    /log_data used       KiB in use on the log partition now (not limited to the window)

The baseline is kept per unit state in <run>/boothealth.json, which is not part of the repository.
With a baseline the table shows it and the change next to each number; nothing is judged.

What the window rests on: the unit's clock is taken to run on from its start (the boot's records
are told from older ones in the same files by their time stamps), and the emulator's trace is
matched to the boot by its last "connected" or "reset-done" mark.

Exit status: 0, or 1 when the unit cannot be asked (not running, no answer) or the baseline is not saved.
"""
import datetime
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WINDOW = 120
PLACEHOLDER_SOURCES = ("default_ask", "echo")
RESET_BY_CONTROL = "asked for on the control socket"     # mcu_emu.py's reason for "mcuctl.sh reset": not the firmware's
LAUNCHER_RUNNING_RECORDS = ("AppManager_info.txt", "AppManager_deregister.txt")
TOP = 5                                     # rows shown of each breakdown

# ---- the unit's side ---------------------------------------------------------------------------
# One call of the observer shell prints everything, as sections that start with a line "@name".
# The awk programs are constants of their own so that the tests can run them on made-up records.

# the launcher's record: what follows its last start line; of that, the start and the deregistrations
AWK_LAUNCHER = r'''/start PWD\[/ { n = 0 }
{ l[n++] = $0 }
END { for (i = 0; i < n; i++) {
        if (l[i] ~ /start PWD\[/) { s = l[i]; sub(/^.*\| */, "", s); print "start | " s }
        else if (l[i] ~ /deregistration\(\)/) print l[i] } }'''

# Smack denials between the epoch seconds b and e (field separator: "(" and "."); at most max lines
AWK_AUDIT = r'''/lsm=SMACK/ && /action=denied/ && $2 + 0 >= b && $2 + 0 <= e { n++; if (n <= max) print }
END { print "@audit_total " n + 0 }'''

# DLT lines as dlt-convert -a prints them: index, date, time, ticks (0.1 ms since the unit started),
# counter, ECU, application, context, ...  Counted from the date and time b on, up to w ticks.
AWK_DLT = r'''$2 ~ /^[0-9][0-9][0-9][0-9]\/[0-9][0-9]\/[0-9][0-9]$/ && $4 ~ /^[0-9]+$/ {
  if (($2 " " $3) < b || $4 + 0 > w) next
  n++; c[$7 " " $8]++
  if ($0 ~ /\[TIMEOUT\]/) { if (t++ < max) print "T " $0 }
  else if ($0 ~ /connectioTimeOut/) m++
}
END { print "N " n + 0; print "M " m + 0; for (k in c) print "C " c[k], k }'''

# offline trace files that can hold lines of the window: name stamp (their start) not after e
AWK_DLT_FILES = r'''$(NF-1) <= e'''


def q(s):
    return "'" + s.replace("'", "'\\''") + "'"


def guest_script(window, busybox="/usr/src/vmkit/bin/busybox"):
    return "\n".join([
        "B=%s; W=%d" % (q(busybox), window),
        'now=$("$B" date +%s); up=$("$B" cut -d. -f1 /proc/uptime); boot=$((now - up)); end=$((boot + W))',
        'echo "@now $now"; echo "@uptime $up"',
        'echo "@bootlocal $("$B" date -d @$boot "+%Y-%m-%d %H:%M:%S")"',
        'echo "@failed"',
        '"$B" timeout -s KILL 20 systemctl --failed --no-legend --no-pager 2>/dev/null |'
        ' "$B" awk \'{ print ($1 ~ /\\.[a-z]+$/) ? $1 : $2 }\'',
        'echo "@logdata"; "$B" df -k /log_data 2>/dev/null | "$B" tail -n 1',
        'echo "@launcher"; f=/log_data/backtrace/AppManager_info.txt',
        '[ ! -r $f ] || "$B" awk %s $f' % q(AWK_LAUNCHER),
        'echo "@backtrace"',
        '"$B" find /log_data/backtrace -type f -exec "$B" stat -c "%Y %n" {} + 2>/dev/null',
        'echo "@audit"; f=/log_data/audit/audit.log',
        '[ ! -r $f ] || "$B" awk -F"[(.]" -v b=$boot -v e=$end -v max=2000 %s $f' % q(AWK_AUDIT),
        'echo "@dlt"',
        'if cd /log_data/dltlog 2>/dev/null; then',
        '  "$B" find . -name "*.dlt" -mmin -$((up / 60 + 2)) | "$B" sort |'
        ' "$B" awk -F. -v e="$("$B" date -d @$end +%%Y%%m%%d_%%H%%M%%S)" %s |' % q(AWK_DLT_FILES),
        # one file per call: the converter ends at a file a reset cut off and leaves out the rest
        '  while read -r f; do dlt-convert -a "$f" 2>/dev/null; done |'
        ' "$B" awk -v b="$("$B" date -d @$boot "+%%Y/%%m/%%d %%H:%%M:%%S")" -v w=$((W * 10000)) -v max=500 %s' % q(AWK_DLT),
        'fi',
        'echo "@end"',
    ])


def sections(text):
    """The observer shell's output as {name: (rest of the "@name" line, [lines])}."""
    out, cur = {}, None
    for line in text.replace("\r", "").split("\n"):
        if line.startswith("@"):
            name, _, rest = line[1:].partition(" ")
            cur = out[name] = (rest.strip(), [])
        elif cur is not None and line.strip():
            cur[1].append(line)
    return out


RE_DEREG = re.compile(r"a_nSigNum\[(-?\d+)\] a_strName\[([^\]]*)\].*\((\d{4}-\d\d-\d\d)\)(\d\d:\d\d:\d\d)")
RE_AUDIT = re.compile(r'subject="([^"]*)" object="([^"]*)" requested=(\S+)')
RE_TIMEOUT = re.compile(r"\[TIMEOUT\] \[(\d+) Group\] AppID : (\d+)")


def launcher_restarts(lines, bootlocal, window):
    """{"<application> (signal n)": count} of the deregistrations in the window after bootlocal
    (a naive datetime in the unit's time, as the records are)."""
    out = {}
    end = bootlocal + datetime.timedelta(seconds=window)
    for line in lines:
        m = RE_DEREG.search(line)
        if not m:
            continue
        try:
            t = datetime.datetime.strptime(m.group(3) + " " + m.group(4), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if bootlocal <= t <= end:
            k = "%s (signal %s)" % (m.group(2), m.group(1))
            out[k] = out.get(k, 0) + 1
    return out


def audit_denials(lines):
    out = {}
    for line in lines:
        m = RE_AUDIT.search(line)
        k = "%s -> %s (%s)" % m.groups() if m else "(not understood)"
        out[k] = out.get(k, 0) + 1
    return out


def dlt_numbers(lines):
    """(lines stored, micom timeouts, {writer: lines}, {"application id n (group g)": [TIMEOUT] lines})
    from the output of AWK_DLT; None when the section is empty (no log, or no converter)."""
    total = micom = None
    writers, timeouts = {}, {}
    for line in lines:
        kind, _, rest = line.partition(" ")
        if kind == "N" and rest.strip().isdigit():
            total = int(rest)
        elif kind == "M" and rest.strip().isdigit():
            micom = int(rest)
        elif kind == "C":
            n, _, who = rest.partition(" ")
            if n.isdigit():
                writers[who.strip() or "(none)"] = int(n)
        elif kind == "T":
            m = RE_TIMEOUT.search(rest)
            k = "application id %s (group %s)" % (m.group(2), m.group(1)) if m else "(not understood)"
            timeouts[k] = timeouts.get(k, 0) + 1
    if total is None:
        return None
    return total, micom or 0, writers, timeouts


def crash_records(lines, boot):
    """Names of the files under the backtrace directory written since boot (epoch seconds)."""
    out = []
    for line in lines:
        mt, _, name = line.partition(" ")
        if mt.isdigit() and int(mt) >= boot and os.path.basename(name) not in LAUNCHER_RUNNING_RECORDS:
            out.append(name.replace("/log_data/backtrace/", ""))
    return sorted(out)


def request_op(op):
    """The request's opcode for a reply's ("8211" -> "0211"); anything else as it is."""
    try:
        return "%04x" % (int(str(op), 16) & 0x7fff)
    except ValueError:
        return str(op)


def trace_numbers(path, window):
    """From the emulator's trace: seconds to boot-complete (None: not seen), placeholder replies
    and opcodes in the window, reset requests since the emulator started.  {} without a trace."""
    start = None          # time of the mark the running boot began with
    session = []          # the records since the emulator started
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict) or not isinstance(r.get("t"), (int, float)):
                    continue
                if r.get("dir") == "mark" and r.get("name") == "emulator-start":
                    session, start = [], None
                session.append(r)
    except OSError:
        return {}
    resets = 0
    for r in session:
        if r.get("dir") == "mark":
            if r.get("name") in ("connected", "reset-done"):
                start = r["t"]
            elif r.get("name") == "reset-requested" and r.get("reason") != RESET_BY_CONTROL:
                resets += 1
    if start is None:
        return {"reset requests": resets}
    complete, replies, ops = None, 0, {}
    for r in session:
        if r["t"] < start:
            continue
        if r.get("dir") == "rx" and r.get("op") == "0191" and complete is None:
            complete = round(r["t"] - start, 1)
        if r.get("dir") == "tx" and r.get("src") in PLACEHOLDER_SOURCES and r["t"] <= start + window:
            replies += 1
            k = ("%s %s" % (request_op(r.get("op")), r.get("name") or "")).strip()
            ops[k] = ops.get(k, 0) + 1
    return {"boot-complete (s)": complete, "placeholder replies": replies, "placeholder opcodes": len(ops),
            "reset requests": resets, "_placeholders": ops}


def measure(text, trace_path, window):
    """The numbers of one boot from the observer shell's output and the emulator's trace:
    {"uptime", "window", "partial", "numbers": {label: n or None}, "lists": {label: {name: n}}}.
    Raises ValueError when the output is not the script's."""
    s = sections(text)
    if "end" not in s or "uptime" not in s or "now" not in s:
        raise ValueError("the unit's answer is incomplete")
    try:
        now, up = int(s["now"][0]), int(s["uptime"][0])
        bootlocal = datetime.datetime.strptime(s["bootlocal"][0], "%Y-%m-%d %H:%M:%S")
    except (KeyError, ValueError):
        raise ValueError("the unit's answer is incomplete")
    numbers, lists = {}, {}
    tr = trace_numbers(trace_path, window)
    numbers["boot-complete (s)"] = tr.get("boot-complete (s)")
    restarts = launcher_restarts(s.get("launcher", ("", []))[1], bootlocal, window)
    numbers["application restarts"] = sum(restarts.values()) if s.get("launcher", ("", []))[1] else None
    lists["application restarts"] = restarts
    d = dlt_numbers(s.get("dlt", ("", []))[1])
    numbers["[TIMEOUT] lines"] = sum(d[3].values()) if d else None
    lists["[TIMEOUT] lines"] = d[3] if d else {}
    numbers["micom timeouts"] = d[1] if d else None
    failed = s.get("failed", ("", []))[1]
    numbers["failed units"] = len(failed)
    lists["failed units"] = {u.strip(): 1 for u in failed}
    audit = [l for l in s.get("audit", ("", []))[1]]
    total = s.get("audit_total", ("", []))[0]
    numbers["Smack denials"] = int(total) if total.isdigit() else None
    lists["Smack denials"] = audit_denials(audit)
    numbers["placeholder replies"] = tr.get("placeholder replies")
    numbers["placeholder opcodes"] = tr.get("placeholder opcodes")
    lists["placeholder replies"] = tr.get("_placeholders", {})
    numbers["reset requests"] = tr.get("reset requests")
    crashes = crash_records(s.get("backtrace", ("", []))[1], now - up)
    numbers["crash records"] = len(crashes)
    lists["crash records"] = {c: 1 for c in crashes}
    numbers["firmware log lines"] = d[0] if d else None
    lists["firmware log lines"] = d[2] if d else {}
    df = (s.get("logdata", ("", [""]))[1] or [""])[-1].split()
    used = [x for x in df if x.isdigit()]
    numbers["/log_data used (KiB)"] = int(used[1]) if len(used) >= 3 else None
    return {"uptime": up, "window": window, "partial": up < window, "numbers": numbers, "lists": lists}


# ---- the table ---------------------------------------------------------------------------------
NAMES_ONLY = ("failed units", "crash records")      # lists whose rows are names, not counts


def fmt(v):
    if v is None:
        return "-"
    return ("%.1f" % v) if isinstance(v, float) else str(v)


def change(now, base):
    if now is None or base is None:
        return ""
    d = now - base
    if isinstance(d, float):
        return "%+.1f" % d if abs(d) >= 0.05 else "0"
    return "%+d" % d if d else "0"


def table(result, baseline=None):
    """The lines of the report.  baseline: an earlier result for the same unit state, or None."""
    b_num = (baseline or {}).get("numbers", {})
    b_lists = (baseline or {}).get("lists", {})
    rows = []
    for label, v in result["numbers"].items():
        rows.append((label, fmt(v), fmt(b_num.get(label)) if baseline else "",
                     change(v, b_num.get(label)) if baseline else ""))
        now_l, base_l = result["lists"].get(label, {}), b_lists.get(label, {}) if baseline else {}
        names = sorted(set(now_l) | set(base_l), key=lambda k: (-now_l.get(k, 0), -base_l.get(k, 0), k))
        if label in NAMES_ONLY:
            for k in names:
                mark = "" if not baseline or (k in now_l and k in base_l) else ("new" if k in now_l else "gone")
                rows.append(("  " + k, "", "", mark))
        else:
            shown = [k for k in names if k in now_l][:TOP]
            shown += [k for k in names if k not in now_l and k in base_l][:max(0, TOP - len(shown))]
            for k in shown:
                rows.append(("  " + k, fmt(now_l.get(k, 0)), fmt(base_l.get(k, 0)) if baseline else "",
                             change(now_l.get(k, 0), base_l.get(k, 0)) if baseline else ""))
            if len(names) > len(shown):
                rows.append(("  (%d more)" % (len(names) - len(shown)), "", "", ""))
    w = max(len(r[0]) for r in rows) + 2
    head = "%-*s %10s" % (w, "", "now") + ("  %10s  %8s" % ("baseline", "change") if baseline else "")
    out = [head]
    for label, now, base, ch in rows:
        line = "%-*s %10s" % (w, label, now)
        if baseline:
            line += "  %10s  %8s" % (base, ch)
        elif ch:
            line += "  " + ch
        out.append(line.rstrip())
    return out


# ---- the program -------------------------------------------------------------------------------
def unit_name(run):
    """The overlay the unit of this run directory runs on (its name without .qcow2), or "unit"."""
    try:
        ps = subprocess.run(["pgrep", "-af", "qemu-system-x86_64"], capture_output=True, text=True).stdout
    except OSError:
        return "unit"
    for line in ps.splitlines():
        if os.path.join(run, "qmp.sock") in line:
            m = re.search(r"file=%s/([^/,\s]+)\.qcow2" % re.escape(run), line)
            if m:
                return m.group(1)
    return "unit"


def ask_unit(run, script, timeout=240):
    """(status, output) of the script run through tools/guest.sh."""
    env = dict(os.environ, RUN=run)
    p = subprocess.run([os.path.join(HERE, "guest.sh"), "--timeout", str(timeout), script],
                       capture_output=True, text=True, errors="replace", env=env)
    return p.returncode, p.stdout


def main(argv):
    window, wait, save, as_json = WINDOW, False, False, False
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--window" and args and args[0].isdigit() and int(args[0]) > 0:
            window = int(args.pop(0))
        elif a == "--wait":
            wait = True
        elif a == "--save":
            save = True
        elif a == "--json":
            as_json = True
        else:
            sys.stderr.write(__doc__.split("\n\n")[1] + "\n(the head of tools/boothealth.py says what is counted)\n")
            return 1
    run = os.path.realpath(os.environ.get("RUN") or os.path.join(os.path.dirname(HERE), "run"))
    if not os.path.exists(os.path.join(run, "sh.sock")):
        sys.stderr.write("!! no unit is running in %s\n" % run)
        return 1
    if wait:
        st, out = ask_unit(run, "cut -d. -f1 /proc/uptime", 20)
        up = out.strip().split("\n")[-1].strip() if st == 0 else ""
        if not up.isdigit():
            sys.stderr.write("!! the unit does not answer (observer shell status %d)\n" % st)
            return 1
        if int(up) < window + 3:
            time.sleep(window + 3 - int(up))
    st, out = ask_unit(run, guest_script(window))
    try:
        result = measure(out, os.path.join(run, "mcu.trace.jsonl"), window)
    except ValueError as e:
        sys.stderr.write("!! %s (observer shell status %d)\n" % (e, st))
        return 1
    unit = unit_name(run)
    store = os.path.join(run, "boothealth.json")
    try:
        with open(store) as f:
            baselines = json.load(f)
        if not isinstance(baselines, dict):
            baselines = {}
    except (OSError, ValueError):
        baselines = {}
    baseline = baselines.get(unit)
    if baseline is not None and (not isinstance(baseline, dict) or baseline.get("window") != window):
        note, baseline = "the saved baseline is for another window and is not shown", None
    else:
        note = None
    if as_json:
        print(json.dumps(dict(result, unit=unit), indent=1))
    else:
        part = "the first %d s of the boot" % window
        if result["partial"]:
            part = "its first %d s (younger than the window of %d s: the numbers are not final)" % (result["uptime"], window)
        print("boot health: %s, %s, up %d s, counted: %s" % (run, unit, result["uptime"], part))
        if baseline:
            print("baseline saved %s" % baseline.get("saved", "?"))
        elif note:
            print(note)
        print("\n".join(table(result, baseline)))
    if save:
        if result["partial"]:
            sys.stderr.write("!! not saved: the unit is younger than the window (--wait waits for it)\n")
            return 1
        baselines[unit] = dict(result, saved=time.strftime("%Y-%m-%d %H:%M:%S"))
        tmp = store + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(baselines, f, indent=1)
            os.replace(tmp, store)
        except OSError as e:
            sys.stderr.write("!! not saved: %s\n" % e)
            return 1
        print("saved as the baseline of %s in %s" % (unit, store))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
