#!/usr/bin/env python3
"""A local panel that plays the car: one page in a browser from which a person drives a running unit.

    tools/panel.py [--port N] [--no-screen]
                                 serve the page on http://127.0.0.1:N/ until Ctrl-C (default port
                                 8765; 0 takes a free one); --no-screen starts with the picture of
                                 the screen paused
    RUN=<dir> selects the unit (default run/).  The address to open is printed at the start.

What the page can do:
    the screen        a picture of the unit's screen, taken again about every 1.5 s while the page
                      is visible (a checkbox pauses it).  A click on it is a tap at that pixel of
                      the unit; press, move and release is a swipe.
    hardware keys     one button per key of mcu/protocol.json, grouped by the event that carries
                      them (faceplate, console controller), with a long press for the faceplate
                      keys.  A key that is not established there has a dashed outline.
    microcontroller   report ignition on or off to the home application (event 8340: the text
                      under the buttons is that event's entry in mcu/protocol.json, with its
                      status), reset the unit, and the emulator's state line.
    the car           one row per signal of tools/car.py - name, message, bits, status, what it
                      is - with a value to set; what the car sends now, and per message a button
                      that stops it.  Values are the plain numbers in those bits, as in car.py.
    a log             the last actions and what came of them, and how full the unit's log
                      partition is (asked rarely: it costs a call into the unit).

What it rests on.  The panel does nothing by itself: every action is one call of a tool that
exists, with a fixed argument vector, RUN in its environment and a time limit -
    tools/shot.py, tools/touch.py     as  sudo -n RUN=<dir> python3 tools/… (never a prompt: without
                                      a sudo credential the page shows sudo's refusal)
    tools/hwkey.sh, tools/mcuctl.sh, tools/logcap.sh
                                      as they are.  They call sudo themselves, so  sudo -n true  is
                                      asked first (a yes is relied on for a minute) and its refusal
                                      is shown instead of a password prompt in a terminal nobody
                                      looks at
A visible page therefore means a sudo call about every second and a half: each one is a line in
the system's log and, as sudo is usually set up, renews the credential.  A failed call shows on
the page with the tool's last line.

The car is tools/car.py's own.  When a car already runs for this run directory (its socket
<run>/car.sock answers "show") the panel talks to that one; otherwise it runs a Car in a thread on
the bus of tools/canbridge.py and serves <run>/car.sock itself, so that "tools/car.py set …" and
the page reach the same car.  Without a bridge, or while the unit's relay has not answered, the
car part of the page says so and the rest works; so it does while something takes connections on
<run>/car.sock without answering (a car that is busy, or stopped): the panel starts no car next to
it.  The panel's own car lasts as long as the bus: when the unit is started again a new car starts,
with nothing set.
!! Do not start "tools/car.py run" while the panel's own car runs: car.py takes the socket over
without asking.  The panel notices within a second, stops sending and talks to the new car.

What is known about a key, the ignition event or a signal is read from mcu/protocol.json once, at
the start.  Nothing here adds to it: an inferred key stays inferred, and no value a real car sends
is claimed.

For the local machine only.  The server binds 127.0.0.1 and nothing else, refuses requests whose
Host header is not 127.0.0.1:<port> or localhost:<port> and requests a browser marks as coming
from another site, and takes an action only with a token that is made at the start and written
into the page (a page of another origin cannot read it).  The picture and the state are given
without the token: a page of another site, in a browser that does not mark its requests
(Sec-Fetch-Site), can make the panel take a picture or ask for the state.  It gets no answer it
is allowed to read, and it cannot act.  There is no login and no encryption: whoever can open a
connection from this machine and read the page can drive the unit, and through it the tools
above, which run as root.  Do not forward the port.

The interface behind the page (JSON; a refusal is one plain line: 400 for a request that is not
one of these, 403 without the token or under another host name, 404, and 500 for a fault of the
panel itself):
    GET  /               the page
    GET  /screen.png     a picture taken now (503 and the reason when there is none); requests
                         that arrive while one is taken get that one
    GET  /api/state      {run, screen, mcu, bridge, car: {mode, note, signals, sent}, log_partition,
                         actions}
    POST /api/tap        {x, y}
    POST /api/swipe      {x1, y1, x2, y2}
    POST /api/key        {name, long}
    POST /api/mcu        {action: "ignition_on" | "ignition_off" | "reset"}
    POST /api/car        {set: {name: value}} or {hold: "<id>#<data>"}  ("<id>#" stops the message)
A POST needs the header X-Panel-Token and a body of at most 4096 bytes; every value is checked
before anything is run.  The answer to a request that was run is {ok, result}: ok says whether
the tool succeeded, result is its last line.

Exit status: 0; 1 for a wrong argument, a mcu/protocol.json that cannot be used, or a port that
cannot be opened.
"""
import ast
import collections
import hmac
import http.server
import json
import os
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.dont_write_bytecode = True
sys.path[:0] = [HERE, os.path.join(ROOT, "mcu")]
import canbridge                    # noqa: E402  (the bus client)
import car                          # noqa: E402  (the car: Car, signals, serve, ask_car)
import protocol                     # noqa: E402  (key names, the entry of event 8340)

PORT = 8765
MAX_BODY = 4096                     # bytes of a POST body
REFRESH_MS, STATE_MS = 1500, 3000   # how often the page asks for the picture and for the state
STATE_FOR = 1.0                     # seconds a state is good for: two open pages do not double the calls
SUDO_FOR = 60.0                     # seconds a successful "sudo -n true" is relied on
BUS_WAIT = 3.0                      # seconds the CAN bridge is given to take a connection
LOGCAP_EVERY, LOGCAP_RETRY = 600.0, 60.0
LOG_LINES = 50
PNG = b"\x89PNG\r\n\x1a\n"
KEY_GROUPS = {"8370": "faceplate", "8371": "console controller"}
IGNITION = {"ignition_on": ("2f",), "ignition_off": ("00",)}       # the byte of event 8340: a car switched on / off
# seconds a call may take.  The tools have limits of their own below these (mcuctl.sh 10 s on its
# socket, logcap.sh 30 s in the unit after up to 40 s of waiting for the observer shell).
LIMIT = {"shot": 20, "tap": 15, "swipe": 20, "key": 20, "mcu": 20, "logcap": 90, "sudo": 10}
OWN = "the panel's own car, on the CAN bridge; tools/car.py set … reaches it too"
RUNNING = "a car that was already running for this unit (tools/car.py run); the panel talks to it"


def one_line(text, limit=300):
    return " ".join(str(text).split())[:limit]


