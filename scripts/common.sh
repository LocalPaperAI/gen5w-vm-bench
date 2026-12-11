# Sourced by every script: repository paths and unit configuration.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD="${BUILD:-$ROOT/build}"          # generated artefacts (kernel, GL kit, disk images)
case "$BUILD" in /*) ;; *) BUILD="$PWD/$BUILD" ;; esac     # absolute: a unit is recognised by its kit disk's path
RUN="${RUN:-$ROOT/run}"                # runtime state (sockets, logs, the unit's eMMC overlay, MCU memory)
FW="${FIRMWARE:-$ROOT/firmware}"       # your firmware inputs - see firmware/README.md
CACHE="$BUILD/src-cache"               # downloaded third-party sources
# shellcheck disable=SC1091
source "$ROOT/config/unit.conf"
[ "${DRYRUN:-0}" = 1 ] || mkdir -p "$BUILD" "$RUN" "$CACHE"     # DRYRUN (run_vm.sh) changes nothing on disk
# absolute and free of symbolic links, so that "the helpers of this run directory" below is one exact
# string whatever the caller's directory and whichever way the caller spelled the path
RUN="$(CDPATH= cd -- "$RUN" 2>/dev/null && pwd -P || echo "$RUN")"
die() { echo "!! $*" >&2; exit 1; }
need() { for c in "$@"; do command -v "$c" >/dev/null 2>&1 || die "missing host tool: $c"; done; }
real() { readlink -f "$1"; }
on() { [ -n "${1:-}" ] && [ "$1" != 0 ]; }      # a switch (NORESET, NOREBOOT): unset, empty and 0 mean off
# Prefix for the privileged steps on unit state: the overlays are created by root and the emulator
# runs as root, so their files belong to root.  The tests run the same code with an empty prefix.
AS_ROOT="${AS_ROOT-sudo}"
# Composes the eMMC with the navigation partition (needs root and device-mapper); a variable for the
# same reason.
COMPOSE_EMMC="${COMPOSE_EMMC:-$ROOT/scripts/compose_emmc.sh}"

# --- unit state ---------------------------------------------------------------------------------
# A unit is a qcow2 overlay over the eMMC base plus the microcontroller's memory, side by side in $RUN:
#   emmc[-navi]-overlay[-unece].qcow2    the unit's writes
#   <overlay>.qcow2.base                 identity of the base the overlay was created on
#   <overlay>.mcu.json                   the microcontroller's memory (mcu/mcu_emu.py --state)
# The last two belong to the overlay but are tied to it by name only: build_emmc.sh moves just the
# overlays to stale/ when it rebuilds the image, so unit_state sends them after it.
# start.sh needs this before the emulator starts and run_vm.sh can be started alone, so both call
# unit_state; a second call finds nothing left to do.

# Is the navigation partition composed in (compose_emmc.sh)?
unit_navi() { [ "${NAVI:-1}" != 0 ] && [ -f "$BUILD/navi-stock.cow" ]; }

# BASE, OVL, MCU_STATE for this variant.  The UNECE variant encrypts its data partitions, a unit with
# navigation has another partition 14: four combinations, four overlays.
unit_paths() {
  local u=""; [ "$UNECE" = 1 ] && u="-unece"
  BASE="$BUILD/emmc.img"; OVL="$RUN/emmc-overlay$u.qcow2"
  if unit_navi; then BASE=/dev/mapper/i5-emmc; OVL="$RUN/emmc-navi-overlay$u.qcow2"; fi
  MCU_STATE="${OVL%.qcow2}.mcu.json"
}

# One line that changes when the base an overlay sits on is replaced: size and modification time of
# the image and, with navigation, of the snapshot plus the name of the image it is a snapshot of.
# Neither file is written while a unit runs (the composed device is read-only, the unit writes into
# its overlay), so the line is the same before and after a run.
base_identity() {
  local id
  id="emmc.img:$(stat -Lc %s:%Y "$BUILD/emmc.img" 2>/dev/null)" || return 1
  if unit_navi; then
    id+=" navi-stock.cow:$(stat -Lc %s:%Y "$BUILD/navi-stock.cow" 2>/dev/null)" || return 1
    id+=" navi.base:$(cat "$BUILD/navi.base" 2>/dev/null)"
  fi
  echo "$id"
}

# Write the record of the base.  Every later start reads it without privileges, so it is readable
# whatever umask the caller has (sudo keeps the stricter of its own and the caller's).
record_base() { ( umask 022; echo "$1" | $AS_ROOT tee "$OVL.base" >/dev/null ) || die "could not write $OVL.base"; }

# Settle what this start runs on.  A new overlay (first start, or FRESH=1) records the base it is
# created on and starts without microcontroller memory.  An existing one must still sit on the base
# it recorded (STALE_STATE=1 starts it anyway); one from before identities were recorded adopts the
# current base and, lacking a memory file of its own, gets a copy of the run directory's former
# shared one (mcu_state.json).  With DRYRUN=1 the decision is only printed.
unit_state() {
  local id rec="" name mem legacy="$RUN/mcu_state.json" note="" dry=0 moved=0
  [ "${DRYRUN:-0}" = 1 ] && dry=1
  unit_paths; name="$(basename "$OVL")"; mem="$(basename "$MCU_STATE")"
  id="$(base_identity)" || die "build/emmc.img missing - run 'make' first"
  if [ "${FRESH:-0}" = 1 ] || [ ! -f "$OVL" ]; then
    # No overlay here, one of this name in stale/ and a record older than that one's last write: the
    # record and the memory are those of the overlay a rebuild moved away, and follow it.  (A newer
    # record is what an interrupted start of its successor left; that one is just written again.)
    if [ ! -f "$OVL" ] && [ -f "$OVL.base" ] && [ "$RUN/stale/$name" -nt "$OVL.base" ]; then
      moved=1; note=" (record and memory of the $name in stale/ go there too)"
    fi
    if [ $dry = 1 ]; then
      [ -f "$OVL" ] && note=" (the existing $name is discarded)"
      echo "state: would create a new unit: $name on [$id], no microcontroller memory$note"; return 0
    fi
    if unit_navi; then "$COMPOSE_EMMC" up >/dev/null || die "eMMC composition failed"; fi
    if [ $moved = 1 ]; then
      $AS_ROOT mv -f "$OVL.base" "$RUN/stale/" || die "could not move $OVL.base to stale/"
      [ ! -e "$MCU_STATE" ] || $AS_ROOT mv -f "$MCU_STATE" "$RUN/stale/" || die "could not move $MCU_STATE to stale/"
    fi
    $AS_ROOT rm -f "$OVL" "$OVL.base" "$MCU_STATE"
    # The record before the overlay: a start that fails or is interrupted in between leaves a record
    # without an overlay and comes here again, not an overlay without a record, which would be
    # adopted as one from before identities were recorded and given the legacy memory.
    record_base "$id"
    $AS_ROOT qemu-img create -f qcow2 -F raw -b "$BASE" "$OVL" >/dev/null ||
      { $AS_ROOT rm -f "$OVL"; die "could not create $OVL"; }
    echo "state: new unit: $name on [$id], no microcontroller memory$note"
    return 0
  fi
  if [ -e "$OVL.base" ]; then
    rec="$(cat "$OVL.base" 2>/dev/null)" ||
      die "$OVL.base (the base $name was created on) cannot be read - check its owner and mode"
  fi
  if [ -n "$rec" ]; then
    if [ "$rec" != "$id" ]; then
      if [ "${STALE_STATE:-0}" != 1 ]; then
        echo "!! $name was created on another base than the one in build/ now:" >&2
        echo "!!   created on [$rec]" >&2
        echo "!!   now        [$id]" >&2
        echo "!! FRESH=1 starts a new unit (this state is discarded), STALE_STATE=1 starts this one anyway." >&2
        die "To accept the base as it is now for good, remove $OVL.base: the next start records it anew."
      fi
      echo "!! $name was created on [$rec], the base is now [$id] - starting anyway (STALE_STATE=1)" >&2
    fi
    [ $dry = 1 ] && echo "state: would use $name, microcontroller memory $mem$([ -e "$MCU_STATE" ] || echo " (none yet)")"
  else
    # no record, or an empty one (what a write that failed on a full disk leaves)
    [ ! -e "$MCU_STATE" ] && [ -f "$legacy" ] && note=", microcontroller memory copied from ${legacy##*/} to $mem"
    if [ $dry = 1 ]; then echo "state: would adopt $name: no base recorded, taking the current one [$id]$note"; return 0; fi
    # the copy first: the recorded identity is what marks this step as done
    [ -z "$note" ] || $AS_ROOT cp -p "$legacy" "$MCU_STATE" || die "could not write $MCU_STATE"
    record_base "$id"
    echo "state: adopted $name: no base recorded, took the current one [$id]$note"
  fi
  [ $dry = 1 ] && return 0
  if unit_navi; then "$COMPOSE_EMMC" up >/dev/null || die "eMMC composition failed"; fi
}

