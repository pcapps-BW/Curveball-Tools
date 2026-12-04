"""Running tools from the separate Curveball Tools toolkit against a device picked in this window (no Tk in here).

How it works, and what it deliberately does NOT do:
  * The Curveball-Tools folder is only ever READ (and never imported by this program): tools are found by reading
    each file's TOOL_INFO with ast, and run in a separate Python process (curveball_runner.py) that calls the
    tool's own run(params). Nothing is copied from that code, and nothing is written into that folder.
  * The login is typed in every time and goes to the tool through a pipe (stdin), never the command line, the
    environment, a file or the log. Nothing is saved.
  * Only tools in RUNNABLE can be started from here; every other tool is listed but grayed out.
"""
from __future__ import annotations

import ast
import glob
import ipaddress
import itertools
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field

import pinger
import settings
from messages import ToolEnded, ToolLine

log = logging.getLogger("audit_gui.curveball")

RUNNER = os.path.join(settings.APP_DIR, "curveball_runner.py")
REPORT_MARK = "@@REPORT@@ "           # the runner prints these; the same text is in curveball_runner.py (a test checks)
NO_REPORT_MARK = "@@NO_REPORT@@"
AUTH_MARK = "@@AUTH_FAILED@@ "

# Tools that can be started from here (module file name, without .py). Each takes the 1250 IP and a login; three need more:
# DS1_PMS asks for the DS1s, AUTOTESTER asks for the DS1s and a second (GSX) login, SOR_COLLECT asks for the GSX login
# only (it collects every DS1 the 1250 reports).
# Everything else found in the folder is shown grayed out. Add the next tool here once its inputs are handled.
RUNNABLE = ("site_sweep", "npt1250_discovery", "fiber_util", "ospf_events", "health_check",
            "ds1_pms", "autotester_standalone", "sor_collect")
DS1_PMS = "ds1_pms"
AUTOTESTER = "autotester_standalone"
SOR_COLLECT = "sor_collect"
DS1_PM_SLOTS = ("ts1", "ts3", "ts6", "ts8")      # the slots DS1 PMs accepts (same rule as the tool itself)
DS1_CHANNELS = (1, 28)                           # a 1250 card carries 28 DS1s
DS1_PER_CARD = 28
JIRA_TOOLS = ("site_sweep", "npt1250_discovery", "fiber_util", "ospf_events", "health_check", "ds1_pms",
              AUTOTESTER)                              # the tools that post their report to a JIRA ticket when given one
_TICKET_RE = re.compile(r"^NOE-\d{4}$")                # the same ticket form the tools accept


def valid_ticket(ticket: str) -> bool:
    return bool(_TICKET_RE.match((ticket or "").strip().upper()))


_TICKET_TYPING = re.compile(r"^(N|NO|NOE|NOE-\d{0,3})$")    # a ticket that is not finished yet, still being typed


def ticket_problem(ticket: str) -> str:
    """'' if the ticket is empty, valid, or still being typed (NOE-12...); else what is wrong with it."""
    t = (ticket or "").strip().upper()
    if not t or valid_ticket(t) or _TICKET_TYPING.match(t):
        return ""
    return "The ticket must look like NOE-1234."
RUNS_ON_MODEL = "NPT-1250"            # these tools log in to a 1250; a CES NPT-1800 is not one
MIN_PARAMIKO, MAX_PARAMIKO = (3, 5), (5, 0)     # requirements.txt: paramiko>=3.5,<5 (5.x drops what the MUX needs)
_ids = itertools.count(1)


# ---------------------------------------------------------------- DS1 entry (same rules as the tools' own prompts)
_DS1_ENTRY = re.compile(r"^(?:ds1-)?ts(\d{1,2})/(\d{1,2})$")
_CARD_ENTRY = re.compile(r"^ts(\d{1,2})$")


