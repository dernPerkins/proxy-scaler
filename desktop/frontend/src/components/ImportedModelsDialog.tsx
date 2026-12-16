import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { generationApi } from "../api/generation";
import type { ImportedModel } from "../api/types";
import ConfirmDialog from "./ConfirmDialog";
import ModalOverlay from "./ModalOverlay";

const NAME_COMMIT_DEBOUNCE_MS = 500;

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export default function ImportedModelsDialog({
  currentModelId,
  onUseModel,
  onClose,
}: {
  currentModelId?: string;
  onUseModel?: (modelId: string) => void;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const modelsQuery = useQuery({
    queryKey: ["imported-models"],
    queryFn: () => generationApi.listImportedModels(),
  });
  const models = modelsQuery.data ?? [];

  const [selectedId, setSelectedId] = useState<string | null>(currentModelId ?? null);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [importName, setImportName] = useState("");
  const [importing, setImporting] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<ImportedModel | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const tableRef = useRef<HTMLDivElement>(null);

  // Keep selection valid as the list loads or changes.
  useEffect(() => {
    if (models.length === 0) {
      setSelectedId(null);
      return;
    }
    if (!selectedId || !models.some((m) => m.id === selectedId)) {
      const initial =
        (currentModelId && models.find((m) => m.id === currentModelId)?.id) ?? models[0].id;
      setSelectedId(initial);
    }
  }, [models, selectedId, currentModelId]);

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !deleting && !importing && !e.defaultPrevented) onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose, deleting, importing]);

  useLayoutEffect(() => {
    tableRef.current
      ?.querySelector<HTMLElement>(`[data-imported-id="${selectedId}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [selectedId]);

  const selected = models.find((m) => m.id === selectedId) ?? null;

  async function refreshModels() {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["imported-models"] }),
      queryClient.invalidateQueries({ queryKey: ["models"] }),
    ]);
  }

  async function handleImport() {
    if (!selectedFile || importing) return;
    setImporting(true);
    setImportError(null);
    try {
      const created = await generationApi.importModel(selectedFile, {
        name: importName.trim() || undefined,
      });
      await refreshModels();
      setSelectedId(created.id);
      setSelectedFile(null);
      setImportName("");
      if (fileInputRef.current) fileInputRef.current.value = "";
    } catch (err) {
      setImportError(err instanceof Error ? err.message : String(err));
    } finally {
      setImporting(false);
    }
  }

  async function handleUpdate(id: string, patch: { name?: string; short_label?: string }) {
    setDetailError(null);
    try {
      await generationApi.updateImportedModel(id, patch);
      await refreshModels();
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleDelete(target: ImportedModel) {
    setDetailError(null);
    try {
      await generationApi.deleteImportedModel(target.id);
      await refreshModels();
      setDeleting(null);
    } catch (err) {
      setDeleting(null);
      setDetailError(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <ModalOverlay onClick={deleting || importing ? undefined : onClose}>
      <div
        className="modal preset-manager imported-models-dialog"
        role="dialog"
        aria-label="Imported Models"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-head">
          <span className="modal-title">Imported Models</span>
          <button
            className="btn-sm"
            onClick={onClose}
            disabled={importing}
            aria-label="Close"
          >
            Close
          </button>
        </div>

        <div className="preset-split">
          <div className="preset-split-list">
            <div className="preset-table-wrap" ref={tableRef}>
              <table className="preset-table">
                <thead>
                  <tr>
                    <th>Name</th>
                    <th>Scale</th>
                    <th>Arch</th>
                  </tr>
                </thead>
                <tbody>
                  {modelsQuery.isLoading && (
                    <tr>
                      <td colSpan={3} className="preset-table-note">
                        Loading imported models…
                      </td>
                    </tr>
                  )}
                  {!modelsQuery.isLoading && models.length === 0 && (
                    <tr>
                      <td colSpan={3} className="preset-table-note">
                        No imported models on this server yet.
                      </td>
                    </tr>
                  )}
                  {models.map((m) => (
                    <tr
                      key={m.id}
                      data-imported-id={m.id}
                      className={m.id === selectedId ? "selected" : undefined}
                      aria-selected={m.id === selectedId}
                      tabIndex={0}
                      onClick={() => {
                        setSelectedId(m.id);
                        setDetailError(null);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          setSelectedId(m.id);
                          setDetailError(null);
                        }
                      }}
                    >
                      <td>{m.name}</td>
                      <td>{m.scale}×</td>
                      <td className="preset-table-note">{m.architecture}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <form
              className="imported-model-form"
              onSubmit={(e) => {
                e.preventDefault();
                void handleImport();
              }}
            >
              <input
                ref={fileInputRef}
                type="file"
                accept=".safetensors,.pth,.pt,.ckpt"
                aria-label="PyTorch model weights file"
                disabled={importing}
                onChange={(e) => {
                  const file = e.target.files?.[0] ?? null;
                  setSelectedFile(file);
                  setImportError(null);
                }}
              />
              <div className="preset-new">
                <input
                  type="text"
                  aria-label="Display name (optional)"
                  placeholder="Display name (optional)"
                  maxLength={80}
                  disabled={importing}
                  value={importName}
                  onChange={(e) => setImportName(e.target.value)}
                />
                <button
                  type="submit"
                  className="btn-sm btn-primary"
                  disabled={!selectedFile || importing}
                >
                  {importing ? "Validating…" : "Import"}
                </button>
              </div>
            </form>
            {importError && <p className="error-text">{importError}</p>}
            <p className="hint">
              Supports single-file PyTorch Spandrel models (ESRGAN, SPAN, RCAN, DAT, HAT, SwinIR)
              in <code>.safetensors</code>, <code>.pth</code>, <code>.pt</code>, or{" "}
              <code>.ckpt</code>. Diffusion pipelines are not supported. Only import{" "}
              <code>.pth</code> / <code>.pt</code> / <code>.ckpt</code> weights from trusted
              sources.
            </p>
          </div>

          <div className="preset-split-detail">
            <h3>Details</h3>
            {selected ? (
              <ImportedModelDetails
                key={selected.id}
                model={selected}
                isCurrent={selected.id === currentModelId}
                error={detailError}
                onUpdate={(patch) => handleUpdate(selected.id, patch)}
                onUse={
                  onUseModel
                    ? () => {
                        onUseModel(selected.id);
                        onClose();
                      }
                    : undefined
                }
                onDelete={() => setDeleting(selected)}
              />
            ) : (
              <p className="hint">Select or import a model to view its details.</p>
            )}
          </div>
        </div>
      </div>

      {deleting && (
        <ConfirmDialog
          title="Delete imported model?"
          confirmLabel="Delete"
          onConfirm={() => void handleDelete(deleting)}
          onCancel={() => setDeleting(null)}
        >
          &ldquo;{deleting.name}&rdquo; will be removed from this server. Already-generated
          images, projects, and presets stay intact.
        </ConfirmDialog>
      )}
    </ModalOverlay>
  );
}

function ImportedModelDetails({
  model,
  isCurrent,
  error,
  onUpdate,
  onUse,
  onDelete,
}: {
  model: ImportedModel;
  isCurrent: boolean;
  error: string | null;
  onUpdate: (patch: { name?: string; short_label?: string }) => Promise<void>;
  onUse?: () => void;
  onDelete: () => void;
}) {
  const [nameDraft, setNameDraft] = useState(model.name);
  const [shortDraft, setShortDraft] = useState(model.short_label);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const queuedRef = useRef<{ name?: string; short_label?: string } | null>(null);
  const onUpdateRef = useRef(onUpdate);
  onUpdateRef.current = onUpdate;

  function cancelPending() {
    if (timerRef.current != null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    queuedRef.current = null;
  }

  function scheduleSave(nextName: string, nextShort: string) {
    cancelPending();
    const patch: { name?: string; short_label?: string } = {};
    if (nextName.trim() && nextName.trim() !== model.name) patch.name = nextName.trim();
    if (nextShort.trim() && nextShort.trim() !== model.short_label) {
      patch.short_label = nextShort.trim();
    }
    if (Object.keys(patch).length === 0) return;
    queuedRef.current = patch;
    timerRef.current = setTimeout(() => {
      const pending = queuedRef.current;
      cancelPending();
      if (pending) void onUpdateRef.current(pending);
    }, NAME_COMMIT_DEBOUNCE_MS);
  }

  function commitNow(nextName: string, nextShort: string) {
    cancelPending();
    const patch: { name?: string; short_label?: string } = {};
    if (nextName.trim() && nextName.trim() !== model.name) patch.name = nextName.trim();
    if (nextShort.trim() && nextShort.trim() !== model.short_label) {
      patch.short_label = nextShort.trim();
    }
    if (Object.keys(patch).length > 0) void onUpdateRef.current(patch);
  }

  useEffect(
    () => () => {
      const pending = queuedRef.current;
      if (timerRef.current != null) clearTimeout(timerRef.current);
      if (pending) void onUpdateRef.current(pending);
    },
    [],
  );

  return (
    <div className="field-group">
      <label className="field">
        <span>Display Name</span>
        <input
          type="text"
          value={nameDraft}
          maxLength={80}
          placeholder="Model name"
          onChange={(e) => {
            setNameDraft(e.target.value);
            scheduleSave(e.target.value, shortDraft);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter") commitNow(nameDraft, shortDraft);
          }}
          onBlur={() => {
            if (!nameDraft.trim()) {
              cancelPending();
              setNameDraft(model.name);
            }
          }}
        />
      </label>

      <label className="field">
        <span>Short Label</span>
        <input
          type="text"
          value={shortDraft}
          maxLength={20}
          placeholder="Badge text"
          onChange={(e) => {
            setShortDraft(e.target.value);
            scheduleSave(nameDraft, e.target.value);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter") commitNow(nameDraft, shortDraft);
          }}
          onBlur={() => {
            if (!shortDraft.trim()) {
              cancelPending();
              setShortDraft(model.short_label);
            }
          }}
        />
      </label>

      <dl className="imported-model-meta">
        <div>
          <dt>Architecture</dt>
          <dd>{model.architecture}</dd>
        </div>
        <div>
          <dt>Native Scale</dt>
          <dd>{model.scale}×</dd>
        </div>
        <div>
          <dt>Format</dt>
          <dd>.{model.format}</dd>
        </div>
        <div>
          <dt>File Size</dt>
          <dd>{formatBytes(model.file_size)}</dd>
        </div>
        <div>
          <dt>ID</dt>
          <dd>
            <code>{model.id}</code>
          </dd>
        </div>
      </dl>

      {error && <p className="error-text">{error}</p>}

      {onUse && (
        <div>
          <button type="button" className="btn-sm" disabled={isCurrent} onClick={onUse}>
            {isCurrent ? "Currently Selected" : "Use This Model"}
          </button>
        </div>
      )}
      <div>
        <button type="button" className="btn-sm btn-danger" onClick={onDelete}>
          Delete model
        </button>
      </div>
    </div>
  );
}
