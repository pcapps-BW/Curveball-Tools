"""Netops Device and Config Pool - GUI. Keep this file in the same folder as the other .py files (audit_core.py, parse.py, ...)."""
from __future__ import annotations

import logging
import multiprocessing
import os
import queue
import re
import threading
import tkinter as tk
from datetime import datetime
from logging.handlers import RotatingFileHandler
from tkinter import ttk, messagebox

import audit_core
import instance_lock
import parse
import pinger
import settings
import theme
import workers
from config_viewer import ConfigViewer
from messages import (AuditDone, BACKGROUND_MESSAGES, Cancelled, ExportFailed, Exported, Failed, NbDone, NbFailed,
                      NbProgress, PingEnded, PingLine, Synced)
from netbox_login import NetboxLogin

# (description shown in dropdown, regex). Matching is always case-insensitive.
# Edit the patterns after picking one - e.g. swap the words for your own.
REGEX_EXAMPLES = [
    ("Line starts with...  (^set system)", r"^set system"),
    ("Line ends with...  (static$)", r"static$"),
    ("Text A then text B  (rib ... static)", r"set routing-options rib.*static"),
    ("Either word  (DFW or ATL)", r"(DFW|ATL)"),
    ("Any IPv4 address", r"\d{1,3}(\.\d{1,3}){3}"),
    ("Curveball loopback range", r"address 10\.111\.13[01]\."),
    ("Number after a word  (vlan-id 123)", r"vlan-id \d+"),
    ("Skip extra spaces  (set  system)", r"set\s+system"),
]

TS_FMT = "%Y-%m-%d %H:%M:%S"

# Errors go to a log file with the full traceback (the on-screen message stays short).
DEFAULT_GROUP = "Curveball"  # the Site group dropdown starts here (the all-sites counts are always shown)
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


