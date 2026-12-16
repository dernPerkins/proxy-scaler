// The upscale controls every place that queues model work shares: model,
// Target DPI and the "GPU VRAM" tier. Driven by value + onChange rather
// than by a settings context so the same block edits a project's settings
// on the Decklist and the app-global library settings on the Customs and
// Backs tabs (libraryUpscale.ts) — two different stores, one control.
//
// Reads the shared ["models"] query itself (React Query dedupes it across
// pages) and the server-readiness gate for the loading hint. Anything a
// page adds around it — Skip existing, the project's Custom images rule,
// the library tabs' Result mode — stays in that page.

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { generationApi } from "../api/generation";
import { DPI_OPTIONS, MAX_CUSTOM_DPI, MIN_CUSTOM_DPI } from "../constants";
import { useServerReadiness } from "../config";
import { usePowerUserMode } from "../powerUserMode";
import GearIcon from "./GearIcon";
import ImportedModelsDialog from "./ImportedModelsDialog";
import ModelSelect, { reconcileTileForModel } from "./ModelSelect";
import SelectMenu from "./SelectMenu";

export interface UpscaleFields {
  model: string;
  dpi_targets: number[];
  tile_size: number;
}

interface Props {
  value: UpscaleFields;
  /** Called with only the fields that changed. A model change also
   *  carries the reconciled tile_size (see reconcileTileForModel). */
  onChange: (patch: Partial<UpscaleFields>) => void;
  /** Prefix for the data-tour anchors, so two copies on one screen (or
   *  two pages' tours) never share an anchor name: "" gives the
   *  Decklist's model-select / dpi-targets / vram-select. */
  tourPrefix?: string;
}

