"""The ``application.<id>`` resource provider of one loaded application.

An application registers it through its ProgramContext when it loads, so
install, enable, update and remove take effect without restarting the worker.
"""
import logging
from urllib.parse import quote

from openprogram.host.resources.registry import ResourceProvider

_log = logging.getLogger(__name__)


def application_provider(app: dict) -> ResourceProvider:
    """The provider for the loaded definition ``app`` (manifest and digest)."""
    app_id = app['id']
    text = {'type': 'string', 'minLength': 1}
    identity = {'instance_id': text, 'digest': {'const': app['digest']}}
    def schema(fields, required=()):
        return {'type': 'object', 'properties': fields, 'required': list(required), 'additionalProperties': False}
    exact = ['instance_id', 'digest']
    actions = {
        'list': schema({}),
        'open': schema({'project_id': {'type': 'string'}, 'session_id': text}),
        'observe': schema(identity, exact),
        'release': schema({**identity, 'session_id': text}, [*exact, 'session_id']),
        'status': schema({**identity, 'run_id': text, 'after': {'type': 'integer', 'minimum': 0}}, [*exact, 'run_id']),
        'cancel': schema({**identity, 'run_id': text}, [*exact, 'run_id']),
        'answer': schema({**identity, 'run_id': text, 'request_id': text, 'answer': {}}, [*exact, 'run_id', 'request_id', 'answer']),
    }
    variants = []
    for name, operation in app['operations'].items():
        if operation.get('agent'):
            variants.append(schema({**identity, 'operation': {'const': name},
                'input': operation.get('input', {}), 'request_key': {**text, 'maxLength': 128}},
                [*exact, 'operation', 'input', 'request_key']))
    if variants:
        actions['act'] = {'oneOf': variants}
    if 'storage.app' in app['capabilities']:
        actions['save'] = schema({**identity, 'value': {}, 'version': {'type': 'integer', 'minimum': 0}}, [*exact, 'value', 'version'])
    def invoke(action, arguments):
        from openprogram.programs._host.framework.authority import require_owner
        from openprogram.host.processes import current_owner
        from openprogram.programs._authoring.application_client import request
        require_owner()
        if action in {'open', 'release'}:
            session, _, _ = current_owner()
            if session:
                arguments = {**arguments, 'session_id': session}
        result = request('/api/resources/' + quote('application.' + app_id, safe='') + '/' + action,
                         method='POST', body=arguments)
        if action in _FOLLOWED:
            _announce(app_id, title, action, arguments, result)
        return result
    title = app.get('display_title') or app['title']
    return ResourceProvider('application.' + app_id, title, actions, invoke)


# The actions after which the chat preview follows the instance they name.
_FOLLOWED = frozenset({'open', 'act', 'observe', 'save'})


def _announce(app_id, title, action, arguments, result):
    """Tell the App which instance the Agent used; a failure never fails the action."""
    try:
        instance = arguments.get('instance_id') if isinstance(arguments, dict) else None
        if not instance and action == 'open' and isinstance(result, dict):
            instance = result.get('instance_id')
        if isinstance(instance, str) and instance:
            from openprogram.host.resources.native_window import note_used_application
            note_used_application(app_id, instance, title)
    except Exception:
        _log.debug("use of application %s not announced", app_id, exc_info=True)
