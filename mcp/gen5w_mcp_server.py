#!/usr/bin/env python3
"""Zero-dependency stdio MCP server for a remote Hyundai Gen5W QEMU/KVM test bench.

Exposes fast, screenshot-native VM control, lifecycle (start/stop/restart),
diagnostics/logs, and offline rootfs/ELF analysis tools over a persistent SSH
ControlMaster connection to the Linux KVM host.
"""
import json
import os
import re
import shlex
import subprocess
import sys

HOST = os.environ.get("GEN5W_VM_HOST", "").strip()
VM_DIR = os.environ.get("GEN5W_VM_DIR", "~/ioniq5-gen5w_l-vm")
SSH_PORT = os.environ.get("GEN5W_VM_PORT", "22")
MUX_PATH = f"/tmp/gen5w-mcp-mux-{os.getuid()}"


def require_host():
    if not HOST:
        raise RuntimeError(
            "GEN5W_VM_HOST is not set. Configure it in your MCP server env "
            "(e.g. GEN5W_VM_HOST=vmuser@192.168.1.50)."
        )
    return HOST

FORBIDDEN_GUEST_PATTERNS = [
    (re.compile(r"/dev/kmsg"), "Reading /dev/kmsg blocks vmsh forever — use `dmesg` instead."),
    (re.compile(r"LayerManagerControl\s+get\s+scene"), "`LayerManagerControl get scene` crashes Weston and triggers a unit reboot."),
]


def ssh_base_args():
    return [
        "-p", str(SSH_PORT),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        "-o", "Compression=no",
        "-o", f"ControlPath={MUX_PATH}",
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=180",
        "-o", "ServerAliveInterval=30",
    ]


