"""Keeping the local clone of the config repo up to date (git only - nothing here knows about audits)."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from datetime import datetime

from settings import BRANCH, LOCAL_REPO_DIR, REPO_URL

log = logging.getLogger("audit_gui.git")


class BranchMismatch(RuntimeError):
    """Local repo is on the wrong branch - a config problem, not a network problem."""


class GitCancelled(Exception):
    """A running git command was stopped because the user cancelled (or closed the window)."""


def _git(args: list[str], cwd: str | None = None, timeout: int = 900, cancel=None) -> str:
    """Run git. If cancel (a threading.Event) is passed, setting it kills the command within ~0.3s.
    Only pass cancel for network commands (clone/fetch): killing a local rewrite (reset/merge) mid-way could
    leave .git/index.lock behind."""
    # No terminal prompts and no stdin: a credential prompt nobody can see fails at once instead of hanging for
    # the whole timeout. (Git Credential Manager's own browser/SSO sign-in window is unaffected.)
    proc = subprocess.Popen(
        ["git"] + args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # hide console flashes on Windows
    )
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=0.3)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                proc.kill()
                proc.communicate()
                raise GitCancelled()
            if time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                raise RuntimeError(f"git {' '.join(args)} timed out after {timeout}s")
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {err.strip() or out.strip()}")
    return out.strip()


def current_commit(local_dir: str | None = None) -> str:
    """Short hash of the commit the local clone is on."""
    return _git(["rev-parse", "--short", "HEAD"], cwd=local_dir or LOCAL_REPO_DIR)


def sync_repo(repo_url: str | None = None, branch: str | None = None, local_dir: str | None = None,
              cancel=None) -> tuple[str, str]:
    """Clone on first run, otherwise fetch latest. Returns (status, commit_short_hash).
    Uses a shallow single-branch checkout so only the latest configs are downloaded.
    SSO sign-in is handled by Git Credential Manager (a browser/login window may pop up the first time).
    cancel (threading.Event): stops a slow clone/fetch; raises GitCancelled and tidies up what the kill left."""
    repo_url, branch, local_dir = repo_url or REPO_URL, branch or BRANCH, local_dir or LOCAL_REPO_DIR
    if not os.path.isdir(os.path.join(local_dir, ".git")):
        existed = os.path.isdir(local_dir)
        os.makedirs(os.path.dirname(local_dir), exist_ok=True)
        try:
            _git(["clone", "--depth", "1", "--single-branch", "--branch", branch, repo_url, local_dir], cancel=cancel)
        except GitCancelled:
            # never leave a half-made clone behind: its .git folder would make later runs think it's a real repo
            shutil.rmtree(os.path.join(local_dir, ".git") if existed else local_dir, ignore_errors=True)
            raise
        status = "cloned"
    else:
        # Existing clone (e.g. made by GitHub Desktop). Non-destructive: fast-forward only.
        current = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=local_dir)
        if current != branch:
            raise BranchMismatch(
                f"Local repo is on branch '{current}', expected '{branch}'. "
                f"Switch to '{branch}' in GitHub Desktop (Current Branch menu) and retry."
            )
        before = _git(["rev-parse", "HEAD"], cwd=local_dir)
        if _git(["rev-parse", "--is-shallow-repository"], cwd=local_dir) == "true":
            # Our own shallow clone is a read-only mirror: a depth-1 fetch has no shared history to merge with,
            # so just move to the fetched commit.
            try:
                _git(["fetch", "--depth=1", "origin", branch], cwd=local_dir, cancel=cancel)
            except GitCancelled:
                try:  # a hard kill can leave git's shallow lock behind, which would block every later fetch
                    os.remove(os.path.join(local_dir, ".git", "shallow.lock"))
                except OSError:
                    pass
                raise
            _git(["reset", "--hard", "FETCH_HEAD"], cwd=local_dir)
        else:  # full clone (e.g. GitHub Desktop): never discard local work, fast-forward only
            _git(["fetch", "origin", branch], cwd=local_dir, cancel=cancel)
            _git(["merge", "--ff-only", "FETCH_HEAD"], cwd=local_dir)
        after = _git(["rev-parse", "HEAD"], cwd=local_dir)
        status = "up to date" if before == after else "updated"
    return status, current_commit(local_dir)


def last_commit_time(local_dir: str | None = None) -> datetime | None:
    """Local-time datetime of the newest commit in the repo, or None if git can't read it."""
    try:
        return datetime.fromisoformat(_git(["log", "-1", "--format=%cI"], cwd=local_dir or LOCAL_REPO_DIR)).astimezone()
    except Exception as e:
        log.warning("Could not read the latest commit time (%s)", e)
        return None
