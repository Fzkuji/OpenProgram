"""Wave 26B unit tests: closest-match edit/patch diagnostics and smart tool-arg coercion."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

import openprogram.programs.tools.files.apply_patch  # noqa: F401
import openprogram.programs.tools.files.edit  # noqa: F401
from openprogram.models.providers.schema.validation import (
    validate_tool_arguments,
    validate_tool_call,
)
from openprogram.models.providers.types import Tool, ToolCall
from openprogram.programs._host.runtime import get as get_tool
from openprogram.programs.tools.files import _remote
from openprogram.programs.tools.files._edit_match import (
    format_not_found_diagnostic,
    plan_edit,
)


def _run(name: str, args: dict) -> str:
    result = asyncio.run(get_tool(name).execute("call-wave26b", args, None, None))
    return "".join(getattr(c, "text", "") for c in result.content)


@pytest.fixture
def worktree(tmp_path):
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    token = set_worktree(str(tmp_path))
    try:
        yield tmp_path
    finally:
        reset_worktree(token)


def test_edit_not_found_typo_returns_closest_match_without_modifying_file(worktree):
    target = worktree / "calc.py"
    original = "\n".join(
        [
            "def alpha():",
            "    return 1",
            "",
            "def compute(left, right):",
            "    total = left + right",
            "    return total * 2",
            "",
            "def omega():",
            "    return 9",
        ]
    ) + "\n"
    target.write_text(original, encoding="utf-8")

    out = _run(
        "edit",
        {
            "file_path": str(target),
            "old_string": "def compute(left, wrong):\n    total = left + right\n    return total * 2",
            "new_string": "def compute(left, right):\n    return left - right",
        },
    )

    assert out.startswith(f"Error: old_string not found in {target}")
    assert "Closest match in file (lines 4-6" in out
    assert "first difference at line 4" in out
    assert "     4\tdef compute(left, right):" in out
    assert "     5\t    total = left + right" in out
    assert target.read_text(encoding="utf-8") == original


def test_edit_not_found_indentation_mismatch_reports_exact_hint(worktree):
    target = worktree / "indent.py"
    original = (
        "class Worker:\n"
        "    def run(self):\n"
        "        value = 10\n"
        "        return value\n"
    )
    target.write_text(original, encoding="utf-8")

    out = _run(
        "edit",
        {
            "file_path": str(target),
            "old_string": "def run(self):\n  value = 10\n  return value",
            "new_string": "def run(self):\n    return 20",
        },
    )

    assert "Closest match in file (lines 2-4" in out
    assert "indentation differs" in out
    assert "     2\t    def run(self):" in out
    assert target.read_text(encoding="utf-8") == original


def test_edit_ambiguous_reports_exact_and_normalized_line_numbers(worktree):
    exact_file = worktree / "exact_dup.py"
    exact_file.write_text(
        "header = 0\nvalue = 1\nmiddle = 2\nvalue = 1\nfooter = 3\n",
        encoding="utf-8",
    )
    out_exact = _run(
        "edit",
        {
            "file_path": str(exact_file),
            "old_string": "value = 1",
            "new_string": "value = 2",
        },
    )
    assert out_exact.startswith(f"Error: old_string occurs 2 times in {exact_file} (at lines 2, 4).")

    ws_file = worktree / "ws_dup.py"
    ws_file.write_text("x = 1  \ny = 0\nx = 1\t\n", encoding="utf-8")
    out_norm = _run(
        "edit",
        {
            "file_path": str(ws_file),
            "old_string": "x = 1\n",
            "new_string": "x = 2\n",
        },
    )
    assert f"occurs 2 times in {ws_file} (at lines 1, 3) after normalizing line endings and trailing whitespace" in out_norm

    # Deterministic guarantee: plan_edit itself never fuzzy-applies.
    assert plan_edit("def f(a, b):\n    pass\n", "def f(a, c):\n    pass", "x").status == "not_found"


def test_apply_patch_hunk_not_found_and_ambiguous_diagnostics(worktree):
    target = worktree / "service.py"
    original = (
        "def first():\n"
        "    return 1\n"
        "\n"
        "def handler(req):\n"
        "    user = req.get('user')\n"
        "    return user or 'anon'\n"
        "\n"
        "def repeat():\n"
        "    pass\n"
        "\n"
        "def repeat():\n"
        "    pass\n"
    )
    target.write_text(original, encoding="utf-8")

    miss_patch = "\n".join(
        [
            "*** Begin Patch",
            f"*** Update File: {target}",
            "@@",
            " def handler(request):",
            "-    user = req.get('user')",
            "+    user = req.get('uid')",
            "     return user or 'anon'",
            "*** End Patch",
        ]
    )
    miss_out = _run("apply_patch", {"patch": miss_patch})
    assert f"Error: hunk #1 not found in {target}" in miss_out
    assert "Closest match in file (lines 4-6" in miss_out
    assert "first difference at line 4" in miss_out
    assert target.read_text(encoding="utf-8") == original

    dup_patch = "\n".join(
        [
            "*** Begin Patch",
            f"*** Update File: {target}",
            "@@",
            "-def repeat():",
            "-    pass",
            "+def once():",
            "+    return True",
            "*** End Patch",
        ]
    )
    dup_out = _run("apply_patch", {"patch": dup_patch})
    assert f"Error: hunk #1 matches 2 locations in {target} (at lines 8, 11)" in dup_out
    assert target.read_text(encoding="utf-8") == original


def test_remote_and_mesh_edit_include_closest_match_and_ambiguous_lines(monkeypatch):
    @dataclass
    class _Stat:
        exists: bool = True
        is_dir: bool = False

    @dataclass
    class _Machine:
        id: str = "ssh-fake-node"
        method: str = "ssh"

    class _FakeRemoteFS:
        machine = _Machine()
        label = "fake-node"

        def __init__(self, initial: str) -> None:
            self.data = initial.encode("utf-8")

        def stat(self, _path: str):
            return _Stat()

        def read_bytes(self, _path: str) -> bytes:
            return self.data

        def write_bytes(self, _path: str, payload: bytes, **_checked) -> None:
            self.data = payload

    content = (
        "item = 1\n"
        "def process_job(task_id):\n"
        "    return task_id + 1\n"
        "item = 1\n"
    )
    rfs = _FakeRemoteFS(content)
    assert "def process_job(task_id):" in _remote.read(rfs, "/srv/app.py", 1, 50)

    with monkeypatch.context() as patched:
        patched.setattr(_remote, "remote_target", lambda: rfs)
        r_miss = _run("edit", {
            "file_path": "/srv/app.py",
            "old_string": "def process_job(job_id):\n    return task_id + 1",
            "new_string": "pass",
        })
        r_amb = _run("edit", {"file_path": "/srv/app.py", "old_string": "item = 1", "new_string": "item = 2"})
    assert "Error: old_string not found in fake-node:/srv/app.py" in r_miss
    assert "Closest match in file (lines 2-3" in r_miss

    assert "occurs 2 times in fake-node:/srv/app.py (at lines 1, 4)" in r_amb

    class _FakeMeshBackend:
        machine_id = "mesh-node-26b"

        def __init__(self, text: str) -> None:
            self.text = text

        def read_file_result(self, _rel_path: str) -> dict:
            return {"content": self.text, "truncated": False}

        def read_file(self, _rel_path: str) -> str:
            return self.text

        def write_file(self, _rel_path: str, content_str: str) -> None:
            self.text = content_str

    backend = _FakeMeshBackend(content)
    _remote.set_mesh_backend_factory(lambda _target: backend)
    try:
        uri = "mesh://mesh-node-26b/proj-a/src/app.py"
        _remote.mesh_read(uri, 1, 50)
        m_miss = _remote.mesh_edit(
            uri,
            "def process_job(job_id):\n    return task_id + 1",
            "pass",
        )
        assert f"Error: old_string not found in {uri}" in m_miss
        assert "Closest match in file (lines 2-3" in m_miss

        m_amb = _remote.mesh_edit(uri, "item = 1", "item = 2")
        assert f"occurs 2 times in {uri} (at lines 1, 4)" in m_amb
    finally:
        _remote.set_mesh_backend_factory(None)


def test_closest_match_diagnostic_respects_size_caps():
    huge_text = "x = 1\n" * 100_000
    assert format_not_found_diagnostic(huge_text, "x = 2\n") == ""
    assert format_not_found_diagnostic("a\nb\n", "a\n" * 5000) == ""


def test_validate_tool_arguments_coerces_json_strings_unions_and_additional_properties():
    tool = Tool(
        name="complex_tool",
        description="Complex tool",
        parameters={
            "type": "object",
            "properties": {
                "tags": {"type": "array", "items": {"type": "string"}},
                "ids": {"anyOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "null"}]},
                "config": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": ["integer", "null"]},
                        "active": {"type": "boolean"},
                        "threshold": {"type": "number"},
                    },
                },
                "either": {"type": ["string", "integer"]},
                "counters": {"type": "object", "additionalProperties": {"type": "integer"}},
            },
            "additionalProperties": False,
        },
    )

    validated = validate_tool_arguments(
        tool,
        ToolCall(
            id="c1",
            name="complex_tool",
            arguments={
                "tags": '["alpha", "beta"]',
                "ids": '["10", "20"]',
                "config": '{"limit": "15", "active": "true", "threshold": "0.75"}',
                "either": "42",
                "counters": {"retries": "3"},
            },
        ),
    )

    assert validated == {
        "tags": ["alpha", "beta"],
        "ids": [10, 20],
        "config": {"limit": 15, "active": True, "threshold": 0.75},
        "either": "42",  # must NOT overwrite string when "string" is allowed in union
        "counters": {"retries": 3},
    }

    # Non-finite float strings must NOT be coerced into numbers.
    with pytest.raises(ValueError, match="threshold"):
        validate_tool_arguments(
            tool,
            ToolCall(
                id="c_nan",
                name="complex_tool",
                arguments={"config": {"threshold": "nan"}},
            ),
        )


def test_validation_errors_surface_did_you_mean_hints():
    edit_tool = Tool(
        name="edit",
        description="Edit file",
        parameters={
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "old_string": {"type": "string"},
                "new_string": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["file_path", "old_string", "new_string"],
            "additionalProperties": False,
        },
    )

    with pytest.raises(ValueError) as exc_info:
        validate_tool_arguments(
            edit_tool,
            ToolCall(
                id="c_typo",
                name="edit",
                arguments={
                    "filepath": "/tmp/a.py",
                    "old_strng": "a",
                    "new_string": "b",
                },
            ),
        )
    msg = str(exc_info.value)
    assert "Unknown parameter 'filepath' — did you mean 'file_path'?" in msg
    assert "Unknown parameter 'old_strng' — did you mean 'old_string'" in msg
    assert "Allowed parameters: file_path, old_string, new_string, replace_all" in msg

    with pytest.raises(ValueError, match="Did you mean 'edit'"):
        validate_tool_call([edit_tool], ToolCall(id="c_tool", name="edti", arguments={}))


def test_validate_tool_arguments_anyof_nullable_objects_arrays_enums_and_depth_guard():
    tool = Tool(
        name="strict_edges",
        description="Strict edge schemas",
        parameters={
            "type": "object",
            "properties": {
                "opts": {
                    "type": "object",
                    "properties": {
                        "flag": {"type": "boolean"},
                        "limit": {"type": "integer"},
                    },
                    "additionalProperties": False,
                },
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "retries": {"type": "integer"},
                        },
                        "required": ["name"],
                        "additionalProperties": False,
                    },
                },
                "choice": {
                    "anyOf": [
                        {"type": "string", "enum": ["a", "b"]},
                        {"type": "integer", "enum": [1, 2]},
                        {"type": "null"},
                    ],
                },
                "untyped_num_enum": {
                    "anyOf": [
                        {"enum": [10, 20]},
                        {"type": "null"},
                    ],
                },
                "typed_list": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "array", "items": {"type": "integer"}},
                    ],
                },
                "branch_obj": {
                    "anyOf": [
                        {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": False},
                        {"type": "object", "properties": {"b": {"type": "string"}}, "additionalProperties": False},
                    ],
                },
                "label": {"type": "string"},
            },
            "allOf": [
                {
                    "if": {"properties": {"choice": {"const": 1}}, "required": ["choice"]},
                    "then": {"properties": {"extra_count": {"type": "integer"}}},
                },
            ],
        },
    )

    validated = validate_tool_arguments(
        tool,
        ToolCall(
            id="edge1",
            name="strict_edges",
            arguments={
                "opts": {"flag": None, "limit": "5"},
                "steps": [{"name": "run", "retries": None}],
                "choice": "1",
                "untyped_num_enum": "20",
                "typed_list": [1, 2],
                "branch_obj": {"b": 123},
                "extra_count": "7",
            },
        ),
    )

    assert validated == {
        "opts": {"limit": 5},
        "steps": [{"name": "run"}],
        "choice": 1,
        "untyped_num_enum": 20,
        "typed_list": [1, 2],
        "branch_obj": {"b": "123"},
        "extra_count": 7,
    }

    # Non-finite float must not be silently coerced into a string.
    with pytest.raises(ValueError):
        validate_tool_arguments(
            tool,
            ToolCall(id="nan_str", name="strict_edges", arguments={"label": float("nan")}),
        )

    # Deep nested structures hit _restore_optional_nulls / _accepts_null depth guards without RecursionError.
    from openprogram.models.providers.schema.validation import _accepts_null, _restore_optional_nulls

    deep_val: dict = {}
    deep_schema: dict = {"type": "object", "properties": {}, "additionalProperties": False}
    deep_wire: dict = {"type": "object", "properties": {}, "additionalProperties": False}
    cur_v, cur_s, cur_w = deep_val, deep_schema, deep_wire
    for _ in range(45):
        nxt_v: dict = {}
        nxt_s: dict = {"type": "object", "properties": {}, "additionalProperties": False}
        nxt_w: dict = {"type": "object", "properties": {}, "additionalProperties": False}
        cur_v["k"] = nxt_v
        cur_s["properties"]["k"] = nxt_s
        cur_s["required"] = ["k"]
        cur_w["properties"]["k"] = nxt_w
        cur_w["required"] = ["k"]
        cur_v, cur_s, cur_w = nxt_v, nxt_s, nxt_w
    restored = _restore_optional_nulls(deep_val, deep_schema, deep_wire, None)
    assert isinstance(restored, dict)

    nested_anyof: dict = {"type": "string"}
    for _ in range(45):
        nested_anyof = {"anyOf": [nested_anyof, {"type": "null"}]}
    assert _accepts_null(nested_anyof, None) is None
