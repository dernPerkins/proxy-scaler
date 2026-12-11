"""Export plugins: user scripts that adjust what Proxy Scaler exports.

A plugin is an ordinary Python module that defines one or both hooks:

    def process_card(image, ctx):   # PIL.Image.Image (RGB), CardContext
        return image                # same size; None means "unchanged"

    def process_pdf(data, ctx):     # bytes of the finished PDF, PdfContext
        return data                 # a PDF again; None means "unchanged"

`process_card` runs on every card image on its way into a PDF or a ZIP
export, after Proxy Scaler's own work on it (corner flatten, resize, bleed)
and before encoding — so a colour correction sees exactly the pixels that
will be printed, bleed included. `process_pdf` runs once on the finished
document, for whole-file work a per-image hook can't do (a CMYK conversion
through Ghostscript, say, or stamping metadata).

Where plugins come from, in order:

1. `*.py` files in the plugins directory — `<data dir>/plugins/`, i.e. next
   to the database (`data/plugins/` in a source checkout), or wherever
   $PROXY_SCALER_PLUGINS_DIR points. Sorted by file name, so a numeric
   prefix (`10-levels.py`, `20-cmyk.py`) sets the order. Files starting
   with `_` or `.` are skipped, so a helper module can sit alongside.
2. Installed packages that register an entry point in the
   `proxy_scaler.plugins` group, sorted by entry-point name. The entry point
   may name a module or any object carrying the hook attributes. (Not
   available in the frozen desktop build, which ships no package metadata
   — use the directory there.)

Hooks chain: each plugin gets the previous one's output.

Deliberately NOT here: any way to install or upload a plugin through the
API. The server has no authentication (see README), and a plugin is
arbitrary code running with the server's rights — so the only way in is a
file someone with access to the generating machine put there on purpose.

Stored images are never touched. Generated files are shared between every
project (output filenames carry no project tag), so a correction baked
into them would leak into every other deck; applied at export, it is a
property of the export.

`$PROXY_SCALER_PLUGINS=off` disables loading entirely, e.g. to rule a
plugin out while debugging an export.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import threading
import traceback
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterable, Literal

from PIL import Image

log = logging.getLogger(__name__)

# Bumped only for an incompatible change to the hook signatures or the
# context fields' meaning. A plugin may declare `PLUGIN_API = 1`; one that
# declares a different version is refused rather than run against a
# contract it wasn't written for. Omitting it means "current".
PLUGIN_API_VERSION = 1

ENTRY_POINT_GROUP = "proxy_scaler.plugins"
PLUGINS_DIR_ENV = "PROXY_SCALER_PLUGINS_DIR"
PLUGINS_ENABLED_ENV = "PROXY_SCALER_PLUGINS"

# Whether load_plugins() looks at installed entry points when not told.
# A module attribute so the test suite can switch it off globally.
_ENTRY_POINTS_DEFAULT = True

CARD_HOOK = "process_card"
PDF_HOOK = "process_pdf"

ExportTarget = Literal["pdf", "zip"]
Side = Literal["front", "back"]


@dataclass(frozen=True)
class CardContext:
    """What a `process_card` hook knows about the image it was handed.

    `target` is which export is running. `side` is where the image lands:
    "front" for a front cell / FRONT/ entry, "back" for a reverse / BACK/
    entry — the back face of a double-faced card as well as a Back Image.
    `is_back_image` tells those two apart: True for a Back Image (the card
    back art), which has no printing, so every card field is None.

    `dpi` is the pixel density of the image as handed over and `bleed_mm`
    the bleed border it already carries (0 for a ZIP exported without
    bleed); `source_path` is the stored file it was rendered from, for
    reading only.

    A PDF renders each unique image once and reuses it for every copy, so
    a hook runs once per image, not once per copy — and must be
    deterministic, since the same image is printed wherever it appears.
    """

    target: ExportTarget
    side: Side
    source_path: Path
    dpi: int
    bleed_mm: float
    is_back_image: bool = False
    card_name: str | None = None
    face_name: str | None = None
    set_code: str | None = None
    collector_number: str | None = None
    lang: str | None = None
    scryfall_id: str | None = None
    custom_hash: str | None = None
    face_index: int | None = None

    @classmethod
    def for_face(
        cls,
        face: Any,
        *,
        target: ExportTarget,
        side: Side,
        dpi: int,
        bleed_mm: float,
    ) -> CardContext:
        """Context for a generated face (a pipeline.FaceResult). Typed
        loosely so this module stays importable without the pipeline's
        heavier imports."""
        return cls(
            target=target,
            side=side,
            source_path=Path(face.out_path),
            dpi=dpi,
            bleed_mm=bleed_mm,
            card_name=face.card_name or None,
            face_name=face.face_name or None,
            set_code=face.set_code or None,
            collector_number=face.collector_number or None,
            lang=getattr(face, "lang", None),
            scryfall_id=face.scryfall_id,
            custom_hash=getattr(face, "custom_hash", None),
            face_index=face.face_index,
        )

    @classmethod
    def for_back_image(
        cls, source: Path, *, target: ExportTarget, dpi: int, bleed_mm: float
    ) -> CardContext:
        return cls(
            target=target,
            side="back",
            source_path=Path(source),
            dpi=dpi,
            bleed_mm=bleed_mm,
            is_back_image=True,
        )


@dataclass(frozen=True)
class PdfContext:
    """What a `process_pdf` hook knows about the document."""

    export_dpi: int
    page_count: int
    page_w_mm: float
    page_h_mm: float
    back_printing: bool
    document_name: str | None = None


class PluginError(RuntimeError):
    """A plugin failed or broke its contract during an export. The message
    names the plugin, and it is what the user sees as the export's error —
    a colour correction that silently didn't happen is worse than an
    export that says why it stopped."""


@dataclass
class Plugin:
    # Stable identifier: the file name without .py for a directory plugin,
    # the entry-point name for an installed one. What a client stores and
    # sends back to switch a plugin off (disabled_plugins) — `name` is for
    # display and may change with an edit to the plugin's NAME.
    id: str
    name: str
    source: str
    process_card: Callable[[Image.Image, CardContext], Image.Image | None] | None = None
    process_pdf: Callable[[bytes, PdfContext], bytes | None] | None = None
    description: str | None = None

    @property
    def hooks(self) -> list[str]:
        return [
            hook
            for hook, fn in ((CARD_HOOK, self.process_card), (PDF_HOOK, self.process_pdf))
            if fn is not None
        ]


@dataclass
class LoadFailure:
    """A plugin that could not be loaded. Kept, not just logged, so the API
    can show the user why their script isn't doing anything."""

    name: str
    source: str
    error: str


