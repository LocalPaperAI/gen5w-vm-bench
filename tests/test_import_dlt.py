"""Tests for mcu/import_dlt.py: reading DLT storage files and dlt-convert's text, putting the micom
daemon's logged bytes together to frames, and the reports.  The log files are built here, in the
format the firmware's log daemon writes; no unit, no firmware."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import struct
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("import_dlt", os.path.join(ROOT, "mcu", "import_dlt.py"))
imp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imp)

T0 = 1794899000


def frame(op, data=b""):
    f = bytes([0xAA, op >> 8, op & 0xFF, len(data)]) + bytes(data)
    x = 0
    for b in f:
        x ^= b
    return f + bytes([x])


def arg_string(s):
    b = s.encode() + b"\0"
    return struct.pack("<IH", 0x200, len(b)) + b


def arg_uint(v):
    return struct.pack("<II", 0x43, v)


def arg_raw(b):
    return struct.pack("<IH", 0x400, len(b)) + bytes(b)


def message(t, uptime, apid, ctid, args, verbose=True, ext=True):
    """One message as in a DLT offline trace file: storage header, standard header with ECU,
    session and uptime, extended header, verbose arguments."""
    payload = b"".join(args)
    extended = bytes([0x41 if verbose else 0x40, len(args)]) + apid.encode().ljust(4, b"\0") + ctid.encode().ljust(4, b"\0")
    body = b"MANG" + struct.pack(">II", 771, uptime) + (extended if ext else b"") + payload
    std = bytes([0x3D if ext else 0x3C, 7]) + struct.pack(">H", 4 + len(body))
    return b"DLT\x01" + struct.pack("<Ii", int(t), int((t % 1) * 1e6)) + b"MANG" + std + body


def data_line(t, uptime, kind, data):
    return message(t, uptime, "MANG", "MMUS", [arg_string("%s Data(" % kind), arg_uint(len(data)), arg_string(")"), arg_raw(data)])


def text_line(i, when, ticks, ctid, text):
    return "%d %s %10d 077 MANG MANG %s log info V 4 [%s]" % (i, when, ticks, ctid, text)


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        st = imp.main(argv)
    return st, out.getvalue(), err.getvalue()


class Reader(unittest.TestCase):
    def test_a_message_is_read_like_dlt_convert_prints_it(self):
        data = data_line(T0 + 0.25, 12345, "WRITE", frame(0x0211))
        (t, uptime, apid, ctid, text), = imp.dlt_messages(data)
        self.assertAlmostEqual(t, T0 + 0.25, places=3)
        self.assertEqual((uptime, apid, ctid), (12345, "MANG", "MMUS"))
        self.assertEqual(text, "WRITE Data( 5 ) aa 02 11 00 b9")

    def test_other_argument_types(self):
        args = [arg_string("a"), struct.pack("<Ih", 0x22, -5), struct.pack("<IB", 0x10, 1), struct.pack("<If", 0x83, 1.5),
                struct.pack("<IQ", 0x44, 2 ** 40)]
        (_, _, _, _, text), = imp.dlt_messages(message(T0, 1, "A", "B", args))
        self.assertEqual(text, "a -5 1 1.5 %d" % 2 ** 40)

    def test_what_is_not_a_verbose_message_is_skipped(self):
        good = data_line(T0, 10, "READ", b"\x01\x02")
        data = (b"garbage" + message(T0, 5, "A", "B", [b"\x01\x02\x03\x04"], verbose=False) + message(T0, 6, "A", "B", [], ext=False)
                + good + b"DLT\x01" + b"\0" * 6            # a file cut off inside a header
                )
        self.assertEqual([m[4] for m in imp.dlt_messages(data)], ["READ Data( 2 ) 01 02"])

    def test_a_message_cut_off_by_a_reset_does_not_hide_the_next_ones(self):
        cut = data_line(T0, 10, "READ", bytes(40))[:-25]
        data = cut + data_line(T0 + 1, 20, "READ", b"\x07")
        self.assertEqual([m[4] for m in imp.dlt_messages(data)], ["READ Data( 1 ) 07"])

    def test_an_argument_that_does_not_parse_drops_the_message_only(self):
        bad = message(T0, 1, "A", "B", [struct.pack("<IH", 0x200, 500) + b"x"])
        self.assertEqual(len(list(imp.dlt_messages(bad + data_line(T0, 2, "READ", b"\x01")))), 1)

    def test_text_lines(self):
        lines = [text_line(0, "2026/11/17 07:03:18.287508", 3535398, "MMUS", "WRITE Data( 5 ) aa 02 11 00 b9"),
                 "]", "not a log line", text_line(1, "2026/11/17 07:03:19.000000", 3540000, "AppL", "x")]
        msgs = list(imp.text_messages(lines))
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0][1:4], (3535398, "MANG", "MMUS"))
        self.assertTrue(msgs[0][4].startswith("log info V 4 [WRITE Data( 5 ) aa 02"))
        self.assertAlmostEqual(msgs[0][0] % 60, 18.287508, places=4)


class Frames(unittest.TestCase):
    def chunks(self, pieces, boot=1):
        return [(T0 + i, boot, d, b) for i, (d, b) in enumerate(pieces)]

    def test_frames_from_whole_lines_and_from_pieces(self):
        reply = frame(0x8211, bytes(range(64)))
        pieces = [("rx", frame(0x0211)), ("tx", reply[:10]), ("rx", frame(0x0191, b"\x01")), ("tx", reply[10:40]),
                  ("tx", reply[40:] + frame(0x8390, b"\x14\x01"))]
        recs, skipped = imp.frames(self.chunks(pieces))
        self.assertEqual(skipped, {"rx": 0, "tx": 0})
        self.assertEqual([(r["dir"], r["op"], r["len"]) for r in recs],
                         [("rx", "0211", 0), ("rx", "0191", 1), ("tx", "8211", 64), ("tx", "8390", 2)])
        self.assertEqual(recs[2]["data"], bytes(range(64)).hex())
        self.assertEqual(recs[2]["t"], T0 + 4)                 # the time of the piece that completed it

    def test_bytes_that_make_no_frame_are_skipped_and_counted(self):
        tail = frame(0x8211, bytes(8))[5:]                     # the log starts inside a frame
        pieces = [("tx", tail + frame(0x8209, b"\x01")), ("tx", b"\xaa\x82"), ("tx", b"\x09\x01\x00\x00"),   # wrong checksum
                  ("tx", frame(0x8266, b"\x01\x02"))]
        recs, skipped = imp.frames(self.chunks(pieces))
        self.assertEqual([r["op"] for r in recs], ["8209", "8266"])
        self.assertEqual(skipped["tx"], len(tail) + 6)

    def test_a_payload_byte_aa_does_not_split_a_frame(self):
        f = frame(0x8201, b"\xaa\xaa\x00\xaa")
        recs, skipped = imp.frames(self.chunks([("tx", f[:3]), ("tx", f[3:])]))
        self.assertEqual([(r["op"], r["data"]) for r in recs], [("8201", "aaaa00aa")])
        self.assertEqual(skipped["tx"], 0)

    def test_a_frame_is_not_continued_across_a_boot(self):
        f = frame(0x8211, bytes(8))
        recs, skipped = imp.frames([(T0, 1, "tx", f[:6]), (T0 + 50, 2, "tx", f[6:] + frame(0x8209, b"\x00"))])
        self.assertEqual([(r["boot"], r["op"]) for r in recs], [(2, "8209")])
        self.assertEqual(skipped["tx"], len(f))

    def test_boots_are_counted_by_the_uptime_falling_back(self):
        msgs = [(T0, 500000, "MANG", "MMUS", "WRITE Data( 5 ) " + frame(0x0211).hex(" ")),
                (T0 + 1, 499990, "MANG", "AppL", "x"),                      # a little out of order: the same boot
                (T0 + 2, 510000, "MANG", "MMUS", "READ Data( 3 ) aa 82 11"),
                (T0 + 60, 9000, "MANG", "AppL", "x"),                       # a new boot, seen on another context
                (T0 + 61, 20000, "MANG", "MMUS", "WRITE Data( 5 ) " + frame(0x0212).hex(" ")),
                (T0 + 62, None, "MANG", "MMUS", "WRITE Data( 0 )"),
                (T0 + 63, 21000, "MANG", "XXXX", "WRITE Data( 5 ) " + frame(0x0213).hex(" "))]
        self.assertEqual([(c[1], c[2], len(c[3])) for c in imp.chunks(msgs)], [(1, "rx", 5), (1, "tx", 3), (2, "rx", 5)])


class Program(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        reply = frame(0x8201, bytes(range(35)))
        one = (data_line(T0, 100000, "WRITE", frame(0x0201)) + message(T0, 100001, "MANG", "AppL", [arg_string("noise")])
               + data_line(T0 + 0.1, 100100, "READ", reply[:20]))
        two = (data_line(T0 + 0.2, 100200, "READ", reply[20:] + frame(0x8390, b"\x14\x01"))
               + data_line(T0 + 1, 110000, "WRITE", frame(0x029a)) + data_line(T0 + 1.1, 110100, "READ", frame(0x829a, b"\xff" * 12))
               + data_line(T0 + 2, 120000, "WRITE", frame(0x029a)) + data_line(T0 + 2.1, 120100, "READ", frame(0x829a, b"\xfe" + b"\xff" * 11))
               + data_line(T0 + 3, 130000, "WRITE", frame(0x029a)) + data_line(T0 + 3.1, 130100, "READ", frame(0x829a, b"\xff" * 12)))
        for name, data in (("dlt_offlinetrace.0000000001.x.dlt", one), ("dlt_offlinetrace.0000000002.x.dlt", two)):
            with open(os.path.join(self.d, name), "wb") as f:
                f.write(data)
        with open(os.path.join(self.d, "notes.txt"), "w") as f:
            f.write("not a log\n")

    def test_summary_of_a_directory(self):
        st, out, err = run([self.d])
        self.assertEqual(st, 0, err)
        self.assertIn("4 frames head unit -> micom, 5 micom -> head unit, in 1 boot; bytes skipped: 0 / 0", out)
        row = [l.split() for l in out.splitlines() if l.strip().startswith("029a")][0]
        self.assertEqual(row[:5], ["029a", "AskEtcCarInformationRead", "3", "2", "[12]"])
        self.assertTrue(any(l.strip().startswith("0201 AskSysBootinfo") and "[35] 00 01 02" in l for l in out.splitlines()))
        self.assertNotIn("8390", out)                           # an event: only with --all
        st, out, err = run([self.d, "--all"])
        self.assertIn("  8390 ", out)
        self.assertIn("requests:", out)

    def test_one_opcode_in_full(self):
        st, out, err = run([self.d, "--op", "029a"])
        self.assertEqual(st, 0, err)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("head unit -> micom  x3  [0]", lines[0])
        self.assertIn("micom -> head unit  x2  [12] ff ff ff ff ff ff ff ff ff ff ff ff", lines[1])
        self.assertIn("x1  [12] fe ff", lines[2])
        self.assertIn("not in this log", run([self.d, "--op", "0266"])[1])

    def test_trace_output(self):
        out_file = os.path.join(self.d, "t.jsonl")
        st, out, err = run([self.d, "--out", out_file])
        self.assertEqual(st, 0, err)
        with open(out_file) as f:
            recs = [json.loads(l) for l in f]
        self.assertEqual(len(recs), 9)
        self.assertEqual(recs[0], {"t": T0, "boot": 1, "dir": "rx", "op": "0201", "len": 0, "data": "", "name": "AskSysBootinfo"})
        self.assertEqual((recs[1]["op"], recs[1]["name"], recs[1]["len"]), ("8201", "AskSysBootinfo", 35))

    def test_text_input_gives_the_same_frames(self):
        p = os.path.join(self.d, "log.txt")
        reply = frame(0x8201, bytes(range(35)))
        with open(p, "w") as f:
            f.write(text_line(0, "2026/11/17 07:03:18.287508", 100000, "MMUS", "WRITE Data( 5 ) " + frame(0x0201).hex(" ")) + "\n")
            f.write(text_line(1, "2026/11/17 07:03:18.387508", 100100, "MMUS", "READ Data( 40 ) " + reply.hex(" ")) + "\n]\n")
        st, out, err = run([p, "--op", "0201"])
        self.assertEqual(st, 0, err)
        self.assertIn("micom -> head unit  x1  [35] 00 01 02", out)

    def test_errors(self):
        self.assertEqual(run([])[0], 1)
        self.assertEqual(run(["--frob", self.d])[0], 1)
        st, out, err = run([os.path.join(self.d, "missing.dlt")])
        self.assertEqual(st, 1)
        self.assertIn("!!", err)
        st, out, err = run([os.path.join(self.d, "notes.txt")])
        self.assertEqual(st, 1)
        self.assertIn("no micom traffic", err)


if __name__ == "__main__":
    unittest.main()
