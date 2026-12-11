"""Tests for tools/car.py: signals from the knowledge base, the frames the car keeps on the bus,
scenarios and the control socket.  No unit, no CAN."""
import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("car", os.path.join(ROOT, "tools", "car.py"))
car = importlib.util.module_from_spec(spec)
spec.loader.exec_module(car)


def field(name, at, mask=None, size=1, status="established"):
    f = {"at": at, "size": size, "name": name, "what": "a made-up signal", "status": status}
    if mask:
        f["mask"] = mask
    return f


DOC = {"can": {
    "55b": {"direction": "to the unit", "status": "inferred", "what": "x", "evidence": "x",
            "fields": [field("ready", 0, "40"), field("lock_mode", 0, "38"), field("inlet", 2, "0ff0", size=2),
                       {"at": 7, "what": "no name: not a signal", "status": "inferred"}]},
    "25d": {"direction": "to the unit", "status": "established", "what": "x", "evidence": "x",
            "fields": [field("conditioning", 5, "c0"), field("whole", 1)]},
    "0c7": {"direction": "from the unit", "status": "established", "what": "x", "evidence": "x",
            "fields": [field("sent_by_the_unit", 0)]}}}


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class Signals(unittest.TestCase):
    def setUp(self):
        self.s = car.signals(DOC)

    def test_only_named_fields_of_messages_to_the_unit(self):
        self.assertEqual(sorted(self.s), ["conditioning", "inlet", "lock_mode", "ready", "whole"])
        self.assertEqual((self.s["inlet"].can_id, self.s["inlet"].shift, self.s["inlet"].top), (0x55B, 4, 255))
        self.assertEqual((self.s["lock_mode"].shift, self.s["lock_mode"].top), (3, 7))
        self.assertEqual(self.s["whole"].top, 255)
        self.assertEqual(self.s["inlet"].where(), "byte 2-3 & 0ff0")
        self.assertEqual(self.s["ready"].where(), "byte 0 & 40")

    def test_put(self):
        z = bytes(8)
        self.assertEqual(self.s["ready"].put(z, 1), bytes.fromhex("4000000000000000"))
        self.assertEqual(self.s["lock_mode"].put(z, 5), bytes.fromhex("2800000000000000"))
        self.assertEqual(self.s["inlet"].put(z, 0x81), bytes.fromhex("0000081000000000"))       # 128 is byte 2 & 08, 1 is byte 3 & 10
        full = bytes([0xFF] * 8)
        self.assertEqual(self.s["inlet"].put(full, 0), bytes.fromhex("fffff00fffffffff"))
        self.assertEqual(self.s["conditioning"].put(z, 2), bytes.fromhex("0000000000800000"))
        for name, v in (("ready", 2), ("lock_mode", 8), ("inlet", 256), ("ready", -1)):
            with self.assertRaises(car.Refused):
                self.s[name].put(z, v)

    def test_problems_of_the_file(self):
        twice = {"can": {"001": dict(DOC["can"]["55b"]), "002": {"direction": "to the unit", "fields": [field("ready", 0)]}}}
        with self.assertRaises(ValueError):
            car.signals(twice)
        with self.assertRaises(ValueError):
            car.signals({"can": {"001": {"direction": "to the unit", "fields": [field("far", 7, "ffff", size=2)]}}})

    def test_the_shipped_knowledge_base_loads(self):
        for s in car.signals(car.protocol.load()).values():
            self.assertLessEqual(s.at + s.size, 8)
            self.assertIn(s.status, ("established", "inferred"))


class TheCar(unittest.TestCase):
    def setUp(self):
        self.sent, self.clock, self.tools, self.logged = [], Clock(), [], []
        self.car = car.Car(car.signals(DOC), self.sent.append, period=1.0, clock=self.clock,
                           tools=lambda name, args: (self.tools.append((name, args)), (0, "ok"))[1], log=self.logged.append)

    def test_nothing_is_sent_until_something_is_set(self):
        self.car.tick()
        self.assertEqual(self.sent, [])
        self.assertIn("nothing is sent", self.car.command("show"))

    def test_set_signals_go_out_at_once_and_then_every_period(self):
        self.assertEqual(self.car.command("set ready=1 inlet=0x81"), "ok")
        self.car.tick()
        self.assertEqual(self.sent, ["55b#4000081000000000"])
        self.clock.t += 0.5
        self.car.tick()
        self.assertEqual(len(self.sent), 1)
        self.clock.t += 0.6
        self.car.tick()
        self.assertEqual(self.sent, ["55b#4000081000000000"] * 2)
        self.car.command("set conditioning=2")
        self.car.tick()
        self.assertEqual(self.sent[2:], ["25d#0000000000800000", "55b#4000081000000000"])
        self.assertEqual(self.car.command("show"), "25d#0000000000800000  conditioning=2\n55b#4000081000000000  inlet=129  ready=1")

    def test_refused_commands_change_nothing(self):
        self.car.command("set ready=1")
        for line, want in (("set ready=1 nosuch=2", "no signal nosuch"), ("set ready=2", "does not fit"), ("set ready", "not <name>=<number>"),
                           ("set lock_mode=x", "not <name>"), ("hold 55b", "not <id-hex>#<data-hex>"), ("hold 55b#0", "not <id-hex>"),
                           ("frob", "commands:"), ("", "empty command")):
            answer = self.car.command(line)
            self.assertTrue(answer.startswith("error: ") and want in answer, (line, answer))
        self.assertEqual(self.car.values, {"ready": 1})

    def test_hold_is_the_base_of_its_message_and_ends_with_an_empty_frame(self):
        self.assertEqual(self.car.command("hold 123#0102"), "ok")
        self.assertEqual(self.car.command("hold 55b#00000000000000ff"), "ok")
        self.car.command("set ready=1")
        self.assertEqual(self.car.frames(), {0x123: b"\x01\x02", 0x55B: bytes.fromhex("40000000000000ff")})
        self.assertEqual(self.car.command("hold 55b#"), "ok")              # the message is no longer in use
        self.assertEqual(self.car.frames(), {0x123: b"\x01\x02"})
        self.assertEqual(self.car.values, {})

    def test_scenario_steps_in_order_with_their_waits(self):
        self.car.steps = car.scenario(["# a drive", "", "mcu send 8340 20 00", "set ready=1", "wait 2.5", "key home long",
                                       "set nosuch=1", "hold 123#01"])
        self.assertTrue(self.car.tick())
        self.assertEqual(self.tools, [("mcuctl.sh", ["send", "8340", "20", "00"])])
        self.assertEqual(self.sent, ["55b#4000000000000000"])
        self.clock.t += 2.0
        self.car.tick()
        self.assertEqual(len(self.tools), 1)                                # still waiting
        self.clock.t += 0.6
        self.assertFalse(self.car.tick())                                   # the last step was done now
        self.assertEqual(self.tools[1], ("hwkey.sh", ["home", "long"]))
        self.assertTrue(any("no signal nosuch" in m for m in self.logged))
        self.assertIn(0x123, self.car.frames())
        self.assertTrue(self.car.tick())                                    # and the car goes on

    def test_a_step_whose_tool_fails_is_said(self):
        self.car.tools = lambda name, args: (1, "mcuctl: no emulator")
        self.car.steps = ["mcu send 8340 20 00"]
        self.car.tick()
        self.assertTrue(any("status 1" in m and "no emulator" in m for m in self.logged))

    def test_scenario_file_errors(self):
        for bad in (["wait"], ["wait x"], ["set"], ["drive fast"], ["hold"], ["mcu"]):
            with self.assertRaises(ValueError, msg=bad):
                car.scenario(bad)


