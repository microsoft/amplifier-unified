"""Structured multi-field intake schema and validation helpers for durable questions (U-6)."""

from __future__ import annotations

import re
from typing import Any

from .errors import AppError

FIELD_ID_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
FIELD_ID_RE = re.compile(FIELD_ID_PATTERN)
FIELD_TEXT_LIMIT = 500

# Exact ECMAScript WhiteSpace + LineTerminator characters matched by String.prototype.trim().
_ECMA_WS = (
    '\t\n\x0b\x0c\r \xa0\u1680'
    '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a'
    '\u2028\u2029\u202f\u205f\u3000\ufeff'
)
# Reject ASCII control characters (including \r, \n, \t, NUL) and Unicode line/paragraph separators.
_FORBIDDEN_SINGLE_LINE_RE = re.compile(r'[\x00-\x1f\x7f\u0085\u2028\u2029]')
_MD_ESCAPE_RE = re.compile(r'([\\*_\[\]`<>~])')


def _js_trim(value: str) -> str:
    """Trim whitespace matching ECMAScript String.prototype.trim() in one pass."""
    return value.strip(_ECMA_WS)


def _require_single_line(value: str, what: str) -> str:
    if _FORBIDDEN_SINGLE_LINE_RE.search(value):
        raise AppError(f'{what} must be a single line without control characters.')
    return value


def _escape_md(value: str) -> str:
    return _MD_ESCAPE_RE.sub(r'\\\1', value)


def field_schema(schema, string) -> dict[str, Any]:
    return {
        'type': 'array',
        'minItems': 1,
        'maxItems': 8,
        'items': schema({
            'id': {**string(64), 'pattern': FIELD_ID_PATTERN},
            'label': {**string(120), 'minLength': 1},
            'type': {'enum': ['text', 'select', 'boolean']},
            'required': {'type': 'boolean'},
            'description': string(300),
            'placeholder': string(120),
            'default': {'type': ['string', 'boolean', 'null']},
            'options': {
                'type': 'array',
                'minItems': 2,
                'maxItems': 8,
                'items': schema({
                    'value': {**string(100), 'minLength': 1},
                    'label': {**string(120), 'minLength': 1},
                    'description': string(300),
                }, ['value', 'label']),
            },
        }, ['id', 'label', 'type']),
    }


def values_schema() -> dict[str, Any]:
    return {
        'type': 'object',
        'maxProperties': 8,
        'patternProperties': {
            FIELD_ID_PATTERN: {'type': ['string', 'boolean']},
        },
        'additionalProperties': False,
    }


def _normalize_text_field(fid: str, item: dict[str, Any], field: dict[str, Any]) -> None:
    if item.get('options') is not None:
        raise AppError(f'Text field {fid!r} cannot declare options.')
    ph = item.get('placeholder')
    if ph is not None:
        if not isinstance(ph, str):
            raise AppError(f'Placeholder for field {fid!r} must be a string.')
        _require_single_line(ph, f'Placeholder for field {fid!r}')
        trimmed_ph = _js_trim(ph)
        if trimmed_ph:
            if len(trimmed_ph) > 120:
                raise AppError(f'Placeholder for field {fid!r} must be at most 120 characters.')
            field['placeholder'] = trimmed_ph
    if 'default' in item and item['default'] is not None:
        if not isinstance(item['default'], str) or len(item['default']) > FIELD_TEXT_LIMIT:
            raise AppError(f'Default for text field {fid!r} must be a string up to {FIELD_TEXT_LIMIT} characters.')
        _require_single_line(item['default'], f'Default for text field {fid!r}')
        field['default'] = item['default']


def _normalize_select_field(fid: str, item: dict[str, Any], field: dict[str, Any]) -> None:
    if item.get('placeholder') is not None:
        raise AppError(f'Select field {fid!r} cannot declare a placeholder.')
    raw_opts = item.get('options')
    if not isinstance(raw_opts, list) or not (2 <= len(raw_opts) <= 8):
        raise AppError(f'Select field {fid!r} requires between 2 and 8 options.')
    opt_seen: set[str] = set()
    opts: list[dict[str, Any]] = []
    for opt in raw_opts:
        if not isinstance(opt, dict):
            raise AppError(f'Invalid option in select field {fid!r}.')
        raw_val, raw_lbl = opt.get('value'), opt.get('label')
        if not isinstance(raw_val, str) or not isinstance(raw_lbl, str):
            raise AppError(f'Select field {fid!r} options need string values and labels.')
        _require_single_line(raw_val, f'Option value in select field {fid!r}')
        _require_single_line(raw_lbl, f'Option label in select field {fid!r}')
        val = _js_trim(raw_val)
        olabel = _js_trim(raw_lbl)
        if not val or len(val) > 100 or not olabel or len(olabel) > 120 or val in opt_seen:
            raise AppError(f'Select field {fid!r} options need unique non-empty values and labels.')
        opt_seen.add(val)
        entry: dict[str, Any] = {'value': val, 'label': olabel}
        odesc = opt.get('description')
        if odesc is not None:
            if not isinstance(odesc, str):
                raise AppError(f'Option description in select field {fid!r} must be a string.')
            _require_single_line(odesc, f'Option description in select field {fid!r}')
            trimmed_odesc = _js_trim(odesc)
            if trimmed_odesc:
                if len(trimmed_odesc) > 300:
                    raise AppError(f'Option description in select field {fid!r} must be at most 300 characters.')
                entry['description'] = trimmed_odesc
        opts.append(entry)
    field['options'] = opts
    if 'default' in item and item['default'] is not None:
        if not isinstance(item['default'], str) or item['default'] not in opt_seen:
            raise AppError(f'Default for select field {fid!r} must match one of its option values.')
        field['default'] = item['default']


