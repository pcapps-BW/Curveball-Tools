"""Light and dark colours for the whole app. Light is the normal native Windows look (left untouched until you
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

LIGHT = {
    "bg": "#f0f0f0", "fg": "#000000", "muted": "#777777", "field": "#ffffff", "btn": "#e1e1e1",
    "btn_active": "#d0d0d0", "border": "#adadad", "select_bg": "#0078d7", "select_fg": "#ffffff",
    "info": "#1a5fb4", "warn": "#c01c28", "text_bg": "#ffffff", "text_fg": "#000000", "detail_bg": "#fafafa",
    "menu_bg": "SystemMenu", "gutter_bg": "#f0f0f0", "gutter_fg": "#777777",
    "hit": "#fff3b0", "cur": "#ffc078", "find": "#a5d8ff",
}
DARK = {
    "bg": "#1e1f22", "fg": "#dcddde", "muted": "#8b8f96", "field": "#2b2d31", "btn": "#3a3d42",
    "btn_active": "#4a4e55", "border": "#4a4d52", "select_bg": "#2f5d9e", "select_fg": "#ffffff",
    "info": "#6cb2ff", "warn": "#ff7b72", "text_bg": "#1b1c1f", "text_fg": "#d4d4d4", "detail_bg": "#25262a",
    "menu_bg": "#2b2d31", "gutter_bg": "#25262a", "gutter_fg": "#7d828a",
    "hit": "#5a4b12", "cur": "#8a5a1a", "find": "#1f5a8f",
}
PALETTES = {"light": LIGHT, "dark": DARK}

_state = {"name": "light", "applied": False, "native": None, "root_bg": None}


def current() -> dict:
    """Colours of the theme in use (widgets created later, like a config viewer, read them from here)."""
    return PALETTES[_state["name"]]


def load_name() -> str:
    """Last choice you made with the Dark mode box, else 'theme' from config.json (light or dark), else light."""
    try:
        with open(PREFS_PATH, encoding="utf-8-sig") as fh:
            name = json.load(fh).get("theme")
        if name in PALETTES:
            return name
    except (OSError, ValueError, AttributeError):
        pass
    return settings.DEFAULT_THEME


def save_name(name: str) -> None:
    try:
        with open(PREFS_PATH + ".tmp", "w", encoding="utf-8") as fh:
            json.dump({"theme": name}, fh)
        os.replace(PREFS_PATH + ".tmp", PREFS_PATH)
    except OSError as e:
        log.warning("Could not remember the theme choice (%s)", e)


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
    style.theme_use("clam")  # the one built-in theme whose colours can all be changed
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
        pass  # a colour name this platform does not know: leave that widget as it is


def style_window(win) -> None:
    """Colour a new pop-up window (config viewer, NetBox login) to match the current theme."""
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
