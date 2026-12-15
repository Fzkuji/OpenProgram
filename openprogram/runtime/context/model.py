"""Task-local context content and DAG history selection."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import ExitStack, contextmanager
from copy import deepcopy
import inspect
from typing import Any

from openprogram.host.errors import OpenProgramError
from openprogram.runtime.context.scope import _current_context

UNSET = object()
DELETE = object()
_current = _current_context


HISTORY_MODES = (None, "thread", "chat")


class Context(MutableMapping[str, Any]):
    """Named content with a parent scope and optional history selection.

    A Context is a mapping from names to content. A block is a value, copied
    when it is stored; a provider is a synchronous callable that takes this
    Context and computes the value each time it is read (``ctx[name]``,
    ``dict(ctx)``) and on each model request. Local writes persist on this
    object; derived scopes copy the effective content. ``Context.DELETE`` as a
    value removes a name, including one a derived scope inherited. Content
    does not change system instructions or tool permissions.

    ``history`` selects the history a model call sees: ``None`` for none,
    ``"thread"`` for the earlier calls made with this same context object,
    ``"chat"`` for the conversation, or a callable ``(node, context) -> bool``
    that selects conversation nodes. Unset, a plain call sees the
    conversation and a workflow role call sees none.
    """

    DELETE = DELETE

    def __init__(self, blocks: Mapping[str, Any] | None = None, *,
                 parent: Context | None = None,
                 providers: Mapping[str, Callable] | None = None,
                 history: Any = UNSET, call_id: Any = UNSET,
                 store: Any = UNSET, head_id: Any = UNSET,
                 excluded_call_ids: Any = UNSET, thread: Any = UNSET):
        self.parent = parent
        self.excluded_call_ids = frozenset(parent.excluded_call_ids if parent is not None else ()) if excluded_call_ids is UNSET else frozenset(excluded_call_ids)
        self.store = (parent.store if parent is not None else None) if store is UNSET else store
        self.head_id = (parent.head_id if parent is not None else None) if head_id is UNSET else head_id
        self._store_explicit = store is not UNSET or (parent is not None and parent._store_explicit)
        self._head_explicit = head_id is not UNSET or (parent is not None and parent._head_explicit)
        if self.store is not None and not all(callable(getattr(self.store, name, None)) for name in ("load", "append", "update")):
            raise TypeError("Context store must be a SessionNodeWriter.")
        self._blocks = deepcopy(parent._blocks) if parent is not None else {}
        self._providers = dict(parent._providers) if parent is not None else {}
        self._deleted = set(parent._deleted) if parent is not None else set()
        if history is not UNSET and history not in HISTORY_MODES and not callable(history):
            raise TypeError("Context history must be None, 'thread', 'chat', or a callable.")
        self._history_explicit = history is not UNSET or (parent is not None and parent._history_explicit)
        self.history = (parent.history if parent is not None else "chat") if history is UNSET else history
        if thread is not UNSET:
            self._thread = thread
        elif history is not UNSET or parent is None:
            self._thread = []
        else:
            self._thread = parent._thread
        self.call_id = (parent.call_id if parent is not None else None) if call_id is UNSET else call_id
        for name, value in (blocks or {}).items():
            self[name] = value
        for name, provider in (providers or {}).items():
            if not callable(provider) or inspect.iscoroutinefunction(provider):
                raise TypeError(f"Context provider {name!r} must be a synchronous callable.")
            self._deleted.discard(name)
            self._providers[name] = provider
            self._blocks.pop(name, None)

    @classmethod
    def for_session(cls, store, session_id: str, *, head_id=UNSET, **options):
        """Select a persistent session without creating or loading a provider."""
        from openprogram.state.store import SessionNodeWriter
        return cls(store=SessionNodeWriter(store, session_id), head_id=head_id, **options)

    @property
    def session_id(self):
        """The selected execution graph, independent of named content."""
        return getattr(self.store, 'session_id', None)

    @classmethod
    def current(cls) -> Context | None:
        """Return the context bound to this task."""
        return _current.get()

    def derive(self, blocks: Mapping[str, Any] | None = None, *,
               providers: Mapping[str, Callable] | None = None,
               history: Any = UNSET, call_id: Any = UNSET,
               store: Any = UNSET, head_id: Any = UNSET,
               excluded_call_ids: Any = UNSET, thread: Any = UNSET) -> Context:
        """Create a child with an independent content snapshot.

        The child shares this context's thread unless ``history`` is given,
        which starts a new one."""
        return type(self)(blocks, parent=self, providers=providers,
                          history=history, call_id=call_id, store=store, head_id=head_id,
                          excluded_call_ids=excluded_call_ids, thread=thread)

    @property
    def thread(self) -> list[dict]:
        """The ``{"role", "text"}`` turns recorded by calls made with this context."""
        return self._thread

    def merge(self, other: Context) -> Context:
        """Create a child with content and selection from another context."""
        blocks = {name: DELETE for name in other._deleted}
        blocks.update(other._blocks)
        return self.derive(blocks, providers=other._providers,
                           history=other.history if other._history_explicit else UNSET,
                           thread=other._thread if other._history_explicit else UNSET,
                           store=other.store if other._store_explicit else UNSET,
                           head_id=other.head_id if other._head_explicit else UNSET)

    @contextmanager
    def bind(self):
        """Bind this context and restore the previous task binding."""
        from openprogram.state.store import _store, SessionNodeWriter
        from openprogram.runtime.context.scope import _call_id, _forced_predecessor

        with ExitStack() as stack:
            writer = _store.get()
            if self.store is not None:
                if not isinstance(self.store, SessionNodeWriter):
                    raise TypeError("Context store must be a SessionNodeWriter.")
                if writer is not None and (
                    writer is not self.store
                    and (
                        getattr(writer, "store", None) is not getattr(self.store, "store", None)
                        or getattr(writer, "session_id", None) != getattr(self.store, "session_id", None)
                    )
                ):
                    raise ValueError("Context store differs from the active session writer.")
                if writer is None:
                    writer = self.store
                    token = _store.set(writer)
                    stack.callback(_store.reset, token)
            if self.head_id is not None:
                if writer is None:
                    raise ValueError(f"Context head {self.head_id!r} does not exist.")
                msg_exists = getattr(getattr(writer, "store", None), "message_exists", None)
                sid = getattr(writer, "session_id", None)
                head_ok: bool | None = None
                if callable(msg_exists) and sid:
                    try:
                        if msg_exists(sid, self.head_id):
                            head_ok = True
                    except Exception:
                        head_ok = None
                if not head_ok:
                    try:
                        nodes = writer.load(frozen=False).nodes
                    except TypeError:
                        nodes = writer.load().nodes
                    if self.head_id not in nodes:
                        raise ValueError(f"Context head {self.head_id!r} does not exist.")
                if not _call_id.get() and _forced_predecessor.get() != self.head_id:
                    token = _forced_predecessor.set(self.head_id)
                    stack.callback(_forced_predecessor.reset, token)
            token = _current.set(self)
            stack.callback(_current.reset, token)
            try:
                yield self
            except GeneratorExit:
                # An abandoned producer's generator may be collected in a
                # different Context. Those tokens cannot reset that Context;
                # close all callbacks without an unraisable GC exception.
                try:
                    stack.close()
                except ValueError:
                    pass
                raise

    def __getitem__(self, name: str) -> Any:
        """The content under ``name``: a block's value, or what its provider computes now."""
        if name in self._providers:
            with self.bind():
                return resolve_provider(self, name, self._providers[name])
        return self._blocks[name]

    def __contains__(self, name: object) -> bool:
        return name in self._blocks or name in self._providers

    def __setitem__(self, name: str, value: Any) -> None:
        if not isinstance(name, str):
            raise TypeError("Context block names must be strings.")
        self._providers.pop(name, None)
        if value is DELETE:
            self._blocks.pop(name, None)
            self._deleted.add(name)
            return
        self._deleted.discard(name)
        self._blocks[name] = deepcopy(value)

    def __delitem__(self, name: str) -> None:
        if name in self._providers:
            del self._providers[name]
        else:
            del self._blocks[name]
        self._deleted.add(name)

    def __iter__(self) -> Iterator[str]:
        return iter(dict.fromkeys((*self._blocks, *self._providers)))

    def __len__(self) -> int:
        return len(set(self._blocks) | set(self._providers))


def resolve_provider(context: Context, name: str, provider: Callable) -> Any:
    """Run one provider for ``context``; a failure names the provider and is not retried."""
    try:
        value = provider(context)
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            raise TypeError("The provider returned an awaitable.")
        return deepcopy(value)
    except Exception as exc:
        raise ContextProviderError(name, exc) from exc


class ContextProviderError(OpenProgramError, RuntimeError):
    """A Context provider raised; ``name`` is the provider's block name.

    It is not retried (``retryable`` is False): the provider runs again on the
    next read, so a retry would only repeat the failure.
    """

    retryable = False

    def __init__(self, name: str, error: BaseException) -> None:
        super().__init__(f"Context provider {name!r} failed: {error}")
        self.name = name
