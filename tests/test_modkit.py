"""Tests for tools/modkit.py, the helpers for customizations, and for the example mod.  The
"firmware" is a made-up tree in a temporary directory."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("modkit", os.path.join(ROOT, "tools", "modkit.py"))
mk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mk)

QML = "import QtQuick 2.0\nItem {\n    id: root\n    Text { text: \"one\" }\n    Text { text: \"two\" }\n}\n"


class Case(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.fw, self.out = os.path.join(self.d, "fw"), os.path.join(self.d, "out")
        self.write("app/share/AppX/qml/Main.qml", QML)
        self.write("app/share/AppX/qml/Other.qml", "Item {}\n")
        self.write("app/plugins/P/qml/P.qml", "Item {}\n")
        self.mod = mk.Mod(["mod.py", self.fw, self.out])

    def write(self, rel, text):
        p = os.path.join(self.fw, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", newline="") as f:
            f.write(text)

    def result(self, rel="app/share/AppX/qml/Main.qml"):
        with open(os.path.join(self.out, "root", rel), newline="") as f:
            return f.read()


class Edits(Case):
    def test_anchored_edits(self):
        f = self.mod.edit("app/share/AppX/qml/Main.qml")
        f.insert_after("id: root", "\n    property int added: 1")
        f.insert_before('Text { text: "two" }', "// before two\n    ")
        f.replace('text: "one"', 'text: "1"')
        f.append_in_root("    Rectangle { }")
        self.mod.write(say=lambda m: None)
        self.assertEqual(self.result(), "import QtQuick 2.0\nItem {\n    id: root\n    property int added: 1\n"
                         "    Text { text: \"1\" }\n    // before two\n    Text { text: \"two\" }\n    Rectangle { }\n}\n")

    def test_replace_between_keeps_the_anchors(self):
        f = self.mod.edit("app/share/AppX/qml/Main.qml")
        f.replace_between("id: root\n", "\n}\n", "    // everything inside replaced")
        self.mod.write(say=lambda m: None)
        self.assertEqual(self.result(), "import QtQuick 2.0\nItem {\n    id: root\n    // everything inside replaced\n}\n")

    def test_regex_anchor(self):
        f = self.mod.edit("app/share/AppX/qml/Main.qml")
        f.replace(r'text: "o\w+"', 'text: "uno"', regex=True)
        self.mod.write(say=lambda m: None)
        self.assertIn('Text { text: "uno" }', self.result())

    def test_an_anchor_that_is_not_there_once_stops_the_mod(self):
        f = self.mod.edit("app/share/AppX/qml/Main.qml")
        for anchor, n in (("Text {", 2), ("not there", 0)):
            for edit in (f.insert_after, f.insert_before, f.replace):
                with self.assertRaises(mk.ModError) as e:
                    edit(anchor, "x")
                self.assertIn("is there %d times, not once" % n, str(e.exception))
                self.assertIn("Main.qml", str(e.exception))
        with self.assertRaises(mk.ModError):
            f.insert_after("", "x")
        with self.assertRaises(mk.ModError):
            f.replace_between("id: root", "Text {", "x")          # the end anchor is there twice after the start
        self.assertEqual(f.text, QML)                              # nothing was changed on the way

    def test_an_earlier_edit_can_make_an_anchor_ambiguous(self):
        f = self.mod.edit("app/share/AppX/qml/Main.qml")
        f.insert_after("id: root", "\n    // id: root again")
        with self.assertRaises(mk.ModError):
            f.insert_after("id: root", "x")

    def test_append_in_root_needs_a_closing_brace_at_the_end(self):
        self.write("app/share/AppX/qml/Odd.qml", "Item {}\n// trailing comment\n")
        with self.assertRaises(mk.ModError):
            self.mod.edit("app/share/AppX/qml/Odd.qml").append_in_root("x")

    def test_expect_pins_the_firmware_file(self):
        import hashlib
        f = self.mod.edit("app/share/AppX/qml/Main.qml")
        f.expect(hashlib.sha256(QML.encode()).hexdigest().upper())
        with self.assertRaises(mk.ModError) as e:
            f.expect("00" * 32)
        self.assertIn("not the file this mod was written for", str(e.exception))

    def test_line_endings_and_odd_bytes_survive(self):
        raw = b"Item {\r\n    // caf\xe9 \xff\r\n}\r\n"
        p = os.path.join(self.fw, "app/share/AppX/qml/Crlf.qml")
        with open(p, "wb") as f:
            f.write(raw)
        self.mod.edit("app/share/AppX/qml/Crlf.qml").append_in_root("    Text {}")
        self.mod.write(say=lambda m: None)
        with open(os.path.join(self.out, "root/app/share/AppX/qml/Crlf.qml"), "rb") as f:
            self.assertEqual(f.read(), b"Item {\r\n    // caf\xe9 \xff\r\n    Text {}\n}\r\n")


class TheMod(Case):
    def test_files(self):
        self.assertEqual(self.mod.files("app/share/*/qml*/*.qml"), ["app/share/AppX/qml/Main.qml", "app/share/AppX/qml/Other.qml"])
        self.assertEqual(len(self.mod.files()), 3)

    def test_missing_and_outside_files(self):
        for path in ("app/share/AppX/qml/Nope.qml", "../outside.qml"):
            with self.assertRaises(mk.ModError):
                self.mod.edit(path)

    def test_write_records_what_was_done(self):
        said = []
        self.mod.edit("/app/share/AppX/qml/Main.qml").append_in_root("    Text {}")
        self.mod.add("images/logo.txt", "a file of the mod's own")
        self.mod.write(say=said.append)
        self.assertEqual(said, ["  1 firmware file changed, 1 file of its own"])
        with open(os.path.join(self.out, "images", "logo.txt")) as f:
            self.assertEqual(f.read(), "a file of the mod's own")
        with open(os.path.join(self.out, "modkit.json")) as f:
            j = json.load(f)
        self.assertEqual(j["own"], ["images/logo.txt"])
        self.assertEqual((j["files"][0]["file"], j["files"][0]["edits"]),
                         ("app/share/AppX/qml/Main.qml", [{"edit": "append_in_root", "anchor": "the last closing brace"}]))
        self.assertEqual(len(j["files"][0]["firmware_sha256"]), 64)
        self.assertFalse(os.path.exists(os.path.join(self.out, "root/app/share/AppX/qml/Other.qml")))

    def test_a_file_opened_and_not_changed_is_a_mistake(self):
        self.mod.edit("app/share/AppX/qml/Main.qml")
        with self.assertRaises(mk.ModError) as e:
            self.mod.write(say=lambda m: None)
        self.assertIn("opened but not changed", str(e.exception))
        self.assertFalse(os.path.exists(os.path.join(self.out, "root")))

    def test_own_files_stay_out_of_root(self):
        for bad in ("root/x.qml", "../x", "/abs/x", "modkit.json", "root"):
            with self.assertRaises(mk.ModError, msg=bad):
                self.mod.add(bad, b"x")

    def test_usage(self):
        with self.assertRaises(SystemExit):
            mk.Mod(["mod.py"])


class Example(Case):
    def run_example(self, env):
        e = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "tools"), PYTHONDONTWRITEBYTECODE="1")
        e.pop("HELLO_QML", None)
        e.update(env)
        return subprocess.run([sys.executable, os.path.join(ROOT, "docs", "examples", "mod-hello", "mod.py"), self.fw, self.out],
                              capture_output=True, text=True, env=e)

    def test_without_a_file_it_lists_candidates_and_changes_nothing(self):
        p = self.run_example({})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("app/share/AppX/qml/Main.qml", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.out, "root")))

    def test_with_a_file_it_adds_its_item_inside_the_outermost_one(self):
        p = self.run_example({"HELLO_QML": "app/share/AppX/qml/Main.qml"})
        self.assertEqual(p.returncode, 0, p.stderr)
        text = self.result()
        self.assertTrue(text.startswith(QML[:-2]))
        self.assertIn('text: "hello from a mod"', text)
        self.assertTrue(text.rstrip().endswith("}"))
        self.assertEqual(text.count("{"), text.count("}"))

    def test_the_example_has_no_firmware_text(self):
        with open(os.path.join(ROOT, "docs", "examples", "mod-hello", "mod.py")) as f:
            src = f.read()
        self.assertNotIn("insert_after", src)
        self.assertNotIn("replace(", src)


class CommandLine(unittest.TestCase):
    def test_usage_and_missing_record(self):
        for argv in ([], ["new"], ["new", "../x"], ["frob", "x"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(mk.main(argv), 1)
            self.assertIn("tools/modkit.py new <name>", err.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(mk.main(["record", "no-such-mod-%d" % os.getpid()]), 1)
        self.assertIn("no record", err.getvalue())

    def test_the_template_is_valid_python(self):
        compile(mk.TEMPLATE % {"name": "x"}, "mod.py", "exec", dont_inherit=True)


if __name__ == "__main__":
    unittest.main()
