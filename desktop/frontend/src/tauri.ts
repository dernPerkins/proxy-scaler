// Thin wrapper around Tauri's injected global (window.__TAURI__, present
// because tauri.conf.json sets app.withGlobalTauri: true — avoids needing
// the @tauri-apps/api npm package / a bundler-level Tauri dependency just
// for this one command call). Undefined entirely in a plain browser tab
// (e.g. `npm run dev` without Tauri), which is how ConnectGate decides
// whether to show the Local/Remote picker at all.
import { describeError, logToApp } from "./debugLog";

interface TauriGlobal {
  core: {
    invoke: <T = unknown>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
  };
  // Rust-to-frontend events. Permitted by the `core:default` set already
  // listed in src-tauri/capabilities/default.json — no extra capability
  // needed. `listen` resolves to its own unlisten function.
  event: {
    listen: <T = unknown>(
      event: string,
      handler: (e: { payload: T }) => void,
    ) => Promise<() => void>;
  };
  // The window handle. Only onCloseRequested is used, and only by
  // QuitPrompt.tsx — see listenCloseRequested below. It is a listen()
  // underneath, so like the events above it needs no capability beyond the
  // `core:default` set in src-tauri/capabilities/default.json.
  window: {
    getCurrentWindow: () => {
      onCloseRequested: (
        handler: (event: CloseRequestedEvent) => void | Promise<void>,
      ) => Promise<() => void>;
    };
  };
}

/** The one member of Tauri's CloseRequestedEvent this app uses. */
export interface CloseRequestedEvent {
  preventDefault: () => void;
}

declare global {
  interface Window {
    __TAURI__?: TauriGlobal;
  }
}

export function isTauri(): boolean {
  return typeof window !== "undefined" && window.__TAURI__ != null;
}

// Generic invoke wrapper for app-defined commands (as opposed to the
// specific plugin-backed ones below) — used by api/project.ts to call
// the Rust-side local project store. Argument keys are camelCase here;
// Tauri v2 maps them to the snake_case Rust parameter names itself (e.g.
// `projectId` -> `project_id`), the same convention invokeDownloadToFile below
// already relies on for `suggestedName` -> `suggested_name`.
export async function invokeCommand<T>(
  cmd: string,
  args?: Record<string, unknown>,
): Promise<T> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  try {
    return await window.__TAURI__.core.invoke<T>(cmd, args);
  } catch (err) {
    logToApp("error", `Command ${cmd} failed: ${describeError(err)}`);
    throw err;
  }
}

export async function invokeStartLocalServer(): Promise<string> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  return window.__TAURI__.core.invoke<string>("start_local_server");
}

// Stops the local sidecar without exiting the app (see
// main.rs::stop_local_server) — used when switching to a remote server so
// the local worker stops holding memory for a server nobody's using.
// A no-op if nothing is running.
export async function invokeStopLocalServer(): Promise<void> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  await window.__TAURI__.core.invoke<void>("stop_local_server");
}

// Native "Save As" dialog. Returns null if the user canceled.
// Separate from the transfer below so a caller can ask where to save
// *before* starting slow work (a PDF render runs tens of seconds
// server-side) rather than interrupting with a dialog once it's done.
export async function invokePickSavePath(suggestedName: string): Promise<string | null> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  return window.__TAURI__.core.invoke<string | null>("pick_save_path", { suggestedName });
}

// Native "choose a folder" dialog, for an export that is several files
// (the Print tab's page images). Returns null if the user canceled.
export async function invokePickFolder(initialDir?: string | null): Promise<string | null> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  return window.__TAURI__.core.invoke<string | null>("pick_folder", {
    initialDir: initialDir ?? null,
  });
}

/** Which of `names` already exist in `folder` (see main.rs::existing_files)
 *  — asked before a multi-file save, which would otherwise replace them
 *  without a word. */
export async function invokeExistingFiles(folder: string, names: string[]): Promise<string[]> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  return window.__TAURI__.core.invoke<string[]>("existing_files", { folder, names });
}

/** Opens a local generation directory in the OS file manager, creating it
 *  first if needed (see main.rs::open_directory). Local absolute paths
 *  only — anything else is rejected Rust-side; remote directories go
 *  through invokeOpenRemoteTerminal. */
export async function invokeOpenDirectory(target: string): Promise<void> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  await window.__TAURI__.core.invoke<void>("open_directory", { target });
}

/** Opens a saved PDF in the OS's default PDF app (main.rs::open_file —
 *  PDFs only, by design). */
export async function invokeOpenFile(target: string): Promise<void> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  await window.__TAURI__.core.invoke<void>("open_file", { target });
}

/** Shows a saved file in the OS file manager, selected where it can be
 *  (main.rs::reveal_in_folder). */
export async function invokeRevealInFolder(target: string): Promise<void> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  await window.__TAURI__.core.invoke<void>("reveal_in_folder", { target });
}

/** Opens a terminal window running an SSH session to `host`, cd'd into
 *  `path` on the remote machine (see main.rs::open_remote_terminal).
 *  Best-effort: needs an ssh client, key access per ~/.ssh/config, and —
 *  on Linux — a findable terminal emulator ($TERMINAL or a common one). */
export async function invokeOpenRemoteTerminal(host: string, path: string): Promise<void> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  await window.__TAURI__.core.invoke<void>("open_remote_terminal", { host, path });
}

