"""Public text visibility must not rewrite canonical history or its anchors."""
import copy
import json

import pytest

from amplifier_web.automatic_history import display_message, read_transcript
from amplifier_web.session_store import _native_anchor


def mixed():
    return {'role': 'assistant', 'content': [
        {'type': 'text', 'text': 'Public first'},
        {'type': 'text', 'text': 'Internal detail', 'visibility': 'internal'},
        {'type': 'output_text', 'text': 'Developer detail', 'visibility': 'developer'},
        {'type': 'thinking', 'thinking': 'Private reasoning', 'visibility': 'user'},
        {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'YWJj'}},
        {'type': 'text', 'text': 'Public last', 'visibility': 'user'},
    ]}


def test_public_text_filters_private_blocks_without_changing_raw_identity():
    raw = mixed()
    before = copy.deepcopy(raw)
    scope = {'id': 'conversation'}
    internal = display_message(raw, 0, scope, include_internal=True)
    public = display_message(raw, 0, scope)
    assert public['text'] == 'Public first\nPublic last'
    assert public['id'] == internal['id']
    assert public['nativeMessageId'] == internal['id']
    assert internal['text'] == 'Public first\nInternal detail\nDeveloper detail\nPublic last'
    assert _native_anchor([raw], public, scope) == 0
    assert raw == before
    changed = copy.deepcopy(raw)
    changed['content'][1]['text'] = 'Different internal detail'
    with pytest.raises(ValueError, match='saved transcript changed'):
        _native_anchor([changed], public, scope)


@pytest.mark.parametrize('role', ['user', 'assistant'])
@pytest.mark.parametrize('visibility', ['internal', 'developer'])
def test_private_only_text_has_no_public_message_but_retains_internal_anchor(role, visibility):
    raw = {'role': role, 'content': [{'type': 'text', 'text': 'Private', 'visibility': visibility}]}
    assert display_message(raw, 2, {'id': 'conversation'}) is None
    assert display_message(raw, 2, {'id': 'conversation'}, include_internal=True)['text'] == 'Private'


@pytest.mark.parametrize('content', [
    'Literal {"visibility":"internal","text":"example"}',
    [{'type': 'text', 'text': 'Unmarked text'}],
    [{'type': 'output_text', 'text': 'Public output', 'visibility': 'user'}],
    [{'type': 'text', 'text': 'Unmarked text', 'visibility': None}],
])
def test_existing_public_text_and_literal_markup_keep_exact_view(content):
    raw = {'role': 'user', 'content': content}
    assert display_message(raw, 0, {'id': 'conversation'}) == display_message(
        raw, 0, {'id': 'conversation'}, include_internal=True)


@pytest.mark.parametrize('marker', ['ephemeral', 'amplifier_visible_reference', 'amplifier_recovery_reference'])
def test_hidden_reference_rows_do_not_become_public(marker):
    raw = {**mixed(), 'metadata': {marker: True}}
    assert display_message(raw, 0, {'id': 'conversation'}) is None
    assert display_message(raw, 0, {'id': 'conversation'}, include_internal=True) is not None


def test_media_only_and_tool_records_do_not_gain_a_new_public_api():
    raw = {'role': 'assistant', 'content': [{'type': 'image', 'source': {'type': 'url', 'url': 'https://example.invalid/image'}}]}
    assert display_message(raw, 0, {'id': 'conversation'}) is None
    assert display_message({'role': 'tool', 'content': 'Tool result'}, 0, {'id': 'conversation'}) is None


