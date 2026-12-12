import { useSyncExternalStore } from "react";
import { waitForServerReady } from "./config";
import {
  invokeCancelDownload,
  invokeDownloadToPath,
  invokePickFolder,
  invokePickSavePath,
  isTauri,
  listenDownloadProgress,
} from "./tauri";

// Global single-flight lock across every download (PDF exports in
// PdfPage.tsx, per-image downloads in DecklistPage.tsx) — not just a UX
// nicety. Overlapping native-dialog invocations exhaust Tauri's shared
// async-runtime worker pool (see main.rs::pick_save_path's own comment
// for the full mechanism), after which the whole app appears to hang with
// no error — downloads "sitting in a weird loop" is exactly that
// pool-exhaustion symptom. DownloadProgressModal (mounted once in
// App.tsx) renders whenever this is non-null; its full-screen overlay
// physically blocks clicks from reaching another download button while
// shown, and runDownload itself refuses a second concurrent call as a
// defensive backstop in case something bypasses the modal.
//
// The lock is held for the whole operation, from the click onward. Two
// phases are worth distinguishing because they're slow for different
// reasons and measured by different machinery: a server-side PDF render
// costs ~0.7s per unique card image and is polled over HTTP, while the
// transfer is byte progress pushed from Rust. Both feed one bar.
export type DownloadPhase =
  | { kind: "preparing" }
  | {
      kind: "rendering";
      label: string;
      completed: number;
      total: number;
      /** What is being counted; "Card image" unless said otherwise. */
      unit?: string;
    }
  | { kind: "transferring"; downloaded: number; total: number | null }
  | {
      /** The work is done and saved; the modal stays up to say so until
       *  the user dismisses it (dismissDownload). Only for a caller that
       *  asked — see DownloadCompletion. */
      kind: "complete";
      title: string;
      /** The file names written, in order. */
      files: string[];
      /** Where they went; null in a plain browser, which has no say. */
      folder: string | null;
      /** The one file's full path, when it is one file. */
      path: string | null;
      /** What the view can offer: open the PDF, show the file in its
       *  folder, or open the folder of files. null offers nothing. */
      open: "pdf" | "reveal" | "folder" | null;
    };

/** Asks runDownload / runFolderDownload to end on a "complete" view
 *  instead of closing the modal: for the long jobs someone walks away
 *  from, and the quick ones that would otherwise flash past. A download
 *  without this closes on its own, as a single card image should. */
export interface DownloadCompletion {
  /** "Generation Complete", "Export Complete". */
  title: string;
  /** For a single file: offer to open it (a PDF) or to show it in its
   *  folder. A folder of files always offers the folder. */
  open?: "pdf" | "reveal";
}

export interface DownloadStatus {
  filename: string;
  phase: DownloadPhase;
  /** Present only while the operation is actually abortable. */
  cancel?: () => void;
}

let downloadStatus: DownloadStatus | null = null;
let listeners: Array<() => void> = [];

function notify(): void {
  for (const listener of listeners) listener();
}

export function getDownloadStatus(): DownloadStatus | null {
  return downloadStatus;
}

export function subscribeDownloadStatus(callback: () => void): () => void {
  listeners.push(callback);
  return () => {
    listeners = listeners.filter((l) => l !== callback);
  };
}

export function useDownloadStatus(): DownloadStatus | null {
  return useSyncExternalStore(subscribeDownloadStatus, getDownloadStatus);
}

/** A card's name as part of a downloaded file's name: every character a
 *  filename cannot carry becomes "_", so "Bolas's Citadel" never tries to
 *  write a quote. */
export function slugForFilename(name: string): string {
  return name.replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^_+|_+$/g, "") || "card";
}

/** Update the live download's phase. No-op once the download has ended,
 *  so a late poll/event can't resurrect a finished modal. */
export function setDownloadPhase(phase: DownloadPhase): void {
  if (!downloadStatus) return;
  downloadStatus = { ...downloadStatus, phase };
  notify();
}

/** Close the modal's "complete" view, releasing the lock it was still
 *  holding. Nothing else may end a download: while work is running the
 *  modal is deliberately undismissable. */
export function dismissDownload(): void {
  if (downloadStatus?.phase.kind !== "complete") return;
  downloadStatus = null;
  notify();
}

/** The name the modal shows, once the save dialog has settled it. */
export function setDownloadFilename(filename: string): void {
  if (!downloadStatus) return;
  downloadStatus = { ...downloadStatus, filename };
  notify();
}

