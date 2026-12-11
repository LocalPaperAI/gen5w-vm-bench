"""Tests for tools/panel.py, the local page that drives a unit: what it accepts, the argument vector
of every action, the picture of the screen, the state, the car (its own and one that runs
already) and the server.

The function that runs a tool is replaced by a stand-in that notes each argument vector and answers
by the tool's name; the knowledge base is a made-up one.  The CAN bridge is stood in for by a
listener on <dir>/canbus.sock that answers the status question and keeps the frames it is sent.
The server tests listen on a free port of 127.0.0.1; the test of the whole program runs it with a
directory first in PATH that holds a stand-in named sudo (it notes the call and refuses), and ends
it by its process id.  No unit, no sudo, no firmware, no network beyond that port.
"""
import contextlib
import http.client
import importlib.util
import io
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "tools")
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("panel", os.path.join(TOOLS, "panel.py"))
panel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(panel)
car = panel.car

STUB_SUDO = """#!/bin/bash
echo "sudo $*" >> "$STUB_LOG"; echo "sudo: a password is required" >&2; exit 1
"""


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


# a picture of one black pixel
PNG = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
       + chunk(b"IDAT", zlib.compress(b"\0\0\0\0")) + chunk(b"IEND", b""))


def field(name, at, mask=None, size=1, status="established"):
    f = {"at": at, "size": size, "name": name, "what": "a made-up signal", "status": status}
    if mask:
        f["mask"] = mask
    return f


DOC = {"requests": {},
       "events": {"8340": {"status": "established", "what": "A made-up power event.", "evidence": "x",
                           "notes": "The other bits are not known.",
                           "fields": [{"at": 0, "mask": "20", "what": "the ignition bit", "status": "inferred"}]}},
       "keys": {"home": {"event": "8370", "code": "19", "status": "established", "evidence": "opens the home menu"},
                "custom": {"event": "8370", "code": "17", "status": "inferred", "aliases": ["star"]},
                "back": {"event": "8371", "code": "11", "status": "inferred"}},
       "can": {"55b": {"direction": "to the unit", "status": "inferred", "what": "x", "evidence": "x",
                       "fields": [field("ready", 0, "40"), field("inlet", 2, "0ff0", size=2, status="inferred")]},
               "25d": {"direction": "to the unit", "status": "established", "what": "x", "evidence": "x",
                       "fields": [field("whole", 1)]}}}
SUDO_CHECK = ["sudo", "-n", "true"]


def short_tmpdir():
    """A temporary directory whose socket paths fit sockaddr_un (107 bytes)."""
    d = tempfile.mkdtemp(prefix="panel-")
    if len(os.path.join(d, "canbus.sock")) > 90:
        os.rmdir(d)
        d = tempfile.mkdtemp(prefix="panel-", dir="/tmp")
    return d


def wait_for(what, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        if what():
            return True
        time.sleep(0.01)
    return bool(what())


class Tools:
    """Stands in for the function that runs a tool."""

    def __init__(self):
        self.calls, self.runs, self.limits = [], [], []
        self.sudo = (0, "")
        self.answers = {"touch.py": (0, "ok\n"), "hwkey.sh": (0, "ok\n"), "mcuctl.sh": (0, "ok\n"),
                        "logcap.sh": (0, "log partition: 100 of 500 KiB used, 400 free\ntrace files: 3, 90 KiB\n")}
        self.state = (0, '{"state": {"user_mode": 1}, "boot": 3, "connected": true, "state_file": "/x"}\n')
        self.shot, self.png = (0, "screen.png 1920x720 non-black=50%\n"), PNG
        self.in_shot, self.found = None, []         # in_shot: called while "shot.py runs"

    def __call__(self, argv, env, timeout):
        self.calls.append(list(argv))
        self.runs.append(env.get("RUN"))
        self.limits.append(timeout)
        if argv == SUDO_CHECK:
            return self.sudo
        name = os.path.basename([a for a in argv if a.startswith(TOOLS + os.sep)][0])
        if name == "shot.py":
            self.found.append(os.stat(argv[-1]).st_size)            # the file is there, empty, and the caller's
            if self.in_shot:
                self.in_shot()
            if self.png is not None:
                with open(argv[-1], "wb") as f:
                    f.write(self.png)
            return self.shot
        if name == "mcuctl.sh" and argv[-1] == "state":
            return self.state
        return self.answers[name]

    def of(self, name):
        return [c for c in self.calls if os.path.join(TOOLS, name) in c]

    def acted(self):
        """The calls that do something: not the sudo check, not the questions of the state."""
        asked = (SUDO_CHECK, [os.path.join(TOOLS, "mcuctl.sh"), "state"], [os.path.join(TOOLS, "logcap.sh")])
        return [c for c in self.calls if c not in asked]


class Bridge:
    """Stands in for "tools/canbridge.py serve": a listener on <dir>/canbus.sock that answers "?"
    and keeps the frames."""

    def __init__(self, directory, relay="answered"):
        self.path, self.relay, self.frames, self.stop = os.path.join(directory, "canbus.sock"), relay, [], False
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(8)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        bufs = {}
        while not self.stop:
            for s in select.select([self.listener] + list(bufs), [], [], 0.02)[0]:
                if s is self.listener:
                    bufs[s.accept()[0]] = b""
                    continue
                try:
                    d = s.recv(65536)
                except OSError:
                    d = b""
                if not d:
                    s.close()
                    del bufs[s]
                    continue
                *lines, bufs[s] = (bufs[s] + d).split(b"\n")
                for line in lines:
                    if line == b"?":
                        s.sendall(("ok unit=connected relay=%s clients=%d to_unit=%d from_unit=0\n"
                                   % (self.relay, len(bufs), len(self.frames))).encode())
                    else:
                        self.frames.append(line.decode())
        for s in bufs:
            s.close()
        self.listener.close()

    def close(self):
        self.stop = True
        self.thread.join(3)
        with contextlib.suppress(OSError):
            os.unlink(self.path)


class OtherCar:
    """A car as "tools/car.py run" has it: car.py's serve() on <dir>/car.sock, in a thread."""

    def __init__(self, directory):
        self.dir, self.sent, self.stop = directory, [], False
        self.car = car.Car(car.signals(DOC), self.sent.append, period=0.05, log=lambda m: None)
        tick = self.car.tick

        def guarded():
            if self.stop:
                raise KeyboardInterrupt
            return tick()
        self.car.tick = guarded
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        wait_for(lambda: self.answers())

    def serve(self):
        with contextlib.suppress(KeyboardInterrupt):
            car.serve(self.dir, self.car)

    def answers(self):
        try:
            car.ask_car(self.dir, "show")
            return True
        except car.Refused:
            return False

    def close(self):
        self.stop = True
        self.thread.join(3)


class Busy:
    """Stands in for a car that is busy or stopped: takes connections on <dir>/car.sock and answers
    nothing (the line it is sent stays unread, so whoever asked is told at once, not after a wait)."""

    def __init__(self, directory):
        self.path, self.stop = os.path.join(directory, "car.sock"), False
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(8)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while not self.stop:
            if select.select([self.listener], [], [], 0.02)[0]:
                self.listener.accept()[0].close()
        self.listener.close()

    def close(self):
        self.stop = True
        self.thread.join(3)
        with contextlib.suppress(OSError):
            os.unlink(self.path)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.dir)
        self.tools, self.said, self.now = Tools(), [], [1000.0]
        self.panel = panel.Panel(self.dir, DOC, runner=self.tools, clock=lambda: self.now[0], out=self.said.append,
                                 spawn=lambda f: f())
        self.addCleanup(self.panel.close)
        self.panel.listen_on(8765)
        self.panel.car.look_every = 0.0
        self.panel.car.check_every = 0.05
        self.panel.car.period = 0.05

    def bridge(self, relay="answered"):
        b = Bridge(self.dir, relay)
        self.addCleanup(b.close)
        return b

    def request(self, method, path, body=None, token=True, host="127.0.0.1:8765", **more):
        headers = {"Host": host}
        if token is True:
            headers["X-Panel-Token"] = self.panel.token
        elif token:
            headers["X-Panel-Token"] = token
        headers.update(more)
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        status, kind, data = self.panel.respond(method, path, headers, body)
        if kind == "application/json":
            return status, json.loads(data)
        return status, data.decode() if kind.startswith("text/") else data

    def post(self, path, body):
        return self.request("POST", path, body)

    def state(self):
        self.now[0] += panel.STATE_FOR                  # past the moment a state is kept for
        status, state = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        return state

    def refused(self, path, bodies):
        """Each of the bodies is answered with 400 and one line, and nothing is run for it."""
        for body in bodies:
            status, reason = self.post(path, body)
            self.assertEqual(status, 400, body)
            self.assertTrue(reason.strip() and reason.endswith("\n") and reason.count("\n") == 1, (body, reason))
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(list(self.panel.actions), [])


