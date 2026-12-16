"""Process supervisor: manages the FastAPI server (proxy_scaler.api) and
the background worker as a single managed unit.

This supervisor explicitly owns *both* children's lifecycle: it starts
them, health-checks the API server, and on any shutdown trigger stops
both — gracefully first (SIGTERM/timeout), then forcefully (SIGKILL) if
needed. That's the right tradeoff for a headless server deployment or a
packaged desktop app, where "stop the supervisor" should actually stop
everything.

Run via the `proxy-scaler-serve` console script, or
`python -m proxy_scaler.supervisor`. This is also what gets frozen (via
PyInstaller) into the desktop app's local-mode sidecar binary.
"""

from __future__ import annotations

import argparse
import faulthandler
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

from . import db, debuglog, orphan_watch

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
# Deliberately not 8000/8080/8888/9000/etc — those collide with a long list
# of common dev-server and homelab-tool defaults (Django/http-server,
# Jupyter, PHP-FPM/Portainer, various proxies) that are plausibly already
# running on the same box or Tailscale tailnet as this. 13207 is just
# M-T-G (13th, 20th, 7th letters) — memorable, and nobody else is squatting
# on it.
DEFAULT_PORT = 13207
HEALTH_TIMEOUT_S = 60.0
HEALTH_POLL_INTERVAL_S = 0.5
SHUTDOWN_GRACE_S = 10.0
# Windows only, and deliberately much shorter than SHUTDOWN_GRACE_S: the
# window between asking a child to stop via a console control event and
# giving up on it. A child that *can* receive CTRL_BREAK_EVENT acts on it
# in well under a second, so a longer wait buys nothing — but a child that
# can't receive it at all never responds, and the wait is then pure dead
# time the user sits through while the app appears to hang on close.
#
# That second case is the normal one for the desktop app: children are
# spawned with CREATE_NO_WINDOW (see _spawn), which gives each its own
# console, and GenerateConsoleCtrlEvent only reaches process groups
# attached to the *sender's* console. So neither child can hear it, both
# time out, and at the old 10s each — applied serially — closing the app
# took a measured 20.3s. Now: this brief attempt (which still pays off
# when a console genuinely is shared, e.g. running proxy-scaler-serve from
# a terminal), then straight to taskkill, with both children handled
# concurrently rather than one after the other.
CONSOLE_SIGNAL_GRACE_S = 1.5
POLL_INTERVAL_S = 1.0
# How many times one supervisor will respawn a worker that died mid-task
# (see _recover_from_worker_crash) before treating the next death as the
# unrecoverable kind and shutting down like it always has. Each respawn
# costs the task that was running (failed, with the exit code in its
# error) plus a torch cold start, so a queue full of tasks that all crash
# the worker grinds through three of them and then stops, rather than
# either taking the whole server down on the first one or thrashing
# through every remaining task in turn.
WORKER_MAX_RESPAWNS = 3
# The worker's "restart me" exit (worker.WORKER_RECYCLE_EXIT_CODE): not a
# crash, respawned unconditionally. Duplicated rather than imported so the
# supervisor never imports the worker's torch-heavy module graph.
WORKER_RECYCLE_EXIT_CODE = 75
WORKER_CRASH_ERROR = (
    "Worker process crashed (exit code {code}) while running this task"
)

IS_WINDOWS = sys.platform == "win32"

# PyInstaller's standard "am I frozen" flag. This matters a lot here: once
# frozen, sys.executable is this same frozen binary, not a real Python
# interpreter — see _child_command below for why that breaks the naive
# `[sys.executable, "-m", ...]` spawn approach.
IS_FROZEN = bool(getattr(sys, "frozen", False))

if IS_FROZEN:
    # Used as the API server/worker children's cwd (see _spawn) — must be
    # a stable, persistent directory, not sys._MEIPASS (PyInstaller
    # onefile's per-launch temp extraction dir, wiped and recreated fresh
    # every single run). The same real bug that motivated db.py's
    # frozen-aware DEFAULT_DB_PATH: relative output/cache/weights paths
    # resolve against this cwd, so leaving it as _MEIPASS would silently
    # lose generated images on every app restart the same way the DB was
    # losing saved projects.
    ROOT = db.default_data_dir()
    ROOT.mkdir(parents=True, exist_ok=True)
