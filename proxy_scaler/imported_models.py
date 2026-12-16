"""User-imported PyTorch (Spandrel) upscale models — server-owned storage
and child-process validation.

Weights live under `<weights_dir>/imported/<id><ext>` and are indexed in
`proxy_scaler.db` (`imported_models` table) with minted opaque hex IDs
(`imported_<12hex>`). Validation runs in a short-lived CPU child process
(mirroring `device_probe.py`) so `torch` and `spandrel` never need to be
imported in the API server process, and a corrupt or unsupported
checkpoint cannot crash the server.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

IMPORTED_MODEL_PREFIX = "imported_"
IMPORTED_MODEL_ID_RE = re.compile(r"^imported_[0-9a-f]{12}$")
IMPORTED_SUBDIR = "imported"
ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".safetensors", ".pth", ".pt", ".ckpt"})
MAX_MODEL_UPLOAD_BYTES = 1024 * 1024 * 1024  # 1 GiB

VALIDATE_RESULT_MARKER = "PROXY_SCALER_MODEL_VALIDATE:"
VALIDATE_TIMEOUT_S = 180.0

MAX_NAME_LENGTH = 80
MAX_SHORT_LABEL_LENGTH = 20


class ImportedModelError(ValueError):
    """Rejected model import or malformed id — message is user-facing."""


def is_imported_model_id(value: str) -> bool:
    """Whether `value` has the opaque imported-model id shape."""
    return bool(IMPORTED_MODEL_ID_RE.fullmatch((value or "").strip().lower()))


def validate_model_id(model_id: str) -> str:
    """Normalize and validate an imported model id, or raise ImportedModelError."""
    normalized = (model_id or "").strip().lower()
    if not IMPORTED_MODEL_ID_RE.fullmatch(normalized):
        raise ImportedModelError(
            "Imported model id must look like 'imported_<12 hex characters>'."
        )
    return normalized


def mint_model_id() -> str:
    """Mint a new unique opaque id (`imported_<12hex>`, no hyphens)."""
    return f"{IMPORTED_MODEL_PREFIX}{secrets.token_hex(6)}"


def imported_weights_dir(weights_dir: Path | str = "weights") -> Path:
    return Path(weights_dir) / IMPORTED_SUBDIR


def weights_path_for(
    model_id: str,
    filename: str,
    weights_dir: Path | str = "weights",
) -> Path:
    """Resolved on-disk path for an imported model's weights file.

    Rejects path traversal and ensures `filename` is a bare basename.
    """
    validated_id = validate_model_id(model_id)
    base_name = Path(filename or "").name
    if not base_name or base_name != filename or not base_name.startswith(validated_id):
        raise ImportedModelError(f"Invalid imported weights filename: {filename!r}")
    ext = Path(base_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ImportedModelError(f"Unsupported weights extension: {ext!r}")
    return imported_weights_dir(weights_dir) / base_name


def validate_extension(filename: str) -> str:
    """Return the normalized lowercase extension, or raise ImportedModelError."""
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise ImportedModelError(
            f"Unsupported model file format {ext or '(none)'}. Supported PyTorch formats: {allowed}."
        )
    return ext


def derive_display_name(original_filename: str) -> str:
    """Turn an uploaded filename into a readable default display name."""
    stem = Path(original_filename or "").stem
    cleaned = re.sub(r"[_]+", " ", stem)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return "Imported Model"
    return cleaned[:MAX_NAME_LENGTH].strip() or "Imported Model"


def derive_short_label(name: str) -> str:
    """Compact badge text derived from the model's display name."""
    cleaned = re.sub(r"\s+", " ", (name or "").strip())
    if not cleaned:
        return "Imported"
    if len(cleaned) <= 12:
        return cleaned
    return cleaned[:12].rstrip()


