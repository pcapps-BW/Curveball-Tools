"""Messages that worker threads put on the GUI's queue. Named fields instead of positional tuples; the GUI maps
each type to a handler."""
from __future__ import annotations

from typing import NamedTuple

from results import AuditResult


class Synced(NamedTuple):          # pull finished, no audit requested: just the device list
    sync_info: dict | None
    inventory: AuditResult


class AuditDone(NamedTuple):
    result: AuditResult
    sync_info: dict | None
    pattern: str
    commit: str                    # commit that was on disk when the audit ran


class Canceled(NamedTuple):
    sync_info: dict | None
    inventory: AuditResult | None  # rescan if a pull happened before the cancel


class Failed(NamedTuple):
    message: str


class Exported(NamedTuple):
    paths: list[str]


class ExportFailed(NamedTuple):
    message: str


class NbProgress(NamedTuple):
    fetched: int
    total: int


class NbNote(NamedTuple):          # what the NetBox sync is waiting for right now (shown with an elapsed-time clock)
    text: str


class NbDone(NamedTuple):
    info: dict


class NbFailed(NamedTuple):
    message: str


NETBOX_MESSAGES = (NbProgress, NbNote, NbDone, NbFailed)  # these don't touch the audit/pull busy lock


class PingLine(NamedTuple):        # one line of ping output, with the running totals
    session: int
    text: str
    failed: bool
    summary: str


class PingEnded(NamedTuple):
    session: int
    summary: str
    reason: str


class ToolLine(NamedTuple):        # one line of output from a Curveball tool
    session: int
    text: str


class ToolEnded(NamedTuple):
    session: int
    code: int | None
    report: str                    # path of the report file the tool wrote ('' if none)
    reason: str


class CbReady(NamedTuple):         # result of checking the Curveball Tools folder / Python packages
    state: object                  # curveball.State


BACKGROUND_MESSAGES = NETBOX_MESSAGES + (PingLine, PingEnded, ToolLine, ToolEnded, CbReady)  # run alongside audits: never release the audit lock
