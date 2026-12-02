"""Plain-English regex help: the example list for the drop-down, a cheat sheet, and a small tester window.
The data (EXAMPLES, CHEATSHEET, RULES) has no Tk in it so it can be tested; every example is checked against its
own sample lines by the tests."""
from __future__ import annotations

import re
import tkinter as tk
from tkinter import ttk

import theme
from parse import build_matcher

# Every search ignores upper/lower case, looks at one line at a time, and matches anywhere in the line.
RULES = [
    "Searches ignore upper/lower case (DFW finds dfw).",
    "Each config line is checked on its own. The pattern can match anywhere in the line unless you pin it with ^ or $.",
    "If you just want to find some exact text, leave Regex unticked - nothing special to learn.",
    "These characters have a special meaning: . ^ $ * + ? ( ) [ ] { } | \\   To search for one literally, put a "
    "backslash in front, e.g. \\. for a real dot.",
]

# (label in the drop-down, pattern, one-line summary, [(piece, what it means)], lines it finds, lines it skips)
EXAMPLES = [
    ("Lines that START with some text",
     r"^set system",
     "Finds lines that begin with 'set system'.",
     [("^", "the start of the line"), ("set system", "this exact text")],
     ["set system host-name mgmtr01.atl3"], ["# set system host-name x"]),
    ("Lines that END with some text",
     r"disable$",
     "Finds lines whose last word is 'disable'.",
     [("disable", "this exact text"), ("$", "the end of the line")],
     ["set interfaces ge-0/0/1 disable"], ["set interfaces ge-0/0/1 disable-this"]),
    ("One word, then another word later on the line",
     r"routing-options.*static",
     "Finds lines with 'routing-options' and, somewhere after it, 'static'.",
     [("routing-options", "the first word"), (".*", "anything at all (or nothing) in between"),
      ("static", "the second word, which must come after the first")],
     ["set routing-options static route 0.0.0.0/0 next-hop 10.1.1.1"], ["set static routing-options"]),
    ("Either of several words (DFW or ATL)",
     r"(DFW|ATL)",
     "Finds lines containing DFW or ATL. Add more with another | (e.g. DFW|ATL|JFK).",
     [("( )", "groups the choices"), ("DFW", "the first choice"), ("|", "means OR"), ("ATL", "the second choice")],
     ["set system host-name mgmtr01.dfw3"], ["set system host-name mgmtr01.jfk1"]),
    ("Any IP address",
     r"\d+\.\d+\.\d+\.\d+",
     "Finds lines with something shaped like an IPv4 address.",
     [("\\d+", "one or more digits"), ("\\.", "a real dot (a plain . would mean any character)"),
      ("\\d+\\.\\d+\\.\\d+\\.\\d+", "four numbers separated by dots")],
     ["set interfaces lo0 unit 0 family inet address 10.1.1.1/32"], ["set vlans v100 vlan-id 100"]),
    ("One exact IP address (not 10.1.1.10)",
     r"10\.1\.1\.1\b",
     "Finds 10.1.1.1 but not 10.1.1.10 or 10.1.1.123. Change the numbers to your IP and keep the \\. and \\b.",
     [("10\\.1\\.1\\.1", "the address, each dot written as \\."),
      ("\\b", "the end of the word - stops 10.1.1.1 matching inside 10.1.1.10")],
     ["address 10.1.1.1/32"], ["address 10.1.1.10/32"]),
    ("Any address in a range (10.111.130.x or 10.111.131.x)",
     r"10\.111\.13[01]\.",
     "Finds the Curveball loopback ranges. Change the numbers for a different range.",
     [("10\\.111\\.13", "the start of the address, dots written as \\."),
      ("[01]", "ONE character from the list: a 0 or a 1"), ("\\.", "the dot after the third number")],
     ["address 10.111.131.5/32", "address 10.111.130.9/32"], ["address 10.111.132.5/32"]),
    ("A word followed by a number",
     r"vlan-id \d+",
     "Finds 'vlan-id' followed by any number.",
     [("vlan-id ", "this exact text, including the space"), ("\\d+", "one or more digits")],
     ["set vlans v100 vlan-id 123"], ["set vlans v100 vlan-id abc"]),
    ("Interface names (ge-0/0/0 up to ge-0/0/99)",
     r"ge-0/0/\d+",
     "Finds any ge-0/0/ interface with a number on the end.",
     [("ge-0/0/", "this exact text"), ("\\d+", "one or more digits")],
     ["set interfaces ge-0/0/12 description uplink"], ["set interfaces xe-0/0/1 description uplink"]),
    ("Two words, any amount of spacing between",
     r"set\s+system",
     "Finds 'set system' even if there are extra spaces or tabs between them.",
     [("set", "this exact text"), ("\\s+", "one or more spaces or tabs"), ("system", "this exact text")],
     ["set   system host-name x"], ["setsystem host-name x"]),
    ("A whole word only (not part of a longer word)",
     r"\bstatic\b",
     "Finds 'static' on its own but not 'statically' or 'nonstatic'.",
     [("\\b", "a word edge (start or end of a word)"), ("static", "this exact text")],
     ["set routing-options static route 0.0.0.0/0 discard"], ["this is statically routed"]),
]

