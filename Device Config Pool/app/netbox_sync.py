"""NetBox pull (read-only). Saves device type + primary IPv4 per device to netbox_cache.json,
which the app picks up for BWUS/BWI devices. The GUI's "Sync device info from NetBox" button uses run_sync() and
asks NetBox only about the devices in the repo (in batches of names). Run directly, this file pulls every device:

    python netbox_sync.py https://your-netbox-url

Token: you are prompted every time (hidden). It is never saved anywhere.
"""
from __future__ import annotations

import getpass
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import settings
from settings import NETBOX_CACHE as OUT  # one definition of where the cache lives


def _same_host_next(base: str, nxt: str) -> str:
    """The API token must only ever go to the host you typed. A 'next' page link on the same host is followed
    (re-pointed at your scheme and port, since NetBox behind a proxy often reports http:// or an internal port);
    a link to any other host is refused."""
    b, n = urllib.parse.urlsplit(base), urllib.parse.urlsplit(nxt)
    if (n.hostname or "").lower() != (b.hostname or "").lower():
        raise RuntimeError(f"NetBox sent a next-page link to a different host ({n.hostname}); not sending the API "
                           f"token there. Check the NetBox URL / its BASE_URL setting.")
    return urllib.parse.urlunsplit((b.scheme, b.netloc, n.path, n.query, ""))


URL_BUDGET = 6000  # characters of name filters per request: stays well under common web-server URL limits


class FilterNotHonoured(Exception):
    """This NetBox ignored (or rejected) the name filter, so asking by name would just return everything."""


def _get_json(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Token {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def fetch_all(base: str, token: str, progress=None) -> list[dict]:
    """Walk NetBox's paginated /api/dcim/devices/ list (GET only). progress(fetched, total) is optional."""
    url = f"{base.rstrip('/')}/api/dcim/devices/?limit=500"
    devices = []
    while url:
        page = _get_json(url, token)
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


def fetch_by_names(base: str, token: str, names: list[str], progress=None, budget: int = URL_BUDGET):
    """Ask NetBox only about these device names (case-insensitive exact match, many per request).
    Returns (devices, number_of_requests). Raises FilterNotHonoured if the server does not apply the filter."""
    devices, requests, done = [], 0, 0
    for batch in _batches(names, budget):
        query = urllib.parse.urlencode([("limit", 500)] + [("name__ie", n) for n in batch])
        url = f"{base.rstrip('/')}/api/dcim/devices/?{query}"
        while url:
            try:
                page = _get_json(url, token)
            except urllib.error.HTTPError as e:
                if requests == 0 and e.code == 400:      # newer NetBox rejects filters it does not know
                    raise FilterNotHonoured() from e
                raise
            requests += 1
            if requests == 1 and page.get("count", 0) > max(500, 5 * len(batch)):
                raise FilterNotHonoured()                # an ignored filter returns the whole database
            devices.extend(page["results"])
            url = _same_host_next(base, page["next"]) if page.get("next") else None
        done += len(batch)
        if progress:
            progress(done, len(names))
    return devices, requests


def simplify(d):
    dt = d.get("device_type") or {}
    ip = (d.get("primary_ip4") or {}).get("address") or ""
    return {
        "model": dt.get("model") or "",
        "make": (dt.get("manufacturer") or {}).get("name") or "",
        "ip": ip.split("/")[0],  # drop the /mask
        "site": (d.get("site") or {}).get("name") or "",
        "status": (d.get("status") or {}).get("value") or "",
    }


def run_sync(base, token, progress=None, out=OUT, names=None):
    """Pull device info and write the cache. Returns a summary dict. Raises urllib errors on failure.
    names=None pulls every device in NetBox; a list of names asks only about those devices (and quietly falls back
    to pulling everything if this NetBox does not support the name filter)."""
    mode, requests = "all devices", None
    if names is None:
        raw = fetch_all(base, token, progress)
    else:
        try:
            raw, requests = fetch_by_names(base, token, sorted(set(names)), progress)
            mode = "repo devices only"
        except FilterNotHonoured:
            raw = fetch_all(base, token, progress)
            mode = "all devices (this NetBox did not accept the name filter)"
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
            "asked": None if names is None else len(set(names))}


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
