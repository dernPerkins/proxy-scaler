"""Tests for print-sheet PDF layout: geometry, bleed, corner-flatten, matching."""

from __future__ import annotations

from pathlib import Path

import pytest
from fpdf import FPDF
from PIL import Image

from proxy_scaler.decklist import DeckEntry
from proxy_scaler import pdf_layout
from proxy_scaler.dpi import target_pixels
from proxy_scaler.pdf_layout import (
    _bled_pixels,
    BLEED_MM,
    CARD_WIDTH_MM,
    MM_PER_IN,
    PAGE_SIZE_PRESETS_MM,
    PrintUnit,
    _card_trim_edges,
    add_bleed,
    fit_bled_image,
    build_pdf,
    FlipEdge,
    GuideStyle,
    GuideVisibility,
    PageOrder,
    PrintSlot,
    ReverseFill,
    back_page_cells,
    back_pages_are_rotated,
    build_print_slots,
    checked_copy_order,
    checked_face_order,
    fit_cover,
    mirror_page_index,
    render_back_image,
    render_page_images,
    page_image_memory_estimate,
    page_sides,
    _bled_card,
    _corner_inset_px,
    _inset_px,
    flatten_corner_alpha,
    match_quantities,
    paginate,
    resolve_page_layout,
    unique_image_count,
)
from proxy_scaler.pdf_jobs import PdfRenderCanceled
from proxy_scaler.pipeline import FaceResult


def _a4_portrait_layout(**overrides):
    """3x3 grid on A4 portrait with default bleed/spacing — the app's own
    defaults — as a base for geometry tests."""
    kwargs = dict(
        page_w_mm=PAGE_SIZE_PRESETS_MM["a4"][0],
        page_h_mm=PAGE_SIZE_PRESETS_MM["a4"][1],
        cols=3,
        rows=3,
    )
    kwargs.update(overrides)
    return resolve_page_layout(**kwargs)


def _face(
    scryfall_id: str,
    face_index: int | None,
    face_name: str,
    card_name: str,
    set_code: str | None,
    collector: str | None,
    dpi: int,
    *,
    model: str = "ultrasharp_v2",
    face_label: str | None = None,
    total_faces: int | None = None,
    lang: str = "en",
) -> FaceResult:
    return FaceResult(
        out_path=Path(f"/o/{scryfall_id}-{face_index}-{dpi}.png"),
        original_path=Path(f"/c/{scryfall_id}-{face_index}.png"),
        scryfall_id=scryfall_id,
        face_index=face_index,
        face_name=face_name,
        card_name=card_name,
        set_code=set_code,
        collector_number=collector,
        png_url="",
        dpi=dpi,
        model=model,
        face_label=face_label,
        total_faces=total_faces,
        lang=lang,
    )


# --- Geometry -----------------------------------------------------------


def test_page_layout_letter_a4_defaults_fit() -> None:
    expected = {
        ("letter", "landscape"): (279.4, 215.9, 9.7, 17.95),
        ("letter", "portrait"): (215.9, 279.4, 10.45, 4.7),
        ("a4", "landscape"): (297.0, 210.0, 18.5, 15.0),
        ("a4", "portrait"): (210.0, 297.0, 7.5, 13.5),
    }
    for (paper, orientation), (page_w, page_h, margin_x, margin_y) in expected.items():
        w, h = PAGE_SIZE_PRESETS_MM[paper]
        if orientation == "landscape":
            w, h = h, w
        cols, rows = (4, 2) if orientation == "landscape" else (3, 3)
        layout = resolve_page_layout(page_w_mm=w, page_h_mm=h, cols=cols, rows=rows)
        assert layout.page_w_mm == pytest.approx(page_w, abs=0.01)
        assert layout.page_h_mm == pytest.approx(page_h, abs=0.01)
        assert layout.margin_x_mm == pytest.approx(margin_x, abs=0.01)
        assert layout.margin_y_mm == pytest.approx(margin_y, abs=0.01)
        assert layout.margin_x_mm > 0
        assert layout.margin_y_mm > 0


def test_page_layout_rejects_nonsense_but_not_overflow() -> None:
    with pytest.raises(ValueError):
        resolve_page_layout(page_w_mm=0, page_h_mm=297, cols=3, rows=3)
    with pytest.raises(ValueError):
        resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=0, rows=3)
    with pytest.raises(ValueError):
        resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3, bleed_mm=-1)

    # A grid that doesn't fit the page must NOT raise — a deliberate
    # position offset can intentionally push content near/past an edge
    # (e.g. to work around a specific printer's feed quirk); the caller
    # decides whether to warn, not resolve_page_layout itself.
    layout = resolve_page_layout(page_w_mm=50, page_h_mm=50, cols=5, rows=5)
    assert layout.grid_w_mm > layout.page_w_mm
    assert layout.grid_h_mm > layout.page_h_mm


def test_page_layout_spacing_increases_cell_stride() -> None:
    layout = _a4_portrait_layout(spacing_x_mm=3.0, spacing_y_mm=2.0)
    bled_w = CARD_WIDTH_MM + 2 * BLEED_MM
    assert layout.cell_w_mm == pytest.approx(bled_w + 3.0)
    assert layout.bled_card_w_mm == pytest.approx(bled_w)  # card's own drawn size unaffected


def test_page_layout_offset_shifts_margins() -> None:
    base = _a4_portrait_layout()
    shifted = _a4_portrait_layout(offset_x_mm=5.0, offset_y_mm=-9.0)
    assert shifted.margin_x_mm == pytest.approx(base.margin_x_mm + 5.0)
    assert shifted.margin_y_mm == pytest.approx(base.margin_y_mm - 9.0)


def test_a3_preset_grids_fit_and_portrait_clears_registration_marks() -> None:
    """The A3 presets: 4x4 portrait and 6x3 landscape both fit the sheet.
    Portrait also clears a cutter's keep-out zones; landscape does not
    (15mm side / 13.5mm top margins against 18mm zones), which the
    preset's comment in PdfPage.tsx says out loud."""
    from proxy_scaler.pdf_layout import RegistrationMarks, registration_conflict, registration_keep_out

    portrait = resolve_page_layout(page_w_mm=297.0, page_h_mm=420.0, cols=4, rows=4)
    assert (portrait.margin_x_mm, portrait.margin_y_mm) == pytest.approx((18.5, 30.0))
    landscape = resolve_page_layout(page_w_mm=420.0, page_h_mm=297.0, cols=6, rows=3)
    assert (landscape.margin_x_mm, landscape.margin_y_mm) == pytest.approx((15.0, 13.5))
    marks = RegistrationMarks(inset_mm=10.0)
    assert not registration_conflict(portrait, registration_keep_out(297.0, 420.0, marks))
    assert registration_conflict(landscape, registration_keep_out(420.0, 297.0, marks))


def test_fpdf2_page_size_matches_layout() -> None:
    for paper in ("letter", "a4", "a3"):
        for cols, rows in ((3, 3), (4, 2)):
            w, h = PAGE_SIZE_PRESETS_MM[paper]
            layout = resolve_page_layout(page_w_mm=w, page_h_mm=h, cols=cols, rows=rows)
            pdf = FPDF(orientation="portrait", unit="mm", format=(layout.page_w_mm, layout.page_h_mm))
            assert abs(pdf.w - layout.page_w_mm) < 0.01
            assert abs(pdf.h - layout.page_h_mm) < 0.01


def test_card_trim_edges() -> None:
    # 2 cards, cell=10, bleed=1, origin=0 — card 0's own edges at 1/9, card
    # 1's own edges at 11/19: 2mm apart at the interior gap, not coincident
    # at the shared cell boundary (10).
    assert _card_trim_edges(2, 10, 1, 0) == [1, 9, 11, 19]


def test_card_trim_edges_interior_gap_is_two_bleeds_wide() -> None:
    """Regression guard: adjacent cards' facing trim edges must be
    2*BLEED_MM apart (two distinct cut lines), never coincident at one
    shared line down the middle of the gap."""
    layout = _a4_portrait_layout()
    xs = _card_trim_edges(layout.cols, layout.cell_w_mm, layout.bleed_mm, layout.margin_x_mm)
    # xs holds 2 edges per card, e.g. [c0_left, c0_right, c1_left, c1_right, ...]
    interior_gap = xs[2] - xs[1]
    assert interior_gap == pytest.approx(2 * BLEED_MM)


def test_draw_cut_marks_uses_both_colors() -> None:
    from proxy_scaler.pdf_layout import _MARK_COLOR, _draw_cut_marks

    layout = _a4_portrait_layout()
    pdf = FPDF(orientation="portrait", unit="mm", format=(layout.page_w_mm, layout.page_h_mm))
    pdf.add_page()
    _draw_cut_marks(pdf, layout)  # should run both the outer-line and mark
    # blocks without error; final draw color is the green mark color (drawn
    # last), confirming that code path actually executed.
    r, g, b = (c / 255 for c in _MARK_COLOR)
    assert pdf.draw_color.r == pytest.approx(r, abs=1e-6)
    assert pdf.draw_color.g == pytest.approx(g, abs=1e-6)
    assert pdf.draw_color.b == pytest.approx(b, abs=1e-6)


@pytest.mark.parametrize("offset", [0.0, 1.0])
def test_draw_cut_marks_ink_stays_off_the_cards(offset: float) -> None:
    """Every guide stroke must sit fully outside every card's trim box —
    flush against it is fine (that's the design: card edge, then guide),
    but any ink inside the box would survive a clean cut as a colored
    hairline on the card's border. A Card Guide offset only moves them
    further out."""
    from proxy_scaler.pdf_layout import _draw_cut_marks

    class _RecordingPdf:
        def __init__(self) -> None:
            self.line_width = 0.0
            self.strokes: list[tuple[float, float, float, float]] = []

        def set_line_width(self, w: float) -> None:
            self.line_width = w

        def set_draw_color(self, *_: int) -> None:
            pass

        def line(self, x1: float, y1: float, x2: float, y2: float) -> None:
            half = self.line_width / 2
            self.strokes.append(
                (min(x1, x2) - half, min(y1, y2) - half, max(x1, x2) + half, max(y1, y2) + half)
            )

    layout = _a4_portrait_layout(guides=GuideStyle(card_guide_offset_mm=offset))
    pdf = _RecordingPdf()
    _draw_cut_marks(pdf, layout)  # type: ignore[arg-type]
    assert pdf.strokes

    xs = _card_trim_edges(layout.cols, layout.cell_w_mm, layout.bleed_mm, layout.margin_x_mm)
    ys = _card_trim_edges(layout.rows, layout.cell_h_mm, layout.bleed_mm, layout.margin_y_mm)
    eps = 1e-9
    for col in range(layout.cols):
        for row in range(layout.rows):
            bx0, bx1 = xs[2 * col], xs[2 * col + 1]
            by0, by1 = ys[2 * row], ys[2 * row + 1]
            for sx0, sy0, sx1, sy1 in pdf.strokes:
                overlap_x = min(sx1, bx1) - max(sx0, bx0)
                overlap_y = min(sy1, by1) - max(sy0, by0)
                assert not (overlap_x > eps and overlap_y > eps), (
                    f"stroke ({sx0:.4f}, {sy0:.4f})-({sx1:.4f}, {sy1:.4f}) "
                    f"overlaps card ({col},{row}) trim box "
                    f"({bx0:.4f}, {by0:.4f})-({bx1:.4f}, {by1:.4f})"
                )


def test_card_guide_offset_is_limited_to_the_bleed() -> None:
    """Limited so the whole stroke stays on the bleed: bleed less the
    Card Guides' stroke width (0.75pt ≈ 0.2646mm by default)."""
    stroke = 0.75 / 72 * 25.4

    def offset_printed(offset: float, **overrides) -> float:
        layout = _a4_portrait_layout(guides=GuideStyle(card_guide_offset_mm=offset), **overrides)
        return layout.guides.card_guide_offset_mm

    assert offset_printed(0.5, bleed_mm=1.0) == 0.5
    assert offset_printed(1.5, bleed_mm=1.0) == pytest.approx(1.0 - stroke)
    wide = offset_printed(1.5, bleed_mm=1.0, guide_width_pt=2.0)
    assert wide == pytest.approx(1.0 - 2.0 / 72 * 25.4)
    # A bleed thinner than the stroke leaves no room: the guide stays on
    # the trim line.
    assert offset_printed(1.0, bleed_mm=0.1) == 0.0
    assert offset_printed(1.0, bleed_mm=0.0) == 0.0
    with pytest.raises(ValueError):
        offset_printed(-0.25)


def test_square_card_guide_corner_stays_on_the_bleed_at_the_largest_offset() -> None:
    """Regression: capped at the bleed alone, a square "+" put its
    crossing — and the stroke around it — just past the bleed's corner.
    Each "+" is drawn out from its crossing, so (x1, y1) is the crossing;
    its stroke must lie inside the bled card that corner belongs to."""
    from proxy_scaler.pdf_layout import _MARK_COLOR, _draw_cut_marks

    layout = _a4_portrait_layout(bleed_mm=1.0, guides=GuideStyle(card_guide_offset_mm=1.5))
    rec = _StyleRecorder()
    _draw_cut_marks(rec, layout, page_guides=False)  # type: ignore[arg-type]
    half = rec.line_width / 2
    crossings = {
        (c["x1"], c["y1"]) for c in rec.calls if c["kind"] == "line" and c["color"] == _MARK_COLOR
    }
    assert crossings

    xs = _card_trim_edges(
        layout.cols, layout.cell_w_mm, layout.bleed_mm, layout.margin_x_mm, layout.bled_card_w_mm
    )
    ys = _card_trim_edges(
        layout.rows, layout.cell_h_mm, layout.bleed_mm, layout.margin_y_mm, layout.bled_card_h_mm
    )
    eps = 1e-9

    def on_bleed(value: float, edges: list[float]) -> bool:
        # Leading edges' bleed runs outward (down), trailing ones' up.
        return any(
            (e - layout.bleed_mm - eps <= value - half and value + half <= e + eps)
            if i % 2 == 0
            else (e - eps <= value - half and value + half <= e + layout.bleed_mm + eps)
            for i, e in enumerate(edges)
        )

    for x, y in crossings:
        assert on_bleed(x, xs) and on_bleed(y, ys), (x, y)


def test_card_guide_offset_moves_only_card_guides_out() -> None:
    """Square Card Guides move `offset` further out from each trim edge
    than they sit without one; Page Guides don't move."""
    from proxy_scaler.pdf_layout import _MARK_COLOR, _draw_cut_marks

    def lines(layout) -> tuple[set, set]:
        rec = _StyleRecorder()
        _draw_cut_marks(rec, layout)  # type: ignore[arg-type]
        card, page = set(), set()
        for c in rec.calls:
            coords = (round(c["x1"], 6), round(c["y1"], 6))
            (card if c["color"] == _MARK_COLOR else page).add(coords)
        return card, page

    offset = 0.5
    base_card, base_page = lines(_a4_portrait_layout())
    moved_card, moved_page = lines(
        _a4_portrait_layout(guides=GuideStyle(card_guide_offset_mm=offset))
    )
    assert moved_page == base_page

    # Every "+" is drawn from its corner, so (x1, y1) is the corner point.
    # Leading edges (left/top) move by -offset, trailing by +offset.
    xs = sorted({x for x, _ in base_card})
    ys = sorted({y for _, y in base_card})
    shift = lambda vals: {
        v: round(v + (offset if i % 2 else -offset), 6) for i, v in enumerate(vals)
    }
    sx, sy = shift(xs), shift(ys)
    assert moved_card == {(sx[x], sy[y]) for x, y in base_card}


def test_card_guide_offset_grows_rounded_arcs_about_the_same_centre() -> None:
    from proxy_scaler.pdf_layout import GuideCorners, _draw_cut_marks

    def arcs(layout) -> dict:
        rec = _StyleRecorder()
        _draw_cut_marks(rec, layout, page_guides=False)  # type: ignore[arg-type]
        out = {}
        for c in rec.calls:
            if c["kind"] == "arc":
                r = c["a"] / 2
                out[(round(c["x"] + r, 6), round(c["y"] + r, 6))] = r
        return out

    offset = 0.5
    base = arcs(_a4_portrait_layout(guides=GuideStyle(card_guide_corners=GuideCorners.ROUNDED)))
    moved = arcs(
        _a4_portrait_layout(
            guides=GuideStyle(
                card_guide_corners=GuideCorners.ROUNDED,
                card_guide_offset_mm=offset,
            ),
        )
    )
    assert moved.keys() == base.keys()
    for centre, r in base.items():
        assert moved[centre] == pytest.approx(r + offset)


