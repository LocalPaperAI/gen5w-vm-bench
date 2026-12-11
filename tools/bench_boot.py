#!/usr/bin/env python3
"""Reproducible Gen5W VM boot benchmark harness.

Measures exact kernel-timestamped boot milestones, MCU 0x0191 boot-complete,
and post-boot health (apps, Smack denials, failed units) across N runs.
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(ROOT, "run")
CTL = "/usr/local/sbin/gen5w-vm-ctl"


def sh(cmd, check=False, timeout=60):
    p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"cmd failed ({p.returncode}): {cmd}\n{p.stdout}")
    return p.returncode, p.stdout


def guest(cmd, timeout=20):
    p = subprocess.run(
        [os.path.join(ROOT, "tools", "guest.sh"), cmd],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
    )
    return p.returncode, p.stdout


def parse_dmesg(text):
    ts = {}
    launcher_hits = []
    home_surf_hits = []
    standby_surf_hits = []

    patterns = [
        ("t_switch_root", r"vm-initramfs: switch_root ->"),
        ("t_esinit", r"Start esinit\.\.\."),
        ("t_fde_start", r"\[FDE\] \*\*\*\*\* FDE Start!!!"),
        ("t_fde_done", r"\[FDE\] \*\*\*\*\* FDE Complete!!!"),
        ("t_fsck_start", r"\[eMMC\] \*\*\*\*\* eMMC.*Check and Recovery Start!!!"),
        ("t_fsck_done", r"\[eMMC\] \*\*\*\*\* eMMC.*Check and Recovery Complete!!!"),
        ("t_systemd", r"systemd\[1\]: Successfully loaded Smack policies\."),
        ("t_smack_start", r"Starting Default SMACK setup\.\.\."),
        ("t_smack_done", r"finish check_label_final"),
        ("t_multi_user", r"Reached target Multi-User System\."),
        ("t_early_bg_exit", r"early-background exiting"),
    ]

    for line in text.splitlines():
        m = re.match(r"^\[\s*([0-9]+\.[0-9]+)\]\s*(.*)$", line)
        if not m:
            continue
        t = float(m.group(1))
        msg = m.group(2)
        for k, pat in patterns:
            if k not in ts and re.search(pat, msg):
                ts[k] = t
        if "Started HKMC Preminum AVN 2.1 -Launcher." in msg:
            launcher_hits.append(t)
        if "Surface id(1000), Weston surface W(1920), H(720)" in msg:
            standby_surf_hits.append(t)
        if "Surface id(1008), Weston surface W(1920), H(720)" in msg:
            home_surf_hits.append(t)

    if len(launcher_hits) >= 2:
        ts["t_dbuslaunch"] = launcher_hits[0]
        ts["t_launcher"] = launcher_hits[1]
    elif len(launcher_hits) == 1:
        ts["t_launcher"] = launcher_hits[0]

    if standby_surf_hits:
        ts["t_standby_surf"] = standby_surf_hits[0]
    if home_surf_hits:
        ts["t_home_surf_1"] = home_surf_hits[0]
        ts["t_home_surf_fg"] = home_surf_hits[-1]

    if "t_esinit" in ts and "t_early_bg_exit" in ts:
        ts["t_esinit_to_home"] = round(ts["t_early_bg_exit"] - ts["t_esinit"], 3)
    if "t_fde_start" in ts and "t_fde_done" in ts:
        ts["dur_fde"] = round(ts["t_fde_done"] - ts["t_fde_start"], 3)
    if "t_fsck_start" in ts and "t_fsck_done" in ts:
        ts["dur_fsck"] = round(ts["t_fsck_done"] - ts["t_fsck_start"], 3)
    if "t_systemd" in ts and "t_launcher" in ts:
        ts["dur_systemd_to_launcher"] = round(ts["t_launcher"] - ts["t_systemd"], 3)
    if "t_launcher" in ts and "t_early_bg_exit" in ts:
        ts["dur_launcher_to_home"] = round(ts["t_early_bg_exit"] - ts["t_launcher"], 3)
    return ts


def parse_mcu_boot(start_offset=0):
    trace_path = os.path.join(RUN, "mcu.trace.jsonl")
    if not os.path.exists(trace_path):
        return {}
    t0 = None
    first_0191 = None
    boot_0191 = {}
    with open(trace_path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if start_offset > 0 and start_offset <= size:
            f.seek(start_offset)
        for raw in f:
            line = raw.decode("utf-8", errors="ignore").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("dir") == "mark" and ev.get("name") in ("connected", "reset-done"):
                t0 = ev["t"]
                first_0191 = None
                boot_0191 = {}
            elif t0 is not None and ev.get("op") == "0191":
                dt = round(ev["t"] - t0, 3)
                d = ev.get("data", "")
                if first_0191 is None:
                    first_0191 = dt
                if d and d not in boot_0191:
                    boot_0191[d] = dt
    out = {}
    if first_0191 is not None:
        out["t_mcu_0191_first"] = first_0191
    for k, v in boot_0191.items():
        out[f"t_mcu_0191_{k}"] = v
    return out


def check_health():
    cmd = (
        'echo "@failed"; '
        'systemctl --failed --no-legend --no-pager 2>/dev/null | awk \'{print ($1 ~ /\\.[a-z]+$/) ? $1 : $2}\'; '
        'echo "@apps"; '
        'ps -ef | grep -E "/app/bin/|/usr/bin/weston|ioniqappd" | grep -v grep | '
        'awk \'{for(i=1;i<=NF;i++) if($i ~ /^\\/app\\/bin\\/|^\\/usr\\/bin\\/weston|ioniqappd/) {print $i; break}}\' | sort -u; '
        'echo "@smack"; '
        'up=$(cut -d. -f1 /proc/uptime); now=$(date +%s); boot=$((now - up)); '
        'if [ -r /log_data/audit/audit.log ]; then '
        'awk -F"[(.]" -v b=$boot \'/lsm=SMACK/ && /action=denied/ && $2+0 >= b {n++} END {print n+0}\' /log_data/audit/audit.log; '
        'else echo 0; fi; '
        'echo "@pon"; '
        'grep "Last Shutdown" /tmp/fs_log/fsck.log 2>/dev/null | head -n1; '
        'echo "@end"'
    )
    rc, out = guest(cmd, timeout=20)
    sec = None
    data = {"failed": [], "apps": [], "smack_denials": -1, "pon": ""}
    for line in out.replace("\r", "").splitlines():
        if line.startswith("@"):
            sec = line[1:].strip()
            continue
        s = line.strip()
        if not s:
            continue
        if sec == "failed":
            data["failed"].append(s)
        elif sec == "apps":
            data["apps"].append(os.path.basename(s))
        elif sec == "smack":
            try:
                data["smack_denials"] = int(s)
            except ValueError:
                pass
        elif sec == "pon":
            data["pon"] = s
    return data


def run_one(mods, clean_fs, settle_extra):
    if not mods:
        guest("rm -f /rw_data/applaunch-config.json 2>/dev/null; sync", timeout=10)
    if clean_fs:
        # Mark rw_data clean as on real graceful car shutdown before stopping
        guest("/sbin/tune2fs -i 0 /dev/mapper/rw_data_enc >/dev/null 2>&1; sync", timeout=15)

    sh(f"sudo -n {CTL} stop", check=True, timeout=30)
    time.sleep(0.5)

    load_before = round(os.getloadavg()[0], 2)
    args = ["sudo", "-n", CTL, "start", "--profile", "car"]
    if mods:
        args += ["--mods", mods]

    trace_path = os.path.join(RUN, "mcu.trace.jsonl")
    start_offset = os.path.getsize(trace_path) if os.path.exists(trace_path) else 0
    t_wall0 = time.monotonic()
    p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"start failed: {p.stdout}")

    # Poll ONLY host-side mcu.trace.jsonl tail during boot (zero guest CPU / serial observer effect!)
    deadline = t_wall0 + 90
    mcu = {}
    while time.monotonic() < deadline:
        mcu = parse_mcu_boot(start_offset)
        if "t_mcu_0191_04" in mcu or "t_mcu_0191_01" in mcu or "t_mcu_0191_05" in mcu:
            break
        time.sleep(0.2)

    # Give early-background ~1.0s after 0191_04 to exit, then read dmesg cleanly
    time.sleep(1.0)
    ts = {}
    for _ in range(20):
        rc, out = guest("dmesg", timeout=15)
        if rc == 0 and out:
            ts = parse_dmesg(out)
            if "t_early_bg_exit" in ts:
                break
        time.sleep(0.5)

    t_wall_ready = round(time.monotonic() - t_wall0, 2)

    if settle_extra > 0:
        time.sleep(settle_extra)
        mcu = parse_mcu_boot(start_offset)

    health = check_health()
    return {
        "host_load": load_before,
        "t_wall_ready": t_wall_ready,
        "dmesg": ts,
        "mcu": mcu,
        "health": health,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mods", default="")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--clean-fs", action="store_true",
                    help="Run tune2fs -i 0 before stop (simulates clean car sleep/shutdown)")
    ap.add_argument("--settle", type=float, default=6.0,
                    help="Extra seconds after Home visible before checking running apps")
    ap.add_argument("--label", default="")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    results = []
    for i in range(args.runs):
        r = run_one(args.mods, args.clean_fs, args.settle)
        results.append(r)
        d = r["dmesg"]
        m = r["mcu"]
        h = r["health"]
        print(
            f"[run {i+1}/{args.runs}] {args.label or (args.mods or 'stock')} "
            f"(load={r['host_load']}, {h['pon'] or 'pon=?'}): "
            f"home={d.get('t_early_bg_exit', '?')}s | "
            f"esinit->home={d.get('t_esinit_to_home', '?')}s | "
            f"mcu0191(04/05)={m.get('t_mcu_0191_04', '?')}/{m.get('t_mcu_0191_05', m.get('t_mcu_0191_01', '?'))}s | "
            f"fde={d.get('dur_fde', '?')}s fsck={d.get('dur_fsck', '?')}s "
            f"lnch={d.get('t_launcher', '?')}s "
            f"sysd->lnch={d.get('dur_systemd_to_launcher', '?')}s "
            f"lnch->home={d.get('dur_launcher_to_home', '?')}s | "
            f"apps={len(h['apps'])} smack={h['smack_denials']} failed={len(h['failed'])}",
            flush=True,
        )

    summary = {"label": args.label or (args.mods or "stock"), "mods": args.mods,
               "clean_fs": args.clean_fs, "runs": results, "medians": {}}
    keys = [
        ("dmesg", "t_early_bg_exit"),
        ("dmesg", "t_esinit_to_home"),
        ("mcu", "t_mcu_0191_04"),
        ("mcu", "t_mcu_0191_05"),
        ("mcu", "t_mcu_0191_01"),
        ("dmesg", "dur_fde"),
        ("dmesg", "dur_fsck"),
        ("dmesg", "dur_systemd_to_launcher"),
        ("dmesg", "dur_launcher_to_home"),
        ("dmesg", "t_esinit"),
        ("dmesg", "t_systemd"),
        ("dmesg", "t_launcher"),
        ("dmesg", "t_standby_surf"),
        ("dmesg", "t_home_surf_1"),
    ]
    for grp, k in keys:
        vals = [r[grp][k] for r in results if k in r[grp]]
        if vals:
            summary["medians"][k] = round(statistics.median(vals), 3)

    print("MEDIANS:", json.dumps(summary["medians"], indent=2))
    if args.json_out:
        with open(args.json_out, "w") as f:
            json.dump(summary, f, indent=2)


if __name__ == "__main__":
    main()
