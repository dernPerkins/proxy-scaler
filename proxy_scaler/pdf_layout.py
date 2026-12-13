"""Print-sheet PDF layout: bleed extension, cut guides, grid pagination.

Pure logic, no Streamlit dependency — mirrors the pipeline.py/decklist.py
separation used elsewhere in this codebase.
"""

from __future__ import annotations

import dataclasses
import functools
import io
import math
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import numpy as np
from fpdf import FPDF
from PIL import Image, ImageDraw

from .decklist import BackCard, DeckEntry, FaceOverride
from .dpi import (
    CARD_HEIGHT_MM,
    CARD_WIDTH_MM,
    CUSTOM_SOURCE_MODEL,
    MM_PER_IN,
    ORIGINAL_MODEL,
    bled_target_pixels,
    target_pixels,
)
from .pipeline import FaceResult, _resize_to_dpi, group_by_face
from .edge_extend import corner_radius_px, extend_edges

# fpdf2 embeds raw PIL images losslessly (FlateDecode/zlib), which compresses
# photographic card art poorly (~1.5-3x) and produces huge files — a 9-card
# page of 1200 DPI art can run 70+MB that way. Pre-encoding to JPEG lets
# fpdf2 take its fast DCTDecode passthrough path instead: far smaller files,
# and large embedded images are less likely to trigger a PDF viewer's own
# performance-driven downsampling (which can look like pixelation even
# though the underlying pixel data is untouched).
#
# Quality 98 is as near lossless as JPEG usefully gets: measured on 1200
# DPI cards, no pixel is more than 11 levels (of 255) from the source and
# the average is under 1, at ~6.6MB a card — where true lossless is ~22MB
# and quality 100 nearly doubles the size for the last half a level. The
# art is not ours to degrade, so the bytes are spent. Shared by the JPG
# page images (api/routers/pdf.py), which are these same pages.
_JPEG_QUALITY = 98
# What the card-image ZIP export has always used; it is not a print sheet
# and keeps its own setting.
CARD_EXPORT_JPEG_QUALITY = 92
# Full colour resolution (4:4:4). Pillow's default at this quality halves
# it in both directions (4:2:0), which is where most of a JPEG's colour
# error comes from: saturated edges — red text on black, a coloured frame
# line — bleed into their neighbours. Measured on 1200 DPI cards at
# quality 92, keeping it costs ~27% more bytes and halves the worst pixel
# error.
_JPEG_SUBSAMPLING = 0
BLEED_MM = 1.0

# CARD_WIDTH_MM / CARD_HEIGHT_MM / MM_PER_IN live in dpi.py (imported above)
# so the mm trim box and the pixel raster can't drift apart.


def _pt_to_mm(pt: float) -> float:
    """A length in PDF points (1/72 in), such as a guide's stroke width, in mm."""
    return pt / 72 * MM_PER_IN


# Portrait-native (width, height) — a starting point for the UI's page-size
# preset dropdown; actual page dimensions are freely user-editable from here.
PAGE_SIZE_PRESETS_MM: dict[str, tuple[float, float]] = {
    "letter": (215.9, 279.4),
    "a4": (210.0, 297.0),
    "a3": (297.0, 420.0),
}


class FlipEdge(str, Enum):
    """Which edge a duplex printer turns the sheet on. It decides which
    axis a Back Page mirrors, and it must match the printer's own duplex
    setting or every card gets someone else's back.

    Which axis that is depends on the page's orientation, because "long
    edge" names a physical edge of the paper, not a direction: a portrait
    sheet's long edges are its left and right sides, so flipping on them
    turns the sheet about a vertical axis and mirrors COLUMNS; a landscape
    sheet's long edges are top and bottom, so the same setting mirrors
    ROWS. See mirror_page_index.
    """

    LONG = "long"
    SHORT = "short"


class ReverseFill(str, Enum):
    """What goes on a Reverse that has no Back Face of its own.

    BACK_IMAGE prints the project's Selected Back there. BLANK prints
    nothing, leaving that side of the card empty — which is the whole
    point of it: someone printing a deck for its double-faced cards wants
    those transform sides on their own backs and does not want (or have)
    a card back for everything else.

    BLANK still emits the Back Page. The page has to exist for the sheet
    to stay in register: drop it and every later Front Page pairs with the
    wrong Back Page.
    """

    BACK_IMAGE = "back_image"
    BLANK = "blank"


class PageOrder(str, Enum):
    """DUPLEX (front 1, back 1, front 2, back 2, ...) is what a duplex
    printer driver expects, and is named for the thing the user is
    actually doing rather than for the interleaving that implements it.
    FRONTS_THEN_BACKS emits every Front Page first, then every Back Page in
    matching order, for hand-feeding a stack back through a single-sided
    printer. Mirroring applies to both: it is about how paper physically
    turns over, not about what order the pages come out in.
    """

    DUPLEX = "duplex"
    FRONTS_THEN_BACKS = "fronts_then_backs"


@dataclass(frozen=True)
class GuideVisibility:
    """Which guides to draw, per guide kind and per page kind.

    Stored as HIDE flags rather than show flags so the wire format, the
    stored setting, and the checkbox the user actually ticks all share one
    polarity — there is no `not` anywhere between the UI and here to invert
    by accident.

    The Back Page defaults are `True` (hidden) while the Front Page
    defaults are `False`. That asymmetry is deliberate and is NOT just
    "preserve the old behaviour": you cut a duplex sheet against the guides
    on its front, so guides on the back are ink you cannot use, printed on
    the side of the card that shows.
    """

    hide_card_guides_front: bool = False
    hide_page_guides_front: bool = False
    hide_card_guides_back: bool = True
    hide_page_guides_back: bool = True

# --- Registration marks (electronic cutters) -------------------------------
#
# Silhouette "Type 1" registration marks: a filled 5mm square in the
# top-left corner and L-shaped brackets in the top-right and bottom-left
# corners, each L's arms pointing in toward the page centre. The newer
# four-mark machines use an L in every corner instead — no square. The cutter's optical scanner
# finds these to align its cut file with the printed sheet, so the geometry
# is fixed here rather than user-editable: Silhouette Studio never scales
# the square, and the length/thickness below are what the UI tells users to
# enter in Studio. Thickness is Studio's maximum — faint or thin marks are
# the most common cause of "registration failed".
REG_SQUARE_MM = 5.0
REG_ARM_MM = 8.89  # 0.35 in
REG_THICKNESS_MM = 1.0  # 0.039 in, Silhouette Studio's maximum
# Clearance around every mark that must carry no other ink. Studio hatches
# a zone around each mark and the scanner cannot read through printed
# content there — a stray page guide in that zone fails the whole sheet.
REG_KEEP_OUT_MM = 3.0
REG_INSET_MIN_MM = 5.0
REG_INSET_DEFAULT_MM = 10.0  # Studio's "Standard" inset, 0.394 in
# The corner radius a cut file rounds each card's trim box to, and the
# rounded Card Guides' arc: the physical card's 2.5mm (Beta onward).
# Scryfall's alpha mask draws it a little rounder, ~2.7mm, so a 2.5mm die
# keeps ~0.08mm of edge-extended bleed at the diagonal — harmless, where
# any guide radius larger than the die's leaves guide ink on the card.
# (It was 1/8 in, 3.175mm, and did exactly that.)
CARD_CORNER_RADIUS_MM = 2.5
# Limited Edition Alpha's rounder die. Scryfall draws it at 4.42mm against
# 2.74mm for Beta onward; the same ratio on the physical 2.5mm gives 4.0mm.
ALPHA_CORNER_RADIUS_MM = 4.0
ALPHA_SET_CODE = "lea"


class CutterMarkStyle(str, Enum):
    THREE_POINT = "three_point"  # Cameo 4/5, Portrait: square + two L's
    FOUR_POINT = "four_point"  # Cameo 5α, Pro MK II: an L in all four corners


class CutterOrientation(str, Enum):
    """Which way the sheet is loaded into the cutter. Independent of the
    page's own orientation, which only says how it went through the
    printer: a portrait sheet can be loaded landscape into a Cameo, and the
    marks then have to be laid out for the landscape frame the cutter
    sees. See cutter_frame for the rotation convention."""

    PORTRAIT = "portrait"
    LANDSCAPE = "landscape"


@dataclass(frozen=True)
class Rect:
    """An axis-aligned box in mm, y down — page coordinates unless a
    function says otherwise."""

    x: float
    y: float
    w: float
    h: float

    @property
    def x1(self) -> float:
        return self.x + self.w

    @property
    def y1(self) -> float:
        return self.y + self.h

    def inflated(self, d: float) -> Rect:
        return Rect(self.x - d, self.y - d, self.w + 2 * d, self.h + 2 * d)


def rects_overlap(a: Rect, b: Rect) -> bool:
    """Strictly positive overlap area — boxes that merely touch don't count."""
    eps = 1e-9
    return (
        min(a.x1, b.x1) - max(a.x, b.x) > eps
        and min(a.y1, b.y1) - max(a.y, b.y) > eps
    )


@dataclass(frozen=True)
class RegistrationMarks:
    """The cutter registration marks a sheet carries. Same per-page-kind
    polarity as GuideVisibility, for the same reason: `hide_back` defaults
    True because the marks only matter on the side you cut from, and the
    back is the side of the card that shows."""

    style: CutterMarkStyle = CutterMarkStyle.THREE_POINT
    orientation: CutterOrientation = CutterOrientation.PORTRAIT
    inset_mm: float = REG_INSET_DEFAULT_MM
    hide_front: bool = False
    hide_back: bool = True

    def drawn_on(self, *, is_back: bool) -> bool:
        return not self.hide_back if is_back else not self.hide_front


def page_orientation(page_w_mm: float, page_h_mm: float) -> CutterOrientation:
    """Same rule PageLayout.orientation uses: a square page is portrait."""
    return CutterOrientation.PORTRAIT if page_h_mm >= page_w_mm else CutterOrientation.LANDSCAPE


def cutter_frame(
    page_w_mm: float, page_h_mm: float, orientation: CutterOrientation
) -> tuple[float, float, bool]:
    """(width, height, rotated) of the frame the cutter sees the sheet in.

    When the requested orientation matches the page's own, the frame is the
    page and nothing rotates. When it differs, the convention — chosen
    here once, and relied on by the PDF marks, the preview and the cut file
    alike — is that the sheet is loaded turned 90° CLOCKWISE: the page's
    bottom-left corner becomes the cutter's top-left, where the square
    goes. The user never has to know which way round: they load the sheet
    with the square mark top-left, and everything else follows from that.
    """
    if orientation is page_orientation(page_w_mm, page_h_mm):
        return page_w_mm, page_h_mm, False
    return page_h_mm, page_w_mm, True


def cutter_rect_to_page(rect: Rect, page_w_mm: float, page_h_mm: float, rotated: bool) -> Rect:
    """A cutter-frame box in page coordinates (see cutter_frame)."""
    if not rotated:
        return rect
    return Rect(rect.y, page_h_mm - rect.x - rect.w, rect.h, rect.w)


def page_rect_to_cutter(rect: Rect, page_w_mm: float, page_h_mm: float, rotated: bool) -> Rect:
    """Inverse of cutter_rect_to_page — a page box in cutter coordinates."""
    if not rotated:
        return rect
    return Rect(page_h_mm - rect.y - rect.h, rect.x, rect.h, rect.w)


def _mark_rects_in_frame(
    frame_w: float, frame_h: float, *, style: CutterMarkStyle, inset_mm: float
) -> list[Rect]:
    """The filled rectangles that make up the marks, in the cutter frame.
    Each L is two overlapping bars (harmless — both solid black). Every mark
    lies entirely inside the inset boundary: the square's outer corner and
    each L's outer vertex sit exactly `inset_mm` from their two edges."""
    i, a, t = inset_mm, REG_ARM_MM, REG_THICKNESS_MM
    if style is CutterMarkStyle.FOUR_POINT:
        # Top-left L: arms run right and down.
        rects = [Rect(i, i, a, t), Rect(i, i, t, a)]
    else:
        rects = [Rect(i, i, REG_SQUARE_MM, REG_SQUARE_MM)]
    rects += [
        # Top-right L: arms run left and down from the corner vertex.
        Rect(frame_w - i - a, i, a, t),
        Rect(frame_w - i - t, i, t, a),
        # Bottom-left L: arms run right and up.
        Rect(i, frame_h - i - t, a, t),
        Rect(i, frame_h - i - a, t, a),
    ]
    if style is CutterMarkStyle.FOUR_POINT:
        # Bottom-right L: arms run left and up.
        rects.append(Rect(frame_w - i - a, frame_h - i - t, a, t))
        rects.append(Rect(frame_w - i - t, frame_h - i - a, t, a))
    return rects


def _mark_bboxes_in_frame(
    frame_w: float, frame_h: float, *, style: CutterMarkStyle, inset_mm: float
) -> list[Rect]:
    """One bounding box per mark (not per bar), in the cutter frame."""
    i, a = inset_mm, REG_ARM_MM
    boxes = [
        Rect(i, i, a, a) if style is CutterMarkStyle.FOUR_POINT else Rect(i, i, REG_SQUARE_MM, REG_SQUARE_MM),
        Rect(frame_w - i - a, i, a, a),
        Rect(i, frame_h - i - a, a, a),
    ]
    if style is CutterMarkStyle.FOUR_POINT:
        boxes.append(Rect(frame_w - i - a, frame_h - i - a, a, a))
    return boxes


def registration_mark_rects(
    page_w_mm: float, page_h_mm: float, marks: RegistrationMarks
) -> list[Rect]:
    """The filled black rectangles to draw, in PAGE coordinates. Depends on
    the page size and the marks alone — never on the grid or its offsets,
    so front and back pages carry identical marks."""
    fw, fh, rotated = cutter_frame(page_w_mm, page_h_mm, marks.orientation)
    return [
        cutter_rect_to_page(r, page_w_mm, page_h_mm, rotated)
        for r in _mark_rects_in_frame(fw, fh, style=marks.style, inset_mm=marks.inset_mm)
    ]


def registration_mark_bboxes(
    page_w_mm: float, page_h_mm: float, marks: RegistrationMarks
) -> list[Rect]:
    fw, fh, rotated = cutter_frame(page_w_mm, page_h_mm, marks.orientation)
    return [
        cutter_rect_to_page(r, page_w_mm, page_h_mm, rotated)
        for r in _mark_bboxes_in_frame(fw, fh, style=marks.style, inset_mm=marks.inset_mm)
    ]


def registration_keep_out(
    page_w_mm: float, page_h_mm: float, marks: RegistrationMarks
) -> list[Rect]:
    """The zones (page coordinates) that must carry no ink but the mark."""
    return [b.inflated(REG_KEEP_OUT_MM) for b in registration_mark_bboxes(page_w_mm, page_h_mm, marks)]


