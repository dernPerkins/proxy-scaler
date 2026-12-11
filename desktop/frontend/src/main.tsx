import React from "react";
import ReactDOM from "react-dom/client";
import { MutationCache, QueryCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import PatchNotesPrompt from "./components/PatchNotesPrompt";
import ScreenCorners from "./components/ScreenCorners";
import TrueFullScreenPrompt from "./components/TrueFullScreenPrompt";
import UpdatePrompt from "./components/UpdatePrompt";
import ConnectGate from "./ConnectGate";
import { ConnectionProvider } from "./connection";
import { describeError, initDebugLog, logToApp } from "./debugLog";
import TutorialOverlay from "./tutorial/TutorialOverlay";
import "./styles.css";

// Debug Mode: every query and mutation failure reaches the log, including
// the many that a component catches and only shows as a line of text.
// No-ops while Debug Mode is off.
void initDebugLog();
const queryClient = new QueryClient({
  queryCache: new QueryCache({
    onError: (err, query) =>
      logToApp("error", `Query ${JSON.stringify(query.queryKey)} failed: ${describeError(err)}`),
  }),
  mutationCache: new MutationCache({
    onError: (err, _vars, _ctx, mutation) =>
      logToApp(
        "error",
        `Mutation ${mutation.options.mutationKey ? JSON.stringify(mutation.options.mutationKey) : "(unkeyed)"} failed: ${describeError(err)}`,
      ),
  }),
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      {/* Nothing under here mounts (so no query fires against the wrong
          base URL) until ConnectGate has actually resolved one — either
          by invoking the Tauri sidecar (Local) or confirming a remote
          host is reachable (Remote), or immediately in a plain browser
          tab where there's nothing to gate. */}
      {/* ConnectionProvider sits above the gate because the connection can
          also be switched mid-session from the Decklist settings sidebar —
          it isn't a launch-only decision any more. */}
      <ConnectionProvider>
        {/* Above ConnectGate on purpose: the update check must fire on
            LAUNCH, not on picking Local/Remote — the offer should be on
            screen even while the picker is. Safe up here because it
            talks only to Tauri commands (the manifest fetch happens in
            Rust), so it needs no connection, router, or query client —
            the wrong-base-URL hazard the gate exists for can't touch it. */}
        <UpdatePrompt />
        {/* Same reasoning as UpdatePrompt: the notes auto-open on LAUNCH,
            over the picker, and touch only Tauri commands. Mounted after
            it on purpose — portals stack in mount order, and the update
            offer outranks notes that installing it would make stale. */}
        <PatchNotesPrompt />
        {/* The one overlay every first-view tutorial draws in — up here
            so the connect screen's tour and the tabs' tours share it. */}
        <TutorialOverlay />
        {/* The one-time warning before View → Toggle True Full Screen
            (macOS). Up here for the same reason as UpdatePrompt: the mode
            can be entered from the very first screen, before Local/Remote
            is picked, and the warning touches only Tauri commands.
            Renders nothing until Rust asks for it. */}
        <TrueFullScreenPrompt />
        {/* True Full Screen's rounded screen corners, here so they cover
            every screen the mode can be entered from. */}
        <ScreenCorners />
        <ConnectGate>
          <BrowserRouter>
            <App />
          </BrowserRouter>
        </ConnectGate>
      </ConnectionProvider>
    </QueryClientProvider>
  </React.StrictMode>,
);
