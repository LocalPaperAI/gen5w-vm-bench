#!/bin/bash
# Named unit states: keep the state a unit is in under a name, and make it the present one again later.
#
#   tools/unitstate.sh list                      the saved states of this run directory: name, variant
#                                                (overlay name), when saved, size on disk, note
#   tools/unitstate.sh save <name> [note...]     keep the present state of the variant that a start
#                                                would use now, under <name>
#   tools/unitstate.sh restore <name>            make that saved state the present one again
#   tools/unitstate.sh delete <name>             remove a saved state
#
#   The variant is chosen exactly as for a start: UNECE=0, NAVI=0 in the environment (scripts/run_vm.sh),
#   RUN=<dir> for another run directory.  <name>: letters, digits, dot, dash and underscore, not
#   starting with a dot or a dash.
#
# A unit's state is whatever the unit was left in (README, "Unit state"): per variant the eMMC
# overlay, the record of the base image it was created on and the microcontroller's memory.  A saved
# state is a copy of these three in <run>/states/<name>/, under the names they have in the run
# directory, next to state.txt, which says what was saved:
#     overlay: <overlay name>       the variant
#     saved: <date> <time>          local time
#     UNECE: 0|1                    as config/unit.conf had it, i.e. from the environment or its default
#     NAVI: 0|1                     1: the navigation partition was composed in; 0: NAVI=0 or no image
#     CAN_TYPE: 0..3                not part of the state files: the emulator gets it at every start
#     note: <the words after the name>
# Checkpoints (tools/checkpoint.sh) live inside the overlay and so are part of the copy.  Like
# everything under run/ a saved state holds the firmware's data: it is not part of the repository.
#
# Not saved, because it is not the unit's state or not this variant's alone: the boot health baseline
# (<run>/boothealth.json, kept per overlay name: it stays what it is across a restore), the exchange
# disk, logs and traces, and <run>/mcu_state.json, the memory file from before each overlay had its own.
#
# save     refuses when this variant has no overlay (nothing to save) and when <name> exists (delete
#          it first).  An overlay that has no microcontroller memory yet is saved without one.  The
#          copy (cp --sparse=always --reflink=auto, keeping owner, mode and times) is made under a
#          name that list does not show and renamed when it is complete; a failed or interrupted
#          save leaves nothing.  It needs the room of the overlay as it is on disk.
# restore  refuses when <name> is a state of another variant than the one selected now, and says
#          which switches select that one.  The present state is not discarded: its files are moved
#          to <run>/stale/<overlay name without .qcow2>-<UTC time>/, under their own names (moving
#          them back by hand makes them the present state again).  Then a copy of the saved files
#          takes their place; the saved state stays and can be restored again.  The copy is made
#          before anything is moved: a restore that fails there has changed nothing, and it needs
#          the room of one more overlay.  When one of the renames after it fails, the present
#          state is moved back.  A state that was saved without microcontroller memory comes back
#          without: a factory-fresh microcontroller (one that has no record either is, for a
#          start, state from before the record and gets a copy of <run>/mcu_state.json if there
#          is one; restore says so).
#          The record of the base comes back with the overlay.  Whether that base still is the one
#          in build/ is the check of the next start, not of this tool; when it is not, restore says
#          so in "!!" lines and repeats what the start will say.  It also says when the state was
#          saved under another CAN_TYPE than the present one, and when an emulator of this run
#          directory is still running (it would write its own memory over the restored one).
# delete   takes the saved state out of the list first and removes it then.
# list     shows complete saved states only.  What a save, restore or delete left behind because
#          it was killed outright (.saving.*, .deleting.* in states/, .restoring.* in the run
#          directory) is named in a "!!" line, to be removed by hand.
# save and restore refuse while a unit of this run directory is running (a QEMU with <run>/qmp.sock
# on its command line, what start.sh looks for): stop it first.  They look before the copy and again
# after it; a unit that was started and ended while the copy was made is not noticed.  list and
# delete do not care.
#
# The state files belong to root (QEMU and the emulator run under sudo), so everything that touches
# them here is run with sudo, as in scripts/common.sh; list needs no privileges.
# Exit status: 0; 1 with a "!!" line on stderr for a refusal or a failure, 1 with the usage for a
# command line that is not one of the four above.
set -u
source "$(dirname "$0")/../scripts/common.sh"
umask 022      # the record of the base is read by every start, state.txt by list: both without privileges
S="$RUN/states"; INFO=state.txt
usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1; }

