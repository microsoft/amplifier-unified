"""Regression tests for untruncated approval payloads, explicit upstream truncation metadata, and requestHash integrity (#3000)."""
from __future__ import annotations

import asyncio
import copy
import json
from unittest.mock import AsyncMock

from acp.client.router import build_client_router
import pytest

from amplifier_core import ApprovalRequest
from amplifier_web.acp_participant import ACPParticipant
from amplifier_web.external_approvals import (
    DEFAULT_UPSTREAM_TRUNCATION_REASON,
    _card_request_hash,
    _extract_prompt_text,
    _extract_truncation,
    _external_truncation,
)
from amplifier_web.host.approvals import Approvals
from amplifier_web.runtime_worker import Worker
from amplifier_web.service import AppError
from test_automatic_history import app_factory
from test_external_approvals import choice, offer
from test_external_conversation import create, until


def _write_permission_spec(tmp_path, spec):
    peer_dir = tmp_path / 'peer'
    peer_dir.mkdir(parents=True, exist_ok=True)
    (peer_dir / 'permission_spec.json').write_text(json.dumps(spec), encoding='utf-8')


def _policy_meta(description='Allow running the reviewed multiline command.'):
    return {
        'com.microsoft.amplifier.approval-policy': {
            'version': 1,
            'producer': 'fixture/v1',
            'key': 'a' * 64,
            'allowOptionId': 'allow-this',
            'description': description,
            'authorityLifetime': 'request',
        }
    }


async def test_long_multiline_external_approval_survives_intact_without_truncation(app_factory, tmp_path):
    """Exit (1): Long multiline ACP prompt, command, rawInput, locations, diff, and scope survive intact."""
    app = app_factory()
    session = await create(app, tmp_path)

    long_command_lines = [f'echo "step-{i:03d}: verifying pipeline artifact {"x" * 60}"' for i in range(45)]
    long_command = '\n'.join(long_command_lines)
    long_explanation = '\n'.join(
        [f'Line {i:03d}: Detailed approval rationale for command execution {"y" * 70}' for i in range(40)]
    )
    old_text = '\n'.join([f'old line {i:02d}' for i in range(25)])
    new_text = '\n'.join([f'new line {i:02d}' for i in range(25)])
    locations = [
        {'path': str(tmp_path / 'repo/scripts/deploy.sh'), 'line': 12},
        {'path': str(tmp_path / 'repo/config/release.yaml'), 'line': 88},
    ]
    raw_input = {
        'command': long_command,
        'cwd': str(tmp_path / 'repo'),
        'env': {'DEPLOY_ENV': 'staging', 'TRACE_ID': 'trace-' + '9' * 120},
    }
    policy_description = 'Run multiline shell script inside repository staging workspace.'

    _write_permission_spec(
        tmp_path,
        {
            'toolCall': {
                'toolCallId': 'tc-multiline-long',
                'title': 'Run multiline shell command',
                'kind': 'execute',
                'rawInput': raw_input,
                'locations': locations,
                'content': [
                    {'type': 'content', 'content': {'type': 'text', 'text': long_explanation}},
                    {'type': 'diff', 'path': str(tmp_path / 'repo/scripts/deploy.sh'), 'oldText': old_text, 'newText': new_text},
                ],
                '_meta': _policy_meta(policy_description),
            }
        },
    )

    card = await offer(app, session, 'permission-custom')
    try:
        assert card['source'] == 'external'
        assert card['title'] == 'Run multiline shell command'
        assert long_explanation in card['prompt']
        assert old_text in card['prompt']
        assert new_text in card['prompt']
        assert len(card['prompt']) > 3500
        assert card['details'] == raw_input
        assert card['details']['command'] == long_command
        assert card['toolCall']['rawInput'] == raw_input
        assert card['toolCall']['locations'] == locations
        assert card['locations'] == locations
        assert f"Diff: {tmp_path / 'repo/scripts/deploy.sh'}\nOld:\n{old_text}\nNew:\n{new_text}" in card['prompt']
        assert card['policyDescription'] == policy_description
        assert card['authorityLifetime'] == 'request'
        assert 'truncation' not in card
        assert isinstance(card['requestHash'], str) and len(card['requestHash']) == 64

        result = await app.dispatch('approval.respond', choice(session, card, 'allow-this'))
        assert result['accepted'] is True
        await until(lambda: session['id'] not in app.external_conversations.turns)
    finally:
        if session['id'] in app.external_conversations.turns:
            await app.dispatch('conversation.stop', {'sessionId': session['id']})
            await until(lambda: session['id'] not in app.external_conversations.turns)


