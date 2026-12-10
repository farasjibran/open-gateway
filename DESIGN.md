# DESIGN.md

Direction for the operator console. Written before the UI, and the reason for every
choice is one line (R-31).

Reading this as: **internal ops console for a gateway operator**, in an
**IBM Plex technical-ledger** visual language, dial **ENERGY 1 / RHYTHM 2 / MOTION 1**.

## Why this direction

The audience is one or two operators watching a credential pool. They are not being
sold anything: they are answering "which account is nearly out of quota?" and "what
failed at 03:12?". A marketing register would be actively harmful, so the design is a
ledger, not a landing page.

## Palette (2 core colours + 1 accent)

| Token | Light | Dark | Role | Reason |
|---|---|---|---|---|
| `paper` | `#F6F4EF` | `#14161A` | Page background | Warm off-white reads as paper, so dense tables feel like a ledger rather than a dashboard template |
| `panel` | `#FFFFFF` | `#1B1F24` | Cards, table body | One step of elevation only, no stacking of shadows |
| `ink` | `#171614` | `#E8E6E1` | Body text | Near-black, not pure black, to keep contrast high without harshness |
| `muted` | `#5B5751` | `#A5A19A` | Secondary text, axis labels | Deliberately still above 4.5:1, because secondary text is the most abused contrast case |
| `line` | `#E2DED5` | `#2C3238` | Rules and borders | The lane motif is made of rules, so the rule colour is a real design element, not chrome |
| `accent` | `#B45309` | `#E8A33D` | Primary action, focus ring, active lane marker | One accent, used sparingly. Amber is the colour of a warning lamp on real equipment, which is what a quota pool is |

Signal colours are **status indicators, not part of the palette**: `ok #15803D`,
`warn #B45309`, `fail #B91C1C` (dark: `#4ADE80`, `#FBBF24`, `#F87171`). They only ever
appear as a dot, a badge, or a meter fill on a value that is genuinely good, near a
limit, or broken.

## Typography

- **IBM Plex Sans** for interface text. Chosen because it is an engineering-documentation
  face: slightly condensed, unromantic, and it holds up at 13px in a table.
- **IBM Plex Mono** for every number, fingerprint, token label, duration and model id.
  The operator scans columns of figures; proportional digits make that measurably harder.
  Numerals are rendered with `font-variant-numeric: tabular-nums`.
- Inter, Geist and Space Grotesk were rejected as the model-default choices with no
  relationship to this product's character.

## Identity motif

**The lane.** A 1px rule with a 6px square marker at its left end. It marks a lane the
way a patch bay or a mixing desk marks a channel:

- section headers on every page
- the active navigation item
- the account rows: each account is a lane in the pool
- the token timeline chart, where lanes are literal

Swapping the wordmark for another product's would still leave a recognisable
account-pool console, which is the test in R-20.

## Layout

Two-column where content demands it (list plus detail/form), single column for the
analysis shell. Tables use rules, not zebra striping: `paper` rows with `line`
separators, and the header sticky so column meaning survives a long scroll.

## Dials

| Dial | Value | What it means here |
|---|---|---|
| ENERGY | 1 | Calm: no glow, no gradient, no decoration competing with the numbers |
| RHYTHM | 2 | Consistent tables, but the analysis page deliberately breaks into full-width charts, and the call-history page is a single tall table |
| MOTION | 1 | Hover and focus transitions only. No entrance animation, no chart animation |

## Accessibility commitments

- Every text/background pair is verified at 4.5:1 (normal) or 3:1 (large) in **both** themes.
- Charts are server-rendered SVG with a `<title>` and the underlying numbers in a
  `<details>` table, so no chart depends on colour alone.
- Focus is always visible and never removed; the focus ring is the accent colour.
- Theme toggle writes `data-theme` on `<html>`, persisted in `localStorage`, and both
  themes are verified.
