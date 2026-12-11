"""Tests for tools/boothealth.py: the parsing of what the unit answers, the numbers taken from the
emulator's trace, the table, and the awk programs that run in the unit (here with the host's awk,
on made-up records in the shape of the firmware's).  No unit, no sudo, no firmware."""
import datetime
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("boothealth", os.path.join(ROOT, "tools", "boothealth.py"))
bh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bh)

BOOT = datetime.datetime(2026, 11, 17, 6, 38, 38)


def dereg(app, sig, when):
    return "LWP[1148]: XXXXXXXXXX Registration::deregistration() a_nSigNum[%d] a_strName[%s] XXXXXXXXXX | (%s)%s.107 " % (
        sig, app, when.strftime("%Y-%m-%d"), when.strftime("%H:%M:%S"))


def at(seconds):
    return BOOT + datetime.timedelta(seconds=seconds)


ANSWER = "\n".join([
    "@now 1794897700", "@uptime 182", "@bootlocal 2026-11-17 06:38:38",
    "@failed", "a.service", "b.service",
    "@logdata", "/dev/mapper/log_data_enc", "                        495268     63888    401172  14% /log_data",
    "@launcher", "start | (2026-11-17)06:38:46.800", dereg("AppA", 15, at(21)), dereg("AppA", 15, at(31)),
    dereg("AppB", 11, at(40)), dereg("AppA", 15, at(121)),
    "@backtrace", "1794897530 /log_data/backtrace/AppManager_info.txt", "1794897400 /log_data/backtrace/old.txt",
    "1794897600 /log_data/backtrace/AppB/core.txt",
    "@audit",
    'type=AVC msg=audit(1794897559.909:43): lsm=SMACK fn=smack_inode_permission action=denied subject="_" object="Privileged" requested=x pid=1 comm="systemd"',
    'type=AVC msg=audit(1794897560.909:44): lsm=SMACK fn=smack_inode_permission action=denied subject="_" object="Privileged" requested=x pid=1 comm="systemd"',
    'type=AVC msg=audit(1794897561.909:45): lsm=SMACK fn=x action=denied subject="App::a" object="System" requested=rw pid=7 comm="a"',
    "@audit_total 3",
    "@dlt", "T 7805 2026/11/17 06:38:59.093357     210033 160 MANG AppL AppL log fatal V 1 [[TIMEOUT] [3 Group] AppID : 110, PID : 1439 | time 06:38:59.091]",
    "T 4193 2026/11/17 06:39:09.093189     310028 199 MANG AppL AppL log fatal V 1 [[TIMEOUT] [3 Group] AppID : 110, PID : 1930 | time 06:39:09.091]",
    "N 1000", "M 2", "C 600 ExSL ExSL", "C 399 MMUS MMUS", "C 1  ",
    "@end", ""])