def registration_conflict(layout: PageLayout, keep_out: list[Rect]) -> bool:
    """Does any card's bled box intrude on a keep-out zone? A warning, not
    an error, like the grid-overflow check: the marks stay where the cutter
    expects them and the user is told to change the grid."""
    for row in range(layout.rows):
        for col in range(layout.cols):
            card = Rect(
                layout.margin_x_mm + col * layout.cell_w_mm,
                layout.margin_y_mm + row * layout.cell_h_mm,
                layout.bled_card_w_mm,
                layout.bled_card_h_mm,
            )
            if any(rects_overlap(card, zone) for zone in keep_out):
                return True
    return False


def _clip_edge_segment(
    start: float,
    end: float,
    cross_lo: float,
    cross_hi: float,
    keep_out: Sequence[Rect],
    *,
    vertical: bool,
    from_edge: bool,
) -> tuple[float, float] | None:
    """Shorten one page guide so it never enters a keep-out zone.

    A page guide is axis-aligned and runs between a page edge and the grid;
    `start < end` are its coordinates along its own axis, and
    `[cross_lo, cross_hi]` is its stroke's extent across it. `from_edge`
    says the segment begins at the page edge (top/left) rather than ending
    at one (bottom/right). Any zone the stroke crosses cuts the segment
    back to the zone's far side, so nothing survives between the page edge
    and the mark — a stub of black line there is exactly what confuses the
    scanner. Returns None when nothing is left.
    """
    for zone in keep_out:
        cross0, cross1 = (zone.x, zone.x1) if vertical else (zone.y, zone.y1)
        along0, along1 = (zone.y, zone.y1) if vertical else (zone.x, zone.x1)
        if cross1 <= cross_lo or cross0 >= cross_hi:
            continue
        if along1 <= start or along0 >= end:
            continue
        if from_edge:
            start = max(start, along1)
        else:
            end = min(end, along0)
    return (start, end) if start < end else None


def _draw_registration_marks(
    pdf: FPDF | _RasterCanvas, page_w_mm: float, page_h_mm: float, marks: RegistrationMarks
) -> None:
    """Solid black, filled (no stroke): a stroked outline would pick up the
    guide line width and blur the mark's edge the scanner locks on to."""
    pdf.set_fill_color(0, 0, 0)
    for r in registration_mark_rects(page_w_mm, page_h_mm, marks):
        pdf.rect(r.x, r.y, r.w, r.h, style="F")


# Outer guide lines run from the page edge to the card grid block — full,
# dark, and continuous by default (there's no card content there to
# obscure, and a continuous line is what you actually align a paper cutter
# against).
_OUTER_LINE_COLOR = (0, 0, 0)

# Inner crop marks sit at each card's own trim corner — a small green "+".
# All of these are defaults only — every one is user-configurable on
# PageLayout: 0.75pt (a print/PDF point, not a screen pixel) wide and
# 2.75mm long out of the box, and Page Guides share the default width.
_MARK_LENGTH_MM = 2.75
_MARK_WIDTH_PT = 0.75
_MARK_COLOR = (0, 170, 80)


class GuideLine(str, Enum):
    SOLID = "solid"
    DASHED = "dashed"


class GuideCorners(str, Enum):
    # "square": a "+" at each trim corner. "rounded": a quarter arc that
    # follows the card's own rounded corner (CARD_CORNER_RADIUS_MM), with a
    # straight tail along each edge — Card Guides only.
    SQUARE = "square"
    ROUNDED = "rounded"


class CornerRadius(str, Enum):
    """The corner the rounded Card Guides and cut-file trim boxes follow —
    the one the user's die or punch cuts. "modern": every card at
    CARD_CORNER_RADIUS_MM, what an ordinary die cuts. "alpha_cards":
    Limited Edition Alpha printings at ALPHA_CORNER_RADIUS_MM, the rest
    modern, for someone who owns an Alpha die. "all_cards": every card at
    Alpha's. "custom": every card at GuideStyle.custom_corner_radius_mm."""

    MODERN = "modern"
    ALPHA_CARDS = "alpha_cards"
    ALL_CARDS = "all_cards"
    CUSTOM = "custom"


def hex_to_rgb(color: str) -> tuple[int, int, int]:
    """Parse "#RRGGBB" into (r, g, b). The API validates the shape; this
    raises on anything else rather than guessing."""
    value = color.removeprefix("#")
    if len(value) != 6:
        raise ValueError(f"Expected a #RRGGBB color, got {color!r}")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(*rgb)


@dataclass(frozen=True)
class GuideStyle:
    """How the guides look, as set in the Guides section: colours, line
    and corner styles, the corner radius and the Card Guide offset. None of
    it moves a card. resolve_page_layout passes it through unchanged apart
    from capping card_guide_offset_mm to fit the bleed. The guides' widths
    and the Card Guides' length stay on PageLayout itself: every server
    understands those, and the offset cap is worked out from the width."""

    card_guide_color: tuple[int, int, int] = _MARK_COLOR
    page_guide_color: tuple[int, int, int] = _OUTER_LINE_COLOR
    card_guide_line: GuideLine = GuideLine.SOLID
    page_guide_line: GuideLine = GuideLine.SOLID
    card_guide_corners: GuideCorners = GuideCorners.SQUARE
    corner_radius: CornerRadius = CornerRadius.MODERN
    custom_corner_radius_mm: float = CARD_CORNER_RADIUS_MM
    # How far Card Guides sit out from the trim line, onto the bleed. On a
    # PageLayout it is already limited so the stroke stays on the bleed
    # (see resolve_page_layout).
    card_guide_offset_mm: float = 0.0


@dataclass(frozen=True)
class PageLayout:
    orientation: str  # derived, display-only: "portrait" or "landscape"
    page_w_mm: float
    page_h_mm: float
    cols: int
    rows: int
    bleed_mm: float
    spacing_x_mm: float
    spacing_y_mm: float
    bled_card_w_mm: float  # CARD_WIDTH_MM + 2*bleed_mm
    bled_card_h_mm: float
    cell_w_mm: float  # bled_card_w_mm + spacing_x_mm — grid stride
    cell_h_mm: float
    margin_x_mm: float  # auto-centered, plus any position-adjustment offset
    margin_y_mm: float
    grid_w_mm: float  # so callers can warn (not block) if this exceeds the page
    grid_h_mm: float
    guide_width_pt: float  # Card Guides
    guide_length_mm: float  # Card Guides' arm/tail length
    cards_per_page: int
    page_guide_width_pt: float = _MARK_WIDTH_PT
    guides: GuideStyle = dataclasses.field(default_factory=GuideStyle)


def resolve_page_layout(
    *,
    page_w_mm: float,
    page_h_mm: float,
    cols: int,
    rows: int,
    bleed_mm: float = BLEED_MM,
    spacing_x_mm: float = 0.0,
    spacing_y_mm: float = 0.0,
    offset_x_mm: float = 0.0,
    offset_y_mm: float = 0.0,
    guide_width_pt: float = _MARK_WIDTH_PT,
    guide_length_mm: float = _MARK_LENGTH_MM,
    page_guide_width_pt: float | None = None,
    guides: GuideStyle = GuideStyle(),
) -> PageLayout:
    """Resolve a full print-grid geometry from freely user-configurable
    dimensions. Does NOT raise if the grid doesn't fit the page — unlike
    named-paper-size layouts, a custom offset can deliberately push the grid
    near or past an edge (e.g. to work around a specific printer's feed
    quirk); callers should check `grid_w_mm`/`grid_h_mm` against
    `page_w_mm`/`page_h_mm` themselves and surface a non-blocking warning.

    `page_guide_width_pt` defaults to the Card Guides' width — the two
    kinds shared one width before they could be set apart.

    `guides.card_guide_offset_mm` is silently limited so the whole Card Guide
    stroke stays on the bleed: at most `bleed_mm` less the stroke's width.
    The offset moves the guides onto the bleed, it never adds any; capped
    at `bleed_mm` alone, the stroke would sit just outside the bleed, and
    a square "+" would put its crossing past the bleed's corner.
    """
    if page_w_mm <= 0 or page_h_mm <= 0:
        raise ValueError("Page width/height must be positive")
    if cols <= 0 or rows <= 0:
        raise ValueError("Columns/rows must be positive")
    if bleed_mm < 0 or spacing_x_mm < 0 or spacing_y_mm < 0:
        raise ValueError("Bleed/spacing must not be negative")
    if guides.card_guide_offset_mm < 0:
        raise ValueError("Card Guide offset must not be negative")

    bled_card_w = CARD_WIDTH_MM + 2 * bleed_mm
    bled_card_h = CARD_HEIGHT_MM + 2 * bleed_mm
    cell_w = bled_card_w + spacing_x_mm
    cell_h = bled_card_h + spacing_y_mm
    grid_w = cols * cell_w - spacing_x_mm  # last card has no trailing gap
    grid_h = rows * cell_h - spacing_y_mm

    return PageLayout(
        orientation="portrait" if page_h_mm >= page_w_mm else "landscape",
        page_w_mm=page_w_mm,
        page_h_mm=page_h_mm,
        cols=cols,
        rows=rows,
        bleed_mm=bleed_mm,
        spacing_x_mm=spacing_x_mm,
        spacing_y_mm=spacing_y_mm,
        bled_card_w_mm=bled_card_w,
        bled_card_h_mm=bled_card_h,
        cell_w_mm=cell_w,
        cell_h_mm=cell_h,
        margin_x_mm=(page_w_mm - grid_w) / 2 + offset_x_mm,
        margin_y_mm=(page_h_mm - grid_h) / 2 + offset_y_mm,
        grid_w_mm=grid_w,
        grid_h_mm=grid_h,
        guide_width_pt=guide_width_pt,
        guide_length_mm=guide_length_mm,
        cards_per_page=cols * rows,
        page_guide_width_pt=(
            guide_width_pt if page_guide_width_pt is None else page_guide_width_pt
        ),
        guides=dataclasses.replace(
            guides,
            card_guide_offset_mm=min(
                guides.card_guide_offset_mm,
                max(0.0, bleed_mm - _pt_to_mm(guide_width_pt)),
            ),
        ),
    )


def _card_trim_edges(
    count: int,
    cell_mm: float,
    bleed_mm: float,
    origin_mm: float,
    card_extent_mm: float | None = None,
) -> list[float]:
    """Each card's own pair of trim-edge coordinates along one axis: card i's
    leading edge is origin + i*cell_mm + bleed_mm, its trailing edge is
    origin + i*cell_mm + card_extent_mm - bleed_mm, where card_extent_mm is
    the bled card's size along the axis (the image's own extent, NOT the
    cell stride, which also includes the spacing gap). Two adjacent cards'
    facing edges are 2*bleed_mm + spacing apart, not coincident — each
    card's bleed independently extends bleed_mm past its own trim edge.
    2*count coordinates total (vs. a naive count+1 shared-boundary model).

    card_extent_mm defaults to cell_mm, which is only right with zero
    spacing: using the stride there put every right/bottom guide one full
    gap outside its card once spacing was set."""
    extent = cell_mm if card_extent_mm is None else card_extent_mm
    edges: list[float] = []
    for i in range(count):
        edges.append(origin_mm + i * cell_mm + bleed_mm)
        edges.append(origin_mm + i * cell_mm + extent - bleed_mm)
    return edges


def _guide_dash_mm(width_mm: float, length_mm: float) -> tuple[float, float]:
    """(dash, gap) for a dashed guide piece of this stroke width and length.

    The target dash scales with the stroke so a heavy line still reads as
    dashed, floored so a hairline still gets dashes long enough to see;
    the gap is 0.8 of the dash. Then both are stretched or shrunk a little
    so the piece holds a whole number of dashes: it starts on a dash and
    ends on one. Unfitted, a pattern runs out wherever it happens to, and a
    piece that ends partway into a gap reads as cut short. Every piece is
    drawn starting from the card corner (or the grid edge), so the dash
    that is always there is the one at the point you cut to.

    A piece too short for one dash and a gap is a single dash — solid."""
    target = max(0.75, 3 * width_mm)
    ratio = 0.8
    count = max(1, round((length_mm + ratio * target) / ((1 + ratio) * target)))
    dash = length_mm / (count + ratio * (count - 1))
    return dash, dash * ratio


def is_alpha_face(face: FaceResult) -> bool:
    """A Limited Edition Alpha printing. A Custom Image has no set code,
    so it never is."""
    return (face.set_code or "").lower() == ALPHA_SET_CODE


def cell_corner_radii(
    cells: Sequence[PrintSlot | None], layout: PageLayout
) -> list[float]:
    """The corner radius of each grid cell, row-major, `cards_per_page`
    long: what that cell's rounded Card Guides and cut-file trim box
    follow, per layout.guides.corner_radius. An empty cell (a partial page, or
    cells shorter than the grid) takes the page's base radius. A Back
    Page cell carries the same PrintSlot as its front, so the card's
    Alpha-ness follows it to the mirrored position."""
    if layout.guides.corner_radius is CornerRadius.ALL_CARDS:
        return [ALPHA_CORNER_RADIUS_MM] * layout.cards_per_page
    if layout.guides.corner_radius is CornerRadius.CUSTOM:
        return [layout.guides.custom_corner_radius_mm] * layout.cards_per_page
    radii = [CARD_CORNER_RADIUS_MM] * layout.cards_per_page
    if layout.guides.corner_radius is CornerRadius.ALPHA_CARDS:
        for i, slot in enumerate(cells[: layout.cards_per_page]):
            if slot is not None and is_alpha_face(slot.front):
                radii[i] = ALPHA_CORNER_RADIUS_MM
    return radii


