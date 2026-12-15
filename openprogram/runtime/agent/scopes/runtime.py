"""Own standalone execution resources without constructing a provider early."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
import uuid

from ..runtime.ask_operations import QuestionsOperations

_current_trace_path: ContextVar[Path | None] = ContextVar("_current_trace_path", default=None)


@dataclass
class RunScope:
    """Active runtime and trace persistence handle for a ``run_scope`` block."""

    runtime: Any
    session_id: str
    trace_path: Path | None
    store: Any


class _LazyRuntime(QuestionsOperations):
    """Resolve the existing provider Runtime only when it is used."""
    def __init__(self, *, model: str | None = None):
        object.__setattr__(self, '_runtime', None)
        object.__setattr__(self, '_settings', {})
        object.__setattr__(self, '_default_model', model)

    def _resolve(self, model=None):
        if self._runtime is None:
            from openprogram.runtime.agent.runtime.factory import create_runtime
            if not model:
                from ..runtime import shared
                options_var = getattr(shared, '_current_agent_options', None)
                options = options_var.get() if options_var is not None else None
                model = (options or {}).get('model')
            if not model:
                model = self._settings.get('model')
            if not model:
                model = self._default_model
            from openprogram.models.providers.catalog.models import split_model_ref
            provider, model_id = split_model_ref(model)
            if provider and model_id:
                runtime = create_runtime(provider=provider, model=model_id)
            elif model:
                runtime = create_runtime(model=model)
            else:
                runtime = create_runtime()
            for key, value in self._settings.items():
                setattr(runtime, key, value)
            object.__setattr__(self, '_runtime', runtime)
        return self._runtime

    def can_ask(self):
        if self._runtime is not None:
            return self._runtime.can_ask()
        return super().can_ask()

    def ask(self, *args, **kwargs):
        if self._runtime is not None:
            return self._runtime.ask(*args, **kwargs)
        return super().ask(*args, **kwargs)

    @contextmanager
    def _active_runtime(self, model=None):
        from .state import _current_runtime
        runtime = self._resolve(model)
        token = _current_runtime.set(runtime)
        try:
            yield runtime
        finally:
            _current_runtime.reset(token)

    def exec(self, *args, **kwargs):
        with self._active_runtime(kwargs.get('model')) as runtime:
            return runtime.exec(*args, **kwargs)

    async def async_exec(self, *args, **kwargs):
        with self._active_runtime(kwargs.get('model')) as runtime:
            return await runtime.async_exec(*args, **kwargs)

    def __getattr__(self, name):
        if name in self._settings:
            return self._settings[name]
        if self._runtime is None:
            if name in ('system', 'last_usage', 'api_model', '_question_transport',
                        'on_stream', '_skills_config', '_skills_cache_key', 'api_key'):
                return None
            if name == 'last_blocks':
                return []
            if name == 'last_agent_iteration_count':
                return 0
            if name in ('usage_is_cumulative', 'has_session', '_closed'):
                return False
            if name in ('model', 'provider_id'):
                from ..runtime.shared import _current_agent_options
                model = (
                    _current_agent_options.get().get('model')
                    or self._settings.get('model')
                    or self._default_model
                )
                if model and (':' in model or '/' in model):
                    delimiter = ':' if ':' in model else '/'
                    provider, model_id = model.split(delimiter, 1)
                    return provider if name == 'provider_id' else model_id
                return (model or 'default') if name == 'model' else None
            if name == 'thinking_level':
                return 'off'
            raise AttributeError(name)
        return getattr(self._runtime, name)

    def __setattr__(self, name, value):
        self._settings[name] = value
        if self._runtime is not None:
            setattr(self._runtime, name, value)

    def close(self):
        if self._runtime is not None:
            self._runtime.close()


def _profile_model(runtime):
    """Whether a scope's runtime is already a model built from a profile.

    A host-supplied ``call=`` is not, and neither is the placeholder that
    has not resolved a provider: the run may never ask for one.
    """
    if isinstance(runtime, _LazyRuntime):
        return runtime._runtime is not None
    return getattr(runtime, "_call_fn", None) is None


def profile_model_in_use():
    """A request is about to go to a model built from the profile.

    A standalone run that began owned by the process is the profile
    owner's from here on: it now runs on that profile's credentials, so
    what the profile keeps for its owner is open to it. The request object
    is shared by everything the run started, so all of it sees the owner.
    """
    from ..turns.request import current_turn_request
    from openprogram.state.standalone import open_profile
    open_profile()
    request = current_turn_request.get()
    if request is not None and getattr(request, "_process_owned", False):
        from openprogram.runtime.permissions.authority import owner_principal_id
        from openprogram.runtime.permissions.modes import global_default_permission
        request.principal_id = owner_principal_id()
        request.permission_mode = global_default_permission()
        request._process_owned = False


def _resolve_trace_dir(trace_dir: str | os.PathLike[str] | Literal[False] | None) -> Path | None:
    """Resolve whether traces persist to disk and return the directory path."""
    if trace_dir is False:
        return None
    if trace_dir is True:
        raise TypeError("trace_dir=True names no folder: pass the directory to keep traces in, "
                        "or False to keep none")
    if trace_dir is not None:
        if isinstance(trace_dir, str) and not trace_dir.strip():
            raise ValueError("trace_dir must not be an empty string")
        return Path(trace_dir)
    env_dir = (os.environ.get("OPENPROGRAM_TRACE_DIR") or "").strip()
    return Path(env_dir) if env_dir else None


def _open_trace_writer(
    stack: ExitStack,
    trace_path: Path | None,
    *,
    session_id: str | None = None,
):
    """Create or reopen a SessionStore + SessionNodeWriter bound into ``_store``."""
    from openprogram.state.store import SessionNodeWriter, SessionStore, _store

    directory = (
        trace_path
        if trace_path is not None
        else stack.enter_context(TemporaryDirectory(prefix='openprogram-execution-'))
    )
    store = SessionStore(directory)
    stack.callback(store.close)
    sid = session_id or uuid.uuid4().hex
    if store.get_session(sid) is None:
        store.create_session(sid, 'standalone', source='python')
    writer = SessionNodeWriter(store, sid)
    token = _store.set(writer)
    stack.callback(_store.reset, token)
    trace_token = _current_trace_path.set(trace_path)
    stack.callback(_current_trace_path.reset, trace_token)
    return store, writer, sid


@contextmanager
def execution_scope(runtime=None):
    """Reuse ambient resources; release only resources owned by this entry."""
    from .state import _close_owned_runtime, _current_runtime
    from openprogram.state.store import _store
    from ..turns.request import TurnRequest, current_turn_request
    with ExitStack() as stack:
        current = runtime if runtime is not None else _current_runtime.get(None)
        if current is None:
            current = _LazyRuntime()
            stack.callback(_close_owned_runtime, current)
        if current is not _current_runtime.get(None):
            token = _current_runtime.set(current)
            stack.callback(_current_runtime.reset, token)
        writer = _store.get()
        if writer is None:
            _, writer, _ = _open_trace_writer(stack, _resolve_trace_dir(None))
        if current_turn_request.get() is None:
            from openprogram.runtime.permissions.authority import standalone_owner_authority
            profile_model = _profile_model(current)
            from openprogram.runtime.permissions.modes import DEFAULT_PERMISSION, global_default_permission
            # The profile's default permission mode is its owner's: a run
            # on a host-supplied model keeps the built-in default.
            request = TurnRequest(session_id=getattr(writer, "session_id", "standalone"), user_text='',
                                  agent_id='standalone', source='python',
                                  permission_mode=global_default_permission() if profile_model else DEFAULT_PERMISSION,
                                  **standalone_owner_authority(profile_model=profile_model))
            # Told apart from a request some turn built: only this one may
            # still become the profile owner's (profile_model_in_use).
            request._process_owned = not profile_model
            token = current_turn_request.set(request)
            stack.callback(current_turn_request.reset, token)
            # A script's run is not one of the host's conversations: it
            # writes nothing into the profile directory and reads none of
            # the owner's memory (openprogram.state.standalone).
            from openprogram.state.standalone import standalone_run
            stack.enter_context(standalone_run(profile_open=profile_model))
        yield current


@contextmanager
def run_scope(
    trace_dir: str | os.PathLike[str] | Literal[False] | None = None,
    *,
    model: str | None = None,
    session_id: str | None = None,
    runtime: Any = None,
):
    """Reuse one Runtime and SessionStore across calls, optionally persisting traces.

    ``trace_dir`` says where the calls' traces are kept:

    - a directory path: written there, and reopened there with ``session_id``;
    - ``None`` (the default): in ``$OPENPROGRAM_TRACE_DIR`` when it is set,
      otherwise only in memory, or in the enclosing ``run_scope``'s store;
    - ``False``: only in memory, even inside a scope that keeps them.

    A script's run never writes into the profile directory, whatever this is.
    """
    from .state import _close_owned_runtime, _current_runtime
    from openprogram.state.store import _store

    with ExitStack() as stack:
        resolved_dir = _resolve_trace_dir(trace_dir)
        ambient_runtime = _current_runtime.get(None)
        if runtime is not None:
            current = runtime
        elif model is not None:
            current = _LazyRuntime(model=model)
            stack.callback(_close_owned_runtime, current)
        elif ambient_runtime is not None:
            current = ambient_runtime
        else:
            current = _LazyRuntime()
            stack.callback(_close_owned_runtime, current)
        if current is not ambient_runtime:
            rt_token = _current_runtime.set(current)
            stack.callback(_current_runtime.reset, rt_token)

        ambient_writer = _store.get()
        if (
            ambient_writer is not None
            and resolved_dir is None
            and trace_dir is not False
            and session_id is None
        ):
            store = getattr(ambient_writer, "store", None)
            sid = getattr(ambient_writer, "session_id", "standalone")
            effective_trace_path = _current_trace_path.get()
        else:
            store, _writer, sid = _open_trace_writer(
                stack, resolved_dir, session_id=session_id,
            )
            effective_trace_path = resolved_dir

        with execution_scope(runtime=current):
            yield RunScope(
                runtime=current,
                session_id=sid,
                trace_path=effective_trace_path,
                store=store,
            )


runtime_scope = execution_scope

__all__ = [
    "_LazyRuntime",
    "RunScope",
    "profile_model_in_use",
    "execution_scope",
    "runtime_scope",
    "run_scope",
]
