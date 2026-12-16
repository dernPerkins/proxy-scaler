// The local project store: project CRUD, decklist text, and the parsed
// card list, all via Tauri invoke() against desktop/src-tauri/src/
// project_store.rs — in-process, no network, no server-side project
// concept at all any more. See ARCHITECTURE.md.
import { invokeCommand } from "../tauri";
import type { PresetKind } from "../settingsPresets";
import type {
  BackImage,
  BackImageUsage,
  BackMode,
  BackSyncResult,
  CornerRadius,
  CustomImage,
  CustomSyncResult,
  Cutter,
  CutterMarkStyle,
  CutterOrientation,
  ExportImageFormat,
  FlipEdge,
  GuideCorners,
  GuideLine,
  InsetUnit,
  PageOrder,
  ReverseFill,
  SortPrimary,
} from "./types";

/** Mirrors project_store::CustomCardItem (Rust). */
export interface CustomCardItem {
  custom_image_id: number;
  quantity: number;
  back_mode: BackMode;
  back_image_id: number | null;
}

/** import_mpc_custom_image / import_mpc_back_image arguments. */
export interface MpcImportArgs {
  serverBaseUrl: string;
  driveId: string;
  mpcSource: string;
  mpcName: string;
  /** Declared unless the file's aspect says it has no bleed. */
  bleedMm: number;
}

export interface ProjectSummary {
  id: number;
  tag: string;
  name: string;
  updated_at: string;
}

/** The pre-JSON copy of the projects database, while it exists. */
export interface SettingsBackupInfo {
  path: string;
  bytes: number;
}

export interface ProjectSettings {
  model: string;
  dpi_targets: number[];
  skip_existing: boolean;
  tile_size: number;
  // PDF tab layout settings — mirrors PdfLayoutRequest (minus project_tag/
  // entries/project_name, which are per-request, not per-project). See
  // desktop/src-tauri/src/project_store.rs::ProjectSettings.
  page_width_mm: number;
  page_height_mm: number;
  cols: number;
  rows: number;
  bleed_mm: number;
  spacing_x_mm: number;
  spacing_y_mm: number;
  offset_x_mm: number;
  offset_y_mm: number;
  guide_width_pt: number;
  guide_length_mm: number;
  export_dpi: number;
  preferred_dpi: number | null;
  preferred_model: string | null;
  // Source PDF/export runs from the cached ~300 DPI Scryfall originals
  // instead of upscaled outputs; the preferred pair above is inert while
  // set. Shared by the PDF and ZIP tabs like the pair itself.
  use_originals: boolean;
  // Import-language preference (Scryfall code, "en" default): the language
  // the resolve-gated import demands ("strictly literal" — see
  // ARCHITECTURE.md's resolve flow).
  preferred_lang: string;
  // The import box's "All Languages" checkbox: best-effort matching across
  // languages instead of strictly preferred_lang.
  lang_any: boolean;
  // Guides: one HIDE flag per guide kind per page kind, replacing the old
  // single show_cut_lines. Back Pages default to hidden — you cut a duplex
  // sheet against the guides on its front, so guides on the back are ink
  // you can't use printed on the side that shows.
  hide_card_guides_front: boolean;
  hide_page_guides_front: boolean;
  hide_card_guides_back: boolean;
  hide_page_guides_back: boolean;
  // Back printing.
  back_printing: boolean;
  back_faces_as_reverse: boolean;
  reverse_fill: ReverseFill;
  page_order: PageOrder;
  flip_edge: FlipEdge;
  back_offset_x_mm: number;
  back_offset_y_mm: number;
  /** This project's Selected Back — an id into the Back Library, or null. */
  back_image_id: number | null;
  // Card order — for the Decklist display and the PDF/ZIP export output
  // alike (one shared control; see deckEntries.sortCards).
  sort_primary: SortPrimary;
  // That sort, descending. Manual has no direction and ignores it.
  sort_descending: boolean;
  // Electronic cutter — registration marks for a cutting machine, and the
  // per-page-kind HIDE flags (same polarity and back default as the guide
  // flags). The inset is always mm; the display unit is an app setting.
  cutter: Cutter;
  cutter_mark_style: CutterMarkStyle;
  cutter_orientation: CutterOrientation;
  cutter_inset_mm: number;
  hide_cutter_marks_front: boolean;
  hide_cutter_marks_back: boolean;
  // ZIP tab output options. "png" ships the stored files as they are;
  // "jpg" re-encodes. The bleed is the ZIP export's own, separate from
  // the PDF tab's bleed_mm: it defaults to the 3 mm MakePlayingCards.com
  // expects to find inside the file.
  export_image_format: ExportImageFormat;
  export_with_bleed: boolean;
  export_bleed_mm: number;
  export_use_card_names: boolean;
  // The ZIP export's own back rules — the PDF tab's reverse_fill and
  // back_faces_as_reverse, kept separate so a vendor ZIP and a home print
  // can differ and each tab's presets carry its own.
  export_reverse_fill: ReverseFill;
  export_back_faces_as_reverse: boolean;
  // Whether Generate upscales Custom Images. "off" registers the upload
  // only; "target" upscales to each selected DPI the upload doesn't
  // already reach; "native" keeps the model's own 4x result, capped at
  // 2400 DPI. Mirrors proxy_scaler/dpi.py CUSTOM_UPSCALE_MODES.
  custom_upscale: CustomUpscaleMode;
  // Where a decklist import's art comes from: each card's Scryfall
  // printing, or MPC Fill art picked automatically for every face (as
  // face_art — the printing still identifies the card).
  import_art_source: ImportArtSource;
  // Guide styling (PDF tab). guide_width_pt / guide_length_mm are the Card
  // Guides'; Page Guides have their own width. Colors are "#RRGGBB".
  // page_guide_width_pt arrives as a number (Rust fills an unset one in
  // with guide_width_pt) but is typed nullable for a preset or default
  // that leaves it to follow the Card Guides.
  page_guide_width_pt: number | null;
  card_guide_color: string;
  page_guide_color: string;
  card_guide_line: GuideLine;
  page_guide_line: GuideLine;
  card_guide_corners: GuideCorners;
  corner_radius: CornerRadius;
  custom_corner_radius_mm: number;
  // How far Card Guides sit out from the trim line, onto the bleed. The
  // server limits it so the guide stays on the bleed.
  card_guide_offset_mm: number;
}

