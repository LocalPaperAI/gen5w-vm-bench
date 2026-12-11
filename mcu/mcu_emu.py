#!/usr/bin/env python3
"""Host-side microcontroller ("micom") emulator for the stock-init IONIQ 5 head-unit VM.

The firmware's own micom daemon (/app/bin/micommanager_userspace, started by its stock systemd
unit) talks to the vehicle-side microcontroller over /dev/ttyS1.  QEMU exposes that UART as a
unix socket; this program is the other end of the wire.

Wire format (both directions; recovered from the daemon, FUN_0010de00 / FUN_0010d4c0):

    AA  op_hi op_lo  len  data[len]  xor        xor = XOR of every preceding byte

Head unit -> micom:  0x01xx Set…, 0x02xx Ask…, 0x04xx/0x07xx/0x08xx CAN bridge, 0x06xx engineering
micom -> head unit:  a reply carries the request opcode with bit 15 set (0x029a -> 0x829a; the
                     daemon keys its pending-request queue on opcode|0x8000), everything else is
                     an unsolicited event that the daemon republishes as a D-Bus Notify… signal.

What the replies contain comes from two files next to this one.  Both are re-read whenever they
change; a file that cannot be used is reported once and what was loaded from it before stays in
force:
  protocol.json   the knowledge base: what is known about each request, event, key and CAN id, and
                  how well (established, inferred, placeholder), with the layout of every reply
                  that is understood.  Its "reply" values are the base of the replies sent here.
                  Look into it with  python3 mcu/protocol.py list | show <opcode>
  rules.json      the local rules:
    "replies": { "029a": "ff ff …" }     payload returned for a request opcode; on top of
                                         protocol.json: for the same opcode this one is sent
    "periodic": [ {"op": "83xx", "data": "…", "every": 1.0} ]
    "default_ask": "00 …"                placeholder payload for every other 0x02xx (null: no reply)
    "set_with_reply": [ "0105", … ]      Set… opcodes answered with an echo of the request (placeholder)
    "store": { "01a7": "02a7" }          pairs of a Set and the Ask that reads the same data back:
                                         the Set's payload is kept in the microcontroller's memory
                                         and is the Ask's reply from then on.  Empty as shipped: a
                                         pair belongs here once both layouts are known to be one

A third file is optional (--car FILE; ./start.sh passes the one of PROFILE=<name>): the replies of a
real car's microcontroller as tools/carlog.py profile reads them from that car's log,
    "replies": { … }                     on top of both files above
    "unanswered": [ "0289", … ]          requests the real microcontroller never answers: no reply
                                         here either, whatever default_ask says

How the reply to a request is chosen (the source is logged with the reply and counted in stats):
    silent        the opcode was silenced on the control socket: no reply
    override      payload set on the control socket, sent verbatim
    dynamic       computed here: 0201 boot info, 0209 factory/user mode, 0266 clock.  From what, and
                  which byte means what: "computed" and "fields" of the opcode in protocol.json
    stored        what the firmware last set with the Set of the opcode's pair ("store" in rules.json)
    rule          "reply" in protocol.json, "replies" in rules.json or in the car's file; the car
                  information (029a) with the three states of the power condition written into it
    default_ask   placeholder, 0x02xx only
    echo          placeholder, "set_with_reply" opcodes
    none          no reply
Ignition: the firmware asks for the power condition during every boot (014f
SetTmuPowerConditionRequest) and a real microcontroller answers at once with the event 8340, one
byte.  Here that byte is 2f, what the owner's car sent while it was switched on (ACC, IGN1 and
IGN3 are three of its bits), or 00 with --ignition off; with 00 the home application takes the
car to be off and refuses what needs it on (the EV screen).  An 8340 sent on the control socket
is the power condition from then on, for the boots that follow too.  The car's states follow it
as a car's do: the first 014f of a boot is also told ACC, IGN1, ALT and IGN3 one by one (car status
8390 [type, value]), a change by hand is followed by the car status of each state that changed,
the car information (029a) carries the three states in its first two bytes, and the periodic
status (839a, rules.json) in its bytes 3 and 4 (protocol.json: 8340, 014f, 029a, 8390, 839a).

01aa (the SoC asks to be reset) is handled before all of that and never answered, so reply and
silent refuse it; stats shows it as "reset".  They also refuse opcodes with bit 15 set (8209 in the
log is the reply to 0209): those never arrive as a request.

Control socket (<run>/mcu-ctl.sock, one text command per connection, opcodes and payloads in hex):
    send <op> [hex…]      send a frame now.  send 8340 2f / 8340 00 also is the power condition
                          the emulator reports from then on (see above)
    reply <op> [hex…]     answer <op> with this payload from now on (override; ends a silence)
    silent <op>           leave <op> unanswered on purpose (ends an override)
    noreply <op>          the same as silent
    unset <op>            drop the override or silence for <op>
    stats                 per request opcode: count, and how the replies were chosen
    placeholders          opcodes answered by default_ask or echo, most frequent first
    state                 one JSON line: stored state, boot number, connected or not, ignition
    reset                 reset the unit through QMP now, as a reset request of the firmware (01aa)
                          does.  It is done with --no-reset too: that switch is about the
                          firmware's requests
    note <words…>         write a mark "note" with these words into the trace (and the log): a
                          place to find again, e.g. "checkpoint x loaded" (tools/checkpoint.sh)
    quiet / verbose       stop / resume printing the log to stdout (the files are always written,
                          and "!!" lines are always printed)
The answer is "ok" or the requested text; "error: …" for a command that cannot be used or a
reset that could not be done, "not connected" for a send without a unit, "unknown command"
otherwise.  Overrides and silences are not stored: they end with the emulator.

Files in the run directory:
    mcu.log           text log, one line per frame ("HU->MCU <op> <name> [len] <hex>",
                      "MCU->HU <op> <tag> [len] <hex>"); lines starting with "!!" need attention
    mcu.trace.jsonl   the same frames as one JSON object per line:
                        t (unix time), boot, dir ("rx" head unit -> micom, "tx", "mark"),
                        op (four hex digits), name, len, data (hex without spaces),
                        tx only: tag ("reply", "event", "periodic", "sent") and src (how the reply
                        was chosen, null when it is not a reply)
                      and marks {t, boot, dir: "mark", name, …}: emulator-start, connected,
                      disconnected, reset-requested (reason, suppressed), reset-done, rules-loaded
                      (also when it was protocol.json that changed), note (text: the words of
                      the control command "note").
                      boot starts at 0 and is counted up when the UART connection is established
                      and when the emulator resets the VM through QMP, for the firmware or for the
                      control socket (what was received before the reset keeps the old number).
    mcu_state.json    the microcontroller's non-volatile memory (--state FILE to keep it elsewhere);
                      a file that cannot be used is moved to <file>.unusable, not overwritten

Usage: sudo python3 mcu/mcu_emu.py [--run DIR] [--rules FILE] [--protocol FILE] [--state FILE]
                                   [--no-reset] [--can-type N] [--ignition on|off] [--car FILE]
                                                                 (normally started by ./start.sh)
"""
import argparse, datetime, json, os, re, select, socket, sys, time

