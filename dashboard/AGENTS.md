<!-- BEGIN:nextjs-agent-rules -->

## This is NOT the Next.js you know

This version has breaking changes — APIs, conventions, and file structure may all differ from your training data. Read the relevant guide in `node_modules/next/dist/docs/` (resolved from this file's directory; in monorepos the `next` package may not be visible from the repo root) before writing any code. Heed deprecation notices.

This block is written and re-added by `next dev` — verify at `node_modules/next/dist/server/lib/generate-agent-files.js`. Removing it from a diff only re-creates the uncommitted change; committing it with your work keeps the tree clean.

<!-- END:nextjs-agent-rules -->

<!-- BEGIN:nextjs-agent-upgrade -->

## Next.js upgrade reminders

Upgrade reminders emitted by this project's installed Next.js CLI during `next dev` or `next build` are part of the `experimental.agentUpgrade` workflow. Follow these reminders' instructions while respecting user instructions declining upgrades.

<!-- END:nextjs-agent-upgrade -->

## Mobile compatibility

The dashboard is used on phones as well as desktops. Every UI change must stay
mobile-compatible — check it at a ~360–430 px viewport (DevTools device mode or
Playwright) before merging:

- **Mobile-first**: base styles target the narrowest viewport (~360 px); scale
  up with `sm:` / `md:` variants. No fixed pixel widths for layout.
- **No horizontal page scroll at 360 px**: the page never scrolls sideways.
  Wide/monospace content (code, logs, tables) gets `overflow-x-auto` (or the
  `table-wrap` region) inside its own container — never `overflow-x: hidden`
  on the page to hide the problem.
- **Rows wrap**: header rows and toolbars are `flex-wrap` (nav, action
  clusters, button rows). Long values use `min-w-0` + `truncate`, or wrap.
- **Touch targets**: interactive controls stay ≥ ~40 px tall (icons padded to
  the same); nothing critical sits in a horizontally scrolled region.
- **Dialogs/drawers stay full-width** on narrow screens (the `NodeDrawer`
  pattern), never a fixed-width card that overflows.

These rules live here (appended after the auto-generated blocks, which `next
dev` rewrites) so future UI changes keep the dashboard phone-friendly.