export default function UpscaleSettingsFields({ value, onChange, tourPrefix = "" }: Props) {
  const readiness = useServerReadiness();
  const { enabled: powerUser } = usePowerUserMode();
  const [manageImportedOpen, setManageImportedOpen] = useState(false);
  const [customDpiInput, setCustomDpiInput] = useState("");
  const [customDpiError, setCustomDpiError] = useState<string | null>(null);

  // Always read this from the API, never hardcode — see
  // api/generation.ts's listModels comment for the regression this
  // replaced.
  const modelsQuery = useQuery({ queryKey: ["models"], queryFn: () => generationApi.listModels() });
  const selectedModel = modelsQuery.data?.find((m) => m.value === value.model);
  const vramPresets = selectedModel?.tile_presets ?? [];
  const modelScale = selectedModel?.scale ?? 4;
  const nativeScryfallDpi = 300 * modelScale;
  const exceedsNativeScale = value.dpi_targets.some((d) => d > nativeScryfallDpi);
  const customDpis = value.dpi_targets.filter((d) => !DPI_OPTIONS.includes(d));

  function selectModel(model: string) {
    onChange({
      model,
      tile_size: reconcileTileForModel(
        modelsQuery.data?.find((m) => m.value === model),
        modelsQuery.data?.find((m) => m.value === value.model),
        value.tile_size,
      ),
    });
  }

  function toggleDpi(dpi: number) {
    onChange({
      dpi_targets: value.dpi_targets.includes(dpi)
        ? value.dpi_targets.filter((d) => d !== dpi)
        : [...value.dpi_targets, dpi].sort((a, b) => a - b),
    });
  }

  function addCustomDpi() {
    const trimmed = customDpiInput.trim();
    if (!trimmed) return;
    const parsed = Number(trimmed);
    if (!Number.isInteger(parsed) || parsed < MIN_CUSTOM_DPI || parsed > MAX_CUSTOM_DPI) {
      setCustomDpiError(`Enter a whole number between ${MIN_CUSTOM_DPI} and ${MAX_CUSTOM_DPI}.`);
      return;
    }
    setCustomDpiError(null);
    if (!value.dpi_targets.includes(parsed)) {
      onChange({ dpi_targets: [...value.dpi_targets, parsed].sort((a, b) => a - b) });
    }
    setCustomDpiInput("");
  }

  return (
    <>
      <div className="field" data-tour={`${tourPrefix}model-select`}>
        <span>Upscale Model</span>
        <div className={powerUser ? "preset-row" : undefined}>
          <ModelSelect
            value={value.model}
            models={modelsQuery.data}
            disabled={modelsQuery.isLoading || modelsQuery.isError}
            onChange={selectModel}
          />
          {powerUser && (
            <button
              type="button"
              className="icon-btn"
              title="Manage Imported Models"
              aria-label="Manage Imported Models"
              onClick={() => setManageImportedOpen(true)}
            >
              <GearIcon className="icon-btn-svg" />
            </button>
          )}
        </div>
      </div>
      {selectedModel && (selectedModel.is_imported || modelScale < 4) && exceedsNativeScale && (
        <p className="hint">
          This {modelScale}× model outputs ~{nativeScryfallDpi} DPI in one pass on standard
          ~300 DPI Scryfall cards; higher Target DPIs use one pass followed by Lanczos resizing.
        </p>
      )}
      {/* Without this, a stuck/failed local-server start (or any other
          listModels() failure) rendered as a silently empty dropdown —
          indistinguishable from "there really are no models" — since
          the model dropdown just has zero options either way. */}
      {modelsQuery.isLoading && (
        <p className="hint">
          {readiness.status === "starting"
            ? "Waiting for the local server to start…"
            : "Loading models…"}
        </p>
      )}
      {modelsQuery.isError && (
        <p className="error-text">
          Couldn't load models:{" "}
          {modelsQuery.error instanceof Error
            ? modelsQuery.error.message
            : String(modelsQuery.error)}
        </p>
      )}

      <div className="field" data-tour={`${tourPrefix}dpi-targets`}>
        <span>Target DPI</span>
        <div className="check-row">
          {DPI_OPTIONS.map((dpi) => (
            <label key={dpi} className="check">
              <input
                type="checkbox"
                checked={value.dpi_targets.includes(dpi)}
                onChange={() => toggleDpi(dpi)}
              />
              {dpi}
            </label>
          ))}
        </div>
        {customDpis.length > 0 && (
          <div className="custom-dpi-chips">
            {customDpis.map((dpi) => (
              <span key={dpi} className="chip">
                {dpi} DPI
                {powerUser && (
                  <button
                    type="button"
                    className="chip-remove"
                    aria-label={`Remove ${dpi} DPI`}
                    onClick={() => toggleDpi(dpi)}
                  >
                    ×
                  </button>
                )}
              </span>
            ))}
          </div>
        )}
        {powerUser && (
          <div className="custom-dpi-add">
            <input
              type="number"
              min={MIN_CUSTOM_DPI}
              max={MAX_CUSTOM_DPI}
              step={50}
              aria-label="Custom Target DPI"
              placeholder={`Custom (${MIN_CUSTOM_DPI}–${MAX_CUSTOM_DPI})`}
              value={customDpiInput}
              onChange={(e) => {
                setCustomDpiInput(e.target.value);
                if (customDpiError) setCustomDpiError(null);
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  addCustomDpi();
                }
              }}
            />
            <button
              type="button"
              className="btn-sm"
              disabled={!customDpiInput.trim()}
              onClick={addCustomDpi}
            >
              Add
            </button>
          </div>
        )}
        {customDpiError && <p className="error-text">{customDpiError}</p>}
      </div>

      {/* One "GPU VRAM" control for every model: the server's tiers
          (upscale.py::VRAM_TIERS), whose tile number rides the existing
          tile_size setting. torch models also offer Auto (tile 0: the
          worker measures free VRAM per task); Vulkan models can't
          probe VRAM, so they default to Medium instead. The raw number
          input remains only for a server older than the tiers. */}
      {vramPresets.length > 0 ? (
        <label className="field" data-tour={`${tourPrefix}vram-select`}>
          <span>GPU VRAM</span>
          <SelectMenu
            options={[
              ...vramPresets.map((p) => ({ value: p.key, label: p.label })),
              ...(vramPresets.some((p) => p.tile === value.tile_size)
                ? []
                : [{ value: "custom", label: `Custom (${value.tile_size} px Tile)` }]),
            ]}
            value={vramPresets.find((p) => p.tile === value.tile_size)?.key ?? "custom"}
            onChange={(key) => {
              const preset = vramPresets.find((p) => p.key === key);
              if (preset) onChange({ tile_size: preset.tile });
            }}
          />
        </label>
      ) : (
        <label className="field" data-tour={`${tourPrefix}vram-select`}>
          <span>Tile Size (0 = Auto)</span>
          <input
            type="number"
            min={0}
            step={32}
            value={value.tile_size}
            onChange={(e) => onChange({ tile_size: Number(e.target.value) })}
          />
        </label>
      )}

      {manageImportedOpen && (
        <ImportedModelsDialog
          currentModelId={value.model}
          onUseModel={selectModel}
          onClose={() => setManageImportedOpen(false)}
        />
      )}
    </>
  );
}
