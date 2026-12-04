"""A small hover hint for a widget (used to say why a toolbar button is grayed out). The text can be a function, so
it is worked out when you hover, not when the window is built."""
from __future__ import annotations

import tkinter as tk

import theme

DELAY_MS = 500


class Tooltip:
    def __init__(self, widget, text):
        self.widget, self.text = widget, text
        self._tip, self._job = None, None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _current(self) -> str:
        text = self.text() if callable(self.text) else self.text
        return (text or "").strip()

    def _schedule(self, _event=None):
        self._hide()
        self._job = self.widget.after(DELAY_MS, self._show)

    def _show(self):
        self._job = None
        text = self._current()
        if not text:
            return
        try:
            x, y = self.widget.winfo_rootx() + 12, self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            p = theme.current()
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.wm_geometry(f"+{x}+{y}")
            tk.Label(tip, text=text, bg=p["tip_bg"], fg=p["tip_fg"], relief="solid", borderwidth=1,
                     padx=6, pady=3, justify="left", wraplength=360).pack()
            self._tip = tip
        except tk.TclError:
            self._tip = None

    def _hide(self, _event=None):
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None
