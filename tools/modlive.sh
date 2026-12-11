#!/bin/bash
# Try a rebuilt mod in the running unit without rebooting:   tools/modlive.sh <mod> [application]
# Copies build/mods/<mod>/root into the unit (/tmp/modlive), re-binds every file over the firmware
# file of the same path and, when an application is named, ends it so the launcher starts it again
# with the new files.  (The launcher restarts an application only about ten times per boot.)
# As at boot, a file that the firmware does not have is skipped; when a file that is there cannot
# be bound, the script stops with status 1 before the application is ended.
# Files outside root/ (assets) come from the vmkit disk and need scripts/build_vmkit.sh + a reboot.
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"; ROOT="$(dirname "$D")"
S="${VMSH_STAGE:-/tmp/modlive}"          # in the unit (the tests name another directory)
mod=$1; app=${2:-}
[ -d "$ROOT/build/mods/$mod/root" ] || { echo "!! build/mods/$mod/root missing (scripts/build_mods.sh)"; exit 1; }
"$D/guest.sh" "rm -rf '$S'" >/dev/null
"$D/push.sh" "$S" "$ROOT/build/mods/$mod/root" >/dev/null
# the unit's messages are shown too; "skipped" is what guest/apply.sh does with such a file at boot
"$D/guest.sh" "S='$S'; "'cd $S/root || exit 1; rc=0; for f in $(find . -type f); do f=${f#.}; while umount $f 2>/dev/null; do :; done; if [ ! -f $f ]; then echo "skipped $f (does not exist in the firmware)"; elif mount --bind $S/root$f $f; then echo bound $f; else rc=1; fi; done; exit $rc' ||
  { echo "!! not every file of $mod could be bound in the unit (status $?)" >&2; exit 1; }
[ -z "$app" ] || "$D/guest.sh" 'kill $(pidof '"$app"'); sleep 15; echo "'"$app"' pid $(pidof '"$app"')"' | tail -1 | tr -d '\r'
