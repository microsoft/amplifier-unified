"""Canonical publisher migration and append-only failure/retry semantics."""
import copy
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
import platform_release as platform
import consumer_release_handoff as handoff
from test_release_automation import distributions, git, repository, release


@pytest.fixture
def channel(tmp_path):
    root = tmp_path / 'source'; root.mkdir()
    (root / 'pyproject.toml').write_text('[project]\nversion="2.0.0"\n'
        '[tool.amplifier.release]\nnative_delivery=true\n'
        'native_targets=["darwin-aarch64","windows-x86_64"]\nindependent_platforms=true\n')
    dist = root / 'dist'; dist.mkdir()
    version, source = '2.0.0', 'b' * 40
    for name in ('amplifier_unified-2.0.0-py3-none-any.whl', 'amplifier_unified-2.0.0.tar.gz'):
        (dist / name).write_bytes(name.encode())
    app = platform.application_asset(root, dist, version, source)[0]
    public = {p.name: p.read_bytes() for p in dist.iterdir()}
    public['SHA256SUMS'] = b'Original global application checksum bytes\n'
    bridge = {'schemaVersion': 1, 'kind': 'independent-platform-bridge', 'version': '1.0.0',
              'source': 'a' * 40, 'targets': ['darwin-aarch64', 'windows-x86_64']}
    old = {platform.BRIDGE: (json.dumps(bridge) + '\n').encode(), 'SHA256SUMS': b'complete old checksums',
           'amplifier_unified-1.0.0-py3-none-any.whl': b'bridge wheel', 'amplifier_unified-1.0.0.tar.gz': b'bridge source'}
    for target in bridge['targets']:
        for suffix in ('zip', 'manifest.json'):
            old[f'amplifier-unified-1.0.0-{target}.{suffix}'] = b'complete original'
    calls=[]; fail=[None]; paths=[]
    def metadata(tag, files):
        import hashlib
        return {'id': 123 if tag == 'v1.0.0' else 456, 'tag_name': tag, 'draft': False, 'prerelease': False,
                'assets': [{'name': n, 'size': len(b), 'digest': 'sha256:' + hashlib.sha256(b).hexdigest()}
                           for n,b in files.items()]}
    def run(*args, **kwargs):
        calls.append(args)
        if args[:3] == ('git','rev-parse','HEAD'):return source
        if args[:2] == ('git','ls-remote'):
            tag=args[3].split('/')[-1];return ('a'*40 if tag=='v1.0.0' else source)+'\trefs/tags/'+tag
        if args[:3] == ('gh','api','repos/example/app/releases/latest'):return json.dumps(metadata('v1.0.0',old))
        if args[:2] == ('gh','api') and '/123/assets?' in args[2]:
            page = int(args[2].split('&page=')[-1]) if '&page=' in args[2] else 1
            return json.dumps(metadata('v1.0.0',old)['assets'][(page-1)*100:page*100])
        if args[:2] == ('gh','api'):return json.dumps(metadata('v2.0.0',public))
        if args[:3] == ('gh','release','download'):
            files=old if args[3]=='v1.0.0' else public
            name=args[args.index('--pattern')+1];folder=Path(args[args.index('--dir')+1]);(folder/name).write_bytes(files[name]);return ''
        if args[:3] == ('gh','release','upload'):
            assert '--clobber' not in args
            destination=old if args[3]=='v1.0.0' else public
            path=Path(args[4]);assert path.name not in destination
            destination[path.name]=path.read_bytes()
            if fail[0]==path.name:raise RuntimeError('Unknown transport outcome after saved upload')
            return ''
        pytest.fail('Unexpected publisher operation: '+str(args[:3]))
    owner=SimpleNamespace(run=run,version_at=lambda root:version,verify_dist=lambda *a:None,
                          complete_host_assets=lambda *a:paths)
    def target(name):
        prefix=f'amplifier-unified-{version}-{name}'
        for suffix in ('zip','manifest.json'):
            p=dist/(prefix+'.'+suffix);p.write_bytes((name+suffix).encode());paths.append(p)
        row={'target':name,'archive':prefix+'.zip','manifest':prefix+'.manifest.json',
             'sha256':platform.sha(dist/(prefix+'.zip')),'manifestSha256':platform.sha(dist/(prefix+'.manifest.json'))}
        value={'schemaVersion':1,'kind':'platform-release','source':source,'version':version,
               'applicationWheelSha256':platform.sha(dist/'amplifier_unified-2.0.0-py3-none-any.whl'),'hosts':[row]}
        marker=platform.write_record(dist/platform.availability.platform_name(version,name),value);paths.append(marker)
        return marker
    return SimpleNamespace(root=root,dist=dist,source=source,public=public,old=old,bridge=bridge,
                           owner=owner,calls=calls,fail=fail,paths=paths,target=target,app=app)