# protocol.py is the module next to this file.  The emulator runs as root: importing it must not
# leave a __pycache__ of root's in the checkout.
_keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    import protocol
finally:
    sys.dont_write_bytecode = _keep

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = ("override", "dynamic", "stored", "rule", "default_ask", "echo", "silent", "none")
PLACEHOLDER_SOURCES = ("default_ask", "echo")

# Who asks for a reset, by the payload byte (the firmware's own scripts)
RESET_REASONS = {0x00: "the compositor (Weston) exited - /etc/weston-crash.sh",
                 0x06: "a kernel panic record was found - /etc/pstore-reboot.sh"}
# "ok" for a command that changes nothing would mislead: the reset path comes before any reply
NO_REPLY_TO_RESET = "error: 01aa is the reset request and is never answered (--no-reset keeps the unit up)"
# The reason in the reset-requested mark when nobody in the unit asked
RESET_BY_CONTROL = "asked for on the control socket"
# The power condition event (one byte) and the bits of it that are known; POWER_ON is what the
# owner's car sent while it was switched on, with two bits (04, 08) whose meaning is not known
POWER_CONDITION, ACC, IGN1, IGN3 = 0x8340, 0x01, 0x02, 0x20
# The car status event (8390 [type, value]) of each state the power condition carries: ACC, IGN1,
# ALT (on with IGN1) and IGN3, as a car sends them when they change and at the start of a boot
CAR_STATUS, STATES = 0x8390, ((0x00, ACC), (0x01, IGN1), (0x02, IGN1), (0x14, IGN3))
PERIODIC_STATUS = 0x839A            # the periodic status: bytes 3 and 4 carry the car's states
POWER_ON, POWER_OFF = 0x2F, 0x00


def one_line(text):
    """Text as one line of ASCII, for an answer on the control socket."""
    return " ".join(str(text).split()).encode("ascii", "backslashreplace").decode()


def not_answerable(op):
    """The error line for an opcode that reply and silent cannot do anything for; None when they can."""
    if op == 0x01AA:
        return NO_REPLY_TO_RESET
    if op & 0x8000:                                     # copied from a "MCU->HU 8209 reply:…" line of the log
        return (f"error: {op:04x} has bit 15 set: a reply or an event, never a request "
                f"(the request answered by {op:04x} is {op & 0x7FFF:04x})")
    return None


def frame(op, data=b""):
    f = bytes([0xAA, (op >> 8) & 0xFF, op & 0xFF, len(data)]) + bytes(data)
    x = 0
    for b in f:
        x ^= b
    return f + bytes([x])


def parse_op(s):
    if not isinstance(s, str) or not re.fullmatch(r"[0-9a-fA-F]{1,4}", s):
        raise ValueError(f"opcode is not 1-4 hex digits: {s!a}")
    return int(s, 16)


def parse_payload(s):
    b = bytes.fromhex(s)
    if len(b) > 255:                                    # the length field of a frame is one byte
        raise ValueError(f"payload of {len(b)} bytes, a frame carries 255 at most")
    return b


