"""Tests for tools/unitstate.sh: named unit states (save, list, restore, delete).

In the style of tests/test_scripts.py: everything runs in a temporary directory, BUILD, RUN and
FIRMWARE point into it, and a directory of stand-ins comes first in PATH.  The stand-in sudo writes
every call into a log and either fails (most tests, which run the script with an empty AS_ROOT and
assert that sudo was not called) or runs its arguments (the tests of the default prefix).  cp is a
stand-in too: it is the real one unless a test tells it to stop half way; mv becomes one in the
tests of a rename that fails.  A "unit" is a sleeping
process with the arguments of a QEMU, an "emulator" one with the arguments of mcu/mcu_emu.py; the
unit's files are made up.  No root, no VM, no firmware, no network.
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMON = os.path.join(ROOT, "scripts", "common.sh")
TOOL = os.path.join(ROOT, "tools", "unitstate.sh")
SLEEPER = "import time; time.sleep(60)"

STUB_SUDO_REFUSES = """#!/bin/bash
echo "sudo $*" >> "$STUB_LOG"; exit 99
"""
STUB_SUDO_RUNS = """#!/bin/bash
echo "sudo $*" >> "$STUB_LOG"
exec "$@"
"""
# The real cp.  CP_FAILS_ON=<file name>: that file is written in part, then the copy fails.
# CP_STOPS_ON=<file name>: written in part, then the script that asked gets a SIGTERM - and no
# failure from cp, so that the signal is all that can stop it.
# CP_STARTS_UNIT=<file name>: a unit of the run directory is there before that file is copied (a
# sleeper with a QEMU's arguments, its process id in $UNIT_PID), and the copy goes on.
STUB_CP = """#!/bin/bash
echo "cp $*" >> "$STUB_LOG"
src=""; dst=""; for a; do src="$dst"; dst="$a"; done
if [ -n "${CP_STARTS_UNIT:-}" ] && [ "${src##*/}" = "$CP_STARTS_UNIT" ]; then
  "$PYTHON" -c "$SLEEPER" /usr/bin/qemu-system-x86_64 -qmp "unix:$RUN/qmp.sock,server=on,wait=off" \
    < /dev/null > /dev/null 2>&1 &
  echo $! > "$UNIT_PID"
  until tr '\\0' ' ' < /proc/$!/cmdline 2>/dev/null | grep -q qemu-system-x86_64; do sleep 0.05; done
fi
if [ -n "${CP_FAILS_ON:-}" ] && [ "${src##*/}" = "$CP_FAILS_ON" ]; then
  head -c 4 "$src" > "$dst/${src##*/}"; exit 1
fi
if [ -n "${CP_STOPS_ON:-}" ] && [ "${src##*/}" = "$CP_STOPS_ON" ]; then
  head -c 4 "$src" > "$dst/${src##*/}"; kill -TERM $PPID; exit 0
fi
exec "$REAL_CP" "$@"
"""
# The real mv, unless "<source>><destination>" matches one of the patterns in MV_FAILS (one a line).
STUB_MV = """#!/bin/bash
src=""; dst=""; for a; do src="$dst"; dst="$a"; done
while IFS= read -r pat; do
  [ -n "$pat" ] || continue
  case "$src>$dst" in $pat) exit 1 ;; esac
