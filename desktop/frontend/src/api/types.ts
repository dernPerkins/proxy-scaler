// Mirrors proxy_scaler/api/schemas.py — the generation server's request/
// response shapes only. Project types (mirroring the Rust project_store
// structs) live in api/project.ts instead; see ARCHITECTURE.md for the
// split. Hand-written for now; a later pass can generate these from
// FastAPI's OpenAPI schema (openapi-typescript) so the two sides can't
// silently drift.

export interface TilePreset {
  key: string;
  label: string;
  tile: number;
}

export interface ModelOption {
  value: string;
  label: string;
  // Relative-speed wording from the server ("Best quality — slowest" /
  // "Balanced" / "Fastest"), appended to dropdown labels.
  speed: string;
  // Runtime ("torch" | "ncnn") and the dropdown header ("Models" /
  // "Vulkan Models"). Optional: an older server omits them, and
  // ModelSelect then renders a single ungrouped list.
  backend?: string;
  group?: string;
  // Compact badge text, per-OS where it differs (see constants.ts
  // registerShortLabels). Absent from an older server.
  short_label?: string;
  // Vulkan models tile by "GPU VRAM" tier instead of a free number; the
  // chosen tier's `tile` is written into settings.tile_size. Empty/absent
  // for torch models.
  tile_presets?: TilePreset[];
  default_tile_preset?: string | null;
  scale?: number;
  is_imported?: boolean;
  architecture?: string | null;
}

export interface ImportedModel {
  id: string;
  name: string;
  short_label: string;
  filename: string;
  format: string;
  architecture: string;
  scale: number;
  file_size: number;
  sha256: string;
  created_at: string;
}

// Mirrors DeviceOut — whether the connected server has a real GPU (CUDA
// or Apple MPS) to upscale on, used to pick a sensible default model
// instead of guessing from Local-vs-Remote mode alone. See
// connection.tsx's device probe and ProjectContext.tsx's
// recommendedDefaultModel().
export interface Device {
  kind: "gpu" | "cpu";
  // The actual torch backend behind `kind`. `kind` collapses every GPU
  // backend to "gpu", which isn't enough to choose a default model:
  // Apple Silicon is a real GPU but far slower than CUDA on the heavy
  // transformer models. Optional and widened to `string` on purpose — a
  // server older than this field simply omits it, and torch can grow
  // backend names we don't know about, so consumers must always have a
  // sane branch for "something else."
  backend?: "cuda" | "mps" | "privateuseone" | "cpu" | "unknown" | (string & {});
  // A real Vulkan GPU is usable for the "Vulkan Models" (a separate axis
  // from `kind`/`backend`, which describe torch's device). Absent on an
  // older server: unknown, not false.
  vulkan?: boolean;
  // ONNX Runtime WebGPU present (UltraSharpV2/IllustrationJaNai on any GPU).
  webgpu?: boolean;
}

// What both /api/resolve, /api/generate, and /api/pdf take as their card
// list — the client's own raw/parsed decklist entries (see
// project.ts::CardRow), never a server-side project_id.
export interface DeckEntryIn {
  quantity: number;
  name: string;
  set_code?: string | null;
  collector_number?: string | null;
  raw_line?: string;
  // Pinned printing + language preference (see project.ts::CardRow).
  // scryfall_id makes resolution exact server-side; lang steers id-less
  // entries toward the project's preferred language.
  scryfall_id?: string | null;
  lang?: string | null;
  // Set instead of scryfall_id for a Custom Image: the sha256 the server
  // identifies the uploaded art by. `name` is then a display name and
  // set_code/collector_number are absent. See proxy_scaler/customs.py.
  custom_hash?: string | null;
  // This card's own back (see project.ts::CardRow.back_mode). "inherit"
  // (or absent) takes the request's universal back_image_hash and the
  // project's reverse_fill; "blank" prints nothing; "image" prints the
  // back whose sha256 is back_hash, which must also appear in the
  // request's back_images manifest. Servers before 0.6.0 ignore both.
  back_mode?: BackMode;
  back_hash?: string | null;
  // Sent only in back_mode "card": the Back Card (docs/adr/0011).
  back_card?: BackCardIn | null;
  // Faces of this Scryfall card printed from a Custom Image (MPC Fill art)
  // instead of the printing's own art. Servers before
  // MPC_FILL_MIN_SERVER_VERSION drop it and print the Scryfall art.
  face_overrides?: FaceOverrideIn[];
}

/** Mirrors FaceOverrideIn (server): `face` is 0 for a single-faced card
 *  or a DFC's front, 1 for a DFC's back. */
export interface FaceOverrideIn {
  face: number;
  total_faces: number;
  /** null: MPC Fill art chosen but not downloaded yet — the face prints
   *  nothing (reported missing), never its Scryfall art. Null too when
   *  scryfall_id is set. */
  custom_hash: string | null;
  /** The face prints face `source_face` of this other printing of the
   *  card instead (exclusive with custom_hash). */
  scryfall_id?: string | null;
  source_face?: number | null;
}