class Requests(Base):
    def test_the_host_header_must_name_this_panel(self):
        for host in ("evil.example", "evil.example:8765", "127.0.0.1", "127.0.0.1:8766", "localhost", "", "[::1]:8765"):
            for method, path in (("GET", "/"), ("GET", "/api/state"), ("GET", "/screen.png"), ("POST", "/api/tap")):
                status, reason = self.request(method, path, {"x": 1, "y": 1} if method == "POST" else None, host=host)
                self.assertEqual(status, 403, (host, path))
                self.assertIn("127.0.0.1:8765", reason)
        status, _, _ = self.panel.respond("GET", "/", {})                           # no Host at all
        self.assertEqual(status, 403)
        self.assertEqual(self.tools.calls, [])
        for host in ("127.0.0.1:8765", "localhost:8765", "LocalHost:8765"):
            self.assertEqual(self.request("GET", "/", host=host)[0], 200)
            self.assertEqual(self.request("POST", "/api/tap", {"x": 1, "y": 1}, host=host)[0], 200)

    def test_a_post_needs_the_token(self):
        for token in (False, "", "x", self.panel.token[:-1], self.panel.token + "x", "\u00e4\u00f6"):
            for path in ("/api/tap", "/api/swipe", "/api/key", "/api/mcu", "/api/car", "/api/nosuch"):
                status, reason = self.request("POST", path, {"x": 1, "y": 1}, token=token)
                self.assertEqual(status, 403, (token, path))
                self.assertIn("X-Panel-Token", reason)
        self.assertEqual(self.tools.calls, [])
        other = panel.Panel(self.dir, DOC, runner=self.tools, out=self.said.append)
        self.addCleanup(other.close)
        self.assertNotEqual(other.token, self.panel.token)                          # made anew at every start
        self.assertGreaterEqual(len(self.panel.token), 24)

    def test_a_request_from_another_site_is_refused(self):
        for site in ("cross-site", "same-site"):
            for method, path in (("GET", "/api/state"), ("GET", "/screen.png"), ("POST", "/api/tap")):
                body = {"x": 1, "y": 1} if method == "POST" else None
                status, reason = self.request(method, path, body, **{"Sec-Fetch-Site": site})
                self.assertEqual((status, reason), (403, "a request from another site\n"), (site, path))
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(self.request("GET", "/", **{"Sec-Fetch-Site": "cross-site"})[0], 200)      # a link to the page
        for site in ("same-origin", "none"):
            self.assertEqual(self.request("GET", "/api/state", **{"Sec-Fetch-Site": site})[0], 200)
            self.assertEqual(self.request("POST", "/api/tap", {"x": 1, "y": 1}, **{"Sec-Fetch-Site": site})[0], 200)

    def test_unknown_paths_and_methods(self):
        self.assertEqual(self.request("GET", "/nosuch")[0], 404)
        self.assertEqual(self.request("GET", "/api/tap")[0], 404)
        self.assertEqual(self.request("POST", "/api/nosuch", {})[0], 404)
        self.assertEqual(self.request("POST", "/", {})[0], 404)
        self.assertEqual(self.request("PUT", "/api/tap", {"x": 1, "y": 1})[0], 405)
        self.assertEqual(self.request("GET", "/api/state?now=1")[0], 200)
        self.assertEqual(self.tools.acted(), [])

    def test_a_body_that_is_not_a_json_object(self):
        self.refused("/api/tap", [b"", b"x=1&y=2", b"{", b"\xff\xfe", b"[" * 3000, b"[1, 2]", b'"tap"', b"null", b"7"])
        status, reason = self.request("POST", "/api/tap")                           # none, or one that was too long
        self.assertEqual(status, 400)
        self.assertIn("%d bytes" % panel.MAX_BODY, reason)

    def test_the_page_is_one_document_without_anything_from_outside(self):
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertIsNone(re.search(r"""(?:src|href)\s*=\s*["']|url\(|@import|https?:|<link|<iframe""", page))
        self.assertEqual(len(re.findall(r"<script", page)), 1)
        self.assertNotIn("__CONFIG__", page)
        self.assertNotIn("__NONCE__", page)
        config = json.loads(re.search(r"^const C = (\{.*\});$", page, re.M).group(1))
        self.assertEqual(config["token"], self.panel.token)
        self.assertEqual(config["screen"], {"width": self.panel.width, "height": self.panel.height})
        self.assertEqual((config["paused"], config["run"]), (False, self.dir))
        self.assertEqual([(g["event"], g["title"], g["long"], [k["name"] for k in g["keys"]]) for g in config["keys"]],
                         [("8370", "faceplate", True, ["home", "custom"]), ("8371", "console controller", False, ["back"])])
        custom = config["keys"][0]["keys"][1]
        self.assertEqual((custom["status"], custom["aliases"]), ("inferred", ["star"]))
        self.assertEqual(self.tools.calls, [])                                      # the page itself costs no call

    def test_no_screen_starts_paused_and_text_cannot_leave_its_script(self):
        doc = json.loads(json.dumps(DOC))
        doc["keys"]["home"]["evidence"] = "</script><script>alert(1)</script> & more"
        p = panel.Panel(self.dir, doc, paused=True, runner=self.tools, out=self.said.append)
        self.addCleanup(p.close)
        p.listen_on(8765)
        page = p.respond("GET", "/", {"Host": "localhost:8765"})[2].decode()
        self.assertEqual(len(re.findall(r"</script>", page)), 1)
        config = json.loads(re.search(r"^const C = (\{.*\});$", page, re.M).group(1))
        self.assertTrue(config["paused"])
        self.assertEqual(config["keys"][0]["keys"][0]["evidence"], "</script><script>alert(1)</script> & more")

    def test_the_ignition_note_is_no_stronger_than_the_knowledge_base(self):
        note = panel.ignition_note(DOC)
        for part in ("2f", "00", "Event 8340 (established): A made-up power event.",
                     "Byte 0 & 20 (inferred): the ignition bit.", "The other bits are not known."):
            self.assertIn(part, note)
        self.assertIn("no entry", panel.ignition_note({"events": {}}))
        self.assertIn("(established)", panel.ignition_note(panel.protocol.load()))     # as shipped


