"""Back Card (docs/adr/0011): one face of a different card printed on an
entry's Reverse. Unlike a face override it keeps its own identity: it is
fetched and reported under its own name, never counts as a card, and
rides on the front's print slot — or, while transform sides print as
cards of their own, prints as one right after its front (docs/adr/0012)."""

from __future__ import annotations

from pathlib import Path

import pytest

from proxy_scaler import carddb, db
from proxy_scaler.decklist import BackCard, DeckEntry
from proxy_scaler.pdf_layout import (
    ReverseFill,
    build_print_slots,
    match_quantities,
    resolve_reverse,
    reverse_is_blank,
)
from proxy_scaler.pipeline import FaceResult
from proxy_scaler.scryfall import ScryfallClient
from proxy_scaler.services import generation

ELVES_ID = "11111111-1111-1111-1111-111111111111"
TREASURE_ID = "22222222-2222-2222-2222-222222222222"
CLUE_ID = "33333333-3333-3333-3333-333333333333"

ELVES = {
    "id": ELVES_ID,
    "name": "Llanowar Elves",
    "set": "m19",
    "collector_number": "314",
    "layout": "normal",
    "image_status": "highres_scan",
    "image_uris": {"png": "https://example.com/elves.png"},
}
TREASURE = {
    "id": TREASURE_ID,
    "name": "Treasure",
    "set": "tm19",
    "collector_number": "1",
    "layout": "token",
    "image_status": "highres_scan",
    "image_uris": {"png": "https://example.com/treasure.png"},
}