def _draw_cut_marks(
    pdf: FPDF | _RasterCanvas,
    layout: PageLayout,
    *,
    card_guides: bool = True,
    page_guides: bool = True,
    keep_out: Sequence[Rect] = (),
    corner_radii: Sequence[float] | None = None,
) -> None:
    """Draw Page Guides (lines from the page edge to the grid block —
    outer margins, nothing to obscure there; two closely-spaced lines per
    interior gap, one per card's own trim edge) and Card Guides (small
    marks at each card's own trim corner — the grid is regular, so the full
    xs × ys cross product is exactly every card's 4 corners, no card ever
    gets a mark that isn't its own).

    The two kinds are independently switchable per page kind — see
    GuideVisibility — and each has its own width, color and line style
    (PageLayout). Card Guides are a "+" per corner, or with
    GuideCorners.ROUNDED a quarter arc that hugs the card's rounded corner
    plus a straight tail of guide_length_mm along each edge.

    A dashed guide's pattern is fitted per piece (see _guide_dash_mm) and
    every piece is drawn outward from the point it marks: a "+" as four
    arms from its corner, a Page Guide from the grid out to the page edge,
    so the pattern is symmetric about the corner and always has ink at it.
    A rounded mark is one piece from tip to tip, round its arc.

    Every guide is nudged OUTWARD from its card by half its own stroke
    width. A stroke centered on the trim coordinate puts half its ink
    inside the card, where it survives a clean cut as a hairline along the
    card's border; nudged, the stroke's inner edge sits exactly on the trim
    line (card edge, then guide) and a perfectly cut card carries no guide
    ink. A rounded arc keeps the same rule: its inner edge is the card's
    own corner curve. Which way is outward falls out of _card_trim_edges'
    ordering: even indices are leading (left/top) edges, odd are trailing
    (right/bottom).

    Card Guides are then moved a further layout.guides.card_guide_offset_mm out
    onto the bleed, so a cut a little off the trim line still leaves no
    guide ink on the card. A rounded mark keeps the card corner's centre
    and grows its radius by the same amount. Page Guides stay on the
    trim line.

    `keep_out` (registration-mark zones, see registration_keep_out) clips
    Page Guides only: they are the ones that run out to the page edge and
    through the corners the cutter scans. Card Guides stay inside the grid.

    `corner_radii` (see cell_corner_radii) gives each cell's rounded-mark
    radius; None is CARD_CORNER_RADIUS_MM everywhere."""
    if not card_guides and not page_guides:
        return

    trim_xs = _card_trim_edges(
        layout.cols, layout.cell_w_mm, layout.bleed_mm, layout.margin_x_mm,
        layout.bled_card_w_mm,
    )
    trim_ys = _card_trim_edges(
        layout.rows, layout.cell_h_mm, layout.bleed_mm, layout.margin_y_mm,
        layout.bled_card_h_mm,
    )

    def nudged(edges: list[float], by: float) -> list[float]:
        return [e - by if i % 2 == 0 else e + by for i, e in enumerate(edges)]

    # The dash pattern in force, so pieces of equal length (every arm of
    # every "+") share one set_dash_pattern call instead of each making one.
    pattern: list[tuple[float, float, float] | None] = [None]

    def dash_for(
        line: GuideLine, width_mm: float, length_mm: float, phase_mm: float = 0.0
    ) -> None:
        """Fit the pattern to a piece `length_mm` long; `phase_mm` starts
        this stroke that far into it, for a piece that continues another."""
        if line is not GuideLine.DASHED:
            return
        wanted = (*_guide_dash_mm(width_mm, length_mm), phase_mm)
        if wanted != pattern[0]:
            pdf.set_dash_pattern(*wanted)
            pattern[0] = wanted

    def end_dashes() -> None:
        if pattern[0] is not None:
            pdf.set_dash_pattern()
            pattern[0] = None

    if page_guides:
        width_mm = _pt_to_mm(layout.page_guide_width_pt)
        half = width_mm / 2
        xs, ys = nudged(trim_xs, half), nudged(trim_ys, half)
        grid_x0, grid_x1 = xs[0], xs[-1]
        grid_y0, grid_y1 = ys[0], ys[-1]
        pdf.set_line_width(width_mm)
        pdf.set_draw_color(*layout.guides.page_guide_color)
        line_style = layout.guides.page_guide_line

        def page_line(x1: float, y1: float, x2: float, y2: float) -> None:
            """From (x1, y1) at the grid out to (x2, y2) toward the edge."""
            dash_for(line_style, width_mm, abs(x2 - x1) + abs(y2 - y1))
            pdf.line(x1, y1, x2, y2)

        # start < end is the old "grid edge inside the page" test, and the
        # clip is a no-op with no keep-out zones. Each segment runs from
        # the grid side out, whichever end the clip trimmed.
        for x in xs:
            seg = _clip_edge_segment(
                0.0, grid_y0, x - half, x + half, keep_out, vertical=True, from_edge=True
            )
            if seg:
                page_line(x, seg[1], x, seg[0])
            seg = _clip_edge_segment(
                grid_y1, layout.page_h_mm, x - half, x + half, keep_out,
                vertical=True, from_edge=False,
            )
            if seg:
                page_line(x, seg[0], x, seg[1])
        for y in ys:
            seg = _clip_edge_segment(
                0.0, grid_x0, y - half, y + half, keep_out, vertical=False, from_edge=True
            )
            if seg:
                page_line(seg[1], y, seg[0], y)
            seg = _clip_edge_segment(
                grid_x1, layout.page_w_mm, y - half, y + half, keep_out,
                vertical=False, from_edge=False,
            )
            if seg:
                page_line(seg[0], y, seg[1], y)
        end_dashes()

    if card_guides:
        width_mm = _pt_to_mm(layout.guide_width_pt)
        # How far each guide's centreline sits out from the trim line: half
        # the stroke puts the ink's inner edge on the line, and the offset
        # moves it that much further out onto the bleed.
        outward = width_mm / 2 + layout.guides.card_guide_offset_mm
        xs, ys = nudged(trim_xs, outward), nudged(trim_ys, outward)
        length = layout.guide_length_mm
        line_style = layout.guides.card_guide_line
        pdf.set_line_width(width_mm)
        pdf.set_draw_color(*layout.guides.card_guide_color)
        if layout.guides.card_guide_corners is GuideCorners.ROUNDED:
            radii = (
                [CARD_CORNER_RADIUS_MM] * layout.cards_per_page
                if corner_radii is None
                else corner_radii
            )
            # Every corner, with the radius of the card it belongs to:
            # trim edge i is column i // 2's, edge j row j // 2's.
            corners_by_r: dict[float, list[tuple[float, float, int, int]]] = {}
            for i, x in enumerate(xs):
                # +1 when the card lies to the right of / below this edge.
                into_x = 1 if i % 2 == 0 else -1
                for j, y in enumerate(ys):
                    into_y = 1 if j % 2 == 0 else -1
                    r = radii[(j // 2) * layout.cols + i // 2]
                    corners_by_r.setdefault(r, []).append((x, y, into_x, into_y))
            # One rounded mark is one dashed piece — tail, arc, tail — with
            # the pattern fitted over its whole length, so the dashes run
            # evenly round the corner instead of doubling up where an arc's
            # last dash meets a tail's first. The pieces are drawn
            # separately, so each picks the pattern up where it falls:
            # tails from their tips inward (phase 0), arcs one tail-length
            # in. A pattern fitted end to end on a dash reads the same from
            # either end, and the arc sits in its middle, so which way
            # fpdf2 strokes the arc doesn't matter. The mark's length
            # depends on its radius, so each radius is its own group.
            for r, corners in corners_by_r.items():
                arc_mm = math.pi / 2 * (r + outward)
                mark_mm = 2 * length + arc_mm
                dash_for(line_style, width_mm, mark_mm, phase_mm=length)
                for x, y, into_x, into_y in corners:
                    # The arc's centre is the card corner's own: R in from
                    # both (un-nudged) trim edges. Its radius is R + outward,
                    # so the stroke's inner edge follows the card's curve,
                    # the offset out from it.
                    cx = x + into_x * (r + outward)
                    cy = y + into_y * (r + outward)
                    _corner_arc(pdf, cx, cy, r + outward, into_x, into_y)
                dash_for(line_style, width_mm, mark_mm)
                for x, y, into_x, into_y in corners:
                    cx = x + into_x * (r + outward)
                    cy = y + into_y * (r + outward)
                    # Each tail runs along its edge from where the arc
                    # meets it; drawn tip first, so its pattern starts on
                    # the tip's dash.
                    pdf.line(cx + into_x * length, y, cx, y)
                    pdf.line(x, cy + into_y * length, x, cy)
        else:
            dash_for(line_style, width_mm, length)
            for x in xs:
                for y in ys:
                    pdf.line(x, y, x - length, y)
                    pdf.line(x, y, x + length, y)
                    pdf.line(x, y, x, y - length)
                    pdf.line(x, y, x, y + length)
        end_dashes()


def _corner_arc(
    pdf: FPDF | _RasterCanvas, cx: float, cy: float, radius: float, into_x: int, into_y: int
) -> None:
    """The quarter of the circle at (cx, cy) facing away from the card.
    fpdf2 measures angles from 3 o'clock, clockwise on the page (y down):
    a top-left corner (card right of and below it) is 180°→270°."""
    start = {(1, 1): 180, (-1, 1): 270, (-1, -1): 0, (1, -1): 90}[(into_x, into_y)]
    pdf.arc(cx - radius, cy - radius, 2 * radius, start, start + 90)


# How far inside the true edge the export-time extension samples from, in
# mm. Straight edges: 0.085mm, one pixel at Scryfall's render scale — the
# depth of every measured straight-edge defect, and as thin as possible
# because on borderless art the re-sourced strip is a visible band. Corner
# arcs: 0.25mm, past the gold template's rim and highlight line plus
# whatever the upscaler smeared across the alpha boundary. Both strips sit
# on the trim line and far inside anything genuine (the modern
# collector-info bar is ~6mm deep). See postprocess.py for the same split
# at download time.
_EDGE_INSET_MM = 0.085
_CORNER_INSET_MM = 0.25


def _mm_px(width: int, height: int, mm: float) -> int:
    """`mm` in pixels for an image that is a whole card wide."""
    return max(1, round(min(width, height) / CARD_WIDTH_MM * mm))


def _inset_px(width: int, height: int) -> int:
    """_EDGE_INSET_MM in pixels (straight edges)."""
    return _mm_px(width, height, _EDGE_INSET_MM)


def _corner_inset_px(width: int, height: int) -> int:
    """_CORNER_INSET_MM in pixels (the arcs)."""
    return _mm_px(width, height, _CORNER_INSET_MM)


def flatten_corner_alpha(image: Image.Image) -> Image.Image:
    """Flatten the rounded-corner alpha to fully opaque, and re-source the
    outer 0.25mm strip (rim included) from just inside it.

    Physical proxy printing prints a full opaque rectangle then rounds the
    physical paper corners afterward with a punch tool — so the print should
    have zero transparent/unprinted regions. The transparent arcs are filled
    with the nearest-point extension (edge_extend.extend_edges), the same
    geometry add_bleed() uses for the bleed border, so the corner and the
    bleed beyond it read as one continuous fan. The same pass overwrites the
    anti-aliased rim and whatever the upscaler smeared into it (a dark arc
    on light cards, a white arc on gold-bordered ones).

    Strictly an export-time step: it belongs to the PDF/export pipelines
    only, never to generation. Baking the fill into the stored PNG is
    irreversible and visible when the image is viewed on its own — see
    pipeline.py::_write_dpi_variant, which deliberately does not call this.
    """
    rgba = image.convert("RGBA")
    radius = corner_radius_px(rgba)
    arr = np.asarray(rgba)
    extended = _extend_card(arr[..., :3], alpha=arr[..., 3], radius_px=radius, bleed_px=0)
    return Image.fromarray(extended, "RGB").convert("RGBA")


def _extend_card(
    rgb: np.ndarray, *, alpha: np.ndarray, radius_px: int, bleed_px: int
) -> np.ndarray:
    """Two passes of edge_extend.extend_edges, so the visible card edge is
    the trim line.

    1. Mirror the border into the outer strip (_EDGE_INSET_MM along the
       straight edges, _CORNER_INSET_MM around the arcs: rim, transparent
       corners and the trim-line strip). That strip is where every known
       edge defect lives; mirroring replaces it with more of the border's
       own texture instead of a streak, so on a textured border nothing
       visibly changes at the inset boundary.
    2. Fan the bleed out from the TRUE edge (inset 0) of that result. The
       rays start exactly on the trim line — which is where the cut guides
       put their inner edge — rather than 0.25mm inside it. Mirror first
       is idempotent, so running this at native resolution (flatten) and
       again after the export resize (add_bleed) changes nothing.
    """
    h, w = rgb.shape[:2]
    face = extend_edges(
        rgb,
        radius_px=radius_px,
        inset_px=_inset_px(w, h),
        corner_inset_px=_corner_inset_px(w, h),
        bleed_px=0,
        mode="mirror",
        alpha=alpha,
    )
    return extend_edges(face, radius_px=radius_px, inset_px=0, bleed_px=bleed_px, mode="nearest")


def add_bleed(
    image: Image.Image,
    *,
    dpi: int,
    bleed_mm: float = BLEED_MM,
    radius_px: int | None = None,
) -> Image.Image:
    """Extend a bleed border on all sides. Returns an opaque RGB image.

    Every bleed pixel takes the colour of the nearest point on the card's
    rounded rectangle, inset by _EDGE_INSET_MM: straight edges stretch
    perpendicularly, corners fan out radially from the arc. The transparent
    corners themselves are filled the same way, so this is complete on its
    own for an RGBA card image.

    `radius_px` is the corner radius at this image's scale. Callers that
    already flattened the corners (so the alpha no longer carries the arc)
    must pass it; otherwise it is measured from the alpha channel, and an
    image with no alpha — the preview thumbnails, square-cornered Custom
    Images — gets 0, i.e. plain clamp-to-edge replication.
    """
    rgba = image.convert("RGBA")
    if radius_px is None:
        radius_px = corner_radius_px(rgba)
    arr = np.asarray(rgba)
    bleed_px = max(1, round(dpi / MM_PER_IN * bleed_mm))
    extended = _extend_card(
        arr[..., :3], alpha=arr[..., 3], radius_px=radius_px, bleed_px=bleed_px
    )
    return Image.fromarray(extended, "RGB")


@dataclass
class PrintUnit:
    face_key: str
    quantity: int
    best: FaceResult  # chosen image variant for this face (see _pick_dpi_variant)
    # True for a Custom Image printed at a resolution other than the
    # requested one, and for a Scryfall face printing from its ~300 DPI
    # original because no upscale qualified (see _pick_scryfall_variant).
    # A Scryfall face with neither is excluded and reported instead.
    dpi_fallback: bool = False
    # The decklist entries' choice of Reverse for these copies (see
    # DeckEntry.back_mode). One printing can yield several units that
    # differ only here, because two lines wanting different backs are two
    # different physical cards even though their fronts are the same file.
    back_mode: str = "inherit"
    back_hash: str | None = None
    # In back_mode "card": the Back Card's chosen image (docs/adr/0011),
    # under its own identity. None when it has no printable image, which
    # match_quantities reports. back_hash then holds its "<id>:<face>" key.
    back_face: FaceResult | None = None
    # (entry index, copies that entry contributed) for every decklist entry
    # merged into this unit — what lets build_print_slots lay copies out in
    # a client-chosen per-copy order (copy_order) instead of all of a
    # unit's copies side by side. Empty for units built by hand.
    entry_qty: tuple[tuple[int, int], ...] = ()


BackKey = tuple[str, str | None]
"""(back_mode, back_hash) as match_quantities groups copies by it. For a
Back Card the second item is _back_card_key, not a content hash."""


def _back_card_key(scryfall_id: str | None, face_index: int | None) -> str:
    """One face of one printing, as a Back Card names it."""
    return f"{scryfall_id}:{face_index or 0}"


def _back_art_key(custom_hash: str) -> str:
    """A Custom Image printed as a Back Card's art."""
    return f"custom:{custom_hash}"


def _entry_back_card_key(back: BackCard) -> str:
    """What a Back Card prints from: its art when it has some, else its
    own Scryfall face. Art chosen but not downloaded yet matches nothing,
    so the Back Card is reported missing rather than printed from its
    Scryfall face."""
    if back.custom_hash:
        return _back_art_key(back.custom_hash)
    if back.art_pending:
        return f"pending:{_back_card_key(back.scryfall_id, back.source_face)}"
    return _back_card_key(back.scryfall_id, back.source_face)

SubstKey = tuple[str, int, int] | None
"""For a custom image or another printing's face printed on a face of a
Scryfall card (a face override): (scryfall_id, face, total_faces) — copies
of one override merge, and stay apart from the same image printed as a
card of its own (None)."""


def _override_prints(override: FaceOverride, rep: FaceResult) -> bool:
    """Whether face group `rep` is what `override` prints: its custom, or
    the chosen face of its other printing."""
    if rep.is_custom:
        return override.custom_hash is not None and override.custom_hash == rep.custom_hash
    return (
        override.scryfall_id is not None
        and override.scryfall_id == rep.scryfall_id
        and override.source_position == (rep.face_index or 0)
    )


def _substitute(best: FaceResult, entry: DeckEntry, override: FaceOverride) -> FaceResult:
    """The image `best` (a custom, or a face of another printing),
    standing in for face `override.face` of the Scryfall card `entry`
    names: it takes the card's identity (so DFC pairing, ordering and
    descriptions treat it as that face) and keeps its own file, DPI and
    bleed. Lives only for this print run — it names two identities at
    once, which the registry's one-identity CHECK would rightly refuse, so
    it must never be written back."""
    double = override.total_faces > 1
    return dataclasses.replace(
        best,
        scryfall_id=entry.scryfall_id,
        face_index=override.face if double else None,
        face_label=("front" if override.face == 0 else "back") if double else None,
        total_faces=override.total_faces,
        card_name=entry.name,
        face_name=entry.name,
        set_code=(entry.set_code or "").lower(),
        collector_number=entry.collector_number or "",
        lang=(entry.lang or "en").lower(),
    )


def _back_key(entry: DeckEntry) -> BackKey:
    """Normalise an entry's Reverse choice to the key copies merge on. The
    hash only means anything in "image" mode, so it is dropped otherwise —
    two "inherit" lines with stale hashes are still the same card — and an
    "image" choice with no hash to name has nothing to print and reads as
    "inherit" rather than as a hole in the sheet."""
    mode = entry.back_mode or "inherit"
    if mode == "image":
        if not entry.back_hash:
            return ("inherit", None)
        return ("image", entry.back_hash)
    if mode == "blank":
        return ("blank", None)
    if mode == "card" and entry.back_card is not None:
        return ("card", _entry_back_card_key(entry.back_card))
    return ("inherit", None)


def _describe_face(face: FaceResult) -> str:
    """Human-readable identification for error reporting — the print/PDF
    surface is where a user finds out something never generated, so this
    names the card the way they'd recognise it rather than exposing an
    internal face_group_key."""
    name = face.card_name or face.face_name or "Unknown card"
    if face.face_label:
        name = f"{name} ({face.face_label})"
    if face.set_code and face.collector_number:
        return f"{name} [{face.set_code.upper()} {face.collector_number}]"
    return name


def _describe_entry(entry: DeckEntry, matched: int, expected: int | None) -> str:
    """Human-readable identification for a decklist entry that has no
    generated image at all, or (when `expected` is known) is missing one
    or more of a multi-face card's faces."""
    name = entry.name
    if entry.set_code and entry.collector_number:
        name = f"{entry.name} [{entry.set_code.upper()} {entry.collector_number}]"
    if expected and 0 < matched < expected:
        return f"{name} — {matched} of {expected} faces generated"
    return name


def _recency_key(item: FaceResult) -> tuple[int, str]:
    """Sort key for "most recently produced wins". created_at is None on
    gallery rows written before db migration 002 added the column; those
    sort below anything timestamped rather than being dropped, so a
    regenerated image beats an undated one."""
    return (0, "") if item.created_at is None else (1, item.created_at)


def _pick_dpi_variant(
    face_items: list[FaceResult],
    preferred_dpi: int | None,
    preferred_model: str | None = None,
) -> tuple[FaceResult | None, bool]:
    """Pick the source image for a face-group.

    With `preferred_dpi` set, only that DPI is eligible — a face with no
    image at it returns (None, True) and the caller drops it from the print
    run and reports it, rather than silently substituting a different DPI.
    Mixing resolutions across one sheet isn't a useful default: it prints
    visibly inconsistent cards and hides the fact that something never
    generated. Within the eligible set, `preferred_model` wins if present,
    otherwise the most recently produced image does.

    With `preferred_dpi` unset every variant is eligible, and the highest
    DPI wins (ties broken by recency) — "give me the best I have".

    A Custom Image is the one exception, and deliberately so. The hard
    filter exists to stop one *generated* card silently printing at a
    different resolution from its neighbours — the user asked for 1200 DPI
    and every Scryfall card can be regenerated at 1200 DPI, so a face
    without one means "this never generated", which is worth surfacing as
    an error. A custom front the user uploaded and chose not to upscale has
    exactly one image in existence at whatever resolution their file
    happened to be; excluding it doesn't reveal a problem, it just prints a
    hole in the sheet where the card they explicitly supplied should be.
    So for a custom face the preference degrades to "best available" and
    the unit is flagged dpi_fallback instead of dropped. A Back Image
    (backs.resolve_print_source) gets the same treatment, for the same
    reason.

    Returns (chosen, unavailable_at_preferred_dpi).
    """
    if preferred_dpi is not None:
        at_dpi = [item for item in face_items if item.dpi == preferred_dpi]
        if not at_dpi:
            if face_items and face_items[0].is_upload:
                return max(face_items, key=lambda x: (x.dpi, _recency_key(x))), True
            return None, True
        if preferred_model is not None:
            matching = [item for item in at_dpi if item.model == preferred_model]
            if matching:
                return max(matching, key=_recency_key), False
        return max(at_dpi, key=_recency_key), False

    if preferred_model is not None:
        matching = [item for item in face_items if item.model == preferred_model]
        if matching:
            return max(matching, key=lambda x: (x.dpi, _recency_key(x))), False
    return max(face_items, key=lambda x: (x.dpi, _recency_key(x))), False


def _pick_scryfall_variant(
    face_items: list[FaceResult],
    preferred_dpi: int | None,
    preferred_model: str | None = None,
) -> tuple[FaceResult | None, bool]:
    """_pick_dpi_variant over a Scryfall face's upscales, falling back on
    its downloaded original when no upscale qualifies — a card the user
    downloaded but never generated (or not at the preferred DPI) prints at
    ~300 DPI rather than leaving a hole in the sheet. The original never
    competes with an upscale: with no preferred DPI, "highest available"
    would pick an upscale anyway, and with one it must not beat an upscale
    at that DPI on recency. A fallback is flagged like a custom's
    (PrintUnit.dpi_fallback) for the caller to report."""
    upscales = [item for item in face_items if item.model != ORIGINAL_MODEL]
    if upscales:
        best, unavailable = _pick_dpi_variant(upscales, preferred_dpi, preferred_model)
        if best is not None:
            return best, unavailable
    originals = [item for item in face_items if item.model == ORIGINAL_MODEL]
    if originals:
        return max(originals, key=_recency_key), True
    return None, True


def printing_from_originals(faces: Iterable[FaceResult], *, use_originals: bool) -> list[str]:
    """The Scryfall faces among `faces` that print from their ~300 DPI
    original because no upscale qualified (see _pick_scryfall_variant),
    described once each in first-seen order — for the caller to report,
    since they print at a lower resolution than the rest of the sheet.
    Empty under use_originals, where every Scryfall face prints from its
    original by request."""
    if use_originals:
        return []
    return list(
        dict.fromkeys(
            _describe_face(face)
            for face in faces
            if not face.is_custom and face.model == ORIGINAL_MODEL
        )
    )


def match_quantities(
    entries: list[DeckEntry],
    gallery: list[FaceResult],
    *,
    preferred_dpi: int | None = None,
    preferred_model: str | None = None,
    use_originals: bool = False,
    missing_entries: list[int] | None = None,
    missing_at_dpi_entries: list[int] | None = None,
) -> tuple[list[PrintUnit], list[str], list[str]]:
    """Match gallery face-groups to decklist quantities — decklist-driven:
    the current decklist decides what's eligible to print, not the
    project's full generation history.

    Quantity isn't persisted on FaceResult/gallery items — re-derive it from
    freshly-parsed decklist entries. For each face-group, sum quantity across
    every entry whose (set_code, collector_number) matches — applied to ALL
    matching groups, not just the first, since a single DFC decklist line
    legitimately matches two groups (front/back faces), each independently
    getting the full quantity. Falls back to name containment (mirrors
    db.py::_match_card_id's pattern) when no exact-printing match exists.

    A gallery face-group matching no current entry (e.g. a card removed
    from the decklist after it was generated) is silently excluded from the
    print run — it's not the caller's problem, and re-including it at
    quantity 1 would print cards nobody asked for any more.

    Conversely, an entry matching zero gallery face-groups genuinely has no
    image and is reported in `missing` — that's the case worth surfacing as
    an error, since it usually means the card was never generated. A
    multi-face entry (DFC/transform) that matched *some* but not all of its
    faces is reported too: whichever face group DID match carries its own
    `total_faces` (captured once at generation time from Scryfall's card
    data — see FaceResult.total_faces / db migration 003), so a front face
    generated with no back face anywhere in the gallery is visible without
    this function ever calling Scryfall itself. `total_faces=None` (rows
    predating that migration) skips this check entirely for that entry,
    matching the old lenient any-match-counts behavior.

    `preferred_dpi`, when given, is a hard filter among upscales: a face
    with no upscale at that DPI is never substituted with one at another
    resolution. It prints from its original if one is downloaded, else it
    is excluded from the run and returned in the third element for the
    caller to surface as an error. `preferred_model`, when given, wins
    among the eligible images; otherwise the most recently produced one
    does. See _pick_dpi_variant.

    Units come back ordered by the first entry each face-group matched —
    the caller's `entries` order is authoritative for print/export order
    (the client sends entries pre-sorted by its shared sort control). Two face-groups matching
    the same entry (a DFC's front and back faces) keep their relative
    gallery order, with lower face_index first, so a front never trails
    its own back.

    A Scryfall face's download-only original (model == ORIGINAL_MODEL, the
    cached ~300 DPI scan) is its last resort: the face prints from its
    upscales by the rules above, and only when none qualifies does it
    print from the original instead of being left out (see
    _pick_scryfall_variant). `use_originals` ("Use Only 300 DPI
    Originals") narrows Scryfall faces to that original alone, preferred
    model/DPI aside, so a face that was never downloaded reads as
    `missing`. Custom Images (MPC Fill art included) are unaffected by it.

    Entries matching one face-group merge into one unit as long as they
    agree on what prints on their Reverse (DeckEntry.back_mode/back_hash):
    a line asking for a different back is a different physical card, so
    it gets a unit of its own with the same `best` image, ordered by the
    first entry that asked for that back. Entries that never say (older
    clients) all read as "inherit" and merge exactly as before.

    A face an entry overrides (DeckEntry.face_overrides) never takes the
    entry's own printing's image: it takes the override's face group — a
    custom by hash, or the chosen face of another printing by scryfall_id
    — dressed as the entry's face (_substitute), in a unit of its own.

    A Back Card (DeckEntry.back_card, docs/adr/0011) is the opposite: its
    face group is never dressed as the entry. Its chosen image rides on
    the entry's units as `back_face`, under its own identity, and adds no
    unit and no quantity of its own. An entry whose Back Card has no
    image is reported in `missing` by the Back Card's name.

    `missing_entries` and `missing_at_dpi_entries`, when given, are filled
    with the `entries` indices behind `missing` and `missing_at_dpi`, so a
    client can offer to download or upscale exactly those cards.

    Returns (units, missing, missing_at_dpi).
    """
    def _eligible(item: FaceResult) -> bool:
        if item.is_back:
            # A Back Image is never a card: it prints on Reverses through
            # backs.resolve_print_source, not through a decklist entry.
            return False
        if item.is_custom:
            # Custom Images live outside the originals/upscales split:
            # their source and upscales are picked by the preferences
            # whatever use_originals says.
            return True
        return item.model == ORIGINAL_MODEL or not use_originals

    gallery = [item for item in gallery if _eligible(item)]
    units: list[PrintUnit] = []
    # Parallel to `units`: (first matched entry index, face_index) per
    # unit, for the entries-order sort at the end.
    unit_order_keys: list[tuple[int, int]] = []
    missing_at_dpi: list[str] = []
    matched_face_counts = [0] * len(entries)
    # How many faces each entry's card actually has, learned from whichever
    # matched gallery group(s) happen to know it (see FaceResult.total_faces
    # / db migration 003) — None until a matched group with a known value is
    # seen, same "unknown, don't verify" meaning as on the row itself.
    expected_faces_by_entry: list[int | None] = [None] * len(entries)
    # Back Cards: the entries wanting each one, and the image chosen for
    # it once its face group is seen.
    back_card_entries: dict[str, list[int]] = {}
    for i, entry in enumerate(entries):
        mode, back_key = _back_key(entry)
        if mode == "card" and back_key is not None:
            back_card_entries.setdefault(back_key, []).append(i)
    back_faces: dict[str, FaceResult] = {}
    back_cards_seen: set[str] = set()

    def _pick(face_items: list[FaceResult], rep: FaceResult) -> tuple[FaceResult | None, bool]:
        if rep.is_custom:
            return _pick_dpi_variant(face_items, preferred_dpi, preferred_model)
        if use_originals:
            # Only originals are eligible here, one per face in practice.
            return max(face_items, key=_recency_key), False
        return _pick_scryfall_variant(face_items, preferred_dpi, preferred_model)

    for key, face_items in group_by_face(gallery):
        rep = face_items[0]
        back_key = (
            _back_art_key(rep.custom_hash)
            if rep.is_custom
            else _back_card_key(rep.scryfall_id, rep.face_index)
        )
        if back_key in back_card_entries and back_key not in back_cards_seen:
            back_cards_seen.add(back_key)
            back_best, _unavailable = _pick(face_items, rep)
            if back_best is not None:
                back_faces[back_key] = back_best
            else:
                missing_at_dpi.append(_describe_face(rep))
                if missing_at_dpi_entries is not None:
                    missing_at_dpi_entries.extend(
                        i
                        for i in back_card_entries[back_key]
                        if i not in missing_at_dpi_entries
                    )
        set_code = (rep.set_code or "").lower() or None
        collector = rep.collector_number
        card_name = (rep.card_name or rep.face_name or "").casefold()

        # Copies per (Reverse choice, face override), and the first entry
        # index asking for each — one unit per key below.
        qty_by_key: dict[tuple[BackKey, SubstKey], int] = {}
        # The same copies again, split by the entry they came from.
        entry_qty_by_key: dict[tuple[BackKey, SubstKey], dict[int, int]] = {}
        first_index_by_key: dict[tuple[BackKey, SubstKey], int] = {}
        subst_by_key: dict[SubstKey, tuple[DeckEntry, FaceOverride]] = {}
        matched_indices: set[int] = set()
        # Faces each entry got from this group: 1, except an entry printing
        # one custom on both faces of a DFC.
        faces_taken: dict[int, int] = {}

        def _take(i: int, entry: DeckEntry, override: FaceOverride | None = None) -> None:
            subst: SubstKey = None
            if override is not None:
                subst = (entry.scryfall_id or entry.name, override.face, override.total_faces)
                subst_by_key.setdefault(subst, (entry, override))
            key = (_back_key(entry), subst)
            qty_by_key[key] = qty_by_key.get(key, 0) + entry.quantity
            per_entry = entry_qty_by_key.setdefault(key, {})
            per_entry[i] = per_entry.get(i, 0) + entry.quantity
            first_index_by_key.setdefault(key, i)
            matched_indices.add(i)
            faces_taken[i] = faces_taken.get(i, 0) + 1

        def _back_replaced(entry: DeckEntry, face: int | None) -> bool:
            # A Back Card takes the place of a double-faced card's own back
            # face: that face leaves the print entirely, whatever prints
            # there (its own image, another printing's, a custom), paired
            # or not (docs/adr/0011). Unpaired, the Back Card is the card
            # that prints in its place (docs/adr/0012).
            return (face or 0) >= 1 and entry.back_mode == "card" and entry.back_card is not None

        def _overridden(entry: DeckEntry) -> bool:
            # This Scryfall face prints from a custom or another printing
            # instead, for this entry: its own image must neither print
            # nor count.
            return entry.override_for(rep.face_index) is not None or _back_replaced(
                entry, rep.face_index
            )

        if rep.is_custom:
            # Matched on content hash alone, and never by name: two
            # uploads can easily share a filename, and a custom front
            # named "Sol Ring" must not soak up the quantity of a real
            # Sol Ring line (or vice versa).
            for i, entry in enumerate(entries):
                if entry.custom_hash == rep.custom_hash:
                    _take(i, entry)
                for override in entry.face_overrides:
                    if _override_prints(override, rep) and not _back_replaced(
                        entry, override.face
                    ):
                        _take(i, entry, override)
        elif set_code and collector:
            rep_lang = (rep.lang or "en").lower()
            for i, entry in enumerate(entries):
                if (
                    entry.set_code == set_code
                    and entry.collector_number == str(collector)
                    # Language completes the printing identity — an
                    # Italian entry must not print the English image of
                    # the same set/collector. Absent lang reads as "en"
                    # on both sides, so pre-language decks are unchanged.
                    and (entry.lang or "en").lower() == rep_lang
                    and not _overridden(entry)
                ):
                    _take(i, entry)
        if not matched_indices and card_name and not rep.is_custom:
            for i, entry in enumerate(entries):
                if entry.is_custom or entry.has_exact_printing:
                    # Already fully accounted for by the exact-match branch
                    # above (for its own face-group) — an entry pinned to
                    # one printing must not also count toward a
                    # different printing that merely shares its name (e.g.
                    # "Sol Ring (c21) 263" vs a separate name-only
                    # "Sol Ring" line resolving to a different printing).
                    continue
                if _overridden(entry):
                    continue
                ename = entry.name.casefold()
                if (
                    card_name == ename
                    or card_name in ename
                    or ename.split(" // ")[0] == card_name
                ):
                    _take(i, entry)
        if not rep.is_custom:
            # Another printing's face printed on an entry's face: taken
            # after the name fallback above, so an override never stops a
            # name-only line from finding this printing.
            for i, entry in enumerate(entries):
                for override in entry.face_overrides:
                    if _override_prints(override, rep) and not _back_replaced(
                        entry, override.face
                    ):
                        _take(i, entry, override)

        if not matched_indices:
            # No current decklist entry wants this printing any more (e.g.
            # a card removed, or repointed to a different printing after
            # generating this one) — silently excluded from the print run,
            # not reported. Matching runs BEFORE the preferred-DPI filter
            # on purpose: an unwanted group that also lacks the requested
            # DPI is still just unwanted, and reporting it would surface
            # phantom "missing at DPI" errors for printings the deck no
            # longer references.
            continue

        for i in matched_indices:
            # Counted regardless of the DPI filter below: an image for
            # this entry exists, so it must not ALSO be reported as "never
            # generated" — a group excluded at the requested DPI gets its
            # own, more precise report instead.
            matched_face_counts[i] += faces_taken[i]
            # A custom or another printing's face printed on a face counts
            # toward the entry's own card, whose face count the override
            # carries.
            override_faces = [
                o.total_faces for o in entries[i].face_overrides if _override_prints(o, rep)
            ]
            if override_faces:
                expected_faces_by_entry[i] = override_faces[0]
            elif rep.total_faces is not None:
                expected_faces_by_entry[i] = rep.total_faces

        best, unavailable = _pick(face_items, rep)
        if best is None:
            # No upscale at the requested DPI and no original to fall back
            # on. Reported to the caller and left out of the print run
            # (see _pick_dpi_variant).
            missing_at_dpi.append(_describe_face(rep))
            if missing_at_dpi_entries is not None:
                missing_at_dpi_entries.extend(
                    i for i in sorted(matched_indices) if i not in missing_at_dpi_entries
                )
            continue

        for ((back_mode, back_hash), subst), qty in qty_by_key.items():
            unit_best = best
            unit_key = key
            if subst is not None:
                entry, override = subst_by_key[subst]
                unit_best = _substitute(best, entry, override)
                unit_key = f"{key}@{subst[0]}:{subst[1]}"
            units.append(
                PrintUnit(
                    face_key=unit_key,
                    quantity=qty,
                    best=unit_best,
                    dpi_fallback=unavailable,
                    back_mode=back_mode,
                    back_hash=back_hash,
                    entry_qty=tuple(
                        sorted(entry_qty_by_key[((back_mode, back_hash), subst)].items())
                    ),
                )
            )
            unit_order_keys.append(
                (first_index_by_key[((back_mode, back_hash), subst)], unit_best.face_index or 0)
            )

    # Entries order is authoritative for output order (see docstring).
    # Stable, so ties beyond the (entry, face_index) key keep gallery
    # order (dpi ASC, face_index ASC from db.list_gallery_items).
    units = [units[i] for i in sorted(range(len(units)), key=lambda i: unit_order_keys[i])]
    for unit in units:
        if unit.back_mode == "card" and unit.back_hash is not None:
            unit.back_face = back_faces.get(unit.back_hash)

    missing: list[str] = []
    for i, entry in enumerate(entries):
        matched = matched_face_counts[i]
        expected = expected_faces_by_entry[i]
        if expected and expected > 1 and entry.back_mode == "card" and entry.back_card is not None:
            # A Back Card stands in for the card's own back face.
            expected = 1
        if matched == 0 or (expected is not None and matched < expected):
            missing.append(_describe_entry(entry, matched, expected))
            if missing_entries is not None:
                missing_entries.append(i)
    # A Back Card with no image at all, named as itself. One whose image
    # exists but not at the requested DPI was reported above.
    for back_key, wanting in back_card_entries.items():
        if back_key in back_cards_seen:
            continue
        back = entries[wanting[0]].back_card
        missing.append(back.name or f"Back of {entries[wanting[0]].name}")
        if missing_entries is not None:
            missing_entries.extend(i for i in wanting if i not in missing_entries)

    return units, missing, missing_at_dpi


@dataclass(frozen=True)
class PrintSlot:
    """One physical printed card: a front, and what goes on its Reverse.

    `reverse` is the card image printed on this card's back: its Back
    Card (docs/adr/0011) or its transform side, when that is being
    printed on its own back (a Back Card printing as a card of its own,
    docs/adr/0012, is a slot of its own instead). It is None when the Reverse should take
    a Back Image (or nothing) instead — which one is `resolve_reverse`'s
    call, from `back_mode`/`back_hash` (this card's own choice, copied
    from its PrintUnit) and the project's defaults. None does NOT mean
    "nothing gets printed there" — an empty cell on a partial page is
    represented by the absence of a PrintSlot, not by a PrintSlot with no
    reverse.
    """

    front: FaceResult
    reverse: FaceResult | None = None
    back_mode: str = "inherit"
    back_hash: str | None = None


def _pairable_faces(units: list[PrintUnit]) -> dict[str, tuple[list[PrintUnit], list[PrintUnit]]]:
    """Find the printings whose face units are eligible to share one card:
    scryfall_id -> (its face-0 units, its face-1 units).

    Keyed on scryfall_id, which already identifies a printing *including*
    its language — an Italian and an English copy of the same set/collector
    are different ids, so they can never pair with each other by accident.
    Several units per face are normal now that match_quantities splits a
    printing by Reverse choice; they all pair, because the pairing is a
    property of the printing, not of any one line in the decklist.

    A card whose faces don't form a clean 0/1 pair is excluded entirely:
    every one of its faces stays its own card. Scryfall doesn't currently
    produce a printing with three printable faces, so this is a guard
    rather than a feature — and guessing which of three faces is "the back"
    would be wrong more often than useful. Excluding falls back to exactly
    today's behaviour, which is a safe answer rather than a broken one.
    """
    by_id: dict[str, dict[int | None, list[PrintUnit]]] = {}
    for unit in units:
        if unit.best.scryfall_id is None:
            # A Custom Image has no printing to pair within.
            continue
        by_id.setdefault(unit.best.scryfall_id, {}).setdefault(unit.best.face_index, []).append(unit)

    pairs: dict[str, tuple[list[PrintUnit], list[PrintUnit]]] = {}
    for scryfall_id, faces in by_id.items():
        if set(faces) != {0, 1}:
            continue
        pairs[scryfall_id] = (faces[0], faces[1])
    return pairs


def checked_copy_order(
    copy_order: Sequence[int] | None, entries: Sequence[DeckEntry]
) -> list[int] | None:
    """The client's per-copy print order, if it describes this deck exactly.

    `copy_order` names one entry index per printed copy, in the order the
    copies should print: entries [A x2, B x1] with [0, 1, 0] print A, B, A
    (the Decklist's Manual sort, see docs/adr/0009). It is only honoured
    when every index is in range and each entry appears exactly
    `quantity` times; anything else — a stale order racing a quantity
    change, an older client — returns None, and the run prints grouped,
    exactly as it always has.
    """
    if not copy_order:
        return None
    counts = [0] * len(entries)
    for i in copy_order:
        if not 0 <= i < len(entries):
            return None
        counts[i] += 1
    if any(counts[i] != max(1, entry.quantity) for i, entry in enumerate(entries)):
        return None
    return list(copy_order)


def checked_face_order(
    face_order: Sequence[Sequence[int]] | None, entries: Sequence[DeckEntry]
) -> list[tuple[int, int]] | None:
    """The client's per-card print order, transform sides included, if it
    describes this deck exactly.

    `face_order` is copy_order with a face on each item: (entry index, 0)
    for a copy of the card, (entry index, 1) for a double-faced card's
    transform side printed as a card of its own (docs/adr/0009). An entry
    must appear with face 0 exactly `quantity` times, and with face 1
    either `quantity` times or not at all — the client sends transform
    items for the cards it has placed them for, and whether they print on
    their own or on their fronts' backs is the server's call
    (build_print_slots). Anything else returns None and the caller falls
    back to copy_order.
    """
    if not face_order:
        return None
    fronts = [0] * len(entries)
    transforms = [0] * len(entries)
    out: list[tuple[int, int]] = []
    for item in face_order:
        if len(item) != 2:
            return None
        i, face = int(item[0]), int(item[1])
        if not 0 <= i < len(entries) or face not in (0, 1):
            return None
        (transforms if face else fronts)[i] += 1
        out.append((i, face))
    for i, entry in enumerate(entries):
        want = max(1, entry.quantity)
        if fronts[i] != want or transforms[i] not in (0, want):
            return None
    return out


def build_print_slots(
    units: list[PrintUnit],
    *,
    pair_back_faces: bool,
    copy_order: Sequence[int] | None = None,
    face_order: Sequence[tuple[int, int]] | None = None,
    promote_back_cards: bool = False,
) -> list[PrintSlot]:
    """Flatten matched units into one PrintSlot per physical printed card.

    With `pair_back_faces` off this is the historical behaviour: every face
    is its own card, and every Reverse takes the Back Image. With it on, a
    double-faced card's two faces collapse into ONE card carrying both — so
    the same decklist produces roughly half as many print slots, and the
    page count changes with it. That is why the setting lives next to the
    page count it changes.

    The paired slot takes the front's position in the ordering and the
    front's quantity; the back's own unit is consumed. Quantities are
    re-derived per face group from the same decklist entries, so the two
    agree except in the degenerate case where only one face matched an
    entry — and there the front is the one that decides how many cards
    exist to have backs at all.

    A paired card's Reverse is its transform side, full stop: the entry's
    own back choice (PrintUnit.back_mode/back_hash) is still copied onto
    the slot, but `resolve_reverse` never consults it while `reverse` is
    set. That is by design — a per-card back only ever fills a Reverse
    that would otherwise take the universal one, and a transform face is
    not that. Unpaired (pairing off, or a half-generated card), every face
    keeps its choice and prints it.

    `copy_order` (already validated by checked_copy_order) lays the slots
    out one decklist copy at a time instead of one unit at a time: for each
    item, that entry's next copy is emitted from every unit it feeds, in
    face order — so a paired DFC is still one slot, an unpaired DFC's back
    face lands right after its own front copy, and an entry with no image
    simply emits nothing and the copies after it move up.

    `face_order` (already validated by checked_face_order) wins over
    `copy_order` and also says where each unpaired transform side goes: for
    an entry with face-1 items, a face-0 item emits only its front and a
    face-1 item only its transform side. A paired transform rides on its
    front's Reverse, so its face-1 items emit nothing — as do those of a
    card that turns out not to be double-faced. An entry with no face-1
    items behaves exactly as under copy_order.

    `promote_back_cards` is the same setting seen from a Back Card
    (docs/adr/0012): a Back Card is a transform side the user defined, so
    while transform sides print as cards of their own (back printing on,
    pairing off) it does too. Each copy of its front is then followed by a
    slot whose front is the Back Card, and both take the back any other
    card would — the front's "card" choice is spent on that second slot.
    It is ordered exactly like an unpaired transform side: after its
    front's copies when grouped, right after its own front copy under
    copy_order, and wherever its face-1 item sits under face_order. Off,
    a Back Card rides on its front's Reverse, as it always has. A Back
    Card with no image is never promoted: its front prints alone, with
    nothing on its Reverse.
    """
    pairs = _pairable_faces(units) if pair_back_faces else {}
    consumed_backs = {id(back) for _fronts, backs in pairs.values() for back in backs}
    # Every face-1 unit of one printing shares the same chosen image (they
    # come from one face group), so any of them names the Back Face.
    back_face_by_id = {sid: backs[0].best for sid, (_fronts, backs) in pairs.items()}

    def slots_for(unit: PrintUnit) -> tuple[PrintSlot, PrintSlot | None]:
        """A unit's card, and its Back Card as a card of its own when
        that is how it prints."""
        if promote_back_cards and unit.back_face is not None:
            return PrintSlot(front=unit.best), PrintSlot(front=unit.back_face)
        # Only a face-0 unit survives for a paired id (its face-1 units
        # were all consumed above), so this is None for everything else.
        reverse = back_face_by_id.get(unit.best.scryfall_id) if unit.best.scryfall_id else None
        # A Back Card wins over the transform side.
        reverse = unit.back_face or reverse
        return (
            PrintSlot(
                front=unit.best,
                reverse=reverse,
                back_mode=unit.back_mode,
                back_hash=unit.back_hash,
            ),
            None,
        )

    surviving = [unit for unit in units if id(unit) not in consumed_backs]
    order: list[tuple[int, int]] | None = (
        list(face_order)
        if face_order is not None
        else [(i, 0) for i in copy_order]
        if copy_order is not None
        else None
    )
    if order is None:
        slots: list[PrintSlot] = []
        for unit in surviving:
            slot, back_card = slots_for(unit)
            slots.extend([slot] * unit.quantity)
            if back_card is not None:
                slots.extend([back_card] * unit.quantity)
        return slots

    size = max(i for i, _face in order) + 1
    copies_of = [0] * size
    split: set[int] = set()  # entries whose transform sides are placed
    for i, face in order:
        if face:
            split.add(i)
        else:
            copies_of[i] += 1
    # Per (entry, face item): the units it feeds, front face first, each with
    # how many slots it contributes per copy of that entry (normally one; two
    # for an entry printing one custom on both faces of a DFC). An entry not
    # in `split` feeds every face from its face-0 item. A Back Card printing
    # as a card of its own is fed like a transform side.
    feeds: dict[tuple[int, int], list[tuple[PrintSlot, int, int]]] = {}
    for _order, unit in sorted(
        enumerate(surviving), key=lambda pair: (pair[1].best.face_index or 0, pair[0])
    ):
        slot, back_card = slots_for(unit)
        for i, qty in unit.entry_qty:
            if i < size and copies_of[i] > 0:
                face = 1 if i in split and unit.best.face_index == 1 else 0
                per_copy, extra = divmod(qty, copies_of[i])
                feeds.setdefault((i, face), []).append((slot, per_copy, extra))
                if back_card is not None:
                    feeds.setdefault((i, 1 if i in split else 0), []).append(
                        (back_card, per_copy, extra)
                    )
    seen: dict[tuple[int, int], int] = {}
    slots = []
    for item in order:
        k = seen.get(item, 0)
        seen[item] = k + 1
        for slot, per_copy, extra in feeds.get(item, ()):
            slots.extend([slot] * (per_copy + (1 if k < extra else 0)))
    return slots


@dataclass(frozen=True)
class BackSource:
    """A Back Image as the renderer sees it: the file to print, plus the
    client's declaration about that file's own bleed (see
    render_back_image). One per content hash — a hash names one set of
    bytes, so it carries one declaration."""

    path: Path
    includes_bleed: bool = False
    bleed_mm: float | None = None
    label: str = ""


# The manifest key the legacy single-back kwargs are filed under, so the
# old build_pdf/unique_image_count call shape keeps working unchanged.
_LEGACY_BACK_KEY = "__default__"


def _backs_from_legacy(
    back_image_path: Path | None,
    includes_bleed: bool = False,
    bleed_mm: float | None = None,
) -> tuple[dict[str, BackSource], str | None]:
    if back_image_path is None:
        return {}, None
    return (
        {_LEGACY_BACK_KEY: BackSource(back_image_path, includes_bleed, bleed_mm)},
        _LEGACY_BACK_KEY,
    )


def resolve_reverse(
    slot: PrintSlot,
    back_images: Mapping[str, BackSource] | None,
    default_back_hash: str | None,
    reverse_fill: ReverseFill,
) -> tuple[Path | None, FaceResult | None, BackSource | None]:
    """What prints on one slot's Reverse: (path, face, back).

    `path` is None when nothing is drawn there. Otherwise exactly one of
    `face` (a Back Face, with its generated-image record) and `back` (a
    Back Image, with its bleed declaration) is set. The one place the
    precedence lives, shared by the renderer, its progress total and the
    ZIP export, so none of them can disagree about what a Reverse shows:

    1. A Back Card, or a transform side being printed on its own back,
       always wins (build_print_slots puts either in `slot.reverse`). A
       Back Card with no image draws nothing; it never falls through to
       a Back Image.
    2. The card's own choice of "blank" draws nothing.
    3. The card's own choice of an image prints that image — or nothing
       if the manifest lacks it, which the routers refuse up front.
    4. Otherwise the project decides: nothing under reverse_fill=BLANK,
       else the default back (again nothing if it is missing — the
       routers report that as reverses_needing_back_image).
    """
    if slot.reverse is not None:
        return slot.reverse.out_path, slot.reverse, None
    if slot.back_mode in ("blank", "card"):
        return None, None, None
    backs = back_images or {}
    if slot.back_mode == "image":
        back = backs.get(slot.back_hash) if slot.back_hash else None
    elif reverse_fill is ReverseFill.BLANK:
        return None, None, None
    else:
        back = backs.get(default_back_hash) if default_back_hash else None
    if back is None:
        return None, None, None
    return back.path, None, back


def reverse_is_blank(slot: PrintSlot, reverse_fill: ReverseFill) -> bool:
    """True when this slot's Reverse is empty *by choice* — the card chose
    blank, or inherits under reverse_fill=BLANK. resolve_reverse answers
    None for these and equally for a slot whose back image is missing;
    callers that must tell "nothing on purpose" from "nothing because the
    Selected Back is absent" (the ZIP ships a white card for the former
    and refuses on the latter) ask here."""
    if slot.reverse is not None:
        return False
    if slot.back_mode == "blank":
        return True
    return slot.back_mode == "inherit" and reverse_fill is ReverseFill.BLANK


def paginate(slots: list[PrintSlot], per_page: int) -> list[list[PrintSlot]]:
    """Chunk into per-page lists; last page may be shorter."""
    if per_page <= 0:
        return [slots] if slots else []
    return [slots[i : i + per_page] for i in range(0, len(slots), per_page)]


def _mirrors_columns(layout: PageLayout, flip_edge: FlipEdge) -> bool:
    """Does the sheet turn about a VERTICAL axis?

    True means columns reverse and "up" is preserved; False means rows
    reverse and up/down inverts. Every other back-page decision follows
    from this one boolean, so it lives in one place rather than being
    re-derived (and eventually re-derived differently) per caller.

    "Long edge" names a physical edge of the paper, not a direction: a
    portrait sheet's long edges are its sides, so flipping on them turns
    the sheet about a vertical axis; a landscape sheet's long edges are
    top and bottom, so the same setting turns it about a horizontal one.
    """
    return (flip_edge is FlipEdge.LONG) == (layout.orientation == "portrait")


def back_pages_are_rotated(layout: PageLayout, flip_edge: FlipEdge) -> bool:
    """Must Back Page images be drawn upside down?

    Yes exactly when the sheet turns about a HORIZONTAL axis — a portrait
    sheet flipped on its short edge, or a landscape sheet flipped on its
    long one.

    Why: turning a sheet about a horizontal axis inverts up/down, so the
    front and back of any one card end up with opposite "up" directions in
    the paper. Cut that card out and turn it over the way you actually
    hold a card — about its own vertical axis, which preserves up — and a
    back drawn the right way up on the sheet reads upside down in your
    hand. Drawing it rotated 180° cancels the sheet's inversion.

    Turning about a vertical axis preserves up, so nothing is rotated
    there. That is the common case (portrait paper, long-edge duplex) and
    is why this correction is easy to miss.
    """
    return not _mirrors_columns(layout, flip_edge)


def mirror_page_index(index: int, *, layout: PageLayout, flip_edge: FlipEdge) -> int:
    """Where a front's slot index lands on the Back Page.

    Mirrored across the axis the sheet physically turns about — columns
    reverse for a portrait sheet flipped on its long edge, rows reverse for
    a landscape one (see FlipEdge). Always computed over the FULL grid, so
    a partial last page mirrors into the positions its complete grid would
    give: four cards on a nine-slot page occupy mirrored cells and leave
    five empty. Mirroring over just the four filled cells is the classic
    duplex bug — it lines the backs up against the wrong fronts.

    Position is only half of it: when rows are the mirrored axis the
    images must also be drawn upside down. See back_pages_are_rotated.
    """
    row, col = divmod(index, layout.cols)
    if _mirrors_columns(layout, flip_edge):
        col = layout.cols - 1 - col
    else:
        row = layout.rows - 1 - row
    return row * layout.cols + col


def back_page_cells(
    page_slots: list[PrintSlot], *, layout: PageLayout, flip_edge: FlipEdge
) -> list[PrintSlot | None]:
    """The Back Page for one Front Page: a full-grid list of cells, each
    holding the PrintSlot whose Reverse belongs there, or None for a grid
    position no card occupies."""
    cells: list[PrintSlot | None] = [None] * layout.cards_per_page
    for i, slot in enumerate(page_slots):
        cells[mirror_page_index(i, layout=layout, flip_edge=flip_edge)] = slot
    return cells


def unique_image_count(
    pages: list[list[PrintSlot]],
    *,
    back_printing: bool = False,
    back_image_path: Path | None = None,
    reverse_fill: ReverseFill = ReverseFill.BACK_IMAGE,
    back_images: Mapping[str, BackSource] | None = None,
    default_back_hash: str | None = None,
) -> int:
    """How many source images build_pdf will actually process.

    The per-image work is cached per source path, so this — not the number
    of print slots — is the real unit of progress: a card printed eight
    times costs one decode/resize/bleed/encode and seven near-free
    placements. Exposed so a caller can size a progress bar before starting
    the build.

    With back printing on, Back Face images count too (they are distinct
    images with their own cost), and each distinct Back Image actually
    placed on a Reverse counts once no matter how many Reverses it fills.
    Takes the same back arguments as build_pdf, legacy `back_image_path`
    included, and resolves each Reverse exactly as the renderer will.
    """
    paths: set[Path] = {slot.front.out_path for page in pages for slot in page}
    if back_printing:
        if back_images is None:
            back_images, default_back_hash = _backs_from_legacy(back_image_path)
        for page in pages:
            for slot in page:
                path, _face, _back = resolve_reverse(
                    slot, back_images, default_back_hash, reverse_fill
                )
                if path is not None:
                    paths.add(path)
    return len(paths)


def fit_cover(image: Image.Image, target: tuple[int, int]) -> Image.Image:
    """Scale to fill `target` and centre-crop the overflow, preserving
    aspect ratio.

    Card art from Scryfall is already 63:88 and needs none of this, but a
    Back Image is whatever file the user picked. _resize_to_dpi would
    stretch a square logo into a distorted rectangle; cover-cropping
    distorts nothing and loses only the edges, which is the right trade for
    art that is going to be printed full-bleed and then cut anyway.
    """
    tw, th = target
    w, h = image.size
    if (w, h) == (tw, th):
        return image
    scale = max(tw / w, th / h)
    scaled = image.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
    sw, sh = scaled.size
    left = (sw - tw) // 2
    top = (sh - th) // 2
    return scaled.crop((left, top, left + tw, top + th))


# Kept as a name: tests and the export router import it from here.
_bled_pixels = bled_target_pixels


def fit_bled_image(
    image: Image.Image,
    *,
    image_bleed_mm: float,
    export_dpi: float,
    bleed_mm: float,
) -> Image.Image:
    """Prepare a file that already carries `image_bleed_mm` of bleed per
    side as the bled card the sheet wants, with `bleed_mm` per side.

    The file's own bleed is used up to the requested amount: the surplus
    is cropped away proportionally (a 3.175 mm MPC file printed at 1 mm
    keeps 1 mm of its border and its trim content stays exactly card
    sized), and if the sheet asks for more than the file has, the
    difference is edge-extended from the file's outer pixels with square
    corners — a pre-bled file has no transparent arcs. `bleed_mm=0`
    yields the trim-sized card.

    Exactly what fitting the whole file to the bled box gets wrong: that
    scales the trim content by (63+2b)/(63+2i) whenever the two bleeds
    differ.
    """
    img = image.convert("RGB")
    keep = max(0.0, min(image_bleed_mm, bleed_mm))
    w, h = img.size
    scale_x = w / (CARD_WIDTH_MM + 2 * image_bleed_mm)
    scale_y = h / (CARD_HEIGHT_MM + 2 * image_bleed_mm)
    surplus = image_bleed_mm - keep
    cx = round(surplus * scale_x)
    cy = round(surplus * scale_y)
    if cx or cy:
        img = img.crop((cx, cy, w - cx, h - cy))
    img = fit_cover(img, bled_target_pixels(export_dpi, keep))
    if bleed_mm - keep > 1e-6:
        img = add_bleed(img, dpi=export_dpi, bleed_mm=bleed_mm - keep, radius_px=0)
    target = bled_target_pixels(export_dpi, bleed_mm)
    if img.size != target:
        # add_bleed rounds its own pixel count; absorb the ±1px so the
        # result is exactly the bled box the sheet lays out.
        img = fit_cover(img, target)
    return img


def render_back_image(
    path: Path,
    *,
    export_dpi: int,
    bleed_mm: float,
    includes_bleed: bool,
    image_bleed_mm: float | None = None,
) -> Image.Image:
    """Prepare a Back Image for placement, as an opaque bled RGB image the
    same size add_bleed would produce for a card.

    Per the user's declaration about their own file. When the art does
    NOT include bleed, it is cover-fitted to the trim size and then
    edge-extended exactly like card art. When it DOES and the client said
    how much (`image_bleed_mm`), fit_bled_image trims that bleed to the
    sheet's or tops it up, so the trim content stays card sized. A
    declaration with no amount (clients before 0.3.3) keeps the original
    behaviour: the whole file cover-fitted to the bled box.
    """
    with Image.open(path) as raw:
        img = raw.convert("RGB")
        if includes_bleed and image_bleed_mm is not None:
            return fit_bled_image(
                img, image_bleed_mm=image_bleed_mm, export_dpi=export_dpi, bleed_mm=bleed_mm
            )
        if includes_bleed:
            return fit_cover(img, _bled_pixels(export_dpi, bleed_mm))
        trimmed = fit_cover(img, target_pixels(export_dpi))
    return add_bleed(trimmed, dpi=export_dpi, bleed_mm=bleed_mm)


def _bled_card(face: FaceResult, *, export_dpi: int, bleed_mm: float) -> Image.Image:
    """One card image, corner-flattened, resized and bled, ready for
    placement. Encoding is the caller's job — it also owns the optional
    180° rotation, and rotating after encoding would mean a decode."""
    if face.custom_bleed_mm > 0:
        # A Custom Image declared to carry bleed: its file (and every
        # upscaled variant) is the bled box, square-cornered and opaque, so
        # there is no arc to flatten — trim its bleed to the sheet's.
        with Image.open(face.out_path) as raw:
            return fit_bled_image(
                raw.convert("RGB"),
                image_bleed_mm=face.custom_bleed_mm,
                export_dpi=export_dpi,
                bleed_mm=bleed_mm,
            )
    with Image.open(face.out_path) as raw:
        rgba = raw.convert("RGBA")
        # Measured before flattening: once the corners are opaque the alpha
        # no longer carries the arc, and add_bleed() needs the radius to fan
        # the bleed out of the corners rather than clamp to a square one.
        radius = corner_radius_px(rgba)
        # Flatten the rounded-corner alpha to opaque BEFORE any resize —
        # resizing while corners are still transparent lets the resample
        # filter (LANCZOS) blend the transparent region's RGB into the
        # opaque body right at the boundary (classic alpha fringing),
        # baking in a visible smear at every corner.
        img = flatten_corner_alpha(rgba)
        native_width = rgba.width
    if export_dpi != face.dpi:
        img = _resize_to_dpi(img, export_dpi)
        radius = round(radius * img.width / native_width)
    return add_bleed(img, dpi=export_dpi, bleed_mm=bleed_mm, radius_px=radius)


# --- Colour profiles ---------------------------------------------------------
#
# Nothing here ever converts a card's colours to make a PDF: the numbers in
# the artist's file are the numbers that are embedded. What those numbers
# *mean* is the file's ICC profile, where it has one — and most art has
# none (Scryfall's, and everything upscaled), which every reader takes for
# sRGB. But a custom or MPC Fill image can be Adobe RGB or Display P3, and
# its numbers read as sRGB come out visibly duller than the artist made
# them. So the profile travels with the pixels: build_pdf embeds each card
# with its own, render_page_images tags the page.


def _rgb_profile(path: Path) -> bytes | None:
    """The ICC profile embedded in an image file, if it is one that can
    describe RGB pixels. Read from the file's header; no pixel is decoded.

    None for no profile, an unreadable file, or a profile for some other
    colour model — a CMYK press profile left on an RGB PNG by an export
    gone wrong says nothing true about the pixels, and the file is treated
    as the untagged RGB it effectively is."""
    try:
        with Image.open(path) as raw:
            profile = raw.info.get("icc_profile")
    except (OSError, ValueError):
        return None
    if not isinstance(profile, bytes) or len(profile) < 128:
        return None
    # ICC header: data colour space at byte 16, the 'acsp' signature at 36.
    if profile[16:20] != b"RGB " or profile[36:40] != b"acsp":
        return None
    return profile


def _source_profile(source: Path, face: FaceResult | None) -> bytes | None:
    """The profile a placed image's pixels are in. An upscaled card is
    written without the profile of the art it was made from — the model
    works on the bare numbers, so its output is in the same space — and
    the original still knows it."""
    profile = _rgb_profile(source)
    if profile is None and face is not None and face.original_path != source:
        profile = _rgb_profile(face.original_path)
    return profile


@functools.lru_cache(maxsize=64)
def _is_srgb(profile: bytes | None) -> bool:
    """Whether pixels with this profile can sit on an sRGB page as they
    are. No profile counts: untagged is sRGB to every reader. There are
    many sRGB profiles (the IEC one, GIMP's, Pillow's…) that differ in
    bytes and not in meaning, hence the name test."""
    if profile is None:
        return True
    try:
        from PIL import ImageCms

        described = ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(profile)))
    except Exception:  # noqa: BLE001 — no LittleCMS, or a profile it can't read
        # Can't tell, and couldn't convert either: leave the pixels alone.
        return True
    return "srgb" in described.lower()


