"""Shared base for the small modal prompts (NetBox login, Curveball tool login): the window setup, the Cancel / OK
buttons, Return and Escape, and taking focus. A prompt sets self.result before closing; None means it was cancelled."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

import theme


class ModalDialog(tk.Toplevel):
    def __init__(self, app, title: str):
        super().__init__(app)
        self.title(title)
        self.transient(app)
        self.resizable(False, False)
        self.result = None
        theme.style_window(self)
        self.frm = ttk.Frame(self, padding=12)       # the prompt grids its fields into this, two columns wide
        self.frm.pack()

    def finish(self, row: int, ok_text: str, focus) -> None:
        """Call last: the button row at `row`, Return = OK, Escape = Cancel, grab the keyboard, focus `focus`."""
        btns = ttk.Frame(self.frm)
        btns.grid(row=row, column=0, columnspan=2, sticky="e")
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text=ok_text, command=self._ok).pack(side="right")
        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())
        self.wait_visibility()                       # grab_set needs a visible window on some platforms
        self.grab_set()
        focus.focus_set()

    def _ok(self):
        raise NotImplementedError
