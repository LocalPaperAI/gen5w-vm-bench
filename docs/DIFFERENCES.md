# Where the VM differs from the stock unit

What a modification is developed and tested against here is the unit's own firmware running in a
virtual machine. This document collects, in one place, every way in which that is not the unit in
the car: what is replaced, what is added, what is missing, what behaves differently - and what
that means for a result obtained in the VM. The details and the evidence are in the documents
each row points to; this one is the list to check a result against.

Keep it current: a change that adds, removes or alters a difference updates this document in the
same commit (`docs/PLAN.md`, working rules).

Status words as in `mcu/protocol.json`: **established** - checked in the VM or against the car's
log; **inferred** - read from code or logs, not checked; **unknown**.

## What is the same

- **The firmware.** The root file system, the applications, their QML, the systemd units, the
  Smack rules and the init (`/lib/systemd/esinit`) are the unit's own, from the owner's firmware
  files, unmodified. The VM's changes are bind mounts made before the firmware's init starts
  (`guest/apply.sh`), visible at run time in `/proc/self/mountinfo`; nothing is written into the
  firmware's partitions by the VM.
- **The version.** The owner's car runs the same software release as the VM:
  `5W.XXX.S5W_L.001.001.260128` (its update log and its applications' logs; the VM's
  `/etc/version.txt` and logs) - established.
- **The application logic.** Launcher, home screen, settings, navigation, media, telematics and
  the rest run their own code and talk to each other over their own D-Bus, as in the car.

## Platform

