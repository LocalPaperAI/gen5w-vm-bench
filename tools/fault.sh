#!/bin/bash
# Put a known fault into a running unit, to see what the firmware does with it and what the tools
# show - each one a cause that docs/NOTES.md explains:
#
#   tools/fault.sh list                 the faults, what to expect, how each ends
#   tools/fault.sh <fault>              apply it          tools/fault.sh undo <fault>    take it back
#
#   micom-silent      every request the emulator answers with a placeholder gets no answer at all
#                     (as before 2026-11-15).  Expect, after "tools/mcuctl.sh reset": the micom daemon
#                     gives each request up after 3 s, applications miss the launcher's registration
#                     deadline, [TIMEOUT] lines and restarts (tools/boothealth.py: micom timeouts,
#                     [TIMEOUT] lines, application restarts).  undo: the placeholders answer again.
#   log-full          fills the unit's log partition.  Expect: the firmware's trace stops growing and
#                     tools that read the log see nothing new (tools/logcap.sh shows 0 free).
#                     undo: removes the filler file.
#   compositor-crash  ends the firmware's compositor once.  Expect: the firmware asks the
#                     microcontroller to reset the unit (01aa, reason "compositor exited" in
#                     run/mcu.out) and the unit boots again.  Three within 90 s and the emulator
#                     reports a restart loop.  Nothing to undo.
#   ignition-off      tells the home application that the ignition is off (event 8340).  Expect: it
#                     drops the EV messages arriving on CAN ("ignored because IGN off" in its log).
#                     and answers a tap on EV with "the vehicle must be switched on".  It stays
#                     off across resets (the emulator reports what was sent last).
#                     undo: ignition on.
#
# For test units: the faults change the unit's behaviour and, for log-full, its state.  The default
# run directory is refused unless FAULT_ANY_UNIT=1; use RUN=run/<test unit> (scripts/smoke_test.sh
# KEEP_UP=1 leaves one running).  A checkpoint taken first (tools/checkpoint.sh save clean) is the
# quick way back.
set -u
D="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(dirname "$D")"
RUN="${RUN:-$ROOT/run}"; export RUN
BB="${VMSH_BUSYBOX:-/usr/src/vmkit/bin/busybox}"            # in the unit (the override is for the tests)
FILL="${FAULT_FILL:-/log_data/vm-fault-fill}"
usage() { sed -n '2,5p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1; }
die() { echo "!! $*" >&2; exit 1; }
list() { sed -n '7,23p' "$0" | sed 's/^# \{0,1\}//'; }
undo=0; [ "${1:-}" = undo ] && { undo=1; shift; }
[ $# -eq 1 ] || usage
[ "$1" = list ] && { [ $undo = 0 ] || usage; list; exit 0; }
case "$1" in micom-silent|log-full|compositor-crash|ignition-off) ;; *) usage ;; esac
if [ "$(cd "$RUN" 2>/dev/null && pwd -P)" = "$(cd "$ROOT/run" 2>/dev/null && pwd -P)" ] && [ "${FAULT_ANY_UNIT:-0}" != 1 ]; then
  die "faults are for test units: RUN=run/<name> (FAULT_ANY_UNIT=1 to use the default unit all the same)"
fi
[ -S "$RUN/sh.sock" ] || [ -e "$RUN/sh.sock" ] || die "no unit is running in $RUN"
mcu() { "$D/mcuctl.sh" "$@"; }
case "$1:$undo" in
  micom-silent:0)
    ops="$(mcu placeholders | awk '$1 ~ /^[0-9a-f]{4}$/ {print $1}')" || die "the emulator does not answer"
    [ -n "$ops" ] || die "the emulator lists no placeholder answers yet - let the unit boot first"
    printf '%s\n' $ops > "$RUN/fault-micom-silent"
    n=0; for op in $ops; do mcu silent "$op" >/dev/null && n=$((n + 1)); done
    echo "$n opcodes are left unanswered now; tools/mcuctl.sh reset boots the unit with that" ;;
  micom-silent:1)
    [ -f "$RUN/fault-micom-silent" ] || die "micom-silent was not applied here (no $RUN/fault-micom-silent)"
    n=0; for op in $(cat "$RUN/fault-micom-silent"); do mcu unset "$op" >/dev/null && n=$((n + 1)); done
    rm -f "$RUN/fault-micom-silent"; echo "$n opcodes are answered again" ;;
  log-full:0)
    "$D/guest.sh" --timeout 300 "\"$BB\" dd if=/dev/zero of=$FILL bs=1M 2>/dev/null; \"$BB\" sync; \"$BB\" df -k \$(\"$BB\" dirname $FILL) | \"$BB\" tail -n 1" | tr -d '\r' | awk '{print "the log partition: " $(NF-3) " KiB used, " $(NF-2) " free"}' ;;
  log-full:1)
    "$D/guest.sh" "[ -f $FILL ] || { echo '!! no filler file in the unit' >&2; exit 1; }; \"$BB\" rm -f $FILL; \"$BB\" sync; \"$BB\" df -k \$(\"$BB\" dirname $FILL) | \"$BB\" tail -n 1" | tr -d '\r' | awk '/^!!/ {print; next} {print "the log partition: " $(NF-3) " KiB used, " $(NF-2) " free"}'
    exit "${PIPESTATUS[0]}" ;;
  compositor-crash:0)
    "$D/guest.sh" 'p=$(pidof weston) || { echo "!! no compositor is running" >&2; exit 1; }; kill -9 $p && echo "compositor ended (pid $p); the firmware now asks for a reset: see '"$RUN"'/mcu.out"' | tr -d '\r'
    exit "${PIPESTATUS[0]}" ;;
  compositor-crash:1) die "nothing to undo: the unit resets itself" ;;
  ignition-off:0) mcu send 8340 00 >/dev/null || exit 1; echo "ignition reported off to the home application (8340 00)" ;;
  ignition-off:1) mcu send 8340 2f >/dev/null || exit 1; echo "ignition reported on (8340 2f)" ;;
esac
