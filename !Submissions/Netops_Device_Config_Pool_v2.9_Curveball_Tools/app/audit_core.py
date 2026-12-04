"""The audit engine: walk the config folder, search every file, remember what it learned.
Parsing lives in parse.py, git in gitsync.py, spreadsheets in export.py, settings in settings.py."""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import settings
from parse import (build_matcher, decode_bytes, extract_info, extract_serial, looks_binary, parser_signature,
                   stem_name)
from results import AuditResult
from settings import (ALLOWED_EXTENSIONS, DEVICE_CACHE, NETBOX_CACHE, READ_WORKERS, IGNORED_EXTENSIONS,
                      TEXT_CACHE_MB)


log = logging.getLogger("audit_gui.core")


def _read_file(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _raiser(ex):
    def read():
        raise ex
    return read


def _iter_folder(folder: str):
    """Yield (relative_name, size, mtime_ns, read_fn) for every file, skipping .git.
    Size and mtime come from the scandir entry itself - no second stat per file.
    A folder or file that can't be read is yielded as an entry whose read raises, so it lands in the Errors
    tab instead of aborting the whole audit."""
    if not os.path.isdir(folder):  # an empty walk would look like an empty repo
        raise FileNotFoundError(f"Config folder not found: {folder}")
    found, stack, cut = [], [folder], len(folder)

    def rel(path):
        return path[cut:].lstrip("\\/").replace("\\", "/")

    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError as ex:
            found.append((rel(d) + "/", 1, None, _raiser(ex)))
            continue
        with it:
            while True:
                try:
                    e = next(it)
                except StopIteration:
                    break
                except OSError as ex:  # listing failed part-way
                    found.append((rel(d) + "/", 1, None, _raiser(ex)))
                    break
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name != ".git":
                            stack.append(e.path)
                    elif e.is_file():
                        st = e.stat()
                        found.append((rel(e.path), st.st_size, st.st_mtime_ns,
                                      (lambda p=e.path: _read_file(p))))
                except OSError as ex:
                    found.append((rel(e.path), 1, None, _raiser(ex)))
    found.sort(key=lambda t: t[0])
    yield from found


def load_device_cache(folder: str, path: str | None = None) -> dict:
    """Hostname/loopback/model remembered from earlier scans: {path: {m: mtime_ns, s: size, i: [...]}}."""
    try:
        with open(path or DEVICE_CACHE, encoding="utf-8") as fh:
            data = json.load(fh)
        if (data.get("sig") == parser_signature() and data.get("root") == os.path.normcase(os.path.abspath(folder))
                and isinstance(data.get("files"), dict)):
            return data["files"]
    except FileNotFoundError:
        pass  # first run
    except (OSError, ValueError, AttributeError) as e:
        log.info("Device cache unreadable (%s) - rebuilding it", e)
    return {}


def save_device_cache(folder: str, files: dict, path: str | None = None) -> None:
    path = path or DEVICE_CACHE
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump({"sig": parser_signature(), "root": os.path.normcase(os.path.abspath(folder)), "files": files}, fh)
        os.replace(path + ".tmp", path)  # atomic: a half-written cache is never seen
    except OSError as e:
        log.warning("Could not save the device cache (%s) - scans will be slower next time", e)


class AuditCanceled(Exception):
    """The user canceled a running audit."""


class _TextCache:
    """Decoded file text kept between audits in this process, so a repeat audit never touches the disk
    (antivirus scans every open on Windows). {name: (mtime_ns, size, text, cost)}, validated by mtime+size
    like the device cache. Capped by total memory; it fills until full and then stops adding (no eviction),
    so a repo bigger than the cap keeps a steady hit rate instead of thrashing."""

    def __init__(self, max_bytes):
        self.max, self._d, self._bytes, self._lock = max_bytes, {}, 0, threading.Lock()

    def get(self, name, mtime, size):
        e = self._d.get(name)
        if e and mtime is not None and e[0] == mtime and e[1] == size:
            return e[2]
        return None

    def put(self, name, mtime, size, text):
        if self.max <= 0 or mtime is None:
            return
        cost = sys.getsizeof(text)
        with self._lock:
            old = self._d.pop(name, None)  # replaces a stale copy of a changed file
            if old:
                self._bytes -= old[3]
            if self._bytes + cost <= self.max:
                self._d[name] = (mtime, size, text, cost)
                self._bytes += cost

    def prune(self, keep):
        """Forget files that no longer exist."""
        with self._lock:
            for n in [n for n in self._d if n not in keep]:
                self._bytes -= self._d.pop(n)[3]

    def stats(self):
        return len(self._d), self._bytes


TEXT_CACHE = _TextCache(TEXT_CACHE_MB * 1024 * 1024)


def _unpack_info(i) -> tuple[str, str, str, str]:
    """A cache entry's [host, loop, model(, serial)] as four values (entries from older versions have no serial)."""
    host, loop, model, *rest = i
    return host, loop, model, (rest[0] if rest else "")


def _fresh(entry, size, mtime):
    return bool(entry) and mtime is not None and entry.get("m") == mtime and entry.get("s") == size


def _audit(entries, matcher, allowed_ext, literal=False, info_cache=None, workers=None, cancel=None,
           text_cache=None) -> tuple[AuditResult, dict]:
    """Returns (result, new device cache). matcher=None: just list devices (no search). literal=True: the matcher is plain text, so a quick
    whole-file test lets us skip splitting the lines of every device that can't match. info_cache: remembered hostname/loopback/model for unchanged files.
    cancel (threading.Event): checked before every file; raises AuditCanceled. text_cache: _TextCache or None."""
    result = AuditResult(audited=matcher is not None)
    cache, new_cache, todo, seen = info_cache or {}, {}, [], set()
    for name, size, mtime, read in entries:
        seen.add(name)
        ext = os.path.splitext(name)[1].lower()
        if ext in IGNORED_EXTENSIONS or os.path.basename(name).lower() in IGNORED_EXTENSIONS:
            continue  # repo housekeeping (catalog-info.yaml, README.md, .gitkeep ...): not a device, not listed
        if allowed_ext is not None and ext not in allowed_ext:
            result.skipped.append((name, f"extension '{ext}' not in allowed list"))
            continue
        if size == 0:
            result.empty.append(name)
            continue
        e = cache.get(name)
        e = e if _fresh(e, size, mtime) else None
        if e and e.get("bin"):  # known binary: don't even open it
            result.skipped.append((name, "binary content"))
            new_cache[name] = e
            continue
        if e and matcher is None:  # device scan of an unchanged file: nothing to read at all
            host, loop, model, serial = _unpack_info(e["i"])
            result.info[name], result.models[name] = (host, loop), model
            if serial:
                result.config_serials[name] = serial
            result.devices.append(name)
            new_cache[name] = e
            continue
        todo.append((name, size, mtime, read, e))

    def work(item):
        name, size, mtime, read, e = item
        if cancel is not None and cancel.is_set():
            return ("cancel", name)
        text = text_cache.get(name, mtime, size) if text_cache else None
        if text is None:
            try:
                raw = read()
            except Exception as ex:
                return ("err", name, str(ex))
            if looks_binary(raw):
                return ("bin", name, size, mtime)
            text = decode_bytes(raw)
            if text_cache:
                text_cache.put(name, mtime, size, text)
        info = _unpack_info(e["i"]) if e else (*extract_info(name, text), extract_serial(text))
        hits = []
        if matcher is not None and not (literal and not matcher.search(text)):
            hits = [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1) if matcher.search(line)]
        return ("ok", name, info, hits, size, mtime)

    with ThreadPoolExecutor(max_workers=workers or READ_WORKERS) as pool:
        outcomes = list(pool.map(work, todo))
    if cancel is not None and cancel.is_set():
        raise AuditCanceled()
    if text_cache:
        text_cache.prune(seen)
    for o in outcomes:
        name = o[1]
        if o[0] == "err":
            result.errors.append((name, o[2]))
        elif o[0] == "bin":
            result.skipped.append((name, "binary content"))
            new_cache[name] = {"m": o[3], "s": o[2], "bin": 1}
        else:
            _, _, (host, loop, model, serial), hits, size, mtime = o
            result.info[name], result.models[name] = (host, loop), model
            if serial:
                result.config_serials[name] = serial
            result.devices.append(name)
            if matcher is not None:
                if hits:
                    result.matched.append((name, hits))
                else:
                    result.missing.append(name)
            new_cache[name] = {"m": mtime, "s": size, "i": [host, loop, model, serial]}
    return result, new_cache


