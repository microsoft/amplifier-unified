"""MCP result to Core content without putting image bytes in text or losing errors."""
import copy
import json


def tool_result(value):
    from amplifier_core.models import ToolResult
    images = []
    errors = []
    def walk(item):
        if isinstance(item, dict):
            if item.get('type') == 'image' and isinstance(item.get('data'), str):
                mime = item.get('mimeType')
                if mime not in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}:
                    raise ValueError('Unsupported computer image format')
                images.append({'type': 'image', 'source': {'type': 'base64',
                    'media_type': mime, 'data': item['data']}})
                return {'type': 'image', 'mimeType': mime, 'deliveredAs': 'image-content'}
            if item.get('isError') is True:
                errors.append(True)
            return {key: walk(val) for key, val in item.items()}
        if isinstance(item, list):
            return [walk(val) for val in item]
        return copy.deepcopy(item)
    receipt = walk(value)
    content = [{'type': 'text', 'text': json.dumps(receipt, ensure_ascii=False)}, *images]
    return ToolResult(success=not errors, output=receipt, content=content,
        **({'error': {'message': 'Amplifier Reach returned a partial or failed operation; inspect its receipt before new work.'}} if errors else {}))
