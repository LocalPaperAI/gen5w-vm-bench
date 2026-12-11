"""scripts/fetch_sources.sh: cached and downloaded source tarballs are only used when they match
config/sources.sha256.  Runs the real script with temporary BUILD and RUN directories, a temporary
hash list and "upstream" directories addressed as file://, so no network, firmware or root is needed.

The download tool is a stand-in named curl or wget that comes first in a PATH without the real
two.  It copies from the file:// address and writes every call into a log, so the tests can say
where a download was written and that none happened, and they run the script's wget branch on a
host that has curl.  The real tool is only used by the RealDownloader cases at the end."""
import hashlib
import os
import pathlib
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fetch_sources.sh"
BASH = shutil.which("bash")
NO_SHELL = None if BASH and shutil.which("sha256sum") else "bash and sha256sum are needed"
TOOLS = None      # set by setUpModule

# Finds the output file after the option of the tool it is named as (so the argument order of
# each branch is checked) and the address among the arguments, notes the call and whether the
# final name existed at that moment, then acts as STUB_MODE says.
STUB = r"""#!/bin/sh
case "${0##*/}" in curl) opt=-o ;; *) opt=-O ;; esac
out= url= prev=
for a; do
  [ "$prev" = "$opt" ] && out=$a
  case "$a" in file://*) url=$a ;; esac
  prev=$a
done
[ -e "${out%.part}" ] && final=present || final=absent
printf '%s\t%s\t%s\n' "${0##*/}" "$out" "$final" >> "$STUB_LOG"
case "${STUB_MODE:-copy}" in
  copy)   cp "${url#file://}" "$out" ;;                # fails without a file when nothing is served
  broken) printf partial > "$out"; exit 18 ;;          # a transfer that ends early
  stall)  printf partial > "$out"; : > "$STUB_LOG.stalled"; exec sleep 30 ;;   # one that does not end
esac
"""
# the check in the build containers (scripts/build_kernel.sh, scripts/build_mesa.sh), run in the cache
CONTAINER_CHECK = r'grep "  $1\$" "$2" | sha256sum -c -'


def setUpModule():
    """A PATH without the real curl and wget: every other tool of the host, as symbolic links."""
    global TOOLS
    d = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(d.cleanup)
    TOOLS = d.name
    for p in os.get_exec_path():
        try:
            entries = list(os.scandir(p))
        except OSError:
            continue
        for e in entries:
            if e.name in ("curl", "wget") or not (e.is_file() and os.access(e.path, os.X_OK)):
                continue
            try:
                os.symlink(os.path.abspath(e.path), os.path.join(TOOLS, e.name))
            except FileExistsError:
                pass                            # the earlier PATH entry wins, as in a lookup


def sha(data):
    return hashlib.sha256(data).hexdigest()


def real_downloader_reason():
    """Why the real download tool cannot be tried here, or None.  The script prefers curl; GNU wget
    1.x has no file:// support, so with wget alone it is tried first."""
    if NO_SHELL or shutil.which("curl"):
        return NO_SHELL
    if not shutil.which("wget"):
        return "neither curl nor wget is available"
    with tempfile.TemporaryDirectory() as d:
        src = pathlib.Path(d, "src"); src.write_bytes(b"x")
        r = subprocess.run(["wget", "-q", "-O", str(pathlib.Path(d, "dst")), src.as_uri()],
                           capture_output=True)
    return None if r.returncode == 0 else "no curl, and this wget cannot read file:// addresses"


def unit_versions():
    """The versions the script will see (config/unit.conf is sourced from the repository)."""
    names = "KERNEL_VERSION MESA_VERSION WAYLAND_VERSION WAYLAND_PROTOCOLS_VERSION LIBDRM_VERSION"
    out = subprocess.run(["bash", "-c", 'source "$1"; echo ' + " ".join("$" + n for n in names.split()),
                          "-", str(ROOT / "config" / "unit.conf")],
                         capture_output=True, text=True, check=True).stdout.split()
    return dict(zip(names.split(), out))