def parse_ds1(kind: str, text: str) -> tuple[list[str], str]:
    """Turn what was typed into the DS1 list the tool takes: (list, '') or ([], what is wrong).
    Same entry rules as the tools' own prompts: ',' or '&' between entries, case does not matter.
      kind 'pm'         DS1 PMs: tsX/Y only, slot ts1/ts3/ts6/ts8, channel 1-28, no duplicates -> ['ds1-ts1/21', ...]
      kind 'autotester' Autotester: tsX/Y, or a bare card (ts1 = ts1/1 .. ts1/28); repeats are dropped -> ['ts1/21', ...]"""
    entries = [e.strip().lower() for e in re.split(r"[,&]", text or "") if e.strip()]
    if not entries:
        return [], "Enter at least one DS1, e.g. ts1/21"
    out: list[str] = []
    for e in entries:
        card = _CARD_ENTRY.match(e) if kind == "autotester" else None
        if card:
            for ch in range(1, DS1_PER_CARD + 1):
                ds1 = f"ts{int(card.group(1))}/{ch}"
                if ds1 not in out:
                    out.append(ds1)
            continue
        m = _DS1_ENTRY.match(e)
        if not m or (kind == "autotester" and e.startswith("ds1-")):
            hint = "tsX/Y, e.g. ts1/21" + (" (or a whole card, e.g. ts1)" if kind == "autotester" else "")
            return [], f"Not a DS1: '{e}' (expected {hint})"
        slot, ch = ("ts" + m.group(1)) if kind == "pm" else f"ts{int(m.group(1))}", int(m.group(2))   # PMs: slot as typed
        if kind == "pm":
            if slot not in DS1_PM_SLOTS:
                return [], f"Invalid slot '{slot}' in '{e}' (valid: {', '.join(DS1_PM_SLOTS)})"
            if not DS1_CHANNELS[0] <= ch <= DS1_CHANNELS[1]:
                return [], f"Channel {ch} out of range in '{e}' (valid: {DS1_CHANNELS[0]}-{DS1_CHANNELS[1]})"
        ds1 = f"ds1-{slot}/{ch}" if kind == "pm" else f"{slot}/{ch}"
        if ds1 in out:
            if kind == "pm":
                return [], f"Duplicate channel: '{e}'"
            continue
        out.append(ds1)
    return out, ""


def build_params(module: str, ip: str, username: str, password: str, ds1_list=None,
                 gsx_user: str = "", gsx_password: str = "", jira_ticket: str = "") -> dict:
    """The dict a tool's run() takes. A JIRA ticket is passed only to the tools that post to one (the tool posts its own
    report at the end, with the Jira login it has saved); nothing goes to Slack and no file is opened (the window offers
    a button)."""
    ticket = jira_ticket.strip().upper() if jira_ticket and module in JIRA_TOOLS else None
    if module == AUTOTESTER:
        return {"ip_1250": ip, "ds1_list": list(ds1_list or []), "infra_user": username, "infra_pass": password,
                "gsx_user": gsx_user, "gsx_pass": gsx_password, "jira_ticket": ticket, "open_when_done": False,
                "slack_webhook": None}
    params = {"ip_1250": ip, "username": username, "password": password, "jira_ticket": ticket, "open_when_done": False}
    if module == SOR_COLLECT:                        # the tool names the GSX password gsx_pass; it collects every DS1 itself
        params.update(gsx_user=gsx_user, gsx_pass=gsx_password)
    if module == DS1_PMS:
        params["ds1_list"] = list(ds1_list or [])
    return params


# ---------------------------------------------------------------- finding the tools
@dataclass(frozen=True)
class Tool:
    module: str
    name: str
    ran_from: str
    desc: str
    requires: str
    order: int

    @property
    def runnable(self) -> bool:
        return self.module in RUNNABLE

    @property
    def ds1_kind(self) -> str:
        """'' = the tool needs no DS1s, else which entry rules apply ('pm' = DS1 PMs, 'autotester')."""
        return {DS1_PMS: "pm", AUTOTESTER: "autotester"}.get(self.module, "")

    @property
    def supports_jira(self) -> bool:
        """Can this tool post its report to a JIRA ticket?"""
        return self.module in JIRA_TOOLS

    @property
    def needs_gsx(self) -> bool:
        """Does the tool need a second (GSX) login?"""
        return self.module in (AUTOTESTER, SOR_COLLECT)

    def fits(self, model: str) -> bool:
        """Can this tool be started on a device of this model?"""
        return self.runnable and (model or "").strip().upper() == RUNS_ON_MODEL


