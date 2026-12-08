"""Scryfall API client for resolving printings and expanding card faces."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlsplit, urlunsplit

import requests

from . import debuglog
from .decklist import DeckEntry

log = logging.getLogger(__name__)

SCRYFALL_API = "https://api.scryfall.com"
USER_AGENT = "proxy-scaler/0.1.0 (https://proxy-scaler.com)"
REQUEST_DELAY_S = 0.1

# Image origin: where card-image bytes come from. "worker" (the default) is
# the Proxy Scaler image cache, a Cloudflare Worker + R2 in front of
# Scryfall's image CDN, with a direct-to-Scryfall retry whenever it fails;
# "scryfall" never contacts the Worker. Only image fetches take an origin —
# api.scryfall.com calls and the bulk-data download always go direct. See
# docs/adr/0005-image-fetches-via-cloudflare-worker-cache.md.
ImageOrigin = Literal["worker", "scryfall"]
IMAGE_ORIGINS: tuple[str, ...] = ("worker", "scryfall")
DEFAULT_IMAGE_ORIGIN: ImageOrigin = "worker"
SCRYFALL_IMAGE_HOST = "cards.scryfall.io"
# A constant, not a setting: the Worker's address is part of the trust
# boundary, so pointing the app at another mirror takes a code change.
WORKER_IMAGE_HOST = "img.proxy-scaler.com"
# (connect, read) for the Worker attempt. A short connect timeout keeps an
# unreachable Worker from stalling every download before the fallback.
_WORKER_TIMEOUT_S = (5, 60)

# Every printed-language code Scryfall uses. The single source of truth:
# the import-language dropdown (/api/cards/languages) offers exactly these
# regardless of what corpus is imported, and db.py builds its filename
# lang-segment regex from the same tuple so the two can't drift.
SCRYFALL_LANGUAGES = (
    "en", "es", "fr", "de", "it", "pt", "ja", "ko", "ru",
    "zhs", "zht", "he", "la", "grc", "ar", "sa", "ph", "qya",
)


@dataclass(frozen=True)
class CardFaceImage:
    """One printable face with a source image.

    Normally a Scryfall printing, identified by scryfall_id and fetched
    from png_url. A Custom Image (a card front the user uploaded — see
    proxy_scaler/customs.py) is the other case: custom_hash is set instead
    of scryfall_id, there is no URL to fetch, and set_code/collector_number
    are empty because it has no printing. Everything downstream of
    resolution treats the two the same, keyed on `identity_key`.
    """

    scryfall_id: str
    card_name: str
    face_name: str
    set_code: str
    collector_number: str
    png_url: str
    face_index: int | None  # None = single-faced; 0/1 = DFC front/back
    image_status: str | None = None
    # Scryfall language code ("en", "ja", "zhs", …). Part of a printing's
    # identity now that non-English printings are selectable — it reaches
    # output filenames via pipeline.output_filename, so two languages of
    # the same set/collector never collide on disk.
    lang: str = "en"
    # The localized name as printed on a non-English card ("Aang der
    # Luftnomade"); None on English printings, where card_name IS the
    # printed name. Display-only — identity, dedup, and filenames all stay
    # keyed on the English/oracle card_name.
    printed_name: str | None = None
    # The name printed on a Universes Beyond card instead of its own
    # ("Cloud Strife" on Najeela, the Blade-Blossom); None almost always.
    # Display-only, like printed_name.
    flavor_name: str | None = None
    # How many faces this printing actually has an image for (usually 2 for
    # DFC/transform, 1 otherwise — but Scryfall occasionally lacks a PNG for
    # one face, and expand_faces() already excludes that face below, so this
    # reflects "printable faces", not a layout assumption). None only for a
    # CardFaceImage built somewhere other than expand_faces().
    total_faces: int | None = None
    # sha256 of a user-uploaded card front. Set exactly when this face is a
    # Custom Image, in which case scryfall_id/png_url are "" — the pipeline
    # branches on is_custom, never on a falsy png_url.
    custom_hash: str | None = None
    # sha256 of a Back Image (proxy_scaler/backs.py), for a back being
    # upscaled from the Backs tab. Same contract as custom_hash.
    back_hash: str | None = None

    @property
    def is_custom(self) -> bool:
        return self.custom_hash is not None

    @property
    def is_back(self) -> bool:
        return self.back_hash is not None

    @property
    def is_upload(self) -> bool:
        """A user-supplied image of either kind — no Scryfall printing."""
        return self.is_custom or self.is_back

    @property
    def identity_key(self) -> str:
        """The string this face is identified by — see customs.identity_key."""
        from proxy_scaler.customs import identity_key

        return identity_key(self.scryfall_id or None, self.custom_hash, self.back_hash)

    @property
    def is_dfc_face(self) -> bool:
        return self.face_index is not None

    @property
    def face_label(self) -> str | None:
        if self.face_index is None:
            return None
        return "front" if self.face_index == 0 else "back"


class ScryfallError(Exception):
    """Raised when Scryfall cannot resolve a card."""


class ScryfallNotFound(ScryfallError):
    """Scryfall answered 404: the request was fine, there is just no such
    card. Distinguished from other failures so a lookup can try another
    strategy on a miss without also retrying on rate limits or outages."""


class ScryfallClient:
    def __init__(
        self,
        session: requests.Session | None = None,
        delay_s: float = REQUEST_DELAY_S,
    ) -> None:
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            }
        )
        self._delay_s = delay_s
        self._last_request = 0.0

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request
        if elapsed < self._delay_s:
            time.sleep(self._delay_s - elapsed)

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        self._throttle()
        url = f"{SCRYFALL_API}{path}"
        started = time.monotonic()
        try:
            resp = self._session.get(url, params=params, timeout=30)
        except requests.RequestException as exc:
            debuglog.http_failure(log, "GET", url, None, started, exc)
            raise
        self._last_request = time.monotonic()
        if resp.status_code == 404:
            # A miss, not a failure — lookups try another strategy on it —
            # but still worth a line when tracing why a card resolved oddly.
            debuglog.http_failure(log, "GET", url, 404, started, params)
            raise ScryfallNotFound(f"Card not found: {url} params={params}")
        if not resp.ok:
            debuglog.http_failure(log, "GET", url, resp.status_code, started, params)
            raise ScryfallError(
                f"Scryfall HTTP {resp.status_code} for {url}: {resp.text[:200]}"
            )
        return resp.json()

    def _post(self, path: str, json: dict[str, Any]) -> dict[str, Any]:
        self._throttle()
        url = f"{SCRYFALL_API}{path}"
        started = time.monotonic()
        try:
            resp = self._session.post(url, json=json, timeout=30)
        except requests.RequestException as exc:
            debuglog.http_failure(log, "POST", url, None, started, exc)
            raise
        self._last_request = time.monotonic()
        if not resp.ok:
            debuglog.http_failure(log, "POST", url, resp.status_code, started, None)
            raise ScryfallError(
                f"Scryfall HTTP {resp.status_code} for {url}: {resp.text[:200]}"
            )
        return resp.json()

    def fetch_by_set_collector(
        self, set_code: str, collector: str, lang: str | None = None
    ) -> dict[str, Any]:
        # Collector numbers may contain letters/hyphens; URL-encode the path segment
        code = quote(set_code.lower(), safe="")
        number = quote(collector, safe="")
        if lang:
            # /cards/{set}/{number}/{lang} — the only live endpoint that can
            # name a language; /cards/collection identifiers cannot. 404s
            # when that language of the printing doesn't exist, so callers
            # wanting a fallback retry without lang.
            return self._get(f"/cards/{code}/{number}/{quote(lang, safe='')}")
        return self._get(f"/cards/{code}/{number}")

    def fetch_by_name(self, name: str) -> dict[str, Any]:
        """Resolve a bare card name: exact match first, fuzzy on a miss.

        Scryfall documents both ``exact`` and ``fuzzy`` as case-insensitive,
        but fuzzy isn't reliably so — as of 2026-09-18, fuzzy="verdant
        kraken" 404s while fuzzy="Verdant Kraken" and exact="verdant
        kraken" both resolve (other lowercase names, like "lightning
        bolt", are fine). Exact is case-insensitive in practice, so a
        correctly spelled name of any casing settles in one request; only
        typos and partial names pay for the second, fuzzy, request.
        """
        try:
            return self._get("/cards/named", params={"exact": name})
        except ScryfallNotFound:
            return self._get("/cards/named", params={"fuzzy": name})

    def fetch_token_by_name(self, names: list[str]) -> dict[str, Any]:
        """The newest token or emblem named exactly any of `names` (Add
        Cards' Tokens Only). /cards/named can't filter by type, and its
        fuzzy match prefers real cards — "Goblin Token" lands on a Goblin
        creature card, not the Goblin token — so this is a search instead.
        include_extras is what lets a search see tokens at all. Exact names
        only: Scryfall has no fuzzy match that takes a type filter."""
        wanted = " OR ".join(f'!"{n.replace(chr(34), "")}"' for n in names)
        try:
            resp = self._get(
                "/cards/search",
                params={
                    "q": f"({wanted}) (t:token OR t:emblem)",
                    "include_extras": "true",
                    "order": "released",
                    "dir": "desc",
                },
            )
        except ScryfallNotFound:
            raise ScryfallNotFound(f"No token named {names[0]!r}") from None
        data = resp.get("data") or []
        if not data:
            raise ScryfallNotFound(f"No token named {names[0]!r}")
        return data[0]

    def resolve_collection(
        self, identifiers: list[dict[str, str]], *, chunk_size: int = 75
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Resolve many cards in one or more batched requests via Scryfall's
        /cards/collection endpoint — their recommended way to look up many
        cards at once (up to `chunk_size` identifiers per request), instead
        of one request per card. Returns (data, not_found)."""
        data: list[dict[str, Any]] = []
        not_found: list[dict[str, Any]] = []
        for i in range(0, len(identifiers), chunk_size):
            chunk = identifiers[i : i + chunk_size]
            resp = self._post("/cards/collection", {"identifiers": chunk})
            data.extend(resp.get("data", []))
            not_found.extend(resp.get("not_found", []))
        return data, not_found

    def resolve(self, entry: DeckEntry) -> tuple[dict[str, Any], list[str]]:
        """Resolve a deck entry to a Scryfall card object.

        Returns (card_json, warnings).
        """
        warnings: list[str] = []
        if entry.has_exact_printing:
            assert entry.set_code is not None and entry.collector_number is not None
            card = self.fetch_by_set_collector(entry.set_code, entry.collector_number)
            warning = _exact_printing_warning(entry, card)
            if warning:
                warnings.append(warning)
        else:
            card = self.fetch_by_name(entry.name)
            warnings.append(_name_only_note(card))
        return card, warnings

    def resolve_many(
        self, entries: list[DeckEntry]
    ) -> list[tuple[dict[str, Any], list[str]] | ScryfallError]:
        """Resolve many deck entries efficiently.

        Exact-printing entries are batch-resolved via resolve_collection()
        (a handful of requests instead of one per card). Name-only entries
        still resolve individually via fuzzy name search — the collection
        endpoint only does exact name matching, which would silently break
        fuzzy resolution for typo'd or partial names.

        Positionally aligned with `entries`: each slot is either a
        successful (card_json, warnings) or a ScryfallError representing
        that entry's own failure, mirroring how process_entries()
        independently try/excepts each entry today so one bad card doesn't
        abort the rest.
        """
        results: list[tuple[dict[str, Any], list[str]] | ScryfallError] = [
            None  # type: ignore[list-item]
        ] * len(entries)

        exact_indices = [i for i, e in enumerate(entries) if e.has_exact_printing]
        if exact_indices:
            identifiers = [
                {
                    "set": entries[i].set_code,
                    "collector_number": entries[i].collector_number,
                }
                for i in exact_indices
            ]
            try:
                data, _not_found = self.resolve_collection(identifiers)
            except ScryfallError:
                # Batch call itself failed — fall back to resolving every
                # exact-printing entry individually rather than failing
                # the whole run; batching is a speed optimization, not a
                # new failure mode.
                data = []

            by_key: dict[tuple[str, str], dict[str, Any]] = {
                (str(card.get("set", "")).lower(), str(card.get("collector_number", ""))): card
                for card in data
            }

            for i in exact_indices:
                entry = entries[i]
                key = (entry.set_code.lower(), str(entry.collector_number))
                card = by_key.get(key)
                if card is None:
                    # Missing from the batch response (genuinely not_found,
                    # or the whole batch call failed) — fall back to an
                    # individual request for a precise per-card error.
                    try:
                        card = self.fetch_by_set_collector(
                            entry.set_code, entry.collector_number
                        )
                    except ScryfallError as exc:
                        results[i] = exc
                        continue
                warning = _exact_printing_warning(entry, card)
                results[i] = (card, [warning] if warning else [])

        for i, entry in enumerate(entries):
            if entry.has_exact_printing:
                continue
            try:
                card = self.fetch_by_name(entry.name)
            except ScryfallError as exc:
                results[i] = exc
                continue
            results[i] = (card, [_name_only_note(card)])

        return results


def _exact_printing_warning(entry: DeckEntry, card: dict[str, Any]) -> str | None:
    returned = card.get("name", "")
    if _names_compatible(entry.name, returned):
        return None
    # A list written in the printing's own language is just as compatible:
    # "Aang der Luftnomade" matching its German printing is not a mismatch.
    printed = card_printed_name(card)
    if printed and _names_compatible(entry.name, printed):
        return None
    return (
        f"Name mismatch: list has {entry.name!r}, "
        f"Scryfall returned {returned!r} "
        f"({card.get('set')}/{card.get('collector_number')})"
    )


def _name_only_note(card: dict[str, Any]) -> str:
    return (
        f"Name-only lookup resolved to "
        f"{card.get('name')} ({card.get('set')}/{card.get('collector_number')}) "
        f"[image_status={card.get('image_status')}]"
    )


def _names_compatible(listed: str, returned: str) -> bool:
    """True if listed name reasonably matches Scryfall card name."""
    a = _normalize_name(listed)
    b = _normalize_name(returned)
    if a == b:
        return True
    # Allow front-face-only list names for DFCs
    if "//" in b:
        front = _normalize_name(b.split("//", 1)[0])
        if a == front:
            return True
    if "//" in a:
        front = _normalize_name(a.split("//", 1)[0])
        if front == b or front == _normalize_name(b.split("//", 1)[0]):
            return True
    return False


def _normalize_name(name: str) -> str:
    return " ".join(name.casefold().split())


def expected_face_count(card: dict[str, Any]) -> int:
    """How many face images one generation of this card produces per DPI —
    expand_faces' rule (one image per face carrying its own image_uris.png,
    else one parent image), without needing the faces to actually resolve.
    Never raises: a card with no usable image at all still answers 1,
    since this is a count for coverage math, not a fetch."""
    faces = card.get("card_faces") or []
    per_face = [
        face
        for face in faces
        if isinstance(face, dict) and (face.get("image_uris") or {}).get("png")
    ]
    return len(per_face) if per_face else 1


def printable_face_names(card: dict[str, Any]) -> list[str]:
    """The name of each face expected_face_count counts, in face order —
    the picker's flip label. Never raises, for the same reason."""
    faces = card.get("card_faces") or []
    per_face = [
        str(face.get("name") or card.get("name") or "")
        for face in faces
        if isinstance(face, dict) and (face.get("image_uris") or {}).get("png")
    ]
    return per_face if per_face else [str(card.get("name") or "")]


def image_version(png_url: str) -> str:
    """Scryfall's cache-busting suffix on an image URL (`...png?1706239968`
    -> "1706239968"), or "" when there is none. It changes whenever Scryfall
    replaces the scan, so it versions every cache of the image: the
    thumbnail cache, the Worker's R2 key and the grid's thumbnail URLs."""
    return urlsplit(png_url).query


def card_image_version(card: dict[str, Any]) -> str | None:
    """image_version of a card's first printable face — what the
    change-printing grid puts in its thumbnail URLs. None when the card
    has no image at all. Never raises."""
    faces = card.get("card_faces") or []
    for face in faces:
        if isinstance(face, dict):
            png = (face.get("image_uris") or {}).get("png")
            if png:
                return image_version(png)
    png = (card.get("image_uris") or {}).get("png")
    return image_version(png) if png else None


def expand_faces(card: dict[str, Any]) -> list[CardFaceImage]:
    """Expand a Scryfall card into one or more printable face images.

    DFC / transform / MDFC: one image per face that has image_uris.
    Split / flip / adventure: single parent image_uris (one file).
    """
    scryfall_id = card["id"]
    card_name = card["name"]
    set_code = card["set"]
    collector = str(card["collector_number"])
    image_status = card.get("image_status")
    lang = card.get("lang") or "en"
    printed_name = card_printed_name(card)
    flavor_name = card_flavor_name(card)

    faces = card.get("card_faces") or []
    per_face_images = [
        (i, face)
        for i, face in enumerate(faces)
        if isinstance(face, dict) and face.get("image_uris", {}).get("png")
    ]

    if per_face_images:
        total_faces = len(per_face_images)
        results: list[CardFaceImage] = []
        for i, face in per_face_images:
            results.append(
                CardFaceImage(
                    scryfall_id=scryfall_id,
                    card_name=card_name,
                    face_name=face.get("name", card_name),
                    set_code=set_code,
                    collector_number=collector,
                    png_url=face["image_uris"]["png"],
                    face_index=i,
                    image_status=image_status,
                    total_faces=total_faces,
                    lang=lang,
                    printed_name=printed_name,
                    flavor_name=flavor_name,
                )
            )
        return results

    image_uris = card.get("image_uris") or {}
    png = image_uris.get("png")
    if not png:
        raise ScryfallError(
            f"No PNG image for {card_name} ({set_code}/{collector})"
        )

    return [
        CardFaceImage(
            scryfall_id=scryfall_id,
            card_name=card_name,
            face_name=card_name,
            set_code=set_code,
            collector_number=collector,
            png_url=png,
            face_index=None,
            image_status=image_status,
            total_faces=1,
            lang=lang,
            printed_name=printed_name,
            flavor_name=flavor_name,
        )
    ]


def card_flavor_name(card: dict[str, Any]) -> str | None:
    """The name printed on a Universes Beyond card in place of its own
    ("Cloud Strife" on Najeela, the Blade-Blossom), or None. Card-level
    when Scryfall has it there; a DFC's per-face ones compose as
    "front // back", a face without one keeping its own name."""
    flavor = card.get("flavor_name")
    if flavor:
        return str(flavor)
    faces = [f for f in card.get("card_faces") or [] if isinstance(f, dict)]
    if not any(f.get("flavor_name") for f in faces):
        return None
    return " // ".join(str(f.get("flavor_name") or f.get("name") or "") for f in faces)


_WUBRG = "WUBRG"


def card_sort_data(card: dict[str, Any]) -> dict[str, Any] | None:
    """What the client's Type, Mana Value and Color sorts need from a card,
    read off its front face: {"type_line", "mana_value", "colors"}, or None
    when the card object has none of it (a corpus row pruned before these
    fields were kept).

    A double-faced card keeps them per face, so the front face's stand in
    for whatever is missing at the top level; a top-level "Front // Back"
    type line is cut to its front. `colors` is the color letters in WUBRG
    order, "" for a colorless card."""
    faces = [f for f in card.get("card_faces") or [] if isinstance(f, dict)]
    front = faces[0] if faces else {}

    def pick(key: str) -> Any:
        return card[key] if card.get(key) is not None else front.get(key)

    type_line = pick("type_line")
    cmc = pick("cmc")
    colors = pick("colors")
    if type_line is None and cmc is None and colors is None:
        return None
    letters = None
    if isinstance(colors, list):
        have = {str(c).upper() for c in colors}
        letters = "".join(c for c in _WUBRG if c in have)
    return {
        "type_line": str(type_line).split(" // ")[0].strip() if type_line else None,
        "mana_value": float(cmc) if isinstance(cmc, (int, float)) else None,
        "colors": letters,
    }


def card_printed_name(card: dict[str, Any]) -> str | None:
    """The card-level localized name of a non-English printing, or None.

    Single-faced foreign cards carry it at the top level; DFC foreign
    cards carry one per face instead, composed here as "front // back" to
    mirror how `name` composes its faces. Cards without localized names
    (i.e. English printings) yield None — card_name is already the
    printed name there. Shared by expand_faces and carddb._card_to_row so
    local corpus rows and live responses agree."""
    printed = card.get("printed_name")
    if printed:
        return str(printed)
    faces = card.get("card_faces") or []
    face_names = [
        face.get("printed_name")
        for face in faces
        if isinstance(face, dict)
    ]
    if face_names and all(face_names):
        return " // ".join(str(n) for n in face_names)
    return None


_download_session: requests.Session | None = None
_download_session_lock = threading.Lock()


def _shared_download_session() -> requests.Session:
    """Lazy module-wide session for image downloads: keep-alive to the
    image CDN saves a TCP+TLS handshake per card. Headers are set once at
    construction and never mutated afterwards, so the worker's main and
    prefetch threads can issue concurrent get()s safely (requests'
    per-session connection pool handles that)."""
    global _download_session
    with _download_session_lock:
        if _download_session is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": USER_AGENT})
            _download_session = sess
        return _download_session


def _worker_url(url: str) -> str | None:
    """The Worker URL serving the same image as a cards.scryfall.io `url`
    (same path, same ?version query), or None for any other host — the
    Worker only accepts Scryfall card-image paths, so rewriting anything
    else would just buy a 404."""
    parts = urlsplit(url)
    if parts.hostname != SCRYFALL_IMAGE_HOST:
        return None
    return urlunsplit(("https", WORKER_IMAGE_HOST, parts.path, parts.query, ""))


def _get_image(sess: requests.Session, url: str, timeout) -> bytes:
    started = time.monotonic()
    try:
        resp = sess.get(url, timeout=timeout)
    except requests.RequestException as exc:
        debuglog.http_failure(log, "GET", url, None, started, exc)
        raise
    if not resp.ok:
        debuglog.http_failure(log, "GET", url, resp.status_code, started, None)
        raise ScryfallError(
            f"Scryfall HTTP {resp.status_code} downloading {url}: {resp.text[:200]}"
        )
    return resp.content


def download_png(
    url: str,
    session: requests.Session | None = None,
    *,
    origin: str = DEFAULT_IMAGE_ORIGIN,
) -> bytes:
    """Fetch one card image (PNG or the JPEG thumbnail sizes alike) through
    `origin`. With "worker", a cards.scryfall.io URL goes to the Worker
    host first; any Worker failure (network error, timeout, non-2xx) is
    logged and retried once against Scryfall directly, so a Worker outage
    costs latency, never correctness."""
    if origin not in IMAGE_ORIGINS:
        raise ValueError(f"Unknown image origin {origin!r}; expected one of {IMAGE_ORIGINS}")
    if session is None:
        sess = _shared_download_session()
    else:
        sess = session
        # .update(), not .setdefault(): requests.Session() already
        # pre-populates headers with its own default User-Agent
        # (python-requests/X.Y.Z), which setdefault() would never override —
        # and Scryfall's CDN rejects that default UA with a 400. The Worker
        # needs it too: it 403s anything not proxy-scaler/*.
        sess.headers.update({"User-Agent": USER_AGENT})
    worker_url = _worker_url(url) if origin == "worker" else None
    if worker_url is not None:
        try:
            return _get_image(sess, worker_url, _WORKER_TIMEOUT_S)
        except (requests.RequestException, ScryfallError) as exc:
            print(
                f"image cache failed ({exc}); falling back to {SCRYFALL_IMAGE_HOST}",
                flush=True,
            )
    return _get_image(sess, url, 60)
