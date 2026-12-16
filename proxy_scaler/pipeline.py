"""Shared decklist → Scryfall → upscale pipeline for CLI and UI."""

from __future__ import annotations

import contextlib
import io
import logging
import re
import shutil
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .db import TaskRow

from .decklist import DeckEntry
from .postprocess import clean_original_png
from .dpi import (
    BACK_SOURCE_MODEL,
    CUSTOM_SOURCE_MODEL,
    DEFAULT_DPI,
    ORIGINAL_DPI,
    ORIGINAL_MODEL,
    bled_target_pixels,
    dpi_at_card_size,
    is_native_custom_dpi,
    native_scale_for_dpi,
    resolve_dpi_targets,
    target_pixels,
)
from .scryfall import (
    DEFAULT_IMAGE_ORIGIN,
    CardFaceImage,
    ScryfallClient,
    ScryfallError,
    download_png,
    expand_faces,
)
from .ncnn_backend import NcnnUpscaler
from .onnx_backend import OnnxUpscaler
from .upscale import (
    Backend,
    ModelRef,
    model_available,
    UpscaleModel,
    Upscaler,
    atomic_save_png,
    atomic_write_bytes,
    cache_device_path,
    cache_path,
    cache_stem,
    effective_tile_size,
    load_or_upscale,
    original_cache_path,
    original_thumb_path,
    parse_model,
    read_cache_device,
    save_cache_png,
)

ProgressCallback = Callable[[str], None]


def _safe_filename_part(text: str) -> str:
    text = text.replace("//", "&")
    text = text.replace("'", "").replace("\u2019", "")
    text = re.sub(r"[^\w\-]+", "_", text, flags=re.UNICODE)
    text = re.sub(r"_+", "_", text).strip("_")
    return text or "card"


def _model_slug(model: ModelRef | str) -> str:
    if isinstance(model, str):
        from . import imported_models

        raw = model.lower().strip()
        if imported_models.is_imported_model_id(raw):
            return raw
    return parse_model(model).value


def output_filename(
    face_name: str,
    set_code: str,
    collector: str,
    face_label: str | None,
    model: ModelRef | str | None = None,
    dpi: int | None = None,
    *,
    lang: str | None = None,
    scryfall_id: str | None = None,
    custom_hash: str | None = None,
    back_hash: str | None = None,
) -> str:
    """Name-SET-COLLECTOR[-lang][-face]-model-dpi[-scryfall_id].png. The
    lang segment is lowercase and only written for non-English printings —
    English output keeps the exact pre-language filename shape, so nothing
    regenerates just because this field appeared (and
    db.parse_output_filename reads a missing segment back as "en" for the
    same reason). The trailing scryfall_id (written for every new file)
    makes a file recoverable into the generated_images registry from its
    name alone — no card-corpus lookup needed; files named before it
    existed are never renamed, so consumers probe both shapes (see
    db._OUTPUT_SUFFIX_RE and the skip-existing check in
    services/generation.py).

    A Custom Image takes a different shape entirely — Name-custom-<sha256>
    [-model-dpi].png — because it has no printing to name. Borrowing
    set/collector for it (say 'CUSTOM'/'000') would be worse than useless:
    pdf_layout.match_quantities matches on exactly that pair, so every
    custom card in a project would collide into one print unit. A Back
    Image is the same shape with a 'back' marker: Name-back-<sha256>[-model-dpi].png."""
    if custom_hash or back_hash:
        marker, digest = ("custom", custom_hash) if custom_hash else ("back", back_hash)
        base = f"{_safe_filename_part(face_name)}-{marker}-{str(digest).lower()}"
        if model is not None:
            base = f"{base}-{_model_slug(model)}"
        if dpi is not None:
            base = f"{base}-{dpi}dpi"
        return f"{base}.png"
    base = (
        f"{_safe_filename_part(face_name)}-"
        f"{set_code.upper()}-"
        f"{_safe_filename_part(collector)}"
    )
    if lang and lang != "en":
        base = f"{base}-{lang.lower()}"
    if face_label:
        base = f"{base}-{face_label}"
    if model is not None:
        base = f"{base}-{_model_slug(model)}"
    if dpi is not None:
        base = f"{base}-{dpi}dpi"
    if scryfall_id:
        base = f"{base}-{scryfall_id.lower()}"
    return f"{base}.png"


@dataclass
class FaceResult:
    """One written face with paths needed for comparison / regenerate."""

    out_path: Path
    original_path: Path
    # Exactly one of scryfall_id / custom_hash identifies the face (db
    # migration 008). For a Custom Image the set_code/collector_number/
    # png_url trio is empty — it has no printing and no upstream URL.
    scryfall_id: str | None
    face_index: int | None
    face_name: str
    card_name: str
    set_code: str
    collector_number: str
    png_url: str
    dpi: int
    model: str = UpscaleModel.ULTRASHARP_V2.value
    face_label: str | None = None
    native_scale: int = 4
    device: str = "unknown"  # "gpu" | "cpu" | "unknown"
    # Scryfall language code of the printing (see scryfall.CardFaceImage).
    # "en" for results predating db migration 005.
    lang: str = "en"
    # ISO-8601 UTC, from generated_images.created_at — when this image
    # was last produced. None for a freshly-built result that hasn't been
    # persisted yet, and for gallery rows predating db migration 002.
    # pdf_layout._pick_dpi_variant treats None as older than any timestamp.
    created_at: str | None = None
    # How many physical faces this card has (see scryfall.CardFaceImage).
    # None for gallery rows predating db migration 003 — pdf_layout.
    # match_quantities treats that the same as "unknown, don't verify".
    total_faces: int | None = None
    # sha256 of a user-uploaded card front (proxy_scaler/customs.py), or
    # of a Back Image (proxy_scaler/backs.py). Exactly one of scryfall_id
    # / custom_hash / back_hash is set (db migrations 008 and 010).
    custom_hash: str | None = None
    back_hash: str | None = None
    # Bleed (mm per side) a Custom Image was declared to carry, so its
    # stored PNG and every variant are bled-box sized rather than trim
    # sized. Not persisted in the registry: it is a property of the
    # stored file, attached at the render boundary from the sidecar
    # (customs.attach_bleed). Always 0.0 for Scryfall faces.
    custom_bleed_mm: float = 0.0

    def __post_init__(self) -> None:
        # "" and None both mean "no Scryfall id" to every reader here, but
        # the database tells them apart: an empty string is NOT NULL, so a
        # custom face carrying one trips the one-identity-per-row CHECK
        # (db migration 008) — and it trips it at the point the registry
        # row is written, which is *after* the entire upscale has run.
        # Normalising once here beats trusting every construction site to
        # remember, given how late and expensive the failure is.
        if not self.scryfall_id:
            self.scryfall_id = None

    @property
    def is_custom(self) -> bool:
        return self.custom_hash is not None

    @property
    def is_back(self) -> bool:
        return self.back_hash is not None

    @property
    def is_upload(self) -> bool:
        """A user-supplied image of either kind: no Scryfall printing, so
        no "regenerate at the preferred DPI" remedy — the print paths
        degrade to the best available rather than blank it."""
        return self.is_custom or self.is_back

    @property
    def identity_key(self) -> str:
        """The string this face is identified by — see customs.identity_key."""
        from proxy_scaler.customs import identity_key

        return identity_key(self.scryfall_id, self.custom_hash, self.back_hash)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["out_path"] = str(self.out_path)
        d["original_path"] = str(self.original_path)
        return d

    @classmethod
    def from_dict(cls, data: dict) -> FaceResult:
        # Back-compat: older sessions stored `scale` (2/4) instead of `dpi`
        if "dpi" in data:
            dpi = int(data["dpi"])
        elif "scale" in data:
            dpi = 600 if int(data["scale"]) == 2 else 1200
        else:
            dpi = DEFAULT_DPI
        device = str(data.get("device") or "unknown").lower()
        if device not in ("gpu", "cpu", "unknown"):
            device = "unknown"
        return cls(
            out_path=Path(data["out_path"]),
            original_path=Path(data["original_path"]),
            scryfall_id=data["scryfall_id"],
            face_index=data["face_index"],
            face_name=data["face_name"],
            card_name=data["card_name"],
            set_code=data["set_code"],
            collector_number=data["collector_number"],
            png_url=data["png_url"],
            dpi=dpi,
            model=data.get("model", UpscaleModel.ULTRASHARP_V2.value),
            face_label=data.get("face_label"),
            native_scale=int(data.get("native_scale", data.get("scale", 4))),
            device=device,
            created_at=data.get("created_at"),
            total_faces=data.get("total_faces"),
            lang=data.get("lang") or "en",
            custom_hash=data.get("custom_hash"),
            back_hash=data.get("back_hash"),
            custom_bleed_mm=float(data.get("custom_bleed_mm") or 0.0),
        )


