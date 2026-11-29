// "Is the whole deck ready to print at what I have selected right now?" — the
// Cards header's answer, for both views. The Row view shows every card's
// status as you scroll and the Grid's small tiles show theirs as dots; this is
// the same question (cardCoverage.ts) summed over the deck: a ring that closes
// as cards become ready, the count beside it, and a popover with a bar for the
// originals and one per goal DPI at the selected model.
//
// It counts printed copies, as "Cards (N)" does. A copy is ready when its
// original and every goal DPI are done.
import { useEffect, useRef, useState } from "react";
import type { CardRow } from "../api/project";
import type { CustomImage } from "../api/types";
import { coverageFor, type Cover, type DisplayFace } from "../cardCoverage";
import { modelDisplayName } from "../constants";
import type { DeckCopy } from "../deckEntries";

type Tally = Record<Cover, number>;
const emptyTally = (): Tally => ({ done: 0, running: 0, pending: 0, failed: 0, none: 0 });
const BAR_ORDER: Cover[] = ["done", "running", "pending", "failed", "none"];

/** The furthest-from-ready state among a copy's original and goal DPIs. */
function worst(covers: Cover[]): Cover {
  for (const c of ["failed", "running", "pending"] as const) if (covers.includes(c)) return c;
  return covers.every((c) => c === "done") ? "done" : "none";
}

export interface DeckCoverageProps {
  copies: DeckCopy[];
  facesFor: (card: CardRow) => DisplayFace[];
  model: string;
  dpis: number[];
  library: ReadonlyMap<number, CustomImage>;
}

export default function DeckCoverage({ copies, facesFor, model, dpis: goalDpis, library }: DeckCoverageProps) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLSpanElement>(null);
  const nextUnready = useRef(0);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", esc);
    };
  }, [open]);

  if (copies.length === 0) return null;

  // Tallied every render: facesFor reads the 3s status poll, which is what
  // changes the answer.
  const dpis = [...goalDpis].sort((a, b) => a - b);
  const total = copies.length;
  const original = emptyTally();
  const targets = dpis.map((dpi) => ({ dpi, tally: emptyTally() }));
  const unready: DeckCopy[] = [];
  let ready = 0;
  let working = 0;
  let failed = 0;
  const byCard = new Map<number, Cover[]>();
  for (const copy of copies) {
    let covers = byCard.get(copy.card.id);
    if (!covers) {
      const c = coverageFor(copy.card, facesFor(copy.card), model, dpis, library);
      covers = [c.original, ...c.targets.map((t) => t.cover)];
      byCard.set(copy.card.id, covers);
    }
    original[covers[0]]++;
    targets.forEach((t, i) => t.tally[covers![i + 1]]++);
    const state = worst(covers);
    if (state === "done") ready++;
    else {
      unready.push(copy);
      if (state === "failed") failed++;
      else if (state !== "none") working++;
    }
  }
  const all = ready === total;

  // The Grid draws a tile per copy; the Row view a row per card.
  const showNextUnready = () => {
    if (unready.length === 0) return;
    const copy = unready[nextUnready.current++ % unready.length];
    const el =
      document.querySelector<HTMLElement>(`[data-copy-key="${CSS.escape(copy.key)}"]`) ??
      document.querySelector<HTMLElement>(`.card-row[data-card-id="${copy.card.id}"]`);
    if (!el) return;
    el.scrollIntoView({ block: "center", behavior: "smooth" });
    el.classList.remove("deck-cov-flash");
    void el.offsetWidth; // restart the animation on a repeat visit
    el.classList.add("deck-cov-flash");
  };

  const R = 7;
  const C = 2 * Math.PI * R;
  const readyLen = (ready / total) * C;
  const workLen = (working / total) * C;
  const rows = [
    { label: "Originals", tally: original },
    ...targets.map((t) => ({ label: `${t.dpi} DPI`, tally: t.tally })),
  ];
  return (
    <span className="deck-cov" ref={ref}>
      <button
        type="button"
        className={`deck-cov-pill${all ? " is-ready" : ""}`}
        aria-expanded={open}
        aria-haspopup="dialog"
        onClick={() => setOpen((o) => !o)}
      >
        <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden>
          <circle cx="9" cy="9" r={R} className="deck-cov-track" />
          {workLen > 0 && (
            <circle
              cx="9"
              cy="9"
              r={R}
              className="deck-cov-work"
              strokeDasharray={`${workLen} ${C}`}
              strokeDashoffset={-readyLen}
              transform="rotate(-90 9 9)"
            />
          )}
          <circle
            cx="9"
            cy="9"
            r={R}
            className="deck-cov-arc"
            strokeDasharray={`${readyLen} ${C}`}
            transform="rotate(-90 9 9)"
          />
          {all && <path d="M5.8 9.2l2.2 2.2 4.2-4.6" className="deck-cov-check" />}
        </svg>
        {all ? (
          <span>Ready to Print</span>
        ) : (
          <span>
            <b>{ready}</b> of {total} Ready
          </span>
        )}
        {failed > 0 && <i className="deck-cov-fail" title={`${failed} Failed`} />}
      </button>
      {open && (
        <div className="deck-cov-pop" role="dialog" aria-label="Deck Coverage">
          <div className="deck-cov-pop-head">
            <span>{modelDisplayName(model)}</span>
            <span>
              {ready} / {total}
            </span>
          </div>
          {rows.map((r) => (
            <div className="deck-cov-row" key={r.label}>
              <span>{r.label}</span>
              <span className="deck-cov-bar">
                {BAR_ORDER.filter((c) => r.tally[c] > 0).map((c) => (
                  <i key={c} className={`is-${c}`} style={{ flexGrow: r.tally[c] }} />
                ))}
              </span>
              <span className="deck-cov-row-n">
                {r.tally.done}
                <em> / {total}</em>
              </span>
            </div>
          ))}
          {(working > 0 || failed > 0) && (
            <div className="deck-cov-legend">
              {working > 0 && (
                <span>
                  <i className="is-running" /> {working} In Progress
                </span>
              )}
              {failed > 0 && (
                <span>
                  <i className="is-failed" /> {failed} Failed
                </span>
              )}
            </div>
          )}
          {!all && (
            <button type="button" className="deck-cov-next" onClick={showNextUnready}>
              Show Next Unready Card
            </button>
          )}
        </div>
      )}
    </span>
  );
}
