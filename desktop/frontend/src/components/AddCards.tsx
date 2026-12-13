// The Decklist tab's Add Cards area: a Search | List switch, the import
// language and Art From settings over one big field. Search lists matching
// cards as you type (Enter adds the highlighted card's default printing,
// ⌘Enter opens Card Search on it); List takes a pasted decklist. ⌘K opens
// a command palette that searches the same way and holds the other ways in
// (a pasted list, your own art, an MPC Fill order). Adding from files sits
// in the page's sidebar. Chosen from a prototype
// (.scratch/deck-add-prototype/). Tokens Only (the switch, or ⌘T) narrows
// both searches to tokens and emblems, which otherwise rank below every
// real card; the field and palette turn amber while it's on
// (.scratch/token-search-prototype/).
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
} from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, generationApi } from "../api/generation";
import {
  projectApi,
  type CardRow,
  type ImportArtSource,
  type ResolvedImportCard,
} from "../api/project";
import type { CardSearchHit, CardVariant, MpcCard } from "../api/types";
import { useServerVersion } from "../config";
import { useProject } from "../context/ProjectContext";
import { useImageCacheSetting } from "../imageOrigin";
import { importMpcArt } from "../mpcFill";
import { registerCustomCards } from "../syncCustoms";
import { errorText, toast } from "../toasts";
import ModalOverlay from "./ModalOverlay";
import SelectMenu from "./SelectMenu";
import SplitPill from "./SplitPill";
import {
  ENTER_KEY,
  hasShortcutModifier,
  listNavigationStep,
  shortcutLabel,
  vimListNavLabel,
} from "../shortcuts";
import { PrintingGridModal, type PickerSource } from "./PrintingPicker";

/** The project's import settings, which searches and adds follow too. */
export interface AddCardsSettings {
  languages: string[];
  lang: string;
  setLang: (value: string) => void;
  /** "All Languages": match any language, best effort. */
  langAny: boolean;
  setLangAny: (value: boolean) => void;
  artSource: ImportArtSource;
  setArtSource: (value: ImportArtSource) => void;
  /** Why MPC Fill art can't be chosen, or null when it can. */
  mpcArtUnavailable: string | null;
}

interface AddCardsProps {
  /** The pasted decklist (the page owns it, so it outlives the tab). */
  draft: string;
  setDraft: (text: string) => void;
  onImport: () => void;
  canImport: boolean;
  importing: boolean;
  /** Why importing can't run, as the import button's tooltip. */
  importTitle?: string;
  /** Under the area: the import's progress, failed lines, and so on. */
  notes: ReactNode;
  onChooseFiles: () => void;
  onChooseOrder: () => void;
  orderDisabled: boolean;
  settings: AddCardsSettings;
  /** Rows a search or Card Search just added, for Art From: MPC Fill's
   *  automatic pick. */
  afterAdd: (added: CardRow[]) => void;
  /** Tokens Only: searches and the list import match only tokens and
   *  emblems. The page owns it, since its ⌘Enter imports too. */
  tokensOnly: boolean;
  setTokensOnly: Dispatch<SetStateAction<boolean>>;
}

const TOKEN_LIST_PLACEHOLDER =
  "One token per line - 1 Treasure (ttrk) 26\n3 Goblin (tfrc) 9\n2 Clue";
const listPlaceholder = (tokensOnly: boolean) =>
  tokensOnly ? TOKEN_LIST_PLACEHOLDER : LIST_PLACEHOLDER;
const LIST_PLACEHOLDER =
  "One card per line — 4 Card Name (set) 123\n1 Sol Ring (c21) 263\n4 Lightning Bolt";

