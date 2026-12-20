"""@function host-specific default normalization for JSON schema parameters."""
from __future__ import annotations

import inspect
import re
import types
import typing
from typing import Any, Callable, Union, get_args, get_origin

_NULLABLE_ANNOTATION_RE = re.compile(r"(?:^|\b)(?:None|Optional|Any)(?:\b|$)")
_UNRESOLVED = object()


def _hint_allows_none(hint: Any) -> bool:
    if hint is Any or hint is type(None):
        return True
    return get_origin(hint) in (Union, types.UnionType) and type(None) in get_args(hint)


def _resolve_single_param_hint(fn: Callable, param: inspect.Parameter) -> Any:
    ann = param.annotation
    if ann is inspect.Parameter.empty:
        return Any
    if not isinstance(ann, str):
        return ann
    fn_globals = getattr(inspect.unwrap(fn), "__globals__", None) or {}
    eval_ns = {**getattr(typing, "__dict__", {}), **fn_globals}
    try:
        return eval(ann, eval_ns)  # noqa: S307 - resolving PEP 563 parameter annotation in function's own globals
    except Exception:
        return _UNRESOLVED


def _null_defaults(fn: Callable, sig: inspect.Signature) -> dict[str, Any]:
    """Optional parameters whose annotation excludes None, with their defaults."""
    hints_ok = True
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
        hints_ok = False
    out: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if param.default is inspect.Parameter.empty or param.default is None:
            continue
        if hints_ok:
            hint = hints.get(name, Any)
            if _hint_allows_none(hint):
                continue
            out[name] = param.default
            continue
        hint = _resolve_single_param_hint(fn, param)
        if hint is _UNRESOLVED:
            ann_str = str(param.annotation).strip()
            if _NULLABLE_ANNOTATION_RE.search(ann_str):
                continue
            out[name] = param.default
            continue
        if _hint_allows_none(hint):
            continue
        out[name] = param.default
    return out
