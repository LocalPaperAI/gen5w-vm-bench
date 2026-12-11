#!/usr/bin/env python3
"""Fast server-side helper for the gen5w-vm MCP server (runs on the Linux KVM host).

Uses a single persistent QMP connection and RAM-backed /dev/shm for sub-second
screenshots (with optional coordinate grid overlay & crop), batched UI sequences,
VM lifecycle/log helpers, and read-only rootfs/ELF analysis.
"""
import argparse
import base64
import fnmatch
import hashlib
import io
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.environ.get("RUN") or os.path.join(ROOT, "run")
QMP_SOCK = os.path.join(RUN, "qmp.sock")
MCU_SOCK = os.path.join(RUN, "mcu-ctl.sock")
SHM_DIR = "/dev/shm/gen5w_mcp"
ROOTFS_DIR = os.path.join(ROOT, "build", "rootfs-ro")
NEW_GUI_DIR = os.path.join(ROOT, "firmware", "new_gui")


def screen_size():
    size = {"SCREEN_W": 1920, "SCREEN_H": 720}
    conf = os.path.join(ROOT, "config", "unit.conf")
    try:
        with open(conf) as f:
            for line in f:
                m = re.match(r"""\s*(SCREEN_[WH])=["']?(\d+)["']?\s*(#.*)?$""", line)
                if m and int(m.group(2)) > 1:
                    size[m.group(1)] = int(m.group(2))
    except OSError:
        pass
    return size["SCREEN_W"], size["SCREEN_H"]