else:
    ROOT = Path(__file__).resolve().parents[1]

# Printed to stdout once the API server is confirmed healthy — a stable
# marker any launcher (a human, a systemd unit, Tauri's sidecar stdout watcher)
# can watch for instead of guessing a fixed startup delay.
READY_MARKER = "PROXY_SCALER_READY"


def _child_command(role: str, extra_args: list[str] | None = None) -> list[str]:
    """Build the argv used to spawn the API server or worker child.

    In a normal (non-frozen) install, sys.executable is a real Python
    interpreter, so these are launched the obvious way via `-m`.

    Inside a PyInstaller-frozen build, sys.executable is *this same frozen
    binary* — passing it `-m uvicorn ...` doesn't invoke Python's module
    machinery at all, since a frozen bootloader isn't a generic
    interpreter. It would just re-run this program's own entry point
    again, silently ignoring those args. That was a real, previously
    shipped bug (when this child was Streamlit instead of the API
    server): the child was actually just another copy of this same
    supervisor, which went on to spawn its own children the same broken
    way — an uncontrolled self-spawning loop that pegged a real machine's
    CPU/memory.

    Frozen builds instead re-invoke the same frozen binary with a --role
    flag, which run_supervisor.py's frozen_main() dispatches on — so
    there's still only ever one binary on disk, just playing multiple
    parts depending on how it's invoked.
    """
    extra_args = extra_args or []
    if IS_FROZEN:
        return [sys.executable, "--role", role, *extra_args]
    if role == "worker":
        return [sys.executable, "-u", "-m", "proxy_scaler.worker"]
    if role == "api":
        cmd = [sys.executable, "-m", "uvicorn", "proxy_scaler.api:app", *extra_args]
        uvicorn_level = debuglog.uvicorn_log_level()
        if uvicorn_level is not None:
            # uvicorn's own loggers (startup, request errors, the access
            # log) are configured by uvicorn, not by debuglog.setup. A
            # frozen api role gets the same via uvicorn.run's log_level in
            # frozen_main, which reads the inherited env var itself.
            cmd += ["--log-level", uvicorn_level]
        return cmd
    if role == "device-probe":
        # faulthandler: a GPU driver crashing this child should still say
        # where (see device_probe.py). Frozen builds enable it in
        # frozen_main instead, since a frozen binary ignores -X.
        return [sys.executable, "-X", "faulthandler", "-m", "proxy_scaler.device_probe"]
    if role == "validate-model":
        return [
            sys.executable,
            "-X",
            "faulthandler",
            "-m",
            "proxy_scaler.imported_models",
            *extra_args,
        ]
    raise ValueError(f"unknown role: {role!r}")


# What every role writes to its std streams: UTF-8, which is what the
# desktop app decodes them as, and never an exception for a character the
# encoding can't hold.
CHILD_IO_ENCODING = "utf-8:backslashreplace"


def _std_streams_for_child() -> dict:
    """This process's stdout/stderr as Popen arguments, for the ones that
    are backed by a real OS handle. A stream with none (pythonw, a test's
    in-memory capture) is left out, which keeps Popen's default for it."""
    streams: dict = {}
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        try:
            stream.flush()
            stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        streams[name] = stream
    return streams