def _to_srgb(image: Image.Image, profile: bytes) -> Image.Image:
    """`image` as sRGB pixels that look the same. Only for a page image
    that has to hold art in two colour spaces at once (see
    render_page_images); the image is returned as it is if the conversion
    can't be done."""
    try:
        from PIL import ImageCms

        converted = ImageCms.profileToProfile(
            image,
            ImageCms.ImageCmsProfile(io.BytesIO(profile)),
            ImageCms.createProfile("sRGB"),
            renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
            outputMode="RGB",
        )
    except Exception:  # noqa: BLE001
        return image
    return converted if converted is not None else image


def _cell_image(
    source: Path,
    face: FaceResult | None,
    back: BackSource | None,
    *,
    export_dpi: int,
    bleed_mm: float,
    rotate: bool,
) -> Image.Image:
    """One grid position's bled image at `export_dpi`, whatever it holds.
    `face` is None for a Back Image, which has no generated-image record to
    carry a native DPI and takes the cover-fit path instead, steered by its
    own `back` declaration. `rotate` turns it upside down, for Back Pages
    whose sheet turns about a horizontal axis (back_pages_are_rotated)."""
    if face is not None:
        image = _bled_card(face, export_dpi=export_dpi, bleed_mm=bleed_mm)
    else:
        declared = back or BackSource(source)
        image = render_back_image(
            source,
            export_dpi=export_dpi,
            bleed_mm=bleed_mm,
            includes_bleed=declared.includes_bleed,
            image_bleed_mm=declared.bleed_mm,
        )
    if rotate:
        image = image.transpose(Image.Transpose.ROTATE_180)
    return image