/** Last path segment, for either separator — the path comes from the
 *  native save dialog, so it is Windows-shaped on Windows. */
function basename(path: string): string {
  const cut = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  return cut === -1 ? path : path.slice(cut + 1);
}

/** Everything before the last path segment; "" if there is none. */
function dirname(path: string): string {
  const cut = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  return cut <= 0 ? path.slice(0, cut + 1) : path.slice(0, cut);
}

/** End a successful download on the complete view. The status — and so
 *  the single-flight lock — outlives the function that called this, until
 *  dismissDownload; the overlay is still up, so nothing can start. */
function showComplete(phase: Extract<DownloadPhase, { kind: "complete" }>): void {
  if (!downloadStatus) return;
  downloadStatus = { filename: downloadStatus.filename, phase };
  notify();
}

export function setDownloadCancel(cancel: (() => void) | undefined): void {
  if (!downloadStatus) return;
  downloadStatus = { ...downloadStatus, cancel };
  notify();
}

export interface DownloadSource {
  /** Absolute URL on the generation server. */
  url: string;
  /** When present, sent as a JSON POST body instead of issuing a GET. */
  body?: unknown;
}

/** Thrown when the user cancels; callers treat it as a normal outcome
 *  rather than an error to display. */
export class DownloadCanceled extends Error {
  constructor() {
    super("Download canceled");
    this.name = "DownloadCanceled";
  }
}

// Plain-browser path (`npm run dev` without Tauri). Inside Tauri this is
// never used: the HTML `download` attribute isn't reliably honored by
// WKWebView (a static image link navigated to the image instead of
// saving it; a blob-URL PDF link did nothing at all), and more
// importantly the bytes should never enter the webview in the first
// place — see main.rs::download_to_path.
async function downloadViaBrowser(source: DownloadSource, filename: string): Promise<void> {
  const resp = await fetch(source.url, {
    method: source.body === undefined ? "GET" : "POST",
    headers: source.body === undefined ? undefined : { "Content-Type": "application/json" },
    body: source.body === undefined ? undefined : JSON.stringify(source.body),
  });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(detail || `${resp.status} ${resp.statusText}`);
  }
  const blob = await resp.blob();

  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

let nextDownloadId = 0;

/**
 * Download to a user-chosen location, holding the global single-flight
 * lock for the whole operation and driving the progress modal.
 *
 * `prepare` runs after the save location is chosen but before the
 * transfer — that's where a PDF export does its server-side render (and
 * reports "rendering" progress), returning the URL to actually fetch.
 * Asking for the location first means the user can walk away instead of
 * being interrupted by a dialog once the render finally finishes.
 *
 * `options.path` is where to save when the caller has already asked (the
 * Print tab's own save dialog): the OS Save dialog is skipped, and
 * whatever is at that path is replaced — the caller's dialog is what
 * warned about that. `options.complete` ends a successful download on
 * the complete view (see DownloadCompletion) instead of closing.
 *
 * Throws DownloadCanceled if the user aborts; resolves normally when they
 * dismiss the save dialog.
 */
export async function runDownload(
  filename: string,
  source: DownloadSource | (() => Promise<DownloadSource>),
  options: { path?: string; complete?: DownloadCompletion } = {},
): Promise<void> {
  if (downloadStatus) {
    throw new Error(
      `A download (${downloadStatus.filename}) is already in progress — wait for it to finish.`,
    );
  }
  downloadStatus = { filename, phase: { kind: "preparing" } };
  notify();

  const downloadId = `dl-${++nextDownloadId}`;
  let unlisten: (() => void) | undefined;
  let completed = false;
  const { complete } = options;
  try {
    await waitForServerReady();

    if (!isTauri()) {
      const resolved = typeof source === "function" ? await source() : source;
      await downloadViaBrowser(resolved, filename);
      if (complete) {
        showComplete({
          kind: "complete",
          title: complete.title,
          files: [filename],
          folder: null,
          path: null,
          open: null,
        });
        completed = true;
      }
      return;
    }

    const path = options.path ?? (await invokePickSavePath(filename));
    if (path == null) return; // dismissed the save dialog — not an error
    // `filename` was only the save dialog's suggestion; the user may have
    // renamed it there. The modal shows what is actually being written.
    setDownloadFilename(basename(path));

    const resolved = typeof source === "function" ? await source() : source;

    setDownloadPhase({ kind: "transferring", downloaded: 0, total: null });
    setDownloadCancel(() => {
      void invokeCancelDownload(downloadId);
    });
    unlisten = await listenDownloadProgress((e) => {
      if (e.id !== downloadId) return;
      setDownloadPhase({
        kind: "transferring",
        downloaded: e.downloaded,
        total: e.total,
      });
    });

    const saved = await invokeDownloadToPath({
      url: resolved.url,
      path,
      downloadId,
      body: resolved.body,
    });
    if (!saved) throw new DownloadCanceled();
    if (complete) {
      showComplete({
        kind: "complete",
        title: complete.title,
        files: [basename(path)],
        folder: dirname(path),
        path,
        open: complete.open ?? null,
      });
      completed = true;
    }
  } finally {
    unlisten?.();
    if (!completed) {
      downloadStatus = null;
      notify();
    }
  }
}

