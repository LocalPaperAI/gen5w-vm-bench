"""mcu/mcu_emu.py and tools/mcuctl.sh: frames, the parser, how a reply is chosen, the control
commands, rules reload, the stored state, the reset path, the text log and the trace.

The emulator is driven directly (Emulator.feed with a connection object that only collects what is
sent); the two socket cases (main loop, QMP) and mcuctl.sh use unix sockets in a temporary
directory.  mcuctl.sh is run with a stand-in "sudo" first in PATH that only runs its arguments;
mcu/scan_events.py is run against a stand-in control socket, without a unit."""
import calendar
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True                      # no __pycache__ next to the emulator
sys.path.insert(0, os.path.join(ROOT, "mcu"))
import mcu_emu                                      # noqa: E402
from mcu_emu import Emulator, FrameParser, Rules, frame      # noqa: E402

MCUCTL = os.path.join(ROOT, "tools", "mcuctl.sh")
SCAN_EVENTS = os.path.join(ROOT, "mcu", "scan_events.py")
SHIPPED_RULES = os.path.join(ROOT, "mcu", "rules.json")
NOW = float(calendar.timegm((2026, 11, 16, 21, 14, 56)))        # the emulator's clock in these tests

# The values rules.json carried when the tests were written: the unit's boot depends on them.
TEMPLATE = "00 00 08 26 05 00 00 05 13 0a 00 00 03 c8 14 00 00 00 00 00 00 00 00 00 00 00 0a 00 01 00 00 00 00 00 00"
RULES = {
    "_comment": "keys with an underscore are notes",
    "default_ask": " ".join(["00"] * 64),
    "replies": {"_029a": "a note, not a rule", "029a": "ff ff ff ff ff ff ff ff ff ff ff ff",
                "_0201": "a note, not a rule", "0201": TEMPLATE},
    "periodic": [{"_": "a note", "op": "8390", "data": "14 01", "every": 5.0, "after": 20.0}],
    "set_with_reply": ["0101", "0105", "0116", "0601"],
}


def hx(s):
    return bytes.fromhex(s)


def short_tmpdir():
    """A temporary directory whose path leaves room for a unix socket name (108 bytes at most)."""
    d = tempfile.mkdtemp(prefix="mcu")
    if len(d) > 60:
        os.rmdir(d)
        d = tempfile.mkdtemp(prefix="mcu", dir="/tmp")
    return d


class Conn:
    """The UART as the emulator sees it: only sendall."""

    def __init__(self):
        self.sent, self.fail = b"", False

    def sendall(self, b):
        if self.fail:
            raise BrokenPipeError("gone")
        self.sent += bytes(b)

    def take(self):
        """The frames sent since the last call, as (opcode, payload); nothing but frames may be sent."""
        p = FrameParser()
        frames, self.sent = p.feed(self.sent), b""
        assert p.buf == b"", "bytes on the wire that are not a frame"
        return frames


class EmuCase(unittest.TestCase):
    """A run directory, a rules file and a clock that only moves when a test moves it."""

    def setUp(self):
        self.run_dir = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.run_dir, ignore_errors=True)
        self.rules_path = os.path.join(self.run_dir, "rules.json")
        self.now, self.stamp = NOW, 0
        self.write_rules(RULES)

    def clock(self):
        return self.now

    def write_rules(self, content):
        """Write the rules file (a dict as JSON, a str verbatim) with a modification time of its own."""
        with open(self.rules_path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        self.touch_rules()

    def touch_rules(self):
        self.stamp += 1
        t = (1_700_000_000 + self.stamp) * 10**9
        os.utime(self.rules_path, ns=(t, t))

    def emu(self, connect=True, **kw):
        out = io.StringIO()
        e = Emulator(self.run_dir, self.rules_path, out=out, clock=self.clock, **kw)
        self.addCleanup(e.close)
        e.poll_rules()
        e.stdout, e.uart = out, Conn()
        if connect:
            e.attach(e.uart)
        return e

    def ask(self, e, op, data=b""):
        """Send one request as bytes on the wire; return the frames that came back."""
        e.feed(frame(op, data))
        return e.uart.take()

    def log_text(self):
        with open(os.path.join(self.run_dir, "mcu.log")) as f:
            return f.read()

    def trace(self):
        with open(os.path.join(self.run_dir, "mcu.trace.jsonl")) as f:
            return [json.loads(line) for line in f]


class ImportTest(unittest.TestCase):
    def test_import_has_no_side_effects(self):
        """Importing must not read the command line or create files (it used to do both)."""
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run([sys.executable, "-B", "-c",
                                "import sys; sys.argv = ['x', '--no-such-option', '--run', '/nonexistent']\n"
                                f"sys.path.insert(0, {os.path.join(ROOT, 'mcu')!r}); import mcu_emu; print('imported')"],
                               cwd=d, capture_output=True, text=True, timeout=30)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "imported\n", ""))
            self.assertEqual(os.listdir(d), [])


class FrameTest(unittest.TestCase):
    def test_layout_and_checksum(self):
        self.assertEqual(frame(0x029A), hx("aa 02 9a 00 32"))
        self.assertEqual(frame(0x8390, hx("14 01")), hx("aa 83 90 02 14 01 ae"))
        self.assertEqual(frame(0x8201, b"\x00"), hx("aa 82 01 01 00 28"))

    def test_xor_of_a_whole_frame_is_zero(self):
        for op, data in ((0, b""), (0xFFFF, bytes(range(255))), (0x0400, hx("00 c7 08 00 ff 00 e0 07 00 00 00"))):
            f = frame(op, data)
            x = 0
            for b in f:
                x ^= b
            self.assertEqual(x, 0)
            self.assertEqual((f[0], (f[1] << 8) | f[2], f[3], f[4:-1]), (0xAA, op, len(data), data))

    def test_payload_longer_than_the_length_byte(self):
        with self.assertRaises(ValueError):
            frame(0x0201, bytes(256))


class ParserTest(unittest.TestCase):
    def setUp(self):
        self.logged = []
        self.p = FrameParser(self.logged.append)

    def test_frames_in_one_feed(self):
        self.assertEqual(self.p.feed(frame(0x0201) + frame(0x0105, hx("02 00")) + frame(0x0400, bytes(255))),
                         [(0x0201, b""), (0x0105, hx("02 00")), (0x0400, bytes(255))])
        self.assertEqual((self.p.buf, self.logged), (b"", []))

    def test_resync_after_garbage(self):
        self.assertEqual(self.p.feed(hx("00 13 37 ff 55") + frame(0x029A) + hx("01 02") + frame(0x0266)),
                         [(0x029A, b""), (0x0266, b"")])

    def test_resync_after_garbage_that_looks_like_a_frame_start(self):
        # AA 01 02 00 55 has the shape of an empty frame but the wrong checksum
        self.assertEqual(self.p.feed(hx("aa 01 02 00 55") + frame(0x0201)), [(0x0201, b"")])
        self.assertEqual(len(self.logged), 1)
        self.assertIn("bad checksum, resync: aa 01 02 00 55", self.logged[0])

    def test_resync_after_a_frame_with_a_bad_checksum(self):
        bad = bytearray(frame(0x0105, hx("02 00")))
        bad[-1] ^= 0x01
        self.assertEqual(self.p.feed(bytes(bad) + frame(0x0209) + frame(0x029A)), [(0x0209, b""), (0x029A, b"")])
        self.assertEqual(len(self.logged), 1)
        self.assertEqual(self.p.buf, b"")

    def test_resync_moves_on_by_one_byte_not_by_the_bad_frame(self):
        # one stray AA: together with the frame behind it, it has the shape of a frame with one payload byte
        self.assertEqual(self.p.feed(hx("aa") + frame(0x0201)), [(0x0201, b"")])
        self.assertEqual((self.p.buf, len(self.logged)), (b"", 1))

    def test_frames_inside_a_frame_with_a_bad_checksum_are_found(self):
        bad = bytearray(frame(0x0105, frame(0x029A) + frame(0x0209, hx("07"))))
        bad[-1] ^= 0x01
        self.assertEqual(self.p.feed(bytes(bad) + frame(0x0266)), [(0x029A, b""), (0x0209, hx("07")), (0x0266, b"")])
        self.assertEqual(self.p.buf, b"")

    def test_frame_split_across_feeds(self):
        f = frame(0x0197, hx("07")) + frame(0x0400, hx("00 c7 08 00 ff 00 e0 07 00 00 00"))
        got = []
        for i in range(len(f)):                         # one byte at a time
            got += self.p.feed(f[i:i + 1])
        self.assertEqual(got, [(0x0197, hx("07")), (0x0400, hx("00 c7 08 00 ff 00 e0 07 00 00 00"))])
        for cut in range(1, len(f)):                    # every split into two
            p = FrameParser()
            self.assertEqual(p.feed(f[:cut]) + p.feed(f[cut:]), got, cut)

    def test_incomplete_frame_waits(self):
        f = frame(0x0201, bytes(10))
        self.assertEqual(self.p.feed(f[:-1]), [])
        self.assertEqual(self.p.pop(), None)
        self.assertEqual(self.p.feed(f[-1:]), [(0x0201, bytes(10))])


class ReplyTest(EmuCase):
    """Wire behaviour with the rules as shipped when the tests were written."""

    def test_rule(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.assertEqual(e.select_reply(0x029A, b""), (b"\xff" * 12, "rule"))

    def test_bootinfo_is_the_template_when_nothing_is_stored(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, hx(TEMPLATE))])
        self.assertEqual(e.select_reply(0x0201, b"")[1], "dynamic")

    def test_factory_mode(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("00 02"))])
        self.assertEqual(e.select_reply(0x0209, b""), (hx("00 02"), "dynamic"))

    def test_clock_is_in_the_form_of_a_car(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x0266), [(0x8266, bytes([0, 126, 11, 16, 21, 14, 56]))])
        self.now = float(calendar.timegm((2027, 12, 31, 23, 59, 58)))
        self.assertEqual(self.ask(e, 0x0266), [(0x8266, bytes([0, 127, 12, 31, 23, 59, 58]))])
        self.assertEqual(e.select_reply(0x0266, b"")[1], "dynamic")

    def test_default_ask_for_other_02xx(self):
        e = self.emu()
        for op in (0x0200, 0x0203, 0x0211, 0x0289, 0x02FF):
            self.assertEqual(self.ask(e, op, hx("01 02")), [(op | 0x8000, bytes(64))], hex(op))
        self.assertEqual(e.select_reply(0x0211, b""), (bytes(64), "default_ask"))

    def test_echo_for_set_with_reply(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x0116, hx("01 02 03")), [(0x8116, hx("01 02 03"))])
        self.assertEqual(self.ask(e, 0x0601, hx("ff")), [(0x8601, hx("ff"))])
        self.assertEqual(self.ask(e, 0x0101), [(0x8101, b"\x00")])       # empty request: one zero byte
        self.assertEqual(e.select_reply(0x0116, b"\x09"), (b"\x09", "echo"))
        self.assertEqual(e.select_reply(0x0116, b""), (b"\x00", "echo"))

    def test_nothing_otherwise(self):
        e = self.emu()
        for op in (0x0113, 0x0191, 0x0197, 0x0400, 0x0602, 0x0700, 0x0800, 0x0000, 0x8390):
            self.assertEqual(self.ask(e, op, hx("01")), [], hex(op))
        self.assertEqual(e.select_reply(0x0400, b"\x01"), (None, "none"))

    def test_default_ask_null_and_empty(self):
        self.write_rules(dict(RULES, default_ask=None))
        e = self.emu()
        self.assertEqual(self.ask(e, 0x0211), [])
        self.assertEqual(e.select_reply(0x0211, b""), (None, "none"))
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.write_rules(dict(RULES, default_ask=""))
        e.poll_rules()
        self.assertEqual(self.ask(e, 0x0211), [(0x8211, b"")])
        self.assertEqual(e.select_reply(0x0211, b""), (b"", "default_ask"))

    def test_bootinfo_without_a_template_is_not_answered(self):
        self.write_rules(dict(RULES, replies={"029a": "ff"}))
        e = self.emu()
        self.assertEqual(self.ask(e, 0x0201), [])
        self.assertEqual(e.select_reply(0x0201, b""), (None, "none"))

    def test_rule_before_default_ask_and_echo_default_ask_before_echo(self):
        self.write_rules(dict(RULES, replies={"0211": "11", "0116": "22"}, set_with_reply=["0116", "0212"]))
        e = self.emu()
        self.assertEqual(e.select_reply(0x0211, b""), (b"\x11", "rule"))
        self.assertEqual(e.select_reply(0x0116, b"\x05"), (b"\x22", "rule"))
        self.assertEqual(e.select_reply(0x0212, b"\x05"), (bytes(64), "default_ask"))

    def test_periodic_events(self):
        e = self.emu(connect=False)
        self.now += 30
        e.tick()                                        # not connected: nothing is sent, nothing is lost
        e.attach(e.uart)
        e.tick()
        self.assertEqual(e.uart.take(), [(0x8390, hx("14 01"))])
        self.now += 4.9
        e.tick()
        self.assertEqual(e.uart.take(), [])
        self.now += 0.2
        e.tick()
        self.assertEqual(e.uart.take(), [(0x8390, hx("14 01"))])

    def test_periodic_waits_for_after(self):
        e = self.emu()
        self.now += 19.9
        e.tick()
        self.assertEqual(e.uart.take(), [])
        self.now += 0.2
        e.tick()
        self.assertEqual(e.uart.take(), [(0x8390, hx("14 01"))])


SHIPPED_PROTOCOL = os.path.join(ROOT, "mcu", "protocol.json")