# What a save or a restore has copied so far has a name of its own (TMP) and goes when the copy
# fails or is interrupted (WHAT: what an interruption has left).  Each command lets go of the
# signals for its last step, the renames.
TMP=""; WHAT=""
cleanup() { [ -z "$TMP" ] || $AS_ROOT rm -rf -- "$TMP"; }
trap cleanup EXIT
trap 'echo "!! interrupted${WHAT:+: $WHAT}" >&2; exit 1' HUP INT TERM

name_ok() { local LC_ALL=C; case "$1" in ""|.*|-*|*[!A-Za-z0-9._-]*) return 1 ;; esac; }
check_name() {
  name_ok "$1" ||
    die "'$1' is no name for a state: letters, digits, dot, dash and underscore, not starting with a dot or a dash"
}
copy() { $AS_ROOT cp -p --sparse=always --reflink=auto -- "$1" "$2"; }

# The unit of this run directory, as start.sh looks for it: a QEMU that has the directory's QMP
# socket on its command line.  Compared argument by argument (pids_where), not as a pattern.
_uses_run() {
  local a p rest qemu=0 sock=0
  for a; do
    [ "${a##*/}" = qemu-system-x86_64 ] && qemu=1
    case "$a" in
      */qmp.sock*)                # the socket is one of the argument's options: unix:<path> or path=<path>
        rest="$a,"
        while [ -n "$rest" ]; do
          p="${rest%%,*}"; rest="${rest#*,}"; p="${p#unix:}"; p="${p#path=}"
          case "$p" in */qmp.sock) ;; *) continue ;; esac
          { [ "$p" = "$RUN/qmp.sock" ] || [ "$(real "$p")" = "$RUN/qmp.sock" ]; } && sock=1
        done ;;
    esac
  done
  [ $qemu = 1 ] && [ $sock = 1 ]
}
# $1: what to do once it is stopped.  save and restore ask twice, before the copy and after it: a
# unit that was started in between has written into what was copied, or runs on what would be moved.
not_running() {
  local p; p="$(pids_where _uses_run | tr '\n' ' ')"; p="${p% }"
  [ -z "$p" ] ||
    die "a unit using $RUN is running (pid $p) - stop it first (close its window, or: sudo kill $p), then $1"
}
# The emulator among the helpers of this run directory (common.sh)
_is_emulator() {
  local a; _is_helper "$@" || return 1
  for a; do [ "${a##*/}" = mcu_emu.py ] && return 0; done
  return 1
}

# OVL and MCU_STATE (unit_paths) and the three files of the variant, the overlay first
variant() { unit_paths; OVL_NAME="$(basename "$OVL")"; FILES=("$OVL" "$OVL.base" "$MCU_STATE"); }

# state.txt of the saved state $1 into I_OVL, I_SAVED, I_UNECE, I_NAVI, I_CAN, I_NOTE.  The file is
# read as text, never run: a note may hold any characters.
read_info() {
  local line k
  I_OVL=""; I_SAVED=""; I_UNECE=""; I_NAVI=""; I_CAN=""; I_NOTE=""
  [ -f "$S/$1/$INFO" ] && [ -r "$S/$1/$INFO" ] || return 1
  while IFS= read -r line || [ -n "$line" ]; do
    k="${line%%: *}"; [ "$k" != "$line" ] || continue
    line="${line#*: }"
    case "$k" in
      overlay) I_OVL="$line" ;; saved) I_SAVED="$line" ;; UNECE) I_UNECE="$line" ;; NAVI) I_NAVI="$line" ;;
      CAN_TYPE) I_CAN="$line" ;; note) I_NOTE="$line" ;;
    esac
  done < "$S/$1/$INFO"
}

