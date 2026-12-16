"""Generation-enqueue orchestration, extracted from proxy_scaler/ui/decklist.py
during the Streamlit -> FastAPI migration. Pure functions, no session-state
coupling — the old Streamlit version stashed newly-queued task ids into
st.session_state.pending_task_ids so a session could track its own
in-flight work; callers here (the API layer) get those ids back as a
return value instead and are responsible for tracking them client-side.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from proxy_scaler import db
from proxy_scaler.card_lookup import CardResolver
from proxy_scaler.decklist import DeckEntry
from proxy_scaler.dpi import (
    BACK_SOURCE_MODEL,
    CUSTOM_SOURCE_MODEL,
    CUSTOM_UPSCALE_MODES,
    CUSTOM_UPSCALE_OFF,
    ORIGINAL_DPI,
    ORIGINAL_MODEL,
    custom_upscale_targets,
    resolve_dpi_targets,
)
from proxy_scaler.pipeline import FaceResult, output_filename
from proxy_scaler.scryfall import (
    DEFAULT_IMAGE_ORIGIN,
    CardFaceImage,
    ScryfallError,
    expand_faces,
)
from proxy_scaler.upscale import original_cache_path, parse_model


def custom_face(entry) -> CardFaceImage:
    """The single face of a Custom Image entry.

    Custom Images bypass resolution entirely — there is nothing to look up,
    the client already knows the content hash and the name it wants. Always
    single-faced: an uploaded image is one side of one card, and a user
    wanting a double-faced custom uploads two of them.
    """
    name = (entry.name or "").strip() or "Custom card"
    return CardFaceImage(
        scryfall_id="",
        card_name=name,
        face_name=name,
        set_code="",
        collector_number="",
        png_url="",
        face_index=None,
        total_faces=1,
        lang="en",
        custom_hash=entry.custom_hash,
    )


@dataclass(frozen=True)
class _PrintingFace(DeckEntry):
    """One face of another printing that a face override prints (see
    _override_printings): resolved like any pinned entry, but only face
    `only_face` of it is generated."""

    only_face: int = 0


def _faces_for(entry, pre, on_note) -> list[CardFaceImage]:
    """Faces to generate for one decklist entry, from either world. A face
    the entry prints from something else instead (face_overrides) is left
    out: its custom is registered through _override_customs, its other
    printing's face generated through _override_printings."""
    if getattr(entry, "custom_hash", None):
        return [custom_face(entry)]
    if isinstance(pre, ScryfallError):
        raise pre
    card, warnings = pre
    for w in warnings:
        if on_note:
            on_note(w)
    faces = list(expand_faces(card))
    if getattr(entry, "face_overrides", ()):
        faces = [f for f in faces if entry.override_for(f.face_index) is None]
    if isinstance(entry, _PrintingFace):
        faces = [f for f in faces if (f.face_index or 0) == entry.only_face]
    return faces


def _override_printings(entries: list) -> list:
    """One pinned entry per distinct (printing, face) the entries print on
    a face of another printing, so that face is downloaded/upscaled like
    any Scryfall face — and only that face: the rest of the printing is
    not part of the deck. A Back Card (docs/adr/0011) is fetched the same
    way, under its own name."""
    seen: set[tuple[str, int]] = set()
    out = []
    for entry in entries:
        for override in getattr(entry, "face_overrides", ()):
            if override.scryfall_id is None:
                continue
            key = (override.scryfall_id, override.source_position)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                _PrintingFace(
                    quantity=1,
                    name=entry.name,
                    raw_line=entry.raw_line or entry.name,
                    scryfall_id=override.scryfall_id,
                    only_face=override.source_position,
                )
            )
        back = getattr(entry, "back_card", None)
        if back is None or getattr(entry, "back_mode", None) != "card":
            continue
        if not back.prints_scryfall:
            # Its art is a Custom Image: the Scryfall face isn't wanted.
            continue
        key = (back.scryfall_id, back.source_face)
        if key in seen:
            continue
        seen.add(key)
        name = back.name or entry.name
        out.append(
            _PrintingFace(
                quantity=1,
                name=name,
                raw_line=name,
                scryfall_id=back.scryfall_id,
                only_face=back.source_face,
            )
        )
    return out