class Socket(unittest.TestCase):
    def test_commands_reach_the_running_car(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        sent = []
        c = car.Car(car.signals(DOC), sent.append, period=0.05, log=lambda m: None)
        c.steps = ["wait 600"]                                           # keeps serve() from ending by itself
        t = threading.Thread(target=lambda: self.serve(d, c), daemon=True)
        t.start()
        end = time.time() + 3
        while not os.path.exists(os.path.join(d, "car.sock")) and time.time() < end:
            time.sleep(0.01)
        self.assertEqual(car.ask_car(d, "set ready=1"), "ok")
        self.assertEqual(car.ask_car(d, "show"), "55b#4000000000000000  ready=1")
        self.assertTrue(car.ask_car(d, "set ready=7").startswith("error: "))
        end = time.time() + 3
        while len(sent) < 3 and time.time() < end:
            time.sleep(0.01)
        self.assertGreaterEqual(len(sent), 3)
        with self.assertRaises(car.Refused) as e:                    # a second car for the same run directory
            car.serve(d, car.Car(car.signals(DOC), sent.append, log=lambda m: None))
        self.assertIn("already running", str(e.exception))
        self.assertEqual(car.ask_car(d, "show"), "55b#4000000000000000  ready=1")     # the first one is untouched
        self.stop = True
        t.join(3)
        self.assertFalse(os.path.exists(os.path.join(d, "car.sock")))
        with self.assertRaises(car.Refused):
            car.ask_car(d, "show")

    stop = False

    def serve(self, d, c):
        orig = c.tick

        def tick():
            if self.stop:
                raise KeyboardInterrupt
            return orig()
        c.tick = tick
        try:
            car.serve(d, c)
        except KeyboardInterrupt:
            pass


class Leftovers(unittest.TestCase):
    def test_a_socket_left_by_a_killed_car_is_replaced_and_idle_is_called(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        import socket
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(os.path.join(d, "car.sock"))
        dead.close()                                                 # the file stays, nobody answers
        c = car.Car(car.signals(DOC), lambda text: None, log=lambda m: None)
        calls = []

        def idle():
            calls.append(1)
            if len(calls) == 3:
                raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            car.serve(d, c, idle=idle)
        self.assertEqual(len(calls), 3)
        self.assertFalse(os.path.exists(os.path.join(d, "car.sock")))

    def test_send_all_on_a_socket_that_is_read_without_blocking(self):
        import socket
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.setblocking(False)
        car.send_all(a, b"55b#00\n")
        self.assertEqual(b.recv(100), b"55b#00\n")


class Program(unittest.TestCase):
    def run_main(self, argv, run):
        out, err = io.StringIO(), io.StringIO()
        old = os.environ.get("RUN")
        os.environ["RUN"] = run
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                st = car.main(argv)
        finally:
            if old is None:
                del os.environ["RUN"]
            else:
                os.environ["RUN"] = old
        return st, out.getvalue(), err.getvalue()

    def test_usage_and_no_car_no_bridge(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        st, out, err = self.run_main([], d)
        self.assertEqual(st, 1)
        self.assertIn("tools/car.py signals", err)
        st, out, err = self.run_main(["show"], d)
        self.assertEqual(st, 1)
        self.assertIn("no running car", err)
        st, out, err = self.run_main(["run"], d)
        self.assertEqual(st, 1)
        self.assertIn("no CAN bus", err)
        st, out, err = self.run_main(["run", "--period", "x"], d)
        self.assertEqual(st, 1)
        self.assertEqual(self.run_main(["signals"], d)[0], 0)


if __name__ == "__main__":
    unittest.main()