# The switches that select the overlay named $1 with this build directory, found by asking
# unit_paths; nothing when no combination does (a state with navigation and no navigation image).
switches_for() {
  local u n
  for n in 1 0; do for u in 1 0; do
    if ( UNECE=$u NAVI=$n; unit_paths; [ "$(basename "$OVL")" = "$1" ] ); then echo "UNECE=$u NAVI=$n"; return 0; fi
  done; done
  return 1
}

cmd_list() {
  local d name size i w1=4 w2=7 w4=4 names=() ovls=() whens=() sizes=() notes=()
  for d in "$S"/*/; do
    [ -d "$d" ] || continue                                   # no state at all: the pattern itself
    name="$(basename "$d")"
    name_ok "$name" || { echo "!! $S/$name: no name for a state, not listed" >&2; continue; }
    read_info "$name" || echo "!! $S/$name has no readable $INFO: restore cannot use it" >&2
    size="$(du -sh "$d" 2>/dev/null | cut -f1)"
    names+=("$name"); ovls+=("${I_OVL:-?}"); whens+=("${I_SAVED:-?}"); sizes+=("${size:-?}"); notes+=("$I_NOTE")
    [ ${#name} -le $w1 ] || w1=${#name}
    [ ${#ovls[-1]} -le $w2 ] || w2=${#ovls[-1]}
    [ ${#sizes[-1]} -le $w4 ] || w4=${#sizes[-1]}
  done
  if [ ${#names[@]} -eq 0 ]; then
    echo "no saved states in $S"
  else
    printf "%-${w1}s  %-${w2}s  %-19s  %${w4}s  %s\n" name variant saved size note
    for i in "${!names[@]}"; do
      printf "%-${w1}s  %-${w2}s  %-19s  %${w4}s  %s\n" \
        "${names[i]}" "${ovls[i]}" "${whens[i]}" "${sizes[i]}" "${notes[i]}"
    done
  fi
  # what a command leaves when it is killed outright; never shown as a state
  for d in "$S"/.saving.* "$S"/.deleting.* "$RUN"/.restoring.*; do
    [ ! -e "$d" ] || echo "!! $d: left by a save, restore or delete that was killed (or is still running)" \
      "- remove it: sudo rm -r $d" >&2
  done
  return 0
}

cmd_save() {
  local name="$1" note f rec mem navi=0; shift
  note="$*"; note="${note//[$'\n\r\t']/ }"                      # one line in state.txt
  check_name "$name"; not_running "save again"
  variant
  [ -f "$OVL" ] ||
    die "nothing to save: no $OVL_NAME in $RUN - this variant has no state (UNECE=0, NAVI=0 select the others)"
  [ ! -e "$S/$name" ] && [ ! -L "$S/$name" ] ||
    die "a saved state named $name exists - delete it first (tools/unitstate.sh delete $name) or take another name"
  unit_navi && navi=1
  WHAT="nothing was saved"
  $AS_ROOT mkdir -p "$S" || die "could not create $S"
  $AS_ROOT mkdir "$S/.saving.$name.$$" || die "could not create a directory in $S"
  TMP="$S/.saving.$name.$$"
  for f in "${FILES[@]}"; do
    [ ! -e "$f" ] || copy "$f" "$TMP/" || die "could not copy $f - nothing was saved"
  done
  printf '%s\n' "overlay: $OVL_NAME" "saved: $(date '+%F %T')" "UNECE: $UNECE" "NAVI: $navi" \
    "CAN_TYPE: $CAN_TYPE" "note: $note" | $AS_ROOT tee "$TMP/$INFO" >/dev/null ||
    die "could not write $INFO - nothing was saved"
  not_running "save again: it was started while the copy was made, nothing was saved"
  # complete: now it gets the name that list shows
  trap '' HUP INT TERM
  $AS_ROOT mv -T "$TMP" "$S/$name" || die "could not rename the copy to $S/$name - nothing was saved"
  TMP=""
  rec="no record"; [ ! -s "$OVL.base" ] || rec="its record"
  mem="no microcontroller memory (it has none yet)"; [ ! -e "$MCU_STATE" ] || mem="its microcontroller memory"
  echo "saved $name: $OVL_NAME with $rec and $mem ($(du -sh "$S/$name" 2>/dev/null | cut -f1) in $S/$name)"
  [ -s "$OVL.base" ] || echo "!! $OVL_NAME has no record of the base it was created on, so neither has $name:" \
    "a start after a restore takes the image in build/ as it is then, whichever it is" >&2
}

# After a restore: what the next start will make of the record that came back with the overlay.
# unit_state itself is asked, as a dry run, so the lines are the ones the start prints.
base_check() {
  local rec="" id
  id="$(base_identity)" || {
    echo "!! build/emmc.img is missing: whether $1 fits the image the next start finds was not checked" >&2; return
  }
  if [ -e "$OVL.base" ]; then
    rec="$(cat "$OVL.base" 2>/dev/null)" ||
      { echo "!! $OVL.base cannot be read: the next start will refuse for that" >&2; return; }
  fi
  if [ -z "$rec" ]; then
    echo "!! $1 has no record of the base it was created on:" \
      "the next start takes the image in build/ as it is now" >&2
  elif [ "$rec" != "$id" ]; then
    echo "!! $1 was created on another base than the one in build/ now:" \
      "the next start will refuse, with these lines:" >&2
    ( DRYRUN=1; FRESH=0; STALE_STATE=0; unit_state ) 2>&1 >/dev/null | sed 's/^!! /!!   /' >&2
  fi
}

# Out of a restore that cannot be completed: what was moved to the directory $1 (none: nothing was)
# comes back, the overlay last.  True when the present state is as it was before the restore.
put_back() {
  local i f bad=0
  [ -n "$1" ] || return 0
  for ((i = ${#FILES[@]} - 1; i >= 0; i--)); do
    f="${FILES[i]}"
    [ ! -e "$1/${f##*/}" ] || $AS_ROOT mv -f "$1/${f##*/}" "$f" || bad=1
  done
  [ $bad = 1 ] || $AS_ROOT rmdir "$1" 2>/dev/null
  return $bad
}

