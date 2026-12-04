"""Checks that this machine is ready to run the Netops Device and Config Pool tool. Opens no window; safe to run any time.
Run it with Check_Setup.bat (double-click) or:  python app\\check_setup.py"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

problems = 0


REQUIRED_FILES = ["audit_core.py", "check_setup.py", "compare_core.py", "compare_view.py", "config_viewer.py",
                  "credstore.py", "curveball.py", "curveball_login.py", "curveball_runner.py",
                  "export.py", "gitsync.py", "instance_lock.py", "launch_gui.py", "layout.py", "messages.py",
                  "modal.py", "netbox_login.py", "netbox_sync.py", "netops_pool_gui.py", "parse.py", "pinger.py",
                  "results.py", "settings.py", "theme.py", "tooltip.py", "workers.py"]


def report(level: str, text: str, fix: str = "") -> None:
    global problems
    if level == "FAIL":
        problems += 1
    print(f"  [{level:<4}] {text}")
    if fix:
        print(f"         -> {fix}")


def run(args: list[str], timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def main() -> int:
    try:
        from settings import VERSION, VERSION_NAME
    except Exception:  # noqa: BLE001 - a broken settings file is reported further down
        VERSION, VERSION_NAME = "?", ""
    print(f"\nNetops Device and Config Pool v{VERSION}{f' ({VERSION_NAME})' if VERSION_NAME else ''} - setup check\n")

    # Python
    v = sys.version_info
    if v >= (3, 9):
        report("OK", f"Python {v.major}.{v.minor}.{v.micro}")
    else:
        report("FAIL", f"Python {v.major}.{v.minor} is too old", "install Python 3.10 or newer from python.org")
    if sys.platform == "win32":
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if os.path.exists(pyw):
            report("OK", f"pythonw.exe found ({pyw}) - used by the launchers to start the app with no console window")
        else:
            report("FAIL", "pythonw.exe not found next to python.exe", "reinstall Python from python.org")
    else:
        report("WARN", "this tool is built for Windows (the launchers and 'open in Excel' use Windows features)")

    # ping (the Ping selected button)
    if shutil.which("ping"):
        report("OK", "ping is available (Ping selected button)")
    else:
        report("WARN", "ping was not found - the Ping selected button will not work")

    # tkinter (the window)
    try:
        import tkinter
        report("OK", f"tkinter {tkinter.TkVersion} (the window toolkit)")
    except ImportError:
        report("FAIL", "tkinter is missing", "re-run the Python installer, choose Modify, and tick 'tcl/tk and IDLE'")

    # openpyxl (Excel export)
    try:
        import openpyxl
        report("OK", f"openpyxl {openpyxl.__version__} (Excel export)")
    except ImportError:
        report("WARN", "openpyxl is missing - Export will write CSV files instead of one Excel file",
               "run:  python -m pip install openpyxl")

    # git
    git = shutil.which("git")
    if not git:
        report("FAIL", "git is not installed (or not on PATH)", "install Git for Windows from git-scm.com, then reopen this check")
    else:
        code, out = run(["git", "--version"])
        report("OK" if code == 0 else "FAIL", out or "git did not answer")
        code, out = run(["git", "credential-manager", "--version"])
        if code == 0:
            report("OK", f"Git Credential Manager {out.splitlines()[0] if out else ''} (handles the GitHub SSO sign-in)")
        else:
            report("WARN", "Git Credential Manager not found - the GitHub SSO sign-in may not work",
                   "reinstall Git for Windows and keep 'Git Credential Manager' ticked")

    # every program file present (a partly copied update would otherwise fail with an unhelpful error)
    here = os.path.dirname(os.path.abspath(__file__))
    missing = [m for m in REQUIRED_FILES if not os.path.exists(os.path.join(here, m))]
    if missing:
        report("FAIL", "program file(s) missing from the app folder: " + ", ".join(missing),
               "copy ALL the .py files from the latest zip or update into the app folder")
    else:
        report("OK", f"all {len(REQUIRED_FILES)} program files are present")

    # settings
    try:
        import settings
    except Exception as e:  # noqa: BLE001
        report("FAIL", f"could not load the tool's settings: {e}", "make sure all the .py files are in this folder")
        return finish()
    for problem in settings.CONFIG_PROBLEMS:
        report("FAIL", problem, "fix config.json (or delete it to use the defaults)")
    cfg_note = "config.json" if os.path.exists(settings.CONFIG_PATH) else "defaults (no config.json)"
    report("INFO", f"settings from {cfg_note}")
    report("INFO", f"repo folder : {settings.LOCAL_REPO_DIR}")
    report("INFO", f"export folder: {settings.OUTPUT_DIR}")

    # export folder writable
    try:
        os.makedirs(settings.OUTPUT_DIR, exist_ok=True)
        probe = os.path.join(settings.OUTPUT_DIR, ".audit_write_test")
        open(probe, "w").close()
        os.remove(probe)
        report("OK", "export folder is writable")
    except OSError as e:
        report("FAIL", f"cannot write to the export folder: {e}", "set output_dir in config.json to a folder you can write to")

    # repo
    if git:
        if os.path.isdir(os.path.join(settings.LOCAL_REPO_DIR, ".git")):
            code, branch = run(["git", "-C", settings.LOCAL_REPO_DIR, "rev-parse", "--abbrev-ref", "HEAD"], 30)
            if code == 0 and branch == settings.BRANCH:
                report("OK", f"local repo found, on branch '{branch}'")
            else:
                report("FAIL", f"local repo is on '{branch}', the tool needs '{settings.BRANCH}'",
                       f"in GitHub Desktop use Current Branch and pick '{settings.BRANCH}'")
        else:
            report("INFO", "no local repo yet - the first launch will clone it (a few minutes; sign in if asked)")
        print("\n  Checking GitHub access (a browser sign-in window may open)...")
        code, out = run(["git", "ls-remote", "--heads", settings.REPO_URL, settings.BRANCH], 180)
        if code == 0 and settings.BRANCH in out:
            report("OK", f"can reach {settings.REPO_URL} and branch '{settings.BRANCH}'")
        elif code == 0:
            report("FAIL", f"connected, but branch '{settings.BRANCH}' was not found", "check 'branch' in config.json")
        else:
            report("FAIL", f"cannot read the repo: {out.splitlines()[-1] if out else 'no answer'}",
                   "check VPN/network, sign in when prompted, and make sure you have access to the repo (SSO-authorized)")

    # Curveball Tools (optional: only needed for right-click > Curveball Tools)
    try:
        import curveball
        state = curveball.load_state()
    except Exception as e:  # noqa: BLE001
        report("WARN", f"could not check the Curveball Tools ({type(e).__name__}: {e})")
        state = None
    if state is not None and not state.exists:
        report("INFO", f"Curveball Tools folder not found ({state.tools_dir}) - only needed for right-click > Curveball Tools",
               "set curveball_tools_dir in config.json if it is somewhere else")
    elif state is not None:
        report("OK", f"Curveball Tools {state.version or '(version unknown)'} found: {len(state.tools)} tools, "
                     f"{sum(1 for t in state.tools if t.runnable)} can be started from the window")
        if state.env:
            report("INFO", f"Python for the tools: {state.env.python or '?'} ({state.env.exe}); paramiko "
                           f"{state.env.paramiko or 'missing'}, requests {state.env.requests or 'missing'}")
        for problem in state.problems:
            report("WARN", f"Curveball Tools cannot run: {problem}")
        for warning in (state.env.warnings if state.env else []):
            report("WARN", warning, "run in the Curveball-Tools folder:  python -m pip install -r requirements.txt")
    try:
        import credstore
        if credstore.available():
            report("OK", "keyring works: the 'Remember in Windows Credential Manager' box is available for tool logins")
        else:
            report("INFO", "keyring is not installed or has no working store: tool logins are kept for this session only",
                   "optional: python -m pip install keyring (then the Remember box appears)")
    except Exception as e:  # noqa: BLE001
        report("INFO", f"could not check keyring ({type(e).__name__})")
    return finish()


def finish() -> int:
    print()
    if problems:
        print(f"  {problems} problem(s) found - fix the [FAIL] lines above, then run this check again.\n")
    else:
        print("  All good - start the tool with Launch_Netops_Pool.vbs.\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
