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
HOSTNAME_PATTERN = r"^\s*set\s+system\s+host-name\s+(\S+)"
LOOPBACK_PATTERN = r"^\s*set\s+interfaces\s+lo0\s+unit\s+\d+\s+family\s+inet\s+address\s+(\d{1,3}(?:\.\d{1,3}){3})"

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
_CISCO_IP_RE = re.compile(r"^\s*ip\s+address\s+(\d{1,3}(?:\.\d{1,3}){3})\b", re.I | re.M)

# Make/model: first pattern that matches wins (best guesses - add the one your configs actually use).
# Group 1 is normalised, e.g. 'WS-C2960XR-48FPD-I' -> 'C2960XR'.
MODEL_PATTERNS = [
    r"^\s*switch\s+\d+\s+provision\s+(\S+)",                 # stack: 'switch 1 provision ws-c2960xr-48fpd-i'
    r"^\s*model\s+number\s*:\s*(\S+)",                        # 'Model number : WS-C2960XR-48FPD-I'
    r"^\s*cisco\s+(\S+)\s+\(.*?\)\s+processor",               # 'cisco WS-C2960XR-48FPD-I (APM86XXX) processor'
    r"^\s*!\s*(?:model|platform|hardware)\s*[:=]\s*(\S+)",     # '! Model: C2960XR'
    r"^\s*boot\s+system\s+\S*?(c\d{4}[a-z]*|isr\d+|asr\d+|cat\d+k?)[\w-]*",  # from the IOS image filename
]
_MODEL_RES = [re.compile(p, re.I | re.M) for p in MODEL_PATTERNS]


def normalize_model(raw: str) -> str:
    raw = raw.upper().replace("WS-", "", 1)
    return re.split(r"[-/,]", raw)[0]


def stem_name(path: str) -> str:
    """Filename without folders. Only real config extensions are stripped, because device names
    contain dots: 'atl3/mgmtr01.atl3' -> 'mgmtr01.atl3', 'x/DVNPIADT634.conf' -> 'DVNPIADT634'."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    base, ext = os.path.splitext(name)
    return base if ext.lower() in (".conf", ".txt", ".cfg", ".config", ".log") else name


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
             CES_MARKER, STRICT_CES]
    for fn in (extract_info, normalize_model, stem_name, decode_bytes, looks_binary, classify):
        try:
            parts.append(inspect.getsource(fn))
        except (OSError, TypeError):  # no source available (e.g. packaged): fall back to the bytecode
            parts.append(fn.__code__.co_code.hex())
    return hashlib.md5(repr(parts).encode()).hexdigest()
