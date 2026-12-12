import { useEffect } from "react";

import { dismissDownload, useDownloadStatus, type DownloadPhase } from "../download";
import { invokeOpenDirectory, invokeOpenFile, invokeRevealInFolder } from "../tauri";
import { toast } from "../toasts";
import ModalOverlay from "./ModalOverlay";

type ProgressPhase = Exclude<DownloadPhase, { kind: "complete" }>;
type CompletePhase = Extract<DownloadPhase, { kind: "complete" }>;

function formatMb(bytes: number): string {
  return (bytes / 1048576).toFixed(1);
}

/** Label + 0..1 fraction (null = indeterminate) for the current phase. */
function describe(phase: ProgressPhase): { title: string; detail: string; fraction: number | null } {
  switch (phase.kind) {
    case "preparing":
      return { title: "Preparing…", detail: "Getting ready", fraction: null };
    case "rendering":
      return {
        // Named by the caller: a PDF sheet and a re-rendered ZIP export
        // both spend this phase on per-image work, but they aren't the
        // same thing to the person watching.
        title: phase.label,
        detail: `${phase.unit ?? "Card image"} ${phase.completed} of ${phase.total}`,
        // Guard against a zero denominator rather than rendering NaN.
        fraction: phase.total > 0 ? phase.completed / phase.total : null,
      };
    case "transferring":
      return {
        title: "Downloading…",
        detail:
          phase.total != null
            ? `${formatMb(phase.downloaded)} of ${formatMb(phase.total)} MB`
            : `${formatMb(phase.downloaded)} MB`,
        // No content-length means no honest denominator — fall back to an
        // indeterminate bar instead of inventing one.
        fraction: phase.total != null && phase.total > 0 ? phase.downloaded / phase.total : null,
      };
  }
}

// Mounted once in App.tsx. Its job is preventing the exact bug
// main.rs::pick_save_path's own comment describes — overlapping downloads
// exhausting Tauri's shared async worker pool, which read to a user as
// "the app crashed with no error" — while giving the long waits something
// to show. A PDF export spends ~0.7s per unique card image server-side
// before any bytes exist, so without this the app looks hung for tens of
// seconds. No onClick on the overlay: dismissing it would unblock the UI
// while the work is still running, which is the thing being prevented.
// Cancel is the deliberate way out, and only appears when the current
// phase can actually be aborted.
//
// A caller can ask for the modal to end on a "complete" view rather than
// vanish (download.ts::DownloadCompletion): a one-page job is over before
// its progress bar has been read, and a long one finishes while nobody is
// looking. That view is the one part of this modal that can be dismissed —
// the work is done, so there is nothing left to protect.
export default function DownloadProgressModal() {
  const status = useDownloadStatus();
  const complete = status?.phase.kind === "complete";

  useEffect(() => {
    if (!complete) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") dismissDownload();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [complete]);

  if (!status) return null;
  if (status.phase.kind === "complete") return <CompleteView phase={status.phase} />;

  const { title, detail, fraction } = describe(status.phase);

  return (
    <ModalOverlay>
      <div className="modal modal-sm" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <span className="modal-title">{title}</span>
        </div>
        <p className="hint">
          <strong>{status.filename}</strong>
        </p>
        <div
          className={`progress${fraction == null ? " progress-indeterminate" : ""}`}
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={fraction == null ? undefined : Math.round(fraction * 100)}
        >
          <div
            className="progress-fill"
            style={fraction == null ? undefined : { width: `${Math.round(fraction * 100)}%` }}
          />
        </div>
        <p className="hint">
          {detail}
          {fraction != null && ` · ${Math.round(fraction * 100)}%`}
        </p>
        {status.cancel && (
          <div className="modal-actions">
            <button className="btn-sm" onClick={status.cancel}>
              Cancel
            </button>
          </div>
        )}
      </div>
    </ModalOverlay>
  );
}

/** Do the thing a button offers, then close: the user has gone to look at
 *  the result. If the OS can't (no app for PDFs, the file moved), say so
 *  and leave the view up — its other buttons may still help. */
async function openThenDismiss(action: () => Promise<void>) {
  try {
    await action();
    dismissDownload();
  } catch (err) {
    toast(err instanceof Error ? err.message : String(err), "err", { key: "download-open" });
  }
}

function CompleteView({ phase }: { phase: CompletePhase }) {
  const { files, folder, path, open } = phase;
  const first = files[0];
  const last = files[files.length - 1];
  // The primary button is the one that shows the result; Done when there
  // is nothing to show it with (a plain browser).
  const primary: "open" | "reveal" | "folder" | "done" =
    open === "pdf" ? "open" : open === "reveal" ? "reveal" : open === "folder" ? "folder" : "done";

  return (
    <ModalOverlay onClick={dismissDownload}>
      <div className="modal modal-sm" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <span className="modal-title">{phase.title}</span>
        </div>
        <p className="download-complete-files">
          {files.length === 1 ? (
            <strong>{first}</strong>
          ) : (
            <>
              <strong>{files.length} Files</strong>
              <span className="hint">
                {first} to {last}
              </span>
            </>
          )}
        </p>
        {folder && (
          <p className="save-pages-path download-complete-folder" title={folder}>
            {folder}
          </p>
        )}
        <div className="modal-actions">
          {path != null && open != null && (
            <button
              className={primary === "reveal" ? "btn-primary" : undefined}
              autoFocus={primary === "reveal"}
              onClick={() => void openThenDismiss(() => invokeRevealInFolder(path))}
            >
              Show In Folder
            </button>
          )}
          {path != null && open === "pdf" && (
            <button
              className="btn-primary"
              autoFocus
              onClick={() => void openThenDismiss(() => invokeOpenFile(path))}
            >
              Open PDF
            </button>
          )}
          {folder != null && open === "folder" && (
            <button
              className="btn-primary"
              autoFocus
              onClick={() => void openThenDismiss(() => invokeOpenDirectory(folder))}
            >
              Open Folder
            </button>
          )}
          <button
            className={primary === "done" ? "btn-primary" : undefined}
            autoFocus={primary === "done"}
            onClick={dismissDownload}
          >
            Done
          </button>
        </div>
      </div>
    </ModalOverlay>
  );
}