class ShippedRulesTest(EmuCase):
    """mcu/rules.json and mcu/protocol.json as they are in the tree: every request gets what the
    selection before the control-socket rework sent (written out again here, independent of the
    emulator's code).  The two replies that are known moved from rules.json to protocol.json."""

    def reference(self, j, state, can_type, op, data):
        with open(SHIPPED_PROTOCOL) as f:                     # the known replies; rules.json's go on top
            replies = {int(k, 16): hx(v["reply"]) for k, v in json.load(f)["requests"].items()
                       if not k.startswith("_") and "reply" in v}
        replies.update({int(k, 16): hx(v) for k, v in j.get("replies", {}).items() if not k.startswith("_")})
        if op == 0x01AA:
            return None
        if op == 0x0105 and data[:1] == b"\x02":
            state["user_mode"] = 1
        if op == 0x0197 and data:
            state["language"] = data[0]
        if op == 0x0266:
            return bytes([0, 126, 11, 16, 21, 14, 56])
        if op == 0x0209:
            return bytes([state["user_mode"], 2])
        if op == 0x0201:
            b = bytearray(replies.get(0x0201, b""))
            if not b:
                return None
            if state["language"] is not None and len(b) > 26:
                b[26] = state["language"]
            if len(b) > 32:
                b[32] = (b[32] & 0x3F) | (can_type << 6)
            return bytes(b)
        if op in replies:
            return replies[op]
        if op >> 8 == 0x02 and j.get("default_ask") is not None:
            return hx(j["default_ask"])
        if op in {int(x, 16) for x in j.get("set_with_reply", [])}:
            return data if data else b"\x00"
        return None

    def test_every_request_opcode(self):
        with open(SHIPPED_RULES) as f:
            j = json.load(f)
        for can_type in (0, 2):
            run = os.path.join(self.run_dir, f"can{can_type}")
            os.mkdir(run)
            e = Emulator(run, SHIPPED_RULES, no_reset=True, can_type=can_type, out=None, clock=self.clock,
                         protocol_path=SHIPPED_PROTOCOL)
            self.addCleanup(e.close)
            e.poll_rules()
            e.uart = Conn()
            e.attach(e.uart)
            state = {"user_mode": 0, "language": None}
            for data in (b"", hx("02 00"), hx("07 08 09")):
                for op in list(range(0x0100, 0x0900)) + [0x0201, 0x0209, 0x0000, 0x9999]:
                    want = self.reference(j, state, can_type, op, data)
                    told = []                                   # not a reply: the ignition (IgnitionTest)
                    if op == 0x014F:
                        told = [(0x8340, hx("2f"))] + ([] if e.states_told else [
                            (0x8390, hx(s)) for s in ("00 01", "01 01", "02 01", "14 01")])
                    self.assertEqual(self.ask(e, op, data), told + ([] if want is None else [(op | 0x8000, want)]),
                                     f"{op:04x} {data.hex()} can_type={can_type}")
            self.assertEqual(e.state, state)

    def test_shipped_file_loads(self):
        r = Rules(SHIPPED_RULES, log=lambda m: None)
        self.assertIs(r.load(), True)
        self.assertEqual(r.replies, {})                 # by itself it has placeholders and the periodic event only
        self.assertEqual(len(r.default_ask), 64)
        r = Rules(SHIPPED_RULES, log=lambda m: None, protocol=SHIPPED_PROTOCOL)
        self.assertIs(r.load(), True)
        self.assertIn(0x029A, r.replies)


class PrecedenceTest(EmuCase):
    def test_override_is_verbatim_for_the_dynamic_opcodes(self):
        e = self.emu(can_type=2)
        self.ask(e, 0x0197, hx("07"))                   # a stored language must not be patched into an override
        for op, payload in ((0x0201, bytes(range(35))), (0x0209, hx("01 02")), (0x0266, hx("01 63 0c 1f 17 3b 3b"))):
            self.assertEqual(e.ctl_command(f"reply {op:04x} {payload.hex(' ')}"), "ok")
            self.assertEqual(e.select_reply(op, b""), (payload, "override"))
            self.assertEqual(self.ask(e, op), [(op | 0x8000, payload)])

    def test_override_before_rule_default_ask_echo_and_none(self):
        e = self.emu()
        for op, was in ((0x029A, "rule"), (0x0211, "default_ask"), (0x0116, "echo"), (0x0113, "none")):
            self.assertEqual(e.select_reply(op, b"\x01")[1], was)
            self.assertEqual(e.ctl_command(f"reply {op:04x} ab cd"), "ok")
            self.assertEqual(e.select_reply(op, b"\x01"), (hx("ab cd"), "override"))
            self.assertEqual(self.ask(e, op, b"\x01"), [(op | 0x8000, hx("ab cd"))])

    def test_override_with_an_empty_payload(self):
        e = self.emu()
        self.assertEqual(e.ctl_command("reply 0209"), "ok")
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, b"")])

    def test_silent_before_everything(self):
        e = self.emu()
        for op in (0x0201, 0x0209, 0x0266, 0x029A, 0x0211, 0x0116):
            self.assertNotEqual(self.ask(e, op, b"\x01"), [])
            self.assertEqual(e.ctl_command(f"silent {op:04x}"), "ok")
            self.assertEqual(e.select_reply(op, b"\x01"), (None, "silent"))
            self.assertEqual(self.ask(e, op, b"\x01"), [], hex(op))

    def test_last_of_reply_and_silent_counts(self):
        e = self.emu()
        e.ctl_command("reply 0209 05")
        e.ctl_command("silent 0209")
        self.assertEqual(self.ask(e, 0x0209), [])
        e.ctl_command("reply 0209 06")
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, b"\x06")])

    def test_noreply_is_silent(self):
        e = self.emu()
        self.assertEqual(e.ctl_command("noreply 029a"), "ok")
        self.assertEqual(self.ask(e, 0x029A), [])       # it used to fall through to default_ask
        self.assertEqual(e.select_reply(0x029A, b""), (None, "silent"))

    def test_unset_drops_override_and_silence(self):
        e = self.emu()
        e.ctl_command("reply 0209 05")
        self.assertEqual(e.ctl_command("unset 0209"), "ok")
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("00 02"))])
        e.ctl_command("silent 029a")
        self.assertEqual(e.ctl_command("unset 029a"), "ok")
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.assertEqual(e.ctl_command("unset 0211"), "ok")              # nothing set: still fine
        self.assertEqual((e.overrides, e.silent), ({}, set()))

    def test_set_hooks_run_for_silenced_and_overridden_opcodes(self):
        e = self.emu()
        e.ctl_command("silent 0105")
        self.assertEqual(self.ask(e, 0x0105, hx("02 00")), [])
        self.assertEqual(e.state["user_mode"], 1)
        e.ctl_command("reply 0197 aa")
        self.assertEqual(self.ask(e, 0x0197, hx("09")), [(0x8197, hx("aa"))])
        self.assertEqual(e.state["language"], 9)

    def test_overrides_outlive_a_rules_reload(self):
        e = self.emu()
        e.ctl_command("reply 029a 01")
        e.ctl_command("silent 0211")
        self.write_rules(dict(RULES, replies={"029a": "02"}))
        e.poll_rules()
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\x01")])
        self.assertEqual(self.ask(e, 0x0211), [])


class RulesReloadTest(EmuCase):
    def count(self, text):
        return self.log_text().count(text)

    def test_initial_values_exist_before_any_load(self):
        r = Rules(os.path.join(self.run_dir, "absent.json"), log=lambda m: None)
        self.assertEqual((r.replies, r.periodic, r.default_ask, r.set_with_reply), ({}, [], None, set()))
        self.assertEqual(r.reply_for(0x0211, b""), (None, "none"))

    def test_unchanged_file_is_not_read_again(self):
        e = self.emu()
        for _ in range(20):
            e.poll_rules()
        self.assertEqual(self.count("rules loaded:"), 1)
        self.assertEqual([m["name"] for m in self.trace() if m["name"] == "rules-loaded"], ["rules-loaded"])

    def test_malformed_file_is_reported_once_and_old_rules_stay(self):
        e = self.emu()
        self.write_rules('{"replies": {"029a": "00"')    # cut off
        for _ in range(20):
            e.poll_rules()
        self.assertEqual(self.count("rules NOT loaded"), 1)
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} !! rules NOT loaded")
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.assertEqual(self.ask(e, 0x0211), [(0x8211, bytes(64))])
        self.assertEqual(self.ask(e, 0x0116, b"\x01"), [(0x8116, b"\x01")])
        self.assertEqual(len(e.rules.periodic), 1)
        self.touch_rules()                              # changed again, still bad: said once more
        for _ in range(5):
            e.poll_rules()
        self.assertEqual(self.count("rules NOT loaded"), 2)

    def test_corrected_file_is_loaded(self):
        e = self.emu()
        self.write_rules("not json")
        e.poll_rules()
        self.write_rules({"replies": {"029a": "01 02"}, "default_ask": "aa", "set_with_reply": ["0113"]})
        e.poll_rules()
        self.assertEqual(self.count("rules loaded:"), 2)
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, hx("e1 42"))])     # 01 02 with the ignition written in
        self.assertEqual(self.ask(e, 0x0211), [(0x8211, hx("aa"))])
        self.assertEqual(self.ask(e, 0x0113, b"\x07"), [(0x8113, b"\x07")])
        self.assertEqual(self.ask(e, 0x0116, b"\x07"), [])
        self.assertEqual(e.rules.periodic, [])

    def test_a_file_with_one_bad_value_replaces_nothing(self):
        e = self.emu()
        for bad in (dict(RULES, default_ask="aa", replies={"029a": "zz"}),          # bad hex
                    dict(RULES, default_ask="aa", set_with_reply=["01xx"]),          # bad opcode
                    dict(RULES, default_ask="aa", periodic=[{"op": "8390"}]),         # no interval
                    dict(RULES, default_ask="aa", replies={"029a": "00" * 256}),     # longer than a frame
                    dict(RULES, replies={"029a": "aa"}, default_ask="0"),             # odd number of digits
                    dict(RULES, default_ask=5),
                    [1, 2, 3]):
            self.write_rules(bad)
            self.assertIs(e.rules.load(), False, bad)
            self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
            self.assertEqual(self.ask(e, 0x0211), [(0x8211, bytes(64))])
            self.assertEqual(e.rules.set_with_reply, {0x0101, 0x0105, 0x0116, 0x0601})
            self.assertEqual(len(e.rules.periodic), 1)

    def test_missing_file_is_reported_once(self):
        e = self.emu()
        os.unlink(self.rules_path)
        for _ in range(10):
            e.poll_rules()
        self.assertEqual(self.count("rules NOT loaded"), 1)
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.write_rules(dict(RULES, replies={"029a": "01"}))
        e.poll_rules()
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\x01")])

    def test_load_says_what_happened(self):
        r = Rules(self.rules_path, log=lambda m: None)
        self.assertIs(r.load(), True)
        self.assertIs(r.load(), None)
        self.write_rules("{")
        self.assertIs(r.load(), False)
        self.assertIs(r.load(), None)


class StateTest(EmuCase):
    def test_default_state_file_is_in_the_run_directory(self):
        e = self.emu()
        self.assertEqual(e.state_path, os.path.join(self.run_dir, "mcu_state.json"))
        self.ask(e, 0x0105, hx("02 00"))
        with open(os.path.join(self.run_dir, "mcu_state.json")) as f:
            self.assertEqual(json.load(f), {"user_mode": 1, "language": None})

    def test_upm_reset_sets_user_mode_and_it_persists(self):
        path = os.path.join(self.run_dir, "elsewhere", "memory.json")
        os.mkdir(os.path.dirname(path))
        e = self.emu(state_path=path)
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("00 02"))])
        self.assertEqual(self.ask(e, 0x0105, hx("01 00")), [(0x8105, hx("01 00"))])     # not the confirmation
        self.assertEqual(self.ask(e, 0x0105), [(0x8105, b"\x00")])
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.ask(e, 0x0105, hx("02 00")), [(0x8105, hx("02 00"))])
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("01 02"))])
        with open(path) as f:
            self.assertEqual(json.load(f), {"user_mode": 1, "language": None})
        self.assertEqual(os.listdir(os.path.dirname(path)), ["memory.json"])         # no temporary file left
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "mcu_state.json")))
        again = self.emu(state_path=path)               # the next start of the emulator
        self.assertEqual(self.ask(again, 0x0209), [(0x8209, hx("01 02"))])

    def test_language_is_stored_and_comes_back_in_the_boot_info(self):
        path = os.path.join(self.run_dir, "memory.json")
        e = self.emu(state_path=path)
        self.assertEqual(self.ask(e, 0x0197, hx("07")), [])
        want = bytearray(hx(TEMPLATE))
        want[26] = 7                                     # byte 9 is not the language (a car's says so)
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, bytes(want))])
        self.assertEqual(self.ask(e, 0x0197), [])        # no payload: nothing to store
        self.assertEqual(e.state["language"], 7)
        again = self.emu(state_path=path)
        got = self.ask(again, 0x0201)[0][1]
        self.assertEqual((got[9], got[26], len(got)), (hx(TEMPLATE)[9], 7, 35))
        self.assertEqual(got, bytes(want))

    def test_can_type_is_in_byte_32(self):
        for can_type, byte in ((0, 0x00), (1, 0x40), (2, 0x80), (3, 0xC0)):
            e = self.emu(can_type=can_type)
            got = self.ask(e, 0x0201)[0][1]
            self.assertEqual(got[32], byte)
            self.assertEqual(got[:32] + got[33:], hx(TEMPLATE)[:32] + hx(TEMPLATE)[33:])

    def test_can_type_keeps_the_other_bits_of_byte_32(self):
        t = bytearray(hx(TEMPLATE))
        t[32] = 0xD5
        self.write_rules(dict(RULES, replies={"0201": t.hex()}))
        self.assertEqual(self.ask(self.emu(can_type=2), 0x0201)[0][1][32], 0x95)
        self.assertEqual(self.ask(self.emu(can_type=0), 0x0201)[0][1][32], 0x15)

    def test_short_template_is_sent_as_it_is(self):
        self.write_rules(dict(RULES, replies={"0201": "01 02 03"}))
        e = self.emu(can_type=3)
        self.ask(e, 0x0197, hx("07"))
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, hx("01 02 03"))])

    def test_state_is_written_to_a_temporary_file_and_renamed(self):
        path = os.path.join(self.run_dir, "memory.json")
        e = self.emu(state_path=path)
        self.ask(e, 0x0197, hx("07"))
        with open(path) as f:
            before = f.read()
        with mock.patch("os.replace", side_effect=OSError("no rename")) as r:
            self.ask(e, 0x0105, hx("02 00"))
            r.assert_called_once_with(path + ".tmp", path)
        with open(path) as f:
            self.assertEqual(f.read(), before)          # the old file, complete: nothing is written in place
        with open(path + ".tmp") as f:
            self.assertEqual(json.load(f), {"user_mode": 1, "language": 7})
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} !! state NOT saved")
        self.ask(e, 0x0197, hx("08"))                   # the next save goes through
        with open(path) as f:
            self.assertEqual(json.load(f), {"user_mode": 1, "language": 8})
        self.assertEqual(os.listdir(self.run_dir).count("memory.json.tmp"), 0)

    def test_unusable_state_file_starts_factory_fresh_and_is_moved_aside(self):
        path = os.path.join(self.run_dir, "memory.json")
        for content in ('{"user_mode": 1, "language": 10', "[1, 2]"):         # cut off; not an object
            with open(path, "w") as f:
                f.write(content)
            e = self.emu(state_path=path)
            e.ctl_command("quiet")
            self.assertEqual(e.state, {"user_mode": 0, "language": None})
            self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("00 02"))])
            self.assertFalse(os.path.exists(path))
            self.ask(e, 0x0197, hx("07"))               # the first save must not take what can be repaired by hand
            with open(path) as f:
                self.assertEqual(json.load(f), {"user_mode": 0, "language": 7})
            with open(path + ".unusable") as f:
                self.assertEqual(f.read(), content)
            self.assertRegex(e.stdout.getvalue(), r"(?m)^\s*\d+\.\d{3} !! state file \S+ not usable \(.*\) - kept as "
                             + re.escape(path + ".unusable"))                # in the terminal, through start.sh
        self.assertEqual(self.log_text().count("not usable"), 2)

    def test_unusable_state_file_that_cannot_be_moved_aside(self):
        path = os.path.join(self.run_dir, "memory.json")
        with open(path, "w") as f:
            f.write("{ cut off")
        with mock.patch("os.replace", side_effect=OSError("no rename")):
            e = self.emu(state_path=path)
        self.assertEqual(e.state, {"user_mode": 0, "language": None})
        self.assertRegex(self.log_text(), r"!! state file \S+ not usable \(.*\) - could not be moved aside \(no rename\)")

    def test_missing_state_file_is_a_factory_fresh_mcu_without_a_complaint(self):
        e = self.emu(state_path=os.path.join(self.run_dir, "memory.json"))
        self.assertEqual(e.state, {"user_mode": 0, "language": None})
        self.assertNotIn("!!", self.log_text())
        self.assertEqual(sorted(os.listdir(self.run_dir)), ["mcu.log", "mcu.trace.jsonl", "rules.json"])

    def test_state_that_cannot_be_saved_does_not_stop_the_emulator(self):
        e = self.emu(state_path=os.path.join(self.run_dir, "no-such-dir", "memory.json"))
        self.assertEqual(self.ask(e, 0x0105, hx("02 00")), [(0x8105, hx("02 00"))])
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("01 02"))])
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} !! state NOT saved")

    def test_command_line(self):
        seen = {}

        def serve(emu):
            seen.update(vars(emu))
        state = os.path.join(self.run_dir, "s.json")
        with mock.patch.object(Emulator, "serve", serve), mock.patch("sys.stdout", io.StringIO()):
            mcu_emu.main(["--run", self.run_dir, "--rules", self.rules_path, "--state", state,
                          "--no-reset", "--can-type", "2"])
            self.assertEqual((seen["state_path"], seen["no_reset"], seen["can_type"], seen["rules"].path),
                             (state, True, 2, self.rules_path))
            self.assertEqual((seen["power"], seen["rules"].car), (0x2F, None))
            mcu_emu.main(["--run", self.run_dir, "--ignition", "off", "--car", "/x/car.json"])
            self.assertEqual((seen["power"], seen["rules"].car), (0x00, "/x/car.json"))
            mcu_emu.main(["--run", self.run_dir, "--ignition", "on"])
            self.assertEqual(seen["power"], 0x2F)
            mcu_emu.main(["--run", self.run_dir])
            self.assertEqual((seen["state_path"], seen["no_reset"], seen["can_type"], seen["rules"].path),
                             (os.path.join(self.run_dir, "mcu_state.json"), False, 0, SHIPPED_RULES))
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
                mcu_emu.main(["--run", self.run_dir, "--ignition", "1"])
            self.assertEqual(seen["sock_path"], os.path.join(self.run_dir, "micom.sock"))
            self.assertEqual(seen["ctl_path"], os.path.join(self.run_dir, "mcu-ctl.sock"))
            self.assertEqual(seen["qmp_path"], os.path.join(self.run_dir, "qmp.sock"))
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
                mcu_emu.main(["--run", self.run_dir, "--can-type", "4"])


