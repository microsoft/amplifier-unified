"""MCP result to Core content without putting image bytes in text or losing errors."""
import copy
import json


def tool_result(value, *, unavailable_reason=None):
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
                # This converter can prove capture and typed ToolResult content,
                # not a subsequent provider request or the model's observation.
                return {'type': 'image', 'mimeType': mime, 'deliveredAs': 'image-content',
                    'deliveryStage': 'tool-result',
                    'modelDelivery': 'unavailable' if unavailable_reason else 'unconfirmed',
                    **({'unavailableReason': unavailable_reason} if unavailable_reason else {}),
                    'note': 'Capture returned pixels as tool-result image content; this is not proof of model delivery.'}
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
