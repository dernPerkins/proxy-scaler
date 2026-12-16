from __future__ import annotations

import functools
import io
from pathlib import Path

from PIL import Image

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse

from proxy_scaler import db
from proxy_scaler.api.deps import get_card_db_path, get_db_path
from proxy_scaler.api.entries import to_deck_entry
from proxy_scaler.api.schemas import (
    AdoptGalleryIn,
    AdoptGalleryOut,
    GalleryItemOut,
    GalleryStatusIn,
    GalleryStatusOut,
    GeneratedPairOut,
    GenerateOut,
    RefetchOriginalIn,
    RegenerateGalleryItemIn,
)
from proxy_scaler.decklist import DeckEntry
from proxy_scaler.dpi import BACK_SOURCE_MODEL, CUSTOM_SOURCE_MODEL, ORIGINAL_DPI, ORIGINAL_MODEL
from proxy_scaler.services import generation as generation_service
from proxy_scaler.upscale import parse_model

router = APIRouter(prefix="/api/gallery", tags=["gallery"])


def _find_item(gallery_item_id: int) -> dict:
    item = db.get_gallery_item(gallery_item_id, db_path=get_db_path())
    if item is None:
        raise HTTPException(status_code=404, detail="Image not found")
    return item


def _resolve_existing(path_str: str) -> Path:
    p = Path(path_str)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="File not found on disk")
    return p


def _gallery_item_out(i: dict) -> GalleryItemOut:
    """One registry dict (db._gallery_row_to_dict) on the wire. Shared
    with routers/library.py, which lists the same rows by identity."""
    return GalleryItemOut(
        id=i["id"],
        scryfall_id=i["scryfall_id"] or "",
        custom_hash=i["custom_hash"],
        back_hash=i.get("back_hash"),
        face_index=i["face_index"],
        face_label=i["face_label"],
        face_name=i["face_name"],
        card_name=i["card_name"],
        set_code=i["set_code"],
        collector_number=i["collector_number"],
        dpi=i["dpi"],
        model=i["model"],
        image_filename=i["image_filename"],
        lang=i["lang"],
        device=i["device"] or "unknown",
    )


@router.get("", response_model=list[GalleryItemOut])
def list_gallery(project_tag: str) -> list[GalleryItemOut]:
    items = db.list_gallery_items(project_tag, db_path=get_db_path())
    return [_gallery_item_out(i) for i in items]


@router.post("/adopt", response_model=AdoptGalleryOut)
def adopt_gallery(body: AdoptGalleryIn) -> AdoptGalleryOut:
    """Reconcile this project's gallery with what actually exists on disk,
    in both directions. First prune: drop registry rows this tag shows —
    and its done-task records — whose output file is gone
    (db.prune_stale_gallery_items) — pruning runs first so a stale row
    can't block adopting a live replacement. Then adopt
    (db.adopt_gallery_items): memberships for registry images matching
    this deck, plus — when output_dir is sent — an on-disk filename scan
    for images with no registry row, resolved to real scryfall_ids via
    the card corpus. Called by the client after an import / on project
    load, so badges reflect reality without waiting for a Generate
    request. This is the one deliberate place file existence is checked
    against disk — the query paths (gallery list, /status) never stat.
    Idempotent and cheap: SQL plus file stats, no Scryfall, no
    upscaling."""
    db_path = get_db_path()
    pruned = db.prune_stale_gallery_items(body.project_tag, db_path=db_path)
    entries = [
        DeckEntry(
            quantity=e.quantity,
            name=e.name,
            set_code=e.set_code,
            collector_number=e.collector_number,
            raw_line=e.raw_line,
            scryfall_id=e.scryfall_id,
            lang=e.lang,
            custom_hash=e.custom_hash,
        )
        for e in body.entries
    ]
    # Another printing whose face a card prints (a face override) is
    # adopted too, so the card's row shows that face's badges.
    entries += [
        DeckEntry(quantity=1, name=e.name, scryfall_id=o.scryfall_id)
        for e in body.entries
        for o in to_deck_entry(e).face_overrides
        if o.scryfall_id
    ]
    # A Back Card's printing likewise, under its own name.
    for e in body.entries:
        back = to_deck_entry(e).back_card
        if back is not None and back.prints_scryfall:
            entries.append(
                DeckEntry(quantity=1, name=back.name or e.name, scryfall_id=back.scryfall_id)
            )
    adopted = db.adopt_gallery_items(
        body.project_tag,
        entries,
        db_path=db_path,
        output_dir=Path(body.output_dir) if body.output_dir else None,
        card_db_path=get_card_db_path(),
    )
    # After adoption, register the cached source (original / custom
    # upload) for any upscaled face whose source file exists with no row —
    # heals history from before completion-time registration existed, so
    # "Use Only 300 DPI Originals" works for anything ever upscaled. Counted
    # into `adopted` so the client's did-anything-change invalidation
    # refreshes the badges.
    adopted += db.backfill_source_variants(body.project_tag, db_path=db_path)
    return AdoptGalleryOut(adopted=adopted, pruned=pruned)