class ResetTest(EmuCase):
    def test_no_reset_logs_and_does_not_touch_qmp(self):
        e = self.emu(no_reset=True)
        listener = socket.socket(socket.AF_UNIX)         # a monitor socket that must stay untouched
        self.addCleanup(listener.close)
        listener.bind(e.qmp_path)
        listener.listen(1)
        listener.settimeout(0.05)
        with mock.patch.object(mcu_emu, "qmp_reset") as q:
            self.assertEqual(self.ask(e, 0x01AA, hx("00")), [])
            q.assert_not_called()
        self.assertEqual(self.ask(e, 0x01AA, hx("06")), [])              # the real function this time
        with self.assertRaises(socket.timeout):
            listener.accept()
        log = self.log_text()
        self.assertIn("reset requested (the compositor (Weston) exited - /etc/weston-crash.sh) - suppressed (--no-reset)", log)
        self.assertIn("reset requested (a kernel panic record was found - /etc/pstore-reboot.sh) - suppressed", log)
        self.assertNotIn("VM reset", log)
        self.assertEqual(e.boot, 1)
        marks = [m for m in self.trace() if m["dir"] == "mark" and m["name"].startswith("reset")]
        self.assertEqual([(m["name"], m["suppressed"]) for m in marks], [("reset-requested", True)] * 2)

    def test_reset_goes_through_qmp_and_starts_a_new_boot(self):
        e = self.emu()
        e.overrides[0x01AA] = b"\x00"                   # the reset path comes first: never answered
        with mock.patch.object(mcu_emu, "qmp_reset") as q:
            self.assertEqual(self.ask(e, 0x01AA, hx("00")), [])
            q.assert_called_once_with(e.qmp_path)
        self.assertEqual(e.boot, 2)
        self.assertIn("VM reset through QMP", self.log_text())
        marks = [(m["name"], m["boot"]) for m in self.trace() if m["dir"] == "mark"]
        self.assertEqual(marks[-2:], [("reset-requested", 1), ("reset-done", 2)])
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])    # still on the wire afterwards
        self.assertEqual(self.trace()[-1]["boot"], 2)

    def test_failed_reset_is_tried_once_more_then_given_up_with_a_marked_line(self):
        e = self.emu()                                  # no monitor socket in the run directory
        e.ctl_command("quiet")
        self.assertEqual(self.ask(e, 0x01AA, hx("00")), [])
        self.assertIn("reset not done yet (QMP: ", self.log_text())
        self.assertNotIn("!!", self.log_text())
        e.tick()                                        # the next pass of the main loop
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} !! reset NOT done \(QMP: .*No such file")
        self.assertIn("!! reset NOT done", e.stdout.getvalue())          # start.sh greps the emulator's stdout
        with mock.patch.object(mcu_emu, "qmp_reset") as q:
            e.tick()                                    # given up: not tried a third time
            q.assert_not_called()
        self.assertEqual(e.boot, 1)
        self.assertNotIn("reset-done", [m.get("name") for m in self.trace()])
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])    # and the emulator goes on

    def test_reset_that_fails_once_is_done_on_the_next_pass(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset", side_effect=[TimeoutError("timed out"), None]) as q:
            self.ask(e, 0x01AA, hx("00"))               # the monitor is held by another tool
            self.assertEqual((e.boot, q.call_count), (1, 1))
            e.tick()
            self.assertEqual((e.boot, q.call_count), (2, 2))
            e.tick()
            self.assertEqual(q.call_count, 2)
        self.assertNotIn("!!", self.log_text())
        marks = [(m["name"], m["boot"]) for m in self.trace() if m["dir"] == "mark"]
        self.assertEqual(marks[-2:], [("reset-requested", 1), ("reset-done", 2)])

    def test_pending_retry_is_not_carried_over_to_the_next_connection(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset", side_effect=OSError("busy")) as q:
            self.ask(e, 0x01AA, hx("00"))
            e.detach()                                  # the VM went away before the second try
            e.tick()
            e.attach(e.uart)
            e.tick()
            self.assertEqual(q.call_count, 1)

    def test_what_was_received_before_the_reset_belongs_to_the_old_boot(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset"):
            e.feed(frame(0x01AA, hx("00")) + frame(0x0191, hx("01")) + frame(0x029A) + frame(0x029A)[:3])
        self.assertEqual(e.uart.take(), [(0x829A, b"\xff" * 12)])
        self.assertIn("dropped 3 bytes received before the reset: aa 02 9a", self.log_text())
        # the half frame is gone: it would have taken the new boot's first frames for its payload
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, hx(TEMPLATE))])
        short = [(r["boot"], r["dir"], r.get("op", r["name"])) for r in self.trace()]
        self.assertEqual(short[short.index((1, "rx", "01aa")):], [
            (1, "rx", "01aa"), (1, "mark", "reset-requested"),
            (1, "rx", "0191"), (1, "rx", "029a"), (1, "tx", "829a"),
            (2, "mark", "reset-done"),
            (2, "rx", "0201"), (2, "tx", "8201")])

    def test_two_reset_requests_in_one_read(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset") as q:
            e.feed(frame(0x01AA, hx("00")) + frame(0x01AA, hx("00")) + frame(0x0191, hx("01")))
            self.assertEqual(q.call_count, 2)
        self.assertEqual(e.boot, 3)
        short = [(r["boot"], r["dir"], r.get("op", r["name"])) for r in self.trace()]
        self.assertEqual(short[-4:], [(1, "mark", "reset-requested"), (1, "rx", "0191"),
                                      (2, "mark", "reset-done"), (3, "mark", "reset-done")])

    def test_half_a_frame_is_kept_when_the_vm_was_not_reset(self):
        f = frame(0x029A)
        for e in (self.emu(no_reset=True), self.emu()):                  # suppressed; failed (no monitor socket)
            e.feed(frame(0x01AA, hx("00")) + f[:3])
            e.feed(f[3:])
            self.assertEqual(e.uart.take(), [(0x829A, b"\xff" * 12)])
            self.assertEqual(e.boot, 1)
        self.assertNotIn("dropped", self.log_text())

    def test_unknown_reason_and_missing_reason_byte(self):
        e = self.emu(no_reset=True)
        self.ask(e, 0x01AA, hx("42"))
        self.ask(e, 0x01AA)
        self.assertEqual(self.log_text().count("reset requested (reason byte not known)"), 2)

    def test_restart_loop_line_after_three_requests(self):
        e = self.emu(no_reset=True)
        self.ask(e, 0x01AA, hx("00"))
        self.now += 20
        self.ask(e, 0x01AA, hx("00"))
        self.assertNotIn("RESTART LOOP", self.log_text())
        self.now += 20
        self.ask(e, 0x01AA, hx("00"))
        log = self.log_text()
        self.assertRegex(log, r"(?m)^\s*\d+\.\d{3} !! RESTART LOOP: the firmware asked for a reset 3 times within 90 s "
                              r"\(the compositor \(Weston\) exited")
        self.assertEqual(len(re.findall(r"(?m)^\s*\d+\.\d{3} !! ", log)), 2)        # the line and its advice
        self.assertIn("!! RESTART LOOP", e.stdout.getvalue())            # start.sh greps the emulator's stdout

    def test_no_restart_loop_line_for_requests_far_apart(self):
        e = self.emu(no_reset=True)
        for _ in range(5):
            self.ask(e, 0x01AA, hx("00"))
            self.now += 60
        self.assertNotIn("RESTART LOOP", self.log_text())


class QmpTest(unittest.TestCase):
    """qmp_reset against a stand-in monitor on a unix socket."""

    def setUp(self):
        self.dir = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "qmp.sock")
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(self.path)
        self.listener.listen(1)
        self.listener.settimeout(5)
        self.got = []

    def monitor(self, script):
        """Serve one connection: script is a list of lines to send, None meaning "read one command"."""
        def run():
            c, _ = self.listener.accept()
            with c, c.makefile("rw") as f:
                for step in script:
                    if step is None:
                        self.got.append(json.loads(f.readline())["execute"])
                    elif step == "hang":
                        self.release.wait(5)
                    else:
                        f.write(json.dumps(step) + "\n"); f.flush()
        self.release = threading.Event()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(self.release.set)

    def test_reset(self):
        self.monitor([{"QMP": {"version": {}}}, None, {"return": {}}, None,
                      {"event": "RESET", "data": {}}, {"return": {}}])
        mcu_emu.qmp_reset(self.path)
        self.assertEqual(self.got, ["qmp_capabilities", "system_reset"])

    def test_silent_monitor_times_out(self):
        for script in ([ "hang" ], [{"QMP": {}}, None, "hang"], [{"QMP": {}}, None, {"return": {}}, None, "hang"]):
            self.monitor(script)
            t = time.monotonic()
            with self.assertRaises(OSError):
                mcu_emu.qmp_reset(self.path, timeout=0.2)
            self.assertLess(time.monotonic() - t, 2)
            self.release.set()

    def test_default_timeout_is_two_seconds(self):
        self.assertEqual(mcu_emu.qmp_reset.__defaults__, (2.0,))

    def test_error_answer_and_closed_socket_raise(self):
        self.monitor([{"QMP": {}}, None, {"error": {"class": "GenericError", "desc": "no"}}])
        with self.assertRaises(RuntimeError):
            mcu_emu.qmp_reset(self.path)
        self.monitor([{"QMP": {}}, None])
        with self.assertRaises(ConnectionError):
            mcu_emu.qmp_reset(self.path)

    def test_no_socket_raises(self):
        with self.assertRaises(OSError):
            mcu_emu.qmp_reset(os.path.join(self.dir, "absent.sock"))


