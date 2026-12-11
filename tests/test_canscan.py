"""Tests for tools/canscan.py: the plan of frames, putting log lines into slots, and what is read
from them.  The log lines are made up, in the shape dlt-convert prints.  No unit, no CAN."""
import contextlib
import gzip
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("canscan", os.path.join(ROOT, "tools", "canscan.py"))
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

W = 10000                                   # one second in the log's uptime unit


def line(ticks, apid, ctid, text):
    return "%d 2026/11/17 08:05:%02d.%06d %10d 077 MANG %s %s log info V 1 [%s]" % (
        ticks % 1000, ticks // W % 60, ticks % W * 100, ticks, apid, ctid, text)


def raw(ticks, data):
    return line(ticks, "AST-", "AST-", 'debugCANFrame "CAN ID: 0x55b ,Data Length: 8 Data: %s "' % data.hex(" "))


class Plan(unittest.TestCase):
    def test_bits_plan(self):
        p = cs.plan_bits(0x55B, bytes(8), slot=1.0, passes=2)
        self.assertEqual([x[0] for x in p[:15]], ["quiet"] * 15)
        self.assertEqual(p[15], ("first", 0x55B, bytes(8)))
        self.assertEqual(p[16], ("base", 0x55B, bytes(8)))
        self.assertEqual(p[17], ("byte 0 & 80", 0x55B, bytes([0x80, 0, 0, 0, 0, 0, 0, 0])))
        self.assertEqual(p[80], ("byte 7 & 01", 0x55B, bytes([0, 0, 0, 0, 0, 0, 0, 1])))
        self.assertEqual(p[81][0], "base")
        self.assertEqual(p[82], p[80])                         # the second pass runs the other way
        self.assertEqual(p[145], p[17])
        self.assertEqual([x[0] for x in p[146:]], ["quiet"] * 3)
        labels = [x[0] for x in p if x[1] is not None]
        self.assertEqual(len(labels), 1 + 2 * 65)
        self.assertEqual(len(set(labels)), 66)

    def test_base_bits_are_flipped_not_set(self):
        base = bytes.fromhex("ff00000000000001")
        p = cs.plan_bits(1, base, passes=1)
        frames = {l: d for l, i, d in p if i is not None}
        self.assertEqual(frames["byte 0 & 80"], bytes.fromhex("7f00000000000001"))
        self.assertEqual(frames["byte 7 & 01"], bytes.fromhex("ff00000000000000"))
        self.assertEqual(frames["base"], base)

    def test_a_third_pass_is_shuffled_and_the_same_every_time(self):
        a, b = cs.plan_bits(1, bytes(8), passes=3), cs.plan_bits(1, bytes(8), passes=3)
        self.assertEqual(a, b)
        third = [x[0] for x in a if x[1] is not None][1 + 2 * 65 + 1:]
        self.assertEqual(sorted(third), sorted(cs.bit_name(k) for k in range(64)))
        self.assertNotEqual(third, [cs.bit_name(k) for k in range(64)])

    def test_who_plan_and_quiet_stretch(self):
        p = cs.plan_who([0x25D, 0x55B], slot=2.0)
        self.assertEqual([x[0] for x in p], ["quiet"] * 8 + ["25d", "55b"] + ["quiet"] * 2)
        self.assertEqual(p[8], ("25d", 0x25D, bytes(range(1, 9))))
        self.assertEqual(len(cs.quiet_slots(0.1, 5.0)), 1)


class Lines(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(cs.parse(line(123456, "AST-", "AST-", "a [b] c 5")), (123456, "AST-", "AST-", "a [b] c 5"))
        self.assertEqual(cs.parse("0 2026/11/17 08:05:00.000001     5 077 MANG DAB- DAB- log  V 1 [x]"), (5, "DAB-", "DAB-", "x"))
        for bad in ("", "]", "not a line", "0 2026/11/17 08:05:00.000001 xx 077 MANG A B log info V 1 [x]"):
            self.assertIsNone(cs.parse(bad))

    def test_has_frame(self):
        d = bytes.fromhex("0000000000800000")
        self.assertTrue(cs.has_frame("Data: 00 00 00 00 00 80 00 00 ", d))
        self.assertTrue(cs.has_frame("0x00 0x00 0x00 0x00 0x00 0x80 0x00 0x00", d))
        self.assertTrue(cs.has_frame("data=0000000000800000", d))
        self.assertFalse(cs.has_frame("Data: 00 00 00 00 00 40 00 00", d))
        self.assertFalse(cs.has_frame("anything", b"\x01\x02"))


class Place(unittest.TestCase):
    PLAN = [("quiet", None, b""), ("base", 5, bytes(8)), ("byte 0 & 80", 5, bytes([0x80] + [0] * 7)),
            ("byte 0 & 40", 5, bytes([0x40] + [0] * 7)), ("quiet", None, b"")]

    def test_by_the_hosts_estimate(self):
        starts = [100 * W + i * W for i in range(5)]
        lines = [line(100 * W + 5000, "A", "B", "chatter 1"), line(101 * W + 2000, "A", "B", "got it 0"),
                 line(102 * W + 2000, "A", "B", "got it 128"), line(103 * W + 9700, "A", "B", "got it 64"),
                 line(104 * W + 100, "A", "B", "chatter 2"), line(99 * W, "A", "B", "before"), line(106 * W, "A", "B", "after"),
                 "]", "garbage"]
        slots, exact = cs.place(lines, self.PLAN, starts, W)
        self.assertEqual(exact, 0)
        self.assertEqual([[t for _, _, t in s] for s in slots],
                         [["chatter 1"], ["got it 0"], ["got it 128"], ["got it 64"], ["chatter 2"]])

    def test_the_frames_own_line_moves_the_slot_and_the_ones_after_it(self):
        starts = [100 * W + i * W for i in range(5)]             # the estimate is 0.3 s early
        late = 3000
        lines = [raw(101 * W + late, bytes(8)), line(101 * W + late + 9000, "A", "B", "late reaction to base"),
                 raw(102 * W + late, bytes([0x80] + [0] * 7)), line(102 * W + late + 100, "A", "B", "reaction 128"),
                 line(103 * W + late + 100, "A", "B", "reaction to 40 without its frame line")]
        slots, exact = cs.place(lines, self.PLAN, starts, W)
        self.assertEqual(exact, 2)
        self.assertEqual([t for _, _, t in slots[1]][-1], "late reaction to base")
        self.assertEqual([t for _, _, t in slots[2]][-1], "reaction 128")
        self.assertEqual([t for _, _, t in slots[3]], ["reaction to 40 without its frame line"])


class Analyse(unittest.TestCase):
    def scan(self, passes=2, extra=()):
        """A made-up scan of id 5 over the three bits of byte 0's top: bit 80 turns a flag on, bits
        40 and 20 are a two-bit number; a clock ticks once."""
        bits = [(0x80, "byte 0 & 80"), (0x40, "byte 0 & 40"), (0x20, "byte 0 & 20")]
        plan = [("quiet", None, b"")] * 2 + [("first", 5, bytes(8))]
        for p in range(passes):
            order = bits if p == 0 else bits[::-1]
            plan += [("base", 5, bytes(8))] + [(l, 5, bytes([m] + [0] * 7)) for m, l in order]
        plan += [("quiet", None, b"")]
        slots = []
        for i, (label, can_id, data) in enumerate(plan):
            s = [("TICK", "T", "alive %d" % i)]                  # chatter: in the quiet slots too
            if can_id is not None:
                v = data[0]
                s += [("AST-", "AST-", "frame data: %s" % data.hex(" ")), ("APPH", "APP-", "message 5 ignored, ignition off"),
                      ("AST-", "AST-", "setFlag(bool) ][ 77 ] %s" % ("true" if v & 0x80 else "false")),
                      ("AST-", "AST-", "setMode(int) ][ 78 ] %d" % ((v >> 5) & 3))]
                if label == "first":
                    s.append(("AST-", "AST-", "message 5 seen for the first time"))
            s += [x for at, x in extra if at == i]
            slots.append(s)
        return plan, slots

    def test_what_follows_the_bits(self):
        r = cs.analyse(*self.scan())
        self.assertEqual(r["passes"], 2)
        self.assertEqual(r["sent"], ["first", "base", "byte 0 & 80", "byte 0 & 40", "byte 0 & 20"])
        self.assertEqual(r["raw"], {"AST- AST-": r["sent"]})
        self.assertEqual(r["first"], [{"who": "AST- AST-", "kind": "message # seen for the first time"}])
        self.assertEqual(r["always"], [{"who": "APPH APP-", "kind": "message # ignored, ignition off"}])
        partial = {(p["kind"], tuple(p["only_with"] or ()), tuple(p["not_with"] or ())) for p in r["partial"]}
        self.assertEqual(partial, {("setFlag(bool) ][ # ] true", ("byte 0 & 80",), ()),
                                   ("setFlag(bool) ][ # ] false", (), ("byte 0 & 80",))})
        (v,) = r["varying"]
        self.assertEqual((v["who"], v["kind"], v["base"]), ("AST- AST-", "setMode(int) ][ # ] #", [(78, 0)]))
        self.assertEqual(v["with"], {"byte 0 & 40": [(78, 2)], "byte 0 & 20": [(78, 1)]})
        self.assertEqual(r["noise_kinds"], 1)

    def test_what_came_in_one_pass_only_does_not_count(self):
        plan, _ = self.scan()
        at = [i for i, p in enumerate(plan) if p[0] == "byte 0 & 40"]
        r = cs.analyse(*self.scan(extra=[(at[0], ("CLOC", "TM", "minute 17"))]))
        self.assertFalse([p for p in r["partial"] if "minute" in p["kind"]])
        r = cs.analyse(*self.scan(extra=[(at[0], ("CLOC", "TM", "door 1")), (at[1], ("CLOC", "TM", "door 1"))]))
        self.assertEqual([p["only_with"] for p in r["partial"] if "door" in p["kind"]], [["byte 0 & 40"]])

    def test_a_timer_of_the_unit_is_set_apart(self):
        plan, _ = self.scan(passes=1)
        sent = [i for i, p in enumerate(plan) if p[1] is not None]
        r = cs.analyse(*self.scan(passes=1, extra=[(i, ("WTD-", "W", "watchdog fed")) for i in sent[::2]]))
        self.assertEqual(r["regular"], [{"who": "WTD- W", "kind": "watchdog fed", "every": 2}])
        self.assertFalse([p for p in r["partial"] if "watchdog" in p["kind"]])

    def test_table_reads_like_the_result(self):
        r = cs.analyse(*self.scan())
        text = "\n".join(cs.table("head", r))
        self.assertIn("logged as it arrived by:\n  AST- AST-  (every frame)", text)
        self.assertIn("when the message first appears:\n  AST- AST-  message # seen for the first time", text)
        self.assertIn("only with byte 0 & 80", text)
        self.assertIn("not with byte 0 & 80", text)
        self.assertIn("byte 0 & 40    number 2: 0 -> 2", text)
        self.assertIn("byte 0 & 20    number 2: 0 -> 1", text)
        quiet = cs.analyse([("quiet", None, b""), ("base", 5, bytes(8)), ("byte 0 & 80", 5, bytes([0x80] + [0] * 7))],
                           [[("A", "B", "x 1")], [("A", "B", "x 2")], [("A", "B", "x 3")]])
        text = "\n".join(cs.table("head", quiet))
        self.assertIn("no application logged a frame as it arrived", text)
        self.assertIn("no line kind reacted", text)

    def test_who_table(self):
        plan = [("quiet", None, b""), ("25d", 0x25D, cs.PATTERN), ("55b", 0x55B, cs.PATTERN), ("123", 0x123, cs.PATTERN)]
        slots = [[("T", "T", "tick 1")],
                 [("T", "T", "tick 2"), ("AST-", "AST-", "frame 0x25d data " + cs.PATTERN.hex(" ")), ("AST-", "AST-", "battery 3")],
                 [("APPH", "APP-", "frame " + cs.PATTERN.hex()), ("APPH", "APP-", "ignored 4"), ("AST-", "USM", "vcms 5")],
                 [("T", "T", "tick 9")]]
        rows, text = cs.who_table(plan, slots)
        self.assertEqual(rows, [{"id": "25d", "raw": ["AST- AST-"], "reacting": 1, "who": ["AST- AST-"]},
                                {"id": "55b", "raw": ["APPH APP-"], "reacting": 2, "who": ["APPH APP-", "AST- USM"]},
                                {"id": "123", "raw": [], "reacting": 0, "who": []}])
        self.assertEqual(len(text), 4)


class FakeBus:
    def __init__(self, status="ok unit=connected relay=answered clients=1 to_unit=0 from_unit=0"):
        self.sent, self.status, self.answer = [], status, b""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def sendall(self, data):
        if data == b"?\n":
            self.answer = (self.status + "\n").encode() if self.status else b""
        else:
            self.sent.append(data.decode().strip())

    def settimeout(self, t):
        pass

    def recv(self, n):
        a, self.answer = self.answer, b""
        return a


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Run(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.clock = Clock()
        self.calls = []
        self.log = [raw(0, bytes(8))]

    def tool(self, run, argv, timeout=120):
        name = os.path.basename(argv[0])
        self.calls.append((name, argv[-1][:30]))
        self.clock.t += 0.2
        if name == "guest.sh" and "cat /proc/uptime" in argv[-1]:
            return 0, "500.00 100.00\n2026/11/17 08:05:00\n"
        if name == "guest.sh" and "dlt-convert" in argv[-1]:
            self.script = argv[-1]
            return 0, "1234\n"
        if name == "pull.sh":
            with gzip.open(os.path.join(argv[-1], os.path.basename(argv[-2])), "wt") as f:
                f.write("\n".join(self.log) + "\n")
            return 0, ""
        return 0, ""

    def test_frames_are_sent_slot_by_slot_and_the_log_is_fetched(self):
        plan = [("quiet", None, b""), ("base", 0x55B, bytes(8)), ("byte 0 & 80", 0x55B, bytes([0x80] + [0] * 7))]
        bus = FakeBus()
        lines, starts = cs.run_plan(self.d, plan, 1.0, 2, self.d, sleep=self.clock.sleep, clock=self.clock,
                                    tool=self.tool, bus=lambda run: bus)
        self.assertEqual(bus.sent, ["55b#0000000000000000"] * 2 + ["55b#8000000000000000"] * 2)
        self.assertEqual([round((b - a) / W, 1) for a, b in zip(starts, starts[1:])], [1.0, 1.0])
        self.assertGreater(starts[0], 500 * W)                   # in the unit's uptime, after the question
        self.assertEqual(lines[0], self.log[0])
        self.assertTrue(os.path.exists(os.path.join(self.d, "log.txt.gz")))
        self.assertIn("2026/11/17 08:05:00", self.script)
        self.assertEqual([c[0] for c in self.calls][-3:], ["guest.sh", "pull.sh", "guest.sh"])   # gather, copy, remove

    def test_refusals(self):
        plan = [("base", 0x55B, bytes(8))]
        for bus, want in ((lambda run: FakeBus("ok unit=connected relay=silent clients=1 to_unit=0 from_unit=0"), "no answer from the unit's relay"),
                          (lambda run: (_ for _ in ()).throw(cs.canbridge.NoBus("no CAN bus on x")), "no CAN bus")):
            with self.assertRaises(cs.Failed) as e:
                cs.run_plan(self.d, plan, 1.0, 1, self.d, sleep=self.clock.sleep, clock=self.clock, tool=self.tool, bus=bus)
            self.assertIn(want, str(e.exception))
        with self.assertRaises(cs.Failed):
            cs.uptime(self.d, clock=self.clock, tool=lambda run, argv, timeout=120: (125, ""))

    def test_collect_script_is_valid_shell_and_converts_one_file_per_call(self):
        import subprocess
        script = cs.collect_script("2026/11/17 08:05:00", 4990000, 150, "/tmp/x.gz")
        self.assertEqual(subprocess.run(["sh", "-n", "-c", script], capture_output=True).returncode, 0)
        self.assertIn('dlt-convert -a "$f"', script)
        self.assertIn("tail -n 23", script)

    def test_listened_ids(self):
        out = "7 sockets take every frame\n3 ids: 55b 517 0c7\n1 id: 0d1\n4 different ids are listened to with a filter\n"
        self.assertEqual(cs.listened_ids(self.d, tool=lambda run, argv, timeout=120: (0, out)), [0x0C7, 0x0D1, 0x517, 0x55B])
        with self.assertRaises(cs.Failed):
            cs.listened_ids(self.d, tool=lambda run, argv, timeout=120: (1, ""))


class Program(unittest.TestCase):
    def run_main(self, argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        old = os.environ.get("RUN")
        if env:
            os.environ["RUN"] = env
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                st = cs.main(argv)
        finally:
            if old is None:
                os.environ.pop("RUN", None)
            else:
                os.environ["RUN"] = old
        return st, out.getvalue(), err.getvalue()

    def test_usage(self):
        for argv in ([], ["bits"], ["bits", "55b", "66"], ["bits", "zz"], ["bits", "55b", "--base", "00"], ["frob"],
                     ["bits", "55b", "--slot", "0.1"], ["bits", "55b", "--passes", "9"], ["who", "--frob"],
                     ["bits", "55b", "--slot", "0.4", "--frames", "5"], ["--analyse", "x", "extra"]):
            st, out, err = self.run_main(argv)
            self.assertEqual(st, 1, argv)
            self.assertIn("tools/canscan.py bits", err)

    def test_no_unit(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        st, out, err = self.run_main(["bits", "55b"], env=d)
        self.assertEqual(st, 1)
        self.assertIn("no unit is running", err)

    def test_analyse_a_directory(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        plan = [("quiet", None, b""), ("first", 5, bytes(8)), ("base", 5, bytes(8)), ("byte 0 & 80", 5, bytes([0x80] + [0] * 7))]
        lines = [line(10 * W, "T", "T", "tick 1")]
        for i, (label, can_id, data) in enumerate(plan[1:], 1):
            lines += [raw((10 + i) * W + 100, data), line((10 + i) * W + 500, "AST-", "USM", "setFlag %d" % (data[0] >> 7))]
        with gzip.open(os.path.join(d, "log.txt.gz"), "wt") as f:
            f.write("\n".join(lines) + "\n")
        with open(os.path.join(d, "run.json"), "w") as f:
            json.dump({"meta": {"mode": "bits", "id": "005", "base": "00" * 8, "slot": 1.0, "frames": 3, "passes": 1},
                       "plan": [(l, i, x.hex()) for l, i, x in plan], "starts": [(10 + i) * W for i in range(4)]}, f)
        st, out, err = self.run_main(["--analyse", d])
        self.assertEqual(st, 0, err)
        self.assertIn("3 of 3 slots placed by the frame's own log line", out)
        self.assertIn("byte 0 & 80    number 1: 0 -> 1", out)
        with open(os.path.join(d, "result.json")) as f:
            self.assertEqual(json.load(f)["result"]["placed_by_frame"], 3)
        st, out, err = self.run_main(["--analyse", os.path.join(d, "nowhere")])
        self.assertEqual(st, 1)


if __name__ == "__main__":
    unittest.main()