@pytest.fixture(autouse=True)
def _no_default_card_corpus(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(carddb, "DEFAULT_CARD_DB_PATH", tmp_path / "no-corpus.db")


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


@pytest.fixture
def resolves(monkeypatch) -> None:
    by_id = {ELVES_ID: ELVES, TREASURE_ID: TREASURE}
    monkeypatch.setattr(
        ScryfallClient,
        "resolve_many",
        lambda self, entries: [(by_id[e.scryfall_id], []) for e in entries],
    )


def _treasure_back(name: str = "Treasure") -> BackCard:
    return BackCard(TREASURE_ID, 0, name)


def _elves(back: BackCard | None = None, *, quantity: int = 1) -> DeckEntry:
    return DeckEntry(
        quantity=quantity,
        name="Llanowar Elves",
        set_code="m19",
        collector_number="314",
        scryfall_id=ELVES_ID,
        back_mode="card" if back else "inherit",
        back_card=back,
    )


def _face(
    scryfall_id: str, name: str, set_code: str, collector: str, dpi: int = 1200, model=None
) -> FaceResult:
    kwargs = {"model": model} if model else {}
    return FaceResult(
        out_path=Path(f"/o/{name.lower().replace(' ', '-')}-{dpi}.png"),
        original_path=Path(f"/c/{name}.png"),
        scryfall_id=scryfall_id,
        face_index=None,
        face_name=name,
        card_name=name,
        set_code=set_code,
        collector_number=collector,
        png_url="",
        dpi=dpi,
        total_faces=1,
        **kwargs,
    )


def _elves_face(dpi: int = 1200) -> FaceResult:
    return _face(ELVES_ID, "Llanowar Elves", "m19", "314", dpi)


def _treasure_face(dpi: int = 1200) -> FaceResult:
    return _face(TREASURE_ID, "Treasure", "tm19", "1", dpi)


# --- wire --------------------------------------------------------------------


def test_converter_takes_a_back_card() -> None:
    from fastapi import HTTPException

    from proxy_scaler.api.entries import to_deck_entry
    from proxy_scaler.api.schemas import DeckEntryIn

    entry = to_deck_entry(
        DeckEntryIn(
            name="Llanowar Elves",
            scryfall_id=ELVES_ID,
            back_mode="card",
            back_card={"scryfall_id": TREASURE_ID.upper(), "name": "Treasure"},
        )
    )
    assert entry.back_mode == "card"
    assert entry.back_card == _treasure_back()

    # "card" with nothing to name follows the project.
    bare = to_deck_entry(DeckEntryIn(name="Llanowar Elves", back_mode="card"))
    assert (bare.back_mode, bare.back_card) == ("inherit", None)
    # A back card sent in another mode is ignored.
    stale = to_deck_entry(
        DeckEntryIn(name="x", back_mode="blank", back_card={"scryfall_id": TREASURE_ID})
    )
    assert (stale.back_mode, stale.back_card) == ("blank", None)

    with pytest.raises(HTTPException) as info:
        to_deck_entry(
            DeckEntryIn(name="x", back_mode="card", back_card={"scryfall_id": "../../etc"})
        )
    assert info.value.status_code == 400


# --- generation --------------------------------------------------------------


def test_download_fetches_the_back_card_once_under_its_own_name(
    db_path, tmp_path, resolves
) -> None:
    queued, failed, _ids = generation.enqueue_download_entries(
        [_elves(_treasure_back()), _elves(_treasure_back(), quantity=3), _elves()],
        output_dir=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        weights_dir=tmp_path / "weights",
        project_tag="tag",
        db_path=db_path,
    )
    assert failed == 0
    tasks = db.list_tasks(db_path=db_path)
    assert sorted(t.scryfall_id for t in tasks) == sorted([ELVES_ID, TREASURE_ID])


def test_a_back_card_in_another_mode_is_not_fetched(db_path, tmp_path, resolves) -> None:
    entry = DeckEntry(
        quantity=1, name="Llanowar Elves", scryfall_id=ELVES_ID,
        back_mode="blank", back_card=_treasure_back(),
    )
    generation.enqueue_download_entries(
        [entry],
        output_dir=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        weights_dir=tmp_path / "weights",
        project_tag="tag",
        db_path=db_path,
    )
    assert [t.scryfall_id for t in db.list_tasks(db_path=db_path)] == [ELVES_ID]


# --- print matching ----------------------------------------------------------


def test_the_back_card_rides_on_the_front_and_adds_no_card() -> None:
    gallery = [_elves_face(), _treasure_face()]
    units, missing, missing_at_dpi = match_quantities(
        [_elves(_treasure_back(), quantity=3)], gallery, preferred_dpi=1200
    )
    assert missing == [] and missing_at_dpi == []
    (unit,) = units
    assert unit.quantity == 3
    assert unit.best.card_name == "Llanowar Elves"
    # Its own identity, not dressed as the Elves.
    assert unit.back_face is not None
    assert unit.back_face.scryfall_id == TREASURE_ID
    assert unit.back_face.card_name == "Treasure"

    for pair in (True, False):
        slots = build_print_slots(units, pair_back_faces=pair)
        assert len(slots) == 3
        assert all(s.reverse is unit.back_face for s in slots)
        path, face, back = resolve_reverse(slots[0], {}, None, ReverseFill.BLANK)
        assert path == Path("/o/treasure-1200.png") and face is unit.back_face and back is None
        assert not reverse_is_blank(slots[0], ReverseFill.BLANK)


# --- as a card of its own (docs/adr/0012) --------------------------------------


def _names(slots) -> list[str]:
    return [s.front.card_name for s in slots]


def test_a_promoted_back_card_prints_as_its_own_card_after_its_front() -> None:
    gallery = [_elves_face(), _treasure_face()]
    units, missing, _ = match_quantities([_elves(_treasure_back(), quantity=2)], gallery)
    assert missing == []
    slots = build_print_slots(units, pair_back_faces=False, promote_back_cards=True)
    assert _names(slots) == ["Llanowar Elves", "Llanowar Elves", "Treasure", "Treasure"]
    # Both cards take the back any other card would: the "card" choice is
    # spent on the second slot.
    from proxy_scaler.pdf_layout import BackSource

    backs = {"default": BackSource(Path("/b/default.png"))}
    for slot in slots:
        assert slot.reverse is None and slot.back_mode == "inherit"
        path, face, back = resolve_reverse(slot, backs, "default", ReverseFill.BACK_IMAGE)
        assert path == Path("/b/default.png") and face is None and back is backs["default"]
        assert reverse_is_blank(slot, ReverseFill.BLANK)


def test_promotion_leaves_other_cards_backs_alone() -> None:
    gallery = [_elves_face(), _treasure_face()]
    entries = [
        _elves(_treasure_back()),
        DeckEntry(
            quantity=1, name="Llanowar Elves", set_code="m19", collector_number="314",
            scryfall_id=ELVES_ID, back_mode="image", back_hash="b" * 64,
        ),
    ]
    units, _, _ = match_quantities(entries, gallery)
    slots = build_print_slots(units, pair_back_faces=False, promote_back_cards=True)
    assert [(s.front.card_name, s.back_mode) for s in slots] == [
        ("Llanowar Elves", "inherit"),
        ("Treasure", "inherit"),
        ("Llanowar Elves", "image"),
    ]


def test_a_promoted_back_card_follows_its_own_copy_under_copy_order() -> None:
    gallery = [_elves_face(), _treasure_face()]
    entries = [_elves(_treasure_back(), quantity=2), _elves()]
    units, _, _ = match_quantities(entries, gallery)
    slots = build_print_slots(
        units, pair_back_faces=False, copy_order=[0, 1, 0], promote_back_cards=True
    )
    assert _names(slots) == [
        "Llanowar Elves", "Treasure", "Llanowar Elves", "Llanowar Elves", "Treasure",
    ]


def test_face_order_places_a_promoted_back_card() -> None:
    gallery = [_elves_face(), _treasure_face()]
    entries = [_elves(_treasure_back(), quantity=2), _elves()]
    units, _, _ = match_quantities(entries, gallery)
    face_order = [(0, 1), (0, 0), (1, 0), (0, 0), (0, 1)]
    promoted = build_print_slots(
        units, pair_back_faces=False, face_order=face_order, promote_back_cards=True
    )
    assert _names(promoted) == [
        "Treasure", "Llanowar Elves", "Llanowar Elves", "Llanowar Elves", "Treasure",
    ]
    # On its front's Reverse, the same items emit nothing.
    riding = build_print_slots(units, pair_back_faces=True, face_order=face_order)
    assert _names(riding) == ["Llanowar Elves"] * 3
    assert [s.reverse.card_name if s.reverse else None for s in riding] == [
        "Treasure", None, "Treasure",
    ]


def test_a_back_card_with_no_image_is_not_promoted() -> None:
    units, missing, _ = match_quantities([_elves(_treasure_back())], [_elves_face()])
    assert missing == ["Treasure"]
    (slot,) = build_print_slots(units, pair_back_faces=False, promote_back_cards=True)
    assert slot.front.card_name == "Llanowar Elves"
    # Still nothing there, rather than the Selected Back.
    assert resolve_reverse(slot, {}, "default", ReverseFill.BACK_IMAGE) == (None, None, None)


def test_the_default_zip_ships_a_promoted_back_card_as_a_front() -> None:
    from proxy_scaler.api.routers.export import _default_backs
    from proxy_scaler.pdf_layout import BackSource

    gallery = [_elves_face(), _treasure_face()]
    units, _, _ = match_quantities([_elves(_treasure_back(), quantity=2)], gallery)
    slots = build_print_slots(units, pair_back_faces=False, promote_back_cards=True)
    backs = {"default": BackSource(Path("/b/default.png"))}
    shipped = _default_backs(slots, backs, "default", ReverseFill.BACK_IMAGE)
    assert [path for path, _face, _back in shipped] == [Path("/b/default.png")]


def test_lines_with_different_backs_stay_apart() -> None:
    clue = BackCard(CLUE_ID, 0, "Clue")
    gallery = [_elves_face(), _treasure_face(), _face(CLUE_ID, "Clue", "tm19", "2")]
    entries = [_elves(_treasure_back(), quantity=2), _elves(clue), _elves(quantity=4)]
    units, missing, _ = match_quantities(entries, gallery)
    assert missing == []
    assert [(u.quantity, u.back_face.card_name if u.back_face else None) for u in units] == [
        (2, "Treasure"),
        (1, "Clue"),
        (4, None),
    ]


def test_a_standalone_token_line_is_untouched() -> None:
    token = DeckEntry(
        quantity=2, name="Treasure", set_code="tm19", collector_number="1",
        scryfall_id=TREASURE_ID,
    )
    units, missing, _ = match_quantities(
        [_elves(_treasure_back()), token], [_elves_face(), _treasure_face()]
    )
    assert missing == []
    assert [(u.best.card_name, u.quantity) for u in units] == [
        ("Llanowar Elves", 1),
        ("Treasure", 2),
    ]
    assert len(build_print_slots(units, pair_back_faces=True)) == 3


def test_a_back_card_never_generated_is_missing_by_its_own_name() -> None:
    missing_entries: list[int] = []
    units, missing, _ = match_quantities(
        [_elves(), _elves(_treasure_back())],
        [_elves_face()],
        missing_entries=missing_entries,
    )
    assert missing == ["Treasure"]
    assert missing_entries == [1]
    back_unit = next(u for u in units if u.back_mode == "card")
    assert back_unit.back_face is None
    (slot,) = build_print_slots([back_unit], pair_back_faces=True)
    # Nothing prints there: it never falls back to the Selected Back.
    assert resolve_reverse(slot, {}, "default", ReverseFill.BACK_IMAGE) == (None, None, None)
    assert not reverse_is_blank(slot, ReverseFill.BLANK)


def test_a_back_card_without_the_requested_dpi_and_no_original_is_reported() -> None:
    from proxy_scaler.pdf_layout import ORIGINAL_MODEL

    assert ORIGINAL_MODEL  # the fallback this test leaves out
    missing_at_dpi_entries: list[int] = []
    units, missing, missing_at_dpi = match_quantities(
        [_elves(_treasure_back())],
        [_elves_face(1200), _treasure_face(600)],
        preferred_dpi=1200,
        missing_at_dpi_entries=missing_at_dpi_entries,
    )
    assert missing == []
    assert len(missing_at_dpi) == 1 and "Treasure" in missing_at_dpi[0]
    assert missing_at_dpi_entries == [0]
    assert units[0].back_face is None


def test_copy_order_keeps_each_copys_back() -> None:
    gallery = [_elves_face(), _treasure_face()]
    entries = [_elves(_treasure_back(), quantity=2), _elves(quantity=1)]
    units, _, _ = match_quantities(entries, gallery)
    slots = build_print_slots(units, pair_back_faces=True, copy_order=[0, 1, 0])
    assert [s.reverse.card_name if s.reverse else None for s in slots] == [
        "Treasure",
        None,
        "Treasure",
    ]


# --- routes' helpers (no HTTP client needed) ----------------------------------


def test_print_gallery_pulls_in_the_back_cards_face(db_path, tmp_path) -> None:
    from proxy_scaler.api.routers.pdf import gallery_for_print

    face = _treasure_face()
    out = tmp_path / "treasure.png"
    out.write_bytes(b"png")
    face.out_path = out
    # Made by another project: this one has never generated it.
    db.upsert_gallery_item("elsewhere", face, db_path=db_path)

    assert gallery_for_print("tag", [_elves()], db_path) == []
    items = gallery_for_print("tag", [_elves(_treasure_back())], db_path)
    assert [i.scryfall_id for i in items] == [TREASURE_ID]


def test_the_default_zip_ships_each_back_card_once() -> None:
    from proxy_scaler.api.routers.export import _default_backs

    gallery = [_elves_face(), _treasure_face()]
    entries = [_elves(_treasure_back(), quantity=2), _elves()]
    units, _, _ = match_quantities(entries, gallery)
    slots = build_print_slots(units, pair_back_faces=False)
    backs = _default_backs(slots, {}, None, ReverseFill.BLANK)
    assert [(path, face.card_name if face else None, back) for path, face, back in backs] == [
        (Path("/o/treasure-1200.png"), "Treasure", None)
    ]


# --- a double-faced front ----------------------------------------------------

DELVER_ID = "44444444-4444-4444-4444-444444444444"


def _delver_face(index: int, name: str) -> FaceResult:
    return FaceResult(
        out_path=Path(f"/o/delver-{index}-1200.png"),
        original_path=Path(f"/c/delver-{index}.png"),
        scryfall_id=DELVER_ID,
        face_index=index,
        face_name=name,
        card_name="Delver of Secrets // Insectile Aberration",
        set_code="isd",
        collector_number="51",
        png_url="",
        dpi=1200,
        total_faces=2,
    )


def _delver(back: BackCard | None = None, *, quantity: int = 1) -> DeckEntry:
    return DeckEntry(
        quantity=quantity,
        name="Delver of Secrets // Insectile Aberration",
        set_code="isd",
        collector_number="51",
        scryfall_id=DELVER_ID,
        back_mode="card" if back else "inherit",
        back_card=back,
    )


def _delver_gallery() -> list[FaceResult]:
    return [
        _delver_face(0, "Delver of Secrets"),
        _delver_face(1, "Insectile Aberration"),
        _treasure_face(),
    ]


@pytest.mark.parametrize("pair", [True, False])
def test_a_back_card_replaces_a_double_faced_cards_own_back(pair: bool) -> None:
    units, missing, missing_at_dpi = match_quantities(
        [_delver(_treasure_back(), quantity=2)], _delver_gallery(), preferred_dpi=1200
    )
    assert missing == [] and missing_at_dpi == []
    # The transform side neither prints behind the front nor as a card of
    # its own, paired or not.
    (unit,) = units
    assert unit.best.face_name == "Delver of Secrets"
    slots = build_print_slots(units, pair_back_faces=pair)
    assert len(slots) == 2
    assert all(s.reverse is unit.back_face for s in slots)
    assert unit.back_face is not None and unit.back_face.card_name == "Treasure"


def test_a_promoted_back_card_stands_in_for_the_transform_side() -> None:
    units, _, _ = match_quantities([_delver(_treasure_back(), quantity=2)], _delver_gallery())
    slots = build_print_slots(units, pair_back_faces=False, promote_back_cards=True)
    # Two cards per copy, as for any unpaired double-faced card, the real
    # transform side still gone.
    assert [s.front.face_name for s in slots] == [
        "Delver of Secrets", "Delver of Secrets", "Treasure", "Treasure",
    ]
    face_order = [(0, 0), (0, 1), (0, 0), (0, 1)]
    ordered = build_print_slots(
        units, pair_back_faces=False, face_order=face_order, promote_back_cards=True
    )
    assert [s.front.face_name for s in ordered] == [
        "Delver of Secrets", "Treasure", "Delver of Secrets", "Treasure",
    ]


def test_a_double_faced_card_without_a_back_card_keeps_its_back() -> None:
    units, missing, _ = match_quantities([_delver(quantity=2)], _delver_gallery())
    assert missing == []
    assert sorted(u.best.face_name for u in units) == ["Delver of Secrets", "Insectile Aberration"]
    assert len(build_print_slots(units, pair_back_faces=True)) == 2
    assert len(build_print_slots(units, pair_back_faces=False)) == 4


def test_only_the_line_with_a_back_card_loses_its_back_face() -> None:
    entries = [_delver(_treasure_back()), _delver(quantity=3)]
    units, missing, _ = match_quantities(entries, _delver_gallery())
    assert missing == []
    backs = [u for u in units if u.best.face_name == "Insectile Aberration"]
    assert sum(u.quantity for u in backs) == 3
    assert len(build_print_slots(units, pair_back_faces=True)) == 4


def test_transform_placements_are_ignored_while_a_back_card_replaces_it() -> None:
    # The client keeps the transform side's placements (Reset to Real Back
    # puts its tile back), so face_order may still carry them.
    entries = [_delver(_treasure_back(), quantity=2), _elves()]
    gallery = [*_delver_gallery(), _elves_face()]
    units, missing, _ = match_quantities(entries, gallery)
    assert missing == []
    face_order = [(1, 0), (0, 0), (0, 1), (0, 0), (0, 1)]
    slots = build_print_slots(units, pair_back_faces=False, face_order=face_order)
    assert [s.front.face_name for s in slots] == [
        "Llanowar Elves",
        "Delver of Secrets",
        "Delver of Secrets",
    ]


# --- art of its own ----------------------------------------------------------

ART_HASH = "a" * 64


def _custom_face(custom_hash: str, label: str, dpi: int = 1200) -> FaceResult:
    return FaceResult(
        out_path=Path(f"/o/custom-{label.lower()}-{dpi}.png"),
        original_path=Path(f"/c/custom-{label}.png"),
        scryfall_id=None,
        face_index=None,
        face_name=label,
        card_name=label,
        set_code=None,
        collector_number=None,
        png_url="",
        dpi=dpi,
        total_faces=1,
        custom_hash=custom_hash,
    )


def _art_back(**kwargs) -> BackCard:
    return BackCard(TREASURE_ID, 0, "Treasure", **kwargs)


def test_converter_takes_a_back_cards_art() -> None:
    from proxy_scaler.api.entries import to_deck_entry
    from proxy_scaler.api.schemas import BackCardIn, DeckEntryIn

    def convert(**back) -> BackCard | None:
        body = DeckEntryIn(
            name="Llanowar Elves",
            scryfall_id=ELVES_ID,
            back_mode="card",
            back_card=BackCardIn(scryfall_id=TREASURE_ID, name="Treasure", **back),
        )
        return to_deck_entry(body).back_card

    art = convert(custom_hash=ART_HASH)
    assert art is not None and art.custom_hash == ART_HASH and not art.prints_scryfall
    pending = convert(art_pending=True)
    assert pending is not None and pending.art_pending and not pending.prints_scryfall
    plain = convert()
    assert plain is not None and plain.prints_scryfall
    # Downloaded art wins over a stale pending flag.
    both = convert(custom_hash=ART_HASH, art_pending=True)
    assert both is not None and both.custom_hash == ART_HASH and not both.art_pending


def test_a_back_card_prints_its_art_and_adds_no_card() -> None:
    gallery = [_elves_face(), _treasure_face(), _custom_face(ART_HASH, "Treasure Art")]
    units, missing, missing_at_dpi = match_quantities(
        [_elves(_art_back(custom_hash=ART_HASH), quantity=2)], gallery, preferred_dpi=1200
    )
    assert missing == [] and missing_at_dpi == []
    (unit,) = units
    assert unit.quantity == 2 and unit.best.card_name == "Llanowar Elves"
    assert unit.back_face is not None and unit.back_face.custom_hash == ART_HASH
    slots = build_print_slots(units, pair_back_faces=True)
    assert len(slots) == 2 and all(s.reverse is unit.back_face for s in slots)


def test_the_same_back_card_with_and_without_art_stays_apart() -> None:
    gallery = [_elves_face(), _treasure_face(), _custom_face(ART_HASH, "Treasure Art")]
    entries = [_elves(_art_back(custom_hash=ART_HASH)), _elves(_treasure_back(), quantity=2)]
    units, missing, _ = match_quantities(entries, gallery)
    assert missing == []
    assert [(u.quantity, u.back_face.custom_hash if u.back_face else None) for u in units] == [
        (1, ART_HASH),
        (2, None),
    ]


def test_art_not_downloaded_yet_is_missing_not_the_scryfall_face() -> None:
    gallery = [_elves_face(), _treasure_face()]
    units, missing, _ = match_quantities([_elves(_art_back(art_pending=True))], gallery)
    assert missing == ["Treasure"]
    (unit,) = units
    assert unit.back_face is None
    (slot,) = build_print_slots(units, pair_back_faces=True)
    # Never a Back Image in its place either.
    assert resolve_reverse(slot, {}, None, ReverseFill.BLANK) == (None, None, None)


def test_a_back_card_with_art_does_not_fetch_its_scryfall_face(db_path, tmp_path, resolves) -> None:
    entry = _elves(_art_back(custom_hash=ART_HASH))
    faces = generation._override_printings([entry])
    assert faces == []
    # ... and registers (and upscales) the art like any custom, by the
    # Back Card's name.
    (custom,) = generation._override_customs([entry])
    assert custom.custom_hash == ART_HASH and custom.name == "Treasure"
    assert generation._override_customs([_elves(_treasure_back())]) == []
