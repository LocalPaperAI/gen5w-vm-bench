#!/usr/bin/env python3
"""Drive the VM-only observer shell of the stock-init VM (a busybox shell on the guest's ttyS4,
exposed by QEMU as the unix socket run/sh.sock).  Normally used through tools/guest.sh.

    sudo python3 vmsh.py <sock> [--timeout SECONDS] [--wait SECONDS] '<command>'    one-shot
    sudo python3 vmsh.py <sock> -i                                                  interactive (Ctrl-C to quit)

One-shot prints the command's output as it arrives (stdout and stderr together: the channel is one
tty) and exits with the command's exit status.  Two statuses are the tool's own:
    124  the command ran longer than --timeout (default 40 s) and was ended in the unit
    125  the channel failed: socket missing or refused, the shell does not answer, markers missing
The channel runs one command at a time.  A call first waits for the shell to answer, at most
--wait seconds (default 40, independent of --timeout): the shell does not answer while another
call's command runs, nor while the unit starts.  Then the command is sent and --timeout counts.
The command runs in a shell of its own with stdin from /dev/null, so an "exit", a syntax error or
an open quote in it ends that shell and not the channel; for the same reason a "cd" or a variable
does not carry over to the next call.  It also runs in a session of its own, without a
controlling terminal.  After a timeout everything it started is ended with it (except what moved
on to another session with setsid), so that nothing is left to write into the output of later
calls; the last line of the output is then the shell's notice "Killed".  The same is done after
a command that ends with status 137 by itself.  What a command otherwise leaves in the
background keeps running, and what that prints appears in the output of later calls.
When this tool itself is interrupted, the command keeps running in the unit until its timeout;
until then other calls wait, and end with 125 when their --wait is over first.

The socket is created by QEMU as root, hence sudo.
"""
import base64, os, random, select, shlex, socket, sys, time

# busybox inside the unit; the override exists for the tests (tests/test_vmsh.py)
GUEST_BUSYBOX = os.environ.get("VMSH_BUSYBOX") or "/usr/src/vmkit/bin/busybox"
TIMEOUT = 40.0          # default --timeout
WAIT = 40.0             # default --wait: how long the shell may take to answer before the command is sent
GRACE = 5.0             # host-side deadline = guest-side timeout + this
MAX_CMD = 120000        # the command travels as one argument of "sh -c" (the kernel allows 128 KiB)
EX_TIMEOUT, EX_CHANNEL = 124, 125

class ChannelError(Exception):
    pass

class Channel:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.s.connect(path)
        except OSError as e:
            self.s.close()
            raise ChannelError("cannot connect to %s: %s (is the unit running?)" % (path, e.strerror or e))
        self.s.setblocking(False)
        self.buf = b""

    def _recv(self):
        try:
            c = self.s.recv(65536)
        except BlockingIOError:
            return
        except OSError as e:
            raise ChannelError("connection lost: %s" % (e.strerror or e))
        if not c:
            raise ChannelError("connection closed by the emulator")
        self.buf += c

    def wait(self, deadline, out=None):
        """Read once when data arrives; False when `deadline` has passed and nothing is waiting
        (what has arrived by then is still read: this process may be the slow one).  Meanwhile
        `out` is written as far as stdout takes it."""
        while True:
            r, w, _ = select.select([self.s], out.fds() if out else [], [], max(0.0, deadline - time.monotonic()))
            if w:
                out.push()
            if r:
                self._recv()
            if r or not w:
                return bool(r)

    def send(self, data):
        # Reads while it writes: the tty echoes everything, and a long command would otherwise
        # stall with both directions full.
        view = memoryview(data)
        while view:
            r, w, _ = select.select([self.s], [self.s], [], 10.0)
            if not r and not w:
                raise ChannelError("the channel takes no input")
            if r:
                self._recv()
            if w:
                try:
                    view = view[self.s.send(view[:4096]):]
                except BlockingIOError:
                    pass
                except OSError as e:
                    raise ChannelError("connection lost: %s" % (e.strerror or e))

    def find(self, tag):
        """Drop everything up to and including `tag`; if absent keep only a possible partial tag."""
        i = self.buf.find(tag)
        if i < 0:
            self.buf = self.buf[-(len(tag) - 1):]
            return False
        self.buf = self.buf[i + len(tag):]
        return True

class Output:
    """The command's output on its way to stdout, the tty's LF -> CR LF undone.  It is kept here
    and written when stdout takes it (Channel.wait): a reader that pauses (| less) must not keep
    the channel from being read, or the command stalls in the unit and runs into its timeout with
    the output half delivered.  A closed stdout (| head) is not an error: the rest is read and
    dropped, so that the exit status is still the command's."""
    def __init__(self, f):
        f.flush(); self.fd = f.fileno(); self.pending = bytearray()
    def write(self, data):
        if self.fd is not None:
            self.pending += data.replace(b"\r\n", b"\n")
    def fds(self):
        return [self.fd] if self.pending else []
    def push(self, everything=False):
        """Write one piece (4096 bytes: a pipe that select calls writable takes them at once), or
        all there is, however long stdout takes."""
        while self.pending:
            try:
                del self.pending[:os.write(self.fd, self.pending[:4096])]
            except BlockingIOError:             # stdout was handed over non-blocking
                select.select([], [self.fd], [])
            except BrokenPipeError:
                self.drop()
            if not everything:
                break
    def drop(self):
        self.fd = None; self.pending.clear()