class ControlTest(EmuCase):
    def test_send(self):
        e = self.emu(connect=False)
        self.assertEqual(e.ctl_command("send 8340 2f 00"), "not connected")
        e.attach(e.uart)
        self.assertEqual(e.ctl_command("send 8340 2f 00"), "ok")                # the power condition it has: no state changes
        self.assertEqual(e.ctl_command("send 8371 1101 00"), "ok")       # digits may be grouped freely
        self.assertEqual(e.ctl_command("send 8390"), "ok")
        self.assertEqual(e.uart.take(), [(0x8340, hx("2f 00")), (0x8371, hx("11 01 00")), (0x8390, b"")])
        self.assertRegex(self.log_text(), r"MCU->HU 8340 sent {31}\[  2\] 2f 00\n")

    def test_send_that_fails_says_so(self):
        e = self.emu()
        e.uart.fail = True
        self.assertRegex(e.ctl_command("send 8340 20 00"), r"^error: ")
        self.assertIn("send failed", self.log_text())

    def test_malformed_input_is_an_error_line(self):
        e = self.emu()
        for line in ("send", "reply", "silent", "noreply", "unset",                    # missing argument
                     "send zz", "send 12345", "send 0x8340 00", "send -1", "reply 02 01 zz",
                     "send 8340 2", "send 8340 zz", "reply 0201 0g", "reply 0201 1",  # bad hex
                     "send 8340 " + "00" * 256, "reply 0201 " + "00" * 256,          # longer than a frame
                     "silent zz", "noreply 0201 00", "unset 0201 0209", "silent 02011",
                     "", "   "):
            answer = e.ctl_command(line)
            self.assertRegex(answer, r"^error: \S", line)
            self.assertNotIn("\n", answer)
        self.assertEqual((e.overrides, e.silent, e.uart.take()), ({}, set(), []))

    def test_reset_request_cannot_be_overridden_or_silenced(self):
        e = self.emu()
        for line in ("reply 01aa 00", "reply 1AA", "silent 01aa", "noreply 01aa"):
            self.assertRegex(e.ctl_command(line), r"^error: 01aa ", line)       # not "ok" for what does nothing
        self.assertEqual((e.overrides, e.silent), ({}, set()))
        self.assertEqual(e.ctl_command("unset 01aa"), "ok")

    def test_reply_and_event_opcodes_cannot_be_overridden_or_silenced(self):
        e = self.emu()                                  # 8209 is how the log shows the reply to 0209
        for line in ("reply 8209 00", "silent 8209", "noreply 8209", "reply ffff 00", "silent 8390", "reply 8000"):
            self.assertRegex(e.ctl_command(line), r"^error: [0-9a-f]{4} has bit 15 set", line)
        self.assertRegex(e.ctl_command("reply 8209 00"), r"^error: 8209 .* is 0209\)$")   # names the opcode to use
        self.assertEqual((e.overrides, e.silent), ({}, set()))
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("00 02"))])
        self.assertEqual(e.ctl_command("unset 8209"), "ok")
        self.assertEqual(e.ctl_command("send 8209 00"), "ok")            # sending them is what send is for
        self.assertEqual(e.ctl_command("reply 7fff 00"), "ok")

    def test_answers_are_ascii(self):
        e = self.emu()
        self.ask(e, 0x0211)
        for line in ("send \u00e9\u20ac", "reply 0201 \u00e9\u00e9", "silent \u00e9", "\u00e9", "stats", "placeholders",
                     "state", "send", None):
            self.assertTrue(e.ctl_command(line).isascii(), line)

    def test_unknown_command(self):
        e = self.emu()
        for line in ("frobnicate", "STATS", "stat", "reply0201", "help me"):
            self.assertEqual(e.ctl_command(line), "unknown command", line)

    def test_never_raises(self):
        e = self.emu()
        for line in ("\x00\xff", "send \ud800", "reply 0201 " + "é" * 10, "send " * 1000, "state x y", "stats 1",
                     "quiet now", "\n\nsend\n", "placeholders -v"):
            self.assertIsInstance(e.ctl_command(line), str)
        self.assertRegex(e.ctl_command(None), r"^error: ")               # not even for a caller's mistake

    def test_stats(self):
        e = self.emu(no_reset=True)
        self.assertEqual(e.ctl_command("stats"), "(no requests yet)")
        for _ in range(3):
            self.ask(e, 0x029A)
        self.ask(e, 0x0211)
        e.ctl_command("reply 0211 01")
        self.ask(e, 0x0211)
        e.ctl_command("silent 0211")
        self.ask(e, 0x0211)
        self.ask(e, 0x0209)
        self.ask(e, 0x0116, b"\x01")
        self.ask(e, 0x0400, b"\x01")
        self.ask(e, 0x01AA, b"\x00")
        e.names = {0x029A: "AskEtcCarInformationRead"}
        self.assertEqual(e.ctl_command("stats").split("\n"), [
            f"0116 {'':<34} 1  echo=1",
            f"01aa {'':<34} 1  reset=1",
            f"0209 {'':<34} 1  dynamic=1",
            f"0211 {'':<34} 3  override=1 default_ask=1 silent=1",
            f"029a {'AskEtcCarInformationRead':<34} 3  rule=3",
            f"0400 {'':<34} 1  none=1"])

    def test_placeholders_most_frequent_first(self):
        e = self.emu()
        self.assertEqual(e.ctl_command("placeholders"), "(no placeholder answers yet)")
        self.ask(e, 0x029A)                             # rule, dynamic, none: not placeholders
        self.ask(e, 0x0209)
        self.ask(e, 0x0400)
        self.assertEqual(e.ctl_command("placeholders"), "(no placeholder answers yet)")
        for op, n in ((0x0203, 2), (0x0289, 5), (0x0116, 3), (0x0211, 2)):
            for _ in range(n):
                self.ask(e, op, b"\x01")
        e.ctl_command("reply 0211 01")                  # an override is no placeholder: 0211 stays at 2
        self.ask(e, 0x0211)
        e.names = {}
        self.assertEqual(e.ctl_command("placeholders").split("\n"), [
            f"0289 {'':<34} 5  default_ask=5",
            f"0116 {'':<34} 3  echo=3",
            f"0203 {'':<34} 2  default_ask=2",
            f"0211 {'':<34} 2  default_ask=2"])

    def test_state(self):
        e = self.emu(connect=False)
        answer = e.ctl_command("state")
        self.assertNotIn("\n", answer)
        self.assertEqual(json.loads(answer), {"state": {"user_mode": 0, "language": None}, "boot": 0, "connected": False,
                                              "state_file": os.path.join(self.run_dir, "mcu_state.json"),
                                              "ignition": True})
        e.attach(e.uart)
        self.ask(e, 0x0105, hx("02 00"))
        self.ask(e, 0x0197, hx("0a"))
        j = json.loads(e.ctl_command("state"))
        self.assertEqual((j["state"], j["boot"], j["connected"]), ({"user_mode": 1, "language": 10}, 1, True))
        e.detach()
        e.attach(e.uart)
        j = json.loads(e.ctl_command("state"))
        self.assertEqual((j["boot"], j["connected"]), (2, True))

    def test_quiet_and_verbose(self):
        e = self.emu()
        self.ask(e, 0x029A)
        self.assertIn("HU->MCU 029a", e.stdout.getvalue())
        self.assertEqual(e.ctl_command("quiet"), "ok")
        before = e.stdout.getvalue()
        self.ask(e, 0x0211)
        self.assertEqual(e.stdout.getvalue(), before)
        self.assertIn("HU->MCU 0211", self.log_text())                   # the file is always written
        self.assertEqual(e.ctl_command("verbose"), "ok")
        self.ask(e, 0x0212)
        self.assertIn("HU->MCU 0212", e.stdout.getvalue())

    def test_quiet_does_not_hide_the_marked_lines(self):
        e = self.emu()
        e.ctl_command("quiet")
        self.write_rules("{")
        e.poll_rules()
        self.ask(e, 0x029A)
        out = e.stdout.getvalue()
        self.assertRegex(out, r"(?m)^\s*\d+\.\d{3} !! rules NOT loaded")   # start.sh shows "!!" lines from stdout
        self.assertNotIn("HU->MCU", out)
        self.assertEqual(out.count("\n"), 2)            # "rules loaded" from before, and the marked line

    def test_docstring_lists_every_command(self):
        for cmd in ("send <op>", "reply <op>", "silent <op>", "noreply <op>", "unset <op>", "stats", "placeholders",
                    "state", "quiet", "verbose"):
            self.assertIn(cmd, mcu_emu.__doc__)


class LogAndTraceTest(EmuCase):
    def session(self):
        e = self.emu(connect=False)
        e.names = {0x029A: "AskEtcCarInformationRead", 0x0191: "SetETCBootComplete", 0x8390: "ihu.NotifyETCCarIFStatusEvent"}
        e.attach(e.uart)
        self.ask(e, 0x029A)
        self.ask(e, 0x0191, hx("01"))
        self.ask(e, 0x0211, hx("0a 0b"))
        e.ctl_command("reply 0209 05")
        self.ask(e, 0x0209)
        e.ctl_command("silent 0266")
        self.ask(e, 0x0266)
        e.ctl_command("send 8340 2f")
        self.now += 30
        e.tick()
        with mock.patch.object(mcu_emu, "qmp_reset"):
            self.ask(e, 0x01AA, hx("00"))
        self.ask(e, 0x0116, hx("01"))
        e.detach()
        e.attach(e.uart)
        self.ask(e, 0x0201)
        return e

    def test_text_log_line_shapes(self):
        e = self.session()
        log = self.log_text()
        for line in (f"HU->MCU 029a {'AskEtcCarInformationRead':<34} [  0] ",
                     f"MCU->HU 829a {'reply:rule':<34} [ 12] ff ff ff ff ff ff ff ff ff ff ff ff",
                     f"HU->MCU 0191 {'SetETCBootComplete':<34} [  1] 01",
                     f"HU->MCU 0211 {'':<34} [  2] 0a 0b",
                     f"MCU->HU 8211 {'reply:default_ask':<34} [ 64] " + " ".join(["00"] * 64),
                     f"MCU->HU 8209 {'reply:override':<34} [  1] 05",
                     f"MCU->HU 8340 {'sent':<34} [  1] 2f",
                     f"MCU->HU 8390 {'periodic':<34} [  2] 14 01",
                     f"MCU->HU 8116 {'reply:echo':<34} [  1] 01",
                     f"MCU->HU 8201 {'reply:dynamic':<34} [ 35] " + TEMPLATE):
            self.assertRegex(log, r"(?m)^ *\d+\.\d{3} " + re.escape(line) + "$")
        self.assertNotIn("MCU->HU 8266", log)
        self.assertNotIn("MCU->HU 81aa", log)
        self.assertEqual(e.stdout.getvalue(), log)      # stdout (run/mcu.out) carries the same lines

    def test_trace_lines_are_json_with_the_documented_fields(self):
        self.session()
        with open(os.path.join(self.run_dir, "mcu.trace.jsonl")) as f:
            lines = f.read().split("\n")
        self.assertEqual(lines[-1], "")
        recs = [json.loads(line) for line in lines[:-1]]                 # every line on its own
        for r in recs:
            self.assertIsInstance(r, dict)
            self.assertIsInstance(r["t"], float)
            self.assertIsInstance(r["boot"], int)
            self.assertIn(r["dir"], ("rx", "tx", "mark"))
            if r["dir"] == "mark":
                self.assertIsInstance(r["name"], str)
                continue
            self.assertEqual(set(r), {"t", "boot", "dir", "op", "name", "len", "data"} | ({"tag", "src"} if r["dir"] == "tx" else set()))
            self.assertRegex(r["op"], r"^[0-9a-f]{4}$")
            self.assertRegex(r["data"], r"^([0-9a-f]{2})*$")
            self.assertEqual(r["len"], len(r["data"]) // 2)
            self.assertIsInstance(r["name"], str)
            if r["dir"] == "tx":
                self.assertIn(r["tag"], ("reply", "event", "periodic", "sent"))
                self.assertIn(r["src"], mcu_emu.SOURCES if r["tag"] == "reply" else (None,))
        self.assertEqual([r["t"] for r in recs], sorted(r["t"] for r in recs))

    def test_trace_content(self):
        self.session()
        recs = self.trace()
        short = [(r["boot"], r["dir"], r.get("op", r["name"]), r.get("src", r.get("tag"))) for r in recs]
        self.assertEqual(short, [
            (0, "mark", "emulator-start", None),
            (0, "mark", "rules-loaded", None),
            (1, "mark", "connected", None),
            (1, "rx", "029a", None), (1, "tx", "829a", "rule"),
            (1, "rx", "0191", None),
            (1, "rx", "0211", None), (1, "tx", "8211", "default_ask"),
            (1, "rx", "0209", None), (1, "tx", "8209", "override"),
            (1, "rx", "0266", None),
            (1, "tx", "8340", None),
            (1, "tx", "8390", None),
            (1, "rx", "01aa", None),
            (1, "mark", "reset-requested", None),
            (2, "mark", "reset-done", None),
            (2, "rx", "0116", None), (2, "tx", "8116", "echo"),
            (2, "mark", "disconnected", None),
            (3, "mark", "connected", None),
            (3, "rx", "0201", None), (3, "tx", "8201", "dynamic")])
        by_op = {(r["dir"], r["op"]): r for r in recs if "op" in r}
        self.assertEqual(by_op["rx", "0211"], {"t": float(NOW), "boot": 1, "dir": "rx", "op": "0211", "name": "",
                                               "len": 2, "data": "0a0b"})
        self.assertEqual(by_op["tx", "829a"], {"t": float(NOW), "boot": 1, "dir": "tx", "op": "829a",
                                               "name": "AskEtcCarInformationRead", "len": 12, "data": "ff" * 12,
                                               "tag": "reply", "src": "rule"})
        self.assertEqual((by_op["tx", "8340"]["tag"], by_op["tx", "8340"]["src"]), ("sent", None))
        self.assertEqual((by_op["tx", "8390"]["tag"], by_op["tx", "8390"]["name"]), ("periodic", "ihu.NotifyETCCarIFStatusEvent"))
        marks = {r["name"]: r for r in recs if r["dir"] == "mark"}
        self.assertEqual(marks["reset-requested"]["reason"], mcu_emu.RESET_REASONS[0])
        self.assertIs(marks["reset-requested"]["suppressed"], False)
        self.assertEqual((marks["rules-loaded"]["replies"], marks["rules-loaded"]["periodic"]), (2, 1))

    def test_new_connection_starts_with_an_empty_buffer(self):
        e = self.emu()
        e.feed(frame(0x029A)[:3])                       # half a frame, then QEMU is stopped and started again
        e.detach()
        e.attach(e.uart)
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, hx(TEMPLATE))])

    def test_trace_is_appended_by_the_next_emulator(self):
        self.emu().close()
        self.emu()
        self.assertEqual([r["name"] for r in self.trace() if r["name"] == "emulator-start"], ["emulator-start"] * 2)

    def test_opcode_names_come_from_the_table(self):
        names = mcu_emu.load_names()
        self.assertEqual(names[0x0201], "AskSysBootinfo")
        self.assertEqual(mcu_emu.load_names(os.path.join(self.run_dir, "absent.json")), {})