class Actions(Base):
    def root(self, *args):
        return ["sudo", "-n", "RUN=%s" % self.dir, "python3"] + list(args)

    def test_tap(self):
        w, h = self.panel.width, self.panel.height
        self.assertEqual(self.post("/api/tap", {"x": 10, "y": 20}), (200, {"ok": True, "result": "ok"}))
        self.post("/api/tap", {"x": 0, "y": 0})
        self.post("/api/tap", {"x": w - 1, "y": h - 1})
        touch = os.path.join(TOOLS, "touch.py")
        self.assertEqual(self.tools.calls, [self.root(touch, "tap", "10", "20"), self.root(touch, "tap", "0", "0"),
                                            self.root(touch, "tap", str(w - 1), str(h - 1))])
        self.assertEqual(set(self.tools.runs), {self.dir})                          # RUN in the environment as well
        self.assertTrue(all(0 < t <= 30 for t in self.tools.limits))
        self.assertEqual(self.panel.actions[0]["text"], "tap %d %d: ok" % (w - 1, h - 1))

    def test_tap_refused(self):
        w, h = self.panel.width, self.panel.height
        self.refused("/api/tap", [{}, {"x": 1}, {"y": 1}, {"x": 1, "y": 2, "z": 3}, {"x": -1, "y": 0}, {"x": w, "y": 0},
                                  {"x": 0, "y": h}, {"x": 1.5, "y": 0}, {"x": 1.0, "y": 0}, {"x": "1", "y": 0},
                                  {"x": True, "y": 0}, {"x": None, "y": 0}, {"x": [1], "y": 0}, {"x": 10 ** 30, "y": 0},
                                  {"x": 1, "y": "0; reboot"}])

    def test_swipe(self):
        w, h = self.panel.width, self.panel.height
        self.assertEqual(self.post("/api/swipe", {"x1": 100, "y1": 200, "x2": w - 1, "y2": 0}),
                         (200, {"ok": True, "result": "ok"}))
        self.assertEqual(self.tools.calls, [self.root(os.path.join(TOOLS, "touch.py"), "swipe", "100", "200", str(w - 1), "0")])
        self.assertEqual(self.panel.actions[0]["text"], "swipe 100 200 to %d 0: ok" % (w - 1))

    def test_swipe_refused(self):
        w, h = self.panel.width, self.panel.height
        good = {"x1": 1, "y1": 2, "x2": 3, "y2": 4}
        bad = [{k: v for k, v in good.items() if k != out} for out in good]
        bad += [dict(good, **{k: v}) for k in good for v in (-1, 1.5, "1", None, False)]
        bad += [dict(good, x1=w), dict(good, x2=w), dict(good, y1=h), dict(good, y2=h), dict(good, duration=5), {"x": 1, "y": 2}]
        self.refused("/api/swipe", bad)

    def test_key(self):
        hwkey = os.path.join(TOOLS, "hwkey.sh")
        self.assertEqual(self.post("/api/key", {"name": "home"}), (200, {"ok": True, "result": "ok"}))
        self.post("/api/key", {"name": "home", "long": True})
        self.post("/api/key", {"name": "star", "long": False})                     # an alias
        self.post("/api/key", {"name": "back"})
        # hwkey.sh calls sudo itself: asked first whether that would prompt, once for all four
        self.assertEqual(self.tools.calls, [SUDO_CHECK, [hwkey, "home"], [hwkey, "home", "long"], [hwkey, "star"],
                                            [hwkey, "back"]])
        self.assertEqual(set(self.tools.runs), {self.dir})
        self.assertEqual(self.panel.actions[2]["text"], "key home, long press: ok")

    def test_key_refused(self):
        self.refused("/api/key", [{}, {"name": "nosuch"}, {"name": "raw"}, {"name": "HOME"}, {"name": 5}, {"name": ["home"]},
                                  {"name": "home long"}, {"name": "home", "long": "yes"}, {"name": "home", "long": 1},
                                  {"name": "home", "long": None}, {"name": "home", "times": 2},
                                  {"name": "back", "long": True}, {"long": True}])       # no long press off the faceplate

    def test_mcu(self):
        mcuctl = os.path.join(TOOLS, "mcuctl.sh")
        self.tools.answers["mcuctl.sh"] = (0, "ok\n")
        self.assertEqual(self.post("/api/mcu", {"action": "ignition_on"}), (200, {"ok": True, "result": "ok"}))
        self.post("/api/mcu", {"action": "ignition_off"})
        self.tools.answers["mcuctl.sh"] = (0, "reset done\n")
        self.assertEqual(self.post("/api/mcu", {"action": "reset"}), (200, {"ok": True, "result": "reset done"}))
        self.assertEqual(self.tools.calls, [SUDO_CHECK, [mcuctl, "send", "8340", "2f"],
                                            [mcuctl, "send", "8340", "00"], [mcuctl, "reset"]])
        self.assertEqual(set(self.tools.runs), {self.dir})
        self.assertEqual([a["text"] for a in self.panel.actions],
                         ["reset of the unit: reset done", "ignition off reported to the home application (event 8340: 00): ok",
                          "ignition on reported to the home application (event 8340: 2f): ok"])

    def test_mcu_refused(self):
        self.refused("/api/mcu", [{}, {"action": "explode"}, {"action": "send 01aa"}, {"action": 1}, {"action": ["reset"]},
                                  {"action": "reset", "now": True}, {"action": "Reset"}, {"op": "8340"}])

    def test_car_refused(self):
        self.refused("/api/car", [{}, {"set": {}}, {"set": {"nosuch": 1}}, {"set": {"ready": 2}}, {"set": {"ready": -1}},
                                  {"set": {"ready": "1"}}, {"set": {"ready": True}}, {"set": {"ready": 1.0}},
                                  {"set": {"ready": 1, "inlet": 256}}, {"set": [["ready", 1]]}, {"set": "ready=1"},
                                  {"hold": "55b"}, {"hold": "55b#0"}, {"hold": "xyz#00"}, {"hold": 5}, {"hold": None},
                                  {"hold": "55b#" + "00" * 9}, {"hold": "55b#00 show"}, {"hold": "123456789#00"},
                                  {"set": {"ready": 1}, "hold": "55b#"}, {"sett": {"ready": 1}}, {"show": True}])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "car.sock")))

    def test_car_without_a_car_says_why(self):
        for body in ({"set": {"ready": 1}}, {"hold": "55b#01"}, {"hold": "55b#"}):
            status, answer = self.post("/api/car", body)
            self.assertEqual((status, answer["ok"]), (200, False))
            self.assertIn("no car: no CAN bus", answer["result"])
        self.assertEqual(self.tools.calls, [])
        self.assertTrue(self.said[-1].startswith("!! car: stop sending 55b: no car"))

    def test_a_tool_that_fails_shows_with_its_last_line(self):
        self.tools.answers["touch.py"] = (1, "Traceback (most recent call last):\n  File x\nConnectionRefusedError: refused\n\n")
        self.assertEqual(self.post("/api/tap", {"x": 1, "y": 2}),
                         (200, {"ok": False, "result": "ConnectionRefusedError: refused"}))
        self.tools.answers["hwkey.sh"] = (3, "")
        self.assertEqual(self.post("/api/key", {"name": "home"}), (200, {"ok": False, "result": "hwkey.sh ended with status 3"}))
        self.tools.answers["touch.py"] = (124, "touch.py took longer than 15 s and was ended")
        self.assertEqual(self.post("/api/tap", {"x": 1, "y": 2})[1]["result"], "touch.py took longer than 15 s and was ended")
        self.assertEqual([(a["ok"], a["text"]) for a in self.panel.actions][-1], (False, "tap 1 2: ConnectionRefusedError: refused"))
        self.assertTrue(all(line.startswith("!! ") for line in self.said), self.said)
        state = self.state()
        self.assertEqual([a["ok"] for a in state["actions"]], [False, False, False])
        self.assertRegex(state["actions"][0]["time"], r"^\d\d:\d\d:\d\d$")

    def test_no_sudo_credential_is_said_instead_of_asked_for(self):
        self.tools.sudo = (1, "sudo: a password is required\n")
        for path, body in (("/api/key", {"name": "home"}), ("/api/mcu", {"action": "reset"})):
            status, answer = self.post(path, body)
            self.assertEqual((status, answer["ok"]), (200, False))
            self.assertIn("sudo needs a password (sudo: a password is required)", answer["result"])
        self.assertEqual(self.tools.calls, [SUDO_CHECK, SUDO_CHECK])                # the tools themselves were not run
        mcu = self.state()["mcu"]
        self.assertFalse(mcu["ok"])
        self.assertIn("sudo needs a password", mcu["error"])
        # the two that are run through "sudo -n" need no question first: sudo's own refusal shows
        self.tools.answers["touch.py"] = (1, "sudo: a password is required\n")
        self.assertEqual(self.post("/api/tap", {"x": 1, "y": 2})[1], {"ok": False, "result": "sudo: a password is required"})

    def test_the_sudo_question_is_asked_again_after_a_minute(self):
        self.post("/api/key", {"name": "home"})
        self.now[0] += panel.SUDO_FOR - 1
        self.post("/api/key", {"name": "home"})
        self.assertEqual(self.tools.calls.count(SUDO_CHECK), 1)
        self.now[0] += 2
        self.post("/api/key", {"name": "home"})
        self.assertEqual(self.tools.calls.count(SUDO_CHECK), 2)

    def test_the_log_keeps_the_last_actions_only(self):
        for i in range(panel.LOG_LINES + 5):
            self.post("/api/tap", {"x": i, "y": 0})
        actions = self.state()["actions"]
        self.assertEqual(len(actions), panel.LOG_LINES)
        self.assertEqual(actions[0]["text"], "tap %d 0: ok" % (panel.LOG_LINES + 4))                # the newest first


