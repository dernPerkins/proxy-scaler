// The DPI values the app offers, shared by the Decklist tab (which picks
// what to *generate*) and the PDF tab (which picks which already-generated
// variant to *print*). Kept in one place so the two lists can't drift.
export const DPI_OPTIONS = [600, 800, 1200];
export const MIN_CUSTOM_DPI = 300;
export const MAX_CUSTOM_DPI = 2400;

// Export DPI is a print-density choice, not a variant selector, so it
// carries 300 too — printing straight from the ~300 DPI Scryfall
// originals is a supported path (see ORIGINAL_MODEL below), and any
// source gets resized to this density at render time regardless.
export const EXPORT_DPI_OPTIONS = [300, 600, 800, 1200];
export const POWER_USER_EXPORT_DPI_OPTIONS = [300, 600, 800, 1200, 1600, 2400];

// Sentinel variant for a download-only Scryfall original (no upscale) —
// mirrors ORIGINAL_MODEL/ORIGINAL_DPI in proxy_scaler/dpi.py. Never a
// pickable upscale model (the /api/models list can't contain it).
export const ORIGINAL_MODEL = "original";
export const ORIGINAL_DPI = 300;

// Sentinel variant for a Custom Image's uploaded file registered as
// printable at its measured native DPI — mirrors CUSTOM_SOURCE_MODEL in
// proxy_scaler/dpi.py. Every custom card has this variant; it gets
// upscaled variants on top only when the project's custom_upscale
// setting asks for them.
export const CUSTOM_SOURCE_MODEL = "custom_source";

// The project_tag the server files Customs/Backs-tab upscales under —
// mirrors LIBRARY_TAG in proxy_scaler/dpi.py. Only ever compared against
// task rows on the Tasks tab; the library tabs read status by identity.
export const LIBRARY_TAG = "library";

// Acronyms for compact spots (deck-list status badges, thumbnail labels)
// where the full model names wrap; raw enum values stay in API calls,
// filenames, and the Tasks table. Unknown models fall back to their raw
// id so a new backend model never renders blank.
export const MODEL_DISPLAY_NAMES: Record<string, string> = {
  realesrgan_anime_fast: "REAF",
  illustrationjanai: "IJ",
  ultrasharp_v2: "USV2",
  ultrasharp_v2_lite: "USV2 Lite",
  // Vulkan (ncnn) models: the torch twin's acronym plus -VK.
  realesrgan_anime_fast_vk: "REAF-VK",
  animesharp_vk: "AS-VK",
  illustrationjanai_esrgan_vk: "IJE-VK",
  [ORIGINAL_MODEL]: "Original",
  [CUSTOM_SOURCE_MODEL]: "Source",
};

// Badge text served by the server (GET /api/models short_label) wins over
// the table above: it can differ by OS — the ONNX models read "USV2-VK" on
// Linux but "USV2-DX" on Windows, where they run on Direct3D 12. Filled by
// registerShortLabels() whenever the models query resolves.
const SERVER_SHORT_LABELS = new Map<string, string>();

export function registerShortLabels(models: { value: string; short_label?: string }[]): void {
  for (const m of models) {
    if (m.short_label) SERVER_SHORT_LABELS.set(m.value, m.short_label);
  }
}

export function modelDisplayName(model: string): string {
  return SERVER_SHORT_LABELS.get(model) ?? MODEL_DISPLAY_NAMES[model] ?? model;
}

// The generation-directory names every client request carries. Relative
// on purpose — the server resolves them against its own cwd, and a path
// valid on one machine means nothing against a Remote host (see
// ARCHITECTURE.md). misc.py's /api/paths mirrors them and reports where
// they actually land.
//
// Lives here rather than in DecklistPage.tsx now that the Backs tab needs
// weights_dir too, for the same reason DPI_OPTIONS is here: two copies of
// the same list are two lists that eventually disagree.
export const DEFAULT_GEN_PATHS = {
  output_dir: "output",
  cache_dir: "imgcache",
  weights_dir: "weights",
};
