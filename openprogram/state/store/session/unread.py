"""A row or the facts of a node with their large values left in the record until something asks for them."""
from __future__ import annotations

import copy
from collections.abc import Iterable, Iterator
from typing import Any


class _Unread:
    """Stands in an ``UnreadDict`` for a value that is still stored."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<unread>"

    def __str__(self) -> str:
        # orjson walks a dict subclass past its methods and hands this to
        # ``str``; failing sends the caller to ``json``, which asks for items.
        raise TypeError("a value that was not read yet is not text")

    def __deepcopy__(self, _memo: dict) -> "_Unread":
        return self

    def __reduce__(self) -> str:
        return "UNREAD"


UNREAD = _Unread()
_raw_get = dict.__getitem__
_raw_items = dict.items


class UnreadDict(dict):
    """A dict with all its keys whose unread values are fetched when asked for.

    ``source.value(name)`` gives one value; ``name`` is the key after ``prefix``.
    The dict itself keeps no fetched value, so a reader never puts an old one
    over what a writer has set meanwhile.
    Everything that hands the values on (``dict(d)``, ``{**d}``, ``items``,
    ``==``, copying, JSON) gives the whole content as a plain dict would.
    """

    __slots__ = ("source", "prefix")

    def __new__(cls, content: Iterable = (), source: Any = None, prefix: str = "") -> Any:
        # ``dataclasses.asdict`` makes a dict of the same type from the values.
        return dict(content) if source is None else dict.__new__(cls)

    def __init__(self, content: Iterable, source: Any, prefix: str = ""):
        dict.__init__(self, content)
        self.source = source
        self.prefix = prefix

    def raw_fields(self) -> dict:
        """The content with ``UNREAD`` where a value is unread, as a plain dict."""
        return dict(_raw_items(self))

    def _fetch(self, key: str) -> Any:
        return self.source.value(self.prefix + key)

    def unread(self, key: str) -> bool:
        return dict.get(self, key) is UNREAD

    def copy_unread(self) -> "UnreadDict":
        """A copy that fetches as this one does, without fetching now."""
        return UnreadDict(_raw_items(self), self.source, self.prefix)

    # A Python ``__iter__`` keeps ``dict(d)`` and ``{**d}`` from copying the
    # stored values directly: they ask for each key instead.
    def __iter__(self) -> Iterator:
        return dict.__iter__(self)

    def __getitem__(self, key: Any) -> Any:
        value = _raw_get(self, key)
        return self._fetch(key) if value is UNREAD else value

    def get(self, key: Any, default: Any = None) -> Any:
        value = dict.get(self, key, default)
        return self._fetch(key) if value is UNREAD else value

    def items(self):  # type: ignore[override]
        return self.copy().items()

    def values(self):  # type: ignore[override]
        return self.copy().values()

    def copy(self) -> dict:
        return {key: self._fetch(key) if value is UNREAD else value for key, value in list(_raw_items(self))}

    def pop(self, key: Any, *default: Any) -> Any:
        value = dict.pop(self, key, *default)
        return self._fetch(key) if value is UNREAD else value

    def popitem(self) -> tuple:
        key, value = dict.popitem(self)
        return key, self._fetch(key) if value is UNREAD else value

    def setdefault(self, key: Any, default: Any = None) -> Any:
        value = dict.setdefault(self, key, default)
        return self._fetch(key) if value is UNREAD else value

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, dict):
            return NotImplemented  # ``None in (metadata, ...)`` reads nothing.
        return self.copy() == (other.copy() if isinstance(other, UnreadDict) else other)

    def __ne__(self, other: Any) -> bool:
        return not self == other

    __hash__ = None  # type: ignore[assignment]

    def __or__(self, other: Any) -> dict:
        return self.copy() | other

    def __ror__(self, other: Any) -> dict:
        return other | self.copy()

    def __copy__(self) -> dict:
        return self.copy()

    def __deepcopy__(self, memo: dict) -> "UnreadDict":
        # Unread values stay unread: a copy of a conversation reads nothing. Each
        # copy fetches for itself, so it shares no value with this one.
        return UnreadDict(((key, value if value is UNREAD else copy.deepcopy(value, memo))
                           for key, value in list(_raw_items(self))), copy.deepcopy(self.source, memo), self.prefix)

    def __reduce__(self):  # type: ignore[override]
        return dict, (self.copy(),)

    def __reduce_ex__(self, _protocol: Any):  # type: ignore[override]
        return self.__reduce__()


def copied(row: dict) -> dict:
    """A shallow copy of ``row`` that leaves its unread values unread."""
    return row.copy_unread() if isinstance(row, UnreadDict) else dict(row)


__all__ = ["UNREAD", "UnreadDict", "copied"]
