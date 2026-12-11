"""Canonical publisher migration and append-only failure/retry semantics."""
import copy
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
import platform_release as platform
import consumer_release_handoff as handoff
import upgrade_probe_checks as probe
from test_release_automation import distributions, git, repository, release

NOW = datetime(2026, 3, 10, 12)  # When the fixture's publication uploads its advertisements.
HOUR = timedelta(hours=1)


def stamp(age):
    """GitHub's form of the time `age` before that publication."""
    return (NOW - age).strftime('%Y-%m-%dT%H:%M:%SZ')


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
    calls=[]; fail=[None]; paths=[]; times={}
    def metadata(tag, files):
        import hashlib
        return {'id': 123 if tag == 'v1.0.0' else 456, 'tag_name': tag, 'draft': False, 'prerelease': False,
                'assets': [{'name': n, 'size': len(b), 'digest': 'sha256:' + hashlib.sha256(b).hexdigest(),
                            'updated_at': times.get(n, stamp(5000*HOUR))} for n,b in files.items()]}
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
            if destination is old:times[path.name]=stamp(0*HOUR)
            if fail[0]==path.name:raise RuntimeError('Unknown transport outcome after saved upload')
            return ''
        if args[:3] == ('gh','release','delete-asset'):
            # Only a superseded advertisement on the bridge, by its exact name.
            assert args[3]=='v1.0.0' and args[5:]==('--repo','example/app','--yes')
            assert platform.availability.ADVERTISEMENT.fullmatch(args[4]) and args[4] in old
            if fail[0]==args[4]:raise ValueError('Release command failed: gh release')
            del old[args[4]];return ''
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
                           owner=owner,calls=calls,fail=fail,paths=paths,target=target,app=app,times=times)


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
        'native_targets=["windows-x86_64","windows-aarch64","darwin-aarch64","darwin-x86_64","linux-aarch64","linux-x86_64"]\n'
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


COMPLETE=('\n[tool.amplifier.release]\nnative_delivery=true\n'
          'native_targets=["darwin-aarch64","windows-x86_64"]\nindependent_platforms=false\n')
INDEPENDENT=COMPLETE.replace('independent_platforms=false','independent_platforms=true')
RETIRED='latest_promotion = { "1.2.3" = "pre-floor-updaters-retired" }\n'


def publication(root,monkeypatch,policy,channel=None,public=('v1.0.0',)):
    """The real publisher on a source with this release policy. GitHub has only the older bridge, v1.0.0."""
    project=root/'pyproject.toml';project.write_text(project.read_text()+policy)
    (root/'scripts').mkdir()
    for name in ('consumer_release_handoff.py','platform_release.py'):(root/'scripts'/name).write_text('# selected source owner')
    git(root,'add','.');git(root,'commit','-m','release policy')
    source=git(root,'rev-parse','HEAD');dist=distributions(root);calls=[]
    (dist/'complete-hosts.json').write_text(json.dumps({'hosts':[{'target':t} for t in ('darwin-aarch64','windows-x86_64')]}))
    monkeypatch.setattr(release,'complete_host_assets',lambda *a:[])
    monkeypatch.setattr(platform,'advertise',lambda *a,**k:None)
    def run(*args,**kwargs):
        if args[:2]==('git','show'):return git(root,'show',args[2])
        if channel and (args[:2]==('gh','api') or args[:3]==('gh','release','download') or 'refs/tags/v1.0.0' in args):
            return channel.owner.run(*args,**kwargs)  # An independent release reads the bridge before it publishes.
        calls.append(args)
        if args[:3]==('git','rev-parse','HEAD'):return source
        if args[:3]==('gh','release','list'):return json.dumps([{'tagName':tag,'isDraft':False,'isPrerelease':False} for tag in public])
        return ''  # The tag v1.2.3 does not exist yet, here or on the remote.
    monkeypatch.setattr(release,'run',run)
    return (lambda:release.publish(root,'example/app','v1.2.3',source,dist)),calls,dist


def steps(calls):
    """The tag commands and the release commands of a publication, in their order."""
    return [call[1] if call[0]=='git' else call[2] for call in calls
            if call[:2] in {('git','tag'),('git','push'),('gh','release')}]


