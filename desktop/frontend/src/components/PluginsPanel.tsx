// The "Plugins" section of the PDF and ZIP tabs' sidebars: which export
// plugins the generation server runs (proxy_scaler/plugins.py), a switch
// per plugin for this tab, the ones that failed to load and why, and —
// with a server on this machine — adding a plugin file and opening the
// plugins folder.
//
// Adding is a local file copy done by the desktop app (install_plugin in
// src-tauri/src/export_plugins.rs), never an upload: the server has no
// authentication and a plugin is arbitrary code, so it offers no way to
// receive one. For a server on another machine the panel lists and
// switches plugins, and "Open folder" opens an SSH terminal there instead.
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, generationApi } from "../api/generation";
import type { PluginInfo, PluginsInfo, PluginTarget } from "../api/types";
import { isLoopbackHost, useConnection } from "../connection";
import { useDisabledPlugins } from "../exportPlugins";
import {
  invokeInstallPlugin,
  invokeOpenDirectory,
  invokeOpenRemoteTerminal,
  invokePickPluginFile,
  isTauri,
} from "../tauri";
import { toast } from "../toasts";
import ConfirmDialog from "./ConfirmDialog";

const PLUGINS_QUERY_KEY = ["plugins"] as const;

/** Every export plugin the server runs, or null on a server without
 *  plugin support (it answers 404). Shared by both tabs' panels. */
export function usePlugins(serverAvailable: boolean) {
  return useQuery<PluginsInfo | null>({
    queryKey: PLUGINS_QUERY_KEY,
    queryFn: async () => {
      try {
        return await generationApi.listPlugins();
      } catch (err) {
        if (err instanceof ApiError && err.status === 404) return null;
        throw err;
      }
    },
    enabled: serverAvailable,
    retry: false,
  });
}

/** Whether a plugin does anything in this tab's export. A PDF-only plugin
 *  (process_pdf alone) never runs on a ZIP. */
export function pluginApplies(plugin: PluginInfo, target: PluginTarget): boolean {
  return target === "pdf" || plugin.hooks.includes("process_card");
}

interface Props {
  target: PluginTarget;
  /** The page's own "server unreachable / too old" verdict. */
  serverAvailable: boolean;
}

