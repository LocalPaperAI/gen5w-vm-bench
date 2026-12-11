#!/bin/bash
# Start the head unit: microcontroller emulator + GPS feed + CAN bridge + VM.  Everything stops with the VM.
#
#   ./start.sh                 the unit as you left it
#   FRESH=1 ./start.sh         factory-fresh unit (new eMMC state and new MCU memory for this variant)
#   HEADLESS=1 ./start.sh      no window        (more switches: scripts/run_vm.sh)
#   MODS="<name>" ./start.sh   with customizations from custom/ (see custom/README.md)
#   CAN_TYPE=2 ./start.sh      another vehicle network generation (config/unit.conf)
#   IGNITION=0 ./start.sh      a car that is switched off (power condition 00)
#   PROFILE=car ./start.sh     the unit of your own car: config/profiles/car.conf (tools/carlog.py)
#   UNECE=0 ./start.sh         the non-UNECE variant: permissive Smack, plain data partitions
#   MAP_SHARE=0 ./start.sh     without the compositor's buffer sharing: the navigation's map is black
#   NORESET=1 ./start.sh       do not reset the unit when its firmware asks for it (to inspect a
#                              unit that keeps restarting)
#
# While it runs:  tools/hwkey.sh home     tools/shot.py out.png     tools/touch.py tap X Y
#                 tools/guest.sh '<command>'  (observer shell)      tools/mcuctl.sh stats
{ # Read to the closing brace before anything runs: this file may be replaced (an editor, git) while
  # the unit runs, and a shell that reads on in a changed file runs whatever stands at its old place.
D="$(cd "$(dirname "$0")" && pwd)"; source "$D/scripts/common.sh"
[ "${DRYRUN:-0}" = 1 ] && exec bash "$ROOT/scripts/run_vm.sh"     # only show what would be started
# run_vm.sh's refusals (a missing build file, an unknown NET, a kernel older than its patches) first:
# FRESH=1 is carried out below, and a start that is then refused must not have discarded the unit.
# Asked as a dry run of a new unit, which leaves the question of the state to unit_state below.
DRYRUN=1 FRESH=1 bash "$ROOT/scripts/run_vm.sh" >/dev/null || exit 1
sudo -n true 2>/dev/null || sudo -v || exit 1
if pgrep -f "qemu-system-x86_64 .*$RUN/qmp.sock" >/dev/null; then
  echo "!! a unit using $RUN is already running - close its window (or: sudo pkill -x qemu-system-x86) first" >&2; exit 1
fi
stop_helpers          # of this run directory only (common.sh); a unit in another one keeps its helpers,
                      # an emulator started by hand without --run counts as the default directory's
# Which overlay this start uses and with it which microcontroller memory; FRESH=1 is carried out
# here, before the emulator reads that memory.
unit_state
NORST=""; on "${NORESET:-}" && NORST=--no-reset
IGN=off; on "$IGNITION" && IGN=on
CAR=(); [ -n "$MCU_CAR" ] && CAR=(--car "$MCU_CAR")
sudo python3 "$ROOT/mcu/mcu_emu.py" --run "$RUN" --state "$MCU_STATE" --can-type "$CAN_TYPE" --ignition "$IGN" "${CAR[@]}" $NORST > "$RUN/mcu.out" 2>&1 &
# the emulator's "!!" lines (e.g. a restart loop and why) belong in this terminal
tail --pid=$$ -n0 -F "$RUN/mcu.out" 2>/dev/null | grep --line-buffered '!!' >&2 &     # ends with this script
sudo python3 "$ROOT/tools/gps_feed.py" "$GPS_LAT" "$GPS_LON" --run "$RUN" > "$RUN/gps.out" 2>&1 &
# the host end of the unit's CAN interface (tools/can.sh, tools/canbridge.py); CANBRIDGE_VCAN=<iface>
# also joins a SocketCAN interface of the host
sudo python3 "$ROOT/tools/canbridge.py" serve --run "$RUN" ${CANBRIDGE_VCAN:+--vcan "$CANBRIDGE_VCAN"} > "$RUN/can.out" 2>&1 &
trap stop_helpers EXIT
# FRESH=0: the new unit was created above; discarding it a second time would also take what the
# emulator has written into its memory since
FRESH=0 NOEXEC=1 bash "$ROOT/scripts/run_vm.sh"
exit
}
