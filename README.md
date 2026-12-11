# proxy-scaler

https://www.proxy-scaler.com/

Fetch Magic: The Gathering card images from [Scryfall](https://scryfall.com), upscale them locally for home proxy printing, and lay them out into a print-ready PDF — cut guides, bleed, and double-faced cards all handled for you. Raw PNGs are also there if you'd rather upload them to a third-party layout tool like [proxxied](https://proxxied.com) instead — with bleed added and as PNG or JPG, ready for [MakePlayingCards.com](https://www.makeplayingcards.com).

**Join On Discord To Give Feedback!**

<a href="https://discord.gg/bSshvYpKy" rel="nofollow">![Discord](https://img.shields.io/discord/1537518890676912218)</a>

## Quick Start

1. Import a decklist with the format "1 Example Card (set) 123" (on Archidekt and Moxfield, adjust their Export Options to include the set and collector number).
2. Click "Generate upscaled images" and wait till all the tasks are complete.
3. Click the PDF tab, select your Page Size, click "Generate & Download PDF".
**And you're done!**

## Gallery

<table>
  <tr>
    <td valign="top"><img src="https://github.com/user-attachments/assets/27b37586-2be4-4893-81c1-acf362217b2b" alt="Decklist View!" width="100%"></td>
    <td valign="top"><img src="https://github.com/user-attachments/assets/aac89d74-a7c1-4e56-97ee-2e9305052040" alt="Compare Your Generation!" width="100%"></td>
    <td valign="top"><img src="https://github.com/user-attachments/assets/066dae89-1887-4e31-88f9-c57303ada714" alt="Create Your PDF!" width="100%"></td>
  </tr>
</table>

## Card Database & Changing Printings

Click a card's set/collector button in the decklist view to switch it to
any other printing — set, collector number, and (with the right dataset)
language. It opens a grid of card images, one per printing, that you can
filter by one or more languages or sets, sort, and
flip to see a double-faced card's back. Click a printing to see it at full
size in the preview on the left, then "Use This Printing" (or double-click,
or Enter) to pick it. Arrow keys and Esc work too, and a ✓ marks printings
you've already generated. Previewing a printing downloads its full-size
image, so generating it later doesn't download it again. This is powered by a **local card database** imported from
Scryfall's daily bulk data: the sidebar's "Card database" panel offers
**English only (~80 MB)** or **All languages (~400 MB)** downloads, kept
on the generation server (in Remote mode, on the connected machine — each
server keeps its own copy). Once imported, card resolution runs against
the local database first, so most decklist imports and generations make
no live Scryfall API calls at all; only cards newer than your last import
fall back to the live API. Update it from the same panel whenever the
staleness hint suggests it — it nudges once your copy is more than a week
old, since Secret Lair drops and convention exclusives appear far more
often than that, and a card the corpus has never heard of fails quietly in
the printing picker rather than announcing itself. (Upgrading across a card-database format
change shows "Not imported yet" — just import again.) A first launch with
no database offers the download in a dialog; declining leaves the sidebar
panel as the way in, and the same panel can delete the database again.

Card images (the grid's thumbnails and the full-resolution PNGs Generate
downloads) are fetched by the generation server, by default through the
**Proxy Scaler image cache** at `img.proxy-scaler.com`, which keeps Proxy
Scaler from hammering Scryfall's image servers and falls back to Scryfall
directly whenever it's unavailable. To send requests straight to Scryfall
with no third party in between, turn off "Use Proxy Scaler Image Cache"
in App Settings (the gear in the tab bar). Thumbnails are cached on the
generation server either way, so a printing you've looked at once loads
instantly and works offline.

The deck list itself draws in two ways, switched beside **Sort**: **Row**
puts one row per card, carrying its printing button, back, quantity and
per-card Download/Upscale; **Grid** puts every card's art as a thumbnail,
three to a row — the way a sheet prints, which is the quick way to see
what a deck looks like. Each tile keeps the card's printing button, back and
quantity under it; badges on the art show the original's DPI and each goal
DPI at the selected model (a grey badge is a button that downloads or
upscales just that one), the eye opens every version of the card with the
row's own per-image controls, and right-click opens a menu with the rest. It
is the same list in the same order, and the choice is remembered between
launches.

The same card can be in a deck once per printing *and language* — an
Italian and an English Sol Ring of the same set import, generate, and
print as two separate cards.

Importing a decklist matches every line before adding it: pick a card
language next to the Import Cards button (strictly that language — lines
without a version in it are listed as errors and left in the box), or
tick **All Languages** to match best-effort across languages. Non-English
lines work too — `1 Aang der Luftnomade 210` finds the German printing by
its printed name — and non-English cards display their printed name in
the deck list, with the English name in the tooltip.

## Future Features

Planned, in roughly the order they're likely to land:

1. **Better project management** — see how much storage space each
   project is consuming, and clean up the ones you no longer need.

Have an opinion on the order, or something missing? That's what the
[Discord](https://discord.gg/bSshvYpKy) is for.

## Download

[proxy-scaler.com](https://proxy-scaler.com/#download) — download, install, done.
Prebuilt desktop app, server app, and Linux package.
See [Desktop app](#desktop-app) and [Server](#server) below for what each one is and how to use it.
Building from source (Python CLI, or the desktop app yourself) is covered under [Command-line / library use](#command-line--library-use).

### Which build?

The download page has one build per OS-and-GPU combination — the GPU
variant is baked into the filename (`cuda`, `cuda-legacy`, `directml`,
`rocm`). Pick your row here, then grab the desktop app or server app
flavor of it as needed:

| Your OS | Your GPU | Build to download |
|---|---|---|
| Windows | Nvidia RTX (20-series or newer), or GTX 16-series | `cuda` |
| Windows | Nvidia GTX 10-series or older | `cuda-legacy` (do **not** use on RTX 50 cards — it crashes) |
| Windows | AMD or Intel (any DirectX 12 GPU) | `directml` |
| Windows | None — CPU only | `cuda` (runs fine without a GPU) |
| macOS | Apple Silicon (M-series) | the `macos-arm64` `.dmg` — GPU acceleration (Metal) is built in |
| macOS | Intel Mac | not supported |
| Linux | Nvidia, or CPU only | the standard `linux` build |
| Linux | AMD | the `rocm` build |

### Requirements

The installers are self-contained — Python, PyTorch, and the upscaling
models' loader are all bundled. What you need beyond the download:

- **Windows** — you may need the
  [Microsoft Visual C++ Redistributable](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist)
  (x64) if it isn't already installed. Nothing else.
  If Multistage generation ever slows to a crawl with the GPU pinned at
  100% for minutes per card, the Nvidia driver is paging VRAM into system
  RAM: in NVIDIA Control Panel → Manage 3D Settings → *CUDA - Sysmem
  Fallback Policy*, choose **Prefer No Sysmem Fallback**. The app caps its
  own VRAM use to avoid this, so it should be rare.
- **macOS** — Apple Silicon only; nothing to install. GPU acceleration
  needs macOS 12.3+.
- **Linux (desktop app / server app)** — needs WebKitGTK and the tray
  library: `sudo apt install libwebkit2gtk-4.1-0 libgtk-3-0
  libayatana-appindicator3-1`. Requires a distro at least as new as
  Ubuntu 22.04 / Debian 12 (glibc ≥ 2.35). The C++ runtime
  (`libstdc++`) comes from your system rather than the download, so it
  always matches your GPU drivers.
- **Linux (headless .deb)** — no extra packages; same Ubuntu 22.04 /
  Debian 12 floor.
- **GPU acceleration** is optional — CPU-only works out of the box.
  Nvidia just needs its regular [driver](https://www.nvidia.com/en-us/drivers/)
  (no CUDA toolkit); make sure you grabbed the right build for your GPU
  per the [table above](#which-build).
- **Vulkan models** (the second group in the model dropdown) run on any
  GPU through Vulkan, in every build, independent of the torch variant
  you picked. Windows: nothing beyond the GPU driver (`vulkan-1.dll`
  ships with it). macOS: nothing — MoltenVK is bundled. Linux: the
  Vulkan loader and your GPU's ICD, `sudo apt install libvulkan1
  mesa-vulkan-drivers` (the `.deb` depends on `libvulkan1`; Nvidia's
  driver brings its own ICD). Without them the Vulkan models still work,
  on the CPU. On Windows this group is called **GPU-Universal Models**,
  because two of its entries run through DirectX 12 there (see
  [below](#vulkan-models)).

## Desktop app

The primary way to use this day to day — a Tauri + React app with two
generation modes, picked fresh on every launch:

- **Use this device** (Local) — spawns a bundled generation server on your
  own machine, no setup beyond installing the app.
- **Connect to a server** (Remote) — points at a [server app](#server-app-windowsmacos)
  or [headless Linux service](#debianubuntu-package) running elsewhere,
  e.g. a GPU box reached over [Tailscale](https://tailscale.com).

Projects (decklist text, parsed cards, generation settings, PDF layout
settings) live in a local SQLite file on the machine running the client,
independent of which generation server is currently connected — switching
Local/Remote mid-session never touches your project data.

Naming a project is optional and there is nothing to save: paste a
decklist and go, and everything is persisted as you work. Type a name
when you want the project to be findable later — it keeps the images you
have already generated.

**PDF generation** is a full tab of its own: page size presets (A4, A3 and
Letter, each in portrait and landscape — paper grain makes a sheet more
rigid one way than the other, and which way depends on the stock; each
preset also sets the grid that fits it, 3×3 portrait or 4×2 landscape) or
custom dimensions, columns/rows, bleed, spacing, position offset, guide
width/length, and a preferred model/DPI for picking among
already-generated images. It warns you when your grid is bigger than the
page rather than silently printing cards off the edge. It also tells you how many print slots are left
on your last page, and flags any card still missing a generated image —
or, for a double-faced card, missing one of its two faces — before you
print. Guides are switchable per kind and per side: **card guides** (the
marks at each card's own corners) and **page guides** (the lines running
in from the page edge), each independently hideable on front and back
pages. Card guides can be a "+" or a rounded corner that follows the
card's corner, so a corner die or punch lines up with it. **Radius**
sets that corner: *Modern* (2.5 mm) for an ordinary die; *Proper Alpha
Cards* gives Limited Edition Alpha printings Alpha's rounder 4 mm corner
and leaves the rest modern, for anyone who owns an Alpha die; *All Alpha
Cards* gives every card 4 mm; *Custom* gives every card the radius you
type in. It applies to the cut file too, and to fronts and backs alike.

**Back printing** puts something on the reverse of every card so a sheet
can be duplex-printed. See [Backs](#backs).

**Cutting machines.** Set **Electronic cutter** to *Silhouette* on the PDF
tab and every sheet gets registration marks a Cameo or Portrait scans to
align its cuts: a filled square top-left and L-marks in the other corners
(**3-point**), or an L-mark in every corner (**4-point**, for the Cameo 5α
and Pro MK II). The
**Standard** and **Auto Sheet Feeder** buttons set the mark inset to what
each needs (0.394 in and 0.625 in), or drag the slider; **Mark
orientation** is the way you load the sheet into the cutter, independent
of the paper's own orientation. The preview draws the marks and their
keep-out zones and warns when cards sit under one — the default 3×3 grid
does, so drop to fewer rows or columns — and page guides stop short of
those corners so they can't confuse the scanner. On duplex sheets the
marks can be hidden per side (backs are hidden by default). **Download
cut file (SVG)** gives you every card's trim box in the cutter's
orientation, ready to import into Studio (SVG import needs the Designer
Edition). The file carries no marks — Studio scans the ones it draws
itself, and anything in an imported SVG gets cut. In Studio's Page Setup,
turn registration marks on and match them with Type 1 (or just "On" in
4.3+), thickness 0.039 in, length 0.35 in, and the inset you chose here. Bleed of about 0.5 mm suits the cutter better than the 1 mm
default. With Radius on *Proper Alpha Cards* and an Alpha card in the
deck, the sheets no longer share one cut, so the download is a ZIP with
one SVG per sheet, numbered by page.

**Cricut** (and any machine that cuts against the mat rather than
scanning marks): leave **Electronic cutter** on *None*. Design Space
can't read marks printed by another program, so the sheet needs none —
print it as usual, load it square into the corner of the mat's grid, and
import the same **Download cut file (SVG)**, which with no cutter selected
is every card's trim box alone in the page's own frame. Keep the default
1 mm bleed: it covers the small placement error of aligning by hand.

### Backs

A **Backs** tab holds your library of card-back images — drag one in (or
click to pick a file), choose one for the project, and optionally mark one
as the default new projects start with. PNG, JPEG or WebP. The library is
shared across every project on your machine.

The tab warns you when an image works out below about 300 DPI across a
card. Backs aren't upscaled by a project's Generate, but the Backs tab has
its own **Upscale** button and settings (the same ones the Customs tab
has): the result is used for every project that prints with that back,
and the PDF and ZIP tabs' preferred model and DPI apply to it like any
card. Needs a 0.4.0 or newer server.

Turn **Print card backs** on from the PDF tab and every sheet is followed
by its reverse, mirrored so the backs land on the right cards once the
paper turns over. Things worth knowing:

- **Flip edge** must match your printer's own duplex setting (*flip on
  long edge* or *flip on short edge* in the print dialog). If the two
  disagree, every card gets someone else's back. Use the **Back of page
  1** preview to check before spending cardstock — it shows the real
  mirrored layout, including the 180° rotation a horizontal flip needs
  (portrait paper on the short edge, or landscape paper on the long one).
- **Double-faced cards** print as one card with both faces on it, so a
  transform card takes one print slot instead of two. Turn that off and
  each face goes back to being its own card with the back image on its
  reverse.
- **Backs of single-faced cards** can be left *blank* instead of taking
  the back image. That's the mode for printing a deck purely so its
  double-faced cards get their own backs — it needs no back image at all.
  The back pages are still produced (they have to be, or the sheet falls
  out of register), just empty except for the transform cards.
- **Page order** is *duplex* by default (front, back, front, back…),
  which is what duplex printer drivers expect. *All fronts, then all
  backs* is there for hand-feeding a stack through a single-sided printer.
- **Back offsets** nudge only the back pages, for printers whose duplex
  registration drifts a fraction of a millimetre.

A **Tasks** tab shows the generation queue — what's pending, running,
done, or failed — since upscaling a full decklist runs in the background
and takes real time.

**GPU acceleration**: Nvidia (CUDA) and Apple Silicon (MPS) work out of
the box. AMD works too — ROCm on Linux, DirectML on Windows — see
[GPU support](#gpu-support) below for how a build picks up the right one.

Building it yourself: [`desktop/README.md`](desktop/README.md) for the dev
loop, [`docs/releasing.md`](docs/releasing.md) for producing installers.

### Customs

A **Customs** tab holds your library of custom card fronts — an artist's
custom cards, your own designs, anything Scryfall doesn't have. Drag
images in (or click to pick a file), same formats and 50MB limit as
backs, and **Add to project** turns one into a card: it gets a decklist
row and a quantity, sorts and exports alongside the Scryfall printings,
and takes a slot in the PDF like any other card. Dropping images straight
onto the Decklist tab adds them in one step. The library is shared across
every project on your machine, and removing an image removes the cards
that use it.

By default custom images are **not** upscaled: the file you uploaded
prints at its native resolution, and the tab flags anything that works out
below about 300 DPI across a card. The **Custom images** setting on the
Decklist tab changes that for a project:

- **Upscale to target DPI** upscales an upload to each ticked Target DPI
  it doesn't already reach. A 600 DPI upload with 600 and 1200 ticked
  gets a 1200 DPI version only.
- **Upscale 4× (up to 2400 DPI)** keeps the model's own 4× result instead,
  capped at 2400 DPI. It only runs for an upload below a ticked target.

Either way the uploaded file stays printable. An upload too large for your
GPU, or above about 1100 DPI, is skipped with a message on its task, and
prints at its own resolution. Needs a 0.4.0 or newer server.

You can also upscale an image straight from the **Customs** tab, without
it being in any project: the sidebar has its own upscale settings (model,
Target DPI, GPU VRAM, and whether to match the target or keep the full 4×
result), an **Upscale** button for the selected image, and badges showing
every version that exists. Those versions are shared: any project that
prints the image uses them, and the PDF and ZIP tabs' preferred model and
DPI apply to custom images exactly as they do to cards.

With a remote [server](#server), custom art is uploaded the first time
something needs it — Generate, PDF, or ZIP export — with a progress
dialog, and switching servers offers to upload whatever the new one is
missing. The server has to be 0.3.0 or newer.

### MPC Fill art

Community art from [MPC Fill](https://mpcfill.com) — the hundreds of
thousands of pre-made card images MPC Autofill indexes from its uploaders'
Google Drives — can go anywhere your own uploads can:

- **From MPC Fill** on the Customs tab searches cards and tokens and adds
  your pick to the library; on the Backs tab it browses every community
  card back and makes your pick the project's back.
- In a card's change-printing grid, the **MPC Fill** switch picks art for
  one face (Front or Back on a double-faced card). The card keeps its
  printing — its name, its back, its pairing — and only that face prints
  the MPC art; **Use Scryfall art** undoes it. Changing the printing goes
  back to Scryfall art.
- **Art from Scryfall | MPC Fill**, beside the Decklist tab's Import cards
  button, decides where an import's art comes from. On MPC Fill, each
  imported card is still matched to its Scryfall printing, then every face
  is given MPC Fill's top match — chosen, not downloaded, just as a
  Scryfall import downloads nothing. **Download images** fetches them
  (Generate does too), and picking art in a card's printing grid fetches
  that one straight away. Only art in the import's language counts (any
  language with **All Languages** ticked); cards MPC Fill has nothing for
  keep their Scryfall printing, and any pick can be changed from the
  card's printing button. The choice is saved per project.
- **Import the order (.xml)** under the Decklist tab's custom-art box reads
  an order file from MPC Fill's *Download XML* button: every front and
  back is fetched into your libraries, and the order's cards are added
  with their quantities and backs.

Nearly all MPC Fill art is English, so its browser searches every language
by default; its language dropdown (any language, the card's own, or a
specific one) is remembered for every search after.

MPC Fill images are declared as carrying MakePlayingCards' 3.175 mm of
bleed (editable like any upload), and can be upscaled like any custom
image. Everything goes through your generation server — it searches MPC
Fill (results cached for a day) and downloads each image straight from
Google Drive — so the app itself contacts neither, and on a remote server
the image never travels through your machine on its way there. A file
Google Drive is refusing to serve (its daily download limit on popular
files) fails with a message; try again later or pick other art. Needs a
0.5.0 or newer server.

### Decklist formats

Both formats can be mixed in one file.

**Exact printing (preferred when art matters):**

```
1 Abandoned Air Temple (tla) 263
1 Dion, Bahamut's Dominant // Bahamut, Warden of Light (fin) 376
1 Knight Exemplar (plst) DDG-14
20 Plains (mh2) 482
```

**Name only (Arena-style; Scryfall chooses a default printing):**

```
1 Sol Ring
4 Lightning Bolt
```

Skips blank lines, `#` comments, and headers like `Deck` / `Sideboard`.

## Upscale models

| Model | Speed | Notes |
|-------|-------|--------|
| `ultrasharp_v2` (default) | Best quality — slowest | General-purpose DAT model, strong on illustration/artwork; best on GPU (CC-BY-NC-SA-4.0) |
| `ultrasharp_v2_lite` | Balanced | The author's own RealPLKSR companion to UltraSharpV2 — most of the quality at a fraction of the cost (CC-BY-NC-SA-4.0) |
| `illustrationjanai` | Best for illustrations — slowest | Trained on digital art/illustrations rather than photos; best on GPU (CC-BY-NC-SA-4.0) |
| `realesrgan_anime_fast` | Fastest | Compact/lightweight Real-ESRGAN variant tuned for anime; fast enough for CPU-only machines |

All of them are trained on illustrated rather than photographic material — and all are x4-native.

### Vulkan models

A second group in the same dropdown, run by [ncnn](https://github.com/Tencent/ncnn)
under Vulkan instead of PyTorch. They exist for GPUs the torch path can't
use reliably (first case: an RX 7600 XT on Linux, where ROCm corrupted the
display and returned black images while Vulkan on the same machine was
fine), and they work everywhere: Nvidia, AMD, Intel, Apple (via MoltenVK),
in every build. Older-generation architectures than UltraSharpV2 — ncnn
runs convolutional models (ESRGAN, SPAN, Compact), not the DAT
transformers — so expect a small step down on fine detail. Every model's
tile size is picked from the same **GPU VRAM** dropdown (Low / Medium /
High / Max); the torch models also offer **Auto**, which measures free
VRAM per card, and default to it. Vulkan models can't measure VRAM, so
they default to Medium, and a pass that fails at one tier retries at the
next lower one, then on the CPU.

| Model id | Speed | Notes |
|-------|-------|--------|
| `realesrgan_anime_fast_vk` | Fastest | The same compact Real-ESRGAN model as `realesrgan_anime_fast`, from the authors' own ncnn release — a like-for-like way to compare the two runtimes (BSD-3-Clause) |
| `animesharp_vk` | Balanced | AnimeSharp — ESRGAN tuned for anime and line art, strong on text (CC-BY-NC-SA-4.0) |
| `illustrationjanai_esrgan_vk` | Balanced | The ESRGAN sibling of IllustrationJaNai — same author and illustration/digital-art dataset as the DAT model above; the smallest colour shift of any Vulkan model tested (CC-BY-NC-SA-4.0) |
| `ultrasharp_v2_ort` | Best quality — slowest | UltraSharpV2 itself, run by ONNX Runtime instead of PyTorch — see below (CC-BY-NC-SA-4.0) |
| `illustrationjanai_ort` | Best for illustrations — slowest | IllustrationJaNai itself, run by ONNX Runtime — see below (CC-BY-NC-SA-4.0) |

Model files are ncnn `.param`/`.bin` pairs downloaded on first use from
`dl.proxy-scaler.com/models/ncnn/` and verified by SHA-256. Sources,
hashes and the conversion recipe live in [`packaging/ncnn/`](packaging/ncnn/);
licenses and attribution in [`THIRD_PARTY.md`](THIRD_PARTY.md).

**UltraSharpV2 and IllustrationJaNai on any GPU.** The two DAT models
can't run on ncnn (their attention layers need tensor shapes ncnn doesn't
have), so their any-GPU entries run on [ONNX Runtime](https://onnxruntime.ai/)'s
WebGPU provider instead. That talks to the GPU through **Vulkan on Linux**
and **Direct3D 12 on Windows** (not DirectML), and the labels say which:
"UltraSharpV2 (Vulkan)" on Linux, "UltraSharpV2 (DirectX 12)" on Windows,
under a group header of "Vulkan Models" and "GPU-Universal Models"
respectively. They are not in the macOS builds (there is no ONNX Runtime
WebGPU package for macOS, and Macs already run both models on Metal).

They compute the same model as the regular entries at full precision
(fp32; within ~59 dB of PyTorch fp32 on a real card), which makes them
slower than the regular bf16 path on a healthy GPU. Use them when the
regular entries fail on your GPU, not as a default. On an RTX 3080 Ti a
card takes about 16 s at **High**, 23 s at Medium and 24 s at Low,
against about 12 s for the regular UltraSharpV2. High is the fastest
tier because its 416×320 tiles cover a card in 8 passes. The exported
files are fixed-size, one per VRAM tier (Low / Medium / High; peak VRAM
about 2.5 / 4.3 / 8.6 GB, and anything larger runs out of memory on a
12 GB card, so there is no Max), ~53 MB each, downloaded on first use
from `dl.proxy-scaler.com/models/onnx/`; sources and the export recipe
live in [`packaging/onnx/`](packaging/onnx/).

## Target DPI

At standard card size (63×88mm):

| DPI | Pixels | How produced |
|-----|--------|----------------|
| 600 | 1488×2079 | Native x4 + Lanczos resize |
| 800 | 1984×2772 | Native x4 + Lanczos resize |
| 1200 (default) | 2976×4157 | Native x4 + Lanczos resize |

`--all-dpis` writes all three for each face (reuses the same native upscale when possible).

## Double-faced cards

If Scryfall provides per-face `image_uris` (transform, MDFC, etc.), both faces are written:

```
Dion_Bahamuts_Dominant-FIN-376-front-ultrasharp_v2-1200dpi.png
Bahamut_Warden_of_Light-FIN-376-back-ultrasharp_v2-1200dpi.png
```

Split / flip / adventure cards share one front image and produce a single file.

The PDF Export will print out both sides always, there's potential I'll make this configurable in the future.

## Export plugins

Plugins are Python scripts that adjust what the PDF and ZIP exports produce.
The typical use is colour correction for your own printer: lighter or warmer
cards, or removing a colour cast. A plugin can also post-process the finished
PDF, for example to convert it to CMYK for a print shop.

**Where plugins go.** Drop a `.py` file into the `plugins` folder inside the
data directory of the machine that does the generating:

| Setup | Plugins folder |
|---|---|
| Desktop app, Windows | `%APPDATA%\proxy-scaler\plugins\` |
| Desktop app, macOS | `~/Library/Application Support/proxy-scaler/plugins/` |
| Desktop app, Linux | `~/.local/share/proxy-scaler/plugins/` |
| Debian package (service) | `/var/lib/proxy-scaler/plugins/` |
| Source checkout | `data/plugins/` (git-ignored) |

`$PROXY_SCALER_PLUGINS_DIR` points it anywhere else. In Remote mode the
plugins live on the server, not on the client. Plugins load when the server
starts. After you edit one, restart the server or call
`POST /api/plugins/reload`. `GET /api/plugins` lists what is loaded, and
for any plugin that failed to load, the error that stopped it.
`PROXY_SCALER_PLUGINS=off` turns them all off.

**In the app.** The PDF and ZIP tabs each have a **Plugins** section at the
bottom of the sidebar:

- It lists every plugin the server runs, with a switch per plugin for that
  tab. You can, for example, keep a printer colour correction on for the PDF
  but off for a ZIP that goes to a print shop. The switches are app-wide
  rather than per project, and a newly added plugin starts out on.
- Plugins that failed to load are listed with their error.
- **Reload** picks up plugins you added or edited in the folder.
- **Open folder** opens the plugins folder.
- **Add plugin…** picks a `.py` file and copies it into the folder. It is
  offered only when the server runs on this computer: in local mode, or with
  a server app on `127.0.0.1`. The copy is made by the desktop app itself,
  never sent over the network. For a server on another machine, copy the
  file into that server's folder (**Open folder** opens an SSH terminal
  there), then press Reload.

A ZIP exported as PNG re-encodes the adjusted images while a card plugin is
switched on, and the tab says so next to the format choice.

**Writing one.** Define one or both of these functions:

```python
from PIL import ImageEnhance

def process_card(image, ctx):
    """Every card image going into a PDF or ZIP: RGB, already bled."""
    return ImageEnhance.Brightness(image).enhance(1.05)

def process_pdf(data, ctx):
    """The finished PDF, as bytes."""
    return data
```

- `process_card(image, ctx)` receives each card image after Proxy Scaler's
  own processing (rounded corners flattened, resized to the export DPI,
  bleed added) and before it is encoded. The image is RGB, and it is exactly
  what will be printed, bleed included. Return a new image of the **same
  size**, or `None` to leave it unchanged. `ctx` tells you about the image:
  `target` (`"pdf"` or `"zip"`), `side` (`"front"` or `"back"`),
  `is_back_image` (the card-back art), `card_name`, `face_name`, `set_code`,
  `collector_number`, `lang`, `scryfall_id`, `dpi`, `bleed_mm` and
  `source_path`. Each unique image is processed once, however many copies
  get printed.
- `process_pdf(data, ctx)` receives the finished PDF and returns new PDF
  bytes, or `None` to keep it as it is. `ctx` carries `export_dpi`,
  `page_count`, `page_w_mm`, `page_h_mm`, `back_printing` and
  `document_name`.

Optional module attributes: `NAME` (shown in the API instead of the file
name), `DESCRIPTION` (defaults to the first paragraph of the module docstring)
and `PLUGIN_API = 1`. A plugin that declares any other API version is
refused rather than run against the wrong contract. Several plugins run in
file-name order, each receiving the previous one's output, so a numeric
prefix (`10-levels.py`, `20-cmyk.py`) sets the order. Files starting with
`_` are not loaded, so helper modules can sit next to your plugins. Installed
packages can also register plugins under the `proxy_scaler.plugins` entry
point group (source and `pip` installs only; the desktop app ships no
package metadata).

Things to know:

- Plugins never touch the stored images in `output/`. Those are shared
  between all projects, so the corrections only apply to exports.
- When a card plugin is active, a ZIP exported as **PNG** contains the
  corrected images re-encoded as PNG, not the stored files byte for byte.
- The PDF tab's preview shows uncorrected thumbnails.
- If a plugin raises an error, the export stops and reports the plugin's
  name and the error. Nothing silently prints uncorrected.
- In the desktop app, plugins can import only what the app bundles: Pillow
  (including `ImageEnhance`, `ImageOps`, `ImageFilter` and `ImageCms`),
  numpy, and the standard-library modules the app uses itself. Run from
  source to use anything else.
- A plugin is ordinary Python running with the server's permissions. Only
  install scripts you trust. There is deliberately no way to upload one
  through the API, which has no authentication.

Two worked examples, colour correction and a Ghostscript CMYK conversion,
are in [`examples/plugins/`](examples/plugins/).

## Server

Runs the API and the generation worker together as one managed pair. This
is what the desktop app's **Connect to a server** mode talks to.

```bash
proxy-scaler-serve
```

Prints `PROXY_SCALER_READY` on stdout once healthy, then serves until
stopped with Ctrl+C / SIGTERM.

| Flag | Env var | Default | Purpose |
|------|---------|---------|---------|
| `--host` | `PROXY_SCALER_SERVER_HOST` | `127.0.0.1` | Bind address |
| `--bind-all` | — | off | Shorthand for `--host 0.0.0.0` — overrides `--host`/the env var if either is also set |
| `--port` | `PROXY_SCALER_SERVER_PORT` | `13207` | Bind port |
| `--data-dir` | `PROXY_SCALER_DATA_DIR` | OS per-user dir | Database, worker lock, logs |
| `--no-stdin-shutdown` | — | off | Don't treat stdin EOF as "stop" |
| — | `PROXY_SCALER_DB_PATH` | inside data dir | Database file |
| — | `PROXY_SCALER_WORKER_LOCK_PATH` | inside data dir | Worker lock file |
| — | `PROXY_SCALER_DIRECTML_TILED_RESOURCES` | unset | `off` switches torch-directml from its default paged ("tiled resources") GPU memory to plain allocations — a diagnostic for DirectML builds only |

Flags win over env vars where both are set.

The default port, `13207`, is just **M-T-G** spelled out by letter
position (13th, 20th, 7th) — picked to dodge the usual
`8000`/`8080`/`8888`/`9000`/etc collisions with other dev tools or
self-hosted services that might already be running on the same box or
Tailscale tailnet.

**Accepting connections from other machines** means binding beyond
loopback:

```bash
proxy-scaler-serve --host 0.0.0.0
# or, equivalently:
proxy-scaler-serve --bind-all
```

`--bind-all` exists because typing your own hostname instead is a real
trap: on Debian in particular, a machine's own hostname commonly resolves
via `/etc/hosts` to `127.0.1.1`, which is still loopback-only — binding to
it silently stays local-only, with no error to signal that connecting from
another machine (e.g. over Tailscale) was never going to work.

> **There is no authentication.** Anyone who can reach the port can read
> and write projects, and queue generation work on your GPU. Only bind
> beyond `127.0.0.1` on a network you trust — a home LAN, or better, a
> private overlay network like [Tailscale](https://tailscale.com), which
> is what the desktop app's connect screen recommends.

Stdin EOF is treated as a shutdown request, because that's how the
desktop app stops its embedded server cleanly. Service managers hand a
process `/dev/null`, which reads as immediate EOF — that case is
detected and ignored automatically, so systemd and Docker work without
`--no-stdin-shutdown`; the flag is there for anything that slips past
the check.

### Server app (Windows/macOS)

<img src="https://github.com/user-attachments/assets/7438adac-746d-48f1-b2d6-81757ca1ee12" alt="Host Your Generation Server!" height="240">

A small status window that runs the server for other machines to connect
to, and minimises to the tray so it can be left running. Download it from
[proxy-scaler.com](https://proxy-scaler.com/#download),
or build it yourself — see [`docs/releasing.md`](docs/releasing.md), which
covers the per-OS steps (macOS in particular needs `make macos-release`
rather than a bare `cargo tauri build`).

It shows whether the server is up, the address to paste into the client's
**Connect to a server** box, and a live log. **Allow connections from
other devices** is off by default — the server is loopback-only until you
turn it on, because enabling it exposes an unauthenticated API to the
network (the window says so too).

Note it defaults to port 13207, the same port the desktop client's own
local mode uses. Running both on one machine means the second one fails
to bind; give the server app a different port if you want them
side by side.

### Debian/Ubuntu package

```bash
sudo apt install ./proxy-scaler_0.3.0_amd64.deb
```

Installs a self-contained bundle to `/opt/proxy-scaler` (no system Python
needed) and puts `proxy-scaler-serve` on `PATH`. It does **not** start
anything automatically — this is a CLI tool by default, not an always-on
service:

```bash
proxy-scaler-serve --port 13207
```

If you'd rather it ran persistently in the background instead, a
`proxy-scaler` systemd service (running as its own unprivileged user) is
installed but left disabled — opt in explicitly:

```bash
sudo systemctl enable --now proxy-scaler
```

| Path | Purpose |
|------|---------|
| `/etc/default/proxy-scaler` | Host, port, data dir for the systemd service — a conffile, so edits survive upgrades. Not consulted when running `proxy-scaler-serve` directly; use its own flags/env vars for that (see the Server section above) |
| `/var/lib/proxy-scaler` | Database, worker lock, generated images (service mode only) |
| `journalctl -u proxy-scaler` | Logs (service mode only) |

The service, if you enable it, binds `0.0.0.0` by default — re-read the
authentication warning above, and set `PROXY_SCALER_SERVER_HOST=127.0.0.1`
in `/etc/default/proxy-scaler` then `systemctl restart proxy-scaler` if
you'd rather it stayed local. Upgrading the package (`apt install` over
an existing install) restarts the service automatically *only if you'd
already enabled it* — a fresh install never auto-starts anything.

`apt remove` keeps `/var/lib/proxy-scaler`; `apt purge` deletes it along
with every project and generated image.

**Building it** (`make sidecar && make deb`, output in `dist/`) has to
happen on Linux, on the architecture you're targeting — PyInstaller
bundles a platform-specific runtime, so a package for a Linux server
cannot be produced from macOS or Windows. `make release` builds this
package alongside the client and server app in one go; see
[`docs/releasing.md`](docs/releasing.md).

## GPU support

| Vendor | Platform | How | Code changes needed |
|---|---|---|---|
| Nvidia | any | CUDA — the default `pip`/build install already covers this | none |
| Apple | macOS | Metal (MPS) — built in, works out of the box | none |
| AMD | Linux | ROCm — a different torch wheel, not a different code path (ROCm reports through the same CUDA APIs) | build-time only |
| AMD | Windows | DirectML — the only realistic path, since AMD doesn't ship ROCm for Windows | handled in `resolve_device()`/`device_kind()` already |
| any | any | Vulkan (ncnn) — the "Vulkan models" only; in-process, no torch involved, present in every build. `ncnn_backend.py` | none (the `ncnn` package is a plain dependency) |
| any | Linux, Windows | ONNX Runtime WebGPU — only `ultrasharp_v2_ort` / `illustrationjanai_ort`; Vulkan on Linux, Direct3D 12 on Windows; in-process, no torch involved, present in every Linux/Windows build. `onnx_backend.py` | none (`onnxruntime-webgpu` is a plain dependency off macOS) |

Building for AMD needs a variant-specific install, since ROCm/DirectML
replace `torch` with an incompatible build rather than adding to it:

```bash
GPU_VARIANT=rocm make install sidecar       # AMD on Linux
GPU_VARIANT=directml make install sidecar   # AMD on Windows
```

Plain `make install`/`pip install -e .` (no `GPU_VARIANT`) gets you the
default CUDA-capable build, which also runs fine CPU-only on a machine
with no GPU at all — just slower.

If you hit an MPS operator error on Apple Silicon:

```bash
PYTORCH_ENABLE_MPS_FALLBACK=1 proxy-scaler cards.txt --model ultrasharp_v2
```

## Command-line / library use

For scripting, headless batch runs, or hacking on the pipeline directly —
most people want the [desktop app](#desktop-app) instead.

### Install

Python 3.10+.

```bash
git clone https://github.com/dernPerkins/proxy-scaler.git
cd proxy-scaler
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

(`GPU_VARIANT=rocm make install` / `GPU_VARIANT=directml make install` if
you're on AMD — see [GPU support](#gpu-support).)

### CLI

```bash
proxy-scaler cards.example.txt -o output/ --model ultrasharp_v2 --dpi 1200
proxy-scaler cards.txt -o output/ --model ultrasharp_v2 --all-dpis
python -m proxy_scaler cards.txt --model realesrgan_anime_fast --dpi 800
```

| Flag | Default | Meaning |
|------|---------|---------|
| `--model` | `ultrasharp_v2` | Any model from the [Upscale models](#upscale-models) table below |
| `--dpi` | `1200` | `600`, `800`, or `1200` |
| `--all-dpis` | off | Write 600 + 800 + 1200 for each face |
| `-o` / `--output` | `output/` | Upscaled PNGs |
| `--cache-dir` | `imgcache/` | Cached native upscales |
| `--weights-dir` | `weights/` | Model weight files |
| `--skip-existing` | off | Don't overwrite existing output files |
| `--direct-scryfall` | off | Download card images straight from Scryfall instead of through the Proxy Scaler image cache |

Filenames include model + DPI, e.g. `Sol_Ring-C21-263-ultrasharp_v2-1200dpi.png`.

Weights download automatically into `weights/` on first use (via
[Spandrel](https://github.com/chaiNNer-org/spandrel)).
