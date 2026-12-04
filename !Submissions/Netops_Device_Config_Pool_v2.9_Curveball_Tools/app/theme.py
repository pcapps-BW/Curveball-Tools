"""Light and dark colors for the whole app. Light is the normal native Windows look (left untouched until you
switch); dark restyles the ttk widgets and every plain Tk widget (menus, text boxes, config viewers)."""
from __future__ import annotations

import json
import logging
import os
import sys
import tkinter as tk
from tkinter import ttk

import settings

log = logging.getLogger("audit_gui.theme")
PREFS_PATH = os.path.join(settings.APP_DIR, "ui_prefs.json")   # remembers your last choice (just {"theme": "dark"})
# A second copy in your user profile, so the choice survives extracting a new version of the tool into a new folder
HOME_PREFS_PATH = os.path.join(os.path.expanduser("~"), ".netops_device_config_pool", "ui_prefs.json")

LIGHT = {
    "bg": "#f0f0f0", "fg": "#000000", "muted": "#777777", "field": "#ffffff", "btn": "#e1e1e1",
    "btn_active": "#d0d0d0", "border": "#adadad", "select_bg": "#0078d7", "select_fg": "#ffffff",
    "info": "#1a5fb4", "warn": "#c01c28", "text_bg": "#ffffff", "text_fg": "#000000", "detail_bg": "#fafafa",
    "menu_bg": "SystemMenu", "gutter_bg": "#f0f0f0", "gutter_fg": "#777777",
    "hit": "#fff3b0", "cur": "#ffc078", "find": "#a5d8ff", "match": "#a9e6b4", "match_fg": "#000000",
    "diff_add": "#d3f2d8", "diff_del": "#fbd5d5", "diff_chg": "#fff3b0", "diff_chg_text": "#ffd43b",
    "diff_pad": "#e9e9e9", "diff_cur": "#ffa94d",
    "row_bad": "#fbd5d5", "row_warn": "#fff3b0", "row_dim": "#8a8a8a",     # status colors for table rows
    "tip_bg": "#ffffe1", "tip_fg": "#000000",
}
DARK = {
    "bg": "#1e1f22", "fg": "#dcddde", "muted": "#8b8f96", "field": "#2b2d31", "btn": "#3a3d42",
    "btn_active": "#4a4e55", "border": "#4a4d52", "select_bg": "#2f5d9e", "select_fg": "#ffffff",
    "info": "#6cb2ff", "warn": "#ff7b72", "text_bg": "#1b1c1f", "text_fg": "#d4d4d4", "detail_bg": "#25262a",
    "menu_bg": "#2b2d31", "gutter_bg": "#25262a", "gutter_fg": "#7d828a",
    "hit": "#5a4b12", "cur": "#8a5a1a", "find": "#1f5a8f", "match": "#1f6b34", "match_fg": "#ffffff",
    "diff_add": "#1f4a2a", "diff_del": "#5a2327", "diff_chg": "#4d4414", "diff_chg_text": "#8a7416",
    "diff_pad": "#2a2b2f", "diff_cur": "#8a5a1a",
    "row_bad": "#5a2327", "row_warn": "#4d4414", "row_dim": "#7d828a",
    "tip_bg": "#3a3d42", "tip_fg": "#dcddde",
}
PALETTES = {"light": LIGHT, "dark": DARK}

_state = {"name": "light", "applied": False, "native": None, "root_bg": None}


def current() -> dict:
    """Colors of the theme in use (widgets created later, like a config viewer, read them from here)."""
    return PALETTES[_state["name"]]


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_prefs() -> dict:
    """Everything remembered in ui_prefs.json (theme, window layout). The file in this folder wins, but each setting
    falls back to the copy in your profile when this folder's file does not have it (e.g. the folder is read-only
    and only the profile copy is being kept up to date). Always a dict, even when the files are missing or damaged."""
    merged: dict = {}
    for path in (HOME_PREFS_PATH, PREFS_PATH):        # later files overwrite earlier ones
        merged.update(_read(path))
    return merged


