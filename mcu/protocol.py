#!/usr/bin/env python3
"""The protocol knowledge base (protocol.json next to this file): loader, validator, command line.

protocol.json says what is known about the microcontroller protocol and how well.  Every item has
a status:
    established   checked against the running firmware
    inferred      read from the firmware's code or logs, not checked by changing it
    placeholder   made up so that the firmware keeps going - never a value

Sections (keys that start with "_" are notes, at every level, and are dropped by load()):
    "requests"  { "<opcode, 4 lower-case hex digits>": {
                    "status"     of the reply as a whole
                    "what"       plain words (optional)
                    "reply"      the payload the emulator answers with, hex bytes separated by one
                                 space (optional; for a computed reply the template)
                    "computed"   one sentence, when mcu_emu.py computes the answer or part of it
                    "request"    fields of the request's own payload (optional)
                    "fields"     fields of the reply (optional)
                    "evidence"   how we know
                    "notes"      (optional) } }
    "events"    { "<opcode, bit 15 set>": { "status", "what", "fields" (optional), "evidence",
                                             "notes" (optional) } }           micom -> head unit
    "keys"      { "<name>": { "event": "<opcode>", "code": "<hex byte>", "status",
                              "aliases": [...], "evidence", "notes" (all three optional) } }
    "can"       { "<CAN id, 3 or 8 lower-case hex digits>": {
                    "direction": "from the unit" or "to the unit", "status", "what",
                    "fields" (optional), "evidence", "notes" (optional) } }
    a field     { "at": byte offset, "size": bytes (default 1), "mask": "<bit mask in hex over
                  those bytes>" (optional), "what", "status", "seen_by": which program of the
                  firmware reads it - in "request": sends it - (optional), "evidence" (optional),
                  "name": a short name of our own, lower case, by which tools set the field
                  (tools/car.py) - (optional; no two fields of an item share one) }

Usage: python3 mcu/protocol.py [check]         validate; one line per section with the counts per
                                               status.  Exit 1 and the problems on stderr when
                                               the file cannot be used
       python3 mcu/protocol.py list [<status>] one line per item: section, id, name, status, what
                                               is known.  With a status: the items that have it
                                               themselves or in one of their fields
       python3 mcu/protocol.py show <id>       everything about one request, event, key or CAN id
                                               (8211, as the log shows a reply, finds request 0211)
       python3 mcu/protocol.py key <name>      "<event opcode> <code>" in hex, for tools/hwkey.sh;
                                               exit 1 and the key names on stderr for an unknown
                                               one.  Without a name: the names, a line per event
       --file PATH                             another file than protocol.json
"""
import argparse, json, os, re, sys, textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
SHIPPED = os.path.join(HERE, "protocol.json")
STATUSES = ("established", "inferred", "placeholder")
SECTIONS = ("requests", "events", "keys", "can")
DIRECTIONS = ("from the unit", "to the unit")
# What an item of each section may hold, and what it must
ALLOWED = {"requests": ("status", "what", "reply", "computed", "request", "fields", "evidence", "notes"),
           "events": ("status", "what", "fields", "evidence", "notes"),
           "keys": ("event", "code", "status", "aliases", "evidence", "notes"),
           "can": ("direction", "status", "what", "fields", "evidence", "notes")}
REQUIRED = {"requests": ("status", "evidence"), "events": ("status", "what", "evidence"),
            "keys": ("event", "code", "status"), "can": ("direction", "status", "what", "evidence")}
FIELD_ALLOWED = ("at", "size", "mask", "name", "what", "status", "seen_by", "evidence")
FIELD_REQUIRED = ("at", "what", "status")
TEXTS = ("what", "computed", "evidence", "notes", "seen_by")
KINDS = {"requests": "request", "events": "event", "keys": "key", "can": "CAN id"}


def without_notes(x):
    """A copy without the keys that start with "_", at every level."""
    if isinstance(x, dict):
        return {k: without_notes(v) for k, v in x.items() if not k.startswith("_")}
    if isinstance(x, list):
        return [without_notes(v) for v in x]
    return x