def _override_customs(entries: list) -> list:
    """One Custom Image entry per distinct hash the entries print on a
    face of a Scryfall card or as a Back Card's art, so those customs are registered (and, with
    custom_upscale, upscaled) exactly like a custom card — minus any the
    decklist already has as a card of its own."""
    plain = {e.custom_hash for e in entries if getattr(e, "custom_hash", None)}
    seen: set[str] = set()
    out = []
    for entry in entries:
        for override in getattr(entry, "face_overrides", ()):
            if (
                override.custom_hash is None  # chosen, not downloaded yet
                or override.custom_hash in plain
                or override.custom_hash in seen
            ):
                continue
            seen.add(override.custom_hash)
            out.append(
                DeckEntry(quantity=1, name=entry.name, custom_hash=override.custom_hash)
            )
        # A Back Card's art (docs/adr/0011) likewise, under the Back Card's
        # name.
        back = getattr(entry, "back_card", None)
        back_hash = None
        if back is not None and getattr(entry, "back_mode", None) == "card":
            back_hash = back.custom_hash
        if back_hash and back_hash not in plain and back_hash not in seen:
            seen.add(back_hash)
            out.append(DeckEntry(quantity=1, name=back.name or entry.name, custom_hash=back_hash))
    return out


def _custom_source_dpi(face: CardFaceImage) -> int:
    """True print DPI of an uploaded image at card size, read from the
    bytes this server holds.

    Resolved at enqueue time rather than when the task runs so the value is
    fixed in the task row: the dedup key (active_task_keys), the
    skip-existing probe (find_generated_image) and the row the worker
    finally writes all have to agree on which variant this is, and
    recomputing it in two places is how they would drift apart.

    Raised as ScryfallError purely to land in the caller's existing
    per-entry failure handler — it is not a Scryfall problem, but "this one
    entry could not be prepared, note it and carry on with the rest" is
    exactly the behaviour wanted, and inventing a parallel exception would
    duplicate that handling for no gain.
    """
    from proxy_scaler import customs

    dpi = customs.source_dpi(face.custom_hash)
    if dpi is None:
        raise ScryfallError(
            f"'{face.card_name}' has not been uploaded to this server yet — "
            "the client syncs custom images on demand, so retry the action "
            "that needed it."
        )
    return round(dpi)


def _resolve_pairs(entries: list, resolver: CardResolver) -> list:
    """Pair each entry with its resolution result, resolving only the ones
    that need it. Custom Images get None — they are not Scryfall cards and
    must never reach the resolver, which would at best waste a lookup and
    at worst match some unrelated real card by name."""
    needs = [e for e in entries if not getattr(e, "custom_hash", None)]
    resolved = iter(resolver.resolve_many(needs)) if needs else iter(())
    return [
        None if getattr(e, "custom_hash", None) else next(resolved) for e in entries
    ]


def enqueue_face(
    *,
    scryfall_id: str | None,
    face_index: int | None,
    face_label: str | None,
    face_name: str,
    card_name: str,
    set_code: str,
    collector_number: str,
    png_url: str,
    dpi_targets: list[int],
    custom_hash: str | None = None,
    back_hash: str | None = None,
    model: str,
    task_type: db.TaskType,
    tile_size: int,
    output_dir: Path,
    cache_dir: Path,
    weights_dir: Path,
    project_tag: str | None,
    total_faces: int | None = None,
    lang: str = "en",
    force: bool = False,
    image_origin: str = DEFAULT_IMAGE_ORIGIN,
    db_path: Path | str | None = None,
) -> list[int]:
    """Queue one task per requested DPI for an already-resolved face (no
    Scryfall call needed — caller already has scryfall_id/png_url/etc, from
    either a fresh batch resolve or an existing gallery FaceResult).
    Returns the new task ids.

    force=False (first generation, the default) lets the worker reuse the
    x4 upscale cache — sibling DPI tasks of one face then share a single
    model pass. force=True is the user-initiated Regenerate path: bypass
    the cache and re-run inference. task_type is what the work is, as the
    caller says (db.TaskType) — stored for the Tasks tab."""
    return [
        db.enqueue_task(
            project_tag,
            # The database CHECK requires exactly one identity, so an
            # uploaded face must send scryfall_id as NULL rather than "".
            scryfall_id=(scryfall_id or None) if not (custom_hash or back_hash) else None,
            custom_hash=custom_hash,
            back_hash=back_hash,
            face_index=face_index,
            face_label=face_label,
            face_name=face_name,
            card_name=card_name,
            set_code=set_code or None,
            collector_number=collector_number or None,
            png_url=png_url or None,
            dpi=dpi,
            model=model,
            task_type=task_type,
            tile_size=tile_size,
            output_dir=str(output_dir),
            cache_dir=str(cache_dir),
            weights_dir=str(weights_dir),
            total_faces=total_faces,
            lang=lang,
            force=force,
            image_origin=image_origin,
            db_path=db_path,
        )
        for dpi in dpi_targets
    ]


