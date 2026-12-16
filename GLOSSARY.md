# Glossary

The words this project uses for cards, their sides and their backs. Terms for projects and the generation server are in `ARCHITECTURE.md` ("The core split").

## Cards

**Project Card**
One row of a project's deck: a front identity plus a quantity. The identity is either a Printing or a Custom Image. Everything about a card's art and back belongs to the Project Card, not to a Copy.
_Avoid:_ deck entry (that is the wire shape), line.

**Printing**
One exact Scryfall card: a `scryfall_id`, which implies set, collector number and language. Tokens and emblems are Printings like any other.

**Copy**
One printed instance of a Project Card. A card with quantity 4 has four Copies. Copies differ only in where they sit in the print order (ADR 0009).

**Custom Image**
A user-supplied or MPC Fill image stored in the library and identified by content hash. It can be a card's whole front, or the image for one side.

**Manual Order**
The print order the user arranges by dragging Copies in the Grid view, stored as one placement per Copy (ADR 0009). It starts as the order the cards were added in. It is the Sort control's "Manual" option and has no direction.
_Avoid:_ custom order, custom sort (the old name; "Custom" now only means Custom Image).

**Selection**
The Copies picked out in the Grid view for a bulk action (ADR 0014). A Selection holds Copies, not Project Cards, and a transform-side tile counts as its matched front. It is never saved.

**Select Mode**
The Grid view state in which the Bulk Actions Menu and the Page labels' checkboxes show. Any selecting gesture turns it on; Escape leaves it and clears the Selection. It does not change what a plain click does.

**Bulk Actions Menu**
The dock of icons at the bottom of the Grid view while Select Mode is on, holding the five actions that run over the Selection. App Settings can hide it; the same actions stay on a selected tile's right-click menu.

**Main Type**
The one card type the Type sort files a card under, read from the front Face's type line: the first of Token, Land, Creature, Planeswalker, Battle, Artifact, Enchantment, Instant, Sorcery that the line has. An Artifact Creature's Main Type is Creature; a Token Creature's is Token, and so is an Emblem's.

## Sides

**Face**
A side that a Printing really has. A single-faced Printing has one; a transform or modal double-faced Printing has two, face 0 and face 1.

**Transform Side**
Face 1 of a double-faced Printing. It prints on the Reverse when pairing is on, and as a card of its own when it is off.
_Avoid:_ back face (confusable with Back Image and Back Card).

**Face Art**
A replacement image for a Face the card's own Printing has: another Printing of the same card, MPC Fill art, or a Custom Image. The card keeps its identity; only that face's pixels change (ADR 0006).

**Reverse**
The physical back of a printed Copy, whatever ends up on it. Resolved in this order: Back Card, Transform Side, blank, Back Image, Selected Back. A Back Card or Transform Side printing as a card of its own is not on a Reverse, and claims none.

## Backs

**Back Image**
A reusable card back in the app-wide Back Library, identified by content hash. It has no card identity.

**Selected Back**
The Back Image a project uses for every Reverse that nothing else claims. Shown as "Universal" under Backs in the art picker.

**Back Card**
A single face of a different card, chosen to print on a Project Card's Reverse: a Printing (often a token), MPC Fill art, or a Custom Image. It keeps its own identity and name in downloads, upscaling and reports, but it is not a card in the deck: it adds nothing to counts and is not linked to any other row (ADR 0011). It follows the Transform Side's pairing setting: with back printing on and pairing off it prints as a card of its own after its front, and both take the project's back (ADR 0012).
_Avoid:_ second front, paired card, back face.

## Relationships

- A Project Card has one front identity and at most one Back Card.
- Face Art changes what a real Face looks like. A Back Card puts a different card on the Reverse. A Back Image puts a card back there.
- A Back Card on a double-faced Project Card replaces its Transform Side in print until reset.
- A Back Card is a user-defined Transform Side for print layout: one setting decides whether either rides on the Reverse or prints as its own card. With back printing off, only a real Transform Side still prints.

## Models & Settings

**Imported Model**
A user-supplied PyTorch upscale model stored on the generation server and listed under `Imported Models` in model pickers when Power User Mode is on.
_Avoid:_ custom model (`"Custom"` stays reserved for Custom Image).

**Power User Mode**
An App Setting, off by default, that unlocks Imported Models and customizable Target DPIs after warning that those options are untested.