@pytest.mark.parametrize('policy',[COMPLETE,'','\n[tool.amplifier.release]\nlatest_promotion = {}\n'],
                         ids=['complete','no-policy','empty-record'])
def test_a_publication_that_would_take_the_latest_marker_is_refused_by_default_before_any_effect(repository,monkeypatch,policy):
    publish_source,calls,_=publication(repository,monkeypatch,policy)
    with pytest.raises(ValueError) as refusal:publish_source()
    text=str(refusal.value)
    assert text.startswith('Refusing to publish v1.2.3: it would move GitHub\'s "latest" marker to this release, '
                           'and pyproject.toml records no decision for 1.2.3.\n')
    assert 'Restore and qualify in this release what updaters before 0.137.5 need. Record "pre-floor-updaters-restored".' in text
    assert 'Retire support for updaters before 0.137.5. Record "pre-floor-updaters-retired".' in text
    assert '[tool.amplifier.release] table of pyproject.toml:\n  latest_promotion = { "1.2.3" = "<decision>" }\n' in text
    assert text.endswith('See "Update floor: 0.137.5" in docs/UPDATES.md. This run has changed nothing on GitHub.')
    # The section that the message names exists, for the version whose probe the release checks run.
    assert release.UPDATE_FLOOR=='.'.join(map(str,probe.FLOOR))=='0.137.5'
    assert f'\n### Update floor: {release.UPDATE_FLOOR}\n' in (Path(__file__).parents[1]/'docs/UPDATES.md').read_text()
    # It read the releases and stopped: no tag, no push, no draft, no upload, no change of the marker.
    assert steps(calls)==['list']


@pytest.mark.parametrize('decision',['pre-floor-updaters-restored','pre-floor-updaters-retired'])
def test_a_recorded_decision_lets_a_complete_publication_take_the_latest_marker(repository,monkeypatch,decision):
    publish_source,calls,dist=publication(repository,monkeypatch,COMPLETE+RETIRED.replace('pre-floor-updaters-retired',decision))
    publish_source()
    # The decision is read with the releases, before the tag exists. Nothing reads the releases again.
    assert steps(calls)==['list','tag','tag','push','create','upload','edit']
    assert calls[-1][-2:]==('--draft=false','--latest=true')
    assert str(dist/platform.BRIDGE) in next(call for call in calls if call[:3]==('gh','release','upload'))


def test_a_complete_publication_below_a_newer_public_release_leaves_the_marker_and_needs_no_decision(repository,monkeypatch):
    publish_source,calls,_=publication(repository,monkeypatch,COMPLETE,public=('v1.0.0','v2.0.0'))
    publish_source()
    assert calls[-1][-2:]==('--draft=false','--latest=false')


@pytest.mark.parametrize('record',['','latest_promotion = "not a decision"\n',RETIRED],ids=['none','unknown','recorded'])
def test_an_independent_release_keeps_its_commands_and_never_takes_the_marker(repository,monkeypatch,channel,record):
    publish_source,calls,dist=publication(repository,monkeypatch,INDEPENDENT+record,channel)
    original_bridge=dict(channel.old)
    publish_source()
    # The commands and their order from before the guard: the tag first, then one read of the releases.
    assert steps(calls)==['tag','tag','push','list','create','upload','edit']
    assert calls[-1][-2:]==('--draft=false','--latest=false')
    assert str(dist/platform.availability.APPLICATION) in next(call for call in calls if call[:3]==('gh','release','upload'))
    assert channel.old==original_bridge


