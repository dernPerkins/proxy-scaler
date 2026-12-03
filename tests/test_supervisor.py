"""Tests for supervisor.py: health-check polling, and a real end-to-end
lifecycle check (spawn the actual supervisor subprocess, confirm its
API server + worker children come up, signal it, confirm both children are
actually gone afterward — not just that the signal was sent)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests

from proxy_scaler import debuglog, supervisor

ROOT = Path(__file__).resolve().parents[1]


class _FakeResponse:
    def __init__(self, *, ok: bool) -> None:
        self.ok = ok


def test_wait_for_health_returns_true_once_healthy(monkeypatch) -> None:
    calls = {"n": 0}

    def fake_get(url, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise requests.ConnectionError("not up yet")
        return _FakeResponse(ok=True)

    monkeypatch.setattr(supervisor.requests, "get", fake_get)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _s: None)

    assert supervisor._wait_for_health("127.0.0.1", 8501, timeout=5.0) is True
    assert calls["n"] == 3


def test_wait_for_health_times_out(monkeypatch) -> None:
    def fake_get(url, timeout=None):
        raise requests.ConnectionError("never up")

    monkeypatch.setattr(supervisor.requests, "get", fake_get)

    # Real, tiny timeout — no time.sleep monkeypatch needed since this
    # should genuinely take well under a second.
    assert supervisor._wait_for_health("127.0.0.1", 8501, timeout=0.2) is False


class _FakeProc:
    """Stands in for the API child's Popen: poll() returns None while
    "running", then the exit code from `exits_after` polls onward."""

    def __init__(self, code: int | None, exits_after: int = 0) -> None:
        self._code = code
        self._polls_left = exits_after

    def poll(self) -> int | None:
        if self._polls_left > 0:
            self._polls_left -= 1
            return None
        return self._code


def test_wait_for_health_bails_out_when_child_already_exited(monkeypatch) -> None:
    """The bug this guards against: a second instance's uvicorn loses the
    port bind and exits in under a second, yet the supervisor sat out the
    full health timeout before reporting a generic failure. A dead child
    can never answer a probe, so the wait must end on the first poll —
    without a single HTTP request being made."""
    calls = {"n": 0}

    def fake_get(url, timeout=None):
        calls["n"] += 1
        raise requests.ConnectionError("never up")

    monkeypatch.setattr(supervisor.requests, "get", fake_get)

    start = time.monotonic()
    result = supervisor._wait_for_health(
        "127.0.0.1", 8501, timeout=30.0, proc=_FakeProc(code=1)
    )
    assert result is False
    assert calls["n"] == 0
    assert time.monotonic() - start < 5.0, "should not have waited out the timeout"


def test_wait_for_health_bails_out_when_child_exits_mid_wait(monkeypatch) -> None:
    def fake_get(url, timeout=None):
        raise requests.ConnectionError("never up")

    monkeypatch.setattr(supervisor.requests, "get", fake_get)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _s: None)

    start = time.monotonic()
    result = supervisor._wait_for_health(
        "127.0.0.1", 8501, timeout=30.0, proc=_FakeProc(code=1, exits_after=3)
    )
    assert result is False
    assert time.monotonic() - start < 5.0, "should not have waited out the timeout"


def test_wait_for_health_live_child_does_not_short_circuit(monkeypatch) -> None:
    """A running child (poll() → None) must leave the wait exactly as it
    was: still polling until the endpoint answers."""
    calls = {"n": 0}

    def fake_get(url, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise requests.ConnectionError("not up yet")
        return _FakeResponse(ok=True)

    monkeypatch.setattr(supervisor.requests, "get", fake_get)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _s: None)

    result = supervisor._wait_for_health(
        "127.0.0.1", 8501, timeout=5.0, proc=_FakeProc(code=None)
    )
    assert result is True
    assert calls["n"] == 3


def test_child_command_not_frozen_uses_module_flag(monkeypatch) -> None:
    """Regression guard for a real shipped bug: outside a frozen build,
    sys.executable is a genuine Python interpreter, so children are
    launched via `-m` as before."""
    monkeypatch.setattr(supervisor, "IS_FROZEN", False)
    # Debug Mode appends uvicorn's --log-level (tests/test_debuglog.py);
    # pinned off so a PROXY_SCALER_DEBUG=1 shell doesn't fail this.
    monkeypatch.setattr(debuglog, "DEBUG", False)
    monkeypatch.setattr(debuglog, "LEVEL", "off")
    assert supervisor._child_command("worker") == [
        sys.executable,
        "-u",
        "-m",
        "proxy_scaler.worker",
    ]
    assert supervisor._child_command("api", ["--host", "127.0.0.1", "--port", "8000"]) == [
        sys.executable,
        "-m",
        "uvicorn",
        "proxy_scaler.api:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
    ]


def test_child_command_frozen_uses_role_flag_not_module_flag(monkeypatch) -> None:
    """The actual bug this guards against: inside a PyInstaller-frozen
    build, sys.executable IS the frozen binary, not a Python interpreter.
    `[sys.executable, "-m", "uvicorn", ...]` doesn't invoke uvicorn at
    all in that case — it just re-runs this program's own entry point
    again, ignoring the args, which then does the same thing for its own
    children: an uncontrolled self-spawning loop. Frozen builds must never
    produce a `-m`-flavored command; they must always route through the
    --role dispatch in frozen_main() instead."""
    monkeypatch.setattr(supervisor, "IS_FROZEN", True)
    worker_cmd = supervisor._child_command("worker")
    api_cmd = supervisor._child_command("api", ["--host", "127.0.0.1", "--port", "8000"])

    assert worker_cmd == [sys.executable, "--role", "worker"]
    assert api_cmd == [
        sys.executable,
        "--role",
        "api",
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
    ]
    assert "-m" not in worker_cmd
    assert "-m" not in api_cmd


def test_child_command_device_probe_role(monkeypatch) -> None:
    """The /api/device probe child (device_probe.py): a module run with
    faulthandler on outside a frozen build, a --role dispatch inside one."""
    monkeypatch.setattr(supervisor, "IS_FROZEN", False)
    assert supervisor._child_command("device-probe") == [
        sys.executable,
        "-X",
        "faulthandler",
        "-m",
        "proxy_scaler.device_probe",
    ]
    monkeypatch.setattr(supervisor, "IS_FROZEN", True)
    assert supervisor._child_command("device-probe") == [
        sys.executable,
        "--role",
        "device-probe",
    ]


def _enqueue_running_task(db_path: Path, **overrides) -> int:
    """A task claimed by a worker that is about to die."""
    from proxy_scaler.db import claim_next_task, enqueue_task, init_db

    init_db(db_path)
    kwargs = dict(
        project_tag=None,
        scryfall_id="sol-id",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=800,
        model="realesrgan_anime_fast",
        output_dir="/tmp/out",
        cache_dir="/tmp/cache",
        weights_dir="/tmp/weights",
        task_type="upscale",
        db_path=db_path,
    )
    kwargs.update(overrides)
    tid = enqueue_task(kwargs.pop("project_tag"), **kwargs)
    claimed = claim_next_task(db_path=db_path)
    assert claimed is not None and claimed.id == tid
    return tid


def test_recover_from_worker_crash_fails_running_task(tmp_path: Path) -> None:
    """A worker that dies mid-task (a native abort inside inference — no
    Python except clause ever runs) leaves its row 'running'. The
    supervisor sees the exit, so it is the one that can turn that into a
    failed row with the exit code in it — and say a respawn is worth it."""
    from proxy_scaler.db import get_task

    db_path = tmp_path / "t.db"
    lock_path = tmp_path / "worker.lock"
    tid = _enqueue_running_task(db_path)

    failed = supervisor._recover_from_worker_crash(
        127, db_path=db_path, lock_path=lock_path, respawns_so_far=0
    )

    assert failed == 1
    task = get_task(tid, db_path=db_path)
    assert task.status == "failed"
    assert task.error == "Worker process crashed (exit code 127) while running this task"
    assert task.completed_at is not None


def test_recover_from_worker_crash_declines_when_nothing_was_running(tmp_path: Path) -> None:
    """A worker dying idle or at startup (bad install, port of its own to
    lose, …) is not something a respawn fixes: 0 keeps the old
    shut-everything-down behaviour."""
    from proxy_scaler.db import init_db

    db_path = tmp_path / "t.db"
    init_db(db_path)
    assert (
        supervisor._recover_from_worker_crash(
            1, db_path=db_path, lock_path=tmp_path / "worker.lock", respawns_so_far=0
        )
        == 0
    )


def test_recover_from_worker_crash_respects_lock_and_budget(tmp_path: Path) -> None:
    from proxy_scaler.db import acquire_worker_lock, get_task, release_worker_lock

    db_path = tmp_path / "t.db"
    lock_path = tmp_path / "worker.lock"
    tid = _enqueue_running_task(db_path)

    # Budget spent: leave the row alone (the next start's orphan reset
    # still bounds it via attempts).
    assert (
        supervisor._recover_from_worker_crash(
            127, db_path=db_path, lock_path=lock_path,
            respawns_so_far=supervisor.WORKER_MAX_RESPAWNS,
        )
        == 0
    )
    assert get_task(tid, db_path=db_path).status == "running"

    # Some other worker holds the lock (a dev worker started by hand):
    # the running row is that worker's, not the dead child's.
    fd = acquire_worker_lock(lock_path)
    assert fd is not None
    try:
        assert (
            supervisor._recover_from_worker_crash(
                127, db_path=db_path, lock_path=lock_path, respawns_so_far=0
            )
            == 0
        )
    finally:
        release_worker_lock(fd)
    assert get_task(tid, db_path=db_path).status == "running"


def _child_pids(ppid: int, needle: str) -> list[int]:
    """PIDs of *direct children* of `ppid` whose command line contains
    `needle`. Filtering by parent PID (not just command line) is what
    keeps this reliable even when an unrelated real worker/API-server
    process happens to already be running in the same environment —
    setsid() (used to give each child its own process group, see
    supervisor._spawn) does not change its parent PID, so this still
    correctly isolates only the processes our own test supervisor
    spawned. Linux/Unix-only (reads `ps`).

    --cols is required: `ps`'s args column truncates to a detected
    terminal width, which defaults to something narrow with no
    controlling terminal (e.g. invoked from deep inside a pytest
    subprocess) — narrow enough to silently cut off a trailing
    module name like "proxy_scaler.worker" and make a live process
    look like it doesn't exist. Confirmed by direct reproduction.
    """
    out = subprocess.run(
        ["ps", "-eo", "pid,ppid,args", "--cols", "2000"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    pids = []
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid_str, ppid_str, args = parts
        if ppid_str == str(ppid) and needle in args:
            try:
                pids.append(int(pid_str))
            except ValueError:
                pass
    return pids


def _shutdown(proc: subprocess.Popen) -> None:
    """Graceful-then-forceful stop of a supervisor subprocess we spawned
    for a test. Never just proc.kill() as the only attempt — SIGKILL
    can't be caught, so it skips the supervisor's own child-cleanup
    entirely and orphans the API server/worker underneath it."""
    if proc.poll() is not None:
        return
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=30)
        return
    except subprocess.TimeoutExpired:
        pass
    proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


class _RunningSupervisor:
    def __init__(
        self,
        proc: subprocess.Popen,
        log_path: Path,
        api_pids: list[int],
        worker_pids: list[int],
    ) -> None:
        self.proc = proc
        self.log_path = log_path
        self.api_pids = api_pids
        self.worker_pids = worker_pids

    def assert_children_gone(self) -> None:
        for pid in self.api_pids:
            assert not Path(f"/proc/{pid}").exists(), "API server child survived shutdown"
        for pid in self.worker_pids:
            assert not Path(f"/proc/{pid}").exists(), "worker child survived shutdown"


@pytest.fixture
def running_supervisor(tmp_path: Path):
    """Spawn the real supervisor as a subprocess (isolated port/DB/lock so
    it can't collide with anything else running), wait for it to report
    ready, and confirm both its API server and worker children actually
    started. Yields a _RunningSupervisor; always cleans up via SIGTERM
    even if the test already stopped it a different way (double-stop is a
    no-op — see _shutdown's poll() check)."""
    port = supervisor.DEFAULT_PORT + (os.getpid() % 1000)  # avoid clashing with a real default-port instance
    db_path = tmp_path / "test.db"
    lock_path = tmp_path / "worker.lock"
    log_path = tmp_path / "supervisor.log"

    env = dict(os.environ)
    env["PROXY_SCALER_SERVER_HOST"] = "127.0.0.1"
    env["PROXY_SCALER_SERVER_PORT"] = str(port)
    env["PROXY_SCALER_DB_PATH"] = str(db_path)
    env["PROXY_SCALER_WORKER_LOCK_PATH"] = str(lock_path)

    log_file = log_path.open("w")
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "proxy_scaler.supervisor"],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.PIPE,  # must be an open pipe, not inherited — an
        # inherited stdin that's already closed/EOF in this environment
        # would trigger an immediate shutdown via the stdin-watcher most
        # tests using this fixture aren't trying to exercise.
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        ready = False
        deadline = time.monotonic() + 90.0  # torch cold start (worker) can be slow
        while time.monotonic() < deadline:
            if supervisor.READY_MARKER in log_path.read_text():
                ready = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        assert ready, f"supervisor never reported ready; output so far:\n{log_path.read_text()}"

        api_pids = _child_pids(proc.pid, "uvicorn")
        worker_pids = _child_pids(proc.pid, "proxy_scaler.worker")
        assert api_pids, (
            f"no API server child found under our test supervisor; log:\n{log_path.read_text()}"
        )
        assert worker_pids, (
            f"no worker child found under our test supervisor; log:\n{log_path.read_text()}"
        )

        # The worker process existing (just confirmed above) doesn't mean
        # it's finished starting up yet — it can still be mid-import
        # (pipeline.py pulls in torch) before it reaches
        # acquire_worker_lock() in its own main(). Poll rather than a
        # single snapshot.
        lock_deadline = time.monotonic() + 30.0
        while time.monotonic() < lock_deadline and not lock_path.exists():
            time.sleep(0.5)
        assert lock_path.exists(), (
            f"worker never acquired its (isolated) lock file; log:\n{log_path.read_text()}"
        )

        yield _RunningSupervisor(proc, log_path, api_pids, worker_pids)
    finally:
        _shutdown(proc)
        log_file.close()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="fixture needs procps `ps --cols` and /proc-based child checks (Linux-only)",
)
def test_supervisor_respawns_worker_killed_mid_task(running_supervisor, tmp_path: Path) -> None:
    """End to end: a worker that dies on a task (here: SIGKILLed while a
    row is 'running' — the closest a Linux box gets to torch-directml's
    native abort) is replaced, the API server stays up, and the task it
    was on is failed with the exit code rather than re-queued into the
    next worker."""
    from proxy_scaler.db import get_task

    db_path = tmp_path / "test.db"  # the fixture's own isolated DB
    tid = _enqueue_running_task(db_path)
    [old_worker] = running_supervisor.worker_pids

    os.kill(old_worker, signal.SIGKILL)

    deadline = time.monotonic() + 30.0
    new_workers: list[int] = []
    while time.monotonic() < deadline:
        new_workers = [
            pid
            for pid in _child_pids(running_supervisor.proc.pid, "proxy_scaler.worker")
            if pid != old_worker
        ]
        if new_workers and get_task(tid, db_path=db_path).status == "failed":
            break
        time.sleep(0.2)
    log = running_supervisor.log_path.read_text()
    assert new_workers, f"no replacement worker spawned; log:\n{log}"
    assert running_supervisor.proc.poll() is None, f"supervisor exited; log:\n{log}"
    task = get_task(tid, db_path=db_path)
    assert task.status == "failed"
    assert "exit code -9" in task.error
    assert "restarting it (1/" in log
    # The API server never went away.
    for pid in running_supervisor.api_pids:
        assert Path(f"/proc/{pid}").exists()
    running_supervisor.worker_pids = new_workers


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="fixture needs procps `ps --cols` and /proc-based child checks (Linux-only)",
)
def test_supervisor_spawns_and_cleanly_stops_both_children(running_supervisor) -> None:
    """The core regression this phase is about: today's detached worker
    survives its parent; the supervisor's children must not."""
    _shutdown(running_supervisor.proc)  # same as Ctrl+C / a service manager stopping it
    running_supervisor.assert_children_gone()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="fixture needs procps `ps --cols` and /proc-based child checks (Linux-only)",
)
def test_supervisor_stops_on_stdin_close(running_supervisor) -> None:
    """Tauri's sidecar API documents CommandChild::kill() as a hard kill,
    not a graceful signal — closing the sidecar's stdin pipe is the
    documented workaround for triggering a clean shutdown instead. Confirm
    that path alone (no SIGTERM at all) still cleanly stops both
    children."""
    running_supervisor.proc.stdin.close()
    running_supervisor.proc.wait(timeout=30)
    running_supervisor.assert_children_gone()


@pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NO_WINDOW is Windows-only")
def test_supervisor_reaches_ready_without_a_console(tmp_path: Path) -> None:
    """Regression guard for a bug that shipped: with no console attached,
    the supervisor came up but its API server child never did.

    The desktop app is a GUI process, and Tauri's shell plugin spawns
    sidecars with CREATE_NO_WINDOW — so the supervisor runs with no
    console of its own. A console-subsystem child spawned from there
    *without* that same flag deadlocks during startup inside an LPC call
    to CSRSS while attaching to the console (three threads parked in
    EventPairLow, ~0.03s of CPU burned over a full minute). The uvicorn
    child hit it every time, so the API never bound, the supervisor's
    health check timed out, and the app surfaced only a generic "did not
    become ready" with no hint at the cause. See supervisor._spawn.

    Deliberately not part of the `running_supervisor` fixture's coverage:
    that fixture inherits this process's console, which is exactly the
    condition under which the bug does *not* reproduce. The whole point
    here is the console-less spawn, so this drives the subprocess itself.

    Asserts against the ready marker, a live HTTP response, and the
    worker's lock file rather than `ps`/`/proc` — all cross-platform, and
    a real HTTP response is stronger evidence than process existence
    anyway: the failure mode was a child that was alive but never bound.
    """
    port = supervisor.DEFAULT_PORT + (os.getpid() % 1000)
    lock_path = tmp_path / "worker.lock"

    env = dict(os.environ)
    env["PROXY_SCALER_SERVER_HOST"] = "127.0.0.1"
    env["PROXY_SCALER_SERVER_PORT"] = str(port)
    env["PROXY_SCALER_DB_PATH"] = str(tmp_path / "test.db")
    env["PROXY_SCALER_WORKER_LOCK_PATH"] = str(lock_path)

    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "proxy_scaler.supervisor"],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        # The whole point of the test — mirrors how Tauri spawns this.
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    captured: list[str] = []

    def _fail(message: str) -> str:
        return f"{message}; supervisor output:\n" + "".join(captured)

    try:
        # Read line by line rather than communicate(): the supervisor runs
        # until stopped, so there's no EOF to wait for. Under the bug this
        # loop simply never sees the marker.
        ready = False
        deadline = time.monotonic() + 120.0  # torch cold start can be slow
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            line = proc.stdout.readline()
            if not line:
                break
            captured.append(line.decode("utf-8", "replace"))
            if supervisor.READY_MARKER in captured[-1]:
                ready = True
                break
        assert ready, _fail("supervisor never reported ready with no console attached")

        resp = requests.get(f"http://127.0.0.1:{port}/api/health", timeout=10)
        assert resp.ok, _fail(f"health endpoint returned {resp.status_code}")

        lock_deadline = time.monotonic() + 30.0
        while time.monotonic() < lock_deadline and not lock_path.exists():
            time.sleep(0.5)
        assert lock_path.exists(), _fail("worker never acquired its lock file")
    finally:
        # SIGTERM is a hard TerminateProcess on Windows, which would skip
        # the supervisor's own child cleanup — close stdin instead, the
        # same graceful trigger the desktop app uses.
        if proc.poll() is None:
            proc.stdin.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        proc.stdout.close()


