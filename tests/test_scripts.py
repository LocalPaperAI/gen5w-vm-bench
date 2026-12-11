"""Tests for starting the unit: scripts/common.sh (state identity, per-overlay microcontroller
memory, helper processes), scripts/run_vm.sh (DRYRUN, network, switches), start.sh and
scripts/guard_not_running.sh.

Everything runs in a temporary directory: BUILD, RUN and FIRMWARE point into it, and a directory of
stand-ins named sudo, qemu-img and qemu-system-x86_64 comes first in PATH; the composition of the
eMMC (device-mapper, root) is a stand-in as well.  The stand-ins write
every call into a log, so "this did not start anything" is something the tests can assert.  The
real sudo is never run: the state functions are called with an empty AS_ROOT, and the stand-in
either fails (most tests) or just runs its arguments (the start.sh tests).  No root, no VM, no
firmware, no network.
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMON = os.path.join(ROOT, "scripts", "common.sh")
RUN_VM = os.path.join(ROOT, "scripts", "run_vm.sh")
GUARD = os.path.join(ROOT, "scripts", "guard_not_running.sh")
START = os.path.join(ROOT, "start.sh")
SLEEPER = "import time; time.sleep(60)"

STUB_SUDO_REFUSES = """#!/bin/bash
echo "sudo $*" >> "$STUB_LOG"; exit 99
"""
# start.sh has sudo in its own lines: this one drops sudo's options and runs the rest as the caller
STUB_SUDO_RUNS = """#!/bin/bash
echo "sudo $*" >> "$STUB_LOG"
while [ $# -gt 0 ]; do case "$1" in -n|-v) shift ;; *) break ;; esac; done
[ $# -eq 0 ] && exit 0
exec "$@"
"""
STUB_QEMU_IMG = """#!/bin/bash
echo "qemu-img $*" >> "$STUB_LOG"
for a; do last="$a"; done
[ "$1" = create ] && : > "$last"
[ -z "${QEMU_IMG_FAILS:-}" ]
"""
# scripts/compose_emmc.sh (COMPOSE_EMMC): the real one sets up loop and device-mapper devices
STUB_COMPOSE = """#!/bin/bash
echo "compose $*" >> "$STUB_LOG"
[ -z "${COMPOSE_FAILS:-}" ]
"""
# long enough for the helpers start.sh has just started to be visible as processes
STUB_QEMU = """#!/bin/bash
echo "qemu-system-x86_64 $*" >> "$STUB_LOG"; sleep 0.5
"""
# The emulator and the GPS feed become a sleeper with the same arguments; the emulator's stand-in
# notes whether its memory file was there and writes it, as the emulator does on the first change.
STUB_PYTHON = """#!/bin/bash
case "${1##*/}" in
  mcu_emu.py|gps_feed.py)
    echo "python3 $*" >> "$STUB_LOG"; prev=""
    for a; do
      if [ "$prev" = --state ]; then
        [ -e "$a" ] && echo "emulator: memory present" >> "$STUB_LOG" || echo "emulator: no memory" >> "$STUB_LOG"
        echo '{"written by": "emulator"}' > "$a"
      fi
      prev="$a"
    done
    exec "$REAL_PYTHON" -c 'import time; time.sleep(60)' "$@" ;;
esac
exec "$REAL_PYTHON" "$@"
"""


def write(path, text=""):
    with open(path, "w") as f:
        f.write(text)


def read(path):
    with open(path) as f:
        return f.read()


def age(path, seconds):
    """Move a file's modification time, as replacing or touching it would."""
    st = os.stat(path)
    os.utime(path, (st.st_atime, st.st_mtime + seconds))


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class Sandbox(unittest.TestCase):
    sudo_stub = STUB_SUDO_REFUSES
    as_root = ""              # the state functions run their privileged steps unprefixed

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="i5-scripts-")
        self.addCleanup(tmp.cleanup)
        self.addCleanup(self.kill_strays)        # runs first: nothing of ours may outlive a test
        self.tmp = os.path.realpath(tmp.name)
        self.build, self.run, self.bin = (os.path.join(self.tmp, d) for d in ("build", "run", "bin"))
        for d in (self.build, self.run, self.bin):
            os.mkdir(d)
        for f in ("bzImage", "initramfs.gz", "vmkit.img", "emmc.img"):
            write(os.path.join(self.build, f), f)
        self.log = os.path.join(self.tmp, "calls.log")
        for name, text in (("sudo", self.sudo_stub), ("qemu-img", STUB_QEMU_IMG),
                           ("qemu-system-x86_64", STUB_QEMU), ("compose", STUB_COMPOSE)):
            self.stub(name, text)
        self.procs = []

    def stub(self, name, text):
        write(os.path.join(self.bin, name), text)
        os.chmod(os.path.join(self.bin, name), 0o755)

    def env(self, **over):
        # built from nothing, so that a switch exported in the caller's shell cannot steer a test
        e = {"PATH": self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
             "HOME": self.tmp, "LC_ALL": "C", "BUILD": self.build, "RUN": self.run,
             "FIRMWARE": os.path.join(self.tmp, "firmware"), "STUB_LOG": self.log,
             "REAL_PYTHON": sys.executable, "STALE_KERNEL": "1",
             "COMPOSE_EMMC": os.path.join(self.bin, "compose")}
        if self.as_root is not None:
            e["AS_ROOT"] = self.as_root
        e.update({k: str(v) for k, v in over.items()})
        return e

    def bash(self, argv, **over):
        # Output goes to files, not pipes: start.sh leaves a "tail --pid" behind that keeps its
        # stderr open until it sees the script gone, and it cannot see that before we have reaped
        # the script - which, reading from pipes, we would only do once the pipes are closed.
        with tempfile.TemporaryFile("w+", dir=self.tmp) as out, tempfile.TemporaryFile("w+", dir=self.tmp) as err:
            p = subprocess.run(["bash"] + argv, env=self.env(**over), cwd=self.tmp, timeout=30,
                               stdin=subprocess.DEVNULL, stdout=out, stderr=err)
            out.seek(0)
            err.seek(0)
            return subprocess.CompletedProcess(p.args, p.returncode, out.read(), err.read())

    def sh(self, snippet, *args, **over):
        """Run a snippet with scripts/common.sh sourced; args are its "$@"."""
        return self.bash(["-c", 'source "$0" || exit 97; ' + snippet, COMMON, *args], **over)

    def ok(self, snippet, **over):
        r = self.sh(snippet, **over)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def identity(self, **over):
        return self.ok("base_identity", **over).rstrip("\n")

    def calls(self, prefix=""):
        if not os.path.exists(self.log):
            return []
        return [line for line in read(self.log).splitlines() if line.startswith(prefix)]

    def tree(self):
        """Everything below the sandbox with size and modification time (the call log aside)."""
        out = []
        for base, dirs, files in os.walk(self.tmp):
            for n in dirs + files:
                p = os.path.join(base, n)
                if p != self.log:
                    st = os.lstat(p)
                    out.append((os.path.relpath(p, self.tmp), st.st_size if n in files else 0,
                                st.st_mtime_ns if n in files else 0))
        return sorted(out)

    def with_navigation(self):
        write(os.path.join(self.build, "navi-stock.cow"), "cow")
        write(os.path.join(self.build, "navi.base"), "/somewhere/navi.img\n")

    def path(self, name):
        return os.path.join(self.run, name)

    def spawn(self, *args):
        """A sleeping process with the given arguments after the interpreter's own."""
        p = subprocess.Popen([sys.executable, "-c", SLEEPER, *args], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def wait_gone(self, pids, seconds=5):
        end = time.monotonic() + seconds
        while time.monotonic() < end and any(alive(p) for p in pids):
            for p in self.procs:
                p.poll()                         # reap our own children, or they stay as zombies
            time.sleep(0.02)
        return [p for p in pids if alive(p)]

    def kill_strays(self):
        """Stop every process that still has the sandbox in its arguments."""
        mark = self.tmp.encode()
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    hit = mark in f.read()
            except OSError:
                continue
            if hit and int(pid) != os.getpid():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
        for p in self.procs:
            p.wait(timeout=5)


class NoSudo(Sandbox):
    def tearDown(self):
        self.assertEqual(self.calls("sudo"), [], "sudo was called")


class SwitchTest(NoSudo):
    def test_zero_and_empty_mean_off(self):
        for value, want in (("0", 1), ("", 1), ("1", 0), ("yes", 0)):
            with self.subTest(value=value):
                self.assertEqual(self.sh('on "$V"', V=value).returncode, want)
        self.assertEqual(self.sh("on").returncode, 1)
        self.assertEqual(self.sh('on "${UNSET_SWITCH:-}"').returncode, 1)

    def test_run_directory_is_absolute(self):
        os.mkdir(os.path.join(self.tmp, "run", "smoke"))
        self.assertEqual(self.ok('echo "$RUN"', RUN="run/./smoke").strip(), self.path("smoke"))
        os.symlink(self.run, os.path.join(self.tmp, "link"))      # one string, however it was spelled
        self.assertEqual(self.ok('echo "$RUN"', RUN=os.path.join(self.tmp, "link", "smoke")).strip(),
                         self.path("smoke"))

    def test_build_directory_is_absolute(self):
        self.assertEqual(self.ok('echo "$BUILD"', BUILD="build").strip(), self.build)


class IdentityTest(NoSudo):
    def test_unchanged_while_the_base_is_unchanged(self):
        first = self.identity()
        self.assertTrue(first)
        self.assertNotIn("\n", first)
        age(os.path.join(self.build, "vmkit.img"), 500)          # not part of the base
        write(self.path("emmc-overlay-unece.qcow2"), "the unit's writes")
        read(os.path.join(self.build, "emmc.img"))
        self.assertEqual(self.identity(), first)
        self.assertEqual(self.identity(UNECE=0), first)           # the variants share the base

    def test_changes_when_the_image_is_touched(self):
        first = self.identity()
        age(os.path.join(self.build, "emmc.img"), 100)
        self.assertNotEqual(self.identity(), first)

    def test_changes_when_the_image_is_replaced(self):
        first = self.identity()
        img = os.path.join(self.build, "emmc.img")
        st = os.stat(img)
        os.rename(img, img + ".old")
        write(img, "another image, another size")
        os.utime(img, ns=(st.st_atime_ns, st.st_mtime_ns))        # even with the old time
        self.assertNotEqual(self.identity(), first)

    def test_navigation_parts_count_only_when_composed_in(self):
        plain = self.identity()
        self.with_navigation()
        navi = self.identity()
        self.assertNotEqual(navi, plain)
        self.assertEqual(self.identity(NAVI=0), plain)
        self.assertEqual(self.identity(), navi)

        age(os.path.join(self.build, "navi-stock.cow"), 100)
        touched = self.identity()
        self.assertNotEqual(touched, navi)
        self.assertEqual(self.identity(NAVI=0), plain)

        write(os.path.join(self.build, "navi.base"), "/somewhere/else/navi.img\n")
        self.assertNotEqual(self.identity(), touched)
        self.assertEqual(self.identity(NAVI=0), plain)

    def test_no_identity_without_an_image(self):
        os.remove(os.path.join(self.build, "emmc.img"))
        self.assertNotEqual(self.sh("base_identity").returncode, 0)


class PathsTest(NoSudo):
    NAMES = {  # (UNECE, navigation) -> overlay; the names in use before identities were recorded
        (0, False): "emmc-overlay.qcow2",
        (1, False): "emmc-overlay-unece.qcow2",
        (0, True): "emmc-navi-overlay.qcow2",
        (1, True): "emmc-navi-overlay-unece.qcow2",
    }

    def test_four_overlays_with_their_memory(self):
        for (unece, navi), name in sorted(self.NAMES.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            with self.subTest(unece=unece, navi=navi):
                if navi:
                    self.with_navigation()
                out = self.ok('unit_paths; printf "%s\\n" "$OVL" "$MCU_STATE" "$BASE"', UNECE=unece)
                self.assertEqual(out.splitlines(), [
                    self.path(name), self.path(name[:-len(".qcow2")] + ".mcu.json"),
                    "/dev/mapper/i5-emmc" if navi else os.path.join(self.build, "emmc.img")])
                dry = self.bash([RUN_VM], UNECE=unece, DRYRUN=1)
                self.assertEqual(dry.returncode, 0, dry.stderr)
                self.assertIn(f"cache=unsafe,file={self.path(name)} ", dry.stdout)
        self.assertEqual(len({n[:-len(".qcow2")] + ".mcu.json" for n in self.NAMES.values()}), 4)

    def test_navi_0_uses_the_plain_overlay(self):
        self.with_navigation()
        out = self.ok('unit_paths; echo "$OVL"; echo "$BASE"', UNECE=0, NAVI=0)
        self.assertEqual(out.splitlines(), [self.path("emmc-overlay.qcow2"), os.path.join(self.build, "emmc.img")])


class StateTest(NoSudo):
    OVL = "emmc-overlay-unece.qcow2"
    MEM = "emmc-overlay-unece.mcu.json"

    def state(self, **over):
        return self.sh("unit_state", **over)

    def started(self, **over):
        r = self.state(**over)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def test_new_unit(self):
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        write(self.path(self.MEM), '{"left over": 1}')            # of an overlay that was moved away
        write(self.path(self.OVL + ".base"), "an older base\n")
        r = self.started()
        self.assertIn("new unit", r.stdout)
        self.assertEqual(self.calls("qemu-img"), [
            f"qemu-img create -f qcow2 -F raw -b {self.build}/emmc.img {self.path(self.OVL)}"])
        self.assertEqual(read(self.path(self.OVL + ".base")).rstrip("\n"), self.identity())
        self.assertFalse(os.path.exists(self.path(self.MEM)))
        self.assertEqual(read(self.path("mcu_state.json")), '{"legacy": 1}')

    def test_second_call_changes_nothing(self):
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        self.started()
        before = self.tree()
        r = self.started()                       # start.sh, then run_vm.sh: no memory file yet
        self.assertEqual((r.stdout, r.stderr), ("", ""))
        self.assertEqual(self.tree(), before)
        self.assertFalse(os.path.exists(self.path(self.MEM)), "a new unit must not inherit the legacy memory")
        write(self.path(self.MEM), '{"written by": "emulator"}')
        before = self.tree()
        self.started()
        self.assertEqual(self.tree(), before)
        self.assertEqual(len(self.calls("qemu-img")), 1)

    def test_fresh_discards_overlay_and_memory(self):
        self.started()
        write(self.path(self.OVL), "the unit's writes")
        write(self.path(self.MEM), '{"user_mode": 1}')
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        other = self.path("emmc-overlay.mcu.json")
        write(other, '{"the other variant": 1}')
        r = self.started(FRESH=1)
        self.assertIn("new unit", r.stdout)
        self.assertEqual(read(self.path(self.OVL)), "")
        self.assertFalse(os.path.exists(self.path(self.MEM)))
        self.assertEqual(read(self.path(self.OVL + ".base")).rstrip("\n"), self.identity())
        self.assertEqual(read(self.path("mcu_state.json")), '{"legacy": 1}')
        self.assertEqual(read(other), '{"the other variant": 1}')

    def test_adopts_an_overlay_without_identity(self):
        write(self.path(self.OVL), "state from before identities were recorded")
        write(self.path("mcu_state.json"), '{"user_mode": 1}')
        r = self.started()
        self.assertEqual(len(r.stdout.splitlines()), 1, r.stdout)
        self.assertIn("adopted " + self.OVL, r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertEqual(read(self.path(self.OVL + ".base")).rstrip("\n"), self.identity())
        self.assertEqual(read(self.path(self.OVL)), "state from before identities were recorded")
        self.assertEqual(read(self.path(self.MEM)), '{"user_mode": 1}')
        self.assertEqual(read(self.path("mcu_state.json")), '{"user_mode": 1}')   # stays where it is
        self.assertEqual(self.calls("qemu-img"), [])
        before = self.tree()
        self.assertEqual(self.started().stdout, "")
        self.assertEqual(self.tree(), before)

    def test_adoption_keeps_memory_the_overlay_already_has(self):
        write(self.path(self.OVL), "x")
        write(self.path(self.MEM), '{"own": 1}')
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        self.started()
        self.assertEqual(read(self.path(self.MEM)), '{"own": 1}')

    def test_adoption_without_legacy_memory(self):
        write(self.path(self.OVL), "x")
        self.started()
        self.assertTrue(os.path.exists(self.path(self.OVL + ".base")))
        self.assertFalse(os.path.exists(self.path(self.MEM)))

    def test_each_variant_has_its_own_memory(self):
        write(self.path("emmc-overlay.qcow2"), "x")
        write(self.path("emmc-overlay-unece.qcow2"), "x")
        write(self.path("mcu_state.json"), '{"user_mode": 0}')
        self.started(UNECE=0)
        write(self.path("emmc-overlay.mcu.json"), '{"user_mode": 1}')          # the emulator, later
        self.started(UNECE=1)
        self.assertEqual(read(self.path("emmc-overlay-unece.mcu.json")), '{"user_mode": 0}')
        self.assertEqual(read(self.path("emmc-overlay.mcu.json")), '{"user_mode": 1}')

    def test_refuses_another_base(self):
        self.started()
        then = self.identity()
        write(self.path(self.MEM), '{"user_mode": 1}')
        age(os.path.join(self.build, "emmc.img"), 100)
        now = self.identity()
        before = self.tree()
        for dry in (0, 1):
            with self.subTest(dryrun=dry):
                r = self.state(DRYRUN=dry)
                self.assertNotEqual(r.returncode, 0)
                for word in (self.OVL, then, now, "FRESH=1", "STALE_STATE=1", self.path(self.OVL + ".base")):
                    self.assertIn(word, r.stderr)
                self.assertEqual(self.tree(), before)
        self.assertEqual(len(self.calls("qemu-img")), 1)

    def test_removing_the_record_accepts_the_base_for_good(self):
        self.started()
        write(self.path(self.OVL), "the unit's writes")
        write(self.path(self.MEM), '{"user_mode": 1}')
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        age(os.path.join(self.build, "emmc.img"), 100)
        self.assertNotEqual(self.state().returncode, 0)
        os.remove(self.path(self.OVL + ".base"))                  # the way out the refusal names
        self.assertIn("adopted", self.started().stdout)
        self.assertEqual(read(self.path(self.OVL)), "the unit's writes")
        self.assertEqual(read(self.path(self.MEM)), '{"user_mode": 1}')
        self.assertEqual(self.started().stdout, "")

    def test_failed_creation_is_not_adopted_later(self):
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        r = self.state(QEMU_IMG_FAILS=1)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not create", r.stderr)
        self.assertFalse(os.path.exists(self.path(self.OVL)))     # no half-made overlay stays
        r = self.started()
        self.assertIn("new unit", r.stdout)
        self.assertFalse(os.path.exists(self.path(self.MEM)), "a new unit must not inherit the legacy memory")

    def test_unwritable_record_leaves_no_overlay(self):
        # an overlay without a record would be adopted by the next start and given the legacy memory
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        os.mkdir(self.path(self.OVL + ".base"))                   # a record that cannot be written
        r = self.state()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not write", r.stderr)
        self.assertFalse(os.path.exists(self.path(self.OVL)))
        self.assertEqual(self.calls("qemu-img"), [])
        os.rmdir(self.path(self.OVL + ".base"))
        self.assertIn("new unit", self.started().stdout)
        self.assertFalse(os.path.exists(self.path(self.MEM)))

    def test_empty_record_is_adopted(self):
        # what a write that failed on a full disk leaves
        write(self.path(self.OVL), "x")
        write(self.path(self.OVL + ".base"), "")
        r = self.started()
        self.assertIn("adopted " + self.OVL, r.stdout)
        self.assertEqual(r.stderr, "")
        self.assertEqual(read(self.path(self.OVL + ".base")).rstrip("\n"), self.identity())

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_unreadable_record_is_reported_as_such(self):
        self.started()
        os.chmod(self.path(self.OVL + ".base"), 0)
        before = self.tree()
        for dry in (0, 1):
            with self.subTest(dryrun=dry):
                r = self.state(DRYRUN=dry)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("cannot be read", r.stderr)
                self.assertIn(self.path(self.OVL + ".base"), r.stderr)
                self.assertNotIn("another base", r.stderr)     # not a mismatch, and FRESH=1 is no remedy
                self.assertNotIn("FRESH=1", r.stderr)
                self.assertEqual(self.tree(), before)

    def test_record_is_readable_under_a_strict_umask(self):
        self.ok("umask 077; unit_state")
        self.assertEqual(os.stat(self.path(self.OVL + ".base")).st_mode & 0o044, 0o044)
        write(self.path("emmc-overlay.qcow2"), "x")               # and the one an adoption writes
        self.ok("umask 077; unit_state", UNECE=0)
        self.assertEqual(os.stat(self.path("emmc-overlay.qcow2.base")).st_mode & 0o044, 0o044)

    def rebuild(self):
        """What scripts/build_emmc.sh does to the run directory, and a new image."""
        os.makedirs(self.path("stale"), exist_ok=True)
        os.replace(self.path(self.OVL), self.path("stale/" + self.OVL))
        age(os.path.join(self.build, "emmc.img"), 100)

    def test_record_and_memory_follow_an_overlay_moved_to_stale(self):
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        self.started()
        then = self.identity()
        write(self.path(self.OVL), "the unit's writes")
        age(self.path(self.OVL + ".base"), -10)                   # the unit ran after its record was written
        write(self.path(self.MEM), '{"user_mode": 1}')
        self.rebuild()
        before = self.tree()
        self.assertIn("stale/", self.started(DRYRUN=1).stdout)
        self.assertEqual(self.tree(), before)

        self.assertIn("new unit", self.started().stdout)
        self.assertEqual(read(self.path("stale/" + self.OVL)), "the unit's writes")
        self.assertEqual(read(self.path("stale/" + self.OVL + ".base")).rstrip("\n"), then)
        self.assertEqual(read(self.path("stale/" + self.MEM)), '{"user_mode": 1}')
        self.assertEqual(read(self.path(self.OVL + ".base")).rstrip("\n"), self.identity())
        self.assertFalse(os.path.exists(self.path(self.MEM)))

        # a start of the successor that got as far as its record: that record is not the moved overlay's
        os.remove(self.path(self.OVL))
        self.assertIn("new unit", self.started().stdout)
        self.assertEqual(read(self.path("stale/" + self.OVL + ".base")).rstrip("\n"), then)
        self.assertEqual(read(self.path("stale/" + self.MEM)), '{"user_mode": 1}')

        # the next rebuild replaces the overlay in stale/, and what belongs to it
        write(self.path(self.OVL), "the successor's writes")
        age(self.path(self.OVL + ".base"), -10)
        write(self.path(self.MEM), '{"user_mode": 0}')
        then = self.identity()
        self.rebuild()
        self.started()
        self.assertEqual(read(self.path("stale/" + self.OVL + ".base")).rstrip("\n"), then)
        self.assertEqual(read(self.path("stale/" + self.MEM)), '{"user_mode": 0}')

    def test_moved_back_before_the_next_start_is_refused(self):
        self.started()
        write(self.path(self.OVL), "the unit's writes")
        self.rebuild()
        os.replace(self.path("stale/" + self.OVL), self.path(self.OVL))
        self.assertNotEqual(self.state().returncode, 0)

    def test_stale_state_starts_anyway(self):
        self.started()
        then = self.identity()
        age(os.path.join(self.build, "emmc.img"), 100)
        before = self.tree()
        r = self.started(STALE_STATE=1)
        self.assertIn("STALE_STATE=1", r.stderr)
        self.assertIn(then, r.stderr)
        self.assertEqual(self.tree(), before)                     # the record still names the old base
        self.assertNotEqual(self.state().returncode, 0)

    def test_fresh_is_the_other_way_out(self):
        self.started()
        age(os.path.join(self.build, "emmc.img"), 100)
        self.started(FRESH=1)
        self.assertEqual(read(self.path(self.OVL + ".base")).rstrip("\n"), self.identity())
        self.assertEqual(self.started().stderr, "")

    def test_refuses_a_replaced_navigation_snapshot(self):
        self.with_navigation()
        ovl = self.path("emmc-navi-overlay-unece.qcow2")
        write(ovl, "x")
        write(ovl + ".base", self.identity() + "\n")
        age(os.path.join(self.build, "navi-stock.cow"), 100)
        r = self.state()                         # refused before anything is composed
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("navi-stock.cow", r.stderr)
        self.assertEqual(self.calls("compose"), [])


class NavigationStateTest(NoSudo):
    """unit_state with the navigation partition composed in: the base is the device-mapper device."""
    OVL = "emmc-navi-overlay-unece.qcow2"
    MEM = "emmc-navi-overlay-unece.mcu.json"

    def setUp(self):
        super().setUp()
        self.with_navigation()

    def state(self, **over):
        return self.sh("unit_state", **over)

    def started(self, **over):
        r = self.state(**over)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def test_new_unit_is_created_on_the_composed_device(self):
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        self.assertIn("new unit: " + self.OVL, self.started().stdout)
        self.assertEqual(self.calls(), [                          # composed first: qemu-img opens the device
            "compose up", f"qemu-img create -f qcow2 -F raw -b /dev/mapper/i5-emmc {self.path(self.OVL)}"])
        self.assertEqual(read(self.path(self.OVL + ".base")).rstrip("\n"), self.identity())
        self.assertIn("navi-stock.cow", self.identity())
        self.assertFalse(os.path.exists(self.path(self.MEM)))

    def test_existing_unit_is_composed_and_left_alone(self):
        self.started()
        write(self.path(self.OVL), "the unit's writes")
        write(self.path(self.MEM), '{"user_mode": 1}')
        write(self.log, "")
        before = self.tree()
        self.assertEqual(self.started().stdout, "")
        self.assertEqual(self.calls(), ["compose up"])
        self.assertEqual(self.tree(), before)

    def test_adoption_composes(self):
        write(self.path(self.OVL), "state from before identities were recorded")
        write(self.path("mcu_state.json"), '{"user_mode": 1}')
        self.assertIn("adopted " + self.OVL, self.started().stdout)
        self.assertEqual(self.calls(), ["compose up"])
        self.assertEqual(read(self.path(self.OVL)), "state from before identities were recorded")
        self.assertEqual(read(self.path(self.MEM)), '{"user_mode": 1}')
        self.assertEqual(read(self.path(self.OVL + ".base")).rstrip("\n"), self.identity())

    def test_failed_composition_discards_nothing(self):
        self.started()
        write(self.path(self.OVL), "the unit's writes")
        write(self.path(self.MEM), '{"user_mode": 1}')
        write(self.log, "")
        before = self.tree()
        for over in ({"FRESH": 1}, {}):
            with self.subTest(**over):
                r = self.state(COMPOSE_FAILS=1, **over)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("composition failed", r.stderr)
                self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls("qemu-img"), [])

    def test_fresh_composes_before_it_discards(self):
        self.started()
        write(self.path(self.OVL), "the unit's writes")
        write(self.path(self.MEM), '{"user_mode": 1}')
        write(self.log, "")
        self.started(FRESH=1)
        self.assertEqual([c.split()[0] for c in self.calls()], ["compose", "qemu-img"])
        self.assertEqual(read(self.path(self.OVL)), "")
        self.assertFalse(os.path.exists(self.path(self.MEM)))

    def test_navi_0_composes_nothing(self):
        self.started(NAVI=0)
        self.assertEqual(self.calls(), [
            f"qemu-img create -f qcow2 -F raw -b {self.build}/emmc.img {self.path('emmc-overlay-unece.qcow2')}"])


class DryRunTest(NoSudo):
    def dry(self, **over):
        return self.bash([RUN_VM], DRYRUN=1, **over)

    def command(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = [line for line in r.stdout.splitlines() if "qemu-system-x86_64 " in line]
        self.assertEqual(len(lines), 1, r.stdout)
        return lines[0] + " "

    def test_no_network_card_by_default(self):
        for over in ({}, {"NET": ""}):
            cmd = self.command(self.dry(**over))
            self.assertIn(" -nic none ", cmd)
            self.assertEqual(cmd.count(" -nic "), 1)
            self.assertNotIn("user", cmd.split(" -nic ")[1])

    def test_net_user_is_restricted(self):
        cmd = self.command(self.dry(NET="user"))
        self.assertIn(" -nic user,restrict=on ", cmd)
        self.assertEqual(cmd.count(" -nic "), 1)

    def test_other_net_values_are_errors(self):
        for value in ("tap", "none", "1", "USER", "user,restrict=off"):
            with self.subTest(NET=value):
                r = self.dry(NET=value)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("NET=", r.stderr)
                self.assertNotIn("qemu-system-x86_64", r.stdout)

    def test_creates_nothing_and_starts_nothing(self):
        before = self.tree()
        r = self.dry()
        self.command(r)
        self.assertIn("would create a new unit", r.stdout)
        self.assertEqual(self.tree(), before)                     # no overlay, no dev.img, no src-cache
        self.assertEqual(self.calls(), [])

        self.with_navigation()                                    # nothing composed either
        before = self.tree()
        self.assertIn("file=" + self.path("emmc-navi-overlay-unece.qcow2"), self.command(self.dry()))
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), [])

    def test_leaves_a_missing_run_directory_missing(self):
        gone = os.path.join(self.tmp, "run2")
        self.command(self.dry(RUN=gone))
        self.assertFalse(os.path.exists(gone))

    def test_says_what_it_would_do_with_existing_state(self):
        ovl = self.path("emmc-overlay-unece.qcow2")
        write(ovl, "x")
        write(self.path("mcu_state.json"), "{}")
        before = self.tree()
        r = self.dry()
        self.command(r)
        self.assertIn("would adopt", r.stdout)
        self.assertEqual(self.tree(), before)

        write(ovl + ".base", self.identity() + "\n")
        before = self.tree()
        r = self.dry()
        self.command(r)
        self.assertIn("would use emmc-overlay-unece.qcow2", r.stdout)
        r = self.dry(FRESH=1)
        self.command(r)
        self.assertIn("would create a new unit", r.stdout)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), [])

    def test_names_the_memory_file_for_an_emulator_started_by_hand(self):
        r = self.dry()
        self.command(r)
        self.assertIn(f"--run {self.run} --state {self.path('emmc-overlay-unece.mcu.json')}", r.stdout)
        r = self.dry(NOEXEC=1)                                    # start.sh starts the emulator itself
        self.command(r)
        self.assertNotIn("--state", r.stdout)

    def test_noreboot_0_is_off(self):
        for over, want in (({}, False), ({"NOREBOOT": "0"}, False), ({"NOREBOOT": ""}, False),
                           ({"NOREBOOT": "1"}, True)):
            with self.subTest(**over):
                self.assertEqual(" -no-reboot " in self.command(self.dry(**over)), want)

    def test_start_sh_passes_a_dry_run_through(self):
        before = self.tree()
        r = self.bash([START], DRYRUN=1)
        self.assertIn(" -nic none ", self.command(r))
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls(), [])