def one_shot(path, cmd, timeout=TIMEOUT, out=None, wait=WAIT):
    """Run `cmd` (str or bytes) in the unit, write its output to `out` (a file with a descriptor,
    default stdout), return the exit status."""
    data = (cmd if isinstance(cmd, bytes) else os.fsencode(cmd)).rstrip(b"\n")   # $( ) drops them anyway
    if len(data) > MAX_CMD:
        raise ChannelError("command too long (%d bytes, limit %d)" % (len(data), MAX_CMD))
    out = Output(sys.stdout.buffer if out is None else out)
    secs = max(1, int(timeout + 0.999))          # busybox timeout counts whole seconds
    nonce = b"VMSH%016x" % random.getrandbits(64)
    ch = Channel(path)
    try:
        # The markers are typed as ${_vM}_B and so on: the echo of a typed line shows that text,
        # the shell's output shows "<nonce>_B".  Prompts and echo cannot be taken for output.
        #
        # 1. Wait until the shell answers.  A command is only sent to a shell that reads: typed
        # into a busy channel it would run later, after this call has given up.  Ctrl-U first
        # drops a half-typed line.  When there is no answer, the next tries also close a
        # here-document and a "$(" that an interrupted earlier call may have left open (at a
        # prompt the two lines are errors without effect), and anything typed while the shell
        # was being restarted is typed again.  No Ctrl-C: the unit starts this shell with SIGINT
        # ignored, and busybox ash then takes a Ctrl-C at its prompt as the end of its input.
        probe = b"_vM=%s; echo ${_vM}_S\n" % nonce
        typed = b"\x15" + probe
        # The tries become rarer: a shell that is busy for a minute runs every one of them later.
        end = time.monotonic() + wait; step = 1.0
        while True:
            ch.send(typed)
            again = min(time.monotonic() + step, end)
            while not (found := ch.find(nonce + b"_S\r\n")) and ch.wait(again):
                pass
            if found:
                break
            if time.monotonic() >= end:
                raise ChannelError("the observer shell does not answer within %g s (unit not up yet, or another "
                                   "command holds the channel; --wait SECONDS waits longer)" % wait)
            typed = b"\x15_VMSH_\n)\n" + probe; step = min(step + 1.0, 5.0)

        # 2. The command, base64 in a here-document: no character of it meets the line editing or
        # the channel shell's parser, and no line comes near the 1023 characters the shell takes
        # per typed line.  The byte count is checked before anything runs.
        #
        # The command's shell (C) is not started by the channel shell itself:
        #   channel shell > driver > timeout, which becomes setsid, which becomes the leader > C
        # The leader leads a session of its own and only waits for C.  The timeout ends the
        # leader; the driver sees the status 137 and ends the leader's process group, which is C
        # and everything it started - otherwise the rest of a pipeline lives on and writes into
        # the output of later calls.  C must not lead the session itself: a session leader that
        # opens a serial port for reading (cat /dev/ttyS1) gets it as its controlling terminal,
        # and the kernel hangs the port up for every process when the leader ends.  (The "exit"
        # keeps the leader from replacing itself with C.)  The driver is there because the
        # channel shell may have job control: its jobs lead process groups, a process group
        # leader cannot open a session, and setsid would fork away from the timeout.  In the
        # driver "&" and "wait" give the leader's process id.
        b64 = base64.b64encode(data)
        typed = [b"_vM=%s _vB=%s" % (nonce, shlex.quote(GUEST_BUSYBOX).encode()),
                 b"_vL='\"$0\" sh -c -- \"$1\"; exit $?'",
                 b"_vD='\"$0\" timeout -s KILL %d \"$0\" setsid \"$0\" sh -c \"$2\" \"$0\" \"$1\" & wait $!; r=$?; "
                 b"[ $r != 137 ] || kill -9 -$! 2>/dev/null; exit $r'" % secs,
                 b"_vS=$(\"$_vB\" base64 -d <<'_VMSH_'"]
        typed += [b64[i:i + 76] for i in range(0, len(b64), 76)]
        typed += [b"_VMSH_", b")",
                  b'echo ${_vM}_B; if [ "$(printf %%s "$_vS" | "$_vB" wc -c 2>/dev/null)" -eq %d ] 2>/dev/null; then '
                  b'"$_vB" sh -c "$_vD" "$_vB" "$_vS" "$_vL" </dev/null; echo ${_vM}_E $?; '
                  b'else echo ${_vM}_X; fi' % len(data)]
        ch.send(b"\n".join(typed) + b"\n")
        t0 = time.monotonic(); deadline = t0 + secs + GRACE

        # 3. Begin marker, output, end marker with the status.
        while not ch.find(nonce + b"_B\r\n"):
            if not ch.wait(deadline):
                raise ChannelError("markers not found (no answer within %d s)" % (secs + GRACE))
        e_tag, x_tag = nonce + b"_E ", nonce + b"_X\r\n"
        while True:
            if x_tag in ch.buf:
                raise ChannelError("the command did not arrive intact and was not run (or %s is not the unit's busybox)" % GUEST_BUSYBOX)
            i = ch.buf.find(e_tag)
            if i >= 0:
                out.write(ch.buf[:i]); ch.buf = ch.buf[i + len(e_tag):]
                break
            # Pass on what has arrived, less a tail that may be the start of a marker or half a CR LF.
            hold = 1 if ch.buf.endswith(b"\r") else 0
            for k in range(min(len(ch.buf), len(x_tag) - 1), hold, -1):
                if ch.buf.endswith(e_tag[:k]) or ch.buf.endswith(x_tag[:k]):
                    hold = k; break
            if len(ch.buf) > hold:
                out.write(ch.buf[:len(ch.buf) - hold]); ch.buf = ch.buf[len(ch.buf) - hold:]
            if not ch.wait(deadline, out):
                out.write(ch.buf)
                sys.stderr.write("vmsh: no end marker %d s after the %d s timeout; the channel may still be busy\n" % (GRACE, secs))
                return EX_TIMEOUT
        while b"\n" not in ch.buf:
            if not ch.wait(deadline):
                raise ChannelError("markers not found (end marker without a status)")
        try:
            rc = int(ch.buf.split(b"\n", 1)[0])
        except ValueError:
            raise ChannelError("markers not found (end marker without a status)")
        # A shell ended by the guest-side timeout reports 137 (SIGKILL).  A command that ends that
        # way on its own in the last second before the timeout is reported as timed out, too.
        if rc == 137 and time.monotonic() - t0 >= secs - 1:
            sys.stderr.write("vmsh: command timed out after %d s\n" % secs)
            return EX_TIMEOUT
        return rc
    except KeyboardInterrupt:
        out.drop(); raise                       # no waiting for a paused reader after Ctrl-C
    finally:
        ch.s.close(); out.push(everything=True)