def _spawn(cmd: list[str], *, env: dict[str, str] | None = None) -> subprocess.Popen:
    """Start a child in its own session/process group. This isn't about
    detaching it (the supervisor still explicitly tracks and terminates it
    on shutdown — see _terminate below) — it gives the supervisor precise,
    individual control over each child via killpg/taskkill rather than
    relying on ambient signal propagation through a shared group."""
    kwargs: dict = {"cwd": str(ROOT)}
    # Always an explicit environment: it names this process as the child's
    # supervisor, which is how a child notices it has been orphaned (see
    # orphan_watch).
    full_env = dict(os.environ)
    full_env.update(env or {})
    full_env[orphan_watch.SUPERVISOR_PID_ENV] = str(os.getpid())
    kwargs["env"] = full_env
    if IS_WINDOWS:
        # CREATE_NO_WINDOW is not cosmetic here, despite the name. When this
        # supervisor is itself started without a console window — which is
        # exactly what the desktop app does, since Tauri's shell plugin
        # spawns sidecars with CREATE_NO_WINDOW — a console-subsystem child
        # spawned *without* this flag deadlocks during startup, wedged in an
        # LPC call to CSRSS while attaching to the console (observed as
        # three threads in EventPairLow waits and ~0.03s of CPU burned over
        # a full minute). The uvicorn child hit this every time; the worker
        # happened to survive it. Net effect was that the API server never
        # bound, so the supervisor's own health check timed out after 60s
        # and the app reported "did not become ready within 90s" with no
        # hint as to why. Setting it here keeps every child's console state
        # consistent with the parent's instead of letting Windows try to
        # attach one. Harmless when a console *is* present (running
        # proxy-scaler-serve from a terminal).
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        )
        # ...but CREATE_NO_WINDOW also gives the child a (hidden) console of
        # its own, and a child started without explicit std handles writes
        # to that console, not to ours. Every line the API server, worker
        # and GPU probe wrote (their Debug Mode logging, uvicorn's errors,
        # faulthandler's native-crash tracebacks) went nowhere: the desktop
        # app's log held only this supervisor's lines. Handing the child our
        # own stdout/stderr puts its output in the stream the app reads.
        # stdin is never the child's to read: the supervisor's stdin is its
        # shutdown trigger, so children get DEVNULL.
        kwargs["stdin"] = subprocess.DEVNULL
        kwargs.update(_std_streams_for_child())
        # A pipe, unlike a console, gets Python's locale encoding (cp1252),
        # strict on stdout: a print() of a card name it can't encode (the
        # "꞉" in Ratonhnhaké꞉ton) raised UnicodeEncodeError and killed the
        # worker, and what it could encode reached the app, which reads
        # UTF-8, garbled. Frozen roles also set this up in frozen_main;
        # this covers the unfrozen children (and anything they spawn).
        child_env = dict(kwargs.get("env") or os.environ)
        child_env.setdefault("PYTHONIOENCODING", CHILD_IO_ENCODING)
        kwargs["env"] = child_env
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    log.debug("spawned pid %s: %s", proc.pid, cmd)
    return proc


def _wait_for_health(
    host: str,
    port: int,
    timeout: float,
    proc: subprocess.Popen | None = None,
) -> bool:
    """Poll the API server's health endpoint until it responds OK.

    When `proc` (the API child itself) is given, its exit also ends the
    wait — immediately, not at the deadline. A child that has already
    died can never answer a health probe, so continuing to poll for the
    remaining timeout is pure dead time: observed in the wild as a user
    who unknowingly launched a second server instance, whose uvicorn lost
    the port bind and exited in under a second ("[WinError 10048] only
    one usage of each socket address...") — after which the supervisor
    still sat out the full 60s before reporting a generic timeout that
    named neither the exit nor the port conflict. The caller can tell the
    two failures apart afterward via proc.poll().
    """
    # `host` is the BIND host, and the wildcard addresses are not valid
    # *destinations*: connecting to 0.0.0.0 happens to reach loopback on
    # Linux (which masked this), but Windows rejects it outright
    # (WSAEADDRNOTAVAIL). Before this mapping, --bind-all on Windows
    # meant every health probe failed by construction, and the
    # supervisor killed a perfectly healthy server at the 60s mark —
    # observed in the wild as the server app dying with "did not become
    # healthy in time" whenever "Allow connections from other devices"
    # was enabled, while the worker was demonstrably completing tasks
    # the whole time. A wildcard bind always includes loopback, so
    # probing loopback is correct on every platform.
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = f"http://{probe_host}:{port}/api/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            resp = requests.get(url, timeout=2)
            if resp.ok:
                return True
        except requests.RequestException:
            pass
        time.sleep(HEALTH_POLL_INTERVAL_S)
    return False


