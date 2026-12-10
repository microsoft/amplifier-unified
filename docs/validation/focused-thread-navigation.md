# Focused thread navigation: validation record

Scope: opt-in web-client navigation and passive subordinate previews. This is source and isolated host/browser evidence, not an application release or live adoption.

- Host review: [Unified #2848](https://github.com/microsoft/amplifier-unified/pull/2848).
- Client review: [Web client #198](https://github.com/microsoft/amplifier-client-web/pull/198).
- Design and epics: [focused thread navigation](../design/focused-thread-navigation.md).
- Wire: [focused thread navigation](../clients/live-sessions.md#focused-thread-navigation).

## Source and artifact identity

Host base: `5b4b5258b0a7a6871da6008201b637d3f5eede93`. Feature source `5ee0cb602bac4cbeb227687173b39ababbe6b9c5`, corrective source `8f6f5e62dc35dcd035ce9af7d3aff76b164dc657`, and native-worker regression `a068f08e2e22bf600993ddb0f632ef06e80f99a0` were integrated as `3bcdfd3`, `13ca06c`, and `6675689` respectively.

The first passing real-host browser journey exercised client `3c717643a249aea46d83311b52d26f6210cd988b` with host runtime source matching `8f6f5e6`. The intermediate selection `61ded0480351f4d8434af503c8e6db617daf7300` preserved a later accepted upstream test fix with identical production inputs:

`413a26e98dd018b43ba6cd1284deade18d217930ebfec5d25c8224fda6daa49d`

Historical build ID: `6b8bae60c3e380ff`. Canonical prepare/build/verify and three built-asset checks passed. All 316 production/static files were byte-identical between those selections; only the separate `client-component.json` source-provenance record changed. That component SHA-256:

`13f81f5867ce440e8bec58106fa09f51af16a73b2a72d926b6654c7f2be00dee`

Final selected client **`783bdf195239bba6d6f08738bcdc75b06335f402`** also includes the reading-fixture correction and the visually verified title-layout correction. Its production-input digest is `0dc838743180e681b08552bbc6ae89957986385d50b41b288660b2ad12e52734`; build ID **`11a8a5ce0c0e51d5`**; component SHA-256 `1995954f6272e0cd3544b8639d19aa9ca2e828783b1f2e001ae82d36f6e30081`. Canonical build/verify, three asset checks and the expanded 17-case real-host journey passed on this exact client with unchanged corrected host runtime.

The manager imported both outputs through `frontend_build_artifact.py create --static-directory`, `verify`, and `apply`, then `web_client_build.py verify`. The final transfer verified 317 files against the manager's clean selected source. These tools establish byte/source provenance, not independent behavioral qualification. No generated assets were hand-authored.

## Checks

| Check | Source and result |
| --- | --- |
| Existing navigation/preview baseline | Host base: 295 passed, two ACP deprecation warnings, 207.30 s. |
| Integrated affected Python checks | `3bcdfd3`: 583 passed, 236 subtests passed, two deprecation warnings, 465.90 s. |
| Correction-affected Python checks | `83ce3b2`: 299 passed, two deprecation warnings, 210.79 s. |
| Independent host correction review | 76 focused metadata/shell tests passed; original performance and native-project invalidation reproductions now pass. |
| Full client units | Hierarchy follow-up `22f4d7f`: 4,725 passed with test-only polling. Four earlier watcher-capacity failures retained; their focused recovery passed 38 checks. |
| Client production-response correction | `3c71764`: 290 affected navigation tests passed, including replay of the actual failed host response through production consumers. |
| Independent final client correction review | `61ded04`: 73 pure tests and exact Recent paging/reconciliation replay passed. |
| Full-main synthetic browser journey | 25 cases passed at the hierarchy correction. Later presentation-only follow-up reran those cases and added three long-path desktop/narrow light/dark cases with exact current source hashes, keyboard disclosure and focus-outline checks. Source stability and browser/server cleanup passed. |
| Actual host HTTP/SSE plus built browser | Initial corrected pair: 15 passed. Final selected `783bdf1`: 17 passed, adding desktop/narrow title geometry and keyboard snapshot details. Both use synthetic saved sessions, with zero runtime starts/sends/stops, no off-origin requests or page errors, and fixture exit 0. |
| Complete browser-registry tests | 1,038 passed on system Python 3.12 with existing read-only test dependencies and real Linux pidfd. Earlier Python 3.13 run: 1,002 passed, 36 failures because that interpreter lacks `os.pidfd_open`; retained rather than skipped. |

Affected host commands use the maintained pytest suites:

```sh
python -m pytest -q \
  tests/test_thread_navigation.py tests/test_thread_preview.py \
  tests/test_chat_navigation.py tests/test_adaptive_work.py \
  tests/test_history_directory_children_scope.py \
  tests/test_root_navigation_dependencies.py \
  tests/test_navigation_selection_reuse.py tests/test_peer_preview.py \
  tests/test_transcript_windows.py tests/test_preference_reset.py \
  tests/test_clean_start_reset.py tests/test_prompt_suggestions.py

python -m pytest -q tests/test_thread_navigation.py tests/test_thread_preview.py \
  tests/test_shell_resources.py tests/test_chat_navigation.py \
  tests/test_adaptive_work.py tests/test_root_navigation_dependencies.py \
  tests/test_navigation_selection_reuse.py

python -m pytest -q tests/test_browser_check_runner.py
```

Use isolated test HOME/data and a sanitized environment; the development guide describes conftest's limits. Client checks remain in the canonical client repository (`npm test`, focused navigation tests, `node tests/thread-hierarchy-browser.mjs`). The paired journey is `node tests/web/thread-hierarchy-host-browser.mjs` after canonical source preparation and build. The browser registry includes its exact host owner.

## Real-host journey coverage

1. Fresh installation defaults off and exposes no new hierarchy control.
2. Visible setting synchronizes to another browser client.
3. Focused Pinned/Recent exclude subordinate rows; Search finds a worker and parent lineage.
4. Workspace My chats/All changes membership without changing scope.
5. Hierarchy pages through 50 plus three direct children with a directory revision.
6. A stale page receives 409 and explicit retry recovers.
7. A matching grandchild remains reachable through its ancestor branch.
8. Public saved preview pages through 20 plus 20 plus five messages; private canary excluded.
9. Passive browsing preserves parent selection, draft, attachment, Canvas, nonzero scroll, read state and ancestry.
10. Needs you filters descendant branches before generic pagination.
11. Re-clicking the same attention badge replaces an open All filter.
12. Explicit reversible display changes use compare-and-swap and preserve execution ancestry.
13. Only explicit Open chat selects the child.
14. Narrow modal preview and Escape recover correctly.
15. Turning the preference off restores legacy navigation and survives reload.

16. Long workspace paths appear below a full-width, one-line child title on desktop.
17. The same holds at 390 px; compact Snapshot details expand/collapse by keyboard without horizontal overflow.

The final test fixture/journey hashes match the successful run. Final result SHA-256: `e8287eb983aec1a21e7958df99bac5cc8a8570dd2cbf135c9f8002cccadce6c0`. Historical 15-case result SHA-256: `46a341b00d92c57d15f2105d9ef8926e374f4730d5dacbfcd401022561829502`. Final title widths were 635 px on desktop and 306 px at 390 px, both one 21 px line above the 188-character path.

## Failures found and disposition

- **Quadratic parent resolution:** the first host candidate did all-pairs work over unrelated history. At 100/1,000/3,000 unrelated workers, an independent navigation probe used 629k/56.669M/>500M SQLite VM instructions. Exact-ID/unique-alias joins reduced that to 83k/798k/2.386M, with identical rows. Full navigation aggregation is near-linear, not constant time; fixed-subtree reads are tested separately.
- **Relationship cache invalidation:** changing only a worker's native project could retain old parent attention and page witnesses. The semantic witness now includes native project; cached/fresh parent results agree and an old page is rejected with 409.
- **Client attention and manual placement:** attention badges initially opened an unrelated first page, and automatic display reset could lose manual subordination. Separate attention-filtered branches, explicit retained-parent reversal and a distinct original-display action correct these. Subsequent same-parent re-click and last-page keyboard-focus regressions are covered by the 25-case journey.
- **Real-host response mismatch:** the initial pair failed Search/Recent/Pinned because the client required legacy fields that focused host pages omit. The corrected consumers retain focused-mode and resource-wrapper witnesses. Failed results remain retained; the later full pair passed. An intermediate selector failure targeted a hidden layout button; the corrected test requires one visible result with exact identity, title and lineage.
- **Registry integration:** adding the host journey invalidated ten historical count/order tests. The repair validates the new owner before additive exclusion and preserves every old inventory hash, with twelve negative mutation cases. No wholesale assertion relaxation.
- **Reading CI synchronization:** an earlier `candidate / tail` job failed with an offscreen first-unseen anchor. Controlled delayed-frame tests reproduce the exact offset on both immutable baseline and feature revisions. Waiting for actual cover rendering and the appended message fixes both without changing the scroll assertion, tolerance or timeout. This is an inherited fixture synchronization gap, not a demonstrated feature regression. Original CI lacks a frame trace; local ARM64 and CI x64 environments differ, so exact original scheduling is not claimed.
- **Visual title compression:** later direct image delivery revealed that long workspace paths compressed child titles despite passing behavior tests. A single-column grid puts the title above secondary metadata; raw snapshot revisions moved into keyboard-operable details. Three source-linked synthetic visual cases and the final 17-case real-host run cover readability and focus clearance. Injecting the old inline-flex style reproduced 5–6-line titles and failed the new assertion.
- **Managed runner setup:** its installer selected Python 3.12 for a runner requiring 3.13. The attempt was reconciled with no disposable resources remaining. Maintained project environments were used instead; managed-runner qualification is not claimed.

## Limits

Evidence covers source, synthetic client peers and a real isolated host/built-browser pairing. It does not establish published package installation, release-channel adoption, user-history migration, or live provider execution. Unknown provenance remains visible; it is not inferred. Native workers remain non-writable even when displayed as primary.

Initial file-image reads supplied no pixels. Later direct app image delivery succeeded: both the implementation owner and manager inspected corrected desktop and narrow screenshots, confirming readable one-line child titles, wrapped paths and compact snapshot details. The real-host captures include local host/path details and remain private; synthetic long-path images are separately retained. This is targeted visual acceptance, not a claim about every scroll position or appearance. CI runs and required review status remain authoritative in the linked PRs. Nothing was merged into main or deployed to a running installation.