def last_line(out):
    lines = [l.strip() for l in out.replace("\r", "\n").split("\n") if l.strip()]
    return one_line(lines[-1]) if lines else ""


def screen_size(path=os.path.join(HERE, "touch.py")):
    """(width, height) of the unit's panel, from the function tools/touch.py converts its own
    coordinates with.  touch.py is a script that acts when it is loaded, so only its screen() is
    taken out of it.  1920x720, and a line that says so, when that cannot be done."""
    try:
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        found = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "screen"]
        space = {"os": os, "re": re, "ROOT": os.path.dirname(os.path.dirname(os.path.abspath(path)))}
        exec(compile(ast.Module(body=found[:1], type_ignores=[]), path, "exec"), space)
        w, h = space["screen"]()
        return int(w), int(h)
    except Exception as e:                      # whatever a changed touch.py may do
        sys.stderr.write("!! the screen size could not be taken from %s (%s): 1920x720 is assumed\n" % (path, e))
        return 1920, 720


def tool_name(argv):
    """The script an argument vector runs (not the sudo or python3 in front of it)."""
    return os.path.basename(next((a for a in argv if a.endswith((".py", ".sh"))), argv[0]))


def run_tool(argv, env, timeout, popen=subprocess.Popen):
    """Run one tool: (exit status, what it printed).  126 when it could not be started, 124 when it
    took longer than timeout seconds.  A tool under sudo is root's process and cannot be ended
    from here; one that does not end is left to itself, and its exit status is taken when it does."""
    name = tool_name(argv)
    try:
        p = popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                  text=True, errors="replace")
    except OSError as e:
        return 126, "%s could not be started: %s" % (name, e.strerror or e)
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out
    except subprocess.TimeoutExpired:
        pass
    said = "%s took longer than %g s" % (name, timeout)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            p.send_signal(sig)
            p.communicate(timeout=2)
            return 124, said + " and was ended"
        except subprocess.TimeoutExpired:
            continue
        except OSError:                         # EPERM: root's
            break
    p.stdout.close()
    threading.Thread(target=p.wait, daemon=True).start()
    return 124, said + " and did not end when told to (under sudo it is root's process): it is left to itself"


class Wrong(Exception):
    """A request that is not one of ours: answered with 400 and this one line."""


def fields(obj, required, optional=()):
    if not isinstance(obj, dict):
        raise Wrong("the body is not a JSON object")
    for k in obj:
        if k not in required and k not in optional:
            raise Wrong("unknown field %s" % one_line(json.dumps(k), 40))
    for k in required:
        if k not in obj:
            raise Wrong("no field \"%s\"" % k)


def whole(value, name, top):
    """value when it is a whole number from 0 to top; true, 1.0 and "1" are not."""
    if type(value) is not int or not 0 <= value <= top:
        raise Wrong("%s is not a whole number from 0 to %d" % (name, top))
    return value


# ---- the car -------------------------------------------------------------------------------------
class Stop(Exception):
    pass


BUS_LOCK = threading.Lock()
BUS_STUCK = {}                      # path of a bus socket -> the threads that still wait in its connect()


def open_bus(run, seconds=None):
    """canbridge.bus(run), given up after seconds (BUS_WAIT).  Its connect() has no time limit, and
    a bridge that is stopped takes no connection once its queue is full: the state and the car
    would wait with it, for as long as it takes.  While a connect that was given up still waits,
    no new one is started; what it still gets is closed."""
    seconds = BUS_WAIT if seconds is None else seconds
    path, box = os.path.join(run, "canbus.sock"), []

    def connect():
        try:
            got = canbridge.bus(run)
        except Exception as e:                  # NoBus, and whatever else: raised where it was asked for
            got = e
        with BUS_LOCK:
            if not box:
                box.append(got)
            elif not isinstance(got, Exception):
                got.close()                     # given up meanwhile

    with BUS_LOCK:
        stuck = BUS_STUCK[path] = [t for t in BUS_STUCK.get(path, []) if t.is_alive()]
        if stuck:
            raise canbridge.NoBus("the CAN bridge on %s still takes no connection: is it stopped?" % path)
    t = threading.Thread(target=connect, daemon=True, name="panel-bus")
    t.start()
    t.join(seconds)
    with BUS_LOCK:
        if not box:
            box.append(None)
            BUS_STUCK[path].append(t)
            raise canbridge.NoBus("the CAN bridge on %s takes no connection (waited %g s): is it stopped?"
                                  % (path, seconds))
    if isinstance(box[0], Exception):
        raise box[0]
    return box[0]


