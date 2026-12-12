"""TestClient-based tests for proxy_scaler/api/ — the generation server's
FastAPI layer (Scryfall resolution, download+upscale pipeline, task
queue, gallery, PDF assembly), scoped by an opaque project_tag string
(see ARCHITECTURE.md). Project management itself lives client-side now,
so there's nothing project-CRUD-shaped to test here any more. Uses
tmp_path-isolated SQLite via the same PROXY_SCALER_DB_PATH env var
worker.py/supervisor.py already read (see proxy_scaler/api/deps.py::
get_db_path), and mocks ScryfallClient the same way
test_services_generation.py does — no real network calls."""

from __future__ import annotations

import base64
import io
import os
import time
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from proxy_scaler import db
from proxy_scaler import pdf_jobs
from proxy_scaler.pipeline import FaceResult
from proxy_scaler.scryfall import ScryfallClient

SOL_RING_CARD = {
    "id": "sol-id",
    "name": "Sol Ring",
    "set": "c21",
    "collector_number": "263",
    "image_status": "highres_scan",
    "image_uris": {"png": "https://example.com/sol.png"},
}


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    db_path = tmp_path / "test.db"
    db.init_db(db_path)
    # `backs/` resolves against the process cwd, exactly like output/ and
    # imgcache/ do — without this the Back Image tests below write into
    # the repo root and leave a directory behind.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROXY_SCALER_DB_PATH", str(db_path))
    monkeypatch.setenv("PROXY_SCALER_WORKER_LOCK_PATH", str(tmp_path / "worker.lock"))
    # Not initialized on purpose — card-corpus endpoints must behave as
    # "no corpus imported yet" by default; tests that need one seed it.
    monkeypatch.setenv("PROXY_SCALER_CARD_DB_PATH", str(tmp_path / "cards.db"))
    monkeypatch.setattr(
        ScryfallClient, "resolve_many", lambda self, entries: [(SOL_RING_CARD, [])] * len(entries)
    )
    from proxy_scaler.api.app import app

    return TestClient(app)


def _sol_ring_entry(**overrides) -> dict:
    entry = {
        "quantity": 1,
        "name": "Sol Ring",
        "set_code": "c21",
        "collector_number": "263",
        "raw_line": "1 Sol Ring (c21) 263",
    }
    entry.update(overrides)
    return entry


def _write_gallery_item(
    tmp_path: Path, db_path: Path, project_tag: str, *, model: str = "ultrasharp_v2", **task_overrides
) -> dict:
    """Fakes a completed task's on-disk output + gallery row the way the
    worker normally would, without a real Scryfall/GPU round trip."""
    img_path = tmp_path / "sol_ring.png"
    Image.new("RGBA", (200, 280), (10, 20, 30, 255)).save(img_path, format="PNG")
    result = FaceResult(
        out_path=img_path,
        original_path=img_path,
        scryfall_id="sol-id",
        face_index=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=800,
        model=model,
    )
    task_kwargs = dict(
        id=1,
        project_tag=project_tag,
        status="done",
        scryfall_id="sol-id",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=800,
        model=model,
        tile_size=0,
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path),
        weights_dir=str(tmp_path),
        error=None,
        created_at="2026-01-01T00:00:00Z",
        started_at=None,
        completed_at=None,
        total_faces=None,
    )
    task_kwargs.update(task_overrides)
    task = db.TaskRow(**task_kwargs)
    db.upsert_gallery_item_for_task(task, result, db_path=db_path)
    [item] = db.list_gallery_items(project_tag, db_path=db_path)
    return item


def _write_gallery_item_with_transparent_corner(
    tmp_path: Path, db_path: Path, project_tag: str
) -> dict:
    """Same as _write_gallery_item, but the source PNG has a real
    transparent rounded-corner arc (like an actual Scryfall card image)
    instead of a flat opaque rectangle — needed to exercise
    flatten_corner_alpha's behavior end-to-end through the preview API."""
    img_path = tmp_path / "sol_ring.png"
    img = Image.new("RGBA", (200, 280), (10, 20, 30, 255))
    px = img.load()
    for y in range(12):
        for x in range(12 - y):
            px[x, y] = (0, 0, 0, 0)  # transparent top-left corner arc
    img.save(img_path, format="PNG")
    result = FaceResult(
        out_path=img_path,
        original_path=img_path,
        scryfall_id="sol-id",
        face_index=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=800,
        model="ultrasharp_v2",
    )
    task = db.TaskRow(
        id=1,
        project_tag=project_tag,
        status="done",
        scryfall_id="sol-id",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=800,
        model="ultrasharp_v2",
        tile_size=0,
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path),
        weights_dir=str(tmp_path),
        error=None,
        created_at="2026-01-01T00:00:00Z",
        started_at=None,
        completed_at=None,
        total_faces=None,
    )
    db.upsert_gallery_item_for_task(task, result, db_path=db_path)
    [item] = db.list_gallery_items(project_tag, db_path=db_path)
    return item


def _decode_data_url(data_url: str) -> Image.Image:
    assert data_url.startswith("data:image/jpeg;base64,")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    return Image.open(io.BytesIO(raw)).convert("RGB")


def test_pdf_preview_page_thumbnail_has_no_white_corner_hole(
    client: TestClient, tmp_path: Path
) -> None:
    """Regression guard: the preview grid composites thumbnails
    edge-to-edge, so a rounded-corner arc left transparent (and flattened
    to plain white) shows up as a visible white notch at every card
    corner. The corner pixel must be flattened to the card's own edge
    color, not white — see pipeline.py::_generate_original_thumbnail."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item_with_transparent_corner(tmp_path, db_path, "tag-a")

    resp = client.post("/api/pdf/preview/page", json=_pdf_layout_body(cols=1, rows=1))
    assert resp.status_code == 200
    [slot] = resp.json()["slots"]
    img = _decode_data_url(slot["thumbnail_data_url"])
    r, g, b = img.getpixel((0, 0))
    # Nowhere near white (255,255,255) — should read close to the card's
    # own body color (10, 20, 30), not the old white-background flatten.
    assert (r, g, b) != (255, 255, 255)
    assert r < 100 and g < 100 and b < 100


def test_pdf_preview_page_bleed_grows_the_actual_image(
    client: TestClient, tmp_path: Path
) -> None:
    """Regression guard: raising bleed_mm must genuinely edge-extend the
    preview art (matching build_pdf's real add_bleed step), not just grow
    the CSS box the same static image gets stretched into — the reported
    bug was that increasing bleed only made cards look bigger with no
    real bleed content."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    small = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(cols=1, rows=1, bleed_mm=0.5)
    )
    large = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(cols=1, rows=1, bleed_mm=6.0)
    )
    assert small.status_code == 200 and large.status_code == 200
    small_img = _decode_data_url(small.json()["slots"][0]["thumbnail_data_url"])
    large_img = _decode_data_url(large.json()["slots"][0]["thumbnail_data_url"])
    assert large_img.width > small_img.width
    assert large_img.height > small_img.height


def test_health(client: TestClient) -> None:
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_version_reports_the_package_version(client: TestClient) -> None:
    """The client's drift warning compares its own version against this —
    it must track proxy_scaler.__version__ (the copy set-version.py keeps
    in lockstep with pyproject), not a second hand-maintained string."""
    import proxy_scaler

    resp = client.get("/api/version")
    assert resp.status_code == 200
    assert resp.json() == {"version": proxy_scaler.__version__}


def test_list_models_matches_upscale_model_enum(client: TestClient) -> None:
    """Regression guard: the frontend's model dropdown must read this
    list, not hardcode it — a hardcoded copy in the React rewrite
    silently dropped two real models. Assert this endpoint stays in
    lockstep with the enum itself, not a second hand-maintained list."""
    from proxy_scaler.upscale import UpscaleModel

    from proxy_scaler.upscale import model_available

    resp = client.get("/api/models")
    assert resp.status_code == 200
    models = resp.json()
    # Every model this build can run — a runtime missing from the build
    # (ONNX Runtime on macOS) hides its models instead of failing them.
    available = {m.value for m in UpscaleModel if model_available(m)}
    assert {m["value"] for m in models} == available
    assert len(models) == len(available)
    for m in models:
        assert m["label"]
        assert m["speed"]


def test_list_models_carries_backend_group_and_vram_presets(client: TestClient) -> None:
    """The dropdown groups on the server's word: torch models under
    "Models" with no presets, Vulkan (ncnn) models under "Vulkan Models"
    ("GPU-Universal Models" on Windows) with the VRAM tiers and the medium
    default."""
    from proxy_scaler.upscale import (
        NCNN_DEFAULT_PRESET,
        NCNN_MODELS,
        NCNN_TILE_PRESETS,
        Backend,
        model_group,
    )

    gpu_group = model_group(Backend.NCNN)
    models = {m["value"]: m for m in client.get("/api/models").json()}
    ncnn_ids = {m.value for m in NCNN_MODELS}
    for value, m in models.items():
        if value in ncnn_ids:
            assert m["backend"] == "ncnn" and m["group"] == gpu_group
            assert [p["key"] for p in m["tile_presets"]] == [p.key for p in NCNN_TILE_PRESETS]
            assert [p["tile"] for p in m["tile_presets"]] == [p.tile for p in NCNN_TILE_PRESETS]
            assert m["default_tile_preset"] == NCNN_DEFAULT_PRESET
        elif m["backend"] == "onnx":
            assert m["group"] == gpu_group
            assert [p["key"] for p in m["tile_presets"]] == ["low", "medium", "high"]
            assert m["default_tile_preset"] == "medium"
        else:
            assert m["backend"] == "torch" and m["group"] == "Models"
            assert [p["key"] for p in m["tile_presets"]] == ["auto"] + [p.key for p in NCNN_TILE_PRESETS]
            assert m["tile_presets"][0]["tile"] == 0
            assert m["default_tile_preset"] == "auto"
    assert "realesrgan_anime_fast_vk" in ncnn_ids
    # Torch ids come first so the "Models" group leads the dropdown.
    order = [m["group"] for m in client.get("/api/models").json()]
    assert order.index(gpu_group) > order.index("Models")


def test_device_returns_the_probe_result(client: TestClient) -> None:
    """The probe itself runs in a child process (tests/test_device_probe.py
    covers what it reports); the endpoint just hands its answer back."""
    probed = {"kind": "gpu", "backend": "cuda", "vulkan": True, "webgpu": False}
    with patch("proxy_scaler.device_probe.probe_device", return_value=probed):
        resp = client.get("/api/device")
    assert resp.status_code == 200
    assert resp.json() == probed


def test_device_answers_503_when_the_probe_crashes(client: TestClient) -> None:
    """A GPU driver crash in the probe child must not take the server down:
    the endpoint fails, and the client keeps its default-model guess."""
    from proxy_scaler.device_probe import DeviceProbeFailed

    with patch(
        "proxy_scaler.device_probe.probe_device",
        side_effect=DeviceProbeFailed("GPU probe exited (code 0xC0000005) without a result"),
    ):
        resp = client.get("/api/device")
    assert resp.status_code == 503
    assert "0xC0000005" in resp.json()["detail"]
    assert client.get("/api/health").status_code == 200


