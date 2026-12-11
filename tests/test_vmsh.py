"""Tests for tools/vmsh.py, the client of the VM's observer shell, and for the tools built on it
(push.sh, pull.sh, collect.sh, can.sh, modlive.sh).

The observer shell is stood in for by a busybox shell on a pty whose master side is relayed to a
unix socket in a temporary directory - what QEMU does with the guest's ttyS4.  The shell is started
the way guest/init-initramfs.sh starts it, because that decides how it behaves: as a background
job of a script (so with SIGINT and SIGQUIT ignored), by a loop that leads a session of its own
and restarts it a second after it ends.  (The loop opens the tty for the shell and so gets it as
the session's controlling terminal: the shell has job control.)  It edits its own command lines,
as in the unit.  The relay serves one client at a time, drops what is printed while nobody listens
and, like QEMU, stops taking the shell's output while its client does not read.
vmsh.py is run as a program, the way tools/guest.sh runs it, with VMSH_BUSYBOX naming the same
busybox.  The file-transfer tools run unchanged, too: a stand-in named sudo that just runs its
arguments comes first in PATH (guest.sh and the dd calls use sudo), and VMSH_EXCHANGE names a plain
file as the exchange disk "in the unit", where the tools otherwise look for the virtio disk.

No root, no VM, no firmware, no network.  Skipped when there is no busybox (build/busybox in the
repository, then busybox in PATH).
"""
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VMSH = os.path.join(ROOT, "tools", "vmsh.py")


def find_busybox():
    for c in (os.path.join(ROOT, "build", "busybox"), shutil.which("busybox")):
        if c and os.access(c, os.X_OK):
            return os.path.abspath(c)
    return None


BB = find_busybox()


def short_tmpdir():
    """A temporary directory whose socket paths fit sockaddr_un (107 bytes)."""
    d = tempfile.mkdtemp(prefix="vmsh-")
    if len(os.path.join(d, "sh.sock")) > 90:
        os.rmdir(d)
        d = tempfile.mkdtemp(prefix="vmsh-", dir="/tmp")
    return d


class ObserverShell:
    """`busybox sh` on a pty, relayed to the unix socket <dir>/sh.sock."""

    def __init__(self, directory, shell=True, echo=True, env=None):
        self.path = os.path.join(directory, "sh.sock")
        self.master = self.slave = self.pid = None
        if shell:
            # The slave stays open here: the unit's serial port does not go away with the shell either.
            self.master, self.slave = os.openpty()
            os.set_blocking(self.master, False)
            if not echo:                        # the shell then reads plain lines instead of editing them
                attr = termios.tcgetattr(self.slave)
                attr[3] &= ~termios.ECHO
                termios.tcsetattr(self.slave, termios.TCSANOW, attr)
            tty = os.ttyname(self.slave)
            bb = shlex.quote(BB)
            loop = "cd %s; while :; do %s sh <%s >%s 2>&1; %s sleep 1; done" % (shlex.quote(directory), bb, tty, tty, bb)
            init = "( exec %s setsid %s sh -c %s ) </dev/null >/dev/null 2>&1 & echo $!" % (bb, bb, shlex.quote(loop))
            # no PATH worth the name: what the tests run in the shell is a builtin or named in full
            r = subprocess.run([BB, "sh", "-c", init], stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                               env=dict({"PATH": "/nonexistent", "TERM": "linux", "PAGER": "cat"}, **(env or {})))
            self.pid = int(r.stdout)            # the loop: leader of the session the shells run in
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(4)
        self.wake_r, self.wake_w = os.pipe()
        self.thread = threading.Thread(target=self._relay, daemon=True)
        self.thread.start()

    def _relay(self):
        master, conn, to_pty, to_conn = self.master, None, b"", b""
        while True:
            rl = [self.wake_r, conn if conn is not None else self.srv]
            if master is not None and len(to_conn) < 65536:     # a client that does not read stalls the shell's output
                rl.append(master)
            wl = ([master] if to_pty else []) + ([conn] if conn is not None and to_conn else [])
            r, w, _ = select.select(rl, wl, [])
            if self.wake_r in r:
                break
            if self.srv in r:
                conn, _ = self.srv.accept()
                conn.setblocking(False)
                continue
            if master in r:
                data = os.read(master, 65536)
                if conn is not None:
                    to_conn += data
            if master in w:
                to_pty = to_pty[os.write(master, to_pty[:1024]):]
            if conn is not None:
                try:
                    if conn in r:
                        data = conn.recv(65536)
                        if not data:
                            raise ConnectionError
                        if master is not None:
                            to_pty += data
                    if conn in w:
                        to_conn = to_conn[conn.send(to_conn):]
                except (BlockingIOError, InterruptedError):
                    pass
                except OSError:
                    conn.close()
                    conn, to_conn = None, b""
        if conn is not None:
            conn.close()

    def _session(self):
        """The processes of the loop's session: the loop, its shell, what a timed-out command left behind."""
        pids = []
        for name in os.listdir("/proc"):
            try:
                with open("/proc/%s/stat" % name) as f:
                    if int(f.read().rsplit(")", 1)[1].split()[3]) == self.pid:
                        pids.append(int(name))
            except (OSError, IndexError, ValueError):
                pass
        return pids

    def close(self):
        if self.thread is None:
            return
        os.write(self.wake_w, b"x")
        self.thread.join(5)
        self.thread = None
        self.srv.close()
        if self.pid is not None:
            # the loop by its pid as well: just after the start it has not opened its session yet
            for pid in [self.pid] + self._session():
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        for fd in (self.master, self.slave, self.wake_r, self.wake_w):
            if fd is not None:
                os.close(fd)


