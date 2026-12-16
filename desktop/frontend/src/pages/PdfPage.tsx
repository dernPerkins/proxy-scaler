import { useEffect, useState } from "react";
import ConfirmDialog from "../components/ConfirmDialog";
import PrintSaveDialog, {
  type PrintSaveChoice,
} from "../components/PrintSaveDialog";
import ModelSelect from "../components/ModelSelect";
import SelectMenu from "../components/SelectMenu";
import SplitButton from "../components/SplitButton";
import PresetBar from "../components/PresetBar";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { generationApi, ApiError } from "../api/generation";
import { projectApi, type CardRow } from "../api/project";
import NumberInput from "../components/NumberInput";
import PdfPagePreview from "../components/PdfPagePreview";
import {
  EXPORT_DPI_OPTIONS,
  MAX_CUSTOM_DPI,
  MIN_CUSTOM_DPI,
  POWER_USER_EXPORT_DPI_OPTIONS,
} from "../constants";
import { useProjectDpiOptions } from "../powerUserMode";
import { useConnection } from "../connection";
import {
  BACK_PRINTING_MIN_SERVER_VERSION,
  serverSupportsBackPrinting,
  serverSupportsCardGuideOffset,
  serverSupportsCutterMarks,
  serverSupportsGuideStyles,
  serverSupportsOriginals,
  serverSupportsPageImages,
  serverSupportsPerCardBacks,
  useServerReadiness,
  useServerVersion,
} from "../config";
import { useProject } from "../context/ProjectContext";
import { useTourOnFirstView, useTourWhenPresent } from "../tutorial/tutorialStore";
import { printOrder, sortCards } from "../deckEntries";
import { useDeckImageActions } from "../deckImageActions";
import { backImageRef, referencedBackIds, summarizeCardBacks, useBackImagesSync, useBackLibrary } from "../cardBacks";
import CardBackSummaryNote from "../components/CardBackSummaryNote";
import SortSelect from "../components/SortSelect";
import { hasCustomCards, registerCustomCards, waitForTasks } from "../syncCustoms";
import { UploadCanceled } from "../uploadProgress";
import {
  DownloadCanceled,
  runDownload,
  joinPath,
  runFolderDownload,
  setDownloadCancel,
  setDownloadPhase,
} from "../download";
import { OriginalsFallbackNote } from "../components/OriginalsFallbackNote";
import {
  cutFileFilename,
  cutFileIsPerSheet,
  defaultPdfBasename,
  pdfFilename,
} from "../pdfFilename";
import { zipFilename } from "../zipFilename";
import type {
  Cutter,
  FlipEdge,
  InsetUnit,
  PageImageFormat,
  PageImagesJobRequest,
  PageOrder,
  PdfLayoutRequest,
  ReverseFill,
} from "../api/types";
import { toast } from "../toasts";
import { isTauri } from "../tauri";
import SidebarColumn from "../components/SidebarColumn";
import GuidesSection, { ALPHA_CUT_FILE_NOTE } from "../components/GuidesSection";
import { MM_PER_IN } from "../units";

// Render progress ticks about once a second per card image, so a
// sub-second poll keeps the bar responsive without hammering the server.
const POLL_INTERVAL_MS = 400;

// Orientation lives in the preset name rather than in a control of its
// own. It is only ever "which of these two numbers is bigger", and the
// two numbers are already editable below — a separate toggle would be a
// second control writing the same pair of fields. Both orientations are
// offered because paper grain makes a sheet noticeably more rigid one way
// than the other, and which way depends on the stock.
//
// A preset carries its grid too: picking a paper is really "set me up for
// this paper", and the grid that fits a portrait sheet does not fit the
// landscape one. 3×3 needs 195×270mm (fits both portrait presets, with
// Letter the tightest at 9.4mm of vertical slack); 4×2 needs 260×180mm
// and is the most cards that fit either landscape sheet. A3 takes 4×4
// portrait (260×360mm) and 6×3 landscape (390×270mm). Note the landscape
// grid sits 15mm from the sides and 13.5mm from the top/bottom, inside a
// cutter's registration-mark keep-out zones (18mm at the standard inset),
// so with a cutter on it trips the conflict warning — drop a column or
// row for that. Everything stays editable afterwards, and the overflow
// warning below covers whatever the user changes them to.
const PAGE_PRESETS: Record<
  string,
  { width: number; height: number; cols: number; rows: number }
> = {
  "A4 (Portrait)": { width: 210, height: 297, cols: 3, rows: 3 },
  "A4 (Landscape)": { width: 297, height: 210, cols: 4, rows: 2 },
  "A3 (Portrait)": { width: 297, height: 420, cols: 4, rows: 4 },
  "A3 (Landscape)": { width: 420, height: 297, cols: 6, rows: 3 },
  "Letter (Portrait)": { width: 215.9, height: 279.4, cols: 3, rows: 3 },
  "Letter (Landscape)": { width: 279.4, height: 215.9, cols: 4, rows: 2 },
};

// Shown when the width/height inputs hold something no preset matches.
// Not selectable — it describes the current state rather than being a
// thing you can choose.
const CUSTOM_PAGE_SIZE = "Custom";

/** Which preset the current dimensions correspond to, or CUSTOM_PAGE_SIZE.
 *
 *  The select used to be uncontrolled with a hardcoded default, so it read
 *  "A4" whatever the project actually held. Harmless with two presets and
 *  actively wrong now that the label claims an orientation: a box reading
 *  "A4 (Portrait)" above a landscape page is worse than no label at all.
 *
 *  Matched on the page size only, never the grid: a preset also sets
 *  cols/rows, but changing those afterwards is normal and shouldn't make
 *  the paper you picked read as "Custom".
 *
 *  Compared with a tolerance because these round-trip through the number
 *  inputs and a float stored as 279.40000000000003 is still Letter. */
function matchPagePreset(width: number, height: number): string {
  const match = Object.entries(PAGE_PRESETS).find(
    ([, size]) => Math.abs(size.width - width) < 0.05 && Math.abs(size.height - height) < 0.05,
  );
  return match ? match[0] : CUSTOM_PAGE_SIZE;
}

type LayoutSettings = Omit<PdfLayoutRequest, "project_tag" | "entries" | "project_name">;

// What Generate makes. The PDF is the button itself; the rest are its ▾:
// the same pages as one image each, saved into a folder the user picks or
// as a single ZIP.
type PrintOutput = "pdf" | "jpg" | "jpg-zip" | "png" | "png-zip";

// The progress modal's closing view for every Generate option: it stays
// up until dismissed, so a finished job is seen (see DownloadCompletion).
const GENERATION_COMPLETE = "Generation Complete";

const IMAGE_OUTPUTS: { key: Exclude<PrintOutput, "pdf">; label: string }[] = [
  { key: "jpg", label: "Generate JPGs" },
  { key: "jpg-zip", label: "Generate JPGs in ZIP" },
  { key: "png", label: "Generate PNGs" },
  { key: "png-zip", label: "Generate PNGs in ZIP" },
];

function imageOutput(output: Exclude<PrintOutput, "pdf">): {
  format: PageImageFormat;
  archive: boolean;
} {
  return { format: output.startsWith("png") ? "png" : "jpg", archive: output.endsWith("-zip") };
}

// --- Electronic cutter -------------------------------------------------------
//
// The registration-mark inset is stored in mm whatever the display unit.
// Silhouette Studio shows inches by default, so the two presets read as
// the numbers users see there: "Standard" is Studio's 0.394 in minimum,
// and the Auto Sheet Feeder needs 0.625 in of clearance for its rollers.
// The slider's 5mm floor is below Studio's own minimum on purpose — a
// few users run marks closer than Studio nominally allows — and the
// hint says what the normal values are.
const INSET_MIN_MM = 5;
const INSET_MAX_MM = 40;
const STANDARD_INSET_MM = 10;
const ASF_INSET_MM = 15.875;

/** Which feed preset the current inset corresponds to, or null. Same
 *  tolerance idea as matchPagePreset: a slider value round-trips through
 *  floats and 15.875000000000002 is still the Auto Sheet Feeder. */
function matchFeedPreset(insetMm: number): "standard" | "asf" | null {
  if (Math.abs(insetMm - STANDARD_INSET_MM) < 0.05) return "standard";
  if (Math.abs(insetMm - ASF_INSET_MM) < 0.05) return "asf";
  return null;
}

function insetToDisplay(mm: number, unit: InsetUnit): number {
  return unit === "in" ? Number((mm / MM_PER_IN).toFixed(3)) : Number(mm.toFixed(2));
}

function insetFromDisplay(value: number, unit: InsetUnit): number {
  const mm = unit === "in" ? value * MM_PER_IN : value;
  // Rounded so the stored value stays clean after a slider drag or a
  // unit conversion — matchFeedPreset and the readout both rely on it.
  return Math.max(INSET_MIN_MM, Number(mm.toFixed(3)));
}

