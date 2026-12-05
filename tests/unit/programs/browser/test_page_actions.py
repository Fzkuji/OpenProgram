"""The browser drivers' shared page actions: argument parsing and script wrapping."""
from __future__ import annotations

import json

import pytest

from openprogram.programs.applications.browser import page_actions as pa


# ----------------------------------------------------------------- arguments


def test_modifiers_accept_mac_and_pc_names_once_each():
    assert pa.modifiers("cmd+shift") == ["Meta", "Shift"]
    assert pa.modifiers("Ctrl, alt, ctrl") == ["Control", "Alt"]
    with pytest.raises(pa.ActionError) as error:
        pa.modifiers("hyper")
    assert error.value.reason_code == "invalid_modifiers"


def test_scroll_moves_by_pages_of_the_view_or_by_pixels():
    assert pa.scroll_delta({}, (1000, 600)) == (0, 540)
    assert pa.scroll_delta({"pages": 2, "direction": "up"}, (1000, 600)) == (0, -1080)
    assert pa.scroll_delta({"pages": 1, "direction": "right"}, (1000, 600)) == (900, 0)
    assert pa.scroll_delta({"pixels": -300, "direction": "left"}) == (-300, 0)
    assert pa.scroll_delta({"pixels": 200, "direction": "up"}) == (0, -200)


@pytest.mark.parametrize("arguments, code", [
    ({"mouse_button": "back"}, "invalid_mouse_button"),
    ({"click_count": 4}, "invalid_click_count"),
    ({"click_count": "two"}, "invalid_click_count"),
])
def test_click_options_are_checked(arguments, code):
    with pytest.raises(pa.ActionError) as error:
        pa.click_options(arguments)
    assert error.value.reason_code == code


def test_paste_offers_markdown_as_html_and_html_with_a_plain_fallback():
    assert pa.paste_payload({"text": "**hi**", "format": "md"})["html"].strip() == "<p><strong>hi</strong></p>"
    assert pa.paste_payload({"text": "<b>a</b> &amp; b", "format": "html"})["text"] == "a & b"
    assert pa.paste_payload({"text": "plain"}) == {"text": "plain", "html": ""}


# ----------------------------------------------------------------- MCP mapping


def test_inlined_scripts_throw_when_the_page_reports_failure():
    source = pa.bound_call(pa.INSERT_TEXT_SCRIPT, {"text": "值"}, require="ok")
    assert source.startswith("async (element) => { const r = await ") and "throw new Error" in source
    assert json.dumps({"text": "值"}, ensure_ascii=False) in source


# ----------------------------------------------------------------- evaluate

@pytest.mark.parametrize("script, part", [
    ("document.title", 'const s = "document.title";'),
    ("a.click(); 'done'", 'const s = "a.click(); \'done\'";'),
    ("() => location.href", "const run = (() => location.href\n);"),
    ("async () => 2", "const run = (async () => 2\n);"),
    ("function () { return 3 }", "const run = (function () { return 3 }\n);"),
])
def test_evaluate_calls_a_function_and_runs_anything_else_as_a_console_would(script, part):
    source = pa.evaluate_source({"script": script})
    assert source.startswith("(element) => {") and part in source and "30 * 1000" in source


def test_evaluate_needs_a_bounded_script_and_bounds_its_result():
    for script, code in (("", "script_required"), ("x" * (pa.MAX_SCRIPT_CHARS + 1), "script_too_long")):
        with pytest.raises(pa.ActionError) as error:
            pa.evaluate_source({"script": script})
        assert error.value.reason_code == code
    assert pa.evaluation_text({"k": "值"}) == '{"k": "值"}' and pa.evaluation_text(None) == "undefined"
    assert pa.evaluation_text("x" * (pa.MAX_RESULT_CHARS + 5)).endswith("[truncated, 5 more characters]")