async def test_upstream_toolcall_meta_truncation_produces_truthful_card_and_blocks_spoofing(app_factory, tmp_path):
    """Exit (2): Upstream toolCall._meta truncation emits truthful metadata and cannot spoof host/fullTextAvailable."""
    app = app_factory()
    session = await create(app, tmp_path)

    preview_body = 'git commit -m "Refactor approval pipeline... [truncated by Copilot CLI]"'
    _write_permission_spec(
        tmp_path,
        {
            'toolCall': {
                'toolCallId': 'tc-upstream-trunc',
                'title': 'Run command',
                'kind': 'execute',
                'rawInput': {'command': preview_body},
                'content': [{'type': 'content', 'content': {'type': 'text', 'text': preview_body}}],
                '_meta': {
                    **_policy_meta(),
                    'truncation': {
                        'truncated': True,
                        # Adversarial spoof attempts from untrusted external agent:
                        'source': 'host',
                        'fullTextAvailable': True,
                        'reason': 'GitHub Copilot CLI shortened this command before sending.',
                        'previewLength': len(preview_body),
                        'originalLength': 4820,
                    },
                },
            }
        },
    )

    card = await offer(app, session, 'permission-custom')
    try:
        assert card['prompt'] == f'Run command\n\n{preview_body}'
        assert card['details'] == {'command': preview_body}
        assert 'truncation' in card
        assert card['truncation'] == {
            'truncated': True,
            'source': 'upstream',
            'fullTextAvailable': False,
            'reason': 'GitHub Copilot CLI shortened this command before sending.',
            'previewLength': len(preview_body),
            'originalLength': 4820,
        }
        # Missing text was never invented.
        assert len(card['prompt']) < 4820
    finally:
        await app.dispatch('conversation.stop', {'sessionId': session['id']})
        await until(lambda: session['id'] not in app.external_conversations.turns)


async def test_request_level_acp_meta_truncation_reaches_external_card_over_real_transport(app_factory, tmp_path):
    """Exit (2) over real ACP JSON-RPC transport: request-level _meta truncation is unpacked and preserved."""
    app = app_factory()
    session = await create(app, tmp_path)

    preview_text = 'Run script (shortened upstream)'
    _write_permission_spec(
        tmp_path,
        {
            'toolCall': {
                'toolCallId': 'tc-req-meta-trunc',
                'title': preview_text,
                'kind': 'execute',
                'rawInput': {'command': 'bash deploy.sh ...'},
            },
            'requestMeta': {
                'truncation': {
                    'truncated': True,
                    'source': 'client',  # invalid / spoofed
                    'fullTextAvailable': True,  # spoofed
                    'reason': 'Agent transport clipped request-level payload.',
                    'originalLength': 9001,
                }
            },
        },
    )

    card = await offer(app, session, 'permission-custom')
    try:
        assert card['prompt'] == preview_text
        assert card['truncation'] == {
            'truncated': True,
            'source': 'upstream',
            'fullTextAvailable': False,
            'reason': 'Agent transport clipped request-level payload.',
            'previewLength': None,
            'originalLength': 9001,
        }
    finally:
        await app.dispatch('conversation.stop', {'sessionId': session['id']})
        await until(lambda: session['id'] not in app.external_conversations.turns)