def _const(node):
    """The value of a literal in a TOOL_INFO dict: strings (also joined with +), numbers and nested dicts only."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _const(node.left), _const(node.right)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
    if isinstance(node, ast.Dict):
        return {_const(k): _const(v) for k, v in zip(node.keys, node.values) if k is not None}
    raise ValueError("not a literal")


def discover_tools(tools_dir: str) -> list[Tool]:
    """Every top-level .py file in the folder that declares TOOL_INFO, in alphabetical order by name.
    A file that cannot be read or parsed is skipped, never fatal."""
    found = []
    for path in sorted(glob.glob(os.path.join(tools_dir, "*.py"))):
        module = os.path.splitext(os.path.basename(path))[0]
        if module == "launcher":
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            if "TOOL_INFO" not in text:
                continue
            tree = ast.parse(text)
        except (OSError, SyntaxError, ValueError):
            continue
        for node in tree.body:
            if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "TOOL_INFO" for t in node.targets)
                    and isinstance(node.value, ast.Dict)):
                try:
                    info = _const(node.value)
                except (ValueError, TypeError):
                    break
                order = info.get("order")
                found.append(Tool(module=module, name=str(info.get("name") or module),
                                  ran_from=str(info.get("ran_from") or ""),
                                  desc=str(info.get("desc") or info.get("description") or ""),
                                  requires=str(info.get("requires") or ""),
                                  order=order if isinstance(order, int) and not isinstance(order, bool) else 999))
                break
    found.sort(key=lambda t: (t.name.lower(), t.module))
    return found


def read_version(tools_dir: str) -> str:
    """APP_VERSION from the toolkit's app.py ('v2.67'), '' if it cannot be read."""
    try:
        with open(os.path.join(tools_dir, "app.py"), encoding="utf-8", errors="ignore") as fh:
            m = re.search(r'^APP_VERSION\s*=\s*["\']([^"\']+)["\']', fh.read(), re.M)
        return m.group(1) if m else ""
    except OSError:
        return ""


# ---------------------------------------------------------------- Python and its packages
def find_python(configured: str = "") -> list[str] | None:
    """The command that starts the Python the tools need: config 'curveball_python', else the first python or py on the
    PATH (what Start Curveball Tools.bat uses), else the python.exe next to the one running this window."""
    if configured:
        exe = shutil.which(configured) or (configured if os.path.isfile(configured) else None)
        return [exe] if exe else None
    for name in ("python", "py"):
        exe = shutil.which(name)
        if exe:
            return [exe] if name == "python" else [exe, "-3"]
    sibling = os.path.join(os.path.dirname(sys.executable), "python.exe" if os.name == "nt" else "python3")
    return [sibling] if os.path.isfile(sibling) else None


_ENV_CODE = (
    "import json,sys\n"
    "out={'python':sys.version.split()[0],'exe':sys.executable}\n"
    "for m in ('paramiko','requests'):\n"
    "    try:\n"
    "        mod=__import__(m); out[m]=str(getattr(mod,'__version__','?'))\n"
    "    except Exception as e:\n"
    "        out[m]=None; out[m+'_error']=type(e).__name__\n"
    "print('@@ENV@@'+json.dumps(out))\n")


def vtuple(text: str) -> tuple:
    """'3.5.1' -> (3, 5, 1); anything unreadable -> ()."""
    parts = re.findall(r"\d+", (text or "").split("+")[0])
    return tuple(int(p) for p in parts[:3])


@dataclass
class EnvInfo:
    python: str = ""                  # version of the Python that will run the tools
    exe: str = ""
    paramiko: str = ""
    requests: str = ""
    problems: list[str] = field(default_factory=list)   # the tools cannot run
    warnings: list[str] = field(default_factory=list)   # they run, but some hops may fail


