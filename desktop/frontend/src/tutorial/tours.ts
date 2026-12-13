// The first-view walkthroughs: one base tour per screen, plus follow-up
// tours for pieces that only exist once the user has made something (card
// rows, a selected custom/back, a rendered PDF preview). A base tour
// covers only what is always on screen; each follow-up auto-shows the
// first time its piece actually appears (see useTourWhenPresent in
// tutorialStore.ts), so nobody gets walked past controls that aren't
// there yet.
//
// Targets are `data-tour="…"` attributes on the real elements. A step
// whose target isn't in the DOM when the tour starts is dropped (a
// Vulkan-only control, a cutter button on an older server); a step with
// no target shows as a centered card.

import { altLabel, shortcutLabel, ZOOM_KEYS_LABEL } from "../shortcuts";

// Shortcuts in the copy are written as the user's OS writes them
// (shortcuts.ts): ⌘K on a Mac, Ctrl+K elsewhere.
const mod = shortcutLabel;

export type Placement = "top" | "bottom" | "left" | "right";

export interface TourStep {
  target?: string;
  title: string;
  body: string;
  placement?: Placement;
}

export interface Tour {
  steps: TourStep[];
  /** Follow-up tours replayed straight after this one from the ? button,
   *  whenever their piece is on screen at the time. */
  followUps?: TourId[];
}

export type TourId =
  | "connect"
  | "decklist"
  | "decklist-cards"
  | "decklist-picker"
  | "mpc-picker"
  | "customs"
  | "customs-card"
  | "mpc"
  | "backs"
  | "backs-back"
  | "pdf"
  | "pdf-preview"
  | "export"
  | "tasks";

// The deck walk's Prev / Next, explained in both pickers' tours.
const WALK_STEP: TourStep = {
  target: "picker-walk",
  title: "Go through your deck",
  body: `Prev and Next (or ${altLabel("←")} and ${altLabel("→")}) move to the deck's other cards, in the Decklist's order, so you can choose art for each in turn. Nothing downloads until you Confirm, which downloads every card you looked at, both faces of a double-faced card included. Closing any other way asks whether to keep your choices.`,
  placement: "bottom",
};