def is_count(x, least):
    return isinstance(x, int) and not isinstance(x, bool) and x >= least


def reply_bytes(s):
    """The payload of a "reply"; ValueError when it is not hex bytes separated by one space, or
    more than a frame carries."""
    if not isinstance(s, str) or not re.fullmatch(r"(?:[0-9a-f]{2}(?: [0-9a-f]{2})*)?", s):
        raise ValueError("is not lower-case hex bytes separated by one space")
    b = bytes.fromhex(s)
    if len(b) > 255:                                    # the length field of a frame is one byte
        raise ValueError(f"has {len(b)} bytes, a frame carries 255 at most")
    return b


def check_common(out, where, item, allowed, required):
    """Unknown and missing keys, the status, and the keys that hold plain words."""
    for k in item:
        if k not in allowed:
            out.append(f'{where}: unknown key "{k}" (a note starts with _)')
    for k in required:
        if k not in item:
            out.append(f'{where}: no "{k}"')
    if "status" in item and not (isinstance(item["status"], str) and item["status"] in STATUSES):
        out.append(f"{where}: status {json.dumps(item['status'])} is not one of {', '.join(STATUSES)}")
    for k in TEXTS:
        if k in item and k in allowed and not (isinstance(item[k], str) and item[k].strip()):
            out.append(f'{where}: "{k}" is not a text')


def check_fields(out, where, fields, payload_len=None):
    if not isinstance(fields, list):
        out.append(f"{where}s: not a list")
        return
    names = set()
    for n, f in enumerate(fields, 1):
        w = f"{where} {n}"
        if not isinstance(f, dict):
            out.append(f"{w}: not an object")
            continue
        check_common(out, w, f, FIELD_ALLOWED, FIELD_REQUIRED)
        at, size = f.get("at"), f.get("size", 1)
        if "at" in f and not is_count(at, 0):
            out.append(f'{w}: "at" {json.dumps(at)} is not a byte offset')
        if not is_count(size, 1):
            out.append(f'{w}: "size" {json.dumps(size)} is not a number of bytes')
        if "mask" in f:
            m = f["mask"]
            if not (isinstance(m, str) and re.fullmatch(r"(?:[0-9a-f]{2})+", m) and int(m, 16)):
                out.append(f"{w}: mask {json.dumps(m)} is not a bit mask in lower-case hex")
            elif is_count(size, 1) and len(m) != 2 * size:
                out.append(f"{w}: mask {m} does not have the {size} byte(s) of the field")
        if payload_len is not None and is_count(at, 0) and is_count(size, 1) and at + size > payload_len:
            out.append(f"{w}: byte {at + size - 1} is beyond the reply of {payload_len} bytes")
        if "name" in f:
            if not (isinstance(f["name"], str) and re.fullmatch(r"[a-z][a-z0-9_]*", f["name"])):
                out.append(f'{w}: name {json.dumps(f["name"])} is not lower-case letters, digits and _')
            elif f["name"] in names:
                out.append(f'{w}: the name {f["name"]} is used twice')
            else:
                names.add(f["name"])


def is_opcode(s, event=None):
    """Four lower-case hex digits; with event=True/False also: bit 15 set / clear."""
    return (isinstance(s, str) and re.fullmatch(r"[0-9a-f]{4}", s) is not None
            and (event is None or (int(s, 16) >= 0x8000) == event))