/** What a card's Reverse takes when it isn't a transform face. Mirrors
 *  project_cards.back_mode (Rust) and DeckEntryIn.back_mode (server). */
export type BackMode = "inherit" | "blank" | "image" | "card";

/** A Back Card on the wire (BackCardIn): one face of a different Scryfall
 *  printing, printed on the entry's Reverse under its own name. */
export interface BackCardIn {
  scryfall_id: string;
  source_face: number;
  name: string;
  /** Its art, when not its own Scryfall face: a Custom Image's hash. */
  custom_hash?: string | null;
  /** MPC Fill art chosen for it but not downloaded yet. */
  art_pending?: boolean;
}

/** One back a print request may draw on, with the Back Library's own
 *  declaration about its bleed — per back, because a themed token back and
 *  the universal back needn't agree. Mirrors BackImageIn. */
export interface BackImageRef {
  hash: string;
  includes_bleed: boolean;
  bleed_mm: number | null;
  label?: string;
}

export interface ResolvedFace {
  scryfall_id: string;
  face_index: number | null;
  face_label: string | null;
  face_name: string;
  card_name: string;
  set_code: string;
  collector_number: string;
  png_url: string;
  image_status: string | null;
  // Printing language — persisted (with scryfall_id) into the local card
  // row after a resolve. Optional: older servers don't send it.
  lang?: string;
  // Localized name as printed on a non-English card; null/absent for
  // English printings.
  printed_name?: string | null;
  // The name a Universes Beyond printing carries instead of the card's own.
  flavor_name?: string | null;
  // The printing's rarity, stored with the pinned card. Absent from older
  // servers; null for a corpus imported before rarity was kept.
  rarity?: string | null;
  // What the Type, Mana Value and Color sorts read, off the card's front
  // face (see CardRow). Absent from older servers; null for a corpus
  // imported before they were kept.
  type_line?: string | null;
  mana_value?: number | null;
  colors?: string | null;
}

export interface ResolvedCard {
  raw_line: string;
  quantity: number;
  faces: ResolvedFace[];
  warnings: string[];
}

export interface ResolveFailure {
  raw_line: string;
  error: string;
}

export interface ResolveResult {
  resolved: ResolvedCard[];
  failed: ResolveFailure[];
}

/** Where the generation server fetches card images from: the Proxy
 *  Scaler image cache (falling back to Scryfall) or Scryfall directly.
 *  The client's App Settings choice — see imageOrigin.ts. */
export type ImageOrigin = "worker" | "scryfall";

export interface GenerateRequest {
  project_tag: string;
  entries: DeckEntryIn[];
  model: string;
  dpi_targets: number[];
  skip_existing?: boolean;
  tile_size?: number;
  /** Whether Custom Images are upscaled too — see ProjectSettings.
   *  An older server drops it and registers customs only. */
  custom_upscale?: "off" | "target" | "native";
  /** False upscales only the request's Custom Images (the Decklist's
   *  Upscale Customs / Upscale MPC Fill). An older server drops it and
   *  upscales Scryfall faces too. */
  scryfall_upscale?: boolean;
  /** An older server drops it and fetches from Scryfall directly. */
  image_origin?: ImageOrigin;
  output_dir: string;
  cache_dir: string;
  weights_dir: string;
  /** Where Back Images and their upscales live — a sibling of the two
   *  above, deliberately outside both wipe paths. Empty from servers
   *  older than back printing. */
  backs_dir?: string;
}

/** Mirrors LibraryUpscaleIn: upscale one Custom (or, later, Back) Image
 *  straight from its library tab — no project involved. Queued under the
 *  server's fixed library tag; the resulting registry row is global, so
 *  any project the image belongs to adopts it. */
export interface LibraryUpscaleRequest {
  kind: "custom" | "back";
  content_hash: string;
  /** The name the task and file carry — the library label. */
  label: string;
  model: string;
  dpi_targets: number[];
  tile_size: number;
  /** "target" resizes to each selected DPI the upload doesn't reach;
   *  "native" keeps the model's 4x result (capped at 2400 DPI). */
  mode: "target" | "native";
  output_dir: string;
  cache_dir: string;
  weights_dir: string;
}

/** Mirrors LibraryStatusOut: everything ever queued or made for one
 *  library image, across every project and the library tag. */
export interface LibraryStatus {
  tasks: Task[];
  gallery: GalleryItem[];
}

/** Mirrors DownloadOriginalsIn: download-only batch — fetch and cache the
 *  ~300 DPI Scryfall originals, no upscaling. No model/dpi_targets/
 *  skip_existing: downloads always target the (300, "original") sentinel
 *  variant and always skip already-cached originals. output_dir/
 *  weights_dir ride along only because the task table requires them. */
export interface DownloadOriginalsRequest {
  project_tag: string;
  entries: DeckEntryIn[];
  output_dir: string;
  cache_dir: string;
  weights_dir: string;
  image_origin?: ImageOrigin;
}

