"""Turning config text into facts: hostname, loopback, model, site group, plus the text helpers the audit needs.
No file access, no GUI - every function takes plain values and returns plain values, so it is easy to test."""
from __future__ import annotations

import functools
import hashlib
import inspect
import os
import re

# Device info pulled from each config (best-effort guesses - adjust to match your config format).
# Hostname: first match of HOSTNAME_PATTERN in the config (group 1), else the filename without extension.
# Loopback: first match of LOOPBACK_PATTERN (group 1), mask removed.
HOSTNAME_PATTERN = r"^[ \t]*set\s+system\s+host-name\s+(\S+)"
LOOPBACK_PATTERN = r"^[ \t]*set\s+interfaces\s+lo0\s+unit\s+\d+\s+family\s+inet\s+address\s+(\d{1,3}(?:\.\d{1,3}){3})"

# Site grouping, checked in this order:
#  1) Curveball: loopback IP starts with one of these prefixes.
#  2) BWUS: the filename or hostname contains one of BWUS_CODES.
#  3) Everything else: BWI.
CURVEBALL_LOOPBACK_PREFIXES = ("10.111.130.", "10.111.131.")
BWUS_CODES = ("ATL", "DFW", "JFK", "RDU", "LAX", "EWR")
# False: a code counts anywhere in the name (dfw2, dfwces01, mgmtr01.atl3). True: it must not touch other letters
# (stops e.g. 'PLAX' matching LAX, but also won't match names like 'dfwces01' that have no separator).
STRICT_SITE_CODES = False
GROUPS = ("Curveball", "BWUS", "BWI", "All")
REAL_GROUPS = tuple(g for g in GROUPS if g != "All")  # the groups a device can actually belong to
# Curveball model: NPT-1250 everywhere, except CES devices (NPT-1800). A device counts as CES when
# CES_MARKER appears anywhere in its hostname/filename (best guess - adjust if your CES naming differs).
CURVEBALL_MODEL = "NPT-1250"
CURVEBALL_CES_MODEL = "NPT-1800"
CES_MARKER = "CES"
# True: CES must stand alone as a token (ces01.lax1, lax-ces-02) so it can't match inside CLLIs or words like
# ACCESS / SERVICES. False: anywhere in the name.
STRICT_CES = True
_CES_RE = re.compile(rf"(?<![A-Z]){CES_MARKER}(?![A-Z])" if STRICT_CES else CES_MARKER, re.I)
_BWUS_RE = re.compile("|".join(rf"(?<![A-Z]){c}(?![A-Z])" if STRICT_SITE_CODES else c for c in BWUS_CODES), re.I)


# ============ TEXT ============