// Rust fetches the URL and streams it to `path` (see
// main.rs::download_to_path), reporting via `download-progress` events.
// Only a URL crosses the IPC boundary — deliberately not the bytes: an
// earlier version passed `Array.from(uint8array)`, which turned a 15-25MB
// image into a multi-million-element JS array for Tauri to
// JSON-serialize, and that was the actual cause of downloads hanging for
// minutes or failing outright on larger files. Pass `body` to issue a
// JSON POST instead of a GET.
// Returns false if the transfer was canceled (not an error).
export async function invokeDownloadToPath(args: {
  url: string;
  path: string;
  downloadId: string;
  body?: unknown;
}): Promise<boolean> {
  if (!window.__TAURI__) {
    throw new Error("Not running inside Tauri");
  }
  return window.__TAURI__.core.invoke<boolean>("download_to_path", {
    url: args.url,
    path: args.path,
    downloadId: args.downloadId,
    body: args.body === undefined ? null : JSON.stringify(args.body),
  });
}

export async function invokeCancelDownload(downloadId: string): Promise<void> {
  if (!window.__TAURI__) return;
  await window.__TAURI__.core.invoke<void>("cancel_download", { downloadId });
}

/** Subscribe to the window's close button (the X, alt+F4, a WM close).
 *  Resolves to an unlisten fn. A no-op in a plain browser tab, which has
 *  no window of its own to close.
 *
 *  The handler MUST call `preventDefault()`. Tauri's wrapper around this
 *  event calls `destroy()` on the window as soon as a handler returns
 *  without it — which would tear the window down underneath the Rust-side
 *  shutdown this app runs from the same event (main.rs::on_window_event).
 *  Preventing here does not keep the app alive: Rust has already called
 *  prevent_close() and owns the teardown either way. */
export async function listenCloseRequested(
  handler: (event: CloseRequestedEvent) => void | Promise<void>,
): Promise<() => void> {
  if (!window.__TAURI__) return () => {};
  return window.__TAURI__.window.getCurrentWindow().onCloseRequested(handler);
}

/** Tells Rust a close-request handler is now mounted, so the close path
 *  has someone to ask. Until this lands, closing the window tears down
 *  immediately — which is what should happen while the connect gate is up
 *  and there is no project on screen to name. */
export async function invokeQuitPromptListening(): Promise<void> {
  if (!window.__TAURI__) return;
  await window.__TAURI__.core.invoke<void>("quit_prompt_listening");
}

/** The webview's side of the close handshake — see main.rs::QuitReply.
 *  "prompting" says the quit prompt is on screen and the teardown should
 *  wait for the user; "proceed" releases it. */
export async function invokeAnswerQuitPrompt(
  reply: "prompting" | "proceed",
): Promise<void> {
  if (!window.__TAURI__) return;
  await window.__TAURI__.core.invoke<void>("answer_quit_prompt", { reply });
}

export interface DownloadProgressEvent {
  id: string;
  downloaded: number;
  total: number | null;
}

/** Subscribe to Rust's transfer progress. Resolves to an unlisten fn. */
export async function listenDownloadProgress(
  handler: (e: DownloadProgressEvent) => void,
): Promise<() => void> {
  if (!window.__TAURI__) return () => {};
  return window.__TAURI__.event.listen<DownloadProgressEvent>(
    "download-progress",
    (e) => handler(e.payload),
  );
}

/** View → Enter True Full Screen (macOS only; see fullscreen_menu.rs). */
export interface TrueFullScreen {
  active: boolean;
  /** Camera housing height in CSS px; 0 on a screen without a notch. */
  notchInset: number;
  /** The display's own shape; null when macOS doesn't give one or the
      screen's corners are square. */
  screenOutline: ScreenOutline | null;
}

/** The edge of the display panel, rounded corners included: an SVG path in
    a width x height box of CSS px (ScreenCorners.tsx). */
export interface ScreenOutline {
  width: number;
  height: number;
  path: string;
  /** How far each corner's curve runs along the edges from the corner of
      the screen: top left, top right, bottom right, bottom left. 0 for a
      square corner. */
  corners: [number, number, number, number];
}

/** Current state, for a webview that loads while it's already on. Null
    outside Tauri and on Windows, where the command doesn't exist. */
export async function getTrueFullScreen(): Promise<TrueFullScreen | null> {
  if (!window.__TAURI__) return null;
  try {
    return await window.__TAURI__.core.invoke<TrueFullScreen>("get_true_full_screen");
  } catch {
    return null;
  }
}

/** Fires on every enter and exit. Resolves to an unlisten fn. */
export async function listenTrueFullScreen(
  handler: (e: TrueFullScreen) => void,
): Promise<() => void> {
  if (!window.__TAURI__) return () => {};
  return window.__TAURI__.event.listen<TrueFullScreen>("true-full-screen", (e) =>
    handler(e.payload),
  );
}

/** The first time True Full Screen is entered, Rust asks for a warning
    first (TrueFullScreenPrompt.tsx) and waits for its confirm. Resolves to
    an unlisten fn. */
export async function listenTrueFullScreenConfirm(handler: () => void): Promise<() => void> {
  if (!window.__TAURI__) return () => {};
  return window.__TAURI__.event.listen("true-full-screen-confirm", () => handler());
}

/** The warning's confirm: remembers it was seen and enters. */
export async function confirmTrueFullScreen(): Promise<void> {
  if (!window.__TAURI__) return;
  await window.__TAURI__.core.invoke("confirm_true_full_screen");
}
