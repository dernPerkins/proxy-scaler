// The Decklist's two hideable panels: the sidebar column (Cmd/Ctrl+B) and
// the Add Cards box above the deck (Cmd/Ctrl+I). Remembered app-wide like
// the Row/Grid view (deckViewMode.ts) — how the tab is laid out is the
// user's habit, nothing about what prints. The Grid view's card status (a
// small tile's dots, a large tile's foot) hides the same way, from the tab
// bar only, and is kept with them. So is the Grid's Bulk Actions Menu
// (components/BulkSelect.tsx), which App Settings shows or hides.
//
// An absent store reads as both shown, which is also what a plain browser
// dev tab (no Tauri, no store) gets.
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { projectApi, type DecklistPanel, type DecklistPanels } from "./api/project";
import { isTauri } from "./tauri";

const SHOWN: DecklistPanels = {
  sidebar_hidden: false,
  add_cards_hidden: false,
  card_status_hidden: false,
  bulk_menu_hidden: false,
};

const FIELD: Record<DecklistPanel, keyof DecklistPanels> = {
  sidebar: "sidebar_hidden",
  add_cards: "add_cards_hidden",
  card_status: "card_status_hidden",
  bulk_menu: "bulk_menu_hidden",
};

const decklistPanelsQuery = {
  queryKey: ["decklist-panels"],
  queryFn: () =>
    isTauri() ? projectApi.getDecklistPanels().catch(() => SHOWN) : SHOWN,
  staleTime: Infinity,
};

export function useDecklistPanels(): {
  sidebarHidden: boolean;
  addCardsHidden: boolean;
  cardStatusHidden: boolean;
  bulkMenuHidden: boolean;
  /** False until the saved state has loaded and been drawn, so a hidden
   *  state loading in at launch lands in place rather than sliding; every
   *  change after that (a shortcut, the tab bar's buttons, a tour) slides.
   *  Worked out from the shared query, not set by a toggle, because the
   *  toggles live in two places (DecklistPanelButtons in the tab bar, the
   *  shortcuts on the page) and only the page draws the panels. */
  animate: boolean;
  toggleSidebar: () => void;
  toggleAddCards: () => void;
  toggleCardStatus: () => void;
  toggleBulkMenu: () => void;
} {
  const queryClient = useQueryClient();
  const saved = useQuery(decklistPanelsQuery);
  const panels = saved.data ?? SHOWN;
  const loaded = saved.isSuccess;
  const [animate, setAnimate] = useState(loaded);
  useEffect(() => {
    if (!loaded || animate) return;
    // Two frames: the first lets the loaded state paint without the
    // transition, the second turns it on.
    let second = 0;
    const first = requestAnimationFrame(() => {
      second = requestAnimationFrame(() => setAnimate(true));
    });
    return () => {
      cancelAnimationFrame(first);
      cancelAnimationFrame(second);
    };
  }, [loaded, animate]);
  const save = useMutation({
    mutationFn: ({ panel, hidden }: { panel: DecklistPanel; hidden: boolean }) =>
      isTauri() ? projectApi.setDecklistPanelHidden(panel, hidden) : Promise.resolve(),
    // The write failed: show what is actually stored again.
    onError: () => queryClient.invalidateQueries({ queryKey: decklistPanelsQuery.queryKey }),
  });
  const toggle = (panel: DecklistPanel) => {
    const field = FIELD[panel];
    // Read from the cache, not the render's `panels`: two presses inside
    // one render would otherwise both flip the same stale value.
    const current = queryClient.getQueryData<DecklistPanels>(decklistPanelsQuery.queryKey) ?? SHOWN;
    const hidden = !current[field];
    // The panel moves at once; the store catches up (or falls back on
    // onError if it can't).
    queryClient.setQueryData(decklistPanelsQuery.queryKey, { ...current, [field]: hidden });
    save.mutate({ panel, hidden });
  };
  return {
    sidebarHidden: panels.sidebar_hidden,
    addCardsHidden: panels.add_cards_hidden,
    // A store written before this flag existed has no field for it.
    cardStatusHidden: panels.card_status_hidden ?? false,
    bulkMenuHidden: panels.bulk_menu_hidden ?? false,
    animate,
    toggleSidebar: () => toggle("sidebar"),
    toggleAddCards: () => toggle("add_cards"),
    toggleCardStatus: () => toggle("card_status"),
    toggleBulkMenu: () => toggle("bulk_menu"),
  };
}
