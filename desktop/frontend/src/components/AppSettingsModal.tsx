// App Settings: client-side, app-wide preferences, opened from the gear in
// the tab bar's right-hand cluster. Only settings that belong to this
// machine's client live here. Anything that depends on the connected
// generation server (server switcher, card database, directories, upscale
// settings, danger zone) stays in the Decklist sidebar, so switching
// servers updates it where the user expects.
import { useEffect, useState } from "react";
import {
  type DebugLogLevel,
  getDebugLogLevel,
  getDebugMode,
  openLogFolder,
  setDebugLogLevel,
  setDebugMode,
} from "../debugLog";
import { projectApi, type SettingsBackupInfo } from "../api/project";
import { useDecklistPanels } from "../decklistPanels";
import { useImageCacheSetting } from "../imageOrigin";
import { usePowerUserMode } from "../powerUserMode";
import { isTauri } from "../tauri";
import { getUpdateCheckEnabled, setUpdateCheckEnabled } from "../update";
import ConfirmDialog from "./ConfirmDialog";
import ModalOverlay from "./ModalOverlay";
import SelectMenu from "./SelectMenu";

// The off switch for the boot-time update check (UpdatePrompt.tsx reads
// the same setting before calling check_for_update). Tauri-only: in a
// plain browser tab there's no check to disable. Reads as unchecked until
// the setting loads — a wrong-for-a-frame checkbox beats an on-by-default
// flash for people who turned it off.
function UpdateCheckToggle() {
  const [enabled, setEnabled] = useState(false);
  useEffect(() => {
    getUpdateCheckEnabled()
      .then(setEnabled)
      .catch(() => setEnabled(true));
  }, []);
  if (!isTauri()) return null;
  return (
    <label className="check">
      <input
        type="checkbox"
        checked={enabled}
        onChange={(e) => {
          const next = e.target.checked;
          setEnabled(next);
          // Best-effort, same reasoning as skipThisVersion: a failed
          // write just means the old behavior next launch.
          void setUpdateCheckEnabled(next).catch(() => {});
        }}
      />
      Check For Updates At Launch
    </label>
  );
}

function ImageCacheToggle() {
  const { enabled, setEnabled } = useImageCacheSetting();
  // Tauri-only like the update toggle: a plain browser tab has no
  // settings store to write to.
  if (!isTauri()) return null;
  return (
    <div className="field">
      <label className="check">
        <input
          type="checkbox"
          checked={enabled ?? true}
          disabled={enabled == null}
          onChange={(e) => setEnabled(e.target.checked)}
        />
        Use Proxy Scaler Image Cache (Recommended)
      </label>
      <p className="hint">
        When Off, sends card image requests straight to Scryfall, with no Proxy Scaler server
        in between. Images are still cached on your generation server.
      </p>
    </div>
  );
}

// The Grid view's Bulk Actions Menu (components/BulkSelect.tsx): the dock
// of icons at the bottom of the window while cards are being selected.
// Kept with the Decklist's other show/hide flags (decklistPanels.ts), so
// the dock follows the checkbox at once.
function BulkMenuToggle() {
  const panels = useDecklistPanels();
  if (!isTauri()) return null;
  return (
    <div className="field">
      <label className="check">
        <input type="checkbox" checked={!panels.bulkMenuHidden} onChange={panels.toggleBulkMenu} />
        Show Bulk Actions Menu
      </label>
      <p className="hint">
        When Off, the Grid view shows no menu at the bottom of the window while selecting cards.
        The same actions stay on a selected card's right-click menu.
      </p>
    </div>
  );
}

// Debug Mode: writes a log file for troubleshooting (see debug_log.rs and
// debugLog.ts). Off by default. Log Level picks how much goes in it: Only
// Errors (the default, what users are asked for first) or Everything.
// Rust applies a change at once to its own and the frontend's lines; the
// local server's level is decided when the server starts, hence "restart
// the app" in the hint.
function DebugModeToggle() {
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [level, setLevel] = useState<DebugLogLevel>("errors");
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    getDebugMode()
      .then(setEnabled)
      .catch(() => setEnabled(false));
    getDebugLogLevel()
      .then(setLevel)
      .catch(() => {});
  }, []);
  if (!isTauri()) return null;
  return (
    <div className="field">
      <label className="check">
        <input
          type="checkbox"
          checked={enabled ?? false}
          disabled={enabled == null}
          onChange={(e) => {
            const next = e.target.checked;
            setEnabled(next);
            setError(null);
            setDebugMode(next).catch((err: unknown) => {
              setEnabled(!next);
              setError(String(err));
            });
          }}
        />
        Debug Mode
      </label>
      {enabled && (
        <div className="field">
          <span>Log Level</span>
          <SelectMenu
            ariaLabel="Log Level"
            options={[
              { value: "errors", label: "Only Errors" },
              { value: "everything", label: "Everything" },
            ]}
            value={level}
            onChange={(value) => {
              const next = value as DebugLogLevel;
              const previous = level;
              setLevel(next);
              setError(null);
              setDebugLogLevel(next).catch((err: unknown) => {
                setLevel(previous);
                setError(String(err));
              });
            }}
          />
        </div>
      )}
      <p className="hint">
        Writes a log file to help track down problems. Turn on, choose a log level, restart the
        app, reproduce the problem, then send the newest file from the log folder. Use Everything
        only if asked.
      </p>
      <div>
        <button
          className="btn-sm"
          onClick={() => {
            setError(null);
            openLogFolder().catch((err: unknown) => setError(String(err)));
          }}
        >
          Open Log Folder
        </button>
      </div>
      {error && <p className="error-text">{error}</p>}
    </div>
  );
}

