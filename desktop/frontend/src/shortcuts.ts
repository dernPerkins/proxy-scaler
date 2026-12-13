// App-wide keyboard shortcuts: which modifier counts, how to name it, and
// when a shortcut should stay quiet.
//
// The handlers themselves live next to the thing they drive — the tab
// switcher (1–7, P for PDF, E for Export) in App.tsx beside the tab list,
// New in ProjectBar.tsx beside the New button, Import/Generate all/
// Download all and the B (sidebar) / I (Add Cards) toggles in
// DecklistPage.tsx, K (palette) and T (Tokens Only) in AddCards.tsx —
// so a shortcut can never drift from the click it stands in for. The
// first two work on every tab; a page's own exist only while it shows.

// Cmd on macOS, Ctrl everywhere else: the platform's own "app command"
// key, matching what the browser and every other desktop app on that OS
// use for the same gestures. The other one is deliberately not accepted
// as an alias — Ctrl+N on a Mac is emacs-style next-line in text fields,
// and taking it away from an input would be a regression, not a bonus.
const IS_MAC =
  typeof navigator !== "undefined" && /Mac|iPhone|iPad|iPod/.test(navigator.platform);

/** True when the event carries this platform's shortcut modifier and
 *  nothing else that would make it a different chord (Alt, or the other
 *  modifier). Shift is left alone so a caller can decide about it. */
export function hasShortcutModifier(e: KeyboardEvent): boolean {
  const primary = IS_MAC ? e.metaKey : e.ctrlKey;
  const other = IS_MAC ? e.ctrlKey : e.metaKey;
  return primary && !other && !e.altKey;
}

/** The same question of a click: ⌘+Click on a Mac, Ctrl+Click elsewhere.
 *  (Control+Click on a Mac never gets here: it is the right-click.) */
export function hasClickModifier(e: { metaKey: boolean; ctrlKey: boolean; altKey: boolean }): boolean {
  const primary = IS_MAC ? e.metaKey : e.ctrlKey;
  const other = IS_MAC ? e.ctrlKey : e.metaKey;
  return primary && !other && !e.altKey;
}

/** How to write the modifier in tooltips: "⌘" on a Mac, "Ctrl" elsewhere. */
export function shortcutLabel(key: string): string {
  return IS_MAC ? `⌘${key}` : `Ctrl+${key}`;
}

/** The Return key as each OS writes it on a key hint: "↩" on a Mac,
 *  "Enter" elsewhere. `shortcutLabel(ENTER_KEY)` is "⌘↩" / "Ctrl+Enter". */
export const ENTER_KEY = IS_MAC ? "↩" : "Enter";

/** The same for an Alt chord: "⌥" (Option) on a Mac, "Alt" elsewhere. */
export function altLabel(key: string): string {
  return IS_MAC ? `⌥${key}` : `Alt+${key}`;
}

/** Step direction (+1 down, -1 up, 0 none) for keyboard list navigation.
 *  Supports plain ArrowUp/ArrowDown on all platforms plus Vim motions:
 *  ⌃J/⌃K on macOS (avoiding ⌥J/K dead-key character entry) and Alt+J/Alt+K
 *  on Windows/Linux (avoiding Ctrl+K which opens the command palette). */
export function listNavigationStep(e: {
  key: string;
  code?: string;
  ctrlKey: boolean;
  metaKey: boolean;
  altKey: boolean;
  shiftKey: boolean;
}): -1 | 0 | 1 {
  if (!e.ctrlKey && !e.metaKey && !e.altKey) {
    if (e.key === "ArrowDown") return 1;
    if (e.key === "ArrowUp") return -1;
    return 0;
  }
  const vimMod = IS_MAC
    ? e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey
    : e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey;
  if (!vimMod) return 0;
  const key = e.code || e.key.toLowerCase();
  if (key === "KeyJ" || key === "j") return 1;
  if (key === "KeyK" || key === "k") return -1;
  return 0;
}

/** Platform-appropriate label for the Vim list-navigation shortcut. */
export function vimListNavLabel(): string {
  return IS_MAC ? "⌃J/K" : "Alt+J/K";
}

/** The Grid's zoom keys (GridZoomDock.tsx), written as each OS writes
 *  them: "Ctrl++" reads as a typo. */
export const ZOOM_KEYS_LABEL = IS_MAC ? "⌘+ and ⌘−" : "Ctrl+Plus and Ctrl+Minus";

/** True while something is asking the user a question — a confirm, a
 *  progress modal, the image viewer, a tutorial step. Shortcuts stay out
 *  of it: switching tabs would unmount a page-level viewer, and New would
 *  double-trigger under its own "Discard this project?" confirm. Checked
 *  in the DOM rather than through state because every modal in the app
 *  portals through ModalOverlay (one class) and the tour draws in one
 *  root; there is no state that knows about all of them. */
export function isDialogOpen(): boolean {
  return document.querySelector(".modal-overlay, .tour-root") != null;
}
