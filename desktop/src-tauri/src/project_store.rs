// The local project store: project CRUD, decklist text, and the parsed
// (but unresolved) card list, all in-process via rusqlite against a
// SQLite file in the app's own data dir. No network calls, no separate
// process — see ARCHITECTURE.md for why this lives here instead of on
// the generation server. Scryfall resolution, the download+upscale
// pipeline, and the task queue stay server-side, scoped by this table's
// `tag` column (an opaque string minted once per row — naming a project
// preserves it, deleting the row ends it — and passed to the generation
// server as `project_tag`: plain scoping, not a foreign key).
use std::collections::{HashMap, HashSet};

use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager};

const DB_FILENAME: &str = "projects.db";

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL UNIQUE,
    import_decklist_text TEXT NOT NULL DEFAULT '',
    -- Every per-project setting, as the serde JSON of ProjectSettings
    -- (docs/adr/0013). Adding a setting means adding a struct field and its
    -- default, nothing here. back_image_id is the one setting kept out of it.
    settings TEXT NOT NULL DEFAULT '{}',
    -- This project's Selected Back — a pointer into back_images, nullable
    -- (a project may have none). A column of its own rather than part of
    -- `settings` because back_images.rs counts and clears it across every
    -- project. Deliberately not a real foreign key: deleting a back nulls
    -- referencing projects explicitly (see delete_back_image) rather than
    -- reassigning them to the app default, so a project never quietly
    -- starts printing a different back than it did last month.
    back_image_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL,
    original_import_line TEXT NOT NULL,
    quantity INTEGER,
    name TEXT NOT NULL,
    set_code TEXT,
    collector_number TEXT,
    -- Authoritative link to one exact Scryfall printing, filled in by the
    -- post-import resolve (or a printing change). name/set_code/
    -- collector_number stay as the offline display cache — the client must
    -- render decklists with no server reachable (see ARCHITECTURE.md).
    scryfall_id TEXT,
    -- Scryfall language code of the chosen printing; set+collector alone
    -- can't encode it (every language of a printing shares them).
    lang TEXT,
    -- Localized name as printed on a non-English printing; NULL for
    -- English. Display-only — `name` (English/oracle) stays the matching
    -- and dedup identity.
    printed_name TEXT,
    -- Scryfall rarity of the pinned printing (common … mythic), which
    -- colors its set symbol. Stored with the printing because it never
    -- changes for one, so the deck list can color symbols on load without
    -- waiting on the server. NULL until known (a pre-rarity row, an older
    -- server); the frontend backfills it from /api/cards/rarities.
    rarity TEXT
);
CREATE INDEX IF NOT EXISTS idx_project_cards_project_id ON project_cards(project_id);
-- Card Placements (card_placements.rs, docs/adr/0009): one row per printed
-- copy of a card, saying where that copy sits in the project's custom order.
-- No foreign keys on purpose: card_placements.rs sweeps orphans itself, and
-- a REFERENCES here would make an old card delete path fail instead.
-- project_cards.quantity still says how many copies there are; this only
-- says in what order they print. Positions are dense 0..n-1. A double-faced
-- card's transform side has rows of its own (face = 1, added in
-- CARD_PLACEMENTS_ADDED_COLUMNS) for when it prints as a card of its own.
CREATE TABLE IF NOT EXISTS card_placements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    card_id INTEGER NOT NULL,
    position INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_card_placements_project ON card_placements(project_id, position);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- The Back Library: user-supplied art printed on a card's Reverse. App-
-- global rather than per-project (a project points at one by id), and
-- client-owned — the generation server only ever holds a content-addressed
-- cache of these plus whatever it has upscaled. See docs/adr/0003.
--
-- The bytes are NOT in here. Files live hash-named under <app_data>/backs/,
-- with a small JPEG thumbnail beside each; only their metadata is a row.
-- A multi-MB BLOB per back would bloat the one database every project load
-- reads, to store something no query ever looks inside.
-- The Custom Image library: user-supplied card *fronts* (see
-- custom_images.rs). App-global and content-addressed, exactly like
-- back_images below; a project_cards row points at one by id.
CREATE TABLE IF NOT EXISTS custom_images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    file_name TEXT NOT NULL,
    thumb_name TEXT NOT NULL,
    -- The user's declaration that the file already carries bleed, and how
    -- much (mm per side; 3.175 is MakePlayingCards'). The server crops the
    -- upload and sizes its upscales to that box, and the renderer trims it
    -- to the sheet's bleed — see custom_images.rs::sync_custom_image.
    -- bleed_mm is kept while includes_bleed is off, so re-ticking the box
    -- restores the amount the user typed.
    includes_bleed INTEGER NOT NULL DEFAULT 0,
    bleed_mm REAL NOT NULL DEFAULT 3.175,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS back_images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    file_name TEXT NOT NULL,
    thumb_name TEXT NOT NULL,
    -- The user's declaration that their art already carries bleed, and how
    -- much (mm per side). With the amount the renderer trims the file's
    -- bleed to the sheet's (or tops it up) so the trim content stays card
    -- sized; it rides on every PDF/export request, since the server never
    -- alters a back's bytes.
    includes_bleed INTEGER NOT NULL DEFAULT 0,
    bleed_mm REAL NOT NULL DEFAULT 3.175,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
";

// The settings columns `projects` had before they moved into its `settings`
// JSON (docs/adr/0013). Only migrate_projects_to_json_settings reads this:
// it first brings a pre-JSON table of any age up to the last column shape
// (add_missing_columns is additive and idempotent), then copies each row's
// settings into JSON and rebuilds the table without these columns. Nothing
// writes them any more. The comments are kept because they explain the
// settings themselves, which still live on as ProjectSettings fields.
const LEGACY_PROJECTS_COLUMNS: &[(&str, &str)] = &[
    // The first release's own settings columns. Listed so a table that
    // somehow lacks one still migrates; any real pre-JSON table has them.
    ("model", "TEXT NOT NULL DEFAULT 'ultrasharp_v2'"),
    ("dpi_targets", "TEXT NOT NULL DEFAULT '1200'"),
    ("skip_existing", "INTEGER NOT NULL DEFAULT 1"),
    ("tile_size", "INTEGER NOT NULL DEFAULT 0"),
    ("page_width_mm", "REAL NOT NULL DEFAULT 210.0"),
    ("page_height_mm", "REAL NOT NULL DEFAULT 297.0"),
    ("cols", "INTEGER NOT NULL DEFAULT 3"),
    ("rows", "INTEGER NOT NULL DEFAULT 3"),
    ("bleed_mm", "REAL NOT NULL DEFAULT 1.0"),
    ("spacing_x_mm", "REAL NOT NULL DEFAULT 0.0"),
    ("spacing_y_mm", "REAL NOT NULL DEFAULT 0.0"),
    ("offset_x_mm", "REAL NOT NULL DEFAULT 0.0"),
    ("offset_y_mm", "REAL NOT NULL DEFAULT 0.0"),
    ("guide_width_pt", "REAL NOT NULL DEFAULT 0.75"),
    ("guide_length_mm", "REAL NOT NULL DEFAULT 2.75"),
    ("export_dpi", "INTEGER NOT NULL DEFAULT 1200"),
    ("show_cut_lines", "INTEGER NOT NULL DEFAULT 1"),
    ("preferred_dpi", "INTEGER"),
    ("preferred_model", "TEXT"),
    ("use_originals", "INTEGER NOT NULL DEFAULT 0"),
    ("preferred_lang", "TEXT NOT NULL DEFAULT 'en'"),
    ("lang_any", "INTEGER NOT NULL DEFAULT 0"),
    // Guides, split from the single `show_cut_lines` boolean into one flag
    // per guide kind per page kind. Stored as HIDE flags to match the
    // checkbox the user ticks — one polarity all the way through to
    // pdf_layout.GuideVisibility, with no `not` in between to invert by
    // accident. `show_cut_lines` itself is left in place but unread:
    // SQLite column drops mean a table rebuild, and this file's migration
    // story is deliberately additive-only. migrate_guide_flags() below
    // carries its value across once.
    ("hide_card_guides_front", "INTEGER NOT NULL DEFAULT 0"),
    ("hide_page_guides_front", "INTEGER NOT NULL DEFAULT 0"),
    // Back Pages default to NO guides — not "preserve the old behaviour",
    // a deliberate difference: you cut a duplex sheet against the guides
    // on its front, so guides on the back are ink you can't use printed on
    // the side of the card that shows.
    ("hide_card_guides_back", "INTEGER NOT NULL DEFAULT 1"),
    ("hide_page_guides_back", "INTEGER NOT NULL DEFAULT 1"),
    // Back printing.
    ("back_printing", "INTEGER NOT NULL DEFAULT 0"),
    ("back_faces_as_reverse", "INTEGER NOT NULL DEFAULT 1"),
    // What fills a Reverse belonging to a card with no transform side:
    // 'back_image' or 'blank'. Blank needs no Back Image at all — the
    // mode for printing a deck purely so its double-faced cards get their
    // own backs.
    ("reverse_fill", "TEXT NOT NULL DEFAULT 'back_image'"),
    ("page_order", "TEXT NOT NULL DEFAULT 'duplex'"),
    ("flip_edge", "TEXT NOT NULL DEFAULT 'long'"),
    // Independent of the front offsets, not added to them: the two are
    // separate calibrations of two physical passes through the printer.
    ("back_offset_x_mm", "REAL NOT NULL DEFAULT 0.0"),
    ("back_offset_y_mm", "REAL NOT NULL DEFAULT 0.0"),
    // This project's Selected Back — a pointer into back_images, nullable
    // (a project may have none). Deliberately not a REAL foreign key:
    // ALTER TABLE ADD COLUMN can't attach one in SQLite, and deleting a
    // back nulls referencing projects explicitly (see delete_back_image)
    // rather than reassigning them to the app default, so a project never
    // quietly starts printing a different back than it did last month.
    ("back_image_id", "INTEGER"),
    // Card order — one shared control for the Decklist display and the
    // PDF/ZIP export output ('Manual' | 'Name' | 'Type' | 'Mana Value' |
    // 'Color' | 'Rarity' | 'Set'). Opaque to Rust; only the frontend
    // interprets the value. See migrate_sort_naming() for the two retired
    // values.
    ("sort_primary", "TEXT NOT NULL DEFAULT 'Name'"),
    // The shared sort runs descending. Manual has no direction and
    // ignores it.
    ("sort_descending", "INTEGER NOT NULL DEFAULT 0"),
    // Electronic cutter settings — see the SCHEMA comment. Opaque strings
    // like sort_primary; only the generation server interprets them.
    ("cutter", "TEXT NOT NULL DEFAULT 'none'"),
    ("cutter_mark_style", "TEXT NOT NULL DEFAULT 'three_point'"),
    ("cutter_orientation", "TEXT NOT NULL DEFAULT 'portrait'"),
    ("cutter_inset_mm", "REAL NOT NULL DEFAULT 10.0"),
    ("hide_cutter_marks_front", "INTEGER NOT NULL DEFAULT 0"),
    ("hide_cutter_marks_back", "INTEGER NOT NULL DEFAULT 1"),
    // Export tab output options. The format is an opaque string like
    // sort_primary ('png' | 'jpg'; only the frontend and the generation
    // server interpret it). JPG by default: the ZIP is usually a vendor
    // upload, where the much smaller files matter. The bleed is the ZIP export's own and
    // deliberately separate from the PDF's `bleed_mm`: the PDF's 1 mm is
    // a print-and-cut-at-home margin, while this defaults to the 3 mm
    // MakePlayingCards.com expects inside the file.
    ("export_image_format", "TEXT NOT NULL DEFAULT 'jpg'"),
    ("export_with_bleed", "INTEGER NOT NULL DEFAULT 0"),
    ("export_bleed_mm", "REAL NOT NULL DEFAULT 3.0"),
    // The ZIP export's own back rules — what a single-faced card's back
    // is ('back_image' | 'blank') and whether a double-faced card's
    // transform side is paired as its back. Counterparts of the PDF tab's
    // reverse_fill / back_faces_as_reverse, deliberately separate columns
    // like the export bleed above: the two outputs are set up on two tabs
    // with two preset sets, and a ZIP for a vendor may legitimately want
    // different answers than a home print. Defaults are what the ZIP
    // export always did before the settings existed.
    ("export_reverse_fill", "TEXT NOT NULL DEFAULT 'back_image'"),
    ("export_back_faces_as_reverse", "INTEGER NOT NULL DEFAULT 1"),
    // Whether Generate upscales Custom Images: 'off' | 'target' | 'native'.
    // Opaque like sort_primary; the generation server validates it
    // (proxy_scaler/dpi.py CUSTOM_UPSCALE_MODES). 'off' keeps every
    // existing project doing what it did before the setting existed.
    ("custom_upscale", "TEXT NOT NULL DEFAULT 'off'"),
    // Where a decklist import's art comes from: 'scryfall' (each card's
    // printing) or 'mpc' (MPC Fill art picked automatically for each face,
    // as face_art; the printing still identifies the card). Opaque; the
    // Decklist tab's import toggle reads it.
    ("import_art_source", "TEXT NOT NULL DEFAULT 'scryfall'"),
    // Guide styling — see the SCHEMA comment. page_guide_width_pt is
    // nullable on purpose: an existing project's Page Guides keep the
    // width they always shared with its Card Guides until the user sets
    // one, rather than snapping to a column default.
    ("page_guide_width_pt", "REAL"),
    ("card_guide_color", "TEXT NOT NULL DEFAULT '#00AA50'"),
    ("page_guide_color", "TEXT NOT NULL DEFAULT '#000000'"),
    ("card_guide_line", "TEXT NOT NULL DEFAULT 'solid'"),
    ("page_guide_line", "TEXT NOT NULL DEFAULT 'solid'"),
    ("card_guide_corners", "TEXT NOT NULL DEFAULT 'square'"),
    ("corner_radius", "TEXT NOT NULL DEFAULT 'modern'"),
    ("custom_corner_radius_mm", "REAL NOT NULL DEFAULT 2.5"),
    ("card_guide_offset_mm", "REAL NOT NULL DEFAULT 0"),
];

// Same pattern for `project_cards` — its first post-release additions.
const PROJECT_CARDS_ADDED_COLUMNS: &[(&str, &str)] = &[
    ("scryfall_id", "TEXT"),
    ("lang", "TEXT"),
    ("printed_name", "TEXT"),
    // A pointer into custom_images when this card is a user-uploaded
    // front rather than a Scryfall printing. Mutually exclusive with
    // scryfall_id in practice, though not enforced here: like
    // projects.back_image_id, ALTER TABLE ADD COLUMN can't attach a real
    // foreign key in SQLite. Deleting a custom image deletes its cards
    // outright (see custom_images::delete_custom_image_row) — a card with
    // no art and no way to get any is not a card.
    ("custom_image_id", "INTEGER"),
    // See the column comment in SCHEMA.
    ("rarity", "TEXT"),
    // This card's own back. back_mode is NULL/'inherit' (take the project's
    // Selected Back and its PDF-tab rules), 'blank' (print nothing on this
    // card's Reverse) or 'image' (print the back_images row back_image_id
    // points at). An explicit mode wins over the project's reverse_fill; a
    // paired double-faced card ignores it, because its transform side
    // already owns the Reverse. Not a real foreign key for the same ALTER
    // TABLE reason as projects.back_image_id — deleting a back resets
    // referencing cards to 'inherit' (see back_images::delete_back_image_row):
    // unlike a project, a card has a sane fallback, the universal back.
    ("back_mode", "TEXT"),
    ("back_image_id", "INTEGER"),
    // Custom Images printed in place of individual faces of this Scryfall
    // card (MPC Fill art picked in the change-printing modal), as JSON. See
    // face_art.rs.
    ("face_art", "TEXT"),
    // The name printed on a Universes Beyond printing in place of the
    // card's own ("Cloud Strife" on Najeela, the Blade-Blossom). Display
    // only, like printed_name; filled by imports, picks and the rarity
    // backfill.
    ("flavor_name", "TEXT"),
    // The Back Card (docs/adr/0011) printed on this card's Reverse while
    // back_mode is 'card': one face of a different Scryfall printing, as a
    // JSON face_art::ScryfallFaceSource. Unlike face_art it is another
    // card with its own identity, not this printing's face.
    ("back_card", "TEXT"),
    ("back_art", "TEXT"),
    // What the Type, Mana Value and Color sorts read, off the pinned
    // printing's front face: its type line, its mana value, and its color
    // letters in WUBRG order ('' is colorless). NULL for a Custom Image
    // card and for a row not filled in yet; filled by imports and the
    // rarity backfill (set_card_sort_data).
    ("type_line", "TEXT"),
    ("mana_value", "REAL"),
    ("colors", "TEXT"),
];

// Columns added to the two image libraries after their initial release.
// Same rule as above: CREATE TABLE IF NOT EXISTS won't reach a table that
// already exists, so open_db adds these explicitly.
pub(crate) const CUSTOM_IMAGES_ADDED_COLUMNS: &[(&str, &str)] = &[
    ("includes_bleed", "INTEGER NOT NULL DEFAULT 0"),
    ("bleed_mm", "REAL NOT NULL DEFAULT 3.175"),
];

pub(crate) const BACK_IMAGES_ADDED_COLUMNS: &[(&str, &str)] =
    &[("bleed_mm", "REAL NOT NULL DEFAULT 3.175")];

// `card_placements` (card_placements.rs): which face of the card a printed
// copy is. 0 is the card itself; 1 is a double-faced card's transform side,
// placed as a card of its own for when it isn't printed on its front's back.
pub(crate) const CARD_PLACEMENTS_ADDED_COLUMNS: &[(&str, &str)] =
    &[("face", "INTEGER NOT NULL DEFAULT 0")];

fn add_missing_columns(
    conn: &Connection,
    table: &str,
    columns: &[(&str, &str)],
) -> Result<(), String> {
    let mut stmt = conn
        .prepare(&format!("PRAGMA table_info({table})"))
        .map_err(|e| e.to_string())?;
    let existing: HashSet<String> = stmt
        .query_map([], |row| row.get::<_, String>(1))
        .map_err(|e| e.to_string())?
        .collect::<Result<_, _>>()
        .map_err(|e| e.to_string())?;
    for (name, decl) in columns {
        if !existing.contains(*name) {
            conn.execute(&format!("ALTER TABLE {table} ADD COLUMN {name} {decl}"), [])
                .map_err(|e| e.to_string())?;
        }
    }
    Ok(())
}

/// Carry a pre-split `show_cut_lines = 0` across to all four hide flags,
/// exactly once.
///
/// Only the "off" case needs carrying: `show_cut_lines = 1` means every
/// guide was drawn, and the new columns' defaults already say that for the
/// fronts. The backs deliberately land on hidden regardless — before this
/// existed there were no Back Pages to have guides on, so there is no old
/// preference about them to preserve.
fn migrate_guide_flags(conn: &Connection) -> Result<(), String> {
    const MIGRATED_KEY: &str = "guide_flags_migrated";
    if read_app_setting(conn, MIGRATED_KEY)?.is_some() {
        return Ok(());
    }
    // Guarded rather than assumed: a database created fresh on this
    // version has the new columns but never had the old one.
    let has_old: bool = conn
        .prepare("PRAGMA table_info(projects)")
        .and_then(|mut stmt| {
            stmt.query_map([], |row| row.get::<_, String>(1))?
                .collect::<Result<Vec<String>, _>>()
        })
        .map_err(|e| e.to_string())?
        .iter()
        .any(|name| name == "show_cut_lines");
    if has_old {
        conn.execute(
            "UPDATE projects SET hide_card_guides_front = 1, hide_page_guides_front = 1,
                hide_card_guides_back = 1, hide_page_guides_back = 1
             WHERE show_cut_lines = 0",
            [],
        )
        .map_err(|e| e.to_string())?;
    }
    write_app_setting(conn, MIGRATED_KEY, "1")
}

/// The Sort control's "Custom" became "Manual" and "(none)" was removed.
/// Manual starts from insert order until something is dragged, so a
/// "(none)" project reads the same as before. Part of the one-time move to
/// JSON settings (convert_legacy_projects): the frontend only writes the
/// new names, so only a pre-JSON table can hold the old ones.
fn migrate_sort_naming(conn: &Connection) -> Result<(), String> {
    conn.execute(
        "UPDATE projects SET sort_primary = 'Manual' WHERE sort_primary IN ('Custom', '(none)')",
        [],
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}

/// Rename the page-order value `interleaved` to `duplex`. Only a database
/// written by a pre-release build holds it: the mode shipped under the
/// wrong name, and a page_order column added by such a build kept DEFAULT
/// 'interleaved' baked into the table, so rows inserted later could revive
/// it. Part of the one-time move to JSON settings, which also retires that
/// column default: insert_project now writes every setting itself.
fn migrate_page_order_naming(conn: &Connection) -> Result<(), String> {
    conn.execute(
        "UPDATE projects SET page_order = 'duplex' WHERE page_order = 'interleaved'",
        [],
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}

/// Where the one-time copy of a pre-JSON database is kept, beside it.
const SETTINGS_JSON_BACKUP_FILENAME: &str = "projects.pre-settings-json.db";
/// app_settings key holding that copy's path while it exists, so App
/// Settings can offer to delete it.
const SETTINGS_JSON_BACKUP_KEY: &str = "settings_json_backup";
/// PRAGMA user_version once `projects` keeps its settings as JSON.
const SETTINGS_JSON_VERSION: i64 = 1;

pub(crate) fn open_db(app: &AppHandle) -> Result<Connection, String> {
    let dir = app
        .path()
        .app_data_dir()
        .map_err(|e| format!("failed to resolve app data dir: {e}"))?;
    std::fs::create_dir_all(&dir).map_err(|e| format!("failed to create app data dir: {e}"))?;
    let conn = Connection::open(dir.join(DB_FILENAME)).map_err(|e| e.to_string())?;
    prepare_db(&conn, Some(&dir.join(SETTINGS_JSON_BACKUP_FILENAME)))?;
    Ok(conn)
}

/// The schema every connection needs, then any pending migration. Runs on
/// every open_db, so each step is idempotent. `backup_path` is where a
/// migration copies the database first; None (tests) skips the copy.
fn prepare_db(conn: &Connection, backup_path: Option<&std::path::Path>) -> Result<(), String> {
    conn.execute_batch(SCHEMA).map_err(|e| e.to_string())?;
    add_missing_columns(conn, "project_cards", PROJECT_CARDS_ADDED_COLUMNS)?;
    add_missing_columns(conn, "custom_images", CUSTOM_IMAGES_ADDED_COLUMNS)?;
    add_missing_columns(conn, "back_images", BACK_IMAGES_ADDED_COLUMNS)?;
    add_missing_columns(conn, "custom_images", crate::mpc_art::MPC_ADDED_COLUMNS)?;
    add_missing_columns(conn, "back_images", crate::mpc_art::MPC_ADDED_COLUMNS)?;
    add_missing_columns(conn, "card_placements", CARD_PLACEMENTS_ADDED_COLUMNS)?;
    migrate_projects_to_json_settings(conn, backup_path)
}

fn user_version(conn: &Connection) -> Result<i64, String> {
    conn.query_row("PRAGMA user_version", [], |row| row.get(0))
        .map_err(|e| e.to_string())
}

fn table_columns(conn: &Connection, table: &str) -> Result<HashSet<String>, String> {
    let mut stmt = conn
        .prepare(&format!("PRAGMA table_info({table})"))
        .map_err(|e| e.to_string())?;
    let names = stmt
        .query_map([], |row| row.get::<_, String>(1))
        .map_err(|e| e.to_string())?
        .collect::<Result<_, _>>()
        .map_err(|e| e.to_string());
    names
}

/// Move a pre-JSON `projects` table's settings into its `settings` column,
/// once (docs/adr/0013). Guarded by PRAGMA user_version, the first use of
/// it in this database.
///
/// A database SCHEMA just created already has the new shape and is only
/// stamped. An older one is:
/// 1. copied to `backup_path` (VACUUM INTO, so the copy is consistent),
///    unless it holds no projects or a copy from an interrupted run exists;
/// 2. brought up to its last column shape and the old column migrations;
/// 3. converted row by row, each row's JSON read back through the new path
///    and checked equal to what the column code loaded — any difference
///    rolls the whole thing back and names the project;
/// 4. rebuilt without the old columns (SQLite's table-rebuild procedure),
///    keeping ids and the AUTOINCREMENT high-water mark.
///
/// Steps 2-4 and the version stamp are one IMMEDIATE transaction. Every
/// Tauri command opens its own connection, so two can arrive here at once:
/// the second waits on the lock, then finds the version already stamped.
fn migrate_projects_to_json_settings(
    conn: &Connection,
    backup_path: Option<&std::path::Path>,
) -> Result<(), String> {
    if user_version(conn)? >= SETTINGS_JSON_VERSION {
        return Ok(());
    }
    let legacy = !table_columns(conn, "projects")?.contains("settings");
    if legacy {
        let project_count: i64 = conn
            .query_row("SELECT COUNT(*) FROM projects", [], |row| row.get(0))
            .map_err(|e| e.to_string())?;
        if let (Some(path), true) = (backup_path, project_count > 0) {
            backup_before_migrating(conn, path)?;
        }
    }

    // The bundled SQLite enforces foreign keys by default
    // (SQLITE_DEFAULT_FOREIGN_KEYS=1), so dropping the old table during the
    // rebuild would cascade into project_cards and delete every card. As
    // SQLite's table-rebuild procedure says, they go off for the rebuild and
    // back on after it. The pragma does nothing inside a transaction, hence
    // here, before BEGIN.
    let foreign_keys: i64 = conn
        .query_row("PRAGMA foreign_keys", [], |row| row.get(0))
        .map_err(|e| e.to_string())?;
    if legacy {
        conn.execute_batch("PRAGMA foreign_keys = OFF").map_err(|e| e.to_string())?;
    }
    let outcome = run_settings_json_migration(conn);
    if legacy && foreign_keys != 0 {
        conn.execute_batch("PRAGMA foreign_keys = ON").map_err(|e| e.to_string())?;
    }
    outcome
}

fn run_settings_json_migration(conn: &Connection) -> Result<(), String> {
    conn.execute_batch("BEGIN IMMEDIATE").map_err(|e| e.to_string())?;
    let result = (|| {
        // Re-checked under the lock: another connection may have finished
        // the migration while this one waited for it.
        if user_version(conn)? >= SETTINGS_JSON_VERSION {
            return Ok(());
        }
        if !table_columns(conn, "projects")?.contains("settings") {
            convert_legacy_projects(conn)?;
        }
        conn.execute_batch(&format!("PRAGMA user_version = {SETTINGS_JSON_VERSION}"))
            .map_err(|e| e.to_string())
    })();
    match result {
        Ok(()) => conn.execute_batch("COMMIT").map_err(|e| e.to_string()),
        Err(e) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(format!("Couldn't upgrade the projects database: {e}"))
        }
    }
}

/// The copy taken before migrating, recorded so App Settings can offer to
/// delete it. An existing file (a run that failed after copying) is kept,
/// not overwritten: it is the older, untouched one.
fn backup_before_migrating(conn: &Connection, path: &std::path::Path) -> Result<(), String> {
    if !path.exists() {
        let target = path.to_string_lossy().to_string();
        if let Err(e) = conn.execute("VACUUM INTO ?1", params![target]) {
            // Two connections can race to here; the loser's VACUUM INTO
            // fails because the winner's file now exists, which is fine.
            if !path.exists() {
                return Err(format!("couldn't back up the projects database: {e}"));
            }
        }
    }
    write_app_setting(conn, SETTINGS_JSON_BACKUP_KEY, &path.to_string_lossy())
}

/// Steps 2-4 of migrate_projects_to_json_settings, inside its transaction.
fn convert_legacy_projects(conn: &Connection) -> Result<(), String> {
    add_missing_columns(conn, "projects", LEGACY_PROJECTS_COLUMNS)?;
    migrate_guide_flags(conn)?;
    migrate_page_order_naming(conn)?;
    migrate_sort_naming(conn)?;

    let rows: Vec<(i64, String)> = {
        let mut stmt = conn
            .prepare("SELECT id, name FROM projects ORDER BY id")
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
            .map_err(|e| e.to_string())?
            .collect::<Result<_, _>>()
            .map_err(|e| e.to_string())?;
        rows
    };
    let mut converted: Vec<(i64, String)> = Vec::with_capacity(rows.len());
    for (id, name) in rows {
        let label = if name.is_empty() { "the Unnamed Project".to_string() } else { format!("{name:?}") };
        let old = legacy_settings_for_project(conn, id).map_err(|e| format!("{label}: {e}"))?;
        let json = settings_to_json(&old)?;
        let reread = settings_from_json(&json, old.back_image_id)?;
        if reread != old {
            return Err(format!("{label}'s settings didn't survive the move to JSON"));
        }
        converted.push((id, json));
    }

    // Kept across the rebuild: dropping the table drops its sqlite_sequence
    // row, and without it a deleted project's id could be handed out again
    // — to a project that would then inherit any project_cards rows the
    // deleted one left behind (possible in a database written before
    // foreign keys were enforced).
    let high_water: i64 = conn
        .query_row(
            "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'projects'), 0)",
            [],
            |row| row.get(0),
        )
        .map_err(|e| e.to_string())?;

    conn.execute_batch(
        "CREATE TABLE projects_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL UNIQUE,
            import_decklist_text TEXT NOT NULL DEFAULT '',
            settings TEXT NOT NULL DEFAULT '{}',
            back_image_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );",
    )
    .map_err(|e| e.to_string())?;
    {
        let mut insert = conn
            .prepare(
                "INSERT INTO projects_new (id, tag, name, import_decklist_text, settings,
                                           back_image_id, created_at, updated_at)
                 SELECT id, tag, name, import_decklist_text, ?2, back_image_id,
                        created_at, updated_at
                 FROM projects WHERE id = ?1",
            )
            .map_err(|e| e.to_string())?;
        for (id, json) in &converted {
            insert.execute(params![id, json]).map_err(|e| e.to_string())?;
        }
    }
    let card_count = |conn: &Connection| -> Result<i64, String> {
        conn.query_row("SELECT COUNT(*) FROM project_cards", [], |row| row.get(0))
            .map_err(|e| e.to_string())
    };
    let cards_before = card_count(conn)?;
    conn.execute_batch(
        "DROP TABLE projects;
         ALTER TABLE projects_new RENAME TO projects;",
    )
    .map_err(|e| e.to_string())?;
    // The rebuild must never touch a card. Foreign keys are off for it (see
    // migrate_projects_to_json_settings); this catches it if they weren't.
    let cards_after = card_count(conn)?;
    if cards_after != cards_before {
        return Err(format!(
            "rebuilding the projects table would have removed cards ({cards_before} before, {cards_after} after)"
        ));
    }
    conn.execute(
        "UPDATE sqlite_sequence SET seq = MAX(seq, ?1) WHERE name = 'projects'",
        params![high_water],
    )
    .map_err(|e| e.to_string())?;
    if high_water > 0 {
        // No row yet when the table was empty: nothing was inserted.
        conn.execute(
            "INSERT INTO sqlite_sequence (name, seq)
             SELECT 'projects', ?1 WHERE NOT EXISTS
                 (SELECT 1 FROM sqlite_sequence WHERE name = 'projects')",
            params![high_water],
        )
        .map_err(|e| e.to_string())?;
    }
    Ok(())
}

