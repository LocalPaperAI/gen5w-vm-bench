"""Tests for mcu/probe_reply.py: the patterns, the reading of log lines, the analysis, and the
rounds with a stand-in for the unit and its emulator (commands are recorded, the trace and the
"collected" logs are written by the stand-in).  The log lines are made up, in the shape of the
firmware's.  No unit, no sudo, no firmware; the one test that runs the collection script runs it
on the host, with stand-ins for the unit's busybox and dlt-convert."""
import gzip
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True                      # no __pycache__ next to the module
spec = importlib.util.spec_from_file_location("probe_reply", os.path.join(ROOT, "mcu", "probe_reply.py"))
pr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pr)

T0 = 1800000000.0                                   # the host's clock in these tests


def line(i, apid, ctid, text, when="2026/11/17 06:45:33.215046"):
    return "%d %s %10d %03d MANG %s %s log info V 1 [%s]\n" % (i, when, 464713 + i, i % 256, apid, ctid, text)


def boot_log(payloads, boot=0):
    """What a made-up firmware logs in one boot, given the replies it got: two consumers of 0211
    (one parses, one dumps), two lines of a consumer of 0290, and lines that have nothing to do
    with either."""
    texts = [("SYSM", "INIT", "stage 3 of 7 reached"),                          # the same in every boot
             ("SYSM", "INIT", "worker pid %d up" % (1400 + 37 * boot)),         # changes on its own
             ("SYSM", "INIT", "ready at 06:45:%02d.250" % (30 + boot))]         # nothing but a time
    texts += [("SYSM", "TICK", "tick %d" % (100 * boot + i)) for i in range(12)]    # more values than the cap
    a, b = payloads.get("0211"), payloads.get("0290")
    if a:
        texts += [("AUDM", "VOL-", "[Vol::onInfo(120)]  onInfo :: Mode [0] :: Level [0]"),     # before the reply
                  ("AUDM", "VOL-", "[Vol::onInfo(120)]  onInfo :: Mode [%d] :: Level [%d]" % (a[0], a[1])),
                  ("MICM", "RX--", "rx 8211 len %d: %s" % (len(a), a.hex(" ")))]
    if b:
        texts += [("DISP", "LCD-", "bright=0x%04x step %d" % (b[4] << 8 | b[5], b[10])),
                  ("DISP", "LCD-", "serial %d" % int.from_bytes(b[20:24], "little"))]
    out = [line(i, *t) for i, t in enumerate(texts)]
    out.insert(2, "   the second line of a message with a line break in it 17\n")
    return out


# what the analysis has to find in the logs of boot_log(): offset, reading, application id, field
FIELDS_0211 = [(0, "u8", "AUDM", 1), (1, "u8", "AUDM", 2)]
FIELDS_0290 = [(4, "u16be", "DISP", 0), (10, "u8", "DISP", 1), (20, "u32le", "DISP", 0)]


def round_files(*numbers):
    return sorted(["result.json"] + ["round-%d.%s" % (n, e) for n in numbers for e in ("json", "txt.gz")])


def found(result, op):
    """(offset, kind, application id, field) of the rows of an opcode."""
    return [(f["offset"], f["kind"], f["apid"], f["field"]) for f in result["opcodes"][op]["fields"]]


class Payloads(unittest.TestCase):
    def test_one_opcode_counts_up_then_down_then_shuffles(self):
        p = pr.payloads_for(["0211"], 4)
        self.assertEqual(p[0]["0211"], bytes(range(1, 65)))
        self.assertEqual(p[1]["0211"], bytes(range(64, 0, -1)))
        for r in (2, 3):
            self.assertEqual(sorted(p[r]["0211"]), list(range(1, 65)))
            self.assertNotIn(p[r]["0211"], [p[k]["0211"] for k in range(r)])
        # the shuffle does not depend on which opcode it is for, and it stays what it is
        self.assertEqual(pr.payloads_for(["0290"], 3)[2]["0290"], p[2]["0211"])
        self.assertEqual(pr.shuffled(range(1, 9), 5), [2, 1, 4, 3, 7, 8, 6, 5])
        self.assertEqual(p[2]["0211"][:8].hex(" "), "32 14 04 33 31 0a 34 15")

    def test_no_byte_keeps_its_value_in_the_next_round(self):
        """Also with more rounds than a shuffle can keep apart from all the earlier ones."""
        for ops in (["0211"], ["0211", "0290", "0213"]):
            p = pr.payloads_for(ops, 12)
            for r in range(1, 12):
                for op in ops:
                    self.assertFalse([i for i in range(64) if p[r][op][i] == p[r - 1][op][i]], (ops, r, op))

    def test_no_byte_has_a_value_of_an_earlier_round(self):
        """A round may be left out: the two that remain must not agree in a byte either."""
        for ops in (["0211"], ["%04x" % (0x0210 + i) for i in range(40)]):
            p = pr.payloads_for(ops, 3)
            for a, b in ((0, 1), (1, 2), (0, 2)):
                for op in ops:
                    self.assertEqual(pr.unchanged([p[a], p[b]], op), [], (op, a, b))
        # where that cannot be had, the offsets are named: five values, counted up and down
        p = pr.payloads_for(["0211"], 3, 5)
        self.assertEqual([pr.unchanged(p[:2], "0211"), pr.unchanged(p, "0211")], [[2], []])

    def test_a_range_shorter_than_the_length_changes_as_many_bytes_as_it_can(self):
        p = pr.payloads_for(["0211", "0290"], 2, 16, 1, 4)
        self.assertEqual([pr.unchanged(p, op) for op in ("0211", "0290")], [[], []])
        p = pr.payloads_for(["0211", "0290"], 2, 64, 1, 2)          # two values: every second byte stays, about
        for op in ("0211", "0290"):
            self.assertLess(len(pr.unchanged(p, op)), 28)

    def test_several_opcodes_never_share_a_pattern(self):
        ops = ["%04x" % (0x0210 + i) for i in range(40)]
        p = pr.payloads_for(ops, 3)
        for r in p:
            self.assertEqual(sorted(r), ops)
            self.assertEqual(len(set(r.values())), len(ops))
            for v in r.values():
                self.assertEqual(sorted(v), list(range(1, 65)))     # every byte a value of its own
        self.assertNotEqual(p[0]["0211"], bytes(range(1, 65)))      # round 0 is a shuffle too
        # and the opcode decides, not its place in the list
        self.assertEqual(pr.payloads_for(list(reversed(ops)), 3), p)

    def test_opcodes_differ_even_when_there_are_hardly_enough_patterns(self):
        ops = ["%04x" % (0x0210 + i) for i in range(5)]
        for r in pr.payloads_for(ops, 4, 2, 1, 3):                  # six patterns for five opcodes
            self.assertEqual(len(set(r.values())), 5)
            for v in r.values():
                self.assertEqual(len(set(v)), 2)

    def test_the_same_arguments_give_the_same_patterns(self):
        p = pr.payloads_for(["0211", "0290"], 3, 16, 1, 200)
        self.assertEqual(pr.payloads_for(["0290", "0211"], 3, 16, 1, 200), p)
        self.assertNotEqual(pr.payloads_for(["0211", "0290"], 3, 16, 1, 201), p)
        self.assertNotEqual(pr.payloads_for(["0211", "0290"], 3)[0]["0290"], pr.payloads_for(["0211", "0213"], 3)[0]["0213"])

    def test_length_and_a_range_wider_than_the_length(self):
        p = pr.payloads_for(["0211"], 3, 4, 10, 200)
        self.assertEqual([p[0]["0211"], p[1]["0211"]], [bytes([10, 11, 12, 13]), bytes([200, 199, 198, 197])])
        self.assertEqual(len(set(p[2]["0211"])), 4)
        self.assertTrue(all(10 <= v <= 200 for v in p[2]["0211"]))
        for r in pr.payloads_for(["0211", "0290"], 3, 12, 0, 255):
            for v in r.values():
                self.assertEqual((len(v), len(set(v))), (12, 12))

    def test_a_range_shorter_than_the_length_repeats_evenly(self):
        p = pr.payloads_for(["0211"], 3, 10, 1, 4)
        self.assertEqual(p[0]["0211"], bytes([1, 2, 3, 4, 1, 2, 3, 4, 1, 2]))
        self.assertEqual(p[1]["0211"], bytes([4, 3, 2, 1, 4, 3, 2, 1, 4, 3]))
        self.assertEqual(sorted(p[2]["0211"]), [1, 1, 1, 2, 2, 2, 3, 3, 4, 4])
        for r in pr.payloads_for(["0211", "0290"], 3, 10, 1, 4):
            self.assertEqual(len(set(r.values())), 2)
            for v in r.values():
                self.assertEqual(sorted(v), [1, 1, 1, 2, 2, 2, 3, 3, 4, 4])

    def test_default_values(self):
        self.assertEqual(pr.default_values(64), (1, 64))
        self.assertEqual(pr.default_values(255), (1, 255))
        self.assertEqual(pr.default_values(1), (1, 2))              # one value would be no pattern
        p = pr.payloads_for(["0211"], 2, 1)
        self.assertEqual([p[0]["0211"], p[1]["0211"]], [b"\x01", b"\x02"])

    def test_opcodes_and_values_from_the_command_line(self):
        self.assertEqual(pr.parse_ops("290, 0211 0211"), ["0211", "0290"])
        for bad in ("zz", "12345", "01aa", "8211", ""):
            with self.assertRaises(ValueError, msg=bad):
                pr.parse_ops(bad)
        self.assertEqual(pr.parse_values("0-255"), (0, 255))
        for bad in ("5-5", "9-3", "1-256", "1", "a-b"):
            with self.assertRaises(ValueError, msg=bad):
                pr.parse_values(bad)


