"""Prove a first-chat fixture is inside a distinct loopback-only namespace."""
import json
import os
import re
import subprocess


def prove(host_namespace=None, *, readlink=os.readlink, output=subprocess.check_output):
    # An ordinary user cannot always inspect root PID 1. In that case the
    # privileged fixture captures the original identity BEFORE unshare, then
    # passes that finite observation across the user boundary.
    original = host_namespace if host_namespace is not None else readlink('/proc/1/ns/net')
    current = readlink('/proc/self/ns/net')
    if not re.fullmatch(r'net:\[[0-9]+\]', original) or original == current:
        raise RuntimeError('Run only inside a dedicated Linux network namespace')
    interfaces = json.loads(output(['ip', '-j', 'link', 'show'], text=True))
    if not interfaces or any(row['ifname'] != 'lo' for row in interfaces):
        raise RuntimeError('The first-chat namespace must contain only loopback')
    return 'linux-loopback-network-namespace'
