#!/bin/bash
# Run a command in the unit through the VM-only observer shell (ttyS4):  guest.sh 'ps -ef | head'
#   guest.sh [--timeout SECONDS] [--wait SECONDS] '<command>'
# --timeout: the command may run that long (default 40).  --wait: the shell runs one command at a
# time; this is how long to wait while it runs another call's command or the unit starts (default 40).
# Prints the command's output and exits with its exit status; 124 = timed out (the command and what
# it started is ended), 125 = the shell could not be reached (unit not running, or no answer within
# --wait).  Each command runs in a shell of its own: a "cd" or a variable does not carry over to
# the next call.  Details: tools/vmsh.py.
# Do not run `LayerManagerControl get scene`: it crashes the firmware's compositor.
D="$(cd "$(dirname "$0")" && pwd)"; RUN="${RUN:-$(dirname "$D")/run}"
S="sudo"; [ -r "$RUN/sh.sock" ] && [ -w "$RUN/sh.sock" ] && S=""
exec $S python3 "$D/vmsh.py" "$RUN/sh.sock" "$@"
