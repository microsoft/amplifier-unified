"""Anonymous channels own current checks; retained bridge readers stay usable."""
import ast
import hashlib
import inspect
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import pytest
from amplifier_web import consumer_updates as updates, release_availability as readiness


@pytest.fixture
def channel(monkeypatch,request):
    original_targets=getattr(request,'param',('darwin-aarch64','windows-x86_64','linux-x86_64'))
    legacy={'id':7,'tag_name':'v1.2.3','draft':False,'prerelease':False,'assets':[]}
    newer={'tag_name':'v2.0.0','draft':False,'prerelease':False,'assets':[]}
    releases={'1.2.3':legacy,'2.0.0':newer}
    sources={'1.2.3':'a'*40,'2.0.0':'b'*40}
    files={}; calls=[]; pages={}
    def save(version,name,value):
        raw=value if isinstance(value,bytes) else json.dumps(value).encode()
        files[f'{updates.artifacts.SOURCE}/releases/download/v{version}/{name}']=raw
        row=releases[version]
        digest=hashlib.sha256(raw).hexdigest()
        asset={'name':name,'size':len(raw),'digest':'sha256:'+digest}
        prior=next((a for a in row['assets'] if a['name']==name),None)
        if prior is None:row['assets'].append(asset)
        else:prior.update(asset)
        return digest
    def advertise(version,target):
        record=readiness.APPLICATION if target=='application' else readiness.platform_name(version,target)
        raw=files[f'{updates.artifacts.SOURCE}/releases/download/v{version}/{record}']
        save('1.2.3',readiness.advertisement_name(version,target),{
            'schemaVersion':1,'kind':'release-availability','bridge':{'version':'1.2.3','source':'a'*40},
            'version':version,'source':sources[version],'target':target,
            'record':{'name':record,'sha256':hashlib.sha256(raw).hexdigest()}})
    def application(version,source):
        if version not in releases:
            releases[version]={'tag_name':'v'+version,'draft':False,'prerelease':False,'assets':[]}
        sources[version]=source
        assets={}
        for name in (f'amplifier_unified-{version}-py3-none-any.whl',f'amplifier_unified-{version}.tar.gz'):
            assets[name]=save(version,name,('original '+name).encode())
        save(version,readiness.APPLICATION,{'schemaVersion':1,'kind':'independent-application',
             'version':version,'source':source,'assets':assets})
        advertise(version,'application')
    def target(version,name,*,independent):
        source=sources[version]
        prefix=f'amplifier-unified-{version}-{name}'
        manifest={'schema_version':1,'product':'amplifier-unified','source':source,'version':version,'target':name}
        mh=save(version,prefix+'.manifest.json',manifest)
        archive=save(version,prefix+'.zip',('original sealed '+prefix).encode())
        row={'target':name,'archive':prefix+'.zip','manifest':prefix+'.manifest.json','sha256':archive,'manifestSha256':mh}
        if independent:
            wheel=files[f'{updates.artifacts.SOURCE}/releases/download/v{version}/amplifier_unified-{version}-py3-none-any.whl']
            save(version,readiness.platform_name(version,name),{'schemaVersion':1,'kind':'platform-release',
                'source':source,'version':version,'applicationWheelSha256':hashlib.sha256(wheel).hexdigest(),'hosts':[row]})
            advertise(version,name)
        return row
    sums=[]
    for name in ('amplifier_unified-1.2.3-py3-none-any.whl','amplifier_unified-1.2.3.tar.gz'):
        digest=save('1.2.3',name,('original bridge '+name).encode())
        sums.append(f'{digest}  {name}')
    for name in original_targets:
        row=target('1.2.3',name,independent=False)
        sums.extend([f'{row["sha256"]}  {row["archive"]}',f'{row["manifestSha256"]}  {row["manifest"]}'])
    save('1.2.3','SHA256SUMS',('\n'.join(sums)+'\n').encode())
    save('1.2.3',readiness.BRIDGE,{'schemaVersion':1,'kind':'independent-platform-bridge',
         'version':'1.2.3','source':'a'*40,'targets':list(original_targets)})
    application('2.0.0','b'*40)
    target('2.0.0','windows-x86_64',independent=True)
    async def read(path,**kwargs):
        calls.append(path)
        if path.endswith('releases/latest'):return json.dumps(legacy)
        if path.endswith('releases/7/assets?per_page=100'):return json.dumps(pages.get(1,legacy['assets']))
        if 'releases/7/assets?per_page=100&page=' in path:
            return json.dumps(pages[int(path.rsplit('=',1)[1])])
        if '/releases/tags/v' in path:return json.dumps(releases[path.rsplit('/v',1)[1]])
        if '/releases?' in path:pytest.fail('Historical release ordering must not be queried')
        if '/git/ref/tags/' in path:
            return json.dumps({'object':{'type':'commit','sha':sources[path.rsplit('/v',1)[1]]}})
        raise RuntimeError('Fixture has no other public resource')
    async def asset(client,url,limit):
        calls.append(url);raw=files[url];assert len(raw)<=limit;return raw
    monkeypatch.setattr(updates,'_small_asset',asset)
    return SimpleNamespace(legacy=legacy,newer=newer,files=files,calls=calls,read=read,save=save,target=target,
                           application=application,releases=releases,sources=sources,pages=pages)


