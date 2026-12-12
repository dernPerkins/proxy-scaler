// The Grid view's bulk selection: which Copies are selected, and the
// gestures that select them. What is drawn for it is components/
// BulkSelect.tsx; what the bulk actions do is DecklistPage's.
//
// Selecting works as in the Finder or File Explorer: ⌘/Ctrl+Click adds or
// removes one tile, Shift+Click takes the range from the last tile toggled,
// ⌘/Ctrl+Click on a Page label takes the page, ⌘A takes everything, and a
// drag rectangle takes what it touches. A plain click is never a selecting
// gesture: on a tile it still opens the printing picker.
//
// Select Mode is the state the selection's chrome hangs off: the Bulk
// Actions Menu and the Page labels' checkboxes. The tab bar's Select pill
// turns it on, and so does any selecting gesture. Escape (or the pill, or
// the dock's ×) leaves it and lets go of the selection.
//
// The drag rectangle works as in a file explorer: press on blank space in
// the Grid (between tiles, beside a page, an empty slot) and drag; every
// tile it touches is selected, replacing the selection. Holding ⌘/Ctrl or
// Shift adds to the selection instead, and lets the drag start on a tile
// (a plain press on a tile still picks it up to reorder). A plain click on
// blank space leaves Select Mode, as Escape does.
//
// A selection is a set of Copies (DeckCopy.key). A transform-side tile is
// not a Copy of its own: it stands for its matched front, so selecting it
// selects the front, and the pair counts once.
//
// Nothing here is saved. One module-level store, like toasts.ts, because
// the Grid, the Decklist page and the tab bar's pill sit in three different
// branches of the tree.
import { useEffect, useRef, useSyncExternalStore, type MouseEvent, type SyntheticEvent } from "react";
import type { DeckCopy } from "./deckEntries";
import { hasClickModifier, hasShortcutModifier, isDialogOpen } from "./shortcuts";

interface BulkState {
  selected: ReadonlySet<string>;
  /** The last tile toggled: where a Shift+Click range starts. */
  anchor: string | null;
  /** Select Mode: the dock and the Page checkboxes show. */
  mode: boolean;
}

let state: BulkState = { selected: new Set(), anchor: null, mode: false };
const listeners = new Set<() => void>();
function set(next: Partial<BulkState>) {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}
const subscribe = (l: () => void) => {
  listeners.add(l);
  return () => listeners.delete(l);
};

export function useBulkSelection(): BulkState {
  return useSyncExternalStore(subscribe, () => state);
}

/** Leave Select Mode, selecting nothing. */
export function endBulkSelect() {
  if (state.mode || state.selected.size > 0) set({ selected: new Set(), anchor: null, mode: false });
}

export function startBulkSelect() {
  set({ mode: true });
}

const isFront = (c: DeckCopy) => c.face === 0;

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
/** The Copy a tile selects: itself, or a transform tile's matched front. */
function target(tile: DeckCopy, copies: readonly DeckCopy[]): DeckCopy | null {
  return isFront(tile) ? tile : (fronts(copies).get(tile.key) ?? null);
}
/** The Copies a run of tiles selects, each once. */
export function bulkTargets(tiles: readonly DeckCopy[], copies: readonly DeckCopy[]): string[] {
  const keys = new Set<string>();
  for (const c of tiles) {
    const t = target(c, copies);
    if (t) keys.add(t.key);
  }
  return [...keys];
}

/** Whether a tile shows as selected: a transform tile when its front is. */
export function bulkIsSelected(
  tile: DeckCopy,
  copies: readonly DeckCopy[],
  selected: ReadonlySet<string>,
): boolean {
  const t = target(tile, copies);
  return t != null && selected.has(t.key);
}

function toggleKeys(keys: string[], on: boolean) {
  const next = new Set(state.selected);
  for (const k of keys) {
    if (on) next.add(k);
    else next.delete(k);
  }
  set({ selected: next, mode: true });
}

/** A click on a tile's art. True when the selection took it (⌘/Ctrl or
 *  Shift was held), so the Grid must not open the printing picker. */
export function bulkTileClick(e: MouseEvent, tile: DeckCopy, copies: readonly DeckCopy[]): boolean {
  if (!hasClickModifier(e) && !e.shiftKey) return false;
  const copy = target(tile, copies);
  if (!copy) return true;
  if (e.shiftKey && state.anchor != null) {
    const a = copies.findIndex((c) => c.key === state.anchor);
    const b = copies.findIndex((c) => c.key === copy.key);
    if (a >= 0 && b >= 0) {
      toggleKeys(bulkTargets(copies.slice(Math.min(a, b), Math.max(a, b) + 1), copies), true);
      return true;
    }
  }
  toggleKeys([copy.key], !state.selected.has(copy.key));
  set({ anchor: copy.key });
  return true;
}

/** Every tile on a page, or none of them if they were all selected. */
export function bulkTogglePage(page: readonly DeckCopy[], copies: readonly DeckCopy[]) {
  const keys = bulkTargets(page, copies);
  if (keys.length === 0) return;
  toggleKeys(keys, !keys.every((k) => state.selected.has(k)));
}

/** The tiles that move together when `tile` is picked up to reorder: the
 *  whole Selection (each selected front, and its transform tile) in Grid
 *  order, when `tile` is part of it. Null when the tile moves alone. */
export function bulkDragGroup(
  tile: DeckCopy,
  copies: readonly DeckCopy[],
  selected: ReadonlySet<string>,
): DeckCopy[] | null {
  if (!bulkIsSelected(tile, copies, selected)) return null;
  const members = copies.filter((c) => bulkIsSelected(c, copies, selected));
  return members.length > 1 ? members : null;
}

/** True while the Grid is dragging tiles to reorder them. Escape then
 *  belongs to the drag (it cancels it), not to Select Mode. */