def source_face_result(
    face: CardFaceImage, source_path: Path, *, model: str, dpi: int
) -> FaceResult:
    """The registry entry for a face's un-upscaled source already on disk:
    a Scryfall original (ORIGINAL_MODEL/ORIGINAL_DPI) or a Custom Image's
    upload (its source sentinel). out_path and original_path are the file
    itself."""
    return FaceResult(
        out_path=source_path,
        original_path=source_path,
        scryfall_id=face.scryfall_id or None,
        custom_hash=face.custom_hash,
        face_index=face.face_index,
        face_name=face.face_name,
        card_name=face.card_name,
        set_code=face.set_code,
        collector_number=face.collector_number,
        png_url=face.png_url,
        dpi=dpi,
        model=model,
        face_label=face.face_label,
        native_scale=1,
        total_faces=face.total_faces,
        lang=face.lang,
    )


def active_task_keys(
    project_tag: str | None, db_path: Path | str | None = None
) -> set[tuple[str, int | None, int, str]]:
    """(identity, face_index, dpi, model) keys with a pending/running task
    for this project, where identity is a Scryfall id or 'custom:<sha256>'
    (see customs.identity_key). Enqueueing must skip these too, not just
    disk-existing files — otherwise enqueueing again before a previous
    batch finishes would queue duplicate work for an image already in
    flight."""
    if project_tag is None:
        return set()
    tasks = db.list_tasks(
        project_tag=project_tag, statuses=["pending", "running"], db_path=db_path
    )
    return {(t.identity_key, t.face_index, t.dpi, t.model) for t in tasks}