class Lines(unittest.TestCase):
    def test_header_and_text(self):
        self.assertEqual(pr.parse_line(line(1831, "AUDM", "VOL-", "[Vol::onInfo(120)]  onInfo :: Mode [0]")),
                         ("AUDM", "VOL-", "[Vol::onInfo(120)]  onInfo :: Mode [0]"))
        self.assertEqual(pr.parse_line("7 2026/11/17 06:45:33.215046 464713 038 MANG AB-- CD-- log info V 1 [x 5]"),
                         ("AB--", "CD--", "x 5"))
        self.assertEqual(pr.parse_line("7 2026/11/17 06:45:33.215046 464713 038 MANG AB-- CD-- control response N 1"),
                         ("AB--", "CD--", ""))

    def test_lines_without_a_header_are_not_log_lines(self):
        for bad in ("", "\n", "   the second line of a message 17\n", "Mode [1] :: Level [2]",
                    "x 2026/11/17 06:45:33.215046 464713 038 MANG AB-- CD-- log info V 1 [x]",
                    "7 17/11/2026 06:45:33.215046 464713 038 MANG AB-- CD-- log info V 1 [x]",
                    "7 2026/11/17 06:45:33.215046 ticks 038 MANG AB-- CD-- log info V 1 [x]",
                    "7 2026/11/17 06:45:33.215046 464713 038 MANG"):
            self.assertIsNone(pr.parse_line(bad), bad)

    def test_fields_and_template(self):
        self.assertEqual(pr.template("[Vol::onInfo(120)]  onInfo :: Mode [7] :: Level [0x1F]"),
                         ("[Vol::onInfo(#)]  onInfo :: Mode [#] :: Level [#]", [120, 7, 31]))
        self.assertEqual(pr.template("no number here"), ("no number here", []))
        self.assertEqual(pr.template(""), ("", []))
        self.assertEqual(pr.template("id007 0X0a 0xffffffff"), ("id# # #", [7, 10, 0xFFFFFFFF]))

    def test_clock_times_are_not_fields(self):
        self.assertEqual(pr.template("up at 06:45:33.215 and 23:59:59, 3 left"),
                         ("up at <time> and <time>, # left", [3]))
        self.assertEqual(pr.template("(2026-11-17)06:38:46.800"), ("(#-#-#)<time>", [2026, 11, 17]))
        # not a clock time: one digit, or more than three groups
        self.assertEqual(pr.template("6:45:33"), ("#:#:#", [6, 45, 33]))
        self.assertEqual(pr.template("00:11:22:33:44:55"), ("#:#:#:#:#:#", [0, 11, 22, 33, 44, 55]))

    def test_minus_signs_and_decimal_points_stay_text(self):
        self.assertEqual(pr.template("ret -5, gain a-3"), ("ret -#, gain a-#", [5, 3]))
        self.assertEqual(pr.template("v1.20.3 at 12.5 V, 800x480"),
                         ("v#.#.# at #.# V, #x#", [1, 20, 3, 12, 5, 800, 480]))

    def test_numbers_above_32_bits_are_one_value(self):
        tpl, values = pr.template("a 4294967295 b 4294967296 c 0x100000000 d %s e" % ("9" * 5000))
        self.assertEqual((tpl, values), ("a # b # c # d # e", [4294967295, pr.BIG, pr.BIG, pr.BIG]))

    def test_a_hash_of_the_text_is_not_a_field(self):
        tpl, values = pr.template("item #7 of 9 \\ 4")
        self.assertEqual((tpl, values), ("item \\## of # \\\\ #", [7, 9, 4]))
        self.assertEqual(pr.mark_field(tpl, 0), "item \\#<#> of # \\\\ #")
        self.assertEqual(pr.mark_field(tpl, 2), "item \\## of # \\\\ <#>")


class Scans(unittest.TestCase):
    def test_values_are_grouped_by_writer_and_template(self):
        s = pr.scan([line(0, "AAAA", "C1--", "x 1 y 2"), line(1, "AAAA", "C1--", "x 3 y 2"), "  not a log line 9\n",
                     line(2, "AAAA", "C2--", "x 1 y 2"), line(3, "BBBB", "C1--", "x 5 y 6"),
                     line(4, "AAAA", "C1--", "idle")])
        self.assertEqual(s.lines, 5)
        self.assertEqual(s.fields, {("AAAA", "C1--", "x # y #"): [{1, 3}, {2}], ("AAAA", "C2--", "x # y #"): [{1}, {2}],
                                    ("BBBB", "C1--", "x # y #"): [{5}, {6}]})

    def test_a_field_with_more_values_than_the_cap_is_dropped(self):
        s = pr.scan([line(i, "AAAA", "C1--", "n %d of 9, mode %d" % (i, i % 2)) for i in range(6)], cap=4)
        self.assertEqual(s.fields, {("AAAA", "C1--", "n # of #, mode #"): [None, {9}, {0, 1}]})
        s = pr.scan([line(i, "AAAA", "C1--", "n %d" % i) for i in range(4)], cap=4)
        self.assertEqual(s.fields, {("AAAA", "C1--", "n #"): [{0, 1, 2, 3}]})       # the cap itself is fine

    def test_only_the_templates_of_the_round_before_are_kept(self):
        first = pr.scan([line(0, "AAAA", "C1--", "x 1"), line(1, "AAAA", "C1--", "y 1")])
        s = pr.scan([line(0, "AAAA", "C1--", "x 2"), line(1, "AAAA", "C1--", "z 2")], keep=first.fields)
        self.assertEqual(s.fields, {("AAAA", "C1--", "x #"): [{2}]})

    def test_the_number_of_templates_is_bounded(self):
        lines = [line(i, "AAAA", "C1--", "%s %d" % ("abcdef"[i], i)) for i in range(6)] + [line(9, "AAAA", "C1--", "a 7")]
        s = pr.scan(lines, limit=4)
        self.assertEqual((len(s.fields), s.dropped), (4, 2))
        self.assertEqual(s.fields[("AAAA", "C1--", "a #")], [{0, 7}])


class Candidates(unittest.TestCase):
    def test_the_rule(self):
        k = lambda name: ("AAAA", "C1--", name)                                 # noqa: E731
        rounds = [
            {k("follows #"): [{1}], k("same #"): [{7}], k("two # #"): [{7}, {1}], k("over #"): [{1}], k("gone #"): [{1}],
             k("pair #"): [{0, 5}], k("late #"): [{5}]},
            {k("follows #"): [{64}], k("same #"): [{7}], k("two # #"): [{7}, {2}], k("over #"): [None], k("new #"): [{1}],
             k("pair #"): [{0, 5}], k("late #"): [{5}]},
            {k("follows #"): [{17}], k("same #"): [{7}], k("two # #"): [{7}, {3}], k("over #"): [{3}], k("gone #"): [{3}],
             k("pair #"): [{0, 5}], k("late #"): [{6}]},
        ]
        self.assertEqual(pr.candidates(rounds), [
            (k("follows #"), 0, [{1}, {64}, {17}]),
            (k("late #"), 0, [{5}, {5}, {6}]),                  # not the same value everywhere
            (k("pair #"), 0, [{0, 5}, {0, 5}, {0, 5}]),         # the same, but not a single value
            (k("two # #"), 1, [{1}, {2}, {3}]),                 # its first field is constant
        ])

    def test_a_constant_field_is_no_candidate_even_when_a_byte_has_its_value(self):
        p = [{"0211": bytes([7, 1])}, {"0211": bytes([7, 2])}]
        rounds = [{"round": r, "payloads": p[r], "lines": [line(0, "AAAA", "C1--", "level 7")]} for r in (0, 1)]
        result = pr.analyse(rounds)
        self.assertEqual((result["candidates"], result["opcodes"]["0211"]["fields"]), (0, []))


class Hypotheses(unittest.TestCase):
    P = [{"0211": bytes(range(1, 17))}, {"0211": bytes(range(16, 0, -1))}]

    def test_one_byte(self):
        self.assertEqual(pr.hypotheses([{3}, {14}], self.P), [("0211", "u8", 2)])
        self.assertEqual(pr.hypotheses([{16}, {1}], self.P), [("0211", "u8", 15)])

    def test_two_and_four_bytes_in_both_orders(self):
        self.assertEqual(pr.hypotheses([{0x0304}, {0x0E0D}], self.P), [("0211", "u16be", 2)])
        self.assertEqual(pr.hypotheses([{0x0403}, {0x0D0E}], self.P), [("0211", "u16le", 2)])
        self.assertEqual(pr.hypotheses([{0x05060708}, {0x0C0B0A09}], self.P), [("0211", "u32be", 4)])
        self.assertEqual(pr.hypotheses([{0x08070605}, {0x090A0B0C}], self.P), [("0211", "u32le", 4)])
        self.assertEqual(pr.hypotheses([{0x0D0E0F10}, {0x04030201}], self.P), [("0211", "u32be", 12)])   # the last four
        self.assertEqual(pr.expected(self.P[1]["0211"], "u16le", 14), 0x0102)

    def test_every_round_has_to_confirm(self):
        self.assertEqual(pr.hypotheses([{3}, {13}], self.P), [])
        self.assertEqual(pr.hypotheses([{3}, {3}], self.P), [])
        three = self.P + [{"0211": bytes([9, 9, 5] + [9] * 13)}]
        self.assertEqual(pr.hypotheses([{3}, {14}, {5}], three), [("0211", "u8", 2)])
        self.assertEqual(pr.hypotheses([{3}, {14}, {6}], three), [])

    def test_a_field_with_several_values_per_round(self):
        # logged with zeros before the reply came, and once more for another reason
        self.assertEqual(pr.hypotheses([{0, 3}, {0, 14, 99}], self.P), [("0211", "u8", 2)])
        # two bytes logged through one template
        self.assertEqual(pr.hypotheses([{3, 5}, {14, 12}], self.P), [("0211", "u8", 2), ("0211", "u8", 4)])

    def test_two_opcodes_that_fit_are_both_named(self):
        p = [{"0211": bytes([1, 2, 3, 4]), "0290": bytes([9, 1, 8, 7])},
             {"0211": bytes([4, 3, 2, 1]), "0290": bytes([5, 4, 6, 9])}]
        self.assertEqual(pr.hypotheses([{1}, {4}], p), [("0211", "u8", 0), ("0290", "u8", 1)])
        self.assertEqual(pr.hypotheses([{2}, {3}], p), [("0211", "u8", 1)])

    def test_a_byte_that_did_not_change_proves_nothing(self):
        """Five values counted up and down: byte 2 is 3 in both rounds, and so is a state that is
        0 and then 3 in every boot."""
        p = [{"0211": bytes([1, 2, 3, 4, 5])}, {"0211": bytes([5, 4, 3, 2, 1])}]
        self.assertEqual(pr.hypotheses([{0, 3}, {0, 3}], p), [])
        self.assertEqual(pr.hypotheses([{2, 3}, {4, 3}], p), [("0211", "u8", 1)])
        self.assertEqual(pr.unchanged(p, "0211"), [2])
        # a third round with another value there: the reading can be seen, and has to hold in it
        p.append({"0211": bytes([2, 1, 4, 5, 3])})
        self.assertEqual(pr.unchanged(p, "0211"), [])
        self.assertEqual(pr.hypotheses([{0, 3}, {0, 3}, {0, 4}], p), [("0211", "u8", 2)])
        self.assertEqual(pr.hypotheses([{0, 3}, {0, 3}, {0, 3}], p), [])
        # two bytes of which one changed are a number that changed
        self.assertEqual(pr.hypotheses([{0x0203}, {0x0403}], p[:2]), [("0211", "u16be", 1)])

    def test_a_zero_byte_makes_one_and_two_bytes_look_alike(self):
        p = [{"0211": bytes([0, 5, 9])}, {"0211": bytes([0, 6, 8])}]
        self.assertEqual(pr.hypotheses([{5}, {6}], p), [("0211", "u16be", 0), ("0211", "u8", 1)])