def test_indexed_read_and_navigation_ignore_old_text_projection_caches(tmp_path, monkeypatch):
    from amplifier_foundation.session.history import SessionHistoryStore
    from amplifier_web.conversation_navigation import source
    from amplifier_web.shared_state_probe import text_content
    from amplifier_web.automatic_history import display_identity

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path))
    directory = tmp_path / 'projects/project/sessions/native'
    directory.mkdir(parents=True)
    raw = [{'role': 'user', 'content': [{'type': 'text', 'text': 'Private only', 'visibility': 'internal'}]},
           mixed(), {'role': 'user', 'content': 'Public question'}]
    path = directory / 'transcript.jsonl'
    path.write_text(''.join(json.dumps(row) + '\n' for row in raw))
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    scope = {'id': 'conversation', 'nativeIdentity': 'native', 'nativeProject': 'project', 'historyManaged': True}
    index = SessionHistoryStore(directory).indexed_messages()
    # Seed the prior text-only policy through the real cached-index interface.
    # Its keys must not supply facts after the public visibility policy changes.
    def identity(row, number):
        return display_identity(scope, number, row['role'], text_content(row))
    index.project('unified-display-v4:native', lambda row, number:
                  (identity(row, number), identity(row, number), row['role'], None))
    index.project('unified-navigation-v4:conversation', lambda row, number:
                  (identity(row, number), row['role'], True, number, None))
    page = read_transcript(scope, include_activity=False)
    facts, read = source(scope)
    assert page['total'] == 2 and page['userOffset'] == 0
    assert [row['nativeIndex'] for row in page['messages']] == [1, 2]
    assert [row['text'] for row in page['messages']] == ['Public first\nPublic last', 'Public question']
    assert page['hiddenMessages'] == {0: identity(raw[0], 0)}
    assert [fact[3] for fact in facts] == [1, 2]
    assert read(range(2)) == page['messages']
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize('visibility', ['internal', 'developer'])
def test_private_input_copy_still_makes_canonical_input_identity_ambiguous(tmp_path, monkeypatch, visibility):
    from amplifier_web.automatic_history import alias_input_originals
    from amplifier_web.conversation_navigation import source

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path))
    directory = tmp_path / 'projects/project/sessions/native'
    directory.mkdir(parents=True)
    provenance = {'amplifier_input': {'version': 1, 'kind': 'user', 'id': 'same-input'}}
    raw = [
        {'role': 'user', 'content': [{'type': 'text', 'text': 'Private copy', 'visibility': visibility}], 'metadata': provenance},
        {'role': 'user', 'content': 'Public input', 'metadata': provenance},
    ]
    (directory / 'transcript.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in raw))
    original = {'id': 'retained', 'role': 'user', 'text': 'Original', 'inputId': 'same-input'}
    scope = {'id': 'conversation', 'nativeIdentity': 'native', 'nativeProject': 'project',
             'historyManaged': True, 'messages': [original]}
    page = read_transcript(scope, include_activity=False)
    facts, read = source(scope)
    assert page['total'] == 1 and len(facts) == 1
    assert page['messages'][0]['nativeInputAmbiguous'] is True
    assert read([0]) == page['messages']
    assert alias_input_originals(scope, page['messages']) == page['messages']
    assert scope['messages'] == [original]


def test_ordered_public_blocks_retain_media_without_changing_originals_or_text_view():
    from amplifier_web.automatic_history import _public_blocks

    first = {'type': 'text', 'text': 'Before'}
    image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'YWJj'}}
    last = {'type': 'output_text', 'text': 'After', 'visibility': 'user'}
    link = {'type': 'image_url', 'image_url': {'url': 'https://example.invalid/picture'}}
    raw = {'role': 'assistant', 'content': [first, image, last, link],
           'metadata': {'original': {'retained': ['unchanged']}}}
    before = copy.deepcopy(raw)
    selected = _public_blocks(raw)
    assert selected['unsupported'] == []
    assert selected['blocks'] == [first, image, last, link]
    assert all(actual is original for actual, original in zip(selected['blocks'], raw['content']))
    assert display_message(raw, 4, {'id': 'conversation'})['text'] == 'Before\nAfter'
    assert raw == before


@pytest.mark.parametrize('visibility', ['internal', 'developer'])
def test_public_block_selection_hides_private_media_and_nonconversation_content(visibility):
    from amplifier_web.automatic_history import _public_blocks

    public = {'type': 'image', 'source': {'type': 'url', 'url': 'https://example.invalid/public'}}
    raw = {'role': 'assistant', 'content': [
        {'type': 'text', 'text': 'Private text', 'visibility': visibility},
        {'type': 'image', 'source': {'data': 'private'}, 'visibility': visibility},
        {'type': 'image_url', 'image_url': {'url': 'private'}, 'visibility': visibility},
        {'type': 'thinking', 'thinking': 'Private reasoning', 'visibility': 'user'},
        {'type': 'tool_result', 'output': 'Recorded activity', 'visibility': 'user'},
        public,
    ]}
    assert _public_blocks(raw) == {'blocks': [public], 'unsupported': []}
    # This internal block view does not introduce media-only messages or IDs in
    # the existing public text reader.
    assert display_message(raw, 4, {'id': 'conversation'}) is None


@pytest.mark.parametrize('marker', ['ephemeral', 'amplifier_visible_reference', 'amplifier_recovery_reference'])
def test_public_block_selection_uses_existing_row_visibility(marker):
    from amplifier_web.automatic_history import _public_blocks

    raw = {'role': 'assistant', 'content': [{'type': 'image', 'source': {'data': 'hidden'}}],
           'metadata': {marker: True}}
    assert _public_blocks(raw) == {'blocks': [], 'unsupported': []}