def enqueue_decklist_entries(
    entries: list,
    *,
    model: str,
    dpi_targets: list[int],
    skip_existing: bool,
    tile_size: int,
    output_dir: Path,
    cache_dir: Path,
    weights_dir: Path,
    project_tag: str | None,
    on_note=None,
    db_path: Path | str | None = None,
    card_db_path: Path | str | None = None,
    custom_upscale: str = CUSTOM_UPSCALE_OFF,
    scryfall_upscale: bool = True,
    image_origin: str = DEFAULT_IMAGE_ORIGIN,
) -> tuple[int, int, list[int]]:
    """Resolve entries (one batched Scryfall call, not one per card) and
    queue one task per (face, dpi) that's actually missing: not already
    satisfied on disk (when skip_existing) and not already pending/running
    for this project (always — regardless of skip_existing, duplicating
    in-flight work is never wanted). Custom Image entries are always
    registered at their native DPI via enqueue_download_entries, and are
    upscaled on top of that only as `custom_upscale` directs (see below).
    `scryfall_upscale` False leaves Scryfall faces out entirely, so only
    the Custom Images are upscaled.
    Returns (queued_count, failed_count, task_ids)."""
    if custom_upscale not in CUSTOM_UPSCALE_MODES:
        raise ValueError(
            f"custom_upscale must be one of {CUSTOM_UPSCALE_MODES}, got {custom_upscale!r}"
        )
    model_ref = parse_model(model, db_path=db_path)
    model = model_ref.value
    model_scale = model_ref.supported_scales[-1]
    dpi_targets = resolve_dpi_targets(dpi_targets=dpi_targets)
    # Every Custom Image is registered at its measured native DPI, exactly
    # what Download does, so a deck mixing both worlds comes out fully
    # printable from either button — and an upload that is refused an
    # upscale (too large for the GPU) or still waiting for one prints
    # regardless. Upscaling it on top is the project's choice
    # (custom_upscale): "off" keeps the upload as prepared; "target" and
    # "native" queue model passes for the selected targets it doesn't
    # already reach (dpi.custom_upscale_targets).
    # Another printing's face printed on a card is an ordinary Scryfall
    # face from here on (its card's own face is skipped in _faces_for).
    entries = [*entries, *_override_printings(entries)]
    overrides = _override_customs(entries)
    customs = [e for e in entries if getattr(e, "custom_hash", None)] + overrides
    queued = 0
    failed = 0
    task_ids: list[int] = []
    if customs:
        queued, failed, task_ids = enqueue_download_entries(
            customs,
            output_dir=output_dir,
            cache_dir=cache_dir,
            weights_dir=weights_dir,
            project_tag=project_tag,
            on_note=on_note,
            db_path=db_path,
            card_db_path=card_db_path,
        )
        from proxy_scaler import customs as customs_store

        # Customs stay for the upscale loop below only when upscaling is
        # on and the upload is on this server — a missing one was already
        # counted and noted as failed by the registration step.
        entries = [
            e
            for e in [*entries, *overrides]
            if not getattr(e, "custom_hash", None)
            or (
                custom_upscale != CUSTOM_UPSCALE_OFF
                and customs_store.has_original(e.custom_hash)
            )
        ]

    if not scryfall_upscale:
        # Customs only: the Scryfall cards (and a face-art card's own
        # Scryfall faces) are left as they are, not even resolved.
        entries = [e for e in entries if getattr(e, "custom_hash", None)]

    # Local-first: answered from the imported card corpus when possible,
    # live Scryfall only for the leftovers (see card_lookup.CardResolver).
    resolver = CardResolver(card_db_path=card_db_path)
    resolved = _resolve_pairs(entries, resolver)
    active = active_task_keys(project_tag, db_path=db_path)
    seen_keys: set[str] = set()
    # Diagnostic counters only (don't affect enqueueing) — surfaced as a
    # note when queued ends up at 0, so "nothing to do" is self-explanatory
    # instead of a silent no-op indistinguishable from a real bug. See the
    # two `continue` sites below for what each one counts.
    skipped_existing = 0
    skipped_active = 0
    # Customs that already reach every selected target, by name and DPI,
    # so a Generate that queued nothing for them says why.
    reached: list[tuple[str, int]] = []
    for entry, pre in zip(entries, resolved):
        try:
            for face in _faces_for(entry, pre, on_note):
                face_key = f"{face.identity_key}:{face.face_index}"
                if face_key in seen_keys:
                    continue
                seen_keys.add(face_key)

                face_targets = dpi_targets
                if face.is_custom:
                    # Only the targets this upload doesn't already reach
                    # (or its one native-4x variant). An upload that
                    # reaches them all queues nothing here — its source
                    # row, registered above, is what prints.
                    source_dpi = _custom_source_dpi(face)
                    face_targets = custom_upscale_targets(
                        custom_upscale, source_dpi, dpi_targets, scale=model_scale
                    )
                    if not face_targets and custom_upscale != CUSTOM_UPSCALE_OFF:
                        reached.append((face.face_name, source_dpi))

                targets_needed = []
                for target_dpi in face_targets:
                    if (face.identity_key, face.face_index, target_dpi, model) in active:
                        skipped_active += 1
                        continue
                    if skip_existing:
                        # Registry-first: the generated_images registry is
                        # the authority on what exists, so a known variant
                        # needs only a liveness stat of its recorded path
                        # — no filename reconstruction, and this project
                        # just joins the image via a membership.
                        known = db.find_generated_image(
                            face.identity_key,
                            face.face_index,
                            model,
                            target_dpi,
                            db_path=db_path,
                        )
                        if known is not None and Path(known["out_path"]).exists():
                            skipped_existing += 1
                            db.add_membership(
                                project_tag, known["id"], db_path=db_path
                            )
                            continue
                    out_path = output_dir / output_filename(
                        face.face_name,
                        face.set_code,
                        face.collector_number,
                        face.face_label,
                        model,
                        target_dpi,
                        lang=face.lang,
                        scryfall_id=face.scryfall_id,
                        custom_hash=face.custom_hash,
                    )
                    # Custom Images have only ever had one filename shape,
                    # so there is no legacy name to fall back to.
                    if not out_path.exists() and not face.is_custom:
                        # Legacy-named files (predating the embedded-id
                        # filename format) are never renamed on disk — an
                        # existing one still satisfies this face/dpi.
                        legacy_path = output_dir / output_filename(
                            face.face_name,
                            face.set_code,
                            face.collector_number,
                            face.face_label,
                            model,
                            target_dpi,
                            lang=face.lang,
                        )
                        if legacy_path.exists():
                            out_path = legacy_path
                    if skip_existing and out_path.exists():
                        skipped_existing += 1
                        # The pre-upscale cached original lives at a
                        # deterministic path keyed only by scryfall_id/
                        # face_index (see upscale.py::original_cache_path)
                        # — independent of dpi/model, so it's very likely
                        # still sitting in cache_dir from whatever earlier
                        # run produced this output file, even though no
                        # task ever ran for it under the *current*
                        # project_tag. Stored unconditionally, whether or
                        # not it currently exists: gallery.py's file-serving
                        # route already 404s gracefully for a stored path
                        # that isn't actually there (same as it would for
                        # any other missing file), so there's no need for a
                        # separate "no original" sentinel here — and if a
                        # later regen ever writes a file to this exact
                        # deterministic path, "Compare" starts working
                        # without needing another gallery upsert at all.
                        original_path = original_cache_path(
                            cache_dir,
                            face.scryfall_id,
                            face.face_index,
                            custom_hash=face.custom_hash,
                        )
                        # No task will ever run for this face/dpi under
                        # the current project_tag (that's the whole point
                        # of skipping it) — without this, the file exists
                        # on disk but the gallery has no row for it under
                        # this project_tag, so the UI shows "not generated
                        # yet" for an image that's actually sitting right
                        # there. Register it now instead of only ever
                        # discovering it via a real task completion.
                        db.upsert_gallery_item(
                            project_tag,
                            FaceResult(
                                out_path=out_path,
                                original_path=original_path,
                                scryfall_id=face.scryfall_id or None,
                                custom_hash=face.custom_hash,
                                face_index=face.face_index,
                                face_name=face.face_name,
                                card_name=face.card_name,
                                set_code=face.set_code,
                                collector_number=face.collector_number,
                                png_url=face.png_url,
                                dpi=target_dpi,
                                model=model,
                                face_label=face.face_label,
                                total_faces=face.total_faces,
                                lang=face.lang,
                            ),
                            db_path=db_path,
                        )
                        continue
                    targets_needed.append(target_dpi)
                if not targets_needed:
                    continue

                new_ids = enqueue_face(
                    scryfall_id=face.scryfall_id,
                    custom_hash=face.custom_hash,
                    face_index=face.face_index,
                    face_label=face.face_label,
                    face_name=face.face_name,
                    card_name=face.card_name,
                    set_code=face.set_code,
                    collector_number=face.collector_number,
                    png_url=face.png_url,
                    dpi_targets=targets_needed,
                    model=model,
                    task_type="upscale",
                    tile_size=tile_size,
                    output_dir=output_dir,
                    cache_dir=cache_dir,
                    weights_dir=weights_dir,
                    project_tag=project_tag,
                    total_faces=face.total_faces,
                    lang=face.lang,
                    image_origin=image_origin,
                    db_path=db_path,
                )
                task_ids.extend(new_ids)
                queued += len(targets_needed)
        except ScryfallError as exc:
            failed += 1
            if on_note:
                on_note(f"FAIL [{entry.raw_line}]: {exc}")

    if queued == 0 and on_note:
        if skipped_existing:
            on_note(
                f"{skipped_existing} image(s) already exist in {output_dir} "
                "(skip existing is on)."
            )
        if skipped_active:
            on_note(f"{skipped_active} image(s) already queued or running.")
    if reached and on_note:
        if len(reached) <= 3:
            for name, source_dpi in reached:
                on_note(f"{name}: already {source_dpi} DPI.")
        else:
            on_note(f"{len(reached)} custom images already reach the selected DPIs.")

    return queued, failed, task_ids