pub(crate) fn now_timestamp() -> String {
    // Not RFC3339 — SystemTime doesn't give calendar fields directly, and
    // pulling in chrono/time just to format one column is overkill here.
    // A plain epoch-seconds string still sorts correctly as text (fixed
    // width would matter for that, but won't overflow until the year
    // 2286), which is all created_at/updated_at are used for.
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    secs.to_string()
}

// --- Decklist parsing (ported from proxy_scaler/decklist.py) -----------

#[derive(Debug, Clone, Serialize)]
pub struct DeckEntry {
    pub quantity: i64,
    pub name: String,
    pub set_code: Option<String>,
    pub collector_number: Option<String>,
    pub raw_line: String,
}

const SKIP_LINES: &[&str] = &[
    "deck",
    "sideboard",
    "maybeboard",
    "commander",
    "companion",
    "mainboard",
    "main",
];

fn parse_line(
    line: &str,
    set_collector_re: &regex::Regex,
    name_collector_re: &regex::Regex,
    qty_re: &regex::Regex,
    finish_marker_re: &regex::Regex,
) -> Option<DeckEntry> {
    let stripped = line.trim();
    if stripped.is_empty() || stripped.starts_with('#') || stripped.starts_with("//") {
        return None;
    }
    if SKIP_LINES.contains(&stripped.to_lowercase().as_str()) {
        return None;
    }

    let (quantity, rest) = match qty_re.captures(stripped) {
        Some(caps) => (
            caps.name("qty").unwrap().as_str().parse::<i64>().unwrap_or(1),
            caps.name("rest").unwrap().as_str().trim().to_string(),
        ),
        None => (1, stripped.to_string()),
    };
    let rest = finish_marker_re.replace(&rest, "").into_owned();

    if let Some(caps) = set_collector_re.captures(&rest) {
        return Some(DeckEntry {
            quantity,
            name: caps.name("name").unwrap().as_str().trim().to_string(),
            set_code: Some(caps.name("set").unwrap().as_str().to_lowercase()),
            collector_number: Some(caps.name("collector").unwrap().as_str().to_string()),
            raw_line: stripped.to_string(),
        });
    }

    if let Some(caps) = name_collector_re.captures(&rest) {
        // Collector-number hint, no set (some deck managers can't export
        // more, notably for non-English cards). set_code stays None — the
        // server matches the hint against the name's printings and falls
        // back to plain name resolution (see card_lookup.CardResolver).
        return Some(DeckEntry {
            quantity,
            name: caps.name("name").unwrap().as_str().trim().to_string(),
            set_code: None,
            collector_number: Some(caps.name("collector").unwrap().as_str().to_string()),
            raw_line: stripped.to_string(),
        });
    }

    Some(DeckEntry {
        quantity,
        name: rest,
        set_code: None,
        collector_number: None,
        raw_line: stripped.to_string(),
    })
}

pub fn parse_decklist_text(text: &str) -> Vec<DeckEntry> {
    // Trailing "(set) collector" — set is alphanumeric; collector is
    // opaque (21p, DDG-14, etc.) — mirrors decklist.py's _SET_COLLECTOR_RE.
    let set_collector_re =
        regex::Regex::new(r"^(?P<name>.+?)\s+\((?P<set>[A-Za-z0-9]+)\)\s+(?P<collector>\S+)\s*$")
            .expect("static regex");
    // Trailing bare collector number with no set — "Sol Ring 263". Strict
    // token shape (digits + one optional letter) so it can't eat the end
    // of a real card name — mirrors decklist.py's _NAME_COLLECTOR_RE.
    let name_collector_re =
        regex::Regex::new(r"^(?P<name>.+?)\s+(?P<collector>\d{1,4}[A-Za-z]?)\s*$")
            .expect("static regex");
    // Optional x after the count covers the "4x Lightning Bolt" style many
    // deck-site exports use — mirrors decklist.py's _QTY_RE.
    let qty_re = regex::Regex::new(r"^(?P<qty>\d+)[xX]?\s+(?P<rest>.+)$").expect("static regex");
    // Trailing finish markers Moxfield and Archidekt append: "*F*" (foil),
    // "*E*" (etched). Dropped, since a proxy prints the same art. The "★"
    // in "251★ *F*" is different: it's part of Scryfall's collector number
    // for the surge foil printing and stays — mirrors decklist.py's
    // _FINISH_MARKER_RE.
    let finish_marker_re =
        regex::Regex::new(r"(?:\s+\*[A-Za-z]\*)+\s*$").expect("static regex");

    text.lines()
        .filter_map(|line| {
            parse_line(line, &set_collector_re, &name_collector_re, &qty_re, &finish_marker_re)
        })
        .collect()
}

// --- Command payload/response types -------------------------------------

#[derive(Debug, Serialize)]
pub struct ProjectSummary {
    pub id: i64,
    pub tag: String,
    pub name: String,
    pub updated_at: String,
}

/// Every per-project setting. Stored as this struct's JSON in
/// `projects.settings` (docs/adr/0013), apart from back_image_id, which has
/// a column of its own; see settings_to_json / settings_from_json. The same
/// JSON crosses the Tauri IPC both ways, and the frontend's presets and
/// import defaults store fields by these names, so renaming a field is a
/// breaking change.
///
/// `#[serde(default)]` on the struct fills any missing field from
/// `impl Default`, so a stored blob or an older frontend's payload that
/// predates a field never fails to load and never wipes the others. A
/// field-level default, where one is given, wins over it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct ProjectSettings {
    pub model: String,
    pub dpi_targets: Vec<i64>,
    pub skip_existing: bool,
    pub tile_size: i64,
    // PDF tab layout settings — mirrors desktop/frontend/src/api/types.ts's
    // PdfLayoutRequest (minus project_tag/entries/project_name, which are
    // per-request, not per-project).
    pub page_width_mm: f64,
    pub page_height_mm: f64,
    pub cols: i64,
    pub rows: i64,
    pub bleed_mm: f64,
    pub spacing_x_mm: f64,
    pub spacing_y_mm: f64,
    pub offset_x_mm: f64,
    pub offset_y_mm: f64,
    pub guide_width_pt: f64,
    pub guide_length_mm: f64,
    pub export_dpi: i64,
    // Guides: one HIDE flag per guide kind per page kind, replacing
    // `show_cut_lines`. Defaulted on deserialize so a frontend build that
    // predates one of them can't wipe the others.
    #[serde(default)]
    pub hide_card_guides_front: bool,
    #[serde(default)]
    pub hide_page_guides_front: bool,
    #[serde(default = "default_true")]
    pub hide_card_guides_back: bool,
    #[serde(default = "default_true")]
    pub hide_page_guides_back: bool,
    // Back printing.
    #[serde(default)]
    pub back_printing: bool,
    // Whether a double-faced card's transform side prints on its own back
    // rather than as a separate card. Inert while back_printing is off.
    #[serde(default = "default_true")]
    pub back_faces_as_reverse: bool,
    #[serde(default = "default_reverse_fill")]
    pub reverse_fill: String,
    #[serde(default = "default_page_order")]
    pub page_order: String,
    #[serde(default = "default_flip_edge")]
    pub flip_edge: String,
    #[serde(default)]
    pub back_offset_x_mm: f64,
    #[serde(default)]
    pub back_offset_y_mm: f64,
    // This project's Selected Back — an id into back_images, or None.
    #[serde(default)]
    pub back_image_id: Option<i64>,
    pub preferred_dpi: Option<i64>,
    pub preferred_model: Option<String>,
    // Source PDF/export runs from the cached ~300 DPI Scryfall originals
    // instead of upscaled outputs (the preferred pair above is inert while
    // set). Defaulted on deserialize so an older frontend build that
    // doesn't send it doesn't wipe the setting.
    #[serde(default)]
    pub use_originals: bool,
    // Import-language preference (Scryfall code): stamped onto cards at
    // decklist import and used to steer server-side resolution. Defaulted
    // on deserialize so an older frontend build that doesn't send it
    // doesn't wipe the setting.
    #[serde(default = "default_preferred_lang")]
    pub preferred_lang: String,
    // The import box's "All Languages" checkbox — best-effort matching
    // across languages instead of strictly preferred_lang.
    #[serde(default)]
    pub lang_any: bool,
    // Card order for the Decklist display and PDF/ZIP export output.
    // Opaque to Rust ('Manual' | 'Name' | 'Type' | 'Mana Value' | 'Color'
    // | 'Rarity' | 'Set' as far as the frontend is concerned). Defaulted
    // on deserialize so an older frontend build that doesn't send it
    // doesn't wipe the setting.
    #[serde(default = "default_sort_primary")]
    pub sort_primary: String,
    // That sort, descending. Ignored by Manual.
    #[serde(default)]
    pub sort_descending: bool,
    // Electronic cutter (registration marks for a cutting machine). All
    // defaulted on deserialize so a frontend build that predates cutters
    // can't wipe them. The strings are opaque here, like sort_primary.
    #[serde(default = "default_cutter")]
    pub cutter: String,
    #[serde(default = "default_cutter_mark_style")]
    pub cutter_mark_style: String,
    #[serde(default = "default_cutter_orientation")]
    pub cutter_orientation: String,
    #[serde(default = "default_cutter_inset_mm")]
    pub cutter_inset_mm: f64,
    #[serde(default)]
    pub hide_cutter_marks_front: bool,
    // Hidden on back pages by default, like the guide flags: marks only
    // matter on the side you cut from.
    #[serde(default = "default_true")]
    pub hide_cutter_marks_back: bool,
    // Export tab output options — see LEGACY_PROJECTS_COLUMNS. Defaulted
    // on deserialize so a frontend build that predates them can't wipe
    // them.
    #[serde(default = "default_export_image_format")]
    pub export_image_format: String,
    #[serde(default)]
    pub export_with_bleed: bool,
    #[serde(default = "default_export_bleed_mm")]
    pub export_bleed_mm: f64,
    #[serde(default)]
    pub export_use_card_names: bool,
    // The ZIP export's back rules — see LEGACY_PROJECTS_COLUMNS. Same
    // defaulting reason as the output options above.
    #[serde(default = "default_reverse_fill")]
    pub export_reverse_fill: String,
    #[serde(default = "default_true")]
    pub export_back_faces_as_reverse: bool,
    // How custom and MPC Fill art comes out when an upscale button asks
    // for it: "target" (each selected DPI it doesn't reach) or "native"
    // (the model's 4x, capped). The buttons decide whether; a stored "off"
    // from before they did reads as "target". Defaulted on deserialize so
    // a frontend build that predates it can't wipe it.
    #[serde(default = "default_custom_upscale")]
    pub custom_upscale: String,
    // The Decklist import toggle — see LEGACY_PROJECTS_COLUMNS. Defaulted
    // on deserialize for the same reason as custom_upscale.
    #[serde(default = "default_import_art_source")]
    pub import_art_source: String,
    // Guide styling — see LEGACY_PROJECTS_COLUMNS. Defaulted on deserialize
    // so a frontend build that predates them can't wipe them. A None page
    // width is stored as NULL and loads as the Card Guides' width.
    #[serde(default)]
    pub page_guide_width_pt: Option<f64>,
    #[serde(default = "default_card_guide_color")]
    pub card_guide_color: String,
    #[serde(default = "default_page_guide_color")]
    pub page_guide_color: String,
    #[serde(default = "default_guide_line")]
    pub card_guide_line: String,
    #[serde(default = "default_guide_line")]
    pub page_guide_line: String,
    #[serde(default = "default_card_guide_corners")]
    pub card_guide_corners: String,
    #[serde(default = "default_corner_radius")]
    pub corner_radius: String,
    #[serde(default = "default_custom_corner_radius_mm")]
    pub custom_corner_radius_mm: f64,
    #[serde(default)]
    pub card_guide_offset_mm: f64,
}

fn default_card_guide_color() -> String {
    "#00AA50".to_string()
}

fn default_page_guide_color() -> String {
    "#000000".to_string()
}

fn default_guide_line() -> String {
    "solid".to_string()
}

fn default_card_guide_corners() -> String {
    "square".to_string()
}

fn default_corner_radius() -> String {
    "modern".to_string()
}

fn default_custom_corner_radius_mm() -> f64 {
    2.5
}

fn default_import_art_source() -> String {
    "scryfall".to_string()
}

fn default_custom_upscale() -> String {
    "target".to_string()
}

/** A stored custom_upscale as the result mode it now means. */
fn custom_upscale_mode(stored: String) -> String {
    if stored == "native" {
        stored
    } else {
        default_custom_upscale()
    }
}

fn default_export_image_format() -> String {
    "jpg".to_string()
}

fn default_export_bleed_mm() -> f64 {
    3.0
}

fn default_cutter() -> String {
    "none".to_string()
}

fn default_cutter_mark_style() -> String {
    "three_point".to_string()
}

fn default_cutter_orientation() -> String {
    "portrait".to_string()
}

fn default_cutter_inset_mm() -> f64 {
    10.0
}

fn default_preferred_lang() -> String {
    "en".to_string()
}

fn default_sort_primary() -> String {
    "Name".to_string()
}

fn default_true() -> bool {
    true
}

fn default_reverse_fill() -> String {
    "back_image".to_string()
}

fn default_page_order() -> String {
    "duplex".to_string()
}

fn default_flip_edge() -> String {
    "long".to_string()
}

impl Default for ProjectSettings {
    fn default() -> Self {
        Self {
            model: "ultrasharp_v2".to_string(),
            dpi_targets: vec![1200],
            skip_existing: true,
            tile_size: 0,
            page_width_mm: 210.0,
            page_height_mm: 297.0,
            cols: 3,
            rows: 3,
            bleed_mm: 1.0,
            spacing_x_mm: 0.0,
            spacing_y_mm: 0.0,
            offset_x_mm: 0.0,
            offset_y_mm: 0.0,
            guide_width_pt: 0.75,
            guide_length_mm: 2.75,
            export_dpi: 1200,
            hide_card_guides_front: false,
            hide_page_guides_front: false,
            hide_card_guides_back: true,
            hide_page_guides_back: true,
            back_printing: false,
            back_faces_as_reverse: true,
            reverse_fill: default_reverse_fill(),
            page_order: default_page_order(),
            flip_edge: default_flip_edge(),
            back_offset_x_mm: 0.0,
            back_offset_y_mm: 0.0,
            back_image_id: None,
            preferred_dpi: None,
            preferred_model: None,
            use_originals: false,
            preferred_lang: default_preferred_lang(),
            lang_any: false,
            sort_primary: default_sort_primary(),
            sort_descending: false,
            cutter: default_cutter(),
            cutter_mark_style: default_cutter_mark_style(),
            cutter_orientation: default_cutter_orientation(),
            cutter_inset_mm: default_cutter_inset_mm(),
            hide_cutter_marks_front: false,
            hide_cutter_marks_back: true,
            export_image_format: default_export_image_format(),
            export_with_bleed: false,
            export_bleed_mm: default_export_bleed_mm(),
            export_use_card_names: false,
            export_reverse_fill: default_reverse_fill(),
            export_back_faces_as_reverse: true,
            custom_upscale: default_custom_upscale(),
            import_art_source: default_import_art_source(),
            page_guide_width_pt: None,
            card_guide_color: default_card_guide_color(),
            page_guide_color: default_page_guide_color(),
            card_guide_line: default_guide_line(),
            page_guide_line: default_guide_line(),
            card_guide_corners: default_card_guide_corners(),
            corner_radius: default_corner_radius(),
            custom_corner_radius_mm: default_custom_corner_radius_mm(),
            card_guide_offset_mm: 0.0,
        }
    }
}

#[derive(Debug, Serialize)]
pub struct CardRow {
    pub id: i64,
    pub sort_order: i64,
    pub original_import_line: String,
    pub quantity: Option<i64>,
    pub name: String,
    pub set_code: Option<String>,
    pub collector_number: Option<String>,
    pub scryfall_id: Option<String>,
    pub lang: Option<String>,
    pub printed_name: Option<String>,
    /// What a Universes Beyond printing calls the card instead (display
    /// only — see the column comment).
    pub flavor_name: Option<String>,
    /// The pinned printing's Scryfall rarity, for its set symbol's color.
    pub rarity: Option<String>,
    /// The front face's type line, mana value and color letters, for the
    /// Type, Mana Value and Color sorts (see the column comment).
    pub type_line: Option<String>,
    pub mana_value: Option<f64>,
    pub colors: Option<String>,
    /// Set instead of scryfall_id for a Custom Image card. The frontend
    /// keys off this to render a "Custom" chip in place of the printing
    /// picker, and — importantly — to skip the background re-resolve that
    /// would otherwise see a NULL scryfall_id and try to look the card up
    /// on Scryfall.
    pub custom_image_id: Option<i64>,
    /// The content hash of that image, joined in from the library. Carried
    /// alongside the local id because it is the identity the *server* uses
    /// (customs.identity_key / mergeCardStatus.cardIdentity), and deriving
    /// it in the frontend would mean a second lookup on every render.
    pub custom_hash: Option<String>,
    /// "inherit" | "blank" | "image" | "card" — see the back_mode column comment.
    /// Never NULL on the way out: an unset column reads as "inherit".
    pub back_mode: String,
    /// The back_images row this card prints when back_mode is "image".
    pub back_image_id: Option<i64>,
    /// That back's content hash, joined in from the library — the identity
    /// the server uses (back_hash on a deck entry), carried alongside the
    /// local id for the same reason custom_hash is.
    pub back_hash: Option<String>,
    /// The Back Card this card prints when back_mode is "card".
    pub back_card: Option<crate::face_art::ScryfallFaceSource>,
    /// The Back Card's art, when it doesn't print its own Scryfall face: a
    /// library image, or MPC Fill art chosen and not downloaded yet
    /// (face_art.rs). Always None without a Back Card.
    pub back_art: Option<crate::face_art::CardFaceArt>,
    /// Faces printed from a Custom Image instead of this printing's own
    /// art (face_art.rs). Empty for almost every card.
    pub face_art: Vec<crate::face_art::CardFaceArt>,
}

#[derive(Debug, Serialize)]
pub struct LoadedProject {
    pub id: i64,
    pub tag: String,
    pub name: String,
    pub import_decklist_text: String,
    pub settings: ProjectSettings,
    pub cards: Vec<CardRow>,
    pub created_at: String,
    pub updated_at: String,
}

// Import-dedup identity, most-specific-first: exact set/collector/lang
// when all are given (language is part of a printing's identity — the
// Italian and English Sol Ring of one set/collector are different cards
// in a deck), set/collector for the legacy lang-less parse path,
// name+collector for a set-less collector hint ("Sol Ring 263" — see
// parse_line), bare name otherwise. Same spirit as
// mergeCardStatus.ts::cardIdentity, plus the hint tier that only matters
// at import time.
fn entry_dedup_key(
    set_code: Option<&str>,
    collector_number: Option<&str>,
    name: &str,
    lang: Option<&str>,
) -> String {
    match (set_code, collector_number) {
        (Some(s), Some(c)) if !s.is_empty() && !c.is_empty() => match lang {
            Some(l) if !l.is_empty() => {
                format!("{}/{}/{}", s.to_lowercase(), c.to_lowercase(), l.to_lowercase())
            }
            _ => format!("{}/{}", s.to_lowercase(), c.to_lowercase()),
        },
        (_, Some(c)) if !c.is_empty() => {
            format!("name:{}/{}", name.to_lowercase(), c.to_lowercase())
        }
        _ => format!("name:{}", name.to_lowercase()),
    }
}

// Every key an already-stored card answers to — its own specific key plus
// every less-specific one. Needed because resolution *changes* a stored
// row's shape: a card imported as "4 Lightning Bolt" (name key only) gains
// set/collector when the resolve pins it, and without the broader keys
// re-pasting that same decklist line would no longer match the row it
// created and import a duplicate. The printed-name tiers exist for the
// same reason in the other direction: a row imported from a German line
// ends up storing the English name in `name` — the typed German text
// survives only as printed_name, so re-pasting it must match through that.
fn stored_card_dedup_keys(
    set_code: Option<&str>,
    collector_number: Option<&str>,
    name: &str,
    printed_name: Option<&str>,
    lang: Option<&str>,
    custom_image_id: Option<i64>,
) -> Vec<String> {
    // A custom card answers to exactly one key and none of the broader
    // ones. The wider tiers exist because resolution *changes* a Scryfall
    // row's shape over time; a custom card's identity is fixed at the
    // moment its bytes were hashed and never widens. Crucially this also
    // keeps a custom card named "Sol Ring" from contributing a `name:sol
    // ring` key that would silently swallow a real Sol Ring import.
    if let Some(id) = custom_image_id {
        return vec![format!("custom:{id}")];
    }
    let mut keys = Vec::new();
    let mut names = vec![name.to_lowercase()];
    if let Some(p) = printed_name.filter(|p| !p.is_empty()) {
        names.push(p.to_lowercase());
    }
    for n in &names {
        keys.push(format!("name:{n}"));
        if let Some(c) = collector_number.filter(|c| !c.is_empty()) {
            keys.push(format!("name:{n}/{}", c.to_lowercase()));
        }
    }
    if let (Some(s), Some(c)) = (
        set_code.filter(|s| !s.is_empty()),
        collector_number.filter(|c| !c.is_empty()),
    ) {
        // Both the lang-qualified key (what resolved imports ask with —
        // absent lang on old rows reads as English, the only language that
        // existed before lang was recorded) and the bare one (what the
        // legacy lang-less parse path asks with).
        let l = lang.filter(|l| !l.is_empty()).unwrap_or("en");
        keys.push(format!(
            "{}/{}/{}",
            s.to_lowercase(),
            c.to_lowercase(),
            l.to_lowercase()
        ));
        keys.push(format!("{}/{}", s.to_lowercase(), c.to_lowercase()));
    }
    keys
}

fn dpi_targets_from_text(text: &str) -> Vec<i64> {
    text.split(',')
        .filter_map(|s| s.trim().parse::<i64>().ok())
        .collect()
}

fn row_to_summary(row: &rusqlite::Row<'_>) -> rusqlite::Result<ProjectSummary> {
    Ok(ProjectSummary {
        id: row.get("id")?,
        tag: row.get("tag")?,
        name: row.get("name")?,
        updated_at: row.get("updated_at")?,
    })
}

fn cards_for_project(conn: &Connection, project_id: i64) -> Result<Vec<CardRow>, String> {
    let mut stmt = conn
        .prepare(
            "SELECT c.id, c.sort_order, c.original_import_line, c.quantity, c.name,
                    c.set_code, c.collector_number, c.scryfall_id, c.lang, c.printed_name,
                    c.custom_image_id, ci.content_hash, c.rarity,
                    c.back_mode, c.back_image_id, bi.content_hash, c.face_art,
                    c.flavor_name, c.back_card, c.back_art,
                    c.type_line, c.mana_value, c.colors
             FROM project_cards c
             LEFT JOIN custom_images ci ON ci.id = c.custom_image_id
             LEFT JOIN back_images bi ON bi.id = c.back_image_id
             WHERE c.project_id = ?1 ORDER BY c.sort_order ASC",
        )
        .map_err(|e| e.to_string())?;
    let mut face_art_cache = HashMap::new();
    let rows = stmt
        .query_map(params![project_id], |row| {
            let back_card = parse_back_card(row.get::<_, Option<String>>(18)?.as_deref());
            Ok((CardRow {
                id: row.get(0)?,
                sort_order: row.get(1)?,
                original_import_line: row.get(2)?,
                quantity: row.get(3)?,
                name: row.get(4)?,
                set_code: row.get(5)?,
                collector_number: row.get(6)?,
                scryfall_id: row.get(7)?,
                lang: row.get(8)?,
                printed_name: row.get(9)?,
                flavor_name: row.get(17)?,
                custom_image_id: row.get(10)?,
                custom_hash: row.get(11)?,
                rarity: row.get(12)?,
                type_line: row.get(20)?,
                mana_value: row.get(21)?,
                colors: row.get(22)?,
                back_mode: normalize_back_mode(row.get(13)?, row.get(14)?, back_card.is_some()),
                back_image_id: row.get(14)?,
                back_hash: row.get(15)?,
                back_card,
                back_art: None,
                face_art: Vec::new(),
            }, row.get::<_, Option<String>>(16)?, row.get::<_, Option<String>>(19)?))
        })
        .map_err(|e| e.to_string())?;
    let mut cards = Vec::new();
    for row in rows {
        let (mut card, raw_face_art, raw_back_art) = row.map_err(|e| e.to_string())?;
        if raw_back_art.is_some() && card.back_mode == "card" {
            card.back_art = crate::face_art::load_back_art(
                conn,
                raw_back_art.as_deref(),
                &mut face_art_cache,
            )?;
        }
        if raw_face_art.is_some() {
            card.face_art = crate::face_art::load_card_face_art(
                conn,
                raw_face_art.as_deref(),
                &mut face_art_cache,
            )?;
        }
        cards.push(card);
    }
    Ok(cards)
}

/// A settings JSON as stored, back to ProjectSettings. Applies the two
/// read-time rules the column store always applied, so a project loads the
/// same however its settings were saved: a custom_upscale other than
/// "native" reads as "target", and an unset Page Guide width reads as the
/// Card Guides' (never None on the way out, so the frontend always has a
/// number to show).
fn settings_from_json(json: &str, back_image_id: Option<i64>) -> Result<ProjectSettings, String> {
    let mut settings: ProjectSettings =
        serde_json::from_str(json).map_err(|e| format!("unreadable project settings: {e}"))?;
    settings.back_image_id = back_image_id;
    settings.custom_upscale = custom_upscale_mode(std::mem::take(&mut settings.custom_upscale));
    if settings.page_guide_width_pt.is_none() {
        settings.page_guide_width_pt = Some(settings.guide_width_pt);
    }
    Ok(settings)
}

/// ProjectSettings as stored in `projects.settings`: its JSON without
/// back_image_id, which is written to its own column.
fn settings_to_json(settings: &ProjectSettings) -> Result<String, String> {
    let mut value = serde_json::to_value(settings).map_err(|e| e.to_string())?;
    if let Some(fields) = value.as_object_mut() {
        fields.remove("back_image_id");
    }
    serde_json::to_string(&value).map_err(|e| e.to_string())
}

/// One project's settings, without its cards.
fn project_settings(conn: &Connection, project_id: i64) -> Result<ProjectSettings, String> {
    let (json, back_image_id): (String, Option<i64>) = conn
        .query_row(
            "SELECT settings, back_image_id FROM projects WHERE id = ?1",
            params![project_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .map_err(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => format!("project {project_id} not found"),
            other => other.to_string(),
        })?;
    settings_from_json(&json, back_image_id)
}

fn load_project(conn: &Connection, project_id: i64) -> Result<LoadedProject, String> {
    let (tag, name, import_decklist_text, created_at, updated_at): (
        String,
        String,
        String,
        String,
        String,
    ) = conn
        .query_row(
            "SELECT tag, name, import_decklist_text, created_at, updated_at
             FROM projects WHERE id = ?1",
            params![project_id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?)),
        )
        .map_err(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => format!("project {project_id} not found"),
            other => other.to_string(),
        })?;
    Ok(LoadedProject {
        id: project_id,
        tag,
        name,
        import_decklist_text,
        settings: project_settings(conn, project_id)?,
        cards: cards_for_project(conn, project_id)?,
        created_at,
        updated_at,
    })
}

