#!/bin/bash
# Build the customizations in custom/ (custom/<name>/mod.py, see custom/README.md; the folder is not
# tracked by git).  Each mod turns firmware files into modified copies under build/mods/<name>/root/…,
# which build_vmkit.sh puts on the vmkit disk.  A mod is only active when named at start:
#   MODS="<name> …" ./start.sh      (the copies are bind-mounted over the originals)
set -euo pipefail
source "$(dirname "$0")/common.sh"; need tar python3
SRC="$BUILD/mods-src"; rm -rf "$SRC" "$BUILD/mods"; mkdir -p "$SRC" "$BUILD/mods"
# the firmware files mods may read: the QML application sources
tar xzf "$(real "$FW/rootfs.tar.gz")" -C "$SRC" --wildcards './app/share/*/qml*' './app/plugins/*/qml*' 2>/dev/null || true
for m in "$ROOT"/custom/*/mod.py; do
  [ -f "$m" ] || continue
  name=$(basename "$(dirname "$m")"); echo "mod $name"
  python3 "$m" "$SRC" "$BUILD/mods/$name"
done
rm -rf "$SRC"
echo "MODS_DONE $(ls "$BUILD/mods" | tr '\n' ' ')"