class ServeTest(EmuCase):
    """The main loop on real sockets: the test is the VM's end of the UART."""

    def ctl(self, line):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(5)
        with s:
            s.connect(os.path.join(self.run_dir, "mcu-ctl.sock"))
            s.sendall(line.encode())
            return s.recv(65536).decode()

    def read_frames(self, sock, n):
        p, got = FrameParser(), []
        while len(got) < n:
            d = sock.recv(4096)
            self.assertTrue(d, "the emulator closed the UART")
            got += p.feed(d)
        return got

    def test_connect_answer_control_and_reconnect(self):
        uart = socket.socket(socket.AF_UNIX)
        self.addCleanup(uart.close)
        uart.bind(os.path.join(self.run_dir, "micom.sock"))
        uart.listen(1)
        uart.settimeout(5)
        e = Emulator(self.run_dir, self.rules_path, out=None)
        self.addCleanup(e.close)
        t = threading.Thread(target=e.serve, daemon=True)
        t.start()

        def stop():
            e.stop = True
            t.join(5)
        self.addCleanup(stop)
        c, _ = uart.accept()
        c.settimeout(5)
        c.sendall(hx("00 ff") + frame(0x029A) + frame(0x0105, hx("02 00"))[:3])
        self.assertEqual(self.read_frames(c, 1), [(0x829A, b"\xff" * 12)])
        c.sendall(frame(0x0105, hx("02 00"))[3:])
        self.assertEqual(self.read_frames(c, 1), [(0x8105, hx("02 00"))])
        self.assertEqual(self.ctl("send 8340 2f"), "ok\n")
        self.assertEqual(self.read_frames(c, 1), [(0x8340, hx("2f"))])
        self.assertEqual(self.ctl("reply 0209 07"), "ok\n")
        c.sendall(frame(0x0209))
        self.assertEqual(self.read_frames(c, 1), [(0x8209, b"\x07")])
        self.assertEqual(self.ctl("reply 0209 zz")[:6], "error:")
        j = json.loads(self.ctl("state"))
        self.assertEqual((j["boot"], j["connected"], j["state"]["user_mode"]), (1, True, 1))
        c.close()                                       # the VM goes away and comes back
        c, _ = uart.accept()
        c.settimeout(5)
        c.sendall(frame(0x029A))
        self.assertEqual(self.read_frames(c, 1), [(0x829A, b"\xff" * 12)])      # after 8340 2f: all three on
        self.assertEqual(json.loads(self.ctl("state"))["boot"], 2)
        stop()
        self.assertFalse(t.is_alive())
        c.close()
        names = [r["name"] for r in self.trace() if r["dir"] == "mark"]
        self.assertEqual(names, ["emulator-start", "rules-loaded", "connected", "disconnected", "connected", "disconnected"])


@unittest.skipUnless(shutil.which("bash") and shutil.which("python3"), "bash and python3 are needed")
class McuctlTest(unittest.TestCase):
    """tools/mcuctl.sh against a stand-in control socket."""

    def setUp(self):
        self.dir = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.bin = os.path.join(self.dir, "bin")
        os.mkdir(self.bin)
        with open(os.path.join(self.bin, "sudo"), "w") as f:     # runs its arguments, asks for nothing
            f.write('#!/bin/sh\nexec "$@"\n')
        os.chmod(os.path.join(self.bin, "sudo"), 0o755)
        self.env = dict(os.environ, RUN=self.dir, PATH=self.bin + os.pathsep + os.environ.get("PATH", ""),
                        PYTHONDONTWRITEBYTECODE="1")
        self.asked = []

    def serve(self, answer):
        """One connection to <RUN>/mcu-ctl.sock, answered with answer(line) (bytes or str)."""
        path = os.path.join(self.dir, "mcu-ctl.sock")
        if os.path.exists(path):
            os.unlink(path)
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(path)
        listener.listen(1)
        listener.settimeout(5)

        def run():
            with listener:
                c, _ = listener.accept()
                with c:
                    c.settimeout(5)
                    line = c.recv(65536).decode()
                    self.asked.append(line)
                    a = answer(line)
                    c.sendall(a if isinstance(a, bytes) else a.encode())
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)

    def mcuctl(self, *args):
        r = subprocess.run(["bash", MCUCTL, *args], env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=30)
        return r.returncode, r.stdout, r.stderr

    def test_answer_is_printed(self):
        self.serve(lambda line: "ok\n")
        self.assertEqual(self.mcuctl("send", "8340", "20 00"), (0, "ok\n", ""))
        self.assertEqual(self.asked, ["send 8340 20 00"])
        self.serve(lambda line: "0201 AskSysBootinfo  3  dynamic=3\n029a x  1  rule=1\n")
        self.assertEqual(self.mcuctl("stats"), (0, "0201 AskSysBootinfo  3  dynamic=3\n029a x  1  rule=1\n", ""))

    def test_no_socket(self):
        rc, out, err = self.mcuctl("stats")
        self.assertEqual((rc, out), (1, ""))
        self.assertRegex(err, r"^mcuctl: no emulator on \S+/mcu-ctl\.sock \(.*\)\n$")
        self.assertEqual(err.count("\n"), 1)

    def test_socket_nobody_listens_on(self):
        s = socket.socket(socket.AF_UNIX)
        s.bind(os.path.join(self.dir, "mcu-ctl.sock"))
        s.close()                                       # the file of an emulator that is gone
        rc, out, err = self.mcuctl("stats")
        self.assertEqual((rc, out, err.count("\n")), (1, "", 1))
        self.assertIn("mcuctl: no emulator on", err)

    def test_rejected_commands(self):
        for answer in ("error: opcode is not 1-4 hex digits: 'zz'\n", "unknown command\n", "not connected\n"):
            self.serve(lambda line, a=answer: a)
            rc, out, err = self.mcuctl("anything", "zz")
            self.assertEqual((rc, out, err), (1, "", answer), answer)

    def test_empty_answer(self):
        for answer in ("", "\n", "  \n"):
            self.serve(lambda line, a=answer: a)
            rc, out, err = self.mcuctl("stats")
            self.assertEqual((rc, out, err), (1, "", "mcuctl: no answer from the emulator\n"), repr(answer))

    def test_no_command_prints_the_usage(self):
        rc, out, err = self.mcuctl()
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("mcuctl.sh stats | placeholders | state | send <op>", err)
        for cmd in ("reply <op>", "silent <op>", "noreply <op>", "unset <op>", "quiet", "verbose"):
            self.assertIn(cmd, err)

    def test_with_the_emulators_own_answers(self):
        """The wrapper's exit status for what the emulator really answers."""
        run = os.path.join(self.dir, "run")
        os.mkdir(run)
        rules = os.path.join(run, "rules.json")
        with open(rules, "w") as f:
            json.dump(RULES, f)
        e = Emulator(run, rules, out=None)
        self.addCleanup(e.close)
        for args, rc, out in ((("stats",), 0, "(no requests yet)\n"), (("placeholders",), 0, "(no placeholder answers yet)\n"),
                              (("reply", "0209", "01 02"), 0, "ok\n"), (("silent", "0209"), 0, "ok\n"),
                              (("unset", "0209"), 0, "ok\n"), (("quiet",), 0, "ok\n"),
                              (("send", "8340", "20 00"), 1, ""), (("reply", "0209", "zz"), 1, ""),
                              (("reply", "8209", "00"), 1, ""), (("silent", "01aa"), 1, ""),
                              (("silent",), 1, ""), (("frobnicate",), 1, "")):
            self.serve(lambda line: e.ctl_command(line.strip()) + "\n")
            got = self.mcuctl(*args)
            self.assertEqual(got[:2], (rc, out), args)
            self.assertEqual(got[2] != "", rc == 1, args)


class ScanEventsTest(unittest.TestCase):
    """mcu/scan_events.py against a stand-in control socket.  There is no unit, so its calls into the
    guest fail at once and only the conversation with the emulator is looked at.  (The test takes
    the 1.5 s the script gives dbus-monitor to start.)"""

    def setUp(self):
        self.dir = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.asked = []

    def serve(self, answer):
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(os.path.join(self.dir, "mcu-ctl.sock"))
        listener.listen(4)
        listener.settimeout(0.1)
        done = threading.Event()

        def run():
            with listener:
                while not done.is_set():
                    try:
                        c, _ = listener.accept()
                    except socket.timeout:
                        continue
                    with c:
                        c.settimeout(5)
                        line = c.recv(65536).decode()
                        self.asked.append(line)
                        c.sendall(answer(line).encode())
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(done.set)

    def scan(self, *args):
        env = dict(os.environ, RUN=self.dir, PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run([sys.executable, "-B", SCAN_EVENTS, *args], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout, r.stderr

    def test_stops_with_the_reason_when_a_frame_is_not_sent_and_ends_quiet(self):
        self.serve(lambda line: "not connected\n" if line.startswith("send") else "ok\n")
        rc, out, err = self.scan("8310", "8312")
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err, "scan_events: stopped at 8310, the emulator answered: not connected\n")
        self.assertEqual(self.asked, ["quiet", "send 8310 8310" + "00" * 14, "verbose"])


# --- the knowledge base (mcu/protocol.json) as the base of the replies -----------------------------
SHIPPED_PROTOCOL = os.path.join(ROOT, "mcu", "protocol.json")
# In the shape of mcu/protocol.json, with values of its own.  RULES above has 029a and 0201 too.
PROTOCOL = {
    "_comment": "keys with an underscore are notes",
    "requests": {
        "_029a": "a note, not an item",
        "029a": {"status": "inferred", "reply": "01 02 03", "evidence": "made up for the tests"},
        "0212": {"status": "inferred", "reply": "aa bb", "evidence": "made up for the tests", "_todo": "a note"},
        "0211": {"status": "placeholder", "evidence": "made up for the tests",
                 "fields": [{"at": 0, "what": "a mode", "status": "established"}]},
    },
    "events": {"8390": {"status": "inferred", "what": "ignition", "evidence": "made up for the tests"}},
}


def without_replies(rules, *keep):
    """The rules with only these opcodes left under "replies"."""
    return dict(rules, replies={k: v for k, v in rules["replies"].items() if k in keep})


class ProtocolCase(EmuCase):
    """EmuCase with a knowledge base next to the rules file."""

    def setUp(self):
        super().setUp()
        self.protocol_path = os.path.join(self.run_dir, "protocol.json")
        self.write_protocol(PROTOCOL)

    def write_protocol(self, content):
        with open(self.protocol_path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        self.touch_protocol()

    def touch_protocol(self):
        self.stamp += 1
        t = (1_700_000_000 + self.stamp) * 10**9
        os.utime(self.protocol_path, ns=(t, t))

    def emu(self, connect=True, **kw):
        kw.setdefault("protocol_path", self.protocol_path)
        return super().emu(connect, **kw)

    def count(self, text):
        return self.log_text().count(text)


class ProtocolRulesTest(ProtocolCase):
    def test_knowledge_base_is_the_base_and_rules_json_goes_on_top(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])    # in both: rules.json wins
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("aa bb"))])     # in the knowledge base only
        self.assertEqual(e.select_reply(0x0212, b""), (hx("aa bb"), "rule"))
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, hx(TEMPLATE))])    # in rules.json only
        self.assertEqual(self.ask(e, 0x0211), [(0x8211, bytes(64))])       # an item without "reply" changes nothing
        self.assertEqual(e.select_reply(0x0211, b"")[1], "default_ask")
        self.assertEqual(e.rules.base_replies, {0x029A: hx("01 02 03"), 0x0212: hx("aa bb")})
        self.assertEqual(sorted(e.rules.own_replies), [0x0201, 0x029A])
        self.assertEqual(sorted(e.rules.replies), [0x0201, 0x0212, 0x029A])

    def test_reply_that_rules_json_does_not_have_comes_from_the_knowledge_base(self):
        self.write_rules(without_replies(RULES, "0201"))
        e = self.emu()
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, hx("e1 42 03"))])
        self.assertEqual(e.select_reply(0x029A, b""), (hx("e1 42 03"), "rule"))
        self.assertRegex(self.log_text(), rf"MCU->HU 829a {'reply:rule':<34} \[  3\] e1 42 03\n")

    def test_bootinfo_template_from_the_knowledge_base(self):
        self.write_rules(without_replies(RULES))
        self.write_protocol({"requests": {"0201": {"status": "inferred", "reply": TEMPLATE, "evidence": "x",
                                                   "computed": "language and CAN type are written into it"}}})
        e = self.emu(can_type=2)
        self.ask(e, 0x0197, hx("07"))
        want = bytearray(hx(TEMPLATE))
        want[26] = 7
        want[32] = 0x80
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, bytes(want))])
        self.assertEqual(e.select_reply(0x0201, b"")[1], "dynamic")
        self.write_protocol({"requests": {}})           # and without a template anywhere: no reply
        e.poll_rules()
        self.assertEqual(self.ask(e, 0x0201), [])

    def test_override_and_silence_come_before_the_knowledge_base(self):
        e = self.emu()
        e.ctl_command("reply 0212 05")
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, b"\x05")])
        e.ctl_command("silent 0212")
        self.assertEqual(self.ask(e, 0x0212), [])
        e.ctl_command("unset 0212")
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("aa bb"))])

    def test_loaded_line_says_how_many_replies_came_from_each_file(self):
        e = self.emu()
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} rules loaded: 3 replies \(protocol\.json: 2, "
                                          r"rules\.json: 2 on top\), 1 periodic, default_ask=64 bytes$")
        mark = [m for m in self.trace() if m["name"] == "rules-loaded"]
        self.assertEqual([(m["replies"], m["periodic"]) for m in mark], [(3, 1)])
        self.assertNotIn("!!", self.log_text())
        self.assertEqual(e.stdout.getvalue().count("\n"), 1)

    def test_without_a_knowledge_base_everything_is_as_before(self):
        e = self.emu(protocol_path=None)
        self.assertIs(e.rules.protocol, None)
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} rules loaded: 2 replies, 1 periodic, default_ask=64 bytes$")
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, bytes(64))])
        self.assertEqual((e.rules.base_replies, e.rules.replies), ({}, e.rules.own_replies))
        os.unlink(self.protocol_path)                   # not looked at: nothing to report
        e.poll_rules()
        self.assertNotIn("protocol", self.log_text())
        plain = Emulator(os.path.join(self.run_dir), self.rules_path, out=None)     # the default is "none"
        self.addCleanup(plain.close)
        self.assertIs(plain.rules.protocol, None)

    def test_both_files_are_watched(self):
        e = self.emu()
        for _ in range(20):
            e.poll_rules()
        self.assertEqual(self.count("rules loaded:"), 1)
        self.write_protocol({"requests": {"0212": {"status": "inferred", "reply": "cc", "evidence": "x"}}})
        for _ in range(20):
            e.poll_rules()
        self.assertEqual(self.count("rules loaded:"), 2)
        self.assertIn("rules loaded: 3 replies (protocol.json: 1, rules.json: 2 on top)", self.log_text())
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("cc"))])
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.write_rules(without_replies(RULES, "0201"))
        for _ in range(20):
            e.poll_rules()
        self.assertEqual(self.count("rules loaded:"), 3)
        self.assertIn("rules loaded: 2 replies (protocol.json: 1, rules.json: 1 on top)", self.log_text())
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, bytes(64))])       # in neither file any more
        self.assertEqual([m["replies"] for m in self.trace() if m["name"] == "rules-loaded"], [3, 3, 2])
        self.assertNotIn("!!", self.log_text())

    def test_periodic_events_are_not_started_again_by_a_change_of_the_knowledge_base(self):
        e = self.emu()
        self.now += 19.9
        self.write_protocol({"requests": {}})
        e.poll_rules()
        e.tick()
        self.assertEqual(e.uart.take(), [])
        self.now += 0.2
        e.tick()
        self.assertEqual(e.uart.take(), [(0x8390, hx("14 01"))])

    def test_unusable_knowledge_base_is_reported_once_and_what_was_loaded_stays(self):
        e = self.emu()
        e.ctl_command("quiet")
        self.write_protocol('{"requests": {"0212": {"status": "inferred"')      # cut off
        for _ in range(20):
            e.poll_rules()
        self.assertEqual(self.count("protocol NOT loaded"), 1)
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} !! protocol NOT loaded \(not JSON .*\) - "
                                          r"the replies loaded from it before stay in force$")
        self.assertIn("!! protocol NOT loaded", e.stdout.getvalue())        # start.sh shows "!!" lines from stdout
        self.assertEqual(self.count("rules loaded:"), 1)
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("aa bb"))])
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.touch_protocol()                           # changed again, still bad: said once more
        for _ in range(5):
            e.poll_rules()
        self.assertEqual(self.count("protocol NOT loaded"), 2)
        self.write_protocol(PROTOCOL)                   # corrected
        e.poll_rules()
        self.assertEqual((self.count("protocol NOT loaded"), self.count("rules loaded:")), (2, 2))

    def test_what_is_wrong_with_the_knowledge_base_is_in_the_line(self):
        e = self.emu()
        bad = {"requests": {"0212": {"status": "known", "reply": "zz", "evidence": "x"}}}
        self.write_protocol(bad)
        self.assertIs(e.rules.load(), False)
        line = [x for x in self.log_text().split("\n") if "protocol NOT loaded" in x]
        self.assertEqual(len(line), 1)                  # one line, whatever the number of problems
        self.assertIn('requests 0212: status "known" is not one of established, inferred, placeholder; '
                      "requests 0212: the reply is not lower-case hex bytes", line[0])
        self.assertNotIn("more", line[0])
        bad["requests"].update({f"022{n}": {"status": "known", "evidence": "x"} for n in range(10)})    # 12 problems
        self.write_protocol(bad)
        self.assertIs(e.rules.load(), False)
        line = [x for x in self.log_text().split("\n") if "protocol NOT loaded" in x]
        self.assertEqual(len(line), 2)
        self.assertEqual(line[1].count("; requests"), 2)
        self.assertIn("; and 9 more, python3 mcu/protocol.py check lists them) - the replies", line[1])
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("aa bb"))])

    def test_a_knowledge_base_with_one_bad_item_replaces_nothing(self):
        e = self.emu()
        for bad in ({"requests": {"0212": {"status": "inferred", "reply": "cc", "evidence": "x"},
                                  "0213": {"status": "inferred", "reply": "00" * 2, "evidence": "x"}}},   # no blanks
                    {"requests": {"0212": {"status": "inferred", "reply": "cc", "evidence": "x"}}, "replies": {}},
                    {"requests": {"0212": {"status": "inferred", "reply": "cc"}}},                         # no evidence
                    {"requests": {"212": {"status": "inferred", "reply": "cc", "evidence": "x"}}},
                    [1, 2, 3]):
            self.write_protocol(bad)
            self.assertIs(e.rules.load(), False, bad)
            self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("aa bb"))])
            self.assertEqual(e.rules.base_replies, {0x029A: hx("01 02 03"), 0x0212: hx("aa bb")})

    def test_missing_knowledge_base_is_reported_once(self):
        e = self.emu()
        os.unlink(self.protocol_path)
        for _ in range(10):
            e.poll_rules()
        self.assertEqual(self.count("protocol NOT loaded"), 1)
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} !! protocol NOT loaded \(\S+/protocol\.json is missing\) - ")
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("aa bb"))])
        self.write_protocol({"requests": {"0212": {"status": "inferred", "reply": "cc", "evidence": "x"}}})
        e.poll_rules()
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("cc"))])

    def test_knowledge_base_that_is_missing_from_the_start(self):
        os.unlink(self.protocol_path)
        e = self.emu()
        self.assertEqual(self.count("protocol NOT loaded"), 1)
        self.assertIn("rules loaded: 2 replies (protocol.json: 0, rules.json: 2 on top)", self.log_text())
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, bytes(64))])
        self.assertEqual([m["name"] for m in self.trace() if m["name"] == "rules-loaded"], ["rules-loaded"])

    def test_each_file_is_loaded_while_the_other_one_cannot_be_used(self):
        e = self.emu()
        self.write_protocol("not json")
        self.write_rules(dict(RULES, replies={"0201": TEMPLATE}, default_ask="aa"))
        self.assertIs(e.rules.load(), True)             # the rules are in force, on the base from before
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, hx("e1 42 03"))])
        self.assertEqual(self.ask(e, 0x0211), [(0x8211, hx("aa"))])
        self.write_rules("not json")
        self.write_protocol({"requests": {"0212": {"status": "inferred", "reply": "cc", "evidence": "x"}}})
        self.assertIs(e.rules.load(), True)             # the new base, under the rules from before
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("cc"))])
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, hx("aa"))])        # default_ask: gone from the base
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, hx(TEMPLATE))])
        self.assertEqual((self.count("protocol NOT loaded"), self.count("rules NOT loaded")), (1, 1))

    def test_load_says_what_happened(self):
        r = Rules(self.rules_path, log=lambda m: None, protocol=self.protocol_path)
        self.assertIs(r.load(), True)
        self.assertIs(r.load(), None)
        self.write_protocol("{")
        self.assertIs(r.load(), False)
        self.assertIs(r.load(), None)
        self.write_rules("{")
        self.assertIs(r.load(), False)
        self.write_protocol(PROTOCOL)
        self.assertIs(r.load(), True)
        self.write_rules("{")
        self.write_protocol("{")
        self.assertIs(r.load(), False)
        self.assertEqual((sorted(r.replies), len(r.periodic)), ([0x0201, 0x0212, 0x029A], 1))

    def test_command_line(self):
        seen = {}

        def serve(emu):
            seen.update(vars(emu))
        with mock.patch.object(Emulator, "serve", serve), mock.patch("sys.stdout", io.StringIO()):
            mcu_emu.main(["--run", self.run_dir])
            self.assertEqual((seen["rules"].path, seen["rules"].protocol), (SHIPPED_RULES, SHIPPED_PROTOCOL))
            mcu_emu.main(["--run", self.run_dir, "--rules", self.rules_path, "--protocol", self.protocol_path])
            self.assertEqual((seen["rules"].path, seen["rules"].protocol), (self.rules_path, self.protocol_path))
            mcu_emu.main(["--run", self.run_dir, "--protocol", ""])
            self.assertIs(seen["rules"].protocol, None)

    def test_docstring_names_the_file_and_the_switch(self):
        for text in ("protocol.json", "--protocol FILE", "python3 mcu/protocol.py"):
            self.assertIn(text, mcu_emu.__doc__)