class Counting(threading.Condition):
    waiting = 0

    def wait(self, timeout=None):
        self.waiting += 1
        return super().wait(timeout)


class Screen(Base):
    def get(self):
        return self.panel.respond("GET", "/screen.png", {"Host": "127.0.0.1:8765"})

    def test_a_picture(self):
        self.assertEqual(self.get(), (200, "image/png", PNG))
        shot = self.tools.calls[0]
        self.assertEqual(self.tools.calls, [["sudo", "-n", "RUN=%s" % self.dir, "python3", os.path.join(TOOLS, "shot.py"), shot[-1]]])
        self.assertEqual(os.path.dirname(shot[-1]), self.panel.tmp)
        self.assertEqual(os.listdir(self.panel.tmp), [])                            # read and cleared away
        self.assertEqual((self.tools.runs, self.tools.found), ([self.dir], [0]))
        self.assertEqual(self.get()[2], PNG)
        self.assertEqual(len(self.tools.calls), 2)                                  # a fresh one each time
        self.assertEqual(list(self.panel.actions), [])                              # pictures are not actions
        self.assertIsNone(self.state()["screen"]["error"])

    def test_no_picture(self):
        self.tools.shot, self.tools.png = (1, "Traceback (most recent call last):\nFileNotFoundError: no qmp.sock\n"), None
        self.assertEqual(self.get(), (503, "text/plain; charset=utf-8", b"FileNotFoundError: no qmp.sock\n"))
        self.assertEqual(self.get()[0], 503)
        self.assertEqual(self.state()["screen"]["error"], "FileNotFoundError: no qmp.sock")
        self.assertEqual(self.said, ["!! screen: FileNotFoundError: no qmp.sock"])                  # said once, not per picture
        self.tools.shot, self.tools.png = (0, "ok\n"), PNG
        self.assertEqual(self.get()[0], 200)
        self.assertEqual(self.said[-1], "screen: pictures arrive again")
        self.assertIsNone(self.state()["screen"]["error"])

    def test_a_tool_that_says_ok_and_leaves_nothing_or_something_else(self):
        self.tools.png = None
        status, _, reason = self.get()
        self.assertEqual(status, 503)
        self.assertIn(b"left no picture", reason)
        self.tools.png = b"P6\n1 1\n255\n\0\0\0"
        status, _, reason = self.get()
        self.assertEqual(status, 503)
        self.assertIn(b"not a PNG", reason)
        self.assertEqual(os.listdir(self.panel.tmp), [])

    def test_one_picture_at_a_time(self):
        self.panel.shots = Counting()
        # "shot.py" runs until the two other requests wait for it
        self.tools.in_shot = lambda: wait_for(lambda: self.panel.shots.waiting == 2)
        got = []
        threads = [threading.Thread(target=lambda: got.append(self.get())) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(got, [(200, "image/png", PNG)] * 3)
        self.assertEqual(len(self.tools.of("shot.py")), 1)
        self.tools.in_shot = None
        self.assertEqual(self.get()[0], 200)                                        # and the next one is its own
        self.assertEqual(len(self.tools.of("shot.py")), 2)

    def test_the_screen_size_is_touch_py_s(self):
        self.assertEqual((self.panel.width, self.panel.height), panel.screen_size())
        made = os.path.join(self.dir, "made")
        os.makedirs(os.path.join(made, "tools"))
        os.makedirs(os.path.join(made, "config"))
        # the script as it is: loaded whole it would look for a unit; only its screen() is used
        shutil.copy(os.path.join(TOOLS, "touch.py"), os.path.join(made, "tools", "touch.py"))
        with open(os.path.join(made, "config", "unit.conf"), "w") as f:
            f.write("SCREEN_W=800\nSCREEN_H=480   # a smaller one\n")
        self.assertEqual(panel.screen_size(os.path.join(made, "tools", "touch.py")), (800, 480))
        with open(os.path.join(made, "tools", "other.py"), "w") as f:
            f.write("def size():\n    return 1, 2\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(panel.screen_size(os.path.join(made, "tools", "other.py")), (1920, 720))
        self.assertTrue(err.getvalue().startswith("!! the screen size could not be taken"))


class State(Base):
    def test_without_a_bridge(self):
        state = self.state()
        self.assertEqual(sorted(state), ["actions", "bridge", "car", "log_partition", "mcu", "run", "screen"])
        self.assertEqual(state["run"], self.dir)
        self.assertEqual(state["screen"], {"width": self.panel.width, "height": self.panel.height, "error": None})
        self.assertEqual(state["mcu"], {"ok": True, "boot": 3, "connected": True, "state": {"user_mode": 1},
                                        "line": "boot 3, connected"})
        self.assertFalse(state["bridge"]["ok"])
        self.assertIn("no CAN bus on %s" % os.path.join(self.dir, "canbus.sock"), state["bridge"]["line"])
        self.assertEqual((state["car"]["mode"], state["car"]["sent"], state["car"]["text"]), ("none", [], ""))
        self.assertIn("no CAN bus", state["car"]["note"])
        self.assertEqual(state["car"]["signals"], [
            {"name": "whole", "id": "25d", "where": "byte 1 & ff", "top": 255, "status": "established",
             "what": "a made-up signal", "value": None},
            {"name": "ready", "id": "55b", "where": "byte 0 & 40", "top": 1, "status": "established",
             "what": "a made-up signal", "value": None},
            {"name": "inlet", "id": "55b", "where": "byte 2-3 & 0ff0", "top": 255, "status": "inferred",
             "what": "a made-up signal", "value": None}])
        self.assertEqual(state["log_partition"], {"line": "log partition: 100 of 500 KiB used, 400 free", "ok": True, "age": 0})
        self.assertEqual(state["actions"], [])
        mcuctl, logcap = os.path.join(TOOLS, "mcuctl.sh"), os.path.join(TOOLS, "logcap.sh")
        self.assertEqual(self.tools.calls, [SUDO_CHECK, [mcuctl, "state"], [logcap]])
        self.assertEqual(set(self.tools.runs), {self.dir})
        self.assertFalse(os.path.exists(os.path.join(self.dir, "car.sock")))
        json.dumps(state)

    def test_no_signal_named_yet(self):
        p = panel.Panel(self.dir, dict(DOC, can={}), runner=self.tools, out=self.said.append, spawn=lambda f: f())
        self.addCleanup(p.close)
        self.assertEqual(p.state()["car"]["signals"], [])
        page = p.page().decode()
        self.assertIn("No signal is named in mcu/protocol.json yet", page)
        self.assertIn("tools/canscan.py", page)

    def test_the_emulator_does_not_answer_or_not_with_its_line(self):
        self.tools.state = (1, "mcuctl: no emulator on /x/mcu-ctl.sock ([Errno 2] No such file or directory)\n")
        self.assertEqual(self.state()["mcu"], {"ok": False, "error": "mcuctl: no emulator on /x/mcu-ctl.sock "
                                               "([Errno 2] No such file or directory)"})
        for answer in ("ok\n", "[1, 2]\n", '{"boot": 3}\n', ""):
            self.tools.state = (0, answer)
            mcu = self.state()["mcu"]
            self.assertFalse(mcu["ok"], answer)
            self.assertIn("did not answer with its JSON line", mcu["error"])
        self.tools.state = (0, '{"state": {}, "boot": 7, "connected": false}\n')
        self.assertEqual(self.state()["mcu"]["line"], "boot 7, not connected")

    def test_a_long_state_line_is_read_whole(self):
        # what the emulator has stored can be long; the page gets it whole, not the line cut to fit
        stored = {"%04x" % (0x0100 + i): "ab" * 64 for i in range(8)}
        self.tools.state = (0, json.dumps({"state": {"user_mode": 1, "stored": stored}, "boot": 12, "connected": True,
                                           "state_file": os.path.join(self.dir, "mcu-state.json")}) + "\n\n")
        self.assertGreater(len(self.tools.state[1]), 1000)
        mcu = self.state()["mcu"]
        self.assertEqual((mcu["ok"], mcu["line"], mcu["state"]), (True, "boot 12, connected", {"user_mode": 1, "stored": stored}))

    def test_a_state_is_kept_for_a_moment_and_not_across_an_action(self):
        self.state()                                                                # (the log partition is known now)
        first = self.panel.state()
        self.assertIs(self.panel.state(), first)                                    # a second page gets the same
        self.assertEqual(len(self.tools.of("mcuctl.sh")), 2)
        self.post("/api/tap", {"x": 1, "y": 2})
        after = self.panel.state()
        self.assertEqual([a["text"] for a in after["actions"]], ["tap 1 2: ok"])
        self.assertEqual(len(self.tools.of("mcuctl.sh")), 3)

    def test_the_log_partition_is_asked_rarely(self):
        for _ in range(5):
            self.now[0] += 60
            state = self.state()
        self.assertEqual(len(self.tools.of("logcap.sh")), 1)
        self.assertGreaterEqual(state["log_partition"]["age"], 240)
        self.now[0] += panel.LOGCAP_EVERY
        self.assertEqual(self.state()["log_partition"]["age"], 0)
        self.assertEqual(len(self.tools.of("logcap.sh")), 2)

    def test_the_log_partition_cannot_be_asked(self):
        self.tools.answers["logcap.sh"] = (125, "vmsh: the observer shell does not answer\n")
        lp = self.state()["log_partition"]
        self.assertEqual((lp["ok"], lp["line"]), (False, "log partition: not known (vmsh: the observer shell does not answer)"))
        self.state()
        self.assertEqual(len(self.tools.of("logcap.sh")), 1)
        self.now[0] += panel.LOGCAP_RETRY                                           # tried again sooner than a good one
        # what a background job of the observer shell printed meanwhile comes first
        self.tools.answers["logcap.sh"] = (0, "[1]+  Done\nlog partition: 1 of 2 KiB used, 1 free\ntrace files: 1, 1 KiB\n")
        self.assertEqual(self.state()["log_partition"]["line"], "log partition: 1 of 2 KiB used, 1 free")

    def test_the_log_partition_does_not_hold_the_state_up(self):
        started = []
        self.panel.spawn = started.append                                           # as the thread it is in the program
        self.assertEqual(self.state()["log_partition"], {"line": "", "ok": False, "age": None})
        self.state()
        self.assertEqual((len(started), self.tools.of("logcap.sh")), (1, []))       # one question, still on its way
        started[0]()
        self.assertEqual(self.state()["log_partition"]["line"], "log partition: 100 of 500 KiB used, 400 free")


class TheCar(Base):
    def frames(self, bridge, frame):
        return wait_for(lambda: frame in bridge.frames)

    def test_a_car_of_its_own_on_the_bridge(self):
        bridge = self.bridge()
        state = self.state()
        self.assertTrue(state["bridge"]["ok"])
        self.assertIn("relay=answered", state["bridge"]["line"])
        self.assertEqual((state["car"]["mode"], state["car"]["note"], state["car"]["sent"]), ("own", panel.OWN, []))
        self.assertIn("nothing is sent", state["car"]["text"])
        self.assertTrue(os.path.exists(os.path.join(self.dir, "car.sock")))
        self.assertEqual(bridge.frames, [])                                         # nothing until something is set

        self.assertEqual(self.post("/api/car", {"set": {"ready": 1, "inlet": 129}}), (200, {"ok": True, "result": "ok"}))
        self.assertTrue(self.frames(bridge, "55b#4000081000000000"), bridge.frames)
        n = len(bridge.frames)
        self.assertTrue(wait_for(lambda: len(bridge.frames) >= n + 3))              # and it keeps being sent
        car_state = self.state()["car"]
        self.assertEqual(car_state["sent"], [{"id": "55b", "frame": "55b#4000081000000000", "values": "inlet=129 ready=1"}])
        self.assertEqual({s["name"]: s["value"] for s in car_state["signals"]}, {"whole": None, "ready": 1, "inlet": 129})

        # tools/car.py set … reaches the same car
        self.assertEqual(car.ask_car(self.dir, "set whole=7"), "ok")
        self.assertTrue(self.frames(bridge, "25d#0007000000000000"))
        self.assertEqual([m["id"] for m in self.state()["car"]["sent"]], ["25d", "55b"])

        self.assertEqual(self.post("/api/car", {"hold": "123#0102"}), (200, {"ok": True, "result": "ok"}))
        self.assertTrue(self.frames(bridge, "123#0102"))
        self.assertEqual(self.post("/api/car", {"hold": "55b#"}), (200, {"ok": True, "result": "ok"}))
        self.assertEqual([m["frame"] for m in self.state()["car"]["sent"]], ["123#0102", "25d#0007000000000000"])
        self.assertEqual([a["text"] for a in self.panel.actions][:3],
                         ["car: stop sending 55b: ok", "car: hold 123#0102: ok", "car: set ready=1 inlet=129: ok"])
        self.assertEqual(self.tools.acted(), [])                                    # the car is no tool call

        thread = self.panel.car.thread
        self.panel.close()
        self.assertFalse(thread.is_alive())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "car.sock")))
        n = len(bridge.frames)
        time.sleep(0.2)
        self.assertEqual(len(bridge.frames), n)
        self.assertEqual(self.panel.car.look()[0], "none")                          # and no new one after the end

    def test_what_the_car_refuses_is_said(self):
        self.bridge()
        self.state()
        # known to the panel, not to the car
        self.panel.sigs = dict(self.panel.sigs, later=car.Signal(0x55B, field("later", 5)))
        status, answer = self.post("/api/car", {"set": {"later": 1}})
        self.assertEqual((status, answer["ok"]), (200, False))
        self.assertIn("no signal later", answer["result"])

    def test_a_bridge_whose_relay_is_silent(self):
        self.bridge(relay="silent")
        state = self.state()
        self.assertFalse(state["bridge"]["ok"])
        self.assertIn("the unit's relay has not answered", state["bridge"]["line"])
        self.assertEqual(state["car"]["mode"], "none")
        self.assertIn("no answer from the unit's relay", state["car"]["note"])
        self.assertIsNone(self.panel.car.thread)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "car.sock")))
        self.assertTrue(state["mcu"]["ok"])                                         # the rest works
        self.assertEqual(self.post("/api/tap", {"x": 1, "y": 2})[1]["ok"], True)

    def test_a_bridge_that_takes_no_connection_does_not_hold_the_state_up(self):
        wait = panel.BUS_WAIT
        panel.BUS_WAIT = 0.2
        self.addCleanup(setattr, panel, "BUS_WAIT", wait)
        path = os.path.join(self.dir, "canbus.sock")
        # a bridge that is stopped: it listens, its queue is full with one connection, it takes none
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(path)
        listener.listen(0)
        first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(first.close)
        first.connect(path)

        def waiting():
            return [t for t in threading.enumerate() if t.name == "panel-bus"]
        start = time.time()
        state = self.state()
        self.assertLess(time.time() - start, 5)
        self.assertFalse(state["bridge"]["ok"])
        self.assertIn("takes no connection (waited 0.2 s)", state["bridge"]["line"])
        self.assertEqual(state["car"]["mode"], "none")
        self.assertIn("still takes no connection", state["car"]["note"])
        self.assertTrue(state["mcu"]["ok"])                                         # the rest works
        self.assertEqual(self.post("/api/tap", {"x": 1, "y": 2})[1]["ok"], True)
        self.assertEqual(self.post("/api/car", {"set": {"ready": 1}})[1]["ok"], False)
        self.assertIn("still takes no connection", self.state()["bridge"]["line"])
        self.assertEqual(len(waiting()), 1)                                         # one waits, no second one next to it
        self.assertIsNone(self.panel.car.thread)
        # the bridge is ended: the one that waited is told so, and the next question is a new one
        listener.close()
        first.close()
        self.assertTrue(wait_for(lambda: not waiting()))
        self.assertIn("no CAN bus", self.state()["bridge"]["line"])
        os.unlink(path)
        again = self.bridge()
        state = self.state()
        self.assertEqual((state["bridge"]["ok"], state["car"]["mode"]), (True, "own"))
        self.post("/api/car", {"set": {"whole": 1}})
        self.assertTrue(self.frames(again, "25d#0001000000000000"))

    def test_a_connection_that_arrives_after_it_was_given_up_is_closed(self):
        made, go = [], threading.Event()

        def late(run):
            go.wait(5)
            made.append(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            return made[0]
        bus = panel.canbridge.bus
        panel.canbridge.bus = late
        self.addCleanup(setattr, panel.canbridge, "bus", bus)
        with self.assertRaises(panel.canbridge.NoBus):
            panel.open_bus(self.dir, 0.05)
        go.set()
        self.assertTrue(wait_for(lambda: made and made[0].fileno() == -1))
        self.assertTrue(wait_for(lambda: not [t for t in threading.enumerate() if t.name == "panel-bus"]))

    def test_the_bridge_goes_and_comes_back(self):
        bridge = self.bridge()
        self.assertEqual(self.state()["car"]["mode"], "own")
        self.post("/api/car", {"set": {"ready": 1}})
        thread = self.panel.car.thread
        bridge.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "car.sock")))
        self.assertTrue(any(line.startswith("!! the panel's own car ended") for line in self.said), self.said)
        state = self.state()
        self.assertEqual(state["car"]["mode"], "none")
        self.assertIn("no CAN bus", state["car"]["note"])
        self.assertIn("the panel's own car ended", state["car"]["note"])
        again = self.bridge()
        state = self.state()
        self.assertEqual((state["car"]["mode"], state["car"]["sent"]), ("own", []))             # a new car, nothing set
        self.post("/api/car", {"set": {"whole": 1}})
        self.assertTrue(self.frames(again, "25d#0001000000000000"))

    def test_a_car_that_runs_already_is_used(self):
        other = OtherCar(self.dir)
        self.addCleanup(other.close)
        bridge = self.bridge()                                                      # there, and not used for a second car
        state = self.state()
        self.assertEqual((state["car"]["mode"], state["car"]["note"]), ("running", panel.RUNNING))
        self.assertIsNone(self.panel.car.thread)
        self.assertEqual(self.post("/api/car", {"set": {"ready": 1}}), (200, {"ok": True, "result": "ok"}))
        self.assertEqual(other.car.values, {"ready": 1})
        self.assertTrue(wait_for(lambda: "55b#4000000000000000" in other.sent))
        car_state = self.state()["car"]
        self.assertEqual(car_state["sent"], [{"id": "55b", "frame": "55b#4000000000000000", "values": "ready=1"}])
        self.assertEqual({s["name"]: s["value"] for s in car_state["signals"]}["ready"], 1)
        self.assertEqual(self.post("/api/car", {"hold": "55b#"})[1]["ok"], True)
        self.assertEqual(other.car.frames(), {})
        self.assertEqual(bridge.frames, [])
        self.panel.close()
        self.assertTrue(other.answers())                                            # not the panel's: left alone

    def test_a_car_that_takes_connections_and_does_not_answer_is_left_its_socket(self):
        busy = Busy(self.dir)
        self.addCleanup(busy.close)
        bridge = self.bridge()
        was = os.stat(busy.path).st_ino
        state = self.state()
        self.assertEqual(state["car"]["mode"], "none")
        self.assertIn("does not answer", state["car"]["note"])
        self.assertIn(busy.path, state["car"]["note"])
        status, answer = self.post("/api/car", {"set": {"ready": 1}})
        self.assertEqual((status, answer["ok"]), (200, False))
        self.assertIsNone(self.panel.car.thread)                                    # no car of the panel's own next to it
        self.assertEqual(os.stat(busy.path).st_ino, was)
        self.assertEqual(bridge.frames, [])
        busy.close()                                                                # gone: now the panel runs one
        self.assertEqual(self.state()["car"]["mode"], "own")

    def test_the_running_car_ends(self):
        other = OtherCar(self.dir)
        self.assertEqual(self.state()["car"]["mode"], "running")
        other.close()
        state = self.state()
        self.assertEqual(state["car"]["mode"], "none")
        status, answer = self.post("/api/car", {"set": {"ready": 1}})
        self.assertEqual((status, answer["ok"]), (200, False))

    def test_a_second_car_is_refused_while_the_panels_own_runs(self):
        """tools/car.py asks whether a car answers before it takes the socket: two cars would both send."""
        bridge = self.bridge()
        self.state()
        self.post("/api/car", {"set": {"ready": 1}})
        self.assertTrue(self.frames(bridge, "55b#4000000000000000"))
        thread = self.panel.car.thread
        with self.assertRaises(car.Refused) as e:
            car.serve(self.dir, car.Car(car.signals(DOC), lambda text: None, log=lambda m: None))
        self.assertIn("already running", str(e.exception))
        self.assertFalse(self.panel.car.muted)
        self.assertEqual(self.state()["car"]["mode"], "own")
        self.post("/api/car", {"set": {"inlet": 5}})
        self.assertTrue(self.frames(bridge, "55b#4000005000000000"))
        self.panel.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "car.sock")))


