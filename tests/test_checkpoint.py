"""Tests for tools/checkpoint.py with a stand-in for QEMU's monitor.  No unit, no sudo."""
import importlib.util
import io
import os
import sys
import unittest
from contextlib import redirect_stderr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("checkpoint", os.path.join(ROOT, "tools", "checkpoint.py"))
cp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cp)


class FakeQmp:
    """A monitor with one qcow2 overlay; jobs conclude on the second query."""
    def __init__(self, path=None):
        self.path, self.calls, self.snaps, self.jobs = path, [], [], {}
        self.drv, self.fail, self.running, self.closed = "qcow2", {}, True, False

    def cmd(self, execute, **a):
        self.calls.append((execute, a))
        if execute == "query-block":
            return [{"device": "kit", "inserted": {"node-name": "#block1", "drv": "raw", "ro": True}},
                    {"device": "emmc0", "inserted": {"node-name": "#block131", "drv": self.drv,
                                                     "image": {"snapshots": list(self.snaps)}}}]
        if execute in ("snapshot-save", "snapshot-load", "snapshot-delete"):
            self.jobs[a["job-id"]] = {"id": a["job-id"], "type": execute, "status": "running", "tag": a["tag"]}
            return {}
        if execute == "query-jobs":
            out = [dict(j) for j in self.jobs.values()] + [{"id": "someone-elses", "status": "running"}]
            for j in self.jobs.values():
                if j["status"] == "running":
                    j["status"] = "concluded"
                    if j["type"] in self.fail:
                        j["error"] = self.fail[j["type"]]
                    elif j["type"] == "snapshot-save":
                        self.snaps.append({"name": j["tag"], "vm-state-size": 2 ** 31, "date-sec": 1794900000 + len(self.snaps),
                                           "vm-clock-sec": 45})
                    elif j["type"] == "snapshot-delete":
                        self.snaps = [s for s in self.snaps if s["name"] != j["tag"]]
                    elif j["type"] == "snapshot-load":
                        self.running = self.resume_by_itself
            return out
        if execute == "job-dismiss":
            del self.jobs[a["id"]]
            return {}
        if execute == "query-status":
            return {"running": self.running}
        if execute == "cont":
            self.running = True
            return {}
        raise AssertionError(execute)

    resume_by_itself = True

    def close(self):
        self.closed = True


class Tool(unittest.TestCase):
    def setUp(self):
        self.q = FakeQmp()
        self.told = []

    def run_main(self, argv, connect=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            st = cp.main(argv, connect=connect or (lambda path: self.q),
                         runner=lambda argv, **kw: self.told.append(argv[1:]), out=out)
        return st, out.getvalue(), err.getvalue()

    def names(self):
        return [c[0] for c in self.q.calls]

    def test_save_list_load_delete(self):
        st, out, err = self.run_main(["list"])
        self.assertEqual((st, out), (0, "(no checkpoint in this unit's overlay)\n"))
        st, out, err = self.run_main(["save", "home"])
        self.assertEqual(st, 0, err)
        self.assertRegex(out, r"^checkpoint home saved in \d+\.\d s, 2\.00 GiB\n$")
        save = [c for c in self.q.calls if c[0] == "snapshot-save"][0][1]
        self.assertEqual((save["tag"], save["vmstate"], save["devices"]), ("home", "#block131", ["#block131"]))
        self.assertEqual(self.q.jobs, {})                                   # dismissed
        self.assertEqual(self.told[-1], ["note", "checkpoint", "home", "saved"])
        st, out, err = self.run_main(["list"])
        self.assertRegex(out, r"^home +\d{4}-\d\d-\d\d \d\d:\d\d:\d\d +2\.00 GiB  unit up 45 s\n$")
        st, out, err = self.run_main(["load", "home"])
        self.assertEqual(st, 0, err)
        self.assertIn("checkpoint home loaded", out)
        self.assertIn("clock", out)
        self.assertNotIn("cont", self.names())                              # it was running again by itself
        self.assertEqual(self.told[-1], ["note", "checkpoint", "home", "loaded"])
        st, out, err = self.run_main(["delete", "home"])
        self.assertEqual((st, out), (0, "checkpoint home deleted\n"))
        delete = [c for c in self.q.calls if c[0] == "snapshot-delete"][0][1]
        self.assertNotIn("vmstate", delete)
        self.assertEqual(self.q.snaps, [])
        self.assertTrue(self.q.closed)

    def test_a_unit_left_stopped_by_the_load_is_continued(self):
        self.q.snaps = [{"name": "home"}]
        self.q.resume_by_itself = False
        st, out, err = self.run_main(["load", "home"])
        self.assertEqual(st, 0, err)
        self.assertIn("cont", self.names())
        self.assertTrue(self.q.running)

    def test_refusals(self):
        self.q.snaps = [{"name": "home"}]
        for argv, want in ((["save", "home"], "already"), (["load", "nosuch"], "no checkpoint nosuch"),
                           (["delete", "nosuch"], "no checkpoint nosuch"), (["save", "a b"], "a tag is"),
                           (["save", "-x"], "a tag is"), (["save", "x" * 41], "a tag is")):
            st, out, err = self.run_main(argv)
            self.assertEqual((st, out), (1, ""), argv)
            self.assertIn(want, err)
        self.assertNotIn("snapshot-save", self.names())
        for argv in ([], ["save"], ["list", "x"], ["frob", "x"], ["load", "a", "b"]):
            st, out, err = self.run_main(argv)
            self.assertEqual(st, 1, argv)
            self.assertIn("tools/checkpoint.sh save <tag>", err)

    def test_a_job_that_fails_is_reported_with_qemus_reason_and_dismissed(self):
        self.q.fail["snapshot-save"] = "Device '#block131' is read only"
        st, out, err = self.run_main(["save", "home"])
        self.assertEqual(st, 1)
        self.assertIn("QEMU: Device '#block131' is read only", err)
        self.assertEqual(self.q.jobs, {})
        self.assertEqual(self.told, [])

    def test_a_disk_that_is_no_overlay_and_no_unit(self):
        self.q.drv = "raw"
        st, out, err = self.run_main(["save", "home"])
        self.assertEqual(st, 1)
        self.assertIn("not a qcow2 overlay", err)

        def nobody(path):
            raise cp.Failed("no unit on %s (Connection refused)" % path)
        st, out, err = self.run_main(["list"], connect=nobody)
        self.assertEqual(st, 1)
        self.assertIn("no unit on", err)

    def test_a_job_that_never_ends(self):
        q = FakeQmp()
        t = [0.0]

        def clock():
            t[0] += 100.0
            return t[0]
        q.cmd = lambda execute, **a: [{"id": "checkpoint-%d-%d" % (os.getpid(), 100000 % 1000000), "status": "running"}] \
            if execute == "query-jobs" else {}
        with self.assertRaises(cp.Failed) as e:
            cp.job(q, "snapshot-save", "x", "#b", timeout=250.0, clock=clock, sleep=lambda s: None)
        self.assertIn("did not finish", str(e.exception))


if __name__ == "__main__":
    unittest.main()
