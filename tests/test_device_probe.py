"""The GPU probe behind GET /api/device, which runs in a child process so a
GPU driver crash can't take the API server down (device_probe.py)."""

from __future__ import annotations

import sys
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from proxy_scaler import device_probe, supervisor
from proxy_scaler.device_probe import RESULT_MARKER, DeviceProbeFailed


@pytest.fixture(autouse=True)
def _fresh_cache():
    device_probe.reset_cache()
    yield
    device_probe.reset_cache()


def _child(code: str):
    """Make run_probe spawn `python -X faulthandler -c code` as its child."""
    return patch.object(
        supervisor,
        "_child_command",
        lambda role: [sys.executable, "-X", "faulthandler", "-c", code],
    )


# A child dying of a native crash, faulthandler traceback and all.
#
# On macOS it is staged rather than real. A real one — any process that
# dies of SIGSEGV — is picked up by the system's crash reporter, which
# files a report and puts up a "Python quit unexpectedly" dialog on the
# developer's screen for every run of these tests. So there the signal is
# ignored underneath faulthandler: its handler still prints the genuine
# "Fatal Python error" traceback, the re-raised signal then does nothing,
# and the child kills itself with SIGKILL, which no crash reporter
# watches. What run_probe sees is the same — that output on stderr, and a
# child killed by a signal.
if sys.platform == "darwin":
    _CRASH = (
        "import faulthandler, os, signal\n"
        "faulthandler.disable()\n"
        "signal.signal(signal.SIGSEGV, signal.SIG_IGN)\n"
        "faulthandler.enable()\n"
        "faulthandler._sigsegv()\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
    )
else:
    _CRASH = "import faulthandler\nfaulthandler._sigsegv()\n"


# --- collect(): what the child reports ---------------------------------------


def test_collect_reports_gpu_when_cuda_available() -> None:
    # Patched at torch's own module: resolve_device() imports torch inside
    # its function body (see upscale.py's module docstring on why).
    with patch("torch.cuda.is_available", return_value=True):
        result = device_probe.collect()
    # `kind` stays exactly "gpu" for every GPU backend — its values are
    # persisted into on-disk cache sidecars, so they can't be widened.
    # `backend` is the additive field the client uses to tell them apart.
    assert {"kind": result["kind"], "backend": result["backend"]} == {
        "kind": "gpu",
        "backend": "cuda",
    }
    assert isinstance(result["vulkan"], bool)


def test_collect_reports_mps_backend_on_apple_silicon() -> None:
    """Apple Silicon must be distinguishable from CUDA: both are `kind:
    "gpu"`, but the client picks a much lighter default model for MPS."""
    with (
        patch("torch.cuda.is_available", return_value=False),
        patch("torch.backends.mps.is_available", return_value=True),
    ):
        result = device_probe.collect()
    assert {"kind": result["kind"], "backend": result["backend"]} == {
        "kind": "gpu",
        "backend": "mps",
    }


def test_collect_reports_cpu_when_no_gpu_available() -> None:
    # torch_directml (a GPU_VARIANT=directml build only) reports any
    # DirectX12 adapter, Nvidia included, so it has to be closed off too
    # where it exists.
    with ExitStack() as stack:
        try:
            import torch_directml  # noqa: F401
        except ImportError:
            pass
        else:
            stack.enter_context(patch("torch_directml.is_available", return_value=False))
        stack.enter_context(patch("torch.cuda.is_available", return_value=False))
        stack.enter_context(patch("torch.backends.mps.is_available", return_value=False))
        result = device_probe.collect()
    assert {"kind": result["kind"], "backend": result["backend"]} == {
        "kind": "cpu",
        "backend": "cpu",
    }


def test_collect_reports_vulkan_and_webgpu_as_their_own_axes() -> None:
    with (
        patch("proxy_scaler.ncnn_backend.vulkan_available", return_value=True),
        patch("proxy_scaler.upscale.backend_available", return_value=True),
    ):
        result = device_probe.collect()
    assert result["vulkan"] is True and result["webgpu"] is True
    with (
        patch("proxy_scaler.ncnn_backend.vulkan_available", return_value=False),
        patch("proxy_scaler.upscale.backend_available", return_value=False),
    ):
        result = device_probe.collect()
    assert result["vulkan"] is False and result["webgpu"] is False


# --- run_probe(): the child process ------------------------------------------


