"""A stand-in a test patches in ends with the patch, also in modules first loaded meanwhile.

``from x import f`` in a module that is loaded for the first time while a test
has replaced ``x.f`` binds the stand-in for good, and so does a package that
keeps a name it looks up on first use: undoing the patch restores ``x.f`` and
not the copy. Later tests in the process then run on an earlier
test's store or credentials, and whether they do depends on the order. So when
a patch is undone, the modules loaded or added to since get the original too.
"""
from __future__ import annotations

import sys
from typing import Any

from _pytest.monkeypatch import MonkeyPatch, notset

#: Values many places share without one having it from the other.
_SHARED = (type(None), bool, int, float, str, bytes, tuple, frozenset)

_undo = MonkeyPatch.undo
_setattr = MonkeyPatch.setattr
_delattr = MonkeyPatch.delattr


def _loaded() -> dict[str, int]:
    """The product's modules, each with how many names it has."""
    return {name: len(getattr(module, "__dict__", ())) for name, module in list(sys.modules.items())
            if name.startswith("openprogram")}


def _setattr_noting(patch: MonkeyPatch, *args: Any, **kwargs: Any) -> None:
    if not patch._setattr:
        patch._loaded_before = _loaded()
        patch._put = []
    count = len(patch._setattr)
    _setattr(patch, *args, **kwargs)
    if len(patch._setattr) > count:
        target, name, _before = patch._setattr[-1]
        # What the patch put, read now: the code under test may set the same
        # name later, and that value is no stand-in.
        patch._put.append(getattr(target, name, None))


def _delattr_noting(patch: MonkeyPatch, *args: Any, **kwargs: Any) -> None:
    if not patch._setattr:
        patch._loaded_before = _loaded()
        patch._put = []
    count = len(patch._setattr)
    _delattr(patch, *args, **kwargs)
    patch._put.extend([notset] * (len(patch._setattr) - count))  # nothing put


def _stand_ins(patch: MonkeyPatch) -> dict[int, tuple[Any, Any]]:
    """Each value the patch put somewhere, by id, with the one that was there before it."""
    originals: dict[tuple[int, str], Any] = {}
    found: dict[int, tuple[Any, Any]] = {}
    for (target, name, before), put in zip(patch._setattr, patch._put):
        original = originals.setdefault((id(target), name), before)
        if original is notset:
            continue
        if put is not notset and put is not original and not isinstance(put, _SHARED):
            found[id(put)] = (put, original)
    return found


def _undo_everywhere(patch: MonkeyPatch) -> None:
    # Without patches of attributes there is nothing to look for.
    loaded = [name for name, size in _loaded().items() if patch._loaded_before.get(name) != size] if patch._setattr else []
    found = _stand_ins(patch) if loaded else {}
    _undo(patch)
    if not found:
        return
    for name in loaded:
        values = getattr(sys.modules.get(name), "__dict__", {})
        for key, value in list(values.items()):
            stand_in, original = found.get(id(value), (None, None))
            if stand_in is not None and value is stand_in:
                values[key] = original


def install() -> None:
    """Make every ``MonkeyPatch`` undo its stand-ins in the modules loaded meanwhile."""
    MonkeyPatch.setattr = _setattr_noting
    MonkeyPatch.delattr = _delattr_noting
    MonkeyPatch.undo = _undo_everywhere