def publish(c):
    return platform.publish(c.root,'example/app','v2.0.0',c.source,c.dist,owner=c.owner)


def test_late_mac_uploads_readiness_last_without_touching_windows_latest_or_global_sums(channel):
    c=channel;c.target('windows-x86_64');publish(c)
    old=dict(c.old);earlier=dict(c.public);c.calls.clear();c.paths.clear()
    marker=c.target('darwin-aarch64');result=publish(c)
    uploads=[call for call in c.calls if call[:3]==('gh','release','upload')]
    assert len(uploads)==4 and Path(uploads[-2][4]).name==marker.name
    assert Path(uploads[-1][4]).name==platform.availability.advertisement_name('2.0.0','darwin-aarch64')
    assert all(c.public[name]==raw for name,raw in earlier.items())
    assert all(c.old[name]==raw for name,raw in old.items())
    assert result['existingAssetsUnchanged'] is True
    assert not any(call[:3] in {('gh','release','edit'),('gh','release','delete')} for call in c.calls)


@pytest.mark.parametrize('phase',['payload','marker'])
def test_uncertain_original_upload_is_observed_and_never_replaced_on_resume(channel,phase):
    c=channel;marker=c.target('darwin-aarch64')
    original=c.paths[0] if phase=='payload' else marker
    c.fail[0]=original.name
    with pytest.raises(RuntimeError):publish(c)
    assert original.name in c.public
    if phase=='payload':assert marker.name not in c.public
    c.fail[0]=None;c.calls.clear();publish(c)
    assert not any(call[:3]==('gh','release','upload') and Path(call[4]).name==original.name for call in c.calls)
    c.calls.clear();publish(c)
    assert not any(call[:3]==('gh','release','upload') for call in c.calls)


def test_setup_can_follow_identical_previously_staged_runtime_without_reupload(channel):
    c = channel
    marker = c.target('windows-x86_64')
    runtime = {path.name: path.read_bytes() for path in c.paths if path != marker}
    c.public.update(runtime)  # Runtime URLs were required for the real Setup trial.
    setup = c.dist / 'AmplifierUnifiedSetup-2.0.0-windows-x64.exe'
    setup.write_bytes(b'MZ separately qualified Setup')
    c.paths.insert(-1, setup)
    result = publish(c)
    uploads = [Path(call[4]).name for call in c.calls if call[:3] == ('gh', 'release', 'upload')]
    assert uploads == [setup.name, marker.name,
                       platform.availability.advertisement_name('2.0.0', 'application'),
                       platform.availability.advertisement_name('2.0.0', 'windows-x86_64')]
    assert all(c.public[name] == raw for name, raw in runtime.items())
    assert result['existingAssetsUnchanged'] is True


@pytest.mark.parametrize('changed',['app','payload','marker'])
def test_changed_existing_bytes_refuse_before_any_upload(channel,changed):
    c=channel;marker=c.target('darwin-aarch64')
    name=c.app.name if changed=='app' else c.paths[0].name if changed=='payload' else marker.name
    c.public[name]=b'changed published bytes'
    with pytest.raises(ValueError,match='differs'):publish(c)
    assert not any(call[:3]==('gh','release','upload') for call in c.calls)


@pytest.mark.parametrize('change',['missing-proof','source','empty-targets','unknown-target','malformed-target',
                                  'missing-payload','duplicate'])
def test_missing_or_incomplete_bridge_refuses_before_mutation(channel,change):
    c=channel;c.target('windows-x86_64')
    if change=='missing-proof':del c.old[platform.BRIDGE]
    elif change=='missing-payload':del c.old['amplifier-unified-1.0.0-darwin-aarch64.zip']
    else:
        if change=='source':c.bridge['source']='c'*40
        elif change=='empty-targets':c.bridge['targets']=[]
        elif change=='unknown-target':c.bridge['targets']=['unimplemented-target']
        elif change=='malformed-target':c.bridge['targets']=[{}]
        else:c.bridge['targets'].append('windows-x86_64')
        c.old[platform.BRIDGE]=json.dumps(c.bridge).encode()
    with pytest.raises(ValueError):publish(c)
    assert not any(call[:3]==('gh','release','upload') for call in c.calls)


