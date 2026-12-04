"""Where the Curveball Tools logins live between runs (no Tk in here, so it can be tested).

Two layers, both off the disk:
  * SessionLogins - kept in this window's memory only. The login you typed is offered again for the next run and is
    forgotten when the window closes or after IDLE_SECONDS with no tool run.
  * Windows Credential Manager (through the 'keyring' package) - only when you tick "Remember in Windows Credential
    Manager". It is the Windows account's own encrypted store: nothing is written to a file. The entries are this
    program's own (service 'netops_pool'); the Curveball Tools' entries are never written to.
A password is never written to a file, a log or a command line by anything in this module.

Also here: a read-only look at whether the Curveball Tools have a Jira email and API token saved, so the window can say
so before a run that posts to Jira (the tools read those themselves).
"""
from __future__ import annotations

import os
import time

SERVICE = "netops_pool"
KEYS = ("infra_user", "infra_pass", "gsx_user", "gsx_pass")
IDLE_SECONDS = 30 * 60
_CURVEBALL_SERVICE = "curveball"                    # where the Curveball Tools keep their Jira token (read only here)
_ok = None


def _keyring():
    try:
        import keyring
        return keyring
    except Exception:  # noqa: BLE001 - not installed (or broken): the Remember box is simply not offered
        return None


def available() -> bool:
    """Is there a working Credential Manager to use? (Checked once, with a throw-away entry.)"""
    global _ok
    if _ok is None:
        kr, _ok = _keyring(), False
        if kr is not None:
            try:
                kr.set_password(SERVICE, "_probe", "x")
                _ok = kr.get_password(SERVICE, "_probe") == "x"
                kr.delete_password(SERVICE, "_probe")
            except Exception:  # noqa: BLE001
                _ok = _ok if _ok else False
    return _ok


def load() -> dict:
    """What is saved in Credential Manager ({} if nothing, or no Credential Manager)."""
    kr = _keyring()
    if kr is None or not available():
        return {}
    out = {}
    for k in KEYS:
        try:
            v = kr.get_password(SERVICE, k)
        except Exception:  # noqa: BLE001
            v = None
        if v:
            out[k] = v
    return out


def save(logins: dict) -> bool:
    """Save these logins (only the known keys with a value) to Credential Manager. False if that is not possible."""
    kr = _keyring()
    if kr is None or not available():
        return False
    try:
        for k in KEYS:
            if logins.get(k):
                kr.set_password(SERVICE, k, logins[k])
    except Exception:  # noqa: BLE001
        return False
    return True


def forget() -> None:
    """Delete everything this program saved in Credential Manager."""
    kr = _keyring()
    if kr is None:
        return
    for k in KEYS:
        try:
            kr.delete_password(SERVICE, k)
        except Exception:  # noqa: BLE001 - nothing saved under that name: fine
            pass


class SessionLogins:
    """Logins held in memory for this session only. recall() returns {} once IDLE_SECONDS have passed since the last
    remember()/recall(), and forgets them."""

    def __init__(self, idle: float = IDLE_SECONDS, clock=time.monotonic):
        self._idle, self._clock = idle, clock
        self._data: dict = {}
        self._touched = 0.0

    def remember(self, logins: dict) -> None:
        self._data.update({k: v for k, v in logins.items() if k in KEYS and v})
        self._touched = self._clock()

    def recall(self) -> dict:
        if self._data and self._clock() - self._touched > self._idle:
            self.forget()
        if self._data:
            self._touched = self._clock()
        return dict(self._data)

    def forget(self) -> None:
        self._data = {}

    def expire(self) -> bool:
        """Wipe the logins now if they have been idle too long (called on a timer, so they do not just sit in memory
        until someone asks for them). True if it wiped them. Does not count as use."""
        if self._data and self._clock() - self._touched > self._idle:
            self.forget()
            return True
        return False


def curveball_jira_status(base_dir: str | None = None) -> tuple[str, str]:
    """('ok' | 'missing' | 'unknown', why). Do the Curveball Tools have a Jira email and API token saved? They read both
    themselves when a run posts to Jira: the email from autotester_config.txt in their output folder (C:\\Claude, or
    CURVEBALL_HOME), the token from Windows Credential Manager (or, in an old setup, that same file). Nothing is
    written, and the token is never read into this program's memory beyond a yes/no."""
    base = base_dir or os.environ.get("CURVEBALL_HOME") or (r"C:\Claude" if os.name == "nt" else "")
    path = os.path.join(base, "autotester_config.txt") if base else ""
    if not path or not os.path.isfile(path):
        return "unknown", "could not find the Curveball Tools' saved settings to check"
    email = token = ""
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip() == "JIRA_EMAIL":
                    email = val.strip()
                elif key.strip() == "JIRA_TOKEN":
                    token = val.strip()
    except OSError:
        return "unknown", "could not read the Curveball Tools' saved settings"
    kr = _keyring()
    if not token and kr is not None:
        try:
            token = kr.get_password(_CURVEBALL_SERVICE, "JIRA_TOKEN") or ""
        except Exception:  # noqa: BLE001
            return "unknown", "could not read Windows Credential Manager"
    if not token and kr is None:
        return "unknown", "could not check for the Jira API token (the keyring package is not installed)"
    missing = [n for n, v in (("email", email), ("API token", token)) if not v]
    if missing:
        return "missing", "the Curveball Tools have no saved Jira " + " or ".join(missing)
    return "ok", ""
