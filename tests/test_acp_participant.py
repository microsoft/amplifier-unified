import asyncio
import json
from pathlib import Path
import sys

import pytest

from amplifier_web.acp_participant import ACPParticipant


def peer(tmp_path, *, resume=True):
    return {'id': 'fixture', 'label': 'External fixture', 'command': sys.executable,
            'args': [str(Path(__file__).parent / 'fixtures/external_acp_agent.py'),
                     str(tmp_path / 'peer'), *([] if resume else ['--no-resume'])]}


def operations(tmp_path):
    path = tmp_path / 'peer/operations.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def deny(_tool, _options):
    return {'outcome': {'outcome': 'cancelled'}}


async def test_new_stream_and_same_identity_resume_without_prompt_replay(tmp_path):
    binding, updates = {}, []

    async def save(value):
        binding.update(value)

    async def update(value):
        updates.append(value)

    first = ACPParticipant(peer(tmp_path), str(tmp_path), update=update, permission=deny)
    try:
        await first.connect(binding, save)
        identity = binding['sessionId']
        assert binding['capabilities']['resume'] is True
        assert (await first.prompt('first')).stop_reason == 'end_turn'
        assert ''.join(row['content']['text'] for row in updates) == 'Reply: first'
    finally:
        await first.close()
    second = ACPParticipant(peer(tmp_path), str(tmp_path), update=update, permission=deny)
    try:
        await second.connect(binding, save)
        assert binding['sessionId'] == identity
        assert [row['kind'] for row in operations(tmp_path)] == ['new', 'prompt', 'resume']
        await second.prompt('second')
        assert [row['text'] for row in operations(tmp_path) if row['kind'] == 'prompt'] == ['first', 'second']
    finally:
        await second.close()


async def test_resume_not_advertised_preserves_binding_without_replacement(tmp_path):
    saved = []

    async def save(value):
        saved.append(value)

    async def update(_value):
        pass

    participant = ACPParticipant(peer(tmp_path, resume=False), str(tmp_path), update=update, permission=deny)
    try:
        with pytest.raises(ValueError, match='cannot resume'):
            await participant.connect({'sessionId': 'preserved'}, save)
        assert saved == []
        assert not (tmp_path / 'peer/operations.jsonl').exists()
    finally:
        await participant.close()


async def test_cancel_reaches_exact_session_and_prompt_reports_cancelled(tmp_path):
    binding, progress = {}, asyncio.Event()

    async def save(value):
        binding.update(value)

    async def update(_value):
        progress.set()

    participant = ACPParticipant(peer(tmp_path), str(tmp_path), update=update, permission=deny)
    task = None
    try:
        await participant.connect(binding, save)
        task = asyncio.create_task(participant.prompt('wait-for-stop'))
        await asyncio.wait_for(progress.wait(), 5)
        await participant.cancel()
        assert (await asyncio.wait_for(task, 5)).stop_reason == 'cancelled'
        assert operations(tmp_path)[-1] == {'kind': 'cancel', 'sessionId': binding['sessionId']}
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await participant.close()


async def test_session_update_forwards_observability_updates_and_prompt_preserves_usage_and_meta(tmp_path):
    binding, updates = {}, []

    async def save(value):
        binding.update(value)

    async def update(value):
        updates.append(value)

    participant = ACPParticipant(peer(tmp_path), str(tmp_path), update=update, permission=deny)
    try:
        await participant.connect(binding, save)
        first = await participant.prompt('observe-tools-and-usage')
        assert first.stop_reason == 'end_turn'
        kinds = [row.get('sessionUpdate') for row in updates]
        assert 'agent_thought_chunk' in kinds
        assert 'tool_call' in kinds and 'tool_call_update' in kinds
        assert 'usage_update' in kinds and 'compaction_update' in kinds
        assert 'agent_message_chunk' in kinds
        tool_start = next(row for row in updates if row.get('sessionUpdate') == 'tool_call' and row.get('toolCallId') == 'tc-1')
        assert tool_start['title'] == 'workiq / fetch' and tool_start['name'] == 'fetch'
        assert tool_start['rawInput'] == {'entityUrls': ['/me'], 'apiKey': 'top-secret'}
        usage_done = [row for row in updates if row.get('sessionUpdate') == 'usage_update'][-1]
        assert usage_done['used'] == 1800 and usage_done['size'] == 1000000
        assert usage_done['cost'] == {'amount': 0.004, 'currency': 'USD'}
        assert usage_done['_meta']['io.github.bkrabach.agent-runtime']['callId'] == 'llm-1'

        second = await participant.prompt('observe-plain-usage')
        assert second.stop_reason == 'end_turn'
        assert second.usage is not None and second.usage.input_tokens == 400 and second.usage.total_tokens == 500

        third = await participant.prompt('stop-max-turn-requests')
        assert third.stop_reason == 'max_turn_requests'
        assert third.field_meta['io.github.bkrabach.agent-runtime']['stopCause'] == 'tool_call_budget'
    finally:
        await participant.close()
