"""mcu/protocol.py and mcu/protocol.json: the loader and everything it refuses, the lookups, the
command line, the knowledge base as shipped against the rest of the tree (rules.json, the bytes
the emulator computes, the name tables), and tools/hwkey.sh, which takes its keys from it.

hwkey.sh is run with stand-ins for tools/mcuctl.sh (HWKEY_MCUCTL) and for sleep that only write
down what they were called with, and with a "sudo" that does the same: no emulator, no unit."""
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
sys.dont_write_bytecode = True                      # no __pycache__ next to the module
sys.path.insert(0, os.path.join(ROOT, "mcu"))
import protocol                                     # noqa: E402

SCRIPT = os.path.join(ROOT, "mcu", "protocol.py")
SHIPPED = os.path.join(ROOT, "mcu", "protocol.json")
RULES = os.path.join(ROOT, "mcu", "rules.json")
HWKEY = os.path.join(ROOT, "tools", "hwkey.sh")

# The key table tools/hwkey.sh carried before it moved to protocol.json: name -> (event, code)
KEYS_BEFORE = {"radio": (0x8370, 0x11), "media": (0x8370, 0x12), "seek": (0x8370, 0x13), "track": (0x8370, 0x14),
               "map": (0x8370, 0x15), "nav": (0x8370, 0x16), "custom": (0x8370, 0x17), "star": (0x8370, 0x17),
               "setup": (0x8370, 0x18), "home": (0x8370, 0x19), "tune-up": (0x8370, 0x1A),
               "tune-down": (0x8370, 0x1B), "tune-push": (0x8370, 0x1C), "back": (0x8371, 0x11), "menu": (0x8371, 0x31)}


def good():
    """A small document that is in order, with notes at every level."""
    return {
        "_comment": "a note",
        "requests": {
            "_0211": "a note, not an item",
            "0211": {"status": "placeholder", "evidence": "made up", "_todo": "a note",
                     "fields": [{"at": 0, "what": "a mode", "status": "established", "seen_by": "a handler",
                                 "_": "a note"},
                                {"at": 0, "what": "a volume", "status": "established", "evidence": "a pattern"}]},
            "0201": {"status": "inferred", "what": "four bytes", "reply": "00 01 02 03", "computed": "byte 3 is the day",
                     "evidence": "made up", "notes": "more words",
                     "fields": [{"at": 2, "size": 2, "mask": "0fc0", "what": "ten bits", "status": "inferred"}]},
            "0105": {"status": "placeholder", "evidence": "made up",
                     "request": [{"at": 0, "what": "02 to confirm", "status": "established", "seen_by": "the settings"}]},
            "0209": {"status": "established", "reply": "", "evidence": "made up"},
        },
        "events": {"8370": {"status": "established", "what": "a key", "evidence": "made up",
                            "fields": [{"at": 1, "what": "1 = press", "status": "inferred"}]}},
        "keys": {"_how": "press, then release",
                 "home": {"event": "8370", "code": "19", "status": "established"},
                 "custom": {"event": "8370", "code": "17", "status": "inferred", "aliases": ["star", "fav"],
                            "evidence": "read"},
                 "back": {"event": "8371", "code": "11", "status": "inferred"}},
        "can": {"25d": {"direction": "to the unit", "status": "established", "what": "an answer", "evidence": "made up",
                        "fields": [{"at": 5, "mask": "c0", "what": "a mode", "status": "established"}]},
                "18ff00c7": {"direction": "from the unit", "status": "placeholder", "what": "a long id",
                             "evidence": "made up"}},
    }


class FileCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="proto")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "protocol.json")

    def write(self, content):
        with open(self.path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        return self.path

    def problems(self, content):
        """The lines of the ValueError that load() raises for this content."""
        with self.assertRaises(ValueError) as c:
            protocol.load(self.write(content))
        return str(c.exception).split("\n")

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = protocol.main(list(args))
            except SystemExit as e:                     # argparse, for a command line that cannot be used
                rc = e.code
        return rc, out.getvalue(), err.getvalue()


class LoadTest(FileCase):
    def test_notes_are_dropped_at_every_level(self):
        doc = protocol.load(self.write(good()))
        self.assertEqual(list(doc), ["requests", "events", "keys", "can"])
        self.assertEqual(sorted(doc["requests"]), ["0105", "0201", "0209", "0211"])
        self.assertEqual(sorted(doc["requests"]["0211"]), ["evidence", "fields", "status"])
        self.assertEqual(doc["requests"]["0211"]["fields"][0],
                         {"at": 0, "what": "a mode", "status": "established", "seen_by": "a handler"})
        self.assertEqual(sorted(doc["keys"]), ["back", "custom", "home"])
        self.assertNotIn("_", "".join(k[0] for k in doc))

    def test_everything_else_is_as_in_the_file(self):
        doc = protocol.load(self.write(good()))
        self.assertEqual(doc, protocol.without_notes(good()))

    def test_missing_sections_are_empty(self):
        self.assertEqual(protocol.load(self.write({})), {"requests": {}, "events": {}, "keys": {}, "can": {}})
        doc = protocol.load(self.write({"_note": "only keys",
                                        "keys": {"home": {"event": "8370", "code": "19", "status": "inferred"}}}))
        self.assertEqual((doc["requests"], sorted(doc["keys"])), ({}, ["home"]))

    def test_a_note_may_hold_anything(self):
        j = good()
        j["_scratch"] = {"requests": {"zz": 1}, "list": [1, {"status": "no"}]}
        j["requests"]["_zz"] = {"status": "never"}
        j["requests"]["0211"]["fields"][0]["_at"] = "anywhere"
        protocol.load(self.write(j))

    def test_unreadable_file(self):
        with self.assertRaises(OSError):
            protocol.load(os.path.join(self.dir, "absent.json"))

    def test_not_json(self):
        for content in ("", "{", '{"requests": {"0211": ', "not json", b"\xff\xfe".decode("latin-1")):
            lines = self.problems(content)
            self.assertEqual(len(lines), 1, content)
            self.assertRegex(lines[0], r"^not JSON \(")
        with open(self.path, "wb") as f:
            f.write(b'{"requests": "\xff"}')              # not UTF-8
        with self.assertRaises(ValueError):
            protocol.load(self.path)

    def test_not_an_object(self):
        for content in ("[1, 2]", "3", '"text"', "null"):
            self.assertEqual(self.problems(content), ["the file does not hold a JSON object"])

    def test_one_problem_each(self):
        """Every kind of problem, alone in an otherwise good file: exactly one line, and it names the place."""
        def req(**kw):
            return lambda j: j["requests"]["0201"].update(kw)

        def field(**kw):
            return lambda j: j["requests"]["0201"]["fields"][0].update(kw)

        def key(**kw):
            return lambda j: j["keys"]["custom"].update(kw)

        def add(section, ident, **kw):                  # one more item, in order but for its id
            item = {"requests": {"status": "inferred", "evidence": "x"},
                    "events": {"status": "inferred", "what": "x", "evidence": "x"},
                    "keys": {"event": "8370", "code": "19", "status": "inferred"},
                    "can": {"direction": "to the unit", "status": "inferred", "what": "x", "evidence": "x"}}[section]
            return lambda j: j[section].update({ident: dict(item, **kw)})

        cases = [
            (lambda j: j.update(replies={}), 'unknown section "replies"'),
            (lambda j: j.update(requests=[]), "requests: not an object"),
            (add("requests", "211"), "requests 211: the opcode is not 4 lower-case hex digits"),
            (add("requests", "02AB"), "requests 02AB: the opcode is not 4 lower-case hex digits"),
            (add("requests", "0x211"), "requests 0x211: the opcode is not"),
            (add("requests", "8211"), "requests 8211: bit 15 is set"),
            (lambda j: j["requests"].update({"0212": "ff ff"}), "requests 0212: not an object"),
            (req(status="known"), 'requests 0201: status "known" is not one of established, inferred, placeholder'),
            (req(status=None), "requests 0201: status null is not one of"),
            (req(status=["inferred"]), 'requests 0201: status ["inferred"] is not one of'),
            (lambda j: j["requests"]["0201"].pop("status"), 'requests 0201: no "status"'),
            (lambda j: j["requests"]["0201"].pop("evidence"), 'requests 0201: no "evidence"'),
            (req(evidance="typo"), 'requests 0201: unknown key "evidance"'),
            (req(evidence="  "), 'requests 0201: "evidence" is not a text'),
            (req(computed=True), 'requests 0201: "computed" is not a text'),
            (req(notes=["a", "b"]), 'requests 0201: "notes" is not a text'),
            (req(reply="00 01 02 zz"), "requests 0201: the reply is not lower-case hex bytes separated by one space"),
            (req(reply="00 01 02 0"), "requests 0201: the reply is not lower-case hex"),
            (req(reply="00010203"), "requests 0201: the reply is not lower-case hex"),
            (req(reply="00 01 02 FF"), "requests 0201: the reply is not lower-case hex"),
            (req(reply="00  01 02 03"), "requests 0201: the reply is not lower-case hex"),
            (req(reply=[0, 1, 2, 3]), "requests 0201: the reply is not lower-case hex"),
            (req(reply=" ".join(["00"] * 256)), "requests 0201: the reply has 256 bytes, a frame carries 255 at most"),
            (req(reply="00 01 02"), "requests 0201 field 1: byte 3 is beyond the reply of 3 bytes"),
            (req(fields={"at": 0}), "requests 0201 fields: not a list"),
            (req(fields=["at 0"]), "requests 0201 field 1: not an object"),
            (req(request=[{"what": "a byte", "status": "inferred"}]), 'requests 0201 request field 1: no "at"'),
            (lambda j: j["requests"]["0201"]["fields"][0].pop("at"), 'requests 0201 field 1: no "at"'),
            (lambda j: j["requests"]["0201"]["fields"][0].pop("what"), 'requests 0201 field 1: no "what"'),
            (lambda j: j["requests"]["0201"]["fields"][0].pop("status"), 'requests 0201 field 1: no "status"'),
            (field(status="checked"), 'requests 0201 field 1: status "checked" is not one of'),
            (field(what=7), 'requests 0201 field 1: "what" is not a text'),
            (field(seen_by=""), 'requests 0201 field 1: "seen_by" is not a text'),
            (field(at=-1), 'requests 0201 field 1: "at" -1 is not a byte offset'),
            (field(at="2"), 'requests 0201 field 1: "at" "2" is not a byte offset'),
            (field(at=True), 'requests 0201 field 1: "at" true is not a byte offset'),
            (field(at=1.5), 'requests 0201 field 1: "at" 1.5 is not a byte offset'),
            (field(at=3), "requests 0201 field 1: byte 4 is beyond the reply of 4 bytes"),
            (field(size=0, mask="c0"), 'requests 0201 field 1: "size" 0 is not a number of bytes'),
            (field(size="2"), 'requests 0201 field 1: "size" "2" is not a number of bytes'),
            (field(mask="c0"), "requests 0201 field 1: mask c0 does not have the 2 byte(s) of the field"),
            (field(mask="0000"), 'requests 0201 field 1: mask "0000" is not a bit mask'),
            (field(mask="0FC0"), 'requests 0201 field 1: mask "0FC0" is not a bit mask'),
            (field(mask=192), "requests 0201 field 1: mask 192 is not a bit mask"),
            (field(bits="7-6"), 'requests 0201 field 1: unknown key "bits"'),
            (add("events", "0370"), "events 0370: bit 15 is clear"),
            (add("events", "837"), "events 837: the opcode is not"),
            (lambda j: j["events"]["8370"].pop("what"), 'events 8370: no "what"'),
            (lambda j: j["events"]["8370"].update(reply="00"), 'events 8370: unknown key "reply"'),
            (lambda j: j["events"]["8370"]["fields"][0].update(at=None),
             'events 8370 field 1: "at" null is not a byte offset'),
            (lambda j: j["keys"]["custom"].pop("event"), 'keys custom: no "event"'),
            (lambda j: j["keys"]["custom"].pop("code"), 'keys custom: no "code"'),
            (lambda j: j["keys"]["custom"].pop("status"), 'keys custom: no "status"'),
            (key(event="0370"), 'keys custom: event "0370" is not an event opcode'),
            (key(event=0x8370), "keys custom: event 33648 is not an event opcode"),
            (key(code="1"), 'keys custom: code "1" is not one byte in lower-case hex'),
            (key(code="1A"), 'keys custom: code "1A" is not one byte'),
            (key(code=23), "keys custom: code 23 is not one byte"),
            (key(status="tried"), 'keys custom: status "tried" is not one of'),
            (key(aliases="star"), "keys custom: aliases is not a list of names"),
            (key(aliases=["star", 5]), "keys custom: aliases is not a list of names"),
            (key(aliases=["the star"]), "keys custom: aliases is not a list of names"),
            (key(aliases=["home"]), 'keys custom: the name "home" is used by key home already'),
            (key(fields=[]), 'keys custom: unknown key "fields"'),
            (add("keys", "go home"), "keys go home: a key name has no blanks"),
            (add("keys", "star"), 'keys star: the name "star" is used by key custom already'),
            (add("can", "25D"), "can 25D: not a CAN id"),
            (add("can", "c7"), "can c7: not a CAN id"),
            (add("can", "800"), "can 800: not a CAN id"),
            (add("can", "20000000"), "can 20000000: not a CAN id"),
            (lambda j: j["can"]["25d"].update(direction="in"),
             'can 25d: direction "in" is not "from the unit" or "to the unit"'),
            (lambda j: j["can"]["25d"].pop("direction"), 'can 25d: no "direction"'),
            (lambda j: j["can"]["25d"].pop("what"), 'can 25d: no "what"'),
            (lambda j: j["can"]["25d"].pop("evidence"), 'can 25d: no "evidence"'),
            (lambda j: j["can"]["25d"]["fields"][0].update(mask="zz"), 'can 25d field 1: mask "zz" is not a bit mask'),
        ]
        for n, (change, want) in enumerate(cases):
            j = good()
            change(j)
            lines = self.problems(j)
            self.assertEqual(len(lines), 1, f"case {n}: {lines}")
            self.assertTrue(lines[0].startswith(want), f"case {n}: {lines[0]!r} does not start with {want!r}")

    def test_every_problem_is_listed(self):
        j = good()
        j["replies"] = {"029a": "ff"}
        j["requests"]["211"] = {"status": "inferred", "evidence": "x"}
        j["requests"]["0201"].update(status="known", reply="zz")
        j["requests"]["0211"]["fields"][1].pop("what")
        j["requests"]["0211"]["fields"].append({"what": "nowhere", "status": "wrong"})
        j["events"]["8370"].pop("evidence")
        j["keys"]["back"].pop("code")
        j["keys"]["home"]["event"] = "home"
        j["can"]["25d"]["direction"] = "both"
        lines = self.problems(j)
        self.assertEqual(lines, [
            'unknown section "replies" (the sections are requests, events, keys, can; a note starts with _)',
            'requests 0211 field 2: no "what"',
            'requests 0211 field 3: no "at"',
            'requests 0211 field 3: status "wrong" is not one of established, inferred, placeholder',
            'requests 0201: status "known" is not one of established, inferred, placeholder',
            "requests 0201: the reply is not lower-case hex bytes separated by one space",
            "requests 211: the opcode is not 4 lower-case hex digits",
            'events 8370: no "evidence"',
            'keys home: event "home" is not an event opcode (4 lower-case hex digits, bit 15 set)',
            'keys back: no "code"',
            'can 25d: direction "both" is not "from the unit" or "to the unit"'])

    def test_an_item_that_is_there_twice(self):
        text = json.dumps(good())
        twice = text.replace('"0209": {', '"0201": {"status": "placeholder", "evidence": "the second one"}, "0209": {', 1)
        self.assertNotEqual(twice, text)
        self.assertEqual(self.problems(twice), ['requests: "0201" is there twice'])
        notes = text.replace('"_comment": "a note"', '"_comment": "a note", "_comment": "one more"', 1)
        protocol.load(self.write(notes))                # notes may repeat

    def test_keys_that_are_there_twice_are_named_with_their_place(self):
        lines = self.problems('{"keys": {}, "keys": {"home": {"event": "8370", "code": "18", "code": "19",'
                              ' "status": "inferred"}},'
                              ' "requests": {"0211": {"status": "placeholder", "status": "inferred", "status": "inferred",'
                              ' "evidence": "x", "fields": [{"at": 0, "what": "a", "status": "inferred"},'
                              ' {"at": 0, "at": 1, "what": "b", "status": "inferred"}],'
                              ' "request": [{"at": 0, "what": "a", "what": "b", "status": "inferred"}]}}}')
        self.assertEqual(lines, ['the file: "keys" is there twice', 'keys home: "code" is there twice',
                                 'requests 0211: "status" is there twice', 'requests 0211 field 2: "at" is there twice',
                                 'requests 0211 request field 1: "what" is there twice'])

    def test_nothing_inside_a_note_is_looked_at(self):
        doc = protocol.load(self.write('{"_scratch": {"a": 1, "a": 2, "requests": [{"b": 1, "b": 2}]},'
                                       ' "requests": {"_0211": {"status": 1, "status": 2},'
                                       ' "0211": {"status": "placeholder", "evidence": "x", "_n": {"c": 1, "c": 2},'
                                       ' "fields": [{"at": 0, "what": "a", "status": "inferred",'
                                       ' "_n": [{"d": 1, "d": 2}]}]}}}'))
        self.assertEqual(doc["requests"], {"0211": {"status": "placeholder", "evidence": "x",
                                                    "fields": [{"at": 0, "what": "a", "status": "inferred"}]}})
        self.assertIs(type(doc["requests"]["0211"]), dict)     # plain objects, as json gives them

    def test_empty_reply_and_the_longest_one(self):
        j = good()
        j["requests"]["0209"]["reply"] = " ".join(["ab"] * 255)
        doc = protocol.load(self.write(j))
        self.assertEqual(protocol.replies(doc)[0x0209], b"\xab" * 255)


class LookupTest(FileCase):
    def test_replies(self):
        doc = protocol.load(self.write(good()))
        self.assertEqual(protocol.replies(doc), {0x0201: bytes([0, 1, 2, 3]), 0x0209: b""})

    def test_key(self):
        doc = protocol.load(self.write(good()))
        self.assertEqual(protocol.key(doc, "home"), (0x8370, 0x19))
        self.assertEqual(protocol.key(doc, "back"), (0x8371, 0x11))
        for name in ("custom", "star", "fav"):
            self.assertEqual(protocol.key(doc, name), (0x8370, 0x17), name)
        for name in ("Home", "hom", "", "_how", "8370", "19"):
            with self.assertRaises(KeyError):
                protocol.key(doc, name)

    def test_key_names(self):
        doc = protocol.load(self.write(good()))
        self.assertEqual(protocol.key_names(doc), {"8370": ["home", "custom", "star", "fav"], "8371": ["back"]})

    def test_find(self):
        doc = protocol.load(self.write(good()))
        for asked, want in (("0211", [("requests", "0211")]), ("211", [("requests", "0211")]),
                            ("0x0211", [("requests", "0211")]),
                            ("8211", [("requests", "0211")]),              # how the log shows the reply
                            ("8370", [("events", "8370")]), ("0X8370", [("events", "8370")]),
                            ("25d", [("can", "25d")]), ("0x25D", [("can", "25d")]), ("18FF00C7", [("can", "18ff00c7")]),
                            ("home", [("keys", "home")]), ("star", [("keys", "custom")]), ("HOME", [("keys", "home")]),
                            ("0212", []), ("8390", []), ("nothing", []), ("", [])):
            self.assertEqual(protocol.find(doc, asked), want, asked)


class CommandLineTest(FileCase):
    def test_check(self):
        self.write(good())
        want = ("requests   4   established 1, inferred 1, placeholder 2\n"
                "events     1   established 1, inferred 0, placeholder 0\n"
                "keys       3   established 1, inferred 2, placeholder 0\n"
                "can        2   established 1, inferred 0, placeholder 1\n")
        self.assertEqual(self.run_main("--file", self.path), (0, want, ""))
        self.assertEqual(self.run_main("--file", self.path, "check"), (0, want, ""))
        self.assertEqual(self.run_main("check", "--file", self.path), (0, want, ""))

    def test_check_of_a_file_that_cannot_be_used(self):
        j = good()
        j["requests"]["0201"]["status"] = "known"
        j["keys"]["back"].pop("code")
        self.write(j)
        rc, out, err = self.run_main("--file", self.path)
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err, f"{self.path} cannot be used, 2 problems:\n"
                              '  requests 0201: status "known" is not one of established, inferred, placeholder\n'
                              '  keys back: no "code"\n')
        for command in (["list"], ["show", "0201"], ["key", "home"], ["key"]):        # nothing is taken from such a file
            self.assertEqual(self.run_main("--file", self.path, *command)[:2], (1, ""), command)
        self.write("{")
        rc, out, err = self.run_main("--file", self.path)
        self.assertEqual((rc, out, err.count("\n")), (1, "", 2))
        self.assertIn("cannot be used, 1 problem:\n  not JSON (", err)

    def test_missing_file(self):
        path = os.path.join(self.dir, "absent.json")
        self.assertEqual(self.run_main("--file", path), (1, "", f"{path} cannot be read: No such file or directory\n"))

    def test_list(self):
        self.write(good())
        rc, out, err = self.run_main("--file", self.path, "list")
        self.assertEqual((rc, err), (0, ""))
        lines = out.split("\n")
        self.assertEqual(lines[-1], "")
        self.assertEqual([line.split()[:2] for line in lines[:-1]],
                         [["requests", "0211"], ["requests", "0201"], ["requests", "0105"], ["requests", "0209"],
                          ["events", "8370"], ["keys", "home"], ["keys", "custom"], ["keys", "back"],
                          ["can", "25d"], ["can", "18ff00c7"]])
        self.assertEqual(lines[0], f"requests 0211      {'AskVolumeInfo':<34} placeholder [fields: 2 established] made up")
        self.assertEqual(lines[1], f"requests 0201      {'AskSysBootinfo':<34} inferred    four bytes")
        self.assertEqual(lines[4], f"events   8370      {'can.NotifyKeyFrontPannelEvent':<34} established "
                                   "[fields: 1 inferred] a key")
        self.assertEqual(lines[5], f"keys     home      {'8370 19':<34} established")
        self.assertEqual(lines[6], f"keys     custom    {'8370 17':<34} inferred    read")
        self.assertEqual(lines[8], f"can      25d       {'to the unit':<34} established an answer")

    def test_list_by_status(self):
        self.write(good())

        def ids(status):
            rc, out, err = self.run_main("--file", self.path, "list", status)
            self.assertEqual((rc, err), (0, ""))
            return [line.split()[1] for line in out.split("\n") if line]
        # the items of that status, and the ones with a field of it
        self.assertEqual(ids("established"), ["0211", "0105", "0209", "8370", "home", "25d"])
        self.assertEqual(ids("inferred"), ["0201", "8370", "custom", "back"])
        self.assertEqual(ids("placeholder"), ["0211", "0105", "18ff00c7"])
        rc, out, err = self.run_main("--file", self.path, "list", "known")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("the status is one of established, inferred, placeholder", err)

    def test_long_text_is_shortened(self):
        j = good()
        j["requests"]["0201"]["what"] = "word " * 60
        self.write(j)
        line = self.run_main("--file", self.path, "list")[1].split("\n")[1]
        self.assertTrue(line.endswith(" word ..."), line)
        self.assertLess(len(line), 140)

    def test_show(self):
        self.write(good())
        rc, out, err = self.run_main("--file", self.path, "show", "0201")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, "request 0201  AskSysBootinfo\n"
                              "  status     inferred\n"
                              "  what       four bytes\n"
                              "  reply      00 01 02 03   (4 bytes)\n"
                              "  computed   byte 3 is the day\n"
                              "  evidence   made up\n"
                              "  notes      more words\n"
                              "  fields of the reply:\n"
                              "    bytes 2-3 & 0fc0 (inferred): ten bits\n")
        out = self.run_main("--file", self.path, "show", "8211")[1]      # the reply's opcode, as in the log
        self.assertEqual(out, "request 0211  AskVolumeInfo\n"
                              "  status     placeholder\n"
                              "  evidence   made up\n"
                              "  fields of the reply:\n"
                              "    byte 0 (established): a mode\n"
                              "      read by    a handler\n"
                              "    byte 0 (established): a volume\n"
                              "      evidence   a pattern\n")
        out = self.run_main("--file", self.path, "show", "105")[1]
        self.assertIn("  payload of the request:\n    byte 0 (established): 02 to confirm\n"
                      "      sent by    the settings\n", out)
        self.assertEqual(self.run_main("--file", self.path, "show", "star")[1],
                         "key custom\n"
                         "  status     inferred\n"
                         "  event      8370 can.NotifyKeyFrontPannelEvent\n"
                         "  code       17\n"
                         "  aliases    star fav\n"
                         "  evidence   read\n")
        self.assertEqual(self.run_main("--file", self.path, "show", "0x25D")[1],
                         "CAN id 25d  to the unit\n"
                         "  status     established\n"
                         "  what       an answer\n"
                         "  evidence   made up\n"
                         "  fields:\n"
                         "    byte 5 & c0 (established): a mode\n")

    def test_show_of_what_is_not_there(self):
        self.write(good())
        rc, out, err = self.run_main("--file", self.path, "show", "0212")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("nothing known about '0212'", err)
        self.assertEqual(self.run_main("--file", self.path, "show")[0], 2)

    def test_key(self):
        self.write(good())
        self.assertEqual(self.run_main("--file", self.path, "key", "home"), (0, "8370 19\n", ""))
        self.assertEqual(self.run_main("--file", self.path, "key", "fav"), (0, "8370 17\n", ""))
        self.assertEqual(self.run_main("--file", self.path, "key", "back"), (0, "8371 11\n", ""))
        self.assertEqual(self.run_main("--file", self.path, "key"), (0, "8370 home custom star fav\n8371 back\n", ""))
        for name in ("menu", "-h", "--file"):           # after "--" a name, whatever it looks like
            self.assertEqual(self.run_main("--file", self.path, "key", "--", name),
                             (1, "", f"no key '{name}'; the keys are: home custom star fav back\n"), name)

    def test_command_line_that_cannot_be_used(self):
        self.write(good())
        for args in (["frobnicate"], ["check", "now"], ["key", "home", "long"], ["--file"]):
            rc, out, err = self.run_main("--file", self.path, *args)
            self.assertEqual((rc, out), (2, ""), args)
            self.assertIn("usage: protocol.py", err)

    def test_as_a_program(self):
        """The file itself, the way tools/hwkey.sh runs it; and it leaves nothing behind."""
        d = os.path.join(self.dir, "copy")
        os.mkdir(d)
        for name in ("protocol.py", "protocol.json", "opcodes.json", "events.json"):
            shutil.copy(os.path.join(ROOT, "mcu", name), d)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}

        def run(*args):
            r = subprocess.run([sys.executable, os.path.join(d, "protocol.py"), *args], cwd=self.dir, env=env,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            return r.returncode, r.stdout, r.stderr
        self.assertEqual(run("key", "home"), (0, "8370 19\n", ""))
        rc, out, err = run()
        self.assertEqual((rc, err, out.count("\n")), (0, "", 4))
        self.assertEqual(run("key", "nope")[:2], (1, ""))
        self.assertEqual(run("--file", self.write("{"))[:2], (1, ""))
        self.assertEqual(sorted(os.listdir(d)), ["events.json", "opcodes.json", "protocol.json", "protocol.py"])

    def test_import_has_no_side_effects(self):
        r = subprocess.run([sys.executable, "-B", "-c",
                            "import sys; sys.argv = ['x', 'show', '--no-such-option']\n"
                            f"sys.path.insert(0, {os.path.join(ROOT, 'mcu')!r}); import protocol; print('imported')"],
                           cwd=self.dir, capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "imported\n", ""))
        self.assertEqual(os.listdir(self.dir), [])