export type CustomUpscaleMode = "off" | "target" | "native";
export type ImportArtSource = "scryfall" | "mpc";
/** The Decklist tab's card list: one row per card, or thumbnails three
 *  to a row (see components/DeckGrid.tsx). */
export type DeckViewMode = "row" | "grid";

export type DecklistPanel = "sidebar" | "add_cards" | "card_status" | "bulk_menu";
export interface DecklistPanels {
  sidebar_hidden: boolean;
  add_cards_hidden: boolean;
  /** The Grid view's card status: a small tile's dots, a large one's foot. */
  card_status_hidden: boolean;
  /** The Grid view's Bulk Actions Menu (App Settings). */
  bulk_menu_hidden: boolean;
}

/** One display, as display_size.rs reports it. */
export interface DisplaySize {
  /** Stable across restarts (EDID vendor-model-serial): a calibration's key. */
  key: string;
  /** Global bounds in points, the space of `window.screenX/Y`. */
  x: number;
  y: number;
  widthPt: number;
  heightPt: number;
  /** 0 when the display doesn't report its size. */
  widthMm: number;
  heightMm: number;
}

/** Where one printed copy of a card sits in the project's custom order
 *  (the "Custom" sort). A card at quantity 4 owns four of these; positions
 *  are dense, 0..n-1 across the project. See docs/adr/0009. */
export interface CardPlacement {
  id: number;
  card_id: number;
  position: number;
  /** 0 for the card itself; 1 for a double-faced card's transform side,
   *  placed as a card of its own for when it prints on its own rather than
   *  on its front's back. Kept either way, so a dragged transform keeps its
   *  spot while pairing is on. */
  face: 0 | 1;
}

/** What the Type, Mana Value and Color sorts read for one printing. */
export interface CardSortData {
  type_line: string | null;
  mana_value: number | null;
  colors: string | null;
}

export interface CardRow {
  id: number;
  sort_order: number;
  original_import_line: string;
  quantity: number | null;
  name: string;
  set_code: string | null;
  collector_number: string | null;
  // Authoritative link to one exact Scryfall printing — null until the
  // post-import resolve pins it (or the user picks a printing). name/
  // set_code/collector_number stay as the offline display cache.
  scryfall_id: string | null;
  lang: string | null;
  // Localized name as printed on a non-English printing; null for English.
  // Display-only — `name` (English/oracle) stays the matching identity.
  printed_name: string | null;
  // The name a Universes Beyond printing carries instead ("Cloud Strife"
  // on Najeela, the Blade-Blossom); null almost always. Display-only too.
  flavor_name: string | null;
  // The pinned printing's Scryfall rarity, which colors its set symbol.
  // Stored with the card so the deck list can color symbols on load; null
  // until known (an older row or server), backfilled by setCardRarities.
  rarity: string | null;
  // What the Type, Mana Value and Color sorts read, off the pinned
  // printing's front face: its type line, its mana value, and its color
  // letters in WUBRG order ("" is colorless). Null for a Custom Image card
  // and until known (an older row, or a Card Database imported before
  // these were kept), backfilled by setCardSortData.
  type_line: string | null;
  mana_value: number | null;
  colors: string | null;
  // Set instead of scryfall_id when this card is a Custom Image — art the
  // user uploaded, which has no Scryfall printing. `custom_image_id` is
  // the local library row; `custom_hash` is the sha256 the *generation
  // server* identifies it by, joined in so the identity string can be
  // built without a second lookup. Both null for a normal card.
  //
  // The frontend keys off these for three things: rendering a "Custom"
  // chip instead of the printing picker, skipping the background
  // re-resolve (which would otherwise see a null scryfall_id and try to
  // look the card up on Scryfall), and syncing the bytes to the server
  // before a generate or an export.
  custom_image_id: number | null;
  custom_hash: string | null;
  // This card's own back. "inherit" follows the project's Selected Back
  // and PDF-tab rules; "blank" prints nothing on its Reverse; "image"
  // prints the Back Library row back_image_id points at, whose sha256 is
  // joined in as back_hash (the identity the server uses, same reason as
  // custom_hash). A paired double-faced card ignores all three — its
  // transform side owns the Reverse. Rust never returns "image" without
  // an id: a dangling pointer reads back as "inherit".
  back_mode: BackMode;
  back_image_id: number | null;
  back_hash: string | null;
  // The Back Card (docs/adr/0011) this card prints in back_mode "card":
  // one face of a different card, kept under its own identity. Rust never
  // returns "card" without it.
  back_card: ScryfallFaceSource | null;
  // The Back Card's art, when it doesn't print its own Scryfall face: a
  // Custom Image, or MPC Fill art chosen and not downloaded yet (face 0 of
  // 1, in the face art shape). Null without a Back Card.
  back_art: CardFaceArt | null;
  // Faces of this Scryfall card printed from a Custom Image instead of the
  // printing's own art (MPC Fill art picked in the change-printing modal).
  // Empty for almost every card; always empty for a Custom Image card.
  face_art: CardFaceArt[];
}