/** Mirrors RefetchOriginalIn: re-download one face's Scryfall original,
 *  overwriting the cached copy. Same shape as RegenerateGalleryItemRequest
 *  minus tile_size (nothing is upscaled). */
export interface RefetchOriginalRequest {
  project_tag: string;
  output_dir: string;
  cache_dir: string;
  weights_dir: string;
  image_origin?: ImageOrigin;
}

export interface RegenerateGalleryItemRequest {
  // Redo one exact existing variant unchanged — its scryfall_id/png_url/
  // model/dpi come from the stored gallery item server-side, not from
  // the client. tile_size is recalculated from the *current* sidebar
  // setting for that variant's model. output_dir/cache_dir/weights_dir
  // are generation-machine-local paths the server no longer has any
  // other way to know (see ARCHITECTURE.md).
  // project_tag says whose regeneration this is: gallery rows are global
  // registry entries shared across projects, so the item itself no
  // longer carries one.
  project_tag: string;
  tile_size?: number;
  output_dir: string;
  cache_dir: string;
  weights_dir: string;
  image_origin?: ImageOrigin;
}

export interface GenPathsInfo {
  // Absolute paths as resolved on the generation server's machine — in
  // Remote mode these describe the remote host's filesystem, not this
  // one's. See misc.py::get_paths.
  output_dir: string;
  cache_dir: string;
  weights_dir: string;
}

export interface GenerateResult {
  queued: number;
  failed: number;
  task_ids: number[];
  notes: string[];
}

export type TaskStatus = "pending" | "running" | "done" | "failed" | "canceled";

export interface Task {
  id: number;
  project_tag: string | null;
  status: TaskStatus;
  // Exactly one of these identifies the face. scryfall_id is "" for a
  // Custom Image rather than absent, so the field's type is unchanged.
  scryfall_id: string;
  custom_hash?: string | null;
  /** Set for a Back Image's task or registry row (db migration 010). */
  back_hash?: string | null;
  face_index: number | null;
  face_label: string | null;
  face_name: string;
  card_name: string;
  set_code: string;
  collector_number: string;
  dpi: number;
  model: string;
  error: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  lang?: string;
  /** What the task does, as the server stored it when it was queued.
   *  null for a task queued before it did (db migration 012); absent from
   *  an older server. */
  task_type?: TaskType | null;
}

export type TaskType = "download" | "upscale" | "add";

export interface WorkerStatus {
  running: boolean;
  // True while the worker is started-but-held (the desktop spawn passes
  // --hold-worker; ResumeTasksPrompt releases it). Optional because older
  // or remote servers don't send it — undefined reads as not held.
  held?: boolean;
  // Non-null when an unacknowledged GPU→CPU OOM fallback is pending: a
  // JSON note ({at, task_id, face_name, model}) written by the worker the
  // moment it happened. CpuFallbackPrompt shows the dialog and clears it
  // via ackCpuFallback(). Optional for older servers.
  cpu_fallback?: string | null;
}

export interface GalleryItem {
  id: number;
  // Exactly one of these identifies the image; see Task above.
  scryfall_id: string;
  custom_hash?: string | null;
  /** Set for a Back Image's task or registry row (db migration 010). */
  back_hash?: string | null;
  face_index: number | null;
  face_label: string | null;
  face_name: string;
  card_name: string;
  set_code: string;
  collector_number: string;
  dpi: number;
  model: string;
  image_filename: string;
  lang?: string;
  // Where inference ran: "gpu" | "cpu" | "unknown". Optional for older
  // servers; used to mark CPU-fallback output on GPU machines.
  device?: string;
}

// --- Card corpus (routers/cards.py) ---------------------------------------
// The generation server's locally-imported Scryfall bulk data: import
// lifecycle, languages present, and the printing-variants listing behind
// the change-printing picker.

export type CardDataset = "default_cards" | "all_cards";

export interface CardDbLocal {
  dataset_type: CardDataset;
  dataset_updated_at: string;
  imported_at: string;
  card_count: number;
}

export interface CardDbStatus {
  // null until a first import fully finishes.
  local: CardDbLocal | null;
  import_running: boolean;
  active_job_id: string | null;
}

export interface CardImportStatus {
  status: "running" | "done" | "failed" | "canceled";
  phase: "checking" | "downloading" | "importing" | "finalizing";
  dataset: CardDataset;
  bytes_downloaded: number;
  total_bytes: number | null;
  rows_imported: number;
  error: string | null;
}

/** The MPC Fill art catalog imported on the generation server
 *  (mpc_catalog.py). */
export interface MpcCatalogLocal {
  version: string;
  generated_at: string | null;
  imported_at: string;
  card_count: number;
  source_count: number;
  /** How many sources MPC Fill lists in all; `source_count` of them share
   *  a public Drive folder. Null from an older crawl. */
  source_total: number | null;
}

export interface MpcCatalogStatus {
  // null until a first update fully finishes; MPC Fill art search is
  // unavailable until then (users never call mpcfill.com).
  local: MpcCatalogLocal | null;
  import_running: boolean;
  active_job_id: string | null;
}