# (symbol, what it means, example)
CHEATSHEET = [
    ("^", "start of the line", "^set  finds lines that start with set"),
    ("$", "end of the line", "disable$  finds lines that end with disable"),
    (".", "any single character", "r.1  finds r01, rx1, r-1"),
    (".*", "anything, or nothing, in between", "ge.*up  finds ge-0/0/1 is up"),
    ("\\.", "a real dot", "10\\.1  finds 10.1 but not 10x1"),
    ("\\d", "one digit (0-9)", "vlan \\d  finds vlan 7"),
    ("\\d+", "one or more digits", "vlan \\d+  finds vlan 7 and vlan 4094"),
    ("\\s+", "one or more spaces or tabs", "set\\s+system"),
    ("|", "OR", "DFW|ATL  finds either"),
    ("( )", "group things together", "(DFW|ATL)3  finds dfw3 and atl3"),
    ("[abc]", "one character from the list", "13[01]  finds 130 and 131"),
    ("[a-z]", "one character in a range", "[0-5]  finds a digit from 0 to 5"),
    ("\\b", "a word edge", "\\bstatic\\b  finds static but not statically"),
    ("x{3}", "exactly 3 of the thing before it", "\\d{3}  finds exactly three digits in a row"),
    ("?", "the thing before it is optional", "colou?r  finds color and color"),
]


def check_pattern(pattern: str, sample: str) -> tuple[str, str]:
    """For the tester: ('match' | 'nomatch' | 'error', message)."""
    try:
        m = build_matcher(pattern, True).search(sample)
    except re.error as e:
        return "error", f"This is not a valid pattern: {e}"
    if m is None:
        return "nomatch", "No match - this line would NOT be found."
    return "match", f"Match - this line would be found (matched text: {sample[m.start():m.end()]!r})."


def example_for(label: str):
    return next((e for e in EXAMPLES if e[0] == label), None)


