import { useEffect, useRef, useState } from "react";

import { projectApi } from "../api/project";
import { invokeExistingFiles, invokePickFolder, isTauri } from "../tauri";
import ModalOverlay from "./ModalOverlay";

export interface PrintSaveChoice {
  /** What the files are named after; "" means the project's own name. */
  fileName: string;
  folder: string;
  /** The files that will be written into `folder`, as shown. */
  files: string[];
}

export interface PrintSaveDialogProps {
  /** What is being saved: "PDF", "JPG Pages", "PNG Pages ZIP". */
  what: string;
  /** The name offered the first time: the project's. */
  defaultFileName: string;
  /** Whose file name this is — the project. The name typed for one of a
   *  project's outputs is offered for its others. */
  memoryKey: string;
  /** The files a render under `fileName` would write into the folder: one
   *  for a PDF or a ZIP, one per page otherwise. Asked of the server (it
   *  cleans the name, and knows the page count and the back pages) each
   *  time the name changes; a rejection's message is shown instead. */
  fetchNames: (fileName: string) => Promise<string[]>;
  onSave: (choice: PrintSaveChoice) => void;
  onCancel: () => void;
}

// The folder last chosen (backed by SQLite app_settings across restarts,
// with `lastFolder` as an instant in-session cache) and each project's
// file name for the session — whichever output asks. That is the point of
// one dialog for all of them: a PDF, then the same sheet as PNGs, lands
// beside it under the same name without choosing either again.
let lastFolder: string | null = null;
const lastFileNames = new Map<string, string>();

const NAME_DEBOUNCE_MS = 250;

