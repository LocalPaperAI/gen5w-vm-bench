"""Tests for tools/canbridge.py, the host end of the unit's CAN interface.  The unit's side is
stood in for by a unix socket that answers like the relay in the unit ("?" -> "ok can0") and takes
and gives frames as lines.  No unit, no CAN interface, no root."""
import importlib.util
import io
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("canbridge", os.path.join(ROOT, "tools", "canbridge.py"))
cb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cb)


class FakeUnit:
    """QEMU's socket for the unit's CAN port, and the relay behind it."""
    def __init__(self, path, answers=True):
        self.answers, self.lines, self.conn = answers, [], None
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(path)
        self.listener.listen(1)
        self.listener.settimeout(0.02)
        self.stop = self.drop = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        conn, buf = None, b""
        while not self.stop:
            if conn is None:
                try:
                    conn, _ = self.listener.accept()
                except OSError:
                    continue
                conn.settimeout(0.02)
                buf, self.drop, self.conn = b"", False, conn
            if self.drop:
                self.conn = None
                conn.close()
                conn = None
                continue
            try:
                d = conn.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                d = b""
            if not d:
                self.conn = None
                conn.close()
                conn = None
                continue
            buf += d
            *lines, buf = buf.split(b"\n")
            for l in lines:
                l = l.decode()
                if l == "?":
                    if self.answers:
                        conn.sendall(b"ok can0\n")
                else:
                    self.lines.append(l)
        if conn is not None:
            conn.close()

    def emit(self, text):
        end = time.time() + 3
        while self.conn is None and time.time() < end:
            time.sleep(0.01)
        self.conn.sendall((text + "\n").encode())

    def hang_up(self):
        self.drop = True
        end = time.time() + 3
        while self.conn is not None and time.time() < end:
            time.sleep(0.01)

    def close(self):
        self.stop = True
        self.thread.join()
        self.listener.close()