def _placed_cells(
    cells: Sequence[PrintSlot | None],
    *,
    is_back: bool,
    page_layout: PageLayout,
    back_images: Mapping[str, BackSource],
    default_back_hash: str | None,
    reverse_fill: ReverseFill,
) -> Iterator[tuple[float, float, Path, FaceResult | None, BackSource | None]]:
    """Every image one page prints, as (x_mm, y_mm, source, face, back):
    where its bled box goes and what fills it. Shared by the PDF and the
    page-image renderers so the two can't place a card differently."""
    for idx, slot in enumerate(cells):
        if slot is None:
            continue
        back: BackSource | None = None
        face: FaceResult | None
        if is_back:
            source, face, back = resolve_reverse(
                slot, back_images, default_back_hash, reverse_fill
            )
            if source is None:
                # Nothing to print on this Reverse. Either deliberate (a
                # blank back, by the project's or this card's own choice),
                # or the missing-Back-Image case the router refuses up
                # front. Both draw nothing; the page itself is still
                # emitted, which is what keeps the sheet in register.
                continue
        else:
            face = slot.front
            source = face.out_path
        col, row = idx % page_layout.cols, idx // page_layout.cols
        yield (
            page_layout.margin_x_mm + col * page_layout.cell_w_mm,
            page_layout.margin_y_mm + row * page_layout.cell_h_mm,
            source,
            face,
            back,
        )


