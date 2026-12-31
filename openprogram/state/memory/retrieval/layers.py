"""Read one logical memory that spans several workspaces.

A person works in many projects but is one person. What they prefer, how
they want things written, who they are — that belongs everywhere. What a
particular repository decided last Tuesday belongs to that repository.

A layer is one workspace plus a name. Reads span every layer; a write names
the layer it lands in. Layers never merge on disk: each stays an ordinary
workspace with its own git history and index.

With a single layer every method returns exactly what ``inspect`` returns
for that root — no qualification, no combined revision — so a conversation
outside a project sees no change. With several layers, paths are qualified
with the layer name (``project:topics/api.md``) so a caller can always tell
where something came from, and can read it back.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import inspect

SEPARATOR = ":"
FORBIDDEN_IN_NAME = (SEPARATOR, "=", " ", "/")


@dataclass(frozen=True)
class Layer:
    """One named workspace."""

    name: str
    root: Path


class LayeredMemory:
    """Several workspaces read as one, ordered narrowest first.

    Order decides which layer's answer comes first when both match.
    ``default`` names where an unqualified path points and where a write
    lands when the caller does not say; it is the first layer unless given.
    """

    def __init__(self, layers: list[Layer], *, default: str | None = None):
        if not layers:
            raise ValueError("a layered memory needs at least one layer")
        names = [layer.name for layer in layers]
        if len(set(names)) != len(names):
            raise ValueError(f"layer names must be unique: {names}")
        for name in names:
            for char in FORBIDDEN_IN_NAME:
                if char in name:
                    raise ValueError(
                        f"layer name may not contain {char!r}: {name}"
                    )
        self.layers = layers
        self.single = len(layers) == 1
        self.default = self.resolve(default) if default else layers[0]

    @property
    def names(self) -> list[str]:
        return [layer.name for layer in self.layers]

    def resolve(self, name: str) -> Layer:
        for layer in self.layers:
            if layer.name == name:
                return layer
        known = ", ".join(self.names)
        raise ValueError(f"no such layer: {name} (have {known})")

    def split(self, path: str) -> tuple[Layer, str]:
        """Split ``layer:path`` into its layer and the path within it.

        Only a prefix that names a real layer counts as qualification, so a
        file whose own name contains a colon never routes to the wrong
        place. An unqualified path belongs to the default layer.
        """
        if SEPARATOR in path:
            name, _, rest = path.partition(SEPARATOR)
            for layer in self.layers:
                if layer.name == name:
                    return layer, rest
        return self.default, path

    def qualify(self, layer: Layer, path: str) -> str:
        return path if self.single else f"{layer.name}{SEPARATOR}{path}"

    def status(self, **kwargs: Any) -> dict[str, Any]:
        if self.single:
            return inspect.status(self.default.root, **kwargs)
        per_layer: dict[str, Any] = {}
        for layer in self.layers:
            try:
                if not layer.root.is_dir():
                    # inspect.status counts zeros for a missing directory;
                    # a vanished project folder must be visible instead.
                    raise FileNotFoundError(layer.root)
                per_layer[layer.name] = inspect.status(layer.root, **kwargs)
            except Exception:  # noqa: BLE001 - a bad layer is reported, not fatal
                per_layer[layer.name] = {"error": "unreadable"}
        readable = {
            name: data for name, data in per_layer.items() if "revision" in data
        }
        if not readable:
            raise ValueError("no layer could be read")
        return {
            "layers": per_layer,
            "default_layer": self.default.name,
            # One revision string over all readable layers, so a stale
            # write in any of them is rejected rather than silently applied.
            "revision": " ".join(
                f"{name}={data['revision']}" for name, data in readable.items()
            ),
        }

    def list_files(self, *, prefix: str = "", **kwargs: Any) -> dict[str, Any]:
        if self.single:
            return inspect.list_files(self.default.root, prefix=prefix, **kwargs)
        targets, within = self._targets(prefix)
        limit = int(kwargs.get("limit", 200))
        files: list[dict[str, Any]] = []
        total = 0
        error: Exception | None = None
        for layer in targets:
            try:
                data = inspect.list_files(layer.root, prefix=within, **kwargs)
            except Exception as exc:  # noqa: BLE001
                error = exc
                continue
            total += data.get("total", len(data.get("files", [])))
            for entry in data.get("files", []):
                files.append({
                    **entry,
                    "path": self.qualify(layer, entry["path"]),
                    "layer": layer.name,
                })
        if not files and error is not None:
            # A bad argument must reach the caller. Only a layer that
            # failed while another answered is passed over.
            raise error
        return {
            "files": files[:limit],
            "total": total,
            "truncated": total > limit or len(files) > limit,
        }

    def read_file(self, path: str, **kwargs: Any) -> dict[str, Any]:
        layer, within = self.split(path)
        data = inspect.read_file(layer.root, within, **kwargs)
        if self.single:
            return data
        return {
            **data,
            "path": self.qualify(layer, data.get("path", within)),
            "layer": layer.name,
        }

    def grep(self, query: str, *, prefix: str = "", **kwargs: Any) -> dict[str, Any]:
        if self.single:
            return inspect.grep(self.default.root, query, prefix=prefix, **kwargs)
        targets, within = self._targets(prefix)
        limit = int(kwargs.get("limit", 50))
        matches: list[dict[str, Any]] = []
        total = 0
        error: Exception | None = None
        for layer in targets:
            try:
                data = inspect.grep(layer.root, query, prefix=within, **kwargs)
            except Exception as exc:  # noqa: BLE001
                error = exc
                continue
            total += data.get("total", 0)
            for match in data.get("matches", []):
                matches.append({
                    **match,
                    "path": self.qualify(layer, match["path"]),
                    "layer": layer.name,
                })
        if not matches and error is not None:
            raise error
        return {
            "matches": matches[:limit],
            "total": total,
            "truncated": total > limit or len(matches) > limit,
        }

    def search(
        self,
        query: str,
        *,
        top_k: int = 8,
        path_prefix: str | None = None,
        filter_relevant: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Rank across layers.

        Each layer scores its own blocks with its own statistics, so scores
        are not comparable between layers. Interleaving by rank keeps a
        small layer from being buried by a large one, which straight
        score-sorting would do. The first layer's hit comes first at every
        rank. When ``filter_relevant=True``, each layer's hits are filtered
        through ``relevant()`` *before* interleaving and ``top_k`` slicing so
        noise in one layer cannot evict valid hits from another.
        """
        if self.single:
            if path_prefix is not None:
                kwargs["path_prefix"] = path_prefix
            data = inspect.search(self.default.root, query, top_k=top_k, **kwargs)
            if filter_relevant and not kwargs.get("explain"):
                from ..local_backend import relevant

                data = {**data, "results": relevant(data.get("results", []))}
            return data
        targets, within = self._targets(path_prefix or "")
        per_layer: list[list[dict[str, Any]]] = []
        filtered_out_layers: list[list[dict[str, Any]]] = []
        # ``wait`` is for the whole search, not for each layer.
        wait = kwargs.pop("wait", None)
        until = None if wait is None else time.monotonic() + wait
        method = kwargs.get("method", "bm25")
        explain = bool(kwargs.get("explain"))
        meta: dict[str, Any] = {}
        error: Exception | None = None
        for layer in targets:
            try:
                data = inspect.search(
                    layer.root, query, top_k=top_k,
                    path_prefix=within or None,
                    wait=None if until is None else max(0.0, until - time.monotonic()), **kwargs,
                )
            except Exception as exc:  # noqa: BLE001
                # EMBEDDING_UNAVAILABLE and friends must surface if no
                # layer answers; a broken layer next to a working one is
                # skipped.
                error = exc
                continue
            method = data.get("method", method)
            if explain and not meta:
                for key in ("resolved_method", "embedding_model", "multilingual", "cjk_bypassed"):
                    if key in data:
                        meta[key] = data[key]
            layer_hits = [
                {
                    **hit,
                    "path": self.qualify(layer, hit["path"]),
                    "layer": layer.name,
                }
                for hit in data.get("results", [])
            ]
            if filter_relevant and not explain:
                from ..local_backend import relevant

                layer_hits = relevant(layer_hits)
            per_layer.append(layer_hits)
            if explain:
                filtered_out_layers.append([
                    {
                        **hit,
                        "path": self.qualify(layer, hit["path"]),
                        "layer": layer.name,
                    }
                    for hit in data.get("filtered_out", [])
                ])
        if not per_layer and error is not None:
            raise error
        interleaved: list[dict[str, Any]] = []
        for rank in range(max((len(r) for r in per_layer), default=0)):
            for results in per_layer:
                if rank < len(results):
                    interleaved.append(results[rank])
        out: dict[str, Any] = {"method": method, "results": interleaved[: max(1, int(top_k))]}
        if explain:
            interleaved_filtered: list[dict[str, Any]] = []
            for rank in range(max((len(r) for r in filtered_out_layers), default=0)):
                for rows in filtered_out_layers:
                    if rank < len(rows):
                        interleaved_filtered.append(rows[rank])
            out.update(meta)
            out["filtered_out"] = interleaved_filtered
        return out

    def _targets(self, prefix: str) -> tuple[list[Layer], str]:
        """A qualified prefix narrows to one layer; a bare one spans all."""
        if prefix and SEPARATOR in prefix:
            name, _, rest = prefix.partition(SEPARATOR)
            for layer in self.layers:
                if layer.name == name:
                    return [layer], rest
        return self.layers, prefix
