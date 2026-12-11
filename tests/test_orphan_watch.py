"""A supervised child must not outlive its supervisor (orphan_watch)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time

import pytest

from proxy_scaler import orphan_watch

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX-only watch")


def test_not_supervised_is_a_no_op(monkeypatch) -> None:
    monkeypatch.setattr(orphan_watch, "_started", False)
    monkeypatch.delenv(orphan_watch.SUPERVISOR_PID_ENV, raising=False)
    assert orphan_watch.start_if_supervised() is False
    monkeypatch.setenv(orphan_watch.SUPERVISOR_PID_ENV, "not-a-pid")
    assert orphan_watch.start_if_supervised() is False


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_child_stops_itself_when_its_supervisor_is_killed(tmp_path) -> None:
    """The real shape: a "supervisor" spawns a child in a session of its
    own, the way supervisor._spawn does, and is then SIGKILLed — the one
    exit it cannot clean up after. The child notices and takes its
    SIGTERM path."""
    marker = tmp_path / "stopped-gracefully"
    pid_file = tmp_path / "child.pid"
    child = textwrap.dedent(
        f"""
        import signal, sys, time
        from pathlib import Path
        from proxy_scaler import orphan_watch

        def stop(*_):
            Path({str(marker)!r}).write_text("yes")
            sys.exit(0)

        signal.signal(signal.SIGTERM, stop)
        assert orphan_watch.start_if_supervised()
        Path({str(pid_file)!r}).write_text(str(__import__("os").getpid()))
        time.sleep(60)
        """
    )
    supervisor = textwrap.dedent(
        f"""
        import os, subprocess, sys, time
        from proxy_scaler import orphan_watch

        env = dict(os.environ)
        env[orphan_watch.SUPERVISOR_PID_ENV] = str(os.getpid())
        subprocess.Popen([sys.executable, "-c", {child!r}], env=env, start_new_session=True)
        time.sleep(60)
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", supervisor])
    child_pid = None
    try:
        deadline = time.monotonic() + 15
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists(), "child never started"
        child_pid = int(pid_file.read_text())
        assert _pid_alive(child_pid)

        proc.kill()
        proc.wait()

        deadline = time.monotonic() + 10
        while _pid_alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _pid_alive(child_pid), "child outlived its supervisor"
        assert marker.read_text() == "yes"
    finally:
        proc.kill()
        if child_pid is not None and _pid_alive(child_pid):
            os.kill(child_pid, 9)
