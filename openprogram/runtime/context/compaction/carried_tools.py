"""The deferred tools a compaction summary carries past the turns it covers.

A request loads what its own messages loaded (``shared.tool_loads.loaded_tools``)
in first-load chronological order, so the provider's ``tools[]`` prefix only
grows at its end. A summary takes the place of the turns it covers and their
load records, so compaction writes ``carried_tool_names`` into the summary node
preserving that exact first-load order (evicting least-recently-used tools only
when definitions exceed ``CARRIED_WINDOW_SHARE`` of the model's window, while
keeping surviving tools in first-load order). Keeping order and membership
stable prevents post-compaction ``break_cause=tools:*`` prefix invalidations on
wires that send loaded tools in ``tools[]``. Only names are kept; a request
that sends definitions takes each from the load record that first sent it, so
the bytes match what the conversation already sent.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from openprogram.models.providers.shared.tool_loads import load_records, valid_tool_name
from openprogram.state.store.session.nodes import call_as_read

#: The summary node's metadata key: the names it carries, in first-load order.
CARRIED_TOOL_NAMES = "carried_tool_names"
#: Beside it: for each of them the id of the call whose load record first sent its
#: definition, so that a request reads those calls and not every one there was.
CARRIED_TOOL_RECORDS = "carried_tool_records"

#: The share of the context window the carried definitions may take; the
#: names past it stay listed in the deferred catalog, a search away.
CARRIED_WINDOW_SHARE = 0.05


def _is_visible_load_source(node: Any) -> bool:
    """Whether ``node`` is a visible, non-error code node whose load records
    entered the provider request (matching ``shared.tool_loads._loaded_by`` and
    ``session_dag.render``)."""
    if not node.is_code():
        return False
    md = node.metadata or {}
    return (
        ((md.get("expose") or "io") != "hidden")
        and not md.get("is_error")
        and not md.get("provider_executed")
        and not md.get("imported_from")
    )


def _model_results(nodes: list[Any], reply_ids: set[str]) -> list[Any]:
    """The tool results of the replies (or directly covered code nodes) in
    ``reply_ids``, as a request sends them: a model's call it has the result
    of, that is not hidden, provider-executed, or imported."""
    out: list[Any] = []
    for node in nodes:
        if (node.caller not in reply_ids and node.id not in reply_ids) or call_as_read(node) is None:
            continue
        md = node.metadata or {}
        if ((md.get("expose") or "io") == "hidden"
                or md.get("provider_executed")
                or md.get("imported_from")):
            continue
        out.append(node)
    return out


def _definition_tokens(definition: Any) -> int:
    return len(json.dumps(definition, ensure_ascii=False, default=str)) // 4 + 1


def first_records(nodes: Iterable[Any], names: Iterable[str]) -> dict[str, str]:
    """For each of these tools the id of the call that first sent its definition."""
    wanted = set(names)
    found: dict[str, str] = {}
    for node in sorted(nodes, key=lambda n: n.seq) if wanted else ():
        if not _is_visible_load_source(node):
            continue
        for entry in load_records((node.metadata or {}).get("details")):
            if entry["name"] in wanted:
                found.setdefault(entry["name"], node.id)
    return found


def first_definitions(nodes: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """Each loaded tool's definition as the conversation first sent it."""
    found: dict[str, dict[str, Any]] = {}
    for node in sorted(nodes, key=lambda n: n.seq):
        if not _is_visible_load_source(node):
            continue
        for entry in load_records((node.metadata or {}).get("details")):
            found.setdefault(entry["name"], entry["definition"])
    return found


def carried_tool_names(nodes: Iterable[Any], covers_ids: Iterable[str],
                       context_window: int = 0) -> list[str]:
    """The tools the turns in ``covers_ids`` had loaded, in first-load order.

    Membership matches ``shared.tool_loads.loaded_tools`` (ignoring error,
    hidden, provider-executed, and imported results). With a ``context_window``,
    if definitions exceed ``CARRIED_WINDOW_SHARE`` of it, least-recently-used
    tools are dropped first while all retained tools keep their exact
    first-load order so ``tools[]`` never mutates across compaction boundaries.
    """
    nodes = sorted(nodes, key=lambda n: n.seq)
    first_load: dict[str, tuple[int, int]] = {}
    last_use: dict[str, int] = {}
    definitions: dict[str, Any] = {}
    for node in _model_results(nodes, set(covers_ids)):
        md = node.metadata or {}
        if not md.get("is_error"):
            for idx, entry in enumerate(load_records(md.get("details"))):
                name = entry["name"]
                first_load.setdefault(name, (node.seq, idx))
                definitions.setdefault(name, entry["definition"])
                last_use[name] = node.seq
        called = call_as_read(node)[0]
        if called in last_use:
            last_use[called] = node.seq
    first_load_order = list(first_load)
    if context_window <= 0:
        return first_load_order
    budget = int(context_window * CARRIED_WINDOW_SHARE)
    total = sum(_definition_tokens(definitions.get(name)) for name in first_load_order)
    if total <= budget:
        return first_load_order
    # Over budget: keep the most recently used tools within budget, then
    # restore their original first-load relative order.
    by_recency = sorted(last_use, key=lambda name: (-last_use[name], first_load[name]))
    kept: set[str] = set()
    used = 0
    for name in by_recency:
        used += _definition_tokens(definitions.get(name))
        if used > budget:
            break
        kept.add(name)
    return [name for name in first_load_order if name in kept]


def carried_tools(graph: Any, summary: Any) -> list[dict[str, Any]]:
    """``{"name", "definition"}`` records of the tools ``summary`` carries.

    A summary written before compactions recorded the names carries what
    its covered turns loaded, uncut.
    """
    md = summary.metadata or {}
    names, records_of = md.get(CARRIED_TOOL_NAMES), md.get(CARRIED_TOOL_RECORDS) or {}
    if isinstance(names, list) and records_of.keys() >= set(names):
        definitions = first_definitions([graph.nodes[id] for id in {records_of[name] for name in names} if id in graph.nodes])
    else:
        nodes = list(graph.nodes.values())
        if not isinstance(names, list):
            names = carried_tool_names(nodes, md.get("covers_ids") or ())
        definitions = first_definitions(nodes)
    records: list[dict[str, Any]] = []
    for name in dict.fromkeys(names):
        if not valid_tool_name(name):
            continue
        record: dict[str, Any] = {"name": name}
        if name in definitions:
            record["definition"] = definitions[name]
        records.append(record)
    return records