def wait_for(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class Client:
    def __init__(self, run):
        self.s = cb.bus(run)
        self.s.settimeout(2.0)
        self.buf = b""

    def send(self, text):
        self.s.sendall((text + "\n").encode())

    def line(self):
        while b"\n" not in self.buf:
            self.buf += self.s.recv(4096)
        l, self.buf = self.buf.split(b"\n", 1)
        return l.decode()

    def nothing(self, wait=0.15):
        self.s.settimeout(wait)
        try:
            d = self.s.recv(4096)
        except socket.timeout:
            return True
        finally:
            self.s.settimeout(2.0)
        self.buf += d
        return False

    def close(self):
        self.s.close()


class Frames(unittest.TestCase):
    def test_parse_and_format(self):
        self.assertEqual(cb.parse_frame("25d#0000000000800000"), (0x25D, bytes.fromhex("0000000000800000")))
        self.assertEqual(cb.parse_frame(" 7FF#AB \r"), (0x7FF, b"\xab"))
        self.assertEqual(cb.parse_frame("1#"), (1, b""))
        self.assertEqual(cb.parse_frame("18daf110#01"), (0x18DAF110, b"\x01"))
        for bad in ("", "25d", "#00", "25d#0", "25d#000000000000000000", "xyz#00", "25d#zz", "20000000#00", "25d#00 x", "?"):
            self.assertIsNone(cb.parse_frame(bad), bad)
        self.assertEqual(cb.format_frame(0x25D, b"\x00\x80"), "25d#0080")
        self.assertEqual(cb.format_frame(5, b""), "005#")
        self.assertEqual(cb.parse_frame(cb.format_frame(0x18DAF110, b"\x01")), (0x18DAF110, b"\x01"))

    def test_recording(self):
        rec = cb.recording(["# a drive\n", "\n", "0.5 25d#01\n", "0 0c7#\n", "  1.25   25d#02  \n"])
        self.assertEqual(rec, [(0.0, "0c7#"), (0.5, "25d#01"), (1.25, "25d#02")])
        for bad in (["x 25d#01"], ["1 25d"], ["-1 25d#01"], ["1 25d#01 extra"], ["1"]):
            with self.assertRaises(ValueError, msg=bad):
                cb.recording(bad)


class BridgeCase(unittest.TestCase):
    answers = True

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.unit = FakeUnit(os.path.join(self.d, "can.sock"), self.answers)
        self.addCleanup(self.unit.close)
        self.log = []
        self.bridge = cb.Bridge(self.d, log=self.log.append)
        self.bridge.listen()
        self.stop = False
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        self.addCleanup(self.finish)
        self.assertTrue(wait_for(lambda: self.bridge.unit is not None))

    def loop(self):
        while not self.stop:
            self.bridge.step(0.02)

    def finish(self):
        self.stop = True
        self.thread.join()
        self.bridge.close()

    def client(self):
        c = Client(self.d)
        self.addCleanup(c.close)
        return c


class Bus(BridgeCase):
    def test_status_says_the_relay_answered(self):
        self.assertTrue(wait_for(lambda: self.bridge.answered))
        c = self.client()
        c.send("?")
        self.assertEqual(c.line(), "ok unit=connected relay=answered clients=1 to_unit=0 from_unit=0")

    def test_a_client_frame_goes_to_the_unit_and_the_other_clients_only(self):
        a, b = self.client(), self.client()
        a.send("25D#0000000000800000")
        self.assertEqual(b.line(), "25d#0000000000800000")
        self.assertTrue(wait_for(lambda: self.unit.lines == ["25d#0000000000800000"]))
        self.assertTrue(a.nothing())

    def test_a_unit_frame_goes_to_every_client(self):
        a, b = self.client(), self.client()
        self.assertTrue(wait_for(lambda: len(self.bridge.clients) == 2))
        self.unit.emit("0c7#0102")
        self.assertEqual((a.line(), b.line()), ("0c7#0102", "0c7#0102"))
        a.send("?")
        self.assertIn("from_unit=1", a.line())

    def test_what_is_not_a_frame_is_refused_and_not_passed_on(self):
        a, b = self.client(), self.client()
        a.send("hello")
        self.assertTrue(a.line().startswith("error: not a frame"))
        a.send("25d#01")
        self.assertEqual(b.line(), "25d#01")
        self.assertTrue(wait_for(lambda: self.unit.lines == ["25d#01"]))
        self.unit.emit("noise from the port")
        self.unit.emit("123#04")
        self.assertEqual(a.line(), "123#04")

    def test_a_client_that_leaves_does_not_disturb_the_others(self):
        a, b = self.client(), self.client()
        self.assertTrue(wait_for(lambda: len(self.bridge.clients) == 2))
        a.close()
        self.assertTrue(wait_for(lambda: len(self.bridge.clients) == 1))
        self.unit.emit("123#04")
        self.assertEqual(b.line(), "123#04")

    def test_the_unit_going_away_and_coming_back(self):
        a = self.client()
        self.assertTrue(wait_for(lambda: self.bridge.answered))
        self.unit.hang_up()
        self.assertTrue(wait_for(lambda: self.bridge.unit is None))
        a.send("?")
        self.assertIn("unit=waiting relay=silent", a.line())
        a.send("25d#01")                                         # no unit: nothing to send it to, no error
        self.assertTrue(wait_for(lambda: self.bridge.unit is not None and self.bridge.answered, 5.0))
        a.send("25d#02")
        self.assertTrue(wait_for(lambda: self.unit.lines == ["25d#02"]))

    def test_the_bus_socket_is_removed_at_the_end(self):
        self.finish()
        self.assertFalse(os.path.exists(os.path.join(self.d, "canbus.sock")))
        self.bridge.listen()                                     # for the cleanup's second finish


class SilentRelay(BridgeCase):
    answers = False                                              # a kit disk without the relay

    def test_status_is_silent_and_the_command_says_so(self):
        out = io.StringIO()
        self.assertEqual(cb.cmd_status(self.d, out), 1)
        self.assertIn("relay=silent", out.getvalue())


class Commands(BridgeCase):
    def test_status_send_dump(self):
        self.assertTrue(wait_for(lambda: self.bridge.answered))
        out = io.StringIO()
        self.assertEqual(cb.cmd_status(self.d, out), 0)
        self.assertEqual(cb.cmd_send(self.d, "25d#0000000000800000", 3, 10, sleep=lambda s: None), 0)
        self.assertTrue(wait_for(lambda: self.unit.lines == ["25d#0000000000800000"] * 3), self.unit.lines)
        out = io.StringIO()
        t = threading.Thread(target=lambda: cb.cmd_dump(self.d, 0.6, out))
        t.start()
        self.assertTrue(wait_for(lambda: len(self.bridge.clients) == 1))
        self.unit.emit("0c7#0102")
        cb.cmd_send(self.d, "123#", 1)
        t.join()
        self.assertEqual(sorted(out.getvalue().splitlines()), ["0c7 [2] 01 02", "123 [0]"])

    def test_play_keeps_the_times(self):
        slept, now = [], [100.0]

        def sleep(s):
            slept.append(round(s, 3))
            now[0] += s
        self.assertEqual(cb.cmd_play(self.d, ["0.5 25d#02", "0 25d#01", "2 25d#03"], sleep=sleep, clock=lambda: now[0]), 0)
        self.assertEqual(slept, [0.5, 1.5])
        self.assertTrue(wait_for(lambda: self.unit.lines == ["25d#01", "25d#02", "25d#03"]), self.unit.lines)

    def test_refusals(self):
        with self.assertRaises(ValueError):
            cb.cmd_send(self.d, "25d#0")
        with self.assertRaises(ValueError):
            cb.cmd_play(self.d, ["1 nonsense"])
        self.assertEqual(self.unit.lines, [])


class NoBridge(unittest.TestCase):
    def test_commands_without_a_bus(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        with self.assertRaises(cb.NoBus):
            cb.cmd_send(d, "25d#01")
        old = os.environ.get("RUN")
        os.environ["RUN"] = d
        try:
            import contextlib
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(cb.main(["status"]), 1)
                self.assertEqual(cb.main(["send", "25d", "01"]), 1)
                self.assertEqual(cb.main(["frob"]), 1)
                self.assertEqual(cb.main(["send", "25d"]), 1)
                self.assertEqual(cb.main(["dump", "x"]), 1)
            self.assertIn("no CAN bus", err.getvalue())
        finally:
            if old is None:
                del os.environ["RUN"]
            else:
                os.environ["RUN"] = old


if __name__ == "__main__":
    unittest.main()