def test_run_probe_returns_the_childs_result_and_passes_its_logs_through(capsys) -> None:
    code = (
        "import json, sys\n"
        "print('  vulkan device: Test GPU (index 0, type 1)')\n"
        "print('a warning', file=sys.stderr)\n"
        f"print({RESULT_MARKER!r} + json.dumps({{'kind': 'gpu', 'backend': 'cuda', "
        "'vulkan': True, 'webgpu': False}))\n"
    )
    with _child(code):
        result = device_probe.run_probe()
    assert result == {"kind": "gpu", "backend": "cuda", "vulkan": True, "webgpu": False}
    out, err = capsys.readouterr()
    assert "vulkan device: Test GPU" in out
    assert RESULT_MARKER not in out
    assert "a warning" in err


def test_run_probe_reports_a_native_crash_with_its_traceback(capsys) -> None:
    """The real failure: a driver crashing natively inside the probe. The
    child's faulthandler output has to reach the server's stderr, which is
    the only place it can be read from on a user's machine."""
    with _child(_CRASH):
        with pytest.raises(DeviceProbeFailed, match="without a result"):
            device_probe.run_probe()
    _, err = capsys.readouterr()
    assert "Fatal Python error" in err
    assert "device probe: GPU probe exited" in err


def test_run_probe_uses_a_result_printed_before_a_crash_and_warns(capsys, caplog) -> None:
    """A driver crashing in its own teardown, after the probe reported
    (ncnn's Vulkan instance did exactly this, 0xC0000409 on every run):
    the result is real and is used, but the crash is logged at WARNING,
    which Debug Mode's Only Errors level keeps."""
    code = (
        "import json\n"
        f"print({RESULT_MARKER!r} + json.dumps({{'kind': 'gpu', 'backend': 'cuda', "
        "'vulkan': True, 'webgpu': True}), flush=True)\n"
    ) + _CRASH
    with caplog.at_level("WARNING", logger="proxy_scaler.device_probe"), _child(code):
        result = device_probe.run_probe()
    assert result == {"kind": "gpu", "backend": "cuda", "vulkan": True, "webgpu": True}
    _, err = capsys.readouterr()
    assert "device probe: GPU probe reported a result, then exited" in err
    assert "Fatal Python error" in err
    assert any(
        r.levelname == "WARNING" and "then exited" in r.getMessage() for r in caplog.records
    )


def test_real_probe_child_exits_cleanly() -> None:
    """The probe child itself must exit 0, not merely print a result: a
    crash on the way out is a bug even when run_probe tolerates it. This
    is the regression test for ncnn's Vulkan teardown (0xC0000409 on an
    Nvidia RTX 5080) and only bites on a machine with a Vulkan GPU."""
    import subprocess

    proc = subprocess.run(
        supervisor._child_command("device-probe"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=device_probe.PROBE_TIMEOUT_S,
    )
    assert RESULT_MARKER in proc.stdout
    assert proc.returncode == 0, (
        f"probe child exited {device_probe._describe_exit(proc.returncode)}\n{proc.stderr}"
    )


def test_run_probe_fails_when_the_child_prints_no_result() -> None:
    with _child("print('nothing useful')\n"):
        with pytest.raises(DeviceProbeFailed):
            device_probe.run_probe()


def test_run_probe_fails_when_the_child_hangs() -> None:
    with _child("import time\ntime.sleep(30)\n"):
        with pytest.raises(DeviceProbeFailed, match="did not finish"):
            device_probe.run_probe(timeout=1)


def test_run_probe_runs_the_real_probe_child() -> None:
    """End to end through the real `-m proxy_scaler.device_probe` child."""
    result = device_probe.run_probe()
    assert result["kind"] in ("gpu", "cpu")
    assert isinstance(result["vulkan"], bool) and isinstance(result["webgpu"], bool)


def test_describe_exit_names_windows_crash_codes_in_hex() -> None:
    assert device_probe._describe_exit(3221225477) == "code 0xC0000005"
    assert device_probe._describe_exit(1) == "code 1"
    assert device_probe._describe_exit(-11) == "killed by signal 11"


# --- probe_device(): once per process ----------------------------------------


def test_probe_device_runs_the_child_once_and_reuses_the_answer() -> None:
    calls = []

    def fake_run_probe():
        calls.append(1)
        return {"kind": "cpu", "backend": "cpu", "vulkan": False, "webgpu": False}

    with patch.object(device_probe, "run_probe", fake_run_probe):
        first = device_probe.probe_device()
        second = device_probe.probe_device()
    assert first == second and len(calls) == 1


def test_probe_device_remembers_a_crash_instead_of_crashing_again() -> None:
    calls = []

    def fake_run_probe():
        calls.append(1)
        raise DeviceProbeFailed("GPU probe exited (code 0xC0000005) without a result")

    with patch.object(device_probe, "run_probe", fake_run_probe):
        for _ in range(3):
            with pytest.raises(DeviceProbeFailed, match="0xC0000005"):
                device_probe.probe_device()
    assert len(calls) == 1
