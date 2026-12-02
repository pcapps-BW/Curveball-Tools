"""Read-only config window: line numbers, audit matches highlighted, Find box that steps through them."""
from __future__ import annotations

import bisect
import re
import tkinter as tk
from tkinter import ttk

import theme
from parse import build_matcher


class ConfigViewer(tk.Toplevel):
    """Read-only config window: line numbers, audit matches highlighted, find box."""

    def __init__(self, app, title, text, hit_lines, line=None, pattern="", use_regex=False):
        super().__init__(app)
        self.title(title)
        self.geometry("950x680")
        # Find state: matches use the same matcher as the audit, line by line, so Next lands on the audited lines
        self._audit_pattern, self._audit_regex = pattern, use_regex
        self._q_key, self._spans, self._starts = None, [], []
        self._pos = 0  # character offset the next search starts from

        bar = ttk.Frame(self, padding=6)
        bar.pack(fill="x")
        ttk.Label(bar, text="Find:").pack(side="left")
        self.find_var = tk.StringVar(value=pattern)  # pre-filled with the line you audited
        ent = ttk.Entry(bar, textvariable=self.find_var, width=30)
        ent.pack(side="left", padx=6)
        ent.bind("<Return>", lambda e: self.find_next())
        ttk.Button(bar, text="Next", command=self.find_next).pack(side="left")
        ttk.Button(bar, text="Copy all", command=lambda: app.to_clipboard(self._text)).pack(side="left", padx=6)
        self.info_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.info_var).pack(side="left", padx=8)

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        font = ("Consolas", 10)
        self.gutter = tk.Text(body, width=6, font=font, bg="#f0f0f0", fg="#777777", relief="flat",
                              takefocus=0, wrap="none", cursor="arrow")
        self.text = tk.Text(body, font=font, wrap="none", undo=False)
        vsb = ttk.Scrollbar(body, orient="vertical", command=self._yview)
        hsb = ttk.Scrollbar(self, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=self._on_scroll, xscrollcommand=hsb.set)
        vsb.pack(side="right", fill="y")
        self._vsb = vsb
        self.gutter.pack(side="left", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        hsb.pack(fill="x")

        self.gutter.tag_configure("num", justify="right")
        self.gutter.bind("<MouseWheel>", lambda e: (self.text.yview_scroll(int(-e.delta / 120), "units"), "break")[1])
        self.text.tag_configure("hit", background="#fff3b0")
        self.text.tag_configure("cur", background="#ffc078")
        self.text.tag_configure("find", background="#a5d8ff")
        self.text.bind("<1>", lambda e: self.text.focus_set())
        self._load(text, hit_lines)
        self.apply_theme(theme.current())
        if line:
            self.goto(line)
        ent.focus_set()

    def apply_theme(self, p: dict) -> None:
        """Colours for the current light/dark theme (also called when you flip the Dark mode box with this open)."""
        theme.style_window(self)
        self.gutter.configure(bg=p["gutter_bg"], fg=p["gutter_fg"], selectbackground=p["gutter_bg"],
                              selectforeground=p["gutter_fg"])
        self.text.configure(bg=p["text_bg"], fg=p["text_fg"], insertbackground=p["text_fg"],
                            selectbackground=p["select_bg"], selectforeground=p["select_fg"])
        for tag in ("hit", "cur", "find"):
            self.text.tag_configure(tag, background=p[tag])

    def _load(self, text, hit_lines):
        """(Re)fill the window with a config. Also used when the file changes under an already-open window."""
        self._text = text
        self._lines = text.splitlines()  # same splitting the audit uses, so line numbers agree
        self._nlines = len(self._lines)
        self._line_start = [0]  # character offset where each line starts
        for ln in self._lines:
            self._line_start.append(self._line_start[-1] + len(ln) + 1)
        self._q_key, self._spans, self._starts, self._pos = None, [], [], 0
        for w in (self.gutter, self.text):
            w.configure(state="normal")
            w.delete("1.0", "end")
        self.gutter.insert("1.0", "\n".join(str(i) for i in range(1, self._nlines + 1)), "num")
        self.text.insert("1.0", "\n".join(self._lines))
        for n in hit_lines:
            self.text.tag_add("hit", f"{n}.0", f"{n}.end+1c")
        self.gutter.configure(state="disabled")
        self.text.configure(state="disabled")  # read-only (selecting and copying still work)
        self._set_hit_info(hit_lines)

    def reload(self, title, text, hit_lines, pattern, use_regex):
        self.title(title)
        self._audit_pattern, self._audit_regex = pattern, use_regex
        self.find_var.set(pattern)
        self._load(text, hit_lines)

    def _yview(self, *args):
        self.text.yview(*args)
        self.gutter.yview(*args)

    def _on_scroll(self, first, last):
        self._vsb.set(first, last)
        self.gutter.yview_moveto(first)

    def _set_hit_info(self, hit_lines):
        if hit_lines:
            self.info_var.set(f"{len(hit_lines)} matching line(s) highlighted - press Next to step through")
        else:
            self.info_var.set("")

    def update_audit(self, hit_lines, pattern, use_regex):
        """Viewer already open and a new audit was run: refresh highlights and the Find box."""
        self.text.tag_remove("hit", "1.0", "end")
        for n in hit_lines:
            self.text.tag_add("hit", f"{n}.0", f"{n}.end+1c")
        self._audit_pattern, self._audit_regex = pattern, use_regex
        self.find_var.set(pattern)
        self._q_key = None
        self._set_hit_info(hit_lines)

    def goto(self, line):
        self.text.tag_remove("cur", "1.0", "end")
        self.text.tag_add("cur", f"{line}.0", f"{line}.end+1c")
        self.text.see(f"{line}.0")
        self.text.yview_moveto(max(0.0, (line - 5) / max(1, self._nlines)))
        self._pos = self._line_start[min(line, self._nlines)]  # Next continues after this line

    def find_next(self):
        q = self.find_var.get()
        if not q:
            return
        # The audited text keeps its regex setting; anything you type yourself is a plain, case-insensitive search
        key = (q, self._audit_regex if q == self._audit_pattern else False)
        if key != self._q_key:
            try:
                matcher = build_matcher(q, key[1])
            except re.error as e:
                self.info_var.set(f"Invalid regex: {e}")
                return
            # One match per line, searched line by line exactly like the audit (so ^ and $ mean the same thing
            # and nothing matches across a line break); "Match N of M" then agrees with the audit's line count.
            self._spans = []
            for i, ln in enumerate(self._lines):
                m = matcher.search(ln)  # same test as the audit, so '^', '$' and 'x*' agree with its counts
                if m:
                    base = self._line_start[i]
                    self._spans.append((base + m.start(), base + m.end()))
            self._starts = [s for s, _ in self._spans]
            self._q_key = key
        self.text.tag_remove("find", "1.0", "end")
        if not self._spans:
            self.info_var.set("Not found")
            return
        i = bisect.bisect_left(self._starts, self._pos)
        if i >= len(self._spans):  # past the last match: wrap to the first
            i = 0
        start, end = self._spans[i]
        line = bisect.bisect_right(self._line_start, start)  # 1-based line number
        col = start - self._line_start[line - 1]
        a, b = f"{line}.{col}", f"{line}.{col + (end - start)}"
        self.text.tag_add("find", a, b)
        self.text.see(a)
        self.gutter.yview_moveto(self.text.yview()[0])
        self._pos = max(end, start + 1)  # an empty match must still move Next forward
        self.info_var.set(f"Match {i + 1} of {len(self._spans)}  (line {line})")
