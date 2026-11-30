# Published updater compatibility

Unified 0.136.3 and earlier embed their candidate health checks in the *running*
application. Those checks import names from the retired control packages before
adopting an update. Removing the names made an otherwise healthy 0.137.0 package
impossible to adopt through those updaters.

This directory retains only unavailable import entry points. Real calls fail
with Amplifier Reach migration guidance. It provides no control implementation,
tool registration, permissions, or background service. Computers uses Amplifier
Reach exclusively.

Older optional-browser installations still need the deprecated `managed-browser`
dependency alias and a real isolated blank-browser launch for their original
updater. The `native-desktop` alias adds no dependency. Neither appears in current
feature selection, and the next normal update no longer carries either extra.
Original qualification records remain intact; only comparison with current
features excludes the two retired names. Unknown extras and changed source,
artifact or dependency identities still fail validation.

`tests/fixtures/update_probe_01363.py` is the unchanged probe from published
commit `8054cfe27b15feb3b824292e559f5a3827461634`; its SHA256 is
`cf2ee372230aca5b072abb184f9f4523776953e23488942512c155553a11bdb0`.
Publication and installed-package smoke run it outside the source checkout
against the new wheel, alongside that wheel's current health check. Do not
rewrite the fixture or patch live installations to make an upgrade pass.
