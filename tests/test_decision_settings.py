import copy
from types import SimpleNamespace
import pytest
from amplifier_foundation import Bundle
from amplifier_web import decision_settings as decisions
from amplifier_web.setup import SetupManager
from amplifier_web.host.session import _apply_settings

REAL_CATALOGS = decisions.catalogs

@pytest.mark.parametrize(('row', 'expected'), [
    ({'module': 'provider-fixture', 'id': 'saved', 'instance_id': 'mounted'}, 'saved'),
    ({'module': 'provider-fixture', 'instance_id': 'mounted'}, 'mounted'),
    ({'module': 'provider-fixture'}, 'fixture'),
])
def test_decision_identity_survives_retired_image_setup(row, expected):
    assert decisions.row_id(row) == expected


@pytest.fixture
def manager(tmp_path,monkeypatch):
    def validate(row):
        if set(row)-{'model','endpoint'} or not row.get('model'):raise ValueError('Invalid decision config')
        return row
    monkeypatch.setattr(decisions,'catalogs',lambda **kwargs:{'provider-fixture':({'kind':'fixture','label':'Fixture','default_model':'test','configuration_key':'decisions'},validate)})
    result=SetupManager(tmp_path/'app')
    result.store.update(tmp_path,'global',lambda settings:settings.update({'config':{'providers':[{'module':'provider-fixture','config':{'api_key':'${FIXTURE_KEY}','default_model':'chat'}}]}}))
    return result

async def test_absence_ambient_credentials_and_registration_do_not_enable_selection(manager,tmp_path,monkeypatch):
    monkeypatch.setenv('FIXTURE_KEY','not-real')
    result=await manager.perform('providers.decisionModels',{'workspace':str(tmp_path)})
    assert result['decisionModels']['selection']=={}
    assert 'api_key' not in repr(result) and 'not-real' not in repr(result)
    bundle=Bundle(name='ordinary',tools=[{'module':'tool-existing'}]);before=copy.deepcopy(bundle.to_mount_plan())
    _apply_settings(bundle,SimpleNamespace(settings={'decision_models':{'selection':{'browser':{'mode':'decision'}}}},providers=[]))
    assert bundle.to_mount_plan()==before


async def test_connection_save_and_removal_publish_matching_decision_choices(manager,tmp_path,monkeypatch):
    monkeypatch.setenv('FIXTURE_KEY','synthetic-account-key')
    before=copy.deepcopy(manager.config(tmp_path).providers)
    result=await manager.perform('providers.save',{'workspace':str(tmp_path),'scope':'global',
        'id':'new-account','module':'provider-fixture','apiKeyEnv':'FIXTURE_KEY','config':{'chat_enabled':False}})
    assert {row['id'] for row in result['decisionModels']['catalog']}=={'fixture','new-account'}
    assert result['decisionModels']['selection']=={} and result['decisionModels']['backends']=={}
    assert result['decisionModelsError'] is None
    assert manager.config(tmp_path).providers[0]==before[0]
    assert 'synthetic-account-key' not in repr(result)
    result=await manager.perform('providers.remove',{'workspace':str(tmp_path),'scope':'global','id':'new-account'})
    assert [row['id'] for row in result['decisionModels']['catalog']]==['fixture']
    assert result['decisionModels']['selection']=={}


async def test_optional_metadata_failure_does_not_report_committed_account_as_failed(manager,tmp_path,monkeypatch):
    def broken(*args):raise RuntimeError('private provider detail')
    with monkeypatch.context() as patch:
        patch.setattr(decisions,'describe',broken)
        result=await manager.perform('providers.save',{'workspace':str(tmp_path),'scope':'global',
            'id':'new-account','module':'provider-fixture','config':{'default_model':'ordinary'}})
    assert any(row['id']=='new-account' for row in result['providers'])
    assert result['decisionModelsError'] and 'private provider detail' not in repr(result)
    assert 'decisionModels' not in result
    refreshed=await manager.perform('providers.decisionModels',{'workspace':str(tmp_path)})
    assert refreshed['decisionModelsError'] is None
    assert {row['id'] for row in refreshed['decisionModels']['catalog']}=={'fixture','new-account'}

def test_optional_catalog_failure_isolated(monkeypatch):
    class Broken:
        def load(self):raise ImportError('removed')
    monkeypatch.setattr(decisions,'entry_points',lambda **kwargs:[Broken()])
    assert decisions.describe({})['catalog']==[]