def trace_file(d, records):
    p = os.path.join(d, "mcu.trace.jsonl")
    with open(p, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    return p


def boot_records(t0, complete_after=14.0):
    return [
        {"t": t0 - 1, "boot": 0, "dir": "mark", "name": "emulator-start"},
        {"t": t0, "boot": 1, "dir": "mark", "name": "connected"},
        {"t": t0 + 5, "boot": 1, "dir": "rx", "op": "0211", "name": "AskVolumeInfo", "len": 0, "data": ""},
        {"t": t0 + 5, "boot": 1, "dir": "tx", "op": "8211", "name": "AskVolumeInfo", "len": 64, "data": "00", "src": "default_ask"},
        {"t": t0 + 6, "boot": 1, "dir": "tx", "op": "8211", "name": "AskVolumeInfo", "len": 64, "data": "00", "src": "default_ask"},
        {"t": t0 + 7, "boot": 1, "dir": "tx", "op": "8103", "name": "SetX", "len": 1, "data": "00", "src": "echo"},
        {"t": t0 + 8, "boot": 1, "dir": "tx", "op": "8201", "name": "AskSysBootinfo", "len": 35, "data": "00", "src": "dynamic"},
        {"t": t0 + complete_after, "boot": 1, "dir": "rx", "op": "0191", "name": "SetETCAppBootComplete", "len": 1, "data": "01"},
        {"t": t0 + 500, "boot": 1, "dir": "tx", "op": "8211", "name": "AskVolumeInfo", "len": 64, "data": "00", "src": "default_ask"},
    ]


class Sections(unittest.TestCase):
    def test_sections_and_carriage_returns(self):
        s = bh.sections("noise\r\n@a 1\r\nx\r\n\r\n@b\r\ny\r\nz\r\n@end\r\n")
        self.assertEqual(s["a"], ("1", ["x"]))
        self.assertEqual(s["b"], ("", ["y", "z"]))
        self.assertIn("end", s)

    def test_incomplete_answer_is_refused(self):
        for text in ("", "@now 5\n@uptime 3\n", ANSWER.replace("@end", ""), ANSWER.replace("@uptime 182", "@uptime x")):
            with self.assertRaises(ValueError):
                bh.measure(text, "/nonexistent", 120)


class Records(unittest.TestCase):
    def test_restarts_are_counted_in_the_window_by_application_and_signal(self):
        lines = bh.sections(ANSWER)["launcher"][1]
        self.assertEqual(bh.launcher_restarts(lines, BOOT, 120), {"AppA (signal 15)": 2, "AppB (signal 11)": 1})
        self.assertEqual(bh.launcher_restarts(lines, BOOT, 30), {"AppA (signal 15)": 1})
        self.assertEqual(bh.launcher_restarts(lines, BOOT, 600), {"AppA (signal 15)": 3, "AppB (signal 11)": 1})

    def test_records_before_the_boot_do_not_count(self):
        self.assertEqual(bh.launcher_restarts([dereg("AppA", 15, at(-5))], BOOT, 120), {})

    def test_a_record_with_an_impossible_time_is_left_out(self):
        self.assertEqual(bh.launcher_restarts([dereg("AppA", 15, at(5)).replace("06:38:43", "06:99:43")], BOOT, 120), {})

    def test_denials_by_subject_object_and_access(self):
        d = bh.audit_denials(bh.sections(ANSWER)["audit"][1] + ["garbage"])
        self.assertEqual(d, {"_ -> Privileged (x)": 2, "App::a -> System (rw)": 1, "(not understood)": 1})

    def test_dlt_numbers(self):
        total, micom, writers, timeouts = bh.dlt_numbers(bh.sections(ANSWER)["dlt"][1])
        self.assertEqual((total, micom), (1000, 2))
        self.assertEqual(writers, {"ExSL ExSL": 600, "MMUS MMUS": 399, "(none)": 1})
        self.assertEqual(timeouts, {"application id 110 (group 3)": 2})

    def test_no_dlt_section_is_not_zero(self):
        self.assertIsNone(bh.dlt_numbers([]))
        r = bh.measure(ANSWER.split("@dlt")[0] + "@dlt\n@end\n", "/nonexistent", 120)
        self.assertIsNone(r["numbers"]["firmware log lines"])
        self.assertIsNone(r["numbers"]["[TIMEOUT] lines"])
        self.assertIsNone(r["numbers"]["micom timeouts"])

    def test_crash_records_are_the_files_of_this_boot_without_the_running_records(self):
        lines = bh.sections(ANSWER)["backtrace"][1]
        self.assertEqual(bh.crash_records(lines, 1794897700 - 182), ["AppB/core.txt"])
        self.assertEqual(bh.crash_records(lines, 0), ["AppB/core.txt", "old.txt"])

    def test_request_op(self):
        self.assertEqual(bh.request_op("8211"), "0211")
        self.assertEqual(bh.request_op("0211"), "0211")
        self.assertEqual(bh.request_op(None), "None")


class Trace(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)

    def test_numbers_of_the_running_boot(self):
        t = bh.trace_numbers(trace_file(self.d, boot_records(1000.0)), 120)
        self.assertEqual(t["boot-complete (s)"], 14.0)
        self.assertEqual(t["placeholder replies"], 3)            # the one after the window is not counted
        self.assertEqual(t["placeholder opcodes"], 2)
        self.assertEqual(t["_placeholders"], {"0211 AskVolumeInfo": 2, "0103 SetX": 1})
        self.assertEqual(t["reset requests"], 0)

    def test_an_earlier_session_and_an_earlier_boot_do_not_count(self):
        recs = boot_records(1000.0) + boot_records(5000.0, complete_after=20.0)
        recs += [{"t": 5090.0, "boot": 1, "dir": "mark", "name": "reset-requested", "reason": bh.RESET_BY_CONTROL},
                 {"t": 5100.0, "boot": 1, "dir": "mark", "name": "reset-requested", "reason": "a kernel panic record was found"},
                 {"t": 5101.0, "boot": 2, "dir": "mark", "name": "reset-done"},
                 {"t": 5103.0, "boot": 2, "dir": "tx", "op": "8212", "name": "A", "src": "default_ask"},
                 {"t": 5117.5, "boot": 2, "dir": "rx", "op": "0191", "name": "SetETCAppBootComplete"}]
        t = bh.trace_numbers(trace_file(self.d, recs), 120)
        self.assertEqual(t["boot-complete (s)"], 16.5)
        self.assertEqual(t["placeholder replies"], 1)
        self.assertEqual(t["reset requests"], 1)

    def test_boot_complete_not_seen(self):
        recs = [r for r in boot_records(1000.0) if r.get("op") != "0191"]
        self.assertIsNone(bh.trace_numbers(trace_file(self.d, recs), 120)["boot-complete (s)"])

    def test_no_trace_and_damaged_lines(self):
        self.assertEqual(bh.trace_numbers(os.path.join(self.d, "none"), 120), {})
        p = trace_file(self.d, boot_records(1000.0))
        with open(p, "a") as f:
            f.write('{"t": 1001.0, "dir": "tx", "op": "8211", "src": "default_\n[1, 2]\n"x"\n{"dir": "tx"}\n')
        self.assertEqual(bh.trace_numbers(p, 120)["placeholder replies"], 3)


class Measure(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.trace = trace_file(self.d, boot_records(1000.0))

    def test_all_numbers(self):
        r = bh.measure(ANSWER, self.trace, 120)
        self.assertEqual(r["numbers"], {
            "boot-complete (s)": 14.0, "application restarts": 3, "[TIMEOUT] lines": 2, "micom timeouts": 2,
            "failed units": 2, "Smack denials": 3, "placeholder replies": 3, "placeholder opcodes": 2,
            "reset requests": 0, "crash records": 1, "firmware log lines": 1000, "/log_data used (KiB)": 63888})
        self.assertFalse(r["partial"])
        self.assertEqual(r["lists"]["failed units"], {"a.service": 1, "b.service": 1})

    def test_a_young_unit_is_marked_partial(self):
        self.assertTrue(bh.measure(ANSWER.replace("@uptime 182", "@uptime 60"), self.trace, 120)["partial"])

    def test_without_the_launcher_record_restarts_are_unknown_not_zero(self):
        text = ANSWER.split("@launcher")[0] + "@launcher\n@backtrace" + ANSWER.split("@backtrace")[1]
        self.assertIsNone(bh.measure(text, self.trace, 120)["numbers"]["application restarts"])

    def test_a_launcher_record_without_restarts_is_zero(self):
        text = ANSWER.split("@launcher")[0] + "@launcher\nstart | (2026-11-17)06:38:46.800\n@backtrace" + ANSWER.split("@backtrace")[1]
        self.assertEqual(bh.measure(text, self.trace, 120)["numbers"]["application restarts"], 0)


class Table(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.now = bh.measure(ANSWER, trace_file(self.d, boot_records(1000.0)), 120)

    def test_without_a_baseline(self):
        t = bh.table(self.now)
        self.assertNotIn("baseline", t[0])
        self.assertTrue(any(l.split() == ["boot-complete", "(s)", "14.0"] for l in t), t)
        self.assertTrue(any(l.strip() == "a.service" for l in t))

    def test_changes_against_a_baseline(self):
        base = json.loads(json.dumps(self.now))
        base["numbers"]["boot-complete (s)"] = 12.5
        base["numbers"]["application restarts"] = 5
        base["numbers"]["Smack denials"] = None
        base["lists"]["application restarts"] = {"AppA (signal 15)": 4, "AppC (signal 6)": 1}
        base["lists"]["failed units"] = {"a.service": 1, "c.service": 1}
        t = bh.table(self.now, base)
        row = {" ".join(l.split()[:-3]) if len(l.split()) > 3 else l.strip(): l.split() for l in t}
        self.assertEqual(row["boot-complete (s)"][-3:], ["14.0", "12.5", "+1.5"])
        self.assertEqual(row["application restarts"][-3:], ["3", "5", "-2"])
        self.assertEqual(row["AppB (signal 11)"][-3:], ["1", "0", "+1"])
        self.assertEqual(row["AppC (signal 6)"][-3:], ["0", "1", "-1"])
        self.assertEqual(row["failed units"][-3:], ["2", "2", "0"])
        self.assertTrue(any(l.split() == ["b.service", "new"] for l in t), t)
        self.assertTrue(any(l.split() == ["c.service", "gone"] for l in t), t)
        self.assertTrue(any(l.split()[:2] == ["Smack", "denials"] and l.split()[-2:] == ["3", "-"] for l in t), t)

    def test_long_breakdowns_are_cut(self):
        self.now["lists"]["Smack denials"] = {"s%d -> o (r)" % i: 20 - i for i in range(9)}
        t = bh.table(self.now)
        self.assertTrue(any("s4 -> o (r)" in l for l in t))
        self.assertFalse(any("s5 -> o (r)" in l for l in t))
        self.assertTrue(any("(4 more)" in l for l in t))

    def test_change_format(self):
        self.assertEqual(bh.change(3, 3), "0")
        self.assertEqual(bh.change(14.02, 14.0), "0")
        self.assertEqual(bh.change(None, 3), "")
        self.assertEqual(bh.change(2, 5), "-3")


@unittest.skipUnless(shutil.which("awk"), "no awk")
class AwkPrograms(unittest.TestCase):
    """The programs that run in the unit, on made-up records."""
    def awk(self, prog, text, *opts):
        p = subprocess.run(["awk", *opts, prog], input=text, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.splitlines()

    def test_launcher_takes_what_follows_the_last_start(self):
        text = "\n".join(["LWP[1]: start PWD[/x/y] DATE[2026-01-28] | (2026-11-16)23:45:00.000 ",
                          dereg("Old", 15, at(-9000)), "LWP[2]: acc[1] | (2026-11-17)06:38:46.829 ",
                          "LWP[2]: start PWD[/x/y] DATE[2026-01-28] | (2026-11-17)06:38:46.800 ",
                          "LWP[2]: ign[1] | (2026-11-17)06:38:46.830 ", dereg("AppA", 15, at(21))]) + "\n"
        out = self.awk(bh.AWK_LAUNCHER, text)
        self.assertEqual(out, ["start | (2026-11-17)06:38:46.800 ", dereg("AppA", 15, at(21))])
        self.assertEqual(bh.launcher_restarts(out, BOOT, 120), {"AppA (signal 15)": 1})

    def test_audit_window_and_limit(self):
        line = 'type=AVC msg=audit(%d.909:43): lsm=SMACK fn=f action=denied subject="_" object="P" requested=x'
        text = "\n".join([line % 99, line % 100, line % 150, line % 220, line % 221,
                          'type=AVC msg=audit(150.1:1): lsm=SMACK fn=f action=granted subject="_" object="P" requested=x',
                          "type=SYSCALL msg=audit(150.2:2): arch=c000003e"]) + "\n"
        out = self.awk(bh.AWK_AUDIT, text, "-F", "[(.]", "-v", "b=100", "-v", "e=220", "-v", "max=2")
        self.assertEqual(out, [line % 100, line % 150, "@audit_total 3"])
        self.assertEqual(self.awk(bh.AWK_AUDIT, "", "-F", "[(.]", "-v", "b=1", "-v", "e=2", "-v", "max=2"), ["@audit_total 0"])

    def test_dlt_counts_the_boot_s_window(self):
        def line(i, when, ticks, app, ctx, text):
            return "%d %s     %d 160 MANG %s %s log info V 1 [%s]" % (i, when, ticks, app, ctx, text)
        text = "\n".join([
            line(0, "2026/11/17 00:03:50.967414", 194463, "ExSL", "ExSL", "earlier boot"),
            line(1, "2026/11/17 06:38:40.000001", 20000, "ExSL", "ExSL", "a"),
            "  a continuation line of a message with a line break in it",
            line(2, "2026/11/17 06:38:59.093357", 210033, "AppL", "AppL", "[TIMEOUT] [3 Group] AppID : 110, PID : 1439 | time"),
            line(3, "2026/11/17 06:39:00.000001", 220000, "MMUS", "MMUS", "[makeErrorReply] connectioTimeOut CMD(0x8211)"),
            line(4, "2026/11/17 06:39:01.000001", 230000, "ExSL", "ExSL", "b"),
            line(5, "2026/11/17 06:40:39.000001", 1210000, "ExSL", "ExSL", "after the window"),
            line(6, "2026/11/17 06:40:40.000001", 1220000, "AppL", "AppL", "[TIMEOUT] [3 Group] AppID : 110 late"),
        ]) + "\n"
        out = self.awk(bh.AWK_DLT, text, "-v", "b=2026/11/17 06:38:38", "-v", "w=1200000", "-v", "max=500")
        total, micom, writers, timeouts = bh.dlt_numbers(out)
        self.assertEqual((total, micom), (4, 1))
        self.assertEqual(writers, {"ExSL ExSL": 2, "AppL AppL": 1, "MMUS MMUS": 1})
        self.assertEqual(timeouts, {"application id 110 (group 3)": 1})

    def test_dlt_files_that_start_after_the_window_are_left_out(self):
        names = ["./dlt_offlinetrace.0000000062.20261117_063830.dlt", "./dlt_offlinetrace.0000000063.20261117_064038.dlt",
                 "./dlt_offlinetrace.0000000064.20261117_064039.dlt"]
        out = self.awk(bh.AWK_DLT_FILES, "\n".join(names) + "\n", "-F.", "-v", "e=20261117_064038")
        self.assertEqual(out, names[:2])

    def test_the_script_is_valid_shell(self):
        p = subprocess.run(["sh", "-n", "-c", bh.guest_script(120)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)


class Program(unittest.TestCase):
    def run_main(self, args, run):
        out, err = io.StringIO(), io.StringIO()
        old = os.environ.get("RUN")
        os.environ["RUN"] = run
        try:
            with redirect_stdout(out), redirect_stderr(err):
                st = bh.main(args)
        finally:
            if old is None:
                del os.environ["RUN"]
            else:
                os.environ["RUN"] = old
        return st, out.getvalue(), err.getvalue()

    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.answer = (0, ANSWER)
        self._ask, self._unit = bh.ask_unit, bh.unit_name
        bh.ask_unit = lambda run, script, timeout=240: self.answer
        bh.unit_name = lambda run: "overlay-a"
        self.addCleanup(lambda: (setattr(bh, "ask_unit", self._ask), setattr(bh, "unit_name", self._unit)))

    def test_no_unit(self):
        st, out, err = self.run_main([], self.d)
        self.assertEqual(st, 1)
        self.assertIn("no unit is running", err)

    def test_unknown_option(self):
        st, out, err = self.run_main(["--frob"], self.d)
        self.assertEqual(st, 1)
        self.assertIn("--window", err)

    def test_report_save_and_compare(self):
        open(os.path.join(self.d, "sh.sock"), "w").close()
        trace_file(self.d, boot_records(1000.0))
        st, out, err = self.run_main([], self.d)
        self.assertEqual(st, 0, err)
        self.assertIn("overlay-a", out)
        self.assertNotIn("baseline", out)
        st, out, err = self.run_main(["--save"], self.d)
        self.assertEqual(st, 0, err)
        with open(os.path.join(self.d, "boothealth.json")) as f:
            saved = json.load(f)
        self.assertEqual(saved["overlay-a"]["numbers"]["failed units"], 2)
        self.answer = (0, ANSWER.replace("b.service", "c.service"))
        st, out, err = self.run_main([], self.d)
        self.assertIn("baseline saved", out)
        self.assertIn("new", out)
        self.assertIn("gone", out)
        st, out, err = self.run_main(["--window", "60"], self.d)
        self.assertIn("another window", out)
        st, out, err = self.run_main(["--json"], self.d)
        self.assertEqual(json.loads(out)["unit"], "overlay-a")

    def test_a_partial_window_is_not_saved(self):
        open(os.path.join(self.d, "sh.sock"), "w").close()
        self.answer = (0, ANSWER.replace("@uptime 182", "@uptime 60"))
        st, out, err = self.run_main(["--save"], self.d)
        self.assertEqual(st, 1)
        self.assertIn("not final", out)
        self.assertFalse(os.path.exists(os.path.join(self.d, "boothealth.json")))

    def test_no_answer(self):
        open(os.path.join(self.d, "sh.sock"), "w").close()
        self.answer = (125, "")
        st, out, err = self.run_main([], self.d)
        self.assertEqual(st, 1)
        self.assertIn("status 125", err)

    def test_baseline_of_another_unit_state_is_not_used(self):
        open(os.path.join(self.d, "sh.sock"), "w").close()
        self.run_main(["--save"], self.d)
        bh.unit_name = lambda run: "overlay-b"
        st, out, err = self.run_main([], self.d)
        self.assertNotIn("baseline", out)


if __name__ == "__main__":
    unittest.main()