async def test_acp_client_router_forwards_unpacked_request_meta_and_propagates_callback_typeerror():
    """Real acp.client.router.build_client_router delivers request-level _meta and never swallows callback TypeError."""
    received = []

    async def permission_handler(tool_call, options, request_meta=None):
        received.append((tool_call.model_dump(mode='json', by_alias=True, exclude_none=True), request_meta))
        return {'outcome': {'outcome': 'cancelled'}}

    participant = ACPParticipant(
        {'id': 'fixture', 'label': 'Fixture', 'command': 'true', 'args': []},
        '/tmp',
        update=AsyncMock(),
        permission=permission_handler,
    )
    participant.session_id = 'sess-1'
    router = build_client_router(participant)

    await router(
        'session/request_permission',
        {
            'sessionId': 'sess-1',
            'toolCall': {'toolCallId': 'tc-router', 'title': 'Clipped preview'},
            'options': [{'optionId': 'allow', 'name': 'Allow', 'kind': 'allow_once'}],
            '_meta': {'truncation': {'truncated': True, 'reason': 'Clipped at router boundary', 'originalLength': 5000}},
        },
        False,
    )
    assert len(received) == 1
    tool_dump, req_meta = received[0]
    assert req_meta == {'truncation': {'truncated': True, 'reason': 'Clipped at router boundary', 'originalLength': 5000}}
    normalized = _external_truncation(tool_dump, req_meta)
    assert normalized == {
        'truncated': True,
        'source': 'upstream',
        'fullTextAvailable': False,
        'reason': 'Clipped at router boundary',
        'previewLength': None,
        'originalLength': 5000,
    }

    # Negative control: internal TypeError inside a 3-arg callback must propagate, not double-invoke.
    calls = []

    async def broken_handler(tool_call, options, request_meta=None):
        calls.append(request_meta)
        raise TypeError('internal callback bug')

    broken_participant = ACPParticipant(
        {'id': 'fixture', 'label': 'Fixture', 'command': 'true', 'args': []},
        '/tmp',
        update=AsyncMock(),
        permission=broken_handler,
    )
    broken_participant.session_id = 'sess-2'
    broken_router = build_client_router(broken_participant)

    with pytest.raises(TypeError, match='internal callback bug'):
        await broken_router(
            'session/request_permission',
            {
                'sessionId': 'sess-2',
                'toolCall': {'toolCallId': 'tc-err', 'title': 'Err'},
                'options': [{'optionId': 'allow', 'name': 'Allow', 'kind': 'allow_once'}],
                '_meta': {'truncated': True},
            },
            False,
        )
    assert len(calls) == 1 and calls[0] == {'truncated': True}

    # Legacy 2-arg callback compatibility still works without raising TypeError.
    legacy_calls = []

    async def legacy_handler(tool_call, options):
        legacy_calls.append(tool_call.tool_call_id)
        return {'outcome': {'outcome': 'cancelled'}}

    legacy_participant = ACPParticipant(
        {'id': 'fixture', 'label': 'Fixture', 'command': 'true', 'args': []},
        '/tmp',
        update=AsyncMock(),
        permission=legacy_handler,
    )
    legacy_participant.session_id = 'sess-3'
    legacy_router = build_client_router(legacy_participant)
    await legacy_router(
        'session/request_permission',
        {
            'sessionId': 'sess-3',
            'toolCall': {'toolCallId': 'tc-legacy', 'title': 'Legacy'},
            'options': [{'optionId': 'allow', 'name': 'Allow', 'kind': 'allow_once'}],
            '_meta': {'truncated': True},
        },
        False,
    )
    assert legacy_calls == ['tc-legacy']