export default function PluginsPanel({ target, serverAvailable }: Props) {
  const connection = useConnection();
  const queryClient = useQueryClient();
  const pluginsQuery = usePlugins(serverAvailable);
  const { disabled, setEnabled } = useDisabledPlugins(target);
  const [replacing, setReplacing] = useState<{ source: string; path: string } | null>(null);

  // The plugins folder is on this disk when the server is: Local mode, or
  // a "remote" server on loopback (the server app on this machine).
  const serverIsLocal =
    connection.mode === "local" || (connection.mode === "remote" && isLoopbackHost(connection.host));
  const canInstall = isTauri() && serverIsLocal;

  const reload = useMutation({
    mutationFn: () => generationApi.reloadPlugins(),
    onSuccess: (info) => queryClient.setQueryData(PLUGINS_QUERY_KEY, info),
    onError: (err: Error) => toast(`Couldn't reload plugins: ${err.message}`, "err"),
  });

  async function install(source: string, directory: string, overwrite: boolean) {
    const outcome = await invokeInstallPlugin(source, directory, overwrite);
    if (outcome.status === "exists") {
      setReplacing({ source, path: outcome.path });
      return;
    }
    const info = await generationApi.reloadPlugins();
    queryClient.setQueryData(PLUGINS_QUERY_KEY, info);
    const file = fileName(outcome.path);
    const failed = info.failures.find((f) => f.source === outcome.path);
    if (failed) {
      toast(`${file} was added but didn't load: ${failed.error}`, "err");
    } else {
      toast(`Plugin ${file} added — it runs on every export from now on.`, "ok");
    }
  }

  async function addPlugin(directory: string) {
    try {
      const source = await invokePickPluginFile();
      if (source == null) return;
      await install(source, directory, false);
    } catch (err) {
      toast(`Couldn't add the plugin: ${errorText(err)}`, "err");
    }
  }

  function openFolder(directory: string) {
    const viaSsh = connection.mode === "remote" && !isLoopbackHost(connection.host);
    const opening = viaSsh
      ? invokeOpenRemoteTerminal(connection.host, directory)
      : invokeOpenDirectory(directory);
    opening.catch((err: unknown) => {
      const hint = viaSsh ? " — copy the path and ssh in manually instead." : "";
      toast(`Couldn't open the plugins folder: ${errorText(err)}${hint}`, "err");
    });
  }

  // A server without plugin support, or not reachable yet: no section at
  // all rather than an empty one that can't explain itself.
  if (!serverAvailable || pluginsQuery.data === null || pluginsQuery.isPending) return null;

  const heading = (
    <h3 style={{ margin: "18px 0 14px" }}>
      Plugins{" "}
      <span
        className="hint"
        title="Python scripts on the generation server that adjust exported cards (colour correction, say) or the finished PDF. They never change the stored images."
      >
        (?)
      </span>
    </h3>
  );

  if (pluginsQuery.isError) {
    return (
      <>
        {heading}
        <p className="error-text">Couldn't list plugins: {pluginsQuery.error.message}</p>
      </>
    );
  }

  const info = pluginsQuery.data;
  const directory = info.directory;

  return (
    <>
      {heading}
      <div className="field-group" data-tour={`${target}-plugins`}>
        {!info.enabled && (
          <p className="hint">
            Plugins are turned off on this server (<code>PROXY_SCALER_PLUGINS=off</code>).
          </p>
        )}

        {info.enabled && info.plugins.length === 0 && info.failures.length === 0 && (
          <p className="hint">
            No plugins installed. A plugin is a Python script that adjusts every exported card —
            a colour correction for your printer, for example.
          </p>
        )}

        {info.plugins.map((plugin) => {
          const applies = pluginApplies(plugin, target);
          const on = applies && !disabled.includes(plugin.id);
          return (
            <div key={plugin.id}>
              <label
                className="check"
                title={applies ? plugin.source : "Only changes the finished PDF, so it never runs on a ZIP."}
                style={{ opacity: applies ? 1 : 0.5 }}
              >
                <input
                  type="checkbox"
                  checked={on}
                  disabled={!applies}
                  onChange={(e) => setEnabled(plugin.id, e.target.checked)}
                />
                {plugin.name}
              </label>
              <p className="hint" style={{ margin: "2px 0 0 24px" }}>
                {applies ? describeHooks(plugin, target) : "PDF only — not used for ZIPs."}
                {plugin.description ? ` ${plugin.description}` : ""}
              </p>
            </div>
          );
        })}

        {info.failures.map((failure) => (
          <p key={failure.source} className="error-text" title={failure.source}>
            {failure.name} didn't load: {failure.error}
          </p>
        ))}

        {info.enabled && (
          <div className="check-row">
            {canInstall && directory != null && (
              <button type="button" className="btn-sm" onClick={() => void addPlugin(directory)}>
                Add plugin…
              </button>
            )}
            {isTauri() && directory != null && (
              <button
                type="button"
                className="btn-sm"
                title={
                  serverIsLocal ? directory : `${directory} — opens an SSH terminal on the server`
                }
                onClick={() => openFolder(directory)}
              >
                Open folder
              </button>
            )}
            <button
              type="button"
              className="btn-sm"
              disabled={reload.isPending}
              title="Load plugins added or edited in the folder since the server started."
              onClick={() => reload.mutate()}
            >
              {reload.isPending ? "Reloading…" : "Reload"}
            </button>
          </div>
        )}

        {info.enabled && !serverIsLocal && (
          <p className="hint">
            Plugins live on the generation server. To add one, copy the file into its plugins
            folder, then press Reload.
          </p>
        )}
      </div>

      {replacing && directory != null && (
        <ConfirmDialog
          title="Replace plugin?"
          confirmLabel="Replace"
          onCancel={() => setReplacing(null)}
          onConfirm={() => {
            const { source } = replacing;
            setReplacing(null);
            install(source, directory, true).catch((err: unknown) =>
              toast(`Couldn't add the plugin: ${errorText(err)}`, "err"),
            );
          }}
        >
          A plugin named <strong>{fileName(replacing.path)}</strong> is already installed. Replace
          it with the file you picked?
        </ConfirmDialog>
      )}
    </>
  );
}

function describeHooks(plugin: PluginInfo, target: PluginTarget): string {
  const cards = plugin.hooks.includes("process_card");
  const pdf = target === "pdf" && plugin.hooks.includes("process_pdf");
  if (cards && pdf) return "Adjusts every card and the finished PDF.";
  if (cards) return "Adjusts every card.";
  return "Adjusts the finished PDF.";
}

function fileName(path: string): string {
  return path.split(/[\\/]/).pop() ?? path;
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}