def problems(doc):
    """Everything that is wrong with a document whose notes are dropped already, one line each."""
    if not isinstance(doc, dict):
        return ["the file does not hold a JSON object"]
    out = [f'unknown section "{s}" (the sections are {", ".join(SECTIONS)}; a note starts with _)'
           for s in doc if s not in SECTIONS]
    names = {}                                          # key name or alias -> the key it belongs to
    for section in SECTIONS:
        items = doc.get(section, {})
        if not isinstance(items, dict):
            out.append(f"{section}: not an object")
            continue
        for ident, item in items.items():
            where = f"{section} {ident}"
            if not isinstance(item, dict):
                out.append(f"{where}: not an object")
                continue
            check_common(out, where, item, ALLOWED[section], REQUIRED[section])
            if section == "requests":
                if not is_opcode(ident):
                    out.append(f"{where}: the opcode is not 4 lower-case hex digits")
                elif not is_opcode(ident, event=False):
                    out.append(f"{where}: bit 15 is set - a reply or an event, never a request")
                payload_len = None
                if "reply" in item:
                    try:
                        payload_len = len(reply_bytes(item["reply"]))
                    except ValueError as e:
                        out.append(f"{where}: the reply {e}")
                if "request" in item:
                    check_fields(out, f"{where} request field", item["request"])
                if "fields" in item:
                    check_fields(out, f"{where} field", item["fields"], payload_len)
                continue
            if "fields" in item and section != "keys":
                check_fields(out, f"{where} field", item["fields"])
            if section == "events":
                if not is_opcode(ident):
                    out.append(f"{where}: the opcode is not 4 lower-case hex digits")
                elif not is_opcode(ident, event=True):
                    out.append(f"{where}: bit 15 is clear - a request, not an event")
            elif section == "keys":
                if not ident or ident != "".join(ident.split()):
                    out.append(f"{where}: a key name has no blanks")
                if "event" in item and not is_opcode(item["event"], event=True):
                    out.append(f"{where}: event {json.dumps(item['event'])} is not an event opcode "
                               "(4 lower-case hex digits, bit 15 set)")
                if "code" in item and not (isinstance(item["code"], str) and re.fullmatch(r"[0-9a-f]{2}", item["code"])):
                    out.append(f"{where}: code {json.dumps(item['code'])} is not one byte in lower-case hex")
                aliases = item.get("aliases", [])
                if not (isinstance(aliases, list) and all(isinstance(a, str) and a and a == "".join(a.split())
                                                           for a in aliases)):
                    out.append(f"{where}: aliases is not a list of names")
                    aliases = []
                for n in [ident] + aliases:
                    if n in names:
                        out.append(f'{where}: the name "{n}" is used by key {names[n]} already')
                    names.setdefault(n, ident)
            else:
                if not (re.fullmatch(r"[0-9a-f]{3}|[0-9a-f]{8}", ident)
                        and int(ident, 16) <= (0x7FF if len(ident) == 3 else 0x1FFFFFFF)):
                    out.append(f"{where}: not a CAN id (3 lower-case hex digits up to 7ff, or 8 up to 1fffffff)")
                if "direction" in item and not (isinstance(item["direction"], str) and item["direction"] in DIRECTIONS):
                    out.append(f"{where}: direction {json.dumps(item['direction'])} is not "
                               + " or ".join(f'"{d}"' for d in DIRECTIONS))
    return out


class Pairs(dict):
    """A JSON object as it was read, with the keys that were in it more than once: json keeps the
    last of two equal keys, silently."""

    def __init__(self, pairs):
        super().__init__()
        self.twice = []
        for k, v in pairs:
            if k in self and k not in self.twice:
                self.twice.append(k)
            self[k] = v


def twice(x, where=None):
    """The keys that are there twice in one object, one line each.  Notes may repeat, and nothing
    inside a note is looked at."""
    out = []
    if isinstance(x, dict):
        out = [f'{where or "the file"}: "{k}" is there twice'
               for k in getattr(x, "twice", ()) if not k.startswith("_")]
        for k, v in x.items():
            if not k.startswith("_"):
                k = {"fields": "field", "request": "request field"}.get(k, k)      # as problems() names them
                out += twice(v, f"{where} {k}" if where else k)
    elif isinstance(x, list):
        for n, v in enumerate(x, 1):
            out += twice(v, f"{where} {n}")
    return out


