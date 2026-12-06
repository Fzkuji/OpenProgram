"""@function host-specific default normalization for JSON schema parameters."""
from __future__ import annotations

import inspect
import types
import typing
from typing import Any, Callable, Union, get_args, get_origin


def _null_defaults(fn: Callable, sig: inspect.Signature) -> dict[str, Any]:
    """Optional parameters whose annotation excludes None, with their defaults."""
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    out: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if param.default is inspect.Parameter.empty or param.default is None:
            continue
        hint = hints.get(name, Any)
        if hint is Any or hint is type(None):
            continue
        if get_origin(hint) in (Union, types.UnionType) and type(None) in get_args(hint):
            continue
        out[name] = param.default
    return out