def check_env(python_cmd: list[str], timeout: int = 40) -> EnvInfo:
    """Ask that Python which versions of paramiko and requests it has, and judge them against requirements.txt."""
    info = EnvInfo()
    try:
        proc = subprocess.run([*python_cmd, "-c", _ENV_CODE], capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        info.problems.append(f"could not start Python ({type(e).__name__}: {e})")
        return info
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("@@ENV@@")), "")
    if proc.returncode != 0 or not line:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        info.problems.append("that Python did not run the check" + (f" ({tail[-1][:120]})" if tail else ""))
        return info
    try:
        data = json.loads(line[len("@@ENV@@"):])
    except ValueError:
        info.problems.append("that Python gave an unreadable answer")
        return info
    info.python, info.exe = data.get("python") or "", data.get("exe") or ""
    info.paramiko, info.requests = data.get("paramiko") or "", data.get("requests") or ""
    if not info.paramiko:
        info.problems.append("paramiko is not installed (run: python -m pip install -r requirements.txt in the "
                             "Curveball-Tools folder)")
    else:
        v = vtuple(info.paramiko)
        if v and v >= MAX_PARAMIKO:
            info.warnings.append(f"paramiko {info.paramiko} is too new: 5.x removed what the Cisco MUX needs, so the "
                                 f"MUX and GSX hops of the Autotester fail (needs below 5)")
        elif v and v < MIN_PARAMIKO:
            info.warnings.append(f"paramiko {info.paramiko} is older than the 3.5 the tools ask for")
    if not info.requests:
        info.problems.append("requests is not installed (run: python -m pip install -r requirements.txt in the "
                             "Curveball-Tools folder)")
    return info


# ---------------------------------------------------------------- overall state
@dataclass
class State:
    tools_dir: str
    exists: bool = False
    version: str = ""
    python_cmd: list[str] | None = None
    env: EnvInfo | None = None
    tools: list[Tool] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)       # why tools cannot be started right now

    @property
    def ready(self) -> bool:
        return self.exists and not self.problems

    def summary(self) -> str:
        if not self.exists:
            return f"Curveball Tools folder not found: {self.tools_dir}"
        if self.problems:
            return "Curveball Tools: " + "; ".join(self.problems)
        warn = f" - warning: {self.env.warnings[0]}" if self.env and self.env.warnings else ""
        return f"Curveball Tools {self.version or '(version unknown)'} ready{warn}"


def load_state(tools_dir: str | None = None, python: str | None = None) -> State:
    """Look at the folder and the Python (this runs a short Python process: call it from a background thread)."""
    tools_dir = tools_dir or settings.CURVEBALL_DIR
    state = State(tools_dir=tools_dir, exists=os.path.isdir(tools_dir))
    if not state.exists:
        return state
    state.version = read_version(tools_dir)
    state.tools = discover_tools(tools_dir)
    if not state.tools:
        state.problems.append("no tools were found in that folder")
    state.python_cmd = find_python(settings.CURVEBALL_PYTHON if python is None else python)
    if not state.python_cmd:
        state.problems.append("no Python was found (install Python, or set curveball_python in config.json)")
        return state
    state.env = check_env(state.python_cmd)
    state.problems.extend(state.env.problems)
    return state


def status_text(state: State | None) -> str:
    """Multi-line text for the status dialog and the setup check."""
    if state is None:
        return "Still checking the Curveball Tools - try again in a few seconds."
    lines = [f"Folder:   {state.tools_dir}"]
    if not state.exists:
        lines.append("          not found. Set curveball_tools_dir in config.json if it is somewhere else.")
        return "\n".join(lines)
    lines.append(f"Version:  {state.version or 'unknown'}")
    lines.append(f"Tools:    {len(state.tools)} found, {sum(1 for t in state.tools if t.runnable)} can be started from here")
    if state.env:
        lines.append(f"Python:   {state.env.python or '?'}  ({state.env.exe or ' '.join(state.python_cmd or [])})")
        lines.append(f"paramiko: {state.env.paramiko or 'NOT INSTALLED'}   requests: {state.env.requests or 'NOT INSTALLED'}")
    for p in state.problems:
        lines.append(f"PROBLEM:  {p}")
    for w in (state.env.warnings if state.env else []):
        lines.append(f"WARNING:  {w}")
    if state.ready:
        lines.append("Ready.")
    return "\n".join(lines)