def test_get_paths_resolves_against_server_cwd(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    # The relative defaults ("output" etc.) are meaningful only relative
    # to the serving process's cwd — that resolution contract is the whole
    # point of the endpoint, so pin it by moving the cwd.
    monkeypatch.chdir(tmp_path)
    resp = client.get("/api/paths")
    assert resp.status_code == 200
    assert resp.json() == {
        "output_dir": str(tmp_path / "output"),
        "cache_dir": str(tmp_path / "imgcache"),
        "weights_dir": str(tmp_path / "weights"),
        # A sibling of output/ and imgcache/, never inside either — that
        # placement is what exempts Back Images from the wipe paths, so it
        # belongs in the contract this test pins.
        "backs_dir": str(tmp_path / "backs"),
    }


def test_resolve_returns_canonical_identity(client: TestClient) -> None:
    resp = client.post("/api/resolve", json={"entries": [_sol_ring_entry()]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["failed"] == []
    assert len(body["resolved"]) == 1
    card = body["resolved"][0]
    assert card["quantity"] == 1
    assert len(card["faces"]) == 1
    assert card["faces"][0]["scryfall_id"] == "sol-id"
    assert card["faces"][0]["card_name"] == "Sol Ring"


def test_resolve_carries_the_printings_rarity(client: TestClient, monkeypatch) -> None:
    # The client stores it with the pinned card, so set symbols are
    # colored on load without a second round-trip.
    card = {**SOL_RING_CARD, "rarity": "uncommon"}
    monkeypatch.setattr(
        ScryfallClient, "resolve_many", lambda self, entries: [(card, [])] * len(entries)
    )
    resp = client.post("/api/resolve", json={"entries": [_sol_ring_entry()]})
    assert resp.status_code == 200
    assert resp.json()["resolved"][0]["faces"][0]["rarity"] == "uncommon"


def test_resolve_carries_the_cards_sort_data(client: TestClient, monkeypatch) -> None:
    card = {**SOL_RING_CARD, "type_line": "Artifact", "cmc": 1.0, "colors": []}
    monkeypatch.setattr(
        ScryfallClient, "resolve_many", lambda self, entries: [(card, [])] * len(entries)
    )
    face = client.post("/api/resolve", json={"entries": [_sol_ring_entry()]}).json()[
        "resolved"
    ][0]["faces"][0]
    assert (face["type_line"], face["mana_value"], face["colors"]) == ("Artifact", 1.0, "")


def test_resolve_rarity_is_null_when_unknown(client: TestClient) -> None:
    resp = client.post("/api/resolve", json={"entries": [_sol_ring_entry()]})
    assert resp.json()["resolved"][0]["faces"][0]["rarity"] is None


def test_resolve_empty_entries_is_a_noop(client: TestClient) -> None:
    resp = client.post("/api/resolve", json={"entries": []})
    assert resp.status_code == 200
    assert resp.json() == {"resolved": [], "failed": []}


def test_resolve_reports_scryfall_failures(client: TestClient, monkeypatch) -> None:
    from proxy_scaler.scryfall import ScryfallError

    monkeypatch.setattr(
        ScryfallClient, "resolve_many", lambda self, entries: [ScryfallError("not found")]
    )
    resp = client.post("/api/resolve", json={"entries": [_sol_ring_entry()]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["resolved"] == []
    assert len(body["failed"]) == 1
    assert "not found" in body["failed"][0]["error"]


def test_generate_enqueues_tasks_for_pushed_entries(
    client: TestClient, tmp_path: Path
) -> None:
    resp = client.post(
        "/api/generate",
        json={
            "project_tag": "tag-a",
            "entries": [_sol_ring_entry()],
            "model": "ultrasharp_v2",
            "dpi_targets": [800],
            "skip_existing": False,
            "output_dir": str(tmp_path / "out"),
            "cache_dir": str(tmp_path / "cache"),
            "weights_dir": str(tmp_path / "weights"),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["queued"] == 1
    assert len(body["task_ids"]) == 1

    resp = client.get("/api/tasks", params={"project_tag": "tag-a"})
    assert resp.status_code == 200
    tasks = resp.json()
    assert len(tasks) == 1
    assert tasks[0]["status"] == "pending"
    assert tasks[0]["dpi"] == 800
    assert tasks[0]["project_tag"] == "tag-a"
    assert tasks[0]["task_type"] == "upscale"

    # A different project_tag sees none of this project's tasks.
    assert client.get("/api/tasks", params={"project_tag": "tag-b"}).json() == []


def test_generate_requires_at_least_one_dpi(client: TestClient, tmp_path: Path) -> None:
    resp = client.post(
        "/api/generate",
        json={
            "project_tag": "tag-a",
            "entries": [_sol_ring_entry()],
            "model": "ultrasharp_v2",
            "dpi_targets": [],
            "output_dir": str(tmp_path / "out"),
            "cache_dir": str(tmp_path / "cache"),
            "weights_dir": str(tmp_path / "weights"),
        },
    )
    assert resp.status_code == 400


def test_generate_requires_at_least_one_entry(client: TestClient, tmp_path: Path) -> None:
    resp = client.post(
        "/api/generate",
        json={
            "project_tag": "tag-a",
            "entries": [],
            "model": "ultrasharp_v2",
            "dpi_targets": [800],
            "output_dir": str(tmp_path / "out"),
            "cache_dir": str(tmp_path / "cache"),
            "weights_dir": str(tmp_path / "weights"),
        },
    )
    assert resp.status_code == 400


def test_task_cancel(client: TestClient, tmp_path: Path) -> None:
    resp = client.post(
        "/api/generate",
        json={
            "project_tag": "tag-a",
            "entries": [_sol_ring_entry()],
            "model": "ultrasharp_v2",
            "dpi_targets": [800],
            "skip_existing": False,
            "output_dir": str(tmp_path / "out"),
            "cache_dir": str(tmp_path / "cache"),
            "weights_dir": str(tmp_path / "weights"),
        },
    )
    task_id = resp.json()["task_ids"][0]
    resp = client.post(f"/api/tasks/{task_id}/cancel")
    assert resp.status_code == 200
    assert resp.json() == {"canceled": True}
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "canceled"


def test_cancel_all_tasks_cancels_only_pending(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    resp = client.post(
        "/api/generate",
        json={
            "project_tag": "tag-a",
            "entries": [_sol_ring_entry()],
            "model": "ultrasharp_v2",
            "dpi_targets": [800],
            "skip_existing": False,
            "output_dir": str(tmp_path / "out"),
            "cache_dir": str(tmp_path / "cache"),
            "weights_dir": str(tmp_path / "weights"),
        },
    )
    pending_id = resp.json()["task_ids"][0]
    done_id = db.enqueue_task(
        "tag-a",
        scryfall_id="sol-id",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=800,
        model="ultrasharp_v2",
        task_type="upscale",
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path),
        weights_dir=str(tmp_path),
        db_path=db_path,
    )
    db.mark_task_done(done_id, db_path=db_path)

    resp = client.post("/api/tasks/cancel-all")
    assert resp.status_code == 200
    assert resp.json() == {"canceled": 1}
    assert client.get(f"/api/tasks/{pending_id}").json()["status"] == "canceled"
    assert client.get(f"/api/tasks/{done_id}").json()["status"] == "done"

    # No-op on a second call — nothing left pending.
    resp = client.post("/api/tasks/cancel-all")
    assert resp.json() == {"canceled": 0}


def test_cancel_all_include_running_requires_held_worker(
    client: TestClient, tmp_path: Path
) -> None:
    """include_running is only safe while the worker is held (a held
    worker has claimed nothing, so 'running' rows are provable orphans);
    against a possibly-live worker it must be refused, or the worker would
    overwrite 'canceled' with 'done'/'failed' when the task finishes."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    orphan_id = _enqueue_for_tag(tmp_path, db_path, "tag-a")
    assert db.claim_next_task(db_path=db_path).id == orphan_id  # -> 'running'

    resp = client.post("/api/tasks/cancel-all", params={"include_running": True})
    assert resp.status_code == 409
    assert client.get(f"/api/tasks/{orphan_id}").json()["status"] == "running"

    db.set_worker_hold(True, db_path=db_path)
    resp = client.post("/api/tasks/cancel-all", params={"include_running": True})
    assert resp.status_code == 200
    assert resp.json() == {"canceled": 1}
    task = client.get(f"/api/tasks/{orphan_id}").json()
    assert task["status"] == "canceled"
    assert task["started_at"] is None


def _enqueue_for_tag(tmp_path: Path, db_path: str, project_tag: str, **overrides) -> int:
    """Queue one pending task straight into the DB, skipping /api/generate
    (and its Scryfall round trip) — for tests that only care about the
    task rows themselves."""
    kwargs = dict(
        scryfall_id="sol-id",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=800,
        model="ultrasharp_v2",
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path),
        weights_dir=str(tmp_path),
        task_type="upscale",
        db_path=db_path,
    )
    kwargs.update(overrides)
    return db.enqueue_task(project_tag, **kwargs)


def _enqueue_and_fail(tmp_path: Path, db_path: str, *, model: str, dpi: int) -> int:
    task_id = _enqueue_for_tag(tmp_path, db_path, "tag-a", model=model, dpi=dpi)
    db.mark_task_failed(task_id, "disk full", db_path=db_path)
    return task_id


def test_task_retry_requeues_failed_task(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    task_id = _enqueue_and_fail(tmp_path, db_path, model="ultrasharp_v2", dpi=800)

    resp = client.post(f"/api/tasks/{task_id}/retry")
    assert resp.status_code == 200
    assert resp.json() == {"retried": True}
    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["status"] == "pending"
    assert task["error"] is None

    # No-op — task is pending now, not failed.
    resp = client.post(f"/api/tasks/{task_id}/retry")
    assert resp.json() == {"retried": False}


def test_retry_all_only_matches_project_model_and_dpi(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    matching_id = _enqueue_and_fail(tmp_path, db_path, model="ultrasharp_v2", dpi=800)
    wrong_dpi_id = _enqueue_and_fail(tmp_path, db_path, model="ultrasharp_v2", dpi=1200)
    wrong_model_id = _enqueue_and_fail(tmp_path, db_path, model="illustrationjanai", dpi=800)

    resp = client.post(
        "/api/tasks/retry-all",
        params={"project_tag": "tag-a", "model": "ultrasharp_v2", "dpi": [800]},
    )
    assert resp.status_code == 200
    assert resp.json() == {"retried": 1}
    assert client.get(f"/api/tasks/{matching_id}").json()["status"] == "pending"
    assert client.get(f"/api/tasks/{wrong_dpi_id}").json()["status"] == "failed"
    assert client.get(f"/api/tasks/{wrong_model_id}").json()["status"] == "failed"


def test_worker_status_not_running(client: TestClient) -> None:
    resp = client.get("/api/worker/status")
    assert resp.status_code == 200
    assert resp.json() == {"running": False, "held": False, "cpu_fallback": None}


def test_worker_status_reports_hold_and_release_clears_it(client: TestClient) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    db.set_worker_hold(True, db_path=db_path)

    resp = client.get("/api/worker/status")
    assert resp.json()["held"] is True

    resp = client.post("/api/worker/release")
    assert resp.status_code == 200
    assert resp.json() == {"released": True}
    assert client.get("/api/worker/status").json()["held"] is False

    # Idempotent — a repeat release just reports there was nothing held.
    resp = client.post("/api/worker/release")
    assert resp.json() == {"released": False}


def test_gallery_list_empty_project(client: TestClient) -> None:
    resp = client.get("/api/gallery", params={"project_tag": "tag-a"})
    assert resp.status_code == 200
    assert resp.json() == []


def test_gallery_list_and_fetch_images(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.get("/api/gallery", params={"project_tag": "tag-a"})
    assert resp.status_code == 200
    listed = resp.json()
    assert len(listed) == 1
    assert listed[0]["id"] == item["id"]
    assert listed[0]["scryfall_id"] == "sol-id"

    resp = client.get(f"/api/gallery/{item['id']}/full")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert len(resp.content) > 0

    resp = client.get(f"/api/gallery/{item['id']}/original")
    assert resp.status_code == 200


def test_gallery_thumb_is_downscaled_and_tracks_file_changes(
    client: TestClient, tmp_path: Path
) -> None:
    """The gallery tile route serves a bounded-size WebP, keeps alpha, and
    a regenerated file (same path, new content) isn't served stale."""
    from io import BytesIO

    from PIL import Image

    from proxy_scaler.api.routers.gallery import THUMB_MAX_PX

    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-a")
    out_path = Path(item["out_path"])
    src = Image.new("RGBA", (1500, 2100), (200, 10, 10, 255))
    src.paste((0, 0, 0, 0), (0, 0, 300, 300))  # transparent corner, like a real card
    src.save(out_path)

    resp = client.get(f"/api/gallery/{item['id']}/thumb")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"
    thumb = Image.open(BytesIO(resp.content))
    assert max(thumb.size) == THUMB_MAX_PX
    assert thumb.size == (457, 640)
    thumb = thumb.convert("RGBA")
    assert thumb.getpixel((5, 5))[3] == 0  # alpha kept through WebP
    assert thumb.getpixel((300, 400))[3] == 255
    etag = resp.headers["etag"]

    resp = client.get(f"/api/gallery/{item['id']}/thumb", headers={"If-None-Match": etag})
    assert resp.status_code == 304

    # Regenerate: new content, same path. mtime may not tick at 1s
    # resolution on every filesystem, so also change the size.
    Image.new("RGB", (1500, 2101), (10, 10, 200)).save(out_path)
    resp = client.get(f"/api/gallery/{item['id']}/thumb", headers={"If-None-Match": etag})
    assert resp.status_code == 200
    assert resp.headers["etag"] != etag
    assert Image.open(BytesIO(resp.content)).getpixel((10, 10))[2] > 150

    resp = client.get("/api/gallery/999/thumb")
    assert resp.status_code == 404


def test_gallery_image_not_found(client: TestClient) -> None:
    resp = client.get("/api/gallery/999/full")
    assert resp.status_code == 404


def test_regenerate_gallery_item_redoes_exact_variant(
    client: TestClient, tmp_path: Path
) -> None:
    """Redo one exact existing variant unchanged. The endpoint looks up
    scryfall_id/png_url/model/dpi from the stored gallery item
    server-side — the client only ever supplies a gallery_item_id (+
    tile_size/output paths), never those low-level fields."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post(
        f"/api/gallery/{item['id']}/regenerate",
        json={
            # Registry rows are global (shared via memberships), so the
            # client says which project the regeneration belongs to.
            "project_tag": "tag-a",
            "output_dir": str(tmp_path),
            "cache_dir": str(tmp_path),
            "weights_dir": str(tmp_path),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["queued"] == 1
    assert len(body["task_ids"]) == 1

    new_task = client.get(f"/api/tasks/{body['task_ids'][0]}").json()
    assert new_task["scryfall_id"] == "sol-id"
    assert new_task["dpi"] == 800
    assert new_task["model"] == "ultrasharp_v2"
    assert new_task["project_tag"] == "tag-a"


def test_regenerate_gallery_item_not_found(client: TestClient, tmp_path: Path) -> None:
    resp = client.post(
        "/api/gallery/999/regenerate",
        json={
            "project_tag": "tag-a",
            "output_dir": str(tmp_path),
            "cache_dir": str(tmp_path),
            "weights_dir": str(tmp_path),
        },
    )
    assert resp.status_code == 404


def test_generate_downloads_enqueues_sentinel_tasks(
    client: TestClient, tmp_path: Path
) -> None:
    from proxy_scaler.dpi import ORIGINAL_DPI, ORIGINAL_MODEL

    resp = client.post(
        "/api/generate/downloads",
        json={
            "project_tag": "tag-a",
            "entries": [_sol_ring_entry()],
            "output_dir": str(tmp_path / "out"),
            "cache_dir": str(tmp_path / "cache"),
            "weights_dir": str(tmp_path / "weights"),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["queued"] == 1
    assert len(body["task_ids"]) == 1

    [task] = client.get("/api/tasks", params={"project_tag": "tag-a"}).json()
    assert task["status"] == "pending"
    assert task["dpi"] == ORIGINAL_DPI
    assert task["model"] == ORIGINAL_MODEL


def test_generate_downloads_requires_entries(client: TestClient, tmp_path: Path) -> None:
    resp = client.post(
        "/api/generate/downloads",
        json={
            "project_tag": "tag-a",
            "entries": [],
            "output_dir": str(tmp_path / "out"),
            "cache_dir": str(tmp_path / "cache"),
            "weights_dir": str(tmp_path / "weights"),
        },
    )
    assert resp.status_code == 400


def test_refetch_original_enqueues_download_from_any_variant(
    client: TestClient, tmp_path: Path
) -> None:
    """Re-Fetch works from an UPSCALE row's id too — it always enqueues the
    (300, "original") download variant, never a regen of the row's own
    model/dpi."""
    from proxy_scaler.dpi import ORIGINAL_DPI, ORIGINAL_MODEL

    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-a")

    body_json = {
        "project_tag": "tag-a",
        "output_dir": str(tmp_path),
        "cache_dir": str(tmp_path),
        "weights_dir": str(tmp_path),
    }
    resp = client.post(f"/api/gallery/{item['id']}/refetch", json=body_json)
    assert resp.status_code == 200
    body = resp.json()
    assert body["queued"] == 1

    new_task = client.get(f"/api/tasks/{body['task_ids'][0]}").json()
    assert new_task["scryfall_id"] == "sol-id"
    assert new_task["dpi"] == ORIGINAL_DPI
    assert new_task["model"] == ORIGINAL_MODEL

    # A second click while the first is still pending is a no-op, not a
    # duplicate task.
    resp = client.post(f"/api/gallery/{item['id']}/refetch", json=body_json)
    assert resp.status_code == 200
    assert resp.json()["queued"] == 0


def test_refetch_original_not_found(client: TestClient, tmp_path: Path) -> None:
    resp = client.post(
        "/api/gallery/999/refetch",
        json={
            "project_tag": "tag-a",
            "output_dir": str(tmp_path),
            "cache_dir": str(tmp_path),
            "weights_dir": str(tmp_path),
        },
    )
    assert resp.status_code == 404


def _pdf_layout_body(**overrides) -> dict:
    body = dict(
        project_tag="tag-a",
        entries=[_sol_ring_entry()],
        page_width_mm=210.0,
        page_height_mm=297.0,
        cols=3,
        rows=3,
        export_dpi=800,
        # Required with no server-side default, on purpose: that is what
        # makes an older client's `show_cut_lines` request a 422 rather
        # than a silent render with guide settings nobody chose. Every
        # request body in these tests therefore carries all four.
        hide_card_guides_front=False,
        hide_page_guides_front=False,
        hide_card_guides_back=True,
        hide_page_guides_back=True,
    )
    body.update(overrides)
    return body


def test_pdf_preview_no_entries_is_400(client: TestClient) -> None:
    resp = client.post("/api/pdf/preview", json=_pdf_layout_body(entries=[]))
    assert resp.status_code == 400


def test_pdf_preview_zero_units_when_nothing_generated(client: TestClient) -> None:
    """An entry with no generated image at all contributes zero print units
    and is reported in `missing` — the decklist is authoritative, so a card
    that was never generated is a real problem to surface, not something to
    silently print anyway."""
    resp = client.post("/api/pdf/preview", json=_pdf_layout_body())
    assert resp.status_code == 200
    body = resp.json()
    assert body["units"] == 0
    assert body["page_count"] == 0
    assert body["missing"] == ["Sol Ring [C21 263]"]


def test_pdf_generate_returns_real_pdf_file(client: TestClient, tmp_path: Path) -> None:
    """The concrete fix for the reported download bug: a real file
    response with correct headers and non-trivial byte length, instead
    of Streamlit's download-attribute-based st.download_button."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post("/api/pdf", json=_pdf_layout_body(project_name="Deck"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert "attachment" in resp.headers["content-disposition"]
    assert "Deck.pdf" in resp.headers["content-disposition"]
    assert len(resp.content) > 100  # a real, non-trivial PDF, not an empty stub


def test_pdf_generate_falls_back_to_a_dated_filename(client: TestClient, tmp_path: Path) -> None:
    """An Unnamed Project has no project_name, and the opaque project_tag
    is no name to hand a user — the download would arrive as a 32-char hex
    string. The dated fallback is shared with the client's save-dialog
    default (PdfPage.tsx) so the two agree."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post("/api/pdf", json=_pdf_layout_body(project_name=""))
    assert resp.status_code == 200
    expected = f"proxy-scaler-{date.today().isoformat()}.pdf"
    assert f'filename="{expected}"' in resp.headers["content-disposition"]
    assert "tag-a" not in resp.headers["content-disposition"]


def test_pdf_preview_page_has_no_marks_without_a_cutter(client: TestClient) -> None:
    resp = client.post("/api/pdf/preview/page", json=_pdf_layout_body())
    assert resp.status_code == 200
    body = resp.json()
    assert body["registration_marks"] == []
    assert body["registration_keep_out"] == []
    assert body["registration_conflict"] is False


def test_pdf_preview_page_reports_marks_and_conflict_for_silhouette(
    client: TestClient, tmp_path: Path
) -> None:
    """The app's default 3x3 grid runs under the top-left square — the
    warning fires the moment a cutter is picked, which is the point."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post("/api/pdf/preview/page", json=_pdf_layout_body(cutter="silhouette"))
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["registration_marks"]) == 5
    assert len(body["registration_keep_out"]) == 3
    assert body["registration_conflict"] is True
    assert {"x_mm": 10.0, "y_mm": 10.0, "w_mm": 5.0, "h_mm": 5.0} in body["registration_marks"]

    four = client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(cutter="silhouette", cutter_mark_style="four_point"),
    ).json()
    assert len(four["registration_marks"]) == 8
    assert len(four["registration_keep_out"]) == 4

    clear = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(cutter="silhouette", cols=2, rows=2)
    ).json()
    assert clear["registration_conflict"] is False


def test_pdf_preview_page_hides_marks_on_the_back_by_default(
    client: TestClient, tmp_path: Path
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    common = dict(
        cutter="silhouette",
        back_printing=True,
        preview_back_page=True,
        reverse_fill="blank",
    )
    hidden = client.post("/api/pdf/preview/page", json=_pdf_layout_body(**common)).json()
    assert hidden["registration_marks"] == []
    assert hidden["registration_conflict"] is False
    shown = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(hide_cutter_marks_back=False, **common)
    ).json()
    assert len(shown["registration_marks"]) == 5


def test_pdf_generate_accepts_cutter_fields(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    plain = client.post("/api/pdf", json=_pdf_layout_body())
    marked = client.post(
        "/api/pdf",
        json=_pdf_layout_body(cutter="silhouette", cutter_orientation="landscape", cutter_inset_mm=12.0),
    )
    assert plain.status_code == 200 and marked.status_code == 200
    assert len(marked.content) > len(plain.content)


def test_pdf_layout_rejects_an_unknown_cutter(client: TestClient) -> None:
    resp = client.post("/api/pdf/preview", json=_pdf_layout_body(cutter="cricut"))
    assert resp.status_code == 422


def test_cut_file_returns_svg_with_project_filename(client: TestClient) -> None:
    """No gallery item written on purpose: the cut file is pure geometry
    and must work before a single card has been generated."""
    resp = client.post(
        "/api/pdf/cut-file", json=_pdf_layout_body(cutter="silhouette", project_name="Deck")
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/svg+xml")
    assert 'filename="Deck-cut.svg"' in resp.headers["content-disposition"]
    from xml.etree import ElementTree as ET

    root = ET.fromstring(resp.content)
    assert root.tag.endswith("svg")
    assert root.get("width") == "210.000mm"


def test_cut_file_without_a_cutter_is_trim_boxes_only(client: TestClient) -> None:
    """No cutter selected still gets a cut file — the Cricut route, which
    cuts against the mat and cannot scan marks — with no marks layer."""
    resp = client.post("/api/pdf/cut-file", json=_pdf_layout_body(project_name="Deck"))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/svg+xml")
    assert 'filename="Deck-cut.svg"' in resp.headers["content-disposition"]
    from xml.etree import ElementTree as ET

    root = ET.fromstring(resp.content)
    groups = [g.get("id") for g in root.findall("{http://www.w3.org/2000/svg}g")]
    assert groups == ["cut-lines"]
    assert root.get("width") == "210.000mm"


def _write_alpha_bolt(tmp_path: Path, db_path: Path, project_tag: str) -> None:
    """A Limited Edition Alpha card in the gallery, next to whatever else
    the test wrote: the set code is all Radius' Proper Alpha Cards looks at."""
    img_path = tmp_path / "bolt.png"
    Image.new("RGBA", (200, 280), (90, 20, 10, 255)).save(img_path, format="PNG")
    common = dict(
        scryfall_id="bolt-id",
        face_index=None,
        face_name="Lightning Bolt",
        card_name="Lightning Bolt",
        set_code="lea",
        collector_number="161",
        png_url="https://example.com/bolt.png",
        dpi=800,
        model="ultrasharp_v2",
    )
    result = FaceResult(out_path=img_path, original_path=img_path, **common)
    task = db.TaskRow(
        id=2,
        project_tag=project_tag,
        status="done",
        face_label=None,
        tile_size=0,
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path),
        weights_dir=str(tmp_path),
        error=None,
        created_at="2026-01-01T00:00:00Z",
        started_at=None,
        completed_at=None,
        total_faces=None,
        **common,
    )
    db.upsert_gallery_item_for_task(task, result, db_path=db_path)


def _bolt_entry() -> dict:
    return _sol_ring_entry(
        name="Lightning Bolt",
        set_code="lea",
        collector_number="161",
        raw_line="1 Lightning Bolt (lea) 161",
    )


def _cut_rx(svg: bytes | str) -> list[float]:
    from xml.etree import ElementTree as ET

    root = ET.fromstring(svg)
    return [float(r.get("rx")) for r in root.iter("{http://www.w3.org/2000/svg}rect")]


def test_cut_file_corner_follows_corner_radius(client: TestClient, tmp_path: Path) -> None:
    from proxy_scaler.pdf_layout import ALPHA_CORNER_RADIUS_MM, CARD_CORNER_RADIUS_MM

    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    _write_alpha_bolt(tmp_path, db_path, "tag-a")
    entries = [_bolt_entry(), _sol_ring_entry()]

    off = client.post("/api/pdf/cut-file", json=_pdf_layout_body(entries=entries))
    assert off.headers["content-type"].startswith("image/svg+xml")
    assert set(_cut_rx(off.content)) == {CARD_CORNER_RADIUS_MM}

    every = client.post(
        "/api/pdf/cut-file", json=_pdf_layout_body(entries=entries, corner_radius="all_cards")
    )
    assert every.headers["content-type"].startswith("image/svg+xml")
    assert set(_cut_rx(every.content)) == {ALPHA_CORNER_RADIUS_MM}

    # Custom: every card at the radius given, one SVG.
    own = client.post(
        "/api/pdf/cut-file",
        json=_pdf_layout_body(entries=entries, corner_radius="custom", custom_corner_radius_mm=3.2),
    )
    assert own.headers["content-type"].startswith("image/svg+xml")
    assert set(_cut_rx(own.content)) == {3.2}
    bad = client.post(
        "/api/pdf/cut-file",
        json=_pdf_layout_body(entries=entries, corner_radius="custom", custom_corner_radius_mm=-1),
    )
    assert bad.status_code == 422

    # Proper Alpha Cards with no Alpha card in the deck: still the one SVG.
    no_alpha = client.post(
        "/api/pdf/cut-file",
        json=_pdf_layout_body(entries=[_sol_ring_entry()], corner_radius="alpha_cards"),
    )
    assert no_alpha.headers["content-type"].startswith("image/svg+xml")
    assert set(_cut_rx(no_alpha.content)) == {CARD_CORNER_RADIUS_MM}

    # With one: a ZIP, one SVG per sheet, the Alpha card's cell rounder.
    import zipfile

    mixed = client.post(
        "/api/pdf/cut-file",
        json=_pdf_layout_body(entries=entries, corner_radius="alpha_cards", project_name="Deck"),
    )
    assert mixed.status_code == 200
    assert mixed.headers["content-type"] == "application/zip"
    assert 'filename="Deck-cut.zip"' in mixed.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(mixed.content)) as archive:
        assert archive.namelist() == ["Deck-cut-page-01.svg"]
        rx = _cut_rx(archive.read("Deck-cut-page-01.svg"))
    assert rx.count(ALPHA_CORNER_RADIUS_MM) == 1
    assert rx.count(CARD_CORNER_RADIUS_MM) == 8


def test_pdf_preview_page_reports_each_cells_corner_radius(
    client: TestClient, tmp_path: Path
) -> None:
    from proxy_scaler.pdf_layout import ALPHA_CORNER_RADIUS_MM, CARD_CORNER_RADIUS_MM

    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    _write_alpha_bolt(tmp_path, db_path, "tag-a")
    body = _pdf_layout_body(
        entries=[_sol_ring_entry(), _bolt_entry()],
        corner_radius="alpha_cards",
        card_guide_corners="rounded",
    )
    page = client.post("/api/pdf/preview/page", json=body).json()
    assert page["corner_radius"] == "alpha_cards"
    assert page["corner_radius_mm"] == pytest.approx(CARD_CORNER_RADIUS_MM)
    radii = {s["card_name"]: s["corner_radius_mm"] for s in page["slots"]}
    assert radii["Lightning Bolt"] == pytest.approx(ALPHA_CORNER_RADIUS_MM)
    assert radii["Sol Ring"] == pytest.approx(CARD_CORNER_RADIUS_MM)


def test_pdf_preview_page_no_entries_is_400(client: TestClient) -> None:
    resp = client.post("/api/pdf/preview/page", json=_pdf_layout_body(entries=[]))
    assert resp.status_code == 400


def test_pdf_preview_page_returns_page_one_with_thumbnail(
    client: TestClient, tmp_path: Path
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post("/api/pdf/preview/page", json=_pdf_layout_body(cols=3, rows=3))
    assert resp.status_code == 200
    body = resp.json()

    assert body["cols"] == 3
    assert body["rows"] == 3
    assert body["page_count"] == 1
    [slot] = body["slots"]
    assert slot["card_name"] == "Sol Ring"
    assert slot["thumbnail_data_url"] is not None
    assert slot["thumbnail_data_url"].startswith("data:image/jpeg;base64,")


def test_pdf_preview_page_empty_when_nothing_generated(client: TestClient) -> None:
    resp = client.post("/api/pdf/preview/page", json=_pdf_layout_body())
    assert resp.status_code == 200
    body = resp.json()
    assert body["page_count"] == 0
    assert body["slots"] == []


def test_clear_generated_data(client: TestClient, tmp_path: Path) -> None:
    output_dir = tmp_path / "out"
    cache_dir = tmp_path / "cache"
    output_dir.mkdir()
    cache_dir.mkdir()
    (output_dir / "a.png").write_bytes(b"x")
    resp = client.post(
        "/api/generated-data/clear",
        json={"output_dir": str(output_dir), "cache_dir": str(cache_dir)},
    )
    assert resp.status_code == 200
    assert not (output_dir / "a.png").exists()


def test_clear_generated_data_with_project_tag_clears_records_too(
    client: TestClient, tmp_path: Path
) -> None:
    """The bug this guards against: deleting the files but leaving the
    gallery/task rows behind, so the UI kept reporting every card as
    already generated after "Delete all generated images & cache". A
    still-pending task for the same project must survive, though — it
    hasn't written a file yet, so there's nothing for the delete to have
    invalidated."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    done_id = db.enqueue_task(
        "tag-a",
        scryfall_id="sol-id",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=800,
        model="ultrasharp_v2",
        task_type="upscale",
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path),
        weights_dir=str(tmp_path),
        db_path=db_path,
    )
    db.mark_task_done(done_id, db_path=db_path)
    pending_id = db.enqueue_task(
        "tag-a",
        scryfall_id="sol-id",
        face_index=None,
        face_label=None,
        face_name="Sol Ring",
        card_name="Sol Ring",
        set_code="c21",
        collector_number="263",
        png_url="https://example.com/sol.png",
        dpi=1200,
        model="ultrasharp_v2",
        task_type="upscale",
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path),
        weights_dir=str(tmp_path),
        db_path=db_path,
    )

    assert db.list_gallery_items("tag-a", db_path=db_path) != []
    assert {t.id for t in db.list_tasks(project_tag="tag-a", db_path=db_path)} == {
        done_id,
        pending_id,
    }

    output_dir = tmp_path.parent / "out2"
    cache_dir = tmp_path.parent / "cache2"
    output_dir.mkdir()
    cache_dir.mkdir()

    resp = client.post(
        "/api/generated-data/clear",
        json={"output_dir": str(output_dir), "cache_dir": str(cache_dir), "project_tag": "tag-a"},
    )
    assert resp.status_code == 200

    assert db.list_gallery_items("tag-a", db_path=db_path) == []
    remaining = {t.id for t in db.list_tasks(project_tag="tag-a", db_path=db_path)}
    assert remaining == {pending_id}

    resp = client.get("/api/gallery", params={"project_tag": "tag-a"})
    assert resp.json() == []


# --- Tag discard -----------------------------------------------------------


def test_discard_tag_cancels_pending_and_clears_records_for_that_tag_only(
    client: TestClient, tmp_path: Path
) -> None:
    """Discard means "this session was thrown away": the tag's pending
    work is canceled and its records go, while another Project's tasks and
    gallery rows — and this tag's already-running task, which can't be
    cancelled (spec §8) — are untouched."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    running_id = _enqueue_for_tag(tmp_path, db_path, "tag-a", collector_number="1")
    db.claim_next_task(db_path=db_path)  # the only pending task so far -> running
    pending_id = _enqueue_for_tag(tmp_path, db_path, "tag-a", collector_number="2")
    done_id = _enqueue_for_tag(tmp_path, db_path, "tag-a", collector_number="3")
    db.mark_task_done(done_id, db_path=db_path)
    failed_id = _enqueue_for_tag(tmp_path, db_path, "tag-a", collector_number="4")
    db.mark_task_failed(failed_id, "boom", db_path=db_path)
    other_pending_id = _enqueue_for_tag(tmp_path, db_path, "tag-b", collector_number="5")
    other_done_id = _enqueue_for_tag(tmp_path, db_path, "tag-b", collector_number="6")
    db.mark_task_done(other_done_id, db_path=db_path)
    _write_gallery_item(tmp_path, db_path, "tag-a")
    _write_gallery_item(tmp_path, db_path, "tag-b")

    resp = client.post("/api/tags/tag-a/discard")
    assert resp.status_code == 200
    assert resp.json() == {"canceled": 1}

    # Canceling before clearing (not the other way round) is what stops the
    # worker claiming a pending task in between — the clear then sweeps the
    # freshly-canceled row away with the rest of the tag's history, so the
    # running task is all that's left of this tag.
    assert db.get_task(pending_id, db_path=db_path) is None
    assert db.get_task(done_id, db_path=db_path) is None
    assert db.get_task(failed_id, db_path=db_path) is None
    assert [t.id for t in db.list_tasks(project_tag="tag-a", db_path=db_path)] == [running_id]
    assert db.get_task(running_id, db_path=db_path).status == "running"
    assert db.list_gallery_items("tag-a", db_path=db_path) == []

    assert db.get_task(other_pending_id, db_path=db_path).status == "pending"
    assert db.get_task(other_done_id, db_path=db_path).status == "done"
    assert db.list_gallery_items("tag-b", db_path=db_path) != []


def test_discard_tag_deletes_no_files(client: TestClient, tmp_path: Path) -> None:
    """The one thing discard must never do: output filenames carry no tag,
    so the images are shared across every Project and deleting them would
    strand other Projects' gallery rows."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    output_dir = tmp_path / "out"
    cache_dir = tmp_path / "cache"
    output_dir.mkdir()
    cache_dir.mkdir()
    (output_dir / "a.png").write_bytes(b"x")
    (cache_dir / "b.png").write_bytes(b"y")
    # The route takes no directories, so these are reachable only the way a
    # file-deleting implementation would have to find them: off the tag's
    # own task rows. Recording them here is what stops this test passing
    # vacuously against a route that did wipe the dirs it can see.
    _enqueue_for_tag(
        tmp_path, db_path, "tag-a", output_dir=str(output_dir), cache_dir=str(cache_dir)
    )
    item = _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post("/api/tags/tag-a/discard")
    assert resp.status_code == 200

    assert (output_dir / "a.png").exists()
    assert (cache_dir / "b.png").exists()
    assert Path(item["out_path"]).exists()


def test_discard_tag_with_no_records_is_a_no_op(client: TestClient) -> None:
    resp = client.post("/api/tags/unknown-tag/discard")
    assert resp.status_code == 200
    assert resp.json() == {"canceled": 0}


# --- PDF render jobs -------------------------------------------------------


def _await_pdf_job(client: TestClient, job_id: str, *, timeout_s: float = 20.0) -> dict:
    """Poll a render job to a terminal state. The render runs on its own
    thread, so tests have to wait the way the real client does."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = client.get(f"/api/pdf/jobs/{job_id}")
        assert resp.status_code == 200
        body = resp.json()
        if body["status"] != "rendering":
            return body
        time.sleep(0.02)
    raise AssertionError(f"PDF job {job_id} never finished")


def test_pdf_job_lifecycle_start_poll_fetch(client: TestClient, tmp_path: Path) -> None:
    """The full path the desktop client drives: start a job, poll it to
    done, then fetch the bytes from a plain GET (which is what lets Rust
    download it without the PDF ever entering the webview)."""
    pdf_jobs._reset_for_tests()
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post("/api/pdf/jobs", json=_pdf_layout_body(project_name="Deck"))
    assert resp.status_code == 202
    started = resp.json()
    job_id = started["job_id"]
    assert started["total"] == 1  # one unique source image

    final = _await_pdf_job(client, job_id)
    assert final["status"] == "done"
    assert final["completed"] == final["total"] == 1
    assert final["error"] is None

    resp = client.get(f"/api/pdf/jobs/{job_id}/result")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert "Deck.pdf" in resp.headers["content-disposition"]
    assert resp.content.startswith(b"%PDF")

    # Evicted on fetch — its bytes must not stay pinned in memory.
    assert client.get(f"/api/pdf/jobs/{job_id}").status_code == 404
    assert client.get(f"/api/pdf/jobs/{job_id}/result").status_code == 404


def test_pdf_job_falls_back_to_a_dated_filename(client: TestClient, tmp_path: Path) -> None:
    """The job route is the one the desktop client actually drives, so it
    needs the same dated fallback as the synchronous route above."""
    pdf_jobs._reset_for_tests()
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post("/api/pdf/jobs", json=_pdf_layout_body(project_name=""))
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    assert _await_pdf_job(client, job_id)["status"] == "done"

    resp = client.get(f"/api/pdf/jobs/{job_id}/result")
    assert resp.status_code == 200
    expected = f"proxy-scaler-{date.today().isoformat()}.pdf"
    assert f'filename="{expected}"' in resp.headers["content-disposition"]


def test_pdf_job_validation_errors_surface_on_start(client: TestClient) -> None:
    """_prepare runs synchronously in the start handler, so an unprintable
    request fails immediately rather than becoming a job the user waits on
    only to watch it fail."""
    pdf_jobs._reset_for_tests()
    assert client.post("/api/pdf/jobs", json=_pdf_layout_body(entries=[])).status_code == 400
    # Nothing generated for this tag -> no pages -> still a start-time 400.
    assert client.post("/api/pdf/jobs", json=_pdf_layout_body()).status_code == 400
    assert pdf_jobs.active_count() == 0


def test_pdf_job_result_409s_before_the_render_finishes(client: TestClient) -> None:
    """A client that races ahead of `done` gets a clear 409, and crucially
    the job is left intact rather than evicted."""
    pdf_jobs._reset_for_tests()
    job = pdf_jobs.create_job(filename="deck.pdf", total=3)
    resp = client.get(f"/api/pdf/jobs/{job.id}/result")
    assert resp.status_code == 409
    assert pdf_jobs.get(job.id) is not None


def test_pdf_job_refuses_a_second_concurrent_render(
    client: TestClient, tmp_path: Path
) -> None:
    """Each finished job pins a whole PDF in memory until fetched, so only
    one render is allowed in flight. Needs a genuinely printable request,
    since _prepare's own validation runs first and would 400 instead."""
    pdf_jobs._reset_for_tests()
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    pdf_jobs.create_job(filename="busy.pdf", total=1)  # stands in for a live render
    resp = client.post("/api/pdf/jobs", json=_pdf_layout_body())
    assert resp.status_code == 409


def test_pdf_job_cancel_marks_it_canceled(client: TestClient) -> None:
    pdf_jobs._reset_for_tests()
    job = pdf_jobs.create_job(filename="deck.pdf", total=5)

    assert client.post(f"/api/pdf/jobs/{job.id}/cancel").status_code == 204
    assert pdf_jobs.is_cancel_requested(job.id) is True

    assert client.post("/api/pdf/jobs/nope/cancel").status_code == 404


def test_pdf_job_status_404s_for_unknown_id(client: TestClient) -> None:
    pdf_jobs._reset_for_tests()
    assert client.get("/api/pdf/jobs/nope").status_code == 404


def test_adopt_gallery_surfaces_another_projects_images(
    client: TestClient, tmp_path: Path
) -> None:
    """Importing a deck whose cards were already generated under another
    project should show those images without a Generate request."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post(
        "/api/gallery/adopt",
        json={"project_tag": "tag-b", "entries": [_sol_ring_entry()]},
    )
    assert resp.status_code == 200
    assert resp.json() == {"adopted": 1, "pruned": 0}

    gallery = client.get("/api/gallery", params={"project_tag": "tag-b"}).json()
    assert [g["card_name"] for g in gallery] == ["Sol Ring"]

    # Idempotent — a re-import adopts nothing new.
    resp = client.post(
        "/api/gallery/adopt",
        json={"project_tag": "tag-b", "entries": [_sol_ring_entry()]},
    )
    assert resp.json() == {"adopted": 0, "pruned": 0}


def test_adopt_gallery_scans_output_dir_for_rowless_files(
    client: TestClient, tmp_path: Path
) -> None:
    """Images on disk with no registry row (pre-registry or CLI-produced)
    adopt from their filenames when output_dir is sent — legacy-named
    files resolve to a real scryfall_id through the card corpus."""
    _seed_card_db(
        id="sol-id",
        oracle_id="oracle-sol",
        name="Sol Ring",
        set="c21",
        set_name="Commander 2021",
        collector_number="263",
        released_at="2021-04-23",
    )
    out = tmp_path / "output"
    out.mkdir()
    (out / "Sol_Ring-C21-263-illustrationjanai-1200dpi.png").write_bytes(b"png")

    resp = client.post(
        "/api/gallery/adopt",
        json={
            "project_tag": "tag-x",
            "entries": [_sol_ring_entry()],
            "output_dir": str(out),
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"adopted": 1, "pruned": 0}

    gallery = client.get("/api/gallery", params={"project_tag": "tag-x"}).json()
    assert [(g["scryfall_id"], g["model"], g["dpi"]) for g in gallery] == [
        ("sol-id", "illustrationjanai", 1200)
    ]


def test_adopt_gallery_scan_skips_unresolvable_files_without_corpus(
    client: TestClient, tmp_path: Path
) -> None:
    """A legacy-named file whose printing can't be resolved (no corpus
    imported at all here) is skipped outright — the registry never holds
    sentinel scryfall_ids, and the file simply waits for a corpus import
    or a real generation to register it."""
    out = tmp_path / "output"
    out.mkdir()
    (out / "Sol_Ring-C21-263-illustrationjanai-1200dpi.png").write_bytes(b"png")

    resp = client.post(
        "/api/gallery/adopt",
        json={
            "project_tag": "tag-x",
            "entries": [_sol_ring_entry()],
            "output_dir": str(out),
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"adopted": 0, "pruned": 0}
    assert client.get("/api/gallery", params={"project_tag": "tag-x"}).json() == []


def test_gallery_status_reports_cross_project_existence(
    client: TestClient, tmp_path: Path
) -> None:
    """The picker's coverage lookup: an image generated under any project
    counts (the request carries no project_tag at all), ids with nothing
    generated are simply absent, and non-matching model/dpi filter out."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-someone-else")

    resp = client.post(
        "/api/gallery/status",
        json={
            "scryfall_ids": ["sol-id", "unknown-id"],
            "model": "ultrasharp_v2",
            "dpis": [800, 1200],
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "statuses": {"sol-id": [{"dpi": 800, "model": "ultrasharp_v2", "face_index": None}]}
    }

    # Another model: nothing generated there.
    resp = client.post(
        "/api/gallery/status",
        json={"scryfall_ids": ["sol-id"], "model": "illustrationjanai", "dpis": [800]},
    )
    assert resp.json() == {"statuses": {}}


def test_adopt_gallery_prunes_stale_records_on_load(
    client: TestClient, tmp_path: Path
) -> None:
    """Output files are shared and tag-less, so another project (or a
    manual delete) can remove them out from under this project's gallery
    rows — the reconcile on project load must drop those rows AND the
    done-task records that would re-assert the same green badge via the
    client's task-status fallback."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-stale")
    task_id = _enqueue_and_fail(tmp_path, db_path, model="ultrasharp_v2", dpi=800)
    # Promote the failed fixture task to done under the stale tag so it
    # exercises the task-record half of the prune.
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE generation_tasks SET status = 'done', project_tag = 'tag-stale' WHERE id = ?",
            (task_id,),
        )

    # Delete the file the row points at.
    Path(item["out_path"]).unlink()

    resp = client.post(
        "/api/gallery/adopt",
        json={"project_tag": "tag-stale", "entries": [_sol_ring_entry()]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["pruned"] == 2  # the gallery row + the done task record
    assert body["adopted"] == 0  # nothing left anywhere to adopt from

    assert client.get("/api/gallery", params={"project_tag": "tag-stale"}).json() == []
    tasks = client.get("/api/tasks", params={"project_tag": "tag-stale"}).json()
    assert tasks == []


# ---------------------------------------------------------------------------
# Card corpus endpoints (routers/cards.py)


def _seed_card_db(**card_overrides) -> None:
    """Initialize the tmp corpus (PROXY_SCALER_CARD_DB_PATH, set by the
    client fixture) with one card plus finished import meta."""
    from proxy_scaler import carddb

    path = os.environ["PROXY_SCALER_CARD_DB_PATH"]
    card = {
        "id": "bolt-lea",
        "oracle_id": "oracle-bolt",
        "name": "Lightning Bolt",
        "lang": "en",
        "set": "lea",
        "set_name": "Limited Edition Alpha",
        "collector_number": "161",
        "released_at": "1993-08-05",
        "layout": "normal",
        "digital": False,
        "image_status": "highres_scan",
        "highres_image": True,
        "image_uris": {"png": "https://img.example/bolt.png"},
    }
    card.update(card_overrides)
    carddb.init_card_db(path)
    conn = carddb.connect(path)
    try:
        carddb.upsert_cards(conn, [card])
        carddb.write_import_meta(
            conn, dataset_type="default_cards", dataset_updated_at="2026-08-19T00:00:00Z"
        )
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _clean_card_jobs():
    from proxy_scaler import card_jobs

    card_jobs._reset_for_tests()
    yield
    card_jobs._reset_for_tests()


def test_card_status_no_corpus(client: TestClient) -> None:
    # Deliberately no monkeypatching: this endpoint reaches nothing but the
    # local filesystem, so it answers the same with or without a network.
    body = client.get("/api/cards/status").json()
    assert body["local"] is None
    assert body["import_running"] is False


def test_card_status_reports_local(client: TestClient) -> None:
    _seed_card_db()
    body = client.get("/api/cards/status").json()
    assert body["local"]["dataset_type"] == "default_cards"
    assert body["local"]["card_count"] == 1
    # The "what does Scryfall have today" half is gone on purpose — see
    # card_db_status()'s docstring.
    assert "remote" not in body


def test_card_status_never_calls_scryfall(client: TestClient, monkeypatch) -> None:
    """The regression guard for the whole point of this endpoint: it sits on
    the client's launch path and polls every 60s, so a live catalog fetch
    here cost a round-trip (a 5s stall offline) before a stat()-cheap
    answer. Blow up if one ever comes back."""
    from proxy_scaler import card_import

    def _explode(*args, **kwargs):
        raise AssertionError("/api/cards/status must not reach Scryfall")

    monkeypatch.setattr(card_import, "fetch_bulk_catalog", _explode)
    monkeypatch.setattr(card_import, "fetch_bulk_info", _explode)
    _seed_card_db()
    resp = client.get("/api/cards/status")
    assert resp.status_code == 200
    assert resp.json()["local"]["card_count"] == 1


def test_card_import_validates_dataset(client: TestClient) -> None:
    resp = client.post("/api/cards/import", json={"dataset": "oracle_cards"})
    assert resp.status_code == 422


def test_card_import_refuses_concurrent_jobs(client: TestClient, monkeypatch) -> None:
    from proxy_scaler import card_import, card_jobs

    # Don't actually run anything on the spawned thread.
    monkeypatch.setattr(card_import, "run_import", lambda *a, **k: None)
    first = client.post("/api/cards/import", json={"dataset": "default_cards"})
    assert first.status_code == 202
    job_id = first.json()["job_id"]
    assert card_jobs.get(job_id) is not None
    second = client.post("/api/cards/import", json={"dataset": "default_cards"})
    assert second.status_code == 409


def test_card_import_status_and_cancel_roundtrip(client: TestClient, monkeypatch) -> None:
    from proxy_scaler import card_import, card_jobs

    monkeypatch.setattr(card_import, "run_import", lambda *a, **k: None)
    job_id = client.post("/api/cards/import", json={"dataset": "all_cards"}).json()[
        "job_id"
    ]
    body = client.get(f"/api/cards/import/{job_id}").json()
    assert body["status"] == "running"
    assert body["dataset"] == "all_cards"
    assert client.post(f"/api/cards/import/{job_id}/cancel").status_code == 204
    assert card_jobs.is_cancel_requested(job_id)
    assert client.get("/api/cards/import/nope").status_code == 404
    assert client.post("/api/cards/import/nope/cancel").status_code == 404


def test_card_languages_full_list_regardless_of_corpus(client: TestClient) -> None:
    """The dropdown expresses what the user wants, not what's downloaded —
    the endpoint serves the full Scryfall language list (English first)
    whether or not any corpus exists."""
    from proxy_scaler.scryfall import SCRYFALL_LANGUAGES

    expected = {"languages": list(SCRYFALL_LANGUAGES)}
    assert client.get("/api/cards/languages").json() == expected
    assert expected["languages"][0] == "en"
    _seed_card_db()
    assert client.get("/api/cards/languages").json() == expected


def test_card_variants_requires_corpus(client: TestClient) -> None:
    resp = client.get("/api/cards/variants", params={"name": "Lightning Bolt"})
    assert resp.status_code == 404
    assert "import" in resp.json()["detail"].lower()


def test_card_variants_by_each_anchor(client: TestClient) -> None:
    _seed_card_db()
    for params in (
        {"scryfall_id": "bolt-lea"},
        {"set_code": "LEA", "collector_number": "161"},
        {"name": "lightning bolt"},
    ):
        body = client.get("/api/cards/variants", params=params).json()
        assert body["anchor"]["scryfall_id"] == "bolt-lea"
        assert body["anchor"]["face_count"] == 1
        assert body["total"] == 1
        assert body["variants"][0]["set_code"] == "lea"
        assert body["variants"][0]["face_count"] == 1


def test_card_variants_carry_rarity(client: TestClient) -> None:
    _seed_card_db(rarity="common")
    body = client.get("/api/cards/variants", params={"scryfall_id": "bolt-lea"}).json()
    assert body["anchor"]["rarity"] == "common"
    assert body["variants"][0]["rarity"] == "common"


def test_card_face_counts_lists_double_faced_printings(client: TestClient) -> None:
    assert client.post("/api/cards/face-counts", json={"ids": ["bolt-lea"]}).json() == {
        "face_counts": {}
    }
    _seed_card_db()
    from proxy_scaler import carddb

    conn = carddb.connect(os.environ["PROXY_SCALER_CARD_DB_PATH"])
    try:
        carddb.upsert_cards(
            conn,
            [
                {
                    "id": "delver-isd",
                    "oracle_id": "oracle-delver",
                    "name": "Delver of Secrets // Insectile Aberration",
                    "lang": "en",
                    "set": "isd",
                    "set_name": "Innistrad",
                    "collector_number": "51",
                    "released_at": "2011-09-30",
                    "layout": "transform",
                    "digital": False,
                    "image_status": "highres_scan",
                    "highres_image": True,
                    "card_faces": [
                        {"name": "Delver of Secrets", "image_uris": {"png": "https://img.example/d0.png"}},
                        {"name": "Insectile Aberration", "image_uris": {"png": "https://img.example/d1.png"}},
                    ],
                }
            ],
        )
    finally:
        conn.close()
    resp = client.post("/api/cards/face-counts", json={"ids": ["bolt-lea", "delver-isd", "nope"]})
    assert resp.json() == {"face_counts": {"delver-isd": 2}}


def test_card_rarities_maps_known_ids(client: TestClient) -> None:
    _seed_card_db(rarity="common")
    resp = client.post("/api/cards/rarities", json={"ids": ["bolt-lea", "nope"]})
    assert resp.status_code == 200
    assert resp.json() == {
        "rarities": {"bolt-lea": "common"},
        "flavor_names": {},
        "sort_data": {},
    }


def test_card_rarities_without_corpus_is_empty(client: TestClient) -> None:
    resp = client.post("/api/cards/rarities", json={"ids": ["bolt-lea"]})
    assert resp.json() == {"rarities": {}, "flavor_names": {}, "sort_data": {}}


def test_card_rarities_carries_sort_data(client: TestClient) -> None:
    _seed_card_db(type_line="Instant", cmc=1.0, colors=["R"])
    resp = client.post("/api/cards/rarities", json={"ids": ["bolt-lea", "nope"]})
    assert resp.json()["sort_data"] == {
        "bolt-lea": {"type_line": "Instant", "mana_value": 1.0, "colors": "R"}
    }


def test_flavor_names_reach_variants_and_the_backfill(client: TestClient) -> None:
    _seed_card_db(name="Najeela, the Blade-Blossom", flavor_name="Cloud Strife")
    body = client.get("/api/cards/variants", params={"scryfall_id": "bolt-lea"}).json()
    assert body["anchor"]["flavor_name"] == "Cloud Strife"
    assert body["variants"][0]["flavor_name"] == "Cloud Strife"
    resp = client.post("/api/cards/rarities", json={"ids": ["bolt-lea"]})
    assert resp.json()["flavor_names"] == {"bolt-lea": "Cloud Strife"}


def test_set_icon_serves_svg_with_locked_down_headers(client: TestClient, monkeypatch) -> None:
    from proxy_scaler import set_icons

    svg = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
    monkeypatch.setattr(
        set_icons, "get_set_icon", lambda code, cache_dir: svg if code == "dmu" else None
    )
    resp = client.get("/api/sets/dmu/icon")
    assert resp.status_code == 200
    assert resp.content == svg
    assert resp.headers["content-type"].startswith("image/svg+xml")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in resp.headers["content-security-policy"]
    assert "max-age" in resp.headers["cache-control"]
    assert client.get("/api/sets/zzz/icon").status_code == 404


def test_card_variants_face_count_for_dfc(client: TestClient) -> None:
    """A transform card with per-face images reports face_count 2 — the
    picker's coverage math needs it to tell a half-generated DFC apart
    from a complete one."""
    _seed_card_db(
        id="dion-fin",
        oracle_id="oracle-dion",
        name="Dion, Bahamut's Dominant // Bahamut, Warden of Light",
        set="fin",
        set_name="Final Fantasy",
        collector_number="376",
        layout="transform",
        card_faces=[
            {"name": "Dion, Bahamut's Dominant", "image_uris": {"png": "https://img.example/f.png"}},
            {"name": "Bahamut, Warden of Light", "image_uris": {"png": "https://img.example/b.png"}},
        ],
    )
    body = client.get(
        "/api/cards/variants", params={"scryfall_id": "dion-fin"}
    ).json()
    assert body["anchor"]["face_count"] == 2
    assert body["variants"][0]["face_count"] == 2


def test_card_search_requires_corpus(client: TestClient) -> None:
    resp = client.get("/api/cards/search", params={"q": "bolt"})
    assert resp.status_code == 404
    assert "import" in resp.json()["detail"].lower()


def test_card_search_returns_the_default_printing(client: TestClient) -> None:
    from proxy_scaler import card_search

    card_search.clear_cache()
    _seed_card_db()
    body = client.get("/api/cards/search", params={"q": "lig bol"}).json()
    assert [r["name"] for r in body["results"]] == ["Lightning Bolt"]
    assert body["results"][0]["default"]["scryfall_id"] == "bolt-lea"
    # Strictly Japanese: the card matches, but has no printing to add.
    body = client.get(
        "/api/cards/search", params={"q": "bolt", "lang": "ja", "strict_lang": True}
    ).json()
    assert body["results"][0]["default"] is None


def test_card_variants_unknown_card_404(client: TestClient) -> None:
    _seed_card_db()
    resp = client.get("/api/cards/variants", params={"name": "Storm Crow"})
    assert resp.status_code == 404
    assert "newer than the last import" in resp.json()["detail"]


def test_delete_card_database(client: TestClient, monkeypatch) -> None:
    _seed_card_db()
    assert client.get("/api/cards/status").json()["local"] is not None

    resp = client.request("DELETE", "/api/cards/database")
    assert resp.status_code == 204
    body = client.get("/api/cards/status").json()
    assert body["local"] is None
    # Idempotent: deleting an absent corpus is still a 204.
    assert client.request("DELETE", "/api/cards/database").status_code == 204


def test_delete_card_database_refused_during_import(
    client: TestClient, monkeypatch
) -> None:
    from proxy_scaler import card_import, card_jobs

    monkeypatch.setattr(card_import, "run_import", lambda *a, **k: None)
    client.post("/api/cards/import", json={"dataset": "default_cards"})
    assert card_jobs.active_job() is not None
    resp = client.request("DELETE", "/api/cards/database")
    assert resp.status_code == 409


# --- Back printing ---------------------------------------------------------


def _back_png_bytes(size: tuple[int, int] = (600, 840)) -> tuple[bytes, str]:
    import hashlib

    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, format="PNG")
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def test_pdf_request_without_the_guide_flags_is_rejected(client: TestClient) -> None:
    """The deliberate version break. An older client still sending
    `show_cut_lines` must fail loudly here rather than render with guide
    settings the user never chose — the four flags are required precisely
    so this 422 happens.

    Note this only catches OLD client -> NEW server. The reverse direction
    is undetectable server-side (Pydantic drops unknown fields silently),
    so the client carries a version floor for it.
    """
    body = _pdf_layout_body()
    for flag in (
        "hide_card_guides_front",
        "hide_page_guides_front",
        "hide_card_guides_back",
        "hide_page_guides_back",
    ):
        body.pop(flag)
    body["show_cut_lines"] = True
    assert client.post("/api/pdf/preview", json=body).status_code == 422


def test_preview_reports_no_back_image_needed_when_back_printing_is_off(
    client: TestClient, tmp_path: Path
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    body = client.post("/api/pdf/preview", json=_pdf_layout_body()).json()
    assert body["reverses_needing_back_image"] == 0
    assert body["missing_back_image"] is False
    assert body["total_page_count"] == body["page_count"]


def test_preview_blocks_only_when_a_reverse_would_actually_be_empty(
    client: TestClient, tmp_path: Path
) -> None:
    """"No back image" is not unconditionally an error: an all-double-faced
    sheet fills every Reverse with a Back Face and needs no Back Image at
    all. Only a Reverse that would genuinely come up blank is a problem."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    body = client.post(
        "/api/pdf/preview", json=_pdf_layout_body(back_printing=True)
    ).json()
    assert body["reverses_needing_back_image"] == 1
    assert body["missing_back_image"] is True

    render = client.post("/api/pdf", json=_pdf_layout_body(back_printing=True))
    assert render.status_code == 400
    assert "back image" in render.json()["detail"].lower()


def test_preview_accepts_a_synced_back_image(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    data, digest = _back_png_bytes()
    assert client.post(f"/api/backs/{digest}", content=data).status_code == 200

    body = client.post(
        "/api/pdf/preview",
        json=_pdf_layout_body(back_printing=True, back_image_hash=digest),
    ).json()
    assert body["missing_back_image"] is False
    assert body["total_page_count"] == body["page_count"] * 2


def test_back_printing_doubles_the_reported_page_count(
    client: TestClient, tmp_path: Path
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    data, digest = _back_png_bytes()
    client.post(f"/api/backs/{digest}", content=data)

    single = client.post("/api/pdf/preview", json=_pdf_layout_body()).json()
    duplex = client.post(
        "/api/pdf/preview",
        json=_pdf_layout_body(back_printing=True, back_image_hash=digest),
    ).json()
    # page_count stays the number of SHEETS you feed the printer; only
    # total_page_count doubles. Conflating them would double the "slots
    # left on your last page" arithmetic the client does from page_count.
    assert duplex["page_count"] == single["page_count"]
    assert duplex["total_page_count"] == 2 * single["page_count"]


def test_back_page_preview_returns_the_full_mirrored_grid(
    client: TestClient, tmp_path: Path
) -> None:
    """The Back Page preview is how a user checks their Flip Edge before
    spending a sheet of cardstock, so it must return every grid position —
    including the empty ones — or the mirrored layout it shows won't match
    the sheet it's previewing."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    data, digest = _back_png_bytes()
    client.post(f"/api/backs/{digest}", content=data)

    front = client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(cols=3, rows=3, back_printing=True, back_image_hash=digest),
    ).json()
    back = client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(
            cols=3,
            rows=3,
            back_printing=True,
            back_image_hash=digest,
            preview_back_page=True,
        ),
    ).json()

    assert len(front["slots"]) == 1  # one generated card, fills position 0
    assert len(back["slots"]) == 9  # full grid, positions preserved
    # A single card at front position 0 mirrors to position 2 on a
    # long-edge-flipped portrait sheet.
    occupied = [i for i, s in enumerate(back["slots"]) if s["thumbnail_data_url"]]
    assert occupied == [2]
    assert back["slots"][2]["is_back_image"] is True
    assert back["slots"][2]["card_name"] == "Card back"


def test_back_page_preview_reports_that_pages_guide_flags(
    client: TestClient, tmp_path: Path
) -> None:
    """The preview resolves which of the four flags applies, so the
    frontend draws what that page really carries instead of re-deriving
    it."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    data, digest = _back_png_bytes()
    client.post(f"/api/backs/{digest}", content=data)
    common = dict(cols=1, rows=1, back_printing=True, back_image_hash=digest)

    front = client.post("/api/pdf/preview/page", json=_pdf_layout_body(**common)).json()
    back = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(preview_back_page=True, **common)
    ).json()
    assert (front["hide_card_guides"], front["hide_page_guides"]) == (False, False)
    assert (back["hide_card_guides"], back["hide_page_guides"]) == (True, True)


def test_page_preview_echoes_the_guide_styles(client: TestClient, tmp_path: Path) -> None:
    """The preview draws what the PDF will, so it needs the same styles —
    and an older client that sends none gets the look it always had."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    plain = client.post("/api/pdf/preview/page", json=_pdf_layout_body(guide_width_pt=1.0)).json()
    assert plain["page_guide_width_pt"] == 1.0
    assert (plain["card_guide_color"], plain["page_guide_color"]) == ("#00AA50", "#000000")
    assert (plain["card_guide_line"], plain["page_guide_line"]) == ("solid", "solid")
    assert plain["card_guide_corners"] == "square"

    styled = client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(
            page_guide_width_pt=2.0,
            card_guide_color="#39ff14",
            page_guide_color="#FF00FF",
            card_guide_line="dashed",
            page_guide_line="dashed",
            card_guide_corners="rounded",
        ),
    ).json()
    assert styled["page_guide_width_pt"] == 2.0
    assert (styled["card_guide_color"], styled["page_guide_color"]) == ("#39FF14", "#FF00FF")
    assert (styled["card_guide_line"], styled["page_guide_line"]) == ("dashed", "dashed")
    assert styled["card_guide_corners"] == "rounded"


def test_page_preview_echoes_the_card_guide_offset_limited_to_the_bleed(
    client: TestClient, tmp_path: Path
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    plain = client.post("/api/pdf/preview/page", json=_pdf_layout_body()).json()
    assert plain["card_guide_offset_mm"] == 0.0
    within = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(bleed_mm=1.0, card_guide_offset_mm=0.5)
    ).json()
    assert within["card_guide_offset_mm"] == 0.5
    past = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(bleed_mm=1.0, card_guide_offset_mm=1.5)
    ).json()
    # Less the stroke width (0.75pt default), so the guide stays on the bleed.
    assert past["card_guide_offset_mm"] == pytest.approx(1.0 - 0.75 / 72 * 25.4)

    negative = client.post("/api/pdf/preview", json=_pdf_layout_body(card_guide_offset_mm=-0.25))
    assert negative.status_code == 422


def test_a_malformed_guide_color_is_rejected(client: TestClient) -> None:
    for bad in ("green", "#00AA5", "00AA50", "#00AA5G"):
        response = client.post("/api/pdf/preview", json=_pdf_layout_body(card_guide_color=bad))
        assert response.status_code == 422, bad


def test_styled_guides_render(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    response = client.post(
        "/api/pdf",
        json=_pdf_layout_body(
            card_guide_corners="rounded", card_guide_line="dashed", page_guide_line="dashed"
        ),
    )
    assert response.status_code == 200


def test_offset_card_guides_render(client: TestClient, tmp_path: Path) -> None:
    """An offset past the bleed is limited, not rejected."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    response = client.post(
        "/api/pdf",
        json=_pdf_layout_body(
            bleed_mm=1.0, card_guide_offset_mm=1.5, card_guide_corners="rounded"
        ),
    )
    assert response.status_code == 200


def test_card_guide_offset_leaves_the_cut_file_alone(client: TestClient) -> None:
    """The offset moves printed ink only: the cutter still cuts on the
    trim line."""
    plain = client.post("/api/pdf/cut-file", json=_pdf_layout_body())
    offset = client.post("/api/pdf/cut-file", json=_pdf_layout_body(card_guide_offset_mm=1.0))
    assert plain.status_code == offset.status_code == 200
    assert offset.content == plain.content


def test_blank_reverses_need_no_back_image(client: TestClient, tmp_path: Path) -> None:
    """"Print my transform cards' backs, nothing else" must not demand a
    Back Image — the whole point of the mode is that there isn't one."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    body = client.post(
        "/api/pdf/preview",
        json=_pdf_layout_body(back_printing=True, reverse_fill="blank"),
    ).json()
    assert body["reverses_needing_back_image"] == 0
    assert body["missing_back_image"] is False
    assert body["total_page_count"] == body["page_count"] * 2

    # And it renders, where the back_image fill would have been a 400.
    assert (
        client.post(
            "/api/pdf", json=_pdf_layout_body(back_printing=True, reverse_fill="blank")
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/pdf", json=_pdf_layout_body(back_printing=True)
        ).status_code
        == 400
    )


def test_blank_reverses_preview_as_empty_positions(
    client: TestClient, tmp_path: Path
) -> None:
    """A card with no transform side previews as an empty cell, because
    that is what it will print as."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    data, digest = _back_png_bytes()
    client.post(f"/api/backs/{digest}", content=data)

    back = client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(
            cols=3,
            rows=3,
            back_printing=True,
            # Deliberately still selected: choosing blank means blank, and
            # a leftover Back Image must not sneak into the preview any
            # more than it does into the PDF.
            back_image_hash=digest,
            reverse_fill="blank",
            preview_back_page=True,
        ),
    ).json()
    assert len(back["slots"]) == 9
    assert all(not s["thumbnail_data_url"] for s in back["slots"])
    assert not any(s["is_back_image"] for s in back["slots"])


def test_back_page_preview_is_ignored_when_back_printing_is_off(
    client: TestClient, tmp_path: Path
) -> None:
    """Toggling back printing off while the preview was showing the back
    used to render a blank page: there are no Back Pages in that output,
    but the flag was still honoured, so the preview showed a mirrored grid
    of empty cells. It reads as a broken preview rather than as a setting
    being off, so the flag is ignored instead.
    """
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    front = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(cols=3, rows=3)
    ).json()
    stale = client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(cols=3, rows=3, back_printing=False, preview_back_page=True),
    ).json()

    assert stale["slots"] == front["slots"]
    assert stale["slots"][0]["thumbnail_data_url"]
    # And it reports the FRONT page's guide flags, not the back's.
    assert stale["hide_card_guides"] == front["hide_card_guides"]
    assert stale["hide_page_guides"] == front["hide_page_guides"]


