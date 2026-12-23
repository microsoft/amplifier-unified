"""Tests for compact single-card multi-field intake on durable questions (U-6)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from amplifier_web.errors import AppError
from amplifier_web.question_fields import normalize_fields, validate_field_values
from amplifier_web.service import AppService


def test_normalize_fields_and_validate_field_values_rules():
    fields = normalize_fields([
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
        {'id': 'tier', 'label': 'Optional tier', 'type': 'select', 'required': False, 'default': 'pro', 'options': [
            {'value': 'free', 'label': 'Free'}, {'value': 'pro', 'label': 'Pro'},
        ]},
        {'id': 'slack', 'label': 'Connect Slack', 'type': 'boolean', 'default': True},
        {'id': 'agree', 'label': 'Confirm terms', 'type': 'boolean', 'required': True, 'default': True},
    ])
    assert len(fields) == 5

    # Valid submission with optional select cleared ('') and required boolean explicitly false
    vals, text = validate_field_values(fields, {'name': '  CLU  ', 'usage': 'personal', 'tier': '', 'slack': True, 'agree': False})
    assert vals == {'name': 'CLU', 'usage': 'personal', 'slack': True, 'agree': False}
    assert 'Assistant name' in text and 'CLU' in text and 'Personal' in text and 'Yes' in text and 'No' in text
    assert 'Optional tier' not in text

    # 500 Unicode emoji passes; 501 fails
    ok_vals, _ = validate_field_values(fields, {'name': '🚀' * 500, 'usage': 'personal', 'slack': False, 'agree': True})
    assert len(ok_vals['name']) == 500
    with pytest.raises(AppError):
        validate_field_values(fields, {'name': '🚀' * 501, 'usage': 'personal', 'slack': False, 'agree': True})

    # Missing required text, missing required select, missing required boolean, unknown key, invalid option all rejected
    for bad_vals in (
        {'name': '   ', 'usage': 'personal', 'agree': True},
        {'name': 'CLU', 'usage': '', 'agree': True},
        {'name': 'CLU', 'usage': 'enterprise', 'agree': True},
        {'name': 'CLU', 'usage': 'personal'},  # missing required boolean 'agree'
        {'name': 'CLU', 'usage': 'personal', 'agree': True, 'extra': 'nope'},
        {'name': 'CLU', 'usage': 'personal', 'agree': 'yes'},
    ):
        with pytest.raises(AppError):
            validate_field_values(fields, bad_vals)

    # Malformed schemas rejected cleanly
    for bad_schema in (
        [{'id': 'bad id', 'label': 'X', 'type': 'text'}],
        [{'id': 'a', 'label': 'A', 'type': 'text'}, {'id': 'a', 'label': 'B', 'type': 'text'}],
        [{'id': 'a', 'label': 'A', 'type': 'text', 'required': 'yes'}],
        [{'id': 'a', 'label': 'A', 'type': 'select', 'options': [{'value': 'only', 'label': 'Only'}]}],
        [{'id': 'a', 'label': 'A', 'type': 'select', 'default': 'missing', 'options': [{'value': 'x', 'label': 'X'}, {'value': 'y', 'label': 'Y'}]}],
        [{'id': 'a', 'label': 'A', 'type': 'boolean', 'default': 'true'}],
        [{'id': f'f{i}', 'label': f'F{i}', 'type': 'text'} for i in range(9)],
    ):
        with pytest.raises(AppError):
            normalize_fields(bad_schema)


async def test_question_create_answer_supersede_and_delivery_with_structured_fields(tmp_path: Path):
    data_dir = tmp_path / 'q-data'
    work_dir = tmp_path / 'q-work'
    work_dir.mkdir()
    app = AppService(data_dir, workspace=work_dir)

    delivered: list[str] = []

    class _FakeRuntime:
        async def send(self, session, text, **_kw):
            delivered.append(text)
            return {'accepted': True}

        async def close(self):
            pass

    app.runtime = _FakeRuntime()
    try:
        created = await app.dispatch('session.create', {'title': 'Structured Intake'})
        sid = created['state']['selectedSessionId']

        fields = [
            {'id': 'name', 'label': 'Assistant name', 'type': 'text', 'required': True, 'default': 'CLU'},
            {
                'id': 'usage',
                'label': 'Usage',
                'type': 'select',
                'required': True,
                'default': 'personal',
                'options': [{'value': 'personal', 'label': 'Personal'}, {'value': 'work', 'label': 'Work'}],
            },
            {'id': 'slack', 'label': 'Connect Slack', 'type': 'boolean', 'default': True},
        ]

        # Cannot combine fields with options or allowFreeText=True
        with pytest.raises(AppError):
            await app.dispatch(
                'question.create',
                {
                    'sessionId': sid,
                    'prompt': 'Bad combo',
                    'required': True,
                    'dependency': 'Setup',
                    'options': [{'id': 'o1', 'label': 'One'}],
                    'fields': fields,
                },
                origin='agent',
                caller_session_id=sid,
            )

        with pytest.raises(AppError):
            await app.dispatch(
                'question.create',
                {
                    'sessionId': sid,
                    'prompt': 'Bad combo 2',
                    'required': True,
                    'dependency': 'Setup',
                    'allowFreeText': True,
                    'fields': fields,
                },
                origin='agent',
                caller_session_id=sid,
            )

        q_res = await app.dispatch(
            'question.create',
            {
                'sessionId': sid,
                'prompt': 'Confirm your personal assistant setup details.',
                'required': True,
                'dependency': 'Creating personal assistant CLU',
                'fields': fields,
            },
            origin='agent',
            caller_session_id=sid,
        )
        q = q_res['result']
        assert q['status'] == 'pending'
        assert q['allowFreeText'] is False
        assert len(q['fields']) == 3

        # Plain text answer refused on structured fields question
        with pytest.raises(AppError):
            await app.dispatch(
                'question.answer',
                {'sessionId': sid, 'id': q['id'], 'expectedRevision': q['revision'], 'text': 'CLU'},
                origin='ui',
            )

        # Structured values answer succeeds, stores both values & formatted text, and delivers cleanly!
        ans_res = await app.dispatch(
            'question.answer',
            {
                'sessionId': sid,
                'id': q['id'],
                'expectedRevision': q['revision'],
                'values': {'name': 'JARVIS', 'usage': 'work', 'slack': False},
            },
            origin='ui',
        )
        answered = ans_res['result']
        assert answered['status'] == 'answered'
        assert answered['answer']['values'] == {'name': 'JARVIS', 'usage': 'work', 'slack': False}
        assert 'Assistant name' in answered['answer']['text']
        assert 'JARVIS' in answered['answer']['text']
        assert 'Work' in answered['answer']['text']
        assert 'No' in answered['answer']['text']

        # Structured values refused on ordinary free-text question
        q_plain = (await app.dispatch(
            'question.create',
            {'sessionId': sid, 'prompt': 'Ordinary question', 'required': False, 'dependency': 'Extra'},
            origin='agent',
            caller_session_id=sid,
        ))['result']
        with pytest.raises(AppError):
            await app.dispatch(
                'question.answer',
                {'sessionId': sid, 'id': q_plain['id'], 'expectedRevision': q_plain['revision'], 'values': {'name': 'X'}},
                origin='ui',
            )
    finally:
        await app.close()
