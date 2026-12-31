# Amplifier Design Language

This document codifies the user-facing design language for **Amplifier** across
the web client and hosted native desktop shells. It works alongside the
[shared-client vision](../clients/VISION.md#2-common-meaning-native-interaction),
[CX8](../../contracts/client-experience.v1.md#the-promises), and the
[Appearances contract](appearances.md).

---

## 1. Product Naming (CX8)

Always refer to the product as **Amplifier** in all user-facing UI, copy,
dialogs, tooltips, notifications, settings labels, onboarding text, and user
documentation.

- **Use:** `Amplifier`
- **Never use in user-facing copy:** `Unified`, `Amplifier Unified`
- **Internal exception:** `amplifier-unified` is strictly the backend
  repository name and CLI binary/command identifier; never surface it as the
  product name to everyday users.

---

## 2. Flat Hairline-Divided Sections vs. Bordered Cards

Choose surface chrome based on container width and semantic role so content
stays readable without visual clutter.

- **Narrow sidebars (Canvas Overview, left navigation rail):** Use flat
  hairline-divided vertical lists (`1px` subtle dividers between sections or
  rows, zero outer card box borders or padding boxes). This recovers ~28–36 px
  of horizontal width for titles, previews, and metadata.
  - Do not add dedicated footer chrome areas to narrow sidebars for **Context**
    or **Developer** sections; render them as normal flat hairline-divided
    sections inside the scroll flow.
- **Wide pages (≥640 px):** Reserve bordered surface cards for hero callouts or
  grouped selectable entity lists (for example, appearance galleries, workspace
  pickers, or connection cards).
- **Never nest cards inside cards.** Inside a bordered card, separate internal
  groups with whitespace or hairline rules only.

---

## 3. Chrome & Canvas Header

Keep the Canvas header compact, predictable, and keyboard-accessible across
every viewing mode.

- **Single flat icon-only control row:** Render Canvas header controls in one
  flat icon-only row in this exact order across both **Sidebar** and **Focus**
  modes:
  1. `Library`
  2. Tabs / Document picker
  3. `+` (Open file / website)
  4. `RotateCw` (Refresh)
  5. `Eye` / `Code` (single preview/source toggle)
  6. `Copy`
  7. `Download`
  8. `MoreHorizontal` (overflow menu)
  9. `Maximize2` / `Minimize2` (Focus mode toggle)
- **Deterministic width-based Auto tabs:** Compute visible tabs vs. overflow
  deterministically from measured container width (avoiding jitter or arbitrary
  fixed counts). Scroll tabs smoothly with animation, and respect
  `prefers-reduced-motion: reduce` by disabling smooth-scroll motion.
- **Rich left-aligned portalled dropdowns:** Render document pickers, overflow
  menus, and contextual selectors as rich left-aligned portalled dropdowns
  anchored to their trigger button—never as centered blocking modals.

---

## 4. Settings Forms & Sub-Options

Keep settings scannable and consistent across every Settings page.

- **Uniform full-width rows:** Each top-level setting occupies a full-width row
  with its label and optional concise description on the left and its control
  (toggle, select, input, or button) right-aligned. Separate sibling top-level
  rows with a hairline top/bottom divider.
- **Dependent sub-settings:** When a setting reveals or governs child options,
  omit the top divider rule between the parent row and its sub-options, and
  group the dependent sub-options visually under the parent using left
  indentation plus a subtle left vertical border guide.

---

## 5. Universal Session Links & Copy/Open Affordances

Make identifiers, paths, and links effortless to inspect, copy, and share
without manual drag-selection errors.

- **Canonical Session URI (target format):** `amplifier://sessions/<machine>/<id>`
  is the target canonical session link format implemented across Amplifier
  clients (implemented in paired `amplifier-client-web#328`).
  - Clicking or focusing the displayed URI auto-selects the full URI text and
    pairs it with a `Link2` copy icon button.
  - **Same-machine links:** Render as clickable navigation that switches
    directly to the target session in Amplifier.
  - **Cross-machine links:** Render as a compact `<machine> · <shortId>` chip
    (preserving copy of the full canonical URI without pretending local
    navigation is available).
- **IDs and file paths:** Every identifier (session ID, workspace ID, run ID,
  digest) or file path shown to users must provide click-to-select behavior
  paired with a copy icon button.
- **URLs and links:** Every URL or link shown to users must provide both a
  **copy** affordance and an **open** affordance.