class Dumps(unittest.TestCase):
    P = bytes(range(1, 65))

    def test_the_whole_reply_or_its_start(self):
        text = "rx 8211 len 64: " + self.P.hex(" ")
        start, end, shown = pr.find_dump(text, self.P.hex())
        self.assertEqual((text[start:end], shown), (self.P.hex(" "), 64))
        text = "head " + self.P[:8].hex(" ") + " ... (56 more)"
        start, end, shown = pr.find_dump(text, self.P.hex())
        self.assertEqual((text[start:end], shown), (self.P[:8].hex(" "), 8))
        self.assertIsNone(pr.find_dump("head " + self.P[:7].hex(" ") + " ...", self.P.hex()))

    def test_spacing_case_and_0x_do_not_matter(self):
        p = bytes(range(0x3A, 0x4A))
        for text in ("d=" + p.hex(), "d=" + p.hex().upper(), "d=" + p.hex(":"), "d=" + ", ".join("0x%02X" % b for b in p),
                     "d=[" + "][".join("%02x" % b for b in p) + "]"):
            found_at = pr.find_dump(text, p.hex())
            self.assertIsNotNone(found_at, text)
            self.assertEqual(found_at[2], 16, text)
            self.assertIn(p.hex()[:16], pr.squeeze(text))               # the quick test agrees with the search
            self.assertEqual(text[found_at[0]:found_at[1]], text[2:].strip("[]"), text)     # the first 0x too
        # a letter that gets longer in lower case does not move the place
        text = "\u0130\u0130 d=" + p.hex(" ").upper() + " end"
        start, end, shown = pr.find_dump(text, p.hex())
        self.assertEqual((text[start:end], shown), (p.hex(" ").upper(), 16))

    def test_a_line_that_only_logs_parsed_values_is_no_dump(self):
        self.assertIsNone(pr.find_dump("Mode [1] :: Level [2] 3 4 5 6 7 8", self.P.hex()))

    def test_scan_reports_who_dumps_which_opcode(self):
        a, b = self.P, bytes(range(64, 0, -1))
        s = pr.scan([line(0, "MICM", "RX--", "rx 8211 len 64: " + a.hex(" ")),
                     line(1, "MICM", "RX--", "rx 8290 len 64: " + b[:16].hex(" ") + " ..."),
                     line(2, "MICM", "RX--", "rx 8213 len 4: 01 02 03 04"),
                     line(3, "AUDM", "VOL-", "raw " + a.hex().upper()),
                     line(4, "DISP", "LCD-", "got " + " ".join("0x%02X" % x for x in b[:9]) + " 0x00 (10)")],
                    {"0211": a, "0290": b})
        self.assertEqual(s.dumps, {("0211", "MICM", "RX--", "rx # len #: <reply>"): 64,
                                   ("0290", "MICM", "RX--", "rx # len #: <reply> ..."): 16,
                                   ("0211", "AUDM", "VOL-", "raw <reply>"): 64,
                                   ("0290", "DISP", "LCD-", "got <reply> # (#)"): 9})

    def test_the_micom_daemons_own_wire_lines_are_no_consumer(self):
        a = self.P
        s = pr.scan([line(0, "MANG", "MMUS", "READ Data( 69 ) aa 82 11 40 " + a.hex(" ") + " 5b"),
                     line(1, "MANG", "MMUS", "WRITE Data( 5 ) aa 02 11 00 b9"),
                     line(2, "MANG", "MMUS", "<Ask> [writeToMicom] Ask CMD:  0x211"),
                     line(3, "BT--", "BTUI", "SoundVolume : " + a.hex())], {"0211": a})
        self.assertEqual(s.dumps, {("0211", "BT--", "BTUI", "SoundVolume : <reply>"): 64})
        self.assertEqual([k[2] for k in s.fields if k[1] == "MMUS"], ["<Ask> [writeToMicom] Ask CMD:  #"])
        self.assertEqual(s.lines, 4)

    def test_short_replies_are_not_searched_for(self):
        s = pr.scan([line(0, "MICM", "RX--", "rx 8211 len 2: 01 02")], {"0211": b"\x01\x02"})
        self.assertEqual(s.dumps, {})
        s = pr.scan([line(0, "MICM", "RX--", "rx 8211 len 4: 01 02 03 04")], {"0211": b"\x01\x02\x03\x04"})
        self.assertEqual(s.dumps, {("0211", "MICM", "RX--", "rx # len #: <reply>"): 4})


