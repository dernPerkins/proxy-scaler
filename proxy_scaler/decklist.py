"""Parse MTG decklist lines in quantity+name or quantity+name+set+collector form."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# Trailing "(set) collector" — set is alphanumeric; collector is opaque (21p, DDG-14, etc.)
_SET_COLLECTOR_RE = re.compile(
    r"^(?P<name>.+?)\s+\((?P<set>[A-Za-z0-9]+)\)\s+(?P<collector>\S+)\s*$"
)
# Trailing bare collector number with NO set code — "Sol Ring 263" — the
# best some deck managers can export (notably for non-English cards, whose
# printings they often don't model at all). Deliberately strict about what
# counts as a collector number (digits + one optional letter suffix, like
# 263 or 123a): a looser token would start eating the ends of card names.
# The number is a *hint*, not an exact printing — set_code stays None and
# resolution matches it against the name's printings, falling back to the
# plain name-only path when it matches nothing (see
# card_lookup.CardResolver). Card names ending in a bare number would be
# misparsed here, but no real Magic card name does ("Borrowing 100,000
# Arrows" has commas, so its last token doesn't match) — and resolution
# retries with the number folded back into the name anyway.
_NAME_COLLECTOR_RE = re.compile(r"^(?P<name>.+?)\s+(?P<collector>\d{1,4}[A-Za-z]?)\s*$")
# Trailing finish markers Moxfield and Archidekt append to a line: "*F*"
# (foil), "*E*" (etched). A proxy prints the same art either way, so the
# marker is dropped. Not to be confused with the "★" some printings carry
# in their collector number ("Sol Ring (40k) 251★ *F*"): Scryfall lists
# 251★ (the surge foil) as its own printing beside plain 251, so the star
# stays part of the collector number and resolves that exact printing.
_FINISH_MARKER_RE = re.compile(r"(?:\s+\*[A-Za-z]\*)+\s*$")
# Optional x after the count covers the "4x Lightning Bolt" style many
# deck-site exports use.
_QTY_RE = re.compile(r"^(?P<qty>\d+)[xX]?\s+(?P<rest>.+)$")

# Common section headers / noise lines to skip
_SKIP_LINES = {
    "deck",
    "sideboard",
    "maybeboard",
    "commander",
    "companion",
    "mainboard",
    "main",
}


@dataclass(frozen=True)
class FaceOverride:
    """A face of a Scryfall entry printed from something other than the
    entry's own printing (see DeckEntryIn.face_overrides): a Custom Image
    (custom_hash), or one face of another Scryfall printing of the same
    card (scryfall_id + source_face). `face` is the face's position: 0 for
    a single-faced card or a DFC's front, 1 for a DFC's back."""

    face: int
    total_faces: int
    # None while the art is chosen but not downloaded (FaceOverrideIn),
    # and always None for a printing override.
    custom_hash: str | None
    # Set instead of custom_hash: the printing whose face `source_face`
    # prints here. source_face None means the same position as `face`.
    scryfall_id: str | None = None
    source_face: int | None = None

    @property
    def source_position(self) -> int:
        """Which face of the `scryfall_id` printing prints here."""
        return self.face if self.source_face is None else self.source_face


@dataclass(frozen=True)
class BackCard:
    """A Back Card (docs/adr/0011): face `source_face` of the Scryfall
    printing `scryfall_id`, printed on an entry's Reverse. Unlike a
    FaceOverride it is a different card and keeps its own identity."""

    scryfall_id: str
    source_face: int = 0
    name: str = ""
    # Its art, when not its own Scryfall face (BackCardIn): a Custom
    # Image's hash, or art_pending while that image is still on its way.
    custom_hash: str | None = None
    art_pending: bool = False

    @property
    def prints_scryfall(self) -> bool:
        """Whether it prints its own Scryfall face (no art of its own)."""
        return not self.custom_hash and not self.art_pending


@dataclass(frozen=True)
class DeckEntry:
    quantity: int
    name: str
    set_code: str | None = None
    collector_number: str | None = None
    raw_line: str = ""
    # Never parsed from decklist text — carried by entries the client sends
    # for cards it has already pinned to an exact printing (scryfall_id) or
    # stamped with the project's language preference (lang). See
    # card_lookup.CardResolver for how they steer resolution.
    scryfall_id: str | None = None
    lang: str | None = None
    # Also never parsed from decklist text: set by the client for a Custom
    # Image (a card front the user uploaded — see proxy_scaler/customs.py),
    # identifying it by the sha256 of its bytes. When set, this entry has
    # no printing at all and matches gallery images by hash alone.
    custom_hash: str | None = None
    # Also client-only: this entry's own choice of what prints on its
    # Reverse. "inherit" takes the project's default (the Selected Back,
    # or blank under reverse_fill=BLANK); "blank" and "image" override it,
    # the latter naming a Back Image by the sha256 of its bytes. Ignored
    # for a double-faced card whose transform side prints on its own back
    # — see pdf_layout.build_print_slots.
    back_mode: str = "inherit"
    back_hash: str | None = None
    # Set in back_mode "card": the Back Card on this entry's Reverse.
    back_card: BackCard | None = None
    # Client-only too: faces of this Scryfall card printed from a Custom
    # Image (MPC Fill art) or another printing's face rather than the
    # printing's own art. A tuple so the entry stays hashable.
    face_overrides: tuple[FaceOverride, ...] = ()

    @property
    def is_custom(self) -> bool:
        return self.custom_hash is not None

    def override_for(self, face_index: int | None) -> FaceOverride | None:
        """The override for a face, by Scryfall face_index (None, a
        single-faced card, is position 0)."""
        position = face_index or 0
        for override in self.face_overrides:
            if override.face == position:
                return override
        return None

    @property
    def has_exact_printing(self) -> bool:
        return self.set_code is not None and self.collector_number is not None


def parse_line(line: str) -> DeckEntry | None:
    """Parse a single decklist line. Returns None for blank/header lines."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith("//"):
        return None

    lower = stripped.lower()
    if lower in _SKIP_LINES:
        return None

    qty_match = _QTY_RE.match(stripped)
    if qty_match:
        quantity = int(qty_match.group("qty"))
        rest = qty_match.group("rest").strip()
    else:
        # Allow bare name / name+set lines without quantity (treat as 1)
        quantity = 1
        rest = stripped
    rest = _FINISH_MARKER_RE.sub("", rest)

    set_match = _SET_COLLECTOR_RE.match(rest)
    if set_match:
        return DeckEntry(
            quantity=quantity,
            name=set_match.group("name").strip(),
            set_code=set_match.group("set").lower(),
            collector_number=set_match.group("collector"),
            raw_line=stripped,
        )

    hint_match = _NAME_COLLECTOR_RE.match(rest)
    if hint_match:
        # Collector-number hint, no set (has_exact_printing stays False —
        # set_code is None). See _NAME_COLLECTOR_RE above.
        return DeckEntry(
            quantity=quantity,
            name=hint_match.group("name").strip(),
            collector_number=hint_match.group("collector"),
            raw_line=stripped,
        )

    return DeckEntry(
        quantity=quantity,
        name=rest,
        raw_line=stripped,
    )


def parse_decklist_text(text: str) -> list[DeckEntry]:
    """Parse decklist text (newline-separated) into DeckEntry records."""
    entries: list[DeckEntry] = []
    for line in text.splitlines():
        entry = parse_line(line)
        if entry is not None:
            entries.append(entry)
    return entries


def parse_decklist(path: Path | str) -> list[DeckEntry]:
    """Parse a decklist file into DeckEntry records."""
    path = Path(path)
    return parse_decklist_text(path.read_text(encoding="utf-8"))