@pytest.mark.parametrize('record,problem',[
    ('latest_promotion = { "1.2.3" = "retired" }','the decision that pyproject.toml records for 1.2.3 is not one of the two below'),
    ('latest_promotion = { "1.2.3" = true }','the decision that pyproject.toml records for 1.2.3 is not one of the two below'),
    ('latest_promotion = { "1.2.3" = ["pre-floor-updaters-retired"] }',
     'the decision that pyproject.toml records for 1.2.3 is not one of the two below'),
    ('latest_promotion = "pre-floor-updaters-retired"','latest_promotion in pyproject.toml is not a table of versions and decisions'),
    ('latest_promotion = true','latest_promotion in pyproject.toml is not a table of versions and decisions'),
    # A decision belongs to one release. The one of an earlier bridge does not let a later release through.
    ('latest_promotion = { "1.2.2" = "pre-floor-updaters-retired" }','pyproject.toml records no decision for 1.2.3'),
    ('latest_promotion = { "v1.2.3" = "pre-floor-updaters-retired" }','pyproject.toml records no decision for 1.2.3'),
],ids=['unknown-word','not-text','list','no-version','switch','other-release','tag-name'])
def test_an_unknown_decision_or_one_for_another_release_is_refused_before_any_effect(repository,monkeypatch,record,problem):
    publish_source,calls,_=publication(repository,monkeypatch,COMPLETE+record+'\n')
    with pytest.raises(ValueError,match=re.escape('to this release, and '+problem+'.\n')) as refusal:publish_source()
    assert 'Record "pre-floor-updaters-restored".' in str(refusal.value) and 'docs/UPDATES.md' in str(refusal.value)
    assert steps(calls)==['list']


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
    python_step = next(i for i, step in enumerate(steps)
                       if step.get('uses', '').startswith('actions/setup-python@'))
    dependency_step = next(i for i, step in enumerate(steps)
                           if step.get('run') == "python -m pip install 'packaging==25.0'")
    handoff_step = next(i for i, step in enumerate(steps)
                       if 'consumer_release_handoff.py' in step.get('run', ''))
    assert python_step < dependency_step < handoff_step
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
    tools=tmp_path/'copied-tools/scripts';tools.mkdir(parents=True)
    script=tools/'release.py'
    script.write_bytes((Path(__file__).parents[1]/'scripts/release.py').read_bytes())
    (tools/'public_client_guard.py').write_bytes(
        (Path(__file__).parents[1]/'scripts/public_client_guard.py').read_bytes())
    policy=tools.parent/'amplifier_web/review_mode.py'
    policy.parent.mkdir()
    policy.write_bytes((Path(__file__).parents[1]/'amplifier_web/review_mode.py').read_bytes())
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


def advertised(c,target,versions,every):
    """Earlier advertisements, oldest first: one upload each `every`, the last one `every` before this publication."""
    names=[platform.availability.advertisement_name(version,target) for version in versions]
    for position,name in enumerate(names):
        c.old[name]=b'earlier advertisement';c.times[name]=stamp((len(names)-position)*every)
    return names


def listed(version,target,age):
    """A listed advertisement whose upload was `age` before the newest upload."""
    return {'name':platform.availability.advertisement_name(version,target),'updated_at':stamp(age)}


def test_superseded_advertisements_leave_the_bridge_only_after_the_new_one_is_confirmed(channel):
    c=channel;c.target('darwin-aarch64')
    originals=dict(c.old)
    app=advertised(c,'application',[f'1.0.{n}' for n in range(1,31)],5*HOUR)      # 30 earlier, one each 5 hours
    mac=advertised(c,'darwin-aarch64',[f'1.{n}.0' for n in range(1,26)],HOUR)     # 25 earlier, all in the last 25 hours
    win=advertised(c,'windows-x86_64',['1.0.1','1.0.2','1.0.3'],500*HOUR)         # a quiet target keeps its newest
    result=publish(c)
    assert (platform.RETAINED_ADVERTISEMENTS,platform.LISTING_REUSE_HOURS,platform.REPLACEMENT_MARGIN_HOURS)==(1,24,24)
    # Versions are numbers: 1.0.9 is older than 1.0.10. The oldest twenty application entries
    # and the older two Windows entries were replaced at least 48 hours ago. Every Mac entry
    # was replaced within the last 24 hours: a saved listing can still name any of them.
    gone=sorted(app[:20]+win[:2])
    assert result['supersededAdvertisementsRemoved']==gone and not set(gone)&set(c.old)
    current=[platform.availability.advertisement_name('2.0.0',target) for target in ('application','darwin-aarch64')]
    assert set(app[20:]+mac+win[2:]+current)<=set(c.old)
    # No original bridge asset is removed or changed, and nothing leaves the version release.
    assert all(c.old[name]==raw for name,raw in originals.items())
    removals=[call for call in c.calls if call[:3]==('gh','release','delete-asset')]
    assert [call[4] for call in removals]==gone
    uploads=[index for index,call in enumerate(c.calls) if call[:3]==('gh','release','upload')]
    assert c.calls.index(removals[0])>max(uploads)
    assert not any(call[:3] in {('gh','release','edit'),('gh','release','delete')} for call in c.calls)
    assert result['existingAssetsUnchanged'] is True


