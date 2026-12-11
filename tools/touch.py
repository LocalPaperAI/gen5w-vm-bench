#!/usr/bin/env python3
"""Touch the stock-init VM's screen through QMP (the tablet is a touchscreen in the guest).

  sudo python3 touch.py tap X Y [hold_ms]
  sudo python3 touch.py swipe X1 Y1 X2 Y2 [duration_ms]
  sudo python3 touch.py key <qcode>            (e.g. home, esc, ret)
Coordinates are screen pixels (SCREEN_W x SCREEN_H in config/unit.conf: 1920x720).
Another run directory: sudo RUN=<dir> python3 touch.py …
"""
import json, re, socket, sys, time
import os
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOCK = os.path.join(os.environ.get("RUN") or os.path.join(ROOT, "run"), "qmp.sock")
def screen(conf=os.path.join(ROOT, "config", "unit.conf")):
    """The panel size the unit was started with: the plain assignments SCREEN_W= and SCREEN_H=."""
    size = {"SCREEN_W": 1920, "SCREEN_H": 720}          # used when the file or a value cannot be read
    try:
        with open(conf) as f:
            for line in f:
                m = re.match(r"""\s*(SCREEN_[WH])=["']?(\d+)["']?\s*(#.*)?$""", line)
                if m and int(m.group(2)) > 1: size[m.group(1)] = int(m.group(2))
    except OSError:
        pass
    return size["SCREEN_W"], size["SCREEN_H"]


def main(a):
    W, H = screen()
    try:
        if not a or a[0] not in ("tap", "swipe", "key") or len(a) < {"tap": 3, "swipe": 5, "key": 2}[a[0]]:
            raise ValueError
        numbers = [float(x) for x in a[1:]] if a[0] != "key" else []
    except ValueError:
        sys.stderr.write(__doc__.split("\n\n")[1] + "\n")
        return 1
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(SOCK)
    except OSError as e:
        sys.stderr.write("!! no unit on %s (%s)\n" % (SOCK, e.strerror or e))
        return 1
    f = s.makefile("rw"); f.readline()
    errors = []

    def cmd(c, **kw):
        f.write(json.dumps({"execute": c, "arguments": kw} if kw else {"execute": c}) + "\n"); f.flush()
        while True:
            r = json.loads(f.readline())
            if "error" in r: errors.append(r["error"].get("desc", str(r["error"])))
            if "return" in r or "error" in r: return r

    def move(x, y):
        cmd("input-send-event", events=[{"type": "abs", "data": {"axis": "x", "value": int(x * 32767 / (W - 1))}},
                                        {"type": "abs", "data": {"axis": "y", "value": int(y * 32767 / (H - 1))}}])

    def btn(down):
        cmd("input-send-event", events=[{"type": "btn", "data": {"down": down, "button": "left"}}])

    cmd("qmp_capabilities")
    if a[0] == "tap":
        x, y = numbers[0], numbers[1]; hold = numbers[2] / 1000 if len(numbers) > 2 else 0.12
        move(x, y); time.sleep(0.05); btn(True); time.sleep(hold); btn(False)
    elif a[0] == "swipe":
        x1, y1, x2, y2 = numbers[:4]; dur = numbers[4] / 1000 if len(numbers) > 4 else 0.4
        move(x1, y1); time.sleep(0.05); btn(True)
        n = 20
        for i in range(1, n + 1):
            move(x1 + (x2 - x1) * i / n, y1 + (y2 - y1) * i / n); time.sleep(dur / n)
        time.sleep(0.05); btn(False)
    else:
        cmd("send-key", keys=[{"type": "qcode", "data": a[1]}])
    if errors:
        sys.stderr.write("!! QEMU: %s\n" % errors[0])
        return 1
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