# ---------------------------------------------------------------- running one tool
class ToolRun:
    """One running tool. Messages carry .id so the window can ignore anything from an older run."""

    def __init__(self, q: queue.Queue, state: State, tool: Tool, ip: str, username: str, password: str,
                 ds1_list=None, gsx_user: str = "", gsx_password: str = "", jira_ticket: str = "") -> None:
        if not state.ready or not state.python_cmd:
            raise ValueError("The Curveball Tools are not ready: " + (state.summary() if state else "not checked yet"))
        if not tool.runnable:
            raise ValueError(f"{tool.name} cannot be started from here yet")
        try:
            self.ip = str(ipaddress.IPv4Address((ip or "").strip()))
        except ValueError:
            raise ValueError(f"'{ip}' is not a valid IPv4 address") from None
        if not username.strip() or not password or "\n" in username or "\n" in password:
            raise ValueError("Enter both the username and the password")
        if tool.ds1_kind:
            ds1_list = list(ds1_list or [])
            again, err = parse_ds1(tool.ds1_kind, ",".join(ds1_list)) if ds1_list else ([], "Enter at least one DS1")
            if err or again != ds1_list:                 # only what parse_ds1 hands out is accepted
                raise ValueError(err or "The DS1 list is not in the form this tool takes")
        if tool.needs_gsx and (not gsx_user.strip() or not gsx_password or "\n" in gsx_user or "\n" in gsx_password):
            raise ValueError("Enter both the GSX username and the GSX password")
        if jira_ticket and tool.supports_jira and not valid_ticket(jira_ticket):
            raise ValueError("The JIRA ticket must look like NOE-1234")
        self._jira = jira_ticket.strip().upper() if jira_ticket and tool.supports_jira else ""
        self.id = next(_ids)
        self.q, self.tool, self.state = q, tool, state
        self.report = ""
        self.auth_failed = False
        self.no_report = False
        self._proc: subprocess.Popen | None = None
        self._stopped = threading.Event()
        # kept only until start() has handed them over; never stored on the object, logged, or put in the command line
        self._login = (username.strip(), password)
        self._ds1 = ds1_list
        self._gsx = (gsx_user.strip(), gsx_password) if tool.needs_gsx else ("", "")

    def command(self) -> list[str]:
        return [*self.state.python_cmd, "-u", RUNNER, self.state.tools_dir, self.tool.module]

    def start(self) -> None:
        """Raises OSError if Python can't be started."""
        username, password = self._login
        gsx_user, gsx_password = self._gsx
        self._login, self._gsx = None, None
        payload = json.dumps(build_params(self.tool.module, self.ip, username, password, self._ds1,
                                          gsx_user, gsx_password, self._jira)) + "\n"
        # never a password in the log
        log.info("Starting Curveball tool %s on %s as %s%s", self.tool.module, self.ip, username,
                 (f" ({len(self._ds1)} DS1)" if self._ds1 else "") + (f", JIRA {self._jira}" if self._jira else ""))
        self._proc = subprocess.Popen(
            self.command(), cwd=self.state.tools_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        pinger.bind_to_app(self._proc)
        try:
            self._proc.stdin.write(payload)
            self._proc.stdin.close()                 # after this the tool sees end-of-file if it ever asks for input
        except OSError:
            pass                                     # it already exited; its own output will say why
        secrets = tuple(s for s in (password, gsx_password) if len(s) >= 3)
        threading.Thread(target=self._read, args=(secrets,), daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()
        p = self._proc
        if p is not None and p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _read(self, secrets: tuple) -> None:
        proc = self._proc
        try:
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if line.startswith(REPORT_MARK):
                    self.report = line[len(REPORT_MARK):].strip()
                    continue
                if line == NO_REPORT_MARK:
                    self.no_report = True
                    continue
                if line.startswith(AUTH_MARK):
                    self.auth_failed = True
                    line = line[len(AUTH_MARK):]
                for secret in sorted(secrets, key=len, reverse=True):   # defense in depth: a password is never shown,
                    line = line.replace(secret, "********")              # even if a tool printed it
                self.q.put(ToolLine(self.id, line))
        except (OSError, ValueError):
            pass                                     # the pipe closed under us because stop() killed the tool
        finally:
            code = proc.wait()
            if self._stopped.is_set():
                reason = "stopped"
            elif self.auth_failed:
                reason = "the device rejected the login - try again"
            elif code != 0:
                reason = f"failed (exit code {code}) - see the output above"
            elif self.no_report:
                reason = "finished, but the tool did not produce a report - see the output above"
            else:
                reason = "finished"
            self.q.put(ToolEnded(self.id, code, self.report, reason))