/** One file of a multi-file export: where to fetch it, and its name in
 *  the chosen folder. */
export interface FolderDownloadFile {
  url: string;
  filename: string;
}

/** `filename` inside `folder`, with the separator the folder's own path
 *  uses — it comes from the native dialog, so it is Windows-shaped on
 *  Windows. */
export function joinPath(folder: string, filename: string): string {
  const separator = folder.includes("\\") && !folder.includes("/") ? "\\" : "/";
  return folder.endsWith(separator) ? folder + filename : folder + separator + filename;
}

/**
 * runDownload for an export that is several files: ask for a folder, run
 * `prepare` (the server-side render, reporting its own progress), then
 * save each file it returns into that folder under its own name. Same
 * single-flight lock and progress modal; the folder is asked for first for
 * the same reason the save location is.
 *
 * A file already in the folder under the same name is replaced without
 * asking here — a folder dialog has no overwrite prompt. A caller that
 * minds asks first and passes the `folder` it settled on, which skips the
 * dialog (the Print tab's PrintSaveDialog does both).
 * `label` names the export in the modal until the folder is known.
 *
 * `finished` runs once the files are saved or the attempt is abandoned
 * (only after `prepare` resolved), for telling the server it can drop
 * them. Throws DownloadCanceled if the user aborts; resolves normally
 * when they dismiss the folder dialog.
 */
export async function runFolderDownload(
  label: string,
  prepare: () => Promise<FolderDownloadFile[]>,
  finished?: () => void,
  chosenFolder?: string,
  complete?: DownloadCompletion,
): Promise<void> {
  if (downloadStatus) {
    throw new Error(
      `A download (${downloadStatus.filename}) is already in progress — wait for it to finish.`,
    );
  }
  downloadStatus = { filename: label, phase: { kind: "preparing" } };
  notify();

  let prepared = false;
  let completed = false;
  try {
    await waitForServerReady();

    let folder: string | null = null;
    if (isTauri()) {
      folder = chosenFolder ?? (await invokePickFolder());
      if (folder == null) return; // dismissed the folder dialog — not an error
      setDownloadFilename(basename(folder.replace(/[\\/]+$/, "")) || folder);
    }

    const files = await prepare();
    prepared = true;

    let canceled = false;
    let activeId: string | null = null;
    setDownloadCancel(() => {
      canceled = true;
      if (activeId != null) void invokeCancelDownload(activeId);
    });
    for (const [index, file] of files.entries()) {
      if (canceled) throw new DownloadCanceled();
      setDownloadPhase({
        kind: "rendering",
        label: "Saving…",
        unit: "File",
        completed: index,
        total: files.length,
      });
      if (folder == null) {
        // Plain browser (`npm run dev`): no folder to write into, so each
        // file goes through the browser's own downloads.
        await downloadViaBrowser({ url: file.url }, file.filename);
        continue;
      }
      activeId = `dl-${++nextDownloadId}`;
      let saved: boolean;
      try {
        saved = await invokeDownloadToPath({
          url: file.url,
          path: joinPath(folder, file.filename),
          downloadId: activeId,
        });
      } catch (err) {
        // Say which file, and that the earlier ones are there: a full
        // disk or a read-only folder stops partway.
        const reason = err instanceof Error ? err.message : String(err);
        throw new Error(
          `Couldn't save ${file.filename} (${index} of ${files.length} saved): ${reason}`,
        );
      }
      if (!saved) throw new DownloadCanceled();
    }
    if (complete) {
      showComplete({
        kind: "complete",
        title: complete.title,
        files: files.map((file) => file.filename),
        folder,
        path: null,
        open: folder == null ? null : "folder",
      });
      completed = true;
    }
  } finally {
    if (prepared) finished?.();
    if (!completed) {
      downloadStatus = null;
      notify();
    }
  }
}