# --- the worker's recycle exit, through the real monitor loop ----------------


class _FakeChild:
    """A child whose poll() walks a fixed script, then holds the last value."""

    def __init__(self, polls: list[int | None]):
        self._polls = list(polls)
        self.pid = 4242

    def poll(self):
        return self._polls.pop(0) if len(self._polls) > 1 else self._polls[0]


def _run_monitor(monkeypatch, tmp_path: Path, worker_exits: list[int]) -> tuple[int, list[str]]:
    """Run supervisor.main() with fake children: the API never exits, and
    each spawned worker exits with the next code in `worker_exits`. Returns
    main's exit code and the roles spawned, in order."""
    spawned: list[str] = []
    exits = iter(worker_exits)

    def fake_spawn(cmd, *, env=None):
        role = "worker" if "worker" in " ".join(cmd) else "api"
        spawned.append(role)
        return _FakeChild([None]) if role == "api" else _FakeChild([None, next(exits)])

    monkeypatch.setattr(supervisor, "_spawn", fake_spawn)
    monkeypatch.setattr(supervisor, "_wait_for_health", lambda *a, **k: True)
    monkeypatch.setattr(supervisor, "_create_job_object", lambda: None)
    monkeypatch.setattr(supervisor, "_terminate", lambda proc, **k: None)
    monkeypatch.setattr(supervisor, "POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    code = supervisor.main(
        db_path=tmp_path / "test.db",
        worker_lock_path=tmp_path / "worker.lock",
        watch_stdin=False,
    )
    return code, spawned