def face_group_key(item: FaceResult) -> str:
    """Stable identity for grouping/tracking one card face across DPIs and
    models. Prefers set_code+collector_number — a stable physical-printing
    key — over scryfall_id. Items reconstructed from disk
    (db.py::scan_gallery_from_output) never have a real scryfall_id, so
    keying on it first would silently split a freshly-generated variant and
    a disk-recovered variant of the exact same card into two separate
    groups — and, via pdf_layout.py's match_quantities(), into two
    duplicate physical print slots for the same card.

    A Custom Image is checked first and keyed on its content hash. It has
    no set_code/collector_number at all, so it would otherwise fall to the
    scryfall_id branch, find None there, and every custom card in the
    project would share the "unknown" key — collapsing them into a single
    face group and printing one image in place of all of them.
    """
    if item.custom_hash:
        identity = f"custom:{item.custom_hash}"
    elif item.back_hash:
        identity = f"back:{item.back_hash}"
    elif item.set_code and item.collector_number:
        # Language is part of the printing identity (Italian and English
        # rows of one set/collector are different cards); absent lang
        # normalizes to "en" so pre-language rows keep matching.
        identity = (
            f"{item.set_code.lower()}/{item.collector_number}/"
            f"{(item.lang or 'en').lower()}"
        )
    else:
        identity = item.scryfall_id or "unknown"
    return f"{identity}:{item.face_index}:{item.face_label}"


def group_by_face(items: list[FaceResult]) -> list[tuple[str, list[FaceResult]]]:
    """Group results by card face (same printing/face) for multi-DPI/model rows."""
    groups: dict[str, list[FaceResult]] = defaultdict(list)
    order: list[str] = []
    for item in items:
        key = face_group_key(item)
        if key not in groups:
            order.append(key)
        groups[key].append(item)
    result: list[tuple[str, list[FaceResult]]] = []
    for key in order:
        face_items = sorted(groups[key], key=lambda x: (x.dpi, x.model))
        result.append((key, face_items))
    return result


FaceDoneCallback = Callable[[FaceResult], None]


@dataclass
class PipelineResult:
    wrote: list[FaceResult] = field(default_factory=list)
    skipped: int = 0
    failed: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def is_custom_source_copy(path: Path) -> bool:
    """Whether `path` is a Custom Image's registered source copy (or its
    thumbnail) in the cache: originals/custom_<hash>_<face>.png, as
    original_cache_path/cache_stem name it.

    That copy is the user's own upload, not anything generated or
    downloaded — process_custom_source_task makes it straight from the
    customs/ store. Wiping it with the rest of the cache deleted nothing
    worth deleting: the card merely dropped to "not registered" until the
    next registerCustomCards() (PDF tab, export) copied it back. So "delete
    all generated images & cache" keeps it, along with its custom_source
    registry row (db.prune_registry_under_dir keep_custom_sources). A
    custom's *upscaled* variants live in output/ and are wiped as usual.
    A Back Image's registered copy (originals/back_<hash>_single.png,
    made by process_back_source_task) is kept for the same reason."""
    return path.parent.name == "originals" and path.name.startswith(("custom_", "back_"))


def _empty_dir(path: Path, keep: Callable[[Path], bool] | None) -> int:
    """Delete everything under `path` except what `keep` claims, leaving
    `path` itself. Subdirectories left empty are removed; ones still
    holding a kept file stay. Returns the number of files kept."""
    kept = 0
    for child in path.iterdir():
        if keep is not None and keep(child):
            kept += 1
        elif child.is_dir() and not child.is_symlink():
            if keep is None:
                shutil.rmtree(child)
                continue
            inner = _empty_dir(child, keep)
            if inner:
                kept += inner
            else:
                child.rmdir()
        else:
            child.unlink()
    return kept


def clear_generated_data(
    *dirs: Path,
    keep: Callable[[Path], bool] | None = None,
) -> list[str]:
    """Delete the contents of generated output/cache directories, keeping
    the directories themselves — and any file `keep` returns True for (see
    is_custom_source_copy). Returns human-readable notes.

    The roots must stay alive: they sit inside the repo, and uvicorn's
    --reload stat-watcher rglobs the reload dir every second — a watched
    directory disappearing mid-scan raises FileNotFoundError and takes the
    whole dev server down."""
    notes: list[str] = []
    for path in dirs:
        path = Path(path)
        if not path.exists():
            notes.append(f"skipped missing: {path}")
            continue
        kept = _empty_dir(path, keep)
        notes.append(f"cleared: {path}" + (" (uploaded custom images kept)" if kept else ""))
    return notes


