"""GET /api/device's GPU probe, run in a short-lived child process.

The probe loads torch (CUDA / MPS / DirectML), initializes a Vulkan
instance through ncnn, and imports ONNX Runtime's WebGPU build — all
GPU-driver code. Run inside the API server, a driver or a Vulkan layer
that crashes natively (an access violation, which no try/except can
catch) took the whole API process down with it, and the supervisor then
shut everything down. That was a real report: a user's server died a few
seconds after every launch, which looked like the card database import
failing because that was what they clicked first.

In a child, the same crash costs only the probe: /api/device answers
503, the client keeps its mode-based default-model guess (it already
treats a failed probe that way), and the server stays up. The child runs
with faulthandler on, so a native crash still prints the Python stack
that reached it to the server's stderr.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from typing import Any

log = logging.getLogger(__name__)

# The child's one line of real output, picked out from whatever the
# backends print alongside it (select_vulkan_device logs its choice).
RESULT_MARKER = "PROXY_SCALER_DEVICE:"
# torch's cold import alone is tens of seconds on a Windows GPU box, so
# this is generous; it exists only so a wedged driver can't hang the
# request forever.
PROBE_TIMEOUT_S = 180.0


class DeviceProbeFailed(RuntimeError):
    """The probe child crashed, hung, or printed no result."""


def collect() -> dict[str, Any]:
    """The probe itself, run in-process. Only the child calls this
    outside of tests."""
    from proxy_scaler.ncnn_backend import vulkan_available
    from proxy_scaler.upscale import (
        Backend,
        backend_available,
        device_backend,
        device_kind,
        resolve_device,
    )

    device = resolve_device()
    return {
        "kind": device_kind(device),
        "backend": device_backend(device),
        # Separate axis: the Vulkan models don't go through torch at all.
        "vulkan": vulkan_available(),
        "webgpu": backend_available(Backend.ONNX),
    }


def main() -> int:
    """Child entry point: probe, then print the result line."""
    from proxy_scaler import debuglog

    # Idempotent: a frozen build already set this up in frozen_main.
    debuglog.setup("device-probe")
    started = time.monotonic()
    result = collect()
    log.debug("probe result after %.2fs: %s", time.monotonic() - started, result)
    sys.stdout.flush()
    print(RESULT_MARKER + json.dumps(result), flush=True)
    # collect() created ncnn's Vulkan instance, and leaving it for process
    # exit is what crashed this child on Nvidia (see ncnn_backend's
    # "Vulkan instance lifetime"). atexit would also release it; doing it
    # here, after the result is out, keeps the release inside the probe's
    # own logged run.
    from proxy_scaler.ncnn_backend import release_vulkan

    release_vulkan()
    return 0


def _describe_exit(code: int) -> str:
    # Windows reports NTSTATUS crash codes as large unsigned ints; hex is
    # what anyone searching for them will recognize (0xC0000005 is an
    # access violation). POSIX reports a fatal signal as a negative code.
    if code < 0:
        return f"killed by signal {-code}"
    if code > 0xFFFF:
        return f"code 0x{code:08X}"
    return f"code {code}"


def run_probe(timeout: float = PROBE_TIMEOUT_S) -> dict[str, Any]:
    """Run the probe in a child and return its result. Raises
    DeviceProbeFailed if the child hangs, or exits without printing a
    result (a crash before the result is one). A result followed by a bad
    exit is returned, with a warning.
    The child's own output is passed through to this process's stdout
    and stderr, so it lands in the same log it always did."""
    from proxy_scaler.supervisor import IS_WINDOWS, _child_command

    kwargs: dict[str, Any] = {}
    if IS_WINDOWS:
        # Required, not cosmetic: a console child of a windowless parent
        # deadlocks attaching a console — see supervisor._spawn.
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            _child_command("device-probe"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        log.warning("device probe timed out after %.0fs", timeout)
        raise DeviceProbeFailed(f"GPU probe did not finish within {timeout:.0f}s") from exc

    result: dict[str, Any] | None = None
    for line in proc.stdout.splitlines():
        if line.startswith(RESULT_MARKER):
            try:
                result = json.loads(line[len(RESULT_MARKER):])
            except ValueError:
                result = None
        else:
            print(line)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
        if not proc.stderr.endswith("\n"):
            sys.stderr.write("\n")
    sys.stdout.flush()
    sys.stderr.flush()

    if proc.returncode != 0 and isinstance(result, dict):
        # The probe finished and reported, then died on the way out: a
        # driver crashing in its own teardown (what the Vulkan release in
        # main() fixes for ncnn). The result describes hardware that
        # worked, so it is used, but the crash is a WARNING, which Debug
        # Mode's Only Errors level keeps: never a quiet success.
        message = (
            f"GPU probe reported a result, then exited ({_describe_exit(proc.returncode)}); "
            "using the result"
        )
        print(f"device probe: {message}", file=sys.stderr, flush=True)
        log.warning("device probe: %s: %s", message, result)
        return result
    if proc.returncode != 0 or not isinstance(result, dict):
        message = f"GPU probe exited ({_describe_exit(proc.returncode)}) without a result"
        print(f"device probe: {message}", file=sys.stderr, flush=True)
        log.debug(
            "device probe failed: returncode=%s parsed_result=%r", proc.returncode, result
        )
        raise DeviceProbeFailed(message)
    log.debug("device probe result: %s", result)
    return result


_lock = threading.Lock()
_cached: dict[str, Any] | DeviceProbeFailed | None = None


def probe_device() -> dict[str, Any]:
    """The probe result, run at most once per process: each run pays
    torch's cold import, and a probe that crashed will crash again, so a
    failure is remembered too. Concurrent callers wait for the one run."""
    global _cached
    with _lock:
        if _cached is None:
            try:
                _cached = run_probe()
            except DeviceProbeFailed as exc:
                _cached = exc
        if isinstance(_cached, DeviceProbeFailed):
            raise DeviceProbeFailed(str(_cached))
        return dict(_cached)


def reset_cache() -> None:
    """Tests only."""
    global _cached
    with _lock:
        _cached = None


if __name__ == "__main__":
    sys.exit(main())