def load(path=SHIPPED):
    """The document as a dict of its four sections, notes dropped.  ValueError when the file cannot
    be used; its text names every problem found, one per line.  (OSError when it cannot be read.)"""
    with open(path, encoding="utf-8") as f:
        try:
            doc = json.load(f, object_pairs_hook=Pairs)
        except ValueError as e:                         # not JSON, not UTF-8
            raise ValueError(f"not JSON ({e})") from None
    found = twice(doc)
    doc = without_notes(doc)
    found += problems(doc)
    if found:
        raise ValueError("\n".join(found))
    return {s: doc.get(s, {}) for s in SECTIONS}


def replies(doc):
    """{opcode: payload} for the requests that have a "reply"."""
    return {int(op, 16): reply_bytes(item["reply"]) for op, item in doc["requests"].items() if "reply" in item}


def key(doc, name):
    """(event opcode, code) of a key, by its name or one of its aliases.  KeyError for an unknown name."""
    for n, k in doc["keys"].items():
        if name == n or name in k.get("aliases", ()):
            return int(k["event"], 16), int(k["code"], 16)
    raise KeyError(name)


def key_names(doc):
    """{event opcode in hex: [names and aliases, in the order of the file]}."""
    out = {}
    for n, k in doc["keys"].items():
        out.setdefault(k["event"], []).extend([n] + k.get("aliases", []))
    return out


# --- command line -----------------------------------------------------------------------------
def opcode_names():
    """Opcode -> name from the two plain tables next to this file; one that cannot be read adds nothing."""
    out = {}
    for table in ("opcodes.json", "events.json"):
        try:
            with open(os.path.join(HERE, table), encoding="utf-8") as f:
                out.update({k.lower(): v for k, v in json.load(f).items() if isinstance(v, str)})
        except (OSError, ValueError, AttributeError):
            pass
    return out


def name_of(section, ident, item, names):
    if section == "keys":
        return f"{item['event']} {item['code']}"
    if section == "can":
        return item["direction"]
    return names.get(ident, "")


def field_statuses(item):
    return [f["status"] for k in ("request", "fields") for f in item.get(k, [])]


def summary(doc):
    """One line per section: how many items, and how many of each status."""
    out = []
    for section in SECTIONS:
        have = [item["status"] for item in doc[section].values()]
        out.append(f"{section:<9}{len(have):>3}   " + ", ".join(f"{s} {have.count(s)}" for s in STATUSES))
    return out


def listing(doc, names, status=None):
    """One line per item.  With a status: the items that have it themselves or in a field."""
    out = []
    for section in SECTIONS:
        for ident, item in doc[section].items():
            inside = field_statuses(item)
            if status is not None and status not in [item["status"]] + inside:
                continue
            other = [f"{inside.count(s)} {s}" for s in STATUSES if s != item["status"] and s in inside]
            text = (f"[fields: {', '.join(other)}] " if other else "") + (item.get("what") or item.get("evidence", ""))
            line = (f"{section:<9}{ident:<10}{name_of(section, ident, item, names):<34} {item['status']:<12}"
                    + textwrap.shorten(text, 72, placeholder=" ..."))
            out.append(line.rstrip())
    return out


def find(doc, ident):
    """[(section, id)] of everything that ident may mean: an opcode or a CAN id (hex, any case, with
    or without 0x), a key name or alias.  A reply's opcode, as the log shows it, finds its request."""
    s = ident.strip().lower()
    h = s[2:] if s.startswith("0x") else s
    found = []
    if re.fullmatch(r"[0-9a-f]{1,8}", h):
        n = int(h, 16)
        found = [(section, k) for section in ("requests", "events", "can") for k in doc[section] if int(k, 16) == n]
        asked = f"{n & 0x7FFF:04x}"
        if 0x8000 <= n <= 0xFFFF and ("events", f"{n:04x}") not in found and asked in doc["requests"]:
            found.append(("requests", asked))
    return found + [("keys", k) for k, v in doc["keys"].items() if s == k or s in v.get("aliases", ())]