def load_names(path=os.path.join(HERE, "opcodes.json")):
    try:
        with open(path) as f:
            return {int(k, 16): v for k, v in json.load(f).items()}
    except Exception:
        return {}


class FrameParser:
    """Byte stream -> frames.  Anything that is not a frame with a good checksum is skipped one byte
    at a time, so the parser finds the next frame again after garbage."""

    def __init__(self, log=None):
        self.buf, self.log = b"", log

    def pop(self):
        """The next complete frame as (opcode, payload); None when more bytes are needed."""
        buf = self.buf
        try:
            while len(buf) >= 5:
                if buf[0] != 0xAA:
                    buf = buf[1:]
                    continue
                n = buf[3] + 5
                if len(buf) < n:
                    break
                fr, x = buf[:n], 0
                for b in fr:
                    x ^= b
                if x != 0:
                    if self.log:
                        self.log(f"bad checksum, resync: {fr.hex(' ')}")
                    buf = buf[1:]
                    continue
                buf = buf[n:]
                return (fr[1] << 8) | fr[2], fr[4:-1]
            return None
        finally:
            self.buf = buf

    def feed(self, data):
        """Add received bytes; return the frames they complete."""
        self.buf += data
        out = []
        while (f := self.pop()) is not None:
            out.append(f)
        return out


class Rules:
    """The replies and periodic events in force.  path is rules.json; protocol, when given, is the
    knowledge base (protocol.json): its "reply" values are the base and the "replies" of rules.json
    go on top.  Without it everything comes from rules.json."""

    def __init__(self, path, log=print, clock=time.time, protocol=None, car=None):
        self.path, self.log, self.clock, self.protocol, self.car = path, log, clock, protocol, car
        self.seen = ()                      # identity of the file as last looked at, usable or not
        self.seen_protocol = ()             # the same for the knowledge base
        self.seen_car = ()                  # and for the car's file
        self.car_replies, self.unanswered = {}, set()
        self.replies, self.periodic = {}, []            # replies: the base with rules.json's on top
        self.base_replies, self.own_replies = {}, {}    # what each file gave, as last loaded
        self.default_ask = None             # None = stay silent, b"" = empty reply, else the payload
        self.set_with_reply = set()         # Set… methods that return data
        self.store = {}                     # Set opcode -> the Ask opcode that is answered with what was set

    @staticmethod
    def identity(path):
        try:
            st = os.stat(path)
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def load(self):
        """Read the files that changed.  True: what was read is in force now.  False: a file changed
        and is missing or cannot be used; that is said once per change of the file and what was
        loaded from it before stays.  None: nothing new.  (When one file could be read and the
        other one not: True, and the other one is reported.)"""
        base = self.load_protocol() if self.protocol is not None else None
        own = self.load_rules()
        car = self.load_car() if self.car is not None else None
        if not (base or own or car):
            return False if False in (base, own, car) else None
        self.replies = {**self.base_replies, **self.own_replies, **self.car_replies}
        count = f"{len(self.replies)} replies"
        if self.car is not None:
            count += f" ({os.path.basename(self.car)}: {len(self.car_replies)} of a car, {len(self.unanswered)} unanswered)"
        if self.protocol is not None:       # the names of the files, as the paths may be anything
            count += (f" ({os.path.basename(self.protocol)}: {len(self.base_replies)}, "
                      f"{os.path.basename(self.path)}: {len(self.own_replies)} on top)")
        self.log(f"rules loaded: {count}, {len(self.periodic)} periodic, default_ask="
                 + ("none" if self.default_ask is None else f"{len(self.default_ask)} bytes"))
        return True

    def load_protocol(self):
        """The "reply" values of the knowledge base; True, False or None as for load()."""
        seen = self.identity(self.protocol)
        if seen == self.seen_protocol:
            return None
        self.seen_protocol = seen           # also when it cannot be used, as for rules.json
        kept = "the replies loaded from it before stay in force"
        if seen is None:
            self.log(f"!! protocol NOT loaded ({self.protocol} is missing) - {kept}")
            return False
        try:
            base = protocol.replies(protocol.load(self.protocol))
        except Exception as e:              # every problem is a line of its own in the text: three are enough here
            lines = str(e).split("\n")
            more = f"; and {len(lines) - 3} more, python3 mcu/protocol.py check lists them" if len(lines) > 3 else ""
            self.log(f"!! protocol NOT loaded ({'; '.join(lines[:3])}{more}) - {kept}")
            return False
        self.base_replies = base
        return True

    def load_car(self):
        """The car's file; True, False or None as for load()."""
        seen = self.identity(self.car)
        if seen == self.seen_car:
            return None
        self.seen_car = seen
        kept = "what was loaded from it before stays in force"
        if seen is None:
            self.log(f"!! the car's replies NOT loaded ({self.car} is missing) - {kept}")
            return False
        try:
            with open(self.car) as f:
                j = json.load(f)
            replies = {parse_op(k): parse_payload(v) for k, v in j.get("replies", {}).items() if not k.startswith("_")}
            unanswered = {parse_op(x) for x in j.get("unanswered", [])}
        except Exception as e:
            self.log(f"!! the car's replies NOT loaded ({e}) - {kept}")
            return False
        self.car_replies, self.unanswered = replies, unanswered
        return True

    def load_rules(self):
        """rules.json; True, False or None as for load()."""
        seen = self.identity(self.path)
        if seen == self.seen:
            return None
        # Remembered for a file that cannot be used too: it is read again when it changes, not on
        # every pass of the main loop (ten times a second).
        self.seen = seen
        if seen is None:
            self.log(f"!! rules NOT loaded ({self.path} is missing) - the rules loaded before stay in force")
            return False
        try:                                # everything is built before anything replaces the old values
            with open(self.path) as f:
                j = json.load(f)
            replies = {parse_op(k): parse_payload(v) for k, v in j.get("replies", {}).items()
                       if not k.startswith("_")}
            periodic = [{"op": parse_op(p["op"]), "data": parse_payload(p.get("data", "")),
                         "every": float(p["every"]), "next": self.clock() + float(p.get("after", p["every"]))}
                        for p in j.get("periodic", [])]
            default_ask = j.get("default_ask")
            if default_ask is not None:
                default_ask = parse_payload(default_ask)
            set_with_reply = {parse_op(x) for x in j.get("set_with_reply", [])}
            store = {parse_op(k): parse_op(v) for k, v in j.get("store", {}).items() if not k.startswith("_")}
        except Exception as e:
            self.log(f"!! rules NOT loaded ({e}) - the rules loaded before stay in force")
            return False
        self.own_replies, self.periodic = replies, periodic
        self.default_ask, self.set_with_reply, self.store = default_ask, set_with_reply, store
        return True

    def reply_for(self, op, data):
        """(payload, source) from the rules alone; (None, "none") when there is no reply."""
        if op in self.replies:
            return self.replies[op], "rule"
        if op in self.unanswered:           # the real microcontroller does not answer it either
            return None, "none"
        if (op >> 8) == 0x02 and self.default_ask is not None:
            return self.default_ask, "default_ask"
        if op in self.set_with_reply:
            return (bytes(data) if data else b"\x00"), "echo"
        return None, "none"


