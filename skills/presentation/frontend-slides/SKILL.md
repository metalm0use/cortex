---
schema_version: 1
tags:
  - "presentation"
  - "slides"
  - "html"
topics:
  - "HTML slide decks"
  - "web presentations"
  - "slide styles"
  - "offline slides"
status: seed
created: 2026-06-05
updated: 2026-12-26
sources:
  - "https://github.com/zarazhangrui/frontend-slides"
  - "https://github.com/zarazhangrui/beautiful-html-templates"
  - "user requirement 2026-06-05: vendor all templates for offline enterprise Codex and Claude"
  - "user decision 2026-12-26: slim it, keeping what the decks use"
source_count: 4
aliases:
  - "frontend-slides"
  - "html slides"
  - "web deck"
  - "presentation"
  - "slide deck"
  - "agentic ai intro"
skill_id: presentation/frontend-slides
summary: "Create polished offline-capable HTML slide decks from a brief, existing content, or PowerPoint source using vendored style presets, fonts and a slide runtime."
model_role: thinking
depends_on:
  - meta/contributing
related:
  - writing/humanizer
  - meta/deployment
---

# Frontend Slides

<!-- learned: 2026-06 | project: cortex-frontend-slides | model: thinking-model -->

Use this skill when creating, converting, or improving an HTML
presentation, especially for first-run onboarding decks, agentic AI
introductions, roadmap stretch decks, or any request for a polished web
slide deck.

## Core Rule

Build a self-contained HTML deck that works offline. Use the vendored
Frontend Slides workflow, runtime and fonts in this skill; do not depend
on GitHub, CDNs or network fetches at runtime unless the user explicitly
asks for live assets.

## Workflow

1. Detect the mode: new presentation, PowerPoint conversion, or
   improvement to an existing HTML deck.
2. Ask whether the deck is speaker-led or reading-first. Use lower
   density for talks and higher but still readable density for async
   reports.
3. Read the upstream operating skill at
   `skills/presentation/frontend-slides/vendor/frontend-slides/SKILL.md`
   before building the first deck in a session. Its bold template pack is
   not vendored here: skip those steps, and use a preset or a custom design
   where it asks for a bold template.
4. If the user has not chosen a style, generate three compact visual
   previews from
   `skills/presentation/frontend-slides/vendor/frontend-slides/STYLE_PRESETS.md`
   or your own design, and let the user pick one before building the full
   deck.
5. Start from
   `skills/presentation/frontend-slides/vendor/frontend-slides/html-template.md`
   and the shared runtime at
   `skills/presentation/frontend-slides/vendor/frontend-slides/bold-template-pack/deck-stage.js`.
   Author slides as direct children of `<deck-stage>` at 1920x1080, and let
   the runtime own scaling, navigation, tap zones, slide labels, and print
   behavior.
6. Build the final HTML deck as a local artifact with inline or local
   CSS/JS and local assets. Prefer vendored fonts from
   `skills/presentation/frontend-slides/assets/fonts/google-fonts.css`
   before remote font links. Prefer local references to vendored runtime
   assets; inline them only when the deck must be a single portable file.
   Preserve license notices when copying upstream material.
7. Verify by opening or screenshotting the deck at a desktop 16:9
   viewport and at least one narrower viewport. Fix overflow, overlap,
   clipped text, hidden slides, broken assets, and unreadable type.

## Offline Payload

- `vendor/frontend-slides/`: upstream skill, fixed viewport CSS, style
  presets, HTML template, animation patterns, scripts, and the
  `deck-stage.js` runtime.
- `assets/fonts/`: WOFF2 files and local `@font-face` CSS for 11 families:
  those of the decks in `docs/`, and those of the presets Bold Signal,
  Electric Studio, Notebook Tabs, Terminal Green and Paper & Ink. The other
  presets name fonts that are not here: add the family or choose a vendored
  one.

To add a font, put its family in `assets/fonts/google-fonts.json` and run
this with network access:

```bash
python skills/presentation/frontend-slides/scripts/vendor_google_fonts.py
```

Check that every font a deck names is vendored (without a path: the decks in
`docs/`):

```bash
python skills/presentation/frontend-slides/scripts/vendor_google_fonts.py --check-decks deck.html
```

<!-- learned: 2026-12 | project: cortex-harness | model: thinking-model -->

The template libraries (72 MB, mostly screenshots and Chinese fonts) were
removed in December 2026. If a deck needs one, take it from the sources above
or from Git history before that date.

## PowerPoint Conversion

For `.pptx` conversion, use the vendored extraction helper only when the
environment has the required Python dependency:

```bash
python skills/presentation/frontend-slides/vendor/frontend-slides/scripts/extract-pptx.py input.pptx output-dir
```

If `python-pptx` is missing and dependencies cannot be installed, tell
the user and offer to build from exported text/images instead.

## Caveats

Avoid generic AI slide aesthetics: overused system fonts, purple
gradients on white backgrounds, predictable SaaS card grids, and
decorative visuals unrelated to the topic. Pick a style with a point of
view that matches the audience and content.

Generated native packages for `SKILL.md` runtimes need to carry this
skill's `vendor/` directory. If a deployed package only contains
`SKILL.md`, it is incomplete for offline use.

## Completion Criteria

The skill has been applied when the deck is a local offline-capable HTML
artifact, uses a chosen or justified visual system, fits within the fixed
stage without scroll or overlap, preserves local assets and licenses,
and has been visually checked before delivery.
