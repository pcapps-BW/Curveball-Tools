#!/usr/bin/env python3
"""
searn.py -- SEARN: a Jira ticket digest (Summary, Escalation, Actions,
Referrals, Next action).

Scrapes a NOE ticket (or an assignee's queue) and distills it into five
sections so a NOC engineer can see where a ticket stands at a glance:

  S  Summary     -- what the ticket is + the current one-line state
  E  Escalation  -- status, age, and who/what it's waiting on
  A  Actions     -- the recent work log, distilled
  R  Referrals   -- which outside parties it's been handed to (Telamon, Zayo,
                    the LEC, Peerless, the IXC, ...)
  N  Next action -- the single clearest next step

RULE-BASED, NOT AI. This runs inside the pure-Python Curveball web app, which
has no LLM, so the sections are derived deterministically from the ticket's
fields and comments (status -> escalation, comment keywords -> referrals, the
latest forward-looking line -> next action). It is a fast, consistent digest,
not a written-from-scratch narrative. Read-only: it only READS Jira.

Input modes:
  ticket               -- one ticket key (NOE-5339)
  assigned_inprogress  -- all tickets assigned to <assignee> in status category
                          "In Progress"
  assigned_all         -- all OPEN tickets assigned to <assignee> (any status
                          that is not Done)
`assignee` defaults to the Jira token's own user (currentUser()).

Built by P. Capps.
"""

import re
import datetime

import platform_paths
import jira_client


OUTPUT_DIR = platform_paths.BASE_DIR

TOOL_INFO = {
    'name':     'SEARN (Jira Ticket Digest)',
    'ran_from': 'JIRA (NOE)',
    'desc':     'Scrapes a NOE ticket (or an assignee queue) and distills it '
                'into five sections -- Summary, Escalation, Actions, Referrals, '
                'Next action -- so you can see where a ticket stands at a glance. '
                'Modes: one ticket, assigned + in-progress, or assigned + all '
                'open. Rule-based (no AI): sections are derived from the ticket '
                'fields and comments. Read-only.',
    'requires': 'JIRA creds',
    'order':    14,
}

# Outside parties a NOC ticket gets handed to. (display name, match regex).
# Case-insensitive; the regex is matched against comment text.
_PARTIES = [
    ("Telamon",       r'telamon'),
    ("Zayo",          r'\bzayo\b'),
    ("Peerless",      r'peerless'),
    ("Uniti",         r'\buniti\b'),
    ("Frontier/FTR",  r'\bftr\b|frontier'),
    ("Lumen",         r'\blumen\b'),
    ("CenturyLink",   r'centurylink|century link'),
    ("AT&T",          r'at&t|\batt\b'),
    ("Verizon",       r'verizon|\bvzw?\b'),
    ("Optimum",       r'optimum'),
    ("Cox",           r'\bcox\b'),
    ("Spectrum",      r'spectrum|charter'),
    ("Comcast",       r'comcast'),
    ("Windstream",    r'windstream'),
    ("Intrado",       r'intrado'),
    ("Ribbon",        r'\bribbon\b'),
    ("Cisco",         r'\bcisco\b'),
    ("LEC",           r'\blec\b'),
    ("IXC",           r'\bixc\b'),
    ("Type II",       r'type\s*(ii|ll|2)\b'),
    ("NCC",           r'\bncc\b'),
]

# A line that signals the ticket is waiting on someone / escalated.
_ESC_RE = re.compile(
    r'\b(waiting on|pending|awaiting|escalat|\beta\b|no response|follow[\s-]?up|'
    r'will update|on hold|blocked|engaged|reached out|requested update|dispatch)',
    re.IGNORECASE)

# A line that signals a next step.
_NEXT_RE = re.compile(
    r'\b(next|will |plan to|planning|scheduled|follow[\s-]?up|eta|pending|'
    r'awaiting|need to|to be|going to|should|monitor)',
    re.IGNORECASE)


# ── date helpers ────────────────────────────────────────────────────────────────