def test_page_preview_reports_the_grid_size(client: TestClient, tmp_path: Path) -> None:
    """resolve_page_layout deliberately does not raise when the grid
    exceeds the page — a custom offset may push past an edge on purpose —
    so it asks callers to check instead. These are the numbers the client
    checks."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    body = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(cols=3, rows=3)
    ).json()
    # 3 cards wide at 63mm + 2×1mm bleed each, 3 tall at 88mm + bleed.
    assert body["grid_w_mm"] == pytest.approx(195.0)
    assert body["grid_h_mm"] == pytest.approx(270.0)


def test_a_landscape_page_can_be_too_short_for_its_grid(
    client: TestClient, tmp_path: Path
) -> None:
    """The case the orientation presets make reachable: 3×3 is 270mm of
    cards, which fits portrait A4's 297mm and runs off landscape A4's
    210mm. Reported, not refused — the client turns it into a warning."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")

    portrait = client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(cols=3, rows=3, page_width_mm=210.0, page_height_mm=297.0),
    ).json()
    landscape = client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(cols=3, rows=3, page_width_mm=297.0, page_height_mm=210.0),
    ).json()

    assert portrait["grid_h_mm"] <= portrait["page_h_mm"]
    assert landscape["grid_h_mm"] > landscape["page_h_mm"]
    # Still a 200: the render is never blocked on this.
    assert client.post(
        "/api/pdf/preview/page",
        json=_pdf_layout_body(cols=3, rows=3, page_width_mm=297.0, page_height_mm=210.0),
    ).status_code == 200


