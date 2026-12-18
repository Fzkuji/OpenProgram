"""A module named with on_use is imported where an attribute is first read."""
from __future__ import annotations

import sys

from openprogram.host._platform.lean_imports import on_use


def test_the_module_loads_on_the_first_read_and_patches_to_it_are_seen(monkeypatch):
    monkeypatch.delitem(sys.modules, "colorsys", raising=False)
    colorsys = on_use("colorsys")
    assert "colorsys" not in sys.modules

    assert colorsys.rgb_to_hsv(1.0, 0.0, 0.0) == (0.0, 1.0, 1.0)
    assert "colorsys" in sys.modules

    monkeypatch.setattr(sys.modules["colorsys"], "rgb_to_hsv", lambda *a: "patched")
    assert colorsys.rgb_to_hsv(1.0, 0.0, 0.0) == "patched"


def test_an_attribute_set_on_it_is_its_own():
    json_module = on_use("json")
    json_module.dumps = lambda value: "mine"
    assert json_module.dumps({}) == "mine"
    assert sys.modules["json"].dumps({}) == "{}"
