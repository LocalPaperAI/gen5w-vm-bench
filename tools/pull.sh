#!/bin/bash
# Copy files out of the running unit:   tools/pull.sh [-C <dir-in-unit>] <path-in-unit>... <host-dir>
# The reverse of tools/push.sh, through the same exchange disk (run/dev.img): the observer shell
# writes a header block with the archive's length and then a tar archive to the disk; this script
# reads both from the image and unpacks into <host-dir> as the invoking user.
# Every path arrives under its last name, a directory with its contents (like cp -r):
#   tools/pull.sh /log_data/audit/audit.log /log_data/backtrace out    ->  out/audit.log  out/backtrace/
# With -C the paths are relative to that directory and keep their relative names:
#   tools/pull.sh -C /log_data audit/audit.log out                     ->  out/audit/audit.log
# A named path that is a symbolic link is followed: what it points to arrives under the link's
# name.  Links further down, inside a directory, are copied as links.
# What one call copies has to fit the exchange disk (64 MiB less the header block).
# Exit status 1 with a "!!" line when the unit is not running, a path does not exist in the unit,
# the data does not fit, or a file could not be read (what could be read is unpacked all the same).
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"; RUN="${RUN:-$(dirname "$D")/run}"
BB="${VMSH_BUSYBOX:-/usr/src/vmkit/bin/busybox}"    # in the unit; the applets used below are part of it
HDR=4096                                # header block: "VMPULL1 <token> <archive bytes>", NUL-padded
die() { echo "!! $*" >&2; exit 1; }
q() { printf "'%s'" "${1//\'/\'\\\'\'}"; }      # one word for the unit's shell
usage() { sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1; }
cdir=""
if [ "${1:-}" = -C ]; then [ $# -ge 2 ] || usage; cdir=$2; shift 2; fi
[ $# -ge 2 ] || usage
dst="${!#}"; set -- "${@:1:$#-1}"
[ -S "$RUN/sh.sock" ] || die "the unit is not running (no $RUN/sh.sock)"
[ -f "$RUN/dev.img" ] || die "no exchange disk ($RUN/dev.img)"

# One tar per directory to start from (pk, below); the archives simply follow each other on the disk.
have=""; pack=""
if [ -n "$cdir" ]; then
  names=""
  for p in "$@"; do have+="have $(q "$cdir") $(q "$p"); "; names+=" $(q "$p")"; done
  pack="pk $(q "$cdir")$names; "
else
  declare -A seen
  for p in "$@"; do
    p="${p%"${p##*[!/]}"}"; [ -n "$p" ] || die "the root directory cannot be pulled as a whole: name what is in it"
    d=$(dirname -- "$p"); n=$(basename -- "$p")
    [ -z "${seen[$n]:-}" ] || die "two paths end in the name $n: pull them one by one, or with -C"
    seen[$n]=1
    have+="have $(q "$d") $(q "$n"); "; pack+="pk $(q "$d") $(q "$n"); "
  done
fi
# In the unit.  The exit status says what failed: 3 no exchange disk, 4 paths missing (listed),
# 5 does not fit, 6 nothing usable written, 7 written, but tar reported errors (shown).
# dd with 512-byte blocks read in full: tar writes whole blocks, so "N+0 records out" is the length.
# pk <dir> <name>...: tar would store a named link as a link, which on the host points nowhere or
# at a host file.  A link to a directory is therefore named as <name>/. and a link to a file gets
# an archive of its own, made with -h.  (The loop takes each name off the front of the arguments
# and puts back at the end what the one tar after it is to pack.)
# (VMSH_BUSYBOX and VMSH_EXCHANGE name another busybox and the device; the tests use them.)
token=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')
script="B=$(q "$BB"); tok=$token; seek=$((HDR / 512)); xdev=$(q "${VMSH_EXCHANGE:-}")
"'dev=$xdev; [ -n "$dev" ] || for d in /sys/block/vd*; do [ "$(cat $d/serial 2>/dev/null)" = devx ] && dev=/dev/${d##*/}; done
[ -n "$dev" ] || exit 3
miss=0; have() { [ -e "$1/$2" ] || { echo "${1%/}/$2"; miss=1; }; }
pk() { c=$1; shift
  for n; do shift
    if [ ! -L "$c/$n" ]; then set -- "$@" "$n"
    elif [ -d "$c/$n" ]; then set -- "$@" "$n/."
    else "$B" tar chf - -C "$c" -- "$n" || r=1; fi
  done
  [ $# = 0 ] || "$B" tar cf - -C "$c" -- "$@" || r=1; }
'"$have"'
[ $miss = 0 ] || exit 4
set -o pipefail
st=$( { r=0; '"$pack"'[ $r = 0 ]; } | "$B" dd of="$dev" bs=512 seek=$seek iflag=fullblock conv=notrunc,fsync 2>&1 )
rc=$?
case "$st" in *"No space left"*) exit 5 ;; esac
set -- $(echo "$st" | "$B" sed -n "s/^\([0-9]*\)+0 records out\$/\1/p")
[ -n "${1:-}" ] || { echo "$st"; exit 6; }
printf "VMPULL1 %s %s\n" $tok $(($1 * 512)) | "$B" dd of="$dev" bs='"$HDR"' count=1 conv=sync,notrunc,fsync 2>/dev/null || exit 6
[ $rc = 0 ] || exit 7'
rc=0; out=$("$D/guest.sh" --timeout 300 "$script") || rc=$?
[ -z "$out" ] || printf '%s\n' "$out" >&2
size=$(stat -c%s "$RUN/dev.img")
case $rc in
  0|7) ;;
  3)   die "exchange disk not found in the unit (no virtio disk with the serial devx)" ;;
  4)   die "not found in the unit (listed above)" ;;
  5)   die "does not fit the exchange disk ($((size - HDR)) bytes): $*" ;;
  6)   die "packing failed in the unit" ;;
  124) die "the unit did not finish packing in time" ;;
  125) die "the unit's observer shell could not be reached" ;;
  *)   die "packing in the unit ended with status $rc" ;;
esac
# On the host.  QEMU writes the image with O_DIRECT (cache=none), so it is read the same way and
# not through pages cached before the unit wrote.  The token shows the header is this call's.
S="sudo"; [ -r "$RUN/dev.img" ] && S=""
direct=direct; $S dd if="$RUN/dev.img" of=/dev/null bs=$HDR count=1 iflag=direct status=none 2>/dev/null ||
  direct=fullblock                      # a file system without O_DIRECT (QEMU would not use cache=none on it)
read -r magic tok len < <($S dd if="$RUN/dev.img" bs=$HDR count=1 iflag=$direct status=none | tr -d '\0' | head -n1) || true
{ [ "${magic:-}" = VMPULL1 ] && [ "${tok:-}" = "$token" ] && [[ ${len:-} =~ ^[0-9]+$ ]] && [ "$len" -le $((size - HDR)) ]; } ||
  die "no header of this call on $RUN/dev.img (is it the image the running unit uses?)"
mkdir -p "$dst"
# whole blocks are read; what follows the archive is dropped (-i: several archives in a row)
$S dd if="$RUN/dev.img" bs=1M iflag=$direct,skip_bytes skip=$HDR count=$(((len + 1048575) / 1048576)) status=none |
  { head -c "$len"; cat >/dev/null; } | tar xf - -i -C "$dst" || die "unpacking into $dst failed"
[ $rc = 0 ] || die "some files could not be read in the unit (messages above); the rest is in $dst"
echo "files now in $dst: $(ls "$dst" | wc -l)"
