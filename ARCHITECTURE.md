# Architecture

Living document — re-read this before touching anything architecture-level,
and update it in the same change that shifts the architecture. Out of date
docs are worse than no docs; keep this current or delete the section.

This is the implementation-level reference: diagrams, endpoint/command
inventories, and data-flow detail. Hard-to-reverse architectural
decisions and their rationale live in [`docs/adr/`](./docs/adr/).

## Status

**Target architecture below has landed in code, unverified by a real
build.** The backend reshape, `project_store.rs`, and the frontend
rewiring are all done and match this document. Two things remain purely
because of sandbox limits, not design gaps: no Rust toolchain was
available to actually `cargo build`/`cargo tauri dev` this (read
project_store.rs carefully, or run a build, before trusting it blind),
and the manual end-to-end pass described under Verification in the plan
(offline project creation, resolve/generate against a real server,
Local↔Remote mid-session switch) hasn't been run for real. Check `git
log` if this document and the code ever disagree — the code wins.

## The core split

See [ADR-0001](./docs/adr/0001-split-project-and-generation-concerns.md)
for why the split happened and what it costs to reverse. The terms that
matter throughout this document:

- **Project** — a decklist workspace: its raw text, unresolved card list,
  and per-project preferences (model, DPI targets, tile size, PDF
  layout). Always lives on the machine running the desktop client, never
  on a generation server. A name is optional — see **Unnamed Project**.
- **Unnamed Project** — an ordinary `projects` row whose `name` is `''`.
  One concept, two states, not a second noun: it has a real id, a real
  `tag`, and its own persisted cards and settings. At most one exists at
  a time (`name TEXT NOT NULL UNIQUE` does the enforcing), and it is
  hidden from the picker by `WHERE name <> ''`. Naming it *is* saving it.
  See [ADR-0002](./docs/adr/0002-projects-are-optional-and-promotion-preserves-project-tag.md).
- **Generation server** — the Python FastAPI + worker pair that resolves
  cards against Scryfall, downloads, upscales, and assembles PDFs. Has no
  concept of a "project."
- **Card corpus** — the generation server's locally-imported copy of
  Scryfall's bulk card data (`scryfall_cards.db`, owned by
  `proxy_scaler/carddb.py`), imported on demand from the sidebar's Card
  database panel. Powers the change-printing picker (variants share an
  `oracle_id`) and makes resolution local-first. Per-server, disposable,
  and optional — every reader tolerates its absence. See
  [ADR-0003](./docs/adr/0003-local-scryfall-corpus-in-separate-sqlite-file.md).
- **Image origin** — where the generation server fetches a card image
  from: `worker` (the default — the Proxy Scaler image cache below,
  retried once against `cards.scryfall.io` on any failure) or `scryfall`
  (direct only; the Worker is never contacted). Chosen by the client's App
  Settings toggle and carried per request: `image_origin` on the
  Generate-family bodies (persisted on the task row, db migration 011) and
  `via` on thumbnail URLs, so in Remote mode it is the user's choice, not
  the server operator's. The CLI uses `worker` unless given
  `--direct-scryfall`. Only image fetches take an origin; `api.scryfall.com`
  and the bulk-data download stay direct. Implemented once, in
  `scryfall.download_png`.
- **Image cache (Worker)** — the Cloudflare Worker + R2 bucket at
  `img.proxy-scaler.com` (`workers/image-cache/`) that the `worker` origin
  goes through: accepts only Scryfall card-image paths, 403s non-
  `proxy-scaler/*` User-Agents, refetches a stored image once it is older
  than `CACHE_TTL_DAYS` and serves the stale copy if that fails. Its host
  is a constant (`scryfall.WORKER_IMAGE_HOST`), not a setting. See
  [ADR-0005](./docs/adr/0005-image-fetches-via-cloudflare-worker-cache.md).
- **`project_tag`** — an opaque string minted when a Project row is
  created, attached to every generation request, used purely to
  scope/filter that project's tasks and images. Deliberately *not* a
  foreign key; the generation side has no projects table to point at.
  One tag per row, for that row's whole life: **naming an Unnamed
  Project is an `UPDATE` that never touches `tag`**, so images generated
  before the name stay attached. A tag ends when its row is deleted —
  by `delete_project` or `clear_all_projects`, named or not, and by New
  or discard from an Unnamed Project — and the next write path to need a
  row (a decklist import *or* a settings change) lazily creates one with
  a fresh tag. So a tag is minted per row, not once per named project:
  over a session a user can mint, discard, and mint again several times.

`generation_tasks.project_id` was already nullable and never joined
before the split — the split just makes that looseness the *only*
relationship, instead of an accident of a shared database.

## Process diagram

```
┌─────────────────────────────────────────────────────────┐
│ Tauri desktop app (single process)                       │
│                                                            │
│  ┌──────────────────────┐        ┌─────────────────────┐ │
│  │ Rust: project store    │        │ React UI             │ │
│  │ (project_store.rs)     │◄──────►│                       │ │
│  │                        │ invoke │ Project CRUD/decklist │ │
│  │ rusqlite, own SQLite   │        │ editing → invoke()    │ │
│  │ file in app data dir.  │        │                       │ │
│  │ No network calls.      │        │ Generation/status/    │ │
│  │ No separate process.   │        │ images/PDF → fetch()  │ │
│  └──────────────────────┘        └───────────┬──────────┘ │
└──────────────────────────────────────────────┼────────────┘
                                                 │ HTTP, project_tag-scoped
                                                 ▼
                          ┌───────────────────────────────────────┐
                          │ Generation server (Local sidecar OR    │
                          │ Remote — user's Local/Remote toggle)   │
                          │                                        │
                          │ Python FastAPI + worker (unchanged     │
                          │ supervisor.py lifecycle). Owns:        │
                          │  - Scryfall resolution (local card     │
                          │    corpus first, live API fallback)    │
                          │  - the card corpus (scryfall_cards.db, │
                          │    bulk-imported on demand)            │
                          │  - download + upscale pipeline         │
                          │  - generation_tasks queue               │
                          │  - generated_images registry +         │
                          │    project_gallery_memberships         │
                          │  - PDF assembly                        │
                          │ No concept of "projects."               │
                          └───────────────────────────────────────┘
```

The generation server itself can be: the embedded sidecar this app
spawns (`desktop/src-tauri/src/main.rs::start_local_server`), a
standalone status-window app on another Windows/macOS machine
(`desktop/server-app/`), or a headless Linux service installed from the
`.deb` (`packaging/`). All three run the exact same
`proxy_scaler.supervisor`/`proxy_scaler.api` code — only how it's
launched and reached differs. See `desktop/README.md` and root
`README.md`'s "Server" section for the operational side of each.

## Why this split doesn't require rewriting core logic

Recorded here because it's not obvious from the code alone, and it's the
reason this migration is a reshape rather than a rewrite:

- **No SQL join ever spanned project data and generation data**, even
  before the split. The only real joins in the old combined `db.py` were
  project-internal (`project_gallery_items`↔`project_cards`).
  `generation_tasks` was always queried standalone by a plain
  `project_id` filter.
- **`generation_tasks` rows were already fully denormalized at enqueue
  time** — the worker never needed a live lookup into project data to do
  its job. Every field it needs (`scryfall_id`, face info, `png_url`,
  `dpi`, `model`, output paths) is already on the row.
- **The identity-matching/status-merge logic** (`card_identity`,
  `build_rows`, `group_by_card`, `status_for_pairs` — formerly
  `proxy_scaler/services/decklist.py`, now `desktop/frontend/src/mergeCardStatus.ts`)
  already operated on two independently-fetched in-memory lists, merged
  via plain string keys built from `scryfall_id`/`set_code`/
  `collector_number`/`face_index`/`dpi`/`model` — never a database join.
  It ported to TypeScript unchanged in shape.
- **The gallery table already redundantly stored every identity field**
  on each row. Its only real dependency on `project_cards` was the
  `card_id` foreign key, which became a plain `project_tag TEXT` column
  — a small, mechanical schema change. (Migration 6 later reshaped that
  table again into the global `generated_images` registry — one row per
  physically distinct image, `scryfall_id` always real — plus a
  `project_gallery_memberships` relation saying which projects show
  which images. The registry is the authoritative "does this image
  exist" answer: query paths never stat the filesystem; only the
  explicit adopt/prune reconcile does. See
  `docs/adr/0004-generated-image-registry.md`.)

This transition is now formally tracked as migration 1 in `db.py`'s
versioned schema-migration system (`_MIGRATIONS`, applied via
`PRAGMA user_version`) rather than untracked ad hoc shape-detection —
see the module docstring in `proxy_scaler/db.py` for how later schema
changes are meant to build on it non-destructively.

## The resolve → generate flow

Project management makes zero external network calls — all Scryfall
traffic lives on the generation side (as does all MPC Fill catalog and
Google Drive traffic: ADRs 0006, 0007; no user's machine calls
mpcfill.com itself), collapsed into one step instead of
the old architecture's two separate resolutions (once at decklist import,
again at generate time):

1. **Import is resolve-gated**: the Import Cards button is disabled while
   the generation server is unreachable, and only successfully matched
   cards enter the list. The frontend parses the pasted text via the Rust
   `parse_decklist` command (a direct Rust port of the old
   `proxy_scaler/decklist.py` — quantity + name + optional set/collector,
   or a set-less trailing collector number like `1 Sol Ring 263`, kept as
   a hint since some deck managers can't export more for non-English
   cards), resolves the entries through `POST /api/resolve`, and persists
   the successes — fully pinned rows (`scryfall_id`, canonical name,
   `printed_name` for non-English printings, set/collector/lang) — via
   `import_resolved_cards` in one transaction. Failed lines are listed
   with their errors, stay in the textarea for fixing, and are **not**
   added. If there is no project yet, the first successful import creates
   the Unnamed Project. `name`/`set_code`/`collector_number`/`lang`/
   `printed_name` stay denormalized on the row so decklists render fully
   offline; rows show `printed_name` when set, with the English name as
   the tooltip.
2. **Language modes** (the controls beside the Import Cards button): the
   language dropdown (full Scryfall list from `GET /api/cards/languages`,
   default `en`) is **strictly literal** — the resolved object's `lang`
   must equal the selection (`ResolveIn.strict_lang`), else that line
   errors. The "All Languages" checkbox disables the dropdown and matches
   best-effort across languages (a German-typed name fuzzy-matches its
   German printing; an English line lands on the English one). Cards
   imported before this flow existed are re-resolved on project load,
   best-effort and non-strict, purely to backfill their pins.
3. Server-side resolution is **local-first** (`card_lookup.CardResolver`,
   used by both `/api/resolve` and `/api/generate`): pinned `scryfall_id`
   → set+collector in the entry's preferred language (English fallback,
   or exactly the demanded language under strict_lang)
   → name + collector-number hint for set-less lines (matched against the
   name's printings — English or printed names — in any set; a hint that
   matches nothing degrades to the name-only path with a warning) →
   exact name (English or printed), all against the card corpus; only
   misses (cards newer than the last import, fuzzy names) and image
   downloads touch the live Scryfall API — where Scryfall's fuzzy lookup
   also matches localized printed names and returns the foreign printing.
   No corpus imported → everything falls through live, exactly the
   pre-corpus behavior (a set-less hint resolves as name-only there, with
   a warning that the number went unused).
4. **Changing a printing**: the card row's set/collector button
   (`PrintingPicker.tsx`) opens a modal grid of card images, one tile per
   printing from `GET /api/cards/variants` (every printing sharing the
   card's `oracle_id`, from the corpus, newest first). Above the grid,
   right-aligned: multi-selects of the card's languages and of its set
   codes, a sort (newest/oldest/by set) and "Show Digital". The language
   filter starts on "<language> + Exclusives", the way Scryfall lists
   prints: the card's language — or, when the card is currently an
   exclusive itself (no English version of its printing), the Project's
   import language, following the import dropdown — plus every
   printing (set + collector number) with no version in that language or
   English — language-only printings like a Japanese Spotlight promo or the
   Quenya/Dwarvish Collector Booster versions. Ticking languages or "All
   Languages" replaces it. The grid flips double-faced tiles and marks
   already-generated printings. Each tile is a lazily loaded `<img>` of
   `GET /api/cards/{id}/thumb?face=&via=&v=`: the generation server derives
   Scryfall's `normal` JPEG URL from the corpus's stored png URL, fetches
   it through the image origin, and caches it under `imgcache/thumbs/`
   keyed by id, face and Scryfall's version suffix (`thumbs.py`), so a
   printing seen once loads instantly and offline. The variants response
   carries that version (`image_version`) and the grid puts it in the URL
   as `v`, so each URL names exactly one image and is cached `immutable`;
   a scan Scryfall replaces arrives as a new version, hence a new URL.
   Clicking a tile (or arrowing to it) selects it into the preview —
   the modal's full-height left column, the card on a blurred wash of its own art with its details on a
   gradient scrim — showing the full-size PNG Generate would download,
   `GET /api/cards/{id}/original` — fetched through the image origin into
   the **originals cache** (`imgcache/originals/`, via
   `pipeline.ensure_cached_original`, the same path the worker's prefetch
   takes). **A preview is that printing's download**: a later Generate
   reuses the cached original and Download skips it. The preview also
   records the original in the `generated_images` registry — registry
   only, no project membership, so printings nobody picks never clutter a
   gallery — and closing the picker re-runs the deck's adopt pass, which
   joins it to the projects holding that printing (the "300 · Original"
   badge). The pane lists every variant already generated for the
   printing (`/api/gallery/status` with no model filter). Thumbnails load
   through an IntersectionObserver rooted on the grid's scroll container,
   not `loading="lazy"`, which WebKit ignored there. The pane's button, a
   double-click or Enter picks. A tile whose image
   fails becomes a card-shaped placeholder that still picks; a server
   older than the endpoint (`THUMBNAILS_MIN_SERVER_VERSION` in
   `config.ts`) gets text-only tiles and no thumbnail requests. **"The
   client never calls Scryfall" still holds**: thumbnails come through
   the generation server. A pick writes the new `scryfall_id` + display
   fields through `set_card_printing` and downloads nothing until
   Generate. The card's identity string changes, so the adopt effect
   re-buckets its gallery badges automatically.
5. On **Generate**, the frontend sends the project's card list (each
   entry carrying its pinned `scryfall_id` + `lang`) plus the project's
   `project_tag` to `POST /api/generate`. The generation server resolves
   (local-first), downloads, and upscales each face as one pipeline per
   task — not three separate round trips.
6. Status polling (`GET /api/tasks?project_tag=...`) and generated images
   (`GET /api/gallery/{id}/...`) are scoped by that same tag. The
   frontend merges this generation-side data with its own local project
   card list client-side, using `mergeCardStatus.ts`.

Printing language is part of identity end-to-end — an exact printing is
`set/collector/lang` (absent lang normalizes to `en`) everywhere identity
is compared: import dedup (project_store.rs), status-badge bucketing
(mergeCardStatus.ts), gallery adoption and scan matching (db.py), and PDF
quantity matching (pipeline.face_group_key / pdf_layout.match_quantities)
— so the Italian and English Sol Ring of one set/collector are two cards
with independent images. Additionally, `lang` rides on tasks
and gallery rows (db migration 5), and non-English printings carry a lang
segment in output filenames (`Name-SET-COLLECTOR-ja-...png`) so two
languages of one printing never collide on disk. English filenames keep
the exact pre-language shape on purpose — nothing regenerates on upgrade.

## Endpoint / command inventory

### Rust (Tauri commands — `desktop/src-tauri/src/project_store.rs`)

All project management. Local-only, no network, callable regardless of
generation-server state.

| Command | Purpose |
|---|---|
| `get_or_create_unnamed_project` | The Unnamed Project's summary (id + tag), creating the row on first call. Called from the write paths — never from `open_db`, which runs on every command and must not write |
| `create_project` | New **named** project (name, empty decklist, default settings). Still rejects an empty name: it always INSERTs, so an Unnamed Project reaching it would mint a second tag |
| `discard_unnamed_project` | Delete the Unnamed Project row if one exists, returning its tag (never creating one). What **New from a named Project** uses: detaching alone isn't a blank slate, since `get_or_create` would otherwise hand a pre-existing Unnamed row — cards, tag and all — to the "new" project at its first write |
| `list_projects` | Summaries for the project picker. `WHERE name <> ''` — the Unnamed Project is deliberately absent. Any future query that lists or counts projects needs the same clause; nothing in the schema enforces it |
| `get_project` | Full record: name, decklist text, unresolved card list, settings. By id, so the Unnamed Project loads like any other |
| `update_project` | Write name + settings. Also the **promotion** path: naming an Unnamed Project is an `UPDATE ... SET name = ?` that never touches `tag`. Accepts `''` (the row must be writable before it is named) but never *un-names* — a blank name leaves the stored one alone, and the UNIQUE constraint is the collision check |
| `delete_project` | Delete one project (cascades to its cards). Also the whole of "discard": deleting the Unnamed Project row is what New/discard does |
| `clear_all_projects` | Delete everything, confirm-gated. Bare `DELETE FROM projects` — takes the Unnamed Project with it |
| `import_decklist_text` | Legacy insert-first import (parsed, unresolved rows). The UI now uses the resolve-gated pair below; this stays for scripted/test use |
| `parse_decklist` | Parse only, no DB writes — the first half of the resolve-gated import |
| `import_resolved_cards` | The second half: insert already-resolved (fully pinned) cards in one transaction, de-duped at every identity tier (set/collector, name+collector, English and printed names); also mirrors the pasted text onto the row |
| `remove_card` | Drop one parsed line from a project |
| `set_card_quantity` | Set a card's copy count (clamped to ≥ 1 — removal is `remove_card`'s job) |
| `set_card_printing` | Change one card to a different printing: pins `scryfall_id` and refreshes the display cache (name/set/collector/lang/rarity). The user-chosen twin of a resolution |
| `set_cards_resolution` | Batched persist of post-import resolve results — one transaction for the whole decklist (see the resolve → generate flow, step 2) |
| `set_card_rarities` | Backfills `rarity` (which colors set symbols) for a project's cards stored without one, keyed by `scryfall_id` from `/api/cards/rarities`. New pins carry rarity already, so this only runs once per older row |
| `set_card_sort_data` | The same backfill for what the Type, Mana Value and Color sorts read: `type_line`, `mana_value` and `colors` (WUBRG letters, `''` for colorless) off the printing's front face, keyed by `scryfall_id`. Filled from `/api/cards/rarities` (`sort_data`) and from a decklist import's resolve |
| `get_last_project_id` / `set_last_project_id` | Auto-load-on-launch support (`app_settings`) |
| `get_quit_prompt_suppressed` / `set_quit_prompt_suppressed` | The quit prompt's "Don't ask again" (`app_settings`, alongside `last_project_id` and `recent_remote_hosts`). Absent means "still offer" |
| `list_recent_hosts` / `add_recent_host` / `remove_recent_host` | Remembered Remote address+port pairs for the connection screens (`app_settings`) |
| `get_update_skipped_version` / `set_update_skipped_version` | The update prompt's "Skip this version" (`app_settings`) — suppresses exactly one release; the next one supersedes the skip by not matching it |
| `get_update_check_enabled` / `set_update_check_enabled` | App Settings' "Check For Updates At Launch" (`app_settings`, default on) — the boot check is an unauthenticated request to the release host, so it gets an off switch |
| `get_disabled_plugins` / `set_disabled_plugins` | The export plugins (GET /api/plugins `id`s) the PDF or ZIP tab switches off, per `target` (`app_settings`, a JSON id list; key and validation in `export_plugins.rs`). App-wide, not project data: a colour correction belongs to the printer. Sent as `disabled_plugins` on that tab's export requests |
| `get_image_cache_enabled` / `set_image_cache_enabled` | App Settings' "Use Proxy Scaler Image Cache" (`app_settings`, default on) — the client's **image origin**, sent on every Generate-family request and thumbnail URL (`imageOrigin.ts`) |
| `get_settings_presets` / `set_settings_presets` | The Decklist, PDF and ZIP tabs' named settings presets and each tab's default for new projects (`app_settings` keys `decklist_presets` / `pdf_presets` / `zip_presets`, one opaque JSON blob per tab owned by `settingsPresets.ts`). `kind` is `"decklist"`, `"pdf"` or `"zip"`; the kinds never mix |
| `get_settings_backup` / `delete_settings_backup` | The copy of `projects.db` taken before project settings moved into one JSON column ([ADR-0013](./docs/adr/0013-project-settings-in-one-json-column.md)): its path and size while the file exists, and deleting it from App Settings |
| `get_deck_view_mode` / `set_deck_view_mode` | The Decklist tab's card view, `"row"` or `"grid"` (`app_settings`, default rows) — how the deck is *read*, not what prints, so it is a user habit rather than a project setting (`deckViewMode.ts`, `components/DeckGrid.tsx`) |

The update mechanism itself lives in `desktop/src-tauri/src/update.rs`
(`check_for_update` / `download_update` / `launch_installer`, driven by
`components/UpdatePrompt.tsx` on boot): the manifest at
`https://dl.proxy-scaler.com/latest.json` (built and minisign-signed by
`packaging/generate-manifest.py`, see `docs/releasing.md`) is fetched in
Rust — CORS-exempt, so the host needs no CORS setup — **verified against
the public key compiled into the app** (the manifest names each
installer's URL *and* sha256, so the manifest is the trust anchor; a bad
or missing signature reads as "no update"), compared against
`CARGO_PKG_VERSION`, and matched to this build via platform + arch + the
`gpu-variant` marker the Makefile bakes into the frozen sidecar. The
chosen artifact's URL/destination/hash stay in Rust-managed state
(`PendingUpdate`) — the webview triggers `download_update` and
`launch_installer` but never supplies their parameters. The download
streams to the Downloads directory (https-only, size-capped, hashed off
the wire); `launch_installer` re-verifies size + sha256 before handing
the file to the OS installer and exiting. Linux (tarball/.deb) and dev
builds get a download-page link instead.

Settings reach SQLite by **write-through on change**, not by an explicit
Save — the shipped UI has no Save button. That covers the Unnamed
Project and named Projects alike, and it is what makes "nothing is
unsaved" literally true. The quit prompt (`components/QuitPrompt.tsx`,
driven by `main.rs`'s `CloseRequested` handler) therefore offers naming,
not saving; **macOS Cmd+Q and menu Quit fire no close event at all and
skip it deliberately** — see ADR-0002. Its two transport commands
(`quit_prompt_listening` / `answer_quit_prompt`) live in `main.rs`, not
here: they carry the modal's answer back to the close handler and touch
no project data.

Project settings that live here: `model`, `dpi_targets`, `skip_existing`,
`tile_size` — genuine per-project preferences. All of a project's settings
are stored together as JSON in `projects.settings`, with `back_image_id`
in a column of its own; see
[ADR-0013](./docs/adr/0013-project-settings-in-one-json-column.md). Deliberately **not**
here: `output_dir`/`cache_dir`/`weights_dir`. Those are filesystem paths
meaningful only on whichever machine is generating — a path valid on
your Mac is meaningless against a Remote Linux host — and they aren't
user-configurable at all: the client always sends the fixed relative
names in `DecklistPage.tsx`'s `DEFAULT_GEN_PATHS` (`output` /
`imgcache` / `weights`), the server resolves them against its own cwd
and reports the result via `GET /api/paths`, and the sidebar shows them
read-only with an open-in-file-manager action (local server, `main.rs`'s
`open_directory`) or a terminal window ssh'd into the server and cd'd to
the directory (remote server, `main.rs`'s `open_remote_terminal` —
deliberately not an `sftp://` URL handed to the OS, whose scheme handler
is a lottery: VLC commonly claims it on Linux).

Export plugins follow the same local/remote split. The server reports its
plugins folder in `GET /api/plugins` but has no way to receive a plugin,
since it has no authentication and a plugin is arbitrary code. With a
server on this machine (Local mode, or a loopback "remote"), the client
installs one itself: `main.rs`'s `pick_plugin_file` opens the file dialog,
and `install_plugin` copies the file into that folder through
`export_plugins.rs`. The copy goes to a dot-named temp file first and is
then renamed, so a reload never imports half a file. An existing name is
replaced only on a second call with `overwrite`. For a server elsewhere,
the Plugins section offers only Open folder (an SSH terminal) and Reload.

**Back Library** (`desktop/src-tauri/src/back_images.rs`):
`list_back_images`, `add_back_image`, `set_back_image_label`,
`set_back_image_includes_bleed`, `count_projects_using_back_image`,
`delete_back_image`, `back_image_thumbnail`, `get_default_back_image_id`,
`set_default_back_image_id`, `sync_back_image`, `back_image_usage`. App-global
rather than per-project; a project holds a nullable `back_image_id` pointing
into it, copied once from the app default at creation and never live-followed.
See the module comment in `proxy_scaler/backs.py`. Backs are upscaled only from
the Backs tab (`/api/library/upscale`), never by a project's Generate.

**Per-card backs** (`project_cards.back_mode` + `back_image_id`,
`set_card_back`, `reset_project_card_backs`): a card may override the
project's universal back with `blank` (nothing on its Reverse) or `image`
(another library back); `inherit`/NULL follows the project. The frontend
sends each entry's `back_mode`/`back_hash` plus a `back_images` manifest
(every hash the request may use, with its bleed declaration) on PDF/ZIP
requests; the server resolves a Reverse as transform face > the card's own
mode > `reverse_fill` + the universal `back_image_hash`
(`pdf_layout.resolve_reverse`). A paired double-faced card therefore ignores
its per-card choice. Deleting a back resets cards that chose it to
`inherit` (a project, by contrast, is left back-less). UI:
`components/CardBackPicker.tsx`, the swatch column on each Decklist row
(for a Scryfall card it opens the art picker on its Back, see below; a
Custom Image card keeps the swatch's own modal);
`cardBacks.ts` syncs every referenced back to the connected server. The ZIP
tab carries its own `export_reverse_fill` / `export_back_faces_as_reverse`
(sent as `ExportZipIn.reverse_fill` / `back_faces_as_reverse`) so a ZIP
follows the same rules as the PDF; a Reverse that resolves to blank ships
as a generated plain white card in the TCGPlaytest format and as no
`BACK/` file in the plain one.

**Back Cards** (`back_mode = 'card'` + `project_cards.back_card`,
`set_card_back_card`; [ADR-0011](./docs/adr/0011-a-back-card-gives-the-reverse-its-own-identity.md)):
a card's Reverse can instead carry one face of a different Scryfall card,
usually a token. It is chosen in the art picker, which treats both sides
of a card alike (`components/PickerSides.tsx` in `PrintingGridModal`): a
Front | Back toggle over the preview, the sources Scryfall | MPC Fill |
Custom | Backs, and a card search in the head whose pick puts that card on
the side being viewed (on the Front it replaces the card; on the Back it is
the Back Card, whose printings the grid then lists). Every choice, the
Reverse included, is staged in the deck walk (`StagedChanges.back`) and
applied on Confirm. It is sent as `DeckEntryIn.back_card` and keeps its own identity end to end:
Generate/Download fetch its face under its own name
(`generation._override_printings`), `match_quantities` attaches its chosen
image to the front's units as `PrintUnit.back_face` without adding a unit
or a quantity, and `build_print_slots` puts it in `PrintSlot.reverse`,
where it wins over a transform side. On a double-faced card the Back Card
replaces the card's own back face, which then leaves the print whether or
not faces are paired, and loses its Grid tile (its placements are kept).
A Back Card can be given art of its own, MPC Fill art or a Custom Image
(`project_cards.back_art`, in the face art format; `set_card_back_art` /
`set_card_back_art_pending`): it stays the same card by name, the image is
not a Back Library entry, and it syncs, registers and upscales like face
art (`BackCardIn.custom_hash`; `art_pending` while MPC Fill art is chosen
but not downloaded, when the Reverse prints nothing rather than the
Scryfall face). A Back Card with no image is reported
missing by its own name and never falls back to a Back Image. Imports
never merge into a row that has one: the back is part of a card's identity.
A Back Card follows the transform-side setting
([ADR-0012](./docs/adr/0012-a-back-card-follows-the-transform-side-setting.md)):
with back printing on and pairing off, `build_print_slots(promote_back_cards=True)`
emits it as a slot of its own after its front, both taking the project's
back, ordered by the entry's face-1 `face_order` items; the Grid draws it
as the card's transform tile. The ZIP export does the same wherever it
ships a transform side as its own card.

### HTTP (generation server — `proxy_scaler/api/`)

No "projects" router. Every request is scoped by an opaque `project_tag`
string, not a database relationship.

| Method + path | Purpose |
|---|---|
| `POST /api/resolve` | Resolve raw entries (card corpus first, live Scryfall fallback); no writes on the generation side. The client persists the returned `scryfall_id`s into its own `project_cards` (resolve → generate flow, step 2) |
| `POST /api/generate` | Resolve (if needed) + enqueue download+upscale per face. `image_origin` (`worker` default \| `scryfall`) rides on each task row, as it does on `/generate/downloads` and the gallery regenerate/refetch routes |
| `GET /api/tasks?project_tag=` | List tasks for a project |
| `GET /api/tasks/{id}` | Single task status |
| `POST /api/tasks/{id}/cancel` | Cancel a queued/running task |
| `GET /api/worker/status` | Is the background worker alive, and is it held (see `/api/worker/release`) |
| `POST /api/worker/release` | Release a worker started held. The desktop app spawns its embedded server with `--hold-worker` so tasks left over from the last session don't start processing at launch; the client asks the user to resume or cancel them (ResumeTasksPrompt), then releases. `POST /api/tasks/cancel-all?include_running=true` is allowed only while held — a held worker has claimed nothing, so `running` rows are provable orphans. Headless/standalone/remote servers never hold |
| `GET /api/gallery?project_tag=` | List generated images for a project |
| `POST /api/gallery/status` | Registry-wide "what's generated" for a batch of scryfall_ids: with `model` + `dpis`, the `(dpi, model, face_index)` triples at that model (the printing grid's ✓); with neither, every generated variant (the preview pane's badges). No filesystem stats |
| `POST /api/gallery/adopt` | Register already-existing images for matching cards into this `project_tag`'s gallery: other projects' rows plus an `output_dir` filename scan for row-less files — called on import/load so already-generated cards show without a Generate request |
| `GET /api/gallery/{id}/original` \| `/full` | Serve image bytes |
| `POST /api/pdf` | Assemble a PDF from `project_tag` + layout + card list **with quantities** (quantity is project data the generation server has no other way to know) |
| `POST /api/pdf/cut-file` | The SVG cut file for a sheet: every grid cell's rounded trim box — when a cutter is selected, in the cutter's own orientation (`pdf_layout.cutter_frame`), for import into Silhouette Studio. Never the registration marks: Studio scans the marks it draws from its own Page Setup, and every shape in an imported SVG is a cut path. With no cutter it is the trim boxes alone in the page frame (the mat-aligned Cricut route). Same `PdfLayoutIn` body as the preview but pure geometry — reads no gallery, needs no generated images — except under `corner_radius: "alpha_cards"` with an Alpha (`lea`) printing in the decklist: then it lays the deck out as the PDF would and returns a ZIP of one SVG per page (`<deck>-cut-page-NN.svg`), each cell rounded to its own card's corner (`pdf_layout.cell_corner_radii`). The decklist, not the match, decides ZIP vs SVG, so the client can name the file before the save dialog |
| `POST /api/export/zip` | Stream a ZIP of the project's generated images, built from the same matching pipeline as the PDF. Two formats: `default` (each unique matched face once under `FRONT/`, plus the Selected Back — if synced — as the single `BACK/` entry) and `tcgplaytest` (the vendor's paired layout: one `FRONT/NNN` + `BACK/NNN` file pair per physical copy, quantities expanded, counts equal). Two output options: `image_format` (`png` = the stored files byte-for-byte, no resize, no bleed; `jpg` = every image re-encoded, corners flattened) and `with_bleed` + `bleed_mm` (edge-extend a bleed border at each image's native DPI, the PDF's `add_bleed` — what MakePlayingCards.com expects; `back_image_includes_bleed` cover-fits a pre-bled back instead). Synchronous; the desktop client uses the job routes below instead, since anything but the verbatim path is a ~1s-per-image render |
| `POST /api/export/zip/jobs` | Start a background export (same `ExportZipIn`, validation still 400s here); `202` with `job_id` + `total` unique images. `409` while any render job — PDF or ZIP — is in flight. Same `pdf_jobs` registry as the PDF jobs, holding the finished archive as a temp file rather than bytes |
| `GET /api/export/zip/jobs/{id}` \| `POST …/cancel` \| `GET …/result` | Poll `(status, completed, total)`; request a cancel (noticed at the next per-image callback, the half-built archive deleted); stream the finished ZIP from a plain GET, evicting the job and unlinking the file after the last byte |
| `POST /api/export/zip/preview` | The numbers behind the ZIP tab: both formats' file counts, `missing` / `missing_at_dpi` (same semantics as the PDF preview), and how many tcgplaytest backs would need the Selected Back |
| `GET /api/models` | Enumerate upscale models with their runtime (`backend`: `torch` \| `ncnn` \| `onnx`), the dropdown header they sit under (`group`), the badge text (`short_label`), and every model's GPU VRAM tiers (`tile_presets`, whose `tile` the client writes into the existing `tile_size` setting) |
| `GET /api/paths` | Absolute resolved output/cache/weights dirs on the generation machine (fixed relative names resolved against the server's cwd) |
| `GET /api/plugins` | The export plugins this server runs (`proxy_scaler/plugins.py`): stable `id` (file name without `.py`), name, source file, hooks, plus every plugin that failed to load and why, and the plugins folder. A PDF or ZIP request's `disabled_plugins` (ids) switches plugins off for that one export. Read-only — plugins are files put in the data directory's `plugins/` on the generation machine, never sent over the API |
| `POST /api/plugins/reload` | Re-scan and re-import the plugins directory, so an edited script applies without a restart. An export already running keeps the registry it started with |
| `POST /api/generated-data/clear` | Wipe output/cache dirs on the generation machine. Back Images are **not** touched: they live in `backs/`, a sibling of both, so the exemption is a property of where the files are rather than a condition anyone has to remember |
| `POST /api/tags/{project_tag}/discard` | Forget a thrown-away session (Back Images are exempt — the library is app-global, so a discarded tag has no claim on them): cancel that tag's pending tasks + drop its generation records. Deletes **no** files — output filenames carry no tag, so the images are shared with every other Project |
| `GET /api/cards/status` | Card corpus status: what's imported locally (dataset, updated_at, count) and whether an import is running. Purely local — a file-existence + schema check and a meta read, **no network** — because the client polls this on its launch path; the live catalog fetch it used to bundle in now happens only inside an import job |
| `POST /api/cards/import` | Start a bulk import job (`{dataset: "default_cards" \| "all_cards"}`, 202 + job id; 409 while one runs). Background thread + in-memory registry (`card_jobs.py`), same polling idiom as the PDF render jobs |
| `GET /api/cards/import/{job_id}` | Import job progress: phase (checking/downloading/importing/finalizing), bytes, rows |
| `POST /api/cards/import/{job_id}/cancel` | Ask a running import to stop at its next chunk/batch boundary |
| `DELETE /api/cards/database` | Remove the imported corpus (file + WAL/SHM); 409 while an import job is running. The sidebar panel's "Delete card database" |
| `GET /api/cards/languages` | The full Scryfall language list (English first) — the import-language dropdown's options, independent of what corpus is imported: the dropdown is a request, resolution answers from corpus or live API |
| `GET /api/cards/variants` | Every printing of one card (shared `oracle_id`), anchored by scryfall_id / set+collector / name — the change-printing grid's contents, with `face_count`, `face_names` and `image_version` (Scryfall's image version, for the thumbnail URL) per printing. Corpus-only by design: 404s with an "import first" hint rather than falling back live |
| `GET /api/cards/{scryfall_id}/original` | One face (`face` 0\|1) of one printing at full size — the exact PNG Generate downloads, for the grid's preview pane. Served from the originals cache (`imgcache/originals/`, keyed by id + Scryfall face index, unversioned) or downloaded, cleaned and saved there through `via` first, so a previewed printing is never downloaded again by Generate/Download. Registers the original in the registry (once, no project membership) for adoption to pick up. `no-cache` (Re-Fetch overwrites in place); same 404/502 rules as `/thumb` |
| `GET /api/cards/{scryfall_id}/thumb` | One face (`face` 0\|1) of one printing as Scryfall's `normal` JPEG — a grid tile. Disk-cached under `imgcache/thumbs/` by id + face + version suffix (a hit makes no network call), else fetched through `via` (`worker` default \| `scryfall`). 404 for an unknown id or a missing face, the variants hint with no corpus, 502 when the image can't be fetched from anywhere. `Cache-Control` follows `v`: `immutable` when it names the current version, `no-cache` when it names one the corpus no longer has (a list from before a re-import), a one-day `max-age` when absent (older clients) |
| `GET /api/health` | Supervisor readiness probe |
| `POST /api/backs/{hash}` | Sync one Back Image's bytes to this server (raw body, not multipart — one file, no other fields, and a `Form`/`File` route would need `python-multipart`, whose absence would stop the server booting at all). Idempotent, and the hash is verified against the bytes: a content-addressed store that accepts mismatched bytes lies about every later lookup |
| `GET /api/backs/{hash}` | Does this server hold those bytes, and how sharp are they. The client calls it before every sync so an unchanged back costs one small GET rather than a multi-MB POST. Upscaling a back is a Backs-tab action (`POST /api/library/upscale`), never part of a project's Generate |
| `DELETE /api/backs/{hash}` | Remove a Back Image from this server entirely. The client's library copy is canonical and untouched |
| `POST /api/backs/{hash}/fetch` \| `POST /api/customs/{hash}/fetch` | Fill this server's copy of an MPC Fill library image by downloading it from Google Drive itself (`{drive_id}`, plus `bleed_mm` for customs), so a server the user switches to doesn't need the bytes uploaded. Already present → no download; the Drive file no longer hashing to `{hash}` → 409; Google refusing → 502. The client's sync falls back to the byte upload on any failure (an older server's 404 included) |
| `GET /api/mpcfill/search` | Search MPC Fill art (`q`, or `scryfall_id` + `face` to search that face's name, as a TOKEN when the corpus says so; `type`, `lang`, `fuzzy`, `nsfw`, `min_dpi`). A CARDBACK search with no query lists every back. Ordered drive ids plus the first 60 hydrated. Answered from the downloaded MPC Fill catalog (`art_sources`, `mpc_catalog.py`, ADR 0007), never mpcfill.com; 409 until a catalog is downloaded |
| `POST /api/mpcfill/best` | MPC Fill's top match for every face of up to 300 cards (`scryfall_ids`), names and CARD/TOKEN from the corpus — one search for a whole imported decklist when the Decklist's import toggle is on MPC Fill. A face with no match is null |
| `POST /api/mpcfill/cards` | Details (name, uploader, DPI, size, tags) for more of a search's ids, as the grid scrolls |
| `GET /api/mpcfill/thumb/{drive_id}` | A 400 px (`small`) or 800 px (`large`) JPEG preview, fetched from Google's image server and disk-cached under `imgcache/mpcfill/thumbs/`. Never from MPC Fill's own hosts |
| `POST /api/mpcfill/import` | Download one image's original from Google Drive, store it here as a Custom Image (with `bleed_mm`, 0 when its aspect says it has none) or Back Image, and return the original bytes for the client's library — whose next sync then finds the hash already here |
| `GET /api/version` | The server's release version (`proxy_scaler.__version__`), for the client's drift warning — Remote mode means client and server are updated on different machines. Clients tolerate its absence (older servers 404) |

## Frontend data flow (`desktop/frontend/src`)

- `api/project.ts` — `invoke()` wrappers for the Rust commands above.
- `api/generation.ts` — `fetch()` against whichever host
  `connection.tsx`'s Local/Remote toggle currently points at. Both
  re-exported from a combined `api` object so page components don't care
  which transport a given call uses.
- `mergeCardStatus.ts` — the TypeScript port of the old
  `services/decklist.py` merge logic; combines a local project's card
  list with a generation server's task/gallery status by identity key.
- `DecklistPage.tsx` — two independent queries instead of one: local
  project cards (`invoke`-based, no polling — can't go stale behind your
  back, only invalidated on explicit mutation) and generation status
  (`fetch`-based, 3s poll — the half that's actually live), merged via
  `mergeCardStatus.ts`.
- `imageOrigin.ts` — the image-cache setting as a request field:
  `resolveImageOrigin()` for Generate-family bodies (awaits the stored
  value, so "off" is never sent as the default) and a hook for the
  grid's thumbnail `via`.
- `components/PluginsPanel.tsx` + `exportPlugins.ts` — the PDF and ZIP
  tabs' Plugins section: `GET /api/plugins` (hidden on a server that 404s
  it), a switch per plugin stored app-wide per tab and sent as
  `disabled_plugins`, Reload, Open folder, and Add plugin… for a server on
  this machine only.
- `components/AppSettingsModal.tsx` — client-side, app-wide preferences
  ("Check For Updates At Launch", the image-cache toggle), opened from
  the tab bar's gear. Settings that depend on the connected generation
  server stay in the Decklist sidebar.
- `BacksPage.tsx` — the Back Library: an entirely local list (`invoke`),
  usable with no generation server reachable at all. A back's bytes never
  pass through the webview on the way out — `sync_back_image` uploads
  from Rust, for the same reason `main.rs::download_to_file` downloads
  there.
- `connection.tsx` — switching Local/Remote generation no longer touches
  project data at all. `switchTo` only invalidates generation-scoped
  query keys (`tasks`, `gallery`, `worker-status`, `pdf-preview`) —
  it does *not* clear the whole query cache or remount `ProjectProvider`,
  since project data is untouched by which generation server is
  connected.

## A concrete consequence worth knowing

See [ADR-0001](./docs/adr/0001-split-project-and-generation-concerns.md)'s
Consequences section. This is why the "connection lost" dialog
(`components/ConnectionLostDialog.tsx`) only concerns in-flight
generation work, not project data: losing the thing your project lived
on used to mean losing your edits, and now it structurally can't,
because project data was never there to begin with.

Both dialogs used to hedge against that anyway, and no longer do.
`ConnectionLostDialog` offered a save button and `SwitchServerDialog`
offered save-before-switching (with a `canSave` prop plumbed through
`ServerSwitcher.tsx`); both are gone, along with the strings that framed
a connection event as a threat to project data. Nothing is unsaved on
either path — for named Projects or Unnamed ones — so there is nothing
to offer. If a future dialog reaches for `useProject()` to warn about
losing work over a connection event, that is the mistake this section
exists to catch.