def decode_bytes(raw: bytes) -> str:
    """Decode file bytes, using BOM to detect UTF-16 instead of guessing."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    return raw.decode("utf-8", errors="replace")  # replace (not drop) bad bytes so lines keep their shape


def looks_binary(raw: bytes) -> bool:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    return b"\x00" in raw[:4096]


def build_matcher(pattern: str, use_regex: bool = False) -> re.Pattern:
    """Compile the search text (plain text or regex). Always case-insensitive."""
    flags = re.IGNORECASE
    return re.compile(pattern if use_regex else re.escape(pattern), flags)


_HOST_RE = re.compile(HOSTNAME_PATTERN, re.IGNORECASE | re.MULTILINE)
_LOOP_RE = re.compile(LOOPBACK_PATTERN, re.IGNORECASE | re.MULTILINE)

# Cisco-style loopback: an 'interface Loopback<N>' block containing 'ip address x.x.x.x ...'
_CISCO_LOOP_RE = re.compile(r"^interface\s+loopback\s*(\d+)\s*$(.*?)(?=^\S|\Z)", re.I | re.M | re.S)
_CISCO_IP_RE = re.compile(r"^[ \t]*ip\s+address\s+(\d{1,3}(?:\.\d{1,3}){3})\b", re.I | re.M)

# Make/model: first pattern that matches wins (best guesses - add the one your configs actually use).
# Group 1 is normalized, e.g. 'WS-C2960XR-48FPD-I' -> 'C2960XR'.
MODEL_PATTERNS = [
    r"^[ \t]*switch\s+\d+\s+provision\s+(\S+)",                 # stack: 'switch 1 provision ws-c2960xr-48fpd-i'
    r"^[ \t]*model\s+number\s*:\s*(\S+)",                        # 'Model number : WS-C2960XR-48FPD-I'
    r"^[ \t]*cisco\s+(\S+)\s+\(.*?\)\s+processor",               # 'cisco WS-C2960XR-48FPD-I (APM86XXX) processor'
    r"^[ \t]*!\s*(?:model|platform|hardware)\s*[:=]\s*(\S+)",     # '! Model: C2960XR'
    r"^[ \t]*license\s+udi\s+pid\s+(\S+)\s+sn\s+\S+",            # 'license udi pid ISR4331/K9 sn FLM232010FX'
    r"^[ \t]*boot\s+system\s+\S*?(c\d{4}[a-z]*|isr\d+|asr\d+|cat\d+k?)[\w-]*",  # from the IOS image filename
]
_MODEL_RES = [re.compile(p, re.I | re.M) for p in MODEL_PATTERNS]


# Serial number as written in the config itself (used only when NetBox has none): Cisco IOS-XE prints one
# 'license udi pid <model> sn <serial>' line per chassis / stack member.
_SERIAL_RE = re.compile(r"^[ \t]*license\s+udi\s+pid\s+\S+\s+sn\s+(\S+)", re.I | re.M)
MAX_CONFIG_SERIALS = 4


def extract_serial(text: str) -> str:
    """Serial number(s) found in the config text, '' if it has none. Several (a stack) are joined with ', '."""
    seen = []
    for m in _SERIAL_RE.finditer(text):
        s = m.group(1).strip().upper()
        if s and s not in seen:
            seen.append(s)
    return ", ".join(seen[:MAX_CONFIG_SERIALS])


def normalize_model(raw: str) -> str:
    raw = raw.upper().replace("WS-", "", 1)
    return re.split(r"[-/,]", raw)[0]


# ============ DEVICE TYPE (Router / Switch / Firewall) ============
# Best guesses from the model name, used when NetBox has no (recognizable) role. First rule that matches wins.
# Not every model is listed: anything not matched stays "Unknown" rather than being guessed wrongly.
MODEL_TYPE_RULES = [
    ("Firewall", r"^(V?SRX|ASA|FPR|FTD|FIREPOWER|PA-?\d|FORTIGATE|FGT?-?\d|NETSCREEN|SSG\d|CHECKPOINT|WATCHGUARD)"),
    ("Router", r"^(NPT|NEPTUNE|MX\d|PTX|ACX|ASR|ISR|NCS|CRS|CSR|C8[2-5]\d\d|C11\d\d|NE\d|7750|7250|SR-?\d)"),  # NPT = Ribbon (Curveball)
    ("Switch", r"^(EX\d|QFX|C?9[2-6]\d\d|C?(2960|3560|3750|3850|3650|4500|6500|6800)|C1000|CBS|WS-C|CATALYST|N[2-9]K|NEXUS|DCS-|IE-?\d)"),
]
_MODEL_TYPE_RES = [(kind, re.compile(rx, re.I)) for kind, rx in MODEL_TYPE_RULES]
# NetBox device roles: words (case-insensitive, whole words) that mean each type. Extra role names can be added in
# config.json as "device_role_map": {"provider edge": "Router"}.
ROLE_WORDS = {
    "Router": {"router", "routers", "rtr", "gateway"},
    "Switch": {"switch", "switches", "sw", "leaf", "spine"},
    "Firewall": {"firewall", "firewalls", "fw"},
}
DEVICE_TYPES = ("Router", "Switch", "Firewall")


def type_from_model(model: str) -> str:
    """Router / Switch / Firewall guessed from a model name, or '' when it is not recognized."""
    m = re.sub(r"^(RIBBON|JUNIPER|CISCO|PALO ALTO|FORTINET)\s+", "", (model or "").strip().upper())
    for kind, rx in _MODEL_TYPE_RES:
        if rx.match(m):
            return kind
    return ""


def type_from_role(role: str, role_map: dict | None = None) -> str:
    """Router / Switch / Firewall from a NetBox device role name, or '' when the role is not recognized."""
    r = (role or "").strip().lower()
    if not r:
        return ""
    for name, kind in (role_map or {}).items():
        if r == str(name).strip().lower() and kind in DEVICE_TYPES:
            return kind
    words = set(re.split(r"[^a-z0-9]+", r))
    for kind, vocab in ROLE_WORDS.items():
        if words & vocab:
            return kind
    return ""


def device_type(role: str, model: str, role_map: dict | None = None) -> str:
    """What the Device Type column shows. NetBox's role wins; the model is the backup, and also checks the role:
    when they disagree the cell says so instead of hiding it ('Router (model suggests Switch)')."""
    from_role, from_model = type_from_role(role, role_map), type_from_model(model)
    if from_role:
        if from_model and from_model != from_role:
            return f"{from_role} (model suggests {from_model})"
        return from_role
    if from_model:
        return from_model
    return f"Unknown (NetBox role: {role})" if (role or "").strip() else "Unknown"


def stem_name(path: str) -> str:
    """Filename without folders. Only real config extensions are stripped, because device names
    contain dots: 'atl3/mgmtr01.atl3' -> 'mgmtr01.atl3', 'x/DVNPIADT634.conf' -> 'DVNPIADT634'."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    base, ext = os.path.splitext(name)
    return base if ext.lower() in (".conf", ".txt", ".cfg", ".config", ".log") else name


_SET_LINE = re.compile(r"set\s+\S")          # a display-set line: 'set' at the very start of the line
_COMMENTED_SET = re.compile(r"#\s*set\s+\S")  # a commented one, e.g. '#set version V9.1.00411' just before the run
MAX_LEAD_IN = 3                                # how many of those can lead the section in
SET_RUN = 3                                    # this many in a row starts the display-set section
MIN_BRACE_LINES = 3                            # and the text before it must look like bracketed (Juniper) config