class Harness(unittest.TestCase):
    TOOL = "curl"       # the name the stand-in gets; None: the host's PATH and its real tool

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.cache = self.tmp / "build" / "src-cache"
        self.cache.mkdir(parents=True)
        self.sums = self.tmp / "sources.sha256"
        self.log = self.tmp / "downloads.log"
        v = unit_versions()
        major = lambda s: s.split(".")[0]
        # name -> (base variable, path below the base address): the layout of today's addresses.
        # The kernel comes first; the other four are the "mesa" group.
        self.layout = {
            f"linux-{v['KERNEL_VERSION']}.tar.xz": ("KERNEL_BASE_URL", f"v{major(v['KERNEL_VERSION'])}.x"),
            f"wayland-{v['WAYLAND_VERSION']}.tar.xz": ("WAYLAND_BASE_URL", ""),
            f"wayland-protocols-{v['WAYLAND_PROTOCOLS_VERSION']}.tar.xz": ("WAYLAND_BASE_URL", ""),
            f"libdrm-{v['LIBDRM_VERSION']}.tar.xz": ("LIBDRM_BASE_URL", ""),
            f"mesa-{v['MESA_VERSION']}.tar.xz": ("MESA_BASE_URL", f"{major(v['MESA_VERSION'])}.x"),
        }
        self.names = list(self.layout)
        self.kernel = self.names[0]
        self.good = {n: f"contents of {n}\n".encode() * 50 for n in self.names}
        self.env = dict(os.environ, BUILD=str(self.tmp / "build"), RUN=str(self.tmp / "run"),
                        SOURCES_SHA256=str(self.sums), STUB_LOG=str(self.log))
        self.env.pop("STUB_MODE", None)
        if self.TOOL:
            stubs = self.tmp / "stubs"; stubs.mkdir()
            (stubs / self.TOOL).write_text(STUB)
            (stubs / self.TOOL).chmod(0o755)
            self.env["PATH"] = f"{stubs}{os.pathsep}{TOOLS}"
        for var in {b for b, _ in self.layout.values()}:
            (self.tmp / "upstream" / var).mkdir(parents=True)
            self.env[var] = (self.tmp / "upstream" / var).as_uri()
        self.write_sums(self.names)

    def write_sums(self, names, line="{hash}  {name}\n"):
        self.sums.write_bytes(b"# test list\n" + "".join(
            line.format(hash=sha(self.good[n]), name=n) for n in names).encode())

    def fill_cache(self):
        for n in self.names:
            (self.cache / n).write_bytes(self.good[n])

    def serve(self, name, data=None):
        var, sub = self.layout[name]
        d = self.tmp / "upstream" / var / sub
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(self.good[name] if data is None else data)

    def run_fetch(self, *args, env=None, **more):
        return subprocess.run([BASH, str(SCRIPT), *args], env=env or dict(self.env, **more),
                              capture_output=True, text=True, timeout=60)

    def downloads(self):
        """The stand-in's calls: (tool, output file, final name present or absent)."""
        return [tuple(l.split("\t")) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def assert_downloaded(self, names):
        """Exactly these were asked for, each written to <name>.part while <name> did not exist."""
        self.assertEqual(self.downloads(), [(self.TOOL, str(self.cache / n) + ".part", "absent") for n in names])

    def assert_final(self, names, also=()):
        """The cache holds exactly these tarballs, intact (so no .part and no unexpected .bad)."""
        self.assertEqual(sorted(p.name for p in self.cache.iterdir()), sorted([*names, *also]))
        for n in names:
            self.assertEqual((self.cache / n).read_bytes(), self.good[n], n)


@unittest.skipIf(NO_SHELL, NO_SHELL)
class FetchSources(Harness):
    def test_good_cache_needs_no_download(self):
        self.fill_cache()                       # nothing is served
        r = self.run_fetch("all")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_downloaded([])
        self.assert_final(self.names)
        for n in self.names:
            self.assertIn(n, r.stdout)

    def test_corrupted_cached_file_is_moved_aside(self):
        self.fill_cache()
        for n in self.names:
            self.serve(n)                       # a good copy is on offer: it must not hide the finding
        bad = self.good[self.kernel][:-1] + b"X"
        (self.cache / self.kernel).write_bytes(bad)
        r = self.run_fetch("all")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.cache / self.kernel).exists(), "the bad file kept its final name")
        self.assertEqual((self.cache / (self.kernel + ".bad")).read_bytes(), bad)
        for text in (self.kernel, sha(self.good[self.kernel]), sha(bad)):
            self.assertIn(text, r.stderr)
        # the other four are still checked and stay in place; nothing was downloaded instead
        self.assert_final(self.names[1:], also=[self.kernel + ".bad"])
        self.assert_downloaded([])
        for n in self.names[1:]:
            self.assertIn(n, r.stdout)
        # the next run fetches a new copy and leaves the bad one for inspection
        r = self.run_fetch("all")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_final(self.names, also=[self.kernel + ".bad"])
        self.assert_downloaded([self.kernel])

    @unittest.skipIf(os.geteuid() == 0, "root can rename in a directory without write permission")
    def test_bad_cached_file_that_cannot_be_moved_is_still_reported(self):
        self.fill_cache()
        bad = b"not the release\n"
        (self.cache / self.kernel).write_bytes(bad)
        self.cache.chmod(0o555)                 # as in a build/ once created by another user
        self.addCleanup(self.cache.chmod, 0o755)
        r = self.run_fetch("all")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        for text in (self.kernel, sha(self.good[self.kernel]), sha(bad), "remove it by hand"):
            self.assertIn(text, r.stderr)
        for n in self.names[1:]:                # the run goes on to the other four
            self.assertIn(n, r.stdout)

    def test_missing_files_are_downloaded(self):
        for n in self.names:
            self.serve(n)
        r = self.run_fetch()                    # no argument means all
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_final(self.names)           # final names only: no .part, no .bad
        self.assert_downloaded(self.names)      # ... and each one arrived under its temporary name

    def test_download_with_wrong_content_is_rejected(self):
        for n in self.names:
            self.serve(n)
        wrong = b"not the release\n"
        self.serve(self.kernel, wrong)
        r = self.run_fetch("all")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        for text in (self.kernel, sha(self.good[self.kernel]), sha(wrong)):
            self.assertIn(text, r.stderr)
        self.assert_final(self.names[1:])       # no final file, no .part and no .bad for the kernel
        self.assert_downloaded(self.names)

    def test_failed_download_leaves_nothing(self):
        r = self.run_fetch("kernel")            # nothing is served
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(self.kernel, r.stderr)
        self.assert_final([])

    def test_broken_transfer_leaves_nothing(self):
        self.serve(self.kernel)
        r = self.run_fetch("kernel", STUB_MODE="broken")    # some bytes are written, then the tool fails
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(self.kernel, r.stderr)
        self.assert_downloaded([self.kernel])
        self.assert_final([])

    def test_interrupted_download_leaves_nothing(self):
        self.serve(self.kernel)
        stalled = pathlib.Path(f"{self.log}.stalled")       # written once the first bytes are on disk
        p = subprocess.Popen([BASH, str(SCRIPT), "kernel"], env=dict(self.env, STUB_MODE="stall"),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

        def stop():                             # the stand-in outlives the script
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()
        self.addCleanup(stop)
        deadline = time.monotonic() + 20
        while not stalled.exists():
            self.assertIsNone(p.poll(), "the script ended before the download began")
            self.assertLess(time.monotonic(), deadline, "the download did not begin")
            time.sleep(0.01)
        self.assert_downloaded([self.kernel])
        self.assertEqual([x.name for x in self.cache.iterdir()], [self.kernel + ".part"])
        p.terminate()
        self.assertNotEqual(p.wait(timeout=20), 0)
        self.assert_final([])

    def test_without_a_download_tool(self):
        env = dict(self.env, PATH=TOOLS)
        r = self.run_fetch("kernel", env=env)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("curl or wget", r.stderr)
        self.assert_final([])
        self.fill_cache()                       # a complete cache needs neither
        r = self.run_fetch("all", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_missing_hash_line_is_reported_before_anything_is_fetched(self):
        for n in self.names:
            self.serve(n)
        self.write_sums(self.names[:-1])
        r = self.run_fetch("all")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(self.names[-1], r.stderr)
        self.assertIn(str(self.sums), r.stderr)
        self.assertIn("Add the line", r.stderr)
        self.assert_downloaded([])
        self.assert_final([])

    def test_two_lines_for_one_file_are_an_error(self):
        (self.cache / self.kernel).write_bytes(self.good[self.kernel])
        with self.sums.open("a") as f:
            f.write(f"{sha(b'other')}  {self.kernel}\n")
        r = self.run_fetch("kernel")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(self.kernel, r.stderr)
        self.assert_final([self.kernel])        # an unusable list is no finding about the file

    def test_list_is_read_as_strictly_as_in_the_build_container(self):
        (self.cache / self.kernel).write_bytes(self.good[self.kernel])

        def container():
            return subprocess.run([BASH, "-euc", CONTAINER_CHECK, "-", self.kernel, str(self.sums)],
                                  cwd=self.cache, env=self.env, capture_output=True, text=True)
        r = self.run_fetch("kernel")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        c = container()
        self.assertEqual(c.returncode, 0, c.stdout + c.stderr)
        # lines the container's check does not take, or takes by another rule than "hash, two
        # spaces, name": the host step must not call the file verified with any of them
        variants = {"one space": "{hash} {name}\n", "tab": "{hash}\t{name}\n",
                    "trailing blank": "{hash}  {name} \n", "leading blank": " {hash}  {name}\n",
                    "CRLF": "{hash}  {name}\r\n", "binary mark": "{hash} *{name}\n",
                    "three spaces": "{hash}   {name}\n"}
        for what, line in variants.items():
            with self.subTest(what):
                self.write_sums([self.kernel], line=line)
                r = self.run_fetch("kernel")
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn("verified", r.stdout)
                self.assertIn(self.kernel, r.stderr)
                self.assertIn("two spaces", r.stderr)
                self.assert_final([self.kernel])

    def test_argument_selects_the_group(self):
        for n in self.names:
            self.serve(n)
        self.write_sums([self.kernel])          # the other hashes are not needed for "kernel"
        r = self.run_fetch("kernel")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_final([self.kernel])
        self.write_sums(self.names)
        r = self.run_fetch("mesa")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_final(self.names)
        self.assertNotIn(self.kernel, r.stdout)
        self.assertEqual(self.run_fetch("everything").returncode, 2)
        self.assertEqual(self.run_fetch("kernel", "mesa").returncode, 2)


class FetchSourcesWget(FetchSources):
    """The same cases through the script's wget branch: no curl in PATH."""
    TOOL = "wget"


NO_REAL_DOWNLOADER = real_downloader_reason()


@unittest.skipIf(NO_REAL_DOWNLOADER, NO_REAL_DOWNLOADER)
class RealDownloader(Harness):
    """The host's own curl (or a wget that reads file://) takes the options the script passes."""
    TOOL = None

    def test_missing_files_are_downloaded(self):
        for n in self.names:
            self.serve(n)
        r = self.run_fetch("all")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_final(self.names)

    def test_failed_download_leaves_nothing(self):
        r = self.run_fetch("kernel")            # nothing is served
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(self.kernel, r.stderr)
        self.assert_final([])


class RepositoryFiles(unittest.TestCase):
    """What can be said about the tracked files without running a build."""

    @unittest.skipUnless(shutil.which("bash"), "bash is needed to read config/unit.conf")
    def test_hash_list_covers_the_configured_versions(self):
        v = unit_versions()
        want = [f"linux-{v['KERNEL_VERSION']}.tar.xz", f"mesa-{v['MESA_VERSION']}.tar.xz",
                f"wayland-{v['WAYLAND_VERSION']}.tar.xz",
                f"wayland-protocols-{v['WAYLAND_PROTOCOLS_VERSION']}.tar.xz",
                f"libdrm-{v['LIBDRM_VERSION']}.tar.xz"]
        lines = [l for l in (ROOT / "config" / "sources.sha256").read_text().splitlines()
                 if l and not l.startswith("#")]
        for l in lines:
            self.assertRegex(l, r"^[0-9a-f]{64}  \S+$")
        have = [l.split()[1] for l in lines]
        for n in want:
            self.assertEqual(have.count(n), 1, f"{n}: exactly one line expected in config/sources.sha256")

    def test_build_scripts_fetch_on_the_host_and_download_nothing_in_the_container(self):
        # the tarball's name as each script writes it; the rest is CONTAINER_CHECK on the mounted list
        for script, group, name in (("build_kernel.sh", "kernel", "linux-$V.tar.xz"), ("build_mesa.sh", "mesa", "$1")):
            text = (ROOT / "scripts" / script).read_text()
            host, _, container = text.partition("docker run")
            self.assertIn(f'fetch_sources.sh" {group}', host, script)
            self.assertIn("/conf:ro", container, script)
            self.assertIn(f'grep "  {name}\\$" /conf/sources.sha256 | sha256sum -c -', container, script)
            self.assertNotIn("--no-check-certificate", text, script)
            self.assertIsNone(re.search(r"\b(wget|curl)\s+-", container), f"{script}: a download in the container")


if __name__ == "__main__":
    unittest.main()