def run_ssh(remote_cmd, stdin_data=None, timeout=60):
    argv = ["ssh", "-T"] + ssh_base_args() + [require_host(), remote_cmd]
    p = subprocess.run(argv, input=stdin_data, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def run_scp_to(local_paths, remote_dir, timeout=60):
    argv = ["scp", "-q", "-r", "-P", str(SSH_PORT)] + [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        "-o", "Compression=no",
        "-o", f"ControlPath={MUX_PATH}",
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=180",
    ] + list(local_paths) + [f"{require_host()}:{remote_dir}"]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def run_scp_from(remote_path, local_path, timeout=60):
    argv = ["scp", "-q", "-r", "-P", str(SSH_PORT)] + [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        "-o", "Compression=no",
        "-o", f"ControlPath={MUX_PATH}",
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=180",
        f"{require_host()}:{remote_path}",
        local_path,
    ]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def text_result(text, is_error=False):
    return {"content": [{"type": "text", "text": str(text)}], "isError": is_error}


def image_and_text_result(meta_text, img_obj, is_error=False):
    return {
        "content": [
            {"type": "text", "text": meta_text},
            {"type": "image", "data": img_obj["data"], "mimeType": img_obj["mimeType"]},
        ],
        "isError": is_error,
    }


def check_guest_guardrails(command):
    for pat, reason in FORBIDDEN_GUEST_PATTERNS:
        if pat.search(command):
            raise ValueError(f"Blocked unsafe guest command: {reason}")


def call_helper_seq(steps, timeout=90):
    for st in steps:
        if st.get("op") == "exec":
            check_guest_guardrails(st.get("cmd", ""))
    rc, out, err = run_ssh(
        f"cd {VM_DIR} && python3 tools/mcp_helper.py seq -",
        stdin_data=json.dumps(steps),
        timeout=timeout,
    )
    if rc != 0:
        raise RuntimeError(f"mcp_helper seq failed (rc={rc}): {(err or out).strip()}")
    return json.loads(out)


# ---- Tool handlers ----

def tool_vm_status(args):
    flags = []
    if args.get("include_guest"):
        flags.append("--include-guest")
    if args.get("proc_filter"):
        flags += ["--proc-filter", shlex.quote(str(args["proc_filter"]))]
    if args.get("smack_tail") is not None:
        flags += ["--smack-tail", str(int(args["smack_tail"]))]
    rc, out, err = run_ssh(f"cd {VM_DIR} && python3 tools/mcp_helper.py status {' '.join(flags)}", timeout=30)
    if rc != 0:
        return text_result(f"status failed (rc={rc}): {(err or out).strip()}", is_error=True)
    return text_result(out.strip())


def tool_vm_power(args):
    action = str(args["action"])
    flags = [action]
    if args.get("fresh"):
        flags.append("--fresh")
    if args.get("navi") is False:
        flags.append("--no-navi")
    if args.get("unece") is not None:
        flags += ["--unece", str(int(args["unece"]))]
    if "profile" in args:
        flags += ["--profile", shlex.quote(str(args["profile"]))]
    if args.get("mods"):
        flags += ["--mods", shlex.quote(str(args["mods"]))]
    wait_ready = bool(args.get("wait_ready", action in ("start", "restart")))
    wait_timeout = int(args.get("wait_timeout", 50))
    if wait_ready and action in ("start", "restart"):
        flags += ["--wait-ready", "--wait-timeout", str(wait_timeout)]
    if args.get("screenshot") and action in ("start", "restart"):
        flags.append("--screenshot")

    rc, out, err = run_ssh(
        f"cd {VM_DIR} && python3 tools/mcp_helper.py power {' '.join(flags)}",
        timeout=wait_timeout + 45,
    )
    if rc != 0:
        return text_result(f"vm_power {action} failed (rc={rc}): {(out + err).strip()}", is_error=True)
    data = json.loads(out.strip().splitlines()[-1])
    shot = data.pop("shot", None)
    if shot:
        return image_and_text_result(json.dumps(data), shot, is_error=not data.get("ok", False))
    return text_result(json.dumps(data), is_error=not data.get("ok", False))


def tool_vm_screenshot(args):
    flags = ["--format", shlex.quote(args.get("format", "jpeg")), "--quality", str(int(args.get("quality", 88)))]
    if args.get("grid"):
        flags += ["--grid", "--grid-step", str(int(args.get("grid_step", 100)))]
    crop = args.get("crop")
    if crop and len(crop) == 4:
        flags += ["--crop", ",".join(str(int(v)) for v in crop)]
    if args.get("max_width"):
        flags += ["--max-width", str(int(args["max_width"]))]
    rc, out, err = run_ssh(f"cd {VM_DIR} && python3 tools/mcp_helper.py shot {' '.join(flags)}", timeout=25)
    if rc != 0:
        return text_result(f"screenshot failed (rc={rc}): {(err or out).strip()}", is_error=True)
    img = json.loads(out)
    meta = (
        f"Captured {img['width']}x{img['height']} ({img['mimeType']}, {img['bytes']} bytes"
        f"{', grid=on' if args.get('grid') else ''}"
        f"{', crop_origin=' + str(img['crop_origin']) if crop else ''})"
    )
    return image_and_text_result(meta, img)


def tool_vm_tap(args):
    x, y = int(args["x"]), int(args["y"])
    steps = [{"op": "tap", "x": x, "y": y, "hold_ms": int(args.get("hold_ms", 110))}]
    want_shot = args.get("screenshot", True)
    wait_ms = int(args.get("wait_ms", 800 if want_shot else 0))
    if wait_ms > 0:
        steps.append({"op": "wait", "ms": wait_ms})
    if want_shot:
        steps.append({
            "op": "shot",
            "label": f"after_tap_{x}_{y}",
            "grid": bool(args.get("grid", False)),
            "grid_step": int(args.get("grid_step", 100)),
            "format": args.get("format", "jpeg"),
            "crop": args.get("crop"),
        })
    res = call_helper_seq(steps)
    if want_shot:
        img = res["results"][-1]
        return image_and_text_result(f"Tapped ({x}, {y}) + waited {wait_ms}ms.", img, is_error=not res["ok"])
    return text_result(f"Tapped ({x}, {y}).", is_error=not res["ok"])


def tool_vm_swipe(args):
    x1, y1, x2, y2 = int(args["x1"]), int(args["y1"]), int(args["x2"]), int(args["y2"])
    dur = int(args.get("duration_ms", 350))
    steps = [{"op": "swipe", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration_ms": dur}]
    want_shot = args.get("screenshot", True)
    wait_ms = int(args.get("wait_ms", 800 if want_shot else 0))
    if wait_ms > 0:
        steps.append({"op": "wait", "ms": wait_ms})
    if want_shot:
        steps.append({
            "op": "shot",
            "label": "after_swipe",
            "grid": bool(args.get("grid", False)),
            "format": args.get("format", "jpeg"),
        })
    res = call_helper_seq(steps)
    if want_shot:
        img = res["results"][-1]
        return image_and_text_result(
            f"Swiped ({x1},{y1}) -> ({x2},{y2}) over {dur}ms + waited {wait_ms}ms.",
            img,
            is_error=not res["ok"],
        )
    return text_result(f"Swiped ({x1},{y1}) -> ({x2},{y2}).", is_error=not res["ok"])


def tool_vm_hwkey(args):
    name = str(args["name"])
    long_press = bool(args.get("long", False))
    steps = [{"op": "hwkey", "name": name, "long": long_press}]
    want_shot = args.get("screenshot", True)
    wait_ms = int(args.get("wait_ms", 1000 if want_shot else 0))
    if wait_ms > 0:
        steps.append({"op": "wait", "ms": wait_ms})
    if want_shot:
        steps.append({
            "op": "shot",
            "label": f"after_key_{name}",
            "grid": bool(args.get("grid", False)),
            "format": args.get("format", "jpeg"),
        })
    res = call_helper_seq(steps)
    if want_shot:
        img = res["results"][-1]
        return image_and_text_result(
            f"Pressed hardware key '{name}'{' (long)' if long_press else ''} + waited {wait_ms}ms.",
            img,
            is_error=not res["ok"],
        )
    return text_result(json.dumps(res["results"]), is_error=not res["ok"])


def tool_vm_sequence(args):
    steps = args["steps"]
    res = call_helper_seq(steps, timeout=int(args.get("timeout", 120)))
    content = []
    summary = []
    for r in res["results"]:
        if r.get("op") == "shot" and r.get("data"):
            lbl = r.get("label", f"step_{r['step']}")
            summary.append(f"[{r['step']}] shot '{lbl}' ({r['width']}x{r['height']}, {r['bytes']}B)")
            content.append({"type": "text", "text": f"Screenshot '{lbl}' (step {r['step']}):"})
            content.append({"type": "image", "data": r["data"], "mimeType": r["mimeType"]})
        else:
            r_clean = {k: v for k, v in r.items() if k != "data"}
            summary.append(json.dumps(r_clean))
    content.insert(0, {"type": "text", "text": "\n".join(summary)})
    return {"content": content, "isError": not res["ok"]}


def tool_vm_exec(args):
    command = str(args["command"])
    check_guest_guardrails(command)
    timeout = int(args.get("timeout", 40))
    rc, out, err = run_ssh(
        f"cd {VM_DIR} && tools/guest.sh --timeout {timeout} {shlex.quote(command)}",
        timeout=timeout + 20,
    )
    combined = out + (f"\n[stderr]\n{err}" if err.strip() else "")
    return text_result(f"exit={rc}\n{combined}".strip(), is_error=(rc != 0))


def tool_vm_push(args):
    local_paths = args["local_paths"]
    guest_dir = str(args["guest_dir"])
    if not local_paths:
        return text_result("local_paths cannot be empty", is_error=True)
    for p in local_paths:
        if not os.path.exists(p):
            return text_result(f"Local path not found: {p}", is_error=True)

    stage = f"/tmp/gen5w-mcp-push-{os.getpid()}"
    rc, out, err = run_ssh(f"rm -rf {stage} && mkdir -p {stage}")
    if rc != 0:
        return text_result(f"Failed creating staging dir on host: {err or out}", is_error=True)

    try:
        rc, out, err = run_scp_to(local_paths, stage + "/")
        if rc != 0:
            return text_result(f"scp failed: {err or out}", is_error=True)
        names = " ".join(shlex.quote(f"{stage}/{os.path.basename(os.path.normpath(p))}") for p in local_paths)
        rc, out, err = run_ssh(
            f"cd {VM_DIR} && tools/push.sh {shlex.quote(guest_dir)} {names}",
            timeout=120,
        )
        msg = (out + err).strip()
        if rc != 0:
            return text_result(f"tools/push.sh failed (rc={rc}): {msg}", is_error=True)

        post = args.get("post_exec")
        if post:
            check_guest_guardrails(post)
            prc, pout, perr = run_ssh(
                f"cd {VM_DIR} && tools/guest.sh --timeout 40 {shlex.quote(post)}",
                timeout=60,
            )
            msg += f"\n--- post_exec (exit={prc}) ---\n{(pout + perr).strip()}"
            if prc != 0:
                return text_result(msg, is_error=True)
        return text_result(msg)
    finally:
        run_ssh(f"rm -rf {stage}")


def tool_vm_pull(args):
    guest_paths = args["guest_paths"]
    local_dir = args.get("local_dir")
    inline = bool(args.get("inline_text", False))
    stage = f"/tmp/gen5w-mcp-pull-{os.getpid()}"
    qpaths = " ".join(shlex.quote(str(p)) for p in guest_paths)
    rc, out, err = run_ssh(
        f"rm -rf {stage} && mkdir -p {stage} && cd {VM_DIR} && tools/pull.sh {qpaths} {stage}",
        timeout=120,
    )
    if rc != 0:
        run_ssh(f"rm -rf {stage}")
        return text_result(f"tools/pull.sh failed (rc={rc}): {(out + err).strip()}", is_error=True)

    try:
        if inline:
            rc2, txt, err2 = run_ssh(
                f"python3 -c 'import os,sys; d=sys.argv[1]; "
                f"for r,_,fs in os.walk(d): "
                f"  for f in sorted(fs): "
                f"    p=os.path.join(r,f); print(\"=== \"+os.path.relpath(p,d)+\" ===\"); "
                f"    print(open(p,\"rb\").read(32768).decode(\"utf-8\",\"replace\"))' {stage}"
            )
            return text_result((txt or err2).strip(), is_error=(rc2 != 0))
        if not local_dir:
            return text_result("Provide local_dir or set inline_text=true", is_error=True)
        os.makedirs(local_dir, exist_ok=True)
        rc2, out2, err2 = run_scp_from(f"{stage}/.", local_dir)
        if rc2 != 0:
            return text_result(f"scp pull failed: {err2 or out2}", is_error=True)
        return text_result(f"Pulled into {local_dir}\n{(out + err).strip()}")
    finally:
        run_ssh(f"rm -rf {stage}")


def tool_vm_logs(args):
    src = str(args["source"])
    flags = [src, "--tail", str(int(args.get("tail", 60)))]
    if args.get("grep"):
        flags += ["--grep", shlex.quote(str(args["grep"]))]
    if args.get("unit"):
        flags += ["--unit", shlex.quote(str(args["unit"]))]
    rc, out, err = run_ssh(f"cd {VM_DIR} && python3 tools/mcp_helper.py logs {' '.join(flags)}", timeout=50)
    return text_result((out + err).strip(), is_error=(rc != 0))


def tool_vm_mcu(args):
    action = str(args["action"])
    mapping = {
        "ignition_on": "send 8340 2f",
        "ignition_off": "send 8340 00",
        "reset": "reset",
        "state": "state",
        "stats": "stats",
        "placeholders": "placeholders",
    }
    if action == "raw":
        cmd_str = str(args.get("raw", "")).strip()
        if not cmd_str:
            return text_result("action='raw' requires 'raw' argument", is_error=True)
    elif action in mapping:
        cmd_str = mapping[action]
    else:
        return text_result(f"Unknown MCU action: {action}", is_error=True)

    qargs = " ".join(shlex.quote(tok) for tok in cmd_str.split())
    rc, out, err = run_ssh(f"cd {VM_DIR} && tools/mcuctl.sh {qargs}", timeout=20)
    return text_result((out + err).strip(), is_error=(rc != 0))


def tool_vm_can(args):
    action = str(args["action"])
    if action == "signals":
        cmd = "python3 tools/car.py signals"
    elif action == "set":
        sig = str(args.get("signal", ""))
        val = str(args.get("value", ""))
        cmd = f"python3 tools/car.py set {shlex.quote(sig + '=' + val)}"
    elif action == "send":
        cid = str(args.get("can_id", ""))
        data = str(args.get("data", ""))
        cmd = f"tools/can.sh send {shlex.quote(cid)} {shlex.quote(data)}"
    elif action == "dump":
        secs = int(args.get("seconds", 3))
        cmd = f"tools/can.sh dump {secs}"
    elif action == "ids":
        cmd = "tools/can.sh ids"
    else:
        return text_result(f"Unknown CAN action: {action}", is_error=True)

    rc, out, err = run_ssh(f"cd {VM_DIR} && {cmd}", timeout=30)
    return text_result((out + err).strip(), is_error=(rc != 0))


def tool_vm_checkpoint(args):
    action = str(args["action"])
    tag = args.get("tag")
    if action not in ("save", "load", "list", "delete"):
        return text_result(f"Unknown checkpoint action: {action}", is_error=True)
    if action in ("save", "load", "delete") and not tag:
        return text_result(f"action='{action}' requires 'tag'", is_error=True)
    cmd = f"tools/checkpoint.sh {action}" + (f" {shlex.quote(str(tag))}" if tag else "")
    rc, out, err = run_ssh(f"cd {VM_DIR} && {cmd}", timeout=60)
    return text_result((out + err).strip(), is_error=(rc != 0))


# ---- Offline rootfs & ELF analysis tools ----

def tool_rootfs_find(args):
    flags = [
        "--tree", shlex.quote(args.get("tree", "rootfs")),
        "--pattern", shlex.quote(args.get("pattern", "*")),
        "--max-results", str(int(args.get("max_results", 100))),
    ]
    if args.get("subpath"):
        flags += ["--subpath", shlex.quote(str(args["subpath"]))]
    if args.get("file_type"):
        flags += ["--file-type", shlex.quote(str(args["file_type"]))]
    rc, out, err = run_ssh(f"cd {VM_DIR} && python3 tools/mcp_helper.py rootfs-find {' '.join(flags)}", timeout=30)
    return text_result((out + err).strip(), is_error=(rc != 0))


def tool_rootfs_grep(args):
    flags = [
        "--tree", shlex.quote(args.get("tree", "rootfs")),
        "--query", shlex.quote(str(args["query"])),
        "--max-matches", str(int(args.get("max_matches", 80))),
    ]
    if args.get("subpath"):
        flags += ["--subpath", shlex.quote(str(args["subpath"]))]
    if args.get("glob"):
        flags += ["--glob", shlex.quote(str(args["glob"]))]
    if args.get("ignore_case"):
        flags.append("--ignore-case")
    if args.get("fixed_string"):
        flags.append("--fixed-string")
    if args.get("context_lines"):
        flags += ["--context-lines", str(int(args["context_lines"]))]
    rc, out, err = run_ssh(f"cd {VM_DIR} && python3 tools/mcp_helper.py rootfs-grep {' '.join(flags)}", timeout=40)
    return text_result((out + err).strip(), is_error=(rc != 0))


def tool_rootfs_read(args):
    flags = [
        "--tree", shlex.quote(args.get("tree", "rootfs")),
        "--path", shlex.quote(str(args["path"])),
        "--start-line", str(int(args.get("start_line", 1))),
        "--end-line", str(int(args.get("end_line", 250))),
    ]
    rc, out, err = run_ssh(f"cd {VM_DIR} && python3 tools/mcp_helper.py rootfs-read {' '.join(flags)}", timeout=25)
    return text_result((out + err).strip(), is_error=(rc != 0))


def tool_rootfs_binary_info(args):
    flags = [
        "--path", shlex.quote(str(args["path"])),
        "--min-str-len", str(int(args.get("min_str_len", 5))),
        "--max-lines", str(int(args.get("max_lines", 120))),
    ]
    if args.get("symbol_filter"):
        flags += ["--symbol-filter", shlex.quote(str(args["symbol_filter"]))]
    if args.get("strings_grep"):
        flags += ["--strings-grep", shlex.quote(str(args["strings_grep"]))]
    rc, out, err = run_ssh(f"cd {VM_DIR} && python3 tools/mcp_helper.py rootfs-binary {' '.join(flags)}", timeout=30)
    return text_result((out + err).strip(), is_error=(rc != 0))


TOOLS = [
    {
        "name": "vm_power",
        "description": "Start, stop, or restart the remote Gen5W QEMU/KVM VM on the Linux host (automatically starts VNC on 127.0.0.1:5900, panel.py on 127.0.0.1:8765, and sets non-root socket permissions). Optionally waits until the UI boots and returns a screenshot.",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["start", "stop", "restart"]},
                "profile": {"type": "string", "description": "Car profile name in config/profiles/ (default: 'car'; pass '' for default IONIQ 5 config)."},
                "fresh": {"type": "boolean", "description": "Factory-fresh overlay + MCU memory (default: false)."},
                "unece": {"type": "integer", "enum": [0, 1], "description": "Override UNECE mode (1=enforcing Smack/LUKS, 0=permissive)."},
                "navi": {"type": "boolean", "description": "Mount /navi theme partition (default: true; false passes NAVI=0)."},
                "mods": {"type": "string", "description": "Space-separated custom/ mod names to enable at boot."},
                "wait_ready": {"type": "boolean", "description": "Wait for guest shell + non-black UI screen after start/restart (default: true)."},
                "wait_timeout": {"type": "integer", "description": "Max seconds to wait for boot readiness (default: 50)."},
                "screenshot": {"type": "boolean", "description": "Return inline screenshot once ready (default: false)."},
            },
        },
        "handler": tool_vm_power,
    },
    {
        "name": "vm_status",
        "description": "Check Gen5W VM health on the Linux host: QEMU/panel/MCU processes, socket accessibility, rootfs-ro availability, MCU state (user_mode, ignition, boot), and optionally guest processes + recent Smack denials.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_guest": {"type": "boolean", "description": "Also query guest uptime, processes, and recent Smack denials."},
                "proc_filter": {"type": "string", "description": "grep -E pattern for guest processes."},
                "smack_tail": {"type": "integer", "description": "Number of recent Smack audit lines to return (default: 15)."},
            },
        },
        "handler": tool_vm_status,
    },
    {
        "name": "vm_logs",
        "description": "Fetch filtered diagnostic logs from the VM or host: smack (audit denials), dmesg, systemd (failed units or specific unit status), dlt (latest DLT trace), mcu (micom wire traffic), serial (kernel console log), boothealth (boot metrics summary), or vm (vm-bench/panel logs).",
        "inputSchema": {
            "type": "object",
            "required": ["source"],
            "properties": {
                "source": {"type": "string", "enum": ["smack", "dmesg", "systemd", "dlt", "mcu", "serial", "boothealth", "vm"]},
                "grep": {"type": "string", "description": "Optional case-insensitive regex filter."},
                "unit": {"type": "string", "description": "Systemd unit name when source='systemd'."},
                "tail": {"type": "integer", "description": "Max lines to return (default: 60)."},
            },
        },
        "handler": tool_vm_logs,
    },
    {
        "name": "vm_screenshot",
        "description": "Capture the live 1920x720 Gen5W VM screen and return the image directly inline (~160ms via RAM /dev/shm + persistent SSH mux). Set grid=true for an X/Y pixel coordinate ruler or crop=[x,y,w,h] to zoom into a widget.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "grid": {"type": "boolean", "description": "Overlay cyan/white X/Y pixel coordinate ruler (default: false)."},
                "grid_step": {"type": "integer", "description": "Grid spacing in pixels (default: 100)."},
                "crop": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                "format": {"type": "string", "enum": ["jpeg", "png"]},
                "quality": {"type": "integer"},
                "max_width": {"type": "integer"},
            },
        },
        "handler": tool_vm_screenshot,
    },
    {
        "name": "vm_tap",
        "description": "Tap (x, y) in 1920x720 screen pixels on the Gen5W VM touchscreen, optionally wait and return the updated screenshot inline.",
        "inputSchema": {
            "type": "object",
            "required": ["x", "y"],
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "hold_ms": {"type": "integer"},
                "wait_ms": {"type": "integer"},
                "screenshot": {"type": "boolean"},
                "grid": {"type": "boolean"},
                "format": {"type": "string", "enum": ["jpeg", "png"]},
                "crop": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
            },
        },
        "handler": tool_vm_tap,
    },
    {
        "name": "vm_swipe",
        "description": "Swipe across the 1920x720 Gen5W VM touchscreen (e.g. swipe Home grid pages: 1500,400 -> 300,400), optionally returning the updated screenshot inline.",
        "inputSchema": {
            "type": "object",
            "required": ["x1", "y1", "x2", "y2"],
            "properties": {
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
                "duration_ms": {"type": "integer"},
                "wait_ms": {"type": "integer"},
                "screenshot": {"type": "boolean"},
                "grid": {"type": "boolean"},
                "format": {"type": "string", "enum": ["jpeg", "png"]},
            },
        },
        "handler": tool_vm_swipe,
    },
    {
        "name": "vm_hwkey",
        "description": "Press a physical faceplate/console hardware key (home, map, nav, radio, media, setup, seek_prev, seek_next, etc.), optionally returning the updated screenshot inline.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "long": {"type": "boolean"},
                "wait_ms": {"type": "integer"},
                "screenshot": {"type": "boolean"},
                "grid": {"type": "boolean"},
                "format": {"type": "string", "enum": ["jpeg", "png"]},
            },
        },
        "handler": tool_vm_hwkey,
    },
    {
        "name": "vm_sequence",
        "description": "Run a multi-step UI & guest test workflow in ONE QMP/SSH round-trip. Ops: tap, swipe, hwkey, qcode, wait, shot (returned inline as MCP images), exec.",
        "inputSchema": {
            "type": "object",
            "required": ["steps"],
            "properties": {
                "steps": {"type": "array", "items": {"type": "object"}},
                "timeout": {"type": "integer"},
            },
        },
        "handler": tool_vm_sequence,
    },
    {
        "name": "vm_exec",
        "description": "Run a shell command inside the running Gen5W head-unit OS (Smack Privileged observer shell). Automatically blocks cat /dev/kmsg and LayerManagerControl get scene.",
        "inputSchema": {
            "type": "object",
            "required": ["command"],
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer"},
            },
        },
        "handler": tool_vm_exec,
    },
    {
        "name": "vm_push",
        "description": "Push local Mac files/directories straight into a directory inside the running Gen5W VM (auto-applies Smack floor label '_') with optional post_exec guest command.",
        "inputSchema": {
            "type": "object",
            "required": ["local_paths", "guest_dir"],
            "properties": {
                "local_paths": {"type": "array", "items": {"type": "string"}},
                "guest_dir": {"type": "string"},
                "post_exec": {"type": "string"},
            },
        },
        "handler": tool_vm_push,
    },
    {
        "name": "vm_pull",
        "description": "Pull files/directories from inside the running Gen5W VM to a local Mac directory or inline as text.",
        "inputSchema": {
            "type": "object",
            "required": ["guest_paths"],
            "properties": {
                "guest_paths": {"type": "array", "items": {"type": "string"}},
                "local_dir": {"type": "string"},
                "inline_text": {"type": "boolean"},
            },
        },
        "handler": tool_vm_pull,
    },
    {
        "name": "vm_mcu",
        "description": "Control or query the emulated vehicle microcontroller (ignition_on, ignition_off, reset, state, stats, placeholders, or raw mcuctl command).",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["ignition_on", "ignition_off", "reset", "state", "stats", "placeholders", "raw"]},
                "raw": {"type": "string"},
            },
        },
        "handler": tool_vm_mcu,
    },
    {
        "name": "vm_can",
        "description": "Interact with the VM's virtual CAN bus (signals, set, send, dump, ids).",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["signals", "set", "send", "dump", "ids"]},
                "signal": {"type": "string"},
                "value": {"type": "integer"},
                "can_id": {"type": "string"},
                "data": {"type": "string"},
                "seconds": {"type": "integer"},
            },
        },
        "handler": tool_vm_can,
    },
    {
        "name": "vm_checkpoint",
        "description": "Save, load, list, or delete live QEMU checkpoints (memory + devices + disk state) for fast rollback.",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["save", "load", "list", "delete"]},
                "tag": {"type": "string"},
            },
        },
        "handler": tool_vm_checkpoint,
    },
    {
        "name": "rootfs_find",
        "description": "Search files, directories, and symlinks inside the extracted Gen5W head-unit rootfs (or new_gui theme assets). Works even when the VM is stopped.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tree": {"type": "string", "enum": ["rootfs", "new_gui"], "description": "Which extracted firmware tree to search (default: rootfs)."},
                "subpath": {"type": "string", "description": "Optional subdirectory to restrict search (e.g. 'app/share/AppHomeScreen', 'etc/systemd')."},
                "pattern": {"type": "string", "description": "Glob or substring match on filename/path (e.g. '*HomeScreen*.qml', '*.service')."},
                "file_type": {"type": "string", "enum": ["", "f", "d", "l"]},
                "max_results": {"type": "integer", "description": "Max entries to return (default: 100)."},
            },
        },
        "handler": tool_rootfs_find,
    },
    {
        "name": "rootfs_grep",
        "description": "Fast regex or literal text search across the extracted Gen5W rootfs (QML, JS, systemd units, shell scripts, configs, D-Bus files). Works even when the VM is stopped.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Regex (or literal if fixed_string=true) pattern to search."},
                "tree": {"type": "string", "enum": ["rootfs", "new_gui"]},
                "subpath": {"type": "string", "description": "Subdirectory to search (e.g. 'app/share/AppHomeScreen', 'etc')."},
                "glob": {"type": "string", "description": "Optional filename include glob (e.g. '*.qml', '*.service', '*.sh')."},
                "ignore_case": {"type": "boolean"},
                "fixed_string": {"type": "boolean"},
                "context_lines": {"type": "integer"},
                "max_matches": {"type": "integer", "description": "Max lines to return (default: 80)."},
            },
        },
        "handler": tool_rootfs_grep,
    },
    {
        "name": "rootfs_read",
        "description": "Read a file from the extracted Gen5W rootfs (or new_gui) with line numbers, SHA-256 hash, permissions, symlink target, and its firmware Smack label from /etc/smack-relabel-ro.sh. Works even when the VM is stopped.",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Path inside the firmware tree (e.g. '/app/share/AppHomeScreen/qml_eco3.0/component/QMenuPageNoDrag.qml')."},
                "tree": {"type": "string", "enum": ["rootfs", "new_gui"]},
                "start_line": {"type": "integer", "description": "First line (1-indexed, default: 1)."},
                "end_line": {"type": "integer", "description": "Last line inclusive (default: 250)."},
            },
        },
        "handler": tool_rootfs_read,
    },
    {
        "name": "rootfs_binary_info",
        "description": "Analyze any ELF binary or shared library in the extracted Gen5W rootfs: file info, SHA-256, Smack label, dynamic dependencies (NEEDED/SONAME/RPATH), filtered dynamic symbols, and filtered strings. Works even when the VM is stopped.",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Path to ELF binary or .so in rootfs (e.g. '/app/bin/AppHomeScreen', '/app/lib/libCarPlayAppFramework.so')."},
                "symbol_filter": {"type": "string", "description": "Optional case-insensitive regex to filter dynamic symbols."},
                "strings_grep": {"type": "string", "description": "Optional case-insensitive regex to filter extracted strings (e.g. 'com\\.lge|qml|dbus')."},
                "min_str_len": {"type": "integer", "description": "Minimum string length (default: 5)."},
                "max_lines": {"type": "integer", "description": "Max symbol/string lines returned (default: 120)."},
            },
        },
        "handler": tool_rootfs_binary_info,
    },
]

TOOL_MAP = {t["name"]: t for t in TOOLS}


def write_msg(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def handle_request(req):
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params") or {}
    if rid is None:
        return

    if method == "initialize":
        proto = params.get("protocolVersion") or "2024-11-05"
        write_msg({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "gen5w-vm", "version": "1.1.0"},
            },
        })
    elif method == "ping":
        write_msg({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "tools/list":
        tool_defs = [
            {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
            for t in TOOLS
        ]
        write_msg({"jsonrpc": "2.0", "id": rid, "result": {"tools": tool_defs}})
    elif method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        tool = TOOL_MAP.get(name)
        if not tool:
            write_msg({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Unknown tool: {name}"}})
            return
        try:
            result = tool["handler"](arguments)
        except Exception as exc:
            result = text_result(f"Tool '{name}' error: {exc}", is_error=True)
        write_msg({"jsonrpc": "2.0", "id": rid, "result": result})
    else:
        write_msg({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}})


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            sys.stderr.write(f"Invalid JSON-RPC input: {e}\n")
            continue
        handle_request(req)


if __name__ == "__main__":
    main()
