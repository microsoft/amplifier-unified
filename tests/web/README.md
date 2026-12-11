# Unified web integration checks

This directory owns checks that need Unified's host, Python fixtures, canonical
shared-input producer, release assembly or examples. Its package and lock contain
explicit test tools. Browser source, client units, synthetic client-only journeys
and production build dependencies belong to
[amplifier-client-web](https://github.com/microsoft/amplifier-client-web).
See [component ownership and assembly](../../components/README.md).

From the Unified root, in the owned test environment:

```sh
python scripts/web_client_build.py prepare
npm ci --prefix .build/web-client
npm ci --prefix tests/web
npm test --prefix tests/web
python scripts/web_client_build.py build
npm run test:shell-browser --prefix tests/web
```

`npm test` here runs the host integration/producer unit files, not every browser
journey. Client units use `npm test --prefix .build/web-client`; built-asset checks
use `npm run test:artifact-assets --prefix .build/web-client` after building.
Select checks for changed behavior under the existing release policy. A command
listed here is not a record that it passed on the current source.

[browser-checks.json](browser-checks.json) is the host browser registry. The normal
runner composes it with the selected client's own registry:

```sh
python scripts/browser_check_runner.py --plan tests/web/browser-checks.json --output /owned/evidence/browser-checks
```

Host scripts run from the Unified root and client scripts from `.build/web-client`, unless a row explicitly
selects its working directory. Use the runner's help for modes, time budgets and coverage initialization;
it retains both registry identities in evidence. `--part K/N` runs one share of the
plan; the nightly runs the full plan as four such parts in parallel jobs.
Named host journeys are also available through this directory's package scripts.

The fourteen `journey-*` scenarios cover complete everyday tasks, from first
start and chatting through shared work, settings, data protection and recovery.
They run as separate items in this same nightly/manual plan, before the existing
detail checks. Each uses the production host and selected client with synthetic
fixture state. Its result names the completed steps and failed step; failures
retain `failure.png` and `failure-outline.txt` in that journey's artifact folder.
Run one directly with `node tests/web/journey-<name>-browser.mjs` after the client
is built. These checks add coverage; they do not replace existing checks or add
a pull-request or publication gate. Known product failures remain named debts
under the same nightly comparison rules below.

[readiness-checks.json](readiness-checks.json) and
[readiness-after-install-checks.json](readiness-after-install-checks.json) are the
readiness lane's two plans for the same runner. They are read as they are, with no
client registry added. Each row gives its script its own evidence folder. A new
readiness script is a new row in one of them.

The nightly lanes compare each result with
[../nightly-known-failures.json](../nightly-known-failures.json). When you repair a
script that is named there, remove its name in the same change. The rule is in the
[release guide](../../docs/validation/release-qualification.md).

The opt-in `--app004-qualification` appends the fixed chat-reference units and
deliberate reload check. [The feature validator](chat_reference_qualification.py)
defines the expected cases and reads evidence from the browser journey.

Fixtures use synthetic state and an owned Python interpreter selected through
`fixture-python.mjs`; install matching Playwright Chromium or reuse the matching
owned browser cache. Preserve fixture lifecycle, cancellation and cleanup helpers
rather than starting a shared application. Renderer checks use the selected
client's dependency tree, not a second production dependency owner. Shared generic
helpers keep one implementation with injected test-framework facades.

A scenario ends cleanly also when a step fails. Wait for a fixture process to
end before the scenario ends: sending the signal is not enough, because a failed
step ends Node at once and the runner then has to stop the fixture. Give a page
call that can stay unanswered its own time limit, shorter than the runner's, so
that the scenario writes its failure evidence itself. The nightly comparison
counts a process that the runner stopped, and a scenario that the runner ended at
its time limit, as failures even for a named known failure
([rules](../../docs/validation/release-qualification.md)).

Current source inspection belongs in the canonical client repository or its exact
selected `.build/web-client` preparation. The latter is disposable input, not an
authoring location. Keep saved historical results bound
to their original paths and sources. After review, remove unneeded owned fixtures,
outputs and dependencies while retaining finite evidence and recoverable changes.
