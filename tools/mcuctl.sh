#!/bin/bash
# One command to the running microcontroller emulator (the commands are described in mcu/mcu_emu.py):
#   mcuctl.sh stats | placeholders | state | send <op> [hex…] | reply <op> [hex…] | silent <op> |
#             noreply <op> | unset <op> | reset | note <words…> | quiet | verbose
# Prints the answer.  Exit status 1 when the emulator cannot be reached, gives no answer or does
# not accept the command ("error: …", "unknown command", "not connected"); the reason is on stderr.
RUN="${RUN:-$(cd "$(dirname "$0")/.." && pwd)/run}"
[ $# -gt 0 ] || { sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 1; }
# sudo only if the socket is not accessible by the invoking user
S="sudo"; [ -r "$RUN/mcu-ctl.sock" ] && [ -w "$RUN/mcu-ctl.sock" ] && S=""
exec $S python3 -c '
import socket, sys
s = socket.socket(socket.AF_UNIX); s.settimeout(10); r = b""
try:
    s.connect(sys.argv[1]); s.sendall(" ".join(sys.argv[2:]).encode()); s.shutdown(socket.SHUT_WR)
except OSError as e:
    sys.exit(f"mcuctl: no emulator on {sys.argv[1]} ({e})")
try:
    while d := s.recv(1 << 16):                 # the emulator closes the connection after its answer
        r += d
except OSError:
    pass
r = r.decode(errors="replace")
if not r.strip():
    sys.exit("mcuctl: no answer from the emulator")
if r.startswith("error:") or r.strip() in ("not connected", "unknown command"):
    sys.exit(r.strip())
print(r, end="")' "$RUN/mcu-ctl.sock" "$@"
