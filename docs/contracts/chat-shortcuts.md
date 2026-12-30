# Numbered chat navigation

Approved October 17, 2026 for the bundled web client (#29); updated December 29, 2026 for direct primary-modifier switching (`amplifier-client-web#309`).

Hold **Cmd** on macOS (or **Ctrl** on Windows/Linux) alone for 400 ms to reveal
numbers **1–9** on the first nine currently visible sidebar chats (spanning
Pinned, Workspaces, and Recent; excluding hidden, collapsed, off-screen, and
disabled rows). Press **Cmd+1–9** (macOS) or **Ctrl+1–9** (Windows/Linux) at
any time while the sidebar is open—including immediately before the 400 ms
reveal timer fires—to open that chat through the same guarded action as
clicking its row. Numbers and frozen target assignments stay visible across
repeated digit taps until **Cmd**/**Ctrl** is released (so you can hold
**Cmd**/**Ctrl** and tap different numbers in sequence without releasing and
re-pressing it). Duplicate rows across sections (such as a pinned chat that
also appears in Recent) each receive their own number rather than being
deduplicated by session ID. Background updates cannot change the DOM row or
identity assigned to a number during a gesture; a removed or scrolled-out
target is a no-op.

Numbers appear in the row's trailing `"..."` (`.a-navigation-more`) slot,
collapsing `"..."` without unmounting it (so focus on `"..."` is preserved) and
truncating the row label identically to hovering while keeping outer row
geometry unchanged. Shortcuts work while typing in the composer, and passive
hover-peek flyouts do not block them. Shortcuts are disabled when the sidebar
is hidden or collapsed, during IME composition, or while modal dialogs,
Settings, toolbar menus, workspace draft editors, Canvas focus, or locked
detail flyouts are active.

Adding any other modifier (`Shift`, `Alt`/`Option`, or the non-primary of
`Ctrl`/`Cmd`), pressing any non-digit key, pressing `Escape`, blurring or
hiding the window, clicking, or scrolling while held immediately cancels and
hides the numbers without re-arming until a fresh primary-modifier press.
In an ordinary browser tab, the page intercepts **Cmd/Ctrl+1–9** for chat
switching when active (browsers may still reserve certain system bindings);
**Cmd+0** / **Ctrl+0** is left untouched for resetting zoom. Unsaved-work and
draft guards remain owned by the existing navigation action. The shortcut reads
only the already rendered bounded sidebar, never fetching more history.
Chromium browser qualification is recorded separately from native
operating-system acceptance.
