#!/usr/bin/env python3
"""Helpers for customizations (custom/<name>/mod.py, see custom/README.md): edits that are tied
to a place in the firmware's file and fail loudly when that place is not there exactly once.

A mod replaces firmware files with changed copies.  Written by hand, the change is usually "find
this text, put that after it" - and when a firmware update moves or doubles the text, a plain
str.replace changes nothing, or the wrong place, and the unit shows it only as a broken screen.
With this module the mod stops at build time and says which anchor in which file did not hold.

    import os, sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools"))
    from modkit import Mod

    mod = Mod(sys.argv)                              # mod.py <firmware-root> <out-dir>
    f = mod.edit("app/share/<application>/qml/<file>.qml")
    f.insert_after('anchor text that occurs once', '\\n    // my addition')
    f.insert_before(...)   f.replace(anchor, new)   f.replace_between(start, end, new)
    f.append_in_root('    Text { text: "hello" }')   # before the file's last closing brace
    f.expect("<sha256>")                             # optional: only for exactly this firmware file
    mod.add("images/logo.png", data)                 # a file of the mod's own: /usr/src/mods/<name>/images/logo.png
    mod.write()

An anchor is plain text, or a regular expression with regex=True; it must match exactly once in
the file as it is at that moment (earlier edits of the same file included).  mod.files(pattern)
lists the firmware files a mod may read (shell pattern, relative to the firmware root).
mod.write() writes every edited file to <out-dir>/root/<path> and a record of what was done to
<out-dir>/modkit.json (file, sha256 of the firmware's version, the edits) - with it, a later
build on another firmware version can tell "the file changed" from "the mod changed".

    tools/modkit.py new <name>        start custom/<name>/mod.py from a template
    tools/modkit.py record <name>     show build/mods/<name>/modkit.json in words

Nothing here touches the firmware: a mod is bind-mounted over the original only when it is named
at start (MODS="<name>" ./start.sh).
"""
import fnmatch
import hashlib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

TEMPLATE = '''#!/usr/bin/env python3
"""%(name)s: <what this customization changes, in a sentence>.

Built by `make` (scripts/build_mods.sh); active with  MODS="%(name)s" ./start.sh
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools"))
from modkit import Mod

mod = Mod(sys.argv)
# for path in mod.files("app/share/*/qml*/*.qml"): print(path)      # what there is to edit
# f = mod.edit("app/share/<application>/qml/<file>.qml")
# f.append_in_root(\'\'\'
#     Text { text: "%(name)s"; color: "white"; z: 1000 }
# \'\'\')
mod.write()
'''


class ModError(Exception):
    pass


class Edit:
    """One firmware file being changed."""
    def __init__(self, path, text):
        self.path, self.text, self.original = path, text, text
        self.done = []

    def _find(self, anchor, regex):
        if not anchor:
            raise ModError("%s: an empty anchor matches everywhere" % self.path)
        found = list(re.finditer(anchor if regex else re.escape(anchor), self.text, re.S if regex else 0))
        if len(found) != 1:
            raise ModError("%s: the anchor %r is there %d times, not once" % (
                self.path, anchor if len(anchor) <= 60 else anchor[:57] + "...", len(found)))
        return found[0]

    def _did(self, what, anchor):
        self.done.append({"edit": what, "anchor": anchor})
        return self

    def insert_after(self, anchor, text, regex=False):
        m = self._find(anchor, regex)
        self.text = self.text[:m.end()] + text + self.text[m.end():]
        return self._did("insert_after", anchor)

    def insert_before(self, anchor, text, regex=False):
        m = self._find(anchor, regex)
        self.text = self.text[:m.start()] + text + self.text[m.start():]
        return self._did("insert_before", anchor)

    def replace(self, anchor, text, regex=False):
        m = self._find(anchor, regex)
        self.text = self.text[:m.start()] + text + self.text[m.end():]
        return self._did("replace", anchor)

    def replace_between(self, start, end, text, regex=False):
        """What stands between the two anchors (which stay) becomes text."""
        a = self._find(start, regex)
        rest = Edit(self.path, self.text[a.end():])
        b = rest._find(end, regex)
        self.text = self.text[:a.end()] + text + self.text[a.end() + b.start():]
        return self._did("replace_between", "%s ... %s" % (start, end))

    def append_in_root(self, text):
        """Before the last closing brace of the file: inside a QML file's outermost item, after
        everything it has.  Needs no text of the firmware's as an anchor."""
        i = self.text.rstrip().rfind("}")
        if i < 0 or self.text.rstrip()[i:] != "}":
            raise ModError("%s does not end with a closing brace" % self.path)
        self.text = self.text[:i] + text.rstrip("\n") + "\n" + self.text[i:]
        return self._did("append_in_root", "the last closing brace")

    def expect(self, sha256):
        """Stop unless the firmware's file is exactly the one this mod was written for."""
        have = hashlib.sha256(self.original.encode("utf-8", "surrogateescape")).hexdigest()
        if have != sha256.lower():
            raise ModError("%s is not the file this mod was written for (sha256 %s, expected %s)" % (self.path, have, sha256))
        return self