def test_the_preview_reports_back_page_rotation(client: TestClient, tmp_path: Path) -> None:
    """Checking the flip edge is what the Back-of-page-1 preview is for, so
    it has to show the 180° rotation the renderer applies — a preview that
    skipped it would look correct in exactly the case that isn't."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    data, digest = _back_png_bytes()
    client.post(f"/api/backs/{digest}", content=data)

    def preview(**overrides) -> dict:
        body = _pdf_layout_body(
            cols=1, rows=1, back_printing=True, back_image_hash=digest, **overrides
        )
        return client.post("/api/pdf/preview/page", json=body).json()

    landscape = {"page_width_mm": 297.0, "page_height_mm": 210.0}

    # Turning about a vertical axis preserves up: no rotation.
    assert preview(preview_back_page=True, flip_edge="long")["rotated"] is False
    assert preview(preview_back_page=True, flip_edge="short", **landscape)["rotated"] is False
    # Turning about a horizontal axis inverts it: rotate.
    assert preview(preview_back_page=True, flip_edge="short")["rotated"] is True
    assert preview(preview_back_page=True, flip_edge="long", **landscape)["rotated"] is True
    # Front pages are never rotated, whatever the flip edge.
    assert preview(flip_edge="short")["rotated"] is False


def test_regenerate_gallery_item_enqueues_forced_task(
    client: TestClient, tmp_path: Path
) -> None:
    """Regenerate is the explicit "make it fresh" path: its task must carry
    force=True (bypass the x4 upscale cache), unlike first-generation
    tasks which reuse the cache to share one model pass across DPIs."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-a")

    resp = client.post(
        f"/api/gallery/{item['id']}/regenerate",
        json={
            "project_tag": "tag-a",
            "output_dir": str(tmp_path),
            "cache_dir": str(tmp_path),
            "weights_dir": str(tmp_path),
        },
    )
    assert resp.status_code == 200
    [task_id] = resp.json()["task_ids"]
    task = db.get_task(task_id, db_path=db_path)
    assert task.force is True