class ShippedFileTest(unittest.TestCase):
    """mcu/protocol.json as it is in the tree."""

    @classmethod
    def setUpClass(cls):
        cls.doc = protocol.load(SHIPPED)
        with open(RULES) as f:
            cls.rules = json.load(f)

    def test_default_file_is_the_shipped_one(self):
        self.assertEqual(protocol.SHIPPED, SHIPPED)
        self.assertEqual(protocol.load(), self.doc)

    def test_plain_ascii(self):
        with open(SHIPPED, "rb") as f:
            self.assertTrue(f.read().isascii())

    def test_the_known_replies_are_here_and_not_in_rules_json(self):
        rules = {k: v for k, v in self.rules["replies"].items() if not k.startswith("_")}
        self.assertEqual(rules, {})                               # rules.json ships without overrides
        self.assertEqual(sorted(protocol.replies(self.doc)), [0x0201, 0x029A])
        self.assertEqual(self.doc["requests"]["029a"]["reply"], "eb 54 00 0f 08 15")        # as a car sent it

    def test_no_reply_is_given_for_a_placeholder(self):
        for op, item in self.doc["requests"].items():
            if item["status"] == "placeholder":
                self.assertNotIn("reply", item, op)

    def test_volume_info_as_found(self):
        item = self.doc["requests"]["0211"]
        self.assertEqual(item["status"], "placeholder")
        self.assertNotIn("reply", item)
        self.assertNotIn("computed", item)
        self.assertEqual([(f["at"], f.get("size", 1), f["status"], f["seen_by"]) for f in item["fields"]],
                         [(0, 1, "established", "the vehicle handler"), (0, 1, "established", "the navigation application"),
                          (1, 1, "established", "the vehicle handler"), (25, 1, "established", "the Bluetooth application"),
                          (34, 1, "established", "the OSD application"), (48, 1, "established", "the home application"),
                          (52, 1, "established", "the OSD application"),
                          (55, 1, "established", "the navigation application")])
        self.assertIn("2026-11-17", item["evidence"])
        self.assertIn("Two consumers read byte 0 under different names", item["notes"])
        self.assertEqual(self.rules["default_ask"], " ".join(["00"] * 64))           # what the emulator still answers
        self.assertNotIn("0211", self.rules["replies"])

    def test_bytes_the_emulator_computes_are_described(self):
        """mcu_emu.py writes these bytes itself; the knowledge base must say what they are."""
        def at(op):
            return {(f["at"], f.get("mask")) for f in self.doc["requests"][op]["fields"]}
        for op in ("0201", "0209", "0266"):
            self.assertIn("computed", self.doc["requests"][op], op)
        self.assertLessEqual({(9, None), (26, None), (32, "c0")}, at("0201"))     # language twice, CAN type
        self.assertIn((0, None), at("0209"))                                         # factory or user mode
        self.assertIn((2, None), at("0266"))                                         # the month + 1
        self.assertIn("year - 1900, month,", self.doc["requests"]["0266"]["computed"])
        for op in ("0209", "0266"):                     # computed from nothing but state: no template to keep in step
            self.assertNotIn("reply", self.doc["requests"][op], op)

    def test_boot_info_fields_are_those_of_the_codec(self):
        """tools/bootinfo.py carries the positions for its own work: the two lists must not drift apart."""
        spec = importlib.util.spec_from_file_location("bootinfo", os.path.join(ROOT, "tools", "bootinfo.py"))
        codec = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(codec)
        item = self.doc["requests"]["0201"]
        self.assertEqual(len(bytes.fromhex(item["reply"])), codec.LENGTH)
        self.assertEqual({(f["at"], f.get("size", 1), f.get("mask"), f["status"]) for f in item["fields"]},
                         {(at, size, None if mask is None else f"{mask:02x}", status)
                          for _, at, size, mask, _, status, _ in codec.FIELDS})
        self.assertEqual(len(item["fields"]), len(codec.FIELDS))
        self.assertEqual(codec.shipped(), bytes.fromhex(item["reply"]))    # and it reads the template from here

    def test_a_reply_as_a_whole_is_not_better_known_than_its_value(self):
        self.assertEqual(self.doc["requests"]["0201"]["status"], "inferred")         # not a capture
        self.assertEqual(self.doc["requests"]["029a"]["status"], "inferred")         # no recorded check
        self.assertEqual(self.doc["requests"]["0289"]["status"], "placeholder")
        self.assertEqual(self.doc["requests"]["0105"]["status"], "placeholder")      # an echo
        second = [f for f in self.doc["requests"]["0209"]["fields"] if f["at"] == 1][0]
        self.assertEqual((second.get("size", 1), second["status"]), (1, "inferred"))       # the car's byte, not understood

    def test_every_item_says_how_it_is_known(self):
        for section in ("requests", "events", "can"):
            for ident, item in self.doc[section].items():
                self.assertGreater(len(item["evidence"]), 10, f"{section} {ident}")
        for name, item in self.doc["keys"].items():
            self.assertGreater(len(item["evidence"]), 10, name)

    def test_opcodes_have_their_names_in_the_tables(self):
        names = protocol.opcode_names()
        for op in self.doc["requests"]:
            self.assertIn(op, names, op)
        for op in self.doc["events"]:
            if op != "83f6":                            # a log line of the daemon, not one of its D-Bus signals
                self.assertIn(op, names, op)
        self.assertEqual(names["0211"], "AskVolumeInfo")
        self.assertEqual(names["8370"], "can.NotifyKeyFrontPannelEvent")

    def test_keys_are_the_table_of_hwkey(self):
        self.assertEqual({n: protocol.key(self.doc, n) for names in protocol.key_names(self.doc).values() for n in names},
                         KEYS_BEFORE)
        for name, item in self.doc["keys"].items():
            self.assertIn(item["event"], self.doc["events"], name)
        self.assertEqual(sorted(k for k, v in self.doc["keys"].items() if v["status"] == "established"),
                         ["home", "map", "nav", "radio", "setup"])                  # the ones docs/NOTES.md saw working

    def test_can_round_trip(self):
        self.assertEqual({k: v["direction"] for k, v in self.doc["can"].items() if k in ("0c7", "25d")},
                         {"0c7": "from the unit", "25d": "to the unit"})
        self.assertEqual([(f["at"], f["mask"]) for f in self.doc["can"]["25d"]["fields"]], [(5, "c0")])

    def test_check_passes(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = protocol.main([])
        self.assertEqual((rc, err.getvalue()), (0, ""))
        self.assertRegex(out.getvalue(), r"^requests +\d+   established \d+, inferred \d+, placeholder \d+\nevents ")

    def test_show_and_list_work_on_every_item(self):
        names = protocol.opcode_names()
        for section in protocol.SECTIONS:
            for ident in self.doc[section]:
                self.assertEqual(protocol.find(self.doc, ident), [(section, ident)], ident)
                text = "\n".join(protocol.describe(self.doc, section, ident, names))
                self.assertTrue(text.isascii())
                self.assertLessEqual(max(len(line) for line in text.split("\n")), 110, ident)
        lines = protocol.listing(self.doc, names)
        self.assertEqual(len(lines), sum(len(self.doc[s]) for s in protocol.SECTIONS))
        self.assertLessEqual(max(len(line) for line in lines), 140)


@unittest.skipUnless(shutil.which("bash") and shutil.which("python3"), "bash and python3 are needed")
class HwkeyTest(unittest.TestCase):
    """tools/hwkey.sh: the frames it has sent, and the waits between them."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hwkey")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.bin = os.path.join(self.dir, "bin")
        os.mkdir(self.bin)
        self.log = os.path.join(self.dir, "called")
        # The sender: writes down its arguments, answers like the emulator.  sleep: only writes down.
        # sudo: tools/mcuctl.sh would call it; nothing may get that far.
        self.script("mcuctl", 'echo "$*" >> "$CALLED"\n[ -z "$ANSWER" ] || echo "$ANSWER"\nexit ${STATUS:-0}\n')
        self.script("bin/sleep", 'echo "sleep $*" >> "$CALLED"\n')
        self.script("bin/sudo", 'echo "sudo $*" >> "$CALLED"\nexit 99\n')
        self.env = dict(os.environ, HWKEY_MCUCTL=os.path.join(self.dir, "mcuctl"), CALLED=self.log, ANSWER="ok",
                        RUN=os.path.join(self.dir, "run"), PATH=self.bin + os.pathsep + os.environ.get("PATH", ""),
                        PYTHONDONTWRITEBYTECODE="1")

    def script(self, name, body):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def hwkey(self, *args, **env):
        """(exit status, stdout, stderr, what was called) for one run."""
        if os.path.exists(self.log):
            os.unlink(self.log)
        r = subprocess.run(["bash", HWKEY, *args], env=dict(self.env, **env), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=30)
        called = []
        if os.path.exists(self.log):
            with open(self.log) as f:
                called = f.read().split("\n")[:-1]
        return r.returncode, r.stdout, r.stderr, called

    def test_faceplate_key(self):
        self.assertEqual(self.hwkey("home"), (0, "ok\n", "", ["send 8370 19 01 01", "sleep 0.2", "send 8370 19 02 02"]))
        self.assertEqual(self.hwkey("radio")[3], ["send 8370 11 01 01", "sleep 0.2", "send 8370 11 02 02"])

    def test_long_press(self):
        self.assertEqual(self.hwkey("setup", "long"),
                         (0, "ok\n", "", ["send 8370 18 01 01", "sleep 0.9", "send 8370 18 03 03", "sleep 0.2",
                                          "send 8370 18 02 02"]))

    def test_console_controller_keys(self):
        self.assertEqual(self.hwkey("back"), (0, "ok\n", "", ["send 8371 11 01 00", "sleep 0.2", "send 8371 11 02 00"]))
        self.assertEqual(self.hwkey("menu")[3], ["send 8371 31 01 00", "sleep 0.2", "send 8371 31 02 00"])
        st, out, err, called = self.hwkey("back", "long")          # no long press is known for these keys
        self.assertEqual((st, out, called), (1, "", []))
        self.assertIn("no long press", err)

    def test_raw(self):
        self.assertEqual(self.hwkey("raw", "2f"), (0, "ok\n", "", ["send 8370 2f 01 01", "sleep 0.2", "send 8370 2f 02 02"]))
        self.assertEqual(self.hwkey("raw", "2f", "long")[3],
                         ["send 8370 2f 01 01", "sleep 0.9", "send 8370 2f 03 03", "sleep 0.2", "send 8370 2f 02 02"])
        self.assertEqual(self.hwkey("raw", "19")[3], self.hwkey("home")[3])
        rc, out, err, called = self.hwkey("raw")
        self.assertEqual((rc, out, called), (1, "", []))
        self.assertIn("hex scancode", err)

    def test_alias(self):
        self.assertEqual(self.hwkey("star")[3], ["send 8370 17 01 01", "sleep 0.2", "send 8370 17 02 02"])
        self.assertEqual(self.hwkey("star"), self.hwkey("custom"))

    def test_unknown_name_sends_nothing_and_lists_the_keys(self):
        for args in (("volume-up",), ("HOME",), ("-h",), ("--file", "x"), ("home long",), ()):
            rc, out, err, called = self.hwkey(*args)
            self.assertEqual((rc, err, called), (1, "", []), args)
            self.assertEqual(out, "Press one of the unit's hardware keys on the emulated microcontroller.\n\n"
                                  "  tools/hwkey.sh <key> [long]      press and release the key; long: a long press "
                                  "(faceplate keys)\n"
                                  "  tools/hwkey.sh raw <hex> [long]  any faceplate scancode\n"
                                  "  faceplate keys:           radio media seek track map nav custom star setup home "
                                  "tune-up tune-down tune-push\n"
                                  "  console controller keys:  back menu\n", args)

    def test_every_key_of_the_file_as_it_was_sent_before(self):
        doc = protocol.load(SHIPPED)
        names = [n for group in protocol.key_names(doc).values() for n in group]
        self.assertEqual(sorted(names), sorted(KEYS_BEFORE))
        for name in names:
            event, code = KEYS_BEFORE[name]
            tail = ("01 01", "02 02") if event == 0x8370 else ("01 00", "02 00")
            self.assertEqual(self.hwkey(name)[3], [f"send {event:04x} {code:02x} {tail[0]}", "sleep 0.2",
                                                   f"send {event:04x} {code:02x} {tail[1]}"], name)

    def test_only_the_last_answer_is_printed_and_its_status_is_the_exit_status(self):
        rc, out, err, called = self.hwkey("home", "long", ANSWER="error: not connected", STATUS="1")
        self.assertEqual((rc, out, err, len(called)), (1, "error: not connected\n", "", 5))

    def copy_of_the_tree(self, change):
        """tools/hwkey.sh and mcu/protocol.py in a directory of their own, next to a knowledge base
        that change() has been applied to; returns the script's path there."""
        for d in ("tools", "mcu"):
            os.mkdir(os.path.join(self.dir, d))
        shutil.copy(HWKEY, os.path.join(self.dir, "tools"))
        shutil.copy(SCRIPT, os.path.join(self.dir, "mcu"))
        with open(SHIPPED) as f:
            j = json.load(f)
        change(j)
        with open(os.path.join(self.dir, "mcu", "protocol.json"), "w") as f:
            json.dump(j, f)
        return os.path.join(self.dir, "tools", "hwkey.sh")

    def test_knowledge_base_that_cannot_be_used_sends_nothing_and_says_why(self):
        script = self.copy_of_the_tree(lambda j: j["keys"]["home"].update(code="19 01"))
        r = subprocess.run(["bash", script, "home"], env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("tools/hwkey.sh <key> [long]", r.stdout)
        self.assertNotIn("keys:", r.stdout)             # no names from a file that is not in order
        self.assertIn('keys home: code "19 01" is not one byte in lower-case hex', r.stderr)
        self.assertFalse(os.path.exists(self.log))
        r = subprocess.run(["bash", script, "raw", "19"], env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=30)           # a raw code needs no table
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "ok\n", ""))

    def test_key_of_an_event_without_a_known_press_is_refused(self):
        script = self.copy_of_the_tree(lambda j: j["keys"].update(
            {"volume-up": {"event": "8373", "code": "01", "status": "placeholder"}}))
        r = subprocess.run(["bash", script, "volume-up"], env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertRegex(r.stderr, r"^hwkey: volume-up is a key of event 8373, .* is not known here\n$")
        self.assertFalse(os.path.exists(self.log))
        r = subprocess.run(["bash", script], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=30)
        self.assertIn("  keys of event 8373:       volume-up\n", r.stdout)

    def test_default_sender_is_mcuctl_next_to_the_script(self):
        with open(HWKEY) as f:
            text = f.read()
        self.assertIn('MCUCTL="${HWKEY_MCUCTL:-$D/mcuctl.sh}"', text)
        self.assertEqual(text.count("mcuctl.sh"), 2)    # that line and a comment: every frame goes through $MCUCTL
        self.assertNotIn("sudo", text)

    def test_nothing_is_left_behind(self):
        cache = os.path.join(ROOT, "mcu", "__pycache__")
        before = os.path.exists(cache)
        env = {k: v for k, v in self.env.items() if k != "PYTHONDONTWRITEBYTECODE"}
        r = subprocess.run(["bash", HWKEY, "home"], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "ok\n", ""))
        self.assertEqual(os.path.exists(cache), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["bin", "called", "mcuctl"])


if __name__ == "__main__":
    unittest.main()