@pytest.mark.parametrize('target',[None,'windows-x86_64','linux-x86_64','darwin-aarch64'])
async def test_only_ready_platform_is_offered_while_wheel_installs_can_advance(channel,target):
    row,revision,delivery=await updates.available_release(channel.read,channel.legacy,target)
    ready=target in (None,'windows-x86_64')
    assert row['tag_name']==('v2.0.0' if ready else 'v1.2.3')
    assert revision==('b'*40 if ready else None)
    assert (delivery is not None)==(target=='windows-x86_64')
    if delivery:assert delivery['target']==target
    assert not any('darwin-aarch64.delivery.json' in c for c in channel.calls)


async def test_late_mac_becomes_ready_without_replacing_earlier_assets(channel):
    before=dict(channel.files)
    assert (await updates.available_release(channel.read,channel.legacy,'darwin-aarch64'))[0]==channel.legacy
    channel.target('2.0.0','darwin-aarch64',independent=True)
    row,source,delivery=await updates.available_release(channel.read,channel.legacy,'darwin-aarch64')
    assert row==channel.newer and source=='b'*40 and delivery['target']=='darwin-aarch64'
    assert all(channel.files[name]==raw for name,raw in before.items())
    assert len([call for call in channel.calls if call.endswith('releases/7/assets?per_page=100')])==2


@pytest.mark.parametrize('channel',[('darwin-aarch64','windows-x86_64')],indirect=True)
@pytest.mark.parametrize('target',['linux-aarch64','linux-x86_64','darwin-x86_64'])
async def test_new_platform_is_discovered_without_expanding_original_bridge(channel,target):
    before=dict(channel.files)
    assert (await updates.available_release(channel.read,channel.legacy,target))==(channel.legacy,None,None)
    original=channel.target('2.0.0',target,independent=True)
    row,source,delivery=await updates.available_release(channel.read,channel.legacy,target)
    assert row==channel.newer and source=='b'*40
    assert delivery=={'target':target,'url':updates.artifacts.SOURCE+'/releases/download/v2.0.0/'+original['archive'],
                      'sha256':original['sha256'],'manifestSha256':original['manifestSha256']}
    assert all(channel.files[name]==raw for name,raw in before.items())
    assert (await updates.available_release(channel.read,channel.legacy,'windows-x86_64'))[0]==channel.newer
    assert (await updates.available_release(channel.read,channel.legacy,'darwin-aarch64'))==(channel.legacy,None,None)


@pytest.mark.parametrize('channel',[('darwin-aarch64','windows-x86_64')],indirect=True)
@pytest.mark.parametrize('invalid',['bridge','advertisement-source','archive','manifest','wheel','target'])
async def test_new_platform_still_requires_valid_bridge_and_published_proof(channel,invalid):
    target='linux-aarch64'
    original=channel.target('2.0.0',target,independent=True)
    if invalid in ('bridge','advertisement-source'):
        name=readiness.BRIDGE if invalid=='bridge' else readiness.advertisement_name('2.0.0',target)
        value=json.loads(channel.files[updates.artifacts.SOURCE+'/releases/download/v1.2.3/'+name])
        if invalid=='bridge':value['targets']=[]
        else:value['source']='c'*40
        channel.save('1.2.3',name,value)
    elif invalid=='target':
        target='freebsd-x86_64'
    else:
        missing='amplifier_unified-2.0.0-py3-none-any.whl' if invalid=='wheel' else original[invalid]
        channel.newer['assets'][:]=[row for row in channel.newer['assets'] if row['name']!=missing]
    with pytest.raises(ValueError):
        await updates.available_release(channel.read,channel.legacy,target)


@pytest.mark.parametrize('target',['darwin-aarch64','windows-x86_64','linux-x86_64'])
async def test_unchanged_legacy_reader_still_uses_complete_latest_bridge(channel,target):
    # These are the actual retained reader functions, not a reimplementation of
    # their checksum logic. The source/body hashes below bind the 0.137.2 path.
    legacy=json.loads(await channel.read('repos/'+updates.artifacts.REPOSITORY+'/releases/latest'))
    source=await updates.release_revision(channel.read,legacy['tag_name'])
    delivery=await updates.release_delivery(legacy['tag_name'],source,target)
    assert source=='a'*40 and '/v1.2.3/' in delivery['url'] and delivery['target']==target
    assert not any('delivery.json' in call for call in channel.calls)


