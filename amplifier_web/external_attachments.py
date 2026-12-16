"""Bounded snapshots of explicitly submitted uploads as standard ACP content."""
from __future__ import annotations

import base64
import io
import wave

from .attachments import (MAX_FILES, MAX_INLINE_TEXT_BYTES, _IMAGE_MIMES,
                          _image_bytes, _snapshot_bytes, file_path)
from .acp_participant import ProjectWorkspaceError

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_PROMPT_BYTES = 16 * 1024 * 1024


def _audio(row, data, capabilities):
    from acp.schema import AudioContentBlock
    if not (row['name'].lower().endswith('.wav') or data[:4] == b'RIFF' and data[8:12] == b'WAVE'):
        return None
    if capabilities.get('audio') is not True:
        raise ProjectWorkspaceError('This agent does not advertise audio prompt support. The attachment was not sent.')
    try:
        with wave.open(io.BytesIO(data)) as sound:
            channels, width, rate, frames, compression, _ = sound.getparams()
            if (channels not in {1, 2} or width not in {1, 2, 3, 4} or compression != 'NONE'
                    or not 8000 <= rate <= 96000 or not 0 < frames <= rate * 600
                    or len(sound.readframes(frames)) != channels * width * frames):
                raise ValueError('Unsupported WAV bounds')
    except (wave.Error, EOFError, ValueError):
        raise ProjectWorkspaceError('Use a complete PCM WAV recording: mono/stereo, 8–96 kHz, up to ten minutes and 8 MB.') from None
    return AudioContentBlock(data=base64.b64encode(data).decode(), mime_type='audio/wav')


def content_blocks(home, rows, capabilities):
    """No remote paths, implicit reads, truncation or attachment omission."""
    from acp.schema import (BlobResourceContents, EmbeddedResourceContentBlock,
                            ImageContentBlock, TextResourceContents)

    if len(rows) > MAX_FILES or len({row['id'] for row in rows}) != len(rows):
        raise ProjectWorkspaceError('Attach up to 8 distinct files per message.')
    total, result = 0, []
    for submitted in rows:
        path, row = file_path(home, submitted['id'])
        if row != submitted:
            raise ProjectWorkspaceError('The submitted attachment changed. Nothing was sent.')
        total += row['size']
        if row['size'] > MAX_FILE_BYTES or total > MAX_PROMPT_BYTES:
            raise ProjectWorkspaceError('External messages support up to 8 MB per file and 16 MB combined.')
        image = row['mime'] in _IMAGE_MIMES
        data = None if image else _snapshot_bytes(path, row)
        if not image and (audio := _audio(row, data, capabilities)):
            result.append(audio)
            continue
        capability = 'image' if image else 'embeddedContext'
        if capabilities.get(capability) is not True:
            raise ProjectWorkspaceError(
                f'This agent does not advertise {capability} prompt support. The attachment was not sent.')
        uri = 'urn:amplifier:attachment:' + row['id']
        if image:
            data = _image_bytes(path, row, None)
            block = ImageContentBlock(data=base64.b64encode(data).decode(),
                                      mime_type=row['mime'], uri=uri)
        else:
            if row['mime'] == 'text/plain' and row['size'] > MAX_INLINE_TEXT_BYTES:
                raise ProjectWorkspaceError('External text attachments support up to 100,000 bytes; no text was truncated.')
            resource = (TextResourceContents(uri=uri, mime_type=row['mime'], text=data.decode('utf-8'))
                        if row['mime'] == 'text/plain' else
                        BlobResourceContents(uri=uri, mime_type=row['mime'],
                                             blob=base64.b64encode(data).decode()))
            block = EmbeddedResourceContentBlock(resource=resource)
        result.append(block)
    return result