"""Opt-in verbose logging for the server: `PROXY_SCALER_DEBUG=1`.

Installed builds have no console, so the only record of a crash is what
the desktop app captures: Rust owns one log file in the app data folder
and tees everything the sidecar prints on stdout/stderr into it. Python
therefore logs to stderr only and never opens a file of its own — two
writers on one file, or a second file nobody knows to send, would both be
worse than one stream the app already collects.

The App Settings "Debug Mode" toggle makes the app spawn the sidecar with
PROXY_SCALER_DEBUG=1, and supervisor._spawn passes the parent's
environment on, so every role (supervisor, api, worker, device-probe)
sees the same flag without any argv plumbing.

Off (the default) still installs the handler at WARNING: `log.exception`
in a failure path is then the traceback a "why did my import fail" report
needs, at no cost to a healthy run. On, everything down to DEBUG goes
out, tagged with the role and thread so four interleaved processes stay
readable in one file.
"""

from __future__ import annotations

import logging
import os
import platform
import sys
import time

DEBUG_ENV_VAR = "PROXY_SCALER_DEBUG"


def _parse_level(value: str | None) -> str:
    """The App Settings Log Level, as the desktop app passes it:
    "everything" (or "1", the original dev switch) is verbose, "errors"
    keeps only warnings, errors and crash output, and anything else is
    Debug Mode off."""
    if value in ("1", "everything"):
        return "everything"
    if value == "errors":
        return "errors"
    return "off"


# Read once at import: a process's debug mode is fixed by how it was
# spawned. Callers that branch on these read `debuglog.DEBUG` / `.LEVEL`
# at call time (never `from .debuglog import DEBUG`), so tests can
# monkeypatch them.
LEVEL = _parse_level(os.environ.get(DEBUG_ENV_VAR))
# The verbose level: every existing "say more in Debug Mode" check means
# Everything, not Only Errors.
DEBUG = LEVEL == "everything"


def uvicorn_log_level() -> str | None:
    """uvicorn's own log level for this process. Everything: "debug", so
    every request is logged. Only Errors: "warning", which drops the
    per-request access lines and startup chatter. Off: None, uvicorn's
    default, exactly as before Debug Mode existed."""
    if DEBUG:
        return "debug"
    if LEVEL == "errors":
        return "warning"
    return None

FORMAT = "%(asctime)s %(levelname)s [{role}:%(threadName)s] %(name)s: %(message)s"

# Third-party loggers whose DEBUG output is pure noise for a crash report.
# PIL's PNG plugin logs a line per chunk of every image it opens, which on
# a 100-card generation run buries everything else; urllib3 stays at DEBUG
# on purpose (connection setup and status lines are exactly what a network
# failure report needs).
_QUIET_LOGGERS = ("PIL", "multipart", "python_multipart", "matplotlib")


class _StderrHandler(logging.StreamHandler):
    """A StreamHandler that looks up sys.stderr on every write rather than
    holding the object it saw at setup. pytest swaps sys.stderr per test
    (and closes the old one), and a handler pinned to a closed stream
    turns every later log call into a "--- Logging error ---" dump."""

    # Marks our handler so setup() can tell it has already run.
    _proxy_scaler_role: str = ""

    def __init__(self, role: str) -> None:
        super().__init__(sys.stderr)
        self._proxy_scaler_role = role

    @property
    def stream(self):  # type: ignore[override]
        return sys.stderr

    @stream.setter
    def stream(self, _value) -> None:
        # StreamHandler.__init__ assigns self.stream; ignore it.
        pass


def _installed_handler() -> _StderrHandler | None:
    for handler in logging.getLogger().handlers:
        if isinstance(handler, _StderrHandler):
            return handler
    return None


def setup(role: str) -> None:
    """Configure the root logger for this process. Idempotent: the first
    call wins, so a frozen api role (set up in supervisor.frozen_main) that
    then imports proxy_scaler.api (which sets up for non-frozen runs) keeps
    its handler and header rather than gaining a second of each."""
    if _installed_handler() is not None:
        return
    handler = _StderrHandler(role)
    # The role is baked into the format string rather than injected per
    # record: it never changes within a process, and this keeps the
    # handler a plain logging.Formatter.
    handler.setFormatter(logging.Formatter(FORMAT.replace("{role}", role)))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if DEBUG else logging.WARNING)
    if LEVEL == "errors":
        # Only Errors still names each process once, so a short log can
        # be matched to a version and a machine. WARNING because that is
        # the lowest level this mode lets through.
        from . import __version__

        logging.getLogger(__name__).warning(
            "debug logging (errors only): role=%s pid=%s version=%s platform=%s frozen=%s",
            role,
            os.getpid(),
            __version__,
            platform.platform(),
            bool(getattr(sys, "frozen", False)),
        )
    if not DEBUG:
        return
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO)
    _log_header(role)


def _log_header(role: str) -> None:
    """Who and where this process is: the first lines anyone reading a
    debug log needs, and the ones a user can't be asked to look up."""
    from . import __version__, db

    log = logging.getLogger(__name__)
    db_path = os.environ.get("PROXY_SCALER_DB_PATH") or db.DEFAULT_DB_PATH
    log.debug(
        "debug logging on: role=%s pid=%s version=%s python=%s platform=%s frozen=%s",
        role,
        os.getpid(),
        __version__,
        sys.version.replace("\n", " "),
        platform.platform(),
        bool(getattr(sys, "frozen", False)),
    )
    log.debug("data root=%s db=%s", db._DATA_ROOT, db_path)


def http_failure(
    logger: logging.Logger,
    method: str,
    url: str,
    status: int | None,
    started: float,
    detail: object = None,
) -> None:
    """Debug Mode's record of a failed or retried request: which URL, what
    came back (None = no response at all), and how long it took — a
    timeout and an instant refusal read very differently. Shared by the
    HTTP modules (scryfall, drive_images, mpc_catalog) so every such line
    looks alike; `started` is a time.monotonic() taken before the request.
    Cheap when off: one isEnabledFor check, no formatting."""
    logger.debug(
        "HTTP %s %s failed: status=%s after %.2fs (%s)",
        method,
        url,
        status,
        time.monotonic() - started,
        detail,
    )