class Mod:
    def __init__(self, argv):
        if len(argv) != 3:
            raise SystemExit("usage: mod.py <firmware-root> <out-dir>   (run by scripts/build_mods.sh)")
        self.fw, self.out = os.path.abspath(argv[1]), os.path.abspath(argv[2])
        self.edits, self.own = {}, {}

    def files(self, pattern="*"):
        """The firmware files a mod may read, relative to the firmware root, that match a shell
        pattern (* also crosses directories)."""
        out = []
        for d, _, names in os.walk(self.fw):
            for n in names:
                rel = os.path.relpath(os.path.join(d, n), self.fw)
                if fnmatch.fnmatch(rel, pattern):
                    out.append(rel)
        return sorted(out)

    def edit(self, path):
        path = os.path.normpath(path.lstrip("/"))
        if path.startswith(".."):
            raise ModError("%s lies outside the firmware root" % path)
        if path not in self.edits:
            try:
                with open(os.path.join(self.fw, path), encoding="utf-8", errors="surrogateescape", newline="") as f:
                    self.edits[path] = Edit(path, f.read())
            except OSError:
                raise ModError("the firmware has no file %s (mod.files() lists what there is)" % path)
        return self.edits[path]

    def add(self, path, data):
        """A file of the mod's own (bytes or text), anywhere below the out directory but root/."""
        path = os.path.normpath(path)
        if path.startswith("..") or os.path.isabs(path) or path == "root" or path.startswith("root" + os.sep) or path == "modkit.json":
            raise ModError("a file of the mod's own does not go to %s" % path)
        self.own[path] = data.encode() if isinstance(data, str) else bytes(data)

    def write(self, say=print):
        changed = {p: e for p, e in self.edits.items() if e.text != e.original}
        idle = sorted(p for p, e in self.edits.items() if e.text == e.original)
        if idle:
            raise ModError("opened but not changed: %s (an edit that changes nothing is a mistake)" % ", ".join(idle))
        record = []
        for path, e in sorted(changed.items()):
            dst = os.path.join(self.out, "root", path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
                f.write(e.text)
            record.append({"file": path, "firmware_sha256": hashlib.sha256(e.original.encode("utf-8", "surrogateescape")).hexdigest(),
                           "edits": e.done})
        for path, data in sorted(self.own.items()):
            dst = os.path.join(self.out, path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(data)
        os.makedirs(self.out, exist_ok=True)
        with open(os.path.join(self.out, "modkit.json"), "w") as f:
            json.dump({"files": record, "own": sorted(self.own)}, f, indent=1)
        say("  %d firmware file%s changed, %d file%s of its own" % (
            len(record), "" if len(record) == 1 else "s", len(self.own), "" if len(self.own) == 1 else "s"))


def main(argv):
    if len(argv) == 2 and argv[0] == "new" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", argv[1]):
        d = os.path.join(ROOT, "custom", argv[1])
        if os.path.exists(d):
            sys.stderr.write("!! custom/%s exists already\n" % argv[1])
            return 1
        os.makedirs(d)
        with open(os.path.join(d, "mod.py"), "w") as f:
            f.write(TEMPLATE % {"name": argv[1]})
        print("custom/%s/mod.py written; build with make, start with MODS=\"%s\" ./start.sh" % (argv[1], argv[1]))
        return 0
    if len(argv) == 2 and argv[0] == "record":
        p = os.path.join(ROOT, "build", "mods", argv[1], "modkit.json")
        try:
            with open(p) as f:
                j = json.load(f)
        except (OSError, ValueError) as e:
            sys.stderr.write("!! no record for %s (%s): built with tools/modkit.py?\n" % (argv[1], e))
            return 1
        for r in j.get("files", []):
            print("%s  (the firmware's file: sha256 %s)" % (r["file"], r["firmware_sha256"][:16]))
            for e in r["edits"]:
                print("    %-16s at %s" % (e["edit"], e["anchor"] if len(e["anchor"]) <= 70 else e["anchor"][:67] + "..."))
        for o in j.get("own", []):
            print("%s  (the mod's own)" % o)
        return 0
    sys.stderr.write(__doc__.split("\n\n")[-2] + "\n(the head of tools/modkit.py describes the helpers)\n")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
