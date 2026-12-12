// PROTOTYPE — throwaway. Four variants of bulk selection on the Decklist's
// Grid view, switchable via `?variant=` on the existing /decklist route:
//
//   A  Action Bar     a floating bar at bottom-centre while anything is selected
//   B  Head Takeover  the Decklist head's actions are swapped for the bulk ones
//   C  Menu Only      no chrome: the right-click menu, plus a count chip
//   D  Select Mode    a Select pill in the tab bar; plain clicks toggle
//
// Shared by all four: ⌘/Ctrl+Click a tile toggles it, Shift+Click takes the
// range, ⌘/Ctrl+Click a Page label toggles the page, ⌘A selects all, Escape
// clears. Right-clicking a selected tile opens the bulk menu in every
// variant (C has nothing else). A transform-side tile stands for its matched
// front: selecting it selects the front, the pair counts as one selection,
// and both tiles show it (the transform keeps its dashes, in the accent).
//
// The five actions are STUBS: each raises a toast saying what it would do.
// Nothing is saved and nothing in the deck changes. Delete once a variant
// wins (the verdict goes in .scratch/bulk-select-prototype/README.md).
import { useEffect, useSyncExternalStore, type MouseEvent, type ReactNode } from "react";
import type { DeckCopy } from "../deckEntries";
import { hasClickModifier, hasShortcutModifier, isDialogOpen, shortcutLabel } from "../shortcuts";
import { toast } from "../toasts";
import PrototypeSwitcher, { usePrototypeVariant, type PrototypeVariant } from "./PrototypeSwitcher";
import "./bulk-select.prototype.css";

export const BULK_VARIANTS: readonly PrototypeVariant[] = [
  { key: "A", name: "Action Bar" },
  { key: "B", name: "Head Takeover" },
  { key: "C", name: "Menu Only" },
  { key: "D", name: "Select Mode" },
];

// ---- the selection: one module-level store, so the Grid, the Decklist head
// and the tab bar's pill (three different branches of the tree) share it
// without threading props through the real components.

interface BulkState {
  selected: ReadonlySet<string>;
  /** The last tile toggled: where a Shift+Click range starts. */
  anchor: string | null;
  /** Variant D's Select Mode. */
  mode: boolean;
}

const EMPTY: BulkState = { selected: new Set(), anchor: null, mode: false };
let state: BulkState = EMPTY;
const listeners = new Set<() => void>();
function set(next: Partial<BulkState>) {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}
const subscribe = (l: () => void) => {
  listeners.add(l);
  return () => listeners.delete(l);
};

export function useBulk() {
  const s = useSyncExternalStore(subscribe, () => state);
  const variant = usePrototypeVariant(BULK_VARIANTS);
  return { ...s, variant };
}

const selectable = (c: DeckCopy) => c.face === 0;

// Which front a transform tile goes with: a card's k-th transform in print
// order with its k-th front — the same pairing the Grid's green hover
// outline uses (DeckGrid's partnerOf).
const frontsCache = new WeakMap<readonly DeckCopy[], Map<string, DeckCopy>>();
function fronts(copies: readonly DeckCopy[]): Map<string, DeckCopy> {
  let out = frontsCache.get(copies);
  if (out) return out;
  out = new Map();
  const byCard = new Map<number, { f: DeckCopy[]; t: DeckCopy[] }>();
  for (const c of copies) {
    let e = byCard.get(c.card.id);
    if (!e) byCard.set(c.card.id, (e = { f: [], t: [] }));
    (c.face === 1 ? e.t : e.f).push(c);
  }
  for (const { f, t } of byCard.values()) t.forEach((c, k) => f[k] && out!.set(c.key, f[k]));
  frontsCache.set(copies, out);
  return out;
}
/** The copy a tile selects: itself, or a transform tile's matched front. */
function target(copy: DeckCopy, copies: readonly DeckCopy[]): DeckCopy | null {
  return selectable(copy) ? copy : (fronts(copies).get(copy.key) ?? null);
}
/** The targets of a run of tiles, each once. */
function targets(tiles: readonly DeckCopy[], copies: readonly DeckCopy[]): string[] {
  const keys = new Set<string>();
  for (const c of tiles) {
    const t = target(c, copies);
    if (t) keys.add(t.key);
  }
  return [...keys];
}

