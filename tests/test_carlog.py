"""Tests for tools/carlog.py: the profile of a car, its power sequence, a boot as a recording and
playing one.  The logs are built here in the format the firmware's log daemon writes (the builders
of tests/test_import_dlt.py); no car, no unit, no firmware."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dlt = load("test_import_dlt_builders", "tests/test_import_dlt.py")
carlog = load("carlog", "tools/carlog.py")

T0 = 1793290000
def boot_info(booting_type, power_status, states):
    """A boot info as a car's microcontroller sends it, made up here except for the positions that
    are known: vehicle 38, country 5, display type 4, language 10, CAN type 2."""
    b = bytearray(35)
    b[0], b[1], b[3], b[4], b[12], b[26], b[32] = booting_type, power_status, 38, 5, 4, 10, 0x80
    b[13:15] = bytes.fromhex(states)
    return b.hex()


OFF_BOOT = boot_info(0x2B, 0x02, "0a44")          # the unit woken without ACC
ON_BOOT = boot_info(0x02, 0x03, "eb54")           # the car switched on


def hx(s):
    return bytes.fromhex(s.replace(" ", ""))


class Log:
    """A dltlog directory under construction: lines are added with the uptime in seconds."""

    def __init__(self, directory):
        self.dir, self.parts, self.n = directory, [], 0
        os.makedirs(directory, exist_ok=True)

    def at(self, up, clock=None):
        return (T0 + up if clock is None else clock), int(up * 10000)

    def ask(self, up, op, data=b"", reply=None):
        t, ticks = self.at(up)
        self.parts.append(dlt.data_line(t, ticks, "WRITE", dlt.frame(op, data)))
        if reply is not None:
            self.parts.append(dlt.data_line(t + 0.01, ticks + 100, "READ", dlt.frame(op | 0x8000, reply)))

    def event(self, up, op, data=b"", clock=None):
        t, ticks = self.at(up, clock)
        self.parts.append(dlt.data_line(t, ticks, "READ", dlt.frame(op, data)))

    def said(self, up, apid, ctid, text):
        t, ticks = self.at(up)
        self.parts.append(dlt.message(t, ticks, apid, ctid, [dlt.arg_string(text)]))

    def can(self, up, ident, data):
        self.said(up, "APPH", "APP", '[ void QCANControllerListener::debugCANFrame(const SQCanFrame*) ][ 7 ] "CAN ID: 0x%x, '
                  'Data length: %d, Data: %s "' % (ident, len(data), " ".join("%02x" % b for b in data)))

    def write(self):
        self.n += 1
        with open(os.path.join(self.dir, "dlt_offlinetrace.%010d.dlt" % self.n), "wb") as f:
            f.write(b"".join(self.parts))
        self.parts = []


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="carlog")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.logdir = os.path.join(self.tmp, "dltlog")
        self.out = os.path.join(self.tmp, "profiles")

    def car(self, with_on_boot=True):
        """Two boots: one the car started by itself, one with the car switched on and driven."""
        log = Log(self.logdir)
        log.said(1, "APPL", "AppL", "exec /app/bin/AppHome -vv:38 -cv:5 -un:0 -l:10")
        log.event(2, 0x8340, hx("00"), clock=5)                     # before the unit's clock is set
        log.ask(10, 0x0201, reply=hx(OFF_BOOT))
        log.ask(11, 0x029A, reply=hx("0a 44 00 00 08 15"))
        log.ask(12, 0x029A, reply=hx("0a 44 00 00 08 15"))
        log.ask(13, 0x0211, reply=hx("0f 1b 24"))
        log.ask(14, 0x0266, reply=hx("00 7e 0a 1d 10 22 13"))
        for i in range(5):
            log.ask(15 + i, 0x0289, hx("01 2f 08"))
        log.ask(21, 0x014F, hx("01"))
        log.event(21.01, 0x8340, hx("20"))
        log.event(22, 0x8390, hx("14 01"))
        log.event(23, 0x8394, hx("01"))
        log.write()
        log.said(1, "APPL", "AppL", "exec /app/bin/AppHome -vv:38 -cv:5 -un:0 -l:10")      # the uptime falls back: boot 2
        log.ask(10, 0x0201, reply=hx(ON_BOOT if with_on_boot else OFF_BOOT))
        log.ask(11, 0x029A, reply=hx("eb 54 00 0f 08 15"))
        log.event(20, 0x8390, hx("01 01"))
        log.event(20.1, 0x8340, hx("22"))
        log.event(21, 0x8390, hx("00 01"))
        log.event(21.1, 0x8340, hx("2f"))
        log.event(21.2, 0x8340, hx("2f"))
        log.can(22, 0x92, hx("1b 00 00 00 b0 01 00 00"))
        log.event(23, 0x8393, hx("00 12 00"))
        log.event(24, 0x8370, hx("1c 01 01"))
        log.can(25, 0x257, hx("00 00 00 56"))
        log.said(26, "APPH", "APP", "debugCANFrame CAN ID: 0x92, Data length: 8, Data: 1b 00")      # cut short: left out
        log.event(30, 0x8390, hx("07 01"))
        log.event(31, 0x8340, hx("00"))
        log.write()
        return [self.logdir]


class ProfileTest(Case):
    def test_profile_of_a_car(self):
        lines = carlog.profile(self.car(), "mine", self.out)
        with open(os.path.join(self.out, "mine.conf")) as f:
            conf = f.read()
        for want in ("CAN_TYPE=${CAN_TYPE:-2}\n", "UNECE=${UNECE:-0}\n", "MICOM_LCD_TYPE=${MICOM_LCD_TYPE:-4}\n",
                     "MICOM_CAR_TYPE=${MICOM_CAR_TYPE:-38}\n", "MICOM_COUNTRY=${MICOM_COUNTRY:-5}\n",
                     'MCU_CAR="${MCU_CAR-$ROOT/config/profiles/mine.json}"\n'):
            self.assertIn(want, conf)
        with open(os.path.join(self.out, "mine.json")) as f:
            car = json.load(f)
        self.assertEqual(car["unanswered"], ["0289"])
        self.assertEqual(sorted(car["replies"]), ["0201", "0211", "029a"])              # the clock is computed: left out
        self.assertEqual(car["replies"]["029a"], "eb 54 00 0f 08 15")                   # switched on, though seen less often
        self.assertEqual(car["replies"]["0201"].replace(" ", ""), ON_BOOT)
        self.assertEqual(car["replies"]["0211"], "0f 1b 24")
        text = "\n".join(lines)
        self.assertIn("2 boots", text)
        self.assertIn("3 requests with a real reply", text)             # as many as the file holds
        self.assertRegex(text, r"CAN_TYPE +2 +\(default: 0\)")
        self.assertRegex(text, r"UNECE +0 +\(default: 1\)")
        self.assertNotIn("!!", text)
        self.assertNotIn("eb 54", text)                 # what it prints holds no payload

    def test_a_log_without_a_switched_on_boot_is_said_and_made_usable(self):
        lines = carlog.profile(self.car(with_on_boot=False), "car", self.out)
        with open(os.path.join(self.out, "car.json")) as f:
            boot = hx(json.load(f)["replies"]["0201"])
        self.assertEqual((boot[1], boot[13:15]), (0x03, hx("eb 54")))                   # power status and the states of 029a
        self.assertEqual(boot[0], 0x2B)                                                 # the rest is the log's
        self.assertTrue(any(line.startswith("!! no boot info from a boot with the car switched on") for line in lines))

    def test_a_boot_info_of_another_length_is_said_not_raised(self):
        log = Log(self.logdir)
        log.ask(10, 0x0201, reply=hx("01 02 03"))
        log.ask(11, 0x029A, reply=hx("80"))
        log.write()
        lines = carlog.profile([self.logdir], "car", self.out)
        self.assertTrue(any(line.startswith("!! the boot info in the log is not one this program can read") for line in lines))
        with open(os.path.join(self.out, "car.conf")) as f:
            self.assertNotIn("CAN_TYPE", f.read())

    def test_what_cannot_be_used(self):
        os.makedirs(self.logdir)
        with self.assertRaises(carlog.Failed):
            carlog.profile([self.logdir], "car", self.out)                              # no file
        log = Log(self.logdir)
        log.said(1, "APPH", "APP", "nothing of the microcontroller")
        log.write()
        with self.assertRaisesRegex(carlog.Failed, "no microcontroller traffic"):
            carlog.profile([self.logdir], "car", self.out)
        with self.assertRaisesRegex(carlog.Failed, "profile name"):
            carlog.profile(self.car(), "../x", self.out)
        self.assertFalse(os.path.exists(self.out))


class PowerTest(Case):
    def test_the_sequence_with_names(self):
        text = carlog.power(self.car())
        self.assertEqual(text[0][:6], "boot 1")
        body = [line.split(None, 1)[1] for line in text if line.startswith("  ")]
        self.assertEqual(body, [
            "power condition 00  off",
            "the unit asks for the power condition",
            "power condition 20  IGN3",
            "car status      IGN3 = 1",
            "sleep request",
            "car status      IGN1 = 1",
            "power condition 22  IGN1 IGN3",
            "car status      ACC = 1",
            "power condition 2f  ACC IGN1 IGN3  +0c",                   # said once, though sent twice
            "car status      AutoLight = 1",
            "power condition 00  off"])
        self.assertEqual(sum(1 for line in text if line.startswith("boot ")), 2)


class SessionTest(Case):
    def test_the_boots_of_a_log(self):
        text = carlog.sessions(self.car())
        self.assertEqual(len(text), 3)
        self.assertRegex(text[1], r"^ +1 +\d{4}-\d\d-\d\d [\d:]+ +0\.3 +4 +0$")      # 21 s of uptime
        self.assertRegex(text[2], r"^ +2 .* +9 +2 +speed above 0$")

    def test_one_boot_as_a_recording(self):
        out = os.path.join(self.tmp, "rec")
        lines = carlog.session(self.car(), 2, out)
        self.assertIn("9 events, 2 CAN frames", lines[0])
        with open(os.path.join(out, "events.jsonl")) as f:
            ev = [json.loads(line) for line in f]
        self.assertEqual([(e["t"], e["op"], e["data"]) for e in ev][:3],
                         [(0.0, "8390", "0101"), (0.1, "8340", "22"), (1.0, "8390", "0001")])
        self.assertNotIn("829a", [e["op"] for e in ev])                 # replies are the emulator's business
        with open(os.path.join(out, "can.log")) as f:
            frames = [line.split() for line in f if not line.startswith("#")]
        self.assertEqual(frames, [["2.000", "092#1b000000b0010000"], ["5.000", "257#00000056"]])
        with self.assertRaisesRegex(carlog.Failed, "no boot 7"):
            carlog.session([self.logdir], 7, out)

    def test_times_are_the_uptime_not_the_clock(self):
        out = os.path.join(self.tmp, "rec")
        carlog.session(self.car(), 1, out)                  # its first event came before the clock was set
        with open(os.path.join(out, "events.jsonl")) as f:
            ev = [json.loads(line) for line in f]
        self.assertEqual([(e["t"], e["op"], e["data"]) for e in ev],
                         [(0.0, "8340", "00"), (19.01, "8340", "20"), (20.0, "8390", "1401"), (21.0, "8394", "01")])

    def test_a_clock_set_back_during_a_boot_does_not_reorder(self):
        log = Log(self.logdir)
        log.event(10, 0x8390, hx("14 01"), clock=T0 + 500)
        log.event(11, 0x8340, hx("20"), clock=T0 + 501)
        log.event(12, 0x8340, hx("2f"), clock=T0 + 2)       # the clock was corrected by eight minutes
        log.event(13, 0x8340, hx("00"), clock=T0 + 3)
        log.write()
        out = os.path.join(self.tmp, "rec")
        carlog.session([self.logdir], 1, out)
        with open(os.path.join(out, "events.jsonl")) as f:
            self.assertEqual([(json.loads(line)["t"], json.loads(line)["data"]) for line in f],
                             [(0.0, "1401"), (1.0, "20"), (2.0, "2f"), (3.0, "00")])

    def test_a_boot_without_events_is_said_as_that(self):
        log = Log(self.logdir)
        log.ask(10, 0x0211, reply=hx("01"))
        log.write()
        self.assertEqual(len(carlog.sessions([self.logdir])), 2)
        with self.assertRaisesRegex(carlog.Failed, "in boot 1 the microcontroller sent nothing on its own"):
            carlog.session([self.logdir], 1, os.path.join(self.tmp, "rec"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "rec")))

    def test_a_frame_the_bus_cannot_carry_is_left_out(self):
        log = Log(self.logdir)
        log.event(10, 0x8340, hx("2f"))
        log.can(11, 0x92, bytes(9))
        log.can(12, 0x92, bytes(8))
        log.can(13, 0x93, b"")
        log.write()
        out = os.path.join(self.tmp, "rec")
        carlog.session([self.logdir], 1, out)
        with open(os.path.join(out, "can.log")) as f:
            self.assertEqual([line.split()[1] for line in f if not line.startswith("#")], ["092#" + "00" * 8, "093#"])

    def test_the_records_are_those_of_the_importer(self):
        recs, _ = carlog.read(self.car())
        want, _ = carlog.import_dlt.frames(carlog.import_dlt.all_chunks(carlog.import_dlt.expand([self.logdir])))
        self.assertEqual([{k: v for k, v in r.items() if k != "up"} for r in recs], want)
        self.assertEqual(sorted({r["boot"] for r in recs}), [1, 2])


class PlayTest(Case):
    def setUp(self):
        super().setUp()
        self.rec = os.path.join(self.tmp, "rec")
        carlog.session(self.car(), 2, self.rec)
        self.now, self.sent = 100.0, []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.now += s

    def play(self, **kw):
        return carlog.play(self.rec, "/no/run", sleep=self.sleep, clock=self.clock,
                           send_mcu=lambda text: self.sent.append((round(self.now - 100, 2), "mcu", text)),
                           send_can=lambda text: self.sent.append((round(self.now - 100, 2), "can", text)), **kw)

    def test_everything_at_its_time(self):
        self.assertEqual(self.play(), ["played 11 s: 9 events, 2 CAN frames"])
        self.assertEqual(self.sent[:5], [(0.0, "mcu", "8390 0101"), (0.1, "mcu", "8340 22"), (1.0, "mcu", "8390 0001"),
                                         (1.1, "mcu", "8340 2f"), (1.2, "mcu", "8340 2f")])
        self.assertEqual([s for s in self.sent if s[1] == "can"],
                         [(2.0, "can", "092#1b000000b0010000"), (5.0, "can", "257#00000056")])
        self.assertEqual(self.sent[-1], (11.0, "mcu", "8340 00"))

    def test_speed_window_and_what_is_left_out(self):
        self.play(speed=2.0, start=1.0, end=5.0, skip=("8370",))
        self.assertEqual(self.sent, [(0.0, "mcu", "8390 0001"), (0.05, "mcu", "8340 2f"), (0.1, "mcu", "8340 2f"),
                                     (0.5, "can", "092#1b000000b0010000"), (1.0, "mcu", "8393 001200"),
                                     (2.0, "can", "257#00000056")])
        self.sent = []
        self.play(can=False, start=1.5)
        self.assertEqual([s[1] for s in self.sent], ["mcu"] * 4)

    def test_what_cannot_be_played(self):
        with self.assertRaisesRegex(carlog.Failed, "nothing to play"):
            self.play(start=500.0)
        with open(os.path.join(self.rec, "can.log"), "a") as f:
            f.write("6.0 092#123\n7.0 092#00\n")
        with self.assertRaisesRegex(carlog.Failed, r"can\.log, line 4: not"):
            self.play()
        carlog.session([self.logdir], 2, self.rec)
        with self.assertRaisesRegex(carlog.Failed, "no usable events.jsonl"):
            carlog.play(self.tmp, "/no/run")

        def refused(_text):
            raise carlog.Failed("the emulator answered: not connected")
        with self.assertRaisesRegex(carlog.Failed, "not connected"):
            carlog.play(self.rec, "/no/run", sleep=self.sleep, clock=self.clock, send_mcu=refused, send_can=refused)

        def gone(_text):
            raise OSError("broken pipe")
        with self.assertRaisesRegex(carlog.Failed, "the unit is gone .* after 0 events"):
            carlog.play(self.rec, "/no/run", sleep=self.sleep, clock=self.clock, send_mcu=gone, send_can=gone)


class MainTest(Case):
    def run_main(self, *argv, **env):
        out, err = io.StringIO(), io.StringIO()
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = carlog.main(list(argv))
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        return rc, out.getvalue(), err.getvalue()

    def test_usage(self):
        for argv in ((), ("profile",), ("nothing", "x"), ("session", "x"), ("play", "a", "b"), ("power", "x", "--what"),
                     ("play", "x", "--speed", "0"), ("profile", "x", "--out", "y"), ("power", "x", "--boot", "1"),
                     ("session", "x", "--boot", "1", "--speed", "2"), ("sessions", "x", "--no-can")):
            rc, out, err = self.run_main(*argv)
            self.assertEqual((rc, out), (1, ""), argv)
            self.assertIn("tools/carlog.py profile", err)

    def test_commands(self):
        logs = self.car()
        rc, out, err = self.run_main("power", *logs)
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("power condition 2f", out)
        rc, out, err = self.run_main("sessions", *logs)
        self.assertEqual((rc, err, len(out.splitlines())), (0, "", 3))
        rec = os.path.join(self.tmp, "rec")
        rc, out, err = self.run_main("session", *logs, "--boot", "2", "--out", rec)
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(os.path.exists(os.path.join(rec, "events.jsonl")))
        rc, out, err = self.run_main("play", rec, RUN=os.path.join(self.tmp, "norun"))
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("no unit is running", err)
        rc, out, err = self.run_main("power", os.path.join(self.tmp, "absent"))
        self.assertEqual((rc, out), (1, ""))
        self.assertTrue(err.startswith("!! "))


if __name__ == "__main__":
    unittest.main()