export interface MpcCatalogCheck {
  remote_version: string;
  local_version: string | null;
  update_available: boolean;
  changed_sources: number;
  removed_sources: number;
  download_bytes: number;
  card_count: number;
}

export interface MpcCatalogImportStatus {
  status: "running" | "done" | "failed" | "canceled";
  phase: "checking" | "downloading" | "importing";
  bytes_downloaded: number;
  total_bytes: number | null;
  rows_imported: number;
  error: string | null;
}

export interface CardVariant {
  scryfall_id: string;
  name: string;
  printed_name: string | null;
  /** What a Universes Beyond printing calls the card ("Cloud Strife"). */
  flavor_name?: string | null;
  set_code: string;
  set_name: string | null;
  collector_number: string;
  lang: string;
  released_at: string | null;
  digital: boolean;
  image_status: string | null;
  highres_image: boolean;
  // How many output images one generation of this printing produces per
  // DPI (2 for a DFC, else 1) — the picker's coverage math compares
  // generated faces against it. Optional: older servers don't send it,
  // and absent reads as 1.
  face_count?: number;
  // The name of each of those faces, in order — the image grid's flip
  // label. Absent from older servers.
  face_names?: string[];
  // Scryfall's image version for this printing; goes into its thumbnail
  // URLs so they can be cached forever (a replaced scan is a new version,
  // so a new URL). Absent from older servers or for a printing with no image.
  image_version?: string | null;
  // Scryfall's rarity ("common", "uncommon", "rare", "mythic", "special",
  // "bonus") — colors the set symbol. Absent from older servers, null for
  // a corpus imported before rarity was stored.
  rarity?: string | null;
  // What the Type, Mana Value and Color sorts read, off the card's front
  // face (see CardRow). Absent from older servers; null for a corpus
  // imported before they were kept.
  type_line?: string | null;
  mana_value?: number | null;
  colors?: string | null;
}

/** One card a typed name search matched (GET /api/cards/search). */
export interface CardSearchHit {
  name: string;
  oracle_id: string;
  /** English printings — what results are ranked by after match quality. */
  printings: number;
  /** The printing a bare-name import would pick: what Quick Add adds.
   *  Null when the strict language has no printing of it. */
  default: CardVariant | null;
}

export interface CardVariantsResult {
  anchor: CardVariant;
  variants: CardVariant[];
  total: number;
}

// One generated (dpi, face) pair found in the server's generated-images
// registry; face_index null = single-faced (same convention as
// GalleryItem).
export interface GeneratedPair {
  dpi: number;
  // Absent from servers older than 0.5.0.
  model?: string;
  face_index: number | null;
}

export interface GalleryStatusResult {
  // Keyed by scryfall_id; ids with nothing generated are simply absent.
  // Cross-project by construction — an image generated under any project
  // counts — and answered from the registry alone (no filesystem stats),
  // so a just-deleted file can linger as generated until the next
  // adopt/prune reconcile.
  statuses: Record<string, GeneratedPair[]>;
}

export interface PdfLayoutRequest {
  project_tag: string;
  entries: DeckEntryIn[];
  /** The Manual sort's per-copy order: one `entries` index per printed
   *  copy. Omitted for every other sort; an older server ignores it. */
  copy_order?: number[];
  /** The Manual sort's order with a face on each item: [index, 0] for a
   *  copy, [index, 1] for a double-faced card's transform side placed as a
   *  card of its own. Wins over copy_order on a server that knows it. */
  face_order?: [number, 0 | 1][];
  project_name?: string;
  page_width_mm: number;
  page_height_mm: number;
  cols: number;
  rows: number;
  bleed_mm?: number;
  spacing_x_mm?: number;
  spacing_y_mm?: number;
  offset_x_mm?: number;
  offset_y_mm?: number;
  guide_width_pt?: number;
  guide_length_mm?: number;
  export_dpi?: number;
  preferred_dpi?: number | null;
  preferred_model?: string | null;
  /** Source the run from the cached ~300 DPI Scryfall originals instead
   *  of upscaled outputs; the preferred pair is ignored when true. Only
   *  send true after serverSupportsOriginals() — older servers silently
   *  drop the field and render with the preferred settings. */
  use_originals?: boolean;

  // Guides — four independent HIDE flags, replacing show_cut_lines. NOT
  // optional: the server requires them and 422s without them, which is
  // deliberately how an out-of-date client finds out rather than silently
  // rendering with guide settings nobody chose. Kept as `hide_*` so the
  // wire, the stored setting and the checkbox all share one polarity.
  hide_card_guides_front: boolean;
  hide_page_guides_front: boolean;
  hide_card_guides_back: boolean;
  hide_page_guides_back: boolean;

