"""Background jobs for the GUI, as plain functions with no Tk in them (so they can be tested without a window).
Each one reports back by putting a message from messages.py on the queue it is given."""
from __future__ import annotations

import logging
import os
import queue
import threading
import urllib.error
from datetime import datetime

import audit_core
import curveball
import export
import gitsync
import netbox_sync
import settings
from messages import (AuditDone, Canceled, CbReady, ExportFailed, Exported, Failed, NbDone, NbFailed, NbNote,
                      NbProgress, Synced)
from results import AuditResult

log = logging.getLogger("audit_gui.jobs")
LOG_HINT = f"(full details in {os.path.basename(settings.LOG_PATH)})"


def short_error(e: BaseException) -> str:
    """One line for the screen; a child-process traceback shows only its last line (the full text is logged)."""
    lines = str(e).strip().splitlines() or [repr(e)]
    return lines[-1] if lines[0].startswith("Traceback") else lines[0]


def do_sync(cancel: threading.Event) -> dict:
    """Pull from GitHub. If the pull fails (offline/auth) but a local clone exists, use it and say so."""
    try:
        status, commit = gitsync.sync_repo(cancel=cancel)
        return {"ok": True, "status": status, "commit": commit, "commit_time": gitsync.last_commit_time(),
                "synced_at": datetime.now(), "error": ""}
    except (gitsync.BranchMismatch, gitsync.GitCanceled):
        raise  # wrong branch is a setup problem - never audit the wrong branch silently
    except Exception as e:
        if not os.path.isdir(os.path.join(settings.LOCAL_REPO_DIR, ".git")):
            raise
        try:
            commit = gitsync.current_commit()
        except Exception:
            raise e
        log.warning("Pull failed, using cached configs: %s", e)
        msg = (str(e).splitlines() or ["unknown error"])[0][:150]
        return {"ok": False, "status": "pull failed", "commit": commit,
                "commit_time": gitsync.last_commit_time(), "synced_at": None, "error": msg}


def scan_after_pull(sync_info: dict | None) -> AuditResult | None:
    """If a pull happened before the cancel, the files changed - rescan devices so the tables match them."""
    if not sync_info:
        return None
    try:
        return audit_core.scan_devices(settings.LOCAL_REPO_DIR)
    except Exception:
        log.exception("Device scan after cancel failed")
        return None


def pull_and_audit(q: queue.Queue, cancel: threading.Event, sync: bool, pattern: str) -> None:
    """Optionally pull, then either list every device (no pattern) or run the audit."""
    sync_info = None
    try:
        sync_info = do_sync(cancel) if sync else None
        if cancel.is_set():
            q.put(Canceled(sync_info, scan_after_pull(sync_info)))
            return
        if not pattern:  # nothing to audit yet - just list every device
            q.put(Synced(sync_info, audit_core.scan_devices(settings.LOCAL_REPO_DIR)))
            return
        try:  # the commit on disk right now = the one this audit reads (also right when no pull was done)
            run_commit = gitsync.current_commit()
        except Exception:
            run_commit = sync_info["commit"] if sync_info else "?"
        result = audit_core.audit_folder_cancelable(settings.LOCAL_REPO_DIR, pattern, cancel)
        q.put(AuditDone(result, sync_info, pattern, run_commit))
    except (audit_core.AuditCanceled, gitsync.GitCanceled):
        q.put(Canceled(sync_info, scan_after_pull(sync_info)))
    except Exception as e:
        log.exception("Refresh/audit failed")
        q.put(Failed(f"{short_error(e)}  {LOG_HINT}"))


def netbox_sync_job(q: queue.Queue, url: str, token: str, names: list[str] | None = None,
                    cancel: threading.Event | None = None, ips: list | None = None, sites: list | None = None,
                    curveball: list | None = None) -> None:
    """names: the repo's BWUS/BWI device names (ask NetBox only about those); None = pull every device.
    cancel: set it to stop. After that this job says nothing more (the window has already moved on), even if a
    request that was in flight comes back later."""
    cancel = cancel or threading.Event()

    def say(msg):
        if not cancel.is_set():
            q.put(msg)
    try:
        info = netbox_sync.run_sync(url, token, progress=lambda n, total: say(NbProgress(n, total)), names=names,
                                    note=lambda text: say(NbNote(text)), cancel=cancel, ips=ips, sites=sites, curveball=curveball)
        say(NbDone(info))
    except netbox_sync.SyncCanceled:
        log.info("NetBox sync canceled")
    except urllib.error.HTTPError as e:
        hint = "check the token/permissions." if e.code in (401, 403) else "check the URL."
        say(NbFailed(f"NetBox returned HTTP {e.code} - {hint}"))
    except urllib.error.URLError as e:
        say(NbFailed(f"Could not reach NetBox: {e.reason}"))
    except Exception as e:
        log.exception("NetBox sync failed")
        say(NbFailed(f"{short_error(e)}  {LOG_HINT}"))


def export_job(q: queue.Queue, view: AuditResult, pattern: str, note: str) -> None:
    try:
        q.put(Exported(export.export_report(view, pattern, settings.OUTPUT_DIR, note)))
    except Exception as e:
        log.exception("Export failed")
        q.put(ExportFailed(f"{e}  {LOG_HINT}"))


def curveball_check_job(q: queue.Queue) -> None:
    """Look at the Curveball Tools folder and the Python it will use (a short child process, so not on the GUI thread)."""
    try:
        state = curveball.load_state()
    except Exception as e:  # noqa: BLE001 - the window must always get an answer
        log.exception("Curveball Tools check failed")
        state = curveball.State(tools_dir=settings.CURVEBALL_DIR, exists=True,
                                problems=[f"the check itself failed ({type(e).__name__}: {short_error(e)})"])
    q.put(CbReady(state))