@pytest.mark.parametrize('role', ['system', 'developer', 'tool'])
def test_public_blocks_do_not_reclassify_other_roles_as_participants(role):
    from amplifier_web.automatic_history import _public_blocks

    assert _public_blocks({'role': role, 'content': 'Not a participant message'}) == {
        'blocks': [], 'unsupported': []}


def test_unknown_public_block_kinds_are_explicit_without_exposing_payloads():
    from amplifier_web.automatic_history import _public_blocks

    text = {'type': 'text', 'text': 'Visible'}
    raw = {'role': 'user', 'content': [text,
        {'type': 'future_media', 'payload': {'private_format': 'retained only'}},
        {'type': 'future_private', 'visibility': 'internal', 'payload': 'hidden'},
        {'type': 'text', 'text': {'not': 'text'}}, None]}
    before = copy.deepcopy(raw)
    assert _public_blocks(raw) == {'blocks': [text], 'unsupported': [
        {'index': 1, 'type': 'future_media'}, {'index': 3, 'type': 'text'},
        {'index': 4, 'type': None}]}
    assert raw == before


def test_text_projection_does_not_access_copy_or_serialize_media_payloads():
    from amplifier_web.automatic_history import _public_blocks

    class UnreadMedia(dict):
        def get(self, key, *args):
            if key in ('source', 'image_url', 'data'):
                raise AssertionError('Text projection read a media payload')
            return super().get(key, *args)

        def __deepcopy__(self, memo):
            raise AssertionError('Media projection copied a payload')

        def items(self):
            raise AssertionError('Media projection serialized a payload')

    image = UnreadMedia(type='image', source=object())
    raw = {'role': 'assistant', 'content': [
        {'type': 'text', 'text': 'Visible'}, image,
        {'type': 'text', 'text': 'Private', 'visibility': 'internal'}]}
    assert _public_blocks(raw, text_only=True) == {
        'blocks': [raw['content'][0]], 'unsupported': []}
    assert _public_blocks(raw)['blocks'][1] is image
    assert display_message(raw, 4, {'id': 'conversation'})['text'] == 'Visible'


def test_unchanged_text_keeps_existing_fast_path(monkeypatch):
    from amplifier_web import automatic_history

    def unexpected(*args, **kwargs):
        raise AssertionError('Unchanged public text required another block projection')

    monkeypatch.setattr(automatic_history, '_public_blocks', unexpected)
    literal = 'Literal {"visibility":"internal"}'
    for content, expected in [(literal, literal), ([{'type': 'text', 'text': 'Plain'}], 'Plain')]:
        assert display_message({'role': 'user', 'content': content}, 0, {'id': 'conversation'})['text'] == expected


