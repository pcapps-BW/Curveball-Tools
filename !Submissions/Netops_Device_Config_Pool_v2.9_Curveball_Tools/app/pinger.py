"""Continuous ping to a device, with no Tk in it. Runs the system `ping -t`, reads its output line by line on a
background thread and puts PingLine / PingEnded messages on the GUI's queue. stop() kills it at once."""
from __future__ import annotations

import ipaddress
import itertools
import logging
import os
import queue
import re
import subprocess
import sys
import threading
from datetime import datetime

from messages import PingEnded, PingLine

log = logging.getLogger("audit_gui.ping")

_HOSTNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}")      # must start with a letter/digit: never an option like -f
_OK = re.compile(r"\bttl=", re.I)                                 # a real echo reply (Windows: TTL=64, Linux: ttl=64)
_TIME = re.compile(r"[=<]\s*(\d+(?:[.,]\d+)?)\s*ms", re.I)      # '=12ms' / '<1ms' whatever the word before it is
_FAIL = re.compile(r"timed out|unreachable|general failure|transmit failed|expired in transit|no route", re.I)
#                                                                 ^ English Windows wording
_ids = itertools.count(1)


def validate_target(target: str) -> str:
    """An IP address or a plain hostname - nothing else ever reaches the command line."""
    t = (target or "").strip()
    try:
        ip = ipaddress.ip_address(t)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.is_unspecified or ip.is_multicast or ip.is_loopback or ip.is_reserved:   # reserved includes broadcast
            raise ValueError(f"refusing to ping {t}: that is not a device address")
        return str(ip)
    if _HOSTNAME.fullmatch(t) and t.lower() != "localhost":
        return t
    raise ValueError(f"'{target}' is not a valid IP address or hostname")


def default_command(target: str) -> list[str]:
    if sys.platform == "win32":
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "ping.exe")
        return [exe if os.path.exists(exe) else "ping", "-t", "-w", "2000", target]   # -t: until stopped; 2 s timeout
    return ["ping", target]


_job = None


def _job_structs():
    """ctypes layouts for JOBOBJECT_EXTENDED_LIMIT_INFORMATION (plain fixed-size types, so the sizes can be checked
    on any platform: 144 bytes on 64-bit Windows)."""
    import ctypes as c

    class Basic(c.Structure):
        _fields_ = [("PerProcessUserTimeLimit", c.c_int64), ("PerJobUserTimeLimit", c.c_int64),
                    ("LimitFlags", c.c_uint32), ("MinimumWorkingSetSize", c.c_size_t),
                    ("MaximumWorkingSetSize", c.c_size_t), ("ActiveProcessLimit", c.c_uint32),
                    ("Affinity", c.c_size_t), ("PriorityClass", c.c_uint32), ("SchedulingClass", c.c_uint32)]

    class IoCounters(c.Structure):
        _fields_ = [(n, c.c_uint64) for n in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]

    class Extended(c.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", IoCounters), ("ProcessMemoryLimit", c.c_size_t),
                    ("JobMemoryLimit", c.c_size_t), ("PeakProcessMemoryUsed", c.c_size_t),
                    ("PeakJobMemoryUsed", c.c_size_t)]
    return Extended


def _bind_to_app(proc: subprocess.Popen) -> None:
    """Windows only: put the ping in a job that is killed when this app ends - however it ends (End Task, crash,
    power-off of the window) - so a ping.exe with no window can never be left running. Best effort."""
    global _job
    if sys.platform != "win32":
        return
    try:
        import ctypes as c
        k32 = c.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = c.c_void_p
        k32.CreateJobObjectW.argtypes = [c.c_void_p, c.c_wchar_p]
        k32.SetInformationJobObject.argtypes = [c.c_void_p, c.c_int, c.c_void_p, c.c_uint32]
        k32.AssignProcessToJobObject.argtypes = [c.c_void_p, c.c_void_p]
        if _job is None:
            job = k32.CreateJobObjectW(None, None)
            info = _job_structs()()
            info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not job or not k32.SetInformationJobObject(job, 9, c.byref(info), c.sizeof(info)):
                raise OSError(c.get_last_error(), "could not create the job object")
            _job = job                                              # kept for the life of the app; closing = kill
        if not k32.AssignProcessToJobObject(_job, int(proc._handle)):
            raise OSError(c.get_last_error(), "could not add ping to the job object")
    except Exception as e:  # noqa: BLE001 - never stop a ping from starting over this
        log.warning("Ping will not be stopped automatically if the app is killed (%s)", e)


bind_to_app = _bind_to_app          # public name: other child processes (Curveball tools) are tied to the app the same way


class PingStats:
    """Running totals built from the ping output lines."""

    def __init__(self) -> None:
        self.sent = self.received = self.timed = 0      # timed = replies whose round-trip time could be read
        self.rtt_min = self.rtt_max = self.rtt_sum = 0.0

    def feed(self, line: str) -> bool | None:
        """True = reply, False = no reply (timeout/unreachable), None = not a result line (header, statistics...)."""
        if _OK.search(line):
            self.sent += 1
            self.received += 1
            m = _TIME.search(line)
            if m:
                t = float(m.group(1).replace(",", "."))
                self.timed += 1
                self.rtt_min = t if self.timed == 1 else min(self.rtt_min, t)
                self.rtt_max = max(self.rtt_max, t)
                self.rtt_sum += t
            return True
        if _FAIL.search(line):
            self.sent += 1
            return False
        return None

    def summary(self) -> str:
        if not self.sent:
            return "no replies yet"
        lost = self.sent - self.received
        text = f"sent {self.sent}  received {self.received}  lost {lost} ({100 * lost / self.sent:.0f}%)"
        if self.timed:   # never show times we could not read as if they were 0
            text += f"  rtt min/avg/max {self.rtt_min:g}/{self.rtt_sum / self.timed:.0f}/{self.rtt_max:g} ms"
        return text


class PingSession:
    """One running ping. Messages carry .id so the GUI can ignore anything from an older, replaced session."""

    def __init__(self, q: queue.Queue, target: str, command: list[str] | None = None) -> None:
        self.id = next(_ids)
        self.q = q
        self.target = validate_target(target)
        self.stats = PingStats()
        self._command = command or default_command(self.target)
        self._proc: subprocess.Popen | None = None
        self._stopped = threading.Event()

    def start(self) -> None:
        """Raises OSError if ping can't be started."""
        self._proc = subprocess.Popen(
            self._command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
            encoding="oem" if sys.platform == "win32" else "utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _bind_to_app(self._proc)
        threading.Thread(target=self._read, daemon=True).start()

    def stop(self) -> None:
        """Ends the ping immediately (safe to call twice, or when it already ended)."""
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

    def _read(self) -> None:
        proc = self._proc
        try:
            for raw in proc.stdout:
                line = raw.rstrip()
                if line:
                    failed = self.stats.feed(line) is False
                    self.q.put(PingLine(self.id, f"{datetime.now():%H:%M:%S}  {line}", failed, self.stats.summary()))
        except (OSError, ValueError):
            pass  # the pipe closed under us because stop() killed ping
        finally:
            code = proc.wait()
            reason = "stopped" if self._stopped.is_set() else f"ping ended by itself (exit code {code})"
            self.q.put(PingEnded(self.id, self.stats.summary(), reason))
