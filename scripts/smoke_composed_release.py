#!/usr/bin/env python3
"""Check exact public channel packages on their native OS, without installing a service.

This is package smoke, not native setup, browser trust or a real model response.
It uses the same anonymous download and composition owners as the installer.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from amplifier_web import consumer_bundles, consumer_composition, release_channels


PROBE = '''import json,sys
from pathlib import Path
from amplifier_web.consumer_runtime import load_runtime
runtime=load_runtime(Path(sys.argv[1]),expected_sha256=sys.argv[2])
from amplifier_web.consumer_updates import installed_graph
assert installed_graph(runtime)
from amplifier_web.app_updates import PROBE
sys.argv=[sys.argv[0],*runtime.manifest.get('features',[])]
exec(PROBE)
'''


def smoke(artifact, *, read=release_channels.read_public, fetch=release_channels.fetch,
          execute=subprocess.run, native_target=release_channels.target):
    artifact = consumer_composition.validate_artifact(artifact)
    if artifact['size'] > release_channels.MAX_METADATA:
        raise ValueError('The release recipe exceeds its size limit.')
    started = time.monotonic()
    raw = read(artifact['url'])
    if len(raw) != artifact['size'] or hashlib.sha256(raw).hexdigest() != artifact['sha256']:
        raise ValueError('The public recipe differs from the selected release.')
    recipe = consumer_composition.validate_recipe(release_channels.decode(raw), target=native_target())
    result = {'schemaVersion': 1, 'scope': 'public-composed-package', 'status': 'failed',
              'recipeSha256': artifact['sha256'], 'recipe': artifact,
              **{key: recipe[key] for key in ('version', 'revision', 'target', 'sequence')},
              'checks': {}, 'timings': {}}
    with tempfile.TemporaryDirectory(prefix='amplifier-public-smoke-') as temporary:
        root = Path(temporary).resolve()
        inputs = release_channels.download(recipe, root / 'inputs', fetch_asset=fetch)
        result['timings']['downloadSeconds'] = round(time.monotonic() - started, 3)
        began = time.monotonic()
        composed = consumer_composition.compose(inputs / 'application.zip', inputs / 'runtime.zip',
            inputs / 'manifest.json', root / 'payload', recipe=recipe)
        result['checks']['publicBytes'] = True
        result['checks']['completeInventory'] = True
        result['timings']['composeSeconds'] = round(time.monotonic() - began, 3)
        # No host, account, trust store or model is created. Keep import-time
        # state under this operation, even if the caller has an active app.
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith('AMPLIFIER_') and key != 'PYTHONPATH'}
        environment.update(AMPLIFIER_HOME=str(root / 'state'), AMPLIFIER_SHARED_HOME=str(root / 'shared'),
                           AMPLIFIER_CONSUMER_BUNDLE=composed['directory'],
                           AMPLIFIER_CONSUMER_BUNDLE_SHA256=recipe['manifest']['sha256'],
                           PYTHONDONTWRITEBYTECODE='1')
        began = time.monotonic()
        completed = execute([composed['python'], '-B', '-I', '-c', PROBE,
                             composed['directory'], recipe['manifest']['sha256']],
                            cwd=root, env=environment, capture_output=True, text=True, timeout=90,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        # Only the canonical closed-facts probe result is retained. Never save
        # arbitrary subprocess output, environment, paths or credentials.
        marker = 'AMPLIFIER_UPDATE_PROBE='
        rows = [line[len(marker):] for line in completed.stdout.splitlines() if line.startswith(marker)]
        if completed.returncode or len(rows) != 1 or len(rows[0]) > 16 * 1024:
            raise RuntimeError('The public package did not pass its installed import check.')
        facts = release_channels.decode(rows[0].encode())
        if (not isinstance(facts, dict) or facts.get('ok') is not True
                or facts.get('version') != recipe['version'] or facts.get('isolated') is not True
                or facts.get('packageInEnvironment') is not True or facts.get('frontendPresent') is not True
                or facts.get('loginAvailable') is not True or facts.get('workerImportsAvailable') is not True):
            raise RuntimeError('The installed import result does not match the selected package.')
        result['checks']['nativeImports'] = True
        result['checks']['workerImports'] = True
        consumer_bundles.validate_bundle(Path(composed['directory']),
            expected_sha256=recipe['manifest']['sha256'], target=recipe['target'])
        result['checks']['payloadUnchanged'] = True
        result['timings']['probeSeconds'] = round(time.monotonic() - began, 3)
    result.update(status='passed', temporaryFilesRemoved=True)
    result['timings']['totalSeconds'] = round(time.monotonic() - started, 3)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recipe-url', required=True)
    parser.add_argument('--recipe-sha256', required=True)
    parser.add_argument('--recipe-size', required=True, type=int)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    # Do not execute another smoke after an uncertain run over the same receipt.
    with args.output.open('x', encoding='utf-8') as stream:
        result = {'schemaVersion': 1, 'scope': 'public-composed-package', 'status': 'failed',
                  'recipeSha256': args.recipe_sha256}
        try:
            result = smoke({'url': args.recipe_url, 'sha256': args.recipe_sha256, 'size': args.recipe_size})
        except Exception as error:
            result['errorType'] = type(error).__name__
            raise
        finally:
            stream.write(json.dumps(result, sort_keys=True, indent=2) + '\n')
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