@pytest.mark.parametrize('change',['source','wheel','target','multiple','manifest','duplicate'])
async def test_advertised_but_invalid_ready_platform_fails_closed(channel,change):
    name=readiness.platform_name('2.0.0','windows-x86_64')
    url=f'{updates.artifacts.SOURCE}/releases/download/v2.0.0/{name}'
    value=json.loads(channel.files[url])
    if change=='source':value['source']='a'*40
    elif change=='wheel':value['applicationWheelSha256']='e'*64
    elif change=='target':value['hosts'][0]['target']='darwin-aarch64'
    elif change=='multiple':value['hosts'].append(dict(value['hosts'][0]))
    elif change=='manifest':value['hosts'][0]['manifestSha256']='f'*64
    else:channel.newer['assets'].append({'name':name})
    channel.save('2.0.0',name,value)
    with pytest.raises(ValueError):await updates.available_release(channel.read,channel.legacy,'windows-x86_64')


@pytest.fixture
def anonymous_channel(monkeypatch):
    from unittest.mock import AsyncMock
    from amplifier_web import app_updates, release_channels
    from test_release_channels import artifact, recipe

    chosen={**recipe('2.0.0'), 'revision':'b'*40, 'target':'windows-x86_64'}
    raw=json.dumps(chosen).encode()
    entry=artifact('release-windows.json',raw)
    listing={'schemaVersion':1,'kind':'amplifier-release-channels','channels':{
        'recommended':{'windows-x86_64':entry},'preview':{},'experimental':{}}}
    files={release_channels.CATALOG_URL:json.dumps(listing).encode(),entry['url']:raw}
    calls=[]
    def read(url):
        calls.append(url)
        if url not in files:raise OSError('No release-note fixture')
        return io.BytesIO(files[url])
    monkeypatch.setattr(release_channels,'_open',read)
    monkeypatch.setattr(release_channels,'target',lambda:'windows-x86_64')
    monkeypatch.setattr(app_updates,'__version__','1.2.3')
    monkeypatch.setattr(app_updates,'application_state',lambda:{'current':'1.2.3','canInstall':True})
    monkeypatch.setattr(updates,'current_delivery',lambda:None)
    monkeypatch.setattr(app_updates,'_composed_bootstrap_ready',AsyncMock(return_value=True))
    async def forbidden(*a,**k):pytest.fail('No GitHub API, Git, model, worker or component resolver is needed')
    monkeypatch.setattr(app_updates,'github_read',forbidden)
    monkeypatch.setattr(app_updates,'process',forbidden)
    monkeypatch.setattr(app_updates.components,'updates',forbidden)
    return SimpleNamespace(recipe=chosen,entry=entry,calls=calls,files=files)


async def test_check_uses_anonymous_ready_platform_without_git_or_worker(anonymous_channel):
    from amplifier_web import app_updates, release_channels
    result=await app_updates.check()
    assert result['status']=='update' and result['latest']=='v2.0.0'
    assert result['revision']=='b'*40 and result['consumerBundle']['target']=='windows-x86_64'
    assert result['consumerBundle']['kind']=='composed'
    assert result['consumerBundle']['recipe']==anonymous_channel.recipe
    assert result['releaseRecipe']==anonymous_channel.entry and result['channel']=='recommended'
    expected_calls=[release_channels.CATALOG_URL,anonymous_channel.entry['url']]
    if sys.platform in {'win32','linux'}:
        expected_calls.append(release_channels.SHELLS_URL)
    expected_calls.append('https://raw.githubusercontent.com/microsoft/amplifier-unified/'+'b'*40+'/amplifier_web/release-notes.json')
    assert anonymous_channel.calls==expected_calls


@pytest.fixture
def public_api_denied(monkeypatch):
    import httpx
    from amplifier_web import reset

    requests=[]; redirects=[]
    def denied(request):
        requests.append(str(request.url))
        return httpx.Response(403,request=request,headers={'X-RateLimit-Remaining':'0'})
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(
        transport=httpx.MockTransport(denied),**kwargs))
    def incomplete_latest(*args):
        redirects.append(args)
        return {'tag_name':'v1.2.3','html_url':updates.artifacts.SOURCE+'/releases/tag/v1.2.3','draft':False,'prerelease':False}
    monkeypatch.setattr(reset,'public_release_link',incomplete_latest,raising=False)  # reset has no such reader now
    return requests,redirects