@router.post("/status", response_model=GalleryStatusOut)
def gallery_status(body: GalleryStatusIn) -> GalleryStatusOut:
    """Which of these printings already have generated images — at this
    model/these DPIs for the printing grid's coverage mark, or every
    variant when neither is sent, for the preview pane's badges. Answered
    entirely from the generated_images registry: cross-project (an image
    generated under any project counts) and with zero filesystem access —
    a registry row can briefly outlive a deleted file until the next
    adopt/prune reconcile, which is the accepted trade for a lookup the
    picker can fire on every open."""
    found = db.generated_variants_status(
        body.scryfall_ids, body.model, body.dpis, db_path=get_db_path()
    )
    return GalleryStatusOut(
        statuses={
            scryfall_id: [
                GeneratedPairOut(dpi=dpi, model=model, face_index=face_index)
                for dpi, model, face_index in pairs
            ]
            for scryfall_id, pairs in found.items()
        }
    )


@router.get("/{gallery_item_id}/original")
def get_original(gallery_item_id: int) -> FileResponse:
    item = _find_item(gallery_item_id)
    path = _resolve_existing(item["original_path"])
    return FileResponse(path, media_type="image/png")


@router.get("/{gallery_item_id}/full")
def get_full(gallery_item_id: int) -> FileResponse:
    item = _find_item(gallery_item_id)
    path = _resolve_existing(item["out_path"])
    return FileResponse(path, media_type="image/png", filename=item["image_filename"])


# The gallery tile is ~300 CSS px tall; 2x covers HiDPI. A 1200 DPI card
# is ~3000x4200 px, ~50 MB decoded — the webview was compositing dozens
# of those to draw thumbnails, which on GPU-accelerated WebKit means
# dozens of 50 MB textures. Reported alongside display-engine faults on
# AMD/Linux (RX 7600 XT); a real thumbnail is the right shape regardless.
THUMB_MAX_PX = 640
# WebP keeps the cards' real alpha (transparent rounded corners) at a
# fraction of PNG's size; WebKitGTK/WebView2/WKWebView all decode it.
_THUMB_FORMAT = "WEBP"
_THUMB_MEDIA_TYPE = "image/webp"


@functools.lru_cache(maxsize=512)
def _thumbnail_bytes(path_str: str, mtime_ns: int, size: int, max_px: int) -> bytes:
    """Encoded thumbnail for one on-disk file. mtime/size are in the key
    only so a regenerated file (same path, new content) misses the cache."""
    with Image.open(path_str) as im:
        im.load()
        mode = "RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB"
        im = im.convert(mode)
        im.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format=_THUMB_FORMAT, quality=85, method=4)
    return buf.getvalue()


@router.get("/{gallery_item_id}/thumb")
def get_thumb(gallery_item_id: int, request: Request) -> Response:
    """Downscaled preview of the generated image for gallery tiles; the
    /full route stays the download/compare source."""
    item = _find_item(gallery_item_id)
    path = _resolve_existing(item["out_path"])
    st = path.stat()
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}-{THUMB_MAX_PX}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    body = _thumbnail_bytes(str(path), st.st_mtime_ns, st.st_size, THUMB_MAX_PX)
    return Response(
        content=body,
        media_type=_THUMB_MEDIA_TYPE,
        headers={"ETag": etag, "Cache-Control": "no-cache"},
    )