def test_installed_decision_services_can_be_connected_without_enabling_them(monkeypatch):
    definition={'label':'Specialist','configuration_key':'decisions','decision_only':True,
                'connection':{'auth':'key','endpoint':True,'description':'Connect your service.'}}
    monkeypatch.setattr(decisions,'catalogs',lambda:{'provider-specialist':(definition,lambda value:value)})
    value=decisions.describe({})
    assert value['services']==[{'module':'provider-specialist','name':'Specialist','decisionOnly':True,
                               'auth':'key','endpoint':True,'description':'Connect your service.'}]
    assert value['catalog']==[] and value['selection']=={} and value['backends']=={}
    value['services'][0]['auth']='changed'
    assert definition['connection']['auth']=='key'


async def test_decision_only_connection_never_enters_cli_providers(manager, tmp_path, monkeypatch):
    definitions = decisions.catalogs()
    definitions['provider-fixture'][0]['decision_only'] = True
    monkeypatch.setattr(decisions, 'catalogs', lambda **kwargs: definitions)
    await manager.perform('providers.save', {
        'workspace': str(tmp_path), 'scope': 'global', 'id': 'specialist',
        'module': 'provider-fixture', 'config': {'api_key': '${SYNTHETIC_ONLY}'}})
    saved = manager.store.read(tmp_path, 'global')
    assert not saved['config']['providers']
    assert saved['decision_models']['connections']['specialist']['config']['api_key'] == '${SYNTHETIC_ONLY}'
    assert manager.config(tmp_path).providers == []


@pytest.mark.parametrize('identity_fields, public_id', [
    ({}, 'fixture'), ({'instance_id': 'mounted'}, 'mounted'), ({'id': 'saved'}, 'saved')])
async def test_dedicated_legacy_identity_survives_edit_and_scoped_remove(manager, tmp_path, monkeypatch, identity_fields, public_id):
    definitions = decisions.catalogs()
    definitions['provider-fixture'][0]['decision_only'] = True
    monkeypatch.setattr(decisions, 'catalogs', lambda **kwargs: definitions)
    manager.store.update(tmp_path, 'global', lambda value: value.clear())
    manager.store.update(tmp_path, 'global', lambda value: value.update(config={'providers': [{
        'module': 'provider-fixture', **identity_fields,
        'config': {'api_key': '${FIXTURE_KEY}', 'chat_enabled': False}}]}))
    result = await manager.perform('providers.save', {
        'workspace': str(tmp_path), 'scope': 'global', 'id': public_id, 'module': 'provider-fixture',
        'config': {'api_key': '${FIXTURE_KEY}', 'chat_enabled': False, 'opaque': 'edited'}})
    assert [row['id'] for row in result['providers']] == [public_id]
    assert manager.config(tmp_path).connections[0]['config']['opaque'] == 'edited'
    await manager.perform('providers.remove', {'workspace': str(tmp_path), 'scope': 'local', 'id': public_id})
    assert manager.config(tmp_path).saved_connections[0]['enabled'] is False
    assert manager.config(tmp_path).providers == []
    assert manager.store.read(tmp_path, 'local').get('config', {}).get('providers', []) == []
    assert manager.store.read(tmp_path, 'global')['config']['providers'] == []


async def test_all_account_reorder_preserves_client_contract_without_llm_pollution(manager, tmp_path, monkeypatch):
    definitions = decisions.catalogs()
    definitions['provider-only'] = ({'decision_only': True, 'label': 'Only', 'configuration_key': 'decisions'}, lambda row: row)
    monkeypatch.setattr(decisions, 'catalogs', lambda **kwargs: definitions)
    await manager.perform('providers.save', {'workspace': str(tmp_path), 'scope': 'global',
        'id': 'only', 'module': 'provider-only', 'config': {'priority': 200}})
    result = await manager.perform('providers.reorder', {'workspace': str(tmp_path), 'scope': 'global',
        'ids': ['only', 'fixture'], 'expectedIds': ['fixture', 'only']})
    assert [row['id'] for row in result['providers']] == ['only', 'fixture']
    saved = manager.store.read(tmp_path, 'global')
    assert len(saved['config']['providers']) == 1
    assert saved['decision_models']['connections']['only']['config']['priority'] == 1


async def test_advanced_decision_config_edit_routes_to_dedicated_owner(manager, tmp_path):
    await manager.perform('providers.save', {'workspace':str(tmp_path), 'scope':'global',
        'id':'fixture', 'module':'provider-fixture', 'config':{'api_key':'${FIXTURE_KEY}',
        'default_model':'chat', 'decisions':{'enabled':True,'backends':{'custom':{'model':'test'}}}}})
    row = manager.config(tmp_path).connections[0]
    raw = copy.deepcopy(row['config'])
    raw['decisions']['backends']['custom']['model'] = 'advanced-edit'
    await manager.perform('providers.save', {'workspace': str(tmp_path), 'scope': 'global',
        'id': 'fixture', 'module': 'provider-fixture', 'config': raw})
    assert manager.config(tmp_path).connections[0]['config']['decisions']['backends']['custom']['model'] == 'advanced-edit'
    assert 'decisions' not in manager.store.read(tmp_path, 'global')['config']['providers'][0]['config']
    raw.pop('decisions')
    await manager.perform('providers.save', {'workspace': str(tmp_path), 'scope': 'global',
        'id': 'fixture', 'module': 'provider-fixture', 'config': raw})
    assert 'decisions' not in manager.config(tmp_path).connections[0]['config']
    assert manager.store.read(tmp_path)['decision_models']['connections'] == {}