@pytest.mark.parametrize('persisted_boundary', [False, True])
def test_trailing_empty_signed_text_block_does_not_duplicate_reply_on_merge(tmp_path, monkeypatch, persisted_boundary):
    from amplifier_foundation.session.history import SessionHistoryStore
    from amplifier_web.automatic_history import display_identity, merge_web_history
    from amplifier_web.conversation_navigation import source
    from amplifier_web.session_store import text_content as store_text_content

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path))
    directory = tmp_path / 'projects/project/sessions/native'
    directory.mkdir(parents=True)
    raw = [
        {'role': 'user', 'content': 'Good morning'},
        {'role': 'assistant', 'content': [
            {'type': 'thinking', 'thinking': 'Planning reply', 'visibility': 'internal', 'signature': 'sig0'},
            {'type': 'text', 'text': 'Here is the final answer.'},
            {'type': 'text', 'text': '', 'signature': 'sig1'},
        ]},
    ]
    (directory / 'transcript.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in raw))
    assert store_text_content(raw[1]) == 'Here is the final answer.'

    session = {
        'id': 'conversation', 'nativeIdentity': 'native', 'nativeProject': 'project',
        'historyManaged': False,
        'messages': [
            {'id': 'user-1', 'role': 'user', 'text': 'Good morning', 'inputId': 'in-1'},
            {'id': 'asst-1', 'role': 'assistant', 'text': 'Here is the final answer.',
             'source': 'amplifier', 'inputId': 'in-1', 'generationId': 'gen-1',
             'runtimeMessage': {'sequence': 1}},
        ],
    }
    # Seed stale v6/v9 projection caches that included the phantom trailing newline.
    index = SessionHistoryStore(directory).indexed_messages()
    stale_id = display_identity(session, 1, 'assistant', 'Here is the final answer.\n')
    index.project('unified-display-v6:native', lambda row, number: (
        stale_id if number == 1 else display_identity(session, number, row['role'], 'Good morning'),
        stale_id if number == 1 else display_identity(session, number, row['role'], 'Good morning'),
        row['role'], None))
    index.project('unified-navigation-v9:conversation', lambda row, number: (
        stale_id if number == 1 else display_identity(session, number, row['role'], 'Good morning'),
        row['role'], True, number, None, None, None))
    if persisted_boundary:
        # A prior ordinary merge also persisted its old projection identity;
        # invalidating the disposable index does not change that saved anchor.
        session.update(nativeBoundary=1, nativeBoundaryId=stale_id)
        session['messages'][0]['nativeIndex'] = 0
        session['messages'].append({
            'id': stale_id, 'role': 'assistant', 'text': 'Here is the final answer.\n',
            'nativeIndex': 1, 'source': 'native',
        })

    page = read_transcript(session, include_activity=False)
    assert [row['text'] for row in page['messages']] == ['Good morning', 'Here is the final answer.']
    assert page['messages'][1]['id'] != stale_id

    merge_web_history(session, page['messages'], previous=page['previousProjections'])
    if persisted_boundary:
        # A pre-existing cached duplicate is not evidence to collapse a live
        # message by text alone. Preserve both original IDs, adding no new row.
        assert [row['id'] for row in session['messages']] == ['user-1', 'asst-1', stale_id]
        assert session['messages'][-1]['text'] == 'Here is the final answer.'
        assert session['messages'][-1]['nativeMessageId'] == page['messages'][1]['id']
        assert _native_anchor(raw, session['messages'][-1], session) == 1
    else:
        assert [(row['id'], row['role'], row['text'], row.get('nativeIndex')) for row in session['messages']] == [
            ('user-1', 'user', 'Good morning', 0),
            ('asst-1', 'assistant', 'Here is the final answer.', 1),
        ]
        assert _native_anchor(raw, session['messages'][1], session) == 1
    assert session['nativeBoundaryId'] == page['messages'][1]['id']

    nav_facts, nav_read = source({**session, 'historyManaged': True})
    assert [fact[0] for fact in nav_facts] == [row['id'] for row in page['messages']]
    assert nav_read([1])[0]['text'] == 'Here is the final answer.'


@pytest.mark.parametrize('claim', ['native', 'web'])
@pytest.mark.parametrize('empty_position', ['leading', 'middle', 'trailing'])
def test_previous_projection_preserves_exact_ui_identity_and_rewrite_refusal(tmp_path, monkeypatch, claim, empty_position):
    from amplifier_web.automatic_history import display_identity, merge_web_history

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path))
    directory = tmp_path / 'projects/project/sessions/native'
    directory.mkdir(parents=True)
    blocks = [{'type': 'text', 'text': 'First'}, {'type': 'output_text', 'text': 'Last'}]
    blocks.insert({'leading': 0, 'middle': 1, 'trailing': 2}[empty_position],
                  {'type': 'text', 'text': '', 'signature': 'native-seal'})
    raw = {'role': 'assistant', 'content': blocks}
    path = directory / 'transcript.jsonl'
    path.write_text(json.dumps(raw) + '\n')
    unchanged = (path.read_bytes(), path.stat().st_mtime_ns)
    old_text = '\n'.join(block['text'] for block in blocks)
    session = {'id': 'conversation', 'nativeIdentity': 'native', 'nativeProject': 'project',
               'historyManaged': False, 'nativeBoundary': 0,
               'draftAttachments': [{'id': 'draft'}], 'messages': []}
    old_id = display_identity(session, 0, 'assistant', old_text)
    session['nativeBoundaryId'] = old_id
    original = {'id': old_id if claim == 'native' else 'live-message', 'role': 'assistant',
                'source': claim, 'nativeIndex': 0, 'text': old_text if claim == 'native' else 'First\nLast',
                'attachments': [{'id': 'kept-image'}], 'inputId': 'input-1', 'generationId': 'generation-1'}
    if claim == 'web':
        original['nativeMessageId'] = old_id
    session['messages'] = [original]
    page = read_transcript(session, include_activity=False)
    merge_web_history(session, page['messages'], previous=page['previousProjections'])
    assert len(session['messages']) == 1
    assert session['messages'][0] == {**original, 'text': 'First\nLast',
                                      'nativeMessageId': page['messages'][0]['id']}
    assert session['nativeBoundaryId'] == page['messages'][0]['id']
    assert session['draftAttachments'] == [{'id': 'draft'}]
    assert _native_anchor([raw], session['messages'][0], session) == 0
    merge_web_history(session, page['messages'], previous=page['previousProjections'])
    assert len(session['messages']) == 1
    assert (path.read_bytes(), path.stat().st_mtime_ns) == unchanged


