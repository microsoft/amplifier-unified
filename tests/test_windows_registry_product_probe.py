"""Product qualification must use exact installed policy and unchanged inputs."""
import copy
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import tomllib

import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import windows_registry_product_probe as probe
import windows_retained_dependency_delivery as retained
from amplifier_web import runtime_registry_updates as registry,runtime_environment as environments


def test_restore_only_product_generated_pin_roundtrips_exact_retained_manifest():
    content=(retained.FIXTURE/'pyproject.toml').read_bytes()
    restored=probe.without_candidate_pin(content,registry,environments)
    before=tomllib.loads(content.decode());after=tomllib.loads(restored.decode())
    expected=copy.deepcopy(before);expected['tool']['uv']['override-dependencies'].remove('amplifier-core==2.0.2')
    assert after==expected
    regenerated,policy=registry.prepare_manifest(restored,[{'package':'amplifier-core','registryManaged':True,
          'current':'2.0.2','registry':registry.INDEX,'minimumVersion':'2.0.2'}],[])
    assert regenerated==content
    assert policy['amplifier-core']['version']=='2.0.2'


@pytest.mark.parametrize('replacement',['amplifier-core==2.0.3','amplifier-core>=2.0.2','amplifier-core @ https://example.invalid/core.whl'])
def test_authored_or_different_pin_is_never_removed(replacement):
    content=(retained.FIXTURE/'pyproject.toml').read_bytes().replace(b'amplifier-core==2.0.2',replacement.encode())
    with pytest.raises(ValueError,match='retained checked Core pin'):
        probe.without_candidate_pin(content,registry,environments)


def test_probe_launches_selected_installed_app_in_isolated_mode(monkeypatch,tmp_path):
    calls=[];monkeypatch.setattr(retained.base,'run',lambda argv,**kwargs:calls.append((argv,kwargs)))
    retained.product_probe('exact-new-app-python','lock',fixture=tmp_path/'fixture',project=tmp_path/'worker',
          output=tmp_path/'receipt',previous_wheel=tmp_path/'old.whl',source='a'*40,env={'UV_NO_INDEX':'1'})
    argv,kwargs=calls[0]
    assert argv[:3]==['exact-new-app-python','-B','-I']
    assert argv[4]=='lock' and argv[-2:]==['--source','a'*40]
    assert kwargs['env']=={'UV_NO_INDEX':'1'}
    assert 'PYTHONPATH' not in kwargs['env']


def prior(tmp_path,monkeypatch):
    root=tmp_path/'artifact';root.mkdir();delivery=root/'delivery';delivery.mkdir()
    old=delivery/'amplifier_unified-0.137.1-py3-none-any.whl';old.write_bytes(b'original qualified app')
    dep=delivery/'dep.whl';dep.write_bytes(b'original dependency')
    q={'ok':True,'kind':'retained-profile-supplement','producerSource':retained.SUPPLEMENT['producerSource'],
       'files':{p.name:retained.base.digest(p) for p in (old,dep)}}
    path=root/'qualification.json';path.write_text(json.dumps(q))
    monkeypatch.setattr(retained,'SUPPLEMENT',{**retained.SUPPLEMENT,'qualificationSha256':retained.base.digest(path)})
    oldmeta=SimpleNamespace(path=old,requirements=['same>=1'],requires_python='>=3.13',extras=frozenset())
    monkeypatch.setattr(retained,'read_wheel',lambda _:oldmeta)
    monkeypatch.setattr(retained.base,'wheel_runtime',lambda _:'exact original worker declaration')
    new=tmp_path/'amplifier_unified-0.137.2-py3-none-any.whl';new.write_bytes(b'exact new app')
    candidate=SimpleNamespace(path=new,requirements=['same>=1'],requires_python='>=3.13',extras=frozenset())
    return root,delivery,candidate


def test_new_wheel_reuses_only_unchanged_qualified_dependency_set(tmp_path,monkeypatch):
    root,old,candidate=prior(tmp_path,monkeypatch);destination=tmp_path/'new'
    proof,previous=retained.reuse_supplement(root,destination,candidate)
    assert previous.name=='amplifier_unified-0.137.1-py3-none-any.whl'
    assert (destination/candidate.path.name).read_bytes()==b'exact new app'
    assert all((destination/name).read_bytes()==(old/name).read_bytes() for name in proof['files'])


@pytest.mark.parametrize('changed',['dependencies','python','extras','worker'])
def test_changed_runtime_requirements_need_new_closure_before_effects(tmp_path,monkeypatch,changed):
    root,old,candidate=prior(tmp_path,monkeypatch);destination=tmp_path/'new'
    if changed=='dependencies':candidate.requirements=['new-dependency>=2']
    elif changed=='python':candidate.requires_python='>=3.14'
    elif changed=='extras':candidate.extras=frozenset(['new'])
    else:monkeypatch.setattr(retained.base,'wheel_runtime',lambda path:'new' if path==candidate.path else 'old')
    with pytest.raises(ValueError,match='separately acquired'):
        retained.reuse_supplement(root,destination,candidate)
    assert not destination.exists()


def test_changed_original_artifact_rejected_before_new_product_install(tmp_path,monkeypatch):
    root,old,candidate=prior(tmp_path,monkeypatch)
    (old/'dep.whl').write_bytes(b'changed')
    with pytest.raises(ValueError,match='inventory'):
        retained.reuse_supplement(root,tmp_path/'new',candidate)
