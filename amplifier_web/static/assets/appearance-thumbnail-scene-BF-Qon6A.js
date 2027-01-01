import{R as n}from"./client-5nj4ZH6s.js";import{d as o,s as i,e as a,f as r,g as p,r as l,h as s,i as d}from"./app-BcchyZq-.js";const m=`html,body,#root{margin:0;min-height:100%;width:100%}body{background:var(--boot-bg,#e8eeff)}button,input,textarea,select{font:inherit}button:disabled{cursor:not-allowed!important;opacity:.48}.boot{font:16px system-ui;padding:64px clamp(20px,5vw,64px);overflow-wrap:anywhere;color:var(--boot-ink,#263459)}.boot img{width:56px}.boot button{max-width:100%;white-space:normal;padding:10px 18px;margin-top:12px;border-radius:12px;border:1px solid currentColor;color:var(--boot-bg,#e8eeff);background:var(--boot-ink,#263459)}.boot button:focus-visible{outline:2px solid var(--boot-ink,#263459);outline-offset:3px}
.a-updates{margin-top:24px;padding-top:20px;border-top:1px solid var(--border,#dce3ef)}
.a-update-options{display:grid;gap:12px}.a-update-options label{display:flex;align-items:center;gap:10px;margin:0}.a-update-options input[type=checkbox]{width:18px;height:18px;flex-shrink:0}.a-update-list{padding:0;list-style:none;max-height:300px;overflow:auto}.a-update-list li{display:grid;gap:3px;padding:12px 0;border-bottom:1px solid var(--border,#dce3ef);overflow-wrap:anywhere}.a-update-list small,.a-update-list span{opacity:.75}.a-update-count{font-size:var(--a-text-base,14px);padding:3px 7px;border-radius:12px;background:#e0e7ff;color:#3730a3}.a-settings-dot{width:7px;height:7px;border-radius:50%;background:#6750e8;position:absolute;top:4px;right:4px}

.a-diagnostic-streams{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:.55rem;margin:.8rem 0}.a-diagnostic-destinations{display:grid;gap:.5rem;margin:.8rem 0}

.a-diagnostic-streams .a-inline-checkbox{margin:0!important;min-height:44px;align-items:center}
`,c=`/* Neutral shared foundation. Gallery appearances supply palette, type and art
   deltas; this file remains available as the non-gallery recovery identity. */
#amp-one {
  color-scheme: light dark;
  --a-bg: light-dark(#f2f4f4, #151a1d);
  --a-surface: light-dark(#ffffff, #202629);
  --a-soft: light-dark(#e9edee, #292f33);
  --a-ink: light-dark(#1d2528, #e9eff0);
  --a-muted: light-dark(#566368, #aeb9bc);
  --a-line: light-dark(#cbd3d5, #414c50);
  --a-accent: light-dark(#48646d, #a4d5df);
  --a-on-accent: light-dark(#ffffff, #10272d);
  --a-tint: light-dark(#e2edef, #263a40);
  --a-green: light-dark(#21644e, #8dd7b4);
  --a-danger: light-dark(#a63f4c, #ffadb5);

  --a-font-ui: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --a-font-heading: var(--a-font-ui);
  --a-font-chat: var(--a-font-ui);
  --a-font-code: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  --a-font: var(--a-font-ui);

  --a-background-art: none;
  --a-navigation-art: none;
  --a-conversation-art: none;
  --a-canvas-art: none;
  --a-chrome-bg: var(--a-bg);
  --a-chrome-ink: var(--a-ink);
  /* The host clamps the optional native-header decoration strip to 24px. */
  --a-header-decoration-height: 0px;

  --a-radius: var(--a-card-radius, 12px);
  --a-panel-gap: 0px;
  --a-panel-radius: 0px;
  --a-panel-border-width: 0px;
  --a-panel-line: var(--a-line);
  --a-panel-shadow: none;
  --a-navigation-pad: 16px;
  --a-card-radius: 12px;
  --a-control-radius: 8px;
  --a-composer-radius: 14px;
  --a-message-radius: 16px;
  --a-message-gap: 24px;
  --a-composer-pad: 12px;
  --a-card-pad: 14px;
  --a-card-line: var(--a-line);
  --a-surface-shadow: none;

  color: var(--a-ink);
  background-color: var(--a-bg);
  background-image: var(--a-background-art);
  background-repeat: no-repeat;
  background-position: center;
  background-size: cover;
  font-family: var(--a-font-ui);
  font-size: var(--a-text-base, 14px);
  line-height: 1.5;
  scrollbar-color: var(--a-line) var(--a-bg);
}

#amp-one[data-theme-scheme="light"] {
  color-scheme: light;
}

#amp-one[data-theme-scheme="dark"] {
  color-scheme: dark;
}

#amp-one :where(*, *::before, *::after) {
  box-sizing: border-box;
}

#amp-one [hidden] {
  display: none !important;
}

#amp-one .a-sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  clip-path: inset(50%);
  white-space: nowrap;
  border: 0;
}

#amp-one :where(button, input, select, textarea) {
  font: inherit;
}

#amp-one :where(button) {
  color: inherit;
  border: 0;
  background-color: transparent;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
}

#amp-one :where(svg) {
  width: 17px;
  height: 17px;
  flex-shrink: 0;
}

#amp-one :where(button:not(:disabled), [role="button"]:not([aria-disabled="true"])) {
  cursor: pointer;
}

/* Shared action geometry is not part of a gallery appearance's paint delta. */
#amp-one :where(.a-icon) {
  width: 34px;
  height: 34px;
  flex-shrink: 0;
  border-radius: var(--a-control-radius);
  color: var(--a-muted);
}

#amp-one .a-icon:has(> .a-attention-badge) {
  width: auto;
  min-width: 34px;
  padding-inline: 7px;
  gap: 5px;
}

#amp-one :where(.a-soft, .a-primary) {
  padding: 8px 12px;
  border-radius: var(--a-control-radius);
}

#amp-one :where(.a-soft) {
  border: 1px solid var(--a-line);
  background-color: var(--a-soft);
}

#amp-one :where(.a-link) {
  padding: 5px 0;
  color: var(--a-accent);
}

#amp-one :where(.a-danger) {
  color: var(--a-danger);
}

/* Notice geometry and functional activity are shared by every appearance. */
#amp-one .a-alert {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 16px;
  min-width: 0;
  flex-shrink: 0;
  margin: 0 0 12px;
  padding: 12px 18px;
  border: 1px solid color-mix(in srgb, var(--a-danger) 35%, var(--a-line));
  border-radius: var(--a-control-radius);
  background: color-mix(in srgb, var(--a-danger) 6%, var(--a-surface));
  color: var(--a-danger);
  overflow-wrap: anywhere;
  max-height: min(40dvh, 20rem);
  overflow: auto;
}

#amp-one .a-alert > span {
  flex: 1 1 18rem;
  min-width: 0;
}

#amp-one .a-alert-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-inline-start: auto;
  max-width: 100%;
}

#amp-one .a-alert :is(button, .a-icon) {
  flex: none;
  min-height: 34px;
  max-width: 100%;
  white-space: normal;
}

#amp-one .a-alert .a-link {
  padding: 6px 8px;
}

/* Live call controls use the same geometry in every appearance. */
#amp-one .a-call-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  min-width: 0;
  flex-shrink: 0;
  padding: 8px 12px;
  background: var(--a-tint);
  color: var(--a-accent);
}

#amp-one .a-call-strip > span {
  flex: 1 1 14rem;
  min-width: 0;
  overflow-wrap: anywhere;
}

#amp-one .a-call-strip > button {
  flex: 0 1 auto;
  min-height: 44px;
  max-width: 100%;
  white-space: normal;
  overflow-wrap: anywhere;
}

#amp-one .a-call-strip > .a-icon {
  width: 44px;
  height: 44px;
}

#amp-one .a-call-strip > small {
  flex: 1 0 100%;
  min-width: 0;
  overflow-wrap: anywhere;
}

#amp-one :is(.a-runtime, .a-ownership) {
  background: var(--a-tint);
  border-color: var(--a-line);
  color: var(--a-ink);
}

#amp-one .a-progress-spinner {
  animation: ampSpin 2s linear infinite;
}

#amp-one :is(.a-execution-dot, .a-dot) {
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--a-green);
}

#amp-one :is(.a-execution-dot, .a-dot.pending) {
  background: var(--a-accent);
  animation: ampPulse 1.5s ease-in-out infinite;
}

@keyframes ampSpin {
  to { transform: rotate(360deg); }
}

@keyframes ampPulse {
  50% { opacity: .35; }
}

#amp-one :where(input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="button"]):not([type="submit"]):not([type="reset"]):not([type="hidden"]), select, textarea) {
  min-width: 0;
  max-width: 100%;
  padding: 8px;
  border: 1px solid var(--a-line);
  border-radius: var(--a-control-radius);
  color: var(--a-ink);
  background-color: var(--a-surface);
}

#amp-one :where(input[type="checkbox"], input[type="radio"], input[type="range"]) {
  accent-color: var(--a-accent);
}

/* Only collapsed native selects get a decorative indicator. The actual select
   retains keyboard, form and mobile-picker behavior. Listboxes stay native;
   bespoke select presentations can explicitly keep their native indicator. */
#amp-one select:not([multiple]):is(:not([size]), [size="1"]):not([data-native-indicator]) {
  appearance: none;
  padding-inline-end: 36px;
  /* 12px start + 36px indicator + 2px border + 4px text/rounding reserve.
     clientWidth rounds to whole pixels; an exact 3ch content box can clip. */
  min-inline-size: min(100%, calc(3ch + 54px));
  background-image:
    linear-gradient(45deg, transparent 50%, currentColor 50%),
    linear-gradient(135deg, currentColor 50%, transparent 50%);
  background-position: right 17px center, right 12px center;
  background-size: 5px 5px;
  background-repeat: no-repeat;
}

#amp-one select:not([multiple]):is(:not([size]), [size="1"]):not([data-native-indicator]):dir(rtl) {
  background-position: left 12px center, left 17px center;
}

#amp-one :where(.a-primary, .a-send) {
  color: var(--a-on-accent);
  background-color: var(--a-accent);
}

#amp-one :where(.a-user > .a-message-body) {
  background-color: var(--a-tint);
}

#amp-one .a-attention-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  min-width: 17px;
  height: 17px;
  padding: 0 4px;
  border-radius: 999px;
  font-size: var(--a-text-xs, 12px);
  line-height: 1;
  color: var(--a-on-accent);
  background-color: var(--a-accent);
}

#amp-one :where(h1, h2, h3, h4, h5, h6, .a-brand) {
  font-family: var(--a-font-heading);
}

#amp-one :where(pre, code, kbd, samp) {
  font-family: var(--a-font-code);
}

#amp-one [data-part="header"] {
  color: var(--a-chrome-ink);
  background-color: var(--a-chrome-bg);
}

#amp-one :where([data-part="navigation"], [data-part="conversation"], [data-part="canvas"], [data-part="composer-surface"]) {
  color: var(--a-ink);
  background-color: var(--a-surface);
}

/* The viewport stays fixed while chat panes own bounded, independent scroll. */
html,
body,
#root {
  height: 100%;
  height: 100dvh;
  overflow: hidden;
}

#amp-one.a-chat-shell {
  width: 100%;
  max-width: none;
  height: 100dvh;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

#amp-one.a-chat-shell .a-layout {
  position: relative;
  display: flex;
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}

#amp-one .a-nav-slot {
  position: relative;
  flex: 0 0 52px;
  width: 52px;
  min-width: 52px;
  min-height: 0;
  align-self: stretch;
  z-index: 15;
}

#amp-one.a-chat-shell .a-layout[data-pane-layout] .a-nav-slot[data-docked="true"] {
  flex: 0 0 var(--nav-width);
  width: var(--nav-width);
}

#amp-one .a-nav-rail {
  position: absolute;
  inset: 0 auto 0 0;
  width: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* Only the content scrolls; the footer and its settings/menu controls stay in
   the bounded rail rather than being pushed outside the viewport by long lists. */
#amp-one .a-nav-content {
  overflow-y: auto;
  overflow-x: hidden;
  min-height: 0;
  min-width: 0;
  flex: 1;
  overscroll-behavior: contain;
}

#amp-one .a-nav-head {
  display: flex;
  align-items: center;
  flex: none;
  white-space: nowrap;
}

#amp-one .a-nav-head > strong {
  flex: 1;
  min-width: 0;
}

#amp-one .a-nav-main {
  flex: none;
  text-align: left;
}

#amp-one .a-nav-chat {
  position: relative;
}

#amp-one .a-nav-chat-rename {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 3px;
}

#amp-one .a-nav-chat-rename input {
  flex: 1;
  min-width: 0;
}

#amp-one .a-nav-chat-rename [role="alert"] {
  flex-basis: 100%;
}

#amp-one .a-canvas-panel {
  position: relative;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  align-self: stretch;
}

#amp-one.a-chat-shell .a-layout[data-pane-layout]>.a-canvas-panel {
  flex: 0 0 var(--canvas-width);
  width: var(--canvas-width);
  max-width: none;
}

#amp-one.a-chat-shell .a-layout[data-canvas-overlay="true"]>.a-canvas-panel {
  position: absolute;
  inset: 0;
  z-index: 20;
  width: auto;
  flex: none;
}

#amp-one.a-chat-shell .a-layout[data-pane-layout]>.a-canvas-panel[data-focused="true"] {
  position: fixed;
  inset: 0;
  z-index: 60;
  width: auto;
  max-width: none;
  height: 100dvh;
}

#amp-one.a-chat-shell .a-conversation {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  height: 100%;
  overflow: hidden;
}

#amp-one.a-chat-shell .a-layout[data-pane-layout] .a-conversation {
  container-type: inline-size;
  container-name: conversation;
}

#amp-one.a-chat-shell .a-layout[data-canvas-overlay="false"]:has(>.a-canvas-panel:not([hidden]):not([data-focused="true"])) .a-conversation {
  min-width: var(--chat-min);
}

#amp-one.a-chat-shell .a-messages {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
  max-height: none;
  overflow: auto;
  overscroll-behavior: contain;
  scrollbar-gutter: stable;
}

#amp-one.a-chat-shell .a-messages > * {
  width: 100%;
  margin-inline: auto;
  min-width: 0;
  max-width: 100%;
  flex-shrink: 0;
}

#amp-one.a-chat-shell .a-composer {
  position: relative;
  flex: 0 0 auto;
  min-width: 0;
}

#amp-one.a-chat-shell .a-send {
  width: 36px;
  height: 36px;
  flex-shrink: 0;
  border-radius: 50%;
  margin-left: auto;
}

#amp-one.a-chat-shell .a-approvals {
  max-height: 30vh;
  overflow: auto;
  flex-shrink: 0;
}

#amp-one .a-approvals pre {
  max-height: 160px;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

#amp-one .a-live-activity {
  display: flex;
  align-items: center;
  flex-shrink: 0;
  min-height: 28px;
  margin: 0 auto 9px;
  color: var(--a-muted);
}

/* Activity and dependency status retain the shared conversation column. */
#amp-one.a-chat-shell :is(.a-live-activity, .a-dependency-waiting) {
  width: calc(100% - 48px);
  max-width: 900px;
  margin: 0 auto 9px;
  min-height: 28px;
  flex-shrink: 0;
}

#amp-one .a-activity-pulse {
  display: flex;
  gap: 3px;
  flex-shrink: 0;
}

#amp-one .a-activity-pulse b {
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: var(--a-accent);
  animation: ampPulse 1.3s ease-in-out infinite;
}

#amp-one .a-activity-pulse b:nth-child(2) { animation-delay: .2s; }
#amp-one .a-activity-pulse b:nth-child(3) { animation-delay: .4s; }

@media (prefers-reduced-motion: reduce) {
  #amp-one :is(.a-progress-spinner, .a-activity-pulse b, .a-execution-dot, .a-dot.pending) {
    animation: none;
  }
}

#amp-one .a-activity-elapsed {
  margin-left: auto;
  flex-shrink: 0;
  white-space: nowrap;
  font-size: var(--a-text-xs, 12px);
  font-variant-numeric: tabular-nums;
  color: var(--a-muted);
}

/* Shared modal primitives; settings and viewport-specific layouts layer on top. */
#amp-one .a-overlay {
  position: fixed;
  inset: 0;
  z-index: 100;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: auto;
  overscroll-behavior: contain;
  padding: 24px;
  background-color: color-mix(in srgb, var(--a-ink) 24%, transparent);
  backdrop-filter: blur(6px);
}

/* Dialog separation is shared, not gallery artwork. Opaque accessibility
   preferences remove transparency without changing focus or native controls. */
@media (prefers-reduced-transparency: reduce) {
  #amp-one .a-overlay {
    background-color: var(--a-bg);
    backdrop-filter: none;
  }
}

@media (forced-colors: active) {
  #amp-one .a-overlay {
    background-color: Canvas;
    backdrop-filter: none;
  }
}

#amp-one .a-dialog {
  position: relative;
  width: min(620px, 100%);
  min-width: 0;
  max-width: 100%;
  max-height: 90dvh;
  overflow: auto;
  overscroll-behavior: contain;
  padding: 26px;
  border: 1px solid var(--a-line);
  border-radius: var(--a-composer-radius, 16px);
  color: var(--a-ink);
  background-color: var(--a-surface);
  box-shadow: var(--a-surface-shadow, none);
}

#amp-one .a-dialog.wide {
  width: min(860px, 100%);
}

#amp-one .a-dialog-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 22px;
}

/* Field labels are defaults, not a layout override for choices or searches. */
#amp-one :where(.a-dialog label) {
  display: block;
  margin: 16px 0 6px;
  color: var(--a-muted);
  font-size: var(--a-text-base, 14px);
}

#amp-one .a-dialog :where(input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="file"]):not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="reset"]), select, textarea) {
  width: 100%;
  min-width: 0;
  max-width: 100%;
  padding: 10px 12px;
  background-color: var(--a-soft);
}

#amp-one .a-dialog textarea {
  min-height: 90px;
  resize: vertical;
}

/* Native choice inputs must not inherit full-width text-field geometry. */
#amp-one :where(.a-dialog) label:not(.a-suggestion-switch):has(> input:is([type="checkbox"], [type="radio"])) {
  display: flex;
  flex-direction: row;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
  overflow-wrap: anywhere;
}

#amp-one :where(.a-dialog) label:not(.a-suggestion-switch):has(> input:is([type="checkbox"], [type="radio"])) > input {
  margin-block-start: .15em;
}

#amp-one .a-dialog :where(input:is([type="checkbox"], [type="radio"])) {
  appearance: auto;
  flex: none;
  width: 18px;
  height: 18px;
  min-height: 18px;
  padding: 0;
  margin: 2px 0 0;
}

#amp-one .a-dialog .a-css-editor {
  min-height: 220px;
  font: var(--a-text-base, 14px) / 1.6 var(--a-font-code);
  tab-size: 2;
}

#amp-one .a-dialog p {
  font-size: var(--a-text-base, 14px);
  line-height: 1.65;
}

#amp-one .a-dialog-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 9px;
  margin-top: 20px;
}

/* Adjacent actions share alignment and keep clearance when they wrap. */
#amp-one .a-control-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

#amp-one .a-control-actions > button {
  max-width: 100%;
  white-space: normal;
}

/* Bordered navigation searches share one field boundary. Buttons inside them
   remain independent focus targets; ordinary inputs keep the global outline. */
#amp-one .a-nav-search:focus-within {
  outline: 2px solid var(--a-accent);
  outline-offset: 2px;
}

#amp-one .a-nav-search > input:focus-visible {
  outline: none;
  box-shadow: none;
}

/* History feedback is functional layout, not an appearance delta. */
#amp-one .a-session-history {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 8px;
  min-width: 0;
  color: var(--a-muted);
  font-size: var(--a-text-base, 14px);
}

#amp-one .a-history-status {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
  margin: 0;
  color: var(--a-muted);
  font-size: var(--a-text-base, 14px);
}

#amp-one .a-history-status > svg {
  width: 15px;
  height: 15px;
  flex: 0 0 15px;
  margin-block-start: .2em;
}

#amp-one .a-history-status > span {
  min-width: 0;
  overflow-wrap: anywhere;
}

#amp-one .a-session-history-error {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  color: var(--a-danger);
}

#amp-one .a-session-history-error > .a-history-status {
  flex: 1 1 18rem;
  color: inherit;
}

#amp-one .a-session-history-error > button {
  flex: none;
}

#amp-one .a-session-history > button {
  align-self: center;
}

/* The native action, not an overlay or its label, owns the touch target. */
@media (pointer: coarse) {
  #amp-one button {
    min-height: 44px;
  }

  #amp-one :is(.a-icon, .a-send) {
    min-width: 44px;
  }

  #amp-one .a-icon:has(> .a-attention-badge) {
    min-width: 44px;
  }
}

#amp-one .a-form-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

#amp-one .a-form-grid > * {
  min-width: 0;
}

#amp-one .a-caption {
  margin-top: 12px;
  color: var(--a-muted);
  font-size: var(--a-text-sm, 13px);
  line-height: 1.5;
}

/* Inline menus anchor to their control; portaled composer menus supply measured coordinates. */
#amp-one.a-chat-shell .a-model-control {
  position: relative;
  min-width: 0;
}

#amp-one .a-model-pricing {
  min-width: 0;
  margin-top: 8px;
  padding-top: 7px;
  border-top: 1px solid var(--a-line);
  color: var(--a-muted);
  font-size: var(--a-text-sm, 13px);
  line-height: 1.45;
  overflow-wrap: anywhere;
}

#amp-one .a-model-pricing > p,
#amp-one .a-model-pricing > div > p {
  margin: 4px 0;
}

#amp-one .a-model-pricing strong,
#amp-one .a-model-pricing dd {
  color: var(--a-ink);
}

#amp-one .a-model-price-rates {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(125px, 1fr));
  gap: 3px 12px;
  margin: 4px 0;
}

#amp-one .a-model-price-rates > div {
  display: flex;
  gap: 5px;
  min-width: 0;
  align-items: baseline;
}

#amp-one .a-model-price-rates dt {
  min-width: 0;
}

#amp-one .a-model-price-rates dd {
  margin: 0;
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
  white-space: nowrap;
  overflow-wrap: normal;
}

@media (max-width: 600px) {
  #amp-one .a-model-price-rates {
    grid-template-columns: minmax(0, 1fr);
  }
}

#amp-one .a-model-pricing ol {
  display: grid;
  gap: 6px;
  margin: 5px 0;
  padding: 0;
  list-style: none;
}

#amp-one .a-model-pricing li {
  min-width: 0;
  padding-left: 8px;
  border-left: 2px solid var(--a-line);
}

#amp-one .a-model-pricing li > p {
  margin: 0 0 3px;
  color: var(--a-ink);
  font-weight: 600;
}

#amp-one .a-model-pricing details {
  margin-top: 6px;
}

#amp-one .a-model-pricing summary {
  cursor: pointer;
}

#amp-one .a-model-pricing details section {
  margin-top: 8px;
}

#amp-one .a-model-pricing details h5 {
  margin: 5px 0;
}

#amp-one.a-chat-shell .a-model-trigger {
  max-width: 100%;
  min-width: 0;
  min-height: 36px;
  gap: 6px;
  padding: 4px 8px;
  border-radius: var(--a-control-radius);
  text-align: left;
  font-size: var(--a-text-base, 14px);
}

#amp-one.a-chat-shell .a-model-trigger > span {
  min-width: 0;
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

#amp-one.a-chat-shell .a-model-trigger small {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  font-size: var(--a-text-xs, 12px);
  line-height: 1.1;
}

#amp-one.a-chat-shell .a-model-trigger svg {
  width: 13px;
  height: 13px;
}

#amp-one.a-chat-shell .a-model-popover {
  position: absolute;
  bottom: calc(100% + 12px);
  left: 0;
  z-index: 20;
  width: min(390px, calc(100vw - 24px));
  max-width: calc(100vw - 24px);
  max-height: min(520px, 65dvh);
  overflow: auto;
  overscroll-behavior: contain;
  padding: 18px;
  border: 1px solid var(--a-line);
  border-radius: var(--a-card-radius);
  color: var(--a-ink);
  background-color: var(--a-surface);
  box-shadow: var(--a-surface-shadow, none);
  font-size: var(--a-text-base, 14px);
}

#amp-one.a-chat-shell .a-model-popover.a-compact-popover {
  position: fixed;
  bottom: auto;
}

#amp-one.a-chat-shell .a-model-popover .a-settings-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

#amp-one .a-model-head-actions {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex: 0 0 auto;
  margin-left: auto;
}

#amp-one .a-model-head-actions .a-icon {
  width: 28px;
  height: 28px;
  color: var(--a-muted);
}

#amp-one .a-model-head-actions .a-icon:hover:not(:disabled) {
  color: var(--a-ink);
}

#amp-one .a-model-head-actions .a-model-refresh svg {
  width: 14px;
  height: 14px;
}

#amp-one .a-model-select :is(select, input)[aria-busy="true"] {
  opacity: 0.65;
}

#amp-one.a-chat-shell .a-model-popover p {
  margin: 8px 0;
}

#amp-one.a-chat-shell .a-model-popover label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 14px 0 6px;
  font-size: var(--a-text-base, 14px);
}

#amp-one.a-chat-shell .a-model-popover :where(select, input) {
  width: 100%;
  min-width: 0;
}

#amp-one.a-chat-shell .a-model-popover input[type="range"] {
  height: 22px;
  padding: 0;
  border: 0;
  background: transparent;
}

#amp-one.a-chat-shell .a-effort-labels {
  display: flex;
  justify-content: space-between;
  color: var(--a-muted);
  font-size: var(--a-text-sm, 13px);
}

#amp-one.a-chat-shell .a-model-popover .a-dialog-actions {
  gap: 8px;
  margin-top: 18px;
}

/* Shared attachment cards; component CSS retains its larger touch targets. */
#amp-one.a-chat-shell .a-composer .a-file-input {
  display: none;
}

#amp-one.a-chat-shell .a-attachments {
  display: flex;
  gap: 8px;
  min-width: 0;
  max-width: 100%;
  max-height: 110px;
  overflow-x: auto;
  padding: 3px 0 9px;
}

#amp-one.a-chat-shell .a-attachment {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  max-width: min(260px, 100%);
  flex: 0 0 auto;
  padding: 7px;
  border: 1px solid var(--a-line);
  border-radius: var(--a-card-radius);
  background-color: var(--a-surface);
}

#amp-one.a-chat-shell .a-attachment img {
  display: block;
  width: 46px;
  height: 46px;
  flex: none;
  border-radius: var(--a-control-radius);
  object-fit: cover;
}

#amp-one.a-chat-shell .a-attachment > :where(.a-link, a:not([download])) {
  display: flex;
  flex: 1 1 auto;
  align-items: flex-start;
  flex-direction: column;
  justify-content: center;
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  overflow-wrap: anywhere;
  text-align: left;
}

#amp-one.a-chat-shell .a-attachment > .a-attachment-preview-name {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  column-gap: 8px;
  row-gap: 2px;
  align-items: center;
  justify-items: start;
  flex: 1 1 auto;
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  overflow-wrap: anywhere;
  text-align: left;
  border-radius: var(--a-control-radius);
}

#amp-one.a-chat-shell .a-attachment > .a-attachment-preview-name > img {
  grid-row: 1 / span 2;
  align-self: center;
}

#amp-one.a-chat-shell .a-attachment > .a-attachment-preview-name > .a-attachment-label {
  grid-column: 2;
  align-self: end;
}

#amp-one.a-chat-shell .a-attachment > .a-attachment-preview-name > small {
  grid-column: 2;
  align-self: start;
}

#amp-one.a-chat-shell .a-attachment > a:not([download]) {
  color: var(--a-ink);
  text-decoration: none;
}

/* Truncate only the summary text, not its metadata or sibling controls. */
#amp-one.a-chat-shell .a-attachment-label {
  display: block;
  align-self: stretch;
  min-width: 0;
  max-width: 100%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

#amp-one.a-chat-shell .a-attachment small {
  display: block;
  color: var(--a-muted);
  font-size: var(--a-text-xs, 12px);
}

#amp-one.a-chat-shell .a-attachment :is(a[download], .a-icon) {
  flex-shrink: 0;
}

#amp-one.a-chat-shell .a-attachment .a-icon {
  width: 25px;
  height: 25px;
}

@media (max-width: 600px) {
  #amp-one .a-overlay {
    padding: 12px;
  }

  #amp-one .a-dialog {
    max-height: calc(100dvh - 24px);
    padding: 20px;
  }

  #amp-one .a-form-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

/* Keep selection paint on the row wrapper so child controls cannot clip it. */
#amp-one :where(.a-nav-chat:not(.a-nav-chat-rename), .a-workspace-row) {
  display: flex;
  align-items: center;
  min-width: 0;
  box-sizing: border-box;
  padding-inline-start: 8px;
  padding-inline-end: 4px;
  border-radius: var(--a-control-radius);
}

#amp-one :where(.a-nav-chat-select, .a-workspace-select) {
  display: flex;
  align-items: center;
  flex: 1;
  min-width: 0;
  text-align: left;
}

#amp-one :where(.a-nav-chat.is-selected, .a-nav-chat[aria-current="page"], .a-workspace-row.is-selected) {
  box-shadow: inset 3px 0 var(--a-accent);
}

#amp-one .a-message-body {
  min-width: 0;
  max-width: 100%;
  color: var(--a-ink);
  font-family: var(--a-font-chat);
  overflow-wrap: anywhere;
}

#amp-one :where(.a-message-actions, .a-message-attribution, .a-message-channel, .a-message-date) {
  color: var(--a-muted);
  font-family: var(--a-font-ui);
}

/* Delivery recovery remains host-owned when the appearance foundation changes. */
.a-message-delivery{display:inline-flex;align-items:center;gap:.4rem;font-size:.8rem;color:var(--a-muted);flex-wrap:wrap}.a-message-delivery>svg{width:14px;height:14px;flex-shrink:0}.a-message-delivery .a-link{font-size:inherit}.a-inline-checkbox{display:flex;gap:.5rem;align-items:center;font-size:.85rem}.a-inline-checkbox input{width:auto}
#amp-one .a-message-actions:has(.a-message-delivery){flex-wrap:wrap}.a-delivery-detail,.a-delivery-confirm{flex:0 0 100%;min-width:0;max-width:100%;box-sizing:border-box;overflow-wrap:break-word}.a-delivery-detail{margin:.35rem 0}.a-delivery-confirm{padding:.75rem;border:1px solid currentColor;border-radius:.75rem}
#amp-one .a-delivery-content{margin:0;min-width:0;max-width:100%}
#amp-one .a-delivery-confirm .a-dialog-actions{margin-top:.5rem}
#amp-one .a-delivery-content button{max-width:100%;overflow-wrap:normal}
#amp-one .a-delivery-detail,#amp-one .a-delivery-confirm{text-align:left;font-size:var(--a-text-sm,13px);color:var(--a-ink);line-height:1.5}
#amp-one .a-delivery-confirm{border-color:var(--a-line);background:var(--a-surface)}
#amp-one .a-message-actions .a-delivery-confirm .a-primary{background:var(--a-accent);color:var(--a-on-accent);padding:8px 12px;border-radius:var(--a-control-radius)}
#amp-one .a-message-actions .a-delivery-confirm .a-soft{background:var(--a-surface);color:var(--a-ink);padding:8px 12px;border:1px solid var(--a-line);border-radius:var(--a-control-radius)}
@media(pointer:coarse){#amp-one .a-delivery-content button,#amp-one .a-message-delivery button{min-height:44px}}

.a-delivery-warning{min-width:0;max-width:100%;flex:1 1 100%;color:var(--a-muted);font-size:.8rem;text-align:left}
.a-delivery-warning>summary{cursor:pointer;width:fit-content}.a-delivery-warning>summary[hidden]{display:none}
.a-delivery-warning[open]>summary{margin-bottom:.4rem}

#amp-one .a-markdown {
  max-width: 100%;
  color: var(--a-ink);
  font-family: var(--a-font-chat);
  font-size: var(--a-text-lg, 16px);
  line-height: 1.7;
  overflow-wrap: anywhere;
}

#amp-one .a-markdown p {
  margin: 0 0 0.8em;
}

#amp-one .a-markdown .task-list-item {
  list-style: none;
}

#amp-one .a-markdown .task-list-item > input[type="checkbox"] {
  margin-inline-end: 0.5em;
}

#amp-one .a-markdown :where(h1, h2, h3, h4, h5, h6) {
  margin: 0.9em 0 0.45em;
  font-family: var(--a-font-heading);
  line-height: 1.3;
}

#amp-one .a-markdown a {
  color: var(--a-accent);
  text-decoration: underline;
  text-underline-offset: 0.15em;
}

#amp-one .a-markdown code {
  padding: 0.1em 0.3em;
  border-radius: 4px;
  color: inherit;
  background-color: var(--a-soft);
  font-family: var(--a-font-code);
  font-size: 0.9em;
  font-variant-ligatures: none;
}

#amp-one .a-markdown pre {
  max-width: 100%;
  overflow: auto;
  padding: 0.75rem 1rem;
  border: 1px solid var(--a-line);
  border-radius: var(--a-card-radius);
  color: var(--a-ink);
  background-color: var(--a-soft);
}

#amp-one .a-markdown pre code {
  display: block;
  padding: 0;
  background: transparent;
  white-space: pre;
  overflow-wrap: normal;
}

#amp-one .a-markdown blockquote {
  margin-inline: 0;
  padding: 0.2em 0 0.2em 1em;
  border-inline-start: 3px solid var(--a-accent);
  color: var(--a-muted);
}

#amp-one .a-markdown hr {
  border: 0;
  border-block-start: 1px solid var(--a-line);
}

#amp-one .a-markdown :where(th, td) {
  padding: 0.55em 0.75em;
  border-block-end: 1px solid var(--a-line);
  text-align: start;
  vertical-align: top;
}

#amp-one .a-markdown th {
  background-color: var(--a-soft);
  font-weight: 650;
}

#amp-one :where(a, button, input, select, textarea, summary, [role="button"], [role="link"], [role="checkbox"], [role="radio"], [role="switch"], [role="tab"], [role="textbox"], [tabindex]:not([tabindex="-1"])):focus-visible {
  outline: 2px solid var(--a-accent);
  outline-offset: 2px;
}
#amp-one .a-message-body[tabindex="-1"]:focus-visible {
  outline: 2px solid var(--a-accent);
  outline-offset: 2px;
}

#amp-one ::selection {
  color: var(--a-on-accent);
  background-color: var(--a-accent);
}

@media (forced-colors: active) {
  #amp-one {
    color-scheme: light dark;
    --a-bg: Canvas !important;
    --a-surface: Canvas !important;
    --a-soft: Canvas !important;
    --a-ink: CanvasText !important;
    --a-muted: CanvasText !important;
    --a-line: ButtonBorder !important;
    --a-accent: Highlight !important;
    --a-on-accent: HighlightText !important;
    --a-tint: Canvas !important;
    --a-green: CanvasText !important;
    --a-danger: CanvasText !important;
    --a-chrome-bg: Canvas !important;
    --a-chrome-ink: CanvasText !important;
    --a-background-art: none !important;
    --a-navigation-art: none !important;
    --a-conversation-art: none !important;
    --a-canvas-art: none !important;
    --a-panel-shadow: none !important;
    --a-surface-shadow: none !important;
    background-color: Canvas !important;
    background-image: none !important;
    scrollbar-color: auto;
  }

  #amp-one :where([data-part="header"], [data-part="navigation"], [data-part="conversation"], [data-part="canvas"], [data-part="composer-surface"], .a-nav-rail, .a-canvas-chrome) {
    background-image: none !important;
  }

  #amp-one :where(.a-primary, .a-send) {
    color: ButtonText !important;
    background-color: ButtonFace !important;
    border-color: ButtonBorder !important;
    box-shadow: none !important;
  }

  #amp-one button.a-soft {
    color: ButtonText !important;
    background-color: ButtonFace !important;
    border-color: ButtonBorder !important;
    box-shadow: none !important;
  }

  #amp-one .a-attention-badge {
    color: HighlightText !important;
    background-color: Highlight !important;
  }

  #amp-one :where(.a-nav-chat.is-selected, .a-nav-chat[aria-current="page"], .a-workspace-row.is-selected) {
    color: CanvasText !important;
    background-color: Canvas !important;
    box-shadow: inset 3px 0 Highlight !important;
    outline: 1px solid Highlight;
    outline-offset: -2px;
  }

  #amp-one :where(a, button, input, select, textarea, summary, [role="button"], [role="link"], [role="checkbox"], [role="radio"], [role="switch"], [role="tab"], [role="textbox"], [tabindex]:not([tabindex="-1"])):focus-visible {
    outline-color: Highlight !important;
  }

  #amp-one ::selection {
    color: HighlightText;
    background-color: Highlight;
  }

  #amp-one select:not([multiple]):is(:not([size]), [size="1"]):not([data-native-indicator]) {
    appearance: auto;
    background-image: none;
  }
}
`,h=`#amp-one .a-sidebar-section{margin:12px 0 20px;min-width:0}
#amp-one .a-sidebar-section-heading{display:flex;align-items:center;gap:6px;margin-bottom:6px}
#amp-one .a-sidebar-section-heading>button:first-child{display:flex;align-items:center;gap:7px;min-width:0;flex:1;padding:8px 6px;text-align:left;background:transparent;border:0;color:var(--a-muted);font-size:var(--a-text-sm,13px);font-weight:600}
#amp-one .a-sidebar-section-heading>button:first-child:hover{color:var(--a-ink);background:var(--a-soft)}
#amp-one .a-sidebar-section-heading small{margin-left:auto;font-variant-numeric:tabular-nums;font-weight:400}
#amp-one .a-sidebar-section-heading svg{width:15px;height:15px;flex-shrink:0}
#amp-one .a-sidebar-section-heading svg.is-open{transform:rotate(90deg)}
#amp-one .a-sidebar-section-heading>.a-icon{width:28px;height:28px;flex-shrink:0}
#amp-one .a-sidebar-section-heading>.a-recent-filter-toggle{position:relative}
#amp-one .a-sidebar-section-heading>.a-recent-filter-toggle[data-active=true]{color:var(--a-accent);background:var(--a-tint,var(--a-soft))}
#amp-one .a-sidebar-section-heading>.a-recent-filter-toggle[data-active=true]::after{content:"";position:absolute;right:3px;top:3px;width:6px;height:6px;border-radius:50%;background:var(--a-accent);box-shadow:0 0 0 2px var(--a-surface)}
#amp-one .a-sidebar-section [hidden]{display:none!important}
#amp-one .a-sidebar-history-error{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;margin:2px 4px 8px;padding:7px 9px;border:1px solid color-mix(in srgb,var(--a-danger,#c62828) 28%,transparent);border-radius:8px;background:color-mix(in srgb,var(--a-danger,#c62828) 7%,transparent);color:var(--a-danger,#c62828);font-size:var(--a-text-xs,12px);line-height:1.4}
#amp-one .a-sidebar-history-error>span{min-width:0;flex:1;overflow-wrap:anywhere}
#amp-one .a-sidebar-history-error>button{flex:none;font-size:inherit;white-space:nowrap}
/* Recent's fallback focus target needs the same visible keyboard cue as a row.
   Pointer recovery should not leave the browser's native dark rectangle. */
#amp-one .a-recent-shortcuts:focus{outline:none}
#amp-one .a-recent-shortcuts:focus-visible{outline:2px solid var(--a-accent);outline-offset:-2px}
#amp-one .a-sidebar-filters{margin:4px 0 10px}
#amp-one .a-sidebar-filters>summary{padding:6px;color:var(--a-muted);cursor:pointer;font-size:var(--a-text-sm,13px)}
#amp-one .a-sidebar-filters[open]>summary{margin-bottom:10px}
#amp-one .a-recent-filter-tray{margin:1px 3px 8px;padding:5px 3px 7px;border:1px solid var(--a-line);border-radius:9px;background:var(--a-surface)}
#amp-one .a-recent-filter-tray .a-chat-age-filter{width:auto;margin:3px 8px 7px;flex:1 1 auto}
#amp-one .a-recent-agent-filter{display:flex;align-items:center;gap:8px;min-height:36px;margin:0 8px;padding:4px 2px;color:var(--a-muted);font-size:var(--a-text-sm,13px);cursor:pointer}
#amp-one .a-recent-agent-filter input{flex:none}
#amp-one .a-recent-agent-filter:focus-within{outline:2px solid var(--a-accent);outline-offset:1px;border-radius:5px}
#amp-one .a-filter-scope-toggle{margin-top:4px;padding-top:6px;border-top:1px solid var(--a-line);font-size:var(--a-text-xs,12px)}
#amp-one .a-recent-filter-footer{display:flex;justify-content:flex-end;gap:12px;margin:2px 8px 0;padding-top:4px;border-top:1px solid var(--a-line)}
#amp-one .a-recent-filter-reset{font-size:var(--a-text-xs,12px);padding:4px 2px;min-height:28px}
#amp-one .a-sidebar-workspace-actions{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:8px 6px 12px;color:var(--a-muted);font-size:var(--a-text-sm,13px)}
#amp-one .a-pinned-chats .a-reorder-grip,#amp-one .a-pinned-drag .a-reorder-grip{width:20px;height:32px;flex:0 0 20px;padding:2px;opacity:.55;margin-right:2px}
#amp-one .a-pinned-chats .a-reorder-grip svg,#amp-one .a-pinned-drag .a-reorder-grip svg{width:15px;height:18px}
#amp-one .a-pinned-chats .a-nav-chat:hover .a-reorder-grip,#amp-one .a-pinned-chats .a-reorder-grip:focus{opacity:1}
#amp-one .a-pinned-drag .a-nav-chat{margin:0;background:transparent}
#amp-one .a-pinned-drag .a-navigation-more{opacity:1;visibility:visible}
#amp-one .a-pinned-chats .a-workspace-row,#amp-one .a-pinned-drag .a-workspace-row{display:flex;align-items:center;min-width:0}
#amp-one .a-pinned-chats .a-workspace-select,#amp-one .a-pinned-drag .a-workspace-select{flex:1;min-width:0}

#amp-one .a-nav-chat-rename .a-nav-name-help{flex-basis:100%;color:var(--a-muted);white-space:normal}

/* Reclaim hidden action space without removing controls from keyboard order.
   Hover, focus and an open details panel restore the existing action widths.
   Detailed mode, narrow and touch navigation keep their existing targets. */
#amp-one[data-interface-detail="detailed"] .a-quiet-sidebar :is(.a-nav-chat,.a-workspace-row)>.a-navigation-more{opacity:1;visibility:visible}
@media(min-width:761px) and (hover:hover) and (pointer:fine){
 #amp-one:not([data-interface-detail="detailed"]) .a-quiet-sidebar :is(.a-nav-chat,.a-workspace-row):not(:hover,:focus-within,.is-peeking)>:is(.a-navigation-more,.a-workspace-new-chat){width:0;min-width:0;flex-basis:0;padding-inline:0;margin-inline:0;overflow:hidden;opacity:0}
}
#amp-one .a-nav-slot .a-chat-shortcut{display:grid;place-items:center;box-sizing:border-box;width:26px;min-width:26px;height:24px;flex:0 0 26px;margin-right:2px;border:1px solid var(--a-line);border-radius:6px;background:var(--a-surface,#fff);color:var(--a-ink);box-shadow:0 1px 3px #0002;font:600 12px/1 system-ui;font-variant-numeric:tabular-nums;pointer-events:none;user-select:none}
@media(hover:none),(pointer:coarse){#amp-one .a-nav-slot .a-chat-shortcut{width:40px;min-width:40px;flex-basis:40px;height:32px}}
@media(max-width:760px){#amp-one.a-chat-shell .a-nav-slot .a-chat-shortcut{width:40px;min-width:40px;flex-basis:40px;height:32px}}
#amp-one .a-nav-slot .a-nav-chat:has(>.a-chat-shortcut)>.a-navigation-more{width:0!important;min-width:0!important;flex-basis:0!important;padding-inline:0!important;margin-inline:0!important;border-width:0!important;overflow:hidden!important;opacity:0!important;pointer-events:none!important}
#amp-one .a-chat-list-views{display:flex;align-items:start;flex-wrap:wrap;gap:16px;margin:12px 0;min-width:0}
#amp-one .a-chat-list-views>label{display:grid;gap:4px;min-width:0;flex:1 1 150px}
#amp-one .a-chat-list-views select{max-width:100%;min-width:0}
#amp-one .a-chat-age-filter{flex:0 0 auto;min-width:0;margin:6px 12px 6px;color:var(--a-muted);font-size:var(--a-text-xs,12px);line-height:1.4}
#amp-one .a-chat-age-filter>label{display:flex;justify-content:space-between;gap:8px;margin:0}
#amp-one .a-chat-age-filter>label strong{font-weight:500;font-variant-numeric:tabular-nums}
#amp-one .a-chat-age-filter input[type=range]{display:block;box-sizing:border-box;width:100%;min-width:0;height:24px;min-height:24px;padding:0;margin:0;border:0;background:transparent;accent-color:var(--a-muted)}
#amp-one .a-chat-age-track{position:relative}
#amp-one .a-chat-age-stops{position:absolute;inset:calc(50% + 4px) 8px auto;display:flex;justify-content:space-between;pointer-events:none}
#amp-one .a-chat-age-stops>span{width:1px;height:5px;background:var(--a-muted)}
@media(pointer:coarse){#amp-one .a-chat-age-filter input[type=range]{height:44px;min-height:44px}}
@media(forced-colors:active){#amp-one .a-chat-age-stops>span{background:CanvasText;forced-color-adjust:none}}
#amp-one .a-chat-group-heading{grid-column:1/-1;margin:16px 0 6px;font-size:var(--a-text-sm,13px);font-weight:600;color:var(--a-muted)}
#amp-one .a-agent-filter-bar{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 10px}
#amp-one .a-agent-filter-pill{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border:1px solid color-mix(in srgb,var(--a-accent) 45%,var(--a-line));border-radius:999px;background:var(--a-tint);color:var(--a-accent);font-size:var(--a-text-xs,12px);font-weight:600;cursor:pointer}
#amp-one .a-agent-filter-pill>svg{width:13px;height:13px;flex:none}
#amp-one .a-recent-agent-select{display:grid;gap:4px;margin:4px 8px 6px;color:var(--a-muted);font-size:var(--a-text-xs,12px)}
#amp-one .a-recent-agent-select select{width:100%;min-height:32px;font-size:var(--a-text-sm,13px)}
#amp-one .a-chat-copy-group{width:100%;margin:2px 0}
#amp-one .a-chat-copy-group>summary{display:inline-flex;align-items:center;gap:6px;cursor:pointer;list-style:none;padding:6px 8px;border-radius:var(--a-control-radius,7px);font-size:var(--a-text-sm,13px);color:var(--a-ink)}
#amp-one .a-chat-copy-group>summary::-webkit-details-marker{display:none}
#amp-one .a-chat-copy-group>summary:hover{background:var(--a-soft)}
#amp-one .a-chat-copy-group>summary>svg{width:15px;height:15px;flex:none}
#amp-one .a-chat-copy-items{display:flex;flex-direction:column;gap:2px;margin:4px 0 4px 14px;padding-left:10px;border-left:1px solid var(--a-line)}
#amp-one .a-chat-copy-items>button{display:flex;align-items:center;gap:8px;width:100%;text-align:left;padding:6px 8px;border:0;border-radius:6px;background:transparent;color:var(--a-ink);font-size:var(--a-text-sm,13px)}
#amp-one .a-chat-copy-items>button:hover{background:var(--a-soft)}
#amp-one .a-chat-copy-items>button>svg{width:14px;height:14px;flex:none;color:var(--a-muted)}
`,x=`#amp-one .a-nav-slot .a-nav-chat:not(.a-nav-chat-rename),#amp-one .a-nav-slot .a-workspace-row{height:60px;min-height:60px;max-height:60px;gap:0}
#amp-one .a-nav-slot .a-nav-chat-select,#amp-one .a-nav-slot .a-workspace-row>.a-workspace-select{height:100%;gap:7px;min-width:0;padding:6px}
#amp-one .a-nav-slot button.a-nav-chat-select>span.a-nav-chat-label,#amp-one .a-nav-slot .a-workspace-label{min-width:0;flex:1;overflow:hidden;white-space:nowrap}
#amp-one .a-nav-slot .a-nav-chat-label>span,#amp-one .a-nav-slot .a-workspace-label>span{overflow:hidden;white-space:nowrap;text-overflow:ellipsis;line-height:21px}
#amp-one .a-nav-slot .a-nav-chat-label>.a-nav-chat-workspace,#amp-one .a-nav-slot .a-workspace-label>small{display:block;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;overflow-wrap:normal;margin-top:1px;line-height:18px;font-size:var(--a-text-xs,12px);color:var(--a-muted)}
#amp-one .a-nav-slot .a-navigation-more{width:26px;min-width:26px;height:32px;opacity:0;flex-shrink:0;margin-right:2px}
#amp-one .a-nav-slot .a-navigation-more svg{width:15px;height:15px}
#amp-one .a-nav-slot .a-workspace-new-chat{width:28px;min-width:28px;height:32px;flex:0 0 28px;padding:4px;opacity:0}
#amp-one .a-nav-slot .a-workspace-new-chat svg{width:16px;height:16px}
#amp-one .a-nav-slot .a-workspace-row:hover>.a-workspace-new-chat,#amp-one .a-nav-slot .a-workspace-row:focus-within>.a-workspace-new-chat,#amp-one .a-nav-slot .a-workspace-row.is-peeking>.a-workspace-new-chat{opacity:1}
#amp-one .a-nav-slot .a-nav-chat:hover .a-navigation-more,#amp-one .a-nav-slot .a-workspace-row:hover .a-navigation-more,#amp-one .a-nav-slot .is-peeking>.a-navigation-more,#amp-one .a-nav-slot .a-nav-chat:focus-within .a-navigation-more,#amp-one .a-nav-slot .a-workspace-row:focus-within .a-navigation-more{opacity:1}
#amp-one .a-nav-slot .a-nav-chat.is-peeking,#amp-one .a-nav-slot .a-workspace-row.is-peeking{background:var(--a-soft)}
#amp-one .a-nav-slot .a-nav-chat.is-selected,#amp-one .a-nav-slot .a-workspace-row.is-selected{background:var(--a-tint)}
#amp-one .a-navigation-status{display:inline-flex;align-items:center;justify-content:center;flex:0 0 17px;width:17px;height:19px;color:var(--a-muted)}
#amp-one .a-navigation-status svg{width:15px;height:15px}
#amp-one .a-navigation-status[data-kind="working"],#amp-one .a-navigation-status[data-kind="unread"]{color:var(--a-accent)}
#amp-one .a-navigation-status[data-kind="attention"]{color:var(--a-danger)}
#amp-one .a-navigation-unread{width:6px;height:6px;border-radius:50%;background:currentColor}
#amp-one .a-nav-slot .a-navigation-age{flex:0 0 26px;width:26px;text-align:right;font-size:var(--a-text-xs,12px);color:var(--a-muted);font-variant-numeric:tabular-nums;white-space:nowrap}
#amp-one .a-navigation-flyout{position:fixed;z-index:60;width:min(370px,calc(100vw - 20px));max-height:calc(100dvh - 20px);overflow:auto;background:var(--a-surface);color:var(--a-ink);border:1px solid var(--a-line);box-shadow:0 12px 40px #0002;border-radius:13px;padding:18px;text-align:left;white-space:normal;font-size:var(--a-text-base,14px)}
#amp-one .a-navigation-detail-heading{display:flex;align-items:center;gap:6px;font-size:var(--a-text-xs,12px);color:var(--a-muted);text-transform:uppercase;letter-spacing:.06em}
#amp-one .a-navigation-detail-heading svg{width:14px;height:14px}
#amp-one .a-navigation-flyout h3{font-size:var(--a-text-lg,16px);font-weight:600;line-height:1.5;margin:9px 0 14px;overflow-wrap:anywhere}
#amp-one .a-navigation-flyout dl{display:grid;grid-template-columns:86px minmax(0,1fr);gap:9px;margin:14px 0;font-size:var(--a-text-sm,13px)}
#amp-one .a-navigation-flyout dt{color:var(--a-muted)}
#amp-one .a-navigation-flyout dd{margin:0;min-width:0;overflow-wrap:anywhere}
#amp-one .a-navigation-detail-status{display:flex;gap:8px;align-items:center;padding:10px;background:var(--a-soft);border-radius:8px;font-size:var(--a-text-base,14px)}
#amp-one .a-navigation-copy{border-top:1px solid var(--a-line);padding-top:9px;margin-top:12px}
#amp-one .a-navigation-copy>div{display:flex;align-items:center;justify-content:space-between;color:var(--a-muted);font-size:var(--a-text-xs,12px);text-transform:uppercase;letter-spacing:.04em}
#amp-one .a-navigation-copy .a-icon{width:26px;height:26px}
#amp-one .a-navigation-copy svg{width:13px;height:13px}
#amp-one .a-navigation-copy code{display:block;font:var(--a-text-sm,13px)/1.7 var(--a-font-code);overflow-wrap:anywhere;white-space:normal;user-select:text;background:transparent;padding:0}
#amp-one .a-navigation-copy small{display:block;font-size:var(--a-text-xs,12px);color:var(--a-muted);margin-top:4px}
#amp-one .a-navigation-actions{display:flex;flex-wrap:wrap;gap:4px;padding-top:12px;margin-top:14px;border-top:1px solid var(--a-line)}
#amp-one .a-navigation-actions>button{padding:7px 6px;font-size:var(--a-text-sm,13px);gap:5px;border-radius:6px}
#amp-one .a-navigation-actions>button:hover{background:var(--a-soft)}
#amp-one .a-navigation-actions svg{width:13px;height:13px}
#amp-one .a-navigation-flyout form{margin-top:12px}
#amp-one .a-navigation-flyout input{min-width:0;width:100%;border:1px solid var(--a-line);border-radius:7px;padding:8px;background:var(--a-surface);color:var(--a-ink)}
#amp-one .a-navigation-flyout .a-nav-chat-rename{display:flex;flex-wrap:wrap;gap:6px;padding:3px;max-height:none;height:auto}
#amp-one .a-navigation-flyout .a-nav-chat-rename input{flex-basis:100%}
#amp-one .a-nav-slot .a-navigation-back{color:var(--a-muted);gap:5px;font-size:var(--a-text-sm,13px);padding:6px 3px}
#amp-one .a-nav-slot .a-navigation-back svg{width:13px;height:13px}
#amp-one .a-nav-slot .a-navigation-workspace{display:flex;gap:7px;align-items:center;padding:7px 4px}
#amp-one .a-nav-slot .a-navigation-workspace>svg{width:18px;height:18px;color:var(--a-accent);flex-shrink:0}
#amp-one .a-nav-slot .a-navigation-workspace>div{min-width:0;flex:1}
#amp-one .a-nav-slot .a-navigation-workspace>.a-navigation-more{opacity:1}
#amp-one .a-nav-slot .a-navigation-workspace strong,#amp-one .a-nav-slot .a-navigation-workspace small{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#amp-one .a-nav-slot .a-navigation-workspace strong{font-size:var(--a-text-base,14px)}
#amp-one .a-nav-slot .a-navigation-workspace small{font-size:var(--a-text-xs,12px);color:var(--a-muted)}
#amp-one .a-nav-slot .a-navigation-filters,#amp-one .a-nav-slot .a-workspace-modes{display:flex;align-items:center;gap:5px;margin:5px 0}
#amp-one .a-nav-slot .a-navigation-filters button,#amp-one .a-nav-slot .a-workspace-modes button{padding:5px 6px;gap:4px;font-size:var(--a-text-xs,12px);border-radius:6px;color:var(--a-muted)}
#amp-one .a-nav-slot .a-navigation-filters button[aria-pressed="true"],#amp-one .a-nav-slot .a-workspace-modes button[aria-pressed="true"]{background:var(--a-tint);color:var(--a-accent)}
#amp-one .a-nav-slot .a-navigation-filters svg{width:12px;height:12px}
#amp-one .a-nav-slot .a-workspace-modes .a-icon{margin-left:auto}
#amp-one .a-nav-slot .a-workspace-explorer{border-bottom:0;padding-bottom:0;margin-bottom:0}
#amp-one .a-nav-slot .a-workspace-breadcrumbs{flex-wrap:nowrap;overflow:visible}
#amp-one .a-nav-slot .a-workspace-breadcrumbs>button{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;overflow-wrap:normal}
#amp-one .a-nav-slot .a-workspace-ancestors[data-open="true"]{flex:0 0 auto}
#amp-one .a-nav-slot .a-workspace-ancestors>div{position:absolute;top:100%;left:0;z-index:4;width:220px;max-width:calc(100vw - 70px);max-height:260px;overflow:auto;box-shadow:0 8px 24px #0002}
#amp-one[data-density="compact"] .a-nav-slot .a-nav-chat:not(.a-nav-chat-rename),#amp-one[data-density="compact"] .a-nav-slot .a-workspace-row{height:52px;min-height:52px;max-height:52px}
@media(hover:none),(pointer:coarse){#amp-one .a-nav-slot .a-navigation-more{opacity:1;width:40px;min-width:40px;height:44px}#amp-one .a-navigation-flyout button{min-height:44px;min-width:36px}#amp-one .a-nav-slot .a-navigation-filters button,#amp-one .a-nav-slot .a-workspace-modes button,#amp-one .a-nav-slot .a-navigation-back{min-height:44px}#amp-one .a-navigation-flyout input{font-size:16px}}
@media(hover:none),(pointer:coarse){#amp-one .a-nav-slot .a-workspace-new-chat{opacity:1;width:44px;min-width:44px;height:44px;flex-basis:44px}}

#amp-one .a-navigation-status[data-attention="blocked"],#amp-one .a-navigation-status[data-attention="decision"]{color:var(--a-warning,#b78020)}
#amp-one .a-workspace-identity{position:relative;display:inline-flex;align-items:center;justify-content:center;flex:0 0 21px;width:21px;height:23px;color:var(--a-muted)}
#amp-one .a-workspace-identity>svg{width:17px;height:17px}
#amp-one .a-workspace-identity>.a-navigation-status{position:absolute;right:-3px;bottom:-2px;width:12px;height:12px;border-radius:50%;background:var(--a-surface)}
#amp-one .a-workspace-identity>.a-navigation-status svg{width:11px;height:11px}
`,g=`/* Preserve source soft line breaks in incoming user/peer Markdown without
   rewriting text, interpreting literal backslash-n, or changing copy bytes. */
#amp-one .a-markdown.a-markdown-user-content p,
#amp-one .a-markdown.a-markdown-user-content li{white-space:pre-wrap}

/* Read-only Markdown, not the ProseMirror editor. Keep automatic intrinsic
   columns: neither equal/fixed columns nor an author-supplied width ratio.
   Explicit cell rules also stop inherited question/appearance emergency wraps. */
#amp-one .a-markdown .a-table-scroll{min-width:0;max-width:100%;overflow-x:auto}
#amp-one .a-markdown .a-table-scroll table{width:auto;min-width:0;max-width:100%;border-collapse:separate;border-spacing:0;table-layout:auto;overflow-wrap:normal;word-break:normal}
#amp-one .a-markdown .a-table-scroll :is(th,td){white-space:normal;overflow-wrap:normal;word-break:normal;vertical-align:top}
#amp-one .a-markdown .a-table-scroll :is(th,td)>:last-child{margin-bottom:0}
#amp-one .a-markdown .a-table-scroll :is(th,td) code{overflow-wrap:break-word}
#amp-one .a-markdown :is(th,td) :is(ul,ol){margin:0;padding-inline-start:1.25em}
#amp-one .a-markdown :is(th,td) li+li{margin-top:.25em}
#amp-one .a-markdown .a-table-scroll:focus-visible{outline:2px solid var(--a-accent);outline-offset:-2px}

/* Safe inline/structural HTML allowed in assistant/document Markdown. */
#amp-one .a-markdown kbd{display:inline-block;padding:.05em .4em;border:1px solid var(--a-line);border-bottom-width:2px;border-radius:4px;background:var(--a-soft);font-family:var(--a-font-code);font-size:.85em;line-height:1.35}
#amp-one .a-markdown details{margin:.75em 0;padding:.5em .85em;border:1px solid var(--a-line);border-radius:var(--a-control-radius,8px);background:var(--a-soft)}
#amp-one .a-markdown details>summary{cursor:pointer;font-weight:600}
#amp-one .a-markdown details[open]>summary{margin-bottom:.5em}
#amp-one .a-markdown mark{padding:0 .2em;border-radius:3px;background:var(--a-tint);color:inherit}
#amp-one .a-markdown sup,#amp-one .a-markdown sub{font-size:.78em;line-height:0}

/* Browser-default h5/h6 can be smaller than body copy. Preserve semantic
   levels while keeping every reading heading at least body sized. */
#amp-one .a-markdown h5{font-size:1em}
#amp-one .a-markdown h6{font-size:1em}

/* Familiar outline hierarchy for nested lists without altering Markdown source.
   Low specificity (:where) preserves appearance overrides. */
#amp-one .a-markdown :where(ol){list-style-type:decimal}
#amp-one .a-markdown :where(ol ol){list-style-type:lower-alpha}
#amp-one .a-markdown :where(ol ol ol){list-style-type:lower-roman}
#amp-one .a-markdown :where(ol ol ol ol){list-style-type:decimal}
#amp-one .a-markdown :where(ol ol ol ol ol){list-style-type:lower-alpha}
#amp-one .a-markdown :where(ol ol ol ol ol ol){list-style-type:lower-roman}
#amp-one .a-markdown :where(ul){list-style-type:disc}
#amp-one .a-markdown :where(ul ul){list-style-type:circle}
#amp-one .a-markdown :where(ul ul ul){list-style-type:square}
#amp-one .a-markdown :where(ul ul ul ul){list-style-type:disc}
#amp-one .a-markdown :where(ul ul ul ul ul){list-style-type:circle}
#amp-one .a-markdown :where(ul ul ul ul ul ul){list-style-type:square}
#amp-one .a-markdown :where(.task-list-item){list-style:none}
`,v=i.renderToStaticMarkup(n.createElement(n.Fragment,null,n.createElement("header",{"data-part":"header"},n.createElement("strong",{className:"a-brand"},"Amplifier"),n.createElement("span",{className:"a-caption"},"A place for ideas")),n.createElement("div",{className:"a-thumbnail-workspace"},n.createElement("aside",{"data-part":"navigation"},n.createElement("div",{className:"a-nav-rail"},n.createElement("div",{role:"group","aria-label":"Sidebar view"},n.createElement("button",{"aria-pressed":"true"},"Browse"),n.createElement("button",{"aria-pressed":"false"},"Status")),n.createElement("p",{className:"a-nav-eyebrow"},"Pinned"),n.createElement("div",{className:"a-nav-chat is-selected"},n.createElement("button",{className:"a-nav-chat-select"},n.createElement("span",{className:"a-nav-chat-title"},"A new idea"))),n.createElement("div",{className:"a-nav-chat"},n.createElement("button",{className:"a-nav-chat-select"},n.createElement("span",{className:"a-nav-chat-title"},"Weekend plans"))))),n.createElement("main",{className:"a-conversation","data-part":"conversation"},n.createElement("div",{className:"a-messages","data-part":"messages"},n.createElement("article",{className:"a-message a-user"},n.createElement("div",{className:"a-message-body"},n.createElement(a,{text:"Make room for a new idea.",userContent:!0}))),n.createElement("article",{className:"a-message a-assistant"},n.createElement("div",{className:"a-message-body"},n.createElement(a,{text:'## Start with something small\n\nA clear space for **your next idea**, with a useful [reference](#sample).\n\n```js\nconst next = "Make it real";\n```'})))),n.createElement("form",{"data-part":"composer"},n.createElement("div",{"data-part":"composer-surface"},n.createElement("div",{className:"a-markdown-composer",role:"textbox"},"Ask Amplifier…"),n.createElement("div",{className:"a-thumbnail-composer-actions"},n.createElement("span",null,"＋"),n.createElement("button",{className:"a-send","aria-label":"Send message"},"↑")))))))),u=r(m,c)+`
`+[p,l,s,d,h,x,g].join(`
`),b=(e,t)=>o({css:e,scheme:t,hostCss:u,markup:v});export{b as renderAppearanceThumbnail};
