#!/usr/bin/env python3
"""Checkpoints of a running unit: save it as it is this moment, and go back to that later.

    tools/checkpoint.sh save <tag>      (the .sh runs this file with sudo: the QMP socket is root's)
    tools/checkpoint.sh load <tag>
    tools/checkpoint.sh list
    tools/checkpoint.sh delete <tag>
    RUN=<dir> selects the unit (default run/).

A checkpoint is a snapshot QEMU keeps inside the unit's overlay (memory, devices and the disk as
it was), made and loaded through QMP while the unit runs; each takes a few seconds and about
2 GiB in the overlay.  Loading one puts the unit back exactly there - what it wrote since is gone.

What does not go back with it, because it is not in the VM:
  - the unit's clock: it continues from the checkpoint's time, so it lags behind the host by the
    time that has passed since (tools that match the unit's log against the host's clock -
    tools/boothealth.py - are off by that much until the unit is started anew);
  - the emulated microcontroller: its memory (factory/user mode, language) and its overrides stay
    as they are now.  The emulator writes a note "checkpoint <tag> loaded" into its trace;
  - the exchange disk (tools/push.sh, pull.sh) and the host end of the CAN bridge.
Checkpoints live and die with the overlay: FRESH=1 discards them, tools/unitstate.sh copies them
along.  A checkpoint made on one kernel or kit disk cannot be expected to load on another.

Exit status: 0; 1 with a "!!" line when the unit is not running, the tag does not exist (load,
delete) or exists already (save), or QEMU reports an error.
"""
import json
import os
import re
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEVICE = "emmc0"                     # the drive id scripts/run_vm.sh gives the unit's overlay
RE_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")


class Failed(Exception):
    pass


class Qmp:
    def __init__(self, path, timeout=30.0):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(timeout)
        try:
            self.s.connect(path)
        except OSError as e:
            self.s.close()
            raise Failed("no unit on %s (%s)" % (path, e.strerror or e))
        self.f = self.s.makefile("rw")
        self.read()                              # the greeting
        self.cmd("qmp_capabilities")

    def read(self):
        try:
            line = self.f.readline()
        except OSError as e:
            raise Failed("QMP does not answer (%s) - another tool may hold the monitor" % (e.strerror or e))
        if not line:
            raise Failed("QMP closed the connection")
        return json.loads(line)

    def cmd(self, execute, **arguments):
        self.f.write(json.dumps({"execute": execute, "arguments": arguments} if arguments else {"execute": execute}) + "\n")
        self.f.flush()
        for _ in range(1000):                    # events may come before the answer
            r = self.read()
            if "return" in r:
                return r["return"]
            if "error" in r:
                raise Failed("QEMU: %s" % r["error"].get("desc", r["error"]))
        raise Failed("no answer from QMP")

    def close(self):
        self.s.close()


def overlay(q):
    """(node name, [snapshots]) of the unit's overlay."""
    for d in q.cmd("query-block"):
        if d.get("device") == DEVICE and "inserted" in d:
            ins = d["inserted"]
            if ins.get("drv") != "qcow2":
                raise Failed("the unit's disk is %s, not a qcow2 overlay: it cannot hold a checkpoint" % ins.get("drv"))
            return ins["node-name"], ins.get("image", {}).get("snapshots", [])
    raise Failed("the unit has no drive %s" % DEVICE)


def job(q, execute, tag, node, with_vmstate=True, timeout=600.0, clock=time.time, sleep=time.sleep):
    """Run a snapshot job to its end; raises with QEMU's reason when it fails."""
    jid = "checkpoint-%d-%d" % (os.getpid(), int(clock() * 1000) % 1000000)
    args = {"job-id": jid, "tag": tag, "devices": [node]}
    if with_vmstate:
        args["vmstate"] = node
    q.cmd(execute, **args)
    end = clock() + timeout
    while True:
        mine = [j for j in q.cmd("query-jobs") if j.get("id") == jid]
        if not mine:
            return
        if mine[0].get("status") == "concluded":
            q.cmd("job-dismiss", id=jid)
            if mine[0].get("error"):
                raise Failed("QEMU: %s" % mine[0]["error"])
            return
        if clock() > end:
            raise Failed("the job did not finish in %d s (it is left to QEMU: query-jobs)" % timeout)
        sleep(0.2)


def find(snapshots, tag):
    return [s for s in snapshots if s.get("name") == tag]


def listing(snapshots):
    if not snapshots:
        return ["(no checkpoint in this unit's overlay)"]
    out = []
    for s in sorted(snapshots, key=lambda s: s.get("date-sec", 0)):
        out.append("%-24s %s  %5.2f GiB  unit up %d s" % (
            s.get("name", "?"), time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s.get("date-sec", 0))),
            s.get("vm-state-size", 0) / 2.0 ** 30, s.get("vm-clock-sec", 0)))
    return out


def tell_emulator(run, text, runner=subprocess.run):
    """A note in the emulator's trace; an emulator that does not know the command is no error."""
    try:
        runner([os.path.join(HERE, "mcuctl.sh"), "note"] + text.split(), capture_output=True, timeout=20,
               env=dict(os.environ, RUN=run))
    except (OSError, subprocess.SubprocessError):
        pass


def main(argv, connect=Qmp, runner=subprocess.run, out=None):
    out = out or sys.stdout
    run = os.path.realpath(os.environ.get("RUN") or os.path.join(os.path.dirname(HERE), "run"))
    ok = (argv == ["list"]) or (len(argv) == 2 and argv[0] in ("save", "load", "delete"))
    if not ok:
        sys.stderr.write(__doc__.split("\n\n")[1] + "\n")
        return 1
    q = None
    try:
        if len(argv) == 2 and not RE_TAG.fullmatch(argv[1]):
            raise Failed("a tag is letters, digits, dot, dash and underscore, at most 40: %s" % argv[1])
        q = connect(os.path.join(run, "qmp.sock"))
        node, snaps = overlay(q)
        if argv[0] == "list":
            out.write("\n".join(listing(snaps)) + "\n")
            return 0
        tag, have = argv[1], find(snaps, argv[1])
        if argv[0] == "save":
            if have:
                raise Failed("there is a checkpoint %s already (tools/checkpoint.sh delete %s)" % (tag, tag))
            t = time.time()
            job(q, "snapshot-save", tag, node)
            size = [s.get("vm-state-size", 0) for s in find(overlay(q)[1], tag)]
            out.write("checkpoint %s saved in %.1f s%s\n" % (tag, time.time() - t, ", %.2f GiB" % (size[0] / 2.0 ** 30) if size else ""))
            tell_emulator(run, "checkpoint %s saved" % tag, runner)
        elif not have:
            raise Failed("no checkpoint %s (tools/checkpoint.sh list)" % tag)
        elif argv[0] == "load":
            t = time.time()
            job(q, "snapshot-load", tag, node)
            if not q.cmd("query-status").get("running"):
                q.cmd("cont")
            out.write("checkpoint %s loaded in %.1f s; the unit's clock continues from the checkpoint's time\n" % (tag, time.time() - t))
            tell_emulator(run, "checkpoint %s loaded" % tag, runner)
        else:
            job(q, "snapshot-delete", tag, node, with_vmstate=False)
            out.write("checkpoint %s deleted\n" % tag)
        return 0
    except Failed as e:
        sys.stderr.write("!! %s\n" % e)
        return 1
    finally:
        if q is not None:
            q.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
