"""Export plugins (proxy_scaler/plugins.py): discovery, the hook contract,
and the hooks' place in build_pdf. The API side — ZIP export and the
/api/plugins routes — is in test_api_export.py."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from PIL import Image

from proxy_scaler import plugins
from proxy_scaler.pdf_layout import (
    PAGE_SIZE_PRESETS_MM,
    PrintSlot,
    _bled_pixels,
    build_pdf,
    paginate,
    resolve_page_layout,
)
from proxy_scaler.pipeline import FaceResult
from proxy_scaler.plugins import CardContext, PdfContext, PluginError, PluginRegistry

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "plugins"


def _write(directory: Path, name: str, source: str) -> Path:
    path = directory / name
    path.write_text(textwrap.dedent(source))
    return path


def _ctx(**overrides) -> CardContext:
    fields = dict(target="pdf", side="front", source_path=Path("x.png"), dpi=800, bleed_mm=0.0)
    fields.update(overrides)
    return CardContext(**fields)


def _pdf_ctx() -> PdfContext:
    return PdfContext(
        export_dpi=800, page_count=1, page_w_mm=210, page_h_mm=297, back_printing=False
    )


# --- Discovery --------------------------------------------------------------


def test_loads_hooks_in_file_name_order_and_skips_private_files(tmp_path: Path) -> None:
    _write(tmp_path, "20-second.py", "def process_card(image, ctx):\n    return image\n")
    _write(tmp_path, "10-first.py", "def process_pdf(data, ctx):\n    return data\n")
    _write(tmp_path, "_helper.py", "raise RuntimeError('never imported')\n")
    _write(tmp_path, "notes.txt", "not a plugin")

    registry = plugins.load_plugins(tmp_path, entry_points=False)

    assert [p.name for p in registry.plugins] == ["10-first", "20-second"]
    assert registry.plugins[0].hooks == ["process_pdf"]
    assert registry.plugins[1].hooks == ["process_card"]
    assert registry.failures == []
    assert registry.has_card_hooks and registry.has_pdf_hooks


def test_name_and_description_come_from_the_module(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "levels.py",
        '''
        """Lifts the shadows.

        Longer text that isn't the description.
        """
        NAME = "Shadow lift"
        def process_card(image, ctx):
            return None
        ''',
    )
    (plugin,) = plugins.load_plugins(tmp_path, entry_points=False).plugins
    assert plugin.id == "levels"  # the file, whatever NAME says
    assert plugin.name == "Shadow lift"
    assert plugin.description == "Lifts the shadows."
    assert plugin.source == str(tmp_path / "levels.py")


def test_description_is_the_whole_first_docstring_paragraph(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "cmyk.py",
        '''
        """Converts the finished PDF to CMYK, for print shops
        that want CMYK files.

        Details nobody needs in a list.
        """
        def process_pdf(data, ctx):
            return None
        ''',
    )
    (plugin,) = plugins.load_plugins(tmp_path, entry_points=False).plugins
    assert plugin.description == (
        "Converts the finished PDF to CMYK, for print shops that want CMYK files."
    )


@pytest.mark.parametrize(
    ("source", "error"),
    [
        ("def process_card(image, ctx)\n", "SyntaxError: expected ':' (line 1)"),
        ("x = 1\nraise ValueError('bad setting')\n", "ValueError: bad setting (a-broken.py:2)"),
        ("import not_a_module_anywhere\n", "ModuleNotFoundError"),
        ("X = 1\n", "defines neither"),
        ("process_card = 3\n", "not callable"),
        ("PLUGIN_API = 2\ndef process_card(i, c):\n    return i\n", "plugin API 2"),
        ("import sys\nsys.exit(1)\n", "SystemExit"),
    ],
)
def test_a_broken_plugin_is_reported_and_the_rest_still_load(
    tmp_path: Path, source: str, error: str
) -> None:
    _write(tmp_path, "a-broken.py", source)
    _write(tmp_path, "b-fine.py", "def process_card(image, ctx):\n    return image\n")

    registry = plugins.load_plugins(tmp_path, entry_points=False)

    assert [p.name for p in registry.plugins] == ["b-fine"]
    (failure,) = registry.failures
    assert failure.name == "a-broken"
    assert error in failure.error
    # Located in the user's file, never in importlib's own frames.
    assert "importlib" not in failure.error


def test_missing_directory_is_simply_no_plugins(tmp_path: Path) -> None:
    registry = plugins.load_plugins(tmp_path / "nope", entry_points=False)
    assert registry.plugins == [] and registry.failures == []
    assert registry.enabled


def test_env_switch_disables_loading(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "p.py", "def process_card(image, ctx):\n    return image\n")
    monkeypatch.setenv(plugins.PLUGINS_ENABLED_ENV, "off")
    registry = plugins.load_plugins(tmp_path, entry_points=False)
    assert not registry.enabled
    assert registry.plugins == []


def test_default_directory_follows_the_env_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(plugins.PLUGINS_DIR_ENV, str(tmp_path))
    assert plugins.default_plugins_dir() == tmp_path


def test_default_directory_sits_beside_the_database(monkeypatch) -> None:
    from proxy_scaler import db

    monkeypatch.delenv(plugins.PLUGINS_DIR_ENV)
    assert plugins.default_plugins_dir() == Path(db.DEFAULT_DB_PATH).parent / "plugins"


def test_entry_points_are_loaded_after_the_directory(tmp_path: Path, monkeypatch) -> None:
    import types

    _write(tmp_path, "local.py", "def process_card(image, ctx):\n    return image\n")
    hooks = types.SimpleNamespace(process_pdf=lambda data, ctx: data)

    class FakeEntryPoint:
        name = "installed"
        value = "pkg.module:hooks"

        def load(self):
            return hooks

    monkeypatch.setattr(
        plugins.metadata, "entry_points", lambda group: [FakeEntryPoint()] if group else []
    )
    registry = plugins.load_plugins(tmp_path, entry_points=True)
    assert [p.name for p in registry.plugins] == ["local", "installed"]
    assert [p.id for p in registry.plugins] == ["local", "installed"]
    assert registry.plugins[1].source == "entry point pkg.module:hooks"


def test_registry_is_cached_until_reloaded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(plugins.PLUGINS_DIR_ENV, str(tmp_path))
    assert plugins.get_registry().plugins == []
    _write(tmp_path, "late.py", "def process_card(image, ctx):\n    return image\n")
    assert plugins.get_registry().plugins == []
    assert [p.name for p in plugins.reload_plugins().plugins] == ["late"]
    assert [p.name for p in plugins.get_registry().plugins] == ["late"]


def test_without_drops_plugins_by_id_and_ignores_unknown_ids(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "def process_card(image, ctx):\n    return image\n")
    _write(tmp_path, "b.py", "def process_pdf(data, ctx):\n    return data\n")
    _write(tmp_path, "c.py", "def process_card(:\n")
    registry = plugins.load_plugins(tmp_path, entry_points=False)

    assert registry.without([]) is registry
    trimmed = registry.without(["a", "gone"])
    assert [p.id for p in trimmed.plugins] == ["b"]
    assert not trimmed.has_card_hooks and trimmed.has_pdf_hooks
    assert trimmed.failures == registry.failures
    assert trimmed.directory == registry.directory
    # The original is untouched: other exports still run everything.
    assert [p.id for p in registry.plugins] == ["a", "b"]


# --- The hook contract ------------------------------------------------------


def _registry(**hooks) -> PluginRegistry:
    return PluginRegistry(
        plugins=[plugins.Plugin(id=n, name=n, source="test", **h) for n, h in hooks.items()]
    )


def test_card_hooks_chain_in_order_and_none_means_unchanged() -> None:
    calls: list[str] = []

    def red(image, ctx):
        calls.append("red")
        return Image.new("RGB", image.size, (255, 0, 0))

    def skip(image, ctx):
        calls.append("skip")
        return None

    def to_rgba(image, ctx):
        calls.append(f"rgba saw {image.getpixel((0, 0))}")
        return image.convert("RGBA")

    registry = _registry(
        a={"process_card": red}, b={"process_card": skip}, c={"process_card": to_rgba}
    )
    out = registry.apply_card(Image.new("RGB", (4, 4), (0, 0, 0)), _ctx())
    assert calls == ["red", "skip", "rgba saw (255, 0, 0)"]
    assert out.mode == "RGB" and out.getpixel((0, 0)) == (255, 0, 0)


def test_card_hook_may_not_resize() -> None:
    registry = _registry(shrink={"process_card": lambda image, ctx: image.resize((2, 2))})
    with pytest.raises(PluginError, match="shrink.*4x4 to 2x2"):
        registry.apply_card(Image.new("RGB", (4, 4)), _ctx())


def test_card_hook_must_return_an_image() -> None:
    registry = _registry(bad={"process_card": lambda image, ctx: "nope"})
    with pytest.raises(PluginError, match="bad.*got str"):
        registry.apply_card(Image.new("RGB", (4, 4)), _ctx())


def test_card_hook_exception_names_the_plugin_and_the_card() -> None:
    def boom(image, ctx):
        raise ValueError("bad curve")

    registry = _registry(levels={"process_card": boom})
    with pytest.raises(PluginError, match=r"'levels'.*Sol Ring, C21 263.*bad curve"):
        registry.apply_card(
            Image.new("RGB", (4, 4)),
            _ctx(card_name="Sol Ring", set_code="c21", collector_number="263"),
        )


def test_pdf_hooks_chain_and_must_return_a_pdf() -> None:
    registry = _registry(
        a={"process_pdf": lambda data, ctx: data + b"%a\n"},
        b={"process_pdf": lambda data, ctx: None},
        c={"process_pdf": lambda data, ctx: bytearray(data + b"%c\n")},
    )
    assert registry.apply_pdf(b"%PDF-1.4\n", _pdf_ctx()) == b"%PDF-1.4\n%a\n%c\n"

    broken = _registry(gs={"process_pdf": lambda data, ctx: b"Error: no ghostscript"})
    with pytest.raises(PluginError, match="gs.*not a PDF"):
        broken.apply_pdf(b"%PDF-1.4\n", _pdf_ctx())


# --- build_pdf --------------------------------------------------------------


def _face(tmp_path: Path, name: str, color: tuple[int, int, int]) -> FaceResult:
    path = tmp_path / f"{name}.png"
    Image.new("RGBA", (100, 140), (*color, 255)).save(path)
    return FaceResult(
        out_path=path,
        original_path=path,
        scryfall_id=f"{name}-id",
        face_index=None,
        face_name=name,
        card_name=name,
        set_code="tst",
        collector_number="1",
        png_url="",
        dpi=800,
    )


def _layout():
    w, h = PAGE_SIZE_PRESETS_MM["letter"]
    return resolve_page_layout(page_w_mm=h, page_h_mm=w, cols=4, rows=2)


def test_build_pdf_runs_card_hooks_once_per_unique_image_with_context(tmp_path: Path) -> None:
    sol = _face(tmp_path, "Sol Ring", (10, 20, 30))
    bolt = _face(tmp_path, "Lightning Bolt", (200, 0, 0))
    back_path = tmp_path / "back.png"
    Image.new("RGB", (100, 140), (0, 0, 200)).save(back_path)
    seen: list[tuple[str, str, bool, int, float, tuple[int, int]]] = []

    def record(image, ctx):
        seen.append(
            (
                ctx.card_name or "<back>",
                ctx.side,
                ctx.is_back_image,
                ctx.dpi,
                ctx.bleed_mm,
                image.size,
            )
        )
        return None

    layout = _layout()
    pages = paginate(
        [PrintSlot(front=sol), PrintSlot(front=sol), PrintSlot(front=bolt)], layout.cards_per_page
    )
    build_pdf(
        pages,
        layout=layout,
        export_dpi=300,
        back_printing=True,
        back_image_path=back_path,
        plugins=_registry(rec={"process_card": record}),
    )

    names = [s[0] for s in seen]
    assert sorted(names) == ["<back>", "Lightning Bolt", "Sol Ring"]  # once each
    by_name = {s[0]: s for s in seen}
    assert by_name["Sol Ring"][1:3] == ("front", False)
    assert by_name["<back>"][1:3] == ("back", True)
    for _name, _side, _is_back, dpi, bleed_mm, size in seen:
        assert dpi == 300
        assert bleed_mm == layout.bleed_mm
        # Handed over bled, at the export DPI: the size that's placed.
        assert size == _bled_pixels(300, layout.bleed_mm)


def _embedded_jpegs(pdf: bytes) -> list[Image.Image]:
    """Every card image in the PDF, decoded. build_pdf embeds JPEGs, which
    fpdf2 passes through as-is, so their bytes sit in the file verbatim."""
    import io

    images, pos = [], 0
    while (start := pdf.find(b"\xff\xd8\xff", pos)) != -1:
        end = pdf.find(b"\xff\xd9", start) + 2
        images.append(Image.open(io.BytesIO(pdf[start:end])).convert("RGB"))
        pos = end
    return images


def test_build_pdf_embeds_the_corrected_pixels(tmp_path: Path) -> None:
    face = _face(tmp_path, "Sol Ring", (10, 20, 30))
    layout = _layout()
    pages = paginate([PrintSlot(front=face)], layout.cards_per_page)

    (plain,) = _embedded_jpegs(build_pdf(pages, layout=layout, export_dpi=300))
    centre = (plain.width // 2, plain.height // 2)
    assert all(abs(a - b) <= 3 for a, b in zip(plain.getpixel(centre), (10, 20, 30)))

    def invert(image, ctx):
        from PIL import ImageOps

        return ImageOps.invert(image)

    (inverted,) = _embedded_jpegs(
        build_pdf(
            pages, layout=layout, export_dpi=300, plugins=_registry(i={"process_card": invert})
        )
    )
    assert all(abs(a - b) <= 3 for a, b in zip(inverted.getpixel(centre), (245, 235, 225)))


def test_build_pdf_runs_pdf_hook_on_the_finished_document(tmp_path: Path) -> None:
    face = _face(tmp_path, "Sol Ring", (10, 20, 30))
    layout = _layout()
    pages = paginate([PrintSlot(front=face)], layout.cards_per_page)
    contexts: list[PdfContext] = []

    def stamp(data, ctx):
        contexts.append(ctx)
        assert data.rstrip().endswith(b"%%EOF")
        return data + b"%stamped\n"

    out = build_pdf(
        pages,
        layout=layout,
        export_dpi=300,
        back_printing=False,
        plugins=_registry(s={"process_pdf": stamp}),
        document_name="My Deck",
    )
    assert out.endswith(b"%stamped\n")
    (ctx,) = contexts
    assert ctx.page_count == 1
    assert ctx.document_name == "My Deck"
    assert (ctx.page_w_mm, ctx.page_h_mm) == (layout.page_w_mm, layout.page_h_mm)


def test_build_pdf_plugin_failure_produces_no_pdf(tmp_path: Path) -> None:
    face = _face(tmp_path, "Sol Ring", (10, 20, 30))
    layout = _layout()
    pages = paginate([PrintSlot(front=face)], layout.cards_per_page)

    def boom(image, ctx):
        raise RuntimeError("curve file missing")

    with pytest.raises(PluginError, match="curve file missing"):
        build_pdf(pages, layout=layout, export_dpi=300, plugins=_registry(b={"process_card": boom}))


# --- The shipped examples ---------------------------------------------------


def test_example_plugins_load() -> None:
    registry = plugins.load_plugins(EXAMPLES, entry_points=False)
    assert registry.failures == []
    assert {p.name: p.hooks for p in registry.plugins} == {
        "CMYK (Ghostscript)": ["process_pdf"],
        "Color correction": ["process_card"],
    }


def test_color_correction_example_is_neutral_by_default_and_corrects_when_set(
    tmp_path: Path, monkeypatch
) -> None:
    registry = plugins.load_plugins(EXAMPLES, entry_points=False)
    (cc,) = [p for p in registry.plugins if p.name == "Color correction"]
    module = cc.process_card.__globals__
    image = Image.new("RGB", (8, 8), (100, 120, 140))

    assert cc.process_card(image, _ctx()) is None

    monkeypatch.setitem(module, "BRIGHTNESS", 1.2)
    monkeypatch.setitem(module, "GAIN_G", 0.5)
    out = cc.process_card(image, _ctx())
    r, g, b = out.getpixel((0, 0))
    assert r == 120 and b == 168  # brightness only
    assert g == 72  # 120 * 1.2 * 0.5

    assert cc.process_card(image, _ctx(target="zip")) is not None
    monkeypatch.setitem(module, "TARGETS", {"pdf"})
    assert cc.process_card(image, _ctx(target="zip")) is None
    monkeypatch.setitem(module, "INCLUDE_BACK_IMAGES", False)
    assert cc.process_card(image, _ctx(is_back_image=True, side="back")) is None


def test_cmyk_example_leaves_the_pdf_alone_without_ghostscript(monkeypatch) -> None:
    registry = plugins.load_plugins(EXAMPLES, entry_points=False)
    (cmyk,) = [p for p in registry.plugins if p.name == "CMYK (Ghostscript)"]
    monkeypatch.setattr(cmyk.process_pdf.__globals__["shutil"], "which", lambda name: None)
    assert cmyk.process_pdf(b"%PDF-1.4\n", _pdf_ctx()) is None