def test_worker_recycle_exit_respawns_without_shutting_down(monkeypatch, tmp_path, capsys):
    """Exit 75 is the worker asking for a fresh process (DirectML memory),
    not a crash: a new worker starts and the server stays up. The second
    worker's exit 1 (nothing running) is what finally ends this run."""
    code, spawned = _run_monitor(monkeypatch, tmp_path, [supervisor.WORKER_RECYCLE_EXIT_CODE, 1])
    assert spawned == ["api", "worker", "worker"]
    assert code == 1
    assert "worker restarting to release GPU memory." in capsys.readouterr().err


def test_a_crash_code_instead_of_75_shuts_the_server_down(monkeypatch, tmp_path, capsys):
    """Why the recycle exit code has to survive process teardown: ncnn's
    Vulkan instance crashing at exit turned 75 into 0xC0000409, and with
    no task running that reads as a fatal worker crash."""
    code, spawned = _run_monitor(monkeypatch, tmp_path, [0xC0000409])
    assert spawned == ["api", "worker"]
    assert code == 0xC0000409
    assert "worker exited unexpectedly" in capsys.readouterr().err


# --- children's output reaches the supervisor's own streams ------------------


def test_std_streams_for_child_skips_streams_without_a_real_handle(monkeypatch, tmp_path):
    import io

    with (tmp_path / "out.log").open("w") as real:
        monkeypatch.setattr(sys, "stdout", real)
        monkeypatch.setattr(sys, "stderr", io.StringIO())  # no fileno()
        assert supervisor._std_streams_for_child() == {"stdout": real}
    monkeypatch.setattr(sys, "stdout", None)
    assert "stdout" not in supervisor._std_streams_for_child()


@pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NO_WINDOW is Windows-only")
def test_childrens_output_reaches_the_pipe_the_desktop_app_reads(tmp_path: Path) -> None:
    """Spawned the way Tauri spawns the sidecar (no console, stdout/stderr
    piped), with Debug Mode on Only Errors. Each child names itself once
    with a "debug logging (errors only): role=…" line on stderr. Before
    _spawn handed children its own handles, those lines went to each
    child's hidden console: the app's log held the supervisor's lines only,
    so a child's crash traceback could never reach it."""
    import queue
    import threading

    port = supervisor.DEFAULT_PORT + 1 + (os.getpid() % 1000)
    env = dict(os.environ)
    env["PROXY_SCALER_SERVER_HOST"] = "127.0.0.1"
    env["PROXY_SCALER_SERVER_PORT"] = str(port)
    env["PROXY_SCALER_DB_PATH"] = str(tmp_path / "test.db")
    env["PROXY_SCALER_WORKER_LOCK_PATH"] = str(tmp_path / "worker.lock")
    env[debuglog.DEBUG_ENV_VAR] = "errors"

    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "proxy_scaler.supervisor"],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    lines: queue.Queue[str] = queue.Queue()

    def _read() -> None:
        for raw in proc.stdout:
            lines.put(raw.decode("utf-8", "replace"))

    threading.Thread(target=_read, daemon=True).start()
    captured: list[str] = []
    wanted = {"role=supervisor", "role=api", "role=worker"}
    try:
        deadline = time.monotonic() + 120.0  # torch cold start can be slow
        while time.monotonic() < deadline and wanted:
            try:
                line = lines.get(timeout=1.0)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            captured.append(line)
            wanted = {w for w in wanted if not ("errors only" in line and f"{w} " in line)}
        assert not wanted, f"never saw {sorted(wanted)}; output:\n" + "".join(captured)
    finally:
        if proc.poll() is None:
            proc.stdin.close()
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NO_WINDOW is Windows-only")
def test_spawned_child_writes_any_card_name_to_our_stream_as_utf8(monkeypatch, tmp_path):
    """A child's print() lands in the supervisor's own stdout, as UTF-8,
    whatever the card is called. On a pipe Python defaults to cp1252,
    strict: "꞉" (Ratonhnhaké꞉ton) raised UnicodeEncodeError in the worker's
    "Processing task" line, and "û"/"Æ"/"…" reached the app as cp1252 bytes
    it decoded as UTF-8."""
    names = "Ratonhnhaké꞉ton | Lim-Dûl | Æther Vial | 稲妻 | …"
    out_path = tmp_path / "out.log"
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    with out_path.open("w") as out:
        monkeypatch.setattr(sys, "stdout", out)
        proc = supervisor._spawn([sys.executable, "-c", f"print({names!r})"])
        assert proc.wait(timeout=60) == 0
    assert out_path.read_bytes().decode("utf-8").strip() == names
