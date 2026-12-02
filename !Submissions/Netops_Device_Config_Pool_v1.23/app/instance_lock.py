"""One running copy per folder. Two copies sharing the same git clone or cache files can collide (git lock files,
half-written caches), so the app takes a lock on startup and a second launch is told to use the first window.
The OS drops the lock when the process ends - even after a crash - so a stale lock never blocks you."""
from __future__ import annotations

import hashlib
import os

try:
    import msvcrt
except ImportError:          # not Windows (only the tests run there)
    msvcrt = None
    import fcntl


def _try_lock(fh) -> bool:
    try:
        if msvcrt:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def acquire(lock_dir: str, key_path: str):
    """Try to become the one running copy for key_path (a folder). Returns a handle to keep alive for as long as the
    app runs, or None if another copy already holds it. If the lock file cannot be created at all (read-only folder),
    returns True so the app still starts - the lock is a safety net, not a gate."""
    key = os.path.normcase(os.path.abspath(os.path.expanduser(key_path)))
    name = "instance_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12] + ".lock"
    try:
        fh = open(os.path.join(lock_dir, name), "a+b")
    except OSError:
        return True
    if fh.seek(0, 2) == 0:
        fh.write(b"0")
        fh.flush()
    if _try_lock(fh):
        return fh
    fh.close()
    return None


def acquire_all(lock_dir: str, paths: list[str]):
    """Lock every folder in paths (the app's own folder and the repo clone). Returns the handles (keep them alive)
    or None if any is already in use, releasing whatever was taken."""
    held = []
    for p in paths:
        h = acquire(lock_dir, p)
        if h is None:
            for x in held:
                if x is not True:
                    x.close()
            return None
        held.append(h)
    return held
