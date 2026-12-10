import { useSyncExternalStore } from "react";
import type { Device } from "./api/types";
import { logToApp } from "./debugLog";

// Mutable: in a plain browser tab (no Tauri) this stays the dev default
// below. Inside Tauri, ConnectGate overwrites it once via setApiBaseUrl
// after resolving Local (the sidecar's own reported URL) or Remote (the
// user-entered host) — every api/generation.ts request reads the current
// value via getApiBaseUrl(), not a frozen import-time constant.
let apiBaseUrl: string =
  (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? "http://127.0.0.1:13207";

export function getApiBaseUrl(): string {
  return apiBaseUrl;
}

export function setApiBaseUrl(url: string): void {
  apiBaseUrl = url;
}

// Set once by ConnectGate alongside setApiBaseUrl, right after Local/Remote
// is resolved. Used as a fallback signal for the default upscale model
// (see ProjectContext.tsx::recommendedDefaultModel()) when the actual
// device probe below hasn't answered yet — local runs on-device, so
// a fast/light model is assumed the safer default; remote is assumed to
// have real GPU headroom. Both are just guesses; the probed device is the real
// answer once it arrives.
let connectionMode: "local" | "remote" | null = null;

export function getConnectionMode(): "local" | "remote" | null {
  return connectionMode;
}

export function setConnectionMode(mode: "local" | "remote"): void {
  connectionMode = mode;
}

// Set by connection.tsx's fire-and-forget /api/device probe, fired once
// per successful connect()/switchTo() — so this always reflects whichever
// server is currently active, re-probed fresh on every Local<->Remote
// switch. null means "not known yet" (probe still in flight, or this
// connection never triggered one, e.g. before the first connect
// completes) — callers should treat null as "fall back to the
// connectionMode-based guess above," never as "assume CPU."
//
// Holds the whole Device response, not just a gpu-yes/no boolean, because
// `kind` alone can't tell Apple's MPS apart from CUDA — both report "gpu"
// — and they want different default models. See
// ProjectContext.tsx::recommendedDefaultModel().
let probedDevice: Device | null = null;

export function getProbedDevice(): Device | null {
  return probedDevice;
}

// Subscribers exist because this answer arrives *late* and something has
// to react when it does. /api/device pays torch's cold-import cost on its
// first call — measured at tens of seconds on a CUDA box, long after the
// server reports healthy (~1s) and the UI is already interactive. Anything
// that read this once, at mount, therefore only ever saw the null
// fallback. See ProjectContext.tsx::recommendedDefaultModel.
type DeviceListener = (device: Device | null) => void;
const deviceListeners = new Set<DeviceListener>();

export function subscribeProbedDevice(listener: DeviceListener): () => void {
  deviceListeners.add(listener);
  return () => {
    deviceListeners.delete(listener);
  };
}

export function setProbedDevice(device: Device): void {
  probedDevice = device;
  for (const listener of deviceListeners) listener(probedDevice);
}

// Called at the start of every applyTarget() — connection.tsx's probe is
// fire-and-forget, so without this a *new* connection's "not known yet"
// window would silently show the *previous* server's answer instead
// (e.g. Local's "no GPU" bleeding into the first moment of a freshly
// connected Remote box, until its own probe — which pays torch's full
// cold-import cost on its first call, a real multi-second wait — gets
// around to overwriting it). Resetting to null here means that gap
// always falls back to the honest mode-based guess instead of a stale,
// wrong-server answer.
export function clearProbedDevice(): void {
  probedDevice = null;
  for (const listener of deviceListeners) listener(probedDevice);
}

// Set by connection.tsx's fire-and-forget /api/version probe, cleared at
// the start of every applyTarget() for the same stale-answer reason as
// clearProbedDevice above. null means "not known" — the probe hasn't
// answered yet, or the server predates the /api/version endpoint (its
// 404 is swallowed) — and null must never trigger the drift warning:
// "unknown" is not "mismatched". VersionMismatchToast is the consumer.
let serverVersion: string | null = null;
let versionListeners: Array<() => void> = [];

function notifyServerVersion(): void {
  for (const listener of versionListeners) listener();
}

export function getServerVersion(): string | null {
  return serverVersion;
}

export function setServerVersion(version: string): void {
  serverVersion = version;
  notifyServerVersion();
}

export function clearServerVersion(): void {
  serverVersion = null;
  notifyServerVersion();
}

export function subscribeServerVersion(callback: () => void): () => void {
  versionListeners.push(callback);
  return () => {
    versionListeners = versionListeners.filter((l) => l !== callback);
  };
}

export function useServerVersion(): string | null {
  return useSyncExternalStore(subscribeServerVersion, getServerVersion);
}

// --- The back-printing version floor ---------------------------------------
//
// Back printing replaced PdfLayoutIn's `show_cut_lines` with four required
// hide flags. An OLD client talking to a NEW server fails loudly on its
// own: the flags are required, so the request 422s.
//
// This direction cannot fail loudly by itself. Pydantic ignores unknown
// fields, so a NEW client's flags sent to an OLD server are dropped
// without a word and that server renders with its own `show_cut_lines`
// default — guides on every page, no error, no clue. The only place the
// break is detectable is here, before the request goes out.
//
// Unlike VersionMismatchToast (a dismissible caution about drift in
// general), this is a hard block on one operation, because its failure
// mode is a wrong PDF rather than a confusing one.
//
// 0.2.0 is the release that shipped back printing. packaging/set-version.py
// deliberately does NOT rewrite this constant, and it must not start
// tracking the current version: it names one specific historical release
// forever, and bumping it in lockstep would block every server that is
// merely a release behind rather than actually too old.
export const BACK_PRINTING_MIN_SERVER_VERSION = "0.2.0";

// --- The ZIP-export version floor ------------------------------------------
//
// /api/export/* endpoints don't exist on older servers. Unlike the
// back-printing floor above this failure mode is loud (a 404, not a
// silently wrong file), so the gate is UX polish: a clear "server too
// old" message instead of a bare "Not Found" from a button that looks
// like it should work.
//
// Names the first release that ships ZIP export — the same 0.2.0 as back
// printing, since both land in that still-unreleased version. Like the
// constant above, packaging/set-version.py must never rewrite it — it is
// one specific historical release forever.
export const EXPORT_ZIP_MIN_SERVER_VERSION = "0.2.0";

// --- The originals-override version floor -----------------------------------
//
// PdfLayoutIn/ExportZipIn.use_originals doesn't exist on older servers,
// and its failure mode is the silent kind (Pydantic drops unknown
// fields): the server would render with the preferred model/DPI settings
// while the checkbox claims originals — a wrong PDF, like the
// back-printing floor above. Same 0.2.0 as its neighbours since all
// three land in that still-unreleased version; packaging/set-version.py
// must never rewrite it.
export const ORIGINALS_MIN_SERVER_VERSION = "0.2.0";

// Custom Images need /api/customs (to sync the bytes) and a server whose
// database can identify a task by content hash instead of a scryfall_id
// (db migration 008). An older server has neither, and the failure is the
// bad kind: POSTing the bytes 404s, and the generate request that follows
// would be a decklist entry with a custom_hash the server silently drops
// — leaving an entry with no printing, which resolves to nothing or, worse,
// to whatever real card shares its filename. Gated rather than attempted.
//
// 0.3.0 because that is the release this feature ships in, the same rule
// its neighbours above followed. It was developed under the 0.2.2 working
// version, but 0.2.2 was renamed 0.3.0 before it was ever cut, so no
// released server reports 0.2.2. (Not 0.2.1: that shipped on 2026-09-01
// without customs support, and a released server passing the floor is
// exactly the silent-drop failure described above — a real 0.2.1 server
// box produced it.) packaging/set-version.py must never rewrite it — a
// floor that tracks the current version is not a floor.
export const CUSTOM_IMAGES_MIN_SERVER_VERSION = "0.3.0";

// Electronic-cutter registration marks need PdfLayoutIn's cutter fields
// and /api/pdf/cut-file. Against an older server the failure is the
// silent kind again: Pydantic drops the unknown fields and the sheet
// comes back with no marks and its page guides running through the
// corners the cutter scans, while the preview claimed otherwise. So the
// controls are disabled and a stored cutter is not sent. 0.3.0 because
// that is the release it ships in (same still-uncut version as customs);
// packaging/set-version.py must never rewrite it.
export const CUTTER_MARKS_MIN_SERVER_VERSION = "0.3.0";

// Export output options (PNG/JPG, bleed) need ExportZipIn's image_format /
// with_bleed / bleed_mm fields and the /api/export/zip/jobs routes. The
// failure mode against an older server is the silent kind: Pydantic drops
// the unknown fields and the archive comes back as unbled PNGs while the
// controls claim otherwise — the exact "cards blown up at MPC" outcome
// the option exists to fix. So the controls are disabled and inert, and
// the export falls back to the synchronous route. 0.3.1 because that is
// the release it ships in; packaging/set-version.py must never rewrite
// it.
export const EXPORT_OPTIONS_MIN_SERVER_VERSION = "0.3.1";

// A Custom Image declared to include bleed is uploaded with
// ?bleed_mm= and the server crops it to the bled box; a server without
// that query parameter ignores it and crops the file to plain card
// aspect, so the print would be a shrunken card with its own bleed baked
// in — the silent kind of failure. Rust also refuses to sync such an
// image to a server whose status carries no bleed_mm, but the version
// floor gives the clear message first. 0.3.3 because that is the release
// it ships in; packaging/set-version.py must never rewrite it.
export const CUSTOM_BLEED_MIN_SERVER_VERSION = "0.3.3";

// Upscaling Custom Images needs GenerateIn's custom_upscale field. An
// older server drops it (Pydantic ignores unknown fields) and registers
// the customs at their uploaded resolution only — silently, while the
// control claims they'll be upscaled. So the control is disabled below
// this version and "off" is sent. 0.4.0 because that is the release it
// ships in (it was 0.3.5 while in development, but 0.3.5 was renamed
// 0.4.0 before it was ever cut); packaging/set-version.py must never
// rewrite it.
export const CUSTOM_UPSCALE_MIN_SERVER_VERSION = "0.4.0";

// Upscaling from the Customs/Backs tabs needs /api/library/*. Against an
// older server the failure is loud (a 404), so this is UX polish: the
// Upscale button is disabled with a clear message instead of failing.
// Same release as the setting above; packaging/set-version.py must never
// rewrite it.
export const LIBRARY_UPSCALE_MIN_SERVER_VERSION = "0.4.0";

// The change-printing grid's images come from /api/cards/{id}/thumb (tiles)
// and /api/cards/{id}/original (the full-size preview). An older server
// 404s every one, so below this the grid renders text-only tiles, the
// preview shows no image, and neither is ever requested. The release both
// endpoints ship in; packaging/set-version.py must never rewrite it.
export const PRINTING_IMAGES_MIN_SERVER_VERSION = "0.5.0";

// Set symbols come from /api/sets/{code}/icon, and their rarity colors
// from CardVariant.rarity and /api/cards/rarities. Below this every icon
// URL 404s, so no symbol is rendered or requested. The release these ship
// in; packaging/set-version.py must never rewrite it.
export const SET_ICONS_MIN_SERVER_VERSION = "0.5.0";

// Per-card backs: DeckEntryIn.back_mode/back_hash and the back_images
// manifest on PDF/ZIP requests. Below this the server ignores both and
// prints the universal back on every Reverse, so the PDF/ZIP tabs warn
// when any card has chosen its own. The release these ship in;
// packaging/set-version.py must never rewrite it.
export const PER_CARD_BACKS_MIN_SERVER_VERSION = "0.5.0";

// Guide styling: PdfLayoutIn's page_guide_width_pt, per-kind colors and
// line styles, and rounded Card Guides. Below this the server silently
// drops the fields and prints the default guides, so the Guides section
// disables those controls and leaves them out of the request. The release
// these ship in; packaging/set-version.py must never rewrite it.
export const GUIDE_STYLES_MIN_SERVER_VERSION = "0.5.0";

// MPC Fill art: /api/mpcfill/* (search, previews, import), the /fetch
// sync routes, and DeckEntryIn.face_overrides (MPC art on one face of a
// Scryfall card). Below this the MPC Fill buttons are disabled, and a
// project using face art is blocked from Generate/PDF/ZIP — an older
// server silently drops face_overrides and would print the Scryfall art.
// The release these ship in; packaging/set-version.py must never rewrite it.
export const MPC_FILL_MIN_SERVER_VERSION = "0.5.0";

// Back Cards (docs/adr/0011): DeckEntryIn.back_mode "card" + back_card.
// A server older than per-card backs drops both and prints the universal
// back; one that has per-card backs but not this rejects the request.
// The release these ship in; a 0.5.0 server rejects the request loudly
// (its back_mode is a closed Literal). packaging/set-version.py must
// never rewrite it.
export const BACK_CARD_MIN_SERVER_VERSION = "0.6.0";

// Card Guide offset: PdfLayoutIn.card_guide_offset_mm. Below this the
// server silently drops the field and prints the guides on the trim line,
// so the Guides section disables the Offset control and leaves it out of
// the request. The release this ships in; packaging/set-version.py must
// never rewrite it.
export const CARD_GUIDE_OFFSET_MIN_SERVER_VERSION = "0.6.1";

function parseVersion(version: string): number[] | null {
  const parts = version.trim().split(".");
  if (parts.length === 0 || parts.length > 4) return null;
  const numbers = parts.map((p) => Number.parseInt(p, 10));
  return numbers.some((n) => Number.isNaN(n)) ? null : numbers;
}

/** Negative if a < b, 0 if equal, positive if a > b. */
export function compareVersions(a: string, b: string): number | null {
  const left = parseVersion(a);
  const right = parseVersion(b);
  if (left == null || right == null) return null;
  for (let i = 0; i < Math.max(left.length, right.length); i++) {
    const diff = (left[i] ?? 0) - (right[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

/**
 * Is the connected server too old to be sent a back-printing render?
 *
 * A null server version means the server predates `/api/version` entirely
 * (connection.tsx swallows that 404) — which puts it far below this floor,
 * so it counts as too old rather than as unknown. An unparseable version
 * is treated as fine: refusing to print because a version string had an
 * unexpected shape would be worse than the drift it's guarding against.
 */
export function serverSupportsBackPrinting(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, BACK_PRINTING_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server have the /api/export endpoints? Same
 *  null/unparseable semantics as serverSupportsBackPrinting. */
export function serverSupportsZipExport(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, EXPORT_ZIP_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server understand use_originals (and the download
 *  routes)? Same null/unparseable semantics as
 *  serverSupportsBackPrinting. */
export function serverSupportsOriginals(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, ORIGINALS_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server understand the guide styling fields? Same
 *  null/unparseable semantics as serverSupportsBackPrinting. */
export function serverSupportsGuideStyles(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, GUIDE_STYLES_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server understand card_guide_offset_mm? Same
 *  null/unparseable semantics as serverSupportsBackPrinting. */
export function serverSupportsCardGuideOffset(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, CARD_GUIDE_OFFSET_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server have /api/cards/{id}/thumb and /original?
 *  Same null/unparseable semantics as serverSupportsBackPrinting. */
export function serverSupportsPrintingImages(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, PRINTING_IMAGES_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server have /api/sets/{code}/icon and rarities?
 *  Same null/unparseable semantics as serverSupportsBackPrinting. */
export function serverSupportsSetIcons(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, SET_ICONS_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server have /api/customs and hash-identified
 *  generation? Same null/unparseable semantics as
 *  serverSupportsBackPrinting.
 *
 *  Note this gates *generating and exporting* custom cards, not adding
 *  them: adding is purely local, and deliberately keeps working against
 *  an old server (or none at all). */
export function serverSupportsCustomImages(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, CUSTOM_IMAGES_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server honour a Custom Image's declared bleed
 *  (POST /api/customs/{hash}?bleed_mm=)? Same null/unparseable semantics
 *  as serverSupportsBackPrinting. Only matters when some custom card in
 *  play is flagged; unflagged images keep working against older servers. */
export function serverSupportsCustomBleed(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, CUSTOM_BLEED_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server understand GenerateIn.custom_upscale? Same
 *  null/unparseable semantics as serverSupportsBackPrinting. */
export function serverSupportsCustomUpscale(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, CUSTOM_UPSCALE_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server honour per-card back choices? Same
 *  null/unparseable semantics as serverSupportsBackPrinting. */
export function serverSupportsPerCardBacks(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, PER_CARD_BACKS_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server print Back Cards? Same null/unparseable
 *  semantics as serverSupportsBackPrinting. */
export function serverSupportsBackCards(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, BACK_CARD_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server have the MPC Fill routes and understand
 *  face_overrides? Same null/unparseable semantics as
 *  serverSupportsBackPrinting. */
export function serverSupportsMpcFill(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, MPC_FILL_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server have the /api/library routes? Same
 *  null/unparseable semantics as serverSupportsBackPrinting. */
export function serverSupportsLibraryUpscale(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, LIBRARY_UPSCALE_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server draw cutter registration marks and serve
 *  /api/pdf/cut-file? Same null/unparseable semantics as
 *  serverSupportsBackPrinting. */
export function serverSupportsCutterMarks(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, CUTTER_MARKS_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

/** Does the connected server understand the export output options (image
 *  format, bleed) and serve the export job routes? Same null/unparseable
 *  semantics as serverSupportsBackPrinting. */
export function serverSupportsExportOptions(serverVersion: string | null): boolean {
  if (serverVersion == null) return false;
  const comparison = compareVersions(serverVersion, EXPORT_OPTIONS_MIN_SERVER_VERSION);
  return comparison == null || comparison >= 0;
}

// Server-readiness gate. Local mode's sidecar can take real time to
// start (cold model-loading, disk I/O) — rather than block the whole UI
// behind a "Connecting…" screen, ConnectGate renders the app immediately
// and drives this gate through "starting" -> "ready"/"error". api/generation.ts
// awaits waitForServerReady() before every real request, so in-flight
// queries just wait in place (staying in their normal loading state)
// instead of firing doomed fetches against a server that isn't up yet.
// Remote mode never touches this — its reachability check already
// resolves synchronously before the app renders, so the gate stays at
// its default "ready" state for that path.
export type ServerReadiness =
  | { status: "ready" }
  | { status: "starting" }
  | { status: "error"; message: string };

let readiness: ServerReadiness = { status: "ready" };
let readyPromise: Promise<void> = Promise.resolve();
let readyResolve: (() => void) | null = null;
let readyReject: ((err: Error) => void) | null = null;
let listeners: Array<() => void> = [];

function notify(): void {
  for (const listener of listeners) listener();
}

export function setServerStarting(): void {
  logToApp("info", "Server starting");
  readiness = { status: "starting" };
  readyPromise = new Promise((resolve, reject) => {
    readyResolve = resolve;
    readyReject = reject;
  });
  // Swallow here so a rejection with nothing yet awaiting it (e.g. the
  // server errors before any query is in flight) doesn't surface as an
  // unhandled rejection — real callers still get it via their own await,
  // since this is a separate derived chain off the same promise.
  readyPromise.catch(() => {});
  notify();
}

export function setServerReady(): void {
  logToApp("info", "Server ready");
  readiness = { status: "ready" };
  // Two halves, and the second is easy to miss. Resolving wakes whoever is
  // already parked. Replacing the promise is what stops a gate that
  // REJECTED from staying rejected forever: setServerStarting is the only
  // other place readyPromise is assigned, so after a failed local start,
  // every later "we're ready now" left the dead server's rejection in
  // place and every request on the connection that replaced it failed with
  // its error message. That is precisely the recovery route out of a failed
  // boot — give up on Local, connect to a remote server instead — which
  // must not inherit the failure it is escaping.
  readyResolve?.();
  readyResolve = null;
  readyReject = null;
  readyPromise = Promise.resolve();
  notify();
}

export function setServerError(message: string): void {
  logToApp("error", `Server failed: ${message}`);
  readiness = { status: "error", message };
  readyReject?.(new Error(message));
  notify();
}

export function getServerReadiness(): ServerReadiness {
  return readiness;
}

export function subscribeServerReadiness(callback: () => void): () => void {
  listeners.push(callback);
  return () => {
    listeners = listeners.filter((l) => l !== callback);
  };
}

export function waitForServerReady(): Promise<void> {
  return readyPromise;
}

// For components that need to render differently while starting (e.g. a
// "Starting local server…" placeholder instead of a misleading "no
// projects yet" empty state) rather than just reacting to ready/error.
export function useServerReadiness(): ServerReadiness {
  return useSyncExternalStore(subscribeServerReadiness, getServerReadiness);
}