export default function AddCards(props: AddCardsProps) {
  const { draft, settings } = props;
  const lang = settings.langAny ? null : settings.lang;
  const adds = useDeckAdds(props.afterAdd);
  const [cardSearchFor, setCardSearchFor] = useState<CardSearchHit | null | undefined>(undefined);
  // One Tokens Only for the field, the list and the palette, kept after an
  // add so several tokens go in a row.
  const { tokensOnly, setTokensOnly } = props;
  const quick = useQuickAdd(lang, adds, (hit) => setCardSearchFor(hit), tokensOnly);
  const { mode, setMode, chooseMode } = useAddMode(draft);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const fieldRef = useRef<HTMLInputElement>(null);
  useCmdK(() => setPaletteOpen(true));
  const listRef = useRef<HTMLTextAreaElement>(null);
  // The switch and ⌘T / Ctrl+T both flip Tokens Only, for Search and List
  // alike. Outside the palette, the field or list then takes focus.
  const paletteOpenRef = useRef(paletteOpen);
  paletteOpenRef.current = paletteOpen;
  function toggleTokens() {
    setTokensOnly((on) => !on);
    if (!paletteOpenRef.current) {
      setTimeout(() => (mode === "search" ? fieldRef : listRef).current?.focus(), 0);
    }
  }
  useCmdT(toggleTokens);
  const lineCount = countLines(draft);

  // A list that imports in full flips back to Search, ready for the next
  // card. Lines that failed stay in the box (listed under it) to fix.
  const wasImporting = useRef(false);
  useEffect(() => {
    if (wasImporting.current && !props.importing && !draft.trim()) {
      setMode("search");
      setTimeout(() => fieldRef.current?.focus(), 0);
    }
    wasImporting.current = props.importing;
  }, [props.importing, draft]);

  return (
    <div className="add-cards" data-tour="add-cards">
      {/* Three columns over the field: how to add, the language centred,
          and where the art comes from. */}
      <div className="add-cards-head">
        <span className="add-cards-head-left">
          <SplitPill
            ariaLabel="Add cards by"
            value={mode}
            onChange={chooseMode}
            options={[
              { value: "search", label: "Search", title: "Find cards by name" },
              { value: "paste", label: "List", title: "Paste a list, one card per line" },
            ]}
          />
          <TokensOnlySwitch on={tokensOnly} toggle={toggleTokens} />
        </span>
        {/* The language adds demand ("strictly literal": a card without a
            version in this language errors and is not added), unless All
            Languages hands matching back to best effort. */}
        <span className="add-cards-lang">
          <SelectMenu
            ariaLabel="Card language to add"
            title="Card language to add"
            options={settings.languages.map((l) => ({ value: l, label: l.toUpperCase() }))}
            value={settings.lang}
            disabled={settings.langAny}
            onChange={settings.setLang}
          />
          <label className="check" title="Match any language, best effort">
            <input
              type="checkbox"
              checked={settings.langAny}
              onChange={(e) => settings.setLangAny(e.target.checked)}
            />
            All Languages
          </label>
        </span>
        {/* MPC Fill still matches each card against Scryfall (that's the
            card), then prints MPC Fill's top art for every face in its
            place. */}
        <span className="import-art-source add-cards-art">
          <span className="hint">Art From</span>
          <SplitPill
            ariaLabel="Where added cards' art comes from"
            value={settings.artSource}
            onChange={settings.setArtSource}
            options={[
              {
                value: "scryfall",
                label: "Scryfall",
                title: "Each card's own printing (upscaled when you Generate)",
              },
              {
                value: "mpc",
                label: "MPC Fill",
                title:
                  settings.mpcArtUnavailable ??
                  "MPC Fill's top community art for every face, picked automatically. Change any of them from the card's printing button.",
                disabled: settings.mpcArtUnavailable != null,
              },
            ]}
          />
        </span>
      </div>

      {mode === "search" ? (
        <div className={`add-cards-field${tokensOnly ? " tokens-only" : ""}`}>
          <SearchGlyph />
          <input
            ref={fieldRef}
            value={quick.query}
            placeholder={
              quick.placeholder ??
              (tokensOnly ? "Add Tokens - type a token name" : "Add Cards - type a card name")
            }
            onChange={(e) => quick.setQuery(e.target.value)}
            onKeyDown={quick.onKeyDown}
            onFocus={() => quick.setOpen(true)}
            onBlur={() => setTimeout(() => quick.setOpen(false), 120)}
            aria-label="Add Cards"
          />
          <button
            type="button"
            className="add-cards-kbd"
            title="Open the command palette"
            onClick={() => setPaletteOpen(true)}
          >
            <kbd>{shortcutLabel("K")}</kbd>
          </button>
          {quick.open && <ResultList quick={quick} className="add-cards-sheet" />}
        </div>
      ) : (
        <div className={`add-cards-paste${tokensOnly ? " tokens-only" : ""}`}>
          <textarea
            ref={listRef}
            className="add-cards-list"
            value={draft}
            onChange={(e) => props.setDraft(e.target.value)}
            rows={6}
            placeholder={listPlaceholder(tokensOnly)}
            onKeyDown={(e) => onImportKey(e, props.canImport, props.onImport)}
            autoFocus
          />
          <div className="add-cards-paste-bar">
            <button
              type="button"
              className="btn-primary"
              onClick={props.onImport}
              disabled={!props.canImport}
              title={props.importTitle}
            >
              {importLabel(props.importing, lineCount, tokensOnly)}
            </button>
          </div>
        </div>
      )}
      {props.notes}

      {paletteOpen && (
        <Palette
          {...props}
          lang={lang}
          adds={adds}
          onClose={() => setPaletteOpen(false)}
          onCardSearch={(hit) => {
            setPaletteOpen(false);
            setCardSearchFor(hit);
          }}
        />
      )}
      {cardSearchFor !== undefined && (
        <CardSearchModal
          lang={lang}
          adds={adds}
          initial={cardSearchFor}
          onClose={() => setCardSearchFor(undefined)}
        />
      )}
    </div>
  );
}

