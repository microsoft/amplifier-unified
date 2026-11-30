"""Import compatibility for the health probe embedded in older Unified hosts.

Those hosts import this name and check that it is callable before adopting a
new package. No browser implementation, agent tool, or dependency is retained.
"""


def observation_for(*args, **kwargs):
    """The retired browser API cannot control a browser."""
    raise RuntimeError("Built-in browser control was removed. Use Amplifier Reach through Computers.")
