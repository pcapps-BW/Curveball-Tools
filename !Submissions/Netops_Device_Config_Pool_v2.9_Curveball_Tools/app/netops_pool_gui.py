"""Netops Device and Config Pool - GUI. Keep this file in the same folder as the other .py files (audit_core.py, parse.py, ...)."""
from __future__ import annotations

import logging
import multiprocessing
import os
import queue
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from logging.handlers import RotatingFileHandler
from tkinter import ttk, messagebox

import audit_core
import credstore
import curveball
import instance_lock
import layout
import parse
import pinger
import settings
import theme
import workers
from compare_view import CompareViewer
from config_viewer import ConfigViewer
from curveball_login import CurveballLogin
from messages import (AuditDone, BACKGROUND_MESSAGES, Canceled, CbReady, ExportFailed, Exported, Failed, NbDone,
                      NbFailed, NbNote, NbProgress, PingEnded, PingLine, Synced, ToolEnded, ToolLine)
from netbox_login import NetboxLogin
from tooltip import Tooltip

TS_FMT = "%Y-%m-%d %H:%M:%S"

# Errors go to a log file with the full traceback (the on-screen message stays short).
DEFAULT_GROUP = "Curveball"  # the Site group dropdown starts here (the all-sites counts are always shown)
DEFAULT_GEOMETRY = "1120x720"
log = logging.getLogger("audit_gui")


def _setup_logging():
    try:
        handler = RotatingFileHandler(settings.LOG_PATH, maxBytes=500_000, backupCount=2, encoding="utf-8")
    except OSError:
        return  # log folder not writable - carry on without a log file
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    for problem in settings.CONFIG_PROBLEMS:
        log.warning(problem)


def _sortkey(row):
    """Case-insensitive sort on the first two columns; tolerates None."""
    return tuple(str(x or "").lower() for x in row[:2])


def _circuit_line(r):
    """'ge-ts2/1: Zayo: ETYX/384110//ZYO: 10.111.133.4/31' - interface, Circuit ID, then its IP address(es) if it has any."""
    line = f"{r.get('name', '')}: {r.get('description', '')}"
    ips = r.get("ips") or []
    return f"{line}: {', '.join(ips)}" if ips else line


def _append_log(box, text, fail, max_lines, trim_extra):
    """Add a line to a read-only log box (ping log, tool output). Follows the newest line only if you were already at the
    bottom; past max_lines, the oldest lines go (plus trim_extra more, so it does not trim on every single line)."""
    at_bottom = box.yview()[1] >= 0.99
    box.configure(state="normal")
    box.insert("end", text + "\n", ("fail",) if fail else ())
    lines = int(box.index("end-1c").split(".")[0])
    if lines > max_lines:
        box.delete("1.0", f"{lines - max_lines + trim_extra}.0")
    box.configure(state="disabled")
    if at_bottom:
        box.see("end")


def _empty_log(box):
    box.configure(state="normal")
    box.delete("1.0", "end")
    box.configure(state="disabled")


def _log_tab(frame, clear_cmd, copy_cmd):
    """Build a log tab's bar (Clear and Copy on the right) and its read-only text box with a scroll bar.
    Returns (bar, text); the caller adds its own buttons and status label to the bar."""
    bar = ttk.Frame(frame)
    bar.pack(fill="x", pady=(2, 2))
    ttk.Button(bar, text="Clear", command=clear_cmd).pack(side="right")
    ttk.Button(bar, text="Copy", command=copy_cmd).pack(side="right", padx=4)
    body = ttk.Frame(frame)
    body.pack(fill="both", expand=True)
    text = tk.Text(body, height=8, wrap="none", relief="groove", font=("Consolas", 9), state="disabled")
    scroll = ttk.Scrollbar(body, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=scroll.set)
    text.bind("<1>", lambda e: text.focus_set())
    scroll.pack(side="right", fill="y")
    text.pack(side="left", fill="both", expand=True)
    return bar, text