def save_prefs(**updates) -> bool:
    """Merge these keys into both prefs files (a value of None removes the key), leaving everything else alone.
    True if at least one file was written (False = it will not be remembered)."""
    saved = False
    for path in (PREFS_PATH, HOME_PREFS_PATH):
        try:
            data = _read(path)
            for key, value in updates.items():
                if value is None:
                    data.pop(key, None)
                else:
                    data[key] = value
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(path + ".tmp", path)
            saved = True
        except OSError as e:
            log.warning("Could not remember your settings in %s (%s)", path, e)
    return saved


def load_name() -> str:
    """Last choice you made with the Dark mode box, else 'theme' from config.json (light or dark), else light."""
    for path in (PREFS_PATH, HOME_PREFS_PATH):        # this folder's own file first, then the one in your profile
        name = _read(path).get("theme")
        if name in PALETTES:
            return name
    return settings.DEFAULT_THEME


def save_name(name: str) -> bool:
    """Remember the choice in both places. True if at least one was written (False = it will not be remembered)."""
    return save_prefs(theme=name)


def apply(root, name: str) -> dict:
    """Switch the whole app to 'light' or 'dark'. Never raises: a styling problem must not stop the tool working."""
    name = name if name in PALETTES else "light"
    p = PALETTES[name]
    if not _state["applied"] and name == "light":
        _state["name"] = "light"        # still the untouched native look - nothing to undo
        return p
    try:
        style = ttk.Style(root)
        if _state["native"] is None:    # remember the native look so light can come back exactly as it was
            _state["native"], _state["root_bg"] = style.theme_use(), root.cget("bg")
        _state.update(name=name, applied=True)
        if name == "dark":
            _style_dark(style, p)
        else:
            style.theme_use(_state["native"])
        root.configure(bg=p["bg"] if name == "dark" else _state["root_bg"])
        _walk(root, p)
        titlebar(root, name == "dark")
    except tk.TclError:
        log.exception("Could not apply the %s theme", name)
    return p