class RunTool(unittest.TestCase):
    def py(self, code, timeout=20, **more):
        return panel.run_tool([sys.executable, "-c", code], dict(os.environ, RUN="/some/run"), timeout, **more)

    def test_the_name_of_a_tool(self):
        self.assertEqual(panel.tool_name(["sudo", "-n", "RUN=/x", "python3", "/r/tools/shot.py", "/tmp/x.png"]), "shot.py")
        self.assertEqual(panel.tool_name(["/r/tools/hwkey.sh", "home", "long"]), "hwkey.sh")
        self.assertEqual(panel.tool_name(["sudo", "-n", "true"]), "sudo")

    def test_status_output_and_environment(self):
        st, out = self.py("import os, sys; print(os.environ['RUN']); sys.stderr.write('and stderr\\n'); sys.exit(3)")
        self.assertEqual(st, 3)
        self.assertEqual(sorted(out.split("\n")), ["", "/some/run", "and stderr"])
        self.assertEqual(self.py("import sys; print(repr(sys.stdin.read()))"), (0, "''\n"))          # nothing to read: no prompt
        st, out = panel.run_tool([os.path.join(ROOT, "nosuch", "tool.sh"), "x"], {}, 5)
        self.assertEqual(st, 126)
        self.assertIn("tool.sh could not be started", out)

    def test_a_tool_that_takes_too_long_is_ended(self):
        start = time.time()
        st, out = self.py("import time; time.sleep(60)", timeout=0.3)
        self.assertEqual((st, out), (124, "%s took longer than 0.3 s and was ended" % os.path.basename(sys.executable)))
        self.assertLess(time.time() - start, 5)

    def test_one_that_cannot_be_ended_is_left(self):
        made = []

        class Roots(subprocess.Popen):              # as a process under sudo is to its caller
            def __init__(self, *args, **kw):
                super().__init__(*args, **kw)
                made.append(self)

            def send_signal(self, sig):
                raise PermissionError(1, "Operation not permitted")

        def end():
            for p in made:
                os.kill(p.pid, signal.SIGKILL)
                p.wait(5)
        self.addCleanup(end)
        start = time.time()
        st, out = self.py("import time; time.sleep(60)", timeout=0.3, popen=Roots)
        self.assertEqual(st, 124)
        self.assertIn("left to itself", out)
        self.assertLess(time.time() - start, 5)
        self.assertIsNone(made[0].poll())