const countLines = (text: string) => text.split("\n").filter((l) => l.trim()).length;

type AddMode = "search" | "paste";

/** Search or List. Opens the way the user last chose (saved across
 *  restarts; see project_store.rs), or on List while a pasted list is
 *  still waiting. Only the user's own choice is saved: the flip back to
 *  Search after a list imports is the app's, so it doesn't count. */
function useAddMode(draft: string) {
  const queryClient = useQueryClient();
  const saved = useQuery({
    queryKey: ["add-cards-mode"],
    queryFn: () => projectApi.getAddCardsMode(),
    staleTime: Infinity,
  });
  const save = useMutation({
    mutationFn: (mode: AddMode) => projectApi.setAddCardsMode(mode),
    onSuccess: (_data, mode) => queryClient.setQueryData(["add-cards-mode"], mode),
  });
  // null until set this session: the saved choice may still be loading.
  const [chosen, setChosen] = useState<AddMode | null>(draft.trim() ? "paste" : null);
  const mode: AddMode = chosen ?? saved.data ?? "search";
  return {
    mode,
    setMode: setChosen,
    chooseMode: (next: AddMode) => {
      setChosen(next);
      save.mutate(next);
    },
  };
}

/** ⌘Enter / Ctrl+Enter in a list box: Import, as its button would. Kept
 *  from the page's own ⌘Enter, which stays quiet in the palette (a dialog)
 *  and would otherwise import twice from the Decklist's box. */
function onImportKey(
  e: ReactKeyboardEvent<HTMLTextAreaElement>,
  canImport: boolean,
  importNow: () => void,
) {
  if (e.key !== "Enter" || !hasShortcutModifier(e.nativeEvent) || e.shiftKey) return;
  e.preventDefault();
  e.stopPropagation();
  if (canImport) importNow();
}

function importLabel(importing: boolean, lines: number, tokensOnly: boolean) {
  if (importing) return "Importing…";
  const [one, many] = tokensOnly ? ["Token", "Tokens"] : ["Card", "Cards"];
  if (lines === 0) return `Import ${many}`;
  return `Import ${lines} ${lines === 1 ? one : many}`;
}

// ---------------------------------------------------------------------------
// Searching and adding

function useDebounced<T>(value: T, ms: number): T {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(value), ms);
    return () => clearTimeout(timer);
  }, [value, ms]);
  return settled;
}

/** Cards matching `query` (fuzzy, by name, local to the server). `lang`
 *  null is All Languages. */
export function useCardSearch(query: string, lang: string | null, limit = 8, tokens = false) {
  const q = useDebounced(query.trim(), 120);
  const search = useQuery({
    queryKey: ["card-search", q, lang, limit, tokens],
    queryFn: () =>
      generationApi.searchCards(q, { lang: lang ?? "en", strictLang: lang != null, limit, tokens }),
    enabled: q.length >= 2,
    placeholderData: keepPreviousData,
    staleTime: 60_000,
  });
  const hits = q.length >= 2 ? (search.data?.results ?? []) : [];
  const noCorpus = search.error instanceof ApiError && search.error.status === 404;
  // Settled: what's shown answers what's typed (not a debounce or a
  // request behind it), so "no matches" never flashes mid-typing.
  const settled = q === query.trim() && !search.isFetching;
  return { hits, noCorpus, error: search.error, settled, tokens };
}

type CardSearch = ReturnType<typeof useCardSearch>;
type DeckAdds = ReturnType<typeof useDeckAdds>;

