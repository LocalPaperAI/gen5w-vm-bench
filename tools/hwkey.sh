#!/bin/bash
# Press one of the unit's hardware keys on the emulated microcontroller.
#
#   tools/hwkey.sh <key> [long]      press and release the key; long: a long press (faceplate keys)
#   tools/hwkey.sh raw <hex> [long]  any faceplate scancode
#
# The map screen of the navigation has no HOME/back bar of its own (by the firmware's design: each
# application draws its own top bar, and the map is a full-height screen) - on the car you leave it
# with these keys.
#
# The key names and their codes are in mcu/protocol.json, section "keys"; its "_how" note says
# where the codes come from and which payloads make a press, a release and a long press.  BACK and
# MENU are not on the faceplate: they go out as console-controller keys, event 8371.
# HWKEY_MCUCTL names a program to send the frames with instead of tools/mcuctl.sh (for the tests).
D="$(dirname "$0")"
PROTOCOL="$D/../mcu/protocol.py"
MCUCTL="${HWKEY_MCUCTL:-$D/mcuctl.sh}"
usage() {
  sed -n '2,5p' "$0" | sed 's/^# \{0,1\}//'
  python3 "$PROTOCOL" key | while read -r ev names; do      # a line per event: "<event> <names>"
    case $ev in
      8370) echo "  faceplate keys:           $names" ;;
      8371) echo "  console controller keys:  $names" ;;
      *)    echo "  keys of event $ev:       $names" ;;
    esac
  done
}
case "${1:-}" in
  raw) EV=8370; C=${2:?hex scancode}; shift ;;
  "")  usage; exit 1 ;;
  *)   K="$(python3 "$PROTOCOL" key -- "$1" 2>/dev/null)" || { usage; exit 1; }     # "<event> <code>"
       EV=${K% *}; C=${K#* } ;;
esac
if [ "$EV" = 8371 ]; then
  [ "${2:-}" != long ] || { echo "!! no long press is known for the console controller keys" >&2; exit 1; }
  "$MCUCTL" send 8371 $C 01 00 >/dev/null; sleep 0.2; "$MCUCTL" send 8371 $C 02 00
elif [ "$EV" != 8370 ]; then
  echo "hwkey: $1 is a key of event $EV, and what a press of those is made of is not known here" >&2; exit 1
elif [ "${2:-}" = long ]; then
  "$MCUCTL" send 8370 $C 01 01 >/dev/null; sleep 0.9; "$MCUCTL" send 8370 $C 03 03 >/dev/null; sleep 0.2; "$MCUCTL" send 8370 $C 02 02
else
  "$MCUCTL" send 8370 $C 01 01 >/dev/null; sleep 0.2; "$MCUCTL" send 8370 $C 02 02
fi