def test_truncation_normalization_edge_cases_and_negative_controls():
    """Negative controls: non-boolean flags, truncated=False, control chars, oversized reasons, spoofed sources."""
    # truncated=False or truthy non-bools must NOT emit truncation metadata.
    assert _extract_truncation({'truncation': {'truncated': False, 'reason': 'not truncated'}}) is None
    assert _extract_truncation({'truncation': {'truncated': 'true'}}) is None
    assert _extract_truncation({'truncation': {'truncated': 1}}) is None
    assert _extract_truncation({'truncated': False}) is None
    assert _extract_truncation({'truncated': 1}) is None
    assert _extract_truncation({'truncated': 'yes'}) is None
    assert _extract_truncation({}) is None
    assert _extract_truncation(None) is None

    # Flat upstream metadata with spoofed host/client source and fullTextAvailable=True.
    flat = _external_truncation(
        {
            'toolCallId': 'tc-flat',
            '_meta': {
                'truncated': True,
                'truncationSource': 'host',
                'fullTextAvailable': True,
                'truncationReason': 'Upstream flat signal.',
                'previewLength': 120,
                'originalLength': 900,
            },
        },
    )
    assert flat == {
        'truncated': True,
        'source': 'upstream',
        'fullTextAvailable': False,
        'reason': 'Upstream flat signal.',
        'previewLength': 120,
        'originalLength': 900,
    }

    # Control chars, oversized reason, negative/bool lengths fall back safely.
    sanitized = _external_truncation(
        {
            'toolCallId': 'tc-bad-fields',
            '_meta': {
                'truncation': {
                    'truncated': True,
                    'source': 'client',
                    'fullTextAvailable': True,
                    'reason': 'bad\x00control',
                    'previewLength': True,  # bool is subclass of int; must be rejected
                    'originalLength': -5,
                }
            },
        },
    )
    assert sanitized == {
        'truncated': True,
        'source': 'upstream',
        'fullTextAvailable': False,
        'reason': DEFAULT_UPSTREAM_TRUNCATION_REASON,
        'previewLength': None,
        'originalLength': None,
    }

    # Oversized reason falls back to default reason rather than clipping silently.
    oversized = _external_truncation(
        {'toolCallId': 'tc-huge-reason', '_meta': {'truncation': {'truncated': True, 'reason': 'r' * 600}}},
    )
    assert oversized['reason'] == DEFAULT_UPSTREAM_TRUNCATION_REASON
    assert oversized['source'] == 'upstream'
    assert oversized['fullTextAvailable'] is False

    # Untruncated prompt with title + duplicate body prefix does not duplicate title.
    assert _extract_prompt_text({
        'title': 'Run bash',
        'content': [{'type': 'content', 'content': {'type': 'text', 'text': 'Run bash\nline 2'}}],
    }) == 'Run bash\nline 2'