/** Mirrors face_art::CardFaceArt (Rust): what one face prints instead of
 *  the card's own printing. Either a Custom Image (MPC Fill art, mpc_*
 *  set) or, with `scryfall` set, that face of another printing of the
 *  same card (a DFC's back picked apart from its front). The image fields
 *  are null for MPC Fill art chosen (by an import) but not downloaded yet;
 *  mpc_* then say what to download. See faceArtKind. */
export interface CardFaceArt {
  /** 0 for a single-faced card or a DFC's front, 1 for a DFC's back. */
  face: number;
  total_faces: number;
  custom_image_id: number | null;
  custom_hash: string | null;
  label: string;
  mpc_drive_id: string | null;
  mpc_source: string | null;
  scryfall?: ScryfallFaceSource | null;
}

/** Mirrors custom_images::MpcDownloadsSummary (Rust). */
export interface MpcDownloadsSummary {
  /** MPC Fill images in the library. */
  images: number;
  /** Project cards that are one of them: removed with it. */
  cards: number;
  /** Project cards printing one on a face: kept, to download again. */
  faces: number;
  /** The deleted images' content hashes (empty in a count). */
  hashes: string[];
}

/** Mirrors face_art::ScryfallFaceSource (Rust): face `source_face` of the
 *  printing `scryfall_id`, with what the row shows for it. */
export interface ScryfallFaceSource {
  scryfall_id: string;
  source_face: number;
  name: string;
  set_code: string;
  collector_number: string;
  lang: string;
  printed_name: string | null;
  flavor_name: string | null;
  rarity: string | null;
}

/** What a face_art entry prints: another printing's face, MPC Fill art,
 *  or an uploaded custom image. */
export function faceArtKind(fa: CardFaceArt): "scryfall" | "mpc" | "custom" {
  if (fa.scryfall) return "scryfall";
  return fa.mpc_drive_id ? "mpc" : "custom";
}

/** Face art that prints a Custom Image (MPC Fill or uploaded), not another
 *  printing. */
export function isImageFaceArt(fa: CardFaceArt): boolean {
  return fa.scryfall == null;
}

// A parsed-but-unresolved decklist line, as returned by the Rust parser
// (parse_decklist). The first half of the resolve-gated import.
export interface ParsedDeckEntry {
  quantity: number;
  name: string;
  set_code: string | null;
  collector_number: string | null;
  raw_line: string;
}

// One card as it returns from a successful resolve — everything
// import_resolved_cards needs to insert a fully-pinned row. Field names
// are the Rust struct's snake_case (Tauri only camelCases top-level
// command arguments, not struct fields).
export interface ResolvedImportCard {
  raw_line: string;
  quantity: number;
  name: string;
  printed_name: string | null;
  rarity: string | null;
  flavor_name?: string | null;
  set_code: string;
  collector_number: string;
  scryfall_id: string;
  lang: string;
}

export interface RecentHost {
  host: string;
  port: number;
}

export interface LoadedProject {
  id: number;
  tag: string;
  name: string;
  import_decklist_text: string;
  settings: ProjectSettings;
  cards: CardRow[];
  created_at: string;
  updated_at: string;
}

