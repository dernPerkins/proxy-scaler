// What the Grid view draws for its bulk selection (bulkSelect.ts): the
// check on a selected tile, the Page label's checkbox, the tab bar's Select
// pill, and the Bulk Actions Menu — a dock of icons at bottom-centre while
// Select Mode is on. The dock can be hidden in App Settings ("Show Bulk
// Actions Menu"); the same actions are always on a selected tile's
// right-click menu.
import type { ReactNode } from "react";
import {
  bulkIsSelected,
  bulkTargets,
  bulkTogglePage,
  endBulkSelect,
  startBulkSelect,
  useBulkSelection,
} from "../bulkSelect";
import type { DeckCopy } from "../deckEntries";
import { hasClickModifier, shortcutLabel } from "../shortcuts";

/** One of the five bulk actions, as the Decklist page builds them for the
 *  current selection. */
export interface BulkAction {
  key: "back" | "download" | "upscale" | "add" | "remove";
  label: string;
  title: string;
  disabled?: boolean;
  danger?: boolean;
  run: () => void;
}

/** "9 Copies Selected". */
export function bulkCountLabel(count: number): string {
  return `${count} ${count === 1 ? "Copy" : "Copies"} Selected`;
}

/** The Page label: ⌘/Ctrl+Click toggles the page, and Select Mode gives
 *  it a checkbox. */
export function BulkPageHead({
  page,
  copies,
  children,
}: {
  page: readonly DeckCopy[];
  copies: readonly DeckCopy[];
  children: ReactNode;
}) {
  const { selected, mode } = useBulkSelection();
  const keys = bulkTargets(page, copies);
  const picked = keys.filter((k) => selected.has(k)).length;
  const all = keys.length > 0 && picked === keys.length;
  return (
    <header
      className={"deck-page-head mono" + (picked > 0 ? " has-picked" : "")}
      title={`${shortcutLabel("Click")} to select this page`}
      onClick={(e) => {
        if ((e.target as HTMLElement).closest("input")) return;
        if (hasClickModifier(e)) bulkTogglePage(page, copies);
      }}
    >
      {mode && (
        <input
          type="checkbox"
          aria-label="Select this page"
          checked={all}
          ref={(el) => {
            if (el) el.indeterminate = picked > 0 && !all;
          }}
          onChange={() => bulkTogglePage(page, copies)}
        />
      )}
      <span>{children}</span>
    </header>
  );
}

/** Painted over a tile's art: the tint and corner check of a selected
 *  tile, or the empty box Select Mode shows on every tile. */
export function BulkTileMark({ copy, copies }: { copy: DeckCopy; copies: readonly DeckCopy[] }) {
  const { selected, mode } = useBulkSelection();
  const on = bulkIsSelected(copy, copies, selected);
  // One selection, one check: the pair's is on the front. The transform
  // tile takes the tint only.
  const front = copy.face === 0;
  if (!on && !(front && mode)) return null;
  return (
    <span className={"bulk-mark" + (on ? " is-on" : "")} aria-hidden="true">
      {front && <span className="bulk-mark-box">{on ? "✓" : ""}</span>}
    </span>
  );
}

/** The tab bar's Select pill (DecklistPanelButtons.tsx): Select Mode's
 *  switch, filled while it is on. */
export function BulkSelectPill() {
  const { mode } = useBulkSelection();
  const label = mode ? "Done Selecting" : "Select Cards";
  return (
    <button
      type="button"
      className={"reveal-btn reveal-btn-wide" + (mode ? " bulk-pill-on" : "")}
      aria-label={label}
      aria-pressed={mode}
      title={mode ? "Esc" : `${shortcutLabel("Click")} a card`}
      onClick={() => (mode ? endBulkSelect() : startBulkSelect())}
    >
      <span className="reveal-btn-icon" aria-hidden="true">
        <svg className="reveal-btn-svg" viewBox="0 0 12 12">
          <rect x="1" y="1" width="10" height="10" rx="2.4" fill="none" stroke="currentColor" strokeWidth="1.3" />
          {mode && <path d="M3.4 6.2l1.8 1.8 3.5-3.9" fill="none" stroke="currentColor" strokeWidth="1.4" />}
        </svg>
      </span>
      <span className="reveal-btn-label">{label}</span>
    </button>
  );
}

// Line icons on a 24px grid, like RowIcons. Download, Upscale and Remove
// are the Row view's own.
const ICONS: Record<BulkAction["key"], ReactNode> = {
  // One card, face down: its border and the emblem a card back carries.
  back: (
    <>
      <rect x="6" y="3" width="12" height="18" rx="2" />
      <path d="M12 8l3 4-3 4-3-4z" />
    </>
  ),
  download: (
    <>
      <path d="M12 4v11M7 10l5 5 5-5" />
      <path d="M5 20h14" />
    </>
  ),
  upscale: (
    <>
      <path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8z" />
      <path d="M19 15l.8 2.2 2.2.8-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z" />
    </>
  ),
  // Two cards, one behind the other, and a plus on the new one.
  add: (
    <>
      <rect x="8" y="3" width="11" height="15" rx="2" />
      <path d="M5 7v12a2 2 0 0 0 2 2h8" />
      <path d="M13.5 8v5M11 10.5h5" />
    </>
  ),
  remove: (
    <>
      <path d="M4 7h16" />
      <path d="M10 11v6M14 11v6" />
      <path d="M6 7l1 13h10l1-13" />
      <path d="M9 7V4h6v3" />
    </>
  ),
};

/** The Bulk Actions Menu: a count, the five actions as icons (their names
 *  are the tooltips), and the × that leaves Select Mode. */
export function BulkActionsDock({ count, actions }: { count: number; actions: BulkAction[] }) {
  return (
    <div className="bulk-dock" role="toolbar" aria-label="Bulk actions">
      <span className="bulk-dock-count mono" title={count === 0 ? "Click Cards To Select" : bulkCountLabel(count)}>
        {count}
      </span>
      {actions.map((a) => (
        <button
          key={a.key}
          type="button"
          className={"bulk-dock-btn" + (a.danger ? " is-danger" : "")}
          aria-label={a.label}
          title={`${a.label} · ${a.title}`}
          disabled={count === 0 || a.disabled}
          onClick={a.run}
        >
          <svg
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            {ICONS[a.key]}
          </svg>
        </button>
      ))}
      <span className="bulk-dock-rule" />
      <button
        type="button"
        className="bulk-dock-x"
        aria-label="Done Selecting"
        title="Done Selecting · Esc"
        onClick={endBulkSelect}
      >
        ×
      </button>
    </div>
  );
}