class ProcessTest(NoSudo):
    def test_helpers_of_this_run_directory_only(self):
        other = os.path.join(self.tmp, "run", "smoke")            # a unit of its own below ours
        longer = self.run + "2"                                   # and one our name is a prefix of
        os.mkdir(other)
        os.mkdir(longer)
        emu = self.spawn("/repo/mcu/mcu_emu.py", "--run", self.run, "--state", self.path("x.mcu.json"))
        gps = self.spawn("/repo/tools/gps_feed.py", "55.6", "12.5", "--run", self.run)
        theirs = [self.spawn("/repo/mcu/mcu_emu.py", "--run", other),
                  self.spawn("/repo/tools/gps_feed.py", "55.6", "12.5", "--run", longer),
                  self.spawn("/repo/mcu/mcu_emu.py", "--rules", self.run),
                  self.spawn("/repo/tools/vmsh.py", "--run", self.run)]
        found = sorted(int(p) for p in self.ok("pids_where _is_helper").split())
        self.assertEqual(found, sorted([emu.pid, gps.pid]))

        self.ok("stop_helpers")
        self.assertEqual(self.wait_gone([emu.pid, gps.pid]), [])
        self.assertEqual([p.pid for p in theirs if not alive(p.pid)], [])
        self.assertEqual(self.ok("pids_where _is_helper").split(), [])
        self.ok("stop_helpers")                                   # nothing to stop is not an error

    def test_helpers_are_found_however_the_run_directory_is_spelled(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.run, link)
        real = self.spawn("/repo/mcu/mcu_emu.py", "--run", self.run)
        linked = self.spawn("/repo/tools/gps_feed.py", "--run", link)
        joined = self.spawn("/repo/mcu/mcu_emu.py", "--run=" + self.run + "/")
        other = self.spawn("/repo/mcu/mcu_emu.py", "--run=" + self.run + "2")
        for run in (self.run, link):
            with self.subTest(RUN=run):
                found = sorted(int(p) for p in self.ok("pids_where _is_helper", RUN=run).split())
                self.assertEqual(found, sorted([real.pid, linked.pid, joined.pid]))
        self.assertTrue(alive(other.pid))

    def test_helper_without_run_belongs_to_its_checkout(self):
        # Argument vectors only: no process is started that a start in the repository would stop.
        # $ROOT/run is compared as a string, never opened.
        default = 'RUN="$(real "$ROOT/run")"; '
        here = [("python3", "mcu/mcu_emu.py"), ("sudo", "python3", "mcu/mcu_emu.py", "--no-reset"),
                ("python3", "tools/gps_feed.py", "55.6", "12.5"),
                ("sudo", "python3", "tools/canbridge.py", "serve"), ("python3", "tools/canbridge.py", "serve", "--vcan", "i5can"),
                ("python3", os.path.join(ROOT, "mcu", "mcu_emu.py"), "--state", "/x/y.mcu.json")]
        elsewhere = [("python3", "/other/checkout/mcu/mcu_emu.py"), ("python3", "mcu/mcu_emu.py", "--run", self.run),
                     ("python3", "mcu/scan_events.py"), ("vi", "notes.txt"),
                     # the file open in an editor or named to another tool is not a running helper
                     ("vi", "mcu/mcu_emu.py"), ("git", "diff", "--", "mcu/mcu_emu.py"),
                     ("sudo", "tail", "-f", "tools/gps_feed.py"),
                     # the bridge's client commands are no helpers: a dump or a send belongs to whoever runs it
                     ("python3", "tools/canbridge.py", "dump", "60"), ("python3", "tools/canbridge.py", "send", "25d", "00"),
                     ("python3", "tools/canbridge.py", "play", "serve"), ("python3", "tools/canbridge.py")]
        for argv, want in [(a, 0) for a in here] + [(a, 1) for a in elsewhere]:
            with self.subTest(argv=argv):
                self.assertEqual(self.sh(default + '_is_helper "$@"', *argv).returncode, want)
                self.assertEqual(self.sh('_is_helper "$@"', *argv).returncode,       # the sandbox is no default
                                 0 if argv[-1] == self.run else 1)
        other = os.path.join(self.tmp, "checkout")               # another checkout's helper and its default
        os.makedirs(os.path.join(other, "run"))
        argv = ("python3", os.path.join(other, "mcu", "mcu_emu.py"))
        self.assertEqual(self.sh('_is_helper "$@"', *argv, RUN=os.path.join(other, "run")).returncode, 0)
        self.assertEqual(self.sh(default + '_is_helper "$@"', *argv).returncode, 1)

    def test_guard_refuses_while_a_unit_runs_on_these_images(self):
        r = self.bash([GUARD])
        self.assertEqual(r.returncode, 0, r.stderr)
        kit = "if=none,id=kit,format=raw,readonly=on,file=%s/vmkit.img"
        elsewhere = self.spawn("/usr/bin/qemu-system-x86_64", "-drive", kit % (self.build + "2"))
        self.assertEqual(self.bash([GUARD]).returncode, 0)        # another build directory's unit
        unit = self.spawn("/usr/bin/qemu-system-x86_64", "-drive", kit % self.build,
                          "-qmp", "unix:%s/qmp.sock,server=on,wait=off" % os.path.join(self.tmp, "run", "smoke"))
        r = self.bash([GUARD])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(str(unit.pid), r.stderr)
        self.assertNotIn(str(elsewhere.pid), r.stderr)
        unit.kill()
        unit.wait()
        self.assertEqual(self.bash([GUARD]).returncode, 0)

    def test_guard_sees_a_unit_however_the_build_directory_is_spelled(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.build, link)
        kit = "if=none,id=kit,format=raw,readonly=on,file=%s/vmkit.img"
        for theirs, ours in ((link, self.build), (self.build, link), (self.build, "build")):
            with self.subTest(theirs=theirs, ours=ours):
                unit = self.spawn("/usr/bin/qemu-system-x86_64", "-drive", kit % theirs)
                r = self.bash([GUARD], BUILD=ours)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(str(unit.pid), r.stderr)
                unit.kill()
                unit.wait()
                self.assertEqual(self.bash([GUARD], BUILD=ours).returncode, 0)