@pytest.mark.parametrize('target',[None,'windows-x86_64','darwin-aarch64'])
async def test_retained_api_reader_recovers_full_bridge_metadata_through_cli(
        channel,public_api_denied,monkeypatch,target):
    from amplifier_web import app_updates

    requests,redirects=public_api_denied
    cli=[]
    async def process(*args,**kwargs):
        assert args[:2]==('gh','api')
        cli.append(args[-1])
        assert requests[-1]=='https://api.github.com/'+args[-1]
        return await channel.read(args[-1])
    monkeypatch.delenv('AMPLIFIER_GITHUB_ACCESS',raising=False)
    monkeypatch.setattr(app_updates.shutil,'which',lambda name:'/bin/gh' if name=='gh' else None)
    monkeypatch.setattr(app_updates,'process',process)
    legacy=json.loads(await app_updates.github_read('repos/'+updates.artifacts.REPOSITORY+'/releases/latest'))
    row,revision,delivery=await updates.available_release(app_updates.github_read,legacy,target)
    ready=target in (None,'windows-x86_64')
    assert row['tag_name']==('v2.0.0' if ready else 'v1.2.3')
    assert revision==('b'*40 if ready else None)
    assert (delivery is not None)==(target=='windows-x86_64')
    if delivery:assert delivery['target']==target
    assert 'repos/'+updates.artifacts.REPOSITORY+'/releases/7/assets?per_page=100' in cli
    assert not redirects


@pytest.mark.parametrize('recovery',['missing-cli','anonymous','failed-cli'])
async def test_retained_api_reader_failure_never_substitutes_an_incomplete_redirect(
        public_api_denied,monkeypatch,recovery):
    from amplifier_web import app_updates

    requests,redirects=public_api_denied
    cli=[]
    async def process(*args,**kwargs):
        cli.append(args)
        raise RuntimeError('SECRET credential details')
    monkeypatch.setenv('AMPLIFIER_GITHUB_ACCESS','anonymous' if recovery=='anonymous' else 'authenticated')
    monkeypatch.setattr(app_updates.shutil,'which',lambda name:None if recovery=='missing-cli' else '/bin/gh')
    monkeypatch.setattr(app_updates,'process',process)
    with pytest.raises(RuntimeError,match='release channel could not be reached') as failure:
        await app_updates.github_read('repos/'+updates.artifacts.REPOSITORY+'/releases/latest')
    assert 'SECRET' not in str(failure.value)
    assert len(requests)==1 and not redirects
    assert len(cli)==int(recovery=='failed-cli')


def test_legacy_reader_definitions_still_match_01372():
    expected={'release_revision': 'ca29a57971c1129b8a095be82171fbcdaed78e7490917c5d0a12c8ce50fad8f5', 'release_delivery': 'b3e493116817eacc01a801506cc8de115199feac43285fc1a243cba43b12bfdc'}
    for name,value in expected.items():
        assert hashlib.sha256(inspect.getsource(getattr(updates,name)).encode()).hexdigest()==value
    # Composed deliveries add one initial branch. Bind the original source
    # bytes, then compare ASTs under the same interpreter so Python's AST display
    # defaults cannot change this legacy-path preservation check.
    original=r'''def validate_delivery(value, *, version, target):
    """Validate channel-selected identity; never discover or infer its digests."""
    if (not isinstance(value, dict)
            or set(value) != {"url", "sha256", "manifestSha256", "target"}
            or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or target not in TARGETS or value["target"] != target):
        raise ValueError("Invalid consumer release selection")
    expected = (f"{artifacts.SOURCE}/releases/download/v{version}/"
                f"amplifier-unified-{version}-{target}.zip")
    if value["url"] != expected or any(not isinstance(value[key], str)
            or not re.fullmatch(r"[a-f0-9]{64}", value[key])
            for key in ("sha256", "manifestSha256")):
        raise ValueError("Consumer payload needs the selected release URL and digests")
    return dict(value)
'''
    assert hashlib.sha256(original.encode()).hexdigest()=='8d932b55333cc499899773138d83ad1185a16bf0af1eff5264147b7590b57d1f'
    prior=ast.parse(original).body[0]
    current=ast.parse(inspect.getsource(updates.validate_delivery)).body[0]
    assert ast.dump(current.args)==ast.dump(prior.args)
    body=lambda statements:ast.dump(ast.Module(body=statements,type_ignores=[]),include_attributes=False)
    assert body(current.body[2:])==body(prior.body[1:])


