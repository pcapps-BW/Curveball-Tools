"""Remembering the window layout between runs (no Tk in here, so it can be tested without a display).
Saved inside ui_prefs.json next to the theme choice. Everything read back is checked, so a damaged or hand-edited
file can never stop the tool starting or put the window off screen."""
from __future__ import annotations

import re

MIN_W, MIN_H = 700, 450                     # never restore a window smaller than this
MIN_COL, MAX_COL = 30, 3000                 # column width limits in pixels
MIN_SPLIT, MAX_SPLIT = 0.2, 0.9             # the device tables keep at least 20% and at most 90% of the split window
DEFAULT_SPLIT = 0.7
_GEOM = re.compile(r"^(\d+)x(\d+)(?:\+(-?\d+)\+(-?\d+))?$")


def parse_geometry(text: str):
    """'1120x720+100+80' -> (1120, 720, 100, 80); size only -> (w, h, None, None); anything else -> None."""
    m = _GEOM.match(str(text or "").strip())
    if not m:
        return None
    w, h, x, y = m.groups()
    return int(w), int(h), (None if x is None else int(x)), (None if y is None else int(y))


def fit_geometry(text: str, screen: tuple[int, int, int, int]) -> str | None:
    """Saved geometry made safe for this screen (left, top, width, height of the whole desktop): the size is kept
    within the screen and the position is dropped (Windows then places the window) if too little of it would be
    visible, e.g. after unplugging a monitor. None when the saved text is not a geometry."""
    g = parse_geometry(text)
    if g is None:
        return None
    sx, sy, sw, sh = screen
    w, h, x, y = g
    w, h = max(MIN_W, min(w, sw)), max(MIN_H, min(h, sh))
    if x is None or y is None:
        return f"{w}x{h}"
    if x + w < sx + 100 or x > sx + sw - 100 or y < sy or y > sy + sh - 100:
        return f"{w}x{h}"
    return f"{w}x{h}+{x}+{y}"


def clamp_width(value) -> int | None:
    """A column width as a safe integer, or None if the saved value is not a usable number."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        w = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(MIN_COL, min(MAX_COL, w))


def clamp_split(value) -> float | None:
    """The saved divider position (the top section's share of the height) as a safe 0.2-0.9 number, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return max(MIN_SPLIT, min(MAX_SPLIT, float(value)))


def sash_pos(ratio, height: int) -> int:
    """Pixel position of the divider for this share of a window `height` pixels tall."""
    return int(round(clamp_split(ratio if ratio is not None else DEFAULT_SPLIT) * height))


def sanitize(raw, tabs: dict[str, list[str]], groups) -> dict:
    """The saved layout reduced to what is valid today. tabs: {tab name: [column names]}; groups: allowed site groups.
    Unknown tabs / columns / values are dropped one by one, never the whole thing, and nothing in the saved file (even
    a hand-edited one) can make this raise."""
    try:
        return _sanitize(raw, tabs, groups)
    except Exception:  # noqa: BLE001 - a layout problem must never stop the tool starting
        return {}


def _sanitize(raw, tabs, groups) -> dict:
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    if isinstance(raw.get("geometry"), str) and parse_geometry(raw["geometry"]):
        out["geometry"] = raw["geometry"].strip()
    if isinstance(raw.get("zoomed"), bool):
        out["zoomed"] = raw["zoomed"]
    if isinstance(raw.get("color"), bool):
        out["color"] = raw["color"]
    if isinstance(raw.get("group"), str) and raw["group"] in groups:
        out["group"] = raw["group"]
    if isinstance(raw.get("tab"), str) and raw["tab"] in tabs:
        out["tab"] = raw["tab"]
    if clamp_split(raw.get("split")) is not None:
        out["split"] = clamp_split(raw["split"])
    cols = {}
    if isinstance(raw.get("columns"), dict):
        for tab, widths in raw["columns"].items():
            if tab in tabs and isinstance(widths, dict):
                good = {c: clamp_width(w) for c, w in widths.items() if c in tabs[tab] and clamp_width(w) is not None}
                if good:
                    cols[tab] = good
    if cols:
        out["columns"] = cols
    sort = {}
    if isinstance(raw.get("sort"), dict):
        for tab, pair in raw["sort"].items():
            if (tab in tabs and isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
                    and pair[0] in tabs[tab] and isinstance(pair[1], bool)):
                sort[tab] = [pair[0], pair[1]]
    if sort:
        out["sort"] = sort
    return out