def enqueue_download_entries(
    entries: list,
    *,
    output_dir: Path,
    cache_dir: Path,
    weights_dir: Path,
    project_tag: str | None,
    on_note=None,
    db_path: Path | str | None = None,
    card_db_path: Path | str | None = None,
    image_origin: str = DEFAULT_IMAGE_ORIGIN,
) -> tuple[int, int, list[int]]:
    """Resolve entries and queue one download-only task per face whose
    Scryfall original isn't already cached — the download-only analogue of
    enqueue_decklist_entries, using the (ORIGINAL_DPI, ORIGINAL_MODEL)
    sentinel variant. Skip-existing is always on here: a cached original
    is shared by every variant of a face, so re-downloading an existing
    one is never useful in a batch (Re-Fetch, which deliberately
    overwrites, goes through gallery.py's refetch route instead).
    output_dir/weights_dir are threaded through only because
    db.enqueue_task requires them NOT NULL — the download handler ignores
    both. Returns (queued_count, failed_count, task_ids)."""
    # Customs printed on a face of a Scryfall card register like any other
    # custom, and another printing's face downloads like any Scryfall face
    # (the card's own face is skipped in _faces_for).
    entries = [*entries, *_override_customs(entries), *_override_printings(entries)]
    resolver = CardResolver(card_db_path=card_db_path)
    resolved = _resolve_pairs(entries, resolver)
    active = active_task_keys(project_tag, db_path=db_path)
    queued = 0
    failed = 0
    task_ids: list[int] = []
    seen_keys: set[str] = set()
    skipped_existing = 0
    skipped_active = 0
    for entry, pre in zip(entries, resolved):
        try:
            for face in _faces_for(entry, pre, on_note):
                face_key = f"{face.identity_key}:{face.face_index}"
                if face_key in seen_keys:
                    continue
                seen_keys.add(face_key)

                # A Custom Image has no Scryfall original to download; its
                # source-variant registration is the CUSTOM_SOURCE_MODEL
                # sentinel instead, which is what makes an un-upscaled
                # upload printable. See proxy_scaler/dpi.py.
                variant_model = (
                    CUSTOM_SOURCE_MODEL if face.is_custom else ORIGINAL_MODEL
                )
                variant_dpi = _custom_source_dpi(face) if face.is_custom else ORIGINAL_DPI
                # The upload is added as it is; a Scryfall face downloads.
                variant_type: db.TaskType = "add" if face.is_custom else "download"

                if (
                    face.identity_key,
                    face.face_index,
                    variant_dpi,
                    variant_model,
                ) in active:
                    skipped_active += 1
                    continue

                original_path = original_cache_path(
                    cache_dir,
                    face.scryfall_id,
                    face.face_index,
                    custom_hash=face.custom_hash,
                )
                known = db.find_generated_image(
                    face.identity_key,
                    face.face_index,
                    variant_model,
                    variant_dpi,
                    db_path=db_path,
                )
                if known is not None and Path(known["out_path"]).exists():
                    skipped_existing += 1
                    db.add_membership(project_tag, known["id"], db_path=db_path)
                    continue
                if original_path.exists():
                    # The original is already on disk (downloaded as part of
                    # an earlier upscale run, or under another project) but
                    # has no download-variant registry row — register it so
                    # the UI shows the badge, same rationale as the
                    # skip-existing backfill in enqueue_decklist_entries.
                    skipped_existing += 1
                    db.upsert_gallery_item(
                        project_tag,
                        source_face_result(
                            face, original_path, model=variant_model, dpi=variant_dpi
                        ),
                        db_path=db_path,
                    )
                    continue

                new_ids = enqueue_face(
                    scryfall_id=face.scryfall_id,
                    custom_hash=face.custom_hash,
                    face_index=face.face_index,
                    face_label=face.face_label,
                    face_name=face.face_name,
                    card_name=face.card_name,
                    set_code=face.set_code,
                    collector_number=face.collector_number,
                    png_url=face.png_url,
                    dpi_targets=[variant_dpi],
                    model=variant_model,
                    task_type=variant_type,
                    tile_size=0,
                    output_dir=output_dir,
                    cache_dir=cache_dir,
                    weights_dir=weights_dir,
                    project_tag=project_tag,
                    total_faces=face.total_faces,
                    lang=face.lang,
                    image_origin=image_origin,
                    db_path=db_path,
                )
                task_ids.extend(new_ids)
                queued += 1
        except ScryfallError as exc:
            failed += 1
            if on_note:
                on_note(f"FAIL [{entry.raw_line}]: {exc}")

    if queued == 0 and on_note:
        if skipped_existing:
            on_note(
                f"{skipped_existing} original(s) already downloaded to "
                f"{cache_dir / 'originals'}."
            )
        if skipped_active:
            on_note(f"{skipped_active} download(s) already queued or running.")

    return queued, failed, task_ids


