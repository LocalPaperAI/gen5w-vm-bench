# Development plan

Written 2026-11-16. This file is the single source for what is worked on next and why. It is kept
in the repository so that priorities do not drift between sessions: a change of priority is an
edit to this file, made in the same commit series as the work it affects.

## 1. How to use this document

- Work items have an id (`P0.3`), an acceptance check and a status. An item is **done** only when
  its acceptance check has been run and the result is written in the progress log (section 8).
  "Implemented, not yet checked in the VM" is its own status, not "done".
- Items are taken in phase order. Inside a phase the order in the table is the order of work
  unless an item is blocked; a blocked item gets a line in the progress log saying on what.
- New ideas go to the backlog (section 7) first. They move into a phase only with a reason
  written next to them.
- Findings about the firmware or the VM still go to `docs/NOTES.md`; this file only tracks work.

## 2. Working rules

1. **Commits are CloudPapi's only.** Author and committer are the repository's configured
   identity (`CloudPapi`); no co-author, tool or session trailers in commit messages. Check with
   `git log -1 --format='%an <%ae> | %cn <%ce>%n%B'` after each commit.
2. **Nothing is pushed** unless the owner asks for it.
3. **No vendor content** enters the repository: no firmware files, no generated catalogues of
   firmware names, no new screenshots (the existing ones are an open decision, section 6).
4. **The owner's unit state is not test material.** Anything automated runs with its own run
   directory (`RUN=run/<name>`), never with `FRESH=1` on the default one.
5. **Editing a file that the Makefile lists as a prerequisite has a price**, so such edits are
   batched and announced:

   | Edited file | Consequence at the next `make` / start |
   |---|---|
   | `scripts/build_emmc.sh`, `scripts/build_navi.sh`, `scripts/compose_emmc.sh`, `scripts/smack_labels.py` | `build/emmc.img` is rebuilt and the existing unit state is moved to `run/stale/` |
   | `kernel/*` | kernel rebuild (~8 min); until then `run_vm.sh` refuses to start (`STALE_KERNEL=1` overrides) |
   | `scripts/build_kernel.sh` | kernel rebuild (~8 min) |
   | `mesa/*`, `scripts/build_mesa.sh` | GL stack rebuild (~10 min), then the kit disk |
   | `guest/*`, `scripts/build_vmkit.sh`, `custom/*/*` | kit disk and initramfs rebuild (fast) |

   Two more things cost a rebuild without any content changing, or worse:
   - `git checkout` of another branch rewrites the files that differ and gives them new time
     stamps; prerequisites then look newer than what was built from them. Branches are moved
     without checking them out (`git branch -f`, `git fetch . <from>:<to>`), and work continues
     on a branch created from the current one.
   - Edits that wait for the next rebuild of `build/emmc.img` (each moves existing unit state
     aside, so they are made together, when the owner rebuilds anyway): `/log_data` from 512 to
     1024 MiB in `scripts/build_emmc.sh` (P1.6).

6. **The VM stays honest about what is established.** A reply layout, a CAN signal or a key code
   is marked established, inferred or placeholder; a placeholder is never presented as a value.
7. The project's own line holds for new work too: no firmware binary is patched, nothing is
   preloaded into its processes, every substitution is a visible bind mount.

- **Keep `docs/DIFFERENCES.md` current.** A change that adds, removes or alters a way in which the
  VM differs from the stock unit updates that document in the same commit: it is what a result
  obtained in the VM is checked against before it counts for the car.

## 3. Where the project stands

Working: the firmware boots through its own init to an interactive home screen, settings, radio
and the navigation menu, with enforcing Smack; customizations can be bound over QML files; one CAN
round trip (0x0C7 request, 0x25D answer) is established.

Limits that shape the plan:

- Of roughly 240 microcontroller opcodes, five replies are established (boot info, ignition bits,
  clock, factory/user mode, language). Every other Ask gets 64 zero bytes; 31 Set commands get an
  echo. Values shown in the UI are therefore mostly meaningless.
- Nothing lives on the CAN bus; one signal is known; the vehicle network generation a real car
  reports is not established.
- The navigation map is drawn since 2026-11-17 (`mesa/patch_share_surface.py`; it was black until
  then, for two causes one behind the other - `docs/NOTES.md`, "The map in the build").
- The tooling cannot report failure reliably (observer shell exit status, emulator control
  commands that are silently ignored), has no tests, and unit state is not tied to the images it
  was created on.

## 4. How the priorities were set

1. **Defects before features.** A tool that says "ok" and does nothing, or a state file that can
   be started on the wrong image, makes every later investigation unreliable.
2. **Observability before investigation.** The protocol work in phase 2 is only as fast as the
   loop "change a reply, see what the firmware did with it".
3. **Knowledge before simulation.** A car model or a panel built on placeholder layouts shows
   invented values. Layouts first, then the things that use them.
4. **Time-box what may be a dead end** (the map, hardware that is not there) and write the result
   down either way.

## 5. Phases and work items

Status values: `open`, `in progress`, `implemented` (not yet checked in the VM), `done`,
`blocked`, `dropped`.

### Phase 0 - make the ground reliable

| Id | Item | Status |
|---|---|---|
| P0.1 | Emulator control commands that work, and an emulator that can be tested | done |
| P0.2 | Observer shell reports failure and survives it | done |
| P0.3 | No network card unless asked for | done |
| P0.4 | Unit state tied to the images and to its own microcontroller memory | done |
| P0.5 | Verified build inputs | done |
| P0.6 | Documentation matches the tree | done |
| P0.7 | `make test` | done |

**P0.1 Emulator control.** In `mcu/mcu_emu.py`: control-socket overrides take effect for every
opcode (today the three dynamically answered ones - `0201`, `0209`, `0266` - ignore `reply` and
still answer "ok"); an opcode can be left unanswered on purpose (`silent`; today `noreply` falls
through to the default answer); a malformed `rules.json` is reported once, not ten times a second;
the reset path cannot block on the QMP socket; `tools/mcuctl.sh` exits non-zero when the emulator
is not reachable or rejects the command. The module becomes importable without side effects so it
can be driven by tests.
*Check:* unit tests for each point; in the VM, `mcuctl.sh reply 0209 00…` changes what the home
screen shows after an application restart, and a boot with unchanged rules sends byte-identical
replies to before.

