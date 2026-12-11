#!/bin/bash
# Fetch and verify the third-party source tarballs of the kernel and GL builds (versions:
# config/unit.conf, hashes: config/sources.sha256).  Runs on the host, where certificates can be
# checked; the build containers only read the cache.
#   scripts/fetch_sources.sh [kernel|mesa|all]
# A tarball already in build/src-cache is verified; a missing one is downloaded to <name>.part,
# verified, then renamed.  Nothing that fails verification keeps its final name: a bad download is
# removed, a bad cached file is moved aside to <name>.bad.  With a complete cache no network is used.
# The base addresses and the hash list can be set from the environment (the tests point them at
# file:// locations): KERNEL_BASE_URL WAYLAND_BASE_URL LIBDRM_BASE_URL MESA_BASE_URL SOURCES_SHA256
set -euo pipefail
source "$(dirname "$0")/common.sh"; need sha256sum awk
SUMS="${SOURCES_SHA256:-$ROOT/config/sources.sha256}"
KERNEL_BASE_URL="${KERNEL_BASE_URL:-https://cdn.kernel.org/pub/linux/kernel}"
WAYLAND_BASE_URL="${WAYLAND_BASE_URL:-https://wayland.freedesktop.org/releases}"
LIBDRM_BASE_URL="${LIBDRM_BASE_URL:-https://dri.freedesktop.org/libdrm}"
MESA_BASE_URL="${MESA_BASE_URL:-https://archive.mesa3d.org/older-versions}"

kernel=("$KERNEL_BASE_URL/v${KERNEL_VERSION%%.*}.x/linux-$KERNEL_VERSION.tar.xz")
mesa=("$WAYLAND_BASE_URL/wayland-$WAYLAND_VERSION.tar.xz"
      "$WAYLAND_BASE_URL/wayland-protocols-$WAYLAND_PROTOCOLS_VERSION.tar.xz"
      "$LIBDRM_BASE_URL/libdrm-$LIBDRM_VERSION.tar.xz"
      "$MESA_BASE_URL/${MESA_VERSION%%.*}.x/mesa-$MESA_VERSION.tar.xz")
[ $# -le 1 ] || set -- usage    # more than one argument: handled as an unknown one
case "${1:-all}" in
  kernel) urls=("${kernel[@]}") ;;
  mesa)   urls=("${mesa[@]}") ;;
  all)    urls=("${kernel[@]}" "${mesa[@]}") ;;
  *)      echo "usage: $0 [kernel|mesa|all]" >&2; exit 2 ;;
esac

[ -r "$SUMS" ] || die "hash list $SUMS not found"
# The list is read as strictly as the build containers read it (grep "  <name>$" | sha256sum -c):
# a line accepted here must not stop a build there, after its package installation.
expected() { awk -v f="$1" '$0==$1"  "f{print $1}' "$SUMS"; }
sha() { sha256sum < "$1" | cut -d' ' -f1; }
fetch() {   # url file
  if   command -v curl >/dev/null 2>&1; then curl -fsSL --retry 2 --connect-timeout 30 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then wget -nv -O "$2" "$1"
  else die "missing host tool: curl or wget (to download ${1##*/})"; fi
}
mismatch() {   # name what expected actual
  echo "!! $1: sha256 of the $2 does not match $SUMS" >&2
  echo "     expected $3" >&2
  echo "     actual   $4" >&2
}

# every hash has to be known before anything is used or downloaded (several lines for one name
# fail the pattern too: which of them is meant cannot be decided here)
for u in "${urls[@]}"; do n=${u##*/}
  [[ "$(expected "$n")" =~ ^[0-9a-f]{64}$ ]] || die "no sha256 for $n in $SUMS (exactly one line is needed, written as
   sha256sum writes it: 64 lower-case hex digits, two spaces, the name, nothing else).
   Add the line   <sha256>  $n   with the hash upstream publishes for that release
   (the comments in that file name the places), then run this again."
done

PART=""; trap '[ -z "$PART" ] || rm -f "$PART"' EXIT    # an interrupted download leaves no file behind
fail=0
for u in "${urls[@]}"; do n=${u##*/}; f="$CACHE/$n"; want=$(expected "$n")
  if [ -e "$f" ]; then
    got=$(sha "$f")
    if [ "$got" = "$want" ]; then echo "verified    $n"; continue; fi
    mismatch "$n" "cached file" "$want" "$got"
    if mv -f "$f" "$f.bad"; then echo "     moved aside to $f.bad; run this again to download a new copy" >&2
    else echo "     could not be moved aside to $f.bad: it still has its final name, remove it by hand" >&2; fi
    fail=1; continue
  fi
  echo "downloading $n  ($u)"
  PART="$f.part"; rm -f "$PART"
  if ! fetch "$u" "$PART"; then
    rm -f "$PART"; PART=""; echo "!! $n: download failed ($u)" >&2; fail=1; continue
  fi
  got=$(sha "$PART")
  if [ "$got" != "$want" ]; then
    rm -f "$PART"; PART=""; mismatch "$n" "download from $u" "$want" "$got"
    echo "     the download was removed" >&2
    fail=1; continue
  fi
  mv -f "$PART" "$f"; PART=""; echo "verified    $n (downloaded)"
done
[ $fail = 0 ] || die "not all sources are available and verified (see above)"