@unittest.skipUnless(BB, "no busybox (build/busybox or busybox in PATH)")
class VmshCase(unittest.TestCase):
    shell = True
    echo = True

    def setUp(self):
        self.tmp = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.osh = ObserverShell(self.tmp, shell=self.shell, echo=self.echo)
        self.addCleanup(self.osh.close)

    def vmsh(self, *args, sock=None, env=None):
        """Run vmsh.py <sock> <args>; returns the CompletedProcess (stdout and stderr as bytes)."""
        e = dict(os.environ, VMSH_BUSYBOX=BB, PYTHONDONTWRITEBYTECODE="1")
        e.update(env or {})
        return subprocess.run([sys.executable, VMSH, sock or self.osh.path, *args],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=e)

    def run_ok(self, cmd, expect):
        r = self.vmsh(cmd)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, expect, b""))

    def shell_pid(self):
        """The channel shell's pid: the shell that started the driver of the leader a command's shell runs under."""
        up = "$(%s awk '{print $4}' /proc/%%s/stat)" % BB
        r = self.vmsh("echo " + up % up % "$PPID")
        self.assertEqual((r.returncode, r.stderr), (0, b""))
        return int(r.stdout)

    def type_raw(self, data):
        """Type into the channel the way an interrupted client would have left it."""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.osh.path)
        s.sendall(data)
        time.sleep(0.3)
        s.close()


class OutputTest(VmshCase):
    def test_output_is_exact(self):
        self.run_ok("echo hello", b"hello\n")
        self.run_ok("printf 'no newline'", b"no newline")
        self.run_ok("true", b"")
        self.run_ok("printf '\\n\\n  two blank lines above, a tab\\there\\n\\n'",
                    b"\n\n  two blank lines above, a tab\there\n\n")

    def test_stderr_arrives_with_the_output(self):
        self.run_ok("echo out; echo err >&2", b"out\nerr\n")

    def test_marker_like_text_and_cr_lf(self):
        # text that looks like the markers of another call and like the typed form of this one
        self.run_ok("printf 'VMSH0123456789abcdef_B\\r\\nVMSH0123456789abcdef_E 0\\r\\n'; "
                    "echo '${_vM}_E 7'; echo 'VMSH'; printf 'cr\\rcr lf\\r\\nlf\\nend\\r'",
                    b"VMSH0123456789abcdef_B\r\nVMSH0123456789abcdef_E 0\r\n"
                    b"${_vM}_E 7\nVMSH\ncr\rcr lf\r\nlf\nend\r")

    def test_all_byte_values_in_the_command(self):
        # as an argument of a program a command cannot contain NUL; everything else passes
        body = bytes(b for b in range(1, 256) if b != 0x27) + b"\r\n\r\r\n"
        r = self.vmsh(b"printf %s '" + body + b"'; echo")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, body + b"\n", b""))

    def test_long_output(self):
        r = self.vmsh(BB + " seq 1 40000")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, b"".join(b"%d\n" % i for i in range(1, 40001)))

    def test_command_longer_than_a_tty_line(self):
        word = "x" * 5800
        self.run_ok("echo %s" % word, word.encode() + b"\n")
        text = "".join("line %d: it's \"quoted\" $HOME `date` \\ %% ;\n" % i for i in range(1500))
        self.assertGreater(len(text), 50000)
        self.run_ok("%s cat <<'END_OF_TEXT'\n%sEND_OF_TEXT" % (BB, text), text.encode())

    def test_stdin_is_empty(self):
        # a command that reads its input must not eat what is typed next (or wait for it)
        self.run_ok(BB + " cat; echo done", b"done\n")

    def test_reader_that_pauses(self):
        # stdout is a pipe that nobody reads for a while (| less).  The channel has to be read all
        # the same: the command's output stalls otherwise, and the command runs into its timeout.
        e = dict(os.environ, VMSH_BUSYBOX=BB, PYTHONDONTWRITEBYTECODE="1")
        p = subprocess.Popen([sys.executable, VMSH, self.osh.path, "--timeout", "2", BB + " seq 1 100000"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e)
        time.sleep(3)
        out, err = p.communicate(timeout=30)
        self.assertEqual((p.returncode, err), (0, b""))
        self.assertEqual(out, b"".join(b"%d\n" % i for i in range(1, 100001)))

    def test_closed_stdout_keeps_the_status(self):
        e = dict(os.environ, VMSH_BUSYBOX=BB, PYTHONDONTWRITEBYTECODE="1")
        p = subprocess.Popen([sys.executable, VMSH, self.osh.path, BB + " seq 1 40000; exit 5"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e)
        self.assertEqual(p.stdout.readline(), b"1\n")
        p.stdout.close()
        err = p.stderr.read()
        p.stderr.close()
        self.assertEqual((p.wait(30), err), (5, b""))
        self.run_ok("echo next", b"next\n")


class StatusTest(VmshCase):
    def test_exit_status(self):
        for cmd, rc in (("true", 0), ("false", 1), ("(exit 42)", 42), ("/nonexistent/program", 127)):
            self.assertEqual(self.vmsh(cmd).returncode, rc, cmd)

    def test_exit_does_not_end_the_channel(self):
        pid = self.shell_pid()
        r = self.vmsh("echo before; exit 3; echo not reached")
        self.assertEqual((r.returncode, r.stdout), (3, b"before\n"))
        self.run_ok("echo still here", b"still here\n")
        self.assertEqual(self.shell_pid(), pid)

    def test_syntax_error(self):
        pid = self.shell_pid()
        for cmd in ("if then; fi", "echo 'open quote", "echo $(", ")", "echo a; }"):
            r = self.vmsh(cmd)
            self.assertNotIn(r.returncode, (0, 124, 125), cmd)
            self.run_ok("echo next", b"next\n")
        self.assertEqual(self.shell_pid(), pid)

    def test_open_here_document_in_the_command(self):
        # not an error for this shell, but it must not leave the channel waiting for the end
        r = self.vmsh(BB + " cat <<EOF\nno end")
        self.assertEqual((r.returncode, r.stdout.rstrip(b"\n")), (0, b"no end"))
        self.run_ok("echo next", b"next\n")

    def test_state_does_not_carry_over(self):
        self.run_ok("cd / && X=1 && echo $PWD", b"/\n")
        self.run_ok("echo $PWD ${X:-unset}", self.tmp.encode() + b" unset\n")

    def test_words_are_joined(self):
        # guest.sh ls -l /tmp, and mcu/scan_events.py: python3 vmsh.py <sock> <cmd>
        r = self.vmsh("echo", "a", "b  c")
        self.assertEqual((r.returncode, r.stdout), (0, b"a b c\n"))

    def test_command_that_starts_with_a_dash(self):
        self.assertEqual(self.vmsh("--", "-x").returncode, 127)
        r = self.vmsh("-x")
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"unknown option", r.stderr)


class TimeoutTest(VmshCase):
    def test_timeout_and_channel_usable_afterwards(self):
        pid = self.shell_pid()
        t0 = time.monotonic()
        r = self.vmsh("--timeout", "1", "echo started; %s sleep 30" % BB)
        # the channel shell adds its notice about the ended shell to the output
        self.assertEqual((r.returncode, r.stdout), (124, b"started\nKilled\n"))
        self.assertRegex(r.stderr, rb"^vmsh: command timed out after 1 s\n$")
        self.assertLess(time.monotonic() - t0, 6)
        self.run_ok("echo free again", b"free again\n")
        self.assertEqual(self.shell_pid(), pid)

    def test_timeout_ends_what_the_command_started(self):
        # The timeout ends the command's shell.  The rest of its pipeline and what it put in the
        # background must not live on: their output would appear in the output of later calls.
        tag = "tag%d" % os.getpid()
        r = self.vmsh("--timeout", "1", "%s sleep 30 %s & while :; do echo NOISE; %s sleep 0.2; done | %s cat - %s"
                      % (BB, tag, BB, BB, tag))
        self.assertEqual(r.returncode, 124)
        self.assertIn(b"NOISE\n", r.stdout)
        self.run_ok("echo one; %s sleep 0.7; echo two" % BB, b"one\ntwo\n")
        left = []
        for name in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open("/proc/%s/cmdline" % name, "rb") as f:
                    left += [name] if tag.encode() in f.read() else []
            except OSError:
                pass
        self.assertEqual(left, [])

    def test_status_137_of_the_command_itself(self):
        # not a timeout, but cleaned up after in the same way; the channel stays usable
        r = self.vmsh("--timeout", "20", "(while :; do echo NOISE; %s sleep 0.2; done) & %s sleep 0.3; kill -9 $$" % (BB, BB))
        self.assertEqual((r.returncode, r.stderr), (137, b""))
        self.run_ok("echo one; %s sleep 0.7; echo two" % BB, b"one\ntwo\n")

    def test_background_process_outlives_the_command(self):
        # only a timeout takes the command's processes with it
        flag = os.path.join(self.tmp, "flag")
        self.run_ok("(%s sleep 0.5; echo late > %s) >/dev/null 2>&1 &" % (BB, flag), b"")
        self.run_ok("%s sleep 1; %s cat %s" % (BB, BB, flag), b"late\n")

    def test_command_does_not_lead_its_session(self):
        # a session leader that opens a serial port gets it as its controlling terminal, and the
        # port is hung up for everybody when the leader ends
        stat = "%s awk '{print ($1 == $6 ? \"leader\" : \"member\"), $7}' /proc/%%s/stat" % BB
        self.run_ok(stat % "$$", b"member 0\n")
        self.run_ok("exec " + stat % "self", b"member 0\n")

    def test_timeout_option_forms(self):
        self.assertEqual(self.vmsh("--timeout=1", BB + " sleep 30").returncode, 124)
        r = subprocess.run([sys.executable, VMSH, "--timeout", "1", self.osh.path, BB + " sleep 30"],
                           capture_output=True, timeout=60, env=dict(os.environ, VMSH_BUSYBOX=BB))
        self.assertEqual(r.returncode, 124)
        for opt in ("--timeout", "--wait"):
            r = self.vmsh(opt, "soon", "true")
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stderr.count(b"\n"), 1)

    def test_status_137_before_the_timeout_is_the_commands(self):
        self.assertEqual(self.vmsh("--timeout", "20", "kill -9 $$").returncode, 137)

    def test_within_the_timeout(self):
        self.run_ok("%s sleep 1.5; echo slept" % BB, b"slept\n")