def _parse_dt(s):
    """Jira timestamp (e.g. '2026-11-03T11:02:16.802-0700') -> aware datetime,
    or None. Tolerant of the no-colon timezone and of missing milliseconds."""
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s)
    except Exception:
        pass
    m = re.match(r'(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})', s)
    if m:
        try:
            return datetime.datetime.strptime(
                "{} {}".format(m.group(1), m.group(2)), "%Y-%m-%d %H:%M:%S")
        except Exception:
            return None
    return None


def _mmddyy(s):
    dt = _parse_dt(s)
    return dt.strftime("%m/%d/%y") if dt else "?"


def _days_since(s, now=None):
    dt = _parse_dt(s)
    if not dt:
        return None
    now = now or datetime.datetime.now(dt.tzinfo) if dt.tzinfo else (now or datetime.datetime.now())
    try:
        return (now - dt).days
    except Exception:
        return None


def _first_line(text, limit=140):
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if ln:
            return ln[:limit] + ("..." if len(ln) > limit else "")
    return ""


# ── section extraction ──────────────────────────────────────────────────────────

def extract_referrals(comments):
    """Which outside parties appear, with the date each was last mentioned.
    Returns [(party, last_mmddyy), ...] most-recent-first."""
    seen = {}
    for c in comments:
        body = c.get("body", "") or ""
        for name, pat in _PARTIES:
            if re.search(pat, body, re.IGNORECASE):
                seen[name] = c.get("created", "")   # later comments overwrite
    rows = [(name, _mmddyy(dt)) for name, dt in seen.items()]
    rows.sort(key=lambda r: r[1], reverse=True)
    return rows


def latest_line_matching(comments, regex):
    """The most recent comment line matching `regex`. Returns (mmddyy, author,
    line) or None. Searches newest comment first."""
    for c in reversed(comments):
        for ln in (c.get("body", "") or "").splitlines():
            ln = ln.strip()
            if ln and regex.search(ln):
                return (_mmddyy(c.get("created", "")), c.get("author", "?"),
                        ln[:200])
    return None


def build_searn(issue, comments):
    """Assemble the five sections for one issue. Returns a list of report lines."""
    f = issue.get("fields", {}) or {}
    key = issue.get("key", "?")
    summary = (f.get("summary") or "").strip()
    status = ((f.get("status") or {}).get("name") or "?")
    cat = (((f.get("status") or {}).get("statusCategory") or {}).get("name") or "?")
    assignee = ((f.get("assignee") or {}).get("displayName") or "Unassigned")
    priority = ((f.get("priority") or {}).get("name") or "?")
    updated = f.get("updated", "")
    age = _days_since(updated)
    is_done = cat.lower() == "done"

    newest = comments[-1] if comments else None

    lines = []
    sep = "=" * 64
    lines += [sep, "  SEARN  --  {}".format(key), sep, ""]
    lines.append("  {}".format(summary or "(no summary)"))
    lines.append("  Status: {} [{}]  |  Assignee: {}  |  Updated {}  |  Priority: {}"
                 .format(status, cat, assignee,
                         "{}d ago".format(age) if age is not None else "?", priority))
    lines.append("")

    # S -- Summary
    lines.append("  SUMMARY:")
    lines.append("    {}".format(summary or "(no summary field)"))
    if newest:
        lines.append("    Current state: {}".format(_first_line(newest.get("body", ""))))
    lines.append("")

    # E -- Escalation
    lines.append("  ESCALATION:")
    if is_done:
        lines.append("    Ticket is {} [{}] -- not escalated.".format(status, cat))
    else:
        stale = (age is not None and age >= 3)
        lines.append("    {} [{}]{}".format(
            status, cat,
            "  -- no update in {}d".format(age) if stale else ""))
        esc = latest_line_matching(comments, _ESC_RE)
        if esc:
            lines.append("    Waiting on (last {}, {}): {}".format(esc[0], esc[1], esc[2]))
        else:
            lines.append("    No explicit 'waiting on / pending' note found in comments.")
    lines.append("")

    # A -- Actions
    lines.append("  ACTIONS (latest {} of {} comment(s)):".format(
        min(6, len(comments)), len(comments)))
    if comments:
        for c in list(reversed(comments))[:6]:
            lines.append("    {}  {:<18}  {}".format(
                _mmddyy(c.get("created", "")),
                (c.get("author", "?") or "?")[:18],
                _first_line(c.get("body", ""), 120)))
    else:
        lines.append("    (no comments)")
    lines.append("")

    # R -- Referrals
    lines.append("  REFERRALS:")
    refs = extract_referrals(comments)
    if refs:
        for name, last in refs:
            lines.append("    {:<14} -- last mentioned {}".format(name, last))
    else:
        lines.append("    None detected.")
    lines.append("")

    # N -- Next action
    lines.append("  NEXT ACTION:")
    if is_done:
        lines.append("    Resolved/closed ({}) -- no action.".format(status))
    else:
        nxt = latest_line_matching(comments, _NEXT_RE)
        if nxt:
            lines.append("    (from {}, {}) {}".format(nxt[0], nxt[1], nxt[2]))
        elif newest:
            lines.append("    (latest comment {}) {}".format(
                _mmddyy(newest.get("created", "")), _first_line(newest.get("body", ""))))
        else:
            lines.append("    No comments -- next step unclear; review the ticket.")
    lines.append("")
    return lines