@dataclass
class PluginRegistry:
    plugins: list[Plugin] = field(default_factory=list)
    failures: list[LoadFailure] = field(default_factory=list)
    directory: Path | None = None
    enabled: bool = True

    def without(self, ids: Iterable[str]) -> PluginRegistry:
        """This registry minus the plugins with these ids — what one export
        runs when its request switched some off. Unknown ids are ignored: a
        client may remember a plugin that has since been removed."""
        skip = set(ids)
        if not skip:
            return self
        return PluginRegistry(
            plugins=[p for p in self.plugins if p.id not in skip],
            failures=self.failures,
            directory=self.directory,
            enabled=self.enabled,
        )

    @property
    def has_card_hooks(self) -> bool:
        return any(p.process_card is not None for p in self.plugins)

    @property
    def has_pdf_hooks(self) -> bool:
        return any(p.process_pdf is not None for p in self.plugins)

    def apply_card(self, image: Image.Image, ctx: CardContext) -> Image.Image:
        """Run every card hook in order. The image each hook receives is
        RGB; it must hand back an image of the same size (the sheet's
        geometry and the bleed are already fixed by then) — any mode is
        accepted and converted back to RGB."""
        for plugin in self.plugins:
            if plugin.process_card is None:
                continue
            try:
                result = plugin.process_card(image, ctx)
            except Exception as exc:
                raise PluginError(
                    f"Plugin '{plugin.name}' failed in {CARD_HOOK} ({_describe_card(ctx)}): {exc}"
                ) from exc
            if result is None:
                continue
            if not isinstance(result, Image.Image):
                raise PluginError(
                    f"Plugin '{plugin.name}': {CARD_HOOK} must return a PIL image or None, "
                    f"got {type(result).__name__}"
                )
            if result.size != image.size:
                raise PluginError(
                    f"Plugin '{plugin.name}': {CARD_HOOK} changed the image size from "
                    f"{image.size[0]}x{image.size[1]} to {result.size[0]}x{result.size[1]}; "
                    "card hooks must keep the size"
                )
            image = result if result.mode == "RGB" else result.convert("RGB")
        return image

    def apply_pdf(self, data: bytes, ctx: PdfContext) -> bytes:
        for plugin in self.plugins:
            if plugin.process_pdf is None:
                continue
            try:
                result = plugin.process_pdf(data, ctx)
            except Exception as exc:
                raise PluginError(f"Plugin '{plugin.name}' failed in {PDF_HOOK}: {exc}") from exc
            if result is None:
                continue
            if isinstance(result, (bytearray, memoryview)):
                result = bytes(result)
            if not isinstance(result, bytes):
                raise PluginError(
                    f"Plugin '{plugin.name}': {PDF_HOOK} must return bytes or None, "
                    f"got {type(result).__name__}"
                )
            if not result.startswith(b"%PDF"):
                raise PluginError(
                    f"Plugin '{plugin.name}': {PDF_HOOK} returned something that is not a PDF"
                )
            data = result
        return data