class AuditApp(tk.Tk):
    EXAMPLE_PROMPT = "Regex examples..."

    def __init__(self):
        super().__init__()
        self.title("Netops Device and Config Pool")
        self.geometry("1120x720")
        self.result = None          # latest audit results
        self.result_commit = "?"    # commit the audit ran against
        self.pattern_used = ""
        self.regex_used = False     # whether that audit used regex
        self.inventory = None       # device scan (hostname/loopback for every file), available before any audit
        self.commit = "?"
        self.last_sync = None       # when we last successfully pulled from GitHub
        self.commit_time = None     # timestamp of the newest commit in the local clone
        self.sync_warning = ""      # set when the last pull failed and cached configs are in use
        self.pending_note = ""      # one-off message to show when the current run finishes
        self.busy = False
        self.q = queue.Queue()
        self._rows = {}             # tree -> {iid: original value tuple} (Treeview mangles values like '00123')
        self._ctx = (None, None, None)  # right-click context: (tree, iid, column index)
        self.nb_busy = False                          # NetBox sync running (separate from the audit lock)
        self.netbox = audit_core.load_netbox()  # from netbox_sync.py (None if never run)
        self.netbox_note = ""
        self._refs = {}             # tree -> {iid: (config path, line number or None)} for 'view config'
        self._viewers = {}          # config path -> open ConfigViewer window
        self._cancel = threading.Event()  # set by the Cancel button; checked by the audit worker
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._handlers = {          # queue message type -> method that applies it
            Synced: self._on_synced, AuditDone: self._on_audit_done, Cancelled: self._on_cancelled,
            Failed: self._on_failed, Exported: self._on_exported, ExportFailed: self._on_export_failed,
            NbProgress: self._on_nb_progress, NbDone: self._on_nb_done, NbFailed: self._on_nb_failed,
            PingLine: self._on_ping_line, PingEnded: self._on_ping_ended,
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

        self._build_ui()
        self._apply_theme()
        self.refresh(sync=True)  # pull + scan on launch

    # ---------- UI ----------
    def _build_ui(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")

        ttk.Label(top, text="Line to audit:").grid(row=0, column=0, sticky="w")
        self.pattern_var = tk.StringVar(value=settings.SEARCH_PATTERN)
        entry = ttk.Entry(top, textvariable=self.pattern_var, width=60)
        entry.grid(row=0, column=1, padx=6, sticky="we")
        entry.bind("<Return>", lambda e: self.refresh(sync=False))

        self.regex_var = tk.BooleanVar(value=settings.USE_REGEX)
        ttk.Checkbutton(top, text="Regex", variable=self.regex_var).grid(row=0, column=2, padx=4)

        # Dropdown of working regex examples: picking one fills the search box and ticks Regex.
        self.example_var = tk.StringVar(value=self.EXAMPLE_PROMPT)
        examples = ttk.Combobox(top, textvariable=self.example_var, values=[d for d, _ in REGEX_EXAMPLES],
                                state="readonly", width=38)
        examples.grid(row=0, column=3, padx=4)
        examples.bind("<<ComboboxSelected>>", self._pick_example)

        self.dark_var = tk.BooleanVar(value=theme.load_name() == "dark")
        ttk.Checkbutton(top, text="Dark mode", variable=self.dark_var, command=self._toggle_theme).grid(
            row=1, column=3, sticky="e", pady=(8, 0))

        btns = ttk.Frame(top)
        btns.grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.run_btn = ttk.Button(btns, text="Run Audit", command=lambda: self.refresh(sync=False))
        self.run_btn.pack(side="left")
        self.sync_btn = ttk.Button(btns, text="Refresh Now (pull latest)", command=lambda: self.refresh(sync=True))
        self.sync_btn.pack(side="left", padx=6)
        self.export_btn = ttk.Button(btns, text="Export to Excel", command=self.export)
        self.export_btn.pack(side="left")
        self.nb_btn = ttk.Button(btns, text="Sync device info from NetBox", command=self.sync_netbox)
        self.nb_btn.pack(side="left", padx=6)
        self.cancel_btn = ttk.Button(btns, text="Cancel audit", command=self.cancel_audit, state="disabled")
        self.cancel_btn.pack(side="left")
        self.ping_btn = ttk.Button(btns, text="Ping selected", command=self.ping_selected)
        self.ping_btn.pack(side="left", padx=(12, 0))
        self.stop_ping_btn = ttk.Button(btns, text="Stop ping", command=self.stop_ping, state="disabled")
        self.stop_ping_btn.pack(side="left", padx=6)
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
        self.hint_label = ttk.Label(filt, text="Double-click a device to view its config")
        self.hint_label.pack(side="right")

        # One shared right-click menu (re-used, so nothing leaks)
        self._menu = tk.Menu(self, tearoff=0)
        self._menu.add_command(label="View config", command=self._view_config_ctx)
        self._menu.add_command(label="Ping device", command=lambda: self.ping_selected(self._ctx[0]))
        self._menu.add_separator()
        self._menu.add_command(label="Copy cell", command=self._copy_cell)
        self._menu.add_command(label="Copy selected row(s)", command=lambda: self.copy_rows(self._ctx[0]))
        self._menu.add_command(label="Copy all rows (with headers)",
                               command=lambda: self.copy_rows(self._ctx[0], all_rows=True, headers=True))

        # Bottom panel: tab 1 shows the full text of the selected row (long lines are truncated in the tables),
        # tab 2 is the live ping log. Clicking rows rewrites tab 1 only, so a running ping log is never wiped.
        self.bottom = ttk.Notebook(self)
        self.bottom.pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        details = ttk.Frame(self.bottom)
        self.bottom.add(details, text="Details")
        self.detail = tk.Text(details, height=4, wrap="word", relief="groove", bg="#fafafa",
                              font=("Segoe UI", 9), state="disabled")
        self.detail._theme_role = "detail"
        self.detail.bind("<1>", lambda e: self.detail.focus_set())   # read-only boxes only take Ctrl+C if focused
        self.detail.pack(fill="both", expand=True)
        self.ping_frame = ttk.Frame(self.bottom)
        self.bottom.add(self.ping_frame, text="Ping log")
        bar = ttk.Frame(self.ping_frame)
        bar.pack(fill="x", pady=(2, 2))
        ttk.Button(bar, text="Start ping on highlighted device", command=self.ping_selected).pack(side="left")
        self.log_stop_btn = ttk.Button(bar, text="Stop ping", command=self.stop_ping, state="disabled")
        self.log_stop_btn.pack(side="left", padx=6)
        ttk.Button(bar, text="Clear", command=self.clear_ping_log).pack(side="right")
        ttk.Button(bar, text="Copy", command=self.copy_ping_log).pack(side="right", padx=4)
        self.ping_status_var = tk.StringVar(value=self.PING_IDLE_TEXT)
        ttk.Label(bar, textvariable=self.ping_status_var).pack(side="left", padx=8)
        log_body = ttk.Frame(self.ping_frame)
        log_body.pack(fill="both", expand=True)
        self.ping_text = tk.Text(log_body, height=8, wrap="none", relief="groove", font=("Consolas", 9),
                                 state="disabled")
        ping_scroll = ttk.Scrollbar(log_body, orient="vertical", command=self.ping_text.yview)
        self.ping_text.configure(yscrollcommand=ping_scroll.set)
        self.ping_text.bind("<1>", lambda e: self.ping_text.focus_set())
        ping_scroll.pack(side="right", fill="y")
        self.ping_text.pack(side="left", fill="both", expand=True)

        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=8, pady=8)
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: self._render_visible())
        self.trees = {}
        specs = {
            "Devices": [("Hostname", 260), ("Loopback IP", 160), ("Model", 140), ("Group", 120)],
            "Matched": [("Hostname", 200), ("Loopback IP", 150), ("Model", 120), ("Line", 1400)],
            "Missing": [("Hostname", 300), ("Loopback IP", 200), ("Model", 400)],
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
            self._rows[tree] = {}
            self._refs[tree] = {}
            self._lazy[tree] = {}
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
        theme.save_name(name)

    def _apply_theme(self, name=None):
        p = theme.apply(self, name or ("dark" if self.dark_var.get() else "light"))
        self.hint_label.configure(foreground=p["muted"])
        self.ping_text.tag_configure("fail", foreground=p["warn"])
        self._update_sync_label()  # its blue/red are theme colours too

    def _pick_example(self, event=None):
        desc = self.example_var.get()
        for d, pattern in REGEX_EXAMPLES:
            if d == desc:
                self.pattern_var.set(pattern)
                self.regex_var.set(True)
                break
        self.after_idle(lambda: self.example_var.set(self.EXAMPLE_PROMPT))

    def _start_polling(self):
        if not self._polling:
            self._polling = True
            self.after(100, self._poll_queue)

    def _set_busy(self, busy):
        self.busy = busy
        for b in (self.run_btn, self.sync_btn, self.export_btn):
            b.state(["disabled"] if busy else ["!disabled"])
        if not busy:
            self.cancel_btn.state(["disabled"])

    def _on_close(self):
        """Closing mid-run stops the pull/audit first (kills git and the audit child) instead of leaving them behind."""
        if self.busy:
            if not messagebox.askyesno("Run in progress", "A pull/audit is still running. Stop it and close?"):
                return                    # you changed your mind: nothing is stopped
            if self._ping is not None:
                self._ping.stop()
            self._cancel.set()
            self.withdraw()               # disappear now; give the worker a moment to kill git / the audit process
            self.after(500, self.destroy)
            return
        if self._ping is not None:
            self._ping.stop()             # never leave a ping.exe running after the window is gone
        self.destroy()

    def cancel_audit(self):
        self._cancel.set()
        self.status_var.set("Cancelling...")

    # ---------- Table helpers ----------
    def _show_detail(self, tree):
        """Show the full, untruncated text of the single selected row below the tables."""
        sel = tree.selection()
        text = ""
        if len(sel) == 1:
            vals = self._row_values(tree, sel[0])
            text = "\n".join(f"{c}: {v}" for c, v in zip(tree["columns"], vals) if str(v))
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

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
        if name == "Matched" and idx == 3:  # 'Line' column: order by the first matched line
            def col(row):
                hits = row[3]
                return hits[0][1].lower() if hits else ""
        else:
            is_ip = self.trees[name]["columns"][idx] == "Loopback IP"  # one Tk call per sort, not one per row

            def col(row):
                v = row[idx] if idx < len(row) else ""
                return self._ip_key(v) if is_ip else str(v or "").lower()
        return lambda row: (col(row), _sortkey(row))

    LAZY_CAP = 200  # matched lines drawn under a device when it is expanded; the rest are summarised in one row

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
            self._insert(tree, parent, ("", "", "", f"line {n}: {line}"), (path, n))
        if want < len(hits):
            self._insert(tree, parent, ("", "", "", f"... {len(hits) - want} more matched lines - double-click to open "
                                                    f"the config (Copy includes all of them)"), (path, None))
        info[2] = want

    def _insert(self, tree, parent, values, ref=None):
        """Insert a row and remember its original (unmangled) values and, optionally, its config (path, line)."""
        iid = tree.insert(parent, "end", values=values)
        self._rows[tree][iid] = tuple(values)
        if ref:
            self._refs[tree][iid] = ref
        return iid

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
                     self.pattern_used if self.result else "", self.regex_used)

    def open_config(self, path, line=None):
        hits = [n for n, _ in self._hits.get(path, [])]
        pattern = self.pattern_used if self.result else ""
        v = self._viewers.get(path)
        if v is not None and v.winfo_exists():  # already open: bring it forward, synced to the latest audit
            v.update_audit(hits, pattern, self.regex_used)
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
        self._viewers[path] = ConfigViewer(self, title, text, hits, line, pattern, self.regex_used)

    def _row_values(self, tree, iid):
        """Original values for a row; nested matched lines inherit hostname/loopback from their device row."""
        rows = self._rows[tree]
        vals = list(rows[iid]) if iid in rows else list(tree.item(iid, "values"))
        parent = tree.parent(iid)
        if parent and parent in rows:
            pv = rows[parent]
            vals[:3] = pv[:3]  # hostname, loopback, model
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
        use_regex = self.regex_var.get()
        self.pending_note = ""
        if pattern and use_regex:
            try:
                parse.build_matcher(pattern, True)
            except re.error as e:
                if not sync:
                    messagebox.showerror("Bad regex", str(e))
                    return
                # Refresh Now must still work: pull + list devices, skip the audit
                self.pending_note = f"Regex is invalid ({e}) - pulled configs but skipped the audit"
                pattern = ""
        if not pattern and not sync:
            messagebox.showwarning("Missing input", "Enter a line to audit.")
            return
        self._set_busy(True)
        self._cancel.clear()
        self.cancel_btn.state(["!disabled"])
        self._start_polling()
        self.status_var.set("Pulling latest from GitHub..." if sync else "Running audit...")
        threading.Thread(target=workers.pull_and_audit, args=(self.q, self._cancel, sync, pattern, use_regex),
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
            if self.busy or self.nb_busy or self._ping is not None or not self.q.empty():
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
        self.pattern_used, self.regex_used = "", False
        status = f"Repo {m.sync_info['status']} | commit {self.commit}" if m.sync_info else f"commit {self.commit}"
        note = self.pending_note or "Enter a line to audit and press Run Audit"
        self.status_var.set(f"{status} | {note}")
        self._show_new_data()

    def _on_audit_done(self, m: AuditDone):
        self._apply_sync(m.sync_info)
        if m.commit != "?":
            self.commit = m.commit
        self.result, self.pattern_used, self.result_commit = m.result, m.pattern, m.commit
        self.regex_used = m.use_regex
        extra = f" | repo {m.sync_info['status']}" if m.sync_info else ""
        warn = " | WARNING: using cached configs" if self.sync_warning else ""
        self.status_var.set(f"Last run: {datetime.now().strftime(TS_FMT)} | commit {self.commit}"
                            f"{extra}{warn} | {settings.LOCAL_REPO_DIR}")
        self._show_new_data()

    def _on_cancelled(self, m: Cancelled):
        self._apply_sync(m.sync_info)
        if m.sync_info and m.sync_info["commit"] != self.result_commit:
            # the pull changed the configs, so the old audit no longer describes them
            self.result, self.pattern_used, self.regex_used = None, "", False
            if m.inventory is not None:
                self.inventory = m.inventory
            self._show_new_data()
            self.status_var.set("Audit cancelled - configs were updated, so the old results were cleared")
        else:
            self.status_var.set("Audit cancelled - the tables still show the previous results")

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
        box = self.ping_text
        at_bottom = box.yview()[1] >= 0.99      # only follow the newest line if you are already looking at it
        box.configure(state="normal")
        box.insert("end", text + "\n", ("fail",) if fail else ())
        lines = int(box.index("end-1c").split(".")[0])
        if lines > self.PING_LOG_MAX_LINES:
            box.delete("1.0", f"{lines - self.PING_LOG_MAX_LINES + 200}.0")
        box.configure(state="disabled")
        if at_bottom:
            box.see("end")

    def clear_ping_log(self):
        """Empties the log. If no ping is running, the leftover 'Ping stopped: ...' status goes too; a running
        ping keeps its live status line."""
        self.ping_text.configure(state="normal")
        self.ping_text.delete("1.0", "end")
        self.ping_text.configure(state="disabled")
        if self._ping is None:
            self.ping_status_var.set(self.PING_IDLE_TEXT)

    def copy_ping_log(self):
        self.to_clipboard(self.ping_text.get("1.0", "end-1c"))

    # ---------- NetBox sync ----------
    def sync_netbox(self):
        if self.nb_busy:
            return
        if not messagebox.askokcancel(
                "Sync device info from NetBox",
                "This pulls device info (device type and primary IPv4) from NetBox for the BWUS/BWI devices in the repo "
                "(everything in NetBox if the repo has not been scanned yet). It can take a minute or two.\n\n"
                "The window stays usable while it runs. Continue?"):
            return
        # URL comes pre-filled from the last sync (it's not secret); the API token is asked for every time
        url = (self.netbox or {}).get("_meta", {}).get("url", "") or settings.NETBOX_URL
        dlg = NetboxLogin(self, url)
        self.wait_window(dlg)
        if not dlg.result:
            return
        url, token = dlg.result
        self.nb_busy = True
        self.nb_btn.state(["disabled"])
        self.status_var.set("NetBox sync started - this takes a few minutes...")
        self._start_polling()
        source = self.result or self.inventory       # the repo's devices, before any NetBox values were applied
        names = audit_core.netbox_device_names(source) if source is not None else None   # None: not scanned yet -> pull all
        threading.Thread(target=workers.netbox_sync_job, args=(self.q, url, token, names), daemon=True).start()

    def _on_nb_progress(self, m: NbProgress):
        self.status_var.set(f"NetBox sync running... fetched {m.fetched} of {m.total} devices")

    def _nb_finished(self):
        self.nb_busy = False
        self.nb_btn.state(["!disabled"])

    def _on_nb_done(self, m: NbDone):
        self._nb_finished()
        self.netbox = audit_core.load_netbox()
        self._set_source()  # re-apply NetBox device type / primary IPv4 to the data on screen
        self._fill_tables()
        how = f"asked about {m.info['asked']} repo device names" if m.info.get("asked") is not None else m.info["mode"]
        extra = "" if m.info["mode"] in ("repo devices only", "all devices") else f" - {m.info['mode']}"
        self.status_var.set(f"NetBox sync done: {m.info['count']} devices found ({m.info['with_ip']} with a primary IPv4); "
                            f"{how}{extra}")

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
            self.netbox_note = f"NetBox: {n} devices updated (pulled {(self.netbox.get('_meta') or {}).get('fetched_at', 'unknown')})"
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
                return f in host.lower() or f in loop or f in src.model_for(p).lower()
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
            return [(*self._info(p), self._model(p), self._group(p), p) for p in r.devices]
        if name == "Matched":
            return [(*self._info(p), self._model(p), hits, p) for p, hits in r.matched] if audited else []
        if name == "Missing":
            return [(*self._info(p), self._model(p), p) for p in r.missing] if audited else []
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
        sort_col, reverse = self._sort.get(name, (None, False))
        rows = sorted(self._build_rows(name), key=self._make_key(name, sort_col), reverse=reverse)  # the only sort
        for i, c in enumerate(tree["columns"]):  # arrow on the sorted column
            tree.heading(c, text=c + ((" \u25bc" if reverse else " \u25b2") if i == sort_col else ""))
        for row in rows:
            if name == "Matched":
                host, loop, model, hits, path = row
                if len(hits) == 1:
                    n, line = hits[0]
                    self._insert(tree, "", (host, loop, model, f"line {n}: {line}"), (path, n))
                else:  # one entry per device; its lines are drawn when you click the arrow
                    parent = self._insert(tree, "", (host, loop, model,
                                                     f"{len(hits)} lines matched  (click arrow to expand)"),
                                          (path, None))
                    tree.insert(parent, "end", values=("", "", "", "..."))  # placeholder so the arrow shows
                    self._lazy[tree][parent] = [path, hits, 0]
            elif name in ("Devices", "Missing"):
                *vals, path = row
                self._insert(tree, "", tuple(vals), (path, None))
            else:
                self._insert(tree, "", row)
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