def _save_original(
    png_bytes: bytes,
    cache_dir: Path,
    scryfall_id: str | None,
    face_index: int | None,
    *,
    overwrite: bool = False,
    custom_hash: str | None = None,
    back_hash: str | None = None,
) -> Path:
    path = original_cache_path(
        cache_dir, scryfall_id, face_index, custom_hash=custom_hash, back_hash=back_hash
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    if overwrite or not path.exists():
        # Atomic: the prefetch thread and the main thread can race on the
        # same face; both write complete bytes and the last rename wins.
        atomic_write_bytes(path, png_bytes)
    return path


def _download_clean_png(
    url: str,
    *,
    session=None,
    origin: str = DEFAULT_IMAGE_ORIGIN,
    describe: str = "",
    log: Callable[[str], None] | None = None,
) -> bytes:
    """download_png + postprocess.clean_original_png: the one boundary
    where fresh Scryfall bytes enter the pipeline. Cleaning must live here
    rather than in _save_original because _regenerate_face_from_card and
    process_entries keep the returned bytes and feed them straight to
    load_or_upscale — the saved original and the upscaler input have to be
    the same cleaned bytes. Cache-hit reads never pass through, so
    already-cached originals are left as-is ("new downloads only"; Re-Fetch
    is the upgrade path). Calls the module-level download_png so test
    monkeypatches still intercept."""
    raw = download_png(url, session=session, origin=origin)
    cleaned = clean_original_png(raw)
    if cleaned.applied:
        msg = f"cleanup[{','.join(cleaned.applied)}]: {describe or url}"
        print(msg, flush=True)
        if log is not None:
            log(msg)
    return cleaned.png_bytes


def _read_custom_png(custom_hash: str, *, describe: str = "") -> bytes:
    """The uploaded bytes for a Custom Image, from the server's synced
    cache (proxy_scaler/customs.py).

    Deliberately does NOT run clean_original_png. Those fixups target
    specific defects in Scryfall's own PNG renders — a black bottom row,
    black RGB hiding under transparent corners — and inferring them from
    arbitrary user art would corrupt legitimate images that happen to have
    a dark edge. The uploaded file is already normalised and cropped to
    card aspect (or to the bled aspect it was declared with — see
    customs.read_bleed_mm) at the point it was stored, which is the only
    conditioning a custom front gets.
    """
    from proxy_scaler import customs

    path = customs.original_path(custom_hash)
    if not path.is_file():
        raise FileNotFoundError(
            f"Custom image {custom_hash[:12]}… is not on this server"
            f"{f' ({describe})' if describe else ''}. The client uploads it "
            "on demand; re-run the generate or export that needed it."
        )
    return path.read_bytes()


def _read_back_png(back_hash: str, *, describe: str = "") -> bytes:
    """The synced bytes of a Back Image (proxy_scaler/backs.py). No
    clean_original_png, for the same reason as _read_custom_png; and no
    card-aspect crop either — a back is stored exactly as uploaded and
    cover-fitted at render time, so its upscale is too."""
    from proxy_scaler import backs

    path = backs.original_path(back_hash)
    if not path.is_file():
        raise FileNotFoundError(
            f"Back image {back_hash[:12]}… is not on this server"
            f"{f' ({describe})' if describe else ''}. The client uploads it "
            "on demand; re-run the upscale that needed it."
        )
    return path.read_bytes()


def _load_source_png(
    face: CardFaceImage,
    *,
    session=None,
    origin: str = DEFAULT_IMAGE_ORIGIN,
    describe: str = "",
    log: Callable[[str], None] | None = None,
) -> bytes:
    """Source bytes for one face, whichever kind it is: a Scryfall download
    or a Custom/Back Image already synced to this server."""
    if face.is_custom:
        return _read_custom_png(face.custom_hash, describe=describe)
    if face.is_back:
        return _read_back_png(face.back_hash, describe=describe)
    return _download_clean_png(
        face.png_url, session=session, origin=origin, describe=describe, log=log
    )


_THUMB_MAX_DIM = 220  # px, longest side — does most of the size-reduction work
_THUMB_TARGET_BYTES = 50_000
_THUMB_QUALITY_STEPS = (85, 70, 55, 40)  # last is the floor, always accepted


def _generate_original_thumbnail(original_path: Path, thumb_path: Path) -> None:
    """Small JPEG preview thumbnail from a cached original PNG, for the PDF
    layout preview grid (pdf.py::preview_page) — not print-quality.

    Corner-flattened the same way build_pdf() flattens its full-size
    images, and in the same order (BEFORE resizing — resizing while the
    corners are still transparent lets LANCZOS blend transparent RGB into
    the opaque body at the boundary, baking in a smear). The preview grid
    composites these thumbnails edge-to-edge against their neighbours, so
    without this the raw rounded-corner transparency flattens to a white
    notch at every corner, visible as a light cross at each 4-card
    junction — this used to be skipped on the theory that the tile was
    shown standalone, but preview_page() is its only caller and it never
    is. Deferred import: pdf_layout imports this module, so importing it
    back at module scope here would be circular."""
    from .pdf_layout import flatten_corner_alpha

    with Image.open(original_path) as raw:
        img = flatten_corner_alpha(raw.convert("RGBA"))
        w, h = img.size
        scale = _THUMB_MAX_DIM / max(w, h)
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[3])

    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    for quality in _THUMB_QUALITY_STEPS:
        buf = io.BytesIO()
        bg.save(buf, format="JPEG", quality=quality)
        data = buf.getvalue()
        if len(data) <= _THUMB_TARGET_BYTES or quality == _THUMB_QUALITY_STEPS[-1]:
            # Atomic: the worker's prefetch thread can regenerate the same
            # thumbnail the main thread is generating.
            atomic_write_bytes(thumb_path, data)
            return


def ensure_original_thumbnail(original_path: Path) -> Path | None:
    """Self-healing: return the thumbnail path for `original_path`,
    generating it on demand if missing — covers both a fresh download (see
    the eager call in _regenerate_face_from_card below) and an original
    that predates this feature or was cached via the skip_existing fast
    path in services/generation.py (which stores original_path without
    ever touching the file). Returns None if `original_path` itself isn't
    on disk — mirrors gallery.py's _resolve_existing tolerant-missing-file
    idiom; the caller treats this as a missing/blank slot, not a crash."""
    if not original_path.is_file():
        return None
    thumb_path = original_thumb_path(original_path)
    if not thumb_path.is_file():
        try:
            _generate_original_thumbnail(original_path, thumb_path)
        except Exception as exc:  # noqa: BLE001 — best-effort, never break real generation
            print(f"Failed to generate thumbnail for {original_path}: {exc}", file=sys.stderr)
            return None
    return thumb_path


def _resize_to_size(image: Image.Image, target: tuple[int, int]) -> Image.Image:
    if image.size == target:
        return image
    return image.resize(target, Image.Resampling.LANCZOS)


def _resize_to_dpi(image: Image.Image, dpi: int) -> Image.Image:
    return _resize_to_size(image, target_pixels(dpi))


def custom_bleed_mm(custom_hash: str | None) -> float:
    """The declared bleed of a Custom Image on this server, 0.0 for
    anything else. Local import: customs.py is a storage module and
    pipeline is the heavyweight."""
    if not custom_hash:
        return 0.0
    from proxy_scaler import customs

    return customs.read_bleed_mm(custom_hash)


# How far a native custom upscale may sit from its recorded DPI's exact
# box and still be kept as the model produced it. The recorded DPI is the
# upload's measured DPI rounded to a whole number, times 4, so the file
# and the box differ by that rounding (under 1% for any upload above
# 50 DPI) — and a Lanczos pass over ~50 Mpx to remove it would only
# soften the result. The renderers size every face from its own pixels,
# exactly as they already do for an un-upscaled custom_source row.
_NATIVE_KEEP_TOLERANCE = 0.01


def _variant_image(
    raw: Image.Image, *, face: CardFaceImage, dpi: int, bleed_mm: float
) -> Image.Image:
    """The image a DPI variant stores: `raw` resampled to the exact
    (bled) box for `dpi` — except a Custom Image's native 4x variant
    (dpi.is_native_custom_dpi), which keeps the model's own pixels when
    they already sit within _NATIVE_KEEP_TOLERANCE of that box. One capped
    at dpi.NATIVE_MAX_DPI is well outside it, and is resampled down."""
    if face.is_back:
        # A back is stored uncropped and cover-fitted at render time, so
        # its variant keeps its own aspect: scaled so that its long edge
        # spans the card's 88 mm at `dpi` (the same bleed-agnostic measure
        # backs.source_dpi records), never forced into the card box.
        have = dpi_at_card_size(*raw.size)
        if is_native_custom_dpi(dpi) and abs(have - dpi) <= max(1.0, dpi * _NATIVE_KEEP_TOLERANCE):
            return raw
        factor = dpi / have
        return _resize_to_size(
            raw, (max(1, round(raw.width * factor)), max(1, round(raw.height * factor)))
        )
    target = bled_target_pixels(dpi, bleed_mm)
    if face.is_custom and is_native_custom_dpi(dpi):
        close = all(
            abs(have - want) <= max(2, want * _NATIVE_KEEP_TOLERANCE)
            for have, want in zip(raw.size, target)
        )
        if close:
            return raw
    return _resize_to_size(raw, target)