def _draw_page_marks(
    canvas: FPDF | _RasterCanvas,
    cells: Sequence[PrintSlot | None],
    page_layout: PageLayout,
    *,
    is_back: bool,
    guides: GuideVisibility,
    registration: RegistrationMarks | None,
) -> None:
    """Everything a page carries besides its cards: guides and cutter
    registration marks, each per page kind."""
    draw_marks = registration is not None and registration.drawn_on(is_back=is_back)
    keep_out = (
        registration_keep_out(page_layout.page_w_mm, page_layout.page_h_mm, registration)
        if registration is not None and draw_marks
        else ()
    )
    _draw_cut_marks(
        canvas,
        page_layout,
        card_guides=not (
            guides.hide_card_guides_back if is_back else guides.hide_card_guides_front
        ),
        page_guides=not (
            guides.hide_page_guides_back if is_back else guides.hide_page_guides_front
        ),
        keep_out=keep_out,
        corner_radii=cell_corner_radii(cells, page_layout),
    )
    if registration is not None and draw_marks:
        _draw_registration_marks(
            canvas, page_layout.page_w_mm, page_layout.page_h_mm, registration
        )


def _page_sequence(
    pages: list[list[PrintSlot]],
    *,
    layout: PageLayout,
    back_printing: bool,
    flip_edge: FlipEdge,
    page_order: PageOrder,
) -> list[tuple[list[PrintSlot | None], bool]]:
    """The document's pages in output order, as (cells, is_back). Front
    cells are padded to the full grid; a Back Page's are its front's,
    mirrored (back_page_cells)."""

    def front_cells(page_slots: list[PrintSlot]) -> list[PrintSlot | None]:
        padded: list[PrintSlot | None] = list(page_slots)
        padded += [None] * (layout.cards_per_page - len(padded))
        return padded

    fronts = [(front_cells(page_slots), False) for page_slots in pages]
    if not back_printing:
        return fronts
    backs = [
        (back_page_cells(page_slots, layout=layout, flip_edge=flip_edge), True)
        for page_slots in pages
    ]
    if page_order is PageOrder.FRONTS_THEN_BACKS:
        return fronts + backs
    return [page for pair in zip(fronts, backs) for page in pair]