export const TOURS: Record<TourId, Tour> = {
  connect: {
    steps: [
      {
        title: "Welcome to Proxy Scaler!",
        body: "Quick tour, promise. First choice: where the upscaling runs. For almost everyone the answer is this computer.",
      },
      {
        target: "gate-local",
        title: "Use this device: pick this one",
        body: "Everything runs on this computer, all in one. No server and no setup. If you're not sure, this is the right choice.",
        placement: "bottom",
      },
      {
        target: "gate-remote",
        title: "Connect to a server: optional",
        body: "Only for special setups, like running the upscaler on a gaming PC and using this app from a laptop. You don't need it to use the app, and you can switch later from the Decklist sidebar.",
        placement: "bottom",
      },
      {
        target: "tutorial-button",
        title: "Need a refresher?",
        body: "Every screen has one of these. Click it any time to replay that screen's tour.",
        placement: "left",
      },
    ],
  },

  decklist: {
    followUps: ["decklist-cards", "decklist-picker"],
    steps: [
      {
        target: "add-cards",
        title: "This is the Decklist tab",
        body: `Let's take a quick look around, starting here: type a card's name and press Enter to add it, or ${mod("Enter")} to choose its printing. Switch to List to paste a whole decklist, one card per line, like "1 Sol Ring (c21) 263". ${mod("K")} opens a palette with every way to add cards.`,
        placement: "bottom",
      },
      {
        target: "custom-drop",
        title: "Or use your own art",
        body: "Drop image files here or anywhere on this page and each one becomes a card. An MPC Fill order's .xml can be dropped too.",
        placement: "right",
      },
      {
        target: "tabs",
        title: "The tabs, left to right",
        body: `Roughly the workflow: build the deck, add your own art or backs, then turn it into a PDF or a ZIP. Tasks shows what's running. ${mod("1")} to ${mod("7")} jump straight to a tab, and ${mod("N")} starts a new project.`,
        placement: "bottom",
      },
      {
        target: "project-bar",
        title: "Projects",
        body: "Each deck is a project. Give it a name to save it, and switch between projects here. You don't have to name it to get started.",
        placement: "bottom",
      },
      {
        target: "server-switcher",
        title: "Generation Server",
        body: "Shows where upscaling runs. Local (this computer) is the default and all you need.",
        placement: "right",
      },
      {
        target: "model-select",
        title: "Upscale Model",
        body: "We've pre-picked the recommended model for your GPU, so start with that. If results look off (odd textures, weird faces, crashes), try another one. The Vulkan models work on almost any graphics card. Generate a single card first and compare until you find one you like.",
        placement: "right",
      },
      {
        target: "dpi-targets",
        title: "Target DPI",
        body: "1200 is the default because every model already upscales 4×. Lower DPIs come from simply downscaling that result, and give you smaller files. Tick more than one to make several versions.",
        placement: "right",
      },
      {
        target: "vram-select",
        title: "GPU VRAM",
        body: "Match this to your graphics card's memory, or leave it on Auto if you have that option. If you get crashes or it slows to a crawl, go one tier lower.",
        placement: "right",
      },
      {
        target: "custom-upscale-select",
        title: "Custom Images",
        body: "Your own uploaded images print as they are unless you change this. \"Upscale to target DPI\" brings a low-resolution upload up to the DPI you ticked above. \"Upscale 4×\" keeps the model's full result, up to 2400 DPI. Uploads that are already sharp enough are left alone either way.",
        placement: "right",
      },
      {
        target: "tutorial-button",
        title: "That's it for now!",
        body: "Once you import some cards, we'll show you around the card list. You can replay any tour with this button.",
        placement: "bottom",
      },
    ],
  },

  "decklist-cards": {
    steps: [
      {
        target: "deck-actions",
        title: "Your cards are in!",
        body: "\"Upscale Originals\" upscales every card's Scryfall art at once; its ▾ also offers Upscale Customs, Upscale MPC Fill and Upscale Everything. Download images just grabs the regular-resolution originals if you don't need upscaling. Sort changes the order here and in your PDF.",
        placement: "bottom",
      },
      {
        target: "card-row",
        title: "One row per card",
        body: "Each card has its own controls, so you can try things one card at a time.",
        placement: "bottom",
      },
      {
        target: "deck-view-mode",
        title: "You'll see them in a Grid now!",
        body: "There's an older view from the original design where the cards are listed in Rows. This was meant solely for the purpose of reviewing the upscaling models and making comparisons at a glance. With the recent improvements to the overall experience, your typical Grid layout is being provided and effectively acts as a \"Page Preview\". Here you can drag cards around for custom ordering. Clicking a DPI Badge will perform the download or upscale. Clicking a Card brings up the Art Picker. Right Click a Card for all the options available. Explore! Feedback is appreciated so by all means, join the Discord, message the admin directly, I'll respond ❤️",
        placement: "bottom",
      },
      {
        target: "printing-picker",
        title: "Pick the printing",
        body: "Click the set to open the printing picker: every printing of this card as images, to choose a different art or version.",
        placement: "bottom",
      },
      {
        target: "card-back",
        title: "This card's back",
        body: "Every card prints with the universal back from the Backs tab unless you say otherwise. Click the little card to give this one its own back, leave it blank, or upload a new back for it. A double-faced card shows a lock here while its transform side is printing on its back.",
        placement: "bottom",
      },
      {
        target: "card-qty",
        title: "Quantity",
        body: "How many copies of this card go into your PDF or ZIP.",
        placement: "bottom",
      },
      {
        target: "card-buttons",
        title: "Per-card actions",
        body: "Hover an icon for its name. The eye shows the finished images (once there are some) so you can compare them with the original or regenerate. Download fetches just this card's full-size image, without upscaling. The sparkles upscale just this card, its custom or MPC art included, a quick way to test a model. The bin takes the card out of the deck.",
        placement: "left",
      },
      {
        target: "card-variants",
        title: "Versions",
        body: "Every model and DPI you've generated for this card shows up here with its status. Keep what you like. The Print tab picks which version to print.",
        placement: "bottom",
      },
      {
        target: "grid-zoom",
        title: "You can adjust the zoom of the Grid",
        body: `Pinch or use ${ZOOM_KEYS_LABEL} to adjust the size of the Cards in the grid. M and under will hide the buttons underneath the cards. You can hover over the Zoom to expand options where you can interact with the slider instead, it'll snap to where you fling it! For the "Actual" zoom it will attempt to be auto detected if the size of your screen and resolution data are available to the app to show a true sized card. If it's incorrect use the Calibrate tool.`,
        placement: "top",
      },
      {
        target: "panel-buttons",
        title: "You can expand the card view",
        body: `In the case where you don't need to look at the options on the left Sidebar or you don't need the import options, you may hide them! Use these buttons or the shortcuts ${mod("B")} for the Sidebar, ${mod("I")} for the "Add Cards"`,
        placement: "bottom",
      },
    ],
  },

  // The printing picker (PrintingPicker.tsx), the first time it opens.
  "decklist-picker": {
    steps: [
      {
        target: "picker-grid",
        title: "Pick a printing",
        body: "Every printing of this card, newest first. Click one to choose it and see it full size on the left, or double-click to choose it and close. A double-faced card's Front and Back are chosen separately: the back follows the front's printing until you give it one of its own.",
        placement: "left",
      },
      {
        target: "picker-filters",
        title: "Narrow it down",
        body: "Filter by set and by language. By default you see what Scryfall would list for your project's language. Show Digital allows you to see Arena only versions.",
        placement: "bottom",
      },
      {
        target: "picker-preview-details",
        title: "Check it, then confirm",
        body: "The chosen printing's details and every version you've already generated, by resolution and model. Use This Printing chooses it and closes.",
        placement: "right",
      },
      WALK_STEP,
    ],
  },

  // The MPC Fill art picker (MpcArtBrowser), the first time it shows art:
  // in the deck walk, and from the MPC Fill and Backs tabs. The face and
  // walk steps are the deck walk's alone.
  "mpc-picker": {
    steps: [
      {
        target: "mpc-picker-grid",
        title: "MPC Fill art",
        body: "Community art for this card from the MPC Fill Catalog. Click one to see it full size on the left, or double-click to use it straight away.",
        placement: "left",
      },
      {
        target: "mpc-picker-filters",
        title: "Search and filter",
        body: "Search another name, or narrow it down by card type, language, minimum DPI and uploader. Fuzzy finds near misses; NSFW includes art tagged as such. The language you pick is remembered.",
        placement: "bottom",
      },
      {
        target: "picker-face",
        title: "Front and back",
        body: "Each face of a double-faced card takes its own art or printing, on either tab. Switch faces here.",
        placement: "bottom",
      },
      {
        target: "mpc-picker-preview",
        title: "Check it, then use it",
        body: "Who uploaded it, its DPI, file size and tags. This is Google's preview copy; the full file downloads only once you use it.",
        placement: "right",
      },
      WALK_STEP,
    ],
  },

  customs: {
    followUps: ["customs-card"],
    steps: [
      {
        title: "Custom cards",
        body: "Your own art as card fronts: alters, tokens, playtest cards, anything. The library is shared across all your projects.",
      },
      {
        target: "custom-dropzone",
        title: "Add images",
        body: "Drop PNG, JPEG or WebP files here or anywhere on the page, or click to browse. Each image becomes a card named after its file.",
        placement: "right",
      },
      {
        target: "tutorial-button",
        title: "Next step: select a card",
        body: "Once you've added an image, click it to see its settings. We'll walk you through them then.",
        placement: "bottom",
      },
    ],
  },

  mpc: {
    followUps: ["customs-card"],
    steps: [
      {
        title: "MPC Fill",
        body: "Community art you've downloaded from MPC Fill, kept apart from your own uploads. Like Customs, the library is shared across all your projects.",
      },
      {
        target: "mpc-search",
        title: "Search MPC Fill",
        body: "Find art by card name and add it here. Use if you'd like to search all of MPC Fill then add to your project.",
        placement: "right",
      },
      {
        target: "tutorial-button",
        title: "Next step: select some art",
        body: "Click a tile to see its settings. Add to Project puts the art on its card in the current deck.",
        placement: "bottom",
      },
    ],
  },

  "customs-card": {
    steps: [
      {
        target: "custom-tile",
        title: "Your custom card",
        body: "The highlighted tile is the selected card, and its settings are in the sidebar. Click any other tile to switch.",
        placement: "right",
      },
      {
        target: "custom-add",
        title: "Add to Project",
        body: "Puts this card into the current deck so it prints with everything else. MPC Fill art goes onto its own card, as if picked in the change-printing picker.",
        placement: "bottom",
      },
      {
        target: "custom-zoom",
        title: "Check the trim",
        body: "Opens the full image with the cut line drawn on it, so you can see exactly what ends up on the card.",
        placement: "right",
      },
      {
        target: "custom-settings",
        title: "Card settings",
        body: "Rename it, and tick \"already includes bleed\" if the file has a print border (MPC Fill downloads usually do). That way it isn't padded twice.",
        placement: "right",
      },
      {
        target: "library-upscale",
        title: "Upscale it here",
        body: "Upscales this image with the settings at the top of the sidebar, whether or not it's in a project. The badges show every version that exists. Images already sharper than the ticked DPI are left alone.",
        placement: "right",
      },
    ],
  },

  backs: {
    followUps: ["backs-back"],
    steps: [
      {
        title: "Card backs",
        body: "Art for the back of your cards, if you're printing double-sided. Totally optional: skip it for front-only prints.",
      },
      {
        target: "back-dropzone",
        title: "Add a back",
        body: "Drop an image here or anywhere on the page, click to browse, or search MPC Fill for community backs. Your backs are shared across every project.",
        placement: "right",
      },
      {
        target: "tutorial-button",
        title: "Next step: pick a back",
        body: "Click a back to use it for this project, and we'll show you its settings. Turn on back printing from the Print tab.",
        placement: "bottom",
      },
    ],
  },

  "backs-back": {
    steps: [
      {
        target: "back-tile",
        title: "This project's back",
        body: "The highlighted back is the one this project prints with. Click another to switch.",
        placement: "right",
      },
      {
        target: "back-zoom",
        title: "Check the trim",
        body: "Opens the full image with the cut line drawn on it, so you can see exactly what ends up on the back. Looking doesn't switch this project's back.",
        placement: "right",
      },
      {
        target: "back-bleed",
        title: "Already has bleed?",
        body: "Tick this if the image already has a print border (MakePlayingCards backs do). That way it's trimmed to fit instead of padded twice.",
        placement: "right",
      },
      {
        target: "back-default",
        title: "Default for new projects",
        body: "Makes new projects start with this back. Existing projects keep their own.",
        placement: "right",
      },
      {
        target: "library-upscale",
        title: "Upscale it here",
        body: "Upscales this back with the settings at the top of the sidebar. Every project that prints with it uses the result, and the badges show every version that exists.",
        placement: "right",
      },
    ],
  },

  pdf: {
    followUps: ["pdf-preview"],
    steps: [
      {
        target: "pdf-presets",
        title: "Presets",
        body: "Use the gear to save your usual layout, offsets and back printing as a preset, then pick it here next time. Your first preset becomes the starting point for new projects, and Default puts the built-in settings back.",
        placement: "right",
      },
      {
        target: "pdf-source",
        title: "Source images",
        body: "Chooses which of your generated versions go into the PDF. This never generates anything new, it only picks among what you already have.",
        placement: "right",
      },
      {
        target: "pdf-layout",
        title: "Layout",
        body: "Paper size, cards per page, spacing and bleed. The default 3×3 on A4 or 4×2 on Letter is what most people want.",
        placement: "right",
      },
      {
        target: "pdf-decklist",
        title: "Card order",
        body: "Sets the order cards appear across the pages.",
        placement: "right",
      },
      {
        target: "pdf-guides",
        title: "Cutting guides",
        body: "Card Guides are the corner cutting marks. Page Guides are the lines leading from the edge of the grid to the edge of the paper. Both are very helpful for lining up on manual cutters. Important to note: the lines sit just outside the edge of the cards, so no guide print ever lands on a card.",
        placement: "left",
      },
      {
        target: "pdf-backs",
        title: "Back printing",
        body: "Adds a back page behind every sheet for double-sided printing, using the back from the Backs tab.",
        placement: "left",
      },
      {
        target: "pdf-cutter",
        title: "Electronic cutter",
        body: "Only if you own a cutting machine like a Silhouette: this adds the registration marks it scans. Otherwise leave it off.",
        placement: "left",
      },
      {
        target: "pdf-download",
        title: "Make the PDF",
        body: "Builds and saves the PDF. Its ▾ makes the same pages as JPG or PNG images instead, saved into a folder or a ZIP. Once your cards are generated, a preview of page 1 appears above, and we'll point out what to check there.",
        placement: "top",
      },
    ],
  },

  "pdf-preview": {
    steps: [
      {
        target: "pdf-summary",
        title: "Your print run",
        body: "How many cards and sheets you're printing. Anything missing a generated image is listed here, so nothing drops out without you knowing.",
        placement: "bottom",
      },
      {
        target: "pdf-preview-side",
        title: "Front and back",
        body: "With back printing on, flip between the two sides to make sure the backs line up.",
        placement: "bottom",
      },
      {
        target: "pdf-page-preview",
        title: "Page preview",
        body: "Exactly what page 1 will look like. Tweak the layout on the left and it updates, so check it here before you use any paper.",
        placement: "top",
      },
      {
        target: "pdf-cut-file",
        title: "Cut file",
        body: "An SVG outline of every card for cutting machines. You can ignore it if you cut by hand.",
        placement: "top",
      },
    ],
  },

  export: {
    steps: [
      {
        target: "export-presets",
        title: "Presets",
        body: "Use the gear to save your usual format and bleed as a preset. These are separate from the Print tab's presets, and your first one becomes the starting point for new projects.",
        placement: "right",
      },
      {
        target: "export-source",
        title: "Source images",
        body: "Chooses which of your generated versions to export. These are the same settings the Print tab uses.",
        placement: "right",
      },
      {
        target: "export-backs",
        title: "Back export",
        body: "The same back rules as the Print tab, kept separately for the ZIP: what single-faced cards get on their back, and whether a double-faced card is one front/back pair or two cards. Each card's own back from the Decklist tab is honoured either way.",
        placement: "right",
      },
      {
        target: "export-output",
        title: "Output",
        body: "Image format and bleed. JPG keeps files small for uploading to vendors. Most print shops want bleed included.",
        placement: "right",
      },
      {
        target: "export-buttons",
        title: "Export",
        body: "Export Unique Images packs one file per unique art, while Export Full Deck (TCGPlaytest) packs every card's front and back ready to upload (that one needs a back for every card — the one from the Backs tab, a card's own, or blank).",
        placement: "top",
      },
    ],
  },

  tasks: {
    steps: [
      {
        title: "Tasks",
        body: "Every download and upscale waits in a queue here. Useful when you want to see what's happening.",
      },
      {
        target: "tasks-summary",
        title: "Queue at a glance",
        body: "Shows whether the worker is running and how many tasks are pending, running, done or failed. Cancel All clears whatever hasn't started. Retry All re-runs failures.",
        placement: "bottom",
      },
      {
        target: "tasks-table",
        title: "Each task",
        body: "One row per image being made. If something failed, the error is shown here. Retrying it, or trying a different model, usually fixes it.",
        placement: "top",
      },
    ],
  },
};

/** Which base tour the ? button replays on each route. */
export const ROUTE_TOURS: Record<string, TourId> = {
  "/decklist": "decklist",
  "/customs": "customs",
  "/mpc": "mpc",
  "/backs": "backs",
  "/pdf": "pdf",
  "/export": "export",
  "/tasks": "tasks",
};