class ShippedProtocolTest(EmuCase):
    """mcu/protocol.json and mcu/rules.json as they are in the tree: where a reply is kept must not
    change a single reply on the wire."""

    def rules_with_the_known_replies(self):
        """A rules.json as it was before the knowledge base: the two replies in it."""
        with open(SHIPPED_RULES) as f:
            j = json.load(f)
        with open(SHIPPED_PROTOCOL) as f:
            j["replies"] = {k: v["reply"] for k, v in json.load(f)["requests"].items()
                            if not k.startswith("_") and "reply" in v}
        self.write_rules(j)
        return self.rules_path

    def emulator(self, name, rules, can_type, protocol_path):
        run = os.path.join(self.run_dir, name)
        os.mkdir(run)
        e = Emulator(run, rules, no_reset=True, can_type=can_type, out=None, clock=self.clock, protocol_path=protocol_path)
        self.addCleanup(e.close)
        e.poll_rules()
        e.uart = Conn()
        e.attach(e.uart)
        return e

    def same_on_the_wire(self, rules_alone, rules_with_protocol):
        for can_type in (0, 2):
            alone = self.emulator(f"alone{can_type}", rules_alone, can_type, None)
            both = self.emulator(f"both{can_type}", rules_with_protocol, can_type, SHIPPED_PROTOCOL)
            for data in (b"", hx("02 00"), hx("07 08 09")):
                for op in list(range(0x0100, 0x0900)) + [0x0201, 0x0209, 0x0000, 0x9999]:
                    want = self.ask(alone, op, data)
                    self.assertEqual(self.ask(both, op, data), want, f"{op:04x} {data.hex()} can_type={can_type}")
                    self.assertEqual(both.select_reply(op, data)[1], alone.select_reply(op, data)[1], f"{op:04x}")
            self.assertEqual(both.state, alone.state)
            self.assertEqual(both.stats, alone.stats)
            with open(os.path.join(both.run, "mcu.log")) as f:
                self.assertEqual(f.read().count("NOT loaded"), 0)
            self.assertEqual(self.ask(alone, 0x0201)[0][1][32], can_type << 6)     # the sweep did reach the boot info

    def test_same_replies_as_when_rules_json_carried_them(self):
        self.same_on_the_wire(self.rules_with_the_known_replies(), SHIPPED_RULES)

    def test_same_replies_when_both_files_carry_them(self):
        old = self.rules_with_the_known_replies()
        self.same_on_the_wire(old, old)

    def test_known_replies_are_in_the_knowledge_base_only(self):
        with open(SHIPPED_RULES) as f:
            rules = {k: v for k, v in json.load(f)["replies"].items() if not k.startswith("_")}
        with open(SHIPPED_PROTOCOL) as f:
            base = {k: v["reply"] for k, v in json.load(f)["requests"].items() if not k.startswith("_") and "reply" in v}
        self.assertEqual(sorted(set(rules) & set(base)), [])      # a reply is kept in one place
        self.assertEqual(sorted(base), ["0201", "029a"])
        self.assertEqual(base["0201"], TEMPLATE)
        self.assertEqual(rules, {})                               # rules.json ships without overrides

    def test_shipped_files_load_together(self):
        said = []
        r = Rules(SHIPPED_RULES, log=said.append, protocol=SHIPPED_PROTOCOL)
        self.assertIs(r.load(), True)
        self.assertEqual(len(said), 1)
        self.assertRegex(said[0], r"^rules loaded: \d+ replies \(protocol\.json: \d+, rules\.json: \d+ on top\), ")
        self.assertEqual(r.replies[0x0201], hx(TEMPLATE))
        self.assertEqual(r.replies[0x029A], hx("eb 54 00 0f 08 15"))


class ScriptStartTest(unittest.TestCase):
    """The emulator as start.sh runs it: a script that imports protocol.py from its own directory."""

    def test_no_bytecode_is_left_next_to_the_program(self):
        d = short_tmpdir()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        for name in ("mcu_emu.py", "protocol.py"):
            shutil.copy(os.path.join(ROOT, "mcu", name), d)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
        r = subprocess.run([sys.executable, os.path.join(d, "mcu_emu.py"), "--help"], cwd=d, env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("--protocol FILE", r.stdout)
        self.assertEqual(sorted(os.listdir(d)), ["mcu_emu.py", "protocol.py"])       # no __pycache__ (of root's, in a unit)
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import mcu_emu\n"
                            "print(sys.dont_write_bytecode, mcu_emu.protocol.__name__)", d], cwd=d, env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "False protocol\n", ""))   # the setting is back