def _describe_card(ctx: CardContext) -> str:
    if ctx.is_back_image:
        return f"back image {ctx.source_path.name}"
    parts = [ctx.card_name or ctx.source_path.name]
    if ctx.set_code:
        parts.append(f"{ctx.set_code.upper()} {ctx.collector_number or ''}".strip())
    return ", ".join(parts)


def default_plugins_dir() -> Path:
    """$PROXY_SCALER_PLUGINS_DIR, else `plugins/` beside the database — the
    data directory, which is per-user and persistent in the desktop app
    and `data/` in a source checkout."""
    override = os.environ.get(PLUGINS_DIR_ENV)
    if override:
        return Path(override).expanduser()
    from . import db  # deferred: db pulls in the model registry

    return Path(db.DEFAULT_DB_PATH).parent / "plugins"


def plugins_enabled() -> bool:
    return os.environ.get(PLUGINS_ENABLED_ENV, "").strip().lower() not in {
        "0",
        "off",
        "false",
        "no",
    }


def _plugin_from(obj: Any, *, plugin_id: str, source: str) -> Plugin:
    declared = getattr(obj, "PLUGIN_API", PLUGIN_API_VERSION)
    if declared != PLUGIN_API_VERSION:
        raise ValueError(
            f"written for plugin API {declared!r}, this Proxy Scaler provides {PLUGIN_API_VERSION}"
        )
    card = getattr(obj, CARD_HOOK, None)
    pdf = getattr(obj, PDF_HOOK, None)
    for hook, fn in ((CARD_HOOK, card), (PDF_HOOK, pdf)):
        if fn is not None and not callable(fn):
            raise ValueError(f"{hook} is not callable")
    if card is None and pdf is None:
        raise ValueError(f"defines neither {CARD_HOOK} nor {PDF_HOOK}")
    description = getattr(obj, "DESCRIPTION", None)
    if description is None and isinstance(obj, ModuleType) and obj.__doc__:
        # The docstring's first paragraph, unwrapped — a summary that runs
        # onto a second line must not be cut off mid-sentence.
        description = " ".join(obj.__doc__.strip().split("\n\n")[0].split())
    return Plugin(
        id=plugin_id,
        name=str(getattr(obj, "NAME", None) or plugin_id),
        source=source,
        process_card=card,
        process_pdf=pdf,
        description=description,
    )


