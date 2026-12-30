"""Unit tests for LSP symbol/column auto-snap, UTF-16 offsets, and strict provider schemas."""
from __future__ import annotations

import asyncio
from pathlib import Path
import time

from jsonschema import Draft7Validator
import pytest

from openprogram.host.lsp import client as lsp_client
from openprogram.models.providers.schema.dialects import gemini_openapi
from openprogram.models.providers.schema.strict import fixup_for_strict
from openprogram.programs._host.runtime import get as get_tool
from openprogram.programs.tools.code.lsp import shared
from openprogram.programs.tools.code.lsp.lsp_call_hierarchy.lsp_call_hierarchy import (
    _call_hierarchy_impl,
    lsp_call_hierarchy,
)
from openprogram.programs.tools.code.lsp.lsp_definition.lsp_definition import (
    _definition_impl,
    lsp_definition,
)
from openprogram.programs.tools.code.lsp.lsp_hover.lsp_hover import (
    _hover_impl,
    lsp_hover,
)
from openprogram.programs.tools.code.lsp.lsp_references.lsp_references import (
    _references_impl,
    lsp_references,
)


class _RecordingServer:
    def __init__(self, workspace: str) -> None:
        self.workspace = workspace
        self.last_used_at = time.monotonic()
        self.requests: list[tuple[str, dict]] = []

    def open_file(self, path: str) -> str:
        return lsp_client.path_to_uri(path)

    def request(self, method: str, params: dict, timeout: float | None = None):
        self.requests.append((method, params))
        if method == "textDocument/definition":
            return [{"uri": params["textDocument"]["uri"], "range": {"start": params["position"], "end": params["position"]}}]
        if method == "textDocument/references":
            return [{"uri": params["textDocument"]["uri"], "range": {"start": params["position"], "end": params["position"]}}]
        return []

    def hover(self, uri: str, pos: dict, timeout: float | None = None):
        self.requests.append(("textDocument/hover", {"textDocument": {"uri": uri}, "position": pos}))
        return {"contents": {"kind": "markdown", "value": "def widget() -> None"}}

    def call_hierarchy(self, uri: str, pos: dict, *, direction: str = "incoming", timeout: float | None = None):
        self.requests.append((f"callHierarchy/{direction}", {"textDocument": {"uri": uri}, "position": pos}))
        peer_key = "from" if direction == "incoming" else "to"
        return [{peer_key: {"name": "caller", "uri": uri, "selectionRange": {"start": pos}}}]


@pytest.fixture
def sample_lsp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src = tmp_path / "mod.py"
    src.write_text(
        "😀widget()\n"
        "def compute(x: int) -> int:\n"
        "    return other.run(x) + obj.run(x)\n"
        "    value = alpha() + alpha()\n"
        "foo(bar)\n"
        "         compute_value(arg1)\n"
        "foo   + bar\n"
        "foo, bar\n",
        encoding="utf-8",
    )
    server = _RecordingServer(str(tmp_path))
    monkeypatch.setattr(shared, "get_server", lambda _p: server)
    return server, str(src)


def test_symbol_column_snap_and_utf16_offsets_across_all_four_tools(sample_lsp):
    server, path = sample_lsp

    # 1. Emoji prefix: 😀 occupies 2 UTF-16 code units, so `widget` starts at UTF-16 character 2.
    res_def = _definition_impl(path, line=1, symbol="widget")
    assert "mod.py:1:2" in res_def
    assert server.requests[-1][1]["position"] == {"line": 0, "character": 2}

    # 2. Qualified symbol disambiguates `obj.run` from `other.run` and points at leaf `run`.
    res_ref = _references_impl(path, line=3, symbol="obj.run")
    assert "1 reference" in res_ref
    expected_col = "    return other.run(x) + obj.run(x)".index("obj.run") + len("obj.")
    assert server.requests[-1][1]["position"] == {"line": 2, "character": expected_col}

    # 3. Hover with symbol= only (no column) resolves cleanly.
    res_hover = _hover_impl(path, line=2, symbol="compute")
    assert "def widget()" in res_hover
    assert server.requests[-1][1]["position"] == {"line": 1, "character": 4}

    # 4. Call hierarchy with symbol= resolves cleanly alongside direction.
    res_ch = _call_hierarchy_impl(path, line=2, direction="outgoing", symbol="compute")
    assert "caller (mod.py:2)" in res_ch
    assert server.requests[-1][0] == "callHierarchy/outgoing"
    assert server.requests[-1][1]["position"] == {"line": 1, "character": 4}

    # 5. Repeated symbol on the same line picks the occurrence nearest `column`.
    _definition_impl(path, line=4, column=24, symbol="alpha")
    second_alpha = "    value = alpha() + alpha()".rindex("alpha")
    assert server.requests[-1][1]["position"] == {"line": 3, "character": second_alpha}