  // Guide styling. guide_width_pt / guide_length_mm above are the Card
  // Guides'. All optional — the server defaults them to the look before
  // they existed. Only send them after serverSupportsGuideStyles(): older
  // servers silently drop the fields and render the default guides.
  page_guide_width_pt?: number | null;
  card_guide_color?: string;
  page_guide_color?: string;
  card_guide_line?: GuideLine;
  page_guide_line?: GuideLine;
  card_guide_corners?: GuideCorners;
  corner_radius?: CornerRadius;
  custom_corner_radius_mm?: number;
  // How far Card Guides sit out from the trim line, onto the bleed; the
  // server limits it to fit the bleed. Only send it after
  // serverSupportsCardGuideOffset(): older servers drop it silently.
  card_guide_offset_mm?: number;

  // Electronic cutter — registration marks for a cutting machine. All
  // optional: the server defaults them. Only send a cutter other than
  // "none" after serverSupportsCutterMarks() — older servers silently
  // drop the fields and render a sheet without marks.
  cutter?: Cutter;
  cutter_mark_style?: CutterMarkStyle;
  cutter_orientation?: CutterOrientation;
  cutter_inset_mm?: number;
  hide_cutter_marks_front?: boolean;
  hide_cutter_marks_back?: boolean;

  // Back printing.
  back_printing?: boolean;
  /** A double-faced card's transform side prints on its own back rather
   *  than as a separate card. Inert while back_printing is false. */
  back_faces_as_reverse?: boolean;
  /** What fills a Reverse for a card with no transform side. "blank"
   *  needs no Back Image at all. */
  reverse_fill?: ReverseFill;
  page_order?: PageOrder;
  flip_edge?: FlipEdge;
  back_offset_x_mm?: number;
  back_offset_y_mm?: number;
  /** Content hash of the Selected Back. The bytes are synced separately
   *  (sync_back_image), so this stays a short string on preview calls. */
  back_image_hash?: string | null;
  back_image_includes_bleed?: boolean;
  /** How much bleed (mm per side) the Selected Back carries when it
   *  declares some. Servers before 0.3.3 ignore it and fit the whole file
   *  to the bled box instead. */
  back_image_bleed_mm?: number | null;
  /** Every back this request may use: the universal one and each distinct
   *  per-card back, each with its own bleed declaration. Servers before
   *  0.6.0 ignore it and print back_image_hash everywhere. */
  back_images?: BackImageRef[];
  /** Preview only: render page 1's Back Page, mirrored. */
  preview_back_page?: boolean;
}

/** What goes on a Reverse belonging to a card with no transform side.
 *  "blank" leaves it empty — the mode for printing a deck purely so its
 *  double-faced cards get their own backs. The Back Page is still
 *  emitted either way, or the sheet falls out of register. */
export type ReverseFill = "back_image" | "blank";

/** A guide kind's stroke. Mirrors pdf_layout.GuideLine. */
export type GuideLine = "solid" | "dashed";
/** Card Guides only: a "+" at each trim corner, or a quarter arc that
 *  follows the card's rounded corner. Mirrors pdf_layout.GuideCorners. */
export type GuideCorners = "square" | "rounded";
/** The corner rounded Card Guides and cut-file trim boxes follow: modern,
 *  Limited Edition Alpha's on Alpha printings or on every card, or a
 *  custom radius on every card. Mirrors pdf_layout.CornerRadius. */
export type CornerRadius = "modern" | "alpha_cards" | "all_cards" | "custom";

/** "duplex" (front, back, front, back…) is what a duplex printer driver
 *  expects; "fronts_then_backs" is for hand-feeding a stack through a
 *  single-sided printer. */
export type PageOrder = "duplex" | "fronts_then_backs";

/** Which edge the printer turns the sheet on. Must match the printer's own
 *  duplex setting — it decides whether a Back Page mirrors its columns or
 *  its rows, and getting it wrong puts every back on the wrong card. */
export type FlipEdge = "long" | "short";

/** Which cutting machine, if any, the sheet carries registration marks
 *  for. Mirrors CutterIn. */
export type Cutter = "none" | "silhouette";

/** Silhouette mark layout: three_point (Cameo 4/5, Portrait — square plus
 *  two L's) or four_point (Cameo 5α, Pro MK II — an L in every corner). */
export type CutterMarkStyle = "three_point" | "four_point";

/** The orientation the sheet is loaded into the cutter — independent of
 *  the page's own. When it differs, the marks (and the cut file) are laid
 *  out for the rotated frame the cutter sees. */
export type CutterOrientation = "portrait" | "landscape";

/** Display unit for the registration-mark inset. The stored value is
 *  always mm; this is an app-wide preference. */
export type InsetUnit = "in" | "mm";

/** An axis-aligned box on the page, mm, y down. Mirrors RectOut. */
export interface RectMm {
  x_mm: number;
  y_mm: number;
  w_mm: number;
  h_mm: number;
}

/** Card order for the Decklist display AND the PDF/ZIP export output —
 *  one shared, persisted control (see deckEntries.sortCards). "Manual" is
 *  the per-copy order dragged into the Grid view (docs/adr/0009), which
 *  is decklist insert order until something is dragged. Every other sort
 *  also runs descending (ProjectSettings.sort_descending). */
export type SortPrimary =
  | "Manual"
  | "Name"
  | "Type"
  | "Mana Value"
  | "Color"
  | "Rarity"
  | "Set"
  | "Dual Faced";