class QMPClient:
    def __init__(self, sock_path=QMP_SOCK):
        self.w, self.h = screen_size()
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(15)
        self.s.connect(sock_path)
        self.f = self.s.makefile("rw")
        self.f.readline()
        self.cmd("qmp_capabilities")

    def close(self):
        try:
            self.f.close()
        except OSError:
            pass
        try:
            self.s.close()
        except OSError:
            pass

    def cmd(self, execute, **kwargs):
        req = {"execute": execute}
        if kwargs:
            req["arguments"] = kwargs
        self.f.write(json.dumps(req) + "\n")
        self.f.flush()
        while True:
            line = self.f.readline()
            if not line:
                raise RuntimeError("QMP connection closed")
            r = json.loads(line)
            if "error" in r:
                raise RuntimeError(r["error"].get("desc", str(r["error"])))
            if "return" in r:
                return r["return"]

    def move(self, x, y):
        x = max(0.0, min(float(self.w - 1), float(x)))
        y = max(0.0, min(float(self.h - 1), float(y)))
        self.cmd(
            "input-send-event",
            events=[
                {"type": "abs", "data": {"axis": "x", "value": int(x * 32767 / (self.w - 1))}},
                {"type": "abs", "data": {"axis": "y", "value": int(y * 32767 / (self.h - 1))}},
            ],
        )

    def btn(self, down):
        self.cmd("input-send-event", events=[{"type": "btn", "data": {"down": bool(down), "button": "left"}}])

    def tap(self, x, y, hold_ms=110):
        self.move(x, y)
        time.sleep(0.04)
        self.btn(True)
        time.sleep(max(0.02, hold_ms / 1000.0))
        self.btn(False)

    def swipe(self, x1, y1, x2, y2, duration_ms=350):
        dur = max(0.05, duration_ms / 1000.0)
        self.move(x1, y1)
        time.sleep(0.04)
        self.btn(True)
        steps = 18
        for i in range(1, steps + 1):
            t = i / steps
            self.move(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
            time.sleep(dur / steps)
        time.sleep(0.04)
        self.btn(False)

    def send_key(self, qcode):
        self.cmd("send-key", keys=[{"type": "qcode", "data": qcode}])

    def screendump_image(self):
        from PIL import Image

        os.makedirs(SHM_DIR, exist_ok=True)
        try:
            os.chmod(SHM_DIR, 0o777)
        except OSError:
            pass
        ppm_path = os.path.join(SHM_DIR, f"shot_{os.getpid()}_{int(time.time() * 1000)}.ppm")
        try:
            self.cmd("screendump", filename=ppm_path)
            with Image.open(ppm_path) as im:
                return im.convert("RGB")
        finally:
            try:
                os.unlink(ppm_path)
            except OSError:
                pass


def draw_grid(im, step=100, ox=0, oy=0):
    from PIL import Image, ImageDraw

    w, h = im.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    step = max(40, int(step))
    major = step * 2

    start_x = ((ox + step - 1) // step) * step
    for gx in range(start_x, ox + w, step):
        lx = gx - ox
        is_maj = (gx % major == 0)
        col = (0, 230, 255, 165) if is_maj else (255, 255, 255, 75)
        d.line([(lx, 0), (lx, h)], fill=col, width=2 if is_maj else 1)
        if is_maj or step >= 150:
            lbl = str(gx)
            d.rectangle([lx + 2, 2, lx + 6 + len(lbl) * 6, 16], fill=(0, 0, 0, 195))
            d.text((lx + 4, 3), lbl, fill=(0, 245, 255, 255))

    start_y = ((oy + step - 1) // step) * step
    for gy in range(start_y, oy + h, step):
        ly = gy - oy
        is_maj = (gy % major == 0)
        col = (0, 230, 255, 165) if is_maj else (255, 255, 255, 75)
        d.line([(0, ly), (w, ly)], fill=col, width=2 if is_maj else 1)
        if is_maj or step >= 150:
            lbl = str(gy)
            d.rectangle([2, ly + 2, 6 + len(lbl) * 6, ly + 16], fill=(0, 0, 0, 195))
            d.text((4, ly + 3), lbl, fill=(0, 245, 255, 255))

    return Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")


def encode_image(im, fmt="jpeg", quality=88, grid=False, grid_step=100, crop=None, max_width=None):
    from PIL import Image

    ox, oy = 0, 0
    if crop and len(crop) == 4:
        cx, cy, cw, ch = [int(v) for v in crop]
        cx = max(0, min(im.width - 1, cx))
        cy = max(0, min(im.height - 1, cy))
        cw = max(1, min(im.width - cx, cw))
        ch = max(1, min(im.height - cy, ch))
        im = im.crop((cx, cy, cx + cw, cy + ch))
        ox, oy = cx, cy

    if grid:
        im = draw_grid(im, step=grid_step, ox=ox, oy=oy)

    orig_w, orig_h = im.size
    if max_width and int(max_width) > 0 and im.width > int(max_width):
        nw = int(max_width)
        nh = max(1, int(round(im.height * nw / im.width)))
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    fmt_l = (fmt or "jpeg").lower()
    if fmt_l == "png":
        im.save(buf, format="PNG", compress_level=3)
        mime = "image/png"
    else:
        im.save(buf, format="JPEG", quality=int(quality or 88), subsampling=0)
        mime = "image/jpeg"

    raw = buf.getvalue()
    return {
        "mimeType": mime,
        "width": orig_w,
        "height": orig_h,
        "encoded_width": im.width,
        "encoded_height": im.height,
        "bytes": len(raw),
        "crop_origin": [ox, oy],
        "data": base64.b64encode(raw).decode("ascii"),
    }


def mcu_query(command):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(8)
    s.connect(MCU_SOCK)
    s.sendall(command.encode("utf-8"))
    s.shutdown(socket.SHUT_WR)
    chunks = []
    while True:
        d = s.recv(65536)
        if not d:
            break
        chunks.append(d)
    s.close()
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


def run_hwkey(name, long_press=False):
    argv = [os.path.join(ROOT, "tools", "hwkey.sh"), str(name)]
    if long_press:
        argv.append("long")
    p = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    return p.returncode, (p.stdout + p.stderr).strip()


def run_guest(cmd, timeout=40):
    argv = [os.path.join(ROOT, "tools", "guest.sh"), "--timeout", str(int(timeout)), cmd]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=int(timeout) + 15)
    return p.returncode, p.stdout, p.stderr


# ---- Rootfs analysis helpers ----

def tree_base(tree):
    if tree == "new_gui":
        base = NEW_GUI_DIR
    else:
        base = ROOTFS_DIR
    if not os.path.isdir(base):
        raise RuntimeError(f"Tree '{tree}' not found at {base}")
    return os.path.realpath(base)


def resolve_in_tree(base, rel_path, follow_symlinks=True):
    """Resolve a path inside base safely, keeping absolute symlinks jailed inside base."""
    rel = (rel_path or "").lstrip("/")
    if not follow_symlinks:
        cand = os.path.normpath(os.path.join(base, rel))
        if cand != base and not cand.startswith(base + os.sep):
            raise ValueError(f"Path escapes tree: {rel_path}")
        return cand
    cur = "/"
    parts = [p for p in rel.split("/") if p]
    hops = 0
    while parts:
        p = parts.pop(0)
        nxt = os.path.normpath(os.path.join(cur, p))
        host = os.path.normpath(base + nxt)
        if host != base and not host.startswith(base + os.sep):
            raise ValueError(f"Path escapes tree: {rel_path}")
        if os.path.islink(host):
            hops += 1
            if hops > 40:
                raise ValueError(f"Symlink loop: {rel_path}")
            target = os.readlink(host)
            parts = [x for x in target.split("/") if x] + parts
            cur = "/" if target.startswith("/") else cur
        else:
            cur = nxt
    final = os.path.normpath(base + cur)
    if final != base and not final.startswith(base + os.sep):
        raise ValueError(f"Path escapes tree: {rel_path}")
    return final


def load_smack_map():
    """Parse /etc/smack-relabel-ro.sh from ROOTFS_DIR -> {rel_path: (attr, label)}."""
    lst = os.path.join(ROOTFS_DIR, "etc", "smack-relabel-ro.sh")
    if not os.path.isfile(lst):
        return {}
    text = open(lst, encoding="utf-8", errors="replace").read()
    entries = {n: (f, l) for n, f, l in re.findall(r'^\s*(APP_\w+)=\(\s*"([^"]+)"\s+"([^"]+)"\s*\)', text, re.M)}

    def members(listname):
        m = re.search(r'^%s=\((.*?)^\)' % listname, text, re.M | re.S)
        return re.findall(r'(APP_\w+)\[@\]', m.group(1)) if m else []

    out = {
        "etc/version.txt": ("SMACK64", "System::info"),
        "etc/host.conf": ("SMACK64", "Net::dns"),
        "etc/smack/accesses.d": ("SMACK64", "Privileged::data"),
        "etc/update_start_5w.sh.ori": ("SMACK64EXEC", "Privileged"),
    }
    for listname, d in (("APP_LIST", "app/bin"), ("APP_USR_LIST", "usr/sbin"), ("APP_USR_BIN_LIST", "usr/bin")):
        for m in members(listname):
            if m in entries:
                f, l = entries[m]
                out[f"{d}/{f}"] = ("SMACK64EXEC", l)
    return out


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


# ---- Subcommands ----

def cmd_shot(args):
    crop = [int(v) for v in args.crop.split(",")] if args.crop else None
    qmp = QMPClient()
    try:
        im = qmp.screendump_image()
    finally:
        qmp.close()
    out = encode_image(
        im,
        fmt=args.format,
        quality=args.quality,
        grid=args.grid,
        grid_step=args.grid_step,
        crop=crop,
        max_width=args.max_width,
    )
    print(json.dumps(out))


def cmd_seq(args):
    steps = json.loads(sys.stdin.read() if args.steps == "-" else args.steps)
    results = []
    qmp = QMPClient()
    try:
        for i, st in enumerate(steps):
            op = st.get("op")
            if op == "tap":
                qmp.tap(st["x"], st["y"], st.get("hold_ms", 110))
                results.append({"step": i, "op": "tap", "ok": True, "x": st["x"], "y": st["y"]})
            elif op == "swipe":
                qmp.swipe(st["x1"], st["y1"], st["x2"], st["y2"], st.get("duration_ms", 350))
                results.append({"step": i, "op": "swipe", "ok": True})
            elif op == "qcode":
                qmp.send_key(st["key"])
                results.append({"step": i, "op": "qcode", "ok": True, "key": st["key"]})
            elif op == "hwkey":
                rc, out = run_hwkey(st["name"], bool(st.get("long", False)))
                results.append({"step": i, "op": "hwkey", "name": st["name"], "ok": rc == 0, "output": out})
            elif op == "wait":
                time.sleep(max(0.0, float(st.get("ms", 500)) / 1000.0))
                results.append({"step": i, "op": "wait", "ms": st.get("ms", 500), "ok": True})
            elif op == "shot":
                im = qmp.screendump_image()
                enc = encode_image(
                    im,
                    fmt=st.get("format", "jpeg"),
                    quality=st.get("quality", 88),
                    grid=bool(st.get("grid", False)),
                    grid_step=int(st.get("grid_step", 100)),
                    crop=st.get("crop"),
                    max_width=st.get("max_width"),
                )
                enc["step"] = i
                enc["op"] = "shot"
                enc["label"] = st.get("label") or f"shot_{i}"
                enc["ok"] = True
                results.append(enc)
            elif op == "exec":
                rc, stdout, stderr = run_guest(st["cmd"], timeout=st.get("timeout", 40))
                results.append({
                    "step": i, "op": "exec", "ok": rc == 0, "rc": rc,
                    "stdout": stdout[-8000:], "stderr": stderr[-2000:],
                })
            else:
                results.append({"step": i, "op": op, "ok": False, "error": f"unknown op: {op}"})
    finally:
        qmp.close()
    print(json.dumps({"ok": all(r.get("ok", False) for r in results), "results": results}))


def cmd_status(args):
    def pgrep(pat):
        p = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True)
        return [int(x) for x in p.stdout.split() if x.isdigit()]

    info = {
        "qemu_pids": pgrep(r"qemu-system-x86_64.*qmp\.sock"),
        "panel_pids": pgrep(r"tools/panel\.py"),
        "mcu_pids": pgrep(r"mcu/mcu_emu\.py"),
        "rootfs_ro_ready": os.path.isdir(os.path.join(ROOTFS_DIR, "app")),
        "new_gui_ready": os.path.isdir(NEW_GUI_DIR),
        "sockets": {
            name: os.access(os.path.join(RUN, name), os.R_OK | os.W_OK)
            for name in ("qmp.sock", "sh.sock", "mcu-ctl.sock", "canbus.sock", "dev.img")
        },
    }
    try:
        info["mcu"] = json.loads(mcu_query("state"))
    except Exception as e:
        info["mcu_error"] = str(e)

    if args.include_guest:
        pf = args.proc_filter or "AppHomeScreen|AppLauncher|weston|ioniqapp"
        gcmd = (
            f"uptime; echo '---PROCS---'; ps -ef | grep -E '{pf}' | grep -v grep; "
            f"echo '---SMACK---'; grep 'lsm=SMACK' /log_data/audit/audit.log 2>/dev/null | tail -n {int(args.smack_tail)} || true"
        )
        rc, out, err = run_guest(gcmd, timeout=20)
        info["guest_rc"] = rc
        info["guest_info"] = out if rc == 0 else (out + err)

    print(json.dumps(info))


def cmd_power(args):
    ctl = ["sudo", "-n", "/usr/local/sbin/gen5w-vm-ctl", args.action]
    if args.action in ("start", "restart"):
        if args.fresh:
            ctl.append("--fresh")
        if args.no_navi:
            ctl.append("--no-navi")
        if args.unece in ("0", "1"):
            ctl += ["--unece", args.unece]
        if args.profile is not None:
            ctl += ["--profile", args.profile]
        if args.mods:
            ctl += ["--mods", args.mods]

    p = subprocess.run(ctl, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        print(json.dumps({"ok": False, "rc": p.returncode, "error": (p.stderr or p.stdout).strip()}))
        sys.exit(1)

    res = json.loads(p.stdout.strip().splitlines()[-1])

    if args.action in ("start", "restart") and args.wait_ready and not res.get("already_running"):
        deadline = time.monotonic() + float(args.wait_timeout)
        guest_ready = False
        screen_ready = False
        while time.monotonic() < deadline:
            if not guest_ready:
                rc, out, _ = run_guest("echo GUEST_ALIVE", timeout=8)
                if rc == 0 and "GUEST_ALIVE" in out:
                    guest_ready = True
            if guest_ready:
                # Check if display has non-black pixels (Weston/UI rendered)
                try:
                    qmp = QMPClient()
                    im = qmp.screendump_image()
                    qmp.close()
                    small = im.resize((160, 60))
                    px = list(small.getdata())
                    nb = sum(1 for r, g, b in px if (r + g + b) > 30) * 100 // len(px)
                    if nb >= 5:
                        screen_ready = True
                        if args.screenshot:
                            res["shot"] = encode_image(im, fmt="jpeg", quality=85)
                        break
                except Exception:
                    pass
            time.sleep(2.0)
        res["guest_ready"] = guest_ready
        res["screen_ready"] = screen_ready
    elif args.action in ("start", "restart") and args.screenshot:
        try:
            qmp = QMPClient()
            im = qmp.screendump_image()
            qmp.close()
            res["shot"] = encode_image(im, fmt="jpeg", quality=85)
        except Exception as e:
            res["shot_error"] = str(e)

    print(json.dumps(res))


def cmd_logs(args):
    src = args.source
    tail = int(args.tail)
    pat = args.grep or ""

    def filter_lines(text):
        lines = text.splitlines()
        if pat:
            rx = re.compile(pat, re.IGNORECASE)
            lines = [l for l in lines if rx.search(l)]
        return "\n".join(lines[-tail:])

    if src == "vm":
        chunks = []
        for fn in ("vm-bench.log", "panel.log", "mcu.out"):
            p = os.path.join(RUN, fn)
            if os.path.isfile(p):
                txt = open(p, errors="replace").read()[-65536:]
                chunks.append(f"=== {fn} ===\n{filter_lines(txt)}")
        print("\n\n".join(chunks))
    elif src == "mcu":
        p = os.path.join(RUN, "mcu.log")
        if not os.path.isfile(p):
            sys.exit("run/mcu.log not found")
        # Read last 2 MB efficiently
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            sz = f.tell()
            f.seek(max(0, sz - 2 * 1024 * 1024))
            txt = f.read().decode("utf-8", errors="replace")
        print(filter_lines(txt))
    elif src == "serial":
        p = os.path.join(RUN, "serial.log")
        if not os.path.isfile(p):
            sys.exit("run/serial.log not found")
        txt = open(p, errors="replace").read()[-524288:]
        print(filter_lines(txt))
    elif src == "boothealth":
        p = subprocess.run(["python3", os.path.join(ROOT, "tools", "boothealth.py")], capture_output=True, text=True, timeout=45)
        print((p.stdout + p.stderr).strip())
        sys.exit(p.returncode)
    elif src == "smack":
        gcmd = f"grep 'lsm=SMACK' /log_data/audit/audit.log 2>/dev/null | tail -n {max(tail * 4, 200)}"
        rc, out, err = run_guest(gcmd, timeout=25)
        if rc != 0 and not out:
            sys.exit(f"smack read failed (rc={rc}): {err.strip()}")
        print(filter_lines(out))
    elif src == "dmesg":
        rc, out, err = run_guest("dmesg", timeout=25)
        if rc != 0:
            sys.exit(f"dmesg failed (rc={rc}): {err.strip()}")
        print(filter_lines(out))
    elif src == "systemd":
        if args.unit:
            u = re.sub(r"[^A-Za-z0-9._@-]", "", args.unit)
            gcmd = f"systemctl status {u} --no-pager -n {tail} 2>&1 || true"
        else:
            gcmd = f"systemctl --failed --no-pager; echo '---RECENT---'; journalctl -n {tail} --no-pager 2>&1 || true"
        rc, out, err = run_guest(gcmd, timeout=25)
        print(filter_lines(out + err))
    elif src == "dlt":
        gcmd = "ls -lt /log_data/dltlog/*.dlt 2>/dev/null | head -n 5"
        rc, out, err = run_guest(gcmd, timeout=20)
        if rc != 0 or not out.strip():
            sys.exit(f"no dlt logs found (rc={rc}): {err.strip()}")
        newest = out.strip().splitlines()[0].split()[-1]
        g2 = f"dlt-convert -a {newest} 2>/dev/null | tail -n {max(tail * 4, 400)}"
        rc2, out2, err2 = run_guest(g2, timeout=35)
        if rc2 != 0 and not out2:
            print(f"Latest DLT files:\n{out}\n(dlt-convert error: {err2.strip()})")
        else:
            print(f"# source: {newest}\n" + filter_lines(out2))


def cmd_rootfs_find(args):
    base = tree_base(args.tree)
    start = resolve_in_tree(base, args.subpath or "", follow_symlinks=True)
    if not os.path.isdir(start):
        sys.exit(f"Not a directory: {args.subpath}")
    pat = args.pattern or "*"
    ftype = args.file_type or ""
    limit = int(args.max_results)
    matches = []
    truncated = False

    for cur, dirs, files in os.walk(start, followlinks=False):
        dirs.sort()
        files.sort()
        candidates = []
        if ftype in ("", "d"):
            candidates.extend((d, True) for d in dirs)
        if ftype in ("", "f", "l"):
            candidates.extend((f, False) for f in files)
        for name, is_dir in candidates:
            full = os.path.join(cur, name)
            rel = "/" + os.path.relpath(full, base)
            if not (fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat) or pat.lower() in name.lower()):
                continue
            st = os.lstat(full)
            is_link = stat.S_ISLNK(st.st_mode)
            if ftype == "l" and not is_link:
                continue
            if ftype == "f" and not stat.S_ISREG(st.st_mode):
                continue
            if ftype == "d" and not is_dir:
                continue
            entry = {
                "path": rel,
                "type": "l" if is_link else ("d" if is_dir else "f"),
                "size": st.st_size,
            }
            if is_link:
                entry["target"] = os.readlink(full)
            matches.append(entry)
            if len(matches) >= limit:
                truncated = True
                break
        if truncated:
            break

    print(json.dumps({"tree": args.tree, "count": len(matches), "truncated": truncated, "matches": matches}))


def cmd_rootfs_grep(args):
    base = tree_base(args.tree)
    start = resolve_in_tree(base, args.subpath or "", follow_symlinks=True)
    argv = ["grep", "-rnI", "--color=never"]
    if args.ignore_case:
        argv.append("-i")
    if args.fixed_string:
        argv.append("-F")
    else:
        argv.append("-E")
    if args.context_lines and int(args.context_lines) > 0:
        argv += ["-C", str(int(args.context_lines))]
    if args.glob:
        argv += [f"--include={args.glob}"]
    argv += ["--", args.query, start]

    p = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    lines = p.stdout.splitlines()
    limit = int(args.max_matches)
    truncated = len(lines) > limit
    prefix = base.rstrip("/")
    cleaned = []
    for l in lines[:limit]:
        if l.startswith(prefix):
            l = l[len(prefix):]
        cleaned.append(l[:400])
    print(json.dumps({
        "tree": args.tree,
        "total_lines": len(lines),
        "truncated": truncated,
        "matches": cleaned,
    }))


def cmd_rootfs_read(args):
    base = tree_base(args.tree)
    raw_host = resolve_in_tree(base, args.path, follow_symlinks=False)
    sym_target = os.readlink(raw_host) if os.path.islink(raw_host) else None
    host = resolve_in_tree(base, args.path, follow_symlinks=True)
    if not os.path.isfile(host):
        sys.exit(f"Not a regular file: {args.path}")

    st = os.stat(host)
    rel_clean = os.path.relpath(host, base)
    smack = load_smack_map().get(rel_clean) if args.tree == "rootfs" else None
    sha = sha256_file(host)

    with open(host, "rb") as f:
        data = f.read(2 * 1024 * 1024)
    if b"\x00" in data[:8192]:
        print(json.dumps({
            "path": "/" + rel_clean,
            "symlink_target": sym_target,
            "size": st.st_size,
            "mode": oct(stat.S_IMODE(st.st_mode)),
            "sha256": sha,
            "smack": smack,
            "binary": True,
            "note": "Binary file — use rootfs_binary_info for ELF/strings inspection.",
        }))
        return

    all_lines = data.decode("utf-8", errors="replace").splitlines()
    s_line = max(1, int(args.start_line))
    e_line = min(len(all_lines), int(args.end_line))
    numbered = [f"{i}: {all_lines[i - 1]}" for i in range(s_line, e_line + 1)]
    print(json.dumps({
        "path": "/" + rel_clean,
        "symlink_target": sym_target,
        "size": st.st_size,
        "mode": oct(stat.S_IMODE(st.st_mode)),
        "sha256": sha,
        "smack": smack,
        "total_lines": len(all_lines),
        "range": [s_line, e_line],
        "content": "\n".join(numbered),
    }))


def cmd_rootfs_binary_info(args):
    base = tree_base("rootfs")
    host = resolve_in_tree(base, args.path, follow_symlinks=True)
    if not os.path.isfile(host):
        sys.exit(f"Not a file: {args.path}")

    rel_clean = os.path.relpath(host, base)
    st = os.stat(host)
    smack = load_smack_map().get(rel_clean)
    max_lines = int(args.max_lines)

    info = {
        "path": "/" + rel_clean,
        "size": st.st_size,
        "mode": oct(stat.S_IMODE(st.st_mode)),
        "sha256": sha256_file(host),
        "smack": smack,
    }

    p_file = subprocess.run(["file", "-b", host], capture_output=True, text=True, timeout=10)
    info["file"] = p_file.stdout.strip()

    p_dyn = subprocess.run(["readelf", "-d", host], capture_output=True, text=True, timeout=10)
    if p_dyn.returncode == 0:
        dyn_lines = [l.strip() for l in p_dyn.stdout.splitlines() if any(k in l for k in ("(NEEDED)", "(SONAME)", "(RPATH)", "(RUNPATH)"))]
        info["dynamic"] = dyn_lines

    if args.symbol_filter:
        p_sym = subprocess.run(["readelf", "--dyn-syms", "-W", host], capture_output=True, text=True, timeout=15)
        rx = re.compile(args.symbol_filter, re.IGNORECASE)
        syms = [l.strip() for l in p_sym.stdout.splitlines() if rx.search(l)]
        info["symbols_total"] = len(syms)
        info["symbols"] = syms[:max_lines]

    if args.strings_grep:
        p_str = subprocess.run(["strings", "-n", str(int(args.min_str_len)), host], capture_output=True, text=True, timeout=20)
        rx = re.compile(args.strings_grep, re.IGNORECASE)
        strs = [l for l in p_str.stdout.splitlines() if rx.search(l)]
        info["strings_total"] = len(strs)
        info["strings"] = strs[:max_lines]

    print(json.dumps(info))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_shot = sub.add_parser("shot")
    p_shot.add_argument("--format", default="jpeg", choices=["jpeg", "png"])
    p_shot.add_argument("--quality", type=int, default=88)
    p_shot.add_argument("--grid", action="store_true")
    p_shot.add_argument("--grid-step", type=int, default=100)
    p_shot.add_argument("--crop", default=None)
    p_shot.add_argument("--max-width", type=int, default=0)
    p_shot.set_defaults(func=cmd_shot)

    p_seq = sub.add_parser("seq")
    p_seq.add_argument("steps")
    p_seq.set_defaults(func=cmd_seq)

    p_st = sub.add_parser("status")
    p_st.add_argument("--include-guest", action="store_true")
    p_st.add_argument("--proc-filter", default="")
    p_st.add_argument("--smack-tail", type=int, default=15)
    p_st.set_defaults(func=cmd_status)

    p_pow = sub.add_parser("power")
    p_pow.add_argument("action", choices=["start", "stop", "restart"])
    p_pow.add_argument("--fresh", action="store_true")
    p_pow.add_argument("--no-navi", action="store_true")
    p_pow.add_argument("--unece", default="")
    p_pow.add_argument("--profile", default="car")
    p_pow.add_argument("--mods", default="")
    p_pow.add_argument("--wait-ready", action="store_true")
    p_pow.add_argument("--wait-timeout", type=int, default=50)
    p_pow.add_argument("--screenshot", action="store_true")
    p_pow.set_defaults(func=cmd_power)

    p_log = sub.add_parser("logs")
    p_log.add_argument("source", choices=["smack", "dmesg", "systemd", "mcu", "serial", "boothealth", "vm", "dlt"])
    p_log.add_argument("--tail", type=int, default=60)
    p_log.add_argument("--grep", default="")
    p_log.add_argument("--unit", default="")
    p_log.set_defaults(func=cmd_logs)

    p_rf = sub.add_parser("rootfs-find")
    p_rf.add_argument("--tree", default="rootfs", choices=["rootfs", "new_gui"])
    p_rf.add_argument("--subpath", default="")
    p_rf.add_argument("--pattern", default="*")
    p_rf.add_argument("--file-type", default="", choices=["", "f", "d", "l"])
    p_rf.add_argument("--max-results", type=int, default=100)
    p_rf.set_defaults(func=cmd_rootfs_find)

    p_rg = sub.add_parser("rootfs-grep")
    p_rg.add_argument("--tree", default="rootfs", choices=["rootfs", "new_gui"])
    p_rg.add_argument("--subpath", default="")
    p_rg.add_argument("--query", required=True)
    p_rg.add_argument("--glob", default="")
    p_rg.add_argument("--ignore-case", action="store_true")
    p_rg.add_argument("--fixed-string", action="store_true")
    p_rg.add_argument("--context-lines", type=int, default=0)
    p_rg.add_argument("--max-matches", type=int, default=80)
    p_rg.set_defaults(func=cmd_rootfs_grep)

    p_rr = sub.add_parser("rootfs-read")
    p_rr.add_argument("--tree", default="rootfs", choices=["rootfs", "new_gui"])
    p_rr.add_argument("--path", required=True)
    p_rr.add_argument("--start-line", type=int, default=1)
    p_rr.add_argument("--end-line", type=int, default=250)
    p_rr.set_defaults(func=cmd_rootfs_read)

    p_rb = sub.add_parser("rootfs-binary")
    p_rb.add_argument("--path", required=True)
    p_rb.add_argument("--symbol-filter", default="")
    p_rb.add_argument("--strings-grep", default="")
    p_rb.add_argument("--min-str-len", type=int, default=5)
    p_rb.add_argument("--max-lines", type=int, default=120)
    p_rb.set_defaults(func=cmd_rootfs_binary_info)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