export const projectApi = {
  createProject: (name: string) => invokeCommand<ProjectSummary>("create_project", { name }),
  // The Unnamed Project — an ordinary row with name = '', created on first
  // call and returned unchanged afterwards (project_store.rs). Called from
  // the write paths that need a row to write against, never speculatively:
  // an app installed and never used holds no row at all.
  getOrCreateUnnamedProject: () =>
    invokeCommand<ProjectSummary>("get_or_create_unnamed_project"),
  // Deletes the Unnamed Project row if there is one, returning its tag (for
  // the generation server's discard) or null if there was none. Never
  // creates one — this clears the way for a blank slate, it doesn't mint.
  discardUnnamedProject: () =>
    invokeCommand<string | null>("discard_unnamed_project"),
  listProjects: () => invokeCommand<ProjectSummary[]>("list_projects"),
  getProject: (projectId: number) =>
    invokeCommand<LoadedProject>("get_project", { projectId }),
  updateProject: (projectId: number, name: string, settings: ProjectSettings) =>
    invokeCommand<ProjectSummary>("update_project", { projectId, name, settings }),
  deleteProject: (projectId: number) =>
    invokeCommand<void>("delete_project", { projectId }),
  clearAllProjects: () => invokeCommand<void>("clear_all_projects"),

  // Additive: adds any new cards parsed out of `text` to the project's
  // existing list, deduped against what's already there (see
  // project_store.rs::import_decklist_text) — never removes cards.
  // Legacy path: the resolve-gated import below replaced it in the UI.
  importDecklistText: (projectId: number, text: string) =>
    invokeCommand<CardRow[]>("import_decklist_text", { projectId, text }),
  // Parse only, no DB writes — the first half of the resolve-gated import.
  parseDecklist: (text: string) =>
    invokeCommand<ParsedDeckEntry[]>("parse_decklist", { text }),
  // The second half: insert already-resolved (fully pinned) cards in one
  // transaction. A card already in the deck (or earlier in the same list)
  // takes the line's copies instead — a plain row of it first. Returns the
  // full list.
  importResolvedCards: (projectId: number, text: string, cards: ResolvedImportCard[]) =>
    invokeCommand<CardRow[]>("import_resolved_cards", { projectId, text, cards }),
  removeCard: (cardId: number) => invokeCommand<void>("remove_card", { cardId }),
  // Card Placements (card_placements.rs, docs/adr/0009): the project's custom
  // order, one row per printed copy. Read reconciles them with the cards'
  // quantities first, so it is always the whole deck. `doubleFaced` names
  // the cards known to be double-faced, which get transform placements
  // (face 1) if they have none yet; a card left out keeps any it has.
  cardPlacements: (projectId: number, doubleFaced: number[] = []) =>
    invokeCommand<CardPlacement[]>("get_card_placements", { projectId, doubleFaced }),
  // Must name every current front placement once; transform placements left
  // out go back beside their fronts. A stale list is refused.
  setPlacementOrder: (projectId: number, placementIds: number[]) =>
    invokeCommand<void>("set_placement_order", { projectId, placementIds }),
  // Removes that one copy (the card too, when it was the last). Returns the
  // placements afterwards.
  removeCardCopy: (placementId: number) =>
    invokeCommand<CardPlacement[]>("remove_card_copy", { placementId }),
  // The same for several copies in one transaction (the Grid's bulk
  // Remove From Deck). Ids no longer in the project are passed over.
  removeCardCopies: (projectId: number, placementIds: number[]) =>
    invokeCommand<CardPlacement[]>("remove_card_copies", { projectId, placementIds }),
  // Clamped to a minimum of 1 on the Rust side; removal stays removeCard's job.
  setCardQuantity: (cardId: number, quantity: number) =>
    invokeCommand<void>("set_card_quantity", { cardId, quantity }),
  // Change one card to a different printing (picked from the server's
  // variants endpoint): pins scryfall_id and refreshes the display cache.
  setCardPrinting: (
    cardId: number,
    printing: {
      scryfallId: string;
      name: string;
      setCode: string;
      collectorNumber: string;
      lang: string;
      printedName: string | null;
      flavorName?: string | null;
      rarity: string | null;
    },
  ) =>
    invokeCommand<void>("set_card_printing", {
      cardId,
      scryfallId: printing.scryfallId,
      name: printing.name,
      setCode: printing.setCode,
      collectorNumber: printing.collectorNumber,
      lang: printing.lang,
      printedName: printing.printedName,
      rarity: printing.rarity,
      flavorName: printing.flavorName ?? null,
    }),
  // More copies of several cards in one transaction (the Grid's bulk Add
  // Another Copy): added to what each has now.
  addCardCopies: (more: { card_id: number; count: number }[]) =>
    invokeCommand<void>("add_card_copies", { more }),
  // Choose what prints on one card's Reverse. backImageId is required for
  // "image" (Rust rejects the call otherwise) and ignored for the rest.
  setCardBack: (cardId: number, backMode: BackMode, backImageId: number | null) =>
    invokeCommand<void>("set_card_back", { cardId, backMode, backImageId }),
  // Put a Back Card on one card's Reverse, replacing any other back choice.
  setCardBackCard: (cardId: number, backCard: ScryfallFaceSource) =>
    invokeCommand<void>("set_card_back_card", { cardId, backCard }),
  // The same two for several cards in one transaction (the Grid's bulk
  // Card Back…): every card takes the choice, or none does.
  setCardsBack: (cardIds: number[], backMode: BackMode, backImageId: number | null) =>
    invokeCommand<void>("set_cards_back", { cardIds, backMode, backImageId }),
  setCardsBackCard: (cardIds: number[], backCard: ScryfallFaceSource) =>
    invokeCommand<void>("set_cards_back_card", { cardIds, backCard }),
  // A Custom Image as the Back Card's art, in place of its Scryfall face.
  setCardBackArt: (cardId: number, customImageId: number) =>
    invokeCommand<void>("set_card_back_art", { cardId, customImageId }),
  // MPC Fill art chosen for the Back Card, not downloaded yet.
  setCardBackArtPending: (
    cardId: number,
    art: { driveId: string; mpcSource: string; mpcName: string },
  ) =>
    invokeCommand<void>("set_card_back_art_pending", {
      cardId,
      driveId: art.driveId,
      mpcSource: art.mpcSource,
      mpcName: art.mpcName,
    }),
  // Every card in the project back to "inherit".
  resetProjectCardBacks: (projectId: number) =>
    invokeCommand<void>("reset_project_card_backs", { projectId }),
  // Batched persist of post-import resolve results — one transaction for
  // the whole decklist. Field names are the Rust struct's snake_case:
  // Tauri only camelCases top-level command arguments, not struct fields.
  setCardsResolution: (
    updates: {
      card_id: number;
      scryfall_id: string;
      name: string;
      set_code: string;
      collector_number: string;
      lang: string;
      printed_name: string | null;
      rarity: string | null;
      flavor_name?: string | null;
    }[],
  ) => invokeCommand<void>("set_cards_resolution", { updates }),
  // Backfill for cards stored before rarity was: scryfall_id -> rarity,
  // applied to every row of this project pinned to that printing.
  setCardRarities: (projectId: number, rarities: Record<string, string>) =>
    invokeCommand<void>("set_card_rarities", { projectId, rarities }),
  // The same backfill for what the Type, Mana Value and Color sorts read.
  setCardSortData: (projectId: number, sortData: Record<string, CardSortData>) =>
    invokeCommand<void>("set_card_sort_data", { projectId, sortData }),
  // The same backfill for flavor names (scryfall_id -> name).
  setCardFlavorNames: (projectId: number, flavorNames: Record<string, string>) =>
    invokeCommand<void>("set_card_flavor_names", { projectId, flavorNames }),

  getLastProjectId: () => invokeCommand<number | null>("get_last_project_id"),
  setLastProjectId: (projectId: number) =>
    invokeCommand<void>("set_last_project_id", { projectId }),

  // The quit prompt's "Don't ask again" (see QuitPrompt.tsx). Same
  // app_settings-backed store as the two calls above; false until the box
  // is ticked, and until this store has ever been asked.
  getQuitPromptSuppressed: () => invokeCommand<boolean>("get_quit_prompt_suppressed"),
  setQuitPromptSuppressed: (suppressed: boolean) =>
    invokeCommand<void>("set_quit_prompt_suppressed", { suppressed }),

  // The printing picker's "Show Digital" — an app-wide user preference
  // (same app_settings store), not per-popover state. False until ticked.
  /** The MPC Fill browser's language filter, remembered app-wide: "any",
   *  "card" (the card's own language), or an MPC Fill code ("JA"). */
  getMpcFillLanguage: () => invokeCommand<string>("get_mpc_fill_language"),
  setMpcFillLanguage: (language: string) =>
    invokeCommand<void>("set_mpc_fill_language", { language }),

  /** The MPC Fill tab's page size (30, 60 or 120), remembered app-wide. */
  getMpcLibraryPageSize: () => invokeCommand<number>("get_mpc_library_page_size"),
  setMpcLibraryPageSize: (size: number) =>
    invokeCommand<void>("set_mpc_library_page_size", { size }),

  // The Decklist's Add Cards mode, Search or List: an app preference, so
  // the next launch opens the way the user last chose.
  getAddCardsMode: () => invokeCommand<"search" | "paste">("get_add_cards_mode"),
  setAddCardsMode: (mode: "search" | "paste") => invokeCommand<void>("set_add_cards_mode", { mode }),

  // The Decklist's card view, Row or Grid: an app preference like the Add
  // Cards mode above — how a deck is looked at, not what gets printed.
  getDeckViewMode: () => invokeCommand<DeckViewMode>("get_deck_view_mode"),
  setDeckViewMode: (mode: DeckViewMode) =>
    invokeCommand<void>("set_deck_view_mode", { mode }),

  // The Print tab's chosen save folder, remembered app-wide across restarts.
  getPrintSaveFolder: () => invokeCommand<string | null>("get_print_save_folder"),
  setPrintSaveFolder: (folder: string) =>
    invokeCommand<void>("set_print_save_folder", { folder }),

  // Which of the Decklist's panels Cmd/Ctrl+B (sidebar) and +I (Add Cards)
  // have hidden — an app preference like the view mode. Both shown until set.
  getDecklistPanels: () => invokeCommand<DecklistPanels>("get_decklist_panels"),
  setDecklistPanelHidden: (panel: DecklistPanel, hidden: boolean) =>
    invokeCommand<void>("set_decklist_panel_hidden", { panel, hidden }),

  // The Grid view's card size (ADR 0010): 1 is the card's real size on the
  // screen the window is on. An app preference, like the view mode.
  getGridCardZoom: () => invokeCommand<number>("get_grid_card_zoom"),
  setGridCardZoom: (zoom: number) => invokeCommand<void>("set_grid_card_zoom", { zoom }),

  // What "real size" is measured against: each display's physical size
  // (display_size.rs; macOS only, empty elsewhere), and the hand
  // calibrations that override it, by display key (see project_store.rs).
  getDisplaySizes: () => invokeCommand<DisplaySize[]>("get_display_sizes"),
  getDisplayCalibrations: () => invokeCommand<Record<string, number>>("get_display_calibrations"),
  setDisplayCalibration: (key: string, value: number | null) =>
    invokeCommand<void>("set_display_calibration", { key, value }),

  getShowDigitalPrintings: () => invokeCommand<boolean>("get_show_digital_printings"),
  setShowDigitalPrintings: (show: boolean) =>
    invokeCommand<void>("set_show_digital_printings", { show }),

  // App Settings' "Use Proxy Scaler Image Cache" — which image origin this
  // client asks the generation server to fetch card images through (see
  // imageOrigin.ts). True until switched off.
  getImageCacheEnabled: () => invokeCommand<boolean>("get_image_cache_enabled"),
  setImageCacheEnabled: (enabled: boolean) =>
    invokeCommand<void>("set_image_cache_enabled", { enabled }),

  // App Settings' "Power User Mode" — unlocks Imported Models and customizable
  // Target DPIs. Off by default.
  getPowerUserMode: () => invokeCommand<boolean>("get_power_user_mode"),
  setPowerUserMode: (enabled: boolean) =>
    invokeCommand<void>("set_power_user_mode", { enabled }),

  // The PDF tab's registration-mark inset display unit — app-wide, since
  // the stored inset is always mm and this only changes how it reads.
  getCutterInsetUnit: () => invokeCommand<InsetUnit>("get_cutter_inset_unit"),
  setCutterInsetUnit: (unit: InsetUnit) =>
    invokeCommand<void>("set_cutter_inset_unit", { unit }),

  // The PDF tab's registration-mark overlap warning's permanent "Ignore"
  // — app-wide, like the other dismissals above. False until chosen.
  getRegistrationConflictIgnored: () =>
    invokeCommand<boolean>("get_registration_conflict_ignored"),
  setRegistrationConflictIgnored: (ignored: boolean) =>
    invokeCommand<void>("set_registration_conflict_ignored", { ignored }),

  // The boot card-database offer's "Don't ask again" (CardDbPrompt.tsx).
  getCardDbPromptDismissed: () =>
    invokeCommand<boolean>("get_card_db_prompt_dismissed"),
  setCardDbPromptDismissed: (dismissed: boolean) =>
    invokeCommand<void>("set_card_db_prompt_dismissed", { dismissed }),

  // Ids of the first-view tutorials already finished or skipped
  // (tutorial/tutorialStore.ts). Empty until any has been.
  // The Customs/Backs tabs' upscale settings — app-global, one opaque JSON
  // string (libraryUpscale.ts owns the shape). null until first written.
  getLibraryUpscaleSettings: () => invokeCommand<string | null>("get_library_upscale_settings"),
  setLibraryUpscaleSettings: (json: string) =>
    invokeCommand<void>("set_library_upscale_settings", { json }),

  // The launch-time MPC Fill catalog prompt's per-server memory — one
  // opaque JSON string (mpcCatalog.ts owns the shape). Null until written.
  getMpcCatalogPromptState: () => invokeCommand<string | null>("get_mpc_catalog_prompt_state"),
  setMpcCatalogPromptState: (json: string) =>
    invokeCommand<void>("set_mpc_catalog_prompt_state", { json }),

  // The Decklist / PDF / ZIP tabs' settings presets — one opaque JSON blob
  // per tab (settingsPresets.ts owns the shape). Null until first written.
  getSettingsPresets: (kind: PresetKind) =>
    invokeCommand<string | null>("get_settings_presets", { kind }),
  setSettingsPresets: (kind: PresetKind, json: string) =>
    invokeCommand<void>("set_settings_presets", { kind, json }),

  // The copy of the projects database taken before project settings moved
  // into one JSON column (docs/adr/0013). Null once it's gone.
  getSettingsBackup: () => invokeCommand<SettingsBackupInfo | null>("get_settings_backup"),
  deleteSettingsBackup: () => invokeCommand<void>("delete_settings_backup"),

  // The last-chosen import Language / All Languages / Art From, which a
  // new project starts from — one opaque JSON blob (importDefaults.ts owns
  // the shape). Null until the user first changes one.
  getImportDefaults: () => invokeCommand<string | null>("get_import_defaults"),
  setImportDefaults: (json: string) => invokeCommand<void>("set_import_defaults", { json }),

  getCompletedTutorials: () => invokeCommand<string[]>("get_completed_tutorials"),
  markTutorialCompleted: (id: string) =>
    invokeCommand<void>("mark_tutorial_completed", { id }),
  unmarkTutorialsCompleted: (ids: string[]) =>
    invokeCommand<void>("unmark_tutorials_completed", { ids }),

  // Remembered remote server address+port pairs (see connection.tsx) — not
  // project data, but the same app_settings-backed store, so it lives here
  // alongside the other app_settings-backed calls above.
  listRecentHosts: () => invokeCommand<RecentHost[]>("list_recent_hosts"),
  addRecentHost: (host: string, port: number) =>
    invokeCommand<RecentHost[]>("add_recent_host", { host, port }),
  removeRecentHost: (host: string, port: number) =>
    invokeCommand<RecentHost[]>("remove_recent_host", { host, port }),

  // --- The Back Library ------------------------------------------------
  //
  // App-global and client-owned: every uploaded Back Image is visible in
  // every project, and a project points at one by id. The bytes never
  // cross this boundary on the way out — Rust hashes the file, writes it,
  // and (syncBackImage) uploads it to the generation server directly.
  // See docs/adr/0003.
  listBackImages: () => invokeCommand<BackImage[]>("list_back_images"),

  /**
   * Add a file to the library. `thumbnail` is a small JPEG the caller
   * already rendered for its own preview — generating it in Rust would
   * mean adding an image-decoding crate to a build that ships in six
   * platform variants, for one 220px picture.
   *
   * Content-addressed: re-adding identical bytes returns the existing
   * entry rather than a duplicate.
   */
  addBackImage: (args: {
    bytes: number[];
    thumbnail: number[];
    originalFilename: string;
    label: string;
    width: number;
    height: number;
  }) => invokeCommand<BackImage>("add_back_image", { ...args }),

  /** Put a back picked on MPC Fill in the library. The generation
   *  server downloads it (keeping a copy) and Rust takes the bytes
   *  straight from there; art picked before comes back without another
   *  download. */
  importMpcBackImage: (args: MpcImportArgs) =>
    invokeCommand<BackImage>("import_mpc_back_image", { ...args }),

  setBackImageLabel: (id: number, label: string) =>
    invokeCommand<void>("set_back_image_label", { id, label }),

  setBackImageIncludesBleed: (id: number, includesBleed: boolean) =>
    invokeCommand<void>("set_back_image_includes_bleed", { id, includesBleed }),

  /** The declaration with its amount: how much bleed the file carries,
   *  per side, when it carries some. */
  setBackImageBleed: (id: number, includesBleed: boolean, bleedMm: number) =>
    invokeCommand<void>("set_back_image_bleed", { id, includesBleed, bleedMm }),

  /** How many projects have this back selected — the delete confirmation
   *  says so out loud, because those projects end up with NO back rather
   *  than inheriting a replacement. */
  countProjectsUsingBackImage: (id: number) =>
    invokeCommand<number>("count_projects_using_back_image", { id }),
  /** Projects AND cards that would notice this back going away; cards_in_
   *  project narrows the card count to the project the user is looking
   *  at. Cards fall back to the project's Selected Back on delete, so for
   *  them it's a warning rather than a loss. */
  backImageUsage: (id: number, projectId: number | null) =>
    invokeCommand<BackImageUsage>("back_image_usage", { id, projectId }),

  deleteBackImage: (id: number) =>
    invokeCommand<void>("delete_back_image", { id }),

  backImageThumbnail: (id: number) =>
    invokeCommand<string | null>("back_image_thumbnail", { id }),

  /** The original file as a data URL, for the full-image viewer. The
   *  whole upload crosses IPC, so only call it when the viewer opens. */
  backImageFull: (id: number) =>
    invokeCommand<string | null>("back_image_full", { id }),

  getDefaultBackImageId: () =>
    invokeCommand<number | null>("get_default_back_image_id"),

  /** Set the back NEW projects start with. Existing projects keep the id
   *  they copied at creation — a project you printed last month must print
   *  identically today, so the default never reaches back into them. */
  setDefaultBackImageId: (id: number | null) =>
    invokeCommand<void>("set_default_back_image_id", { id }),

  /** Make sure a generation server holds this back's bytes. Cheap to call
   *  unconditionally: Rust GETs first and only uploads on a miss, so
   *  switching servers self-heals through exactly this path. */
  syncBackImage: (id: number, serverBaseUrl: string) =>
    invokeCommand<BackSyncResult>("sync_back_image", { id, serverBaseUrl }),

  // --- The Custom Image library ----------------------------------------
  //
  // The Back Library's shape (app-global, client-owned, content-addressed,
  // bytes never crossing this boundary) applied to card *fronts*. The
  // difference is that these become cards: addCustomCards turns library
  // entries into rows in a project's decklist.
  listCustomImages: () => invokeCommand<CustomImage[]>("list_custom_images"),

  /** Add a file to the library. Content-addressed: re-adding identical
   *  bytes returns the existing entry rather than a duplicate, so the same
   *  art dropped into two projects is one upload and one upscale. */
  addCustomImage: (args: {
    bytes: number[];
    thumbnail: number[];
    originalFilename: string;
    width: number;
    height: number;
  }) => invokeCommand<CustomImage>("add_custom_image", { ...args }),

  /** importMpcBackImage for a card front. */
  importMpcCustomImage: (args: MpcImportArgs) =>
    invokeCommand<CustomImage>("import_mpc_custom_image", { ...args }),

  setCustomImageLabel: (id: number, label: string) =>
    invokeCommand<void>("set_custom_image_label", { id, label }),

  /** Declare how much bleed the file already carries (mm per side). Takes
   *  effect on the server at the next sync, which re-uploads under the new
   *  amount and discards upscales made under the old one. */
  setCustomImageBleed: (id: number, includesBleed: boolean, bleedMm: number) =>
    invokeCommand<void>("set_custom_image_bleed", { id, includesBleed, bleedMm }),

  /** How many project cards use this image — the delete confirmation says
   *  so out loud, because those cards are deleted with it. Unlike a Back
   *  Image, which a project merely selects, a Custom Image IS the card. */
  countCardsUsingCustomImage: (id: number) =>
    invokeCommand<number>("count_cards_using_custom_image", { id }),

  deleteCustomImage: (id: number) =>
    invokeCommand<void>("delete_custom_image", { id }),

  /** What deleting every MPC Fill download would do (hashes empty). */
  countMpcDownloads: () => invokeCommand<MpcDownloadsSummary>("count_mpc_downloads"),
  /** Delete every MPC Fill image from the library. Cards that are one go
   *  with it; faces printing one keep it chosen, not downloaded. Returns
   *  what it did, with the deleted images' hashes. */
  deleteMpcDownloads: () => invokeCommand<MpcDownloadsSummary>("delete_mpc_downloads"),

  customImageThumbnail: (id: number) =>
    invokeCommand<string | null>("custom_image_thumbnail", { id }),

  /** The original file as a data URL, for the full-image viewer. The
   *  whole upload crosses IPC, so only call it when the viewer opens. */
  customImageFull: (id: number) =>
    invokeCommand<string | null>("custom_image_full", { id }),

  /** Add one card per image to a project, appended at the end. Not
   *  resolve-gated, unlike every other import path — there is nothing to
   *  resolve, which is what lets this work with no server reachable. */
  // One resolved Scryfall card with a library image on one face (the MPC
  // Fill tab's Add to Project): always a card of its own, never merged into
  // one already in the deck — unless that one prints this very art.
  addCardWithFaceArt: (
    projectId: number,
    card: ResolvedImportCard,
    face: number,
    totalFaces: number,
    customImageId: number,
  ) =>
    invokeCommand<CardRow[]>("add_card_with_face_art", {
      projectId,
      card,
      face,
      totalFaces,
      customImageId,
    }),
  addCustomCards: (projectId: number, customImageIds: number[]) =>
    invokeCommand<CardRow[]>("add_custom_cards", { projectId, customImageIds }),

  /** Add an imported MPC order's cards: copies per front, and each line's
   *  own back. A line matching an existing row's image and back adds its
   *  copies to that row. */
  addCustomCardsWithBacks: (projectId: number, items: CustomCardItem[]) =>
    invokeCommand<CardRow[]>("add_custom_cards_with_backs", { projectId, items }),

  /** Print a Custom Image in place of face `face` of a Scryfall card
   *  whose printing has `totalFaces` faces. */
  setCardFaceArt: (cardId: number, face: number, totalFaces: number, customImageId: number) =>
    invokeCommand<void>("set_card_face_art", { cardId, face, totalFaces, customImageId }),

  /** Choose MPC Fill art for a face without downloading it (an import
   *  with "Art from: MPC Fill"); Download images or Generate fetches it. */
  setCardFaceArtPending: (
    cardId: number,
    face: number,
    totalFaces: number,
    art: { driveId: string; mpcSource: string; mpcName: string },
  ) =>
    invokeCommand<void>("set_card_face_art_pending", {
      cardId,
      face,
      totalFaces,
      driveId: art.driveId,
      mpcSource: art.mpcSource,
      mpcName: art.mpcName,
    }),

  /** Print face `face` of a Scryfall card from another printing of it.
   *  A source that is the card's own printing and face clears the face
   *  instead (it follows the card's printing again). */
  setCardFacePrinting: (
    cardId: number,
    face: number,
    totalFaces: number,
    source: ScryfallFaceSource,
  ) => invokeCommand<void>("set_card_face_printing", { cardId, face, totalFaces, source }),

  /** Back to the printing's own art for one face, or every face (null). */
  clearCardFaceArt: (cardId: number, face: number | null) =>
    invokeCommand<void>("clear_card_face_art", { cardId, face }),

  /** How many cards print this image on a face — they go back to their
   *  Scryfall art if it's deleted. */
  countFaceArtUsingCustomImage: (id: number) =>
    invokeCommand<number>("count_face_art_using_custom_image", { id }),

  /** Make sure a generation server holds this image's bytes. Cheap to call
   *  unconditionally: Rust GETs first and only uploads on a miss. This is
   *  the whole "don't upload until the server needs it" mechanism — call
   *  it before generating and before exporting, never on add. */
  syncCustomImage: (id: number, serverBaseUrl: string) =>
    invokeCommand<CustomSyncResult>("sync_custom_image", { id, serverBaseUrl }),
};

