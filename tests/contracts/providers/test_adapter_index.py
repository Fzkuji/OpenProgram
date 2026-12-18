"""The adapter index (``models/providers/catalog/adapter_index.py``) is equal to
the adapters directory, read from the source without importing an adapter.

Registering the built-in providers goes by that index, so a stream module or a
sign-in registration that is not in it would never run, and an entry that
names a missing module or function would fail on first use.
"""
from __future__ import annotations

import ast
import typing
from pathlib import Path

from openprogram.models.providers.catalog.adapter_index import AUTH, STREAMS
from openprogram.models.providers.types import KnownApi

ROOT = Path(__file__).resolve().parents[3]
ADAPTERS = ROOT / "openprogram" / "models" / "providers" / "adapters"


def _module(path: Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts)


def _source(module: str) -> ast.Module:
    return ast.parse(ROOT.joinpath(*module.split(".")).with_suffix(".py").read_text(encoding="utf-8"))


def _top_functions(tree: ast.Module) -> set[str]:
    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _adapter_modules():
    for path in sorted(ADAPTERS.rglob("*.py")):
        if "__pycache__" not in path.parts and path.name != "__init__.py":
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def test_every_stream_module_is_indexed_and_every_entry_names_a_function_it_defines():
    streaming = {_module(path) for path, tree in _adapter_modules()
                 if any(name.startswith("stream") for name in _top_functions(tree))}
    indexed = {entry.module for entry in STREAMS.values()}
    assert indexed == streaming, (
        f"not indexed: {sorted(streaming - indexed)}; not a stream module: {sorted(indexed - streaming)}")
    for api, entry in STREAMS.items():
        defined = _top_functions(_source(entry.module))
        assert {entry.stream, entry.stream_simple} <= defined, f"{api}: {entry} names a function {entry.module} lacks"


def test_every_indexed_api_is_a_known_one():
    assert set(STREAMS) <= set(typing.get_args(KnownApi))


def test_every_sign_in_registration_is_indexed():
    registrations = {(_module(path), name) for path, tree in _adapter_modules() if path.name == "auth_adapter.py"
                     for name in _top_functions(tree) if name.startswith("register_") and name.endswith("_auth")}
    assert len(AUTH) == len(set(AUTH))
    assert set(AUTH) == registrations, (
        f"not indexed: {sorted(registrations - set(AUTH))}; no such registration: {sorted(set(AUTH) - registrations)}")