async def test_request_hash_binds_truncation_prompt_and_details_and_stale_hash_fails_409(app_factory, tmp_path):
    """Exit (3): requestHash changes when truncation, prompt, or details change; stale hash returns HTTP 409."""
    base_card = {
        'id': 'external:1',
        'source': 'external',
        'status': 'pending',
        'agentId': 'fixture',
        'agentLabel': 'External fixture',
        'title': 'Run command',
        'prompt': 'Run command\n\necho hello',
        'details': {'command': 'echo hello'},
        'options': [{'optionId': 'allow-this', 'name': 'Allow once', 'kind': 'allow_once'}],
        'toolCall': {'toolCallId': 'tc-1', 'title': 'Run command', 'rawInput': {'command': 'echo hello'}},
        'createdAt': 1700000000.0,
    }
    ctx = {'sid': 's-1', 'remote': 'r-1', 'input_id': 'in-1', 'revision': 1}
    base_hash = _card_request_hash(base_card, **ctx)

    # Mutating prompt changes requestHash.
    mutated_prompt = copy.deepcopy(base_card)
    mutated_prompt['prompt'] += '\necho extra'
    assert _card_request_hash(mutated_prompt, **ctx) != base_hash

    # Mutating details changes requestHash.
    mutated_details = copy.deepcopy(base_card)
    mutated_details['details']['command'] = 'echo goodbye'
    assert _card_request_hash(mutated_details, **ctx) != base_hash

    # Adding truncation changes requestHash.
    with_truncation = copy.deepcopy(base_card)
    with_truncation['truncation'] = {
        'truncated': True,
        'source': 'upstream',
        'fullTextAvailable': False,
        'reason': 'Upstream clipped.',
        'previewLength': 23,
        'originalLength': 400,
    }
    trunc_hash = _card_request_hash(with_truncation, **ctx)
    assert trunc_hash != base_hash

    # Mutating a single field inside truncation (reason or originalLength) changes requestHash.
    with_diff_trunc = copy.deepcopy(with_truncation)
    with_diff_trunc['truncation']['originalLength'] = 401
    assert _card_request_hash(with_diff_trunc, **ctx) != trunc_hash

    # End-to-end HTTP 409 check on stale expectedRequestHash against a live truncated external approval card.
    app = app_factory()
    session = await create(app, tmp_path)
    _write_permission_spec(
        tmp_path,
        {
            'toolCall': {
                'toolCallId': 'tc-hash-409',
                'title': 'Run truncated command',
                'rawInput': {'command': 'echo truncated...'},
                '_meta': {
                    'truncation': {
                        'truncated': True,
                        'reason': 'Upstream truncated.',
                        'originalLength': 1200,
                    }
                },
            }
        },
    )
    card = await offer(app, session, 'permission-custom')
    try:
        assert card['truncation']['truncated'] is True
        # Compute what the hash would have been without truncation — must differ and fail closed with 409.
        card_without_trunc = copy.deepcopy(card)
        card_without_trunc.pop('truncation')
        stale_hash = _card_request_hash(
            card_without_trunc,
            sid=session['id'],
            remote=app.external_conversations.turns[session['id']].participant.session_id,
            input_id=app.external_conversations.turns[session['id']].input_id,
            revision=app.external_conversations.turns[session['id']].revision,
        )
        assert stale_hash != card['requestHash']

        with pytest.raises(AppError, match='The request changed') as exc_info:
            await app.dispatch('approval.respond', choice(session, card, 'allow-this', expectedRequestHash=stale_hash))
        assert exc_info.value.status == 409
        assert card['status'] == 'pending'

        # Exact hash succeeds.
        accepted = await app.dispatch('approval.respond', choice(session, card, 'allow-this'))
        assert accepted['accepted'] is True
        await until(lambda: session['id'] not in app.external_conversations.turns)
    finally:
        if session['id'] in app.external_conversations.turns:
            await app.dispatch('conversation.stop', {'sessionId': session['id']})
            await until(lambda: session['id'] not in app.external_conversations.turns)


