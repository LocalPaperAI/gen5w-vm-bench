"""Tests for tools/whatdid.py: what is new in the watched stretch, in the emulator's trace and in
the log.  Made-up lines and frames; no unit."""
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
spec = importlib.util.spec_from_file_location("whatdid", os.path.join(ROOT, "tools", "whatdid.py"))
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)

W = 10000


def line(ticks, apid, text):
    return "1 2026/11/17 08:05:00.000001 %10d 077 MANG %s %s log info V 1 [%s]" % (ticks, apid, apid, text)


def fr(t, direction, op, data="", name="", src=None):
    r = {"t": t, "boot": 1, "dir": direction, "op": op, "name": name, "len": len(data) // 2, "data": data}
    if src:
        r["src"] = src
    return r


class Frames(unittest.TestCase):
    def test_new_frames_and_frames_with_a_counter(self):
        quiet = [fr(1, "rx", "019a", "00", "SetETCCPUAliveMsg"), fr(2, "rx", "0400", "011f085185000000000000"),
                 fr(3, "tx", "8390", "1401")]
        action = [fr(11, "rx", "019a", "00"), fr(12, "tx", "8370", "180101", "can.NotifyKeyFrontPannelEvent"),
                  fr(13, "rx", "0400", "011f085186000000000000"), fr(14, "rx", "0400", "00c70800ff00e007000000"),
                  fr(15, "rx", "0211", "", "AskVolumeInfo"), fr(15.1, "tx", "8211", "00" * 64, "AskVolumeInfo", src="default_ask"),
                  fr(16, "rx", "0211", "", "AskVolumeInfo"), fr(17, "tx", "8390", "1401")]
        rows = wd.new_frames(quiet, action)
        self.assertEqual([n for _, n in rows], [1, 1, 2, 1, 1])
        text = [t for t, _ in rows]
        self.assertTrue(text[0].startswith("micom -> unit  8370 can.NotifyKeyFrontPannelEvent"))
        self.assertEqual(text[1], "unit -> car    CAN 0c7 [8] 00 ff 00 e0 07 00 00 00")
        self.assertIn("0211 AskVolumeInfo", text[2])
        self.assertIn("(made up: default_ask)", text[3])
        self.assertIn(" ...", text[3])
        self.assertEqual(text[4], "unit -> car    CAN 11f [8] 51 86 00 00 00 00 00 00  (sent before too, with other data)")

    def test_trace_window(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        p = os.path.join(d, "t.jsonl")
        with open(p, "w") as f:
            for r in (fr(5, "rx", "0211"), {"t": 6, "dir": "mark", "name": "note"}, fr(7, "tx", "8211"), fr(9, "rx", "0212")):
                f.write(json.dumps(r) + "\n")
            f.write("garbage\n")
        self.assertEqual([r["op"] for r in wd.trace_records(p, 5, 9)], ["0211", "8211"])
        self.assertEqual(wd.trace_records(os.path.join(d, "none"), 0, 9), [])


class Kinds(unittest.TestCase):
    def test_kinds_of_the_action_stretch_that_the_quiet_one_did_not_have(self):
        lines = [line(10 * W, "TICK", "alive 1"), line(12 * W, "APPH", "idle 7"),
                 line(21 * W, "TICK", "alive 2"), line(21 * W, "APPH", "key 18 pressed"), line(22 * W, "APPH", "key 18 released"),
                 line(22 * W, "APPH", "screen 5 shown"), line(23 * W, "APPH", "screen 6 shown"), line(22 * W, "AST-", "settings opened"),
                 line(40 * W, "AST-", "after the stretch"), "]"]
        got = wd.new_kinds(lines, (10 * W, 20 * W), (20 * W, 30 * W))
        self.assertEqual(got, {"APPH APPH": [("screen # shown", 2), ("key # pressed", 1), ("key # released", 1)],
                               "AST- AST-": [("settings opened", 1)]})

    def test_report(self):
        r = {"what": "tools/hwkey.sh setup", "before": 8.0, "during": 3.4,
             "frames": [("micom -> unit  8370 x", 2)], "kinds": {"APPH APP-": [("screen # shown", 2)] + [("k%d" % i, 1) for i in range(20)]}}
        text = "\n".join(wd.report(r))
        self.assertIn("8.0 s alone, then 3.4 s with: tools/hwkey.sh setup", text)
        self.assertIn("micom -> unit  8370 x  x2", text)
        self.assertIn("screen # shown  x2", text)
        self.assertIn("(9 more: result.json)", text)
        text = "\n".join(wd.report(dict(r, frames=[], kinds={})))
        self.assertIn("no frame between unit and microcontroller", text)
        self.assertIn("no log line kind", text)


class Watch(unittest.TestCase):
    def test_a_watch_from_quiet_to_result(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        run, out = os.path.join(d, "run"), os.path.join(d, "out")
        os.mkdir(run), os.mkdir(out)
        t = [1000.0]
        done = []

        def tool(run_dir, argv, timeout=120):
            name = os.path.basename(argv[0])
            if name == "guest.sh" and "cat /proc/uptime" in argv[-1]:
                return 0, "500.00 1.00\n2026/11/17 08:05:00\n"
            if name == "pull.sh":
                up0 = 500 * W
                with gzip.open(os.path.join(argv[-1], os.path.basename(argv[-2])), "wt") as f:
                    f.write("\n".join([line(up0 + 2 * W, "TICK", "alive 1"), line(up0 + 11 * W, "TICK", "alive 2"),
                                       line(up0 + 11 * W, "APPH", "key 18 pressed")]) + "\n")
            return 0, ""

        def act():
            done.append(t[0])
            with open(os.path.join(run, "mcu.trace.jsonl"), "a") as f:
                f.write(json.dumps(fr(t[0] + 0.1, "tx", "8370", "180101", "key")) + "\n")
        with open(os.path.join(run, "mcu.trace.jsonl"), "w") as f:
            f.write(json.dumps(fr(1003.0, "rx", "019a", "00", "alive")) + "\n")
        r = wd.watch(run, "a key", act, 10.0, 3.0, out, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0], tool=tool)
        self.assertEqual(done, [1010.0])
        self.assertEqual((r["before"], r["during"]), (10.0, 3.0))
        self.assertEqual([x[0][:19] for x in r["frames"]], ["micom -> unit  8370"])
        self.assertEqual(r["kinds"], {"APPH APPH": [("key # pressed", 1)]})
        self.assertTrue(os.path.exists(os.path.join(out, "result.json")))
        again = wd.analyse(out)                                   # from the kept files alone
        self.assertEqual((again["frames"], again["kinds"]), (r["frames"], r["kinds"]))


class Program(unittest.TestCase):
    def test_usage_and_no_unit(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        old = os.environ.get("RUN")
        os.environ["RUN"] = d
        try:
            for argv, want in (([], "tools/whatdid.py"), (["--"], "tools/whatdid.py"), (["--before", "x", "--", "true"], "tools/whatdid.py"),
                               (["--hand", "--", "true"], "tools/whatdid.py"), (["--", "true"], "no unit is running"),
                               (["--analyse", os.path.join(d, "none")], "!!")):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(wd.main(argv), 1, argv)
                self.assertIn(want, err.getvalue())
        finally:
            if old is None:
                del os.environ["RUN"]
            else:
                os.environ["RUN"] = old


if __name__ == "__main__":
    unittest.main()
