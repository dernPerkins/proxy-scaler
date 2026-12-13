import { useEffect, useMemo, useRef, useState } from "react";
import type { CardRow } from "../api/project";
import { formatDecklistText } from "../deckEntries";
import { toast } from "../toasts";
import ModalOverlay from "./ModalOverlay";

/** Modal displaying the current decklist as scrollable Moxfield/Archidekt-style
 *  text with a one-click Copy To Clipboard action. */
export default function ExportDecklistModal({
  cards,
  onClose,
}: {
  cards: readonly CardRow[];
  onClose: () => void;
}) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const copyTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [copied, setCopied] = useState(false);

  const text = useMemo(() => formatDecklistText(cards), [cards]);
  const totalCopies = useMemo(
    () => cards.reduce((sum, c) => sum + Math.max(1, Math.round(c.quantity ?? 1)), 0),
    [cards],
  );
  const hasCustoms = useMemo(() => cards.some((c) => c.custom_image_id != null), [cards]);

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  useEffect(() => {
    return () => {
      if (copyTimer.current) clearTimeout(copyTimer.current);
    };
  }, []);

  async function handleCopy() {
    let ok = false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        ok = true;
      }
    } catch {
      ok = false;
    }
    if (!ok && textareaRef.current) {
      try {
        textareaRef.current.focus();
        textareaRef.current.select();
        ok = document.execCommand("copy");
      } catch {
        ok = false;
      }
    }
    if (!ok) {
      toast("Couldn't copy to clipboard — select the text above and copy manually.", "err");
      return;
    }
    setCopied(true);
    if (copyTimer.current) clearTimeout(copyTimer.current);
    copyTimer.current = setTimeout(() => setCopied(false), 2000);
  }

  return (
    <ModalOverlay onClick={onClose}>
      <div
        className="modal export-decklist-modal"
        role="dialog"
        aria-label="Export Decklist"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-head">
          <h3>Export Decklist</h3>
          <span className="export-decklist-meta">
            {totalCopies} {totalCopies === 1 ? "card" : "cards"} · {cards.length} unique
          </span>
        </div>
        <div className="modal-body export-decklist-body">
          <textarea
            ref={textareaRef}
            className="export-decklist-text"
            readOnly
            value={text}
            aria-label="Decklist text"
          />
          {hasCustoms && (
            <p className="hint" style={{ marginTop: 8 }}>
              Custom image cards are listed by name only (no set or collector number).
            </p>
          )}
        </div>
        <div className="modal-actions" style={{ marginTop: 12 }}>
          <button type="button" onClick={onClose}>
            Close
          </button>
          <button
            type="button"
            className="btn-primary"
            disabled={!text}
            onClick={() => void handleCopy()}
          >
            {copied ? "Copied!" : "Copy To Clipboard"}
          </button>
        </div>
      </div>
    </ModalOverlay>
  );
}