// The copy of the projects database the app took before it moved project
// settings into one JSON column (docs/adr/0013). Every project was checked
// against the old columns before that change was saved, so the copy is only
// a just-in-case: kept until the user deletes it here, and shown only while
// it exists, so there's nothing on screen once it's gone.
function SettingsBackupRow() {
  const [backup, setBackup] = useState<SettingsBackupInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!isTauri()) return;
    projectApi
      .getSettingsBackup()
      .then(setBackup)
      .catch(() => setBackup(null));
  }, []);
  if (!backup) return null;
  const size =
    backup.bytes < 1024 * 1024
      ? `${Math.max(1, Math.round(backup.bytes / 1024))} KB`
      : `${(backup.bytes / (1024 * 1024)).toFixed(1)} MB`;
  return (
    <div className="field">
      <span>Pre-Upgrade Backup · {size}</span>
      <p className="hint">
        A copy of your projects from before this version changed how project settings are saved.
        Every project was checked against it during the upgrade, so it is safe to delete.
      </p>
      <div>
        <button
          className="btn-sm"
          onClick={() => {
            setError(null);
            projectApi
              .deleteSettingsBackup()
              .then(() => setBackup(null))
              .catch((err: unknown) => setError(String(err)));
          }}
        >
          Delete Backup
        </button>
      </div>
      {error && <p className="error-text">{error}</p>}
    </div>
  );
}

function PowerUserModeToggle({
  confirming,
  setConfirming,
}: {
  confirming: boolean;
  setConfirming: (open: boolean) => void;
}) {
  const { enabled, loaded, setEnabled } = usePowerUserMode();
  return (
    <div className="field">
      <label className="check">
        <input
          type="checkbox"
          checked={enabled}
          disabled={!loaded}
          onChange={(e) => {
            if (e.target.checked) {
              setConfirming(true);
            } else {
              setEnabled(false);
            }
          }}
        />
        Power User Mode
      </label>
      <p className="hint">
        Unlocks Imported Models (user-supplied PyTorch upscale models) and customizable Target and
        Export DPIs. Turning this off hides those controls without deleting imported models or
        presets.
      </p>
      {confirming && (
        <ConfirmDialog
          title="Enable Power User Mode?"
          confirmLabel="Enable Power User Mode"
          tone="primary"
          onConfirm={() => {
            setConfirming(false);
            setEnabled(true);
          }}
          onCancel={() => setConfirming(false)}
        >
          Power User Mode enables features that are untested and may produce errors. While we
          are open to bug reports, not everything will be followed up on. PyTorch{" "}
          <code>.pth</code> / <code>.pt</code> / <code>.ckpt</code> model files also use Python
          pickle and can execute code when loaded—only import weights from trusted sources.
        </ConfirmDialog>
      )}
    </div>
  );
}

export default function AppSettingsModal({ onClose }: { onClose: () => void }) {
  const [confirmingPowerUser, setConfirmingPowerUser] = useState(false);

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !confirmingPowerUser) onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose, confirmingPowerUser]);

  return (
    <ModalOverlay onClick={confirmingPowerUser ? undefined : onClose}>
      <div
        className="modal modal-sm app-settings"
        role="dialog"
        aria-label="App Settings"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-head">
          <span className="modal-title">App Settings</span>
          <button className="btn-sm" onClick={onClose} aria-label="Close">
            Close
          </button>
        </div>
        <div className="modal-body app-settings-body">
          <UpdateCheckToggle />
          <ImageCacheToggle />
          <BulkMenuToggle />
          <DebugModeToggle />
          <PowerUserModeToggle
            confirming={confirmingPowerUser}
            setConfirming={setConfirmingPowerUser}
          />
          <SettingsBackupRow />
        </div>
      </div>
    </ModalOverlay>
  );
}
