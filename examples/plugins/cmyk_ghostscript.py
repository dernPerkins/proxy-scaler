"""Converts the finished PDF to CMYK with Ghostscript, for print shops that
want CMYK files.

Needs Ghostscript installed on the machine that generates the PDF
(`gs` on Linux/macOS, `gswin64c` on Windows, found on PATH). Without it the
plugin leaves the PDF as it is and logs a warning, so a missing install
never breaks an export.

This only touches the PDF, never the ZIP export. Converting changes
colours (RGB-to-CMYK is lossy, bright greens and blues suffer most), so
compare a test print before keeping it on.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

NAME = "CMYK (Ghostscript)"
PLUGIN_API = 1

# How long one conversion may take before it's abandoned, in seconds. A
# 1200 DPI deck is a large file; Ghostscript re-encodes every image in it.
TIMEOUT_S = 600

log = logging.getLogger(__name__)


def _ghostscript() -> str | None:
    for name in ("gs", "gswin64c", "gswin32c"):
        found = shutil.which(name)
        if found:
            return found
    return None


def process_pdf(data: bytes, ctx) -> bytes | None:
    gs = _ghostscript()
    if gs is None:
        log.warning("CMYK plugin: Ghostscript not found on PATH, PDF left in RGB")
        return None
    with tempfile.TemporaryDirectory(prefix="proxy-scaler-cmyk-") as tmp:
        src = Path(tmp) / "in.pdf"
        dst = Path(tmp) / "out.pdf"
        src.write_bytes(data)
        subprocess.run(
            [
                gs,
                "-dBATCH",
                "-dNOPAUSE",
                "-dQUIET",
                "-dSAFER",
                "-sDEVICE=pdfwrite",
                "-sColorConversionStrategy=CMYK",
                "-sProcessColorModel=DeviceCMYK",
                # Keep the images as Proxy Scaler encoded them: no
                # downsampling to Ghostscript's default resolutions.
                "-dDownsampleColorImages=false",
                "-dDownsampleGrayImages=false",
                "-dDownsampleMonoImages=false",
                f"-sOutputFile={dst}",
                str(src),
            ],
            check=True,
            timeout=TIMEOUT_S,
        )
        return dst.read_bytes()