# ── JQL for the assignee modes ──────────────────────────────────────────────────

def _assignee_clause(assignee):
    a = (assignee or "").strip()
    if not a:
        return "assignee = currentUser()"
    # An email or accountId -> quote it; 'currentUser()' passes through.
    if a.lower() in ("currentuser()", "me"):
        return "assignee = currentUser()"
    return 'assignee = "{}"'.format(a.replace('"', ''))


def build_jql(mode, assignee=None):
    base = _assignee_clause(assignee)
    if mode == "assigned_inprogress":
        return '{} AND statusCategory = "In Progress" ORDER BY updated DESC'.format(base)
    # assigned_all -> all OPEN (not Done)
    return '{} AND statusCategory != Done ORDER BY updated DESC'.format(base)


_FIELDS = ["summary", "status", "assignee", "updated", "priority"]


# ── Entry points ─────────────────────────────────────────────────────────────────

def collect_inputs(session=None):
    import getpass  # noqa (CLI only)
    mode = (input("Mode [ticket / assigned_inprogress / assigned_all]: ").strip()
            or "ticket")
    ticket = assignee = ""
    if mode == "ticket":
        ticket = input("Ticket (NOE-XXXX): ").strip().upper()
    else:
        assignee = input("Assignee email (blank = me): ").strip()
    open_when_done = input("Open report when done? (y/n): ").strip().lower() == "y"
    return {"mode": mode, "ticket": ticket, "assignee": assignee,
            "open_when_done": open_when_done}


def run(params, progress=print):
    mode = params.get("mode", "ticket")
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    # Resolve the set of ticket keys.
    if mode == "ticket":
        key = (params.get("ticket") or "").strip().upper()
        if not jira_client.valid_ticket(key):
            progress("[!] Not a valid ticket key: '{}'".format(key))
            return None
        keys = [key]
    else:
        jql = build_jql(mode, params.get("assignee"))
        progress("[JQL] {}".format(jql))
        issues, err = jira_client.search_issues(jql, fields=_FIELDS, max_results=50)
        if err:
            progress("[!] JIRA search failed: {}".format(err))
            return None
        keys = [i.get("key") for i in issues if i.get("key")]
        progress("  {} ticket(s) found.".format(len(keys)))
        if not keys:
            progress("  Nothing to digest.")
            return None

    out_lines = ["SEARN digest  --  {}  ({})".format(stamp, mode), ""]
    for key in keys:
        progress("  SEARN {} ...".format(key))
        issue, err = jira_client.get_issue(key, fields=_FIELDS)
        if err or not issue:
            out_lines += ["=" * 64, "  SEARN  --  {}".format(key),
                          "  [!] could not read ticket: {}".format(err or "no data"), ""]
            continue
        comments, cerr = jira_client.get_comments(key)
        if cerr:
            progress("  [!] {} comments: {}".format(key, cerr))
        out_lines += build_searn(issue, comments)

    import os
    ts_file = datetime.datetime.now().strftime("%Y%m%d_%H%M")
    tag = keys[0] if mode == "ticket" else mode
    out_path = os.path.join(OUTPUT_DIR, "searn_{}_{}.txt".format(tag, ts_file))
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out_lines))
    progress("\n[Done] Report: {}".format(out_path))
    if params.get("open_when_done"):
        try:
            os.startfile(out_path)
        except Exception:
            pass
    return out_path


