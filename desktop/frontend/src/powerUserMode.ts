// App Settings' "Power User Mode" — off by default. Unlocks Imported Models
// and customizable Target DPIs after an explicit warning that those features
// are untested.
//
// In Tauri, persisted in Rust's app_settings (project_store.rs); in a plain
// browser dev tab, persisted in localStorage so dev testing works cleanly too.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { generationApi } from "./api/generation";
import { projectApi } from "./api/project";
import {
  CUSTOM_SOURCE_MODEL,
  DPI_OPTIONS,
  MAX_CUSTOM_DPI,
  MIN_CUSTOM_DPI,
  ORIGINAL_MODEL,
} from "./constants";
import { isTauri } from "./tauri";

const LOCAL_STORAGE_KEY = "proxy-scaler.power-user-mode";
const SOURCE_ONLY_MODELS = new Set([ORIGINAL_MODEL, CUSTOM_SOURCE_MODEL, "back_source"]);

function readLocalStorage(): boolean {
  try {
    return localStorage.getItem(LOCAL_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function writeLocalStorage(enabled: boolean): void {
  try {
    localStorage.setItem(LOCAL_STORAGE_KEY, enabled ? "1" : "0");
  } catch {
    // Ignore storage quota/private-mode errors in dev fallback.
  }
}

const powerUserModeQuery = {
  queryKey: ["power-user-mode"],
  queryFn: () =>
    isTauri()
      ? projectApi.getPowerUserMode().catch(() => false)
      : Promise.resolve(readLocalStorage()),
  staleTime: Infinity,
};

export function usePowerUserMode(): {
  enabled: boolean;
  loaded: boolean;
  setEnabled: (enabled: boolean) => void;
} {
  const queryClient = useQueryClient();
  const query = useQuery(powerUserModeQuery);
  const mutation = useMutation({
    mutationFn: (enabled: boolean) => {
      if (isTauri()) return projectApi.setPowerUserMode(enabled);
      writeLocalStorage(enabled);
      return Promise.resolve();
    },
    onMutate: (enabled) => queryClient.setQueryData(powerUserModeQuery.queryKey, enabled),
    onError: () => queryClient.invalidateQueries({ queryKey: powerUserModeQuery.queryKey }),
  });
  return {
    enabled: query.data ?? false,
    loaded: query.isSuccess || query.isError,
    setEnabled: (next) => mutation.mutate(next),
  };
}

/** Shared DPI option lists for the Print (PDF) and Export (ZIP) tabs. */
export function useProjectDpiOptions({
  projectTag,
  serverUnavailable,
  dpiTargets,
  preferredDpi,
}: {
  projectTag: string | null;
  serverUnavailable: boolean;
  dpiTargets: number[];
  preferredDpi: number | null;
}): {
  powerUser: boolean;
  preferredDpiOptions: number[];
  customProjectDpis: number[];
} {
  const { enabled: powerUser } = usePowerUserMode();
  const galleryQuery = useQuery({
    queryKey: ["gallery-dpis", projectTag],
    queryFn: () => generationApi.listGallery(projectTag as string),
    enabled: powerUser && projectTag != null && !serverUnavailable,
  });

  const galleryDpis = (galleryQuery.data ?? [])
    .filter((item) => !SOURCE_ONLY_MODELS.has(item.model))
    .map((item) => item.dpi)
    .filter((d) => Number.isInteger(d) && d >= MIN_CUSTOM_DPI && d <= MAX_CUSTOM_DPI);

  const customProjectDpis = powerUser
    ? Array.from(new Set([...dpiTargets, ...galleryDpis]))
        .filter((d) => Number.isInteger(d) && d >= MIN_CUSTOM_DPI && d <= MAX_CUSTOM_DPI)
        .sort((a, b) => a - b)
    : [];

  const preferredSet = new Set<number>(DPI_OPTIONS);
  if (preferredDpi != null) preferredSet.add(preferredDpi);
  if (powerUser) {
    for (const d of customProjectDpis) preferredSet.add(d);
  }
  const preferredDpiOptions = Array.from(preferredSet).sort((a, b) => a - b);

  return { powerUser, preferredDpiOptions, customProjectDpis };
}