// The Print tab's one "save as" for every Generate option. It began with
// page images saved into a folder — a save of several files, which no OS
// dialog models: a Save dialog names one file and asks about replacing
// that one, a folder picker asks nothing at all, so the pages used to
// land on top of the last export's without a word. The PDF and the ZIPs
// could have kept the OS Save dialog, but then each output had its own
// idea of the name and the folder. Here they share both: what the files
// are called, where they go, the names that will be written, and which of
// those are already there. It comes up before the render, like every
// other "where to?" in the app, so nobody waits minutes to then be asked.
export default function PrintSaveDialog({
  what,
  defaultFileName,
  memoryKey,
  fetchNames,
  onSave,
  onCancel,
}: PrintSaveDialogProps) {
  const [fileName, setFileName] = useState(lastFileNames.get(memoryKey) ?? defaultFileName);
  const [folder, setFolder] = useState<string | null>(lastFolder);
  const [names, setNames] = useState<string[] | null>(null);
  const [namesError, setNamesError] = useState<string | null>(null);
  // null while unknown (no folder, no names yet, or the check in flight).
  const [existing, setExisting] = useState<string[] | null>(null);
  const [choosing, setChoosing] = useState(false);

  useEffect(() => {
    if (lastFolder != null || !isTauri()) return;
    let stale = false;
    projectApi
      .getPrintSaveFolder()
      .then((saved) => {
        if (stale || saved == null) return;
        lastFolder = saved;
        setFolder((current) => current ?? saved);
      })
      .catch(() => {});
    return () => {
      stale = true;
    };
  }, []);

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") onCancel();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onCancel]);

  // The names for what is typed. Held in a ref so a parent re-render
  // handing down a new closure doesn't restart the debounce.
  const fetchNamesRef = useRef(fetchNames);
  fetchNamesRef.current = fetchNames;
  useEffect(() => {
    let stale = false;
    setNames(null);
    setNamesError(null);
    const timer = setTimeout(() => {
      fetchNamesRef.current(fileName.trim()).then(
        (files) => {
          if (!stale) setNames(files);
        },
        (err: unknown) => {
          if (!stale) setNamesError(err instanceof Error ? err.message : String(err));
        },
      );
    }, NAME_DEBOUNCE_MS);
    return () => {
      stale = true;
      clearTimeout(timer);
    };
  }, [fileName]);

  // Which of them the folder already holds.
  useEffect(() => {
    let stale = false;
    setExisting(null);
    if (folder == null || names == null) return;
    invokeExistingFiles(folder, names).then(
      (found) => {
        if (!stale) setExisting(found);
      },
      // An unreadable folder isn't this check's to report: the save will
      // say why it failed. Don't block on it.
      () => {
        if (!stale) setExisting([]);
      },
    );
    return () => {
      stale = true;
    };
  }, [folder, names]);

  async function chooseFolder() {
    setChoosing(true);
    try {
      const picked = await invokePickFolder(folder);
      if (picked != null) {
        setFolder(picked);
        // Remembered as soon as it is chosen, not only on Save: cancelling
        // to change a setting and coming back shouldn't cost the folder.
        lastFolder = picked;
        if (isTauri()) {
          void projectApi.setPrintSaveFolder(picked).catch(() => {});
        }
      }
    } finally {
      setChoosing(false);
    }
  }

  const ready = folder != null && names != null && existing != null;
  const replacing = existing != null && existing.length > 0;

  function save() {
    if (!ready || folder == null || names == null) return;
    onSave({ fileName: fileName.trim(), folder, files: names });
  }

  return (
    // No backdrop dismissal while the native folder dialog is up: the
    // click that closes it can land on the backdrop.
    <ModalOverlay onClick={choosing ? undefined : onCancel}>
      <form
        className="modal modal-sm"
        onClick={(e) => e.stopPropagation()}
        onSubmit={(e) => {
          e.preventDefault();
          save();
        }}
      >
        <div className="modal-head">
          <span className="modal-title">Save {what}</span>
        </div>

        <div className="field-group">
          <label className="field">
            <span>File Name</span>
            <input
              type="text"
              autoFocus
              value={fileName}
              maxLength={120}
              placeholder={defaultFileName}
              onChange={(e) => {
                setFileName(e.target.value);
                // Like the folder: kept as it is typed, Save or not.
                lastFileNames.set(memoryKey, e.target.value);
              }}
            />
          </label>

          <div className="field">
            <span>Folder</span>
            <div className="save-pages-folder">
              <span className={folder ? "save-pages-path" : "save-pages-path empty"} title={folder ?? undefined}>
                {folder ?? "No folder chosen"}
              </span>
              <button type="button" className="btn-sm" disabled={choosing} onClick={() => void chooseFolder()}>
                Choose…
              </button>
            </div>
          </div>

          <div className="save-pages-preview" aria-live="polite">
            {namesError != null ? (
              <span className="save-pages-error">{namesError}</span>
            ) : names == null ? (
              <span>Working out the file names…</span>
            ) : names.length === 1 ? (
              <span>
                Saves <code>{names[0]}</code>
              </span>
            ) : (
              <span>
                Saves {names.length} files: <code>{names[0]}</code> to{" "}
                <code>{names[names.length - 1]}</code>
              </span>
            )}
          </div>

          {replacing && names != null && (
            <div className="save-pages-warn" role="alert">
              {existing.length === names.length
                ? names.length === 1
                  ? "This file is already in the folder and will be replaced."
                  : `All ${names.length} of these files are already in the folder and will be replaced.`
                : `${existing.length} of these ${names.length} files ${
                    existing.length === 1 ? "is" : "are"
                  } already in the folder and will be replaced.`}{" "}
              Change the file name to keep {existing.length === 1 ? "it" : "them"}.
            </div>
          )}
        </div>

        <div className="modal-actions" style={{ marginTop: 16 }}>
          <button type="button" onClick={onCancel}>
            Cancel
          </button>
          <button type="submit" className={replacing ? "btn-danger" : "btn-primary"} disabled={!ready}>
            {replacing ? "Replace" : "Save"}
          </button>
        </div>
      </form>
    </ModalOverlay>
  );
}
