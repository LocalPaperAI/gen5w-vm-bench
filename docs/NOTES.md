# Notes: how the stock-init VM was arrived at

Working notes from the bring-up, kept because they record *why* each VM-side piece exists, the
microcontroller protocol details, and the dead ends. Paths have been updated to this repository's
layout; where the notes mention an "earlier VM" or `m_gl_*` scripts they refer to previous
hand-written boot scripts that this approach replaced and that are not part of this repository.
Static-analysis output paths (`~/ghidra_re/...`) are local analysis results and are not included either.

---

# Stock-init VM — the firmware boots through its own init, with the real micom daemon

Status 2026-11-15: **working and interactive** — the genuine home menu, settings and the navigation
split screen render and respond to touch (`img/stock-init-home.png`, `img/stock-init-settings.png`,
`img/stock-init-navi-split.png` next to this file). The head-unit firmware boots in QEMU through its own
`/lib/systemd/esinit` → stock systemd 225 → stock units. Nothing hand-written replaces the
firmware's start-up any more (`m_gl_native.sh` / `m_gl_home_eco.sh` are not involved).

## What runs, unmodified

- Root partition = `firmware/rootfs.tar.gz` extracted byte-for-byte into `mmcblk0p3`
  (esinit sha256 `9f39947e…` verified in the image). It is mounted **read-only**, as on the unit.
- Kernel command line = the firmware's own (verbatim from `iasImage`) + `micom.*` + VM plumbing.
- `esinit` reads the `micom` kernel parameters, picks `weston_1920.ini`, starts stock Weston
  (`/usr/bin/weston --tty=1`), runs the stock eMMC check (`fsck_rw_partitions_v2.sh`), and on a
  blank `/rw_data` performs the **factory restore** from `/etc/mango-rwdata.tar.gz` itself.
- systemd loads the firmware's Smack policy, mounts every `fstab_emmc` partition, starts dlt, dbus,
  `dbus-com.lge.car.micom.service` (**real `/app/bin/micommanager_userspace`** on `/dev/ttyS1`),
  `ApplicationLauncher.service` → `AppLauncher 3` → **unpatched ApplicationManager** →
  UserProfileManager, AppCamera, AppStandbyClock … (observed running).
- Stock Weston loads `ivi-shell.so`, the vendor `ivi-window-manager.so`, `ivi-controller.so` and
  launches the stock `early-background` client: the Hyundai boot logo renders


## The complete list of VM deviations