def _create_job_object():
    """Windows only: a Job Object with KILL_ON_JOB_CLOSE means the OS
    itself guarantees every assigned process dies when the job handle
    closes — including if this supervisor is killed forcefully (Task
    Manager "End Task", a crash, power loss), which plain child-tracking
    can't guarantee on Windows. Returns None if pywin32 isn't installed;
    callers fall back to the taskkill-based path in _terminate() below."""
    try:
        import win32job
    except ImportError:
        return None
    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(
        job, win32job.JobObjectExtendedLimitInformation
    )
    info["BasicLimitInformation"]["LimitFlags"] = (
        win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    win32job.SetInformationJobObject(
        job, win32job.JobObjectExtendedLimitInformation, info
    )
    return job


def _assign_to_job(job, proc: subprocess.Popen) -> None:
    if job is None:
        return
    import win32con
    import win32job
    import win32api

    handle = win32api.OpenProcess(win32con.PROCESS_ALL_ACCESS, False, proc.pid)
    win32job.AssignProcessToJobObject(job, handle)


def _terminate(proc: subprocess.Popen, *, grace_s: float = SHUTDOWN_GRACE_S) -> None:
    """Ask a child to stop, then insist.

    Unix: SIGTERM to its own process group (it was spawned via
    start_new_session, so its pid is also its pgid) — wait, SIGKILL
    fallback.

    Windows: plain terminate()/TerminateProcess gives the child no chance
    to clean up and is known to leave its own descendants behind (see
    plan notes — a real-world report of this exact architecture had to
    fall back to `taskkill` for reliable cleanup). Try CTRL_BREAK_EVENT
    first (only effective if the child installs a console-control
    handler — most plain Python children won't), then `taskkill /F /T` as
    the reliable fallback. A Job Object (see _create_job_object), when
    available, is the actual safety net for the "supervisor itself gets
    force-killed" case this function can't cover.
    """
    if proc.poll() is not None:
        return

    if IS_WINDOWS:
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            # Short on purpose — see CONSOLE_SIGNAL_GRACE_S. A child that
            # can act on this does so almost immediately; one that can't
            # hear it at all never will, and waiting out the full grace
            # period for it is what made closing the app feel broken.
            proc.wait(timeout=CONSOLE_SIGNAL_GRACE_S)
            return
        except (subprocess.TimeoutExpired, OSError):
            pass
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
        )
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            pass
        return

    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace_s)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass


def _recover_from_worker_crash(
    code: int,
    *,
    db_path: Path | str | None,
    lock_path: Path | str | None,
    respawns_so_far: int,
) -> int:
    """The worker child just exited on its own. Fail whatever it was
    running and say whether it is worth spawning a replacement.

    Returns the number of tasks failed; 0 means "don't respawn" — either
    nothing was running (the worker died at startup or idle, which no
    respawn will fix), the respawn budget is spent, or a worker process
    still holds the lock (a dev worker started by hand, say — the rows
    are then its, not the dead child's).

    The worker itself can't do this: a native abort (torch-directml's
    CHECK failures, a CUDA driver crash) kills the process before any
    except clause runs, and until now the row it was on sat 'running'
    until the next start re-queued it into the same crash — while the
    supervisor, which does see the exit, took the API server down with
    it. Marking the task failed here is what turns "the app died" into a
    row in the Tasks tab with the exit code in its error, and is also
    what makes the respawn safe: the crashing task is out of the queue
    before the new worker claims anything."""
    if respawns_so_far >= WORKER_MAX_RESPAWNS:
        return 0
    if db.is_worker_running(lock_path=lock_path):
        return 0
    return db.fail_running_tasks(WORKER_CRASH_ERROR.format(code=code), db_path=db_path)


def _stdin_can_trigger_shutdown() -> bool:
    """Whether stdin is something a launcher could actually write a
    shutdown line to.

    systemd and `docker run` (without -i) hand a service /dev/null, which
    reads as instant EOF — and `_watch_stdin` below treats EOF as a
    shutdown request. Left ungated, a headless deployment would stop
    itself the moment it finished starting. Tauri's sidecar gives us a
    real pipe, so that path (the one the shutdown protocol exists for)
    still works.
    """
    stdin = sys.stdin
    if stdin is None:
        return False
    try:
        if stdin.closed:
            return False
        fd = stdin.fileno()
    except (ValueError, OSError):
        return False
    if os.name != "posix":
        return True
    try:
        # /dev/null is a character device; pipes and regular files report
        # st_rdev 0, so this only matches the actual null device.
        return os.fstat(fd).st_rdev != os.stat(os.devnull).st_rdev
    except OSError:
        return True


