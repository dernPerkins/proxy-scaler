"""Tests for Imported Models, DB migration 013, Spandrel validation, API routes, and custom DPIs."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from proxy_scaler import db, imported_models
from proxy_scaler.dpi import (
    CUSTOM_UPSCALE_NATIVE,
    MAX_CUSTOM_DPI,
    MIN_CUSTOM_DPI,
    custom_upscale_targets,
    resolve_dpi_targets,
)
from proxy_scaler.pipeline import output_filename
from proxy_scaler.upscale import (
    DEFAULT_TILE_SIZE,
    IMPORTED_MODEL_GROUP,
    TORCH_DEFAULT_PRESET,
    TORCH_TILE_PRESETS,
    Backend,
    ImportedModelRef,
    effective_tile_size,
    parse_model,
)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


@pytest.fixture
def client(tmp_path: Path, db_path: Path, monkeypatch) -> TestClient:
    db.init_db(db_path)
    monkeypatch.setenv("PROXY_SCALER_DB_PATH", str(db_path))
    monkeypatch.setenv("PROXY_SCALER_WORKER_LOCK_PATH", str(tmp_path / "worker.lock"))
    monkeypatch.chdir(tmp_path)
    from proxy_scaler.api.app import app

    return TestClient(app)


# --- DB migration 013 & CRUD ------------------------------------------------


def test_migration_013_creates_imported_models_from_v12(tmp_path: Path) -> None:
    path = tmp_path / "v12.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE generation_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_tag TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            scryfall_id TEXT,
            custom_hash TEXT,
            back_hash TEXT,
            face_index INTEGER,
            face_label TEXT,
            face_name TEXT NOT NULL,
            card_name TEXT NOT NULL,
            set_code TEXT,
            collector_number TEXT,
            png_url TEXT,
            dpi INTEGER NOT NULL,
            model TEXT NOT NULL,
            tile_size INTEGER NOT NULL DEFAULT 0,
            output_dir TEXT NOT NULL,
            cache_dir TEXT NOT NULL,
            weights_dir TEXT NOT NULL,
            error TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            total_faces INTEGER,
            lang TEXT NOT NULL DEFAULT 'en',
            force INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            image_origin TEXT NOT NULL DEFAULT 'worker',
            task_type TEXT
        )
        """
    )
    conn.execute("PRAGMA user_version = 12")
    conn.commit()
    conn.close()

    db.init_db(path)
    with db.connect(path) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        tables = {
            r[0]
            for r in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "imported_models" in tables


def test_imported_model_crud_and_active_task_count(db_path: Path) -> None:
    db.init_db(db_path)
    mid = "imported_0123456789ab"
    row = db.ImportedModelRow(
        id=mid,
        name="ClearRealityV1",
        short_label="ClearReal",
        filename=f"{mid}.pth",
        format="pth",
        architecture="SPAN",
        scale=4,
        file_size=1024,
        sha256="a" * 64,
        created_at="2026-12-15T00:00:00+00:00",
    )
    db.insert_imported_model(row, db_path=db_path)
    assert [m.id for m in db.list_imported_models(db_path=db_path)] == [mid]
    assert db.get_imported_model(mid, db_path=db_path) == row

    updated = db.update_imported_model(
        mid, name="ClearReality Renamed", short_label="CRV1", db_path=db_path
    )
    assert updated is not None
    assert updated.name == "ClearReality Renamed"
    assert updated.short_label == "CRV1"

    tid = db.enqueue_task(
        "tag1",
        scryfall_id="11111111-1111-1111-1111-111111111111",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="CMD",
        collector_number="261",
        png_url="https://example.com/sol.png",
        dpi=1200,
        model=mid,
        task_type="upscale",
        tile_size=0,
        output_dir="output",
        cache_dir="imgcache",
        weights_dir="weights",
        db_path=db_path,
    )
    assert db.count_active_tasks_for_model(mid, db_path=db_path) == 1
    db.cancel_task(tid, db_path=db_path)
    assert db.count_active_tasks_for_model(mid, db_path=db_path) == 0

    assert db.delete_imported_model(mid, db_path=db_path) is True
    assert db.get_imported_model(mid, db_path=db_path) is None


# --- Output filename parsing ------------------------------------------------


def test_parse_output_filename_supports_imported_model_ids_without_db() -> None:
    mid = "imported_a1b2c3d4e5f6"
    uuid = "11111111-2222-3333-4444-555555555555"

    scry_name = output_filename(
        "Sol Ring", "CMD", "261", None, mid, 1600, lang="ja", scryfall_id=uuid
    )
    parsed = db.parse_output_filename(scry_name)
    assert parsed is not None
    assert parsed["model"] == mid
    assert parsed["dpi"] == 1600
    assert parsed["lang"] == "ja"
    assert parsed["scryfall_id"] == uuid

    custom_hash = "b" * 64
    cust_name = output_filename(
        "My Alter", "", "", None, mid, 1000, custom_hash=custom_hash
    )
    parsed_cust = db.parse_output_filename(cust_name)
    assert parsed_cust is not None
    assert parsed_cust["model"] == mid
    assert parsed_cust["dpi"] == 1000

    back_hash = "c" * 64
    back_name = output_filename(
        "Card Back", "", "", None, mid, 1200, back_hash=back_hash
    )
    parsed_back = db.parse_output_filename(back_name)
    assert parsed_back is not None
    assert parsed_back["model"] == mid
    assert parsed_back["dpi"] == 1200


# --- Helpers & Spandrel validation ------------------------------------------


def test_imported_model_helpers_and_path_safety(tmp_path: Path) -> None:
    assert imported_models.validate_extension("2x-AnimeSharpV4.safetensors") == ".safetensors"
    assert imported_models.validate_extension("ClearRealityV1.PTH") == ".pth"
    with pytest.raises(imported_models.ImportedModelError):
        imported_models.validate_extension("model.onnx")

    mid = imported_models.mint_model_id()
    assert imported_models.is_imported_model_id(mid)
    assert not imported_models.is_imported_model_id("ultrasharp_v2")
    assert not imported_models.is_imported_model_id("imported_bad")

    resolved = imported_models.weights_path_for(mid, f"{mid}.safetensors", tmp_path)
    assert resolved == tmp_path / "imported" / f"{mid}.safetensors"
    with pytest.raises(imported_models.ImportedModelError):
        imported_models.weights_path_for(mid, f"../{mid}.safetensors", tmp_path)
    with pytest.raises(imported_models.ImportedModelError):
        imported_models.weights_path_for(mid, "other.safetensors", tmp_path)

    assert imported_models.derive_display_name("2x-AnimeSharpV4_RCAN.safetensors") == "2x-AnimeSharpV4 RCAN"
    assert len(imported_models.derive_short_label("Very Long Imported Model Name")) <= 12


@pytest.mark.parametrize("scale,arch", [(1, "SCUNet"), (2, "RCAN"), (4, "SPAN")])
def test_inspect_model_file_accepts_rgb_image_descriptors(
    tmp_path: Path, monkeypatch, scale: int, arch: str
) -> None:
    import spandrel

    class FakeImageModelDescriptor:
        def __init__(self, in_ch: int, out_ch: int, sc: int, arch_id: str) -> None:
            self.input_channels = in_ch
            self.output_channels = out_ch
            self.scale = sc
            self.architecture = SimpleNamespace(id=arch_id)

    class FakeLoader:
        def __init__(self, device=None) -> None:
            pass

        def load_from_file(self, path: str):
            return FakeImageModelDescriptor(3, 3, scale, arch)

    monkeypatch.setattr(spandrel, "ImageModelDescriptor", FakeImageModelDescriptor)
    monkeypatch.setattr(spandrel, "ModelLoader", FakeLoader)

    weights = tmp_path / "model.safetensors"
    weights.write_bytes(b"stub")
    info = imported_models.inspect_model_file(weights)
    assert info == {
        "architecture": arch,
        "scale": scale,
        "input_channels": 3,
        "output_channels": 3,
    }


def test_inspect_model_file_rejects_non_rgb_and_non_sr(tmp_path: Path, monkeypatch) -> None:
    import spandrel

    class FakeImageModelDescriptor:
        def __init__(self, in_ch: int, out_ch: int) -> None:
            self.input_channels = in_ch
            self.output_channels = out_ch
            self.scale = 4
            self.architecture = SimpleNamespace(id="SPAN")

    weights = tmp_path / "bad.pth"
    weights.write_bytes(b"stub")

    monkeypatch.setattr(spandrel, "ImageModelDescriptor", FakeImageModelDescriptor)
    monkeypatch.setattr(
        spandrel,
        "ModelLoader",
        lambda device=None: SimpleNamespace(
            load_from_file=lambda p: FakeImageModelDescriptor(1, 1)
        ),
    )
    with pytest.raises(imported_models.ImportedModelError, match="3-channel RGB"):
        imported_models.inspect_model_file(weights)

    monkeypatch.setattr(
        spandrel,
        "ModelLoader",
        lambda device=None: SimpleNamespace(load_from_file=lambda p: object()),
    )
    with pytest.raises(imported_models.ImportedModelError, match="not a supported image-to-image"):
        imported_models.inspect_model_file(weights)

    def _boom(p: str):
        raise RuntimeError("unsupported architecture")

    monkeypatch.setattr(
        spandrel,
        "ModelLoader",
        lambda device=None: SimpleNamespace(load_from_file=_boom),
    )
    with pytest.raises(imported_models.ImportedModelError, match="Kandinsky"):
        imported_models.inspect_model_file(weights)


def test_validate_model_subprocess_rejects_corrupt_file(tmp_path: Path) -> None:
    from proxy_scaler.supervisor import _child_command

    cmd = _child_command("validate-model", [str(tmp_path / "x.pth")])
    assert "proxy_scaler.imported_models" in cmd

    bad = tmp_path / "corrupt.pth"
    bad.write_bytes(b"not a valid torch checkpoint")
    with pytest.raises(imported_models.ImportedModelError, match="Spandrel"):
        imported_models.validate_model_file(bad)


# --- API endpoints & /api/models --------------------------------------------


def test_imported_models_api_lifecycle_and_duplicates(
    client: TestClient, tmp_path: Path, db_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        imported_models,
        "validate_model_file",
        lambda p: {
            "architecture": "RCAN",
            "scale": 2,
            "input_channels": 3,
            "output_channels": 3,
        },
    )

    payload = b"fake-safetensors-weights"
    r1 = client.post(
        "/api/models/imported?filename=2x-AnimeSharpV4_RCAN.safetensors",
        content=payload,
    )
    assert r1.status_code == 201, r1.text
    m1 = r1.json()
    assert imported_models.is_imported_model_id(m1["id"])
    assert m1["name"] == "2x-AnimeSharpV4 RCAN"
    assert m1["architecture"] == "RCAN"
    assert m1["scale"] == 2
    assert (tmp_path / "weights" / "imported" / m1["filename"]).is_file()

    # Uploading identical bytes a second time is allowed and gets a distinct id.
    r2 = client.post(
        "/api/models/imported?filename=2x-AnimeSharpV4_RCAN.safetensors&name=Copy+Two",
        content=payload,
    )
    assert r2.status_code == 201, r2.text
    m2 = r2.json()
    assert m2["id"] != m1["id"]
    assert m2["name"] == "Copy Two"

    # Both appear at the end of GET /api/models under "Imported Models".
    models = client.get("/api/models").json()
    imported_opts = [m for m in models if m["is_imported"]]
    assert [m["value"] for m in imported_opts] == [m1["id"], m2["id"]]
    assert all(m["group"] == IMPORTED_MODEL_GROUP for m in imported_opts)
    assert all(m["backend"] == Backend.TORCH.value for m in imported_opts)
    assert all(m["scale"] == 2 for m in imported_opts)
    assert all(m["architecture"] == "RCAN" for m in imported_opts)
    assert all(
        [p["key"] for p in m["tile_presets"]] == [p.key for p in TORCH_TILE_PRESETS]
        for m in imported_opts
    )
    assert all(m["default_tile_preset"] == TORCH_DEFAULT_PRESET for m in imported_opts)

    # PATCH rename / short label.
    patched = client.patch(
        f"/api/models/imported/{m1['id']}",
        json={"name": "AnimeSharp V4", "short_label": "ASV4"},
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "AnimeSharp V4"
    assert patched.json()["short_label"] == "ASV4"

    assert client.patch(f"/api/models/imported/{m1['id']}", json={"name": "   "}).status_code == 400
    assert client.patch("/api/models/imported/imported_ffffffffffff", json={"name": "X"}).status_code == 404

    # Seed a gallery row + an active task referencing m1; delete blocks while task is active.
    out_file = tmp_path / "output" / "sol.png"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_bytes(b"png")
    with db.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO generated_images (
                scryfall_id, face_index, face_name, card_name, set_code,
                collector_number, model, dpi, native_scale, image_filename,
                out_path, original_path
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "11111111-1111-1111-1111-111111111111",
                None,
                "Sol Ring",
                "Sol Ring",
                "CMD",
                "261",
                m1["id"],
                1200,
                2,
                "sol.png",
                str(out_file),
                str(tmp_path / "orig.png"),
            ),
        )
        conn.commit()
    tid = db.enqueue_task(
        "proj1",
        scryfall_id="11111111-1111-1111-1111-111111111111",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="CMD",
        collector_number="261",
        png_url="https://example.com/sol.png",
        dpi=1200,
        model=m1["id"],
        task_type="upscale",
        tile_size=0,
        output_dir="output",
        cache_dir="imgcache",
        weights_dir="weights",
        db_path=db_path,
    )

    blocked = client.delete(f"/api/models/imported/{m1['id']}")
    assert blocked.status_code == 409

    db.cancel_task(tid, db_path=db_path)
    deleted = client.delete(f"/api/models/imported/{m1['id']}")
    assert deleted.status_code == 200
    assert not (tmp_path / "weights" / "imported" / m1["filename"]).exists()
    # Already-generated image registry row stays intact.
    assert (
        db.find_generated_image(
            "11111111-1111-1111-1111-111111111111", None, m1["id"], 1200, db_path=db_path
        )
        is not None
    )


def test_imported_models_upload_rejects_bad_inputs_and_cleans_up(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    assert (
        client.post("/api/models/imported?filename=bad.onnx", content=b"123").status_code
        == 400
    )
    assert (
        client.post("/api/models/imported?filename=empty.safetensors", content=b"").status_code
        == 400
    )

    def _reject(path: Path):
        raise imported_models.ImportedModelError("Unsupported architecture")

    monkeypatch.setattr(imported_models, "validate_model_file", _reject)
    bad_resp = client.post(
        "/api/models/imported?filename=kandinsky.safetensors", content=b"abc"
    )
    assert bad_resp.status_code == 400
    assert "Unsupported architecture" in bad_resp.json()["detail"]
    imported_dir = tmp_path / "weights" / "imported"
    assert list(imported_dir.glob("*")) == []


# --- DPI, scale & tiling integration ----------------------------------------


def test_custom_dpi_range_and_native_scale() -> None:
    assert resolve_dpi_targets(dpi_targets=[300, 1000, 1600, 2400]) == [
        300,
        1000,
        1600,
        2400,
    ]
    with pytest.raises(ValueError):
        resolve_dpi_targets(dpi_targets=[MIN_CUSTOM_DPI - 1])
    with pytest.raises(ValueError):
        resolve_dpi_targets(dpi_targets=[MAX_CUSTOM_DPI + 1])

    assert custom_upscale_targets(CUSTOM_UPSCALE_NATIVE, 400, [1200], scale=2) == [800]
    assert custom_upscale_targets(CUSTOM_UPSCALE_NATIVE, 1500, [2400], scale=2) == [2400]

    ref = ImportedModelRef(
        value="imported_0123456789ab",
        label="Test",
        short_label="Test",
        architecture="RCAN",
        scale=2,
        filename="imported_0123456789ab.safetensors",
    )
    assert effective_tile_size(ref, 0) == DEFAULT_TILE_SIZE
    assert effective_tile_size(ref, 256) == 256


def test_parse_model_resolves_imported_and_generate_rejects_deleted_or_bad_dpi(
    client: TestClient, db_path: Path
) -> None:
    mid = "imported_112233445566"
    db.insert_imported_model(
        db.ImportedModelRow(
            id=mid,
            name="Test2x",
            short_label="T2x",
            filename=f"{mid}.safetensors",
            format="safetensors",
            architecture="RCAN",
            scale=2,
            file_size=123,
            sha256="d" * 64,
            created_at="2026-12-15T00:00:00+00:00",
        ),
        db_path=db_path,
    )
    resolved = parse_model(mid, db_path=db_path)
    assert isinstance(resolved, ImportedModelRef)
    assert resolved.supported_scales == (2,)

    bad_model_resp = client.post(
        "/api/generate",
        json={
            "project_tag": "proj1",
            "entries": [{"quantity": 1, "name": "Sol Ring"}],
            "model": "imported_deadbeefcafe",
            "dpi_targets": [1200],
            "output_dir": "output",
            "cache_dir": "imgcache",
            "weights_dir": "weights",
        },
    )
    assert bad_model_resp.status_code == 400

    bad_dpi_resp = client.post(
        "/api/generate",
        json={
            "project_tag": "proj1",
            "entries": [{"quantity": 1, "name": "Sol Ring"}],
            "model": mid,
            "dpi_targets": [250],
            "output_dir": "output",
            "cache_dir": "imgcache",
            "weights_dir": "weights",
        },
    )
    assert bad_dpi_resp.status_code == 400