def audit_folder(folder: str, pattern: str, allowed_ext=ALLOWED_EXTENSIONS, cancel=None,
                 text_cache: _TextCache | None = None) -> AuditResult:
    result, _ = _audit(_iter_folder(folder), build_matcher(pattern), allowed_ext,
                       literal=True, info_cache=load_device_cache(folder), cancel=cancel,
                       text_cache=text_cache)
    return result


def load_netbox(path: str = NETBOX_CACHE) -> dict | None:
    """Cache written by netbox_sync.py, or None if it hasn't been run."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None  # never synced
    except (OSError, ValueError) as e:
        log.warning("NetBox cache unreadable (%s) - ignoring it until the next NetBox sync", e)
        return None
    if isinstance(data, dict) and isinstance(data.get("devices"), dict):
        return data
    log.warning("NetBox cache has an unexpected format - ignoring it until the next NetBox sync")
    return None


def _apply_one(view: AuditResult, p: str, host: str, loop: str, d: dict) -> None:
    view.info[p] = (host, d.get("ip") or loop)
    if d.get("model"):
        view.models[p] = d["model"]
    if d.get("serial"):                       # blank in NetBox (older cache, or just not filled in): stays blank
        view.serials[p] = d["serial"]
    if d.get("role"):
        view.roles[p] = d["role"]


def apply_netbox(result: AuditResult, nb: dict | None) -> tuple[AuditResult, int]:
    """NetBox's device type, primary IPv4 and serial number for BWUS/BWI devices (Curveball devices are left alone).
    Matches on filename, then hostname. Returns (view, devices updated). The result you pass in is NOT modified: the
    view has its own copy of info/models/serials, so a later NetBox sync that dropped a device or its IP can't leave the old
    NetBox values behind - apply again to the original and you get the current answer."""
    if not nb:
        return result, 0
    view = dataclasses.replace(result, info=dict(result.info), models=dict(result.models),
                               serials=dict(result.serials), roles=dict(result.roles), via_ip=set(), nb_matched=set())
    devs, n = nb.get("devices", {}), 0
    ip_index: dict[str, dict | None] = {}          # primary IPv4 -> NetBox device; None when two devices share it
    for d in devs.values():
        if d.get("ip"):
            ip_index[d["ip"]] = None if d["ip"] in ip_index else d
    by_ip = []                                     # name matches first, so a device already claimed by name is never
    taken = set()                                  # also handed to another config that merely has the same loopback
    for p, (host, loop) in result.info.items():
        if result.group_for(p) == "Curveball":  # judged on the original loopback, not an overridden one
            continue
        d = devs.get(stem_name(p).lower()) or devs.get((host or "").lower())
        if d:
            taken.add(id(d))
            _apply_one(view, p, host, loop, d)
            view.nb_matched.add(p)
            n += 1
        elif loop:
            by_ip.append((p, host, loop))
    for p, host, loop in by_ip:                    # names differ (FRA1-MGMTR-01 vs mgmtr01.fra1): try the loopback address
        d = ip_index.get(loop)
        if d and id(d) not in taken:
            view.via_ip.add(p)
            view.nb_matched.add(p)
            _apply_one(view, p, host, loop, d)
            n += 1
    return view, n


def netbox_device_names(result: AuditResult) -> list[str]:
    """The names to ask NetBox about: every BWUS/BWI device in the result, by file name and by hostname - the same
    two keys apply_netbox matches on. Curveball devices are skipped (NetBox never overrides them)."""
    names = set()
    for p in result.devices:
        if result.group_for(p) == "Curveball":
            continue
        names.add(stem_name(p).lower())
        host = (result.info_for(p)[0] or "").lower()
        if host:
            names.add(host)
    return sorted(names)


_SITE_RE = re.compile(r"^(.+?)\d{3}(?:-[A-Za-z0-9]+)?$")
_SITE_TYPE_RE = re.compile(r"\b(east|west)\W*(single|dual)\b", re.I)


def site_name(host: str) -> str:
    """The NetBox site of a Curveball device: the hostname without its 3-digit LATA (MDLDTXMU542 -> MDLDTXMU).
    A trailing '-A' / '-B' (CHCGILWB358-B) is ignored. '' when the name does not end that way (e.g. ces01.lax1)."""
    m = _SITE_RE.match((host or "").strip())
    return m.group(1).upper() if m else ""


_SITE_CITY_RE = re.compile(r"\b(jfk|atl|dfw|lax)\b", re.I)
_CITY_TYPE = {"jfk": "East-Single", "atl": "East-Single", "dfw": "West-Single", "lax": "West-Single"}


def site_type(group: str) -> str:
    """'East-Dual' / 'East-Single' / 'West-Dual' / 'West-Single' from the NetBox site group name ('Curveball East-Dual').
    A group named for a city gives its type: JFK or ATL = East-Single, DFW or LAX = West-Single.
    '' when the group name does not say."""
    m = _SITE_TYPE_RE.search(group or "")
    if m:
        return f"{m.group(1).capitalize()}-{m.group(2).capitalize()}"
    c = _SITE_CITY_RE.search(group or "")
    return _CITY_TYPE[c.group(1).lower()] if c else ""


def netbox_site_names(result: AuditResult) -> list[str]:
    """The NetBox site names to ask about: one per Curveball device (several devices can share a site)."""
    return sorted({site_name(result.info_for(p)[0]) for p in result.devices if result.group_for(p) == "Curveball"} - {""})


def netbox_curveball_hosts(result: AuditResult) -> list[str]:
    """The Curveball hostnames to look up in NetBox for their interface descriptions (Circuit IDs)."""
    return sorted({(result.info_for(p)[0] or "").strip() for p in result.devices
                   if result.group_for(p) == "Curveball"} - {""})


def netbox_ip_candidates(result: AuditResult) -> list[tuple[tuple[str, ...], str]]:
    """One entry per BWUS/BWI device: ((file name, hostname), loopback), loopback '' when the config has none. The sync
    uses it to ask about a device only when none of its names matched, and to look up a loopback only then."""
    out = []
    for p in result.devices:
        if result.group_for(p) == "Curveball":
            continue
        host, loop = result.info_for(p)
        out.append(((stem_name(p).lower(), (host or "").lower()), loop))
    return out


def read_config(rel_path: str, folder: str | None = None) -> str:
    """Full text of one device config from the local clone."""
    full = os.path.join(folder or settings.LOCAL_REPO_DIR, rel_path)
    with open(full, "rb") as fh:
        raw = fh.read()
    if looks_binary(raw):
        raise ValueError("This file looks binary, not a text config")
    return decode_bytes(raw)


def scan_devices(folder: str, allowed_ext=ALLOWED_EXTENSIONS) -> AuditResult:
    """Lists every device (hostname/loopback/model) without searching for a line (result.audited is False).
    Unchanged files are served from the device cache, so only new/changed files are opened."""
    old = load_device_cache(folder)
    result, fresh = _audit(_iter_folder(folder), None, allowed_ext, info_cache=old)
    if fresh != old:
        save_device_cache(folder, fresh)  # also drops entries for files that no longer exist
    return result


def audit_folder_cancelable(folder: str, pattern: str, cancel) -> AuditResult:
    """Audit that stops as soon as cancel (a threading.Event) is set. Plain-text search can't get stuck, so it runs right
    here in the calling thread (the in-memory text cache applies)."""
    return audit_folder(folder, pattern, cancel=cancel, text_cache=TEXT_CACHE)