def main(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    db_path: Path | str | None = None,
    worker_lock_path: Path | str | None = None,
    watch_stdin: bool = True,
    hold_worker: bool = False,
) -> int:
    """Start the API server + the worker as managed children, block until
    shutdown, then stop both cleanly. Returns a process exit code."""
    # Since the worker starts concurrently here (not waiting on the API
    # server), it can race ahead and hit the DB before the schema exists
    # — exactly what a genuinely fresh install (or an isolated test DB
    # path) hits immediately, since there's no pre-existing DB file to
    # paper over the race. Initialize it here, before spawning either
    # child, so there's no race at all.
    db.init_db(db_path)
    # Written before either child spawns — the worker only ever reads the
    # flag, so there's no held-vs-release race — and written on EVERY
    # start, so a non-held start (headless, standalone server app) actively
    # clears a hold left behind by a crashed desktop session. Only the
    # desktop client passes hold_worker; see db.py's worker hold/release
    # section for the full handshake.
    db.set_worker_hold(hold_worker, db_path=db_path)

    worker_env: dict[str, str] = {}
    if db_path is not None:
        worker_env["PROXY_SCALER_DB_PATH"] = str(db_path)
    if worker_lock_path is not None:
        worker_env["PROXY_SCALER_WORKER_LOCK_PATH"] = str(worker_lock_path)

    api_env: dict[str, str] = {}
    if db_path is not None:
        api_env["PROXY_SCALER_DB_PATH"] = str(db_path)
    if worker_lock_path is not None:
        api_env["PROXY_SCALER_WORKER_LOCK_PATH"] = str(worker_lock_path)

    print(f"Starting API server on {host}:{port}…")
    api_proc = _spawn(
        _child_command("api", ["--host", host, "--port", str(port)]),
        env=api_env or None,
    )

    print("Starting worker…")
    worker_proc = _spawn(
        _child_command("worker"),
        env=worker_env or None,
    )

    children = [api_proc, worker_proc]
    job = _create_job_object() if IS_WINDOWS else None
    if job is not None:
        for proc in children:
            _assign_to_job(job, proc)

    # A single event flips on any shutdown trigger; the main loop below just
    # waits on it. Using an Event (not exceptions raised from a signal
    # handler) is what lets the stdin-watcher thread below trigger shutdown
    # safely too — CPython signal handlers only ever run on the main
    # thread, so a background thread can't "raise" into the main loop the
    # way an actual OS signal delivery can.
    shutdown_event = threading.Event()

    def _handle_signal(signum, frame) -> None:  # noqa: ARG001
        shutdown_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if not IS_WINDOWS:
        signal.signal(signal.SIGTERM, _handle_signal)

    # A shell wrapping this as a subprocess (in particular Tauri's sidecar
    # API) may not have a reliable way to send this process a real signal —
    # Tauri's own CommandChild::kill() is documented to hard-kill rather
    # than signal gracefully, which would skip the cleanup below entirely
    # and orphan the API server/worker underneath it. Any stdin input, or stdin
    # simply closing (EOF — e.g. the sidecar handle being dropped), is
    # treated as an equivalent shutdown trigger. (Deliberately not routed
    # through os.kill(self, SIGTERM): on Windows that calls TerminateProcess
    # directly rather than invoking a Python handler, which would hard-kill
    # this process instead of triggering the graceful path.)
    def _watch_stdin() -> None:
        try:
            sys.stdin.readline()
        except Exception:
            pass
        shutdown_event.set()

    if watch_stdin and _stdin_can_trigger_shutdown():
        threading.Thread(target=_watch_stdin, daemon=True).start()
    else:
        print("stdin shutdown trigger disabled; use SIGTERM/SIGINT to stop.")

    exit_code = 0
    try:
        if _wait_for_health(host, port, HEALTH_TIMEOUT_S, proc=api_proc):
            print(READY_MARKER)
            sys.stdout.flush()
        else:
            # Two distinct failures reach here, and naming which one
            # matters: the desktop apps surface exactly these stderr lines
            # as the user-facing startup error.
            api_code = api_proc.poll()
            if api_code is not None:
                print(
                    f"API server exited during startup (code {api_code}); "
                    f"shutting down. This usually means port {port} is "
                    "already in use — is another copy of this server (or "
                    "the desktop app's own local server) already running?",
                    file=sys.stderr,
                )
            else:
                print(
                    "API server did not become healthy in time; shutting down.",
                    file=sys.stderr,
                )
            exit_code = api_code or 1
            shutdown_event.set()

        worker_respawns = 0
        while not shutdown_event.is_set():
            exited = False
            for proc, name in ((api_proc, "api"), (worker_proc, "worker")):
                code = proc.poll()
                if code is None:
                    continue
                if name == "worker" and code == WORKER_RECYCLE_EXIT_CODE:
                    # Deliberate: the worker finished its task and asked for
                    # a fresh process to release GPU memory. Not a crash —
                    # no task is failed and the crash budget is untouched.
                    print("worker restarting to release GPU memory.", file=sys.stderr)
                    log.debug("worker pid %s exited %s (recycle); respawning", proc.pid, code)
                    worker_proc = _spawn(_child_command("worker"), env=worker_env or None)
                    children[1] = worker_proc
                    if job is not None:
                        _assign_to_job(job, worker_proc)
                    exited = True
                    break
                if name == "worker":
                    failed = _recover_from_worker_crash(
                        code,
                        db_path=db_path,
                        lock_path=worker_lock_path,
                        respawns_so_far=worker_respawns,
                    )
                    if failed:
                        worker_respawns += 1
                        print(
                            f"worker exited unexpectedly (code {code}) mid-task; "
                            f"failed {failed} running task(s) and restarting it "
                            f"({worker_respawns}/{WORKER_MAX_RESPAWNS}).",
                            file=sys.stderr,
                        )
                        log.debug(
                            "worker pid %s crashed with code %s; respawn %d/%d",
                            proc.pid,
                            code,
                            worker_respawns,
                            WORKER_MAX_RESPAWNS,
                        )
                        worker_proc = _spawn(_child_command("worker"), env=worker_env or None)
                        children[1] = worker_proc
                        if job is not None:
                            _assign_to_job(job, worker_proc)
                        exited = True  # re-poll immediately, no wait
                        break
                print(
                    f"{name} exited unexpectedly (code {code}); shutting down.",
                    file=sys.stderr,
                )
                # debug, not error: the print above already says it in
                # every mode; this only adds the pid and respawn count.
                log.debug(
                    "%s pid %s exited with code %s (respawns used: %d); shutting down",
                    name,
                    proc.pid,
                    code,
                    worker_respawns,
                )
                exit_code = code or 1
                shutdown_event.set()
                exited = True
                break
            if not exited:
                shutdown_event.wait(POLL_INTERVAL_S)
    finally:
        print("Shutting down…")
        # Concurrently, not in sequence: each child's stop is mostly spent
        # waiting on timeouts, so doing them one at a time made the total
        # the *sum* of those waits (with two children that was the
        # difference between ~20s and ~10s before the grace period itself
        # was shortened). Nothing here is order-dependent — the API server
        # and worker are siblings, neither owns the other.
        stoppers = [
            threading.Thread(target=_terminate, args=(proc,), daemon=True)
            for proc in children
        ]
        for stopper in stoppers:
            stopper.start()
        for stopper in stoppers:
            # Bounded so a wedged child can't hold the process open
            # forever; _terminate's own taskkill fallback has already had
            # its say well before this expires.
            stopper.join(timeout=SHUTDOWN_GRACE_S + 5.0)
        if log.isEnabledFor(logging.DEBUG):
            for proc in children:
                log.debug("child pid %s exit code at shutdown: %s", proc.pid, proc.poll())
        print("Shutdown complete.")

    return exit_code