def build_pdf(
    pages: list[list[PrintSlot]],
    *,
    layout: PageLayout,
    export_dpi: int,
    guides: GuideVisibility | None = None,
    back_printing: bool = False,
    back_layout: PageLayout | None = None,
    back_image_path: Path | None = None,
    back_image_includes_bleed: bool = False,
    back_image_bleed_mm: float | None = None,
    reverse_fill: ReverseFill = ReverseFill.BACK_IMAGE,
    flip_edge: FlipEdge = FlipEdge.LONG,
    page_order: PageOrder = PageOrder.DUPLEX,
    registration: RegistrationMarks | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    back_images: Mapping[str, BackSource] | None = None,
    default_back_hash: str | None = None,
) -> bytes:
    """Render pages of PrintSlots into a print-ready PDF, in memory.

    Caches the bled+JPEG-encoded bytes per unique source path so a card
    printed N times only pays the resize+corner-flatten+bleed+encode cost
    once. `export_dpi` is one value for the whole PDF (not per-card) — when
    it differs from a source image's own native `face.dpi`, that image is
    resized to `export_dpi`'s pixel density before bleed is added, so e.g.
    a 1200 DPI generated source can still be exported into an 800 DPI PDF
    for a smaller file.

    With `back_printing` on, each Front Page is followed (DUPLEX) or
    trailed (FRONTS_THEN_BACKS) by its Back Page: the same grid mirrored
    across the sheet's flip axis, each cell carrying either that card's
    Back Face or the Back Image. `back_layout` carries the Back Pages' own
    position offsets — duplex registration drifts, and calibrating it is
    the whole reason those offsets exist — and defaults to the front
    layout when not given. Guides are drawn per page kind (see
    GuideVisibility).

    `back_images` is the manifest of every Back Image the sheet may use,
    by content hash, and `default_back_hash` names the one a card with no
    choice of its own inherits; what lands on each Reverse is
    resolve_reverse's decision. The older `back_image_path` /
    `back_image_includes_bleed` / `back_image_bleed_mm` trio still works
    when `back_images` is not given — it becomes a one-entry manifest
    with that entry as the default — so a single-back caller is unchanged.

    `registration` adds cutter registration marks (see RegistrationMarks),
    again per page kind. They depend on the page size alone, so the front
    and back offsets never move them and a Back Page's marks are never
    mirrored — the cutter reads whichever side is face up, in that side's
    own frame. Page Guides on a page that carries marks are clipped out of
    the marks' keep-out zones.

    `on_progress(completed, total)` fires once per *unique* image, right
    after that image's expensive work lands in the cache — see
    unique_image_count for why that's the honest unit. It may raise to
    abort the build (pdf_jobs.PdfRenderCanceled does exactly that for a
    user-requested cancel); nothing here catches it, so the exception
    unwinds to the caller with no partial PDF produced.
    """
    guides = guides or GuideVisibility()
    back_layout = back_layout or layout
    if back_images is None:
        back_images, default_back_hash = _backs_from_legacy(
            back_image_path, back_image_includes_bleed, back_image_bleed_mm
        )

    # Pre-oriented tuple — always pass orientation="portrait" to fpdf2
    # here, since FPDF._set_orientation() swaps w_pt/h_pt for any
    # non-portrait orientation even with a tuple format, which would
    # silently undo our own already-correct page_w_mm/page_h_mm ordering.
    pdf = FPDF(orientation="portrait", unit="mm", format=(layout.page_w_mm, layout.page_h_mm))
    pdf.set_auto_page_break(False)
    pdf.set_margins(0, 0, 0)

    cache: dict[tuple[Path, bool], bytes] = {}
    total_images = unique_image_count(
        pages,
        back_printing=back_printing,
        reverse_fill=reverse_fill,
        back_images=back_images,
        default_back_hash=default_back_hash,
    )

    def encoded(
        source: Path,
        face: FaceResult | None,
        back: BackSource | None = None,
        *,
        rotate: bool = False,
    ) -> bytes:
        """Cached bled JPEG bytes for one source image. `face` is None for
        a Back Image, which has no generated-image record to carry a
        native DPI and takes the cover-fit path instead, steered by its
        own `back` declaration. Keyed on the path alone is still right:
        one hash maps to one file and one declaration.

        `rotate` draws the image upside down, for Back Pages whose sheet
        turns about a horizontal axis (see back_pages_are_rotated). It is
        part of the cache key, not just the render: the same file can
        legitimately be needed both ways in one document, and keying on
        the path alone would serve whichever orientation happened to be
        encoded first.
        """
        key = (source, rotate)
        cached = cache.get(key)
        if cached is not None:
            return cached
        image = _cell_image(
            source, face, back, export_dpi=export_dpi, bleed_mm=layout.bleed_mm, rotate=rotate
        )
        buf = io.BytesIO()
        # With the source's own colour profile: fpdf2 reads it back off the
        # JPEG and embeds the card as ICCBased rather than DeviceRGB, so a
        # wide-gamut image is still wide-gamut in the PDF.
        image.save(
            buf,
            format="JPEG",
            quality=_JPEG_QUALITY,
            subsampling=_JPEG_SUBSAMPLING,
            icc_profile=_source_profile(source, face),
        )
        data = buf.getvalue()
        cache[key] = data
        if on_progress is not None:
            on_progress(len(cache), total_images)
        return data

    # Whether Back Page images are drawn upside down. Derived from the
    # front layout: it is a property of how the sheet turns over, and the
    # back layout differs only by its position offsets.
    rotate_backs = back_pages_are_rotated(layout, flip_edge)

    def draw_page(cells: list[PrintSlot | None], *, is_back: bool) -> None:
        page_layout = back_layout if is_back else layout
        pdf.add_page()
        for x, y, source, face, back in _placed_cells(
            cells,
            is_back=is_back,
            page_layout=page_layout,
            back_images=back_images,
            default_back_hash=default_back_hash,
            reverse_fill=reverse_fill,
        ):
            # Fresh BytesIO per call — fpdf2's fast DCTDecode passthrough
            # path re-reads from position 0 each time, but a shared object
            # across repeated copies of the same card is an easy footgun
            # to avoid entirely by just re-wrapping the cached immutable
            # bytes.
            pdf.image(
                io.BytesIO(encoded(source, face, back, rotate=is_back and rotate_backs)),
                x=x,
                y=y,
                w=page_layout.bled_card_w_mm,
                h=page_layout.bled_card_h_mm,
            )
        _draw_page_marks(
            pdf,
            cells,
            page_layout,
            is_back=is_back,
            guides=guides,
            registration=registration,
        )

    for cells, is_back in _page_sequence(
        pages,
        layout=layout,
        back_printing=back_printing,
        flip_edge=flip_edge,
        page_order=page_order,
    ):
        draw_page(cells, is_back=is_back)

    return bytes(pdf.output())