/// A pre-JSON row's settings, read from its columns exactly as load_project
/// did before docs/adr/0013. Only convert_legacy_projects calls it, to build
/// each project's JSON and to check the JSON reads back the same.
fn legacy_settings_for_project(conn: &Connection, project_id: i64) -> Result<ProjectSettings, String> {
    struct Row {
        model: String,
        dpi_targets_text: String,
        skip_existing: bool,
        tile_size: i64,
        page_width_mm: f64,
        page_height_mm: f64,
        cols: i64,
        rows: i64,
        bleed_mm: f64,
        spacing_x_mm: f64,
        spacing_y_mm: f64,
        offset_x_mm: f64,
        offset_y_mm: f64,
        guide_width_pt: f64,
        guide_length_mm: f64,
        export_dpi: i64,
        hide_card_guides_front: bool,
        hide_page_guides_front: bool,
        hide_card_guides_back: bool,
        hide_page_guides_back: bool,
        back_printing: bool,
        back_faces_as_reverse: bool,
        reverse_fill: String,
        page_order: String,
        flip_edge: String,
        back_offset_x_mm: f64,
        back_offset_y_mm: f64,
        back_image_id: Option<i64>,
        preferred_dpi: Option<i64>,
        preferred_model: Option<String>,
        use_originals: bool,
        preferred_lang: String,
        lang_any: bool,
        sort_primary: String,
        sort_descending: bool,
        cutter: String,
        cutter_mark_style: String,
        cutter_orientation: String,
        cutter_inset_mm: f64,
        hide_cutter_marks_front: bool,
        hide_cutter_marks_back: bool,
        export_image_format: String,
        export_with_bleed: bool,
        export_bleed_mm: f64,
        export_reverse_fill: String,
        export_back_faces_as_reverse: bool,
        custom_upscale: String,
        import_art_source: String,
        page_guide_width_pt: Option<f64>,
        card_guide_color: String,
        page_guide_color: String,
        card_guide_line: String,
        page_guide_line: String,
        card_guide_corners: String,
        corner_radius: String,
        custom_corner_radius_mm: f64,
        card_guide_offset_mm: f64,
    }

    let loaded: Row = conn
        .query_row(
            "SELECT model, dpi_targets, skip_existing, tile_size,
                    page_width_mm, page_height_mm, cols, rows, bleed_mm, spacing_x_mm, spacing_y_mm,
                    offset_x_mm, offset_y_mm, guide_width_pt, guide_length_mm, export_dpi,
                    hide_card_guides_front, hide_page_guides_front,
                    hide_card_guides_back, hide_page_guides_back,
                    back_printing, back_faces_as_reverse, reverse_fill,
                    page_order, flip_edge,
                    back_offset_x_mm, back_offset_y_mm, back_image_id,
                    preferred_dpi, preferred_model, use_originals, preferred_lang, lang_any,
                    sort_primary, sort_descending,
                    cutter, cutter_mark_style, cutter_orientation, cutter_inset_mm,
                    hide_cutter_marks_front, hide_cutter_marks_back,
                    export_image_format, export_with_bleed, export_bleed_mm,
                    export_reverse_fill, export_back_faces_as_reverse,
                    custom_upscale, import_art_source,
                    page_guide_width_pt, card_guide_color, page_guide_color,
                    card_guide_line, page_guide_line, card_guide_corners,
                    corner_radius, custom_corner_radius_mm, card_guide_offset_mm
             FROM projects WHERE id = ?1",
            params![project_id],
            |row| {
                Ok(Row {
                    model: row.get("model")?,
                    dpi_targets_text: row.get("dpi_targets")?,
                    skip_existing: row.get("skip_existing")?,
                    tile_size: row.get("tile_size")?,
                    page_width_mm: row.get("page_width_mm")?,
                    page_height_mm: row.get("page_height_mm")?,
                    cols: row.get("cols")?,
                    rows: row.get("rows")?,
                    bleed_mm: row.get("bleed_mm")?,
                    spacing_x_mm: row.get("spacing_x_mm")?,
                    spacing_y_mm: row.get("spacing_y_mm")?,
                    offset_x_mm: row.get("offset_x_mm")?,
                    offset_y_mm: row.get("offset_y_mm")?,
                    guide_width_pt: row.get("guide_width_pt")?,
                    guide_length_mm: row.get("guide_length_mm")?,
                    export_dpi: row.get("export_dpi")?,
                    hide_card_guides_front: row.get("hide_card_guides_front")?,
                    hide_page_guides_front: row.get("hide_page_guides_front")?,
                    hide_card_guides_back: row.get("hide_card_guides_back")?,
                    hide_page_guides_back: row.get("hide_page_guides_back")?,
                    back_printing: row.get("back_printing")?,
                    back_faces_as_reverse: row.get("back_faces_as_reverse")?,
                    reverse_fill: row.get("reverse_fill")?,
                    page_order: row.get("page_order")?,
                    flip_edge: row.get("flip_edge")?,
                    back_offset_x_mm: row.get("back_offset_x_mm")?,
                    back_offset_y_mm: row.get("back_offset_y_mm")?,
                    back_image_id: row.get("back_image_id")?,
                    preferred_dpi: row.get("preferred_dpi")?,
                    preferred_model: row.get("preferred_model")?,
                    use_originals: row.get("use_originals")?,
                    preferred_lang: row.get("preferred_lang")?,
                    lang_any: row.get("lang_any")?,
                    sort_primary: row.get("sort_primary")?,
                    sort_descending: row.get("sort_descending")?,
                    cutter: row.get("cutter")?,
                    cutter_mark_style: row.get("cutter_mark_style")?,
                    cutter_orientation: row.get("cutter_orientation")?,
                    cutter_inset_mm: row.get("cutter_inset_mm")?,
                    hide_cutter_marks_front: row.get("hide_cutter_marks_front")?,
                    hide_cutter_marks_back: row.get("hide_cutter_marks_back")?,
                    export_image_format: row.get("export_image_format")?,
                    export_with_bleed: row.get("export_with_bleed")?,
                    export_bleed_mm: row.get("export_bleed_mm")?,
                    export_reverse_fill: row.get("export_reverse_fill")?,
                    export_back_faces_as_reverse: row.get("export_back_faces_as_reverse")?,
                    custom_upscale: custom_upscale_mode(row.get("custom_upscale")?),
                    import_art_source: row.get("import_art_source")?,
                    page_guide_width_pt: row.get("page_guide_width_pt")?,
                    card_guide_color: row.get("card_guide_color")?,
                    page_guide_color: row.get("page_guide_color")?,
                    card_guide_line: row.get("card_guide_line")?,
                    page_guide_line: row.get("page_guide_line")?,
                    card_guide_corners: row.get("card_guide_corners")?,
                    corner_radius: row.get("corner_radius")?,
                    custom_corner_radius_mm: row.get("custom_corner_radius_mm")?,
                    card_guide_offset_mm: row.get("card_guide_offset_mm")?,
                })
            },
        )
        .map_err(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => format!("project {project_id} not found"),
            other => other.to_string(),
        })?;

    Ok(ProjectSettings {
        model: loaded.model,
        dpi_targets: dpi_targets_from_text(&loaded.dpi_targets_text),
        skip_existing: loaded.skip_existing,
        tile_size: loaded.tile_size,
        page_width_mm: loaded.page_width_mm,
        page_height_mm: loaded.page_height_mm,
        cols: loaded.cols,
        rows: loaded.rows,
        bleed_mm: loaded.bleed_mm,
        spacing_x_mm: loaded.spacing_x_mm,
        spacing_y_mm: loaded.spacing_y_mm,
        offset_x_mm: loaded.offset_x_mm,
        offset_y_mm: loaded.offset_y_mm,
        guide_width_pt: loaded.guide_width_pt,
        guide_length_mm: loaded.guide_length_mm,
        export_dpi: loaded.export_dpi,
        hide_card_guides_front: loaded.hide_card_guides_front,
        hide_page_guides_front: loaded.hide_page_guides_front,
        hide_card_guides_back: loaded.hide_card_guides_back,
        hide_page_guides_back: loaded.hide_page_guides_back,
        back_printing: loaded.back_printing,
        back_faces_as_reverse: loaded.back_faces_as_reverse,
        reverse_fill: loaded.reverse_fill,
        page_order: loaded.page_order,
        flip_edge: loaded.flip_edge,
        back_offset_x_mm: loaded.back_offset_x_mm,
        back_offset_y_mm: loaded.back_offset_y_mm,
        back_image_id: loaded.back_image_id,
        preferred_dpi: loaded.preferred_dpi,
        preferred_model: loaded.preferred_model,
        use_originals: loaded.use_originals,
        preferred_lang: loaded.preferred_lang,
        lang_any: loaded.lang_any,
        sort_primary: loaded.sort_primary,
        sort_descending: loaded.sort_descending,
        cutter: loaded.cutter,
        cutter_mark_style: loaded.cutter_mark_style,
        cutter_orientation: loaded.cutter_orientation,
        cutter_inset_mm: loaded.cutter_inset_mm,
        hide_cutter_marks_front: loaded.hide_cutter_marks_front,
        hide_cutter_marks_back: loaded.hide_cutter_marks_back,
        export_image_format: loaded.export_image_format,
        export_with_bleed: loaded.export_with_bleed,
        export_bleed_mm: loaded.export_bleed_mm,
        export_use_card_names: false,
        export_reverse_fill: loaded.export_reverse_fill,
        export_back_faces_as_reverse: loaded.export_back_faces_as_reverse,
        custom_upscale: loaded.custom_upscale,
        import_art_source: loaded.import_art_source,
        // Never None on the way out, so the frontend always has a
        // number to show: unset means "the Card Guides' width".
        page_guide_width_pt: Some(
            loaded.page_guide_width_pt.unwrap_or(loaded.guide_width_pt),
        ),
        card_guide_color: loaded.card_guide_color,
        page_guide_color: loaded.page_guide_color,
        card_guide_line: loaded.card_guide_line,
        page_guide_line: loaded.page_guide_line,
        card_guide_corners: loaded.card_guide_corners,
        corner_radius: loaded.corner_radius,
        custom_corner_radius_mm: loaded.custom_corner_radius_mm,
        card_guide_offset_mm: loaded.card_guide_offset_mm,
    })
}

/// INSERTs a project row and returns its id. The tag is minted by the
/// INSERT itself, so a Project's row and its tag are always born together
/// — named or not. Callers map the UNIQUE violation, since what a
/// duplicate name means differs between them.
fn insert_project(conn: &Connection, name: &str) -> rusqlite::Result<i64> {
    let now = now_timestamp();
    // The app default Back Image is COPIED here, once, and then belongs to
    // the project. Changing the default later never reaches back into
    // existing projects: a project you printed last month has to print
    // identically today, and a live-following default would silently
    // change the output of every project that never made a choice.
    //
    // Read directly rather than through back_images.rs to keep this a
    // plain rusqlite call inside the same transaction as the INSERT.
    let default_back: Option<i64> = conn
        .query_row(
            "SELECT value FROM app_settings WHERE key = 'default_back_image_id'",
            [],
            |row| row.get::<_, String>(0),
        )
        .optional()?
        .and_then(|v| v.parse::<i64>().ok());
    // Every setting is written here, from ProjectSettings::default(), rather
    // than left to a column default: the frontend writes its own defaults
    // straight after, but a row is never without a full settings blob.
    let settings = settings_to_json(&ProjectSettings::default())
        .map_err(|e| rusqlite::Error::ToSqlConversionFailure(e.into()))?;
    conn.execute(
        "INSERT INTO projects (tag, name, import_decklist_text, settings, back_image_id,
                               created_at, updated_at)
         VALUES (lower(hex(randomblob(16))), ?1, '', ?2, ?3, ?4, ?4)",
        params![name, settings, default_back, now],
    )?;
    Ok(conn.last_insert_rowid())
}

fn summary_for_id(conn: &Connection, project_id: i64) -> Result<ProjectSummary, String> {
    conn.query_row(
        "SELECT id, tag, name, updated_at FROM projects WHERE id = ?1",
        params![project_id],
        row_to_summary,
    )
    .map_err(|e| e.to_string())
}

// --- The Unnamed Project --------------------------------------------------
//
// An Unnamed Project is an ordinary `projects` row whose name is the empty
// string — one concept in two states, not a second noun. Naming it *is*
// saving it, and because promotion is an UPDATE (see update_project below)
// the tag it was born with survives, along with everything the generation
// server has already produced under that tag.
//
// At most one can exist: `name TEXT NOT NULL UNIQUE` (:22) means `''`
// belongs to exactly one row, so the invariant is the schema's job rather
// than a convention. See docs — .scratch/optional-projects/decisions/01.

/// The id of the Unnamed Project row, creating it if there isn't one.
///
/// Deliberately *not* called from `open_db` — that runs on every command
/// and must not write. Creation happens lazily, on the write paths that
/// actually need a row (first decklist import, first settings change), so
/// an app installed and never used holds no row at all.
///
/// Named `_id` rather than sharing the command's name below, which returns
/// the whole summary because the frontend needs the tag too.
pub(crate) fn get_or_create_unnamed_project_id(conn: &Connection) -> Result<i64, String> {
    if let Some(id) = unnamed_project_id(conn)? {
        return Ok(id);
    }
    // The same INSERT a named Project gets, tag included: an Unnamed
    // Project is a full-fledged row, not a stub to be filled in later.
    match insert_project(conn, "") {
        Ok(id) => Ok(id),
        // Losing a race is a normal outcome, not an error to show. Tauri
        // commands run on a threadpool, each on its own connection, so two
        // callers that both need the row (a first decklist import and a
        // settings write, say) can both find nothing and both INSERT. The
        // schema settles it — `name TEXT NOT NULL UNIQUE` means the loser
        // gets a UNIQUE violation — and what the loser wanted is exactly
        // what the winner just created, so re-read and take it. Only a
        // failure with no row behind it reaches the user.
        Err(insert_err) => match unnamed_project_id(conn) {
            Ok(Some(id)) => Ok(id),
            _ => Err(insert_err.to_string()),
        },
    }
}

fn unnamed_project_id(conn: &Connection) -> Result<Option<i64>, String> {
    conn.query_row("SELECT id FROM projects WHERE name = ''", [], |row| row.get(0))
        .optional()
        .map_err(|e| e.to_string())
}

/// Deletes the Unnamed Project row if there is one, handing back its tag so
/// the caller can discard the generation server's records for it too.
/// `None` when no such row existed.
///
/// Deliberately *not* get_or_create: this is called to clear the way for a
/// blank slate (New, from a named Project), and creating a row just to
/// delete it would mint and strand a tag on every click.
fn discard_unnamed_project_row(conn: &Connection) -> Result<Option<String>, String> {
    let found: Option<(i64, String)> = conn
        .query_row("SELECT id, tag FROM projects WHERE name = ''", [], |row| {
            Ok((row.get(0)?, row.get(1)?))
        })
        .optional()
        .map_err(|e| e.to_string())?;
    let Some((id, tag)) = found else {
        return Ok(None);
    };
    delete_project_row(conn, id)?;
    Ok(Some(tag))
}

// --- Tauri commands -------------------------------------------------------

/// Returns the Unnamed Project, creating it on first call. The frontend
/// needs both the id and the tag before it can import or generate, so this
/// hands back the whole summary rather than just the id.
#[tauri::command]
pub fn get_or_create_unnamed_project(app: AppHandle) -> Result<ProjectSummary, String> {
    let conn = open_db(&app)?;
    let id = get_or_create_unnamed_project_id(&conn)?;
    summary_for_id(&conn, id)
}

/// Throws away the Unnamed Project row if one exists, returning its tag (so
/// the caller can discard that tag's generation records) or `None` when
/// there was nothing to throw away.
///
/// What "New" needs when it is *not* itself the discard — i.e. from a named
/// Project. Detaching alone isn't a blank slate: an Unnamed Project row can
/// already exist, and get_or_create would hand that row — its cards, its
/// tag — to the supposedly new project at its first write.
#[tauri::command]
pub fn discard_unnamed_project(app: AppHandle) -> Result<Option<String>, String> {
    let conn = open_db(&app)?;
    discard_unnamed_project_row(&conn)
}

fn create_project_row(conn: &Connection, name: &str) -> Result<ProjectSummary, String> {
    let trimmed = name.trim();
    // Kept as-is now that update_project accepts `''`: nothing should reach
    // an Unnamed Project through create_project, which always INSERTs and
    // would therefore mint a second tag.
    if trimmed.is_empty() {
        return Err("Project name is required.".to_string());
    }
    let id = insert_project(conn, trimmed).map_err(|e| {
        if e.to_string().contains("UNIQUE") {
            format!("A project named {trimmed:?} already exists.")
        } else {
            e.to_string()
        }
    })?;
    summary_for_id(conn, id)
}

#[tauri::command]
pub fn create_project(app: AppHandle, name: String) -> Result<ProjectSummary, String> {
    let conn = open_db(&app)?;
    create_project_row(&conn, &name)
}

fn list_project_summaries(conn: &Connection) -> Result<Vec<ProjectSummary>, String> {
    let mut stmt = conn
        // `WHERE name <> ''` hides the Unnamed Project from the picker,
        // where it would otherwise show as a blank entry. Nothing in the
        // schema enforces this — any future query that lists or counts
        // projects needs the same clause. It is the one part of the
        // Unnamed Project design carried by convention.
        .prepare(
            "SELECT id, tag, name, updated_at FROM projects
             WHERE name <> '' ORDER BY updated_at DESC",
        )
        .map_err(|e| e.to_string())?;
    let rows = stmt
        .query_map([], row_to_summary)
        .map_err(|e| e.to_string())?;
    rows.collect::<Result<Vec<_>, _>>().map_err(|e| e.to_string())
}

#[tauri::command]
pub fn list_projects(app: AppHandle) -> Result<Vec<ProjectSummary>, String> {
    let conn = open_db(&app)?;
    list_project_summaries(&conn)
}

#[tauri::command]
pub fn get_project(app: AppHandle, project_id: i64) -> Result<LoadedProject, String> {
    let conn = open_db(&app)?;
    load_project(&conn, project_id)
}

/// Writes a project's name and settings. This is also the promotion path:
/// naming an Unnamed Project is an ordinary `UPDATE ... SET name = ?` that
/// never touches `tag`, so images already generated stay attached.
///
/// An empty name is accepted — the Unnamed Project has to be writable
/// before it is named. The UNIQUE constraint still does the collision
/// check, which is why there is no second one here.
///
/// It never *un-names* a project, though: a blank name leaves the stored
/// one alone (matching the frontend, where clearing the field reverts on
/// blur) rather than being rejected, so the settings half of the write
/// still lands. Blanking a named project would either drop it out of the
/// picker for good — `list_project_summaries` filters `WHERE name <> ''`,
/// and nothing else offers a route back to a row by id — or, with an
/// Unnamed Project present, fail the UNIQUE constraint and report the
/// nonsense `A project named "" already exists.`. Deleting is the gesture
/// for getting rid of a project.
fn update_project_row(
    conn: &Connection,
    project_id: i64,
    name: &str,
    settings: &ProjectSettings,
) -> Result<ProjectSummary, String> {
    let trimmed = name.trim();
    let now = now_timestamp();
    conn.execute(
        // The CASE is the "never un-name" rule above, done in SQL so it
        // needs no read-modify-write of its own: for the Unnamed Project
        // `name` is already `''`, so keeping it is the same as writing it.
        "UPDATE projects SET name = CASE WHEN :name <> '' THEN :name ELSE name END,
                settings = :settings, back_image_id = :back_image_id, updated_at = :now
         WHERE id = :id",
        rusqlite::named_params! {
            ":name": trimmed,
            ":settings": settings_to_json(settings)?,
            ":back_image_id": settings.back_image_id,
            ":now": now,
            ":id": project_id,
        },
    )
    .map_err(|e| {
        if e.to_string().contains("UNIQUE") {
            format!("A project named {trimmed:?} already exists.")
        } else {
            e.to_string()
        }
    })?;
    summary_for_id(conn, project_id)
}

#[tauri::command]
pub fn update_project(
    app: AppHandle,
    project_id: i64,
    name: String,
    settings: ProjectSettings,
) -> Result<ProjectSummary, String> {
    let conn = open_db(&app)?;
    update_project_row(&conn, project_id, &name, &settings)
}

fn delete_project_row(conn: &Connection, project_id: i64) -> Result<(), String> {
    conn.execute("DELETE FROM projects WHERE id = ?1", params![project_id])
        .map_err(|e| e.to_string())?;
    crate::card_placements::delete_for_project(conn, project_id)?;
    Ok(())
}

#[tauri::command]
pub fn delete_project(app: AppHandle, project_id: i64) -> Result<(), String> {
    let conn = open_db(&app)?;
    delete_project_row(&conn, project_id)
}

#[tauri::command]
pub fn clear_all_projects(app: AppHandle) -> Result<(), String> {
    let conn = open_db(&app)?;
    conn.execute("DELETE FROM projects", []).map_err(|e| e.to_string())?;
    conn.execute("DELETE FROM card_placements", []).map_err(|e| e.to_string())?;
    Ok(())
}

/// Adds new card lines from `text` to this project's existing card list —
/// additive, like the old server-side "/import" endpoint, not a replace.
/// A parsed entry is skipped if its entry_dedup_key (set+collector, then
/// name+collector hint, then name) matches an existing card — which
/// answers to every key tier it satisfies, see stored_card_dedup_keys —
/// or an earlier entry in this very same paste. No Scryfall call
/// here (that's /api/resolve's job, on demand, against the generation
/// server). import_decklist_text is still overwritten to the latest
/// pasted text — it's just a convenience mirror of "what did I last paste
/// into this box", not the canonical card list; project_cards is that.
///
/// `&mut Connection` rather than `&Connection` because the whole import is
/// one transaction, and rusqlite takes the connection exclusively for it.
fn import_decklist_into(
    conn: &mut Connection,
    project_id: i64,
    text: &str,
) -> Result<Vec<CardRow>, String> {
    let entries = parse_decklist_text(text);
    let now = now_timestamp();

    let tx = conn.transaction().map_err(|e| e.to_string())?;
    tx.execute(
        "UPDATE projects SET import_decklist_text = ?1, updated_at = ?2 WHERE id = ?3",
        params![text, now, project_id],
    )
    .map_err(|e| e.to_string())?;

    // New cards are stamped with the project's language preference so
    // resolution (server-side, local-corpus-first) can look for that
    // language instead of defaulting to English. scryfall_id stays NULL
    // until the post-import resolve pins each card to an exact printing.
    let preferred_lang = project_settings(&tx, project_id)?.preferred_lang;

    let mut seen_keys: HashSet<String> = HashSet::new();
    let mut next_sort_order: i64 = 0;
    {
        let mut stmt = tx
            .prepare(
                "SELECT sort_order, name, set_code, collector_number, printed_name, lang,
                        custom_image_id, back_mode = 'card' AND back_card IS NOT NULL
                 FROM project_cards WHERE project_id = ?1",
            )
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map(params![project_id], |row| {
                let sort_order: i64 = row.get(0)?;
                let has_back_card: Option<bool> = row.get(7)?;
                let name: String = row.get(1)?;
                let set_code: Option<String> = row.get(2)?;
                let collector_number: Option<String> = row.get(3)?;
                let printed_name: Option<String> = row.get(4)?;
                let lang: Option<String> = row.get(5)?;
                let custom_image_id: Option<i64> = row.get(6)?;
                Ok((
                    sort_order,
                    name,
                    set_code,
                    collector_number,
                    printed_name,
                    lang,
                    custom_image_id,
                    has_back_card.unwrap_or(false),
                ))
            })
            .map_err(|e| e.to_string())?;
        for row in rows {
            let (
                sort_order,
                name,
                set_code,
                collector_number,
                printed_name,
                lang,
                custom_image_id,
                has_back_card,
            ) = row.map_err(|e| e.to_string())?;
            next_sort_order = next_sort_order.max(sort_order + 1);
            // The back is part of a card's identity (docs/adr/0011): a
            // pasted line carries none, so a row with a Back Card is a
            // different card and never stands in for it.
            if has_back_card {
                continue;
            }
            seen_keys.extend(stored_card_dedup_keys(
                set_code.as_deref(),
                collector_number.as_deref(),
                &name,
                printed_name.as_deref(),
                lang.as_deref(),
                custom_image_id,
            ));
        }
    }

    for entry in &entries {
        let key = entry_dedup_key(entry.set_code.as_deref(), entry.collector_number.as_deref(), &entry.name, None);
        // HashSet::insert returns false when the key was already present
        // — covers both "already an existing card" and "duplicated within
        // this same paste" in one check.
        if !seen_keys.insert(key) {
            continue;
        }
        tx.execute(
            "INSERT INTO project_cards
             (project_id, sort_order, original_import_line, quantity, name, set_code, collector_number, lang)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                project_id,
                next_sort_order,
                entry.raw_line,
                entry.quantity,
                entry.name,
                entry.set_code,
                entry.collector_number,
                preferred_lang,
            ],
        )
        .map_err(|e| e.to_string())?;
        next_sort_order += 1;
    }
    tx.commit().map_err(|e| e.to_string())?;

    cards_for_project(conn, project_id)
}

#[tauri::command]
pub fn import_decklist_text(
    app: AppHandle,
    project_id: i64,
    text: String,
) -> Result<Vec<CardRow>, String> {
    let mut conn = open_db(&app)?;
    import_decklist_into(&mut conn, project_id, &text)
}

/// Parse only — no DB writes. The first half of the resolve-gated import:
/// the frontend parses here, resolves the entries against the generation
/// server, and then persists only the successes via import_resolved_cards.
#[tauri::command]
pub fn parse_decklist(text: String) -> Vec<DeckEntry> {
    parse_decklist_text(&text)
}

/// One card as it arrives from a successful strict resolve — fully pinned.
#[derive(Debug, Clone, Deserialize)]
pub struct ResolvedImportCard {
    pub raw_line: String,
    pub quantity: i64,
    pub name: String,
    #[serde(default)]
    pub printed_name: Option<String>,
    #[serde(default)]
    pub flavor_name: Option<String>,
    pub set_code: String,
    pub collector_number: String,
    pub scryfall_id: String,
    pub lang: String,
    /// Absent from servers that predate rarity on resolve results.
    #[serde(default)]
    pub rarity: Option<String>,
}

/// The second half of the resolve-gated import: inserts already-resolved
/// cards in one transaction, deduped against the project's existing rows
/// (and within the batch) via the same key scheme import_decklist_into
/// uses — the set/collector tier is always available here since every row
/// arrives pinned. Also mirrors the pasted text onto the project like the
/// legacy import did. Returns the project's full card list.
fn import_resolved_cards_into(
    conn: &mut Connection,
    project_id: i64,
    text: &str,
    cards: &[ResolvedImportCard],
) -> Result<Vec<CardRow>, String> {
    let now = now_timestamp();
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    tx.execute(
        "UPDATE projects SET import_decklist_text = ?1, updated_at = ?2 WHERE id = ?3",
        params![text, now, project_id],
    )
    .map_err(|e| e.to_string())?;

    // Every key a card already in the deck answers to, and the row an
    // import of it adds its quantity to. Where rows share a key, a plain
    // row (no face art) wins, then the earliest: a card added from the MPC
    // Fill tab with art on its face is a card of its own, and must not
    // soak up a plain line of the same card. A row with a Back Card is
    // left out altogether: the back is part of a card's identity
    // (docs/adr/0011), and an imported line carries none.
    let mut row_for_key: HashMap<String, (bool, i64, i64)> = HashMap::new();
    let mut next_sort_order: i64 = tx
        .query_row(
            "SELECT COALESCE(MAX(sort_order) + 1, 0) FROM project_cards WHERE project_id = ?1",
            params![project_id],
            |row| row.get(0),
        )
        .map_err(|e| e.to_string())?;
    {
        let mut stmt = tx
            .prepare(
                "SELECT id, sort_order, name, set_code, collector_number, printed_name, lang,
                        custom_image_id, face_art
                 FROM project_cards
                 WHERE project_id = ?1
                   AND NOT COALESCE(back_mode = 'card' AND back_card IS NOT NULL, 0)",
            )
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map(params![project_id], |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, Option<String>>(3)?,
                    row.get::<_, Option<String>>(4)?,
                    row.get::<_, Option<String>>(5)?,
                    row.get::<_, Option<String>>(6)?,
                    row.get::<_, Option<i64>>(7)?,
                    row.get::<_, Option<String>>(8)?,
                ))
            })
            .map_err(|e| e.to_string())?;
        for row in rows {
            let (
                id,
                sort_order,
                name,
                set_code,
                collector_number,
                printed_name,
                lang,
                custom_image_id,
                face_art,
            ) = row.map_err(|e| e.to_string())?;
            // (has face art, sort order, id): the smallest is preferred.
            let rank = (crate::face_art::has_face_art(face_art.as_deref()), sort_order, id);
            for key in stored_card_dedup_keys(
                set_code.as_deref(),
                collector_number.as_deref(),
                &name,
                printed_name.as_deref(),
                lang.as_deref(),
                custom_image_id,
            ) {
                row_for_key
                    .entry(key)
                    .and_modify(|best| {
                        if rank < *best {
                            *best = rank;
                        }
                    })
                    .or_insert(rank);
            }
            next_sort_order = next_sort_order.max(sort_order + 1);
        }
    }

    for card in cards {
        let key = entry_dedup_key(Some(&card.set_code), Some(&card.collector_number), &card.name, Some(&card.lang));
        // Already in the deck (or earlier in this same list): the line's
        // copies add to that card.
        if let Some(&(_, _, id)) = row_for_key.get(&key) {
            tx.execute(
                "UPDATE project_cards SET quantity = COALESCE(quantity, 1) + ?1 WHERE id = ?2",
                params![card.quantity.max(1), id],
            )
            .map_err(|e| e.to_string())?;
            continue;
        }
        tx.execute(
            "INSERT INTO project_cards
             (project_id, sort_order, original_import_line, quantity, name, printed_name,
              set_code, collector_number, scryfall_id, lang, rarity, flavor_name)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
            params![
                project_id,
                next_sort_order,
                card.raw_line,
                card.quantity.max(1),
                card.name,
                card.printed_name,
                card.set_code,
                card.collector_number,
                card.scryfall_id,
                card.lang,
                card.rarity,
                card.flavor_name,
            ],
        )
        .map_err(|e| e.to_string())?;
        let id = tx.last_insert_rowid();
        let rank = (false, next_sort_order, id);
        for key in std::iter::once(key).chain(stored_card_dedup_keys(
            Some(&card.set_code),
            Some(&card.collector_number),
            &card.name,
            card.printed_name.as_deref(),
            Some(&card.lang),
            None,
        )) {
            row_for_key.entry(key).or_insert(rank);
        }
        next_sort_order += 1;
    }
    tx.commit().map_err(|e| e.to_string())?;

    cards_for_project(conn, project_id)
}

/// Put a library image on one face of a resolved Scryfall card, as a new
/// card appended after the rest — never onto a card already in the
/// project, which keeps its own art (a plain row of the printing, or one
/// printing other art). Only a card already printing this very image on
/// this face is reused, unchanged.
/// What the MPC Fill tab's "Add to Deck" does, so a downloaded piece of
/// MPC art enters a deck the way a printing-picker pick would — with the
/// card's printing, faces and back behind it — rather than as a custom
/// card named after the image. One transaction: no card without its art.
fn add_card_with_face_art_into(
    conn: &mut Connection,
    project_id: i64,
    card: &ResolvedImportCard,
    face: u8,
    total_faces: u8,
    custom_image_id: i64,
) -> Result<Vec<CardRow>, String> {
    let now = now_timestamp();
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    tx.execute(
        "UPDATE projects SET updated_at = ?1 WHERE id = ?2",
        params![now, project_id],
    )
    .map_err(|e| e.to_string())?;
    // Only a row already printing this very image on this face is the
    // same card: any other row of the printing (plain, or with other art)
    // is left alone, and the art becomes a card of its own.
    let existing: Option<i64> = {
        let mut stmt = tx
            .prepare(
                "SELECT id, face_art FROM project_cards
                 WHERE project_id = ?1 AND custom_image_id IS NULL
                   AND set_code = ?2 AND collector_number = ?3 AND COALESCE(lang, 'en') = ?4
                 ORDER BY sort_order",
            )
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map(
                params![project_id, card.set_code, card.collector_number, card.lang],
                |row| Ok((row.get::<_, i64>(0)?, row.get::<_, Option<String>>(1)?)),
            )
            .map_err(|e| e.to_string())?;
        let mut found = None;
        for row in rows {
            let (id, raw) = row.map_err(|e| e.to_string())?;
            if crate::face_art::prints_image_on_face(raw.as_deref(), face, custom_image_id) {
                found = Some(id);
                break;
            }
        }
        found
    };
    let card_id = match existing {
        Some(id) => id,
        None => {
            let next_sort_order: i64 = tx
                .query_row(
                    "SELECT COALESCE(MAX(sort_order) + 1, 0) FROM project_cards WHERE project_id = ?1",
                    params![project_id],
                    |row| row.get(0),
                )
                .map_err(|e| e.to_string())?;
            tx.execute(
                "INSERT INTO project_cards
                 (project_id, sort_order, original_import_line, quantity, name, printed_name,
                  set_code, collector_number, scryfall_id, lang, rarity, flavor_name)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
                params![
                    project_id,
                    next_sort_order,
                    card.raw_line,
                    card.quantity.max(1),
                    card.name,
                    card.printed_name,
                    card.set_code,
                    card.collector_number,
                    card.scryfall_id,
                    card.lang,
                    card.rarity,
                    card.flavor_name,
                ],
            )
            .map_err(|e| e.to_string())?;
            tx.last_insert_rowid()
        }
    };
    crate::face_art::set_card_face_art_row(&tx, card_id, face, total_faces, custom_image_id)?;
    tx.commit().map_err(|e| e.to_string())?;
    cards_for_project(conn, project_id)
}

