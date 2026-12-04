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
import textwrap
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
_PARTIES = [
    ("Telamon",       r'telamon'),
    ("Zayo",          r'\bzayo\b|\bzyo\b'),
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
# Role words rather than companies: when a line names a company too, the
# company gets the attribution ("Zayo NCC" -> Zayo, not NCC).
_GENERIC = {"LEC", "IXC", "Type II", "NCC"}

# Internal teams (Bandwidth side) that get engaged on a ticket.
_INTERNAL = [
    ("IP Engineering", r'\bip\s?eng'),
    ("CAPP",           r'\bcapp\b'),
    ("TAC",            r'\btac\b'),
    ("Provisioning",   r'provisioning'),
    ("Management",     r'\bmr\.\s|\bms\.\s|\bmanager\b|\bmanagement\b'),
]

_NEXT_RE = re.compile(
    r'\b(next|will |plan to|planning|scheduled|follow[\s-]?up|eta|pending|'
    r'awaiting|need to|to be|going to|monitor)', re.IGNORECASE)

_PHONE_RE = re.compile(r'(?<!\d)\(?\d{3}\)?[\s.-]?\d{3}[\s.-]\d{4}(?!\d)')
_EMAIL_RE = re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+')
_TKT_SPECIFIC = [
    re.compile(r'##\s*([A-Za-z]{1,6}-\d{4,})\s*##'),
    re.compile(r'\b(TTN-\d{6,})', re.IGNORECASE),
    re.compile(r'\b((?:INC|CHG|RITM|CS)\d{5,})', re.IGNORECASE),
]
# "<keyword> ... <token with 4+ digits>" within a short distance.
_TKT_KEYWORD = re.compile(
    r'\b(?:ticket|tkt|case|rma|reference|ref|request id)\b[^\n]{0,25}?'
    r'\b((?=(?:[A-Za-z-]*\d){4})[A-Za-z0-9][A-Za-z0-9-]{4,})', re.IGNORECASE)
_OWN_JIRA = re.compile(r'^(NOE|IP|CAPP|NOP|TDM)-\d+$', re.IGNORECASE)
_TIMEISH  = re.compile(r'^\d{3,4}(am|pm)$|^\d{4}-\d{2}-\d{2}$', re.IGNORECASE)
_INTERNAL_REF = re.compile(r'^(INC|CHG|RITM)\d+', re.IGNORECASE)

_THREAD_LABEL = re.compile(r'(?:subject|thread)\s*:\s*(.+)', re.IGNORECASE)
_QUOTED = re.compile(r'[“"]([^”"\n]{15,})[”"]')

_LEVEL_RE = re.compile(
    r'\b((?:1st|2nd|3rd|first|second|third)\s+(?:level|tier)|'
    r'(?:tier|level)\s*[1-4]\b)', re.IGNORECASE)
_ESC_TO_RE = re.compile(r'escalat\w*\s+(?:up\s+)?(?:to|with)\s+([^.;\n]{3,70})',
                        re.IGNORECASE)

# Shipping carriers and tracking numbers (RMA parts in transit).
_CARRIERS = [("FedEx", r'fed\s?ex'), ("UPS", r'\bups\b'), ("USPS", r'\busps\b'),
             ("DHL", r'\bdhl\b')]
_TRACK_RE = re.compile(r'\b(1Z[0-9A-Z]{16}|\d(?:[ -]?\d){9,25})\b', re.IGNORECASE)

# How a party is actually reached, when it is not by a named person/phone.
# Ribbon is worked through its support portal, not by phone (pcapps 2026-12-04).
_PARTY_DEFAULTS = {
    "Ribbon": {"contact": "https://ribboncommunications.com/services/ribbon-support-portal",
               "phone": "n/a -- portal only"},
}

WRAP = 100


def _wrap(prefix, text, width=WRAP):
    """Wrap `text` after `prefix`, continuation lines aligned under the text.
    Nothing is truncated -- long notes wrap instead of ending in '...'."""
    text = " ".join((text or "").split())
    if not text:
        return [prefix.rstrip()]
    return textwrap.wrap(text, width=width, initial_indent=prefix,
                         subsequent_indent=" " * len(prefix),
                         break_long_words=False, break_on_hyphens=False) or [prefix.rstrip()]


def find_shipments(description, comments):
    """Carrier + tracking number pairs from the notes. Returns
    [(carrier, tracking, mmddyy)], newest last. A tracking number is only taken
    from a line that names a carrier or says 'tracking'."""
    out, seen = [], set()
    blocks = ([{"created": "", "body": description}] if description else []) + list(comments)
    for b in blocks:
        block_carrier = next((n for n, p in _CARRIERS
                              if re.search(p, b.get("body", "") or "", re.IGNORECASE)), None)
        for ln in (b.get("body", "") or "").splitlines():
            carrier = next((n for n, p in _CARRIERS if re.search(p, ln, re.IGNORECASE)), None)
            if not carrier and not re.search(r'tracking', ln, re.IGNORECASE):
                continue
            for m in _TRACK_RE.finditer(_PHONE_RE.sub(" ", ln)):
                num = re.sub(r'[ -]', '', m.group(1)).upper()
                if len(num) < 10 or num in seen:
                    continue
                seen.add(num)
                out.append((carrier or block_carrier or "carrier not named", num,
                            _mmddyy(b.get("created", "")) if b.get("created") else "desc"))
    return out


_CLI_NOISE = re.compile(r'^\S+@\S+[>#]|^CMD:|^RP/\d', re.IGNORECASE)
# Automated tool posts (Autotester / OSPF-LDP / SEARN itself) -- activity, but
# not something a person did, so they are kept out of "Done so far".
_TOOL_POST = re.compile(r'^\[ (?:OK|!!|--) \]|run \d{4}-\d{2}-\d{2} \d{2}:\d{2}|'
                        r'full report attached|^SEARN digest', re.IGNORECASE)
_NAME_STOP = {"email", "ticket", "bridge", "colo", "meet", "repair", "support",
              "request", "fix", "info", "called", "dispatch", "scheduled",
              "team", "thread", "side", "has", "is", "tech", "technician",
              "ncc", "rma", "status", "case", "the", "and", "with", "for",
              "customer", "circuit", "data", "showing", "facing", "escalation",
              "manager", "impact", "degraded", "degradedcase", "impaired",
              "service", "restored", "initial", "down", "time", "date", "cause",
              "outage", "trouble", "incoming", "from", "location", "card", "boss",
              "network", "operations", "center", "noc", "level", "tier", "change",
              "order", "carrier", "relations", "mgmt", "site", "vsg", "etyx",
              "clec", "llc", "zns", "bandwidth", "handoff", "port", "panel",
              "update", "updated", "closed", "open", "pending", "testing", "test"}

# Ticket-number prefixes that belong to one party no matter where they appear.
_TKT_OWNER = [("TTN-", "Zayo"), ("RE-", "Telamon")]


# ── date / text helpers ─────────────────────────────────────────────────────────

def _parse_dt(s):
    """Jira timestamp ('2026-11-03T11:02:16.802-0700') -> datetime, or None."""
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


def _days_since(s):
    dt = _parse_dt(s)
    if not dt:
        return None
    now = datetime.datetime.now(dt.tzinfo) if dt.tzinfo else datetime.datetime.now()
    try:
        return (now - dt).days
    except Exception:
        return None


def _first_line(text, limit=140, skip_noise=False):
    """First meaningful line of a note. A bare label line ("Current status:")
    says nothing on its own, so the line after it is joined on."""
    rows = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for i, ln in enumerate(rows):
        if skip_noise and (_CLI_NOISE.search(ln) or _TOOL_POST.search(ln)):
            continue
        if ln.endswith(":") and len(ln) <= 40 and i + 1 < len(rows):
            ln = "{} {}".format(ln, rows[i + 1])
        return ln[:limit] + ("..." if len(ln) > limit else "")
    return ""


def _add(lst, val):
    val = (val or "").strip()
    if val and val not in lst:
        lst.append(val)


def _parties_in(text):
    """Parties named in text. Company names win over role words."""
    found = [n for n, pat in _PARTIES if re.search(pat, text or "", re.IGNORECASE)]
    specific = [n for n in found if n not in _GENERIC]
    return specific or found


# ── the ticket title (engineer-maintained) ──────────────────────────────────────

def parse_title(summary):
    """
    NOE titles are structured and kept current by the engineer:
        L326 | Toledo, OH | ts3 Card Alarm | <status notes> @ 12/4 - 0900AM
    Returns {lata, location, issue, status}. `status` is the trailing segment
    when there are 4+ segments -- the engineer's own current-state line.
    """
    parts = [p.strip() for p in re.split(r'\s*\|\s*', summary or "") if p.strip()]
    out = {"lata": "", "location": "", "issue": summary or "", "status": ""}
    if len(parts) >= 3 and re.match(r'^\*?L?\d{3}', parts[0]):
        out["lata"], out["location"] = parts[0].lstrip("*"), parts[1]
        if len(parts) >= 4:
            tags = parts[2:-1]
            out["status"] = parts[-1]
            only_tags = all(
                re.match(r'^(ATL|JFK|DFW|LAX)$', t, re.IGNORECASE)
                or (_parties_in(t) and len(t.split()) <= 2)
                or t.upper() in ("TDM", "FIBER", "PEERLESS")
                for t in tags)
            if only_tags:
                # "L340 | Detroit, MI | JFK | Chronic UNI Escalation, ..." --
                # JFK is the homing tag; the problem is the first status clause.
                first = re.split(r',\s+|\.\s+', re.sub(r'\s*@.*$', '', parts[-1]))[0]
                out["issue"] = "{}  [{}]".format(first, " | ".join(tags))
            else:
                out["issue"] = " | ".join(tags)
        else:
            out["issue"] = parts[2]
    return out


def next_from_status(status):
    """The forward-looking clause of the title's status segment, or ''."""
    clauses = [c.strip() for c in re.split(r'(?<=[.;])\s+|,\s+(?=[A-Z])', status or "")
               if c.strip()]
    for c in reversed(clauses):
        if _NEXT_RE.search(c):
            return c
    return ""


# ── devices ─────────────────────────────────────────────────────────────────────

def find_devices(text):
    """Hostnames / IPs / slots named in the ticket text (description+comments)."""
    hosts, ips, slots = [], [], []
    for m in re.finditer(r'hostname\s*:\s*([A-Za-z0-9.\-]+)', text, re.IGNORECASE):
        _add(hosts, m.group(1))
    for m in re.finditer(r'\b[\w.]+@([A-Za-z][A-Za-z0-9.\-]{4,})[>#]', text):
        _add(hosts, m.group(1))
    for m in re.finditer(r'\b([A-Z]{6}[A-Z0-9]{5})\b', text):
        if re.search(r'\d', m.group(1)):          # a CLLI has digits; a word doesn't
            _add(hosts, m.group(1))
    for m in re.finditer(r'\b([A-Z]{3}GSX\d{2})\b', text, re.IGNORECASE):
        _add(hosts, m.group(1).upper())
    for m in re.finditer(r'\b(10\.\d{1,3}\.\d{1,3}\.\d{1,3})\b', text):
        _add(ips, m.group(1))
    for m in re.finditer(r'\b(?:ds1-)?(ts\d+(?:/\d+)?)\b', text, re.IGNORECASE):
        _add(slots, m.group(1).lower())
    return hosts[:3], ips[:2], slots[:4]


# ── referrals + escalation (one attribution pass) ───────────────────────────────

def _tickets_in(line):
    scrub = _PHONE_RE.sub(" ", line)
    if re.search(r'tracking|fed\s?ex|\bups\b|\busps\b|\bdhl\b', line, re.IGNORECASE):
        scrub = _TRACK_RE.sub(" ", scrub)
    out = []
    for rx in _TKT_SPECIFIC:
        for m in rx.finditer(scrub):
            _add(out, m.group(1).upper())
    for m in _TKT_KEYWORD.finditer(scrub):
        tok = m.group(1)
        if _OWN_JIRA.match(tok) or _TIMEISH.match(tok):
            continue
        _add(out, tok.upper())
    # "TTN-0010438305CUSTOMER" is a known id with text glued on -- drop it when
    # the clean id was found.
    return [t for t in out
            if not any(t != o and t.startswith(o) for o in out)]


def _contacts_in(line, party_pat):
    names = []
    pats = [
        r'(?:{p})\s*[-/:]\s*([A-Z][a-z]+(?:\s[A-Z][a-z]+)?)',
        r'([A-Z][a-z]+(?:\s[A-Z][a-z]+)?)\s*\(\s*(?:{p})\s*\)',
        r'\b([A-Z][A-Za-z]+)\s*/\s*(?:{p})',
    ]
    if party_pat:
        for p in pats:
            for m in re.finditer(p.format(p=party_pat), line, re.IGNORECASE):
                names.append(m.group(1))
    for m in re.finditer(r'([A-Z][a-z]+\s[A-Z][a-z]+)\s*(?:[-@:,]|at)?\s*'
                         r'\(?\d{3}\)?[\s.-]?\d{3}[\s.-]\d{4}', line):
        names.append(m.group(1))
    clean = []
    for n in names:
        words = n.split()
        if any(w.lower() in _NAME_STOP for w in words):
            continue
        if any(re.search(pat, n, re.IGNORECASE) for _, pat in _PARTIES):
            continue
        _add(clean, " ".join(w.capitalize() for w in words))
    return clean


def collect_referrals(description, comments):
    """
    One pass over the description + comments, attributing every phone, email,
    ticket number, contact name, email thread and escalation note to the party
    it sits with (same line first, else the party the comment is about).

    Returns (parties, internal, loose):
      parties  {name: {tickets, contacts, phones, emails, threads, last, esc}}
      internal {team: last_mmddyy}
      loose    {tickets, phones, emails, threads}  -- found but not attributable
    """
    parties, internal = {}, {}
    loose = {"tickets": [], "phones": [], "emails": [], "threads": []}
    pat_of = dict(_PARTIES)

    def rec(name):
        return parties.setdefault(name, {"tickets": [], "contacts": [], "phones": [],
                                         "emails": [], "threads": [], "last": "",
                                         "esc": None})

    blocks = ([{"created": "", "author": "(description)", "body": description}]
              if description else []) + list(comments)
    for b in blocks:
        body, when = b.get("body", "") or "", b.get("created", "")
        block_parties = _parties_in(body)
        for p in block_parties:
            r = rec(p)
            if when:
                r["last"] = when
        current = block_parties[0] if len(block_parties) == 1 else None
        prev = ""
        for raw in body.splitlines():
            ln = raw.strip()
            if not ln:
                continue
            lp = _parties_in(ln)
            if lp:
                current = lp[0]
            targets = lp or ([current] if current else [])

            for team, tpat in _INTERNAL:
                if not re.search(tpat, ln, re.IGNORECASE):
                    continue
                # "Cisco TAC" / "Carrier Relations management" are THEIRS, not
                # ours; "Mr./Ms. <name>" is ours either way.
                if team in ("Management", "TAC") and lp and not (
                        team == "Management"
                        and re.search(r'\bm[rs]\.\s', ln, re.IGNORECASE)):
                    continue
                internal[team] = _mmddyy(when) if when else "desc"

            tickets = _tickets_in(ln)
            phones  = []
            for m in _PHONE_RE.finditer(ln):
                ph = m.group(0).strip()
                if ph.startswith("(") and ")" not in ph:
                    ph = ph[1:]
                phones.append(ph)
            # Real addresses only (a CLI prompt like pcapps@ces01.jfk1 is not
            # one), and not our own -- a vendor card lists THEIR contacts.
            emails  = [e for e in (m.group(0).rstrip('.') for m in _EMAIL_RE.finditer(ln))
                       if re.search(r'\.[A-Za-z]{2,}$', e)
                       and not e.lower().endswith("@bandwidth.com")]
            threads = []
            m = _THREAD_LABEL.search(ln)
            if m:
                threads.append(m.group(1).strip(' \u201c\u201d"*'))
            elif "email" in (ln + " " + prev).lower() or "thread" in (ln + " " + prev).lower():
                # a quoted SUBJECT, not any quoted sentence: subjects carry
                # " | " or " - " separators.
                threads += [q.group(1).strip() for q in _QUOTED.finditer(ln)
                            if " | " in q.group(1) or " - " in q.group(1)]
            # normalise: strip Re:/Fwd:/[External]; a 200+ char "subject" is a
            # pasted body, not a subject.
            threads = [re.sub(r'^(?:\s*(?:re|fw|fwd)\s*:\s*|\s*\[external\]\s*)+', '',
                              t, flags=re.IGNORECASE).strip() for t in threads]
            threads = [t for t in threads if 8 <= len(t) <= 200]

            for t in threads:
                tp = _parties_in(t) or targets
                if tp:
                    for p in tp:
                        _add(rec(p)["threads"], t)
                else:
                    _add(loose["threads"], t)

            owned = [(t, o) for t in tickets for pre, o in _TKT_OWNER
                     if t.startswith(pre)]
            for t, o in owned:
                _add(rec(o)["tickets"], t)
            tickets = [t for t in tickets if t not in [x for x, _ in owned]]

            if targets:
                for p in targets:
                    r = rec(p)
                    for t in tickets:
                        if _INTERNAL_REF.match(t):
                            _add(loose["tickets"], t)
                        else:
                            _add(r["tickets"], t)
                    for ph in phones:
                        _add(r["phones"], ph)
                    for e in emails:
                        _add(r["emails"], e)
                    for n in _contacts_in(ln, pat_of.get(p)):
                        _add(r["contacts"], n)
                    lvl = _LEVEL_RE.search(ln)
                    to  = _ESC_TO_RE.search(ln)
                    if lvl or to or re.search(r'escalat', ln, re.IGNORECASE):
                        what = (lvl.group(1) if lvl else
                                ("to " + to.group(1).strip()) if to else "escalated")
                        # a later bare mention ("Escalation request ...") must
                        # not overwrite a specific level already captured.
                        if what != "escalated" or not r["esc"] or r["esc"][0] == "escalated":
                            r["esc"] = (what, _mmddyy(when) if when else "desc")
            else:
                for t in tickets:
                    _add(loose["tickets"], t)
                for ph in phones:
                    _add(loose["phones"], ph)
                for e in emails:
                    _add(loose["emails"], e)
            prev = ln
    return parties, internal, loose


# ── the report ──────────────────────────────────────────────────────────────────

def build_searn(issue, comments):
    """Assemble the five sections for one issue. Returns a list of report lines."""
    f = issue.get("fields", {}) or {}
    key = issue.get("key", "?")
    summary = (f.get("summary") or "").strip()
    desc_raw = f.get("description")
    description = (jira_client.adf_to_text(desc_raw) if isinstance(desc_raw, dict)
                   else (desc_raw or "")).strip()
    status = ((f.get("status") or {}).get("name") or "?")
    cat = (((f.get("status") or {}).get("statusCategory") or {}).get("name") or "?")
    assignee = ((f.get("assignee") or {}).get("displayName") or "Unassigned")
    priority = ((f.get("priority") or {}).get("name") or "?")
    age = _days_since(f.get("updated", ""))
    is_done = cat.lower() == "done"

    title = parse_title(summary)
    newest = comments[-1] if comments else None
    all_text = "\n".join([summary, description] + [c.get("body", "") for c in comments])
    hosts, ips, slots = find_devices(all_text)
    parties, internal, loose = collect_referrals(description, comments)
    shipments = find_shipments(description, comments)

    # Next step: the engineer's own status line in the title first, then the
    # NEWEST comment only -- never an older comment over a newer one.
    nxt = next_from_status(title["status"])
    nxt_src = "ticket title"
    if not nxt and newest:
        for ln in (newest.get("body", "") or "").splitlines():
            if ln.strip() and _NEXT_RE.search(ln) and not _CLI_NOISE.search(ln.strip()):
                nxt, nxt_src = ln.strip()[:200], "latest comment"
                break
    with_parties = [p for p in _parties_in(nxt) if p in parties] if nxt else []
    if nxt and re.search(r'dispatch', nxt, re.IGNORECASE) and "Telamon" in parties:
        _add(with_parties, "Telamon")
    owner = assignee + (" (with {})".format(", ".join(with_parties)) if with_parties else "")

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
    where = ", ".join(x for x in (title["lata"], title["location"]) if x)
    lines.append("    What's broken : {}{}".format(
        title["issue"] or "(not stated)", "  ({})".format(where) if where else ""))
    dev = ", ".join(hosts) if hosts else "not named in the ticket"
    extra = []
    if ips:
        extra.append(", ".join(ips))
    if slots:
        extra.append("slot/DS1 " + ", ".join(slots))
    lines.append("    Device        : {}{}".format(
        dev, "  [{}]".format("; ".join(extra)) if extra else ""))
    gists = [g for g in (_first_line(c.get("body", ""), 2000, skip_noise=True)
                         for c in comments) if g]
    if gists:
        first = _mmddyy(comments[0].get("created", ""))
        lines.append("    Done so far   : {} update(s) since {}".format(len(comments), first))
        for g in gists[-5:]:
            lines += _wrap("                    - ", g)
    else:
        lines.append("    Done so far   : nothing logged in comments yet")
    if is_done:
        lines.append("    Next / owner  : none -- ticket is {}".format(status))
    else:
        lines += _wrap("    Next / owner  : ", "{}  --  owner: {}".format(
            nxt or "not stated (see latest note below)", owner))
    lines.append("")

    # E -- Escalation
    lines.append("  ESCALATION:")
    stale = (not is_done and age is not None and age >= 3)
    lines.append("    Ticket: {} [{}]{}".format(
        status, cat, "  -- no update in {}d".format(age) if stale else ""))
    esc_rows = [(n, r) for n, r in parties.items()
                if r["tickets"] or (r["esc"] and n not in _GENERIC)]
    if esc_rows:
        for n, r in esc_rows:
            lvl = ("{} ({})".format(r["esc"][0], r["esc"][1]) if r["esc"]
                   else "no escalation noted")
            lines += _wrap("    {:<13} ".format(n), "{}  --  {}".format(
                ", ".join(r["tickets"]) or "(no tkt# in notes)", lvl))
    else:
        lines.append("    No external ticket or escalation noted in the ticket.")
    if internal:
        lines.append("    Internal teams engaged:")
        for t, d in internal.items():
            lines.append("      {:<18} (noted {})".format(t, d))
    else:
        lines.append("    Internal teams engaged: none noted")
    if shipments:
        lines.append("    Shipping:")
        for carrier, num, when in shipments:
            lines.append("      {:<18} {}   (noted {})".format(carrier, num, when))
    else:
        lines.append("    Shipping: no carrier / tracking number noted")
    refs = [t for t in loose["tickets"] if _INTERNAL_REF.match(t)]
    if refs:
        lines.append("    Internal refs: {}".format(", ".join(refs)))
    lines.append("")

    # A -- Actions
    lines.append("  ACTIONS (latest {} of {} comment(s)):".format(
        min(6, len(comments)), len(comments)))
    if comments:
        for c in list(reversed(comments))[:6]:
            lines += _wrap("    {}  {:<18}  ".format(
                _mmddyy(c.get("created", "")),
                (c.get("author", "?") or "?")[:18]),
                _first_line(c.get("body", ""), 2000) or "(no text -- attachment only)")
    else:
        lines.append("    (no comments)")
    lines.append("")

    # R -- Referrals
    lines.append("  REFERRALS:")
    if parties:
        order = sorted(parties.items(),
                       key=lambda kv: (kv[1]["last"] or ""), reverse=True)
        bare = []
        for n, r in order:
            dflt = _PARTY_DEFAULTS.get(n, {})
            rows = [
                ("Contact", ", ".join(r["contacts"]
                                      + ([dflt["contact"]] if dflt.get("contact") else []))),
                ("Phone",   ", ".join(r["phones"]) or dflt.get("phone", "")),
                ("Email",   ", ".join(r["emails"])),
                ("Ticket#", ", ".join(r["tickets"])),
                ("Thread",  " || ".join(r["threads"])),
            ]
            rows = [(k, v) for k, v in rows if v]
            last = _mmddyy(r["last"]) if r["last"] else "description only"
            if not rows:
                bare.append("{} ({})".format(n, last))
                continue
            lines.append("    {}  (last mentioned {})".format(n, last))
            for k, v in rows:
                lines += _wrap("        {:<8}: ".format(k), v)
        if bare:
            lines.append("    Also mentioned (no contact details in the notes):")
            lines += _wrap("        ", ", ".join(bare))
    else:
        lines.append("    None detected.")
    left = [("Ticket#", [t for t in loose["tickets"] if not _INTERNAL_REF.match(t)]),
            ("Phone", loose["phones"]), ("Email", loose["emails"]),
            ("Thread", loose["threads"])]
    if any(v for _, v in left):
        lines.append("    Not tied to a party:")
        for label, vals in left:
            if vals:
                lines.append("        {:<8}: {}".format(label, ", ".join(vals)))
    lines.append("")

    # N -- Next action
    lines.append("  NEXT ACTION:")
    if is_done:
        lines.append("    Resolved/closed ({}) -- no action.".format(status))
    else:
        if nxt:
            lines += _wrap("    ", "{}   (from {})".format(nxt, nxt_src))
        else:
            lines.append("    Not stated in the ticket title or the latest comment.")
        lines.append("    Owner: {}".format(owner))
        if newest:
            lines += _wrap("    Latest note ({}, {}): ".format(
                _mmddyy(newest.get("created", "")), newest.get("author", "?")),
                _first_line(newest.get("body", ""), 2000, skip_noise=True)
                or _first_line(newest.get("body", ""), 2000))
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
_ISSUE_FIELDS = _FIELDS + ["description"]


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
    jira_ticket = ""
    if input("Add to JIRA? (y/n) [n]: ").strip().lower() in ("y", "yes"):
        jira_ticket = input("JIRA number (blank = {}): ".format(ticket or "required")
                            ).strip().upper() or ticket
    open_when_done = input("Open report when done? (y/n): ").strip().lower() == "y"
    return {"mode": mode, "ticket": ticket, "assignee": assignee,
            "jira_ticket": jira_ticket, "open_when_done": open_when_done}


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
        issue, err = jira_client.get_issue(key, fields=_ISSUE_FIELDS)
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

    # Optional JIRA post. The comment is ONLY the one-line intro; all digest
    # data lives in the collapsed panel (and the attached .txt) so the ticket
    # thread stays short (pcapps, 2026-12-04).
    jira_ticket = (params.get("jira_ticket") or "").strip().upper()
    if jira_ticket:
        progress("\n[JIRA] Posting to {} ...".format(jira_ticket))
        if mode == "ticket":
            intro = "SEARN digest of {}, run {}.".format(keys[0], stamp)
            title = "SEARN -- {}".format(keys[0])
        else:
            intro = "SEARN digest ({}; {} ticket(s)), run {}.".format(
                mode.replace("_", " "), len(keys), stamp)
            title = "SEARN -- {} ticket(s)".format(len(keys))
        ok, msg = jira_client.post_report(
            jira_ticket, intro, title, "\n".join(out_lines),
            attach_path=out_path)
        progress("[JIRA] {}".format(msg) if ok else "[JIRA] FAILED: {}".format(msg))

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

    # ---- the real NOE-5764 shape (2026-12-04) ----
    issue = {"key": "NOE-5764", "fields": {
        "summary": "L326 | Toledo, OH | ts3 Card Alarm | Card Replacement. "
                   "Replacement Part Delivered. Pending Dispatch Scheduled @ 12/4 - 0900AM",
        "description": "Hostname: TOLDOH21326\nCard-Ctrl-Fail on ts3 mse1-32",
        "status": {"name": "In Progress", "statusCategory": {"name": "In Progress"}},
        "assignee": {"displayName": "Phillip Capps"},
        "priority": {"name": "Minor"}, "updated": "2026-12-04T09:00:00.000-0700"}}
    comments = [
        {"author": "Phillip Capps", "created": "2026-12-01T08:00:00.000-0700",
         "body": "pcapps@TOLDOH21326> show chassis status\nslot ts3 failed"},
        {"author": "Phillip Capps", "created": "2026-12-01T09:00:00.000-0700",
         "body": "Nothing is built to ts3 at this time. Mr. Barlow has requested a Ribbon "
                 "request to push for RMA vs card reset. Opening case 260112345 with Ribbon."},
        {"author": "Phillip Capps", "created": "2026-12-01T10:00:00.000-0700",
         "body": "Telamon ticket: ##RE-200000044##"},
        {"author": "Phillip Capps", "created": "2026-12-02T10:00:00.000-0700",
         "body": "Ribbon RMA status shows pending return. Added note to RMA confirming "
                 "replacement part will be shipped first."},
        {"author": "Phillip Capps", "created": "2026-12-04T08:00:00.000-0700",
         "body": "Replacement has been delivered."},
    ]
    blob = "\n".join(build_searn(issue, comments))
    chk("has all five sections",
        all(s in blob for s in ("SUMMARY:", "ESCALATION:", "ACTIONS", "REFERRALS:", "NEXT ACTION:")),
        True)
    t = parse_title(issue["fields"]["summary"])
    chk("title issue", t["issue"], "ts3 Card Alarm")
    chk("title location", t["location"], "Toledo, OH")
    chk("next step comes from the title, not an old comment",
        next_from_status(t["status"]), "Pending Dispatch Scheduled @ 12/4 - 0900AM")
    chk("stale 12/02 'pending return' is NOT the next action",
        "pending return" in blob.split("NEXT ACTION:")[1].split("Latest note")[0], False)
    chk("latest note is the newest comment",
        "Latest note (12/04/26, Phillip Capps): Replacement has been delivered." in blob, True)
    chk("owner names Telamon for a dispatch", "Owner: Phillip Capps (with Telamon)" in blob, True)
    chk("device found", "TOLDOH21326" in blob.split("Device")[1].split("\n")[0], True)
    p, internal, loose = collect_referrals(issue["fields"]["description"], comments)
    chk("Telamon ticket captured", p["Telamon"]["tickets"], ["RE-200000044"])
    chk("Ribbon case captured", p["Ribbon"]["tickets"], ["260112345"])
    chk("internal Management engaged", "Management" in internal, True)

    # ---- clean-ups from the NOE-5397 live run (2026-12-04) ----
    chk("bare label line pulls in the next line",
        _first_line("Current status:\nZayo still investigating"),
        "Current status: Zayo still investigating")
    chk("tool posts are not 'done so far'",
        _first_line("[ OK ] LDP 10.1.1.1:0 Operational -- up 22h\nreal note", skip_noise=True),
        "real note")
    t5 = parse_title("L340 | Detroit, MI | JFK | Chronic UNI Escalation, Multiple Fixes "
                     "Deployed by Zayo, Monitoring @ 12/4 - 0905AM")
    chk("hub tag is not 'what's broken'", t5["issue"], "Chronic UNI Escalation  [JFK]")
    chk("glued ticket text dropped",
        _tickets_in("Zayo ckt TTN-0010438305CUSTOMER tkt TTN-0010438305"), ["TTN-0010438305"])
    p5, _, loose5 = collect_referrals("", [
        {"created": "2026-11-25T10:00:00.000-0700", "author": "P",
         "body": "ticket TTN-0010429412 updated\npcapps@ces01.jfk1> show ldp session\n"
                 "cc noc@bandwidth.com and dalton.caffey@zayo.com (918-921-6153\n"
                 "Peerless Facing Customer Circuit Data Showing errors\n"
                 "Zayo NCC Escalation Manager 866.236.2824"}])
    chk("TTN- belongs to Zayo wherever it appears", p5["Zayo"]["tickets"], ["TTN-0010429412"])
    chk("nothing left unattributed", loose5["tickets"], [])
    chk("vendor email kept, our own and CLI prompts dropped",
        p5["Zayo"]["emails"], ["dalton.caffey@zayo.com"])
    chk("unbalanced paren stripped from phone", "918-921-6153" in p5["Zayo"]["phones"], True)
    chk("non-names are not contacts", p5.get("Peerless", {}).get("contacts", []), [])
    b5 = "\n".join(build_searn(
        {"key": "NOE-1", "fields": {"summary": "L340 | Detroit, MI | JFK | Monitoring",
         "status": {"name": "In Progress", "statusCategory": {"name": "In Progress"}},
         "assignee": {"displayName": "P"}, "priority": {"name": "Low"},
         "updated": "2026-12-04T09:00:00.000-0700"}},
        [{"created": "2026-11-25T10:00:00.000-0700", "author": "P",
          "body": "Cisco and Telamon looped in. Zayo ticket TTN-0010429412."}]))
    ref5 = b5.split("REFERRALS:")[1].split("NEXT ACTION:")[0]
    chk("no blank '-' fields in referrals", ": -" in ref5, False)
    chk("parties with no details collapse to one line",
        "Also mentioned (no contact details" in ref5 and "Cisco" in ref5, True)
    p6, int6, _ = collect_referrals("", [
        {"created": "2026-11-25T10:00:00.000-0700", "author": "P",
         "body": "Escalated Zayo ticket TTN-0010429412 to 2nd level.\n"
                 "Thread: Escalation request - Zayo ckt TTN-0010438305\n"
                 "Cisco TAC not needed."}])
    chk("specific level survives a later bare 'escalation' mention",
        p6["Zayo"]["esc"][0].lower(), "2nd level")
    chk("a vendor's TAC is not our internal TAC", "TAC" in int6, False)

    # wrap, not truncate
    long_c = [{"author": "P", "created": "2026-12-01T09:00:00.000-0700",
               "body": "word " * 60 + "ENDMARK"}]
    lb = "\n".join(build_searn(issue, long_c))
    chk("long notes wrap (nothing cut off)", "ENDMARK" in lb and "..." not in lb.split("ACTIONS")[1], True)
    chk("no line over the wrap width (+title lines)",
        max(len(l) for l in lb.split("ACTIONS")[1].splitlines()) <= WRAP, True)
    # shipping
    ship = find_shipments("", [
        {"created": "2026-12-03T10:00:00.000-0700",
         "body": "Ribbon shipped replacement via FedEx. Tracking: 7712 3456 7890"},
        {"created": "2026-12-03T11:00:00.000-0700", "body": "Call me at 740-602-0033"}])
    chk("FedEx tracking captured", ship, [("FedEx", "771234567890", "12/03/26")])
    chk("tracking number is not a party ticket",
        collect_referrals("", [{"created": "2026-12-03T10:00:00.000-0700",
            "body": "Ribbon case shipped via FedEx tracking 771234567890"}])[0]["Ribbon"]["tickets"], [])
    chk("Ribbon is reached via the portal, not phone",
        "ribbon-support-portal" in blob and "n/a -- portal only" in blob, True)

    # ---- the NOE-2723 shape: IXC ticket, contact, phone, thread, escalation ----
    c2 = [
        {"author": "R", "created": "2025-10-16T11:06:00.000-0600",
         "body": "Email sent to Zayo to confirm Circuit Size/MTU configuration.\n\n"
                 "“MDLDTXMU | ETYX/396658//ZYO - Configuration Validation | Midland, TX | NOE-2723”"},
        {"author": "R", "created": "2025-10-20T12:34:00.000-0600",
         "body": "Zayo opened ticket to investigate TTN-0009141917"},
        {"author": "R", "created": "2025-10-31T06:08:00.000-0600",
         "body": "Rachel Davis (Zayo) is working Change order. Rachel Davis - (573) 259-1507"},
        {"author": "R", "created": "2025-11-04T07:47:00.000-0700",
         "body": "Zayo ticket escalated to 2nd level. Engaged IPEng for review."},
        {"author": "C", "created": "2026-01-07T14:18:00.000-0700",
         "body": "Ran emergency change CHG0113163 to lower MTU to 1500"},
    ]
    p2, int2, loose2 = collect_referrals("", c2)
    z = p2["Zayo"]
    chk("IXC ticket number", z["tickets"], ["TTN-0009141917"])
    chk("IXC contact name", "Rachel Davis" in z["contacts"], True)
    chk("IXC phone", z["phones"], ["(573) 259-1507"])
    chk("IXC email thread", len(z["threads"]) == 1 and "Configuration Validation" in z["threads"][0], True)
    chk("IXC escalation level", z["esc"][0].lower(), "2nd level")
    chk("internal team engaged", "IP Engineering" in int2, True)
    chk("CHG is an internal ref, not a party ticket", "CHG0113163" in loose2["tickets"], True)
    chk("own Jira key is not a vendor ticket", any("NOE-2723" == x for x in z["tickets"]), False)

    # Done ticket -> no escalation / no next action.
    done = {"key": "NOE-1", "fields": {"summary": "x",
            "status": {"name": "Closed", "statusCategory": {"name": "Done"}},
            "assignee": {"displayName": "Y"}, "priority": {"name": "Low"},
            "updated": "2026-11-01T00:00:00.000-0600"}}
    chk("done ticket -> no action", "no action." in "\n".join(build_searn(done, [])), True)

    chk("in-progress JQL", build_jql("assigned_inprogress", ""),
        'assignee = currentUser() AND statusCategory = "In Progress" ORDER BY updated DESC')
    chk("all-open JQL with assignee", build_jql("assigned_all", "jdoe@bandwidth.com"),
        'assignee = "jdoe@bandwidth.com" AND statusCategory != Done ORDER BY updated DESC')
    adf = {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "World"}]}]}
    chk("ADF flattens to text", jira_client.adf_to_text(adf).split(), ["Hello", "World"])

    print()
    if fails:
        print("FAILED:")
        for x in fails:
            print("  " + x)
        return False
    print("All searn self-tests passed.")
    return True


if __name__ == "__main__":
    import sys
    if "--self-test" in sys.argv:
        sys.exit(0 if self_test() else 1)
    run(collect_inputs())
