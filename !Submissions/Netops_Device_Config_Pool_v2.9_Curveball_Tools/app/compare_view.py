"""Side-by-side config comparison window: aligned panes that scroll together, differences colored, Next / Previous
buttons (and F3 / Shift+F3), a clickable list of differences, and a strip beside the scrollbar showing where they are."""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import ttk

import compare_core as cc
import settings
import theme
from parse import find_display_set_start, pick_section

KIND_COLOR = {cc.DEL: "diff_del", cc.ADD: "diff_add"}


class CompareViewer(tk.Toplevel):
    """a, b = (title, text, host, loopback) for the left (A) and right (B) device."""

    def __init__(self, app, a, b, commit=""):
        super().__init__(app)
        self.title(f"Compare  -  {a[0]}  vs  {b[0]}" + (f"  (commit {commit})" if commit else ""))
        self.geometry(f"{min(1600, self.winfo_screenwidth() - 60)}x{min(800, self.winfo_screenheight() - 120)}+20+20")
        self._a, self._b = a, b
        self._diff = cc.Diff()
        self._cur = -1                      # index of the block being looked at
        self._job = 0                       # newest comparison; older ones that finish late are ignored
        self._done: queue.Queue = queue.Queue()
        self._list_ids: list[str] = []
        self._selecting = False             # True while we select a list row ourselves (not the user)
        self._polling = False               # one waiting loop at a time, however often the box is ticked

        bar = ttk.Frame(self, padding=6)
        bar.pack(fill="x")
        self.prev_btn = ttk.Button(bar, text="◀ Previous", command=self.prev_diff, state="disabled")
        self.prev_btn.pack(side="left")
        self.next_btn = ttk.Button(bar, text="Next ▶", command=self.next_diff, state="disabled")
        self.next_btn.pack(side="left", padx=6)
        self.noise_var = tk.BooleanVar(value=True)         # on by default: hide each device's own name / loopback
        ttk.Checkbutton(bar, text="Ignore whitespace and each device's own hostname / loopback",
                        variable=self.noise_var, command=self.recompute).pack(side="left", padx=12)
        # Files that hold the config twice (Juniper brackets, then display-set lines) compare the Juniper half unless ticked
        two_halves = any(find_display_set_start(x[1].splitlines(), settings.DISPLAY_SET_MARKER) is not None
                         for x in (a, b))
        self.style_var = tk.BooleanVar(value=False)
        self.style_cb = ttk.Checkbutton(bar, text="Show display-set style", variable=self.style_var,
                                        command=self.recompute, state="normal" if two_halves else "disabled")
        self.style_cb.pack(side="left", padx=6)
        self.info_var = tk.StringVar(value="Comparing...")
        ttk.Label(bar, textvariable=self.info_var, font=("Segoe UI", 10, "bold")).pack(side="left", padx=8)
        self.legend = []
        for text, key in (("Only in A", "diff_del"), ("Only in B", "diff_add")):
            lab = tk.Label(bar, text=f" {text} ", padx=4)
            lab.pack(side="right", padx=2)
            self.legend.append((lab, key))

        # A | B on the left (always equal widths), the list of differences on the right; drag the bar between them
        main = ttk.PanedWindow(self, orient="horizontal")
        main.pack(fill="both", expand=True, padx=6, pady=6)
        panes = ttk.Frame(main)
        side = ttk.Frame(main, width=340)                       # the list of differences
        side.pack_propagate(False)
        main.add(panes, weight=1)
        main.add(side, weight=0)
        ttk.Label(side, text="Differences (click to jump)").pack(anchor="w")
        self.tree = ttk.Treeview(side, columns=("n", "kind", "where", "text"), show="headings", selectmode="browse")
        # The columns add up to more than the panel is wide, so there is a scroll bar along the bottom for the rest
        for c, title, w in (("n", "#", 36), ("kind", "Kind", 80), ("where", "Lines (A | B)", 190), ("text", "First line", 700)):
            self.tree.heading(c, text=title)
            self.tree.column(c, width=w, minwidth=w, anchor="w", stretch=(c == "text"))
        tsb = ttk.Scrollbar(side, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(side, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=tsb.set, xscrollcommand=hsb.set)
        hsb.pack(side="bottom", fill="x")                      # packed first so it spans the full width
        tsb.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_list_select)

        panes.rowconfigure(0, weight=1)
        for c in (0, 1):
            panes.columnconfigure(c, weight=1, uniform="pane")   # same width whatever is in them
        self.vsb = ttk.Scrollbar(panes, orient="vertical", command=self._yview)
        self.map = tk.Canvas(panes, width=14, highlightthickness=0)           # where the differences are
        self.vsb.grid(row=0, column=2, sticky="ns")
        self.map.grid(row=0, column=3, sticky="ns")
        self.map.bind("<Button-1>", self._on_map_click)
        self.map.bind("<Configure>", lambda e: self._draw_map())
        font = ("Consolas", 10)
        self.panes = []                                        # (gutter, text) for A then B
        for column, side_name in enumerate(("a", "b")):
            col = ttk.Frame(panes)
            col.grid(row=0, column=column, sticky="nsew", padx=(0, 6 if column == 0 else 0))
            who = self._a if side_name == "a" else self._b
            ttk.Label(col, text=f"{side_name.upper()}:  {who[0]}", font=("Segoe UI", 9, "bold")).pack(anchor="w")
            body = ttk.Frame(col)
            body.pack(fill="both", expand=True)
            gutter = tk.Text(body, width=6, font=font, relief="flat", takefocus=0, wrap="none", cursor="arrow")
            text = tk.Text(body, width=10, font=font, wrap="none", undo=False)   # small request: the grid sets the size
            gutter.pack(side="left", fill="y")
            text.pack(side="left", fill="both", expand=True)
            hsb = ttk.Scrollbar(col, orient="horizontal", command=text.xview)
            hsb.pack(fill="x")
            text.configure(xscrollcommand=hsb.set)
            if side_name == "a":
                text.configure(yscrollcommand=self._on_scroll)   # A drives; every other widget follows it
            gutter.tag_configure("num", justify="right")
            for w in (gutter, text):
                w.bind("<MouseWheel>", self._wheel)
                w.bind("<Prior>", lambda e: self._page(-1))
                w.bind("<Next>", lambda e: self._page(1))
            text.bind("<1>", lambda e, t=text: t.focus_set())
            self.panes.append((gutter, text))
        # Down / Right = next difference, Up / Left = previous (F3 / Shift+F3 too). The panes are bound directly so Tk's
        # own arrow-key scrolling is skipped there; use the wheel / PgUp / PgDn to scroll. In the list of differences
        # Up / Down already move through it (and jump), so only Left / Right are added there.
        for key in ("<Down>", "<Right>", "<Up>", "<Left>"):
            self.bind(key, self._on_key)
            for gutter, text in self.panes:
                gutter.bind(key, self._on_key)
                text.bind(key, self._on_key)
            self.tree.bind(key, self._on_key)
        self.bind("<F3>", lambda e: (self.next_diff(), "break")[1])
        self.bind("<Shift-F3>", lambda e: (self.prev_diff(), "break")[1])
        self.bind("<Escape>", lambda e: self.destroy())

        self.apply_theme(theme.current())
        self.recompute()

    # ---------- theme
    def apply_theme(self, p: dict) -> None:
        theme.style_window(self)
        for gutter, text in self.panes:
            gutter.configure(bg=p["gutter_bg"], fg=p["gutter_fg"], selectbackground=p["gutter_bg"],
                             selectforeground=p["gutter_fg"])
            text.configure(bg=p["text_bg"], fg=p["text_fg"], insertbackground=p["text_fg"],
                           selectbackground=p["select_bg"], selectforeground=p["select_fg"])
            text.tag_configure("del", background=p["diff_del"])
            text.tag_configure("add", background=p["diff_add"])
            text.tag_configure("pad", background=p["diff_pad"])
            text.tag_configure("cur", background=p["diff_cur"])
            text.tag_raise("cur")
            text.tag_raise("sel")
        self.map.configure(bg=p["gutter_bg"])
        for lab, key in self.legend:
            lab.configure(bg=p[key], fg=p["text_fg"])
        self._draw_map()

    # ---------- comparing (in a thread, so a huge config never freezes the window)
    def recompute(self):
        self._job += 1
        job = self._job
        self.info_var.set("Comparing...")
        for b in (self.prev_btn, self.next_btn):
            b.configure(state="disabled")
        (_, ta, ha, la), (_, tb, hb, lb) = self._a, self._b
        noise, show_set = self.noise_var.get(), bool(self.style_var.get())

        def work():
            try:
                sa, oa, _ = pick_section(ta, show_set, settings.DISPLAY_SET_MARKER)
                sb, ob, _ = pick_section(tb, show_set, settings.DISPLAY_SET_MARKER)
                self._done.put((job, cc.compare(sa, sb, noise, ha, la, hb, lb, oa, ob), None))
            except Exception as e:  # noqa: BLE001 - reported in the window, never lost in a thread
                self._done.put((job, None, e))
        threading.Thread(target=work, daemon=True).start()
        if not self._polling:
            self._polling = True
            self.after(50, self._poll)

    def _poll(self):
        try:
            if not self.winfo_exists():
                self._polling = False
                return
            job, diff, err = self._done.get_nowait()
        except queue.Empty:
            self.after(50, self._poll)
            return
        except tk.TclError:
            self._polling = False
            return
        if job != self._job:
            self.after(50, self._poll)                          # an older comparison finished late: keep waiting
            return
        self._polling = False
        if err is not None:
            self.info_var.set(f"Compare failed: {err}")
            return
        self.show(diff)

    # ---------- showing a result
    def show(self, diff: cc.Diff):
        self._diff, self._cur = diff, -1
        rows = diff.rows
        for side, (gutter, text) in enumerate(self.panes):
            pick = (lambda r: (r.a_no, r.a_text)) if side == 0 else (lambda r: (r.b_no, r.b_text))
            for w in (gutter, text):
                w.configure(state="normal")
                w.delete("1.0", "end")
                for tag in ("del", "add", "pad", "cur"):
                    w.tag_remove(tag, "1.0", "end")
            gutter.insert("1.0", "\n".join(str(pick(r)[0] or "") for r in rows), "num")
            text.insert("1.0", "\n".join(pick(r)[1] for r in rows))
        for blk in diff.blocks:                                   # only 'only in A' / 'only in B' rows are colored
            kinds = ("del", "pad") if blk.kind == cc.DEL else ("pad", "add")
            for (_, text), k in zip(self.panes, kinds):
                text.tag_add(k, f"{blk.start + 1}.0", f"{blk.end}.end+1c")
        for gutter, text in self.panes:
            gutter.configure(state="disabled")
            text.configure(state="disabled")
        self.tree.delete(*self.tree.get_children())
        self._list_ids = []
        for i in range(len(diff.blocks)):
            self._list_ids.append(self.tree.insert("", "end", values=(
                i + 1, cc.block_label(diff, i), cc.block_lines(diff, i), cc.block_preview(diff, i, 110))))
        n = len(diff.blocks)
        if n:
            c = diff.counts()
            self.info_var.set(f"{n} difference(s) - {c[cc.DEL]} lines only in A, {c[cc.ADD]} lines only in B."
                              "  Next: Down / Right / F3")
        else:
            self.info_var.set("No lines are missing from either config.")
        state = "normal" if n else "disabled"
        for b in (self.prev_btn, self.next_btn):
            b.configure(state=state)
        self._draw_map()
        self.text_a.yview_moveto(0)

    @property
    def text_a(self):
        return self.panes[0][1]

    # ---------- moving between differences
    def next_diff(self):
        if self._diff.blocks:
            self.goto((self._cur + 1) % len(self._diff.blocks))

    def prev_diff(self):
        if self._diff.blocks:
            self.goto((self._cur - 1) % len(self._diff.blocks))

    def goto(self, i: int):
        blocks = self._diff.blocks
        if not 0 <= i < len(blocks):
            return
        wrapped = (i == 0 and self._cur == len(blocks) - 1) or (i == len(blocks) - 1 and self._cur == 0 and len(blocks) > 1)
        self._cur = i
        blk = blocks[i]
        for _, text in self.panes:
            text.tag_remove("cur", "1.0", "end")
            text.tag_add("cur", f"{blk.start + 1}.0", f"{blk.end}.end+1c")
        total = max(1, len(self._diff.rows))
        self.text_a.yview_moveto(max(0.0, (blk.start - 5) / total))
        if tuple(self.tree.selection()) != (self._list_ids[i],):
            self.tree.selection_set(self._list_ids[i])
        self.tree.see(self._list_ids[i])
        self.info_var.set(f"Difference {i + 1} of {len(blocks)}  -  {cc.block_label(self._diff, i)}  "
                          f"({cc.block_lines(self._diff, i)})" + ("   (wrapped around)" if wrapped else ""))
        self._draw_map()

    def _on_key(self, event):
        keysym = event.keysym
        if event.widget is self.tree and keysym in ("Up", "Down"):
            return None                                   # the list's own up / down already steps and jumps
        if keysym in ("Down", "Right"):
            self.next_diff()
        else:
            self.prev_diff()
        return "break"

    def _on_list_select(self, event=None):
        """A click (or arrow key) in the list. Tk delivers <<TreeviewSelect>> later, even for a selection we made
        ourselves in goto(), so the 'already there' check is what stops goto -> select -> goto -> ... forever."""
        if self._selecting:
            return
        sel = self.tree.selection()
        if sel and sel[0] in self._list_ids:
            i = self._list_ids.index(sel[0])
            if i != self._cur:
                self.goto(i)

    # ---------- the strip beside the scrollbar
    def _draw_map(self):
        self.map.delete("all")
        total = len(self._diff.rows)
        if not total:
            return
        h = max(1, self.map.winfo_height())
        p = theme.current()
        for i, blk in enumerate(self._diff.blocks):
            y0 = blk.start / total * h
            y1 = max(y0 + 3, blk.end / total * h)
            color = p["diff_cur"] if i == self._cur else p[KIND_COLOR[blk.kind]]
            self.map.create_rectangle(1, y0, 13, y1, fill=color, outline=p["border"] if i == self._cur else "")

    def _on_map_click(self, event):
        total = len(self._diff.rows)
        if not total or not self._diff.blocks:
            return
        row = event.y / max(1, self.map.winfo_height()) * total
        best = min(range(len(self._diff.blocks)), key=lambda i: abs(self._diff.blocks[i].start - row))
        self.goto(best)

    # ---------- scrolling: the panes always show the same rows
    def _yview(self, *args):
        self.text_a.yview(*args)

    def _on_scroll(self, first, last):
        self.vsb.set(first, last)
        for i, (gutter, text) in enumerate(self.panes):
            if i:
                text.yview_moveto(first)
            gutter.yview_moveto(first)

    def _wheel(self, event):
        self.text_a.yview_scroll(int(-event.delta / 120) * 3, "units")
        return "break"

    def _page(self, direction):
        self.text_a.yview_scroll(direction, "pages")
        return "break"