def _load_file(path: Path) -> ModuleType:
    # A private, path-derived module name: two plugin files called the same
    # in different directories (or a plugin named like a stdlib module)
    # must not collide in sys.modules.
    module_name = f"proxy_scaler_plugin_{abs(hash(str(path.resolve()))):x}_{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _error_text(exc: BaseException, plugin_file: Path | None = None) -> str:
    """One line for the user: what went wrong and where in their file.
    The full trace goes to the log for whoever is debugging it."""
    if isinstance(exc, SyntaxError):
        # Raised by the import machinery, so the traceback's last frame is
        # importlib's own — the location is on the exception itself.
        where = f" (line {exc.lineno})" if exc.lineno else ""
        return f"SyntaxError: {exc.msg}{where}"
    frames = traceback.extract_tb(exc.__traceback__)
    if plugin_file is not None:
        mine = [f for f in frames if Path(f.filename) == plugin_file]
        frames = mine or []
    where = f" ({Path(frames[-1].filename).name}:{frames[-1].lineno})" if frames else ""
    return f"{type(exc).__name__}: {exc}{where}"


def load_plugins(
    directory: Path | None = None,
    *,
    entry_points: bool | None = None,
) -> PluginRegistry:
    """Discover and import every plugin. Never raises for a bad plugin:
    it lands in `failures` and the rest still load."""
    if not plugins_enabled():
        return PluginRegistry(enabled=False)
    directory = directory if directory is not None else default_plugins_dir()
    registry = PluginRegistry(directory=directory)

    if directory.is_dir():
        for path in sorted(directory.glob("*.py")):
            if path.name.startswith(("_", ".")):
                continue
            try:
                module = _load_file(path)
                registry.plugins.append(_plugin_from(module, plugin_id=path.stem, source=str(path)))
            except BaseException as exc:  # noqa: BLE001 — a plugin's SystemExit too
                if isinstance(exc, KeyboardInterrupt):
                    raise
                log.warning("Plugin %s failed to load", path, exc_info=True)
                registry.failures.append(
                    LoadFailure(name=path.stem, source=str(path), error=_error_text(exc, path))
                )

    if entry_points is None:
        entry_points = _ENTRY_POINTS_DEFAULT
    if entry_points:
        try:
            found = sorted(metadata.entry_points(group=ENTRY_POINT_GROUP), key=lambda e: e.name)
        except Exception:  # noqa: BLE001 — broken metadata must not stop exports
            log.warning("Could not read %s entry points", ENTRY_POINT_GROUP, exc_info=True)
            found = []
        for ep in found:
            source = f"entry point {ep.value}"
            try:
                registry.plugins.append(_plugin_from(ep.load(), plugin_id=ep.name, source=source))
            except BaseException as exc:  # noqa: BLE001
                if isinstance(exc, KeyboardInterrupt):
                    raise
                log.warning("Plugin entry point %s failed to load", ep.name, exc_info=True)
                registry.failures.append(
                    LoadFailure(name=ep.name, source=source, error=_error_text(exc))
                )

    for plugin in registry.plugins:
        log.info(
            "Loaded plugin %s (%s) from %s", plugin.name, ", ".join(plugin.hooks), plugin.source
        )
    return registry


_lock = threading.Lock()
_registry: PluginRegistry | None = None


def get_registry() -> PluginRegistry:
    """The process-wide registry, loaded on first use. Exports run on
    worker threads, hence the lock."""
    global _registry
    with _lock:
        if _registry is None:
            _registry = load_plugins()
        return _registry


def reload_plugins() -> PluginRegistry:
    """Re-scan and re-import, so an edited script takes effect without a
    server restart. An export already running keeps the registry it
    started with."""
    global _registry
    fresh = load_plugins()
    with _lock:
        _registry = fresh
    return fresh


def _reset_for_tests() -> None:
    global _registry
    with _lock:
        _registry = None
