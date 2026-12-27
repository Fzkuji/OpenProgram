"""Function changes and name uses that decide which tests run."""
from __future__ import annotations

import ast

import pytest

from scripts.testing.source_units import Source, difference, uses


def test_layout_is_ignored_but_equal_literals_of_different_types_are_changes():
    old = Source("def keep():\n    return 1\n")
    assert not difference(old, Source("# moved\ndef keep():\n    return (1)  # same value\n"))
    for value in ("True", "1.0", "1j"):
        new = Source(f"def keep():\n    return {value}\n")
        assert difference(old, new).units == {"keep": frozenset({1})}


@pytest.mark.parametrize("statement", [
    "limit = 1", "import limit.part", "from pkg import item as limit",
    "global output", "yield from values", "with lock:\n        pass",
    "try:\n        pass\n    except LookupError:\n        pass",
])
def test_a_new_local_binding_or_control_structure_can_affect_the_entire_function(statement):
    code = "def run():\n    first = limit\n    pass\n    return first\n"
    old, new = Source(code), Source(code.replace("pass", statement))
    assert difference(old, new).units == {"run": None}
    assert difference(new, old).units == {"run": None}


def test_changes_to_decorated_documentation_and_nested_method_defaults_are_visible():
    old = """class Outer:
    class Inner:
        @describe
        def go(self, level=1):
            'old'
            return level
"""
    for new in (old.replace("old", "new"), old.replace("level=1", "level=2")):
        change = difference(Source(old), Source(new))
        assert change.units == {"Outer.Inner.go": None}
        assert change.members == {("Outer.Inner", "go")}


def test_statement_suites_include_handlers_match_cases_and_nested_scopes_in_import_order():
    text = """if enabled:
    async def run():
        try:
            import pkg.item as first
        except LookupError:
            import pkg.item as handler
        else:
            import pkg.item as other
        finally:
            import pkg.item as last
        match result:
            case 1:
                async with resource:
                    import pkg.item as within
            case _:
                from pkg import item as fallback
"""
    source = Source(text)
    unit = source.units["run"]
    starts = {node.lineno if not isinstance(node, ast.match_case) else node.pattern.lineno
              for node in ast.walk(unit.node) if isinstance(node, (ast.stmt, ast.ExceptHandler, ast.match_case))}
    assert {first for first, _ in source.spans(unit)} == starts
    assert uses(source).modules["item"] == ["first", "other", "last", "handler", "fallback", "within"]