class CarSide:
    """Where the car is: one that runs already (mode "running"), the panel's own in a thread
    ("own"), or none - with the reason."""

    def __init__(self, run, sigs, note, period=car.PERIOD):
        self.run, self.sigs, self.note, self.period = run, sigs, note, period
        self.path = os.path.join(run, "car.sock")
        self.lock = threading.Lock()
        self.mode, self.why, self.next_look = "none", "not looked for yet", 0.0
        self.look_every, self.check_every = 2.0, 1.0
        self.thread = None
        self.ours = None                # (device, inode) of the socket the panel's car serves
        self.muted = False              # another car took the socket over: ours sends nothing more
        self.retire = self.closed = False
        self.ended = self.ended_said = ""

    def look(self):
        """(mode, a sentence about it).  Looks for a car again when there is none, at most every
        look_every seconds: a running one first, then the bridge for a car of the panel's own."""
        with self.lock:
            if self.closed:
                return "none", "the panel is ending"
            if self.thread is not None and self.thread.is_alive() and not self.muted:
                return "own", OWN
            now = time.monotonic()
            if now >= self.next_look:
                self.next_look = now + self.look_every
                self.mode, self.why = self.find()
            return self.mode, self.why

    def find(self):
        try:
            car.ask_car(self.run, "show")
            return "running", RUNNING
        except car.Refused:
            pass
        mine = self.thread is not None and self.thread.is_alive()
        if self.listens():
            # serve() would remove that socket and two cars would send: none of the panel's own
            # while something is there, also when it is only busy (a scenario step) or stopped
            if mine:
                return "none", "the car that took %s over does not answer" % self.path
            return "none", ("something takes connections on %s and does not answer: a car that is busy or stopped?  "
                            "The panel starts none next to it" % self.path)
        if mine:
            # ours, muted, and the car that took its socket is gone: ours ends, and with it what
            # is left of that socket
            self.retire = True
            self.thread.join(self.check_every + 1.0)
            if self.thread.is_alive():
                return "none", "the panel's former car has not ended yet"
        try:
            bus = open_bus(self.run)
        except canbridge.NoBus as e:
            return "none", "%s%s" % (e, "; " + self.ended if self.ended else "")
        status = canbridge.ask(bus)
        if status is None or "relay=answered" not in status:
            bus.close()
            return "none", "the CAN bridge has no answer from the unit's relay (%s)" % (status or "no status")
        self.retire = self.muted = False
        self.ours, self.ended = None, ""
        self.thread = threading.Thread(target=self.drive, args=(bus,), daemon=True, name="panel-car")
        self.thread.start()
        end = time.monotonic() + 2.0
        while self.ours is None and self.thread.is_alive() and time.monotonic() < end:
            time.sleep(0.01)
        if not self.thread.is_alive():
            return "none", self.ended or "the panel's own car did not start"
        self.ended_said = ""
        return "own", OWN

    def listens(self):
        """Whether something takes connections on the car's socket; a car that is busy does, too."""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(2.0)
            s.connect(self.path)
            return True
        except OSError:
            return False
        finally:
            s.close()

    def drive(self, bus):
        """The panel's own car, until it is retired or the bus is gone: car.py's serve() as it is,
        around a Car whose tick also empties the bus (nobody else reads this end, and the bridge
        drops a client that does not read) and watches the socket."""
        c = car.Car(self.sigs, lambda text: bus.sendall((text + "\n").encode()), self.period, log=lambda m: None)
        tick, check = c.tick, [0.0]

        def guarded():
            if self.retire:
                raise Stop()
            if not self.muted:
                while select.select([bus], [], [], 0)[0]:
                    if not bus.recv(65536):
                        raise OSError("the CAN bridge closed the bus")
            now = time.monotonic()
            if now >= check[0]:
                check[0] = now + self.check_every
                try:
                    st = os.stat(self.path)
                    seen = (st.st_dev, st.st_ino)
                except OSError:
                    seen = None
                if self.ours is None:
                    self.ours = seen                    # the first tick: serve() has just bound it
                elif seen is None:
                    if self.muted:
                        raise Stop()
                    raise OSError("its socket %s was removed" % self.path)
                elif seen != self.ours and not self.muted:
                    # serve() removes the socket's path when it ends, and that path is another
                    # car's now: this one stays, silent, until that car is gone or the panel ends
                    self.muted, c.send = True, lambda text: None
                    bus.close()
                    self.note("another car took %s over: the panel's own car has stopped sending" % self.path, False)
            return tick()

        c.tick = guarded
        try:
            car.serve(self.run, c)
        except Stop:
            pass
        except OSError as e:
            self.ended = "the panel's own car ended: %s" % (e.strerror or e)
            if self.ended != self.ended_said:           # once, not at every new try
                self.note(self.ended, False)
            self.ended_said = self.ended
        finally:
            bus.close()

    def ask(self, line):
        """(True, the car's answer) or (False, why not) for one line of car.py's socket."""
        mode, why = self.look()
        if mode == "none":
            return False, "no car: %s" % why
        try:
            answer = car.ask_car(self.run, line)
        except car.Refused as e:
            return False, str(e)
        if answer.startswith("error:"):
            return False, one_line(answer[len("error:"):])
        return True, answer

    def close(self):
        """Stop the panel's own car; its socket goes with it.  A socket that another car took over
        is left alone: the thread then stays, silent, until the process ends."""
        with self.lock:
            self.closed = True
            t = self.thread
            if t is None or not t.is_alive():
                return
            if self.muted and self.listens():
                return
            self.retire = True
        t.join(3.0)


