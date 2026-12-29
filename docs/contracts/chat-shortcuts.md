# Numbered chat navigation

Approved October 17, 2026 for the bundled web client (#29); updated December 29, 2026 for direct primary-modifier switching (`amplifier-client-web#309`).

Hold **Cmd** on macOS (or **Ctrl** on Windows/Linux) alone for 400 ms to reveal
numbers **1–9** on the first nine currently visible sidebar chats (spanning
Pinned, Workspaces, and Recent; excluding hidden, collapsed, off-screen, and
disabled rows). Press **Cmd+1–9** (macOS) or **Ctrl+1–9** (Windows/Linux) at
any time—including immediately before the 400 ms reveal timer fires—to open
that chat through the same guarded action as clicking its row. Duplicate rows
across sections (such as a pinned chat that also appears in Recent) each
receive their own number rather than being deduplicated by session ID.
Background updates cannot change the DOM row or identity assigned to a number
during a gesture; a removed or scrolled-out target is a no-op.

Numbers appear in the row's trailing `"..."` (`.a-navigation-more`) slot,
collapsing `"..."` without unmounting it (so focus on `"..."` is preserved) and
truncating the row label identically to hovering while keeping outer row
geometry unchanged. Shortcuts work globally, including while typing in the
composer, and passive hover-peek flyouts do not block them. No shortcut runs
during IME composition or while modal dialogs, menus, or locked detail flyouts
are open.

Adding any other modifier (`Shift`, `Alt`/`Option`, or the non-primary of
`Ctrl`/`Cmd`), pressing any non-digit key, pressing `Escape`, blurring or
hiding the window, clicking, or scrolling while held immediately cancels and
hides the numbers without re-arming until a fresh primary-modifier press.
**Cmd+0** / **Ctrl+0** is left untouched for resetting zoom. Unsaved-work and
draft guards remain owned by the existing navigation action. The shortcut reads
only the already rendered bounded sidebar, never fetching more history.
Chromium browser qualification is recorded separately from native
operating-system acceptance.