#[tauri::command]
pub fn add_card_with_face_art(
    app: AppHandle,
    project_id: i64,
    card: ResolvedImportCard,
    face: u8,
    total_faces: u8,
    custom_image_id: i64,
) -> Result<Vec<CardRow>, String> {
    let mut conn = open_db(&app)?;
    add_card_with_face_art_into(&mut conn, project_id, &card, face, total_faces, custom_image_id)
}

/// Add one project card per Custom Image, appended after whatever is
/// already in the project.
///
/// Deliberately NOT resolve-gated, unlike every other way a card enters a
/// project: there is nothing to resolve. That makes this the one import
/// path that works with no generation server reachable at all, which is
/// the point — dropping images onto a project should not require a server
/// that is only needed later, to upscale or export.
///
/// Re-adding an image already in this project is a no-op rather than a
/// second row (the library is content-addressed, so dropping the same file
/// twice is the same image); the user raises the count with the quantity
/// stepper instead.
fn add_custom_cards_into(
    conn: &mut Connection,
    project_id: i64,
    custom_image_ids: &[i64],
) -> Result<Vec<CardRow>, String> {
    let now = now_timestamp();
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    tx.execute(
        "UPDATE projects SET updated_at = ?1 WHERE id = ?2",
        params![now, project_id],
    )
    .map_err(|e| e.to_string())?;

    let mut existing: HashSet<i64> = HashSet::new();
    let mut next_sort_order: i64 = 0;
    {
        let mut stmt = tx
            .prepare(
                "SELECT sort_order, custom_image_id FROM project_cards WHERE project_id = ?1",
            )
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map(params![project_id], |row| {
                Ok((row.get::<_, i64>(0)?, row.get::<_, Option<i64>>(1)?))
            })
            .map_err(|e| e.to_string())?;
        for row in rows {
            let (sort_order, custom_image_id) = row.map_err(|e| e.to_string())?;
            if let Some(id) = custom_image_id {
                existing.insert(id);
            }
            next_sort_order = next_sort_order.max(sort_order + 1);
        }
    }

    for id in custom_image_ids {
        if !existing.insert(*id) {
            continue;
        }
        // The label is the filename stem (custom_images::label_from_filename)
        // and becomes the card name. Read from the library rather than
        // passed in, so a rename in the Customs tab is what a newly added
        // card picks up.
        let label: Option<String> = tx
            .query_row(
                "SELECT label FROM custom_images WHERE id = ?1",
                params![id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|e| e.to_string())?;
        let Some(label) = label else {
            // Silently skipped rather than failing the batch: the only way
            // to get here is a delete racing this add, and dropping one
            // image from a multi-file drop beats rejecting all of them.
            continue;
        };
        tx.execute(
            "INSERT INTO project_cards
             (project_id, sort_order, original_import_line, quantity, name, custom_image_id)
             VALUES (?1, ?2, ?3, 1, ?4, ?5)",
            params![project_id, next_sort_order, label, label, id],
        )
        .map_err(|e| e.to_string())?;
        next_sort_order += 1;
    }
    tx.commit().map_err(|e| e.to_string())?;

    cards_for_project(conn, project_id)
}

#[tauri::command]
pub fn add_custom_cards(
    app: AppHandle,
    project_id: i64,
    custom_image_ids: Vec<i64>,
) -> Result<Vec<CardRow>, String> {
    let mut conn = open_db(&app)?;
    add_custom_cards_into(&mut conn, project_id, &custom_image_ids)
}

/// One line of an MPC Autofill order: a custom front, how many copies,
/// and the Reverse those copies print with.
#[derive(Debug, Clone, Deserialize)]
pub struct CustomCardItem {
    pub custom_image_id: i64,
    pub quantity: i64,
    pub back_mode: String,
    pub back_image_id: Option<i64>,
}

/// Add an imported order's cards to a project. Unlike add_custom_cards,
/// one image can take several rows here, one per distinct Reverse (an
/// order can print the same front over two different backs); a line that
/// matches an existing row's image and Reverse adds its copies to that
/// row instead of making another.
fn add_custom_cards_with_backs_into(
    conn: &mut Connection,
    project_id: i64,
    items: &[CustomCardItem],
) -> Result<Vec<CardRow>, String> {
    for item in items {
        if !BACK_MODES.contains(&item.back_mode.as_str()) {
            return Err(format!("Unknown back mode {:?}.", item.back_mode));
        }
        if (item.back_mode == "image") != item.back_image_id.is_some() {
            return Err("A card's own back needs exactly one back image.".to_string());
        }
    }
    let now = now_timestamp();
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    tx.execute(
        "UPDATE projects SET updated_at = ?1 WHERE id = ?2",
        params![now, project_id],
    )
    .map_err(|e| e.to_string())?;
    let mut next_sort_order: i64 = tx
        .query_row(
            "SELECT COALESCE(MAX(sort_order) + 1, 0) FROM project_cards WHERE project_id = ?1",
            params![project_id],
            |row| row.get(0),
        )
        .map_err(|e| e.to_string())?;

    for item in items {
        let quantity = item.quantity.max(1);
        let existing: Option<i64> = tx
            .query_row(
                "SELECT id FROM project_cards
                 WHERE project_id = ?1 AND custom_image_id = ?2
                   AND back_mode = ?3 AND back_image_id IS ?4
                 ORDER BY sort_order LIMIT 1",
                params![project_id, item.custom_image_id, item.back_mode, item.back_image_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|e| e.to_string())?;
        if let Some(card_id) = existing {
            tx.execute(
                "UPDATE project_cards SET quantity = COALESCE(quantity, 1) + ?1 WHERE id = ?2",
                params![quantity, card_id],
            )
            .map_err(|e| e.to_string())?;
            continue;
        }
        let label: Option<String> = tx
            .query_row(
                "SELECT label FROM custom_images WHERE id = ?1",
                params![item.custom_image_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|e| e.to_string())?;
        let Some(label) = label else {
            continue;
        };
        tx.execute(
            "INSERT INTO project_cards
             (project_id, sort_order, original_import_line, quantity, name, custom_image_id,
              back_mode, back_image_id)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                project_id,
                next_sort_order,
                label,
                quantity,
                label,
                item.custom_image_id,
                item.back_mode,
                item.back_image_id,
            ],
        )
        .map_err(|e| e.to_string())?;
        next_sort_order += 1;
    }
    tx.commit().map_err(|e| e.to_string())?;
    cards_for_project(conn, project_id)
}

#[tauri::command]
pub fn add_custom_cards_with_backs(
    app: AppHandle,
    project_id: i64,
    items: Vec<CustomCardItem>,
) -> Result<Vec<CardRow>, String> {
    let mut conn = open_db(&app)?;
    add_custom_cards_with_backs_into(&mut conn, project_id, &items)
}

#[tauri::command]
pub fn import_resolved_cards(
    app: AppHandle,
    project_id: i64,
    text: String,
    cards: Vec<ResolvedImportCard>,
) -> Result<Vec<CardRow>, String> {
    let mut conn = open_db(&app)?;
    import_resolved_cards_into(&mut conn, project_id, &text, &cards)
}

#[tauri::command]
pub fn remove_card(app: AppHandle, card_id: i64) -> Result<(), String> {
    let conn = open_db(&app)?;
    conn.execute("DELETE FROM project_cards WHERE id = ?1", params![card_id])
        .map_err(|e| e.to_string())?;
    crate::card_placements::delete_for_card(&conn, card_id)?;
    Ok(())
}

#[tauri::command]
pub fn set_card_quantity(app: AppHandle, card_id: i64, quantity: i64) -> Result<(), String> {
    let conn = open_db(&app)?;
    set_card_quantity_in(&conn, card_id, quantity)
}

// Clamped to a minimum of 1 — deleting a card is remove_card's job, and a
// zero-quantity row would silently drop the card from PDF export.
fn set_card_quantity_in(conn: &Connection, card_id: i64, quantity: i64) -> Result<(), String> {
    conn.execute(
        "UPDATE project_cards SET quantity = ?1 WHERE id = ?2",
        params![quantity.max(1), card_id],
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}

/// How many more copies one card gets (the Grid's bulk Add Another Copy).
#[derive(Debug, Deserialize)]
pub struct CardCopiesToAdd {
    pub card_id: i64,
    pub count: i64,
}

/// More copies of several cards in one transaction. Added to whatever each
/// card has now, not set from what the caller last saw, so it can't undo a
/// change made in between. A count below 1 adds nothing.
fn add_card_copies_in(conn: &mut Connection, more: &[CardCopiesToAdd]) -> Result<(), String> {
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    for add in more {
        if add.count < 1 {
            continue;
        }
        let changed = tx
            .execute(
                "UPDATE project_cards SET quantity = COALESCE(quantity, 1) + ?1 WHERE id = ?2",
                params![add.count, add.card_id],
            )
            .map_err(|e| e.to_string())?;
        if changed == 0 {
            return Err(format!("card {} not found", add.card_id));
        }
    }
    tx.commit().map_err(|e| e.to_string())
}

#[tauri::command]
pub fn add_card_copies(app: AppHandle, more: Vec<CardCopiesToAdd>) -> Result<(), String> {
    let mut conn = open_db(&app)?;
    add_card_copies_in(&mut conn, &more)
}

/// One card's resolved identity, as persisted after a server-side resolve
/// or a printing change: the pinned scryfall_id plus the refreshed display
/// cache (canonical name, concrete set/collector for name-only lines, and
/// the printing's language).
#[derive(Debug, Deserialize)]
pub struct CardResolutionUpdate {
    pub card_id: i64,
    pub scryfall_id: String,
    pub name: String,
    pub set_code: String,
    pub collector_number: String,
    pub lang: String,
    #[serde(default)]
    pub printed_name: Option<String>,
    /// Written even when absent, like rarity: another printing has its own.
    #[serde(default)]
    pub flavor_name: Option<String>,
    /// The new printing's rarity. Written even when absent: a different
    /// printing can have a different rarity, so the old one is cleared
    /// rather than kept, and the backfill fills the gap.
    #[serde(default)]
    pub rarity: Option<String>,
}

fn apply_card_resolution(conn: &Connection, update: &CardResolutionUpdate) -> Result<(), String> {
    conn.execute(
        "UPDATE project_cards SET scryfall_id = ?1, name = ?2, set_code = ?3,
         collector_number = ?4, lang = ?5, printed_name = ?6, rarity = ?7,
         flavor_name = ?9 WHERE id = ?8",
        params![
            update.scryfall_id,
            update.name,
            update.set_code,
            update.collector_number,
            update.lang,
            update.printed_name,
            update.rarity,
            update.card_id,
            update.flavor_name,
        ],
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}

/// Change one card to a different printing (picked from the server's
/// variants endpoint) — same UPDATE as a resolution, it just happens to be
/// user-chosen rather than resolver-chosen.
#[tauri::command]
pub fn set_card_printing(
    app: AppHandle,
    card_id: i64,
    scryfall_id: String,
    name: String,
    set_code: String,
    collector_number: String,
    lang: String,
    printed_name: Option<String>,
    rarity: Option<String>,
    flavor_name: Option<String>,
) -> Result<(), String> {
    let conn = open_db(&app)?;
    set_card_printing_row(
        &conn,
        &CardResolutionUpdate {
            card_id,
            scryfall_id,
            name,
            set_code,
            collector_number,
            lang,
            printed_name,
            flavor_name,
            rarity,
        },
    )
}

fn set_card_printing_row(conn: &Connection, update: &CardResolutionUpdate) -> Result<(), String> {
    // The front's art was picked for the old printing and goes; the back's
    // override is the user's choice for the back and stays. Done here, not
    // in apply_card_resolution, which the background re-resolve also uses.
    crate::face_art::retarget_face_art_for_printing(conn, update.card_id, &update.scryfall_id)?;
    apply_card_resolution(conn, update)
}

/// The back modes set_card_back takes. "card" (a Back Card) has its own
/// command, set_card_back_card, because it carries a card, not an image. Validated here rather than typed
/// as an enum across IPC so an unknown value from a newer frontend is a
/// loud error, not a silently-coerced default.
pub const BACK_MODES: &[&str] = &["inherit", "blank", "image"];

/// A stored back_card column, or None when it is absent or unreadable.
fn parse_back_card(raw: Option<&str>) -> Option<crate::face_art::ScryfallFaceSource> {
    raw.and_then(|s| serde_json::from_str(s).ok())
}

/// What a stored back_mode means once read back: a NULL (row predates the
/// column) is "inherit", and an "image" whose pointer is gone is "inherit"
/// too — "print the image I don't have" has no useful rendering. Likewise
/// a "card" with no Back Card stored.
fn normalize_back_mode(
    mode: Option<String>,
    back_image_id: Option<i64>,
    has_back_card: bool,
) -> String {
    match mode.as_deref() {
        Some("image") if back_image_id.is_some() => "image".to_string(),
        Some("card") if has_back_card => "card".to_string(),
        Some("blank") => "blank".to_string(),
        _ => "inherit".to_string(),
    }
}

/// Choose what prints on one card's Reverse. `back_image_id` is required
/// for "image" and ignored (stored as NULL) otherwise, so the two columns
/// can never disagree about whether a back is in use. Any choice made
/// here clears a Back Card.
pub fn set_card_back_row(
    conn: &Connection,
    card_id: i64,
    back_mode: &str,
    back_image_id: Option<i64>,
) -> Result<(), String> {
    if !BACK_MODES.contains(&back_mode) {
        return Err(format!("unknown back mode: {back_mode}"));
    }
    let stored_id = match back_mode {
        "image" => Some(back_image_id.ok_or("back mode \"image\" needs a back image")?),
        _ => None,
    };
    let changed = conn
        .execute(
            "UPDATE project_cards SET back_mode = ?1, back_image_id = ?2, back_card = NULL,
                                      back_art = NULL
             WHERE id = ?3",
            params![back_mode, stored_id, card_id],
        )
        .map_err(|e| e.to_string())?;
    if changed == 0 {
        return Err(format!("card {card_id} not found"));
    }
    Ok(())
}

/// Put a Back Card on one card's Reverse (docs/adr/0011): face
/// `source_face` of another Scryfall printing, with the display cache the
/// frontend renders it from. Replaces any other back choice. The card's
/// own printing, quantity and face art are untouched. The Back Card
/// prints its own Scryfall face until it is given art (face_art.rs), so
/// any art the last one had goes.
pub fn set_card_back_card_row(
    conn: &Connection,
    card_id: i64,
    back_card: &crate::face_art::ScryfallFaceSource,
) -> Result<(), String> {
    if back_card.scryfall_id.trim().is_empty() {
        return Err("a back card needs a Scryfall id".to_string());
    }
    if back_card.source_face > 1 {
        return Err(format!("no face {} on a card", back_card.source_face));
    }
    let raw = serde_json::to_string(back_card).map_err(|e| e.to_string())?;
    let changed = conn
        .execute(
            "UPDATE project_cards SET back_mode = 'card', back_image_id = NULL, back_card = ?1,
                                      back_art = NULL
             WHERE id = ?2",
            params![raw, card_id],
        )
        .map_err(|e| e.to_string())?;
    if changed == 0 {
        return Err(format!("card {card_id} not found"));
    }
    Ok(())
}

#[tauri::command]
pub fn set_card_back_card(
    app: AppHandle,
    card_id: i64,
    back_card: crate::face_art::ScryfallFaceSource,
) -> Result<(), String> {
    let conn = open_db(&app)?;
    set_card_back_card_row(&conn, card_id, &back_card)
}

#[tauri::command]
pub fn set_card_back(
    app: AppHandle,
    card_id: i64,
    back_mode: String,
    back_image_id: Option<i64>,
) -> Result<(), String> {
    let conn = open_db(&app)?;
    set_card_back_row(&conn, card_id, &back_mode, back_image_id)
}

/// One back choice for several cards (the Grid's bulk Card Back…), in one
/// transaction: every card takes it, or none does.
fn set_cards_back_in(
    conn: &mut Connection,
    card_ids: &[i64],
    back_mode: &str,
    back_image_id: Option<i64>,
) -> Result<(), String> {
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    for card_id in card_ids {
        set_card_back_row(&tx, *card_id, back_mode, back_image_id)?;
    }
    tx.commit().map_err(|e| e.to_string())
}

#[tauri::command]
pub fn set_cards_back(
    app: AppHandle,
    card_ids: Vec<i64>,
    back_mode: String,
    back_image_id: Option<i64>,
) -> Result<(), String> {
    let mut conn = open_db(&app)?;
    set_cards_back_in(&mut conn, &card_ids, &back_mode, back_image_id)
}

/// The same for a Back Card: one on the Reverse of every card given.
fn set_cards_back_card_in(
    conn: &mut Connection,
    card_ids: &[i64],
    back_card: &crate::face_art::ScryfallFaceSource,
) -> Result<(), String> {
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    for card_id in card_ids {
        set_card_back_card_row(&tx, *card_id, back_card)?;
    }
    tx.commit().map_err(|e| e.to_string())
}

#[tauri::command]
pub fn set_cards_back_card(
    app: AppHandle,
    card_ids: Vec<i64>,
    back_card: crate::face_art::ScryfallFaceSource,
) -> Result<(), String> {
    let mut conn = open_db(&app)?;
    set_cards_back_card_in(&mut conn, &card_ids, &back_card)
}

/// Every card in a project back to the project's Selected Back — the
/// Decklist tab's bulk escape hatch after experimenting with per-card
/// backs. Back Cards are cleared too.
#[tauri::command]
pub fn reset_project_card_backs(app: AppHandle, project_id: i64) -> Result<(), String> {
    let conn = open_db(&app)?;
    reset_project_card_backs_in(&conn, project_id)
}

fn reset_project_card_backs_in(conn: &Connection, project_id: i64) -> Result<(), String> {
    conn.execute(
        "UPDATE project_cards SET back_mode = NULL, back_image_id = NULL, back_card = NULL,
                                  back_art = NULL
         WHERE project_id = ?1",
        params![project_id],
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}

/// Batched persist of post-import resolve results — one transaction for
/// the whole decklist rather than one round-trip per card.
#[tauri::command]
pub fn set_cards_resolution(
    app: AppHandle,
    updates: Vec<CardResolutionUpdate>,
) -> Result<(), String> {
    let mut conn = open_db(&app)?;
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    for update in &updates {
        apply_card_resolution(&tx, update)?;
    }
    tx.commit().map_err(|e| e.to_string())
}

/// Fills in rarity for a project's cards pinned to the given printings —
/// the backfill for rows stored before rarity was (cards imported by an
/// older build, or resolved by an older server). Keyed by scryfall_id
/// rather than card id because that is what /api/cards/rarities answers
/// with, and every row of one printing shares its rarity.
fn set_card_rarities_in(
    conn: &mut Connection,
    project_id: i64,
    rarities: &HashMap<String, String>,
) -> Result<(), String> {
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    for (scryfall_id, rarity) in rarities {
        tx.execute(
            "UPDATE project_cards SET rarity = ?1 WHERE project_id = ?2 AND scryfall_id = ?3",
            params![rarity, project_id, scryfall_id],
        )
        .map_err(|e| e.to_string())?;
    }
    tx.commit().map_err(|e| e.to_string())
}

/// set_card_rarities for flavor names: the same backfill, the same keying.
fn set_card_flavor_names_in(
    conn: &mut Connection,
    project_id: i64,
    flavor_names: &HashMap<String, String>,
) -> Result<(), String> {
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    for (scryfall_id, flavor_name) in flavor_names {
        tx.execute(
            "UPDATE project_cards SET flavor_name = ?1 WHERE project_id = ?2 AND scryfall_id = ?3",
            params![flavor_name, project_id, scryfall_id],
        )
        .map_err(|e| e.to_string())?;
    }
    tx.commit().map_err(|e| e.to_string())
}

/// What the Type, Mana Value and Color sorts read for one printing.
#[derive(Debug, Clone, Deserialize)]
pub struct CardSortData {
    #[serde(default)]
    pub type_line: Option<String>,
    #[serde(default)]
    pub mana_value: Option<f64>,
    #[serde(default)]
    pub colors: Option<String>,
}

/// set_card_rarities for the sort data: the same backfill, the same keying.
fn set_card_sort_data_in(
    conn: &mut Connection,
    project_id: i64,
    sort_data: &HashMap<String, CardSortData>,
) -> Result<(), String> {
    let tx = conn.transaction().map_err(|e| e.to_string())?;
    for (scryfall_id, data) in sort_data {
        tx.execute(
            "UPDATE project_cards SET type_line = ?1, mana_value = ?2, colors = ?3
             WHERE project_id = ?4 AND scryfall_id = ?5",
            params![data.type_line, data.mana_value, data.colors, project_id, scryfall_id],
        )
        .map_err(|e| e.to_string())?;
    }
    tx.commit().map_err(|e| e.to_string())
}

#[tauri::command]
pub fn set_card_sort_data(
    app: AppHandle,
    project_id: i64,
    sort_data: HashMap<String, CardSortData>,
) -> Result<(), String> {
    let mut conn = open_db(&app)?;
    set_card_sort_data_in(&mut conn, project_id, &sort_data)
}

#[tauri::command]
pub fn set_card_flavor_names(
    app: AppHandle,
    project_id: i64,
    flavor_names: HashMap<String, String>,
) -> Result<(), String> {
    let mut conn = open_db(&app)?;
    set_card_flavor_names_in(&mut conn, project_id, &flavor_names)
}

#[tauri::command]
pub fn set_card_rarities(
    app: AppHandle,
    project_id: i64,
    rarities: HashMap<String, String>,
) -> Result<(), String> {
    let mut conn = open_db(&app)?;
    set_card_rarities_in(&mut conn, project_id, &rarities)
}

// --- app_settings ---------------------------------------------------------
//
// One key/value table for the handful of app-wide preferences that aren't
// project data: which project to reopen, which remote hosts to offer, and
// whether the quit prompt still fires. Every one of them reads and writes
// it the same way — absent means "not set yet", and a write is an upsert
// rather than an insert, since these are all set repeatedly.

const LAST_PROJECT_ID_KEY: &str = "last_project_id";

/// Re-exports for back_images.rs, which shares this file's database but
/// keeps its own module. Named `_pub` rather than making the originals
/// public so the many in-file callers below stay visibly module-private.
pub(crate) fn read_app_setting_pub(
    conn: &Connection,
    key: &str,
) -> Result<Option<String>, String> {
    read_app_setting(conn, key)
}

pub(crate) fn write_app_setting_pub(
    conn: &Connection,
    key: &str,
    value: &str,
) -> Result<(), String> {
    write_app_setting(conn, key, value)
}

fn read_app_setting(conn: &Connection, key: &str) -> Result<Option<String>, String> {
    conn.query_row(
        "SELECT value FROM app_settings WHERE key = ?1",
        params![key],
        |row| row.get(0),
    )
    .optional()
    .map_err(|e| e.to_string())
}

fn write_app_setting(conn: &Connection, key: &str, value: &str) -> Result<(), String> {
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?1, ?2)
         ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        params![key, value],
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}

#[tauri::command]
pub fn get_last_project_id(app: AppHandle) -> Result<Option<i64>, String> {
    let conn = open_db(&app)?;
    read_app_setting(&conn, LAST_PROJECT_ID_KEY)?
        .map(|v| v.parse::<i64>().map_err(|e| e.to_string()))
        .transpose()
}

#[tauri::command]
pub fn set_last_project_id(app: AppHandle, project_id: i64) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_app_setting(&conn, LAST_PROJECT_ID_KEY, &project_id.to_string())
}

// --- The quit prompt's "don't ask again" ----------------------------------
//
// Whether closing the window with an unnamed project holding cards still
// offers to name it (QuitPrompt.tsx, .scratch/optional-projects/spec.md
// §6).
//
// Absent means "still offer" — a store that predates this setting has not
// switched anything off. A read that *fails* is a different thing and is
// reported as one; deciding what to do with that belongs to the caller,
// and QuitPrompt.tsx's own answer is to keep offering.

const QUIT_PROMPT_SUPPRESSED_KEY: &str = "quit_prompt_suppressed";

fn read_quit_prompt_suppressed(conn: &Connection) -> Result<bool, String> {
    Ok(read_app_setting(conn, QUIT_PROMPT_SUPPRESSED_KEY)?.as_deref() == Some("1"))
}

fn write_quit_prompt_suppressed(conn: &Connection, suppressed: bool) -> Result<(), String> {
    write_app_setting(
        conn,
        QUIT_PROMPT_SUPPRESSED_KEY,
        if suppressed { "1" } else { "0" },
    )
}

#[tauri::command]
pub fn get_quit_prompt_suppressed(app: AppHandle) -> Result<bool, String> {
    let conn = open_db(&app)?;
    read_quit_prompt_suppressed(&conn)
}

#[tauri::command]
pub fn set_quit_prompt_suppressed(app: AppHandle, suppressed: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_quit_prompt_suppressed(&conn, suppressed)
}

// --- The printing picker's "Show digital" ----------------------------------
//
// A user preference, not per-card/per-popover state: whether digital-only
// printings (MTGO/Arena sets) appear in the change-printing list. Same
// app_settings idiom as the quit prompt above; absent means off.

const SHOW_DIGITAL_PRINTINGS_KEY: &str = "show_digital_printings";

fn read_show_digital_printings(conn: &Connection) -> Result<bool, String> {
    Ok(read_app_setting(conn, SHOW_DIGITAL_PRINTINGS_KEY)?.as_deref() == Some("1"))
}

fn write_show_digital_printings(conn: &Connection, show: bool) -> Result<(), String> {
    write_app_setting(conn, SHOW_DIGITAL_PRINTINGS_KEY, if show { "1" } else { "0" })
}

#[tauri::command]
pub fn get_show_digital_printings(app: AppHandle) -> Result<bool, String> {
    let conn = open_db(&app)?;
    read_show_digital_printings(&conn)
}

#[tauri::command]
pub fn set_show_digital_printings(app: AppHandle, show: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_show_digital_printings(&conn, show)
}

// --- The Decklist's Add Cards mode ------------------------------------------
//
// Search or List: how the user last chose to add cards, kept across
// restarts because they tend to work the same way each time. An app
// preference rather than a project setting, like "Show digital"; absent (or
// anything unexpected) means Search.

const ADD_CARDS_MODE_KEY: &str = "add_cards_mode";

fn read_add_cards_mode(conn: &Connection) -> Result<String, String> {
    Ok(match read_app_setting(conn, ADD_CARDS_MODE_KEY)?.as_deref() {
        Some("paste") => "paste",
        _ => "search",
    }
    .to_string())
}

fn write_add_cards_mode(conn: &Connection, mode: &str) -> Result<(), String> {
    if mode != "search" && mode != "paste" {
        return Err(format!("Unknown Add Cards mode {mode:?}"));
    }
    write_app_setting(conn, ADD_CARDS_MODE_KEY, mode)
}

#[tauri::command]
pub fn get_add_cards_mode(app: AppHandle) -> Result<String, String> {
    let conn = open_db(&app)?;
    read_add_cards_mode(&conn)
}

#[tauri::command]
pub fn set_add_cards_mode(app: AppHandle, mode: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_add_cards_mode(&conn, &mode)
}

// --- The Decklist tab's card view ----------------------------------------
//
// Rows or a thumbnail grid: how the user last chose to look at their deck,
// kept across restarts for the same reason as the Add Cards mode above —
// a big deck is scanned the same way every time. App preference, not a
// project setting: nothing about what gets printed changes. Absent (or
// anything unexpected) means the grid, the default since it became a page
// preview: no released build ever wrote this key, so everyone upgrading
// starts on the grid, and from then on gets whichever view they used last.

const DECK_VIEW_MODE_KEY: &str = "deck_view_mode";

fn read_deck_view_mode(conn: &Connection) -> Result<String, String> {
    let mode = match read_app_setting(conn, DECK_VIEW_MODE_KEY)?.as_deref() {
        Some("row") => "row",
        _ => "grid",
    };
    Ok(mode.to_string())
}

fn write_deck_view_mode(conn: &Connection, mode: &str) -> Result<(), String> {
    if mode != "row" && mode != "grid" {
        return Err(format!("Unknown deck view mode {mode:?}"));
    }
    write_app_setting(conn, DECK_VIEW_MODE_KEY, mode)
}

#[tauri::command]
pub fn get_deck_view_mode(app: AppHandle) -> Result<String, String> {
    let conn = open_db(&app)?;
    read_deck_view_mode(&conn)
}

#[tauri::command]
pub fn set_deck_view_mode(app: AppHandle, mode: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_deck_view_mode(&conn, &mode)
}

// --- The Print tab's save folder ------------------------------------------
//
// Where PrintSaveDialog saves PDFs, page images, and page ZIPs: remembered
// app-wide across restarts so users saving to a common output folder don't
// have to re-pick it every session.

const PRINT_SAVE_FOLDER_KEY: &str = "print_save_folder";

fn read_print_save_folder(conn: &Connection) -> Result<Option<String>, String> {
    let Some(raw) = read_app_setting(conn, PRINT_SAVE_FOLDER_KEY)? else {
        return Ok(None);
    };
    let trimmed = raw.trim();
    if trimmed.is_empty() || !std::path::Path::new(trimmed).is_dir() {
        return Ok(None);
    }
    Ok(Some(trimmed.to_string()))
}

fn write_print_save_folder(conn: &Connection, folder: &str) -> Result<(), String> {
    let trimmed = folder.trim();
    if trimmed.is_empty() || !std::path::Path::new(trimmed).is_absolute() {
        return Err("Folder must be an absolute path".into());
    }
    write_app_setting(conn, PRINT_SAVE_FOLDER_KEY, trimmed)
}

#[tauri::command]
pub fn get_print_save_folder(app: AppHandle) -> Result<Option<String>, String> {
    let conn = open_db(&app)?;
    read_print_save_folder(&conn)
}

#[tauri::command]
pub fn set_print_save_folder(app: AppHandle, folder: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_print_save_folder(&conn, &folder)
}

// --- The Decklist's hideable panels ---------------------------------------
//
// Cmd/Ctrl+B hides the Decklist's sidebar column and Cmd/Ctrl+I its Add
// Cards box, to give the deck the room. Remembered across restarts like the
// view mode above: an app preference about how the tab is laid out, not a
// project setting. Absent (or anything but "1") means shown.
//
// The Grid view's card status (a small tile's dots, a large tile's foot)
// is hidden the same way from the tab bar, and kept here with them. So is
// the Grid's Bulk Actions Menu, which App Settings shows or hides.

const DECKLIST_SIDEBAR_HIDDEN_KEY: &str = "decklist_sidebar_hidden";
const DECKLIST_ADD_CARDS_HIDDEN_KEY: &str = "decklist_add_cards_hidden";
const DECKLIST_CARD_STATUS_HIDDEN_KEY: &str = "decklist_card_status_hidden";
const DECKLIST_BULK_MENU_HIDDEN_KEY: &str = "decklist_bulk_menu_hidden";

#[derive(Debug, Serialize, PartialEq)]
pub struct DecklistPanels {
    sidebar_hidden: bool,
    add_cards_hidden: bool,
    card_status_hidden: bool,
    bulk_menu_hidden: bool,
}

fn decklist_panel_key(panel: &str) -> Result<&'static str, String> {
    match panel {
        "sidebar" => Ok(DECKLIST_SIDEBAR_HIDDEN_KEY),
        "add_cards" => Ok(DECKLIST_ADD_CARDS_HIDDEN_KEY),
        "card_status" => Ok(DECKLIST_CARD_STATUS_HIDDEN_KEY),
        "bulk_menu" => Ok(DECKLIST_BULK_MENU_HIDDEN_KEY),
        _ => Err(format!("Unknown Decklist panel {panel:?}")),
    }
}

fn read_decklist_panels(conn: &Connection) -> Result<DecklistPanels, String> {
    let hidden = |key| -> Result<bool, String> {
        Ok(read_app_setting(conn, key)?.as_deref() == Some("1"))
    };
    Ok(DecklistPanels {
        sidebar_hidden: hidden(DECKLIST_SIDEBAR_HIDDEN_KEY)?,
        add_cards_hidden: hidden(DECKLIST_ADD_CARDS_HIDDEN_KEY)?,
        card_status_hidden: hidden(DECKLIST_CARD_STATUS_HIDDEN_KEY)?,
        bulk_menu_hidden: hidden(DECKLIST_BULK_MENU_HIDDEN_KEY)?,
    })
}

fn write_decklist_panel_hidden(conn: &Connection, panel: &str, hidden: bool) -> Result<(), String> {
    write_app_setting(conn, decklist_panel_key(panel)?, if hidden { "1" } else { "0" })
}

#[tauri::command]
pub fn get_decklist_panels(app: AppHandle) -> Result<DecklistPanels, String> {
    let conn = open_db(&app)?;
    read_decklist_panels(&conn)
}

#[tauri::command]
pub fn set_decklist_panel_hidden(app: AppHandle, panel: String, hidden: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_decklist_panel_hidden(&conn, &panel, hidden)
}

// --- The Grid view's card size -------------------------------------------
//
// The zoom on the Decklist's Grid view (ADR 0010): 1.0 draws a card at its
// real 63 × 88 mm on the screen the window is on. App preference like the
// view mode above — how big the cards look changes nothing that prints.
// Absent, unparsable or out of range means 1.0.

const GRID_CARD_ZOOM_KEY: &str = "grid_card_zoom";

fn valid_grid_card_zoom(zoom: f64) -> bool {
    zoom.is_finite() && (0.1..=4.0).contains(&zoom)
}

fn read_grid_card_zoom(conn: &Connection) -> Result<f64, String> {
    Ok(read_app_setting(conn, GRID_CARD_ZOOM_KEY)?
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|z| valid_grid_card_zoom(*z))
        .unwrap_or(1.0))
}

fn write_grid_card_zoom(conn: &Connection, zoom: f64) -> Result<(), String> {
    if !valid_grid_card_zoom(zoom) {
        return Err(format!("Grid card zoom out of range: {zoom}"));
    }
    write_app_setting(conn, GRID_CARD_ZOOM_KEY, &zoom.to_string())
}

#[tauri::command]
pub fn get_grid_card_zoom(app: AppHandle) -> Result<f64, String> {
    let conn = open_db(&app)?;
    read_grid_card_zoom(&conn)
}

#[tauri::command]
pub fn set_grid_card_zoom(app: AppHandle, zoom: f64) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_grid_card_zoom(&conn, zoom)
}