// Mirrors PdfJobOut/PdfJobStatusOut. A render job exists because building
// a sheet costs ~0.7s per unique card image, so the client needs something
// to poll instead of one long opaque POST.
export type PdfJobRequest = PdfLayoutRequest;

export interface PdfJobStarted {
  job_id: string;
  /** Unique source images to process — the progress bar's denominator. */
  total: number;
}

export interface PdfJobStatus {
  status: "rendering" | "done" | "failed" | "canceled";
  completed: number;
  total: number;
  error: string | null;
}

/** Mirrors PdfPageImagesIn: the sheet as one image per page. `archive`
 *  picks the delivery — one ZIP, or the pages fetched one at a time (for
 *  saving into a folder). */
export type PageImageFormat = "jpg" | "png";

export interface PageImagesJobRequest extends PdfLayoutRequest {
  image_format: PageImageFormat;
  archive: boolean;
  /** What the page files are named after, when not the project's name. */
  file_name?: string;
}

/** Mirrors PdfPageImageNamesOut. */
export interface PageImageNames {
  /** The cleaned name every output shares: `<stem>.pdf`, `<stem>.zip`. */
  stem: string;
  files: string[];
}

/** Mirrors PdfPageImagesJobOut. Polled and cancelled like a PDF job. */
export interface PageImagesJobStarted {
  job_id: string;
  /** Pages to render — the progress bar's denominator. */
  total: number;
  /** Each page's file name, in the PDF's page order. */
  files: string[];
}

export interface PdfPreview {
  units: number;
  // Decklist entries with no generated image at all, or a DFC entry
  // missing one or more of its faces. Does NOT include gallery images
  // with no matching decklist entry any more — those are silently left
  // out of the print run, not an error.
  missing: string[];
  page_count: number;
  // Cards with no generated image at the selected Preferred DPI. They are
  // excluded from the sheet rather than printed at another resolution, so
  // this must be shown — otherwise they silently disappear.
  missing_at_dpi: string[];
  /** The request's `entries` indices behind `missing` and `missing_at_dpi`,
   *  for offering to download or upscale exactly those cards. Absent on
   *  older servers. */
  missing_entries?: number[];
  missing_at_dpi_entries?: number[];
  /** Scryfall cards printing from their ~300 DPI original because they
   *  have no upscale (or none at Preferred DPI). Absent on older servers. */
  from_originals?: string[];

  /** Reverses that would take the Back Image rather than a Back Face.
   *  Zero with back printing on means an all-double-faced sheet, which
   *  legitimately needs no Back Image at all. */
  reverses_needing_back_image: number;
  /** At least one Reverse would come up blank. Blocks the render. */
  missing_back_image: boolean;
  /** Pages the PDF will contain, Back Pages included. page_count stays
   *  the number of sheets you feed the printer. */
  total_page_count: number;
}

// Mirrors PdfPageSlotOut/PdfPagePreviewOut — a distinct, page-1-only
// visual layout preview (geometry + small embedded thumbnails), not to
// be confused with the numbers-only PdfPreview above.
export interface PdfPageSlot {
  card_name: string;
  face_label: string | null;
  model: string | null;
  dpi: number | null;
  thumbnail_data_url: string | null;
  /** This position shows the Back Image rather than a card. Labelled
   *  differently — "Card back" is not a card name. */
  is_back_image?: boolean;
  /** This position's rounded Card Guide radius, mm (Radius). */
  corner_radius_mm?: number | null;
}

export interface PdfPagePreview {
  page_w_mm: number;
  page_h_mm: number;
  cols: number;
  rows: number;
  margin_x_mm: number;
  margin_y_mm: number;
  cell_w_mm: number;
  cell_h_mm: number;
  bled_card_w_mm: number;
  bled_card_h_mm: number;
  bleed_mm: number;
  guide_width_pt: number;
  guide_length_mm: number;
  /** Guide styling, echoed so the preview draws what the PDF will. Absent
   *  from servers older than guide styles — the preview falls back to the
   *  default look, which is what such a server prints. */
  page_guide_width_pt?: number | null;
  card_guide_color?: string;
  page_guide_color?: string;
  card_guide_line?: GuideLine;
  page_guide_line?: GuideLine;
  card_guide_corners?: GuideCorners;
  corner_radius?: CornerRadius;
  custom_corner_radius_mm?: number;
  /** Already limited to fit the bleed. Absent from servers older than the
   *  offset — the guides sit on the trim line. */
  card_guide_offset_mm?: number;
  /** The rounded Card Guides' radius for a cell with no slot; a slot's
   *  own corner_radius_mm overrides it. Absent from servers older than
   *  Radius — the preview uses its own constant. */
  corner_radius_mm?: number | null;
  /** Total size of the card grid. The server reports it rather than
   *  refusing an oversized grid — a custom offset may push past an edge
   *  on purpose — so the client compares these against the page and
   *  warns. Absent (0) from servers older than this. */
  grid_w_mm: number;
  grid_h_mm: number;
  /** This page's images are drawn upside down — true only for a Back Page
   *  whose sheet turns about a horizontal axis. The preview has to show
   *  it, since checking the flip edge is what the preview is for. */
  rotated?: boolean;
  /** Already resolved for the page kind being previewed, so this doesn't
   *  re-derive which of the four flags applies. */
  hide_card_guides: boolean;
  hide_page_guides: boolean;
  /** Cutter registration marks this page carries (empty when there is no
   *  cutter or they are hidden on this page kind), the keep-out zones
   *  around them, and whether any card intrudes on a zone. Absent from
   *  servers older than cutter support. */
  registration_marks?: RectMm[];
  registration_keep_out?: RectMm[];
  registration_conflict?: boolean;
  page_count: number;
  /** A Back Page preview returns the FULL grid including empty positions
   *  (cells are placed by mirrored index); a front preview returns only
   *  the occupied prefix. */
  slots: PdfPageSlot[];
}