| # | Deviation | Where | Why |
|---|---|---|---|
| 1 | Kernel: mainline 6.1.123 + `micom` and `lge_board` parameter modules | `kernel/{micom_params.c,lge_board_params.c}, scripts/build_kernel.sh` | vendor kernel is Apollo-Lake-only; the two modules provide the `/sys/module/*/parameters` files the firmware reads |
| 2 | Kernel: Smack `bringup-switch` file | `kernel/patch_smack_bringup_switch.py` | vendor kernel feature; `/etc/smack_setup.sh` writes 1 to it on non-UNECE vehicles ("Switch to permissive mode"). Without it mainline Smack would enforce where the real unit does not |
| 3 | initramfs (busybox `/init`) | `guest/init-initramfs.sh` | mounts the root named by `root=`, applies #4/#5, starts the observer shell, `switch_root` to the `init=` from the command line |
| 4 | 12 graphics libraries bind-mounted over the Intel-only ones (Mesa 20.3.5 llvmpipe/kms_swrast + 2x MSAA patch, libdrm, libwayland-*, libstdc++, libffi) | vmkit disk → `/usr/src/mesa`, `scripts/build_mesa.sh`, `guest/apply.sh` | firmware GL is i965-only; VM has virtio-gpu |
| 5 | firmware's own `drm-backend.so` bind-mounted over `ias-backend.so` | `guest/apply.sh` | `weston.ini` selects the Intel IAS backend |
| 6 | `/usr/src` (empty in the firmware) carries the vmkit disk | `/dev/vda` | holds #4 and busybox; root stays byte-identical |
| 6b | eMMC presented as a virtio-blk disk that the VM kernel registers as `mmcblk0` (`virtio_blk.mmc_index=0`) | `kernel/patch_virtio_mmcblk_name.py`, `scripts/run_vm.sh` (`STORAGE=emmc` for QEMU's real sdhci/eMMC model) | the QEMU eMMC model reads ~1.5 MB/s vs ~160 MB/s; see *Storage speed* |
| 6c | `/navi` = `navi.img` + copy-on-write snapshot, spliced into partition 14 on the host | `scripts/compose_emmc.sh`, `scripts/build_navi.sh` | see *Navigation partition* |
| 6d | QEMU tablet presented as a touchscreen (`virtio_input.touchscreen=1`) | `kernel/patch_virtio_touchscreen.py` | the unit has a touch panel, not a mouse |
| 7 | Observer shell on `ttyS4`, kernel log on `ttyS5` (PCI serial ports the firmware does not use) | `scripts/run_vm.sh` | diagnostics only |
| 8 | Microcontroller emulated on the host end of `ttyS1` | `mcu/mcu_emu.py` | there is no MCU |
| 9 | Kernel: two software sound cards built in (`SND_DUMMY`, `SND_ALOOP`) (row added 2026-11-16; the kernel configuration has had them since the first commit) | `scripts/build_kernel.sh` | not recorded: nothing in the tree says why they were enabled |
| 10 | No network card unless `NET=user` (row added 2026-11-16) | `scripts/run_vm.sh` | without a network option QEMU adds a card of its own; see *Groundwork* at the end |

(2026-11-16: this table was written on 2026-11-15. Later sections added VM-side pieces that it
does not list: the fixed display mode (`kernel/patch_virtio_gpu_panel.py`, *Display mode in a QEMU
window*), `can0` as a virtual CAN interface (*Applications, menus and the car*), the Smack labels
put on the images at build time and the observer shell's label `Privileged` (*UNECE variant*).
The exchange disk `run/dev.img` and the GPS feed on `ttyS3` have no row either. The table in the
README, "What is the firmware's, and what is the VM's", is the list that is kept current.)

Every bind mount is logged (`vmkit: bind …` in `serial.log`) and visible in `/proc/self/mountinfo`.
No firmware binary is patched, no `LD_PRELOAD`, no environment override, no stubbed app.

Serial map: ttyS0 Bluetooth HCI (`vbtd -d /dev/ttyS0`) → `bt.sock`; ttyS1 micom → `micom.sock`;
ttyS2 stock agetty → `console.sock`; ttyS3 GPS (`/dev/ttyGPS`, pcb_version≠1) → `gps.sock`.

Storage: one 64 GiB sparse eMMC image (`build/emmc.img`)
with the firmware's partition numbers (p3 root, p6 vr, p8 log_data, p9 update, p10 voicememo,
p11 rw_data, p12 Data, p13 backup, p14 navi, p15 navi2, p17 space). Each run uses a qcow2 overlay;
State persists unless `FRESH=1`. With the default virtio storage systemd starts at ~9 s and the launcher at ~11 s
(with QEMU's eMMC model: ~90 s first boot, ~58 s afterwards).

micom parameters used: `spi_validation=1 oem_type=0 (HMC) car_type=38 (NE) eco_type=3 (EV)
country=5 (EU) lcd_type=3 navi_support=1`; all others 0 (hw_version, pcb_version, boot_reason,
product_id, opt* are **not known for this unit**).

## Build / run

See the top-level README: `make`, then `./start.sh` (`FRESH=1` for a factory-fresh unit,
`HEADLESS=1` for no window). The individual steps are `scripts/build_kernel.sh`,
`scripts/build_mesa.sh`, `scripts/build_vmkit.sh`, `scripts/build_navi.sh`, `scripts/build_emmc.sh`.

## micom UART protocol (verified against the running daemon)

Frame, both directions: `AA op_hi op_lo len data[len] xor` (xor of all preceding bytes; daemon
`FUN_0010de00` builds, `FUN_0010d4c0` validates, both confirmed on the wire).

- Head unit → MCU: `0x01xx` Set…, `0x02xx` Ask…, `0x0400/0x07xx/0x08xx` CAN bridge, `0x06xx` eng.
  Names: `mcu/opcodes.json` (from the SCOURGE doc, `the hkg_SCOURGE repository `).
- **Reply = request opcode | 0x8000** (`0x029a` → `0x829a`). Verified: the daemon's DLT trace shows
  `READ Data … aa 82 9a 0c …` → `removeRequestFromReplyQueue` → `[makeResponse] sended(reply)!`.
  (The SCOURGE note that 0x8000 "never reaches the wire" is true only for transmit.)
  The D-Bus reply carries the frame with the first 4 bytes removed (`QByteArray::remove(0,4)` at
  0x110c4). A zero-length reply payload is NOT forwarded ("There is no connection").
  Unanswered requests time out after ~3 s (`[makeErrorReply] connectioTimeOut CMD(0x82xx)`).
- **Events = `0x83xx`…`0x88xx`**, republished as D-Bus signals. The full map (118 signals) was
  recovered by sending every opcode and reading the signals: `mcu/events.json`
  (tool: `mcu/scan_events.py`). Examples: `8390` NotifyETCCarIFStatusEvent, `8370`
  NotifyKeyFrontPannelEvent, `8373` NotifyKeySWRCEvent, `8393` NotifySpeedValueEvent, `8394`
  NotifyETCSleepRequest, `8395` NotifyETCPowerKeyEvent, `8401` NotifyMCANEachMsg, `8701`
  NotifyBCANEachMsg, `8801` NotifyICANEachMsg, `83f6` = MCU watchdog log line (written to
  `/log_data/micommanager_userspace/watchdog_log`), `83bb` NotifyDiagAdvancedSecurityKeyEvent.
- `0x019a` SetETCCPUAliveMsg is the SoC heartbeat (every 5 s). `0x01aa` SetETCCPUWDTReset is the
  SoC asking the MCU to reset it — `/etc/weston-crash.sh` sends it when Weston dies; the emulator
  maps it to a QMP `system_reset` (`--no-reset` to only log).
- The daemon only answers D-Bus callers it knows (`got binary_list and insert - <App>`); a plain
  `dbus-send` gets no reply. Method calls are not visible to `dbus-monitor`; signals are.
- The firmware's own trace of all of this: `dlt-convert -a /log_data/dltlog/*.dlt | grep MMUS`
  (app `MANG`, context `MMUS`: `WRITE Data(…)`, `READ Data(…)`, `Ask CMD`, timeouts).

Requests seen during a boot with no answers (apps retry them): `0201?`, `0209` AskFactoryModeInfo,
`020a` AskSysAutomaticBrightness(01), `020c` AskDebuggingMode, `0211` AskVolumeInfo, `0290`
AskLCDSetInfoValue, `029a` AskEtcCarInformationRead, `029d` AskSettingInfoValue, `02a7`
AskCameraBrightness, `02ab` AskETCEcallStatus, `02ad` AskCameraSetting(01), `02ae`
AskEtcAdmSettingValue; sets: `0191` SetETCAppBootComplete(04,05), `01a4` SetControlKeyLock(8×00),
`0400` SetCANMicomRecv (`01 1f 08 8d <ctr> …` every 2 s, `01 97 08 …`).

## Navigation partition (added 2026-11-15)

`/navi` (mmcblk0p14) now carries the real navigation partition. It is worth having because three
stock mechanisms depend on it (all verified in the running VM):

- **Theme.** `AppLauncher::makeSystemLink` links `<"/navi/system/system" or the first line of
  /update/activeResourcePath>/new_gui` to `/tmp/new_gui` (`/app/share/images/new_gui` points there).
  Observed: `/tmp/new_gui -> /navi/system/system/new_gui`, created by the stock launcher.
- **AppNavi is part of the boot.** With the variant coding in place the stock launcher runs
  `CheckSign : /navi/Bin/AppNavi /tmp/navi_public.key /navi/Bin/AppNavi.sign ret = 1` and starts
  `/navi/Bin/AppNavi -cv:5 -vv:38 …` plus `/navi/Bin/CANService` itself. No wrapper, no launcher patch.
- **GPS.** `/dev/ttyGPS -> ttyS3` (stock esinit); `tools/gps_feed.py` feeds NMEA on `gps.sock`.

How it is included without copying 34 GB (`scripts/compose_emmc.sh`, `scripts/build_navi.sh`):

- `firmware/navi.img` is the read-only origin of a persistent device-mapper snapshot
  (`build/navi-stock.cow`, ~3 GB). `navi.img` itself is never written, so the older VM
  scripts keep working.
- In the snapshot: the genuine `AppNavi` is back under its own name (the earlier VM had renamed it
  `AppNavi.bin` behind a wrapper); `/navi/navi/Bin -> ../Bin` so that both firmware paths resolve
  (AppLauncher's table says `/navi/navi/Bin/AppNavi`, the launcher log and ApplicationManager use
  `/navi/Bin/AppNavi`; the real partition's arrangement is not known from the dump);
  `/navi/system/system/new_gui` = eco3.0, new2.0, euradiodb, ringtone from the update extract;
  ownership root:root.
- `/dev/mapper/i5-emmc` = `emmc.img` (64 GiB, p14 sized exactly like `navi.img`) with partition 14
  replaced by the snapshot (dm-linear). The VM's qcow2 overlay sits on top. `NAVI=0` boots the plain
  image with an empty `/navi`.

Launcher facts recovered on the way (AppLauncher, `~/ghidra_re/applauncher/decomp_all.txt`):
AppNavi's location table is `LOCFILE:/update/activeNaviPath::DEFAULT:/navi/navi::CAND1:/navi/navi_1::
CAND2:/navi/navi_2` (the launcher re-points the `/navi/navi` symlink when the LOCFILE names a
candidate); `/etc/partition_fstab.new` ("3.0") selects the partition scheme.

### Variant coding gates the app set

`AppLauncher` calls `AskSysBootinfo` (`0x0201`) four times; with no answer it parses defaults
(`-cv:0 -vv:0 …`) and AppNavi is not in any launch group. With the 35-byte reply in
`mcu/rules.json` (value carried over from the earlier VM, not a capture from this unit's MCU) the
stock apps run with `-cv:5 -vv:38 -sv:1299 -dt:3 -l:10 … -et:8`, and the launcher brings up
AppHomeScreen, AppOSDManager, AppDMClient, AppProjection, AppNavi, CANService. This also confirms
that the daemon hands the frame payload to D-Bus unchanged (35 bytes in, 35 bytes parsed).

### Storage speed

QEMU's sdhci + eMMC model read at ~1.5 MB/s in this VM (virtio-blk: ~160 MB/s). The launcher's
per-app verification then takes 9 s for AppHomeScreen and 78 s for AppNavi, apps miss the
launcher's registration deadline, and it SIGTERMs and restarts them (`a_nSigNum[15]` in
`/log_data/backtrace/AppManager_info.txt`, `[TIMEOUT] [n Group]`, `appLaunchCnt` climbing).
Default storage is therefore a virtio-blk disk that the VM kernel registers as `mmcblk0`
(`virtio_blk.mmc_index=0`, `kernel/patch_virtio_mmcblk_name.py`); `STORAGE=emmc` selects the
QEMU eMMC model again.

## Interactive (added 2026-11-15, late)

What it took to get from "boot logo" to a usable unit, each traced to its cause:

1. **Every Ask must be answered.** An unanswered request stalls the calling app ~3 s and then the
   daemon hands it the 210-byte D-Bus timeout text as if it were the payload (AppStandbyClock:
   `mmusAskFactoryModeInfo … carif.size: 210, carif.at(0): 68`). A few of those and the app misses
   the launcher's 10 s registration deadline → `[TIMEOUT]` → SIGTERM → restart loop.
   `mcu/rules.json` `default_ask` now returns an immediate all-zero payload (64 bytes) for every Ask
   without an established layout. **This is a placeholder**, not MCU behaviour; replace entries as
   layouts are established. Result: restarts fell from 31 to 5 in two minutes (all AppProjection).
2. **RTC.** `0x0266 AskHWRTCInfo`: TimeManager drops byte 0 and reads the last six bytes as
   YY MM DD hh mm ss (`TimeManager::setSystemTime`, `~/ghidra_re/timemgr`). Zeros gave
   1999-10-31. The emulator answers with host UTC (`rtc_reply`).
3. **Software GL with 2x multisampling.** AppNavi picks its EGL config with BUFFER_SIZE==32,
   DEPTH==24, STENCIL==8 and **SAMPLES==2** (0x31fc1cb…). Mesa 18: no multisample configs
   (`eglChooseConfig Error : 0x3000`); stock Mesa 20.3: only 4x (`Failed to select config`). The kit
   is now Mesa 20.3.5 llvmpipe with a small patch adding 2x (`scripts/build_mesa.sh`,
   `mesa/patch_llvmpipe_msaa2x.py`), mounted at `/usr/src/mesa`. AppNavi initialises EGL, registers in
   time and becomes the foreground app (front application 10 → 35 → 30). No app-side shim.
4. **Touchscreen.** The unit's pointing device is a touch panel; QEMU's tablet is an absolute mouse
   and Weston classified it as a pointer. With `virtio_input.touchscreen=1` the VM kernel presents
   it with BTN_TOUCH + INPUT_PROP_DIRECT (`kernel/patch_virtio_touchscreen.py`); udev tags it Touchscreen, stock
   Weston says "is a touch device", and taps reach the apps. In the QEMU window a mouse click is a
   touch; from scripts: `sudo python3 tools/touch.py tap X Y | swipe …`.
5. **Hard keys** come from the MCU: `tools/hwkey.sh home` sends event `8370`
   `[19 01 01]`/`[19 02 02]` → ApplicationManager `handleGoHomeKey` → home menu.
6. **Reset.** When Weston dies the firmware's `weston-crash.sh` asks the MCU to reset the SoC
   (`01aa`); the emulator resets the VM, which now reboots like the unit (`NOREBOOT=1` to exit).

Do **not** run `LayerManagerControl get scene` from the observer shell: stock `ivi-controller.so`
segfaulted Weston in `wl_resource_get_client` right after one such query (then the firmware reset
the unit, as designed).

Known gaps at this point: AppNavi's map area is black (app runs and is foreground; not yet
examined); AppProjection restarts every 10 s because it blocks on `/tmp/iAp2Socket`
(`carplay_iAP2.service` cannot start without the Apple authentication chip); apps log
`Initialize_raw_socket … Error in RAW socket ioctl()` (they expect a SocketCAN interface);
`systemd-modules-load`, `iptables-manager` fail.

## Using it (state of 2026-11-15, end of day)

```
bash ./start.sh            # MCU emulator + GPS feed + VM window; all stop with the window
FRESH=1 bash ./start.sh    # factory-fresh unit (new eMMC state AND new MCU state)
tools/hwkey.sh home            # hardware HOME key (other terminal)
```
Mouse clicks in the window are touches. Unit state persists between runs (eMMC overlay
`run/emmc-navi-overlay.qcow2`, MCU memory `run/mcu_state.json`).
(2026-11-16: the MCU memory is now one file per overlay, `run/<overlay>.mcu.json`, and `FRESH=1`
discards only the files of the variant that is started; see *Groundwork* at the end.)
Boot to the first screen takes about 30 s. The window mode is checked on a virtual X display
(see "Display mode in a QEMU window"); scripted interaction (`tools/shot.py`, `tools/touch.py`)
works the same with and without a window.

A factory-fresh unit behaves like a new car: it boots in **factory mode** (home shows "switch to
user mode"), the confirmation resets all profiles, and the next boot starts the **profile setup**
wizard (Skip → home). Two things were needed for that to hold together:

- **The MCU keeps state.** Factory/user mode and the language are stored in the microcontroller,
  not only on the eMMC: `0209 AskFactoryModeInfo` byte 0 = 0 factory / 1 user (verified both ways);
  the UI's confirmation sends `0105 SetSysUpmReset [02 00]`; a language change sends
  `0197 SetETCLanguageInfoSet [n]` and comes back in the boot info (`-l:`). The emulator persists
  these (`mcu_state.json`). (2026-11-16: now `<overlay>.mcu.json`, see *Groundwork* at the end.)
- **Set commands with a return value need a reply too** (31 opcodes per the daemon's interface
  XML, `set_with_reply` in `mcu/rules.json`; placeholder: echo of the request).

RTC detail: `TimeManager::setSystemTime` computes `tm_mon = MM - 2` for a two-digit year (MM=11
gave October; all-zero gave 1999-10-31), so the emulator sends calendar month + 1.

Known problems, in order of how much they limit use:
1. **Map view is black.** AppNavi runs, is foreground, feeds the "nearby charging stations" widget
   from the map DB, and renders its home widget (`Rendering Screen(Front_Widget …)`), but logs
   `onBeforeRendering : justlee surfaceinfo name is null, ScreenID(1)` for the main map (373×) and
   frames take seconds (`Main Thread Live check … 49249 ms`). Not yet traced.
2. After confirming "leave factory mode" the "Skifter til brugermodus…" popup does not close; the
   switch itself completes (profiles reset, state stored). Restart the VM once.
3. AppProjection restarts every 10 s (blocks on `/tmp/iAp2Socket`; no Apple authentication chip).
4. Most Ask replies are still placeholder zeros, so values such as volume, LCD settings, battery
   and range are not meaningful ("---").
5. No SocketCAN interface; `systemd-modules-load`, `iptables-manager`, `carplay_iAP2` fail.
   (2026-11-16: the SocketCAN part no longer holds. `guest/apply.sh` creates `can0` as a virtual
   CAN interface before the firmware starts; see *Applications, menus and the car*, "From a button
   to the car, and back". The three units are still in the README's list of known problems.)

## Open items

1. **Reply payload layouts.** Only `029a` (12 bytes, ACC/IGN bits) is established. Each remaining
   Ask needs its layout from the consuming app (or a real capture) before the emulator answers it;
   until then the firmware runs its timeout path for those.
   (2026-11-16: stale on both counts. `mcu/rules.json` and `mcu/mcu_emu.py` now hold four replies
   with something established in them:
   - `029a` AskEtcCarInformationRead: 12 bytes, the ACC/IGN bits, as above;
   - `0201` AskSysBootinfo: 35 bytes. The value is carried over from the earlier VM, not a capture
     (*Variant coding gates the app set*); bytes 9 and 26 carry the language (*Using it*; the
     positions are in the note in `mcu/rules.json`), bits 7-6 of byte 32 the vehicle network
     generation (*Applications, menus and the car*);
   - `0209` AskFactoryModeInfo: byte 0 = 0 factory / 1 user mode, the other bytes placeholder
     zeros (*Using it*);
   - `0266` AskHWRTCInfo: the clock, last six bytes YY MM DD hh mm ss with the month + 1
     (*Interactive*, item 2, and the RTC detail in *Using it*).

   Two set-commands are acted on, `0105` SetSysUpmReset and `0197` SetETCLanguageInfoSet (*Using
   it*), and one event is sent periodically, `8390` `[14 01]`. And the firmware no longer runs its
   timeout path for the rest: every other Ask gets placeholder zeros, the 31 set-commands that
   return data get an echo (*Interactive*, item 1; *Using it*). `tools/mcuctl.sh placeholders`
   lists which of them the firmware actually asks, see *Groundwork* at the end.)
2. The update package also carries the real microcontroller firmware images (one per vehicle) — a
   source for the reply payload layouts that has not been used yet.
3. Touch input: Weston starts before udev (as on the unit); check that the virtio tablet is picked
   up after coldplug, and whether the vendor shell wants a touchscreen rather than a pointer.
   (2026-11-16: settled, see *Interactive*, item 4 "Touchscreen": presented as a touchscreen
   (`virtio_input.touchscreen=1`) the tablet is tagged by udev, Weston takes it as a touch device
   and taps reach the applications.)
4. Units that fail for lack of hardware: `systemd-modules-load` (no modules), `iptables-manager`
   (exit 3), `carplay_iAP2`. Not yet examined.
5. **Launcher registration deadlines.** Even on fast storage the launcher logs `[TIMEOUT] [n Group]`
   and restarts apps with SIGTERM (31 restarts in the first 2 min). The apps start, but do not
   register in time — to be traced to its cause (unanswered micom requests at 3 s each and/or
   software-GL start-up), not patched in the launcher.
   (2026-11-16: traced, see *Interactive*, item 1 "Every Ask must be answered": the cause was the
   unanswered micom requests. With an immediate placeholder answer to every Ask the restarts fell
   from 31 to 5 in two minutes, all five AppProjection, which has its own cause (known problem 3
   in *Using it*). AppNavi in addition needed the EGL configuration of item 3 to register in
   time.)

## Display mode in a QEMU window (2026-11-15)

Headless, the guest saw 1920x720 as the preferred mode (`xres`/`yres` of the virtio-vga device).
In a GTK window QEMU sends the window size to the guest as display info; a new window is
640x480, virtio-gpu made that the preferred mode, the firmware's Weston took it, and the UI -
laid out for 1920x720 - was off-screen: black window, although everything was running.
`kernel/patch_virtio_gpu_panel.py` makes the connector report exactly one mode
(`virtio_gpu.panel_width/height`, set from `SCREEN_W`/`SCREEN_H`), like the unit's fixed panel.

Second half, found 2026-11-16 when the window was actually used: that first version only worked
headless.  The driver's `virtio_gpu_conn_mode_valid()` deletes a *preferred* mode that does not
match the size the host currently reports (or 1024x768).  Headless the host reports
`xres`x`yres`, so the fixed mode survived; in a window it reports the window's size, the fixed
mode was deleted and the connector had **no mode at all** (`/sys/class/drm/card0-Virtual-1/modes`
empty, kernel: "Cannot find any crtc or sizes").  The firmware's Weston then exits ("failed to
create output"), its start line in `esinit` touches `/tmp/weston.crash`, `weston-crash.path` runs
`/etc/weston-crash.sh`, which asks the microcontroller for a reset (`01aa [00]`) - and the unit
restarted every ~9 s, forever.  The patch now lets the panel mode through that check (comparing
against the width as `drm_cvt_mode()` rounds it).

Checked with a real GTK window on a virtual X display (`xvfb-run -a ./start.sh`): the pre-fix
kernel loops, the fixed one does not, with the window following the guest (1920x747 window) and
with `GTK_OPTS=zoom-to-fit=on` (640x480 window, the host then reports a size that does not match).
Headless runs cannot show this problem: without a window QEMU never sends another size.

Related changes: the window is started with `zoom-to-fit=off,show-cursor=on` (QEMU's default for
virtio-gpu is to scale the guest into the window - a 640x240 picture of the UI - and to hide the
pointer over a guest with an absolute pointer); `run_vm.sh` refuses to boot a kernel image that is
older than `kernel/*`; the emulator names the reason of a reset request (`00` compositor exited,
`06` kernel panic record - from the firmware's `weston-crash.sh` / `pstore-reboot.sh`) and
`start.sh` prints a `!! RESTART LOOP` line in the terminal after three requests within 90 s;
`NORESET=1 ./start.sh` keeps such a unit up for inspection.

## Navigation map: cause found, fix parked (2026-11-16)

The map view is black because of how the navigation app composes its screen, not because the map
fails to render. The map engine draws into its own windows (surfaces 4900 = 1920x720 and
4902 = 1280x720, kept at a 1x1 destination); the app's screen (surface 3000) textures from them
through the compositor: the vendor's ivi-share code in `ivi-controller.so` turns the map window's
buffer into a DRM buffer name (`gbm_bo_import(WL_BUFFER)` + `DRM_IOCTL_GEM_FLINK`, using the drm
backend's gbm device only when the environment variable `DRM` is set), and the app imports it with
`eglCreateImageKHR(EGL_DRM_BUFFER_MESA)` each frame (`NimoExSLScreenLinux.cpp onBeforeRendering`).
With software rendering window buffers are wl_shm memory: Weston drops them after upload and
nothing can name them, so the app logs `surfaceinfo name is null` and draws no map.

An attempt to make software window buffers DRM dumb buffers (handed over through wl_drm) is on the
branch `navi-share-wip`. With it the compositor sends the name, the app imports it without error and
the shared buffers verifiably contain a rendered map, but the screen stayed black; the remaining
step (is the imported image black, or is the screen window not presented) was not finished. This
branch (`main`) does not contain that work.

Read in a running unit on 2026-11-17 (nothing changed for it): the compositor is started by the
firmware's init script (`/lib/systemd/esinit`: `/usr/bin/weston --tty=1`, output to the kernel
log) with `HOME`, `XDG_RUNTIME_DIR`, `PATH`, `TERM`, `PWD` and `SHLVL` in its environment - **no
`DRM`**. It loads `ias-backend.so` (here the firmware's drm backend, row 7 of the deviation
table), `gl-renderer.so`, `ivi-shell.so`, `ivi-window-manager.so`, `ivi-controller.so`, and
reports `EGL vendor: Mesa Project`, `GL renderer: llvmpipe (LLVM 7.0.1, 256 bits)` through the
kit's `kms_swrast_dri.so`. So the share code's gbm path is off in the VM as started, and turning
it on means putting `DRM` into the compositor's environment, which the firmware's script does
not do - an environment override, which the VM so far does not use anywhere.

### A GPU-backed display, tried (2026-11-17)

A spike, with a GL stack variant that also has Mesa's virtio GPU driver (same sources and
recipe, `-Dgallium-drivers=swrast,virgl`, in `build/virgl/`), QEMU's `virtio-vga-gl` and a GTK
window with GL (`GPU=gl VMKIT=build/virgl/vmkit.img ./start.sh`). The host is a virtual machine
without a render node, so the host's GL is llvmpipe as well and a display without a window
(`egl-headless`) is not available; what the spike tests is the path, not speed.

- The stock compositor comes up on it: `[drm] features: +virgl`, `GL renderer: virgl`,
  `OpenGL ES 3.2 Mesa 20.3.5`, the firmware reaches boot-complete and the home screen is drawn
  (dumped from inside the unit, see below).
- Without `DRM` in its environment the compositor dies with signal 11 when the navigation's
  screen surface (3000) appears - in three boots of three, 190 to 254 s after start - and the
  firmware resets the unit. With window buffers that are real GPU buffers the vendor's share code
  goes down the path the software stack never reaches, and without `DRM` it has no gbm device.
  With `DRM=1` (given on the kernel command line, `VM_EXTRA=DRM=1`, from where it reaches the
  compositor through init) the compositor stayed up for the eleven minutes watched.
- The map is not fixed by it. With `DRM=1` the map screen is black as a whole - in the software
  stack it is the map area only - and QEMU reports
  `vrend_renderer_blit: context error … "AppNavi" Illegal resource`: the buffer that the
  navigation's processes share by name is not a resource of the context that imports it. The
  failure has moved from "nothing can name the buffer" to the host's renderer.
- Costs of the path: QEMU's screenshot has no surface to read with a GL scanout (`tools/shot.py`
  fails with "no surface"), and it needs the window.

Two things found on the way that hold for the software stack too: the firmware's
`LayerManagerControl dump screen 0 to <file>` (with `XDG_RUNTIME_DIR=/run/user/root`) writes the
composed screen as a picture from inside the unit and did not disturb the compositor in five
uses, unlike `get scene`; and an unknown `NAME=value` on the kernel command line arrives in the
compositor's environment, which is how `DRM=1` can be tried without touching a file.

The two switches used are in `scripts/run_vm.sh` as experiments (`GPU=gl`, `VMKIT=<file>`); the
kit disk variant is not built by `make`.

### The parked software path, taken one step further (2026-11-17)

The open step of the branch `navi-share-wip` was: is the image the navigation imports black, or
is its screen window not presented? Its patch was built as a GL stack variant of its own
(not by `make`; the logging the branch added last did not compile - a missing
`#include <stdio.h>`) and run in a test unit with `DRM=1`, with the patch's log extended. The
answer is neither:

| Step | What the log shows |
|---|---|
| The map windows of the navigation (1920x720 and 1280x720) | every frame they commit is 99-100 % not black: the map is drawn |
| The compositor names the buffer, the application imports it (`createImageFromName`) | imported every frame; the buffer's pixels are 99-100 % not black, and opaque (alpha 255) |
| The texture the patch uploads the buffer into | read back after the upload: 99-100 % not black |
| The application binds the image (`glEGLImageTargetTexture2D`) | accepted every time, target `GL_TEXTURE_2D`, format as created |
| The application's screen window (surface 3000) | committed every frame and presented; its right third (the side panel) is drawn, its left two thirds - where the map goes - are 0 % not black |

So the picture reaches a texture that the application holds, and the application's own frame is
black where it should draw it. Forcing the texture opaque (BGRX instead of BGRA) changed
nothing. What was not found is why the draw gives black: the next look would be inside the
software driver's draw with that texture (which sampler state and coordinates the application
uses), or at the application's GL calls. Two practical things for whoever continues: the debug
switch `/tmp/vm-egl-debug` and the log `/tmp/vm-egl.log` must be readable and writable for the
labelled applications (`chsmack -a '*'`, mode 666 - with the observer shell's own label on them
the applications cannot even see the switch), and a process reads the switch once, so the
navigation has to be restarted after it is set.

The patch as it was run (the branch's, with the include, the opaque format and the extra log
lines) is kept in `docs/experiments/navi-map/`; it is not part of the build.

### The second cause, and the map (2026-11-17)

The draw was looked at as the notes above said it should be. The patched tree was first read for
how a texture that holds the picture can come out black (one reader), then a logging-only patch
for the draw was written and reviewed (`patch_zz_draw_log.py`: for every draw that samples a
texture which got a shared image - the texture's state, what Mesa decided to sample, what
reached the driver, the pixels of both, and the frame afterwards). One run of the unit:

    draw#1 ... tex=... name=5 target=TEXTURE_2D ... BaseLevel=0 MaxLevel=1000 _BaseComplete=1 _MipmapComplete=0
    draw#1 sampler state (the texture's own): min=NEAREST_MIPMAP_LINEAR mag=LINEAR wrapS=REPEAT wrapT=REPEAT
           | complete=0 fallback=1 sampled=... (NOT this texture: Mesa's opaque black FALLBACK texture)
    draw#1 st: pt=... b8g8r8x8_unorm 1920x720 ... | view to the driver: res=... r8g8b8a8_unorm 1x1 ...
           its pixels: 0/0/0% not black, pixel(0,0)=ff000000
    draw#1 state: target=window 1920x720 | viewport=0,0 1920x720 | blend=off | prim=GL_TRIANGLE_STRIP count=4
    draw#1 result: samples passed=1382400 | target after the draw: 0/0/0% not black

The navigation binds the shared image to a `GL_TEXTURE_2D` and never sets its filter, so the
minification filter stays at GL's default, a mipmap filter. An image gives the texture one
level. By the GL rules that texture is incomplete, and Mesa samples its fallback texture in its
place: one texel, opaque black. The navigation then draws that over its whole window. Every
earlier observation fits: the picture arrives, it is in the texture, the bind is accepted, the
logs show nothing - and the frame is black. On the unit's own GL the same application shows the
map, so that driver samples the one level there is.

`patch_share_surface_sw2_one_level.py` is one line at the place where the image is bound: the
texture's highest level becomes its base level, which makes one level a complete texture for
every filter. With it, in a test unit (an experimental kit disk, `VM_EXTRA=DRM=1`):

- the map screen shows the map - roads, buildings, names, the position marker, the map's own
  buttons - next to the charging-station panel;
- zooming out with the map's button and dragging the map each changed half of the map area's
  pixels: it is live, not one picture;
- the home screen's first page has the map as its background;
- the smoke test passes, no reset was asked for, the compositor stayed up, and the failed units
  are the five there always are.

So the black map had two causes, one behind the other: the software renderer could not take
part in the buffer sharing at all (the patch of the parked branch), and once it could, the
texture counted as incomplete. Both remedies are still an experiment: three patches to Mesa
(`docs/experiments/navi-map/`), a kit disk built by hand, and `DRM=1` in the
compositor's environment. The shipped kit is unchanged and shows a black map. What it would take
to ship: the share patch without its logging and with the texture's level put back when the
texture is used otherwise, both variants of the unit tested, and a look at what the navigation
costs in CPU with a live map on a software renderer.

### The map in the build (2026-11-17)

The experiment became part of the build the same evening. `mesa/patch_share_surface.py` is the
two patches of the experiment as one, without their diagnostics, written by one agent from the
experiment's patches and gone over by a second (which found and fixed three defects outside the
per-frame path: a wl_drm proxy and a device never released at display teardown, an upload
context that outlived its screen, and process-wide state used without a lock). What it does:

1. The compositor's EGL also offers `EGL_WL_bind_wayland_display` on the software driver, so the
   compositor has its `wl_drm` global and keeps client buffers referenced.
2. A client's software window buffers become DRM dumb buffers handed over through `wl_drm`; when
   that is not possible they stay shared memory as before.
3. `eglCreateImageKHR` from a DRM buffer name works on the software driver: the named buffer is
   opened and its pixels copied into a texture of the image - a snapshot, which is enough
   because the navigation makes a new image for every frame.
4. The one-level rule: at `glEGLImageTargetTexture2D` the texture's highest level becomes its
   base level. The application's own value is put back when it gives the texture other
   contents, and an application that sets the level itself keeps its value.

The first build of it showed the map and brought one surprise. `scripts/run_vm.sh` now puts
`DRM=1` into the firmware's environment by default, and `MAP_SHARE=0` leaves it out; with the
new kit and that switch off, the compositor exited at every boot and the unit restarted in a
loop (the same exit as on the GPU-backed display without the switch, above). The firmware's
compositor cannot handle a `wl_drm` buffer without its own switch. So part 1 is now tied to
that switch: without `DRM=1` in the environment the software driver does not offer the
extension, the clients find no `wl_drm` and stay with shared memory, and everything is as it was
before the patch - black map, stable unit. Second build, checked in test units:

| Unit | Result |
|---|---|
| default (UNECE) | smoke test passes; map drawn; boot-complete 13.3 s (baseline 14.1 s); no reset; the usual five failed units |
| `MAP_SHARE=0` | smoke test passes; map black; no reset in two minutes |
| `UNECE=0` | smoke test passes; map drawn |
| the car's profile (`PROFILE=car`) | smoke test passes; map drawn |
| with the window | smoke test passes; map drawn |

What the map costs: nothing that was not spent already. With the previous kit (no sharing, black
map) and with this one, on the home screen and on the map screen alike, the unit's four cores
are about 87 % busy (62 % user, 24 % system), the navigation at 44 % of the four and the
compositor at 18 %: the navigation rendered its map all along, it only never reached the screen.

Limits that are known and left: the import opens `/dev/dri/card0` by name (a software screen has
no DRM device of its own); the imported picture is opaque (BGRX), as in the experiment that was
run; every frame is copied once more (about 5.5 MB for the full screen); and because the
compositor now has a `wl_drm` global, every program's EGL start first tries the hardware path
and falls back, a few round trips more per program start. The patches of the experiment stay in
`docs/experiments/navi-map/` as the record of how it was found; the build does not use them.

## Applications, menus and the car (2026-11-16)

How the UI is put together, where a customization (`custom/`, see `custom/README.md`) can hook
in, and how an application's button ends up as a CAN frame.  Everything below was read from the
firmware's QML, its DLT log and the running VM; static-analysis readings are marked as such.

### The UI is QML on disk

- Applications are Qt/QML.  The QML is shipped as plain files: `/app/share/<App>/qml*/…`
  (AppHomeScreen alone has ~1100), translations as `.qm` next to them.  A changed copy bound over
  a file is picked up at the application's next start.
- AppHomeScreen is started with `-gui:3` and uses `qml_eco3.0/` (`qml_new2.0/`, `qml_genesis/` are
  other brands/generations).  Its home screen on this unit is
  `HomeScreen/QHMI_HomeScreenMain_Advanced.qml`: a pager with the widget page and up to three menu
  pages of 6x2 cells (`component/QMenuPageNoDrag.qml`, a `GridView`).
  (`Screen_HomeScreen_AllMenus.qml` exists but is not what the HOME key shows here.)
- A menu page's model is a C++ list model (`AllMenuPage1Display`…`3Display`, class
  `CustomizePageListModel`: `getCount()`, `getItem(i)`, `updateData(list)`, `insert`, …) holding C++
  objects (`AppHomeDataModel`: `itemID`, `label`, `iconN/P/F/D`, `visible`, `visibleForEdit`,
  `tonedown`, `isAVSelected`).  A page always has one row per cell; unused cells are rows with
  `visible === false`.
- The set of entries is compiled into the application.  QML cannot create an `AppHomeDataModel`,
  and handing `updateData()` anything else ends the application (seen: it then restarts until the
  launcher gives up after ten starts).
- Every entry is drawn by one delegate (`QMenuItemNoDrag` → `QMenuItemNoDragComp`): label through
  `TranslationsModel.getDefineLocalize(label)` (an unknown key is shown as it is), icon
  `imgPath + iconN` from the theme's image provider
  (`image://AppHomeScreen/home/99x99/<name>.png`, 99x99).
- A tap runs `QML_Handler.qmlSendEvtKey(HMIEVENTS.EVT_MAIN_LIST_ITEMCLICKED, itemID)`; the C++ side
  (`MAIN_LIST_ITEMCLICKED_HANDLE`) starts the application that belongs to the id.

So an additional entry is easiest made on the QML side: a `ListModel` with the same role names,
drawn by the page's own delegate in a free cell, with the tap handled in QML for its id.  Its
"page" can be QML in the same application, which then has all of that application's models
(`AppHomeModel`, `AppPHEVModel`, …) at hand.

### From a button to the car, and back

```
QML  ->  C++ model (context property)  ->  handler builds "mmusData"  ->  D-Bus com.lge.car.micom
     ->  micommanager_userspace  ->  UART 0400 SetCANMicomRecv [id_hi id_lo dlc d0..d7]  ->  MCU  ->  CAN

CAN  ->  MCU  ->  SocketCAN "can0"  ->  /navi/Bin/CANService (raw + BCM sockets, per-app id filters)
     ->  D-Bus  ->  QCANControllerListener::onCAN_data_received[3DLow|3DHigh]  ->  Qt signals
     ->  model properties  ->  QML bindings
```

- Sending: `run/mcu.log` shows every frame the unit wants on the bus as
  `0400 SetCANMicomRecv [id_hi id_lo dlc data…]`.  `0289 AskCANMMCANMicomReq [id_hi id_lo 08 0…]`
  asks the microcontroller for the current content of a message (the VM answers with a placeholder).
- Receiving: the firmware's CANService opens `can0`.  The VM provides it as a virtual CAN interface
  (`guest/apply.sh`); `tools/can.sh send <id> <data>` plays the car.  The micom event
  `8401 NotifyMCANEachMsg` (same `[id_hi id_lo dlc data]` layout) also exists and reaches the
  vehicle manager, but not the home application.
- The home application logs each received frame and what it does with it
  (`dlt-convert -a /log_data/dltlog/<newest>.dlt | grep " APPH "`; lines carry the C++ function
  name).  The same log shows the QML-triggered calls, which makes it the quickest way to follow a
  button into the C++ side.
- Vehicle network generation: the home application takes its `ENUM_CAN_TYPE` (0 CAN 2, 1 CAN 3
  low, 2 CAN 3 high, 3 extended) from bits 7-6 of byte 32 of the microcontroller's boot info
  (`0201`; static analysis of `AppHomeEngine::loadBootInfoFromAppLauncher`, confirmed by the log line
  `CAN type: 2` after setting it).  It decides which messages are used: the periodic ids change
  completely (0x1E1/0x03E… with type 0, 0x4A3/0x4F0… with type 2).  `CAN_TYPE` in
  `config/unit.conf` sets it; **what a real IONIQ 5 reports is not established.**
- Ignition: `8340 NotifyTMUPowerConditionEvent`, byte 0 bit 5 is IGN3 for the home application
  (found by probing; `tools/mcuctl.sh send 8340 "20 00"`).  While it is off the EV messages are
  dropped (`MESSAGE 605 IS IGNORED BECAUSE IGN OFF`), and a tap on EV in the home menu is answered
  with a popup ("the vehicle must be switched on to use this function") instead of the EV screen.
  Since 2026-11-17 the emulator sends it at the place the firmware asks: `014f
  SetTmuPowerConditionRequest [01]` arrives twice in every boot and each is told `8340`.  Checked
  in a test unit: the EV screen opens right after boot; with `IGNITION=0 ./start.sh` the popup
  comes; an `8340` sent by hand changes it at once and is also what the boot after a reset is
  told.  The owner's car does the same, with one byte and more bits ("From the car's logs").

### Worked example: "battery conditioning mode"

The firmware's EV settings screen
(`PHEV/components/subcomponent/ev/Setting/QHMI_EV_Setting_BatteryConditionMode.qml`) does:

```
AppPHEVModel.addTempSettings(APPENUMS.E_SETTING_BATTERY_CONDITION_MODE, on ? 2 : 1)   // id 48
AppPHEVModel.currentAction = APPENUMS.E_USER_ACTION_SAVE_SETTINGS_MICOM
AppPHEVModel.popupCtrl = APPENUMS.E_POPUP_NONE
QML_Handler.qmlSendEvtKey(HMIEVENTS.KEY_EVT_PROCESS_POPUP_SCREEN_YES, AppPHEVModel.popupCtrl)
```

Calling the same from other QML in AppHomeScreen gives, in the log and on the wire (CAN type 2):

```
AppPHEVModel::addTempSettings      dataId: 48, value: 2
AppPHEVModel::doCurrentAction
AppPHEVModel::sendMmusData         48 2            (does nothing unless the CAN type is 2 or 3)
PHEVHandle::mmusSetPHEVCANMicomRecv3DHigh   type = 199 signal = 5 data = 2
                                   mmusData: "00c70800ff00e007000000"
HU->MCU 0400 SetCANMicomRecv       00 c7 08 00 ff 00 e0 07 00 00 00        CAN id 0x0C7
… 2 s without an answer:  AppPHEVModel::onActionTimerTimeout -> cancelCurrentAction  (result FAIL)
```

The car's answer is CAN message 0x25D, data byte 5 bits 7-6 (`signal_EV_BatteryConditioning`;
position from the bit table (disassembly), then confirmed): `tools/can.sh send 25d 0000000000800000`
(value 2) turns `AppPHEVModel.batteryConditionMode` on, `…400000` (value 1) off, and when it
arrives within the 2 s the action completes with result OK.

Two things to know before expecting anything from this on a car:

- In this firmware build the request frame is the same for on and off.  The builder for
  message 0x0C7 only encodes selector 6 (into data byte 4, `value << 3 | 7`); selector 5, which the
  conditioning setting uses, leaves the template untouched.  Observed: identical frames for 1 and 2.
- The firmware has no "start conditioning now" request.  The setting is a mode ("optimised for
  maintaining driving performance and shortening DC charging time when driving in winter" in the
  firmware's own text); when the battery is actually conditioned is decided by the car.

### Battery conditioning in the owner's car

What the car's logs (`tools/carlog.py`, local only) say about it:

- The mode is on: every reading is 2 (`CVehicleSettingImpl::getEVBatteryConditioning() nEVBatCond
  : 2`, the home application's `settingFeedbacked "dataId: 48" … 2`), and every 0x25D frame the
  home application logged has data byte 5 = `80` (value 2).  The unit never sent the 0x0C7
  request in the logs (no `type = 199` line): the setting was not changed while they were taken.
- The battery was heated once, in a boot with four minutes of driving, then a DC fast charge of
  35 minutes (`m_nEVFastChargingConnStatus : 1`; the energy left rose from about 21 to 62 kWh),
  then driving again.  Two minutes after the charger was connected the heater value
  (`EVBatHeatPwrMonConVal`, also `BatteryHeaterPower` in the navigation's ECO data) went to
  4700, rose to 5100 and went back to 0 after 14 minutes, when the coldest cell
  (`MinBatteryTemp`) had gone from 12 to 20 °C; outside 11 °C, winter mode 1.  The unit is not
  given; the values behave like a heater's power in watts.  The battery then warmed further by
  charging alone (29 °C at the end).  The conditioning indicator (`EVBattCondIndSta`) stayed 0.
- The navigation has its own conditioning check: `[NEngBat_] CheckBattConditioning
  Route::IsExist=… ChargingLevel=…`, `findFirstEvStationOnRoute`, `SendBattcondRouteMessage`.
  In every session of the logs it ended in "Invalid RouteData" (no route) or, with a route,
  "Not Exist ChargingStation": it never sent anything.  Read from the log lines only, not from the
  code: it is the likely path of conditioning on the way to a charger (route with a DC charging
  station), and what it sends is not known.

So the only heating seen was the car's own, during a DC charge, with no request from the unit.
The unit can start conditioning: the navigation does it (next section).  Whether the setting
above changes anything is open; a test in the car that would settle it: switch "Battery
conditioning mode" off and on in the EV settings and take the logs - does the value in 0x25D
follow?

### Preconditioning from the navigation (2026-11-18)

An outside project, [tylerharvey/Ioniq5_CAN](https://github.com/tylerharvey/Ioniq5_CAN) (with the
DBC [dragz/egmpdbc](https://github.com/dragz/egmpdbc)), starts battery preconditioning on
2021-2024 IONIQ 5/6 and EV6 from a box between the head unit and the M-CAN.  It sends what a head
unit sends when the navigation routes to a charger: 0x4ED (`00 00 00 00 00 09 90 00`, about three
times a second; their names: distance to charger in bytes 5-6, "Precond" in byte 7, idle `1F`)
and 0x0C7 with bytes 3-4 = `40 03` (their "Toggle_Battery_Preconditioning" On; `00 00`
cancels).  The car answers in 0x2AD byte 1 (1 off, 5 preparing, 21 on).  Their conditions, which
they say are the battery management unit's: battery below 21 °C, charge above 20 %, a battery
heater ("Battery Conditioning Mode" in the EV settings), not in utility mode.  Their logs of a head
unit switching that mode show 0x0C7 bytes 3-4 = `E8 07` (off) and `F0 07` (on), with the car's
0x25D following; this firmware sends `E0 07` for both (above).

Seen in the VM, owner's car profile (`PROFILE=car`: CAN type 2, UNECE 0), a route set by hand
to a fast charger 1 km away:

- Without 0x25D the navigation's check stops at once: `[NEng_Eth] returned !!!. nBattCondition
  is 0`, and nothing is sent.
- With 0x25D as the car sends it (`tools/can.sh send 25d 0000000000800000 3000 100`: the mode on)
  it logs `ReceiveEvBatteryConditioningForGen3High … m_nEVBatCond : 2`, then
  `CheckBattConditioning Route::IsExist=1 ChargingLevel=4 outType=5`, `findFirstEvStationOnRoute
  Found EvStation Goal`, `SendBattcondRouteMessage RemainDist=1 RemainTime=3`,
  `SendEVStationMessage BattConditioning=2 EcoType=4 EVRouteChargingStationStatus=2
  EVChargingStationConnectorType=3` and `ThreadProcess BattCond Vaild Send.`
- On the wire (run/mcu.log, 0400): `04 ed 08 ff 00 00 00 00 01 18 00` every 5 s and, once with
  the first of them, `00 c7 08 ff 00 00 40 03 00 00 00` - bytes 3-4 of 0x0C7 are the outside
  project's start value.

So this firmware's navigation sends the start of preconditioning itself, the way the outside
project copies it.  Not established: what the car does with it (the VM has no battery management
unit, so no 0x2AD answer), how bytes 5-6 of 0x4ED encode the distance, and what the `FF` in the
first data byte means (the outside project's frames have `00` there; the frames reach the car
through the microcontroller, which may treat it differently).

Two things met on the way:

- The unit's log partition was full (`tools/logcap.sh`: 0 free), so the navigation's log of the
  first attempts was never written; `tools/logcap.sh 100` made room.
- With the car profile the unit asks for `0164` (SetHWPeripheralReset) every 25 s; the car's log
  has it once in three sessions (`mcu/protocol.json`).

What the home screen's QML can do towards it (read from the home screen's binary, its QML, the
micom and CAN services and the navigation's strings; the moc tables show what QML may call):

- Send a raw frame: no.  What QML can call that sends CAN
  (`AppPHEVModel.addTempSettings` + save, `appClimateModel.setCANValueControl`) picks a fixed
  setting with a fixed id and bit positions; none writes 0x4ED or the `40 03` of 0x0C7.  The
  C++ builders that do (`PHEVHandle::mmusSet*`, `AppPHEVModel::sendMmusData`) are not callable
  from QML.  The one public D-Bus send method, `SetCANMicomRecv(ay)` of `com.lge.car.micom.can`,
  does not help either: see "Could a service send it" below - it does not forward.
- Set a destination or route: no.  The navigation takes destinations from voice control
  (`FROM_VR_TO_NAVI`), telematics ("send to car") and a test hook, all D-Bus signals the home
  application never sends.  The navigation widget in the home screen sends only jog-dial key
  events (`com.lge.hkmc.avn.appnavi.widget.keyevent`).
- Open the navigation's nearby charging stations: yes.
  `QML_Handler.qmlSendEvtKey(HMIEVENTS.KEY_EVT_REQUEST_TO_NAVI_NEAR_BY_STATION)`, which the EV
  screen uses; it ends in `AppHomeEngine.request(304, 34, 5127, 1, 2)` (a slot QML can also call
  directly: a screen change through the AppManager).  Whether another last argument makes the
  navigation do more than open the list is not known (the navigation registers reasons 106,
  150-156, 5127, 5128, 5131, 5135, 5194, 6003, 6007 in the car's log; all known ones open screens).
- Switch the conditioning mode on: yes, as the EV settings do (worked example above).

So a QML-only button can switch the mode on and open the charging stations; the owner then picks a
fast charger and starts guidance, and the navigation sends the start.  A one-tap start needs code
the home screen does not have.

### Could a service send it, told by the button (2026-11-18)

The idea: a helper program on the unit does the raw send, and a QML button tells it to (QML has
`XMLHttpRequest` and the unit has Qt's network library, so a button can reach a local HTTP
listener; localhost traffic carries no Smack label, `127.0.0.1/32 -CIPSO`).  The button-to-service
link is sound; the service-to-microcontroller link is the problem.  Tried in the running unit
(the observer shell stands in for the service: root, Smack `Privileged`):

- The public send method does not forward.  `dbus-send --system --dest=com.lge.car.micom /Can
  com.lge.car.micom.can.SetCANMicomRecv array:byte:…` returns OK but puts nothing on the
  microcontroller UART - tried with the start frame `00 c7 08 ff 00 00 40 03 00 00 00` and with
  the navigation's own `04 ed 08 ff 00 00 00 00 01 18 00`; `run/mcu.log` gained no 0400 frame
  either time.  So this method is a stub, a receive-injection path, or gated by caller identity
  (the caller here is not a registered application name) - not established which.
- The navigation does not use it.  While the navigation sent 753 of its 0x4ED frames (0x25D on, a
  route to a charger), a full capture of the system bus for 14 s held no CAN traffic at all, and
  `micommanager` shares no session bus (it has none; the navigation has its own).  So the
  navigation reaches `micommanager` by a private channel, not this public method.
- `micommanager_userspace` alone owns the microcontroller UART (`/dev/ttyS1`, its fd 9) and writes
  every 0400 frame; its other two file descriptors are anonymous stream sockets (one the system
  bus).

A service does not need the public method: writing the frame straight to `/dev/ttyS1` works.  The
frame is the emulator's wire form (`mcu/mcu_emu.py`): `AA 04 00 0B <11 data bytes> xor`, xor the
XOR of every preceding byte.  For the 0x0C7 start that is
`AA 04 00 0B 00 c7 08 ff 00 00 40 03 00 00 00 D6`, for the 0x4ED heartbeat
`AA 04 00 0B 04 ed 08 ff 00 00 00 00 01 18 00 A2`.  Written from the observer shell (root; a
service stands in):

- Both reached the microcontroller cleanly - `run/mcu.log` logged them as
  `HU->MCU 0400 SetCANMicomRecv [11] 00 c7 08 ff 00 00 40 03 …` and `… 04 ed 08 …`, with no bad
  checksum or resync, while micommanager's own periodic frames kept flowing.  A second writer on
  the UART interleaves at frame boundaries without corruption (the emulator's parser resynchronises
  on `AA` and the checksum; each `printf` writes the 16 bytes in one call).
- The whole button->service->microcontroller loop ran in the VM.  A service was a
  `socat TCP-LISTEN:8771,bind=127.0.0.1` that, on a connection, wrote the 0x0C7 frame to
  `/dev/ttyS1` and answered `HTTP/1.0 200 OK`.  A GET to `http://127.0.0.1:8771/` (what a QML
  button's `XMLHttpRequest` would send) returned `ok` and a new 0x0C7 start frame appeared in
  `run/mcu.log`.

So, in the VM, a service on the unit can send the preconditioning frames and a localhost request
can trigger it.  This is a different route from the outside project (tylerharvey), which puts
hardware on the CAN bus between the head unit and the car rather than a service inside it.

The QML button hop is proven too.  The owner-menu button's handler was given a
`new XMLHttpRequest()` to `http://127.0.0.1:8771/precondition?on=1` (edited in the built copy
`build/mods/owner-menu/root/…/QHMI_HomeScreenMain_Advanced.qml`, reloaded with `tools/modlive.sh`;
the owner's `custom/owner-menu/mod.py` was not touched and the change was reverted after).  A
`socat` listener on `127.0.0.1:8771` logged the request when the button was tapped (through the
menu to the Owner page):

    Wed Nov 18 11:38:17 UTC 2026 HIT: GET /precondition?on=1 HTTP/1.1

So Qt 5.4's QML `XMLHttpRequest` reaches a localhost listener under Smack, from AppHomeScreen
(label `App::home`).  (An attempt to fire it from `Component.onCompleted` on the `QRootScreen`
root instead broke the QML - a duplicate `onCompleted` - and the home screen went black; the
button handler is the right place.)  The whole software chain therefore runs in the VM: QML button
-> localhost HTTP -> service -> `/dev/ttyS1` -> microcontroller.

Still not shown: (1) what the car's battery management unit does with the frame - the VM has none,
so no 0x2AD answer; (2) how such a service would be made to run at boot on a real unit (the root
the launcher's signature check stands in the way of - the outside project's note on head-unit
rooting kits).  The writes here were from the observer shell (root, Smack `Privileged`); a
deployed service's label and autostart are a separate problem.

## UNECE variant: enforcing Smack and encrypted data (2026-11-16)

The VM used to run as a non-UNECE vehicle because `optUNECE` was left at 0. It now defaults to 1
(`UNECE` in `config/unit.conf`), and everything was revisited under that setting.

What the flag does, as read from the firmware and seen in the VM:

- `/sys/module/micom/parameters/optUNECE` is read by `esinit` and `/etc/smack_setup.sh`.
  With 1: `/etc/fde_test_v2.sh` LUKS-formats `/rw_data` (p11) and `/log_data` (p8) on first boot and
  opens them as `/dev/mapper/*_enc` afterwards (works on the VM kernel as is); Smack stays
  enforcing (`bringup-switch` is not written). With 0: plain partitions, permissive Smack.
- The applications' view is separate: AppLauncher derives its `-un:` argument and `/tmp/no_unece`
  from a built-in per-vehicle table, not from the kernel parameter. The row for the IONIQ 5 is
  `NE, 0x26, EV, HMC, ECO 3.0, …, -un:0`; the rows with `-un:1` are later vehicles (`CE`, `AC3 PE`,
  `CN7 PE`, `SG2 … 25MY`, …). So for this vehicle code the launcher always creates `/tmp/no_unece`
  (which is also what lets `supplicantmanager.path` start the Wi-Fi manager). Whether the
  microcontroller of a given IONIQ 5 reports `optUNECE=1` is not something the firmware image
  can tell.

Issues found in the VM side, and what was done:

| Issue | Effect with enforcing Smack | Fix |
|---|---|---|
| The root image is extracted from an archive without Smack labels. The firmware notices (`/etc/smack_setup_recovery.sh`), remounts `/` read-write and relabels, but only ~20 s into the first boot | everything started before that ran unlabelled: ~3000 denied accesses in the first boot (navigation data, DLT, backtraces, …) | `scripts/smack_labels.py` applies the firmware's own list (`/etc/smack-relabel-ro.sh`: 44+3+10 executables, three files, the "complete" mark) when the images are built — the same 59 labels the firmware's repair produced. First boot now: no repair, all applications under their labels |
| Observer shell had the default label `_` | could not read `/log_data`, application data or `/proc` entries of labelled processes (`onlycap` limits the override capability to `Privileged`) | the shell is started with the label `Privileged` |
| Files copied in with `tools/push.sh` inherited the shell's label | applications could not read them: a live-reloaded mod gave a white screen | `tools/push.sh` relabels what it unpacks to `_` |
| A changed image build silently invalidated existing unit state | corrupt file systems | `build_emmc.sh` moves old state to `run/stale/` |

Checked and fine as they were: the GL libraries, the Weston backend and customization files bound
from the kit disk (no label = `_`, like the files they replace); `can0` and `tools/can.sh`; the
microcontroller emulator; the kernel's `bringup-switch` patch (simply unused).

Remaining denials on a fresh UNECE boot, none caused by a missing piece of the VM as far as I can
tell: the system D-Bus daemon (label `_`) looking at `/proc/<pid>` of `App::usbautomount` and
`App::watchdogd`, and `pgrep`/`killall` run by applications skipping the observer shell's
processes (label `Privileged`; an artifact of the shell).

Verified in this state: boot to the home screen, the customization mechanism at boot and live,
an example customization including the CAN round trip with `CAN_TYPE=2`. The non-UNECE variant
(`UNECE=0`) still boots with its earlier state.

One difference that is left alone: `/etc/smack_setup.sh` labels a few device nodes at every boot
(`/dev/ttyS1` `System::micominterface`, `/dev/ttyS0` `System::bluetooth`, `/dev/ttyGPS`, …), but in
the VM they end up with the floor label `_` again.  Setting the label by hand works and stays, also
across device events — once `onlycap` is in force (end of the same script) nothing but a
`Privileged` process can change labels.  The likely cause is the short window before that, in which
the device manager's cold-plug pass still may reset labels: a race between two of the firmware's
own units, decided by boot timing.  Which way it goes on the hardware is unknown; the policy has
rules for both labels (`App::micommanager System::micominterface rwx` and `App::micommanager _
rwxa`), so the micom daemon works either way, and nothing was forced in the VM.

## The top bar, the map screen and the hardware keys (2026-11-16)

Question that started this: in a window the unit shows the navigation's split screen - black map
area, widget panel on the right - and no top bar with HOME / back.  Is an overlay missing?

No.  There is no system-wide bar in this firmware:

- `/app/share/Statusbar/lib/libStatusbar.so` is a plugin every application loads into its own
  process; it hands the host a QML component (`qml_eco3.0/main.qml`, 90 px high) that the host
  puts into its own window.  Whether it is visible is the host's decision.
- Applications tell each other what their front screen looks like with the broadcast D-Bus signal
  `NotifyScreenState(appId, plane, aw, statusbar)` (interface
  `com.lge.hkmc.avn.appfunc.appInterface`): `aw` = the right-hand widget panel is shown (split
  screen), `statusbar` = this screen carries a bar.  Nobody draws a bar for somebody else; popups
  use the flag for their own layout.  App ids seen: 10 standby clock, 11 home, 30 navigation map,
  32 navigation menu, 35 navigation loading.
- The navigation program (`AppNavi`, DLT id `ExSL`) has the same plugin in its front screen
  (`qrc:///PRM5/qml/FrontScreen.qml` inside the binary: a touch area, the widget panel, the status
  bar loader with `visible: ScreenObject.isShowStatusBar`), drawn by Qt Quick on top of the map,
  which the program paints underneath as an imported EGL image.  `isShowStatusBar()` is true only
  for screen layouts 2, 4, 5, 6; map scenes use layout 1 (full) or 3 (split).  So on the map it
  announces `ScreenId(1), AWShow(1), StatusbarShow(0)` - by design, on the car as well.  The map
  screen has its own on-map controls (clock, indicators, a menu button; its "home" button means
  "back to the car's position"), which belong to the program's own rendering and are therefore
  black in the VM together with the map (the parked problem above).

Confirmed in the VM: the NAV key brings up the navigation menu scene, and there the bar *is*
drawn (back, home, menu, clock) above still-black content.  That also narrows the map problem:
the navigation window and its Qt Quick layer are presented; what is missing is everything the
program renders itself.

On the car one leaves the map with the hardware keys.  Their codes were read from
ApplicationManager (`HWKeyInterface`, the table for a navigation unit - app argument `-sv` odd)
and are now names in `tools/hwkey.sh`:

| Key | Event | Code | Checked in the VM |
|---|---|---|---|
| RADIO, MEDIA, SEEK, TRACK | `8370` | `11` `12` `13` `14` | RADIO opens the radio |
| MAP, NAV | `8370` | `15` `16` | MAP shows the map, NAV the navigation menu |
| custom (star), SETUP, HOME | `8370` | `17` `18` `19` | SETUP opens the settings, HOME the home menu |
| tune up / down / push | `8370` | `1a` `1b` `1c` | not tried |
| BACK, MENU (console controller, not on the faceplate) | `8371` | `11` `31` | BACK is received (`centralControlPanelSlot ... nKeyType[401]`); no visible effect on the settings' first page |

Payload `8370`: `[code, status, origin]` with 1 = press, 2 = release, 3 = long press;
`8371`: `[code, status, 0]`.  ApplicationManager logs every key as
`[faceplateSlot] input[..], nKeyType[..]`.  Steering-wheel keys are `8373`, rear remote `8372`
(tables not tried).

## Groundwork: network, unit state, emulator control (2026-11-16/17)

A review of the tree (`docs/PLAN.md`, phase 0) found defects in the VM's own tooling.  How the
tools are used now is in the README; here is what was found.  The changes are covered by the
tests (`make test`); what was then run in a unit, and what was not, is at the end of this section
and in the progress log of `docs/PLAN.md`.

### The VM had a network card nobody asked for

`scripts/run_vm.sh` passed no network option.  QEMU then adds a card of its own on its user-mode
network, so in every run described above a NAT route to the host and beyond was there for the
firmware to use.  Nothing on the VM side uses a network (its channels are serial ports, virtio
disks and QMP).  The default is now `-nic none`; `NET=user` gives `-nic user,restrict=on`.

Seen on 2026-11-17, one boot each (fresh UNECE unit, about a minute after boot-complete): with
`NET=user` the unit has `eth0`, down, without an address, and no route - the firmware did not
configure the card in that time.  Without a card the interfaces are `lo`, `can0` and `sit0`, the
unit reaches the home screen as before, and `systemctl --failed` lists the same five units in both
cases (`carplay_iAP2`, `check-mount`, `iptables-manager`, `supplicantmanager`,
`systemd-modules-load`).  What the firmware did with the card in the earlier runs was not recorded.

### One microcontroller memory for four units

The eMMC state has four overlays (UNECE or not, with or without navigation), but the
microcontroller's memory - factory/user mode and language, see *Using it* - was one file per run
directory, `run/mcu_state.json`.  In terms of the VM's files that meant:

- a mode or language change in one variant changed what the microcontroller told the other three;
- `FRESH=1` on one variant deleted the memory of all of them;
- an overlay that was created without `FRESH=1` (the first start of a variant, or the start after
  `build_emmc.sh` had moved the overlays to `run/stale/`) kept the old memory: new eMMC state next
  to a microcontroller that still said "user mode".

The memory is now a file per overlay (`<overlay>.mcu.json`, passed to the emulator with
`--state`), and a new overlay starts without one.  Existing overlays get a copy of the shared file
on their first start, which is the state they in fact ran with.

The overlay itself was tied to its base image by nothing but `build_emmc.sh` moving the overlays
away at a rebuild (the last row of the table in *UNECE variant*): an overlay moved back, or an
image replaced by hand, started without complaint.  Each overlay now records the base it was
created on (`<overlay>.qcow2.base`: size and modification time of `build/emmc.img`, with
navigation also of `build/navi-stock.cow` and the content of `build/navi.base`), and a start on
another base is refused.  The record holds no hash of the content, so an image that was only
touched counts as another one.

### Emulator control commands that did nothing

- `reply <op> …` answered "ok" for `0201`, `0209` and `0266` and had no effect: the three computed
  replies were chosen before the overrides were looked at.
- `noreply <op>` removed the override and the rule, after which an Ask fell through to
  `default_ask` and was answered all the same.  The control socket had no way to leave a single
  Ask unanswered.
- `tools/mcuctl.sh` ended with status 0 whatever the emulator answered ("unknown command", "not
  connected").
- A `rules.json` that could not be parsed was reported on every pass of the main loop, ten times
  a second, and a `default_ask` that was not hex stopped the emulator at the first reply that
  used it.
- The reset through QMP had no timeout.  QEMU's monitor serves one client at a time, so while a
  tool held it (a long swipe of `tools/touch.py`) the emulator waited there and answered nothing
  on the UART.

Now an override is the whole payload for any request opcode, `silent` leaves one unanswered, and
each reply is logged and counted with how it was chosen (`override`, `dynamic`, `rule`,
`default_ask`, `echo`, `silent`, `none`).  `tools/mcuctl.sh placeholders` is the list of opcodes
the firmware asks and gets a placeholder for.  For unchanged rules the replies are the same as
before: the requests recorded in `run/mcu.log` and a sweep over every opcode
`0100`-`08ff` were replayed on the host through the committed and the new code, for CAN type 0
and 2, and gave the same reply frames (of the clock reply only the date bytes were compared).

### Observer shell

Established with the unit's busybox binary (`build/busybox`) on a pty on the host, started the
way `guest/init-initramfs.sh` starts it (without the chroot and the Smack label); the second
point was then confirmed in the unit (`SigIgn: 0000000000000006` for the channel's shell), the
others were not looked at there separately:

- The shell edits its own command lines, and a typed line is cut at about 1023 characters.
  `tools/vmsh.py` therefore sends a command as base64 in a here-document with short lines.
- The shell is a background job of the initramfs script and so starts with SIGINT ignored.
  busybox ash then takes Ctrl-C at its prompt as the end of its input and exits; the loop starts
  a new shell a second later.  So the tool never sends Ctrl-C: a command is ended by a timeout
  that runs in the unit.
- The loop opens the tty for the shell and gets it as controlling terminal, so the shell has job
  control.
- This busybox runs its own applets before it looks at `PATH`: `tar`, `dd`, `mount`, `ps` typed
  in the observer shell are busybox's, not the firmware's programs.  A command given with its
  path is the file at that path.

The old `tools/vmsh.py` printed the command's exit status on stderr and always ended with 0, and
typed the command at the prompt, where an `exit` or an open quote in it hit the channel's own
shell.

`tools/pull.sh` writes to the exchange disk from the unit: a 4096-byte block `VMPULL1 <token>
<archive bytes>`, then the tar archive(s) from offset 4096.  The host reads the image with
`O_DIRECT`, as QEMU writes it (`cache=none`), not through pages cached before the unit wrote.

### Build inputs

The downloaded tarballs are now checked against `config/sources.sha256`, whose values were taken
from what upstream publishes (the file names the place for each); the five tarballs in
`build/src-cache` match it.  Before, the Mesa-side downloads ran inside the
build container with `--no-check-certificate`, and any non-empty file in `build/src-cache` was
used as it was.  Still unverified in the builds: the apt packages (the `debian:9` container
installs from archive.debian.org with `--allow-unauthenticated` and `Check-Valid-Until=false`),
the pip packages (meson, ninja, mako: a version each, no hash) and the docker base images (tags,
not digests).

### What was run in a unit (2026-11-17)

In a test unit with a run directory of its own (`RUN=run/smoke`, fresh, UNECE=1, navigation
composed in), on the kernel image and kit disk built on 2026-11-16:

- Boot to boot-complete (`0191`) in 15-26 s, home screen drawn, no restart loop; a second boot
  after the firmware asked for a reset (`killall weston` -> `01aa` -> reset through QMP, boot
  number 1 -> 2 in the trace).  `scripts/smoke_test.sh` is this check as a script.
- Emulator: `reply 0209 01 00…` showed up on the wire as `8209 reply:override` at the home
  application's next request; `silent 0289` was counted (`silent=8`); `state`, `placeholders`,
  `unset`, the refusal of `8209` and of an unknown command with status 1.  The most frequent
  placeholder answers in one boot: `0289` AskCANMMCANMicomReq, `0203` AskSysVersion, `02ab`
  AskETCEcallStatus, `0211` AskVolumeInfo, `02a8` AskSocLevel.
- Observer shell: statuses 0, 1, 3 (`exit 3`) and 2 (syntax error) passed on, the channel usable
  after each; `--timeout 3 'sleep 30'` ended after 3.4 s with 124; `cat /dev/kmsg` ended by its
  timeout and nothing left running; a 6000-character command arrived intact.
- Files: `tools/push.sh` (label `_` on the copy), `tools/pull.sh` (a pushed file came back
  identical, `audit.log` with the size the unit reported, a missing path gave status 1),
  `tools/collect.sh` (16 MiB: 16 DLT files, audit log, launcher backtrace; the watchdog log did
  not exist in that unit).
- `tools/hwkey.sh home`, `tools/touch.py swipe`, `tools/shot.py`, `tools/can.sh send`, and a
  `vmcan dump` that saw the frames sent meanwhile.

Not run in a unit: the adoption of the existing state in `run/` (it is the owner's; `DRYRUN=1
./start.sh` shows the decision), the refusal on a changed base, `UNECE=0`, `tools/modlive.sh`,
`mcu/scan_events.py` and `tools/can.sh dump` beyond 40 s.

The two container builds were run afterwards with the verified sources: the kernel configuration
summary is unchanged, and every file on the rebuilt kit disk has the same hash as on the one
built on 2026-11-16 (`build/vmkit.manifest`), so the GL stack reproduces from these sources. The
smoke test passes on the rebuilt kernel and kit.

## Seeing what the unit does; first reply layouts (2026-11-17)

Everything here was done in test units with run directories of their own (`run/smoke`,
`run/probe`), two of them running side by side: the composed base image is shared read-only,
each run directory has its own overlay, emulator and sockets.

### What fills `/log_data`

Measured on an idle unit at the home screen, every four minutes for twenty minutes: the partition
grows by 48-49 KiB per second, all of it in `/log_data/dltlog` (the firmware's DLT offline trace,
files of 1 MB). 78 % of the messages come from the navigation application (DLT id `ExSL`); its
most frequent line reports the modem status, about 40 times a second - there is no modem here.

The trace is bounded by the firmware itself: its log daemon is configured (in
`/rw_data/dlt/dlt.conf`, on the unit's data partition) with `OfflineTraceMaxSize = 525000000` and
deletes its oldest files beyond that. The VM's log partition is 512 MiB (about 484 MiB usable), so
it is full before the daemon's own limit is reached: after roughly 2.3 hours from a new log
partition. Checked: with the limit set to 100000000 in a test unit, the daemon had deleted its 32
oldest files after the next start and kept 97 MB.

So the cause is the size the VM gave the partition, not the volume of the log. The remedy is a
partition larger than the limit (1024 MiB) the next time `build/emmc.img` is rebuilt; that edit
to `scripts/build_emmc.sh` moves existing unit state aside and is therefore not made on the side
(docs/PLAN.md, rule 5). Until then a unit that should run for long can be given a lower limit in
its own `/rw_data/dlt/dlt.conf`; that is a change to that unit's state and nothing the VM does by
itself. `tools/boothealth.py` shows the partition's use and who writes the log.

### A reply layout read from the consumers' own log lines (`0211`)

The applications log what they parse, so a reply layout can be found without reading their code:
answer the request with a pattern in which every byte has a different value, reset the unit, and
read which value each consumer reports. Done by hand for `0211` AskVolumeInfo (the request has no
payload; the consumers report a 64-byte reply), with byte i = i + 1 and, in a second boot,
byte i = 64 - i. Six one-byte fields followed the pattern both times:

| Byte | Read by | As |
|---|---|---|
| 0 | vehicle handler; navigation application | "Mode"; guide volume |
| 1 | vehicle handler | "nVolValue" |
| 25 | Bluetooth application | volume ("CDid::GetVolume … Value") |
| 34 | OSD application | "Volume mode" |
| 52 | OSD application | "Volume" |
| 55 | navigation application | effect volume |

Established is which byte each consumer reads. Not established: what a real microcontroller puts
there, what "mode" means, and why two consumers read byte 0 under different names. The emulator
keeps answering zeros for `0211`; with zeros the navigation application logs a volume data error
for both of its fields. Bit fields cannot be found with a byte pattern.

This is the method `mcu/probe_reply.py` automates for many opcodes in one boot.

### Boot info (`0201`): positions checked

The same two patterns as the 35-byte boot info, read from the applications' arguments (the
launcher passes the parsed values on, `ps` shows them) and from the home application's log line.
With a pattern as variant coding the home application restarts continuously; the values are
reported all the same.

| Bytes | Value | Seen as |
|---|---|---|
| 0 | booting type | home application's log |
| 2, bits 0-2 | buyer | `-by:` |
| 2, upper bits | eco type, passed on as the masked value (0x08 gives 8, 0x21 gives 32) | `-et:` |
| 3 | vehicle variant | `-vv:` |
| 4 | country | `-cv:` |
| 5-8 | system variant, 32 bits big-endian | `-sv:` |
| 12 | display type | `-dt:` |
| 26 | language | `-l:` |
| 29 | time format | home and clock applications' log |
| 34 | product number | `-pi:` |

Seen in one pattern boot only (inferred): byte 1 as "Power Status" and byte 27 as the eCall
status, both in the clock application's log. Not resolved: the bit fields behind "Modem", "AMP"
and "RearCareMode" in the home application's log, and where exactly the buyer bits end and the
eco bits begin (bit 3 belongs to the eco type; bits 4, 6 and 7 were not set alone).

Two earlier readings are corrected by this: the language the applications get is byte 26 (byte 9
is also set by the emulator, from the earlier VM's values, but nothing was seen to follow it),
and `-sv:` is four bytes, not the two low ones. The kernel parameter `micom.eco_type=3` and the
boot info's eco value 8 describe the same unit; how one maps to the other is not established.

### The firmware's log holds the complete wire traffic

The micom daemon logs what it writes to and reads from the UART (DLT context `MMUS`:
`WRITE Data( n ) …`, `READ Data( n ) …`). Compared for one boot of a test unit with the
emulator's trace, byte for byte:

- head unit to microcontroller: 3855 frames in the trace, 3855 `WRITE` lines, each line exactly
  one frame, the two byte streams identical;
- microcontroller to head unit: the `READ` lines hold the bytes in the pieces the daemon read
  them in (a line is seldom one frame), up to 353 bytes in a line, nothing cut; joined, they are
  the trace's stream except for two events the emulator sent before the daemon had opened the
  port.

So a log taken from a unit that ran in a car contains what that car's microcontroller answered:
the boot info, the ignition bits, the CAN type, every reply the emulator answers with a
placeholder. `mcu/import_dlt.py` reads such a log - the DLT files themselves or the text
`dlt-convert -a` prints - and lists the replies or writes the frames in the format of the
emulator's trace. Checked on 26 log files copied out of a test unit: 5170 and 733 frames, each
direction a run of the emulator's trace without a gap, no byte left over. Getting such a log out
of a car is the owner's decision (docs/PLAN.md, section 6); the log daemon's settings that make
the lines appear are the firmware's own (`/rw_data/dlt/dlt.conf`), not the VM's.

Two things about these log files that the tools had to learn:

- A reset through QEMU is a power cut for the unit: the last seconds of the log are not written,
  and the file that was open is cut off inside a message. The firmware's `dlt-convert` ends at
  such a file and prints nothing of the files named after it, so files are converted one per
  call (`tools/boothealth.py` did it in one call at first and then saw no line of a boot that
  followed a reset).
- The files of a boot are not named by it: a file started before a reset is continued after it.
  A boot's lines are told from older ones by their time stamps.

### The car side from the host: which ids, and a bridge

Which CAN ids the firmware listens to can be read from the kernel, without sending anything:
`/proc/net/can/rcvlist_fil` has one line per id and socket for the sockets that set a filter,
`rcvlist_all` one per socket that takes every frame (`tools/can.sh ids`). In a unit at the home
screen: with `CAN_TYPE=0` seven sockets take everything and seven have filters, for 111 different
ids (the largest lists hold 61 and 60); with `CAN_TYPE=2` eight take everything and the filters
name 207 ids. 22 ids are in both lists; `0x25D`, the answer of the one established round trip, is
only in the second. Which process owns which socket is not shown there and was not looked up.

The applications log what arrives: a frame sent to `can0` appears in the settings and home
applications' log lines (`debugCANFrame … CAN ID: 0x25d … Data: …`), followed by what they did
with it; the home application drops it with "ignored because IGN off". That is the observable a
signal scanner needs.

`can0` used to be reachable only through the observer shell (`vmcan send`, `vmcan dump`): one
command at a time, 40 s unless told otherwise. Now a relay in the unit (`vmcan bridge`, started
by the initramfs on `ttyS6` under the same Smack label as the observer shell) passes frames as
text lines to a socket of QEMU, and `tools/canbridge.py` on the host offers them to any number of
programs. Checked in a test unit: frames from the host arrive on `can0` and are counted as
matched by the firmware's filter sockets; frames sent inside the unit arrive on the host; the
relay answers the bridge's "?" three seconds after the port exists.

### A script edited while its unit runs

Found while adding the bridge: `start.sh` and `scripts/run_vm.sh` wait for QEMU for as long as
the unit runs, and a shell reads its script as it goes. Both files were edited while a test unit
ran; when its QEMU ended, the waiting shells read on at their old position in the changed files,
ran half a line as a command (`n: command not found`) and then the last line again - a second
QEMU on the same run directory, with the emulator of the first. Nothing was damaged; it would
have happened the same way after a `git pull` with a unit running. The three scripts that wait
for a unit (`start.sh`, `scripts/run_vm.sh`, `scripts/smoke_test.sh`) now stand in braces and are
read to the end before they run anything.

A branch switch has a second effect worth knowing: `git checkout` rewrites the files that differ
between the branches, and with new time stamps the Makefile's prerequisites look newer than what
was built from them (a kernel rebuild was demanded this way for six files whose content had not
changed). Moving a branch without checking it out (`git branch -f <name> <commit>`,
`git fetch . <from>:<to>`) avoids that.

### Car information (`029a`): the five flags

The reply to `029a` was all ones on the strength of a reading of the home application (ACC, IGN1
and IGN3 in byte 0). Answered with single bits, one boot each, the home application's own line
(`accStatus … ign1Status … ign3Status … parkingStatus … altStatus`) gives:

| Reply | Flag that turned true |
|---|---|
| byte 0 = `80` | ACC |
| byte 0 = `40` | IGN1 |
| byte 0 = `20` | ALT |
| byte 0 = `08` | parking |
| byte 1 = `40` | IGN3 |
| byte 0 = `10`, byte 0 = `07`, byte 1 = `bf`, bytes 2-11 = `ff` | none |

So the earlier reading was right about IGN1 only: `20` is ALT, `08` is parking, ACC is `80`, and
IGN3 is in byte 1. The reply the emulator sends (all ones) is unchanged and still turns all five
on. The clock and OSD applications log the same flags and agreed in every boot where they logged
them. Flags are words in the log, not numbers, so the byte patterns of `mcu/probe_reply.py`
do not find this kind of field; single bits do.

### Probing many replies at once

`mcu/probe_reply.py --placeholders --rounds 4` answered all 31 opcodes the emulator had only
placeholders for with patterns at once. The unit booted to boot-complete in every round (14-15 s)
and its applications logged numbers that followed 43 bytes of 13 replies in all four boots; the
tool's own estimate is one chance fit in about 8500 numbers that change by themselves, of which
there were about 10000. They are entered in `mcu/protocol.json` as inferred - a byte counts as
established there once its opcode has been probed alone. What came out, by request:

| Request | Bytes that are read | As what |
|---|---|---|
| `0206` | 0 | external amplifier version |
| `020a` | 0 | a support value of the navigation application |
| `0210` | 7-10, 13-16, 18, 26, 34, 35, 37, 38 | the sound settings, one byte each |
| `0211` | 0, 1, 25, 48, 55 (and 34, 52 when probed alone) | volumes |
| `0217` | 0, 1, 2, 4, 7-11, 13, 14 | what the amplifier supports, one byte per feature; 10 is the volume step |
| `0230`, `0297` | 0 | an RDS option; a radio-off value |
| `028c` | 0 | ADAS support value of the navigation application |
| `029d` | 0, 1 | clock type; the applications' argument `-pp:` |
| `02a7` | 1, 2, 4 | camera brightness, brightness at night, contrast |
| `02ab` | 0, 1 | eCall state |
| `02af` | 0 | "swap tune knob" state |

The first attempt lost two of its four rounds: the test unit's log partition was full (it had
booted some twenty times that morning), the firmware logged nothing, and the tool reported "no
log line of this boot". It now says why in that case, and `tools/logcap.sh` makes room.

### A CAN message, bit by bit

`tools/canscan.py bits 55b` in a test unit (`CAN_TYPE=0`), two passes over the 64 bits: every
one of the 131 slots could be placed by the application's own line for the frame it received,
and the lines that came in both passes with the same bit give, among others:

- byte 0 bit 6 (`40`): the home application's "VCMS ready" turns on, and it stores the value;
- byte 0 bits 5-3: a three-bit number the settings application logs as the charging inlet's
  auto-lock mode (values 4, 2, 1);
- byte 2 bits 3-0 and byte 3 bits 7-4: an eight-bit number logged as the charging inlet type
  (128 down to 1, so the most significant bit comes first);
- with every frame of this id the home application logs that it ignores the message while the
  ignition is off.

One pass alone attributes whatever the unit does by itself in that second to a bit (a clock
minute, a periodic search of the navigation): hence two passes in opposite order, and a quiet
stretch first. The names are the firmware's own, read from its log; nothing was looked up in a
signal database, and none is in the repository.

### Set and Ask pairs

The firmware tells the microcontroller settings with Set commands and reads them back with Ask
commands, often under the same low byte (`01a7` SetCameraBrightness / `02a7` AskCameraBrightness,
`019d` / `029d`, `01a5` / `02a5`, `01ad` / `02ad`; not always: `019e` SetRadioOffMode belongs to
`0297` AskRadioOffMode). A real microcontroller keeps what was set. The emulator can now do that
for pairs named under `store` in `mcu/rules.json`: the Set's payload is kept in the unit's
microcontroller memory and answers the Ask from then on (reply source `stored`).

No pair is entered, because for none is it established that the Ask's reply has the Set's
layout. What was seen:

- `01a7` is sent with seven bytes `05`, and the camera application reads brightness, brightness
  at night and contrast from bytes 1, 2 and 4 of `02a7`. With the reply set to seven times `05`
  it logs level 5 for all three. Equal bytes cannot show which Set byte belongs to which.
- `019d` is sent as `00 02` (or `00 03` in another unit), and of `029d` byte 0 is read as the
  clock type and byte 1 becomes the applications' argument `-pp:`. Paired for a trial, the unit
  came up with `-pp:2`. But `00 02` can as well mean "setting 0 has the value 2", which would
  belong in byte 0: two readings, one trial, no decision.

Settling a pair takes a Set with different values in different positions - a change made in the
unit's own settings screens - and the Ask probed alone.

### The car as a program; checkpoints

Three messages have named signals in `mcu/protocol.json` now (`0x133`, `0x138`, `0x55B`, nine
signals), all read off bit scans, and `tools/car.py` keeps them on the bus. Checked in a test
unit: with `charge_inlet_type=37 inlet_auto_lock_mode=5 datc_haptic_intensity=9` set, the
settings application logged 37, 5 and 9 for these signals with every frame.

The vehicle handler's CAN parser logs, for the messages it parses, the position of each signal
itself ("Message Index … Start Byte … Start Bit … Bit Size"). For those messages the layout can
be read from the log after sending the message once, without walking its bits; the scanner does
not use that yet.

A running unit can be saved and restored through QEMU's monitor (`snapshot-save` /
`snapshot-load` on the overlay's node; the exchange disk is left out, the kit disk is read-only):
3.9 to 7 s to save, 1.8 GiB of state, 4.8 s to load, after which a file created since was gone,
the uptime was the checkpoint's, and the emulator, the observer shell and the CAN bridge went on
working without a restart. The unit's clock is the checkpoint's after a load (28 s behind the
host in the trial, the time that had passed). `tools/checkpoint.sh` does it by tag.

## From the car's logs (2026-11-17)

The owner exported the logs of the unit in their car (engineering mode, "System Log Copy"): seven
sets from 2026-10-26 to 2026-10-29, 2.1 GB of `dltlog`, among them a software update on the 27th
and several drives. They are linked into the working tree as `carlogs/`, which git ignores, and
they stay there: such a log holds the car's VIN (event `834c`), serial numbers, positions and
phone data. What is written down here and in `mcu/protocol.json` is layouts, lengths, names and
state bits; the car's own values go into a local profile (`config/profiles/`, ignored as well).

`mcu/import_dlt.py` reads the microcontroller traffic from every set without a skipped byte:
44 boots, about 130 000 frames from the unit and 250 000 from the microcontroller.

### The power condition is asked for, and answered

The guess of the same day - the firmware asks with `014f` and wants `8340` - is what the car does:
every `014f [01]` is followed at once by an `8340`, and the microcontroller sends the event on its
own whenever a state changes. Two things were different from the emulator's first version. The
event has one byte, not two. And it carries more than IGN3; matched against the car status events
(`8390`, below) over all sets:

| Bit of `8340` | Follows | Samples |
|---|---|---|
| `01` | ACC | 54 of 54 |
| `02` | IGN1 | 65 of 65 |
| `20` | IGN3 | 40 of 40 |
| `04`, `08`, `10` | not resolved: `0c` or `14` are set while the car is on (`2f` / `37`, alternating every minute or two during a drive) | |
| `40` | not resolved: alone right after a boot the car started by itself | 6 |

What the car does, as `tools/carlog.py power` prints it: the unit is woken (power condition
`40`, `00`, then `20` with `IGN3 = 1`); the car is switched on (`22`, `2a`, `2b`, `2f` within nine
seconds: IGN1, an unresolved bit, ACC, another one); it is driven (`2f` and `37`); it is switched
off (`21`, `01`, `00` within half a second, with `IGN1 = 0`, `IGN3 = 0`, `ALT = 0`, `ACC = 0`
between them); about a minute later comes "CAN sleep", two more and the unit is asked to sleep.
While the car stood parked it woke the unit about once an hour for some thirteen minutes, with
IGN3 alone (`20`).

The emulator now sends one byte: `2f` with the ignition on, `00` with `IGNITION=0`. Checked in the
test unit: the EV screen opens with `2f`, the "vehicle must be switched on" popup comes with `00`.

### The car status event has names

The launcher logs each `8390 [type, value]` with a name (`eMicom_CarIF_Mode_...`). Matched with the
event that came just before each line:

| Type | Name | Type | Name |
|---|---|---|---|
| `00` | ACC | `0b` | Parking_Brake |
| `01` | IGN (IGN1) | `0c` | P_Position |
| `02` | ALT | `0f` | Rear_Gear |
| `03` | ILL | `11` | Door_Open |
| `05` | CamPower | `14` | IGN3 |
| `07` | AutoLight | `04`, `0d`, `0e`, `18`, `20` | seen, not named with certainty |

The car sends each on a change, once. The emulator's `[14 01]` every five seconds is not what a
microcontroller does; the firmware takes it all the same.

### Car information, and the same bits twice a second

The reply to `029a` has six bytes in the car, not twelve. Its first two bytes are states, and the
same two bytes are bytes 3 and 4 of an event the microcontroller sends every half second (`839a`,
16 bytes), which gave 48 297 samples to match against the named car states:

| Byte, bit | State | Checked |
|---|---|---|
| 0, `80` | ACC | in the VM by changing it, and in the car's log |
| 0, `40` | IGN1 | the same |
| 0, `20` | ALT | the same |
| 0, `10` | ILL | car's log, 15 511 samples |
| 0, `08` | parking | in the VM (the application's `parkingStatus`); set with the parking brake in the car |
| 0, `04` | rear camera on | car's log, 94 samples |
| 0, `02` | always set | car's log |
| 1, `40` | IGN3 | in the VM, and in the car's log |
| 1, `20` | a door is open | car's log, 11 433 samples |
| 1, `04` | selector in P | car's log, 15 388 samples |
| 1, `02` | reverse gear | car's log, 8 691 samples |

The five flags found in the VM by setting single bits ("Car information (`029a`): the five flags")
are confirmed bit for bit. Bit `01` of byte 0 and bit `10` of byte 1 change in the car without
following one named state; bytes 2 to 5 are not understood. The emulator's reply is now one the
car sent while switched on and parked (`eb 54 00 0f 08 15`), and its ACC, IGN1/ALT and IGN3 bits
follow the power condition, so that `IGNITION=0` or an `8340` sent by hand changes both - and
the IGN3 car status the emulator repeats (`8390 [14 ..]`) with them.

### Replies: every placeholder is the wrong length

The emulator answers an Ask it knows nothing about with 64 zero bytes. Of the 29 such requests of
a boot in the VM, the car's microcontroller answers 26, with 1 to 57 bytes; two it never answers
at all (`0289`, `028a`: 23 000 requests in the log, no reply - the content of a CAN message comes
back some other way); one the car's firmware did not send. The reply lengths of the car, for the
requests it answered:

| Request | Name | Bytes | Request | Name | Bytes |
|---|---|---|---|---|---|
| `0110` | SetAudioMainCHChange | 3 | `0280` | AskDTCReadRequest | 2 |
| `0112` | SetAudioMixingCHChange | 2 | `0283` | AskInfoFaultCodeStatus | 22 |
| `011a` | SetAudioClusterAnimationCtrl | 2 | `0285` | AskUSMMessageTimeout | 2 |
| `0201` | AskSysBootinfo | 35 | `028c` | AskNaviAppData | 8 |
| `0203` | AskSysVersion | 28 | `0290` | AskLCDSetInfoValue | 7 |
| `0204` | AskTuningVersion | 18 | `0296` | AskUSMSetting | 2 |
| `0206` | AskExternalSPDIFAMPVersion | 8 | `0297` | AskRadioOffMode | 1 |
| `0207` | AskPartNumberInfo | 13 | `029a` | AskEtcCarInformationRead | 6 |
| `0208` | AskSysUpmID | 2 | `029b` | AskEtcLcd2SensorSupportPwmControl | 8 |
| `0209` | AskFactoryModeInfo | 2 | `029d` | AskSettingInfoValue | 2 |
| `020a` | AskSysAutomaticBrightness | 1 | `029e` | AskEtcLcdThemaInfo | 1 |
| `020c` | AskDebuggingMode | 1 | `02a3` | AskCustomSetting | 4 |
| `0210` | AskSoundSetupInfo | 45 | `02a5` | AskScheduledUpdateInfo | 3 |
| `0211` | AskVolumeInfo | 57 | `02a7` | AskCameraBrightness | 8 |
| `0212` | AskAudioLastMemory | 8 | `02a8` | AskSocLevel | 3 |
| `0216` | AskAudioMuteInfo | 8 | `02ab` | AskETCEcallStatus | 2 |
| `0217` | AskAMPSupportInfo | 15 | `02ac` | AskSecureMode | 1 |
| `0220` | AskBroadcastingInfo | 20 | `02ad` | AskCameraSetting | 2 |
| `0230` | AskRDSOptionSetting | 1 | `02ae` | AskEtcAdmSettingValue | 2 |
| `0241` | AskTMUVRMGatherDataRequest | 1 | `02af` | AskVolumeTuneKeySwap | 1 |
| `0242` | AskTMUVCRMGatherDataRequest | 1 | `02b1` | AskTraceDate | 4 |
| `0248` | AskTMUVanHistory | 2 | `02c3` | AskNaviOutermostRegion | 1 |
| `0270` | AskAutotestWIPID | 15 |  |  |  |

The positions `mcu/probe_reply.py` found by answering with patterned 64-byte replies all lie
inside the real lengths (`0211`: up to byte 55 of 57, `0210`: 38 of 45, `0217`: 14 of 15), which
is what they should do if the applications read the reply by position. Factory mode (`0209`) has
two bytes, `[01 02]` or `[01 03]`; the emulator now sends two. The clock (`0266`) is
`[00, year - 1900, month, day, hour, minute, second]` in the car; the emulator's
`[01, year % 100, month + 1, ...]` gave the right date in the VM, and so does the car's form: sent
as `[00 7e 0b 11 0a 1e 00]`, it set the unit's clock to 2026-11-17 10:30. The firmware reads a year
below 100 one way and a year since 1900 the other; the emulator now sends what the car sends.

The values are not taken into `mcu/protocol.json`: several identify the unit (part number, a
production id, tuner state), and they describe one car's equipment. `tools/carlog.py profile`
writes them into a local file instead, and the emulator puts that file on top (`--car`).

### The boot info of a boot without ACC keeps the screen dark

The car's most frequent boot info, sent to a test unit, gave boot-complete and a black screen.
Sent with single bytes changed: byte 1 decides. With `03` the picture comes, with `02` it does not;
byte 0 (the booting type) makes no difference to that. In the car `02` comes with boots without
ACC - the unit woken by a door, by the charger, by telematics - and `03` with the car switched on;
bytes 13 and 14 are the car's states of that moment, as in `029a`. So the profile takes a boot info
from a boot with ACC, and says so when a log has none.

The same boot info says what the unit of this car is: CAN type 2 (the kernel module prints
"Generation3_High"; the applications use the `0x4A3`/`0x4F0` set of messages), UNECE 0, display
type 4. The VM's defaults (CAN type 0, UNECE 1, display type 3) describe another unit.
`eco` reads `0x88` where the applications were started with `-et:8`: bit 7 of byte 2 is not part
of it.

### A unit told what the car's unit was told

`tools/carlog.py profile carlogs/*/dltlog` writes `config/profiles/car.conf` (CAN type, UNECE,
display type, vehicle, country) and `car.json` (45 replies, 2 unanswered requests), and
`PROFILE=car ./start.sh` uses them. A new test unit started that way reached the home screen in
the car's language; of the placeholder answers of a boot two were left (`01a5`, `016e`, both
echoes of a Set). No failed unit more than before, no restart.

### A drive, played back

`tools/carlog.py session … --boot N` writes one boot as a recording: what the microcontroller sent
on its own, with times, and the CAN frames the home application logged (it logs the frames it
handles, with data: 57 ids in a drive of an hour, not the whole bus). `tools/carlog.py play`
sends the events through the emulator's control socket and the frames over the CAN bridge.
Two minutes of a drive were played into the profile's unit: 1 256 events and 755 frames; the home
application logged every frame as received (`debugCANFrame`), and a key the driver had pressed
opened the media source menu in the VM - key events are part of what a microcontroller sends, so
`--skip 8370,8373,8375` leaves the driver out.

Not reached in the replay: the battery level and the range; the home screen's EV tile showed
`---` (followed up below, "Range and battery").

### Range and battery (2026-11-18)

The home application logs the CAN frames it handles, and the value it takes from each, one line
after the other; the navigation does the same for the frames it reads itself. Pairing each value
line of the car's log with the frame logged just before it gave, without exception:

| Message | Byte | Value | Read by |
|---|---|---|---|
| `0x2B7` | 0 | range in km | home application (`setDTE`), navigation (`dteDistance`) |
| `0x2FC` | 7 | battery level in half percent | home application ("Battery level"), navigation (`dteBattery`) |
| `0x410` | 2 | state of charge in percent | home application (`slotICU_BS2SoC`) |
| `0x25C` | 4-5 | battery energy left / 2 in Wh, little-endian | navigation |

Each was sent to the car-profile unit (CAN type 2) with `tools/can.sh` and the application logged
the value. The range display is the navigation's decision: when the range changes it checks
range, battery and ignition (`checkSupportDTE`), and only with a battery level does it answer the
home application's question with "on" (`dbusSLot_ResDteButtonState 1`, `setIsActiveDTE true`).
With `0x2B7` alone it stays off; with `0x2FC` as well it turns on, and the EV screen's range bar
turns from blue to green. The battery percentage on the EV screen and the home tile still showed
`---`. Its QML (`qml_eco3.0/PHEV/components/common/ev/QHMI_EV_ECO3_MainScreenEnergyInfo.qml`)
shows `AppPHEVModel.display_Batlevel`, a property of its own, not the `batLevel` that `0x2FC`
sets (the home application logs `slot_xEV_SocDis batlevel: 75.5` and the page stays at `---`).
Tried without effect: `0x2FC` kept going while the page was open, `0x410`, `0x25C`, `0x2B7`, the
microcontroller's state-of-charge reply (`02a8`, the car's `4e 00 ff`), and the last value of every
frame the home application handled during a stretch of the car's drive.

Found in the home application's code (`objdump` of `/app/bin/AppHomeScreen`): the battery setter
stores the level and then computes `display_Batlevel`, which is the level only when the ignition
flags are set and the cluster's "range / battery display" flags (set by `slot_CLU_EVDTEDisp`,
logged as `sendVCUtoSSforDTE_SOC: d - s`) are not 0; otherwise it is -1, shown as `---`. In the
VM those flags were `0 - 0` from boot. Sending the last value of every frame of a whole recorded
drive set them (`1 - -1`), and the log showed which frame did it: `0x36` with byte 3 = 1, which
the home application takes as "VCU ready" (`setVcuReady 1`). With `0x36` and then the battery
level (`0x2FC`) the EV screen shows the percentage - 76 % for `98` - and the V2L button appears.
`vcu_ready` is a signal of `tools/car.py`. The replay could not get this far because the
recording holds only the frames the home application logs, not the ones the navigation reads.
`range_km`, `battery_level_x2` and `cluster_soc` are signals of `tools/car.py` now
(`mcu/protocol.json`).

### The black map, seen from the car's log

The navigation's and the window manager's log lines of a car session (1.6 h, three boots) were
compared with those of a VM unit by kind (numbers taken out). The window manager does nothing in
the car that it does not do in the VM: all 213 kinds of the VM's lines occur in the car's log.
The navigation shares 6 082 kinds; most of what only the car has belongs to driving. One
difference is about the map picture. In the car the navigation logs, when its screen first
comes up:

    justlee shareSurfaceInputCaps!
    justlee shareSurfaceConfigure : width[1920], height[720], stride[1920]
    FirstTime share surface is damaged!! (Screen : 1)

In the VM with the shipped kit disk it logs the first line in every boot and the other two in
none: the compositor never tells it the size and stride of the shared surface, and
`surfaceinfo name is null` follows (the cause described under "Navigation map"). With the
experimental kit disk of the parked software path all three lines come,
exactly as in the car - and the map is black all the same. So that experiment got the protocol
right as far as the navigation's log can tell, and what is still wrong lies after the configure
event: in what is drawn from the shared buffer, not in whether it is announced.

What follows the configure event was then compared as well: the graphics-related lines of the
navigation and every line of the window manager, from half a minute before the event to a
minute and a half after it, car against experimental kit, by two readers with a second one
checking each difference they claimed. Nothing in them separates the black map from the
visible one:

- The navigation does the same in both. Seven screens with the same sizes, the same off-screen
  buffers, and for each map screen (full 1920x720, split 1280x720, widget 836x720) the same
  chain: rendering starts, render and flush counts go up, "canvas did flush", "rendering
  finished", tiles loaded. No line in the VM says that rendering was stopped, skipped, hidden
  or ignored while the map screen is shown.
- The window manager does the same in both. The navigation's window (surface 3000) and its three
  hidden map surfaces (4900, 4902, 4903 - the same ids in the car) are created with the same
  sizes, put on the same layers and plane, made visible by the same requests with the same
  answers. Every message shape of the VM occurs in the car.
- The three share-surface lines come once, at the start, in both, right after the navigation
  "force renders an empty buffer"; neither log says anything about the shared surface after
  that. Whether later frames reach the navigation is therefore not in these logs - but the
  experiment's own log has it (above: imported every frame, with the picture).
- What does differ is the environment, not the behaviour: the car's compositor offers the
  globals `ias_crtc` and `ias_output` and no `zwp_linux_dmabuf_v1` - it is Intel's automotive
  variant with its own back end - where the VM's offers `zwp_linux_dmabuf_v1` and neither of
  the two; and one process (voice) moves a layer in the car that it does not move in the VM.
  The start differs too (the car started on the map screen, the VM on the home screen), which
  explains every difference in order and timing that was found.

So the logs are used up: by everything the navigation and the window manager write, the VM with
the experimental kit is doing what the car does. The fault is below what they log - in the draw
of the navigation's own frame from the texture it holds. The first thing to look at there is
cheap: whether that texture is complete for the filter the application samples it with (a
`GL_TEXTURE_2D` with one level and a mipmap filter gives black, opaque - which is what is seen),
then the sampler state and coordinates of that draw.

### Seen on the way

- The telematics application `TmsVcrmApp` aborts (signal 6 out of Qt;
  `/log_data/backtrace/TmsVcrmApp_backtrace.log`) about 40 s into a boot that starts with the car
  switched off (`IGNITION=0`, or the old default, when nothing reported the ignition), and is
  started again. Followed up on 2026-11-18: it cannot create its encryption key in the VM -
  `mainCrypto::isKeyExistInternal: key generate fail` on every try, where the car's log says
  "key is already exist" and "decryption success". With the car off it saves its last GPS offset,
  the encryption fails, and when it next loads the file it removes the unencrypted copy and
  aborts. Reproduced by booting a test unit with `IGNITION=0` (abort after 40 s); not by
  switching off while it runs, and not in 18 boots with the ignition on. Behind it is the
  firmware's `CryptoService`: it registers each client with the device `/dev/keystore` and keeps
  wrapped keys on partition 16 (`/mnt/cmstore`). `/dev/keystore` is a driver of the vendor kernel
  (Intel's key store, which wraps keys with a hardware seed); the VM's kernel has no such
  driver, so registration fails with ENOENT (`registerClient error -2`) and no key can be made -
  for every client, not only this application. A remedy is a stand-in for that driver, which is
  the owner's decision (`docs/PLAN.md`, section 6). With the default (ignition on) the abort does
  not happen.

### What else is in the logs, not yet used

- The log of the software update of 2026-10-27, the Smack audit log and the kernel log of the
  hardware are summed up in `docs/REAL-UNIT.md`; they hold more than is said there.
- About thirty events the emulator never sends (radio and traffic data, volume steps, fault codes,
  nine without a name), and the frames the unit sent to the car (`0400`).