// Hand calibrations of that true size, one per display (ADR 0010), for a
// screen whose detected size is wrong or missing. Keyed by the display's
// stable key from display_size.rs, the value is the display's real width
// in mm — not px per mm, so a calibration survives changing the display's
// scaled resolution. The one exception is the key "unknown", used where
// the platform reports no displays at all: there the value is CSS px per
// mm directly. Stored as one JSON object; unreadable JSON reads as none.

const DISPLAY_CALIBRATIONS_KEY: &str = "display_calibrations";

fn read_display_calibrations(conn: &Connection) -> Result<HashMap<String, f64>, String> {
    let mut map: HashMap<String, f64> = read_app_setting(conn, DISPLAY_CALIBRATIONS_KEY)?
        .and_then(|v| serde_json::from_str(&v).ok())
        .unwrap_or_default();
    map.retain(|_, v| v.is_finite() && *v > 0.0);
    Ok(map)
}

fn write_display_calibration(conn: &Connection, key: &str, value: Option<f64>) -> Result<(), String> {
    if key.is_empty() {
        return Err("Display key is empty".into());
    }
    let mut map = read_display_calibrations(conn)?;
    match value {
        Some(v) if v.is_finite() && v > 0.0 && v < 10_000.0 => {
            map.insert(key.to_string(), v);
        }
        Some(v) => return Err(format!("Calibration out of range: {v}")),
        None => {
            map.remove(key);
        }
    }
    let json = serde_json::to_string(&map).map_err(|e| e.to_string())?;
    write_app_setting(conn, DISPLAY_CALIBRATIONS_KEY, &json)
}

#[tauri::command]
pub fn get_display_calibrations(app: AppHandle) -> Result<HashMap<String, f64>, String> {
    let conn = open_db(&app)?;
    read_display_calibrations(&conn)
}

/// `value: None` clears the display's calibration (back to detected).
#[tauri::command]
pub fn set_display_calibration(app: AppHandle, key: String, value: Option<f64>) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_display_calibration(&conn, &key, value)
}

// The MPC Fill browser's language filter, remembered app-wide: whatever
// was last chosen in its dropdown is where the next one starts. "any"
// (the default: MPC Fill is nearly all English), "card" (the card's own
// language, where the browser has a card), or an MPC Fill language code.

const MPC_FILL_LANGUAGE_KEY: &str = "mpc_fill_language";

fn valid_mpc_fill_language(value: &str) -> bool {
    value == "any"
        || value == "card"
        || (value.len() == 2 && value.chars().all(|c| c.is_ascii_uppercase()))
}

fn read_mpc_fill_language(conn: &Connection) -> Result<String, String> {
    Ok(read_app_setting(conn, MPC_FILL_LANGUAGE_KEY)?
        .filter(|v| valid_mpc_fill_language(v))
        .unwrap_or_else(|| "any".to_string()))
}

fn write_mpc_fill_language(conn: &Connection, value: &str) -> Result<(), String> {
    if !valid_mpc_fill_language(value) {
        return Err(format!("Unknown MPC Fill language {value:?}."));
    }
    write_app_setting(conn, MPC_FILL_LANGUAGE_KEY, value)
}

#[tauri::command]
pub fn get_mpc_fill_language(app: AppHandle) -> Result<String, String> {
    let conn = open_db(&app)?;
    read_mpc_fill_language(&conn)
}

#[tauri::command]
pub fn set_mpc_fill_language(app: AppHandle, language: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_mpc_fill_language(&conn, &language)
}

// The MPC Fill tab's page size, remembered app-wide: how many library
// images one page of its grid shows (CustomsPage.tsx). 60 until changed.

const MPC_LIBRARY_PAGE_SIZE_KEY: &str = "mpc_library_page_size";
const MPC_LIBRARY_PAGE_SIZES: [u32; 3] = [30, 60, 120];
const MPC_LIBRARY_DEFAULT_PAGE_SIZE: u32 = 60;

fn read_mpc_library_page_size(conn: &Connection) -> Result<u32, String> {
    Ok(read_app_setting(conn, MPC_LIBRARY_PAGE_SIZE_KEY)?
        .and_then(|v| v.parse::<u32>().ok())
        .filter(|n| MPC_LIBRARY_PAGE_SIZES.contains(n))
        .unwrap_or(MPC_LIBRARY_DEFAULT_PAGE_SIZE))
}

fn write_mpc_library_page_size(conn: &Connection, size: u32) -> Result<(), String> {
    if !MPC_LIBRARY_PAGE_SIZES.contains(&size) {
        return Err(format!("Unsupported page size {size}."));
    }
    write_app_setting(conn, MPC_LIBRARY_PAGE_SIZE_KEY, &size.to_string())
}

#[tauri::command]
pub fn get_mpc_library_page_size(app: AppHandle) -> Result<u32, String> {
    let conn = open_db(&app)?;
    read_mpc_library_page_size(&conn)
}

#[tauri::command]
pub fn set_mpc_library_page_size(app: AppHandle, size: u32) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_mpc_library_page_size(&conn, size)
}

// --- App Settings' "Use Proxy Scaler image cache" ---------------------------
//
// Which image origin this client asks the generation server to fetch card
// images through: the Proxy Scaler image cache (a Cloudflare Worker that
// falls back to Scryfall) or Scryfall directly. The client's choice rather
// than the server's, so it travels on every Generate request and thumbnail
// URL — in Remote mode the user decides, not the server operator. Default
// ON when absent; see docs/adr/0005-image-fetches-via-cloudflare-worker-cache.md.

const IMAGE_CACHE_ENABLED_KEY: &str = "image_cache_enabled";

fn read_image_cache_enabled(conn: &Connection) -> Result<bool, String> {
    Ok(read_app_setting(conn, IMAGE_CACHE_ENABLED_KEY)?.as_deref() != Some("0"))
}

fn write_image_cache_enabled(conn: &Connection, enabled: bool) -> Result<(), String> {
    write_app_setting(conn, IMAGE_CACHE_ENABLED_KEY, if enabled { "1" } else { "0" })
}

#[tauri::command]
pub fn get_image_cache_enabled(app: AppHandle) -> Result<bool, String> {
    let conn = open_db(&app)?;
    read_image_cache_enabled(&conn)
}

#[tauri::command]
pub fn set_image_cache_enabled(app: AppHandle, enabled: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_image_cache_enabled(&conn, enabled)
}

// --- App Settings' "Power User Mode" ---------------------------------------
//
// Unlocks Imported Models and customizable Target DPIs after an explicit
// warning that those features are untested. Off by default when absent.

const POWER_USER_MODE_KEY: &str = "power_user_mode";

fn read_power_user_mode(conn: &Connection) -> Result<bool, String> {
    Ok(matches!(
        read_app_setting(conn, POWER_USER_MODE_KEY)?.as_deref(),
        Some("1") | Some("true")
    ))
}

fn write_power_user_mode(conn: &Connection, enabled: bool) -> Result<(), String> {
    write_app_setting(conn, POWER_USER_MODE_KEY, if enabled { "1" } else { "0" })
}

#[tauri::command]
pub fn get_power_user_mode(app: AppHandle) -> Result<bool, String> {
    let conn = open_db(&app)?;
    read_power_user_mode(&conn)
}

#[tauri::command]
pub fn set_power_user_mode(app: AppHandle, enabled: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_power_user_mode(&conn, enabled)
}

// --- The PDF tab's registration-mark inset unit ----------------------------
//
// Display-only ("in" or "mm") — the stored inset is always millimetres, so
// this is an app-wide preference, not project data. Same app_settings
// idiom; absent means inches, which is what Silhouette Studio shows.

const CUTTER_INSET_UNIT_KEY: &str = "cutter_inset_unit";

fn read_cutter_inset_unit(conn: &Connection) -> Result<String, String> {
    Ok(match read_app_setting(conn, CUTTER_INSET_UNIT_KEY)?.as_deref() {
        Some("mm") => "mm".to_string(),
        _ => "in".to_string(),
    })
}

fn write_cutter_inset_unit(conn: &Connection, unit: &str) -> Result<(), String> {
    if unit != "in" && unit != "mm" {
        return Err(format!("unknown inset unit {unit:?}; expected \"in\" or \"mm\""));
    }
    write_app_setting(conn, CUTTER_INSET_UNIT_KEY, unit)
}

#[tauri::command]
pub fn get_cutter_inset_unit(app: AppHandle) -> Result<String, String> {
    let conn = open_db(&app)?;
    read_cutter_inset_unit(&conn)
}

#[tauri::command]
pub fn set_cutter_inset_unit(app: AppHandle, unit: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_cutter_inset_unit(&conn, &unit)
}

// --- The boot card-database offer's "Don't ask again" ----------------------
//
// CardDbPrompt.tsx offers the corpus download on launch when none is
// imported; this suppresses that offer permanently (the sidebar panel
// remains the way in). Same app_settings idiom; absent means keep asking.

const CARD_DB_PROMPT_DISMISSED_KEY: &str = "card_db_prompt_dismissed";

fn read_card_db_prompt_dismissed(conn: &Connection) -> Result<bool, String> {
    Ok(read_app_setting(conn, CARD_DB_PROMPT_DISMISSED_KEY)?.as_deref() == Some("1"))
}

fn write_card_db_prompt_dismissed(conn: &Connection, dismissed: bool) -> Result<(), String> {
    write_app_setting(
        conn,
        CARD_DB_PROMPT_DISMISSED_KEY,
        if dismissed { "1" } else { "0" },
    )
}

#[tauri::command]
pub fn get_card_db_prompt_dismissed(app: AppHandle) -> Result<bool, String> {
    let conn = open_db(&app)?;
    read_card_db_prompt_dismissed(&conn)
}

#[tauri::command]
pub fn set_card_db_prompt_dismissed(app: AppHandle, dismissed: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_card_db_prompt_dismissed(&conn, dismissed)
}

// --- The PDF tab's registration-mark overlap warning's "Ignore" -----------
//
// Cards under a cutter's mark keep-out zones is a real failure mode, but
// one the community mostly works around rather than designs for, so the
// warning offers a permanent "Ignore". Same app_settings idiom; absent
// means the warning shows.

const REGISTRATION_CONFLICT_IGNORED_KEY: &str = "registration_conflict_ignored";

fn read_registration_conflict_ignored(conn: &Connection) -> Result<bool, String> {
    Ok(read_app_setting(conn, REGISTRATION_CONFLICT_IGNORED_KEY)?.as_deref() == Some("1"))
}

fn write_registration_conflict_ignored(conn: &Connection, ignored: bool) -> Result<(), String> {
    write_app_setting(
        conn,
        REGISTRATION_CONFLICT_IGNORED_KEY,
        if ignored { "1" } else { "0" },
    )
}

#[tauri::command]
pub fn get_registration_conflict_ignored(app: AppHandle) -> Result<bool, String> {
    let conn = open_db(&app)?;
    read_registration_conflict_ignored(&conn)
}

#[tauri::command]
pub fn set_registration_conflict_ignored(app: AppHandle, ignored: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_registration_conflict_ignored(&conn, ignored)
}

// --- The update prompt's "skip this version" -------------------------------
//
// Which release the user has explicitly declined (UpdatePrompt.tsx), so
// the boot-time update check stops offering that one — and only that one:
// the next release supersedes the skip by simply not matching it, no
// expiry logic needed. "Later" deliberately writes nothing, so the offer
// returns next launch. Absent means "never skipped anything".

const UPDATE_SKIPPED_VERSION_KEY: &str = "update_skipped_version";

#[tauri::command]
pub fn get_update_skipped_version(app: AppHandle) -> Result<Option<String>, String> {
    let conn = open_db(&app)?;
    read_app_setting(&conn, UPDATE_SKIPPED_VERSION_KEY)
}

#[tauri::command]
pub fn set_update_skipped_version(app: AppHandle, version: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_app_setting(&conn, UPDATE_SKIPPED_VERSION_KEY, &version)
}

// --- The Patch Notes dialog's "already seen" version -----------------------
//
// Which release's patch notes the user has already had auto-shown
// (PatchNotesPrompt.tsx). Same one-version-wide shape as the update skip
// above: the next release supersedes the stored version by simply not
// matching it, so the notes reappear exactly once per release with no
// expiry logic. Absent means "never seen any" — a fresh install shows
// the current release's notes.

const PATCH_NOTES_SEEN_VERSION_KEY: &str = "patch_notes_seen_version";

#[tauri::command]
pub fn get_patch_notes_seen_version(app: AppHandle) -> Result<Option<String>, String> {
    let conn = open_db(&app)?;
    read_app_setting(&conn, PATCH_NOTES_SEEN_VERSION_KEY)
}

#[tauri::command]
pub fn set_patch_notes_seen_version(app: AppHandle, version: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_app_setting(&conn, PATCH_NOTES_SEEN_VERSION_KEY, &version)
}

// --- First-view tutorials already finished or skipped ----------------------
//
// The ids of the walkthroughs (tutorial/tours.ts) the user has already been
// through, stored as one JSON array. A tour auto-shows only while its id is
// absent, so absent-key means "none seen" and every tour — including ones
// added in a later release — runs exactly once. Skipping counts as done; the
// tab bar's ? button replays a tour without consulting this list. A value
// that fails to parse reads as empty: re-showing tours beats a broken prompt.

const TUTORIALS_COMPLETED_KEY: &str = "tutorials_completed";

fn read_completed_tutorials(conn: &Connection) -> Result<Vec<String>, String> {
    Ok(read_app_setting(conn, TUTORIALS_COMPLETED_KEY)?
        .and_then(|raw| serde_json::from_str::<Vec<String>>(&raw).ok())
        .unwrap_or_default())
}

fn add_completed_tutorial(conn: &Connection, id: &str) -> Result<(), String> {
    let mut ids = read_completed_tutorials(conn)?;
    if ids.iter().any(|existing| existing == id) {
        return Ok(());
    }
    ids.push(id.to_string());
    let raw = serde_json::to_string(&ids).map_err(|e| e.to_string())?;
    write_app_setting(conn, TUTORIALS_COMPLETED_KEY, &raw)
}

fn remove_completed_tutorials(conn: &Connection, ids: &[String]) -> Result<(), String> {
    let mut stored = read_completed_tutorials(conn)?;
    stored.retain(|existing| !ids.contains(existing));
    let raw = serde_json::to_string(&stored).map_err(|e| e.to_string())?;
    write_app_setting(conn, TUTORIALS_COMPLETED_KEY, &raw)
}

#[tauri::command]
pub fn get_completed_tutorials(app: AppHandle) -> Result<Vec<String>, String> {
    let conn = open_db(&app)?;
    read_completed_tutorials(&conn)
}

#[tauri::command]
pub fn mark_tutorial_completed(app: AppHandle, id: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    add_completed_tutorial(&conn, &id)
}

/// The ? button's reset: a replayed tab's follow-up tours become unseen
/// again, so each auto-shows the next time its piece appears.
#[tauri::command]
pub fn unmark_tutorials_completed(app: AppHandle, ids: Vec<String>) -> Result<(), String> {
    let conn = open_db(&app)?;
    remove_completed_tutorials(&conn, &ids)
}

// Whether the boot-time update check runs at all (UpdatePrompt.tsx reads
// this before calling check_for_update). Default ON — but the check is an
// unauthenticated request to the release host on every launch, which some
// people reasonably want their machine not to make, so App Settings
// (AppSettingsModal.tsx) offers the off switch. The tab bar's manual "Update"
// button path is unaffected: that only exists once a check has run.

const UPDATE_CHECK_ENABLED_KEY: &str = "update_check_enabled";

#[tauri::command]
pub fn get_update_check_enabled(app: AppHandle) -> Result<bool, String> {
    let conn = open_db(&app)?;
    Ok(read_app_setting(&conn, UPDATE_CHECK_ENABLED_KEY)?.as_deref() != Some("0"))
}

#[tauri::command]
pub fn set_update_check_enabled(app: AppHandle, enabled: bool) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_app_setting(&conn, UPDATE_CHECK_ENABLED_KEY, if enabled { "1" } else { "0" })
}

// --- MPC Fill catalog prompt -------------------------------------------------
//
// What the launch-time "newer MPC Fill catalog" prompt remembers per
// generation server: when it last asked the server to check, and which
// published version the user chose to Skip. One opaque JSON string the
// frontend owns the shape of (mpcCatalog.ts::PromptState); None until first
// written.

const MPC_CATALOG_PROMPT_KEY: &str = "mpc_catalog_prompt";

#[tauri::command]
pub fn get_mpc_catalog_prompt_state(app: AppHandle) -> Result<Option<String>, String> {
    let conn = open_db(&app)?;
    read_app_setting(&conn, MPC_CATALOG_PROMPT_KEY)
}

#[tauri::command]
pub fn set_mpc_catalog_prompt_state(app: AppHandle, json: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_app_setting(&conn, MPC_CATALOG_PROMPT_KEY, &json)
}

// --- Library upscale settings ----------------------------------------------
//
// The model / target DPI / VRAM tier / result mode the Customs and Backs
// tabs upscale with. App-global, not per-project: those libraries belong
// to the machine, and upscaling from them involves no project at all
// (the server queues the work under its fixed library tag). Stored as one
// opaque JSON string the frontend owns the shape of
// (libraryUpscale.ts::LibraryUpscaleSettings); Rust never interprets it,
// so a new field on the frontend side needs no change here. None until
// first written — the frontend supplies the defaults.

const LIBRARY_UPSCALE_SETTINGS_KEY: &str = "library_upscale_settings";

#[tauri::command]
pub fn get_library_upscale_settings(app: AppHandle) -> Result<Option<String>, String> {
    let conn = open_db(&app)?;
    read_app_setting(&conn, LIBRARY_UPSCALE_SETTINGS_KEY)
}

#[tauri::command]
pub fn set_library_upscale_settings(app: AppHandle, json: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_app_setting(&conn, LIBRARY_UPSCALE_SETTINGS_KEY, &json)
}

// --- Settings presets -----------------------------------------------------
//
// The PDF and ZIP tabs' named settings presets, and which of each is the
// default a new project starts from. App-global for the same reason the
// library upscale settings are: a user's printer offsets or vendor bleed
// belong to them, not to any one project. One opaque JSON string per tab
// (settingsPresets.ts::PresetStore owns the shape); the two kinds are kept
// apart on purpose — a PDF preset never applies to the ZIP tab.

fn settings_presets_key(kind: &str) -> Result<&'static str, String> {
    match kind {
        "pdf" => Ok("pdf_presets"),
        "zip" => Ok("zip_presets"),
        "decklist" => Ok("decklist_presets"),
        other => Err(format!("unknown preset kind: {other}")),
    }
}

/// The copy of projects.db taken before its settings moved to JSON, while
/// the file is still there. App Settings offers to delete it.
#[derive(Debug, Serialize, PartialEq)]
pub struct SettingsBackupInfo {
    pub path: String,
    pub bytes: u64,
}

/// None once the backup is gone, however it went: a file the user deleted
/// by hand also clears its key, so App Settings stops offering it.
fn settings_backup_info_row(conn: &Connection) -> Result<Option<SettingsBackupInfo>, String> {
    let Some(path) = read_app_setting(conn, SETTINGS_JSON_BACKUP_KEY)? else {
        return Ok(None);
    };
    match std::fs::metadata(&path) {
        Ok(meta) => Ok(Some(SettingsBackupInfo { path, bytes: meta.len() })),
        Err(_) => {
            forget_settings_backup(conn)?;
            Ok(None)
        }
    }
}

fn forget_settings_backup(conn: &Connection) -> Result<(), String> {
    conn.execute("DELETE FROM app_settings WHERE key = ?1", params![SETTINGS_JSON_BACKUP_KEY])
        .map_err(|e| e.to_string())?;
    Ok(())
}

fn delete_settings_backup_row(conn: &Connection) -> Result<(), String> {
    if let Some(path) = read_app_setting(conn, SETTINGS_JSON_BACKUP_KEY)? {
        match std::fs::remove_file(&path) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(format!("couldn't delete the backup: {e}")),
        }
    }
    forget_settings_backup(conn)
}

#[tauri::command]
pub fn get_settings_backup(app: AppHandle) -> Result<Option<SettingsBackupInfo>, String> {
    let conn = open_db(&app)?;
    settings_backup_info_row(&conn)
}

#[tauri::command]
pub fn delete_settings_backup(app: AppHandle) -> Result<(), String> {
    let conn = open_db(&app)?;
    delete_settings_backup_row(&conn)
}

#[tauri::command]
pub fn get_settings_presets(app: AppHandle, kind: String) -> Result<Option<String>, String> {
    let key = settings_presets_key(&kind)?;
    let conn = open_db(&app)?;
    read_app_setting(&conn, key)
}

#[tauri::command]
pub fn set_settings_presets(app: AppHandle, kind: String, json: String) -> Result<(), String> {
    let key = settings_presets_key(&kind)?;
    let conn = open_db(&app)?;
    write_app_setting(&conn, key, &json)
}

// --- Import defaults --------------------------------------------------------
//
// The Decklist's last-chosen Language, All Languages and Art From, which a
// new project starts from (existing projects keep their own). Stored as
// the client's JSON (importDefaults.ts owns and validates the shape), like
// the presets above; absent until the user first changes one.

const IMPORT_DEFAULTS_KEY: &str = "import_defaults";

#[tauri::command]
pub fn get_import_defaults(app: AppHandle) -> Result<Option<String>, String> {
    let conn = open_db(&app)?;
    read_app_setting(&conn, IMPORT_DEFAULTS_KEY)
}

#[tauri::command]
pub fn set_import_defaults(app: AppHandle, json: String) -> Result<(), String> {
    let conn = open_db(&app)?;
    write_app_setting(&conn, IMPORT_DEFAULTS_KEY, &json)
}

// --- Recent remote hosts --------------------------------------------------
//
// A plain list of remote server address+port pairs the user has
// successfully connected to, most-recent-first, so the connection screens
// (ConnectGate.tsx / SwitchServerDialog.tsx) can offer them instead of a
// blank text field every time. Same app_settings-backed pattern as
// last_project_id above, just a list-shaped value instead of a single one
// — encoded the same way dpi_targets is (join/split on a delimiter in one
// TEXT column) rather than a second table, since this is always read/
// written as a whole.

const RECENT_HOSTS_KEY: &str = "recent_remote_hosts";
const MAX_RECENT_HOSTS: usize = 8;
// Matches supervisor.py's DEFAULT_PORT and connection.tsx's own default —
// what a bare `proxy-scaler-serve` binds to. Used as the port for entries
// saved before this field existed (see hosts_from_text's fallback below).
// (13207 is M-T-G by letter position — 13th, 20th, 7th — chosen to dodge
// the usual 8000/8080/8888/9000/etc collisions.)
const DEFAULT_REMOTE_PORT: u16 = 13207;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct RecentHost {
    pub host: String,
    pub port: u16,
}

// "|" rather than ":" as the delimiter: an IPv6 literal or a bracketed
// address can itself contain colons, and this keeps parsing a plain split
// instead of something that has to reason about that.
fn hosts_to_text(hosts: &[RecentHost]) -> String {
    hosts
        .iter()
        .map(|h| format!("{}|{}", h.host, h.port))
        .collect::<Vec<_>>()
        .join("\n")
}

fn hosts_from_text(text: &str) -> Vec<RecentHost> {
    text.lines()
        .filter_map(|line| {
            let line = line.trim();
            if line.is_empty() {
                return None;
            }
            match line.rsplit_once('|') {
                Some((host, port)) => {
                    let host = host.trim();
                    if host.is_empty() {
                        return None;
                    }
                    let port = port.trim().parse::<u16>().unwrap_or(DEFAULT_REMOTE_PORT);
                    Some(RecentHost { host: host.to_string(), port })
                }
                // Pre-port-support entries: the whole line is just the
                // host, so fall back to the server's own default port.
                None => Some(RecentHost {
                    host: line.to_string(),
                    port: DEFAULT_REMOTE_PORT,
                }),
            }
        })
        .collect()
}

fn read_recent_hosts(conn: &Connection) -> Result<Vec<RecentHost>, String> {
    let text = read_app_setting(conn, RECENT_HOSTS_KEY)?;
    Ok(text.map(|t| hosts_from_text(&t)).unwrap_or_default())
}

fn write_recent_hosts(conn: &Connection, hosts: &[RecentHost]) -> Result<(), String> {
    write_app_setting(conn, RECENT_HOSTS_KEY, &hosts_to_text(hosts))
}

#[tauri::command]
pub fn list_recent_hosts(app: AppHandle) -> Result<Vec<RecentHost>, String> {
    let conn = open_db(&app)?;
    read_recent_hosts(&conn)
}

/// Records a successful connection. Trims, de-dupes on the (host, port)
/// pair (an already-known pair moves to the front rather than appearing
/// twice — a different port for the same host is treated as a distinct
/// entry, since that's a genuinely different server to reconnect to), and
/// caps at MAX_RECENT_HOSTS (oldest dropped). A blank host is a no-op —
/// returns the list unchanged rather than erroring, since callers treat
/// this as fire-and-forget after a connection already succeeded.
#[tauri::command]
pub fn add_recent_host(app: AppHandle, host: String, port: u16) -> Result<Vec<RecentHost>, String> {
    let trimmed = host.trim();
    let conn = open_db(&app)?;
    if trimmed.is_empty() {
        return read_recent_hosts(&conn);
    }
    let mut hosts = read_recent_hosts(&conn)?;
    hosts.retain(|h| !(h.host == trimmed && h.port == port));
    hosts.insert(
        0,
        RecentHost { host: trimmed.to_string(), port },
    );
    hosts.truncate(MAX_RECENT_HOSTS);
    write_recent_hosts(&conn, &hosts)?;
    Ok(hosts)
}

#[tauri::command]
pub fn remove_recent_host(app: AppHandle, host: String, port: u16) -> Result<Vec<RecentHost>, String> {
    let conn = open_db(&app)?;
    let mut hosts = read_recent_hosts(&conn)?;
    hosts.retain(|h| !(h.host == host && h.port == port));
    write_recent_hosts(&conn, &hosts)?;
    Ok(hosts)
}

