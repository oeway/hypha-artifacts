# DESIGN.md — AICell Artifacts web UI

Direction for anyone (human or agent) changing `frontend/`. Written against the antislop rule set
(antislop-ui): every visual choice below has a reason; anything not listed here is not a default to
reach for.

## What the product is, and the job of each screen

A working tool for the AICell lab (KTH / SciLifeLab) to reach its research data on KTH storage.
Users are scientists and their AI agents. Nobody is being sold anything.

| Screen | Its one job | The decision the user makes there |
|---|---|---|
| Sign-in | Get a lab member in with their Hypha account | "Sign in" — nothing else competes |
| Files | Find a dataset and look inside it | Which file to open, preview or download |
| Connect an agent (bar on Files) | Hand the data to an AI agent in one copy-paste | Generate → copy → paste |
| Agent access | Fine-grained credential for an agent or script | Which workspaces, which rights, how long |

No marketing sections, no feature grid, no stats, no testimonials: the product is the file browser.

## Palette — 1 neutral base, 1 ink, 1 accent

- Base `--bg #f6f5f1` (warm paper) and surfaces `--surface #ffffff`: long reading of tables and
  previews on a slightly warm base is calmer than pure white.
- Ink `--ink #1c2321`, secondary `--muted #5f6b67`, lines `--line #e2e0d8`.
- Accent `--accent #0f6e63` (deep teal) — used ONLY for the primary action on a screen and the
  current-location marker. Teal reads "lab / life science" and is not the generic AI blue-purple.
- Danger `--danger #a33a2b` for errors only. No gradients, no glow, no glass.

## Type

System UI stack: zero font download (page CSP allows only our origin), native rendering, and the
data is the content. Monospace (`ui-monospace`) is used only where the content IS code or an
identifier: paths, tokens, the agent instructions. Numerals tabular in tables.

## Shape and depth

Radii: 6 px for controls, 10 px for panels. One elevation only: the file viewer drawer (it sits
above the page); everything else is flat with 1 px lines.

## Motion

MOTION dial 1: hover/press states and the viewer drawer slide-in (orients the user: the page is
still behind it). No loops; the only spinner marks real waiting (sign-in approval, loading).

## States

Every empty/loading/error state names the cause and the next action
("No artifacts here yet — upload with the API (see /SKILL.md)", "Session expired — sign in again").
