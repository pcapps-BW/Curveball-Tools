"""NetBox pull (read-only). Saves device type, primary IPv4 and serial number per device to netbox_cache.json,
which the app picks up for BWUS/BWI devices. The GUI's "Sync device info from NetBox" button uses run_sync() and
asks NetBox only about the devices in the repo (in batches of names). Run directly, this file pulls every device:

    python netbox_sync.py https://your-netbox-url

Token: you are prompted every time (hidden). It is never saved anywhere.
"""
from __future__ import annotations

import getpass
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import settings
from settings import NETBOX_CACHE as OUT  # one definition of where the cache lives

log = logging.getLogger("audit_gui.netbox")


def _same_host_next(base: str, nxt: str) -> str:
    """The API token must only ever go to the host you typed. A 'next' page link on the same host is followed
    (re-pointed at your scheme and port, since NetBox behind a proxy often reports http:// or an internal port);
    a link to any other host is refused."""
    b, n = urllib.parse.urlsplit(base), urllib.parse.urlsplit(nxt)
    if (n.hostname or "").lower() != (b.hostname or "").lower():
        raise RuntimeError(f"NetBox sent a next-page link to a different host ({n.hostname}); not sending the API "
                           f"token there. Check the NetBox URL / its BASE_URL setting.")
    return urllib.parse.urlunsplit((b.scheme, b.netloc, n.path, n.query, ""))


URL_BUDGET = 3000  # characters of name filters per request: under the 4 KB request-line limit some proxies / load balancers have


class FilterNotHonored(Exception):
    """This NetBox ignored (or rejected) the name filter, so asking by name would just return everything."""


class SyncCanceled(Exception):
    """The user pressed Cancel; raised between requests."""