class AuditApp(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title(f"Netops Device and Config Pool v{settings.VERSION}"
                   + (f" ({settings.VERSION_NAME})" if settings.VERSION_NAME else ""))
        self.geometry(DEFAULT_GEOMETRY)
        self.result = None          # latest audit results
        self.result_commit = "?"    # commit the audit ran against
        self.pattern_used = ""
        self.inventory = None       # device scan (hostname/loopback for every file), available before any audit
        self.commit = "?"
        self.last_sync = None       # when we last successfully pulled from GitHub
        self.commit_time = None     # timestamp of the newest commit in the local clone
        self.sync_warning = ""      # set when the last pull failed and cached configs are in use
        self.pending_note = ""      # one-off message to show when the current run finishes
        self.busy = False
        self.q = queue.Queue()
        self._rows = {}             # tree -> {iid: original value tuple} (Treeview mangles values like '00123')
        self._notes = {}            # tree -> {iid: why the row is colored}, shown in the Details tab
        self._normal_geom = ""       # last window size/position while not maximized (what gets remembered)
        self._ctx = (None, None, None)  # right-click context: (tree, iid, column index)
        self._cmp_first = None          # (path, hostname) of the device picked with "Start compare", or None
        self.nb_busy = False                          # NetBox sync running (separate from the audit lock)
        self._nb_cancel, self._nb_started = None, 0.0   # the running sync's cancel flag / start time
        self._nb_note, self._nb_prog, self._nb_unit = "starting", "", "names"
        self.netbox = audit_core.load_netbox()  # from netbox_sync.py (None if never run)
        self.netbox_note = ""
        self._refs = {}             # tree -> {iid: (config path, line number or None)} for 'view config'
        self._viewers = {}          # config path -> open ConfigViewer window
        self._cancel = threading.Event()  # set by the Cancel button; checked by the audit worker
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._handlers = {          # queue message type -> method that applies it
            Synced: self._on_synced, AuditDone: self._on_audit_done, Canceled: self._on_canceled,
            Failed: self._on_failed, Exported: self._on_exported, ExportFailed: self._on_export_failed,
            NbProgress: self._on_nb_progress, NbNote: self._on_nb_note, NbDone: self._on_nb_done,
            NbFailed: self._on_nb_failed, PingLine: self._on_ping_line, PingEnded: self._on_ping_ended,
            ToolLine: self._on_tool_line, ToolEnded: self._on_tool_ended, CbReady: self._on_cb_ready,
        }
        self._sort = {}             # tab name -> (column index, reverse) from clicking column headers
        self._polling = False       # queue checks only run while a pull/audit/export is in progress
        # Per-dataset caches, rebuilt once when new data arrives (not on every keystroke)
        self._src = None            # audit result if one exists, else the device scan
        self._info_c = {}           # path -> (hostname, loopback)
        self._group_c = {}          # path -> one of parse.REAL_GROUPS
        self._gcounts = dict.fromkeys(parse.REAL_GROUPS, 0)
        self._view_r = None         # filtered result behind the tabs; each tab's rows are built when it is drawn
        self._hits = {}             # path -> matched lines of the current audit (built once per audit)
        self._lazy = {}             # tree -> {parent iid: [path, hits, how many shown]} for long match lists
        self._dirty = set()         # tabs whose tree is out of date (only the visible tab is rebuilt)
        self._fill_job = None       # pending debounced refresh
        self._ping = None           # the running pinger.PingSession (one at a time), else None
        self._ping_label = ""       # "hostname (ip)" of that ping, for the log and status line
        self._cb = None             # curveball.State once the Curveball Tools check has answered (None = still checking)
        self._logins = credstore.SessionLogins()   # tool logins for this session only (memory, never a file)
        self.after(60000, self._expire_logins)     # and wiped from memory after they sit unused for 30 minutes
        self._remembered = False    # are logins saved in Windows Credential Manager by this program?
        self._cb_jira = ""          # the tool's last "[JIRA]" output line for the current run
        self._cb_run = None         # the running curveball.ToolRun (one at a time), else None
        self._cb_label = ""         # "tool on hostname (ip)" of that run
        self._cb_report = ""        # report file the last finished tool wrote
        self._cb_show = False       # show the status dialog when the next check finishes

        self._build_ui()
        self._start_curveball_check()
        self._restore_layout()
        self._apply_theme()
        self.bind("<Configure>", self._track_geometry)
        self._update_buttons()
        self.refresh(sync=True)  # pull + scan on launch

    # ---------- UI ----------
    def _build_ui(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")

        ttk.Label(top, text="Line to audit:").grid(row=0, column=0, sticky="w")
        self.pattern_var = tk.StringVar(value=settings.SEARCH_PATTERN)
        self.pattern_var.trace_add("write", self._on_pattern_changed)
        entry = ttk.Entry(top, textvariable=self.pattern_var, width=60)
        entry.grid(row=0, column=1, padx=6, sticky="we")
        entry.bind("<Return>", lambda e: self.refresh(sync=False))

        ttk.Label(top, text="Input is not Case sensitive", foreground="#555555").grid(row=0, column=2, padx=8, sticky="w")

        self.dark_var = tk.BooleanVar(value=theme.load_name() == "dark")
        self.color_var = tk.BooleanVar(value=True)

        # Buttons in groups: run | get data | export | ping ... and a View menu on the right. Buttons that cannot be
        # used yet are grayed out (see _update_buttons) and say why when you hover over them.
        bar = ttk.Frame(top)
        bar.grid(row=1, column=0, columnspan=5, sticky="we", pady=(8, 0))

        def sep():
            ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10, pady=2)

        self.run_btn = ttk.Button(bar, text="Run Audit", command=lambda: self.refresh(sync=False))
        self.run_btn.pack(side="left")
        self.cancel_btn = ttk.Button(bar, text="Cancel audit", command=self.cancel_audit, state="disabled")
        self.cancel_btn.pack(side="left", padx=(6, 0))
        sep()
        self.sync_btn = ttk.Button(bar, text="Refresh Now (pull latest)", command=lambda: self.refresh(sync=True))
        self.sync_btn.pack(side="left")
        self.nb_btn = ttk.Button(bar, text="Sync device info from NetBox", command=self.sync_netbox)
        self.nb_btn.pack(side="left", padx=(6, 0))
        sep()
        self.export_btn = ttk.Button(bar, text="Export to Excel", command=self.export)
        self.export_btn.pack(side="left")
        sep()
        self.ping_btn = ttk.Button(bar, text="Ping selected", command=self.ping_selected)
        self.ping_btn.pack(side="left")
        self.stop_ping_btn = ttk.Button(bar, text="Stop ping", command=self.stop_ping, state="disabled")
        self.stop_ping_btn.pack(side="left", padx=(6, 0))

        view = ttk.Menubutton(bar, text="View")
        view_menu = tk.Menu(view, tearoff=0)
        view_menu.add_checkbutton(label="Color rows by status", variable=self.color_var, command=self._fill_tables)
        view_menu.add_checkbutton(label="Dark mode", variable=self.dark_var, command=self._toggle_theme)
        view_menu.add_separator()
        view_menu.add_command(label="Curveball Tools status...", command=lambda: self._start_curveball_check(show=True))
        view_menu.add_command(label="Forget saved tool logins", command=self.forget_logins)
        view_menu.add_command(label="Reset window layout", command=self.reset_layout)
        view.configure(menu=view_menu)
        view.pack(side="right")

        Tooltip(self.run_btn, lambda: "A run is in progress - wait for it to finish." if self.busy
                else "Search every config for the line in the box above.")
        Tooltip(self.cancel_btn, "Stops the pull / audit that is running.")
        Tooltip(self.sync_btn, lambda: "A run is in progress - wait for it to finish." if self.busy
                else "Download the latest configs from GitHub, then rescan the devices.")
        Tooltip(self.nb_btn, lambda: "Click to cancel the NetBox sync." if self.nb_busy
                else "Read-only lookup of IP, role and serial in NetBox for the devices in the repo. Asks for your API token.")
        Tooltip(self.export_btn, self._export_tip)
        Tooltip(self.ping_btn, self._ping_tip)
        Tooltip(self.stop_ping_btn, "Ends the running ping.")
        top.columnconfigure(1, weight=1)

        self.status_var = tk.StringVar(value="Starting...")
        ttk.Label(self, textvariable=self.status_var, padding=(8, 0)).pack(fill="x")
        self.sync_var = tk.StringVar(value="Configs not pulled from GitHub yet")
        self.sync_label = ttk.Label(self, textvariable=self.sync_var, padding=(8, 0), foreground="#1a5fb4")
        self.sync_label.pack(fill="x")
        self.summary_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.summary_var, font=("Segoe UI", 10, "bold"), padding=8).pack(fill="x")

        filt = ttk.Frame(self, padding=(8, 0))
        filt.pack(fill="x")
        ttk.Label(filt, text="Filter devices:").pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", self._schedule_fill)  # debounced
        ttk.Entry(filt, textvariable=self.filter_var, width=40).pack(side="left", padx=6)
        ttk.Label(filt, text="Site group:").pack(side="left", padx=(16, 0))
        self.group_var = tk.StringVar(value=DEFAULT_GROUP)
        group_box = ttk.Combobox(filt, textvariable=self.group_var, values=parse.GROUPS,
                                 state="readonly", width=14)
        group_box.pack(side="left", padx=6)
        group_box.bind("<<ComboboxSelected>>", lambda e: self._fill_tables())
        ttk.Label(filt, text="Row colors:").pack(side="left", padx=(16, 4))
        self._chips = []                              # (label, palette key): recolored with the theme
        for text, key in ((" no IP ", "row_bad"), (" not in NetBox ", "row_warn")):
            chip = tk.Label(filt, text=text, padx=2, relief="flat")
            chip.pack(side="left", padx=2)
            self._chips.append((chip, key))
        self.hint_label = ttk.Label(filt, text="Double-click a device to view its config")
        self.hint_label.pack(side="right")

        # One shared right-click menu (re-used, so nothing leaks)
        self._menu = tk.Menu(self, tearoff=0)
        self._menu.add_command(label="View config", command=self._view_config_ctx)
        self._menu.add_command(label="Ping device", command=lambda: self.ping_selected(self._ctx[0]))
        self._cb_menu = tk.Menu(self._menu, tearoff=0)           # rebuilt for each right-click (see _update_curveball_menu)
        self._cb_other = tk.Menu(self._cb_menu, tearoff=0)       # the grayed-out tools, one submenu level down
        self._menu.add_cascade(label="Curveball Tools", menu=self._cb_menu, state="disabled")
        self.CB_ITEM = self._menu.index("end")
        self._menu.add_separator()
        self._menu.add_command(label="Start compare from this device", command=self.compare_start)
        self.CMP_START = self._menu.index("end")      # menu positions, read back so they can never drift
        self._menu.add_command(label="Compare with ...", command=self.compare_with_first, state="disabled")
        self.CMP_WITH = self._menu.index("end")
        self._menu.add_command(label="Clear compare start", command=self.compare_clear, state="disabled")
        self.CMP_CLEAR = self._menu.index("end")
        self._menu.add_separator()
        self._menu.add_command(label="Copy cell", command=self._copy_cell)
        self._menu.add_command(label="Copy selected row(s)", command=lambda: self.copy_rows(self._ctx[0]))
        self._menu.add_command(label="Copy all rows (with headers)",
                               command=lambda: self.copy_rows(self._ctx[0], all_rows=True, headers=True))

        # Bottom panel: tab 1 shows the full text of the selected row (long lines are truncated in the tables),
        # tab 2 is the live ping log. Clicking rows rewrites tab 1 only, so a running ping log is never wiped.
        self._split = ttk.PanedWindow(self, orient="vertical")      # drag the bar between the tables and the output
        self._split.pack(fill="both", expand=True, padx=8, pady=8)
        self.bottom = ttk.Notebook(self._split)
        details = ttk.Frame(self.bottom)
        self.bottom.add(details, text="Details")
        self.detail = tk.Text(details, height=6, wrap="word", relief="groove", bg="#fafafa",
                              font=("Segoe UI", 9), state="disabled")
        detail_scroll = ttk.Scrollbar(details, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=detail_scroll.set)
        self.detail._theme_role = "detail"
        self.detail.bind("<1>", lambda e: self.detail.focus_set())   # read-only boxes only take Ctrl+C if focused
        self._site_copy = ""                                         # what "Copy site info" puts on the clipboard
        self.site_btn = ttk.Button(details, text="Copy site info", command=self.copy_site_info, state="disabled")
        self.site_btn.pack(side="right", anchor="n", padx=(6, 0))
        detail_scroll.pack(side="right", fill="y")
        self.detail.pack(side="left", fill="both", expand=True)
        self.ping_frame = ttk.Frame(self.bottom)
        self.bottom.add(self.ping_frame, text="Ping log")
        bar, self.ping_text = _log_tab(self.ping_frame, self.clear_ping_log, self.copy_ping_log)
        ttk.Button(bar, text="Start ping on highlighted device", command=self.ping_selected).pack(side="left")
        self.log_stop_btn = ttk.Button(bar, text="Stop ping", command=self.stop_ping, state="disabled")
        self.log_stop_btn.pack(side="left", padx=6)
        self.ping_status_var = tk.StringVar(value=self.PING_IDLE_TEXT)
        ttk.Label(bar, textvariable=self.ping_status_var).pack(side="left", padx=8)

        # Tool output tab: what a Curveball tool prints while it runs (see curveball.py)
        self.tool_frame = ttk.Frame(self.bottom)
        self.bottom.add(self.tool_frame, text="Tool output")
        tbar, self.tool_text = _log_tab(self.tool_frame, self.clear_tool_log, self.copy_tool_log)
        self.tool_stop_btn = ttk.Button(tbar, text="Stop", command=self.stop_tool, state="disabled")
        self.tool_stop_btn.pack(side="left")
        self.tool_report_btn = ttk.Button(tbar, text="Open report", command=self.open_tool_report, state="disabled")
        self.tool_report_btn.pack(side="left", padx=6)
        self.tool_status_var = tk.StringVar(value=self.TOOL_IDLE_TEXT)
        ttk.Label(tbar, textvariable=self.tool_status_var).pack(side="left", padx=8)

        self.tabs = ttk.Notebook(self._split)
        self._split.add(self.tabs, weight=1)                         # the tables take extra room when the window grows
        self._split.add(self.bottom, weight=0)
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: (self._render_visible(), self._update_buttons()))
        self.trees = {}
        self._default_widths = {}
        specs = {
            "Devices": [("Hostname", 230), ("Loopback IP", 140), ("Device Type", 130), ("Model", 120), ("Serial", 140),
                        ("Group", 100)],
            "Matched": [("Hostname", 180), ("Loopback IP", 130), ("Device Type", 120), ("Model", 100), ("Serial", 130),
                        ("Line", 1400)],
            "Missing": [("Hostname", 260), ("Loopback IP", 160), ("Device Type", 160), ("Model", 160), ("Serial", 200)],
            "Empty": [("Hostname", 900)],
            "Skipped / Errors": [("Hostname", 300), ("Reason", 600)],
        }
        for name, cols in specs.items():
            frame = ttk.Frame(self.tabs)
            # Matched tab uses an expandable tree: one row per device, matched lines nested underneath
            tree = ttk.Treeview(frame, columns=[c for c, _ in cols],
                                show="tree headings" if name == "Matched" else "headings",
                                selectmode="extended")
            for i, (c, w) in enumerate(cols):
                tree.heading(c, text=c, command=lambda i=i, n=name: self._sort_by(n, i))  # click to sort
                tree.column(c, width=w, anchor="w", stretch=(i < len(cols) - 1))
            if name == "Matched":
                tree.column("#0", width=30, stretch=False)
            vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
            hsb = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
            tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
            tree.grid(row=0, column=0, sticky="nsew")
            vsb.grid(row=0, column=1, sticky="ns")
            hsb.grid(row=1, column=0, sticky="ew")
            frame.rowconfigure(0, weight=1)
            frame.columnconfigure(0, weight=1)
            self.tabs.add(frame, text=name)
            self.trees[name] = tree
            self._default_widths[name] = dict(cols)
            self._rows[tree] = {}
            self._refs[tree] = {}
            self._lazy[tree] = {}
            self._notes[tree] = {}
            tree.bind("<<TreeviewOpen>>", lambda e, t=tree: self._on_open(t))
            tree.bind("<Double-1>", lambda e, t=tree: self._on_double_click(e, t))
            tree.bind("<<TreeviewSelect>>", lambda e, t=tree: self._show_detail(t))
            for key in ("c", "C"):  # Caps Lock on still works
                tree.bind(f"<Control-{key}>", lambda e, t=tree: self.copy_rows(t))
            for key in ("a", "A"):
                tree.bind(f"<Control-{key}>", lambda e, t=tree: self._select_all(t))
            tree.bind("<Button-3>", lambda e, t=tree: self._context_menu(e, t))

    def _toggle_theme(self):
        name = "dark" if self.dark_var.get() else "light"
        self._apply_theme(name)
        if not theme.save_name(name):                 # say so, rather than silently forgetting it next time
            self.status_var.set(f"{name.capitalize()} mode is on, but the choice could not be saved "
                                f"(is the tool's folder read-only?) - {os.path.basename(settings.LOG_PATH)} has details")

    def _remember_theme(self):
        """Also saved when the window closes, so the choice is kept even if saving at the click had failed."""
        theme.save_name("dark" if self.dark_var.get() else "light")

    # ---------- Window layout ----------
    def _tab_columns(self):
        return {name: list(tree["columns"]) for name, tree in self.trees.items()}

    def _screen_box(self):
        """(left, top, width, height) of the whole desktop, all monitors together."""
        if sys.platform == "win32":
            try:
                import ctypes
                m = ctypes.windll.user32.GetSystemMetrics
                box = (m(76), m(77), m(78), m(79))        # SM_X/Y/CX/CYVIRTUALSCREEN
                if box[2] > 0 and box[3] > 0:
                    return box
            except Exception:  # noqa: BLE001 - fall back to Tk's idea of the screen
                pass
        return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()

    def _track_geometry(self, event=None):
        """Remember the window's size and position while it is a normal window (not maximized or minimized)."""
        if event is not None and event.widget is not self:
            return
        try:
            if self.state() == "normal":
                self._normal_geom = self.geometry()
        except tk.TclError:
            pass

    def _restore_layout(self):
        """Apply what was remembered last time (everything is checked first; a bad value is simply ignored)."""
        tabs = self._tab_columns()
        saved = layout.sanitize(theme.load_prefs().get("layout"), tabs, parse.GROUPS)
        try:
            fit = layout.fit_geometry(saved.get("geometry", ""), self._screen_box())
            if fit:
                self.geometry(fit)
                self._normal_geom = fit
            if saved.get("zoomed"):
                self.state("zoomed")
        except tk.TclError:
            log.warning("Could not restore the window size")
        for tab, widths in saved.get("columns", {}).items():
            for col, width in widths.items():
                self.trees[tab].column(col, width=width)
        if "split" in saved:
            self.after(250, lambda r=saved["split"]: self._set_split(r))   # once the window has its real size
        if "group" in saved:
            self.group_var.set(saved["group"])
        if "color" in saved:
            self.color_var.set(saved["color"])
        for tab, (col, rev) in saved.get("sort", {}).items():
            self._sort[tab] = (tabs[tab].index(col), rev)
        if "tab" in saved:
            try:
                self.tabs.select(list(self.trees).index(saved["tab"]))
            except tk.TclError:
                pass

    def _layout_state(self):
        tabs = self._tab_columns()
        data = {"columns": {n: {c: int(t.column(c, "width")) for c in tabs[n]} for n, t in self.trees.items()},
                "group": self.group_var.get(), "color": bool(self.color_var.get()),
                "sort": {n: [tabs[n][i], bool(rev)] for n, (i, rev) in self._sort.items()
                         if i is not None and 0 <= i < len(tabs[n])}}
        tab = self._current_tree()
        if tab is not None:
            data["tab"] = next(n for n, t in self.trees.items() if t is tab)
        height = self._split.winfo_height()
        if height > 1:
            try:
                data["split"] = layout.clamp_split(self._split.sashpos(0) / height)
            except tk.TclError:
                pass
        zoomed = self.state() == "zoomed"
        geom = self._normal_geom if (zoomed or self.state() == "iconic") else self.geometry()
        if geom:
            data["geometry"] = geom
        data["zoomed"] = zoomed
        return data

    def _set_split(self, ratio):
        """Move the divider between the tables and the bottom tabs: `ratio` is the tables' share of the height."""
        height = self._split.winfo_height()
        if height <= 1:
            return                                   # not drawn yet
        try:
            self._split.sashpos(0, layout.sash_pos(ratio, height))
        except tk.TclError:
            pass

    def _remember_ui(self):
        """On close: save the theme and the window layout (never lets a saving problem stop the window closing)."""
        try:
            self._remember_theme()
        except Exception:  # noqa: BLE001
            log.exception("Could not remember the theme")
        try:
            theme.save_prefs(layout=self._layout_state())
        except Exception:  # noqa: BLE001
            log.exception("Could not remember the window layout")

    def reset_layout(self):
        """View > Reset window layout: back to the default size, column widths, site group and sorting."""
        theme.save_prefs(layout=None)
        try:
            self.state("normal")
            self.geometry(DEFAULT_GEOMETRY)
        except tk.TclError:
            pass
        for name, widths in self._default_widths.items():
            for col, width in widths.items():
                self.trees[name].column(col, width=width)
        self._set_split(layout.DEFAULT_SPLIT)
        self.group_var.set(DEFAULT_GROUP)
        self.color_var.set(True)
        self._sort = {}
        self._fill_tables()
        self.status_var.set("Window layout reset to the defaults.")

    def _apply_theme(self, name=None):
        p = theme.apply(self, name or ("dark" if self.dark_var.get() else "light"))
        self.hint_label.configure(foreground=p["muted"])
        self.ping_text.tag_configure("fail", foreground=p["warn"])
        self.detail.tag_configure("match", background=p["match"], foreground=p["match_fg"])
        self.tool_text.tag_configure("fail", foreground=p["warn"])
        for tree in self.trees.values():              # status colors of the table rows
            tree.tag_configure("bad", background=p["row_bad"])
            tree.tag_configure("warn", background=p["row_warn"])
            tree.tag_configure("dim", foreground=p["row_dim"])
        for chip, key in getattr(self, "_chips", []):
            chip.configure(bg=p[key], fg=p["text_fg"])
        self._update_sync_label()  # its blue/red are theme colors too

    def _on_pattern_changed(self, *_):
        """Line to audit emptied: the old audit no longer matches the box, so go back to the plain device list."""
        if self.busy or self.result is None or self.pattern_var.get().strip():
            return
        self.result, self.pattern_used = None, ""
        self.pending_note = ""
        self._show_new_data()
        self.status_var.set("Line to audit cleared - showing the device list. Enter a line and press Run Audit.")

    def _start_polling(self):
        if not self._polling:
            self._polling = True
            self.after(100, self._poll_queue)

    def _set_busy(self, busy):
        self.busy = busy
        if not busy:
            self.cancel_btn.state(["disabled"])
        self._update_buttons()

    def _update_buttons(self):
        """Gray out what cannot be used right now (the tooltips say why)."""
        def on(ok):
            return ["!disabled"] if ok else ["disabled"]
        self.run_btn.state(on(not self.busy))
        self.sync_btn.state(on(not self.busy))
        self.export_btn.state(on(not self.busy and self.result is not None))
        self.ping_btn.state(on(self._ping_ready()))

    def _current_tree(self):
        try:
            return self.trees[list(self.trees)[self.tabs.index(self.tabs.select())]]
        except (tk.TclError, IndexError):
            return None

    def _ping_ready(self):
        """True when the highlighted row is a device that has an IP address to ping."""
        tree = self._current_tree()
        if tree is None or self._src is None:
            return False
        paths = self._selected_device_paths(tree)
        return bool(paths) and bool(self._src.info_for(paths[0])[1])

    def _export_tip(self):
        if self.busy:
            return "A run is in progress - wait for it to finish."
        if self.result is None:
            return "Run an audit first - there is nothing to export yet."
        return "Save what is on screen (this site group and filter) to an Excel file."

    def _ping_tip(self):
        tree = self._current_tree()
        paths = self._selected_device_paths(tree) if tree is not None else []
        if not paths:
            return "Select a device row first (Devices, Matched or Missing tab)."
        if self._src is not None and not self._src.info_for(paths[0])[1]:
            return "The selected device has no IP address to ping."
        return "Ping the selected device's IP address until you press Stop ping (one ping at a time)."

    def _on_close(self):
        """Closing mid-run stops the pull/audit first (kills git and the audit child) instead of leaving them behind."""
        if self.busy:
            if not messagebox.askyesno("Run in progress", "A pull/audit is still running. Stop it and close?"):
                return                    # you changed your mind: nothing is stopped
            if self._ping is not None:
                self._ping.stop()
            self._stop_tool_quietly()
            self._remember_ui()
            self._cancel.set()
            self.withdraw()               # disappear now; give the worker a moment to kill git / the audit process
            self.after(500, self.destroy)
            return
        if self._ping is not None:
            self._ping.stop()             # never leave a ping.exe running after the window is gone
        self._stop_tool_quietly()
        self._remember_ui()
        self.destroy()

    def cancel_audit(self):
        self._cancel.set()
        self.status_var.set("Canceling...")

    # ---------- Table helpers ----------
    def _show_detail(self, tree):
        """Show the full, untruncated text of the single selected row below the tables."""
        sel = tree.selection()
        text = ""
        if len(sel) == 1:
            vals = self._row_values(tree, sel[0])
            text = "\n".join(f"{c}: {v}" for c, v in zip(tree["columns"], vals) if str(v))
            note = self._notes.get(tree, {}).get(sel[0], "")
            if note:
                text += f"\nStatus: {note}"
        site_text, self._site_copy = self._site_info(tree) if len(sel) == 1 else ("", "")
        if site_text:
            text += ("\n\n" if text else "") + site_text
        self.site_btn.state(["!disabled"] if self._site_copy else ["disabled"])
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self._highlight_filter(text)
        self.detail.configure(state="disabled")
        self._update_buttons()                        # Ping selected depends on what is highlighted

    def _highlight_filter(self, text):
        """Green background on every place the Filter devices text appears in the Details box (not case sensitive), so a
        click on a filtered device shows why it is listed."""
        self.detail.tag_remove("match", "1.0", "end")
        f = self.filter_var.get().strip().lower()
        if not (f and text):
            return
        low, i = text.lower(), 0
        while True:
            i = low.find(f, i)
            if i < 0:
                return
            self.detail.tag_add("match", f"1.0+{i}c", f"1.0+{i + len(f)}c")
            i += len(f)

    def _site_info(self, tree):
        """(text for the Details tab, text for Copy site info) for the selected Curveball device: its NetBox site's
        physical address and East/West + Single/Dual (the site group). ('', '') for any other row. The copy text is ''
        until NetBox has told us about the site."""
        paths = self._selected_device_paths(tree) if self._src is not None else []
        if not paths or self._group(paths[0]) != "Curveball":
            return "", ""
        site, sites, s, ifaces, rows = self._site_facts(self._src.info_for(paths[0])[0])
        text, copy = [], []
        if not site:
            text.append("Site info: no NetBox site can be worked out from this hostname.")
        elif not sites:
            text += [f"Site: {site}", "Site info: run Sync device info from NetBox to load the Curveball sites."]
        elif not s:
            text += [f"Site: {site}", "Site info: this site was not found in NetBox at the last sync."]
        else:
            stype = audit_core.site_type(s.get("group", ""))
            text += [f"Site: {site}", f"Site type: {stype or 'not in the site group name'}",
                     f"Site group: {s.get('group') or '-'}", f"Physical address: {s.get('address') or '-'}"]
            copy += [f"Site: {site}", f"Type: {stype or s.get('group') or '-'}", f"Address: {s.get('address') or '-'}"]
        if ifaces is None:
            text.append("Circuit IDs: run Sync device info from NetBox to load them.")
        elif rows is None:
            text.append("Circuit IDs: this device was not found in NetBox at the last sync.")
        elif not rows:
            text.append("Circuit IDs: no interface has a description in NetBox.")
        else:
            text.append("Circuit IDs (NetBox interface descriptions):")
            lines = [_circuit_line(r) for r in rows]          # one line per interface: name: Circuit ID: IP address
            text += [f"  {ln}" for ln in lines]
            copy += lines
        return "\n".join(text), "\n".join(copy)

    def copy_site_info(self):
        if self._site_copy:
            self.to_clipboard(self._site_copy)
            self.status_var.set("Site info copied")

    def _sort_by(self, name, idx):
        """Header click: sort that column; click again to reverse."""
        col, rev = self._sort.get(name, (None, False))
        self._sort[name] = (idx, (not rev) if col == idx else False)
        self._dirty.add(name)
        self._render_visible()

    @staticmethod
    def _ip_key(v):
        parts = str(v).split(".")
        if len(parts) == 4 and all(p.isdigit() for p in parts):
            return (0, tuple(int(p) for p in parts))  # sort IPs numerically, not as text
        return (1, (str(v).lower(),))

    def _make_key(self, name, idx):
        """Sort key for a tab, built once per render (not per row). Ties fall back to hostname, then loopback."""
        if idx is None:
            return _sortkey
        if name == "Matched" and self.trees[name]["columns"][idx] == "Line":  # order by how many lines matched
            def col(row):
                return len(row[idx] or ())
        else:
            is_ip = self.trees[name]["columns"][idx] == "Loopback IP"  # one Tk call per sort, not one per row

            def col(row):
                v = row[idx] if idx < len(row) else ""
                return self._ip_key(v) if is_ip else str(v or "").lower()
        return lambda row: (col(row), _sortkey(row))

    LAZY_CAP = 200  # matched lines drawn under a device when it is expanded; the rest are summarized in one row

    def _on_open(self, tree):
        """A device row with many matched lines was expanded: draw its lines now (not for every device up front)."""
        iid = tree.focus()
        if iid in self._lazy.get(tree, {}):
            self._fill_children(tree, iid)

    def _fill_children(self, tree, parent, full=False):
        info = self._lazy[tree].get(parent)
        if not info:
            return
        path, hits, shown = info
        want = len(hits) if full else min(len(hits), self.LAZY_CAP)
        if shown >= want:
            return
        for kid in tree.get_children(parent):
            self._rows[tree].pop(kid, None)
            self._refs[tree].pop(kid, None)
        tree.delete(*tree.get_children(parent))
        for n, line in hits[:want]:
            self._insert(tree, parent, ("", "", "", "", "", f"line {n}: {line}"), (path, n))
        if want < len(hits):
            self._insert(tree, parent, ("", "", "", "", "", f"... {len(hits) - want} more matched lines - double-click to open "
                                                            f"the config (Copy includes all of them)"), (path, None))
        info[2] = want

    def _insert(self, tree, parent, values, ref=None, tag=None, note=""):
        """Insert a row and remember its original (unmangled) values and, optionally, its config (path, line).
        tag ('bad' / 'warn' / 'dim') colors the row; note says why (shown in the Details tab)."""
        iid = tree.insert(parent, "end", values=values, tags=(tag,)) if tag else tree.insert(parent, "end", values=values)
        self._rows[tree][iid] = tuple(values)
        if ref:
            self._refs[tree][iid] = ref
        if note:
            self._notes.setdefault(tree, {})[iid] = note
        return iid

    def _row_flag(self, p):
        """(tag, why) for a device row: red = no IP address anywhere, amber = NetBox does not know it (only judged
        after a NetBox sync, and never for Curveball devices, which NetBox does not describe)."""
        if not self.color_var.get():
            return None, ""
        if not self._info(p)[1]:
            return "bad", "No IP address in the config or in NetBox, so there is nothing to ping."
        if self.netbox and self._group(p) != "Curveball" and p not in self._src.nb_matched:
            return "warn", ("Not found in NetBox (by name, as a virtual machine, or by its loopback IP), so the IP, "
                            "role and serial come from the config only.")
        return None, ""

    # ---------- Config viewer ----------
    def _on_double_click(self, event, tree):
        if tree.identify_region(event.x, event.y) != "cell":  # leave the expand/collapse arrow alone
            return None
        ref = self._refs.get(tree, {}).get(tree.identify_row(event.y))
        if ref:
            self.open_config(*ref)
            return "break"  # don't also expand/collapse the row
        return None

    def _view_config_ctx(self):
        tree, iid, _ = self._ctx
        ref = self._refs.get(tree, {}).get(iid) if tree else None
        if ref:
            self.open_config(*ref)
        else:
            self.status_var.set("Right-click a device row to view its config")

    def _refresh_viewers(self):
        """New data arrived: drop closed viewers, reload open ones from disk with the current audit's highlights."""
        for path, v in list(self._viewers.items()):
            if not v.winfo_exists():
                del self._viewers[path]
                continue
            try:
                text = audit_core.read_config(path)
            except Exception:  # file removed/unreadable after the pull
                v.destroy()
                del self._viewers[path]
                continue
            hits = [n for n, _ in self._hits.get(path, [])]
            host = self._src.info_for(path)[0] if self._src else parse.stem_name(path)
            v.reload(f"{host}  -  {path}  (commit {self.commit})", text, hits,
                     self.pattern_used if self.result else "")

    # ---------- Compare two devices
    def _ctx_device(self):
        """(path, hostname, site group) of the device under the right-click, or None (not a device row)."""
        tree = self._ctx[0]
        paths = self._selected_device_paths(tree) if tree is not None else []
        if not paths:
            return None
        path = paths[0]
        host = self._src.info_for(path)[0] if self._src else parse.stem_name(path)
        return path, host, (self._group(path) if self._src else "")

    def _update_compare_menu(self, tree, iid):
        dev = self._ctx_device() if iid else None
        first = self._cmp_first
        self._menu.entryconfigure(self.CMP_START, state="normal" if dev else "disabled")
        label, state = "Compare with ...", "disabled"
        if first:
            label = f'Compare with "{first[1]}"'
            if dev and dev[0] != first[0]:
                first_group = self._group(first[0]) if self._src else first[2]   # fresh: NetBox may have changed it
                if dev[2] == first_group:
                    state = "normal"
                else:
                    label += f"  (not allowed: {first_group} vs {dev[2]})"
        self._menu.entryconfigure(self.CMP_WITH, state=state, label=label)
        self._menu.entryconfigure(self.CMP_CLEAR, state="normal" if first else "disabled")

    def compare_start(self):
        dev = self._ctx_device()
        if not dev:
            self.status_var.set("Right-click a device row to start a compare")
            return
        self._cmp_first = dev
        self.status_var.set(f'Compare started with "{dev[1]}" ({dev[2]}) - right-click another {dev[2]} device and '
                            f'choose Compare with "{dev[1]}"')

    def compare_clear(self):
        self._cmp_first = None
        self.status_var.set("Compare start cleared")

    def compare_with_first(self):
        dev, first = self._ctx_device(), self._cmp_first
        if not first:
            self.status_var.set('Right-click a device and choose "Start compare from this device" first')
            return
        if not dev:
            self.status_var.set("Right-click the second device row to compare it")
            return
        if dev[0] == first[0]:
            self.status_var.set("That is the same device - pick a different one to compare with")
            return
        first_group = self._group(first[0]) if self._src else first[2]
        if dev[2] != first_group:                    # configs from different site groups are never comparable
            self.status_var.set(f"Can't compare a {first_group} device with a {dev[2]} device - "
                                f"pick another {first_group} device")
            return
        self.open_compare(first[0], dev[0])

    def open_compare(self, path_a, path_b):
        if self._src and self._group(path_a) != self._group(path_b):      # the rule, enforced here too
            self.status_var.set(f"Can't compare a {self._group(path_a)} device with a {self._group(path_b)} device")
            return
        sides = []
        for path in (path_a, path_b):
            try:
                text = audit_core.read_config(path)
            except Exception as e:  # noqa: BLE001 - file removed / binary / unreadable
                messagebox.showerror("Can't compare", f"{path}\n\n{e}")
                return
            host, loop = self._src.info_for(path) if self._src else (parse.stem_name(path), "")
            sides.append((f"{host}  ({path})", text, host, loop))
        CompareViewer(self, sides[0], sides[1], self.commit)
        self.status_var.set(f"Comparing {sides[0][2]} with {sides[1][2]}")

    def open_config(self, path, line=None):
        hits = [n for n, _ in self._hits.get(path, [])]
        pattern = self.pattern_used if self.result else ""
        v = self._viewers.get(path)
        if v is not None and v.winfo_exists():  # already open: bring it forward, synced to the latest audit
            v.update_audit(hits, pattern)
            v.lift()
            v.focus_force()
            if line:
                v.goto(line)
            return
        try:
            text = audit_core.read_config(path)
        except Exception as e:
            messagebox.showerror("Can't open config", f"{path}\n\n{e}")
            return
        host = self._src.info_for(path)[0] if self._src else parse.stem_name(path)
        title = f"{host}  -  {path}  (commit {self.commit})"
        self._viewers[path] = ConfigViewer(self, title, text, hits, line, pattern)

    def _row_values(self, tree, iid):
        """Original values for a row; nested matched lines inherit hostname/loopback from their device row."""
        rows = self._rows[tree]
        vals = list(rows[iid]) if iid in rows else list(tree.item(iid, "values"))
        parent = tree.parent(iid)
        if parent and parent in rows:
            pv = rows[parent]
            vals[:5] = pv[:5]  # hostname, loopback, device type, model, serial
        return vals

    def _select_all(self, tree):
        ids = []
        for top in tree.get_children():
            ids.append(top)
            ids.extend(tree.get_children(top))
        tree.selection_set(ids)
        return "break"

    # ---------- Copy support ----------
    def to_clipboard(self, text):
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update_idletasks()

    def copy_rows(self, tree, all_rows=False, headers=False):
        if tree is None:
            return
        selected = set(tree.selection())
        chosen = []
        for top in tree.get_children():
            if all_rows or top in selected:
                self._fill_children(tree, top, full=True)  # copy every matched line, not just the drawn ones
            kids = tree.get_children(top)
            if all_rows or top in selected:
                chosen.extend(kids if kids else [top])  # a device with several lines copies one row per line
            else:
                chosen.extend(k for k in kids if k in selected)
        lines = ["\t".join(str(v) for v in self._row_values(tree, i)) for i in chosen]
        if headers:
            lines.insert(0, "\t".join(tree["columns"]))
        if lines:
            self.to_clipboard("\n".join(lines))

    def _copy_cell(self):
        tree, iid, col_idx = self._ctx
        if tree is None or not iid or col_idx is None or col_idx < 0:
            return
        vals = self._row_values(tree, iid)
        if col_idx < len(vals):
            self.to_clipboard(str(vals[col_idx]))

    def _context_menu(self, event, tree):
        iid = tree.identify_row(event.y)
        col = tree.identify_column(event.x)  # '#0' is the tree arrow column -> ignored for cell copy
        col_idx = int(col.replace("#", "")) - 1 if col else None
        if iid and iid not in tree.selection():
            tree.selection_set(iid)
        self._ctx = (tree, iid, col_idx)
        self._update_compare_menu(tree, iid)
        self._update_curveball_menu(iid)
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()

    # ---------- Actions ----------
    def refresh(self, sync):
        if self.busy:
            self.status_var.set("Busy - wait for the current run to finish")
            return
        pattern = self.pattern_var.get()
        if not pattern.strip():
            pattern = ""  # blank/only-spaces counts as empty; otherwise the text is used exactly as typed
        self.pending_note = ""
        if not pattern and not sync:
            messagebox.showwarning("Missing input", "Enter a line to audit.")
            return
        self._set_busy(True)
        self._cancel.clear()
        self.cancel_btn.state(["!disabled"])
        self._start_polling()
        self.status_var.set("Pulling latest from GitHub..." if sync else "Running audit...")
        threading.Thread(target=workers.pull_and_audit, args=(self.q, self._cancel, sync, pattern),
                         daemon=True).start()

    def _poll_queue(self):
        try:
            while True:
                self._handle(self.q.get_nowait())
        except queue.Empty:
            pass
        except Exception as e:  # never let one bad message kill the GUI
            log.exception("Error while handling a message")
            self.status_var.set(f"Internal error: {e}  (details in {os.path.basename(settings.LOG_PATH)})")
        finally:
            if self.busy or self.nb_busy or self._ping is not None or self._cb_run is not None or not self.q.empty():
                self.after(100, self._poll_queue)
            else:
                self._polling = False  # idle: no polling until the next refresh/export

    def _apply_sync(self, info):
        if not info:
            return
        self.commit = info["commit"]
        self.commit_time = info["commit_time"]
        if info["ok"]:
            self.last_sync = info["synced_at"]
            self.sync_warning = ""
        else:
            self.sync_warning = f"Pull failed ({info['error']}) - using cached configs"
        self._update_sync_label()

    def _update_sync_label(self):
        parts = []
        if self.last_sync:
            parts.append(f"Configs last pulled from GitHub: {self.last_sync.strftime(TS_FMT)}")
        else:
            parts.append("Configs not pulled from GitHub this session")
        if self.commit_time:
            parts.append(f"Newest config change (commit {self.commit}): {self.commit_time.strftime(TS_FMT)}")
        elif self.commit != "?":
            parts.append(f"Commit {self.commit} (commit time unavailable)")
        if self.netbox_note:
            parts.append(self.netbox_note)
        warnings = settings.CONFIG_PROBLEMS + ([self.sync_warning] if self.sync_warning else [])
        parts.extend(f"WARNING: {w}" for w in warnings)
        self.sync_var.set("   |   ".join(parts))
        self.sync_label.configure(foreground=theme.current()["warn" if warnings else "info"])

    def _handle(self, msg):
        """Route a queue message to its handler (see _handlers). Pull/audit/export messages end the run, so the
        buttons always come back afterwards, even if the handler raised; NetBox and ping messages run alongside
        audits and don't touch that lock."""
        handler = self._handlers[type(msg)]
        if isinstance(msg, BACKGROUND_MESSAGES):
            handler(msg)
            return
        try:
            handler(msg)
        finally:
            self._set_busy(False)

    def _show_new_data(self):
        self._set_source()
        self._fill_tables()
        self._refresh_viewers()

    def _on_synced(self, m: Synced):
        self._apply_sync(m.sync_info)
        self.inventory = m.inventory
        self.result = None  # any earlier audit is stale relative to this pull
        self.pattern_used = ""
        status = f"Repo {m.sync_info['status']} | commit {self.commit}" if m.sync_info else f"commit {self.commit}"
        note = self.pending_note or "Enter a line to audit and press Run Audit"
        self.status_var.set(f"{status} | {note}")
        self._show_new_data()

    def _on_audit_done(self, m: AuditDone):
        self._apply_sync(m.sync_info)
        if m.commit != "?":
            self.commit = m.commit
        self.result, self.pattern_used, self.result_commit = m.result, m.pattern, m.commit
        extra = f" | repo {m.sync_info['status']}" if m.sync_info else ""
        warn = " | WARNING: using cached configs" if self.sync_warning else ""
        self.status_var.set(f"Last run: {datetime.now().strftime(TS_FMT)} | commit {self.commit}"
                            f"{extra}{warn} | {settings.LOCAL_REPO_DIR}")
        self._show_new_data()

    def _on_canceled(self, m: Canceled):
        self._apply_sync(m.sync_info)
        if m.sync_info and m.sync_info["commit"] != self.result_commit:
            # the pull changed the configs, so the old audit no longer describes them
            self.result, self.pattern_used = None, ""
            if m.inventory is not None:
                self.inventory = m.inventory
            self._show_new_data()
            self.status_var.set("Audit canceled - configs were updated, so the old results were cleared")
        else:
            self.status_var.set("Audit canceled - the tables still show the previous results")

    def _on_failed(self, m: Failed):
        self.status_var.set(f"ERROR: {m.message}")
        self._set_busy(False)  # re-enable buttons before the modal dialog, not after
        messagebox.showerror("Error", m.message)

    def _on_exported(self, m: Exported):
        paths = m.paths
        # Open the report in Excel (or the folder if it fell back to multiple CSVs)
        try:
            os.startfile(paths[0] if len(paths) == 1 else os.path.dirname(paths[0]))
            self.status_var.set(f"Exported: {paths[0]}")
        except (OSError, AttributeError) as ex:  # no Excel / no file association / not Windows
            self.status_var.set(f"Exported: {paths[0]}  (couldn't open it automatically: {ex})")

    def _on_export_failed(self, m: ExportFailed):
        self.status_var.set(f"Export failed: {m.message}")
        self._set_busy(False)
        messagebox.showerror("Export failed", m.message)

    # ---------- Ping ----------
    PING_IDLE_TEXT = "No ping running - highlight a device above, then click Start ping"
    PING_LOG_MAX_LINES = 2000  # the log keeps the newest lines so a ping left running for days can't grow forever

    def ping_selected(self, tree=None):
        """Start a continuous ping to the loopback IP of the selected device (works on Devices, Matched, Missing)."""
        if tree is None:
            try:
                tree = self.trees[list(self.trees)[self.tabs.index(self.tabs.select())]]
            except tk.TclError:
                return
        paths = self._selected_device_paths(tree)
        if not paths:
            self.status_var.set("Select a device row first (Devices, Matched or Missing tab), then click Ping selected")
            return
        path = paths[0]
        host, loop = self._src.info_for(path) if self._src else (parse.stem_name(path), "")
        if not loop:
            self.status_var.set(f"{host} has no loopback IP, so there is nothing to ping")
            return
        try:
            session = pinger.PingSession(self.q, loop)
            session.start()
        except ValueError as e:
            self.status_var.set(str(e))
            return                        # a ping that is already running carries on
        except OSError as e:
            messagebox.showerror("Ping", f"Could not start ping: {e}")
            return
        if self._ping is not None:        # only now is the old ping replaced
            self._ping.stop()
            self._ping_log(f"--- stopped (replaced by a new ping): {self._ping_label} | "
                           f"{self._ping.stats.summary()} ---")
        self._ping, self._ping_label = session, f"{host} ({loop})"
        self._ping_log(f"--- pinging {self._ping_label} - started {datetime.now().strftime(TS_FMT)} ---")
        self.ping_status_var.set(f"Pinging {self._ping_label}  |  waiting for the first reply...")
        self._set_ping_buttons(running=True)
        self.bottom.select(self.ping_frame)
        self._start_polling()
        more = f" (first of {len(paths)} selected - one ping at a time)" if len(paths) > 1 else ""
        self.status_var.set(f"Pinging {self._ping_label}{more} - press Stop ping to end")

    def _selected_device_paths(self, tree):
        """Devices behind the selected rows, top-most row on screen first (a matched-line row counts as its device)."""
        refs = self._refs.get(tree, {})
        tops = {}
        for iid in tree.selection():
            top = tree.parent(iid) or iid
            ref = refs.get(top) or refs.get(iid)
            if ref:
                tops[top] = ref[0]
        return [tops[t] for t in sorted(tops, key=tree.index)]

    def stop_ping(self):
        """Ends the running ping right away; the log gets its closing line when the process has gone."""
        if self._ping is not None:
            self._ping.stop()
            self._set_ping_buttons(running=False)

    def _set_ping_buttons(self, running):
        """Both Stop ping buttons (top row and Ping log tab) are only usable while a ping is running."""
        for btn in (self.stop_ping_btn, self.log_stop_btn):
            btn.state(["!disabled"] if running else ["disabled"])

    def _on_ping_line(self, m: PingLine):
        if self._ping is None or m.session != self._ping.id:
            return  # a late line from a ping that was replaced
        self._ping_log(m.text, fail=m.failed)
        self.ping_status_var.set(f"Pinging {self._ping_label}  |  {m.summary}")

    def _on_ping_ended(self, m: PingEnded):
        if self._ping is None or m.session != self._ping.id:
            return
        self._ping_log(f"--- {m.reason}: {self._ping_label} | {m.summary} ---")
        self.ping_status_var.set(f"Ping {m.reason}: {self._ping_label}  |  {m.summary}")
        self.status_var.set(f"Ping {m.reason}: {self._ping_label}")
        self._ping = None
        self._set_ping_buttons(running=False)

    def _ping_log(self, text, fail=False):
        _append_log(self.ping_text, text, fail, self.PING_LOG_MAX_LINES, 200)

    def clear_ping_log(self):
        """Empties the log. If no ping is running, the leftover 'Ping stopped: ...' status goes too; a running
        ping keeps its live status line."""
        _empty_log(self.ping_text)
        if self._ping is None:
            self.ping_status_var.set(self.PING_IDLE_TEXT)

    def copy_ping_log(self):
        self.to_clipboard(self.ping_text.get("1.0", "end-1c"))

    # ---------- Curveball Tools ----------
    TOOL_IDLE_TEXT = "No tool running - right-click a Curveball device > Curveball Tools"
    TOOL_LOG_MAX_LINES = 5000

    def _start_curveball_check(self, show=False):
        """Look at the Curveball Tools folder and Python in the background (the answer arrives as CbReady)."""
        self._cb_show = show or self._cb_show
        if show:
            self.status_var.set("Checking the Curveball Tools...")
        threading.Thread(target=workers.curveball_check_job, args=(self.q,), daemon=True).start()
        self._start_polling()

    def _on_cb_ready(self, m: CbReady):
        self._cb = m.state
        log.info("Curveball Tools: %s", curveball.status_text(m.state).replace("\n", " | "))
        if self._cb_show:
            self._cb_show = False
            self.status_var.set(m.state.summary())
            messagebox.showinfo("Curveball Tools status", curveball.status_text(m.state))

    def _cb_blocker(self, group, model, loop):
        """Why a Curveball tool cannot be started on this device right now ('' = it can)."""
        st = self._cb
        if group != "Curveball":
            return f"Only for Curveball devices (this one is {group or 'not a device'})"
        if (model or "").strip().upper() != curveball.RUNS_ON_MODEL:
            return f"These tools log in to an {curveball.RUNS_ON_MODEL} (this device is {model or 'of unknown model'})"
        if not loop:
            return "This device has no IP address"
        if st is None:
            return "Still checking the Curveball Tools - try again in a moment"
        if st.problems:
            return "Not ready: " + st.problems[0][:90] + " (View > Curveball Tools status)"
        if self._cb_run is not None:
            return "A tool is already running - stop it first (Tool output tab)"
        return ""

    def _update_curveball_menu(self, iid):
        """Rebuild the Curveball Tools submenu for the device under the right-click: every tool is listed, but only the
        ones that can be started from here (and fit this device) are clickable."""
        st, menu = self._cb, self._cb_menu
        menu.delete(0, "end")
        self._cb_other.delete(0, "end")
        dev = self._ctx_device() if iid else None
        if st is not None and not st.exists:           # no Curveball Tools on this PC: the entry stays grayed out
            self._menu.entryconfigure(self.CB_ITEM, state="disabled")
            return
        self._menu.entryconfigure(self.CB_ITEM, state="normal" if dev else "disabled")
        if not dev:
            return
        path, _host, group = dev
        loop = self._src.info_for(path)[1] if self._src else ""
        why = self._cb_blocker(group, self._model(path) if self._src else "", loop)
        if st is None:
            menu.add_command(label=why, state="disabled")
            return
        if why:
            menu.add_command(label=why, state="disabled")
            menu.add_separator()
        for tool in st.tools:
            if tool.runnable:
                menu.add_command(label=tool.name, state="disabled" if why else "normal",
                                 command=lambda t=tool: self.run_curveball_tool(t))
        others = [t for t in st.tools if not t.runnable]
        if others:
            menu.add_separator()
            for tool in others:
                self._cb_other.add_command(label=f"{tool.name}   [runs from: {tool.ran_from or '?'}]", state="disabled")
            menu.add_cascade(label="Not available from here yet", menu=self._cb_other)

    def _saved_logins(self) -> dict:
        """Logins to pre-fill: this session's memory first, else Windows Credential Manager (if the user chose that)."""
        got = self._logins.recall()
        if got:
            return got
        got = credstore.load()
        self._remembered = bool(got)
        return got

    def _expire_logins(self):
        self._logins.expire()
        self.after(60000, self._expire_logins)

    def forget_logins(self):
        """View > Forget saved tool logins: clears this session's memory and anything saved in Credential Manager."""
        self._logins.forget()
        credstore.forget()
        self._remembered = False
        self.status_var.set("Tool logins forgotten (session memory and Windows Credential Manager)")

    def run_curveball_tool(self, tool):
        """Ask for the login, then run the tool on the device under the right-click. The login is remembered for this
        session (memory only); Windows Credential Manager only if the Remember box is ticked."""
        dev = self._ctx_device()
        if not dev or not self._src:
            self.status_var.set("Right-click a device row, then choose a tool")
            return
        path, host, group = dev
        loop = self._src.info_for(path)[1]
        why = self._cb_blocker(group, self._model(path), loop)
        if why:
            self.status_var.set(why)
            return
        jira = tool.supports_jira
        dlg = CurveballLogin(self, tool.name, host, loop, tool.desc, ds1_kind=tool.ds1_kind, needs_gsx=tool.needs_gsx,
                             jira=jira, prefill=self._saved_logins(), can_remember=credstore.available(),
                             remember_default=self._remembered,
                             jira_status=credstore.curveball_jira_status() if jira else ("ok", ""))
        self.wait_window(dlg)
        if dlg.result is None:
            return
        username, password = dlg.result
        extra = dict(getattr(dlg, "extra", None) or {})     # DS1s, GSX login, JIRA ticket
        remember = extra.pop("remember", None)
        keep = {"infra_user": username, "infra_pass": password,
                "gsx_user": extra.get("gsx_user", ""), "gsx_pass": extra.get("gsx_password", "")}
        self._logins.remember(keep)
        save_failed = False
        if remember is True:
            self._remembered = credstore.save(keep)
            save_failed = not self._remembered
        elif remember is False and self._remembered:
            credstore.forget()                              # the box was unticked: stop keeping them
            self._remembered = False
        keep = None
        try:
            run = curveball.ToolRun(self.q, self._cb, tool, loop, username, password, **extra)
            run.start()
        except (ValueError, OSError) as e:
            self.status_var.set(f"Could not start {tool.name}: {e}")
            messagebox.showerror("Curveball Tools", f"Could not start {tool.name}:\n\n{e}")
            return
        finally:
            username = password = extra = None     # not kept anywhere in this window
        self._cb_run, self._cb_label, self._cb_report, self._cb_jira = run, f"{tool.name} on {host} ({loop})", "", ""
        self._tool_log(f"--- {self._cb_label} - started {datetime.now().strftime(TS_FMT)} ---")
        if save_failed:
            self._tool_log("[!] Could not save the login to Windows Credential Manager (it is still kept for this session).")
        self.tool_status_var.set(f"Running {self._cb_label}...")
        self._set_tool_buttons(running=True)
        self.bottom.select(self.tool_frame)
        self._start_polling()
        self.status_var.set(f"Running {self._cb_label} - output is in the Tool output tab")

    def _on_tool_line(self, m: ToolLine):
        if self._cb_run is None or m.session != self._cb_run.id:
            return                                   # a late line from a run that was replaced
        if "[JIRA]" in m.text:
            self._cb_jira = m.text.strip()
        self._tool_log(m.text, fail="[!]" in m.text or m.text.startswith("Traceback"))

    def _on_tool_ended(self, m: ToolEnded):
        if self._cb_run is None or m.session != self._cb_run.id:
            return
        report = m.report if m.report and os.path.isfile(m.report) else ""
        self._tool_log(f"--- {self._cb_label}: {m.reason} ---")
        if getattr(self._cb_run, "auth_failed", False):      # a rejected login must not stay saved and pre-filled
            self._logins.forget()
            if self._remembered:
                credstore.forget()
                self._remembered = False
            self._tool_log("The saved tool logins were cleared (session memory and Windows Credential Manager). "
                           "Type the login again next time.")
        if m.report and not report:
            self._tool_log(f"(the tool named a report file that does not exist here: {m.report})")
        elif report:
            self._tool_log(f"Report: {report}")
        self.tool_status_var.set(f"{self._cb_label}: {m.reason}")
        self.status_var.set(f"{self._cb_label}: {m.reason}" + (f" - {self._cb_jira}" if self._cb_jira else ""))
        self._cb_report = report
        self._cb_run = None
        self._set_tool_buttons(running=False)

    def _set_tool_buttons(self, running):
        self.tool_stop_btn.state(["!disabled"] if running else ["disabled"])
        self.tool_report_btn.state(["!disabled"] if (self._cb_report and not running) else ["disabled"])

    def stop_tool(self):
        if self._cb_run is not None:
            self._cb_run.stop()
            self.tool_stop_btn.state(["disabled"])

    def _stop_tool_quietly(self):
        if self._cb_run is not None:
            self._cb_run.stop()                      # never leave a tool running after the window is gone

    def open_tool_report(self):
        path = self._cb_report
        if not (path and os.path.isfile(path)):
            self.status_var.set("The report file is not there any more")
            return
        try:
            os.startfile(path)                       # Windows: opens it with whatever your PC uses for that file type
        except (AttributeError, OSError) as e:
            self.status_var.set(f"Could not open the report ({e}). It is at: {path}")

    def _tool_log(self, text, fail=False):
        _append_log(self.tool_text, text, fail, self.TOOL_LOG_MAX_LINES, 500)

    def clear_tool_log(self):
        _empty_log(self.tool_text)
        if self._cb_run is None:
            self._cb_report = ""                     # Clear also forgets the last report: Open report grays out
            self._set_tool_buttons(running=False)
            self.tool_status_var.set(self.TOOL_IDLE_TEXT)

    def copy_tool_log(self):
        self.to_clipboard(self.tool_text.get("1.0", "end-1c"))

    # ---------- NetBox sync ----------
    def sync_netbox(self):
        if self.nb_busy:
            return
        if not messagebox.askokcancel(
                "Sync device info from NetBox",
                "This pulls device info (device type, primary IPv4 and serial number) from NetBox for the BWUS/BWI devices in the repo "
                "(everything in NetBox if the repo has not been scanned yet), and, for the Curveball devices, the site group, physical address "
                "and circuit IDs (interface descriptions). It can take a minute or two.\n\n"
                "The window stays usable while it runs. Continue?"):
            return
        # URL comes pre-filled from the last sync (it's not secret); the API token is asked for every time
        url = (self.netbox or {}).get("_meta", {}).get("url", "") or settings.NETBOX_URL
        dlg = NetboxLogin(self, url)
        self.wait_window(dlg)
        if not dlg.result:
            return
        url, token = dlg.result
        source = self.result or self.inventory       # the repo's devices, before any NetBox values were applied
        names = audit_core.netbox_device_names(source) if source is not None else None   # None: not scanned yet -> pull all
        ips = audit_core.netbox_ip_candidates(source) if source is not None else None
        sites = audit_core.netbox_site_names(source) if source is not None else None
        curveball = audit_core.netbox_curveball_hosts(source) if source is not None else None
        self.nb_busy = True
        self._nb_cancel, self._nb_started = threading.Event(), time.time()
        self._nb_note, self._nb_prog = "starting", ""
        self._nb_unit = "names" if names is not None else "devices"
        self.nb_btn.configure(text="Cancel NetBox sync", command=self.cancel_netbox)   # the same button stops it
        self._start_polling()
        self._nb_tick()
        threading.Thread(target=workers.netbox_sync_job, args=(self.q, url, token, names, self._nb_cancel, ips, sites, curveball),
                         daemon=True).start()

    def _nb_show(self):
        secs = int(time.time() - self._nb_started)
        prog = f"  |  {self._nb_prog}" if self._nb_prog else ""
        self.status_var.set(f"NetBox sync running ({secs // 60}:{secs % 60:02d}) - {self._nb_note}{prog}   "
                            f"[Cancel NetBox sync stops it]")

    def _nb_tick(self):
        """Once a second while the sync runs: refresh the clock, so a slow NetBox looks slow, not frozen."""
        if self.nb_busy:
            self._nb_show()
            self.after(1000, self._nb_tick)

    def _on_nb_note(self, m: NbNote):
        self._nb_note = m.text
        if m.text.startswith("waiting for NetBox: page"):      # it fell back to pulling every device
            self._nb_unit = "devices"
        self._nb_show()

    def _on_nb_progress(self, m: NbProgress):
        self._nb_prog = f"{m.fetched} of {m.total} {self._nb_unit} done"
        self._nb_show()

    def cancel_netbox(self):
        """Stop a running sync. A request already sent cannot be recalled, but its answer is ignored and the cache is
        left exactly as it was."""
        if not self.nb_busy:
            return
        if self._nb_cancel is not None:
            self._nb_cancel.set()
        self._nb_finished()
        self.status_var.set("NetBox sync canceled - nothing was changed (a request already in flight is ignored)")

    def _nb_finished(self):
        self.nb_busy = False
        self.nb_btn.configure(text="Sync device info from NetBox", command=self.sync_netbox)
        self.nb_btn.state(["!disabled"])

    def _on_nb_done(self, m: NbDone):
        self._nb_finished()
        self.netbox = audit_core.load_netbox()
        self._set_source()  # re-apply NetBox device type / primary IPv4 to the data on screen
        self._fill_tables()
        how = f"asked about {m.info['asked']} repo device names" if m.info.get("asked") is not None else m.info["mode"]
        extra = "" if m.info["mode"] in ("repo devices only", "all devices") else f" - {m.info['mode']}"
        ip = ""
        if m.info.get("vm_asked"):
            ip += f"; VM lookup found {m.info.get('vm_found', 0)} virtual machines (asked about {m.info['vm_asked']} unmatched names)"
            if m.info.get("vm_error"):
                ip += f" ({m.info['vm_error']})"
        if m.info.get("ip_asked"):
            ip += f"; IP fallback found {m.info.get('ip_found', 0)} of {m.info['ip_asked']} devices NetBox knows by another name"
            if m.info.get("ip_error"):
                ip += f" ({m.info['ip_error']})"
        if m.info.get("site_asked"):
            ip += f"; Curveball sites: found {m.info.get('site_found', 0)} of {m.info['site_asked']}"
            if m.info.get("site_error"):
                ip += f" ({m.info['site_error']})"
        if m.info.get("cb_asked"):
            ip += (f"; Curveball circuit IDs and IP addresses: {m.info.get('circuits', 0)} devices have described interfaces "
                   f"({m.info.get('cb_found', 0)} of {m.info['cb_asked']} found in NetBox)")
            if m.info.get("iface_error"):
                ip += f" ({m.info['iface_error']})"
        self.status_var.set(f"NetBox sync done: {m.info['count']} devices found ({m.info['with_ip']} with a primary IPv4); "
                            f"{how}{extra}{ip}")

    def _on_nb_failed(self, m: NbFailed):
        self._nb_finished()
        self.status_var.set(f"NetBox sync failed: {m.message}")
        messagebox.showerror("NetBox sync failed", m.message)

    # ---------- Display ----------
    def _set_source(self):
        """New data arrived: reset the per-device caches and recompute the site-group totals once."""
        self._src = self.result or self.inventory
        self._hits = dict(self.result.matched) if self.result else {}
        if self._src and self.netbox:  # NetBox device type / primary IPv4 for BWUS + BWI devices (on a copy)
            self._src, n = audit_core.apply_netbox(self._src, self.netbox)
            by_ip = f", {len(self._src.via_ip)} matched by IP" if self._src.via_ip else ""
            self.netbox_note = (f"NetBox: {n} devices updated{by_ip} "
                                f"(pulled {(self.netbox.get('_meta') or {}).get('fetched_at', 'unknown')})")
        self._info_c, self._group_c = {}, {}
        self._gcounts = dict.fromkeys(parse.REAL_GROUPS, 0)
        if self._src:
            for p in self._src.devices:
                self._gcounts[self._group(p)] += 1
        self._update_sync_label()

    def _info(self, p):
        v = self._info_c.get(p)
        if v is None:
            v = self._info_c[p] = self._src.info_for(p)
        return v

    def _model(self, p):
        return self._src.model_for(p)

    def _serial(self, p):
        return self._src.serial_for(p)

    def _dtype(self, p):
        return self._src.type_for(p)

    def _group(self, p):
        v = self._group_c.get(p)
        if v is None:
            v = self._group_c[p] = self._src.group_for(p)
        return v

    def _schedule_fill(self, *_):
        """Debounce: wait until typing pauses before rebuilding the tables."""
        if self._fill_job:
            self.after_cancel(self._fill_job)
        self._fill_job = self.after(200, self._fill_tables)

    def _site_facts(self, host):
        """The NetBox cache's facts for a Curveball device, shared by the filter and the Details tab:
        (site name, sites cache or None, this site's record or None, interfaces cache or None, this device's circuit rows
        or None). The caches are None until a NetBox sync has loaded them."""
        nb = self.netbox or {}
        site = audit_core.site_name(host)
        sites, ifaces = nb.get("sites"), nb.get("interfaces")
        s = (sites or {}).get(site.lower()) if site else None
        rows = (ifaces or {}).get((host or "").strip().lower())
        return site, sites, s, ifaces, rows

    def _extra_text(self, p):
        """The rest of what the Details tab can show for a Curveball device, lower case, for the device filter: its NetBox
        site (name, group, type, physical address) and each circuit ID with its interface. '' for any other device."""
        nb = self.netbox or {}
        if not (nb.get("sites") or nb.get("interfaces")) or self._group(p) != "Curveball":
            return ""
        site, _sites, s, _ifaces, rows = self._site_facts(self._info(p)[0])
        s = s or {}
        parts = [site, s.get("group", ""), audit_core.site_type(s.get("group", "")), s.get("address", "")]
        for r in rows or []:
            parts += [r.get("name", ""), r.get("description", ""), *r.get("ips", [])]
        return "\n".join(parts).lower()

    def _view(self):
        """What's on screen: the selected site group plus the device filter (also used by Export)."""
        src = self._src
        group = self.group_var.get()
        f = self.filter_var.get().strip().lower()

        def keep(p):
            if group != "All" and self._group(p) != group:
                return False
            if f:
                host, loop = self._info(p)
                return (f in host.lower() or f in loop or f in src.model_for(p).lower()
                        or f in src.serial_for(p).lower() or f in src.type_for(p).lower()
                        or f in self._extra_text(p))
            return True

        return src.filtered(keep)

    def _fill_tables(self):
        """Recompute rows + counts for every tab (cheap), then draw only the tab being looked at."""
        if self._fill_job:
            self.after_cancel(self._fill_job)
            self._fill_job = None
        if not self._src:
            return
        audited = self.result is not None
        group = self.group_var.get()
        r = self._view()
        c = r.counts()
        g = self._gcounts
        filt = " (filtered)" if self.filter_var.get().strip() else ""
        tail = "      (All sites - " + "  ".join(f"{name}: {n}" for name, n in g.items()) + ")"
        if audited:
            self.summary_var.set(
                f"[{group}]{filt}  Audited: {c['audited']}   WITH line: {c['with_line']}   MISSING: {c['missing_line']}   "
                f"Empty: {c['empty']}   Skipped: {c['skipped']}   Errors: {c['errors']}" + tail)
        else:
            self.summary_var.set(
                f"[{group}]{filt}  Devices: {c['audited']}   Empty: {c['empty']}   Skipped: {c['skipped']}   "
                f"Errors: {c['errors']}   - no audit run yet" + tail)

        self._view_r = r
        counts = {  # tab titles need only counts; a tab's rows are built when it is drawn
            "Devices": len(r.devices),
            "Matched": len(r.matched) if audited else 0,
            "Missing": len(r.missing) if audited else 0,
            "Empty": len(r.empty),
            "Skipped / Errors": len(r.skipped) + len(r.errors),
        }
        for i, (name, n) in enumerate(counts.items()):
            self.tabs.tab(i, text=f"{name} ({n})")
        self._dirty = set(self.trees)
        self._render_visible()

    def _build_rows(self, name):
        """Unsorted rows for one tab from the current (filtered) view."""
        r, audited = self._view_r, self.result is not None
        if name == "Devices":
            return [(*self._info(p), self._dtype(p), self._model(p), self._serial(p), self._group(p), p)
                    for p in r.devices]
        if name == "Matched":
            return [(*self._info(p), self._dtype(p), self._model(p), self._serial(p), hits, p)
                    for p, hits in r.matched] if audited else []
        if name == "Missing":
            return [(*self._info(p), self._dtype(p), self._model(p), self._serial(p), p)
                    for p in r.missing] if audited else []
        if name == "Empty":
            return [(parse.stem_name(p),) for p in r.empty]
        return ([(parse.stem_name(p), why) for p, why in r.skipped]
                + [(parse.stem_name(p), f"ERROR: {e}") for p, e in r.errors])

    def _render_visible(self):
        """Rebuild the tree for the selected tab only; other tabs are rebuilt when you switch to them."""
        if self._view_r is None:
            return
        try:
            name = list(self.trees)[self.tabs.index(self.tabs.select())]
        except tk.TclError:
            return
        if name not in self._dirty:
            return
        self._dirty.discard(name)
        tree = self.trees[name]
        tree.delete(*tree.get_children())
        self._rows[tree] = {}
        self._refs[tree] = {}
        self._lazy[tree] = {}
        self._notes[tree] = {}
        sort_col, reverse = self._sort.get(name, (None, False))
        rows = sorted(self._build_rows(name), key=self._make_key(name, sort_col), reverse=reverse)  # the only sort
        for i, c in enumerate(tree["columns"]):  # arrow on the sorted column
            tree.heading(c, text=c + ((" \u25bc" if reverse else " \u25b2") if i == sort_col else ""))
        for row in rows:
            if name == "Matched":
                host, loop, dtype, model, serial, hits, path = row
                tag, why = self._row_flag(path)
                if len(hits) == 1:
                    n, line = hits[0]
                    self._insert(tree, "", (host, loop, dtype, model, serial, f"line {n}: {line}"), (path, n), tag, why)
                else:  # one entry per device; its lines are drawn when you click the arrow
                    parent = self._insert(tree, "", (host, loop, dtype, model, serial,
                                                     f"{len(hits)} lines matched  (click arrow to expand)"),
                                          (path, None), tag, why)
                    tree.insert(parent, "end", values=("", "", "", "", "", "..."))  # placeholder so the arrow shows
                    self._lazy[tree][parent] = [path, hits, 0]
            elif name in ("Devices", "Missing"):
                *vals, path = row
                tag, why = self._row_flag(path)
                self._insert(tree, "", tuple(vals), (path, None), tag, why)
            elif name == "Empty":
                self._insert(tree, "", row, None, *(("bad", "The config file is empty.") if self.color_var.get() else (None, "")))
            else:                                     # Skipped / Errors
                if not self.color_var.get():
                    self._insert(tree, "", row)
                elif str(row[1]).startswith("ERROR:"):
                    self._insert(tree, "", row, None, "bad", "This file could not be read.")
                else:
                    self._insert(tree, "", row, None, "dim", "Skipped: not treated as a device config.")
        self._show_detail(tree)

    # ---------- Export ----------
    def export(self):
        if self.busy:
            self.status_var.set("Busy - wait for the current run to finish")
            return
        if not self.result:
            messagebox.showinfo("Nothing to export", "Run an audit first.")
            return
        group = self.group_var.get()
        filt = self.filter_var.get().strip()
        note = f"{settings.BRANCH}@{self.result_commit} | group: {group}" + (f" | filter: {filt}" if filt else "")
        view = self._view()  # exactly what's on screen
        self._set_busy(True)
        self._start_polling()
        self.status_var.set("Exporting...")
        threading.Thread(target=workers.export_job, args=(self.q, view, self.pattern_used, note), daemon=True).start()


def main():
    _setup_logging()
    # One copy per app folder and per repo clone: two copies sharing them can collide on git locks and the caches.
    # The handles must stay referenced until the window closes.
    lock = instance_lock.acquire_all(settings.APP_DIR, [settings.APP_DIR, settings.LOCAL_REPO_DIR])
    if lock is None:
        log.warning("second copy refused: this folder or the repo clone is already in use")
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("Netops Device and Config Pool",
                            "Another copy of this tool is already running with the same folder or repo clone.\n\n"
                            "Use the open window (check the taskbar). If you really need a second one, extract the "
                            "tool to another folder and set a different repo_dir in its config.json.")
        return
    AuditApp().mainloop()
    del lock


if __name__ == "__main__":
    multiprocessing.freeze_support()  # needed for the audit's child process on Windows
    main()