async def test_conditional_account_role_change_refuses_before_publication(manager, tmp_path, monkeypatch):
    definitions = decisions.catalogs()
    definitions['provider-conditional'] = ({'label': 'Conditional', 'configuration_key': 'decisions',
        'decision_only_when': {'chat_enabled': False}}, lambda value: value)
    monkeypatch.setattr(decisions, 'catalogs', lambda **kwargs: definitions)
    await manager.perform('providers.save', {'workspace': str(tmp_path), 'scope': 'global',
        'id': 'conditional', 'module': 'provider-conditional', 'config': {'chat_enabled': False}})
    before = manager.store.read(tmp_path)
    with pytest.raises(ValueError, match='new connection'):
        await manager.perform('providers.save', {'workspace': str(tmp_path), 'scope': 'global',
            'id': 'conditional', 'module': 'provider-conditional', 'config': {'chat_enabled': True}})
    assert manager.store.read(tmp_path) == before
    await manager.perform('providers.remove', {'workspace': str(tmp_path), 'scope': 'global', 'id': 'conditional'})
    await manager.perform('providers.save', {'workspace': str(tmp_path), 'scope': 'global',
        'id': 'conditional', 'module': 'provider-conditional', 'config': {'chat_enabled': False}})
    assert next(row for row in manager.config(tmp_path).saved_connections
                if row.get('id') == 'conditional')['enabled'] is True
    before = manager.store.read(tmp_path)
    with pytest.raises(ValueError, match='new connection'):
        await manager.perform('providers.save', {'workspace': str(tmp_path), 'scope': 'global',
            'id': 'conditional', 'module': 'provider-unknown', 'config': {'default_model': 'chat'}})
    assert manager.store.read(tmp_path) == before


async def test_ambiguous_metadata_never_classifies_new_connection_as_dedicated(manager, tmp_path, monkeypatch):
    from types import SimpleNamespace
    def declaration(decision_only):
        return {'schema_version': 2, 'provider_module': 'provider-ambiguous',
            'validate': lambda row: row, 'backends': [{'label': 'Ambiguous', 'configuration_key': 'decisions',
                'decision_only': decision_only}], 'runtime': {'kind': 'hook', 'module': 'hooks-ambiguous'}}
    entries = [SimpleNamespace(load=lambda value=value: lambda: value)
               for value in (declaration(True), declaration(False))]
    monkeypatch.setattr(decisions, 'catalogs', REAL_CATALOGS)
    monkeypatch.setattr(decisions, 'entry_points', lambda **kwargs: entries)
    result = await manager.perform('providers.save', {'workspace': str(tmp_path), 'scope': 'global',
        'id': 'ambiguous', 'module': 'provider-ambiguous', 'config': {'default_model': 'chat'}})
    assert any(row['id'] == 'ambiguous' for row in result['providers'])
    saved = manager.store.read(tmp_path)
    assert any(row['id'] == 'ambiguous' for row in saved['config']['providers'] if row.get('id'))
    assert 'ambiguous' not in saved.get('decision_models', {}).get('connections', {})

def test_conditional_hook_catalog_offers_a_decision_connection_without_changing_chat_metadata(monkeypatch):
    definition={'schema_version':2,'provider_module':'provider-mixed','validate':lambda value:value,
        'runtime':{'kind':'hook','module':'hooks-mixed-decisions','when':{'chat_enabled':False}},
        'backends':[{'label':'Mixed decisions','configuration_key':'decisions',
                     'connection':{'auth':'key','endpoint':True}}]}
    class Entry:
        def load(self):return lambda:definition
    monkeypatch.setattr(decisions,'entry_points',lambda **kwargs:[Entry()])
    value=decisions.describe({})
    assert value['services']==[{'module':'provider-mixed','name':'Mixed decisions','decisionOnly':True,
        'decisionOnlyWhen':{'chat_enabled':False},'auth':'key','endpoint':True}]
    assert 'decision_only' not in definition['backends'][0]
    assert value['selection']=={} and value['backends']=={}