def test_only_complete_ordinary_publication_emits_bridge(channel):
    c=channel
    assert platform.bridge_asset(c.root,c.dist,'2.0.0',c.source)==[]
    p=c.root/'pyproject.toml';p.write_text(p.read_text().replace('independent_platforms=true','independent_platforms=false'))
    proof=c.dist/'complete-hosts.json'
    proof.write_text(json.dumps({'hosts':[{'target':'windows-x86_64'}]}))
    with pytest.raises(ValueError,match='every required'):platform.bridge_asset(c.root,c.dist,'2.0.0',c.source)
    proof.write_text(json.dumps({'hosts':[{'target':t} for t in c.bridge['targets']]}))
    result=platform.bridge_asset(c.root,c.dist,'2.0.0',c.source)
    assert json.loads(result[0].read_bytes())=={**c.bridge,'version':'2.0.0','source':c.source}


def test_independent_base_keeps_latest_bridge_and_does_not_build_preview_setup(repository,monkeypatch,channel):
    root=repository
    monkeypatch.setitem(sys.modules, release.__name__, release)
    p=root/'pyproject.toml';p.write_text(p.read_text()+'\n[tool.amplifier.release]\nnative_delivery=true\n'
        'native_targets=["windows-x86_64","darwin-aarch64","darwin-x86_64","linux-aarch64","linux-x86_64"]\n'
        'independent_platforms=true\n')
    (root/'scripts').mkdir();(root/'scripts/consumer_release_handoff.py').write_text('# selected source owner')
    (root/'scripts/platform_release.py').write_text('# independent publisher owner')
    (root/'scripts/windows_consumer_release.py').write_text('# must never invoke legacy build')
    git(root,'add','.');git(root,'commit','-m','independent policy')
    source=git(root,'rev-parse','HEAD');dist=distributions(root);calls=[];bridge_checks=[]
    monkeypatch.setattr(release,'complete_host_assets',lambda *a:[])
    require_bridge=platform.require_bridge
    def checked_bridge(*args,**kwargs):
        bridge_checks.append(True)
        return require_bridge(*args,**kwargs)
    monkeypatch.setattr(platform,'require_bridge',checked_bridge)
    monkeypatch.setattr(platform,'advertise',lambda *a,**k:None)
    original_bridge=dict(channel.old)
    def run(*args,**kwargs):
        if args[:2]==('git','show'):return git(root,'show',args[2])
        calls.append(args)
        if args[:3]==('git','rev-parse','HEAD'):return source
        if args[:2]==('git','ls-remote'):
            if args[3]=='refs/tags/v1.0.0':return channel.owner.run(*args,**kwargs)
            return source+'\trefs/tags/v1.2.3'
        if args[:2]==('gh','api') or args[:3]==('gh','release','download'):
            return channel.owner.run(*args,**kwargs)
        if args[:3]==('gh','release','list'):return '[]'
        return ''
    monkeypatch.setattr(release,'run',run)
    release.publish(root,'example/app','v1.2.3',source,dist)
    assert bridge_checks==[True] and calls[-1][-1]=='--latest=false'
    upload=next(c for c in calls if c[:3]==('gh','release','upload'))
    assert str(dist/platform.availability.APPLICATION) in upload
    assert not any('Setup' in str(arg) for call in calls for arg in call)
    assert channel.old==original_bridge


@pytest.mark.parametrize('target',['linux-aarch64','linux-x86_64','darwin-x86_64'])
def test_new_platform_advertises_without_rewriting_original_bridge_coverage(channel,target):
    c=channel; policy=c.root/'pyproject.toml'
    policy.write_text(policy.read_text().replace('"windows-x86_64"]','"windows-x86_64","'+target+'"]'))
    original_bridge=dict(c.old); original_app=dict(c.public)
    marker=c.target(target)
    result=publish(c)
    assert result['published'] is True and marker.name in c.public
    advertisement=platform.availability.advertisement_name('2.0.0',target)
    record=json.loads(c.old[advertisement])
    assert record['target']==target and record['record']=={'name':marker.name,'sha256':platform.sha(marker)}
    assert json.loads(c.old[platform.BRIDGE])==c.bridge
    assert all(c.old[name]==raw for name,raw in original_bridge.items())
    assert all(c.public[name]==raw for name,raw in original_app.items())
    assert not any(call[:3] in {('gh','release','edit'),('gh','release','delete')} for call in c.calls)