class Served(Base):
    """The real server on a free port of 127.0.0.1."""

    def setUp(self):
        super().setUp()
        self.server = panel.Server(self.panel, 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.stopped = False
        self.addCleanup(self.stop)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # whatever the environment says

    def stop(self):
        if not self.stopped:
            self.stopped = True
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(5)

    def fetch(self, path, body=None, headers=None):
        """(status, headers, body)"""
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), data=data, headers=headers or {})
        try:
            with self.opener.open(req, timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read()

    def test_the_page_and_the_state(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        status, headers, body = self.fetch("/")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/html; charset=utf-8"))
        self.assertIn(self.panel.token, body.decode())
        self.assertEqual(headers["Cache-Control"], "no-store")
        nonce = re.search(r'<script nonce="([^"]+)">', body.decode()).group(1)
        self.assertIn("script-src 'nonce-%s'" % nonce, headers["Content-Security-Policy"])
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        status, headers, body = self.fetch("/api/state")
        self.assertEqual((status, headers["Content-Type"]), (200, "application/json"))
        state = json.loads(body)
        self.assertEqual((state["run"], state["mcu"]["line"], state["car"]["mode"]), (self.dir, "boot 3, connected", "none"))
        self.assertEqual(len(state["car"]["signals"]), 3)

    def test_the_picture(self):
        status, headers, body = self.fetch("/screen.png")
        self.assertEqual((status, headers["Content-Type"], body), (200, "image/png", PNG))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.tools.shot, self.tools.png = (1, "no unit\n"), None
        self.assertEqual(self.fetch("/screen.png")[::2], (503, b"no unit\n"))

    def test_actions_through_the_server(self):
        token = {"X-Panel-Token": self.panel.token}
        status, headers, body = self.fetch("/api/tap", {"x": 5, "y": 6}, token)
        self.assertEqual((status, json.loads(body)), (200, {"ok": True, "result": "ok"}))
        self.assertEqual(self.tools.calls[0][-3:], ["tap", "5", "6"])
        self.assertEqual(self.fetch("/api/tap", {"x": 5, "y": 6})[0], 403)                          # no token
        self.assertEqual(self.fetch("/api/tap", {"x": 5, "y": 6}, {"X-Panel-Token": "guess"})[0], 403)
        status, _, body = self.fetch("/api/tap", {"x": 5}, token)
        self.assertEqual((status, body), (400, b'no field "y"\n'))
        long = json.dumps({"x": 5, "y": 6, "pad": "p" * panel.MAX_BODY}).encode()
        status, _, body = self.fetch("/api/tap", long, token)
        self.assertEqual(status, 400)
        self.assertIn(b"at most", body)
        self.assertEqual(self.fetch("/api/nosuch", {}, token)[0], 404)
        self.assertEqual(self.fetch("/nosuch")[0], 404)
        self.assertEqual(len(self.tools.calls), 1)

    def test_a_fault_of_the_panel_itself_is_said(self):
        def broken():
            raise RuntimeError("made up")
        self.panel.state = broken
        status, _, body = self.fetch("/api/state")
        self.assertEqual((status, body), (500, b"the panel itself failed: RuntimeError('made up')\n"))
        self.assertTrue(self.said[-1].startswith("!! GET /api/state failed in the panel: "), self.said)
        self.assertIn("made up", self.said[-1])
        self.assertEqual(self.fetch("/")[0], 200)                                   # and it goes on

    def test_a_connection_that_breaks_off_is_no_traceback(self):
        handle, handled = self.server.handle_error, threading.Event()

        def noted(request, address):
            handle(request, address)
            handled.set()
        self.server.handle_error = noted
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            s.sendall(("POST /api/tap HTTP/1.0\r\nHost: 127.0.0.1:%d\r\nX-Panel-Token: %s\r\nContent-Length: 500\r\n\r\n{"
                       % (self.port, self.panel.token)).encode())
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))      # closed with a reset
            s.close()
            self.assertTrue(handled.wait(10))
            try:                                                                    # and what is not a connection's end
                raise RuntimeError("made up")
            except RuntimeError:
                handle(None, ("127.0.0.1", 1))
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(self.said, ["!! a request failed in the panel: RuntimeError('made up')"])
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(self.fetch("/")[0], 200)

    def test_a_post_without_a_length(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.sendall(("POST /api/tap HTTP/1.0\r\nHost: 127.0.0.1:%d\r\nX-Panel-Token: %s\r\n\r\n"
                       % (self.port, self.panel.token)).encode())
            answer = b""
            while True:
                d = s.recv(65536)
                if not d:
                    break
                answer += d
        self.assertTrue(answer.startswith(b"HTTP/1.0 400 "), answer[:80])
        self.assertEqual(self.tools.calls, [])

    def test_another_host_name_is_refused(self):
        for host, want in (("evil.example:%d" % self.port, 403), ("127.0.0.1:%d" % (self.port + 1), 403),
                           ("localhost:%d" % self.port, 200), ("127.0.0.1:%d" % self.port, 200)):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            self.addCleanup(c.close)
            c.putrequest("GET", "/", skip_host=True)
            c.putheader("Host", host)
            c.endheaders()
            r = c.getresponse()
            body = r.read()
            self.assertEqual(r.status, want, host)
            self.assertEqual(self.panel.token.encode() in body, want == 200)

    def test_nothing_listens_after_the_end(self):
        self.assertEqual(self.fetch("/")[0], 200)
        self.stop()
        self.assertFalse(self.thread.is_alive())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=2).close()

    def test_a_port_is_one_panel_s(self):
        with self.assertRaises(OSError):
            panel.Server(self.panel, self.port)
        self.assertEqual(self.panel.hosts[0], "127.0.0.1:%d" % self.port)


