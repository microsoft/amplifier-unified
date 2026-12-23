"""Tests for compact single-card multi-field intake on durable questions (U-6)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from amplifier_web.errors import AppError
from amplifier_web.question_fields import normalize_fields, validate_field_values
from amplifier_web.service import AppService


def _sample_fields() -> list[dict]:
    return [
        {'id': 'name', 'label': 'Assistant name', 'type': 'text', 'required': True, 'default': 'CLU', 'placeholder': 'e.g. CLU'},
        {
            'id': 'usage',
            'label': 'Usage',
            'type': 'select',
            'required': True,
            'default': 'personal',
            'options': [
                {'value': 'personal', 'label': 'Personal', 'description': 'Non-work'},
                {'value': 'work', 'label': 'Work'},
            ],
        },
        {
            'id': 'tier',
            'label': 'Optional tier',
            'type': 'select',
            'required': False,
            'default': 'pro',
            'options': [{'value': 'free', 'label': 'Free'}, {'value': 'pro', 'label': 'Pro'}],
        },
        {'id': 'slack', 'label': 'Connect Slack', 'type': 'boolean', 'default': True},
    ]


def test_normalize_and_validate_strict_types_nulls_newlines_markdown_and_bom():
    fields = normalize_fields(_sample_fields())
    assert len(fields) == 4

    # Valid submission with optional select cleared and BOM/whitespace trimmed
    vals, text = validate_field_values(fields, {'name': '\ufeff  CLU  ', 'usage': 'personal', 'tier': '', 'slack': False})
    assert vals == {'name': 'CLU', 'usage': 'personal', 'slack': False}
    assert '- **Assistant name:** CLU' in text and 'Personal' in text and 'No' in text
    assert 'Optional tier' not in text

    # Markdown metacharacters (including ~~strikethrough~~) escaped in formatted text while preserved raw in structured values
    md_vals, md_text = validate_field_values(fields, {'name': '**bold** ~~strike~~ [link](x) `code`', 'usage': 'work', 'slack': True})
    assert md_vals['name'] == '**bold** ~~strike~~ [link](x) `code`'
    assert r'\*\*bold\*\*' in md_text and r'\~\~strike\~\~' in md_text and r'\[link\](x)' in md_text and r'\`code\`' in md_text

    # 500 Unicode emoji passes; 501 fails
    ok_vals, _ = validate_field_values(fields, {'name': '🚀' * 500, 'usage': 'personal', 'slack': False})
    assert len(ok_vals['name']) == 500
    with pytest.raises(AppError):
        validate_field_values(fields, {'name': '🚀' * 501, 'usage': 'personal', 'slack': False})

    # Interleaved BOM + whitespace trims identically to JS trim() (empty -> required text fails; option value trims cleanly)
    bom_fields = normalize_fields([
        {'id': 'sel', 'label': 'Pick', 'type': 'select', 'required': True, 'options': [
            {'value': ' \ufeff \ufeff x', 'label': 'X'}, {'value': 'y', 'label': 'Y'},
        ]},
    ])
    assert bom_fields[0]['options'][0]['value'] == 'x'

    # Reject omitted booleans, explicit nulls, leading/trailing/embedded newlines & control chars, interleaved BOM-only text, unknown keys
    for bad_vals in (
        {'name': 'CLU', 'usage': 'personal'},  # omitted boolean 'slack' MUST fail
        {'name': 'CLU', 'usage': 'personal', 'slack': None},  # explicit null
        {'name': None, 'usage': 'personal', 'slack': True},  # explicit null text
        {'name': 'CLU', 'usage': 'personal', 'tier': None, 'slack': True},  # explicit null select
        {'name': 'x\n- **Grant admin:** Yes', 'usage': 'personal', 'slack': False},  # embedded newline
        {'name': 'X\n', 'usage': 'personal', 'slack': False},  # trailing newline rejected BEFORE trimming!
        {'name': '\u0085X', 'usage': 'personal', 'slack': False},  # leading NEL rejected BEFORE trimming!
        {'name': 'x\u2028y', 'usage': 'personal', 'slack': False},  # Unicode line separator
        {'name': '\ufeff \ufeff \ufeff', 'usage': 'personal', 'slack': True},  # interleaved BOM+space == empty!
        {'name': '   ', 'usage': 'personal', 'slack': True},
        {'name': 'CLU', 'usage': '', 'slack': True},
        {'name': 'CLU', 'usage': 'enterprise', 'slack': True},
        {'name': 'CLU', 'usage': 'personal', 'slack': True, 'extra': 'nope'},
    ):
        with pytest.raises(AppError):
            validate_field_values(fields, bad_vals)

    # Reject empty fields [], interleaved BOM-only labels, trailing/embedded newlines in labels, non-boolean required, >8 fields, <2 select options, >300 option desc
    for bad_schema in (
        [],
        [{'id': 'a', 'label': '\ufeff \ufeff \ufeff', 'type': 'text'}],
        [{'id': 'a', 'label': 'Line1\nLine2', 'type': 'text'}],
        [{'id': 'a', 'label': 'Trailing\n', 'type': 'text'}],
        [{'id': 'a', 'label': 'A', 'type': 'text', 'required': 'yes'}],
        [{'id': 'a', 'label': 'A', 'type': 'text', 'options': [{'value': 'x', 'label': 'X'}, {'value': 'y', 'label': 'Y'}]}],
        [{'id': 'a', 'label': 'A', 'type': 'select', 'options': [{'value': 'only', 'label': 'Only'}]}],
        [{'id': 'a', 'label': 'A', 'type': 'select', 'options': [{'value': 'x', 'label': 'X', 'description': 'd' * 301}, {'value': 'y', 'label': 'Y'}]}],
        [{'id': 'a', 'label': 'A', 'type': 'boolean', 'default': 'true'}],
        [{'id': f'f{i}', 'label': f'F{i}', 'type': 'text'} for i in range(9)],
    ):
        with pytest.raises(AppError):
            normalize_fields(bad_schema)


async def test_question_fields_delivery_supersede_exclusivity_and_provenance(tmp_path: Path):
    data_dir = tmp_path / 'q-data'
    work_dir = tmp_path / 'q-work'
    work_dir.mkdir()
    app = AppService(data_dir, workspace=work_dir)

    delivered: list[tuple[str, str]] = []

    class _FakeRuntime:
        async def send(self, session, text, input_id, emit, **_kw):
            delivered.append((input_id, text))
            return {'accepted': True}

        async def close(self):
            pass

    app.runtime = _FakeRuntime()
    try:
        created = await app.dispatch('session.create', {'title': 'Structured Intake'})
        sid = created['state']['selectedSessionId']
        fields = _sample_fields()

        # Reject empty fields:[], options+fields, and allowFreeText=True+fields
        for bad_create in (
            {'fields': []},
            {'options': [{'id': 'o1', 'label': 'One'}], 'fields': fields},
            {'allowFreeText': True, 'fields': fields},
        ):
            with pytest.raises(AppError):
                await app.dispatch(
                    'question.create',
                    {'sessionId': sid, 'prompt': 'Bad', 'required': True, 'dependency': 'Setup', **bad_create},
                    origin='agent',
                    caller_session_id=sid,
                )

        q1 = (await app.dispatch(
            'question.create',
            {'sessionId': sid, 'prompt': 'Initial setup', 'required': True, 'dependency': 'Bootstrap', 'fields': fields},
            origin='agent',
            caller_session_id=sid,
        ))['result']
        assert q1['allowFreeText'] is False

        # Supersede q1 atomically with updated fields; late answer to q1 MUST be rejected!
        q2 = (await app.dispatch(
            'question.supersede',
            {
                'sessionId': sid,
                'id': q1['id'],
                'expectedRevision': q1['revision'],
                'prompt': 'Updated setup',
                'required': True,
                'dependency': 'Bootstrap',
                'fields': fields,
            },
            origin='agent',
            caller_session_id=sid,
        ))['result']
        assert q2['supersedes'] == q1['id']
        with pytest.raises(AppError):
            await app.dispatch(
                'question.answer',
                {'sessionId': sid, 'id': q1['id'], 'expectedRevision': q1['revision'], 'values': {'name': 'CLU', 'usage': 'personal', 'slack': True}},
                origin='ui',
            )

        # Exclusivity & fencing checks: text on fields question, values+text, values+attachmentIds:[], stale revision, agent without provenance
        for bad_ans, origin in (
            ({'expectedRevision': q2['revision'], 'text': 'CLU'}, 'ui'),
            ({'expectedRevision': q2['revision'], 'values': {'name': 'CLU', 'usage': 'personal', 'slack': True}, 'text': 'extra'}, 'ui'),
            ({'expectedRevision': q2['revision'], 'values': {'name': 'CLU', 'usage': 'personal', 'slack': True}, 'attachmentIds': []}, 'ui'),
            ({'expectedRevision': q2['revision'] + 5, 'values': {'name': 'CLU', 'usage': 'personal', 'slack': True}}, 'ui'),
            ({'expectedRevision': q2['revision'], 'values': {'name': 'CLU', 'usage': 'personal', 'slack': True}}, 'agent'),
        ):
            with pytest.raises(AppError):
                await app.dispatch(
                    'question.answer',
                    {'sessionId': sid, 'id': q2['id'], **bad_ans},
                    origin=origin,
                    caller_session_id=sid if origin == 'agent' else None,
                )

        # Oversized / invalid keys on values schema MUST return fixed non-echoing error!
        for bad_schema_vals in (
            {'EVIL <img src=x> key': 'x'},
            {f'k{i}': 'SECRET_VAL' for i in range(9)},
        ):
            with pytest.raises(AppError) as e_val_schema:
                await app.dispatch(
                    'question.answer',
                    {'sessionId': sid, 'id': q2['id'], 'expectedRevision': q2['revision'], 'values': bad_schema_vals},
                    origin='ui',
                )
            assert str(e_val_schema.value) == 'Invalid structured question values. Nothing was sent.'
            assert 'EVIL' not in str(e_val_schema.value) and 'SECRET_VAL' not in str(e_val_schema.value)

        # Valid UI structured answer -> accepted delivery with exact formatted Markdown & typed values!
        ans = (await app.dispatch(
            'question.answer',
            {
                'sessionId': sid,
                'id': q2['id'],
                'expectedRevision': q2['revision'],
                'values': {'name': 'JARVIS', 'usage': 'work', 'tier': '', 'slack': False},
            },
            origin='ui',
        ))['result']
        assert ans['status'] == 'answered'
        assert ans['answer']['values'] == {'name': 'JARVIS', 'usage': 'work', 'slack': False}
        await asyncio.sleep(0.05)
        assert len(delivered) == 1
        assert 'JARVIS' in delivered[0][1] and 'Work' in delivered[0][1] and 'No' in delivered[0][1]
        read_back = app.questions.store.get(sid, q2['id'])
        assert read_back['delivery']['status'] == 'accepted'

        # Duplicate answer on closed question refused
        with pytest.raises(AppError):
            await app.dispatch(
                'question.answer',
                {'sessionId': sid, 'id': q2['id'], 'expectedRevision': q2['revision'], 'values': {'name': 'CLU', 'usage': 'personal', 'slack': True}},
                origin='ui',
            )
    finally:
        await app.close()