@pytest.mark.parametrize('client,target',[
    ('0.137.1',None),
    *[(version,target) for version in ('0.137.2','0.137.3')
      for target in ('windows-x86_64','darwin-aarch64','linux-x86_64')],
])
async def test_exact_shipped_client_checks_keep_the_complete_latest_bridge(channel,monkeypatch,client,target):
    """Run original check orchestration, not merely a model of old discovery."""
    import runpy
    from amplifier_web import app_updates
    originals=runpy.run_path(str(Path(__file__).parent/'fixtures/release_checks_0137.py'))
    key='0_137_1' if client=='0.137.1' else '0_137_2'
    source=originals['CHECK_'+key]
    assert hashlib.sha256(source.encode()).hexdigest()==originals['SHA256_'+key]
    process_calls=[]
    async def process(*args,**kwargs):
        process_calls.append(args)
        assert client=='0.137.1' and args==('git','ls-remote',updates.artifacts.SOURCE,
                                            'refs/tags/v1.2.3','refs/tags/v1.2.3^{}')
        return 'a'*40+'\trefs/tags/v1.2.3\n'
    async def no_component_work(*args,**kwargs):
        pytest.fail('An available bridge does not prepare or upgrade components during discovery')
    monkeypatch.setattr(app_updates.components,'updates',no_component_work)
    monkeypatch.setattr(updates,'running_runtime',lambda:SimpleNamespace(manifest={'target':target}) if target else None)
    namespace={**vars(app_updates),'__version__':client,'application_state':lambda:{},
               'github_read':channel.read,'process':process,'git_environment':lambda:{}}
    exec(compile(source,'<original-shipped-check-'+client+'>','exec'),namespace)
    result=await namespace['check']()
    assert result['status']=='update' and result['latest']=='v1.2.3' and result['revision']=='a'*40
    if target:
        assert result['consumerBundle']['target']==target
        assert '/v1.2.3/' in result['consumerBundle']['url']
        assert not process_calls
    else:
        assert len(process_calls)==1 and 'consumerBundle' not in result
    assert any(call.endswith('/releases/latest') for call in channel.calls)
    assert not any('releases?per_page' in call or 'delivery.json' in call for call in channel.calls)
    # The bridge itself is complete for every old reader, including wheel users.
    base=updates.artifacts.SOURCE+'/releases/download/v1.2.3/'
    for line in channel.files[base+'SHA256SUMS'].decode().splitlines():
        digest,name=line.split()
        assert hashlib.sha256(channel.files[base+name]).hexdigest()==digest


@pytest.mark.parametrize('target,expected',[(None,'3.0.0'),('windows-x86_64','2.0.0'),
                                           ('darwin-aarch64','3.0.0'),('linux-x86_64','1.2.3')])
async def test_newest_application_does_not_hide_an_older_ready_platform(channel,target,expected):
    # Deliberately list oldest first: publication timestamps/list order do not
    # override semantic version or each platform's readiness.
    channel.application('3.0.0','c'*40)
    channel.target('3.0.0','darwin-aarch64',independent=True)
    row,source,delivery=await updates.available_release(channel.read,channel.legacy,target)
    assert row['tag_name']=='v'+expected
    if target and expected!='1.2.3':
        assert delivery['target']==target and '/v'+expected+'/' in delivery['url']
        assert source==channel.sources[expected]
    else:
        assert delivery is None


@pytest.mark.parametrize('target',[None,'windows-x86_64'])
async def test_unadvertised_readiness_never_offers_present_but_unqualified_assets(channel,target):
    missing=readiness.advertisement_name('2.0.0',target or 'application')
    channel.legacy['assets'][:]=[row for row in channel.legacy['assets'] if row['name']!=missing]
    result=await updates.available_release(channel.read,channel.legacy,target)
    assert result==(channel.legacy,None,None)
    assert not any(call.endswith('/'+missing) for call in channel.calls)


@pytest.mark.parametrize('target,missing',[
    (None,'amplifier_unified-2.0.0-py3-none-any.whl'),
    (None,'amplifier_unified-2.0.0.tar.gz'),
    ('windows-x86_64','amplifier_unified-2.0.0-py3-none-any.whl'),
    ('windows-x86_64','amplifier_unified-2.0.0.tar.gz'),
    ('windows-x86_64','amplifier-unified-2.0.0-windows-x86_64.zip'),
    ('windows-x86_64','amplifier-unified-2.0.0-windows-x86_64.manifest.json'),
])
async def test_ready_marker_cannot_offer_a_missing_distribution_or_payload(channel,target,missing):
    # Keep bytes available to the HTTP fixture: absence from the published
    # asset inventory must be noticed before an install is offered.
    channel.newer['assets'][:]=[row for row in channel.newer['assets'] if row['name']!=missing]
    with pytest.raises(ValueError):
        await updates.available_release(channel.read,channel.legacy,target)


@pytest.mark.parametrize('name',[
    'amplifier_unified-2.0.0-py3-none-any.whl',
    'amplifier-unified-2.0.0-windows-x86_64.zip',
    'amplifier-unified-2.0.0-windows-x86_64.manifest.json',
])
async def test_duplicate_published_artifact_names_are_not_a_ready_selection(channel,name):
    channel.newer['assets'].append(dict(next(row for row in channel.newer['assets'] if row['name']==name)))
    with pytest.raises(ValueError):
        await updates.available_release(channel.read,channel.legacy,'windows-x86_64')


@pytest.mark.parametrize('name',[
    'amplifier_unified-2.0.0-py3-none-any.whl',
    'amplifier-unified-2.0.0-windows-x86_64.zip',
])
async def test_available_github_digest_cannot_disagree_with_ready_original_bytes(channel,name):
    next(row for row in channel.newer['assets'] if row['name']==name)['digest']='sha256:'+'f'*64
    with pytest.raises(ValueError):
        await updates.available_release(channel.read,channel.legacy,'windows-x86_64')