# ---- the panel -----------------------------------------------------------------------------------
class Panel:
    """Everything behind the page.  runner(argv, env, timeout) -> (exit status, output) runs a
    tool; the tests put a stand-in in its place."""

    def __init__(self, run, doc, paused=False, runner=run_tool, clock=time.time, out=None, spawn=None):
        self.run, self.doc, self.paused, self.runner, self.clock = run, doc, paused, runner, clock
        self.out = out or (lambda m: print(time.strftime("%H:%M:%S ") + m, flush=True))
        self.spawn = spawn or (lambda f: threading.Thread(target=f, daemon=True).start())
        self.env = dict(os.environ, RUN=run)
        self.token, self.nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(12)
        self.hosts = ()                                         # set when the port is known
        self.width, self.height = screen_size()
        self.sigs = car.signals(doc)
        self.key_event = {n: ev for ev, names in protocol.key_names(doc).items() for n in names}
        self.car = CarSide(run, self.sigs, self.note)
        self.tmp = tempfile.mkdtemp(prefix="i5-panel-")         # the pictures, one at a time
        self.lock = threading.Lock()
        self.actions = collections.deque(maxlen=LOG_LINES)
        self.qmp = threading.Lock()                             # shot.py and touch.py use QEMU's one monitor
        self.shots = threading.Condition()
        self.shot_running, self.shot_count, self.shot_result, self.shot_error = False, 0, None, None
        self.sudo_until = 0.0
        self.states = threading.Lock()
        self.changes, self.cached = 0, None                     # cached: (changes, when, the state)
        self.logcap_line, self.logcap_at, self.logcap_ok, self.logcap_busy = "", None, False, False
        self.html = None

    def listen_on(self, port):
        self.hosts = ("127.0.0.1:%d" % port, "localhost:%d" % port)
        if port == 80:                                          # which a browser leaves out of the Host header
            self.hosts += ("127.0.0.1", "localhost")

    def close(self):
        self.car.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- tools ----------------------------------------------------------------------------------
    def note(self, text, ok=True):
        with self.lock:
            self.actions.appendleft({"time": time.strftime("%H:%M:%S"), "text": text, "ok": ok})
        self.out(text if ok else "!! " + text)

    def sudo_refusal(self):
        """None, or why a tool that calls sudo itself is not run now: it would ask for a password."""
        if self.clock() < self.sudo_until:
            return None
        st, out = self.runner(["sudo", "-n", "true"], self.env, LIMIT["sudo"])
        if st == 0:
            self.sudo_until = self.clock() + SUDO_FOR
            return None
        return ("sudo needs a password (%s): run  sudo -v  in the terminal the panel was started from"
                % (last_line(out) or "sudo -n true ended with status %d" % st))

    def tool(self, argv, limit, own_sudo=False):
        """(True, the last line the tool printed, all of it) or (False, why not, all of it)."""
        if own_sudo:
            why = self.sudo_refusal()
            if why:
                return False, why, ""
        st, out = self.runner(argv, self.env, limit)
        if st != 0:
            return False, last_line(out) or "%s ended with status %d" % (tool_name(argv), st), out
        return True, last_line(out), out

    def as_root(self, script, *args):
        return ["sudo", "-n", "RUN=%s" % self.run, "python3", os.path.join(HERE, script)] + [str(a) for a in args]

    def act(self, label, argv, limit, own_sudo=False, lock=None):
        """One action of the page: run it, note it, and say how it went."""
        if lock is None:
            ok, line, _ = self.tool(argv, limit, own_sudo)
        else:
            with lock:
                ok, line, _ = self.tool(argv, limit, own_sudo)
        return self.done(label, ok, line)

    def changed(self):
        with self.lock:
            self.changes += 1                           # a state from before this is not handed out again

    def done(self, label, ok, line):
        self.changed()
        self.note("%s: %s" % (label, line or "ok"), ok)
        return {"ok": ok, "result": line or "ok"}

    # -- the actions ----------------------------------------------------------------------------
    def do_tap(self, obj):
        fields(obj, ("x", "y"))
        x, y = whole(obj["x"], "x", self.width - 1), whole(obj["y"], "y", self.height - 1)
        return self.act("tap %d %d" % (x, y), self.as_root("touch.py", "tap", x, y), LIMIT["tap"], lock=self.qmp)

    def do_swipe(self, obj):
        fields(obj, ("x1", "y1", "x2", "y2"))
        p = [whole(obj[k], k, (self.width if k[0] == "x" else self.height) - 1) for k in ("x1", "y1", "x2", "y2")]
        return self.act("swipe %d %d to %d %d" % tuple(p), self.as_root("touch.py", "swipe", *p), LIMIT["swipe"],
                        lock=self.qmp)

    def do_key(self, obj):
        fields(obj, ("name",), ("long",))
        name, long = obj["name"], obj.get("long", False)
        if not isinstance(name, str) or name not in self.key_event:
            raise Wrong("no key of that name (mcu/protocol.json lists them)")
        if not isinstance(long, bool):
            raise Wrong("long is not true or false")
        if long and self.key_event[name] != "8370":
            raise Wrong("a long press is known for the faceplate keys only (tools/hwkey.sh)")
        return self.act("key %s%s" % (name, ", long press" if long else ""),
                        [os.path.join(HERE, "hwkey.sh"), name] + (["long"] if long else []), LIMIT["key"], own_sudo=True)

    def do_mcu(self, obj):
        fields(obj, ("action",))
        action = obj["action"]
        if not isinstance(action, str) or action not in ("ignition_on", "ignition_off", "reset"):
            raise Wrong("action is not ignition_on, ignition_off or reset")
        if action == "reset":
            return self.act("reset of the unit", [os.path.join(HERE, "mcuctl.sh"), "reset"], LIMIT["mcu"], own_sudo=True)
        data = IGNITION[action]
        return self.act("ignition %s reported to the home application (event 8340: %s)" % (action[9:], " ".join(data)),
                        [os.path.join(HERE, "mcuctl.sh"), "send", "8340"] + list(data), LIMIT["mcu"], own_sudo=True)

    def do_car(self, obj):
        fields(obj, (), ("set", "hold"))
        if len(obj) != 1:
            raise Wrong("either \"set\": {name: value} or \"hold\": \"<id>#<data>\"")
        if "set" in obj:
            new = obj["set"]
            if not isinstance(new, dict) or not new:
                raise Wrong("set is not an object of signal names and values")
            for name, value in new.items():
                if name not in self.sigs:
                    raise Wrong("no signal of that name (tools/car.py signals lists them)")
                whole(value, name, self.sigs[name].top)
            line = "set " + " ".join("%s=%d" % nv for nv in new.items())
        else:
            frame = canbridge.parse_frame(obj["hold"]) if isinstance(obj["hold"], str) and len(obj["hold"]) <= 32 else None
            if frame is None:
                raise Wrong("hold is not \"<id-hex>#<data-hex>\" with up to 8 data bytes")
            line = "hold " + canbridge.format_frame(*frame)
        ok, answer = self.car.ask(line)
        if "hold" in obj and not frame[1]:
            line = "stop sending %03x" % frame[0]
        return self.done("car: " + line, ok, one_line(answer))

    ACTIONS = {"/api/tap": do_tap, "/api/swipe": do_swipe, "/api/key": do_key, "/api/mcu": do_mcu, "/api/car": do_car}

    # -- the screen -----------------------------------------------------------------------------
    def screenshot(self):
        """(True, a PNG) or (False, why there is none).  One picture is taken at a time: a request
        that arrives meanwhile waits for that one and gets it."""
        with self.shots:
            if self.shot_running:
                n = self.shot_count
                while self.shot_count == n:
                    self.shots.wait()
                return self.shot_result
            self.shot_running = True
        result = (False, "no picture was taken")
        try:
            result = self.take_shot()
        finally:
            with self.shots:
                self.shot_running, self.shot_result = False, result
                self.shot_count += 1
                self.shots.notify_all()
        error = None if result[0] else result[1]
        if error != self.shot_error:                    # said when it changes, not with every picture
            self.note("screen: %s" % (error or "pictures arrive again"), error is None)
        self.shot_error = error
        return result

    def take_shot(self):
        path = os.path.join(self.tmp, "screen.png")
        try:
            with open(path, "wb"):              # made here: it is this user's to read, whatever the
                pass                            # umask of the root process that fills it
            with self.qmp:
                ok, line, _ = self.tool(self.as_root("shot.py", path), LIMIT["shot"])
            if not ok:
                return False, line
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            return False, "no picture from tools/shot.py (%s)" % (e.strerror or e)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        if not data:
            return False, "tools/shot.py left no picture"
        if not data.startswith(PNG):
            return False, "what tools/shot.py wrote is not a PNG"
        return True, data

    # -- the state ------------------------------------------------------------------------------
    def state(self):
        with self.states:
            c, changes = self.cached, self.changes
            if c is not None and c[0] == changes and self.clock() - c[1] < STATE_FOR:
                return c[2]
            mcu, bridge, the_car, logcap = self.mcu_state(), self.bridge_state(), self.car_state(), self.log_partition()
            with self.lock:
                actions = list(self.actions)
            state = {"run": self.run, "mcu": mcu, "bridge": bridge, "car": the_car, "log_partition": logcap,
                     "screen": {"width": self.width, "height": self.height, "error": self.shot_error},
                     "actions": actions}
            self.cached = (changes, self.clock(), state)
            return state

    def mcu_state(self):
        ok, line, out = self.tool([os.path.join(HERE, "mcuctl.sh"), "state"], LIMIT["mcu"], own_sudo=True)
        if not ok:
            return {"ok": False, "error": line}
        try:                                            # the line as it was printed: line is cut to fit the page
            got = json.loads([l for l in out.split("\n") if l.strip()][-1])
            boot, connected = got["boot"], bool(got["connected"])
        except (ValueError, KeyError, TypeError, IndexError):
            return {"ok": False, "error": "tools/mcuctl.sh state did not answer with its JSON line: %s" % line[:80]}
        return {"ok": True, "boot": boot, "connected": connected, "state": got.get("state"),
                "line": "boot %s, %s" % (boot, "connected" if connected else "not connected")}

    def bridge_state(self):
        try:
            with open_bus(self.run) as s:
                line = canbridge.ask(s, timeout=2.0)
        except canbridge.NoBus as e:
            return {"ok": False, "line": str(e)}
        if line is None:
            return {"ok": False, "line": "the CAN bridge on %s does not answer" % os.path.join(self.run, "canbus.sock")}
        if "relay=answered" not in line:
            return {"ok": False, "line": line + "  - the unit's relay has not answered: no frame reaches the unit"}
        return {"ok": True, "line": line}

    def car_state(self):
        mode, note = self.car.look()
        text, sent, values = "", [], {}
        if mode != "none":
            ok, text = self.car.ask("show")
            if not ok:
                mode, note, text = "none", text, ""
        for line in text.split("\n"):
            w = line.split()
            frame = canbridge.parse_frame(w[0]) if w else None
            if frame is None:
                continue
            sent.append({"id": "%03x" % frame[0], "frame": w[0], "values": " ".join(w[1:])})
            for a in w[1:]:
                name, _, v = a.partition("=")
                if v.isdigit():
                    values[name] = int(v)
        rows = [{"name": s.name, "id": "%03x" % s.can_id, "where": s.where(), "top": s.top, "status": s.status,
                 "what": s.what, "value": values.get(s.name)}
                for s in sorted(self.sigs.values(), key=lambda s: (s.can_id, s.at, -s.mask))]
        return {"mode": mode, "note": note, "signals": rows, "sent": sent, "text": "" if sent else text}

    def log_partition(self):
        """The line logcap.sh printed last and its age in seconds.  It is asked again when it is
        old, in the background: the state does not wait for a call into the unit."""
        now = self.clock()
        with self.lock:
            due = self.logcap_at is None or now - self.logcap_at >= (LOGCAP_EVERY if self.logcap_ok else LOGCAP_RETRY)
            start = due and not self.logcap_busy
            if start:
                self.logcap_busy = True
        if start:
            self.spawn(self.ask_logcap)
        with self.lock:
            return {"line": self.logcap_line, "ok": self.logcap_ok,
                    "age": None if self.logcap_at is None else max(0, int(self.clock() - self.logcap_at))}

    def ask_logcap(self):
        try:
            ok, line, out = self.tool([os.path.join(HERE, "logcap.sh")], LIMIT["logcap"], own_sudo=True)
            if ok:                                      # its first line; after whatever the shell still had to say
                lines = [l.strip() for l in out.split("\n") if l.strip()]
                line = one_line(next((l for l in lines if l.startswith("log partition:")), lines[0] if lines else ""))
        except Exception as e:                          # a thread of its own: nothing else would say it
            ok, line = False, "tools/logcap.sh could not be run (%s)" % e
        with self.lock:
            self.logcap_line, self.logcap_ok = (line if ok else "log partition: not known (%s)" % line), ok
            self.logcap_at, self.logcap_busy = self.clock(), False
            self.changes += 1

    # -- the page -------------------------------------------------------------------------------
    def config(self):
        """What the page is given to start with; the rest it asks for."""
        groups = []
        for event, names in protocol.key_names(self.doc).items():
            keys = [{"name": n, "aliases": self.doc["keys"][n].get("aliases", []), "status": self.doc["keys"][n]["status"],
                     "evidence": self.doc["keys"][n].get("evidence", "")} for n in names if n in self.doc["keys"]]
            groups.append({"event": event, "title": KEY_GROUPS.get(event, "keys of event %s" % event),
                           "long": event == "8370", "keys": keys})
        return {"token": self.token, "paused": self.paused, "run": self.run, "keys": groups,
                "screen": {"width": self.width, "height": self.height}, "ignition": ignition_note(self.doc),
                "refresh_ms": REFRESH_MS, "state_ms": STATE_MS}

    def page(self):
        if self.html is None:
            config = json.dumps(self.config()).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            self.html = PAGE.replace("__NONCE__", self.nonce).replace("__CONFIG__", config).encode("utf-8")
        return self.html

    # -- requests -------------------------------------------------------------------------------
    def respond(self, method, path, headers, body=None):
        """(status, content type, body) for one request.  headers: anything with get(name); body:
        the bytes of a POST, None when there were none or more than MAX_BODY."""
        def plain(status, text):
            return status, "text/plain; charset=utf-8", (one_line(text) + "\n").encode("utf-8")

        def as_json(obj):
            return 200, "application/json", json.dumps(obj).encode("utf-8")

        if (headers.get("Host") or "").strip().lower() not in self.hosts:
            return plain(403, "this panel answers under %s only" % " and ".join(self.hosts))
        path = path.split("?", 1)[0]
        if method == "GET" and path == "/":
            return 200, "text/html; charset=utf-8", self.page()
        # a browser says where a request comes from; one made by a page of another site is not ours
        if (headers.get("Sec-Fetch-Site") or "same-origin").strip().lower() not in ("same-origin", "none"):
            return plain(403, "a request from another site")
        if method == "GET":
            if path == "/screen.png":
                ok, data = self.screenshot()
                return (200, "image/png", data) if ok else plain(503, data)
            if path == "/api/state":
                return as_json(self.state())
            return plain(404, "nothing here: /, /screen.png and /api/state")
        if method != "POST":
            return plain(405, "GET and POST only")
        token = (headers.get("X-Panel-Token") or "").encode("utf-8", "replace")
        if not hmac.compare_digest(token, self.token.encode()):
            return plain(403, "no or a wrong X-Panel-Token (the page carries the one of this run)")
        if path not in self.ACTIONS:
            return plain(404, "no such action: %s" % ", ".join(sorted(self.ACTIONS)))
        if body is None:
            return plain(400, "the body is JSON of at most %d bytes, with its Content-Length" % MAX_BODY)
        try:
            obj = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            return plain(400, "the body is not JSON")
        try:
            return as_json(self.ACTIONS[path](self, obj))
        except Wrong as e:
            return plain(400, str(e))