| Area | Stock unit | VM | Consequence for a result | Where |
|---|---|---|---|---|
| Kernel | vendor kernel 4.1.27 for the unit's board (Intel Apollo Lake) | mainline Linux 6.1 with two small parameter modules (`micom`, `lge_board`) and four patches | vendor kernel modules are absent (`systemd-modules-load` fails); sysfs and driver details differ; anything that talks to vendor drivers is not tested | README deviations 1-4b, `kernel/` |
| Boot chain | bootloader, vendor kernel, its initramfs, verified as the unit does it | QEMU loads the kernel and a small initramfs that mounts the firmware root read-only and applies the bind mounts | nothing about boot verification, secure boot or the bootloader can be learned here | README deviation 5, `guest/init-initramfs.sh` |
| Storage | eMMC | a virtio disk named `mmcblk0` (QEMU's eMMC model is selectable but slow); the unit's writes go to an overlay per run directory | I/O timing differs; partition layout is the firmware's; the VM's `/log_data` is 512 MiB, smaller than the firmware's own log limit (it fills after about 2.5 h) | README deviation 3, "Known problems" |
| CPU and memory | the unit's Intel Apollo Lake SoC | 4 virtual cores of the host (KVM), 6 GiB | timing is not the unit's; see graphics | `config/unit.conf` |
| Graphics | Intel GPU, the firmware's Intel GL (i965) | software GL: Mesa 20.3 llvmpipe, bind-mounted over the Intel libraries, patched for 2x multisampling and for the compositor's buffer sharing | everything is drawn by the CPU: about 87 % of the four cores busy, frames take far longer; anything about frame rate, smoothness or GPU load is not representative. The navigation's map reaches its window as a copy per frame, opaque | README deviations 6, 6b; `mesa/`; NOTES "The map in the build" |
| Compositor | the firmware's Weston with Intel's automotive back end (`ias-backend.so`; offers `ias_crtc`, `ias_output`) | the firmware's own `drm-backend.so` bound in its place; `DRM=1` in the environment switches on its buffer sharing | screen layout, layers and surfaces behave as in the car by the logs (NOTES "The black map, seen from the car's log"), but the back end is another one: plane assignment, scan-out and the globals offered differ | README deviations 6b, 7 |
| Display | the unit's 1920x720 panel, with backlight and dimming through the microcontroller | one fixed 1920x720 mode of a virtio GPU; backlight requests go to the emulator and change nothing | brightness, day/night dimming of the panel itself are not seen | README deviation 4b |
| Touch and keys | touch panel; faceplate and steering-wheel keys through the microcontroller | QEMU's tablet as a single-touch screen; keys only when sent (`tools/hwkey.sh`: faceplate keys of `mcu/protocol.json`) | no multi-touch; steering-wheel and tune-knob keys are not all known | README deviation 4, `tools/hwkey.sh` |
| Audio | amplifier (the car reports an external amp), DSP, speakers | two dummy sound cards in the kernel, no output | nothing audible; audio routing and the amplifier's replies are not tested | README deviation 15 |
| Network | modem (telematics), Wi-Fi, Bluetooth | no network card unless `NET=user`; no radios | telematics, Bluelink, online services, OTA, Wi-Fi and Bluetooth do not work | README deviation 14 |

## Vehicle side

| Area | Stock unit | VM | Consequence | Where |
|---|---|---|---|---|
| Microcontroller | a real microcontroller on the UART: variant coding, power, keys, clock, CAN to the car | `mcu/mcu_emu.py`. Of a boot's requests about 30 are answered with made-up placeholders (64 zero bytes or an echo); with a car's profile (`PROFILE=car`) the car's real replies, which leaves two | applications act on made-up data where placeholders answer: values shown that come from the microcontroller (sound, brightness, settings read back) are not the car's unless a profile is used | `mcu/protocol.json`, README "Microcontroller emulator" |
| Power and ignition | power condition, car states and sleep requests follow the car | reported "switched on and parked" by default (power condition `2f`), `IGNITION=0` reports off; no sleep handshake, no wake-ups, no change while running unless sent by hand | anything that depends on power transitions (ACC off, sleep, wake by door or charger) is tested only as far as it is played by hand; the car's sequence is in `tools/carlog.py power` | NOTES "From the car's logs" |
| Car status | events on every change and a status twice a second | the car's own periodic status and a standing speed twice a second; car states at boot and when the power condition is changed by hand | lights, gear, doors, parking brake stay as in the template unless sent | `mcu/rules.json` |
| CAN | the car's buses; the unit reads `can0` and sends through the microcontroller | `can0` is a virtual interface with nothing on it unless sent (`tools/can.sh`, `tools/car.py`, `tools/carlog.py play`); what the unit sends ends in the emulator's log | values from the car (battery, range, climate, charging, ADAS) are absent unless sent; only the messages in `mcu/protocol.json` are known. Battery percentage and range show once "VCU ready" (`0x36`), battery level (`0x2FC`) and range (`0x2B7`) are sent - `tools/car.py` signals `vcu_ready`, `battery_level_x2`, `range_km`. The navigation's preconditioning for a route to a charger runs only while `0x25D` reports the conditioning mode on (the car sends it every 100 ms) | README deviations 10, 16; NOTES "Range and battery", "Preconditioning from the navigation" |
| GPS | the unit's receiver and dead reckoning (gyro, wheel ticks) | a fixed NMEA position (Rüsselsheim by default, `config/unit.conf`); no dead reckoning | the navigation does not move unless the feed is changed | README deviation 9 |
| Clock | the microcontroller's real-time clock | the host's clock in UTC, in the car's reply form | time zone and summer time come from the unit's settings as in the car | `mcu/protocol.json` 0266 |

## Hardware that is missing, and what fails for it

| Hardware | What happens in the VM | Status |
|---|---|---|
| Key store (`/dev/keystore`, a driver of the vendor kernel that wraps keys with a hardware seed; and its partition 16, `/mnt/cmstore`, an ext4 file system without a journal in the car, blank in the VM's image) | the firmware's `CryptoService` cannot register any client, so no application gets an encryption key ("key generate fail"); data that would be encrypted is not; `TmsVcrmApp` aborts and is restarted in boots that start with the car off. In the car the keys exist | established (NOTES "Seen on the way") |
| Apple authentication chip | `carplay_iAP2` fails; phone projection restarts every 10 s | established |
| Wi-Fi radio | `supplicantmanager` fails | established |
| Modem | no telematics, no online data ("Activate Bluelink ...") | established |
| Radio tuner (FM/DAB) | radio applications run without a tuner | inferred |
| Cameras | no camera picture | inferred |
| Vendor kernel modules | `systemd-modules-load` fails | established |
| (not examined) | `iptables-manager` fails (exit status 3) | cause unknown |
| (not hardware) | `check-mount` fails because a firmware script is not executable | established |

Replacing any of these with a stand-in is the owner's decision (`docs/PLAN.md`, section 6).

## Configuration of the unit

| Item | VM default | The owner's car | How to match |
|---|---|---|---|
| Vehicle network generation (CAN type) | 0 | 2 | `PROFILE=car ./start.sh` (`tools/carlog.py profile`) |
| UNECE variant | 1 (Smack enforcing, encrypted data) | 0 | the profile; `UNECE=0` |
| Display type, system variant, boot info | template values (`-dt:3`, `-sv:1299`) | `-dt:4`, `-sv:6259`, the car's boot info | the profile |
| Factory or user mode | a new unit starts in factory mode ("switch to user mode" on the home screen) | user mode | confirm the switch once in the unit (its popup then needs one restart) |
| Language, theme | as set in the unit | the car's | set in the unit's settings |

A result depends on these: the applications decide by CAN type which messages they use, and by
UNECE whether Smack enforces and the data partitions are encrypted. Test a modification on the
variant of the car it is meant for.

## Added inside the unit

These are in the VM and not in the car; a modification should not rely on them:

- an observer shell on an extra serial port, running as root under the Smack label `Privileged`;
- a CAN relay process (`vmcan bridge`) under the same label;
- a kernel log on another serial port, an exchange disk (`run/dev.img`);
- Smack labels put on the image at build time from the firmware's own list (the unit's updater
  labels what it installs);
- the bind mounts themselves, including a mod's files when `MODS=` is used.

## What this means for a modification

Representative in the VM:

- whether an application loads a changed QML file or resource, and what it then shows;
- what Smack allows the changed code (on the variant that matches the car);
- the applications' logic and their D-Bus traffic;
- what the unit asks of and tells the microcontroller, and which CAN messages it reads.

Not representative, to be checked otherwise:

- performance, frame rate, start-up time and anything timing-sensitive (software rendering, other
  storage);
- anything that uses the GPU, the vendor kernel, the boot chain or its verification;
- anything that needs the missing hardware above, or encryption;
- vehicle behaviour beyond the messages known and played by hand: the VM has no car model;
- how a change gets onto the unit: here files are bind-mounted over the read-only root; the real
  unit's root is read-only, and the launcher checks a signature for every application binary it
  starts (`docs/REAL-UNIT.md`).

Before trusting a result, check it against the rows above that the modification touches.