def cli_main(argv: list[str] | None = None) -> int:
    """Entry point for both invocation paths — the `proxy-scaler-serve`
    console script (setuptools calls this directly, `__name__` is never
    "__main__" in that path) and `python -m proxy_scaler.supervisor`.

    Every setting can come from a flag *or* an env var, flag winning. The
    env vars predate the flags and are still the only channel the Tauri
    sidecar and the test harness use (the integration fixture spawns this
    as a bare subprocess with a prepared environment), so they remain
    fully supported rather than deprecated.
    """
    parser = argparse.ArgumentParser(
        prog="proxy-scaler-serve",
        description=(
            "Run the proxy-scaler API server and its generation worker as a "
            "managed pair. Prints " + READY_MARKER + " on stdout once healthy."
        ),
    )
    parser.add_argument(
        "--host",
        default=None,
        help=(
            "Address to bind (default 127.0.0.1, i.e. this machine only). "
            "Use 0.0.0.0 to accept connections from other devices — note "
            "the API is UNAUTHENTICATED, so only do that on a network you "
            "trust, such as a Tailscale tailnet or a home LAN."
        ),
    )
    parser.add_argument(
        "--bind-all",
        action="store_true",
        help=(
            "Shorthand for --host 0.0.0.0 — overrides --host and "
            "PROXY_SCALER_SERVER_HOST if either is also set. Exists because "
            "typing your own hostname instead is a real trap: on Debian in "
            "particular, a machine's own hostname commonly resolves via "
            "/etc/hosts to 127.0.1.1, which is still loopback-only — "
            "binding to it silently stays local-only, with no error to "
            "signal that connecting from another machine (e.g. over "
            "Tailscale) was never going to work. Same authentication "
            "warning as --host applies."
        ),
    )
    parser.add_argument("--port", type=int, default=None, help="Port to bind (default 13207).")
    parser.add_argument(
        "--data-dir",
        default=None,
        help=(
            "Directory for the database, worker lock and logs. Defaults to "
            "an OS-conventional per-user directory."
        ),
    )
    parser.add_argument(
        "--no-stdin-shutdown",
        action="store_true",
        help=(
            "Don't treat stdin EOF as a shutdown request. Auto-detected for "
            "/dev/null, so service managers rarely need this explicitly."
        ),
    )
    parser.add_argument(
        "--hold-worker",
        action="store_true",
        help=(
            "Start the worker held: it won't touch the task queue until "
            "released via POST /api/worker/release. Passed by the desktop "
            "app's embedded server so leftover tasks from a previous "
            "session don't start processing before the user is asked to "
            "resume or cancel them. Not for headless use — nothing will "
            "process until something calls the release endpoint."
        ),
    )
    args = parser.parse_args(argv)
    # Idempotent: a frozen build already set this up in frozen_main.
    debuglog.setup("supervisor")

    if args.bind_all:
        if args.host:
            print(
                f"NOTE: --bind-all overrides --host {args.host!r}; binding 0.0.0.0 instead.",
                file=sys.stderr,
            )
        host = "0.0.0.0"
    else:
        host = args.host or os.environ.get("PROXY_SCALER_SERVER_HOST", DEFAULT_HOST)
    port = args.port or int(os.environ.get("PROXY_SCALER_SERVER_PORT", DEFAULT_PORT))
    db_path = os.environ.get("PROXY_SCALER_DB_PATH") or None
    worker_lock_path = os.environ.get("PROXY_SCALER_WORKER_LOCK_PATH") or None

    data_dir = args.data_dir or os.environ.get(db.DATA_DIR_ENV_VAR)
    if data_dir:
        # Exported so the API/worker children inherit it — they resolve
        # their own defaults at import time, in their own processes.
        os.environ[db.DATA_DIR_ENV_VAR] = str(data_dir)
        root = Path(data_dir).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        # db.py's module constants were already resolved at import, which
        # for a --data-dir passed on the command line is too late — so
        # derive the concrete paths here instead of relying on them.
        db_path = db_path or str(root / "proxy_scaler.db")
        worker_lock_path = worker_lock_path or str(root / "worker.lock")
        # The debug header was written before the arguments were read (a
        # frozen build sets logging up before cli_main even runs), so for
        # --data-dir it named the default root. Say which one is in use.
        log.debug("data root in use=%s db=%s", root, db_path)

    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"NOTE: binding {host} — the API has no authentication, so anyone "
            "who can reach this port can read and write projects and queue "
            "generation work. Keep it on a trusted network.",
            file=sys.stderr,
        )

    hold_worker = args.hold_worker or os.environ.get(
        "PROXY_SCALER_HOLD_WORKER", ""
    ).lower() in ("1", "true")

    return main(
        host=host,
        port=port,
        db_path=db_path,
        worker_lock_path=worker_lock_path,
        watch_stdin=not args.no_stdin_shutdown,
        hold_worker=hold_worker,
    )


