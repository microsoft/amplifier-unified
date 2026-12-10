# Focused thread navigation: validation record

Scope: opt-in web-client navigation and passive subordinate previews. This is source and isolated host/browser evidence, not an application release or live adoption.

- Host review: [Unified #2848](https://github.com/microsoft/amplifier-unified/pull/2848).
- Client review: [Web client #198](https://github.com/microsoft/amplifier-client-web/pull/198).
- Design and epics: [focused thread navigation](../design/focused-thread-navigation.md).
- Wire: [focused thread navigation](../clients/live-sessions.md#focused-thread-navigation).

## Source and artifact identity

Host base: `5b4b5258b0a7a6871da6008201b637d3f5eede93`. Feature source `5ee0cb602bac4cbeb227687173b39ababbe6b9c5`, corrective source `8f6f5e62dc35dcd035ce9af7d3aff76b164dc657`, and native-worker regression `a068f08e2e22bf600993ddb0f632ef06e80f99a0` were integrated as `3bcdfd3`, `13ca06c`, and `6675689` respectively.

The real-host browser journey exercised client `3c717643a249aea46d83311b52d26f6210cd988b` with host runtime source matching `8f6f5e6`. Final selected client `61ded0480351f4d8434af503c8e6db617daf7300` preserves a later accepted upstream test fix and has the identical production-input digest:

`413a26e98dd018b43ba6cd1284deade18d217930ebfec5d25c8224fda6daa49d`

Build ID: `6b8bae60c3e380ff`. Canonical prepare/build/verify and three built-asset checks passed. All 316 production/static files are byte-identical between the tested and final selections; only the separate `client-component.json` source-provenance record changed. Final component SHA-256:

`13f81f5867ce440e8bec58106fa09f51af16a73b2a72d926b6654c7f2be00dee`

The manager imported the exact output through `frontend_build_artifact.py create --static-directory`, `verify`, and `apply`, then `web_client_build.py verify`. The transfer verified 317 files against the manager's clean selected source. These tools establish byte/source provenance, not independent behavioral qualification. No generated assets were hand-authored.

A subsequent client-only test correction, `93f79fa` (integrated as `854bb26`), changes no production inputs. It is present in the client PR but not claimed as part of selected `61ded04` test source.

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
| Full-main synthetic browser journey | 25 cases passed; ten receipt source hashes match `22f4d7f` and the relevant final source. Source stability and browser/server cleanup passed. |
| Actual host HTTP/SSE plus built browser | 15 cases passed with synthetic saved sessions, zero runtime starts/sends/stops, no off-origin requests or page errors, and fixture exit 0. |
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

The final test fixture/journey hashes match the successful run. The retained successful result SHA-256 is `46a341b00d92c57d15f2105d9ef8926e374f4730d5dacbfcd401022561829502`.

## Failures found and disposition

- **Quadratic parent resolution:** the first host candidate did all-pairs work over unrelated history. At 100/1,000/3,000 unrelated workers, an independent navigation probe used 629k/56.669M/>500M SQLite VM instructions. Exact-ID/unique-alias joins reduced that to 83k/798k/2.386M, with identical rows. Full navigation aggregation is near-linear, not constant time; fixed-subtree reads are tested separately.
- **Relationship cache invalidation:** changing only a worker's native project could retain old parent attention and page witnesses. The semantic witness now includes native project; cached/fresh parent results agree and an old page is rejected with 409.
- **Client attention and manual placement:** attention badges initially opened an unrelated first page, and automatic display reset could lose manual subordination. Separate attention-filtered branches, explicit retained-parent reversal and a distinct original-display action correct these. Subsequent same-parent re-click and last-page keyboard-focus regressions are covered by the 25-case journey.
- **Real-host response mismatch:** the initial pair failed Search/Recent/Pinned because the client required legacy fields that focused host pages omit. The corrected consumers retain focused-mode and resource-wrapper witnesses. Failed results remain retained; the later full pair passed. An intermediate selector failure targeted a hidden layout button; the corrected test requires one visible result with exact identity, title and lineage.
- **Registry integration:** adding the host journey invalidated ten historical count/order tests. The repair validates the new owner before additive exclusion and preserves every old inventory hash, with twelve negative mutation cases. No wholesale assertion relaxation.
- **Reading CI synchronization:** an earlier `candidate / tail` job failed with an offscreen first-unseen anchor. Controlled delayed-frame tests reproduce the exact offset on both immutable baseline and feature revisions. Waiting for actual cover rendering and the appended message fixes both without changing the scroll assertion, tolerance or timeout. This is an inherited fixture synchronization gap, not a demonstrated feature regression. Original CI lacks a frame trace; local ARM64 and CI x64 environments differ, so exact original scheduling is not claimed.
- **Managed runner setup:** its installer selected Python 3.12 for a runner requiring 3.13. The attempt was reconciled with no disposable resources remaining. Maintained project environments were used instead; managed-runner qualification is not claimed.

## Limits

Evidence covers source, synthetic client peers and a real isolated host/built-browser pairing. It does not establish published package installation, release-channel adoption, user-history migration, or live provider execution. Unknown provenance remains visible; it is not inferred. Native workers remain non-writable even when displayed as primary.

Screenshots are retained, but the session's image reader returned no pixels. DOM, geometry, focus and behavior assertions are verified; independent pixel-level visual acceptance is not claimed. CI runs and required review status remain authoritative in the linked PRs. Nothing was merged into main or deployed to a running installation.