/** Whether a tile shows as selected: a transform tile when its front is. */
export function bulkIsSelected(
  copy: DeckCopy,
  copies: readonly DeckCopy[],
  selected: ReadonlySet<string>,
): boolean {
  const t = target(copy, copies);
  return t != null && selected.has(t.key);
}

function clear() {
  set({ selected: new Set(), anchor: null, mode: false });
}

function toggleKeys(keys: string[], on: boolean) {
  const next = new Set(state.selected);
  for (const k of keys) {
    if (on) next.add(k);
    else next.delete(k);
  }
  set({ selected: next });
}

/** A click on a tile's art. True when the selection took it, so the Grid
 *  must not open the printing picker. */
export function bulkTileClick(
  e: MouseEvent,
  tile: DeckCopy,
  copies: readonly DeckCopy[],
  variant: string,
): boolean {
  const mod = hasClickModifier(e);
  // D takes plain clicks only while its mode is on; the others as soon as
  // anything is selected ("extend").
  const active = variant === "D" ? state.mode : state.selected.size > 0;
  if (!mod && !e.shiftKey && !active) return false;
  const copy = target(tile, copies);
  if (!copy) return true;
  if (e.shiftKey && state.anchor != null) {
    const a = copies.findIndex((c) => c.key === state.anchor);
    const b = copies.findIndex((c) => c.key === copy.key);
    if (a >= 0 && b >= 0) {
      toggleKeys(targets(copies.slice(Math.min(a, b), Math.max(a, b) + 1), copies), true);
      if (variant === "D") set({ mode: true });
      return true;
    }
  }
  toggleKeys([copy.key], !state.selected.has(copy.key));
  set({ anchor: copy.key, ...(variant === "D" ? { mode: true } : {}) });
  return true;
}

function togglePage(page: readonly DeckCopy[], copies: readonly DeckCopy[], variant: string) {
  const keys = targets(page, copies);
  if (keys.length === 0) return;
  const all = keys.every((k) => state.selected.has(k));
  toggleKeys(keys, !all);
  if (variant === "D") set({ mode: true });
}

// ---- the stub actions

