#!/usr/bin/env python3
"""QMP screendump of the stock-init VM -> PNG.  Usage: sudo python3 shot.py <out.png> [qmp.sock]
Without a socket argument: qmp.sock in the run directory (another one: sudo RUN=<dir> python3 shot.py …)."""
import socket, json, sys, os, subprocess, tempfile
out = os.path.abspath(sys.argv[1])
RUN = os.environ.get("RUN") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run")
sock = sys.argv[2] if len(sys.argv) > 2 else os.path.join(RUN, "qmp.sock")
s = socket.socket(socket.AF_UNIX); s.connect(sock); f = s.makefile("rw")
f.readline()
def cmd(c, **a):
    f.write(json.dumps({"execute": c, "arguments": a} if a else {"execute": c}) + "\n"); f.flush()
    while True:
        r = json.loads(f.readline())
        if "return" in r or "error" in r: return r
cmd("qmp_capabilities")
r = cmd("screendump", filename=out, format="png")
if "error" in r:
    ppm = out + ".ppm"; r = cmd("screendump", filename=ppm)
    from PIL import Image; Image.open(ppm).save(out); os.unlink(ppm)
try:
    from PIL import Image
    im = Image.open(out).convert("RGB"); px = list(im.resize((480, 180)).getdata())
    nb = sum(1 for p in px if sum(p) > 30) * 100 // len(px)
    # content: the share of pixels that differ clearly from the picture's most frequent colour.
    # A loading screen or an empty background is near 0, a home screen above 5, a map above 10.
    common = max(set(px[::7]), key=px[::7].count)
    content = sum(1 for p in px if max(abs(p[i] - common[i]) for i in range(3)) > 24) * 100 // len(px)
    print(f"{out} {im.size[0]}x{im.size[1]} non-black={nb}% content={content}%")
except Exception as e:
    print(out, "saved;", e)
