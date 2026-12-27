"""Model and effort are independent overrides on Vibe's saved Codex profile."""
import hashlib
import json


FIELDS = {'model_id', 'reasoning_id', 'variant'}
EFFORTS = {'low', 'medium', 'high', 'xhigh', 'max'}


def selection(args):
    values = {key: args[key] for key in FIELDS if args.get(key) is not None}
    for key, value in values.items():
        if not isinstance(value, str) or not 1 <= len(value) <= 100 or value.strip() != value:
            raise ValueError('Invalid Codex selection')
        if key == 'reasoning_id' and value not in EFFORTS:
            raise ValueError('Unsupported Codex reasoning effort')
    return values


def selected_config(saved, overrides):
    if not overrides:
        return saved
    if saved.get('executor') != 'CODEX':
        raise ValueError('Codex session changed before dispatch')
    if 'variant' in overrides and overrides['variant'] != (saved.get('variant') or 'DEFAULT'):
        raise ValueError('Codex follow-ups retain the saved variant')
    config = saved.copy()
    if 'model_id' in overrides and overrides['model_id'] != saved.get('model_id'):
        config.pop('reasoning_id', None)
    config.update(overrides)
    return config


def bind_digest(digest, overrides):
    # Keep the original prompt prefix for unresolved-delivery protection.
    if not overrides:
        return digest
    payload = json.dumps(overrides, sort_keys=True).encode()
    return digest + ':' + hashlib.sha256(payload).hexdigest()


def followup(api, args):
    if set(args) & api.launcher.SELECTION:
        sid = api.valid_uuid(args.get('session_id'))
        session = api.launcher.unwrap(api.http_get('/api/sessions/' + sid))
        if session.get('id') != sid:
            raise ValueError('Session identity mismatch')
        if session.get('executor') != 'CODEX':
            return api.local_followup(args)
        # A model selection cannot change the saved variant or permissions.
        if 'permission_policy' in args:
            raise ValueError('Codex follow-ups retain the saved variant and permissions')
    return api.followup_dispatch.dispatch(api, args)
