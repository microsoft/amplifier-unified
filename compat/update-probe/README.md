# Published updater compatibility

Unified 0.136.3 and earlier embed their candidate health checks in the *running*
application. Those checks import names from the retired control packages before
adopting an update. Removing the names made an otherwise healthy 0.137.0 package
impossible to adopt through those updaters.

This directory retains only unavailable import entry points. Real calls fail
with Amplifier Reach migration guidance. It provides no control implementation,
tool registration, permissions, or background service. Computers uses Amplifier
Reach exclusively.

`tests/fixtures/update_probe_01363.py` is the unchanged probe from published
commit `8054cfe27b15feb3b824292e559f5a3827461634`; its SHA256 is
`cf2ee372230aca5b072abb184f9f4523776953e23488942512c155553a11bdb0`.
Publication and installed-package smoke run it outside the source checkout
against the new wheel, alongside that wheel's current health check. Do not
rewrite the fixture or patch live installations to make an upgrade pass.
