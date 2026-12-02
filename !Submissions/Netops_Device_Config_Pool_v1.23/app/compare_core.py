"""Side-by-side comparison of two device configs, line by line (no Tk, so it can be tested).

compare() returns rows that line up one-to-one, so the two panes can be shown with the same scroll position:
a row is 'same', 'chg' (a line that exists on both sides but reads differently), 'del' (only in A) or 'add' (only in B).
Only 'del' and 'add' rows count as differences. 'chg' rows are lined up but deliberately not marked or counted: a line
that is present on both sides, just worded a little differently, is not what this compare is looking for.
Consecutive rows of the same kind form one difference 'block' - the unit Next / Previous step through."""
from __future__ import annotations

import bisect
import difflib
import re
from dataclasses import dataclass, field

SAME, CHG, DEL, ADD = "same", "chg", "del", "add"


@dataclass
class Row:
    a_no: int | None      # line number in A (None = padding, the line only exists in B)
    a_text: str
    b_no: int | None
    b_text: str
    kind: str


@dataclass
class Block:
    start: int            # first row index
    end: int              # one past the last row index
    kind: str             # 'del' (only in A) or 'add' (only in B)

    @property
    def size(self) -> int:
        return self.end - self.start


@dataclass
class Diff:
    rows: list[Row] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)

    @property
    def identical(self) -> bool:
        """True when neither config has a line the other lacks (changed-wording lines do not count)."""
        return not self.blocks

    def counts(self) -> dict[str, int]:
        c = {CHG: 0, DEL: 0, ADD: 0}
        for r in self.rows:
            if r.kind in c:
                c[r.kind] += 1
        return c


def _normalizer(host: str, loop: str):
    """Turns a line into what is compared when 'ignore noise' is on: whitespace squeezed, and this device's own
    hostname and loopback replaced by markers, so two devices that differ only in who they are look the same."""
    host_re = re.compile(re.escape(host), re.I) if host else None
    loop_re = re.compile(r"(?<![\d.])" + re.escape(loop) + r"(?!\d)") if loop else None

    def norm(line: str) -> str:
        if host_re:
            line = host_re.sub("<HOST>", line)
        if loop_re:
            line = loop_re.sub("<LOOP>", line)
        return " ".join(line.split())
    return norm


GAP_LIMIT = 250_000        # a stretch with nothing unique to anchor on is diffed exactly only up to this many
                           # line pairs (len(A part) x len(B part)); a bigger one is diffed with difflib's junk heuristic
MAX_DEPTH = 40