def qmp_reset(path, timeout=2.0):
    """system_reset through QEMU's monitor socket.  The timeout holds for the connect and for every
    read and write, so a monitor that does not answer cannot hold up the UART.  Raises on failure."""
    with socket.socket(socket.AF_UNIX) as q:
        q.settimeout(timeout)
        q.connect(path)
        with q.makefile("r") as f:
            def answer():
                for _ in range(32):                     # events may arrive before the answer
                    line = f.readline()
                    if not line:
                        raise ConnectionError("QMP socket closed")
                    j = json.loads(line)
                    if "error" in j:
                        raise RuntimeError(f"QMP error: {j['error']}")
                    if "return" in j or "QMP" in j:
                        return
                raise RuntimeError("no answer from QMP")
            answer()                                    # the greeting
            for c in ("qmp_capabilities", "system_reset"):
                q.sendall((json.dumps({"execute": c}) + "\n").encode()); answer()


class Emulator:
    """The microcontroller: attach() a connection (anything with sendall), feed() it the bytes the
    head unit sent, tick() for the periodic events, ctl_command() for the control socket."""

    def __init__(self, run, rules_path=os.path.join(HERE, "rules.json"), state_path=None, no_reset=False,
                 can_type=0, out=sys.stdout, clock=time.time, protocol_path=None, ignition=True,
                 car_path=None):
        self.run, self.no_reset, self.can_type, self.out, self.clock = run, no_reset, can_type, out, clock
        self.power = POWER_ON if ignition else POWER_OFF    # the power condition byte; not stored
        self.states_told = None             # the boot whose start was told the car's states
        self.sock_path = os.path.join(run, "micom.sock")
        self.ctl_path = os.path.join(run, "mcu-ctl.sock")
        self.qmp_path = os.path.join(run, "qmp.sock")
        self.state_path = state_path or os.path.join(run, "mcu_state.json")
        self.logf = open(os.path.join(run, "mcu.log"), "a", buffering=1)
        self.tracef = open(os.path.join(run, "mcu.trace.jsonl"), "a", buffering=1)
        self.t0, self.verbose, self.stop = clock(), True, False
        self.names = load_names()
        self.conn, self.parser = None, FrameParser(self.log)
        # Counted up on every UART connection and on every reset done here through QMP (the UART
        # socket stays connected across such a reset).  A reboot the firmware does on its own,
        # without asking the microcontroller, is not seen here: the frames of both boots carry the
        # same number.
        self.boot = 0
        self.resets_done = 0                # resets through QMP that next_boot() has not counted yet
        self.reset_retry = False            # a reset that failed is tried once more, in tick()
        self.stats = {}                     # request opcode -> {source: count}
        self.overrides, self.silent = {}, set()         # set on the control socket, not stored
        self.reset_times = []
        self.rules = Rules(rules_path, self.log, clock, protocol_path, car_path)
        self.dynamic = {0x0266: self.rtc_reply, 0x0209: self.factory_mode_reply, 0x0201: self.bootinfo_reply}
        self.on_set = {0x0105: self.on_upm_reset, 0x0197: self.on_language_set,
                       0x014F: self.on_power_condition_request}
        self.mark("emulator-start", can_type=can_type, no_reset=bool(no_reset), ignition=self.ignition)
        # --- the microcontroller's non-volatile memory ---------------------------------------
        # The unit keeps some state in the MCU, not on the eMMC: a factory-fresh rw_data alone does
        # not make it "factory mode", and a language chosen in Settings is told to the MCU and comes
        # back in the boot info on the next start.  Kept in the state file (delete it for a
        # factory-fresh MCU).
        self.state = {"user_mode": 0, "language": None}
        try:
            with open(self.state_path) as f:
                j = json.load(f)
            if not isinstance(j, dict):
                raise ValueError("not a JSON object")
            self.state.update(j)
        except FileNotFoundError:
            pass
        except Exception as e:
            # Moved aside: the first save would replace what can still be repaired by hand.
            aside = self.state_path + ".unusable"
            try:
                os.replace(self.state_path, aside)
                kept = f"kept as {aside}"
            except OSError as e2:
                kept = f"could not be moved aside ({e2}), the next save replaces it"
            self.log(f"!! state file {self.state_path} not usable ({e}) - {kept}; starting with a factory-fresh MCU")

    def close(self):
        self.logf.close(); self.tracef.close()

    # --- logs -----------------------------------------------------------------------------------
    def log(self, msg):
        line = f"{self.clock() - self.t0:9.3f} {msg}"
        self.logf.write(line + "\n")
        # "!!" also when quiet: start.sh shows these lines in the terminal, from this output
        if (self.verbose or msg.startswith("!!")) and self.out is not None:
            print(line, file=self.out, flush=True)

    def trace(self, direction, **fields):
        self.tracef.write(json.dumps({"t": round(self.clock(), 6), "boot": self.boot, "dir": direction, **fields}) + "\n")

    def mark(self, name, **fields):
        self.trace("mark", name=name, **fields)

    # --- state ----------------------------------------------------------------------------------
    def save_state(self):
        tmp = self.state_path + ".tmp"
        try:                                # a complete file or the old one, also when interrupted
            with open(tmp, "w") as f:
                json.dump(self.state, f); f.flush(); os.fsync(f.fileno())
            os.replace(tmp, self.state_path)
            self.log("state saved: %s" % self.state)
        except OSError as e:
            self.log(f"!! state NOT saved to {self.state_path}: {e}")

    def remember(self, ask, data):
        """A Set of a pair named under "store" in rules.json: its payload is what the pair's Ask is
        answered with from now on, across restarts (saved when it changes)."""
        stored = self.state.get("stored")
        if not isinstance(stored, dict):
            stored = self.state["stored"] = {}
        if stored.get(f"{ask:04x}") != data.hex():
            stored[f"{ask:04x}"] = data.hex()
            self.save_state()

    def on_upm_reset(self, data):
        """0x0105 SetSysUpmReset: [02 ..] is the user leaving factory mode (protocol.json, 0105)."""
        if len(data) >= 1 and data[0] == 0x02:
            self.state["user_mode"] = 1
            self.save_state()

    def on_language_set(self, data):
        """0x0197 SetETCLanguageInfoSet [language]."""
        if len(data) >= 1:
            self.state["language"] = data[0]
            self.save_state()

    @property
    def ignition(self):
        """On when IGN3 is: the bit the home application takes its ignition from."""
        return bool(self.power & IGN3)

    def on_power_condition_request(self, _data):
        """0x014f SetTmuPowerConditionRequest: the firmware asks for the power condition, twice in
        a boot, and is told at once (8340, one byte), as in the car.  The first time in a boot it
        is also told the car's states one by one (8390), as a car does when the unit starts."""
        self.send(POWER_CONDITION, bytes([self.power]))
        if self.states_told != self.boot:
            self.states_told = self.boot
            self.tell_states(self.power, None)

    def tell_states(self, power, before):
        """The car status events (8390) of the states that differ between before and power (all
        of them when before is None)."""
        for kind, bit in STATES:
            if before is None or (before ^ power) & bit:
                self.send(CAR_STATUS, bytes([kind, 1 if power & bit else 0]))

    # --- computed replies -----------------------------------------------------------------------
    # What the bytes mean, who reads them and how well that is known is in protocol.json, under
    # the opcode ("computed", "fields"); the tests hold the two together.
    def rtc_reply(self, _data):
        """0x0266 AskHWRTCInfo: the clock in UTC, in the form a car's microcontroller sends: 00, the
        year since 1900, the calendar month.  (The firmware reads a two-digit year too, and then
        wants the month + 1; the emulator sent that form until 2026-11-17.)"""
        t = datetime.datetime.fromtimestamp(self.clock(), datetime.timezone.utc)
        return bytes([0x00, (t.year - 1900) & 0xFF, t.month, t.day, t.hour, t.minute, t.second])

    def factory_mode_reply(self, _data):
        """0x0209 AskFactoryModeInfo: two bytes, as in the car.  Byte 0 from the stored mode; byte 1
        is the car's 02 (03 was seen too), whose meaning is not known."""
        return bytes([1 if self.state["user_mode"] else 0, 0x02])

    def car_information(self, reply, at=0):
        """The car's states as two bytes in a payload (at 0 in the reply to 0x029a
        AskEtcCarInformationRead, at 3 in the periodic status 0x839a): the three states the power
        condition carries written in - ACC and IGN1 in the first byte (ALT goes with IGN1), IGN3
        in the second.  The rest is the payload's, and so is the source it is counted under."""
        if len(reply) < at + 2:
            return reply
        b = bytearray(reply)
        b[at] = (b[at] & ~0xE0) | (0x80 if self.power & ACC else 0) | (0x60 if self.power & IGN1 else 0)
        b[at + 1] = (b[at + 1] & ~0x40) | (0x40 if self.power & IGN3 else 0)
        return bytes(b)

    def bootinfo_reply(self, _data):
        """0x0201 AskSysBootinfo: the template (the "reply" of 0201 in protocol.json, or in rules.json)
        with the stored language in byte 26 and --can-type in bits 7-6 of byte 32.  (Byte 9 is not
        the language: a car with language 10 sends 01 there; it is left as the template has it.)
        Without a template there is no reply: zeros would be read as variant coding."""
        b = bytearray(self.rules.replies.get(0x0201, b""))
        if not b:
            return None
        if isinstance(self.state["language"], int) and len(b) > 26:
            b[26] = self.state["language"] & 0xFF
        if len(b) > 32:
            b[32] = (b[32] & 0x3F) | (self.can_type << 6)
        return bytes(b)

    # --- requests -------------------------------------------------------------------------------
    def select_reply(self, op, data):
        """(payload, source) for a request; the payload is None for the sources silent and none."""
        if op in self.silent:
            return None, "silent"
        if op in self.overrides:            # before the computed replies: an override is the whole payload, verbatim
            return self.overrides[op], "override"
        if op in self.dynamic:
            r = self.dynamic[op](data)
            return (r, "dynamic") if r is not None else (None, "none")
        stored = self.state.get("stored")
        if isinstance(stored, dict) and f"{op:04x}" in stored and op in self.rules.store.values():
            try:
                return bytes.fromhex(stored[f"{op:04x}"]), "stored"
            except (TypeError, ValueError):
                pass                        # a state file edited by hand: as if nothing were stored
        r, source = self.rules.reply_for(op, data)
        if op == 0x029A and source == "rule":
            r = self.car_information(r)
        return r, source

    def count(self, op, source):
        c = self.stats.setdefault(op, {})
        c[source] = c.get(source, 0) + 1

    def handle(self, op, data):
        name = self.names.get(op, "")
        self.log(f"HU->MCU {op:04x} {name:<34} [{len(data):3}] {data.hex(' ')}")
        self.trace("rx", op=f"{op:04x}", name=name, len=len(data), data=data.hex())
        if op == 0x01AA:                                # SetETCCPUWDTReset: the SoC asks to be reset
            self.count(op, "reset")
            self.reset_requested(data)
            return
        if op in self.on_set:
            self.on_set[op](data)
        if op in self.rules.store and data:
            self.remember(self.rules.store[op], data)
        r, source = self.select_reply(op, data)
        self.count(op, source)
        if r is not None:
            self.send(op | 0x8000, r, tag="reply", src=source, name=name)

    def reset_requested(self, data):
        """0x01AA.  A real microcontroller resets the SoC every time; so does this one (unless
        --no-reset), but a unit that asks again and again right after start is stuck in a restart
        loop, and that is said in so many words ("!!" lines are shown in the terminal by start.sh)."""
        why = RESET_REASONS.get(data[0] if data else -1, "reason byte not known")
        now = self.clock()
        self.reset_times.append(now)
        recent = [t for t in self.reset_times[-10:] if now - t < 90]
        if len(recent) >= 3:
            self.log(f"!! RESTART LOOP: the firmware asked for a reset {len(recent)} times within 90 s ({why}).")
            self.log("!! Start with NORESET=1 to keep the unit up, then look with tools/guest.sh, e.g. "
                     "'cat /sys/class/drm/card0-Virtual-1/modes' (must print 1920x720) and 'dmesg | tail -40'.")
        self.mark("reset-requested", reason=why, suppressed=bool(self.no_reset))
        if self.no_reset:
            self.log(f"reset requested ({why}) - suppressed (--no-reset)")
            return
        self.log(f"reset requested ({why})")
        self.reset_vm()

    def reset_vm(self, last=False):
        """The reset itself.  QEMU's monitor serves one client at a time, so while another tool holds
        it (tools/touch.py during a long swipe) this runs into qmp_reset's timeout.  It is then tried
        once more on the next pass of the main loop (tick); a reset that is given up is a "!!" line,
        because the unit stays in the state that asked for it, e.g. without its compositor."""
        try:
            qmp_reset(self.qmp_path)
        except Exception as e:
            self.reset_retry = not last
            self.log(f"!! reset NOT done (QMP: {e}) - the unit keeps running in the state that asked for it" if last
                     else f"reset not done yet (QMP: {e}) - one more try")
            return
        self.reset_retry = False
        self.resets_done += 1
        self.log("VM reset through QMP")

    def reset_by_control(self):
        """The control command "reset": the same reset, asked for from outside.  It is not a request
        of the firmware, so --no-reset does not hold it back and it counts neither in stats nor for
        the restart loop.  It is tried once: whoever asked gets the reason and can ask again.  A
        second try that is pending for a request of the firmware stays pending when this reset
        fails, and is dropped when it is done - the unit was reset.  Returns the answer."""
        self.mark("reset-requested", reason=RESET_BY_CONTROL, suppressed=False)
        self.log(f"reset requested ({RESET_BY_CONTROL})")
        try:
            qmp_reset(self.qmp_path)
        except Exception as e:
            why = f"QMP on {self.qmp_path}: {str(e) or type(e).__name__}"
            self.log(f"reset not done ({why}) - not tried again, the control socket was told")
            return one_line(f"error: reset not done ({why})")
        self.reset_retry = False
        self.resets_done += 1
        self.log("VM reset through QMP")
        self.next_boot()                    # nothing received is waiting to be handled under the old number
        return "ok"

    def next_boot(self):
        """Count the boot that starts after a reset through QMP.  Called when the received bytes are
        used up, not at the reset: all of them were sent before it, so the complete frames are
        handled under the old boot number, and the rest - the start of a frame that will never be
        completed - is dropped, or it would swallow the first bytes the new boot sends."""
        if not self.resets_done:
            return
        if self.parser.buf:
            self.log(f"dropped {len(self.parser.buf)} bytes received before the reset: {self.parser.buf.hex(' ')}")
            self.parser.buf = b""
        while self.resets_done:
            self.resets_done -= 1
            self.boot += 1
            self.mark("reset-done")

    def send(self, op, data=b"", tag="event", src=None, name=None):
        """Send one frame to the head unit; False when there is no connection or it failed."""
        if self.conn is None:
            return False
        try:
            self.conn.sendall(frame(op, data))
        except OSError as e:
            self.log(f"send failed: {e}")
            return False
        label = f"{tag}:{src}" if src else tag
        self.log(f"MCU->HU {op:04x} {label:<34} [{len(data):3}] {bytes(data).hex(' ')}")
        self.trace("tx", op=f"{op:04x}", name=self.names.get(op, "") if name is None else name,
                   len=len(data), data=bytes(data).hex(), tag=tag, src=src)
        return True

    # --- the wire -------------------------------------------------------------------------------
    def attach(self, conn):
        self.conn, self.parser = conn, FrameParser(self.log)
        self.boot += 1
        self.mark("connected")

    def detach(self):
        self.conn = None
        self.reset_retry = False            # it was for the VM that is gone, not for the next one
        self.mark("disconnected")

    def feed(self, data):
        self.parser.buf += data
        while (f := self.parser.pop()) is not None:     # one at a time: the log keeps the order of the wire
            self.handle(*f)
        self.next_boot()

    def poll_rules(self):
        if self.rules.load():
            self.mark("rules-loaded", replies=len(self.rules.replies), periodic=len(self.rules.periodic))

    def tick(self):
        if self.conn is None:
            return
        if self.reset_retry:
            self.reset_vm(last=True)
            self.next_boot()
        now = self.clock()
        for p in self.rules.periodic:
            if now >= p["next"]:
                p["next"] = now + p["every"]
                data = p["data"]
                if p["op"] == PERIODIC_STATUS:          # its states are those of the power condition
                    data = self.car_information(data, at=3)
                self.send(p["op"], data, tag="periodic")

    # --- control socket -------------------------------------------------------------------------
    def ctl_command(self, line):
        """One command, one answer (ASCII, no empty one).  Never raises: what cannot be used is
        answered with "error: …"."""
        try:
            return self._ctl(line.split())
        except Exception as e:
            return "error: " + " ".join(ascii(f"{type(e).__name__}: {e}")[1:-1].split())

    def _stats_line(self, op, counts):
        return (f"{op:04x} {self.names.get(op, ''):<34} {sum(counts.values())}  "
                + " ".join(f"{s}={counts[s]}" for s in SOURCES + ("reset",) if s in counts))

    def _ctl(self, w):
        if not w:
            return "error: empty command"
        cmd, a = w[0], w[1:]
        if cmd in ("send", "reply"):
            if not a:
                return f"error: usage: {cmd} <op> [hex...]"
            try:
                op, data = parse_op(a[0]), parse_payload("".join(a[1:]))
            except ValueError as e:
                return f"error: {e}"
            if cmd == "reply":
                if (no := not_answerable(op)):
                    return no
                self.overrides[op] = data; self.silent.discard(op)
                return "ok"
            if self.conn is None:
                return "not connected"
            if not self.send(op, data, tag="sent"):
                return "error: send failed (see the log)"
            if op == POWER_CONDITION and data:          # the power condition by hand (tools/panel.py,
                before, self.power = self.power, data[0]  # tools/fault.sh) is what the next boots are told
                self.tell_states(self.power, before)    # too, and the states that changed follow it
            return "ok"
        if cmd in ("silent", "noreply", "unset"):
            if len(a) != 1:
                return f"error: usage: {cmd} <op>"
            try:
                op = parse_op(a[0])
            except ValueError as e:
                return f"error: {e}"
            if cmd != "unset" and (no := not_answerable(op)):
                return no
            self.overrides.pop(op, None); self.silent.discard(op)
            if cmd != "unset":
                self.silent.add(op)
            return "ok"
        if cmd == "stats":
            # an answer is never empty (mcuctl.sh takes that as "no answer"); "(" keeps the note
            # apart from the opcode lines
            return "\n".join(self._stats_line(op, c) for op, c in sorted(self.stats.items())) or "(no requests yet)"
        if cmd == "placeholders":
            rows = []
            for op, c in self.stats.items():
                ph = {s: c[s] for s in PLACEHOLDER_SOURCES if s in c}
                if ph:
                    rows.append((-sum(ph.values()), op, ph))
            return "\n".join(self._stats_line(op, ph) for _, op, ph in sorted(rows)) or "(no placeholder answers yet)"
        if cmd == "state":
            return json.dumps({"state": self.state, "boot": self.boot, "connected": self.conn is not None,
                               "state_file": self.state_path, "ignition": self.ignition})
        if cmd in ("quiet", "verbose"):
            self.verbose = cmd == "verbose"
            return "ok"
        if cmd == "reset":
            return "error: usage: reset" if a else self.reset_by_control()
        if cmd == "note":
            if not a:
                return "error: usage: note <words...>"
            text = one_line(" ".join(a))[:200]
            self.mark("note", text=text)
            self.log(f"note: {text}")
            return "ok"
        return "unknown command"

    # --- main loop ------------------------------------------------------------------------------
    def serve(self):
        try:
            os.unlink(self.ctl_path)
        except OSError:
            pass
        ctl = socket.socket(socket.AF_UNIX); ctl.bind(self.ctl_path); ctl.listen(4)
        while not self.stop:                            # set from outside (tests) to end the loop
            self.poll_rules()
            if self.conn is None:
                c = socket.socket(socket.AF_UNIX)
                try:
                    c.connect(self.sock_path)
                    self.attach(c)
                    self.log(f"connected to {self.sock_path}")
                except OSError:
                    c.close()
                    time.sleep(0.5)
            conn = self.conn
            r, _, _ = select.select([ctl] + ([conn] if conn else []), [], [], 0.1)
            if ctl in r:
                cc, _ = ctl.accept()
                try:
                    cc.settimeout(2)
                    line = cc.recv(65536).decode(errors="replace").strip()
                    cc.sendall((self.ctl_command(line) + "\n").encode())
                except Exception as e:
                    self.log(f"ctl error: {e}")
                cc.close()
            if conn and conn in r:
                try:
                    d = conn.recv(4096)
                except OSError:
                    d = b""
                if not d:
                    self.log("UART socket closed (VM stopped?) - reconnecting")
                    conn.close(); self.detach()
                    continue
                self.feed(d)
            self.tick()
        ctl.close()
        if self.conn:
            self.conn.close(); self.detach()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default=os.path.join(os.path.dirname(HERE), "run"))
    ap.add_argument("--rules", default=os.path.join(HERE, "rules.json"))
    ap.add_argument("--protocol", metavar="FILE", default=os.path.join(HERE, "protocol.json"),
                    help="the knowledge base whose replies --rules goes on top of (default: protocol.json next to "
                         "the program; an empty name: --rules alone)")
    ap.add_argument("--state", metavar="FILE", help="the microcontroller's non-volatile memory (default: <run>/mcu_state.json)")
    ap.add_argument("--no-reset", action="store_true", help="log SetETCCPUWDTReset instead of resetting the VM")
    ap.add_argument("--can-type", type=int, default=0, choices=range(4),
                    help="vehicle network generation reported in the boot info (0 CAN 2, 1 CAN 3 low, 2 CAN 3 high, 3 extended)")
    ap.add_argument("--ignition", choices=("on", "off"), default="on",
                    help="the power condition the firmware is told (event 8340): on (2f, the default) or off (00)")
    ap.add_argument("--car", metavar="FILE", help="the replies of a real car (tools/carlog.py profile), on top of the rest")
    args = ap.parse_args(argv)
    emu = Emulator(args.run, args.rules, args.state, no_reset=args.no_reset, can_type=args.can_type,
                   protocol_path=args.protocol or None, ignition=args.ignition == "on", car_path=args.car)
    try:
        emu.serve()
    except KeyboardInterrupt:
        pass
    finally:
        emu.close()


if __name__ == "__main__":
    main()