def _write_dpi_variant(
    *,
    face: CardFaceImage,
    raw: Image.Image,
    original_path: Path,
    output_dir: Path,
    model_id: ModelRef,
    dpi: int,
    native_scale: int,
    device: str = "unknown",
    bleed_mm: float = 0.0,
) -> FaceResult:
    out_name = output_filename(
        face.face_name,
        face.set_code,
        face.collector_number,
        face.face_label,
        model_id,
        dpi,
        lang=face.lang,
        scryfall_id=face.scryfall_id,
        custom_hash=face.custom_hash,
        back_hash=face.back_hash,
    )
    out_path = output_dir / out_name
    output_dir.mkdir(parents=True, exist_ok=True)
    # Deliberately no corner-flatten/bleed here. The generated PNG is a
    # faithful upscale of the source art and keeps its transparent rounded
    # corners; flattening them to opaque is a *printing* concern (physical
    # proxies print a full rectangle and get punched round afterwards) and
    # belongs only in the PDF pipelines, which apply it per export via
    # pdf_layout.flatten_corner_alpha/add_bleed. Doing it here once baked
    # a visible replicated-pixel smear into every corner of the saved file
    # -- irreversible, and wrong for anyone downloading the PNG directly.
    # A Custom Image declared to carry bleed was stored (and upscaled) at
    # the bled aspect, so its variant is the bled box at this DPI — the
    # renderer trims that to the project's bleed later. Everything else is
    # exactly trim-sized.
    sized = _variant_image(raw, face=face, dpi=dpi, bleed_mm=bleed_mm)
    atomic_save_png(sized, out_path)
    return FaceResult(
        out_path=out_path,
        original_path=original_path,
        scryfall_id=face.scryfall_id,
        face_index=face.face_index,
        face_name=face.face_name,
        card_name=face.card_name,
        set_code=face.set_code,
        collector_number=face.collector_number,
        png_url=face.png_url,
        dpi=dpi,
        model=model_id.value,
        face_label=face.face_label,
        total_faces=face.total_faces,
        native_scale=native_scale,
        device=device,
        lang=face.lang,
        custom_hash=face.custom_hash,
        back_hash=face.back_hash,
        custom_bleed_mm=bleed_mm,
    )


def _phase(timings: object | None, name: str):
    """Enter a phase on a duck-typed timing_db.TimingCollector, or no-op.

    Kept duck-typed so this module never imports timing_db (which imports
    db, which imports upscale — a cycle otherwise)."""
    if timings is not None:
        return timings.phase(name)
    return contextlib.nullcontext()


def _upscalers_for_targets(
    model_id: ModelRef,
    dpi_targets: list[int],
    weights_dir: Path,
    tile_size: int = 0,
    timings: object | None = None,
    on_cpu_fallback: object | None = None,
) -> dict[int, Upscaler]:
    """Build unique Upscaler/NcnnUpscaler instances keyed by native scale.

    tile_size is the raw client value (0 = "auto") — resolved here via
    effective_tile_size() rather than passed straight through, so a
    memory-hungry model (UltraSharpV2, IllustrationJaNai) still gets
    tiled by default even when nothing explicit was set. This is the one
    choke point every generation path (process_entries,
    _regenerate_face_from_card/process_task, regenerate_face_multi) funnels
    through, so resolving it here covers all of them."""
    needed = {native_scale_for_dpi(d, model_id) for d in dpi_targets}
    tile = effective_tile_size(model_id, tile_size)
    # Backend dispatch lives here, on the model's own data, so the rest of
    # the pipeline never learns which runtime ran. Both names stay
    # module-level attributes (tests monkeypatch pipeline.Upscaler).
    if not model_available(model_id):
        # A project saved on Linux/Windows opened against a macOS server:
        # ONNX Runtime has no macOS package, so these models don't exist here.
        raise ValueError(
            f"{model_id.value} isn't available in this build (its runtime isn't "
            "packaged for this platform) — pick another model"
        )
    factory = {
        Backend.TORCH: Upscaler,
        Backend.NCNN: NcnnUpscaler,
        Backend.ONNX: OnnxUpscaler,
    }[model_id.backend]
    log.debug(
        "upscalers for %s: backend=%s scales=%s tile=%s (setting %s) dpi=%s",
        model_id.value,
        model_id.backend.value,
        sorted(needed),
        tile,
        tile_size,
        dpi_targets,
    )
    return {
        scale: factory(
            model=model_id,
            scale=scale,
            weights_dir=weights_dir,
            tile=tile,
            timings=timings,
            tile_auto=tile_size == 0,
            on_cpu_fallback=on_cpu_fallback,
        )
        for scale in sorted(needed)
    }


