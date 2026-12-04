"""Modal prompt for a Curveball tool: the login (and, for the tools that need them, the DS1s and a GSX login).
Logins are offered again from this session's memory (or Windows Credential Manager if you ticked Remember); never a file."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

import curveball
import theme
from modal import ModalDialog


class CurveballLogin(ModalDialog):
    """result = (username, password) or None. extra = {} or, for DS1 PMs / Autotester, {'ds1_list': [...]} plus
    'gsx_user' and 'gsx_password' when the tool needs a GSX login. For a tool that can post to JIRA, extra['jira_ticket']
    ('' = do not post). extra['remember'] is True/False when the Credential Manager box is shown, else None.
    prefill = {'infra_user','infra_pass','gsx_user','gsx_pass'} to fill in; jira_status = curveball_jira_status()."""

    def __init__(self, app, tool_name: str, host: str, ip: str, desc: str = "", ds1_kind: str = "",
                 needs_gsx: bool = False, jira: bool = False, prefill: dict | None = None,
                 can_remember: bool = False, remember_default: bool = False, jira_status=("ok", "")):
        super().__init__(app, f"Run {tool_name}")
        self.extra = {}
        self.ds1_kind, self.needs_gsx, self.jira, self.can_remember = ds1_kind, needs_gsx, jira, can_remember
        prefill = prefill or {}
        muted = theme.current()["muted"]
        frm = self.frm
        ttk.Label(frm, text=f"{tool_name}", font=("Segoe UI", 10, "bold")).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(frm, text=f"Device: {host}  ({ip})").grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))
        if desc:
            ttk.Label(frm, text=desc, wraplength=420, justify="left", foreground=muted).grid(
                row=2, column=0, columnspan=2, sticky="w", pady=(2, 8))
        row = 3
        self.ds1_var = tk.StringVar()
        self.ds1_entry = None
        if ds1_kind:
            ttk.Label(frm, text="DS1(s):").grid(row=row, column=0, sticky="w")
            self.ds1_entry = ttk.Entry(frm, textvariable=self.ds1_var, width=36)
            self.ds1_entry.grid(row=row, column=1, pady=3)
            hint = ("Comma-separated, format tsX/Y (e.g. ts1/21, ts3/6). Slots "
                    f"{', '.join(curveball.DS1_PM_SLOTS)}, channels {curveball.DS1_CHANNELS[0]}-{curveball.DS1_CHANNELS[1]}."
                    if ds1_kind == "pm" else
                    "Comma-separated, format tsX/Y (e.g. ts3/8, ts3/9). A card on its own (ts1) means all "
                    f"{curveball.DS1_PER_CARD} DS1s on it.")
            ttk.Label(frm, text=hint, foreground=muted, wraplength=420, justify="left").grid(
                row=row + 1, column=0, columnspan=2, sticky="w")
            self.ds1_note = ttk.Label(frm, text="", wraplength=420, justify="left", foreground=muted)
            self.ds1_note.grid(row=row + 2, column=0, columnspan=2, sticky="w", pady=(0, 6))
            self.ds1_var.trace_add("write", lambda *_: self._ds1_changed())
            row += 3
        ttk.Label(frm, text="Username:").grid(row=row, column=0, sticky="w")
        self.user_var = tk.StringVar(value=prefill.get("infra_user", ""))
        user = ttk.Entry(frm, textvariable=self.user_var, width=36)
        user.grid(row=row, column=1, pady=3)
        ttk.Label(frm, text="Password:").grid(row=row + 1, column=0, sticky="w")
        self.pw_var = tk.StringVar(value=prefill.get("infra_pass", ""))
        pw = ttk.Entry(frm, textvariable=self.pw_var, show="*", width=36)
        pw.grid(row=row + 1, column=1, pady=3)
        row += 2
        self.gsx_user_var = tk.StringVar(value=prefill.get("gsx_user", ""))
        self.gsx_pw_var = tk.StringVar(value=prefill.get("gsx_pass", ""))
        if needs_gsx:
            ttk.Label(frm, text="GSX username:").grid(row=row, column=0, sticky="w", pady=(8, 0))
            ttk.Entry(frm, textvariable=self.gsx_user_var, width=36).grid(row=row, column=1, pady=(8, 3))
            ttk.Label(frm, text="GSX password:").grid(row=row + 1, column=0, sticky="w")
            ttk.Entry(frm, textvariable=self.gsx_pw_var, show="*", width=36).grid(row=row + 1, column=1, pady=3)
            row += 2
        self.ticket_var, self.ticket_note = tk.StringVar(), None
        self._ticket_hint = ("Optional, like NOE-1234. Filled in = the tool posts its report to that "
                             "ticket when it finishes. Empty = nothing is posted.")
        if jira:
            ttk.Label(frm, text="JIRA ticket:").grid(row=row, column=0, sticky="w", pady=(8, 0))
            ttk.Entry(frm, textvariable=self.ticket_var, width=36).grid(row=row, column=1, pady=(8, 3))
            self.ticket_note = ttk.Label(frm, text=self._ticket_hint, foreground=muted, wraplength=420, justify="left")
            self.ticket_note.grid(row=row + 1, column=0, columnspan=2, sticky="w")
            self.jira_warn = ""
            if jira_status[0] == "missing":
                self.jira_warn = (f"Heads up: {jira_status[1]}. The report would not post. Set it up in the Curveball "
                                  "Tools first.")
            elif jira_status[0] == "unknown" and jira_status[1]:
                self.jira_warn = f"Could not confirm Jira is set up: {jira_status[1]}."
            if self.jira_warn:
                ttk.Label(frm, text=self.jira_warn, foreground="#b45309", wraplength=420, justify="left").grid(
                    row=row + 2, column=0, columnspan=2, sticky="w")
            self.ticket_var.trace_add("write", lambda *_: self._ticket_changed())
            row += 3
        self.remember_var = tk.BooleanVar(value=remember_default)
        if can_remember:
            ttk.Checkbutton(frm, text="Remember in Windows Credential Manager (this PC, this Windows account)",
                            variable=self.remember_var).grid(row=row, column=0, columnspan=2, sticky="w", pady=(6, 0))
            row += 1
        which = ("The login for the 1250, 1800 and MUX, then a separate login for the GSX. "
                 if needs_gsx else "The infrastructure login for the device. ")
        ttk.Label(frm, text=which + "Kept in memory for this session only (cleared on close or after 30 idle minutes) unless you tick Remember. "
                       "Never written to a file.",
                  foreground=muted, wraplength=420, justify="left").grid(row=row, column=0, columnspan=2, sticky="w",
                                                                         pady=(4, 8))
        self.finish(row + 1, "Run", self.ds1_entry or user)

    def _ds1_changed(self):
        """Live feedback under the DS1 box: how many DS1s will be checked, or what is wrong with the entry."""
        text = self.ds1_var.get()
        if not text.strip():
            self.ds1_note.configure(text="")
            return
        ds1s, err = curveball.parse_ds1(self.ds1_kind, text)
        self.ds1_note.configure(text=err or f"{len(ds1s)} DS1(s) will be checked")

    def _ticket_changed(self):
        if self.ticket_note is not None:                  # the normal hint comes back as soon as the ticket is fine
            self.ticket_note.configure(text=curveball.ticket_problem(self.ticket_var.get()) or self._ticket_hint)

    def _ok(self):
        user, pw = self.user_var.get().strip(), self.pw_var.get()
        gsx_user, gsx_pw = self.gsx_user_var.get().strip(), self.gsx_pw_var.get()
        if not (user and pw) or (self.needs_gsx and not (gsx_user and gsx_pw)):
            return
        extra = {}
        ticket = self.ticket_var.get().strip().upper() if self.jira else ""
        if ticket and not curveball.valid_ticket(ticket):
            if self.ticket_note is not None:
                self.ticket_note.configure(text="The ticket must look like NOE-1234.")
            return
        if self.jira:
            extra["jira_ticket"] = ticket
        extra["remember"] = bool(self.remember_var.get()) if self.can_remember else None
        if self.ds1_kind:
            ds1s, err = curveball.parse_ds1(self.ds1_kind, self.ds1_var.get())
            if err:
                self.ds1_note.configure(text=err)
                return
            extra["ds1_list"] = ds1s
        if self.needs_gsx:
            extra["gsx_user"], extra["gsx_password"] = gsx_user, gsx_pw
        self.extra = extra
        self.result = (user, pw)
        self.destroy()