# --- the control command "reset" -----------------------------------------------------------------
class ControlResetTest(EmuCase):
    def marks(self):
        return [(m["name"], m["boot"]) for m in self.trace() if m["dir"] == "mark" and m["name"].startswith("reset")]

    def test_reset_is_done_and_starts_a_new_boot(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset") as q:
            self.assertEqual(e.ctl_command("reset"), "ok")
            q.assert_called_once_with(e.qmp_path)
        self.assertEqual(e.boot, 2)
        self.assertEqual(self.marks(), [("reset-requested", 1), ("reset-done", 2)])
        asked = [m for m in self.trace() if m["name"] == "reset-requested"][0]
        self.assertEqual((asked["reason"], asked["suppressed"]), ("asked for on the control socket", False))
        log = self.log_text()
        self.assertRegex(log, r"(?m)^\s*\d+\.\d{3} reset requested \(asked for on the control socket\)\n"
                              r"\s*\d+\.\d{3} VM reset through QMP$")
        self.assertNotIn("!!", log)
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])    # still on the wire afterwards
        self.assertEqual(self.trace()[-1]["boot"], 2)
        self.assertEqual(json.loads(e.ctl_command("state"))["boot"], 2)

    def test_reset_is_done_with_no_reset_too(self):
        e = self.emu(no_reset=True)
        with mock.patch.object(mcu_emu, "qmp_reset") as q:
            self.assertEqual(self.ask(e, 0x01AA, hx("00")), [])           # the firmware's request: held back
            q.assert_not_called()
            self.assertEqual(e.ctl_command("reset"), "ok")
            q.assert_called_once_with(e.qmp_path)
        self.assertEqual(e.boot, 2)
        marks = [(m["name"], m.get("suppressed")) for m in self.trace() if m["name"].startswith("reset")]
        self.assertEqual(marks, [("reset-requested", True), ("reset-requested", False), ("reset-done", None)])

    def test_reset_is_not_a_request_of_the_firmware(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset"):
            for _ in range(4):                          # four within a second: no restart loop, nobody in the unit asked
                self.assertEqual(e.ctl_command("reset"), "ok")
            self.assertEqual(e.ctl_command("stats"), "(no requests yet)")
            self.assertEqual((e.stats, e.reset_times, e.boot), ({}, [], 5))
            self.ask(e, 0x01AA, hx("00"))
            self.ask(e, 0x01AA, hx("00"))               # the firmware's second request, not its sixth
        self.assertNotIn("RESTART LOOP", self.log_text())
        self.assertEqual(e.ctl_command("stats"), f"01aa {'SetETCCPUWDTReset':<34} 2  reset=2")
        self.assertEqual(e.ctl_command("placeholders"), "(no placeholder answers yet)")

    def test_reset_that_cannot_be_done_says_why(self):
        e = self.emu()                                  # no monitor socket in the run directory
        answer = e.ctl_command("reset")
        self.assertRegex(answer, r"^error: reset not done \(QMP on \S+/qmp\.sock: .*No such file.*\)$")
        self.assertTrue(answer.isascii())
        self.assertNotIn("\n", answer)
        self.assertEqual((e.boot, e.reset_retry, e.resets_done), (1, False, 0))
        self.assertEqual(self.marks(), [("reset-requested", 1)])
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} reset not done \(QMP on .*\) - not tried again")
        self.assertNotIn("!!", self.log_text())         # whoever asked was told
        with mock.patch.object(mcu_emu, "qmp_reset") as q:
            e.tick()                                    # and it is not tried behind their back
            q.assert_not_called()
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, b"\xff" * 12)])    # the emulator goes on

    def test_reasons_of_qmp_are_passed_on(self):
        e = self.emu()
        for error, text in ((RuntimeError("QMP error: {'class': 'GenericError'}"), "QMP error: {'class': 'GenericError'}"),
                            (TimeoutError("timed out"), "timed out"),
                            (ConnectionError("QMP socket closed"), "QMP socket closed"),
                            (OSError("two\nlines é"), r"two lines \xe9"),
                            (TimeoutError(), "TimeoutError")):
            with mock.patch.object(mcu_emu, "qmp_reset", side_effect=error):
                self.assertEqual(e.ctl_command("reset"), f"error: reset not done (QMP on {e.qmp_path}: {text})")
        self.assertEqual(e.boot, 1)
        self.assertEqual(self.marks(), [("reset-requested", 1)] * 5)

    def test_second_try_for_the_firmware_stays_when_the_control_reset_fails(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset", side_effect=[OSError("busy"), OSError("busy"), None]) as q:
            self.ask(e, 0x01AA, hx("00"))               # the monitor is held by another tool
            self.assertIs(e.reset_retry, True)
            self.assertRegex(e.ctl_command("reset"), r"^error: reset not done \(.*busy\)$")
            self.assertIs(e.reset_retry, True)
            e.tick()                                    # the firmware's request gets its second try
            self.assertEqual((e.boot, e.reset_retry, q.call_count), (2, False, 3))
        self.assertEqual(self.marks(), [("reset-requested", 1), ("reset-requested", 1), ("reset-done", 2)])
        self.assertNotIn("!!", self.log_text())

    def test_second_try_for_the_firmware_is_dropped_when_the_control_reset_is_done(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset", side_effect=[OSError("busy"), None]) as q:
            self.ask(e, 0x01AA, hx("00"))
            self.assertEqual(e.ctl_command("reset"), "ok")
            e.tick()                                    # the unit was reset: not once more
            e.tick()
            self.assertEqual((e.boot, e.reset_retry, q.call_count), (2, False, 2))
        self.assertEqual(self.marks(), [("reset-requested", 1), ("reset-requested", 1), ("reset-done", 2)])

    def test_retry_logic_for_the_firmware_is_as_before_after_a_control_reset(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset", side_effect=[None, TimeoutError("timed out"), None]) as q:
            self.assertEqual(e.ctl_command("reset"), "ok")
            self.ask(e, 0x01AA, hx("00"))
            self.assertEqual((e.boot, q.call_count), (2, 2))
            e.tick()
            self.assertEqual((e.boot, q.call_count), (3, 3))
            e.tick()
            self.assertEqual(q.call_count, 3)
        self.assertEqual(self.marks(), [("reset-requested", 1), ("reset-done", 2),
                                        ("reset-requested", 2), ("reset-done", 3)])

    def test_half_a_frame_from_before_the_reset_is_dropped(self):
        e = self.emu()
        e.feed(frame(0x029A)[:3])
        with mock.patch.object(mcu_emu, "qmp_reset"):
            self.assertEqual(e.ctl_command("reset"), "ok")
        self.assertIn("dropped 3 bytes received before the reset: aa 02 9a", self.log_text())
        self.assertEqual(self.ask(e, 0x0201), [(0x8201, hx(TEMPLATE))])    # the new boot's first frame is one
        e.feed(frame(0x029A)[:3])                       # and it is kept when the reset was not done
        self.assertRegex(e.ctl_command("reset"), r"^error: ")
        e.feed(frame(0x029A)[3:])
        self.assertEqual(e.uart.take(), [(0x829A, b"\xff" * 12)])

    def test_reset_without_a_unit_on_the_uart(self):
        e = self.emu(connect=False)
        self.assertRegex(e.ctl_command("reset"), r"^error: reset not done \(QMP on ")
        with mock.patch.object(mcu_emu, "qmp_reset"):
            self.assertEqual(e.ctl_command("reset"), "ok")      # QEMU is there and was reset: counted
        self.assertEqual(e.boot, 1)

    def test_reset_takes_no_argument(self):
        e = self.emu()
        with mock.patch.object(mcu_emu, "qmp_reset") as q:
            for line in ("reset now", "reset 01aa", "reset 00 00"):
                self.assertEqual(e.ctl_command(line), "error: usage: reset", line)
            for line in ("Reset", "resetnow", "reboot"):
                self.assertEqual(e.ctl_command(line), "unknown command", line)
            q.assert_not_called()
        self.assertEqual(self.marks(), [])

    def test_docstring_lists_reset(self):
        self.assertRegex(mcu_emu.__doc__, r"(?m)^    reset {5,}reset the unit through QMP now")


class ControlResetQmpTest(unittest.TestCase):
    """The command against the stand-in monitor of QmpTest, and through tools/mcuctl.sh."""

    def setUp(self):
        QmpTest.setUp(self)                             # self.dir with the monitor socket where the emulator looks for it
        rules = os.path.join(self.dir, "rules.json")
        with open(rules, "w") as f:
            json.dump(RULES, f)
        self.emu = Emulator(self.dir, rules, no_reset=True, out=None)
        self.addCleanup(self.emu.close)
        self.emu.attach(Conn())

    def test_reset_through_the_monitor(self):
        QmpTest.monitor(self, [{"QMP": {"version": {}}}, None, {"return": {}}, None,
                               {"event": "RESET", "data": {}}, {"return": {}}])
        self.assertEqual(self.emu.qmp_path, self.path)
        self.assertEqual(self.emu.ctl_command("reset"), "ok")
        self.assertEqual(self.got, ["qmp_capabilities", "system_reset"])
        self.assertEqual(self.emu.boot, 2)

    def test_error_of_the_monitor_is_the_answer(self):
        QmpTest.monitor(self, [{"QMP": {}}, None, {"return": {}}, None, {"error": {"class": "GenericError", "desc": "no"}}])
        answer = self.emu.ctl_command("reset")
        self.assertRegex(answer, r"^error: reset not done \(QMP on \S+/qmp\.sock: QMP error: .*GenericError.*\)$")
        self.assertEqual((self.got, self.emu.boot), (["qmp_capabilities", "system_reset"], 1))

    @unittest.skipUnless(shutil.which("bash") and shutil.which("python3"), "bash and python3 are needed")
    def test_through_mcuctl(self):
        """The wrapper's exit status and output for both answers."""
        qmp_dir, emu = self.dir, self.emu
        McuctlTest.setUp(self)                          # self.dir is now the wrapper's run directory
        self.listener.close()
        os.unlink(os.path.join(qmp_dir, "qmp.sock"))    # no monitor: the reset cannot be done
        McuctlTest.serve(self, lambda line: emu.ctl_command(line.strip()) + "\n")
        rc, out, err = McuctlTest.mcuctl(self, "reset")
        self.assertEqual((rc, out), (1, ""))
        self.assertRegex(err, r"^error: reset not done \(QMP on \S+/qmp\.sock: .*\)\n$")
        with mock.patch.object(mcu_emu, "qmp_reset"):
            McuctlTest.serve(self, lambda line: emu.ctl_command(line.strip()) + "\n")
            self.assertEqual(McuctlTest.mcuctl(self, "reset"), (0, "ok\n", ""))
        self.assertEqual(self.asked, ["reset", "reset"])
        self.assertEqual(emu.boot, 2)


class ControlResetServeTest(EmuCase):
    """The command through the main loop: the control socket, the UART and the monitor are sockets."""

    def test_reset_asked_for_on_the_control_socket_of_a_serving_emulator(self):
        uart = socket.socket(socket.AF_UNIX)
        self.addCleanup(uart.close)
        uart.bind(os.path.join(self.run_dir, "micom.sock"))
        uart.listen(1)
        uart.settimeout(5)
        e = Emulator(self.run_dir, self.rules_path, no_reset=True, out=None)
        self.addCleanup(e.close)
        t = threading.Thread(target=e.serve, daemon=True)
        t.start()

        def stop():
            e.stop = True
            t.join(5)
        self.addCleanup(stop)
        c, _ = uart.accept()
        self.addCleanup(c.close)
        c.settimeout(5)
        c.sendall(frame(0x029A))
        self.assertEqual(ServeTest.read_frames(self, c, 1), [(0x829A, b"\xff" * 12)])
        # no monitor yet: the answer says so, and the loop goes on
        self.assertRegex(ServeTest.ctl(self, "reset"), r"^error: reset not done \(QMP on \S+/qmp\.sock: .*\)\n$")
        c.sendall(frame(0x029A))
        self.assertEqual(ServeTest.read_frames(self, c, 1), [(0x829A, b"\xff" * 12)])
        self.path, self.got = os.path.join(self.run_dir, "qmp.sock"), []       # what QmpTest.monitor works with
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(self.path)
        self.listener.listen(1)
        self.listener.settimeout(5)
        QmpTest.monitor(self, [{"QMP": {"version": {}}}, None, {"return": {}}, None, {"return": {}}])
        self.assertEqual(ServeTest.ctl(self, "reset"), "ok\n")                 # with --no-reset in force
        self.assertEqual(self.got, ["qmp_capabilities", "system_reset"])
        c.sendall(frame(0x029A))                        # the UART connection outlives the reset, as with QEMU
        self.assertEqual(ServeTest.read_frames(self, c, 1), [(0x829A, b"\xff" * 12)])
        self.assertEqual(json.loads(ServeTest.ctl(self, "state"))["boot"], 2)
        self.assertEqual(ServeTest.ctl(self, "stats"), f"029a {'AskEtcCarInformationRead':<34} 3  rule=3\n")
        stop()
        self.assertFalse(t.is_alive())
        recs = self.trace()
        self.assertEqual([(r["name"], r["boot"]) for r in recs if r["dir"] == "mark" and r["name"].startswith("reset")],
                         [("reset-requested", 1), ("reset-requested", 1), ("reset-done", 2)])
        self.assertEqual([r["boot"] for r in recs if r["dir"] == "rx"], [1, 1, 2])


class ProtocolFileTest(ProtocolCase):
    def test_knowledge_base_that_cannot_be_opened_is_reported_once(self):
        e = self.emu()
        os.unlink(self.protocol_path)
        os.mkdir(self.protocol_path)                    # there, but not a file
        for _ in range(5):
            e.poll_rules()
        self.assertEqual(self.count("protocol NOT loaded"), 1)
        self.assertRegex(self.log_text(), r"(?m)^\s*\d+\.\d{3} !! protocol NOT loaded \(.*Is a directory.*\) - "
                                          r"the replies loaded from it before stay in force$")
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, hx("aa bb"))])

    def test_reply_in_the_knowledge_base_does_not_replace_a_computed_answer(self):
        """0209 and 0266 are computed from nothing but state, 01aa is never answered: a "reply" for
        them is not sent (as one in rules.json is not), which is why the shipped file has none."""
        self.write_protocol({"requests": {op: {"status": "inferred", "reply": "05 06", "evidence": "made up"}
                                          for op in ("0209", "0266", "01aa")}})
        e = self.emu(no_reset=True)
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("00 02"))])
        self.assertEqual(self.ask(e, 0x0266), [(0x8266, bytes([0, 126, 11, 16, 21, 14, 56]))])
        self.assertEqual(self.ask(e, 0x01AA, hx("00")), [])
        with open(SHIPPED_PROTOCOL) as f:
            shipped = json.load(f)["requests"]
        self.assertEqual([op for op in ("0209", "0266", "01aa") if "reply" in shipped[op]], [])


class ComputedRepliesTest(EmuCase):
    """What mcu_emu.py computes, against what the shipped protocol.json says about those replies."""

    def setUp(self):
        super().setUp()
        self.requests = mcu_emu.protocol.load(SHIPPED_PROTOCOL)["requests"]

    def test_fields_cover_every_byte_of_the_replies_computed_from_state(self):
        e = self.emu()
        for op in (0x0209, 0x0266):
            reply = self.ask(e, op)[0][1]
            described = set()
            for f in self.requests[f"{op:04x}"]["fields"]:
                described.update(range(f["at"], f["at"] + f.get("size", 1)))
            self.assertEqual(described, set(range(len(reply))), f"{op:04x}")
        clock = {f["at"]: f for f in self.requests["0266"]["fields"]}
        self.assertEqual(self.ask(e, 0x0266)[0][1][1:3], bytes([126, 11]))    # NOW is in November 2026
        self.assertEqual(clock[0]["status"], "inferred")                   # the 00 in front is the car's

    def test_boot_info_differs_from_the_template_only_where_the_file_says_so(self):
        self.write_rules(without_replies(RULES))        # the template comes from the knowledge base
        e = self.emu(can_type=3, protocol_path=SHIPPED_PROTOCOL)
        template = hx(self.requests["0201"]["reply"])
        self.assertEqual(self.ask(e, 0x0201)[0][1][:32], template[:32])   # nothing stored: the language of the template
        self.ask(e, 0x0197, hx("55"))
        got = self.ask(e, 0x0201)[0][1]
        self.assertEqual([i for i in range(len(template)) if got[i] != template[i]], [26, 32])
        self.assertEqual((got[26], got[32] ^ template[32]), (0x55, 0xC0))
        said = {(f["at"], f.get("mask")) for f in self.requests["0201"]["fields"]}
        self.assertLessEqual({(26, None), (32, "c0")}, said)
        for word in ("0197", "byte 26", "--can-type", "bits 7-6 of byte 32"):
            self.assertIn(word, self.requests["0201"]["computed"])


if __name__ == "__main__":
    unittest.main()


