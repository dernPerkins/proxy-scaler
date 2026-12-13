// The Decklist tab's Grid view: every PRINTED COPY as its own thumbnail, laid
// out on the pages the PDF tab's settings describe — its column count across,
// a new page every cols × rows copies, each page headed "Page n · x of y
// Slots" — so a deck reads as the sheets it becomes (a rough PDF preview: no
// mm-accurate margins or bleed, those are the PDF tab's). Every thumbnail
// carries the Row view's functionality for its card.
//
// How big the thumbnails are is the zoom dock's (GridZoomDock, ADR 0010):
// at 100% each card is its real 63 × 88 mm on screen, and the page passes
// that width and the layout for the size in as `tileWidth` / `tileLayout`.
// Each page is as wide as its cards; the pages sit centred, side by side as
// many as fit across the window (styles.css .deck-pages).
//
// Copies, not cards (docs/adr/0009): a 4-of is four tiles, and each can be
// picked up — press and move the pointer a few pixels — and dropped anywhere;
// the copies after the drop point shift along one slot, so the order never
// has holes. Let go before it moves and it was a click: on the art, that opens
// the card's printing picker. The first drag switches the shared Sort to
// Manual, starting from the order on screen, and the PDF and ZIP then print in that order. A copy is
// independent in placement only: its printing, art and back are its card's,
// so changing them on one tile changes every copy (hovering a tile outlines
// its siblings, and a double-faced card's front and transform tile outline
// each other in green). Quantity has no stepper here — the trash removes that copy,
// the menu adds another — while the Row view keeps its stepper.
//
// It used to be thumbnails only ("viewing only, on purpose"). ADR 0008
// reverses that: a card you can see here is a card you should be able to
// change here, instead of one you have to switch back to Row to touch. What a
// tile now carries:
//
//   · the image the deck would actually print — the FRONT face's variant at
//     the selected model and the highest selected DPI, when one exists. A
//     click on it opens the printing picker; the card's name and printing
//     are printed on the card itself, so the tile draws neither;
//   · the trash top-right of the art, on hover;
//   · a foot under the art, in the Row view's own buttons and badges: Flip
//     and the card-back swatch on the left; on the right, the coverage that
//     got the art there — one badge per DPI, lowest first (the original's
//     own DPI, then each goal DPI at the selected model), a grey one IS its
//     own button (the original's downloads, a goal DPI's upscales just that
//     DPI) — and the eye, which opens every version of the card in a modal
//     (CardImagesModal.tsx), so no tile ever changes size while you read one;
//   · at the sizes that hide the foot, that coverage as a row of marks under
//     the art instead (StatusDots): a dot for the original, a dash per goal
//     DPI, in the badges' colours, with the words in its tooltip. The tab
//     bar's Show/Hide Card Status hides it — and, at the larger sizes, the
//     whole foot: the card's status is everything under its art;
//   · Flip turns that one copy over: a double-faced card to its other face
//     (whatever the PDF tab pairs), any other card to the back it prints
//     with, resolved as the swatch resolves it. The button stays lit while
//     flipped. It only shows — what prints is unchanged — and isn't saved;
//   · a double-faced card whose transform side prints as a card of its own
//     (pairing off on the PDF tab) has a tile for that side too, wherever its
//     placement puts it (docs/adr/0009). It is drawn as a recessed, dashed
//     slot that never lifts, not a raised card: part of its front's copy
//     rather than a card of its own. It shows that face, opens the walk
//     on that face, has no trash or copy items (its front's copy owns those),
//     and it and its front both flip to the card back they print with;
//   · right-click (or Control-click) anywhere on it for the menu: change
//     printing, MPC Fill art, card back, show images, download, upscale, add
//     another copy, remove this copy, remove all copies;
//   · ⌘/Ctrl+Click adds it to or takes it out of the selection, and
//     Shift+Click takes a range (bulkSelect.ts). A selected tile's menu is
//     the bulk actions instead.
//
// Tile art comes from the same places the rest of the app reads it:
//
//   · a card printing its own Scryfall printing (or another printing's
//     face, picked in the change-printing modal) — the generation
//     server's thumbnail endpoint, GET /api/cards/{id}/thumb, never
//     Scryfall directly (same rule as the printing picker's tiles);
//   · a card printing MPC Fill or uploaded art — that Custom Image's own
//     library thumbnail, over IPC, like the Customs tab's tiles;
//   · a generated variant — GET /api/gallery/{id}/thumb, the 640px WebP
//     thumb every other upscale in the app shows;
//   · nothing to show — a printing that was never resolved, MPC art
//     chosen but not downloaded yet, or a server too old to serve
//     thumbnails — a card-shaped placeholder naming the card.
//
// Tiles load as they approach the viewport, five at a time (imageGrid.ts),
// so a deck of hundreds scrolls rather than one-shots its thumbnails — and a
// tile whose image changes (a Generate landed, or the DPI selection moved)
// queues again for a fresh turn instead of fetching outside the queue.
//
// A tile shows its FRONT; a double-faced card's back stays on the Row
// view's second face (and on its Reverse) until this view grows one.
import {
  useCallback,
  useEffect,
  memo,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type CSSProperties,
  type MouseEvent as ReactMouseEvent,
  type SyntheticEvent,
} from "react";
import {
  DndContext,
  DragOverlay,
  KeyboardSensor,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
  type CollisionDetection,
  type DragEndEvent,
  type DragOverEvent,
  type DragStartEvent,
} from "@dnd-kit/core";
import {
  SortableContext,
  arrayMove,
  rectSortingStrategy,
  sortableKeyboardCoordinates,
  useSortable,
  type SortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import { useQuery } from "@tanstack/react-query";
import { generationApi } from "../api/generation";
import { isImageFaceArt, projectApi, type CardRow } from "../api/project";
import type { CustomImage, ImageOrigin } from "../api/types";
import { modelDisplayName, ORIGINAL_DPI } from "../constants";
import {
  getProbedDevice,
  serverSupportsPrintingImages,
  subscribeProbedDevice,
  useServerVersion,
} from "../config";
import { coverageFor, hasImages, type CardCoverage, type Cover, type DisplayFace } from "../cardCoverage";
import type { DeckCopy } from "../deckEntries";
import { bleedTrimStyle, fillFrameWith, isAlphaPrinting, trimGeometry } from "../cardTrim";
import { useImageCacheSetting } from "../imageOrigin";
import CardBackPicker, {
  resolve as resolveBack,
  useBackCardThumb,
  useBackThumb,
} from "./CardBackPicker";
import { useBackLibrary } from "../cardBacks";
import { useProject } from "../context/ProjectContext";
import CardImagesModal from "./CardImagesModal";
import { EyeIcon, TrashIcon } from "./RowIcons";
import { pickerRequestFor, type PickerOpenRequest } from "./PrintingPicker";
import SetIcon from "./SetIcon";
import { dragThreshold, type TileLayout } from "../gridZoom";
import { useQueuedThumb, useThumbnailQueue, type ThumbnailQueue } from "./imageGrid";
import { useDecklistPanels } from "../decklistPanels";
import {
  bulkDragGroup,
  bulkIsSelected,
  bulkOwnsPress,
  bulkReorder,
  bulkTileClick,
  useBulkSelection,
} from "../bulkSelect";
import { BulkPageHead, BulkTileMark, bulkCountLabel, type BulkAction } from "./BulkSelect";

export interface DeckGridProps {
  /** Every printed copy in print order (deckEntries.deckCopies): the
   *  placements under a Manual sort, otherwise the rows' order with each
   *  card's copies side by side. */
  copies: readonly DeckCopy[];
  /** The PDF tab's grid: columns across a page, rows down it. */
  cols: number;
  rows: number;
  /** The Custom Image library by id, for the bleed a tile's art carries. */
  library: ReadonlyMap<number, CustomImage>;
  /** One card's faces, merged from the 3s status poll: the same merge the
   *  rows show, so both views read one state (cardCoverage.ts). */
  facesFor: (card: CardRow) => DisplayFace[];
  /** The sidebar's selection. Badges are drawn for this model only: the
   *  question is what this card is ready to print at now. */
  model: string;
  dpis: number[];
  serverUnavailable: boolean;
  openPicker: (card: CardRow, request: PickerOpenRequest) => void;
  /** A drop: every copy's placement id, in the new order. */
  reorder: (placementIds: number[]) => void;
  /** One more copy of the card; it lands after its siblings. */
  addCopy: (card: CardRow) => void;
  /** Just this copy — the card too when it was the last. */
  removeCopy: (copy: DeckCopy) => void;
  /** Queue this card's full-size originals, no upscaling. */
  download: (card: CardRow) => void;
  upscale: (card: CardRow) => void;
  /** One painted badge upscales the one DPI it stands for. */
  upscaleAt: (card: CardRow, dpi: number) => void;
  /** Every copy of the card. */
  remove: (card: CardRow) => void;
  /** The Row view's own per-image mutations, for the images modal. */
  refetch: (galleryItemId: number) => void;
  regen: (galleryItemId: number) => void;
  /** The card art's width in CSS px, from the zoom dock (gridZoom.ts): at
   *  100% it is the card's real 63 mm on this screen. Every column is this
   *  wide, and a page row too wide for the window scrolls sideways. */
  tileWidth: number;
  /** Which parts of the tile show at this size: just the card, on tight
   *  ("art") or medium ("compact") padding, or the card and its foot. */
  tileLayout: TileLayout;
  /** The zoom itself: sets how far a press travels before it is a drag
   *  (gridZoom.ts, dragThreshold). */
  zoom: number;
  /** The tab bar's Hide Card Status: no dots under a small tile, no foot
   *  under a large one. */
  statusHidden: boolean;
  /** The bulk actions over the current selection (bulkSelect.ts): what a
   *  selected tile's right-click menu offers. */
  bulkActions: BulkAction[];
}

/** One card of a Selection being dragged, as the floating group draws it. */
interface DragCard {
  key: string;
  /** The art the tile had on screen, if it had loaded. */
  src: string | null;
  name: string;
}

/** How many cards the floating group shows: the grabbed one and two more.
 *  The count on it says how many there really are. */
const DRAG_GROUP_CARDS = 3;

/** A group drag slides its tiles itself (DeckGrid's moveBlock), so
 *  dnd-kit's own shifting of the tiles between "from" and "over" is off. */
const noShift: SortingStrategy = () => null;
const noCollisions: CollisionDetection = () => [];

const cellOf = (key: string) => document.querySelector<HTMLElement>(`[data-copy-key="${CSS_ESCAPE(key)}"]`);

export default function DeckGrid(props: DeckGridProps) {
  const serverVersion = useServerVersion();
  // GET /api/cards/{id}/thumb arrived in 0.5.0; an older server has
  // nothing to serve, and every tile becomes its placeholder.
  const serverThumbs = serverSupportsPrintingImages(serverVersion);
  const { origin } = useImageCacheSetting();
  // Which card database the thumbnails were answered from. A deck imported
  // ahead of the database (a set newer than its last import, resolved
  // through live Scryfall) gets 404s for those printings; importing the
  // newer database changes this, and with it every thumbnail URL, so those
  // tiles ask again instead of holding on to the failure. The status is
  // prefetched at connect and refetched when an import finishes.
  const cardDbQuery = useQuery({
    queryKey: ["card-db-status"],
    queryFn: () => generationApi.cardDbStatus(),
  });
  const corpus: CorpusStamp = cardDbQuery.isPending ? undefined : (cardDbQuery.data?.local?.imported_at ?? null);
  // Same rule the row uses for its "· CPU" note: only worth saying on a
  // machine that has a GPU and fell back off it.
  const warnCpu = useSyncExternalStore(subscribeProbedDevice, getProbedDevice)?.kind === "gpu";
  // The decklist scrolls with the whole window rather than inside a
  // container of its own, so the queue keeps its root null (the viewport)
  // and loads the rows as they approach.
  const scrollRef = useRef<HTMLElement | null>(null);
  const queue = useThumbnailQueue(scrollRef);
  const [images, setImages] = useState<CardRow | null>(null);
  const [menu, setMenu] = useState<{ copy: DeckCopy; x: number; y: number } | null>(null);
  // The copy under the pointer. A front's other fronts get the accent
  // outline — what a printing or back change on this tile will also touch —
  // and its own transform tile, if it has one, a green one; a transform
  // tile outlines just its front, in green.
  const [hover, setHover] = useState<{ card: number; key: string; face: 0 | 1 } | null>(null);
  const bulk = useBulkSelection();
  const { bulkMenuHidden } = useDecklistPanels();

  // One coverage per card, shared by all its copies.
  const cards = useMemo(() => {
    const seen = new Map<number, CardRow>();
    for (const c of props.copies) if (!seen.has(c.card.id)) seen.set(c.card.id, c.card);
    return [...seen.values()];
  }, [props.copies]);
  const coverage = useMemo(
    () =>
      new Map(
        cards.map((card) => [
          card.id,
          coverageFor(card, props.facesFor(card), props.model, props.dpis, props.library),
        ]),
      ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [cards, props.facesFor, props.model, props.dpis, props.library],
  );

  // Press and move to pick a copy up: nothing lifts until the pointer has
  // travelled a few px (fewer on smaller tiles), so a press released in place stays a click — on the art
  // that opens the printing picker, and the printing button, badges, eye and
  // trash keep theirs. Once a drag has started, dnd-kit swallows the click
  // its release would fire. The keyboard sensor picks up the focused tile with
  // Space/Enter (only the tile itself — a key on a button inside it stays
  // that button's).
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: dragThreshold(props.zoom) } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const [dragging, setDragging] = useState<{ key: string; src: string | null; name: string } | null>(
    null,
  );
  // Dragging a selected tile moves the whole Selection (bulkSelect.ts) as
  // one block. dnd-kit's sortable shifts tiles around ONE lifted slot, so a
  // group drag keeps its own order while it lasts: the copies with the
  // block spliced in at the slot under the pointer. That slot takes the
  // block's first card and the rest fill the slots after it, whichever of
  // them was grabbed — the same rule as one card, which lands where it is
  // held.
  //
  // Nothing re-renders while the block moves. The order lives in a ref and
  // each tile is slid to the slot it holds in it with a CSS `transform`,
  // written straight to the element — what dnd-kit does for one card. Re-rendering the Grid from the new order on every step
  // (every tile, remounting those that crossed a page, dnd-kit measuring
  // them all again) was work the size of the deck per slot crossed. The
  // block's own tiles are faded, like a single lifted tile, so its slots
  // show where it will land.
  const [group, setGroup] = useState<{
    /** The tiles that move, in the order they keep. */
    members: DeckCopy[];
    /** What follows the pointer: the grabbed tile's art, then two more. */
    cards: DragCard[];
    /** Dragged with the pointer (not the keyboard). */
    byPointer: boolean;
  } | null>(null);
  const groupKeys = useMemo(() => new Set(group?.members.map((c) => c.key)), [group?.members]);
  const live = useRef<{
    members: DeckCopy[];
    /** Every copy, in the order the drop would leave. */
    preview: DeckCopy[];
    /** Each copy's tile and its index before the drag, by key. */
    home: Map<string, { i: number; el: HTMLElement | null }>;
    /** The slot each tile was last slid to, by its index before the drag. */
    at: number[];
    /** Where the block starts when the drag does. */
    start: number;
  } | null>(null);
  /** Puts the block at slot `at` and slides the tiles whose slot changed. */
  const moveBlock = (at: number) => {
    const d = live.current;
    if (!d) return;
    const next = withBlockAt(d.preview, d.members, at);
    if (next.every((c, i) => c.key === d.preview[i].key)) return;
    d.preview = next;
    const sl = slots.current;
    next.forEach((c, j) => {
      const h = d.home.get(c.key);
      if (!h || d.at[h.i] === j) return;
      d.at[h.i] = j;
      if (h.el && sl[j] && sl[h.i]) {
        // `transform`, which dnd-kit leaves alone here (noShift) and — the
        // reason it is not `translate` — discounts when it measures a
        // tile. It places the floating group from where it measured the
        // grabbed tile; a grabbed tile already slid to its slot in the
        // block by `translate` put the group that far from the pointer.
        h.el.style.transform =
          j === h.i ? "" : `translate(${sl[j].x - sl[h.i].x}px, ${sl[j].y - sl[h.i].y}px)`;
      }
    });
  };
  // Which slot the pointer is over is worked out here, not taken from
  // dnd-kit's `over`. dnd-kit answers from the tile rects it measured, and
  // a group drag moves a dozen tiles to new slots on every step: an answer
  // from rects a step old names a tile that has since moved, the block
  // jumps to where that tile now is, and the next answer sends it back.
  // The slots themselves never move during a drag — slot n is always in
  // the same place, whoever holds it — so they are measured once at
  // pick-up (in document coordinates) and the pointer is tested against
  // those.
  const slots = useRef<{ x: number; y: number; w: number; h: number }[]>([]);
  const pointer = useRef<{ x: number; y: number } | null>(null);
  const groupActive = group != null;
  useEffect(() => {
    if (!groupActive) return;
    // The block opens where the grabbed tile was — now, with the drag's
    // glide (styles.css, .is-group-drag) rendered.
    if (live.current) moveBlock(live.current.start);
    let raf = 0;
    const place = () => {
      raf = 0;
      const p = pointer.current;
      if (!live.current || !p) return;
      const x = p.x + window.scrollX;
      const y = p.y + window.scrollY;
      // The slot the pointer is in, or the nearest one from a gap.
      let at = -1;
      let nearest = Infinity;
      slots.current.forEach((slot, i) => {
        const dx = Math.max(slot.x - x, 0, x - (slot.x + slot.w));
        const dy = Math.max(slot.y - y, 0, y - (slot.y + slot.h));
        const d = dx * dx + dy * dy;
        if (d < nearest) {
          nearest = d;
          at = i;
        }
      });
      if (at >= 0) moveBlock(at);
    };
    // At most one re-splice a frame, however fast the pointer moves.
    const queue = () => {
      if (!raf) raf = requestAnimationFrame(place);
    };
    const onMove = (e: PointerEvent) => {
      pointer.current = { x: e.clientX, y: e.clientY };
      queue();
    };
    window.addEventListener("pointermove", onMove);
    // The window scrolling under a still pointer (dnd-kit's auto-scroll
    // near an edge) changes the slot too.
    window.addEventListener("scroll", queue, { passive: true });
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("scroll", queue);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [groupActive]);
  // The drag is over: the tiles are where React now draws them (the new
  // order, or the old one after a cancel), so every slide comes off — with
  // no glide back, or a tile would slip in from the wrong slot.
  useLayoutEffect(() => {
    if (groupActive || !live.current) return;
    const d = live.current;
    live.current = null;
    const pages = document.querySelector<HTMLElement>(".deck-pages");
    pages?.classList.add("is-settling");
    for (const h of d.home.values()) if (h.el) h.el.style.transform = "";
    void pages?.offsetHeight;
    pages?.classList.remove("is-settling");
  }, [groupActive]);
  /** The copies with the block starting at slot `at` (or as near the end
   *  as it fits). */
  const withBlockAt = (list: readonly DeckCopy[], members: DeckCopy[], at: number) => {
    const moving = new Set(members.map((c) => c.key));
    const rest = list.filter((c) => !moving.has(c.key));
    const start = Math.max(0, Math.min(at, rest.length));
    return [...rest.slice(0, start), ...members, ...rest.slice(start)];
  };
  const endDrag = () => {
    setDragging(null);
    setGroup(null);
    // After the Escape that cancelled it has finished bubbling.
    setTimeout(() => (bulkReorder.active = false), 0);
  };
  const onDragStart = (e: DragStartEvent) => {
    const key = String(e.active.id);
    const copy = props.copies.find((c) => c.key === key);
    // The floating copy shows the art the tile already has on screen —
    // read off the tile rather than queued and fetched a second time.
    // The side on show: a flipped copy is picked up by its back.
    const artOf = (k: string) => {
      const el = cellOf(k)?.querySelector<HTMLImageElement>(".deck-flip-side.is-shown .deck-tile-frame img");
      return el?.currentSrc || el?.src || null;
    };
    bulkReorder.active = true;
    setDragging({ key, src: artOf(key), name: copy?.card.name ?? "" });
    setMenu(null);
    const members = copy ? bulkDragGroup(copy, props.copies, bulk.selected) : null;
    if (!copy || !members) return;
    // The grabbed tile, then the next selected cards (a transform tile
    // rides with its front; it is not a card of the Selection's own).
    const cards = [copy, ...members.filter((c) => c.key !== key && c.face === 0)]
      .slice(0, DRAG_GROUP_CARDS)
      .map((c): DragCard => ({ key: c.key, src: artOf(c.key), name: c.card.name }));
    // Slot n is where the n-th tile sits now, before anything moves.
    const byKey = new Map<string, HTMLElement>();
    document
      .querySelectorAll<HTMLElement>(".deck-pages .deck-cell[data-copy-key]")
      .forEach((el) => {
        byKey.set(el.dataset.copyKey!, el);
      });
    const els = props.copies.map((c) => byKey.get(c.key) ?? null);
    slots.current = els.map((el) => {
      const r = el?.getBoundingClientRect();
      return r
        ? { x: r.left + window.scrollX, y: r.top + window.scrollY, w: r.width, h: r.height }
        : { x: 0, y: 0, w: 0, h: 0 };
    });
    const press = e.activatorEvent;
    const byPointer = press instanceof PointerEvent;
    pointer.current = byPointer ? { x: press.clientX, y: press.clientY } : null;
    live.current = {
      members,
      preview: [...props.copies],
      home: new Map(props.copies.map((c, i) => [c.key, { i, el: els[i] }])),
      at: props.copies.map((_, i) => i),
      start: props.copies.findIndex((c) => c.key === key),
    };
    setGroup({ members, cards, byPointer });
  };
  // A keyboard drag has no pointer to test: it moves by dnd-kit's `over`,
  // one deliberate step at a time.
  const onDragOver = (e: DragOverEvent) => {
    const d = live.current;
    if (!d || !e.over || !(e.activatorEvent instanceof KeyboardEvent)) return;
    const overKey = String(e.over.id);
    const at = d.preview.findIndex((c) => c.key === overKey);
    if (at >= 0) moveBlock(at);
  };
  const onDragEnd = (e: DragEndEvent) => {
    if (group) {
      const next = live.current?.preview ?? props.copies;
      endDrag();
      if (next.every((c, i) => c.key === props.copies[i]?.key)) return;
      if (next.some((c) => c.placementId == null)) return;
      props.reorder(next.map((c) => c.placementId!));
      return;
    }
    endDrag();
    const { active, over } = e;
    if (!over || active.id === over.id) return;
    const from = props.copies.findIndex((c) => c.key === active.id);
    const to = props.copies.findIndex((c) => c.key === over.id);
    if (from < 0 || to < 0) return;
    const next = arrayMove([...props.copies], from, to);
    // A copy whose placement hasn't been read back yet (added a moment ago)
    // has no id to send; the drop is dropped rather than half-applied.
    if (next.some((c) => c.placementId == null)) return;
    props.reorder(next.map((c) => c.placementId!));
  };

  const cols = Math.max(1, Math.round(props.cols));
  const perPage = cols * Math.max(1, Math.round(props.rows));
  const pages: DeckCopy[][] = [];
  for (let i = 0; i < props.copies.length; i += perPage) pages.push(props.copies.slice(i, i + perPage));

  // The menu's "Card back…" opens the same CardBackPicker the control row
  // shows, through the button each cell registers — one picker per card, not
  // a second hidden one.
  const backBtns = useRef(new Map<number, HTMLElement>());
  const registerBack = useCallback((cardId: number, button: HTMLElement | null) => {
    if (button) backBtns.current.set(cardId, button);
    else backBtns.current.delete(cardId);
  }, []);
  const openBackPicker = (card: CardRow) => backBtns.current.get(card.id)?.click();

  // A card's images are always read from the current list: a card removed
  // while its modal is open must not keep showing stale rows.
  const imagesCard = images ? (cards.find((c) => c.id === images.id) ?? null) : null;
  const menuActions = menu ? makeActions(props, menu.copy) : null;
  // The card-back picker is mounted once per card (its first copy), so the
  // menu's "Card Back…" has exactly one control to open.
  const firstCopyKey = new Map<number, string>();
  for (const c of props.copies) if (!firstCopyKey.has(c.card.id)) firstCopyKey.set(c.card.id, c.key);
  const splitCards = new Set(props.copies.flatMap((c) => (c.face === 1 ? [c.card.id] : [])));
  // Which transform tile goes with which front: a card's k-th transform in
  // print order with its k-th front, as the placements anchor them
  // (card_placements.rs). Nothing ties a particular pair together beyond
  // that — every copy of a card prints the same images.
  const partnerOf = useMemo(() => {
    const fronts = new Map<number, string[]>();
    const backs = new Map<number, string[]>();
    for (const c of props.copies) {
      const by = c.face === 1 ? backs : fronts;
      const list = by.get(c.card.id);
      if (list) list.push(c.key);
      else by.set(c.card.id, [c.key]);
    }
    const out = new Map<string, string>();
    for (const [id, keys] of backs) {
      const f = fronts.get(id) ?? [];
      keys.forEach((key, k) => {
        if (f[k] == null) return;
        out.set(key, f[k]);
        out.set(f[k], key);
      });
    }
    return out;
  }, [props.copies]);

  return (
    <>
      <DndContext
        sensors={sensors}
        // A pointer group drag finds its own slot (above): dnd-kit comparing
        // the pointer with every tile on every move would go unused.
        collisionDetection={group?.byPointer ? noCollisions : closestCenter}
        onDragStart={onDragStart}
        onDragOver={onDragOver}
        onDragEnd={onDragEnd}
        onDragCancel={endDrag}
      >
        <SortableContext items={props.copies.map((c) => c.key)} strategy={group ? noShift : rectSortingStrategy}>
          {/* is-dragging lifts each page's sideways-scroll clipping for the
              drag: the copies shifting along slide into a neighbouring page's
              slots, outside their own page's box (styles.css). */}
          <div
            className={"deck-pages" + (dragging ? " is-dragging" : "") + (group ? " is-group-drag" : "")} data-tour="deck-grid">
            {pages.map((page, pi) => (
              <section key={pi} className="deck-page">
                <BulkPageHead page={page} copies={props.copies}>
                  Page {pi + 1} · {page.length} of {perPage} Slots
                </BulkPageHead>
                <div
                  className={
                    "deck-grid" +
                    (props.tileLayout !== "full" ? ` is-${props.tileLayout}` : "") +
                    (props.tileLayout !== "full" && !props.statusHidden ? " has-status" : "") +
                    (props.tileLayout === "full" && props.statusHidden ? " no-foot" : "")
                  }
                  style={{ "--deck-cols": cols, "--deck-tile-w": `${props.tileWidth}px` } as CSSProperties}
                >
                  {page.map((copy) => (
                    <SortableCell
                      key={copy.key}
                      copy={copy}
                      sibling={
                        hover?.face === 0 &&
                        copy.face === 0 &&
                        hover.card === copy.card.id &&
                        hover.key !== copy.key
                      }
                      partner={hover != null && partnerOf.get(hover.key) === copy.key}
                      split={splitCards.has(copy.card.id)}
                      lifted={dragging?.key === copy.key || groupKeys.has(copy.key)}
                      selected={bulkIsSelected(copy, props.copies, bulk.selected)}
                      onBulkClick={(e) => bulkTileClick(e, copy, props.copies)}
                      c={coverage.get(copy.card.id)!}
                      a={makeActions(props, copy)}
                      p={props}
                      origin={origin}
                      serverThumbs={serverThumbs}
                      corpus={corpus}
                      queue={queue}
                      ownsBackPicker={firstCopyKey.get(copy.card.id) === copy.key}
                      onHover={(on) =>
                        // Not mid-drag: a hover re-renders the Grid.
                        !bulkReorder.active &&
                        setHover((h) =>
                          on
                            ? { card: copy.card.id, key: copy.key, face: copy.face }
                            : h?.key === copy.key
                              ? null
                              : h,
                        )
                      }
                      onShowImages={() => setImages(copy.card)}
                      onMenu={(x, y) => setMenu({ copy, x, y })}
                      onBackTrigger={registerBack}
                    />
                  ))}
                  {pi === pages.length - 1 &&
                    Array.from({ length: perPage - page.length }, (_, i) => (
                      <span key={`empty-${i}`} className="deck-slot-empty" aria-hidden="true" />
                    ))}
                </div>
              </section>
            ))}
          </div>
        </SortableContext>
        {/* No drop animation: the floating copy would glide into the slot
            while the real tile under it, no longer "lifted", shows a frame
            before dnd-kit hides it — a flash. Letting go just lands it. */}
        <DragOverlay dropAnimation={null}>
          {dragging && group ? (
            // A dragged Selection: the grabbed card and two more, each at
            // its own angle, like a few cards pinched together. Nothing
            // moves inside it — it only follows the pointer.
            <span className="deck-drag-group">
              {group.cards.map((c) => (
                <span key={c.key} className="deck-drag-group-card">
                  {c.src ? (
                    <img src={c.src} alt={c.name} draggable={false} />
                  ) : (
                    <span className="deck-drag-ghost-name">{c.name}</span>
                  )}
                </span>
              ))}
              {/* The Bulk Actions Menu already says how many are selected;
                  the stack says it only when that menu is not on show. */}
              {(bulkMenuHidden || !bulk.mode) && (
                <span className="deck-drag-group-count mono">{bulk.selected.size}</span>
              )}
            </span>
          ) : dragging ? (
            <span className="deck-drag-ghost">
              {dragging.src ? (
                <img src={dragging.src} alt={dragging.name} draggable={false} />
              ) : (
                <span className="deck-drag-ghost-name">{dragging.name}</span>
              )}
            </span>
          ) : null}
        </DragOverlay>
      </DndContext>

      {menu && menuActions && (
        <TileMenu
          x={menu.x}
          y={menu.y}
          items={
            // A selected tile's menu acts on the whole selection.
            bulkIsSelected(menu.copy, props.copies, bulk.selected)
              ? [
                  {
                    label: bulkCountLabel(bulk.selected.size),
                    head: true,
                    action: { run: () => {}, label: "", disabled: true },
                  },
                  SEP,
                  ...props.bulkActions.map((b) => ({
                    label: b.label,
                    action: { run: b.run, label: b.label, title: b.title, danger: b.danger, disabled: b.disabled },
                  })),
                ]
              : menuFor(
                  coverage.get(menu.copy.card.id)!,
                  menuActions,
                  menu.copy.face === 1,
                  menu.copy.card.custom_image_id != null,
                  props.serverUnavailable,
                  () => openBackPicker(menu.copy.card),
                  () => setImages(menu.copy.card),
                )
          }
          onClose={() => setMenu(null)}
        />
      )}

      {imagesCard && (
        <CardImagesModal
          card={imagesCard}
          faces={props.facesFor(imagesCard)}
          library={props.library}
          serverUnavailable={props.serverUnavailable}
          warnCpu={warnCpu}
          onRefetch={props.refetch}
          onRegen={props.regen}
          onClose={() => setImages(null)}
        />
      )}
    </>
  );
}

/** `CSS.escape` where the webview has it; keys are `p123` / `c12-0`, so the
 *  fallback never has anything to escape anyway. */
const CSS_ESCAPE = (s: string) => (typeof window !== "undefined" && window.CSS?.escape ? window.CSS.escape(s) : s);

/** One printed copy in the grid: its tile, and the control row under it. The
 *  tile and everything painted on it are DeckTile's; this is the part that
 *  gives the tile the Row view's controls, and makes it something you can
 *  pick up. */
function SortableCell(props: {
  copy: DeckCopy;
  /** Another front of the card whose front is under the pointer. */
  sibling: boolean;
  /** The other half of the copy under the pointer: a front's transform
   *  tile, or a transform tile's front. */
  partner: boolean;
  /** This card's transform side has tiles of its own (DeckCopy.face 1). */
  split: boolean;
  /** This copy is the one being dragged: its slot stays, faded, as the
   *  drop target the others shift around. */
  lifted: boolean;
  /** In the bulk selection (a transform tile: its front is), and the
   *  click that puts it there — true when the selection took the click. */
  selected: boolean;
  onBulkClick: (e: ReactMouseEvent) => boolean;
  c: CardCoverage;
  a: TileActions;
  p: DeckGridProps;
  origin: ImageOrigin | null;
  serverThumbs: boolean;
  corpus: CorpusStamp;
  queue: ThumbnailQueue;
  ownsBackPicker: boolean;
  onHover: (on: boolean) => void;
  onShowImages: () => void;
  onMenu: (x: number, y: number) => void;
  onBackTrigger: (cardId: number, button: HTMLElement | null) => void;
}) {
  const { copy, sibling, partner, lifted } = props;
  const { onHover, onMenu } = props;
  // No layout animation on the drop: dnd-kit's default slides the dropped
  // copy in from the rect it measured at pick-up, i.e. it draws it in its
  // ORIGINAL slot first — a one-frame flash of the old order. The new order
  // just appears.
  const { attributes, listeners, setNodeRef, setActivatorNodeRef, transform, transition } = useSortable({
    id: copy.key,
    animateLayoutChanges: () => false,
  });
  // The back picker's modal is portaled to <body> but is still this cell's
  // React child, so its events bubble up to the cell's handlers here. A press
  // and a few px of movement in the modal would lift the card behind it (dnd-kit's
  // pointer activator doesn't check the target), and a right-click there
  // would open this card's menu. The cell answers only for what is inside it.
  const ownListeners = useMemo(
    () =>
      listeners &&
      Object.fromEntries(
        Object.entries(listeners).map(([name, handler]) => [
          name,
          (e: SyntheticEvent<HTMLElement>) => {
            // A ⌘/Ctrl or Shift press starts the selection's drag rectangle,
            // not a reorder (bulkSelect.ts).
            if (inCell(e) && !bulkOwnsPress(e)) handler(e);
          },
        ]),
      ),
    [listeners],
  );
  const style: CSSProperties = {
    transform: CSS.Translate.toString(transform),
    transition,
  };
  const isTransform = copy.face === 1;
  // The tile's contents (CellBody) are memoized on what they draw, so the
  // handlers they are given must not change with every render: these call
  // through to whatever the latest render passed.
  const latest = useRef(props);
  latest.current = props;
  const stable = useMemo(
    () => ({
      a: {
        download: () => latest.current.a.download(),
        upscaleAt: (dpi: number) => latest.current.a.upscaleAt(dpi),
        removeCopy: () => latest.current.a.removeCopy(),
        openPrintingWith: (request: PickerOpenRequest) =>
          latest.current.a.openPrintingWith(request),
      },
      onBulkClick: (e: ReactMouseEvent) => latest.current.onBulkClick(e),
      onShowImages: () => latest.current.onShowImages(),
    }),
    [],
  );
  return (
    <div
      ref={(el) => {
        setNodeRef(el);
        setActivatorNodeRef(el);
      }}
      style={style}
      className={
        "deck-cell" +
        (isTransform ? " is-transform" : "") +
        (sibling ? " is-sibling" : "") +
        (partner ? " is-partner" : "") +
        (lifted ? " is-lifted" : "") +
        (props.selected ? " is-selected" : "")
      }
      data-copy-key={copy.key}
      {...attributes}
      {...ownListeners}
      aria-roledescription="card copy — hold to move"
      // dnd-kit makes the cell focusable (tabIndex 0) so the keyboard can pick
      // it up, which also lets a mouse press focus it — including a press on
      // a button inside it (Flip, the trash, a badge): WebKit never focuses a
      // clicked button, it focuses the nearest focusable ancestor instead,
      // which is the cell. Focus left behind by a click turns :focus-visible
      // the moment any key is pressed (Escape out of the printing picker,
      // ⌘⇧R) — the accent ring appears on a card nobody tabbed to, and Space
      // would lift it. So a mouse press anywhere in the cell moves no focus
      // here; it only lets go of what was focused, as a click on plain page
      // would. A field (the back picker's) still takes focus as normal, and
      // a field of this cell's keeps it while you click around beside it.
      // Presses in the back picker's modal reach here too — React bubbles
      // through its portal — and are left alone: it isn't in the cell.
      onMouseDown={(e) => {
        if (!inCell(e)) return;
        const field = "input, select, textarea, [contenteditable]";
        if ((e.target as HTMLElement).closest(field)) return;
        e.preventDefault();
        const held = document.activeElement;
        if (held instanceof HTMLElement && !(e.currentTarget.contains(held) && held.matches(field))) held.blur();
      }}
      onMouseEnter={() => onHover(true)}
      onMouseLeave={() => onHover(false)}
      onContextMenu={(e) => {
        if (!inCell(e)) return;
        e.preventDefault();
        onMenu(e.clientX + 2, e.clientY + 2);
      }}
    >
      <CellBody
        copy={copy}
        split={props.split}
        c={props.c}
        quantity={props.a.quantity}
        a={stable.a}
        p={props.p}
        origin={props.origin}
        serverThumbs={props.serverThumbs}
        corpus={props.corpus}
        queue={props.queue}
        ownsBackPicker={props.ownsBackPicker}
        onBulkClick={stable.onBulkClick}
        onShowImages={stable.onShowImages}
        onBackTrigger={props.onBackTrigger}
      />
    </div>
  );
}

interface CellBodyProps {
  copy: DeckCopy;
  split: boolean;
  c: CardCoverage;
  quantity: number;
  a: Pick<
    TileActions,
    "download" | "upscaleAt" | "removeCopy" | "openPrintingWith"
  >;
  /** Read for what it draws only (the comparison below lists it); what it
   *  does goes through `a` and the handlers, which are stable. */
  p: DeckGridProps;
  origin: ImageOrigin | null;
  serverThumbs: boolean;
  corpus: CorpusStamp;
  queue: ThumbnailQueue;
  ownsBackPicker: boolean;
  onBulkClick: (e: ReactMouseEvent) => boolean;
  onShowImages: () => void;
  onBackTrigger: (cardId: number, button: HTMLElement | null) => void;
}

/** Everything inside a cell: the art, what is painted on it, the foot.
 *  Memoized, because the cell around it re-renders whenever a drag starts,
 *  moves or ends (dnd-kit's context) and whenever the pointer crosses a
 *  tile (the Grid's hover): with a deck's worth of tiles drawing their
 *  contents again each time, picking a card up waited on all of them. */
const CellBody = memo(
  function CellBody(props: CellBodyProps) {
    const {
      copy,
      split,
      c,
      quantity,
      a,
      p,
      origin,
      serverThumbs,
      corpus,
      queue,
      ownsBackPicker,
    } = props;
    const { onBulkClick, onShowImages, onBackTrigger } = props;
    const card = copy.card;
    const custom = card.custom_image_id != null;
    const hasSomeImages = hasImages(c);
    // Flip turns this copy over: a double-faced card to its other face
    // (whatever the PDF tab pairs), any other card to the back it prints with.
    // Per copy, not per card — if the flipped face ever becomes the one that
    // prints (as on Proxxied), it is a placement's property. Not saved: a
    // reload shows every copy face up. The back side mounts on the first flip
    // only, so an unflipped deck queues no extra thumbnails.
    const { settings } = useProject();
    const [flipped, setFlipped] = useState(false);
    const [backMounted, setBackMounted] = useState(false);
    const [noBackFace, setNoBackFace] = useState(false);
    const backFace = c.faces.find((f) => f.faceLabel === "back");
    const dfcKnown =
      c.faces.some((f) => f.faceLabel === "back" || f.faceLabel === "front") ||
      (card.face_art ?? []).some((fa) => fa.total_faces > 1);
    const singleKnown =
      custom || (!dfcKnown && c.faces.some((f) => f.variants.length > 0));
    const hasFace1Art = (card.face_art ?? []).some((fa) => fa.face === 1);
    // Whether a card is double-faced is known once its faces have been
    // downloaded or generated (or face art says so); one not known either way
    // tries face 1, and falls back to its card back when there is none.
    const showBackFace =
      !singleKnown && !noBackFace && (hasFace1Art || card.scryfall_id != null);
    const transformOnBack =
      !!settings.back_printing &&
      !!settings.back_faces_as_reverse &&
      backFace != null;
    // A transform side printing as a card of its own has a tile of its own
    // (copy.face 1, docs/adr/0009): it shows that face, and both it and its
    // front flip to the card back each prints with — that is what's on their
    // other side now.
    const isTransform = copy.face === 1;
    // Read off the tiles drawn, not this card's faces: a printing being
    // downloaded shows as one placeholder face until it lands.
    const splitDfc = isTransform || split;
    // A Back Card printing as a card of its own (docs/adr/0012): its tile is
    // this card's transform tile, and both tiles flip to the back any other
    // card would take.
    const backCardOnItsOwn =
      splitDfc && card.back_mode === "card" && card.back_card != null;
    // The tile paints the image it would actually print: the FRONT face's variant
    // at the selected model and the highest selected DPI, through the gallery thumb
    // endpoint like every other upscale thumb. When that badge is grey — nothing
    // generated at that pair yet — the tile keeps the source art it would show
    // anyway. DeckTile queues it like any other tile image, so a deck still loads
    // thumbnails as it scrolls, and a variant thumb that 404s costs that image and
    // not the tile.
    const goalDpi = p.dpis.length > 0 ? Math.max(...p.dpis) : null;
    const painted =
      goalDpi != null
        ? c.faces[0]?.variants.find(
            (v) =>
              v.dpi === goalDpi &&
              v.model === p.model &&
              v.status === "done" &&
              v.galleryItemId != null,
          )
        : undefined;
    const paintedUrl =
      painted?.galleryItemId != null
        ? generationApi.imageUrl(painted.galleryItemId, "thumb")
        : null;
    const paintedBack =
      goalDpi != null
        ? backFace?.variants.find(
            (v) =>
              v.dpi === goalDpi &&
              v.model === p.model &&
              v.status === "done" &&
              v.galleryItemId != null,
          )
        : undefined;
    const paintedBackUrl =
      paintedBack?.galleryItemId != null
        ? generationApi.imageUrl(paintedBack.galleryItemId, "thumb")
        : null;
    const frontTile =
      isTransform && backCardOnItsOwn ? (
        <BackSide card={card} customs={p.library} />
      ) : isTransform ? (
        <DeckTile
          card={card}
          library={p.library}
          origin={origin}
          serverThumbs={serverThumbs}
          corpus={corpus}
          queue={queue}
          variantSrc={paintedBackUrl}
          face={1}
        />
      ) : (
        <DeckTile
          card={card}
          library={p.library}
          origin={origin}
          serverThumbs={serverThumbs}
          corpus={corpus}
          queue={queue}
          variantSrc={paintedUrl}
        />
      );

    return (
      <>
        {/* A click on the art (released before the pointer moved far enough to
            drag) opens the printing picker; a Custom Image has none, so
            nothing. A click on the trash stays the trash's. */}
        <span
          className={`deck-tile-wrap${custom || p.serverUnavailable ? "" : " is-pickable"}`}
          onClick={(e) => {
            if ((e.target as HTMLElement).closest("button")) return;
            if (onBulkClick(e)) return;
            if (custom || p.serverUnavailable) return;
            a.openPrintingWith(
              isTransform && backCardOnItsOwn
                ? { source: "scryfall", face: 0, side: "back" }
                : isTransform
                  ? transformPickerRequest(card)
                  : pickerRequestFor(card),
            );
          }}
        >
          <BulkTileMark copy={copy} copies={p.copies} />
          <span className={`deck-flip${flipped ? " is-flipped" : ""}`}>
            <span className="deck-flip-inner">
              <span
                className={`deck-flip-side is-front${flipped ? "" : " is-shown"}`}
              >
                {frontTile}
              </span>
              {backMounted && (
                <span
                  className={`deck-flip-side is-back${flipped ? " is-shown" : ""}`}
                  aria-hidden={!flipped}
                >
                  {showBackFace &&
                  !splitDfc &&
                  !(card.back_mode === "card" && card.back_card) ? (
                    <DeckTile
                      card={card}
                      library={p.library}
                      origin={origin}
                      serverThumbs={serverThumbs}
                      corpus={corpus}
                      queue={queue}
                      variantSrc={paintedBackUrl}
                      face={1}
                      onFaceMissing={
                        dfcKnown ? undefined : () => setNoBackFace(true)
                      }
                    />
                  ) : (
                    <BackSide
                      card={card}
                      customs={p.library}
                      projectBack={backCardOnItsOwn}
                    />
                  )}
                </span>
              )}
            </span>
          </span>
          {/* Painted ON the art, in a box that mirrors the art frame's own box
              (same width, same 488/680 aspect), so the offsets in styles.css
              are margins off the card. The trash (top-right) and Flip
              (bottom-left) live here, on hover, so every card size has them —
              the smaller sizes hide the foot. */}
          <span className="deck-tile-ov">
            {p.tileLayout !== "full" && !p.statusHidden && (
              <StatusDots c={c} model={p.model} />
            )}
            <button
              type="button"
              className="btn-sm icon-button deck-tile-flip deck-reveal"
              onClick={() => {
                setBackMounted(true);
                setFlipped((f) => !f);
              }}
              aria-pressed={flipped}
              title={
                flipped ? "Flip to the front" : "Flip — see this copy's back"
              }
              aria-label="Flip"
            >
              <FlipIcon />
            </button>
            {/* A transform side goes with its front's copy: no trash of its own. */}
            {!isTransform && (
              <button
                type="button"
                className="btn-sm btn-danger icon-button deck-tile-trash deck-reveal"
                onClick={a.removeCopy}
                title={
                  quantity > 1
                    ? `Remove this copy (${quantity - 1} left)`
                    : "Remove this card from the deck"
                }
                aria-label="Remove this copy"
              >
                <TrashIcon />
              </button>
            )}
          </span>
        </span>

        {/* The foot, in the Row view's own buttons and badges: the card's back
            swatch on the left; the coverage badges and the images modal's eye
            in the bottom-right corner. The name and printing are printed on the
            card itself, so the tile doesn't repeat them. */}
        <span className="deck-cell-foot">
          <span className="deck-cell-foot-left">
            {/* Mounted on every copy (they share the card's back); the first
                copy's is registered so the right-click menu's "Card Back…"
                opens this same control. */}
            <span
              ref={
                ownsBackPicker
                  ? (el) =>
                      onBackTrigger(
                        card.id,
                        el?.querySelector("button") ?? null,
                      )
                  : undefined
              }
            >
              <CardBackPicker
                card={card}
                transformOnBack={transformOnBack}
                backCardOnItsOwn={backCardOnItsOwn}
                onOpenPicker={
                  card.scryfall_id != null &&
                  card.custom_image_id == null &&
                  !p.serverUnavailable
                    ? () =>
                        a.openPrintingWith({
                          source: "scryfall",
                          face: 0,
                          side: "back",
                        })
                    : undefined
                }
              />
            </span>
          </span>
          {/* The status IS the button: a grey badge runs its job when clicked. */}
          <CoverageBadges
            c={c}
            model={p.model}
            serverUnavailable={p.serverUnavailable}
            onDownload={a.download}
            onUpscaleAt={a.upscaleAt}
          />
          {/* The images live in a modal, so the grid never reflows; the
              right-click menu opens it too, this is the shortcut. */}
          <button
            type="button"
            className="btn-sm icon-button"
            aria-label="Show images"
            onClick={onShowImages}
            disabled={!hasSomeImages}
            title={
              hasSomeImages
                ? "Show images — every version of this card, in a modal"
                : "Nothing to show yet — download or generate this card first"
            }
          >
            <EyeIcon />
          </button>
        </span>
      </>
    );
  },
  (x, y) =>
    x.copy === y.copy &&
    x.split === y.split &&
    x.c === y.c &&
    x.quantity === y.quantity &&
    x.a === y.a &&
    x.origin === y.origin &&
    x.serverThumbs === y.serverThumbs &&
    x.corpus === y.corpus &&
    x.queue === y.queue &&
    x.ownsBackPicker === y.ownsBackPicker &&
    x.onBulkClick === y.onBulkClick &&
    x.onShowImages === y.onShowImages &&
    x.onBackTrigger === y.onBackTrigger &&
    x.p.library === y.p.library &&
    x.p.dpis === y.p.dpis &&
    x.p.model === y.p.model &&
    x.p.serverUnavailable === y.p.serverUnavailable &&
    x.p.tileLayout === y.p.tileLayout &&
    x.p.statusHidden === y.p.statusHidden &&
    x.p.copies === y.p.copies,
);

/** One face of one copy's art, and nothing else: the tile the cell above
 *  turns over and puts its trash and foot around. */
/** Whether an event bubbling to a handler started inside that handler's
 *  element in the DOM — not in a modal portaled out of it, whose events
 *  React still bubbles through its React parents. */
function inCell(e: SyntheticEvent<HTMLElement>): boolean {
  return e.currentTarget.contains(e.target as Node);
}

/** Every tile image that has finished loading this session, by its image
 *  key. A copy dragged onto another page — or shifted across a page break
 *  by someone else's drop — is a new React element under that page's grid,
 *  so its tile mounts afresh. Without this it would go back into the load
 *  queue and draw an empty frame until its turn came: a visible flicker on
 *  every drop that crosses a page. An image in here is already in the
 *  webview's cache, so a tile showing it skips the queue and decodes it
 *  synchronously instead. */
const loadedTileImages = new Set<string>();

/** The card database's imported_at, which the printing thumbnails' URLs
 *  carry; null when the server has no database (or the status failed), and
 *  undefined until the status has answered — nothing is asked for until
 *  then, so a tile doesn't load once without it and again with it. */
type CorpusStamp = string | null | undefined;

function DeckTile(props: {
  card: CardRow;
  library: ReadonlyMap<number, CustomImage>;
  /** null until App Settings' image origin has loaded: nothing is asked
   *  for until the tile knows which origin to ask it through. */
  origin: ImageOrigin | null;
  serverThumbs: boolean;
  corpus: CorpusStamp;
  queue: ThumbnailQueue;
  /** Paint a generated variant's own thumbnail (the gallery thumb endpoint)
   *  instead of the art this card prints from, so the tile shows the image
   *  that would actually print. It is a tile image like any other here — it
   *  waits for its turn in the load queue and re-queues when it changes — and
   *  it falls back to the source art when it is missing or fails. */
  variantSrc?: string | null;
  /** Which face to draw — 1 is a double-faced card's back. */
  face?: number;
  /** Every image for this face failed: a card that turned out not to have
   *  a face 1. */
  onFaceMissing?: () => void;
}) {
  const { card, library, origin, serverThumbs, corpus, queue, variantSrc, face = 0, onFaceMissing } = props;
  const art = tileArt(card, face);
  // The image identity that failed, not just "something failed": a variant
  // thumbnail that 404s must not black out a tile that has its source art to
  // fall back on.
  const [failedKey, setFailedKey] = useState<string | null>(null);
  const frameRef = useRef<HTMLSpanElement>(null);
  // Which image this tile WOULD draw, worked out before its turn in the queue
  // is asked for: a tile spends one turn per image, and a generated variant's
  // thumbnail is a different image from the printing's (imageGrid.ts).
  // Keyed by the card database too (CorpusStamp): a failure is remembered
  // under its url, so the next import's url is a fresh try.
  const artUrl =
    art.kind === "server" && serverThumbs && origin != null && corpus !== undefined
      ? generationApi.cardThumbUrl(art.scryfallId, art.face, origin, null, corpus)
      : null;
  const variantUrl = variantSrc != null && serverThumbs ? variantSrc : null;
  const customId = art.kind === "local" ? art.customImageId : null;
  const localKey = customId != null ? `custom:${customId}` : null;
  const imageKey = variantUrl ?? artUrl ?? localKey;
  // Tiles take turns loading. A deck is hundreds of thumbnails, each one a
  // fetch to the sidecar on a machine where the webview opens six connections
  // per host and queues them in the order the tiles were built: unthrottled,
  // the tiles in view wait behind every tile above them. A variant thumbnail
  // needs the queue too, and needs no image origin to ask through: the file is
  // the server's own.
  const canAsk =
    variantUrl != null ||
    art.kind === "local" ||
    (art.kind === "server" && serverThumbs && origin != null && corpus !== undefined);
  const warm = imageKey != null && loadedTileImages.has(imageKey);
  const queued = useQueuedThumb(queue, frameRef, canAsk && !warm, false, imageKey);
  const load = warm || queued.load;
  const settle = queued.settle;
  const localQuery = useQuery({
    // The same key the Customs tab's tiles use, so a card and the library
    // copy of its art cost one round trip, not two.
    queryKey: ["custom-thumb", customId],
    queryFn: () => projectApi.customImageThumbnail(customId!),
    enabled: customId != null && load,
    staleTime: Infinity,
  });
  const localImage = customId != null ? library.get(customId) : undefined;
  // Fetched-but-nothing is a real answer: the library no longer holds the
  // art this card points at (it was deleted out from under the project).
  // Without treating it as a placeholder the tile would stay an empty
  // frame, and hold its turn in the load queue until that times out.
  const localEmpty = customId != null && localQuery.isFetched && localQuery.data == null;
  // Art declared to carry bleed shows as cut, the bleed cropped off as the
  // Customs tiles and the row thumbnails crop it: the server keeps the
  // bled file, and every view trims it for display.
  const trimmed =
    localImage?.includes_bleed && localImage.bleed_mm > 0
      ? fillFrameWith(
          trimGeometry({ w: localImage.width, h: localImage.height }, localImage.bleed_mm).trim,
        )
      : null;
  // Each candidate carries the name it is marked failed under — a Custom
  // Image's bytes arrive as a data URL, so it gets a short key rather than its
  // own url. Tried in order, once each: a variant thumbnail that 404s (its file
  // is not on the server yet) costs that image, not the tile.
  const candidates: { key: string; url: string | null }[] = [
    ...(variantUrl != null ? [{ key: variantUrl, url: variantUrl }] : []),
    ...(artUrl != null ? [{ key: artUrl, url: artUrl }] : []),
    ...(localKey != null ? [{ key: localKey, url: localQuery.data ?? null }] : []),
  ];
  const shown = candidates.find((c) => load && c.url != null && c.key !== failedKey) ?? null;
  const src = shown?.url ?? null;
  // No src is either "nothing to draw" (placeholder) or "its turn hasn't
  // come / the bytes are on the way" (an empty card-shaped frame).
  const placeholderReason =
    (failedKey != null || localQuery.isError || localEmpty) && candidates.length > 0
      ? "Couldn't load this art"
      : art.kind === "pending"
        ? "MPC Fill art not downloaded yet"
        : art.kind === "none"
          ? card.set_code
            ? "No art found for this card"
            : "No printing pinned"
          : art.kind === "server" && !serverThumbs
            ? "Art needs a newer generation server"
            : null;
  // A turn handed to a tile that will never draw (its art is gone, or every
  // candidate has already failed) goes straight back to the queue instead of
  // being held to its 15 s timeout.
  const settledOut = localEmpty || (src == null && failedKey != null);
  useEffect(() => {
    if (settledOut) settle();
  }, [settledOut, settle]);
  const allFailed = src == null && failedKey != null && !candidates.some((c) => c.key !== failedKey);
  useEffect(() => {
    if (allFailed) onFaceMissing?.();
  }, [allFailed, onFaceMissing]);
  const setLabel =
    card.set_code && card.collector_number
      ? `${card.set_code.toUpperCase()} #${card.collector_number}`
      : null;
  // The last image this tile finished drawing. When the tile's image changes
  // under it — an upscale at the goal DPI finishing swaps the source art for
  // the variant's thumbnail, a new printing swaps the art — the new image
  // waits for a queue turn and then loads, and dropping the old one first
  // blanked the frame for all of that: the tile visibly "refreshed". The old
  // image stays up until the new one is decoded, and the swap is one frame.
  // Not when the tile has nothing left to draw (a placeholder): that shows.
  const [drawnSrc, setDrawnSrc] = useState<string | null>(null);
  const held = drawnSrc != null && drawnSrc !== src && (src != null || placeholderReason == null) ? drawnSrc : null;
  const imgStyle: CSSProperties | undefined = trimmed
    ? { display: "block", position: "absolute", maxWidth: "none", objectFit: "fill", ...trimmed }
    : undefined;
  // No hover tooltip: the name is the label under the art, and
  // the printing is the control row's button, so one would only repeat them.
  return (
    <div className="deck-tile">
      <span
        ref={frameRef}
        className={`deck-tile-frame${isAlphaPrinting(card.set_code) ? " alpha-corners" : ""}`}
      >
        {src || held ? (
          <>
            {held && <img key={held} src={held} alt="" aria-hidden draggable={false} style={imgStyle} />}
            {/* Keyed by url, so once it is drawn and the held image goes, this
                same element just stops being hidden. */}
            {src && (
              <img
                key={src}
                src={src}
                alt={card.name}
                className={held ? "deck-tile-incoming" : undefined}
                decoding={warm ? "sync" : "async"}
                draggable={false}
                style={imgStyle}
                onLoad={(e) => {
                  // Only the tile's own first-choice image counts as warm: a
                  // fallback (after a variant thumbnail 404'd) is not what a
                  // remounted tile would ask for first.
                  if (imageKey != null && shown?.key === imageKey) loadedTileImages.add(imageKey);
                  settle();
                  // Decoded before it replaces the held image, or the swap
                  // can paint a frame of nothing.
                  const url = src;
                  e.currentTarget
                    .decode()
                    .catch(() => {})
                    .finally(() => setDrawnSrc(url));
                }}
                onError={() => {
                  settle();
                  setFailedKey(shown?.key ?? null);
                }}
              />
            )}
          </>
        ) : placeholderReason ? (
          <TilePlaceholder card={card} setLabel={setLabel} reason={placeholderReason} />
        ) : null}
      </span>
    </div>
  );
}

/** What one tile draws. A face's MPC Fill or uploaded art wins over the
 *  printing's own; `pending` is such an art chosen but not downloaded
 *  yet, which has no bytes to show. */
type TileArt =
  | { kind: "server"; scryfallId: string; face: number }
  | { kind: "local"; customImageId: number }
  | { kind: "pending" }
  | { kind: "none" };

function tileArt(card: CardRow, face = 0): TileArt {
  const faceArt = (card.face_art ?? []).find((fa) => fa.face === face);
  if (faceArt) {
    if (faceArt.scryfall) {
      return {
        kind: "server",
        scryfallId: faceArt.scryfall.scryfall_id,
        face: faceArt.scryfall.source_face,
      };
    }
    // An import with "Art from: MPC Fill" records the drive id before any
    // bytes exist; the row says "Not Downloaded Yet" for it, and so here.
    return faceArt.custom_image_id != null
      ? { kind: "local", customImageId: faceArt.custom_image_id }
      : { kind: "pending" };
  }
  if (card.custom_image_id != null)
    return face === 0 ? { kind: "local", customImageId: card.custom_image_id } : { kind: "none" };
  // A card imported before the resolve flow, or one whose resolve never
  // landed, has a name and maybe a set but no printing id to ask for.
  if (card.scryfall_id) return { kind: "server", scryfallId: card.scryfall_id, face };
  return { kind: "none" };
}

/** A flipped single-faced copy — the card back it prints with,
 *  resolved exactly as the Back swatch resolves it (this card's own back,
 *  the universal back, or blank). A paired double-faced card flips to its
 *  other face instead; one whose transform side has a tile of its own
 *  flips both tiles to this. `projectBack` is a card whose Back Card
 *  prints as a card of its own: the choice went to that card, so this
 *  Reverse takes what the project gives it. */
function BackSide({
  card,
  customs,
  projectBack = false,
}: {
  card: CardRow;
  /** The Custom Image library, for the bleed of a Back Card's art. */
  customs: ReadonlyMap<number, CustomImage>;
  projectBack?: boolean;
}) {
  const { settings } = useProject();
  const library = useBackLibrary();
  const r = resolveBack(
    projectBack ? { ...card, back_mode: "inherit" } : card,
    library.data,
    settings.back_image_id ?? null,
    false,
  );
  const back = r.kind === "image" ? r.back : r.kind === "universal" ? r.back : undefined;
  const thumb = useBackThumb(back?.id);
  const cardThumb = useBackCardThumb(r.kind === "card" ? r.back : null, card.back_art);
  // A Back Card printing art that carries bleed shows as cut, like a front.
  const artId = r.kind === "card" ? (card.back_art?.custom_image_id ?? null) : null;
  const cardTrimmed = bleedTrimStyle(artId != null ? customs.get(artId) : null);
  const trimmed =
    back?.includes_bleed && back.bleed_mm > 0
      ? fillFrameWith(trimGeometry({ w: back.width, h: back.height }, back.bleed_mm).trim)
      : null;
  return (
    <div className="deck-tile">
      <span className="deck-tile-frame">
        {r.kind === "card" ? (
          cardThumb ? (
            <img src={cardThumb} alt={r.back.name} draggable={false} style={cardTrimmed} />
          ) : (
            <span className="deck-tile-placeholder">
              <span className="deck-tile-placeholder-name">{r.back.name}</span>
            </span>
          )
        ) : r.kind === "blank" ? (
          <span className="deck-tile-placeholder deck-back-blank">
            <span className="deck-tile-placeholder-name">Blank Back</span>
          </span>
        ) : thumb.data ? (
          <img
            src={thumb.data}
            alt={back?.label ?? "Card back"}
            draggable={false}
            style={
              trimmed
                ? { display: "block", position: "absolute", maxWidth: "none", objectFit: "fill", ...trimmed }
                : undefined
            }
          />
        ) : back == null && !library.isLoading ? (
          <span className="deck-tile-placeholder">
            <span className="deck-tile-placeholder-note">Pick one on the Backs tab, or with the Back swatch</span>
            <span className="deck-tile-placeholder-name">No Back Selected</span>
          </span>
        ) : null}
      </span>
    </div>
  );
}

/** Two arrows turning about a vertical axis — "turn it over". */
function FlipIcon() {
  return (
    <svg
      width={16}
      height={16}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden
    >
      <path d="M3 12a9 9 0 0 1 15.5-6.2L21 8" />
      <path d="M21 3v5h-5" />
      <path d="M21 12a9 9 0 0 1-15.5 6.2L3 16" />
      <path d="M3 21v-5h5" />
    </svg>
  );
}

/** The stand-in for a tile with no art to draw: card-shaped, so the grid
 *  keeps its shape, and carrying enough to tell the cards apart. */
function TilePlaceholder({
  card,
  setLabel,
  reason,
}: {
  card: CardRow;
  setLabel: string | null;
  reason: string;
}) {
  return (
    <span className="deck-tile-placeholder">
      <span className="deck-tile-placeholder-note">{reason}</span>
      {setLabel && (
        <span className="mono">
          <SetIcon setCode={card.set_code!} rarity={card.rarity ?? undefined} />
          {setLabel}
        </span>
      )}
      <span className="deck-tile-placeholder-name">{card.name}</span>
    </span>
  );
}

/** Where a click on a transform side's own tile opens the deck walk: that
 *  face's MPC Fill art if it prints some, else its printings. */
function transformPickerRequest(card: CardRow): PickerOpenRequest {
  const art = card.face_art?.find((fa) => fa.face === 1 && isImageFaceArt(fa));
  return { source: art ? "mpc" : "scryfall", face: 1 };
}

/** One copy's actions, each one the page's own handler. Plain function (not a
 *  hook) so the right-click menu can build the same actions for whichever copy
 *  it is open on. Everything but the copy actions is its card's. */
interface TileActions {
  quantity: number;
  download: () => void;
  upscale: () => void;
  upscaleAt: (dpi: number) => void;
  remove: () => void;
  removeCopy: () => void;
  addCopy: () => void;
  openPrinting: () => void;
  /** The row's own PrintingPicker opens the walk with whatever request it
   *  builds (it knows the pinned printing and MPC state). */
  openPrintingWith: (request: PickerOpenRequest) => void;
  openArt: () => void;
}

function makeActions(p: DeckGridProps, copy: DeckCopy): TileActions {
  const card = copy.card;
  return {
    quantity: card.quantity ?? 1,
    download: () => p.download(card),
    upscale: () => p.upscale(card),
    upscaleAt: (dpi) => p.upscaleAt(card, dpi),
    remove: () => p.remove(card),
    removeCopy: () => p.removeCopy(copy),
    addCopy: () => p.addCopy(card),
    openPrinting: () => p.openPicker(card, { source: "scryfall", face: 0 }),
    openArt: () => p.openPicker(card, { source: "mpc", face: 0 }),
    openPrintingWith: (request) => p.openPicker(card, request),
  };
}

/** The card's coverage, in the Row view's own badges, bottom-right of the
 *  tile: one per DPI, lowest first. A badge that is grey — nothing exists for
 *  that DPI at the selected model — IS its button: the original's downloads,
 *  a DPI's upscales just that DPI. Done badges are marks.
 *
 *  The original is labelled with the DPI its file actually is, because it IS
 *  one of these badges: the server records a printing's own Scryfall original
 *  at 300 DPI and an MPC Fill / Custom Image original at that file's measured
 *  DPI. Before anything is downloaded there is no file to measure, and it
 *  reads 300 — what a Scryfall original will be. Sorted low to high, the row
 *  reads as the chain it describes — the source, then the upscales. */
function CoverageBadges({
  c,
  model,
  serverUnavailable,
  onDownload,
  onUpscaleAt,
}: {
  c: CardCoverage;
  model: string;
  serverUnavailable: boolean;
  onDownload: () => void;
  onUpscaleAt: (dpi: number) => void;
}) {
  const name = modelDisplayName(model);
  // One card can print different sources per face (a Scryfall front, an MPC
  // back), so the badge shows the LOWEST of them — the DPI the card is
  // genuinely printable at from its originals — and the title lists them all.
  const faceDpis = [...new Set(c.originalDpis.filter((d): d is number => d != null))].sort(
    (a, b) => a - b,
  );
  const ogDpi = faceDpis[0] ?? null;
  const badge = (cover: Cover, key: string, label: string, title: string, act?: () => void) => {
    const actionable = act != null && (cover === "none" || cover === "failed") && !serverUnavailable;
    // The Row view's badge colours: done green, running blue (pulsing),
    // queued the pending colour, failed red, nothing yet the neutral "off" grey.
    const status = { done: "done", running: "running", pending: "pending", failed: "failed", none: "canceled" }[
      cover
    ];
    const cls = `badge badge-${status}${actionable ? " deck-badge-act" : ""}`;
    const body = (
      <>
        <span className="dot" />
        {label}
      </>
    );
    return actionable ? (
      <button key={key} type="button" className={cls} title={`${title} — click to run it`} onClick={act}>
        {body}
      </button>
    ) : (
      <span key={key} className={cls} title={title}>
        {body}
      </span>
    );
  };
  const badges = [
    ...c.targets.map((t) => ({
      dpi: t.dpi,
      el: badge(
        t.cover,
        `${t.dpi}`,
        `${t.dpi}`,
        `${t.dpi} DPI · ${name}: ${t.cover}`,
        () => onUpscaleAt(t.dpi),
      ),
    })),
    {
      dpi: ogDpi ?? ORIGINAL_DPI,
      el: badge(
        c.original,
        "og",
        `${ogDpi ?? ORIGINAL_DPI}`,
        ogDpi != null
          ? `Original ${faceDpis.join(" · ")} DPI: ${c.original}`
          : `Original (its DPI is known once the file is downloaded): ${c.original}`,
        onDownload,
      ),
    },
  ].sort((a, b) => a.dpi - b.dpi);
  return <span className="deck-badges">{badges.map((b) => b.el)}</span>;
}

/** The same coverage for a tile too small for its foot: a row of marks under
 *  the art, in the cell's own padding, so nothing sits on the card. A dot is
 *  the original, a dash is one goal DPI at the selected model, lowest first;
 *  the colours are the badges'. Marks only — the jobs stay in the right-click
 *  menu — with each one's state spelled out in the row's tooltip. */
function StatusDots({ c, model }: { c: CardCoverage; model: string }) {
  const name = modelDisplayName(model);
  const faceDpis = [...new Set(c.originalDpis.filter((d): d is number => d != null))].sort(
    (a, b) => a - b,
  );
  const cls = (cover: Cover) =>
    ({ done: "is-done", running: "is-running", pending: "is-pending", failed: "is-failed", none: "" })[cover];
  const targets = [...c.targets].sort((a, b) => a.dpi - b.dpi);
  const lines = [
    `Original${faceDpis.length ? ` · ${faceDpis.join(" · ")} DPI` : ""}: ${
      { done: "Downloaded", running: "Downloading", pending: "Queued", failed: "Failed", none: "Not Downloaded Yet" }[
        c.original
      ]
    }`,
    ...targets.map(
      (t) =>
        `${t.dpi} DPI · ${name}: ${
          { done: "Upscaled", running: "Upscaling", pending: "Queued", failed: "Failed", none: "Not Generated Yet" }[
            t.cover
          ]
        }`,
    ),
  ];
  return (
    <span
      className="deck-status"
      title={lines.join("\n")}
      role="img"
      aria-label={lines.join(", ")}
      // It sits in the art's click area: a click here isn't one on the card.
      onClick={(e) => e.stopPropagation()}
    >
      <i className={`deck-status-dot ${cls(c.original)}`} />
      {targets.map((t) => (
        <i key={t.dpi} className={`deck-status-dash ${cls(t.cover)}`} />
      ))}
    </span>
  );
}

interface MenuAction {
  run: () => void;
  label: string;
  disabled?: boolean;
  title?: string;
  danger?: boolean;
}

interface MenuItem {
  sep?: true;
  /** The bulk menu's count row: a heading, not something to pick. */
  head?: true;
  label?: string;
  action?: MenuAction;
}

const SEP: MenuItem = { sep: true };

/** The menu a right-click (or Control-click) on a copy opens. Its copy items
 *  stand in for the Row view's quantity stepper. */
function menuFor(
  c: CardCoverage,
  a: TileActions,
  transform: boolean,
  custom: boolean,
  disabled: boolean,
  openBackPicker: () => void,
  openImages: () => void,
): MenuItem[] {
  const has = hasImages(c);
  return [
    {
      label: "Change Printing…",
      action: {
        run: a.openPrinting,
        label: "Change Printing…",
        disabled: custom || disabled,
        title: custom ? "A Custom Image has no printing to change" : "Pick which printing this card uses",
      },
    },
    {
      label: "MPC Fill Art…",
      action: { run: a.openArt, label: "MPC Fill Art…", title: "Print this card from MPC Fill art" },
    },
    {
      label: "Card Back…",
      action: { run: openBackPicker, label: "Card Back…", title: "Choose what this card's Reverse prints" },
    },
    SEP,
    {
      label: "Show Images…",
      action: {
        run: openImages,
        label: "Show Images…",
        disabled: !has,
        title: has
          ? "This card's original and every upscale, in a modal (the grid never reflows)"
          : "Nothing to show yet — download or generate this card first",
      },
    },
    {
      label: "Download Original",
      action: {
        run: a.download,
        label: "Download Original",
        disabled,
        title: "The full-size image, without upscaling",
      },
    },
    {
      label: "Upscale",
      action: {
        run: a.upscale,
        label: "Upscale",
        disabled,
        title: "This card's art to the selected DPIs",
      },
    },
    // A transform side's tile adds and removes no copies: its front's does.
    ...(transform ? [] : copyItems(a)),
  ];
}

/** The menu's copy items, which stand in for the Row view's stepper. */
function copyItems(a: TileActions): MenuItem[] {
  return [
    SEP,
    {
      label: "Add Another Copy",
      action: {
        run: a.addCopy,
        label: "Add Another Copy",
        title: "One more copy of this card, placed after its others",
      },
    },
    ...(a.quantity > 1
      ? [
          {
            label: "Remove This Copy",
            action: { run: a.removeCopy, label: "Remove This Copy", title: "Just this copy" },
          },
          {
            label: `Remove All ${a.quantity} Copies`,
            action: { run: a.remove, label: `Remove All ${a.quantity} Copies`, danger: true },
          },
        ]
      : [{ label: "Remove From Deck", action: { run: a.remove, label: "Remove From Deck", danger: true } }]),
  ];
}

/** The menu itself: opened at the cursor, closed by Escape, an outside click
 *  or picking something. */
function TileMenu({
  x,
  y,
  items,
  onClose,
}: {
  x: number;
  y: number;
  items: MenuItem[];
  onClose: () => void;
}) {
  const menuRef = useRef<HTMLDivElement>(null);
  const firstRef = useRef<HTMLButtonElement>(null);
  const firstPickable = items.findIndex((item) => !item.sep && !item.action?.disabled);

  useEffect(() => {
    firstRef.current?.focus();
    const el = menuRef.current;
    if (el) {
      const r = el.getBoundingClientRect();
      const nx = Math.max(8, Math.min(x, window.innerWidth - r.width - 8));
      const ny = Math.max(8, Math.min(y, window.innerHeight - r.height - 8));
      el.style.left = `${nx}px`;
      el.style.top = `${ny}px`;
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.stopPropagation();
        onClose();
      }
    }
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [x, y, onClose]);

  return (
    <>
      <div
        className="deck-menu-backdrop"
        onContextMenu={(e) => {
          e.preventDefault();
          onClose();
        }}
        onClick={onClose}
      />
      <div ref={menuRef} className="deck-menu mono" style={{ left: x, top: y }} role="menu">
        {items.map((item, i) =>
          item.sep ? (
            <span key={i} className="deck-menu-sep" />
          ) : (
            <button
              key={i}
              type="button"
              role="menuitem"
              className={`deck-menu-item${item.action?.danger ? " is-danger" : ""}${item.head ? " is-head" : ""}`}
              disabled={item.action?.disabled}
              title={item.action?.title}
              ref={i === firstPickable ? firstRef : undefined}
              onClick={() => {
                item.action?.run();
                onClose();
              }}
            >
              {item.label}
            </button>
          ),
        )}
      </div>
    </>
  );
}
