"""Observe the installed native entry without changing its decisions or errors.

Only the disposable runner's synthetic installation is accepted. The normal
consumer module still parses its arguments and chooses the launch operation.
Finite exception evidence stays in the qualification artifact, not product UI.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import runpy
import sys
import threading


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true':
        raise RuntimeError('This entry observer belongs to the disposable Windows runner')
    from amplifier_web.windows_consumer_payload import installation
    root, _ = installation(args.root)
    installed_module = importlib.util.find_spec('amplifier_web.windows_consumer').origin
    if Path(sys.prefix) != root / 'host/python':
        raise RuntimeError('The observer requires this installed private interpreter')
    observed = []

    def trace(frame, event, value):
        if event == 'exception' and frame.f_globals.get('__name__', '').startswith('amplifier_web.'):
            kind, error, _ = value
            if isinstance(error, (ValueError, RuntimeError, PermissionError)):
                item = {'type': kind.__name__, 'detail': str(error)[:500],
                        'file': Path(frame.f_code.co_filename).name,
                        'function': frame.f_code.co_name, 'line': frame.f_lineno}
                # These commands operate only on this runner's synthetic
                # installation. The existing process owner already redacts and
                # bounds stderr; retain its evidence before the fixture removes
                # the owned installation, rather than losing the actual cause.
                details = getattr(error, 'local_command_details', None)
                if isinstance(details, list):
                    item['commandDetails'] = details[:2]
                if not observed or item != observed[-1]:
                    observed.append(item)
                    del observed[:-24]
        return trace

    previous, previous_threads = sys.gettrace(), threading.gettrace()
    sys.argv = ['amplifier_web.windows_consumer', '--root', str(root), '--no-open']
    try:
        sys.settrace(trace)
        threading.settrace(trace)
        runpy.run_module('amplifier_web.windows_consumer', run_name='__main__')
    finally:
        sys.settrace(previous)
        threading.settrace(previous_threads)
        args.output.write_text(json.dumps({'installedModule': installed_module,
                                          'exceptions': observed}, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