# --- processes ----------------------------------------------------------------------------------
# PIDs of the running processes whose argument vector the function $1 accepts.  Arguments are
# compared one by one as /proc has them, not as a pattern over the joined command line: a path is
# then matched exactly, whatever characters it contains and whatever other path it is a prefix of.
pids_where() {
  local d argv
  for d in /proc/[0-9]*; do
    argv=(); mapfile -d '' -t argv 2>/dev/null < "$d/cmdline" || continue
    [ ${#argv[@]} -gt 0 ] && "$@" "${argv[@]}" && echo "${d#/proc/}"
  done
  return 0
}
# The emulator, the GPS feed or the CAN bridge of this run directory (of tools/canbridge.py only
# the bridge itself, "serve": its other commands are clients).  start.sh starts them with "--run $RUN"; one
# started by hand without --run uses the run directory of its own checkout (for a relative script
# path, whose directory other users cannot read from /proc, that is taken to be this checkout).
# Only a script that an interpreter runs counts: an editor or a pager with the file open is no helper.
_is_helper() {
  local a prev="" script="" dir="" py=0 serve=0
  for a; do
    case "${a##*/}" in
      python*) py=1 ;;
      mcu_emu.py|gps_feed.py|canbridge.py) [ $py = 1 ] && [ -z "$script" ] && script="$a" ;;
      serve) [ "$prev" = "$script" ] && serve=1 ;;
    esac
    [ "$prev" = --run ] && dir="$a"
    case "$a" in --run=*) dir="${a#--run=}" ;; esac
    prev="$a"
  done
  [ -n "$script" ] || return 1
  [ "${script##*/}" != canbridge.py ] || [ $serve = 1 ] || return 1
  [ -n "$dir" ] || case "$script" in /*/*/*) dir="${script%/*/*}/run" ;; *) dir="$ROOT/run" ;; esac
  [ "$(real "$dir")" = "$RUN" ]         # RUN has no symbolic links left (above), so resolve theirs too
}
# A unit started by run_vm.sh from this build directory, whatever its run directory.  The kit disk's
# path is compared resolved on both sides: the same directory may have been spelled another way.
_is_unit() {
  local a f qemu=0 kit=0
  [ -n "${_unit_kit:-}" ] || _unit_kit="$(real "$BUILD/vmkit.img")"
  for a; do
    [ "${a##*/}" = qemu-system-x86_64 ] && qemu=1
    case "$a" in *file=*vmkit.img) f="$(real "${a##*file=}")"; [ -n "$f" ] && [ "$f" = "$_unit_kit" ] && kit=1 ;; esac
  done
  [ $qemu = 1 ] && [ $kit = 1 ]
}
# Stop the helpers of this run directory only; another unit's emulator and GPS feed keep running.
stop_helpers() {
  local p; p="$(pids_where _is_helper)"
  [ -z "$p" ] || $AS_ROOT kill $p 2>/dev/null
  return 0
}