/// Test-only helpers shared with sibling modules' tests (back_images.rs).
/// A current database is whatever prepare_db makes of an empty one (what
/// open_db runs), so a hand-rolled CREATE TABLE in a test would drift from
/// what ships.
#[cfg(test)]
pub(crate) mod test_support {
    use super::*;

    pub(crate) fn test_conn() -> Connection {
        let conn = Connection::open_in_memory().expect("open in-memory db");
        prepare_db(&conn, None).expect("prepare db");
        conn
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // The `_row`/`_id` helpers above exist so these can run against a plain
    // Connection — the #[tauri::command] wrappers need an AppHandle and a
    // real app data dir, neither of which a unit test has.
    use super::test_support::test_conn;

    fn summary(conn: &Connection, id: i64) -> ProjectSummary {
        summary_for_id(conn, id).expect("summary")
    }

    // ---- Custom Image cards -------------------------------------

    fn add_custom_image_row(conn: &Connection, hash: &str, label: &str) -> i64 {
        conn.execute(
            "INSERT INTO custom_images
                (content_hash, label, original_filename, file_name, thumb_name,
                 width, height, created_at)
             VALUES (?1, ?2, ?3, ?4, ?5, 745, 1040, ?6)",
            params![
                hash,
                label,
                format!("{label}.png"),
                format!("{hash}.png"),
                format!("{hash}_thumb.jpg"),
                now_timestamp(),
            ],
        )
        .expect("insert custom image");
        conn.last_insert_rowid()
    }

    #[test]
    fn add_custom_cards_names_each_card_after_its_image() {
        let mut conn = test_conn();
        let project_id = get_or_create_unnamed_project_id(&conn).expect("project");
        let a = add_custom_image_row(&conn, &"a".repeat(64), "My Alter");
        let b = add_custom_image_row(&conn, &"b".repeat(64), "Goblin Token");

        let cards = add_custom_cards_into(&mut conn, project_id, &[a, b]).expect("add");

        assert_eq!(cards.len(), 2);
        assert_eq!(cards[0].name, "My Alter");
        assert_eq!(cards[0].custom_image_id, Some(a));
        assert_eq!(cards[0].quantity, Some(1));
        // No printing, and no Scryfall id — which is exactly what the
        // frontend keys off to skip the background re-resolve.
        assert_eq!(cards[0].scryfall_id, None);
        assert_eq!(cards[0].set_code, None);
        assert_eq!(cards[1].name, "Goblin Token");
    }

    fn add_back_row(conn: &Connection, hash: &str) -> i64 {
        conn.execute(
            "INSERT INTO back_images (content_hash, label, original_filename, file_name,
                                      thumb_name, includes_bleed, width, height, created_at)
             VALUES (?1, 'Back', 'back.png', ?2, ?3, 0, 745, 1040, '1')",
            params![hash, format!("{hash}.png"), format!("{hash}_thumb.jpg")],
        )
        .expect("insert back");
        conn.last_insert_rowid()
    }

    fn item(custom_image_id: i64, quantity: i64, back_image_id: Option<i64>) -> CustomCardItem {
        CustomCardItem {
            custom_image_id,
            quantity,
            back_mode: if back_image_id.is_some() { "image" } else { "inherit" }.to_string(),
            back_image_id,
        }
    }

    #[test]
    fn order_import_merges_lines_with_the_same_front_and_back() {
        let mut conn = test_conn();
        let project_id = get_or_create_unnamed_project_id(&conn).expect("project");
        let a = add_custom_image_row(&conn, &"a".repeat(64), "Bolt");
        let back = add_back_row(&conn, &"c".repeat(64));

        let cards = add_custom_cards_with_backs_into(
            &mut conn,
            project_id,
            &[item(a, 2, None), item(a, 1, Some(back)), item(a, 3, None)],
        )
        .expect("add");
        // One front over two different backs is two rows.
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[0].quantity, Some(5));
        assert_eq!(cards[0].back_mode, "inherit");
        assert_eq!(cards[1].quantity, Some(1));
        assert_eq!(cards[1].back_mode, "image");
        assert_eq!(cards[1].back_image_id, Some(back));