def drain(s, idle=0.4, total=15.0):
    """Read until the stream goes idle for `idle` seconds (or `total` elapsed)."""
    out = b""; t0 = time.time()
    while time.time() - t0 < total:
        r, _, _ = select.select([s], [], [], idle)
        if r:
            chunk = s.recv(65536)
            if not chunk: break
            out += chunk
        else:
            if out: break
    return out

def interactive(path):
    s = Channel(path).s; s.setblocking(True); s.sendall(b"\n")
    print("[vmsh] interactive; Ctrl-C to quit")
    try:
        while True:
            print(drain(s).decode(errors="replace"), end="", flush=True)
            r, _, _ = select.select([sys.stdin, s], [], [], 0.2)
            if sys.stdin in r:
                line = sys.stdin.readline()
                if not line: break
                s.sendall(line.encode())
            if s in r:
                c = s.recv(65536)
                if not c: break
                sys.stdout.write(c.decode(errors="replace")); sys.stdout.flush()
    except KeyboardInterrupt:
        pass
    s.close()
    return 0

def usage(msg=None):
    sys.stderr.write("vmsh: %s\n" % msg if msg else __doc__)
    return 2

def main(argv):
    args = list(argv[1:]); sock = None; inter = False; secs = {"--timeout": TIMEOUT, "--wait": WAIT}
    # Options are taken up to the first word of the command, before or after the socket path.
    while args and not (sock is not None and not args[0].startswith("-")):
        a = args.pop(0)
        if a == "--":
            break
        elif a == "-i":
            inter = True
        elif a.split("=", 1)[0] in secs:
            a, eq, v = a.partition("=")
            if not eq:
                v = args.pop(0) if args else ""
            try:
                secs[a] = float(v)
            except ValueError:
                secs[a] = 0
            if not 0 < secs[a] < 1e6:
                return usage("%s takes a number of seconds, not '%s'" % (a, v))
        elif a in ("-h", "--help"):
            print(__doc__); return 0
        elif a.startswith("-"):
            return usage("unknown option %s (a command that starts with '-' goes after '--')" % a)
        else:
            sock = a
    if sock is None or (not inter and not args):
        return usage()
    try:
        return interactive(sock) if inter else one_shot(sock, " ".join(args), secs["--timeout"], wait=secs["--wait"])
    except ChannelError as e:
        sys.stderr.write("vmsh: %s\n" % e)
        return EX_CHANNEL
    except KeyboardInterrupt:
        sys.stderr.write("vmsh: interrupted; the command may still be running in the unit\n")
        return 130

if __name__ == "__main__":
    sys.exit(main(sys.argv))
