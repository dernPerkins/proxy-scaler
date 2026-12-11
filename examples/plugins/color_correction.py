"""Colour correction for every exported card: brightness, contrast,
saturation, gamma and per-channel gain.

Copy this file into your plugins folder (see README, "Export plugins") and
edit the numbers below. 1.0 everywhere means "unchanged"; the plugin then
does nothing at all. Uses Pillow only, so it also runs in the desktop app.

Typical home-printer fixes: inkjets on matte card stock often print dark
and muddy — try BRIGHTNESS 1.05 and GAMMA 0.9. A colour cast (everything a
bit green, say) is what the per-channel gains are for: GAIN_G = 0.97.
"""

from __future__ import annotations

from PIL import Image, ImageEnhance

NAME = "Color correction"
PLUGIN_API = 1

# --- Settings ---------------------------------------------------------------

BRIGHTNESS = 1.0  # > 1 lighter, < 1 darker
CONTRAST = 1.0  # > 1 more contrast
SATURATION = 1.0  # > 1 more saturated, 0 = greyscale
GAMMA = 1.0  # < 1 lifts the midtones (lighter), > 1 deepens them

GAIN_R = 1.0  # per-channel multipliers, for a colour cast
GAIN_G = 1.0
GAIN_B = 1.0

# Which exports to correct: "pdf", "zip", or both. Leave "zip" out if you
# send ZIPs to a print shop that colour-manages on its own.
TARGETS = {"pdf", "zip"}

# Whether card-back art (the Back Image) is corrected too.
INCLUDE_BACK_IMAGES = True

# ---------------------------------------------------------------------------


def _lut(gain: float, gamma: float) -> list[int]:
    return [max(0, min(255, round(255 * ((v / 255) ** gamma) * gain))) for v in range(256)]


def _is_neutral() -> bool:
    return all(
        value == 1.0 for value in (BRIGHTNESS, CONTRAST, SATURATION, GAMMA, GAIN_R, GAIN_G, GAIN_B)
    )


def process_card(image: Image.Image, ctx) -> Image.Image | None:
    if ctx.target not in TARGETS or _is_neutral():
        return None
    if ctx.is_back_image and not INCLUDE_BACK_IMAGES:
        return None

    if BRIGHTNESS != 1.0:
        image = ImageEnhance.Brightness(image).enhance(BRIGHTNESS)
    if CONTRAST != 1.0:
        image = ImageEnhance.Contrast(image).enhance(CONTRAST)
    if SATURATION != 1.0:
        image = ImageEnhance.Color(image).enhance(SATURATION)
    if GAMMA != 1.0 or (GAIN_R, GAIN_G, GAIN_B) != (1.0, 1.0, 1.0):
        # One lookup table per channel: a single pass over the pixels.
        image = image.point(_lut(GAIN_R, GAMMA) + _lut(GAIN_G, GAMMA) + _lut(GAIN_B, GAMMA))
    return image