def ignition_note(doc):
    """What mcu/protocol.json says about the event the two ignition buttons send, in its words
    and with its statuses."""
    event = doc["events"].get("8340")
    if event is None:
        return ("Sends event 8340 with the byte 2f (on) or 00 (off).  mcu/protocol.json has no entry for that "
                "event: what the unit makes of it is not described there.")
    text = ("Sends event 8340 with the byte 2f (on) or 00 (off).  Event 8340 (%s): %s"
            % (event["status"], event["what"]))
    for f in event.get("fields", []):
        if f.get("at") == 0 and f.get("mask") == "20":
            text += "  Byte 0 & 20 (%s): %s." % (f["status"], f["what"].rstrip("."))
    if event.get("notes"):
        text += "  " + event["notes"]
    return text


# ---- the server ----------------------------------------------------------------------------------
class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 30                                # seconds a connection may stay silent

    def version_string(self):
        return "panel"

    def do_GET(self):
        self.answer("GET", None)

    def do_POST(self):
        length, body = self.headers.get("Content-Length") or "", None
        if re.fullmatch(r"[0-9]{1,7}", length):
            if int(length) <= MAX_BODY:
                body = self.rfile.read(int(length))
            else:                               # read and dropped, so that the refusal arrives
                left = int(length)
                while left > 0:
                    got = self.rfile.read(min(left, 65536))
                    if not got:
                        break
                    left -= len(got)
        self.answer("POST", body)

    def answer(self, method, body):
        panel = self.server.panel
        try:
            status, kind, data = panel.respond(method, self.path, self.headers, body)
        except Exception as e:                  # a fault of the panel itself: said on the page and here
            panel.out("!! %s %s failed in the panel: %s"
                      % (method, one_line(self.path, 60), one_line(traceback.format_exc(limit=-1))))
            status, kind = 500, "text/plain; charset=utf-8"
            data = ("the panel itself failed: %s\n" % one_line(repr(e))).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'nonce-%s'; style-src 'nonce-%s'; img-src 'self' blob:; "
                             "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
                             % (panel.nonce, panel.nonce))
            self.end_headers()
            self.wfile.write(data)
        except OSError:                         # the browser did not wait
            pass

    def log_message(self, *args):               # the page asks every second or so: the actions are
        pass                                    # printed by the panel itself, the requests not at all


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_port = False                    # one panel per port: a second one is refused, not mixed in

    def __init__(self, panel, port):
        super().__init__(("127.0.0.1", port), Handler)
        self.panel = panel
        panel.listen_on(self.server_address[1])

    def handle_error(self, request, client_address):
        """What a request ended with outside respond(): a connection that broke off is nothing to
        say, anything else is one line (the library would print a traceback for both)."""
        e = sys.exc_info()[1]
        if not isinstance(e, OSError):
            self.panel.out("!! a request failed in the panel: %s" % one_line(repr(e)))