**P0.2 Observer shell.** `tools/vmsh.py` exits with the guest command's status, 124 on timeout,
125 when the output markers are missing; `--timeout`; the command is run in a child shell so that
an `exit` or a syntax error in it cannot take the channel's shell with it. `tools/push.sh` fails
when the unpack fails; `tools/can.sh dump <seconds>` works beyond 40 s. Tools honour `RUN`
(`tools/touch.py`, `tools/shot.py`) and take the screen size from `config/unit.conf`.
*Check:* tests against a local shell on a socket; in the VM `tools/guest.sh false; echo $?`
prints 1, `tools/guest.sh 'exit 3'` prints 3 and the next command still works.

**P0.3 Network.** `scripts/run_vm.sh` passes no network option, so QEMU adds its default card with
user-mode networking: the firmware gets a NAT route to the host and beyond. Default becomes
`-nic none`; `NET=user` opts in to a restricted user network.
*Check:* `ls /sys/class/net` in the unit before and after; failed units and launcher restarts
compared for one boot each.

**P0.4 State identity.** Each overlay records the identity of the base image (and navigation
snapshot) it was created on; a start on a different base is refused with the reason
(`STALE_STATE=1` overrides). The microcontroller's memory is stored per overlay, so the four
variants (UNECE or not, with or without navigation) no longer share one file, and a new overlay
always starts with new microcontroller memory. Existing state is adopted, not invalidated.
Helpers are stopped through PID files in the run directory instead of a host-wide `pkill`.
`NORESET=0` / `NOREBOOT=0` mean "off". Done without touching the image build scripts (rule 5).
*Check:* existing overlays still start; a start with a touched base image is refused; `UNECE=0`
and `UNECE=1` keep separate factory/user mode.

**P0.5 Build inputs.** A sha256 per downloaded tarball in `config/sources.sha256`; downloads go to
a temporary name, are verified, then renamed; cached files are verified before use. The Mesa-side
downloads currently skip certificate checks, which stops mattering once the hash is checked.
*Check:* the fetch step passes on the existing cache and fails on a modified file; one kernel and
one GL rebuild with the new scripts.

**P0.6 Documentation.** The deviation lists mention everything the VM adds (the two software
sound cards in the kernel configuration are missing; the network default is new). Stale
statements in `docs/NOTES.md` are corrected in place (open items 3 and 5, "no SocketCAN
interface", "only `029a` is established"). Script names in usage lines match the files.
New switches and tools from P0.1-P0.5 are documented.

**P0.7 Tests.** `make test`: unit tests (Python standard library only) and a syntax check of every
shell and Python file. No firmware, no sudo, no VM.

### Phase 1 - see what the unit does

| Id | Item | Status |
|---|---|---|
| P1.1 | The emulator says how it chose each reply; a list of placeholder answers | done |
| P1.2 | Structured trace (one JSON line per frame) with boot markers | done |
| P1.3 | Files out of the unit (`tools/pull.sh`) and a log collector | done |
| P1.4 | Boot-to-home smoke test with its own run directory | done |
| P1.5 | Boot health report from the firmware's own records | done |
| P1.6 | What fills `/log_data` | done (the remedy waits for an image rebuild, rule 5) |

**P1.1** Reply selection returns the source (`override`, `dynamic`, `rule`, `default_ask`, `echo`,
`silent`, `none`); it is logged with the reply and counted in `stats`; a `placeholders` command
lists the opcodes answered by `default_ask` or `echo` with counts. This is the ranked work list
for phase 2. *Check:* unit tests; after one boot the list is non-empty and plausible.

**P1.2** `run/mcu.trace.jsonl`: wall-clock time, boot number, direction, opcode, name, payload,
reply source. A marker on every connection and reset. The text log stays as it is for people.

**P1.3** `tools/pull.sh <path-in-unit>… <host-dir>` through the exchange disk;
`tools/collect.sh` bundles the DLT logs, the Smack audit log, the launcher's backtrace file, the
watchdog log and the host-side logs into one dated directory under `run/`.

**P1.4** One script: start a unit headless in `run/smoke`, wait for the launcher's boot-complete
message (`0191`) without a restart-loop line, press HOME, take a screenshot, check the display
mode and the bound-library line, stop the unit. Exit status says pass or fail. It is the
acceptance check for most later items.

**P1.5** `tools/boothealth.sh`: time to boot-complete, application restarts and `[TIMEOUT]` lines,
failed units, Smack denials, placeholder answers - one screen of numbers per boot, with a saved
baseline to compare against.

**P1.6** With P1.3: measure growth per directory under `/log_data` over a long run; decide between
a larger partition and removing a flood the VM causes. Outcome goes to the known-problems list.

### Phase 2 - establish the microcontroller protocol

| Id | Item | Status |
|---|---|---|
| P2.1 | One reply layout established by hand, to prove the method | done |
| P2.2 | One knowledge base for opcodes, events, keys and CAN signals | done |
| P2.3 | Probing harness for reply layouts | done |
| P2.4 | Boot-info codec | done (a check against `config/unit.conf` instead of one generating profile) |
| P2.5 | Non-volatile store for Set/Ask pairs | implemented; no pair entered: none is established |
| P2.6 | Can the firmware's own log replace a wire capture? | done: yes; `mcu/import_dlt.py` |

**P2.1** Pick `0211` (volume) or `0290` (display settings): set a reply with one bit walking,
restart the consuming application, read its log lines. Gate for P2.3: if the applications do not
log what they parse, the harness needs another observable (screenshots, D-Bus signals) and is
designed for that instead.

**P2.2** `mcu/protocol.json` (name open): per item a status (established / inferred /
placeholder), field layout, consumer, evidence. The emulator reads its layouts from it; the
underscore notes in `rules.json`, the docstrings in `mcu_emu.py` and the key table in
`tools/hwkey.sh` move there. A generated reference page stays out of the repository if it would
carry firmware-derived names beyond what is already tracked.

**P2.3** `mcu/probe_reply.py`, the reply-side sibling of `mcu/scan_events.py`. Budget: an
application can be restarted about ten times per boot, so a probe run is planned per boot (or uses
checkpoints from phase 5 if those exist by then).

**P2.4** `tools/bootinfo.py`: decode and encode the 35 bytes. Six positions were inferred from the
launcher's arguments when this was written (`-et` byte 2, `-vv` byte 3, `-cv` byte 4, `-sv`
bytes 7-8, `-l` byte 9, `-dt` byte 12); each is confirmed by changing one byte per boot. The
kernel parameters in `config/unit.conf` and the boot info are then generated from one profile.
(Outcome, see the progress log: `-l` is byte 26 and `-sv` bytes 5-8; the positions are in
`mcu/protocol.json` and `tools/bootinfo.py`.)