/** Adding one printing, or one printing with MPC Fill art on a face, to
 *  the deck, counting this session's adds for the palette and Card
 *  Search. */
function useDeckAdds(afterAdd: (added: CardRow[]) => void) {
  const { cards, decklistText, importResolvedCards, addCardWithFaceArt, projectTag } =
    useProject();
  const queryClient = useQueryClient();
  const serverVersion = useServerVersion();
  const [added, setAdded] = useState(0);
  const cardsRef = useRef(cards);
  cardsRef.current = cards;

  /** The printing as an import line the store takes, matched first so its
   *  names (printed, flavor) are the ones an import would store. */
  async function resolved(v: CardVariant): Promise<ResolvedImportCard> {
    const line = `1 ${v.name} (${v.set_code}) ${v.collector_number}`;
    const result = await generationApi.resolve([
      {
        quantity: 1,
        name: v.name,
        set_code: v.set_code,
        collector_number: v.collector_number,
        scryfall_id: v.scryfall_id,
        raw_line: line,
        lang: v.lang,
      },
    ]);
    const face = result.resolved[0]?.faces[0];
    if (!face) throw new Error(result.failed[0]?.error ?? "No match");
    return {
      raw_line: line,
      quantity: 1,
      name: face.card_name,
      printed_name: face.printed_name ?? null,
      flavor_name: face.flavor_name ?? null,
      set_code: face.set_code,
      collector_number: face.collector_number,
      scryfall_id: face.scryfall_id,
      lang: face.lang ?? "en",
      rarity: face.rarity ?? null,
    };
  }

  /** One copy of this printing (a card already in the deck gains one, as
   *  an import would). */
  async function addPrinting(v: CardVariant) {
    setAdded((n) => n + 1);
    try {
      const before = new Set(cardsRef.current.map((c) => c.id));
      const after = await importResolvedCards(decklistText, [await resolved(v)]);
      afterAdd(after.filter((c) => !before.has(c.id)));
    } catch (err) {
      setAdded((n) => n - 1);
      toast(`Couldn't add ${v.name}: ${errorText(err)}`, "err");
    }
  }

  /** The card as this printing, with MPC Fill art on one face. The art
   *  downloads first; the row appears when it has. */
  async function addArt(v: CardVariant, face: number, totalFaces: number, art: MpcCard) {
    setAdded((n) => n + 1);
    try {
      const image = await importMpcArt("custom", art);
      void queryClient.invalidateQueries({ queryKey: ["custom-images"] });
      const out = await addCardWithFaceArt(await resolved(v), face, totalFaces, image.id);
      void registerCustomCards(out.cards, out.projectTag ?? projectTag, serverVersion).catch(() => {});
    } catch (err) {
      setAdded((n) => n - 1);
      toast(`Couldn't add ${art.name}: ${errorText(err)}`, "err");
    }
  }

  return { added, addPrinting, addArt };
}

/** A search field's results, keyboard-driven: ↑/↓ move, Enter adds the
 *  highlighted card's default printing, ⌘Enter opens Card Search on it,
 *  Esc closes the list. After an add the field clears and keeps focus for
 *  the next card; its placeholder says what was added, which costs no
 *  space. */
function useQuickAdd(
  lang: string | null,
  adds: DeckAdds,
  openCardSearch: (hit: CardSearchHit) => void,
  tokensOnly = false,
) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [navTick, setNavTick] = useState(0);
  const [lastAdded, setLastAdded] = useState<string | null>(null);
  const search = useCardSearch(query, lang, 8, tokensOnly);
  const hits = search.hits;
  useEffect(() => setActive(0), [hits]);

  function add(hit: CardSearchHit) {
    if (!hit.default) return;
    void adds.addPrinting(hit.default);
    setLastAdded(hit.name);
    setQuery("");
    setOpen(false);
  }
  function onKeyDown(e: ReactKeyboardEvent) {
    const step = listNavigationStep(e.nativeEvent);
    if (step !== 0) {
      e.preventDefault();
      setOpen(true);
      setActive((i) => (hits.length ? (i + step + hits.length) % hits.length : 0));
      setNavTick((t) => t + 1);
    } else if (e.key === "Enter") {
      const hit = hits[active];
      if (!hit) return;
      e.preventDefault();
      if (e.metaKey || e.ctrlKey) {
        // Not the tab's own ⌘Enter (import the pasted list).
        e.stopPropagation();
        openCardSearch(hit);
        setOpen(false);
      } else add(hit);
    } else if (e.key === "Escape" && open) {
      e.preventDefault();
      setOpen(false);
    }
  }
  return {
    query,
    setQuery: (q: string) => {
      setQuery(q);
      setOpen(true);
      setLastAdded(null);
    },
    open: open && query.trim().length >= 2,
    setOpen,
    active,
    setActive,
    navTick,
    hits,
    search,
    add,
    onKeyDown,
    placeholder: lastAdded
      ? `Added ${lastAdded} - type the next ${tokensOnly ? "token" : "card"}`
      : null,
  };
}