def inspect_model_file(path: Path) -> dict[str, Any]:
    """Load `path` with Spandrel on CPU and verify it is a supported RGB
    single-pass image model. Runs inside the `validate-model` child process
    (and directly in unit tests).
    """
    import torch
    from spandrel import ImageModelDescriptor, ModelLoader

    if not path.is_file():
        raise ImportedModelError(f"Weights file not found: {path}")

    try:
        descriptor = ModelLoader(device=torch.device("cpu")).load_from_file(str(path))
    except Exception as exc:  # noqa: BLE001
        detail = str(exc).strip()
        raise ImportedModelError(
            "Could not load this file as a supported PyTorch super-resolution model. "
            "Only single-file Spandrel architectures (such as ESRGAN, SPAN, RCAN, DAT, HAT, "
            "or SwinIR) are supported; multi-component diffusion pipelines (such as Kandinsky) "
            f"are not supported. ({detail or exc.__class__.__name__})"
        ) from exc

    if not isinstance(descriptor, ImageModelDescriptor):
        raise ImportedModelError(
            "This file is not a supported image-to-image super-resolution model."
        )

    in_ch = int(descriptor.input_channels)
    out_ch = int(descriptor.output_channels)
    if in_ch != 3 or out_ch != 3:
        raise ImportedModelError(
            f"Only 3-channel RGB image models are supported (this model uses "
            f"{in_ch} input / {out_ch} output channels)."
        )

    scale = int(descriptor.scale)
    if scale < 1:
        raise ImportedModelError(f"Unsupported model scale factor: {scale}.")

    arch_id = getattr(getattr(descriptor, "architecture", None), "id", None) or "PyTorch"
    return {
        "architecture": str(arch_id),
        "scale": scale,
        "input_channels": in_ch,
        "output_channels": out_ch,
    }


def main(argv: list[str] | None = None) -> int:
    """Child entry point: inspect a weights file and emit one JSON marker line."""
    from proxy_scaler import debuglog

    debuglog.setup("validate-model")
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(
            VALIDATE_RESULT_MARKER
            + json.dumps({"ok": False, "error": "Expected a single model file path."}),
            flush=True,
        )
        return 2

    target = Path(args[0])
    try:
        info = inspect_model_file(target)
    except ImportedModelError as exc:
        print(
            VALIDATE_RESULT_MARKER + json.dumps({"ok": False, "error": str(exc)}),
            flush=True,
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(
            VALIDATE_RESULT_MARKER
            + json.dumps({"ok": False, "error": f"Validation failed: {exc}"}),
            flush=True,
        )
        return 0

    print(
        VALIDATE_RESULT_MARKER + json.dumps({"ok": True, **info}),
        flush=True,
    )
    return 0


def validate_model_file(
    path: Path, timeout: float = VALIDATE_TIMEOUT_S
) -> dict[str, Any]:
    """Validate an uploaded weights file in a short-lived CPU child process.

    Raises ImportedModelError with a user-facing reason if validation fails,
    times out, or the child crashes.
    """
    from proxy_scaler.supervisor import IS_WINDOWS, _child_command

    kwargs: dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    try:
        proc = subprocess.run(
            _child_command("validate-model", [str(path)]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        log.warning("model validation timed out after %.0fs for %s", timeout, path)
        raise ImportedModelError(
            f"Model validation did not finish within {timeout:.0f}s."
        ) from exc

    result: dict[str, Any] | None = None
    for line in proc.stdout.splitlines():
        if line.startswith(VALIDATE_RESULT_MARKER):
            try:
                parsed = json.loads(line[len(VALIDATE_RESULT_MARKER) :])
                if isinstance(parsed, dict):
                    result = parsed
            except ValueError:
                result = None

    if proc.stderr:
        log.debug("validate-model stderr for %s: %s", path.name, proc.stderr.strip())

    if result is None:
        raise ImportedModelError(
            f"Model validation failed unexpectedly (exit code {proc.returncode})."
        )
    if not result.get("ok"):
        raise ImportedModelError(
            str(result.get("error") or "Model validation failed.")
        )
    return {
        "architecture": str(result["architecture"]),
        "scale": int(result["scale"]),
        "input_channels": int(result["input_channels"]),
        "output_channels": int(result["output_channels"]),
    }


if __name__ == "__main__":
    sys.exit(main())
