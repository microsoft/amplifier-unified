"""Structured multi-field intake schema and validation helpers for durable questions (U-6)."""

from __future__ import annotations

import re
from typing import Any

from .errors import AppError

FIELD_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
FIELD_TEXT_LIMIT = 500


def field_schema(schema, string) -> dict[str, Any]:
    return {
        'type': 'array',
        'maxItems': 8,
        'items': schema({
            'id': {**string(64), 'pattern': r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'},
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


def _normalize_text_field(fid: str, item: dict[str, Any], field: dict[str, Any]) -> None:
    if item.get('options'):
        raise AppError(f'Text field {fid!r} cannot declare options.')
    ph = item.get('placeholder')
    if isinstance(ph, str) and ph.strip():
        if len(ph.strip()) > 120:
            raise AppError(f'Placeholder for field {fid!r} must be at most 120 characters.')
        field['placeholder'] = ph.strip()
    if 'default' in item and item['default'] is not None:
        if not isinstance(item['default'], str) or len(item['default']) > FIELD_TEXT_LIMIT:
            raise AppError(f'Default for text field {fid!r} must be a string up to {FIELD_TEXT_LIMIT} characters.')
        field['default'] = item['default']


def _normalize_select_field(fid: str, item: dict[str, Any], field: dict[str, Any]) -> None:
    if item.get('placeholder'):
        raise AppError(f'Select field {fid!r} cannot declare a placeholder.')
    raw_opts = item.get('options')
    if not isinstance(raw_opts, list) or not (2 <= len(raw_opts) <= 8):
        raise AppError(f'Select field {fid!r} requires between 2 and 8 options.')
    opt_seen: set[str] = set()
    opts: list[dict[str, Any]] = []
    for opt in raw_opts:
        if not isinstance(opt, dict):
            raise AppError(f'Invalid option in select field {fid!r}.')
        val = str(opt.get('value') or '').strip()
        olabel = str(opt.get('label') or '').strip()
        if not val or len(val) > 100 or not olabel or len(olabel) > 120 or val in opt_seen:
            raise AppError(f'Select field {fid!r} options need unique non-empty values and labels.')
        opt_seen.add(val)
        entry: dict[str, Any] = {'value': val, 'label': olabel}
        odesc = opt.get('description')
        if isinstance(odesc, str) and odesc.strip():
            entry['description'] = odesc.strip()[:300]
        opts.append(entry)
    field['options'] = opts
    if 'default' in item and item['default'] is not None:
        if not isinstance(item['default'], str) or item['default'] not in opt_seen:
            raise AppError(f'Default for select field {fid!r} must match one of its option values.')
        field['default'] = item['default']


def _normalize_boolean_field(fid: str, item: dict[str, Any], field: dict[str, Any]) -> None:
    if item.get('options') or item.get('placeholder'):
        raise AppError(f'Boolean field {fid!r} cannot declare options or placeholder.')
    if 'default' in item and item['default'] is not None:
        if not isinstance(item['default'], bool):
            raise AppError(f'Default for boolean field {fid!r} must be a boolean.')
        field['default'] = item['default']
    else:
        field['default'] = False


def normalize_fields(raw_fields: Any) -> list[dict[str, Any]]:
    if raw_fields is None:
        return []
    if not isinstance(raw_fields, list) or len(raw_fields) > 8:
        raise AppError('A structured question accepts between 1 and 8 fields.')
    seen: set[str] = set()
    fields: list[dict[str, Any]] = []
    for item in raw_fields:
        if not isinstance(item, dict):
            raise AppError('Each question field must be an object.')
        fid = str(item.get('id') or '').strip()
        label = str(item.get('label') or '').strip()
        ftype = str(item.get('type') or '').strip()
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
        if isinstance(desc, str) and desc.strip():
            if len(desc.strip()) > 300:
                raise AppError(f'Description for field {fid!r} must be at most 300 characters.')
            field['description'] = desc.strip()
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
    unknown = [k for k in raw_values if k not in allowed]
    if unknown:
        raise AppError(f"Unknown question field(s): {', '.join(unknown)}.")
    cleaned: dict[str, Any] = {}
    lines: list[str] = []
    for field in fields:
        fid, ftype = field['id'], field['type']
        val = raw_values.get(fid)
        if ftype == 'boolean':
            if val is None:
                if field.get('required'):
                    raise AppError(f'Field {fid!r} is required.')
                bval = bool(field.get('default', False))
            elif isinstance(val, bool):
                bval = val
            else:
                raise AppError(f'Field {fid!r} expects a boolean value.')
            cleaned[fid] = bval
            lines.append(f"- **{field['label']}:** {'Yes' if bval else 'No'}")
        elif ftype == 'select':
            if val is None or val == '':
                if field.get('required'):
                    raise AppError(f'Field {fid!r} is required.')
                continue
            if not isinstance(val, str):
                raise AppError(f'Field {fid!r} expects a string option value.')
            match = next((o for o in field['options'] if o['value'] == val), None)
            if match is None:
                raise AppError(f'Field {fid!r} must be one of the offered options.')
            cleaned[fid] = val
            lines.append(f"- **{field['label']}:** {match['label']}")
        else:
            if val is not None and not isinstance(val, str):
                raise AppError(f'Field {fid!r} expects a string value.')
            tval = '' if val is None else val.strip()
            if len(tval) > FIELD_TEXT_LIMIT:
                raise AppError(f'Field {fid!r} must be at most {FIELD_TEXT_LIMIT} characters.')
            if not tval and field.get('required'):
                raise AppError(f'Field {fid!r} is required.')
            cleaned[fid] = tval
            if tval:
                lines.append(f"- **{field['label']}:** {tval}")
    return cleaned, '\n'.join(lines) if lines else 'Submitted.'