def test_platform_workflow_uses_originals_and_serial_publisher_without_base_rebuild():
    value=yaml.load((Path(__file__).parents[1]/'.github/workflows/release.yml').read_text(),Loader=yaml.BaseLoader)
    assert value['concurrency']=={'group':'application-release','cancel-in-progress':'false'}
    jobs=value['jobs'];platform_job=jobs['platform']
    assert 'inputs.platform_only == true' in platform_job['if']
    assert 'inputs.platform_only != true' in jobs['prepare']['if']
    assert "needs.prepare.outputs.independent != 'true'" in jobs['windows-consumer']['if']
    steps=platform_job['steps'];commands='\n'.join(s.get('run','') for s in steps)
    assert 'uv build' not in commands and 'consumer_release_handoff.py application' in commands
    assert 'consumer_release_handoff.py assets' in commands and 'publish-platform' in commands
    assert '--candidate' in commands and '--receipts' in commands
    assert 'git\', \'merge-base\', \'--is-ancestor' in commands
    assert steps[-1]['env']['GH_TOKEN']=='${{ github.token }}'
    assert next(s for s in steps if s.get('with',{}).get('name')=='runtime-qualification')['with']['run-id']=='${{ steps.original.outputs.run_id }}'


@pytest.mark.parametrize('existing_total,allowed', [(997, True), (998, False)])
def test_capacity_counts_old_assets_and_keeps_a_terminal_short_page(channel,existing_total,allowed):
    c=channel;c.target('darwin-aarch64')
    for number in range(existing_total-len(c.old)):
        c.old[f'original-{number}.txt']=b'unchanged historical asset'
    original=dict(c.old)
    if allowed:
        publish(c)
        assert len(c.old)==999
    else:
        with pytest.raises(ValueError,match='capacity'):publish(c)
        assert not any(call[:3]==('gh','release','upload') for call in c.calls)
    assert all(c.old[name]==raw for name,raw in original.items())


def test_advertisement_is_last_and_unknown_outcome_recovers_without_replacement(channel):
    c=channel;marker=c.target('darwin-aarch64')
    name=platform.availability.advertisement_name('2.0.0','darwin-aarch64')
    c.fail[0]=name
    with pytest.raises(RuntimeError):publish(c)
    assert marker.name in c.public and name in c.old
    saved=dict(c.old);c.calls.clear();c.fail[0]=None
    publish(c)
    assert c.old==saved and not any(call[:3]==('gh','release','upload') for call in c.calls)


def test_mismatched_existing_advertisement_refuses_before_platform_upload(channel):
    c=channel;c.target('darwin-aarch64')
    name=platform.availability.advertisement_name('2.0.0','darwin-aarch64')
    c.old[name]=b'other release proof'
    with pytest.raises(ValueError,match='differs'):publish(c)
    assert not any(call[:3]==('gh','release','upload') for call in c.calls)



def test_copied_publisher_preserves_historical_windows_without_new_handoff_import(tmp_path):
    import subprocess
    root=tmp_path/'historical';(root/'scripts').mkdir(parents=True)
    dist=root/'dist';dist.mkdir();(dist/'original.whl').write_bytes(b'fixture')
    tools=tmp_path/'copied-tools';tools.mkdir()
    script=tools/'release.py'
    script.write_bytes((Path(__file__).parents[1]/'scripts/release.py').read_bytes())
    # This source intentionally predates both the complete and independent owners.
    producer=root/'scripts/windows_consumer_release.py'
    producer.write_text("import json,sys\nfrom pathlib import Path\np=Path(sys.argv[sys.argv.index('--output')+1])\n"
        "print(json.dumps([str(p/name) for name in ['AmplifierUnifiedSetup-1.2.3-windows-x64.exe',"
        "'windows-consumer-plan.json','windows-consumer-release.json','WINDOWS_SHA256SUMS']]))\n")
    probe="""import importlib.util,sys
from pathlib import Path
s=importlib.util.spec_from_file_location('copied',sys.argv[1]);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
root=Path(sys.argv[2]);assert len(m.consumer_assets(root,root/'dist','1.2.3','a'*40))==4
assert 'consumer_release_handoff' not in sys.modules
"""
    result=subprocess.run([sys.executable,'-I','-S','-c',probe,str(script),str(root)],
                          cwd=tmp_path,capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr


@pytest.mark.parametrize('locked', ['bridge', 'target'])
def test_github_immutable_release_refuses_before_any_upload(channel,locked):
    c=channel;c.target('darwin-aarch64');original=c.owner.run
    def run(*args,**kwargs):
        text=original(*args,**kwargs)
        wanted='releases/latest' if locked=='bridge' else 'releases/tags/v2.0.0'
        if args[:2]==('gh','api') and args[2].endswith(wanted):
            value=json.loads(text);value['immutable']=True;return json.dumps(value)
        return text
    c.owner.run=run
    with pytest.raises(ValueError,match='locked'):publish(c)
    assert not any(call[:3]==('gh','release','upload') for call in c.calls)
