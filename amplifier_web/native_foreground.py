"""View-only foreground sharing over the standalone public Amplifier Reach CLI."""
import asyncio
import base64
import io
import json
import time
from PIL import Image


def observation_metadata(data):
    window = data.get('window')
    if not isinstance(window, dict):
        raise ValueError('Missing native window identity')
    result = {}
    for key, limit in (('id', 120), ('title', 300), ('application', 200)):
        value = window.get(key)
        if value is None and key == 'application':
            result[key] = None
        elif not isinstance(value, str) or len(value) > limit:
            raise ValueError('Invalid native window identity')
        else:
            result[key] = value
    bounds = window.get('bounds')
    if (not isinstance(bounds, list) or len(bounds) != 4 or any(type(n) is not int for n in bounds)
            or not 0 < bounds[2]-bounds[0] <= 16000 or not 0 < bounds[3]-bounds[1] <= 16000):
        raise ValueError('Invalid native window bounds')
    result['bounds'] = bounds
    return {'window': result, 'captureScope': 'visible foreground window region', 'reportedBy': 'native-host'}


class NativeForeground:
    async def request(self, method, params=None):
        from .computers import Computers
        executable = Computers.executable()
        if not executable:
            return {'available': False, 'code': 'reach_not_installed'}
        process = await asyncio.create_subprocess_exec(executable, '--local',
            'call', method, '--params', json.dumps(params or {}),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=32_000_001)
        try:
            async with asyncio.timeout(15):
                chunks, size = [], 0
                while chunk := await process.stdout.read(min(65536, 32_000_001-size)):
                    size += len(chunk)
                    if size > 32_000_000:
                        raise ValueError('Foreground observation exceeded output limit')
                    chunks.append(chunk)
                await process.wait()
                result = json.loads(b''.join(chunks))
                if not isinstance(result, dict) or process.returncode:
                    raise ValueError('Amplifier Reach foreground observation failed; open its Access settings.')
                return result
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    async def run(self, operation):
        if operation not in {'status', 'capture'}:
            raise ValueError('Unsupported native observation operation')
        # Exact native foreground lookup, no focus/input/capture on status.
        foreground = await self.request('desktop.foreground')
        if not foreground.get('available') or operation == 'status':
            return foreground
        target = foreground['target']
        observed = await self.request('desktop.observe', {'target': target, 'screenshot': True})
        screenshot = observed.get('screenshot') or {}
        raw = base64.b64decode(screenshot['base64'], validate=True)
        with Image.open(io.BytesIO(raw)) as source:
            source.thumbnail((1280, 1280))
            image = source.convert('RGB')
            output = io.BytesIO()
            image.save(output, format='PNG', optimize=True)
            while output.tell() > 500_000 and min(image.size) > 64:
                image.thumbnail((max(1, image.width*3//4), max(1, image.height*3//4)))
                output = io.BytesIO()
                image.save(output, format='PNG', optimize=True)
        geo = observed['geometry']
        x, y, width, height = (round(geo[key]) for key in ('x', 'y', 'width', 'height'))
        return {'image': base64.b64encode(output.getvalue()).decode(), 'capturedAt': time.time(),
                'window': {'id': str(target['id']), 'title': str(target.get('title', ''))[:300],
                    'application': target.get('application'), 'bounds': [x, y, x+width, y+height]}}
