#!/bin/bash
# Refuse to go on while a unit is running on the images of this build directory.  The Makefile runs
# this before it rebuilds the eMMC or the navigation image: a running unit's overlay is a
# copy-on-write layer over exactly these files, and build_emmc.sh moves the overlays away.
# Any run directory counts (a unit is recognised by the kit disk it attaches, see common.sh).
source "$(dirname "$0")/common.sh"
p="$(pids_where _is_unit | tr '\n' ' ')"
[ -z "$p" ] || die "a unit is running on the images in ${BUILD#$ROOT/}/ (pid ${p% }) - close it before rebuilding them"