def test_a_removal_that_fails_is_reported_and_does_not_fail_the_confirmed_publication(channel,capsys):
    c=channel;c.target('darwin-aarch64')
    app=advertised(c,'application',[f'1.0.{n}' for n in range(1,5)],30*HOUR)  # two were replaced at least 48 hours ago
    c.fail[0]=app[0]
    result=publish(c)
    assert result['published'] is True and result['supersededAdvertisementsRemoved']==[app[1]]
    assert app[0] in c.old and app[1] not in c.old
    assert 'was not removed: '+app[0] in capsys.readouterr().err
    # The next publication of the same bytes uploads nothing and tries the removal again.
    c.fail[0]=None;c.calls.clear()
    assert publish(c)['supersededAdvertisementsRemoved']==[app[0]]
    assert not any(call[:3]==('gh','release','upload') for call in c.calls)


def test_the_previous_newest_entry_stays_after_its_first_replacement(channel):
    c=channel;c.target('darwin-aarch64')
    advertised(c,'application',['1.0.1'],100*HOUR)  # Old, but only replaced by this publication.
    saved=set(c.old)
    assert publish(c)['supersededAdvertisementsRemoved']==[]
    assert saved<set(c.old)
    assert not any(call[:3]==('gh','release','delete-asset') for call in c.calls)


def test_default_retention_leaves_only_the_newest_of_each_target_after_the_safe_window():
    assets=[listed('1.0.1','application',300*HOUR),listed('1.0.2','application',200*HOUR),
            listed('1.0.3','application',100*HOUR),listed('1.0.1','windows-x86_64',500*HOUR),
            listed('1.0.2','windows-x86_64',400*HOUR),listed('1.0.1','linux-aarch64',0*HOUR)]
    gone=set(platform.superseded_advertisements(assets))
    name=platform.availability.advertisement_name
    assert {asset['name'] for asset in assets}-gone=={
        name('1.0.3','application'),name('1.0.2','windows-x86_64'),name('1.0.1','linux-aarch64')}


@pytest.mark.parametrize('keep',[1,2,20])
def test_the_newest_advertisement_of_every_target_always_stays(keep):
    name=platform.availability.advertisement_name
    # Oldest first for each target, in number order (lexical order would differ). All were replaced long ago.
    rows={'application':['1.0.9','1.0.10','1.2.0','1.10.0'],'linux-x86_64':['1.0.2'],'windows-x86_64':['1.0.3','1.0.4']}
    other=['platform-bridge.json','SHA256SUMS','availability-v1.0.0.json','availability-v2-application.json',
           'amplifier-unified-1.0.0-linux-x86_64.zip','availability-v1.0.0-application.json.txt']
    assets=[listed(version,target,1000*HOUR) for target,versions in rows.items() for version in reversed(versions)]
    assets+=[listed('9.9.9','darwin-x86_64',0*HOUR)]                 # the upload that this publication confirmed
    assets+=[{'name':value,'updated_at':stamp(5000*HOUR)} for value in other]
    gone=platform.superseded_advertisements(assets,keep)
    assert gone==sorted(name(version,target) for target,versions in rows.items() for version in versions[:-keep])
    assert not any(name(versions[-1],target) in gone for target,versions in rows.items())
    assert not set(gone)&set(other)


@pytest.mark.parametrize('keep',[0,-1,None,True,'20',1.0])
def test_retention_cannot_be_set_to_remove_the_newest_advertisement(keep):
    with pytest.raises(ValueError,match='newest advertisement'):
        platform.superseded_advertisements([],keep)


SECOND=timedelta(seconds=1)


@pytest.mark.parametrize('replaced,gone',[(48*HOUR,['1.0.1','1.0.2']),(48*HOUR-SECOND,['1.0.1']),
                                          (38*HOUR,['1.0.1']),(38*HOUR-SECOND,[]),(HOUR,[])])
