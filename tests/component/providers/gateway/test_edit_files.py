"""Edits of an agent's settings file in place, in the file's own style."""
from __future__ import annotations

import tomllib

from openprogram.models.gateway import edit


def test_a_one_line_json_edit_stays_on_one_line() -> None:
    out = edit.edit("json", '{"a":1}\n', sets={"b": {"c": 2}})
    assert out == '{"b":{"c":2},"a":1}\n'
    assert edit.edit("json", out, deletes=["b"]) == '{"a":1}\n'
    assert edit.edit("json", "{}\n", sets={"b": 1}) == '{\n  "b": 1\n}\n'


def test_toml_quoted_tables_are_made_and_removed() -> None:
    text = '[models."kimi"]\nprovider = "kimi"\n'
    out = edit.edit("toml", text, sets={"models.openprogram/a/b\\.1.provider": "openprogram"})
    assert '[models."openprogram/a/b.1"]' in out
    assert tomllib.loads(out)["models"]["openprogram/a/b.1"] == {"provider": "openprogram"}
    assert edit.edit("toml", out, deletes=["models.openprogram/a/b\\.1"]) == text
