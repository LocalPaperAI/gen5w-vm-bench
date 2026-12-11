#!/bin/bash
# Collect the logs of a run in one dated directory:   tools/collect.sh [<path-in-unit>...]
#   <run>/collect-<UTC time>/
#     collect.txt   what was collected, what was missing, what was left out
#     host/         mcu.out, mcu.trace.jsonl, serial.log and the last 20000 lines of mcu.log
#     unit/         systemctl-failed.txt, dmesg.txt, mountinfo.txt and, under their paths in the unit,
#                   /log_data/dltlog, /log_data/audit/audit.log, /log_data/backtrace/AppManager_info.txt
#                   and /log_data/micommanager_userspace/watchdog_log (or the paths named instead)
# The unit's files come through the exchange disk (tools/pull.sh), one source per transfer.  Of a
# directory that does not fit the disk the newest files that fit are taken and the others listed.
# A source that is a symbolic link is followed and noted; links inside a directory stay links.
# A source that does not exist and a unit that is not running are noted, they are not errors.
# The result holds the firmware's logs: it stays under run/, which is not part of the repository.
set -uo pipefail
D="$(cd "$(dirname "$0")" && pwd)"; RUN="${RUN:-$(dirname "$D")/run}"
case "${1:-}" in -*) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1 ;; esac
SRC=(/log_data/dltlog /log_data/audit/audit.log /log_data/backtrace/AppManager_info.txt
     /log_data/micommanager_userspace/watchdog_log)