class StartTest(Sandbox):
    """start.sh from its first line to its exit trap, with stand-ins for sudo, QEMU and the helpers."""
    sudo_stub = STUB_SUDO_RUNS
    as_root = None            # the default prefix, which here is the stand-in
    MEM = "emmc-overlay-unece.mcu.json"

    def setUp(self):
        super().setUp()
        self.stub("python3", STUB_PYTHON)

    def start(self, **over):
        r = self.bash([START], HEADLESS=1, **over)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def emulator_args(self):
        lines = [c for c in self.calls("python3 ") if "mcu_emu.py" in c]
        self.assertEqual(len(lines), 1, self.calls())
        return lines[0].split()[1:]

    def test_first_start(self):
        write(self.path("mcu_state.json"), '{"legacy": 1}')
        foreign = self.spawn("/repo/mcu/mcu_emu.py", "--run", self.run + "2")
        self.start(NORESET=0)
        self.assertEqual(self.emulator_args(), [
            os.path.join(ROOT, "mcu", "mcu_emu.py"), "--run", self.run, "--state", self.path(self.MEM),
            "--can-type", "0", "--ignition", "on"])
        self.assertEqual(self.calls("emulator:"), ["emulator: no memory"])
        self.assertEqual(len(self.calls("qemu-img create")), 1)
        qemu = self.calls("qemu-system-x86_64")
        self.assertEqual(len(qemu), 1)
        self.assertIn(" -nic none", qemu[0])
        self.assertIn("file=" + self.path("emmc-overlay-unece.qcow2"), qemu[0])
        self.assertTrue(any("gps_feed.py" in c and c.endswith("--run " + self.run) for c in self.calls("python3 ")))
        # the exit trap stopped this run directory's helpers and nobody else's
        ours = self.ok("pids_where _is_helper").split()
        self.assertEqual(self.wait_gone([int(p) for p in ours]), [])
        self.assertTrue(alive(foreign.pid))

    def test_ignition_switch(self):
        for value, want in (("0", "off"), ("1", "on"), ("", "on")):          # empty: the default of config/unit.conf
            write(self.log, "")
            self.start(IGNITION=value)
            args = self.emulator_args()
            self.assertEqual(args[args.index("--ignition") + 1], want, repr(value))

    def test_profile_of_a_car(self):
        conf = self.path("mine.conf")                       # in the form tools/carlog.py profile writes
        write(conf, 'CAN_TYPE=${CAN_TYPE:-2}\nUNECE=${UNECE:-0}\nMICOM_LCD_TYPE=${MICOM_LCD_TYPE:-4}\n'
                    'MCU_CAR="${MCU_CAR-%s}"\n' % self.path("mine.json"))
        self.start(PROFILE=conf)
        args = self.emulator_args()
        self.assertEqual(args[args.index("--can-type") + 1], "2")
        self.assertEqual(args[args.index("--car") + 1], self.path("mine.json"))
        qemu = self.calls("qemu-system-x86_64")[0]
        self.assertIn("micom.lcd_type=4 ", qemu)
        self.assertIn("micom.optUNECE=0", qemu)
        write(self.log, "")
        self.start(PROFILE=conf, CAN_TYPE=0)                # what the command line says still wins
        args = self.emulator_args()
        self.assertEqual(args[args.index("--can-type") + 1], "0")
        write(self.log, "")
        self.start(PROFILE=conf, MCU_CAR="/x/other.json")   # another file of replies
        args = self.emulator_args()
        self.assertEqual(args[args.index("--car") + 1], "/x/other.json")
        write(self.log, "")
        self.start(PROFILE=conf, MCU_CAR="")                # the car's unit without the car's replies
        self.assertNotIn("--car", self.emulator_args())
        write(self.log, "")
        self.start()                                        # and without a profile nothing of it
        self.assertNotIn("--car", self.emulator_args())
        self.assertIn("micom.lcd_type=3 ", self.calls("qemu-system-x86_64")[0])

    def test_the_compositors_sharing_switch(self):
        self.start()
        self.assertIn(" DRM=1 ", self.calls("qemu-system-x86_64")[0])       # the map needs it
        write(self.log, "")
        self.start(MAP_SHARE=0)
        self.assertNotIn("DRM=1", self.calls("qemu-system-x86_64")[0])

    def test_a_profile_that_is_not_there_is_refused(self):
        for profile in (self.path("absent.conf"), "no-such-profile-here"):
            r = self.bash([START], HEADLESS=1, PROFILE=profile)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("!! no profile ", r.stderr)
            self.assertEqual(self.calls("qemu-system-x86_64"), [])

    def test_fresh_start_discards_once(self):
        self.start()
        write(self.path(self.MEM), '{"user_mode": 1}')
        write(self.log, "")
        self.start(FRESH=1, NORESET=1)
        self.assertEqual(self.emulator_args()[-1], "--no-reset")
        self.assertEqual(self.calls("emulator:"), ["emulator: no memory"])
        # run_vm.sh found the new unit in place: one overlay, and what the emulator wrote is kept
        self.assertEqual(len(self.calls("qemu-img create")), 1)
        self.assertEqual(read(self.path(self.MEM)).strip(), '{"written by": "emulator"}')

    def test_restart_keeps_the_memory(self):
        self.start()
        write(self.path(self.MEM), '{"user_mode": 1}')
        write(self.log, "")
        self.start()
        self.assertEqual(self.calls("emulator:"), ["emulator: memory present"])
        self.assertEqual(self.calls("qemu-img"), [])

    def test_refusal_starts_nothing(self):
        self.start()
        age(os.path.join(self.build, "emmc.img"), 100)
        write(self.log, "")
        r = self.bash([START], HEADLESS=1)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("STALE_STATE=1", r.stderr)
        self.assertEqual(self.calls("python3 "), [])
        self.assertEqual(self.calls("qemu-"), [])

    def test_refused_fresh_start_discards_nothing(self):
        os.utime(os.path.join(self.build, "bzImage"), (0, 0))     # older than the repository's kernel/*
        self.start()                                              # (the sandbox sets STALE_KERNEL=1)
        write(self.path("emmc-overlay-unece.qcow2"), "the unit's writes")
        write(self.path(self.MEM), '{"user_mode": 1}')
        write(self.log, "")
        before = self.tree()
        kit = os.path.join(self.build, "vmkit.img")
        for over, word in (({"NET": "usr"}, "NET=usr"), ({"KIT": "away"}, "vmkit.img"),
                           ({"STALE_KERNEL": 0}, "older than")):
            with self.subTest(**over):
                if "KIT" in over:
                    os.rename(kit, kit + ".away")
                r = self.bash([START], HEADLESS=1, FRESH=1, **over)
                if "KIT" in over:
                    os.rename(kit + ".away", kit)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(word, r.stderr)
                self.assertEqual(self.calls(), [])                # refused before sudo is asked for
                self.assertEqual(self.tree(), before)

    def test_start_with_navigation(self):
        self.with_navigation()
        self.start()
        self.assertEqual(self.calls("compose"), ["compose up", "compose up"])     # start.sh, then run_vm.sh
        self.assertEqual(self.calls("qemu-img"), [
            f"qemu-img create -f qcow2 -F raw -b /dev/mapper/i5-emmc {self.path('emmc-navi-overlay-unece.qcow2')}"])
        self.assertEqual(self.emulator_args()[3:5], ["--state", self.path("emmc-navi-overlay-unece.mcu.json")])
        qemu = self.calls("qemu-system-x86_64")
        self.assertEqual(len(qemu), 1)
        self.assertIn("file=" + self.path("emmc-navi-overlay-unece.qcow2"), qemu[0])


if __name__ == "__main__":
    unittest.main()
