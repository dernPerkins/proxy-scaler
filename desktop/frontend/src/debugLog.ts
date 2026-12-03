// The frontend's half of Debug Mode (App Settings → Debug Mode). The log
// file itself lives on the Rust side (desktop/src-tauri/src/debug_log.rs),
// which also writes everything the local server prints. This module only
// hands it the things nobody else would see: failed API calls, failed
// Tauri commands, uncaught errors, and connection changes.
//
// The enabled flag is cached here so that with Debug Mode off (the
// default) nothing crosses the IPC bridge at all. Rust ignores a message
// that arrives while it's off anyway, so a stale `true` costs only a
// wasted call, never a stray line in a file.
import { isTauri } from "./tauri";

let enabled = false;
let everything = false;

export type DebugLevel = "error" | "warn" | "info";
/** App Settings → Log Level. Only Errors is the default and what users
 *  are asked for first. */
export type DebugLogLevel = "errors" | "everything";

/** Loads the saved setting once at startup. Safe to call outside Tauri. */
export async function initDebugLog(): Promise<void> {
  if (!isTauri()) return;
  try {
    enabled = await rawInvoke<boolean>("get_debug_mode");
    everything = (await rawInvoke<DebugLogLevel>("get_debug_log_level")) === "everything";
  } catch {
    enabled = false;
  }
  installGlobalHandlers();
}

export async function getDebugMode(): Promise<boolean> {
  return rawInvoke<boolean>("get_debug_mode");
}

export async function setDebugMode(next: boolean): Promise<void> {
  await rawInvoke<void>("set_debug_mode", { enabled: next });
  enabled = next;
}

export async function getDebugLogLevel(): Promise<DebugLogLevel> {
  return rawInvoke<DebugLogLevel>("get_debug_log_level");
}

export async function setDebugLogLevel(level: DebugLogLevel): Promise<void> {
  await rawInvoke<void>("set_debug_log_level", { level });
  everything = level === "everything";
}

export async function openLogFolder(): Promise<void> {
  await rawInvoke<void>("open_log_folder");
}

/** Fire-and-forget: never throws and never waits. */
export function logToApp(level: DebugLevel, message: string): void {
  // Only Errors drops "info" in Rust too; skipping it here saves the call.
  if (!enabled || !isTauri() || (level === "info" && !everything)) return;
  void rawInvoke<void>("debug_log_frontend", { level, message }).catch(() => {});
}

/** An error's message plus its stack when there is one, for the log. */
export function describeError(err: unknown): string {
  if (err instanceof Error) {
    return err.stack && !err.stack.includes(err.message)
      ? `${err.name}: ${err.message}\n${err.stack}`
      : (err.stack ?? `${err.name}: ${err.message}`);
  }
  if (typeof err === "string") return err;
  try {
    return JSON.stringify(err);
  } catch {
    return String(err);
  }
}

// Straight to Tauri rather than through tauri.ts's invokeCommand: that
// wrapper logs its own failures through logToApp, and a failing log call
// must not log itself.
function rawInvoke<T>(cmd: string, args?: Record<string, unknown>): Promise<T> {
  if (!window.__TAURI__) return Promise.reject(new Error("Not running inside Tauri"));
  return window.__TAURI__.core.invoke<T>(cmd, args);
}

let handlersInstalled = false;

function installGlobalHandlers(): void {
  if (handlersInstalled) return;
  handlersInstalled = true;
  window.addEventListener("error", (event) => {
    const where = event.filename ? ` (${event.filename}:${event.lineno}:${event.colno})` : "";
    logToApp("error", `Uncaught error${where}: ${describeError(event.error ?? event.message)}`);
  });
  window.addEventListener("unhandledrejection", (event) => {
    logToApp("error", `Unhandled promise rejection: ${describeError(event.reason)}`);
  });
}