export const bulkReorder = { active: false };

/** A press on a tile that belongs to the drag rectangle, not to the
 *  reorder drag: one with ⌘/Ctrl or Shift held. The Grid keeps it from
 *  dnd-kit. */
export function bulkOwnsPress(e: SyntheticEvent): boolean {
  if (e.type !== "pointerdown") return false;
  const n = e.nativeEvent as PointerEvent;
  return hasClickModifier(n) || n.shiftKey;
}

/** The Grid's selecting gestures that aren't a click on a tile: the drag
 *  rectangle, ⌘A, Escape. Mounted by the Decklist page while the Grid
 *  shows; leaving the Grid ends Select Mode. */
export function useBulkSelectGestures(copies: readonly DeckCopy[]) {
  const live = useRef(copies);
  live.current = copies;

  // A Copy that left the deck leaves the selection.
  useEffect(() => {
    const keys = new Set(copies.map((c) => c.key));
    if ([...state.selected].some((k) => !keys.has(k))) {
      set({ selected: new Set([...state.selected].filter((k) => keys.has(k))) });
    }
  }, [copies]);

  useEffect(() => endBulkSelect, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || isDialogOpen() || document.querySelector(".deck-menu")) return;
      if (bulkReorder.active) return;
      const t = e.target as HTMLElement | null;
      if (t?.closest("input, textarea, select, [contenteditable='true']")) return;
      if (e.key === "Escape" && (state.selected.size > 0 || state.mode)) {
        e.preventDefault();
        endBulkSelect();
      } else if (hasShortcutModifier(e) && !e.shiftKey && e.key.toLowerCase() === "a") {
        e.preventDefault();
        set({ selected: new Set(live.current.filter(isFront).map((c) => c.key)), mode: true });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // The drag rectangle. All imperative: it follows the pointer every frame,
  // scrolls the window near its top and bottom edges, and hit-tests the
  // tiles on screen by their boxes. Drawn in document coordinates, so it
  // grows as the window scrolls under a still pointer.
  useEffect(() => {
    let drag: { x: number; y: number; base: Set<string>; blank: boolean } | null = null;
    let box: HTMLDivElement | null = null;
    let pointer = { x: 0, y: 0 };
    let raf = 0;

    const update = () => {
      if (!drag) return;
      const x = pointer.x + window.scrollX;
      const y = pointer.y + window.scrollY;
      if (!box) {
        // Nothing is drawn until the pointer has travelled: a press
        // released in place stays a click.
        if (Math.hypot(x - drag.x, y - drag.y) < 5) return;
        box = document.createElement("div");
        box.className = "bulk-marquee";
        document.body.appendChild(box);
        document.documentElement.classList.add("bulk-marquee-on");
        window.getSelection()?.removeAllRanges();
        raf = requestAnimationFrame(tick);
      }
      const left = Math.min(x, drag.x);
      const top = Math.min(y, drag.y);
      const right = Math.max(x, drag.x);
      const bottom = Math.max(y, drag.y);
      Object.assign(box.style, {
        left: `${left}px`,
        top: `${top}px`,
        width: `${right - left}px`,
        height: `${bottom - top}px`,
      });
      const byKey = new Map(live.current.map((c) => [c.key, c]));
      const hit: DeckCopy[] = [];
      document.querySelectorAll<HTMLElement>(".deck-pages .deck-cell[data-copy-key]").forEach((el) => {
        const r = el.getBoundingClientRect();
        const l = r.left + window.scrollX;
        const t = r.top + window.scrollY;
        if (l < right && l + r.width > left && t < bottom && t + r.height > top) {
          const c = byKey.get(el.dataset.copyKey!);
          if (c) hit.push(c);
        }
      });
      set({ selected: new Set([...drag.base, ...bulkTargets(hit, live.current)]), mode: true });
    };
    const tick = () => {
      if (!box) return;
      const edge = 60;
      if (pointer.y < edge) window.scrollBy(0, -14);
      else if (pointer.y > window.innerHeight - edge) window.scrollBy(0, 14);
      update();
      raf = requestAnimationFrame(tick);
    };
    const end = () => {
      cancelAnimationFrame(raf);
      box?.remove();
      box = null;
      drag = null;
      document.documentElement.classList.remove("bulk-marquee-on");
    };

    const onDown = (e: PointerEvent) => {
      if (e.button !== 0 || isDialogOpen()) return;
      const t = e.target as HTMLElement | null;
      if (!t?.closest?.(".deck-pages") || t.closest("button, input, a")) return;
      const add = hasClickModifier(e) || e.shiftKey;
      const onTile = t.closest(".deck-cell") != null;
      if (onTile && !add) return;
      pointer = { x: e.clientX, y: e.clientY };
      drag = {
        x: e.pageX,
        y: e.pageY,
        base: add ? new Set(state.selected) : new Set(),
        blank: !onTile && !add,
      };
    };
    const onMove = (e: PointerEvent) => {
      if (!drag) return;
      pointer = { x: e.clientX, y: e.clientY };
      update();
    };
    const onUp = () => {
      if (!drag) return;
      if (box) {
        // The release would otherwise land as a click on whatever is under
        // it (a tile's art, the Page label).
        const swallow = (c: Event) => {
          c.stopPropagation();
          c.preventDefault();
        };
        window.addEventListener("click", swallow, { capture: true, once: true });
        setTimeout(() => window.removeEventListener("click", swallow, true), 0);
      } else if (drag.blank) {
        // A click on blank space is the dock's ×: out of Select Mode.
        endBulkSelect();
      }
      end();
    };
    window.addEventListener("pointerdown", onDown);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
    return () => {
      window.removeEventListener("pointerdown", onDown);
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      end();
    };
  }, []);
}