class Analysis(unittest.TestCase):
    def rounds(self, plan, numbers=None):
        return [{"round": n, "payloads": plan[n], "asked": {"0211": 2, "0290": 1}, "lines": iter(boot_log(plan[n], n))}
                for n in (numbers or range(len(plan)))]

    def test_three_rounds_two_opcodes(self):
        plan = pr.payloads_for(["0211", "0290"], 3)
        result = pr.analyse(self.rounds(plan))
        self.assertEqual(found(result, "0211"), FIELDS_0211)
        self.assertEqual(found(result, "0290"), FIELDS_0290)
        mode = result["opcodes"]["0211"]["fields"][0]
        self.assertEqual(mode["template"], "[Vol::onInfo(#)]  onInfo :: Mode [#] :: Level [#]")
        self.assertEqual(mode["ctid"], "VOL-")
        self.assertEqual(mode["values"], [[0, plan[r]["0211"][0]] for r in range(3)])
        self.assertEqual(mode["expected"], [plan[r]["0211"][0] for r in range(3)])
        self.assertEqual((mode["ambiguous"], mode["also"]), (False, []))
        self.assertFalse([f for op in result["opcodes"].values() for f in op["fields"] if f["ambiguous"]])
        self.assertEqual(result["opcodes"]["0211"]["raw"],
                         [{"apid": "MICM", "ctid": "RX--", "template": "rx # len #: <reply>", "rounds": [0, 1, 2],
                           "bytes": 64}])
        self.assertEqual(result["opcodes"]["0290"]["raw"], [])
        self.assertEqual(result["opcodes"]["0211"]["asked"], [2, 2, 2])
        self.assertEqual((result["rounds"], result["lines"], result["length"], result["byte_values"]),
                         ([0, 1, 2], [20, 20, 20], 64, 64))
        self.assertEqual(result["payloads"], [{op: p.hex() for op, p in r.items()} for r in plan])
        json.dumps(result)                                          # nothing in it that JSON cannot carry

    def test_one_opcode_and_a_round_left_out(self):
        plan = pr.payloads_for(["0211"], 3)
        result = pr.analyse(self.rounds(plan, [0, 2]))
        self.assertEqual(result["rounds"], [0, 2])
        self.assertEqual(found(result, "0211"), FIELDS_0211)
        self.assertEqual(result["opcodes"]["0211"]["fields"][1]["values"], [[0, 2], [0, plan[2]["0211"][1]]])

    def test_an_opcode_nobody_logs(self):
        plan = pr.payloads_for(["0211", "0213"], 2)
        result = pr.analyse([{"round": n, "payloads": plan[n], "asked": {"0211": 1, "0213": 0},
                              "lines": boot_log(plan[n], n)} for n in (0, 1)])
        self.assertEqual(result["opcodes"]["0213"], {"asked": [0, 0], "fields": [], "raw": [], "untested": []})
        self.assertEqual(len(result["opcodes"]["0211"]["fields"]), 2)

    def test_a_field_that_fits_two_opcodes_is_listed_with_both(self):
        plan = [{"0211": bytes([1, 2, 3, 4]), "0290": bytes([9, 1, 8, 7])},
                {"0211": bytes([4, 3, 2, 1]), "0290": bytes([5, 4, 6, 9])}]
        result = pr.analyse([{"round": n, "payloads": plan[n],
                              "lines": [line(0, "AUDM", "VOL-", "Mode [%d]" % plan[n]["0211"][0])]} for n in (0, 1)])
        a, b = result["opcodes"]["0211"]["fields"], result["opcodes"]["0290"]["fields"]
        self.assertEqual([(f["offset"], f["ambiguous"], f["also"]) for f in a], [(0, True, ["0290 u8 @1"])])
        self.assertEqual([(f["offset"], f["ambiguous"], f["also"]) for f in b], [(1, True, ["0211 u8 @0"])])
        self.assertEqual(result["opcodes"]["0211"]["asked"], [None, None])

    def test_a_number_that_takes_the_values_on_its_own_is_marked(self):
        """A state that is 1, 2 and 3 in every boot, and a reply whose byte 0 stays within that."""
        plan = [{"0211": bytes([1, 9])}, {"0211": bytes([2, 8])}, {"0211": bytes([3, 7])}]
        texts = ["state 1", "state 2", "state 3"]
        rounds = [{"round": n, "payloads": plan[n],
                   "lines": [line(i, "SYSM", "ST--", t) for i, t in enumerate(texts)]
                   + [line(9, "AUDM", "VOL-", "Level [%d]" % plan[n]["0211"][1]), line(10, "AUDM", "VOL-", "Level [0]")]}
                  for n in range(3)]
        result = pr.analyse(rounds)
        self.assertEqual([(f["offset"], f["apid"], f["weak"], f["values"]) for f in result["opcodes"]["0211"]["fields"]],
                         [(0, "SYSM", True, [[1, 2, 3]] * 3), (1, "AUDM", False, [[0, 9], [0, 8], [0, 7]])])
        text = "\n".join(pr.table(result, {}))
        self.assertRegex(text, r"\n +0  u8 ~ +SYSM ")
        self.assertRegex(text, r"\n +1  u8 +AUDM ")
        self.assertIn("\n~  a value expected in one round was also seen in another one", text)
        self.assertNotIn("\n?  ", text)

    def test_a_number_that_never_changes_is_not_laid_on_a_byte_that_did_not_change(self):
        plan = pr.payloads_for(["0211"], 2, 5)                      # 1 2 3 4 5, then 5 4 3 2 1
        rounds = [{"round": n, "payloads": plan[n],
                   "lines": [line(0, "SYSM", "ST--", "state 0"), line(1, "SYSM", "ST--", "state 3"),
                             line(2, "AUDM", "VOL-", "Level [%d]" % plan[n]["0211"][1])]} for n in (0, 1)]
        result = pr.analyse(rounds)
        self.assertEqual(found(result, "0211"), [(1, "u8", "AUDM", 0)])
        self.assertEqual(result["opcodes"]["0211"]["untested"], [2])
        text = "\n".join(pr.table(result, {}))
        self.assertIn("\n    not tested: offset 2 (the same value in every round analysed)\n", text)
        # nothing of the kind in a run whose patterns differ everywhere
        plan = pr.payloads_for(["0211", "0290"], 3)
        result = pr.analyse([{"round": n, "payloads": plan[n], "lines": boot_log(plan[n], n)} for n in (0, 2)])
        self.assertEqual([o["untested"] for o in result["opcodes"].values()], [[], []])
        self.assertNotIn("not tested", "\n".join(pr.table(result, {})))

    def test_follows(self):
        self.assertTrue(pr.follows([{1}, {64}, {17}], [1, 64, 17]))
        self.assertTrue(pr.follows([{0, 1}, {0, 64}, {0, 17}], [1, 64, 17]))
        self.assertTrue(pr.follows([{1}, {64}, {1}], [1, 64, 1]))                # the same byte value twice is fine
        self.assertFalse(pr.follows([{1, 2}, {1, 2}], [1, 2]))
        self.assertFalse(pr.follows([{1}, {1, 2}], [1, 2]))
        self.assertFalse(pr.follows([{1, 2, 3}, {2}, {3}], [1, 2, 3]))

    def test_many_rows_for_one_reading_are_cut_in_the_table_and_the_marked_ones_come_last(self):
        plan = [{"0211": bytes([1, 9])}, {"0211": bytes([2, 8])}]
        rounds = [{"round": n, "payloads": plan[n],
                   "lines": [line(i, "SYSM", "ST%02d" % (i // 2), "state %d" % (1 + i % 2)) for i in range(18)]
                   + [line(99, "ZZZZ", "VOL-", "Mode [%d]" % plan[n]["0211"][0])]} for n in range(2)]
        result = pr.analyse(rounds)
        fields = result["opcodes"]["0211"]["fields"]
        self.assertEqual([(f["apid"], f["weak"]) for f in fields], [("ZZZZ", False)] + [("SYSM", True)] * 9)
        text = "\n".join(pr.table(result, {}))
        self.assertEqual((text.count("ZZZZ"), text.count("SYSM")), (1, 5))
        self.assertRegex(text, r"ST04 .*\n +\(4 more for u8 at 0: result.json has them\)\n\n")

    def test_chance(self):
        self.assertEqual(pr.chance(1, 64, 64, 2), 64)
        self.assertEqual(pr.chance(1, 64, 64, 3), 4096)
        self.assertEqual(pr.chance(40, 64, 64, 3), 102)
        self.assertIsNone(pr.chance(40, 64, 64, 2))                 # 40 opcodes, two rounds: more likely than not

    def test_table(self):
        plan = pr.payloads_for(["0211", "0213", "0290"], 3)
        rounds = self.rounds(plan)
        for r in rounds:
            r["asked"] = {"0211": 2, "0213": 0, "0290": 1}
        text = "\n".join(pr.table(pr.analyse(rounds), {"0211": "AskVolumeInfo"}))
        self.assertIn("0211 AskVolumeInfo   asked per round: 2 / 2 / 2", text)
        self.assertIn("onInfo :: Mode [<#>] :: Level [#]", text)
        self.assertIn("onInfo :: Mode [#] :: Level [<#>]", text)
        self.assertRegex(text, r"\n +4  u16be +DISP  LCD-  [0-9]+ / [0-9]+ / [0-9]+ +bright=<#> step #\n")
        self.assertRegex(text, r"\n +0  u8 +AUDM  VOL-  0,[0-9]+ / 0,[0-9]+ / 0,[0-9]+ ")
        self.assertIn("raw reply, 64 bytes, logged by MICM RX-- in round 0, 1, 2: rx # len #: <reply>", text)
        self.assertRegex(text, r"0213   asked per round: 0 / 0 / 0\n    no field found \(the firmware did not ask")
        self.assertIn("A row rests on 3 rounds", text)
        self.assertNotIn("third round", text)
        self.assertIn("about one in 1365 fits a single byte", text)

    def test_table_of_two_rounds_and_an_ambiguous_field(self):
        plan = [{"0211": bytes([1, 2, 3, 4]), "0290": bytes([9, 1, 8, 7])},
                {"0211": bytes([4, 3, 2, 1]), "0290": bytes([5, 4, 6, 9])}]
        result = pr.analyse([{"round": n, "payloads": plan[n],
                              "lines": [line(0, "AUDM", "VOL-", "Mode [%d]" % plan[n]["0211"][0])]} for n in (0, 1)])
        text = "\n".join(pr.table(result, {}))
        self.assertIn("u8 ?", text)
        self.assertIn("? also fits: 0290 u8 @1", text)
        self.assertIn("0211   asked per round: - / -", text)
        self.assertIn("a third round makes that unlikely", text)


# ---- the rounds, with a stand-in for the unit ---------------------------------------------------
class Clock:
    def __init__(self):
        self.t, self.slept = T0, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


class FakeUnit:
    """The unit and its emulator as probe_reply.Unit shows them.  A reset writes what the emulator
    would write to its trace: the mark, the requests of the boot, the launcher's boot-complete
    20 s later.  The log that is "pulled" is what boot_log() makes of the replies in force."""

    def __init__(self, run, clock):
        self.run, self.clock = run, clock
        self.trace = os.path.join(run, "mcu.trace.jsonl")
        self.calls, self.overrides, self.boots, self.booted = [], {}, 0, T0 - 500
        self.never_boots, self.marks = set(), True              # boots (from 0) that do not complete
        self.silent_boots = set()                               # boots that leave no log line
        self.state = (True, json.dumps({"state": {}, "boot": 1, "connected": True}))
        self.placeholders = (True, "0211 AskVolumeInfo                      12  default_ask=12\n"
                                   "0290 AskLCDSetInfoValue                 3  default_ask=3\n")
        self.fail, self.on_collect = {}, None                   # command -> answer; called before a collection
        self.remote = []                                        # files in the unit's /tmp
        self.write([{"t": T0 - 501, "boot": 0, "dir": "mark", "name": "emulator-start"},
                    {"t": T0 - 500, "boot": 1, "dir": "mark", "name": "connected"},
                    {"t": T0 - 495, "boot": 1, "dir": "rx", "op": "0211", "name": "", "len": 0, "data": ""},
                    {"t": T0 - 480, "boot": 1, "dir": "rx", "op": "0191", "name": "", "len": 1, "data": "01"}])

    def write(self, records):
        with open(self.trace, "a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def mcu(self, *words):
        self.calls.append(words)
        cmd = words[0]
        if cmd in self.fail and (len(words) < 2 or words[1] in self.fail[cmd][0]):
            return False, self.fail[cmd][1]
        if cmd == "state":
            return self.state
        if cmd == "placeholders":
            return self.placeholders
        if cmd == "reply":
            self.overrides[words[1]] = bytes.fromhex(words[2])
        elif cmd == "unset":
            self.overrides.pop(words[1], None)
        elif cmd == "reset":
            t, n = self.clock.t, self.boots
            self.boots, self.booted = n + 1, t
            recs = [{"t": t, "boot": n + 2, "dir": "mark", "name": "reset-done"}] if self.marks else []
            if n not in self.never_boots:
                for op in sorted(self.overrides):                   # 0211 is asked twice per boot
                    ask = {"t": t + 3, "boot": n + 2, "dir": "rx", "op": op, "name": "", "len": 0, "data": ""}
                    recs += [ask] * (2 if op == "0211" else 1)
                recs.append({"t": t + 20, "boot": n + 2, "dir": "rx", "op": "0191", "name": "", "len": 1, "data": "01"})
            self.write(recs)
        else:
            raise AssertionError("not a command of the emulator: %r" % (words,))
        return True, "ok"

    df = "/dev/mapper/log_data_enc\n                        495268    268479    196581  58% /log_data\n"

    def guest(self, script, timeout=40):
        self.calls.append(("guest", script.split()[0]))
        if script.startswith("rm -f "):
            self.remote.remove(script[len("rm -f "):].strip("'"))
            return 0, ""
        if " df -k " in script:
            return 0, self.df
        if self.on_collect:
            st = self.on_collect()
            if st:
                return st, ""
        m = re.search(r"out='([^']+)'", script)
        self.remote.append(m.group(1))
        return 0, "@uptime %d\n@bootlocal 2026/11/17 06:45:01\n@end\n" % (self.clock.t - self.booted)

    def pull(self, path, dst):
        self.calls.append(("pull", path))
        if "pull" in self.fail:
            return False, self.fail["pull"][1]
        assert path in self.remote, "pulled what the unit does not have"
        with gzip.open(os.path.join(dst, os.path.basename(path)), "wt") as f:
            f.writelines([] if self.boots - 1 in self.silent_boots else boot_log(self.overrides, self.boots - 1))
        return True, ""

    def emulator_commands(self):
        return [" ".join(c[:2]) for c in self.calls if c[0] not in ("guest", "pull")]


class RunCase(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.run_dir = os.path.join(self.d, "run-a")
        os.mkdir(self.run_dir)
        open(os.path.join(self.run_dir, "sh.sock"), "w").close()
        self.out = os.path.join(self.d, "out")
        self.clock = Clock()
        self.unit = FakeUnit(self.run_dir, self.clock)

    def main(self, args, run="", unit=None):
        """(status, stdout, stderr) of the program; RUN is the test's run directory unless given."""
        made = []

        def make(run_dir):
            made.append(run_dir)
            return unit or self.unit
        env = dict(os.environ)
        env.pop("RUN", None)
        if run is not None:                                         # None: no RUN at all
            env["RUN"] = run or self.run_dir
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(pr, "Unit", make), mock.patch.dict(os.environ, env, clear=True), \
                redirect_stdout(out), redirect_stderr(err):
            st = pr.main(args, sleep=self.clock.sleep, clock=self.clock)
        self.made = made
        return st, out.getvalue(), err.getvalue()

    def files(self, d=None):
        return sorted(os.listdir(d or self.out))


class Rounds(RunCase):
    def test_a_complete_run(self):
        st, out, err = self.main(["--ops", "0211,0290", "--out", self.out])
        self.assertEqual((st, err), (0, ""), out)
        self.assertEqual(self.made, [self.run_dir])
        plan = pr.payloads_for(["0211", "0290"], 3)
        # the commands the emulator got, in their order
        self.assertEqual(self.unit.emulator_commands(),
                         ["state"] + ["reply 0211", "reply 0290", "reset"] * 3 + ["unset 0211", "unset 0290"])
        self.assertEqual([c[2] for c in self.unit.calls if c[0] == "reply"],
                         [plan[r][op].hex() for r in range(3) for op in ("0211", "0290")])
        # in between: the log of each boot, collected after the settle time, removed in the unit
        self.assertEqual([c[0] for c in self.unit.calls],
                         ["state"] + ["reply", "reply", "reset", "guest", "pull", "guest"] * 3 + ["unset", "unset"])
        self.assertEqual([c[1] for c in self.unit.calls if c[0] == "guest"],
                         ["B='/usr/src/vmkit/bin/busybox';", "rm"] * 3)
        self.assertEqual(self.clock.slept, [40.0] * 3)
        self.assertEqual((self.unit.overrides, self.unit.remote), ({}, []))
        self.assertEqual(self.files(), round_files(0, 1, 2))
        with open(os.path.join(self.out, "round-1.json")) as f:
            r1 = json.load(f)
        self.assertEqual(r1["ops"], {"0211": {"payload": plan[1]["0211"].hex(), "asked": 2},
                                     "0290": {"payload": plan[1]["0290"].hex(), "asked": 1}})
        self.assertEqual((r1["round"], r1["log"], r1["lines"], r1["boot_start"], r1["boot_complete_s"]),
                         (1, "round-1.txt.gz", 20, "2026/11/17 06:45:01", 20.0))
        with open(os.path.join(self.out, "result.json")) as f:
            result = json.load(f)
        self.assertEqual(found(result, "0211"), FIELDS_0211)
        self.assertEqual(found(result, "0290"), FIELDS_0290)
        self.assertEqual(result["opcodes"]["0211"]["asked"], [2, 2, 2])
        self.assertIn("probing 2 opcodes (0211 0290) in 3 rounds", out)
        self.assertIn("onInfo :: Mode [<#>] :: Level [#]", out)
        self.assertIn("A row rests on 3 rounds", out)
        self.assertIn("removed again", out)
        self.assertIn("tools/mcuctl.sh reset", out)                 # the unit is left in a probe boot

    def test_the_trace_written_before_the_reset_does_not_count(self):
        """The boot-complete of the boot that was running is in the trace too."""
        self.unit.never_boots = {0, 1}
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--out", self.out, "--boot-timeout", "30"])
        self.assertEqual(st, 1)
        self.assertEqual(err.count("no boot-complete (0191) within 30 s"), 2)
        self.assertIn("nothing to analyse", err)

    def test_a_round_that_never_boots_is_left_out(self):
        self.unit.never_boots = {1}
        st, out, err = self.main(["--ops", "0211,0290", "--out", self.out])
        self.assertEqual(st, 2)
        self.assertIn("round 1 is left out: no boot-complete (0191) within 180 s of the reset", err)
        self.assertEqual(self.clock.slept.count(1.0), 180)          # polled once a second until then
        self.assertEqual(self.files(), round_files(0, 2))
        with open(os.path.join(self.out, "result.json")) as f:
            result = json.load(f)
        self.assertEqual(result["rounds"], [0, 2])
        self.assertEqual(found(result, "0211"), FIELDS_0211)
        self.assertIn("A row rests on 2 rounds", out)
        self.assertIn("a third round makes that unlikely", out)
        self.assertEqual(self.unit.emulator_commands()[-2:], ["unset 0211", "unset 0290"])
        self.assertEqual(self.unit.overrides, {})

    def test_one_round_left_is_nothing_to_analyse(self):
        self.unit.never_boots = {0}
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--out", self.out])
        self.assertEqual(st, 1)
        self.assertIn("1 usable round", err)
        self.assertEqual(self.files(), ["round-1.json", "round-1.txt.gz"])

    def test_an_emulator_that_writes_no_mark_for_the_reset(self):
        self.unit.marks = False
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--out", self.out, "--settle", "5"])
        self.assertEqual((st, err), (0, ""))
        with open(os.path.join(self.out, "round-0.json")) as f:
            self.assertEqual(json.load(f)["ops"]["0211"]["asked"], 2)

    def test_a_reply_that_is_refused(self):
        self.unit.fail["reply"] = (("0290",), "error: no")
        st, out, err = self.main(["--ops", "0211,0290", "--out", self.out])
        self.assertEqual(st, 1)
        self.assertEqual(err.count("is left out: reply 0290: error: no"), 3)
        # no reset without the replies; both opcodes are unset, the refused one too
        self.assertEqual(self.unit.emulator_commands(),
                         ["state"] + ["reply 0211", "reply 0290"] * 3 + ["unset 0211", "unset 0290"])
        self.assertEqual((self.unit.overrides, self.files()), ({}, []))
        self.assertNotIn("probe boot", out)                         # the unit was not reset: it is as it was

    def test_a_reset_that_fails(self):
        self.unit.fail["reset"] = ((), "unknown command")
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--out", self.out])
        self.assertEqual(st, 1)
        self.assertEqual(err.count("is left out: reset: unknown command"), 2)
        self.assertEqual(self.unit.emulator_commands()[-1], "unset 0211")
        self.assertEqual(self.unit.overrides, {})

    def test_unset_after_ctrl_c(self):
        def interrupt():
            if self.unit.boots == 2:
                raise KeyboardInterrupt
        self.unit.on_collect = interrupt
        st, out, err = self.main(["--ops", "0211,0290", "--out", self.out])
        self.assertEqual(st, 130)
        self.assertIn("interrupted", err)
        self.assertIn("tools/mcuctl.sh reset", err)                 # the unit was reset for a round
        self.assertEqual(self.unit.emulator_commands()[-3:], ["reset", "unset 0211", "unset 0290"])
        self.assertEqual(self.unit.overrides, {})
        self.assertEqual(self.files(), ["round-0.json", "round-0.txt.gz"])
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_unset_after_ctrl_c_while_waiting_for_the_boot(self):
        self.unit.never_boots = {0}
        sleep = self.clock.sleep

        def interrupted_sleep(s):
            sleep(s)
            if len(self.clock.slept) == 5:
                raise KeyboardInterrupt
        self.clock.sleep = interrupted_sleep
        st, out, err = self.main(["--ops", "0211", "--out", self.out])
        self.assertEqual(st, 130)
        self.assertEqual(self.unit.emulator_commands(), ["state", "reply 0211", "reset", "unset 0211"])

    def test_unset_when_the_program_is_terminated(self):
        def terminate():
            os.kill(os.getpid(), signal.SIGTERM)
            for _ in range(1000):                                   # the handler runs within these
                pass
        self.unit.on_collect = terminate
        with self.assertRaises(SystemExit) as e:
            self.main(["--ops", "0211", "--out", self.out])
        self.assertEqual(e.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(self.unit.emulator_commands()[-1], "unset 0211")
        self.assertEqual(self.unit.overrides, {})
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_unset_when_the_terminal_is_closed(self):
        def hangup():
            os.kill(os.getpid(), signal.SIGHUP)
            for _ in range(1000):                                   # the handler runs within these
                pass
        self.unit.on_collect = hangup
        with self.assertRaises(SystemExit) as e:
            self.main(["--ops", "0211,0290", "--out", self.out])
        self.assertEqual(e.exception.code, 128 + signal.SIGHUP)
        self.assertEqual(self.unit.emulator_commands()[-2:], ["unset 0211", "unset 0290"])
        self.assertEqual(self.unit.overrides, {})
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_DFL)

    def test_a_hangup_that_is_to_be_ignored_stays_ignored(self):
        """Started with nohup: the run goes on, and the program does not take the signal over."""
        seen = []
        self.unit.on_collect = lambda: seen.append(signal.getsignal(signal.SIGHUP))
        old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, old)
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--out", self.out])
        self.assertEqual((st, seen), (0, [signal.SIG_IGN] * 2))
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_every_reply_is_unset_before_a_failure_is_reported(self):
        """The report may fail itself (no terminal left to write to): the other replies are removed first."""
        self.unit.fail["unset"] = (("0211",), "error: no")
        self.unit.overrides = {"0211": b"x", "0290": b"y"}

        def gone(msg):
            raise OSError("no terminal")
        with mock.patch.object(pr, "warn", gone), self.assertRaises(OSError):
            pr.remove_overrides(self.unit, ["0211", "0290"])
        self.assertEqual(self.unit.emulator_commands(), ["unset 0211", "unset 0290"])
        self.assertEqual(sorted(self.unit.overrides), ["0211"])

    def test_an_unset_that_fails_is_said(self):
        self.unit.fail["unset"] = (("0290",), "mcuctl: no emulator on x")
        st, out, err = self.main(["--ops", "0211,0290", "--rounds", "2", "--out", self.out])
        self.assertEqual(st, 0)
        self.assertIn("!! the reply set for 0290 could NOT be removed (mcuctl: no emulator on x)", err)
        self.assertIn("tools/mcuctl.sh unset 0290", err)
        self.assertNotIn("0211 could NOT", err)
        self.assertNotIn("removed again", out)
        self.assertEqual(sorted(self.unit.overrides), ["0290"])

    def test_a_log_that_cannot_be_collected(self):
        self.unit.on_collect = lambda: 125 if self.unit.boots == 1 else 0
        st, out, err = self.main(["--ops", "0211", "--out", self.out])
        self.assertEqual(st, 2)
        self.assertIn("round 0 is left out: the log could not be collected in the unit (observer shell status 125)", err)
        self.assertEqual(self.files(), round_files(1, 2))

    def test_a_boot_without_a_log_line(self):
        """It would take every template out of the analysis."""
        self.unit.silent_boots = {1}
        st, out, err = self.main(["--ops", "0211", "--out", self.out])
        self.assertEqual(st, 2)
        self.assertIn("round 1 is left out: no log line of this boot was collected\n", err)
        self.assertEqual(self.files(), round_files(0, 2))

    def test_a_boot_without_a_log_line_on_a_full_log_partition_says_so(self):
        self.unit.silent_boots = {1}
        self.unit.df = "/dev/mapper/log_data_enc\n                        495268    491172         0 100% /log_data\n"
        st, out, err = self.main(["--ops", "0211", "--out", self.out])
        self.assertEqual(st, 2)
        self.assertIn("no log line of this boot was collected - the unit's log partition is full", err)
        self.assertIn("tools/logcap.sh", err)

    def test_a_log_that_cannot_be_pulled(self):
        self.unit.fail["pull"] = ((), "!! does not fit the exchange disk")
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--out", self.out])
        self.assertEqual(st, 1)
        self.assertIn("the log could not be copied out of the unit (!! does not fit the exchange disk)", err)
        self.assertEqual((self.files(), self.unit.remote), ([], []))        # nothing half done, here or there

    def test_a_unit_that_restarted_on_its_own(self):
        """Not in the emulator's trace: the unit is younger than the time since its boot-complete."""
        def restarted():
            if self.unit.boots == 1:
                self.unit.booted = self.clock.t - 3
        self.unit.on_collect = restarted
        st, out, err = self.main(["--ops", "0211", "--out", self.out])
        self.assertEqual(st, 2)
        self.assertIn("round 0 is left out: the unit restarted on its own after boot-complete (it is up for 3 s)", err)
        self.assertNotIn("round-0.txt.gz", self.files())

    def test_a_unit_that_is_reset_again_or_stopped(self):
        sleep = self.clock.sleep

        def settle(s):
            sleep(s)
            if s == 40.0 and self.unit.boots == 1:
                self.unit.write([{"t": self.clock.t, "boot": 3, "dir": "mark", "name": "reset-done"}])
            if s == 40.0 and self.unit.boots == 2:
                self.unit.write([{"t": self.clock.t, "boot": 3, "dir": "mark", "name": "disconnected"}])
        self.clock.sleep = settle
        st, out, err = self.main(["--ops", "0211", "--rounds", "4", "--out", self.out])
        self.assertEqual(st, 2)
        self.assertIn("round 0 is left out: the unit was reset again after boot-complete", err)
        self.assertIn("round 1 is left out: the unit was stopped or started anew", err)
        self.assertEqual(self.files(), round_files(2, 3))


class TraceReading(unittest.TestCase):
    def test_boot_progress(self):
        done = {"t": 100.0, "dir": "mark", "name": "reset-done"}
        ask = {"t": 103.0, "dir": "rx", "op": "0211"}
        complete = {"t": 120.0, "dir": "rx", "op": "0191"}
        self.assertEqual(pr.boot_progress([], 99.0), (None, None, None))
        self.assertEqual(pr.boot_progress([done, ask], 99.0), (100.0, None, None))
        self.assertEqual(pr.boot_progress([done, ask, complete, dict(complete, t=150.0)], 99.0), (100.0, 120.0, None))
        # a frame of the boot before, handled after the reset was asked for: not this boot's
        self.assertEqual(pr.boot_progress([dict(complete, t=99.5), done, ask], 99.0), (100.0, None, None))
        # a second reset: the boot that counts is the last one
        self.assertEqual(pr.boot_progress([done, complete, dict(done, t=130.0)], 99.0), (130.0, None, None))
        # without a mark the time decides
        self.assertEqual(pr.boot_progress([dict(complete, t=98.0)], 99.0), (None, None, None))
        self.assertEqual(pr.boot_progress([complete], 99.0), (None, 120.0, None))
        for name in ("disconnected", "connected", "emulator-start"):
            gone = {"t": 101.0, "dir": "mark", "name": name}
            self.assertTrue(pr.boot_progress([done, gone, complete], 99.0)[2], name)

    def test_asked_counts_are_of_the_last_boot(self):
        recs = [{"t": 1, "dir": "rx", "op": "0211"}, {"t": 2, "dir": "mark", "name": "reset-done"},
                {"t": 3, "dir": "rx", "op": "0211"}, {"t": 4, "dir": "rx", "op": "0211"},
                {"t": 4, "dir": "tx", "op": "8211"}, {"t": 5, "dir": "rx", "op": "0213"}]
        self.assertEqual(pr.asked_counts(recs, ["0211", "0290"]), {"0211": 2, "0290": 0})

    def test_read_trace_from_an_offset(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "mcu.trace.jsonl")
        with open(path, "w") as f:
            f.write('{"t": 1, "dir": "mark", "name": "connected"}\n')
        start = pr.trace_size(path)
        with open(path, "a") as f:
            f.write('{"t": 2.5, "dir": "rx", "op": "0191"}\nnot json\n[1]\n{"dir": "rx"}\n{"t": 3, "dir": "rx", "op": "02')
        self.assertEqual(pr.read_trace(path, start), [{"t": 2.5, "dir": "rx", "op": "0191"}])
        self.assertEqual(len(pr.read_trace(path)), 2)
        self.assertEqual(pr.read_trace(os.path.join(d, "none")), [])
        with self.assertRaises(pr.NotStarted):
            pr.trace_size(os.path.join(d, "none"))

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_a_trace_that_cannot_be_read_is_said_before_the_reset(self):
        """Waiting for a boot-complete in a file that cannot be opened would end as "no boot-complete"."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        unit = FakeUnit(d, Clock())
        os.chmod(unit.trace, 0)
        with self.assertRaisesRegex(pr.NotStarted, "trace cannot be read"):
            pr.run_round(unit, 0, {"0211": b"\x01\x02"}, d, 0, 30, [], unit.clock.sleep, unit.clock)
        self.assertEqual(unit.emulator_commands(), ["reply 0211"])       # no reset


class Refusals(RunCase):
    def refused(self, args, expect, **kw):
        st, out, err = self.main(args, **kw)
        self.assertEqual(st, 1, err)
        self.assertIn(expect, err)
        self.assertTrue(err.startswith("!! "), err)
        self.assertEqual([c for c in self.unit.calls if c[0] in ("reply", "reset", "unset", "guest", "pull")], [])
        self.assertFalse(os.path.exists(self.out))

    def test_the_default_run_directory(self):
        for run in (None, os.path.join(ROOT, "run"), os.path.join(ROOT, "tools", "..", "run")):
            self.refused(["--ops", "0211", "--out", self.out], "Use RUN=<dir>", run=run)
            self.assertEqual((self.made, self.unit.calls), ([], []))       # nothing was asked of anything

    def test_no_unit(self):
        os.unlink(os.path.join(self.run_dir, "sh.sock"))
        self.refused(["--ops", "0211", "--out", self.out], "no unit is running in " + self.run_dir)
        self.assertEqual(self.made, [])

    def test_an_emulator_that_does_not_answer(self):
        self.unit.state = (False, "mcuctl: no emulator on x")
        self.refused(["--ops", "0211", "--out", self.out], "does not answer (mcuctl: no emulator on x)")
        self.unit.state = (True, "ok")
        self.refused(["--ops", "0211", "--out", self.out], "not understood")
        self.unit.state = (True, json.dumps({"boot": 1, "connected": False}))
        self.refused(["--ops", "0211", "--out", self.out], "has no unit connected")

    def test_no_placeholders_to_probe(self):
        self.unit.placeholders = (True, "(no placeholder answers yet)")
        self.refused(["--out", self.out], "lists no placeholder answers yet")
        self.unit.placeholders = (False, "mcuctl: no answer from the emulator")
        self.refused(["--placeholders", "--out", self.out], "does not list its placeholders")

    def test_a_directory_with_the_rounds_of_an_earlier_run(self):
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--out", self.out])
        self.assertEqual(st, 0, err)
        before = self.files()
        self.unit.calls = []
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--out", self.out])
        self.assertEqual(st, 1)
        self.assertIn("holds the rounds of an earlier run", err)
        self.assertEqual((self.unit.calls, self.files()), ([("state",)], before))

    def test_arguments_that_cannot_be_used(self):
        for args, expect in ((["--rounds", "1"], "two at least"), (["--ops", "01aa"], "reset request"),
                             (["--ops", "8211"], "bit 15"), (["--ops", "02zz"], "hex digits"),
                             (["--values", "5-5"], "LO-HI"), (["--length", "0"], "1 to 255"),
                             (["--length", "256"], "1 to 255"),
                             (["--cap", "0"], "--cap"), (["--frob"], "--frob"), (["--rounds", "x"], "--rounds"),
                             (["--analyse", self.d, "--ops", "0211"], "--analyse takes")):
            st, out, err = self.main(args)
            self.assertEqual(st, 1, args)
            self.assertIn(expect, err, args)
            self.assertIn("python3 mcu/probe_reply.py --analyse DIR", err)       # the usage follows
            self.assertEqual((self.made, self.unit.calls), ([], []), args)


class Options(RunCase):
    def test_placeholders_are_the_default(self):
        st, out, err = self.main(["--rounds", "2", "--out", self.out])
        self.assertEqual((st, err), (0, ""))
        self.assertIn("probing 2 opcodes (0211 0290) in 2 rounds: 64 bytes per reply, values 1-64", out)
        self.assertEqual(self.unit.emulator_commands()[:3], ["state", "placeholders", "reply 0211"])

    def test_placeholders_and_named_opcodes_together(self):
        st, out, err = self.main(["--placeholders", "--ops", "0213", "--rounds", "2", "--out", self.out])
        self.assertEqual(st, 0, err)
        self.assertIn("probing 3 opcodes (0211 0213 0290)", out)

    def test_the_placeholder_list(self):
        answer = ("0211 AskVolumeInfo                      12  default_ask=12\n"
                  "0105 SetSysUpmReset                     2  echo=2\n"
                  "02f0                                    1  default_ask=1\n"
                  "0266 AskHWRTCInfo                       4  dynamic=4\n"
                  "(no placeholder answers yet)\n")
        self.assertEqual(pr.placeholder_ops(answer), ["0105", "0211", "02f0"])
        self.assertEqual(pr.placeholder_ops("(no placeholder answers yet)"), [])

    def test_length_values_and_settle(self):
        st, out, err = self.main(["--ops", "0211", "--rounds", "2", "--length", "8", "--values", "100-107",
                                  "--settle", "7", "--out", self.out])
        self.assertEqual(st, 0, err)
        self.assertEqual([c[2] for c in self.unit.calls if c[0] == "reply"], ["6465666768696a6b", "6b6a696867666564"])
        self.assertEqual(self.clock.slept, [7.0, 7.0])
        with open(os.path.join(self.out, "result.json")) as f:
            result = json.load(f)
        self.assertEqual(found(result, "0211"), FIELDS_0211)
        self.assertEqual(result["opcodes"]["0211"]["raw"][0]["bytes"], 8)

    def test_the_default_place_of_the_results(self):
        st, out, err = self.main(["--ops", "0211", "--rounds", "2"])
        self.assertEqual(st, 0, err)
        made = [n for n in os.listdir(self.run_dir) if n.startswith("probe-")]
        self.assertEqual(made, ["probe-20270115-080000"])           # UTC, from the clock at the start
        self.assertIn("result.json", self.files(os.path.join(self.run_dir, made[0])))

    def test_results_inside_the_repository_get_a_warning(self):
        """Only the path is looked at here: the directory cannot be made, so nothing is written."""
        inside = os.path.join(ROOT, "mcu", "no-such-directory", "x")
        with mock.patch.object(pr.os, "makedirs", side_effect=PermissionError("not here")):
            st, out, err = self.main(["--ops", "0211", "--out", inside])
            self.assertEqual(st, 1)
            self.assertIn("is inside the repository", err)
            self.assertIn("cannot be used for the results (not here)", err)
            st, out, err = self.main(["--ops", "0211", "--out", self.out])
            self.assertEqual(st, 1)
            self.assertNotIn("inside the repository", err)
        self.assertFalse(os.path.exists(os.path.dirname(inside)))
        self.assertEqual([c for c in self.unit.calls if c[0] != "state"], [])
        # what git does not look into is fine
        for path, inside in (("/repo/mcu/x", True), ("/repo", True), ("/repo/run/a/probe-1", False),
                             ("/repo/run", False), ("/repo/build/x", False), ("/repo/runs/x", True),
                             ("/repository/x", False), ("/tmp/x", False)):
            self.assertEqual(pr.in_repository(path, "/repo"), inside, path)


class AnalyseAgain(RunCase):
    def collected(self, rounds="3"):
        st, out, err = self.main(["--ops", "0211,0290", "--rounds", rounds, "--out", self.out])
        self.assertEqual(st, 0, err)
        with open(os.path.join(self.out, "result.json")) as f:
            first = json.load(f)
        os.unlink(os.path.join(self.out, "result.json"))
        self.unit.calls = []
        return out, first

    def analyse(self, *more):
        """Without RUN and with nothing to talk to."""
        st, out, err = self.main(["--analyse", self.out] + list(more), run=None)
        self.assertEqual((self.made, self.unit.calls), ([], []))
        return st, out, err

    def test_the_rounds_of_an_earlier_run(self):
        printed, first = self.collected()
        st, out, err = self.analyse()
        self.assertEqual((st, err), (0, ""))
        with open(os.path.join(self.out, "result.json")) as f:
            self.assertEqual(json.load(f), first)
        self.assertIn(out, printed)                                 # the same table as after the run
        self.assertIn("written: " + os.path.join(self.out, "result.json"), out)

    def test_another_cap(self):
        self.collected()
        st, out, err = self.analyse("--cap", "1")
        self.assertEqual(st, 0, err)
        with open(os.path.join(self.out, "result.json")) as f:
            result = json.load(f)
        # Mode and Level show two values per boot (0 first): over a cap of 1
        self.assertEqual((result["cap"], found(result, "0211")), (1, []))
        self.assertEqual(len(found(result, "0290")), 3)
        self.assertIn("no field found", out)

    def test_a_round_without_its_log_is_left_out(self):
        self.collected()
        os.unlink(os.path.join(self.out, "round-1.txt.gz"))
        st, out, err = self.analyse()
        self.assertEqual(st, 0)
        self.assertIn("round-1.json: no log of this round", err)
        with open(os.path.join(self.out, "result.json")) as f:
            self.assertEqual(json.load(f)["rounds"], [0, 2])

    def test_too_few_rounds(self):
        self.collected("2")
        with open(os.path.join(self.out, "round-1.json"), "w") as f:
            f.write("{")
        st, out, err = self.analyse()
        self.assertEqual(st, 1)
        self.assertIn("round-1.json is not usable", err)
        self.assertIn("holds 1 usable round: two at least are needed", err)
        self.assertNotIn("result.json", self.files())

    def test_a_log_that_is_cut_off(self):
        self.collected("2")
        path = os.path.join(self.out, "round-1.txt.gz")
        with open(path, "rb") as f:
            data = f.read()
        with open(path, "wb") as f:
            f.write(data[:len(data) // 2])
        st, out, err = self.analyse()
        self.assertEqual(st, 1)
        self.assertIn("cannot be read", err)

    def test_rounds_of_two_runs_in_one_directory(self):
        self.collected("2")
        with open(os.path.join(self.out, "round-1.json")) as f:
            j = json.load(f)
        j["ops"]["0213"] = j["ops"].pop("0290")
        with open(os.path.join(self.out, "round-1.json"), "w") as f:
            json.dump(j, f)
        st, out, err = self.analyse()
        self.assertEqual(st, 1)
        self.assertIn("not of one run", err)

    def test_no_such_directory(self):
        st, out, err = self.main(["--analyse", os.path.join(self.d, "none")], run=None)
        self.assertEqual(st, 1)
        self.assertTrue(err.startswith("!! "), err)


# ---- a round against the emulator itself ---------------------------------------------------------
class WithTheEmulator(unittest.TestCase):
    """The commands, answers and trace records the harness builds on, taken from mcu/mcu_emu.py
    itself instead of a stand-in: the emulator runs in this process, its UART is a list, the reset
    through QMP is replaced, and the "unit" asks for 0211 and reports boot-complete when the
    harness sleeps."""

    def setUp(self):
        sys.path.insert(0, os.path.join(ROOT, "mcu"))
        self.addCleanup(sys.path.remove, os.path.join(ROOT, "mcu"))
        try:
            import mcu_emu
        except Exception as e:                                      # another package's file, maybe in the making
            self.skipTest("mcu/mcu_emu.py cannot be loaded: %s" % e)
        self.mcu_emu = mcu_emu
        self.d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        rules = os.path.join(self.d, "rules.json")
        with open(rules, "w") as f:
            json.dump({"default_ask": "00 " * 64, "replies": {}, "periodic": [], "set_with_reply": ["0105"]}, f)
        self.clock, self.sent, self.resets = Clock(), [], []
        self.emu = mcu_emu.Emulator(self.d, rules, out=None, clock=self.clock)
        self.addCleanup(self.emu.close)
        self.emu.poll_rules()
        self.emu.attach(types.SimpleNamespace(sendall=self.sent.append))
        patch = mock.patch.object(mcu_emu, "qmp_reset", lambda path, timeout=2.0: self.resets.append(path))
        patch.start()
        self.addCleanup(patch.stop)

    def unit(self):
        """probe_reply.Unit with the emulator's control commands answered as tools/mcuctl.sh does."""
        fake, emu = FakeUnit(self.d, self.clock), self.emu

        def mcu(*words):
            fake.calls.append(words)
            answer = emu.ctl_command(" ".join(words))
            bad = answer.startswith("error:") or answer.strip() in ("not connected", "unknown command")
            return not bad, answer.strip()
        fake.mcu = mcu
        return fake

    def boot(self, s):
        """What the unit does while the harness waits for it (the settle time of these tests is 0)."""
        self.clock.t += s
        if s:
            self.emu.feed(self.mcu_emu.frame(0x0211) + self.mcu_emu.frame(0x0191, b"\x01"))

    def test_state_and_placeholders(self):
        unit = self.unit()
        ok, answer = unit.mcu("state")
        self.assertEqual((ok, json.loads(answer)["connected"]), (True, True))
        self.emu.feed(self.mcu_emu.frame(0x0211) + self.mcu_emu.frame(0x0105, b"\x01") + self.mcu_emu.frame(0x0290))
        ok, answer = unit.mcu("placeholders")
        self.assertEqual((ok, pr.placeholder_ops(answer)), (True, ["0105", "0211", "0290"]))

    def test_a_round(self):
        unit, touched = self.unit(), []
        self.emu.feed(self.mcu_emu.frame(0x0211) + self.mcu_emu.frame(0x0191, b"\x01"))      # the boot before
        payloads = pr.payloads_for(["0211", "0290"], 2)[1]
        with redirect_stdout(io.StringIO()):
            pr.run_round(unit, 1, payloads, self.d, 0, 30, touched, self.boot, self.clock)
        self.assertEqual(touched, ["0211", "0290"])
        self.assertEqual(self.resets, [os.path.join(self.d, "qmp.sock")])
        # the unit got the pattern as the reply to its request
        self.assertEqual(self.sent[-1], self.mcu_emu.frame(0x8211, payloads["0211"]))
        with open(os.path.join(self.d, "round-1.json")) as f:
            j = json.load(f)
        self.assertEqual(j["ops"], {"0211": {"payload": payloads["0211"].hex(), "asked": 1},
                                    "0290": {"payload": payloads["0290"].hex(), "asked": 0}})
        self.assertEqual(j["boot_complete_s"], 1.0)
        with redirect_stdout(io.StringIO()):
            self.assertTrue(pr.remove_overrides(unit, touched))
        self.assertEqual(self.emu.overrides, {})

    def test_a_reset_the_emulator_cannot_do(self):
        def refuse(path, timeout=2.0):
            raise ConnectionRefusedError("no monitor")
        with mock.patch.object(self.mcu_emu, "qmp_reset", refuse):
            with self.assertRaisesRegex(pr.NotStarted, "^reset: error: reset not done"):
                pr.run_round(self.unit(), 0, {"0211": bytes(range(1, 65))}, self.d, 0, 30, [], self.boot, self.clock)

    def test_what_the_emulator_takes_no_reply_for_is_refused_before(self):
        for op in ("01aa", "8211"):
            self.assertFalse(self.unit().mcu("reply", op, "00")[0])
            with self.assertRaises(ValueError):
                pr.parse_ops(op)


# ---- the tools the program calls, and what it runs in the unit ----------------------------------
class Tools(unittest.TestCase):
    def unit(self, status=0, stdout="ok\n", stderr=""):
        self.ran = []

        def runner(argv, **kw):
            self.ran.append((argv, kw))
            if isinstance(status, Exception):
                raise status
            return types.SimpleNamespace(returncode=status, stdout=stdout, stderr=stderr)
        return pr.Unit("/somewhere/run-a", runner)

    def test_the_emulator_through_mcuctl(self):
        u = self.unit()
        self.assertEqual(u.mcu("reply", "0211", "0102"), (True, "ok"))
        argv, kw = self.ran[0]
        self.assertEqual(argv, [os.path.join(ROOT, "tools", "mcuctl.sh"), "reply", "0211", "0102"])
        self.assertEqual(kw["env"]["RUN"], "/somewhere/run-a")
        self.assertEqual(u.trace, "/somewhere/run-a/mcu.trace.jsonl")
        self.assertEqual(self.unit(1, "", "sudo: noise\nerror: 8211 has bit 15 set\n").mcu("reply", "8211"),
                         (False, "error: 8211 has bit 15 set"))
        self.assertEqual(self.unit(1, "", "").mcu("state"), (False, "mcuctl.sh ended with status 1"))
        self.assertEqual(self.unit(OSError("no such file")).mcu("state"), (False, "no such file"))
        self.assertEqual(self.unit(subprocess.TimeoutExpired("mcuctl.sh", 60)).mcu("state")[0], False)

    def test_the_unit_through_guest_and_pull(self):
        u = self.unit(3, "@nolog\n")
        self.assertEqual(u.guest("echo x; exit 3", 300), (3, "@nolog\n"))
        self.assertEqual(self.ran[0][0], [os.path.join(ROOT, "tools", "guest.sh"), "--timeout", "300", "echo x; exit 3"])
        u = self.unit(0, "files now in out: 1\n")
        self.assertEqual(u.pull("/tmp/a.gz", "/host/dir"), (True, ""))
        self.assertEqual(self.ran[0][0], [os.path.join(ROOT, "tools", "pull.sh"), "/tmp/a.gz", "/host/dir"])
        self.assertEqual(self.ran[0][1]["env"]["RUN"], "/somewhere/run-a")
        self.assertEqual(self.unit(1, "", "!! the unit is not running\n").pull("/tmp/a.gz", "/host/dir"),
                         (False, "!! the unit is not running"))

    def test_the_program_runs_no_tool_when_it_is_only_loaded(self):
        r = subprocess.run([sys.executable, "-B", "-c", "import sys; sys.argv = ['x', '--no-such-option']\n"
                            "sys.path.insert(0, %r); import probe_reply; print('loaded')" % os.path.join(ROOT, "mcu")],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "loaded\n", ""))


class CollectScript(unittest.TestCase):
    def test_it_is_valid_shell(self):
        p = subprocess.run(["sh", "-n", "-c", pr.collect_script("/tmp/x y.gz")], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_sections(self):
        self.assertEqual(pr.sections("noise\r\n@uptime 61\r\n@bootlocal 2026/11/17 06:45:01\n@end\n"),
                         {"uptime": "61", "bootlocal": "2026/11/17 06:45:01", "end": ""})

    @unittest.skipUnless(all(shutil.which(t) for t in ("sh", "awk", "gzip", "find", "xargs", "sort", "cut", "date")),
                         "needs the usual shell tools")
    def test_on_the_host_with_stand_ins(self):
        """The script itself, with a "busybox" that runs the host's tools and a "dlt-convert" that
        prints the files: the lines of the running boot (here: the host's) are kept."""
        d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        bindir, logdir = os.path.join(d, "bin"), os.path.join(d, "log dir")
        os.mkdir(bindir)
        os.mkdir(logdir)
        # the converter gets one file per call: it gives up at a file that a reset cut off
        for name, body in (("busybox", 'exec "$@"'),
                           ("dlt-convert", '[ "$1" = -a ] && [ $# = 2 ] || exit 9; exec cat "$2"')):
            with open(os.path.join(bindir, name), "w") as f:
                f.write("#!/bin/sh\n%s\n" % body)
            os.chmod(os.path.join(bindir, name), 0o755)
        kept = [line(1, "AAAA", "C1--", "of this boot 1", "2099/01/01 00:00:00.000001"),
                line(2, "AAAA", "C1--", "of this boot 2", "2099/01/01 00:00:01.000001")]
        with open(os.path.join(logdir, "t.0000000002.dlt"), "w") as f:
            f.writelines([line(0, "AAAA", "C1--", "of an earlier boot", "1999/01/01 00:00:00.000001"), kept[0],
                          "   the second line of a message 2099/01/01 00:00:00.5 x\n"])
        with open(os.path.join(logdir, "t.0000000003.dlt"), "w") as f:
            f.writelines([kept[1]])
        with open(os.path.join(logdir, "t.0000000001.dlt"), "w") as f:          # not changed since 2001
            f.writelines([line(9, "AAAA", "C1--", "an old file", "2099/01/01 00:00:00.000001")])
        os.utime(os.path.join(logdir, "t.0000000001.dlt"), (10 ** 9, 10 ** 9))
        with open(os.path.join(logdir, "other.txt"), "w") as f:
            f.writelines([line(9, "AAAA", "C1--", "not a log file", "2099/01/01 00:00:00.000001")])
        remote = os.path.join(d, "out file.txt.gz")
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", ""))
        p = subprocess.run(["sh", "-c", pr.collect_script(remote, os.path.join(bindir, "busybox"), logdir)],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        s = pr.sections(p.stdout)
        self.assertTrue(s["uptime"].isdigit() and "end" in s, p.stdout)
        self.assertRegex(s["bootlocal"], r"^[0-9]{4}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}$")
        self.assertEqual(list(pr.log_lines(remote)), kept)
        self.assertEqual(pr.count_lines(remote), 2)
        # no log directory: said, and nothing written
        os.unlink(remote)
        script = pr.collect_script(remote, os.path.join(bindir, "busybox"), os.path.join(d, "none"))
        p = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 3)
        self.assertIn("nolog", pr.sections(p.stdout))
        self.assertFalse(os.path.exists(remote))


if __name__ == "__main__":
    unittest.main()
