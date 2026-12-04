"""Modal URL + API-token prompt for the NetBox sync (the token is never stored)."""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

import theme
from modal import ModalDialog


class NetboxLogin(ModalDialog):
    """Modal URL + token prompt. result = (url, token) or None."""

    def __init__(self, app, url=""):
        super().__init__(app, "Sync device info from NetBox")
        frm = self.frm
        ttk.Label(frm, text="NetBox URL:").grid(row=0, column=0, sticky="w")
        self.url_var = tk.StringVar(value=url)
        ttk.Entry(frm, textvariable=self.url_var, width=50).grid(row=0, column=1, pady=3)
        ttk.Label(frm, text="API token:").grid(row=1, column=0, sticky="w")
        self.tok_var = tk.StringVar()
        tok = ttk.Entry(frm, textvariable=self.tok_var, show="*", width=50)
        tok.grid(row=1, column=1, pady=3)
        ttk.Label(frm, text="You'll be asked for the token each time. It is not saved anywhere.",
                  foreground=theme.current()["muted"]).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 8))
        self.finish(3, "Start sync", tok)

    def _ok(self):
        url, token = self.url_var.get().strip(), self.tok_var.get().strip()
        if not (url and token):
            return
        if "://" not in url:
            url = "https://" + url
        if url.lower().startswith("http://") and not messagebox.askyesno(
                "Unencrypted connection",
                "This URL is http:// - the API token would be sent in clear text.\n\nContinue anyway?",
                parent=self):
            return
        self.result = (url, token)
        self.destroy()
