"""Small domain registry for the optional connection protocol.

The delivery service depends on these public schemas, never on a browser,
native app, model provider or an agent runtime.
"""
from aiohttp import web

GRANTS = {'connection.ping': 'Check this app’s connection'}
ACTIONS = {'connection.ping': ('connection.ping', {})}
TRANSIENT_ACTIONS = frozenset({'connection.ping'})


def transient(value):
    return value in TRANSIENT_ACTIONS


def grants(value):
    if (not isinstance(value, list) or not value or len(value) > len(GRANTS)
            or any(not isinstance(item, str) or item not in GRANTS for item in value)):
        raise web.HTTPBadRequest(text='Choose supported access for this connection.')
    result = sorted(set(value) | {'connection.ping'})
    return result


def action(value, args):
    if not isinstance(value, str) or value not in ACTIONS or not isinstance(args, dict):
        raise web.HTTPBadRequest(text='Unsupported device action.')
    permission, fields = ACTIONS[value]
    if set(args) != set(fields):
        raise web.HTTPBadRequest(text='Invalid device action arguments.')
    for key, limit in fields.items():
        if not isinstance(args[key], str) or len(args[key]) > limit or (key == 'selector' and not args[key].strip()):
            raise web.HTTPBadRequest(text='Invalid device action argument: ' + key)
    return permission
