"""A supervised child that outlives its supervisor stops itself.

supervisor.py stops the API server and the worker on every shutdown it
gets to run. It does not get to run one when it is killed outright — and
the desktop app does exactly that on some exits: Tauri's shell plugin
hard-kills its sidecar when the app terminates without a close event
(macOS Cmd+Q, Dock > Quit, logging out), and a Force Quit or a crash kills
it just the same. The children are in sessions of their own (see
supervisor._spawn), so nothing takes them down with it: they used to stay
up for days, holding the port and the worker lock, and the next launch
died on "address already in use".

So each child watches for it. supervisor._spawn names the supervisor's
pid in SUPERVISOR_PID_ENV; a child whose parent is no longer that process
has been orphaned, and sends itself SIGTERM — the same graceful stop the
supervisor would have asked for (uvicorn drains and exits, the worker
exits between steps) — then exits hard if that has not worked.

POSIX only. On Windows a dead parent's pid stays a child's parent pid, so
there is nothing to compare; the exits that skip the close event there are
a crash or Task Manager, not an everyday quit.
"""

from __future__ import annotations

import os
import signal
import threading
import time

SUPERVISOR_PID_ENV = "PROXY_SCALER_SUPERVISOR_PID"

_POLL_SECONDS = 1.0
# How long the graceful stop gets before the hard one. Longer than
# uvicorn's own shutdown; an orphan has nobody left to answer to anyway.
_GRACE_SECONDS = 15.0

_started = False


def _orphaned(supervisor_pid: int) -> bool:
    return os.getppid() != supervisor_pid


def _watch(supervisor_pid: int) -> None:
    while not _orphaned(supervisor_pid):
        time.sleep(_POLL_SECONDS)
    print("supervisor is gone; shutting down.", flush=True)
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(_GRACE_SECONDS)
    os._exit(1)


def start_if_supervised() -> bool:
    """Start the watch when this process was spawned by a supervisor.
    A no-op (False) anywhere else — a test, `make api-dev`, a worker run by
    hand, Windows — and on a second call."""
    global _started
    if _started or os.name == "nt":
        return False
    try:
        supervisor_pid = int(os.environ.get(SUPERVISOR_PID_ENV, ""))
    except ValueError:
        return False
    _started = True
    threading.Thread(
        target=_watch, args=(supervisor_pid,), name="orphan-watch", daemon=True
    ).start()
    return True