**P2.5** Set commands are remembered and returned by the matching Ask, per pair and only once the
pair's layouts are established in P2.2/P2.3.

**P2.6** Compare the micom daemon's own DLT lines for one boot with `run/mcu.log` frame by frame.
If they are complete, a log taken from a real unit can settle the guessed values (boot info, CAN
type, ignition bits) without a wire tap, and an importer is worth writing. If they are truncated,
the item is closed with that finding.

### Phase 3 - the car side

| Id | Item | Status |
|---|---|---|
| P3.1 | Which CAN ids the firmware listens to (read-only, per `CAN_TYPE`) | done |
| P3.2 | Persistent CAN bridge between `can0` and the host | done |
| P3.3 | Signal scanner on the bridge | done |
| P3.4 | Car model and scenarios | done (nine signals of three messages) |
| P3.5 | Local panel that plays the car | done (run against a unit over HTTP; not opened in a browser) |

P3.2 needs a guest-side relay and a serial port, so it costs a kit rebuild (rule 5). P3.4 and
P3.5 start only when P3.3 has produced more than the one known signal; the request frame for the
known round trip is identical for on and off in this firmware build, so that pair cannot serve as
a closed loop.

### Phase 4 - the navigation map (time-boxed: two days)

| Id | Item | Status |
|---|---|---|
| P4.1 | Read-only: is `DRM` set in the compositor's environment, which renderer does it start | done: not set; GL renderer on llvmpipe |
| P4.2 | Spike: GL stack with a GPU-backed virtio path, judged on "stock compositor and home screen come up" | done: they come up (with `DRM=1`); the map screen is black as a whole |
| P4.3 | If P4.2 fails: finish the open step on `navi-share-wip` (is the imported image black, or is the screen window not presented) | done: neither; the application's own frame is black there. The map is still black. Later the same day the cause of that was found and the map drawn in the experiment (texture incomplete for its default filter; see the progress log); in the build since that evening |

The result is written to `docs/NOTES.md` whichever way it goes.

### Phase 5 - working speed and use

| Id | Item | Status |
|---|---|---|
| P5.1 | Named unit states (overlay + microcontroller memory + configuration), built on P0.4 | done: `tools/unitstate.sh` |
| P5.2 | Checkpoints: can a booted unit be saved and restored through QMP | done: yes; `tools/checkpoint.sh` |
| P5.3 | Setting tracer ("what does this button do"), built on P1.2/P1.3 | done: `tools/whatdid.py` |
| P5.4 | Mod kit: helper library with anchored edits, example mods without vendor QML | done |
| P5.5 | Fault scenarios from the causes `docs/NOTES.md` already explains | done: `tools/fault.sh` |
| P5.6 | Written investigation: what a customization would need on a real unit, and what is unknown | done: `docs/REAL-UNIT.md` |

### Phase 6 - from the car's logs

The owner's car logs are linked as `carlogs/` (ignored). Rule for this phase: the logs and the
car's own values stay local (`config/profiles/`, ignored); the repository gets tools, layouts,
lengths and names - no payload that carries an identifier of the car (VIN, serial numbers,
positions, phone data, station names).

| Id | Item | Status |
|---|---|---|
| P6.1 | Make the VM this car: CAN type, UNECE, display type and the car's own boot info, as a local profile | done: `tools/carlog.py profile`, `PROFILE=car ./start.sh`; a new test unit reaches the home screen with it. The defaults are unchanged |
| P6.2 | Replace placeholder replies with the car's real ones; see what the unit does with them | done as a local profile: 45 real replies and 2 unanswered requests leave 2 placeholder answers in a boot. Not put into `mcu/protocol.json` (identifiers, one car's equipment); `029a` and the length of `0209` are |
| P6.3 | The real power sequence: what the power condition event and the car status events carry, and the emulator's ignition made of real values | done: one byte, ACC/IGN1/IGN3 bits, `tools/carlog.py power`; the emulator sends `2f` / `00` and the car information follows. Four bits of the event are not resolved |
| P6.4 | Replay a recorded session: microcontroller events at their times, CAN frames over the bridge | done: `tools/carlog.py session` and `play`; events and frames arrive, a recorded key press acts. The battery level does not show: open |
| P6.5 | Name what the logs name: status types, power condition bits, CAN signals, reply lengths - into `mcu/protocol.json` | done for status types, power condition bits, car information bits, reply lengths, boot info power status. Not done: CAN signal names from the vehicle handler's lines |
| P6.6 | The black map: compare the navigation's log in the car with the VM's | done: the shipped kit lacks the share surface's configure event the car has; the experimental kit gets it and is black all the same - what is wrong lies after it |
| P6.7 | `docs/REAL-UNIT.md`: what the update log and the audit log answer | done: a table of what the logs show (variant, audit, update steps, microcontroller, kernel) |

## 6. Decisions that are the owner's