// --- ZIP export ------------------------------------------------------------

/** Mirrors ExportFormatIn. "default": every unique matched face once in
 *  FRONT/, plus the Selected Back (if any) as the only BACK/ entry.
 *  "tcgplaytest": the vendor's paired layout — one FRONT/BACK file pair
 *  per physical copy, matched by natural filename order, counts equal. */
export type ExportZipFormat = "default" | "tcgplaytest";

/** Mirrors ExportImageFormatIn. "png": the stored files as they are
 *  (byte-for-byte when no bleed is added). "jpg": every image re-encoded,
 *  rounded-corner alpha flattened first. */
export type ExportImageFormat = "png" | "jpg";

/** Mirrors ExportZipIn. Same scoping/quantity/selector story as
 *  PdfLayoutRequest: preferred_dpi is a hard filter, preferred_model
 *  wins among the eligible variants. */
export interface ExportZipRequest {
  project_tag: string;
  entries: DeckEntryIn[];
  /** The Manual sort's per-copy order: one `entries` index per printed
   *  copy. Omitted for every other sort; an older server ignores it. */
  copy_order?: number[];
  /** The Manual sort's order with a face on each item: [index, 0] for a
   *  copy, [index, 1] for a double-faced card's transform side placed as a
   *  card of its own. Wins over copy_order on a server that knows it. */
  face_order?: [number, 0 | 1][];
  project_name: string;
  preferred_dpi: number | null;
  preferred_model: string | null;
  /** Same semantics (and same server-version caveat) as
   *  PdfLayoutRequest.use_originals. */
  use_originals?: boolean;
  format: ExportZipFormat;
  back_image_hash: string | null;
  /** Output options (server-version caveat: see config.ts's
   *  EXPORT_OPTIONS_MIN_SERVER_VERSION). Omitted = the original export. */
  image_format?: ExportImageFormat;
  /** Edge-extend bleed_mm per side onto every image at its native DPI —
   *  what MakePlayingCards.com expects inside the file. */
  with_bleed?: boolean;
  bleed_mm?: number;
  /** The Selected Back already carries bleed (its Back Library flag), so
   *  with_bleed cover-fits it rather than adding a second border. */
  back_image_includes_bleed?: boolean;
  /** How much bleed (mm per side) the Selected Back carries when it
   *  declares some. Servers before 0.3.3 ignore it and fit the whole file
   *  to the bled box instead. */
  back_image_bleed_mm?: number | null;
  /** Same manifest as PdfLayoutRequest.back_images. */
  back_images?: BackImageRef[];
  /** The ZIP's own back rules (ProjectSettings.export_reverse_fill /
   *  export_back_faces_as_reverse), same meanings as the PDF's. Servers
   *  before 0.5.0 ignore both: they always pair and always fill with the
   *  back image. */
  reverse_fill?: ReverseFill;
  back_faces_as_reverse?: boolean;
  /** Name archive entries after each card / back label instead of bare
   *  001/002 numbers (TCGPlaytest keeps a leading number for pairing). */
  use_card_names?: boolean;
}

/** The export job routes reuse the PDF job shapes — same registry
 *  server-side, same poll loop client-side. */
export type ExportZipJobStarted = PdfJobStarted;
export type ExportZipJobStatus = PdfJobStatus;

/** Mirrors ExportZipPreviewOut. */
export interface ExportZipPreview {
  /** Default-format FRONT/ file count: unique faces, quantities NOT
   *  expanded. */
  fronts: number;
  /** TCGPlaytest FRONT/ (== BACK/) file count: one pair per physical
   *  copy, quantities expanded. */
  paired_fronts: number;
  // Same meanings as PdfPreview.missing / missing_at_dpi / from_originals.
  missing: string[];
  missing_at_dpi: string[];
  from_originals?: string[];
  /** TCGPlaytest backs that would be the Selected Back rather than the
   *  card's own Back Face. */
  reverses_needing_back_image: number;
  /** TCGPlaytest backs shipped as a plain white card — a card's own
   *  "blank", or a single-faced card under "Leave blank". The vendor needs
   *  a file for every back, and white is what "nothing" prints as. Absent
   *  from servers before 0.5.0. */
  blank_backs?: number;
}

