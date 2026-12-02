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
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from amplifier_web import consumer_bundles, consumer_composition, release_channels


RUNNERS = {'linux-x86_64': 'ubuntu-24.04', 'linux-aarch64': 'ubuntu-24.04-arm',
           'windows-x86_64': 'windows-2025', 'windows-aarch64': 'windows-11-arm',
           'darwin-x86_64': 'macos-15-intel', 'darwin-aarch64': 'macos-15'}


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


def public_recipe(artifact, target, read):
    artifact = consumer_composition.validate_artifact(artifact)
    if artifact['size'] > release_channels.MAX_METADATA:
        raise ValueError('The release recipe exceeds its size limit.')
    raw = read(artifact['url'])
    if len(raw) != artifact['size'] or hashlib.sha256(raw).hexdigest() != artifact['sha256']:
        raise ValueError('The public recipe differs from the selected release.')
    return consumer_composition.validate_recipe(release_channels.decode(raw), target=target)


def matrix_selection(*, version=None, revision=None, artifact=None, target=None,
                     root=Path(__file__).resolve().parents[1], read=release_channels.read_public):
    """Freeze Experimental once, or retain one exact diagnostic selection."""
    catalog_sha = None
    if version or revision:
        if (artifact is not None or not isinstance(version, str)
                or re.fullmatch(r'\d+\.\d+\.\d+', version) is None
                or not isinstance(revision, str) or re.fullmatch(r'[0-9a-f]{40}', revision) is None):
            raise ValueError('Select one composed release version and revision, or one exact recipe.')
        if subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip() != revision:
            raise ValueError('Release target declarations must come from the selected application revision.')
        from scripts.consumer_release_handoff import delivery_policy
        targets, _ = delivery_policy(root)
        if not targets or targets - RUNNERS.keys():
            raise ValueError('The declared release targets need native smoke runners.')
        captured = read(release_channels.CATALOG_URL)
        catalog_sha = hashlib.sha256(captured).hexdigest()

        def captured_read(url):
            return captured if url == release_channels.CATALOG_URL else read(url)

        selections = [release_channels.resolve('experimental', platform_target=selected, read=captured_read)
                      for selected in sorted(targets)]
    else:
        if target not in RUNNERS:
            raise ValueError('Select a supported native smoke target.')
        artifact = consumer_composition.validate_artifact(artifact)
        selections = [{'artifact': artifact, 'recipe': public_recipe(artifact, target, read)}]
        version, revision = (selections[0]['recipe'][key] for key in ('version', 'revision'))
    application = selections[0]['recipe']['application']
    rows = []
    for selection in selections:
        recipe, selected = selection['recipe'], selection['artifact']
        if (recipe['version'] != version or recipe['revision'] != revision
                or recipe['application'] != application):
            raise ValueError('Every selected platform must use the requested application release.')
        rows.append({'target': recipe['target'], 'runner': RUNNERS[recipe['target']],
                     'recipe_url': selected['url'], 'recipe_sha256': selected['sha256'],
                     'recipe_size': selected['size']})
    return {'version': version, 'revision': revision, 'catalogSha256': catalog_sha,
            'matrix': {'include': rows}}


def smoke(artifact, *, read=release_channels.read_public, fetch=release_channels.fetch,
          execute=subprocess.run, native_target=release_channels.target):
    artifact = consumer_composition.validate_artifact(artifact)
    started = time.monotonic()
    recipe = public_recipe(artifact, native_target(), read)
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
    parser.add_argument('--recipe-url')
    parser.add_argument('--recipe-sha256')
    parser.add_argument('--recipe-size', type=int)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--matrix-version')
    parser.add_argument('--matrix-revision')
    parser.add_argument('--matrix-output', type=Path, help='Append the captured native matrix to GitHub outputs')
    parser.add_argument('--target', choices=RUNNERS)
    args = parser.parse_args(argv)
    artifact = ({'url': args.recipe_url, 'sha256': args.recipe_sha256, 'size': args.recipe_size}
                if args.recipe_url or args.recipe_sha256 or args.recipe_size is not None else None)
    if args.matrix_output is not None:
        if args.output is not None:
            parser.error('Choose matrix selection or native package smoke.')
        selection = matrix_selection(version=args.matrix_version, revision=args.matrix_revision,
                                     artifact=artifact, target=args.target)
        with args.matrix_output.open('a', encoding='utf-8') as stream:
            stream.write('matrix=' + json.dumps(selection['matrix'], separators=(',', ':')) + '\n')
        print(json.dumps(selection, sort_keys=True))
        return
    if args.output is None or artifact is None or args.matrix_version or args.matrix_revision or args.target:
        parser.error('Native package smoke requires an exact recipe and an output file.')
    # Do not execute another smoke after an uncertain run over the same receipt.
    with args.output.open('x', encoding='utf-8') as stream:
        result = {'schemaVersion': 1, 'scope': 'public-composed-package', 'status': 'failed',
                  'recipeSha256': args.recipe_sha256}
        try:
            result = smoke(artifact)
        except Exception as error:
            result['errorType'] = type(error).__name__
            raise
        finally:
            stream.write(json.dumps(result, sort_keys=True, indent=2) + '\n')
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
