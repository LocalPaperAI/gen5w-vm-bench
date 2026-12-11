#!/bin/bash
# Boot-to-home smoke test: start a unit (headless unless SMOKE_WINDOW=1) in a run directory of its
# own, wait for the firmware's boot-complete message, look at it through the tools, stop it.
# Exit status 0 = pass.
#
#   scripts/smoke_test.sh              the test unit as the last test left it (a new one the first time)
#   FRESH=1 scripts/smoke_test.sh      a factory-fresh test unit (first boot: restore, encryption set-up)
#   SMOKE_RUN=dir                      its run directory (default run/smoke); never the default run/
#   SMOKE_TIMEOUT=seconds              how long boot-complete may take (default 180)
#   SMOKE_SETTLE=seconds               how long the unit must then stay up without asking for a reset
#                                      (default 60, counted from boot-complete)
#   KEEP_UP=1                          leave the unit running after the checks (RUN=<dir> tools/...)
#   SMOKE_WINDOW=1                     start it with its window instead of headless (needs a desktop)
# Every start switch of scripts/run_vm.sh is passed on (UNECE=0, NAVI=0, STALE_KERNEL=1, MODS=...).
#
# Checked: the launcher's boot-complete (0191 SetETCAppBootComplete), the panel mode, the bound GL
# libraries, no network interface (unless NET is set), the observer shell's exit status, the HOME
# key, a screenshot that is neither black nor a plain loading screen, and that the firmware asks
# for no reset from boot-complete until SMOKE_SETTLE seconds after it (a compositor that exits
# half a minute after boot-complete is a restart loop that the earlier checks would not see).
# Reported, not judged: the time to boot-complete, failed units and the number of placeholder
# answers.
{ # Read to the closing brace before anything runs: this file may be replaced (an editor, git) while
  # the unit runs, and a shell that reads on in a changed file runs whatever stands at its old place.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN="${SMOKE_RUN:-$ROOT/run/smoke}"; mkdir -p "$RUN"; RUN="$(cd "$RUN" && pwd -P)"; export RUN
[ "$RUN" != "$(cd "$ROOT" && mkdir -p run && cd run && pwd -P)" ] || { echo "!! the smoke test does not run on the default run directory" >&2; exit 2; }
T="${SMOKE_TIMEOUT:-180}"; SETTLE="${SMOKE_SETTLE:-60}"; fail=0
# before anything that stops a unit at the end: one that is already running here is not this test's
pgrep -f "qemu-system-x86_64 .*$RUN/qmp.sock" >/dev/null && { echo "!! a unit is already running in $RUN - stop it first" >&2; exit 2; }
ok()  { echo "ok    $*"; }
bad() { echo "FAIL  $*"; fail=1; }
guest() { "$ROOT/tools/guest.sh" "$@" 2>/dev/null | tr -d '\r'; }
qmp_quit() { sudo python3 -c 'import socket,sys
s=socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(sys.argv[1]); f=s.makefile("rw"); f.readline()
for c in ("qmp_capabilities","quit"): f.write("{\"execute\":\"%s\"}\n" % c); f.flush(); f.readline()' "$RUN/qmp.sock" 2>/dev/null; }

: > "$RUN/mcu.out"       # start.sh empties it only when it starts the emulator; the last run's lines must not count
HEADLESS=$((1 - ${SMOKE_WINDOW:-0})) "$ROOT/start.sh" > "$RUN/smoke.out" 2>&1 &
start=$!; t0=$SECONDS
stop() { [ "${KEEP_UP:-0}" = 1 ] && [ $fail = 0 ] && { echo "unit left running: RUN=$RUN tools/..."; return; }
         qmp_quit; wait $start 2>/dev/null; }
trap stop EXIT

# 1. boot-complete, or the reason there is none
booted=0
while [ $((SECONDS - t0)) -lt "$T" ]; do
  grep -q 'HU->MCU 0191' "$RUN/mcu.out" 2>/dev/null && { booted=1; break; }
  grep -q 'RESTART LOOP' "$RUN/mcu.out" 2>/dev/null && break
  kill -0 $start 2>/dev/null || break
  sleep 1
done
if [ $booted = 1 ]; then ok "boot-complete after $((SECONDS - t0)) s"; t_boot=$SECONDS
else
  bad "no boot-complete within $((SECONDS - t0)) s"; grep '!!' "$RUN/mcu.out" "$RUN/smoke.out" 2>/dev/null | tail -5
  kill -0 $start 2>/dev/null || { echo "start.sh ended:"; tail -5 "$RUN/smoke.out"; }
  exit 1
fi
# 2. the VM-side pieces, seen from inside
m="$(guest 'cat /sys/class/drm/card0-Virtual-1/modes')"
[ "$m" = "${SCREEN_W:-1920}x${SCREEN_H:-720}" ] && ok "panel mode $m" || bad "panel mode is '$m'"
n="$(guest 'dmesg | grep -c "vmkit: bind "')"
[ "${n:-0}" -gt 0 ] 2>/dev/null && ok "$n bind mounts from the kit disk" || bad "no bind mounts from the kit disk in the kernel log"
ifs="$(guest 'ls /sys/class/net' | tr -s ' \t\n' ' ')"
case " $ifs" in
  *" lo "*) ;;
  *) ifs="" ;;                            # the shell did not answer
