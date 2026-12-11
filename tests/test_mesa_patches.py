"""The patches of mesa/ against the Mesa source they are written for: they apply, in either order,
to the same result, and refuse a second run.  Needs the cached tarball (build/src-cache, which
scripts/fetch_sources.sh fills); without it the tests are skipped.  Nothing is compiled here."""
import glob
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATCHES = sorted(glob.glob(os.path.join(ROOT, "mesa", "patch_*.py")))


def tarball():
    version = None
    with open(os.path.join(ROOT, "config", "unit.conf")) as f:
        for line in f:
            if line.startswith("MESA_VERSION="):
                version = line.split("=", 1)[1].strip()
    path = os.path.join(os.environ.get("BUILD") or os.path.join(ROOT, "build"), "src-cache", "mesa-%s.tar.xz" % version)
    return path if version and os.path.exists(path) else None


@unittest.skipUnless(tarball(), "no cached Mesa tarball (scripts/fetch_sources.sh mesa)")
class Apply(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="mesapatch")
        with tarfile.open(tarball()) as t:              # the directories the patches touch are enough
            want = [m for m in t.getmembers() if m.isfile() and "/src/" in m.name
                    and m.name.endswith((".c", ".h")) and "/drivers/dri/" not in m.name]
            t.extractall(os.path.join(cls.tmp, "pristine"), members=want)
        cls.pristine = glob.glob(os.path.join(cls.tmp, "pristine", "mesa-*"))[0]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def tree(self, name):
        dst = os.path.join(self.tmp, name)
        shutil.copytree(self.pristine, dst)
        return dst

    def apply(self, patch, tree):
        return subprocess.run([sys.executable, patch, "."], cwd=tree, capture_output=True, text=True, timeout=120)

    def content(self, tree):
        out = {}
        for d, _, files in os.walk(tree):
            for f in files:
                p = os.path.join(d, f)
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, tree)] = fh.read()
        return out

    def test_every_patch_applies_and_the_order_does_not_matter(self):
        self.assertGreaterEqual(len(PATCHES), 2)
        a, b = self.tree("a"), self.tree("b")
        for p in PATCHES:
            r = self.apply(p, a)
            self.assertEqual(r.returncode, 0, "%s: %s" % (os.path.basename(p), r.stderr[-400:]))
            self.assertIn("patched ", r.stdout)
        for p in reversed(PATCHES):
            self.assertEqual(self.apply(p, b).returncode, 0, os.path.basename(p))
        before, after, other = self.content(self.pristine), self.content(a), self.content(b)
        self.assertEqual(after, other)
        changed = sorted(k for k in after if after[k] != before[k])
        self.assertTrue(all(k.startswith("src/") for k in changed))
        self.assertIn("src/mesa/state_tracker/st_cb_eglimage.c", changed)       # the share patch
        self.assertIn("src/gallium/drivers/llvmpipe/lp_rast.c", changed)        # the 2x MSAA patch

    def test_the_share_patch_carries_no_diagnostics_and_refuses_a_second_run(self):
        patch = os.path.join(ROOT, "mesa", "patch_share_surface.py")
        t = self.tree("c")
        self.assertEqual(self.apply(patch, t).returncode, 0)
        first = self.content(t)
        for name, data in first.items():
            self.assertNotIn(b"vm-egl", data, name)
        self.assertIn(b"texObj->MaxLevel = texObj->BaseLevel", first["src/mesa/state_tracker/st_cb_eglimage.c"])
        r = self.apply(patch, t)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.content(t), first)                                 # and it changed nothing

    def test_the_patches_are_plain_ascii(self):
        for p in PATCHES:
            with open(p, "rb") as f:
                self.assertTrue(f.read().isascii(), p)


if __name__ == "__main__":
    unittest.main()