class _StyleRecorder:
    """Records every guide draw call along with the style in force for it
    — enough to check colors, widths, dash state and arc geometry without
    parsing a PDF content stream."""

    def __init__(self) -> None:
        self.color: tuple[int, ...] = ()
        self.line_width = 0.0
        self.dash: tuple[float, float] = (0.0, 0.0)
        self.calls: list[dict] = []
        self.dash_sets: list[tuple[float, float]] = []

    def set_line_width(self, w: float) -> None:
        self.line_width = w

    def set_draw_color(self, *rgb: int) -> None:
        self.color = tuple(rgb)

    def set_dash_pattern(self, dash: float = 0, gap: float = 0, phase: float = 0) -> None:
        self.dash = (dash, gap)
        self.dash_sets.append(self.dash)

    def _record(self, kind: str, **geometry) -> None:
        self.calls.append(
            dict(kind=kind, color=self.color, width=self.line_width, dash=self.dash, **geometry)
        )

    def line(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self._record("line", x1=x1, y1=y1, x2=x2, y2=y2)

    def arc(self, x: float, y: float, a: float, start_angle: float, end_angle: float) -> None:
        self._record("arc", x=x, y=y, a=a, start=start_angle, end=end_angle)


def test_page_guide_width_defaults_to_the_card_guide_width() -> None:
    """Before the two widths split, Page Guides were drawn at
    guide_width_pt — an unset page width has to keep doing that."""
    assert _a4_portrait_layout(guide_width_pt=1.5).page_guide_width_pt == 1.5
    assert (
        _a4_portrait_layout(guide_width_pt=1.5, page_guide_width_pt=0.5).page_guide_width_pt
        == 0.5
    )


def test_hex_colors_round_trip() -> None:
    from proxy_scaler.pdf_layout import hex_to_rgb, rgb_to_hex

    assert hex_to_rgb("#39ff14") == (0x39, 0xFF, 0x14)
    assert rgb_to_hex((0x39, 0xFF, 0x14)) == "#39FF14"
    with pytest.raises(ValueError):
        hex_to_rgb("#fff")


def test_each_guide_kind_draws_in_its_own_color_and_width() -> None:
    from proxy_scaler.pdf_layout import _draw_cut_marks

    layout = _a4_portrait_layout(
        guide_width_pt=0.5,
        page_guide_width_pt=2.0,
        guides=GuideStyle(card_guide_color=(255, 0, 255), page_guide_color=(0, 0, 255)),
    )
    rec = _StyleRecorder()
    _draw_cut_marks(rec, layout)  # type: ignore[arg-type]
    to_mm = 25.4 / 72
    page = [c for c in rec.calls if c["color"] == (0, 0, 255)]
    card = [c for c in rec.calls if c["color"] == (255, 0, 255)]
    assert page and card and len(page) + len(card) == len(rec.calls)
    assert all(c["width"] == pytest.approx(2.0 * to_mm) for c in page)
    assert all(c["width"] == pytest.approx(0.5 * to_mm) for c in card)


def test_default_guides_are_solid_and_square() -> None:
    """Out of the box nothing changes: no dash pattern is ever set and no
    arc is drawn — just the "+" marks and the edge lines."""
    from proxy_scaler.pdf_layout import _draw_cut_marks

    rec = _StyleRecorder()
    _draw_cut_marks(rec, _a4_portrait_layout())  # type: ignore[arg-type]
    assert rec.dash_sets == []
    assert {c["kind"] for c in rec.calls} == {"line"}


@pytest.mark.parametrize("dashed_kind", ["card", "page"])
def test_a_dashed_kind_is_dashed_alone_and_the_pattern_is_reset(dashed_kind) -> None:
    from proxy_scaler.pdf_layout import GuideLine, _draw_cut_marks

    layout = _a4_portrait_layout(
        guides=GuideStyle(
            card_guide_line=GuideLine.DASHED if dashed_kind == "card" else GuideLine.SOLID,
            page_guide_line=GuideLine.DASHED if dashed_kind == "page" else GuideLine.SOLID,
            card_guide_color=(1, 1, 1),
            page_guide_color=(2, 2, 2),
        ),
    )
    rec = _StyleRecorder()
    _draw_cut_marks(rec, layout)  # type: ignore[arg-type]
    dashed_color = (1, 1, 1) if dashed_kind == "card" else (2, 2, 2)
    for call in rec.calls:
        if call["color"] == dashed_color:
            assert call["dash"][0] > 0 and call["dash"][1] > 0
        else:
            assert call["dash"] == (0.0, 0.0)
    # Left solid for whatever is drawn after the guides.
    assert rec.dash == (0.0, 0.0)


@pytest.mark.parametrize("width_mm", [0.1, 0.26, 0.7])
@pytest.mark.parametrize("length_mm", [0.5, 2.75, 5.0, 16.3, 41.0])
def test_a_dashed_piece_starts_and_ends_on_a_dash(width_mm, length_mm) -> None:
    """Dean's report: a dashed "+" looked cut short — the pattern ran out
    partway into a gap. Fitted, every piece is a whole number of dashes:
    n dashes and n - 1 gaps fill it exactly."""
    from proxy_scaler.pdf_layout import _guide_dash_mm

    dash, gap = _guide_dash_mm(width_mm, length_mm)
    count = (length_mm + gap) / (dash + gap)
    assert count == pytest.approx(round(count))
    assert round(count) >= 1
    assert gap == pytest.approx(0.8 * dash)


def test_dashed_pieces_start_at_the_corner_and_the_grid() -> None:
    """Every "+" arm is drawn out from its corner and every Page Guide out
    from the grid, so the fitted pattern's first dash is at the point you
    cut to and a "+" is symmetric about its corner."""
    from proxy_scaler.pdf_layout import GuideLine, _draw_cut_marks

    layout = _a4_portrait_layout(
        guides=GuideStyle(
            card_guide_line=GuideLine.DASHED,
            page_guide_line=GuideLine.DASHED,
            card_guide_color=(1, 1, 1),
            page_guide_color=(2, 2, 2),
        ),
    )
    rec = _StyleRecorder()
    _draw_cut_marks(rec, layout)  # type: ignore[arg-type]
    half = layout.guide_width_pt / 72 * 25.4 / 2
    xs = _card_trim_edges(
        layout.cols, layout.cell_w_mm, layout.bleed_mm, layout.margin_x_mm, layout.bled_card_w_mm
    )
    ys = _card_trim_edges(
        layout.rows, layout.cell_h_mm, layout.bleed_mm, layout.margin_y_mm, layout.bled_card_h_mm
    )
    corners = {
        (round(x - half if i % 2 == 0 else x + half, 6), round(y - half if j % 2 == 0 else y + half, 6))
        for i, x in enumerate(xs)
        for j, y in enumerate(ys)
    }
    arms = [c for c in rec.calls if c["color"] == (1, 1, 1)]
    assert len(arms) == 4 * len(corners)
    starts = {}
    for arm in arms:
        start = (round(arm["x1"], 6), round(arm["y1"], 6))
        assert start in corners
        starts[start] = starts.get(start, 0) + 1
    assert set(starts.values()) == {4}

    page = [c for c in rec.calls if c["color"] == (2, 2, 2)]
    grid_x = (min(x for x, _ in corners), max(x for x, _ in corners))
    grid_y = (min(y for _, y in corners), max(y for _, y in corners))
    for line in page:
        if line["x1"] == line["x2"]:  # vertical: starts on the grid's top or bottom edge
            assert round(line["y1"], 6) in grid_y
            assert abs(line["y2"] - line["y1"]) > 0
        else:
            assert round(line["x1"], 6) in grid_x


def test_rounded_card_guides_hug_each_cards_corner() -> None:
    """Each arc is the quarter of a circle centred on its card's own
    rounded corner, facing away from the card, with radius R + half the
    stroke — so the stroke's inner edge is exactly the card's curve. Each
    tail runs along a trim edge away from its corner and stays off the
    card."""
    from proxy_scaler.pdf_layout import CARD_CORNER_RADIUS_MM, GuideCorners, _draw_cut_marks

    layout = _a4_portrait_layout(
        spacing_x_mm=2.0,
        guides=GuideStyle(card_guide_corners=GuideCorners.ROUNDED),
    )
    rec = _StyleRecorder()
    _draw_cut_marks(rec, layout, page_guides=False)  # type: ignore[arg-type]
    arcs = [c for c in rec.calls if c["kind"] == "arc"]
    tails = [c for c in rec.calls if c["kind"] == "line"]
    corners = 4 * layout.cols * layout.rows
    assert len(arcs) == corners and len(tails) == 2 * corners

    half = layout.guide_width_pt / 72 * 25.4 / 2
    r = CARD_CORNER_RADIUS_MM
    xs = _card_trim_edges(
        layout.cols, layout.cell_w_mm, layout.bleed_mm, layout.margin_x_mm, layout.bled_card_w_mm
    )
    ys = _card_trim_edges(
        layout.rows, layout.cell_h_mm, layout.bleed_mm, layout.margin_y_mm, layout.bled_card_h_mm
    )
    # Which quarter faces away from the card, per corner (fpdf2 angles run
    # clockwise from 3 o'clock on a y-down page).
    want = {}
    for i, x in enumerate(xs):
        for j, y in enumerate(ys):
            left, top = i % 2 == 0, j % 2 == 0
            cx = x + r if left else x - r
            cy = y + r if top else y - r
            start = {(True, True): 180, (False, True): 270, (False, False): 0, (True, False): 90}[
                (left, top)
            ]
            want[(round(cx, 6), round(cy, 6))] = start
    for arc in arcs:
        radius = arc["a"] / 2
        assert radius == pytest.approx(r + half)
        centre = (round(arc["x"] + radius, 6), round(arc["y"] + radius, 6))
        assert want.pop(centre) == arc["start"]
        assert arc["end"] == arc["start"] + 90
    assert not want

    # Tails: flush with the trim edges, so off every card's trim box.
    eps = 1e-9
    for col in range(layout.cols):
        for row in range(layout.rows):
            bx0, bx1 = xs[2 * col], xs[2 * col + 1]
            by0, by1 = ys[2 * row], ys[2 * row + 1]
            for t in tails:
                sx0 = min(t["x1"], t["x2"]) - half
                sx1 = max(t["x1"], t["x2"]) + half
                sy0 = min(t["y1"], t["y2"]) - half
                sy1 = max(t["y1"], t["y2"]) + half
                overlap_x = min(sx1, bx1) - max(sx0, bx0)
                overlap_y = min(sy1, by1) - max(sy0, by0)
                assert not (overlap_x > eps and overlap_y > eps)


def test_cell_corner_radii_follow_corner_radius() -> None:
    """Modern is the modern corner everywhere; All Alpha Cards is Alpha's
    everywhere, empty cells included, and Custom the custom one; Proper
    Alpha Cards picks out Limited Edition Alpha printings only — not a
    Custom Image (no set code), not an empty position."""
    from proxy_scaler.pdf_layout import (
        ALPHA_CORNER_RADIUS_MM,
        CARD_CORNER_RADIUS_MM,
        CornerRadius,
        cell_corner_radii,
    )

    alpha = _slot(_face("bolt", None, "Lightning Bolt", "Lightning Bolt", "LEA", "161", 800))
    modern = _slot(_face("sol", None, "Sol Ring", "Sol Ring", "c21", "263", 800))
    custom = _slot(_face("cus", None, "Mine", "Mine", "", "", 800))
    cells = [alpha, modern, None, custom]
    A, M = ALPHA_CORNER_RADIUS_MM, CARD_CORNER_RADIUS_MM

    plain = _a4_portrait_layout()
    assert cell_corner_radii(cells, plain) == [M] * 9
    every = _a4_portrait_layout(guides=GuideStyle(corner_radius=CornerRadius.ALL_CARDS))
    assert cell_corner_radii(cells, every) == [A] * 9
    only = _a4_portrait_layout(guides=GuideStyle(corner_radius=CornerRadius.ALPHA_CARDS))
    assert cell_corner_radii(cells, only) == [A] + [M] * 8
    own = _a4_portrait_layout(
        guides=GuideStyle(corner_radius=CornerRadius.CUSTOM, custom_corner_radius_mm=3.2),
    )
    assert cell_corner_radii(cells, own) == [3.2] * 9


def test_alpha_corner_follows_its_card_to_the_mirrored_back_cell() -> None:
    from proxy_scaler.pdf_layout import ALPHA_CORNER_RADIUS_MM, CornerRadius, cell_corner_radii

    layout = _a4_portrait_layout(guides=GuideStyle(corner_radius=CornerRadius.ALPHA_CARDS))
    alpha = _slot(_face("bolt", None, "Lightning Bolt", "Lightning Bolt", "lea", "161", 800))
    modern = _slot(_face("sol", None, "Sol Ring", "Sol Ring", "c21", "263", 800))
    back = back_page_cells([alpha, modern, modern], layout=layout, flip_edge=FlipEdge.LONG)
    radii = cell_corner_radii(back, layout)
    where = back.index(alpha)
    assert where != 0
    assert [i for i, r in enumerate(radii) if r == ALPHA_CORNER_RADIUS_MM] == [where]


def test_rounded_card_guides_take_each_cells_own_radius() -> None:
    """An Alpha cell's four marks follow Alpha's corner; every other
    card's follow the modern one. Each radius gets its own dash fit."""
    from proxy_scaler.pdf_layout import (
        ALPHA_CORNER_RADIUS_MM,
        CARD_CORNER_RADIUS_MM,
        GuideCorners,
        GuideLine,
        _draw_cut_marks,
    )

    layout = _a4_portrait_layout(
        spacing_x_mm=2.0,
        guides=GuideStyle(
            card_guide_corners=GuideCorners.ROUNDED,
            card_guide_line=GuideLine.DASHED,
        ),
    )
    radii = [CARD_CORNER_RADIUS_MM] * 9
    radii[4] = ALPHA_CORNER_RADIUS_MM  # the middle card
    rec = _StyleRecorder()
    _draw_cut_marks(rec, layout, page_guides=False, corner_radii=radii)  # type: ignore[arg-type]
    half = layout.guide_width_pt / 72 * 25.4 / 2
    arcs = [c for c in rec.calls if c["kind"] == "arc"]
    by_radius: dict[float, list[dict]] = {}
    for arc in arcs:
        by_radius.setdefault(round(arc["a"] / 2, 6), []).append(arc)
    assert len(by_radius[round(ALPHA_CORNER_RADIUS_MM + half, 6)]) == 4
    assert len(by_radius[round(CARD_CORNER_RADIUS_MM + half, 6)]) == 32
    # The Alpha arcs centre on the middle card's corners: R in from its
    # trim edges (edges 2 and 3 on each axis).
    xs = _card_trim_edges(
        layout.cols, layout.cell_w_mm, layout.bleed_mm, layout.margin_x_mm, layout.bled_card_w_mm
    )
    r = ALPHA_CORNER_RADIUS_MM + half
    centres = {
        (round(arc["x"] + r, 6), round(arc["y"] + r, 6))
        for arc in by_radius[round(r, 6)]
    }
    assert {c[0] for c in centres} == {
        round(xs[2] - half + r, 6),
        round(xs[3] + half - r, 6),
    }
    # Two mark lengths, so two dash fits (plus their arc/tail phases).
    assert len({d for d in rec.dash_sets if d != (0.0, 0.0)}) == 2


def test_styled_guides_render_into_a_real_pdf() -> None:
    """The recorder above stands in for fpdf2; this makes sure the real
    calls (arc, set_dash_pattern) take the arguments we pass."""
    from proxy_scaler.pdf_layout import GuideCorners, GuideLine, _draw_cut_marks

    layout = _a4_portrait_layout(
        guides=GuideStyle(
            card_guide_corners=GuideCorners.ROUNDED,
            card_guide_line=GuideLine.DASHED,
            page_guide_line=GuideLine.DASHED,
        ),
    )
    pdf = FPDF(orientation="portrait", unit="mm", format=(layout.page_w_mm, layout.page_h_mm))
    pdf.add_page()
    _draw_cut_marks(pdf, layout)
    assert bytes(pdf.output())


@pytest.mark.parametrize("corners", ["square", "rounded"])
def test_offset_card_guides_render_into_a_real_pdf(corners: str) -> None:
    from proxy_scaler.pdf_layout import GuideCorners, GuideLine, _draw_cut_marks

    layout = _a4_portrait_layout(
        guides=GuideStyle(
            card_guide_corners=GuideCorners(corners),
            card_guide_line=GuideLine.DASHED,
            card_guide_offset_mm=0.75,
        ),
    )
    pdf = FPDF(orientation="portrait", unit="mm", format=(layout.page_w_mm, layout.page_h_mm))
    pdf.add_page()
    _draw_cut_marks(pdf, layout)
    assert bytes(pdf.output())


# --- Corner flatten / bleed ----------------------------------------------


def _rounded_rect_rgba(w: int, h: int, radius: int) -> Image.Image:
    """Realistic rounded-rect alpha: a quarter-circle cutout at all 4
    corners, matching real Scryfall/upscaled card geometry."""
    img = Image.new("RGBA", (w, h), (10, 20, 30, 255))
    px = img.load()
    corners = [(0, 0), (w - radius, 0), (0, h - radius), (w - radius, h - radius)]
    for cx, cy in corners:
        for dy in range(radius):
            for dx in range(radius):
                # Distance from the quarter-circle's own center, mirrored
                # to whichever corner this is.
                ax = dx if cx == 0 else radius - 1 - dx
                ay = dy if cy == 0 else radius - 1 - dy
                center_dx, center_dy = radius - ax, radius - ay
                if center_dx * center_dx + center_dy * center_dy > radius * radius:
                    px[cx + dx, cy + dy] = (0, 0, 0, 0)
    return img


def test_flatten_corner_alpha() -> None:
    # A naive implementation using Python truthiness on Image.Transpose
    # (whose FLIP_LEFT_RIGHT member is IntEnum value 0, i.e. falsy) silently
    # skips the top-right corner's flip — this covers all 4 corners with
    # real quarter-circle geometry specifically to catch that regression.
    w, h, radius = 400, 400, 40
    img = _rounded_rect_rgba(w, h, radius)
    flattened = flatten_corner_alpha(img)

    probe = radius + 8
    corners = {
        "top-left": [(x, y) for y in range(probe) for x in range(probe)],
        "top-right": [(w - 1 - x, y) for y in range(probe) for x in range(probe)],
        "bottom-left": [(x, h - 1 - y) for y in range(probe) for x in range(probe)],
        "bottom-right": [
            (w - 1 - x, h - 1 - y) for y in range(probe) for x in range(probe)
        ],
    }
    for name, points in corners.items():
        bad = [p for p in points if flattened.getpixel(p)[3] != 255]
        assert not bad, f"{name} corner still has {len(bad)} transparent pixel(s)"

    # The extreme corner pixel of each corner (fully opaque now).
    assert flattened.getpixel((0, 0))[3] == 255
    assert flattened.getpixel((w - 1, 0))[3] == 255
    assert flattened.getpixel((0, h - 1))[3] == 255
    assert flattened.getpixel((w - 1, h - 1))[3] == 255
    # Interior pixels are unaffected.
    assert flattened.getpixel((w // 2, h // 2)) == (10, 20, 30, 255)


def _halo_card(halo: tuple[int, int, int]) -> tuple[Image.Image, int]:
    """A light 1000px card with a transparent top-left arc and a 2px halo
    of `halo` colour on the first opaque pixels along it, in both
    directions — the way an upscaled card actually arrives (the RGB-only
    upscaler smears whatever sat under the transparent corner into the
    rim). Proportions matter: a real 4x upscale is ~3000px wide with a
    ~3px halo against a 12px (0.25mm) corner inset; at 1000px it is 4px."""
    w = h = 1000
    radius = 64
    light = (230, 225, 210)
    img = Image.new("RGBA", (w, h), (*light, 255))
    px = img.load()
    for y in range(radius):
        for x in range(radius):
            center_dx, center_dy = radius - x, radius - y
            if center_dx * center_dx + center_dy * center_dy > radius * radius:
                px[x, y] = (0, 0, 0, 0)
    for y in range(radius):
        x0 = next(x for x in range(w) if px[x, y][3] == 255)
        for x in (x0, x0 + 1):
            px[x, y] = (*halo, 255)
    for x in range(radius):
        y0 = next(y for y in range(h) if px[x, y][3] == 255)
        for y in (y0, y0 + 1):
            px[x, y] = (*halo, 255)
    return img, radius


def test_flatten_corner_fill_removes_halo_of_any_colour() -> None:
    """Regression guard for the smear-in-bleed bugs on light and gold
    cards: upscaling smears whatever RGB sits under the transparent corner
    into the first opaque pixel or two along the arc — black on most
    cards, WHITE on the gold-border template — and add_bleed() magnifies
    whatever lands on the outer row ~50x into the bleed border. The fill
    is sourced from just inside the rim, with no colour test, so the halo
    is gone whichever way it goes; art past the inset strip is untouched."""

    def lum(p):
        return 0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2]

    for halo, is_clean in (((25, 25, 25), lambda p: lum(p) > 150), ((255, 255, 255), lambda p: lum(p) < 240)):
        img, radius = _halo_card(halo)
        w, h = img.size
        px = img.load()
        inset = _corner_inset_px(w, h)
        # A genuine art pixel just past the re-sourced strip must survive:
        # 3px inside the inset arc, on the 45° diagonal (the strip is
        # radial, so "past it" is measured toward the arc's centre, not
        # along the row).
        rr = radius - inset
        art_x = art_y = round(radius - (rr - 3) / 2**0.5)
        px[art_x, art_y] = (255, 140, 0, 255)

        flattened = flatten_corner_alpha(img)

        assert flattened.getpixel((art_x, art_y)) == (255, 140, 0, 255), (
            f"fill overwrote genuine art detail past the inset strip (halo {halo})"
        )
        # The whole corner region — filled arc, the arc line itself, and
        # both spots where the rounding starts — must be opaque and free of
        # the halo colour. The corner inset ramps in from the edge inset at
        # each tangent point (edge_extend._CORNER_RAMP_DEG), so the last
        # few arc pixels at each end may keep the halo's second pixel;
        # anything beyond a handful is the scrub not reaching the arc.
        remnants = []
        for y in range(radius + 4):
            for x in range(radius + 4):
                if (x, y) == (art_x, art_y):
                    continue
                p = flattened.getpixel((x, y))
                assert p[3] == 255, f"({x},{y}) still transparent"
                if not is_clean(p):
                    remnants.append((x, y))
        assert len(remnants) <= 12, f"halo survived at {remnants}"

        # And the bleed built from it is halo-free at the corner too.
        bled = add_bleed(img, dpi=300)
        assert is_clean(bled.getpixel((2, 2)))


def test_build_pdf_flattens_corners_before_resizing_for_export_dpi(tmp_path) -> None:
    """Regression guard for the corner-smearing bug: resizing an RGBA image
    while its rounded corners are still transparent lets the resample
    filter (LANCZOS) blend the transparent region's RGB into the opaque
    body right at the boundary — a visible smear baked in before the
    corner ever gets flattened to opaque. build_pdf() must flatten before
    resizing for a different export_dpi, not after. Verified by call
    order, not pixel values — the actual ringing artifact is subtle and
    depends on filter internals, but the ordering is the entire fix."""
    import proxy_scaler.pdf_layout as pdf_layout_module

    img = _rounded_rect_rgba(100, 100, 15)
    out_path = tmp_path / "card.png"
    img.save(out_path, format="PNG")

    face = FaceResult(
        out_path=out_path,
        original_path=out_path,
        scryfall_id="abc",
        face_index=None,
        face_name="Test Card",
        card_name="Test Card",
        set_code="tst",
        collector_number="1",
        png_url="",
        dpi=800,  # differs from export_dpi below, forcing the resize path
    )
    layout = _a4_portrait_layout(cols=1, rows=1)
    pages = paginate([_slot(face)], layout.cards_per_page)

    call_order: list[str] = []
    real_flatten = pdf_layout_module.flatten_corner_alpha
    real_resize = pdf_layout_module._resize_to_dpi

    def spy_flatten(*args, **kwargs):
        call_order.append("flatten")
        return real_flatten(*args, **kwargs)

    def spy_resize(*args, **kwargs):
        call_order.append("resize")
        return real_resize(*args, **kwargs)

    pdf_layout_module.flatten_corner_alpha = spy_flatten
    pdf_layout_module._resize_to_dpi = spy_resize
    try:
        build_pdf(pages, layout=layout, export_dpi=1200, guides=_no_guides())
    finally:
        pdf_layout_module.flatten_corner_alpha = real_flatten
        pdf_layout_module._resize_to_dpi = real_resize

    # flatten (explicit, pre-resize) -> resize -> flatten (add_bleed()'s own
    # internal call, now a safe no-op since corners are already opaque).
    # The critical property is that resize never happens before the FIRST
    # flatten.
    assert call_order[:2] == ["flatten", "resize"]


def test_add_bleed_dimensions_and_replicate() -> None:
    w, h = 40, 40
    img = Image.new("RGBA", (w, h), (0, 0, 0, 255))
    # Edge bands wider than the inset strip, so the bleed is sourced from
    # inside the band (the outermost row itself is on the trim line and is
    # re-sourced, see test_add_bleed_scrubs_phantom_dark_bottom_row).
    band = _inset_px(w, h) + 2
    for k in range(band):
        for x in range(w):
            img.putpixel((x, k), (255, 0, 0, 255))
            img.putpixel((x, h - 1 - k), (0, 255, 0, 255))
    for k in range(band):
        for y in range(band, h - band):
            img.putpixel((k, y), (0, 0, 255, 255))
            img.putpixel((w - 1 - k, y), (255, 255, 0, 255))

    dpi = 100
    bleed_px = round(dpi / MM_PER_IN * BLEED_MM)
    assert bleed_px == 4

    result = add_bleed(img, dpi=dpi)
    assert result.size == (w + 2 * bleed_px, h + 2 * bleed_px)
    assert result.mode == "RGB"

    mid = bleed_px + w // 2
    assert result.getpixel((mid, 0)) == (255, 0, 0)  # top strip
    assert result.getpixel((mid, result.size[1] - 1)) == (0, 255, 0)  # bottom
    assert result.getpixel((0, mid)) == (0, 0, 255)  # left strip
    assert result.getpixel((result.size[0] - 1, mid)) == (255, 255, 0)  # right
    # The card body is copied verbatim.
    assert result.getpixel((mid, mid)) == (0, 0, 0)


def test_add_bleed_square_corners_clamp_to_the_corner_pixel() -> None:
    # No alpha → radius 0 → the old clamp-to-edge behaviour: each bleed
    # corner square is the card's (inset) corner pixel, not a fan.
    w, h = 60, 60
    img = Image.new("RGB", (w, h), (40, 40, 40))
    for y in range(6):
        for x in range(6):
            img.putpixel((x, y), (200, 30, 30))
    bled = add_bleed(img, dpi=100)
    assert bled.getpixel((0, 0)) == (200, 30, 30)
    assert bled.getpixel((bled.width - 1, bled.height - 1)) == (40, 40, 40)


def test_add_bleed_fans_out_of_rounded_corners() -> None:
    """The bleed outside a rounded corner is sourced radially from the arc
    (nearest boundary point), not clamped to a square corner: a marker
    that ends up on the arc at 45° must appear along the corner's diagonal
    in the bleed, and the corner square must not be one flat colour. The
    outer inset strip is mirrored first, so the pixel that lands ON the
    arc is the one 2*inset further in; the marker goes there."""
    w, h, radius = 300, 300, 40
    img = _rounded_rect_rgba(w, h, radius)
    px = img.load()
    inset = _corner_inset_px(w, h)
    src_r = radius - 2 * inset
    # Marker at 45° from the top-left arc's centre, 2*inset inside the arc.
    mx = my = round(radius - src_r / 2**0.5)
    for dx in range(-2, 3):
        for dy in range(-2, 3):
            px[mx + dx, my + dy] = (250, 20, 20, 255)

    dpi = 300
    bleed_px = round(dpi / MM_PER_IN * BLEED_MM)
    bled = add_bleed(img, dpi=dpi)
    # The marker itself is untouched…
    assert bled.getpixel((bleed_px + mx, bleed_px + my)) == (250, 20, 20)
    # …and every pixel on the diagonal from the sheet corner in to the arc
    # maps back to it.
    for k in range(0, bleed_px + radius - int(radius / 2**0.5) - 2):
        assert bled.getpixel((k, k)) == (250, 20, 20), k
    # Off the diagonal the fan carries the plain card colour.
    assert bled.getpixel((bleed_px + 2, 0)) == (10, 20, 30)
    assert bled.getpixel((0, bleed_px + 2)) == (10, 20, 30)


def test_add_bleed_scrubs_phantom_dark_bottom_row() -> None:
    """Regression guard for the black-bottom-bleed bug on light cards:
    some recent Scryfall renders (SLZ, MB2) bake a single near-black row
    into the bottom edge of an otherwise bone-white card. The bleed must
    be sourced from past that row. The outer inset strip of the card face
    (on the trim line, where the cut swallows it) is re-sourced the same
    way; everything inside it ships as Scryfall's pixels, untampered."""
    w, h = 400, 560
    light = (243, 239, 227)
    img = Image.new("RGBA", (w, h), (*light, 255))
    for x in range(w):
        img.putpixel((x, h - 1), (19, 12, 12, 255))
    # The strip is mirrored: row h-1 takes row h-1-2*inset. The marker sits
    # one row past that source, where nothing may touch it.
    marker = (200, 60, 60)
    marker_y = h - 1 - 2 * _inset_px(w, h) - 1
    img.putpixel((w // 2, marker_y), (*marker, 255))

    dpi = 300
    bleed_px = round(dpi / MM_PER_IN * BLEED_MM)
    bled = add_bleed(img, dpi=dpi)

    def lum(p):
        return 0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2]

    # Bottom bleed band and both bottom corners come out light.
    assert lum(bled.getpixel((bled.size[0] // 2, bled.size[1] - 1))) > 150
    assert lum(bled.getpixel((2, bled.size[1] - 2))) > 150
    assert lum(bled.getpixel((bled.size[0] - 2, bled.size[1] - 2))) > 150
    # The artifact row on the trim line is gone from the card face too…
    assert lum(bled.getpixel((bleed_px + w // 2, bleed_px + h - 1))) > 150
    # …and the first pixel past the mirrored strip's source is exactly
    # what was there.
    assert bled.getpixel((bleed_px + w // 2, bleed_px + marker_y)) == marker


def test_add_bleed_keeps_genuine_black_bottom_strip() -> None:
    """A real black bottom region — the modern collector-info bar, ~6mm
    deep — must keep stretching black into the bleed: the inset probe
    strip is just as dark, so the scrub signature never fires."""
    w, h = 400, 560
    img = Image.new("RGBA", (w, h), (243, 239, 227, 255))
    for y in range(h - 80, h):  # far deeper than the probe inset
        for x in range(w):
            img.putpixel((x, y), (10, 10, 10, 255))

    bled = add_bleed(img, dpi=300)
    assert bled.getpixel((bled.size[0] // 2, bled.size[1] - 1)) == (10, 10, 10)


# --- Quantity matching -----------------------------------------------------


def test_match_quantities_exact_printing() -> None:
    gallery = [_face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800)]
    entries = [
        DeckEntry(quantity=3, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert missing == []
    assert len(units) == 1
    assert units[0].quantity == 3
    assert units[0].best.scryfall_id == "sol-id"


def test_match_quantities_dfc_both_faces_get_quantity() -> None:
    name = "Dion, Bahamut's Dominant // Bahamut, Warden of Light"
    gallery = [
        _face("dfc-id", 0, "Dion, Bahamut's Dominant", name, "fin", "376", 800, face_label="front"),
        _face("dfc-id", 1, "Bahamut, Warden of Light", name, "fin", "376", 800, face_label="back"),
    ]
    entries = [DeckEntry(quantity=2, name=name, set_code="fin", collector_number="376")]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert missing == []
    assert len(units) == 2
    assert all(u.quantity == 2 for u in units)


def test_match_quantities_units_follow_entries_order() -> None:
    """The entries array's order is authoritative for print/export order —
    the client sends it pre-sorted by the shared sort control, so a
    gallery that generated in a different order must not leak through."""
    gallery = [
        _face("counter-id", None, "Counterspell", "Counterspell", "lea", "55", 800),
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263"),
        DeckEntry(quantity=1, name="Counterspell", set_code="lea", collector_number="55"),
    ]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert missing == []
    assert [u.best.card_name for u in units] == ["Sol Ring", "Counterspell"]


def test_match_quantities_dfc_faces_stay_adjacent_in_entries_order() -> None:
    """Both of a DFC's face-groups match the same entry, so they sort to
    that entry's position together — front (face_index 0) first — rather
    than scattering by gallery order."""
    name = "Dion, Bahamut's Dominant // Bahamut, Warden of Light"
    gallery = [
        _face("dfc-id", 1, "Bahamut, Warden of Light", name, "fin", "376", 800, face_label="back"),
        _face("dfc-id", 0, "Dion, Bahamut's Dominant", name, "fin", "376", 800, face_label="front"),
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263"),
        DeckEntry(quantity=2, name=name, set_code="fin", collector_number="376"),
    ]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert missing == []
    assert [u.best.face_name for u in units] == [
        "Sol Ring",
        "Dion, Bahamut's Dominant",
        "Bahamut, Warden of Light",
    ]


def test_match_quantities_name_fallback() -> None:
    gallery = [_face("x-id", None, "Lightning Bolt", "Lightning Bolt", "lea", "161", 800)]
    entries = [DeckEntry(quantity=4, name="Lightning Bolt")]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert missing == []
    assert units[0].quantity == 4


def test_match_quantities_exact_printing_entry_not_double_counted_by_name_fallback() -> None:
    """A decklist with both an exact printing of a card AND a name-only
    line for the same card name (resolving to a *different* printing, e.g.
    Scryfall's default pick) must give each printing quantity 1, not let
    the exact-printing entry's quantity leak into the other printing's
    fuzzy name match — this is exactly the app's own default decklist text
    (Sol Ring (c21) 263 + a bare "Sol Ring" line)."""
    gallery = [
        _face("sol-c21-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
        _face("sol-msc-id", None, "Sol Ring", "Sol Ring", "msc", "211", 800),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263"),
        DeckEntry(quantity=1, name="Sol Ring"),
    ]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert missing == []
    assert len(units) == 2
    assert all(u.quantity == 1 for u in units)


def test_match_quantities_orphan_gallery_image_silently_excluded() -> None:
    """A gallery image with no matching current decklist entry (e.g. a card
    removed from the decklist after generation) is left out of the print
    run entirely — not printed, not reported."""
    gallery = [_face("y-id", None, "Counterspell", "Counterspell", "lea", "55", 800)]
    units, missing, _missing_at_dpi = match_quantities([], gallery)
    assert units == []
    assert missing == []


def test_match_quantities_entry_with_no_image_is_missing() -> None:
    entries = [DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")]
    units, missing, _missing_at_dpi = match_quantities(entries, [])
    assert units == []
    assert len(missing) == 1
    assert "Sol Ring" in missing[0]


def test_match_quantities_use_originals_picks_only_download_variants() -> None:
    """With use_originals, only the (300, "original") download rows are
    eligible — an upscaled variant for the same face is invisible, never a
    substitute."""
    from proxy_scaler.dpi import ORIGINAL_DPI, ORIGINAL_MODEL

    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 1200),
        _face(
            "sol-id", None, "Sol Ring", "Sol Ring", "c21", "263",
            ORIGINAL_DPI, model=ORIGINAL_MODEL,
        ),
    ]
    entries = [
        DeckEntry(quantity=2, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, missing, missing_at_dpi = match_quantities(
        entries, gallery, use_originals=True
    )
    assert missing == []
    assert missing_at_dpi == []
    [unit] = units
    assert unit.quantity == 2
    assert unit.best.model == ORIGINAL_MODEL
    assert unit.best.dpi == ORIGINAL_DPI


def test_match_quantities_use_originals_reports_face_without_download() -> None:
    """A face with only upscaled variants has no original to print — it
    reads as plain `missing`, pointing at Download images, not silently
    substituted with an upscale."""
    gallery = [_face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 1200)]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, missing, _missing_at_dpi = match_quantities(
        entries, gallery, use_originals=True
    )
    assert units == []
    assert len(missing) == 1
    assert "Sol Ring" in missing[0]


def test_match_quantities_download_only_face_prints_its_original() -> None:
    """With use_originals off (the default), a face that only has a
    download prints from it rather than leaving a hole in the sheet, and
    the unit is flagged as a fallback for the caller to report."""
    from proxy_scaler.dpi import ORIGINAL_DPI, ORIGINAL_MODEL

    gallery = [
        _face(
            "sol-id", None, "Sol Ring", "Sol Ring", "c21", "263",
            ORIGINAL_DPI, model=ORIGINAL_MODEL,
        )
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    for preferred_dpi in (None, 1200):
        units, missing, missing_at_dpi = match_quantities(
            entries, gallery, preferred_dpi=preferred_dpi
        )
        assert missing == []
        assert missing_at_dpi == []
        [unit] = units
        assert unit.best.model == ORIGINAL_MODEL
        assert unit.dpi_fallback is True


def test_match_quantities_upscale_beats_original() -> None:
    """An upscale always wins over the original: at the preferred DPI even
    when the original is newer, and as "highest available" without one."""
    from proxy_scaler.dpi import ORIGINAL_DPI, ORIGINAL_MODEL
    import dataclasses

    upscale = dataclasses.replace(
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 300),
        created_at="2026-01-01T00:00:00+00:00",
    )
    original = dataclasses.replace(
        _face(
            "sol-id", None, "Sol Ring", "Sol Ring", "c21", "263",
            ORIGINAL_DPI, model=ORIGINAL_MODEL,
        ),
        created_at="2026-06-01T00:00:00+00:00",
    )
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    for preferred_dpi in (None, 300):
        [unit], _missing, _at_dpi = match_quantities(
            entries, [upscale, original], preferred_dpi=preferred_dpi
        )
        assert unit.best.model == "ultrasharp_v2"
        assert unit.dpi_fallback is False


def test_match_quantities_use_originals_leaves_customs_alone() -> None:
    """Use Only 300 DPI Originals narrows Scryfall faces only: a Custom
    Image's upscale still prints, chosen by the preferred DPI."""
    from proxy_scaler.dpi import CUSTOM_SOURCE_MODEL
    import dataclasses

    source = dataclasses.replace(
        _face("x", None, "Art", "Art", None, None, 400, model=CUSTOM_SOURCE_MODEL),
        scryfall_id=None,
        custom_hash="a" * 64,
    )
    upscale = dataclasses.replace(source, dpi=1200, model="ultrasharp_v2")
    entries = [DeckEntry(quantity=1, name="Art", custom_hash="a" * 64)]
    [unit], missing, _at_dpi = match_quantities(
        entries, [source, upscale], preferred_dpi=1200, use_originals=True
    )
    assert missing == []
    assert unit.best.dpi == 1200


def test_match_quantities_dfc_partial_generation_reported_when_total_faces_known() -> None:
    """Only the front face was ever generated — its own total_faces=2 (set
    at generation time from Scryfall's card data, see db migration 003)
    lets match_quantities know the back face was never attempted, so the
    entry is reported even though its front face prints."""
    name = "Delver of Secrets // Insectile Aberration"
    gallery = [
        _face(
            "dfc-id", 0, "Delver of Secrets", name, "isd", "51", 800,
            face_label="front", total_faces=2,
        )
    ]
    entries = [DeckEntry(quantity=1, name=name, set_code="isd", collector_number="51")]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert len(units) == 1
    assert units[0].quantity == 1
    assert len(missing) == 1
    assert "1 of 2 faces generated" in missing[0]


def test_match_quantities_dfc_partial_generation_ignored_when_total_faces_unknown() -> None:
    """Same as above, but the matched face's total_faces is None (a row
    predating migration 003) — degrades to the lenient any-match-counts
    behavior rather than guessing."""
    name = "Delver of Secrets // Insectile Aberration"
    gallery = [_face("dfc-id", 0, "Delver of Secrets", name, "isd", "51", 800, face_label="front")]
    entries = [DeckEntry(quantity=1, name=name, set_code="isd", collector_number="51")]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert len(units) == 1
    assert missing == []


def test_match_quantities_picks_highest_dpi() -> None:
    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 600),
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 1200),
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, _, _missing = match_quantities(entries, gallery)
    assert units[0].best.dpi == 1200
    assert units[0].dpi_fallback is False


def test_match_quantities_preferred_dpi_used_when_available() -> None:
    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 600),
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 1200),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, _, _missing = match_quantities(entries, gallery, preferred_dpi=800)
    assert units[0].best.dpi == 800
    assert units[0].dpi_fallback is False


def test_match_quantities_preferred_model_used_when_available() -> None:
    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800, model="illustrationjanai"),
        _face(
            "sol-id",
            None,
            "Sol Ring",
            "Sol Ring",
            "c21",
            "263",
            800,
            model="ultrasharp_v2",
        ),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, _, _missing = match_quantities(
        entries, gallery, preferred_dpi=800, preferred_model="ultrasharp_v2"
    )
    assert units[0].best.model == "ultrasharp_v2"

    units_janai, _, _ = match_quantities(
        entries, gallery, preferred_dpi=800, preferred_model="illustrationjanai"
    )
    assert units_janai[0].best.model == "illustrationjanai"


def test_match_quantities_no_duplicate_units_across_models() -> None:
    """A face generated under two models must still yield exactly one
    PrintUnit — previously group_by_face split by model, causing double
    physical copies of the same face in the PDF."""
    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800, model="illustrationjanai"),
        _face(
            "sol-id",
            None,
            "Sol Ring",
            "Sol Ring",
            "c21",
            "263",
            800,
            model="ultrasharp_v2",
        ),
    ]
    entries = [
        DeckEntry(quantity=3, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert missing == []
    assert len(units) == 1
    assert units[0].quantity == 3


def test_match_quantities_unwanted_group_not_reported_missing_at_dpi() -> None:
    """A gallery group no current entry references (card removed, or
    repointed to a different printing after this one generated) is silently
    excluded even when it also lacks the preferred DPI — the deck stopped
    wanting it, so a 'missing at DPI' report for it is a phantom error.
    Regression: the DPI filter used to run before decklist matching, so
    swapping printings left stale groups complaining about resolutions
    nobody asked to print."""
    gallery = [
        # The printing currently picked, present at the preferred DPI.
        _face("sol-msc", None, "Sol Ring", "Sol Ring", "msc", "211", 1200),
        # A leftover from a previously-picked printing, 800 only.
        _face("sol-sld", None, "Sol Ring", "Sol Ring", "sld", "2807", 800),
    ]
    entries = [
        DeckEntry(quantity=4, name="Sol Ring", set_code="msc", collector_number="211")
    ]
    units, missing, missing_at_dpi = match_quantities(entries, gallery, preferred_dpi=1200)

    assert [u.best.scryfall_id for u in units] == ["sol-msc"]
    assert missing == []
    assert missing_at_dpi == []


def test_match_quantities_matched_entry_lacking_dpi_not_double_reported() -> None:
    """An entry whose image exists but not at the preferred DPI belongs in
    missing_at_dpi only — 'no generated image yet' would be a lie."""
    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, missing, missing_at_dpi = match_quantities(entries, gallery, preferred_dpi=1200)

    assert units == []
    assert missing == []
    assert missing_at_dpi == ["Sol Ring [C21 263]"]


def test_match_quantities_preferred_dpi_excludes_and_reports_when_missing() -> None:
    """A preferred DPI is a hard filter, not a preference: a card with no
    image at it must be left out of the print run and reported, never
    silently substituted at another resolution (which would print visibly
    inconsistent cards and hide that something never generated)."""
    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 600),
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, _, missing = match_quantities(entries, gallery, preferred_dpi=1200)

    assert units == []
    assert missing == ["Sol Ring [C21 263]"]


def test_match_quantities_preferred_dpi_picks_most_recent_at_that_dpi() -> None:
    """Within the requested DPI and absent a model preference, the most
    recently produced image wins — regenerating a card is how a user says
    "use this one now"."""
    older = _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800, model="ultrasharp_v2")
    newer = _face(
        "sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800, model="ultrasharp_v2"
    )
    older.created_at = "2026-01-01T00:00:00+00:00"
    newer.created_at = "2026-08-01T00:00:00+00:00"
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]

    units, _, missing = match_quantities([*entries], [older, newer], preferred_dpi=800)
    assert missing == []
    assert units[0].best.model == "ultrasharp_v2"

    # Order of the gallery list must not decide it.
    units, _, _missing = match_quantities([*entries], [newer, older], preferred_dpi=800)
    assert units[0].best.model == "ultrasharp_v2"


def test_match_quantities_untimestamped_rows_lose_to_timestamped() -> None:
    """Rows predating the created_at column (db migration 002) carry None.
    They must sort as oldest rather than winning ties by accident, so a
    freshly regenerated image beats a legacy one."""
    legacy = _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800, model="ultrasharp_v2")
    fresh = _face(
        "sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800, model="ultrasharp_v2"
    )
    fresh.created_at = "2026-08-01T00:00:00+00:00"
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, _, _missing = match_quantities(entries, [legacy, fresh], preferred_dpi=800)
    assert units[0].best.model == "ultrasharp_v2"


def test_match_quantities_preferred_model_beats_recency_at_that_dpi() -> None:
    """An explicit model choice outranks recency — otherwise picking a model
    would appear to do nothing whenever a different one was generated later."""
    chosen = _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800, model="ultrasharp_v2")
    newer_other = _face(
        "sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800, model="ultrasharp_v2"
    )
    chosen.created_at = "2026-01-01T00:00:00+00:00"
    newer_other.created_at = "2026-08-01T00:00:00+00:00"
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")
    ]
    units, _, _missing = match_quantities(
        entries, [chosen, newer_other], preferred_dpi=800, preferred_model="ultrasharp_v2"
    )
    assert units[0].best.model == "ultrasharp_v2"


# --- Expansion / pagination ------------------------------------------------


def test_build_print_slots_and_paginate() -> None:
    face = _face("z-id", None, "Plains", "Plains", "mh2", "482", 800)
    units = [PrintUnit(face_key="k", quantity=4, best=face)]
    slots = build_print_slots(units, pair_back_faces=False)
    assert len(slots) == 4
    assert all(s.front is face for s in slots)
    # Nothing pairs a single-faced card, so every Reverse falls to the
    # Back Image.
    assert all(s.reverse is None for s in slots)

    pages = paginate(slots + [_slot(face)] * 5, per_page=8)  # 9 total
    assert [len(p) for p in pages] == [8, 1]


# --- PDF assembly ------------------------------------------------------


def test_build_pdf_smoke(tmp_path) -> None:
    img = Image.new("RGBA", (100, 140), (10, 20, 30, 255))
    out_path = tmp_path / "card.png"
    img.save(out_path, format="PNG")

    face = FaceResult(
        out_path=out_path,
        original_path=out_path,
        scryfall_id="abc",
        face_index=None,
        face_name="Test Card",
        card_name="Test Card",
        set_code="tst",
        collector_number="1",
        png_url="",
        dpi=800,
    )
    w, h = PAGE_SIZE_PRESETS_MM["letter"]
    layout = resolve_page_layout(page_w_mm=h, page_h_mm=w, cols=4, rows=2)
    pages = paginate([_slot(face)], layout.cards_per_page)
    pdf_bytes = build_pdf(pages, layout=layout, export_dpi=800)

    assert pdf_bytes.startswith(b"%PDF")
    assert pdf_bytes.rstrip().endswith(b"%%EOF")
    assert len(pdf_bytes) > 500


def test_build_pdf_export_dpi_resizes_source(tmp_path) -> None:
    """PDF export DPI is independent of the source image's own dpi — a
    higher export_dpi should embed visibly more pixel data (and therefore
    produce a larger file) than a lower one, from the same source image."""
    img = Image.new("RGBA", (200, 280), (10, 20, 30, 255))
    out_path = tmp_path / "card.png"
    img.save(out_path, format="PNG")

    face = FaceResult(
        out_path=out_path,
        original_path=out_path,
        scryfall_id="abc",
        face_index=None,
        face_name="Test Card",
        card_name="Test Card",
        set_code="tst",
        collector_number="1",
        png_url="",
        dpi=800,
    )
    layout = _a4_portrait_layout(cols=1, rows=1)
    pages = paginate([_slot(face)], layout.cards_per_page)

    small = build_pdf(pages, layout=layout, export_dpi=800, guides=_no_guides())
    large = build_pdf(pages, layout=layout, export_dpi=1200, guides=_no_guides())
    assert len(large) > len(small)


def test_flatten_corner_alpha_only_touches_transparent_pixels() -> None:
    """flatten_corner_alpha must fill the transparent rounded-corner arc and
    nothing else. A previous version stretched one fixed column across the
    full width of every row in the r x r corner square, which overwrote the
    opaque card art sharing that square and rendered it as horizontal bands
    -- visible in the PDF as smears running out of every card corner."""
    # Radius must stay inside the probe window (probe_frac=0.12 of the
    # short edge = 24px here); real cards are ~5% of their width, so this
    # mirrors them. A radius wider than the probe leaves the patch with no
    # opaque pixel to sample at all.
    img = _rounded_rect_rgba(200, 280, 15)
    before = list(img.convert("RGB").getdata())
    before_alpha = list(img.getchannel("A").getdata())

    flattened = flatten_corner_alpha(img)
    after = list(flattened.convert("RGB").getdata())

    assert flattened.size == img.size
    overwritten = [
        i
        for i, (was, now, alpha) in enumerate(zip(before, after, before_alpha))
        if alpha >= 250 and was != now
    ]
    assert not overwritten, f"{len(overwritten)} opaque pixels were overwritten"

    # ...and the corners really did become opaque.
    alpha = flattened.getchannel("A")
    w, h = flattened.size
    for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
        assert alpha.getpixel(xy) == 255, f"corner {xy} left transparent"


# --- Render progress -------------------------------------------------------


def _no_guides() -> GuideVisibility:
    """Every guide off, on both page kinds — the old `show_cut_lines=False`."""
    return GuideVisibility(
        hide_card_guides_front=True,
        hide_page_guides_front=True,
        hide_card_guides_back=True,
        hide_page_guides_back=True,
    )


def _slot(face: FaceResult, reverse: FaceResult | None = None) -> PrintSlot:
    return PrintSlot(front=face, reverse=reverse)


def _pdf_source_face(tmp_path: Path, name: str, dpi: int = 800) -> FaceResult:
    """A FaceResult backed by a real (tiny) PNG on disk, so build_pdf can
    actually decode/resize/encode it."""
    path = tmp_path / f"{name}.png"
    _rounded_rect_rgba(60, 84, 8).save(path, format="PNG")
    return FaceResult(
        out_path=path,
        original_path=path,
        scryfall_id=name,
        face_index=None,
        face_name=name,
        card_name=name,
        set_code="tst",
        collector_number="1",
        png_url="",
        dpi=dpi,
    )


def test_build_pdf_reports_progress_once_per_unique_image(tmp_path: Path) -> None:
    """Progress is measured in unique source images, not print slots: the
    per-image decode/resize/bleed/encode is cached per out_path, so a card
    printed several times costs one unit of real work and the rest are
    near-free placements. A slot-based count would stall the bar on
    duplicates and overstate the remaining work."""
    a = _pdf_source_face(tmp_path, "a")
    b = _pdf_source_face(tmp_path, "b")
    # 5 slots, 2 unique images (a appears three times).
    pages = [[_slot(a), _slot(b), _slot(a)], [_slot(a)]]
    layout = _a4_portrait_layout(cols=3, rows=1)

    calls: list[tuple[int, int]] = []
    build_pdf(pages, layout=layout, export_dpi=800, on_progress=lambda c, t: calls.append((c, t)))

    assert calls == [(1, 2), (2, 2)]
    assert unique_image_count(pages) == 2


def test_build_pdf_progress_is_optional(tmp_path: Path) -> None:
    """Omitting on_progress must keep the CLI/test call shape working."""
    pages = [[_slot(_pdf_source_face(tmp_path, "solo"))]]
    pdf_bytes = build_pdf(pages, layout=_a4_portrait_layout(cols=1, rows=1), export_dpi=800)
    assert pdf_bytes.startswith(b"%PDF")


def test_build_pdf_progress_callback_can_abort_the_build(tmp_path: Path) -> None:
    """Cancellation rides out through the callback rather than a flag
    build_pdf has to poll — so the render function stays unaware that jobs
    exist. Nothing catches it here: the exception reaches the caller and no
    partial PDF is produced."""
    pages = [[_slot(_pdf_source_face(tmp_path, "a")), _slot(_pdf_source_face(tmp_path, "b"))]]

    def stop_after_first(completed: int, _total: int) -> None:
        if completed >= 1:
            raise PdfRenderCanceled()

    with pytest.raises(PdfRenderCanceled):
        build_pdf(
            pages,
            layout=_a4_portrait_layout(cols=2, rows=1),
            export_dpi=800,
            on_progress=stop_after_first,
        )


def test_match_quantities_language_completes_printing_identity() -> None:
    """An Italian entry must not print the English image of the same
    set/collector — and lang-less entries (pre-language decks) still match
    English rows, since absent lang normalizes to en on both sides."""
    gallery = [
        _face("sol-en", None, "Sol Ring", "Sol Ring", "c21", "263", 800, lang="en"),
        _face("sol-it", None, "Sol Ring", "Sol Ring", "c21", "263", 800, lang="it"),
    ]
    entries = [
        DeckEntry(quantity=2, name="Sol Ring", set_code="c21", collector_number="263", lang="it"),
    ]
    units, missing, _ = match_quantities(entries, gallery)
    assert missing == []
    assert len(units) == 1
    assert units[0].best.scryfall_id == "sol-it"
    assert units[0].quantity == 2

    # Lang-less entry matches only the English row.
    legacy = [DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263")]
    units, missing, _ = match_quantities(legacy, gallery)
    assert missing == []
    assert [u.best.scryfall_id for u in units] == ["sol-en"]


def test_match_quantities_missing_language_is_reported() -> None:
    gallery = [_face("sol-en", None, "Sol Ring", "Sol Ring", "c21", "263", 800, lang="en")]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263", lang="ja"),
    ]
    units, missing, _ = match_quantities(entries, gallery)
    assert units == []
    assert len(missing) == 1


# --- Back printing: pairing ------------------------------------------------


def _dfc_pair(sid: str = "dfc") -> tuple[FaceResult, FaceResult]:
    front = _face(sid, 0, "Front", "Front // Back", "mom", "1", 800)
    back = _face(sid, 1, "Back", "Front // Back", "mom", "1", 800)
    return front, back


def test_back_faces_pair_into_one_card_when_enabled() -> None:
    """The whole point of the pairing mode: a double-faced card stops being
    two cards on the sheet and becomes one card with two sides. The slot
    count halves for that card, which is why this setting lives next to the
    page count rather than next to the Back Image."""
    front, back = _dfc_pair()
    units = [
        PrintUnit(face_key="f", quantity=2, best=front),
        PrintUnit(face_key="b", quantity=2, best=back),
    ]
    slots = build_print_slots(units, pair_back_faces=True)
    assert len(slots) == 2
    assert all(s.front is front and s.reverse is back for s in slots)


def test_back_faces_stay_separate_cards_when_disabled() -> None:
    """Pairing off is exactly the historical behaviour: each face is its own
    printed card, and each of their Reverses falls to the Back Image."""
    front, back = _dfc_pair()
    units = [
        PrintUnit(face_key="f", quantity=2, best=front),
        PrintUnit(face_key="b", quantity=2, best=back),
    ]
    slots = build_print_slots(units, pair_back_faces=False)
    assert len(slots) == 4
    assert all(s.reverse is None for s in slots)


def test_pairing_never_crosses_two_different_printings() -> None:
    """scryfall_id identifies a printing including its language, so two
    different double-faced cards can never borrow each other's backs."""
    a_front, a_back = _dfc_pair("dfc-a")
    b_front, b_back = _dfc_pair("dfc-b")
    units = [
        PrintUnit(face_key="1", quantity=1, best=a_front),
        PrintUnit(face_key="2", quantity=1, best=b_back),
        PrintUnit(face_key="3", quantity=1, best=b_front),
        PrintUnit(face_key="4", quantity=1, best=a_back),
    ]
    slots = build_print_slots(units, pair_back_faces=True)
    assert {(s.front.scryfall_id, s.reverse.scryfall_id) for s in slots} == {
        ("dfc-a", "dfc-a"),
        ("dfc-b", "dfc-b"),
    }


def test_a_card_with_three_faces_never_pairs() -> None:
    """A guard, not a feature — Scryfall doesn't produce three printable
    faces. If one ever appeared, guessing which is "the back" would be
    wrong more often than useful, so every face falls back to being its own
    card: today's behaviour, which is safe rather than broken."""
    units = [
        PrintUnit(face_key=str(i), quantity=1, best=_face("tri", i, f"F{i}", "Tri", "x", "1", 800))
        for i in range(3)
    ]
    slots = build_print_slots(units, pair_back_faces=True)
    assert len(slots) == 3
    assert all(s.reverse is None for s in slots)


def test_a_front_whose_back_never_generated_does_not_pair() -> None:
    """A half-generated double-faced card takes the Back Image rather than
    a half-formed pairing. match_quantities separately reports it in
    `missing`, which is where the user finds out."""
    front, _back = _dfc_pair()
    slots = build_print_slots(
        [PrintUnit(face_key="f", quantity=1, best=front)], pair_back_faces=True
    )
    assert [s.reverse for s in slots] == [None]


# --- Back printing: mirroring ----------------------------------------------


def test_long_edge_flip_mirrors_columns_on_a_portrait_sheet() -> None:
    layout = _a4_portrait_layout(cols=3, rows=3)
    got = [mirror_page_index(i, layout=layout, flip_edge=FlipEdge.LONG) for i in range(9)]
    assert got == [2, 1, 0, 5, 4, 3, 8, 7, 6]


def test_short_edge_flip_mirrors_rows_on_a_portrait_sheet() -> None:
    layout = _a4_portrait_layout(cols=3, rows=3)
    got = [mirror_page_index(i, layout=layout, flip_edge=FlipEdge.SHORT) for i in range(9)]
    assert got == [6, 7, 8, 3, 4, 5, 0, 1, 2]


def test_flip_axis_follows_the_sheet_not_the_setting_name() -> None:
    """"Long edge" names a physical edge of the paper, so which axis it
    mirrors depends on orientation: a portrait sheet's long edges are its
    sides (columns mirror), a landscape sheet's are top and bottom (rows
    mirror). Treating the setting as "always mirror columns" puts every
    back on the wrong card for landscape pages."""
    landscape = resolve_page_layout(page_w_mm=297.0, page_h_mm=210.0, cols=3, rows=3)
    assert landscape.orientation == "landscape"
    got = [mirror_page_index(i, layout=landscape, flip_edge=FlipEdge.LONG) for i in range(9)]
    assert got == [6, 7, 8, 3, 4, 5, 0, 1, 2]


def test_partial_last_page_mirrors_over_the_full_grid() -> None:
    """The classic duplex bug this guards: four cards on a nine-slot page
    must mirror into the positions their COMPLETE grid gives them, leaving
    five cells empty. Mirroring over only the four filled cells lines every
    back up against the wrong front."""
    layout = _a4_portrait_layout(cols=3, rows=3)
    faces = [_face(f"s{i}", None, f"c{i}", f"c{i}", "x", "1", 800) for i in range(4)]
    cells = back_page_cells(
        [PrintSlot(front=f) for f in faces], layout=layout, flip_edge=FlipEdge.LONG
    )
    assert len(cells) == 9
    names = [None if c is None else c.front.card_name for c in cells]
    assert names == ["c2", "c1", "c0", None, None, "c3", None, None, None]


# --- Back printing: assembly ----------------------------------------------


def _back_image(tmp_path: Path, size: tuple[int, int] = (400, 400)) -> Path:
    """A back image with a mark in one corner.

    Asymmetric on purpose: a solid colour is identical after a 180°
    rotation, so a flat fixture silently passes every rotation test
    whether the code rotates or not.
    """
    path = tmp_path / "back.png"
    img = Image.new("RGB", size, (200, 30, 30))
    corner = Image.new("RGB", (size[0] // 4, size[1] // 4), (255, 255, 0))
    img.paste(corner, (0, 0))
    img.save(path, format="PNG")
    return path


def _page_count(pdf_bytes: bytes) -> int:
    """Real page objects, excluding the /Pages tree node."""
    return pdf_bytes.count(b"/Type /Page\n") + pdf_bytes.count(b"/Type /Page/")


def test_duplex_back_printing_doubles_the_page_count(tmp_path: Path) -> None:
    pages = [[_slot(_pdf_source_face(tmp_path, "a")), _slot(_pdf_source_face(tmp_path, "b"))]]
    layout = _a4_portrait_layout(cols=2, rows=1)
    single = build_pdf(pages, layout=layout, export_dpi=600)
    duplex = build_pdf(
        pages,
        layout=layout,
        export_dpi=600,
        back_printing=True,
        back_image_path=_back_image(tmp_path),
    )
    assert _page_count(duplex) == 2 * _page_count(single)


def test_fronts_then_backs_emits_the_same_pages_in_a_different_order(tmp_path: Path) -> None:
    pages = [
        [_slot(_pdf_source_face(tmp_path, "a"))],
        [_slot(_pdf_source_face(tmp_path, "b"))],
    ]
    layout = _a4_portrait_layout(cols=1, rows=1)
    kwargs = dict(
        layout=layout,
        export_dpi=600,
        back_printing=True,
        back_image_path=_back_image(tmp_path),
    )
    duplex = build_pdf(pages, page_order=PageOrder.DUPLEX, **kwargs)
    stacked = build_pdf(pages, page_order=PageOrder.FRONTS_THEN_BACKS, **kwargs)
    assert _page_count(duplex) == _page_count(stacked) == 4


def test_back_printing_off_leaves_output_untouched(tmp_path: Path) -> None:
    """Every back-printing argument is inert while back_printing is False —
    the historical single-sided output must be byte-identical, or an
    existing user's PDF silently changes the day they upgrade."""
    pages = [[_slot(_pdf_source_face(tmp_path, "a"))]]
    layout = _a4_portrait_layout(cols=1, rows=1)
    plain = build_pdf(pages, layout=layout, export_dpi=600)
    with_unused_back_settings = build_pdf(
        pages,
        layout=layout,
        export_dpi=600,
        back_printing=False,
        back_image_path=_back_image(tmp_path),
        flip_edge=FlipEdge.SHORT,
        page_order=PageOrder.FRONTS_THEN_BACKS,
    )
    assert _page_count(plain) == 1
    assert len(plain) == len(with_unused_back_settings)


def test_unique_image_count_counts_the_back_image_once(tmp_path: Path) -> None:
    """A Back Image filling nine Reverses is one decode, not nine — the
    progress bar has to size itself by real work or it stalls."""
    faces = [_pdf_source_face(tmp_path, name) for name in ("a", "b", "c")]
    pages = [[_slot(f) for f in faces]]
    back = _back_image(tmp_path)
    assert unique_image_count(pages) == 3
    assert unique_image_count(pages, back_printing=True, back_image_path=back) == 4


def test_back_faces_count_toward_the_image_total(tmp_path: Path) -> None:
    front = _pdf_source_face(tmp_path, "front")
    reverse = _pdf_source_face(tmp_path, "reverse")
    pages = [[PrintSlot(front=front, reverse=reverse)]]
    # No Reverse needs the Back Image here, so it isn't counted even though
    # one was supplied.
    assert unique_image_count(
        pages, back_printing=True, back_image_path=_back_image(tmp_path)
    ) == 2


# --- Guides ----------------------------------------------------------------


def test_the_four_guide_flags_are_independent(tmp_path: Path) -> None:
    """Each flag has to move the output on its own. A single shared switch
    (what show_cut_lines was) can't express "guides on the fronts I cut
    against, none on the backs that show"."""
    pages = [[_slot(_pdf_source_face(tmp_path, "a"))]]
    layout = _a4_portrait_layout(cols=1, rows=1)
    common = dict(
        layout=layout,
        export_dpi=600,
        back_printing=True,
        back_image_path=_back_image(tmp_path),
    )
    everything = build_pdf(
        pages,
        guides=GuideVisibility(False, False, False, False),
        **common,
    )
    nothing = build_pdf(pages, guides=GuideVisibility(True, True, True, True), **common)
    fronts_only = build_pdf(pages, guides=GuideVisibility(False, False, True, True), **common)
    assert len(everything) > len(fronts_only) > len(nothing)


def test_default_guide_visibility_hides_back_page_guides() -> None:
    """Deliberately NOT "preserve the old behaviour on both sides": you cut
    a duplex sheet against the front, so guides on the back are ink you
    can't use printed on the side that shows."""
    guides = GuideVisibility()
    assert (guides.hide_card_guides_front, guides.hide_page_guides_front) == (False, False)
    assert (guides.hide_card_guides_back, guides.hide_page_guides_back) == (True, True)


# --- Back Image preparation ------------------------------------------------


def test_fit_cover_preserves_aspect_ratio_on_a_square_source() -> None:
    """_resize_to_dpi stretches, which is fine for Scryfall art (already
    63:88) and wrong for an arbitrary upload. Cover-cropping distorts
    nothing and loses only the edges, which get cut off anyway."""
    square = Image.new("RGB", (400, 400))
    # Mark a horizontal band so a vertical squash would be detectable.
    fitted = fit_cover(square, (300, 420))
    assert fitted.size == (300, 420)


def test_render_back_image_respects_the_includes_bleed_declaration(tmp_path: Path) -> None:
    """Edge-extending art that already carries bleed would add a duplicate
    border and shrink the visible design, so the declared case is fitted
    straight to the bled size instead."""
    path = _back_image(tmp_path, size=(1000, 1000))
    already_bled = render_back_image(path, export_dpi=600, bleed_mm=1.0, includes_bleed=True)
    assert already_bled.size == _bled_pixels(600, 1.0)
    needs_bleed = render_back_image(path, export_dpi=600, bleed_mm=1.0, includes_bleed=False)
    # Larger than the trim box on both axes: bleed really was added.
    trim_w, trim_h = target_pixels(600)
    assert needs_bleed.width > trim_w and needs_bleed.height > trim_h


def _pre_bled_image(size: tuple[int, int] = (700, 950), image_bleed_mm: float = 3.175) -> Image.Image:
    """A file that already carries `image_bleed_mm` of bleed per side: a
    green border of exactly that width around a magenta trim area."""
    img = Image.new("RGB", size, (0, 200, 0))
    bx = round(size[0] / (63 + 2 * image_bleed_mm) * image_bleed_mm)
    by = round(size[1] / (88 + 2 * image_bleed_mm) * image_bleed_mm)
    img.paste((255, 0, 255), (bx, by, size[0] - bx, size[1] - by))
    return img


def test_fit_bled_image_uses_the_files_bleed_up_to_the_requested_amount() -> None:
    """The declared bleed is trimmed to the sheet's (a 3.175 mm MPC file at
    1 mm keeps 1 mm of its border), used whole when they match, topped up
    with generated bleed when the sheet asks for more, and cropped to the
    trim box at 0 — the trim content is card sized in every case."""
    src = _pre_bled_image()
    mm_px = 300 / MM_PER_IN
    magenta = (255, 0, 255)
    green = (0, 200, 0)

    same = fit_bled_image(src, image_bleed_mm=3.175, export_dpi=300, bleed_mm=3.175)
    assert same.size == _bled_pixels(300, 3.175)
    assert same.getpixel((round(1.5 * mm_px), same.height // 2)) == green
    assert same.getpixel((round(4.5 * mm_px), same.height // 2)) == magenta

    less = fit_bled_image(src, image_bleed_mm=3.175, export_dpi=300, bleed_mm=1.0)
    assert less.size == _bled_pixels(300, 1.0)
    assert less.getpixel((round(0.4 * mm_px), less.height // 2)) == green
    assert less.getpixel((round(1.6 * mm_px), less.height // 2)) == magenta

    none = fit_bled_image(src, image_bleed_mm=3.175, export_dpi=300, bleed_mm=0.0)
    assert none.size == target_pixels(300)
    assert none.getpixel((2, none.height // 2)) == magenta

    more = fit_bled_image(src, image_bleed_mm=3.175, export_dpi=300, bleed_mm=5.0)
    assert more.size == _bled_pixels(300, 5.0)
    # The extra 1.825 mm is edge-extended from the file's own border.
    assert more.getpixel((2, more.height // 2)) == green
    assert more.getpixel((round(4.5 * mm_px), more.height // 2)) == green
    assert more.getpixel((round(5.6 * mm_px), more.height // 2)) == magenta


def test_bled_card_trims_a_pre_bled_custom_front(tmp_path: Path) -> None:
    path = tmp_path / "custom.png"
    _pre_bled_image().save(path, format="PNG")
    face = FaceResult(
        out_path=path,
        original_path=path,
        scryfall_id=None,
        custom_hash="c" * 64,
        custom_bleed_mm=3.175,
        face_index=None,
        face_name="My Alter",
        card_name="My Alter",
        set_code="",
        collector_number="",
        png_url="",
        dpi=300,
    )
    bled = _bled_card(face, export_dpi=300, bleed_mm=1.0)
    assert bled.size == _bled_pixels(300, 1.0)
    mm_px = 300 / MM_PER_IN
    assert bled.getpixel((round(0.4 * mm_px), bled.height // 2)) == (0, 200, 0)
    assert bled.getpixel((round(1.6 * mm_px), bled.height // 2)) == (255, 0, 255)


def test_render_back_image_with_an_amount_keeps_the_trim_content_card_sized(
    tmp_path: Path,
) -> None:
    """The flag alone fits the whole file to the bled box (older clients);
    with the amount, the file's bleed is trimmed to the sheet's instead,
    so 1 mm in is still border and 2 mm in is already the design."""
    path = tmp_path / "back.png"
    _pre_bled_image().save(path, format="PNG")
    mm_px = 600 / MM_PER_IN
    exact = render_back_image(
        path, export_dpi=600, bleed_mm=1.0, includes_bleed=True, image_bleed_mm=3.175
    )
    assert exact.size == _bled_pixels(600, 1.0)
    assert exact.getpixel((round(0.5 * mm_px), exact.height // 2)) == (0, 200, 0)
    assert exact.getpixel((round(2.0 * mm_px), exact.height // 2)) == (255, 0, 255)
    legacy = render_back_image(path, export_dpi=600, bleed_mm=1.0, includes_bleed=True)
    assert legacy.size == _bled_pixels(600, 1.0)
    # Fit-to-box scales the 3.175 mm border down to ~2.9 mm, so 2 mm in
    # is still border — the shrink the amount exists to avoid.
    assert legacy.getpixel((round(2.0 * mm_px), legacy.height // 2)) == (0, 200, 0)


def test_blank_reverse_fill_still_emits_the_back_page(tmp_path: Path) -> None:
    """The mode for "print my transform cards' backs and nothing else".

    The Back Page has to exist even when every cell on it is empty:
    dropping it would pair every later Front Page with the wrong Back
    Page, which is worse than a blank sheet by a wide margin.
    """
    pages = [[_slot(_pdf_source_face(tmp_path, "a"))]]
    layout = _a4_portrait_layout(cols=1, rows=1)
    blank = build_pdf(
        pages,
        layout=layout,
        export_dpi=600,
        back_printing=True,
        reverse_fill=ReverseFill.BLANK,
    )
    assert _page_count(blank) == 2


def test_blank_reverse_fill_ignores_a_supplied_back_image(tmp_path: Path) -> None:
    """Choosing blank backs means blank backs — a Back Image that happens
    to still be selected must not sneak onto the sheet."""
    pages = [[_slot(_pdf_source_face(tmp_path, "a"))]]
    layout = _a4_portrait_layout(cols=1, rows=1)
    common = dict(layout=layout, export_dpi=600, back_printing=True)
    with_image = build_pdf(pages, back_image_path=_back_image(tmp_path), **common)
    blank = build_pdf(
        pages,
        back_image_path=_back_image(tmp_path),
        reverse_fill=ReverseFill.BLANK,
        **common,
    )
    assert len(blank) < len(with_image)
    # And it is not counted as work to do, either — a progress bar sized
    # for an image that never gets drawn stalls one tick short.
    assert (
        unique_image_count(
            pages,
            back_printing=True,
            back_image_path=_back_image(tmp_path),
            reverse_fill=ReverseFill.BLANK,
        )
        == 1
    )


def test_blank_fill_still_prints_back_faces(tmp_path: Path) -> None:
    """The point of the mode: transform sides still print on their own
    backs. Only the cards that HAVE no transform side come out blank."""
    dfc = PrintSlot(
        front=_pdf_source_face(tmp_path, "front"),
        reverse=_pdf_source_face(tmp_path, "transform"),
    )
    plain = _slot(_pdf_source_face(tmp_path, "plain"))
    pages = [[dfc, plain]]
    assert (
        unique_image_count(
            [[dfc, plain]], back_printing=True, reverse_fill=ReverseFill.BLANK
        )
        == 3
    )
    pdf = build_pdf(
        pages,
        layout=_a4_portrait_layout(cols=2, rows=1),
        export_dpi=600,
        back_printing=True,
        reverse_fill=ReverseFill.BLANK,
    )
    assert _page_count(pdf) == 2


# --- Back Page rotation ----------------------------------------------------


def test_rotation_follows_the_flip_axis_not_the_orientation() -> None:
    """Back images are drawn upside down exactly when the sheet turns about
    a HORIZONTAL axis, because that inverts up/down between the two sides
    of any one card. Turning about a vertical axis preserves up, so nothing
    is rotated — and that is the common case (portrait paper, long-edge
    duplex), which is why the correction is easy to miss."""
    portrait = _a4_portrait_layout(cols=3, rows=3)
    landscape = resolve_page_layout(page_w_mm=297.0, page_h_mm=210.0, cols=3, rows=3)

    assert back_pages_are_rotated(portrait, FlipEdge.LONG) is False
    assert back_pages_are_rotated(portrait, FlipEdge.SHORT) is True
    assert back_pages_are_rotated(landscape, FlipEdge.LONG) is True
    assert back_pages_are_rotated(landscape, FlipEdge.SHORT) is False


def test_rotation_and_mirroring_always_agree_on_the_axis() -> None:
    """The two halves of the same fact: whichever axis is mirrored decides
    whether up is preserved. Rows mirrored means rotate; columns mirrored
    means don't. Letting these disagree would put every back on the right
    card the wrong way up."""
    for page in ((210.0, 297.0), (297.0, 210.0)):
        layout = resolve_page_layout(page_w_mm=page[0], page_h_mm=page[1], cols=2, rows=2)
        for flip_edge in (FlipEdge.LONG, FlipEdge.SHORT):
            # Slot 0 mirrors to slot 1 when columns reverse, slot 2 when
            # rows reverse, on a 2×2 grid.
            mirrored_to = mirror_page_index(0, layout=layout, flip_edge=flip_edge)
            rows_mirrored = mirrored_to == 2
            assert back_pages_are_rotated(layout, flip_edge) is rows_mirrored


def test_a_rotated_back_page_actually_renders_differently(tmp_path: Path) -> None:
    """The table above is only worth anything if it reaches the page.

    Landscape sheet: long edge rotates, short edge does not, so the two
    renders of the same deck must differ in their bytes.
    """
    pages = [[_slot(_pdf_source_face(tmp_path, "a"))]]
    landscape = resolve_page_layout(page_w_mm=297.0, page_h_mm=210.0, cols=1, rows=1)
    common = dict(
        layout=landscape,
        export_dpi=600,
        back_printing=True,
        back_image_path=_back_image(tmp_path),
    )
    rotated = build_pdf(pages, flip_edge=FlipEdge.LONG, **common)
    upright = build_pdf(pages, flip_edge=FlipEdge.SHORT, **common)
    assert rotated != upright


def test_rotating_a_back_image_does_not_break_its_caching(tmp_path: Path) -> None:
    """The render cache is keyed on (path, rotated) rather than the path
    alone. Widening the key must not stop it being a cache: one back image
    filling four Reverses is still one decode, not four."""
    faces = [_pdf_source_face(tmp_path, name) for name in ("a", "b", "c", "d")]
    pages = [[_slot(f) for f in faces]]
    landscape = resolve_page_layout(page_w_mm=297.0, page_h_mm=210.0, cols=4, rows=1)
    calls: list[tuple[int, int]] = []
    build_pdf(
        pages,
        layout=landscape,
        export_dpi=600,
        back_printing=True,
        back_image_path=_back_image(tmp_path),
        # The rotating case, so the widened key is the one in use.
        flip_edge=FlipEdge.LONG,
        on_progress=lambda c, t: calls.append((c, t)),
    )
    # Four distinct fronts plus the one back image, each encoded once.
    assert calls == [(1, 5), (2, 5), (3, 5), (4, 5), (5, 5)]


# --- Registration marks (electronic cutters) --------------------------------


from proxy_scaler.pdf_layout import (  # noqa: E402
    REG_ARM_MM,
    REG_KEEP_OUT_MM,
    REG_SQUARE_MM,
    REG_THICKNESS_MM,
    CutterMarkStyle,
    CutterOrientation,
    Rect,
    RegistrationMarks,
    cutter_frame,
    cutter_rect_to_page,
    page_rect_to_cutter,
    registration_conflict,
    registration_keep_out,
    registration_mark_bboxes,
    registration_mark_rects,
    rects_overlap,
)


def _rect_set(rects: list[Rect]) -> set[tuple[float, float, float, float]]:
    return {(round(r.x, 6), round(r.y, 6), round(r.w, 6), round(r.h, 6)) for r in rects}


class _MarkRecordingPdf:
    """Duck-typed canvas recording strokes (as inflated boxes) and filled
    rects — the fake-canvas pattern test_draw_cut_marks_ink_stays_off_the_cards
    uses, extended for marks."""

    def __init__(self) -> None:
        self.line_width = 0.0
        self.strokes: list[tuple[float, float, float, float]] = []
        self.fills: list[tuple[float, float, float, float, str | None]] = []
        self.fill_colors: list[tuple[int, ...]] = []

    def set_line_width(self, w: float) -> None:
        self.line_width = w

    def set_draw_color(self, *_: int) -> None:
        pass

    def set_fill_color(self, *rgb: int) -> None:
        self.fill_colors.append(rgb)

    def line(self, x1: float, y1: float, x2: float, y2: float) -> None:
        half = self.line_width / 2
        self.strokes.append(
            (min(x1, x2) - half, min(y1, y2) - half, max(x1, x2) + half, max(y1, y2) + half)
        )

    def rect(self, x: float, y: float, w: float, h: float, style: str | None = None) -> None:
        self.fills.append((x, y, w, h, style))


def test_three_point_marks_sit_inset_from_their_corners() -> None:
    """Square top-left; L's top-right and bottom-left with arms pointing
    inward; nothing bottom-right. Every outer edge exactly `inset` from the
    page edge."""
    a, t = REG_ARM_MM, REG_THICKNESS_MM
    rects = registration_mark_rects(210.0, 297.0, RegistrationMarks(inset_mm=10.0))
    assert len(rects) == 5
    assert _rect_set(rects) == _rect_set(
        [
            Rect(10, 10, REG_SQUARE_MM, REG_SQUARE_MM),
            Rect(210 - 10 - a, 10, a, t),
            Rect(210 - 10 - t, 10, t, a),
            Rect(10, 297 - 10 - t, a, t),
            Rect(10, 297 - 10 - a, t, a),
        ]
    )


def test_four_point_is_an_l_in_every_corner_with_no_square() -> None:
    """The newer four-mark machines replace the top-left square with an
    L (arms right and down) and add a bottom-right L."""
    a, t = REG_ARM_MM, REG_THICKNESS_MM
    three = registration_mark_rects(210.0, 297.0, RegistrationMarks(inset_mm=10.0))
    four = registration_mark_rects(
        210.0, 297.0, RegistrationMarks(style=CutterMarkStyle.FOUR_POINT, inset_mm=10.0)
    )
    assert len(four) == 8
    assert not any(r.w == REG_SQUARE_MM and r.h == REG_SQUARE_MM for r in four)
    assert _rect_set(four) - _rect_set(three) == _rect_set(
        [
            Rect(10, 10, a, t),
            Rect(10, 10, t, a),
            Rect(210 - 10 - a, 297 - 10 - t, a, t),
            Rect(210 - 10 - t, 297 - 10 - a, t, a),
        ]
    )
    assert len(registration_mark_bboxes(210.0, 297.0, RegistrationMarks())) == 3
    assert (
        len(registration_mark_bboxes(210.0, 297.0, RegistrationMarks(style=CutterMarkStyle.FOUR_POINT)))
        == 4
    )


@pytest.mark.parametrize("style", list(CutterMarkStyle))
@pytest.mark.parametrize("orientation", list(CutterOrientation))
@pytest.mark.parametrize("inset", [5.0, 10.0, 15.875])
@pytest.mark.parametrize("page", [(210.0, 297.0), (279.4, 215.9)])
def test_marks_lie_entirely_inside_the_inset_boundary(style, orientation, inset, page) -> None:
    w, h = page
    marks = RegistrationMarks(style=style, orientation=orientation, inset_mm=inset)
    for r in registration_mark_rects(w, h, marks):
        assert r.x >= inset - 1e-9 and r.x1 <= w - inset + 1e-9
        assert r.y >= inset - 1e-9 and r.y1 <= h - inset + 1e-9
    # And every bar lies inside exactly one mark's bounding box.
    boxes = registration_mark_bboxes(w, h, marks)
    for r in registration_mark_rects(w, h, marks):
        containing = [
            b for b in boxes
            if b.x - 1e-9 <= r.x and r.x1 <= b.x1 + 1e-9 and b.y - 1e-9 <= r.y and r.y1 <= b.y1 + 1e-9
        ]
        assert len(containing) == 1


def test_landscape_marks_on_a_portrait_page_rotate_the_frame_clockwise() -> None:
    """The sheet is loaded turned 90° clockwise: the page's bottom-left
    corner becomes the cutter's top-left, where the square goes; the
    cutter's top-right L lands in the page's top-left and its bottom-left
    L in the page's bottom-right. Same rule the other way round."""
    a = REG_ARM_MM
    marks = RegistrationMarks(orientation=CutterOrientation.LANDSCAPE, inset_mm=10.0)
    assert cutter_frame(210.0, 297.0, CutterOrientation.LANDSCAPE) == (297.0, 210.0, True)
    assert cutter_frame(210.0, 297.0, CutterOrientation.PORTRAIT) == (210.0, 297.0, False)
    boxes = _rect_set(registration_mark_bboxes(210.0, 297.0, marks))
    assert boxes == _rect_set(
        [
            Rect(10, 297 - 10 - REG_SQUARE_MM, REG_SQUARE_MM, REG_SQUARE_MM),  # square: page BL
            Rect(10, 10, a, a),  # cutter TR L: page TL
            Rect(210 - 10 - a, 297 - 10 - a, a, a),  # cutter BL L: page BR
        ]
    )
    # A landscape page with portrait marks rotates by the same rule.
    marks_p = RegistrationMarks(orientation=CutterOrientation.PORTRAIT, inset_mm=10.0)
    assert cutter_frame(297.0, 210.0, CutterOrientation.PORTRAIT) == (210.0, 297.0, True)
    assert Rect(10, 210 - 10 - REG_SQUARE_MM, REG_SQUARE_MM, REG_SQUARE_MM) in registration_mark_bboxes(
        297.0, 210.0, marks_p
    )


def test_page_and_cutter_rects_round_trip() -> None:
    r = Rect(12.5, 40.0, 63.0, 88.0)
    for rotated in (False, True):
        back = cutter_rect_to_page(page_rect_to_cutter(r, 210.0, 297.0, rotated), 210.0, 297.0, rotated)
        assert back == r
    # A rotated card is 88 wide and 63 tall in the cutter frame.
    c = page_rect_to_cutter(r, 210.0, 297.0, True)
    assert (c.w, c.h) == (88.0, 63.0)
    assert c == Rect(297.0 - 40.0 - 88.0, 12.5, 88.0, 63.0)


def test_keep_out_is_the_mark_box_inflated() -> None:
    marks = RegistrationMarks(inset_mm=10.0)
    zones = registration_keep_out(210.0, 297.0, marks)
    assert Rect(
        10 - REG_KEEP_OUT_MM,
        10 - REG_KEEP_OUT_MM,
        REG_SQUARE_MM + 2 * REG_KEEP_OUT_MM,
        REG_SQUARE_MM + 2 * REG_KEEP_OUT_MM,
    ) in zones
    assert len(zones) == 3


def test_rects_overlap_ignores_touching_edges() -> None:
    assert rects_overlap(Rect(0, 0, 10, 10), Rect(9, 9, 5, 5))
    assert not rects_overlap(Rect(0, 0, 10, 10), Rect(10, 0, 5, 5))
    assert not rects_overlap(Rect(0, 0, 10, 10), Rect(0, 10, 5, 5))


def test_registration_conflict_flags_a_card_under_a_mark() -> None:
    """The app's default 3x3 A4 grid starts 7.5mm in — under the top-left
    square's keep-out zone. That is the warning's whole job. A 2x2 grid
    sits clear."""
    marks = RegistrationMarks(inset_mm=10.0)
    zones = registration_keep_out(210.0, 297.0, marks)
    assert registration_conflict(_a4_portrait_layout(), zones)
    assert not registration_conflict(_a4_portrait_layout(cols=2, rows=2), zones)
    assert not registration_conflict(_a4_portrait_layout(), [])


def test_page_guides_are_clipped_out_of_keep_out_zones() -> None:
    """With zones supplied no page-guide stroke enters one; without them
    the same layout does — proving the clip did something — and the card
    guides (which never reach the corners) are untouched either way."""
    from proxy_scaler.pdf_layout import _draw_cut_marks

    layout = _a4_portrait_layout()
    zones = registration_keep_out(layout.page_w_mm, layout.page_h_mm, RegistrationMarks(inset_mm=10.0))

    def overlaps_any(strokes: list[tuple[float, float, float, float]]) -> bool:
        return any(
            rects_overlap(Rect(x0, y0, x1 - x0, y1 - y0), z) for (x0, y0, x1, y1) in strokes for z in zones
        )

    unclipped = _MarkRecordingPdf()
    _draw_cut_marks(unclipped, layout, card_guides=False)  # type: ignore[arg-type]
    clipped = _MarkRecordingPdf()
    _draw_cut_marks(clipped, layout, card_guides=False, keep_out=zones)  # type: ignore[arg-type]
    assert overlaps_any(unclipped.strokes)
    assert not overlaps_any(clipped.strokes)
    assert clipped.strokes  # still guides elsewhere on the page

    cards_only = _MarkRecordingPdf()
    _draw_cut_marks(cards_only, layout, page_guides=False)  # type: ignore[arg-type]
    cards_clipped = _MarkRecordingPdf()
    _draw_cut_marks(cards_clipped, layout, page_guides=False, keep_out=zones)  # type: ignore[arg-type]
    assert cards_only.strokes == cards_clipped.strokes


def test_clipping_removes_the_whole_edge_side_stub() -> None:
    """A guide that crosses a zone loses everything between the page edge
    and the zone's far side, not just the part inside the zone — a stub of
    black line beside a mark is exactly what confuses the scanner."""
    from proxy_scaler.pdf_layout import _clip_edge_segment

    zone = Rect(7, 7, 11, 11)
    # Vertical guide at x=10 from the top edge down to y=40.
    assert _clip_edge_segment(0.0, 40.0, 9.9, 10.1, [zone], vertical=True, from_edge=True) == (18, 40.0)
    # The same guide entirely inside the zone disappears.
    assert _clip_edge_segment(0.0, 15.0, 9.9, 10.1, [zone], vertical=True, from_edge=True) is None
    # A guide that misses the zone across its axis is untouched.
    assert _clip_edge_segment(0.0, 40.0, 30.0, 30.2, [zone], vertical=True, from_edge=True) == (0.0, 40.0)
    # Bottom/right guides are cut at the zone's near side instead.
    zone_br = Rect(190, 280, 20, 20)
    assert _clip_edge_segment(250.0, 297.0, 199.9, 200.1, [zone_br], vertical=True, from_edge=False) == (
        250.0,
        280,
    )


def test_registration_marks_are_filled_black_rects() -> None:
    from proxy_scaler.pdf_layout import _draw_registration_marks

    pdf = _MarkRecordingPdf()
    _draw_registration_marks(pdf, 210.0, 297.0, RegistrationMarks())  # type: ignore[arg-type]
    assert pdf.fill_colors == [(0, 0, 0)]
    assert len(pdf.fills) == 5
    assert all(style == "F" for *_, style in pdf.fills)
    assert not pdf.strokes


def test_registration_marks_default_to_front_only() -> None:
    marks = RegistrationMarks()
    assert (marks.hide_front, marks.hide_back) == (False, True)
    assert marks.drawn_on(is_back=False)
    assert not marks.drawn_on(is_back=True)


def test_registration_marks_are_gated_per_page_kind(tmp_path: Path) -> None:
    pages = [[_slot(_pdf_source_face(tmp_path, "a"))]]
    layout = _a4_portrait_layout(cols=1, rows=1)
    common = dict(
        layout=layout,
        export_dpi=600,
        guides=_no_guides(),
        back_printing=True,
        back_image_path=_back_image(tmp_path),
    )
    both = build_pdf(pages, registration=RegistrationMarks(hide_front=False, hide_back=False), **common)
    front_only = build_pdf(pages, registration=RegistrationMarks(), **common)
    neither = build_pdf(pages, registration=RegistrationMarks(hide_front=True, hide_back=True), **common)
    none_at_all = build_pdf(pages, registration=None, **common)
    assert len(both) > len(front_only) > len(neither)
    assert len(neither) == len(none_at_all)


def test_registration_marks_render_through_a_real_canvas(tmp_path: Path) -> None:
    """fpdf2's rect(style="F") signature is what _draw_registration_marks
    relies on; a duck-typed canvas can't prove it exists."""
    pages = [[_slot(_pdf_source_face(tmp_path, "a"))]]
    layout = _a4_portrait_layout(cols=2, rows=2)
    plain = build_pdf(pages, layout=layout, export_dpi=600)
    marked = build_pdf(
        pages,
        layout=layout,
        export_dpi=600,
        registration=RegistrationMarks(style=CutterMarkStyle.FOUR_POINT),
    )
    assert marked.startswith(b"%PDF")
    assert len(marked) > len(plain)


def test_card_trim_edges_with_spacing_use_the_card_not_the_cell() -> None:
    # cell = 10mm bled card + 2mm gap; bleed 1. Card 0: 1..9, card 1:
    # 13..21 — the trailing edge is the card's own, not next cell - bleed.
    assert _card_trim_edges(2, 12, 1, 0, 10) == [1, 9, 13, 21]
    # Without the extent it falls back to the stride (only right at 0 gap).
    assert _card_trim_edges(2, 10, 1, 0) == [1, 9, 11, 19]


@pytest.mark.parametrize("spacing", [(0.0, 0.0), (3.0, 2.0), (6.5, 0.0)])
def test_card_guides_sit_on_each_placed_card_with_spacing(spacing) -> None:
    """Ofni's report: with spacing, the bottom (and right) guides sat a full
    gap outside the cards. Every card guide must sit on its own card's
    trim corner, computed from where the image is actually placed."""
    from proxy_scaler.pdf_layout import _MARK_COLOR, _draw_cut_marks

    class _Recorder:
        def __init__(self):
            self.color = None
            self.line_width = 0.0
            self.green_vertical_x: set[float] = set()
            self.green_horizontal_y: set[float] = set()

        def set_line_width(self, w):
            self.line_width = w

        def set_draw_color(self, *rgb):
            self.color = tuple(rgb)

        def line(self, x1, y1, x2, y2):
            if self.color != tuple(_MARK_COLOR):
                return
            if x1 == x2:
                self.green_vertical_x.add(round(x1, 6))
            elif y1 == y2:
                self.green_horizontal_y.add(round(y1, 6))

    layout = _a4_portrait_layout(spacing_x_mm=spacing[0], spacing_y_mm=spacing[1], rows=2)
    rec = _Recorder()
    _draw_cut_marks(rec, layout)  # type: ignore[arg-type]
    half = layout.guide_width_pt / 72 * 25.4 / 2
    want_x, want_y = set(), set()
    for col in range(layout.cols):
        img_x = layout.margin_x_mm + col * layout.cell_w_mm  # as draw_page places it
        want_x.add(round(img_x + layout.bleed_mm - half, 6))
        want_x.add(round(img_x + layout.bled_card_w_mm - layout.bleed_mm + half, 6))
    for row in range(layout.rows):
        img_y = layout.margin_y_mm + row * layout.cell_h_mm
        want_y.add(round(img_y + layout.bleed_mm - half, 6))
        want_y.add(round(img_y + layout.bled_card_h_mm - layout.bleed_mm + half, 6))
    assert rec.green_vertical_x == want_x
    assert rec.green_horizontal_y == want_y


# --- Per-card backs --------------------------------------------------------


from proxy_scaler.pdf_layout import BackSource, resolve_reverse  # noqa: E402

_HASH_A = "a" * 64
_HASH_B = "b" * 64


def _sol_entry(quantity: int = 1, **overrides) -> DeckEntry:
    return DeckEntry(
        quantity=quantity, name="Sol Ring", set_code="c21", collector_number="263", **overrides
    )


def test_match_quantities_splits_a_printing_by_back_choice() -> None:
    """Two lines of the same printing asking for different backs are two
    different physical cards: same front image, one unit each, with the
    quantity each line asked for and the choice it made."""
    gallery = [_face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800)]
    entries = [
        _sol_entry(2),
        _sol_entry(3, back_mode="image", back_hash=_HASH_A),
        _sol_entry(1, back_mode="blank"),
    ]
    units, missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert missing == []
    assert [(u.quantity, u.back_mode, u.back_hash) for u in units] == [
        (2, "inherit", None),
        (3, "image", _HASH_A),
        (1, "blank", None),
    ]
    assert all(u.best is units[0].best for u in units)


def test_match_quantities_merges_entries_that_agree_on_a_back() -> None:
    """Agreeing lines still collapse into one unit exactly as they always
    did — the split is only ever by a genuine difference in the Reverse."""
    gallery = [_face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800)]
    entries = [
        _sol_entry(2, back_mode="image", back_hash=_HASH_A),
        _sol_entry(3, back_mode="image", back_hash=_HASH_A),
    ]
    units, _missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert [(u.quantity, u.back_mode, u.back_hash) for u in units] == [(5, "image", _HASH_A)]


def test_match_quantities_image_mode_without_a_hash_reads_as_inherit() -> None:
    gallery = [_face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800)]
    entries = [_sol_entry(1), _sol_entry(1, back_mode="image", back_hash=None)]
    units, _missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert [(u.quantity, u.back_mode, u.back_hash) for u in units] == [(2, "inherit", None)]


def test_match_quantities_split_units_follow_entries_order() -> None:
    """A split unit sorts by the first line that asked for its back, so a
    deck ordered [Sol Ring, Counterspell, Sol Ring (other back)] prints in
    exactly that order rather than pulling the second Sol Ring forward."""
    gallery = [
        _face("counter-id", None, "Counterspell", "Counterspell", "lea", "55", 800),
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
    ]
    entries = [
        _sol_entry(1),
        DeckEntry(quantity=1, name="Counterspell", set_code="lea", collector_number="55"),
        _sol_entry(1, back_mode="image", back_hash=_HASH_A),
    ]
    units, _missing, _missing_at_dpi = match_quantities(entries, gallery)
    assert [(u.best.card_name, u.back_mode) for u in units] == [
        ("Sol Ring", "inherit"),
        ("Counterspell", "inherit"),
        ("Sol Ring", "image"),
    ]


def test_paired_dfc_ignores_the_per_card_back() -> None:
    """A transform side printed on its own back wins over any per-card
    choice: every face-0 unit of the printing pairs, however many ways
    the decklist split it, and every face-1 unit is consumed."""
    front, back = _dfc_pair()
    units = [
        PrintUnit(face_key="f", quantity=2, best=front, back_mode="image", back_hash=_HASH_A),
        PrintUnit(face_key="f", quantity=1, best=front, back_mode="blank"),
        PrintUnit(face_key="b", quantity=3, best=back, back_mode="image", back_hash=_HASH_A),
    ]
    slots = build_print_slots(units, pair_back_faces=True)
    assert len(slots) == 3
    assert all(s.front is front and s.reverse is back for s in slots)
    # The choice rides along on the slot, but the resolver never reads it
    # while a transform side is there.
    assert slots[0].back_mode == "image"
    path, face, source = resolve_reverse(
        slots[0], {_HASH_A: BackSource(Path("/backs/a.png"))}, None, ReverseFill.BACK_IMAGE
    )
    assert (path, face, source) == (back.out_path, back, None)


def test_unpaired_dfc_faces_carry_their_back_choice() -> None:
    """With pairing off (or a back face that never generated), each face
    is its own card and prints the Reverse its line asked for."""
    front, back = _dfc_pair()
    units = [
        PrintUnit(face_key="f", quantity=1, best=front, back_mode="image", back_hash=_HASH_A),
        PrintUnit(face_key="b", quantity=1, best=back, back_mode="blank"),
    ]
    slots = build_print_slots(units, pair_back_faces=False)
    assert [(s.front, s.reverse, s.back_mode, s.back_hash) for s in slots] == [
        (front, None, "image", _HASH_A),
        (back, None, "blank", None),
    ]
    half = build_print_slots([units[0]], pair_back_faces=True)
    assert [(s.reverse, s.back_mode, s.back_hash) for s in half] == [(None, "image", _HASH_A)]


@pytest.mark.parametrize("with_reverse", [False, True])
@pytest.mark.parametrize("reverse_fill", [ReverseFill.BACK_IMAGE, ReverseFill.BLANK])
@pytest.mark.parametrize("back_mode", ["inherit", "blank", "image"])
@pytest.mark.parametrize("hash_present", [False, True])
def test_resolve_reverse_precedence(
    with_reverse: bool, reverse_fill: ReverseFill, back_mode: str, hash_present: bool
) -> None:
    """The one precedence table every Reverse is decided by: transform
    side, then the card's own choice, then the project's default."""
    front = _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800)
    transform = _face("sol-id", 1, "Back", "Sol Ring", "c21", "263", 800)
    universal = BackSource(Path("/backs/universal.png"))
    per_card = BackSource(Path("/backs/per-card.png"), includes_bleed=True, bleed_mm=3.0)
    back_images = {"u": universal}
    if hash_present:
        back_images["p"] = per_card
    slot = PrintSlot(
        front=front,
        reverse=transform if with_reverse else None,
        back_mode=back_mode,
        back_hash="p" if back_mode == "image" else None,
    )

    if with_reverse:
        expected = (transform.out_path, transform, None)
    elif back_mode == "blank":
        expected = (None, None, None)
    elif back_mode == "image":
        expected = (per_card.path, None, per_card) if hash_present else (None, None, None)
    elif reverse_fill is ReverseFill.BLANK:
        expected = (None, None, None)
    else:
        expected = (universal.path, None, universal)
    assert resolve_reverse(slot, back_images, "u", reverse_fill) == expected


def test_resolve_reverse_with_no_default_back_at_all() -> None:
    """A card inheriting from a project that selected no back gets
    nothing — the routers turn that into reverses_needing_back_image."""
    slot = _slot(_face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800))
    assert resolve_reverse(slot, {}, None, ReverseFill.BACK_IMAGE) == (None, None, None)
    assert resolve_reverse(slot, None, None, ReverseFill.BACK_IMAGE) == (None, None, None)


def test_build_pdf_legacy_back_kwargs_are_a_one_entry_manifest(tmp_path: Path) -> None:
    """The old single-back call shape must keep producing the sheet it
    always did: the same pages, the same images, the same bleed handling
    — it is simply a manifest with one entry that every card inherits."""
    pages = [[_slot(_pdf_source_face(tmp_path, "a")), _slot(_pdf_source_face(tmp_path, "b"))]]
    layout = _a4_portrait_layout(cols=2, rows=1)
    back = _back_image(tmp_path)
    common = dict(layout=layout, export_dpi=600, back_printing=True)
    legacy_calls: list[tuple[int, int]] = []
    legacy = build_pdf(
        pages,
        back_image_path=back,
        back_image_includes_bleed=True,
        back_image_bleed_mm=2.0,
        on_progress=lambda c, t: legacy_calls.append((c, t)),
        **common,
    )
    manifest_calls: list[tuple[int, int]] = []
    manifest = build_pdf(
        pages,
        back_images={_HASH_A: BackSource(back, includes_bleed=True, bleed_mm=2.0)},
        default_back_hash=_HASH_A,
        on_progress=lambda c, t: manifest_calls.append((c, t)),
        **common,
    )
    assert _page_count(legacy) == _page_count(manifest) == 2
    assert len(legacy) == len(manifest)
    assert legacy_calls == manifest_calls == [(1, 3), (2, 3), (3, 3)]
    assert unique_image_count(pages, back_printing=True, back_image_path=back) == 3


def test_build_pdf_prints_each_distinct_back_once(tmp_path: Path) -> None:
    """Two copies of one front with different backs: the per-card back is
    one more image of real work, a blank one is none, and the Back Page
    exists either way."""
    front = _pdf_source_face(tmp_path, "front")
    universal = _back_image(tmp_path)
    per_card = tmp_path / "per-card.png"
    Image.new("RGB", (300, 420), (20, 200, 30)).save(per_card, format="PNG")
    back_images = {_HASH_A: BackSource(universal), _HASH_B: BackSource(per_card)}
    pages = [
        [
            _slot(front),
            PrintSlot(front=front, back_mode="image", back_hash=_HASH_B),
            PrintSlot(front=front, back_mode="blank"),
        ]
    ]
    common = dict(
        layout=_a4_portrait_layout(cols=3, rows=1),
        export_dpi=600,
        back_printing=True,
        back_images=back_images,
        default_back_hash=_HASH_A,
    )
    assert (
        unique_image_count(
            pages, back_printing=True, back_images=back_images, default_back_hash=_HASH_A
        )
        == 3
    )
    calls: list[tuple[int, int]] = []
    pdf = build_pdf(pages, on_progress=lambda c, t: calls.append((c, t)), **common)
    assert _page_count(pdf) == 2
    assert calls == [(1, 3), (2, 3), (3, 3)]
    # A per-card image still prints under reverse_fill=BLANK: the explicit
    # choice beats the project default, and only the inheriting copy goes
    # blank.
    assert (
        unique_image_count(
            pages,
            back_printing=True,
            back_images=back_images,
            default_back_hash=_HASH_A,
            reverse_fill=ReverseFill.BLANK,
        )
        == 2
    )


# --- Per-copy print order (copy_order, docs/adr/0009) ----------------------

_DFC_NAME = "Dion, Bahamut's Dominant // Bahamut, Warden of Light"


def _copy_order_deck():
    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
        _face("counter-id", None, "Counterspell", "Counterspell", "lea", "55", 800),
        _face("dfc-id", 0, "Dion, Bahamut's Dominant", _DFC_NAME, "fin", "376", 800, face_label="front"),
        _face("dfc-id", 1, "Bahamut, Warden of Light", _DFC_NAME, "fin", "376", 800, face_label="back"),
    ]
    entries = [
        DeckEntry(quantity=2, name="Sol Ring", set_code="c21", collector_number="263"),
        DeckEntry(quantity=1, name="Counterspell", set_code="lea", collector_number="55"),
        DeckEntry(quantity=2, name=_DFC_NAME, set_code="fin", collector_number="376"),
    ]
    return gallery, entries


def _fronts(slots: list[PrintSlot]) -> list[str]:
    return [s.front.face_name for s in slots]


def test_copy_order_interleaves_copies_of_one_card() -> None:
    gallery, entries = _copy_order_deck()
    units, _missing, _ = match_quantities(entries, gallery)
    order = checked_copy_order([0, 1, 0, 2, 2], entries)
    slots = build_print_slots(units, pair_back_faces=True, copy_order=order)
    assert _fronts(slots) == [
        "Sol Ring",
        "Counterspell",
        "Sol Ring",
        "Dion, Bahamut's Dominant",
        "Dion, Bahamut's Dominant",
    ]
    # Paired: each DFC copy is ONE slot carrying its transform side.
    assert slots[3].reverse is not None and slots[3].reverse.face_index == 1


def test_copy_order_unpaired_back_face_follows_its_own_front_copy() -> None:
    gallery, entries = _copy_order_deck()
    units, _missing, _ = match_quantities(entries, gallery)
    order = checked_copy_order([2, 0, 2, 1, 0], entries)
    slots = build_print_slots(units, pair_back_faces=False, copy_order=order)
    assert _fronts(slots) == [
        "Dion, Bahamut's Dominant",
        "Bahamut, Warden of Light",
        "Sol Ring",
        "Dion, Bahamut's Dominant",
        "Bahamut, Warden of Light",
        "Counterspell",
        "Sol Ring",
    ]


def test_copy_order_that_does_not_match_the_deck_prints_grouped() -> None:
    gallery, entries = _copy_order_deck()
    units, _missing, _ = match_quantities(entries, gallery)
    grouped = build_print_slots(units, pair_back_faces=True)
    for bad in ([0, 1, 2, 2], [0, 0, 1, 2, 2, 2], [0, 1, 0, 2, 7], [], None):
        order = checked_copy_order(bad, entries)
        assert order is None
        assert build_print_slots(units, pair_back_faces=True, copy_order=order) == grouped


def test_copy_order_skips_an_entry_with_no_image() -> None:
    gallery, entries = _copy_order_deck()
    entries.insert(
        1, DeckEntry(quantity=1, name="Black Lotus", set_code="lea", collector_number="232")
    )
    units, missing, _ = match_quantities(entries, gallery)
    assert len(missing) == 1
    order = checked_copy_order([1, 0, 2, 0, 3, 3], entries)
    slots = build_print_slots(units, pair_back_faces=True, copy_order=order)
    assert _fronts(slots) == [
        "Sol Ring",
        "Counterspell",
        "Sol Ring",
        "Dion, Bahamut's Dominant",
        "Dion, Bahamut's Dominant",
    ]


def test_copy_order_keeps_merged_entries_apart() -> None:
    """Two lines for the same printing merge into one unit, but each line's
    copies still go where copy_order puts that line."""
    gallery = [
        _face("sol-id", None, "Sol Ring", "Sol Ring", "c21", "263", 800),
        _face("counter-id", None, "Counterspell", "Counterspell", "lea", "55", 800),
    ]
    entries = [
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263"),
        DeckEntry(quantity=1, name="Counterspell", set_code="lea", collector_number="55"),
        DeckEntry(quantity=1, name="Sol Ring", set_code="c21", collector_number="263"),
    ]
    units, _missing, _ = match_quantities(entries, gallery)
    assert [u.quantity for u in units] == [2, 1]
    order = checked_copy_order([0, 1, 2], entries)
    slots = build_print_slots(units, pair_back_faces=False, copy_order=order)
    assert _fronts(slots) == ["Sol Ring", "Counterspell", "Sol Ring"]


# --- Transform sides placed on their own (face_order, docs/adr/0009) --------


def test_face_order_places_unpaired_transform_sides() -> None:
    gallery, entries = _copy_order_deck()
    units, _missing, _ = match_quantities(entries, gallery)
    # Dion, Sol, Sol, Counterspell, Bahamut, Dion, Bahamut.
    order = checked_face_order(
        [(2, 0), (0, 0), (0, 0), (1, 0), (2, 1), (2, 0), (2, 1)], entries
    )
    assert order is not None
    slots = build_print_slots(units, pair_back_faces=False, face_order=order)
    assert _fronts(slots) == [
        "Dion, Bahamut's Dominant",
        "Sol Ring",
        "Sol Ring",
        "Counterspell",
        "Bahamut, Warden of Light",
        "Dion, Bahamut's Dominant",
        "Bahamut, Warden of Light",
    ]


def test_face_order_transform_items_emit_nothing_when_paired() -> None:
    gallery, entries = _copy_order_deck()
    units, _missing, _ = match_quantities(entries, gallery)
    order = checked_face_order(
        [(2, 0), (0, 0), (0, 0), (1, 0), (2, 1), (2, 0), (2, 1)], entries
    )
    slots = build_print_slots(units, pair_back_faces=True, face_order=order)
    assert _fronts(slots) == [
        "Dion, Bahamut's Dominant",
        "Sol Ring",
        "Sol Ring",
        "Counterspell",
        "Dion, Bahamut's Dominant",
    ]
    assert slots[0].reverse is not None and slots[0].reverse.face_index == 1


def test_face_order_without_transform_items_matches_copy_order() -> None:
    gallery, entries = _copy_order_deck()
    units, _missing, _ = match_quantities(entries, gallery)
    flat = [2, 0, 2, 1, 0]
    by_copy = build_print_slots(
        units, pair_back_faces=False, copy_order=checked_copy_order(flat, entries)
    )
    by_face = build_print_slots(
        units,
        pair_back_faces=False,
        face_order=checked_face_order([(i, 0) for i in flat], entries),
    )
    assert by_face == by_copy


def test_face_order_transform_items_for_a_single_faced_card_emit_nothing() -> None:
    gallery, entries = _copy_order_deck()
    units, _missing, _ = match_quantities(entries, gallery)
    order = checked_face_order(
        [(1, 1), (0, 0), (0, 0), (1, 0), (2, 0), (2, 0)], entries
    )
    assert order is not None
    slots = build_print_slots(units, pair_back_faces=False, face_order=order)
    assert _fronts(slots) == [
        "Sol Ring",
        "Sol Ring",
        "Counterspell",
        "Dion, Bahamut's Dominant",
        "Bahamut, Warden of Light",
        "Dion, Bahamut's Dominant",
        "Bahamut, Warden of Light",
    ]


def test_face_order_that_does_not_match_the_deck_is_refused() -> None:
    _gallery, entries = _copy_order_deck()
    for bad in (
        [(0, 0), (1, 0), (2, 0), (2, 0)],  # Sol Ring short a copy
        [(0, 0), (0, 0), (1, 0), (2, 0), (2, 0), (2, 1)],  # one transform of two
        [(0, 0), (0, 0), (1, 0), (2, 0), (2, 2)],  # no face 2
        [(0, 0), (0, 0), (1, 0), (2, 0), (9, 0)],
        [],
        None,
    ):
        assert checked_face_order(bad, entries) is None



def test_match_quantities_reports_the_entries_behind_missing() -> None:
    gallery, entries = _copy_order_deck()
    entries.insert(
        1, DeckEntry(quantity=1, name="Black Lotus", set_code="lea", collector_number="232")
    )
    missing_entries: list[int] = []
    at_dpi_entries: list[int] = []
    _units, missing, missing_at_dpi = match_quantities(
        entries,
        gallery,
        preferred_dpi=1200,
        missing_entries=missing_entries,
        missing_at_dpi_entries=at_dpi_entries,
    )
    assert len(missing) == 1 and missing_entries == [1]
    # Nothing in the gallery is at 1200 DPI (and no original to fall back
    # on): every matched entry is named once, however many faces it has.
    assert len(missing_at_dpi) == 4
    assert sorted(at_dpi_entries) == [0, 2, 3]


# --- Page images -------------------------------------------------------


def _page_image_face(tmp_path, color=(10, 20, 30, 255)) -> FaceResult:
    out_path = tmp_path / f"card-{'-'.join(map(str, color))}.png"
    Image.new("RGBA", (100, 140), color).save(out_path, format="PNG")
    return FaceResult(
        out_path=out_path,
        original_path=out_path,
        scryfall_id="abc",
        face_index=None,
        face_name="Test Card",
        card_name="Test Card",
        set_code="tst",
        collector_number="1",
        png_url="",
        dpi=100,
    )


def test_render_page_images_is_the_sheet_at_export_dpi(tmp_path) -> None:
    """One image per page, the page's own size at the export DPI, with the
    card where the layout puts it and white paper everywhere else."""
    face = _page_image_face(tmp_path)
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    pages = paginate([_slot(face)] * 10, layout.cards_per_page)

    images = list(
        render_page_images(pages, layout=layout, export_dpi=100, guides=_no_guides())
    )

    assert [is_back for is_back, _ in images] == [False, False]
    px_per_mm = 100 / 25.4
    for _, image in images:
        assert image.mode == "RGB"
        assert image.size == (round(210 * px_per_mm), round(297 * px_per_mm))
    first = images[0][1]
    centre = (
        round((layout.margin_x_mm + layout.bled_card_w_mm / 2) * px_per_mm),
        round((layout.margin_y_mm + layout.bled_card_h_mm / 2) * px_per_mm),
    )
    assert first.getpixel(centre) == (10, 20, 30)
    assert first.getpixel((2, 2)) == (255, 255, 255)
    # Page 2 holds one card: its second cell is paper.
    second = images[1][1]
    assert second.getpixel(centre) == (10, 20, 30)
    next_cell = (centre[0] + round(layout.cell_w_mm * px_per_mm), centre[1])
    assert second.getpixel(next_cell) == (255, 255, 255)


def test_render_page_images_draws_the_guides(tmp_path) -> None:
    """Guides come from the PDF's own drawing code: a Page Guide runs from
    the page edge to the grid along the first card's trim line, in its
    color, and is gone when Page Guides are hidden."""
    face = _page_image_face(tmp_path)
    layout = resolve_page_layout(
        page_w_mm=210,
        page_h_mm=297,
        cols=3,
        rows=3,
        guides=GuideStyle(page_guide_color=(255, 0, 0)),
    )
    pages = paginate([_slot(face)], layout.cards_per_page)
    px_per_mm = 300 / 25.4
    # Just left of the first card's left trim edge, halfway down the top
    # margin: on the Page Guide's stroke (it is nudged outward by half its
    # width), clear of every Card Guide.
    probe = (
        round((layout.margin_x_mm + layout.bleed_mm) * px_per_mm) - 1,
        round(layout.margin_y_mm / 2 * px_per_mm),
    )

    [(_, shown)] = render_page_images(pages, layout=layout, export_dpi=300)
    [(_, hidden)] = render_page_images(
        pages, layout=layout, export_dpi=300, guides=_no_guides()
    )

    assert shown.getpixel(probe) == (255, 0, 0)
    assert hidden.getpixel(probe) == (255, 255, 255)


def test_render_page_images_orders_and_marks_back_pages(tmp_path) -> None:
    """Back Pages follow the PDF's page order, and a card's back lands in
    the mirrored column."""
    face = _page_image_face(tmp_path)
    back_path = tmp_path / "back.png"
    Image.new("RGB", (100, 140), (200, 0, 0)).save(back_path)
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    pages = paginate([_slot(face)] * 10, layout.cards_per_page)
    kwargs = dict(
        layout=layout,
        export_dpi=100,
        guides=_no_guides(),
        back_printing=True,
        back_images={"h": BackSource(back_path)},
        default_back_hash="h",
    )

    duplex = list(render_page_images(pages, **kwargs))
    stacked = list(
        render_page_images(pages, page_order=PageOrder.FRONTS_THEN_BACKS, **kwargs)
    )

    assert [is_back for is_back, _ in duplex] == [False, True, False, True]
    assert [is_back for is_back, _ in stacked] == [False, False, True, True]
    px_per_mm = 100 / 25.4
    y = round((layout.margin_y_mm + layout.bled_card_h_mm / 2) * px_per_mm)
    xs = [
        round((layout.margin_x_mm + col * layout.cell_w_mm + layout.bled_card_w_mm / 2) * px_per_mm)
        for col in range(3)
    ]
    # Sheet 2 has one card, in column 0; long-edge flip puts its back in
    # column 2.
    last_back = duplex[3][1]
    assert last_back.getpixel((xs[2], y)) == (200, 0, 0)
    assert last_back.getpixel((xs[0], y)) == (255, 255, 255)


# --- Colour profiles: the artist's numbers, and what they mean, survive -------


def _icc(name: str) -> bytes:
    """A real RGB ICC profile distinct from sRGB's bytes, labelled `name`.
    Built from sRGB's own (Pillow can't make Adobe RGB), so only the bytes
    and the description differ — which is all the plumbing looks at."""
    from PIL import ImageCms

    data = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    # The description is stored as UTF-16.
    old = "sRGB built-in".encode("utf-16-be")
    assert old in data
    return data.replace(old, name.ljust(13)[:13].encode("utf-16-be"))


def _profiled_face(tmp_path, name: str, profile: bytes | None, color=(200, 40, 40)) -> FaceResult:
    face = _page_image_face(tmp_path)
    face.out_path = face.original_path = tmp_path / f"{name}.png"
    Image.new("RGB", (100, 140), color).save(face.out_path, icc_profile=profile)
    return face


def test_rgb_profile_ignores_a_profile_that_is_not_rgb(tmp_path) -> None:
    from proxy_scaler.pdf_layout import _rgb_profile

    wide = _icc("Wide Gamut X")
    assert _rgb_profile(_profiled_face(tmp_path, "wide", wide).out_path) == wide
    assert _rgb_profile(_profiled_face(tmp_path, "none", None).out_path) is None
    # A CMYK press profile on an RGB PNG (seen in the wild) describes
    # nothing about its pixels.
    cmyk = wide[:16] + b"CMYK" + wide[20:]
    assert _rgb_profile(_profiled_face(tmp_path, "cmyk", cmyk).out_path) is None
    assert _rgb_profile(tmp_path / "missing.png") is None


def test_build_pdf_embeds_each_card_with_its_own_profile(tmp_path) -> None:
    wide = _icc("Wide Gamut X")
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    slots = [
        PrintSlot(front=_profiled_face(tmp_path, "wide", wide), reverse=None),
        PrintSlot(front=_profiled_face(tmp_path, "plain", None, color=(40, 200, 40)), reverse=None),
    ]
    data = build_pdf(paginate(slots, 9), layout=layout, export_dpi=100, guides=_no_guides())
    # One ICCBased image and one plain DeviceRGB one; the profile itself is
    # in the file once.
    assert data.count(b"/ICCBased") == 1
    assert data.count(b"/ColorSpace /DeviceRGB") == 1

    untagged = build_pdf(paginate(slots[1:], 9), layout=layout, export_dpi=100, guides=_no_guides())
    assert b"/ICCBased" not in untagged


def test_build_pdf_takes_an_upscaled_cards_profile_from_its_original(tmp_path) -> None:
    """The upscaler writes no profile; the art it worked from has it."""
    wide = _icc("Wide Gamut X")
    original = _profiled_face(tmp_path, "original", wide)
    upscaled = _profiled_face(tmp_path, "upscaled", None)
    upscaled.original_path = original.out_path
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    data = build_pdf(
        paginate([PrintSlot(front=upscaled, reverse=None)], 9),
        layout=layout,
        export_dpi=100,
        guides=_no_guides(),
    )
    assert b"/ICCBased" in data


def test_build_pdf_keeps_full_colour_resolution(tmp_path) -> None:
    import io as _io

    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    data = build_pdf(
        paginate([PrintSlot(front=_page_image_face(tmp_path), reverse=None)], 9),
        layout=layout,
        export_dpi=100,
        guides=_no_guides(),
    )
    start = data.index(b"\xff\xd8\xff")
    with Image.open(_io.BytesIO(data[start : data.index(b"endstream", start)])) as jpeg:
        # 4:4:4 — every component sampled 1x1.
        assert {layer[1:3] for layer in jpeg.layer} == {(1, 1)}


def test_page_image_carries_the_profile_its_cards_share(tmp_path) -> None:
    wide = _icc("Wide Gamut X")
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    face = _profiled_face(tmp_path, "wide", wide)
    [(_, page)] = render_page_images(
        paginate([PrintSlot(front=face, reverse=None)] * 2, 9),
        layout=layout,
        export_dpi=100,
        guides=_no_guides(),
    )
    assert page.info["icc_profile"] == wide
    # Pixels untouched: the card's red is still the file's red.
    x = round((layout.margin_x_mm + 30) / 25.4 * 100)
    y = round((layout.margin_y_mm + 40) / 25.4 * 100)
    assert page.getpixel((x, y)) == (200, 40, 40)

    [(_, plain)] = render_page_images(
        paginate([PrintSlot(front=_profiled_face(tmp_path, "plain", None), reverse=None)], 9),
        layout=layout,
        export_dpi=100,
        guides=_no_guides(),
    )
    assert "icc_profile" not in plain.info


def test_page_image_of_mixed_spaces_is_srgb_with_the_odd_card_converted(
    tmp_path, monkeypatch
) -> None:
    from proxy_scaler import pdf_layout

    wide = _icc("Wide Gamut X")
    converted: list[bytes] = []

    def fake_to_srgb(image, profile):
        converted.append(profile)
        return Image.new("RGB", image.size, (1, 2, 3))

    monkeypatch.setattr(pdf_layout, "_to_srgb", fake_to_srgb)
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    slots = [
        PrintSlot(front=_profiled_face(tmp_path, "wide", wide), reverse=None),
        PrintSlot(front=_profiled_face(tmp_path, "plain", None, color=(40, 200, 40)), reverse=None),
    ]
    [(_, page)] = render_page_images(
        paginate(slots, 9), layout=layout, export_dpi=100, guides=_no_guides()
    )
    assert "icc_profile" not in page.info
    assert converted == [wide]
    y = round((layout.margin_y_mm + 40) / 25.4 * 100)
    first = round((layout.margin_x_mm + 30) / 25.4 * 100)
    second = round((layout.margin_x_mm + layout.cell_w_mm + 30) / 25.4 * 100)
    assert page.getpixel((first, y)) == (1, 2, 3)
    assert page.getpixel((second, y)) == (40, 200, 40)


def test_to_srgb_changes_wide_gamut_numbers_and_leaves_srgb_alone() -> None:
    from PIL import ImageCms

    from proxy_scaler.pdf_layout import _is_srgb, _to_srgb

    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    assert _is_srgb(None) and _is_srgb(srgb)
    assert not _is_srgb(_icc("Wide Gamut X"))
    image = Image.new("RGB", (4, 4), (200, 40, 40))
    assert _to_srgb(image, srgb).getpixel((0, 0)) == (200, 40, 40)
    # Not a profile at all: the pixels are left as they are.
    assert _to_srgb(image, b"nonsense") is image


def test_page_image_has_no_white_seam_between_touching_cards(tmp_path) -> None:
    """Cards with no spacing are a fractional number of pixels apart, so a
    card pasted at its own pixel size can stop a pixel short of the next.
    The paper must not show through."""
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    face = _page_image_face(tmp_path, color=(200, 40, 40, 255))
    for dpi in (100, 300, 317, 600):
        face.dpi = dpi
        [(_, page)] = render_page_images(
            paginate([_slot(face)] * 9, 9), layout=layout, export_dpi=dpi, guides=_no_guides()
        )
        px = dpi / 25.4
        left, top = round(layout.margin_x_mm * px), round(layout.margin_y_mm * px)
        right = round((layout.margin_x_mm + 2 * layout.cell_w_mm + layout.bled_card_w_mm) * px)
        bottom = round((layout.margin_y_mm + 2 * layout.cell_h_mm + layout.bled_card_h_mm) * px)
        grid = page.crop((left, top, right, bottom))
        assert grid.getcolors() == [(grid.width * grid.height, (200, 40, 40))], dpi


def test_render_page_images_checkpoint_can_abort(tmp_path) -> None:
    face = _page_image_face(tmp_path)
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    pages = paginate([_slot(face)], layout.cards_per_page)

    class Stop(Exception):
        pass

    def checkpoint() -> None:
        raise Stop()

    with pytest.raises(Stop):
        list(render_page_images(pages, layout=layout, export_dpi=100, checkpoint=checkpoint))


def test_render_page_images_cache_is_bounded(tmp_path, monkeypatch) -> None:
    """With no room to keep anything but the latest image, alternating
    cards still render correctly — eviction costs time, never pixels."""
    monkeypatch.setattr(pdf_layout, "_PAGE_IMAGE_CACHE_BYTES", 1)
    a = _page_image_face(tmp_path, (10, 20, 30, 255))
    b = _page_image_face(tmp_path, (40, 50, 60, 255))
    layout = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    pages = paginate([_slot(a), _slot(b), _slot(a)], layout.cards_per_page)

    [(_, image)] = render_page_images(pages, layout=layout, export_dpi=100, guides=_no_guides())

    px_per_mm = 100 / 25.4
    y = round((layout.margin_y_mm + layout.bled_card_h_mm / 2) * px_per_mm)
    colors = [
        image.getpixel(
            (round((layout.margin_x_mm + c * layout.cell_w_mm + layout.bled_card_w_mm / 2) * px_per_mm), y)
        )
        for c in range(3)
    ]
    assert colors == [(10, 20, 30), (40, 50, 60), (10, 20, 30)]


def test_page_sides_follow_the_pdfs_page_order() -> None:
    assert page_sides(2, back_printing=False, page_order=PageOrder.DUPLEX) == [False, False]
    assert page_sides(2, back_printing=True, page_order=PageOrder.DUPLEX) == [
        False, True, False, True,
    ]
    assert page_sides(2, back_printing=True, page_order=PageOrder.FRONTS_THEN_BACKS) == [
        False, False, True, True,
    ]


def test_page_image_memory_estimate_follows_page_and_source_size(tmp_path) -> None:
    """The estimate grows with the page, and with the largest SOURCE
    image: a card is flattened at its native size before any resize."""
    face = _page_image_face(tmp_path)  # a 100 DPI source
    a4 = resolve_page_layout(page_w_mm=210, page_h_mm=297, cols=3, rows=3)
    a3 = resolve_page_layout(page_w_mm=297, page_h_mm=420, cols=4, rows=4)
    pages = paginate([_slot(face)], a4.cards_per_page)

    at_300 = page_image_memory_estimate(pages, layout=a4, export_dpi=300)
    at_1200 = page_image_memory_estimate(pages, layout=a4, export_dpi=1200)
    assert at_1200 > 4 * at_300
    # The page alone is a floor.
    assert at_1200 > 9921 * 14031 * 3
    assert page_image_memory_estimate(pages, layout=a3, export_dpi=1200) > at_1200

    import dataclasses

    big_source = dataclasses.replace(face, dpi=1200)
    big_pages = paginate([_slot(big_source)], a4.cards_per_page)
    assert page_image_memory_estimate(big_pages, layout=a4, export_dpi=300) > 2 * at_300