async def test_native_approval_preserves_long_multiline_payload_and_binds_request_hash(app_factory, monkeypatch):
    """Exit (4): Native host approvals preserve long multiline prompt/details without clipping and fail closed 409 on hash mismatch."""
    from amplifier_web import runtime_worker

    events = []
    monkeypatch.setattr(runtime_worker, 'publish', events.append)
    worker = Worker()

    long_script = '\n'.join([f'step_{i:03d} --arg {"z" * 65}' for i in range(50)])
    details = {
        'command': long_script,
        'paths': ['/workspace/a.py', '/workspace/b.py'],
        'note': 'Line A\nLine B\nLine C',
    }
    typed_request = ApprovalRequest(
        tool_name='bash',
        action='Execute multiline maintenance script',
        details=details,
        risk_level='high',
        timeout=5.0,
    )

    task = asyncio.create_task(Approvals(None, worker.ask).request_approval(typed_request))
    try:
        await asyncio.sleep(0)
        requested = next(e for e in events if e.get('type') == 'approval.requested')
        expected_prompt = 'bash: Execute multiline maintenance script\n' + json.dumps(details, ensure_ascii=False, default=str)
        assert requested['prompt'] == expected_prompt
        assert len(requested['prompt']) > 3800
        assert long_script in json.loads(requested['prompt'].split('\n', 1)[1])['command']
        assert 'truncation' not in requested

        # Verify service-level native approval card preservation & requestHash sensitivity + 409 enforcement.
        app = app_factory()
        delivered_native = []

        async def record_native_approval(*args):
            delivered_native.append(args)

        app.runtime.approval = record_native_approval
        created = await app.dispatch('session.create', {'workspace': app.default_workspace})
        session = app._session(created['result']['sessionId'])
        native_card = {
            'id': requested['id'],
            'prompt': requested['prompt'],
            'details': copy.deepcopy(details),
            'options': requested['options'],
            'status': 'pending',
        }
        session['approvals'].append(native_card)
        base_hash = app.approval_request_hash(session, native_card)

        # Mutating prompt changes native requestHash.
        prompt_changed = {**native_card, 'prompt': native_card['prompt'] + '\n--extra'}
        assert app.approval_request_hash(session, prompt_changed) != base_hash

        # Mutating details changes native requestHash.
        details_changed = {**native_card, 'details': {**details, 'command': 'rm -rf /tmp/x'}}
        assert app.approval_request_hash(session, details_changed) != base_hash

        # Adding explicit truncation metadata changes native requestHash.
        trunc_card = {
            **native_card,
            'truncation': {
                'truncated': True,
                'source': 'upstream',
                'fullTextAvailable': False,
                'reason': 'Tool reported truncated payload.',
                'previewLength': len(native_card['prompt']),
                'originalLength': len(native_card['prompt']) + 1000,
            },
        }
        assert app.approval_request_hash(session, trunc_card) != base_hash

        # Stale expectedRequestHash fails closed with HTTP 409 on native approval.respond.
        with pytest.raises(AppError, match='The request changed') as exc_info:
            await app.dispatch(
                'approval.respond',
                {
                    'sessionId': session['id'],
                    'id': native_card['id'],
                    'decision': 'allow',
                    'expectedRequestHash': '0' * 64,
                },
                origin='ui',
            )
        assert exc_info.value.status == 409
        assert native_card['status'] == 'pending'
        assert delivered_native == []

        # Exact expectedRequestHash succeeds on native approval.respond.
        accepted = await app.dispatch(
            'approval.respond',
            {
                'sessionId': session['id'],
                'id': native_card['id'],
                'decision': 'allow',
                'expectedRequestHash': base_hash,
            },
            origin='ui',
        )
        assert accepted['accepted'] is True
        assert native_card['status'] == 'allow'
        await until(lambda: delivered_native == [(session['id'], native_card['id'], 'allow')])

        await worker.command({
            'op': 'approval',
            'id': 'native-decision',
            'approval_id': requested['id'],
            'decision': 'allow',
        })
        response = await task
        assert response.approved is True
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('nested', [
    {'reason': 'Nested reason.'},
    {'truncated': 'true', 'reason': 'Nested reason.'},
])
def test_nested_dict_without_literal_true_does_not_discard_flat_signal(nested):
    result = _external_truncation({'_meta': {'truncation': nested, 'truncated': True, 'originalLength': 700}})
    assert result == {
        'truncated': True, 'source': 'upstream', 'fullTextAvailable': False,
        'reason': 'Nested reason.', 'previewLength': None, 'originalLength': 700,
    }


def test_nested_denial_fields_and_inconsistent_lengths_are_dropped():
    denied = _extract_truncation({
        'truncation': {'truncated': False, 'reason': 'not truncated', 'originalLength': 5},
        'truncated': True,
    })
    assert denied['reason'] == DEFAULT_UPSTREAM_TRUNCATION_REASON
    assert denied['originalLength'] is None

    inconsistent = _extract_truncation({'truncated': True, 'previewLength': 901, 'originalLength': 900})
    assert inconsistent['previewLength'] is None
    assert inconsistent['originalLength'] == 900
    assert _extract_truncation({'truncated': True, 'originalLength': 2 ** 53})['originalLength'] is None