def test_column_auto_snap_recovers_off_by_one_and_missing_column(sample_lsp):
    server, path = sample_lsp

    # Line 2: "def compute(x: int) -> int:"
    # column=4 is the space between keyword `def` and `compute` -> prefers non-keyword `compute` (char 4).
    _definition_impl(path, line=2, column=4)
    assert server.requests[-1][1]["position"] == {"line": 1, "character": 4}

    # Line 5: "foo(bar)" — col 4 is `(` directly after `foo` -> snaps to `foo` (char 0), NOT `bar`.
    _definition_impl(path, line=5, column=4)
    assert server.requests[-1][1]["position"] == {"line": 4, "character": 0}

    # Line 6: "         compute_value(arg1)" — col 23 is `(` after `compute_value` -> snaps to `compute_value` (char 9).
    _hover_impl(path, line=6, column=23)
    assert server.requests[-1][1]["position"] == {"line": 5, "character": 9}

    # Line 7: "foo   + bar" — col 4 is space directly after `foo` -> snaps to nearer `foo` (char 0), NOT `bar`.
    _references_impl(path, line=7, column=4)
    assert server.requests[-1][1]["position"] == {"line": 6, "character": 0}

    # Line 8: "foo, bar" — col 4 is `,` directly after `foo` -> snaps to `foo` (char 0).
    _definition_impl(path, line=8, column=4)
    assert server.requests[-1][1]["position"] == {"line": 7, "character": 0}

    # Omitting both column and symbol on a `def` line skips keyword `def` and snaps to `compute`.
    _hover_impl(path, line=2)
    assert server.requests[-1][1]["position"] == {"line": 1, "character": 4}

    # Explicit symbol missing from line with column=None returns a clear error without calling LSP.
    before_count = len(server.requests)
    err = _definition_impl(path, line=2, symbol="does_not_exist")
    assert err.startswith("Error: symbol 'does_not_exist' not found on line 2")
    assert len(server.requests) == before_count


def test_lsp_navigation_tool_schemas_valid_for_strict_providers_and_null_args(sample_lsp):
    server, path = sample_lsp
    tools = (lsp_definition, lsp_references, lsp_hover, lsp_call_hierarchy)

    for tool in tools:
        assert get_tool(tool.name) is tool
        params = tool.parameters
        assert "column" in params["properties"]
        assert "symbol" in params["properties"]
        assert "column" not in params.get("required", [])
        assert "symbol" not in params.get("required", [])

        # OpenAI strict mode schema: every property required, optionals accept null.
        strict_schema = fixup_for_strict(params)
        assert set(strict_schema["required"]) == set(strict_schema["properties"].keys())
        assert strict_schema["additionalProperties"] is False
        validator = Draft7Validator(strict_schema)
        sample_args: dict = {"file": path, "line": 2, "column": None, "symbol": None}
        if tool.name == "lsp_call_hierarchy":
            sample_args["direction"] = None
        assert validator.is_valid(sample_args), list(validator.iter_errors(sample_args))

        # Gemini OpenAPI dialect folds nullable unions cleanly without anyOf/null errors.
        gem_schema = gemini_openapi(params)
        assert gem_schema["properties"]["column"]["nullable"] is True
        assert gem_schema["properties"]["symbol"]["nullable"] is True
        assert "anyOf" not in gem_schema["properties"]["column"]
        assert "anyOf" not in gem_schema["properties"]["symbol"]
        if tool.name == "lsp_call_hierarchy":
            assert gem_schema["properties"]["direction"]["nullable"] is True
            assert gem_schema["properties"]["direction"]["enum"] == ["incoming", "outgoing"]

        # Executing through @function wrapper with None optionals succeeds cleanly.
        res = asyncio.run(tool.execute(f"call-{tool.name}", sample_args, None, None))
        assert not res.is_error, res.content
        assert server.requests[-1][1]["position"] == {"line": 1, "character": 4}
