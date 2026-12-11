# A customization on a real unit: what it would need, and what is not known

Written 2026-11-17 (plan item P5.6). This is an inventory, not a procedure: it says what the VM
shows about the obstacles between a customization that works here and the same change in a car,
and where the VM cannot answer. Nothing in it was tried on a real unit, and nothing in the
repository does anything to one. Statuses are the project's: **established** (seen in the
running firmware in the VM), **inferred** (read, or seen once), **unknown**.

## What a customization is here

In the VM a customization is a changed copy of one of the firmware's QML files, kept on the VM's
own kit disk and bind-mounted over the original before the firmware starts (`custom/README.md`).
The firmware's partitions are never written. Three things make that work, and each is a property
of the VM, not of the unit:

1. something runs as root before the firmware's init (the VM's initramfs);
2. there is a disk the firmware does not know (`/usr/src`, empty in the firmware);
3. nothing checks the files afterwards.

A real unit offers none of the first two as far as is known. The questions are therefore where a
changed file could live, what would put it in place at every boot, and what would notice.

## What the firmware shows

| Point | What was seen | Status |
|---|---|---|
| Root file system | `/` is the plain ext4 partition 3, mounted read-only. The firmware's own kernel command line (as found in its boot image, `config/unit.conf`) names it directly and carries no integrity parameter | established for the mount; that nothing verifies the partition before or below that is **unknown** - the unit's boot chain (its bootloader, the vendor kernel, an initramfs if there is one) does not run in the VM |
| Applications' QML | The applications load their QML from disk at start; a changed file is loaded without complaint, with enforcing Smack as well | established in the VM |
| Application binaries | The launcher checks a signature for every application it starts (its log: a check of the binary against a key and a signature file, both placed under `/tmp` at run time) | established that the check runs; what happens when it fails, and whether libraries and plugins are covered, was not tried |
| Mandatory access control | Smack is enforcing on a unit that falls under UNECE R155 (`optUNECE`); overriding it is restricted to the label `Privileged`. Files without a label count as the floor label and are readable by every application | established in the VM |
| Data partitions | `/rw_data` and `/log_data` are LUKS-encrypted on such a unit and writable; `/update` is writable and not encrypted; `/navi` is read-only | established |
| Ways in | No network login service runs after boot (no ssh, telnet or adb unit); there is a login prompt on the firmware's serial console; an engineering-mode application and a factory mode exist | established that they exist; what the console accepts and what engineering mode offers is **unknown** |
| Updates | The firmware has an update application, a navigation updater and updaters for the bootloader and another controller; `/update` has a directory for USB | established that they exist; the format of an update package, how it is signed and what it may replace were not examined |
| The microcontroller | Variant coding, ignition and much else come from the vehicle-side microcontroller; its images are in the update package and were not looked at (plan backlog) | unknown |

## What the logs of a real unit add (2026-11-17)

The owner exported the logs of the unit in their car through its engineering mode (they stay
outside the repository; `docs/NOTES.md`, "From the car's logs"). What they say about the points
above:

| Point | What the logs show | Status |
|---|---|---|
| Which variant | That unit is not a UNECE unit: its applications are started with `-un:0` and its engineering mode logs "UNECE Support is 0". The rows above about enforcing Smack and encrypted data partitions describe the other variant | read from the log |
| Mandatory access control | The audit log records Smack decisions all the same; one log set has 127 denials, every one the floor label `_` asked to execute a file of one of four labels (the USB automounter 82, the watchdog 41, the connection manager 3, the micom daemon 1). Whether they were enforced or only recorded is not in the log | read from the log |
| Ways in | The log export itself: engineering mode copies the system log, core dumps, GPS log and screenshots to a USB stick on a customer's unit | done by the owner |
| Updates | The log of a software update from USB (2026-10-27) names its steps: a check of platform and version of the package against the unit, the target partitions (root and applications, voice data, boot), the sources as "encrypt file" (root file system, data and GUI archives), an encrypted configuration file read at the start, md5 lists for the navigation data, then sub-updaters for the microcontroller, the modem and one more, progress, and a reboot. No line names a signature check, which does not show that there is none | read from the log |
| The microcontroller | It tells the kernel why the unit was started (ignition, a door unlocked over CAN, a telematics message, a software reset, a remote start), and the unit's variant in words (CAN generation, amplifier, camera, display). It wakes the unit while the car is parked and asks it to sleep again: "CAN sleep", then a sleep request the unit confirms. Its traffic with the head unit is in the log byte for byte | read from the log |
| Kernel | 4.1.27, started with the command line the firmware's boot image carries (`root=/dev/mmcblk0p3 ... init=/lib/systemd/esinit`) | read from the log |

None of this was checked by changing anything on the car's unit.

## What a customization would need

- **A place for the changed file.** The original lives on the read-only root partition. The
  alternatives are a writable partition (then something must make the applications read from
  there) or the root partition itself (then something must write it: the update path, or access
  to the storage).
- **Something that puts it in place at every boot,** if the file is not in its original place: a
  step that runs with enough privilege before the applications start. In the firmware that
  means a change to its init or its systemd units, which are on the root partition too.
- **Passing whatever checks the unit makes.** Known: the launcher's signature check of
  application binaries, which a QML-only change does not touch in the VM. Not known: verification
  of the root partition at boot, of update packages, and by the microcontroller.
- **A way to do the first write at all.** Not known for any of the ways in listed above.

## What the VM can answer, and what it cannot

It can answer what the firmware's userland does with a changed file: whether an application
loads it, what Smack allows it, what it can reach from inside the application (`docs/NOTES.md`,
"Applications, menus and the car"). It can show what an update package's installer does when run
inside the firmware, should that be looked at.

It cannot answer anything about the unit's boot chain, its storage as shipped (the VM builds its
own image from an extracted root), the microcontroller's part in start-up and reset, or the
hardware interfaces. The emulated microcontroller answers most requests with placeholders
(`mcu/protocol.json`), or - with a profile made from a car's log - with what that car's
microcontroller answered; what a real one does when the head unit misbehaves is not known.

## Why this stops at an inventory

The unit is part of a car: it sends CAN frames through the microcontroller and falls under a
type-approval regulation whose point is that its software is not changed outside the
manufacturer's process. A unit that does not boot, or boots and misreports, is not a problem the
VM can undo. The decision to go further - and with it the question of a stand-in for hardware
that is missing here - is the owner's (`docs/PLAN.md`, section 6).