esac
if [ -z "$ifs" ]; then bad "interfaces could not be listed"
elif [ -n "${NET:-}" ]; then ok "interfaces with NET=$NET: $ifs"
else case " $ifs" in *" eth"*|*" en"*) bad "network interface without NET: $ifs" ;; *) ok "no network card ($ifs)" ;; esac
fi
"$ROOT/tools/guest.sh" 'exit 3' >/dev/null 2>&1; [ $? = 3 ] && ok "observer shell passes the exit status on" || bad "observer shell exit status"

# 3. a key and the picture.  The launcher reports boot-complete before the first screen is drawn,
#    and a first boot draws later still, so the picture gets some time.
key=0; nb=0; ct=0; s=""
for _ in 1 2 3 4 5 6 7 8; do
  sleep 5
  "$ROOT/tools/hwkey.sh" home >/dev/null 2>&1 && key=1
  sleep 2
  s="$(sudo RUN="$RUN" python3 -W ignore "$ROOT/tools/shot.py" "$RUN/smoke.png" 2>&1 | tail -1)"
  nb="${s##*non-black=}"; nb="${nb%%%*}"
  ct="${s##*content=}"; ct="${ct%%%*}"
  [ "${nb:-0}" -ge 20 ] 2>/dev/null && [ "${ct:-0}" -ge 2 ] 2>/dev/null && break
done
sudo chown "$(id -u):$(id -g)" "$RUN/smoke.png" 2>/dev/null
[ $key = 1 ] && ok "HOME key sent" || bad "HOME key (tools/hwkey.sh)"
if [ "${nb:-0}" -ge 20 ] 2>/dev/null && [ "${ct:-0}" -ge 2 ] 2>/dev/null; then
  ok "screenshot $RUN/smoke.png, $nb% not black, content $ct%, $((SECONDS - t0)) s after start"
else
  bad "screenshot black or without content (a loading screen?) $((SECONDS - t0)) s after start: $s"
fi

# 4. the unit stays up: no reset asked for after boot-complete (requests made on the control socket
#    are not the firmware's).  A factory-fresh first boot may reset before it.
while [ $((SECONDS - t_boot)) -lt "$SETTLE" ]; do sleep 2; done
after="$(awk '/HU->MCU 0191/{b=1} b && /reset requested/ && !/control socket/' "$RUN/mcu.out" | wc -l)"
if [ "$after" = 0 ]; then ok "no reset asked for in the $SETTLE s after boot-complete"
else bad "the firmware asked for $after reset(s) after boot-complete: $(awk '/HU->MCU 0191/{b=1} b && /reset requested/' "$RUN/mcu.out" | head -1 | sed 's/^ *[0-9.]* //')"
fi
grep -q 'RESTART LOOP' "$RUN/mcu.out" && bad "restart loop reported by the emulator"

# 5. numbers for the record
echo "info  failed units: $(guest 'systemctl --failed --no-legend | cut -d" " -f1' | tr '\n' ' ')"
echo "info  placeholder answers: $("$ROOT/tools/mcuctl.sh" placeholders 2>/dev/null | grep -c '^[0-9a-f]\{4\} ') opcodes, $(grep -c 'reply:\(default_ask\|echo\)' "$RUN/mcu.out") replies"
echo "info  reset requests: $(grep 'reset requested' "$RUN/mcu.out" | grep -vc 'control socket')"
[ $fail = 0 ] && echo "PASS" || echo "FAILED"
exit $fail
exit
}