[ $# -eq 0 ] || SRC=("$@")
for p in "${SRC[@]}"; do case "$p" in /*) ;; *) echo "!! not an absolute path in the unit: $p" >&2; exit 1 ;; esac; done
BB="${VMSH_BUSYBOX:-/usr/src/vmkit/bin/busybox}"    # in the unit (the override is for the tests)
q() { printf "'%s'" "${1//\'/\'\\\'\'}"; }      # one word for the unit's shell
out="$RUN/collect-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir "$out" "$out/host" "$out/unit" || { echo "!! cannot create $out" >&2; exit 1; }
note() { printf '%s\n' "$*" | tee -a "$out/collect.txt"; }
note "collected $(date -u '+%F %T') UTC from $RUN"

# --- host side ------------------------------------------------------------------------------------
# the emulator and QEMU run as root: their files are read with sudo only where that is needed
as_reader() { local f="${!#}"; if [ -r "$f" ]; then "$@"; else sudo "$@"; fi; }
for f in mcu.out mcu.trace.jsonl serial.log mcu.log; do
  if [ ! -f "$RUN/$f" ]; then note "missing on the host: $f"; continue; fi
  if [ "$f" = mcu.log ]; then as_reader tail -n 20000 "$RUN/$f"; else as_reader cat "$RUN/$f"; fi > "$out/host/$f" ||
    note "could not be read on the host: $f"
done

# --- unit side ------------------------------------------------------------------------------------
# One call runs the commands (their output stays in the unit for the moment) and lists the sources:
#   T <dir>                    where the output of the commands is (a new directory in the unit's /tmp)
#   C <file> <status>          a command's output file and exit status
#   M <path>                   the source does not exist
#   S <mtime> <bytes> <path>   the source is a file
#   D <path>                   the source is a directory; an F line (as S) follows for each file in it
#   L <path> is a link to ...  the source is a symbolic link (an S, D or M line for what it points to follows)
inventory="B=$(q "$BB"); set --$(for p in "${SRC[@]}"; do printf ' %s' "$(q "${p%"${p##*[!/]}"}")"; done)"'
d=$("$B" mktemp -d -t vmcollect.XXXXXX) || exit 4
echo "T $d"
"$B" timeout -s KILL 20 systemctl --failed --no-pager >$d/systemctl-failed.txt 2>&1; echo "C systemctl-failed.txt $?"
"$B" timeout -s KILL 20 dmesg >$d/dmesg.txt 2>&1; echo "C dmesg.txt $?"
"$B" cat /proc/self/mountinfo >$d/mountinfo.txt 2>&1; echo "C mountinfo.txt $?"
for p; do
  [ ! -L "$p" ] || echo "L $p is a link to $("$B" readlink -f "$p" || "$B" readlink "$p")"
  if [ -d "$p" ]; then echo "D $p"; "$B" find -H "$p" -type f -exec "$B" stat -c "F %Y %s %n" {} +
  elif [ -e "$p" ]; then "$B" stat -L -c "S %Y %s %n" "$p"
  else echo "M $p"; fi
done
echo END'
unit() {
  local inv rc=0 line cur="" stage="" p f st mt sz name n sum total count err what
  local -A kind=() size=() files=()
  if [ ! -S "$RUN/sh.sock" ]; then note "unit: not running (no $RUN/sh.sock), nothing collected from it"; return; fi
  inv=$("$D/guest.sh" --timeout 120 "$inventory") || rc=$?
  if [ $rc != 0 ] || [ "${inv##*$'\n'}" != END ]; then
    note "unit: the observer shell gave no inventory (status $rc), nothing collected from it"; return
  fi
  while IFS= read -r line; do
    case "$line" in
      "T "*) stage=${line#T } ;;
      "C "*) read -r _ f st <<<"$line"; [ "$st" = 0 ] || note "unit/$f: the command ended with status $st" ;;
      "M "*) kind[${line#M }]=M ;;
      "L "*) note "unit: ${line#L }" ;;
      "D "*) cur=${line#D }; kind[$cur]=D; files[$cur]="" ;;
      "S "*) read -r _ mt sz name <<<"$line"; kind[$name]=S; size[$name]=$sz ;;
      "F "*) [ -z "$cur" ] || files[$cur]+="$line"$'\n' ;;
    esac
  done <<<"$inv"
  # pull.sh prints its result on stdout and its reasons on stderr; the reasons go into the notes
  pull() { err=$("$D/pull.sh" "$@" 2>&1 >/dev/null) || { note "incomplete: $what"; note "$err"; return 1; }; }
  what="the output of systemctl --failed, dmesg and /proc/self/mountinfo"
  pull -C "$stage" systemctl-failed.txt dmesg.txt mountinfo.txt "$out/unit" && note "unit: $what"
  "$D/guest.sh" "rm -rf $(q "$stage")" >/dev/null 2>&1
  # What one transfer holds: the disk less pull.sh's header block and the end of the archive, and
  # less 1 MiB for directory entries and for files that grow between the listing and the copy.
  # In the archive a file takes a header block and its size rounded up to 512 bytes (a long name,
  # two more blocks at least).
  local room=$(( $(stat -c%s "$RUN/dev.img") - 4096 - 1024 - 1048576 ))
  in_tar() { echo $(( 512 + ($1 + 511) / 512 * 512 + (${#2} > 99 ? 512 + (${#2} / 512 + 1) * 512 : 0) )); }
  for p in "${SRC[@]}"; do
    p="${p%"${p##*[!/]}"}"; what=$p
    case "${kind[$p]:-M}" in
      M) note "missing in the unit: $p" ;;
      S) if [ "$(in_tar "${size[$p]}" "$p")" -le "$room" ]; then
           pull "$p" "$out/unit$(dirname "$p")" && note "unit: $p (${size[$p]} bytes)"
         else
           note "left out (does not fit the exchange disk): $p (${size[$p]} bytes)"
         fi ;;
      D) total=0; count=0
         while read -r _ mt sz name; do
           [ -n "$name" ] || continue
           total=$((total + $(in_tar "$sz" "$name"))); count=$((count + 1))
         done <<<"${files[$p]}"
         if [ "$total" -le "$room" ]; then
           pull "$p" "$out/unit$(dirname "$p")" && note "unit: $p ($count files)"
           continue
         fi
         local sel=() left=(); sum=0
         while read -r _ mt sz name; do
           [ -n "$name" ] || continue
           n=$(in_tar "$sz" "$name")
           if [ $((sum + n)) -le "$room" ]; then sum=$((sum + n)); sel+=("${name#"$p"/}"); else left+=("$name ($sz bytes)"); fi
         done < <(sort -k2,2nr <<<"${files[$p]}")
         if [ ${#sel[@]} -gt 0 ]; then
           pull -C "$p" "${sel[@]}" "$out/unit$p" && note "unit: $p (the newest ${#sel[@]} of $count files)"
         fi
         note "left out of $p (the directory does not fit the exchange disk):"
         for f in "${left[@]}"; do note "  $f"; done ;;
    esac
  done
}
unit
echo "-> $out ($(du -sh "$out" | cut -f1))"