@pytest.mark.parametrize('change', ['rewritten', 'foreign', 'missing', 'ambiguous', 'newline_only', 'foreign_row'])
def test_previous_projection_does_not_admit_unproved_boundary(tmp_path, monkeypatch, change):
    from amplifier_web.automatic_history import display_identity, merge_web_history

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path))
    directory = tmp_path / 'projects/project/sessions/native'
    directory.mkdir(parents=True)
    session = {'id': 'conversation', 'nativeIdentity': 'native', 'nativeProject': 'project',
               'nativeBoundary': 0, 'messages': []}
    old_id = display_identity(session, 0, 'assistant', 'Answer\n')
    session['nativeBoundaryId'] = old_id
    session['messages'] = [{'id': old_id, 'role': 'assistant', 'source': 'native',
                            'nativeIndex': 0, 'text': 'Answer\n'}]
    raw = {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Answer'},
                                           {'type': 'text', 'text': '', 'signature': 'seal'}]}
    if change == 'rewritten':
        raw['content'][0]['text'] = 'Changed'
    elif change == 'foreign':
        session['nativeBoundaryId'] = display_identity({'id': 'other'}, 0, 'assistant', 'Answer\n')
    elif change == 'missing':
        session['nativeBoundary'] = 1
    elif change == 'ambiguous':
        session['messages'].append({**session['messages'][0], 'id': 'another', 'nativeMessageId': old_id})
    elif change == 'newline_only':
        raw['content'] = 'Answer'
    elif change == 'foreign_row':
        session['messages'][0]['nativeMessageId'] = 'foreign'
    path = directory / 'transcript.jsonl'
    path.write_text(json.dumps(raw) + '\n')
    before, native = copy.deepcopy(session), (path.read_bytes(), path.stat().st_mtime_ns)
    page = read_transcript(session, include_activity=False)
    with pytest.raises(ValueError, match='saved conversation was rewritten'):
        merge_web_history(session, page['messages'], previous=page.get('previousProjections'))
    assert session == before
    assert (path.read_bytes(), path.stat().st_mtime_ns) == native


def test_shared_projection_version_invalidates_display_and_navigation_together(tmp_path, monkeypatch):
    from amplifier_foundation.session.history import SessionHistoryStore
    from amplifier_web import native_message_projection as projection
    from amplifier_web.conversation_navigation import source
    from amplifier_web.session_health import recovery_context

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path))
    directory = tmp_path / 'projects/project/sessions/native'
    directory.mkdir(parents=True)
    raw = [
        {'role': 'user', 'content': 'Hello'},
        {'role': 'assistant', 'content': [
            {'type': 'thinking', 'thinking': 'Internal', 'visibility': 'internal'},
            {'type': 'text', 'text': '', 'signature': 'seal-only'},
            {'type': 'tool_call', 'id': 'call-1', 'name': 'bash', 'input': {}},
        ]},
        {'role': 'assistant', 'content': [
            {'type': 'text', 'text': 'Done.'},
            {'type': 'text', 'text': '', 'signature': 'seal-final'},
        ]},
    ]
    (directory / 'transcript.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in raw))

    # Recovery history must drop empty signed text blocks instead of emitting empty assistant rows.
    recovery, _ = recovery_context(raw)
    assert [row for row in recovery if row['role'] == 'assistant'] == [
        {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Done.'}], 'metadata': {}}
    ]

    scope = {'id': 'conversation', 'nativeIdentity': 'native', 'nativeProject': 'project', 'historyManaged': True}
    page_before = read_transcript(scope, include_activity=False)
    facts_before, _ = source(scope)
    assert len(page_before['messages']) == 2 and len(facts_before) == 2

    # Bumping PROJECTION_VERSION alone must invalidate both display and navigation caches.
    index = SessionHistoryStore(directory).indexed_messages()
    display_key_v1 = projection.projection_key('unified-display', 7, 'native')
    nav_key_v1 = projection.projection_key('unified-navigation', 10, 'conversation')
    assert display_key_v1 != nav_key_v1
    monkeypatch.setattr(projection, 'PROJECTION_VERSION', projection.PROJECTION_VERSION + 1)
    assert projection.projection_key('unified-display', 7, 'native') != display_key_v1
    assert projection.projection_key('unified-navigation', 10, 'conversation') != nav_key_v1
    # Re-reading under the bumped shared version computes fresh valid facts.
    page_after = read_transcript(scope, include_activity=False)
    facts_after, _ = source(scope)
    assert page_after['messages'] == page_before['messages']
    assert facts_after == facts_before
    assert index.rows is not None
