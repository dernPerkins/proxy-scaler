import { useEffect, useRef, useState } from "react";

import { invokeExistingFiles, invokePickFolder } from "../tauri";
import ModalOverlay from "./ModalOverlay";

export interface SavePageImagesChoice {
  /** What the files are named after; "" means the project's own name. */
  fileName: string;
  folder: string;
}

export interface SavePageImagesDialogProps {
  /** "JPG" or "PNG", for the title. */
  formatLabel: string;
  /** The name offered: the project's. */
  defaultFileName: string;
  /** The file names a render under `fileName` would write. Asked of the
   *  server (it knows the page count and the back pages) each time the
   *  name changes; a rejection's message is shown in place of the names. */
  fetchNames: (fileName: string) => Promise<string[]>;
  onSave: (choice: SavePageImagesChoice) => void;
  onCancel: () => void;
}

// The folder last saved into, offered again next time. For the session
// only: the app keeps nothing in the webview's storage, and a folder is
// not worth a setting.
let lastFolder: string | null = null;

const NAME_DEBOUNCE_MS = 250;

// Saving page images into a folder is a save of several files, which no
// OS dialog models: a Save dialog names one file and asks about replacing
// that one, a folder picker asks nothing at all — so the pages used to
// land on top of the last export's without a word. This is the Save dialog
// for the several-file case: what they are called, where they go, the
// names that will be written, and which of those are already there. It
// comes up before the render, like every other "where to?" in the app, so
// nobody waits minutes to then be asked.
export default function SavePageImagesDialog({
  formatLabel,
  defaultFileName,
  fetchNames,
  onSave,
  onCancel,
}: SavePageImagesDialogProps) {
  const [fileName, setFileName] = useState(defaultFileName);
  const [folder, setFolder] = useState<string | null>(lastFolder);
  const [names, setNames] = useState<string[] | null>(null);
  const [namesError, setNamesError] = useState<string | null>(null);
  // null while unknown (no folder, no names yet, or the check in flight).
  const [existing, setExisting] = useState<string[] | null>(null);
  const [choosing, setChoosing] = useState(false);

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
      const picked = await invokePickFolder();
      if (picked != null) {
        setFolder(picked);
        // Remembered as soon as it is chosen, not only on Save: cancelling
        // to change a setting and coming back shouldn't cost the folder.
        lastFolder = picked;
      }
    } finally {
      setChoosing(false);
    }
  }

  const ready = folder != null && names != null && existing != null;
  const replacing = existing != null && existing.length > 0;

  function save() {
    if (!ready || folder == null) return;
    onSave({ fileName: fileName.trim(), folder });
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
          <span className="modal-title">Save {formatLabel} Pages</span>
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
              onChange={(e) => setFileName(e.target.value)}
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
