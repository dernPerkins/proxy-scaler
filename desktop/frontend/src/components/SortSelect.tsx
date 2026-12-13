import { useProject } from "../context/ProjectContext";
import type { SortPrimary } from "../api/types";
import SelectMenu from "./SelectMenu";

// The one card-sort control, rendered on the Decklist, PDF, and ZIP
// pages. One component (rather than three copies of the dropdown) because
// the value is shared, persisted project state that decides both the
// Decklist display order and the printed/exported output order — the
// options must never drift between pages.
//
// The dropdown and its direction arrow are one joined control: the arrow
// flips Ascending and Descending for the chosen sort. Manual has no
// direction, so there the arrow dims rather than disappearing, and the
// control keeps its width (.scratch/sort-direction-prototype).
//
// The label sits outside the options ("Sort" + "Name"), not inside them
// ("Sort: Name"): the options are the values, and a caller that already
// labels the control (the PDF tab's "Card sorting" field) passes
// `label={null}` for the bare control rather than getting a second label.
const SORTS: SortPrimary[] = [
  "Manual",
  "Name",
  "Type",
  "Mana Value",
  "Color",
  "Rarity",
  "Set",
  "Dual Faced",
];

export default function SortSelect({ label = "Sort" }: { label?: string | null }) {
  const { settings, setSettings } = useProject();
  const manual = settings.sort_primary === "Manual";
  const descending = settings.sort_descending && !manual;
  const direction = descending ? "Descending" : "Ascending";
  const control = (
    <div className="sort-joined">
      <SelectMenu
        ariaLabel={label ?? "Card sorting"}
        // Manual is the order dragged into the Decklist's Grid view; a drag
        // there switches to it. The other sorts leave it stored, not erased.
        options={SORTS.map((sort) => ({ value: sort, label: sort }))}
        value={settings.sort_primary}
        onChange={(value) => setSettings((s) => ({ ...s, sort_primary: value as SortPrimary }))}
      />
      <button
        type="button"
        className="icon-btn"
        title={manual ? "Manual Order Has No Direction" : direction}
        aria-label={`Sort Direction: ${direction}`}
        disabled={manual}
        onClick={() => setSettings((s) => ({ ...s, sort_descending: !s.sort_descending }))}
      >
        <svg
          className="icon-btn-svg"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth={2.4}
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          {descending ? (
            <>
              <path d="M12 4v15" />
              <path d="M6 13l6 6 6-6" />
            </>
          ) : (
            <>
              <path d="M12 20V5" />
              <path d="M6 11l6-6 6 6" />
            </>
          )}
        </svg>
      </button>
    </div>
  );
  if (label == null) return control;
  return (
    <div className="sort-select">
      <span>{label}</span>
      {control}
    </div>
  );
}