def describe(doc, section, ident, names):
    """Everything about one item, as lines for a terminal."""
    item = doc[section][ident]
    out = [f"{KINDS[section]} {ident}  {'' if section == 'keys' else name_of(section, ident, item, names)}".rstrip()]

    def put(label, text, indent=2):
        pad = " " * (indent + 11)
        out.extend(textwrap.wrap(text, 108, initial_indent=" " * indent + f"{label:<11}", subsequent_indent=pad))

    def put_fields(title, fields, who):
        out.append(f"  {title}:")
        for f in fields:
            size = f.get("size", 1)
            at = f"byte {f['at']}" if size == 1 else f"bytes {f['at']}-{f['at'] + size - 1}"
            head = f"{at}{' & ' + f['mask'] if 'mask' in f else ''} ({f['status']}): {f['what']}"
            out.extend(textwrap.wrap(head, 108, initial_indent="    ", subsequent_indent=" " * 6))
            for label, k in ((who, "seen_by"), ("evidence", "evidence")):
                if k in f:
                    put(label, f[k], 6)

    put("status", item["status"])
    if section == "keys":
        put("event", f"{item['event']} {names.get(item['event'], '')}".rstrip())
        put("code", item["code"])
        if item.get("aliases"):
            put("aliases", " ".join(item["aliases"]))
    if "what" in item:
        put("what", item["what"])
    if "reply" in item:
        put("reply", f"{item['reply']}   ({len(reply_bytes(item['reply']))} bytes)")
    for k in ("computed", "evidence", "notes"):
        if k in item:
            put(k, item[k])
    if item.get("request"):
        put_fields("payload of the request", item["request"], "sent by")
    if item.get("fields"):
        put_fields("fields of the reply" if section == "requests" else "fields", item["fields"], "read by")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="protocol.py", description="The protocol knowledge base: check it, look into it.",
                                 epilog="The format of the file is described at the head of this program.")
    ap.add_argument("--file", metavar="PATH", default=SHIPPED, help="another file than protocol.json next to the program")
    ap.add_argument("command", nargs="?", default="check", choices=("check", "list", "show", "key"))
    ap.add_argument("arg", nargs="?", help="list: a status; show: an opcode, a key name or a CAN id; key: a key name")
    args = ap.parse_args(argv)
    if args.command == "check" and args.arg is not None:
        ap.error("check takes no argument")
    if args.command == "show" and args.arg is None:
        ap.error("show <id>: an opcode, a key name or a CAN id")
    if args.command == "list" and args.arg is not None and args.arg not in STATUSES:
        ap.error(f"list [<status>]: the status is one of {', '.join(STATUSES)}")
    try:
        doc = load(args.file)
    except OSError as e:
        print(f"{args.file} cannot be read: {e.strerror or e}", file=sys.stderr)
        return 1
    except ValueError as e:
        lines = str(e).split("\n")
        print(f"{args.file} cannot be used, {len(lines)} problem{'s' if len(lines) > 1 else ''}:", file=sys.stderr)
        for line in lines:
            print("  " + line, file=sys.stderr)
        return 1
    if args.command == "check":
        print("\n".join(summary(doc)))
    elif args.command == "list":
        print("\n".join(listing(doc, opcode_names(), args.arg)))
    elif args.command == "show":
        found = find(doc, args.arg)
        if not found:
            print(f"nothing known about {args.arg!a} (python3 mcu/protocol.py list shows what there is)", file=sys.stderr)
            return 1
        names = opcode_names()
        print("\n\n".join("\n".join(describe(doc, section, ident, names)) for section, ident in found))
    elif args.arg is None:
        for event, keys in key_names(doc).items():
            print(event, " ".join(keys))
    else:
        try:
            print("%04x %02x" % key(doc, args.arg))
        except KeyError:
            print(f"no key {args.arg!a}; the keys are: " + " ".join(n for keys in key_names(doc).values() for n in keys),
                  file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