def find_display_set_start(lines: list[str], marker: str = "") -> int | None:
    """Many device files hold the same config twice: first the bracketed Juniper style (system { ... }), then the
    'display set' style (one 'set ...' line per setting). Returns the 0-based index of the first line of the
    display-set part, or None when the file is only one of the two (then there is nothing to split).
    marker: an optional regex (config.json 'display_set_marker') for the line that starts the display-set part;
    without it the start is the first run of 3+ lines beginning 'set ' that follows bracketed config (plus up to
    3 commented 'set' lines right before it, such as '#set version V9.1.00411')."""
    if marker:
        try:
            rx = re.compile(marker, re.I)
        except re.error:
            rx = None                          # a bad pattern must not break viewing: use the automatic rule
        if rx:
            for i, ln in enumerate(lines):
                if rx.search(ln):
                    return i if 0 < i < len(lines) else None
            return None
    braces = 0
    for i, ln in enumerate(lines):
        if ln.rstrip().endswith("{"):
            braces += 1
        elif (braces >= MIN_BRACE_LINES and _SET_LINE.match(ln)
              and all(_SET_LINE.match(x) for x in lines[i + 1:i + SET_RUN])
              and len(lines[i + 1:i + SET_RUN]) == SET_RUN - 1):
            lead = 0                           # '#set version ...' belongs to the display-set half, not the Juniper one
            while lead < MAX_LEAD_IN and i - 1 > 0 and _COMMENTED_SET.match(lines[i - 1]):
                i -= 1
                lead += 1
            return i
    return None


def pick_section(text: str, show_set: bool, marker: str = "") -> tuple[str, int, bool]:
    """(text to show, lines before it in the file, whether the file has two halves at all). Files with one style only
    come back whole. Used by Compare; the config viewer does the same with its own copy of the lines."""
    lines = text.splitlines()
    b = find_display_set_start(lines, marker)
    if b is None:
        return text, 0, False
    return ("\n".join(lines[b:]), b, True) if show_set else ("\n".join(lines[:b]), 0, True)


def extract_info(path: str, text: str) -> tuple[str, str, str]:
    """Returns (hostname, loopback_ip, model). Falls back to filename / '' / '' when not found."""
    h = _HOST_RE.search(text)
    loop = ""
    for l in _LOOP_RE.finditer(text):  # Junos 'set interfaces lo0 ...' (127.x is the host loopback, not the device IP)
        if not l.group(1).startswith("127."):
            loop = l.group(1)
            break
    if not loop:  # Cisco: prefer Loopback0, else the first loopback that has an IP
        found = []
        for m in _CISCO_LOOP_RE.finditer(text):
            ip = _CISCO_IP_RE.search(m.group(2))
            if ip and not ip.group(1).startswith("127."):
                found.append((int(m.group(1)), ip.group(1)))
        if found:
            loop = sorted(found)[0][1]
    model = ""
    if loop.startswith(CURVEBALL_LOOPBACK_PREFIXES):  # Curveball: fixed models, no config lookup
        name = ((h.group(1) if h else "") + " " + stem_name(path)).upper()
        model = CURVEBALL_CES_MODEL if _CES_RE.search(name) else CURVEBALL_MODEL
    else:  # Cisco (BWUS/BWI): read the model from the config
        for rx in _MODEL_RES:
            m = rx.search(text)
            if m:
                model = normalize_model(m.group(1))
                break
    return (h.group(1) if h else stem_name(path)), loop, model


def classify(host: str, loop: str, path: str) -> str:
    """'Curveball' / 'BWUS' / 'BWI' from a device's hostname, loopback and file path (pure: no result object needed)."""
    if loop.startswith(CURVEBALL_LOOPBACK_PREFIXES):
        return "Curveball"
    if any(_BWUS_RE.search(name) for name in (host, stem_name(path))):
        return "BWUS"
    return "BWI"


_CACHE_VERSION = 1


@functools.lru_cache(maxsize=None)
def parser_signature() -> str:
    """Changes whenever the parsing rules OR the parsing code change, which invalidates the device cache."""
    parts = [_CACHE_VERSION, HOSTNAME_PATTERN, LOOPBACK_PATTERN, MODEL_PATTERNS, _CISCO_LOOP_RE.pattern,
             _CISCO_IP_RE.pattern, CURVEBALL_LOOPBACK_PREFIXES, CURVEBALL_MODEL, CURVEBALL_CES_MODEL,
             CES_MARKER, STRICT_CES, _SERIAL_RE.pattern, MAX_CONFIG_SERIALS]
    for fn in (extract_info, extract_serial, normalize_model, stem_name, decode_bytes, looks_binary, classify):
        try:
            parts.append(inspect.getsource(fn))
        except (OSError, TypeError):  # no source available (e.g. packaged): fall back to the bytecode
            parts.append(fn.__code__.co_code.hex())
    return hashlib.md5(repr(parts).encode()).hexdigest()