export default function PdfPage() {
  const { projectId, projectTag, projectName, cards, placements, settings, setSettings } = useProject();
  const readiness = useServerReadiness();
  const connection = useConnection();
  // See DecklistPage's identical check — generation-server unreachability
  // used to leave this page's preview/download just silently failing with
  // no feedback.
  const serverUnavailable =
    connection.mode === "remote" ? !connection.remoteHealthy : readiness.status !== "ready";
  const layoutWantsBacks = settings.back_printing;
  // The one drift direction the server cannot reject for itself: an old
  // server ignores the guide flags silently and renders with its own
  // defaults, so this has to be caught before the request goes out. A hard
  // block on rendering, not a dismissible toast — the failure mode is a
  // wrong PDF, not a confusing one. See config.ts.
  const serverVersion = useServerVersion();
  const serverTooOld = !serverUnavailable && !serverSupportsBackPrinting(serverVersion);
  // Older servers silently drop use_originals (Pydantic ignores unknown
  // fields) and would render with the preferred settings while the
  // checkbox claims originals — so the checkbox is disabled against them,
  // and a stored true is not sent.
  const originalsSupported = serverSupportsOriginals(serverVersion);
  const useOriginals = settings.use_originals && originalsSupported;
  const {
    powerUser,
    preferredDpiOptions,
    customProjectDpis,
  } = useProjectDpiOptions({
    projectTag,
    serverUnavailable,
    dpiTargets: settings.dpi_targets,
    preferredDpi: settings.preferred_dpi,
  });
  const [customExportDpiInput, setCustomExportDpiInput] = useState("");
  const [customExportDpiError, setCustomExportDpiError] = useState<string | null>(null);

  function applyCustomExportDpi() {
    const parsed = Number(customExportDpiInput.trim());
    if (!Number.isInteger(parsed) || parsed < MIN_CUSTOM_DPI || parsed > MAX_CUSTOM_DPI) {
      setCustomExportDpiError(
        `Enter a whole number between ${MIN_CUSTOM_DPI} and ${MAX_CUSTOM_DPI}.`,
      );
      return;
    }
    setCustomExportDpiError(null);
    updateLayout("export_dpi", parsed);
    setCustomExportDpiInput("");
  }
  // Same silent-drop failure for the cutter fields: an old server would
  // render a sheet with no marks (and page guides through the corners the
  // cutter scans) while the preview claimed otherwise. The controls are
  // disabled against it, and a stored cutter is sent as "none".
  const cutterSupported = serverSupportsCutterMarks(serverVersion);
  // Below this the server drops the styling fields and prints the default
  // guides, so they are left out of the request and their controls off.
  const guideStylesSupported = serverSupportsGuideStyles(serverVersion);
  // Same for the Card Guide offset: an older server prints the guides on
  // the trim line whatever is sent.
  const guideOffsetSupported = serverSupportsCardGuideOffset(serverVersion);
  // An older server has no page-image route at all, so Generate offers the
  // PDF alone against it.
  const pageImagesSupported = serverSupportsPageImages(serverVersion);
  const cutter: Cutter = cutterSupported ? settings.cutter : "none";
  const cutterOn = cutter !== "none";

  // The inset's display unit is an app-wide preference (the stored value
  // is always mm), persisted in the client's app_settings store the same
  // way PrintingPicker's "Show Digital" is.
  const insetUnitQuery = useQuery({
    queryKey: ["cutter-inset-unit"],
    queryFn: () => projectApi.getCutterInsetUnit(),
    staleTime: Infinity,
  });
  const insetUnit: InsetUnit = insetUnitQuery.data ?? "in";
  const setInsetUnit = useMutation({
    mutationFn: (unit: InsetUnit) => projectApi.setCutterInsetUnit(unit),
    onSuccess: (_data, unit) => queryClient.setQueryData(["cutter-inset-unit"], unit),
  });
  // The project's Selected Back, resolved out of the app-global library.
  // Library reads are local invokes — they work with no server reachable,
  // which is the whole point of the client owning it (docs/adr/0003).
  const backLibraryQuery = useBackLibrary();
  const selectedBack =
    settings.back_image_id != null
      ? backLibraryQuery.data?.find((b) => b.id === settings.back_image_id)
      : undefined;
  // Every back this print can land on: the Selected Back plus each card's
  // own (CardRow.back_mode). All of them are synced to the CONNECTED
  // server before anything asks it to render — see cardBacks.ts. Only
  // gated while a back is actually needed: back printing off has nothing
  // to wait for.
  const referencedBacks = referencedBackIds(cards, settings)
    .map((id) => backLibraryQuery.data?.find((b) => b.id === id))
    .filter((b): b is NonNullable<typeof b> => b != null);
  const backSync = useBackImagesSync(
    referencedBacks.map((b) => b.id),
    layoutWantsBacks && !serverUnavailable,
  );
  const backReady = backSync.ready;
  const cardBacks = summarizeCardBacks(cards, backLibraryQuery.data);
  const perCardBacksSupported = serverSupportsPerCardBacks(serverVersion);

  // Which side of page 1 the visual preview shows. Local state, not a
  // persisted setting — it's a way of looking at the sheet, not a
  // property of it.
  //
  // Derived rather than reset, because the choice has to survive back
  // printing being switched off and on again while never being *acted*
  // on while it's off. Storing it alone left the preview showing a Back
  // Page after the toggle went off — and the front/back buttons are
  // hidden then, so there was no way to get back to the front.
  const [previewSideChoice, setPreviewSideChoice] = useState<"front" | "back">("front");
  const previewSide = settings.back_printing ? previewSideChoice : "front";

  // Persisted on the project itself (ProjectContext's `settings`, saved via
  // the same project-bar Save button as the Decklist tab's generation
  // settings) rather than local component state — these used to live in a
  // useState here and silently reset to defaults on every reload.
  // Sorted before mapping: the server prints/paginates in entries order,
  // so this is where the shared sort dropdown reaches the actual PDF. A
  // Manual sort adds copy_order, and face_order once transform sides have
  // placements (in `layout`, so every request and every preview query key
  // carries them).
  const { entries, copyOrder, faceOrder } = printOrder(cards, settings, placements);
  const layout: LayoutSettings = {
    ...(copyOrder ? { copy_order: copyOrder } : {}),
    ...(faceOrder ? { face_order: faceOrder } : {}),
    page_width_mm: settings.page_width_mm,
    page_height_mm: settings.page_height_mm,
    cols: settings.cols,
    rows: settings.rows,
    bleed_mm: settings.bleed_mm,
    spacing_x_mm: settings.spacing_x_mm,
    spacing_y_mm: settings.spacing_y_mm,
    offset_x_mm: settings.offset_x_mm,
    offset_y_mm: settings.offset_y_mm,
    guide_width_pt: settings.guide_width_pt,
    guide_length_mm: settings.guide_length_mm,
    export_dpi: settings.export_dpi,
    preferred_dpi: settings.preferred_dpi,
    preferred_model: settings.preferred_model,
    use_originals: useOriginals,
    hide_card_guides_front: settings.hide_card_guides_front,
    hide_page_guides_front: settings.hide_page_guides_front,
    hide_card_guides_back: settings.hide_card_guides_back,
    hide_page_guides_back: settings.hide_page_guides_back,
    ...(guideStylesSupported && {
      page_guide_width_pt: settings.page_guide_width_pt,
      card_guide_color: settings.card_guide_color,
      page_guide_color: settings.page_guide_color,
      card_guide_line: settings.card_guide_line,
      page_guide_line: settings.page_guide_line,
      card_guide_corners: settings.card_guide_corners,
      corner_radius: settings.corner_radius,
      custom_corner_radius_mm: settings.custom_corner_radius_mm,
    }),
    ...(guideOffsetSupported && { card_guide_offset_mm: settings.card_guide_offset_mm }),
    back_printing: settings.back_printing,
    back_faces_as_reverse: settings.back_faces_as_reverse,
    reverse_fill: settings.reverse_fill,
    page_order: settings.page_order,
    flip_edge: settings.flip_edge,
    back_offset_x_mm: settings.back_offset_x_mm,
    back_offset_y_mm: settings.back_offset_y_mm,
    cutter,
    cutter_mark_style: settings.cutter_mark_style,
    cutter_orientation: settings.cutter_orientation,
    cutter_inset_mm: settings.cutter_inset_mm,
    hide_cutter_marks_front: settings.hide_cutter_marks_front,
    hide_cutter_marks_back: settings.hide_cutter_marks_back,
    back_image_hash: selectedBack?.content_hash ?? null,
    back_image_includes_bleed: selectedBack?.includes_bleed ?? false,
    back_image_bleed_mm: selectedBack?.includes_bleed ? selectedBack.bleed_mm : null,
    back_images: referencedBacks.map(backImageRef),
  };
  const [downloading, setDownloading] = useState(false);

  // Radius' Proper Alpha Cards with an Alpha card in the deck: the cut
  // file is one SVG per sheet, in a ZIP. Only once the setting is sent.
  const cutFilePerSheet = cutFileIsPerSheet(
    guideStylesSupported ? settings.corner_radius : undefined,
    entries,
  );

  // Populates the "Preferred model" picker. Same source as the Decklist
  // tab's generation-model dropdown, but used here to choose which
  // already-generated variant to print, not what to generate.
  const modelsQuery = useQuery({
    queryKey: ["models"],
    queryFn: () => generationApi.listModels(),
  });

  // Self-heal on arrival: a custom card added while no server was
  // reachable has no registry row yet, so the preview below would report
  // it missing and send the user hunting for a button that shouldn't be
  // needed. Register (idempotent, cheap when already done) and refresh
  // the previews. Keyed on projectTag so it runs once per project visit,
  // not per keystroke in the layout panel.
  const queryClient = useQueryClient();
  useEffect(() => {
    if (projectTag == null || serverUnavailable || !hasCustomCards(cards)) return;
    let cancelled = false;
    registerCustomCards(cards, projectTag, serverVersion)
      .then(waitForTasks)
      .then(() => {
        if (cancelled) return;
        void queryClient.invalidateQueries({ queryKey: ["pdf-preview", projectTag] });
        void queryClient.invalidateQueries({ queryKey: ["pdf-page-preview", projectTag] });
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectTag, serverUnavailable]);

  const previewQuery = useQuery({
    queryKey: ["pdf-preview", projectTag, entries, layout],
    queryFn: () =>
      generationApi.pdfPreview({ project_tag: projectTag as string, entries, ...layout }),
    enabled:
      projectTag != null &&
      entries.length > 0 &&
      !serverUnavailable &&
      !serverTooOld &&
      backReady,
  });

  // Page-1-only visual layout preview — separate query/endpoint from the
  // numeric one above (see api/types.ts's PdfPagePreview comment for why
  // they're kept distinct). Same enabled-gating as previewQuery.
  const pagePreviewQuery = useQuery({
    queryKey: ["pdf-page-preview", projectTag, entries, layout, previewSide],
    queryFn: () =>
      generationApi.pdfPagePreview({
        project_tag: projectTag as string,
        entries,
        ...layout,
        preview_back_page: previewSide === "back",
      }),
    enabled:
      projectTag != null &&
      entries.length > 0 &&
      !serverUnavailable &&
      !serverTooOld &&
      backReady,
  });

  // --- Cards the preview can't print ------------------------------------
  // The preview names the entries it leaves out (no image at all, or none at
  // Preferred DPI). The Decklist's Download and Upscale run right here for
  // exactly those cards (deckImageActions.ts); an older server that doesn't
  // name them gets the whole deck, which both skip what already exists.
  const deckImages = useDeckImageActions();
  const sortedCards = sortCards(cards, settings, placements);
  const cardsAt = (indices: number[] | undefined): CardRow[] =>
    indices == null ? cards : [...new Set(indices)].flatMap((i) => sortedCards[i] ?? []);
  const summary = previewQuery.data;
  const missingCards = summary?.missing.length ? cardsAt(summary.missing_entries) : [];
  const atDpiCards = summary?.missing_at_dpi.length ? cardsAt(summary.missing_at_dpi_entries) : [];
  const unprintableCards = [...new Map([...missingCards, ...atDpiCards].map((c) => [c.id, c])).values()];
  const unprintableCount = (summary?.missing.length ?? 0) + (summary?.missing_at_dpi.length ?? 0);

  // Tasks queued from here, watched so the preview catches up as each lands.
  const [fixing, setFixing] = useState<{ kind: "download" | "upscale"; tasks: number[] } | null>(null);
  const refreshPreviews = () => {
    void queryClient.invalidateQueries({ queryKey: ["pdf-preview"] });
    void queryClient.invalidateQueries({ queryKey: ["pdf-page-preview"] });
  };
  useEffect(() => {
    if (fixing == null) return;
    if (fixing.tasks.length === 0) {
      setFixing(null);
      return;
    }
    let alive = true;
    const timer = setInterval(() => {
      void Promise.all(fixing.tasks.map((id) => generationApi.getTask(id)))
        .then((tasks) => {
          if (!alive) return;
          const left = tasks.filter((t) => t.status === "pending" || t.status === "running").map((t) => t.id);
          if (left.length === fixing.tasks.length) return;
          refreshPreviews();
          setFixing(left.length ? { ...fixing, tasks: left } : null);
        })
        .catch(() => {});
    }, TASK_POLL_MS);
    return () => {
      alive = false;
      clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fixing]);
  async function fixCards(kind: "download" | "upscale", targets: CardRow[]) {
    try {
      const result =
        kind === "download"
          ? await deckImages.download.mutateAsync(targets)
          : // Everything on these cards, whatever kind — like a card's own
            // Upscale button.
            await deckImages.upscale.mutateAsync({ cards: targets, scope: "all" });
      setFixing({ kind, tasks: result?.task_ids ?? [] });
    } catch {
      // The action has already said what went wrong.
    }
  }
  const fixBusy = fixing != null || deckImages.download.isPending || deckImages.upscale.isPending;

  // Generate with cards missing asks first: download their originals and
  // then print, or print what there is. Holds the output that was asked
  // for, so either answer goes on to make that one.
  const [askMissing, setAskMissing] = useState<PrintOutput | null>(null);
  // The save dialog, while it is up: what it needs to show, and the
  // promise handleGenerate is waiting on for its answer.
  const [savePages, setSavePages] = useState<{
    what: string;
    fetchNames: (fileName: string) => Promise<string[]>;
    settle: (choice: PrintSaveChoice | null) => void;
  } | null>(null);

  /**
   * Ask what to call this output and which folder it goes in — the same
   * dialog for all five, so the name and the folder chosen for one are
   * offered for the next. Resolves null if the user cancels.
   *
   * The names come from the server: `stem` is the cleaned name, which the
   * PDF and the ZIPs take whole, and `files` the pages. A server built
   * before the route answers 404, whose bare "Not Found" says nothing a
   * user can act on.
   */
  function askWhereToSave(output: PrintOutput): Promise<PrintSaveChoice | null> {
    const pages = output === "pdf" ? null : imageOutput(output);
    const what =
      pages == null
        ? "PDF"
        : `${pages.format.toUpperCase()} Pages${pages.archive ? " ZIP" : ""}`;
    const fetchNames = (fileName: string) =>
      generationApi
        .pageImageNames({
          project_tag: projectTag ?? "",
          entries,
          project_name: projectName,
          ...layout,
          image_format: pages?.format ?? "jpg",
          archive: pages?.archive ?? true,
          file_name: fileName,
        })
        .then(
          (names) =>
            pages == null
              ? [`${names.stem}.pdf`]
              : pages.archive
                ? [`${names.stem}.zip`]
                : names.files,
          (err: unknown) => {
            if (err instanceof ApiError && err.status === 404) {
              throw new Error(
                "The generation server is older than this app and can't do this yet. Update it (from source: make sidecar), then try again.",
              );
            }
            throw err;
          },
        );
    return new Promise<PrintSaveChoice | null>((settle) =>
      setSavePages({ what, fetchNames, settle }),
    ).finally(() => setSavePages(null));
  }
  const [fetchingOriginals, setFetchingOriginals] = useState(false);
  function generate(output: PrintOutput) {
    if (unprintableCount > 0) setAskMissing(output);
    else void handleGenerate(output);
  }
  async function downloadThenPrint(output: PrintOutput) {
    setAskMissing(null);
    setFetchingOriginals(true);
    try {
      const result = await deckImages.download.mutateAsync(unprintableCards);
      await waitForTasks(result.task_ids, ORIGINALS_WAIT_MS);
    } catch {
      // The download has already said what went wrong.
      return;
    } finally {
      setFetchingOriginals(false);
      refreshPreviews();
    }
    await handleGenerate(output);
  }

  // cards_per_page is always cols*rows server-side (pdf_layout.resolve_page_
  // layout) and every page but the last is filled to exactly that (pdf_
  // layout.paginate) — so total capacity minus units is precisely how many
  // print slots are open on the last page.
  //
  // What a double-faced card COSTS in slots is now mode-dependent: two
  // when its faces print as separate cards, one when the transform side
  // goes on its own back. `units` already reflects whichever mode is on
  // (the server pairs before paginating), so the arithmetic is unchanged —
  // only the sentence explaining it below has to follow the mode.
  const cardsPerPage = layout.cols * layout.rows;
  // resolve_page_layout deliberately does not refuse a grid larger than
  // its page (a custom offset may push past an edge on purpose) and asks
  // callers to check instead — this is that check. Reachable most easily
  // by picking a landscape preset while keeping a tall grid: 3×3 is 270mm
  // of cards, which fits portrait A4 and runs off landscape A4.
  const preview = pagePreviewQuery.data;
  // With no project the page is just a placeholder, and the preview's
  // walkthrough waits for a page that has actually rendered.
  useTourOnFirstView("pdf", { present: projectId != null });
  useTourWhenPresent("pdf-preview", preview != null && preview.slots.length > 0, "pdf");
  const gridOverflows =
    preview != null &&
    (preview.grid_w_mm > preview.page_w_mm || preview.grid_h_mm > preview.page_h_mm);
  // Same shape of warning for the cutter: a card under a registration
  // mark's keep-out zone is a sheet the cutter will refuse to read. The
  // marks stay put (they are where Studio expects them) and the grid is
  // what the user changes.
  const registrationConflict = preview?.registration_conflict === true;
  // The warning's permanent "Ignore" — an app-wide dismissal like the
  // card-database prompt's, since the overlap is a failure mode most of
  // the community works around rather than designs for.
  const conflictIgnoredQuery = useQuery({
    queryKey: ["registration-conflict-ignored"],
    queryFn: () => projectApi.getRegistrationConflictIgnored(),
    staleTime: Infinity,
  });
  const conflictIgnored = conflictIgnoredQuery.data ?? false;
  const setConflictIgnored = useMutation({
    mutationFn: (ignored: boolean) => projectApi.setRegistrationConflictIgnored(ignored),
    onSuccess: (_data, ignored) =>
      queryClient.setQueryData(["registration-conflict-ignored"], ignored),
  });
  const feedPreset = matchFeedPreset(settings.cutter_inset_mm);

  const dfcSlotHint =
    layout.back_printing && layout.back_faces_as_reverse
      ? "a double-faced card uses 1 slot, with its transform side on the back"
      : layout.back_printing
        ? "a double-faced card, or a card with a Back Card, uses 2 slots"
        : "a double-faced card uses 2 slots";
  const leftoverSlots = previewQuery.data
    ? cardsPerPage * previewQuery.data.page_count - previewQuery.data.units
    : 0;

  function updateLayout<K extends keyof LayoutSettings>(key: K, value: LayoutSettings[K]) {
    setSettings((s) => ({ ...s, [key]: value }));
  }

  function applyPreset(name: string) {
    const preset = PAGE_PRESETS[name];
    if (preset) {
      setSettings((s) => ({
        ...s,
        page_width_mm: preset.width,
        page_height_mm: preset.height,
        // The grid comes with the paper — a portrait grid does not fit a
        // landscape sheet, so carrying the old one over would leave every
        // orientation change tripping the overflow warning.
        cols: preset.cols,
        rows: preset.rows,
      }));
    }
  }

  /**
   * Ask where to save, render server-side while reporting progress, then
   * stream the finished PDF to that path.
   *
   * The render is a polled background job rather than one blocking POST:
   * it costs ~0.7s per unique card image, so a real deck spends tens of
   * seconds before any bytes exist and the UI would otherwise sit inert.
   * runDownload takes the save-location prompt first and calls this back
   * for the URL, so the user can choose up front and walk away instead of
   * being interrupted by a dialog once the render finally lands.
   */
  async function handleGenerate(output: PrintOutput) {
    if (projectTag == null || serverUnavailable) return;
    setDownloading(true);
    try {
      // The server renders from its registry, so any custom art it hasn't
      // seen has to be synced AND registered first — normally already done
      // at add time, but this self-heals customs added while no server was
      // reachable (see registerCustomCards). The wait covers the file-copy
      // task a never-cached upload needs; already-registered customs queue
      // nothing and fall straight through. Before the save prompt rather
      // than inside the callback: a failure here should stop the export,
      // not strand a chosen save path.
      await waitForTasks(await registerCustomCards(cards, projectTag, serverVersion));
      // Inside the app, the name and the folder are asked for here, once,
      // whatever is being made. A plain browser (`npm run dev`) has no
      // folders to offer: everything goes through its own downloads.
      let where: PrintSaveChoice | null = null;
      if (isTauri()) {
        where = await askWhereToSave(output);
        if (where == null) return;
      }
      if (output !== "pdf") {
        await generatePageImages(output, where);
        return;
      }
      const savePath = where ? joinPath(where.folder, where.files[0]) : undefined;
      await runDownload(where?.files[0] ?? pdfFilename(projectName), async () => {
        const body = {
          project_tag: projectTag,
          entries,
          project_name: projectName,
          ...layout,
        };
        const started = await generationApi.startPdfJob(body);
        setDownloadPhase({
          kind: "rendering",
          label: "Rendering PDF…",
          completed: 0,
          total: started.total,
        });
        await awaitRenderJob(started.job_id, "Rendering PDF…");
        // A plain GET, so Rust can stream it straight to disk.
        return { url: generationApi.pdfJobResultUrl(started.job_id) };
      }, { path: savePath, complete: { title: GENERATION_COMPLETE, open: "pdf" } });
    } catch (err) {
      // Cancelling is a normal outcome, not something to show as an error.
      if (err instanceof DownloadCanceled || err instanceof UploadCanceled) return;
      toast(err instanceof ApiError ? err.message : String(err), "err", { key: "pdf" });
    } finally {
      setDownloading(false);
    }
  }

  /** Poll a render job to done, feeding the progress modal. Throws for a
   *  failed job, and DownloadCanceled for a cancelled one. */
  async function awaitRenderJob(jobId: string, label: string, unit?: string) {
    setDownloadCancel(() => {
      void generationApi.cancelPdfJob(jobId);
    });
    for (;;) {
      let status;
      try {
        status = await generationApi.pdfJobStatus(jobId);
      } catch (err) {
        // The job is gone (the server restarted) or nothing answered at
        // all. Mid-render that is nearly always the server process dying,
        // and running out of memory is what kills it — which it cannot
        // report itself, so this is where it gets said.
        if (err instanceof ApiError && err.status !== 404) throw err;
        throw new Error(
          "Lost contact with the generation server while it was rendering. It may have run out of memory — try a lower Export DPI.",
        );
      }
      if (status.status === "done") return;
      if (status.status === "canceled") throw new DownloadCanceled();
      if (status.status === "failed") throw new Error(status.error || "The render failed.");
      setDownloadPhase({
        kind: "rendering",
        label,
        unit,
        completed: status.completed,
        total: status.total,
      });
      await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS));
    }
  }

  /**
   * The sheet as one image per page: the PDF's pages, rendered whole at the
   * Export DPI. Same shape as the PDF — choose where it goes, render as a
   * polled job, then transfer — with two ways to take delivery: a ZIP saved
   * like any other download, or the pages saved one by one into a folder.
   * Called inside handleGenerate's try, which owns the customs sync, the
   * save dialog (`where` is its answer; null in a plain browser), the
   * error toast and the busy flag.
   */
  async function generatePageImages(
    output: Exclude<PrintOutput, "pdf">,
    where: PrintSaveChoice | null,
  ) {
    if (projectTag == null) return;
    const { format, archive } = imageOutput(output);
    const body: PageImagesJobRequest = {
      project_tag: projectTag,
      entries,
      project_name: projectName,
      ...layout,
      image_format: format,
      archive,
      // The pages are named after it, in the folder and inside the ZIP.
      file_name: where?.fileName ?? "",
    };
    const start = async () => {
      const started = await generationApi.startPageImagesJob(body);
      setDownloadPhase({
        kind: "rendering",
        label: "Rendering Pages…",
        unit: "Page",
        completed: 0,
        total: started.total,
      });
      await awaitRenderJob(started.job_id, "Rendering Pages…", "Page");
      return started;
    };
    if (archive) {
      await runDownload(
        where?.files[0] ?? zipFilename(projectName),
        async () => {
          const started = await start();
          return { url: generationApi.pageImagesJobResultUrl(started.job_id) };
        },
        {
          path: where ? joinPath(where.folder, where.files[0]) : undefined,
          complete: { title: GENERATION_COMPLETE, open: "reveal" },
        },
      );
      return;
    }
    let jobId: string | null = null;
    await runFolderDownload(
      `${format.toUpperCase()} Pages`,
      async () => {
        const started = await start();
        jobId = started.job_id;
        return started.files.map((filename, index) => ({
          filename,
          url: generationApi.pageImagesJobPageUrl(started.job_id, index),
        }));
      },
      // The pages sit on the server until it is told they are no longer
      // wanted; its own expiry is only the backstop.
      () => {
        if (jobId != null) void generationApi.discardPageImagesJob(jobId).catch(() => {});
      },
      where?.folder,
      { title: GENERATION_COMPLETE },
    );
  }

  /** The cut file. No render phase server-side — pure geometry, plus a
   *  gallery read when it is one SVG per sheet (Radius) — so unlike
   *  the PDF there is nothing to poll or to sync first; Rust POSTs the
   *  layout body and streams the SVG (or ZIP) to disk, like the ZIP
   *  export. Not gated on a cutter: with none selected the file is the
   *  trim boxes alone, which is what a mat-aligned machine (Cricut)
   *  wants. */
  async function handleCutFileDownload() {
    if (projectTag == null || serverUnavailable) return;
    setDownloading(true);
    try {
      await runDownload(cutFileFilename(projectName, { zip: cutFilePerSheet }), {
        url: generationApi.pdfCutFileUrl(),
        body: { project_tag: projectTag, entries, project_name: projectName, ...layout },
      });
    } catch (err) {
      if (err instanceof DownloadCanceled) return;
      toast(err instanceof ApiError ? err.message : String(err), "err", { key: "pdf" });
    } finally {
      setDownloading(false);
    }
  }

  // No row yet means nothing has been imported — a name is not what is
  // missing. The old copy here asked for one and for a Save button, and
  // both were still on screen after the gates came down: naming is
  // optional now (spec §5.1) and there is no Save button at all (§5.5).
  // The row is born at first import, so that is what to point at.
  if (projectId == null) {
    return (
      <div>
        <h2>Print</h2>
        <p className="hint" style={{ marginTop: 8 }}>
          Import a decklist on the Decklist tab to get started.
        </p>
      </div>
    );
  }

  return (
    <div className="layout">
      <SidebarColumn className="sidebar-column-split">
        <aside className="sidebar sidebar-split panel">
          {/* Two columns rather than one tall stack: four sections stacked
              pushed the Generate button below the fold on a laptop screen.
              The split lands at Guides so the halves come out roughly even.
              Collapses back to one column on a narrow window — see
              .sidebar-split in styles.css. */}
          {/* Presets first, spanning both columns: picking one sets most of
              what follows, so it reads top-down. */}
          <PresetBar kind="pdf" tourId="pdf-presets" />
          <div className="sidebar-cols">
            <div>
              <h3 style={{ marginBottom: 14 }}>Source images</h3>

              {/* Which already-generated variant to print for each card. These
                  only select among existing images — they never trigger
                  generation. Preferred DPI is a hard filter among upscales: a
                  card with none at it prints from its 300 DPI original if one
                  is downloaded (noted below), else it is left out and listed —
                  never substituted with an upscale at another resolution.
                  Within that DPI the preferred model wins, else the most
                  recently generated image (see pdf_layout.py::
                  _pick_scryfall_variant). */}
              <div className="field-group" data-tour="pdf-source">
                <label className="field">
                  <span>Preferred model</span>
                  <ModelSelect
                    value={layout.preferred_model ?? ""}
                    models={modelsQuery.data}
                    disabled={modelsQuery.isLoading || modelsQuery.isError}
                    onChange={(value) => updateLayout("preferred_model", value || null)}
                    anyOption="Any (highest DPI available)"
                  />
                </label>

                <label className="field">
                  <span>Preferred DPI</span>
                  <SelectMenu
                    options={[
                      { value: "", label: "Any (highest available)" },
                      ...preferredDpiOptions.map((dpi) => ({
                        value: String(dpi),
                        label: String(dpi),
                      })),
                    ]}
                    value={layout.preferred_dpi == null ? "" : String(layout.preferred_dpi)}
                    onChange={(value) => updateLayout("preferred_dpi", value ? Number(value) : null)}
                  />
                </label>

                {/* Narrows Scryfall cards to their ~300 DPI downloads. Custom
                    Images (MPC Fill art included) and backs ignore it, so the
                    selectors above stay live for them. */}
                <label
                  className="check"
                  title={
                    !originalsSupported
                      ? "The connected generation server is too old for this — update it."
                      : "Print Scryfall cards from their downloaded ~300 DPI originals only. Custom and MPC Fill images are unaffected and still follow the preferred model/DPI."
                  }
                >
                  <input
                    type="checkbox"
                    disabled={!originalsSupported}
                    checked={useOriginals}
                    onChange={(e) => updateLayout("use_originals", e.target.checked)}
                  />
                  Use Only 300 DPI Originals
                </label>
              </div>

              {modelsQuery.isError && (
                <p className="error-text">
                  Couldn&apos;t load the model list:{" "}
                  {modelsQuery.error instanceof Error
                    ? modelsQuery.error.message
                    : String(modelsQuery.error)}
                </p>
              )}

              <h3 style={{ margin: "18px 0 14px" }}>Layout</h3>

              <div className="field-group" data-tour="pdf-layout">
                <label className="field">
                  <span>Page size</span>
                  {/* Custom is the placeholder, not an option: it shows while
                      the size matches no preset, and never looks like a size
                      you could pick. */}
                  <SelectMenu
                    options={Object.keys(PAGE_PRESETS).map((name) => ({ value: name, label: name }))}
                    value={matchPagePreset(layout.page_width_mm, layout.page_height_mm)}
                    placeholder={CUSTOM_PAGE_SIZE}
                    onChange={applyPreset}
                  />
                </label>

                {/* Paired dimensions sit side by side — they're read together and
                    each is narrow enough that a full-width row each just adds
                    vertical scrolling to the sidebar. */}
                <div style={{ display: "flex", gap: 10 }}>
                  <label className="field">
                    <span>Width (mm)</span>
                    <NumberInput
                      value={layout.page_width_mm}
                      onChange={(v) => updateLayout("page_width_mm", v)}
                    />
                  </label>
                  <label className="field">
                    <span>Height (mm)</span>
                    <NumberInput
                      value={layout.page_height_mm}
                      onChange={(v) => updateLayout("page_height_mm", v)}
                    />
                  </label>
                </div>

                <div style={{ display: "flex", gap: 10 }}>
                  <label className="field">
                    <span>Columns</span>
                    <NumberInput
                      min={1}
                      value={layout.cols}
                      onChange={(v) => updateLayout("cols", v)}
                    />
                  </label>
                  <label className="field">
                    <span>Rows</span>
                    <NumberInput
                      min={1}
                      value={layout.rows}
                      onChange={(v) => updateLayout("rows", v)}
                    />
                  </label>
                </div>

                {/* The preview approximates bleed by edge-extending a small
                    cached thumbnail, while the real render extends the
                    full-resolution art — close, but not identical. Flagged in
                    the UI rather than chased, since keeping the two pipelines
                    pixel-identical isn't worth the coupling. */}
                <label
                  className="field"
                  title="Not accurate to what you'll see in the final generated PDF currently."
                >
                  <span>Bleed (mm)</span>
                  <NumberInput
                    step={0.1}
                    value={layout.bleed_mm}
                    onChange={(v) => updateLayout("bleed_mm", v)}
                  />
                </label>

                <div style={{ display: "flex", gap: 10 }}>
                  <label className="field">
                    <span>Spacing X (mm)</span>
                    <NumberInput
                      step={0.1}
                      value={layout.spacing_x_mm}
                      onChange={(v) => updateLayout("spacing_x_mm", v)}
                    />
                  </label>
                  <label className="field">
                    <span>Spacing Y (mm)</span>
                    <NumberInput
                      step={0.1}
                      value={layout.spacing_y_mm}
                      onChange={(v) => updateLayout("spacing_y_mm", v)}
                    />
                  </label>
                </div>

                <div style={{ display: "flex", gap: 10 }}>
                  <label className="field">
                    <span>Offset X (mm)</span>
                    <NumberInput
                      step={0.1}
                      value={layout.offset_x_mm}
                      onChange={(v) => updateLayout("offset_x_mm", v)}
                    />
                  </label>
                  <label className="field">
                    <span>Offset Y (mm)</span>
                    <NumberInput
                      step={0.1}
                      value={layout.offset_y_mm}
                      onChange={(v) => updateLayout("offset_y_mm", v)}
                    />
                  </label>
                </div>

                {/* A fixed list rather than the free-form NumberInput it used
                    to be: any source image is resized to this density at
                    render time, so arbitrary values only invited typos (0,
                    negative) with no matching source anywhere. 300 is offered
                    for printing straight from the Scryfall originals. */}
                <div className="field">
                  <span>Export DPI</span>
                  {/* A legacy project may hold a hand-typed value from the
                      free-form era — shown as-is so loading it doesn't
                      silently change its output; picking any standard value
                      replaces it for good. In Power User Mode, 1600/2400,
                      project custom DPIs, and a custom entry are also available. */}
                  <SelectMenu
                    options={(() => {
                      const base = powerUser
                        ? Array.from(
                            new Set([
                              ...POWER_USER_EXPORT_DPI_OPTIONS,
                              ...customProjectDpis,
                              ...(layout.export_dpi != null ? [layout.export_dpi] : []),
                            ]),
                          ).sort((a, b) => a - b)
                        : EXPORT_DPI_OPTIONS;
                      return [
                        ...(!powerUser &&
                        layout.export_dpi != null &&
                        !EXPORT_DPI_OPTIONS.includes(layout.export_dpi)
                          ? [
                              {
                                value: String(layout.export_dpi),
                                label: `${layout.export_dpi} (custom)`,
                              },
                            ]
                          : []),
                        ...base.map((dpi) => ({ value: String(dpi), label: String(dpi) })),
                      ];
                    })()}
                    value={String(layout.export_dpi)}
                    onChange={(value) => {
                      setCustomExportDpiError(null);
                      updateLayout("export_dpi", Number(value));
                    }}
                  />
                  {powerUser && (
                    <div className="custom-dpi-add">
                      <input
                        type="number"
                        min={MIN_CUSTOM_DPI}
                        max={MAX_CUSTOM_DPI}
                        step={50}
                        aria-label="Custom Export DPI"
                        placeholder={`Custom (${MIN_CUSTOM_DPI}–${MAX_CUSTOM_DPI})`}
                        value={customExportDpiInput}
                        onChange={(e) => {
                          setCustomExportDpiInput(e.target.value);
                          if (customExportDpiError) setCustomExportDpiError(null);
                        }}
                        onKeyDown={(e) => {
                          if (e.key !== "Enter") return;
                          e.preventDefault();
                          applyCustomExportDpi();
                        }}
                      />
                      <button
                        type="button"
                        className="btn-sm"
                        disabled={!customExportDpiInput.trim()}
                        onClick={applyCustomExportDpi}
                      >
                        Set
                      </button>
                    </div>
                  )}
                  {customExportDpiError && <p className="error-text">{customExportDpiError}</p>}
                </div>
              </div>

              {/* Decklist-level settings that shape the print run. Card
                  sorting is the shared, persisted control (SortSelect) — it
                  lives with the other settings rather than beside the
                  download button, where it read as a one-off. */}
              <h3 style={{ margin: "18px 0 14px" }}>Deck list</h3>

              <div className="field-group" data-tour="pdf-decklist">
                <label className="field">
                  <span>Card sorting</span>
                  <SortSelect label={null} />
                </label>
              </div>
            </div>

            <div>
              {/* Guides, split by kind and by page kind, each kind with its
                  own style. They used to share one switch, which couldn't
                  express the setting most duplex printers actually want:
                  guides on the fronts you cut against, none on the backs
                  that show. */}
              <GuidesSection
                values={settings}
                onChange={(key, value) => setSettings((s) => ({ ...s, [key]: value }))}
                backPrinting={settings.back_printing}
                stylesSupported={guideStylesSupported}
                offsetSupported={guideOffsetSupported}
                offsetPrintsMm={preview?.card_guide_offset_mm}
              />

              <h3 style={{ margin: "18px 0 14px" }}>Back printing</h3>

              <div className="field-group" data-tour="pdf-backs">
                <label className="check">
                  <input
                    type="checkbox"
                    checked={layout.back_printing}
                    onChange={(e) => updateLayout("back_printing", e.target.checked)}
                  />
                  Print card backs
                </label>

                {layout.back_printing && (
                  <>
                    {/* What goes on the back of a card that has no
                        transform side. "Leave blank" is the mode for
                        printing a deck purely so its double-faced cards get
                        their own backs — it needs no back image at all,
                        which is why the picker below it goes away entirely
                        in that mode. */}
                    <label className="field">
                      <span>Backs of single-faced cards</span>
                      <SelectMenu
                        options={[
                          { value: "back_image", label: "Use the back image" },
                          { value: "blank", label: "Leave blank" },
                        ]}
                        value={layout.reverse_fill ?? null}
                        onChange={(value) => updateLayout("reverse_fill", value as ReverseFill)}
                      />
                    </label>

                    {layout.reverse_fill === "back_image" ? (
                      <p className="hint" style={{ margin: "2px 0 8px" }}>
                        {selectedBack ? (
                          <>
                            Using <strong>{selectedBack.label}</strong> — change it on
                            the Backs tab.
                          </>
                        ) : (
                          <>No back selected. Pick one on the Backs tab.</>
                        )}
                      </p>
                    ) : (
                      <p className="hint" style={{ margin: "2px 0 8px" }}>
                        Only double-faced cards get anything on their back. No back
                        image needed.
                      </p>
                    )}
                    <CardBackSummaryNote
                      summary={cardBacks}
                      serverSupports={serverUnavailable || perCardBacksSupported}
                      serverVersion={serverVersion}
                    />

                    {/* Changes the print-slot count and therefore the page
                        count, which is why it lives here rather than with the
                        Back Image on the Backs tab. */}
                    <label className="check">
                      <input
                        type="checkbox"
                        checked={layout.back_faces_as_reverse}
                        onChange={(e) =>
                          updateLayout("back_faces_as_reverse", e.target.checked)
                        }
                      />
                      Print a double-faced card&apos;s transform side on its own back
                    </label>
                    <p className="hint" style={{ margin: "-2px 0 8px" }}>
                      {layout.back_faces_as_reverse
                        ? "A double-faced card is one printed card with both faces on it."
                        : layout.reverse_fill === "blank"
                          ? "Each face prints as its own card — so with blank backs, every back page comes out empty."
                          : "Each face prints as its own card, and both get the back image."}{" "}
                      {layout.back_faces_as_reverse
                        ? "A Back Card prints on its card's back the same way."
                        : "A Back Card prints as its own card too."}
                    </p>

                    <label className="field">
                      <span>
                        Flip edge{" "}
                        <span
                          className="hint"
                          title="Match this to your printer's duplex setting — 'Flip on long edge' or 'Flip on short edge' in the print dialog. If they disagree, every card gets someone else's back."
                        >
                          (?)
                        </span>
                      </span>
                      <SelectMenu
                        options={[
                          { value: "long", label: "Long edge" },
                          { value: "short", label: "Short edge" },
                        ]}
                        value={layout.flip_edge ?? null}
                        onChange={(value) => updateLayout("flip_edge", value as FlipEdge)}
                      />
                    </label>

                    <label className="field">
                      <span>Page order</span>
                      <SelectMenu
                        options={[
                          { value: "duplex", label: "Duplex (front, back, front…)" },
                          { value: "fronts_then_backs", label: "All fronts, then all backs" },
                        ]}
                        value={layout.page_order ?? null}
                        onChange={(value) => updateLayout("page_order", value as PageOrder)}
                      />
                    </label>

                    {/* Independent of the front offsets rather than added to
                        them: they calibrate two separate passes through the
                        printer, and duplex registration genuinely drifts. */}
                    <div style={{ display: "flex", gap: 10 }}>
                      <label className="field">
                        <span>Back offset X (mm)</span>
                        <NumberInput
                          step={0.1}
                          value={layout.back_offset_x_mm ?? 0}
                          onChange={(v) => updateLayout("back_offset_x_mm", v)}
                        />
                      </label>
                      <label className="field">
                        <span>Back offset Y (mm)</span>
                        <NumberInput
                          step={0.1}
                          value={layout.back_offset_y_mm ?? 0}
                          onChange={(v) => updateLayout("back_offset_y_mm", v)}
                        />
                      </label>
                    </div>
                  </>
                )}
              </div>

              {/* Electronic cutter: registration marks a cutting machine's
                  optical scanner aligns to, so a matching cut file (the
                  button in the main column) can trim the sheet. The layout
                  copies Proxxied's, which users asked for by name. Only
                  Silhouette for now; the select is the seam for the next
                  one. Cricut is deliberately NOT an option: Design Space
                  can't scan third-party marks, so its route is None here
                  plus the cut file (trim boxes alone, aligned to the mat). */}
              <h3 style={{ margin: "18px 0 14px" }}>
                Electronic cutter{" "}
                <span
                  className="hint"
                  title="Prints registration marks a cutting machine scans to align its cuts, and offers a matching cut file. The marks sit in the page corners, outside every card."
                >
                  (?)
                </span>
              </h3>

              <div className="field-group" data-tour="pdf-cutter">
                <label
                  className="field"
                  title={
                    cutterSupported
                      ? undefined
                      : "The connected generation server is too old for cutter marks — update it."
                  }
                >
                  <span>Electronic cutter</span>
                  <SelectMenu
                    options={[
                      { value: "none", label: "None" },
                      { value: "silhouette", label: "Silhouette" },
                    ]}
                    value={cutter}
                    disabled={!cutterSupported}
                    onChange={(value) => updateLayout("cutter", value as Cutter)}
                  />
                </label>
                {!cutterSupported && !serverUnavailable && (
                  <p className="hint" style={{ margin: "-6px 0 0" }}>
                    This server is too old to print registration marks — update it to
                    turn the cutter on.
                  </p>
                )}
                {cutterSupported && !cutterOn && (
                  <p className="hint" style={{ margin: "-6px 0 0" }}>
                    Cricut? Leave this on None and use Download cut file (SVG).
                  </p>
                )}

                {cutterOn && (
                  <>
                    <div className="field">
                      <span>Registration marks</span>
                      <div className="segmented">
                        <button
                          className={settings.cutter_mark_style === "three_point" ? "active" : ""}
                          onClick={() => updateLayout("cutter_mark_style", "three_point")}
                          title="Square top-left, L-marks top-right and bottom-left. Cameo 4, Cameo 5, Portrait, Curio."
                        >
                          3-point
                        </button>
                        <button
                          className={settings.cutter_mark_style === "four_point" ? "active" : ""}
                          onClick={() => updateLayout("cutter_mark_style", "four_point")}
                          title="An L-mark in all four corners, no square. Cameo 5α and Pro MK II."
                        >
                          4-point
                        </button>
                      </div>
                    </div>

                    {/* A preset for the inset, nothing more: which button is
                        lit is read back from the value, so a hand-edited inset
                        shows neither rather than a stale choice. */}
                    <div className="field">
                      <span>Feed</span>
                      <div className="segmented">
                        <button
                          className={feedPreset === "standard" ? "active" : ""}
                          onClick={() => updateLayout("cutter_inset_mm", STANDARD_INSET_MM)}
                          title="Cutting mat: Silhouette Studio's standard 0.394 in inset."
                        >
                          Standard
                        </button>
                        <button
                          className={feedPreset === "asf" ? "active" : ""}
                          onClick={() => updateLayout("cutter_inset_mm", ASF_INSET_MM)}
                          title="Auto Sheet Feeder: needs 0.625 in of clearance for its rollers."
                        >
                          Auto Sheet Feeder
                        </button>
                      </div>
                    </div>

                    <div className="field">
                      <span>Inset units</span>
                      <div className="segmented">
                        <button
                          className={insetUnit === "in" ? "active" : ""}
                          onClick={() => setInsetUnit.mutate("in")}
                        >
                          inches
                        </button>
                        <button
                          className={insetUnit === "mm" ? "active" : ""}
                          onClick={() => setInsetUnit.mutate("mm")}
                        >
                          mm
                        </button>
                      </div>
                    </div>

                    <label className="field">
                      <span>
                        Registration mark inset{" "}
                        <span
                          className="hint"
                          title="Distance from the page edge to the registration marks. The minimum is 5 mm. Standard is 0.394 in; Auto Sheet Feeder requires 0.625 in."
                        >
                          (?)
                        </span>
                      </span>
                      <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                        <input
                          type="range"
                          min={INSET_MIN_MM}
                          max={INSET_MAX_MM}
                          step={0.1}
                          value={settings.cutter_inset_mm}
                          onChange={(e) =>
                            updateLayout("cutter_inset_mm", insetFromDisplay(Number(e.target.value), "mm"))
                          }
                        />
                        <div className="inset-readout">
                          <NumberInput
                            step={insetUnit === "in" ? 0.001 : 0.1}
                            min={insetToDisplay(INSET_MIN_MM, insetUnit)}
                            value={insetToDisplay(settings.cutter_inset_mm, insetUnit)}
                            onChange={(v) => updateLayout("cutter_inset_mm", insetFromDisplay(v, insetUnit))}
                          />
                        </div>
                        <span className="hint" style={{ flexShrink: 0 }}>
                          {insetUnit}
                        </span>
                      </div>
                    </label>

                    <div className="field">
                      <span>
                        Mark orientation{" "}
                        <span
                          className="hint"
                          title="The orientation you load the sheet into the cutter, and the page orientation to set in Silhouette Studio. When it differs from the paper's orientation the marks are rotated 90° and the cut file is exported that way round. With 3-point marks, load the sheet with the square at the top-left."
                        >
                          (?)
                        </span>
                      </span>
                      <div className="segmented">
                        <button
                          className={settings.cutter_orientation === "landscape" ? "active" : ""}
                          onClick={() => updateLayout("cutter_orientation", "landscape")}
                        >
                          Landscape
                        </button>
                        <button
                          className={settings.cutter_orientation === "portrait" ? "active" : ""}
                          onClick={() => updateLayout("cutter_orientation", "portrait")}
                        >
                          Portrait
                        </button>
                      </div>
                    </div>

                    {/* Same per-page-kind switches as the guides, same back
                        default: the cutter reads whichever side is face up,
                        so marks on the other side are just ink. */}
                    <label className="check">
                      <input
                        type="checkbox"
                        checked={settings.hide_cutter_marks_front}
                        onChange={(e) => updateLayout("hide_cutter_marks_front", e.target.checked)}
                      />
                      Hide marks on front faces
                    </label>
                    <label className="check" style={{ opacity: layout.back_printing ? 1 : 0.5 }}>
                      <input
                        type="checkbox"
                        disabled={!layout.back_printing}
                        checked={settings.hide_cutter_marks_back}
                        onChange={(e) => updateLayout("hide_cutter_marks_back", e.target.checked)}
                      />
                      Hide marks on back faces
                    </label>
                  </>
                )}
              </div>
            </div>
          </div>
        </aside>
      </SidebarColumn>

      <main className="content">
        <h2>Print</h2>

        {serverUnavailable && (
          <p className="error-text" style={{ marginTop: 10 }}>
            Generation server is unreachable — reconnect before generating.
          </p>
        )}

        {serverTooOld && (
          <p className="error-text" style={{ marginTop: 10 }}>
            <strong>This generation server is too old for this version of the app.</strong>{" "}
            It needs v{BACK_PRINTING_MIN_SERVER_VERSION} or newer
            {serverVersion ? ` (it reports v${serverVersion})` : ""}. Rendering is
            blocked rather than silently producing a PDF with the wrong guide settings
            — update the server and reconnect.
          </p>
        )}

        {entries.length === 0 ? (
          <p className="hint" style={{ marginTop: 10 }}>
            No cards in this project yet — add some from the Decklist tab first.
          </p>
        ) : serverUnavailable || serverTooOld ? null : previewQuery.isLoading ? (
          <p className="hint" style={{ marginTop: 10 }}>
            Calculating layout…
          </p>
        ) : previewQuery.isError ? (
          <p className="error-text" style={{ marginTop: 10 }}>
            Couldn&apos;t calculate layout:{" "}
            {previewQuery.error instanceof Error ? previewQuery.error.message : String(previewQuery.error)}
          </p>
        ) : previewQuery.data ? (
          <div className="panel" style={{ padding: 14, marginTop: 10 }} data-tour="pdf-summary">
            <p>
              <strong>{previewQuery.data.units}</strong> card(s) across{" "}
              <strong>{previewQuery.data.page_count}</strong> sheet(s)
              {layout.back_printing && (
                <>
                  {" "}
                  — <strong>{previewQuery.data.total_page_count}</strong> pages once
                  backs are included
                </>
              )}
              .
            </p>
            {leftoverSlots > 0 && (
              <p className="hint" style={{ marginTop: 6 }}>
                <strong>{leftoverSlots}</strong> open slot{leftoverSlots === 1 ? "" : "s"}{" "}
                left on your last page — add more cards to fill it out ({dfcSlotHint}).
              </p>
            )}
            {previewQuery.data.missing.length > 0 && (
              <>
                <p className="error-text" style={{ marginTop: 10 }}>
                  {useOriginals ? (
                    <>
                      <strong>
                        {previewQuery.data.missing.length} card(s) from your decklist have
                        no downloaded original
                      </strong>{" "}
                      and are left out of this PDF.
                    </>
                  ) : (
                    <>
                      <strong>
                        {previewQuery.data.missing.length} card(s) from your decklist have
                        no image yet
                      </strong>{" "}
                      and are left out of this PDF.
                    </>
                  )}
                </p>
                <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                  {previewQuery.data.missing.map((note, i) => (
                    <li key={i} className="error-text">
                      {note}
                    </li>
                  ))}
                </ul>
                <MissingCardActions
                  count={missingCards.length}
                  fixing={fixing?.kind ?? null}
                  disabled={fixBusy || serverUnavailable}
                  onDownload={() => void fixCards("download", missingCards)}
                  onUpscale={() => void fixCards("upscale", missingCards)}
                />
              </>
            )}
            {/* Only an error when a Reverse would ACTUALLY come up empty:
                an all-double-faced sheet fills every back with a transform
                side and needs no back image at all. */}
            {previewQuery.data.missing_back_image && (
              <p className="error-text" style={{ marginTop: 10 }}>
                <strong>
                  Back printing is on, but no back image is available for{" "}
                  {previewQuery.data.reverses_needing_back_image} card(s).
                </strong>{" "}
                Pick one on the Backs tab, or turn back printing off.
              </p>
            )}
            {previewQuery.data.missing_at_dpi.length > 0 && (
              <>
                <p className="error-text" style={{ marginTop: 10 }}>
                  <strong>
                    {previewQuery.data.missing_at_dpi.length} card(s) have no image at{" "}
                    {layout.preferred_dpi} DPI
                  </strong>{" "}
                  and are left out of this PDF — upscale them to that DPI, download
                  their originals to print those instead, or set Preferred DPI to
                  &ldquo;Any&rdquo;.
                </p>
                <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                  {previewQuery.data.missing_at_dpi.map((name, i) => (
                    <li key={i} className="error-text">
                      {name}
                    </li>
                  ))}
                </ul>
                <MissingCardActions
                  count={atDpiCards.length}
                  fixing={fixing?.kind ?? null}
                  disabled={fixBusy || serverUnavailable}
                  onDownload={() => void fixCards("download", atDpiCards)}
                  onUpscale={() => void fixCards("upscale", atDpiCards)}
                />
              </>
            )}
            <OriginalsFallbackNote names={previewQuery.data.from_originals} />
          </div>
        ) : null}

        {!serverUnavailable && !serverTooOld && entries.length > 0 && (
          <div style={{ marginTop: 14 }}>
            {/* Checking the flip edge here costs nothing; checking it on
                the printer costs a sheet of cardstock. */}
            {layout.back_printing && (
              <div className="summary-row" style={{ marginBottom: 8 }} data-tour="pdf-preview-side" data-tour-fit>
                <button
                  className={previewSide === "front" ? "btn-primary" : "btn-sm"}
                  onClick={() => setPreviewSideChoice("front")}
                >
                  Front of page 1
                </button>
                <button
                  className={previewSide === "back" ? "btn-primary" : "btn-sm"}
                  onClick={() => setPreviewSideChoice("back")}
                >
                  Back of page 1
                </button>
              </div>
            )}
            {pagePreviewQuery.isLoading ? (
              <p className="hint">Loading page preview…</p>
            ) : pagePreviewQuery.isError ? (
              <p className="error-text">
                Couldn&apos;t load page preview:{" "}
                {pagePreviewQuery.error instanceof Error
                  ? pagePreviewQuery.error.message
                  : String(pagePreviewQuery.error)}
              </p>
            ) : pagePreviewQuery.data && pagePreviewQuery.data.slots.length > 0 ? (
              <>
                {/* A warning, never a block — see gridOverflows above. */}
                {gridOverflows && preview && (
                  <p className="error-text" style={{ marginBottom: 8 }}>
                    <strong>
                      Your {layout.cols}×{layout.rows} grid is{" "}
                      {preview.grid_w_mm.toFixed(0)}×{preview.grid_h_mm.toFixed(0)}mm,
                      larger than the {preview.page_w_mm.toFixed(0)}×
                      {preview.page_h_mm.toFixed(0)}mm page.
                    </strong>{" "}
                    Cards will run off the edge — use fewer rows or columns, or the
                    other orientation.
                  </p>
                )}
                {registrationConflict && !conflictIgnored && (
                  <div className="dismissable" style={{ marginBottom: 8 }}>
                    <p className="error-text" style={{ margin: 0 }}>
                      <strong>
                        Cards overlap the registration marks&apos; keep-out zones (hatched in
                        the preview).
                      </strong>{" "}
                      The cutter may fail to read the marks — use fewer rows or columns, add
                      spacing, or nudge the grid with the offsets.
                    </p>
                    <button
                      className="dismiss-x"
                      aria-label="Ignore this warning"
                      onClick={() => setConflictIgnored.mutate(true)}
                      title="Stop showing this warning. Many people cut sheets like this without trouble."
                    >
                      {/* Same inline-SVG convention as the dropzone icons:
                          stroked in currentColor so it takes the button's
                          (warning) colour. */}
                      <svg
                        width="14"
                        height="14"
                        viewBox="0 0 24 24"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="2.25"
                        strokeLinecap="round"
                        aria-hidden="true"
                      >
                        <line x1="6" y1="6" x2="18" y2="18" />
                        <line x1="18" y1="6" x2="6" y2="18" />
                      </svg>
                    </button>
                  </div>
                )}
                <div data-tour="pdf-page-preview">
                  <PdfPagePreview preview={pagePreviewQuery.data} />
                </div>
              </>
            ) : null}
          </div>
        )}

        <div className="summary-row" data-tour="pdf-download" data-tour-fit>
          <SplitButton
            primary
            openUp
            menuLabel="More output formats"
            onClick={() => generate("pdf")}
            // An older server makes the PDF only: no menu to offer.
            options={pageImagesSupported ? IMAGE_OUTPUTS : []}
            onPick={(key) => generate(key as PrintOutput)}
            disabled={
              downloading ||
              fetchingOriginals ||
              entries.length === 0 ||
              serverUnavailable ||
              serverTooOld ||
              previewQuery.data?.missing_back_image === true
            }
            title={
              serverUnavailable
                ? "Generation server is unreachable"
                : serverTooOld
                  ? `This server needs to be v${BACK_PRINTING_MIN_SERVER_VERSION} or newer`
                  : previewQuery.data?.missing_back_image
                  ? "Pick a back image on the Backs tab, or turn back printing off"
                  : pageImagesSupported
                    ? "Generate the PDF. The ▾ makes the same pages as JPG or PNG images instead, at the Export DPI: into a folder you pick, or as one ZIP."
                    : undefined
            }
            label={
              fetchingOriginals
                ? "Downloading Originals…"
                : downloading
                  ? "Generating…"
                  : "Generate PDF"
            }
          />
          {askMissing && (
            <ConfirmDialog
              title="Some Cards Can't Print Yet"
              tone="primary"
              confirmLabel="Download Originals"
              onConfirm={() => void downloadThenPrint(askMissing)}
              secondaryLabel="Print What I Have"
              onSecondary={() => {
                setAskMissing(null);
                void handleGenerate(askMissing);
              }}
              onCancel={() => setAskMissing(null)}
            >
              {unprintableCount} card(s) have no image to print and would be left out of{" "}
              {askMissing === "pdf" ? "this PDF" : "these pages"}. Download their originals first
              and then print, or print without them.
            </ConfirmDialog>
          )}
          {savePages && (
            <PrintSaveDialog
              what={savePages.what}
              defaultFileName={projectName || defaultPdfBasename()}
              memoryKey={projectTag ?? ""}
              fetchNames={savePages.fetchNames}
              onSave={(choice) => savePages.settle(choice)}
              onCancel={() => savePages.settle(null)}
            />
          )}
          {cutterSupported && (
            <div className="export-btn-stack">
              <button
                data-tour="pdf-cut-file"
                onClick={() => handleCutFileDownload()}
                disabled={downloading || serverUnavailable || serverTooOld}
                title={
                  (cutterOn
                    ? "An SVG of every card's trim box, in the cutter's orientation, for import into Silhouette Studio. It carries no registration marks: turn on Studio's own in Page Setup."
                    : "An SVG of every card's trim box, no registration marks, in the page's own frame — for cutters that cut against the mat, like Cricut: print the sheet, load it square in the mat's corner, and import this file.") +
                  (cutFilePerSheet ? ` ${ALPHA_CUT_FILE_NOTE}.` : "")
                }
              >
                {cutFilePerSheet ? "Download cut files (ZIP)" : "Download cut file (SVG)"}
              </button>
              {cutFilePerSheet && <p className="hint export-btn-note">{ALPHA_CUT_FILE_NOTE}</p>}
            </div>
          )}
        </div>
      </main>
    </div>
  );
}

/** How often the PDF tab checks on the downloads and upscales it queued. */
const TASK_POLL_MS = 2000;
/** How long Download Originals waits for its downloads before printing
 *  what has landed. */
const ORIGINALS_WAIT_MS = 10 * 60_000;

/** The Decklist's Download and Upscale, under a list of cards the PDF
 *  leaves out, for just those cards. */
function MissingCardActions(props: {
  count: number;
  fixing: "download" | "upscale" | null;
  disabled: boolean;
  onDownload: () => void;
  onUpscale: () => void;
}) {
  const { count, fixing, disabled, onDownload, onUpscale } = props;
  if (count === 0) return null;
  const these = count === 1 ? "this card" : `these ${count} cards`;
  return (
    <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
      <button
        onClick={onDownload}
        disabled={disabled}
        title={`Download the ~300 DPI Scryfall originals of ${these}, without upscaling`}
      >
        {fixing === "download" ? "Downloading…" : "Download"}
      </button>
      <button
        onClick={onUpscale}
        disabled={disabled}
        title={`Upscale ${these} to the selected DPIs`}
      >
        {fixing === "upscale" ? "Upscaling…" : "Upscale"}
      </button>
    </div>
  );
}