done <<< "${MV_FAILS:-}"
exec "$REAL_MV" "$@"
"""

OVL = {  # (UNECE, navigation) -> overlay, as scripts/common.sh names them (tests/test_scripts.py checks that)
    (1, False): "emmc-overlay-unece.qcow2",
    (0, False): "emmc-overlay.qcow2",
    (1, True): "emmc-navi-overlay-unece.qcow2",
    (0, True): "emmc-navi-overlay.qcow2",
}
INFO = "state.txt"


def write(path, text=""):
    with open(path, "w") as f:
        f.write(text)


def read(path):
    with open(path) as f:
        return f.read()


def mem_of(overlay):
    return overlay[:-len(".qcow2")] + ".mcu.json"


class Sandbox(unittest.TestCase):
    sudo_stub = STUB_SUDO_REFUSES
    as_root = ""              # the script runs its privileged steps unprefixed

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="i5-unitstate-")
        self.addCleanup(tmp.cleanup)
        self.addCleanup(self.stop_procs)         # runs first: nothing of ours may outlive a test
        self.addCleanup(self.stop_started_unit)
        self.tmp = os.path.realpath(tmp.name)
        self.build, self.run, self.bin = (os.path.join(self.tmp, d) for d in ("build", "run", "bin"))
        for d in (self.build, self.run, self.bin):
            os.mkdir(d)
        write(os.path.join(self.build, "emmc.img"), "emmc.img")
        self.log = os.path.join(self.tmp, "calls.log")
        self.unit_pid = os.path.join(self.tmp, "unit.pid")
        self.stub("sudo", self.sudo_stub)
        self.stub("cp", STUB_CP)
        self.procs = []

    def stub(self, name, text):
        write(os.path.join(self.bin, name), text)
        os.chmod(os.path.join(self.bin, name), 0o755)

    def env(self, **over):
        # built from nothing, so that a switch exported in the caller's shell cannot steer a test
        e = {"PATH": self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
             "HOME": self.tmp, "LC_ALL": "C", "BUILD": self.build, "RUN": self.run,
             "FIRMWARE": os.path.join(self.tmp, "firmware"), "STUB_LOG": self.log,
             "REAL_CP": shutil.which("cp"), "REAL_MV": shutil.which("mv"),
             "PYTHON": sys.executable, "SLEEPER": SLEEPER, "UNIT_PID": self.unit_pid}
        if self.as_root is not None:
            e["AS_ROOT"] = self.as_root
        e.update({k: str(v) for k, v in over.items()})
        return e

    def bash(self, argv, **over):
        return subprocess.run(["bash"] + argv, env=self.env(**over), cwd=self.tmp, timeout=30,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)

    def tool(self, *args, **over):
        return self.bash([TOOL, *args], **over)

    def done(self, *args, **over):
        """The tool, expected to succeed."""
        r = self.tool(*args, **over)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def refused(self, *args, **over):
        """The tool, expected to refuse: status 1 and a "!!" line on stderr, nothing on stdout."""
        r = self.tool(*args, **over)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(r.stderr.startswith("!! "), r.stderr)
        self.assertEqual(r.stdout, "")
        return r

    def identity(self, **over):
        r = self.bash(["-c", 'source "$0" || exit 97; base_identity', COMMON], **over)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.rstrip("\n")

    def calls(self, prefix=""):
        if not os.path.exists(self.log):
            return []
        return [line for line in read(self.log).splitlines() if line.startswith(prefix)]

    def path(self, *names):
        return os.path.join(self.run, *names)

    def tree(self, top=None):
        """Every file below the run directory (or top) with its content and modification time."""
        out = []
        for base, _dirs, files in os.walk(top or self.run):
            for n in files:
                p = os.path.join(base, n)
                out.append((os.path.relpath(p, self.run), read(p), os.stat(p).st_mtime_ns))
        return sorted(out)

    def names_in(self, *names):
        return sorted(os.listdir(self.path(*names))) if os.path.isdir(self.path(*names)) else []

    def unit(self, overlay, text, memory='{"user_mode": 1}', record=True):
        """The present state of a variant, as a start and a run leave it."""
        write(self.path(overlay), text)
        if record:
            write(self.path(overlay + ".base"), self.identity(NAVI=int("navi" in overlay)) + "\n")
        elif os.path.exists(self.path(overlay + ".base")):
            os.remove(self.path(overlay + ".base"))
        if memory is None:
            if os.path.exists(self.path(mem_of(overlay))):
                os.remove(self.path(mem_of(overlay)))
        else:
            write(self.path(mem_of(overlay)), memory)

    def with_navigation(self):
        write(os.path.join(self.build, "navi-stock.cow"), "cow")
        write(os.path.join(self.build, "navi.base"), "/somewhere/navi.img\n")

    def listed(self, **over):
        """The rows of "list" as {name: (variant, saved, size, note)}, and its stderr."""
        r = self.done("list", **over)
        lines = r.stdout.splitlines()
        if lines and lines[0].startswith("no saved states"):
            return {}, r.stderr
        head = lines[0]
        self.assertEqual(head.split(), ["name", "variant", "saved", "size", "note"])
        v, s, n = (head.index(word) for word in ("variant", "saved", "note"))       # the columns of every row
        rows = {}
        for line in lines[1:]:
            rows[line[:v].strip()] = (line[v:s].strip(), line[s:s + 19].strip(), line[s + 19:n].strip(), line[n:])
        return rows, r.stderr

    def stale_dirs(self):
        return self.names_in("stale")

    def spawn(self, *args):
        """A sleeping process with the given arguments after the interpreter's own."""
        p = subprocess.Popen([sys.executable, "-c", SLEEPER, *args], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def spawn_unit(self, run):
        return self.spawn("/usr/bin/qemu-system-x86_64", "-machine", "q35",
                          "-qmp", "unix:%s/qmp.sock,server=on,wait=off" % run, "-nic", "none")

    def stop_procs(self):
        """End the processes this test started, by their process ids."""
        for p in self.procs:
            if p.poll() is None:
                p.send_signal(signal.SIGKILL)
            p.wait(timeout=5)

    def stop_started_unit(self):
        """End the unit that the stand-in cp started (CP_STARTS_UNIT), by its process id; it is not
        our child, so wait until it is gone."""
        if not os.path.exists(self.unit_pid):
            return
        pid = int(read(self.unit_pid))
        os.remove(self.unit_pid)
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                ours = (self.run + "/qmp.sock").encode() in f.read()         # not a process that got the id since
            if ours:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            return
        for _ in range(100):
            if not os.path.exists("/proc/%d" % pid):
                return
            time.sleep(0.05)
        self.fail("the unit started by the stand-in cp (pid %d) did not end" % pid)


class NoSudo(Sandbox):
    def tearDown(self):
        self.assertEqual(self.calls("sudo"), [], "sudo was called")


class RoundTripTest(NoSudo):
    A, B = OVL[(1, False)], OVL[(0, False)]

    def test_two_variants_side_by_side(self):
        self.unit(self.A, "unece: after the first boot", '{"user_mode": 0}')
        self.unit(self.B, "plain: after the first boot", '{"user_mode": 1}')
        r = self.done("save", "first", "factory", "mode")
        self.assertIn("saved first", r.stdout)
        self.assertEqual(r.stderr, "")
        self.done("save", "plain-1", UNECE=0)
        self.assertEqual(self.names_in("states"), ["first", "plain-1"])
        for name, ovl in (("first", self.A), ("plain-1", self.B)):
            self.assertEqual(self.names_in("states", name), sorted([ovl, ovl + ".base", mem_of(ovl), INFO]))
        self.assertEqual(read(self.path("states", "first", self.A)), "unece: after the first boot")
        self.assertEqual(read(self.path("states", "first", self.A + ".base")).rstrip("\n"), self.identity())
        self.assertEqual(read(self.path("states", "first", mem_of(self.A))), '{"user_mode": 0}')
        self.assertEqual(read(self.path(self.A)), "unece: after the first boot")       # a copy: the unit keeps it

        rows, err = self.listed()
        self.assertEqual(err, "")
        self.assertEqual(sorted(rows), ["first", "plain-1"])
        self.assertEqual(rows["first"][0], self.A)
        self.assertEqual(rows["plain-1"][0], self.B)
        self.assertRegex(rows["first"][1], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertRegex(rows["first"][2], r"^\d")
        self.assertEqual(rows["first"][3], "factory mode")
        self.assertEqual(rows["plain-1"][3], "")
        self.assertEqual(self.listed(UNECE=0)[0], rows)           # the list is the run directory's, not a variant's

        # the units run on
        self.unit(self.A, "unece: later", '{"user_mode": 1}')
        self.unit(self.B, "plain: later", '{"user_mode": 0}')
        saved = self.tree(self.path("states"))
        r = self.done("restore", "first")
        self.assertIn("restored first", r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertEqual(read(self.path(self.A)), "unece: after the first boot")
        self.assertEqual(read(self.path(mem_of(self.A))), '{"user_mode": 0}')
        self.assertEqual(read(self.path(self.A + ".base")).rstrip("\n"), self.identity())
        self.assertEqual(read(self.path(self.B)), "plain: later")                      # the other variant: left alone
        self.assertEqual(read(self.path(mem_of(self.B))), '{"user_mode": 0}')
        self.done("restore", "plain-1", UNECE=0)
        self.assertEqual(read(self.path(self.B)), "plain: after the first boot")
        self.assertEqual(read(self.path(mem_of(self.B))), '{"user_mode": 1}')
        self.assertEqual(read(self.path(self.A)), "unece: after the first boot")
        self.assertEqual(self.tree(self.path("states")), saved)   # the saved states stay as they are

        r = self.done("delete", "first")
        self.assertIn("deleted first", r.stdout)
        self.assertEqual(self.names_in("states"), ["plain-1"])
        self.assertEqual(sorted(self.listed()[0]), ["plain-1"])
        self.assertEqual(read(self.path(self.A)), "unece: after the first boot")       # only the saved state went
        self.done("delete", "plain-1")
        self.assertEqual(self.listed(), ({}, ""))
        self.done("save", "first")                                # the name is free again

    def test_navigation_variant(self):
        self.with_navigation()
        navi = OVL[(1, True)]
        self.unit(navi, "with the map")
        self.unit(self.A, "without")
        self.done("save", "map")
        self.done("save", "nomap", NAVI=0)
        rows, _ = self.listed()
        self.assertEqual((rows["map"][0], rows["nomap"][0]), (navi, self.A))
        self.assertIn("navi-stock.cow", read(self.path("states", "map", navi + ".base")))
        self.unit(navi, "later")
        self.done("restore", "map")
        self.assertEqual(read(self.path(navi)), "with the map")
        self.assertEqual(read(self.path(self.A)), "without")

    def test_state_file_says_what_was_saved(self):
        self.unit(self.B, "x")
        self.done("save", "s1", "a", "note", UNECE=0, CAN_TYPE=2)
        lines = read(self.path("states", "s1", INFO)).splitlines()
        self.assertRegex(lines[1], r"^saved: \d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        del lines[1]
        self.assertEqual(lines, ["overlay: " + self.B, "UNECE: 0", "NAVI: 0", "CAN_TYPE: 2", "note: a note"])
        # the defaults of config/unit.conf, and navigation only when it is composed in
        self.with_navigation()
        self.unit(OVL[(1, True)], "x")
        self.done("save", "s2")
        self.assertEqual(read(self.path("states", "s2", INFO)).splitlines()[2:],
                         ["UNECE: 1", "NAVI: 1", "CAN_TYPE: 0", "note: "])
        self.unit(self.A, "x")
        self.done("save", "s3", NAVI=0)
        lines = read(self.path("states", "s3", INFO)).splitlines()
        self.assertEqual(lines[0:1] + lines[2:4], ["overlay: " + self.A, "UNECE: 1", "NAVI: 0"])

    def test_note_with_spaces_and_quotes_survives(self):
        self.unit(self.A, "x")
        note = ['before  "the" map', "test's end: $HOME `id` \\n", "%s;", "*", "note: again"]
        want = " ".join(note)
        self.done("save", "n", *note)
        self.assertEqual(read(self.path("states", "n", INFO)).splitlines()[-1], "note: " + want)
        self.assertEqual(self.listed()[0]["n"][3], want)
        self.unit(self.A, "later")
        self.assertIn(want, self.done("restore", "n").stdout)
        self.assertEqual(read(self.path(self.A)), "x")
        # a note is one line of the file, whatever it was given as
        self.done("save", "lines", "one\ntwo\tthree")
        self.assertEqual(self.listed()[0]["lines"][3], "one two three")
        self.assertEqual(len(read(self.path("states", "lines", INFO)).splitlines()), 6)

    def test_saved_without_memory_restores_without_memory(self):
        self.unit(self.A, "new unit", memory=None)
        r = self.done("save", "new")
        self.assertIn("no microcontroller memory", r.stdout)
        self.assertEqual(self.names_in("states", "new"), sorted([self.A, self.A + ".base", INFO]))
        self.unit(self.A, "later", '{"user_mode": 1}')
        r = self.done("restore", "new")
        self.assertIn("factory-fresh", r.stdout)
        self.assertFalse(os.path.exists(self.path(mem_of(self.A))), "the memory that was present stayed")
        (aside,) = self.stale_dirs()
        self.assertEqual(read(self.path("stale", aside, mem_of(self.A))), '{"user_mode": 1}')

    def test_copy_is_sparse_and_keeps_times(self):
        self.unit(self.A, "x")
        os.utime(self.path(self.A), (1700000000, 1700000000))
        os.utime(self.path(self.A + ".base"), (1600000000, 1600000000))
        self.done("save", "t")
        copies = self.calls("cp ")
        self.assertEqual(len(copies), 3)
        for c in copies:
            self.assertIn(" --sparse=always --reflink=auto ", c)
        self.assertEqual(int(os.stat(self.path("states", "t", self.A)).st_mtime), 1700000000)
        self.unit(self.A, "later")
        self.done("restore", "t")
        self.assertEqual(len(self.calls("cp ")), 6)
        self.assertEqual(int(os.stat(self.path(self.A)).st_mtime), 1700000000)
        self.assertEqual(int(os.stat(self.path(self.A + ".base")).st_mtime), 1600000000)

    def test_readable_without_privileges_under_a_strict_umask(self):
        self.unit(self.A, "x")
        r = self.bash(["-c", 'umask 077; exec bash "$0" save strict', TOOL])
        self.assertEqual(r.returncode, 0, r.stderr)
        for p in (self.path("states"), self.path("states", "strict")):
            self.assertEqual(os.stat(p).st_mode & 0o055, 0o055, p)
        self.assertEqual(os.stat(self.path("states", "strict", INFO)).st_mode & 0o044, 0o044)


class RefusalTest(NoSudo):
    A, B = OVL[(1, False)], OVL[(0, False)]

    def test_usage_on_a_wrong_command_line(self):
        self.unit(self.A, "x")
        self.done("save", "have")
        before = self.tree()
        for args in ((), ("status",), ("-h",), ("save",), ("restore",), ("delete",), ("list", "have"),
                     ("restore", "have", "now"), ("delete", "have", "have")):
            with self.subTest(args=args):
                r = self.tool(*args)
                self.assertEqual(r.returncode, 1)
                self.assertEqual(r.stdout, "")
                for word in ("unitstate.sh list", "save <name> [note...]", "restore <name>", "delete <name>",
                             "UNECE=0", "NAVI=0", "RUN=<dir>"):
                    self.assertIn(word, r.stderr)
                self.assertNotIn("#", r.stderr)
                self.assertEqual(self.tree(), before)

    def test_names_that_are_not_allowed(self):
        self.unit(self.A, "x")
        before = self.tree()
        bad = ("", ".", "..", ".hidden", "-x", "--help", "a/b", "/abs", "a b", "a*", "a\nb", "\u00e5", "a:b", "a'b",
               "$x")
        for name in bad:
            for command in ("save", "restore", "delete"):
                with self.subTest(command=command, name=name):
                    r = self.refused(command, name)
                    self.assertIn("name", r.stderr)
                    self.assertEqual(self.tree(), before)
        self.assertFalse(os.path.exists(self.path("states")))
        for name in ("a", "1", "A.b-c_1", "_", "2026-11-17.before"):
            with self.subTest(name=name):
                self.done("save", name)
                self.assertIn(name, self.listed()[0])
                self.done("restore", name)
                self.done("delete", name)

    def test_save_refuses_when_there_is_nothing_to_save(self):
        self.unit(self.B, "the other variant")
        r = self.refused("save", "s")
        self.assertIn("nothing to save", r.stderr)
        self.assertIn(self.A, r.stderr)
        self.assertEqual(self.names_in("states"), [])
        # a record and a memory without an overlay are no state either (what a rebuild leaves)
        write(self.path(self.A + ".base"), "x\n")
        write(self.path(mem_of(self.A)), "{}")
        self.assertIn("nothing to save", self.refused("save", "s").stderr)
        self.assertEqual(self.listed(), ({}, ""))

    def test_save_does_not_overwrite(self):
        self.unit(self.A, "first")
        self.unit(self.B, "the other variant")
        self.done("save", "s", "the first")
        self.unit(self.A, "second")
        before = self.tree()
        r = self.refused("save", "s", "the second")
        self.assertIn("exists", r.stderr)
        self.assertIn("delete s", r.stderr)
        self.assertEqual(self.tree(), before)
        self.assertIn("exists", self.refused("save", "s", UNECE=0).stderr)       # one name, whatever the variant
        self.done("delete", "s")
        self.done("save", "s", "the second")
        self.assertEqual(read(self.path("states", "s", self.A)), "second")

    def test_restore_and_delete_refuse_an_unknown_name(self):
        self.unit(self.A, "x")
        self.done("save", "s")
        before = self.tree()
        for command in ("restore", "delete"):
            with self.subTest(command=command):
                r = self.refused(command, "t")
                self.assertIn("no saved state named t", r.stderr)
                self.assertEqual(self.tree(), before)

    def test_save_and_restore_refuse_while_the_unit_runs(self):
        self.unit(self.A, "x")
        self.done("save", "s")
        os.mkdir(self.path("smoke"))                              # a unit of its own below ours
        os.mkdir(self.run + "2")                                  # and one our name is a prefix of
        for other in (self.path("smoke"), self.run + "2"):
            self.spawn_unit(other)
        self.spawn("/usr/bin/vi", self.path("qmp.sock"))          # no QEMU
        self.done("save", "others-run")
        self.done("restore", "s")

        unit = self.spawn_unit(self.run)
        before = self.tree()
        for args in (("save", "t"), ("restore", "s")):
            with self.subTest(args=args):
                r = self.refused(*args)
                self.assertIn("running", r.stderr)
                self.assertIn("stop it", r.stderr)
                self.assertIn(str(unit.pid), r.stderr)
                self.assertEqual(self.tree(), before)
        self.assertEqual(sorted(self.listed()[0]), ["others-run", "s"])          # list and delete do not care
        self.done("delete", "others-run")
        unit.kill()
        unit.wait()
        self.done("save", "t")
        self.done("restore", "s")

    def test_unit_is_found_however_the_run_directory_is_spelled(self):
        self.unit(self.A, "x")
        link = os.path.join(self.tmp, "link")
        os.symlink(self.run, link)
        self.spawn_unit(link)
        self.assertIn("running", self.refused("save", "s").stderr)
        self.assertIn("running", self.refused("save", "s", RUN="run/.").stderr)

    def test_unit_is_found_with_the_socket_as_a_chardev_path(self):
        # not how scripts/run_vm.sh writes it, but the socket is on the command line all the same
        self.unit(self.A, "x")
        os.mkdir(self.run + "2")
        chardev = "socket,id=mon,path=%s/qmp.sock,server=on,wait=off"
        qemu = "/usr/bin/qemu-system-x86_64"
        other = self.spawn(qemu, "-chardev", chardev % (self.run + "2"), "-mon", "chardev=mon")
        self.done("save", "s")
        unit = self.spawn(qemu, "-chardev", chardev % self.run, "-mon", "chardev=mon")
        for args in (("save", "t"), ("restore", "s")):
            with self.subTest(args=args):
                r = self.refused(*args)
                self.assertIn("running (pid %d)" % unit.pid, r.stderr)
                self.assertNotIn(str(other.pid), r.stderr)

    def test_restore_refuses_another_variant_and_names_the_switches(self):
        self.with_navigation()
        self.unit(OVL[(1, True)], "navi unece")
        self.unit(OVL[(0, True)], "navi plain")
        self.unit(self.A, "unece")
        self.unit(self.B, "plain")
        self.done("save", "nu")
        self.done("save", "np", UNECE=0)
        self.done("save", "u", NAVI=0)
        self.done("save", "p", UNECE=0, NAVI=0)
        before = self.tree()
        cases = (("nu", {"UNECE": 0}, "UNECE=1 NAVI=1"), ("nu", {"NAVI": 0}, "UNECE=1 NAVI=1"),
                 ("np", {}, "UNECE=0 NAVI=1"), ("u", {}, "UNECE=1 NAVI=0"), ("p", {}, "UNECE=0 NAVI=0"),
                 ("p", {"NAVI": 0}, "UNECE=0 NAVI=0"), ("u", {"UNECE": 0, "NAVI": 0}, "UNECE=1 NAVI=0"))
        for name, over, switches in cases:
            with self.subTest(name=name, **over):
                r = self.refused("restore", name, **over)
                self.assertIn(switches + " tools/unitstate.sh restore " + name, r.stderr)
                self.assertIn("variant", r.stderr)
                self.assertEqual(self.tree(), before)
                u, n = (int(s.split("=")[1]) for s in switches.split())
                self.done("restore", name, UNECE=u, NAVI=n)           # the switches it named do select it
                before = self.tree()

        # without a navigation image nothing selects a state that has the navigation partition
        os.remove(os.path.join(self.build, "navi-stock.cow"))
        before = self.tree()
        r = self.refused("restore", "nu")
        self.assertIn("no setting of UNECE and NAVI", r.stderr)
        self.assertIn("navigation image", r.stderr)
        self.assertEqual(self.tree(), before)
        self.done("restore", "u")                                 # NAVI=1 and no image: the plain overlay

    def test_restore_refuses_a_directory_that_is_no_saved_state(self):
        self.unit(self.A, "x")
        self.done("save", "s")
        os.mkdir(self.path("states", "made-by-hand"))
        os.remove(self.path("states", "s", self.A))
        before = self.tree()
        self.assertIn(INFO, self.refused("restore", "made-by-hand").stderr)
        self.assertIn("not a complete", self.refused("restore", "s").stderr)
        self.assertEqual(self.tree(), before)
        rows, err = self.listed()                                 # shown, with what is wrong with it
        self.assertEqual(rows["made-by-hand"][:2], ("?", "?"))
        self.assertIn("!! ", err)
        self.assertIn("made-by-hand", err)
        self.done("delete", "made-by-hand")


class InterruptedTest(NoSudo):
    A = OVL[(1, False)]

    def test_failed_copy_leaves_no_saved_state(self):
        self.unit(self.A, "the unit's writes")
        before = self.tree()
        for part in (self.A, self.A + ".base", mem_of(self.A)):
            with self.subTest(fails_on=part):
                r = self.refused("save", "s", CP_FAILS_ON=part)
                self.assertIn("could not copy", r.stderr)
                self.assertIn("nothing was saved", r.stderr)
                self.assertEqual(self.listed(), ({}, ""))
                self.assertEqual(self.names_in("states"), [])     # not under another name either
                self.assertEqual(self.tree(), before)
        self.done("save", "s")
        self.assertEqual(sorted(self.listed()[0]), ["s"])

    def test_save_stopped_by_a_signal_leaves_no_saved_state(self):
        self.unit(self.A, "the unit's writes")
        before = self.tree()
        r = self.refused("save", "s", CP_STOPS_ON=self.A + ".base")
        self.assertIn("interrupted", r.stderr)
        self.assertEqual(self.listed(), ({}, ""))
        self.assertEqual(self.names_in("states"), [])
        self.assertEqual(self.tree(), before)

    def test_unit_started_during_the_copy_is_noticed(self):
        self.unit(self.A, "saved")
        self.done("save", "s")
        self.unit(self.A, "present", '{"user_mode": 0}')
        before = self.tree()
        for args, said in ((("save", "t"), "nothing was saved"), (("restore", "s"), "present state is as it was")):
            with self.subTest(args=args):
                write(self.log, "")
                r = self.refused(*args, CP_STARTS_UNIT=self.A)
                self.assertEqual(len(self.calls("cp ")), 3)           # all of it was copied: the second look refused
                self.assertIn("running (pid %s)" % read(self.unit_pid).strip(), r.stderr)
                self.assertIn("started while the copy was made", r.stderr)
                self.assertIn(said, r.stderr)
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.names_in("states"), ["s"])
                self.assertEqual([n for n in os.listdir(self.run) if n.startswith(".")], [])
                self.assertEqual(self.listed()[1], "")
            self.stop_started_unit()
        self.done("save", "t")
        self.done("restore", "s")

    def test_what_a_killed_command_leaves_is_not_listed(self):
        self.unit(self.A, "the unit's writes")
        self.done("save", "good")
        left = [self.path("states", ".saving.s.12345"), self.path("states", ".deleting.s.12346"),
                self.path(".restoring.s.12347")]
        for d in left:
            os.mkdir(d)
            write(os.path.join(d, self.A), "the un")
        rows, err = self.listed()
        self.assertEqual(sorted(rows), ["good"])
        self.assertEqual([line.split(":")[0] for line in err.splitlines()], ["!! " + d for d in left])
        self.assertIn("no saved state named s", self.refused("restore", "s").stderr)
        self.done("save", "s")                                    # and is in nobody's way
        self.assertEqual(sorted(self.listed()[0]), ["good", "s"])

    def test_failed_delete_leaves_no_half_state(self):
        self.unit(self.A, "the unit's writes")
        self.done("save", "s")
        self.stub("rm", "#!/bin/bash\nexit 1\n")
        r = self.refused("delete", "s")
        self.assertIn("could not remove", r.stderr)
        rows, err = self.listed()                                 # out of the list, and said to be left over
        self.assertEqual(rows, {})
        self.assertIn("!! " + self.path("states", ".deleting.s."), err)
        self.assertIn("no saved state named s", self.refused("restore", "s").stderr)

    def test_failed_restore_changes_nothing(self):
        self.unit(self.A, "saved")
        self.done("save", "s")
        self.unit(self.A, "present", '{"user_mode": 0}')
        before = self.tree()
        for over in ({"CP_FAILS_ON": mem_of(self.A)}, {"CP_STOPS_ON": self.A}):
            with self.subTest(**over):
                r = self.refused("restore", "s", **over)
                self.assertIn("present state is as it was", r.stderr)
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.stale_dirs(), [])
                self.assertEqual([n for n in os.listdir(self.run) if n.startswith(".")], [])
                self.assertEqual(self.listed()[1], "")


class RestoreTest(NoSudo):
    A = OVL[(1, False)]

    def test_present_state_goes_to_stale_and_the_saved_one_stays(self):
        self.unit(self.A, "saved", '{"user_mode": 0}')
        self.done("save", "s")
        saved = self.tree(self.path("states"))
        os.mkdir(self.path("stale"))
        write(self.path("stale", self.A), "what a rebuild moved here")         # scripts/build_emmc.sh
        self.unit(self.A, "present", '{"user_mode": 1}')
        write(self.path(self.A + ".base"), "the record of the present one\n")
        present = {n: (read(self.path(n)), os.stat(self.path(n)).st_mtime_ns)
                   for n in (self.A, self.A + ".base", mem_of(self.A))}

        r = self.done("restore", "s")
        self.assertEqual(read(self.path(self.A)), "saved")
        self.assertEqual(read(self.path(mem_of(self.A))), '{"user_mode": 0}')
        self.assertEqual(self.tree(self.path("states")), saved)
        self.assertEqual(read(self.path("stale", self.A)), "what a rebuild moved here")
        (aside,) = [n for n in self.stale_dirs() if n != self.A]
        self.assertRegex(aside, r"^emmc-overlay-unece-\d{8}T\d{6}Z$")
        self.assertIn(self.path("stale", aside), r.stdout)
        self.assertEqual({n: (read(self.path("stale", aside, n)), os.stat(self.path("stale", aside, n)).st_mtime_ns)
                          for n in self.names_in("stale", aside)}, present)    # moved, under their own names
        self.assertEqual([n for n in os.listdir(self.run) if n.startswith(".")], [])

        # again, and again within the same second: each present state gets a place of its own
        self.unit(self.A, "second present")
        self.done("restore", "s")
        self.unit(self.A, "third present")
        self.done("restore", "s")
        dirs = [n for n in self.stale_dirs() if n != self.A]
        self.assertEqual(len(dirs), 3)
        self.assertEqual(sorted(read(self.path("stale", d, self.A)) for d in dirs),
                         ["present", "second present", "third present"])
        self.assertEqual(self.tree(self.path("states")), saved)
        self.assertEqual(read(self.path(self.A)), "saved")

    def test_no_present_state(self):
        self.unit(self.A, "saved")
        self.done("save", "s")
        for n in (self.A, self.A + ".base", mem_of(self.A)):
            os.remove(self.path(n))
        r = self.done("restore", "s")
        self.assertIn("no present state", r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertFalse(os.path.exists(self.path("stale")))
        self.assertEqual(read(self.path(self.A)), "saved")
        self.assertEqual(read(self.path(mem_of(self.A))), '{"user_mode": 1}')

    def test_record_and_memory_without_an_overlay_go_aside_too(self):
        # what a rebuild of the image leaves in the run directory: they are not the saved state's
        self.unit(self.A, "saved", '{"user_mode": 0}')
        self.done("save", "s")
        os.remove(self.path(self.A))
        write(self.path(self.A + ".base"), "of the overlay that was moved away\n")
        write(self.path(mem_of(self.A)), '{"user_mode": 1}')
        self.done("restore", "s")
        self.assertEqual(read(self.path(self.A + ".base")).rstrip("\n"), self.identity())
        self.assertEqual(read(self.path(mem_of(self.A))), '{"user_mode": 0}')
        (aside,) = self.stale_dirs()
        self.assertEqual(self.names_in("stale", aside), sorted([self.A + ".base", mem_of(self.A)]))

    def test_failed_rename_puts_the_present_state_back(self):
        self.unit(self.A, "saved", '{"user_mode": 0}')
        self.done("save", "s")
        self.unit(self.A, "present", '{"user_mode": 1}')
        self.stub("mv", STUB_MV)
        before = self.tree()
        aside = "*/%s>*/stale/*" % (self.A + ".base")             # the record on its way out, after the overlay
        arrive = "*/.restoring.*/%s>*" % self.A                   # the saved overlay on its way in, the last step
        for fails in (aside, arrive):
            with self.subTest(fails=fails):
                r = self.refused("restore", "s", MV_FAILS=fails)
                self.assertIn("present state is as it was", r.stderr)
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.stale_dirs(), [])
                self.assertEqual([n for n in os.listdir(self.run) if n.startswith(".")], [])
        self.done("restore", "s")
        self.assertEqual(read(self.path(self.A)), "saved")

    def test_failed_rename_that_cannot_be_undone_says_where_the_state_is(self):
        self.unit(self.A, "saved", '{"user_mode": 0}')
        self.done("save", "s")
        saved = self.tree(self.path("states"))
        self.stub("mv", STUB_MV)
        back = "*/stale/*/%s>*" % self.A                          # the present overlay on its way back
        cases = (("*/%s>*/stale/*" % (self.A + ".base"), [self.A], [self.A + ".base", mem_of(self.A)]),
                 ("*/.restoring.*/%s>*" % self.A, [self.A], [self.A + ".base", mem_of(self.A)]))
        for fails, in_stale, in_run in cases:
            with self.subTest(fails=fails):
                self.unit(self.A, "present", '{"user_mode": 1}')
                r = self.refused("restore", "s", MV_FAILS=fails + "\n" + back)
                (aside,) = self.stale_dirs()
                self.assertIn(self.path("stale", aside), r.stderr)
                self.assertNotIn("as it was", r.stderr)
                self.assertEqual(self.names_in("stale", aside), in_stale)
                self.assertEqual(read(self.path("stale", aside, self.A)), "present")
                # no overlay here: nothing that a start would take for a unit with another one's record
                self.assertEqual(sorted(n for n in os.listdir(self.run) if n.startswith("emmc")), sorted(in_run))
                self.assertEqual(read(self.path(mem_of(self.A))), '{"user_mode": 1}')
                self.assertEqual([n for n in os.listdir(self.run) if n.startswith(".")], [])
                self.assertEqual(self.tree(self.path("states")), saved)
                shutil.rmtree(self.path("stale"))

    def test_saved_without_memory_and_record_meets_the_shared_memory(self):
        # scripts/common.sh, unit_state: an overlay with neither is adopted and given <run>/mcu_state.json
        self.unit(self.A, "from before records", memory=None, record=False)
        self.done("save", "old")
        self.unit(self.A, "present")
        r = self.done("restore", "old")
        self.assertIn("factory-fresh", r.stdout)
        self.assertNotIn("mcu_state.json", r.stderr)
        write(self.path("mcu_state.json"), '{"user_mode": 1}')
        self.unit(self.A, "present")
        r = self.done("restore", "old")
        self.assertNotIn("factory-fresh", r.stdout)
        self.assertIn("!! it was saved without microcontroller memory and without a record", r.stderr)
        self.assertIn(self.path("mcu_state.json"), r.stderr)
        start = self.bash(["-c", 'source "$0" || exit 97; unit_state', COMMON], DRYRUN=1)
        self.assertIn("copied from mcu_state.json", start.stdout)         # what restore announced
        # with a record the start leaves the shared memory alone, and restore says factory-fresh
        self.unit(self.A, "new unit", memory=None)
        self.done("save", "new")
        r = self.done("restore", "new")
        self.assertIn("factory-fresh", r.stdout)
        self.assertEqual(r.stderr, "")
        start = self.bash(["-c", 'source "$0" || exit 97; unit_state', COMMON], DRYRUN=1)
        self.assertNotIn("copied", start.stdout)

    def start_says(self, **over):
        """What the next start prints on stderr about the state: unit_state, asked as a dry run."""
        r = self.bash(["-c", 'source "$0" || exit 97; unit_state', COMMON], DRYRUN=1, **over)
        return r.returncode, r.stderr.splitlines()

    def test_differing_base_record_is_announced(self):
        self.unit(self.A, "saved")
        then = self.identity()
        self.done("save", "s")
        st = os.stat(os.path.join(self.build, "emmc.img"))
        os.utime(os.path.join(self.build, "emmc.img"), (st.st_atime, st.st_mtime + 100))     # the image was rebuilt
        now = self.identity()
        self.assertNotEqual(then, now)
        self.unit(self.A, "present, on the new image")

        r = self.done("restore", "s")                             # restored all the same: the check is start's
        self.assertEqual(read(self.path(self.A)), "saved")
        self.assertEqual(read(self.path(self.A + ".base")).rstrip("\n"), then)
        lines = r.stderr.splitlines()
        self.assertTrue(lines and all(line.startswith("!! ") for line in lines), r.stderr)
        self.assertIn("next start will refuse", lines[0])
        for word in (then, now, "FRESH=1", "STALE_STATE=1", self.path(self.A + ".base")):
            self.assertIn(word, r.stderr)
        # and the next start does refuse, with the lines restore repeated
        status, said = self.start_says()
        self.assertNotEqual(status, 0)
        self.assertEqual(len(said), 5)
        bare = [[re.sub(r"^!!\s+", "", line) for line in part] for part in (lines[1:], said)]
        self.assertEqual(bare[0], bare[1])

        # the same base: nothing to say, and the start takes it
        self.done("delete", "s")
        self.unit(self.A, "on the new image")
        self.done("save", "s")
        self.assertEqual(self.done("restore", "s").stderr, "")
        self.assertEqual(self.start_says(), (0, []))

    def test_state_without_a_record_is_announced(self):
        self.unit(self.A, "from before records", record=False)
        r = self.done("save", "old")
        self.assertIn("!! ", r.stderr)
        self.assertIn("no record", r.stderr)
        self.unit(self.A, "present")
        r = self.done("restore", "old")
        self.assertFalse(os.path.exists(self.path(self.A + ".base")), "the record that was present stayed")
        self.assertTrue(r.stderr.startswith("!! "), r.stderr)
        self.assertIn("no record", r.stderr)

    def test_missing_image_is_said_not_guessed(self):
        self.unit(self.A, "saved")
        self.done("save", "s")
        os.remove(os.path.join(self.build, "emmc.img"))
        r = self.done("restore", "s")
        self.assertIn("!! ", r.stderr)
        self.assertIn("not checked", r.stderr)
        self.assertNotIn("will refuse", r.stderr)

    def test_other_can_type_is_announced(self):
        self.unit(self.A, "saved")
        self.done("save", "can2", CAN_TYPE=2)
        self.assertEqual(self.done("restore", "can2", CAN_TYPE=2).stderr, "")
        r = self.done("restore", "can2")
        self.assertTrue(r.stderr.startswith("!! "), r.stderr)
        self.assertIn("CAN_TYPE=2 ./start.sh", r.stderr)

    def test_emulator_left_running_is_announced(self):
        self.unit(self.A, "saved")
        self.done("save", "s")
        self.spawn("/repo/mcu/mcu_emu.py", "--run", self.run + "2")
        self.spawn("/repo/tools/gps_feed.py", "55.6", "12.5", "--run", self.run)
        self.assertEqual(self.done("restore", "s").stderr, "")
        emu = self.spawn("/repo/mcu/mcu_emu.py", "--run", self.run, "--state", self.path(mem_of(self.A)))
        r = self.done("restore", "s")
        self.assertTrue(r.stderr.startswith("!! "), r.stderr)
        self.assertIn("emulator", r.stderr)
        self.assertIn(str(emu.pid), r.stderr)


class SudoTest(Sandbox):
    """The default prefix: every step on the state files goes through sudo, here the stand-in."""
    sudo_stub = STUB_SUDO_RUNS
    as_root = None
    A = OVL[(1, False)]

    def test_state_files_are_handled_with_sudo(self):
        self.unit(self.A, "saved")
        self.done("save", "s", "a note")
        self.assertEqual({c.split()[1] for c in self.calls("sudo ")}, {"mkdir", "cp", "tee", "mv"})
        self.assertEqual(len(self.calls("sudo cp -p --sparse=always --reflink=auto -- ")), 3)
        self.assertEqual(len(self.calls("cp ")), 3, "a copy without the prefix")     # the stand-in cp logs each one

        write(self.log, "")
        rows, err = self.listed()
        self.assertEqual((rows["s"][0], rows["s"][3], err), (self.A, "a note", ""))
        self.assertEqual(self.calls(), [], "list needs no privileges")

        self.unit(self.A, "present")
        self.done("restore", "s")
        self.assertEqual({c.split()[1] for c in self.calls("sudo ")}, {"mkdir", "cp", "mv", "rmdir"})
        self.assertEqual(read(self.path(self.A)), "saved")
        (aside,) = self.stale_dirs()
        self.assertEqual(read(self.path("stale", aside, self.A)), "present")

        write(self.log, "")
        self.done("delete", "s")
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)
        aside = self.path("states", ".deleting.s.")                # out of the list first, removed then
        self.assertTrue(calls[0].startswith("sudo mv -T %s %s" % (self.path("states", "s"), aside)))
        self.assertTrue(calls[1].startswith("sudo rm -rf -- " + aside))
        self.assertEqual(self.listed(), ({}, ""))

    def test_failed_copy_is_cleaned_up_with_sudo(self):
        self.unit(self.A, "saved")
        r = self.refused("save", "s", CP_FAILS_ON=self.A)
        self.assertIn("nothing was saved", r.stderr)
        self.assertEqual(self.names_in("states"), [])
        left = self.path("states", ".saving.s.")
        self.assertTrue(any(c.startswith("sudo rm -rf -- " + left) for c in self.calls()))


if __name__ == "__main__":
    unittest.main()