// --- The Back Library ------------------------------------------------------

/** One uploaded Back Image. Mirrors back_images::BackImage (Rust). The
 *  library is client-side and app-global; a project points at one by id. */
export interface BackImage {
  id: number;
  content_hash: string;
  label: string;
  original_filename: string;
  /** The user's declaration that the file already carries bleed, and how
   *  much (mm per side). The amount is sent with every PDF/export request
   *  so the server can trim the file's bleed to the sheet's; it is kept
   *  while the box is unticked so re-ticking restores it. */
  includes_bleed: boolean;
  bleed_mm: number;
  width: number;
  height: number;
  created_at: string;
  /** Effective print DPI at card size. Warned about below ~300, never
   *  blocked — plenty of people knowingly print a flat logo at low DPI. */
  source_dpi: number;
  /** Where the back came from when picked on MPC Fill; null for uploads. */
  mpc: MpcProvenance | null;
}

/** Mirrors mpc_art::MpcProvenance (Rust): the Google Drive file an MPC
 *  Fill pick came from, its uploader, and MPC Fill's name for it. */
export interface MpcProvenance {
  drive_id: string;
  source: string;
  name: string;
}

/** Mirrors back_images::BackImageUsage (Rust). */
export interface BackImageUsage {
  projects: number;
  cards: number;
  cards_in_project: number;
}

/** What the connected generation server holds for one Back Image — just
 *  the bytes; Back Images are never upscaled. Mirrors BackImageOut. */
export interface BackImageServerStatus {
  content_hash: string;
  present: boolean;
  source_dpi: number | null;
  /** Below what a decent printer resolves at card size. Since there is no
   *  upscaling, this warning is the only quality signal there is. */
  low_resolution: boolean;
}

export interface BackSyncResult {
  content_hash: string;
  uploaded: boolean;
  /** The server downloaded it from Google Drive itself (an MPC Fill back). */
  fetched: boolean;
}

// --- The Custom Image library ----------------------------------------------

/** One uploaded card front. Mirrors custom_images::CustomImage (Rust).
 *  Same client-owned, app-global, content-addressed shape as BackImage —
 *  the difference is that these become cards in a project. */
export interface CustomImage {
  id: number;
  content_hash: string;
  /** The card's name. Defaults to the filename stem; editable. */
  label: string;
  original_filename: string;
  /** The user's declaration that the file already carries bleed, and how
   *  much (mm per side; 3.175 is MakePlayingCards'). Rust sends the
   *  effective amount to the server on sync, which crops and upscales to
   *  that box; the renderer trims it to the sheet's bleed. `bleed_mm` is
   *  kept while the box is unticked so re-ticking restores it. */
  includes_bleed: boolean;
  bleed_mm: number;
  width: number;
  height: number;
  created_at: string;
  /** Effective print DPI at card size (bleed-aware: a bled file spans
   *  more than 88 mm). Warned about below ~300, never blocked — and
   *  unlike a Back Image, upscaling is a real remedy. */
  source_dpi: number;
  /** Where the image came from when picked on MPC Fill; null for uploads. */
  mpc: MpcProvenance | null;
}

export interface CustomSyncResult {
  content_hash: string;
  uploaded: boolean;
  /** The server downloaded it from Google Drive itself (an MPC Fill image). */
  fetched: boolean;
}

// --- MPC Fill (api/routers/mpcfill.py) ----------------------------------------

export type MpcCardType = "CARD" | "TOKEN" | "CARDBACK";

/** One piece of MPC Fill art. Mirrors MpcCardOut. Its images come from
 *  the generation server (mpcThumbUrl / mpcImport), never from MPC Fill. */
export interface MpcCard {
  drive_id: string;
  name: string;
  card_type: string;
  extension: string;
  dpi: number;
  size_bytes: number;
  language: string;
  source_name: string;
  date_created: string;
  tags: string[];
}

/** Mirrors MpcSearchOut: every matching id (best first), the first page
 *  of them hydrated; mpcCards hydrates the rest. */
export interface MpcSearchResult {
  query: string;
  card_type: MpcCardType;
  ids: string[];
  cards: MpcCard[];
  /** Everyone with art for this search (before the uploader filter), with
   *  how many each, most first. Absent from older servers. */
  uploaders?: { name: string; count: number }[];
}

/** Mirrors MpcBestOut: MPC Fill's top match for each face of each card
 *  (null where there is none). */
export interface MpcBestResult {
  results: { scryfall_id: string; total_faces: number; faces: (MpcCard | null)[] }[];
}

export interface MpcSearchParams {
  q?: string;
  type?: MpcCardType;
  scryfall_id?: string;
  face?: number;
  /** A Scryfall or MPC Fill language code; omitted means any language. */
  lang?: string | null;
  fuzzy?: boolean;
  nsfw?: boolean;
  min_dpi?: number;
  /** One uploader's art only (MpcSearchResult.uploaders names them). */
  source?: string;
}
