# custom/ — your own customizations ("mods")

Everything in this folder except this file is ignored by git: customizations stay local.

A customization is a folder `custom/<name>/` with a script `mod.py`:

```
mod.py <firmware-root> <out-dir>
```

- `<firmware-root>` holds the firmware files a mod may read (currently the QML sources of the
  applications: `app/share/*/qml*`, `app/plugins/*/qml*`), extracted from `firmware/rootfs.tar.gz`.
- The script writes a changed copy of a firmware file to the same relative path below
  `<out-dir>/root/`, and files of its own (images, …) anywhere else below `<out-dir>/`.

`make` (or `scripts/build_mods.sh && scripts/build_vmkit.sh`) runs every `custom/*/mod.py` and puts
the results on the VM kit disk, where the unit sees them as `/usr/src/mods/<name>/`.  Nothing
happens unless a mod is named at start:

```
MODS="<name> <other>" ./start.sh
```

Then every file under `/usr/src/mods/<name>/root/` is bind-mounted over the firmware file of the
same path before the firmware starts (logged as `vmkit: mod <name>: bind <path>`; `dmesg | grep
vmkit` in the observer shell).  The firmware's partitions are never written, so starting without
`MODS` gives the unmodified unit again.  Only existing firmware files can be replaced; a mod's own
files are referenced by their `/usr/src/mods/<name>/…` path.

Smack: files on the kit disk have no label, which the unit treats as the floor label `_` — readable
by every application, like the firmware's own QML and libraries. A mod's code runs inside the
application whose files it replaces and with that application's label, so it can reach what that
application can reach and nothing else. Verified with enforcing Smack (`UNECE=1`).

While working on a mod, `tools/modlive.sh <name> [application]` copies the rebuilt `root/` files
into the running unit, re-binds them and restarts the named application, which is quicker than a
reboot (the launcher restarts an application only about ten times per boot). As at boot, a file
that the firmware does not have is skipped (`skipped <path>`); when a file that is there cannot be
bound, the script stops with status 1 and does not restart the application.

## Helpers

`tools/modkit.py` has helpers for `mod.py`: edits tied to a place in the firmware's file
(`insert_after`, `insert_before`, `replace`, `replace_between`, `append_in_root`) that stop the
build when their anchor is not in the file exactly once - which is what happens to a
hand-written `str.replace` after a firmware update, silently. It writes a record of what was done
next to the result (`tools/modkit.py record <name>`), and `tools/modkit.py new <name>` starts a
mod from a template. `docs/examples/mod-hello/mod.py` is a complete small mod that contains no
text of the firmware's: it puts a label into a QML file you name.

What a mod can hook into (how the home menu is built, how applications talk to the car) is
described in `docs/NOTES.md`, "Applications, menus and the car".
