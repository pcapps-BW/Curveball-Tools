"""Read-only config window: line numbers, audit matches highlighted, Find box that steps through them.
Many files hold the config twice - bracketed Juniper style, then 'display set' lines. The window shows the Juniper
half by default and a tick box switches to the display-set half; line numbers are always the real file line numbers,
so they agree with the audit and with what an editor shows."""
from __future__ import annotations

import bisect
import re
import tkinter as tk
from tkinter import ttk

import settings
import theme
from parse import build_matcher, find_display_set_start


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
        self._cur_i = None  # index of the match on screen (None = none yet), so Previous knows where it is
        self._show_set = False   # False: the bracketed Juniper half; True: the display-set half

        bar = ttk.Frame(self, padding=6)
        bar.pack(fill="x")
        ttk.Label(bar, text="Find:").pack(side="left")
        self.find_var = tk.StringVar(value=pattern)  # pre-filled with the line you audited
        ent = ttk.Entry(bar, textvariable=self.find_var, width=30)
        ent.pack(side="left", padx=6)
        ent.bind("<Return>", lambda e: self.find_next())
        self.find_entry = ent
        ttk.Button(bar, text="Previous", command=self.find_prev).pack(side="left")
        ttk.Button(bar, text="Next", command=self.find_next).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="Copy all", command=lambda: app.to_clipboard("\n".join(self._lines))).pack(side="left", padx=6)
        self.style_var = tk.BooleanVar(value=False)
        self.style_cb = ttk.Checkbutton(bar, text="Show display-set style", variable=self.style_var,
                                        command=self._toggle_style)
        self.style_cb.pack(side="left", padx=6)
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
        self._bind_keys(ent)
        self._load(text, hit_lines)
        self.apply_theme(theme.current())
        if line:
            self.goto(line)
        ent.focus_set()

    # Down / Right = next match, Up / Left = previous. In the Find box Left / Right keep moving the cursor in the text
    # you are typing; Up / Down work there too. In the text panes the arrows are taken over (use the wheel / PgUp / PgDn
    # to scroll).
    def _bind_keys(self, entry):
        for widget in (self.text, self.gutter):
            for key in ("<Down>", "<Right>", "<Up>", "<Left>"):
                widget.bind(key, self._on_key)       # bound on the widget so Tk's own arrow-key scrolling is skipped
        for key in ("<Down>", "<Right>", "<Up>", "<Left>"):
            self.bind(key, self._on_key)             # anywhere else in the window (buttons, the Find box)

    def _on_key(self, event):
        keysym = event.keysym
        if event.widget is getattr(self, "find_entry", None) and keysym in ("Left", "Right"):
            return None                              # let the cursor move inside the Find box
        if keysym in ("Down", "Right"):
            self.find_next()
        else:
            self.find_prev()
        return "break"

    def apply_theme(self, p: dict) -> None:
        """Colors for the current light/dark theme (also called when you flip the Dark mode box with this open)."""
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
        self._all = text.splitlines()  # same splitting the audit uses, so line numbers agree
        self._hits = list(hit_lines)   # real file line numbers, whichever half is showing
        self._boundary = find_display_set_start(self._all, settings.DISPLAY_SET_MARKER)
        if self._boundary is None:
            self._show_set = False
        self._render()

    def _render(self):
        """Draw the half that is selected (or the whole file when it is not in two halves)."""
        b = self._boundary
        if b is None:
            self._lines, self._offset = self._all, 0
        elif self._show_set:
            self._lines, self._offset = self._all[b:], b
        else:
            self._lines, self._offset = self._all[:b], 0
        self.style_var.set(self._show_set)
        self.style_cb.state(["!disabled"] if b is not None else ["disabled"])
        self._nlines = len(self._lines)
        self._line_start = [0]  # character offset where each line starts
        for ln in self._lines:
            self._line_start.append(self._line_start[-1] + len(ln) + 1)
        self._q_key, self._spans, self._starts, self._pos, self._cur_i = None, [], [], 0, None
        for w in (self.gutter, self.text):
            w.configure(state="normal")
            w.delete("1.0", "end")
        off = self._offset
        self.gutter.insert("1.0", "\n".join(str(off + i) for i in range(1, self._nlines + 1)), "num")
        self.text.insert("1.0", "\n".join(self._lines))
        self._tag_hits()
        self.gutter.configure(state="disabled")
        self.text.configure(state="disabled")  # read-only (selecting and copying still work)
        self._set_hit_info()

    def _visible(self, n):
        """File line number -> line in the window, or None when that line is in the half that is not showing."""
        r = n - self._offset
        return r if 1 <= r <= self._nlines else None

    def _tag_hits(self):
        for n in self._hits:
            r = self._visible(n)
            if r:
                self.text.tag_add("hit", f"{r}.0", f"{r}.end+1c")

    def _toggle_style(self):
        self._show_set = bool(self.style_var.get())
        self._render()
        self.text.yview_moveto(0)
        self.gutter.yview_moveto(0)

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

    def _set_hit_info(self):
        shown = [n for n in self._hits if self._visible(n)]
        hidden = len(self._hits) - len(shown)
        parts = []
        if shown:
            parts.append(f"{len(shown)} matching line(s) highlighted - press Next to step through")
        if hidden:
            other = "Juniper" if self._show_set else "display-set"
            parts.append(f"{hidden} more in the {other} style (use the tick box)")
        if self._boundary is not None and not parts:
            parts.append("Showing display-set style" if self._show_set else "Showing Juniper style - tick the box for display-set")
        self.info_var.set("   |   ".join(parts))

    def update_audit(self, hit_lines, pattern, use_regex):
        """Viewer already open and a new audit was run: refresh highlights and the Find box."""
        self.text.tag_remove("hit", "1.0", "end")
        self._hits = list(hit_lines)
        self._tag_hits()
        self._audit_pattern, self._audit_regex = pattern, use_regex
        self.find_var.set(pattern)
        self._q_key, self._cur_i = None, None
        self._set_hit_info()

    def goto(self, line):
        """Jump to a file line number. If it is in the half that is not showing, switch to that half first."""
        b = self._boundary
        if b is not None and (line - 1 >= b) != self._show_set:
            self._show_set = line - 1 >= b
            self._render()
        r = self._visible(line)
        if r is None:
            return
        self.text.tag_remove("cur", "1.0", "end")
        self.text.tag_add("cur", f"{r}.0", f"{r}.end+1c")
        self.text.see(f"{r}.0")
        self.text.yview_moveto(max(0.0, (r - 5) / max(1, self._nlines)))
        self._pos = self._line_start[min(r, self._nlines)]  # Next continues after this line
        self._cur_i = None

    def _ready(self) -> bool:
        """Build the list of matches for what is in the Find box (once per search text). False = nothing to step to."""
        q = self.find_var.get()
        if not q:
            return False
        # The audited text keeps its regex setting; anything you type yourself is a plain, case-insensitive search
        key = (q, self._audit_regex if q == self._audit_pattern else False)
        if key != self._q_key:
            try:
                matcher = build_matcher(q, key[1])
            except re.error as e:
                self.info_var.set(f"Invalid regex: {e}")
                return False
            # One match per line, searched line by line exactly like the audit (so ^ and $ mean the same thing
            # and nothing matches across a line break); "Match N of M" then agrees with the audit's line count.
            self._spans = []
            for i, ln in enumerate(self._lines):
                m = matcher.search(ln)  # same test as the audit, so '^', '$' and 'x*' agree with its counts
                if m:
                    base = self._line_start[i]
                    self._spans.append((base + m.start(), base + m.end()))
            self._starts = [s for s, _ in self._spans]
            self._q_key, self._cur_i = key, None
        self.text.tag_remove("find", "1.0", "end")
        if not self._spans:
            self.info_var.set("Not found")
            return False
        return True

    def _show_match(self, i):
        start, end = self._spans[i]
        line = bisect.bisect_right(self._line_start, start)  # 1-based line number
        col = start - self._line_start[line - 1]
        a, b = f"{line}.{col}", f"{line}.{col + (end - start)}"
        self.text.tag_add("find", a, b)
        self.text.see(a)
        self.gutter.yview_moveto(self.text.yview()[0])
        self._cur_i = i
        self._pos = max(end, start + 1)  # an empty match must still move Next forward
        self.info_var.set(f"Match {i + 1} of {len(self._spans)}  (line {line + self._offset})")

    def find_next(self):
        if not self._ready():
            return
        i = bisect.bisect_left(self._starts, self._pos)
        if i >= len(self._spans):  # past the last match: wrap to the first
            i = 0
        self._show_match(i)

    def find_prev(self):
        if not self._ready():
            return
        if self._cur_i is not None:
            i = self._cur_i - 1
        else:  # nothing shown yet (or you jumped somewhere): the match just before where you are
            i = bisect.bisect_left(self._starts, self._pos) - 1
        self._show_match(i % len(self._spans))  # before the first: wrap to the last