def main(argv):
    port, paused, args = PORT, False, list(argv)
    while args:
        a = args.pop(0)
        if a == "--port" and args and re.fullmatch(r"[0-9]{1,5}", args[0]) and int(args[0]) <= 65535:
            port = int(args.pop(0))
        elif a == "--no-screen":
            paused = True
        else:
            sys.stderr.write(__doc__.split("\n\n")[1] + "\n(the head of tools/panel.py says more)\n")
            return 1
    run = os.path.realpath(os.environ.get("RUN") or os.path.join(ROOT, "run"))
    try:
        doc = protocol.load()
        car.signals(doc)
    except (OSError, ValueError) as e:
        sys.stderr.write("!! mcu/protocol.json cannot be used: %s\n" % e)
        return 1
    panel = Panel(run, doc, paused)
    try:
        server = Server(panel, port)
    except OSError as e:
        panel.close()
        sys.stderr.write("!! cannot listen on 127.0.0.1:%d: %s\n" % (port, e.strerror or e))
        return 1
    # ended by Ctrl-C, and as well by a plain kill or when started in the background (where the
    # shell leaves SIGINT ignored)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        print("the panel for the unit in %s is on  http://127.0.0.1:%d/  (this machine only; Ctrl-C ends it)"
              % (run, server.server_address[1]), flush=True)
        if not os.path.isdir(run):
            print("!! %s does not exist: no unit was started with that run directory" % run, flush=True)
        why = panel.sudo_refusal()
        if why:
            print("!! %s - until then the page shows this for every action" % why, flush=True)
        mode, note = panel.car.look()                   # the car does not wait for the page to be opened
        print("the car: %s" % (note if mode != "none" else "none yet (%s); looked for again when the page asks" % note),
              flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)            # the car's socket and the pictures are
        signal.signal(signal.SIGTERM, signal.SIG_IGN)           # cleared away whatever else arrives
        server.server_close()
        panel.close()
    return 0