def _lis(pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Longest run of (i, j) pairs, sorted by i, whose j also increases (patience sorting, O(n log n))."""
    tails, tail_pair, prev = [], [], []
    for k, (_, j) in enumerate(pairs):
        pos = bisect.bisect_left(tails, j)
        if pos == len(tails):
            tails.append(j)
            tail_pair.append(k)
        else:
            tails[pos] = j
            tail_pair[pos] = k
        prev.append(tail_pair[pos - 1] if pos else -1)
    out, k = [], tail_pair[-1] if tail_pair else -1
    while k != -1:
        out.append(pairs[k])
        k = prev[k]
    return out[::-1]


def _align(a, b, i1, i2, j1, j2, out, depth=0):
    """Appends difflib-style opcodes (tag, i1, i2, j1, j2) for a[i1:i2] against b[j1:j2].
    Patience diff: lines that occur exactly once on both sides anchor the alignment, and the stretches between anchors
    are handled the same way. Plain difflib on a whole config is far too slow (a 4,000-line config took 15 s, 8,000
    lines minutes) because configs repeat lines like '}' hundreds of times."""
    p1, q1 = i1, j1
    while i1 < i2 and j1 < j2 and a[i1] == b[j1]:                  # common start
        i1 += 1
        j1 += 1
    if i1 > p1:
        out.append(("equal", p1, i1, q1, j1))
    tail = 0
    while i1 < i2 and j1 < j2 and a[i2 - 1] == b[j2 - 1]:          # common end (emitted after the middle)
        i2 -= 1
        j2 -= 1
        tail += 1
    if i1 == i2 and j1 == j2:
        pass
    elif i1 == i2:
        out.append(("insert", i1, i2, j1, j2))
    elif j1 == j2:
        out.append(("delete", i1, i2, j1, j2))
    else:
        count_a: dict = {}
        for x in range(i1, i2):
            count_a[a[x]] = count_a.get(a[x], 0) + 1
        count_b: dict = {}
        for y in range(j1, j2):
            count_b[b[y]] = count_b.get(b[y], 0) + 1
        pos_b = {b[y]: y for y in range(j1, j2) if count_b[b[y]] == 1}
        pairs = [(x, pos_b[a[x]]) for x in range(i1, i2) if count_a[a[x]] == 1 and a[x] in pos_b]
        anchors = _lis(pairs) if depth < MAX_DEPTH else []
        if anchors:
            ci, cj = i1, j1
            for x, y in anchors:
                _align(a, b, ci, x, cj, y, out, depth + 1)         # the stretch before this anchor
                out.append(("equal", x, x + 1, y, y + 1))
                ci, cj = x + 1, y + 1
            _align(a, b, ci, i2, cj, j2, out, depth + 1)
        else:                                                      # nothing unique to anchor on: ordinary diff
            small = (i2 - i1) * (j2 - j1) <= GAP_LIMIT             # big stretches let difflib ignore very common lines
            matcher = difflib.SequenceMatcher(None, a[i1:i2], b[j1:j2], autojunk=not small)
            for tag, x1, x2, y1, y2 in matcher.get_opcodes():
                out.append((tag, i1 + x1, i1 + x2, j1 + y1, j1 + y2))
    if tail:
        out.append(("equal", i2, i2 + tail, j2, j2 + tail))


def compare(a_text: str, b_text: str, ignore_noise: bool = False,
            a_host: str = "", a_loop: str = "", b_host: str = "", b_loop: str = "",
            a_offset: int = 0, b_offset: int = 0) -> Diff:
    """a_offset / b_offset: when A or B is only part of a file (one half of it), the number of lines before that part,
    so the line numbers in the rows are the real line numbers in the file."""
    a, b = a_text.splitlines(), b_text.splitlines()   # same splitting the viewer and the audit use
    if ignore_noise:
        na, nb = _normalizer(a_host, a_loop), _normalizer(b_host, b_loop)
        ka, kb = [na(x) for x in a], [nb(x) for x in b]
    else:
        ka, kb = a, b
    ops: list = []
    _align(ka, kb, 0, len(ka), 0, len(kb), ops)
    rows: list[Row] = []
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            rows.extend(Row(i + 1 + a_offset, a[i], j + 1 + b_offset, b[j], SAME)
                        for i, j in zip(range(i1, i2), range(j1, j2)))
            continue
        pair = min(i2 - i1, j2 - j1)                   # line up the first lines of both sides as 'changed'
        rows.extend(Row(i1 + k + 1 + a_offset, a[i1 + k], j1 + k + 1 + b_offset, b[j1 + k], CHG) for k in range(pair))
        rows.extend(Row(i + 1 + a_offset, a[i], None, "", DEL) for i in range(i1 + pair, i2))
        rows.extend(Row(None, "", j + 1 + b_offset, b[j], ADD) for j in range(j1 + pair, j2))
    blocks: list[Block] = []
    for i, r in enumerate(rows):                       # a run of 'only in A' (or 'only in B') rows is one block
        if r.kind in (DEL, ADD):
            if blocks and blocks[-1].end == i and blocks[-1].kind == r.kind:
                blocks[-1].end = i + 1
            else:
                blocks.append(Block(i, i + 1, r.kind))
    return Diff(rows, blocks)


def block_label(diff: Diff, i: int) -> str:
    return {DEL: "Only in A", ADD: "Only in B"}[diff.blocks[i].kind]


def block_preview(diff: Diff, i: int, width: int = 70) -> str:
    """First differing line of a block, for the difference list."""
    r = diff.rows[diff.blocks[i].start]
    text = (r.b_text if r.kind == ADD else r.a_text).strip()
    return text if len(text) <= width else text[:width - 1] + "…"


def block_lines(diff: Diff, i: int) -> str:
    """Where a block is, e.g. 'A 120-124 | B 118-122'."""
    rows = diff.rows[diff.blocks[i].start:diff.blocks[i].end]

    def span(nums):
        nums = [n for n in nums if n]
        if not nums:
            return "-"
        return str(nums[0]) if nums[0] == nums[-1] else f"{nums[0]}-{nums[-1]}"
    return f"A {span(r.a_no for r in rows)} | B {span(r.b_no for r in rows)}"