class StoreTest(EmuCase):
    """Pairs under "store" in rules.json: what a Set brought answers the pair's Ask."""

    def setUp(self):
        super().setUp()
        self.write_rules(dict(RULES, store={"_": "a note", "01a7": "02a7", "0105": "0299"}))

    def test_an_ask_is_answered_with_what_was_set(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x02A7), [(0x82A7, bytes(64))])          # nothing set yet: the placeholder
        self.assertEqual(e.select_reply(0x02A7, b"")[1], "default_ask")
        self.assertEqual(self.ask(e, 0x01A7, hx("05 06 07")), [])             # the Set itself is not answered
        self.assertEqual(self.ask(e, 0x02A7), [(0x82A7, hx("05 06 07"))])
        self.assertEqual(e.select_reply(0x02A7, b"")[1], "stored")
        self.ask(e, 0x01A7, hx("09"))
        self.assertEqual(self.ask(e, 0x02A7), [(0x82A7, hx("09"))])
        self.assertEqual(e.stats[0x02A7], {"default_ask": 1, "stored": 2})
        self.assertIn("reply:stored", self.log_text())

    def test_it_is_kept_across_a_restart_of_the_emulator(self):
        e = self.emu()
        self.ask(e, 0x01A7, hx("05 06 07"))
        e.close()
        e2 = self.emu()
        self.assertEqual(e2.state["stored"], {"02a7": "050607"})
        self.assertEqual(self.ask(e2, 0x02A7), [(0x82A7, hx("05 06 07"))])
        self.assertIn('"stored": {"02a7": "050607"}', e2.ctl_command("state"))

    def test_the_state_is_saved_when_it_changes_only(self):
        e = self.emu()
        self.ask(e, 0x01A7, hx("05"))
        self.ask(e, 0x01A7, hx("05"))
        self.ask(e, 0x01A7, hx("06"))
        self.assertEqual(self.log_text().count("state saved"), 2)

    def test_a_set_without_data_stores_nothing(self):
        e = self.emu()
        self.ask(e, 0x01A7, b"")
        self.assertNotIn("stored", e.state)
        self.assertEqual(self.ask(e, 0x02A7), [(0x82A7, bytes(64))])

    def test_override_and_silence_come_first_and_computed_replies_stay(self):
        e = self.emu()
        self.ask(e, 0x01A7, hx("05"))
        e.ctl_command("reply 02a7 aa bb")
        self.assertEqual(self.ask(e, 0x02A7), [(0x82A7, hx("aa bb"))])
        e.ctl_command("silent 02a7")
        self.assertEqual(self.ask(e, 0x02A7), [])
        e.ctl_command("unset 02a7")
        self.assertEqual(self.ask(e, 0x02A7), [(0x82A7, hx("05"))])
        # 0105 is a Set with an echo and a meaning of its own: both still hold, and the pair's Ask gets the payload
        self.assertEqual(self.ask(e, 0x0105, hx("02 00")), [(0x8105, hx("02 00"))])
        self.assertEqual(e.state["user_mode"], 1)
        self.assertEqual(self.ask(e, 0x0299), [(0x8299, hx("02 00"))])

    def test_a_pair_taken_out_of_the_rules_is_no_longer_answered_from_the_store(self):
        e = self.emu()
        self.ask(e, 0x01A7, hx("05"))
        self.write_rules(RULES)
        e.poll_rules()
        self.assertEqual(self.ask(e, 0x02A7), [(0x82A7, bytes(64))])
        self.ask(e, 0x01A7, hx("07"))                                # and nothing more is remembered
        self.assertEqual(e.state["stored"], {"02a7": "05"})

    def test_a_store_that_is_not_opcodes_is_a_rules_file_that_cannot_be_used(self):
        e = self.emu()
        self.write_rules(dict(RULES, store={"01a7": "nothex"}))
        e.poll_rules()
        self.assertIn("rules NOT loaded", self.log_text())
        self.assertEqual(e.rules.store, {0x01A7: 0x02A7, 0x0105: 0x0299})

    def test_a_state_file_with_a_damaged_store_is_like_an_empty_one(self):
        with open(os.path.join(self.run_dir, "mcu_state.json"), "w") as f:
            json.dump({"user_mode": 1, "stored": {"02a7": "zz"}}, f)
        e = self.emu()
        self.assertEqual(self.ask(e, 0x02A7), [(0x82A7, bytes(64))])
        with open(os.path.join(self.run_dir, "mcu_state.json"), "w") as f:
            json.dump({"user_mode": 1, "stored": [1, 2]}, f)
        e2 = self.emu()
        self.assertEqual(self.ask(e2, 0x02A7), [(0x82A7, bytes(64))])
        self.ask(e2, 0x01A7, hx("05"))
        self.assertEqual(e2.state["stored"], {"02a7": "05"})

    def test_shipped_rules_have_no_pair(self):
        r = Rules(SHIPPED_RULES, log=lambda m: None)
        self.assertIs(r.load(), True)
        self.assertEqual(r.store, {})


class NoteTest(EmuCase):
    def test_a_note_is_a_mark_in_the_trace_and_a_line_in_the_log(self):
        e = self.emu()
        self.assertEqual(e.ctl_command("note checkpoint home loaded"), "ok")
        self.assertEqual(e.ctl_command("note"), "error: usage: note <words...>")
        marks = [r for r in self.trace() if r["dir"] == "mark" and r["name"] == "note"]
        self.assertEqual([(m["text"], m["boot"]) for m in marks], [("checkpoint home loaded", e.boot)])
        self.assertIn("note: checkpoint home loaded", self.log_text())
        self.assertEqual(e.stats, {})                       # not a request
        e.ctl_command("note " + "x" * 500)
        self.assertEqual(len([r for r in self.trace() if r.get("name") == "note"][-1]["text"]), 200)


# --- the ignition --------------------------------------------------------------------------------
class IgnitionTest(EmuCase):
    """014f SetTmuPowerConditionRequest is how the firmware asks for the power condition; the event
    8340, one byte, is the answer.  Its IGN3 bit is what the home application's ignition follows."""
    ON, OFF = (0x8340, hx("2f")), (0x8340, hx("00"))

    STATES_ON = [(0x8390, hx(x)) for x in ("00 01", "01 01", "02 01", "14 01")]
    STATES_OFF = [(0x8390, hx(x)) for x in ("00 00", "01 00", "02 00", "14 00")]

    def test_the_request_is_told_the_power_condition(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x014F, hx("01")), [self.ON] + self.STATES_ON)    # the first time: the states too
        self.assertEqual(self.ask(e, 0x014F), [self.ON])                # whatever it carries; the states once a boot
        tx = [r for r in self.trace() if r["dir"] == "tx"]
        self.assertEqual([(r["op"], r["data"], r["tag"], r["src"]) for r in tx][:2],
                         [("8340", "2f", "event", None), ("8390", "0001", "event", None)])
        self.assertEqual(e.stats[0x014F], {"none": 2})                  # an event, not a reply to it
        self.assertRegex(self.log_text(), r"MCU->HU 8340 event {30}\[  1\] 2f\n")
        e.detach(); e.attach(e.uart)                                    # a new boot: told again
        self.assertEqual(self.ask(e, 0x014F), [self.ON] + self.STATES_ON)

    def test_switched_off_the_request_is_told_so(self):
        e = self.emu(ignition=False)
        self.assertEqual(self.ask(e, 0x014F, hx("01")), [self.OFF] + self.STATES_OFF)
        self.assertIs(json.loads(e.ctl_command("state"))["ignition"], False)

    def test_the_start_mark_says_which(self):
        self.emu()
        self.assertIs(self.trace()[0]["ignition"], True)
        os.remove(os.path.join(self.run_dir, "mcu.trace.jsonl"))
        self.emu(ignition=False)
        self.assertEqual((self.trace()[0]["name"], self.trace()[0]["ignition"]), ("emulator-start", False))

    def test_an_event_sent_by_hand_is_the_power_condition_from_then_on(self):
        e = self.emu()
        self.ask(e, 0x014F)                                             # the boot's states are told
        self.assertEqual(e.ctl_command("send 8340 00"), "ok")
        self.assertEqual(e.uart.take(), [self.OFF] + self.STATES_OFF)   # and the ones that changed follow
        self.assertEqual(self.ask(e, 0x014F, hx("01")), [self.OFF])
        e.detach(); e.attach(e.uart)                                    # and in the boots that follow
        self.assertEqual(self.ask(e, 0x014F, hx("01")), [self.OFF] + self.STATES_OFF)
        self.assertIs(json.loads(e.ctl_command("state"))["ignition"], False)
        for payload, byte, on, changed in (("20 00", "20", True, ["14 01"]), ("37", "37", True, ["00 01", "01 01", "02 01"]),
                                           ("df ff", "df", False, ["14 00"]), ("01", "01", False, ["01 00", "02 00"])):
            e.ctl_command("send 8340 " + payload)                       # the first byte; a second one is ignored
            self.assertEqual(e.uart.take(), [(0x8340, hx(payload))] + [(0x8390, hx(x)) for x in changed], payload)
            self.assertEqual(self.ask(e, 0x014F), [(0x8340, hx(byte))], payload)
            self.assertIs(e.ignition, on, payload)                      # IGN3 is the ignition

    def test_the_switch_is_what_an_emulator_starts_with(self):
        e = self.emu(ignition=False)
        e.ctl_command("send 8340 2f")
        self.assertIs(e.ignition, True)
        self.assertNotIn("ignition", e.state)                           # not the microcontroller's memory
        self.assertNotIn("power", e.state)
        self.assertIs(self.emu(ignition=False).ignition, False)

    def test_what_is_not_a_power_condition_changes_nothing(self):
        e = self.emu(ignition=False)
        for command in ("send 8340", "send 8341 20", "send 8390 20 00", "reply 029a 20 00"):
            e.ctl_command(command)
            self.assertEqual(e.power, 0x00, command)
        e = self.emu(connect=False)
        self.assertEqual(e.ctl_command("send 8340 00"), "not connected")            # nothing was reported
        self.assertEqual(e.power, 0x2F)

    def test_a_send_that_fails_changes_nothing(self):
        e = self.emu()

        class Broken:
            def sendall(self, _):
                raise OSError("gone")
        e.conn = Broken()
        self.assertRegex(e.ctl_command("send 8340 00"), r"^error: ")
        self.assertEqual(e.power, 0x2F)

    def test_a_control_reset_keeps_it(self):
        e = self.emu(ignition=True)
        e.ctl_command("send 8340 00")
        e.uart.take()
        with mock.patch.object(mcu_emu, "qmp_reset"):
            self.assertEqual(e.ctl_command("reset"), "ok")
        e.feed(b"")
        self.assertEqual(self.ask(e, 0x014F, hx("01")), [self.OFF] + self.STATES_OFF)

    def test_the_periodic_status_follows_it(self):
        status = "01 0b b4 fa 54 15 04 00 00 01 00 01 00 05 02 00"            # as a car sent it, switched on
        self.write_rules(dict(RULES, periodic=[{"op": "839a", "data": status, "every": 0.5},
                                               {"op": "8390", "data": "14 01", "every": 0.5}]))
        e = self.emu()
        self.now += 0.5
        e.tick()
        self.assertEqual(e.uart.take(), [(0x839A, hx(status)), (0x8390, hx("14 01"))])
        for power, states in (("00", "1a 14"), ("01", "9a 14"), ("20", "1a 54"), ("2f", "fa 54")):
            e.ctl_command("send 8340 " + power)
            e.uart.take()
            self.now += 0.5
            e.tick()
            got = e.uart.take()
            self.assertEqual(got[0], (0x839A, hx(status[:9] + states + status[14:])), power)    # bytes 3 and 4
            self.assertEqual(got[1], (0x8390, hx("14 01")), power)      # any other periodic event as the rule has it

    def test_the_car_information_follows_it(self):
        self.write_rules(dict(RULES, replies={"029a": "eb 54 00 0f 08 15", "0201": TEMPLATE}))
        e = self.emu()
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, hx("eb 54 00 0f 08 15"))])      # on: as the car sent it
        self.assertEqual(e.stats[0x029A], {"rule": 1})
        for power, want in (("00", "0b 14"), ("20", "0b 54"), ("01", "8b 14"), ("03", "eb 14"), ("2f", "eb 54")):
            e.ctl_command("send 8340 " + power)
            e.uart.take()
            self.assertEqual(self.ask(e, 0x029A), [(0x829A, hx(want + " 00 0f 08 15"))], power)
        e.ctl_command("send 8340 00")
        e.uart.take()
        self.assertEqual(e.ctl_command("reply 029a ff ff"), "ok")       # an override is sent as it is
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, hx("ff ff"))])
        self.write_rules(dict(RULES, replies={"029a": "ff", "0201": TEMPLATE}))
        e2 = self.emu(ignition=False)
        self.assertEqual(self.ask(e2, 0x029A), [(0x829A, hx("ff"))])    # too short to carry the states


# --- a car's replies -----------------------------------------------------------------------------
class CarFileTest(EmuCase):
    """--car FILE: what one car's microcontroller answered (tools/carlog.py profile), on top of the
    knowledge base and rules.json, and the requests it never answers."""

    def car(self, content):
        path = os.path.join(self.run_dir, "car.json")
        with open(path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        self.stamp += 1
        t = (1_700_000_000 + self.stamp) * 10**9
        os.utime(path, ns=(t, t))
        return path

    def test_replies_go_on_top_and_unanswered_requests_stay_unanswered(self):
        path = self.car({"_comment": "x", "replies": {"0211": "01 02 03", "029a": "0a 44 00 00 08 15", "_0212": "a note"},
                         "unanswered": ["0289", "028a"]})
        e = self.emu(car_path=path)
        self.assertEqual(self.ask(e, 0x0211), [(0x8211, hx("01 02 03"))])
        self.assertEqual(self.ask(e, 0x029A), [(0x829A, hx("ea 44 00 00 08 15"))])      # the car's, switched on
        self.assertEqual(self.ask(e, 0x0289, hx("01 2f 08")), [])
        self.assertEqual(self.ask(e, 0x0212), [(0x8212, bytes(64))])                    # not in the car's file
        self.assertEqual((e.stats[0x0211], e.stats[0x0289], e.stats[0x0212]),
                         ({"rule": 1}, {"none": 1}, {"default_ask": 1}))
        self.assertRegex(self.log_text(), r"rules loaded: \d+ replies \(car\.json: 2 of a car, 2 unanswered\)")
        self.assertEqual(e.ctl_command("reply 0289 aa"), "ok")           # an override still answers
        self.assertEqual(self.ask(e, 0x0289), [(0x8289, hx("aa"))])

    def test_computed_replies_stay_computed(self):
        e = self.emu(car_path=self.car({"replies": {"0209": "01 03", "0266": "00 7e 0a 1d 10 22 13"}}))
        self.assertEqual(self.ask(e, 0x0209), [(0x8209, hx("00 02"))])
        self.assertEqual(self.ask(e, 0x0266)[0][1][1:3], bytes([126, 11]))      # this year and month, not the file's

    def test_the_file_is_watched_and_a_broken_one_keeps_what_was_loaded(self):
        path = self.car({"replies": {"0211": "01"}})
        e = self.emu(car_path=path)
        self.car({"replies": {"0211": "02"}, "unanswered": ["0212"]})
        e.poll_rules()
        self.assertEqual((self.ask(e, 0x0211), self.ask(e, 0x0212)), ([(0x8211, hx("02"))], []))
        self.car("not json")
        e.poll_rules()
        self.assertEqual(self.ask(e, 0x0211), [(0x8211, hx("02"))])
        self.assertIn("!! the car's replies NOT loaded", self.log_text())
        os.remove(path)
        e.poll_rules()
        self.assertEqual(self.ask(e, 0x0211), [(0x8211, hx("02"))])
        self.assertIn("car.json is missing", self.log_text())

    def test_without_a_file_nothing_changes(self):
        e = self.emu()
        self.assertEqual(self.ask(e, 0x0289), [(0x8289, bytes(64))])
        self.assertNotIn("of a car", self.log_text())