type QuickAdd = ReturnType<typeof useQuickAdd>;

/** How many adds since `key` last changed (or since mount): the palette
 *  counts what it added while open, Card Search what it added for the card
 *  it shows. Never below 0, which an earlier card's add could take it to
 *  if it fails after the switch. */
function useAddedSince(adds: DeckAdds, key: unknown): number {
  const [since, setSince] = useState({ key, base: adds.added });
  if (since.key !== key) setSince({ key, base: adds.added });
  return Math.max(0, adds.added - since.base);
}

/** ⌘T / Ctrl+T (Tokens Only) from anywhere on the tab, palette included:
 *  the page's own shortcuts stay quiet while a dialog is open. */
function useCmdT(onCmdT: () => void) {
  const ref = useRef(onCmdT);
  ref.current = onCmdT;
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (hasShortcutModifier(e) && !e.shiftKey && e.code === "KeyT") {
        e.preventDefault();
        ref.current();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
}

/** ⌘K from anywhere on the tab. */
function useCmdK(onCmdK: () => void) {
  const ref = useRef(onCmdK);
  ref.current = onCmdK;
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (hasShortcutModifier(e) && !e.shiftKey && e.code === "KeyK") {
        e.preventDefault();
        ref.current();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
}

function useThumb() {
  const { origin } = useImageCacheSetting();
  return (v: CardVariant) =>
    origin ? generationApi.cardThumbUrl(v.scryfall_id, 0, origin, v.image_version) : null;
}

const hitDetail = (hit: CardSearchHit) =>
  hit.default
    ? `(${hit.default.set_code.toUpperCase()}) (${hit.default.collector_number})`
    : "No printing in this language";

export function SearchStatus({ search, query }: { search: CardSearch; query: string }) {
  if (search.noCorpus)
    return <p className="hint add-cards-status">Import the card database (sidebar) to search cards.</p>;
  if (search.error)
    return <p className="hint add-cards-status">Search failed: {errorText(search.error)}</p>;
  if (search.settled && search.hits.length === 0 && query.trim().length >= 2)
    return (
      <p className="hint add-cards-status">
        No {search.tokens ? "Tokens" : "cards"} match “{query.trim()}”.
      </p>
    );
  return null;
}

/** Matches with their art, name and set; the highlighted one shows its
 *  keys. The pointer moves the highlight, so it and the keyboard always
 *  agree on which card Enter adds. */
function ResultList({ quick, className }: { quick: QuickAdd; className: string }) {
  const thumb = useThumb();
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (listRef.current) listRef.current.scrollTop = 0;
  }, [quick.hits]);

  useLayoutEffect(() => {
    if (quick.navTick <= 0) return;
    listRef.current
      ?.querySelector<HTMLElement>(`[data-index="${quick.active}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [quick.active, quick.navTick]);

  return (
    <div ref={listRef} className={className} role="listbox">
      {quick.hits.map((hit, i) => {
        const src = hit.default && thumb(hit.default);
        return (
          <button
            key={hit.oracle_id}
            type="button"
            role="option"
            data-index={i}
            aria-selected={i === quick.active}
            className={`add-cards-option add-cards-result${i === quick.active ? " active" : ""}`}
            onMouseMove={() => quick.setActive(i)}
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => quick.add(hit)}
            disabled={!hit.default}
          >
            <span className="add-cards-thumb">{src && <img src={src} alt="" />}</span>
            <span className="add-cards-result-text">
              <span className="add-cards-result-name">{hit.name}</span>
              <span className="add-cards-result-meta">
                {hit.default?.set_name} {hitDetail(hit)}
              </span>
            </span>
            {i === quick.active && (
              <span className="add-cards-result-keys">
                <kbd>{ENTER_KEY}</kbd> Add <kbd>{shortcutLabel(ENTER_KEY)}</kbd> Printings
              </span>
            )}
          </button>
        );
      })}
      <SearchStatus search={quick.search} query={quick.query} />
    </div>
  );
}

// ---------------------------------------------------------------------------
// ⌘K palette

function Palette({
  draft,
  setDraft,
  onImport,
  canImport,
  importing,
  importTitle,
  onChooseFiles,
  onChooseOrder,
  orderDisabled,
  lang,
  adds,
  tokensOnly,
  onClose,
  onCardSearch,
}: AddCardsProps & {
  lang: string | null;
  adds: DeckAdds;
  onClose: () => void;
  onCardSearch: (hit: CardSearchHit) => void;
}) {
  const quick = useQuickAdd(lang, adds, onCardSearch, tokensOnly);

  const added = useAddedSince(adds, null);
  // Always opens on the commands. Lines left in the list after an import
  // (the ones that failed) wait there; Paste a List… says how many.
  const [listMode, setListMode] = useState(false);
  const [cmd, setCmd] = useState(0);
  const [cmdNavTick, setCmdNavTick] = useState(0);
  const cmdListRef = useRef<HTMLDivElement>(null);
  const waiting = countLines(draft);
  const commands: { label: string; hint: string; run: () => void; disabled?: boolean }[] = [
    {
      label: "Paste a List…",
      hint: waiting > 0 ? `${waiting} ${waiting === 1 ? "Line" : "Lines"} Waiting` : "One card per line",
      run: () => setListMode(true),
    },
    {
      label: "Add Your Own Art…",
      hint: "Images become cards",
      run: () => {
        onClose();
        onChooseFiles();
      },
    },
    {
      label: "Import MPC Fill Order…",
      hint: "An order's .xml",
      run: () => {
        onClose();
        onChooseOrder();
      },
      disabled: orderDisabled,
    },
  ];
  const showCommands = !listMode && quick.query.trim().length < 2;

  useLayoutEffect(() => {
    if (!showCommands || cmdNavTick <= 0) return;
    cmdListRef.current
      ?.querySelector<HTMLElement>(`[data-index="${cmd}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [showCommands, cmd, cmdNavTick]);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape" && !e.defaultPrevented) {
        e.preventDefault();
        if (listMode) setListMode(false);
        else onClose();
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [listMode, onClose]);

  function onKeyDown(e: ReactKeyboardEvent<HTMLInputElement>) {
    if (showCommands) {
      const step = listNavigationStep(e.nativeEvent);
      if (step !== 0) {
        e.preventDefault();
        setCmd((i) => (i + step + commands.length) % commands.length);
        setCmdNavTick((t) => t + 1);
        return;
      }
      if (e.key === "Enter") {
        e.preventDefault();
        const c = commands[cmd];
        if (!c.disabled) c.run();
        return;
      }
    }
    // Results: Enter adds and the palette stays open for the next card.
    quick.onKeyDown(e);
  }

  return (
    <ModalOverlay onClick={onClose} className="add-cards-palette-overlay">
      <div
        className={`add-cards-palette${tokensOnly ? " tokens-only" : ""}`}
        role="dialog"
        aria-label="Add Cards"
        onClick={(e) => e.stopPropagation()}
      >
        {listMode ? (
          <>
            <div className="add-cards-palette-head">
              <span className="add-cards-palette-title">Paste a List</span>
              <button type="button" className="linklike" onClick={() => setListMode(false)}>
                Back to Search
              </button>
            </div>
            <textarea
              className="add-cards-palette-list"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              rows={10}
              placeholder={listPlaceholder(tokensOnly)}
              onKeyDown={(e) =>
                onImportKey(e, canImport, () => {
                  onImport();
                  onClose();
                })
              }
              autoFocus
            />
            <div className="add-cards-palette-list-bar">
              <button
                type="button"
                className="btn-primary"
                onClick={() => {
                  onImport();
                  onClose();
                }}
                disabled={!canImport}
                title={importTitle}
              >
                {importLabel(importing, countLines(draft), tokensOnly)}
              </button>
            </div>
          </>
        ) : (
          <>
            <div className="add-cards-palette-input">
              <SearchGlyph />
              <input
                value={quick.query}
                placeholder={
                  quick.placeholder ??
                  `Search ${tokensOnly ? "tokens" : "cards"}, or choose an action`
                }
                onChange={(e) => quick.setQuery(e.target.value)}
                onKeyDown={onKeyDown}
                onPaste={(e) => {
                  // Several lines are a list, not a search.
                  const text = e.clipboardData.getData("text");
                  if (text.includes("\n")) {
                    e.preventDefault();
                    setDraft(text.trim());
                    setListMode(true);
                  }
                }}
                aria-label="Add Cards"
                autoFocus
              />
            </div>
            {showCommands ? (
              <div ref={cmdListRef} className="add-cards-palette-body" role="listbox">
                {commands.map((c, i) => (
                  <button
                    key={c.label}
                    type="button"
                    role="option"
                    data-index={i}
                    aria-selected={i === cmd}
                    className={`add-cards-option add-cards-command${i === cmd ? " active" : ""}`}
                    onMouseMove={() => setCmd(i)}
                    onClick={c.run}
                    disabled={c.disabled}
                  >
                    <span>{c.label}</span>
                    <span className="add-cards-command-hint">{c.hint}</span>
                  </button>
                ))}
              </div>
            ) : (
              <ResultList quick={quick} className="add-cards-palette-body" />
            )}
            <div className="add-cards-palette-foot">
              <span>
                <kbd>↑↓</kbd> / <kbd>{vimListNavLabel()}</kbd> Move
              </span>
              <span>
                <kbd>{ENTER_KEY}</kbd> Add
              </span>
              <span>
                <kbd>{shortcutLabel(ENTER_KEY)}</kbd> All Printings
              </span>
              <span>
                <kbd>{shortcutLabel("T")}</kbd> {tokensOnly ? "All Cards" : "Tokens Only"}
              </span>
              <span>
                <kbd>esc</kbd> Close
              </span>
              {added > 0 && <span className="add-cards-count">{added} Added</span>}
            </div>
          </>
        )}
      </div>
    </ModalOverlay>
  );
}

// ---------------------------------------------------------------------------
// Card Search

/** Card Search: the change-printing picker for any card, with a search
 *  field in its head. It stays open; the preview's Add To Deck, a
 *  double-click or Enter add the printing (or MPC Fill art) to the deck. */
function CardSearchModal({
  lang,
  adds,
  initial,
  onClose,
}: {
  lang: string | null;
  adds: DeckAdds;
  initial: CardSearchHit | null;
  onClose: () => void;
}) {
  const [hit, setHit] = useState<CardSearchHit | null>(initial);
  const added = useAddedSince(adds, hit?.oracle_id ?? null);
  const [source, setSource] = useState<PickerSource>("scryfall");
  const nav = (
    <span className="card-search-nav">
      <CardSearchField lang={lang} onChoose={setHit} autoFocus={hit == null} />
    </span>
  );
  const footer = (
    <>
      <span className="walk-head">
        {added > 0 ? (
          <span className="add-cards-count">{added} Added</span>
        ) : (
          <span className="walk-pos">Double-click a printing or art to add it. This stays open.</span>
        )}
      </span>
      <button type="button" className="btn-sm btn-primary" onClick={onClose}>
        Done
      </button>
    </>
  );
  if (!hit?.default) {
    return (
      <ModalOverlay onClick={onClose}>
        <div
          className="modal card-search-empty"
          role="dialog"
          aria-label="Card Search"
          onClick={(e) => e.stopPropagation()}
        >
          <div className="modal-head">
            <h3>Card Search</h3>
            {nav}
            <button type="button" className="btn-sm" onClick={onClose}>
              Done
            </button>
          </div>
          <p className="hint add-cards-status">
            Search for a card to see every printing and its MPC Fill art. This stays open, so you
            can add as many as you like.
          </p>
        </div>
      </ModalOverlay>
    );
  }
  const v = hit.default;
  // The picker works on a deck row; this one isn't in the deck yet.
  const card = {
    id: -1,
    name: v.name,
    scryfall_id: v.scryfall_id,
    set_code: v.set_code,
    collector_number: v.collector_number,
    lang: v.lang,
    face_art: [],
  } as unknown as CardRow;
  return (
    <PrintingGridModal
      key={`${hit.oracle_id}-${source}`}
      card={card}
      preferredLang={lang ?? "en"}
      initial={{ source, face: 0 }}
      onClose={onClose}
      onSourceChange={setSource}
      pickLabels={{ printing: "Add To Deck", art: "Add To Deck" }}
      walk={{
        nav,
        footer,
        staged: null,
        onSelect: () => {},
        onChoose: (choice) => {
          // Card Search's picker offers only printings and MPC Fill art.
          if (choice?.kind === "printing") void adds.addPrinting(variantOfPick(choice.pick, v));
          else if (choice?.kind === "art")
            void adds.addArt(v, choice.face, choice.totalFaces, choice.art);
        },
      }}
    />
  );
}

function variantOfPick(
  pick: { scryfallId: string; name: string; setCode: string; collectorNumber: string; lang: string },
  base: CardVariant,
): CardVariant {
  return {
    ...base,
    scryfall_id: pick.scryfallId,
    name: pick.name,
    set_code: pick.setCode,
    collector_number: pick.collectorNumber,
    lang: pick.lang,
  };
}

/** Card Search's field: a dropdown of matches; choosing one shows its
 *  printings. */
function CardSearchField({
  lang,
  onChoose,
  autoFocus,
}: {
  lang: string | null;
  onChoose: (hit: CardSearchHit) => void;
  autoFocus?: boolean;
}) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [navTick, setNavTick] = useState(0);
  const menuRef = useRef<HTMLSpanElement>(null);
  const search = useCardSearch(query, lang);
  useEffect(() => {
    setActive(0);
    if (menuRef.current) menuRef.current.scrollTop = 0;
  }, [search.hits]);
  useLayoutEffect(() => {
    if (!open || navTick <= 0) return;
    menuRef.current
      ?.querySelector<HTMLElement>(`[data-index="${active}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [open, active, navTick]);
  const choose = (hit: CardSearchHit) => {
    onChoose(hit);
    setOpen(false);
    setQuery(hit.name);
  };
  return (
    <span className="card-search-combo">
      <input
        value={query}
        placeholder="Search Cards"
        autoFocus={autoFocus}
        onChange={(e) => {
          setQuery(e.target.value);
          setOpen(true);
        }}
        onFocus={(e) => {
          e.target.select();
          setOpen(true);
        }}
        onBlur={() => setTimeout(() => setOpen(false), 120)}
        onKeyDown={(e) => {
          const hits = search.hits;
          const step = listNavigationStep(e.nativeEvent);
          if (step !== 0) {
            // Not the picker's grid, which moves on arrows too.
            e.preventDefault();
            e.stopPropagation();
            setActive((i) => (hits.length ? (i + step + hits.length) % hits.length : 0));
            setNavTick((t) => t + 1);
          } else if (e.key === "Enter" && hits[active]) {
            e.preventDefault();
            choose(hits[active]);
          } else if (e.key === "Escape" && open) {
            // The modal's Esc waits for the list.
            e.preventDefault();
            setOpen(false);
          }
        }}
      />
      {open && query.trim().length >= 2 && (
        <span ref={menuRef} className="card-search-menu" role="listbox">
          {search.hits.map((hit, i) => (
            <button
              key={hit.oracle_id}
              type="button"
              role="option"
              data-index={i}
              aria-selected={i === active}
              className={`add-cards-option card-search-option${i === active ? " active" : ""}`}
              onMouseMove={() => setActive(i)}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => choose(hit)}
            >
              <span className="card-search-option-name">{hit.name}</span>
              <span className="card-search-option-meta">{hit.printings} Printings</span>
            </button>
          ))}
          <SearchStatus search={search} query={query} />
        </span>
      )}
    </span>
  );
}

/** Beside Search | List: narrows Search and the palette to tokens. */
export function TokensOnlySwitch({ on, toggle }: { on: boolean; toggle: () => void }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      className={`tokens-only-switch${on ? " on" : ""}`}
      title={`Search only tokens and emblems (${shortcutLabel("T")})`}
      onMouseDown={(e) => e.preventDefault()}
      onClick={toggle}
    >
      <span className="tokens-only-switch-track">
        <span className="tokens-only-switch-knob" />
      </span>
      Tokens Only
    </button>
  );
}

function SearchGlyph() {
  return (
    <svg className="add-cards-glyph" viewBox="0 0 16 16" aria-hidden="true">
      <circle cx="7" cy="7" r="4.5" fill="none" stroke="currentColor" strokeWidth="1.8" />
      <path d="M10.4 10.4 14 14" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
    </svg>
  );
}
