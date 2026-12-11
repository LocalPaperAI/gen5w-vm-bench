#!/usr/bin/env python3
"""Map micom->head-unit opcodes to the D-Bus Notify… signals the stock daemon publishes.

Method: start dbus-monitor in the guest (observer shell), send one frame per candidate opcode
through the running emulator's control socket with a payload that starts with the opcode itself,
then pair every observed signal with the opcode found in its first two payload bytes.

Usage: sudo python3 mcu/scan_events.py <first_hex> <last_hex> [payload_len]
       (another run directory: sudo RUN=<dir> python3 mcu/scan_events.py …)
"""
import atexit, socket, subprocess, sys, time
import os
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.environ.get("RUN") or os.path.join(ROOT, "run")
VMSH = os.path.join(ROOT, "tools", "vmsh.py")
lo, hi = int(sys.argv[1], 16), int(sys.argv[2], 16)
plen = int(sys.argv[3]) if len(sys.argv) > 3 else 16

def vm(cmd, t=60):
    return subprocess.run(["python3", VMSH, f"{RUN}/sh.sock", cmd], capture_output=True, text=True, timeout=t).stdout

def ctl(line):
    s = socket.socket(socket.AF_UNIX); s.connect(f"{RUN}/mcu-ctl.sock"); s.sendall(line.encode()); r = s.recv(65536).decode(); s.close(); return r.strip()

ctl("quiet")
atexit.register(ctl, "verbose")         # however the scan ends: the emulator is not left quiet
dur = int((hi - lo + 1) * 0.03) + 6
vm(f"(timeout {dur} dbus-monitor --system \"type='signal'\" > /tmp/scan.txt 2>&1 &); sleep 1; echo started")
time.sleep(1.5)
for op in range(lo, hi + 1):
    pl = bytes([op >> 8, op & 0xFF]) + bytes(plen - 2)
    a = ctl(f"send {op:04x} {pl.hex()}")
    if a != "ok":                       # "not connected": no unit; without this the table is just empty
        sys.exit(f"scan_events: stopped at {op:04x}, the emulator answered: {a or '(nothing)'}")
    time.sleep(0.025)
time.sleep(4)
AWK = r'''/^signal/ { m=""; p=""; i=""; for (k=1;k<=NF;k++) { if ($k ~ /^member=/) m=substr($k,8); if ($k ~ /^path=/) p=substr($k,6); if ($k ~ /^interface=/) i=substr($k,11) } want=(i ~ /micom/); next }
want && /^ +[0-9a-f][0-9a-f] / { print $1 $2, i, m; want=0 }
want && /^ +(string|int32|uint32|byte|boolean)/ { print "----", i, m, $0; want=0 }'''
out = vm("pidof micommanager_userspace >/dev/null && echo DAEMON_ALIVE || echo DAEMON_DEAD; wc -l < /tmp/scan.txt; awk '" + AWK + "' /tmp/scan.txt | sort | uniq -c", t=120)
print(out)