def _get_json(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Token {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def _timed_get(url: str, token: str, what: str, note=None, cancel=None) -> dict:
    """One request, with the screen told what is being waited for and the time it took written to the log
    (so a slow NetBox shows which request was slow). Never logs the URL's token (it is in a header, not the URL)."""
    if note:
        note(f"waiting for NetBox: {what}")
    if cancel is not None and cancel.is_set():            # checked last, so a Cancel pressed just now still wins
        raise SyncCanceled()
    t0 = time.time()
    try:
        page = _get_json(url, token)
    except Exception as e:  # noqa: BLE001 - logged, then raised unchanged
        log.warning("NetBox request failed after %.1fs (%s): %s: %s", time.time() - t0, what, type(e).__name__, e)
        raise
    log.info("NetBox request ok in %.1fs (%s): %d device(s) in this page, count=%s",
             time.time() - t0, what, len(page.get("results", [])), page.get("count"))
    return page


def fetch_all(base: str, token: str, progress=None, note=None, cancel=None) -> list[dict]:
    """Walk NetBox's paginated /api/dcim/devices/ list (GET only). progress(fetched, total) is optional."""
    url = f"{base.rstrip('/')}/api/dcim/devices/?limit=500"
    devices, n = [], 0
    while url:
        n += 1
        page = _timed_get(url, token, f"page {n} of all devices (500 per page)", note, cancel)
        devices.extend(page["results"])
        if progress:
            progress(len(devices), page.get("count", 0))
        url = _same_host_next(base, page["next"]) if page.get("next") else None
    return devices


def _batches(names: list[str], budget: int = URL_BUDGET):
    batch, size = [], 0
    for n in names:
        cost = len(urllib.parse.quote(n)) + 12            # '&name__ie=' plus the name
        if batch and size + cost > budget:
            yield batch
            batch, size = [], 0
        batch.append(n)
        size += cost
    if batch:
        yield batch


DEVICES_PATH = "/api/dcim/devices/"
VMS_PATH = "/api/virtualization/virtual-machines/"


def fetch_by_names(base: str, token: str, names: list[str], progress=None, budget: int = URL_BUDGET,
                   note=None, cancel=None, path: str = DEVICES_PATH, label: str = "request"):
    """Ask NetBox only about these device names (case-insensitive exact match, many per request).
    Returns (devices, number_of_requests). Raises FilterNotHonored if the server does not apply the filter.
    path picks the list to ask (devices, or virtual machines)."""
    devices, requests, done = [], 0, 0
    batches = list(_batches(names, budget))
    for b, batch in enumerate(batches, 1):
        query = urllib.parse.urlencode([("limit", 500)] + [("name__ie", n) for n in batch])
        url = f"{base.rstrip('/')}{path}?{query}"
        what = f"{label} {b} of {len(batches)} ({len(batch)} names, {done} of {len(names)} done)"
        while url:
            try:
                page = _timed_get(url, token, what, note, cancel)
            except urllib.error.HTTPError as e:
                if requests == 0 and e.code in (400, 414):   # filter unknown to this NetBox / request line too long for a proxy
                    raise FilterNotHonored() from e
                raise
            requests += 1
            if requests == 1 and page.get("count", 0) > max(500, 5 * len(batch)):
                raise FilterNotHonored()                # an ignored filter returns the whole database
            devices.extend(page["results"])
            url = _same_host_next(base, page["next"]) if page.get("next") else None
        done += len(batch)
        if progress:
            progress(done, len(names))
    return devices, requests


def _host(address: str | None) -> str:
    """'10.1.1.1/32' -> '10.1.1.1'."""
    return (address or "").split("/")[0].strip()


def fetch_by_ips(base: str, token: str, ips: list[str], note=None, cancel=None):
    """Devices whose NetBox *primary IPv4* is one of these addresses (for devices whose NetBox name differs from the
    name in their config). Two steps: find the IP address records, then fetch the devices they are assigned to.
    A device is only accepted when its primary IPv4 really is that address, and an address that points at two devices
    is skipped (never guess). Returns (device dicts, {ip: device name}). Raises FilterNotHonored if this NetBox
    ignores the address filter (it would return every IP address)."""
    wanted = sorted(set(ips))
    ip_devices: dict[str, set] = {}
    batches = list(_batches([f"{ip}" for ip in wanted], budget=URL_BUDGET // 2))     # each address is sent twice below
    for b, batch in enumerate(batches, 1):
        # NetBox versions differ on whether a bare address matches '10.1.1.1/32', so ask for both forms
        query = urllib.parse.urlencode([("limit", 500)] + [("address", a) for ip in batch for a in (ip, ip + "/32")])
        url = f"{base.rstrip('/')}/api/ipam/ip-addresses/?{query}"
        what = f"IP lookup {b} of {len(batches)} ({len(batch)} addresses)"
        first = True
        while url:
            try:
                page = _timed_get(url, token, what, note, cancel)
            except urllib.error.HTTPError as e:
                if first and e.code in (400, 414):
                    raise FilterNotHonored() from e
                raise
            if first and page.get("count", 0) > max(500, 10 * len(batch)):
                raise FilterNotHonored()                      # an ignored filter returns every address in NetBox
            first = False
            for r in page["results"]:
                host = _host(r.get("address"))
                if host not in wanted:                         # a looser match on the server side is ignored here
                    continue
                obj = r.get("assigned_object") or r.get("interface") or {}      # NetBox 3.x/4.x / older
                dev_id = (obj.get("device") or {}).get("id")
                if dev_id:
                    ip_devices.setdefault(host, set()).add(dev_id)
            url = _same_host_next(base, page["next"]) if page.get("next") else None
    ids = sorted({i for s in ip_devices.values() for i in s})
    fetched: dict = {}
    for k in range(0, len(ids), 150):
        chunk = ids[k:k + 150]
        query = urllib.parse.urlencode([("limit", 500)] + [("id", i) for i in chunk])
        url = f"{base.rstrip('/')}/api/dcim/devices/?{query}"
        while url:
            page = _timed_get(url, token, f"fetching {len(chunk)} devices found by IP", note, cancel)
            for d in page["results"]:
                fetched[d.get("id")] = d
            url = _same_host_next(base, page["next"]) if page.get("next") else None
    devices, found = [], {}
    for host, dev_ids in sorted(ip_devices.items()):
        good = [fetched[i] for i in dev_ids if i in fetched and _host((fetched[i].get("primary_ip4") or {}).get("address")) == host]
        if len(good) == 1:
            devices.append(good[0])
            found[host] = (good[0].get("name") or "").strip().lower()
        else:
            log.info("IP %s not used: %d device(s) have it as their primary IPv4", host, len(good))
    return devices, found


def simplify(d):
    dt = d.get("device_type") or {}
    ip = (d.get("primary_ip4") or {}).get("address") or ""
    return {
        "model": dt.get("model") or "",
        "make": (dt.get("manufacturer") or {}).get("name") or "",
        "ip": ip.split("/")[0],  # drop the /mask
        "serial": (d.get("serial") or "").strip(),   # NetBox's "Serial Number" - mostly filled in for BWUS / BWI
        # NetBox 4 calls it "role", NetBox 3.5 and older "device_role"; the name is what the Device Type column reads
        "role": ((d.get("role") or d.get("device_role") or {}).get("name") or "").strip(),
        "site": (d.get("site") or {}).get("name") or "",
        "status": (d.get("status") or {}).get("value") or "",
    }


def run_sync(base, token, progress=None, out=OUT, names=None, note=None, cancel=None, ips=None):
    """Pull device info and write the cache. Returns a summary dict. Raises urllib errors on failure.
    names=None pulls every device in NetBox; a list of names asks only about those devices (and quietly falls back
    to pulling everything if this NetBox does not support the name filter). note(text) says what is being waited
    for; cancel is a threading.Event checked before each request (SyncCanceled is raised).
    ips: [(names, loopback ip or "")] for the repo's devices. Only a device none of whose names matched is asked
    about in the Virtual Machines list, and then (if it has a loopback) looked up by that address (matched against
    NetBox's primary IPv4)."""
    mode, requests = "all devices", None
    ip_asked = ip_found = vm_asked = vm_found = 0
    ip_error = vm_error = ""
    if names is None:
        raw = fetch_all(base, token, progress, note, cancel)
    else:
        try:
            raw, requests = fetch_by_names(base, token, sorted(set(names)), progress, note=note, cancel=cancel)
            mode = "repo devices only"
        except FilterNotHonored:
            log.warning("NetBox did not apply the name filter - pulling every device instead")
            raw = fetch_all(base, token, progress, note, cancel)
            mode = "all devices (this NetBox did not accept the name filter)"
    have = {(d.get("name") or "").strip().lower() for d in raw}
    if names is not None and mode == "repo devices only":    # a full pull has no names to look up
        # Virtual machines (e.g. firewalls kept as VMs in NetBox) are a separate list: ask it only about the names
        # the device list did not know.
        if ips is not None:                                  # per device: ask only when none of its names matched
            todo = {n for group, _ip in ips if not any(n2 in have for n2 in group) for n in group if n}
        else:
            todo = {n for n in names if n and n not in have}
        todo_names = sorted(todo)
        vm_asked = len(todo_names)
        if todo_names:
            try:
                vms, _ = fetch_by_names(base, token, todo_names, note=note, cancel=cancel, path=VMS_PATH,
                                        label="VM lookup")
                raw = raw + vms
                have |= {(d.get("name") or "").strip().lower() for d in vms}
                vm_found = len({(d.get("name") or "").strip().lower() for d in vms})
            except SyncCanceled:
                raise
            except FilterNotHonored:
                vm_error = "this NetBox did not accept the VM name filter"
                log.warning("VM lookup skipped: %s", vm_error)
            except Exception as e:  # noqa: BLE001 - the device results are still good; say so and carry on
                vm_error = f"VM lookup failed ({type(e).__name__})"
                log.warning("VM lookup failed: %s: %s", type(e).__name__, e)
    if ips and mode == "repo devices only":                  # a full pull already has every device, nothing to look up
        todo = sorted({ip for names_, ip in ips if ip and not any(n in have for n in names_)})
        ip_asked = len(todo)
        if todo:
            try:
                extra, found = fetch_by_ips(base, token, todo, note, cancel)
                raw = raw + extra
                ip_found = len(found)
            except SyncCanceled:
                raise
            except FilterNotHonored:
                ip_error = "this NetBox did not accept the IP address filter"
                log.warning("IP lookup skipped: %s", ip_error)
            except Exception as e:  # noqa: BLE001 - the name results are still good; say so and carry on
                ip_error = f"IP lookup failed ({type(e).__name__})"
                log.warning("IP lookup failed: %s: %s", type(e).__name__, e)
    devices, dupes = {}, 0
    for d in raw:
        name = (d.get("name") or "").strip().lower()
        if not name:
            continue
        dupes += name in devices  # same name at two sites: last one wins
        devices[name] = simplify(d)
    fetched_at = datetime.now().isoformat(timespec="seconds")
    with open(out + ".tmp", "w", encoding="utf-8") as fh:  # temp file + replace: a crash never leaves a half cache
        json.dump({"_meta": {"fetched_at": fetched_at, "url": base, "count": len(devices), "mode": mode},
                   "devices": devices}, fh, indent=1)
    os.replace(out + ".tmp", out)
    return {"count": len(devices), "with_ip": sum(1 for v in devices.values() if v["ip"]),
            "dupes": dupes, "path": out, "fetched_at": fetched_at, "mode": mode, "requests": requests,
            "asked": None if names is None else len(set(names)),
            "ip_asked": ip_asked, "ip_found": ip_found, "ip_error": ip_error,
            "vm_asked": vm_asked, "vm_found": vm_found, "vm_error": vm_error}


def main():
    base = (sys.argv[1] if len(sys.argv) > 1 else settings.NETBOX_URL).strip()
    if not base:
        base = input("NetBox URL (e.g. https://netbox.example.com): ").strip()
    token = getpass.getpass("NetBox API token (hidden): ")
    print(f"Pulling devices from {base} ...")
    try:
        info = run_sync(base, token, progress=lambda n, t: print(f"  fetched {n} of {t}"))
    except urllib.error.HTTPError as e:
        sys.exit(f"NetBox returned HTTP {e.code} - check the URL and that the token has read access.")
    except urllib.error.URLError as e:
        sys.exit(f"Could not reach NetBox: {e.reason}")
    print(f"Saved {info['count']} devices ({info['with_ip']} with a primary IPv4, "
          f"{info['dupes']} duplicate names) -> {info['path']}")


if __name__ == "__main__":
    main()
