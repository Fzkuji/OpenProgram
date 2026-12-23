"""The names a server's tools get here: accepted by every provider, and never the same for two tools."""
from __future__ import annotations

import re

from openprogram.extensions.mcp.adapter import namespace_tool_name


def test_two_long_names_of_one_server_stay_different():
    names = [namespace_tool_name("tracker", f"list_{'a' * 80}_{end}") for end in ("open", "closed")]
    names += [namespace_tool_name("tracker", f"{start}_{'a' * 80}") for start in ("open", "closed")]
    names += [namespace_tool_name("s" * 90, end) for end in ("open", "closed")]
    assert len(set(names)) == len(names)
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{64}", name)
    assert names[0] == namespace_tool_name("tracker", f"list_{'a' * 80}_open"), "the same in every process"
    assert names[0].startswith("tracker__list_")


def test_a_short_name_keeps_its_form():
    assert namespace_tool_name("slack", "chat.postMessage") == "slack__chat_postMessage"
    assert namespace_tool_name("s", "t" * 61) == "s__" + "t" * 61


def test_letters_no_provider_accepts_are_replaced_and_the_names_stay_different():
    names = {namespace_tool_name("wiki", tool) for tool in ("搜索", "写入", "café", "cafe_")}
    assert len(names) == 4 and all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) for name in names)