@router.post("/{gallery_item_id}/regenerate", response_model=GenerateOut)
def regenerate(gallery_item_id: int, body: RegenerateGalleryItemIn) -> GenerateOut:
    """Redo one exact existing variant unchanged — its own scryfall_id/
    png_url/model/dpi come from the stored gallery item, not the client.
    project_tag comes from the request: registry rows are global (shared
    across projects via memberships), so the item itself no longer says
    whose regeneration this is."""
    db_path = get_db_path()
    item = _find_item(gallery_item_id)
    # Regenerating redoes an upscale (the task is queued as one). A source
    # variant has none to redo: an original is fetched again by Re-Fetch,
    # and an uploaded custom or back is its own file.
    if item["model"] in (ORIGINAL_MODEL, CUSTOM_SOURCE_MODEL, BACK_SOURCE_MODEL):
        raise HTTPException(
            status_code=422,
            detail="Only an upscaled version can be regenerated; use Re-Fetch for an original.",
        )
    try:
        parse_model(item["model"], db_path=db_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    task_ids = generation_service.enqueue_face(
        scryfall_id=item["scryfall_id"],
        custom_hash=item["custom_hash"],
        back_hash=item.get("back_hash"),
        face_index=item["face_index"],
        face_label=item["face_label"],
        face_name=item["face_name"],
        card_name=item["card_name"],
        set_code=item["set_code"],
        collector_number=item["collector_number"],
        png_url=item["png_url"],
        dpi_targets=[item["dpi"]],
        model=item["model"],
        task_type="upscale",
        tile_size=body.tile_size,
        output_dir=Path(body.output_dir),
        cache_dir=Path(body.cache_dir),
        weights_dir=Path(body.weights_dir),
        project_tag=body.project_tag,
        total_faces=item["total_faces"],
        lang=item["lang"],
        # Regenerate is the explicit "make it fresh" action: bypass the x4
        # upscale cache and re-run inference (first-generation tasks reuse it).
        force=True,
        image_origin=body.image_origin,
        db_path=db_path,
    )
    return GenerateOut(queued=len(task_ids), failed=0, task_ids=task_ids, notes=[])


@router.post("/{gallery_item_id}/refetch", response_model=GenerateOut)
def refetch_original(gallery_item_id: int, body: RefetchOriginalIn) -> GenerateOut:
    """Re-download this face's Scryfall original, overwriting the cached
    copy — for when Scryfall replaces a card's scan. A dedicated route
    rather than regenerate: that one reuses the stored row's model/dpi,
    which would re-run the upscale when called on an upscale row. This
    always enqueues the (ORIGINAL_DPI, ORIGINAL_MODEL) download variant,
    and works from any of the face's gallery rows since they all carry
    the face identity + png_url. Existing upscaled outputs are left
    alone — their next generation reads the refreshed original
    automatically: the download task invalidates the face's x4 upscale
    cache (see pipeline.process_download_task), so even a non-forced
    first-generation task re-upscales from the new art, and Regen tasks
    bypass the cache outright (force=True)."""
    db_path = get_db_path()
    item = _find_item(gallery_item_id)
    if item["custom_hash"] or item.get("back_hash"):
        # There is no upstream to re-fetch from: an uploaded image's source
        # is the file the user uploaded, and the way to replace it is to
        # upload a different one (which, being different bytes, is a
        # different image).
        raise HTTPException(
            status_code=400,
            detail="Uploaded images have no Scryfall original to re-fetch.",
        )
    active = generation_service.active_task_keys(body.project_tag, db_path=db_path)
    key = (item["scryfall_id"], item["face_index"], ORIGINAL_DPI, ORIGINAL_MODEL)
    if key in active:
        return GenerateOut(
            queued=0,
            failed=0,
            task_ids=[],
            notes=["Download already queued or running for this face."],
        )
    task_ids = generation_service.enqueue_face(
        scryfall_id=item["scryfall_id"],
        face_index=item["face_index"],
        face_label=item["face_label"],
        face_name=item["face_name"],
        card_name=item["card_name"],
        set_code=item["set_code"],
        collector_number=item["collector_number"],
        png_url=item["png_url"],
        dpi_targets=[ORIGINAL_DPI],
        model=ORIGINAL_MODEL,
        task_type="download",
        tile_size=0,
        output_dir=Path(body.output_dir),
        cache_dir=Path(body.cache_dir),
        weights_dir=Path(body.weights_dir),
        project_tag=body.project_tag,
        total_faces=item["total_faces"],
        lang=item["lang"],
        image_origin=body.image_origin,
        db_path=db_path,
    )
    return GenerateOut(queued=len(task_ids), failed=0, task_ids=task_ids, notes=[])
