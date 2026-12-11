"""Tests for tools/bootinfo.py: decoding and changing the 35-byte boot info, and the comparison
with config/unit.conf.  No unit, no firmware."""
import contextlib
import importlib.util
import io
import os
import shutil
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("bootinfo", os.path.join(ROOT, "tools", "bootinfo.py"))
bi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bi)

ASCENDING = bytes(range(1, 36))            # the first pattern the positions were read with


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        st = bi.main(argv)
    return st, out.getvalue(), err.getvalue()


class Fields(unittest.TestCase):
    def test_the_pattern_decodes_to_what_the_applications_reported(self):
        d = {name: v for name, v, _, _ in bi.decode(ASCENDING)[0]}
        self.assertEqual(d["booting_type"], 1)
        self.assertEqual((d["buyer"], d["eco"]), (3, 0))                  # byte 2 = 0x03: -by:3 -et:0
        self.assertEqual((d["vehicle"], d["country"]), (4, 5))
        self.assertEqual(d["system_variant"], 101124105)                  # 06 07 08 09
        self.assertEqual((d["display_type"], d["language"], d["time_format"], d["product_number"]), (13, 27, 30, 35))

    def test_the_reverse_pattern(self):
        d = {name: v for name, v, _, _ in bi.decode(bytes(35 - i for i in range(35)))[0]}
        self.assertEqual((d["buyer"], d["eco"]), (1, 32))                 # byte 2 = 0x21: -by:1 -et:32
        self.assertEqual(d["system_variant"], 505224219)
        self.assertEqual((d["language"], d["product_number"]), (9, 1))

    def test_fields_do_not_overlap_and_lie_inside(self):
        seen = {}
        for name, at, size, mask, shift, status, what in bi.FIELDS:
            self.assertIn(status, ("established", "inferred"))
            self.assertLessEqual(at + size, bi.LENGTH)
            for i in range(at, at + size):
                bits = 0xFF if mask is None else mask
                self.assertEqual(seen.get(i, 0) & bits, 0, name)
                seen[i] = seen.get(i, 0) | bits

    def test_bytes_no_field_covers_are_listed(self):
        rest = dict(bi.decode(ASCENDING)[1])
        self.assertEqual(rest[15], 16)
        self.assertNotIn(13, rest)                  # the car's states at boot
        self.assertNotIn(26, rest)
        self.assertNotIn(2, rest)

    def test_wrong_length(self):
        with self.assertRaises(ValueError):
            bi.decode(bytes(34))
        with self.assertRaises(ValueError):
            bi.encode(bytes(36), {})


class Encode(unittest.TestCase):
    def test_one_field_changes_only_its_bits(self):
        base = bytes([0xFF] * 35)
        out = bi.encode(base, {"buyer": 2})
        self.assertEqual(out[2], 0xFA)
        self.assertEqual(out[:2] + out[3:], base[:2] + base[3:])
        out = bi.encode(base, {"can_type": 1})
        self.assertEqual(out[32], 0x7F)

    def test_round_trip_of_every_field(self):
        for f in bi.FIELDS:
            top, step = bi.limit(f)
            for v in (0, step, top):
                out = bi.encode(bytes(35), {f[0]: v})
                self.assertEqual(bi.get(out, f), v, f[0])

    def test_wide_field_is_big_endian(self):
        self.assertEqual(bi.encode(bytes(35), {"system_variant": 0x01020304})[5:9], bytes([1, 2, 3, 4]))

    def test_values_that_do_not_fit(self):
        for name, v in (("buyer", 8), ("eco", 4), ("eco", 256), ("can_type", 4), ("country", 256), ("country", -1)):
            with self.assertRaises(ValueError, msg="%s=%d" % (name, v)):
                bi.encode(bytes(35), {name: v})
        with self.assertRaises(ValueError):
            bi.encode(bytes(35), {"colour": 1})


class Shipped(unittest.TestCase):
    def test_the_shipped_boot_info_agrees_with_unit_conf(self):
        lines, bad = bi.check(bi.shipped(), bi.unit_conf(os.path.join(ROOT, "config", "unit.conf")))
        self.assertEqual(bad, 0, lines)
        self.assertEqual(sum(1 for l in lines if l.startswith("ok")), len(bi.UNIT_CONF))

    def test_a_difference_is_found(self):
        lines, bad = bi.check(bi.encode(bi.shipped(), {"country": 7}), {"car_type": 38, "country": 5, "eco_type": 3})
        self.assertEqual(bad, 1)
        self.assertTrue(any(l.startswith("!!") and "country" in l for l in lines))
        self.assertTrue(any(l.startswith("?") and "lcd_type" in l for l in lines))
        self.assertTrue(any("not compared" in l and "eco_type=3" in l for l in lines))

    def test_unit_conf_parsing(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        p = os.path.join(d, "unit.conf")
        with open(p, "w") as f:
            f.write('# x\nUNECE=${UNECE:-1}\nMICOM_PARAMS="micom.oem_type=0 micom.car_type=38 micom.optUNECE=$UNECE"\n')
        self.assertEqual(bi.unit_conf(p), {"oem_type": 0, "car_type": 38})
        with open(p, "w") as f:
            f.write("X=1\n")
        with self.assertRaises(ValueError):
            bi.unit_conf(p)

    def test_shipped_falls_back_to_rules_json(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        os.mkdir(os.path.join(d, "mcu"))
        with self.assertRaises(ValueError):
            bi.shipped(d)
        with open(os.path.join(d, "mcu", "rules.json"), "w") as f:
            f.write('{"replies": {"0201": "%s"}}' % " ".join("%02x" % b for b in ASCENDING))
        self.assertEqual(bi.shipped(d), ASCENDING)
        with open(os.path.join(d, "mcu", "protocol.json"), "w") as f:
            f.write('{"requests": {"0201": {"reply": "%s"}}}' % ("00 " * 35).strip())
        self.assertEqual(bi.shipped(d), bytes(35))


class CommandLine(unittest.TestCase):
    def test_decode_and_set(self):
        st, out, err = run(["decode"] + ["%02x" % b for b in ASCENDING])
        self.assertEqual(st, 0, err)
        self.assertIn("language        27", out)
        st, out, err = run(["set", "language=4", "buyer=0x2", "--base"] + ["00"] * 35)
        self.assertEqual(st, 0, err)
        b = bytes.fromhex(out.replace(" ", ""))
        self.assertEqual((b[26], b[2]), (4, 2))
        st, out, err = run(["decode", out.strip()])
        self.assertEqual(st, 0, err)

    def test_errors(self):
        for argv in (["set"], ["set", "language"], ["set", "language=x"], ["set", "eco=4"], ["decode", "zz"],
                     ["decode", "00"], ["frob"], ["set", "language=1", "--base", "00"]):
            st, out, err = run(argv)
            self.assertEqual(st, 1, argv)
            self.assertTrue(err)
            self.assertEqual(out, "")

    def test_no_arguments_shows_the_shipped_one_and_check_passes(self):
        st, out, err = run([])
        self.assertEqual(st, 0, err)
        self.assertIn("vehicle         38", out)
        self.assertEqual(run(["check"])[0], 0)


if __name__ == "__main__":
    unittest.main()
