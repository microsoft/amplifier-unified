"""The supplemental qualification must retain the actual configured profile."""
import copy
import json
from pathlib import Path
import shutil
import sys
import tomllib
from types import SimpleNamespace

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import windows_retained_dependency_delivery as retained


def test_actual_fixture_preserves_universal_python_and_all_configured_groups():
    receipt, project, lock, bindings, commands = retained.read_fixture(retained.FIXTURE)
    assert retained.base.digest(retained.FIXTURE/'pyproject.toml') == receipt['original']['pyprojectSha256']
    assert project['project']['requires-python'] == '>=3.13'
    assert project['tool']['uv']['default-groups'] == ['unified-managed-runtime']
    assert len(bindings) == 37
    assert any('hooks-streaming-ui' in value for value in project['dependency-groups']['unified-managed-runtime'])
    assert any('context-managed@main' in value for value in project['dependency-groups']['unified-managed-runtime'])
    assert len(commands['upgradeRefreshPackages']) == 10
    assert any('pyobjc' in p['name'] for p in lock['package'])


def test_actual_canonical_commands_preserve_selectors_and_default_group():
    *_, commands = retained.read_fixture(retained.FIXTURE)
    lock = list(map(str, retained.lock_command('uv', Path('worker'), commands)))
    expected = [value.replace('<owned-candidate>', 'worker') for value in commands['lockArgv']]
    assert lock == expected
    assert list(map(str, retained.sync_command('uv', Path('worker')))) == [value.replace('<owned-candidate>', 'worker') for value in commands['syncArgv']]
    assert '--all-packages' not in lock and '--locked' not in lock


@pytest.mark.parametrize('bad', ['../outside', '/outside', 'C:/private', 'retained-sources/../bad', 'a\\b', 'a//b', './a'])
def test_retained_path_escape_refused(bad):
    with pytest.raises(ValueError):
        retained.relative(bad)


def test_unbound_directory_fails_before_source_acquisition(tmp_path):
    shutil.copytree(retained.FIXTURE, tmp_path/'fixture')
    fixture=tmp_path/'fixture'
    path=fixture/'retained-source-bindings.json'
    document=json.loads(path.read_bytes());document['bindings'].pop();path.write_text(json.dumps(document))
    receipt=json.loads((fixture/'input-receipt.json').read_bytes())
    receipt['files'][path.name]=retained.base.digest(path)
    (fixture/'input-receipt.json').write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match='exactly one original'):
        retained.read_fixture(fixture)


def test_prepare_keeps_original_inputs_and_reuses_exact_shared_checkout(tmp_path, monkeypatch):
    fixture=tmp_path/'fixture';fixture.mkdir()
    (fixture/'pyproject.toml').write_bytes(b'original manifest')
    (fixture/'uv.lock').write_bytes(b'original registry lock')
    checkout=tmp_path/'source';(checkout/'modules/a').mkdir(parents=True);(checkout/'modules/b').mkdir()
    for name in ('a','b'):
        (checkout/'modules'/name/'pyproject.toml').write_text('[project]\nname="'+name+'"\n')
    calls=[]
    monkeypatch.setattr(retained,'acquire_checkout',lambda *args: calls.append(args) or checkout)
    monkeypatch.setattr(retained.base,'run',lambda *a,**k:'a'*40+'\n')
    bindings=[{'repository':'https://github.com/microsoft/example','revision':'a'*40,
               'checkout':'retained-sources/example-'+ 'a'*40,
               'directory':'retained-sources/example-'+ 'a'*40+'/modules/'+name} for name in ('a','b')]
    target=tmp_path/'target'
    retained.prepare_project(fixture,target,bindings,tmp_path/'cache')
    assert len(calls)==1
    assert (target/'pyproject.toml').read_bytes()==b'original manifest'
    assert (target/'uv.lock').read_bytes()==b'original registry lock'
    assert all((target/row['directory']/'pyproject.toml').is_file() for row in bindings)


def test_declared_managed_requirements_cannot_disappear_from_installed_proof():
    project={'project':{'dependencies':['base>=1']},'tool':{'uv':{'default-groups':['saved']}},
             'dependency-groups':{'saved':['retained-hook @ git+https://github.com/microsoft/hook@main']}}
    with pytest.raises(ValueError, match='retained-hook'):
        retained.verify_installed(project,[{'name':'base','version':'1'}])
    assert retained.verify_installed(project,[{'name':'base','version':'1'},{'name':'retained-hook','version':'2'}]) == ['base','retained-hook']


def test_source_changed_between_lock_phases_is_observable():
    lock={'package':[{'name':'context','source':{'git':'https://github.com/microsoft/context?rev=main#'+'a'*40}}]}
    changed=copy.deepcopy(lock);changed['package'][0]['source']['git']=changed['package'][0]['source']['git'][:-40]+'b'*40
    assert retained.git_identities(lock) != retained.git_identities(changed)
    with pytest.raises(ValueError,match='different accepted'):
        retained.verify_selected(changed,{'context':'a'*40})


def test_supplement_never_overwrites_base_bytes(tmp_path):
    source=tmp_path/'source';source.mkdir();dest=tmp_path/'dest';dest.mkdir()
    (source/'backend.whl').write_bytes(b'new')
    (dest/'backend.whl').write_bytes(b'old')
    with pytest.raises(ValueError,match='replace different'):
        retained.merge_files(source,dest)
    assert (dest/'backend.whl').read_bytes()==b'old'


def test_windows_git_checkout_preserves_hash_bound_original_bytes(tmp_path):
    import subprocess
    root=Path(__file__).resolve().parents[1]
    files=subprocess.check_output(['git','ls-files','tests/fixtures/retained_windows_runtime'],cwd=root,text=True).splitlines()
    subprocess.run(['git','-c','core.autocrlf=true','checkout-index','--prefix',str(tmp_path)+'/', '--stdin'],
                   cwd=root,input='\n'.join(files)+'\n',text=True,check=True)
    for name in files:
        assert (tmp_path/name).read_bytes()==(root/name).read_bytes(), name
    retained.read_fixture(tmp_path/'tests/fixtures/retained_windows_runtime')