class Program(unittest.TestCase):
    def setUp(self):
        self.dir = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.dir)

    def main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        old = os.environ.get("RUN")
        os.environ["RUN"] = self.dir
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                st = panel.main(argv)
        finally:
            if old is None:
                del os.environ["RUN"]
            else:
                os.environ["RUN"] = old
        return st, out.getvalue(), err.getvalue()

    def test_wrong_arguments(self):
        for argv in (["--port"], ["--port", "x"], ["--port", "70000"], ["--port", "-1"], ["--frob"], ["8765"], ["--no-screen", "x"]):
            st, out, err = self.main(argv)
            self.assertEqual((st, out), (1, ""), argv)
            self.assertIn("tools/panel.py [--port N] [--no-screen]", err)
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_port_that_is_taken(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            st, out, err = self.main(["--port", str(s.getsockname()[1])])
        self.assertEqual((st, out), (1, ""))
        self.assertIn("!! cannot listen on 127.0.0.1:", err)
        self.assertEqual(os.listdir(self.dir), [])

    def test_the_program_from_start_to_sigterm(self):
        self.program(signal.SIGTERM)

    def test_the_program_ended_with_ctrl_c(self):
        self.program(signal.SIGINT)

    def program(self, ended_with):
        bridge = Bridge(self.dir)
        self.addCleanup(bridge.close)
        bin_dir, tmp = os.path.join(self.dir, "bin"), os.path.join(self.dir, "tmp")
        os.mkdir(bin_dir)
        os.mkdir(tmp)
        with open(os.path.join(bin_dir, "sudo"), "w") as f:
            f.write(STUB_SUDO)
        os.chmod(os.path.join(bin_dir, "sudo"), 0o755)
        log, out_path = os.path.join(self.dir, "calls.log"), os.path.join(self.dir, "out")
        env = {"PATH": bin_dir + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.dir, "LC_ALL": "C",
               "RUN": self.dir, "TMPDIR": tmp, "STUB_LOG": log, "PYTHONDONTWRITEBYTECODE": "1"}
        with open(out_path, "w+") as out:
            p = subprocess.Popen([sys.executable, os.path.join(TOOLS, "panel.py"), "--port", "0", "--no-screen"], env=env,
                                 cwd=self.dir, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
            try:
                def said():
                    with open(out_path) as f:
                        return f.read()
                self.assertTrue(wait_for(lambda: "the car:" in said() or p.poll() is not None, 20), said())
                m = re.search(r"http://127\.0\.0\.1:(\d+)/", said())
                self.assertIsNotNone(m, said())
                port = int(m.group(1))
                self.assertIn("!! sudo needs a password", said())                   # said at the start, not asked for
                self.assertIn("the car: the panel's own car", said())
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open("http://127.0.0.1:%d/" % port, timeout=10) as r:
                    page = r.read().decode()
                self.assertIn('"paused": true', page)
                with opener.open("http://127.0.0.1:%d/api/state" % port, timeout=10) as r:
                    state = json.loads(r.read())
                self.assertEqual((state["run"], state["car"]["mode"]), (self.dir, "own"))
                self.assertIn("sudo needs a password", state["mcu"]["error"])
                names = [s["name"] for s in state["car"]["signals"]]
                self.assertEqual(names, [s.name for s in sorted(car.signals(panel.protocol.load()).values(),
                                                                key=lambda s: (s.can_id, s.at, -s.mask))])
                if names:                                                           # as "tools/car.py set" would
                    self.assertEqual(car.ask_car(self.dir, "set %s=1" % names[0]), "ok")
                    self.assertTrue(wait_for(lambda: bridge.frames))
                p.send_signal(ended_with)
                self.assertEqual(p.wait(10), 0)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(10)
        self.assertNotIn("Traceback", said())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "car.sock")))        # its own car's socket went with it
        self.assertEqual(os.listdir(tmp), [])                                       # and the place for the pictures
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
        with open(log) as f:
            calls = f.read().split("\n")
        self.assertEqual(set(calls) - {""}, {"sudo -n true"})                       # never a sudo that could prompt


if __name__ == "__main__":
    unittest.main()