# ── Self-test (off-box, no Jira) ─────────────────────────────────────────────────

def self_test(verbose=True):
    fails = []

    def chk(label, got, want):
        if got != want:
            fails.append("{}: got {!r} want {!r}".format(label, got, want))
        elif verbose:
            print("  ok  {} = {!r}".format(label, got))

    issue = {"key": "NOE-5339", "fields": {
        "summary": "L920 | New Haven, CT | PEERLESS | H2H Testing Continues @ 11/2 - 1205PM",
        "status": {"name": "In Progress", "statusCategory": {"name": "In Progress"}},
        "assignee": {"displayName": "Richard Atkins"},
        "priority": {"name": "High"}, "updated": "2026-11-03T11:02:16.802-0700"}}
    comments = [
        {"author": "Richard Atkins", "created": "2026-10-20T09:00:00.000-0600",
         "body": "Telamon scheduled. Waiting on LEC to confirm the colo-meet. ETA pending."},
        {"author": "Richard Atkins", "created": "2026-11-02T12:05:00.000-0700",
         "body": "JAMES/TELAMON CALLED IN -- provided a loop at the shelf and the 1250 came up.\nPeerless confirmed GSX up. Colo-meet complete. Will monitor over the weekend."},
    ]
    lines = build_searn(issue, comments)
    blob = "\n".join(lines)
    chk("has all five sections",
        all(s in blob for s in ("SUMMARY:", "ESCALATION:", "ACTIONS", "REFERRALS:", "NEXT ACTION:")),
        True)
    refs = dict(extract_referrals(comments))
    chk("Telamon referral detected", "Telamon" in refs, True)
    chk("Peerless referral detected", "Peerless" in refs, True)
    chk("LEC referral detected", "LEC" in refs, True)
    esc = latest_line_matching(comments, _ESC_RE)
    chk("escalation line found", esc is not None, True)
    nxt = latest_line_matching(comments, _NEXT_RE)
    chk("next-action picks the newest forward line ('Will monitor')",
        nxt is not None and "monitor" in nxt[2].lower(), True)

    # Done ticket -> no escalation / no next action.
    done = {"key": "NOE-1", "fields": {"summary": "x",
            "status": {"name": "Closed", "statusCategory": {"name": "Done"}},
            "assignee": {"displayName": "Y"}, "priority": {"name": "Low"},
            "updated": "2026-11-01T00:00:00.000-0600"}}
    dblob = "\n".join(build_searn(done, []))
    chk("done ticket -> no action", "no action." in dblob, True)
    chk("done ticket -> not escalated", "not escalated" in dblob, True)

    # JQL shapes.
    chk("in-progress JQL", build_jql("assigned_inprogress", ""),
        'assignee = currentUser() AND statusCategory = "In Progress" ORDER BY updated DESC')
    chk("all-open JQL with assignee",
        build_jql("assigned_all", "jdoe@bandwidth.com"),
        'assignee = "jdoe@bandwidth.com" AND statusCategory != Done ORDER BY updated DESC')

    # ADF flatten.
    adf = {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "World"}]}]}
    chk("ADF flattens to text", jira_client.adf_to_text(adf).split(), ["Hello", "World"])

    print()
    if fails:
        print("FAILED:")
        for f in fails:
            print("  " + f)
        return False
    print("All searn self-tests passed.")
    return True


if __name__ == "__main__":
    import sys
    if "--self-test" in sys.argv:
        sys.exit(0 if self_test() else 1)
    run(collect_inputs())