export interface BulkAction {
  key: string;
  label: string;
  title: string;
  danger?: boolean;
  run: () => void;
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

function counts(copies: readonly DeckCopy[], selected: ReadonlySet<string>) {
  const picked = copies.filter((c) => selected.has(c.key));
  return { tiles: picked.length, cards: new Set(picked.map((c) => c.card.id)).size };
}

export function bulkCountLabel(copies: readonly DeckCopy[], selected: ReadonlySet<string>): string {
  return `${plural(counts(copies, selected).tiles, "Copy", "Copies")} Selected`;
}

/** The five bulk actions over the current selection. Card Back, Download
 *  and Upscale act on distinct Project Cards; Add and Remove on tiles. */
export function bulkActions(copies: readonly DeckCopy[], selected: ReadonlySet<string>): BulkAction[] {
  const { tiles, cards } = counts(copies, selected);
  const perCard = plural(cards, "Card", "Cards");
  const perCopy = plural(tiles, "Copy", "Copies");
  const stub = (what: string) => () =>
    toast(`${what} (Prototype: Nothing Changed)`, "info", { key: "bulk-select-proto" });
  return [
    {
      key: "back",
      label: "Card Back…",
      title: `Choose what the Reverse of ${perCard} prints`,
      run: stub(`Would Open Card Back For ${perCard}`),
    },
    {
      key: "download",
      label: "Download Original",
      title: `The full-size images of ${perCard}, without upscaling`,
      run: stub(`Would Download ${perCard}`),
    },
    {
      key: "upscale",
      label: "Upscale",
      title: `The art of ${perCard} to the selected DPIs`,
      run: stub(`Would Upscale ${perCard}`),
    },
    {
      key: "add",
      label: "Add Another Copy",
      title: `One more of each selected tile: ${perCopy} added`,
      run: stub(`Would Add ${perCopy}`),
    },
    {
      key: "remove",
      label: "Remove From Deck",
      title: `Just the selected tiles: ${perCopy} removed`,
      danger: true,
      run: () => {
        stub(`Would Remove ${perCopy}`)();
        // The real thing would leave nothing selected.
        clear();
      },
    },
  ];
}

// ---- pieces the Grid draws

/** The Page label, with whatever the variant adds to it. ⌘/Ctrl+Click on
 *  the label toggles the page in every variant. */
export function BulkPageHead({
  page,
  copies,
  children,
}: {
  page: readonly DeckCopy[];
  copies: readonly DeckCopy[];
  children: ReactNode;
}) {
  const { selected, variant, mode } = useBulk();
  const keys = targets(page, copies);
  const picked = keys.filter((k) => selected.has(k)).length;
  const all = keys.length > 0 && picked === keys.length;
  const box = variant === "B" || (variant === "D" && mode);
  return (
    <header
      className={"deck-page-head mono bulk-page-head" + (picked > 0 ? " has-picked" : "")}
      title={`${shortcutLabel("Click")} to select this page`}
      onClick={(e) => {
        if ((e.target as HTMLElement).closest("input, button")) return;
        if (hasClickModifier(e)) togglePage(page, copies, variant);
      }}
    >
      {box && (
        <input
          type="checkbox"
          aria-label="Select this page"
          checked={all}
          ref={(el) => {
            if (el) el.indeterminate = picked > 0 && !all;
          }}
          onChange={() => togglePage(page, copies, variant)}
        />
      )}
      <span>{children}</span>
      {variant === "A" && keys.length > 0 && (
        <button type="button" className="bulk-page-select" onClick={() => togglePage(page, copies, variant)}>
          {all ? "Deselect Page" : "Select Page"}
        </button>
      )}
    </header>
  );
}

/** Painted over a tile's art: the tint and corner check of a selected
 *  tile, or the empty box Select Mode shows on every tile. */
export function BulkTileMark({ copy, copies }: { copy: DeckCopy; copies: readonly DeckCopy[] }) {
  const { selected, variant, mode } = useBulk();
  const on = bulkIsSelected(copy, copies, selected);
  // One selection, one check: the pair's is on the front. The transform
  // tile takes the tint only.
  const front = selectable(copy);
  if (!on && !(front && variant === "D" && mode)) return null;
  return (
    <span className={"bulk-mark" + (on ? " is-on" : "")} aria-hidden="true">
      {front && <span className="bulk-mark-box">{on ? "✓" : ""}</span>}
    </span>
  );
}

// ---- pieces the Decklist page draws

function ActionButtons({ copies }: { copies: readonly DeckCopy[] }) {
  const { selected } = useBulk();
  return (
    <>
      {bulkActions(copies, selected).map((a) => (
        <button
          key={a.key}
          type="button"
          className={"btn-sm" + (a.danger ? " bulk-danger" : "")}
          title={a.title}
          disabled={selected.size === 0}
          onClick={a.run}
        >
          {a.label}
        </button>
      ))}
    </>
  );
}

/** B: stands in for the Decklist head's own actions while a selection
 *  exists; otherwise it is those actions, untouched. */
export function BulkHeadTakeover({ copies, children }: { copies: readonly DeckCopy[]; children: ReactNode }) {
  const { selected, variant } = useBulk();
  if (variant !== "B" || selected.size === 0) return <>{children}</>;
  return (
    <div className="decklist-actions bulk-head">
      <span className="bulk-count mono">{bulkCountLabel(copies, selected)}</span>
      <ActionButtons copies={copies} />
      <button type="button" className="btn-sm bulk-clear" onClick={clear}>
        Clear
      </button>
    </div>
  );
}

/** C: the only standing sign of a selection, beside the Ready Ring. */
export function BulkChip({ copies }: { copies: readonly DeckCopy[] }) {
  const { selected, variant } = useBulk();
  if (variant !== "C" || selected.size === 0) return null;
  return (
    <span className="bulk-chip mono" title="Right-click a selected tile for the bulk actions">
      {bulkCountLabel(copies, selected)}
      <button type="button" aria-label="Clear selection" onClick={clear}>
        ×
      </button>
    </span>
  );
}

/** D: the tab bar's Select pill (DecklistPanelButtons.tsx). */
export function BulkSelectPill() {
  const { variant, mode } = useBulk();
  if (!import.meta.env.DEV || variant !== "D") return null;
  return (
    <button
      type="button"
      className={"reveal-btn reveal-btn-wide" + (mode ? " bulk-pill-on" : "")}
      aria-label={mode ? "Done Selecting" : "Select Cards"}
      aria-pressed={mode}
      onClick={() => (mode ? clear() : set({ mode: true }))}
    >
      <span className="reveal-btn-icon" aria-hidden="true">
        <svg className="reveal-btn-svg" viewBox="0 0 12 12">
          <rect x="1" y="1" width="10" height="10" rx="2.4" fill="none" stroke="currentColor" strokeWidth="1.3" />
          {mode && <path d="M3.4 6.2l1.8 1.8 3.5-3.9" fill="none" stroke="currentColor" strokeWidth="1.4" />}
        </svg>
      </span>
      <span className="reveal-btn-label">{mode ? "Done Selecting" : "Select Cards"}</span>
    </button>
  );
}

/** Mounted once beside the zoom dock: the floating bar (A, D), the keys,
 *  the housekeeping and the variant switcher. */
export function BulkSelectChrome({ copies }: { copies: readonly DeckCopy[] }) {
  const { selected, variant, mode } = useBulk();

  // A copy that left the deck leaves the selection.
  useEffect(() => {
    const live = new Set(copies.map((c) => c.key));
    if ([...state.selected].some((k) => !live.has(k))) {
      set({ selected: new Set([...state.selected].filter((k) => live.has(k))) });
    }
  }, [copies]);
  // Leaving the Grid drops the selection.
  useEffect(() => () => clear(), []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || isDialogOpen() || document.querySelector(".deck-menu")) return;
      const t = e.target as HTMLElement | null;
      if (t?.closest("input, textarea, select, [contenteditable='true']")) return;
      if (e.key === "Escape" && (state.selected.size > 0 || state.mode)) {
        e.preventDefault();
        clear();
      } else if (hasShortcutModifier(e) && !e.shiftKey && e.key.toLowerCase() === "a") {
        e.preventDefault();
        set({
          selected: new Set(copies.filter(selectable).map((c) => c.key)),
          ...(variant === "D" ? { mode: true } : {}),
        });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [copies, variant]);

  const bar = (variant === "A" && selected.size > 0) || (variant === "D" && mode);
  return (
    <>
      {bar && (
        <div className="bulk-bar" role="toolbar" aria-label="Bulk actions">
          <span className="bulk-count mono">
            {selected.size > 0 ? bulkCountLabel(copies, selected) : "Click Cards To Select"}
          </span>
          <ActionButtons copies={copies} />
          <button type="button" className="btn-sm bulk-clear" onClick={clear}>
            {variant === "D" ? "Done" : "Clear"}
          </button>
        </div>
      )}
      <PrototypeSwitcher variants={BULK_VARIANTS} label="Bulk Select" />
    </>
  );
}