| Decision | Why it is not made here |
|---|---|
| Licence(s) for the repository | Only the two kernel modules carry a licence tag (GPL-2.0); everything else has none |
| The six screenshots in `docs/img/` and the firmware QML quoted in `docs/NOTES.md` | They are the vendor's UI and text, in a repository whose claim is that it ships no vendor material |
| Provenance note for `mcu/opcodes.json` | The names come from a third-party table whose licence is not recorded |
| Taking a log or capture from the real car | Done by the owner (2026-11-17): the logs are linked as `carlogs/`, which is ignored - they hold personal data and stay outside the repository. What is taken over from them is still to be decided, and to be screened for identifiers first |
| Whether a stand-in for missing hardware (authentication chip, tuner, camera, the key store `/dev/keystore`) is acceptable | The project's line so far is "no stubbed app"; investigation only until decided |

## 7. Backlog (not scheduled)

Each of these starts with a read-only look in the running unit, and is promoted into a phase only
with a reason.

- Power and ignition lifecycle in the emulator (sleep handshake, heartbeat watchdog). First: test
  whether the stuck "switching to user mode" popup is a missing microcontroller reaction to `0105`.
- Vehicle profiles for other models and brands, once P2.4 exists.
- GPS route playback and a control socket for the feed. First: establish that the firmware
  accepts the fix at all (restart the feed with another position and read the location log).
- One clock for the emulator, the GPS feed and QEMU; the real layout of the clock reply (the
  month + 1 workaround says the established layout covers one code path only).
- Audio output; Bluetooth on `ttyS0` (first: is the daemon running, can it open the port under
  enforcing Smack); USB media hot-plug; simulated radio tuner; rear camera path; display state
  (backlight, day/night).
- Steering-wheel, rear-remote and tune-knob key tables; multi-touch.
- A catalogue of the applications' D-Bus signals; UI atlas per language; drive replay.
- Unprivileged runtime (QEMU and tools without `sudo`), several units side by side, VNC display.
- Static look at the microcontroller images in the update package: inventory only, stop if they
  are not plain.

### Follow-ups from phase 0 (small, not scheduled)

- `tools/shot.py` prints "saved" when QMP returns an error and raises a traceback when the socket
  is missing (`tools/touch.py` was fixed on 2026-11-17); with `GPU=gl` it cannot take a picture at
  all, and `LayerManagerControl dump screen` in the unit can.
- A running observer-shell command cannot be interrupted from the host (the shell starts with
  SIGINT ignored); fixable in `guest/init-initramfs.sh` at the next batched kit rebuild.
- `wget` and `ca-certificates` are still installed in the build containers although nothing is
  downloaded there any more; apt, pip and the container base images remain unpinned.
- `make clean` and `make distclean` are not guarded against a running unit.
- `STALE_STATE=1` overrides once; there is no switch to accept a changed base for good (removing
  the record does it).
- `tools/collect.sh` ends with status 0 when the unit is not reachable.
- There is no command that stops a unit; the smoke test does it through QMP by itself.
- Protocol: probe each of the 13 opcodes of the 2026-11-17 run alone (three rounds each) to turn
  their inferred bytes into established ones; `0290`, `0203`, `0289` and 15 others gave nothing
  in that run - their consumers may log flags or nothing.
- CAN: `tools/canscan.py who` over all listened ids, then `bits` for the ids that are logged;
  the results belong in `mcu/protocol.json` ("can") once it has a place for signals.
- Which process owns which CAN socket (`tools/can.sh ids` lists sockets, not programs).
- Boot info: the bit fields behind "Modem", "AMP" and "RearCareMode", and bytes 1 and 27, which
  were seen in one pattern only.
- The reason for `SND_DUMMY` / `SND_ALOOP` in the kernel configuration: record it or drop them at
  the next kernel rebuild.

### Follow-ups from phase 6 (not scheduled)

- `TmsVcrmApp` aborts in boots that start with the car off: the vendor kernel's `/dev/keystore`
  is missing, so no key can be created (a remedy needs a stand-in for it - section 6).
- The unresolved bits: `04`, `08`, `10`, `40` of the power condition; bit `01` of byte 0 and
  bit `10` of byte 1 of the car information; bytes 2 to 5 of it; the 14 other bytes of `839a`.
- CAN signal names: the vehicle handler logs message names and start byte, bit and size.
- The map: the imported picture is a copy per frame and opaque; the import opens `/dev/dri/card0`
  by name (`docs/NOTES.md`, "The map in the build").
- `tools/carlog.py profile` reads every set again (50 s for 2 GB); no cache.

## 8. Progress log

Newest first. One line per event: date, item, what was done, how it was checked.

- 2026-11-18 - battery preconditioning: the navigation sends the start of preconditioning itself
  (0x0C7 bytes 3-4 = `40 03` and 0x4ED, the frames an outside project injects to start it) for a
  route to a fast charger, once 0x25D reports the conditioning mode on. Checked in a unit with
  the owner's car profile: the navigation's log and the frames in `run/mcu.log`. What the car
  does with them is not established (`docs/NOTES.md`, "Preconditioning from the navigation").
- 2026-11-18 - `TmsVcrmApp` / key store: a stand-in for `/dev/keystore` was started (deriving the
  driver's interface from the firmware's `CryptoService`, a kernel driver from that). The
  derivation step was stopped by a safety check before it delivered; the stand-in was not built
  or committed, and nothing of it is in the tree. Also found: the key store's partition 16
  (`/mnt/cmstore`) is an ext4 file system without a journal in the car and blank in the VM's
  image (`docs/DIFFERENCES.md`). The item stays open for the owner's decision (section 6).
- 2026-11-18 - battery percentage shown. The home application shows it only when the cluster's
  display flags are set, and those follow "VCU ready" (`0x36`, byte 3 = 1), found by sending a
  whole drive's last frames and reading which one changed them, then confirmed in the code
  (`objdump` of the home application). With `0x36` and `0x2FC` the EV screen shows 76 %.
  `TmsVcrmApp`: the firmware's `CryptoService` needs the vendor kernel's `/dev/keystore`, which
  the VM lacks; left for the owner's decision.
- 2026-11-18 - `docs/DIFFERENCES.md`: every way the VM differs from the stock unit in one place
  (platform, vehicle side, missing hardware, configuration, additions inside the unit) and what
  that means for a modification; a working rule keeps it current. Established on the way: the
  owner's car runs the same software release as the VM (`S5W_L.001.001.260128`).
