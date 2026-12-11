# Firmware inputs

Nothing from the head unit's firmware is kept in this repository. Put (or symlink) your own copy
here; everything in this directory except this file is ignored by git.

| Path | Required | What it is |
|---|---|---|
| `rootfs.tar.gz` | yes | The unit's root filesystem (the content of eMMC partition 3) as a gzip tarball with numeric owners, paths relative (`./lib/systemd/esinit`, `./app/bin/…`). It is extracted unmodified. |
| `navi.img` **or** `navi/` | no | The navigation partition (`/navi`): an ext4 image, or a directory with the same content. Expected at its top level: `Bin/` (`AppNavi`, `AppNavi.sign`, `CANService`, `*.npkg`, `Config/`, …), `Data/` (map data, e.g. `Data/Nation/EUR/MAP`), `navi/` (`vr/`, `GlobalImage/`, `Text.Info/`). An image is used in place through a copy-on-write snapshot and is never written. |
| `new_gui/` | no (needed for a themed UI) | The GUI resource set that the unit keeps at `/navi/system/system/new_gui`: `eco3.0/`, `new2.0/`, `euradiodb/`, `ringtone/`. |

Without the navigation partition the unit still boots, but without the navigation app and
without theme images.

How you obtain these from your own unit or its update package is outside the scope of this
repository.

## What this was developed against

- Gen5W wide (1920x720) head unit, Hyundai IONIQ 5 ("NE"), EU, software of January 2026
  (`/lib/systemd/esinit` sha256 `9f39947ec144322b…`, navigation app `STD5W.EUR.HMC.260127`).
- Other vehicles of the same platform need at least different `MICOM_PARAMS` in
  `config/unit.conf` and a matching boot-info reply in `mcu/rules.json`.