# ---- the page ------------------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Unit panel</title>
<style nonce="__NONCE__">
:root { color-scheme: light dark; --bg: #f5f5f2; --box: #ffffff; --fg: #1c1c1c; --dim: #5a5f66; --line: #c8c8c2;
        --act: #ebebe6; --bad: #a3231c; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #17181a; --box: #1f2124; --fg: #e7e7e3; --dim: #a3a8ae; --line: #40444a; --act: #2d3035; --bad: #ff8f85; }
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body { margin: 0; padding: 12px; background: var(--bg); color: var(--fg); font: 15px/1.45 system-ui, sans-serif; }
h1 { font-size: 18px; margin: 0; }
h2 { font-size: 15px; margin: 0 0 8px; }
h3 { font-size: 14px; margin: 14px 0 4px; }
p { margin: 6px 0; overflow-wrap: anywhere; }
header { display: flex; flex-wrap: wrap; gap: 2px 16px; align-items: baseline; margin-bottom: 10px; }
section { background: var(--box); border: 1px solid var(--line); border-radius: 6px; padding: 10px 12px; min-width: 0; }
.cols { display: grid; gap: 12px; margin-top: 12px; grid-template-columns: repeat(auto-fit, minmax(min(100%, 330px), 1fr)); }
.wide { grid-column: 1 / -1; }
.dim { color: var(--dim); }
.small { font-size: 13px; }
.bad { color: var(--bad); }
.row { display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center; }
.screen { position: relative; width: 100%; margin: 0 auto; background: #000; border: 1px solid var(--line);
          cursor: crosshair; touch-action: none; user-select: none; -webkit-user-select: none; overflow: hidden; }
.screen img { position: absolute; left: 0; top: 0; width: 100%; height: 100%; pointer-events: none; }
.screen p { position: absolute; left: 8px; bottom: 6px; right: 8px; margin: 0; padding: 2px 6px; font-size: 13px;
            color: #fff; background: rgba(0, 0, 0, 0.65); width: fit-content; }
.screen p:empty { display: none; }
button, input[type=number] { font: inherit; color: var(--fg); border: 1px solid var(--line); border-radius: 4px; }
button { background: var(--act); padding: 5px 11px; min-height: 32px; cursor: pointer; }
button:disabled { opacity: 0.45; cursor: default; }
button.unsure { border-style: dashed; border-color: var(--dim); }
input[type=number] { background: var(--box); padding: 4px 6px; width: 6.5em; min-height: 32px; }
.group { margin-bottom: 8px; }
.group > span { display: block; margin-bottom: 4px; }
.sig { display: flex; flex-wrap: wrap; gap: 4px 14px; justify-content: space-between; align-items: center;
       padding: 7px 0; border-top: 1px solid var(--line); }
.sig > div:first-child { flex: 1 1 260px; min-width: 0; }
.sent { padding: 5px 0; border-top: 1px solid var(--line); }
code { font: 13px/1.4 ui-monospace, monospace; overflow-wrap: anywhere; }
ol { list-style: none; margin: 6px 0 0; padding: 0; max-height: 15em; overflow-y: auto; font-size: 13px; }
li { padding: 1px 0; overflow-wrap: anywhere; }
</style>
</head>
<body>
<header>
  <h1>Unit panel</h1>
  <span id="unit" class="dim small"></span>
  <span id="logpart" class="dim small"></span>
</header>
<p id="gone" class="bad" hidden></p>
<section>
  <h2>Screen</h2>
  <div id="screen" class="screen"><img id="pic" alt="the unit's screen" draggable="false" hidden><p id="shotnote"></p></div>
  <p class="row">
    <label><input type="checkbox" id="pause"> pause the picture</label>
    <button type="button" id="once">take one now</button>
    <span class="dim small">A click is a tap; press, move and release is a swipe.</span>
  </p>
</section>
<div class="cols">
  <section>
    <h2>Hardware keys</h2>
    <div id="keys"></div>
    <p><label><input type="checkbox" id="long"> long press (faceplate keys only)</label></p>
    <p class="dim small">A dashed outline: the key is not established in mcu/protocol.json.  The tooltip of
      a key says its status there and what is known.</p>
  </section>
  <section>
    <h2>Microcontroller</h2>
    <p id="mcu">not asked yet</p>
    <p id="stored" class="dim small"></p>
    <p class="row">
      <button type="button" id="ignon">report ignition on</button>
      <button type="button" id="ignoff">report ignition off</button>
      <button type="button" id="reset">reset the unit</button>
    </p>
    <p id="ignition" class="dim small"></p>
  </section>
  <section class="wide">
    <h2>Car (CAN)</h2>
    <p id="carmode">not asked yet</p>
    <p id="bridge" class="dim small"></p>
    <div id="signals"></div>
    <h3>Sent now</h3>
    <div id="sent"></div>
  </section>
  <section class="wide">
    <h2>Log</h2>
    <p id="last" class="dim">nothing done yet from this page</p>
    <ol id="log"></ol>
  </section>
</div>
<script nonce="__NONCE__">
"use strict";
const C = __CONFIG__;
const $ = id => document.getElementById(id);

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}
function button(text, act, title) {
  const b = el("button", text);
  b.type = "button";
  if (title) b.title = title;
  b.addEventListener("click", act);
  return b;
}
function last(text, ok) {
  $("last").textContent = text;
  $("last").className = ok ? "" : "bad";
}

// ---- requests: an action, then the state and the picture again
async function post(path, body, label) {
  let ok = false, text;
  try {
    const r = await fetch(path, {method: "POST", cache: "no-store", body: JSON.stringify(body),
                                 headers: {"Content-Type": "application/json", "X-Panel-Token": C.token}});
    if (r.ok) {
      const j = await r.json();
      ok = j.ok === true;
      text = j.result;
    } else {
      text = "refused (" + r.status + "): " + (await r.text()).trim();
    }
  } catch (e) {
    text = "the panel does not answer (" + e.message + ")";
  }
  last(label + ": " + text, ok);
  loadState();
  if (!$("pause").checked) plan(400);
  return ok;
}

// ---- the screen
const scr = $("screen"), pic = $("pic");
let shotBusy = false, shotTimer = null, shotUrl = null;

async function shot() {
  if (shotBusy) return;
  shotBusy = true;
  try {
    const r = await fetch("/screen.png", {cache: "no-store"});
    if (r.ok) {
      const url = URL.createObjectURL(await r.blob());
      pic.src = url;
      pic.hidden = false;
      if (shotUrl) URL.revokeObjectURL(shotUrl);
      shotUrl = url;
      $("shotnote").textContent = "";
    } else {
      $("shotnote").textContent = "no picture: " + (await r.text()).trim();
    }
  } catch (e) {
    $("shotnote").textContent = "no picture: the panel does not answer";
  }
  shotBusy = false;
  plan(C.refresh_ms);
}
function plan(ms) {
  clearTimeout(shotTimer);
  if (!$("pause").checked && document.visibilityState === "visible") shotTimer = setTimeout(shot, ms);
}
function unitPoint(ev) {
  const r = scr.getBoundingClientRect();              // with its border; the picture fills what is inside it
  const w = pic.naturalWidth || C.screen.width, h = pic.naturalHeight || C.screen.height;
  const at = (v, size, n) => Math.max(0, Math.min(n - 1, Math.floor(v * n / size)));
  return {x: at(ev.clientX - r.left - scr.clientLeft, r.width - 2 * scr.clientLeft, w),
          y: at(ev.clientY - r.top - scr.clientTop, r.height - 2 * scr.clientTop, h)};
}
let down = null;
scr.addEventListener("pointerdown", ev => {
  if (ev.button !== 0) return;
  down = {cx: ev.clientX, cy: ev.clientY, p: unitPoint(ev)};
  scr.setPointerCapture(ev.pointerId);
  ev.preventDefault();
});
scr.addEventListener("pointerup", ev => {
  if (!down) return;
  const from = down, to = unitPoint(ev);
  down = null;
  if (Math.hypot(ev.clientX - from.cx, ev.clientY - from.cy) > 8) {
    post("/api/swipe", {x1: from.p.x, y1: from.p.y, x2: to.x, y2: to.y},
         "swipe " + from.p.x + " " + from.p.y + " to " + to.x + " " + to.y);
  } else {
    post("/api/tap", {x: from.p.x, y: from.p.y}, "tap " + from.p.x + " " + from.p.y);
  }
});
scr.addEventListener("pointercancel", () => { down = null; });
$("pause").addEventListener("change", () => { if ($("pause").checked) clearTimeout(shotTimer); else shot(); });
$("once").addEventListener("click", shot);

// ---- hardware keys
function buildKeys() {
  for (const g of C.keys) {
    const box = el("div", undefined, "group");
    box.append(el("span", g.title + " (event " + g.event + ")", "dim small"));
    const row = el("div", undefined, "row");
    for (const k of g.keys) {
      const tip = k.status + (k.evidence ? ": " + k.evidence : "")
                  + (k.aliases.length ? " (also: " + k.aliases.join(", ") + ")" : "");
      const b = button(k.name, () => {
        const long = g.long && $("long").checked;
        post("/api/key", {name: k.name, long: long}, "key " + k.name + (long ? ", long press" : ""));
      }, tip);
      if (k.status !== "established") b.classList.add("unsure");
      if (g.long) b.dataset.long = "1";
      row.append(b);
    }
    box.append(row);
    $("keys").append(box);
  }
  if (!C.keys.length) $("keys").append(el("p", "mcu/protocol.json names no key.", "dim"));
}
$("long").addEventListener("change", () => {
  for (const b of document.querySelectorAll("#keys button")) b.disabled = $("long").checked && !b.dataset.long;
});

// ---- microcontroller
$("ignon").addEventListener("click", () => post("/api/mcu", {action: "ignition_on"}, "ignition on reported"));
$("ignoff").addEventListener("click", () => post("/api/mcu", {action: "ignition_off"}, "ignition off reported"));
$("reset").addEventListener("click", () => {
  if (confirm("Reset the unit now?  It boots again, as when the firmware asks the microcontroller for a reset."))
    post("/api/mcu", {action: "reset"}, "reset of the unit");
});

// ---- the car
let built = null, sentBuilt = null;
const now = {};
function buildSignals(list) {
  const box = $("signals");
  box.replaceChildren();
  for (const k of Object.keys(now)) delete now[k];
  if (!list.length) {
    box.append(el("p", "No signal is named in mcu/protocol.json yet.  tools/canscan.py is the way to find some: "
                        + "the head of that file says how."));
    return;
  }
  for (const g of list) {
    const row = el("div", undefined, "sig"), what = el("div"), act = el("div", undefined, "row");
    what.append(el("b", g.name), el("span", "  message " + g.id + ", " + g.where + ", " + g.status, "dim small"),
                el("div", g.what, "dim small"));
    const input = el("input");
    input.type = "number";
    input.min = "0";
    input.max = String(g.top);
    input.step = "1";
    input.placeholder = "0-" + g.top;
    input.setAttribute("aria-label", g.name + ", 0 to " + g.top);
    const set = () => {
      if (input.value.trim() === "") { last("set " + g.name + ": no value given", false); return; }
      post("/api/car", {set: {[g.name]: Number(input.value)}}, "set " + g.name + "=" + input.value);
    };
    input.addEventListener("keydown", ev => { if (ev.key === "Enter") set(); });
    now[g.name] = el("span", "", "dim small");
    act.append(input, button("set", set), now[g.name]);
    row.append(what, act);
    box.append(row);
  }
}
function renderCar(car, bridge) {
  $("carmode").textContent = car.mode === "none" ? "No car: " + car.note : "The car is " + car.note + ".";
  $("carmode").className = car.mode === "none" ? "bad" : "";
  $("bridge").textContent = "CAN bridge: " + bridge.line;
  const names = JSON.stringify(car.signals.map(g => [g.name, g.id, g.where, g.top, g.status, g.what]));
  if (names !== built) { buildSignals(car.signals); built = names; }
  for (const g of car.signals) now[g.name].textContent = g.value === null ? "not sent" : "sent: " + g.value;
  const sent = JSON.stringify([car.sent, car.text, car.mode]);
  if (sent === sentBuilt) return;                     // as it stands: its buttons stay under the pointer
  sentBuilt = sent;
  const box = $("sent");
  box.replaceChildren();
  if (!car.sent.length) {
    box.append(el("p", car.text || (car.mode === "none" ? "(no car to ask)" : "(nothing)"), "dim"));
    return;
  }
  for (const m of car.sent) {
    const row = el("div", undefined, "row sent");
    row.append(el("code", m.frame), el("span", m.values, "dim small"),
               button("stop sending this message", () => post("/api/car", {hold: m.id + "#"}, "stop sending " + m.id)));
    box.append(row);
  }
}

// ---- the state
function age(seconds) {
  if (seconds === null) return "";
  return seconds < 90 ? " (asked just now)" : " (asked " + Math.round(seconds / 60) + " min ago)";
}
function render(s) {
  $("unit").textContent = "unit: " + s.run;
  const lp = s.log_partition;
  $("logpart").textContent = lp.line ? lp.line + age(lp.age) : "log partition: being asked";
  $("mcu").textContent = s.mcu.ok ? "Emulator: " + s.mcu.line : s.mcu.error;
  $("mcu").className = s.mcu.ok ? "" : "bad";
  $("stored").textContent = s.mcu.ok && s.mcu.state ? "stored: " + JSON.stringify(s.mcu.state) : "";
  renderCar(s.car, s.bridge);
  const log = $("log");
  log.replaceChildren();
  for (const a of s.actions) log.append(el("li", a.time + "  " + a.text, a.ok ? "" : "bad"));
}
let stateBusy = false, stateAgain = false;
async function loadState() {
  if (stateBusy) { stateAgain = true; return; }       // asked for while one is on its way: once more after it
  stateBusy = true;
  do {
    stateAgain = false;
    try {
      const r = await fetch("/api/state", {cache: "no-store"});
      if (!r.ok) throw new Error((await r.text()).trim());
      render(await r.json());
      $("gone").hidden = true;
    } catch (e) {
      $("gone").textContent = "The panel does not answer (" + e.message + "): is tools/panel.py still running?";
      $("gone").hidden = false;
    }
  } while (stateAgain);
  stateBusy = false;
}

scr.style.aspectRatio = C.screen.width + " / " + C.screen.height;
scr.style.maxWidth = C.screen.width + "px";
$("pause").checked = C.paused;
$("ignition").textContent = C.ignition;
buildKeys();
loadState();
if (!C.paused) shot();
setInterval(() => { if (document.visibilityState === "visible") loadState(); }, C.state_ms);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  loadState();
  if (!$("pause").checked) shot();
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