class ChannelStateTest(VmshCase):
    # What an earlier client can leave behind when it is killed while typing its command.  The
    # channel is brought back without ending its shell (the unit would start a new one, but only
    # after a second in which everything typed is lost).

    def test_half_typed_line(self):
        pid = self.shell_pid()
        self.type_raw(b"echo this line was never fin")
        self.run_ok("echo clean", b"clean\n")
        self.assertEqual(self.shell_pid(), pid)

    def test_open_here_document(self):
        pid = self.shell_pid()
        self.type_raw(b"_vS=$(cat <<'_VMSH_'\nZWNobyBzdGFsZQ==\nZWNobyBzdG")
        self.run_ok("echo clean", b"clean\n")
        self.assertEqual(self.shell_pid(), pid)

    def test_open_command_substitution(self):
        pid = self.shell_pid()
        self.type_raw(b"_vS=$(cat <<'_VMSH_'\nZWNobyBzdGFsZQ==\n_VMSH_\n")
        self.run_ok("echo clean", b"clean\n")
        self.assertEqual(self.shell_pid(), pid)

    def test_shell_restarts_after_ctrl_c(self):
        # The stand-in behaves like the unit here: SIGINT is ignored, a Ctrl-C at the prompt ends
        # the shell, a new one starts after a second.  A call made in that second still succeeds.
        pid = self.shell_pid()
        self.type_raw(b"\x03")
        self.run_ok("echo back", b"back\n")
        self.assertNotEqual(self.shell_pid(), pid)

    def test_busy_channel(self):
        # The shell is busy with something typed earlier: the command is not sent, so it cannot
        # run after the call has given up; once the shell is free the channel works again.
        self.type_raw(BB.encode() + b" sleep 2\n")
        r = self.vmsh("--wait", "1", "echo must-not-run > %s/ran" % self.tmp)
        self.assertEqual(r.returncode, 125)
        self.assertRegex(r.stderr, rb"^vmsh: the observer shell does not answer within 1 s [^\n]*another command[^\n]*\n$")
        self.run_ok("echo free", b"free\n")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "ran")))

    def test_second_call_waits_for_the_first(self):
        # two terminals: the second call runs when the first has ended, however short its own
        # --timeout is; with a --wait shorter than the first call's command it gives up with 125
        e = dict(os.environ, VMSH_BUSYBOX=BB, PYTHONDONTWRITEBYTECODE="1")
        first = subprocess.Popen([sys.executable, VMSH, self.osh.path, "echo begun; %s sleep 2.5; echo first" % BB],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e)
        self.addCleanup(first.kill)
        self.assertEqual(first.stdout.readline(), b"begun\n")
        r = self.vmsh("--wait=1", "echo must-not-run > %s/ran" % self.tmp)
        self.assertEqual((r.returncode, r.stdout), (125, b""))
        r = self.vmsh("--timeout", "1", "echo second")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"second\n", b""))
        self.assertEqual(first.communicate(timeout=30), (b"first\n", b""))
        self.assertEqual(first.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "ran")))

    def test_wrong_busybox_path(self):
        r = self.vmsh("echo hello", env={"VMSH_BUSYBOX": "/nonexistent/busybox"})
        self.assertEqual(r.returncode, 125)
        self.assertEqual(r.stdout, b"")
        self.assertRegex(r.stderr, rb"^vmsh: the command did not arrive intact[^\n]*\n$")
        self.run_ok("echo next", b"next\n")


