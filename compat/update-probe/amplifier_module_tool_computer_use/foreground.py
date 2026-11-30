"""Import compatibility for the native-desktop check in published updaters."""


class ForegroundUnavailable(RuntimeError):
    """The former native observer is unavailable; use Amplifier Reach."""


def local_observer(*args, **kwargs):
    """Never capture a screen or construct the retired observer."""
    raise ForegroundUnavailable(
        "Built-in native observation was removed. Use Amplifier Reach through Computers."
    )