cmd_restore() {
  local name="$1" f i sw p rec aside="" had=0 hint=""
  check_name "$name"
  [ -d "$S/$name" ] || die "no saved state named $name in $S (tools/unitstate.sh list)"
  not_running "restore again"
  variant
  read_info "$name" && [ -n "$I_OVL" ] ||
    die "$S/$name has no usable $INFO: it does not say which variant it is a state of"
  if [ "$I_OVL" != "$OVL_NAME" ]; then
    sw="$(switches_for "$I_OVL")" && die "$name is a state of $I_OVL, the variant selected now is $OVL_NAME" \
      "- select it with: $sw tools/unitstate.sh restore $name"
    [ "$I_NAVI" != 1 ] || ( NAVI=1; unit_navi ) ||
      hint=": it has the navigation partition, and there is no navigation image in $BUILD"
    die "$name is a state of $I_OVL, the variant selected now is $OVL_NAME," \
      "and no setting of UNECE and NAVI selects it here$hint"
  fi
  [ -f "$S/$name/$OVL_NAME" ] || die "$S/$name holds no $OVL_NAME: it is not a complete saved state"

  # The copy first, next to where it goes: until it is complete the present state is untouched.
  WHAT="the present state is as it was"
  $AS_ROOT mkdir "$RUN/.restoring.$name.$$" || die "could not create a directory in $RUN"
  TMP="$RUN/.restoring.$name.$$"
  for f in "${FILES[@]}"; do
    [ ! -e "$S/$name/${f##*/}" ] || copy "$S/$name/${f##*/}" "$TMP/" ||
      die "could not copy $S/$name/${f##*/} - the present state is as it was"
  done

  not_running "restore again: it was started while the copy was made, the present state is as it was"

  # From here on renames only, not to be interrupted half way.  The present state leaves overlay
  # first and the saved one arrives overlay last: at no moment is there an overlay with a record
  # or a memory that is not its own, which the next start would take for a unit.  A rename that
  # fails is answered by taking the others back (put_back).
  trap '' HUP INT TERM
  for f in "${FILES[@]}"; do [ ! -e "$f" ] || had=1; done
  if [ $had = 1 ]; then
    aside="$RUN/stale/${OVL_NAME%.qcow2}-$(date -u +%Y%m%dT%H%M%SZ)"
    $AS_ROOT mkdir -p "$RUN/stale" || die "could not create $RUN/stale - the present state is as it was"
    # a second restore within the same second gets a directory of its own all the same
    $AS_ROOT mkdir "$aside" 2>/dev/null || { aside+="-$$"; $AS_ROOT mkdir "$aside"; } ||
      die "could not create $aside - the present state is as it was"
    for f in "${FILES[@]}"; do
      [ ! -e "$f" ] || $AS_ROOT mv -f "$f" "$aside/" || {
        put_back "$aside" && die "could not move $f to $aside - the present state is as it was"
        die "could not move $f to $aside, and what was moved before it could not be moved back: the present" \
          "state is partly in $aside - move those files back to $RUN by hand before the next start"
      }
    done
  fi
  for ((i = ${#FILES[@]} - 1; i >= 0; i--)); do
    f="${FILES[i]}"
    [ ! -e "$TMP/${f##*/}" ] || $AS_ROOT mv -f "$TMP/${f##*/}" "$f" || {
      $AS_ROOT rm -f "${FILES[@]}"                              # no half unit for the next start to find
      put_back "$aside" &&
        die "could not put ${f##*/} in place - the present state is as it was, $name is untouched"
      die "could not put ${f##*/} in place, and the present state could not be moved back: what is missing" \
        "here is in $aside - move those files back to $RUN by hand before the next start; $name is untouched"
    }
  done
  $AS_ROOT rmdir "$TMP" 2>/dev/null && TMP=""

  echo "restored $name: $OVL_NAME as saved $I_SAVED${I_NOTE:+ ($I_NOTE)}"
  if [ ! -e "$MCU_STATE" ]; then
    rec="$(cat "$OVL.base" 2>/dev/null)"
    if [ -z "$rec" ] && [ -f "$RUN/mcu_state.json" ]; then
      # unit_state: an overlay with neither is state from before the record, and gets the shared memory
      echo "!! it was saved without microcontroller memory and without a record: the next start takes that" \
        "for a unit from before each overlay had its own memory and gives it a copy of $RUN/mcu_state.json" >&2
    else
      echo "it was saved without microcontroller memory: the next start has a factory-fresh microcontroller"
    fi
  fi
  if [ -n "$aside" ]; then echo "the state that was present is in $aside"
  else echo "this variant had no present state"; fi
  base_check "$name"
  [ -z "$I_CAN" ] || [ "$I_CAN" = "$CAN_TYPE" ] ||
    echo "!! $name was saved with CAN_TYPE=$I_CAN, a start now uses CAN_TYPE=$CAN_TYPE:" \
      "CAN_TYPE=$I_CAN ./start.sh starts it as it was saved" >&2
  p="$(pids_where _is_emulator | tr '\n' ' ')"; p="${p% }"
  [ -z "$p" ] ||
    echo "!! the microcontroller emulator of this run directory is still running (pid $p): it holds the memory" \
      "it read at its start and writes that over the restored file at the next change - ./start.sh stops it," \
      "otherwise stop it before the next start" >&2
  return 0
}

# Out of the list in one step, then removed: a delete that is killed leaves no state with files
# missing, which restore would take for a state that was saved without them.
cmd_delete() {
  check_name "$1"
  [ -d "$S/$1" ] || die "no saved state named $1 in $S (tools/unitstate.sh list)"
  trap '' HUP INT TERM
  $AS_ROOT mv -T "$S/$1" "$S/.deleting.$1.$$" || die "could not remove $S/$1"
  TMP="$S/.deleting.$1.$$"
  $AS_ROOT rm -rf -- "$TMP" || die "could not remove $TMP (what was $1)"
  TMP=""
  echo "deleted $1"
}

case "${1:-}" in
  list)           [ $# -eq 1 ] || usage; cmd_list ;;
  save)           [ $# -ge 2 ] || usage; shift; cmd_save "$@" ;;
  restore|delete) [ $# -eq 2 ] || usage; "cmd_$1" "$2" ;;
  *)              usage ;;
esac