def enqueue_back_upscale(
    back_hash: str,
    *,
    label: str,
    model: str,
    dpi_targets: list[int],
    mode: str,
    tile_size: int,
    output_dir: Path,
    cache_dir: Path,
    weights_dir: Path,
    project_tag: str,
    on_note=None,
    db_path: Path | str | None = None,
) -> tuple[int, int, list[int]]:
    """The Backs tab's Upscale: register the synced back as its own
    back_source variant (the analogue of a custom's source registration)
    and queue one upscale per target the back doesn't already reach, per
    dpi.custom_upscale_targets — the same rules a Custom Image follows, on
    an image no decklist will ever name. Registry-first and in-flight-
    deduped like enqueue_decklist_entries. Returns (queued, failed,
    task_ids)."""
    from proxy_scaler import backs

    model_ref = parse_model(model, db_path=db_path)
    model = model_ref.value
    model_scale = model_ref.supported_scales[-1]
    dpi_targets = resolve_dpi_targets(dpi_targets=dpi_targets)

    measured = backs.source_dpi(back_hash)
    if measured is None:
        if on_note:
            on_note("This back image hasn't been uploaded to the server yet.")
        return 0, 1, []
    source_dpi = round(measured)
    name = (label or "").strip() or "Card back"
    face = CardFaceImage(
        scryfall_id="",
        card_name=name,
        face_name=name,
        set_code="",
        collector_number="",
        png_url="",
        face_index=None,
        total_faces=1,
        lang="en",
        back_hash=back_hash,
    )
    active = active_task_keys(project_tag, db_path=db_path)
    task_ids: list[int] = []
    queued = 0

    def wanted(model_name: str, dpi: int) -> bool:
        if (face.identity_key, None, dpi, model_name) in active:
            return False
        known = db.find_generated_image(face.identity_key, None, model_name, dpi, db_path=db_path)
        if known is not None and Path(known["out_path"]).exists():
            db.add_membership(project_tag, known["id"], db_path=db_path)
            return False
        return True

    common = dict(
        back_hash=back_hash,
        face_index=None,
        face_label=None,
        face_name=name,
        card_name=name,
        set_code="",
        collector_number="",
        png_url="",
        tile_size=tile_size,
        output_dir=output_dir,
        cache_dir=cache_dir,
        weights_dir=weights_dir,
        project_tag=project_tag,
        total_faces=1,
        db_path=db_path,
    )
    if wanted(BACK_SOURCE_MODEL, source_dpi):
        task_ids.extend(
            enqueue_face(
                scryfall_id=None,
                dpi_targets=[source_dpi],
                model=BACK_SOURCE_MODEL,
                task_type="add",
                **common,
            )
        )
        queued += 1
    targets = [
        d
        for d in custom_upscale_targets(
            mode, source_dpi, dpi_targets, scale=model_scale
        )
        if wanted(model, d)
    ]
    if targets:
        task_ids.extend(
            enqueue_face(
                scryfall_id=None, dpi_targets=targets, model=model, task_type="upscale", **common
            )
        )
        queued += len(targets)
    if queued == 0 and on_note:
        on_note("Every requested version of this back already exists or is queued.")
    return queued, 0, task_ids