        // A second import adds to the matching rows.
        let cards = add_custom_cards_with_backs_into(&mut conn, project_id, &[item(a, 1, Some(back))])
            .expect("again");
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[1].quantity, Some(2));
    }

    #[test]
    fn order_import_rejects_inconsistent_backs() {
        let mut conn = test_conn();
        let project_id = get_or_create_unnamed_project_id(&conn).expect("project");
        let a = add_custom_image_row(&conn, &"a".repeat(64), "Bolt");
        let bad_mode = CustomCardItem {
            custom_image_id: a,
            quantity: 1,
            back_mode: "sideways".to_string(),
            back_image_id: None,
        };
        assert!(add_custom_cards_with_backs_into(&mut conn, project_id, &[bad_mode]).is_err());
        let image_without_back = CustomCardItem {
            custom_image_id: a,
            quantity: 1,
            back_mode: "image".to_string(),
            back_image_id: None,
        };
        assert!(add_custom_cards_with_backs_into(&mut conn, project_id, &[image_without_back]).is_err());
    }

    #[test]
    fn adding_the_same_custom_image_twice_is_a_no_op() {
        let mut conn = test_conn();
        let project_id = get_or_create_unnamed_project_id(&conn).expect("project");
        let a = add_custom_image_row(&conn, &"a".repeat(64), "My Alter");

        add_custom_cards_into(&mut conn, project_id, &[a]).expect("first");
        let cards = add_custom_cards_into(&mut conn, project_id, &[a, a]).expect("second");

        // The library is content-addressed, so the same file dropped twice
        // is one card; the quantity stepper is how you ask for more.
        assert_eq!(cards.len(), 1);
        assert_eq!(cards[0].quantity, Some(1));
    }

    #[test]
    fn custom_cards_append_after_existing_cards() {
        let mut conn = test_conn();
        let project_id = get_or_create_unnamed_project_id(&conn).expect("project");
        import_decklist_into(&mut conn, project_id, "2 Sol Ring (c21) 263")
            .expect("import");
        let a = add_custom_image_row(&conn, &"a".repeat(64), "My Alter");

        let cards = add_custom_cards_into(&mut conn, project_id, &[a]).expect("add");

        assert_eq!(cards.len(), 2);
        assert_eq!(cards[1].name, "My Alter");
        assert!(cards[1].sort_order > cards[0].sort_order);
    }

    #[test]
    fn a_custom_card_does_not_block_importing_a_real_card_of_the_same_name() {
        // The regression this guards: a custom card contributing its name
        // to the import-dedup key set would make the identically-named
        // Scryfall printing look like a duplicate and silently vanish.
        let mut conn = test_conn();
        let project_id = get_or_create_unnamed_project_id(&conn).expect("project");
        let a = add_custom_image_row(&conn, &"a".repeat(64), "Sol Ring");
        add_custom_cards_into(&mut conn, project_id, &[a]).expect("add custom");

        let cards = import_decklist_into(&mut conn, project_id, "2 Sol Ring (c21) 263")
            .expect("import");

        assert_eq!(cards.len(), 2, "both the custom and the real card should exist");
        assert!(cards.iter().any(|c| c.custom_image_id == Some(a)));
        assert!(cards.iter().any(|c| c.set_code.as_deref() == Some("c21")));
    }

    #[test]
    fn stored_dedup_keys_for_a_custom_card_are_only_its_own() {
        let keys = stored_card_dedup_keys(None, None, "Sol Ring", None, None, Some(7));
        assert_eq!(keys, vec!["custom:7".to_string()]);
    }

    #[test]
    fn get_or_create_unnamed_project_is_idempotent() {
        let conn = test_conn();
        let first = get_or_create_unnamed_project_id(&conn).expect("first call");
        let first_tag = summary(&conn, first).tag;

        let second = get_or_create_unnamed_project_id(&conn).expect("second call");

        assert_eq!(first, second, "the same row should be returned");
        assert_eq!(first_tag, summary(&conn, second).tag, "the tag should not be re-minted");
    }

    #[test]
    fn get_or_create_unnamed_project_mints_a_tag() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let created = summary(&conn, id);

        assert_eq!(created.name, "");
        assert_eq!(created.tag.len(), 32, "lower(hex(randomblob(16))) is 32 hex chars");
        assert!(created.tag.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[test]
    fn discard_unnamed_project_clears_the_way_for_a_blank_slate() {
        // New, from a named Project: the Unnamed Project row left behind by
        // an earlier session has to go, or get_or_create hands it (cards and
        // all) to the supposedly new project at its first write.
        let mut conn = test_conn();
        let stale = get_or_create_unnamed_project_id(&conn).expect("stale unnamed");
        let stale_tag = summary(&conn, stale).tag;
        import_decklist_into(&mut conn, stale, "1 Sol Ring (c21) 263").expect("import");
        let named = create_project_row(&conn, "Krenko").expect("named");

        let discarded = discard_unnamed_project_row(&conn).expect("discard");

        assert_eq!(discarded.as_deref(), Some(stale_tag.as_str()));
        assert!(load_project(&conn, stale).is_err(), "the stale row is gone");
        assert_eq!(
            summary(&conn, named.id).name,
            "Krenko",
            "the named project the user came from is untouched"
        );
        // And the next write starts genuinely fresh — new row, new tag.
        let fresh = get_or_create_unnamed_project_id(&conn).expect("fresh unnamed");
        assert_ne!(summary(&conn, fresh).tag, stale_tag);
        assert!(cards_for_project(&conn, fresh).expect("cards").is_empty());
    }

    #[test]
    fn discard_unnamed_project_is_a_no_op_with_nothing_to_discard() {
        let conn = test_conn();
        create_project_row(&conn, "Krenko").expect("named");

        assert_eq!(discard_unnamed_project_row(&conn).expect("discard"), None);

        assert_eq!(
            list_project_summaries(&conn).expect("list").len(),
            1,
            "a named project is never mistaken for the Unnamed one"
        );
    }

    #[test]
    fn the_unnamed_project_is_invisible_to_the_picker() {
        let conn = test_conn();
        get_or_create_unnamed_project_id(&conn).expect("create");

        assert!(
            list_project_summaries(&conn).expect("list").is_empty(),
            "an otherwise-empty store should still list no projects"
        );

        create_project_row(&conn, "Krenko").expect("create named");
        let listed = list_project_summaries(&conn).expect("list");
        assert_eq!(
            listed.iter().map(|p| p.name.as_str()).collect::<Vec<_>>(),
            vec!["Krenko"]
        );
    }

    #[test]
    fn update_project_accepts_an_empty_name() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");

        let updated = update_project_row(&conn, id, "", &ProjectSettings::default()).expect("update");

        assert_eq!(updated.name, "");
    }

    #[test]
    fn a_named_project_cannot_be_blanked() {
        let conn = test_conn();
        // With an Unnamed Project already present, blanking a named one
        // would hit the UNIQUE constraint and report the nonsense message
        // `A project named "" already exists.`; without one it would
        // succeed and quietly drop the project out of the picker, which
        // filters `WHERE name <> ''`.
        get_or_create_unnamed_project_id(&conn).expect("create unnamed");
        let named = create_project_row(&conn, "Krenko").expect("create named");
        let settings = ProjectSettings { cols: 4, ..ProjectSettings::default() };

        let updated = update_project_row(&conn, named.id, "   ", &settings)
            .expect("a blank name is ignored, not an error");

        assert_eq!(updated.name, "Krenko", "the stored name stands");
        assert_eq!(
            load_project(&conn, named.id).expect("load").settings.cols,
            4,
            "the settings half of the write still lands"
        );
        assert_eq!(
            list_project_summaries(&conn).expect("list").len(),
            1,
            "and it is still visible to the picker"
        );
    }

    #[test]
    fn get_or_create_unnamed_project_is_idempotent_across_connections() {
        // Two connections onto one shared in-memory database, because
        // every Tauri command opens its own. This does *not* reproduce the
        // interleaving the UNIQUE-violation fallback exists for — that
        // needs both callers inside the same window, which isn't
        // deterministic from here — it pins the outcome the fallback has
        // to produce: one row, whoever asks.
        let winner = Connection::open("file:race-test-db?mode=memory&cache=shared")
            .expect("open shared db");
        // What open_db() runs — SCHEMA alone is only half a current database.
        prepare_db(&winner, None).expect("prepare db");
        let loser = Connection::open("file:race-test-db?mode=memory&cache=shared")
            .expect("open second handle");

        let winner_id = get_or_create_unnamed_project_id(&winner).expect("winner creates");
        let loser_id = get_or_create_unnamed_project_id(&loser).expect("loser must not error");

        assert_eq!(winner_id, loser_id);
    }

    #[test]
    fn naming_an_unnamed_project_preserves_its_tag() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let minted_tag = summary(&conn, id).tag;

        update_project_row(&conn, id, "", &ProjectSettings::default()).expect("write while unnamed");
        let named = update_project_row(&conn, id, "Krenko", &ProjectSettings::default()).expect("name it");

        assert_eq!(named.name, "Krenko");
        assert_eq!(named.tag, minted_tag, "promotion is an UPDATE, so the tag survives");
        assert_eq!(named.id, id, "promotion must not create a second row");
    }

    #[test]
    fn naming_onto_an_existing_name_reports_the_collision() {
        let conn = test_conn();
        create_project_row(&conn, "Krenko").expect("create named");
        let id = get_or_create_unnamed_project_id(&conn).expect("create unnamed");

        let err = update_project_row(&conn, id, "Krenko", &ProjectSettings::default())
            .expect_err("UNIQUE should reject the duplicate name");

        assert_eq!(err, "A project named \"Krenko\" already exists.");
    }

    #[test]
    fn the_quit_prompt_is_offered_by_default() {
        let conn = test_conn();

        assert!(
            !read_quit_prompt_suppressed(&conn).expect("read"),
            "a store that has never been asked offers the prompt"
        );
    }

    #[test]
    fn a_recent_host_survives_the_app_settings_round_trip() {
        // read_/write_recent_hosts share their SQL with the quit prompt's
        // setting and last_project_id; this pins the list-shaped one, which
        // is the only reader that has to decode what it stored.
        let conn = test_conn();
        let hosts = vec![
            RecentHost { host: "10.0.0.5".to_string(), port: 13207 },
            RecentHost { host: "printbox.local".to_string(), port: 9000 },
        ];

        write_recent_hosts(&conn, &hosts).expect("write");

        assert_eq!(read_recent_hosts(&conn).expect("read"), hosts);
    }

    #[test]
    fn switching_the_quit_prompt_off_and_on_again_rewrites_one_row() {
        let conn = test_conn();

        write_quit_prompt_suppressed(&conn, true).expect("suppress");
        assert!(read_quit_prompt_suppressed(&conn).expect("read"));

        // The second write is the one that would fail on the PRIMARY KEY
        // without ON CONFLICT — and un-ticking the box has to be possible,
        // or the setting is a one-way door with no UI to reopen it.
        write_quit_prompt_suppressed(&conn, false).expect("un-suppress");
        assert!(!read_quit_prompt_suppressed(&conn).expect("read"));
    }

    // The store-visible half of the spec's end-to-end script
    // (.scratch/optional-projects/spec.md §10, steps 1-4 and 6), walked as
    // one sequence rather than as separate cases. The tests above each pin
    // one transition; this pins that they compose — in particular that a
    // discard is followed by a *fresh* tag, which only shows up when the
    // steps run in order. The GUI half of the script (the quit prompt, the
    // debounce, the picker) still needs a person; see ticket 13.
    #[test]
    fn the_verification_script_walks_the_store_from_import_to_discard() {
        let mut conn = test_conn();
        // 1. First launch, no projects: importing is what creates the row.
        let id = get_or_create_unnamed_project_id(&conn).expect("first import creates the row");
        let first_tag = summary(&conn, id).tag;
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263\n4 Lightning Bolt")
            .expect("import");
        assert_eq!(cards.len(), 2, "the cards land on the Unnamed Project");
        assert!(
            list_project_summaries(&conn).expect("list").is_empty(),
            "and the picker still shows nothing"
        );

        // 3. Collision: "Krenko" is taken, so only the settled name commits.
        create_project_row(&conn, "Krenko").expect("a named project already exists");
        update_project_row(&conn, id, "Krenko", &ProjectSettings::default())
            .expect_err("the name is taken");

        // 2. Generate, then name: the tag — and with it the cards — survives.
        let named = update_project_row(&conn, id, "Krenko Goblins", &ProjectSettings::default())
            .expect("the settled name commits");
        assert_eq!(named.tag, first_tag, "promotion never re-mints the tag");
        assert_eq!(
            cards_for_project(&conn, id).expect("cards").len(),
            2,
            "and the cards are still attached to it"
        );

        // 4. Clearing the name reverts rather than un-naming, so the row
        //    stays findable and the UNIQUE constraint is never tested.
        let blanked = update_project_row(&conn, id, "", &ProjectSettings::default())
            .expect("a blank name is ignored, not an error");
        assert_eq!(blanked.name, "Krenko Goblins");

        // 6. New with cards: the discard deletes the row, and the next
        //    import mints a tag of its own.
        delete_project_row(&conn, id).expect("discard");
        let next_id = get_or_create_unnamed_project_id(&conn).expect("the next import");
        let next = summary(&conn, next_id);
        assert_ne!(next.tag, first_tag, "a discarded tag is never handed back");
        assert!(
            cards_for_project(&conn, next_id).expect("cards").is_empty(),
            "and the new slate is empty"
        );
    }

    #[test]
    fn create_project_still_rejects_an_empty_name() {
        let conn = test_conn();

        let err = create_project_row(&conn, "   ").expect_err("empty name should be rejected");

        assert_eq!(err, "Project name is required.");
        assert!(list_project_summaries(&conn).expect("list").is_empty());
    }

    #[test]
    fn parse_decklist_accepts_x_after_quantity() {
        let entries = parse_decklist_text("4x Lightning Bolt\n2X Sol Ring (c21) 263\n4 Plains");
        assert_eq!(entries.len(), 3);
        assert_eq!((entries[0].quantity, entries[0].name.as_str()), (4, "Lightning Bolt"));
        assert_eq!((entries[1].quantity, entries[1].name.as_str()), (2, "Sol Ring"));
        assert_eq!(entries[1].set_code.as_deref(), Some("c21"));
        assert_eq!((entries[2].quantity, entries[2].name.as_str()), (4, "Plains"));
    }

    #[test]
    fn parse_decklist_reads_a_set_less_collector_hint() {
        let entries = parse_decklist_text(
            "1 Sol Ring 263\n2 History of Benalia 21p\n1 Borrowing 100,000 Arrows\n1 234",
        );
        assert_eq!(entries.len(), 4);
        assert_eq!(entries[0].name, "Sol Ring");
        assert_eq!(entries[0].set_code, None);
        assert_eq!(entries[0].collector_number.as_deref(), Some("263"));
        assert_eq!(entries[1].collector_number.as_deref(), Some("21p"));
        // Tokens that aren't strictly digits(+one letter) stay in the name.
        assert_eq!(entries[2].name, "Borrowing 100,000 Arrows");
        assert_eq!(entries[2].collector_number, None);
        // A bare number alone is a name, not an empty name + hint.
        assert_eq!(entries[3].name, "234");
        assert_eq!(entries[3].collector_number, None);
    }

    #[test]
    fn parse_decklist_drops_foil_markers_and_keeps_star_collectors() {
        // Moxfield writes "(40K)", Archidekt "(40k)"; both mark a foil with
        // a trailing *F*. The ★ belongs to the surge foil's collector number.
        let entries = parse_decklist_text(
            "1 Arcane Signet (40K) 229★ *F*\n\
             5 Island (40k) 307★ *F*\n\
             1 Inquisitor Greyfax (40K) 3 *F*\n\
             1 Sol Ring (cmm) 410 *E*\n\
             1 Sol Ring *F*",
        );
        assert_eq!(entries.len(), 5);
        assert_eq!(entries[0].name, "Arcane Signet");
        assert_eq!(entries[0].set_code.as_deref(), Some("40k"));
        assert_eq!(entries[0].collector_number.as_deref(), Some("229★"));
        assert_eq!(entries[0].raw_line, "1 Arcane Signet (40K) 229★ *F*");
        assert_eq!((entries[1].quantity, entries[1].collector_number.as_deref()), (5, Some("307★")));
        assert_eq!(entries[2].collector_number.as_deref(), Some("3"));
        assert_eq!(entries[3].collector_number.as_deref(), Some("410"));
        assert_eq!(entries[4].name, "Sol Ring");
        assert_eq!(entries[4].collector_number, None);
    }

    #[test]
    fn distinct_collector_hints_of_one_name_both_import() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring 263\n1 Sol Ring 116")
            .expect("import");
        assert_eq!(cards.len(), 2, "different hints are different printings");

        // But the same hint pasted again is the same card.
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring 263").expect("re-import");
        assert_eq!(cards.len(), 2);
    }

    #[test]
    fn a_resolved_card_still_dedups_its_original_line() {
        // A name-only (or hint) line gains set/collector when the
        // post-import resolve pins it — re-pasting the original decklist
        // must still match the row it created, not import a duplicate.
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "4 Lightning Bolt\n1 Sol Ring 263")
            .expect("import");
        assert_eq!(cards.len(), 2);
        apply_card_resolution(
            &conn,
            &CardResolutionUpdate {
                card_id: cards[0].id,
                scryfall_id: "bolt-id".to_string(),
                name: "Lightning Bolt".to_string(),
                set_code: "clu".to_string(),
                collector_number: "141".to_string(),
                lang: "en".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
        )
        .expect("resolve bolt");
        apply_card_resolution(
            &conn,
            &CardResolutionUpdate {
                card_id: cards[1].id,
                scryfall_id: "sol-id".to_string(),
                name: "Sol Ring".to_string(),
                set_code: "c21".to_string(),
                collector_number: "263".to_string(),
                lang: "en".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
        )
        .expect("resolve sol ring");

        let cards = import_decklist_into(&mut conn, id, "4 Lightning Bolt\n1 Sol Ring 263")
            .expect("re-paste the same decklist");
        assert_eq!(cards.len(), 2, "no duplicates after resolution reshaped the rows");
    }

    fn _resolved(raw_line: &str, name: &str, set: &str, cn: &str) -> ResolvedImportCard {
        ResolvedImportCard {
            raw_line: raw_line.to_string(),
            quantity: 1,
            name: name.to_string(),
            printed_name: None,
            flavor_name: None,
            set_code: set.to_string(),
            collector_number: cn.to_string(),
            scryfall_id: format!("{set}-{cn}"),
            lang: "en".to_string(),
            rarity: None,
        }
    }

    #[test]
    fn import_resolved_cards_inserts_pinned_rows_and_dedups() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");

        let cards = import_resolved_cards_into(
            &mut conn,
            id,
            "1 Sol Ring (c21) 263\n1 Lightning Bolt",
            &[
                _resolved("1 Sol Ring (c21) 263", "Sol Ring", "c21", "263"),
                _resolved("1 Lightning Bolt", "Lightning Bolt", "clu", "141"),
            ],
        )
        .expect("import");
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[0].scryfall_id.as_deref(), Some("c21-263"));
        assert_eq!(cards[1].set_code.as_deref(), Some("clu"));

        // Re-importing a card already in the deck adds its copies to it.
        let cards = import_resolved_cards_into(
            &mut conn,
            id,
            "1 Sol Ring (c21) 263",
            &[_resolved("1 Sol Ring (c21) 263", "Sol Ring", "c21", "263")],
        )
        .expect("re-import");
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[0].quantity, Some(2));
        assert_eq!(cards[1].quantity, Some(1));
    }

    #[test]
    fn a_card_listed_twice_in_one_import_is_one_card() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_resolved_cards_into(
            &mut conn,
            id,
            "1 Sol Ring\n2 Sol Ring",
            &[
                _resolved("1 Sol Ring", "Sol Ring", "c21", "263"),
                ResolvedImportCard { quantity: 2, .._resolved("2 Sol Ring", "Sol Ring", "c21", "263") },
            ],
        )
        .expect("import");
        assert_eq!(cards.len(), 1);
        assert_eq!(cards[0].quantity, Some(3));
    }

    #[test]
    fn an_import_adds_to_the_plain_row_not_one_with_mpc_art() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        conn.execute(
            "INSERT INTO custom_images
                (content_hash, label, original_filename, file_name, thumb_name, created_at)
             VALUES ('h1', 'Sol Ring', 'sol.png', 'h1.png', 'h1_thumb.jpg', '1')",
            [],
        )
        .expect("image");
        let image_id = conn.last_insert_rowid();
        let sol = _resolved("1 Sol Ring", "Sol Ring", "c21", "263");
        // A plain Sol Ring, then the MPC Fill tab's own Sol Ring card.
        import_resolved_cards_into(&mut conn, id, "1 Sol Ring", &[sol.clone()]).expect("import");
        add_card_with_face_art_into(&mut conn, id, &sol, 0, 1, image_id).expect("mpc add");
        let cards = import_resolved_cards_into(&mut conn, id, "2 Sol Ring", &[
            ResolvedImportCard { quantity: 2, ..sol },
        ])
        .expect("import again");
        // Both answer to the line; the plain card takes its copies.
        assert_eq!(cards.len(), 2);
        let mpc = cards.iter().find(|c| !c.face_art.is_empty()).expect("mpc row");
        let plain = cards.iter().find(|c| c.face_art.is_empty()).expect("plain row");
        assert_eq!(mpc.quantity, Some(1));
        assert_eq!(plain.quantity, Some(3));
    }

    #[test]
    fn flavor_names_are_stored_resolved_and_backfilled() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let najeela = ResolvedImportCard {
            flavor_name: Some("Cloud Strife".to_string()),
            .._resolved("1 Cloud Strife", "Najeela, the Blade-Blossom", "fca", "42")
        };
        let bolt = _resolved("1 Lightning Bolt", "Lightning Bolt", "lea", "161");
        let cards = import_resolved_cards_into(&mut conn, id, "x", &[najeela, bolt.clone()])
            .expect("import");
        assert_eq!(cards[0].flavor_name.as_deref(), Some("Cloud Strife"));
        assert_eq!(cards[1].flavor_name, None);

        // A different printing brings its own (here: none).
        apply_card_resolution(
            &conn,
            &CardResolutionUpdate {
                card_id: cards[0].id,
                scryfall_id: "other".to_string(),
                name: "Najeela, the Blade-Blossom".to_string(),
                set_code: "bbd".to_string(),
                collector_number: "1".to_string(),
                lang: "en".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
        )
        .expect("resolve");
        assert_eq!(cards_for_project(&conn, id).expect("cards")[0].flavor_name, None);

        let backfill = HashMap::from([(bolt.scryfall_id.clone(), "Shock Wave".to_string())]);
        set_card_flavor_names_in(&mut conn, id, &backfill).expect("backfill");
        assert_eq!(
            cards_for_project(&conn, id).expect("cards")[1].flavor_name.as_deref(),
            Some("Shock Wave")
        );
    }

    #[test]
    fn different_languages_of_one_printing_coexist() {
        // Language is part of a printing's identity: the Italian and
        // English Sol Ring of the same set/collector are different cards
        // in a deck — but re-importing the same language still dedups.
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let en = _resolved("1 Sol Ring (c21) 263", "Sol Ring", "c21", "263");
        let it = ResolvedImportCard {
            lang: "it".to_string(),
            scryfall_id: "sol-it".to_string(),
            printed_name: Some("Anello Solare".to_string()),
            flavor_name: None,
            ..en.clone()
        };
        let cards = import_resolved_cards_into(&mut conn, id, "x", &[en.clone(), it.clone()])
            .expect("import both languages");
        assert_eq!(cards.len(), 2);

        let cards = import_resolved_cards_into(&mut conn, id, "x", &[en, it])
            .expect("re-import");
        assert_eq!(cards.len(), 2, "same-language re-imports dedup");
    }

    #[test]
    fn a_german_line_repaste_dedups_through_printed_name() {
        // "1 Aang der Luftnomade 210" resolves to a row whose `name` is the
        // English oracle name; the typed German text survives only as
        // printed_name — the dedup keys must reach it, or re-pasting the
        // original decklist duplicates the card.
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let de = ResolvedImportCard {
            raw_line: "1 Aang der Luftnomade 210".to_string(),
            quantity: 1,
            name: "Aang, Air Nomad".to_string(),
            printed_name: Some("Aang der Luftnomade".to_string()),
            flavor_name: None,
            set_code: "tle".to_string(),
            collector_number: "210".to_string(),
            scryfall_id: "aang-de".to_string(),
            lang: "de".to_string(),
            rarity: None,
        };
        let cards =
            import_resolved_cards_into(&mut conn, id, "1 Aang der Luftnomade 210", &[de.clone()])
                .expect("import");
        assert_eq!(cards.len(), 1);
        assert_eq!(cards[0].printed_name.as_deref(), Some("Aang der Luftnomade"));

        // The re-paste arrives as the same resolved card (same set/collector
        // tier) — and even a legacy-path re-import of the raw German line
        // matches through the printed-name key.
        let cards =
            import_resolved_cards_into(&mut conn, id, "1 Aang der Luftnomade 210", &[de])
                .expect("re-import");
        assert_eq!(cards.len(), 1);
        assert_eq!(cards[0].quantity, Some(2), "the re-paste added its copy");
        let cards = import_decklist_into(&mut conn, id, "1 Aang der Luftnomade 210")
            .expect("legacy re-import of the raw line");
        assert_eq!(cards.len(), 1, "printed-name dedup tier caught it");
    }

    #[test]
    fn import_defaults_roundtrip_and_start_absent() {
        let conn = test_conn();
        assert_eq!(read_app_setting(&conn, IMPORT_DEFAULTS_KEY).expect("read"), None);
        let json = r#"{"preferred_lang":"ja","lang_any":true,"import_art_source":"mpc"}"#;
        write_app_setting(&conn, IMPORT_DEFAULTS_KEY, json).expect("write");
        assert_eq!(
            read_app_setting(&conn, IMPORT_DEFAULTS_KEY).expect("read").as_deref(),
            Some(json)
        );
    }

    #[test]
    fn add_cards_mode_roundtrips_and_defaults_to_search() {
        let conn = test_conn();
        assert_eq!(read_add_cards_mode(&conn).expect("default"), "search");
        write_add_cards_mode(&conn, "paste").expect("set paste");
        assert_eq!(read_add_cards_mode(&conn).expect("read"), "paste");
        write_add_cards_mode(&conn, "search").expect("set search");
        assert_eq!(read_add_cards_mode(&conn).expect("read"), "search");
        assert!(write_add_cards_mode(&conn, "list").is_err());
        assert_eq!(read_add_cards_mode(&conn).expect("unchanged"), "search");
    }

    #[test]
    fn grid_card_zoom_roundtrips_and_defaults_to_actual_size() {
        let conn = test_conn();
        assert_eq!(read_grid_card_zoom(&conn).expect("default"), 1.0);
        write_grid_card_zoom(&conn, 0.65).expect("set");
        assert_eq!(read_grid_card_zoom(&conn).expect("read"), 0.65);
        assert!(write_grid_card_zoom(&conn, 0.0).is_err());
        assert!(write_grid_card_zoom(&conn, f64::NAN).is_err());
        assert_eq!(read_grid_card_zoom(&conn).expect("unchanged"), 0.65);
        // A stored value from somewhere else that's out of range reads as 1.0.
        write_app_setting(&conn, GRID_CARD_ZOOM_KEY, "9").expect("raw");
        assert_eq!(read_grid_card_zoom(&conn).expect("fallback"), 1.0);
    }

    #[test]
    fn display_calibrations_set_clear_and_survive_bad_json() {
        let conn = test_conn();
        assert!(read_display_calibrations(&conn).expect("empty").is_empty());
        write_display_calibration(&conn, "610-a050-0", Some(301.5)).expect("set");
        write_display_calibration(&conn, "unknown", Some(5.0)).expect("set unknown");
        let map = read_display_calibrations(&conn).expect("read");
        assert_eq!(map.get("610-a050-0"), Some(&301.5));
        assert_eq!(map.get("unknown"), Some(&5.0));
        write_display_calibration(&conn, "610-a050-0", None).expect("clear");
        let map = read_display_calibrations(&conn).expect("read");
        assert!(!map.contains_key("610-a050-0"));
        assert!(write_display_calibration(&conn, "x", Some(-1.0)).is_err());
        assert!(write_display_calibration(&conn, "", Some(1.0)).is_err());
        write_app_setting(&conn, DISPLAY_CALIBRATIONS_KEY, "not json").expect("raw");
        assert!(read_display_calibrations(&conn).expect("bad json").is_empty());
    }

    #[test]
    fn deck_view_mode_roundtrips_and_defaults_to_grid() {
        let conn = test_conn();
        assert_eq!(read_deck_view_mode(&conn).expect("default"), "grid");
        write_deck_view_mode(&conn, "row").expect("set row");
        assert_eq!(read_deck_view_mode(&conn).expect("read"), "row");
        write_deck_view_mode(&conn, "grid").expect("set grid");
        assert_eq!(read_deck_view_mode(&conn).expect("grid again"), "grid");
        write_deck_view_mode(&conn, "row").expect("row again");
        assert!(write_deck_view_mode(&conn, "cards").is_err());
        assert_eq!(read_deck_view_mode(&conn).expect("unchanged"), "row");
        write_app_setting(&conn, DECK_VIEW_MODE_KEY, "cards").expect("raw");
        assert_eq!(read_deck_view_mode(&conn).expect("unexpected"), "grid");
    }

    #[test]
    fn decklist_panels_roundtrip_and_default_to_shown() {
        let conn = test_conn();
        let shown =
            DecklistPanels { sidebar_hidden: false, add_cards_hidden: false, card_status_hidden: false, bulk_menu_hidden: false };
        assert_eq!(read_decklist_panels(&conn).expect("default"), shown);
        write_decklist_panel_hidden(&conn, "sidebar", true).expect("hide sidebar");
        assert_eq!(
            read_decklist_panels(&conn).expect("sidebar hidden"),
            DecklistPanels { sidebar_hidden: true, add_cards_hidden: false, card_status_hidden: false, bulk_menu_hidden: false }
        );
        write_decklist_panel_hidden(&conn, "add_cards", true).expect("hide add cards");
        write_decklist_panel_hidden(&conn, "sidebar", false).expect("show sidebar");
        assert_eq!(
            read_decklist_panels(&conn).expect("add cards hidden"),
            DecklistPanels { sidebar_hidden: false, add_cards_hidden: true, card_status_hidden: false, bulk_menu_hidden: false }
        );
        write_decklist_panel_hidden(&conn, "card_status", true).expect("hide card status");
        assert_eq!(
            read_decklist_panels(&conn).expect("card status hidden"),
            DecklistPanels { sidebar_hidden: false, add_cards_hidden: true, card_status_hidden: true, bulk_menu_hidden: false }
        );
        write_decklist_panel_hidden(&conn, "bulk_menu", true).expect("hide bulk menu");
        assert_eq!(
            read_decklist_panels(&conn).expect("bulk menu hidden"),
            DecklistPanels { sidebar_hidden: false, add_cards_hidden: true, card_status_hidden: true, bulk_menu_hidden: true }
        );
        assert!(write_decklist_panel_hidden(&conn, "tabs", true).is_err());
    }

    #[test]
    fn show_digital_printings_setting_roundtrips() {
        let conn = test_conn();
        assert!(!read_show_digital_printings(&conn).expect("default off"));
        write_show_digital_printings(&conn, true).expect("enable");
        assert!(read_show_digital_printings(&conn).expect("read"));
        write_show_digital_printings(&conn, false).expect("disable");
        assert!(!read_show_digital_printings(&conn).expect("read"));
    }

    #[test]
    fn image_cache_setting_defaults_on_and_roundtrips() {
        let conn = test_conn();
        assert!(read_image_cache_enabled(&conn).expect("absent means on"));
        write_image_cache_enabled(&conn, false).expect("disable");
        assert!(!read_image_cache_enabled(&conn).expect("read"));
        write_image_cache_enabled(&conn, true).expect("enable");
        assert!(read_image_cache_enabled(&conn).expect("read"));
    }

    #[test]
    fn power_user_mode_setting_defaults_off_and_roundtrips() {
        let conn = test_conn();
        assert!(!read_power_user_mode(&conn).expect("absent means off"));
        write_power_user_mode(&conn, true).expect("enable");
        assert!(read_power_user_mode(&conn).expect("read"));
        write_power_user_mode(&conn, false).expect("disable");
        assert!(!read_power_user_mode(&conn).expect("read"));
    }

    #[test]
    fn card_db_prompt_dismissed_setting_roundtrips() {
        let conn = test_conn();
        assert!(!read_card_db_prompt_dismissed(&conn).expect("default: keep asking"));
        write_card_db_prompt_dismissed(&conn, true).expect("dismiss");
        assert!(read_card_db_prompt_dismissed(&conn).expect("read"));
    }

    #[test]
    fn registration_conflict_ignored_setting_roundtrips() {
        let conn = test_conn();
        assert!(!read_registration_conflict_ignored(&conn).expect("default: warn"));
        write_registration_conflict_ignored(&conn, true).expect("ignore");
        assert!(read_registration_conflict_ignored(&conn).expect("read"));
        write_registration_conflict_ignored(&conn, false).expect("show again");
        assert!(!read_registration_conflict_ignored(&conn).expect("read"));
    }

    #[test]
    fn patch_notes_seen_version_setting_roundtrips() {
        let conn = test_conn();
        assert_eq!(
            read_app_setting(&conn, PATCH_NOTES_SEEN_VERSION_KEY).expect("default: never seen"),
            None
        );
        write_app_setting(&conn, PATCH_NOTES_SEEN_VERSION_KEY, "0.2.1").expect("mark seen");
        assert_eq!(
            read_app_setting(&conn, PATCH_NOTES_SEEN_VERSION_KEY).expect("read").as_deref(),
            Some("0.2.1")
        );
        // A later release overwrites, not appends — the upsert contract.
        write_app_setting(&conn, PATCH_NOTES_SEEN_VERSION_KEY, "0.3.0").expect("supersede");
        assert_eq!(
            read_app_setting(&conn, PATCH_NOTES_SEEN_VERSION_KEY).expect("read").as_deref(),
            Some("0.3.0")
        );
    }

    #[test]
    fn completed_tutorials_accumulate_without_duplicates() {
        let conn = test_conn();
        assert!(read_completed_tutorials(&conn).expect("default: none").is_empty());
        add_completed_tutorial(&conn, "connect").expect("mark");
        add_completed_tutorial(&conn, "decklist").expect("mark");
        add_completed_tutorial(&conn, "connect").expect("re-mark is a no-op");
        assert_eq!(
            read_completed_tutorials(&conn).expect("read"),
            vec!["connect".to_string(), "decklist".to_string()]
        );
        remove_completed_tutorials(&conn, &["connect".to_string()]).expect("unmark");
        assert_eq!(read_completed_tutorials(&conn).expect("read"), vec!["decklist".to_string()]);
        // A corrupt value reads as empty rather than erroring the prompt.
        write_app_setting(&conn, TUTORIALS_COMPLETED_KEY, "not json").expect("corrupt");
        assert!(read_completed_tutorials(&conn).expect("read").is_empty());
    }

    #[test]
    fn lang_any_setting_roundtrips_through_project_settings() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        assert!(!load_project(&conn, id).expect("load").settings.lang_any);
        let settings = ProjectSettings { lang_any: true, ..ProjectSettings::default() };
        update_project_row(&conn, id, "", &settings).expect("update");
        assert!(load_project(&conn, id).expect("load").settings.lang_any);
    }

    #[test]
    fn sort_primary_setting_roundtrips_through_project_settings() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        assert_eq!(load_project(&conn, id).expect("load").settings.sort_primary, "Name");
        let settings =
            ProjectSettings { sort_primary: "Set".to_string(), ..ProjectSettings::default() };
        update_project_row(&conn, id, "", &settings).expect("update");
        assert_eq!(load_project(&conn, id).expect("load").settings.sort_primary, "Set");
    }

    #[test]
    fn sort_descending_roundtrips_and_defaults_off() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        assert!(!load_project(&conn, id).expect("load").settings.sort_descending);
        let settings = ProjectSettings {
            sort_primary: "Mana Value".to_string(),
            sort_descending: true,
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("update");
        let loaded = load_project(&conn, id).expect("load").settings;
        assert_eq!(loaded.sort_primary, "Mana Value");
        assert!(loaded.sort_descending);
    }

    #[test]
    fn set_card_sort_data_backfills_by_printing_within_the_project() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let other = create_project_row(&conn, "Other").expect("other").id;
        let bolt = _resolved("1 Lightning Bolt (clu) 141", "Lightning Bolt", "clu", "141");
        import_resolved_cards_into(&mut conn, id, "x", &[bolt.clone()]).expect("import");
        import_resolved_cards_into(&mut conn, other, "x", &[bolt]).expect("import other");
        let before = &cards_for_project(&conn, id).expect("cards")[0];
        assert!(before.type_line.is_none() && before.mana_value.is_none() && before.colors.is_none());

        let data = HashMap::from([(
            "clu-141".to_string(),
            CardSortData {
                type_line: Some("Instant".to_string()),
                mana_value: Some(1.0),
                colors: Some("R".to_string()),
            },
        )]);
        set_card_sort_data_in(&mut conn, id, &data).expect("backfill");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.type_line.as_deref(), Some("Instant"));
        assert_eq!(card.mana_value, Some(1.0));
        assert_eq!(card.colors.as_deref(), Some("R"));
        assert!(
            cards_for_project(&conn, other).expect("cards")[0].type_line.is_none(),
            "another project's rows are left alone"
        );
    }

    #[test]
    fn cutter_settings_roundtrip_through_project_settings() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let loaded = load_project(&conn, id).expect("load").settings;
        assert_eq!(loaded.cutter, "none");
        assert_eq!(loaded.cutter_mark_style, "three_point");
        assert_eq!(loaded.cutter_orientation, "portrait");
        assert_eq!(loaded.cutter_inset_mm, 10.0);
        assert!(!loaded.hide_cutter_marks_front);
        assert!(loaded.hide_cutter_marks_back);

        let settings = ProjectSettings {
            cutter: "silhouette".to_string(),
            cutter_mark_style: "four_point".to_string(),
            cutter_orientation: "landscape".to_string(),
            cutter_inset_mm: 15.875,
            hide_cutter_marks_front: true,
            hide_cutter_marks_back: false,
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("update");
        let loaded = load_project(&conn, id).expect("load").settings;
        assert_eq!(loaded.cutter, "silhouette");
        assert_eq!(loaded.cutter_mark_style, "four_point");
        assert_eq!(loaded.cutter_orientation, "landscape");
        assert_eq!(loaded.cutter_inset_mm, 15.875);
        assert!(loaded.hide_cutter_marks_front);
        assert!(!loaded.hide_cutter_marks_back);
    }

    #[test]
    fn guide_style_settings_roundtrip_through_project_settings() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let loaded = load_project(&conn, id).expect("load").settings;
        assert_eq!(loaded.page_guide_width_pt, Some(0.75));
        assert_eq!(loaded.card_guide_color, "#00AA50");
        assert_eq!(loaded.page_guide_color, "#000000");
        assert_eq!(loaded.card_guide_line, "solid");
        assert_eq!(loaded.page_guide_line, "solid");
        assert_eq!(loaded.card_guide_corners, "square");
        assert_eq!(loaded.corner_radius, "modern");
        assert_eq!(loaded.custom_corner_radius_mm, 2.5);
        assert_eq!(loaded.card_guide_offset_mm, 0.0);

        let settings = ProjectSettings {
            page_guide_width_pt: Some(1.5),
            card_guide_color: "#39FF14".to_string(),
            page_guide_color: "#FF00FF".to_string(),
            card_guide_line: "dashed".to_string(),
            page_guide_line: "dashed".to_string(),
            card_guide_corners: "rounded".to_string(),
            corner_radius: "custom".to_string(),
            custom_corner_radius_mm: 3.2,
            card_guide_offset_mm: 0.75,
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("update");
        let loaded = load_project(&conn, id).expect("load").settings;
        assert_eq!(loaded.card_guide_offset_mm, 0.75);
        assert_eq!(loaded.corner_radius, "custom");
        assert_eq!(loaded.custom_corner_radius_mm, 3.2);
        assert_eq!(loaded.page_guide_width_pt, Some(1.5));
        assert_eq!(loaded.card_guide_color, "#39FF14");
        assert_eq!(loaded.page_guide_color, "#FF00FF");
        assert_eq!(loaded.card_guide_line, "dashed");
        assert_eq!(loaded.page_guide_line, "dashed");
        assert_eq!(loaded.card_guide_corners, "rounded");
    }

    #[test]
    fn unset_page_guide_width_loads_as_the_card_guide_width() {
        // A project from before the two widths split: its Page Guides were
        // drawn at guide_width_pt, and must keep printing that way.
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let settings = ProjectSettings {
            guide_width_pt: 1.25,
            page_guide_width_pt: None,
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("update");
        let loaded = load_project(&conn, id).expect("load").settings;
        assert_eq!(loaded.page_guide_width_pt, Some(1.25));
    }

    #[test]
    fn guide_style_settings_default_when_an_older_frontend_omits_them() {
        let mut json = serde_json::to_value(ProjectSettings::default()).expect("serialize");
        let obj = json.as_object_mut().expect("object");
        for key in [
            "page_guide_width_pt",
            "card_guide_color",
            "page_guide_color",
            "card_guide_line",
            "page_guide_line",
            "card_guide_corners",
            "corner_radius",
            "custom_corner_radius_mm",
            "card_guide_offset_mm",
        ] {
            obj.remove(key);
        }
        let settings: ProjectSettings = serde_json::from_value(json).expect("deserialize");
        assert_eq!(settings.page_guide_width_pt, None);
        assert_eq!(settings.card_guide_color, "#00AA50");
        assert_eq!(settings.page_guide_line, "solid");
        assert_eq!(settings.card_guide_corners, "square");
        assert_eq!(settings.corner_radius, "modern");
        assert_eq!(settings.custom_corner_radius_mm, 2.5);
        assert_eq!(settings.card_guide_offset_mm, 0.0);
    }

    #[test]
    fn export_output_settings_roundtrip_through_project_settings() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let loaded = load_project(&conn, id).expect("load").settings;
        assert_eq!(loaded.export_image_format, "jpg");
        assert!(!loaded.export_with_bleed);
        assert_eq!(loaded.export_bleed_mm, 3.0);
        assert!(!loaded.export_use_card_names);
        assert_eq!(loaded.export_reverse_fill, "back_image");
        assert!(loaded.export_back_faces_as_reverse);

        let settings = ProjectSettings {
            export_image_format: "png".to_string(),
            export_with_bleed: true,
            export_bleed_mm: 2.5,
            export_use_card_names: true,
            export_reverse_fill: "blank".to_string(),
            export_back_faces_as_reverse: false,
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("update");
        let loaded = load_project(&conn, id).expect("load").settings;
        assert_eq!(loaded.export_image_format, "png");
        assert!(loaded.export_with_bleed);
        assert_eq!(loaded.export_bleed_mm, 2.5);
        assert!(loaded.export_use_card_names);
        assert_eq!(loaded.export_reverse_fill, "blank");
        assert!(!loaded.export_back_faces_as_reverse);
    }

    #[test]
    fn library_upscale_settings_roundtrip_as_an_opaque_string() {
        let conn = test_conn();
        assert_eq!(read_app_setting(&conn, LIBRARY_UPSCALE_SETTINGS_KEY).expect("read"), None);
        write_app_setting(&conn, LIBRARY_UPSCALE_SETTINGS_KEY, r#"{"model":"x","dpi_targets":[1200]}"#)
            .expect("write");
        assert_eq!(
            read_app_setting(&conn, LIBRARY_UPSCALE_SETTINGS_KEY).expect("read").as_deref(),
            Some(r#"{"model":"x","dpi_targets":[1200]}"#)
        );
        write_app_setting(&conn, LIBRARY_UPSCALE_SETTINGS_KEY, "{}").expect("overwrite");
        assert_eq!(
            read_app_setting(&conn, LIBRARY_UPSCALE_SETTINGS_KEY).expect("read").as_deref(),
            Some("{}")
        );
    }

    #[test]
    fn rarity_is_stored_with_the_pinned_printing() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let sol = ResolvedImportCard {
            rarity: Some("uncommon".to_string()),
            .._resolved("1 Sol Ring (c21) 263", "Sol Ring", "c21", "263")
        };
        let cards = import_resolved_cards_into(&mut conn, id, "x", &[sol]).expect("import");
        assert_eq!(cards[0].rarity.as_deref(), Some("uncommon"));

        // A printing change replaces the rarity, and one with none known
        // clears it rather than keeping the old printing's.
        apply_card_resolution(
            &conn,
            &CardResolutionUpdate {
                card_id: cards[0].id,
                scryfall_id: "sol-sld".to_string(),
                name: "Sol Ring".to_string(),
                set_code: "sld".to_string(),
                collector_number: "1".to_string(),
                lang: "en".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
        )
        .expect("change printing");
        assert_eq!(cards_for_project(&conn, id).expect("cards")[0].rarity, None);
    }

    #[test]
    fn set_card_rarities_backfills_by_printing_within_the_project() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let other = create_project_row(&conn, "Other").expect("other").id;
        let bolt = _resolved("1 Lightning Bolt (clu) 141", "Lightning Bolt", "clu", "141");
        import_resolved_cards_into(&mut conn, id, "x", &[bolt.clone()]).expect("import");
        import_resolved_cards_into(&mut conn, other, "x", &[bolt]).expect("import other");

        let rarities = HashMap::from([("clu-141".to_string(), "common".to_string())]);
        set_card_rarities_in(&mut conn, id, &rarities).expect("backfill");
        assert_eq!(cards_for_project(&conn, id).expect("cards")[0].rarity.as_deref(), Some("common"));
        assert_eq!(
            cards_for_project(&conn, other).expect("cards")[0].rarity,
            None,
            "another project's rows are left alone"
        );
    }

    #[test]
    fn settings_presets_are_kept_per_kind() {
        let conn = test_conn();
        let pdf = settings_presets_key("pdf").expect("pdf");
        let zip = settings_presets_key("zip").expect("zip");
        let decklist = settings_presets_key("decklist").expect("decklist");
        assert_ne!(pdf, zip);
        assert_ne!(pdf, decklist);
        assert_ne!(zip, decklist);
        assert_eq!(read_app_setting(&conn, pdf).expect("read"), None);
        write_app_setting(&conn, pdf, r#"{"version":1,"presets":[]}"#).expect("write");
        assert_eq!(
            read_app_setting(&conn, pdf).expect("read").as_deref(),
            Some(r#"{"version":1,"presets":[]}"#)
        );
        assert_eq!(read_app_setting(&conn, zip).expect("read"), None);
        assert_eq!(read_app_setting(&conn, decklist).expect("read"), None);
    }

    #[test]
    fn settings_presets_reject_an_unknown_kind() {
        assert!(settings_presets_key("export").is_err());
        assert!(settings_presets_key("").is_err());
    }

    #[test]
    fn mpc_fill_language_defaults_to_any_and_roundtrips() {
        let conn = test_conn();
        assert_eq!(read_mpc_fill_language(&conn).expect("read"), "any");
        for value in ["card", "JA", "any"] {
            write_mpc_fill_language(&conn, value).expect("write");
            assert_eq!(read_mpc_fill_language(&conn).expect("read"), value);
        }
        assert!(write_mpc_fill_language(&conn, "ja").is_err());
        assert!(write_mpc_fill_language(&conn, "klingon").is_err());
        // Garbage already stored reads as the default.
        write_app_setting(&conn, MPC_FILL_LANGUAGE_KEY, "??").expect("raw");
        assert_eq!(read_mpc_fill_language(&conn).expect("read"), "any");
    }

    #[test]
    fn mpc_library_page_size_defaults_to_60_and_roundtrips() {
        let conn = test_conn();
        assert_eq!(read_mpc_library_page_size(&conn).expect("read"), 60);
        for size in [30, 120, 60] {
            write_mpc_library_page_size(&conn, size).expect("write");
            assert_eq!(read_mpc_library_page_size(&conn).expect("read"), size);
        }
        assert!(write_mpc_library_page_size(&conn, 45).is_err());
        // Garbage already stored reads as the default.
        write_app_setting(&conn, MPC_LIBRARY_PAGE_SIZE_KEY, "lots").expect("raw");
        assert_eq!(read_mpc_library_page_size(&conn).expect("read"), 60);
        write_app_setting(&conn, MPC_LIBRARY_PAGE_SIZE_KEY, "45").expect("raw");
        assert_eq!(read_mpc_library_page_size(&conn).expect("read"), 60);
    }

    #[test]
    fn import_art_source_roundtrips_and_defaults_to_scryfall() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        assert_eq!(load_project(&conn, id).expect("load").settings.import_art_source, "scryfall");
        let settings = ProjectSettings {
            import_art_source: "mpc".to_string(),
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("update");
        assert_eq!(load_project(&conn, id).expect("load").settings.import_art_source, "mpc");
        let mut json = serde_json::to_value(ProjectSettings::default()).expect("serialize");
        json.as_object_mut().expect("object").remove("import_art_source");
        let settings: ProjectSettings = serde_json::from_value(json).expect("deserialize");
        assert_eq!(settings.import_art_source, "scryfall");
    }

    #[test]
    fn custom_upscale_roundtrips_and_defaults_to_target() {
        let conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        // The column's own default is the old "off", which now reads as "target".
        assert_eq!(load_project(&conn, id).expect("load").settings.custom_upscale, "target");

        let settings = ProjectSettings {
            custom_upscale: "native".to_string(),
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("update");
        assert_eq!(load_project(&conn, id).expect("load").settings.custom_upscale, "native");

        // A frontend build that predates the setting must not wipe it to
        // anything but the default.
        let mut json = serde_json::to_value(ProjectSettings::default()).expect("serialize");
        json.as_object_mut().expect("object").remove("custom_upscale");
        let settings: ProjectSettings = serde_json::from_value(json).expect("deserialize");
        assert_eq!(settings.custom_upscale, "target");

        let settings = ProjectSettings {
            custom_upscale: "off".to_string(),
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("update");
        assert_eq!(load_project(&conn, id).expect("load").settings.custom_upscale, "target");
    }

    #[test]
    fn export_output_settings_default_when_an_older_frontend_omits_them() {
        let mut json = serde_json::to_value(ProjectSettings::default()).expect("serialize");
        let obj = json.as_object_mut().expect("object");
        obj.remove("export_image_format");
        obj.remove("export_with_bleed");
        obj.remove("export_bleed_mm");
        obj.remove("export_use_card_names");
        obj.remove("export_reverse_fill");
        obj.remove("export_back_faces_as_reverse");
        let settings: ProjectSettings = serde_json::from_value(json).expect("deserialize");
        assert_eq!(settings.export_image_format, "jpg");
        assert!(!settings.export_with_bleed);
        assert_eq!(settings.export_bleed_mm, 3.0);
        assert!(!settings.export_use_card_names);
        assert_eq!(settings.export_reverse_fill, "back_image");
        assert!(settings.export_back_faces_as_reverse);
    }

    #[test]
    fn cutter_settings_default_when_an_older_frontend_omits_them() {
        // The whole point of #[serde(default)] on the new fields: a
        // settings object from a build that predates cutters must not
        // fail to deserialize, and must land on the defaults.
        let json = serde_json::to_value(ProjectSettings::default()).expect("serialize");
        let mut object = json.as_object().cloned().expect("object");
        for key in [
            "cutter",
            "cutter_mark_style",
            "cutter_orientation",
            "cutter_inset_mm",
            "hide_cutter_marks_front",
            "hide_cutter_marks_back",
        ] {
            object.remove(key);
        }
        let settings: ProjectSettings =
            serde_json::from_value(serde_json::Value::Object(object)).expect("deserialize");
        assert_eq!(settings.cutter, "none");
        assert_eq!(settings.cutter_inset_mm, 10.0);
        assert!(!settings.hide_cutter_marks_front);
        assert!(settings.hide_cutter_marks_back);
    }

    #[test]
    fn cutter_inset_unit_setting_roundtrips() {
        let conn = test_conn();
        assert_eq!(read_cutter_inset_unit(&conn).expect("default"), "in");
        write_cutter_inset_unit(&conn, "mm").expect("set mm");
        assert_eq!(read_cutter_inset_unit(&conn).expect("read"), "mm");
        write_cutter_inset_unit(&conn, "in").expect("set in");
        assert_eq!(read_cutter_inset_unit(&conn).expect("read"), "in");
        assert!(write_cutter_inset_unit(&conn, "cm").is_err());
    }

    #[test]
    fn set_card_quantity_updates_and_clamps_to_one() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263").expect("import");
        let card_id = cards[0].id;

        set_card_quantity_in(&conn, card_id, 4).expect("update");
        assert_eq!(cards_for_project(&conn, id).expect("cards")[0].quantity, Some(4));

        set_card_quantity_in(&conn, card_id, 0).expect("clamp zero");
        assert_eq!(cards_for_project(&conn, id).expect("cards")[0].quantity, Some(1));

        set_card_quantity_in(&conn, card_id, -3).expect("clamp negative");
        assert_eq!(cards_for_project(&conn, id).expect("cards")[0].quantity, Some(1));
    }

    #[test]
    fn add_card_copies_adds_to_each_card_or_to_none() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards =
            import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263\n3 Island (m21) 264").expect("import");
        let quantities = |conn: &Connection| -> Vec<Option<i64>> {
            cards_for_project(conn, id).expect("cards").iter().map(|c| c.quantity).collect()
        };
        let (a, b) = (cards[0].id, cards[1].id);

        let more = [
            CardCopiesToAdd { card_id: a, count: 2 },
            CardCopiesToAdd { card_id: b, count: 1 },
            CardCopiesToAdd { card_id: a, count: 0 },
        ];
        add_card_copies_in(&mut conn, &more).expect("add");
        assert_eq!(quantities(&conn), vec![Some(3), Some(4)]);

        // A card that is gone refuses the whole batch.
        let stale = [CardCopiesToAdd { card_id: a, count: 1 }, CardCopiesToAdd { card_id: 9999, count: 1 }];
        assert!(add_card_copies_in(&mut conn, &stale).is_err());
        assert_eq!(quantities(&conn), vec![Some(3), Some(4)]);
    }

    #[test]
    fn set_cards_back_gives_every_card_the_choice_or_none() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards =
            import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263\n3 Island (m21) 264").expect("import");
        let modes = |conn: &Connection| -> Vec<String> {
            cards_for_project(conn, id).expect("cards").iter().map(|c| c.back_mode.clone()).collect()
        };
        let before = modes(&conn);
        let (a, b) = (cards[0].id, cards[1].id);

        assert!(set_cards_back_in(&mut conn, &[a, 9999], "blank", None).is_err());
        assert_eq!(modes(&conn), before);

        set_cards_back_in(&mut conn, &[a, b], "blank", None).expect("blank");
        assert_eq!(modes(&conn), vec!["blank".to_string(), "blank".to_string()]);
    }

    #[test]
    fn add_card_with_face_art_adds_once_and_sets_the_face() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        conn.execute(
            "INSERT INTO custom_images
                (content_hash, label, original_filename, file_name, thumb_name, created_at)
             VALUES ('h1', 'Sol Ring', 'sol.png', 'h1.png', 'h1_thumb.jpg', '1')",
            [],
        )
        .expect("image");
        let image_id = conn.last_insert_rowid();
        let card = ResolvedImportCard {
            raw_line: "1 Sol Ring".to_string(),
            quantity: 1,
            name: "Sol Ring".to_string(),
            printed_name: None,
            flavor_name: None,
            set_code: "c21".to_string(),
            collector_number: "263".to_string(),
            scryfall_id: "sol-id".to_string(),
            lang: "en".to_string(),
            rarity: None,
        };
        for _ in 0..2 {
            add_card_with_face_art_into(&mut conn, id, &card, 0, 1, image_id).expect("add");
        }
        let cards = cards_for_project(&conn, id).expect("cards");
        assert_eq!(cards.len(), 1, "a second add of the same art reuses the card");
        assert_eq!(cards[0].custom_image_id, None);
        let face_art: String = conn
            .query_row("SELECT face_art FROM project_cards WHERE id = ?1", params![cards[0].id], |r| {
                r.get(0)
            })
            .expect("face art");
        assert!(face_art.contains(&format!("\"custom_image_id\":{image_id}")), "{face_art}");
    }

    #[test]
    fn add_card_with_face_art_adds_other_art_as_new_cards() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let mut images = Vec::new();
        for hash in ["h1", "h2"] {
            conn.execute(
                "INSERT INTO custom_images
                    (content_hash, label, original_filename, file_name, thumb_name, created_at)
                 VALUES (?1, 'Sol Ring', 'sol.png', ?1, ?1, '1')",
                params![hash],
            )
            .expect("image");
            images.push(conn.last_insert_rowid());
        }
        let sol = _resolved("1 Sol Ring", "Sol Ring", "c21", "263");
        import_resolved_cards_into(&mut conn, id, "1 Sol Ring", &[sol.clone()]).expect("import");
        for image in &images {
            add_card_with_face_art_into(&mut conn, id, &sol, 0, 1, *image).expect("add");
        }
        let cards = cards_for_project(&conn, id).expect("cards");
        assert_eq!(cards.len(), 3, "the plain card plus one card per art");
        assert!(cards[0].face_art.is_empty(), "the plain card is untouched");
        assert_eq!(cards[1].face_art[0].custom_image_id, Some(images[0]));
        assert_eq!(cards[2].face_art[0].custom_image_id, Some(images[1]));
    }

    #[test]
    fn image_library_mpc_columns_are_added_to_a_legacy_db() {
        let conn = Connection::open_in_memory().expect("open in-memory db");
        conn.execute_batch(SCHEMA).expect("schema");
        conn.execute(
            "INSERT INTO custom_images
                (content_hash, label, original_filename, file_name, thumb_name, created_at)
             VALUES ('c1', 'A card', 'a.png', 'c1.png', 'c1_thumb.jpg', '1')",
            [],
        )
        .expect("legacy row");
        for _ in 0..2 {
            add_missing_columns(&conn, "custom_images", crate::mpc_art::MPC_ADDED_COLUMNS)
                .expect("customs");
            add_missing_columns(&conn, "back_images", crate::mpc_art::MPC_ADDED_COLUMNS)
                .expect("backs");
        }
        let drive_id: Option<String> = conn
            .query_row("SELECT mpc_drive_id FROM custom_images", [], |row| row.get(0))
            .expect("column");
        assert!(drive_id.is_none());
        conn.query_row("SELECT mpc_source, mpc_name FROM back_images", [], |_| Ok(()))
            .optional()
            .expect("back columns");
    }

    #[test]
    fn image_library_bleed_columns_are_added_to_a_legacy_db() {
        // Libraries from before the bleed declarations: both tables exist
        // without includes_bleed/bleed_mm (custom_images) and bleed_mm
        // (back_images). The additive migrator must fill them in with the
        // defaults every existing row is meant to read as.
        let conn = Connection::open_in_memory().expect("open in-memory db");
        conn.execute_batch(
            "CREATE TABLE custom_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_hash TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                file_name TEXT NOT NULL,
                thumb_name TEXT NOT NULL,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE back_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_hash TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                file_name TEXT NOT NULL,
                thumb_name TEXT NOT NULL,
                includes_bleed INTEGER NOT NULL DEFAULT 0,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            INSERT INTO custom_images
                (content_hash, label, original_filename, file_name, thumb_name, created_at)
             VALUES ('c1', 'A card', 'a.png', 'c1.png', 'c1_thumb.jpg', '1');
            INSERT INTO back_images
                (content_hash, label, original_filename, file_name, thumb_name, created_at)
             VALUES ('b1', 'A back', 'b.png', 'b1.png', 'b1_thumb.jpg', '1');",
        )
        .expect("legacy libraries");
        conn.execute_batch(SCHEMA).expect("current schema over the legacy one");
        add_missing_columns(&conn, "custom_images", CUSTOM_IMAGES_ADDED_COLUMNS).expect("customs");
        add_missing_columns(&conn, "back_images", BACK_IMAGES_ADDED_COLUMNS).expect("backs");
        add_missing_columns(&conn, "custom_images", CUSTOM_IMAGES_ADDED_COLUMNS).expect("re-run");

        let (flag, amount): (bool, f64) = conn
            .query_row(
                "SELECT includes_bleed, bleed_mm FROM custom_images WHERE content_hash = 'c1'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .expect("custom row");
        assert!(!flag);
        assert!((amount - 3.175).abs() < 1e-9);
        let back_amount: f64 = conn
            .query_row(
                "SELECT bleed_mm FROM back_images WHERE content_hash = 'b1'",
                [],
                |row| row.get(0),
            )
            .expect("back row");
        assert!((back_amount - 3.175).abs() < 1e-9);
    }

    #[test]
    fn add_missing_columns_upgrades_a_legacy_shaped_db() {
        // A projects.db from before scryfall_id/lang/preferred_lang: both
        // tables exist but lack the new columns. CREATE TABLE IF NOT EXISTS
        // won't touch them; the additive migrator must.
        let conn = Connection::open_in_memory().expect("open in-memory db");
        conn.execute_batch(
            "CREATE TABLE projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tag TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL UNIQUE,
                import_decklist_text TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT 'ultrasharp_v2',
                dpi_targets TEXT NOT NULL DEFAULT '1200',
                skip_existing INTEGER NOT NULL DEFAULT 1,
                tile_size INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE project_cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                sort_order INTEGER NOT NULL,
                original_import_line TEXT NOT NULL,
                quantity INTEGER,
                name TEXT NOT NULL,
                set_code TEXT,
                collector_number TEXT
            );",
        )
        .expect("legacy schema");

        // A real upgrade re-runs SCHEMA first (open_db does), which leaves
        // the legacy `projects` table alone — CREATE TABLE IF NOT EXISTS —
        // while creating tables that didn't exist back then at all, like
        // app_settings and back_images. Skipping it here tested a database
        // shape the app never actually opens.
        prepare_db(&conn, None).expect("current schema over the legacy one");
        // Idempotent: a second pass must be a no-op, not a duplicate-column
        // error or a second migration.
        prepare_db(&conn, None).expect("re-run");

        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let loaded = load_project(&conn, id).expect("load through the new columns");
        assert_eq!(loaded.settings.preferred_lang, "en");
        assert_eq!(loaded.settings.sort_primary, "Name");
        assert_eq!(loaded.settings.cutter, "none");
        assert_eq!(loaded.settings.cutter_inset_mm, 10.0);
        assert!(loaded.settings.hide_cutter_marks_back);
        assert!(loaded.cards.is_empty());
    }

    #[test]
    fn import_stamps_cards_with_the_project_preferred_lang() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let settings = ProjectSettings {
            preferred_lang: "ja".to_string(),
            ..ProjectSettings::default()
        };
        update_project_row(&conn, id, "", &settings).expect("set preferred_lang");

        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263").expect("import");

        assert_eq!(cards[0].lang.as_deref(), Some("ja"));
        assert_eq!(cards[0].scryfall_id, None, "unpinned until the post-import resolve");
    }

    #[test]
    fn set_card_printing_roundtrip() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263").expect("import");

        apply_card_resolution(
            &conn,
            &CardResolutionUpdate {
                card_id: cards[0].id,
                scryfall_id: "sol-sta".to_string(),
                name: "Sol Ring".to_string(),
                set_code: "sta".to_string(),
                collector_number: "116".to_string(),
                lang: "ja".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
        )
        .expect("change printing");

        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.scryfall_id.as_deref(), Some("sol-sta"));
        assert_eq!(card.set_code.as_deref(), Some("sta"));
        assert_eq!(card.collector_number.as_deref(), Some("116"));
        assert_eq!(card.lang.as_deref(), Some("ja"));
        assert_eq!(
            card.original_import_line, "1 Sol Ring (c21) 263",
            "the original pasted line is history, not display state — untouched"
        );
    }

    #[test]
    fn set_card_printing_keeps_the_back_override_and_drops_the_front() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Delver of Secrets (isd) 51").expect("import");
        conn.execute(
            "UPDATE project_cards SET scryfall_id = 'delver-isd',
             face_art = '{\"0\":{\"total_faces\":2,\"mpc\":{\"drive_id\":\"d\",\"source\":\"s\",\"name\":\"n\"}},\"1\":{\"total_faces\":2,\"mpc\":{\"drive_id\":\"d1\",\"source\":\"s\",\"name\":\"n\"}}}'
             WHERE id = ?1",
            params![cards[0].id],
        )
        .expect("seed art");

        set_card_printing_row(
            &conn,
            &CardResolutionUpdate {
                card_id: cards[0].id,
                scryfall_id: "delver-pisd".to_string(),
                name: "Delver of Secrets".to_string(),
                set_code: "pisd".to_string(),
                collector_number: "51".to_string(),
                lang: "en".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
        )
        .expect("change printing");

        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.scryfall_id.as_deref(), Some("delver-pisd"));
        assert_eq!(card.face_art.iter().map(|f| f.face).collect::<Vec<_>>(), vec![1]);
        assert_eq!(card.face_art[0].mpc_drive_id.as_deref(), Some("d1"));
    }

    #[test]
    fn card_back_defaults_to_inherit_and_roundtrips() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263").expect("import");
        assert_eq!(cards[0].back_mode, "inherit", "a fresh card follows the project");
        assert_eq!(cards[0].back_image_id, None);
        assert_eq!(cards[0].back_hash, None);

        set_card_back_row(&conn, cards[0].id, "blank", None).expect("blank");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.back_mode, "blank");

        // "image" needs a real pointer; the hash comes along from the library.
        conn.execute(
            "INSERT INTO back_images (content_hash, label, original_filename, file_name,
                 thumb_name, includes_bleed, width, height, created_at)
             VALUES ('abc123', 'Dragon', 'dragon.png', 'abc123.png', 'abc123_thumb.jpg',
                 0, 100, 140, '0')",
            [],
        )
        .expect("insert back");
        let back_id: i64 = conn
            .query_row("SELECT id FROM back_images WHERE content_hash = 'abc123'", [], |r| r.get(0))
            .expect("back id");
        assert!(
            set_card_back_row(&conn, cards[0].id, "image", None).is_err(),
            "image mode without a back image is rejected"
        );
        set_card_back_row(&conn, cards[0].id, "image", Some(back_id)).expect("image");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.back_mode, "image");
        assert_eq!(card.back_image_id, Some(back_id));
        assert_eq!(card.back_hash.as_deref(), Some("abc123"));

        // Back to inherit clears the pointer too, so the columns can't disagree.
        set_card_back_row(&conn, cards[0].id, "inherit", Some(back_id)).expect("inherit");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.back_mode, "inherit");
        assert_eq!(card.back_image_id, None);

        assert!(set_card_back_row(&conn, cards[0].id, "sideways", None).is_err());
        assert!(
            set_card_back_row(&conn, cards[0].id, "card", None).is_err(),
            "a Back Card is set through set_card_back_card"
        );
    }

    fn treasure_back() -> crate::face_art::ScryfallFaceSource {
        crate::face_art::ScryfallFaceSource {
            scryfall_id: "treasure-id".to_string(),
            source_face: 0,
            name: "Treasure".to_string(),
            set_code: "tm19".to_string(),
            collector_number: "1".to_string(),
            lang: "en".to_string(),
            printed_name: None,
            flavor_name: None,
            rarity: Some("common".to_string()),
        }
    }

    fn resolved(name: &str, set_code: &str, collector: &str, id: &str) -> ResolvedImportCard {
        serde_json::from_value(serde_json::json!({
            "raw_line": format!("1 {name}"),
            "quantity": 1,
            "name": name,
            "set_code": set_code,
            "collector_number": collector,
            "scryfall_id": id,
            "lang": "en",
        }))
        .expect("resolved card")
    }

    #[test]
    fn back_card_roundtrips_and_other_choices_clear_it() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "2 Llanowar Elves (m19) 314").expect("import");
        let card_id = cards[0].id;

        set_card_back_card_row(&conn, card_id, &treasure_back()).expect("back card");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.back_mode, "card");
        assert_eq!(card.back_card, Some(treasure_back()));
        assert_eq!(card.back_image_id, None);
        // The front is untouched.
        assert_eq!(card.name, "Llanowar Elves");
        assert_eq!(card.quantity, Some(2));

        // Any other choice clears it.
        set_card_back_row(&conn, card_id, "blank", None).expect("blank");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.back_mode, "blank");
        assert_eq!(card.back_card, None);

        // So does the bulk reset.
        set_card_back_card_row(&conn, card_id, &treasure_back()).expect("back card");
        reset_project_card_backs_in(&conn, id).expect("reset");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.back_mode, "inherit");
        assert_eq!(card.back_card, None);

        let mut bad = treasure_back();
        bad.source_face = 2;
        assert!(set_card_back_card_row(&conn, card_id, &bad).is_err());
        bad = treasure_back();
        bad.scryfall_id = " ".to_string();
        assert!(set_card_back_card_row(&conn, card_id, &bad).is_err());
        assert!(set_card_back_card_row(&conn, 9999, &treasure_back()).is_err());
    }

    #[test]
    fn back_card_mode_without_a_card_reads_as_inherit() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263").expect("import");
        conn.execute(
            "UPDATE project_cards SET back_mode = 'card', back_card = NULL WHERE id = ?1",
            params![cards[0].id],
        )
        .expect("corrupt row");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.back_mode, "inherit");
    }

    #[test]
    fn a_back_card_survives_a_printing_change() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Llanowar Elves (m19) 314").expect("import");
        set_card_back_card_row(&conn, cards[0].id, &treasure_back()).expect("back card");
        set_card_printing_row(
            &conn,
            &CardResolutionUpdate {
                card_id: cards[0].id,
                scryfall_id: "elves-dom".to_string(),
                name: "Llanowar Elves".to_string(),
                set_code: "dom".to_string(),
                collector_number: "168".to_string(),
                lang: "en".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
        )
        .expect("change printing");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.set_code.as_deref(), Some("dom"));
        assert_eq!(card.back_mode, "card");
        assert_eq!(card.back_card, Some(treasure_back()));
    }

    #[test]
    fn imports_never_merge_into_a_row_with_a_back_card() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let elves = resolved("Llanowar Elves", "m19", "314", "elves-id");
        let cards = import_resolved_cards_into(&mut conn, id, "", &[elves]).expect("import");
        set_card_back_card_row(&conn, cards[0].id, &treasure_back()).expect("back card");

        // The same card again has no back: it is a new row, after the first.
        let elves = resolved("Llanowar Elves", "m19", "314", "elves-id");
        let cards = import_resolved_cards_into(&mut conn, id, "", &[elves]).expect("import");
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[0].back_mode, "card");
        assert_eq!(cards[0].quantity, Some(1));
        assert_eq!(cards[1].back_mode, "inherit");
        assert!(cards[1].sort_order > cards[0].sort_order);

        // A third import merges into the plain row.
        let elves = resolved("Llanowar Elves", "m19", "314", "elves-id");
        let cards = import_resolved_cards_into(&mut conn, id, "", &[elves]).expect("import");
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[0].quantity, Some(1));
        assert_eq!(cards[1].quantity, Some(2));

        // The legacy text import follows the same rule.
        conn.execute("DELETE FROM project_cards WHERE id = ?1", params![cards[1].id])
            .expect("drop plain row");
        let cards = import_decklist_into(&mut conn, id, "1 Llanowar Elves (m19) 314").expect("import");
        assert_eq!(cards.len(), 2);
        assert_eq!(cards[1].back_mode, "inherit");
    }

    #[test]
    fn card_back_image_with_missing_pointer_reads_as_inherit() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263").expect("import");
        // A row an older build (or a partial write) left as "image" with no id.
        conn.execute(
            "UPDATE project_cards SET back_mode = 'image', back_image_id = NULL WHERE id = ?1",
            params![cards[0].id],
        )
        .expect("corrupt row");
        let card = &cards_for_project(&conn, id).expect("cards")[0];
        assert_eq!(card.back_mode, "inherit");
    }

    #[test]
    fn set_cards_resolution_batch_applies_all_in_one_transaction() {
        let mut conn = test_conn();
        let id = get_or_create_unnamed_project_id(&conn).expect("create");
        let cards = import_decklist_into(&mut conn, id, "1 Sol Ring (c21) 263\n1 Lightning Bolt")
            .expect("import");

        let updates: Vec<CardResolutionUpdate> = vec![
            CardResolutionUpdate {
                card_id: cards[0].id,
                scryfall_id: "sol-id".to_string(),
                name: "Sol Ring".to_string(),
                set_code: "c21".to_string(),
                collector_number: "263".to_string(),
                lang: "en".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
            CardResolutionUpdate {
                card_id: cards[1].id,
                scryfall_id: "bolt-id".to_string(),
                name: "Lightning Bolt".to_string(),
                set_code: "clu".to_string(),
                collector_number: "141".to_string(),
                lang: "en".to_string(),
                printed_name: None,
                flavor_name: None,
                rarity: None,
            },
        ];
        let tx = conn.transaction().expect("tx");
        for update in &updates {
            apply_card_resolution(&tx, update).expect("apply");
        }
        tx.commit().expect("commit");

        let cards = cards_for_project(&conn, id).expect("cards");
        assert_eq!(cards[0].scryfall_id.as_deref(), Some("sol-id"));
        // The name-only line gained a concrete printing from resolution.
        assert_eq!(cards[1].scryfall_id.as_deref(), Some("bolt-id"));
        assert_eq!(cards[1].set_code.as_deref(), Some("clu"));
    }

    // --- Settings JSON migration (docs/adr/0013) ---------------------------

    /// A database as a pre-JSON build left it: `projects` with every old
    /// settings column, and the rest of the current schema around it.
    fn legacy_conn() -> Connection {
        let conn = Connection::open_in_memory().expect("open in-memory db");
        conn.execute_batch(
            "CREATE TABLE projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tag TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL UNIQUE,
                import_decklist_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );",
        )
        .expect("legacy projects");
        add_missing_columns(&conn, "projects", LEGACY_PROJECTS_COLUMNS).expect("legacy columns");
        conn.execute_batch(SCHEMA).expect("the rest of the schema");
        conn
    }

    fn legacy_project(conn: &Connection, name: &str) -> i64 {
        conn.execute(
            "INSERT INTO projects (tag, name, created_at, updated_at)
             VALUES (lower(hex(randomblob(16))), ?1, '1', '1')",
            params![name],
        )
        .expect("legacy insert");
        conn.last_insert_rowid()
    }

    fn temp_backup_path(test: &str) -> std::path::PathBuf {
        let path = std::env::temp_dir()
            .join(format!("proxy-scaler-{test}-{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        path
    }

    #[test]
    fn legacy_projects_move_into_json_settings() {
        let conn = legacy_conn();
        let id = legacy_project(&conn, "Deck");
        let plain = legacy_project(&conn, "");
        let deleted = legacy_project(&conn, "Gone");
        conn.execute("DELETE FROM projects WHERE id = ?1", params![deleted]).expect("delete");
        conn.execute(
            "UPDATE projects SET model = 'x4plus', dpi_targets = '600,1200', tile_size = 512,
                 skip_existing = 0, custom_upscale = 'off', page_guide_width_pt = NULL,
                 guide_width_pt = 0.5, sort_primary = 'Custom', page_order = 'interleaved',
                 show_cut_lines = 0, back_image_id = 7, card_guide_offset_mm = 0.3,
                 bleed_mm = 1.1, preferred_lang = 'ja', import_decklist_text = '1 Sol Ring'
             WHERE id = ?1",
            params![id],
        )
        .expect("legacy values");
        conn.execute(
            "UPDATE projects SET custom_upscale = 'native', page_guide_width_pt = 1.25,
                 sort_primary = '(none)'
             WHERE id = ?1",
            params![plain],
        )
        .expect("legacy values");
        let tag: String = conn
            .query_row("SELECT tag FROM projects WHERE id = ?1", params![id], |r| r.get(0))
            .expect("tag");

        let backup = temp_backup_path("legacy-move");
        prepare_db(&conn, Some(&backup)).expect("migrate");

        let columns = table_columns(&conn, "projects").expect("columns");
        let expected: HashSet<String> = [
            "id", "tag", "name", "import_decklist_text", "settings", "back_image_id",
            "created_at", "updated_at",
        ]
        .iter()
        .map(|c| c.to_string())
        .collect();
        assert_eq!(columns, expected);
        assert_eq!(user_version(&conn).expect("version"), SETTINGS_JSON_VERSION);
        assert!(backup.exists(), "a backup is taken before migrating");
        assert_eq!(
            read_app_setting(&conn, SETTINGS_JSON_BACKUP_KEY).expect("read"),
            Some(backup.to_string_lossy().to_string())
        );

        let loaded = load_project(&conn, id).expect("load");
        assert_eq!(loaded.tag, tag);
        assert_eq!(loaded.import_decklist_text, "1 Sol Ring");
        let s = loaded.settings;
        assert_eq!(s.model, "x4plus");
        assert_eq!(s.dpi_targets, vec![600, 1200]);
        assert_eq!(s.tile_size, 512);
        assert!(!s.skip_existing);
        assert_eq!(s.custom_upscale, "target", "a stored 'off' reads as 'target'");
        assert_eq!(s.page_guide_width_pt, Some(0.5), "unset reads as the Card Guides' width");
        assert_eq!(s.sort_primary, "Manual");
        assert_eq!(s.page_order, "duplex");
        assert!(s.hide_card_guides_front && s.hide_page_guides_front, "show_cut_lines = 0");
        assert_eq!(s.back_image_id, Some(7));
        assert_eq!(s.card_guide_offset_mm, 0.3);
        assert_eq!(s.bleed_mm, 1.1);
        assert_eq!(s.preferred_lang, "ja");

        let other = load_project(&conn, plain).expect("load").settings;
        assert_eq!(other.custom_upscale, "native");
        assert_eq!(other.page_guide_width_pt, Some(1.25));
        assert_eq!(other.sort_primary, "Manual");

        // Ids keep counting past the deleted project's, as AUTOINCREMENT did.
        let next = create_project_row(&conn, "New").expect("create").id;
        assert!(next > deleted, "id {next} reused at or below the deleted {deleted}");

        // Once only.
        prepare_db(&conn, Some(&backup)).expect("re-open");
        assert_eq!(load_project(&conn, id).expect("load").settings, s);
        let _ = std::fs::remove_file(&backup);
    }

    // Regression: the bundled SQLite enforces foreign keys by default, so
    // dropping the old table during the rebuild cascaded into project_cards
    // and deleted every card (2026-12-10, on Dean's real database).
    #[test]
    fn cards_survive_the_migration() {
        let conn = legacy_conn();
        let id = legacy_project(&conn, "Deck");
        let other = legacy_project(&conn, "Other");
        for (project, line) in [(id, "1 Sol Ring"), (id, "2 Island"), (other, "1 Forest")] {
            conn.execute(
                "INSERT INTO project_cards (project_id, sort_order, original_import_line, name)
                 VALUES (?1, 0, ?2, ?2)",
                params![project, line],
            )
            .expect("card");
        }
        let fk_on: i64 = conn.query_row("PRAGMA foreign_keys", [], |r| r.get(0)).expect("pragma");
        assert_eq!(fk_on, 1, "the test must run with foreign keys on, as the app does");

        prepare_db(&conn, None).expect("migrate");

        let count = |project: i64| -> i64 {
            conn.query_row(
                "SELECT COUNT(*) FROM project_cards WHERE project_id = ?1",
                params![project],
                |r| r.get(0),
            )
            .expect("count")
        };
        assert_eq!(count(id), 2);
        assert_eq!(count(other), 1);
        let fk_after: i64 = conn.query_row("PRAGMA foreign_keys", [], |r| r.get(0)).expect("pragma");
        assert_eq!(fk_after, 1, "foreign keys are back on after the rebuild");
        // Cascades still work against the rebuilt table.
        conn.execute("DELETE FROM projects WHERE id = ?1", params![other]).expect("delete");
        assert_eq!(count(other), 0);
    }

    #[test]
    fn a_rebuild_that_would_lose_cards_rolls_back() {
        let conn = legacy_conn();
        let id = legacy_project(&conn, "Deck");
        conn.execute(
            "INSERT INTO project_cards (project_id, sort_order, original_import_line, name)
             VALUES (?1, 0, '1 Sol Ring', 'Sol Ring')",
            params![id],
        )
        .expect("card");
        // Skips the foreign-keys switch on purpose: the guard must catch it.
        let err = run_settings_json_migration(&conn).expect_err("must refuse");
        assert!(err.contains("would have removed cards"), "{err}");
        let cards: i64 =
            conn.query_row("SELECT COUNT(*) FROM project_cards", [], |r| r.get(0)).expect("count");
        assert_eq!(cards, 1);
        assert!(table_columns(&conn, "projects").expect("columns").contains("tile_size"));
        assert_eq!(user_version(&conn).expect("version"), 0);
    }

    #[test]
    fn a_failed_migration_leaves_the_old_table_untouched() {
        let conn = legacy_conn();
        let id = legacy_project(&conn, "Deck");
        // Text in an INTEGER column: SQLite keeps it, the column reader can't.
        conn.execute("UPDATE projects SET tile_size = 'big' WHERE id = ?1", params![id])
            .expect("bad value");

        let err = prepare_db(&conn, None).expect_err("must fail");
        assert!(err.contains("\"Deck\""), "names the project: {err}");
        assert!(table_columns(&conn, "projects").expect("columns").contains("tile_size"));
        assert!(!table_columns(&conn, "projects").expect("columns").contains("settings"));
        assert_eq!(user_version(&conn).expect("version"), 0);
        let tile: String = conn
            .query_row("SELECT tile_size FROM projects WHERE id = ?1", params![id], |r| r.get(0))
            .expect("row kept");
        assert_eq!(tile, "big");
    }

    #[test]
    fn an_empty_legacy_database_migrates_without_a_backup() {
        let conn = legacy_conn();
        let backup = temp_backup_path("empty-legacy");
        prepare_db(&conn, Some(&backup)).expect("migrate");
        assert!(!backup.exists());
        assert_eq!(read_app_setting(&conn, SETTINGS_JSON_BACKUP_KEY).expect("read"), None);
        assert!(table_columns(&conn, "projects").expect("columns").contains("settings"));
        let id = create_project_row(&conn, "First").expect("create").id;
        assert_eq!(load_project(&conn, id).expect("load").settings.model, "ultrasharp_v2");
    }

    #[test]
    fn back_image_id_is_a_column_not_part_of_the_json() {
        let conn = test_conn();
        let id = create_project_row(&conn, "Deck").expect("create").id;
        let settings = ProjectSettings { back_image_id: Some(3), ..ProjectSettings::default() };
        update_project_row(&conn, id, "Deck", &settings).expect("save");
        let (json, column): (String, Option<i64>) = conn
            .query_row(
                "SELECT settings, back_image_id FROM projects WHERE id = ?1",
                params![id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .expect("row");
        assert!(!json.contains("back_image_id"), "{json}");
        assert_eq!(column, Some(3));
        assert_eq!(load_project(&conn, id).expect("load").settings.back_image_id, Some(3));
    }

    #[test]
    fn a_new_project_loads_the_default_settings() {
        let conn = test_conn();
        let id = create_project_row(&conn, "Deck").expect("create").id;
        let expected = settings_from_json(
            &settings_to_json(&ProjectSettings::default()).expect("json"),
            None,
        )
        .expect("read back");
        assert_eq!(load_project(&conn, id).expect("load").settings, expected);
        assert_eq!(expected.page_order, "duplex");
    }

    #[test]
    fn the_settings_backup_is_offered_until_deleted() {
        let conn = legacy_conn();
        legacy_project(&conn, "Deck");
        let backup = temp_backup_path("offered-until-deleted");
        prepare_db(&conn, Some(&backup)).expect("migrate");
        let info = settings_backup_info_row(&conn).expect("info").expect("offered");
        assert_eq!(info.path, backup.to_string_lossy());
        assert!(info.bytes > 0);
        delete_settings_backup_row(&conn).expect("delete");
        assert!(!backup.exists());
        assert_eq!(settings_backup_info_row(&conn).expect("info"), None);
        // Deleting twice is fine.
        delete_settings_backup_row(&conn).expect("delete again");
    }

    #[test]
    fn a_backup_deleted_by_hand_stops_being_offered() {
        let conn = legacy_conn();
        legacy_project(&conn, "Deck");
        let backup = temp_backup_path("deleted-by-hand");
        prepare_db(&conn, Some(&backup)).expect("migrate");
        std::fs::remove_file(&backup).expect("remove by hand");
        assert_eq!(settings_backup_info_row(&conn).expect("info"), None);
        assert_eq!(read_app_setting(&conn, SETTINGS_JSON_BACKUP_KEY).expect("read"), None);
    }

    #[test]
    fn a_settings_blob_missing_fields_fills_them_from_the_defaults() {
        let settings = settings_from_json(r#"{"model":"x4plus"}"#, None).expect("partial blob");
        assert_eq!(settings.model, "x4plus");
        assert_eq!(settings.dpi_targets, vec![1200]);
        assert_eq!(settings.bleed_mm, 1.0);
        assert!(settings.hide_card_guides_back);
    }

    #[test]
    fn print_save_folder_roundtrips_and_ignores_missing_directories() {
        let conn = test_conn();
        assert_eq!(read_print_save_folder(&conn).expect("default"), None);

        let dir = std::env::temp_dir().join(format!("print-save-folder-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("mkdir");
        let dir_str = dir.to_string_lossy().into_owned();
        write_print_save_folder(&conn, &dir_str).expect("write");
        assert_eq!(read_print_save_folder(&conn).expect("read"), Some(dir_str));

        std::fs::remove_dir_all(&dir).expect("rmdir");
        assert_eq!(read_print_save_folder(&conn).expect("missing"), None);

        assert!(write_print_save_folder(&conn, "").is_err());
        assert!(write_print_save_folder(&conn, "relative/path").is_err());
    }

    /// Runs the migration on a copy of a real projects.db, which it changes:
    /// `PROXY_SCALER_DB_COPY=/path/to/copy.db cargo test real_database -- --ignored`.
    /// Every row is already checked against its old columns inside the
    /// migration; this also loads each project afterwards.
    #[test]
    #[ignore]
    fn real_database_copy_migrates() {
        let path = std::env::var("PROXY_SCALER_DB_COPY").expect("PROXY_SCALER_DB_COPY");
        let conn = Connection::open(&path).expect("open copy");
        let before: i64 =
            conn.query_row("SELECT COUNT(*) FROM projects", [], |r| r.get(0)).expect("count");
        let cards = |conn: &Connection| -> i64 {
            conn.query_row("SELECT COUNT(*) FROM project_cards", [], |r| r.get(0)).expect("cards")
        };
        let cards_before = cards(&conn);
        let backup = std::path::PathBuf::from(format!("{path}.backup"));
        prepare_db(&conn, Some(&backup)).expect("migrate");
        let ids: Vec<i64> = conn
            .prepare("SELECT id FROM projects")
            .and_then(|mut st| st.query_map([], |r| r.get(0))?.collect())
            .expect("ids");
        assert_eq!(ids.len() as i64, before);
        assert_eq!(cards(&conn), cards_before, "every card survives");
        for id in ids {
            load_project(&conn, id).expect("load");
        }
        println!("migrated {before} projects, {cards_before} cards; backup {} bytes",
                 std::fs::metadata(&backup).map(|m| m.len()).unwrap_or(0));
    }
}