def frozen_main() -> int:
    """Entry point for the frozen sidecar binary (see
    desktop/pyinstaller/run_supervisor.py). A frozen build has to be a
    single executable to fit Tauri's sidecar model, but this same
    supervisor needs to spawn the API server and worker as *children*
    too — so this dispatches on a --role flag (see _child_command) to
    let that one binary also play those parts when invoked that way,
    instead of naively re-invoking itself as `python -m X`, which
    doesn't mean anything to a frozen bootloader (see _child_command's
    docstring for the bug that caused)."""
    # A native crash (a GPU driver's access violation, say) otherwise ends
    # a role with only an exit code in the log. faulthandler prints the
    # Python stack of every thread first; on Windows it already skips
    # C++/COM exceptions that get handled, so torch and ONNX Runtime don't
    # spam it.
    try:
        faulthandler.enable()
    except (RuntimeError, ValueError):  # no usable stderr
        pass
    # Every role's stdout, the supervisor's included, is the desktop app's
    # pipe (children share it, see _spawn), which Python block-buffers:
    # print() lines ("Processing task …") would reach the log in 8 KB
    # bursts, out of order with the line-buffered stderr and stamped with
    # the wrong time, and a native crash would lose the unflushed tail.
    # The unfrozen worker gets the same from -u.
    #
    # And UTF-8, never raising: a pipe gets the locale encoding (cp1252 on
    # Windows), strict on stdout, so a card name it can't encode crashed a
    # print() and the ones it could reached the app (which decodes UTF-8)
    # garbled. See CHILD_IO_ENCODING; unfrozen children get it from _spawn.
    encoding, errors = CHILD_IO_ENCODING.split(":")
    for stream, line_buffering in ((sys.stdout, True), (sys.stderr, None)):
        try:
            stream.reconfigure(
                encoding=encoding, errors=errors, line_buffering=line_buffering
            )
        except (AttributeError, ValueError):  # no stream, or not a text stream
            pass
    if len(sys.argv) >= 3 and sys.argv[1] == "--role":
        role = sys.argv[2]
        remaining = sys.argv[3:]
        # Before any role imports its heavy modules, so a debug log shows
        # the header even when torch's import is what dies.
        debuglog.setup(role)
        if role == "device-probe":
            from . import device_probe

            return device_probe.main()
        if role == "validate-model":
            from . import imported_models

            return imported_models.main(remaining)
        if role == "worker":
            from . import worker

            worker.main(
                db_path=os.environ.get("PROXY_SCALER_DB_PATH") or None,
                lock_path=os.environ.get("PROXY_SCALER_WORKER_LOCK_PATH") or None,
            )
            return 0
        if role == "api":
            import uvicorn

            from .api import app as fastapi_app

            host = DEFAULT_HOST
            port = DEFAULT_PORT
            if "--host" in remaining:
                host = remaining[remaining.index("--host") + 1]
            if "--port" in remaining:
                port = int(remaining[remaining.index("--port") + 1])
            # Pass the app object directly rather than the "module:attr"
            # import-string form (uvicorn supports both) — the string
            # form re-resolves the import inside uvicorn's own reload/
            # worker machinery, which is an unnecessary extra thing to
            # trust working correctly inside a frozen build.
            uvicorn.run(
                fastapi_app,
                host=host,
                port=port,
                # None (Debug Mode off) keeps uvicorn's default (info)
                # exactly as before.
                log_level=debuglog.uvicorn_log_level(),
            )
            return 0
        print(f"unknown role: {role!r}", file=sys.stderr)
        return 1

    debuglog.setup("supervisor")
    return cli_main()


if __name__ == "__main__":
    sys.exit(cli_main())