- 2026-11-18 - follow-up "TmsVcrmApp aborts": reproduced by booting a test unit with
  `IGNITION=0` (abort 40 s in), not with the ignition on (18 boots) and not by switching off while
  it runs. Cause: the application cannot generate its encryption key in the VM ("key generate
  fail"; the car's log has "key is already exist", "decryption success"), its save on ACC off
  fails and the next load ends in the abort. Not fixed: it needs a stand-in for the key store,
  which is the owner's decision.
- 2026-11-18 - follow-up "battery level": what turns the range display on. Four CAN messages of
  CAN type 2 found in the car's log by pairing each logged value with the frame logged before it
  (range `0x2B7`, battery level `0x2FC`, state of charge `0x410`, battery energy `0x25C`), each
  checked by sending it to the car-profile unit. The navigation turns the range display on when
  the range changes and it has a battery level: done in the unit, the EV screen's range bar turns
  green. The percentage itself stays `---`; its source is not found. Three of them are named
  signals of `tools/car.py` now.
- 2026-11-18 - follow-ups of phase 6, the first two. The smoke test now waits 60 s after
  boot-complete (`SMOKE_SETTLE`) and fails on any reset the firmware asks for in that time, and
  its picture check wants content as well (`tools/shot.py` prints `content=`: the share of pixels
  clearly unlike the picture's most frequent colour - a plain loading screen is 0 %, the home
  screen 5 %, a map 10-20 %); checked by crashing the compositor 30 s after boot-complete during
  a run: FAILED, as it should. The emulator does what the car does: periodic status (`839a`, the
  car's payload with its states written from the power condition) and speed (`8393`, standing)
  every 0.5 s; the car states (ACC, IGN1, ALT, IGN3) once at the first `014f` of a boot and again
  when a power condition sent by hand changes them, instead of IGN3 every 5 s; boot-info byte 9
  is no longer the language. Checked in a unit: smoke test passes, ignition off by hand is logged
  as "IGN OFF" by eight applications and the EV screen refuses, on again opens it.
- 2026-11-17 - the map is in the build (owner's word). `mesa/patch_share_surface.py`: the
  experiment's two patches as one without diagnostics (written by one agent, reviewed and
  corrected by a second), with the texture's level put back when the texture gets other
  contents. `scripts/run_vm.sh` puts `DRM=1` into the firmware's environment by default,
  `MAP_SHARE=0` leaves it out. First build: map drawn, but with the switch off the compositor
  exited at every boot (restart loop) - the patch's compositor part is now tied to that switch.
  Second build, in test units: default, `UNECE=0`, the car's profile and the windowed unit pass
  the smoke test and draw the map; `MAP_SHARE=0` passes it with a black map and no reset;
  boot-complete 13.3 s against 14.1 s; CPU use the same as with the previous kit. The kit disk
  was rebuilt (`scripts/build_mesa.sh`, `scripts/build_vmkit.sh`, not `make`, which would also
  run the owner's mods); the previous one is in `build/prev-3/`. `tests/test_mesa_patches.py`
  applies the patches to the cached source.
- 2026-11-17 - the map is drawn, in the experiment. The patched renderer was read for how a
  texture with the picture can be drawn black, a logging-only patch for the draw was written
  and reviewed (three agents in sequence), the experimental kit rebuilt with it and run: the
  navigation leaves the texture's default mipmap filter, an image is one level, Mesa calls the
  texture incomplete and samples its opaque black fallback - the log line says so in words.
  One line more (`patch_share_surface_sw2_one_level.py`: the texture's highest level becomes
  its base level at the bind), rebuilt, run: the map screen shows the map, zoom and drag change
  it, the home screen has it as background, smoke test passes, no reset, no new failed unit.
  The shipped kit is unchanged. Patches and log patch are in `docs/experiments/navi-map/`.
- 2026-11-17 - the map, what follows the configure event: the navigation's graphics lines and
  all window manager lines of a car session and of a VM run with the experimental kit, compared
  from 30 s before to 90 s after the event (own pass, then two independent readers, each claimed
  difference checked by a third). No difference in behaviour: same screens and sizes, same
  render, flush and finished chain per map screen, same surfaces, layers and visibility
  requests. Differences only in the environment (the car's compositor is Intel's automotive
  variant) and in the start screen. The map is black in the VM all the same (`docs/NOTES.md`,
  "The black map, seen from the car's log").
- 2026-11-17 - phase 6 gone over by two reviewers, each finding checked by a second reader: 16
  confirmed, all taken up. `tools/carlog.py`: times inside a boot are the uptime (a clock set
  back no longer reorders a recording, events from before the clock was set are kept); it reads
  what the CAN bus sends back while playing (the bridge dropped a player that did not, once 280
  lines waited); frames of more than 8 bytes, a bad line in `can.log`, a boot info of another
  length, options a command does not take and a control socket that belongs to root are said as
  what they are. Emulator: the repeated IGN3 car status now follows the ignition (with
  `IGNITION=0` it was still told "on" every 5 s); `MCU_CAR` given with a profile wins. Texts of
  `mcu/protocol.json` that the change had left behind corrected; `eco` in the boot info is bits
  3 to 6. And the clock: the car's form of the reply (`00`, year - 1900, calendar month) sets
  the right date in the VM (checked: 2026-11-17 10:30), so the emulator sends that now.
- 2026-11-17 - phase 6. `tools/carlog.py` (profile, power, sessions, session, play) with tests;
  emulator: `--car FILE` (a car's replies on top, unanswered requests), power condition as one
  byte (`2f` on, `00` off, always answered), car information (`029a`, now the car's six bytes)
  following it, factory mode in two bytes; `PROFILE=<name>` in `config/unit.conf`; the panel and
  the ignition fault send the one-byte event. Checked in units: the default unit boots as before
  (13.2 s to boot-complete against 14.1 s in the baseline) and opens the EV screen with `2f`,
  refuses it with `00`; a new unit with the car's profile (CAN type 2, UNECE 0, display type 4,
  45 replies) reaches the home screen with 2 placeholder answers left and sends the car's set of
  CAN ids; the car's frequent boot info leaves the screen dark, and byte 1 (02 or 03) decides
  that; 130 s of a drive were played into that unit. `make test`: 723 tests.
  Found on the way: `TmsVcrmApp` aborts once per boot in the long-used test unit since ignition
  was first reported there (docs/NOTES.md, "Seen on the way").
- 2026-11-17 - logs from the owner's car are available as `carlogs/` (a link, ignored by git).
  First look with `mcu/import_dlt.py`, nothing taken over yet: seven log sets, 44 boots,
  no bytes skipped. The real microcontroller answers each `014f` at once with `8340`, as the
  emulator now does, but with one byte, not two, and with more bits than the one known. Real
  replies exist for 26 of the 29 requests the emulator answers with placeholder zeros, all
  shorter than the 64 bytes it sends; `029a` has 6 bytes, not 12. The car reports CAN type 2, no UNECE, display
  type 4 - not the VM's defaults. The replies contain identifiers of the car (its VIN among
  them): nothing goes into the repository unscreened.
- 2026-11-17 - ignition on by default (owner's decision, after the EV screen refused to open with
  "the vehicle must be switched on"): the emulator answers the firmware's power condition request
  (`014f`, twice per boot) with event `8340 [20 00]`; `IGNITION=0 ./start.sh` (`--ignition off`)
  leaves it unanswered as before; an `8340` sent on the control socket is the ignition from then
  on. Checked in the test unit by tapping EV: screen opens after boot and after a reset with the
  default, popup with `IGNITION=0`, popup after `8340 [00 00]` also in the boot after a reset,
  screen again after `8340 [20 00]`. `mcu/protocol.json` has the request and says what rests on
  the names only.
- 2026-11-17 - the unit with its window: until now every test unit ran headless (the only
  windows were the two `GPU=gl` trials). `SMOKE_WINDOW=1 scripts/smoke_test.sh` starts the test
  unit with the window; it passed (boot-complete after 16 s), and on that unit a tap, the HOME
  key, a checkpoint saved, loaded and deleted, `tools/boothealth.py` and a CAN frame over the
  bridge worked as they do headless. The headless smoke test passed again afterwards. Not looked
  at: the window itself on the desktop (the pictures are the unit's screen as QEMU hands it out).
- 2026-11-17 - P3.5 and P5.1 done, each written by one agent and gone over by a second (which
  found and fixed two major defects in each: in the panel a state line cut before parsing and a
  bridge that could hold the page forever; in the unit states a restore that could stop half
  way and a save that did not notice a unit started during the copy). Checked in a test unit:
  the panel's page, state and screenshot; a HOME key and a tap that opened the settings screen;
  a signal set that went out on the bus; requests without token or with another Host refused;
  on SIGTERM its car and socket gone. Unit states: refused while the unit ran; saved after it
  stopped; a factory-fresh start in between had language 10, after the restore the unit came up
  with language 3 and its stored memory again, and the fresh state lay in `stale/`. Not done:
  the page in a browser (its script was only run against a stand-in DOM by the agents).
  Following their reports: `tools/car.py` refuses to start when a car already answers and
  empties its end of the bus; the bridge's status question tolerates frames before the answer;
  `tools/touch.py` can be imported and reports a missing unit and QEMU errors with status 1;
  `tools/hwkey.sh` refuses `long` for the console controller keys instead of ignoring it.
- 2026-11-17 - P4.3 done, phase 4 closed inside its time box with the map still black: the open
  step is answered (docs/NOTES.md, "The parked software path, taken one step further") - the
  imported picture is there, opaque, in the texture, bound without error, and the navigation's
  own frame is black where it draws it. Five builds of a GL stack variant (about 4 min each), each run in a test unit. The patch as run is in
  `docs/experiments/navi-map/`; the branch `navi-share-wip` is as it was. What it would take
  next is in the notes; it is not scheduled.
- 2026-11-17 - P4.2 done in about an hour of the two days: compositor and home screen come up on
  the virtio GPU with 3D when `DRM=1` is in the compositor's environment; without it the
  compositor crashes when the navigation's surface appears (3 boots of 3). The map screen is
  entirely black on that path and the host's renderer rejects the navigation's shared buffer
  (docs/NOTES.md, "A GPU-backed display, tried"). So the criterion is met and the map is not
  nearer; P4.3 stands. Kept: `build/virgl/` (GL stack variant, kit disk, the build script used),
  the switches `GPU=gl` and `VMKIT=` in `scripts/run_vm.sh`.
- 2026-11-17 - P5.6 done: `docs/REAL-UNIT.md`, an inventory with a status per point. Read for it
  in a running unit: the mounts, the launcher's signature check of application binaries, the
  running login services (none on the network), the updaters that exist. Nothing was tried
  against a check, and the document says where the VM cannot answer.
- 2026-11-17 - P5.5 done: `tools/fault.sh` with four faults, each tried in a test unit against
  what the notes say: without answers to the 31 placeholder requests boot-complete took 54.6 s
  instead of 14, with 48 application restarts and 27 `[TIMEOUT]` lines in 90 s; a compositor
  crash led to the firmware's reset request and a new boot in 19 s; with a full log partition
  the trace did not grow in 20 s; ignition off and on are the two events. Not included: the
  display-mode fault (it needs another kernel parameter at start, not a change in a running
  unit) and a restart loop (three compositor crashes in 90 s give it; not run as one scenario).
- 2026-11-17 - P5.4 done: the example mod was built against the home screen's main QML file
  (copied out of a test unit with `tools/pull.sh`, not taken from `firmware/`) and loaded with
  `tools/modlive.sh hello AppHomeScreen`: the label is on the home screen. That is also the
  first run of `tools/modlive.sh` in a unit since it was changed in phase 0. A first try with
  the file of another screen variant bound without error and showed nothing - the example says
  so now. `build/mods/hello` was removed again; the owner's mods were not built or read.
- 2026-11-17 - P5.4 implemented: `tools/modkit.py` (edits that must find their anchor exactly
  once, a record of what was done, a template) and `docs/examples/mod-hello/mod.py`, which names
  no firmware text. 19 unit tests on a made-up tree. Not done: building the example against the
  firmware's QML and starting a unit with it - `make mods` also runs the owner's own mods in
  `custom/`, which this work does not run or read.
- 2026-11-17 - P5.3 done: `tools/whatdid.py` compares a watched stretch with a quiet one before it,
  in the emulator's trace and in the unit's log. Tried in a test unit with the SETUP key: the
  key event, the backlight command it caused and 327 new log line kinds in 31 applications,
  the launcher's key handling among them; the unit's periodic CAN frames with a counter are set
  apart. 6 unit tests.
- 2026-11-17 - P5.2 done: a unit is saved in 4-7 s and restored in 5 s through QMP
  (`tools/checkpoint.sh`; 6 unit tests with a stand-in monitor; in a test unit: save, list,
  load - a file made since was gone, uptime back - delete, refusals). The unit's clock stays at
  the checkpoint's time after a load. New emulator command `note` marks the moment in the trace.
- 2026-11-17 - P3.4 done: `tools/car.py` (signals from `mcu/protocol.json`, periodic frames,
  `set`/`hold`/`show` on a socket, scenario files; 13 unit tests). Bit scans of `0x133`, `0x138`
  and `0x55B` gave nine signals, entered with names. In a test unit the values set through the
  car were the values the settings application logged. Scans of `0x15c` and `0x132` showed no
  number following a bit; three more ids were not scanned.
- 2026-11-17 - P2.5: the emulator keeps what a Set brought and answers the pair's Ask with it
  (`store` in `rules.json`, reply source `stored`, kept in the unit's microcontroller memory;
  9 unit tests; tried in a test unit with `019d`/`029d`: stored, answered, and the applications'
  `-pp:` followed after a reset). Shipped without a pair: for the two candidates looked at, one
  trial each could not tell which Set byte belongs to which reply byte (docs/NOTES.md, "Set and
  Ask pairs"). Open until a pair is settled through the unit's own settings screens.
- 2026-11-17 - P3.3 done: `tools/canscan.py` (bits of one id; who logs which id). On `0x55B` in a
  test unit it placed all 131 slots by the applications' own frame lines and separated four
  signals with their bit positions (docs/NOTES.md). 20 unit tests. One pass was not enough (the
  unit's own periodic lines were attributed to bits); two passes in opposite order are.
- 2026-11-17 - the probe run over all 31 placeholder opcodes at once (four rounds, 5 min): 43
  bytes of 13 replies, entered in `mcu/protocol.json` as inferred. The first attempt lost half
  its rounds to a full log partition in the test unit (P1.6 in practice); new: `tools/logcap.sh`
  and a remark in the probe when that is the cause.
- 2026-11-17 - P2.2 and P2.3 done. `mcu/protocol.json` (12 requests, 8 events, 14 keys, 2 CAN ids,
  each with status and evidence) with `mcu/protocol.py`; the emulator takes its known replies
  from it, `tools/hwkey.sh` its key table; `rules.json` keeps the placeholders and local
  overrides only (tests: the frames on the wire are the same as when it carried the replies).
  New control command `reset`. `mcu/probe_reply.py`: run on `0211` alone, three rounds, 3 min:
  it found the six bytes found by hand and a seventh (byte 48, read by the home application's
  rear-seat model). Both written by a second pair of agents and reviewed by another; in the
  unit: `reset` (boot counted 1 -> 2, boot-complete after 16 s), `hwkey.sh home`, the probe.
  Found by the reviewers: a pattern byte that repeats across rounds gave false rows (fixed);
  one of the agents ran the old `hwkey.sh` against the default run directory's emulator socket
  by mistake - no emulator was running there, every connection was refused.
- 2026-11-17 - `029a` checked with single bits: ACC is byte 0 bit 7, IGN1 bit 6, ALT bit 5,
  parking bit 3, IGN3 byte 1 bit 6. The reading the repository carried (ACC 20, IGN3 08) was
  wrong for two of three names; the reply itself (all ones) is unchanged.
- 2026-11-17 - P4.1 done (docs/NOTES.md, end of the navigation map section): `DRM` is not in the
  compositor's environment; it runs gl-renderer on llvmpipe. For P4.2: the host is itself a
  virtual machine without a render node; its QEMU has `virtio-vga-gl` and virglrenderer, so a
  GPU-backed virtio path can be tried functionally, on the host's software GL.
- 2026-11-17 - P3.1 and P3.2 done. `tools/can.sh ids` reads the kernel's receive lists: 111 ids
  with `CAN_TYPE=0`, 207 with `CAN_TYPE=2`, 22 in common. Bridge: `vmcan bridge` in the unit on
  `ttyS6`, `tools/canbridge.py` on the host, `tools/can.sh send/dump` over it. Checked in a test
  unit in both directions and against the firmware's filter sockets (matched frames counted up);
  14 unit tests of the bridge with a stand-in for the unit's port. **Rule 5 announcement:**
  `guest/tools/vmcan.c` and `guest/init-initramfs.sh` changed; the kit disk and the initramfs
  were rebuilt with `scripts/build_vmkit.sh` (only `vmcan` differs in the manifest), the ones
  from before are in `build/prev-2/`. `scripts/run_vm.sh` now passes `vm.cantty=ttyS6` and a
  seventh serial port; an older kit ignores both.
- 2026-11-17 - found on the way, fixed: scripts that wait for a unit went on in the changed file
  when they were edited meanwhile (a second QEMU was started); they are now read to the end
  first. A branch switch had made six unchanged build inputs look new; their time stamps were
  set back to their commits' and rule 5 says how to move branches.
- 2026-11-17 - P2.6 done: the micom daemon's log lines hold the complete traffic (3855 written
  frames one per line and identical; the read bytes identical but for two events sent before the
  daemon listened). `mcu/import_dlt.py` reads DLT files or `dlt-convert` text; on 26 files from a
  test unit its frames are a run of the emulator's trace without a gap. What is missing for it
  to pay off is a log from a car (section 6).
- 2026-11-17 - P2.4 done: `tools/bootinfo.py`. Ten positions followed two position patterns
  (read from the applications' arguments and the home application's log), two more were seen in
  one; a boot info changed with the tool gave exactly the changed arguments (`-l:4 -by:2 -pi:7`).
  Corrections to what this plan assumed: the language the applications get is byte 26, not 9;
  `-sv` is bytes 5-8; byte 2 holds buyer (low bits) and eco type (upper bits). Not done as
  planned: generating kernel parameters and boot info from one profile - how `micom.eco_type=3`
  maps to the boot info's eco value 8 is not established, so `bootinfo.py check` compares the
  three parameters that have a counterpart instead.
- 2026-11-17 - P2.1 done, gate for P2.3 passed: the applications log what they parse. `0211`
  answered with two position patterns, six one-byte fields followed both (docs/NOTES.md). One
  boot per pattern is enough; no application restart is needed.
- 2026-11-17 - P1.6 done: 48-49 KiB/s on an idle unit, all DLT trace, 78 % of it the navigation
  application. The firmware bounds its trace at 525 MB itself; the VM's partition (512 MiB) is
  smaller than that bound. Decision: a larger partition, not a quieter log. Checked that the
  bound works by lowering it in a test unit. The edit to `scripts/build_emmc.sh` waits (rule 5).
- 2026-11-17 - P1.5 done: `tools/boothealth.py` (named `.py`, not `.sh` as planned). Two boots of
  the test unit compared against a saved baseline: boot-complete 14.3 s against 14.1 s, the
  other numbers within 3. 33 unit tests. Found with it: the firmware's `dlt-convert` ends at a
  log file a reset cut off; files are converted one per call.
- 2026-11-17 - `groundwork` merged into `main` (fast-forward, nothing pushed); work continues on
  the branch `observe`.
- 2026-11-17 - P0.5 done, and the rule 5 announcement below is settled: kernel and GL stack
  rebuilt with the new scripts (host check `verified`, container check `OK` for all five
  tarballs; about 5 and 3 minutes). The kernel configuration summary is unchanged and every file
  on the rebuilt kit disk has the same hash as before, so the GL stack reproduces from the
  verified sources. `scripts/smoke_test.sh` passes on the new kernel and kit without
  `STALE_KERNEL=1`. The previous kernel, kit disk and GL kit are kept in `build/prev/`. The kit
  disk was rebuilt with `scripts/build_vmkit.sh` directly; `make` still considers the mods out of
  date (files in `custom/` newer than `build/mods.stamp`, as before this work) and will rebuild
  the kit once more.
- 2026-11-17 - **rule 5 announcement:** the usage lines of `kernel/patch_*.py` and
  `mesa/patch_llvmpipe_msaa2x.py` were corrected (comment lines only) and `scripts/build_kernel.sh`
  / `scripts/build_mesa.sh` changed for P0.5. Until the kernel is rebuilt, a start needs
  `STALE_KERNEL=1`; the next `make` rebuilds kernel, GL stack and kit disk. No image build script
  was touched: existing unit state stays valid.
- 2026-11-17 - P1.4 done: `scripts/smoke_test.sh`. Passed on the test unit (`run/smoke`) for
  UNECE=1 and UNECE=0, each fresh and on a second boot, and with `NET=user`; fails as it should
  on a refused start. A first boot draws its first screen about 20 s later than a second one, so
  the screenshot check waits for a picture instead of a fixed time.
- 2026-11-17 - P0.4 done. Checked on the test unit: new unit with its own record and memory;
  adoption of an overlay without record, with the legacy memory copied (`user_mode` 1 arrived in
  the emulator); refusal on a different record before anything was started; `STALE_STATE=1`;
  UNECE=0 next to UNECE=1 with separate memory files; helpers of the run directory stopped at the
  end. Not run: the adoption of the owner's own state in `run/` (rule 4; `DRYRUN=1 ./start.sh`
  shows the decision: adopt, memory copied from `mcu_state.json`). Open point for the owner:
  `run/emmc-navi-overlay.qcow2` (UNECE=0) was last written 45 s before `build/emmc.img` got its
  present modification time, so it may belong to an earlier image; adoption cannot tell.
- 2026-11-17 - P0.3 done. Without a card: interfaces `lo can0 sit0`, home screen, the same five
  failed units as with one. With `NET=user`: `eth0` present, down, no address, no route a minute
  after boot. Launcher restarts were not compared.
- 2026-11-17 - P0.2 and P1.3 done. In the test unit: exit statuses 0/1/2/3 passed on and the
  channel usable after `exit` and a syntax error; timeout 124 after 3.4 s for `sleep 30`;
  `cat /dev/kmsg` ended by its timeout; a 6000-character command; push (label `_`), pull
  (identical file back, missing path refused), collect (16 MiB bundle). Not run in a unit:
  `tools/modlive.sh`, `tools/can.sh dump` beyond 40 s.
- 2026-11-17 - P0.1, P1.1 and P1.2 done. Unit tests (99), a replay of recorded requests through
  the old and the new code with identical reply frames, and in the test unit: boot, override of
  `0209` on the wire, `silent`, `state`, `placeholders`, refusals with status 1, the reset path
  through QMP with the boot number counted up in the trace. Not run in a unit:
  `mcu/scan_events.py`.
- 2026-11-17 - P0.6 and P0.7 done: `make test` runs 235 tests and a syntax check (about 75 s,
  most of it real timeouts in the observer-shell tests); README and NOTES describe the changes,
  NOTES also what was and was not run in a unit.
- 2026-11-17 - P0.5 implemented: `config/sources.sha256` (all five cached tarballs match the
  values upstream publishes), `scripts/fetch_sources.sh`, the two build scripts verify instead of
  download. Tests pass on the host. Still to do for "done": one kernel and one GL rebuild.
- 2026-11-17 - found while reviewing, fixed in the same series: helper matching in `start.sh`
  also matched an editor or pager that had `mcu_emu.py` open (as the host-wide `pkill` before it
  did); it now requires a Python interpreter in front of the script.
- 2026-11-16 - plan written. Basis: a review of the tree in which every proposal was checked
  against the code by a second reader; overlapping proposals merged.