def _regenerate_face_from_card(
    face: CardFaceImage,
    *,
    dpi_targets: list[int],
    output_dir: Path,
    cache_dir: Path,
    weights_dir: Path,
    model_id: ModelRef,
    tile_size: int = 0,
    known_original_path: Path | None = None,
    on_progress: ProgressCallback | None = None,
    timings: object | None = None,
    defer_finish: bool = False,
    force: bool = True,
    on_cpu_fallback: object | None = None,
    image_origin: str = DEFAULT_IMAGE_ORIGIN,
    on_original: Callable[[Path], None] | None = None,
) -> list[FaceResult] | Callable[[], list[FaceResult]]:
    """Shared core of regenerate_face_multi()/process_task(): given an
    already-resolved CardFaceImage (no Scryfall call needed here — the
    caller already has scryfall_id/png_url/etc.), reuse a cached original
    if present (downloading via png_url only if not), then force-upscale
    at each requested DPI, sharing one upscale pass per distinct native
    scale — e.g. 800 and 1200 DPI both resolving to native x4 only run the
    model once.

    `known_original_path`, when given (regenerate_face_multi's caller
    already has a FaceResult with its own recorded original_path), is
    checked first; the canonical cache_dir-derived location is always
    checked as a fallback (the only option process_task has, since a task
    row has no prior FaceResult to carry a known path).

    `defer_finish=True` (worker only, via process_task) returns after the
    GPU work with a zero-arg closure that performs the remaining disk
    writes — upscale-cache PNGs + sidecars, then the final DPI variants —
    and returns the results. Call it exactly once, from any one thread;
    after the handoff only that thread may touch the in-memory images.

    `on_original`, when given, is called with the cached original's path
    the moment it is on disk (downloaded or already cached), before any
    upscaling — for a Scryfall face only; an uploaded image's source is
    registered at enqueue time. The worker records it as the face's
    download-only original right away, so a client sees the original
    arrive while the upscale is still running, as it would for a
    Download."""
    if not dpi_targets:
        return (lambda: []) if defer_finish else []

    def log(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    upscalers = _upscalers_for_targets(
        model_id,
        dpi_targets,
        Path(weights_dir),
        tile_size,
        timings=timings,
        on_cpu_fallback=on_cpu_fallback,
    )

    canonical_original = original_cache_path(
        cache_dir,
        face.scryfall_id,
        face.face_index,
        custom_hash=face.custom_hash,
        back_hash=face.back_hash,
    )
    cached_original = next(
        (
            p
            for p in (known_original_path, canonical_original)
            if p is not None and p.is_file()
        ),
        None,
    )
    if cached_original is not None:
        png_bytes = cached_original.read_bytes()
        dpi_label = ",".join(str(d) for d in sorted(set(dpi_targets)))
        log(
            f"Regenerating {dpi_label} DPI with {model_id.value} "
            f"from {cached_original.name}"
        )
    else:
        log(
            f"Reading uploaded image {(face.custom_hash or face.back_hash)[:12]}…"
            if face.is_upload
            else f"Downloading {face.png_url}"
        )
        with _phase(timings, "download"):
            png_bytes = _load_source_png(
                face,
                origin=image_origin,
                describe=f"{face.card_name} ({face.scryfall_id})",
                log=log,
            )

    original_path = _save_original(
        png_bytes,
        cache_dir,
        face.scryfall_id,
        face.face_index,
        custom_hash=face.custom_hash,
        back_hash=face.back_hash,
    )
    ensure_original_thumbnail(original_path)  # best-effort; fails soft internally
    if on_original is not None and not face.is_upload:
        on_original(original_path)

    targets = sorted(set(dpi_targets))
    scale_for = {d: native_scale_for_dpi(d, model_id) for d in targets}
    raw_by_scale: dict[int, Image.Image] = {}
    device_by_scale: dict[int, str] = {}
    hit_by_scale: dict[int, bool] = {}
    for native in sorted(set(scale_for.values())):
        upscaled = load_or_upscale(
            png_bytes=png_bytes,
            upscaler=upscalers[native],
            cache_dir=cache_dir,
            scryfall_id=face.scryfall_id,
            face_index=face.face_index,
            custom_hash=face.custom_hash,
            back_hash=face.back_hash,
            force=force,
            timings=timings,
            defer_cache_write=True,
        )
        raw_by_scale[native] = upscaled.image
        device_by_scale[native] = upscaled.device
        hit_by_scale[native] = getattr(upscaled, "from_cache", False)
        if timings is not None:
            timings.set_device(upscaled.device)
            timings.set_dtype(getattr(upscaled, "dtype", None))
            timings.set_effective_tile(getattr(upscalers[native], "tile", None))

    def finish() -> list[FaceResult]:
        # Cache PNGs first (mirrors the old interleaved order per scale),
        # then the user-facing DPI variants. All writes are atomic. A scale
        # served FROM the cache skips the write-back — the file it would
        # write is the file it just read.
        for native in sorted(raw_by_scale):
            if hit_by_scale.get(native):
                continue
            with _phase(timings, "encode"):
                save_cache_png(
                    raw_by_scale[native],
                    cache_path(
                        cache_dir,
                        face.scryfall_id,
                        face.face_index,
                        native,
                        model_id,
                        custom_hash=face.custom_hash,
                        back_hash=face.back_hash,
                    ),
                    device_by_scale[native],
                )
        results: list[FaceResult] = []
        declared_bleed = custom_bleed_mm(face.custom_hash)
        for target_dpi in targets:
            native = scale_for[target_dpi]
            with _phase(timings, "encode"):
                result = _write_dpi_variant(
                    face=face,
                    raw=raw_by_scale[native],
                    original_path=original_path,
                    output_dir=output_dir,
                    model_id=model_id,
                    dpi=target_dpi,
                    bleed_mm=declared_bleed,
                    native_scale=native,
                    device=device_by_scale[native],
                )
            log(f"  regenerated {result.out_path} ({result.out_path.stat().st_size} bytes)")
            results.append(result)
        return results

    if defer_finish:
        return finish
    return finish()


def regenerate_face_multi(
    item: FaceResult,
    *,
    dpi_targets: list[int],
    output_dir: Path | None = None,
    cache_dir: Path = Path("imgcache"),
    weights_dir: Path = Path("weights"),
    model: ModelRef | str | None = None,
    tile_size: int = 0,
    on_progress: ProgressCallback | None = None,
) -> list[FaceResult]:
    """Force re-upscale one face at multiple target DPIs (bypasses upscale
    cache), reusing a single upscale pass per distinct native scale — e.g.
    800 and 1200 DPI both resolving to native x4 only run the model once."""
    model_id = parse_model(model) if model is not None else parse_model(item.model)
    output_dir = output_dir or item.out_path.parent
    face = CardFaceImage(
        scryfall_id=item.scryfall_id or "",
        card_name=item.card_name,
        face_name=item.face_name,
        set_code=item.set_code,
        collector_number=item.collector_number,
        png_url=item.png_url,
        face_index=item.face_index,
        total_faces=item.total_faces,
        lang=item.lang,
        custom_hash=item.custom_hash,
    )
    return _regenerate_face_from_card(
        face,
        dpi_targets=dpi_targets,
        output_dir=output_dir,
        cache_dir=cache_dir,
        weights_dir=weights_dir,
        model_id=model_id,
        tile_size=tile_size,
        known_original_path=item.original_path,
        on_progress=on_progress,
    )


def process_download_task(
    task: TaskRow,
    *,
    on_progress: ProgressCallback | None = None,
    timings: object | None = None,
) -> FaceResult:
    """Process one download task (model == ORIGINAL_MODEL): fetch the
    Scryfall original and cache it, no upscaling. Always overwrites the
    cached original — skip-existing economy lives at enqueue time (see
    services/generation.py::enqueue_download_entries), which is what makes
    Re-Fetch just "enqueue a download task" with no delete-then-download
    race against _save_original's default write-if-missing behavior. The
    resulting FaceResult points out_path at the original itself, so the
    gallery row's out_path and original_path coincide."""
    if on_progress:
        on_progress(f"Downloading original for {task.face_name}…")
    with _phase(timings, "download"):
        png_bytes = _download_clean_png(
            task.png_url,
            origin=task.image_origin,
            describe=f"{task.face_name} ({task.scryfall_id})",
            log=on_progress,
        )
    with _phase(timings, "encode"):
        original_path = _save_original(
            png_bytes,
            Path(task.cache_dir),
            task.scryfall_id,
            task.face_index,
            overwrite=True,
        )
        # The thumbnail is derived from the original, so a re-fetch must
        # invalidate it — delete before the ensure call regenerates it.
        thumb = original_thumb_path(original_path)
        thumb.unlink(missing_ok=True)
        ensure_original_thumbnail(original_path)
        # The x4 upscale cache is likewise derived from the original, and
        # first-generation tasks (force=False) trust it — so a re-fetch
        # must invalidate every model/scale variant for this face, or a
        # later generation would upscale the OLD art.
        invalidate_upscale_cache(Path(task.cache_dir), task.scryfall_id, task.face_index)
    return original_face_result(task, original_path)


def original_face_result(task: TaskRow, original_path: Path) -> FaceResult:
    """The download-only original's FaceResult for a Scryfall task's face:
    out_path and original_path are both the cached original, at
    (ORIGINAL_DPI, ORIGINAL_MODEL). What a download task produces, and what
    the worker registers when an upscale task puts the same file on disk
    (process_task's on_original)."""
    return FaceResult(
        out_path=original_path,
        original_path=original_path,
        scryfall_id=task.scryfall_id,
        face_index=task.face_index,
        face_name=task.face_name,
        card_name=task.card_name,
        set_code=task.set_code,
        collector_number=task.collector_number,
        png_url=task.png_url,
        dpi=ORIGINAL_DPI,
        model=ORIGINAL_MODEL,
        face_label=task.face_label,
        native_scale=1,
        total_faces=task.total_faces,
        lang=task.lang,
    )


def invalidate_upscale_cache(
    cache_dir: Path,
    scryfall_id: str | None,
    face_index: int | None,
    *,
    custom_hash: str | None = None,
    back_hash: str | None = None,
) -> None:
    """Drop every cached model/scale upscale of one face. Enumerating the
    enum beats globbing: filenames are deterministic and this can never
    touch another face's files. Also removes any imported-model caches
    matching `<stem>_<face_part>_imported_*`."""
    for cached_model in UpscaleModel:
        for scale in cached_model.supported_scales:
            stale = cache_path(
                cache_dir,
                scryfall_id,
                face_index,
                scale,
                cached_model,
                custom_hash=custom_hash,
                back_hash=back_hash,
            )
            stale.unlink(missing_ok=True)
            cache_device_path(stale).unlink(missing_ok=True)
    if cache_dir.is_dir():
        face_part = "single" if face_index is None else f"face{face_index}"
        stem = cache_stem(scryfall_id, custom_hash, back_hash)
        for stale in cache_dir.glob(f"{stem}_{face_part}_imported_*.png"):
            stale.unlink(missing_ok=True)
            cache_device_path(stale).unlink(missing_ok=True)


def invalidate_custom_derivatives(
    custom_hash: str,
    *,
    db_path: Path | str | None = None,
    default_cache_dir: Path | str | None = None,
) -> int:
    """Everything this server derived from one Custom Image's stored PNG
    is now wrong (its declared bleed changed, so the PNG was re-cropped):
    delete the registry rows and finished tasks, the upscaled outputs
    they name, the cached original and its thumbnail, and the upscale
    cache — in every cache dir a row points at, plus `default_cache_dir`
    for a hash that was cached but never registered. Returns the number
    of registry rows removed. The stored PNG itself is left alone; it is
    the new source."""
    from proxy_scaler import db

    rows = db.delete_custom_records(custom_hash, db_path=db_path)
    cache_dirs: set[Path] = set()
    if default_cache_dir is not None:
        cache_dirs.add(Path(default_cache_dir))
    for row in rows:
        out_path = Path(row["out_path"])
        original = Path(row["original_path"])
        if out_path != original:
            out_path.unlink(missing_ok=True)
        # originals live at <cache_dir>/originals/<stem>.png
        if original.parent.name == "originals":
            cache_dirs.add(original.parent.parent)
    for cache_dir in cache_dirs:
        for face_index in {row["face_index"] for row in rows} | {None}:
            original = original_cache_path(cache_dir, None, face_index, custom_hash=custom_hash)
            original_thumb_path(original).unlink(missing_ok=True)
            original.unlink(missing_ok=True)
            invalidate_upscale_cache(cache_dir, None, face_index, custom_hash=custom_hash)
    return len(rows)


def invalidate_back_derivatives(
    back_hash: str,
    *,
    db_path: Path | str | None = None,
    default_cache_dir: Path | str | None = None,
) -> int:
    """invalidate_custom_derivatives for a Back Image: its registry rows,
    finished tasks, upscaled outputs, cached copy and x4 cache — called
    when the back is deleted from this server, since everything derived
    from bytes that are no longer here is unreachable anyway. Returns the
    number of registry rows removed."""
    from proxy_scaler import db

    rows = db.delete_back_records(back_hash, db_path=db_path)
    cache_dirs: set[Path] = set()
    if default_cache_dir is not None:
        cache_dirs.add(Path(default_cache_dir))
    for row in rows:
        out_path = Path(row["out_path"])
        original = Path(row["original_path"])
        if out_path != original:
            out_path.unlink(missing_ok=True)
        if original.parent.name == "originals":
            cache_dirs.add(original.parent.parent)
    for cache_dir in cache_dirs:
        original = original_cache_path(cache_dir, None, None, back_hash=back_hash)
        original_thumb_path(original).unlink(missing_ok=True)
        original.unlink(missing_ok=True)
        invalidate_upscale_cache(cache_dir, None, None, back_hash=back_hash)
    return len(rows)


def _measured_source_dpi(task: TaskRow, *, customs_dpi: bool) -> int:
    """The DPI a source-registration row should record: the task's own
    unless the stored file measures differently now (re-cropped after the
    task was enqueued — see process_custom_source_task)."""
    from proxy_scaler import backs, customs

    measured = (
        customs.source_dpi(task.custom_hash) if customs_dpi else backs.source_dpi(task.back_hash)
    )
    if measured is None or round(measured) == task.dpi:
        return task.dpi
    print(
        f"  source for {task.face_name} measures {round(measured)} DPI now, not the "
        f"{task.dpi} it was queued at (re-cropped since); registering at {round(measured)}"
    )
    return round(measured)


def process_back_source_task(
    task: TaskRow,
    *,
    on_progress: ProgressCallback | None = None,
    timings: object | None = None,
) -> FaceResult:
    """process_custom_source_task for a Back Image (model ==
    BACK_SOURCE_MODEL): copy the synced original into the cache as the
    back's registered source, so the Backs tab shows it and
    backs.resolve_print_source can rank it against the back's upscales.
    The recorded dpi is the row's, measured at enqueue (bleed-agnostic —
    see backs.source_dpi), re-measured on completion for the same reason
    process_custom_source_task gives."""
    if on_progress:
        on_progress(f"Registering back image for {task.face_name}…")
    png_bytes = _read_back_png(task.back_hash, describe=task.face_name)
    dpi = _measured_source_dpi(task, customs_dpi=False)
    with _phase(timings, "encode"):
        original_path = _save_original(
            png_bytes,
            Path(task.cache_dir),
            None,
            task.face_index,
            overwrite=True,
            back_hash=task.back_hash,
        )
        thumb = original_thumb_path(original_path)
        thumb.unlink(missing_ok=True)
        ensure_original_thumbnail(original_path)
    return FaceResult(
        out_path=original_path,
        original_path=original_path,
        scryfall_id=None,
        back_hash=task.back_hash,
        face_index=task.face_index,
        face_name=task.face_name,
        card_name=task.card_name,
        set_code="",
        collector_number="",
        png_url="",
        dpi=dpi,
        model=BACK_SOURCE_MODEL,
        face_label=task.face_label,
        native_scale=1,
        total_faces=task.total_faces,
        lang=task.lang,
    )


def process_custom_source_task(
    task: TaskRow,
    *,
    on_progress: ProgressCallback | None = None,
    timings: object | None = None,
) -> FaceResult:
    """Process one custom-source task (model == CUSTOM_SOURCE_MODEL):
    register the user's uploaded image as printable, no upscaling.

    The counterpart of process_download_task for Custom Images, and the
    same shape — out_path is the cached original itself, so the registry
    row's out_path and original_path coincide. It differs in having no
    network step (the client already synced the bytes) and in NOT
    invalidating the x4 upscale cache: a download can replace a face's
    source art, but a Custom Image's bytes are its identity, so anything
    cached under this hash was derived from exactly these bytes and stays
    valid.

    The recorded dpi is the image's true resolution at card size, not a
    fixed sentinel like ORIGINAL_DPI — a custom upload is whatever the user
    had, and the PDF tab ranks it against upscaled variants on that number.
    Enqueueing measured it to build this task's variant key (see
    services/generation._custom_source_dpi), and normally the row records
    that same number. The one exception is a file re-cropped between
    enqueue and now (its declared bleed changed, so the store rewrote it):
    the row then records what the copy actually measures, because a
    source row whose DPI describes a file that no longer exists is worse
    than a task whose key drifted — it prints wrong and shows as a second
    "Source" badge. The invalidation that re-crops also cancels pending
    registrations (db.delete_custom_records), so this only ever catches
    a task that was already running.
    """
    if on_progress:
        on_progress(f"Registering uploaded image for {task.face_name}…")
    png_bytes = _read_custom_png(task.custom_hash, describe=task.face_name)
    dpi = _measured_source_dpi(task, customs_dpi=True)
    with _phase(timings, "encode"):
        original_path = _save_original(
            png_bytes,
            Path(task.cache_dir),
            None,
            task.face_index,
            overwrite=True,
            custom_hash=task.custom_hash,
            back_hash=task.back_hash,
        )
        thumb = original_thumb_path(original_path)
        thumb.unlink(missing_ok=True)
        ensure_original_thumbnail(original_path)
    return FaceResult(
        out_path=original_path,
        original_path=original_path,
        scryfall_id=None,
        custom_hash=task.custom_hash,
        back_hash=task.back_hash,
        face_index=task.face_index,
        face_name=task.face_name,
        card_name=task.card_name,
        set_code="",
        collector_number="",
        png_url="",
        dpi=dpi,
        model=CUSTOM_SOURCE_MODEL,
        face_label=task.face_label,
        native_scale=1,
        total_faces=task.total_faces,
        lang=task.lang,
    )


@dataclass
class PendingTask:
    """Deferred tail of process_task(defer_finish=True): inference is done
    (the GPU is free) but the task's output files may not exist yet.
    finish() performs the remaining disk writes (upscale-cache PNG +
    sidecar, final DPI variant) and returns the FaceResult. Call it exactly
    once, from any one thread; the caller must not mark the task done or
    upsert its gallery row until finish() returns — the API 404s on a
    gallery row whose file is missing."""

    _finish: Callable[[], FaceResult]

    def finish(self) -> FaceResult:
        return self._finish()


def process_task(
    task: TaskRow,
    *,
    on_progress: ProgressCallback | None = None,
    timings: object | None = None,
    defer_finish: bool = False,
    on_cpu_fallback: object | None = None,
    on_original: Callable[[Path], None] | None = None,
    db_path: Path | str | None = None,
) -> FaceResult | PendingTask:
    """Process one generation_tasks row (see db.py) into a FaceResult —
    the unit of work the background worker (worker.py) performs. Shares
    its core with regenerate_face_multi(), just fed from a task row's
    already-resolved fields (set at enqueue time, no Scryfall call needed
    here) instead of an existing FaceResult, and always exactly one target
    DPI (one task = one face+dpi+model unit of work). Sibling DPI tasks of
    one face still share a single model pass, though: non-forced tasks
    reuse the x4 cache PNG the first sibling wrote (task.force below).

    `defer_finish=True` (worker only) returns a PendingTask once the GPU
    work is done, so the caller can run the encode/finalize tail on
    another thread while the next task's inference starts."""
    if task.model == ORIGINAL_MODEL:
        # Must branch before parse_model — the sentinel isn't an UpscaleModel.
        # Download tasks have no GPU phase to hide behind, so they run
        # fully synchronously either way; the deferred shape just keeps the
        # worker's code path uniform.
        result = process_download_task(task, on_progress=on_progress, timings=timings)
        return PendingTask(lambda: result) if defer_finish else result
    if task.model == CUSTOM_SOURCE_MODEL:
        # Same reasoning as ORIGINAL_MODEL above: a sentinel, not an
        # UpscaleModel, and no GPU phase worth deferring.
        result = process_custom_source_task(
            task, on_progress=on_progress, timings=timings
        )
        return PendingTask(lambda: result) if defer_finish else result
    if task.model == BACK_SOURCE_MODEL:
        result = process_back_source_task(task, on_progress=on_progress, timings=timings)
        return PendingTask(lambda: result) if defer_finish else result
    model_id = parse_model(task.model, db_path=db_path)
    face = CardFaceImage(
        scryfall_id=task.scryfall_id or "",
        card_name=task.card_name,
        face_name=task.face_name,
        set_code=task.set_code or "",
        collector_number=task.collector_number or "",
        png_url=task.png_url or "",
        face_index=task.face_index,
        total_faces=task.total_faces,
        lang=task.lang,
        custom_hash=task.custom_hash,
        back_hash=task.back_hash,
    )
    tail = _regenerate_face_from_card(
        face,
        dpi_targets=[task.dpi],
        output_dir=Path(task.output_dir),
        cache_dir=Path(task.cache_dir),
        weights_dir=Path(task.weights_dir),
        model_id=model_id,
        tile_size=task.tile_size,
        on_progress=on_progress,
        timings=timings,
        defer_finish=defer_finish,
        on_cpu_fallback=on_cpu_fallback,
        # First-generation tasks (force=False) reuse the x4 cache — a
        # sibling DPI task of the same face then costs a PNG decode, not a
        # model pass. The Regenerate button enqueues force=True.
        force=getattr(task, "force", True),
        image_origin=task.image_origin,
        on_original=on_original,
    )
    if defer_finish:
        return PendingTask(lambda: tail()[0])
    return tail[0]


def ensure_cached_original(
    png_url: str,
    scryfall_id: str,
    face_index: int | None,
    cache_dir: Path,
    *,
    origin: str = DEFAULT_IMAGE_ORIGIN,
    describe: str = "",
) -> Path:
    """The cached Scryfall original for one face, downloading (and
    cleaning — see _download_clean_png) it through `origin` only if it
    isn't on disk yet. The one way an original enters the cache ahead of a
    generation task: the worker's prefetch and the change-printing
    preview (/api/cards/{id}/original) both come through here, so a face
    either of them fetched is a cache hit for every later Generate or
    Download. Idempotent and race-safe: _save_original is an atomic
    write-if-missing."""
    path = original_cache_path(cache_dir, scryfall_id, face_index)
    if path.is_file():
        return path
    png_bytes = _download_clean_png(png_url, origin=origin, describe=describe)
    original_path = _save_original(png_bytes, cache_dir, scryfall_id, face_index)
    ensure_original_thumbnail(original_path)
    return original_path


def prefetch_original(task: TaskRow) -> Path | None:
    """Best-effort warm of the originals cache for a not-yet-claimed task,
    called from the worker's prefetch thread while the GPU is busy with
    the current task. Idempotent and race-safe: skips when already cached,
    and _save_original is an atomic write-if-missing, so a concurrent
    download of the same face by the main thread is harmless (both write
    complete bytes; last rename wins).

    Returns None for a Custom Image: its bytes are already on this
    server's disk (the client synced them before enqueueing), so there is
    no network round-trip to hide behind the GPU and nothing to warm."""
    if task.is_custom or task.is_back:
        return None
    return ensure_cached_original(
        task.png_url,
        task.scryfall_id,
        task.face_index,
        Path(task.cache_dir),
        origin=task.image_origin,
        describe=f"{task.face_name} ({task.scryfall_id})",
    )


def expected_face_result(
    task: TaskRow, *, db_path: Path | str | None = None
) -> FaceResult:
    """Deterministically reconstruct the FaceResult a *done* task produced,
    purely from the task row's own fields — no DB gallery lookup needed.
    Must not be fed download tasks (model == ORIGINAL_MODEL) — parse_model
    below raises on the sentinel.
    Lets the UI sync a task it enqueued into st.session_state.gallery the
    moment it's done, even when no project has been saved yet (so there's
    no project_id for the worker to attach a DB gallery row to). Mirrors
    exactly how process_entries()'s skip_existing branch builds a
    FaceResult from cache without re-running the upscaler."""
    model_id = parse_model(task.model, db_path=db_path)
    native = native_scale_for_dpi(task.dpi, model_id)
    out_path = Path(task.output_dir) / output_filename(
        task.face_name,
        task.set_code or "",
        task.collector_number or "",
        task.face_label,
        model_id,
        task.dpi,
        lang=task.lang,
        scryfall_id=task.scryfall_id,
        custom_hash=task.custom_hash,
        back_hash=task.back_hash,
    )
    original_path = original_cache_path(
        Path(task.cache_dir),
        task.scryfall_id,
        task.face_index,
        custom_hash=task.custom_hash,
        back_hash=task.back_hash,
    )
    cached = cache_path(
        Path(task.cache_dir),
        task.scryfall_id,
        task.face_index,
        native,
        model_id,
        custom_hash=task.custom_hash,
        back_hash=task.back_hash,
    )
    return FaceResult(
        out_path=out_path,
        original_path=original_path,
        scryfall_id=task.scryfall_id,
        face_index=task.face_index,
        face_name=task.face_name,
        card_name=task.card_name,
        set_code=task.set_code or "",
        collector_number=task.collector_number or "",
        png_url=task.png_url or "",
        dpi=task.dpi,
        model=task.model,
        face_label=task.face_label,
        total_faces=task.total_faces,
        native_scale=native,
        device=read_cache_device(cached),
        lang=task.lang,
        custom_hash=task.custom_hash,
        back_hash=task.back_hash,
    )


def regenerate_face(
    item: FaceResult,
    *,
    output_dir: Path | None = None,
    cache_dir: Path = Path("imgcache"),
    weights_dir: Path = Path("weights"),
    dpi: int | None = None,
    model: ModelRef | str | None = None,
    tile_size: int = 0,
    on_progress: ProgressCallback | None = None,
) -> FaceResult:
    """Force re-upscale one face at a target DPI (bypasses upscale cache)."""
    dpi = dpi if dpi is not None else item.dpi
    results = regenerate_face_multi(
        item,
        dpi_targets=[dpi],
        output_dir=output_dir,
        cache_dir=cache_dir,
        weights_dir=weights_dir,
        model=model,
        tile_size=tile_size,
        on_progress=on_progress,
    )
    return results[0]


def process_entries(
    entries: list[DeckEntry],
    *,
    output_dir: Path,
    dpi: int = DEFAULT_DPI,
    all_dpis: bool = False,
    dpi_targets: list[int] | None = None,
    model: ModelRef | str = UpscaleModel.ULTRASHARP_V2,
    cache_dir: Path = Path("imgcache"),
    weights_dir: Path = Path("weights"),
    skip_existing: bool = False,
    force: bool = False,
    tile_size: int = 0,
    on_progress: ProgressCallback | None = None,
    on_face_done: FaceDoneCallback | None = None,
    image_origin: str = DEFAULT_IMAGE_ORIGIN,
) -> PipelineResult:
    """Resolve, download, upscale, and write PNGs for each deck entry.

    `dpi_targets`, when given, selects an arbitrary DPI subset directly
    (used by the UI's independent checkboxes) and takes priority over the
    single-`dpi`/`all_dpis` combo (used by the CLI's --dpi/--all-dpis flags).

    `tile_size` processes each face in overlapping tiles instead of one
    full-image forward pass — needed to keep memory-hungry transformer
    models (DAT-based) within a GPU's VRAM budget. 0 means "auto":
    see effective_tile_size() / _upscalers_for_targets() — off for light
    models, a sane default tile size for heavy ones. An explicit non-zero
    value always wins over that default.
    """
    result = PipelineResult()
    if not entries:
        return result

    model_id = parse_model(model)
    dpi_targets = resolve_dpi_targets(dpi=dpi, all_dpis=all_dpis, dpi_targets=dpi_targets)
    upscalers = _upscalers_for_targets(
        model_id, dpi_targets, Path(weights_dir), tile_size
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    client = ScryfallClient()
    seen_keys: set[str] = set()

    def log(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    dpi_label = ",".join(str(d) for d in dpi_targets)
    log(
        f"Processing {len(entries)} line(s) → {output_dir}/ "
        f"[{model_id.value} @ {dpi_label} DPI]"
    )

    # Resolve every entry up front in a handful of batched Scryfall
    # requests (via /cards/collection for exact printings) instead of one
    # request per card — the per-card resolve was previously the dominant
    # cost even for cards that end up skipped below.
    resolved = client.resolve_many(entries)

    for entry, pre_resolved in zip(entries, resolved):
        try:
            if isinstance(pre_resolved, ScryfallError):
                raise pre_resolved
            card, warnings = pre_resolved
            for w in warnings:
                result.notes.append(w)
                log(f"  note: {w}")

            faces = expand_faces(card)
            for face in faces:
                face_key = f"{face.scryfall_id}:{face.face_index}"
                if face_key in seen_keys:
                    log(
                        f"  skip duplicate: {face.face_name} "
                        f"({face.set_code}/{face.collector_number})"
                    )
                    result.skipped += 1
                    continue
                seen_keys.add(face_key)

                qty_note = f"qty={entry.quantity}" if entry.quantity != 1 else ""
                log(
                    f"[[{face.face_name}]] {face.card_name} "
                    f"({face.set_code}/{face.collector_number}) {qty_note}".rstrip()
                )

                png_bytes: bytes | None = None
                original_path: Path | None = None
                # Cache raw upscales by native scale for this face
                raw_by_scale: dict[int, Image.Image] = {}
                device_by_scale: dict[int, str] = {}

                for target_dpi in dpi_targets:
                    native = native_scale_for_dpi(target_dpi, model_id)
                    out_path = output_dir / output_filename(
                        face.face_name,
                        face.set_code,
                        face.collector_number,
                        face.face_label,
                        model_id,
                        target_dpi,
                        lang=face.lang,
                        scryfall_id=face.scryfall_id,
                    )
                    if not out_path.exists():
                        # Files written before the embedded-id filename
                        # format keep their legacy names forever — an
                        # existing legacy file still counts as generated.
                        legacy_path = output_dir / output_filename(
                            face.face_name,
                            face.set_code,
                            face.collector_number,
                            face.face_label,
                            model_id,
                            target_dpi,
                            lang=face.lang,
                        )
                        if legacy_path.exists():
                            out_path = legacy_path

                    if skip_existing and out_path.exists() and not force:
                        orig = original_cache_path(
                            cache_dir, face.scryfall_id, face.face_index
                        )
                        if not orig.exists():
                            if png_bytes is None:
                                png_bytes = _download_clean_png(
                                    face.png_url,
                                    session=client._session,
                                    origin=image_origin,
                                    describe=f"{face.card_name} ({face.scryfall_id})",
                                    log=log,
                                )
                            orig = _save_original(
                                png_bytes,
                                cache_dir,
                                face.scryfall_id,
                                face.face_index,
                            )
                        cached = cache_path(
                            cache_dir,
                            face.scryfall_id,
                            face.face_index,
                            native,
                            model_id,
                        )
                        face_result = FaceResult(
                            out_path=out_path,
                            original_path=orig,
                            scryfall_id=face.scryfall_id,
                            face_index=face.face_index,
                            face_name=face.face_name,
                            card_name=face.card_name,
                            set_code=face.set_code,
                            collector_number=face.collector_number,
                            png_url=face.png_url,
                            dpi=target_dpi,
                            model=model_id.value,
                            face_label=face.face_label,
                            total_faces=face.total_faces,
                            native_scale=native,
                            device=read_cache_device(cached),
                            lang=face.lang,
                        )
                        log(f"  exists: {out_path.name}")
                        result.skipped += 1
                        result.wrote.append(face_result)
                        if on_face_done:
                            on_face_done(face_result)
                        continue

                    if png_bytes is None:
                        png_bytes = _download_clean_png(
                            face.png_url,
                            session=client._session,
                            origin=image_origin,
                            describe=f"{face.card_name} ({face.scryfall_id})",
                            log=log,
                        )
                    if original_path is None:
                        original_path = _save_original(
                            png_bytes,
                            cache_dir,
                            face.scryfall_id,
                            face.face_index,
                        )

                    if native not in raw_by_scale:
                        upscaled = load_or_upscale(
                            png_bytes=png_bytes,
                            upscaler=upscalers[native],
                            cache_dir=cache_dir,
                            scryfall_id=face.scryfall_id,
                            face_index=face.face_index,
                            force=force,
                        )
                        raw_by_scale[native] = upscaled.image
                        device_by_scale[native] = upscaled.device

                    face_result = _write_dpi_variant(
                        face=face,
                        raw=raw_by_scale[native],
                        original_path=original_path,
                        output_dir=output_dir,
                        model_id=model_id,
                        dpi=target_dpi,
                        native_scale=native,
                        device=device_by_scale.get(native, "unknown"),
                    )
                    tw, th = target_pixels(target_dpi)
                    log(
                        f"  wrote {face_result.out_path.name} "
                        f"({tw}x{th} @ {target_dpi} DPI, {face_result.device})"
                    )
                    result.wrote.append(face_result)
                    if on_face_done:
                        on_face_done(face_result)

        except ScryfallError as exc:
            msg = f"FAIL [{entry.raw_line}]: {exc}"
            result.failed.append(msg)
            log(msg)
        except Exception as exc:  # noqa: BLE001 — keep batch going
            msg = f"FAIL [{entry.raw_line}]: {exc}"
            result.failed.append(msg)
            log(msg)

    log(
        f"Done. wrote={len(result.wrote)} skipped={result.skipped} "
        f"failed={len(result.failed)}"
    )
    return result