async def test_late_platform_preserves_bridge_checksum_bytes_and_other_target_selection(channel):
    before_files=dict(channel.files)
    before_latest={key:value for key,value in channel.legacy.items() if key!='assets'}
    before_windows=await updates.available_release(channel.read,channel.legacy,'windows-x86_64')
    channel.target('2.0.0','darwin-aarch64',independent=True)
    after_windows=await updates.available_release(channel.read,channel.legacy,'windows-x86_64')
    mac=await updates.available_release(channel.read,channel.legacy,'darwin-aarch64')
    assert before_windows[0]['tag_name']==after_windows[0]['tag_name']
    assert before_windows[1:]==after_windows[1:]
    assert mac[0]['tag_name']=='v2.0.0' and mac[2]['target']=='darwin-aarch64'
    assert {key:value for key,value in channel.legacy.items() if key!='assets'}==before_latest
    assert all(channel.files[url]==raw for url,raw in before_files.items())
    added=set(channel.files)-set(before_files)
    expected={updates.artifacts.SOURCE+'/releases/download/v2.0.0/'+
                  'amplifier-unified-2.0.0-darwin-aarch64'+suffix
                  for suffix in ('.zip','.manifest.json','.delivery.json')}
    expected.add(updates.artifacts.SOURCE+'/releases/download/v1.2.3/'+readiness.advertisement_name('2.0.0','darwin-aarch64'))
    assert added==expected
    for target in ('windows-x86_64','darwin-aarch64','linux-x86_64'):
        old=await updates.release_delivery('v1.2.3','a'*40,target)
        assert '/v1.2.3/' in old['url'] and old['target']==target


@pytest.mark.parametrize('target',['windows-x86_64','linux-x86_64'])
async def test_ready_windows_and_linux_payloads_do_not_wait_for_mac(channel,target):
    channel.target('2.0.0','linux-x86_64',independent=True)
    row,source,delivery=await updates.available_release(channel.read,channel.legacy,target)
    assert row['tag_name']=='v2.0.0' and source=='b'*40 and delivery['target']==target
    assert (await updates.available_release(channel.read,channel.legacy,'darwin-aarch64'))==(channel.legacy,None,None)
    assert not any('darwin-aarch64.delivery.json' in call for call in channel.calls)


@pytest.mark.parametrize('unpublished',['draft','prerelease'])
async def test_staged_platform_assets_are_not_a_published_update(channel,unpublished):
    channel.newer[unpublished]=True
    with pytest.raises(ValueError):
        await updates.available_release(channel.read,channel.legacy,'windows-x86_64')
    assert not any('/download/v2.0.0/' in call for call in channel.calls)



def unrelated_assets(start,count):
    return [{'name':f'older-fixture-{index}.txt'} for index in range(start,start+count)]


def listing_calls(channel):
    return [call for call in channel.calls if '/assets?per_page=' in call]


async def test_complete_bridge_asset_pages_choose_semver_not_asset_order(channel):
    channel.application('3.0.0','c'*40)
    channel.target('3.0.0','windows-x86_64',independent=True)
    latest=readiness.advertisement_name('3.0.0','windows-x86_64')
    later=next(row for row in channel.legacy['assets'] if row['name']==latest)
    first=[row for row in channel.legacy['assets'] if row['name']!=latest]
    channel.pages.update({1:[*first,*unrelated_assets(0,100-len(first))],2:[later]})
    row,revision,delivery=await updates.available_release(channel.read,channel.legacy,'windows-x86_64')
    assert row['tag_name']=='v3.0.0' and revision=='c'*40 and '/v3.0.0/' in delivery['url']
    base=f'repos/{updates.artifacts.REPOSITORY}/releases/7/assets?per_page=100'
    assert listing_calls(channel)==[base,base+'&page=2']


async def test_short_tenth_page_completes_bounded_bridge_catalogue(channel):
    first=channel.legacy['assets']
    channel.pages.update({1:[*first,*unrelated_assets(0,100-len(first))],
                          **{page:unrelated_assets(page*100,100) for page in range(2,10)},10:[]})
    result=await updates.available_release(channel.read,channel.legacy,'windows-x86_64')
    assert result[0]['tag_name']=='v2.0.0'
    base=f'repos/{updates.artifacts.REPOSITORY}/releases/7/assets?per_page=100'
    assert listing_calls(channel)==[base,*[base+f'&page={page}' for page in range(2,11)]]


async def test_incomplete_bridge_catalogue_refuses_even_with_an_earlier_advertisement(channel):
    first=channel.legacy['assets']
    channel.pages.update({1:[*first,*unrelated_assets(0,100-len(first))],
                          **{page:unrelated_assets(page*100,100) for page in range(2,11)}})
    with pytest.raises((RuntimeError,ValueError)):
        await updates.available_release(channel.read,channel.legacy,'windows-x86_64')
    base=f'repos/{updates.artifacts.REPOSITORY}/releases/7/assets?per_page=100'
    assert listing_calls(channel)==[base,*[base+f'&page={page}' for page in range(2,11)]]
    assert not any('/download/v2.0.0/' in call for call in channel.calls)


