// Which export plugins each export tab switches off — the per-tab state
// behind components/PluginsPanel.tsx, and what the PDF and ZIP requests
// send as disabled_plugins. App-wide (Rust app_settings, see
// src-tauri/src/export_plugins.rs): a colour correction belongs to the
// printer, not the deck, so it isn't a project setting.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { projectApi } from "./api/project";
import type { PluginTarget } from "./api/types";
import { isTauri } from "./tauri";
import { toast } from "./toasts";

const NONE: string[] = [];

function queryKey(target: PluginTarget) {
  return ["disabled-plugins", target] as const;
}

/** The plugin ids switched off on this tab, and a setter. Empty (every
 *  plugin runs, the server's default) in a plain browser tab, where there
 *  is no Rust store, and until the stored list has loaded. */
export function useDisabledPlugins(target: PluginTarget): {
  disabled: string[];
  setEnabled: (id: string, enabled: boolean) => void;
} {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: queryKey(target),
    queryFn: () => projectApi.getDisabledPlugins(target),
    enabled: isTauri(),
    staleTime: Infinity,
  });
  const disabled = query.data ?? NONE;

  const mutation = useMutation({
    // In a plain browser tab (npm run dev) there is no Rust store: the
    // switch still works for the session, it just isn't remembered.
    mutationFn: (ids: string[]) =>
      isTauri() ? projectApi.setDisabledPlugins(target, ids) : Promise.resolve(),
    // Optimistic: the switch should move on click, and the next export
    // must already send the new list even if the write is still in flight.
    onMutate: (ids: string[]) => {
      const previous = queryClient.getQueryData<string[]>(queryKey(target));
      queryClient.setQueryData(queryKey(target), ids);
      return { previous };
    },
    onError: (err: Error, _ids, context) => {
      queryClient.setQueryData(queryKey(target), context?.previous ?? NONE);
      toast(`Couldn't save the plugin setting: ${err.message}`, "err");
    },
  });

  function setEnabled(id: string, enabled: boolean) {
    const current = queryClient.getQueryData<string[]>(queryKey(target)) ?? NONE;
    const next = enabled ? current.filter((x) => x !== id) : [...current.filter((x) => x !== id), id];
    mutation.mutate(next);
  }

  return { disabled, setEnabled };
}