def test_a_replaced_entry_stays_for_the_longest_check_interval_and_a_margin(replaced,gone):
    # 1.0.3 replaced 1.0.2 `replaced` before the newest upload, and 1.0.2 replaced 1.0.1 ten hours
    # before that. Every later replacement is less than 48 hours old.
    assets=[listed('1.0.1','application',replaced+20*HOUR),listed('1.0.2','application',replaced+10*HOUR),
            listed('1.0.3','application',replaced)]
    assets+=[listed(f'1.0.{n}','application',replaced*(22-n)/19) for n in range(4,23)]
    name=platform.availability.advertisement_name
    assert platform.superseded_advertisements(assets)==[name(version,'application') for version in gone]


def test_a_long_standing_newest_entry_stays_after_many_releases_in_one_hour():
    # A quiet target: 1.0.1 was its newest entry for 40 days. Then 21 versions came within an hour.
    # A listing saved two hours ago names 1.0.1, although 20 newer entries exist and it is 40 days old.
    assets=[listed('1.0.1','linux-aarch64',960*HOUR)]
    assets+=[listed(f'1.0.{n}','linux-aarch64',(22-n)*HOUR/21) for n in range(2,23)]
    assert platform.superseded_advertisements(assets)==[]
    # Two days after that hour, the next publication removes all entries replaced at least 48 hours ago.
    # The previous newest (1.0.22) was only replaced by this publication, so it stays with 1.0.23.
    later=[listed(version,'linux-aarch64',age) for version,age in
           [('1.0.1',1008*HOUR),*[(f'1.0.{n}',48*HOUR+(22-n)*HOUR/21) for n in range(2,23)],('1.0.23',0*HOUR)]]
    name=platform.availability.advertisement_name
    assert platform.superseded_advertisements(later)==sorted(name(f'1.0.{n}','linux-aarch64') for n in range(1,22))


def test_a_version_uploaded_late_counts_from_the_earliest_newer_upload():
    # The platform file of 1.0.4 was published only now; every other version is 12 days old. The next
    # version above 1.0.3 is one moment old, but 1.0.5 already replaced 1.0.3 then. Only 1.0.23 stays.
    assets=[listed(f'1.0.{n}','windows-x86_64',0*HOUR if n==4 else (300-n)*HOUR) for n in range(1,24)]
    name=platform.availability.advertisement_name
    assert platform.superseded_advertisements(assets)==sorted(name(f'1.0.{n}','windows-x86_64') for n in range(1,23))
    # The reverse: 1.0.2 is 900 hours old, and its replacement came 19 hours ago, so it stays.
    # 1.0.1 is 10 hours old but was never the newest: 1.0.2 was there first, so it goes.
    assets=[listed('1.0.1','windows-x86_64',10*HOUR),listed('1.0.2','windows-x86_64',900*HOUR)]
    assets+=[listed(f'1.0.{n}','windows-x86_64',(22-n)*HOUR) for n in range(3,23)]
    assert platform.superseded_advertisements(assets)==[name('1.0.1','windows-x86_64')]


@pytest.mark.parametrize('time',['absent',None,'',123,'yesterday','2026-03-10T12:00:00+00:00','2026-03-10 12:00:00'])
def test_a_target_with_an_entry_that_has_no_usable_time_keeps_everything(time):
    name=platform.availability.advertisement_name
    doubt=[listed(f'1.0.{n}','application',(1000-n)*HOUR) for n in range(1,31)]
    if time=='absent':del doubt[25]['updated_at']
    else:doubt[25]['updated_at']=time
    clear=[listed(f'1.0.{n}','darwin-aarch64',(1000-n)*HOUR) for n in range(1,23)]
    clear+=[listed('1.0.23','darwin-aarch64',0*HOUR)]
    assert platform.superseded_advertisements(doubt+clear)==sorted(name(f'1.0.{n}','darwin-aarch64') for n in range(1,22))
    # With no usable time at all there is nothing to measure against.
    assert platform.superseded_advertisements([{'name':asset['name']} for asset in doubt+clear])==[]