@pytest.mark.parametrize('page',[1,2])
async def test_bridge_listing_failure_never_silently_reports_current(channel,page):
    first=channel.legacy['assets']
    channel.pages[1]=[*first,*unrelated_assets(0,100-len(first))]
    original=channel.read
    async def failed(path,**kwargs):
        expected='assets?per_page=100'+('&page=2' if page==2 else '')
        if path.endswith(expected):
            channel.calls.append(path)
            raise RuntimeError('synthetic unavailable asset listing')
        return await original(path,**kwargs)
    with pytest.raises(RuntimeError):
        await updates.available_release(failed,channel.legacy,'windows-x86_64')
    assert len(listing_calls(channel))==page
    assert not any('/download/v2.0.0/' in call for call in channel.calls)


@pytest.mark.parametrize('invalid',[{'message':'not an asset page'},unrelated_assets(0,101)])
async def test_malformed_followup_page_does_not_turn_partial_discovery_into_success(channel,invalid):
    first=channel.legacy['assets']
    channel.pages.update({1:[*first,*unrelated_assets(0,100-len(first))],2:invalid})
    with pytest.raises(ValueError):
        await updates.available_release(channel.read,channel.legacy,'windows-x86_64')
    assert len(listing_calls(channel))==2
    assert not any('/download/v2.0.0/' in call for call in channel.calls)


async def test_application_check_reports_unavailable_anonymous_channel(anonymous_channel,monkeypatch):
    from amplifier_web import app_updates, release_channels
    def failed(url):
        anonymous_channel.calls.append(url)
        raise OSError('SECRET private transport details')
    monkeypatch.setattr(release_channels,'_open',failed)
    result=await app_updates.check()
    assert result['status']=='check_failed' and 'consumerBundle' not in result
    assert result['checkStage']=='release_metadata' and result['checkReason']=='unavailable'
    assert 'latest' not in result and 'SECRET' not in json.dumps(result)
    assert anonymous_channel.calls==[release_channels.CATALOG_URL]


async def test_no_bridge_marker_preserves_pre_migration_latest_without_discovery(channel):
    channel.legacy['assets'][:]=[row for row in channel.legacy['assets'] if row['name']!=readiness.BRIDGE]
    assert (await updates.available_release(channel.read,channel.legacy,'windows-x86_64'))==(channel.legacy,None,None)
    assert channel.calls==[]


async def test_hundreds_of_historical_releases_are_irrelevant_to_bridge_discovery(channel):
    # The prior bounded global-list design failed once a repository exceeded120
    # releases. The transport refuses that endpoint entirely in this fixture.
    for index in range(500):
        channel.releases[f'0.1.{index}']={'tag_name':f'v0.1.{index}','assets':[]}
    row,source,delivery=await updates.available_release(channel.read,channel.legacy,'windows-x86_64')
    assert row['tag_name']=='v2.0.0' and source=='b'*40 and delivery['target']=='windows-x86_64'
    assert len(listing_calls(channel))==1
    assert not any('/releases?' in call for call in channel.calls)


@pytest.mark.parametrize('change',['bridge','source','target','record-name','record-hash'])
async def test_forged_advertisement_cannot_redirect_valid_ready_bytes(channel,change):
    name=readiness.advertisement_name('2.0.0','windows-x86_64')
    url=updates.artifacts.SOURCE+'/releases/download/v1.2.3/'+name
    value=json.loads(channel.files[url])
    if change=='bridge':value['bridge']['source']='c'*40
    elif change=='source':value['source']='c'*40
    elif change=='target':value['target']='darwin-aarch64'
    elif change=='record-name':value['record']['name']='../../other.json'
    else:value['record']['sha256']='f'*64
    channel.save('1.2.3',name,value)
    with pytest.raises(ValueError):
        await updates.available_release(channel.read,channel.legacy,'windows-x86_64')


@pytest.mark.parametrize('missing',[readiness.APPLICATION,readiness.platform_name('2.0.0','windows-x86_64')])
async def test_advertisement_requires_the_actual_ready_record_to_be_published(channel,missing):
    channel.newer['assets'][:]=[row for row in channel.newer['assets'] if row['name']!=missing]
    with pytest.raises(ValueError):
        await updates.available_release(channel.read,channel.legacy,'windows-x86_64')


START=1_800_000_000                                                 # a reader's and GitHub's clock, in seconds
BRIDGE_FILES=f'{updates.artifacts.SOURCE}/releases/download/v1.2.3/'


def publisher_script():
    import sys
    sys.path.insert(0,str(Path(__file__).parents[1]/'scripts'))
    import platform_release
    return platform_release


