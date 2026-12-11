#!/usr/bin/env python3
"""Apply the firmware's own Smack labels to a freshly extracted firmware root.

On a real unit the software update labels the read-only partitions when it installs them; the list
is the firmware's /etc/smack-relabel-ro.sh (used through /etc/smack_setup.sh.old).  A root that is
merely extracted from an archive has no labels: the firmware then repairs that on its first boot
(/etc/smack_setup_recovery.sh), but everything started before the repair has finished runs
unlabelled, which on a unit with enforcing Smack means a first boot full of denied accesses.

This does at build time what the firmware's list says, reading the list from the firmware itself:
  SMACK64EXEC on /app/bin/*, /usr/sbin/*, /usr/bin/* and <navi>/Bin/* as listed,
  SMACK64 on /etc/version.txt, /etc/host.conf, /etc/smack/accesses.d,
  SMACK64EXEC=Privileged on /etc/update_start_5w.sh.ori (the firmware's "labels are complete" mark).

usage (root):  smack_labels.py --root <mounted root>      and/or      --navi <mounted /navi>  --list <root or file>
"""
import argparse, os, re, sys

ap = argparse.ArgumentParser()
ap.add_argument("--root"); ap.add_argument("--navi")
ap.add_argument("--list", help="firmware root or smack-relabel-ro.sh to read the list from (default: --root)")
a = ap.parse_args()
lst = a.list or a.root
if lst and os.path.isdir(lst):
    lst = os.path.join(lst, "etc/smack-relabel-ro.sh")
if not lst or not os.path.isfile(lst):
    sys.exit("no label list (etc/smack-relabel-ro.sh) - is this the firmware root?")
text = open(lst, encoding="utf-8", errors="replace").read()

entries = {n: (f, l) for n, f, l in re.findall(r'^\s*(APP_\w+)=\(\s*"([^"]+)"\s+"([^"]+)"\s*\)', text, re.M)}
def members(listname):
    m = re.search(r'^%s=\((.*?)^\)' % listname, text, re.M | re.S)
    return re.findall(r'(APP_\w+)\[@\]', m.group(1)) if m else []

def inside(base, rel):
    """Resolve rel below base the way the unit would (absolute symlinks stay inside base)."""
    cur = "/"
    parts = [p for p in rel.split("/") if p]
    hops = 0
    while parts:
        p = parts.pop(0)
        nxt = os.path.normpath(os.path.join(cur, p))
        host = base + nxt
        if os.path.islink(host):
            hops += 1
            if hops > 40: return None
            t = os.readlink(host)
            parts = [x for x in t.split("/") if x] + parts
            cur = "/" if t.startswith("/") else cur
        else:
            cur = nxt
    return base + cur

n = 0
def label(base, rel, attr, value):
    global n
    p = inside(base, rel)
    if p is None or not os.path.exists(p):
        print("  not present: %s" % rel); return
    os.setxattr(p, "security." + attr, value.encode(), follow_symlinks=False)
    n += 1

if a.root:
    for listname, d in (("APP_LIST", "app/bin"), ("APP_USR_LIST", "usr/sbin"), ("APP_USR_BIN_LIST", "usr/bin")):
        for m in members(listname):
            f, l = entries[m]
            label(a.root, d + "/" + f, "SMACK64EXEC", l)
    label(a.root, "etc/version.txt", "SMACK64", "System::info")
    label(a.root, "etc/host.conf", "SMACK64", "Net::dns")
    label(a.root, "etc/smack/accesses.d", "SMACK64", "Privileged::data")
    label(a.root, "etc/update_start_5w.sh.ori", "SMACK64EXEC", "Privileged")
if a.navi:
    for m in members("APP_NAVI_LIST"):
        f, l = entries[m]
        label(a.navi, "Bin/" + f, "SMACK64EXEC", l)
print("smack labels applied: %d" % n)