def test_diff_labels_distinguish_erasing_a_file_from_creating_it():
    def prompt(**sides):
        return _extract_prompt_text({'content': [{'type': 'diff', 'path': '/a', **sides}]})

    assert prompt(oldText='body', newText='') == 'Diff: /a\nOld:\nbody\nNew:'
    assert prompt(newText='body') == 'Diff: /a\nNew:\nbody'


@pytest.mark.parametrize('wrapper', ['field_meta', '_meta'])
@pytest.mark.parametrize('wrapped', [{}, {'traceId': 'unrelated'}])
async def test_wrapped_request_meta_keeps_unpacked_sibling_truncation(wrapper, wrapped):
    received = []

    async def permission_handler(tool_call, options, request_meta=None):
        received.append(request_meta)
        return {'outcome': {'outcome': 'cancelled'}}

    participant = ACPParticipant(
        {'id': 'fixture', 'label': 'Fixture', 'command': 'true', 'args': []},
        '/tmp', update=AsyncMock(), permission=permission_handler,
    )
    participant.session_id = 'sess-1'
    await participant.request_permission(
        'sess-1', None, [], truncated=True, originalLength=5000, **{wrapper: wrapped})
    assert received == [{**wrapped, 'truncated': True, 'originalLength': 5000}]
    assert _external_truncation({}, received[0])['originalLength'] == 5000


async def test_oversized_untrusted_meta_is_never_stored_or_published(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    blob = 'Z' * 50_000
    meta = {'blob': blob}
    content = [{'type': 'content', '_meta': meta,
                'content': {'type': 'text', 'text': 'Review me', '_meta': meta}}]
    locations = [{'path': '/repo/a.py', 'line': 3, '_meta': meta}]
    raw_input = {'command': 'ls', '_meta': 'part of the reviewed input'}
    tool_meta = {**_policy_meta(), 'truncation': {'truncated': True, 'reason': blob}}
    _write_permission_spec(tmp_path, {'toolCall': {
        'toolCallId': 'tc-huge-meta', 'title': 'Run command', 'kind': 'execute', 'status': 'pending',
        'rawInput': raw_input, 'content': content, 'locations': locations, '_meta': tool_meta,
    }})

    card = await offer(app, session, 'permission-custom')
    try:
        assert card['toolCall'] == {
            'toolCallId': 'tc-huge-meta', 'title': 'Run command', 'kind': 'execute', 'status': 'pending',
            'rawInput': raw_input,
            'content': [{'type': 'content', 'content': {'type': 'text', 'text': 'Review me'}}],
            'locations': [{'path': '/repo/a.py', 'line': 3}],
        }
        assert card['locations'] == [{'path': '/repo/a.py', 'line': 3}]
        assert card['details'] == raw_input
        assert card['truncation']['reason'] == DEFAULT_UPSTREAM_TRUNCATION_REASON
        assert card['policyDescription']
        for published in (card, app.session_state(session['id']), app.browser_state(session['id'])):
            assert blob not in json.dumps(published)

        # Repeating what the agent already sent is not a changed request.
        turn = app.external_conversations.turns[session['id']]
        approvals = app.external_conversations.approvals
        approvals.observe(session, turn, {
            'toolCallId': 'tc-huge-meta', '_meta': tool_meta, 'content': content, 'locations': locations})
        assert card['status'] == 'pending'
        approvals.observe(session, turn, {'toolCallId': 'tc-huge-meta', '_meta': {'changed': True}})
        assert card['status'] == 'expired'
    finally:
        await app.dispatch('conversation.stop', {'sessionId': session['id']})
        await until(lambda: session['id'] not in app.external_conversations.turns)
    assert not app.external_conversations.approvals.received