def test_generate_enqueues_unforced_tasks(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    resp = client.post(
        "/api/generate",
        json={
            "entries": [_sol_ring_entry()],
            "model": "ultrasharp_v2",
            "dpi_targets": [600, 800],
            "skip_existing": False,
            "tile_size": 0,
            "output_dir": str(tmp_path / "out"),
            "cache_dir": str(tmp_path / "cache"),
            "weights_dir": str(tmp_path / "weights"),
            "project_tag": "tag-a",
        },
    )
    assert resp.status_code == 200
    for task_id in resp.json()["task_ids"]:
        assert db.get_task(task_id, db_path=db_path).force is False


def test_worker_status_carries_and_ack_clears_cpu_fallback(client: TestClient) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    assert client.get("/api/worker/status").json()["cpu_fallback"] is None

    db.set_cpu_fallback('{"task_id": 3, "face_name": "Sol Ring"}', db_path=db_path)
    assert (
        client.get("/api/worker/status").json()["cpu_fallback"]
        == '{"task_id": 3, "face_name": "Sol Ring"}'
    )

    resp = client.post("/api/worker/cpu-fallback/ack")
    assert resp.status_code == 200
    assert resp.json() == {"cleared": True}
    assert client.get("/api/worker/status").json()["cpu_fallback"] is None

    # Idempotent — a repeat ack reports there was nothing pending.
    assert client.post("/api/worker/cpu-fallback/ack").json() == {"cleared": False}


def test_gallery_list_reports_device(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-dev")
    [item] = client.get("/api/gallery?project_tag=tag-dev").json()
    assert item["device"] in ("gpu", "cpu", "unknown")


def test_models_hidden_when_their_runtime_is_missing(client: TestClient) -> None:
    """A macOS build has no ONNX Runtime: its two models must not be offered."""
    with patch("proxy_scaler.api.routers.misc.model_available", lambda m: m.backend.value != "onnx"):
        values = {m["value"] for m in client.get("/api/models").json()}
    assert "ultrasharp_v2_ort" not in values and "ultrasharp_v2" in values
    for m in client.get("/api/models").json():
        assert m["short_label"]


# --- Image origin on the Generate path ---------------------------------------


def _generate_body(tmp_path: Path, **overrides) -> dict:
    body = {
        "project_tag": "tag-a",
        "entries": [_sol_ring_entry()],
        "model": "ultrasharp_v2",
        "dpi_targets": [800],
        "skip_existing": False,
        "output_dir": str(tmp_path / "out"),
        "cache_dir": str(tmp_path / "cache"),
        "weights_dir": str(tmp_path / "weights"),
    }
    body.update(overrides)
    return body


def test_generate_without_image_origin_defaults_to_worker(
    client: TestClient, tmp_path: Path
) -> None:
    """Older clients send no image_origin; their tasks go through the
    Proxy Scaler image cache like a current client's default."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    resp = client.post("/api/generate", json=_generate_body(tmp_path))
    assert resp.status_code == 200
    [task_id] = resp.json()["task_ids"]
    assert db.get_task(task_id, db_path=db_path).image_origin == "worker"


@pytest.mark.parametrize("path", ["/api/generate", "/api/generate/downloads"])
def test_image_origin_reaches_the_queued_task(
    client: TestClient, tmp_path: Path, path: str
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    resp = client.post(path, json=_generate_body(tmp_path, image_origin="scryfall"))
    assert resp.status_code == 200
    for task_id in resp.json()["task_ids"]:
        assert db.get_task(task_id, db_path=db_path).image_origin == "scryfall"


@pytest.mark.parametrize("action", ["regenerate", "refetch"])
def test_gallery_redo_actions_carry_image_origin(
    client: TestClient, tmp_path: Path, action: str
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-a")
    resp = client.post(
        f"/api/gallery/{item['id']}/{action}",
        json={
            "project_tag": "tag-a",
            "output_dir": str(tmp_path),
            "cache_dir": str(tmp_path),
            "weights_dir": str(tmp_path),
            "image_origin": "scryfall",
        },
    )
    assert resp.status_code == 200
    [task_id] = resp.json()["task_ids"]
    assert db.get_task(task_id, db_path=db_path).image_origin == "scryfall"


@pytest.mark.parametrize(
    ("action", "task_type"), [("regenerate", "upscale"), ("refetch", "download")]
)
def test_gallery_redo_actions_store_their_task_type(
    client: TestClient, tmp_path: Path, action: str, task_type: str
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-a")
    resp = client.post(f"/api/gallery/{item['id']}/{action}", json=_redo_body(tmp_path))
    assert resp.status_code == 200
    [task] = client.get("/api/tasks", params={"project_tag": "tag-a"}).json()
    assert task["task_type"] == task_type


def test_regenerate_refuses_a_source_variant(client: TestClient, tmp_path: Path) -> None:
    """Regenerate queues an upscale; an original has none to redo (Re-Fetch
    fetches it again), so it is refused rather than queued as the wrong
    type."""
    from proxy_scaler.dpi import ORIGINAL_MODEL

    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    item = _write_gallery_item(tmp_path, db_path, "tag-a", model=ORIGINAL_MODEL)
    resp = client.post(f"/api/gallery/{item['id']}/regenerate", json=_redo_body(tmp_path))
    assert resp.status_code == 422
    assert client.get("/api/tasks", params={"project_tag": "tag-a"}).json() == []


def _redo_body(tmp_path: Path) -> dict:
    return {
        "project_tag": "tag-a",
        "output_dir": str(tmp_path),
        "cache_dir": str(tmp_path),
        "weights_dir": str(tmp_path),
    }


def test_generate_rejects_an_unknown_image_origin(client: TestClient, tmp_path: Path) -> None:
    resp = client.post("/api/generate", json=_generate_body(tmp_path, image_origin="mirror"))
    assert resp.status_code == 422


# --- Thumbnail endpoint: GET /api/cards/{scryfall_id}/thumb ---------------------

_BOLT_PNG = "https://cards.scryfall.io/png/front/7/7/77c6fa74.png?1559591645"
_BOLT_NORMAL = "https://cards.scryfall.io/normal/front/7/7/77c6fa74.jpg?1559591645"
_BOLT_NORMAL_VIA_WORKER = "https://img.proxy-scaler.com/normal/front/7/7/77c6fa74.jpg?1559591645"


def _png_bytes_for(url: str) -> bytes:
    """A small real PNG whose pixels differ per URL, so front and back
    originals are distinguishable."""
    shade = sum(url.encode()) % 256
    buf = io.BytesIO()
    Image.new("RGBA", (40, 56), (shade, 40, 90, 255)).save(buf, format="PNG")
    return buf.getvalue()


class _ImageSession:
    """Fake outbound image session: answers by host, records every URL."""

    def __init__(self, by_host: dict | None = None) -> None:
        self.headers: dict = {}
        self.by_host = by_host or {}
        self.urls: list[str] = []

    def get(self, url, timeout=None):
        from urllib.parse import urlsplit

        self.urls.append(url)
        outcome = self.by_host.get(urlsplit(url).hostname, 200)
        if isinstance(outcome, Exception):
            raise outcome

        # A real PNG for full-size originals: the download path decodes it
        # (postprocess.clean_original_png). Thumbnails are never decoded.
        body = (
            _png_bytes_for(url)
            if urlsplit(url).path.endswith(".png")
            else f"jpeg from {url}".encode()
        )

        class _Resp:
            ok = outcome == 200
            status_code = outcome
            text = "" if outcome == 200 else "upstream said no"
            content = body

        return _Resp()


@pytest.fixture
def image_session(monkeypatch) -> _ImageSession:
    from proxy_scaler import scryfall

    sess = _ImageSession()
    monkeypatch.setattr(scryfall, "_download_session", sess)
    return sess


def _seed_dfc(**overrides) -> None:
    card = dict(
        id="delver-isd",
        oracle_id="oracle-delver",
        name="Delver of Secrets // Insectile Aberration",
        set="isd",
        set_name="Innistrad",
        collector_number="51",
        layout="transform",
        image_uris=None,
        card_faces=[
            {
                "name": "Delver of Secrets",
                "image_uris": {"png": "https://cards.scryfall.io/png/front/1/1/11bf.png?1"},
            },
            {
                "name": "Insectile Aberration",
                "image_uris": {"png": "https://cards.scryfall.io/png/back/1/1/11bf.png?1"},
            },
        ],
    )
    card.update(overrides)
    _seed_card_db(**card)


def test_thumb_miss_fetches_normal_jpeg_and_caches_it(
    client: TestClient, image_session: _ImageSession, tmp_path: Path
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    resp = client.get("/api/cards/bolt-lea/thumb", params={"via": "scryfall"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert "max-age" in resp.headers["cache-control"]
    assert "immutable" not in resp.headers["cache-control"]
    assert resp.content == f"jpeg from {_BOLT_NORMAL}".encode()
    assert image_session.urls == [_BOLT_NORMAL]
    cached = list((tmp_path / "imgcache" / "thumbs").iterdir())
    assert len(cached) == 1 and cached[0].read_bytes() == resp.content


def test_thumb_hit_makes_no_outbound_request(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    first = client.get("/api/cards/bolt-lea/thumb")
    image_session.urls.clear()
    image_session.by_host = {
        "img.proxy-scaler.com": OSError("offline"),
        "cards.scryfall.io": OSError("offline"),
    }
    second = client.get("/api/cards/bolt-lea/thumb")
    assert second.status_code == 200
    assert second.content == first.content
    assert image_session.urls == []


def test_thumb_changed_version_suffix_fetches_again(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    client.get("/api/cards/bolt-lea/thumb", params={"via": "scryfall"})
    # A corpus re-import picked up Scryfall's corrected scan.
    _seed_card_db(image_uris={"png": _BOLT_PNG.replace("1559591645", "1700000000")})
    image_session.urls.clear()
    resp = client.get("/api/cards/bolt-lea/thumb", params={"via": "scryfall"})
    assert resp.status_code == 200
    assert image_session.urls == [_BOLT_NORMAL.replace("1559591645", "1700000000")]


def test_thumb_face_1_serves_the_back_of_a_dfc_cached_separately(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_dfc()
    front = client.get("/api/cards/delver-isd/thumb", params={"via": "scryfall"})
    back = client.get("/api/cards/delver-isd/thumb", params={"face": 1, "via": "scryfall"})
    assert front.status_code == back.status_code == 200
    assert image_session.urls == [
        "https://cards.scryfall.io/normal/front/1/1/11bf.jpg?1",
        "https://cards.scryfall.io/normal/back/1/1/11bf.jpg?1",
    ]
    assert front.content != back.content


def test_thumb_face_1_on_a_single_faced_printing_is_404(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    resp = client.get("/api/cards/bolt-lea/thumb", params={"face": 1})
    assert resp.status_code == 404
    assert image_session.urls == []


def test_thumb_unknown_id_is_404(client: TestClient, image_session: _ImageSession) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    resp = client.get("/api/cards/no-such-card/thumb")
    assert resp.status_code == 404
    assert image_session.urls == []


def test_thumb_without_a_corpus_answers_like_variants(
    client: TestClient, image_session: _ImageSession
) -> None:
    thumb = client.get("/api/cards/bolt-lea/thumb")
    variants = client.get("/api/cards/variants", params={"scryfall_id": "bolt-lea"})
    assert thumb.status_code == variants.status_code == 404
    assert thumb.json()["detail"] == variants.json()["detail"]


def test_thumb_default_via_tries_worker_then_falls_back_to_scryfall(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    image_session.by_host = {"img.proxy-scaler.com": 503}
    resp = client.get("/api/cards/bolt-lea/thumb")
    assert resp.status_code == 200
    assert image_session.urls == [_BOLT_NORMAL_VIA_WORKER, _BOLT_NORMAL]


def test_thumb_default_via_is_served_by_the_worker_when_it_works(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    assert client.get("/api/cards/bolt-lea/thumb").status_code == 200
    assert image_session.urls == [_BOLT_NORMAL_VIA_WORKER]


def test_thumb_via_scryfall_never_requests_the_worker(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    image_session.by_host = {"cards.scryfall.io": 500}
    resp = client.get("/api/cards/bolt-lea/thumb", params={"via": "scryfall"})
    assert resp.status_code == 502
    assert image_session.urls == [_BOLT_NORMAL]


@pytest.mark.parametrize("params", [{"face": 2}, {"face": -1}, {"via": "mirror"}])
def test_thumb_rejects_bad_parameters(
    client: TestClient, image_session: _ImageSession, params: dict
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    assert client.get("/api/cards/bolt-lea/thumb", params=params).status_code == 422


def test_card_variants_carry_face_names(client: TestClient) -> None:
    _seed_dfc()
    body = client.get("/api/cards/variants", params={"scryfall_id": "delver-isd"}).json()
    for row in (body["anchor"], body["variants"][0]):
        assert row["face_count"] == 2
        assert row["face_names"] == ["Delver of Secrets", "Insectile Aberration"]
        assert row["set_name"] == "Innistrad"


def test_thumb_offline_with_nothing_cached_is_502(
    client: TestClient, image_session: _ImageSession
) -> None:
    import requests

    _seed_card_db(image_uris={"png": _BOLT_PNG})
    image_session.by_host = {
        "img.proxy-scaler.com": requests.ConnectionError("offline"),
        "cards.scryfall.io": requests.ConnectionError("offline"),
    }
    assert client.get("/api/cards/bolt-lea/thumb").status_code == 502


# --- Versioned thumbnail URLs -------------------------------------------------


def test_card_variants_carry_scryfalls_image_version(client: TestClient) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    body = client.get("/api/cards/variants", params={"scryfall_id": "bolt-lea"}).json()
    assert body["anchor"]["image_version"] == "1559591645"
    assert body["variants"][0]["image_version"] == "1559591645"


def test_thumb_with_the_current_version_is_cached_immutably(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    resp = client.get("/api/cards/bolt-lea/thumb", params={"v": "1559591645"})
    assert resp.status_code == 200
    cache_control = resp.headers["cache-control"]
    assert "immutable" in cache_control
    assert "max-age=31536000" in cache_control


def test_thumb_with_a_stale_version_serves_the_current_image_uncached(
    client: TestClient, image_session: _ImageSession
) -> None:
    """The client's printings list predates a corpus re-import: the URL
    names a version the server no longer has. It gets the current image,
    but nothing may cache it under the old version's URL."""
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    resp = client.get(
        "/api/cards/bolt-lea/thumb", params={"v": "1000000000", "via": "scryfall"}
    )
    assert resp.status_code == 200
    assert image_session.urls == [_BOLT_NORMAL]
    assert resp.headers["cache-control"] == "no-cache"


def test_thumb_without_a_version_keeps_the_one_day_max_age(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    resp = client.get("/api/cards/bolt-lea/thumb")
    assert resp.headers["cache-control"] == "public, max-age=86400"


# --- Full-size preview: GET /api/cards/{scryfall_id}/original ------------------

_BOLT_PNG_VIA_WORKER = "https://img.proxy-scaler.com/png/front/7/7/77c6fa74.png?1559591645"


def test_original_miss_downloads_the_png_into_the_originals_cache(
    client: TestClient, image_session: _ImageSession, tmp_path: Path
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    resp = client.get("/api/cards/bolt-lea/original")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["cache-control"] == "no-cache"
    assert image_session.urls == [_BOLT_PNG_VIA_WORKER]
    original = tmp_path / "imgcache" / "originals" / "bolt-lea_single.png"
    assert original.read_bytes() == resp.content
    assert (tmp_path / "imgcache" / "originals" / "bolt-lea_single_thumb.jpg").is_file()


def test_original_hit_makes_no_outbound_request(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    first = client.get("/api/cards/bolt-lea/original")
    image_session.urls.clear()
    second = client.get("/api/cards/bolt-lea/original")
    assert second.status_code == 200
    assert second.content == first.content
    assert image_session.urls == []


def test_original_face_1_saves_the_dfc_back_under_its_face_index(
    client: TestClient, image_session: _ImageSession, tmp_path: Path
) -> None:
    _seed_dfc()
    resp = client.get("/api/cards/delver-isd/original", params={"face": 1, "via": "scryfall"})
    assert resp.status_code == 200
    assert image_session.urls == ["https://cards.scryfall.io/png/back/1/1/11bf.png?1"]
    assert (tmp_path / "imgcache" / "originals" / "delver-isd_face1.png").is_file()


def test_original_via_scryfall_never_requests_the_worker(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    assert client.get("/api/cards/bolt-lea/original", params={"via": "scryfall"}).status_code == 200
    assert image_session.urls == [_BOLT_PNG]


@pytest.mark.parametrize(
    "card_id,params",
    [("bolt-lea", {"face": 1}), ("no-such-card", {})],
)
def test_original_unknown_card_or_face_is_404(
    client: TestClient, image_session: _ImageSession, card_id: str, params: dict
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    assert client.get(f"/api/cards/{card_id}/original", params=params).status_code == 404
    assert image_session.urls == []


def test_original_without_a_corpus_answers_like_variants(
    client: TestClient, image_session: _ImageSession
) -> None:
    original = client.get("/api/cards/bolt-lea/original")
    variants = client.get("/api/cards/variants", params={"scryfall_id": "bolt-lea"})
    assert original.status_code == variants.status_code == 404
    assert original.json()["detail"] == variants.json()["detail"]


def test_original_offline_with_nothing_cached_is_502(
    client: TestClient, image_session: _ImageSession
) -> None:
    import requests

    _seed_card_db(image_uris={"png": _BOLT_PNG})
    image_session.by_host = {
        "img.proxy-scaler.com": requests.ConnectionError("offline"),
        "cards.scryfall.io": requests.ConnectionError("offline"),
    }
    assert client.get("/api/cards/bolt-lea/original").status_code == 502


def _bolt_entry() -> dict:
    return {
        "quantity": 1,
        "name": "Lightning Bolt",
        "set_code": "lea",
        "collector_number": "161",
        "raw_line": "1 Lightning Bolt (lea) 161",
        "scryfall_id": "bolt-lea",
    }


def test_a_previewed_original_is_not_downloaded_again_by_download(
    client: TestClient, image_session: _ImageSession, tmp_path: Path
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    assert client.get("/api/cards/bolt-lea/original").status_code == 200
    resp = client.post(
        "/api/generate/downloads",
        json={
            "project_tag": "tag-a",
            "entries": [_bolt_entry()],
            "output_dir": "output",
            "cache_dir": "imgcache",
            "weights_dir": "weights",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["queued"] == 0


def test_a_previewed_original_is_not_downloaded_again_by_generate(
    client: TestClient, image_session: _ImageSession, tmp_path: Path, monkeypatch
) -> None:
    from proxy_scaler.upscale import UpscaleModel, UpscaleResult
    from proxy_scaler.worker import _process_one

    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    assert client.get("/api/cards/bolt-lea/original").status_code == 200

    resp = client.post(
        "/api/generate",
        json=_generate_body(
            tmp_path,
            entries=[_bolt_entry()],
            output_dir="output",
            cache_dir="imgcache",
            weights_dir="weights",
        ),
    )
    assert resp.json()["queued"] == 1

    downloads: list[str] = []
    monkeypatch.setattr(
        "proxy_scaler.pipeline.download_png",
        lambda url, session=None, **_: downloads.append(url) or b"",
    )

    class FakeUpscaler:
        def __init__(self, model="ultrasharp_v2", scale=4, weights_dir="weights", **_kw):
            self.model_id = UpscaleModel(model) if isinstance(model, str) else model
            self.scale = scale

        def upscale(self, image):
            return UpscaleResult(image=Image.new("RGB", (160, 224)), device="cpu")

    monkeypatch.setattr("proxy_scaler.pipeline.Upscaler", FakeUpscaler)
    _process_one(db.claim_next_task(db_path=db_path), db_path=db_path)

    [task] = client.get("/api/tasks", params={"project_tag": "tag-a"}).json()
    assert task["status"] == "done", task.get("error")
    assert downloads == []


# --- A preview registers its original; the status lookup's all-models mode ---


def test_a_preview_registers_the_original_without_joining_any_project(
    client: TestClient, image_session: _ImageSession
) -> None:
    """Registry-only: previewing a printing nobody picks must not add it to
    a project's gallery. Adoption joins it to the projects whose deck holds
    that printing (next test)."""
    from proxy_scaler.dpi import ORIGINAL_DPI, ORIGINAL_MODEL

    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    assert client.get("/api/cards/bolt-lea/original").status_code == 200
    assert client.get("/api/cards/bolt-lea/original").status_code == 200

    row = db.find_generated_image("bolt-lea", None, ORIGINAL_MODEL, ORIGINAL_DPI, db_path=db_path)
    assert row is not None
    # Stored with the OS separator; compare in one spelling.
    assert Path(row["out_path"]).as_posix().endswith("imgcache/originals/bolt-lea_single.png")
    assert client.get("/api/gallery", params={"project_tag": "tag-a"}).json() == []


def test_adopting_after_a_preview_shows_the_original_in_the_projects_gallery(
    client: TestClient, image_session: _ImageSession
) -> None:
    _seed_card_db(image_uris={"png": _BOLT_PNG})
    assert client.get("/api/cards/bolt-lea/original").status_code == 200
    resp = client.post(
        "/api/gallery/adopt", json={"project_tag": "tag-a", "entries": [_bolt_entry()]}
    )
    assert resp.json()["adopted"] == 1
    [item] = client.get("/api/gallery", params={"project_tag": "tag-a"}).json()
    assert (item["dpi"], item["model"]) == (300, "original")


def test_gallery_status_without_a_model_lists_every_generated_variant(
    client: TestClient, tmp_path: Path, image_session: _ImageSession
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")  # sol-id, 800 DPI ultrasharp_v2
    resp = client.post("/api/gallery/status", json={"scryfall_ids": ["sol-id"]})
    assert resp.status_code == 200
    pairs = resp.json()["statuses"]["sol-id"]
    assert {"dpi": 800, "model": "ultrasharp_v2", "face_index": None} in pairs
    # The worker's write-through also registered the 300 DPI original.
    assert {(p["dpi"], p["model"]) for p in pairs} >= {(800, "ultrasharp_v2")}


def test_gallery_status_with_a_model_still_filters_and_names_the_model(
    client: TestClient, tmp_path: Path
) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    body = {"scryfall_ids": ["sol-id"], "model": "ultrasharp_v2", "dpis": [800]}
    assert client.post("/api/gallery/status", json=body).json()["statuses"] == {
        "sol-id": [{"dpi": 800, "model": "ultrasharp_v2", "face_index": None}]
    }
    body = {"scryfall_ids": ["sol-id"], "model": "realesrgan_anime_fast", "dpis": [800]}
    assert client.post("/api/gallery/status", json=body).json()["statuses"] == {}


# --- Per-card backs --------------------------------------------------------


def _coloured_back_png(color: tuple[int, int, int], size: tuple[int, int] = (600, 840)) -> tuple[bytes, str]:
    import hashlib

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def test_deck_entry_in_defaults_to_inheriting_the_back() -> None:
    """An older client never sends either field, so the defaults have to
    mean "exactly the sheet you always got"."""
    import pydantic

    from proxy_scaler.api.routers.pdf import _to_deck_entry
    from proxy_scaler.api.schemas import DeckEntryIn

    plain = DeckEntryIn(name="Sol Ring")
    assert (plain.back_mode, plain.back_hash) == ("inherit", None)
    chosen = _to_deck_entry(DeckEntryIn(name="Sol Ring", back_mode="image", back_hash="ab" * 32))
    assert (chosen.back_mode, chosen.back_hash) == ("image", "ab" * 32)
    with pytest.raises(pydantic.ValidationError):
        DeckEntryIn(name="Sol Ring", back_mode="sideways")


def test_per_card_back_renders_from_the_manifest(client: TestClient, tmp_path: Path) -> None:
    """Two copies of one card, one inheriting the Selected Back and one
    choosing its own: both previews show a back, they differ, the render
    succeeds, and the job's progress total counts the extra image."""
    pdf_jobs._reset_for_tests()
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    universal, universal_hash = _coloured_back_png((200, 30, 30))
    per_card, per_card_hash = _coloured_back_png((30, 30, 200))
    assert client.post(f"/api/backs/{universal_hash}", content=universal).status_code == 200
    assert client.post(f"/api/backs/{per_card_hash}", content=per_card).status_code == 200

    body = _pdf_layout_body(
        back_printing=True,
        back_image_hash=universal_hash,
        back_images=[{"hash": universal_hash}, {"hash": per_card_hash}],
        entries=[
            _sol_ring_entry(),
            _sol_ring_entry(back_mode="image", back_hash=per_card_hash),
        ],
    )
    preview = client.post("/api/pdf/preview", json=body).json()
    assert preview["units"] == 2
    assert preview["reverses_needing_back_image"] == 1
    assert preview["missing_back_image"] is False

    back = client.post("/api/pdf/preview/page", json={**body, "preview_back_page": True}).json()
    # Front positions 0 and 1 mirror to 2 and 1 on a long-edge portrait sheet.
    occupied = {i: s for i, s in enumerate(back["slots"]) if s["thumbnail_data_url"]}
    assert set(occupied) == {1, 2}
    assert all(s["is_back_image"] for s in occupied.values())
    assert occupied[1]["thumbnail_data_url"] != occupied[2]["thumbnail_data_url"]

    render = client.post("/api/pdf", json=body)
    assert render.status_code == 200
    assert render.content.startswith(b"%PDF")

    started = client.post("/api/pdf/jobs", json=body)
    assert started.status_code == 202
    job_id = started.json()["job_id"]
    assert started.json()["total"] == 3  # the front plus two distinct backs
    final = _await_pdf_job(client, job_id)
    assert final["status"] == "done"
    assert client.get(f"/api/pdf/jobs/{job_id}/result").status_code == 200


def test_per_card_back_not_synced_is_400_naming_the_card(
    client: TestClient, tmp_path: Path
) -> None:
    """The client believes the card's back is in effect, so printing the
    Selected Back in its place would be a silent lie; the 400 names the
    card so the user knows which one to re-sync."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    universal, universal_hash = _coloured_back_png((200, 30, 30))
    client.post(f"/api/backs/{universal_hash}", content=universal)
    unsynced = "cd" * 32

    for manifest in ([{"hash": universal_hash}, {"hash": unsynced}], [{"hash": universal_hash}]):
        body = _pdf_layout_body(
            back_printing=True,
            back_image_hash=universal_hash,
            back_images=manifest,
            entries=[_sol_ring_entry(quantity=2, back_mode="image", back_hash=unsynced)],
        )
        # The preview still answers — it is how the client learns the
        # page count — but every render route refuses.
        assert client.post("/api/pdf/preview", json=body).status_code == 200
        for route in ("/api/pdf", "/api/pdf/jobs"):
            resp = client.post(route, json=body)
            assert resp.status_code == 400
            assert "2 card(s) use a back image that isn't synced" in resp.json()["detail"]
            assert "Sol Ring [C21 263]" in resp.json()["detail"]


def test_per_card_blank_beats_the_selected_back(client: TestClient, tmp_path: Path) -> None:
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    universal, universal_hash = _coloured_back_png((200, 30, 30))
    client.post(f"/api/backs/{universal_hash}", content=universal)

    body = _pdf_layout_body(
        back_printing=True,
        back_image_hash=universal_hash,
        entries=[_sol_ring_entry(), _sol_ring_entry(back_mode="blank")],
    )
    preview = client.post("/api/pdf/preview", json=body).json()
    assert preview["units"] == 2
    assert preview["reverses_needing_back_image"] == 1
    back = client.post("/api/pdf/preview/page", json={**body, "preview_back_page": True}).json()
    assert back["slots"][2]["is_back_image"] is True  # the inheriting copy
    assert back["slots"][1]["card_name"] == ""  # the blank one previews empty


def test_per_card_image_needs_no_selected_back(client: TestClient, tmp_path: Path) -> None:
    """A deck where every card chose its own back prints without the
    project selecting one — and under reverse_fill=BLANK the explicit
    choice still prints."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item(tmp_path, db_path, "tag-a")
    per_card, per_card_hash = _coloured_back_png((30, 30, 200))
    client.post(f"/api/backs/{per_card_hash}", content=per_card)

    for reverse_fill in ("back_image", "blank"):
        body = _pdf_layout_body(
            back_printing=True,
            reverse_fill=reverse_fill,
            back_images=[{"hash": per_card_hash, "includes_bleed": True, "bleed_mm": 2.0}],
            entries=[_sol_ring_entry(back_mode="image", back_hash=per_card_hash)],
        )
        preview = client.post("/api/pdf/preview", json=body).json()
        assert preview["reverses_needing_back_image"] == 0
        assert preview["missing_back_image"] is False
        back = client.post("/api/pdf/preview/page", json={**body, "preview_back_page": True}).json()
        assert back["slots"][2]["is_back_image"] is True
        assert client.post("/api/pdf", json=body).status_code == 200


def test_pdf_preview_page_accepts_copy_order(client: TestClient, tmp_path: Path) -> None:
    """The Decklist's Custom sort sends copy_order (docs/adr/0009). A valid
    one lays out every copy; one that doesn't match the deck is ignored and
    the copies print grouped — never dropped."""
    db_path = os.environ["PROXY_SCALER_DB_PATH"]
    _write_gallery_item_with_transparent_corner(tmp_path, db_path, "tag-a")
    entries = [_sol_ring_entry(quantity=2)]

    ok = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(entries=entries, copy_order=[0, 0])
    )
    assert ok.status_code == 200
    assert len(ok.json()["slots"]) == 2

    stale = client.post(
        "/api/pdf/preview/page", json=_pdf_layout_body(entries=entries, copy_order=[0])
    )
    assert stale.status_code == 200
    assert len(stale.json()["slots"]) == 2


# --- Page-image jobs -------------------------------------------------------


def _page_images_body(**overrides) -> dict:
    # A small export DPI: the page is rendered whole, and 800 DPI A4 is
    # 60MP of pixels per test.
    return _pdf_layout_body(**{"project_name": "Deck", "export_dpi": 100, **overrides})


def test_page_images_job_archives_one_image_per_page(client: TestClient, tmp_path: Path) -> None:
    """The ZIP route: start, poll through the PDF job routes, fetch one
    archive holding a named image per page."""
    pdf_jobs._reset_for_tests()
    _write_gallery_item(tmp_path, os.environ["PROXY_SCALER_DB_PATH"], "tag-a")

    resp = client.post("/api/pdf/images/jobs", json=_page_images_body(image_format="png"))
    assert resp.status_code == 202
    started = resp.json()
    assert started["total"] == 1
    assert started["files"] == ["Deck-page-01.png"]

    final = _await_pdf_job(client, started["job_id"])
    assert final["status"] == "done", final
    assert final["completed"] == final["total"] == 1

    # An archived job has no pages to fetch one by one.
    assert client.get(f"/api/pdf/images/jobs/{started['job_id']}/pages/0").status_code == 404

    resp = client.get(f"/api/pdf/images/jobs/{started['job_id']}/result")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert "Deck.zip" in resp.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        assert archive.namelist() == ["Deck-page-01.png"]
        with Image.open(io.BytesIO(archive.read("Deck-page-01.png"))) as page:
            assert page.format == "PNG"
            # A4 at 100 DPI, and the file says so.
            assert page.size == (round(210 / 25.4 * 100), round(297 / 25.4 * 100))
            assert round(page.info["dpi"][0]) == 100
            # Tagged sRGB, so no program has to guess what the numbers mean.
            assert page.info.get("icc_profile")

    # Evicted on fetch.
    assert client.get(f"/api/pdf/jobs/{started['job_id']}").status_code == 404


def test_page_images_job_serves_pages_until_discarded(client: TestClient, tmp_path: Path) -> None:
    """The folder route: the pages stay on the server to be fetched one at
    a time, and go when the client says it has them."""
    pdf_jobs._reset_for_tests()
    _write_gallery_item(tmp_path, os.environ["PROXY_SCALER_DB_PATH"], "tag-a")

    resp = client.post("/api/pdf/images/jobs", json=_page_images_body(archive=False))
    assert resp.status_code == 202
    started = resp.json()
    job_id = started["job_id"]
    assert started["files"] == ["Deck-page-01.jpg"]
    assert _await_pdf_job(client, job_id)["status"] == "done"

    # Not an archive.
    assert client.get(f"/api/pdf/images/jobs/{job_id}/result").status_code == 409

    for _ in range(2):  # fetching does not evict
        resp = client.get(f"/api/pdf/images/jobs/{job_id}/pages/0")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/jpeg"
        assert "Deck-page-01.jpg" in resp.headers["content-disposition"]
        with Image.open(io.BytesIO(resp.content)) as page:
            assert page.format == "JPEG"
            assert page.info["dpi"] == (100, 100)
            assert page.info.get("icc_profile")
    assert client.get(f"/api/pdf/images/jobs/{job_id}/pages/1").status_code == 404

    job_dir = pdf_jobs.get(job_id).path
    assert job_dir.is_dir()
    assert client.delete(f"/api/pdf/images/jobs/{job_id}").status_code == 204
    assert not job_dir.exists()
    assert client.get(f"/api/pdf/images/jobs/{job_id}/pages/0").status_code == 404
    assert client.delete(f"/api/pdf/images/jobs/{job_id}").status_code == 404


def test_page_image_names_route_names_the_files_without_rendering(
    client: TestClient, tmp_path: Path
) -> None:
    """What the Save Page Images dialog asks before anything is rendered:
    the same names the job would return, and no job."""
    pdf_jobs._reset_for_tests()
    _write_gallery_item(tmp_path, os.environ["PROXY_SCALER_DB_PATH"], "tag-a")

    resp = client.post("/api/pdf/images/names", json=_page_images_body(archive=False))
    assert resp.status_code == 200
    assert resp.json() == {"stem": "Deck", "files": ["Deck-page-01.jpg"]}
    assert pdf_jobs.active_count() == 0

    # A chosen file name replaces the project's, kept as typed apart from
    # what a file system refuses.
    body = _page_images_body(archive=False, file_name="  Friday Night: v2. ", image_format="png")
    assert client.post("/api/pdf/images/names", json=body).json() == {
        "stem": "Friday Night_ v2",
        "files": ["Friday Night_ v2-page-01.png"],
    }
    started = client.post("/api/pdf/images/jobs", json=body).json()
    assert started["files"] == ["Friday Night_ v2-page-01.png"]
    assert _await_pdf_job(client, started["job_id"])["status"] == "done"
    assert client.delete(f"/api/pdf/images/jobs/{started['job_id']}").status_code == 204

    # Validation is the job's.
    assert client.post("/api/pdf/images/names", json=_page_images_body(entries=[])).status_code == 400


def test_page_image_names_say_which_side_with_back_printing() -> None:
    from proxy_scaler.api.routers.pdf import page_image_names
    from proxy_scaler.api.schemas import PageImageFormatIn

    assert page_image_names(
        "Deck", [False, True, False, True], back_printing=True, image_format=PageImageFormatIn.JPG
    ) == [
        "Deck-page-01-front.jpg",
        "Deck-page-02-back.jpg",
        "Deck-page-03-front.jpg",
        "Deck-page-04-back.jpg",
    ]
    # Numbering widens rather than mis-sorting past 99 pages.
    names = page_image_names(
        "Deck", [False] * 100, back_printing=False, image_format=PageImageFormatIn.PNG
    )
    assert names[0] == "Deck-page-001.png" and names[-1] == "Deck-page-100.png"


def test_page_images_job_validation_and_single_flight(client: TestClient, tmp_path: Path) -> None:
    pdf_jobs._reset_for_tests()
    assert client.post("/api/pdf/images/jobs", json=_page_images_body(entries=[])).status_code == 400
    assert client.post("/api/pdf/images/jobs", json=_page_images_body(image_format="gif")).status_code == 422

    _write_gallery_item(tmp_path, os.environ["PROXY_SCALER_DB_PATH"], "tag-a")
    running = pdf_jobs.create_job(filename="other.pdf", total=5)
    assert client.post("/api/pdf/images/jobs", json=_page_images_body()).status_code == 409
    # A job still rendering is cancelled, not discarded.
    assert client.delete(f"/api/pdf/images/jobs/{running.id}").status_code == 404
    assert client.get(f"/api/pdf/images/jobs/{running.id}/result").status_code == 409


def test_page_images_job_refuses_a_render_that_cannot_fit_in_memory(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    """Refused up front, with the numbers: running out mid-render usually
    kills the server instead of raising anything it could report."""
    from proxy_scaler import host_memory

    pdf_jobs._reset_for_tests()
    _write_gallery_item(tmp_path, os.environ["PROXY_SCALER_DB_PATH"], "tag-a")

    monkeypatch.setattr(host_memory, "available_bytes", lambda: 10 * 1024 * 1024)
    resp = client.post("/api/pdf/images/jobs", json=_page_images_body())
    assert resp.status_code == 400
    assert "memory" in resp.json()["detail"] and "lower Export DPI" in resp.json()["detail"]
    assert pdf_jobs.active_count() == 0

    # Unknown is not a reason to refuse.
    monkeypatch.setattr(host_memory, "available_bytes", lambda: None)
    resp = client.post("/api/pdf/images/jobs", json=_page_images_body())
    assert resp.status_code == 202
    assert _await_pdf_job(client, resp.json()["job_id"])["status"] == "done"


def test_page_images_job_refuses_a_page_too_large_for_a_jpg(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    from proxy_scaler import host_memory

    pdf_jobs._reset_for_tests()
    _write_gallery_item(tmp_path, os.environ["PROXY_SCALER_DB_PATH"], "tag-a")
    monkeypatch.setattr(host_memory, "available_bytes", lambda: None)
    resp = client.post(
        "/api/pdf/images/jobs",
        json=_page_images_body(page_width_mm=20000.0, export_dpi=100, image_format="jpg"),
    )
    assert resp.status_code == 400
    assert "JPG" in resp.json()["detail"]


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (MemoryError(), "ran out of memory"),
        (OSError(28, "No space left on device"), "ran out of disk space"),
        (RuntimeError("boom"), "boom"),
    ],
)
def test_page_images_job_reports_why_it_failed_and_leaves_nothing_behind(
    client: TestClient, tmp_path: Path, monkeypatch, raised, expected
) -> None:
    """A MemoryError's str() is empty and an ENOSPC's names no remedy;
    both reach the client as a sentence, and the job's files are gone."""
    import tempfile

    from proxy_scaler.api.routers import pdf as pdf_router

    pdf_jobs._reset_for_tests()
    _write_gallery_item(tmp_path, os.environ["PROXY_SCALER_DB_PATH"], "tag-a")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()

    def explode(*_args, **_kwargs):
        raise raised
        yield  # pragma: no cover — makes this a generator, like the real one

    monkeypatch.setattr(pdf_router, "render_page_images", explode)
    for archive in (True, False):
        resp = client.post("/api/pdf/images/jobs", json=_page_images_body(archive=archive))
        assert resp.status_code == 202
        final = _await_pdf_job(client, resp.json()["job_id"])
        assert final["status"] == "failed"
        assert expected in final["error"]
        assert list((tmp_path / "tmp").iterdir()) == []


def test_stale_page_image_scratch_is_swept_but_recent_is_kept(tmp_path, monkeypatch) -> None:
    """What a killed server left behind goes; anything young enough to
    belong to a live job — this process's or another's — stays."""
    import tempfile

    from proxy_scaler.api.routers import pdf as pdf_router

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    stale = tmp_path / "proxy-scaler-pages-old"
    fresh = tmp_path / "proxy-scaler-pages-new"
    other = tmp_path / "something-else"
    for d in (stale, fresh, other):
        d.mkdir()
        (d / "page.png").write_bytes(b"x")
    long_ago = time.time() - pdf_router._STALE_SCRATCH_SECONDS - 60
    os.utime(stale, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))

    pdf_router._sweep_stale_scratch()

    assert not stale.exists()
    assert fresh.exists() and other.exists()
