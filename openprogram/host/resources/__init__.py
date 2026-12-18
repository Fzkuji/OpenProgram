"""Shared resource contracts and provider dispatch.

``registry`` is built, with the built-in providers, on first use: registering
checks each action's JSON Schema, which loads jsonschema, and the server
imports modules of this package for routes before it binds its port.
"""
import threading

from .registry import ResourceProvider, ResourceRegistry

# Importing the submodule above bound its name here; ``registry`` is the
# shared instance, built by __getattr__.
del registry  # noqa: F821

_lock = threading.Lock()
_built: list[ResourceRegistry] = []


def __getattr__(name: str):
    if name != "registry":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    with _lock:
        if not _built:
            from .providers.builtin import register_builtins

            shared = ResourceRegistry(include_applications=True)
            register_builtins(shared)
            _built.append(shared)
            globals()["registry"] = shared
    return _built[0]


__all__ = ["ResourceProvider", "ResourceRegistry", "registry"]