# --- Page images --------------------------------------------------------------
#
# The same sheets as build_pdf, one raster image per page at the export
# DPI, for people whose print path takes images rather than a PDF.


class _RasterCanvas:
    """The slice of fpdf2's drawing API that _draw_cut_marks and
    _draw_registration_marks use, drawn onto a PIL image instead — so the
    guides on a page image come from the very code that draws the PDF's,
    in the same mm coordinates, and cannot drift from them.

    Strokes are butt-capped and centred on their coordinate, as in a PDF.
    Nothing is anti-aliased: at print resolution a hard edge is what a
    guide should have."""

    def __init__(self, image: Image.Image, px_per_mm: float) -> None:
        self._draw = ImageDraw.Draw(image)
        self._s = px_per_mm
        self._width_mm = 0.2
        self._stroke: tuple[int, int, int] = (0, 0, 0)
        self._fill: tuple[int, int, int] = (0, 0, 0)
        self._dash: tuple[float, float, float] | None = None

    def set_line_width(self, width: float) -> None:
        self._width_mm = width

    def set_draw_color(self, r: int, g: int, b: int) -> None:
        self._stroke = (r, g, b)

    def set_fill_color(self, r: int, g: int, b: int) -> None:
        self._fill = (r, g, b)

    def set_dash_pattern(self, dash: float = 0, gap: float = 0, phase: float = 0) -> None:
        # fpdf2: no gap given means gaps as long as the dashes.
        self._dash = (dash, gap or dash, phase) if dash > 0 else None

    def _inked(self, length: float) -> list[tuple[float, float]]:
        """The stretches of a `length`-long stroke that carry ink."""
        if self._dash is None:
            return [(0.0, length)]
        dash, gap, phase = self._dash
        period = dash + gap
        spans: list[tuple[float, float]] = []
        start = -(phase % period)
        while start < length:
            a, b = max(start, 0.0), min(start + dash, length)
            if b > a:
                spans.append((a, b))
            start += period
        return spans

    def _span_px(self, lo_mm: float, hi_mm: float) -> tuple[int, int]:
        """Inclusive pixel range covering [lo_mm, hi_mm], at least 1px."""
        lo = round(lo_mm * self._s)
        hi = max(lo + 1, round(hi_mm * self._s))
        return lo, hi - 1

    def _stroke_px(self, centre_mm: float) -> tuple[int, int]:
        """Inclusive pixel range of the stroke's thickness about its centre
        line: the same whole number of pixels wherever the line falls, so
        two guides of one width never come out a pixel apart."""
        width = max(1, round(self._width_mm * self._s))
        lo = round(centre_mm * self._s - width / 2)
        return lo, lo + width - 1

    def line(self, x1: float, y1: float, x2: float, y2: float) -> None:
        length = math.hypot(x2 - x1, y2 - y1)
        if length <= 0:
            return
        ux, uy = (x2 - x1) / length, (y2 - y1) / length
        for a, b in self._inked(length):
            ax, ay, bx, by = x1 + ux * a, y1 + uy * a, x1 + ux * b, y1 + uy * b
            if x1 == x2:
                px0, px1 = self._stroke_px(ax)
                py0, py1 = self._span_px(min(ay, by), max(ay, by))
            elif y1 == y2:
                px0, px1 = self._span_px(min(ax, bx), max(ax, bx))
                py0, py1 = self._stroke_px(ay)
            else:  # no guide is diagonal today; kept honest rather than wrong
                self._draw.line(
                    [(ax * self._s, ay * self._s), (bx * self._s, by * self._s)],
                    fill=self._stroke,
                    width=max(1, round(self._width_mm * self._s)),
                )
                continue
            self._draw.rectangle([px0, py0, px1, py1], fill=self._stroke)

    def arc(self, x: float, y: float, a: float, start_angle: float, end_angle: float) -> None:
        """fpdf2's arc: (x, y) is the bounding box's top-left, `a` its
        diameter, angles from 3 o'clock running clockwise on the page —
        which is PIL's convention too. PIL strokes inward from its box, so
        the box is grown by half the stroke to keep it centred."""
        radius = a / 2
        if radius <= 0:
            return
        cx, cy = x + radius, y + radius
        outer = radius + self._width_mm / 2
        box = [
            (cx - outer) * self._s,
            (cy - outer) * self._s,
            (cx + outer) * self._s,
            (cy + outer) * self._s,
        ]
        width = max(1, round(self._width_mm * self._s))
        arc_mm = math.radians(end_angle - start_angle) * radius
        for lo, hi in self._inked(arc_mm):
            self._draw.arc(
                box,
                start_angle + math.degrees(lo / radius),
                start_angle + math.degrees(hi / radius),
                fill=self._stroke,
                width=width,
            )

    def rect(self, x: float, y: float, w: float, h: float, style: str = "F") -> None:
        px0, px1 = self._span_px(x, x + w)
        py0, py1 = self._span_px(y, y + h)
        self._draw.rectangle([px0, py0, px1, py1], fill=self._fill)


# How many decoded card images render_page_images keeps between uses, in
# bytes of RGB. A page image can't cache JPEG bytes the way build_pdf does
# (it needs pixels, and a PNG page shouldn't inherit a JPEG's loss), and a
# bled card at 1200 DPI is ~38MB decoded — so the cache is bounded by size
# rather than holding every unique card of the deck. Sized to hold a few
# cards at 1200 DPI (enough for the copies of one card, which sort next to
# each other, and for a Back Image across a Back Page) and a whole deck at
# 300.
_PAGE_IMAGE_CACHE_BYTES = 256 * 1024 * 1024

# What preparing one card costs at its peak, as a multiple of its finished
# RGB size: the decoded RGBA, the corner flatten and the bleed fan-out each
# hold several whole-image arrays at once. Measured at ~13x (a 39MB card at
# 1200 DPI peaks ~510MB above where it started); rounded up so the whole
# estimate lands on the measured peak of an A4 sheet at 1200 DPI (~1.4GB)
# rather than under it.
_CARD_PREP_PEAK_FACTOR = 18


def page_sides(
    page_count: int, *, back_printing: bool, page_order: PageOrder
) -> list[bool]:
    """is_back for each image render_page_images yields, in order — the
    PDF's page order, without rendering anything."""
    fronts, backs = [False] * page_count, [True] * page_count
    if not back_printing:
        return fronts
    if page_order is PageOrder.FRONTS_THEN_BACKS:
        return fronts + backs
    return [side for pair in zip(fronts, backs) for side in pair]


def page_image_pixels(layout: PageLayout, export_dpi: int) -> tuple[int, int]:
    """The size of one page image: the sheet at `export_dpi`."""
    px_per_mm = export_dpi / MM_PER_IN
    return (
        max(1, round(layout.page_w_mm * px_per_mm)),
        max(1, round(layout.page_h_mm * px_per_mm)),
    )


def page_image_memory_estimate(
    pages: list[list[PrintSlot]], *, layout: PageLayout, export_dpi: int
) -> int:
    """Roughly the most memory render_page_images holds at once, in bytes:
    the page itself, the card cache, and one card being prepared.

    The last term follows the largest SOURCE resolution, not the export
    DPI: a card is flattened at its native size before it is resized, so a
    300 DPI sheet made from 1200 DPI upscales still pays the 1200 DPI
    price for a moment. An estimate for refusing the hopeless up front
    (see host_memory), not an accounting."""
    width, height = page_image_pixels(layout, export_dpi)
    page_bytes = width * height * 3

    def card_bytes(dpi: float) -> int:
        w, h = bled_target_pixels(dpi, layout.bleed_mm)
        return w * h * 3

    source_dpi = max(
        [export_dpi]
        + [
            face.dpi
            for page in pages
            for slot in page
            for face in (slot.front, slot.reverse)
            if face is not None
        ]
    )
    cached = min(_PAGE_IMAGE_CACHE_BYTES, layout.cards_per_page * card_bytes(export_dpi))
    return page_bytes + cached + _CARD_PREP_PEAK_FACTOR * card_bytes(source_dpi)


def _fit_to_box(image: Image.Image, box: tuple[int, int]) -> Image.Image:
    """`image` made exactly `box` pixels without resampling it, for a box a
    pixel or two off: cropped where it is over, and where it is short its
    last column or row repeated.

    The short case is not cosmetic. Cards that touch (no spacing) sit a
    fractional number of pixels apart — 65 mm is 3070.87 px at 1200 DPI —
    so every few cards the next one starts a pixel further on than the
    last one's 3070 px reach, and the page's white showed through as a
    hairline between them. A PDF has no such seam: it stretches each image
    over its exact box. The repeated pixels are the outer edge of the
    bleed, which is itself the card's edge repeated."""
    w, h = box
    out = Image.new("RGB", box)
    out.paste(image.crop((0, 0, min(w, image.width), min(h, image.height))), (0, 0))
    if image.width < w:
        column = out.crop((image.width - 1, 0, image.width, h))
        for x in range(image.width, w):
            out.paste(column, (x, 0))
    if image.height < h:
        row = out.crop((0, image.height - 1, w, image.height))
        for y in range(image.height, h):
            out.paste(row, (0, y))
    return out


def render_page_images(
    pages: list[list[PrintSlot]],
    *,
    layout: PageLayout,
    export_dpi: int,
    guides: GuideVisibility | None = None,
    back_printing: bool = False,
    back_layout: PageLayout | None = None,
    reverse_fill: ReverseFill = ReverseFill.BACK_IMAGE,
    flip_edge: FlipEdge = FlipEdge.LONG,
    page_order: PageOrder = PageOrder.DUPLEX,
    registration: RegistrationMarks | None = None,
    back_images: Mapping[str, BackSource] | None = None,
    default_back_hash: str | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> Iterator[tuple[bool, Image.Image]]:
    """build_pdf's pages as raster images: yields (is_back, image) per
    page, in the PDF's page order, each the whole sheet at `export_dpi` on
    white. Same arguments and same meaning as build_pdf; the cards are
    placed by the same _placed_cells and the marks drawn by the same
    _draw_page_marks, so a page image is the PDF page, rasterised.

    A generator on purpose: an A4 sheet at 1200 DPI is ~420MB of pixels,
    so the caller encodes and drops each page before the next is built.

    `checkpoint()` is called before each card image's expensive work and
    may raise to abort (pdf_jobs.PdfRenderCanceled does).

    Colour: an image file has one colour profile, where a PDF page can
    give every card its own. A page whose cards all carry the same
    profile is that page, pixels untouched, with the profile in
    `image.info["icc_profile"]` for the caller to save. Otherwise the page
    is sRGB — what untagged art is, so nearly always, and again nothing is
    touched — and only a card in some other space sharing a page with
    sRGB art is converted to it, so that it still looks as its artist
    made it. `info` has no profile then; the caller tags sRGB."""
    guides = guides or GuideVisibility()
    back_layout = back_layout or layout
    back_images = back_images or {}
    px_per_mm = export_dpi / MM_PER_IN
    rotate_backs = back_pages_are_rotated(layout, flip_edge)

    cache: dict[tuple[Path, bool, bool], Image.Image] = {}
    cached_bytes = 0
    profiles: dict[Path, bytes | None] = {}

    def profile_of(source: Path, face: FaceResult | None) -> bytes | None:
        if source not in profiles:
            profiles[source] = _source_profile(source, face)
        return profiles[source]

    def cell_image(
        source: Path,
        face: FaceResult | None,
        back: BackSource | None,
        rotate: bool,
        to_srgb: bool,
    ) -> Image.Image:
        nonlocal cached_bytes
        key = (source, rotate, to_srgb)
        image = cache.pop(key, None)
        if image is None:
            if checkpoint is not None:
                checkpoint()
            image = _cell_image(
                source, face, back, export_dpi=export_dpi, bleed_mm=layout.bleed_mm, rotate=rotate
            )
            if image.mode != "RGB":  # convert() copies even when there is nothing to do
                image = image.convert("RGB")
            if to_srgb:
                image = _to_srgb(image, profile_of(source, face) or b"")
            cached_bytes += image.width * image.height * 3
        # Re-inserted either way, so the dict's order is least recently
        # used first and eviction takes from the front.
        cache[key] = image
        while cached_bytes > _PAGE_IMAGE_CACHE_BYTES and len(cache) > 1:
            evicted = cache.pop(next(iter(cache)))
            cached_bytes -= evicted.width * evicted.height * 3
        return image

    for cells, is_back in _page_sequence(
        pages,
        layout=layout,
        back_printing=back_printing,
        flip_edge=flip_edge,
        page_order=page_order,
    ):
        page_layout = back_layout if is_back else layout
        page = Image.new("RGB", page_image_pixels(page_layout, export_dpi), (255, 255, 255))
        placed = list(
            _placed_cells(
                cells,
                is_back=is_back,
                page_layout=page_layout,
                back_images=back_images,
                default_back_hash=default_back_hash,
                reverse_fill=reverse_fill,
            )
        )
        on_page = {profile_of(source, face) for _, _, source, face, _ in placed}
        shared = next(iter(on_page)) if len(on_page) == 1 else None
        if shared is not None:
            # One space for the whole page: it is the page's.
            page.info["icc_profile"] = shared
        for x, y, source, face, back in placed:
            foreign = shared is None and not _is_srgb(profile_of(source, face))
            image = cell_image(source, face, back, is_back and rotate_backs, foreign)
            x0, y0 = round(x * px_per_mm), round(y * px_per_mm)
            box = (
                round((x + page_layout.bled_card_w_mm) * px_per_mm) - x0,
                round((y + page_layout.bled_card_h_mm) * px_per_mm) - y0,
            )
            # Pasted pixel for pixel: the image is already the bled card at
            # this DPI, give or take the pixel its box's rounding moves by,
            # and resampling it to chase that pixel would only soften it.
            if abs(image.width - box[0]) > 2 or abs(image.height - box[1]) > 2:
                image = image.resize(box, Image.Resampling.LANCZOS)
            elif image.size != box:
                image = _fit_to_box(image, box)
            page.paste(image, (x0, y0))
        _draw_page_marks(
            _RasterCanvas(page, px_per_mm),
            cells,
            page_layout,
            is_back=is_back,
            guides=guides,
            registration=registration,
        )
        yield is_back, page