class RegexHelp(tk.Toplevel):
    """Non-modal help window: Examples (click one, press Use this), Cheat sheet, Test a pattern."""

    def __init__(self, app, use_pattern):
        super().__init__(app)
        self.title("Regex help")
        self.geometry("820x520")
        self._use = use_pattern                       # callback(pattern, summary): put it in the main window's box
        theme.style_window(self)
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self._build_examples(nb)
        self._build_cheatsheet(nb)
        self._build_tester(nb, app.pattern_var.get())
        self.apply_theme(theme.current())

    def apply_theme(self, p: dict) -> None:
        theme.style_window(self)
        theme._walk(self, p)
        self.listbox.configure(bg=p["text_bg"], fg=p["text_fg"], selectbackground=p["select_bg"],
                               selectforeground=p["select_fg"], highlightbackground=p["border"])

    # ---- tab 1
    def _build_examples(self, nb):
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="Examples")
        ttk.Label(tab, text="Pick what you want to find. Press Use this to put the pattern in the Line to audit box."
                  ).pack(anchor="w", pady=(0, 6))
        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        self.listbox = tk.Listbox(body, exportselection=False, width=44, height=14)
        self.listbox.pack(side="left", fill="y")
        for e in EXAMPLES:
            self.listbox.insert("end", e[0])
        self.listbox.bind("<<ListboxSelect>>", lambda ev: self._show_example())
        self.listbox.bind("<Double-1>", lambda ev: self._use_selected())
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True, padx=(10, 0))
        self.detail = tk.Text(right, wrap="word", height=14, font=("Segoe UI", 10), state="disabled", relief="groove")
        self.detail.pack(fill="both", expand=True)
        self.detail.tag_configure("h", font=("Segoe UI", 10, "bold"))
        self.detail.tag_configure("code", font=("Consolas", 11))
        ttk.Button(right, text="Use this", command=self._use_selected).pack(anchor="e", pady=(6, 0))
        self.listbox.selection_set(0)
        self._show_example()

    def _selected(self):
        sel = self.listbox.curselection()
        return EXAMPLES[sel[0]] if sel else None

    def _show_example(self):
        e = self._selected()
        if not e:
            return
        _, pattern, summary, parts, yes, no = e
        t = self.detail
        t.configure(state="normal")
        t.delete("1.0", "end")
        t.insert("end", "Pattern\n", "h")
        t.insert("end", pattern + "\n\n", "code")
        t.insert("end", summary + "\n\n")
        t.insert("end", "Piece by piece\n", "h")
        for piece, meaning in parts:
            t.insert("end", "  " + piece, "code")
            t.insert("end", "   =  " + meaning + "\n")
        t.insert("end", "\nFinds lines like\n", "h")
        for s in yes:
            t.insert("end", "  " + s + "\n", "code")
        t.insert("end", "\nSkips lines like\n", "h")
        for s in no:
            t.insert("end", "  " + s + "\n", "code")
        t.configure(state="disabled")

    def _use_selected(self):
        e = self._selected()
        if e:
            self._use(e[1], e[2])

    # ---- tab 2
    def _build_cheatsheet(self, nb):
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="Cheat sheet")
        for r in RULES:
            ttk.Label(tab, text="- " + r, wraplength=760, justify="left").pack(anchor="w", pady=1)
        tree = ttk.Treeview(tab, columns=("sym", "means", "ex"), show="headings", height=14)
        for c, title, w in (("sym", "Type this", 90), ("means", "It means", 250), ("ex", "Example", 420)):
            tree.heading(c, text=title)
            tree.column(c, width=w, anchor="w")
        for row in CHEATSHEET:
            tree.insert("", "end", values=row)
        tree.pack(fill="both", expand=True, pady=(8, 0))

    # ---- tab 3
    def _build_tester(self, nb, pattern):
        tab = ttk.Frame(nb, padding=12)
        nb.add(tab, text="Test a pattern")
        ttk.Label(tab, text="Check a pattern against a line before you run the audit. Nothing is searched here."
                  ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Label(tab, text="Pattern:").grid(row=1, column=0, sticky="w")
        self.t_pat = tk.StringVar(value=pattern)
        ttk.Entry(tab, textvariable=self.t_pat, width=70).grid(row=1, column=1, sticky="we", pady=3)
        ttk.Label(tab, text="Sample line:").grid(row=2, column=0, sticky="w")
        self.t_line = tk.StringVar(value="set interfaces lo0 unit 0 family inet address 10.111.131.5/32")
        ttk.Entry(tab, textvariable=self.t_line, width=70).grid(row=2, column=1, sticky="we", pady=3)
        self.t_out = tk.StringVar()
        self.t_label = ttk.Label(tab, textvariable=self.t_out, wraplength=700, justify="left")
        self.t_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))
        tab.columnconfigure(1, weight=1)
        self.t_pat.trace_add("write", lambda *a: self._test())
        self.t_line.trace_add("write", lambda *a: self._test())
        self._test()

    def _test(self):
        if not self.t_pat.get():
            self.t_out.set("Type a pattern above.")
            return
        self.t_out.set(check_pattern(self.t_pat.get(), self.t_line.get())[1])
