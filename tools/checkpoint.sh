#!/bin/bash
# Checkpoints of a running unit (save it as it is, go back to that later):
#   tools/checkpoint.sh save <tag> | load <tag> | list | delete <tag>
# What a checkpoint holds and what it does not: the head of tools/checkpoint.py.
D="$(cd "$(dirname "$0")" && pwd)"; RUN="${RUN:-$(dirname "$D")/run}"
# sudo only if the QMP socket is not accessible by the invoking user
S="sudo"; [ -r "$RUN/qmp.sock" ] && [ -w "$RUN/qmp.sock" ] && S=""
exec $S env RUN="$RUN" python3 "$D/checkpoint.py" "$@"
