"""User-imported PyTorch upscale model endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request

from proxy_scaler import db, imported_models
from proxy_scaler.api.deps import get_db_path
from proxy_scaler.api.routers.misc import DEFAULT_WEIGHTS_DIR
from proxy_scaler.api.schemas import (
    DeleteImportedModelOut,
    ImportedModelOut,
    ImportedModelUpdateIn,
)

router = APIRouter(prefix="/api/models/imported", tags=["models"])


def _to_out(row: db.ImportedModelRow) -> ImportedModelOut:
    return ImportedModelOut(
        id=row.id,
        name=row.name,
        short_label=row.short_label,
        filename=row.filename,
        format=row.format,
        architecture=row.architecture,
        scale=row.scale,
        file_size=row.file_size,
        sha256=row.sha256,
        created_at=row.created_at,
    )


def _checked_id(model_id: str) -> str:
    try:
        return imported_models.validate_model_id(model_id)
    except imported_models.ImportedModelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("", response_model=list[ImportedModelOut])
def list_imported_models() -> list[ImportedModelOut]:
    rows = db.list_imported_models(db_path=get_db_path())
    return [_to_out(r) for r in rows]


@router.post("", response_model=ImportedModelOut, status_code=201)
async def upload_imported_model(
    request: Request,
    filename: str = Query(..., min_length=1, max_length=255),
    name: str | None = Query(default=None, max_length=80),
    short_label: str | None = Query(default=None, max_length=20),
    weights_dir: str = Query(default=DEFAULT_WEIGHTS_DIR),
) -> ImportedModelOut:
    try:
        ext = imported_models.validate_extension(filename)
    except imported_models.ImportedModelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dest_dir = imported_models.imported_weights_dir(weights_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_dir / f".upload-{secrets.token_hex(8)}{ext}"
    hasher = hashlib.sha256()
    total_bytes = 0

    try:
        with tmp_path.open("wb") as fh:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > imported_models.MAX_MODEL_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="Model file exceeds the 1 GB upload limit.",
                    )
                hasher.update(chunk)
                fh.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Uploaded model file is empty.")

        try:
            info = await asyncio.to_thread(
                imported_models.validate_model_file, tmp_path
            )
        except imported_models.ImportedModelError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        model_id = imported_models.mint_model_id()
        final_filename = f"{model_id}{ext}"
        final_path = imported_models.weights_path_for(
            model_id, final_filename, weights_dir
        )
        display_name = (
            (name or "").strip()[: imported_models.MAX_NAME_LENGTH]
            or imported_models.derive_display_name(filename)
        )
        badge = (
            (short_label or "").strip()[: imported_models.MAX_SHORT_LABEL_LENGTH]
            or imported_models.derive_short_label(display_name)
        )
        os.replace(tmp_path, final_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    row = db.ImportedModelRow(
        id=model_id,
        name=display_name,
        short_label=badge,
        filename=final_filename,
        format=ext.lstrip("."),
        architecture=info["architecture"],
        scale=int(info["scale"]),
        file_size=total_bytes,
        sha256=hasher.hexdigest(),
        created_at=db._utc_now(),
    )
    try:
        db.insert_imported_model(row, db_path=get_db_path())
    except BaseException:
        final_path.unlink(missing_ok=True)
        raise
    return _to_out(row)


@router.patch("/{model_id}", response_model=ImportedModelOut)
def update_imported_model(
    model_id: str, body: ImportedModelUpdateIn
) -> ImportedModelOut:
    checked = _checked_id(model_id)
    db_path = get_db_path()
    existing = db.get_imported_model(checked, db_path=db_path)
    if existing is None:
        raise HTTPException(status_code=404, detail="Imported model not found.")

    clean_name: str | None = None
    if body.name is not None:
        clean_name = body.name.strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="Model name cannot be blank.")
    clean_short: str | None = None
    if body.short_label is not None:
        clean_short = body.short_label.strip()
        if not clean_short:
            raise HTTPException(
                status_code=400, detail="Short label cannot be blank."
            )

    updated = db.update_imported_model(
        checked, name=clean_name, short_label=clean_short, db_path=db_path
    )
    assert updated is not None
    return _to_out(updated)


@router.delete("/{model_id}", response_model=DeleteImportedModelOut)
def delete_imported_model(
    model_id: str,
    weights_dir: str = Query(default=DEFAULT_WEIGHTS_DIR),
) -> DeleteImportedModelOut:
    checked = _checked_id(model_id)
    db_path = get_db_path()
    existing = db.get_imported_model(checked, db_path=db_path)
    if existing is None:
        raise HTTPException(status_code=404, detail="Imported model not found.")

    if db.count_active_tasks_for_model(checked, db_path=db_path) > 0:
        raise HTTPException(
            status_code=409,
            detail="This model has pending or running tasks. Cancel or wait for them before deleting.",
        )

    db.delete_imported_model(checked, db_path=db_path)
    try:
        weights_path = imported_models.weights_path_for(
            checked, existing.filename, weights_dir
        )
        weights_path.unlink(missing_ok=True)
    except imported_models.ImportedModelError:
        pass
    return DeleteImportedModelOut(deleted=True, id=checked)