def _style_dark(style, p: dict) -> None:
    style.theme_use("clam")  # the one built-in theme whose colors can all be changed
    style.configure(".", background=p["bg"], foreground=p["fg"], fieldbackground=p["field"], bordercolor=p["border"],
                    lightcolor=p["bg"], darkcolor=p["bg"], troughcolor=p["bg"], insertcolor=p["fg"],
                    selectbackground=p["select_bg"], selectforeground=p["select_fg"])
    style.map(".", foreground=[("disabled", p["muted"])])
    style.configure("TButton", background=p["btn"], foreground=p["fg"], bordercolor=p["border"],
                    lightcolor=p["btn"], darkcolor=p["btn"], focuscolor=p["btn"], padding=(8, 3))
    style.map("TButton", background=[("pressed", p["btn_active"]), ("active", p["btn_active"]), ("disabled", p["bg"])],
              foreground=[("disabled", p["muted"])])
    style.configure("TCheckbutton", background=p["bg"], foreground=p["fg"], indicatorbackground=p["field"],
                    indicatorforeground=p["fg"], focuscolor=p["bg"])
    style.map("TCheckbutton", background=[("active", p["bg"])],
              indicatorbackground=[("selected", p["select_bg"]), ("pressed", p["btn_active"])])
    for name in ("TEntry", "TCombobox"):
        style.configure(name, fieldbackground=p["field"], foreground=p["fg"], insertcolor=p["fg"],
                        bordercolor=p["border"], lightcolor=p["border"], darkcolor=p["border"],
                        arrowcolor=p["fg"], background=p["btn"])
    style.map("TCombobox", fieldbackground=[("readonly", p["field"]), ("disabled", p["bg"])],
              foreground=[("readonly", p["fg"])], selectbackground=[("readonly", p["field"])],
              selectforeground=[("readonly", p["fg"])], background=[("active", p["btn_active"])])
    style.configure("Treeview", background=p["field"], fieldbackground=p["field"], foreground=p["fg"],
                    bordercolor=p["border"], lightcolor=p["field"], darkcolor=p["field"])
    style.map("Treeview", background=[("selected", p["select_bg"])], foreground=[("selected", p["select_fg"])])
    style.configure("Treeview.Heading", background=p["btn"], foreground=p["fg"], relief="flat",
                    bordercolor=p["border"], lightcolor=p["btn"], darkcolor=p["btn"])
    style.map("Treeview.Heading", background=[("active", p["btn_active"])])
    style.configure("TNotebook", background=p["bg"], bordercolor=p["border"], lightcolor=p["bg"], darkcolor=p["bg"])
    style.configure("TNotebook.Tab", background=p["btn"], foreground=p["fg"], bordercolor=p["border"],
                    lightcolor=p["btn"], darkcolor=p["btn"], padding=(10, 3))
    style.map("TNotebook.Tab", background=[("selected", p["field"]), ("active", p["btn_active"])],
              foreground=[("selected", p["fg"])])
    style.configure("TMenubutton", background=p["btn"], foreground=p["fg"], bordercolor=p["border"],
                    lightcolor=p["btn"], darkcolor=p["btn"], arrowcolor=p["fg"], padding=(8, 3))
    style.map("TMenubutton", background=[("active", p["btn_active"]), ("disabled", p["bg"])],
              foreground=[("disabled", p["muted"])])
    style.configure("TSeparator", background=p["border"])
    style.configure("TScrollbar", background=p["btn"], troughcolor=p["bg"], bordercolor=p["bg"], arrowcolor=p["fg"],
                    lightcolor=p["btn"], darkcolor=p["btn"])
    style.map("TScrollbar", background=[("active", p["btn_active"])])


def _walk(widget, p: dict) -> None:
    for child in widget.winfo_children():
        if hasattr(child, "apply_theme"):      # a window that styles itself (the config viewer)
            child.apply_theme(p)
            continue
        _style_widget(child, p)
        _walk(child, p)


def _style_widget(w, p: dict) -> None:
    try:
        if isinstance(w, tk.Text):
            bg = p["detail_bg"] if getattr(w, "_theme_role", "") == "detail" else p["text_bg"]
            w.configure(bg=bg, fg=p["text_fg"], insertbackground=p["text_fg"], selectbackground=p["select_bg"],
                        selectforeground=p["select_fg"])
        elif isinstance(w, tk.Menu):
            w.configure(bg=p["menu_bg"], fg=p["fg"], activebackground=p["select_bg"], activeforeground=p["select_fg"])
        elif isinstance(w, ttk.Combobox):
            popdown = w.tk.eval(f"ttk::combobox::PopdownWindow {w}")  # the drop-down list is a plain Tk listbox
            w.tk.call(f"{popdown}.f.l", "configure", "-background", p["field"], "-foreground", p["fg"],
                      "-selectbackground", p["select_bg"], "-selectforeground", p["select_fg"])
    except tk.TclError:
        pass  # a color name this platform does not know: leave that widget as it is


def style_window(win) -> None:
    """Color a new pop-up window (config viewer, NetBox login) to match the current theme."""
    if _state["applied"]:
        try:
            win.configure(bg=current()["bg"] if _state["name"] == "dark" else _state["root_bg"])
        except tk.TclError:
            pass
        titlebar(win, _state["name"] == "dark")


def titlebar(win, dark: bool) -> None:
    """Dark title bar on Windows 10/11 (best effort; other systems and older builds keep the normal one)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (19 on early Windows 10 builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value),
                                                          ctypes.sizeof(value)) == 0:
                break
    except Exception:  # noqa: BLE001 - purely cosmetic
        pass
