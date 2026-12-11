#!/bin/bash
# Emulate the vehicle side on the unit's CAN interface (can0, a virtual CAN interface in the VM):
#   tools/can.sh send <id-hex> <data-hex> [count [interval-ms]]     tools/can.sh send 25d 0000000000800000
#   tools/can.sh dump [seconds]                                     frames seen in that time (default 5)
#   tools/can.sh ids                                                the ids the firmware listens to on can0
# Frames the unit itself sends do not appear here; they go to the microcontroller (run/mcu.log, 0400).
# send and dump go over the CAN bridge that ./start.sh runs (tools/canbridge.py: several programs at
# once, no time limit, recordings).  With a kit disk that has no relay for it yet they go through the
# observer shell, which runs one command at a time: a "send" from a second terminal then waits for
# a running "dump" to end (40 s at most, then status 125), and frames that a dump is to show are
# sent in its command:
#   tools/guest.sh --timeout 70 'cd /usr/src/vmkit/bin; ./vmcan dump 60 & sleep 1; ./vmcan send 25d 0000000000800000 50 1000; wait'
D="$(cd "$(dirname "$0")" && pwd)"
usage() { sed -n '2,5p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1; }
num() { case "$1" in ''|*[!0-9]*) return 1 ;; esac; }
# the bridge, when it runs and the unit's relay has answered it
bridged() { [ -S "${RUN:-$(dirname "$D")/run}/canbus.sock" ] && python3 "$D/canbridge.py" status >/dev/null 2>&1; }
# The shell channel ends a command after 40 s unless it is told how long the command takes.
case "${1:-}" in
  dump) [ $# -le 2 ] || usage; secs=${2:-5}; num "$secs" || usage; t=$((10#$secs + 10))
        ! bridged || exec python3 "$D/canbridge.py" dump "$((10#$secs))" ;;
  send) [ $# -ge 3 ] && [ $# -le 5 ] || usage; n=${4:-1}; ms=${5:-100}; { num "$n" && num "$ms"; } || usage
        t=$((10#$n * 10#$ms / 1000 + 10))
        ! bridged || exec python3 "$D/canbridge.py" send "$2" "$3" "$((10#$n))" "$((10#$ms))" ;;
  ids)  [ $# -eq 1 ] || usage
        # The kernel's own list of who receives what (/proc/net/can): a socket with a filter has one
        # line per id, a socket without takes every frame.  Sockets are told apart by the token in
        # the "userdata" column, which changes from boot to boot.
        P="${VMCAN_PROC:-/proc/net/can}"; B="${VMSH_BUSYBOX:-/usr/src/vmkit/bin/busybox}"    # the overrides are for the tests
        awk_ids='$1 == "can0" && $3 ~ /^0+$/ { any[$5] = 1 }
$1 == "can0" && $3 !~ /^0+$/ && $2 ~ /^[0-9a-f]+$/ { if (!(($5, $2) in seen)) { seen[$5, $2] = 1; n[$5]++; ids[$5] = ids[$5] " " $2 }; all[$2] = 1 }
END { a = 0; for (k in any) a++; t = 0; for (k in all) t++
      print "0 0 " a " socket" (a == 1 ? " takes" : "s take") " every frame"
      for (k in n) print "1 " n[k] " " n[k] (n[k] == 1 ? " id:" : " ids:") ids[k]
      print "2 0 " t " different ids are listened to with a filter" }'
        exec "$D/guest.sh" --timeout 20 "[ -r $P/rcvlist_fil ] || { echo '!! no $P/rcvlist_fil in the unit' >&2; exit 1; }
$B awk '$awk_ids' $P/rcvlist_all $P/rcvlist_fil | $B sort -k1,1n -k2,2nr | $B cut -d' ' -f3-" ;;
  *)    usage ;;
esac
exec "$D/guest.sh" --timeout "$t" "/usr/src/vmkit/bin/vmcan $*"
