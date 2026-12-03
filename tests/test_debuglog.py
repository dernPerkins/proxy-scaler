"""Tests for debuglog.py: the opt-in Debug Mode logging (PROXY_SCALER_DEBUG=
"everything" / "errors", or "1" for everything).

DEBUG is read once at import, so the level/format checks run a fresh
interpreter per case rather than poking a module this test process has
already imported — the env var is then exercised exactly the way the
desktop app sets it."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from proxy_scaler import debuglog, supervisor

ROOT = Path(__file__).resolve().parents[1]

_LINE = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} (?P<level>[A-Z]+) "
    r"\[(?P<role>[\w-]+):(?P<thread>[\w-]+)\] (?P<name>[\w.]+): (?P<message>.*)$"
)

_SCRIPT = """
import logging
from proxy_scaler import debuglog
debuglog.setup("probe-test")
debuglog.setup("ignored-second-call")
log = logging.getLogger("proxy_scaler.example")
log.debug("debug line")
log.info("info line")
log.warning("warning line")
print("handlers", len(logging.getLogger().handlers))
"""


def _run_setup_script(debug_value: str | None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop(debuglog.DEBUG_ENV_VAR, None)
    if debug_value is not None:
        env[debuglog.DEBUG_ENV_VAR] = debug_value
    return subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _parsed_lines(stderr: str) -> list[re.Match]:
    lines = [line for line in stderr.splitlines() if line.strip()]
    matches = [_LINE.match(line) for line in lines]
    assert all(matches), f"unformatted stderr line(s):\n{stderr}"
    return matches  # type: ignore[return-value]


def test_setup_without_env_var_logs_warnings_only() -> None:
    proc = _run_setup_script(None)
    assert proc.returncode == 0, proc.stderr
    lines = _parsed_lines(proc.stderr)
    assert [m["message"] for m in lines] == ["warning line"]
    warning = lines[0]
    assert warning["level"] == "WARNING"
    assert warning["role"] == "probe-test"
    assert warning["thread"] == "MainThread"
    assert warning["name"] == "proxy_scaler.example"
    # Idempotent: the second setup() call added nothing.
    assert "handlers 1" in proc.stdout


def test_setup_with_env_var_logs_debug_and_header() -> None:
    proc = _run_setup_script("1")
    assert proc.returncode == 0, proc.stderr
    lines = _parsed_lines(proc.stderr)
    messages = [m["message"] for m in lines]
    assert messages[-3:] == ["debug line", "info line", "warning line"]
    assert [m["level"] for m in lines[-3:]] == ["DEBUG", "INFO", "WARNING"]
    # The first call's role wins; the second call changed nothing.
    assert {m["role"] for m in lines} == {"probe-test"}
    assert "handlers 1" in proc.stdout

    header = " ".join(m["message"] for m in lines if m["name"] == "proxy_scaler.debuglog")
    from proxy_scaler import __version__

    assert f"version={__version__}" in header
    assert "python=" in header
    assert "platform=" in header
    assert "frozen=False" in header
    assert "data root=" in header
    assert "db=" in header


def test_setup_ignores_other_env_values() -> None:
    """Only "1", "everything" and "errors" mean anything; the app sends
    one of the last two."""
    proc = _run_setup_script("true")
    assert proc.returncode == 0, proc.stderr
    assert [m["message"] for m in _parsed_lines(proc.stderr)] == ["warning line"]


def test_everything_is_the_same_as_the_original_switch() -> None:
    proc = _run_setup_script("everything")
    assert proc.returncode == 0, proc.stderr
    lines = _parsed_lines(proc.stderr)
    assert [m["message"] for m in lines[-3:]] == ["debug line", "info line", "warning line"]


def test_only_errors_logs_warnings_and_one_header_line() -> None:
    """The app's "Only Errors" Log Level: nothing below WARNING, but each
    process still names itself once so a short log can be placed."""
    proc = _run_setup_script("errors")
    assert proc.returncode == 0, proc.stderr
    lines = _parsed_lines(proc.stderr)
    assert [m["level"] for m in lines] == ["WARNING", "WARNING"]
    header, warning = lines
    assert header["message"].startswith("debug logging (errors only): role=probe-test")
    from proxy_scaler import __version__

    assert f"version={__version__}" in header["message"]
    assert warning["message"] == "warning line"


@pytest.mark.parametrize(
    ("value", "level", "uvicorn"),
    [
        ("everything", "everything", "debug"),
        ("1", "everything", "debug"),
        ("errors", "errors", "warning"),
        ("true", "off", None),
        (None, "off", None),
    ],
)
def test_level_parsing_and_uvicorn_level(monkeypatch, value, level, uvicorn) -> None:
    parsed = debuglog._parse_level(value)
    assert parsed == level
    monkeypatch.setattr(debuglog, "LEVEL", parsed)
    monkeypatch.setattr(debuglog, "DEBUG", parsed == "everything")
    assert debuglog.uvicorn_log_level() == uvicorn


def test_child_command_api_uses_warning_level_for_only_errors(monkeypatch) -> None:
    monkeypatch.setattr(supervisor, "IS_FROZEN", False)
    monkeypatch.setattr(debuglog, "LEVEL", "errors")
    monkeypatch.setattr(debuglog, "DEBUG", False)
    cmd = supervisor._child_command("api", ["--host", "127.0.0.1", "--port", "8000"])
    assert cmd[-2:] == ["--log-level", "warning"]


@pytest.fixture
def clean_root_logger():
    """Remove any debuglog handler (e.g. one installed when another test
    imported proxy_scaler.api) for the duration of a test, then put the
    root logger back as it was."""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    for handler in saved_handlers:
        if isinstance(handler, debuglog._StderrHandler):
            root.removeHandler(handler)
    yield root
    for handler in list(root.handlers):
        if isinstance(handler, debuglog._StderrHandler):
            root.removeHandler(handler)
    for handler in saved_handlers:
        if handler not in root.handlers:
            root.addHandler(handler)
    root.setLevel(saved_level)


def test_setup_in_process_is_idempotent(clean_root_logger, monkeypatch) -> None:
    monkeypatch.setattr(debuglog, "DEBUG", False)
    debuglog.setup("worker")
    debuglog.setup("api")
    ours = [h for h in clean_root_logger.handlers if isinstance(h, debuglog._StderrHandler)]
    assert len(ours) == 1
    assert clean_root_logger.level == logging.WARNING
    assert "[worker:" in ours[0].formatter._fmt


def test_handler_follows_a_replaced_stderr(clean_root_logger, monkeypatch, capsys) -> None:
    """pytest (and anything else) may swap sys.stderr after setup; the
    handler must write to the current one, not a stale closed stream."""
    monkeypatch.setattr(debuglog, "DEBUG", False)
    debuglog.setup("api")
    capsys.readouterr()
    logging.getLogger("proxy_scaler.example").error("after swap")
    assert "after swap" in capsys.readouterr().err


def test_http_failure_records_url_status_and_duration(caplog) -> None:
    log = logging.getLogger("proxy_scaler.example_http")
    with caplog.at_level(logging.DEBUG, logger="proxy_scaler.example_http"):
        debuglog.http_failure(
            log, "GET", "https://example.test/x", 503, time.monotonic() - 1.5, "boom"
        )
    message = caplog.records[-1].getMessage()
    assert "GET https://example.test/x" in message
    assert "status=503" in message
    assert re.search(r"after 1\.\d\ds", message)
    assert "boom" in message


def test_child_command_api_adds_uvicorn_debug_log_level(monkeypatch) -> None:
    monkeypatch.setattr(supervisor, "IS_FROZEN", False)
    monkeypatch.setattr(debuglog, "DEBUG", True)
    cmd = supervisor._child_command("api", ["--host", "127.0.0.1", "--port", "8000"])
    assert cmd[:4] == [sys.executable, "-m", "uvicorn", "proxy_scaler.api:app"]
    assert cmd[-2:] == ["--log-level", "debug"]
    # Other roles are untouched: they read the env var themselves.
    assert "--log-level" not in supervisor._child_command("worker")

    monkeypatch.setattr(debuglog, "DEBUG", False)
    monkeypatch.setattr(debuglog, "LEVEL", "off")
    assert "--log-level" not in supervisor._child_command("api")


def test_child_command_frozen_api_is_unchanged_in_debug(monkeypatch) -> None:
    """A frozen api role passes log_level to uvicorn.run itself
    (frozen_main), so its argv stays the plain --role dispatch."""
    monkeypatch.setattr(supervisor, "IS_FROZEN", True)
    monkeypatch.setattr(debuglog, "DEBUG", True)
    assert supervisor._child_command("api") == [sys.executable, "--role", "api"]