class PlainTtyTest(VmshCase):
    echo = False            # a tty without echo: the shell reads whole lines from the tty's own line buffer

    def test_commands(self):
        pid = self.shell_pid()
        self.run_ok("printf 'a\\nb'; echo; echo err >&2", b"a\nb\nerr\n")
        self.assertEqual(self.vmsh("exit 3").returncode, 3)
        word = "y" * 9000
        self.run_ok("echo %s" % word, word.encode() + b"\n")
        self.assertEqual(self.vmsh("--timeout", "1", BB + " sleep 30").returncode, 124)
        self.type_raw(b"echo this line was never fin")
        self.run_ok("echo clean", b"clean\n")
        self.assertEqual(self.shell_pid(), pid)


class NoShellTest(VmshCase):
    shell = False           # the socket is there and accepts, nothing answers (unit still booting)

    def test_no_answer(self):
        r = self.vmsh("--wait", "1", "echo hello")
        self.assertEqual((r.returncode, r.stdout), (125, b""))
        self.assertRegex(r.stderr, rb"^vmsh: the observer shell does not answer[^\n]*\n$")


@unittest.skipUnless(BB, "no busybox (build/busybox or busybox in PATH)")
class NoSocketTest(unittest.TestCase):
    def setUp(self):
        self.tmp = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def vmsh(self, *args):
        return subprocess.run([sys.executable, VMSH, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=60, env=dict(os.environ, VMSH_BUSYBOX=BB, PYTHONDONTWRITEBYTECODE="1"))

    def test_missing_socket(self):
        r = self.vmsh(os.path.join(self.tmp, "sh.sock"), "echo hello")
        self.assertEqual((r.returncode, r.stdout), (125, b""))
        self.assertRegex(r.stderr, rb"^vmsh: cannot connect to [^\n]*\n$")

    def test_refused_socket(self):
        # the socket file of a unit that has stopped
        path = os.path.join(self.tmp, "sh.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        s.close()
        for args in ((path, "echo hello"), (path, "-i")):
            r = self.vmsh(*args)
            self.assertEqual((r.returncode, r.stdout), (125, b""))
            self.assertRegex(r.stderr, rb"^vmsh: cannot connect to [^\n]*\n$")

    def test_usage(self):
        for args in ((), (os.path.join(self.tmp, "sh.sock"),)):
            r = self.vmsh(*args)
            self.assertEqual((r.returncode, r.stdout), (2, b""))
            self.assertIn(b"vmsh.py <sock>", r.stderr)


@unittest.skipUnless(BB and shutil.which("bash") and shutil.which("tar"), "needs busybox, bash and tar")
class ToolsCase(unittest.TestCase):
    """tools/*.sh against the stand-in: <tmp>/run is the run directory, <tmp>/unit the unit's files."""

    def setUp(self):
        self.tmp = short_tmpdir()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.run_dir = os.path.join(self.tmp, "run")
        self.unit = os.path.join(self.tmp, "unit")
        self.disk = os.path.join(self.run_dir, "dev.img")
        self.unit_tmp = os.path.join(self.tmp, "unit-tmp")
        for d in (self.run_dir, self.unit, self.unit_tmp, os.path.join(self.tmp, "bin")):
            os.mkdir(d)
        with open(os.path.join(self.tmp, "bin", "sudo"), "w") as f:
            f.write('#!/bin/sh\nexec "$@"\n')
        os.chmod(f.name, 0o755)
        self.resize_disk(4 << 20)
        # the tools' commands in the unit name some programs without a path (tar, dd, ls)
        self.osh = ObserverShell(self.run_dir, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": self.unit_tmp})
        self.addCleanup(self.osh.close)

    def resize_disk(self, size):
        with open(self.disk, "wb") as f:
            f.truncate(size)

    def tool(self, name, *args, env=None, tools=os.path.join(ROOT, "tools")):
        e = dict(os.environ, PATH=os.path.join(self.tmp, "bin") + os.pathsep + os.environ.get("PATH", ""),
                 RUN=self.run_dir, VMSH_BUSYBOX=BB, VMSH_EXCHANGE=self.disk, PYTHONDONTWRITEBYTECODE="1")
        e.update(env or {})
        return subprocess.run(["bash", os.path.join(tools, name), *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120, env=e)

    def write(self, path, data=b"", mtime=None):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def tree(self, top):
        found = {}
        for d, _, names in os.walk(top):
            for n in names:
                with open(os.path.join(d, n), "rb") as f:
                    found[os.path.relpath(os.path.join(d, n), top)] = f.read()
        return found


class PushPullTest(ToolsCase):
    def test_push(self):
        src = os.path.join(self.tmp, "src")
        self.write(os.path.join(src, "a.qml"), b"one\n")
        self.write(os.path.join(src, "dir", "it's here.txt"), os.urandom(70000))
        dst = os.path.join(self.unit, "pushed here")
        r = self.tool("push.sh", dst, os.path.join(src, "a.qml"), os.path.join(src, "dir"))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "files now in %s: 2\n" % dst, ""))
        self.assertEqual(self.tree(dst), self.tree(src))

    def test_push_failures(self):
        src = self.write(os.path.join(self.tmp, "a.txt"), b"one\n")
        blocked = self.write(os.path.join(self.unit, "a file"))
        os.mkdir(os.path.join(self.unit, "read-only"), 0o555)
        for why, args, env in (
                ("unit is not running", (self.unit, src), {"RUN": self.tmp}),
                ("exchange disk not found in the unit", (self.unit, src), {"VMSH_EXCHANGE": ""}),
                ("cannot create", (os.path.join(blocked, "x"), src), {}),
                ("unpacking into", (os.path.join(self.unit, "read-only"), src), {})):
            r = self.tool("push.sh", *args, env=env)
            self.assertEqual((r.returncode, r.stdout), (1, ""), why)
            self.assertRegex(r.stderr, r"(?m)^!! .*%s" % why)
        self.assertEqual(self.tool("push.sh", self.unit).returncode, 1)         # usage
        self.assertEqual(self.tool("guest.sh", "echo fine").stdout, "fine\n")    # the channel is not left blocked

    def test_pull(self):
        logs = os.path.join(self.unit, "log data")
        self.write(os.path.join(logs, "dlt", "a.dlt"), os.urandom(300000))
        self.write(os.path.join(logs, "dlt", "sub", "b's.dlt"), b"nested\n")
        self.write(os.path.join(logs, "audit", "audit.log"), b"audit\n")
        dst = os.path.join(self.tmp, "out", "first")
        r = self.tool("pull.sh", os.path.join(logs, "dlt") + "/", os.path.join(logs, "audit", "audit.log"), dst)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "files now in %s: 2\n" % dst, ""))
        want = {os.path.join("dlt", k): v for k, v in self.tree(os.path.join(logs, "dlt")).items()}
        want["audit.log"] = b"audit\n"
        self.assertEqual(self.tree(dst), want)
        # -C keeps the relative names; a second pull must not see the first one's archive
        dst = os.path.join(self.tmp, "out", "second")
        r = self.tool("pull.sh", "-C", logs, "audit/audit.log", "dlt/sub", dst)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(self.tree(dst), {"audit/audit.log": b"audit\n", "dlt/sub/b's.dlt": b"nested\n"})

    def test_pull_follows_named_links(self):
        real = os.path.join(self.unit, "real")
        self.write(os.path.join(real, "dir", "f.txt"), b"in the directory\n")
        self.write(os.path.join(real, "file.txt"), b"the file\n")
        os.symlink("f.txt", os.path.join(real, "dir", "inner"))                 # a link further down stays a link
        os.symlink(os.path.join(real, "dir"), os.path.join(self.unit, "dlink"))
        os.symlink("real/file.txt", os.path.join(self.unit, "flink"))
        os.symlink("nowhere", os.path.join(self.unit, "dangling"))
        want = {"dlink/f.txt": b"in the directory\n", "dlink/inner": b"in the directory\n", "flink": b"the file\n"}
        for n, args in enumerate(((os.path.join(self.unit, "dlink"), os.path.join(self.unit, "flink")),
                                  ("-C", self.unit, "flink", "dlink"))):
            dst = os.path.join(self.tmp, "out%d" % n)
            r = self.tool("pull.sh", *args, dst)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "files now in %s: 2\n" % dst, ""))
            self.assertEqual([os.path.islink(os.path.join(dst, x)) for x in ("dlink", "flink")], [False, False])
            self.assertEqual(os.readlink(os.path.join(dst, "dlink", "inner")), "f.txt")
            self.assertEqual(self.tree(dst), want)
        r = self.tool("pull.sh", os.path.join(self.unit, "dangling"), os.path.join(self.tmp, "out9"))
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr, r"(?m)^!! not found in the unit")

    def test_pull_failures(self):
        there = self.write(os.path.join(self.unit, "there.log"), os.urandom(5000))
        dst = os.path.join(self.tmp, "out")
        for why, args, env in (
                ("unit is not running", (there, dst), {"RUN": self.tmp}),
                ("exchange disk not found in the unit", (there, dst), {"VMSH_EXCHANGE": ""}),
                ("not found in the unit", (there, os.path.join(self.unit, "not there"), dst), {}),
                ("does not fit the exchange disk", (there, dst), {"VMSH_EXCHANGE": "/dev/full"}),
                ("two paths end in the name", (there, "/elsewhere/there.log", dst), {})):
            r = self.tool("pull.sh", *args, env=env)
            self.assertEqual((r.returncode, r.stdout), (1, ""), why)
            self.assertRegex(r.stderr, r"(?m)^!! .*%s" % why)
            self.assertFalse(os.path.exists(dst), why)
        gone = os.path.join(self.unit, "not there")
        self.assertIn(gone + "\n", self.tool("pull.sh", there, gone, dst).stderr)   # the missing path is named
        self.assertRegex(self.tool("pull.sh", "/", dst).stderr, r"^!! the root directory")
        self.assertEqual(self.tool("pull.sh", there).returncode, 1)             # usage
        self.assertEqual(self.tool("guest.sh", "echo fine").stdout, "fine\n")

    def test_pull_what_can_be_read(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        d = os.path.join(self.unit, "logs")
        self.write(os.path.join(d, "open.log"), b"readable\n")
        os.chmod(self.write(os.path.join(d, "closed.log"), b"secret\n"), 0)
        dst = os.path.join(self.tmp, "out")
        r = self.tool("pull.sh", d, dst)
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("closed.log", r.stderr)
        self.assertRegex(r.stderr, r"(?m)^!! some files could not be read in the unit")
        self.assertEqual(self.tree(dst), {"logs/open.log": b"readable\n"})


class CollectTest(ToolsCase):
    def collected(self):
        dirs = [d for d in os.listdir(self.run_dir) if d.startswith("collect-")]
        self.assertEqual(len(dirs), 1, dirs)
        self.assertRegex(dirs[0], r"^collect-\d{8}T\d{6}Z$")
        return os.path.join(self.run_dir, dirs[0])

    def test_collect(self):
        self.write(os.path.join(self.run_dir, "mcu.out"), b"emulator\n")
        self.write(os.path.join(self.run_dir, "mcu.log"), b"".join(b"%d\n" % i for i in range(1, 25001)))
        logs = os.path.join(self.unit, "log_data")
        # 5 x 700 KiB do not fit a 3 MiB disk (less 1 MiB of reserve): the two newest and the small old one do
        self.resize_disk(3 << 20)
        for i in range(1, 6):
            self.write(os.path.join(logs, "dltlog", "log_%d.dlt" % i), bytes([i]) * (700 << 10), mtime=1700000000 + i)
        self.write(os.path.join(logs, "dltlog", "sub", "index"), b"idx\n", mtime=1700000000)
        audit = self.write(os.path.join(logs, "audit", "audit.log"), b"audit\n")
        missing = os.path.join(logs, "backtrace", "AppManager_info.txt")
        r = self.tool("collect.sh", os.path.join(logs, "dltlog"), audit, missing)
        self.assertEqual(r.returncode, 0, r.stderr)
        top = self.collected()
        got = self.tree(top)
        notes = got.pop("collect.txt").decode()
        for name in ("unit/systemctl-failed.txt", "unit/dmesg.txt"):           # whatever this host says
            self.assertIn(name, got)
            del got[name]
        self.assertIn(b" / ", got.pop("unit/mountinfo.txt"))
        u = "unit" + logs
        self.assertEqual(got, {
            "host/mcu.out": b"emulator\n",
            "host/mcu.log": b"".join(b"%d\n" % i for i in range(5001, 25001)),
            u + "/dltlog/log_5.dlt": bytes([5]) * (700 << 10),
            u + "/dltlog/log_4.dlt": bytes([4]) * (700 << 10),
            u + "/dltlog/sub/index": b"idx\n",
            u + "/audit/audit.log": b"audit\n"})
        self.assertIn("missing on the host: serial.log", notes)
        self.assertIn("missing on the host: mcu.trace.jsonl", notes)
        self.assertIn("missing in the unit: " + missing, notes)
        self.assertIn("the newest 3 of 6 files", notes)
        for i in (1, 2, 3):
            self.assertIn("  %s/dltlog/log_%d.dlt (716800 bytes)" % (logs, i), notes)
        self.assertNotIn("log_4.dlt", notes)
        self.assertEqual(r.stdout.splitlines()[:-1], notes.splitlines())
        self.assertEqual(os.listdir(self.unit_tmp), [])                         # nothing left behind in the unit

    def test_collect_everything_fits(self):
        logs = os.path.join(self.unit, "log_data")
        self.write(os.path.join(logs, "dltlog", "a.dlt"), b"a" * 5000)
        self.write(os.path.join(logs, "dltlog", "sub", "b.dlt"), b"b")
        r = self.tool("collect.sh", os.path.join(logs, "dltlog") + "/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.tree(os.path.join(self.collected(), "unit" + logs)),
                         {"dltlog/a.dlt": b"a" * 5000, "dltlog/sub/b.dlt": b"b"})
        self.assertIn("dltlog (2 files)", r.stdout)

    def test_collect_follows_links(self):
        # a source that is a link: what it points to is collected, under the source's path
        real = os.path.join(self.unit, "store")
        self.write(os.path.join(real, "dlt", "a.dlt"), b"a" * 3000)
        self.write(os.path.join(real, "dlt", "sub", "b.dlt"), b"b")
        self.write(os.path.join(real, "audit.log"), b"audit\n")
        logs = os.path.join(self.unit, "log_data")
        os.mkdir(logs)
        os.symlink(os.path.join(real, "dlt"), os.path.join(logs, "dltlog"))
        os.symlink("../store/audit.log", os.path.join(logs, "audit.log"))
        os.symlink("nowhere", os.path.join(logs, "gone.log"))
        r = self.tool("collect.sh", *(os.path.join(logs, n) for n in ("dltlog", "audit.log", "gone.log")))
        self.assertEqual(r.returncode, 0, r.stderr)
        got = os.path.join(self.collected(), "unit" + logs)
        self.assertEqual([os.path.islink(os.path.join(got, n)) for n in ("dltlog", "audit.log")], [False, False])
        self.assertEqual(self.tree(got), {"dltlog/a.dlt": b"a" * 3000, "dltlog/sub/b.dlt": b"b", "audit.log": b"audit\n"})
        for line in ("unit: %s/dltlog is a link to %s/dlt" % (logs, real), "unit: %s/dltlog (2 files)" % logs,
                     "unit: %s/audit.log is a link to %s/audit.log" % (logs, real), "unit: %s/audit.log (6 bytes)" % logs,
                     "missing in the unit: %s/gone.log" % logs):
            self.assertIn(line + "\n", r.stdout)

    def test_collect_without_a_running_unit(self):
        self.osh.close()
        os.unlink(self.osh.path)
        self.write(os.path.join(self.run_dir, "serial.log"), b"kernel\n")
        r = self.tool("collect.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = self.tree(self.collected())
        self.assertEqual(got.pop("host/serial.log"), b"kernel\n")
        self.assertEqual(list(got), ["collect.txt"])
        self.assertIn("unit: not running", got["collect.txt"].decode())

    def test_collect_with_a_stopped_unit(self):
        self.osh.close()                                                        # the socket file stays
        r = self.tool("collect.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("the observer shell gave no inventory (status 125)", r.stdout)


class ModliveTest(ToolsCase):
    """modlive.sh in a project directory of its own (it takes the mod from <project>/build/mods).  The
    unit's files are the host's here, so the mod's files lie under root/<the stand-in unit's directory>.
    Nothing can be bound without root: the tests cover what happens around the mount."""

    def modlive(self, *names):
        proj = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(proj, "tools"))
        for name in ("modlive.sh", "guest.sh", "push.sh", "vmsh.py"):
            shutil.copy(os.path.join(ROOT, "tools", name), os.path.join(proj, "tools"))
        for name in names:
            self.write(os.path.join(proj, "build", "mods", "m", "root") + os.path.join(self.unit, name), b"new\n")
        return self.tool("modlive.sh", "m", tools=os.path.join(proj, "tools"),
                         env={"VMSH_STAGE": os.path.join(self.unit_tmp, "modlive")})

    def test_file_the_firmware_does_not_have_is_skipped(self):
        # as at boot (guest/apply.sh): no reason to stop before the application is restarted
        r = self.modlive("ui/New.qml", "ui/sub/Other.qml")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(sorted(r.stdout.splitlines()), ["skipped %s (does not exist in the firmware)" % os.path.join(self.unit, n)
                                                         for n in ("ui/New.qml", "ui/sub/Other.qml")])

    def test_file_that_cannot_be_bound(self):
        if os.geteuid() == 0:
            self.skipTest("root can bind, and the mount would stay on the host")
        self.write(os.path.join(self.unit, "ui", "Screen.qml"), b"old\n")
        r = self.modlive("ui/Screen.qml", "ui/New.qml")
        self.assertEqual(r.returncode, 1)
        self.assertIn("skipped %s/ui/New.qml" % self.unit, r.stdout)
        self.assertNotIn("bound", r.stdout)
        self.assertRegex(r.stderr, r"(?m)^!! not every file of m could be bound")


class LogCapTest(ToolsCase):
    def setUp(self):
        super().setUp()
        self.conf = self.write(os.path.join(self.unit, "rw_data", "dlt", "dlt.conf"),
                               b"# a comment\nECUId = MANGO\nOfflineTraceMaxSize = 525000000\nOfflineTraceFileSize = 1000000\n")
        self.dir = os.path.join(self.unit, "log_data", "dltlog")
        for n in range(1, 13):
            self.write(os.path.join(self.dir, "dlt_offlinetrace.%010d.x.dlt" % n), os.urandom(1000000))
        self.write(os.path.join(self.dir, "dlt_last_log"), b"x\n")
        self.env = {"LOGCAP_CONF": self.conf, "LOGCAP_DIR": self.dir}

    def test_show(self):
        r = self.tool("logcap.sh", env=self.env)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        out = r.stdout.replace("\r", "")
        self.assertRegex(out, r"(?m)^log partition: \d+ of \d+ KiB used, \d+ free$")
        self.assertRegex(out, r"(?m)^trace files: 12, \d+ KiB$")
        self.assertIn("limit: 525000000 bytes", out)

    def test_set_removes_the_oldest_files_down_to_the_limit(self):
        r = self.tool("logcap.sh", "10", env=self.env)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        out = r.stdout.replace("\r", "")
        m = re.search(r"(?m)^removed (\d+) trace files$", out)
        self.assertTrue(m, out)
        left = sorted(f for f in os.listdir(self.dir) if f.endswith(".dlt"))
        self.assertEqual(len(left), 12 - int(m.group(1)))
        self.assertIn(len(left), (9, 10))                        # 10 MB hold nine or ten files of 1 MB
        self.assertEqual(left[-1], "dlt_offlinetrace.0000000012.x.dlt")
        self.assertNotIn("dlt_offlinetrace.0000000001.x.dlt", left)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "dlt_last_log")))
        with open(self.conf) as f:
            self.assertEqual(f.read(), "# a comment\nECUId = MANGO\nOfflineTraceMaxSize = 10000000\nOfflineTraceFileSize = 1000000\n")
        self.assertIn("limit: 10000000 bytes", out)

    def test_refusals(self):
        for args in (("5",), ("900",), ("ten",), ("-1",)):
            r = self.tool("logcap.sh", *args, env=self.env)
            self.assertEqual(r.returncode, 1, args)
            self.assertTrue(r.stderr)
        with open(self.conf, "w") as f:
            f.write("ECUId = MANGO\n")
        r = self.tool("logcap.sh", "100", env=self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no OfflineTraceMaxSize", r.stdout + r.stderr)
        self.assertEqual(len([f for f in os.listdir(self.dir) if f.endswith(".dlt")]), 12)


class FaultTest(ToolsCase):
    """fault.sh next to stand-ins for mcuctl.sh and guest.sh that record what they are asked."""

    def setUp(self):
        super().setUp()
        self.tools = os.path.join(self.tmp, "tools")
        os.mkdir(self.tools)
        shutil.copy(os.path.join(ROOT, "tools", "fault.sh"), self.tools)
        self.calls = os.path.join(self.tmp, "calls")
        with open(os.path.join(self.tools, "mcuctl.sh"), "w") as f:
            f.write('#!/bin/bash\necho "mcu $*" >> "%s"\n[ "$1" != placeholders ] || '
                    'printf "0289 AskCANMMCANMicomReq 955  default_ask=955\\n0105 SetSysUpmReset 2  echo=2\\n(a note)\\n"\n' % self.calls)
        with open(os.path.join(self.tools, "guest.sh"), "w") as f:
            f.write('#!/bin/bash\necho "guest $*" >> "%s"\necho "/dev/x 495268 491174 0 100%% /log_data"\n' % self.calls)
        for n in ("mcuctl.sh", "guest.sh"):
            os.chmod(os.path.join(self.tools, n), 0o755)
        self.unit_run = os.path.join(self.tmp, "testunit")       # not <root>/run: that is the default unit
        os.mkdir(self.unit_run)
        open(os.path.join(self.unit_run, "sh.sock"), "w").close()

    def fault(self, *args, env=None):
        return self.tool("fault.sh", *args, tools=self.tools, env=dict({"RUN": self.unit_run}, **(env or {})))

    def asked(self):
        try:
            with open(self.calls) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def test_list_and_usage(self):
        r = self.fault("list")
        self.assertEqual(r.returncode, 0)
        for name in ("micom-silent", "log-full", "compositor-crash", "ignition-off"):
            self.assertIn(name, r.stdout)
        for args in ((), ("nosuch",), ("undo",), ("undo", "list"), ("log-full", "extra")):
            r = self.fault(*args)
            self.assertEqual((r.returncode, r.stdout), (1, ""), args)
            self.assertIn("tools/fault.sh list", r.stderr)
        self.assertEqual(self.asked(), [])

    def test_the_default_unit_and_a_unit_that_is_not_running_are_refused(self):
        r = self.fault("ignition-off", env={"RUN": self.run_dir})     # <root>/run for the copy of the script
        self.assertEqual(r.returncode, 1)
        self.assertIn("faults are for test units", r.stderr)
        r = self.fault("ignition-off", env={"RUN": self.run_dir, "FAULT_ANY_UNIT": "1"})
        self.assertEqual(r.returncode, 0)
        os.remove(self.calls)
        os.remove(os.path.join(self.unit_run, "sh.sock"))
        r = self.fault("ignition-off")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no unit is running", r.stderr)
        self.assertEqual(self.asked(), [])

    def test_micom_silent_and_back(self):
        r = self.fault("micom-silent")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("2 opcodes are left unanswered", r.stdout)
        self.assertEqual(self.asked(), ["mcu placeholders", "mcu silent 0289", "mcu silent 0105"])
        r = self.fault("undo", "micom-silent")
        self.assertIn("2 opcodes are answered again", r.stdout)
        self.assertEqual(self.asked()[3:], ["mcu unset 0289", "mcu unset 0105"])
        r = self.fault("undo", "micom-silent")                   # not applied any more
        self.assertEqual(r.returncode, 1)

    def test_ignition_and_compositor_and_log(self):
        self.assertEqual(self.fault("ignition-off").returncode, 0)
        self.assertEqual(self.fault("undo", "ignition-off").returncode, 0)
        self.assertEqual(self.asked(), ["mcu send 8340 00", "mcu send 8340 2f"])
        self.assertEqual(self.fault("undo", "compositor-crash").returncode, 1)
        self.fault("compositor-crash")
        self.assertIn("pidof weston", self.asked()[-1])
        r = self.fault("log-full", env={"FAULT_FILL": "/log_data/filler"})
        self.assertEqual(r.stdout, "the log partition: 491174 KiB used, 0 free\n")
        self.assertIn("dd if=/dev/zero of=/log_data/filler", self.asked()[-1])
        self.fault("undo", "log-full", env={"FAULT_FILL": "/log_data/filler"})
        self.assertIn("rm -f /log_data/filler", self.asked()[-1])


class CanTest(ToolsCase):
    def can(self, *args):
        """can.sh next to a guest.sh that prints its arguments."""
        tools = os.path.join(self.tmp, "tools")
        if not os.path.isdir(tools):
            os.mkdir(tools)
            shutil.copy(os.path.join(ROOT, "tools", "can.sh"), tools)
            with open(os.path.join(tools, "guest.sh"), "w") as f:
                f.write('#!/bin/bash\nprintf "[%s]" "$@"\n')
            os.chmod(f.name, 0o755)
        return self.tool("can.sh", *args, tools=tools)

    def test_timeout_follows_the_command(self):
        for args, want in ((("dump",), "[--timeout][15][/usr/src/vmkit/bin/vmcan dump]"),
                           (("dump", "120"), "[--timeout][130][/usr/src/vmkit/bin/vmcan dump 120]"),
                           (("send", "25d", "0000000000800000"), "[--timeout][10][/usr/src/vmkit/bin/vmcan send 25d 0000000000800000]"),
                           (("send", "25d", "00", "600", "100"), "[--timeout][70][/usr/src/vmkit/bin/vmcan send 25d 00 600 100]")):
            r = self.can(*args)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, want, ""))

    def test_usage(self):
        for args in ((), ("dump", "soon"), ("send", "25d"), ("listen",), ("ids", "all")):
            r = self.can(*args)
            self.assertEqual((r.returncode, r.stdout), (1, ""), args)
            self.assertIn("tools/can.sh dump [seconds]", r.stderr)

    def test_send_and_dump_go_over_the_bridge_when_it_answers(self):
        self.can()                                               # sets up the tools directory
        tools = os.path.join(self.tmp, "tools")
        bus = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        bus.bind(os.path.join(self.run_dir, "canbus.sock"))
        self.addCleanup(bus.close)
        for status, want_send, want_dump in (
                (0, "<send 25d 00 3 50>", "<dump 7>"),
                (1, "[--timeout][10][/usr/src/vmkit/bin/vmcan send 25d 00 3 50]", "[--timeout][17][/usr/src/vmkit/bin/vmcan dump 07]")):
            with open(os.path.join(tools, "canbridge.py"), "w") as f:      # stands in for the bridge's client commands
                f.write('import sys\nif sys.argv[1] == "status": sys.exit(%d)\nprint("<%%s>" %% " ".join(sys.argv[1:]), end="")\n' % status)
            r = self.can("send", "25d", "00", "3", "50")
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, want_send, ""))
            r = self.can("dump", "07")
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, want_dump, ""))

    def test_ids_lists_what_the_kernel_says_is_listened_to(self):
        proc = os.path.join(self.unit, "proc-net-can")
        head = "\nreceive list 'rx_fil':\n  (any: no entry)\n  device   can_id   can_mask      function          userdata       matches  ident\n"
        row = "   can0      %s    %s  0000000060c0c53b  %016x         0  raw\n"
        self.write(os.path.join(proc, "rcvlist_all"), (head + row % ("000", "00000000", 1) + row % ("000", "00000000", 2)
                                                       + "   can1      000    00000000  0000000060c0c53b  0000000000000009         0  raw\n").encode())
        self.write(os.path.join(proc, "rcvlist_fil"), (head + "".join(row % (i, "000007ff", 0xA) for i in ("55b", "517", "0c7"))
                                                       + row % ("55b", "000007ff", 0xA)        # the same filter twice
                                                       + "".join(row % (i, "000007ff", 0xB) for i in ("55b", "25d"))
                                                       + row % ("0d1", "000007ff", 0xC)).encode())
        r = self.tool("can.sh", "ids", env={"VMCAN_PROC": proc})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(r.stdout.replace("\r", "").splitlines(),
                         ["2 sockets take every frame", "3 ids: 55b 517 0c7", "2 ids: 55b 25d", "1 id: 0d1",
                          "5 different ids are listened to with a filter"])
        r = self.tool("can.sh", "ids", env={"VMCAN_PROC": os.path.join(self.unit, "nowhere")})
        self.assertEqual(r.returncode, 1)
        self.assertIn("!! no ", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