def _normalize_boolean_field(fid: str, item: dict[str, Any], field: dict[str, Any]) -> None:
    if item.get('options') is not None or item.get('placeholder') is not None:
        raise AppError(f'Boolean field {fid!r} cannot declare options or placeholder.')
    if 'default' in item and item['default'] is not None:
        if not isinstance(item['default'], bool):
            raise AppError(f'Default for boolean field {fid!r} must be a boolean.')
        field['default'] = item['default']
    else:
        field['default'] = False


def normalize_fields(raw_fields: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_fields, list) or not (1 <= len(raw_fields) <= 8):
        raise AppError('A structured question requires between 1 and 8 fields.')
    seen: set[str] = set()
    fields: list[dict[str, Any]] = []
    for item in raw_fields:
        if not isinstance(item, dict):
            raise AppError('Each question field must be an object.')
        raw_id, raw_lbl, raw_type = item.get('id'), item.get('label'), item.get('type')
        if not isinstance(raw_id, str) or not isinstance(raw_lbl, str) or not isinstance(raw_type, str):
            raise AppError('Each question field requires string id, label, and type.')
        _require_single_line(raw_lbl, 'Field label')
        fid = _js_trim(raw_id)
        label = _js_trim(raw_lbl)
        ftype = _js_trim(raw_type)
        if not FIELD_ID_RE.fullmatch(fid) or fid in seen:
            raise AppError('Question fields require unique valid IDs.')
        if not label or len(label) > 120:
            raise AppError(f'Question field {fid!r} requires a non-empty label up to 120 characters.')
        if ftype not in {'text', 'select', 'boolean'}:
            raise AppError(f'Unsupported question field type {ftype!r}.')
        seen.add(fid)
        raw_req = item.get('required', False)
        if not isinstance(raw_req, bool):
            raise AppError(f'Question field {fid!r} required flag must be a boolean.')
        field: dict[str, Any] = {'id': fid, 'label': label, 'type': ftype, 'required': raw_req}
        desc = item.get('description')
        if desc is not None:
            if not isinstance(desc, str):
                raise AppError(f'Description for field {fid!r} must be a string.')
            _require_single_line(desc, f'Description for field {fid!r}')
            trimmed_desc = _js_trim(desc)
            if trimmed_desc:
                if len(trimmed_desc) > 300:
                    raise AppError(f'Description for field {fid!r} must be at most 300 characters.')
                field['description'] = trimmed_desc
        if ftype == 'text':
            _normalize_text_field(fid, item, field)
        elif ftype == 'select':
            _normalize_select_field(fid, item, field)
        else:
            _normalize_boolean_field(fid, item, field)
        fields.append(field)
    return fields


def validate_field_values(fields: list[dict[str, Any]], raw_values: Any) -> tuple[dict[str, Any], str]:
    if not isinstance(raw_values, dict):
        raise AppError('Provide structured field values as an object.')
    allowed = {f['id'] for f in fields}
    if any(k not in allowed for k in raw_values):
        raise AppError('Answer contains unknown question field(s).')
    cleaned: dict[str, Any] = {}
    lines: list[str] = []
    for field in fields:
        fid, ftype = field['id'], field['type']
        present = fid in raw_values
        val = raw_values[fid] if present else None
        if present and val is None:
            raise AppError(f'Field {fid!r} cannot be null.')
        safe_label = _escape_md(field['label'])
        if ftype == 'boolean':
            if not present or not isinstance(val, bool):
                raise AppError(f'Field {fid!r} requires an explicit boolean value.')
            cleaned[fid] = val
            lines.append(f"- **{safe_label}:** {'Yes' if val else 'No'}")
        elif ftype == 'select':
            if not present or val == '':
                if field.get('required'):
                    raise AppError(f'Field {fid!r} is required.')
                continue
            if not isinstance(val, str):
                raise AppError(f'Field {fid!r} expects a string option value.')
            match = next((o for o in field['options'] if o['value'] == val), None)
            if match is None:
                raise AppError(f'Field {fid!r} must be one of the offered options.')
            cleaned[fid] = val
            lines.append(f"- **{safe_label}:** {_escape_md(match['label'])}")
        else:
            if present:
                if not isinstance(val, str):
                    raise AppError(f'Field {fid!r} expects a string value.')
                _require_single_line(val, f'Field {fid!r}')
                tval = _js_trim(val)
            else:
                tval = ''
            if len(tval) > FIELD_TEXT_LIMIT:
                raise AppError(f'Field {fid!r} must be at most {FIELD_TEXT_LIMIT} characters.')
            if not tval and field.get('required'):
                raise AppError(f'Field {fid!r} is required.')
            cleaned[fid] = tval
            if tval:
                lines.append(f'- **{safe_label}:** {_escape_md(tval)}')
    return cleaned, '\n'.join(lines) if lines else '(No optional fields filled.)'
