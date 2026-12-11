#!/bin/bash
# Copy host files into the running unit:   tools/push.sh <dir-in-unit> <file-or-dir>...
# The files travel as a tar archive written to the VM's exchange disk (run/dev.img) and are
# unpacked by the observer shell.  Example: tools/push.sh /tmp/mods Screen_X.qml
# The copies get the Smack floor label "_" (readable by every application); without that they would
# carry the observer shell's label and be invisible to the firmware when Smack is enforcing.
# Exit status 1 with a "!!" line when the unit is not running, the exchange disk is not found in
# the unit or unpacking fails.  The other direction: tools/pull.sh.
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"; RUN="${RUN:-$(dirname "$D")/run}"
die() { echo "!! $*" >&2; exit 1; }
q() { printf "'%s'" "${1//\'/\'\\\'\'}"; }      # one word for the unit's shell
[ $# -ge 2 ] || { sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1; }
dst=$1; shift
[ -S "$RUN/sh.sock" ] || die "the unit is not running (no $RUN/sh.sock)"
[ -f "$RUN/dev.img" ] || die "no exchange disk ($RUN/dev.img)"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
mkdir -m 700 "$tmp/in"                          # the archive's "." entry sets the mode of <dir-in-unit>, as it always did
for f in "$@"; do cp -a "$f" "$tmp/in/"; done
tar cf "$tmp/a.tar" -C "$tmp/in" .
[ "$(stat -c%s "$tmp/a.tar")" -le "$(stat -c%s "$RUN/dev.img")" ] || die "too large for the exchange disk"
S="sudo"; [ -w "$RUN/dev.img" ] && S=""
$S dd if="$tmp/a.tar" of="$RUN/dev.img" conv=notrunc,fsync status=none
# In the unit: the exchange disk is the virtio disk with the serial "devx".  Its cached blocks are
# dropped first, the host has written behind the unit's back.  The exit status says what failed.
# (VMSH_EXCHANGE names the device instead; the tests have a plain file there.)
unpack='dev=$xdev; [ -n "$dev" ] || for d in /sys/block/vd*; do [ "$(cat $d/serial 2>/dev/null)" = devx ] && dev=/dev/${d##*/}; done
[ -n "$dev" ] || exit 3
blockdev --flushbufs "$dev"
mkdir -p "$dst" || exit 4
dd if="$dev" bs=1M 2>/dev/null | tar xf - -C "$dst" || exit 5
chsmack -r -a _ "$dst" 2>/dev/null
ls "$dst" | wc -l'
rc=0; out=$("$D/guest.sh" --timeout 120 "dst=$(q "$dst"); xdev=$(q "${VMSH_EXCHANGE:-}"); $unpack") || rc=$?
[ $rc = 0 ] || [ -z "$out" ] || printf '%s\n' "$out" >&2
case $rc in
  0)   echo "files now in $dst: $(tail -n1 <<<"$out")" ;;
  3)   die "exchange disk not found in the unit (no virtio disk with the serial devx)" ;;
  4)   die "cannot create $dst in the unit" ;;
  5)   die "unpacking into $dst failed in the unit" ;;
  124) die "the unit did not finish unpacking in time" ;;
  125) die "the unit's observer shell could not be reached" ;;
  *)   die "unpacking in the unit ended with status $rc" ;;
esac