def uploaded(channel,version,target,moment):
    """Give a bridge advertisement the upload time that GitHub lists for it."""
    from datetime import datetime,timezone
    name=readiness.advertisement_name(version,target)
    row=next(row for row in channel.legacy['assets'] if row['name']==name)
    row['updated_at']=datetime.fromtimestamp(moment,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def prune(channel):
    """What the publisher does after it confirms a new advertisement."""
    gone=set(publisher_script().superseded_advertisements(channel.legacy['assets']))
    channel.legacy['assets'][:]=[row for row in channel.legacy['assets'] if row['name'] not in gone]
    for name in gone:del channel.files[BRIDGE_FILES+name]
    return gone


@pytest.mark.parametrize('target',[None,'windows-x86_64','darwin-aarch64','linux-x86_64'])
async def test_reader_selects_the_same_release_after_the_publisher_prunes_the_catalogue(channel,target):
    hour=3600
    uploaded(channel,'2.0.0','application',START);uploaded(channel,'2.0.0','windows-x86_64',START)
    for patch in range(1,31):                                       # thirty later application releases, one each 5 hours
        version=f'3.0.{patch}';channel.application(version,f'{patch:040x}')
        uploaded(channel,version,'application',START+patch*5*hour)
        if patch in (2,9,10):
            channel.target(version,'windows-x86_64',independent=True)
            uploaded(channel,version,'windows-x86_64',START+patch*5*hour)
        if patch==4:
            channel.target(version,'darwin-aarch64',independent=True)
            uploaded(channel,version,'darwin-aarch64',START+patch*5*hour)
    before=await updates.available_release(channel.read,channel.legacy,target)
    gone=prune(channel)
    # The oldest twenty application entries and the three superseded Windows entries
    # were replaced at least 48 hours ago. Each platform keeps its newest, however old.
    assert gone=={readiness.advertisement_name(version,'application')
                  for version in ['2.0.0',*[f'3.0.{patch}' for patch in range(1,20)]]}|{
                  readiness.advertisement_name(version,'windows-x86_64')
                  for version in ['2.0.0','3.0.2','3.0.9']}
    channel.calls.clear()
    after=await updates.available_release(channel.read,channel.legacy,target)
    assert after==before
    # A platform's version can be one whose application entry is gone: 3.0.10 and 3.0.4 here.
    expected={None:'3.0.30','windows-x86_64':'3.0.10','darwin-aarch64':'3.0.4','linux-x86_64':'1.2.3'}[target]
    assert after[0]['tag_name']=='v'+expected
    assert not any(name in call for call in channel.calls for name in gone)


async def test_a_saved_listing_finds_its_entry_after_more_releases_in_a_day_than_the_retained_count(channel,tmp_path):
    from amplifier_web.update_checks import CheckCache,checking
    from amplifier_web.updates import CHECK_INTERVAL_HOURS
    publisher=publisher_script()
    # The publisher keeps a replaced entry for the longest interval that a reader can reuse a listing.
    assert publisher.LISTING_REUSE_HOURS==max(CHECK_INTERVAL_HOURS) and publisher.REPLACEMENT_MARGIN_HOURS>0
    ttl=max(CHECK_INTERVAL_HOURS)*3600
    clock=[START];cache=CheckCache(tmp_path,clock=lambda:clock[0])
    async def automatic_check():
        async with checking(cache,fresh=False,ttl=ttl):
            return await updates.available_release(channel.read,channel.legacy)
    entry=readiness.advertisement_name('2.0.0','application')
    uploaded(channel,'2.0.0','application',START-100*3600);uploaded(channel,'2.0.0','windows-x86_64',START-100*3600)
    # A reader saves the listing while 2.0.0 is the newest release.
    first=await automatic_check()
    assert first[0]['tag_name']=='v2.0.0'
    # Then 25 releases follow within 23 hours, and the publisher prunes after each one.
    for patch in range(1,26):
        clock[0]=START+patch*55*60
        version=f'3.0.{patch}';channel.application(version,f'{patch:040x}')
        uploaded(channel,version,'application',clock[0])
        assert prune(channel)==set()                                # All 26 entries stay, regardless of count.
    # One second before the saved listing expires, the reader still takes 2.0.0 from it and downloads the entry.
    clock[0]=START+ttl-1;channel.calls.clear()
    assert await automatic_check()==first
    assert BRIDGE_FILES+entry in channel.calls and not any('/assets?' in call for call in channel.calls)
    # At the interval the reader lists again and finds the newest release.
    clock[0]=START+ttl
    assert (await automatic_check())[0]['tag_name']=='v3.0.25'
    # The entry goes with the first publication 48 hours after 3.0.1 replaced it, and no earlier.
    for patch,moment,gone in ((26,START+55*60+48*3600-1,set()),(27,START+55*60+48*3600,{entry})):
        clock[0]=moment
        version=f'3.0.{patch}';channel.application(version,f'{patch:040x}')
        uploaded(channel,version,'application',moment)
        assert prune(channel)==gone
    clock[0]+=ttl
    assert (await automatic_check())[0]['tag_name']=='v3.0.27'
