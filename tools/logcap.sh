#!/bin/bash
# The firmware's log (DLT offline trace in /log_data/dltlog) and the room it has:
#   tools/logcap.sh              how full the unit's log partition is, and the limit the firmware's
#                                log daemon keeps its trace under
#   tools/logcap.sh <MB>         set that limit for this unit and remove its oldest trace files down
#                                to it now (10 to 400)
# The firmware limits its trace to 525 MB by itself; the VM's log partition is 512 MiB, so a unit
# that runs for long - or boots often, as under mcu/probe_reply.py - fills it, and with a full
# partition the firmware logs nothing more.  The limit is the firmware's own setting
# (OfflineTraceMaxSize in /rw_data/dlt/dlt.conf, on the unit's data partition): changing it changes
# this unit's state, not the firmware and not other units; FRESH=1 brings the shipped value back.
# The log daemon reads the setting when it starts, so the files beyond the new limit are removed
# here and now, oldest first.  The remedy proper is a larger partition (docs/NOTES.md, "What fills
# /log_data").
D="$(cd "$(dirname "$0")" && pwd)"
BB="${VMSH_BUSYBOX:-/usr/src/vmkit/bin/busybox}"            # in the unit (the overrides are for the tests)
CONF="${LOGCAP_CONF:-/rw_data/dlt/dlt.conf}"; DIR="${LOGCAP_DIR:-/log_data/dltlog}"
show='echo "log partition: $("$B" df -k "$DIR" | "$B" tail -n 1 | "$B" awk "{print \$(NF-3) \" of \" \$(NF-4) \" KiB used, \" \$(NF-2) \" free\"}")"
echo "trace files: $("$B" ls "$DIR" | "$B" grep -c "\.dlt\$"), $("$B" du -sk "$DIR" | "$B" cut -f1) KiB"
echo "limit: $("$B" sed -n "s/^OfflineTraceMaxSize *= *//p" "$CONF") bytes ($CONF)"'
case "${1:-}" in
  "") exec "$D/guest.sh" --timeout 30 "B=$BB; DIR=$DIR; CONF=$CONF; [ -r \$CONF ] || { echo '!! no '\$CONF' in the unit' >&2; exit 1; }
$show" ;;
  *[!0-9]*) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1 ;;
esac
mb=$((10#$1)); [ $mb -ge 10 ] && [ $mb -le 400 ] || { echo "!! the limit is given in MB, 10 to 400" >&2; exit 1; }
exec "$D/guest.sh" --timeout 120 "B=$BB; DIR=$DIR; CONF=$CONF; max=$((mb * 1000000))
\"\$B\" grep -q '^OfflineTraceMaxSize' \$CONF || { echo '!! no OfflineTraceMaxSize in '\$CONF >&2; exit 1; }
\"\$B\" sed -i \"s/^OfflineTraceMaxSize *=.*/OfflineTraceMaxSize = \$max/\" \$CONF || exit 1
n=0; for f in \$(\"\$B\" ls \$DIR | \"\$B\" grep '\\.dlt\$'); do
  [ \$(( \$(\"\$B\" du -sk \$DIR | \"\$B\" cut -f1) * 1024 )) -gt \$max ] || break
  \"\$B\" rm -f \$DIR/\$f && n=\$((n + 1))
done; \"\$B\" sync; echo \"removed \$n trace files\"
$show"
